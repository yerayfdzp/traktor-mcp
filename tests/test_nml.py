"""Tests for traktor_mcp.nml (synthetic data, plus optional real-copy checks).

Real-copy tests run only when TRAKTOR_MCP_REAL_DIR points to a folder with a
copy of ``collection.nml``. They never print collection content: assertions
compare hashes, counts and booleans only.
"""

from __future__ import annotations

import difflib
import hashlib
import os
import re
import shutil
import subprocess
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path

import pytest

from traktor_mcp import nml, process
from traktor_mcp.nml import (
    BackupError,
    Collection,
    ConcurrentModificationError,
    CueError,
    CueType,
    GridError,
    Location,
    MetadataError,
    NmlError,
    NmlParseError,
    PlaylistError,
    RelocateError,
    TrackNotFoundError,
    TraktorRunningError,
    encode_dir,
    location_to_path,
    musical_key_name,
    path_to_location,
)

FIXED_NOW = datetime(2026, 3, 4, 5, 6, 7)
FIXED_DATE = "2026/3/4"
FIXED_SECONDS = str(5 * 3600 + 6 * 60 + 7)

ONE = "X:/:Music/:House/:one.mp3"
TWO = "X:/:Music/:Techno/:two.flac"
COPY = "Y:/:Backup/:one.mp3"
KICK = "X:/:Samples/:kick.wav"
GHOST = "X:/:Music/:Missing/:ghost.mp3"

CELL_ATTRS = (
    'COLOR="1" SYNC="1" REVERSE="0" MODE="1" TYPE="0" SPEED="1.000000" '
    'TRANSPOSE="0.000000" OFFSET="0.000000" NUDGE="0.000000" GAIN="0.500000" '
    'START_MARKER="0.000000" END_MARKER="0.000000" BPM="120.000000"'
)

SYNTHETIC = (
    '<?xml version="1.0" encoding="UTF-8" standalone="no" ?>\n'
    '<NML VERSION="20"><HEAD COMPANY="www.native-instruments.com" PROGRAM="Traktor Pro 4"></HEAD>\n'
    '<COLLECTION ENTRIES="4">'
    '<ENTRY MODIFIED_DATE="2024/1/2" MODIFIED_TIME="3600" AUDIO_ID="AAAA" TITLE="Track One" ARTIST="Artist A">'
    '<LOCATION DIR="/:Music/:House/:" FILE="one.mp3" VOLUME="X:" VOLUMEID="0000abcd"></LOCATION>\n'
    '<MODIFICATION_INFO AUTHOR_TYPE="importer"></MODIFICATION_INFO>\n'
    '<INFO BITRATE="320000" COMMENT="Caf\u00e9 &amp; bar &quot;quoted&quot; it\'s" PLAYTIME="300" '
    'PLAYTIME_FLOAT="300.000000" IMPORT_DATE="2024/1/2" FLAGS="12" FILESIZE="1000"></INFO>\n'
    '<TEMPO BPM="120.000000" BPM_QUALITY="100.000000"></TEMPO>\n'
    '<LOUDNESS PEAK_DB="0.000000" PERCEIVED_DB="0.000000" ANALYZED_DB="0.000000"></LOUDNESS>\n'
    '<MUSICAL_KEY VALUE="15"></MUSICAL_KEY>\n'
    '<CUE_V2 NAME="AutoGrid" DISPL_ORDER="0" TYPE="4" START="100.000000" LEN="0.000000" REPEATS="-1" HOTCUE="-1">'
    '<GRID BPM="120.000000"></GRID>\n'
    '</CUE_V2>\n'
    '<CUE_V2 NAME="n.n." DISPL_ORDER="0" TYPE="0" START="100.000000" LEN="0.000000" REPEATS="-1" HOTCUE="0"></CUE_V2>\n'
    '<CUE_V2 NAME="Off" DISPL_ORDER="0" TYPE="0" START="1100.000000" LEN="0.000000" REPEATS="-1" HOTCUE="1"></CUE_V2>\n'
    '</ENTRY>\n'
    '<ENTRY MODIFIED_DATE="2024/1/2" MODIFIED_TIME="3600" AUDIO_ID="BBBB" TITLE="Track Two" ARTIST="Artist B">'
    '<LOCATION DIR="/:Music/:Techno/:" FILE="two.flac" VOLUME="X:" VOLUMEID="0000abcd"></LOCATION>\n'
    '<MODIFICATION_INFO AUTHOR_TYPE="user"></MODIFICATION_INFO>\n'
    '<INFO BITRATE="900000" PLAYTIME="200" IMPORT_DATE="2024/1/2" FLAGS="12" FILESIZE="2000"></INFO>\n'
    '<TEMPO BPM="128.000000" BPM_QUALITY="100.000000"></TEMPO>\n'
    '</ENTRY>\n'
    '<ENTRY MODIFIED_DATE="2024/1/2" MODIFIED_TIME="3600" AUDIO_ID="AAAA" TITLE="Track One" ARTIST="Artist A">'
    '<LOCATION DIR="/:Backup/:" FILE="one.mp3" VOLUME="Y:" VOLUMEID="1111beef"></LOCATION>\n'
    '<MODIFICATION_INFO AUTHOR_TYPE="user"></MODIFICATION_INFO>\n'
    '<INFO BITRATE="320000" PLAYTIME="300" IMPORT_DATE="2024/1/2" FLAGS="12" FILESIZE="1000"></INFO>\n'
    '<TEMPO BPM="120.000000" BPM_QUALITY="100.000000"></TEMPO>\n'
    '<CUE_V2 NAME="AutoGrid" DISPL_ORDER="0" TYPE="4" START="100.000000" LEN="0.000000" REPEATS="-1" HOTCUE="-1">'
    '<GRID BPM="120.000000"></GRID>\n'
    '</CUE_V2>\n'
    '</ENTRY>\n'
    '<ENTRY TITLE="Kick Sample">'
    '<LOCATION DIR="/:Samples/:" FILE="kick.wav" VOLUME="X:" VOLUMEID="0000abcd"></LOCATION>\n'
    '<MODIFICATION_INFO AUTHOR_TYPE="importer"></MODIFICATION_INFO>\n'
    '<INFO PLAYTIME="1" FLAGS="12"></INFO>\n'
    '<LOOPINFO SAMPLE_TYPE_INFO="1"></LOOPINFO>\n'
    f'<CELL INDEX="-1" CELLNAME="Kick" {CELL_ATTRS} DIR="/:Samples/:" FILE="kick.wav" VOLUME="X:"></CELL>\n'
    '</ENTRY>\n'
    '</COLLECTION>\n'
    '<SETS ENTRIES="1"><SET TITLE="Set A" QUANT_VAlUE="2" QUANT_STATE="1">'
    '<LOCATION DIR="/:Sets/:" FILE="a.set" VOLUME="X:" VOLUMEID="0000abcd"></LOCATION>\n'
    '<MODIFICATION_INFO AUTHOR_TYPE="importer"></MODIFICATION_INFO>\n'
    '<TEMPO BPM="120.000000"></TEMPO>\n'
    '<SLOT KEYLOCK="1" FXENABLE="1" PUNCHMODE="0" ACTIVE_CELL_INDEX="0">'
    f'<CELL INDEX="0" CELLNAME="Kick" {CELL_ATTRS} DIR="/:Samples/:" FILE="kick.wav" VOLUME="X:"></CELL>\n'
    f'<CELL INDEX="1" CELLNAME="Gone" {CELL_ATTRS} DIR="/:Music/:House/:" FILE="gone.wav" VOLUME="X:"></CELL>\n'
    '</SLOT>\n'
    '<SLOT KEYLOCK="1" FXENABLE="1" PUNCHMODE="0" ACTIVE_CELL_INDEX="0"></SLOT>\n'
    '</SET>\n'
    '</SETS>\n'
    '<PLAYLISTS><NODE TYPE="FOLDER" NAME="$ROOT"><SUBNODES COUNT="2">'
    '<NODE TYPE="FOLDER" NAME="Sets"><SUBNODES COUNT="1">'
    '<NODE TYPE="PLAYLIST" NAME="Warmup">'
    '<PLAYLIST ENTRIES="2" TYPE="LIST" UUID="0123456789abcdef0123456789abcdef">'
    f'<ENTRY><PRIMARYKEY TYPE="TRACK" KEY="{ONE}"></PRIMARYKEY>\n'
    '</ENTRY>\n'
    f'<ENTRY><PRIMARYKEY TYPE="TRACK" KEY="{GHOST}"></PRIMARYKEY>\n'
    '</ENTRY>\n'
    '</PLAYLIST>\n'
    '</NODE>\n'
    '</SUBNODES>\n'
    '</NODE>\n'
    '<NODE TYPE="PLAYLIST" NAME="Empty">'
    '<PLAYLIST ENTRIES="0" TYPE="LIST" UUID="fedcba9876543210fedcba9876543210"></PLAYLIST>\n'
    '</NODE>\n'
    '</SUBNODES>\n'
    '</NODE>\n'
    '</PLAYLISTS>\n'
    '<INDEXING><SORTING_INFO PATH="$COLLECTION"><CRITERIA ATTRIBUTE="4" DIRECTION="0"></CRITERIA>\n'
    '</SORTING_INFO>\n'
    '</INDEXING>\n'
    '</NML>\n'
)


