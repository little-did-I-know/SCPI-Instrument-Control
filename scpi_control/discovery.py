"""LAN discovery of SCPI instruments: TCP port scan + *IDN? probe.

Core module (stdlib + scpi_control only; no optional extras), used by both the
gateway (as ``scpi_control.server.discovery``, an alias) and the
``discover_and_connect`` classmethods. Nothing here runs unless called. The scan runs on the caller's thread; instrument session worker
threads are never involved. Callers must pass already-held addresses in
`skip` — Siglent raw sockets allow one client, so probing a live session's
instrument could disturb it.
"""

import ipaddress
import math
import re
import socket
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, FrozenSet, List, Optional

from scpi_control.daq_models import DAQ_MODEL_REGISTRY
from scpi_control.exceptions import AmbiguousInstrumentError, InstrumentNotFoundError, InvalidParameterError
from scpi_control.models import MODEL_REGISTRY, detect_model_from_idn

SCPI_PORT = 5025
MAX_HOSTS = 1024  # /22

_KIND_PREFIXES = (("SPD", "psu"), ("SDP", "psu"), ("SDG", "awg"), ("SDM", "daq"))


# Tektronix scope families. Both vendors also sell generators and supplies.
_TEK_SCOPE_PREFIXES = ("MSO", "DPO", "MDO", "TBS", "TDS")
_LECROY_NON_SCOPE_PREFIXES = ("WAVESTATION", "T3")


def _normalize(model: str) -> str:
    return re.sub(r"[\s\-_]", "", model).upper()


def classify(model: str, manufacturer: str = "") -> str:
    """Return "scope", "psu", "awg", "daq" or "unknown" for an *IDN? model."""
    upper = model.upper()
    vendor = manufacturer.upper()
    if model in MODEL_REGISTRY or upper.startswith("SDS"):
        return "scope"
    if _normalize(model) in {_normalize(name) for name in DAQ_MODEL_REGISTRY}:
        return "daq"
    if "TEKTRONIX" in vendor and upper.startswith(_TEK_SCOPE_PREFIXES):
        return "scope"
    if "LECROY" in vendor and not upper.startswith(_LECROY_NON_SCOPE_PREFIXES):
        return "scope"
    for prefix, kind in _KIND_PREFIXES:
        if upper.startswith(prefix):
            return kind
    return "unknown"


_classify = classify  # backward-compat alias; nothing internal should break


def _local_ip() -> Optional[str]:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))  # UDP connect: routes, sends nothing
            return sock.getsockname()[0]
        finally:
            sock.close()
    except OSError:
        return None


def _local_network() -> "ipaddress.IPv4Network":
    local = _local_ip()
    if local is None:
        raise InvalidParameterError("could not determine the local network; pass an explicit cidr")
    return ipaddress.ip_network("{0}/24".format(local), strict=False)


def _expand(cidr: Optional[str]) -> List[str]:
    if cidr is None:
        network = _local_network()
    else:
        try:
            network = ipaddress.ip_network(cidr.strip(), strict=False)
        except ValueError:
            raise InvalidParameterError("invalid cidr: {0}".format(cidr))
        if not isinstance(network, ipaddress.IPv4Network):
            raise InvalidParameterError("only IPv4 ranges are supported")
    if network.num_addresses > MAX_HOSTS:
        raise InvalidParameterError("range too wide: {0} (maximum /22)".format(network))
    if network.num_addresses <= 2:
        return [str(network.network_address)]
    return [str(host) for host in network.hosts()]


def _probe(address: str, port: int, connect_timeout: float, probe_timeout: float) -> Optional[Dict[str, object]]:
    try:
        with socket.create_connection((address, port), timeout=connect_timeout) as sock:
            sock.settimeout(probe_timeout)
            sock.sendall(b"*IDN?\n")
            raw = b""
            while not raw.endswith(b"\n") and len(raw) < 4096:
                chunk = sock.recv(1024)
                if not chunk:
                    break
                raw += chunk
    except OSError:
        return None
    # Anything on the LAN can answer; drop control characters before this text
    # reaches a terminal or an error message.
    idn = "".join(c for c in raw.decode("ascii", errors="replace") if c.isprintable()).strip()
    parts = [part.strip() for part in idn.split(",")]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return None
    manufacturer, model = parts[0], parts[1]
    kind = _classify(model, manufacturer)
    dialect = ""
    if kind == "scope":
        try:
            dialect = detect_model_from_idn(idn).dialect
        except ValueError:
            pass
    return {"address": address, "idn": idn, "manufacturer": manufacturer, "model": model, "dialect": dialect, "kind": kind}


def _sort_key(entry):
    address = str(entry["address"])
    try:
        numeric = int(ipaddress.ip_address(address))
        return (entry["kind"] != "scope", 0, numeric, "")
    except ValueError:
        # hostname-addressed entries (connected sessions) sort after IP literals
        return (entry["kind"] != "scope", 1, 0, address)


