"""Per-dialect waveform transfer strategies.

Legacy Siglent speaks WF? DAT2 with fixed code-per-division scaling;
Tektronix speaks the CURVe protocol scaled by the WFMOutpre preamble; LeCroy
(Task 15) speaks WF? ALL scaled by the WAVEDESC descriptor; modern Siglent
(Task 18, audit H9) speaks the documented :WAVeform:SOURce/PREamble/DATA
subsystem, also scaled by a WAVEDESC-shaped descriptor but with an explicit
code_per_div field the LeCroy path does not have. The IEEE-488.2
definite-length block framing is shared by all of them.
"""

import logging
import re
import struct
from typing import TYPE_CHECKING, Optional

import numpy as np

from scpi_control import exceptions
from scpi_control.connection.framing import Framing
from scpi_control.waveform import (
    WAVEFORM_CODE_CENTER,
    WAVEFORM_CODE_PER_DIV_8BIT,
    WAVEFORM_CODE_PER_DIV_16BIT,
    WaveformData,
)

if TYPE_CHECKING:
    from scpi_control.oscilloscope import Oscilloscope

logger = logging.getLogger(__name__)


def parse_ieee_block(raw_data: bytes, dtype, *, error_context: str = "") -> np.ndarray:
    """Parse an IEEE-488.2 definite-length block into a numpy array.

    Args:
        raw_data: Raw bytes containing a "#<n><length><data>" block (with an
            optional prefix before the "#", e.g. Siglent's "DESC," header).
        dtype: numpy dtype of the packed samples (np.int8 or np.int16).
        error_context: Extra context appended to error messages, e.g.
            "host 1.2.3.4:5025, command 'C1:WF? DAT2'".

    Returns:
        Numpy array of raw data codes.

    Raises:
        exceptions.CommandError: If the block is malformed.
    """

    def _err(message: str) -> str:
        return f"{message} ({error_context})" if error_context else message

    if not raw_data:
        raise exceptions.CommandError(_err("Invalid waveform format: empty response"))

    # Look for the # character indicating block data
    header_end = raw_data.find(b"#")
    if header_end == -1:
        raise exceptions.CommandError(_err("Invalid waveform format: no # found in block header"))

    if header_end + 2 > len(raw_data):
        raise exceptions.CommandError(_err("Invalid waveform format: truncated block header"))

    # Parse IEEE 488.2 definite length block
    # Format: #<n><length><data>
    # where n is number of digits in length
    n_digit_char = chr(raw_data[header_end + 1])
    if not n_digit_char.isdigit():
        raise exceptions.CommandError(_err(f"Invalid waveform format: non-numeric length digit '{n_digit_char}'"))

    n_digits = int(n_digit_char)
    if n_digits <= 0:
        raise exceptions.CommandError(_err(f"Invalid waveform format: length digit must be positive (got {n_digits})"))

    length_field_start = header_end + 2
    length_field_end = length_field_start + n_digits
    if length_field_end > len(raw_data):
        raise exceptions.CommandError(_err("Invalid waveform format: truncated length field"))

    length_field = raw_data[length_field_start:length_field_end]
    if not re.fullmatch(rb"\d+", length_field):
        raise exceptions.CommandError(_err(f"Invalid waveform format: non-numeric length field '{length_field.decode(errors='ignore')}'"))

    data_length = int(length_field)
    data_start = length_field_end
    data_end = data_start + data_length

    if data_end > len(raw_data):
        raise exceptions.CommandError(_err("Invalid waveform format: declared data length exceeds available data"))

    # Extract binary data
    binary_data = raw_data[data_start:data_end]

    # Convert to numpy array
    if dtype == np.int16:
        # 16-bit signed data
        if data_length % 2:
            raise exceptions.CommandError(_err("Invalid waveform format: WORD data length must be even"))

    data = np.frombuffer(binary_data, dtype=dtype)

    return data


def count_rail_samples(codes: np.ndarray) -> int:
    """Count raw codes at either end of the digitiser's range (clipped signal).

    A 16-bit code is allowed one 8-bit step of margin, because a front end with
    fewer than 16 bits cannot reach the extreme values.
    """
    info = np.iinfo(codes.dtype)
    step = 256 if info.bits == 16 else 1
    return int(np.count_nonzero((codes > info.max - step) | (codes <= info.min + step)))


