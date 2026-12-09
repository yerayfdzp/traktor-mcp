"""Catalog of Traktor Pro commands and generator of a Generic MIDI mapping.

The catalog lists the Traktor commands that an assistant may trigger through
a virtual MIDI port.  Every entry carries the numeric command id stored in
``.tsi`` mapping files.  Ids were taken from two public lists that agree
with each other -- the CMDR editor (``KnownCommands.cs``) and the
TraktorMappingFileFormat wiki -- and, where possible, checked against a real
Generic MIDI mapping saved by Traktor Pro 4.1.1
(:data:`REFERENCE_VERIFIED_IDS`).

MIDI address table (:func:`midi_for`)
-------------------------------------
Addresses are assigned in catalog order, command by command, and for each
command target by target (deck A, B, C, D; FX unit 1-4; remix slot A1..D4).
New commands must be appended at the end of :data:`CATALOG` so existing
addresses never move.

* ``kind == 'button'`` -> Note on channel 16 (notes 0-127), then Note on
  channel 15 (notes 0-127), then Control Change on channel 15 (CC 0-127,
  used as a button: 127 press, 0 release).
* ``kind == 'value'`` -> Control Change on channel 16 (CC 0-127).

Output (feedback) assignments use the same message on the output port.

Delete Hotcue
-------------
Traktor has its own command for it (``Delete Hotcue``, id 2331, value =
hotcue index 0-7), so no modifier is needed; ``Delete Current Hotcue``
(id 2309) deletes the hotcue under the playhead.
"""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass
from typing import Iterable, Iterator, Sequence, Union

from . import tsi

__all__ = [
    "CatalogError",
    "Command",
    "CATALOG",
    "INTERACTION_MODES",
    "ASSIGNMENTS",
    "REFERENCE_VERIFIED_IDS",
    "get",
    "names",
    "targets_for",
    "midi_for",
    "mapping_table",
    "midi_message_name",
    "generic_midi_definitions",
    "build_controller_blob",
    "generate_mapping",
    "iter_assignments",
]

logger = logging.getLogger(__name__)

Number = Union[int, float]
Target = Union[str, int, None]

# --------------------------------------------------------------------------
# Constants of the binary format
# --------------------------------------------------------------------------

#: Interaction mode name -> value stored in ``CMAD.interaction_mode``.
INTERACTION_MODES: dict[str, int] = {
    "trigger": 0,
    "toggle": 1,
    "hold": 2,
    "direct": 3,
    "relative": 4,
    "inc": 5,
    "dec": 6,
    "reset": 7,
    "output": 8,
}

#: Assignment kind -> labels of its targets, in ``CMAD.target`` order.
ASSIGNMENTS: dict[str, tuple[str, ...]] = {
    "deck": ("A", "B", "C", "D"),
    "global": ("global",),
    "fx_unit": ("1", "2", "3", "4"),
    "remix_slot": tuple(f"{deck}{slot}" for deck in "ABCD" for slot in "1234"),
}

#: Command ids found in a real Generic MIDI mapping saved by Traktor 4.1.1.
REFERENCE_VERIFIED_IDS: frozenset[int] = frozenset(
    {100, 102, 123, 125, 202, 238, 301, 302, 303, 320, 321, 322, 338, 339,
     365, 366, 368, 369, 403, 733, 874, 2004, 2192, 2196, 2293, 2328, 2350,
     2380, 2548, 2549, 2550, 2551, 2552, 2553, 2554, 2555, 3076, 3200, 3328,
     3329, 4209}
    | set(range(601, 609)) | set(range(617, 625))
    | set(range(633, 641)) | set(range(649, 657))
)

_CONTROL_BUTTON = 0
_CONTROL_FADER = 1
_CONTROL_LED = 65535
_UI_ENUM = 1
_UI_FLOAT = 2
_RESOLUTION_DEFAULT = 0x3D800000  # 0.0625 as float bits
_RESOLUTION_FINE = 0x3C800000  # 0.015625 as float bits
_DEVICE_TYPE_GENERIC_MIDI = 4
_DEFAULT_TRAKTOR_VERSION = "4.1.1 23"
_GENERIC_MIDI = "Generic MIDI"
_NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")