@pytest.fixture
def col() -> Collection:
    return Collection.from_string(SYNTHETIC, clock=lambda: FIXED_NOW)


@pytest.fixture
def no_volume_api(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nml, "_windows_volume_id", lambda volume: None)


@pytest.fixture
def not_running(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nml, "is_traktor_running", lambda: False)


def entry_text(collection: Collection, key: str) -> str:
    out: list[str] = []
    collection.track(key).element.write(out)
    return "".join(out)


def changed_lines(before: str, after: str) -> tuple[list[str], list[str]]:
    removed, added = [], []
    for line in difflib.ndiff(before.splitlines(True), after.splitlines(True)):
        if line.startswith("- "):
            removed.append(line[2:])
        elif line.startswith("+ "):
            added.append(line[2:])
    return removed, added


# ---------------------------------------------------------------------------
# Parsing and serialization
# ---------------------------------------------------------------------------


def test_roundtrip_is_identical(col: Collection) -> None:
    assert col.to_string() == SYNTHETIC


def test_roundtrip_with_bom_comments_and_self_closing(tmp_path: Path) -> None:
    text = (
        "<?xml version='1.0'?>\r\n<!-- comment <x> -->\r\n"
        "<NML VERSION=\"20\" ><HEAD A='x &amp; y' B = \"2\"/>\r\n"
        "<COLLECTION ENTRIES=\"0\"><![CDATA[ <raw> ]]></COLLECTION >\r\n</NML>"
    )
    path = tmp_path / "c.nml"
    path.write_bytes(nml.UTF8_BOM + text.encode("utf-8"))
    collection = Collection.load(path)
    assert collection.to_bytes() == path.read_bytes()


def test_edit_self_closing_and_single_quoted_tag() -> None:
    text = "<NML><HEAD A='it&apos;s' B=\"1\"/>\n<COLLECTION></COLLECTION>\n</NML>\n"
    collection = Collection.from_string(text)
    head = collection._root.find("HEAD")
    assert head is not None and head.get("A") == "it's"
    head.set("B", "2")
    assert collection.to_string() == "<NML><HEAD A=\"it's\" B=\"2\"/>\n<COLLECTION></COLLECTION>\n</NML>\n"


@pytest.mark.parametrize(
    "text",
    [
        "<NML><COLLECTION></NML>",
        "<NML><COLLECTION></COLLECTION>",
        "<NML><COLLECTION BAD></COLLECTION></NML>",
        "<NML></NML><NML></NML>",
        "<NML><!-- open </NML>",
        "<OTHER><COLLECTION></COLLECTION></OTHER>",
        "<NML></NML>",
    ],
)
def test_malformed_documents_raise(text: str) -> None:
    with pytest.raises(NmlParseError):
        Collection.from_string(text)


def test_invalid_utf8_raises(tmp_path: Path) -> None:
    path = tmp_path / "bad.nml"
    path.write_bytes(b"<NML>\xff</NML>")
    with pytest.raises(NmlParseError):
        Collection.load(path)


def test_attribute_entities_are_decoded_and_encoded(col: Collection) -> None:
    assert col.track(ONE).comment == "Caf\u00e9 & bar \"quoted\" it's"
    col.set_metadata(ONE, comment="a<b>&\"c'\n")
    assert 'COMMENT="a&lt;b&gt;&amp;&quot;c\'&#10;"' in col.to_string()
    assert col.track(ONE).comment == "a<b>&\"c'\n"


# ---------------------------------------------------------------------------
# Locations and helpers
# ---------------------------------------------------------------------------


def test_path_to_location_and_back() -> None:
    location = path_to_location("D:\\Music\\Deep House\\a b.mp3")
    assert location == Location("D:", "/:Music/:Deep House/:", "a b.mp3")
    assert location.key == "D:/:Music/:Deep House/:a b.mp3"
    assert location.path == "D:/Music/Deep House/a b.mp3"
    assert path_to_location("d:/a.mp3") == Location("D:", "/:", "a.mp3")
    assert path_to_location("/Volumes/Ext/x/y.mp3") == Location("Ext", "/:x/:", "y.mp3")
    assert location_to_path("Ext", "/:x/:", "y.mp3") == "/Volumes/Ext/x/y.mp3"


@pytest.mark.parametrize("bad", ["relative/x.mp3", "D:/Music/", "/home/user/a.mp3", "Z:one.mp3"])
def test_path_to_location_rejects_bad_paths(bad: str) -> None:
    with pytest.raises(ValueError):
        path_to_location(bad)


def test_path_to_location_explains_macos_boot_disk_paths() -> None:
    with pytest.raises(ValueError, match=r"/Volumes/<disk>"):
        path_to_location("/Users/me/Music/a.mp3")


def test_musical_key_names() -> None:
    assert musical_key_name(15) == "Ebm" and musical_key_name(15, "open") == "7m"
    assert musical_key_name(0) == "C" and musical_key_name(0, "open") == "1d"
    assert musical_key_name(21, "open") == "1m" and musical_key_name(7, "open") == "2d"
    with pytest.raises(ValueError):
        musical_key_name(24)


# ---------------------------------------------------------------------------
# Tracks and search
# ---------------------------------------------------------------------------


def test_tracks_and_lookup(col: Collection) -> None:
    assert len(col) == 4
    assert [t.key for t in col.tracks()] == [ONE, TWO, COPY, KICK]
    track = col.track(ONE)
    assert track.title == "Track One" and track.artist == "Artist A"
    assert track.bpm == 120.0 and track.playtime_s == 300.0 and track.musical_key == 15
    assert col.track("X:\\Music\\House\\one.mp3") == track
    assert col.track(track) is track
    assert track.to_dict()["open_key"] == "7m"
    with pytest.raises(TrackNotFoundError):
        col.track("X:/:nope.mp3")


def test_track_from_other_collection_is_rejected(col: Collection) -> None:
    other = Collection.from_string(SYNTHETIC)
    with pytest.raises(TrackNotFoundError):
        col.track(other.track(ONE))


def test_find(col: Collection) -> None:
    assert {t.key for t in col.find("one")} == {ONE, COPY}
    assert [t.key for t in col.find("TWO artist")] == [TWO]
    assert [t.key for t in col.find("techno", field="path")] == [TWO]
    assert col.find("one", field="artist") == []
    assert len(col.find("track", limit=1)) == 1
    with pytest.raises(ValueError):
        col.find("x", field="nope")


# ---------------------------------------------------------------------------
# Cues
# ---------------------------------------------------------------------------


def test_read_cues(col: Collection) -> None:
    cues = col.cues(ONE)
    assert [c.kind for c in cues] == [CueType.GRID, CueType.CUE, CueType.CUE]
    assert [c.hotcue for c in cues] == [None, 1, 2]
    assert cues[0].grid_bpm == 120.0 and cues[2].name == "Off"
    assert cues[0].to_dict()["type"] == "grid"


def test_unknown_cue_type_is_kept() -> None:
    collection = Collection.from_string(SYNTHETIC.replace('TYPE="0" START="1100', 'TYPE="9" START="1100'))
    cue = collection.cues(ONE)[2]
    assert cue.kind == 9 and cue.to_dict()["type"] == "9"


