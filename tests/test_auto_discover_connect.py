"""discover_and_connect: connect without knowing the IP. Offline -- discovery is injected."""

import subprocess
import sys

import pytest

from scpi_control import discovery
from scpi_control.connection.mock import MockConnection
from scpi_control.data_logger import DataLogger
from scpi_control.discovery import find_instrument
from scpi_control.exceptions import (
    AmbiguousInstrumentError,
    InstrumentNotFoundError,
    InvalidParameterError,
    SiglentConnectionError,
)
from scpi_control.function_generator import FunctionGenerator
from scpi_control.oscilloscope import Oscilloscope
from scpi_control.power_supply import PowerSupply

SDS = "Siglent Technologies,SDS1104X-E,SN1,1.0"
SDS2 = "Siglent Technologies,SDS824X HD,SN2,1.0"
SPD = "Siglent Technologies,SPD3303X,SN,1.0"


def entry(address, idn, kind="scope"):
    parts = idn.split(",")
    return {"address": address, "idn": idn, "manufacturer": parts[0], "model": parts[1], "dialect": "", "kind": kind}


def fake_discover(*entries):
    calls = []

    def _discover(**kwargs):
        calls.append(kwargs)
        return list(entries)

    _discover.calls = calls
    return _discover


# ---- selection -------------------------------------------------------------


def test_single_match_returns_entry():
    found = find_instrument("scope", discover_fn=fake_discover(entry("10.0.0.5", SDS)))
    assert found["address"] == "10.0.0.5"


def test_ignores_other_kinds_when_matching():
    fn = fake_discover(entry("10.0.0.5", SDS), entry("10.0.0.6", SPD, "psu"))
    assert find_instrument("scope", discover_fn=fn)["address"] == "10.0.0.5"


def test_none_found_raises_with_scan_description_and_hint():
    fn = fake_discover(entry("10.0.0.6", SPD, "psu"))
    with pytest.raises(InstrumentNotFoundError) as exc:
        find_instrument("scope", cidr="10.0.0.0/24", discover_fn=fn)
    text = str(exc.value)
    assert "10.0.0.0/24" in text
    assert "5025" in text
    assert "Oscilloscope(" in text  # how to pass a host explicitly
    assert "SPD3303X" in text  # what else answered
    assert isinstance(exc.value, SiglentConnectionError)


def test_none_found_without_cidr_names_the_default_scan():
    with pytest.raises(InstrumentNotFoundError, match="local"):
        find_instrument("scope", discover_fn=fake_discover())


def test_multiple_matches_raise_listing_host_and_idn():
    fn = fake_discover(entry("10.0.0.5", SDS), entry("10.0.0.7", SDS2))
    with pytest.raises(AmbiguousInstrumentError) as exc:
        find_instrument("scope", discover_fn=fn)
    text = str(exc.value)
    assert "10.0.0.5" in text and "10.0.0.7" in text
    assert SDS in text and SDS2 in text
    assert "model=" in text and "index=" in text
    assert len(exc.value.candidates) == 2


def test_model_selector_narrows_case_insensitively():
    fn = fake_discover(entry("10.0.0.5", SDS), entry("10.0.0.7", SDS2))
    assert find_instrument("scope", model="824x", discover_fn=fn)["address"] == "10.0.0.7"


def test_model_selector_matching_several_is_still_ambiguous():
    fn = fake_discover(entry("10.0.0.5", SDS), entry("10.0.0.7", SDS2))
    with pytest.raises(AmbiguousInstrumentError):
        find_instrument("scope", model="sds", discover_fn=fn)


def test_model_selector_matching_none_is_not_found_and_names_it():
    with pytest.raises(InstrumentNotFoundError, match="SDS9999"):
        find_instrument("scope", model="SDS9999", discover_fn=fake_discover(entry("10.0.0.5", SDS)))


def test_index_selects_from_candidates_in_discovery_order():
    fn = fake_discover(entry("10.0.0.5", SDS), entry("10.0.0.7", SDS2))
    assert find_instrument("scope", index=1, discover_fn=fn)["address"] == "10.0.0.7"


def test_index_out_of_range_raises_invalid_parameter():
    with pytest.raises(InvalidParameterError, match="index"):
        find_instrument("scope", index=3, discover_fn=fake_discover(entry("10.0.0.5", SDS)))


