"""Backward-compatible alias for :mod:`scpi_control.discovery`.

The discovery code moved to the core package so ``Oscilloscope.discover_and_connect``
can use it without the gateway. This module *is* that module (same object in
``sys.modules``), so ``monkeypatch.setattr(server.discovery, "SCPI_PORT", ...)``
and the like keep working.
"""

import sys

from scpi_control import discovery as _core

sys.modules[__name__] = _core
