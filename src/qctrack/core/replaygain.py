"""ReplayGain 2.0 track gain, worked out from the loudness already measured (F2.08-F2.10),
and a check of the ReplayGain values stored in the file's tags.

ReplayGain 2.0 is defined on ITU-R BS.1770 loudness with a reference of -18 LUFS, so the
track gain is ``-18 - integrated loudness`` and needs no measurement of its own. Nothing is
ever written to the file: qctrack opens audio read-only (REQ-ACC-01).

Stored values written by ReplayGain 1.0 tools (Quod Libet's plugin, GStreamer's
``rganalysis``, mp3gain, foobar2000 before 1.1) use a different loudness model and usually
land within a dB or two of the 2.0 value; ``GAIN_MISMATCH_DB`` leaves room for that.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from qctrack.core.factors import TrackMeasurements
from qctrack.core.tags import StoredGain, TagInfo

#: ReplayGain 2.0 reference loudness, LUFS.
REFERENCE_LUFS = -18.0
#: A stored track gain further than this from the measured one is flagged ``gain_mismatch``.
GAIN_MISMATCH_DB = 3.0


@dataclass(frozen=True)
class TrackGain:
    """ReplayGain 2.0 track values, as a tagger would write them."""

    #: Track gain, dB.
    gain_db: float
    #: Largest absolute sample, linear (1.0 = full scale), as in ``REPLAYGAIN_TRACK_PEAK``.
    peak: float


def track_gain(m: TrackMeasurements) -> TrackGain | None:
    """Gain and peak from the measured loudness; None when not measured or silent."""
    lufs = m.integrated_lufs
    if lufs is None or not math.isfinite(lufs):
        return None
    peak_db = max(r.sample_peak_db for r in m.loudness)
    peak = 10 ** (peak_db / 20) if math.isfinite(peak_db) else 0.0
    return TrackGain(REFERENCE_LUFS - lufs, peak)


def stored_track_gain(tags: TagInfo) -> StoredGain | None:
    """The first track gain stored in a tag (ID3v2, APEv2 or Vorbis comment).

    The gain in a LAME header is left out: LAME computes it from the encoder's input,
    players rarely use it, and mp3gain or a tagger never updates it.
    """
    return next((g for g in tags.gains if g.scope == "track" and g.gain_db is not None), None)


def gain_mismatch(measured: TrackGain | None, stored: StoredGain | None) -> float | None:
    """Stored minus measured track gain in dB, when both exist."""
    if measured is None or stored is None or stored.gain_db is None:
        return None
    return stored.gain_db - measured.gain_db
