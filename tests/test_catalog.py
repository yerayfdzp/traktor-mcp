"""Tests for traktor_mcp.catalog (command catalog and mapping generator).

Tests marked ``real`` compare the generated mapping with a real Generic MIDI
mapping saved by Traktor 4.1.1 (copy in ``TRAKTOR_MCP_REAL_DIR``); they are
skipped when the variable is not set and print no data from the file.
"""

from __future__ import annotations

import os
import re
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from lxml import etree

from traktor_mcp import catalog, tsi

REAL_DIR_ENV = "TRAKTOR_MCP_REAL_DIR"
SETTINGS_NAME = "Traktor Settings.tsi"
IN_PORT = "Test In"
OUT_PORT = "Test Out"

# Ids from the CMDR command list and the TraktorMappingFileFormat wiki.
EXPECTED_IDS = {
    "play_pause": 100, "cue": 206, "cup": 204, "sync_on": 125, "tempo_master": 2293,
    "keylock": 400, "seek_position": 103, "beatjump_fwd_4": 2380, "hotcue_1": 2328,
    "delete_hotcue_1": 2331, "delete_current_hotcue": 2309, "jump_next_cue": 2306,
    "loop_in": 2392, "loop_out": 2393, "loop_active": 202, "loop_set": 2192,
    "loop_size_up": 2196, "loop_4": 2317, "backward_loop_4": 2318,
    "set_grid_marker": 2248, "delete_grid_marker": 2249, "move_grid_marker_left": 2253,
    "bpm_up_fine": 2238, "bpm_x2": 2258, "bpm_div2": 2259, "bpm_lock": 2241,
    "autogrid": 2237, "tap": 2240, "load_selected": 3076, "load_next": 2176,
    "load_previous": 2177, "unload": 2178, "volume": 102, "gain": 117, "eq_high": 303,
    "eq_mid": 302, "eq_low": 301, "filter": 320, "filter_on": 319, "monitor_cue": 119,
    "crossfader": 5, "master_volume": 6, "browser_list_up": 3200, "browser_tree_up": 3328,
    "browser_tree_expand": 3329, "browser_search": 3221, "save_collection": 3214,
    "snap": 2311, "quant": 2313, "remix_slot_trigger": 2004, "remix_slot_stop": 236,
    "tempo": 123, "fx_unit_on": 369, "fx_dry_wet": 365,
}

# Fields that legitimately differ between two assignments of the same kind.
PER_ASSIGNMENT_FIELDS = {
    "target", "modifier1_id", "modifier1_target", "modifier1_value", "modifier2_id",
    "modifier2_target", "modifier2_value", "comment", "soft_takeover",
    "rotary_sensitivity", "set_value_to",
}


# --------------------------------------------------------------------------
# Catalog
# --------------------------------------------------------------------------


def test_names_are_unique_snake_case() -> None:
    names = catalog.names()
    assert len(names) == len(set(names))
    assert all(re.fullmatch(r"[a-z][a-z0-9_]*", name) for name in names)


@pytest.mark.parametrize("name, tsi_id", sorted(EXPECTED_IDS.items()))
def test_command_ids(name: str, tsi_id: int) -> None:
    assert catalog.get(name).tsi_id == tsi_id


def test_entries_are_consistent() -> None:
    for command in catalog.CATALOG:
        assert command.kind in ("button", "value"), command.name
        assert command.interaction in catalog.INTERACTION_MODES, command.name
        assert command.assignment in catalog.ASSIGNMENTS, command.name
        assert command.description and command.traktor_name, command.name
        assert command.tsi_id > 0, command.name
        low, high = command.value_range
        assert low < high, command.name
        if command.kind == "value":
            assert command.interaction == "direct", command.name
        if command.value is not None and command.enum:
            assert low <= command.value <= high, command.name


def test_hotcues_and_beatjumps_cover_all_sizes() -> None:
    assert [catalog.get(f"hotcue_{n}").value for n in range(1, 9)] == list(range(8))
    assert [catalog.get(f"delete_hotcue_{n}").value for n in range(1, 9)] == list(range(8))
    assert catalog.get("beatjump_fwd_1").value == 7
    assert catalog.get("beatjump_back_32").value == -12


