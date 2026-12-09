"""Tests for traktor_mcp.midi (MIDI link through loopMIDI ports).

Everything runs against fake rtmidi port objects, except
``test_real_rtmidi_lists_ports`` which only asks python-rtmidi (Windows MM)
for the port names: it opens no port and sends nothing.
"""

from __future__ import annotations

import threading
from typing import Any, Callable

import pytest

from traktor_mcp import midi
from traktor_mcp.midi import MidiLink, MidiMessage

OUT_NAMES = ["Microsoft GS Wavetable Synth 0", "Claude to Traktor 1", "Traktor to Claude 2"]
IN_NAMES = ["Claude to Traktor 0", "Traktor to Claude 1"]


class FakePort:
    """Stand-in for rtmidi.MidiOut / rtmidi.MidiIn."""

    def __init__(self, names: list[str], fail_open: bool = False) -> None:
        self.names = names
        self.fail_open = fail_open
        self.opened: int | None = None
        self.sent: list[list[int]] = []
        self.callback: Callable[..., None] | None = None
        self.closed = False
        self.ignored: dict[str, bool] = {}

    def get_ports(self) -> list[str]:
        return list(self.names)

    def open_port(self, index: int) -> None:
        if self.fail_open:
            raise RuntimeError("port busy")
        self.opened = index

    def close_port(self) -> None:
        self.closed = True

    def send_message(self, data: list[int]) -> None:
        self.sent.append(list(data))

    def set_callback(self, callback: Callable[..., None]) -> None:
        self.callback = callback

    def cancel_callback(self) -> None:
        self.callback = None

    def ignore_types(self, **kwargs: bool) -> None:
        self.ignored = kwargs


class Ports:
    """Factories that hand out (and remember) fake ports."""

    def __init__(self, outs: list[str] = OUT_NAMES, ins: list[str] = IN_NAMES,
                 fail_open: bool = False) -> None:
        self.out = FakePort(outs, fail_open)
        self.inp = FakePort(ins)

    def link(self, **kwargs: Any) -> MidiLink:
        sleeps: list[float] = kwargs.pop("sleeps", [])
        return MidiLink(out_factory=lambda: self.out, in_factory=lambda: self.inp,
                        sleep=sleeps.append, **kwargs)


# --------------------------------------------------------------------------
# Encoding
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "data"),
    [
        (MidiMessage("note", 16, 0, 127), [0x9F, 0, 127]),
        (MidiMessage("note", 16, 0, 0), [0x8F, 0, 0]),
        (MidiMessage("note", 1, 60, 1), [0x90, 60, 1]),
        (MidiMessage("cc", 15, 16, 127), [0xBE, 16, 127]),
        (MidiMessage("cc", 1, 127, 0), [0xB0, 127, 0]),
    ],
)
def test_encode(message: MidiMessage, data: list[int]) -> None:
    assert midi.encode(message) == data


@pytest.mark.parametrize(
    "message",
    [
        MidiMessage("note", 0, 0, 0),
        MidiMessage("note", 17, 0, 0),
        MidiMessage("cc", 1, 128, 0),
        MidiMessage("cc", 1, 0, 128),
        MidiMessage("cc", 1, 0, -1),
        MidiMessage("cc", 1, 0, 1.5),  # type: ignore[arg-type]
        MidiMessage("cc", 1, True, 0),  # type: ignore[arg-type]
        MidiMessage("pitch", 1, 0, 0),
    ],
)
def test_encode_rejects_bad_values(message: MidiMessage) -> None:
    with pytest.raises(midi.MidiValueError):
        midi.encode(message)


def test_decode() -> None:
    assert midi.decode([0x9F, 3, 127]) == MidiMessage("note", 16, 3, 127)
    assert midi.decode([0x9F, 3, 0]) == MidiMessage("note", 16, 3, 0)
    assert midi.decode([0x8E, 3, 64]) == MidiMessage("note", 15, 3, 0)
    assert midi.decode([0xB0, 7, 100]) == MidiMessage("cc", 1, 7, 100)
    assert midi.decode([0xE0, 0, 64]) is None  # pitch bend is ignored
    assert midi.decode([0xF8]) is None


def test_encode_decode_round_trip() -> None:
    for channel in (1, 9, 16):
        for message in (MidiMessage("cc", channel, 5, 99), MidiMessage("note", channel, 5, 99)):
            assert midi.decode(midi.encode(message)) == message


# --------------------------------------------------------------------------
# Port lookup
# --------------------------------------------------------------------------