class SiglentTransfer:
    """WF? DAT2 transfer with code-per-division scaling (current behavior, moved)."""

    def __init__(self, scope: "Oscilloscope"):
        self._scope = scope

    def acquire(self, channel: int, format: str = "BYTE", stride: Optional[int] = None) -> WaveformData:
        """Acquire waveform data from a channel via WF? DAT2.

        Args:
            channel: Channel number (1-4)
            format: Data format - 'BYTE' only ('WORD' raises
                FeatureNotSupportedError; this dialect has no documented
                width selector)
            stride: Unused on this dialect -- legacy Siglent has no documented
                :WAVeform:INTerval-equivalent command, so nothing is written.
                Accepted only so callers can pass it uniformly regardless of
                which transfer make_transfer() selected.

        Returns:
            WaveformData object with time and voltage arrays

        Raises:
            FeatureNotSupportedError: If format='WORD' is requested
            InvalidParameterError: If an invalid format is requested
            CommandError: If acquisition fails
        """
        # Validate format pre-flight, before any wire access
        fmt = format.upper()
        if fmt == "WORD":
            raise exceptions.FeatureNotSupportedError(
                "format='WORD' is not supported on the legacy Siglent dialect: the programming guide "
                "(RC01020-E01C) documents no command to select 16-bit transfer width -- WAVEFORM_SETUP/WFSU "
                "(p.144-145) sets only sparsing, point count and first point -- and WF? DAT2 answers one byte "
                "per sample (p.141-142). Use format='BYTE'."
            )
        if fmt != "BYTE":
            raise exceptions.InvalidParameterError(f"Invalid format: {format}")

        # Get channel configuration
        ch = f"C{channel}"
        voltage_scale = self._scope.waveform._get_voltage_scale(ch)
        voltage_offset = self._scope.waveform._get_voltage_offset(ch)
        timebase = self._scope.waveform._get_timebase()
        sample_rate = self._scope.waveform._get_sample_rate()

        # Request waveform data; hold the connection lock so no other thread
        # can slip a query between the command and its binary response
        waveform_command = self._scope._get_command("get_waveform", ch=channel)
        with self._scope._connection.lock:
            self._scope.write(waveform_command)
            raw_data = self._scope.read_raw(framing=Framing.BLOCK)

        # Parse waveform data - only BYTE is supported on legacy dialect
        dtype = np.int8

        error_context = f"host {self._scope.host}:{self._scope.port}, command '{waveform_command}'"
        voltage_data = parse_ieee_block(raw_data, dtype, error_context=error_context)
        record_length = len(voltage_data)

        # Convert to voltage using scale and offset
        # Formula: Voltage = (code - code_offset) * code_scale + voltage_offset
        # For 8-bit data: typically code_offset = 127 (or 128), code_scale = voltage_scale / 25
        voltage = self._convert_to_voltage(voltage_data, voltage_scale, voltage_offset)

        # Generate time axis
        time = self._generate_time_axis(record_length, sample_rate, timebase)

        logger.info(f"Acquired {record_length} samples from channel {channel}")

        return WaveformData(
            time=time,
            voltage=voltage,
            channel=channel,
            sample_rate=sample_rate,
            record_length=record_length,
            timebase=timebase,
            voltage_scale=voltage_scale,
            voltage_offset=voltage_offset,
            rail_samples=count_rail_samples(voltage_data),
        )

    def _convert_to_voltage(self, codes: np.ndarray, voltage_scale: float, voltage_offset: float) -> np.ndarray:
        """Convert raw ADC codes to voltage values.

        Uses conversion formula from Siglent SCPI programming manual:
        voltage = (code - code_center) * (voltage_scale / code_per_div) - voltage_offset

        For 8-bit ADC:  25 codes per vertical division
        For 16-bit ADC: 6400 codes per vertical division

        Args:
            codes: Raw ADC code values (signed int8 or int16)
            voltage_scale: Voltage scale in volts/division
            voltage_offset: Voltage offset in volts

        Returns:
            Voltage array in volts
        """
        # Select conversion constants based on ADC resolution
        if codes.dtype == np.int8:
            code_per_div = WAVEFORM_CODE_PER_DIV_8BIT
        else:  # 16-bit data
            code_per_div = WAVEFORM_CODE_PER_DIV_16BIT

        # Convert codes to voltage using Siglent formula
        # Since we use signed integers, center code is 0
        voltage = (codes.astype(np.float64) - WAVEFORM_CODE_CENTER) * (voltage_scale / code_per_div) - voltage_offset

        return voltage

    def _generate_time_axis(self, num_samples: int, sample_rate: float, timebase: float) -> np.ndarray:
        """Generate time axis for waveform.

        Args:
            num_samples: Number of samples
            sample_rate: Sample rate in Sa/s
            timebase: Timebase in s/div

        Returns:
            Time array in seconds
        """
        # Calculate time interval
        dt = 1.0 / sample_rate

        # Generate time axis (centered at trigger point)
        # Typically trigger is at center of screen (14 divisions total, 7 left of trigger)
        total_time = num_samples * dt
        trigger_position = total_time / 2  # Assume trigger at center

        time = np.arange(num_samples) * dt - trigger_position

        return time


# "or larger" per the MSO4/5/6 manual p.2-341/2-342 -- deliberately above any
# shipping Tek record length so the window always covers the whole record; the
# instrument clamps to its own maximum and NR_Pt? then reports the real count.
_TEK_MAX_RECORD_POINTS = 1_000_000_000


