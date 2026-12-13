"""Command-line entry point."""

from __future__ import annotations

import argparse
import importlib.util
import math
import os
import shutil
import sys
from collections import Counter
from collections.abc import Iterator, Sequence
from pathlib import Path

from qctrack import __version__
from qctrack.cli.outputs import (
    check_options,
    output_options,
    report_path,
    screen_off,
    write_reports,
)
from qctrack.cli.progress import Progress
from qctrack.cli.style import RATING_STYLE, Painter, should_color
from qctrack.cli.table import format_table
from qctrack.cli.workers import DEFAULT_MEMORY_MB, DEFAULT_TIMEOUT_S, WorkerPool
from qctrack.core.advice import Level, level_from_flags
from qctrack.core.analyze import Measured, TrackReport, score_measured
from qctrack.core.cache import CacheError, ResultCache, file_key
from qctrack.core.copies import CopyGroup, apply_groups, find_duplicates, rank
from qctrack.core.detect import Detection, Format
from qctrack.core.factors import TrackMeasurements
from qctrack.core.mp3scan import Mp3Scan
from qctrack.core.oggscan import OggScan
from qctrack.core.profile import (
    Profile,
    ProfileError,
    default_profile_text,
    load_profile,
    resolve_profile,
)
from qctrack.core.replaygain import (
    REFERENCE_LUFS,
    gain_mismatch,
    stored_track_gain,
    track_gain,
)
from qctrack.core.scoring import Status, gate_legend
from qctrack.core.storage import classify, default_jobs
from qctrack.core.storage import describe as describe_storage
from qctrack.core.tags import StoredGain, TagInfo, lame_gains
from qctrack.report.csv_report import now_iso
from qctrack.report.json_report import ReportFileError, read_json

# Used only to choose which files inside a folder are worth examining. The format of
# a file is always decided from its content (REQ-FMT-04). Files named on the command
# line are examined regardless of extension.
_FOLDER_CANDIDATE_EXTENSIONS = frozenset({".mp3", ".mp2", ".ogg", ".oga", ".opus", ".spx", ".flac"})


EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE, EXIT_FATAL, EXIT_BELOW = 0, 1, 2, 3, 4
EXIT_INTERRUPTED = 130  # 128 + SIGINT, the shell convention


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _positive_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None
    if value <= 0:
        raise argparse.ArgumentTypeError("must be above 0")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qctrack", description="Audio quality scoring and fake-bitrate detection."
    )
    parser.add_argument("--version", action="version", version=f"qctrack {__version__}")
    sub = parser.add_subparsers(dest="command")
    common = output_options()
    scan = sub.add_parser("scan", parents=[common], help="analyse files and folders")
    scan.add_argument("paths", nargs="+", type=Path, help="files and folders (recursive)")
    scan.add_argument("--quick", action="store_true", help="header-only scan (pass 1)")
    scan.add_argument(
        "-j",
        "--jobs",
        type=_positive_int,
        metavar="N",
        help="parallel workers (default: one per CPU core on SSDs, two on spinning disks "
        "and network shares)",
    )
    scan.add_argument(
        "--timeout",
        type=_positive_float,
        default=DEFAULT_TIMEOUT_S,
        metavar="SECONDS",
        help=f"time budget per file (default {DEFAULT_TIMEOUT_S:g}); a slower file is an Error",
    )
    scan.add_argument(
        "--no-cache", action="store_true", help="ignore and do not update the result cache"
    )
    scan.add_argument(
        "--follow-links", action="store_true", help="follow symbolic links to folders"
    )
    scan.add_argument(
        "--duplicates",
        action="store_true",
        help="group copies of the same track (same artist and title, durations within 2 s) "
        "and say which copy to keep",
    )
    compare = sub.add_parser(
        "compare",
        parents=[common],
        help="rank copies of one track and say which to keep",
    )
    compare.add_argument("files", nargs="+", type=Path, help="two or more copies of one track")
    compare.add_argument("-j", "--jobs", type=_positive_int, metavar="N", help="parallel workers")
    compare.add_argument(
        "--timeout",
        type=_positive_float,
        default=DEFAULT_TIMEOUT_S,
        metavar="SECONDS",
        help=f"time budget per file (default {DEFAULT_TIMEOUT_S:g}); a slower file is an Error",
    )
    compare.add_argument(
        "--no-cache", action="store_true", help="ignore and do not update the result cache"
    )
    rescore = sub.add_parser(
        "rescore",
        parents=[common],
        help="score a saved report.json again with another profile, without the audio",
    )
    rescore.add_argument(
        "file",
        nargs="?",
        type=Path,
        help="report.json to read (default: report.json in the output folder)",
    )
    rescore.add_argument(
        "--duplicates", action="store_true", help="group copies of the same track, as for scan"
    )
    profile = sub.add_parser("profile", help="scoring profiles")
    psub = profile.add_subparsers(dest="profile_command", required=True)
    psub.add_parser("show-default", help="print the default profile")
    check = psub.add_parser("validate", help="check a profile file")
    check.add_argument("file", type=Path, help="profile to check")
    return parser


