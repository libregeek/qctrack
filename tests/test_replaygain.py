"""ReplayGain 2.0 track values from the measured loudness, and the stored-gain check."""

import math

import pytest

from qctrack.core.detect import Format
from qctrack.core.factors import TrackMeasurements
from qctrack.core.loudness import LoudnessResult
from qctrack.core.replaygain import (
    REFERENCE_LUFS,
    TrackGain,
    gain_mismatch,
    stored_track_gain,
    track_gain,
)
from qctrack.core.tags import StoredGain, TagInfo


def measured(*stretches: tuple[float, float]) -> TrackMeasurements:
    """(sample peak dBFS, integrated LUFS) per stretch."""
    return TrackMeasurements(
        Format.VORBIS,
        loudness=[LoudnessResult(2, 44100, 1000, p, p, lufs, 5.0) for p, lufs in stretches],
    )


def test_gain_is_the_distance_to_minus_18_lufs() -> None:
    rg = track_gain(measured((-6.0206, -23.0)))
    assert rg is not None
    assert rg.gain_db == pytest.approx(5.0)
    assert rg.peak == pytest.approx(0.5, abs=1e-4)
    assert track_gain(measured((0.0, -8.0))) == TrackGain(REFERENCE_LUFS + 8.0, 1.0)


def test_peak_above_full_scale_is_kept() -> None:
    """Float decoders overshoot 1.0 on loud lossy files; the tag should say so."""
    rg = track_gain(measured((2.0, -9.0)))
    assert rg is not None and rg.peak == pytest.approx(1.2589, abs=1e-4)


def test_chained_stream_uses_the_loudest_stretch_and_highest_peak() -> None:
    rg = track_gain(measured((-3.0, -20.0), (-1.0, -12.0)))
    assert rg is not None
    assert rg.gain_db == pytest.approx(-6.0)
    assert rg.peak == pytest.approx(10 ** (-1 / 20))


def test_no_gain_without_a_measurement_or_for_silence() -> None:
    assert track_gain(TrackMeasurements(Format.MP3)) is None  # quick scan
    assert track_gain(measured((-math.inf, -math.inf))) is None


def test_stored_track_gain_skips_album_and_empty_values() -> None:
    tags = TagInfo(
        gains=[
            StoredGain("APEv2", "album", -5.0),
            StoredGain("ID3v2 TXXX", "track", None, 0.9),
            StoredGain("ID3v2 RVA2", "track", -4.5),
        ]
    )
    stored = stored_track_gain(tags)
    assert stored is not None and (stored.source, stored.gain_db) == ("ID3v2 RVA2", -4.5)
    assert stored_track_gain(TagInfo()) is None


def test_mismatch_is_stored_minus_measured() -> None:
    rg = TrackGain(-6.0, 1.0)
    assert gain_mismatch(rg, StoredGain("APEv2", "track", -7.5)) == pytest.approx(-1.5)
    assert gain_mismatch(None, StoredGain("APEv2", "track", -7.5)) is None
    assert gain_mismatch(rg, None) is None