class TektronixTransfer:
    """CURVe? transfer scaled by the WFMOutpre preamble (Tek PMs, Task 7 citations)."""

    def __init__(self, scope: "Oscilloscope"):
        self._scope = scope

    def acquire(self, channel: int, format: str = "BYTE", stride: Optional[int] = None) -> WaveformData:
        """Acquire waveform data from a channel via the CURVe protocol.

        Args:
            channel: Channel number (1-4)
            format: Data format - only 'BYTE' (8-bit, DATa:WIDth 1) is
                supported today; 'WORD' (16-bit) is a follow-up.
            stride: Unused on this dialect -- no documented Tektronix
                equivalent to :WAVeform:INTerval. Accepted only so callers
                can pass it uniformly regardless of which transfer
                make_transfer() selected.

        Returns:
            WaveformData scaled by the WFMOutpre preamble (ymult/yoff/yzero for
            volts, xincr/xzero/pt_off for the time axis).

        Raises:
            FeatureNotSupportedError: If a non-BYTE format is requested.
            CommandError: If the CURVe block is malformed.
        """
        if format.upper() != "BYTE":
            raise exceptions.FeatureNotSupportedError("16-bit waveform transfer on tektronix is not supported yet (DATa:WIDth 1 only)")
        scope = self._scope
        scope.write(scope._get_command("set_data_source", ch=channel))
        scope.write(scope._get_command("set_data_encoding"))
        scope.write(scope._get_command("set_data_width"))
        # Widen the transfer window BEFORE asking how many points it holds.
        # NR_Pt? is window-relative (MSO4/5/6 manual p.2-1461), so querying it
        # first measures whatever narrow window a prior script or a recalled
        # setup left behind -- and the old code then wrote that same number
        # back to DATa:STOP, making the truncation permanent. p.2-341/2-342
        # sanctions exactly this: "set DATa:STARt to 1 and DATa:STOP to the
        # maximum record length, or larger". Using "or larger" avoids needing
        # HORizontal:RECOrdlength?, whose spelling we cannot cite for the
        # TBS1000/MSO2 families (their manuals are not in docs/).
        scope.write(scope._get_command("set_data_start", start=1))
        scope.write(scope._get_command("set_data_stop", stop=_TEK_MAX_RECORD_POINTS))
        n_points = int(float(scope.query(scope._get_command("get_wfm_nr_pt"))))
        xincr = float(scope.query(scope._get_command("get_wfm_xincr")))
        xzero = float(scope.query(scope._get_command("get_wfm_xzero")))
        # WFMOutpre:PT_Off? is MSO2-only (absent from the TBS1000C WFMOutpre
        # subsystem, per Task 7's manual audit) -- default to 0 (trigger at
        # record start) when the active dialect/variant doesn't define it.
        if scope._has_command("get_wfm_pt_off"):
            pt_off = float(scope.query(scope._get_command("get_wfm_pt_off")))
        else:
            pt_off = 0.0
        ymult = float(scope.query(scope._get_command("get_wfm_ymult")))
        yzero = float(scope.query(scope._get_command("get_wfm_yzero")))
        yoff = float(scope.query(scope._get_command("get_wfm_yoff")))

        command = scope._get_command("get_waveform")
        with scope._connection.lock:
            scope.write(command)
            raw = scope.read_raw(framing=Framing.BLOCK)
        codes = parse_ieee_block(raw, np.int8, error_context=f"host {scope.host}:{scope.port}, command '{command}'")

        # Detects a short/truncated transfer (NR_Pt? promised more samples
        # than CURVe? actually delivered). It does NOT catch a rejected
        # DATa:STOP write-back: in that case NR_Pt? and CURVe? would agree on
        # the stale window, so this comparison would see no mismatch.
        if n_points != len(codes):
            logger.warning(
                "WFMOutpre:NR_Pt? promised %d points but CURVe? returned %d (host %s:%s, channel %d) -- the record may be truncated.",
                n_points,
                len(codes),
                scope.host,
                scope.port,
                channel,
            )

        voltage = (codes.astype(np.float64) - yoff) * ymult + yzero
        time = xzero + (np.arange(len(codes)) - pt_off) * xincr
        voltage_scale = scope.waveform._get_voltage_scale(f"C{channel}")
        timebase = scope.waveform._get_timebase()
        logger.info(f"Acquired {len(codes)} samples from channel {channel} (tektronix)")
        return WaveformData(
            time=time,
            voltage=voltage,
            channel=channel,
            sample_rate=1.0 / xincr if xincr else None,
            record_length=len(codes),
            timebase=timebase,
            voltage_scale=voltage_scale,
            rail_samples=count_rail_samples(codes),
        )


# WAVEDESC field offsets, per the MAUI remote manual's TEMPLATE? definition.
_WAVEDESC_COMM_TYPE = 32  # int16: 0 = byte, 1 = word
_WAVEDESC_DESC_LEN = 36  # int32: descriptor block length (typ. 346)
_WAVEDESC_USER_TEXT_LEN = 40  # int32
_WAVEDESC_TRIGTIME_LEN = 48  # int32: TRIGTIME_ARRAY byte length (0 unless sequence/segment mode)
_WAVEDESC_RISTIME_LEN = 52  # int32: RIS_TIME_ARRAY byte length (0 unless RIS mode)
_WAVEDESC_ARRAY_COUNT = 116  # int32: number of samples
_WAVEDESC_VERTICAL_GAIN = 156  # float32
_WAVEDESC_VERTICAL_OFFSET = 160  # float32
_WAVEDESC_HORIZ_INTERVAL = 176  # float32
_WAVEDESC_HORIZ_OFFSET = 180  # float64


def parse_wavedesc(payload: bytes, *, error_context: str = "") -> dict:
    """Parse the WAVEDESC descriptor out of a LeCroy WF? ALL payload (CORD LO)."""
    start = payload.find(b"WAVEDESC")
    if start == -1:
        message = "Invalid LeCroy waveform: no WAVEDESC descriptor found"
        raise exceptions.CommandError(f"{message} ({error_context})" if error_context else message)
    desc_len = struct.unpack_from("<i", payload, start + _WAVEDESC_DESC_LEN)[0]
    user_text_len = struct.unpack_from("<i", payload, start + _WAVEDESC_USER_TEXT_LEN)[0]
    # Per the WAVEDESC template, DATA_ARRAY_1 follows WAVEDESC + USER_TEXT +
    # TRIGTIME_ARRAY + RIS_TIME_ARRAY. The two array lengths are 0 for a plain
    # single-shot capture but non-zero in sequence/RIS modes, and must be
    # skipped or the sample data is read from the wrong offset.
    trigtime_len = struct.unpack_from("<i", payload, start + _WAVEDESC_TRIGTIME_LEN)[0]
    ristime_len = struct.unpack_from("<i", payload, start + _WAVEDESC_RISTIME_LEN)[0]
    return {
        "comm_type": struct.unpack_from("<h", payload, start + _WAVEDESC_COMM_TYPE)[0],
        "desc_len": desc_len,
        "user_text_len": user_text_len,
        "trigtime_len": trigtime_len,
        "ristime_len": ristime_len,
        "wave_array_count": struct.unpack_from("<i", payload, start + _WAVEDESC_ARRAY_COUNT)[0],
        "vertical_gain": struct.unpack_from("<f", payload, start + _WAVEDESC_VERTICAL_GAIN)[0],
        "vertical_offset": struct.unpack_from("<f", payload, start + _WAVEDESC_VERTICAL_OFFSET)[0],
        "horiz_interval": struct.unpack_from("<f", payload, start + _WAVEDESC_HORIZ_INTERVAL)[0],
        "horiz_offset": struct.unpack_from("<d", payload, start + _WAVEDESC_HORIZ_OFFSET)[0],
        "data_offset": start + desc_len + user_text_len + trigtime_len + ristime_len,
    }