def discover(paths: Sequence[Path], follow_links: bool) -> Iterator[Path]:
    for p in paths:
        if p.is_dir():
            seen: set[tuple[int, int]] = set()  # real folders entered, to stop link loops
            for root, dirs, files in os.walk(p, followlinks=follow_links):
                dirs.sort()
                if follow_links:
                    try:
                        st = os.stat(root)
                    except OSError:
                        dirs.clear()
                        continue
                    if (st.st_dev, st.st_ino) in seen:
                        dirs.clear()
                        continue
                    seen.add((st.st_dev, st.st_ino))
                for name in sorted(files):
                    if Path(name).suffix.lower() in _FOLDER_CANDIDATE_EXTENSIONS:
                        yield Path(root) / name
        else:
            yield p


def describe(d: Detection) -> str:
    if d.supported:
        return d.format.value
    if d.ogg_streams and d.format.supported:
        names = ", ".join(s.value for s in d.ogg_streams)
        return f"Unsupported (multiplexed Ogg: {names})"
    if d.format is Format.UNKNOWN:
        return "Unsupported (unknown format)"
    if d.format.later:
        return f"Unsupported ({d.format.value}; supported in a later release)"
    return f"Unsupported ({d.format.value})"


def _mp3_lines(r: Mp3Scan) -> list[str]:
    if r.frame_count == 0:
        return ["no MPEG audio frames found"]
    br = f"{r.average_bitrate_kbps:.0f} kbps avg"
    if r.mode.value == "VBR":
        lo, hi = min(r.bitrate_histogram), max(r.bitrate_histogram)
        br += f" ({lo}-{hi} kbps)"
    lines = [
        f"codec: {r.codec}, {r.sample_rate} Hz, {r.channel_mode}",
        f"bitrate: {br}, mode {r.mode.value}",
    ]
    enc = r.encoder or "none stored"
    if r.lame:
        extra = [x for x in (r.lame.preset_name, f"{r.lame.vbr_method}") if x]
        enc += f" ({', '.join(extra)})"
        lines.append(f"encoder: {enc}")
        lowpass = f"{r.lame.lowpass_hz} Hz" if r.lame.lowpass_hz else "none declared"
        lines.append(f"lowpass: {lowpass}")
    else:
        lines.append(f"encoder: {enc}")
    counted = f"counted {r.counted_duration_s:.2f} s ({r.frame_count} frames)"
    if r.declared_frames is None or r.declared_duration_s is None:
        lines.append(f"length: {counted}; none declared")
    else:
        mism = (r.length_mismatch or 0) * 100
        lines.append(
            f"length: declared {r.declared_duration_s:.2f} s ({r.declared_frames} frames), "
            f"{counted}, mismatch {mism:.2f}%"
        )
    lines.append(
        f"structure: {r.sync_losses} sync losses, {r.unidentified_bytes} unidentified bytes "
        f"({r.unidentified_fraction * 100:.3f}%), truncated: "
        f"{'yes, ' + str(r.truncated_bytes) + ' bytes missing' if r.truncated else 'no'}"
    )
    if r.missing_frames:
        lines.append(f"declared but missing: {r.missing_frames} frames ({r.missing_s or 0:.2f} s)")
    if r.zero_tail_bytes:
        lines.append(_zero_tail_line(r.zero_tail_bytes, r.zero_tail_s))
    if r.metadata_bytes:
        meta = ", ".join(f"{k} {v}" for k, v in sorted(r.metadata_bytes.items()))
        lines.append(f"metadata bytes: {meta}")
    return lines