def test_set_cue_writes_traktor_format_and_touches_only_the_entry(col: Collection) -> None:
    before_entry = entry_text(col, ONE)
    cue = col.set_cue(ONE, "cue", start_ms=2100, hotcue=3)
    assert cue.hotcue == 3 and cue.start_ms == 2100 and cue.index == 3
    after = col.to_string()
    new_line = ('<CUE_V2 NAME="n.n." DISPL_ORDER="0" TYPE="0" START="2100.000000" '
                'LEN="0.000000" REPEATS="-1" HOTCUE="2"></CUE_V2>\n')
    assert new_line + "</ENTRY>\n" in after
    after_entry = entry_text(col, ONE)
    assert SYNTHETIC.replace(before_entry, after_entry, 1) == after
    removed, added = changed_lines(SYNTHETIC, after)
    assert len(removed) == 2 and len(added) == 3
    assert f'MODIFIED_DATE="{FIXED_DATE}" MODIFIED_TIME="{FIXED_SECONDS}"' in after_entry
    assert '<MODIFICATION_INFO AUTHOR_TYPE="user">' in after_entry


def test_set_cue_replaces_existing_hotcue(col: Collection) -> None:
    col.set_cue(ONE, start_ms=4100, hotcue=2, name="Break")
    cues = col.cues(ONE)
    assert len(cues) == 3
    assert cues[2].hotcue == 2 and cues[2].start_ms == 4100 and cues[2].name == "Break"
    with pytest.raises(CueError):
        col.set_cue(ONE, start_ms=10, hotcue=2, replace=False)


def test_set_cue_by_bar_and_loop(col: Collection) -> None:
    cue = col.set_cue(ONE, bar=3, beat=2, hotcue=4)
    assert cue.start_ms == pytest.approx(100 + 9 * 500)
    loop = col.set_cue(ONE, "loop", bar=5, hotcue=5, length_beats=32)
    assert loop.kind is CueType.LOOP and loop.length_ms == pytest.approx(16000)
    assert col.set_cue(ONE, 5, start_ms=0, length_ms=250).length_ms == 250
    assert col.set_cue(ONE, "fade-in", start_ms=50).kind is CueType.FADE_IN


@pytest.mark.parametrize(
    "kwargs",
    [
        {"start_ms": -1},
        {"start_ms": 400_000},
        {"start_ms": 10, "bar": 1},
        {},
        {"start_ms": 10, "hotcue": 9},
        {"start_ms": 10, "hotcue": 0},
        {"start_ms": 10, "kind": "loop"},
        {"start_ms": 10, "length_ms": 100},
        {"start_ms": 10, "kind": "grid"},
        {"start_ms": 10, "kind": "nonsense"},
    ],
)
def test_set_cue_validation(col: Collection, kwargs: dict) -> None:
    with pytest.raises(CueError):
        col.set_cue(ONE, **kwargs)


def test_cue_by_bar_needs_grid(col: Collection) -> None:
    with pytest.raises(GridError):
        col.set_cue(TWO, bar=2)


def test_move_rename_delete_cue(col: Collection) -> None:
    moved = col.move_cue(ONE, hotcue=2, bar=2)
    assert moved.start_ms == pytest.approx(2100)
    moved = col.move_cue(ONE, hotcue=2, to_hotcue=6)
    assert moved.hotcue == 6
    with pytest.raises(CueError):
        col.move_cue(ONE, hotcue=6, to_hotcue=1)
    renamed = col.rename_cue(ONE, "Intro", hotcue=1)
    assert renamed.name == "Intro"
    deleted = col.delete_cue(ONE, index=2)
    assert deleted.hotcue == 6
    assert [c.hotcue for c in col.cues(ONE)] == [None, 1]
    with pytest.raises(CueError):
        col.delete_cue(ONE, hotcue=7)
    with pytest.raises(CueError):
        col.delete_cue(ONE, hotcue=1, index=1)
    with pytest.raises(CueError):
        col.move_cue(ONE, index=0, start_ms=5)
    with pytest.raises(CueError):
        col.move_cue(ONE, hotcue=1)


# ---------------------------------------------------------------------------
# Beat grid
# ---------------------------------------------------------------------------


def test_grid_and_bar_math(col: Collection) -> None:
    assert col.grid(ONE) == (100.0, 120.0, False)
    assert col.grid(TWO) is None
    assert col.bar_to_ms(ONE, 2) == pytest.approx(2100)
    assert col.bar_to_ms(ONE, 1, 3) == pytest.approx(1100)
    assert col.ms_to_bar(ONE, 1100) == (1, pytest.approx(3.0))
    assert col.ms_to_bar(ONE, 0) == (0, pytest.approx(4.8))
    for bar in (1, 7, 33):
        assert col.ms_to_bar(ONE, col.bar_to_ms(ONE, bar, 2.5)) == (bar, pytest.approx(2.5))
    with pytest.raises(GridError):
        col.bar_to_ms(TWO, 1)


def test_ms_to_bar_carries_float_noise_to_the_next_bar(col: Collection) -> None:
    # Seen with Traktor's demo track (grid at 72.832666 ms, 135 BPM): a cue set on
    # bar 9 read back as bar 8, beat 4.999999999 (shown as "bar 8, beat 5").
    col.set_grid(ONE, anchor_ms=72.832666, bpm=135.0)
    for bar in (2, 9, 17, 65, 129):
        got_bar, got_beat = col.ms_to_bar(ONE, col.bar_to_ms(ONE, bar))
        assert (got_bar, round(got_beat, 3)) == (bar, 1.0)


def test_set_grid_existing(col: Collection) -> None:
    grid = col.set_grid(ONE, anchor_ms=150, bpm=124, lock=True)
    assert grid == (150.0, 124.0, True)
    text = entry_text(col, ONE)
    assert (f'<ENTRY MODIFIED_DATE="{FIXED_DATE}" MODIFIED_TIME="{FIXED_SECONDS}" LOCK="1" '
            'LOCK_MODIFICATION_TIME="2026-03-04T05:06:07" AUDIO_ID="AAAA"') in text
    assert '<GRID BPM="124.000000">' in text and '<TEMPO BPM="124.000000"' in text
    assert col.set_grid(ONE, lock=False).locked is False


def test_set_grid_creates_marker(col: Collection) -> None:
    with pytest.raises(GridError):
        col.set_grid(TWO, bpm=128)
    grid = col.set_grid(TWO, anchor_ms=50)
    assert grid == (50.0, 128.0, False)
    assert ('<CUE_V2 NAME="Beat Marker" DISPL_ORDER="0" TYPE="4" START="50.000000" LEN="0.000000" '
            'REPEATS="-1" HOTCUE="-1"><GRID BPM="128.000000"></GRID>\n</CUE_V2>\n</ENTRY>') in entry_text(col, TWO)
    with pytest.raises(GridError):
        col.set_grid(TWO, bpm=0)


def test_house_cues(col: Collection) -> None:
    cues = col.house_cues(ONE, drop_bar=33, loop_bar=41)
    by_hotcue = {c.hotcue: c for c in col.cues(ONE) if c.hotcue}
    assert [c.hotcue for c in cues] == [1, 2, 3, 4, 5]
    assert by_hotcue[1].start_ms == pytest.approx(100)
    assert by_hotcue[2].start_ms == pytest.approx(100 + 16 * 2000)
    assert by_hotcue[3].start_ms == pytest.approx(100 + 24 * 2000)
    assert by_hotcue[4].start_ms == pytest.approx(100 + 32 * 2000)
    assert by_hotcue[5].kind is CueType.LOOP
    assert by_hotcue[5].start_ms == pytest.approx(100 + 40 * 2000)
    assert by_hotcue[5].length_ms == pytest.approx(16000)
    assert by_hotcue[4].name == "Drop"
    assert len([c for c in col.cues(ONE) if c.hotcue == 2]) == 1


def test_house_cues_validation(col: Collection) -> None:
    with pytest.raises(CueError):
        col.house_cues(ONE, drop_bar=16, loop_bar=20)
    with pytest.raises(CueError):
        col.house_cues(ONE, drop_bar=33, loop_bar=145)
    with pytest.raises(GridError):
        col.house_cues(TWO, drop_bar=33, loop_bar=41)


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------


