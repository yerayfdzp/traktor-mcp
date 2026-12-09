"""The MCP server, tool by tool, on a copy of a real collection.

Tests that edit files need ``TRAKTOR_MCP_REAL_DIR`` (a folder with
``collection.nml`` and ``Traktor Settings.tsi``; skipped without it); the
files are copied to a temporary folder first, so the originals are never
written.  The other tests (tool list, live safety, traktor_close) always run.  Live tools run against a fake MIDI link.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from traktor_mcp import catalog, config, nml, process, server, tsi
from traktor_mcp.live import TraktorLive
from traktor_mcp.midi import MidiError, MidiMessage, MidiValue

REAL_DIR = os.environ.get("TRAKTOR_MCP_REAL_DIR")


@pytest.fixture(autouse=True)
def _isolated_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let a tool reach the real Traktor folder or the real backup folder.

    By default Traktor's folder is an empty temporary one (no collection) and
    copies go to a temporary folder; ``traktor_dir`` replaces both with a
    temporary copy of a real collection.
    """
    empty = tmp_path / "no-traktor"
    empty.mkdir()
    monkeypatch.setenv("TRAKTOR_MCP_ROOT", str(empty))
    monkeypatch.setenv("TRAKTOR_MCP_BACKUP_DIR", str(tmp_path / "isolated-backups"))


class FakeLink:
    is_open = True

    def __init__(self) -> None:
        self.sent: list[MidiMessage] = []
        self.values: dict[tuple[str, int, int], MidiValue] = {}

    def send_note(self, channel: int, note: int, velocity: int) -> None:
        self.sent.append(MidiMessage("note", channel, note, velocity))

    def send_cc(self, channel: int, controller: int, value: int) -> None:
        self.sent.append(MidiMessage("cc", channel, controller, value))

    def last_value(self, msg_type: str, channel: int, number: int) -> MidiValue | None:
        return self.values.get((msg_type, channel, number))

    def feedback(self, name: str, target: Any, value: int) -> None:
        self.values[catalog.midi_for(name, target)] = MidiValue(value, time.time(), time.monotonic())