def test_unknown_command() -> None:
    with pytest.raises(catalog.CatalogError):
        catalog.get("launch_rocket")


# --------------------------------------------------------------------------
# MIDI addresses
# --------------------------------------------------------------------------


def test_midi_addresses_are_unique_and_in_range() -> None:
    rows = catalog.mapping_table()
    addresses = [(r["msg_type"], r["channel"], r["number"]) for r in rows]
    assert len(addresses) == len(set(addresses))
    assert all(channel in (15, 16) for _, channel, _ in addresses)
    assert all(0 <= number <= 127 for _, _, number in addresses)


def test_midi_layout_follows_documented_order() -> None:
    assert catalog.midi_for("play_pause", "A") == ("note", 16, 0)
    assert catalog.midi_for("play_pause", "D") == ("note", 16, 3)
    assert catalog.midi_for("cue", "A") == ("note", 16, 4)
    first_value = next(c for c in catalog.CATALOG if c.kind == "value")
    assert catalog.midi_for(first_value.name, first_value.targets[0]) == ("cc", 16, 0)
    for row in catalog.mapping_table():
        command = catalog.get(str(row["command"]))
        if command.kind == "value":
            assert (row["msg_type"], row["channel"]) == ("cc", 16)
        else:
            assert (row["msg_type"], row["channel"]) != ("cc", 16)


def test_midi_for_is_deterministic_and_normalizes_targets() -> None:
    assert catalog.midi_for("volume", "b") == catalog.midi_for("volume", "B")
    assert catalog.midi_for("fx_unit_on", 2) == catalog.midi_for("fx_unit_on", "2")
    assert catalog.midi_for("remix_slot_trigger", "d1") == catalog.midi_for(
        "remix_slot_trigger", "D1")
    assert catalog.midi_for("snap") == catalog.midi_for("snap", "global")
    # Surrounding spaces are ignored, like live._deck() does.
    assert catalog.midi_for("volume", " b ") == catalog.midi_for("volume", "B")
    assert catalog.midi_for("fx_unit_on", " 2") == catalog.midi_for("fx_unit_on", 2)
    assert catalog.midi_for("remix_slot_trigger", "d1\n") == catalog.midi_for(
        "remix_slot_trigger", "D1")


@pytest.mark.parametrize("name, target", [
    ("play_pause", None), ("play_pause", "E"), ("snap", "A"), ("fx_unit_on", 5),
    ("remix_slot_trigger", "A5"), ("nope", "A"),
])
def test_midi_for_rejects_bad_targets(name: str, target: Any) -> None:
    with pytest.raises(catalog.CatalogError):
        catalog.midi_for(name, target)


@pytest.mark.parametrize("args, expected", [
    (("note", 16, 0), "Ch16.Note.C-1"),
    (("note", 1, 60), "Ch01.Note.C4"),
    (("note", 15, 61), "Ch15.Note.C#4"),
    (("note", 16, 127), "Ch16.Note.G9"),
    (("cc", 16, 7), "Ch16.CC.007"),
])
def test_midi_message_name(args: tuple[str, int, int], expected: str) -> None:
    assert catalog.midi_message_name(*args) == expected


@pytest.mark.parametrize("args", [("note", 0, 1), ("cc", 16, 128), ("sysex", 1, 1)])
def test_midi_message_name_rejects_bad_input(args: tuple[str, int, int]) -> None:
    with pytest.raises(catalog.CatalogError):
        catalog.midi_message_name(*args)


def test_generic_midi_definitions() -> None:
    inputs = catalog.generic_midi_definitions("in")
    outputs = catalog.generic_midi_definitions("out")
    assert len(inputs) == len(outputs) == 16 * 257
    names = [frame["midi_note"] for frame in inputs]
    assert len(set(names)) == len(names)
    assert names[:2] == ["Ch01.CC.000", "Ch01.CC.001"]
    assert names[128] == "Ch01.Note.C-1" and names[256] == "Ch01.PitchBend"
    assert {frame["control_type"] for frame in inputs} == {7}
    assert {frame["control_type"] for frame in outputs} == {8}
    with pytest.raises(catalog.CatalogError):
        catalog.generic_midi_definitions("sideways")


# --------------------------------------------------------------------------
# Generated mapping
# --------------------------------------------------------------------------


