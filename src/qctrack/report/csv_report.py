"""CSV export (requirements 6.2, 6.3).

RFC 4180 through the standard ``csv`` module: UTF-8, comma delimiter, header row, CRLF line
endings, fields quoted when needed. Every file is a row, including Unsupported and Error ones.
Not-evaluated and not-applicable values are empty cells, never 0. Text that a spreadsheet
could read as a formula is prefixed with an apostrophe. The factor columns follow the
profile's catalogue, so files from different scans line up.
"""

from __future__ import annotations

import csv
import math
from collections.abc import Iterable
from datetime import datetime
from typing import TextIO

from qctrack import __version__
from qctrack.core.analyze import TrackReport
from qctrack.core.profile import OBJECTIVES, Profile
from qctrack.core.replaygain import stored_track_gain, track_gain

_IDENTITY = ["album", "title", "artist", "track_number", "file_path", "file_size_bytes"]
_FORMULA_START = ("=", "+", "-", "@", "−", "\t", "\r")
#: Loudness and ReplayGain columns, after ``bitrate_kbps``. Their values are numbers that
#: qctrack formats itself and may be negative, so they skip the formula prefix.
_LOUDNESS = ["loudness_lufs", "rg_track_gain_db", "rg_track_peak", "rg_stored_track_gain_db"]
_LOUDNESS_AT = len(_IDENTITY) + 3


def safe(text: str) -> str:
    """Neutralise a cell a spreadsheet would treat as a formula (REQ-CSV-05)."""
    return "'" + text if text.startswith(_FORMULA_START) else text


def _num(value: float | None) -> str:
    """A number with a dot as decimal separator, to one decimal, without a trailing .0."""
    return "" if value is None else f"{round(value, 1):g}"


def factor_ids(profile: Profile) -> list[str]:
    """Factor IDs in catalogue order (F1.01, F1.02, ... F3.10)."""
    return sorted(profile.factors, key=lambda f: tuple(int(x) for x in f[1:].split(".")))


def header(profile: Profile, values: bool = False) -> list[str]:
    cols = [*_IDENTITY, "codec", "bitrate_kbps", "channels", *_LOUDNESS, "duration_s", "status"]
    for f in factor_ids(profile):
        col = f.replace(".", "_")
        cols.append(f"{col}_score")
        if values:
            cols.append(f"{col}_value")
    cols += [f"{o}_score" for o in OBJECTIVES]
    cols += ["final_score", "rating", "best_copy", "action", "action_reason"]
    cols += ["gates_applied", "coverage_pct", "flags", "copy_group", "copy_rank", "message"]
    cols += ["profile", "analyzer_version", "analyzed_at"]
    return cols


def _flags(r: TrackReport) -> str:
    if r.advice is not None:
        return ";".join(r.advice.flags)
    flags = []
    if r.measurements is not None:  # scanned but not scored
        if not r.tags.formats:
            flags.append("no_tags")
        if r.tags.problems:
            flags.append("tag_problems")
    return ";".join(flags)


def _loudness(r: TrackReport) -> list[str]:
    """Integrated loudness (empty when silent or not measured), the ReplayGain 2.0 track gain
    and peak qctrack measured, and the track gain stored in the file's tags."""
    m = r.measurements
    lufs = m.integrated_lufs if m else None
    rg = track_gain(m) if m else None
    stored = stored_track_gain(r.tags) if m else None
    return [
        _num(lufs) if lufs is not None and math.isfinite(lufs) else "",
        f"{rg.gain_db:.2f}" if rg else "",
        f"{rg.peak:.6f}" if rg else "",
        f"{stored.gain_db:.2f}" if stored and stored.gain_db is not None else "",
    ]


def row(r: TrackReport, profile: Profile, analyzed_at: str, values: bool = False) -> list[str]:
    m = r.measurements
    by_factor = {f.factor: f for f in r.factors}
    cells = [
        r.tags.album,
        r.tags.title,
        r.tags.artist,
        r.tags.track_number,
        str(r.path),
        "" if r.size is None else str(r.size),
        r.detection.format.value if r.detection else "",
        _num(m.bitrate_kbps) if m else "",
        (m.channel_layout or "") if m else "",
        *_loudness(r),
        _num(m.duration_s) if m else "",
        r.score.status.value,
    ]
    for f in factor_ids(profile):
        res = by_factor.get(f)
        cells.append(_num(res.score) if res else "")
        if values:
            cells.append(res.detail if res and res.score is not None else "")
    cells += [_num(r.score.objectives.get(o)) for o in OBJECTIVES]
    cells += [
        _num(r.score.final_score),
        r.score.rating or "",
        r.advice.best_copy.value if r.advice else "",
        r.advice.action.value if r.advice else "",
        r.advice.reason if r.advice else "",
        ";".join(r.score.gates),
        _num(r.score.coverage_pct) if r.score.coverage_pct or m else "",
        _flags(r),
        "" if r.copy_group is None else str(r.copy_group),
        "" if r.copy_rank is None else str(r.copy_rank),
        r.message,
        profile.label,
        __version__,
        analyzed_at,
    ]
    numeric = range(_LOUDNESS_AT, _LOUDNESS_AT + len(_LOUDNESS))
    return [c if i in numeric else safe(c) for i, c in enumerate(cells)]


def now_iso() -> str:
    """The current time in ISO 8601 with the local time zone offset (REQ-CSV-03)."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def write_csv(
    out: TextIO,
    reports: Iterable[TrackReport],
    profile: Profile,
    *,
    values: bool = False,
    analyzed_at: str | None = None,
) -> None:
    """Write the header and one row per report to ``out``, which must have been opened with
    ``newline=""`` so the CRLF endings are written as they are."""
    stamp = analyzed_at or now_iso()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(header(profile, values))
    for r in reports:
        writer.writerow(row(r, profile, stamp, values))