class LeCroyTransfer:
    """WF? ALL transfer scaled by the WAVEDESC descriptor (MAUI remote manual)."""

    def __init__(self, scope: "Oscilloscope"):
        self._scope = scope

    def acquire(self, channel: int, format: str = "BYTE", stride: Optional[int] = None) -> WaveformData:
        """Acquire waveform data from a channel via WF? ALL.

        Args:
            channel: Channel number (1-4)
            format: Data format - 'BYTE' or 'WORD'
            stride: Unused on this dialect -- no documented LeCroy equivalent
                to :WAVeform:INTerval. Accepted only so callers can pass it
                uniformly regardless of which transfer make_transfer()
                selected.
        """
        scope = self._scope
        fmt = "WORD" if format.upper() == "WORD" else "BYTE"
        scope.write(scope._get_command("set_comm_format", fmt=fmt))
        scope.write(scope._get_command("set_comm_order"))
        command = scope._get_command("get_waveform", ch=channel)
        with scope._connection.lock:
            scope.write(command)
            raw = scope.read_raw(framing=Framing.BLOCK)
        context = f"host {scope.host}:{scope.port}, command '{command}'"
        payload = parse_ieee_block(raw, np.uint8, error_context=context).tobytes()
        meta = parse_wavedesc(payload, error_context=context)
        dtype = np.int16 if meta["comm_type"] == 1 else np.int8
        codes = np.frombuffer(payload, dtype=dtype, count=meta["wave_array_count"], offset=meta["data_offset"])
        voltage = meta["vertical_gain"] * codes.astype(np.float64) - meta["vertical_offset"]
        time = meta["horiz_offset"] + np.arange(len(codes)) * meta["horiz_interval"]
        logger.info(f"Acquired {len(codes)} samples from channel {channel} (lecroy)")
        return WaveformData(
            time=time,
            voltage=voltage,
            channel=channel,
            sample_rate=1.0 / meta["horiz_interval"] if meta["horiz_interval"] else None,
            record_length=len(codes),
            timebase=scope.waveform._get_timebase(),
            voltage_scale=scope.waveform._get_voltage_scale(f"C{channel}"),
            rail_samples=count_rail_samples(codes),
        )


# Modern-dialect WAVEDESC field offsets -- SDS Series Programming Guide EN11G
# p.755-756 (Table 1). Structurally the same 346-byte WAVEDESC layout as the
# LeCroy descriptor above (_WAVEDESC_* constants), but kept as its own table:
# the modern voltage formula (ModernTransfer.acquire, below) reads an
# EXPLICIT code_per_div field the LeCroy path never touches, and the two
# dialects must stay independently editable (Task 15 vs Task 18).
_MODERN_COMM_TYPE = 32  # short: 0=byte, 1=word
_MODERN_WAVE_ARRAY_COUNT = 116  # long: number of data points
_MODERN_DATA_INTERVAL = 136  # long: = :WAVeform:INTerval, echoed back (p.755)
# VERTICAL_GAIN/VERTICAL_OFFSET (156/160) are probe-FREE (BNC frame) --
# CONFIRMED on real hardware, not just the guide's wording: on a real
# SDS824X HD (fw 3.8.12.1.1.3.6, measured 2026-07-31), setting
# :CHANnel1:PROBe VALue,1.00E+01 makes the display read 20 V/div while this
# field still reports 2.0, and a 1.0 V displayed offset stays 1.0 at 10x.
# ModernTransfer.acquire multiplies both by the probe ratio (queried via
# :CHANnel:PROBe?) to recover the displayed (probe-referred) values.
_MODERN_VERTICAL_GAIN = 156  # float: V/div, no probe attenuation (measured 2026-07-31)
_MODERN_VERTICAL_OFFSET = 160  # float, also probe-free -- see comment above
_MODERN_CODE_PER_DIV = 164  # float
_MODERN_ADC_BIT = 172  # short: front-end resolution (p.756). 16 on an SDS824X HD
_MODERN_HORIZ_INTERVAL = 176  # float: 1/sample_rate
_MODERN_HORIZ_OFFSET = 180  # double: trigger offset, seconds


