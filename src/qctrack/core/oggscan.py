"""Ogg container scanner: page CRCs, stream layout and Vorbis headers.

Covers F2.05 (page CRC), F2.14 (stream layout), the Ogg side of F2.01-F2.03 (structure,
truncation, unidentified data) and the Vorbis header fields of F1.01, F1.03-F1.05.

``libogg`` finds the pages and verifies each CRC (see ``qctrack.native.ogg``). This
module reads the page headers it returns and keeps per-stream bookkeeping.
"""

from __future__ import annotations

import mmap
import struct
from dataclasses import dataclass, field
from pathlib import Path

from qctrack.core.detect import Format, classify_ogg_packet
from qctrack.native.ogg import OggSync

_CHUNK = 64 * 1024
_MAX_JUNK_REGIONS = 1000
_CAPTURE = b"OggS"
#: Largest possible Ogg page: 27-byte header, 255 lacing values, 255 segments of 255 bytes.
_MAX_PAGE = 27 + 255 + 255 * 255
_CONTINUED, _BOS, _EOS = 0x01, 0x02, 0x04


@dataclass
class VorbisHeader:
    version: int
    channels: int
    rate: int
    #: Bitrate hints from the identification header in bits/s; 0 or negative mean unset.
    bitrate_max: int
    bitrate_nominal: int
    bitrate_min: int


@dataclass
class OggStream:
    """One logical bitstream."""

    serial: int
    #: Index of the chain link (group of streams that are multiplexed together).
    link: int
    codec: Format
    first_page: int
    pages: int = 0
    page_bytes: int = 0
    first_granule: int | None = None
    last_granule: int | None = None
    has_eos: bool = False
    last_pageno: int | None = None
    #: Bytes of the pages before the first audio page (granule 0 or none): the header
    #: packets, which can hold megabytes of cover art (C7).
    header_bytes: int = 0
    audio_started: bool = False
    #: Granule positions of the first two audio pages that finish a packet. A stream
    #: recorded from mid-broadcast starts at a high granule, not at 0 (finding M3).
    first_audio_granule: int | None = None
    second_audio_granule: int | None = None
    vorbis: VorbisHeader | None = None
    #: Vendor string from the Vorbis comment header, if it was found.
    vendor: str | None = None
    _awaiting_comment: bool = field(default=False, repr=False)

    @property
    def start_granule(self) -> int:
        """Estimated granule position at which the audio starts: 0 for a stream encoded from
        the beginning, higher for one recorded from mid-broadcast (finding M3).

        The first audio page's granule counts the samples up to the end of that page. When it
        is clearly more than one page's worth (more than twice the step to the next page),
        the stream did not start at 0, and the start is that granule minus one page's step.
        The estimate can be off by the difference between two pages' sample counts, a small
        fraction of a second. Without two audio pages nothing is subtracted.

        An encoder may also pack a few pages' worth into its first audio page: libVorbis
        1.2.3 does, by about a quarter of a second. So a start under one second (well below
        a broadcast recording's) counts as 0."""
        g1, g2 = self.first_audio_granule, self.second_audio_granule
        if g1 is None or g2 is None or g2 <= g1 or self.vorbis is None:
            return 0
        step = g2 - g1
        start = g1 - step
        return start if g1 > 2 * step and start >= self.vorbis.rate else 0

    @property
    def duration_s(self) -> float | None:
        """Length from the granule positions (Vorbis only)."""
        if self.vorbis is None or self.vorbis.rate <= 0 or self.last_granule is None:
            return None
        return max(self.last_granule - self.start_granule, 0) / self.vorbis.rate


@dataclass
class JunkRegion:
    offset: int
    length: int