class CatalogError(Exception):
    """Unknown command, bad target or inconsistent catalog."""


# --------------------------------------------------------------------------
# Catalog entries
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Command:
    """One controllable Traktor function.

    Attributes:
        name: unique snake_case identifier.
        tsi_id: Traktor command id stored in ``CMAI.command_id``.
        kind: ``'button'`` (Note / CC press) or ``'value'`` (CC 0-127).
        interaction: default interaction mode (key of
            :data:`INTERACTION_MODES`).
        assignment: key of :data:`ASSIGNMENTS`.
        out: Traktor sends the state back (LED / value feedback).
        description: what the command does.
        traktor_name: name shown in Traktor's Controller Manager.
        value: "Set to value" for enum commands (hotcue index, beatjump
            size...) or the reset value of a fader; ``None`` if unused.
        value_range: controller range (min, max) written to the mapping.
        enum: ``True`` if the command takes integer (enum) values.
        fine: use the fine resolution (Inc/Dec of floats).
    """

    name: str
    tsi_id: int
    kind: str
    interaction: str
    assignment: str
    out: bool
    description: str
    traktor_name: str
    value: Number | None = None
    value_range: tuple[Number, Number] = (0, 1)
    enum: bool = True
    fine: bool = False

    @property
    def reference_verified(self) -> bool:
        """The id appears in a real Traktor 4.1.1 mapping."""
        return self.tsi_id in REFERENCE_VERIFIED_IDS

    @property
    def targets(self) -> tuple[str, ...]:
        """Labels of the targets this command is mapped for."""
        return ASSIGNMENTS[self.assignment]


def _button(name: str, tsi_id: int, interaction: str, assignment: str, traktor_name: str,
            description: str, *, out: bool = False, value: int | None = None,
            value_range: tuple[int, int] = (0, 1)) -> Command:
    return Command(name, tsi_id, "button", interaction, assignment, out, description,
                   traktor_name, value, value_range, True)


def _step(name: str, tsi_id: int, interaction: str, assignment: str, traktor_name: str,
          description: str) -> Command:
    """Inc/Dec button on a float command (fine resolution)."""
    return Command(name, tsi_id, "button", interaction, assignment, False, description,
                   traktor_name, None, (-1.0, 1.0), False, True)


def _value(name: str, tsi_id: int, assignment: str, traktor_name: str, description: str,
           *, reset: float, out: bool = True,
           value_range: tuple[float, float] = (0.0, 1.0)) -> Command:
    """Fader / knob (CC 0-127 spread over ``value_range``, Traktor's own range).

    ``reset`` is in Traktor's range too.  The live layer always works with a
    0-1 fraction of the MIDI range, so ``0.5`` is the centre of either range.
    """
    return Command(name, tsi_id, "value", "direct", assignment, out, description,
                   traktor_name, reset, value_range, False)


def _deck_transport() -> list[Command]:
    return [
        _button("play_pause", 100, "toggle", "deck", "Play/Pause",
                "Start or pause playback.", out=True),
        _button("cue", 206, "hold", "deck", "Cue",
                "Cue button: hold to preview from the cue point.", out=True),
        _button("cup", 204, "hold", "deck", "CUP (Cue Play)",
                "Jump to the cue point and play on release.", out=True),
        _button("sync_on", 125, "toggle", "deck", "Sync On",
                "Toggle tempo sync to the tempo master.", out=True),
        _button("tempo_master", 2293, "trigger", "deck", "Set As Tempo Master",
                "Make this deck the tempo master."),
        _button("keylock", 400, "toggle", "deck", "Keylock On",
                "Toggle key lock.", out=True),
    ]


def _deck_cues() -> list[Command]:
    commands = [
        _button(f"hotcue_{n}", 2328, "hold", "deck", "Select/Set+Store Hotcue",
                f"Jump to hotcue {n}, or store it if empty.", value=n - 1,
                value_range=(-1, 7))
        for n in range(1, 9)
    ]
    commands += [
        _button(f"delete_hotcue_{n}", 2331, "direct", "deck", "Delete Hotcue",
                f"Delete hotcue {n}.", value=n - 1, value_range=(-1, 7))
        for n in range(1, 9)
    ]
    commands += [
        _button("delete_current_hotcue", 2309, "trigger", "deck", "Delete Current Hotcue",
                "Delete the hotcue at the current position."),
        _button("jump_next_cue", 2306, "direct", "deck", "Jump To Next/Prev Cue/Loop",
                "Jump to the next cue point or loop.", value=1, value_range=(-1, 1)),
        _button("jump_prev_cue", 2306, "direct", "deck", "Jump To Next/Prev Cue/Loop",
                "Jump to the previous cue point or loop.", value=-1, value_range=(-1, 1)),
    ]
    return commands