def parse_modern_wavedesc(payload: bytes, *, error_context: str = "") -> dict:
    """Parse the WAVEDESC out of a modern-dialect :WAVeform:PREamble? response.

    SDS Series Programming Guide EN11G p.755-756 (Table 1). Unlike the LeCroy
    WAVEDESC (parse_wavedesc above), the modern descriptor's vertical_gain is
    "the value of vertical scale [...] without probe attenuation" (V/div) and
    a SEPARATE code_per_div field is needed to turn it into volts/code -- see
    the p.758 worked formula in ModernTransfer.acquire below.
    """

    def _err(message: str) -> str:
        return f"{message} ({error_context})" if error_context else message

    if len(payload) < _MODERN_HORIZ_OFFSET + 8:
        raise exceptions.CommandError(_err(f"Invalid modern WAVEDESC: expected at least {_MODERN_HORIZ_OFFSET + 8} bytes, got {len(payload)}"))
    return {
        "comm_type": struct.unpack_from("<h", payload, _MODERN_COMM_TYPE)[0],
        "wave_array_count": struct.unpack_from("<i", payload, _MODERN_WAVE_ARRAY_COUNT)[0],
        # Echoed back purely so acquire() can cross-check it against the
        # stride it actually requested -- see the DATA_INTERVAL mismatch
        # warning below. Not otherwise used to scale anything.
        "data_interval": struct.unpack_from("<i", payload, _MODERN_DATA_INTERVAL)[0],
        "vertical_gain": struct.unpack_from("<f", payload, _MODERN_VERTICAL_GAIN)[0],
        "vertical_offset": struct.unpack_from("<f", payload, _MODERN_VERTICAL_OFFSET)[0],
        "code_per_div": struct.unpack_from("<f", payload, _MODERN_CODE_PER_DIV)[0],
        # Needed to interpret code_per_div: on a >8-bit front end the field
        # describes the NATIVE code space even when BYTE is the transfer
        # width -- see the effective_code_per_div note in acquire().
        "adc_bit": struct.unpack_from("<h", payload, _MODERN_ADC_BIT)[0],
        "horiz_interval": struct.unpack_from("<f", payload, _MODERN_HORIZ_INTERVAL)[0],
        "horiz_offset": struct.unpack_from("<d", payload, _MODERN_HORIZ_OFFSET)[0],
    }


_DATA_INTERVAL_STATE_ATTR = "_data_interval_mismatch_state"


def _note_data_interval_mismatch(scope: "Oscilloscope", channel: int, requested: int, reported: int) -> None:
    """Once-per-transition warning for a DATA_INTERVAL echo that disagrees
    with the stride we asked for (see ModernTransfer.acquire above).

    This runs on every acquire() -- including stride==1 on the export path --
    so logging every call would write one WARNING per frame, indefinitely, at
    up to four frames a second if real hardware's echo disagreed persistently.
    Same discipline as the poll-path fix in server/adapters.py: one WARNING
    when the mismatch starts, one recovery WARNING when it stops (same level,
    deliberately -- an operator or alert filtering at WARNING must see the
    disagreement both start AND clear, or the log is exactly as ambiguous as
    it was before this fix for that reader), nothing while it persists.

    State is stored ON THE SCOPE INSTANCE, keyed by channel, rather than on
    `self` of the calling Transfer: make_transfer() builds a brand new
    ModernTransfer for every single acquire() call (see waveform.py's
    Waveform.acquire), so there is no longer-lived Transfer object to carry
    the previous call's state across. The Oscilloscope instance IS session-
    long, and keying by channel keeps a mismatching channel 1 and a healthy
    channel 2 from flapping each other's state.
    """
    # Sets `scope._data_interval_mismatch_state` (a private dict, keyed by
    # channel) on the Oscilloscope instance passed in as `scope` -- an
    # attribute this module injects rather than one declared in
    # Oscilloscope.__init__. It has to live somewhere that outlives a single
    # acquire() call, and the ModernTransfer instance calling this function
    # does not (see the docstring above); the scope instance is the only
    # object here that does.
    state = getattr(scope, _DATA_INTERVAL_STATE_ATTR, None)
    if state is None:
        state = {}
        setattr(scope, _DATA_INTERVAL_STATE_ATTR, state)
    mismatched = reported != requested
    was_mismatched = state.get(channel, False)
    if mismatched and not was_mismatched:
        logger.warning(
            "Requested :WAVeform:INTerval %d but PREamble reported DATA_INTERVAL %d (host %s:%s, channel %d) -- the returned record length/time axis may not be scaled the way this driver assumes.",
            requested,
            reported,
            scope.host,
            scope.port,
            channel,
        )
    elif not mismatched and was_mismatched:
        logger.warning(
            "DATA_INTERVAL now matches the requested :WAVeform:INTerval %d again (host %s:%s, channel %d) -- the prior mismatch has cleared.",
            requested,
            scope.host,
            scope.port,
            channel,
        )
    state[channel] = mismatched