@pytest.mark.parametrize("bad", [-1, True, 1.5, "0"])
def test_bad_index_rejected_before_scanning(bad):
    fn = fake_discover(entry("10.0.0.5", SDS))
    with pytest.raises(InvalidParameterError):
        find_instrument("scope", index=bad, discover_fn=fn)
    assert fn.calls == []


@pytest.mark.parametrize("bad", ["", "   ", 5])
def test_bad_model_rejected_before_scanning(bad):
    fn = fake_discover(entry("10.0.0.5", SDS))
    with pytest.raises(InvalidParameterError):
        find_instrument("scope", model=bad, discover_fn=fn)
    assert fn.calls == []


@pytest.mark.parametrize("bad", [0, -1, True, "1", float("nan"), float("inf")])
def test_bad_scan_timeout_rejected_before_scanning(bad):
    fn = fake_discover(entry("10.0.0.5", SDS))
    with pytest.raises(InvalidParameterError):
        find_instrument("scope", scan_timeout=bad, discover_fn=fn)
    assert fn.calls == []


@pytest.mark.parametrize("bad", ["not-a-cidr", "2001:db8::/64", "10.0.0.0/8", 42])
def test_bad_cidr_rejected_before_scanning(bad):
    fn = fake_discover(entry("10.0.0.5", SDS))
    with pytest.raises(InvalidParameterError):
        find_instrument("scope", cidr=bad, discover_fn=fn)
    assert fn.calls == []


def test_unknown_kind_rejected():
    with pytest.raises(InvalidParameterError):
        find_instrument("toaster", discover_fn=fake_discover())


def test_scan_arguments_are_forwarded():
    fn = fake_discover(entry("10.0.0.5", SDS))
    find_instrument("scope", cidr="10.0.0.0/24", port=5026, scan_timeout=2.0, discover_fn=fn)
    assert fn.calls == [{"cidr": "10.0.0.0/24", "port": 5026, "connect_timeout": 2.0, "probe_timeout": 2.0}]


def test_default_scan_timeouts_not_overridden():
    fn = fake_discover(entry("10.0.0.5", SDS))
    find_instrument("scope", discover_fn=fn)
    assert fn.calls == [{"cidr": None, "port": 5025}]


# ---- classmethods ----------------------------------------------------------


@pytest.fixture
def mock_sockets(monkeypatch):
    """Replace a module's SocketConnection with a MockConnection answering a given IDN."""
    made = []

    def install(module, idn):
        def factory(host, port, timeout):
            made.append((host, port, timeout))
            return MockConnection(host, port, timeout, idn=idn)

        monkeypatch.setattr(module, "SocketConnection", factory)

    install.made = made
    return install


def test_oscilloscope_discover_and_connect(mock_sockets):
    import scpi_control.oscilloscope as mod

    mock_sockets(mod, SDS)
    fn = fake_discover(entry("10.0.0.5", SDS))
    scope = Oscilloscope.discover_and_connect(cidr="10.0.0.0/24", timeout=3.0, discover_fn=fn)
    assert isinstance(scope, Oscilloscope)
    assert scope.host == "10.0.0.5"
    assert scope.timeout == 3.0
    assert scope.is_connected
    assert scope.model_capability is not None
    assert mock_sockets.made == [("10.0.0.5", 5025, 3.0)]


def test_oscilloscope_passes_dialect_override_through(mock_sockets):
    import scpi_control.oscilloscope as mod

    mock_sockets(mod, SDS)
    scope = Oscilloscope.discover_and_connect(dialect="legacy", discover_fn=fake_discover(entry("10.0.0.5", SDS)))
    assert scope.dialect == "legacy"


def test_oscilloscope_multiple_raises_and_connects_nothing(mock_sockets):
    import scpi_control.oscilloscope as mod

    mock_sockets(mod, SDS)
    fn = fake_discover(entry("10.0.0.5", SDS), entry("10.0.0.7", SDS2))
    with pytest.raises(AmbiguousInstrumentError):
        Oscilloscope.discover_and_connect(discover_fn=fn)
    assert mock_sockets.made == []


def test_powersupply_discover_and_connect(mock_sockets):
    import scpi_control.power_supply as mod

    mock_sockets(mod, SPD)
    psu = PowerSupply.discover_and_connect(discover_fn=fake_discover(entry("10.0.0.6", SPD, "psu"), entry("10.0.0.5", SDS)))
    assert psu.host == "10.0.0.6"