def _ogg_lines(r: OggScan) -> list[str]:
    lines: list[str] = []
    layout = f"{len(r.streams)} stream(s) in {r.link_count} link(s)"
    if r.chained:
        layout += ", chained"
    if r.multiplexed:
        layout += ", multiplexed"
    lines.append(f"layout: {layout}, {r.pages} pages")
    for s in r.vorbis_streams:
        v = s.vorbis
        if v is None:
            continue
        nominal = (
            f"{v.bitrate_nominal // 1000} kbps nominal" if v.bitrate_nominal > 0 else "no nominal"
        )
        dur = s.duration_s or 0.0
        lines.append(
            f"vorbis {s.serial:#x}: version {v.version}, {v.rate} Hz, {v.channels} ch, "
            f"{nominal}, {dur:.2f} s"
        )
        lines.append(f"  encoder: {s.vendor or 'none stored'}")
    lines.append(f"bitrate: {r.average_bitrate_kbps:.0f} kbps avg, length {r.duration_s:.2f} s")
    lines.append(
        f"structure: {r.crc_failures} CRC failures, {r.lost_pages} lost pages, "
        f"{r.sequence_errors} sequence errors, {r.orphan_pages} orphan pages, "
        f"{r.granule_backwards} granule reversals"
    )
    lines.append(
        f"unidentified: {r.unidentified_bytes} bytes ({r.unidentified_fraction * 100:.3f}%), "
        f"truncated: {'yes, ' + str(r.truncated_bytes) + ' bytes missing' if r.truncated else 'no'}"
        f", end-of-stream flag: {'set' if r.last_ended else 'missing'}"
    )
    if r.zero_tail_bytes:
        lines.append(_zero_tail_line(r.zero_tail_bytes, r.zero_tail_s))
    return lines


def _zero_tail_line(n: int, seconds: float) -> str:
    return f"zero-filled tail: {n} bytes at the end (about {seconds:.1f} s of audio never written)"


def _tag_lines(t: TagInfo, lame_gain: list[StoredGain]) -> list[str]:
    lines = [f"tags: {', '.join(t.formats) if t.formats else 'none'}"]
    if t.formats:
        shown = [
            f"{label} {value}"
            for label, value in (
                ("title", t.title),
                ("artist", t.artist),
                ("album", t.album),
                ("track", t.track_number),
            )
        ]
        lines.append("  " + ", ".join(shown))
        if t.pictures:
            lines.append(f"  pictures: {t.pictures} ({t.picture_bytes} bytes)")
    gains = t.gains + lame_gain
    if gains:
        for g in gains:
            gain = f"{g.gain_db:+.2f} dB" if g.gain_db is not None else "no gain"
            peak = f", peak {g.peak:.6f}" if g.peak else ""
            lines.append(f"  stored gain ({g.source}, {g.scope}): {gain}{peak}")
    else:
        lines.append("  stored gain: none")
    if t.problems:
        lines.append("  tag problems: " + "; ".join(t.problems))
    return lines


def _loudness_lines(m: TrackMeasurements, tags: TagInfo, level: Level | None) -> list[str]:
    """Integrated loudness and the ReplayGain 2.0 track values qctrack measured, next to the
    stored track gain (nothing is written to the file)."""
    lufs = m.integrated_lufs
    if lufs is None:
        return ["loudness: not measured (quick scan)"]
    lines = [f"loudness: {_lufs_cell(lufs)} LUFS" if math.isfinite(lufs) else "loudness: silent"]
    if level is not None and level is not Level.OK and math.isfinite(lufs):
        lines[0] += f" ({level.value} for players without ReplayGain)"
    rg = track_gain(m)
    if rg is not None:
        lines.append(
            f"  ReplayGain 2.0 (measured, {REFERENCE_LUFS:g} LUFS reference): "
            f"track gain {rg.gain_db:+.2f} dB, peak {rg.peak:.6f}"
        )
    stored = stored_track_gain(tags)
    diff = gain_mismatch(rg, stored)
    if stored is not None and diff is not None:
        lines.append(f"  stored track gain ({stored.source}) differs by {diff:+.2f} dB")
    return lines


