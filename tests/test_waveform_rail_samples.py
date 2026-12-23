"""Acquisitions report how many samples sit on the digitiser's rail (clipped signal)."""

import numpy as np
import pytest

from scpi_control import Oscilloscope
from scpi_control.connection import MockConnection
from scpi_control.signal_synth import SignalSpec
from scpi_control.waveform_transfer import count_rail_samples


def acquire(idn, amplitude):
    conn = MockConnection("mock", idn=idn, channel_states={1: True}, trigger_status=["Stop"], sample_rate=20e6, timebase=500e-6, signals={1: SignalSpec(kind="sine", amplitude=amplitude)})
    scope = Oscilloscope("mock", connection=conn)
    scope.connect()
    try:
        return scope.get_waveform(1)
    finally:
        scope.disconnect()


@pytest.mark.parametrize(
    "idn",
    [
        "Siglent Technologies,SDS1104X-E,MOCK0001,1.0.0.0",  # legacy
        "Siglent Technologies,SDS824X HD,MOCK0001,1.0.0.0",  # modern
    ],
)
def test_rail_samples_counts_only_a_clipped_signal(idn):
    assert acquire(idn, amplitude=1.0).rail_samples == 0
    assert acquire(idn, amplitude=50.0).rail_samples > 0


@pytest.mark.parametrize(
    "codes, expected",
    [
        (np.array([-128, -127, 0, 126, 127], dtype=np.int8), 3),  # both rails; -127 is within a step of the bottom, 126 is not within one of the top
        (np.array([-126, 0, 126], dtype=np.int8), 0),
        (np.array([-32768, -32513, 0, 32511, 32767], dtype=np.int16), 3),  # 16-bit allows one 8-bit step of margin
        (np.array([-32511, 0, 32511], dtype=np.int16), 0),
    ],
)
def test_count_rail_samples_margins(codes, expected):
    assert count_rail_samples(codes) == expected


@pytest.mark.parametrize(
    "idn",
    [
        "TEKTRONIX,MSO24,MOCK0100,CF:91.1CT FV:1.28",
        "LECROY,WAVESURFER3024Z,MOCK0200,8.5.0",
    ],
)
def test_rail_samples_is_reported_by_tektronix_and_lecroy(idn):
    assert acquire(idn, amplitude=1.0).rail_samples == 0
    assert acquire(idn, amplitude=50.0).rail_samples > 0
