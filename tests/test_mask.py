"""WaveformMask: tolerance envelope around a golden trace, pass/fail per capture."""

import json

import numpy as np
import pytest

from scpi_control.mask import WaveformMask
from scpi_control.waveform import WaveformData

DT = 1e-6


def wave(voltage, t0=0.0, dt=DT, channel=1):
    voltage = np.asarray(voltage, dtype=float)
    return WaveformData(time=t0 + np.arange(len(voltage)) * dt, voltage=voltage, channel=channel)


def step(edge_index, n=100):
    v = np.zeros(n)
    v[edge_index:] = 1.0
    return wave(v)


# ---- verdict ---------------------------------------------------------------


def test_reference_passes_its_own_mask():
    ref = step(50)
    result = WaveformMask.from_waveform(ref, voltage_tolerance=0.1).test(ref)
    assert result.passed
    assert result.violation_count == 0
    assert result.worst_excursion == 0.0
    assert result.worst_time is None
    assert result.intervals == ()
    assert result.samples_tested == 100


@pytest.mark.parametrize("delta", [0.2, -0.2])
def test_excursion_outside_voltage_tolerance_fails_and_is_located(delta):
    ref = wave(np.zeros(100))
    bad = np.zeros(100)
    bad[10:13] = delta
    bad[40] = 2 * delta
    result = WaveformMask.from_waveform(ref, voltage_tolerance=0.1).test(wave(bad))
    assert not result.passed
    assert result.violation_count == 4
    assert result.worst_excursion == pytest.approx(0.3)  # 0.4 V against a 0.1 V limit
    assert result.worst_time == pytest.approx(40 * DT)
    assert result.intervals == (pytest.approx((10 * DT, 12 * DT)), pytest.approx((40 * DT, 40 * DT)))


def test_value_exactly_on_the_limit_passes():
    mask = WaveformMask.from_waveform(wave(np.zeros(10)), voltage_tolerance=0.5)
    assert mask.test(wave(np.full(10, 0.5))).passed


def test_edge_shift_within_time_tolerance_passes():
    mask = WaveformMask.from_waveform(step(50), voltage_tolerance=0.1, time_tolerance=3 * DT)
    assert mask.test(step(53)).passed
    assert mask.test(step(47)).passed


def test_edge_shift_beyond_time_tolerance_fails():
    mask = WaveformMask.from_waveform(step(50), voltage_tolerance=0.1, time_tolerance=3 * DT)
    assert mask.test(step(54)).violation_count == 1
    assert mask.test(step(46)).violation_count == 1


def test_edge_shift_fails_without_time_tolerance():
    mask = WaveformMask.from_waveform(step(50), voltage_tolerance=0.1)
    assert not mask.test(step(51)).passed


def test_glitch_between_mask_samples_is_caught():
    mask = WaveformMask.from_waveform(wave(np.zeros(100)), voltage_tolerance=0.1)
    fine = np.zeros(991)
    fine[105] = 1.0  # falls between two mask samples
    result = mask.test(wave(fine, dt=DT / 10))
    assert result.violation_count == 1


def test_samples_outside_the_mask_span_are_not_judged():
    mask = WaveformMask.from_waveform(wave(np.zeros(100)), voltage_tolerance=0.1)
    longer = np.zeros(120)
    longer[:10] = 5.0
    longer[110:] = 5.0
    result = mask.test(wave(longer, t0=-10 * DT))
    assert result.passed
    assert result.samples_tested == 100


# ---- refusing to give a meaningless verdict --------------------------------


@pytest.mark.parametrize("t0, n", [(0.0, 50), (20 * DT, 100), (1.0, 100)])
def test_capture_not_covering_the_mask_is_an_error(t0, n):
    mask = WaveformMask.from_waveform(wave(np.zeros(100)), voltage_tolerance=0.1)
    with pytest.raises(ValueError, match="cover"):
        mask.test(wave(np.zeros(n), t0=t0))


@pytest.mark.parametrize("bad", [np.nan, np.inf])
def test_non_finite_capture_is_an_error_not_a_pass(bad):
    mask = WaveformMask.from_waveform(wave(np.zeros(10)), voltage_tolerance=0.1)
    voltage = np.zeros(10)
    voltage[3] = bad
    with pytest.raises(ValueError, match="finite"):
        mask.test(wave(voltage))


def test_non_finite_reference_is_rejected():
    with pytest.raises(ValueError, match="finite"):
        WaveformMask.from_waveform(wave([0.0, np.nan, 0.0]), voltage_tolerance=0.1)


@pytest.mark.parametrize("volts, seconds", [(-0.1, 0.0), (0.1, -1e-6), (np.nan, 0.0), (0.1, np.inf)])
def test_bad_tolerances_are_rejected(volts, seconds):
    with pytest.raises(ValueError, match="tolerance"):
        WaveformMask.from_waveform(wave(np.zeros(10)), voltage_tolerance=volts, time_tolerance=seconds)