def _factor_lines(report: TrackReport, paint: Painter) -> list[str]:
    lines = [paint("factors:", "bold")]
    for f in report.factors:
        score = f"{f.score:5.1f}" if f.score is not None else "  n/e"
        name = f.verdict.value if f.verdict else "-"
        verdict = paint.verdict(f"{name:<4}", name)
        lines.append(f"  {paint(f.factor, 'dim')}  {score}  {verdict}  {f.detail}")
    s = report.score
    objs = ", ".join(f"{k} {v:.1f}" if v is not None else f"{k} -" for k, v in s.objectives.items())
    lines.append(f"objectives: {objs}; coverage {s.coverage_pct:.0f}%")
    if report.advice is not None:
        a = report.advice
        lines.append(f"best copy: {a.best_copy.value}")
        lines.append(f"action: {a.action.value}" + (f" ({a.reason})" if a.reason else ""))
        if a.flags:
            lines.append(f"flags: {', '.join(a.flags)}")
    return lines


def _table_row(report: TrackReport) -> tuple[list[str], str, str]:
    """Table cells (file, album, title, bitrate, channels, loudness, level, ReplayGain,
    score, rating, action, gates), a note for the Notes column, and a tone (the rating
    letter, or ``error``, ``unsupported`` or ``unscored``)."""
    s = report.score
    tags = report.tags
    m = report.measurements
    kbps = m.bitrate_kbps if m else None
    head = [str(report.path), tags.album, tags.title, f"{kbps:.0f}" if kbps is not None else ""]
    head.append((m.channel_layout or "") if m else "")
    rg = track_gain(m) if m else None
    level = _level(report)
    head += [
        _lufs_cell(m.integrated_lufs if m else None),
        level.value if level is not None and level is not Level.OK else "",
        f"{rg.gain_db:+.1f}" if rg else "",
    ]
    if s.status is Status.ERROR:
        return [*head, "-", "-", "", ""], _short_error(report.message), "error"
    if s.status is Status.UNSUPPORTED:
        return [*head, "-", "-", "", ";".join(s.gates)], "unsupported", "unsupported"
    if s.final_score is None or s.rating is None:
        return [*head, "-", "-", "", ""], "unscored", "unscored"
    rating = s.rating + ("*" if s.status is Status.PROVISIONAL else "")
    action = report.advice.action.value if report.advice else ""
    return [*head, f"{s.final_score:.1f}", rating, action, ";".join(s.gates)], "", s.rating


#: Short Notes-column labels for error messages, by the start of the message; the full
#: message is listed under the table (``_note_details``).
_SHORT_ERRORS = (
    ("No such file", "no such file"),
    ("Permission denied", "permission denied"),
    ("Is a directory", "is a directory"),
    ("worker crashed", "worker crashed"),
    ("timed out", "timed out"),
    ("out of memory", "out of memory"),
)


def _short_error(message: str) -> str:
    return next((short for start, short in _SHORT_ERRORS if message.startswith(start)), "error")


def _note_details(reports: Sequence[TrackReport], paint: Painter) -> list[str]:
    """One line per file with a note: the format of an Unsupported file, or the full error
    message. Printed after the gate legend."""
    lines = []
    for r in reports:
        s = r.score
        if s.status is Status.ERROR:
            detail = r.message or "could not be analysed"
            lines.append(f"  {r.path}: {paint(detail, 'red')}")
        elif s.status is Status.UNSUPPORTED and r.detection is not None:
            fmt = describe(r.detection).removeprefix("Unsupported (").removesuffix(")")
            lines.append(f"  {r.path}: {paint('unsupported', 'cyan')}, {fmt}")
        elif s.status is Status.UNSCORED:
            lines.append(f"  {r.path}: {paint('unscored', 'cyan')}, no weighted factor evaluated")
    return [paint("Notes:", "bold"), *lines] if lines else []


def _lufs_cell(lufs: float | None) -> str:
    """Integrated loudness to one decimal; ``silent`` when nothing passes the gate, empty
    when not measured (quick scan, Unsupported, Error)."""
    if lufs is None:
        return ""
    return f"{lufs:.1f}" if math.isfinite(lufs) else "silent"


_FILE = 0
_KBPS, _CHANNELS, _LUFS, _LEVEL, _RG, _SCORE, _GRADE, _ACTION, _GATES, _NOTES = range(3, 13)


