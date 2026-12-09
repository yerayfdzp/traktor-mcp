"""MIDI link between the assistant and Traktor Pro (python-rtmidi, Windows MM).

Setup flow
----------
1. Install loopMIDI (Tobias Erichsen) and create two virtual ports:

   * ``Claude to Traktor`` -- the assistant writes, Traktor reads (MIDI In).
   * ``Traktor to Claude`` -- Traktor writes its feedback (MIDI Out), the
     assistant reads.

   Windows lists every loopMIDI port both as an input and as an output, and
   python-rtmidi appends the port index to the name (``Claude to Traktor 1``),
   so ports are looked up by substring.
2. In Traktor: *Preferences > Controller Manager > Add... > Import from
   disk...* (older versions: *Add... > Import TSI > Import Other...*) the generated
   ``Claude Control.tsi`` (see :mod:`traktor_mcp.catalog`).  Never use the
   big *Import* button at the bottom of Preferences: it can replace every
   controller mapping already loaded.  To re-import, first select the old
   *Claude Control* device (never the person's own controller) and
   *Edit... > Delete* it: every import adds a device and all stay active.
   Check that the
   device's *In-Port* is ``Claude to Traktor`` and its *Out-Port* is
   ``Traktor to Claude``.
3. Open a :class:`MidiLink` (or use it as a context manager) and drive
   Traktor through :class:`traktor_mcp.live.TraktorLive`.

The link sends Note On / Note Off / Control Change messages with a small
pause between them (Traktor drops messages that arrive in the same instant
on some systems) and records, from a listener callback that python-rtmidi
runs on its own thread, the last value Traktor sent for every
``(type, channel, number)`` address together with a timestamp.

Channels are 1-16 everywhere in this module (the wire value is 0-15).
"""

from __future__ import annotations

import logging
import math
import sys
import threading
import time
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Callable, Iterable, NamedTuple, Protocol, Sequence

__all__ = [
    "DEFAULT_OUT_PORT",
    "DEFAULT_IN_PORT",
    "DEFAULT_DELAY_S",
    "MidiError",
    "MidiPortsMissingError",
    "MidiValueError",
    "MidiClosedError",
    "MidiMessage",
    "MidiValue",
    "MidiState",
    "MidiTransport",
    "MidiLink",
    "encode",
    "decode",
    "list_ports",
    "find_port",
]

logger = logging.getLogger(__name__)

#: Port the assistant writes to (Traktor's MIDI In).
DEFAULT_OUT_PORT = "Claude to Traktor"
#: Port the assistant reads from (Traktor's MIDI Out).
DEFAULT_IN_PORT = "Traktor to Claude"
#: Default pause after every message, in seconds.
DEFAULT_DELAY_S = 0.005

_NOTE_OFF = 0x80
_NOTE_ON = 0x90
_CONTROL_CHANGE = 0xB0
_MESSAGE_TYPES = ("note", "cc")

Key = tuple[str, int, int]


class MidiError(Exception):
    """Base class of the errors raised by this module."""


class MidiPortsMissingError(MidiError):
    """The loopMIDI ports needed to talk to Traktor do not exist."""


class MidiValueError(MidiError, ValueError):
    """A channel, note, controller or value is out of range."""


class MidiClosedError(MidiError):
    """The link is not open."""


class MidiMessage(NamedTuple):
    """One short MIDI message: ``('note'|'cc', channel 1-16, number, value)``.

    For notes ``value`` is the velocity; 0 means Note Off.
    """

    type: str
    channel: int
    number: int
    value: int

    @property
    def key(self) -> Key:
        """Address of the message without its value."""
        return (self.type, self.channel, self.number)


@dataclass(frozen=True)
class MidiValue:
    """Last value received on one address.

    Attributes:
        value: 0-127 (velocity for notes, 0 after a Note Off).
        timestamp: ``time.time()`` when it arrived.
        monotonic: ``time.monotonic()`` when it arrived (for ordering).
    """

    value: int
    timestamp: float
    monotonic: float

    def age(self) -> float:
        """Seconds since the value arrived."""
        return max(0.0, time.monotonic() - self.monotonic)


# --------------------------------------------------------------------------
# Encoding
# --------------------------------------------------------------------------


