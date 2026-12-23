"""Waveform mask (limit) testing: judge a capture against a golden trace.

A mask is an upper and a lower voltage limit at every point in time, built from
one known-good capture by widening it in voltage and, optionally, in time:

    >>> mask = WaveformMask.from_waveform(golden, voltage_tolerance=0.1, time_tolerance=2e-6)
    >>> result = mask.test(scope.get_waveform(1))
    >>> result.passed, result.intervals

Time values are compared as they are, with no alignment step, so the golden
capture and the tested captures must share a trigger setup.
"""

import json
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Tuple, Union

import numpy as np
from scipy.ndimage import maximum_filter1d, minimum_filter1d

_FORMAT = "scpi-mask"
_VERSION = 1
_META_KEY = "meta_json"


def _channel_number(channel: Any) -> Optional[str]:
    """Reduce 1, "1", "C1" and "CH1" to "1"; leave names with no digits as they are."""
    digits = "".join(ch for ch in str(channel) if ch.isdigit())
    return digits or str(channel).strip().upper()


def _channels_differ(mask_channel: Any, capture_channel: Any) -> bool:
    """True only when both channels are known and name different channels."""
    if mask_channel is None or capture_channel is None:
        return False
    return _channel_number(mask_channel) != _channel_number(capture_channel)


@dataclass(frozen=True)
class MaskResult:
    """Outcome of testing one capture against a mask.

    Attributes:
        passed: True if every judged sample lies within the limits.
        samples_tested: Capture samples that fell inside the mask's time span.
        violation_count: How many of those lie outside the limits.
        worst_excursion: Largest distance beyond a limit, in volts (0.0 if passed).
        worst_time: Time of that sample in seconds, or None if passed.
        intervals: (start, end) times of each unbroken run of violations.
    """

    passed: bool
    samples_tested: int
    violation_count: int
    worst_excursion: float
    worst_time: Optional[float]
    intervals: Tuple[Tuple[float, float], ...]


def _readonly(values: Any) -> np.ndarray:
    array = np.array(values, dtype=float)  # always a copy
    array.setflags(write=False)
    return array


def _check_trace(time: np.ndarray, values: np.ndarray, what: str) -> None:
    if time.ndim != 1 or time.shape != values.shape or len(time) < 2:
        raise ValueError("{0} needs matching 1-D time and voltage arrays of at least 2 samples".format(what))
    if not (np.all(np.isfinite(time)) and np.all(np.isfinite(values))):
        raise ValueError("{0} contains values that are not finite (NaN or infinity)".format(what))
    if not np.all(np.diff(time) > 0):
        raise ValueError("{0} time values must be strictly increasing".format(what))


def _check_tolerance(value: float, name: str) -> float:
    if not (np.isfinite(value) and value >= 0):
        raise ValueError("{0} tolerance must be a finite number >= 0, not {1!r}".format(name, value))
    return float(value)