def _bitrate_verdict(report: TrackReport) -> str:
    """F1.01's verdict, which colours the kbps cell: green for the High band, yellow for
    Medium and Low, red for Very low (MP3); the Vorbis curve's Pass, Warn and Fail. It
    already judges a mono file at twice its bitrate and a LAME V0-V2 preset as High."""
    f = next((f for f in report.factors if f.factor == "F1.01"), None)
    return f.verdict.value if f is not None and f.verdict is not None else ""


def _level(report: TrackReport) -> Level | None:
    """Loudness level from the advice flags; None when not measured."""
    m = report.measurements
    if m is None or m.integrated_lufs is None or report.advice is None:
        return None
    return level_from_flags(report.advice.flags)


def _print_table(reports: Sequence[TrackReport], paint: Painter) -> None:
    rows, notes, tones = zip(*(_table_row(r) for r in reports), strict=True)
    headers = ["File", "Album", "Title", "kbps", "Channels", "LUFS", "Level", "RG", "Score"]
    headers.append("Grade")
    headers += ["Action", "Gates"]
    table = [list(r) for r in rows]
    flags = [r.advice.flags if r.advice is not None else () for r in reports]
    off_level = [_level(r) not in (None, Level.OK) for r in reports]
    bitrate = [_bitrate_verdict(r) for r in reports]
    if any(notes):
        headers.append("Notes")
        table = [[*r, n] for r, n in zip(table, notes, strict=True)]
    fancy = sys.stdout.isatty() and (sys.stdout.encoding or "").lower().replace("-", "") == "utf8"

    def style(col: int, row: int, text: str) -> str:
        if col == -1:
            return paint(text, "dim")  # the rule under the header
        if row == -1:
            return paint(text, "bold")
        tone = tones[row]
        if col == _FILE:  # quiet folder, readable file name
            folder, slash, name = text.rpartition("/")
            return paint(folder + slash, "dim") + name
        if col == _SCORE:
            hue = [c for c in RATING_STYLE.get(tone, ()) if c != "bold"]
            return paint(text, *hue)  # same hue as the rating, but the badge stays bolder
        if col == _GRADE:
            return paint.rating(text, tone) if tone in RATING_STYLE else paint(text, "dim")
        if col == _KBPS and bitrate[row]:
            return paint.verdict(text, bitrate[row])
        if col in (_LUFS, _LEVEL) and off_level[row]:
            return paint(text, "yellow")
        if col == _RG and "gain_mismatch" in flags[row]:
            return paint(text, "yellow")
        if col == _GATES:
            return paint(text, "yellow")
        if col == _ACTION:
            return paint.action(text)
        if col == _NOTES:
            return paint(text, "red") if tone == "error" else paint(text, "cyan")
        return text

    width = shutil.get_terminal_size().columns if sys.stdout.isatty() else None
    # The file path is never shortened, so it can be copied from the screen; Album and
    # Title give up width instead. Notes are short labels; the details follow the table.
    shrink = [1, 2]
    for line in format_table(
        headers,
        table,
        right=[_KBPS, _LUFS, _RG, _SCORE],
        shrink=shrink,
        max_width=width,
        style=style,
        rule_char="─" if fancy else "-",
    ):
        print(line)
    if any(r.score.status is Status.PROVISIONAL for r in reports):
        print(
            paint("* provisional: less than the required share of the weight was evaluated", "dim")
        )


def _summary(reports: Sequence[TrackReport], paint: Painter | None = None) -> str:
    paint = paint or Painter(False)
    ratings: Counter[str] = Counter()
    other: Counter[Status] = Counter()
    for r in reports:
        if r.score.rating:
            ratings[r.score.rating] += 1
        if r.score.status in (Status.UNSUPPORTED, Status.ERROR, Status.UNSCORED):
            other[r.score.status] += 1

    def count(letter: str) -> str:
        text = f"{letter} {ratings[letter]}"
        return paint.rating(text, letter) if ratings[letter] else paint(text, "dim")

    graded = ", ".join(count(k) for k in "ABCDF")
    provisional = sum(1 for r in reports if r.score.status is Status.PROVISIONAL)
    errors = other[Status.ERROR]
    err_text = f"errors {errors}"
    line = (
        f"{paint(f'{len(reports)} files:', 'bold')} {graded}; provisional {provisional}, "
        f"unsupported {other[Status.UNSUPPORTED]}, "
        f"{paint(err_text, 'red') if errors else err_text}"
    )
    actions = Counter(r.advice.action for r in reports if r.advice is not None)
    if not actions:
        return line
    listed = ", ".join(
        paint.action(f"{a.value} {actions[a]}", a.value)
        for a in sorted(actions, key=lambda a: a.priority)
    )
    return f"{line}\n{paint('Actions:', 'bold')} {listed}"