# Loop sizes: enum index of Traktor's loop size list (1/32 ... 32 beats).
_LOOP_SIZES: tuple[tuple[str, int], ...] = (
    ("1", 5), ("2", 6), ("4", 7), ("8", 8), ("16", 9), ("32", 10),
)
# Beatjump sizes: enum value of Traktor's move size list (+1 beat = 7).
_JUMP_SIZES: tuple[tuple[str, int], ...] = (
    ("1", 7), ("2", 8), ("4", 9), ("8", 10), ("16", 11), ("32", 12),
)


def _deck_loops() -> list[Command]:
    commands = [
        _button("loop_in", 2392, "trigger", "deck", "Loop In/Set Cue",
                "Set the loop in point."),
        _button("loop_out", 2393, "trigger", "deck", "Loop Out",
                "Set the loop out point and start the loop."),
        _button("loop_active", 202, "toggle", "deck", "Loop Active On",
                "Toggle the current loop.", out=True),
        _button("loop_set", 2192, "hold", "deck", "Loop Set",
                "Set a loop of the selected size at the playhead."),
        _button("loop_size_up", 2196, "inc", "deck", "Loop Size Selector",
                "Double the selected loop size.", value_range=(0, 10)),
        _button("loop_size_down", 2196, "dec", "deck", "Loop Size Selector",
                "Halve the selected loop size.", value_range=(0, 10)),
    ]
    commands += [
        _button(f"loop_{label}", 2317, "direct", "deck", "Loop Size Select + Set",
                f"Set and start a {label}-beat loop.", value=index, value_range=(0, 10))
        for label, index in _LOOP_SIZES
    ]
    commands += [
        _button(f"backward_loop_{label}", 2318, "direct", "deck",
                "Backward Loop Size Select + Set",
                f"Set and start a {label}-beat loop ending at the playhead.",
                value=index, value_range=(0, 10))
        for label, index in _LOOP_SIZES
    ]
    return commands


def _deck_beatjumps() -> list[Command]:
    commands: list[Command] = []
    for label, size in _JUMP_SIZES:
        commands.append(_button(f"beatjump_fwd_{label}", 2380, "hold", "deck", "Beatjump",
                                f"Jump {label} beat(s) forward.", value=size,
                                value_range=(-13, 13)))
        commands.append(_button(f"beatjump_back_{label}", 2380, "hold", "deck", "Beatjump",
                                f"Jump {label} beat(s) backward.", value=-size,
                                value_range=(-13, 13)))
    return commands


def _deck_grid() -> list[Command]:
    return [
        _button("set_grid_marker", 2248, "trigger", "deck", "Set Grid Marker",
                "Place a grid marker at the playhead."),
        _button("delete_grid_marker", 2249, "trigger", "deck", "Delete Grid Marker",
                "Delete the grid marker at the playhead."),
        _step("move_grid_marker_right", 2253, "inc", "deck", "Move Grid Marker",
              "Move the grid marker later (fine step)."),
        _step("move_grid_marker_left", 2253, "dec", "deck", "Move Grid Marker",
              "Move the grid marker earlier (fine step)."),
        _step("bpm_up_fine", 2238, "inc", "deck", "BPM Adjust",
              "Raise the track BPM of the grid (fine step)."),
        _step("bpm_down_fine", 2238, "dec", "deck", "BPM Adjust",
              "Lower the track BPM of the grid (fine step)."),
        _button("bpm_x2", 2258, "trigger", "deck", "BPM x2", "Double the grid BPM."),
        _button("bpm_div2", 2259, "trigger", "deck", "BPM /2", "Halve the grid BPM."),
        _button("bpm_lock", 2241, "toggle", "deck", "BPM Lock On",
                "Lock or unlock the beatgrid.", out=True),
        _button("autogrid", 2237, "trigger", "deck", "Autogrid",
                "Detect the beatgrid automatically."),
        _button("tap", 2240, "trigger", "deck", "Beat Tap",
                "Tap the tempo of the track."),
        _step("tempo_up", 123, "inc", "deck", "Tempo Adjust",
              "Raise the playback tempo (fine step)."),
        _step("tempo_down", 123, "dec", "deck", "Tempo Adjust",
              "Lower the playback tempo (fine step)."),
    ]