def _device(document: bytes) -> tsi.Frame:
    root = tsi.parse(tsi.read_controller_blob(document))
    devices = root.child("DEVS").children
    assert len(devices) == 1
    return devices[0]


@pytest.fixture(scope="module")
def full_mapping() -> bytes:
    return catalog.generate_mapping(None, IN_PORT, OUT_PORT)


def test_generated_file_is_a_settings_document(full_mapping: bytes) -> None:
    assert full_mapping.startswith(b'<?xml version="1.0" encoding="UTF-8" standalone="no" ?>')
    root = etree.fromstring(full_mapping, etree.XMLParser(huge_tree=True))
    entries = root.findall("TraktorSettings/Entry")
    assert [(e.get("Name"), e.get("Type")) for e in entries] == [(tsi.CONTROLLER_ENTRY, "3")]


def test_generated_blob_reparses_identically(full_mapping: bytes) -> None:
    blob = tsi.read_controller_blob(full_mapping)
    tree = tsi.parse(blob)
    assert tsi.serialize(tree) == blob
    assert catalog.generate_mapping(None, IN_PORT, OUT_PORT) == full_mapping


def test_generated_device_header(full_mapping: bytes) -> None:
    device = _device(full_mapping)
    data = device.child("DDAT")
    assert device["device_type"] == "Generic MIDI"
    assert [c.tag for c in data.children] == [
        "DDIF", "DDIV", "DDIC", "DDPT", "DDDC", "DDCB", "DVST"]
    assert data.child("DDIC")["comment"] == "Claude Control"
    assert data.child("DDPT").fields == {"in_port": IN_PORT, "out_port": OUT_PORT}


def test_generated_assignments_match_catalog(full_mapping: bytes) -> None:
    rows = tsi.assignments(tsi.parse(tsi.read_controller_blob(full_mapping)))
    expected = sum(len(c.targets) * (2 if c.out else 1) for c in catalog.CATALOG)
    assert len(rows) == expected
    assert len({r["binding_id"] for r in rows}) == len(rows)
    by_note = Counter((r["midi_note"], r["mapping_type"]) for r in rows)
    assert max(by_note.values()) == 1
    table = {(r["command"], r["target"] or "global"): r for r in catalog.mapping_table()}
    for command, target in catalog.iter_assignments():
        row = table[(command.name, target)]
        assert row["midi_name"] in {r["midi_note"] for r in rows}


def test_generated_bindings_use_defined_messages(full_mapping: bytes) -> None:
    data = _device(full_mapping).child("DDAT")
    defined = {d["midi_note"] for d in data.child("DDDC").child("DDCI").children}
    for binding in data.child("DDCB").child("DCBM").children:
        assert binding["midi_note"] in defined


def _settings_for(document: bytes, name: str, target: str = "A",
                  mapping_type: int = 0) -> dict[str, Any]:
    note = catalog.midi_message_name(*catalog.midi_for(name, target))
    command = catalog.get(name)
    rows = tsi.assignments(tsi.parse(tsi.read_controller_blob(document)))
    matches = [r for r in rows if r["midi_note"] == note
               and r["mapping_type"] == mapping_type and r["command_id"] == command.tsi_id]
    assert len(matches) == 1
    return matches[0]


def test_generated_button_fields(full_mapping: bytes) -> None:
    play = _settings_for(full_mapping, "play_pause", "B")
    assert (play["control_type"], play["interaction_mode"], play["target"]) == (0, 1, 1)
    assert play["has_value_ui"] == 0 and play["led_max_controller_range"] == 1
    hotcue = _settings_for(full_mapping, "hotcue_3", "C")
    assert hotcue["interaction_mode"] == 2
    assert (hotcue["set_value_to"], hotcue["has_value_ui"]) == (2, 1)
    jump = _settings_for(full_mapping, "beatjump_back_4")
    assert jump["set_value_to"] == (-9) & 0xFFFFFFFF
    slot = _settings_for(full_mapping, "remix_slot_trigger", "D1")
    assert slot["target"] == 12