def test_function_generator_discover_and_connect(mock_sockets):
    import scpi_control.function_generator as mod

    idn = "Siglent Technologies,SDG2042X,SN,1.0"
    mock_sockets(mod, idn)
    awg = FunctionGenerator.discover_and_connect(discover_fn=fake_discover(entry("10.0.0.8", idn, "awg")))
    assert awg.host == "10.0.0.8"


def test_data_logger_discover_and_connect(mock_sockets):
    import scpi_control.data_logger as mod

    idn = "Siglent Technologies,SDM3065X,SN,1.0"
    mock_sockets(mod, idn)
    daq = DataLogger.discover_and_connect(discover_fn=fake_discover(entry("10.0.0.9", idn, "daq")))
    assert daq.host == "10.0.0.9"


# ---- no implicit scanning --------------------------------------------------


def test_construction_and_connect_never_scan(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("implicit network scan")

    monkeypatch.setattr(discovery, "discover", boom)
    scope = Oscilloscope("10.0.0.5", connection=MockConnection("m", idn=SDS))
    scope.connect()
    PowerSupply("10.0.0.5", connection=MockConnection("m", idn=SPD))
    FunctionGenerator("10.0.0.5", connection=MockConnection("m"))
    DataLogger("10.0.0.5", connection=MockConnection("m"))


def test_default_discover_fn_is_the_module_discover(monkeypatch):
    seen = []
    monkeypatch.setattr(discovery, "discover", lambda **kw: seen.append(kw) or [entry("10.0.0.5", SDS)])
    assert find_instrument("scope")["address"] == "10.0.0.5"
    assert len(seen) == 1


def test_core_import_pulls_no_server_extras():
    code = (
        "import sys, scpi_control\n"
        "from scpi_control import Oscilloscope\n"
        "bad = [m for m in ('fastapi', 'uvicorn', 'starlette', 'pydantic') if m in sys.modules]\n"
        "assert not bad, bad\n"
        "assert Oscilloscope.discover_and_connect\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_server_discovery_alias_is_same_module():
    from scpi_control.server import discovery as old

    assert old is discovery


# ---- classification: real classify() output, not hand-written kinds --------


@pytest.mark.parametrize(
    "manufacturer, model, kind",
    [
        ("Keysight Technologies", "34970A", "daq"),
        ("Keysight Technologies", "34972A", "daq"),
        ("Keysight Technologies", "DAQ970A", "daq"),
        ("Keysight Technologies", "DAQ973A", "daq"),
        ("LECROY", "WAVERUNNER8104", "scope"),
        ("LECROY", "WAVESURFER3024Z", "scope"),
        ("LECROY", "HDO4054", "scope"),
        ("TEKTRONIX", "MSO64B", "scope"),
        ("TEKTRONIX", "TBS1052B", "scope"),
        ("TEKTRONIX", "AFG31000", "unknown"),
        ("LECROY", "WAVESTATION2012", "unknown"),
        ("RIGOL TECHNOLOGIES", "DP832", "unknown"),
    ],
)
def test_classify_covers_supported_vendors(manufacturer, model, kind):
    assert discovery.classify(model, manufacturer) == kind


# ---- port validation: reject before any packet is sent ---------------------


@pytest.mark.parametrize("port", [0, -1, 65536, 70000, None, "5025", True])
def test_bad_port_rejected_before_scanning(port):
    fn = fake_discover(entry("10.0.0.5", SDS))
    with pytest.raises(InvalidParameterError, match="port"):
        find_instrument("scope", port=port, discover_fn=fn)
    assert fn.calls == []


def test_probe_strips_control_characters_from_idn(monkeypatch):
    class FakeSocket:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def settimeout(self, value):
            pass

        def sendall(self, data):
            pass

        def recv(self, size):
            return b"Siglent Technologies,SDS1104X-E\x1b[2J,SN1,1.0\n"

    monkeypatch.setattr(discovery.socket, "create_connection", lambda *a, **k: FakeSocket())
    found = discovery._probe("10.0.0.5", 5025, 0.1, 0.1)
    assert "\x1b" not in found["idn"]
    assert "\x1b" not in found["model"]