def _check_range(label: str, value: int, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise MidiValueError(f"{label} must be an integer, not {value!r}")
    if not low <= value <= high:
        raise MidiValueError(f"{label} must be {low}-{high}, not {value}")
    return value


def encode(message: MidiMessage) -> list[int]:
    """Return the three bytes of ``message``.

    A note with value 0 is sent as a real Note Off (``0x8n``), which every
    host -- Traktor included -- treats as a button release.
    """
    if message.type not in _MESSAGE_TYPES:
        raise MidiValueError(f"unknown MIDI message type: {message.type!r}")
    channel = _check_range("channel", message.channel, 1, 16) - 1
    number = _check_range("note/controller", message.number, 0, 127)
    value = _check_range("value", message.value, 0, 127)
    if message.type == "cc":
        return [_CONTROL_CHANGE | channel, number, value]
    status = _NOTE_ON if value else _NOTE_OFF
    return [status | channel, number, value]


def decode(data: Sequence[int]) -> MidiMessage | None:
    """Parse a raw message; return ``None`` for anything but notes and CCs.

    Note On with velocity 0 and Note Off both give a note with value 0.
    """
    if len(data) < 3:
        return None
    status, number, value = int(data[0]), int(data[1]) & 0x7F, int(data[2]) & 0x7F
    kind, channel = status & 0xF0, (status & 0x0F) + 1
    if kind == _CONTROL_CHANGE:
        return MidiMessage("cc", channel, number, value)
    if kind == _NOTE_ON:
        return MidiMessage("note", channel, number, value)
    if kind == _NOTE_OFF:
        return MidiMessage("note", channel, number, 0)
    return None


# --------------------------------------------------------------------------
# Received state
# --------------------------------------------------------------------------


class MidiState:
    """Thread-safe store of the last value received per address."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[Key, MidiValue] = {}

    def update(self, message: MidiMessage) -> None:
        """Record ``message`` as the current value of its address."""
        entry = MidiValue(message.value, time.time(), time.monotonic())
        with self._lock:
            self._values[message.key] = entry

    def feed(self, data: Sequence[int]) -> MidiMessage | None:
        """Decode raw bytes and record them; return the decoded message."""
        message = decode(data)
        if message is not None:
            self.update(message)
        return message

    def get(self, msg_type: str, channel: int, number: int) -> MidiValue | None:
        """Return the last value of an address, or ``None`` if never seen."""
        with self._lock:
            return self._values.get((msg_type, channel, number))

    def snapshot(self) -> dict[Key, MidiValue]:
        """Return a copy of every recorded value."""
        with self._lock:
            return dict(self._values)

    def clear(self) -> None:
        """Forget every recorded value."""
        with self._lock:
            self._values.clear()


# --------------------------------------------------------------------------
# Transport protocol (what traktor_mcp.live needs)
# --------------------------------------------------------------------------


class MidiTransport(Protocol):
    """Minimal interface of a MIDI link, so tests can inject a fake one."""

    def send_note(self, channel: int, note: int, velocity: int) -> None:
        """Send Note On (``velocity`` 1-127) or Note Off (``velocity`` 0)."""

    def send_cc(self, channel: int, controller: int, value: int) -> None:
        """Send a Control Change."""

    def last_value(self, msg_type: str, channel: int, number: int) -> MidiValue | None:
        """Return the last value Traktor sent on that address."""


# --------------------------------------------------------------------------
# Ports
# --------------------------------------------------------------------------

PortFactory = Callable[[], Any]


def _rtmidi() -> Any:
    try:
        import rtmidi  # noqa: PLC0415 - optional at import time
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise MidiError("python-rtmidi is not installed") from exc
    return rtmidi


def _rtapi(rtmidi: Any) -> Any:
    """Windows MultiMedia on Windows (loopMIDI); rtmidi's default elsewhere."""
    if sys.platform == "win32":
        return rtmidi.API_WINDOWS_MM
    return rtmidi.API_UNSPECIFIED


def _default_out() -> Any:
    rtmidi = _rtmidi()
    try:
        return rtmidi.MidiOut(rtapi=_rtapi(rtmidi))
    except Exception as exc:  # rtmidi.RtMidiError and friends
        raise MidiError(f"cannot create a MIDI output: {exc}") from exc


def _default_in() -> Any:
    rtmidi = _rtmidi()
    try:
        return rtmidi.MidiIn(rtapi=_rtapi(rtmidi))
    except Exception as exc:  # rtmidi.RtMidiError and friends
        raise MidiError(f"cannot create a MIDI input: {exc}") from exc


def _port_names(port: Any) -> list[str]:
    try:
        return [str(name) for name in port.get_ports()]
    except Exception as exc:  # rtmidi.RtMidiError and friends
        raise MidiError(f"cannot list MIDI ports: {exc}") from exc


def list_ports(
    *,
    out_factory: PortFactory = _default_out,
    in_factory: PortFactory = _default_in,
) -> dict[str, list[str]]:
    """Return ``{'inputs': [...], 'outputs': [...]}`` as seen by rtmidi."""
    outputs = out_factory()
    try:
        inputs = in_factory()
        try:
            return {"inputs": _port_names(inputs), "outputs": _port_names(outputs)}
        finally:
            _delete(inputs)
    finally:
        _delete(outputs)


def find_port(names: Iterable[str], wanted: str) -> int | None:
    """Return the index of the first port whose name contains ``wanted``.

    The comparison ignores case.  An exact match (or ``wanted`` followed by
    rtmidi's index suffix) wins over a longer name that merely contains it.
    """
    needle = wanted.strip().lower()
    if not needle:
        raise MidiValueError("port name must not be empty")
    candidates = [(i, n.lower()) for i, n in enumerate(names) if needle in n.lower()]
    if not candidates:
        return None
    for index, name in candidates:
        rest = name[len(needle):].strip() if name.startswith(needle) else None
        if rest is not None and (rest == "" or rest.isdigit()):
            return index
    if len(candidates) > 1:
        logger.warning("several MIDI ports contain %r; using the first", wanted)
    return candidates[0][0]


def _delete(port: Any) -> None:
    try:
        port.close_port()
    except Exception:  # noqa: BLE001 - best effort cleanup
        logger.debug("closing MIDI port failed", exc_info=True)
    delete = getattr(port, "delete", None)
    if callable(delete):
        try:
            delete()
        except Exception:  # noqa: BLE001 - best effort cleanup
            logger.debug("deleting MIDI port failed", exc_info=True)


def _missing_message(missing: list[str], outputs: list[str], inputs: list[str]) -> str:
    wanted = ", ".join(repr(name) for name in missing)
    return (
        f"MIDI port(s) not found: {wanted}. Create them in loopMIDI (two virtual "
        f"ports named {DEFAULT_OUT_PORT!r} and {DEFAULT_IN_PORT!r}), keep loopMIDI "
        "running, and select them as In-Port / Out-Port of the imported "
        "'Claude Control' device in Traktor's Controller Manager. "
        f"Available outputs: {outputs or 'none'}; inputs: {inputs or 'none'}."
    )


# --------------------------------------------------------------------------
# Link
# --------------------------------------------------------------------------


class MidiLink:
    """Two-way MIDI connection with Traktor through loopMIDI ports.

    Args:
        out_port: substring of the output port name (assistant -> Traktor).
        in_port: substring of the input port name (Traktor -> assistant);
            ``None`` opens no input (no feedback, every state is unknown).
        delay: pause after each message, in seconds.
        out_factory / in_factory: create the rtmidi ``MidiOut`` / ``MidiIn``
            objects (Windows MultiMedia API by default); injectable for tests.
        sleep: function used for the pause (injectable for tests).

    The link is not opened by the constructor: call :meth:`open` or use it
    as a context manager.
    """

    def __init__(
        self,
        out_port: str = DEFAULT_OUT_PORT,
        in_port: str | None = DEFAULT_IN_PORT,
        *,
        delay: float = DEFAULT_DELAY_S,
        out_factory: PortFactory = _default_out,
        in_factory: PortFactory = _default_in,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if (isinstance(delay, bool) or not isinstance(delay, (int, float))
                or not math.isfinite(delay) or delay < 0):
            raise MidiValueError(f"delay must be a finite number >= 0, not {delay!r}")
        self.out_port = out_port
        self.in_port = in_port
        self.delay = delay
        self._out_factory = out_factory
        self._in_factory = in_factory
        self._sleep = sleep
        self._send_lock = threading.Lock()
        self._out: Any = None
        self._in: Any = None
        self.out_name: str | None = None
        self.in_name: str | None = None
        self.state = MidiState()

    # -- lifecycle ---------------------------------------------------------

    @property
    def is_open(self) -> bool:
        """``True`` while the output port is open."""
        return self._out is not None

    def open(self) -> "MidiLink":
        """Open the ports and start listening; return ``self``.

        Raises:
            MidiPortsMissingError: a port does not exist.
            MidiError: rtmidi failed to open a port.
        """
        if self.is_open:
            return self
        # Feedback heard in an earlier session may be stale (a deck may have
        # started meanwhile), so the safety checks start from "unknown".
        self.state.clear()
        out = self._out_factory()
        inp = None
        try:
            if self.in_port:
                inp = self._in_factory()
            out_index, in_index = self._resolve(out, inp)
            self._open_out(out, out_index)
            if inp is not None and in_index is not None:
                self._open_in(inp, in_index)
        except BaseException:
            _delete(out)
            if inp is not None:
                _delete(inp)
            self._out = self._in = None
            self.out_name = self.in_name = None
            raise
        logger.info("MIDI link open: out=%r in=%r", self.out_name, self.in_name)
        return self

    def _resolve(self, out: Any, inp: Any) -> tuple[int, int | None]:
        outputs = _port_names(out)
        inputs = _port_names(inp) if inp is not None else []
        out_index = find_port(outputs, self.out_port)
        in_index = find_port(inputs, self.in_port) if self.in_port else None
        missing = [] if out_index is not None else [self.out_port]
        if self.in_port and in_index is None:
            missing.append(self.in_port)
        if missing:
            raise MidiPortsMissingError(_missing_message(missing, outputs, inputs))
        if out_index is None:  # pragma: no cover - guarded by the check above
            raise MidiPortsMissingError(_missing_message([self.out_port], outputs, inputs))
        self.out_name = outputs[out_index]
        self.in_name = inputs[in_index] if in_index is not None else None
        return out_index, in_index

    def _open_out(self, out: Any, index: int) -> None:
        try:
            out.open_port(index)
        except Exception as exc:  # rtmidi errors
            raise MidiError(f"cannot open MIDI output {self.out_name!r}: {exc}") from exc
        self._out = out

    def _open_in(self, inp: Any, index: int) -> None:
        try:
            inp.open_port(index)
            inp.ignore_types(sysex=True, timing=True, active_sense=True)
            inp.set_callback(self._on_message)
        except Exception as exc:  # rtmidi errors
            raise MidiError(f"cannot open MIDI input {self.in_name!r}: {exc}") from exc
        self._in = inp

    def close(self) -> None:
        """Stop listening and close both ports (safe to call twice).

        Waits for a :meth:`send` running on another thread, so the rtmidi
        output object is never freed while it is in use.
        """
        with self._send_lock:
            inp, out = self._in, self._out
            self._in = self._out = None
        if inp is not None:
            try:
                inp.cancel_callback()
            except Exception:  # noqa: BLE001 - best effort cleanup
                logger.debug("cancel_callback failed", exc_info=True)
            _delete(inp)
        self.state.clear()
        if out is not None:
            _delete(out)
            logger.info("MIDI link closed")

    def __enter__(self) -> "MidiLink":
        return self.open()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # -- listener ----------------------------------------------------------

    def _on_message(self, event: tuple[Sequence[int], float], _data: Any = None) -> None:
        """rtmidi input callback (runs on rtmidi's listener thread)."""
        try:
            message = self.state.feed(event[0])
        except Exception:  # noqa: BLE001 - never raise into rtmidi's thread
            logger.exception("bad MIDI input %r", event)
            return
        if message is not None:
            logger.debug("MIDI in %s", message)

    def last_value(self, msg_type: str, channel: int, number: int) -> MidiValue | None:
        """Return the last value Traktor sent on that address, if any."""
        return self.state.get(msg_type, channel, number)

    # -- output ------------------------------------------------------------

    def send(self, message: MidiMessage) -> None:
        """Send one message, then pause for :attr:`delay` seconds."""
        data = encode(message)
        with self._send_lock:
            out = self._out
            if out is None:
                raise MidiClosedError("the MIDI link is not open; call open() first")
            try:
                out.send_message(data)
            except Exception as exc:  # rtmidi errors
                raise MidiError(f"cannot send MIDI message {message}: {exc}") from exc
            logger.debug("MIDI out %s", message)
            if self.delay:
                self._sleep(self.delay)

    def send_note(self, channel: int, note: int, velocity: int) -> None:
        """Send Note On (``velocity`` 1-127) or Note Off (``velocity`` 0)."""
        self.send(MidiMessage("note", channel, note, velocity))

    def send_cc(self, channel: int, controller: int, value: int) -> None:
        """Send Control Change ``controller`` = ``value`` (0-127)."""
        self.send(MidiMessage("cc", channel, controller, value))