@pytest.fixture()
def traktor_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if not REAL_DIR:
        pytest.skip("TRAKTOR_MCP_REAL_DIR not set")
    data = tmp_path / "Traktor"
    data.mkdir()
    for name in (config.COLLECTION_FILE, config.SETTINGS_FILE):
        shutil.copy2(Path(REAL_DIR) / name, data / name)
    monkeypatch.setenv("TRAKTOR_MCP_ROOT", str(data))
    monkeypatch.setenv("TRAKTOR_MCP_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(nml, "is_traktor_running", lambda: False)
    monkeypatch.setattr(process, "is_traktor_running", lambda: False)
    monkeypatch.setattr(nml, "_windows_volume_id", lambda volume: None)
    return data


@pytest.fixture()
def link(monkeypatch: pytest.MonkeyPatch) -> FakeLink:
    fake = FakeLink()
    live = TraktorLive(fake, catalog, press_seconds=0.0, ramp_interval=0.0, sleep=lambda s: None)
    monkeypatch.setattr(server, "_link", fake)
    monkeypatch.setattr(server, "_live", live)
    return fake


def call(_tool: str, **args: Any) -> Any:
    result = asyncio.run(server.server.call_tool(_tool, args))
    if isinstance(result, tuple):
        result = result[1]
    if hasattr(result, "structured_content") and result.structured_content is not None:
        data = result.structured_content
        return data.get("result", data) if set(data) == {"result"} else data
    if hasattr(result, "content"):
        text = result.content[0].text
        if getattr(result, "is_error", False) or getattr(result, "isError", False):
            raise RuntimeError(text)
        return json.loads(text)
    return result


def first_track_with_grid(folder: Path) -> str:
    col = nml.Collection.load(folder / config.COLLECTION_FILE)
    for track in col.tracks():
        grid = col.grid(track)
        if grid is not None and track.playtime_s and track.playtime_s > 240 and len(col.grid_markers(track)) == 1:
            return track.path
    raise AssertionError("no track with a grid")


def test_tool_list() -> None:
    names = {t.name for t in asyncio.run(server.server.list_tools())}
    assert {"traktor_status", "cue_set", "cues_house_pattern", "live_press", "setting_set"} <= names
    assert len(names) == 31


def test_status_and_search(traktor_dir: Path) -> None:
    status = call("traktor_status")
    assert status["traktor_running"] is False
    assert status["data_folder"] == server._home(traktor_dir)
    found = call("collection_search", query="a", limit=3)
    assert found["total_tracks"] > 0 and 0 < len(found["matches"]) <= 3


def test_track_details(traktor_dir: Path) -> None:
    path = first_track_with_grid(traktor_dir)
    info = call("collection_track", track=path)
    assert info["path"] == path and info["grid"] is not None
    for cue in info["cues"]:
        if cue["type"] != "grid":
            assert cue["bar"] >= -1000 and 1 <= cue["beat"] < 5


def test_cue_preview_does_not_write(traktor_dir: Path) -> None:
    before = (traktor_dir / config.COLLECTION_FILE).read_bytes()
    path = first_track_with_grid(traktor_dir)
    out = call("cue_set", track=path, hotcue=8, bar=3, name="Test")
    assert out["changed"] and out["applied"] is False and "Test" in out["diff"]
    assert (traktor_dir / config.COLLECTION_FILE).read_bytes() == before


def test_cue_apply_writes_with_backup(traktor_dir: Path) -> None:
    path = first_track_with_grid(traktor_dir)
    out = call("cue_set", track=path, hotcue=8, bar=3, name="Test", apply=True)
    assert out["applied"] is True and out["saved"]["backup_path"]
    info = call("collection_track", track=path)
    cue8 = [c for c in info["cues"] if c["hotcue"] == 8]
    assert cue8 and cue8[0]["bar"] == 3 and abs(cue8[0]["beat"] - 1) < 1e-6
    out = call("cue_edit", track=path, action="rename", hotcue=8, name="Renamed", apply=True)
    assert out["applied"]
    out = call("cue_edit", track=path, action="move", hotcue=8, bar=5, apply=True)
    assert out["applied"]
    out = call("cue_edit", track=path, action="delete", hotcue=8, apply=True)
    assert out["applied"]
    assert not [c for c in call("collection_track", track=path)["cues"] if c["hotcue"] == 8]
    backups = call("collection_backups")
    assert len(backups["copies"]) >= 4


def test_house_pattern(traktor_dir: Path) -> None:
    path = first_track_with_grid(traktor_dir)
    out = call("cues_house_pattern", track=path, drop_bar=33, loop_bar=49, apply=True)
    assert out["applied"]
    cues = {c["hotcue"]: c for c in call("collection_track", track=path)["cues"] if c["hotcue"]}
    assert cues[1]["bar"] == 1 and cues[2]["bar"] == 17 and cues[3]["bar"] == 25
    assert cues[4]["bar"] == 33 and cues[5]["bar"] == 49 and cues[5]["type"] == "loop"


def test_refuses_to_write_while_traktor_runs(traktor_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nml, "is_traktor_running", lambda: True)
    path = first_track_with_grid(traktor_dir)
    before = (traktor_dir / config.COLLECTION_FILE).read_bytes()
    with pytest.raises(Exception, match="(?i)traktor"):
        call("cue_set", track=path, hotcue=8, bar=3, apply=True)
    assert (traktor_dir / config.COLLECTION_FILE).read_bytes() == before


def test_metadata_playlists_relocate(traktor_dir: Path) -> None:
    path = first_track_with_grid(traktor_dir)
    assert call("metadata_set", track=path, fields={"comment": "Hello"}, apply=True)["applied"]
    assert call("collection_track", track=path)["comment"] == "Hello"
    assert call("playlist_edit", action="create", path="Claude Test", apply=True)["applied"]
    assert call("playlist_edit", action="add", path="Claude Test", tracks=[path], apply=True)["applied"]
    tree = call("collection_playlists", path="Claude Test", include_tracks=True)
    assert tree
    assert call("playlist_edit", action="delete", path="Claude Test", apply=True)["applied"]
    out = call("tracks_relocate", old_prefix="Z:/does-not-exist", new_prefix="Y:/x")
    assert out["changed"] is False


def test_restore_backup(traktor_dir: Path) -> None:
    original = (traktor_dir / config.COLLECTION_FILE).read_bytes()
    path = first_track_with_grid(traktor_dir)
    saved = call("cue_set", track=path, hotcue=8, bar=3, apply=True)["saved"]
    name = Path(saved["backup_path"]).name
    assert call("collection_backups", restore=name)["copy"] == name
    out = call("collection_backups", restore=name, apply=True)
    assert out["restored"] == name
    assert (traktor_dir / config.COLLECTION_FILE).read_bytes() == original
    with pytest.raises(Exception):
        call("collection_backups", restore="../collection.nml", apply=True)


def test_audit(traktor_dir: Path) -> None:
    out = call("collection_audit", check_files=False, limit_per_check=2)
    assert "no_hotcues" in out["counts"]


def test_settings(traktor_dir: Path) -> None:
    rows = call("settings_list", contains="Loading")
    assert rows["count"] > 0
    name = rows["settings"][0]["name"]
    current = rows["settings"][0]["value"]
    new = "1" if current == "0" else "0"
    preview = call("setting_set", name=name, value=new)
    assert "applied" not in preview
    out = call("setting_set", name=name, value=new, apply=True)
    assert out["applied"] and tsi.get_setting(traktor_dir / config.SETTINGS_FILE, name).value == new
    with pytest.raises(Exception, match="(?i)mapping|protected"):
        call("setting_set", name=tsi.CONTROLLER_ENTRY, value="x", apply=True)


def test_private_settings_hidden(traktor_dir: Path) -> None:
    for row in call("settings_list", limit=1000)["settings"]:
        assert not tsi.is_private(row["name"], row["value"])


def test_mapping_export(tmp_path: Path) -> None:
    out = call("mapping_export", folder=str(tmp_path / "map"))
    data = Path(out["file"]).expanduser().read_bytes()
    assert data.startswith(b"<?xml") and out["commands"] == len(catalog.names())


def test_live_tools(link: FakeLink) -> None:
    assert any(c["name"] == "play_pause" for c in call("live_commands"))
    for deck in "ABCD":
        link.feedback("play_pause", deck, 0)
    assert call("live_press", command="sync_on", target="A")["sent"] > 0
    assert call("live_value", command="volume", target="A", value=0.5)["sent"] > 0
    assert call("live_hotcue", deck="A", number=1)["sent"] > 0
    assert call("live_loop", deck="A", action="set", size=8)["sent"] > 0
    assert call("live_beatjump", deck="A", beats=-16)["sent"] > 0
    assert call("live_load", deck="B")["sent"] > 0
    assert call("live_browser", action="down", steps=2)["sent"] > 0
    assert call("live_save_collection")["sent"] > 0
    assert "decks" in call("live_state")


def test_live_refuses_load_on_playing_deck(link: FakeLink) -> None:
    link.feedback("play_pause", "A", 127)
    with pytest.raises(Exception, match="(?i)play"):
        call("live_load", deck="A")


def test_close_needs_confirm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process, "is_traktor_running", lambda: True)
    with pytest.raises(Exception, match="confirm"):
        call("traktor_close")


def test_old_copies_are_pruned_by_name_not_mtime(tmp_path: Path) -> None:
    folder = tmp_path / "b"
    folder.mkdir()
    names = [f"collection_2026120{i}-120000.nml" for i in range(1, 6)]  # day 00 would not be a date
    for i, name in enumerate(names):
        f = folder / name
        f.write_text("x")
        os.utime(f, (2_000_000 - i, 2_000_000 - i))  # copy2 keeps old mtimes: newest name, oldest mtime
    (folder / "collection_20261205-120000_1.nml").write_text("x")
    keep_mine = ["Traktor Settings-1.tsi", "collection_mine.nml", "collection.nml",
                 "collection_20261201-120000.nml.txt", "Traktor Settings-20261201-120000.tsi"]
    for name in keep_mine:
        (folder / name).write_text("y")
    assert server._prune_backups(folder, "collection", keep=2, daily_days=0) == 4
    left = sorted(p.name for p in folder.iterdir())
    assert left == sorted(keep_mine + ["collection_20261205-120000.nml",
                                       "collection_20261205-120000_1.nml"])
    assert server._prune_backups(folder, "settings", keep=0, daily_days=0) == 1
    assert not (folder / "Traktor Settings-20261201-120000.tsi").exists()
    assert (folder / "Traktor Settings-1.tsi").exists()


