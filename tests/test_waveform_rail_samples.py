"""Acquisitions report how many samples sit on the digitiser's rail (clipped signal)."""

import pytest

from scpi_control import Oscilloscope
from scpi_control.connection import MockConnection
from scpi_control.signal_synth import SignalSpec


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
