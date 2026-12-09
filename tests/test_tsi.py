"""Tests for traktor_mcp.tsi (settings access and controller codec).

Synthetic tests build their own files.  Tests marked ``real`` read copies of
real Traktor files from the folder in ``TRAKTOR_MCP_REAL_DIR`` and are
skipped when it is not set; they never print collection or settings data.
"""

from __future__ import annotations

import base64
import math
import os
import shutil
import struct
import tempfile
from pathlib import Path
from typing import Iterator

import pytest

from traktor_mcp import tsi

REAL_DIR_ENV = "TRAKTOR_MCP_REAL_DIR"
SETTINGS_NAME = "Traktor Settings.tsi"


# --------------------------------------------------------------------------
# Synthetic data
# --------------------------------------------------------------------------


def _wstr(text: str) -> bytes:
    return struct.pack(">i", len(text)) + text.encode("utf-16-be")


def _frame(tag: str, body: bytes) -> bytes:
    return tag.encode("ascii") + struct.pack(">I", len(body)) + body


def _synthetic_tree() -> tsi.Frame:
    settings = {name: 0 for name, _ in tsi._MAPPING_SETTINGS_FIELDS}
    settings.update(device_type=4, rotary_sensitivity=5.0, rotary_acceleration=0.0,
                    comment="note", value_ui_type=1, led_max_controller_range=1,
                    led_max_midi_range=127, resolution=1)
    mapping = tsi.Frame("CMAI", {"binding_id": 1, "mapping_type": 0, "command_id": 100},
                        [tsi.Frame("CMAD", settings)])
    data = tsi.Frame("DDAT", children=[
        tsi.Frame("DDIF", {"target": 0}),
        tsi.Frame("DDIV", {"version": "9.9.9 1", "revision": 3}),
        tsi.Frame("DDIC", {"comment": "Test Device"}),
        tsi.Frame("DDPT", {"in_port": "In Port", "out_port": "Out Port"}),
        tsi.Frame("DDDC", children=[
            tsi.Frame("DDCI", children=[tsi.Frame("DCDT", {
                "midi_note": "Ch01.Note.C3", "control_type": 7, "min_value": 0.0,
                "max_value": 127.0, "encoder_mode": 1, "control_id": -1})]),
            tsi.Frame("DDCO", children=[]),
        ]),
        tsi.Frame("DDCB", children=[
            tsi.Frame("CMAS", children=[mapping]),
            tsi.Frame("DCBM", children=[
                tsi.Frame("DCBM", {"binding_id": 1, "midi_note": "Ch01.Note.C3"})]),
        ]),
        tsi.Frame("DVST", {"unknown1": 1, "unknown2": 0, "unknown3": 0, "unknown4": 0,
                           "xml": ""}),
    ])
    return tsi.Frame("DIOM", children=[
        tsi.Frame("DIOI", {"unknown": 1}),
        tsi.Frame("DEVS", children=[
            tsi.Frame("DEVI", {"device_type": "Generic MIDI"}, [data])]),
    ])


def _synthetic_tsi() -> bytes:
    blob = base64.b64encode(tsi.serialize(_synthetic_tree())).decode("ascii")
    return tsi.build_tsi_document([
        ("Audio.Latency", 1, "256"),
        ("Browser.Dir.Root", 3, "C:/Music/"),
        ("Browser.List.History", 3, "some history"),
        ("Custom.Folder.Hint", 3, "D:\\Samples"),
        ("Deck.Default.Zoom", 2, "-0.750000"),
        (tsi.CONTROLLER_ENTRY, 3, blob),
        ("Infos.Text", 3, 'a "quoted" <tag> & more'),
        ("Loading.Reset.Deck", 0, "1"),
        ("Status.Gain", 6, "0.5;0.5;0.5;0.5"),
        ("Status.Key Lock", 5, "1;1;1;1"),
        ("Status.Mail", 3, "someone@example.com"),
        ("Status.Shortcuts", 7, "a;b;c"),
    ])