def test_generated_value_and_output_fields(full_mapping: bytes) -> None:
    volume = _settings_for(full_mapping, "volume", "D")
    assert (volume["control_type"], volume["interaction_mode"], volume["target"]) == (1, 3, 3)
    assert volume["set_value_to"] == tsi.float_to_bits(1.0)
    assert volume["led_max_controller_range"] == tsi.float_to_bits(1.0)
    led = _settings_for(full_mapping, "play_pause", "A", mapping_type=1)
    assert (led["control_type"], led["interaction_mode"]) == (65535, 8)
    level = _settings_for(full_mapping, "volume", "A", mapping_type=1)
    assert level["value_ui_type"] == 2


def test_value_outputs_blend_and_button_outputs_do_not(full_mapping: bytes) -> None:
    """Blend off would only send 0/127 (on/off LED) for a fader's feedback."""
    for command in catalog.CATALOG:
        if not command.out:
            continue
        out = _settings_for(full_mapping, command.name, command.targets[0], mapping_type=1)
        assert out["led_blend"] == (1 if command.kind == "value" else 0), command.name
        if command.kind == "value":
            assert (out["led_min_midi_range"], out["led_max_midi_range"]) == (0, 127)
            low, high = command.value_range
            assert out["led_min_controller_range"] == tsi.float_to_bits(low), command.name
            assert out["led_max_controller_range"] == tsi.float_to_bits(high), command.name


def test_tempo_uses_traktor_bipolar_range(full_mapping: bytes) -> None:
    assert catalog.get("tempo").value_range == (-1.0, 1.0)
    for mapping_type in (0, 1):
        row = _settings_for(full_mapping, "tempo", "B", mapping_type=mapping_type)
        assert row["led_min_controller_range"] == tsi.float_to_bits(-1.0)
        assert row["led_max_controller_range"] == tsi.float_to_bits(1.0)
    assert _settings_for(full_mapping, "tempo", "B")["set_value_to"] == tsi.float_to_bits(0.0)
    # The other faders keep 0..1 (EQ, gain and filter are 0..1 in Traktor too).
    for name in ("volume", "gain", "eq_low", "filter", "crossfader", "fx_knob_1"):
        assert catalog.get(name).value_range == (0.0, 1.0), name


def test_subset_and_errors() -> None:
    document = catalog.generate_mapping(["snap", catalog.get("volume")], "I", "O",
                                        device_name="Small")
    rows = tsi.assignments(tsi.parse(tsi.read_controller_blob(document)))
    assert len(rows) == 2 + 4 * 2
    assert {r["device_comment"] for r in rows} == {"Small"}
    with pytest.raises(catalog.CatalogError):
        catalog.generate_mapping([], "I", "O")
    with pytest.raises(catalog.CatalogError):
        catalog.generate_mapping(["unknown_command"], "I", "O")


# --------------------------------------------------------------------------
# Comparison with a real Traktor 4.1.1 mapping
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def reference() -> tsi.Frame:
    folder = os.environ.get(REAL_DIR_ENV)
    if not folder:
        pytest.skip(f"{REAL_DIR_ENV} is not set")
    path = Path(folder) / SETTINGS_NAME
    if not path.is_file():
        pytest.skip(f"{SETTINGS_NAME} not found in {REAL_DIR_ENV}")
    root = tsi.parse(tsi.read_controller_blob(path))
    generic = [d for d in root.child("DEVS").children if d["device_type"] == "Generic MIDI"]
    if not generic:
        pytest.skip("no Generic MIDI device in the reference file")
    return generic[0]


def test_reference_midi_definitions_are_identical(reference: tsi.Frame) -> None:
    ours = tsi.Frame("DDDC", children=[
        tsi.Frame("DDCI", children=catalog.generic_midi_definitions("in")),
        tsi.Frame("DDCO", children=catalog.generic_midi_definitions("out")),
    ])
    theirs = reference.child("DDAT").child("DDDC")
    assert tsi.serialize(ours) == tsi.serialize(theirs)


def test_reference_header_frames_match(reference: tsi.Frame) -> None:
    ours = _device(catalog.generate_mapping(["snap"], "I", "O")).child("DDAT")
    theirs = reference.child("DDAT")
    assert [c.tag for c in ours.children] == [c.tag for c in theirs.children]
    assert ours.child("DVST") == theirs.child("DVST")
    assert ours.child("DDIF") == theirs.child("DDIF")