def _deck_loading() -> list[Command]:
    return [
        _button("load_selected", 3076, "trigger", "deck", "Load Selected",
                "Load the track selected in the browser."),
        _button("load_next", 2176, "trigger", "deck", "Load Next",
                "Load the next track of the list."),
        _button("load_previous", 2177, "trigger", "deck", "Load Previous",
                "Load the previous track of the list."),
        _button("unload", 2178, "trigger", "deck", "Unload", "Unload the deck."),
    ]


def _deck_mixer_buttons() -> list[Command]:
    return [
        _button("monitor_cue", 119, "toggle", "deck", "Monitor Cue On",
                "Toggle headphone cue for the channel.", out=True),
        _button("filter_on", 319, "toggle", "deck", "Mixer FX On",
                "Toggle the channel filter (mixer FX).", out=True),
    ]


def _global_buttons() -> list[Command]:
    return [
        _button("snap", 2311, "toggle", "global", "Snap On", "Toggle snap mode.", out=True),
        _button("quant", 2313, "toggle", "global", "Quant On",
                "Toggle quantize mode.", out=True),
        _button("browser_list_up", 3200, "direct", "global", "Select Up/Down (List)",
                "Move the browser list selection up one row.", value=-1,
                value_range=(-128, 128)),
        _button("browser_list_down", 3200, "direct", "global", "Select Up/Down (List)",
                "Move the browser list selection down one row.", value=1,
                value_range=(-128, 128)),
        _button("browser_tree_up", 3328, "direct", "global", "Select Up/Down (Tree)",
                "Move the browser tree selection up.", value=-1, value_range=(-64, 64)),
        _button("browser_tree_down", 3328, "direct", "global", "Select Up/Down (Tree)",
                "Move the browser tree selection down.", value=1, value_range=(-64, 64)),
        _button("browser_tree_expand", 3329, "direct", "global",
                "Select Expand/Collapse (Tree)", "Expand the selected tree node.",
                value=1, value_range=(-1, 2)),
        _button("browser_tree_collapse", 3329, "direct", "global",
                "Select Expand/Collapse (Tree)", "Collapse the selected tree node.",
                value=-1, value_range=(-1, 2)),
        _button("browser_search", 3221, "trigger", "global", "Search",
                "Focus the browser search field."),
        _button("browser_search_clear", 3222, "trigger", "global", "Search Clear",
                "Clear the browser search."),
        _button("save_collection", 3214, "trigger", "global", "Save Collection",
                "Save the collection (Browser Tree > Save Collection)."),
    ]


def _fx_buttons() -> list[Command]:
    commands = [
        _button("fx_unit_on", 369, "toggle", "fx_unit", "Unit On",
                "Toggle the FX unit.", out=True),
    ]
    commands += [
        _button(f"fx_button_{n}", 369 + n, "toggle", "fx_unit", f"Button {n}",
                f"Toggle FX unit button {n}.", out=True)
        for n in range(1, 4)
    ]
    return commands


def _remix_buttons() -> list[Command]:
    return [
        _button("remix_slot_trigger", 2004, "hold", "remix_slot",
                "Slot Capture/Trigger/Mute", "Trigger (or capture/mute) the remix slot."),
        _button("remix_slot_stop", 236, "trigger", "remix_slot",
                "Slot Stop/Delete/Load From List", "Stop the remix slot."),
    ]