def discover(
    cidr: Optional[str] = None,
    port: int = SCPI_PORT,
    connect_timeout: float = 0.4,
    probe_timeout: float = 1.0,
    skip: FrozenSet[str] = frozenset(),
    max_workers: int = 128,
) -> List[Dict[str, object]]:
    own = _local_ip()
    targets = [address for address in _expand(cidr) if address not in skip and address != own]
    if not targets:
        return []
    results: List[Dict[str, object]] = []
    with ThreadPoolExecutor(max_workers=min(max_workers, len(targets))) as pool:
        for found in pool.map(lambda address: _probe(address, port, connect_timeout, probe_timeout), targets):
            if found is not None:
                results.append(found)
    results.sort(key=_sort_key)
    return results


# kind -> (noun for messages, class name for the "pass a host" hint)
_KIND_LABELS = {
    "scope": ("oscilloscope", "Oscilloscope"),
    "psu": ("power supply", "PowerSupply"),
    "awg": ("function generator", "FunctionGenerator"),
    "daq": ("data logger", "DataLogger"),
}


def _validate_selection(cidr, model, index, port, scan_timeout) -> None:
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port <= 65535:
        raise InvalidParameterError("port must be an integer from 1 to 65535")
    if cidr is not None:
        if not isinstance(cidr, str):
            raise InvalidParameterError("cidr must be a string like '192.168.1.0/24' or None")
        _expand(cidr)  # raises InvalidParameterError on bad / too-wide / non-IPv4 ranges
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise InvalidParameterError("model must be a non-empty string")
    if index is not None and (isinstance(index, bool) or not isinstance(index, int) or index < 0):
        raise InvalidParameterError("index must be a non-negative integer")
    if scan_timeout is not None:
        valid = isinstance(scan_timeout, (int, float)) and not isinstance(scan_timeout, bool)
        if not valid or not math.isfinite(scan_timeout) or scan_timeout <= 0:
            raise InvalidParameterError("scan_timeout must be a positive number of seconds")


def _describe(entries) -> str:
    return "; ".join("{0} ({1})".format(e["address"], e["idn"]) for e in entries)


def find_instrument(
    kind: str,
    *,
    cidr: Optional[str] = None,
    model: Optional[str] = None,
    index: Optional[int] = None,
    port: int = SCPI_PORT,
    scan_timeout: Optional[float] = None,
    discover_fn: Optional[Callable[..., List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Scan the LAN and return the single discovery entry of `kind` that matches.

    Scans only when called. `model` is a case-insensitive substring of the
    model or IDN; `index` picks from the (model-filtered) candidates in
    discovery order. Raises InstrumentNotFoundError for no match and
    AmbiguousInstrumentError when several match and no selector settles it.
    `discover_fn` replaces the scan (tests).
    """
    if kind not in _KIND_LABELS:
        raise InvalidParameterError("unknown instrument kind: {0!r}".format(kind))
    _validate_selection(cidr, model, index, port, scan_timeout)
    noun, cls_name = _KIND_LABELS[kind]

    kwargs: Dict[str, Any] = {"cidr": cidr, "port": port}
    if scan_timeout is not None:
        kwargs["connect_timeout"] = float(scan_timeout)
        kwargs["probe_timeout"] = float(scan_timeout)
    entries = (discover_fn if discover_fn is not None else discover)(**kwargs)

    scanned = "{0} on port {1}".format(cidr if cidr is not None else "the local /24 network", port)
    candidates = [e for e in entries if e["kind"] == kind]
    others = [e for e in entries if e["kind"] != kind]
    if model is not None:
        needle = model.strip().lower()
        candidates = [e for e in candidates if needle in str(e["model"]).lower() or needle in str(e["idn"]).lower()]

    hint = "Pass the address explicitly, e.g. {0}('192.168.1.100'), or widen the scan with cidr=.".format(cls_name)
    if not candidates:
        wanted = "{0}{1}".format(noun, " matching model={0!r}".format(model) if model is not None else "")
        msg = "No {0} found. Scanned {1}.".format(wanted, scanned)
        if others:
            msg += " Other instruments that answered: {0}.".format(_describe(others))
        raise InstrumentNotFoundError(msg + " " + hint, scanned=scanned, found=others)

    if index is not None:
        if index >= len(candidates):
            raise InvalidParameterError("index {0} out of range: {1} {2}(s) found: {3}".format(index, len(candidates), noun, _describe(candidates)))
        return candidates[index]
    if len(candidates) > 1:
        raise AmbiguousInstrumentError(
            "{0} {1}(s) found: {2}. Select one with model='<substring>' or index=<n> (0-based, in this order), or pass the address explicitly.".format(len(candidates), noun, _describe(candidates)),
            candidates=candidates,
        )
    return candidates[0]


def discover_and_connect(cls, kind: str, *, cidr=None, model=None, index=None, port=SCPI_PORT, scan_timeout=None, discover_fn=None, **init_kwargs):
    """Shared body of the ``discover_and_connect`` classmethods."""
    entry = find_instrument(kind, cidr=cidr, model=model, index=index, port=port, scan_timeout=scan_timeout, discover_fn=discover_fn)
    instrument = cls(str(entry["address"]), port=port, **init_kwargs)
    instrument.connect()
    return instrument