def test_reference_verified_ids_exist(reference: tsi.Frame) -> None:
    rows = tsi.assignments(tsi.Frame("DIOM", children=[tsi.Frame("DEVS", children=[reference])]))
    used = {r["command_id"] for r in rows}
    assert catalog.REFERENCE_VERIFIED_IDS <= used


def _comparable(row: dict[str, Any]) -> dict[str, Any]:
    keep = {name for name, _ in tsi._MAPPING_SETTINGS_FIELDS} - PER_ASSIGNMENT_FIELDS
    return {key: row[key] for key in sorted(keep)}


def test_reference_fields_match_same_kind(reference: tsi.Frame) -> None:
    """Every generated input or output whose command and mode appear in the
    reference has the same field values (apart from per-assignment fields).

    The reference (a user's Generic MIDI mapping) may have inputs only; outputs are
    compared with Traktor's factory mappings in the next test.
    """
    real_rows = tsi.assignments(tsi.Frame("DIOM", children=[
        tsi.Frame("DEVS", children=[reference])]))
    ours = tsi.assignments(tsi.parse(catalog.build_controller_blob(None, "I", "O")))
    compared: set[int] = set()
    for row in ours:
        same = [r for r in real_rows if r["command_id"] == row["command_id"]
                and r["mapping_type"] == row["mapping_type"]
                and r["interaction_mode"] == row["interaction_mode"]
                and r["control_type"] == row["control_type"]]
        if not same:
            continue
        assert _comparable(row) in [_comparable(r) for r in same], row["command_id"]
        compared.add(row["command_id"])
    # Play/loop/hotcue/beatjump/tempo/EQ/volume/load/master/remix kinds.
    assert {202, 2293, 3076, 2328, 2380, 123, 301, 302, 303, 102, 2192, 2004} <= compared


FACTORY_DIR_ENV = "TRAKTOR_MCP_FACTORY_DIR"
FACTORY_DIR = r"C:\ProgramData\Native Instruments\Traktor Pro 4\Factory Settings"


@pytest.fixture(scope="module")
def factory_rows() -> list[dict[str, Any]]:
    """Generic MIDI assignments of the mappings installed with Traktor (read only)."""
    folder = Path(os.environ.get(FACTORY_DIR_ENV) or FACTORY_DIR)
    if not folder.is_dir():
        pytest.skip(f"Traktor factory mappings not found ({FACTORY_DIR_ENV})")
    fields = {name for name, _ in tsi._MAPPING_SETTINGS_FIELDS}
    rows: list[dict[str, Any]] = []
    for path in sorted(p for p in folder.rglob("*") if p.suffix.lower() == ".tsi"):
        try:
            found = tsi.assignments(tsi.parse(tsi.read_controller_blob(path)))
        except tsi.TsiError:
            continue  # audio presets and other files without a controller entry
        rows += [r for r in found if r["device"] == "Generic MIDI" and fields <= set(r)]
    if not rows:
        pytest.skip("no Generic MIDI factory mapping")
    return rows


def test_factory_mappings_match_values_and_outputs(factory_rows: list[dict[str, Any]]) -> None:
    """Fader inputs and every output equal a Traktor-made assignment of the
    same command, direction and mode (DDJ-ERGO, Maschine MK2...): Blend on
    and 0..1 for continuous feedback, -1..1 for Tempo Adjust."""
    ours = tsi.assignments(tsi.parse(catalog.build_controller_blob(None, "I", "O")))
    value_ids = {c.tsi_id for c in catalog.CATALOG if c.kind == "value"}
    matched: dict[int, set[int]] = {0: set(), 1: set()}
    for row in ours:
        if row["mapping_type"] == 0 and row["command_id"] not in value_ids:
            continue
        same = [_comparable(r) for r in factory_rows
                if r["command_id"] == row["command_id"]
                and r["mapping_type"] == row["mapping_type"]
                and r["interaction_mode"] == row["interaction_mode"]
                and r["control_type"] == row["control_type"]]
        if _comparable(row) in same:
            matched[row["mapping_type"]].add(row["command_id"])
    # Inputs: crossfader, volume, seek, gain, tempo, EQ, filter, FX knobs.
    assert {5, 102, 103, 117, 123, 301, 302, 303, 320, 365, 366, 367, 368} <= matched[0]
    # Outputs: same faders and knobs (Blend on) plus on/off LEDs (Blend off).
    assert {5, 102, 123, 301, 302, 303, 320, 365, 366, 367, 368,
            100, 119, 125, 202, 206, 400} <= matched[1]