def _values() -> list[Command]:
    commands = [
        _value("volume", 102, "deck", "Volume Adjust", "Channel fader.", reset=1.0),
        _value("gain", 117, "deck", "Gain Adjust", "Channel gain (0.5 = 0 dB).", reset=0.5),
        _value("eq_high", 303, "deck", "High Adjust", "EQ high (0.5 = flat).", reset=0.5),
        _value("eq_mid", 302, "deck", "Mid Adjust", "EQ mid (0.5 = flat).", reset=0.5),
        _value("eq_low", 301, "deck", "Low Adjust", "EQ low (0.5 = flat).", reset=0.5),
        _value("filter", 320, "deck", "Mixer FX Adjust",
               "Channel filter (0.5 = off).", reset=0.5),
        # Tempo Adjust is bipolar in Traktor (-1..1, 0 = original tempo): every
        # tempo fader in the Traktor 4.1 factory mappings (CDJ-2000NXS2, S2
        # user mapping) and the DDJ-ERGO tempo output use -1..1.  EQ, gain,
        # filter and the other faders use 0..1 there.
        _value("tempo", 123, "deck", "Tempo Adjust",
               "Tempo fader (0.5 = about the original tempo: 0-127 has no exact centre, "
               "so MIDI 64 is +1/127 of the pitch range, e.g. +0.06% at +/-8%).",
               reset=0.0, value_range=(-1.0, 1.0)),
        _value("seek_position", 103, "deck", "Seek Position",
               "Track position (0 = start, 1 = end).", reset=0.0),
        _value("crossfader", 5, "global", "Position (X-Fader)",
               "Crossfader (0 = left, 1 = right).", reset=0.5),
        _value("master_volume", 6, "global", "Master Volume Adjust",
               "Master output level.", reset=0.5),
        _value("fx_dry_wet", 365, "fx_unit", "Dry/Wet Adjust", "FX unit dry/wet.",
               reset=0.0, out=True),
    ]
    commands += [
        _value(f"fx_knob_{n}", 365 + n, "fx_unit", f"Knob {n}", f"FX unit knob {n}.",
               reset=0.0)
        for n in range(1, 4)
    ]
    return commands


def _build_catalog() -> tuple[Command, ...]:
    # Order matters: it fixes the MIDI addresses (append new commands only).
    return tuple(
        _deck_transport() + _deck_cues() + _deck_loops() + _deck_beatjumps()
        + _deck_grid() + _deck_loading() + _deck_mixer_buttons() + _global_buttons()
        + _fx_buttons() + _remix_buttons() + _values()
    )


#: Every command, in address-allocation order.
CATALOG: tuple[Command, ...] = _build_catalog()
_BY_NAME: dict[str, Command] = {command.name: command for command in CATALOG}


def get(name: str) -> Command:
    """Return the command called ``name``."""
    try:
        return _BY_NAME[name]
    except KeyError:
        raise CatalogError(f"unknown command: {name!r}") from None


def names() -> list[str]:
    """Return every command name in catalog order."""
    return [command.name for command in CATALOG]


def targets_for(name: str) -> tuple[str, ...]:
    """Return the target labels of a command (``('A','B','C','D')``...)."""
    return get(name).targets


# --------------------------------------------------------------------------
# MIDI addresses
# --------------------------------------------------------------------------

MidiAddress = tuple[str, int, int]

_BUTTON_ADDRESSES: tuple[MidiAddress, ...] = tuple(
    [("note", 16, n) for n in range(128)]
    + [("note", 15, n) for n in range(128)]
    + [("cc", 15, n) for n in range(128)]
)
_VALUE_ADDRESSES: tuple[MidiAddress, ...] = tuple(("cc", 16, n) for n in range(128))


def _allocate() -> dict[tuple[str, str], MidiAddress]:
    table: dict[tuple[str, str], MidiAddress] = {}
    pools = {"button": iter(_BUTTON_ADDRESSES), "value": iter(_VALUE_ADDRESSES)}
    for command in CATALOG:
        for target in command.targets:
            try:
                table[(command.name, target)] = next(pools[command.kind])
            except StopIteration:
                raise CatalogError(f"no MIDI address left for {command.kind}s") from None
    return table


_ADDRESSES: dict[tuple[str, str], MidiAddress] = _allocate()


def _normalize_target(command: Command, target: Target) -> str:
    if target is None:
        if command.assignment == "global":
            return "global"
        raise CatalogError(f"{command.name!r} needs a target: {command.targets}")
    raw = str(target).strip()
    label = raw.upper()
    if label not in command.targets and raw in command.targets:
        label = raw
    if label not in command.targets:
        raise CatalogError(
            f"{target!r} is not a target of {command.name!r}: {command.targets}"
        )
    return label