def test_set_metadata(col: Collection) -> None:
    col.set_metadata(ONE, genre="Deep & House", rating=4, comment=None, color=3)
    track = col.track(ONE)
    assert track.genre == "Deep & House" and track.ranking == 204 and track.comment is None
    text = entry_text(col, ONE)
    assert '<INFO BITRATE="320000" GENRE="Deep &amp; House" PLAYTIME="300"' in text
    col.set_metadata(TWO, album="Album Z", track_number=7, title="New Title", musical_key=21)
    two = entry_text(col, TWO)
    assert '<LOCATION DIR="/:Music/:Techno/:" FILE="two.flac" VOLUME="X:" VOLUMEID="0000abcd"></LOCATION>\n' \
           '<ALBUM TRACK="7" TITLE="Album Z"></ALBUM>\n' in two
    assert '<MUSICAL_KEY VALUE="21"></MUSICAL_KEY>\n</ENTRY>' in two
    assert col.track(TWO).title == "New Title"


def test_set_metadata_no_change_keeps_bytes(col: Collection) -> None:
    col.set_metadata(ONE, title="Track One")
    assert col.to_string() == SYNTHETIC


@pytest.mark.parametrize(
    "fields",
    [{"bpm": 120}, {"ranking": 300}, {"rating": 6}, {"color": "red"}, {"release_date": "2024-01-01"},
     {"musical_key": True}],
)
def test_set_metadata_validation(col: Collection, fields: dict) -> None:
    with pytest.raises(MetadataError):
        col.set_metadata(ONE, **fields)


# ---------------------------------------------------------------------------
# Playlists
# ---------------------------------------------------------------------------


def test_playlist_tree(col: Collection) -> None:
    root = col.playlists()
    assert [n.name for n in root.children] == ["Sets", "Empty"]
    warmup = col.playlist("Sets/Warmup")
    assert warmup.kind == "playlist" and warmup.track_keys == [ONE, GHOST]
    assert warmup.uuid == "0123456789abcdef0123456789abcdef"
    assert root.to_dict()["children"][0]["children"][0]["entries"] == 2
    with pytest.raises(PlaylistError):
        col.playlist("Sets/Nope")


def test_create_playlist_and_folders(col: Collection) -> None:
    node = col.create_playlist("Sets/Peak")
    assert re.fullmatch(r"[0-9a-f]{32}", node.uuid or "")
    text = col.to_string()
    assert '<SUBNODES COUNT="2"><NODE TYPE="PLAYLIST" NAME="Warmup">' in text
    assert (f'<NODE TYPE="PLAYLIST" NAME="Peak"><PLAYLIST ENTRIES="0" TYPE="LIST" UUID="{node.uuid}">'
            '</PLAYLIST>\n</NODE>\n</SUBNODES>\n</NODE>\n<NODE TYPE="PLAYLIST" NAME="Empty">') in text
    col.create_playlist(["New", "Deep", "List"])
    assert col.playlist("New").kind == "folder" and col.playlist("New/Deep/List").kind == "playlist"
    assert '<SUBNODES COUNT="3">' in col.to_string()
    col.create_folder("Archive")
    assert '<NODE TYPE="FOLDER" NAME="Archive"><SUBNODES COUNT="0"></SUBNODES>\n</NODE>\n' in col.to_string()
    assert col.create_playlist("Sets/Peak", exist_ok=True).uuid == node.uuid
    with pytest.raises(PlaylistError):
        col.create_playlist("Sets/Peak")
    with pytest.raises(PlaylistError):
        col.create_playlist("Sets/Peak", folder=True, exist_ok=True)
    with pytest.raises(PlaylistError):
        col.create_playlist("Empty/Inside")
    with pytest.raises(PlaylistError):
        col.create_playlist("")


def test_rename_and_delete_playlist(col: Collection) -> None:
    col.rename_playlist("Sets/Warmup", "Opening")
    assert col.playlist("Sets/Opening").track_keys == [ONE, GHOST]
    with pytest.raises(PlaylistError):
        col.rename_playlist("Empty", "Sets")
    with pytest.raises(PlaylistError):
        col.rename_playlist("Empty", "a/b")
    col.delete_playlist("Sets")
    assert [n.name for n in col.playlists().children] == ["Empty"]
    assert '<NODE TYPE="FOLDER" NAME="$ROOT"><SUBNODES COUNT="1">' in col.to_string()
    with pytest.raises(PlaylistError):
        col.delete_playlist("")


def test_add_and_remove_tracks(col: Collection) -> None:
    assert col.add_tracks("Sets/Warmup", [TWO, ONE]) == 1
    assert col.playlist("Sets/Warmup").track_keys == [ONE, GHOST, TWO]
    assert '<PLAYLIST ENTRIES="3" TYPE="LIST"' in col.to_string()
    assert col.add_tracks("Empty", [col.track(TWO)]) == 1
    assert ('<PLAYLIST ENTRIES="1" TYPE="LIST" UUID="fedcba9876543210fedcba9876543210">'
            f'<ENTRY><PRIMARYKEY TYPE="TRACK" KEY="{TWO}"></PRIMARYKEY>\n</ENTRY>\n</PLAYLIST>') in col.to_string()
    assert col.add_tracks("Empty", [TWO], allow_duplicates=True) == 1
    assert col.remove_tracks("Empty", [TWO]) == 2
    assert '<PLAYLIST ENTRIES="0" TYPE="LIST" UUID="fedcba9876543210fedcba9876543210"></PLAYLIST>' \
        in col.to_string()
    assert col.remove_tracks("Sets/Warmup", [GHOST]) == 1
    with pytest.raises(TrackNotFoundError):
        col.add_tracks("Empty", ["X:/:nope.mp3"])
    with pytest.raises(PlaylistError):
        col.add_tracks("Sets", [ONE])


# ---------------------------------------------------------------------------
# Relocation
# ---------------------------------------------------------------------------


def test_relocate_prefix(col: Collection, no_volume_api: None) -> None:
    preview = col.relocate("x:\\music", "Z:/Library", dry_run=True)
    assert (preview.tracks, preview.playlist_entries, preview.cells) == (2, 1, 1)
    assert col.to_string() == SYNTHETIC
    result = col.relocate("x:\\music", "Z:/Library")
    assert result.changes[0] == ("X:/Music/House/one.mp3", "Z:/Library/House/one.mp3")
    new_one = "Z:/:Library/:House/:one.mp3"
    text = col.to_string()
    assert '<LOCATION DIR="/:Library/:House/:" FILE="one.mp3" VOLUME="Z:"></LOCATION>' in text
    assert f'KEY="{new_one}"' in text and f'KEY="{GHOST}"' in text
    assert 'DIR="/:Library/:House/:" FILE="gone.wav" VOLUME="Z:"' in text
    assert col.track(new_one).modified == (FIXED_DATE, int(FIXED_SECONDS))
    with pytest.raises(TrackNotFoundError):
        col.track(ONE)


def test_relocate_reuses_known_volume_id(col: Collection, no_volume_api: None) -> None:
    col.relocate("X:/Music/Techno", "Y:/Techno")
    assert 'FILE="two.flac" VOLUME="Y:" VOLUMEID="1111beef"' in col.to_string()


def test_relocate_respects_path_boundaries(col: Collection) -> None:
    assert col.relocate("X:/Mus", "X:/Other", dry_run=True).tracks == 0


def test_relocate_roundtrip_is_identical(col: Collection) -> None:
    col.relocate("X:/Music", "X:/Moved", touch=False)
    assert col.to_string() != SYNTHETIC
    col.relocate("X:/Moved", "X:/Music", touch=False)
    assert col.to_string() == SYNTHETIC


def test_relocate_conflicts(col: Collection, no_volume_api: None) -> None:
    with pytest.raises(RelocateError):
        col.relocate("X:/Music/House", "Y:/Backup")
    with pytest.raises(RelocateError):
        col.relocate("", "Y:/Backup")
    assert col.to_string() == SYNTHETIC


def test_relocate_track(col: Collection) -> None:
    result = col.relocate_track(ONE, "X:\\Music\\Moved\\one.mp3")
    assert (result.tracks, result.playlist_entries, result.cells) == (1, 1, 0)
    assert col.playlist("Sets/Warmup").track_keys[0] == "X:/:Music/:Moved/:one.mp3"
    with pytest.raises(RelocateError):
        col.relocate_track(TWO, "Y:/Backup/one.mp3")


# ---------------------------------------------------------------------------
# Remix sets and audit
# ---------------------------------------------------------------------------


def test_remix_sets(col: Collection) -> None:
    (remix,) = col.remix_sets()
    assert remix.title == "Set A"
    assert [(c.slot, c.index, c.name) for c in remix.cells] == [(0, 0, "Kick"), (0, 1, "Gone")]
    assert remix.cells[1].path == "X:/Music/House/gone.wav"


