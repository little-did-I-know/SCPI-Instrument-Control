"""Main Oscilloscope class for controlling Siglent oscilloscopes.

Supports multiple Siglent oscilloscope series including SDS800X HD, SDS1000X-E,
SDS2000X Plus, and SDS5000X.
"""

import logging
from typing import Any, Callable, Dict, List, Optional

from scpi_control import exceptions
from scpi_control.analysis import FFTAnalyzer
from scpi_control.capabilities import ScopeCapabilities, build_scope_capabilities
from scpi_control.channel import Channel
from scpi_control.connection import BaseConnection, SocketConnection
from scpi_control.connection.framing import Framing
from scpi_control.exceptions import SiglentError
from scpi_control.math_channel import MathChannel
from scpi_control.measurement import Measurement
from scpi_control.models import ModelCapability, detect_model_from_idn
from scpi_control.scpi_commands import CONNECT_SETUP, SUPPORTED_DIALECTS, SCPICommandSet, normalize_status
from scpi_control.screen_capture import ScreenCapture
from scpi_control.trigger import Trigger
from scpi_control.waveform import Waveform, WaveformData

logger = logging.getLogger(__name__)


def _parse_inr(response: str) -> int:
    """Parse an INR? reply, with or without its response header.

    MEASURED on a real SDS824X HD (fw 3.8.12.1.1.3.6) 2026-07-30: the
    instrument answers "INR 8193", NOT the bare "8193" the guide's example
    implies. Only the ":"-prefixed modern queries answer bare; legacy-style
    ones like INR? carry the header.

    That mattered a great deal: new_acquisition_ready() used int() directly,
    so every real reply raised ValueError, was caught, and became None = "this
    dialect has no gate" -- silently, every tick. The modern gate never ran on
    hardware. Both shapes are accepted here because a bare reply is what the
    mock and the LeCroy dialect send (and what a CHDR OFF instrument would).

    Raises:
        ValueError: If the remainder is not an integer -- the caller turns
            that into None ("cannot tell this tick"), which is the right
            answer for a genuinely unreadable gate.
    """
    token = response.strip()
    if token[:3].upper() == "INR":
        token = token[3:].strip()
    return int(token)