def test_find_port_by_substring_with_rtmidi_suffix() -> None:
    assert midi.find_port(OUT_NAMES, "Claude to Traktor") == 1
    assert midi.find_port(OUT_NAMES, "traktor to claude") == 2
    assert midi.find_port(IN_NAMES, "Traktor to Claude") == 1
    assert midi.find_port(OUT_NAMES, "Missing") is None


def test_find_port_prefers_exact_name() -> None:
    names = ["My Claude to Traktor Copy 0", "Claude to Traktor 1"]
    assert midi.find_port(names, "Claude to Traktor") == 1
    assert midi.find_port(["Claude to Traktor"], "Claude to Traktor") == 0


def test_find_port_rejects_empty_name() -> None:
    with pytest.raises(midi.MidiValueError):
        midi.find_port(OUT_NAMES, "  ")


# --------------------------------------------------------------------------
# Link
# --------------------------------------------------------------------------


def test_open_uses_matching_ports_and_listens() -> None:
    ports = Ports()
    with ports.link() as link:
        assert link.is_open
        assert ports.out.opened == 1 and ports.inp.opened == 1
        assert link.out_name == "Claude to Traktor 1"
        assert link.in_name == "Traktor to Claude 1"
        assert ports.inp.callback is not None
        assert ports.inp.ignored == {"sysex": True, "timing": True, "active_sense": True}
    assert not link.is_open and ports.out.closed and ports.inp.closed


def test_custom_port_names() -> None:
    ports = Ports(outs=["Out X 0"], ins=["In Y 0"])
    link = ports.link(out_port="Out X", in_port="In Y").open()
    assert (link.out_name, link.in_name) == ("Out X 0", "In Y 0")
    link.close()
    link.close()  # idempotent


def test_missing_ports_error_explains_loopmidi() -> None:
    ports = Ports(outs=["Microsoft GS Wavetable Synth 0"], ins=[])
    with pytest.raises(midi.MidiPortsMissingError) as info:
        ports.link().open()
    text = str(info.value)
    assert "loopMIDI" in text
    assert "'Claude to Traktor'" in text and "'Traktor to Claude'" in text
    assert ports.out.closed and ports.inp.closed


def test_missing_input_only() -> None:
    ports = Ports(ins=["Claude to Traktor 0"])
    with pytest.raises(midi.MidiPortsMissingError, match="'Traktor to Claude'"):
        ports.link().open()


def test_no_input_port_requested() -> None:
    ports = Ports(ins=[])
    link = ports.link(in_port=None).open()
    assert link.in_name is None and link.is_open
    link.close()


def test_open_failure_is_wrapped() -> None:
    ports = Ports(fail_open=True)
    with pytest.raises(midi.MidiError, match="cannot open MIDI output"):
        ports.link().open()


def test_send_bytes_and_delay() -> None:
    ports, sleeps = Ports(), []
    with ports.link(delay=0.01, sleeps=sleeps) as link:
        link.send_note(16, 0, 127)
        link.send_note(16, 0, 0)
        link.send_cc(15, 16, 127)
    assert ports.out.sent == [[0x9F, 0, 127], [0x8F, 0, 0], [0xBE, 16, 127]]
    assert sleeps == [0.01, 0.01, 0.01]


def test_zero_delay_does_not_sleep() -> None:
    ports, sleeps = Ports(), []
    with ports.link(delay=0, sleeps=sleeps) as link:
        link.send_cc(1, 1, 1)
    assert sleeps == []


@pytest.mark.parametrize("delay", [-1, float("nan"), float("inf"), True, False, "0.01", None])
def test_bad_delay_rejected(delay: Any) -> None:
    with pytest.raises(midi.MidiValueError):
        MidiLink(delay=delay)


class _FakeRtmidi:
    API_WINDOWS_MM = "winmm"
    API_UNSPECIFIED = "unspecified"

    def __init__(self) -> None:
        self.apis: list[str] = []

    def MidiOut(self, rtapi: str) -> str:  # noqa: N802 - mirrors rtmidi
        self.apis.append(rtapi)
        return "out"

    def MidiIn(self, rtapi: str) -> str:  # noqa: N802 - mirrors rtmidi
        self.apis.append(rtapi)
        return "in"


@pytest.mark.parametrize("platform, api", [("win32", "winmm"), ("darwin", "unspecified"),
                                           ("linux", "unspecified")])
def test_default_ports_use_windows_mm_only_on_windows(
        monkeypatch: pytest.MonkeyPatch, platform: str, api: str) -> None:
    fake = _FakeRtmidi()
    monkeypatch.setattr(midi, "_rtmidi", lambda: fake)
    monkeypatch.setattr(midi.sys, "platform", platform)
    assert (midi._default_out(), midi._default_in()) == ("out", "in")
    assert fake.apis == [api, api]