def _loudness_summary(
    reports: Sequence[TrackReport], profile: Profile, paint: Painter
) -> str | None:
    """How many tracks sit inside the profile's loudness range; None when none was measured."""
    levels = Counter(lv for r in reports if (lv := _level(r)) is not None)
    if not levels:
        return None
    a = profile.advice
    lo, hi = float(a["quiet_below_lufs"]), float(a["loud_above_lufs"])
    very = float(a["very_quiet_below_lufs"])
    parts = [f"{levels[Level.OK]} within {lo:g} to {hi:g} LUFS"]
    for level, limit in (
        (Level.LOUD, f"above {hi:g}"),
        (Level.QUIET, f"{very:g} to {lo:g}"),
        (Level.VERY_QUIET, f"below {very:g}, or silent"),
    ):
        if levels[level]:
            text = f"{level.value} {levels[level]} ({limit})"
            parts.append(paint(text, "yellow"))
    return f"{paint('Loudness:', 'bold')} " + ", ".join(parts)


def _legend(reports: Sequence[TrackReport], profile: Profile, paint: Painter) -> str | None:
    """A line explaining the gates that appear in ``reports``; None when there are none."""
    used = sorted({g for r in reports for g in r.score.gates})
    if not used:
        return None
    meaning = gate_legend(profile)
    items = "; ".join(f"{paint(g, 'yellow')} {meaning[g]}" for g in used)
    return f"{paint('Gates:', 'bold')} {items}"


def _print_groups(groups: Sequence[CopyGroup], paint: Painter) -> None:
    """The copy groups of ``compare`` or ``--duplicates``: the copy to keep, then the rest
    in rank order."""
    if not groups:
        return
    print()
    print(paint("Copy groups:", "bold"))
    for g in groups:
        note = " (likely different masters)" if g.different_masters else ""
        print(f"  {g.number}. {g.summary}{note}")
        for r in g.members:
            action = r.advice.action.value if r.advice else ""
            score = f"{r.score.final_score:.1f}" if r.score.final_score is not None else "-"
            print(
                f"     {r.copy_rank}. {r.path}  {score} {r.score.rating or ''}  "
                + paint.action(action)
            )


def _print_details(report: TrackReport, paint: Painter) -> None:
    m = report.measurements
    if m is None:
        return
    if m.mp3 is not None:
        lines = _mp3_lines(m.mp3)
        lame_gain = lame_gains(m.mp3.lame) if m.mp3.lame else []
    else:
        assert m.ogg is not None
        lines, lame_gain = _ogg_lines(m.ogg), []
    lines += _tag_lines(report.tags, lame_gain) + _loudness_lines(m, report.tags, _level(report))
    lines += _factor_lines(report, paint)
    print(paint(str(report.path), "bold"))
    for line in lines:
        print(f"    {line}")
    print()


def _open_cache(disabled: bool) -> ResultCache | None:
    if disabled:
        return None
    try:
        return ResultCache()
    except CacheError as e:
        print(f"qctrack: warning: {e}; continuing without the cache", file=sys.stderr)
        return None


def _from_cache(
    cache: ResultCache | None,
    files: Sequence[Path],
    quick: bool,
    profile: Profile,
    reports: dict[int, TrackReport],
    spectrograms: bool = False,
) -> list[tuple[int, tuple[str, int, int] | None]]:
    """Fill ``reports`` from the cache; return the (file index, cache key) still to analyse."""
    todo: list[tuple[int, tuple[str, int, int] | None]] = []
    for i, path in enumerate(files):
        hit = cache.get(path, quick, spectrograms) if cache is not None else None
        if hit is not None:
            if not spectrograms and hit.measurements is not None:
                hit.measurements.spectrogram = None  # not asked for: keep reports small
            reports[i] = score_measured(hit, profile)
        else:
            todo.append((i, file_key(path) if cache is not None else None))
    return todo