def test_reference_needs_at_least_two_samples():
    with pytest.raises(ValueError, match="samples"):
        WaveformMask.from_waveform(wave([0.0]), voltage_tolerance=0.1)


def test_mask_cannot_be_mutated_through_its_arrays():
    mask = WaveformMask.from_waveform(wave(np.zeros(10)), voltage_tolerance=0.1)
    with pytest.raises(ValueError):
        mask.upper[0] = 99.0


@pytest.mark.parametrize("factor", [1.25, 2, 30])
def test_capture_sampled_more_coarsely_than_the_mask_is_an_error(factor):
    mask = WaveformMask.from_waveform(wave(np.zeros(100)), voltage_tolerance=0.1)
    coarse = wave(np.zeros(int(99 / factor) + 2), dt=DT * factor)
    with pytest.raises(ValueError, match="coarse"):
        mask.test(coarse)


def test_capture_with_a_hole_in_it_is_an_error():
    mask = WaveformMask.from_waveform(wave(np.zeros(100)), voltage_tolerance=0.1)
    time = np.delete(np.arange(100) * DT, slice(40, 60))
    holed = WaveformData(time=time, voltage=np.zeros(len(time)), channel=1)
    with pytest.raises(ValueError, match="coarse"):
        mask.test(holed)


def clipped(voltage, count=1):
    captured = wave(voltage)
    captured.rail_samples = count
    return captured


def test_clipped_capture_cannot_pass():
    mask = WaveformMask.from_waveform(wave(np.full(10, 4.9)), voltage_tolerance=0.5)
    with pytest.raises(ValueError, match="clipped"):
        mask.test(clipped(np.full(10, 5.08)))


def test_clipped_capture_that_already_violates_the_mask_still_fails():
    mask = WaveformMask.from_waveform(wave(np.zeros(10)), voltage_tolerance=0.5)
    assert not mask.test(clipped(np.full(10, 5.08))).passed


def test_clipped_reference_is_rejected():
    with pytest.raises(ValueError, match="clipped"):
        WaveformMask.from_waveform(clipped(np.zeros(10)), voltage_tolerance=0.1)


# ---- files -----------------------------------------------------------------


def test_save_load_roundtrip(tmp_path):
    path = tmp_path / "m.npz"
    mask = WaveformMask.from_waveform(step(50), voltage_tolerance=0.1, time_tolerance=2 * DT)
    mask.save(path)
    loaded = WaveformMask.load(path)
    np.testing.assert_array_equal(loaded.time, mask.time)
    np.testing.assert_array_equal(loaded.lower, mask.lower)
    np.testing.assert_array_equal(loaded.upper, mask.upper)
    assert (loaded.voltage_tolerance, loaded.time_tolerance, loaded.channel) == (0.1, 2 * DT, 1)


def test_loading_a_plain_waveform_file_as_a_mask_is_a_clear_error(tmp_path):
    path = tmp_path / "cap.npz"
    np.savez(path, time=np.arange(3.0), voltage=np.zeros(3))
    with pytest.raises(ValueError, match="not a mask file"):
        WaveformMask.load(path)


def test_loading_an_inverted_mask_is_rejected(tmp_path):
    path = tmp_path / "bad.npz"
    meta = json.dumps({"format": "scpi-mask", "version": 1, "voltage_tolerance": 0.1, "time_tolerance": 0.0, "channel": 1})
    np.savez(path, time=np.arange(3.0), lower=np.ones(3), upper=np.zeros(3), meta_json=meta)
    with pytest.raises(ValueError, match="lower"):
        WaveformMask.load(path)


def on_channel(channel):
    voltage = np.zeros(100)
    voltage[50:] = 1.0
    return wave(voltage, channel=channel)


# ---- channels --------------------------------------------------------------


def test_capture_from_another_channel_is_an_error_not_a_verdict():
    mask = WaveformMask.from_waveform(step(50), voltage_tolerance=0.1, time_tolerance=2 * DT)  # channel 1
    with pytest.raises(ValueError, match="channel 2.*channel 1"):
        mask.test(on_channel(2))


@pytest.mark.parametrize("name", [1, "1", "C1", "CH1"])
def test_channel_spellings_of_the_same_channel_match(name):
    mask = WaveformMask.from_waveform(step(50), voltage_tolerance=0.1, time_tolerance=2 * DT)
    assert mask.test(on_channel(name)).passed


def test_unknown_capture_channel_is_not_rejected():
    mask = WaveformMask.from_waveform(step(50), voltage_tolerance=0.1, time_tolerance=2 * DT)
    assert mask.test(on_channel(None)).passed