# --------------------------------------------------------------------------
# Review round: backups, locks, close, live safety, privacy
# --------------------------------------------------------------------------


def test_two_writes_in_the_same_second_keep_both_copies(traktor_dir: Path) -> None:
    path = first_track_with_grid(traktor_dir)
    first = call("cue_set", track=path, hotcue=8, bar=3, apply=True)["saved"]["backup_path"]
    second = call("cue_set", track=path, hotcue=8, bar=5, apply=True)["saved"]["backup_path"]
    third = call("cue_edit", track=path, action="delete", hotcue=8, apply=True)["saved"]["backup_path"]
    assert len({first, second, third}) == 3
    listed = [c["name"] for c in call("collection_backups")["copies"]]
    assert listed[:3] == [Path(third).name, Path(second).name, Path(first).name]


def test_restore_uses_a_verified_copy_and_atomic_write(traktor_dir: Path) -> None:
    target = traktor_dir / config.COLLECTION_FILE
    path = first_track_with_grid(traktor_dir)
    original = target.read_bytes()
    backup = Path(call("cue_set", track=path, hotcue=8, bar=3, apply=True)["saved"]["backup_path"]).name
    changed = target.read_bytes()
    out = call("collection_backups", restore=backup, apply=True)
    assert target.read_bytes() == original
    previous = Path(os.environ["TRAKTOR_MCP_BACKUP_DIR"]) / out["previous_saved_as"]
    assert previous.read_bytes() == changed and previous.name != backup
    assert not list(traktor_dir.glob(".traktor-mcp-*"))  # no temporary file left