def _store(
    cache: ResultCache, key: tuple[str, int, int], quick: bool, measured: Measured
) -> ResultCache | None:
    """Save one result. If the cache fails, say so once and carry on without it."""
    try:
        cache.put(key, quick, measured)
    except CacheError as e:
        print(f"qctrack: warning: {e}; continuing without the cache", file=sys.stderr)
        cache.close()
        return None
    return cache


def _print_screen(
    reports: Sequence[TrackReport], profile: Profile, paint: Painter, verbose: bool
) -> None:
    if reports:
        _print_table(reports, paint)
        print()
    if verbose:
        for report in reports:
            _print_details(report, paint)
    print(_summary(reports, paint))
    loudness = _loudness_summary(reports, profile, paint)
    if loudness:
        print(loudness)
    legend = _legend(reports, profile, paint)
    if legend:
        print(legend)
    for line in _note_details(reports, paint):
        print(line)


def _scan(args: argparse.Namespace) -> int:
    problem = check_options(args)
    if problem:
        print(f"qctrack: {problem}", file=sys.stderr)
        return EXIT_USAGE
    try:
        profile = resolve_profile(args.profile)
    except ProfileError as e:
        print(f"qctrack: {e}", file=sys.stderr)
        return EXIT_USAGE
    reports = _analyse(args, args.paths, profile)
    if isinstance(reports, int):
        return reports
    groups = find_duplicates(reports, profile) if args.duplicates else []
    apply_groups(groups)
    return _finish(args, reports, profile, analyzed_at=now_iso(), quick=args.quick, groups=groups)


def _compare(args: argparse.Namespace) -> int:
    problem = check_options(args)
    if problem:
        print(f"qctrack: {problem}", file=sys.stderr)
        return EXIT_USAGE
    if len(args.files) < 2:
        print("qctrack: compare needs at least two files", file=sys.stderr)
        return EXIT_USAGE
    folders = [str(p) for p in args.files if p.is_dir()]
    if folders:
        print(f"qctrack: compare takes files, not folders: {folders[0]}", file=sys.stderr)
        return EXIT_USAGE
    try:
        profile = resolve_profile(args.profile)
    except ProfileError as e:
        print(f"qctrack: {e}", file=sys.stderr)
        return EXIT_USAGE
    args.quick, args.follow_links = False, False
    reports = _analyse(args, args.files, profile)
    if isinstance(reports, int):
        return reports
    group = rank(reports, profile)
    for warning in group.warnings:
        print(f"qctrack: warning: {warning}", file=sys.stderr)
    groups = [group] if len(group.members) >= 2 else []
    apply_groups(groups)
    return _finish(args, reports, profile, analyzed_at=now_iso(), quick=False, groups=groups)


def _analyse(
    args: argparse.Namespace, paths: Sequence[Path], profile: Profile
) -> list[TrackReport] | int:
    """Passes 1-3 for every file under ``paths``, through the cache and the worker pool.
    Returns the reports in discovery order, or an exit code when interrupted or refused."""
    spectrograms = args.spectrograms
    if spectrograms and args.quick:
        print(
            "qctrack: warning: --spectrograms needs a full scan; ignored with --quick",
            file=sys.stderr,
        )
        spectrograms = False
    if spectrograms and importlib.util.find_spec("PIL") is None:
        print("qctrack: --spectrograms needs Pillow (install python3-pillow)", file=sys.stderr)
        return EXIT_USAGE
    files = list(discover(paths, args.follow_links))
    by_index: dict[int, TrackReport] = {}
    jobs = args.jobs
    if jobs is None:
        kinds = [classify(p) for p in paths]
        jobs = default_jobs(kinds)
        if args.verbose:
            print(f"qctrack: {jobs} worker(s), storage: {describe_storage(kinds)}", file=sys.stderr)
    cache = _open_cache(args.no_cache)
    try:
        todo = _from_cache(cache, files, args.quick, profile, by_index, spectrograms)
        progress = Progress(len(todo), sys.stderr)
        progress.enabled = progress.enabled and not args.silent
        try:
            with WorkerPool(
                jobs,
                quick=args.quick,
                spectrograms=spectrograms,
                timeout_s=args.timeout,
                memory_mb=DEFAULT_MEMORY_MB,
            ) as pool:
                for result in pool.run([files[i] for i, _ in todo], progress.update):
                    index, key = todo[result.index]
                    measured = result.measured or Measured(files[index], error=result.error)
                    by_index[index] = score_measured(measured, profile)
                    if cache is not None and key is not None and result.measured is not None:
                        cache = _store(cache, key, args.quick, measured)
        finally:
            progress.done()
    except KeyboardInterrupt:
        # Every finished result is already committed; a rerun picks up from here.
        print(
            f"qctrack: interrupted after {len(by_index)} of {len(files)} file(s); "
            "run the same command again to resume",
            file=sys.stderr,
        )
        return EXIT_INTERRUPTED
    finally:
        if cache is not None:
            cache.close()
    return [by_index[i] for i in sorted(by_index)]  # discovery order