def test_audit(col: Collection) -> None:
    existing = {"X:/Music/House/one.mp3", "X:/Samples/kick.wav"}
    report = col.audit(path_exists=existing.__contains__)
    assert report.no_grid == [TWO]
    assert report.no_hotcues == [TWO, COPY]
    assert [(o.track_key, o.hotcue, o.offset_ms) for o in report.off_beat_cues] == [(ONE, 2, pytest.approx(1000))]
    assert report.missing_files == [TWO, COPY]
    assert report.duplicate_locations == []
    assert report.duplicate_audio_ids == [[ONE, COPY]]
    assert report.duplicate_titles == [[ONE, COPY]]
    assert [c.name for c in report.missing_remix_cells] == ["Gone"]
    assert report.orphan_playlist_entries == [("Sets/Warmup", GHOST)]
    assert report.counts()["off_beat_cues"] == 1
    assert report.to_dict()["orphan_playlist_entries"] == [["Sets/Warmup", GHOST]]


def test_audit_tolerance_and_samples(col: Collection) -> None:
    col.move_cue(ONE, hotcue=2, start_ms=2105)
    assert col.audit(check_files=False).off_beat_cues == []
    assert len(col.audit(check_files=False, tolerance_ms=1).off_beat_cues) == 1
    assert KICK in col.audit(check_files=False, include_samples=True).no_grid


def test_audit_duplicate_locations() -> None:
    first = SYNTHETIC.index("<ENTRY ")
    end = SYNTHETIC.index("</ENTRY>\n") + len("</ENTRY>\n")
    doubled = SYNTHETIC[:end] + SYNTHETIC[first:end] + SYNTHETIC[end:]
    collection = Collection.from_string(doubled)
    assert collection.audit(check_files=False).duplicate_locations == [[ONE, ONE]]


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------


@pytest.fixture
def nml_file(tmp_path: Path) -> Path:
    path = tmp_path / "collection.nml"
    path.write_bytes(SYNTHETIC.encode("utf-8"))
    return path


def md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def test_save_with_backup(nml_file: Path, tmp_path: Path, not_running: None) -> None:
    original = md5(nml_file)
    collection = Collection.load(nml_file, clock=lambda: FIXED_NOW)
    collection.set_cue(ONE, start_ms=2100, hotcue=3)
    result = collection.save(backup_dir=tmp_path / "bk")
    assert result.backup_path == tmp_path / "bk" / "collection_20260304-050607.nml"
    assert result.backup_md5 == original == md5(result.backup_path)
    assert result.md5 == md5(nml_file) != original
    assert Collection.load(nml_file).to_string() == collection.to_string()
    assert not list(tmp_path.glob(".traktor-mcp-*"))
    second = collection.save(backup_dir=tmp_path / "bk")
    assert second.backup_path is not None and second.backup_path.name == "collection_20260304-050607_1.nml"


def test_backup_name_is_reserved_exclusively(nml_file: Path, tmp_path: Path, not_running: None,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """Even if a check by name misses a copy made at the same moment, it is not overwritten."""
    folder = tmp_path / "bk"
    folder.mkdir()
    taken = folder / "collection_20260304-050607.nml"
    taken.write_bytes(b"copy of another process")
    real_exists = nml.Path.exists
    monkeypatch.setattr(nml.Path, "exists",  # a stale check: the copy is not seen yet
                        lambda self, *a, **kw: False if self.parent == folder
                        else real_exists(self, *a, **kw))
    collection = Collection.load(nml_file, clock=lambda: FIXED_NOW)
    collection.set_cue(ONE, start_ms=2100, hotcue=3)
    result = collection.save(backup_dir=folder)
    assert result.backup_path == folder / "collection_20260304-050607_1.nml"
    assert taken.read_bytes() == b"copy of another process"


def test_save_default_backup_dir(nml_file: Path, not_running: None) -> None:
    result = Collection.load(nml_file).save()
    assert result.backup_path is not None
    assert result.backup_path.parent == nml_file.parent / "Backup" / "traktor-mcp"
    assert result.md5 == md5(nml_file)


def test_save_refuses_when_traktor_runs(nml_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nml, "is_traktor_running", lambda: True)
    collection = Collection.load(nml_file)
    collection.set_metadata(ONE, genre="X")
    with pytest.raises(TraktorRunningError):
        collection.save()
    assert nml_file.read_text(encoding="utf-8") == SYNTHETIC


def test_save_detects_external_change(nml_file: Path, not_running: None) -> None:
    collection = Collection.load(nml_file)
    nml_file.write_bytes(SYNTHETIC.replace("Track Two", "Changed").encode("utf-8"))
    with pytest.raises(ConcurrentModificationError):
        collection.save()
    collection.save(force=True)
    assert nml_file.read_text(encoding="utf-8") == SYNTHETIC


def test_save_new_path_and_errors(tmp_path: Path, not_running: None) -> None:
    collection = Collection.from_string(SYNTHETIC)
    with pytest.raises(NmlError):
        collection.save()
    result = collection.save(tmp_path / "out.nml")
    assert result.backup_path is None and collection.path == tmp_path / "out.nml"


def test_save_backup_mismatch(nml_file: Path, tmp_path: Path, not_running: None,
                              monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nml.shutil, "copy2", lambda src, dst: Path(dst).write_bytes(b"broken"))
    with pytest.raises(BackupError):
        Collection.load(nml_file).save(backup_dir=tmp_path / "bk")
    assert nml_file.read_text(encoding="utf-8") == SYNTHETIC
    assert not list((tmp_path / "bk").iterdir()), "a bad or reserved copy stayed behind"


# ---------------------------------------------------------------------------
# process.is_traktor_running
# ---------------------------------------------------------------------------


def fake_tasklist(stdout: bytes):
    def run(*args, **kwargs):
        return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr=b"")
    return run


def test_is_traktor_running_outside_windows_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_ps(*args, **kwargs):
        raise FileNotFoundError("ps")

    monkeypatch.setattr(process.sys, "platform", "linux")
    monkeypatch.setattr(process.subprocess, "run", no_ps)
    with pytest.raises(process.ProcessCheckError):
        process.is_traktor_running()


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        (b'"System","4","Services","0","1 K"\r\n"Traktor Pro 4.exe","99","Console","1","9 K"\r\n', True),
        (b'"Traktor.exe","99","Console","1","9 K"\r\n', True),
        (b'"System","4","Services","0","1 K"\r\n"TraktorHelper.exe","5","Console","1","9 K"\r\n', False),
        (b'"System","4","Services","0","1 K"\r\n"Traktor Pro 4.1.exe","99","Console","1","9 K"\r\n', True),
        (b'"Traktor Pro 4 Beta.exe","99","Console","1","9 K"\r\n', True),
        (b'"System","4","Services","0","1 K"\r\n"traktor-mcp.exe","7","Console","1","9 K"\r\n', False),
    ],
)
def test_is_traktor_running_windows(monkeypatch: pytest.MonkeyPatch, stdout: bytes, expected: bool) -> None:
    monkeypatch.setattr(process.sys, "platform", "win32")
    monkeypatch.setattr(process.subprocess, "run", fake_tasklist(stdout))
    assert process.is_traktor_running() is expected


def test_is_traktor_running_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args, **kwargs):
        raise OSError("no tasklist")

    monkeypatch.setattr(process.sys, "platform", "win32")
    monkeypatch.setattr(process.subprocess, "run", broken)
    with pytest.raises(process.ProcessCheckError):
        process.is_traktor_running()


# ---------------------------------------------------------------------------
# Real collection copy (skipped unless TRAKTOR_MCP_REAL_DIR is set)
# ---------------------------------------------------------------------------


@pytest.fixture
def real_nml() -> Path:
    base = os.environ.get("TRAKTOR_MCP_REAL_DIR")
    if not base:
        pytest.skip("TRAKTOR_MCP_REAL_DIR is not set")
    path = Path(base) / "collection.nml"
    if not path.is_file():
        pytest.skip("no collection.nml in TRAKTOR_MCP_REAL_DIR")
    return path


@pytest.fixture
def real_tmp(real_nml: Path, tmp_path: Path) -> Path:
    # Never inside TRAKTOR_MCP_REAL_DIR: that reference copy stays read-only.
    directory = tmp_path / f"nml-{uuid.uuid4().hex[:8]}"
    directory.mkdir(parents=True)
    return directory