class ModernTransfer:
    """:WAVeform: SOURce/PREamble/DATA/MAXPoint transfer for modern-dialect Siglent scopes.

    SDS Series Programming Guide EN11G pp.748-758 (audit H9, Task 18): the
    legacy "C{ch}:WF? DAT2" transfer has ZERO occurrences anywhere in this
    855-page guide (full-text search). This class replaces it for
    dialect="modern" scopes; SiglentTransfer above is unchanged and keeps
    serving dialect="legacy" scopes.

    Task 19 (deep-memory chunking, p.753): a single :WAVeform:DATA? transfer
    is capped at :WAVeform:MAXPoint points; acquire() below reads the
    PREamble's wave_array_count (the FULL record length) and loops
    :WAVeform:STARt in MAXPoint-sized windows until the whole record is read.

    Task 3 stride follow-up: that STARt-driven loop is only correct when
    stride is 1 (`start` is advanced by the count of points already
    delivered, which is the same space as :WAVeform:STARt only when nothing
    is being decimated). A stride > 1 therefore takes a DIFFERENT, narrower
    path below: a single, unlooped window sized to the (already strided)
    record length, since the live view's request is <= the gateway's dense
    budget (DENSE_MAX_POINTS, 100 000 by default) and always capped by
    :WAVeform:MAXPoint? in the adapter, so it fits one window. If a strided
    record ever needed more than one window, acquire() raises rather than
    mis-assemble it -- the general chunking loop is deliberately NOT made
    stride-aware, so the proven stride=1/export path is untouched.
    """

    def __init__(self, scope: "Oscilloscope"):
        self._scope = scope

    def acquire(self, channel: int, format: str = "BYTE", stride: Optional[int] = None) -> WaveformData:
        """Acquire waveform data from a channel via :WAVeform:SOURce/PREamble/DATA.

        Args:
            channel: Channel number (1-4)
            format: Data format - 'BYTE' or 'WORD' (default: 'BYTE'); sets
                :WAVeform:WIDTh before the transfer so COMM_TYPE in the
                preamble matches what DATA? actually sends.
            stride: Sets :WAVeform:INTerval before the transfer so the
                instrument returns every Nth point instead of the driver
                pulling the full record and striding it down after the wire
                transfer. :WAVeform:INTerval is instrument state, not a
                per-request argument -- a value left over from a previous
                caller (e.g. the live view) would silently decimate the next
                export on this session. So this is ALWAYS written explicitly,
                including when stride is None, which writes 1 (no
                decimation) rather than leaving whatever was last set.

        Returns:
            WaveformData scaled by the PREamble's vertical_gain/
            vertical_offset/code_per_div (volts) and horiz_offset/
            horiz_interval (time). For a record longer than
            :WAVeform:MAXPoint, the codes from every window are concatenated
            in STARt order before scaling, so the returned arrays cover the
            entire record_length, not just the first window.

        Raises:
            InvalidParameterError: If a non-BYTE/WORD format is requested, or
                stride is not a positive integer.
            CommandError: If either binary block is malformed.
            FeatureNotSupportedError: If a stride > 1 would need more than one
                :WAVeform:DATA? window (see the class docstring) -- this is a
                loud refusal rather than a silently mis-assembled read.
        """
        format = format.upper()
        if format not in ("BYTE", "WORD"):
            raise exceptions.InvalidParameterError(f"Invalid format: {format}")
        if stride is not None and stride < 1:
            raise exceptions.InvalidParameterError(f"stride must be a positive integer (got {stride})")
        # int(...), not just `stride or 1`: a float stride (e.g. a caller's
        # ceil-division producing 2.5 -- or 2.0, benign here but not
        # guaranteed elsewhere) must not be written to the wire as-is, since
        # :WAVeform:INTerval is a real SCPI command argument, not a Python
        # value.
        effective_stride = int(stride) if stride else 1
        scope = self._scope

        # One acquisition is ONE compound exchange (base.py:23-24). Source,
        # width and interval are instrument state that DATA? answers against,
        # so a concurrent caller flipping either between two windows would have
        # its halves assembled into a single waveform. Held across the whole
        # transfer rather than per window -- which is all the inner locks this
        # replaces ever covered.
        with scope._connection.lock:
            # Source (and width) must be selected before PREamble?/DATA? read
            # them back -- both act "using the source specified by
            # :WAVeform:SOURce" (guide p.748/p.754).
            scope.write(scope._get_command("set_waveform_source", ch=channel))
            scope.write(scope._get_command("set_waveform_width", value=format))

            if scope._has_command("set_waveform_interval"):
                # Always explicit, never inherited: see the stride docstring note
                # above on interval being instrument state rather than a
                # per-request argument. Guarded so a future dialect without the
                # command (were one ever routed through ModernTransfer) is
                # unaffected rather than raising KeyError. Written BEFORE the
                # PREamble? read below -- load-bearing, not incidental: the
                # preamble must be read back under the interval this call asked
                # for, not whatever a previous caller (e.g. the live view) left
                # set, or that stride would leak into this read.
                #
                # DO NOT "optimize" this to skip the write when the value hasn't
                # changed, or when stride is None -- that reintroduces the exact
                # leak this comment warns about, silently. The guard is
                # tests/test_oscilloscope_waveform_stride.py::
                # test_a_stride_left_over_from_a_prior_read_does_not_leak_into_the_next_one,
                # which pins the observable failure (a strided read followed by a
                # plain read on the same connection must return the FULL record).
                # Confirmed by mutation test (Task 7): making this write
                # conditional on `stride is not None` makes that test fail with
                # 143 points back instead of 1000.
                scope.write(scope._get_command("set_waveform_interval", value=effective_stride))

            scope.write(scope._get_command("get_waveform_preamble"))
            preamble_raw = scope.read_raw(framing=Framing.BLOCK)
            preamble_context = f"host {scope.host}:{scope.port}, command ':WAVeform:PREamble?'"
            preamble_payload = parse_ieee_block(preamble_raw, np.uint8, error_context=preamble_context).tobytes()
            meta = parse_modern_wavedesc(preamble_payload, error_context=preamble_context)

            if meta["code_per_div"] == 0:
                raise exceptions.CommandError(f"Modern WAVEDESC code_per_div is 0 ({preamble_context})")

            # Hardware truth (SDS824X HD fw 3.8.12.1.1.3.6, measured 2026-07-31):
            # the preamble's VERTICAL_GAIN and VERTICAL_OFFSET are probe-FREE
            # (BNC frame). With :CHANnel1:PROBe VALue,1.00E+01 the display reads
            # 20 V/div but the preamble still reports gain 2.0, and a 1.0 V
            # displayed offset stays voff 1.0 at 10x. The p.756 note "without
            # probe attenuation" is literal. Multiply the BNC-frame result by the
            # probe ratio or every 10x-probe capture is 10x too small. Queried
            # ONCE per acquire (not per chunking window below) -- the ratio is
            # channel state, not something that changes mid-transfer.
            probe_ratio = float(scope.query(scope._get_command("get_probe_ratio", ch=channel)))

            # The one thing code cannot settle: whether a real instrument's
            # DATA_INTERVAL echo (and therefore its HORIZ_INTERVAL scaling, used
            # below for the time axis) actually reflects the stride we requested.
            # A mismatch must not be invisible -- log it, but don't raise; a
            # disagreement here is a scaling risk, not a malformed read. This runs
            # on EVERY acquire(), including stride==1 on the export path, so the
            # cadence has to be once-per-transition rather than once-per-call: a
            # real instrument that disagreed persistently would otherwise log one
            # WARNING per frame, indefinitely, at up to four frames a second.
            _note_data_interval_mismatch(scope, channel, effective_stride, meta["data_interval"])

            dtype = np.int16 if meta["comm_type"] == 1 else np.int8
            # wave_array_count (WAVEDESC address 116-119, p.756) is "Number of
            # data points in the data array" -- the FULL record, at EVERY stride.
            # Measured on a real SDS824X HD (fw 3.8.12.1.1.3.6) 2026-07-30: with
            # ACQ:POINts=50000 it reported 50000 at :WAVeform:INTerval 1, 2, 7 and
            # 10 alike, while DATA? returned 50000/25000/7142/5000. This reverses
            # the earlier assumption (that it reported the strided count), which
            # the mock carried too; both changed together, as that assumption's
            # own note said they would if hardware disagreed.
            #
            # WAVE_ARRAY_1 (addr 60) is NOT a substitute: the guide (p.755) calls
            # it "the number of transmitted bytes" but the instrument leaves it at
            # the full count as well. Nothing in the preamble reports what DATA?
            # will actually send, so it has to be computed -- by FLOOR division
            # (50000/7 -> 7142, not 7143).
            record_length = meta["wave_array_count"]
            expected_points = record_length // effective_stride

            # :WAVeform:MAXPoint? (p.753) is Query-only: the scope reports its own
            # per-transfer cap, there is no setter. int(float(...)) matches this
            # module's existing NR1/NR3-tolerant parsing (see TektronixTransfer's
            # get_wfm_nr_pt above).
            max_points = int(float(scope.query(scope._get_command("get_waveform_maxpoint"))))
            if max_points <= 0:
                # A malformed/zero response must not spin the loop forever --
                # fall back to reading the whole record in one window.
                max_points = max(record_length, 1)

            data_context = f"host {scope.host}:{scope.port}, command ':WAVeform:DATA?'"

            if effective_stride == 1:
                # The proven export path: completely unchanged from before
                # stride existed.
                chunks = []
                start = 0
                while start < record_length:
                    # STARt and DATA? are coupled (DATA? answers "using the source
                    # specified by :WAVeform:SOURce" AND the current STARt window),
                    # which is why this whole transfer -- not just this window --
                    # lives under one lock acquisition (see the outer `with` above).
                    scope.write(scope._get_command("set_waveform_start", value=start))
                    scope.write(scope._get_command("get_waveform_data"))
                    data_raw = scope.read_raw(framing=Framing.BLOCK)
                    chunk = parse_ieee_block(data_raw, dtype, error_context=data_context)
                    if chunk.size == 0:
                        # A well-behaved instrument only returns an empty window at
                        # end-of-record, which the `while` condition above already
                        # excludes -- this guards against a non-conformant one
                        # instead of looping forever.
                        break
                    chunks.append(chunk)
                    start += chunk.size

                codes = np.concatenate(chunks) if chunks else np.array([], dtype=dtype)
            else:
                # Deliberately NOT the general chunking loop, and deliberately not
                # made stride-aware: `start` there is advanced by chunk.size (points
                # already delivered, in the STRIDED/transmitted space) but written
                # to :WAVeform:STARt and compared against record_length -- the same
                # space as chunk.size only when stride is 1. Beyond one window, a
                # second iteration would re-request source points the first window
                # already delivered, silently duplicating a stretch of the record
                # (and building `time` over the wrong `n`). The live view's request
                # is always <= the gateway's dense budget (DENSE_MAX_POINTS, 100 000
                # by default) and always capped by :WAVeform:MAXPoint? in the
                # adapter, so it fits one window; a strided read
                # that would not fit raises instead of mis-assembling.
                #
                # The cap applies to what CROSSES THE WIRE, so it is compared
                # against expected_points (the decimated count), not against the
                # full record -- decimation is precisely what brings a deep record
                # under the cap, and comparing the full record here would refuse
                # reads that fit with room to spare.
                if expected_points > max_points:
                    raise exceptions.FeatureNotSupportedError(
                        f"Strided read of {expected_points} points ({record_length} at stride="
                        f"{effective_stride}) exceeds this instrument's per-transfer cap of "
                        f"{max_points} points (:WAVeform:MAXPoint?); multi-window strided reads "
                        f"are not supported ({data_context})"
                    )
                scope.write(scope._get_command("set_waveform_start", value=0))
                scope.write(scope._get_command("get_waveform_data"))
                data_raw = scope.read_raw(framing=Framing.BLOCK)
                codes = parse_ieee_block(data_raw, dtype, error_context=data_context)

                # A short window here is the one failure that would otherwise be
                # INVISIBLE. Unlike the stride==1 branch nothing loops to collect a
                # remainder, and the time axis below is sized off whatever did
                # arrive -- so a truncated record comes back looking perfectly
                # well-formed, just quietly missing its tail. Nothing in the
                # preamble reports the transmitted count (see expected_points
                # above), which is exactly why this has to be checked rather than
                # read back.
                if codes.size < expected_points:
                    raise exceptions.CommandError(
                        f"Strided read returned {codes.size} points, but a {record_length}-point "
                        f"record at stride {effective_stride} should deliver {expected_points}; "
                        f"refusing to scale a truncated record into a time axis that would look "
                        f"correct ({data_context})"
                    )

        # SDS Series Programming Guide EN11G p.758 ("Read Waveform Data",
        # analog example, Step 3): "voltage value (V) = code value
        # *(vdiv /code_per_div) - voffset". vdiv/voffset/code_per_div are the
        # PREamble's vertical_gain/vertical_offset/code_per_div fields
        # (WAVEDESC addresses 156-159/160-163/164-167). Confirmed against the
        # guide's own worked numbers: code=-11, vdiv=10, code_per_div=30,
        # voffset=14.5 -> -11*(10/30)-14.5 = -18.167 V, matching the guide's
        # own printed "-18.167 V" exactly.
        # code_per_div describes the NATIVE code space, not the transferred
        # one. MEASURED on a real SDS824X HD (fw 3.8.12.1.1.3.6) 2026-07-30:
        # the preamble reports Adc_bit=16 and code_per_div=7680 under BOTH
        # :WAVeform:WIDTh BYTE and WORD -- BYTE does not get its own smaller
        # scale, the instrument just sends the HIGH BYTE of the 16-bit code.
        # So a BYTE read must divide code_per_div by 256 (7680 -> 30) or every
        # volt comes back 256x too small: a 3.075 Vpp signal read as 0.0119792
        # Vpp, while the scope's own :MEASure MEAN (1.45474 V) agreed with the
        # WORD read (1.45602 V). BYTE is this driver's DEFAULT width, so that
        # was every default waveform read on an HD instrument.
        #
        # Guarded on adc_bit so a genuinely 8-bit front end (which reports its
        # code_per_div in the 8-bit space already) is untouched.
        effective_code_per_div = meta["code_per_div"]
        if meta["comm_type"] == 0 and meta["adc_bit"] > 8:
            effective_code_per_div /= 256.0
        # probe_ratio (queried above, once per acquire) converts the BNC-frame
        # result back to the probe-referred (displayed) volts -- see the
        # probe_ratio comment above and the _MODERN_VERTICAL_GAIN comment at
        # the top of this module.
        voltage = (codes.astype(np.float64) * (meta["vertical_gain"] / effective_code_per_div) - meta["vertical_offset"]) * probe_ratio

        # SDS Series Programming Guide EN11G p.759 ("Read Waveform Data",
        # Step 4): "time value(S) = delay-(timebase*grid/2)+index*interval".
        # delay/interval are the PREamble's horiz_offset/horiz_interval;
        # "timebase" (s/div) is read via the existing :TIMebase:SCALe? getter
        # rather than decoded from the WAVEDESC's Timebase field (address
        # 324-325), which is a MODEL-DEPENDENT enumerated index into a table
        # this guide explicitly says is not universal ("Different models have
        # different time base enumeration", p.756, Table 2) -- decoding it
        # would mean inventing a mapping the guide itself withholds.
        # grid=10 for the SDS800X HD/SDS5000X/SDS2000X families this project
        # targets (p.759); SHS800X/SHS1000X use 12 and are out of scope.
        #
        # NOTE: this is NOT "horiz_offset + i*interval" (a simpler-looking but
        # WRONG equivalence) -- verified against the guide's own worked
        # example (delay=1.72E-8, timebase=20E-9, interval=2E-10): the
        # documented first-point time is -8.28E-08 s, which only the
        # delay-(timebase*grid/2) form reproduces.
        #
        # HORIZ_INTERVAL is the ACQUISITION's sample spacing and does NOT
        # track :WAVeform:INTerval -- measured constant at 1.0e-08 across
        # strides 1/2/7/10 on a real SDS824X HD (see the record_length note
        # above). Delivered points are therefore `stride` samples apart, and
        # the spacing between them is horiz_interval * stride. Using
        # horiz_interval unscaled compresses the trace into 1/stride of the
        # real sweep: at stride 7 a live frame claimed 7.14e-5 s of a 5.0e-4 s
        # window, an x-axis wrong by 7x on every thinned frame while looking
        # entirely well-formed.
        grid = 10
        timebase = scope.waveform._get_timebase()
        n = len(codes)
        point_interval = meta["horiz_interval"] * effective_stride
        time = meta["horiz_offset"] - (timebase * grid / 2) + np.arange(n) * point_interval

        logger.info(f"Acquired {n} samples from channel {channel} (modern)")
        return WaveformData(
            time=time,
            voltage=voltage,
            channel=channel,
            # The EFFECTIVE rate of the trace being returned (1/stride of the
            # acquisition rate on a decimated read), not the acquisition rate
            # -- this is what a consumer needs to reconstruct `time`, and what
            # any FFT or frequency-axis built from it depends on.
            sample_rate=(1.0 / point_interval) if point_interval else None,
            record_length=n,
            timebase=timebase,
            # Also probe-referred (display frame), consistent with `voltage`
            # above and with provenance's :CHANnel:SCALe? readback.
            voltage_scale=meta["vertical_gain"] * probe_ratio,
            voltage_offset=meta["vertical_offset"] * probe_ratio,
            rail_samples=count_rail_samples(codes),
        )


def make_transfer(scope: "Oscilloscope"):
    """Select the waveform transfer strategy for a connected scope's dialect."""
    dialect = getattr(scope, "dialect", None) or "legacy"
    if dialect == "tektronix":
        return TektronixTransfer(scope)
    if dialect == "lecroy":
        return LeCroyTransfer(scope)
    if dialect == "modern":
        return ModernTransfer(scope)
    return SiglentTransfer(scope)