def test_send_when_closed() -> None:
    link = Ports().link()
    with pytest.raises(midi.MidiClosedError):
        link.send_cc(1, 1, 1)


def test_send_bad_value_sends_nothing() -> None:
    ports = Ports()
    with ports.link() as link:
        with pytest.raises(midi.MidiValueError):
            link.send_cc(16, 0, 200)
    assert ports.out.sent == []


def test_listener_records_last_value_with_timestamp() -> None:
    ports = Ports()
    with ports.link() as link:
        callback = ports.inp.callback
        assert callback is not None
        assert link.last_value("note", 16, 0) is None
        callback(([0x9F, 0, 127], 0.0), None)
        first = link.last_value("note", 16, 0)
        callback(([0x8F, 0, 0], 0.001), None)
        callback(([0xBF, 0, 100], 0.001), None)
        callback(([0xF0, 1, 2, 0xF7], 0.0), None)  # ignored, no crash
        callback(([], 0.0), None)
        latest = link.last_value("note", 16, 0)
        assert first is not None and first.value == 127
        assert latest is not None and latest.value == 0
        assert latest.monotonic >= first.monotonic and latest.timestamp > 0
        assert latest.age() >= 0
        assert link.last_value("cc", 16, 0).value == 100  # type: ignore[union-attr]
        assert set(link.state.snapshot()) == {("note", 16, 0), ("cc", 16, 0)}


def test_state_clear() -> None:
    state = midi.MidiState()
    state.feed([0xB0, 1, 2])
    state.clear()
    assert state.snapshot() == {}


def test_list_ports_with_fakes() -> None:
    ports = Ports()
    found = midi.list_ports(out_factory=lambda: ports.out, in_factory=lambda: ports.inp)
    assert found == {"inputs": IN_NAMES, "outputs": OUT_NAMES}


# --------------------------------------------------------------------------
# Real python-rtmidi (only lists ports)
# --------------------------------------------------------------------------


def test_real_rtmidi_lists_ports() -> None:
    rtmidi = pytest.importorskip("rtmidi")
    backend_errors = tuple(
        error for error in (getattr(rtmidi, "SystemError", None), getattr(rtmidi, "RtMidiError", None))
        if isinstance(error, type)
    ) + (RuntimeError,)
    try:
        found = midi.list_ports()
    except midi.MidiError as exc:
        # No MIDI backend here (e.g. CoreMIDI on a headless CI runner): skip, not fail.
        if isinstance(exc.__cause__, backend_errors):
            pytest.skip(f"the MIDI backend could not start: {exc}")
        raise
    except backend_errors as exc:
        pytest.skip(f"the MIDI backend could not start: {exc}")
    assert set(found) == {"inputs", "outputs"}
    assert all(isinstance(name, str) for names in found.values() for name in names)


# --------------------------------------------------------------------------
# Review regressions
# --------------------------------------------------------------------------


def test_reopen_forgets_feedback_from_previous_session() -> None:
    """Values heard before close() must not be trusted after a reopen.

    Traktor may have started a deck while the link was closed; a stale
    "stopped" value would let a load through on a playing deck.
    """
    ports = Ports()
    link = ports.link().open()
    assert ports.inp.callback is not None
    ports.inp.callback(([0x9F, 0, 0], 0.0), None)
    assert link.last_value("note", 16, 0) is not None
    link.close()
    assert link.last_value("note", 16, 0) is None
    link.open()
    assert link.last_value("note", 16, 0) is None
    link.close()


def test_failed_open_resets_port_names() -> None:
    ports = Ports(fail_open=True)
    link = ports.link()
    with pytest.raises(midi.MidiError):
        link.open()
    assert link.out_name is None and link.in_name is None and not link.is_open


def test_close_waits_for_a_send_in_progress() -> None:
    """close() must not free the output port while another thread sends."""
    ports = Ports()
    entered, release = threading.Event(), threading.Event()
    events: list[str] = []
    original_send = ports.out.send_message
    original_close = ports.out.close_port

    def slow_send(data: list[int]) -> None:
        entered.set()
        release.wait(2)
        events.append("send")
        original_send(data)

    def recording_close() -> None:
        events.append("close")
        original_close()

    ports.out.send_message = slow_send  # type: ignore[method-assign]
    ports.out.close_port = recording_close  # type: ignore[method-assign]
    link = ports.link(delay=0).open()
    sender = threading.Thread(target=link.send_cc, args=(1, 1, 1))
    sender.start()
    assert entered.wait(2)
    closer = threading.Thread(target=link.close)
    closer.start()
    closer.join(0.1)
    release.set()
    sender.join(2)
    closer.join(2)
    assert events == ["send", "close"]
    assert not link.is_open