def midi_for(name: str, assignment: Target = None) -> MidiAddress:
    """Return the MIDI message that triggers ``name`` on ``assignment``.

    Args:
        name: catalog command name.
        assignment: target instance: deck ``'A'``-``'D'``, FX unit
            ``1``-``4``, remix slot ``'A1'``-``'D4'``; ``None`` for global
            commands.

    Returns:
        ``(msg_type, channel, number)`` with ``msg_type`` ``'note'`` or
        ``'cc'`` and ``channel`` 1-16.  The same command and target always
        give the same address and no two pairs share one.
    """
    command = get(name)
    return _ADDRESSES[(command.name, _normalize_target(command, assignment))]


def midi_message_name(msg_type: str, channel: int, number: int) -> str:
    """Return Traktor's name of a Generic MIDI message (``Ch16.Note.C-1``)."""
    if not 1 <= channel <= 16 or not 0 <= number <= 127:
        raise CatalogError(f"MIDI channel/number out of range: {channel}/{number}")
    if msg_type == "cc":
        return f"Ch{channel:02d}.CC.{number:03d}"
    if msg_type == "note":
        return f"Ch{channel:02d}.Note.{_NOTE_NAMES[number % 12]}{number // 12 - 1}"
    raise CatalogError(f"unknown MIDI message type: {msg_type!r}")


def mapping_table(commands: Iterable[str | Command] | None = None) -> list[dict[str, object]]:
    """Return the address table as rows (command, target, message...)."""
    rows: list[dict[str, object]] = []
    for command in _select(commands):
        for target in command.targets:
            msg_type, channel, number = _ADDRESSES[(command.name, target)]
            rows.append({
                "command": command.name,
                "target": None if target == "global" else target,
                "msg_type": msg_type,
                "channel": channel,
                "number": number,
                "midi_name": midi_message_name(msg_type, channel, number),
                "out": command.out,
            })
    return rows


def _select(commands: Iterable[str | Command] | None) -> list[Command]:
    if commands is None:
        return list(CATALOG)
    selected: list[Command] = []
    for item in commands:
        command = get(item) if isinstance(item, str) else get(item.name)
        if command not in selected:
            selected.append(command)
    return selected


# --------------------------------------------------------------------------
# Mapping generation
# --------------------------------------------------------------------------


def generic_midi_definitions(direction: str) -> list[tsi.Frame]:
    """Return the 4112 ``DCDT`` frames Traktor stores for a Generic MIDI device.

    Per channel 1-16: CC 000-127, Note C-1..G9, PitchBend.  ``direction``
    is ``'in'`` or ``'out'``.
    """
    if direction not in ("in", "out"):
        raise CatalogError(f"direction must be 'in' or 'out', not {direction!r}")
    control_type = 7 if direction == "in" else 8
    frames: list[tsi.Frame] = []
    for channel in range(1, 17):
        names_ = [midi_message_name("cc", channel, n) for n in range(128)]
        names_ += [midi_message_name("note", channel, n) for n in range(128)]
        for name in names_:
            frames.append(_definition(name, control_type, 127.0))
        frames.append(_definition(f"Ch{channel:02d}.PitchBend", control_type, 16383.0))
    return frames


def _definition(name: str, control_type: int, maximum: float) -> tsi.Frame:
    return tsi.Frame("DCDT", {
        "midi_note": name,
        "control_type": control_type,
        "min_value": 0.0,
        "max_value": maximum,
        "encoder_mode": 1,
        "control_id": -1,
    })


def _raw(value: Number, as_float: bool) -> int:
    if as_float:
        return tsi.float_to_bits(float(value))
    return int(value) & 0xFFFFFFFF