class Oscilloscope:
    """Main class for controlling Siglent oscilloscopes.

    This class provides a high-level interface for controlling oscilloscope
    functions including channels, triggers, waveform acquisition, and measurements.

    Supports multiple Siglent oscilloscope series with automatic model detection
    and capability-based feature availability.

    Example:
        >>> scope = Oscilloscope('192.168.1.100')
        >>> scope.connect()
        >>> print(scope.identify())
        >>> print(f"Model: {scope.model_capability.model_name}")
        >>> print(f"Channels: {scope.model_capability.num_channels}")
        >>> scope.disconnect()

        Or using context manager:
        >>> with Oscilloscope('192.168.1.100') as scope:
        ...     print(scope.identify())
    """

    def __init__(
        self,
        host: str,
        port: int = 5025,
        timeout: float = 5.0,
        connection: Optional[BaseConnection] = None,
        dialect: Optional[str] = None,
    ):
        """Initialize oscilloscope connection.

        Args:
            host: IP address or hostname of the oscilloscope
            port: TCP port for SCPI communication (default: 5025, the Siglent raw SCPI socket; 5024 is the telnet-style port with prompts and is not recommended)
            timeout: Command timeout in seconds (default: 5.0)
            connection: Optional custom connection object (uses SocketConnection if None)
            dialect: Optional SCPI dialect override - "legacy" or "modern".
                     None (default) auto-detects from the model registry.
                     Use "legacy" if a modern-generation scope misbehaves on
                     the colon-form commands.

        Note:
            Channels are created dynamically after connection based on model capabilities.
            Call connect() to establish connection and initialize channels.
        """
        self.host = host
        self.port = port
        self.timeout = timeout

        if dialect is not None and dialect not in SUPPORTED_DIALECTS:
            raise exceptions.InvalidParameterError(f"Invalid dialect: {dialect}. Must be one of {SUPPORTED_DIALECTS} or None for auto-detect.")
        self._dialect_override = dialect
        self.dialect: Optional[str] = None

        # Create connection
        if connection is not None:
            self._connection = connection
        else:
            self._connection = SocketConnection(host, port, timeout)

        # Model capability and SCPI commands (populated after connection)
        self.model_capability: Optional[ModelCapability] = None
        self._scpi_commands: Optional[SCPICommandSet] = None
        self._capabilities: Optional[ScopeCapabilities] = None

        # Device information (populated after connection)
        self._device_info: Optional[Dict[str, str]] = None

        # Channels will be created dynamically based on model capability
        # After connection, channels will be available as self.channel1, self.channel2, etc.

        # Channel numbers created by _create_channels(), cleared on disconnect
        self._channel_numbers: List[int] = []

        # Initialize trigger control
        self.trigger = Trigger(self)

        # Initialize waveform acquisition
        self.waveform = Waveform(self)

        # Initialize measurement control
        self.measurement = Measurement(self)

        # Initialize screen capture
        self.screen_capture = ScreenCapture(self)

        # Initialize math channels (available after connection)
        self.math1: Optional[MathChannel] = None
        self.math2: Optional[MathChannel] = None

        # Initialize FFT analyzer
        self.fft_analyzer = FFTAnalyzer()

        # Vector display (lazy-loaded, requires 'fun' extras)
        self._vector_display = None

    @property
    def vector_display(self):
        """Access vector graphics display functionality.

        Requires the 'fun' extras to be installed:
            pip install "SCPI-Instrument-Control[fun]"

        Returns:
            VectorDisplay instance for XY mode graphics

        Raises:
            ImportError: If 'fun' extras are not installed

        Example:
            >>> scope.vector_display.enable_xy_mode()
            >>> circle = Shape.circle(radius=0.8)
            >>> scope.vector_display.draw(circle)
        """
        if self._vector_display is None:
            try:
                from scpi_control.vector_graphics import VectorDisplay

                self._vector_display = VectorDisplay(self)
            except ImportError as e:
                raise ImportError("Vector graphics features require the 'fun' extras.\n" 'Install with: pip install "SCPI-Instrument-Control[fun]"') from e
        return self._vector_display

    @classmethod
    def discover_and_connect(
        cls,
        cidr: Optional[str] = None,
        *,
        model: Optional[str] = None,
        index: Optional[int] = None,
        port: int = 5025,
        scan_timeout: Optional[float] = None,
        discover_fn: Optional[Callable[..., List[Dict[str, Any]]]] = None,
        **kwargs: Any,
    ) -> "Oscilloscope":
        """Find an oscilloscope on the LAN and return it connected -- no IP needed.

        Scans only when this is called (never from the constructor). Exactly one
        match connects; none raises InstrumentNotFoundError; several raise
        AmbiguousInstrumentError unless `model` (substring of model/IDN) or
        `index` (0-based, discovery order) picks one.

        Args:
            cidr: Range to scan, e.g. "192.168.1.0/24" (default: your local /24; max /22)
            model: Case-insensitive substring selecting among several
            index: 0-based pick among the matches
            port: SCPI TCP port to probe and connect on
            scan_timeout: Per-host seconds for the scan (default 0.4 connect / 1.0 probe)
            discover_fn: Replacement for the scan (testing)
            **kwargs: Passed to the constructor (e.g. timeout=)
        """
        from scpi_control.discovery import discover_and_connect

        return discover_and_connect(cls, "scope", cidr=cidr, model=model, index=index, port=port, scan_timeout=scan_timeout, discover_fn=discover_fn, **kwargs)

    def connect(self) -> None:
        """Establish connection to the oscilloscope.

        This method connects to the oscilloscope, detects the model, and initializes
        model-specific capabilities and channels.

        Raises:
            SiglentConnectionError: If connection fails
            SiglentTimeoutError: If connection times out
        """
        logger.info(f"Connecting to oscilloscope at {self.host}:{self.port}")
        self._connection.connect()
        logger.info("Connected successfully")

        # Verify connection by getting device identification
        try:
            idn_string = self.identify()
            self._device_info = self._parse_idn(idn_string)
            logger.info(f"Connected to: {self._device_info.get('model', 'Unknown')}")

            # Detect model capability
            self.model_capability = detect_model_from_idn(idn_string)
            logger.info(f"Model capability: {self.model_capability}")

            # Resolve wire dialect: explicit override > model registry > legacy
            self.dialect = self._dialect_override or getattr(self.model_capability, "dialect", "legacy")
            self._scpi_commands = SCPICommandSet(self.dialect, self.model_capability.scpi_variant)
            logger.info(f"Using SCPI dialect: {self.dialect} (variant: {self.model_capability.scpi_variant})")
            self._capabilities = build_scope_capabilities(self._scpi_commands, self.model_capability)

            # Per-dialect connect-time setup (e.g. response-header suppression)
            for setup_command in CONNECT_SETUP.get(self.dialect, []):
                self.write(setup_command)

            # Create channels dynamically based on model capability
            self._create_channels()

            # Create math channels
            self._create_math_channels()

            # Update device info with capability information
            self._device_info["series"] = self.model_capability.series
            self._device_info["num_channels"] = str(self.model_capability.num_channels)
            self._device_info["bandwidth_mhz"] = str(self.model_capability.bandwidth_mhz)

        except Exception as e:
            logger.error(f"Failed to identify device or initialize: {e}")
            self.disconnect()
            raise exceptions.SiglentConnectionError(f"Connected but failed to identify device: {e}")

    def disconnect(self) -> None:
        """Close connection to the oscilloscope."""
        logger.info("Disconnecting from oscilloscope")
        # Release instrument-side state while the link is still up
        try:
            self.measurement.cleanup()
        except Exception as e:
            logger.debug(f"Measurement cleanup skipped: {e}")
        self._connection.disconnect()
        self._device_info = None
        self.model_capability = None
        self._scpi_commands = None
        self._capabilities = None
        self.dialect = None

        # Remove dynamically created channels
        for i in self._channel_numbers:
            channel_attr = f"channel{i}"
            if hasattr(self, channel_attr):
                delattr(self, channel_attr)
        self._channel_numbers = []

        # Clear math channels
        self.math1 = None
        self.math2 = None

    @property
    def is_connected(self) -> bool:
        """Check if connected to oscilloscope.

        Returns:
            True if connected, False otherwise
        """
        return self._connection.is_connected

    def write(self, command: str) -> None:
        """Send a SCPI command to the oscilloscope.

        Args:
            command: SCPI command string

        Raises:
            SiglentConnectionError: If not connected
            CommandError: If command contains invalid characters
        """
        logger.debug(f"Write: {command}")
        self._connection.write(command)

    def query(self, command: str) -> str:
        """Send a SCPI query and get the response.

        Args:
            command: SCPI query command

        Returns:
            Response string from oscilloscope

        Raises:
            SiglentConnectionError: If not connected
            SiglentTimeoutError: If query times out
            CommandError: If command contains invalid characters
        """
        logger.debug(f"Query: {command}")
        response = self._connection.query(command)
        logger.debug(f"Response: {response}")
        return response

    def read_raw(self, size: Optional[int] = None, framing: Framing = Framing.AUTO) -> bytes:
        """Read raw binary data from oscilloscope.

        Args:
            size: Number of bytes to read (None for all available)
            framing: What the caller knows the response to be (see
                connection.framing.Framing). What happens when BOTH size and
                framing are given is transport-specific, not a uniform
                "ignored": SocketConnection's exact-size path never reaches
                the framing code, so framing is genuinely ignored there.
                MockConnection's BLOCK check instead runs unconditionally,
                BEFORE size truncation -- a declaration the canned response
                cannot honour still raises CommandError even with size set,
                deliberately, so a wrong wire-shape declaration cannot hide
                behind a truncated read.

        Returns:
            Raw binary data
        """
        return self._connection.read_raw(size, framing=framing)

    def identify(self) -> str:
        """Get device identification string.

        Returns:
            Device identification string (manufacturer, model, serial, firmware)

        Example:
            'Siglent Technologies,SDS824X HD,SERIAL123,1.0.0.0'
        """
        return self.query("*IDN?")

    def reset(self) -> None:
        """Reset oscilloscope to default settings.

        Note: This may take several seconds to complete.
        """
        logger.info("Resetting oscilloscope to defaults")
        self.write("*RST")

    def clear_status(self) -> None:
        """Clear status registers."""
        self.write("*CLS")

    def get_error(self) -> str:
        """Unsupported: neither Siglent scope dialect documents an error-queue query.

        Legacy scopes use CMR?/EXR? registers; the modern programming guide
        documents no error queue at all. The old SYST:ERR? implementation
        always timed out on real hardware.
        """
        raise NotImplementedError("No SCPI error-queue query exists on either Siglent scope dialect (legacy scopes expose CMR?/EXR? registers instead).")

    def wait_complete(self) -> None:
        """Wait for all pending operations to complete."""
        self.query("*OPC?")

    def trigger_single(self) -> None:
        """Arm a one-shot (single) acquisition."""
        if self.dialect == "tektronix":
            self.write(self._get_command("set_stop_after", mode="SEQuence"))
            self.write(self._get_command("run"))
        elif self.dialect == "modern":
            # SINGle self-arms on the modern dialect; there is no ARM command (guide p.482)
            self.write(self._get_command("set_trigger_mode", mode="SINGle"))
        else:
            self.write(self._get_command("set_trigger_mode", mode="SINGLE"))
            self.write(self._get_command("arm_trigger"))

    def trigger_force(self) -> None:
        """Force a trigger event."""
        self.write(self._get_command("force_trigger"))

    def run(self) -> None:
        """Start acquisition."""
        if self.dialect == "tektronix":
            # A prior single-shot leaves STOPAfter latched to SEQuence
            self.write(self._get_command("set_stop_after", mode="RUNSTop"))
        self.write(self._get_command("run"))

    def stop(self) -> None:
        """Stop acquisition."""
        self.write(self._get_command("stop"))

    def acquisition_status(self) -> str:
        """Query the acquisition state, normalized across dialects.

        Returns:
            One of 'ARM', 'READY', 'AUTO', 'TRIGD', 'STOP', 'ROLL'.
        """
        if self.dialect == "lecroy":
            # LeCroy has no SAST-style status query. TRIG_MODE? exposes STOP;
            # INR? bit 0 reports "new signal acquired" (MAUI remote manual).
            mode = self.query(self._get_command("get_trigger_mode")).strip().upper()
            if mode.endswith("STOP"):
                return "STOP"
            inr = int(self.query(self._get_command("get_acq_status")).strip().split()[-1])
            if inr & 1:
                return "TRIGD"
            return "AUTO" if mode.endswith("AUTO") else "READY"
        return normalize_status(self.query(self._get_command("get_acq_status")))

    def new_acquisition_ready(self) -> Optional[bool]:
        """True if a new acquisition has completed since the last check.

        Returns None when the active dialect has no way to tell us, which callers
        must treat as "no gate available" rather than as False -- a False would
        stall the live view forever on those dialects.

        The underlying INR? register is READ-AND-CLEAR: reading it consumes the
        event. This method is therefore the single permitted consumer. Do not read
        get_new_data anywhere else, and do not call this method twice per tick
        expecting the same answer.
        """
        if not self._has_command("get_new_data"):
            return None
        try:
            response = self.query(self._get_command("get_new_data"))
            return bool(_parse_inr(response) & 0x01)
        except (SiglentError, ValueError):
            # A gate we cannot read is a gate we do not have, for this tick only.
            return None

    def record_length(self) -> Optional[int]:
        """The full acquisition length in points, or None if the dialect can't say.

        This is :ACQuire:POINts?, NOT :WAVeform:MAXPoint? -- the latter is the
        maximum points a single transfer can carry, not how many the record
        actually holds. A caller sizing a stride from the wrong one would
        under-decimate a deep record.

        A dialect that MAPS the command is not a promise the instrument will
        answer it: firmware that doesn't implement the query (or errors on it
        while stopped) makes it fail, and so does the mock, which has no modern
        handler for it. A raise here reached the gateway's export path as a 504
        on an otherwise healthy session, so this degrades to None -- "the
        dialect can't say" -- exactly like waveform_max_points() below, and
        callers already handle None.
        """
        if not self._has_command("get_acq_points"):
            return None
        try:
            return int(float(self.query(self._get_command("get_acq_points"))))
        except (SiglentError, ValueError):
            return None

    def waveform_max_points(self) -> Optional[int]:
        """The instrument's per-:WAVeform:DATA?-transfer cap, or None if the dialect can't say.

        This is :WAVeform:MAXPoint? -- the same cap ModernTransfer.acquire
        (waveform_transfer.py) reads before deciding whether a strided record
        fits in a single window, raising FeatureNotSupportedError when it
        doesn't. A caller sizing a stride against a frame budget alone,
        ignoring this number, can turn that guard into a total live-view
        outage on a model that reports a cap below the frame budget -- size
        against min(frame_budget, this value) instead.
        """
        if not self._has_command("get_waveform_maxpoint"):
            return None
        try:
            value = int(float(self.query(self._get_command("get_waveform_maxpoint"))))
        except (SiglentError, ValueError):
            return None
        return value if value > 0 else None

    @property
    def timebase(self) -> float:
        """Get timebase setting in seconds/division."""
        return self.waveform._get_timebase()

    @timebase.setter
    def timebase(self, seconds_per_div: float) -> None:
        """Set timebase (seconds/division)."""
        self.write(self._get_command("set_time_div", tdiv=seconds_per_div))

    def set_timebase(self, seconds_per_div: float) -> None:
        """Set timebase (alias for timebase setter)."""
        self.timebase = seconds_per_div

    def auto_setup(self) -> None:
        """Perform automatic setup."""
        self.write(self._get_command("auto_setup"))

    def get_waveform(self, channel: int, provenance: bool = True, stride: Optional[int] = None) -> WaveformData:
        """Acquire waveform data from a channel.

        Convenience method that calls waveform.acquire().

        Args:
            channel: Channel number (1-4)
            provenance: Snapshot instrument settings alongside the data
                (default True; pass False on high-rate paths)
            stride: Ask the instrument to return every Nth point via
                :WAVeform:INTerval, bounding the transfer instead of pulling
                the full record and striding it down afterward. This is
                instrument state, not a per-request argument: every read sets
                it explicitly, so None means "set it to 1", never "leave it
                alone" -- otherwise a stride left over from the live view
                would silently decimate the next export on this session.
                Ignored on dialects that don't document the command.

        Returns:
            WaveformData object with time and voltage arrays
        """
        return self.waveform.acquire(channel, provenance=provenance, stride=stride)

    @property
    def device_info(self) -> Optional[Dict[str, str]]:
        """Get parsed device information.

        Returns:
            Dictionary with keys: manufacturer, model, serial, firmware
            None if not connected
        """
        return self._device_info

    def _parse_idn(self, idn: str) -> Dict[str, str]:
        """Parse *IDN? response into dictionary.

        Args:
            idn: Identification string from *IDN? query

        Returns:
            Dictionary with manufacturer, model, serial, firmware
        """
        parts = idn.split(",")
        return {
            "manufacturer": parts[0].strip() if len(parts) > 0 else "",
            "model": parts[1].strip() if len(parts) > 1 else "",
            "serial": parts[2].strip() if len(parts) > 2 else "",
            "firmware": parts[3].strip() if len(parts) > 3 else "",
        }

    def _create_channels(self) -> None:
        """Create channel objects dynamically based on model capability.

        Channels are created as attributes (self.channel1, self.channel2, etc.)
        based on the number of channels supported by the model.
        """
        if self.model_capability is None:
            raise RuntimeError("Model capability not initialized. Call connect() first.")

        num_channels = self.model_capability.num_channels
        logger.info(f"Creating {num_channels} channel(s)")

        self._channel_numbers = []
        for i in range(1, num_channels + 1):
            channel = Channel(self, i)
            setattr(self, f"channel{i}", channel)
            self._channel_numbers.append(i)
            logger.debug(f"Created channel{i}")

    def _create_math_channels(self) -> None:
        """Create math channel objects.

        Math channels are always created regardless of model, as they are
        client-side computations on acquired waveform data.
        """
        self.math1 = MathChannel(self, "M1")
        self.math2 = MathChannel(self, "M2")
        logger.info("Math channels M1 and M2 created")

    @property
    def supported_channels(self) -> List[int]:
        """Get list of supported channel numbers for this model.

        Returns:
            List of channel numbers (e.g., [1, 2, 3, 4] for 4-channel model)
            Empty list if not connected

        Example:
            >>> scope.connect()
            >>> print(scope.supported_channels)
            [1, 2, 3, 4]
        """
        if self.model_capability is None:
            return []
        return list(range(1, self.model_capability.num_channels + 1))

    @property
    def capabilities(self) -> ScopeCapabilities:
        """Derived capabilities of the CONNECTED scope (dialect-resolved).

        Raises:
            SiglentConnectionError: before connect()/after disconnect() --
                capabilities depend on the resolved dialect; guessing would
                fabricate support claims.
        """
        if self._capabilities is None:
            raise exceptions.SiglentConnectionError("Not connected: capabilities depend on the resolved dialect -- call connect() first.")
        return self._capabilities

    def get_channel(self, channel_num: int) -> Optional[Channel]:
        """Get channel object by number.

        Args:
            channel_num: Channel number (1-based)

        Returns:
            Channel object or None if channel doesn't exist

        Example:
            >>> scope.connect()
            >>> ch1 = scope.get_channel(1)
        """
        channel_attr = f"channel{channel_num}"
        return getattr(self, channel_attr, None)

    def _get_command(self, command_name: str, **kwargs) -> str:
        """Get SCPI command string for this model.

        Uses the model-specific SCPI command set to retrieve the appropriate
        command syntax with parameter substitution.

        Args:
            command_name: Name of the command
            **kwargs: Parameters for command template substitution

        Returns:
            Formatted SCPI command string

        Raises:
            RuntimeError: If not connected or SCPI commands not initialized
            KeyError: If command_name is not found
            ValueError: If required parameters are missing

        Example:
            >>> scope.connect()
            >>> cmd = scope._get_command("set_voltage_div", ch=1, vdiv="1V")
        """
        if self._scpi_commands is None:
            raise RuntimeError("SCPI commands not initialized. Call connect() first.")

        return self._scpi_commands.get_command(command_name, **kwargs)

    def _has_command(self, command_name: str) -> bool:
        """True if the active dialect/variant defines this command."""
        return self._scpi_commands is not None and self._scpi_commands.has_command(command_name)

    def __enter__(self):
        """Context manager entry."""
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        self.disconnect()
        return False

    def __repr__(self) -> str:
        """String representation."""
        if self.is_connected and self._device_info:
            model = self._device_info.get("model", "Unknown")
            return f"Oscilloscope({model} at {self.host}:{self.port})"
        return f"Oscilloscope({self.host}:{self.port}, disconnected)"