def test_real_roundtrip_md5(real_nml: Path) -> None:
    same = hashlib.md5(Collection.load(real_nml).to_bytes()).hexdigest() == md5(real_nml)
    assert same, "load + serialize changed the real collection"


def test_real_save_unchanged_md5(real_nml: Path, real_tmp: Path, not_running: None) -> None:
    copy = real_tmp / "collection.nml"
    shutil.copy2(real_nml, copy)
    result = Collection.load(copy).save(backup_dir=real_tmp / "bk")
    ok = (md5(copy) == md5(real_nml) == result.md5 == result.backup_md5)
    assert ok, "save without changes is not byte-identical"


def test_real_set_cue_touches_only_that_entry(real_nml: Path) -> None:
    collection = Collection.load(real_nml, clock=lambda: FIXED_NOW)
    original = collection.to_string()
    candidates = [
        t for t in collection.tracks()
        if collection.grid(t) and (t.playtime_s or 0) > 60 and all(c.hotcue != 8 for c in t.cues)
    ]
    assert candidates, "no suitable track in the real collection"
    track = candidates[0]
    before: list[str] = []
    track.element.write(before)
    collection.set_cue(track, bar=2, hotcue=8, name="test")
    after: list[str] = []
    track.element.write(after)
    only_entry = original.replace("".join(before), "".join(after), 1) == collection.to_string()
    removed, added = changed_lines(original, collection.to_string())
    assert only_entry, "changes leaked outside the edited entry"
    assert len(removed) <= 2 and len(added) == len(removed) + 1


def test_real_relocate_roundtrip(real_nml: Path) -> None:
    collection = Collection.load(real_nml)
    original = collection.to_string()
    first = collection.tracks()[0].path
    volume, rest = first[:2], first[2:].strip("/").split("/")
    assert len(rest) > 1, "first track is not inside a folder"
    prefix = f"{volume}/{rest[0]}"
    moved = collection.relocate(prefix, prefix + "_relocated_test", touch=False)
    assert moved.tracks > 0
    removed, added = changed_lines(original, collection.to_string())
    assert len(removed) == len(added) >= moved.tracks
    collection.relocate(prefix + "_relocated_test", prefix, touch=False)
    same = collection.to_string() == original
    assert same, "relocating back did not restore the original collection"



# ---------------------------------------------------------------------------
# Review regressions
# ---------------------------------------------------------------------------

SECOND_MARKER = (
    '<CUE_V2 NAME="AutoGrid" DISPL_ORDER="0" TYPE="4" START="{start}" LEN="0.000000" '
    'REPEATS="-1" HOTCUE="-1"><GRID BPM="{bpm}"></GRID>\n</CUE_V2>\n'
)


def with_second_marker(start: str, bpm: str = "125.000000") -> Collection:
    anchor = '<CUE_V2 NAME="n.n." DISPL_ORDER="0" TYPE="0" START="100.000000"'
    text = SYNTHETIC.replace(anchor, SECOND_MARKER.format(start=start, bpm=bpm) + anchor, 1)
    return Collection.from_string(text, clock=lambda: FIXED_NOW)


def test_bar_math_with_two_grid_markers() -> None:
    # Section 1: 120 BPM from 100 ms (2000 ms bars); section 2: 125 BPM (1920 ms bars).
    collection = with_second_marker("16100.000000")
    assert collection.bar_to_ms(ONE, 8) == pytest.approx(14100)
    assert collection.bar_to_ms(ONE, 9) == pytest.approx(16100)
    assert collection.bar_to_ms(ONE, 10) == pytest.approx(18020)
    assert collection.bar_to_ms(ONE, 10, beat=2) == pytest.approx(18500)
    assert collection.ms_to_bar(ONE, 18020) == (10, pytest.approx(1.0))
    assert collection.ms_to_bar(ONE, 15100) == (8, pytest.approx(3.0))
    loop = collection.set_cue(ONE, "loop", bar=10, length_beats=4)
    assert loop.length_ms == pytest.approx(1920)
    cues = collection.house_cues(ONE, drop_bar=17, loop_bar=10, loop_bars=2)
    assert cues[3].start_ms == pytest.approx(16100 + 8 * 1920)
    assert cues[4].length_ms == pytest.approx(2 * 1920)


def test_bar_math_with_off_grid_second_marker() -> None:
    # The second marker is half a bar after a downbeat: bar 10 starts on it.
    collection = with_second_marker("17100.000000", "120.000000")
    assert collection.bar_to_ms(ONE, 9) == pytest.approx(16100)
    assert collection.bar_to_ms(ONE, 10) == pytest.approx(17100)
    assert collection.ms_to_bar(ONE, 16600) == (9, pytest.approx(2.0))
    assert collection.audit(check_files=False).off_beat_cues[0].offset_ms == pytest.approx(1000)


def test_bar_math_marker_without_bpm_uses_track_bpm() -> None:
    collection = with_second_marker("16100.000000", "0.000000")
    assert collection.bar_to_ms(ONE, 10) == pytest.approx(18100)


def test_set_grid_anchor_cannot_pass_the_next_marker() -> None:
    collection = with_second_marker("16100.000000")
    with pytest.raises(GridError):
        collection.set_grid(ONE, anchor_ms=20000)
    collection.set_grid(ONE, anchor_ms=200)
    assert collection.grid(ONE).anchor_ms == 200


def test_relocate_case_insensitive_with_length_changing_casefold() -> None:
    text = SYNTHETIC.replace('DIR="/:Music/:Techno/:"', 'DIR="/:Stra\u00dfe/:"', 1)
    collection = Collection.from_string(text)
    result = collection.relocate("x:/STRASSE", "X:/New")
    assert result.changes == (("X:/Stra\u00dfe/two.flac", "X:/New/two.flac"),)


def test_relocate_cells_only_with_invalid_target_raises_relocate_error(col: Collection) -> None:
    for dry_run in (True, False):
        with pytest.raises(RelocateError):
            col.relocate("X:/Music/House/gone.wav", "nowhere/gone.wav", dry_run=dry_run)
    assert col.to_string() == SYNTHETIC


def test_relocate_moves_remix_set_files(col: Collection, no_volume_api: None) -> None:
    result = col.relocate("X:/Sets", "Z:/Sets")
    assert result.sets == 1 and result.to_dict()["sets"] == 1
    assert '<LOCATION DIR="/:Sets/:" FILE="a.set" VOLUME="Z:"></LOCATION>' in col.to_string()


def test_relocate_unchanged_cells_are_not_counted(col: Collection) -> None:
    assert col.relocate("X:/Music", "X:/Music", dry_run=True).cells == 0


def test_cue_repeats_zero_is_kept() -> None:
    text = SYNTHETIC.replace('REPEATS="-1" HOTCUE="1"', 'REPEATS="0" HOTCUE="1"', 1)
    assert Collection.from_string(text).cues(ONE)[2].repeats == 0


def test_out_of_range_numeric_entity_does_not_crash() -> None:
    bad = "Bad &#x110000; &#99999999999999999999;"
    text = SYNTHETIC.replace('TITLE="Track Two"', f'TITLE="{bad}"', 1)
    collection = Collection.from_string(text)
    assert collection.track(TWO).title == bad
    assert collection.to_string() == text


@pytest.mark.parametrize("value", ["bad\x01char", "nul\x00", "lone\ud800surrogate", "\ufffe"])
def test_invalid_xml_characters_are_rejected(col: Collection, value: str) -> None:
    with pytest.raises(nml.InvalidCharacterError):
        col.set_metadata(ONE, title=value)
    with pytest.raises(ValueError):
        col.set_cue(ONE, start_ms=500, name=value)
    with pytest.raises(NmlError):
        col.create_playlist(value)
    assert col.to_string() == SYNTHETIC


def test_special_characters_roundtrip_through_save(nml_file: Path, not_running: None) -> None:
    collection = Collection.load(nml_file)
    value = "A & B <live> \"edit\" it's\ttab\nline \u00e9\u4e2d\U0001f3b5"
    collection.set_metadata(TWO, title=value, artist="&amp; literal")
    collection.save(backup_dir=nml_file.parent / "bk")
    reloaded = Collection.load(nml_file)
    assert reloaded.track(TWO).title == value
    assert reloaded.track(TWO).artist == "&amp; literal"
    assert 'ARTIST="&amp;amp; literal"' in nml_file.read_text(encoding="utf-8")


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_save_keeps_file_permissions(nml_file: Path, not_running: None) -> None:
    nml_file.chmod(0o644)
    Collection.load(nml_file).save(backup_dir=nml_file.parent / "bk")
    assert nml_file.stat().st_mode & 0o777 == 0o644