@dataclass
class OggScan:
    size: int
    pages: int = 0
    streams: list[OggStream] = field(default_factory=list)

    # F2.05: pages that start with "OggS" but fail their CRC or header checks.
    crc_failures: int = 0
    corrupt_page_bytes: int = 0
    # F2.01 / F2.03
    junk_regions: list[JunkRegion] = field(default_factory=list)
    unidentified_bytes: int = 0
    #: Page sequence numbers that jump forward: pages lost from a stream.
    lost_pages: int = 0
    #: Page sequence numbers that repeat or go backwards.
    sequence_errors: int = 0
    #: Pages of a stream whose beginning-of-stream page was never seen.
    orphan_pages: int = 0
    # F2.14
    #: Pages whose granule position is lower than the previous one in the stream.
    granule_backwards: int = 0
    #: A stream began before the earlier streams had ended.
    chain_without_eos: int = 0
    # F2.02
    #: Bytes missing from a final page that the file ends inside; 0 when none.
    truncated_bytes: int = 0
    #: Bytes after the last good page that are zeros, apart from the start of the one page
    #: the zeros cut into: audio space never written (an interrupted download or copy).
    #: Not counted as unidentified data or as a bad page.
    zero_tail_bytes: int = 0

    @property
    def link_count(self) -> int:
        return len({s.link for s in self.streams})

    @property
    def chained(self) -> bool:
        return self.link_count > 1

    @property
    def multiplexed(self) -> bool:
        counts: dict[int, int] = {}
        for s in self.streams:
            counts[s.link] = counts.get(s.link, 0) + 1
        return any(n > 1 for n in counts.values())

    @property
    def missing_eos(self) -> int:
        """Streams that never ended cleanly."""
        return sum(1 for s in self.streams if not s.has_eos)

    @property
    def truncated(self) -> bool:
        """The file ends inside a page. A missing end-of-stream flag alone is not
        truncation: some encoders and stream recorders never set it (see ``last_ended``)."""
        return self.truncated_bytes > 0

    @property
    def last_ended(self) -> bool:
        """True when the last Vorbis stream (or the last stream, if none is Vorbis) carries
        its end-of-stream flag."""
        streams = self.vorbis_streams or self.streams
        return bool(streams) and streams[-1].has_eos

    @property
    def unidentified_fraction(self) -> float:
        return self.unidentified_bytes / self.size if self.size else 0.0

    @property
    def zero_tail_s(self) -> float:
        """``zero_tail_bytes`` as playing time at the average bitrate."""
        kbps = self.average_bitrate_kbps
        return self.zero_tail_bytes * 8 / (kbps * 1000) if self.zero_tail_bytes and kbps else 0.0

    @property
    def vorbis_streams(self) -> list[OggStream]:
        return [s for s in self.streams if s.codec is Format.VORBIS]

    @property
    def duration_s(self) -> float:
        """Total length of all Vorbis streams, from granule positions."""
        return sum(s.duration_s or 0.0 for s in self.vorbis_streams)

    @property
    def average_bitrate_kbps(self) -> float:
        """Audio page bytes of the Vorbis streams over their length; header pages, which may
        carry cover art, are left out."""
        d = self.duration_s
        audio = sum(s.page_bytes - s.header_bytes for s in self.vorbis_streams)
        return audio * 8 / d / 1000 if d else 0.0


def scan_ogg(path: str | Path) -> OggScan:
    """Scan ``path`` (read-only) and return its Ogg measurements."""
    with open(path, "rb") as f:
        size = f.seek(0, 2)
        r = OggScan(size=size)
        if size == 0:
            return r
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as buf, OggSync() as sync:
            _walk(buf, size, sync, r)
    return r


def _walk(buf: mmap.mmap, size: int, sync: OggSync, r: OggScan) -> None:
    by_serial: dict[int, OggStream] = {}
    open_serials: set[int] = set()
    link = -1
    link_has_data = False
    offset = 0
    fed = 0
    good_end = 0  # just past the last good page
    tail_bad = (0, 0)  # pages failing their checks after it: count, bytes
    while True:
        n, header, body_len = sync.seek_page()
        if n > 0:
            serial, flags, granule, pageno = _page_fields(header)
            r.pages += 1
            stream = by_serial.get(serial)
            if flags & _BOS:
                if not open_serials or link_has_data:
                    if open_serials:
                        r.chain_without_eos += 1
                        open_serials.clear()
                    link += 1
                    link_has_data = False
                body = sync.body()
                codec = classify_ogg_packet(body)
                stream = OggStream(serial, link, codec, r.pages - 1)
                if codec is Format.VORBIS:
                    stream.vorbis = _parse_vorbis_id(body)
                    stream._awaiting_comment = True
                r.streams.append(stream)
                by_serial[serial] = stream  # a reused serial starts a new stream
                open_serials.add(serial)
            elif stream is None or serial not in open_serials:
                r.orphan_pages += 1
            else:
                link_has_data = True
            if stream is not None and (flags & _BOS or serial in open_serials):
                _update(stream, flags, granule, pageno, n, r)
                if stream._awaiting_comment and not flags & _BOS:
                    stream._awaiting_comment = False
                    if not flags & _CONTINUED:
                        stream.vendor = _parse_vendor(sync.body())
                if flags & _EOS:
                    open_serials.discard(serial)
            offset += n
            good_end, tail_bad = offset, (0, 0)
        elif n < 0:
            skipped = -n
            if buf[offset : offset + 4] == _CAPTURE:
                # A page capture pattern whose CRC or header did not check out.
                r.crc_failures += 1
                r.corrupt_page_bytes += skipped
                tail_bad = (tail_bad[0] + 1, tail_bad[1] + skipped)
            else:
                _add_junk(r, offset, skipped)
            offset += skipped
        else:
            if fed >= size:
                break
            chunk = min(_CHUNK, size - fed)
            sync.feed(buf[fed : fed + chunk])
            fed += chunk
    _finish_tail(buf, offset, size, r)
    if r.pages and not r.truncated_bytes:
        _zero_tail(buf, size, good_end, tail_bad, r)