@pytest.mark.parametrize("name, command_id, set_value", [
    ("hotcue_1", 2328, 0), ("hotcue_2", 2328, 1), ("beatjump_fwd_32", 2380, 12),
    ("beatjump_back_32", 2380, (-12) & 0xFFFFFFFF), ("eq_mid", 302, tsi.float_to_bits(0.5)),
])
def test_reference_exact_assignment(reference: tsi.Frame, name: str, command_id: int,
                                    set_value: int) -> None:
    real_rows = tsi.assignments(tsi.Frame("DIOM", children=[
        tsi.Frame("DEVS", children=[reference])]))
    ours = _settings_for(catalog.generate_mapping([name], "I", "O"), name)
    candidates = [r for r in real_rows if r["command_id"] == command_id
                  and r["set_value_to"] == set_value]
    assert candidates
    fields = {name for name, _ in tsi._MAPPING_SETTINGS_FIELDS} - {
        "target", "modifier1_id", "modifier1_value", "modifier2_id", "modifier2_value",
        "soft_takeover"}
    assert any(all(ours[f] == r[f] for f in fields) for r in candidates)


# --------------------------------------------------------------------------
# Command kinds from the CMDR editor (KnownCommands.cs and Commands/In/*.cs)
# --------------------------------------------------------------------------

_ON_OFF = frozenset({"toggle", "hold", "direct"})
_TRIGGER = frozenset({"trigger"})
_HOLD = frozenset({"hold"})
_HOLD_ENUM = frozenset({"hold", "direct", "relative"})
_ENUM = frozenset({"hold", "direct", "relative", "inc", "dec", "reset"})
_FLOAT = frozenset({"relative", "direct", "inc", "dec", "reset"})

CMDR_ALLOWED_MODES: dict[int, frozenset[str]] = {
    **dict.fromkeys((100, 119, 125, 202, 204, 206, 319, 369, 370, 371, 372, 400,
                     2004, 2241, 2311, 2313), _ON_OFF),
    **dict.fromkeys((236, 2176, 2177, 2178, 2237, 2240, 2248, 2249, 2258, 2259, 2293,
                     2309, 2392, 2393, 3076, 3214, 3221, 3222), _TRIGGER),
    2192: _HOLD,
    **dict.fromkeys((2328, 2380), _HOLD_ENUM),
    **dict.fromkeys((2196, 2306, 2317, 2318, 2331, 3200, 3328, 3329), _ENUM),
    **dict.fromkeys((5, 6, 102, 103, 117, 123, 301, 302, 303, 320, 365, 366, 367, 368,
                     2238, 2253), _FLOAT),
}


@pytest.mark.parametrize("command", catalog.CATALOG, ids=lambda c: c.name)
def test_interaction_is_allowed_for_the_command_kind(command: catalog.Command) -> None:
    """Every id is a known CMDR command and uses a mode Traktor accepts."""
    assert command.tsi_id in CMDR_ALLOWED_MODES, command.tsi_id
    assert command.interaction in CMDR_ALLOWED_MODES[command.tsi_id]
    is_float = CMDR_ALLOWED_MODES[command.tsi_id] is _FLOAT
    assert is_float == (not command.enum), command.name


def test_enum_values_follow_cmdr_enums() -> None:
    # LoopSize: 1/32 = 0 ... 1 = 5 ... 32 = 10.
    assert [catalog.get(f"loop_{n}").value for n in (1, 2, 4, 8, 16, 32)] == list(range(5, 11))
    # MoveSize: +1 = 7 ... +32 = 12 (13 is +Loop).
    assert [catalog.get(f"beatjump_fwd_{n}").value for n in (1, 2, 4, 8, 16, 32)] == list(
        range(7, 13))
    # JumpDirection and ExpandCollapse.
    assert (catalog.get("jump_next_cue").value, catalog.get("jump_prev_cue").value) == (1, -1)
    assert catalog.get("browser_tree_expand").value == 1
    assert catalog.get("browser_tree_collapse").value == -1