def _base_settings() -> dict[str, object]:
    """Fields shared by every assignment of the reference mapping."""
    return {
        "device_type": _DEVICE_TYPE_GENERIC_MIDI,
        "control_type": _CONTROL_BUTTON,
        "interaction_mode": 0,
        "target": 0,
        "auto_repeat": 0,
        "invert": 0,
        "soft_takeover": 0,
        "rotary_sensitivity": 5.0,
        "rotary_acceleration": 0.0,
        "has_value_ui": 0,
        "value_ui_type": _UI_ENUM,
        "set_value_to": 0,
        "comment": "",
        "modifier1_id": 0,
        "modifier1_target": 0,
        "modifier1_value": 0,
        "modifier2_id": 0,
        "modifier2_target": 0,
        "modifier2_value": 0,
        "led_min_value_ui_type": _UI_ENUM,
        "led_min_controller_range": 0,
        "led_max_value_ui_type": _UI_ENUM,
        "led_max_controller_range": 1,
        "led_min_midi_range": 0,
        "led_max_midi_range": 127,
        "led_invert": 0,
        "led_blend": 0,
        "resolution_value_ui_type": _UI_ENUM,
        "resolution": 1,
        "use_factory_map": 0,
    }


def _set_ui_type(settings: dict[str, object], ui_type: int) -> None:
    for key in ("value_ui_type", "led_min_value_ui_type", "led_max_value_ui_type",
                "resolution_value_ui_type"):
        settings[key] = ui_type


def _set_range(settings: dict[str, object], command: Command, as_float: bool) -> None:
    low, high = command.value_range
    settings["led_min_controller_range"] = _raw(low, as_float)
    settings["led_max_controller_range"] = _raw(high, as_float)


def _input_settings(command: Command, target_index: int) -> dict[str, object]:
    """CMAD fields of an input assignment, copied from the reference mapping."""
    settings = _base_settings()
    settings["interaction_mode"] = INTERACTION_MODES[command.interaction]
    settings["target"] = target_index
    if command.kind == "value":
        settings["control_type"] = _CONTROL_FADER
        _set_ui_type(settings, _UI_FLOAT)
        settings["set_value_to"] = _raw(command.value or 0.0, True)
        _set_range(settings, command, True)
        settings["led_blend"] = 1
        settings["resolution"] = _RESOLUTION_DEFAULT
    elif not command.enum:
        _set_ui_type(settings, _UI_FLOAT)
        _set_range(settings, command, True)
        settings["led_blend"] = 1
        settings["resolution"] = _RESOLUTION_FINE if command.fine else _RESOLUTION_DEFAULT
    elif command.value_range != (0, 1) or command.value is not None:
        settings["has_value_ui"] = 1 if command.value is not None else 0
        settings["set_value_to"] = _raw(command.value or 0, False)
        _set_range(settings, command, False)
        settings["led_blend"] = 1
    return settings


def _output_settings(command: Command, target_index: int) -> dict[str, object]:
    """CMAD fields of an output (LED / feedback) assignment.

    Value outputs turn *Blend* on: without it Traktor only sends the MIDI
    minimum or maximum (an on/off LED), with it the whole controller range
    is spread over CC 0-127.  The Traktor 4.1 factory mappings do the same
    for continuous feedback (DDJ-ERGO volume/EQ/filter/crossfader/tempo,
    Maschine MK2 FX knobs: Blend on, full range).
    """
    settings = _base_settings()
    settings["control_type"] = _CONTROL_LED
    settings["interaction_mode"] = INTERACTION_MODES["output"]
    settings["target"] = target_index
    if command.kind == "value":
        _set_ui_type(settings, _UI_FLOAT)
        _set_range(settings, command, True)
        settings["led_blend"] = 1
        settings["resolution"] = _RESOLUTION_DEFAULT
    return settings


def _mapping_frame(binding_id: int, mapping_type: int, command: Command,
                   settings: dict[str, object]) -> tsi.Frame:
    cmad = tsi.Frame("CMAD", dict(settings))
    return tsi.Frame("CMAI", {
        "binding_id": binding_id,
        "mapping_type": mapping_type,
        "command_id": command.tsi_id,
    }, [cmad])


def _mappings(commands: Sequence[Command]) -> tuple[list[tsi.Frame], list[tsi.Frame]]:
    mappings: list[tsi.Frame] = []
    bindings: list[tsi.Frame] = []
    for command in commands:
        for index, target in enumerate(command.targets):
            address = _ADDRESSES[(command.name, target)]
            note = midi_message_name(*address)
            directions = [(0, _input_settings(command, index))]
            if command.out:
                directions.append((1, _output_settings(command, index)))
            for mapping_type, settings in directions:
                binding_id = len(bindings) + 1
                mappings.append(_mapping_frame(binding_id, mapping_type, command, settings))
                bindings.append(tsi.Frame("DCBM", {"binding_id": binding_id,
                                                   "midi_note": note}))
    return mappings, bindings