def test_restore_refused_while_traktor_runs(traktor_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = first_track_with_grid(traktor_dir)
    backup = Path(call("cue_set", track=path, hotcue=8, bar=3, apply=True)["saved"]["backup_path"]).name
    before = (traktor_dir / config.COLLECTION_FILE).read_bytes()
    monkeypatch.setattr(nml, "is_traktor_running", lambda: True)
    with pytest.raises(Exception, match="(?i)traktor"):
        call("collection_backups", restore=backup, apply=True)
    assert (traktor_dir / config.COLLECTION_FILE).read_bytes() == before


def test_restore_only_accepts_backup_names(traktor_dir: Path) -> None:
    folder = Path(os.environ["TRAKTOR_MCP_BACKUP_DIR"])
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copy2(traktor_dir / config.COLLECTION_FILE, folder / "collection_mine.nml")
    with pytest.raises(Exception, match="no collection copy"):
        call("collection_backups", restore="collection_mine.nml", apply=True)
    with pytest.raises(Exception, match="file must be"):
        call("collection_backups", file="mapping")


def _a_bool_setting(traktor_dir: Path) -> tuple[str, str]:
    for row in tsi.settings(traktor_dir / config.SETTINGS_FILE):
        if row.type == 0:
            return row.name, row.value
    raise AssertionError("no boolean setting")


def test_settings_backups_unique_fresh_listed_and_restorable(traktor_dir: Path) -> None:
    settings = traktor_dir / config.SETTINGS_FILE
    original = settings.read_bytes()
    old = time.time() - 10 * 86400
    os.utime(settings, (old, old))
    name, value = _a_bool_setting(traktor_dir)
    flipped = "0" if value == "1" else "1"
    first = call("setting_set", name=name, value=flipped, apply=True)["backup"]
    second = call("setting_set", name=name, value=value, apply=True)["backup"]
    assert first != second
    folder = Path(os.environ["TRAKTOR_MCP_BACKUP_DIR"])
    assert (folder / first).read_bytes() == original
    assert (folder / first).stat().st_mtime > old + 86400  # not the settings' old time
    listing = call("collection_backups", file="settings")
    assert [c["name"] for c in listing["copies"]][:2] == [second, first]
    call("setting_set", name=name, value=flipped, apply=True)
    preview = call("collection_backups", file="settings", restore=first)
    assert preview["copy"] == first and settings.read_bytes() != original
    out = call("collection_backups", file="settings", restore=first, apply=True)
    assert settings.read_bytes() == original and out["previous_saved_as"]
    assert tsi.get_setting(folder / out["previous_saved_as"], name).value == flipped


def test_settings_restore_refused_while_traktor_runs(traktor_dir: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    name, value = _a_bool_setting(traktor_dir)
    backup = call("setting_set", name=name, value="0" if value == "1" else "1", apply=True)["backup"]
    before = (traktor_dir / config.SETTINGS_FILE).read_bytes()
    monkeypatch.setattr(process, "is_traktor_running", lambda: True)
    with pytest.raises(Exception, match="(?i)traktor"):
        call("collection_backups", file="settings", restore=backup, apply=True)
    assert (traktor_dir / config.SETTINGS_FILE).read_bytes() == before


def test_settings_restore_rechecks_traktor_before_writing(traktor_dir: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    name, value = _a_bool_setting(traktor_dir)
    backup = call("setting_set", name=name, value="0" if value == "1" else "1", apply=True)["backup"]
    before = (traktor_dir / config.SETTINGS_FILE).read_bytes()
    running, real_copy = [False], server._backup_copy

    def copy_then_traktor_starts(*args: Any) -> Path:
        copy = real_copy(*args)
        running[0] = True  # Traktor starts while the copy is being made
        return copy

    monkeypatch.setattr(process, "is_traktor_running", lambda: running[0])
    monkeypatch.setattr(server, "_backup_copy", copy_then_traktor_starts)
    with pytest.raises(Exception, match="(?i)traktor"):
        call("collection_backups", file="settings", restore=backup, apply=True)
    assert (traktor_dir / config.SETTINGS_FILE).read_bytes() == before


def test_settings_restore_refuses_a_file_changed_during_the_copy(traktor_dir: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    settings = traktor_dir / config.SETTINGS_FILE
    name, value = _a_bool_setting(traktor_dir)
    backup = call("setting_set", name=name, value="0" if value == "1" else "1", apply=True)["backup"]
    real_copy = server._backup_copy

    def copy_then_rewritten(source: Path, *args: Any) -> Path:
        copy = real_copy(source, *args)
        source.write_bytes(source.read_bytes() + b"\0")  # another program writes it
        return copy

    monkeypatch.setattr(server, "_backup_copy", copy_then_rewritten)
    with pytest.raises(Exception, match="changed while restoring"):
        call("collection_backups", file="settings", restore=backup, apply=True)
    assert settings.read_bytes().endswith(b"\0")


def test_setting_preview_validates_and_formats(traktor_dir: Path) -> None:
    name, _value = _a_bool_setting(traktor_dir)
    assert call("setting_set", name=name, value="true")["new"] == "1"
    with pytest.raises(Exception, match="(?i)boolean"):
        call("setting_set", name=name, value="maybe")


def test_search_limit_is_clamped_without_query(traktor_dir: Path) -> None:
    assert len(call("collection_search", limit=0)["matches"]) == 1
    assert len(call("collection_search", limit=100000)["matches"]) <= 200


def test_cue_set_needs_exactly_one_position(traktor_dir: Path) -> None:
    path = first_track_with_grid(traktor_dir)
    with pytest.raises(Exception, match="exactly one"):
        call("cue_set", track=path, hotcue=8, bar=3, start_ms=1000.0)
    with pytest.raises(Exception, match="exactly one"):
        call("cue_set", track=path, hotcue=8)
    with pytest.raises(Exception, match="grid"):
        call("cue_set", track=path, kind="grid", start_ms=1000.0)


def test_mapping_export_keeps_previous_file(tmp_path: Path) -> None:
    folder = tmp_path / "map"
    folder.mkdir()
    (folder / "Claude Control.tsi").write_bytes(b"old mapping")
    out = call("mapping_export", folder=str(folder))
    assert out["previous_saved_as"].startswith("Claude Control.tsi.")
    assert (folder / out["previous_saved_as"]).read_bytes() == b"old mapping"
    again = call("mapping_export", folder=str(folder))
    assert again["previous_saved_as"] is None  # same content: nothing to keep
    assert len(list(folder.glob("*.bak"))) == 1
    assert config.out_port() in out["next"] and config.in_port() in out["next"]


def test_home_folder_is_hidden() -> None:
    home = str(Path.home())
    assert server._home(Path(home) / "Music" / "x.nml") == str(Path("~") / "Music" / "x.nml")
    assert server._home(home + "2/x") == home + "2/x"  # another folder that starts the same
    assert server._home(f"no such file: '{home}{os.sep}a'") == f"no such file: '~{os.sep}a'"


def test_errors_do_not_show_the_home_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRAKTOR_MCP_ROOT", str(Path.home() / "no-such-traktor-folder-xyz"))
    with pytest.raises(Exception, match="no-such-traktor-folder-xyz") as info:
        call("collection_search", query="a")
    assert str(Path.home()) not in str(info.value)


def test_diff_shortens_long_values() -> None:
    long_a, long_b = "A" * 300, "A" * 299 + "B"
    out = server._diff(f'<E AUDIO_ID="{long_a}" X="1"/>', f'<E AUDIO_ID="{long_b}" X="1"/>', "c.nml")
    assert out["changed"] and long_a not in out["diff"] and "[300 chars #" in out["diff"]
    same = server._diff(f'<E AUDIO_ID="{long_a}" X="1"/>', f'<E AUDIO_ID="{long_a}" X="2"/>', "c.nml")
    assert 'X="2"' in same["diff"] and long_a not in same["diff"]


class _FakeSubprocess:
    def __init__(self, on_run: Any = None) -> None:
        self.calls: list[list[str]] = []
        self.on_run = on_run

    def run(self, args: list[str], **_kw: Any) -> None:
        self.calls.append(args)
        if self.on_run:
            self.on_run()


@pytest.fixture()
def running_traktor(monkeypatch: pytest.MonkeyPatch) -> _FakeSubprocess:
    """Traktor 'runs' until the fake taskkill; nothing real is started or stopped."""
    state = {"running": True}
    fake = _FakeSubprocess(on_run=lambda: state.update(running=False))
    monkeypatch.setattr(server, "subprocess", fake)
    monkeypatch.setattr(process, "is_traktor_running", lambda: state["running"])
    monkeypatch.setattr(process, "traktor_process_names",
                        lambda: ["Traktor Pro 9.exe"] if state["running"] else [])
    monkeypatch.setattr(server.time, "sleep", lambda _s: None)
    return fake


def test_close_without_ports_needs_force(running_traktor: _FakeSubprocess,
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_ports_ready", lambda: False)
    with pytest.raises(Exception, match="cannot tell"):
        call("traktor_close", confirm=True)
    assert running_traktor.calls == []
    assert call("traktor_close", confirm=True, ignore_playback=True)["closed"] is True
    if sys.platform == "win32":
        assert running_traktor.calls == [["taskkill", "/IM", "Traktor Pro 9.exe"]]


def test_close_refused_when_playing_or_unknown(running_traktor: _FakeSubprocess, link: FakeLink,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_ports_ready", lambda: True)
    with pytest.raises(Exception, match="unknown"):
        call("traktor_close", confirm=True)
    for deck in "ABCD":
        link.feedback("play_pause", deck, 0)
    link.feedback("play_pause", "C", 127)
    with pytest.raises(Exception, match="C are playing"):
        call("traktor_close", confirm=True)
    assert running_traktor.calls == []
    link.feedback("play_pause", "C", 0)
    assert call("traktor_close", confirm=True)["closed"] is True
    assert running_traktor.calls and "/F" not in running_traktor.calls[0]
    assert server._link is None and server._live is None  # old feedback is dropped


def test_close_accepts_unknown_decks_the_person_confirmed(running_traktor: _FakeSubprocess,
                                                          link: FakeLink,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_ports_ready", lambda: True)
    link.feedback("play_pause", "A", 0)
    link.feedback("play_pause", "B", 0)  # a 2-deck set: C and D never report
    with pytest.raises(Exception, match=r"assume_stopped=\['C', 'D'\]"):
        call("traktor_close", confirm=True)
    with pytest.raises(Exception, match="unknown"):
        call("traktor_close", confirm=True, assume_stopped=["c"])
    link.feedback("play_pause", "B", 127)
    with pytest.raises(Exception, match="B are playing"):  # confirmed or not, B plays
        call("traktor_close", confirm=True, assume_stopped=["B", "C", "D"])
    with pytest.raises(Exception, match="A-D"):
        call("traktor_close", confirm=True, assume_stopped=["E"])
    assert running_traktor.calls == []
    link.feedback("play_pause", "B", 0)
    assert call("traktor_close", confirm=True, assume_stopped=["C", "d"])["closed"] is True


def test_close_holds_the_live_lock_until_the_quit_request(running_traktor: _FakeSubprocess,
                                                          link: FakeLink,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_ports_ready", lambda: True)
    for deck in "ABCD":
        link.feedback("play_pause", deck, 0)
    free_during_quit: list[bool] = []

    def probe() -> None:  # runs in place of taskkill: can another thread start a live action?
        result: list[bool] = []
        worker = threading.Thread(target=lambda: result.append(server._live_lock.acquire(blocking=False)))
        worker.start()
        worker.join()
        free_during_quit.extend(result)
        running_traktor.calls.append(["probe"])

    original = running_traktor.on_run
    running_traktor.on_run = lambda: (probe(), original())
    assert call("traktor_close", confirm=True)["closed"] is True
    assert free_during_quit == [False]


def test_close_parameter_does_not_kill(running_traktor: _FakeSubprocess) -> None:
    schema = {t.name: t for t in asyncio.run(server.server.list_tools())}["traktor_close"]
    props = schema.input_schema["properties"]
    assert "force" not in props and {"ignore_playback", "assume_stopped"} <= set(props)
    call("traktor_close", confirm=True, ignore_playback=True)
    if sys.platform == "win32":
        assert all("/F" not in c for c in running_traktor.calls)


def test_traktor_open_drops_old_live_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                           link: FakeLink) -> None:
    exe = tmp_path / "Traktor.exe"
    exe.write_bytes(b"")
    started: list[Any] = []

    class _Popen:
        def __init__(self, *args: Any, **_kw: Any) -> None:
            started.append(args)

    monkeypatch.setattr(process, "is_traktor_running", lambda: False)
    monkeypatch.setattr(config, "traktor_exe", lambda: exe)
    monkeypatch.setattr(server.subprocess, "Popen", _Popen)
    assert call("traktor_open")["started"] is True and started
    assert server._link is None and server._live is None


def test_live_tools_refuse_audible_actions_on_playing_deck(link: FakeLink) -> None:
    link.feedback("play_pause", "A", 127)
    link.feedback("loop_active", "A", 127)
    link.feedback("bpm_lock", "A", 0)
    for tool, args in [("live_hotcue", {"deck": "A", "number": 1}),
                       ("live_beatjump", {"deck": "A", "beats": 4}),
                       ("live_loop", {"deck": "A", "action": "set", "size": 4}),
                       ("live_loop", {"deck": "A", "action": "off"}),
                       ("live_press", {"command": "play_pause", "target": "A"}),
                       ("live_press", {"command": "jump_next_cue", "target": "A"}),
                       ("live_grid", {"deck": "A", "action": "set_marker"}),
                       ("live_value", {"command": "seek_position", "target": "A", "value": 0.5})]:
        with pytest.raises(Exception, match="playing"):
            call(tool, **args)
        assert link.sent == [], tool
        assert call(tool, force=True, **args)["sent"] > 0, tool
        link.sent.clear()


def test_live_loop_and_grid_expose_force_for_unknown_toggles(link: FakeLink) -> None:
    link.feedback("play_pause", "A", 0)
    with pytest.raises(Exception, match="unknown"):
        call("live_loop", deck="A", action="on")
    assert call("live_loop", deck="A", action="on", force=True)["sent"] == 2
    with pytest.raises(Exception, match="unknown"):
        call("live_grid", deck="A", action="lock")
    assert call("live_grid", deck="A", action="lock", force=True)["sent"] == 2


def test_live_tempo_ramps_on_playing_deck(link: FakeLink) -> None:
    link.feedback("play_pause", "A", 127)
    link.feedback("tempo", "A", 64)
    out = call("live_value", command="tempo", target="A", value=80 / 127)
    assert [m["value"] for m in out["messages"]] == [66, 68, 70, 72, 74, 76, 78, 80]


class _BrokenLink(FakeLink):
    def __init__(self) -> None:
        super().__init__()
        self.closed = False

    def send_note(self, channel: int, note: int, velocity: int) -> None:
        raise MidiError("port gone")

    def send_cc(self, channel: int, controller: int, value: int) -> None:
        raise MidiError("port gone")

    def close(self) -> None:
        self.closed = True


def test_midi_error_closes_the_link_so_it_reopens(monkeypatch: pytest.MonkeyPatch) -> None:
    broken = _BrokenLink()
    monkeypatch.setattr(server, "_link", broken)
    monkeypatch.setattr(server, "_live", TraktorLive(broken, catalog, press_seconds=0.0,
                                                     sleep=lambda s: None))
    with pytest.raises(Exception, match="port gone"):
        call("live_save_collection")
    assert broken.closed and server._link is None and server._live is None
    fresh = FakeLink()

    class _Opener:
        def __init__(self, *_a: Any) -> None:
            pass

        def open(self) -> FakeLink:
            return fresh

    monkeypatch.setattr(server, "MidiLink", _Opener)
    assert call("live_save_collection")["sent"] == 2
    assert fresh.sent


def test_live_actions_do_not_interleave(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLink()
    started, release = threading.Event(), threading.Event()

    def slow_sleep(_seconds: float) -> None:
        started.set()
        release.wait(5)

    live = TraktorLive(fake, catalog, press_seconds=0.0, ramp_interval=0.01, sleep=slow_sleep)
    monkeypatch.setattr(server, "_link", fake)
    monkeypatch.setattr(server, "_live", live)
    fake.feedback("play_pause", "A", 127)
    fake.feedback("volume", "A", 0)
    ramp = threading.Thread(target=call, args=("live_value",),
                            kwargs={"command": "volume", "target": "A", "value": 0.5})
    ramp.start()
    assert started.wait(5)
    other = threading.Thread(target=call, args=("live_browser",), kwargs={"action": "down"})
    other.start()
    other.join(0.3)
    assert other.is_alive()  # waits for the ramp to finish
    release.set()
    ramp.join(5)
    other.join(5)
    browser = catalog.midi_for("browser_list_down")
    is_browser = [m.key == browser for m in fake.sent]
    assert is_browser[-2:] == [True, True] and not any(is_browser[:-2])


def test_file_writes_wait_for_each_other(traktor_dir: Path) -> None:
    path = first_track_with_grid(traktor_dir)
    before = (traktor_dir / config.COLLECTION_FILE).read_bytes()
    with server._write_lock:
        writer = threading.Thread(target=call, args=("cue_set",),
                                  kwargs={"track": path, "hotcue": 8, "bar": 3, "apply": True})
        writer.start()
        writer.join(0.3)
        assert writer.is_alive()
        assert (traktor_dir / config.COLLECTION_FILE).read_bytes() == before
    writer.join(10)
    assert (traktor_dir / config.COLLECTION_FILE).read_bytes() != before


# --------------------------------------------------------------------------
# Review round 2: pruning floor, restore preview, locks, privacy, API
# --------------------------------------------------------------------------


def _stamp(seconds_ago: float) -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(time.time() - seconds_ago))


def test_pruning_keeps_the_first_copy_of_each_recent_day(tmp_path: Path) -> None:
    folder = tmp_path / "b"
    folder.mkdir()
    stamp = _stamp(0)
    today = [folder / f"collection_{stamp}_{n}.nml" for n in range(1, 70)]
    pristine = folder / f"collection_{stamp}.nml"  # counter 0: the first of today
    old = [folder / f"collection_2020010{d}-120000.nml" for d in range(1, 4)]
    for f in [pristine, *today, *old]:
        f.write_text("x")
    removed = server._prune_backups(folder, "collection", keep=60)
    assert pristine.exists()  # the state before today's batch is still there
    assert not any(f.exists() for f in old)  # older than 30 days: only the count applies
    assert removed == 70 + 3 - 60 - 1
    assert len(server._backups(folder, "collection")) == 61


def test_apply_reports_deleted_copies(traktor_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_prune_backups", lambda folder, kind, **kw: 3)
    path = first_track_with_grid(traktor_dir)
    out = call("metadata_set", track=path, fields={"comment": "x"}, apply=True)
    assert out["old_copies_deleted"] == 3


def test_stray_backup_name_with_bad_date_is_ignored(traktor_dir: Path) -> None:
    path = first_track_with_grid(traktor_dir)
    good = Path(call("cue_set", track=path, hotcue=8, bar=3, apply=True)["saved"]["backup_path"]).name
    folder = Path(os.environ["TRAKTOR_MCP_BACKUP_DIR"])
    stray = folder / "collection_20261399-999999.nml"
    stray.write_text("x")
    listing = call("collection_backups")
    assert [c["name"] for c in listing["copies"]] == [good]
    assert call("collection_backups", restore=good)["copy"] == good
    with pytest.raises(Exception, match="no collection copy"):
        call("collection_backups", restore=stray.name)
    assert server._prune_backups(folder, "collection", keep=0, daily_days=0) == 1
    assert stray.exists()  # not one of ours: never deleted


def test_collection_restore_preview_shows_a_diff(traktor_dir: Path) -> None:
    path = first_track_with_grid(traktor_dir)
    backup = Path(call("cue_set", track=path, hotcue=8, bar=3, name="ClaudeMark",
                       apply=True)["saved"]["backup_path"]).name
    before = (traktor_dir / config.COLLECTION_FILE).read_bytes()
    preview = call("collection_backups", restore=backup)
    assert preview["changed"] and "ClaudeMark" in preview["diff"]
    assert (traktor_dir / config.COLLECTION_FILE).read_bytes() == before


def _with_controller(settings: Path, value: str) -> None:
    data = settings.read_bytes()
    settings.write_bytes(tsi.replace_entry_value(data, tsi.CONTROLLER_ENTRY, value))


def test_settings_restore_keeps_current_mappings(traktor_dir: Path) -> None:
    settings = traktor_dir / config.SETTINGS_FILE
    try:
        original_mapping = tsi.get_setting(settings, tsi.CONTROLLER_ENTRY).value
    except tsi.SettingNotFoundError:
        pytest.skip("no controller mapping in the test settings")
    name, value = _a_bool_setting(traktor_dir)
    flipped = "0" if value == "1" else "1"
    copy = call("setting_set", name=name, value=flipped, apply=True)["backup"]
    _with_controller(settings, "remapped-in-traktor")  # the person re-maps the controller
    preview = call("collection_backups", file="settings", restore=copy)
    changed = {row["name"]: row for row in preview["settings_changed"]}
    assert name in changed and changed[name]["after"] == value
    assert preview["mappings_kept_current"] == [tsi.CONTROLLER_ENTRY]
    assert preview["mappings_restored"] == []
    out = call("collection_backups", file="settings", restore=copy, apply=True)
    assert out["mappings_kept_current"] == [tsi.CONTROLLER_ENTRY]
    assert tsi.get_setting(settings, name).value == value
    assert tsi.get_setting(settings, tsi.CONTROLLER_ENTRY).value == "remapped-in-traktor"
    preview = call("collection_backups", file="settings", restore=copy, include_mappings=True)
    assert preview["mappings_restored"] == [tsi.CONTROLLER_ENTRY]
    assert "remapped-in-traktor" not in json.dumps(preview)  # mapping blobs are not shown
    call("collection_backups", file="settings", restore=copy, include_mappings=True, apply=True)
    assert tsi.get_setting(settings, tsi.CONTROLLER_ENTRY).value == original_mapping


def test_settings_copy_name_without_file_gives_a_hint(traktor_dir: Path) -> None:
    name, value = _a_bool_setting(traktor_dir)
    copy = call("setting_set", name=name, value="0" if value == "1" else "1", apply=True)["backup"]
    with pytest.raises(Exception, match="file='settings'"):
        call("collection_backups", restore=copy)


def test_setting_set_with_the_same_value_writes_nothing(traktor_dir: Path) -> None:
    name, value = _a_bool_setting(traktor_dir)
    before = (traktor_dir / config.SETTINGS_FILE).read_bytes()
    out = call("setting_set", name=name, value=value, apply=True)
    assert out["applied"] is False and out["note"] == "nothing to change"
    assert (traktor_dir / config.SETTINGS_FILE).read_bytes() == before
    folder = Path(os.environ["TRAKTOR_MCP_BACKUP_DIR"])
    assert not list(folder.glob("Traktor Settings-*")) if folder.exists() else True


def test_setting_set_checks_what_it_wrote(traktor_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    name, value = _a_bool_setting(traktor_dir)
    real = tsi.set_setting

    def sloppy(path_in: Any, path_out: Any, n: str, v: Any) -> Any:
        written = real(path_in, path_out, n, v)
        Path(path_out).write_bytes(Path(path_out).read_bytes() + b" ")
        return written

    monkeypatch.setattr(tsi, "set_setting", sloppy)
    with pytest.raises(Exception, match="verification failed"):
        call("setting_set", name=name, value="0" if value == "1" else "1", apply=True)


def test_writes_wait_for_another_server_process(traktor_dir: Path) -> None:
    """The lock file is held through another handle, as another server process would."""
    path = first_track_with_grid(traktor_dir)
    before = (traktor_dir / config.COLLECTION_FILE).read_bytes()
    folder = config.backup_dir()
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / server._LOCK_NAME, "a+b") as other:
        server._lock_file(other)
        writer = threading.Thread(target=call, args=("cue_set",),
                                  kwargs={"track": path, "hotcue": 8, "bar": 3, "apply": True})
        writer.start()
        writer.join(0.5)
        assert writer.is_alive()
        assert (traktor_dir / config.COLLECTION_FILE).read_bytes() == before
        server._unlock_file(other)
    writer.join(10)
    assert (traktor_dir / config.COLLECTION_FILE).read_bytes() != before


def test_home_folder_is_hidden_in_os_errors() -> None:
    home = Path.home()
    error = str(FileNotFoundError(2, "No such file or directory", str(home / "Documents" / "x.tsi")))
    hidden = server._home(error)
    assert str(home) not in hidden and repr(str(home))[1:-1] not in hidden and "~" in hidden
    assert server._home(repr(str(home / "a"))) == repr(str(Path("~") / "a"))


def test_live_value_target_is_optional(link: FakeLink) -> None:
    tool = {t.name: t for t in asyncio.run(server.server.list_tools())}["live_value"]
    assert "target" not in tool.input_schema.get("required", [])
    for deck in "ABCD":
        link.feedback("play_pause", deck, 0)
    assert call("live_value", command="crossfader", value=0.5)["sent"] == 1


def test_error_messages_name_tools(link: FakeLink) -> None:
    with pytest.raises(Exception, match="live_value tool"):
        call("live_press", command="volume", target="A")
    with pytest.raises(Exception, match="live_press tool"):
        call("live_value", command="play_pause", target="A", value=1.0)


def test_live_grid_taps_are_guarded_and_need_bpm(link: FakeLink) -> None:
    link.feedback("play_pause", "A", 127)
    link.feedback("bpm_lock", "A", 0)
    with pytest.raises(Exception, match="playing"):
        call("live_grid", deck="A", action="tap")
    link.feedback("play_pause", "A", 0)
    with pytest.raises(Exception, match="bpm"):
        call("live_grid", deck="A", action="tap", steps=4)
    assert call("live_grid", deck="A", action="tap", steps=4, bpm=124)["sent"] == 8


def test_traktor_open_detaches_from_the_server_pipes(monkeypatch: pytest.MonkeyPatch,
                                                     tmp_path: Path) -> None:
    exe = tmp_path / "Traktor.exe"
    exe.write_bytes(b"")
    options: list[dict[str, Any]] = []

    class _Popen:
        def __init__(self, *_args: Any, **kw: Any) -> None:
            options.append(kw)

    monkeypatch.setattr(process, "is_traktor_running", lambda: False)
    monkeypatch.setattr(config, "traktor_exe", lambda: exe)
    monkeypatch.setattr(server.subprocess, "Popen", _Popen)
    assert call("traktor_open")["started"] is True
    [kw] = options
    sp = server.subprocess
    assert kw["stdin"] == kw["stdout"] == kw["stderr"] == sp.DEVNULL and kw["close_fds"] is True
    if sys.platform == "win32":
        assert kw["creationflags"] == sp.CREATE_NEW_PROCESS_GROUP | sp.DETACHED_PROCESS
    else:
        assert kw["start_new_session"] is True


class _ClosableLink(FakeLink):
    def __init__(self) -> None:
        super().__init__()
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


@pytest.mark.parametrize("fails", [False, True])
def test_main_closes_the_midi_link_on_exit(monkeypatch: pytest.MonkeyPatch, fails: bool) -> None:
    fake = _ClosableLink()
    monkeypatch.setattr(server, "_link", fake)
    monkeypatch.setattr(server, "_live", TraktorLive(fake, catalog))

    def run(_transport: str) -> None:
        if fails:
            raise KeyboardInterrupt

    monkeypatch.setattr(server.server, "run", run)
    if fails:
        with pytest.raises(KeyboardInterrupt):
            server.main()
    else:
        server.main()
    assert fake.closed == 1 and server._link is None and server._live is None


def test_exit_does_not_wait_for_a_stuck_live_action(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _ClosableLink()
    monkeypatch.setattr(server, "_link", fake)
    held, release = threading.Event(), threading.Event()

    def busy() -> None:
        with server._live_lock:
            held.set()
            release.wait(5)

    worker = threading.Thread(target=busy)
    worker.start()
    held.wait(5)
    try:
        server._close_live_on_exit(timeout_s=0.05)
        assert fake.closed == 0
    finally:
        release.set()
        worker.join()
    server._close_live_on_exit(timeout_s=1)
    assert fake.closed == 1


def test_error_without_message_names_the_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> Path:
        raise RuntimeError()

    monkeypatch.setattr(config, "collection_path", broken)
    with pytest.raises(Exception) as info:
        call("collection_search", query="a")
    text = str(info.value)
    assert text.rstrip().endswith("RuntimeError") and "RuntimeError:" not in text


def test_import_instructions_never_point_at_the_global_import() -> None:
    tools = {t.name: t for t in asyncio.run(server.server.list_tools())}
    for text in (server.INSTRUCTIONS, tools["mapping_export"].description or ""):
        assert "Add... > Import from disk..." in text and "Import TSI > Import Other..." in text
        assert "Controller Manager > Import" not in text and "bottom of Preferences" in text


def test_mapping_export_next_step_warns_about_the_global_import(tmp_path: Path) -> None:
    out = call("mapping_export", folder=str(tmp_path))
    assert "Add... > Import from disk..." in out["next"] and "bottom of Preferences" in out["next"]


def test_reimport_instructions_delete_the_old_claude_control_first(tmp_path: Path) -> None:
    # Each import adds a device and all stay active: two copies would act twice.
    tools = {t.name: t for t in asyncio.run(server.server.list_tools())}
    texts = (call("mapping_export", folder=str(tmp_path))["next"], server.INSTRUCTIONS,
             tools["mapping_export"].description or "")
    for text in texts:
        assert "Edit... > Delete" in text and "Claude Control" in text
    nxt = texts[0]
    assert nxt.index("Edit... > Delete") < nxt.index("Add... > Import from disk...")
    assert "never your own controller" in nxt


def test_status_reports_ports_not_mapping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import traktor_mcp.midi as midi

    # Temporary folders only: no real Documents folder, no real backup folder.
    empty = tmp_path / "status-traktor"
    empty.mkdir()
    monkeypatch.setenv("TRAKTOR_MCP_ROOT", str(empty))
    monkeypatch.setenv("TRAKTOR_MCP_BACKUP_DIR", str(tmp_path / "status-backups"))
    monkeypatch.setattr(process, "is_traktor_running", lambda: False)
    monkeypatch.setattr(midi, "list_ports", lambda: {"outputs": [config.out_port()],
                                                     "inputs": [config.in_port()]})
    status = call("traktor_status")
    assert status["midi_ports_ready"] is True and "midi_ready" not in status
    assert "data_folder_error" in status and (tmp_path / "status-backups").is_dir()
    tool = {t.name: t for t in asyncio.run(server.server.list_tools())}["traktor_status"]
    assert "mapping ready" not in (tool.description or "")


def test_audit_checks_its_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    for bad in (-1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="tolerance_ms"):
            server.collection_audit.__wrapped__(tolerance_ms=bad)
    seen: dict[str, Any] = {}

    class _Report:
        def to_dict(self) -> dict[str, Any]:
            return {"no_hotcues": list(range(5000))}

        def counts(self) -> dict[str, int]:
            return {"no_hotcues": 5000}

    class _Col:
        def audit(self, **kw: Any) -> _Report:
            seen.update(kw)
            return _Report()

    monkeypatch.setattr(config, "collection_path", lambda: Path("x.nml"))
    monkeypatch.setattr(nml.Collection, "load", staticmethod(lambda _p: _Col()))
    out = call("collection_audit", tolerance_ms=0, check_files=False, limit_per_check=10**6)
    assert len(out["items"]["no_hotcues"]) == 500 and seen["tolerance_ms"] == 0
    assert len(call("collection_audit", limit_per_check=0)["items"]["no_hotcues"]) == 1


def test_live_switch_global_toggle_needs_no_target(link: FakeLink) -> None:
    tool = {t.name: t for t in asyncio.run(server.server.list_tools())}["live_switch"]
    assert "target" not in tool.input_schema.get("required", [])
    link.feedback("snap", None, 0)
    assert call("live_switch", command="snap", on=True)["sent"] == 2
    link.feedback("snap", None, 127)
    assert call("live_switch", command="snap", on=True)["sent"] == 0  # already on
    with pytest.raises(Exception, match="needs a target"):
        call("live_switch", command="loop_active", on=True, force=True)


def test_live_press_hold(link: FakeLink) -> None:
    slept: list[float] = []
    server._live._sleep = slept.append
    link.feedback("play_pause", "A", 0)
    assert call("live_press", command="cue", target="A", hold=1.5)["sent"] == 2
    assert slept == [1.5]
    with pytest.raises(Exception, match="hold"):
        call("live_press", command="cue", target="A", hold=60)


def test_live_docstrings_name_the_real_actions() -> None:
    from traktor_mcp.live import GRID_ACTIONS

    tools = {t.name: t for t in asyncio.run(server.server.list_tools())}
    grid_doc = tools["live_grid"].description or ""
    for action in GRID_ACTIONS:
        assert re.search(rf"\b{action}\b", grid_doc), action
    assert "8-bar" not in (tools["cues_house_pattern"].description or "")
    assert "empty" in (tools["live_hotcue"].description or "")


def test_playlist_remove_passes_entries_as_given(traktor_dir: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    path = first_track_with_grid(traktor_dir)
    assert call("playlist_edit", action="create", path="Claude Test", apply=True)["applied"]
    assert call("playlist_edit", action="add", path="Claude Test", tracks=[path], apply=True)["applied"]
    orphan = "Z:/gone/not-in-the-collection.mp3"
    out = call("playlist_edit", action="remove", path="Claude Test", tracks=[orphan])
    assert out["changed"] is False  # no such entry, but not refused as an unknown track
    got: list[Any] = []
    original = nml.Collection.remove_tracks

    def spy(self: nml.Collection, where: Any, tracks: Any) -> int:
        got.append(list(tracks))
        return original(self, where, tracks)

    monkeypatch.setattr(nml.Collection, "remove_tracks", spy)
    out = call("playlist_edit", action="remove", path="Claude Test", tracks=[path, orphan], apply=True)
    assert out["applied"] and got == [[path, orphan]]
    with pytest.raises(Exception):
        call("playlist_edit", action="add", path="Claude Test", tracks=[orphan])


def test_server_reports_the_package_version_and_logs_only_warnings() -> None:
    from traktor_mcp import __version__

    assert server.server.version == __version__ != ""
    assert server.server.settings.log_level == "WARNING"  # no INFO line per load/save


def test_bar_beat_carries_a_rounded_beat_5_into_the_next_bar() -> None:
    # Real case (Traktor demo track): a cue on bar 9 stored with Traktor's precision
    # read back as bar 8, beat 4.99996 and was shown as "bar 8, beat 5.0".
    assert server._bar_beat(8, 4.9999600000000015) == (9, 1.0)
    assert server._bar_beat(8, 4.9994) == (8, 4.999)
    assert server._bar_beat(9, 1.0) == (9, 1.0)
    assert server._bar_beat(3, 2.5004) == (3, 2.5)