def _page_fields(h: bytes) -> tuple[int, int, int, int]:
    flags = h[5]
    granule = struct.unpack_from("<q", h, 6)[0]
    serial, pageno = struct.unpack_from("<II", h, 14)
    return serial, flags, granule, pageno


def _update(s: OggStream, flags: int, granule: int, pageno: int, length: int, r: OggScan) -> None:
    s.pages += 1
    s.page_bytes += length
    if flags & _EOS:
        s.has_eos = True
    if s.last_pageno is not None:
        if pageno > s.last_pageno + 1:
            r.lost_pages += pageno - s.last_pageno - 1
        elif pageno <= s.last_pageno:
            r.sequence_errors += 1
    s.last_pageno = pageno
    if not s.audio_started:
        if granule > 0:
            s.audio_started = True
        else:
            s.header_bytes += length
    if granule == -1:  # no packet finishes on this page
        return
    if s.last_granule is not None and granule < s.last_granule:
        r.granule_backwards += 1
    if s.first_granule is None:
        s.first_granule = granule
    if granule > 0:
        if s.first_audio_granule is None:
            s.first_audio_granule = granule
        elif s.second_audio_granule is None:
            s.second_audio_granule = granule
    s.last_granule = granule


def _add_junk(r: OggScan, offset: int, length: int) -> None:
    r.unidentified_bytes += length
    if len(r.junk_regions) < _MAX_JUNK_REGIONS:
        r.junk_regions.append(JunkRegion(offset, length))


def _finish_tail(buf: mmap.mmap, offset: int, size: int, r: OggScan) -> None:
    """Classify the bytes after the last good page: a cut-off page or junk."""
    tail = size - offset
    if tail <= 0:
        return
    head = bytes(buf[offset : offset + min(tail, 27)])
    if _CAPTURE.startswith(head[:4]) or head[:4] == _CAPTURE:
        expected = _expected_page_length(buf, offset, size)
        r.truncated_bytes += max(expected - tail, 1) if expected else 1
    else:
        _add_junk(r, offset, tail)


def _zero_tail(
    buf: mmap.mmap, size: int, good_end: int, tail_bad: tuple[int, int], r: OggScan
) -> None:
    """Re-file the bytes after the last good page as a zero-filled tail when they are zeros,
    apart from the start of one page the zeros cut into (which then fails its CRC)."""
    if good_end >= size:
        return
    start = _trailing_zero_start(buf, good_end, size)
    if start == size:
        return  # no zeros at the end
    if start > good_end and not (
        buf[good_end : good_end + 4] == _CAPTURE and start - good_end <= _MAX_PAGE
    ):
        return  # something other than one cut-into page before the zeros
    r.zero_tail_bytes = size - good_end
    r.crc_failures -= tail_bad[0]
    r.corrupt_page_bytes -= tail_bad[1]
    r.unidentified_bytes -= size - good_end - tail_bad[1]
    r.junk_regions = [j for j in r.junk_regions if j.offset < good_end]


def _trailing_zero_start(buf: mmap.mmap, start: int, end: int) -> int:
    """Offset where the run of zero bytes that ends at ``end`` begins (``end`` if none)."""
    pos = end
    while pos > start:
        lo = max(start, pos - _CHUNK)
        kept = len(buf[lo:pos].rstrip(b"\0"))
        if kept:
            return lo + kept
        pos = lo
    return start


def _expected_page_length(buf: mmap.mmap, offset: int, size: int) -> int:
    """Total length of the page that starts at ``offset``, or 0 if its header is cut."""
    if offset + 27 > size:
        return 0
    nseg = buf[offset + 26]
    if offset + 27 + nseg > size:
        return 0
    return 27 + nseg + sum(buf[offset + 27 : offset + 27 + nseg])


def _parse_vorbis_id(body: bytes) -> VorbisHeader | None:
    if len(body) < 29 or not body.startswith(b"\x01vorbis"):
        return None
    version, channels, rate, bmax, bnom, bmin = struct.unpack_from("<IBIiii", body, 7)
    return VorbisHeader(version, channels, rate, bmax, bnom, bmin)


def _parse_vendor(body: bytes) -> str | None:
    """Vendor string from a Vorbis comment header at the start of a page body."""
    if not body.startswith(b"\x03vorbis") or len(body) < 11:
        return None
    n = struct.unpack_from("<I", body, 7)[0]
    raw = body[11 : 11 + n]
    if len(raw) < n:
        return None  # the string continues on another page
    return raw.decode("utf-8", errors="replace")