def _device_frame(commands: Sequence[Command], in_port: str, out_port: str,
                  device_name: str, traktor_version: str) -> tsi.Frame:
    mappings, bindings = _mappings(commands)
    data = tsi.Frame("DDAT", children=[
        tsi.Frame("DDIF", {"target": 0}),
        tsi.Frame("DDIV", {"version": traktor_version, "revision": 1}),
        tsi.Frame("DDIC", {"comment": device_name}),
        tsi.Frame("DDPT", {"in_port": in_port, "out_port": out_port}),
        tsi.Frame("DDDC", children=[
            tsi.Frame("DDCI", children=generic_midi_definitions("in")),
            tsi.Frame("DDCO", children=generic_midi_definitions("out")),
        ]),
        tsi.Frame("DDCB", children=[
            tsi.Frame("CMAS", children=mappings),
            tsi.Frame("DCBM", children=bindings),
        ]),
        tsi.Frame("DVST", {"unknown1": 1, "unknown2": 0, "unknown3": 0,
                           "unknown4": 0, "xml": ""}),
    ])
    return tsi.Frame("DEVI", {"device_type": _GENERIC_MIDI}, [data])


def build_controller_blob(
    catalog_subset: Iterable[str | Command] | None,
    in_port: str,
    out_port: str,
    device_name: str = "Claude Control",
    *,
    traktor_version: str = _DEFAULT_TRAKTOR_VERSION,
) -> bytes:
    """Return the binary ``DeviceIO.Config.Controller`` blob of the mapping."""
    commands = _select(catalog_subset)
    if not commands:
        raise CatalogError("the mapping needs at least one command")
    device = _device_frame(commands, in_port, out_port, device_name, traktor_version)
    root = tsi.Frame("DIOM", children=[
        tsi.Frame("DIOI", {"unknown": 1}),
        tsi.Frame("DEVS", children=[device]),
    ])
    blob = tsi.serialize(root)
    logger.info("built mapping with %d commands (%d bytes)", len(commands), len(blob))
    return blob


def generate_mapping(
    catalog_subset: Iterable[str | Command] | None,
    in_port: str,
    out_port: str,
    device_name: str = "Claude Control",
    *,
    traktor_version: str = _DEFAULT_TRAKTOR_VERSION,
) -> bytes:
    """Return a standalone ``.tsi`` file with one Generic MIDI device.

    The file uses the same XML wrapper as a mapping exported from Traktor's
    Controller Manager and holds only the ``DeviceIO.Config.Controller``
    entry.  Import it with *Preferences > Controller Manager > Add... >
    Import from disk...* (Traktor Pro 4; older versions call it *Add... >
    Import TSI > Import Other...*), which adds one new device and keeps the others.
    Never use the big *Import* button at the bottom of Preferences: it
    imports whole settings categories and can replace every controller
    mapping already loaded (for example the mapping of your own DJ controller).  Every import
    adds a device and all stay active, so re-importing first needs the old
    *Claude Control* device selected and deleted (*Edit... > Delete*).

    Args:
        catalog_subset: command names (or :class:`Command` objects) to map;
            ``None`` maps the whole catalog.
        in_port: name of the MIDI input port Traktor listens to.
        out_port: name of the MIDI output port Traktor sends feedback to.
        device_name: name shown in the Controller Manager (device comment).
        traktor_version: version string stored in the device header.
    """
    blob = build_controller_blob(catalog_subset, in_port, out_port, device_name,
                                 traktor_version=traktor_version)
    encoded = base64.b64encode(blob).decode("ascii")
    return tsi.build_tsi_document([(tsi.CONTROLLER_ENTRY, 3, encoded)])


def iter_assignments(
    commands: Iterable[str | Command] | None = None,
) -> Iterator[tuple[Command, str]]:
    """Yield ``(command, target)`` pairs in allocation order."""
    for command in _select(commands):
        for target in command.targets:
            yield command, target