def _finish(
    args: argparse.Namespace,
    reports: Sequence[TrackReport],
    profile: Profile,
    *,
    analyzed_at: str,
    quick: bool,
    groups: Sequence[CopyGroup] = (),
) -> int:
    """Screen output, report files and the exit code, for ``scan``, ``compare`` and
    ``rescore``."""
    paint = Painter(should_color(args.color, sys.stdout))
    if not screen_off(args):
        _print_screen(reports, profile, paint, args.verbose)
        _print_groups(groups, paint)
    try:
        write_reports(args, reports, profile, analyzed_at=analyzed_at, quick=quick)
    except OSError as e:
        where = f"{e.filename}: " if e.filename else ""
        print(f"qctrack: cannot write report: {where}{e.strerror or e}", file=sys.stderr)
        return EXIT_FATAL
    problems = any(r.score.status in (Status.UNSUPPORTED, Status.ERROR) for r in reports)
    if args.fail_below is not None:
        below = [
            r
            for r in reports
            if r.score.final_score is not None and r.score.final_score < args.fail_below
        ]
        if below:
            # Takes precedence over code 1: the caller asked for this check by name.
            print(
                f"qctrack: {len(below)} track(s) scored below {args.fail_below:g}",
                file=sys.stderr,
            )
            return EXIT_BELOW
    return EXIT_PROBLEMS if problems else EXIT_OK


def _rescore(args: argparse.Namespace) -> int:
    problem = check_options(args)
    if problem:
        print(f"qctrack: {problem}", file=sys.stderr)
        return EXIT_USAGE
    try:
        profile = resolve_profile(args.profile)
    except ProfileError as e:
        print(f"qctrack: {e}", file=sys.stderr)
        return EXIT_USAGE
    source = args.file or report_path("", "report.json", args.output_dir)
    try:
        saved = read_json(source)
    except ReportFileError as e:
        print(f"qctrack: {e}", file=sys.stderr)
        return EXIT_USAGE
    if args.spectrograms and not any(
        t.measurements is not None and t.measurements.spectrogram for t in saved.tracks
    ):
        print(
            "qctrack: warning: the report holds no spectrograms; scan with --spectrograms "
            "and --json first",
            file=sys.stderr,
        )
    reports = [score_measured(m, profile) for m in saved.tracks]
    groups = find_duplicates(reports, profile) if args.duplicates else []
    apply_groups(groups)
    return _finish(
        args, reports, profile, analyzed_at=saved.analyzed_at, quick=saved.quick, groups=groups
    )


def _profile(args: argparse.Namespace) -> int:
    if args.profile_command == "show-default":
        sys.stdout.write(default_profile_text())
        return 0
    try:
        profile = load_profile(args.file)
    except ProfileError as e:
        print(f"qctrack: {e}", file=sys.stderr)
        return EXIT_USAGE
    print(f"{args.file}: OK ({profile.label}, sha256 {profile.content_hash[:12]})")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)  # a usage error exits with code 2
    try:
        if args.command == "scan":
            return _scan(args)
        if args.command == "rescore":
            return _rescore(args)
        if args.command == "compare":
            return _compare(args)
        if args.command == "profile":
            return _profile(args)
    except BrokenPipeError:
        # The reader went away (``| head``). Keep Python from complaining again at exit.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return EXIT_FATAL
    except Exception as e:  # last resort: report, do not dump a traceback
        print(f"qctrack: fatal error: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_FATAL
    parser.print_usage(sys.stderr)
    return EXIT_USAGE