def test_save_propagates_process_check_error(
    nml_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> bool:
        raise process.ProcessCheckError("no process list")

    monkeypatch.setattr(nml, "is_traktor_running", broken)
    with pytest.raises(process.ProcessCheckError):
        Collection.load(nml_file).save()
    assert nml_file.read_text(encoding="utf-8") == SYNTHETIC
    assert not (nml_file.parent / "Backup").exists()


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        (b"/sbin/launchd\n/Applications/Native Instruments/Traktor Pro 4/Traktor Pro 4.app/"
         b"Contents/MacOS/Traktor Pro 4\n", True),
        (b"/sbin/launchd\n/usr/bin/TraktorHelper\n", False),
    ],
)
def test_is_traktor_running_posix(
    monkeypatch: pytest.MonkeyPatch, stdout: bytes, expected: bool
) -> None:
    monkeypatch.setattr(process.sys, "platform", "darwin")
    monkeypatch.setattr(process.subprocess, "run", fake_tasklist(stdout))
    assert process.is_traktor_running() is expected


def test_real_relocate_leaves_no_stale_references(real_nml: Path) -> None:
    collection = Collection.load(real_nml)
    folders = Counter(
        "/".join(t.path.split("/")[:2]) for t in collection.tracks() if t.path.count("/") > 1
    )
    assert folders, "no track inside a folder"
    prefix = folders.most_common(1)[0][0]
    keys_before = {t.key for t in collection.tracks()}
    linked_before = sum(
        1 for node in collection.playlists().walk() for key in node.track_keys if key in keys_before
    )
    result = collection.relocate(prefix, prefix + "_moved", touch=False)
    assert result.tracks > 0
    old = prefix.casefold() + "/"
    paths = [t.path for t in collection.tracks()]
    paths += [cell.path for remix in collection.remix_sets() for cell in remix.cells]
    assert not any(p.casefold().startswith(old) for p in paths), "stale track or cell path"
    keys_after = {t.key for t in collection.tracks()}
    playlist_keys = [k for node in collection.playlists().walk() for k in node.track_keys]
    assert sum(1 for k in playlist_keys if k in keys_after) == linked_before, "playlist link lost"
    old_key = Location(prefix[:2], encode_dir(prefix[2:] + "/"), "").key.casefold()
    assert not any(k.casefold().startswith(old_key) for k in playlist_keys), "stale playlist key"


def test_house_cues_is_all_or_nothing(col: Collection) -> None:
    # Bar 151 (the drop) is after the end of the track: nothing may change.
    with pytest.raises(CueError):
        col.house_cues(ONE, drop_bar=151, loop_bar=17)
    assert col.to_string() == SYNTHETIC


def test_set_cue_never_replaces_a_grid_marker_on_a_hotcue() -> None:
    grid_cue = 'TYPE="4" START="100.000000" LEN="0.000000" REPEATS="-1" HOTCUE='
    text = SYNTHETIC.replace(grid_cue + '"-1"', grid_cue + '"4"', 1)
    collection = Collection.from_string(text)
    with pytest.raises(CueError):
        collection.set_cue(ONE, start_ms=500, hotcue=5)
    with pytest.raises(CueError):
        collection.house_cues(ONE, drop_bar=17, loop_bar=17)
    assert collection.to_string() == text


def test_rating_rejects_bool(col: Collection) -> None:
    with pytest.raises(MetadataError):
        col.set_metadata(ONE, rating=True)


def test_nested_playlist_with_invalid_name_creates_nothing(col: Collection) -> None:
    with pytest.raises(NmlError):
        col.create_playlist("New Folder/bad\x01name")
    assert col.to_string() == SYNTHETIC


# ---------------------------------------------------------------------------
# Review round 3: numbers, saving, playlists, relocation, processes
# ---------------------------------------------------------------------------

NAN, INF = float("nan"), float("inf")


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.set_cue(ONE, start_ms=NAN),
        lambda c: c.set_cue(ONE, start_ms=INF),
        lambda c: c.set_cue(ONE, start_ms=True),
        lambda c: c.set_cue(ONE, bar=NAN),
        lambda c: c.set_cue(ONE, bar=2, beat=INF),
        lambda c: c.set_cue(ONE, "loop", start_ms=10, length_ms=NAN),
        lambda c: c.set_cue(ONE, "loop", start_ms=10, length_beats=INF),
        lambda c: c.move_cue(ONE, hotcue=1, start_ms=NAN),
        lambda c: c.set_grid(ONE, anchor_ms=NAN),
        lambda c: c.set_grid(ONE, bpm=INF),
        lambda c: c.set_grid(ONE, bpm=True),
        lambda c: c.bar_to_ms(ONE, NAN),
        lambda c: c.ms_to_bar(ONE, -INF),
        lambda c: c.bar_to_ms(ONE, 2, beats_per_bar=0),
        lambda c: c.ms_to_bar(ONE, 100, beats_per_bar=-4),
    ],
)
def test_non_finite_numbers_are_rejected(col: Collection, call) -> None:
    with pytest.raises((CueError, GridError)):
        call(col)
    assert col.to_string() == SYNTHETIC
    assert "nan" not in col.to_string().casefold()


def test_set_cue_loop_must_end_before_the_track_ends(col: Collection) -> None:
    with pytest.raises(CueError):
        col.set_cue(ONE, "loop", start_ms=299_000, length_ms=2000)
    assert col.to_string() == SYNTHETIC
    assert col.set_cue(ONE, "loop", start_ms=298_000, length_ms=2000).length_ms == 2000


def test_move_cue_validates_everything_before_changing(col: Collection) -> None:
    with pytest.raises(CueError):
        col.move_cue(ONE, hotcue=1, start_ms=500, to_hotcue=2)  # hot cue 2 is taken
    with pytest.raises(CueError):
        col.move_cue(ONE, hotcue=1, start_ms=500, to_hotcue=9)
    assert col.to_string() == SYNTHETIC


def test_set_grid_without_changes_is_a_no_op(col: Collection) -> None:
    assert col.set_grid(ONE) == (100.0, 120.0, False)
    assert col.set_grid(ONE, anchor_ms=100, bpm=120, lock=False) == (100.0, 120.0, False)
    assert col.to_string() == SYNTHETIC
    with pytest.raises(GridError):
        col.set_grid(TWO)  # no grid and nothing to create one with
    assert col.to_string() == SYNTHETIC


def test_track_lookup_ignores_case_in_windows_paths(col: Collection) -> None:
    one = col.track(ONE)
    assert col.track("x:/music/house/ONE.mp3") == one
    assert col.track("x:\\Music\\House\\one.mp3") == one
    assert col.track("x:/:music/:house/:one.mp3") == one
    text = SYNTHETIC.replace('DIR="/:Backup/:" FILE="one.mp3" VOLUME="Y:"',
                             'DIR="/:MUSIC/:House/:" FILE="one.mp3" VOLUME="X:"')
    twins = Collection.from_string(text)
    assert twins.track(ONE).key == ONE  # an exact match still wins
    with pytest.raises(TrackNotFoundError):
        twins.track("x:/music/house/one.mp3")  # two tracks differ only in case


def test_create_playlist_exist_ok_checks_the_node_type() -> None:
    text = SYNTHETIC.replace('<NODE TYPE="PLAYLIST" NAME="Empty">', '<NODE TYPE="SMARTLIST" NAME="Empty">')
    collection = Collection.from_string(text)
    with pytest.raises(PlaylistError, match="smartlist"):
        collection.create_playlist("Empty", exist_ok=True)
    with pytest.raises(PlaylistError):
        collection.create_folder("Empty", exist_ok=True)
    assert collection.to_string() == text