@dataclass(frozen=True, eq=False)
class WaveformMask:
    """Upper and lower voltage limits over time. Arrays are read-only."""

    time: np.ndarray
    lower: np.ndarray
    upper: np.ndarray
    voltage_tolerance: float
    time_tolerance: float = 0.0
    channel: Optional[Union[int, str]] = None

    def __post_init__(self) -> None:
        for name in ("time", "lower", "upper"):
            object.__setattr__(self, name, _readonly(getattr(self, name)))
        _check_trace(self.time, self.lower, "Mask lower limit")
        _check_trace(self.time, self.upper, "Mask upper limit")
        if np.any(self.lower > self.upper):
            raise ValueError("Mask lower limit is above its upper limit")

    @classmethod
    def from_waveform(cls, reference: Any, voltage_tolerance: float, time_tolerance: float = 0.0) -> "WaveformMask":
        """Build a mask around a known-good capture.

        Args:
            reference: Anything with ``time`` and ``voltage`` arrays, such as a
                WaveformData or a loaded waveform file.
            voltage_tolerance: Volts allowed above and below the reference.
            time_tolerance: Seconds an edge may move earlier or later. It is
                applied in whole reference samples, rounding down.

        Raises:
            ValueError: On a bad tolerance or an unusable reference.
        """
        dv = _check_tolerance(voltage_tolerance, "voltage")
        dt = _check_tolerance(time_tolerance, "time")
        time = np.asarray(reference.time, dtype=float)
        voltage = np.asarray(reference.voltage, dtype=float)
        _check_trace(time, voltage, "Reference (at least 2 samples)")
        if getattr(reference, "rail_samples", 0):
            raise ValueError("Reference is clipped at the edge of the screen; adjust volts/div or offset and capture it again")

        # The small epsilon keeps "3 sample intervals" from rounding down to 2.
        reach = int(dt / np.median(np.diff(time)) + 1e-6)
        window = 2 * min(reach, len(voltage)) + 1
        return cls(
            time=time,
            lower=minimum_filter1d(voltage, window, mode="nearest") - dv,
            upper=maximum_filter1d(voltage, window, mode="nearest") + dv,
            voltage_tolerance=dv,
            time_tolerance=dt,
            channel=getattr(reference, "channel", None),
        )

    def test(self, waveform: Any) -> MaskResult:
        """Judge a capture against the limits.

        Limits are interpolated onto the capture's own samples, so a glitch is
        caught even if the capture is sampled faster than the reference was.
        Samples outside the mask's time span are ignored.

        Raises:
            ValueError: If no verdict is possible: the capture is from a
                different channel than the mask, is unusable, does not cover
                the whole mask, is sampled more coarsely than it, or is clipped
                where it would otherwise pass. None of these may report a pass.
                Clipping is counted over the whole capture, not only the part
                inside the mask, because the position of clipped samples is not
                recorded.
        """
        if _channels_differ(self.channel, getattr(waveform, "channel", None)):
            raise ValueError("Capture is from channel {0} but the mask was built from channel {1}".format(getattr(waveform, "channel", None), self.channel))
        time = np.asarray(waveform.time, dtype=float)
        voltage = np.asarray(waveform.voltage, dtype=float)
        _check_trace(time, voltage, "Capture")

        slack = float(np.median(np.diff(self.time)))  # one mask sample of trigger wobble
        uncovered = "Capture ({0:g} s to {1:g} s) does not cover the mask ({2:g} s to {3:g} s); check the timebase and trigger position".format(time[0], time[-1], self.time[0], self.time[-1])
        if time[0] > self.time[0] + slack or time[-1] < self.time[-1] - slack:
            raise ValueError(uncovered)

        # Finer sampling is fine. Coarser sampling, or a gap, leaves mask points
        # that no sample was ever compared against. The median catches a lower
        # sample rate; the maximum catches a hole without tripping on time
        # values rounded in a text file.
        steps = np.diff(time)
        if np.median(steps) > slack * 1.01 or steps.max() > slack * 1.5:
            raise ValueError("Capture is sampled too coarsely for this mask ({0:g} s against {1:g} s); restore the timebase and memory depth used for the mask".format(steps.max(), slack))

        judged = (time >= self.time[0]) & (time <= self.time[-1])
        time, voltage = time[judged], voltage[judged]
        if len(time) == 0:
            raise ValueError(uncovered)

        above = voltage - np.interp(time, self.time, self.upper)
        below = np.interp(time, self.time, self.lower) - voltage
        excursion = np.maximum(above, below)
        # 1 nV of grace so a value exactly on a limit is not failed by rounding.
        bad = excursion > 1e-9
        count = int(bad.sum())
        if count == 0 and getattr(waveform, "rail_samples", 0):
            raise ValueError("Capture is clipped at the edge of the screen, so it cannot be passed; adjust volts/div or offset")
        if count == 0:
            return MaskResult(True, len(time), 0, 0.0, None, ())

        edges = np.flatnonzero(np.diff(np.concatenate(([0], bad.astype(np.int8), [0]))))
        intervals = tuple((float(time[start]), float(time[stop - 1])) for start, stop in zip(edges[::2], edges[1::2]))
        worst = int(np.argmax(excursion))
        return MaskResult(False, len(time), count, float(excursion[worst]), float(time[worst]), intervals)

    def save(self, path: Union[str, Path]) -> None:
        """Write the mask to an .npz file."""
        channel = self.channel.item() if isinstance(self.channel, np.generic) else self.channel
        meta = {
            "format": _FORMAT,
            "version": _VERSION,
            "voltage_tolerance": self.voltage_tolerance,
            "time_tolerance": self.time_tolerance,
            "channel": channel,
        }
        with open(path, "wb") as handle:  # a handle stops numpy appending ".npz"
            np.savez_compressed(handle, time=self.time, lower=self.lower, upper=self.upper, **{_META_KEY: json.dumps(meta)})

    @classmethod
    def load(cls, path: Union[str, Path]) -> "WaveformMask":
        """Read a mask written by save().

        Raises:
            FileNotFoundError: If the file does not exist.
            ValueError: If it is not a readable mask file.
        """
        try:
            with np.load(path, allow_pickle=False) as data:
                meta = json.loads(str(data[_META_KEY]))
                if meta["format"] != _FORMAT or meta["version"] != _VERSION:
                    raise ValueError("unsupported mask format or version")
                arrays = {name: data[name] for name in ("time", "lower", "upper")}
                tolerances = (float(meta["voltage_tolerance"]), float(meta["time_tolerance"]))
                channel = meta.get("channel")
        except (KeyError, TypeError, AttributeError, zipfile.BadZipFile, ValueError) as exc:
            raise ValueError("{0} is not a mask file: {1}".format(path, exc)) from exc
        return cls(voltage_tolerance=tolerances[0], time_tolerance=tolerances[1], channel=channel, **arrays)
