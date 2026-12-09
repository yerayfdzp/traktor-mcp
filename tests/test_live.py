"""Tests for traktor_mcp.live (high-level live control over MIDI).

A fake MIDI link records the messages and lets each test inject the
feedback Traktor would send, so the exact command -> MIDI translation and
the safety refusals are checked without loopMIDI or Traktor.

``test_real_mapping_*`` cross-check the messages against the generated
``Claude Control.tsi`` in ``TRAKTOR_MCP_REAL_DIR``: they are skipped when the
variable is not set and print nothing from the file.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import pytest

from traktor_mcp import catalog, live, tsi
from traktor_mcp.live import TraktorLive
from traktor_mcp.midi import MidiMessage, MidiValue

ON, OFF = 127, 0


class FakeLink:
    """MidiTransport that records what is sent and serves fake feedback."""

    def __init__(self) -> None:
        self.sent: list[MidiMessage] = []
        self.feedback_values: dict[tuple[str, int, int], MidiValue] = {}

    def send_note(self, channel: int, note: int, velocity: int) -> None:
        self.sent.append(MidiMessage("note", channel, note, velocity))

    def send_cc(self, channel: int, controller: int, value: int) -> None:
        self.sent.append(MidiMessage("cc", channel, controller, value))

    def last_value(self, msg_type: str, channel: int, number: int) -> MidiValue | None:
        return self.feedback_values.get((msg_type, channel, number))

    def feedback(self, name: str, target: Any, value: int) -> None:
        """Pretend Traktor reported ``value`` for ``name`` on ``target``."""
        key = catalog.midi_for(name, target)
        self.feedback_values[key] = MidiValue(value, time.time(), time.monotonic())


@pytest.fixture()
def link() -> FakeLink:
    return FakeLink()


@pytest.fixture()
def sleeps() -> list[float]:
    return []


@pytest.fixture()
def traktor(link: FakeLink, sleeps: list[float]) -> TraktorLive:
    return TraktorLive(link, catalog, press_seconds=0.02, ramp_step=4,
                       ramp_interval=0.01, sleep=sleeps.append)


def press(msg_type: str, channel: int, number: int) -> list[MidiMessage]:
    return [MidiMessage(msg_type, channel, number, ON),
            MidiMessage(msg_type, channel, number, OFF)]


def stopped(link: FakeLink, *decks: str) -> None:
    for deck in decks or live.DECKS:
        link.feedback("play_pause", deck, OFF)


# --------------------------------------------------------------------------
# Exact translation
# --------------------------------------------------------------------------


def test_press_toggle_is_note_on_off(traktor: TraktorLive, link: FakeLink,
                                     sleeps: list[float]) -> None:
    stopped(link)
    sent = traktor.press("play_pause", "a")
    assert link.sent == sent == press("note", 16, 0)
    assert sleeps == [0.02]
    traktor.press("play_pause", "D")
    assert link.sent[2:] == press("note", 16, 3)


def test_press_hold_uses_given_duration(traktor: TraktorLive, link: FakeLink,
                                        sleeps: list[float]) -> None:
    stopped(link, "A")
    traktor.press("cue", "A", hold=0.5)
    assert link.sent == press("note", 16, 4)
    assert sleeps == [0.5]


def test_press_cc_button(traktor: TraktorLive, link: FakeLink) -> None:
    traktor.save_collection()
    assert link.sent == press("cc", 15, 50)


def test_press_every_button_matches_catalog(link: FakeLink) -> None:
    traktor = TraktorLive(link, catalog, press_seconds=0, sleep=lambda _s: None)
    for command, target in catalog.iter_assignments():
        if command.kind != "button":
            continue
        link.sent.clear()
        address = catalog.midi_for(command.name, None if target == "global" else target)
        traktor.press(command.name, None if target == "global" else target, force=True)
        assert link.sent == press(*address), (command.name, target)


def test_press_rejects_value_command(traktor: TraktorLive) -> None:
    with pytest.raises(live.InvalidActionError, match="live_value tool"):
        traktor.press("volume", "A")


def test_press_rejects_unknown_command_and_target(traktor: TraktorLive) -> None:
    with pytest.raises(live.InvalidActionError):
        traktor.press("no_such_command", "A")
    with pytest.raises(live.InvalidActionError):
        traktor.press("play_pause", "E")
    with pytest.raises(live.InvalidActionError):
        traktor.press("play_pause", None)
    with pytest.raises(live.InvalidActionError):
        traktor.press("play_pause", "A", hold=-1)


def test_set_value_scales_to_cc(traktor: TraktorLive, link: FakeLink) -> None:
    stopped(link)
    traktor.set_value("tempo", "A", 0.5)
    traktor.set_value("seek_position", "B", 1.0)
    traktor.set_value("fx_knob_3", 4, 0.0)
    assert link.sent == [MidiMessage("cc", 16, catalog.midi_for("tempo", "A")[2], 64),
                         MidiMessage("cc", 16, catalog.midi_for("seek_position", "B")[2], 127),
                         MidiMessage("cc", 16, 49, 0)]


@pytest.mark.parametrize("value", [-0.01, 1.01, float("nan"), "0.5", True, None])
def test_set_value_rejects_bad_value(traktor: TraktorLive, value: Any) -> None:
    with pytest.raises(live.InvalidActionError):
        traktor.set_value("tempo", "A", value)


def test_set_value_rejects_button(traktor: TraktorLive) -> None:
    with pytest.raises(live.InvalidActionError, match="press"):
        traktor.set_value("play_pause", "A", 1.0)


# --------------------------------------------------------------------------
# Volume / crossfader ramps
# --------------------------------------------------------------------------


def test_volume_jumps_when_deck_stopped(traktor: TraktorLive, link: FakeLink) -> None:
    stopped(link, "A")
    link.feedback("volume", "A", 0)
    traktor.set_value("volume", "A", 1.0)
    assert link.sent == [MidiMessage("cc", 16, 0, 127)]


def test_volume_ramps_when_deck_playing(traktor: TraktorLive, link: FakeLink,
                                        sleeps: list[float]) -> None:
    link.feedback("play_pause", "B", ON)
    link.feedback("volume", "B", 100)
    traktor.set_value("volume", "B", 80 / 127)
    values = [m.value for m in link.sent]
    assert values == [96, 92, 88, 84, 80]
    assert all(m.key == ("cc", 16, 1) for m in link.sent)
    assert sleeps == [0.01] * 4


def test_ramp_steps_never_exceed_limit(traktor: TraktorLive, link: FakeLink) -> None:
    link.feedback("play_pause", "A", ON)
    link.feedback("volume", "A", 0)
    traktor.set_value("volume", "A", 1.0)
    values = [0] + [m.value for m in link.sent]
    assert values[-1] == 127
    assert max(abs(b - a) for a, b in zip(values, values[1:])) <= 4


def test_volume_unknown_while_playing_is_refused(traktor: TraktorLive,
                                                 link: FakeLink) -> None:
    link.feedback("play_pause", "A", ON)
    with pytest.raises(live.StateUnknownError):
        traktor.set_value("volume", "A", 0.2)
    assert link.sent == []
    traktor.set_value("volume", "A", 0.2, force=True)
    assert link.sent == [MidiMessage("cc", 16, 0, 25)]


def test_volume_unknown_play_state_counts_as_playing(traktor: TraktorLive,
                                                     link: FakeLink) -> None:
    with pytest.raises(live.StateUnknownError):
        traktor.set_value("volume", "C", 0.0)


def test_ramp_starts_from_last_sent_value(traktor: TraktorLive, link: FakeLink) -> None:
    link.feedback("play_pause", "A", ON)
    traktor.set_value("volume", "A", 0.5, force=True)  # unknown -> direct (64)
    link.sent.clear()
    traktor.set_value("volume", "A", 72 / 127)
    assert [m.value for m in link.sent] == [68, 72]


def test_crossfader_ramps_if_any_deck_plays(traktor: TraktorLive, link: FakeLink) -> None:
    stopped(link)
    link.feedback("play_pause", "C", ON)
    link.feedback("crossfader", None, 64)
    traktor.set_value("crossfader", None, 0.0)
    assert [m.value for m in link.sent][-1] == 0
    assert len(link.sent) == 16
    assert all(m.key == ("cc", 16, 32) for m in link.sent)


def test_crossfader_jumps_when_all_decks_stopped(traktor: TraktorLive,
                                                 link: FakeLink) -> None:
    stopped(link)
    traktor.set_value("crossfader", None, 1.0)
    assert link.sent == [MidiMessage("cc", 16, 32, 127)]


def test_tempo_ramps_while_playing(traktor: TraktorLive, link: FakeLink) -> None:
    """A tempo jump on a playing deck is audible: it moves in small steps."""
    link.feedback("play_pause", "A", ON)
    with pytest.raises(live.StateUnknownError):
        traktor.set_value("tempo", "A", 0.6)  # current tempo unknown
    assert link.sent == []
    link.feedback("tempo", "A", 64)
    traktor.set_value("tempo", "A", 76 / 127)
    # Tempo is -1..1 in Traktor: half the MIDI step keeps each step as small as a 0..1 fader's.
    assert [m.value for m in link.sent] == [66, 68, 70, 72, 74, 76]
    link.sent.clear()
    stopped(link)  # every deck: synced decks follow the tempo master
    traktor.set_value("tempo", "A", 0.0)
    assert [m.value for m in link.sent] == [0]


def test_tempo_ramp_uses_half_the_step_of_a_0_to_1_fader(traktor: TraktorLive,
                                                         link: FakeLink) -> None:
    link.feedback("play_pause", "A", ON)
    for name in ("tempo", "volume"):
        link.feedback(name, "A", 0)
    traktor.set_value("volume", "A", 1.0)
    volume_steps = len(link.sent)
    link.sent.clear()
    traktor.set_value("tempo", "A", 1.0)
    values = [0] + [m.value for m in link.sent]
    assert values[-1] == 127 and max(b - a for a, b in zip(values, values[1:])) <= 2
    assert len(link.sent) >= 2 * volume_steps


def test_tempo_of_a_stopped_deck_ramps_while_another_deck_plays(traktor: TraktorLive,
                                                                 link: FakeLink) -> None:
    """A stopped tempo master still drives the synced decks that play."""
    stopped(link)
    link.feedback("play_pause", "B", ON)
    link.feedback("tempo", "A", 64)
    traktor.set_value("tempo", "A", 1.0)
    values = [m.value for m in link.sent]
    assert len(values) > 1 and values[-1] == 127
    link.sent.clear()
    link.feedback_values.pop(catalog.midi_for("play_pause", "B"))
    with pytest.raises(live.StateUnknownError):
        traktor.set_value("tempo", "D", 0.0)  # tempo of D unknown, deck B may play
    assert link.sent == []


@pytest.mark.parametrize("knob", ["fx_knob_1", "fx_knob_2", "fx_knob_3"])
def test_fx_knobs_ramp_like_dry_wet(traktor: TraktorLive, link: FakeLink, knob: str) -> None:
    link.feedback("play_pause", "A", ON)
    with pytest.raises(live.StateUnknownError):
        traktor.set_value(knob, 1, 1.0)  # current value unknown while music plays
    assert link.sent == []
    link.feedback(knob, 1, 0)
    traktor.set_value(knob, 1, 1.0)
    values = [0] + [m.value for m in link.sent]
    assert values[-1] == 127 and max(b - a for a, b in zip(values, values[1:])) <= 4


def test_seek_position_refused_on_playing_deck(traktor: TraktorLive, link: FakeLink) -> None:
    link.feedback("play_pause", "A", ON)
    with pytest.raises(live.DeckPlayingError):
        traktor.set_value("seek_position", "A", 0.5)
    with pytest.raises(live.StateUnknownError):
        traktor.set_value("seek_position", "B", 0.5)
    assert link.sent == []
    assert len(traktor.set_value("seek_position", "A", 0.5, force=True)) == 1


def test_constructor_validation(link: FakeLink) -> None:
    with pytest.raises(live.InvalidActionError):
        TraktorLive(link, ramp_step=0)
    with pytest.raises(live.InvalidActionError):
        TraktorLive(link, press_seconds=-1)


# --------------------------------------------------------------------------
# Loading safety
# --------------------------------------------------------------------------


def test_load_selected_when_stopped(traktor: TraktorLive, link: FakeLink) -> None:
    stopped(link, "B")
    traktor.load_selected("B")
    assert link.sent == press("cc", 15, 17)


def test_load_selected_refused_while_playing(traktor: TraktorLive, link: FakeLink) -> None:
    link.feedback("play_pause", "A", ON)
    with pytest.raises(live.DeckPlayingError):
        traktor.load_selected("A")
    with pytest.raises(live.DeckPlayingError):
        traktor.press("load_selected", "A")
    with pytest.raises(live.DeckPlayingError):
        traktor.press("load_next", "A")
    with pytest.raises(live.DeckPlayingError):
        traktor.unload("A")
    with pytest.raises(live.DeckPlayingError):
        traktor.press("cue", "A")
    assert link.sent == []
    traktor.load_selected("A", force=True)
    assert link.sent == press("cc", 15, 16)


def test_load_selected_refused_when_state_unknown(traktor: TraktorLive,
                                                  link: FakeLink) -> None:
    with pytest.raises(live.StateUnknownError, match="unknown"):
        traktor.load_selected("A")
    assert link.sent == []


def test_load_selected_lenient_mode(link: FakeLink) -> None:
    traktor = TraktorLive(link, strict_state=False, sleep=lambda _s: None)
    traktor.load_selected("A")
    assert link.sent == press("cc", 15, 16)


def test_errors_are_unsafe_action_errors() -> None:
    assert issubclass(live.DeckPlayingError, live.UnsafeActionError)
    assert issubclass(live.StateUnknownError, live.UnsafeActionError)
    assert issubclass(live.InvalidActionError, ValueError)


# --------------------------------------------------------------------------
# Hotcues, loops, beatjump, grid, browser
# --------------------------------------------------------------------------


def test_hotcue_actions(traktor: TraktorLive, link: FakeLink) -> None:
    stopped(link)
    traktor.hotcue("A", 1, "jump")
    traktor.hotcue("B", 3, "set")
    traktor.hotcue("B", 3, "delete")
    assert link.sent == press("note", 16, 24) + press("note", 16, 33) + press("note", 16, 65)


def test_hotcue_set_overwrite_deletes_first(traktor: TraktorLive, link: FakeLink) -> None:
    traktor.hotcue("B", 3, "set", overwrite=True)
    assert link.sent == press("note", 16, 65) + press("note", 16, 33)


@pytest.mark.parametrize("n", [0, 9, "1", 1.0, True])
def test_hotcue_bad_number(traktor: TraktorLive, n: Any) -> None:
    with pytest.raises(live.InvalidActionError):
        traktor.hotcue("A", n, "jump")


def test_hotcue_bad_action(traktor: TraktorLive) -> None:
    with pytest.raises(live.InvalidActionError):
        traktor.hotcue("A", 1, "store")


def test_hotcue_jump_cannot_know_if_the_hotcue_exists(traktor: TraktorLive, link: FakeLink) -> None:
    # The default catalog has no hotcue feedback: a jump on a stopped deck is sent
    # as the Select/Set+Store press, which stores a hotcue if it is empty (documented).
    assert not catalog.get("hotcue_1").out
    assert traktor.state("A")["hotcues"] is None
    stopped(link, "A")
    assert traktor.hotcue("A", 1, "jump") == press("note", 16, 24)
    assert "stores" in (TraktorLive.hotcue.__doc__ or "")


def test_loop_set_sizes(traktor: TraktorLive, link: FakeLink) -> None:
    assert traktor.loop_sizes() == [1, 2, 4, 8, 16, 32]
    stopped(link)
    traktor.loop("A", "set", 4)
    traktor.loop("A", "set", "8")
    traktor.loop("B", "set_backward", 4.0)
    assert link.sent == (press("note", 15, 4) + press(*catalog.midi_for("loop_8", "A"))
                         + press(*catalog.midi_for("backward_loop_4", "B")))


@pytest.mark.parametrize("size", [3, 0.5, 64, None, "x"])
def test_loop_bad_size(traktor: TraktorLive, size: Any) -> None:
    with pytest.raises(live.InvalidActionError):
        traktor.loop("A", "set", size)


def test_loop_simple_actions(traktor: TraktorLive, link: FakeLink) -> None:
    stopped(link)
    expected: list[MidiMessage] = []
    for action, name in [("in", "loop_in"), ("out", "loop_out"), ("toggle", "loop_active"),
                         ("double", "loop_size_up"), ("halve", "loop_size_down"),
                         ("set_selected", "loop_set")]:
        traktor.loop("C", action)
        expected += press(*catalog.midi_for(name, "C"))
    assert link.sent == expected
    with pytest.raises(live.InvalidActionError):
        traktor.loop("C", "in", 4)
    with pytest.raises(live.InvalidActionError):
        traktor.loop("C", "roll")


def test_loop_off_only_toggles_an_active_loop(traktor: TraktorLive, link: FakeLink) -> None:
    stopped(link, "A")
    with pytest.raises(live.StateUnknownError):
        traktor.loop("A", "off")
    link.feedback("loop_active", "A", OFF)
    assert traktor.loop("A", "off") == []
    link.feedback("loop_active", "A", ON)
    assert traktor.loop("A", "off") == press("note", 16, 108)
    assert traktor.loop("A", "on") == []


def test_beatjump(traktor: TraktorLive, link: FakeLink) -> None:
    stopped(link)
    traktor.beatjump("A", 4)
    traktor.beatjump("A", -8)
    assert link.sent == press("note", 15, 60) + press("note", 15, 72)


def test_beatjump_is_composed(traktor: TraktorLive, link: FakeLink) -> None:
    stopped(link)
    traktor.beatjump("A", 12)
    assert link.sent == press("note", 15, 68) + press("note", 15, 60)
    link.sent.clear()
    traktor.beatjump("B", -64)
    back_32 = press(*catalog.midi_for("beatjump_back_32", "B"))
    assert link.sent == back_32 + back_32


@pytest.mark.parametrize("beats", [0, 0.5, 1000, True])
def test_beatjump_bad_amount(traktor: TraktorLive, beats: Any) -> None:
    with pytest.raises(live.InvalidActionError):
        traktor.beatjump("A", beats)


def test_grid_actions(traktor: TraktorLive, link: FakeLink) -> None:
    stopped(link)
    traktor.grid("A", "set_marker")
    traktor.grid("A", "move_left", steps=3)
    assert link.sent == (press("note", 15, 92)
                         + press(*catalog.midi_for("move_grid_marker_left", "A")) * 3)
    with pytest.raises(live.InvalidActionError):
        traktor.grid("A", "set_marker", steps=2)
    with pytest.raises(live.InvalidActionError):
        traktor.grid("A", "warp")


def test_grid_lock_and_locked_grid(traktor: TraktorLive, link: FakeLink) -> None:
    link.feedback("bpm_lock", "A", ON)
    assert traktor.grid("A", "lock") == []
    with pytest.raises(live.InvalidActionError, match="locked"):
        traktor.grid("A", "bpm_x2")
    with pytest.raises(live.InvalidActionError, match="locked"):
        traktor.grid("A", "tap")  # tapping sets the tempo: an edit too
    assert traktor.grid("A", "unlock")[-1:] == press("note", 15, 124)[-1:]


def test_browser(traktor: TraktorLive, link: FakeLink) -> None:
    traktor.browser("down", steps=3)
    assert link.sent == press("cc", 15, 43) * 3
    link.sent.clear()
    traktor.browser("expand")
    assert link.sent == press(*catalog.midi_for("browser_tree_expand"))
    with pytest.raises(live.InvalidActionError):
        traktor.browser("search", steps=2)
    with pytest.raises(live.InvalidActionError):
        traktor.browser("down", steps=0)
    with pytest.raises(live.InvalidActionError):
        traktor.browser("left")


def test_switch_requires_toggle(traktor: TraktorLive, link: FakeLink) -> None:
    with pytest.raises(live.InvalidActionError):
        traktor.switch("load_selected", "A", True)
    link.feedback("sync_on", "A", OFF)
    assert traktor.switch("sync_on", "A", True) == press(*catalog.midi_for("sync_on", "A"))
    assert traktor.switch("snap", None, True, force=True) == press(
        *catalog.midi_for("snap"))


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------


def test_state_unknown(traktor: TraktorLive) -> None:
    state = traktor.state("a")
    assert state["deck"] == "A"
    assert state["playing"] is None and state["volume"] is None
    assert state["hotcues"] is None
    assert state["known"] == 0 and state["age_s"] is None


def test_state_from_feedback(traktor: TraktorLive, link: FakeLink) -> None:
    link.feedback("play_pause", "B", ON)
    link.feedback("loop_active", "B", OFF)
    link.feedback("volume", "B", 127)
    link.feedback("tempo", "B", 64)
    link.feedback("play_pause", "A", OFF)  # other deck: ignored
    state = traktor.state("B")
    assert state["playing"] is True and state["play_pause"] is True
    assert state["loop_active"] is False
    assert state["volume"] == 1.0 and state["tempo"] == round(64 / 127, 4)
    assert state["sync_on"] is None
    assert state["known"] == 4 and state["age_s"] is not None
    assert traktor.is_playing("B") is True and traktor.is_playing("A") is False


def test_global_state(traktor: TraktorLive, link: FakeLink) -> None:
    link.feedback("quant", None, ON)
    link.feedback("crossfader", None, 0)
    link.feedback("fx_unit_on", 2, ON)
    state = traktor.global_state()
    assert state["quant"] is True and state["snap"] is None
    assert state["crossfader"] == 0.0
    assert state["fx_units"]["2"]["fx_unit_on"] is True
    assert state["fx_units"]["1"]["fx_unit_on"] is None


# --------------------------------------------------------------------------
# Cross-check with the generated mapping file (real copy)
# --------------------------------------------------------------------------

REAL_DIR_ENV = "TRAKTOR_MCP_REAL_DIR"
MAPPING_NAME = "Claude Control.tsi"


@pytest.fixture(scope="module")
def mapping_rows() -> list[dict[str, Any]]:
    real_dir = os.environ.get(REAL_DIR_ENV)
    if not real_dir:
        pytest.skip(f"{REAL_DIR_ENV} is not set")
    path = Path(real_dir) / MAPPING_NAME
    if not path.is_file():
        pytest.skip(f"{MAPPING_NAME} not found in {REAL_DIR_ENV}")
    return tsi.assignments(tsi.parse(tsi.read_controller_blob(path)))


def _binding(rows: list[dict[str, Any]], message: MidiMessage, mapping_type: int
             ) -> list[dict[str, Any]]:
    note = catalog.midi_message_name(message.type, message.channel, message.number)
    return [r for r in rows if r["midi_note"] == note and r["mapping_type"] == mapping_type]


def test_real_mapping_matches_sent_messages(mapping_rows: list[dict[str, Any]]) -> None:
    link = FakeLink()
    stopped(link)
    traktor = TraktorLive(link, catalog, sleep=lambda _s: None)
    deck_index = {deck: i for i, deck in enumerate(live.DECKS)}
    actions = [
        ("play_pause", "B", lambda: traktor.press("play_pause", "B")),
        ("load_selected", "C", lambda: traktor.load_selected("C")),
        ("hotcue_2", "D", lambda: traktor.hotcue("D", 2, "jump")),
        ("delete_hotcue_8", "A", lambda: traktor.hotcue("A", 8, "delete")),
        ("loop_16", "B", lambda: traktor.loop("B", "set", 16)),
        ("beatjump_back_1", "A", lambda: traktor.beatjump("A", -1)),
        ("set_grid_marker", "D", lambda: traktor.grid("D", "set_marker")),
        ("browser_list_up", None, lambda: traktor.browser("up")),
        ("save_collection", None, traktor.save_collection),
        ("volume", "C", lambda: traktor.set_value("volume", "C", 0.3)),
        ("crossfader", None, lambda: traktor.set_value("crossfader", None, 0.5)),
    ]
    for name, deck, action in actions:
        command = catalog.get(name)
        for message in action():
            rows = _binding(mapping_rows, message, 0)
            assert len(rows) == 1, name
            assert rows[0]["command_id"] == command.tsi_id, name
            expected_target = deck_index[deck] if deck else 0
            assert rows[0]["target"] == expected_target, name
            assert rows[0]["interaction_mode"] == catalog.INTERACTION_MODES[
                command.interaction], name


def test_real_mapping_has_feedback_for_state(mapping_rows: list[dict[str, Any]]) -> None:
    for name in ("play_pause", "loop_active", "volume", "bpm_lock"):
        for deck in live.DECKS:
            msg_type, channel, number = catalog.midi_for(name, deck)
            rows = _binding(mapping_rows, MidiMessage(msg_type, channel, number, 0), 1)
            assert len(rows) == 1 and rows[0]["command_id"] == catalog.get(name).tsi_id


# --------------------------------------------------------------------------
# Review regressions
# --------------------------------------------------------------------------


def test_action_tables_match_catalog() -> None:
    """Every name used by the high-level helpers exists with the right kind."""
    for name in live.GUARDED_COMMANDS:
        assert catalog.get(name).kind == "button" and catalog.get(name).assignment == "deck"
    for name in live.RAMPED_COMMANDS:
        assert catalog.get(name).kind == "value" and catalog.get(name).out, name
    for name in set(live.GRID_ACTIONS.values()) | set(live.BROWSER_ACTIONS.values()):
        assert catalog.get(name).kind == "button", name
    for name in ("play_pause", "loop_active", "bpm_lock"):
        command = catalog.get(name)
        assert command.out and command.interaction == "toggle", name


def test_release_is_sent_even_if_the_hold_is_interrupted(link: FakeLink) -> None:
    """A press must never stay held (a held Cue keeps previewing)."""

    def interrupted(_seconds: float) -> None:
        raise KeyboardInterrupt

    traktor = TraktorLive(link, catalog, sleep=interrupted)
    stopped(link, "A")
    with pytest.raises(KeyboardInterrupt):
        traktor.press("cue", "A", hold=1.0)
    assert link.sent == press("note", 16, 4)


@pytest.mark.parametrize("hold", [3600.0, float("inf"), float("nan"), -0.1])
def test_press_rejects_unreasonable_hold(traktor: TraktorLive, link: FakeLink,
                                         hold: float) -> None:
    with pytest.raises(live.InvalidActionError):
        traktor.press("play_pause", "A", hold=hold)
    assert link.sent == []


def test_cup_is_refused_while_playing(traktor: TraktorLive, link: FakeLink) -> None:
    """CUP on a playing deck jumps the music back to the cue point."""
    link.feedback("play_pause", "A", ON)
    with pytest.raises(live.DeckPlayingError):
        traktor.press("cup", "A")
    assert link.sent == []
    stopped(link, "A")
    assert traktor.press("cup", "A") == press(*catalog.midi_for("cup", "A"))


def test_hotcue_set_unknown_on_playing_deck_is_refused(traktor: TraktorLive,
                                                       link: FakeLink) -> None:
    """'set' on a hotcue that may exist would jump a playing deck to it."""
    link.feedback("play_pause", "A", ON)
    with pytest.raises(live.StateUnknownError, match="overwrite"):
        traktor.hotcue("A", 2, "set")
    with pytest.raises(live.StateUnknownError):
        traktor.hotcue("B", 2, "set")  # play state unknown (strict)
    assert link.sent == []
    # Deleting first is explicit and safe.
    assert traktor.hotcue("A", 2, "set", overwrite=True) == (
        press(*catalog.midi_for("delete_hotcue_2", "A"))
        + press(*catalog.midi_for("hotcue_2", "A")))


@pytest.mark.parametrize("kwargs", [
    {"press_seconds": float("nan")}, {"ramp_interval": float("inf")},
    {"ramp_step": True}, {"ramp_step": 2.5},
])
def test_constructor_rejects_non_finite_and_odd_values(link: FakeLink,
                                                       kwargs: dict[str, Any]) -> None:
    with pytest.raises(live.InvalidActionError):
        TraktorLive(link, **kwargs)


def test_ramp_never_exceeds_step_and_ends_on_target() -> None:
    for step in (1, 3, 4, 7, 127):
        for current in range(0, 128, 3):
            for target in range(0, 128, 5):
                values = [current] + live._ramp(current, target, step)
                assert values[-1] == target
                assert max(abs(b - a) for a, b in zip(values, values[1:])) <= step
                assert all(0 <= v <= 127 for v in values)


# --------------------------------------------------------------------------
# Audible actions on a playing (or unknown) deck need force
# --------------------------------------------------------------------------


AUDIBLE_ACTIONS = [
    ("play_pause", lambda t, **kw: t.press("play_pause", "A", **kw)),
    ("jump_next_cue", lambda t, **kw: t.press("jump_next_cue", "A", **kw)),
    ("jump_prev_cue", lambda t, **kw: t.press("jump_prev_cue", "A", **kw)),
    ("hotcue press", lambda t, **kw: t.press("hotcue_3", "A", **kw)),
    ("hotcue jump", lambda t, **kw: t.hotcue("A", 1, "jump", **kw)),
    ("beatjump", lambda t, **kw: t.beatjump("A", -4, **kw)),
    ("beatjump press", lambda t, **kw: t.press("beatjump_fwd_4", "A", **kw)),
    ("loop set", lambda t, **kw: t.loop("A", "set", 8, **kw)),
    ("loop set_backward", lambda t, **kw: t.loop("A", "set_backward", 4, **kw)),
    ("loop set_selected", lambda t, **kw: t.loop("A", "set_selected", **kw)),
    ("loop in", lambda t, **kw: t.loop("A", "in", **kw)),
    ("loop out", lambda t, **kw: t.loop("A", "out", **kw)),
    ("loop toggle", lambda t, **kw: t.loop("A", "toggle", **kw)),
    ("loop double", lambda t, **kw: t.loop("A", "double", **kw)),
    ("loop halve", lambda t, **kw: t.loop("A", "halve", **kw)),
    ("grid edit", lambda t, **kw: t.grid("A", "move_left", 2, **kw)),
    ("grid press", lambda t, **kw: t.press("bpm_x2", "A", **kw)),
    ("grid tap", lambda t, **kw: t.grid("A", "tap", **kw)),
    ("tap press", lambda t, **kw: t.press("tap", "A", **kw)),
]


def test_taps_are_spaced_by_bpm(traktor: TraktorLive, link: FakeLink,
                                sleeps: list[float]) -> None:
    stopped(link, "A")
    with pytest.raises(live.InvalidActionError, match="bpm"):
        traktor.grid("A", "tap", steps=4)  # back to back they would read as ~2000 BPM
    with pytest.raises(live.InvalidActionError, match="bpm"):
        traktor.grid("A", "tap", steps=4, bpm=1000)
    with pytest.raises(live.InvalidActionError, match="taps"):
        traktor.grid("A", "tap", steps=33, bpm=120)
    with pytest.raises(live.InvalidActionError, match="only"):
        traktor.grid("A", "move_left", bpm=120)
    assert link.sent == []
    traktor.grid("A", "tap", steps=4, bpm=120)
    assert link.sent == press(*catalog.midi_for("tap", "A")) * 4
    # press_seconds 0.02 hold, then the rest of the 0.5 s beat
    assert sleeps == [0.02, pytest.approx(0.48)] * 3 + [0.02]


@pytest.mark.parametrize("label,action", AUDIBLE_ACTIONS, ids=[a[0] for a in AUDIBLE_ACTIONS])
def test_audible_actions_need_force_on_playing_deck(traktor: TraktorLive, link: FakeLink,
                                                    label: str, action: Any) -> None:
    link.feedback("play_pause", "A", ON)
    with pytest.raises(live.DeckPlayingError):
        action(traktor)
    assert link.sent == []
    assert action(traktor, force=True)


@pytest.mark.parametrize("label,action", AUDIBLE_ACTIONS, ids=[a[0] for a in AUDIBLE_ACTIONS])
def test_audible_actions_need_force_when_state_unknown(traktor: TraktorLive, link: FakeLink,
                                                       label: str, action: Any) -> None:
    with pytest.raises(live.StateUnknownError):
        action(traktor)
    assert link.sent == []


@pytest.mark.parametrize("label,action", AUDIBLE_ACTIONS, ids=[a[0] for a in AUDIBLE_ACTIONS])
def test_audible_actions_allowed_on_stopped_deck(traktor: TraktorLive, link: FakeLink,
                                                 label: str, action: Any) -> None:
    stopped(link, "A")
    assert action(traktor)


def test_loop_on_off_on_playing_deck(traktor: TraktorLive, link: FakeLink) -> None:
    link.feedback("play_pause", "A", ON)
    link.feedback("loop_active", "A", ON)
    assert traktor.loop("A", "on") == []  # already so: nothing to do, nothing heard
    with pytest.raises(live.DeckPlayingError):
        traktor.loop("A", "off")
    assert traktor.loop("A", "off", force=True) == press(*catalog.midi_for("loop_active", "A"))


def test_loop_on_with_unknown_loop_state_needs_force(traktor: TraktorLive, link: FakeLink) -> None:
    stopped(link, "A")
    with pytest.raises(live.StateUnknownError, match="force"):
        traktor.loop("A", "on")
    assert traktor.loop("A", "on", force=True) == press(*catalog.midi_for("loop_active", "A"))


def test_grid_lock_with_unknown_state_needs_force(traktor: TraktorLive, link: FakeLink) -> None:
    with pytest.raises(live.StateUnknownError, match="force"):
        traktor.grid("A", "lock")
    assert traktor.grid("A", "lock", force=True) == press(*catalog.midi_for("bpm_lock", "A"))


def test_play_pause_starts_a_stopped_deck_but_does_not_stop_a_playing_one(
        traktor: TraktorLive, link: FakeLink) -> None:
    stopped(link, "A")
    link.feedback("play_pause", "B", ON)
    assert traktor.switch("play_pause", "A", True) == press(*catalog.midi_for("play_pause", "A"))
    with pytest.raises(live.DeckPlayingError):
        traktor.switch("play_pause", "B", False)
    assert traktor.switch("play_pause", "B", True) == []


def test_not_audible_actions_are_not_guarded(traktor: TraktorLive, link: FakeLink) -> None:
    for deck in live.DECKS:
        link.feedback("play_pause", deck, ON)
    link.feedback("sync_on", "A", OFF)
    traktor.hotcue("A", 2, "delete")
    traktor.hotcue("A", 2, "set", overwrite=True)
    traktor.press("tempo_up", "A")
    traktor.press("remix_slot_stop", "A1")
    traktor.switch("sync_on", "A", True)
    traktor.press("keylock", "A")
    traktor.browser("down")
    traktor.save_collection()
    assert link.sent


def test_guarded_tables_match_catalog() -> None:
    for name in live.GUARDED_VALUES:
        command = catalog.get(name)
        assert command.kind == "value" and command.assignment == "deck", name
    names = set(catalog.names())
    jump_like = {n for n in names if n.startswith(("beatjump_", "loop_", "backward_loop_"))
                 or n.startswith("hotcue_") or n in ("jump_next_cue", "jump_prev_cue")}
    assert jump_like <= live.GUARDED_COMMANDS
    assert "tempo" in live.RAMPED_COMMANDS