@pytest.fixture(autouse=True)
def traktor_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Writers check for Traktor; never list the real processes in tests."""
    monkeypatch.setattr(tsi.process, "is_traktor_running", lambda: False)


@pytest.fixture()
def work_dir() -> Iterator[Path]:
    path = Path(tempfile.mkdtemp(prefix="tsi-test-"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture()
def synthetic_file(work_dir: Path) -> Path:
    path = work_dir / "in.tsi"
    path.write_bytes(_synthetic_tsi())
    return path


# --------------------------------------------------------------------------
# settings()
# --------------------------------------------------------------------------


def test_settings_lists_all_entries_in_order(synthetic_file: Path) -> None:
    entries = tsi.settings(synthetic_file, hide_private=False)
    assert [e.name for e in entries][:3] == ["Audio.Latency", "Browser.Dir.Root",
                                              "Browser.List.History"]
    assert len(entries) == 12
    assert entries[0] == tsi.Setting("Audio.Latency", 1, "256")
    assert entries[0].kind == "int"


def test_settings_hides_private_entries(synthetic_file: Path) -> None:
    visible = {e.name for e in tsi.settings(synthetic_file)}
    assert "Browser.Dir.Root" not in visible
    assert "Browser.List.History" not in visible
    assert "Custom.Folder.Hint" not in visible  # name and path-like value
    assert "Status.Mail" not in visible  # e-mail address
    assert {"Audio.Latency", "Status.Gain", tsi.CONTROLLER_ENTRY} <= visible


def test_settings_unescapes_values(synthetic_file: Path) -> None:
    entry = tsi.get_setting(synthetic_file, "Infos.Text")
    assert entry.value == 'a "quoted" <tag> & more'


def test_settings_truncates_long_values(synthetic_file: Path) -> None:
    entries = {e.name: e for e in tsi.settings(synthetic_file, max_value_length=10)}
    assert entries[tsi.CONTROLLER_ENTRY].value.endswith("chars)")


@pytest.mark.parametrize("value", [
    "C:\\Users\\someone", "C:/:Users/:someone/:", "/Users/someone/Music",
    "x;D:/Music", "https://example.com", "a@b.org",
])
def test_is_private_detects_paths(value: str) -> None:
    assert tsi.is_private("Neutral.Name", value)


@pytest.mark.parametrize("value", ["0", "0.5;0.5", "Generic MIDI", "1;1;1;1", "4.1.1"])
def test_is_private_keeps_plain_values(value: str) -> None:
    assert not tsi.is_private("Neutral.Name", value)


def test_settings_rejects_invalid_xml(work_dir: Path) -> None:
    bad = work_dir / "bad.tsi"
    bad.write_bytes(b"<NIXML><TraktorSettings><Entry")
    with pytest.raises(tsi.TsiFormatError):
        tsi.settings(bad)


def test_settings_rejects_other_root(work_dir: Path) -> None:
    bad = work_dir / "bad.tsi"
    bad.write_bytes(b"<?xml version='1.0'?><Other/>")
    with pytest.raises(tsi.TsiFormatError):
        tsi.settings(bad)


# --------------------------------------------------------------------------
# set_setting()
# --------------------------------------------------------------------------


def _changed_region(before: bytes, after: bytes) -> tuple[bytes, bytes]:
    start = 0
    while start < min(len(before), len(after)) and before[start] == after[start]:
        start += 1
    end = 0
    while (end < min(len(before), len(after)) - start
           and before[-1 - end] == after[-1 - end]):
        end += 1
    return before[start:len(before) - end], after[start:len(after) - end]


@pytest.mark.parametrize("name, value, expected", [
    ("Audio.Latency", 512, "512"),
    ("Audio.Latency", "128", "128"),
    ("Loading.Reset.Deck", False, "0"),
    ("Loading.Reset.Deck", "true", "1"),
    ("Deck.Default.Zoom", 0.25, "0.250000"),
    ("Status.Gain", [0.25, 0.5, 0.75, 1], "0.25;0.5;0.75;1"),
    ("Status.Key Lock", "0;1;0;1", "0;1;0;1"),
    ("Status.Shortcuts", ["x", "y"], "x;y"),
    ("Infos.Text", "new <text>", "new <text>"),
])
def test_set_setting_changes_only_that_value(
    synthetic_file: Path, work_dir: Path, name: str, value: object, expected: str
) -> None:
    out = work_dir / "out.tsi"
    written = tsi.set_setting(synthetic_file, out, name, value)
    assert written.value == expected
    assert tsi.get_setting(out, name).value == expected
    before, after = synthetic_file.read_bytes(), out.read_bytes()
    old_value = tsi.get_setting(before, name).value
    removed, added = _changed_region(before, after)
    # Only bytes inside the old/new Value attribute differ.
    assert len(removed) <= len(tsi._escape(old_value).encode())
    assert len(added) <= len(tsi._escape(expected).encode())
    others_before = [e for e in tsi.settings(before, hide_private=False) if e.name != name]
    others_after = [e for e in tsi.settings(after, hide_private=False) if e.name != name]
    assert others_before == others_after


def test_set_setting_same_value_is_identical(synthetic_file: Path, work_dir: Path) -> None:
    out = work_dir / "out.tsi"
    tsi.set_setting(synthetic_file, out, "Audio.Latency", 256)
    assert out.read_bytes() == synthetic_file.read_bytes()


def test_set_setting_in_place(synthetic_file: Path) -> None:
    tsi.set_setting(synthetic_file, synthetic_file, "Audio.Latency", 64)
    assert tsi.get_setting(synthetic_file, "Audio.Latency").value == "64"
    assert not list(synthetic_file.parent.glob(".tsi-*"))


def test_write_is_on_disk_before_it_replaces_the_file(synthetic_file: Path,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    real_fsync, real_replace = tsi.os.fsync, tsi.os.replace
    monkeypatch.setattr(tsi.os, "fsync", lambda fd: (events.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(tsi.os, "replace",
                        lambda a, b: (events.append("replace"), real_replace(a, b))[1])
    tsi.set_setting(synthetic_file, synthetic_file, "Audio.Latency", 64)
    assert events == ["fsync", "replace"]


@pytest.mark.parametrize("name, value", [
    ("Audio.Latency", "abc"),
    ("Audio.Latency", True),
    ("Audio.Latency", 1.5),
    ("Loading.Reset.Deck", 2),
    ("Deck.Default.Zoom", "fast"),
    ("Deck.Default.Zoom", math.inf),
    ("Status.Gain", [0.5, 0.5]),
    ("Status.Key Lock", [1, 1, 1, "x"]),
    ("Status.Shortcuts", ["a;b"]),
    ("Infos.Text", 12),
])
def test_set_setting_rejects_wrong_types(
    synthetic_file: Path, work_dir: Path, name: str, value: object
) -> None:
    out = work_dir / "out.tsi"
    with pytest.raises(tsi.SettingValueError):
        tsi.set_setting(synthetic_file, out, name, value)
    assert not out.exists()


def test_set_setting_refuses_controller_blob(synthetic_file: Path, work_dir: Path) -> None:
    with pytest.raises(tsi.ProtectedSettingError):
        tsi.set_setting(synthetic_file, work_dir / "o.tsi", tsi.CONTROLLER_ENTRY, "AAAA")


def test_set_setting_unknown_name(synthetic_file: Path, work_dir: Path) -> None:
    with pytest.raises(tsi.SettingNotFoundError):
        tsi.set_setting(synthetic_file, work_dir / "o.tsi", "No.Such.Entry", 1)


def test_errors_share_a_base_class() -> None:
    for error in (tsi.TsiFormatError, tsi.SettingNotFoundError, tsi.ProtectedSettingError,
                  tsi.SettingValueError, tsi.CodecError):
        assert issubclass(error, tsi.TsiError)


# --------------------------------------------------------------------------
# Codec
# --------------------------------------------------------------------------


def test_codec_round_trip_synthetic() -> None:
    blob = tsi.serialize(_synthetic_tree())
    tree = tsi.parse(blob)
    assert tsi.serialize(tree) == blob
    assert tree == _synthetic_tree()


def test_codec_layout_matches_specification() -> None:
    blob = tsi.serialize(tsi.Frame("DIOM", children=[
        tsi.Frame("DIOI", {"unknown": 1}),
        tsi.Frame("DEVS", children=[]),
    ]))
    expected = _frame("DIOM", _frame("DIOI", struct.pack(">i", 1))
                      + _frame("DEVS", struct.pack(">i", 0)))
    assert blob == expected


def test_codec_decodes_strings_as_utf16_with_char_count() -> None:
    body = _wstr("In ÄÖ") + _wstr("Out")
    tree = tsi.parse(_frame("DIOM", _frame("DIOI", struct.pack(">i", 1))
                            + _frame("DEVS", struct.pack(">i", 1) + _frame(
                                "DEVI", _wstr("Generic MIDI") + _frame(
                                    "DDAT", _frame("DDPT", body))))))
    ports = tree.child("DEVS").children[0].child("DDAT").child("DDPT")
    assert ports.fields == {"in_port": "In ÄÖ", "out_port": "Out"}


def test_codec_keeps_unknown_frames_and_trailing_bytes() -> None:
    blob = _frame("DIOM", _frame("DIOI", struct.pack(">i", 1) + b"\x01\x02")
                  + _frame("ZZZZ", b"opaque"))
    tree = tsi.parse(blob)
    assert tree.child("DIOI").extra == b"\x01\x02"
    assert tree.child("ZZZZ").extra == b"opaque"
    assert tsi.serialize(tree) == blob


def test_codec_preserves_nan_float_bits() -> None:
    tree = _synthetic_tree()
    blob = bytearray(tsi.serialize(tree))
    marker = struct.pack(">f", 5.0)
    position = blob.index(marker)
    blob[position:position + 4] = b"\x7f\xc0\x12\x34"  # NaN with a payload
    assert tsi.serialize(tsi.parse(bytes(blob))) == bytes(blob)


@pytest.mark.parametrize("blob", [
    b"",
    b"DIOM",
    _frame("DIOM", b"")[:-1] + b"\x00\x00\x00\x09",
    _frame("XXXX", b""),
    _frame("DIOM", _frame("DEVS", struct.pack(">i", 2))),
    _frame("DIOM", b"") + b"junk",
])
def test_codec_rejects_malformed_blobs(blob: bytes) -> None:
    with pytest.raises(tsi.CodecError):
        tsi.parse(blob)


def test_assignments_flattens_mappings() -> None:
    rows = tsi.assignments(_synthetic_tree())
    assert len(rows) == 1
    row = rows[0]
    assert row["device"] == "Generic MIDI"
    assert row["device_comment"] == "Test Device"
    assert row["comment"] == "note"
    assert row["midi_note"] == "Ch01.Note.C3"
    assert row["command_id"] == 100
    assert row["device_type"] == 4


def test_float_bits_helpers() -> None:
    assert tsi.float_to_bits(1.0) == 0x3F800000
    assert tsi.bits_to_float(0x3F000000) == 0.5


def test_controller_blob_read_write(synthetic_file: Path, work_dir: Path) -> None:
    blob = tsi.read_controller_blob(synthetic_file)
    tree = tsi.parse(blob)
    tree.child("DEVS").children[0].child("DDAT").child("DDIC")["comment"] = "Renamed"
    out = work_dir / "out.tsi"
    tsi.write_controller_blob(synthetic_file, out, tsi.serialize(tree))
    reread = tsi.parse(tsi.read_controller_blob(out))
    assert reread.child("DEVS").children[0].child("DDAT").child("DDIC")["comment"] == "Renamed"
    others = [e for e in tsi.settings(out, hide_private=False) if e.name != tsi.CONTROLLER_ENTRY]
    assert others == [e for e in tsi.settings(synthetic_file, hide_private=False)
                      if e.name != tsi.CONTROLLER_ENTRY]


def test_write_controller_blob_rejects_garbage(synthetic_file: Path, work_dir: Path) -> None:
    with pytest.raises(tsi.CodecError):
        tsi.write_controller_blob(synthetic_file, work_dir / "o.tsi", b"garbage")


# --------------------------------------------------------------------------
# Real data (copies only)
# --------------------------------------------------------------------------


@pytest.fixture()
def real_settings() -> Path:
    folder = os.environ.get(REAL_DIR_ENV)
    if not folder:
        pytest.skip(f"{REAL_DIR_ENV} is not set")
    path = Path(folder) / SETTINGS_NAME
    if not path.is_file():
        pytest.skip(f"{SETTINGS_NAME} not found in {REAL_DIR_ENV}")
    return path


@pytest.fixture()
def real_tmp(real_settings: Path) -> Iterator[Path]:
    # System temp, never next to the reference copies (they stay read-only).
    path = Path(tempfile.mkdtemp(prefix="test-tsi-"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def test_real_controller_round_trip_is_byte_exact(real_settings: Path) -> None:
    blob = tsi.read_controller_blob(real_settings)
    tree = tsi.parse(blob)
    assert tsi.serialize(tree) == blob
    assert all(not frame.extra for frame in tree.iter())


def test_real_mapping_fields_are_fully_decoded(real_settings: Path) -> None:
    tree = tsi.parse(tsi.read_controller_blob(real_settings))
    rows = tsi.assignments(tree)
    assert rows
    expected = {name for name, _ in tsi._MAPPING_SETTINGS_FIELDS}
    assert all(expected <= set(row) for row in rows)
    assert all(row["midi_note"] for row in rows)
    for device in tree.child("DEVS").children:
        data = device.child("DDAT")
        assert [c.tag for c in data.children][:2] == ["DDIF", "DDIV"]


def test_real_tsi_rewrite_is_byte_exact(real_settings: Path, real_tmp: Path) -> None:
    out = real_tmp / "copy.tsi"
    blob = tsi.read_controller_blob(real_settings)
    tsi.write_controller_blob(real_settings, out, tsi.serialize(tsi.parse(blob)))
    assert out.read_bytes() == real_settings.read_bytes()


def test_real_settings_hide_private_values(real_settings: Path) -> None:
    visible = tsi.settings(real_settings)
    hidden = tsi.settings(real_settings, hide_private=False)
    assert 0 < len(visible) < len(hidden)
    assert not any(tsi._PRIVATE_VALUE_RE.search(e.value) for e in visible
                   if e.name not in tsi.PROTECTED_SETTINGS)
    assert not any(e.name.startswith(("Browser.Dir.", "Browser.List.")) for e in visible)


def test_real_set_setting_changes_one_value(real_settings: Path, real_tmp: Path) -> None:
    out = real_tmp / "changed.tsi"
    before = real_settings.read_bytes()
    entry = next(e for e in tsi.settings(before) if e.type == 1)
    new_value = int(entry.value) + 1
    tsi.set_setting(real_settings, out, entry.name, new_value)
    after = out.read_bytes()
    assert tsi.get_setting(after, entry.name).value == str(new_value)
    restored = tsi.replace_entry_value(after, entry.name, entry.value)
    assert restored == before


# --------------------------------------------------------------------------
# Edge cases found in review
# --------------------------------------------------------------------------


def _blob_with_device_type(raw: bytes) -> bytes:
    device = _frame("DEVI", struct.pack(">i", len(raw) // 2) + raw)
    return _frame("DIOM", _frame("DIOI", struct.pack(">i", 1))
                  + _frame("DEVS", struct.pack(">i", 1) + device))


def test_codec_round_trips_unpaired_surrogates() -> None:
    blob = _blob_with_device_type(b"\xd8\x00\x00A")
    assert tsi.serialize(tsi.parse(blob)) == blob


def test_codec_rejects_deep_nesting_with_codec_error() -> None:
    blob = b""
    for _ in range(5000):
        blob = _frame("DIOM", blob)
    with pytest.raises(tsi.CodecError):
        tsi.parse(blob)


def test_settings_resolve_numeric_character_references() -> None:
    document = (tsi.XML_DECLARATION + b'<NIXML><TraktorSettings>'
                b'<Entry Name="A" Type="3" Value="x&#38;y&#xE9;&amp;#38;"></Entry>'
                b'\n</TraktorSettings>\n</NIXML>\n')
    assert tsi.settings(document, hide_private=False)[0].value == "x&y\u00e9&#38;"


@pytest.mark.parametrize("value", ["two\nlines", "tab\there", ["a", "b\r"]])
def test_set_setting_rejects_control_characters(
    synthetic_file: Path, work_dir: Path, value: object
) -> None:
    name = "Status.Shortcuts" if isinstance(value, list) else "Infos.Text"
    out = work_dir / "out.tsi"
    with pytest.raises(tsi.SettingValueError):
        tsi.set_setting(synthetic_file, out, name, value)
    assert not out.exists()


def test_write_controller_blob_only_into_mapping_entries(
    synthetic_file: Path, work_dir: Path
) -> None:
    blob = tsi.read_controller_blob(synthetic_file)
    out = work_dir / "out.tsi"
    with pytest.raises(tsi.SettingValueError):
        tsi.write_controller_blob(synthetic_file, out, blob, name="Audio.Latency")
    assert not out.exists()


def test_real_keyboard_round_trip_is_byte_exact(real_settings: Path) -> None:
    blob = tsi.read_controller_blob(real_settings, tsi.KEYBOARD_ENTRY)
    tree = tsi.parse(blob)
    assert tsi.serialize(tree) == blob
    assert all(not frame.extra for frame in tree.iter())


def test_real_values_are_already_in_traktor_format(real_settings: Path) -> None:
    """Writing back any current value leaves the file byte-identical."""
    changed = [e.name for e in tsi.settings(real_settings, hide_private=False)
               if e.name not in tsi.PROTECTED_SETTINGS
               and tsi.format_value(e.type, e.value) != e.value]
    assert not changed, f"{len(changed)} entries would be reformatted"


# --------------------------------------------------------------------------
# Second review round
# --------------------------------------------------------------------------


def test_writers_refuse_while_traktor_runs(synthetic_file: Path, work_dir: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tsi.process, "is_traktor_running", lambda: True)
    before = synthetic_file.read_bytes()
    blob = tsi.read_controller_blob(synthetic_file)
    with pytest.raises(tsi.process.TraktorRunningError):
        tsi.set_setting(synthetic_file, synthetic_file, "Audio.Latency", 64)
    with pytest.raises(tsi.process.TraktorRunningError):
        tsi.write_controller_blob(synthetic_file, work_dir / "out.tsi", blob)
    assert synthetic_file.read_bytes() == before
    assert not (work_dir / "out.tsi").exists()


def test_writers_can_skip_the_running_check(synthetic_file: Path, work_dir: Path,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected() -> bool:
        raise AssertionError("process list read")

    monkeypatch.setattr(tsi.process, "is_traktor_running", unexpected)
    tsi.set_setting(synthetic_file, synthetic_file, "Audio.Latency", 64, check_running=False)
    blob = tsi.read_controller_blob(synthetic_file)
    tsi.write_controller_blob(synthetic_file, work_dir / "out.tsi", blob, check_running=False)
    assert tsi.get_setting(work_dir / "out.tsi", "Audio.Latency").value == "64"


def _cmad(tree: tsi.Frame) -> tsi.Frame:
    return next(tree.iter("CMAD"))


def test_serialize_rejects_missing_required_field() -> None:
    with pytest.raises(tsi.CodecError, match="unknown"):
        tsi.serialize(tsi.Frame("DIOM", children=[tsi.Frame("DIOI", {})]))
    tree = _synthetic_tree()
    del _cmad(tree).fields["comment"]
    with pytest.raises(tsi.CodecError, match="comment"):
        tsi.serialize(tree)


def test_serialize_writes_a_prefix_of_optional_fields() -> None:
    tree = _synthetic_tree()
    for name, _ in tsi._MAPPING_SETTINGS_FIELDS[25:]:
        del _cmad(tree).fields[name]
    blob = tsi.serialize(tree)
    assert tsi.serialize(tsi.parse(blob)) == blob
    assert set(_cmad(tsi.parse(blob)).fields) == {n for n, _ in tsi._MAPPING_SETTINGS_FIELDS[:25]}


def test_serialize_rejects_gaps_in_optional_fields() -> None:
    tree = _synthetic_tree()
    del _cmad(tree).fields["led_blend"]  # optional, but later fields remain
    with pytest.raises(tsi.CodecError, match="led_blend"):
        tsi.serialize(tree)
    tree = _synthetic_tree()
    for name, _ in tsi._MAPPING_SETTINGS_FIELDS[25:]:
        del _cmad(tree).fields[name]
    _cmad(tree).extra = struct.pack(">i", 1)  # would be read back as led_blend
    with pytest.raises(tsi.CodecError, match="trailing"):
        tsi.serialize(tree)


def test_write_checks_the_bytes_before_replacing(synthetic_file: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    before = synthetic_file.read_bytes()
    real_fsync = tsi.os.fsync

    def corrupting_fsync(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, b"#")
        real_fsync(fd)

    monkeypatch.setattr(tsi.os, "fsync", corrupting_fsync)
    with pytest.raises(tsi.TsiError, match="verification failed"):
        tsi.set_setting(synthetic_file, synthetic_file, "Audio.Latency", 64)
    assert synthetic_file.read_bytes() == before
    assert not list(synthetic_file.parent.glob(".tsi-*"))


def test_write_checks_the_target_after_replacing(synthetic_file: Path, work_dir: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    real_replace = tsi.os.replace

    def lossy_replace(source: str, target: Path) -> None:
        real_replace(source, target)
        Path(target).write_bytes(b"lost")

    monkeypatch.setattr(tsi.os, "replace", lossy_replace)
    with pytest.raises(tsi.TsiError, match="verification failed"):
        tsi.set_setting(synthetic_file, work_dir / "out.tsi", "Audio.Latency", 64)


@pytest.mark.parametrize("document", [
    b"not xml",
    tsi.build_tsi_document([("Audio.Latency", 1, "1")]).replace(b'"1"', b'"\xff"'),
])
def test_readers_validate_the_document(document: bytes) -> None:
    with pytest.raises(tsi.TsiFormatError):
        tsi.get_setting(document, "Audio.Latency")
    with pytest.raises(tsi.TsiFormatError):
        tsi.read_controller_blob(document)


def test_unescape_reports_invalid_utf8_as_format_error() -> None:
    with pytest.raises(tsi.TsiFormatError):
        tsi._unescape(b"\xff")


def test_entries_inside_comments_are_ignored(work_dir: Path) -> None:
    document = tsi.build_tsi_document([("A", 1, "1")]).replace(
        b"<TraktorSettings>",
        b'<TraktorSettings><!-- <Entry Name="A" Type="1" Value="9"></Entry>'
        b'<Entry Name="B" Type="1" Value="2"></Entry> -->',
    )
    assert [e.name for e in tsi.settings(document, hide_private=False)] == ["A"]
    with pytest.raises(tsi.SettingNotFoundError):
        tsi.get_setting(document, "B")
    path = work_dir / "c.tsi"
    path.write_bytes(document)
    tsi.set_setting(path, path, "A", 5)
    assert tsi.get_setting(path, "A").value == "5"
    assert b'Name="A" Type="1" Value="9"' in path.read_bytes()  # the comment is kept


def test_entries_are_found_by_unescaped_name() -> None:
    document = (tsi.XML_DECLARATION + b"<NIXML><TraktorSettings>"
                b'<Entry Name="x>y&#38;z" Type="1" Value="3"></Entry>'
                b"\n</TraktorSettings>\n</NIXML>\n")
    assert tsi.get_setting(document, "x>y&z").value == "3"
    changed = tsi.replace_entry_value(document, "x>y&z", "4")
    assert tsi.get_setting(changed, "x>y&z").value == "4"


def test_assignments_skip_devices_without_mappings() -> None:
    tree = _synthetic_tree()
    devices = tree.child("DEVS").children
    bare = tsi.Frame("DDAT", children=[tsi.Frame("DDIF", {"target": 0}),
                                       tsi.Frame("DDCB", children=[tsi.Frame("CMAS")])])
    unbound = tsi.Frame("DDAT", children=[tsi.Frame("DDCB", children=[
        tsi.Frame("CMAS", children=[tsi.Frame("CMAI", {"binding_id": 7, "mapping_type": 0,
                                                       "command_id": 1})])])])
    devices[:0] = [
        tsi.Frame("DEVI", {"device_type": "HID"}),  # no DDAT
        tsi.Frame("DEVI", {"device_type": "Empty"}, [tsi.Frame("DDAT")]),  # no DDCB
        tsi.Frame("DEVI", {"device_type": "Bare"}, [bare]),  # empty CMAS, no DCBM
        tsi.Frame("DEVI", {"device_type": "Unbound"}, [unbound]),  # no DCBM, no CMAD
    ]
    rows = tsi.assignments(tree)
    assert [(r["device_index"], r["device"]) for r in rows] == [(3, "Unbound"),
                                                                (4, "Generic MIDI")]
    assert rows[0]["midi_note"] is None and rows[0]["command_id"] == 1
    assert rows[1]["midi_note"] == "Ch01.Note.C3"


@pytest.mark.parametrize("value", ["a\ud800", "\udfff", "x￾", ["a", "b￿"]])
def test_format_value_rejects_non_xml_characters(value: object) -> None:
    with pytest.raises(tsi.SettingValueError):
        tsi.format_value(7 if isinstance(value, list) else 3, value)


@pytest.mark.parametrize("value", [[], ""])
def test_single_value_lists_cannot_become_empty(work_dir: Path, value: object) -> None:
    # Traktor writes many one-item lists (Status.Master Volume = "0.7071").
    path = work_dir / "one.tsi"
    path.write_bytes(tsi.build_tsi_document([("Status.Master Volume", 6, "0.7071"),
                                             ("Status.Quant On", 5, "1")]))
    with pytest.raises(tsi.SettingValueError, match="1 values; got 0"):
        tsi.set_setting(path, path, "Status.Master Volume", value)
    with pytest.raises(tsi.SettingValueError):
        tsi.set_setting(path, path, "Status.Quant On", value)
    assert tsi.set_setting(path, path, "Status.Quant On", "0").value == "0"