def test_create_playlist_in_a_folder_without_subnodes() -> None:
    text = SYNTHETIC.replace('<NODE TYPE="PLAYLIST" NAME="Empty">',
                             '<NODE TYPE="FOLDER" NAME="Bare"></NODE>\n<NODE TYPE="PLAYLIST" NAME="Empty">')
    collection = Collection.from_string(text)
    assert collection.create_folder("Bare", exist_ok=True).kind == "folder"
    assert collection.to_string() == text
    node = collection.create_playlist("Bare/New")
    assert node.path == ("Bare", "New")
    assert ('<NODE TYPE="FOLDER" NAME="Bare"><SUBNODES COUNT="1"><NODE TYPE="PLAYLIST" NAME="New">'
            in collection.to_string())


def test_remove_tracks_by_path_also_for_orphans(col: Collection) -> None:
    assert col.remove_tracks("Sets/Warmup", ["X:\\Music\\Missing\\ghost.mp3"]) == 1
    assert col.remove_tracks("Sets/Warmup", ["x:/music/house/ONE.mp3"]) == 1
    assert col.playlist("Sets/Warmup").track_keys == []
    assert col.remove_tracks("Empty", ["X:/nowhere/none.mp3", "not a path"]) == 0


def test_relocate_updates_playlist_keys_of_remix_sets(no_volume_api: None) -> None:
    set_key = "X:/:Sets/:a.set"
    text = SYNTHETIC.replace(
        '<PLAYLIST ENTRIES="0" TYPE="LIST" UUID="fedcba9876543210fedcba9876543210"></PLAYLIST>',
        '<PLAYLIST ENTRIES="1" TYPE="LIST" UUID="fedcba9876543210fedcba9876543210">'
        f'<ENTRY><PRIMARYKEY TYPE="TRACK" KEY="{set_key}"></PRIMARYKEY>\n</ENTRY>\n</PLAYLIST>',
    )
    collection = Collection.from_string(text)
    result = collection.relocate("X:/Sets", "Z:/Sets")
    assert result.sets == 1 and result.playlist_entries == 1
    assert collection.playlist("Empty").track_keys == ["Z:/:Sets/:a.set"]


def test_relocate_looks_up_each_volume_once(col: Collection, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(nml, "_windows_volume_id", lambda volume: calls.append(volume) or "0000beef")
    result = col.relocate("X:", "Z:")
    assert result.tracks == 3 and result.sets == 1
    assert calls == ["Z:"]


def test_save_rechecks_traktor_just_before_replacing(nml_file: Path, tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter([False, True])  # Traktor starts while the collection is being saved
    monkeypatch.setattr(nml, "is_traktor_running", lambda: next(answers))
    collection = Collection.load(nml_file)
    collection.set_metadata(ONE, genre="X")
    with pytest.raises(TraktorRunningError):
        collection.save(backup_dir=tmp_path / "bk")
    assert nml_file.read_text(encoding="utf-8") == SYNTHETIC
    assert not list(nml_file.parent.glob(".traktor-mcp-*"))


@pytest.mark.parametrize("force", [False, True])
def test_save_refuses_if_the_file_changes_during_the_save(nml_file: Path, tmp_path: Path,
                                                          monkeypatch: pytest.MonkeyPatch,
                                                          force: bool) -> None:
    traktor_text = SYNTHETIC.replace("Track Two", "Saved by Traktor")
    calls = []

    def traktor_writes_on_second_check() -> bool:
        calls.append(1)
        if len(calls) == 2:
            nml_file.write_bytes(traktor_text.encode("utf-8"))
        return False

    monkeypatch.setattr(nml, "is_traktor_running", traktor_writes_on_second_check)
    collection = Collection.load(nml_file)
    collection.set_metadata(ONE, genre="X")
    with pytest.raises(ConcurrentModificationError):
        collection.save(backup_dir=tmp_path / "bk", force=force)
    assert nml_file.read_text(encoding="utf-8") == traktor_text
    assert not list(nml_file.parent.glob(".traktor-mcp-*"))


def test_save_retries_when_windows_reports_the_file_busy(nml_file: Path, tmp_path: Path,
                                                         not_running: None,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    real_replace, failures = os.replace, []

    def busy_twice(source, target):
        if len(failures) < 2:
            failures.append(target)
            raise PermissionError(13, "in use", str(target))
        real_replace(source, target)

    monkeypatch.setattr(nml.sys, "platform", "win32")
    monkeypatch.setattr(nml.os, "replace", busy_twice)
    monkeypatch.setattr(nml.time, "sleep", lambda seconds: None)
    collection = Collection.load(nml_file)
    collection.set_metadata(ONE, genre="X")
    result = collection.save(backup_dir=tmp_path / "bk")
    assert len(failures) == 2 and result.md5 == md5(nml_file)


def test_save_rechecks_traktor_before_each_replace_retry(nml_file: Path, tmp_path: Path,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    # A busy file may be Traktor opening it at launch: the retry must not write.
    real_replace, running = os.replace, [False]

    def busy_then_traktor_starts(source, target):
        if Path(target) == nml_file and not running[0]:
            running[0] = True
            raise PermissionError(13, "in use", str(target))
        real_replace(source, target)

    monkeypatch.setattr(nml, "is_traktor_running", lambda: running[0])
    monkeypatch.setattr(nml.sys, "platform", "win32")
    monkeypatch.setattr(nml.os, "replace", busy_then_traktor_starts)
    monkeypatch.setattr(nml.time, "sleep", lambda seconds: None)
    collection = Collection.load(nml_file)
    collection.set_metadata(ONE, genre="X")
    with pytest.raises(TraktorRunningError):
        collection.save(backup_dir=tmp_path / "bk")
    assert nml_file.read_text(encoding="utf-8") == SYNTHETIC
    assert not list(nml_file.parent.glob(".traktor-mcp-*"))


def test_save_refuses_a_change_made_just_before_the_backup(nml_file: Path, tmp_path: Path,
                                                           not_running: None,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    external = SYNTHETIC.replace("Track Two", "Saved by the sync")
    real_backup = Collection._backup

    def rewritten_then_backed_up(self, target, backup_dir):
        target.write_bytes(external.encode("utf-8"))
        return real_backup(self, target, backup_dir)

    monkeypatch.setattr(Collection, "_backup", rewritten_then_backed_up)
    collection = Collection.load(nml_file)
    collection.set_metadata(ONE, genre="X")
    with pytest.raises(ConcurrentModificationError):
        collection.save(backup_dir=tmp_path / "bk")
    assert nml_file.read_text(encoding="utf-8") == external
    [backup] = list((tmp_path / "bk").iterdir())
    assert backup.read_text(encoding="utf-8") == external


def test_atomic_write_cleanup_failure_keeps_the_original_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom() -> None:
        raise ValueError("original problem")

    def cannot_unlink(path):
        raise PermissionError(13, "in use", str(path))

    target = tmp_path / "collection.nml"
    monkeypatch.setattr(nml.os, "unlink", cannot_unlink)
    with pytest.raises(ValueError, match="original problem"):
        Collection._atomic_write(target, b"data", before_replace=boom)
    assert not target.exists()


def test_save_creates_a_missing_parent_folder(tmp_path: Path, not_running: None) -> None:
    target = tmp_path / "new" / "folder" / "collection.nml"
    result = Collection.from_string(SYNTHETIC).save(target)
    assert result.md5 == md5(target)


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_empty_process_list_fails_closed(monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    monkeypatch.setattr(process.sys, "platform", platform)
    monkeypatch.setattr(process.subprocess, "run", fake_tasklist(b"\r\n"))
    with pytest.raises(process.ProcessCheckError):
        process.is_traktor_running()


@pytest.mark.parametrize(
    ("exe", "platform", "stdout"),
    [
        (r"D:\Apps\DJ\MyTraktor.exe", "win32", b'"System","4","S","0","1 K"\r\n"mytraktor.exe","9","C","1","9 K"\r\n'),
        ("/Applications/DJ/MyTraktor.app", "darwin", b"/sbin/launchd\n/Applications/DJ/MyTraktor.app/"
                                                     b"Contents/MacOS/MyTraktor\n"),
    ],
)
def test_configured_executable_counts_as_traktor(monkeypatch: pytest.MonkeyPatch, exe: str,
                                                 platform: str, stdout: bytes) -> None:
    monkeypatch.setattr(process.sys, "platform", platform)
    monkeypatch.setattr(process.subprocess, "run", fake_tasklist(stdout))
    monkeypatch.delenv("TRAKTOR_MCP_EXE", raising=False)
    assert process.is_traktor_running() is False
    monkeypatch.setenv("TRAKTOR_MCP_EXE", exe)
    assert process.is_traktor_running() is True
