"""Read and edit Traktor Pro ``collection.nml`` files without losing data.

The collection is parsed with a small lossless tokenizer instead of a general
XML library. Every element keeps the exact text of its start and end tags, and
all text between tags is kept verbatim, so loading and saving an unchanged
collection reproduces the original file byte for byte. Only the elements that
are edited are re-serialized, following the conventions Traktor itself uses
(double-quoted attributes, explicit end tags, a line feed after every end
tag, apostrophes left unescaped).

Conventions used by this module (checked against Traktor Pro 4.1.1 files):

* A track is identified by its *key*: ``VOLUME + DIR + FILE`` of its
  ``LOCATION``, e.g. ``"D:/:Music/:House/:track.mp3"``. Playlists refer to
  tracks with the same string in ``PRIMARYKEY KEY``.
* ``DIR`` encodes path separators as ``/:`` (``"/:Music/:House/:"``).
* Cue positions (``START``, ``LEN``) are milliseconds.
* Hot cues are numbered 1..8 in this API, as in the Traktor user interface.
  The file stores them as ``HOTCUE`` 0..7, and -1 for cues not on a hot cue.
* ``MODIFIED_DATE`` is ``YYYY/M/D`` (no zero padding) and ``MODIFIED_TIME``
  is the number of seconds since midnight (local time).
* Grid markers are ``CUE_V2`` of ``TYPE`` 4; their ``GRID`` child holds the
  BPM. The first marker is beat 1 of bar 1. Every later marker starts a new
  tempo section on a downbeat; bars are numbered continuously, so a section
  holds the downbeats from its marker up to the next marker.
* ``ENTRY LOCK="1"`` marks a locked track (beat grid and analysis locked).
"""

from __future__ import annotations

import ctypes
import hashlib
import logging
import math
import numbers
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, NamedTuple, Sequence, Union

from .process import TraktorRunningError, is_traktor_running

__all__ = [
    "AuditReport",
    "BackupError",
    "Collection",
    "ConcurrentModificationError",
    "Cue",
    "CueError",
    "CueType",
    "Element",
    "Grid",
    "GridError",
    "GridMarker",
    "InvalidCharacterError",
    "Location",
    "MetadataError",
    "NmlError",
    "NmlParseError",
    "OffBeatCue",
    "PlaylistError",
    "PlaylistNode",
    "RelocateError",
    "RelocateResult",
    "RemixCell",
    "RemixSet",
    "SaveResult",
    "Track",
    "TrackNotFoundError",
    "TraktorRunningError",
    "decode_dir",
    "encode_dir",
    "location_to_path",
    "musical_key_name",
    "path_to_location",
]

logger = logging.getLogger(__name__)

UTF8_BOM = b"\xef\xbb\xbf"
BEATS_PER_BAR = 4
MAX_HOTCUES = 8
DEFAULT_CUE_NAME = "n.n."
#: Markers closer than this are treated as the same position.
MARKER_TOLERANCE_MS = 1.0
NEW_GRID_NAME = "Beat Marker"
BACKUP_SUBDIR = Path("Backup") / "traktor-mcp"
#: Waits (seconds) before retrying ``os.replace`` when Windows refuses it
#: because another program (antivirus, indexer) has the file open for a moment.
_REPLACE_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class NmlError(Exception):
    """Base class for all errors raised by this module."""


class NmlParseError(NmlError):
    """The file is not a well-formed NML document."""


class TrackNotFoundError(NmlError, LookupError):
    """No track matches the given key, path or object."""


class CueError(NmlError, ValueError):
    """Invalid cue operation (bad position, hot cue, type...)."""


class GridError(NmlError, ValueError):
    """The track has no usable beat grid, or the grid values are invalid."""


class MetadataError(NmlError, ValueError):
    """Unknown metadata field or invalid value."""


class PlaylistError(NmlError):
    """Invalid playlist operation (missing node, name clash...)."""


class RelocateError(NmlError):
    """A relocation would produce an inconsistent collection."""


class BackupError(NmlError):
    """The backup copy could not be created or verified."""


class ConcurrentModificationError(NmlError):
    """The file on disk changed after it was loaded (Traktor saved it?)."""


# ---------------------------------------------------------------------------
# Entity encoding
# ---------------------------------------------------------------------------

_ENTITY_RE = re.compile(r"&(#x[0-9A-Fa-f]+|#[0-9]+|[A-Za-z]+);")
_NAMED_ENTITIES = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}
_ENCODE_TABLE = str.maketrans(
    {
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "\n": "&#10;",
        "\r": "&#13;",
        "\t": "&#9;",
    }
)


#: Characters that XML 1.0 does not allow (control characters, lone
#: surrogates, U+FFFE/U+FFFF). Writing them would make the file unreadable.
_INVALID_XML_RE = re.compile("[^\t\n\r\x20-퟿-�\U00010000-\U0010ffff]")


class InvalidCharacterError(NmlError, ValueError):
    """A value contains a character that XML 1.0 cannot store."""


def _replace_entity(match: re.Match[str]) -> str:
    name = match.group(1)
    try:
        if name.startswith("#x"):
            return chr(int(name[2:], 16))
        if name.startswith("#"):
            return chr(int(name[1:]))
    except (ValueError, OverflowError):
        logger.debug("Invalid character reference &%s; kept as is", name)
        return match.group(0)
    return _NAMED_ENTITIES.get(name, match.group(0))


def _check_xml_text(value: str) -> None:
    """Raise InvalidCharacterError if ``value`` cannot be written to XML."""
    bad = _INVALID_XML_RE.search(value)
    if bad is not None:
        raise InvalidCharacterError(
            f"Character U+{ord(bad.group()):04X} at position {bad.start()} is not allowed in XML"
        )


def _decode(raw: str) -> str:
    """Decode XML entities in an attribute value."""
    if "&" not in raw:
        return raw
    return _ENTITY_RE.sub(_replace_entity, raw)


def _encode(value: str) -> str:
    """Encode an attribute value the way Traktor does (``'`` stays raw)."""
    return value.translate(_ENCODE_TABLE)


# ---------------------------------------------------------------------------
# Lossless element tree
# ---------------------------------------------------------------------------

_START_TAG_RE = re.compile(
    r"<([A-Za-z_:][-A-Za-z0-9_:.]*)"
    r"((?:\s+[^\s=/>]+\s*=\s*(?:\"[^\"]*\"|'[^']*'))*)"
    r"\s*(/?)>"
)
_ATTR_RE = re.compile(r"\s+([^\s=/>]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')")
_END_TAG_RE = re.compile(r"</([A-Za-z_:][-A-Za-z0-9_:.]*)\s*>")
_SPECIAL_MARKUP = (("<!--", "-->"), ("<![CDATA[", "]]>"), ("<?", "?>"), ("<!", ">"))

#: Attribute order Traktor writes, used only when adding a new attribute.
_ATTR_ORDER: dict[str, tuple[str, ...]] = {
    "ENTRY": (
        "MODIFIED_DATE", "MODIFIED_TIME", "LOCK", "LOCK_MODIFICATION_TIME",
        "AUDIO_ID", "TITLE", "ARTIST",
    ),
    "INFO": (
        "BITRATE", "GENRE", "LABEL", "COMMENT", "RATING", "KEY_LYRICS",
        "PRODUCER", "REMIXER", "MIX", "CATALOG_NO", "COVERARTID", "KEY",
        "PLAYCOUNT", "PLAYTIME", "PLAYTIME_FLOAT", "RANKING", "IMPORT_DATE",
        "LAST_PLAYED", "RELEASE_DATE", "FLAGS", "FILESIZE", "COLOR",
    ),
    "ALBUM": ("TRACK", "TITLE"),
    "LOCATION": ("DIR", "FILE", "VOLUME", "VOLUMEID"),
    "TEMPO": ("BPM", "BPM_QUALITY"),
}

#: Child order inside a collection ENTRY, used when adding a child.
_ENTRY_CHILD_ORDER = (
    "LOCATION", "ALBUM", "MODIFICATION_INFO", "INFO", "TEMPO", "LOUDNESS",
    "MUSICAL_KEY", "LOOPINFO", "CUE_V2", "STEMS", "CELL",
)


class Element:
    """A node of the lossless tree.

    ``attrs`` holds ``[name, raw_value, quote]`` lists, where ``raw_value``
    is the text exactly as found in the file (entities not decoded).
    ``text`` is the raw content before the first child and ``tail`` the raw
    content after the end tag, as in ElementTree.
    """

    __slots__ = (
        "tag", "attrs", "children", "text", "tail", "parent",
        "_raw_start", "_raw_end", "_self_closing",
    )

    def __init__(
        self,
        tag: str,
        attrs: list[list[str]] | None = None,
        *,
        raw_start: str | None = None,
        raw_end: str | None = None,
        self_closing: bool = False,
    ) -> None:
        self.tag = tag
        self.attrs: list[list[str]] = attrs if attrs is not None else []
        self.children: list[Element] = []
        self.text = ""
        self.tail = ""
        self.parent: Element | None = None
        self._raw_start = raw_start
        self._raw_end = raw_end
        self._self_closing = self_closing

    @classmethod
    def new(cls, tag: str, attrs: Iterable[tuple[str, str]] = ()) -> Element:
        """Create an element formatted like Traktor (tail is a line feed).

        Raises:
            InvalidCharacterError: if a value cannot be stored in XML.
        """
        pairs = list(attrs)
        for _name, value in pairs:
            _check_xml_text(value)
        element = cls(tag, [[name, _encode(value), '"'] for name, value in pairs])
        element.tail = "\n"
        return element

    def __repr__(self) -> str:
        return f"<Element {self.tag} attrs={len(self.attrs)} children={len(self.children)}>"

    # -- attributes ---------------------------------------------------------

    def _attr(self, name: str) -> list[str] | None:
        for attr in self.attrs:
            if attr[0] == name:
                return attr
        return None

    def get(self, name: str, default: str | None = None) -> str | None:
        """Return the decoded value of attribute ``name``."""
        attr = self._attr(name)
        return default if attr is None else _decode(attr[1])

    def has(self, name: str) -> bool:
        return self._attr(name) is not None

    def set(self, name: str, value: str) -> bool:
        """Set an attribute; return True if the element changed.

        Raises:
            InvalidCharacterError: if ``value`` cannot be stored in XML.
        """
        _check_xml_text(value)
        attr = self._attr(name)
        if attr is not None:
            if _decode(attr[1]) == value:
                return False
            attr[1], attr[2] = _encode(value), '"'
        else:
            self.attrs.insert(self._attr_position(name), [name, _encode(value), '"'])
        self._raw_start = None
        return True

    def remove(self, name: str) -> bool:
        """Remove an attribute; return True if it existed."""
        attr = self._attr(name)
        if attr is None:
            return False
        self.attrs.remove(attr)
        self._raw_start = None
        return True

    def _attr_position(self, name: str) -> int:
        order = _ATTR_ORDER.get(self.tag)
        if not order or name not in order:
            return len(self.attrs)
        rank = order.index(name)
        for position, (other, _raw, _quote) in enumerate(self.attrs):
            if other in order and order.index(other) > rank:
                return position
        return len(self.attrs)

    # -- children -----------------------------------------------------------

    def find(self, tag: str) -> Element | None:
        for child in self.children:
            if child.tag == tag:
                return child
        return None

    def findall(self, tag: str) -> list[Element]:
        return [child for child in self.children if child.tag == tag]

    def iter(self, tag: str | None = None) -> Iterator[Element]:
        """Depth-first iteration over this element and its descendants."""
        stack: list[Element] = [self]
        while stack:
            element = stack.pop()
            if tag is None or element.tag == tag:
                yield element
            stack.extend(reversed(element.children))

    def insert(self, index: int, child: Element) -> None:
        if self._self_closing:
            self._self_closing = False
            self._raw_start = None
            self._raw_end = None
        child.parent = self
        self.children.insert(index, child)

    def append(self, child: Element) -> None:
        self.insert(len(self.children), child)

    def remove_child(self, child: Element) -> None:
        self.children.remove(child)
        child.parent = None

    # -- serialization ------------------------------------------------------

    def _start_tag(self) -> str:
        if self._raw_start is not None:
            return self._raw_start
        parts = [f"<{self.tag}"]
        for name, raw, quote in self.attrs:
            if quote != '"':
                raw = _encode(_decode(raw))
            parts.append(f' {name}="{raw}"')
        parts.append("/>" if self._self_closing else ">")
        return "".join(parts)

    def write(self, out: list[str]) -> None:
        """Append the serialized element (without its tail) to ``out``."""
        out.append(self._start_tag())
        if self._self_closing:
            return
        out.append(self.text)
        for child in self.children:
            child.write(out)
            out.append(child.tail)
        out.append(self._raw_end if self._raw_end is not None else f"</{self.tag}>")


def _parse_error(text: str, pos: int, message: str) -> NmlParseError:
    line = text.count("\n", 0, pos) + 1
    return NmlParseError(f"{message} at line {line}")


def _add_text(element: Element, raw: str) -> None:
    if element.children:
        element.children[-1].tail += raw
    else:
        element.text += raw


def _special_end(text: str, pos: int) -> int | None:
    """Return the end of a comment/PI/CDATA/doctype starting at ``pos``."""
    for opener, closer in _SPECIAL_MARKUP:
        if text.startswith(opener, pos):
            end = text.find(closer, pos + len(opener))
            if end < 0:
                raise _parse_error(text, pos, f"unterminated {opener!r}")
            return end + len(closer)
    return None


def _parse_attrs(raw: str) -> list[list[str]]:
    attrs = []
    for match in _ATTR_RE.finditer(raw):
        if match.group(2) is not None:
            attrs.append([match.group(1), match.group(2), '"'])
        else:
            attrs.append([match.group(1), match.group(3), "'"])
    return attrs


def _close_element(text: str, pos: int, stack: list[Element]) -> int:
    match = _END_TAG_RE.match(text, pos)
    if not match:
        raise _parse_error(text, pos, "malformed end tag")
    current = stack[-1]
    if len(stack) == 1 or match.group(1) != current.tag:
        raise _parse_error(text, pos, f"unexpected end tag </{match.group(1)}>")
    current._raw_end = match.group(0)
    stack.pop()
    return match.end()


def _open_element(text: str, pos: int, stack: list[Element]) -> int:
    match = _START_TAG_RE.match(text, pos)
    if not match:
        raise _parse_error(text, pos, "malformed start tag")
    self_closing = bool(match.group(3))
    element = Element(
        match.group(1),
        _parse_attrs(match.group(2)),
        raw_start=match.group(0),
        raw_end="" if self_closing else None,
        self_closing=self_closing,
    )
    stack[-1].append(element)
    if not self_closing:
        stack.append(element)
    return match.end()


def parse_document(text: str) -> Element:
    """Parse NML text into a lossless tree rooted at a ``#document`` node."""
    document = Element("#document")
    stack = [document]
    pos, size = 0, len(text)
    while pos < size:
        lt = text.find("<", pos)
        if lt < 0:
            _add_text(stack[-1], text[pos:])
            break
        if lt > pos:
            _add_text(stack[-1], text[pos:lt])
        if text.startswith("</", lt):
            pos = _close_element(text, lt, stack)
            continue
        special = _special_end(text, lt)
        if special is not None:
            _add_text(stack[-1], text[lt:special])
            pos = special
            continue
        pos = _open_element(text, lt, stack)
    if len(stack) != 1:
        raise NmlParseError(f"unclosed element <{stack[-1].tag}> at end of file")
    if len(document.children) != 1:
        raise NmlParseError("an NML file must have exactly one root element")
    return document


def serialize_document(document: Element) -> str:
    out = [document.text]
    for child in document.children:
        child.write(out)
        out.append(child.tail)
    return "".join(out)


def _insert_entry_child(entry: Element, child: Element, *, first_of_tag: bool = False) -> None:
    """Insert ``child`` into a collection ENTRY at Traktor's usual position."""
    order = _ENTRY_CHILD_ORDER
    rank = order.index(child.tag) if child.tag in order else len(order)
    position = len(entry.children)
    for index, other in enumerate(entry.children):
        other_rank = order.index(other.tag) if other.tag in order else len(order)
        if other_rank > rank or (first_of_tag and other_rank == rank):
            position = index
            break
    entry.insert(position, child)


# ---------------------------------------------------------------------------
# Paths and locations
# ---------------------------------------------------------------------------

_DRIVE_RE = re.compile(r"^[A-Za-z]:$")


def encode_dir(directory: str) -> str:
    """``"/Music/House/"`` -> ``"/:Music/:House/:"``."""
    if not directory.startswith("/"):
        directory = "/" + directory
    if not directory.endswith("/"):
        directory += "/"
    return directory.replace("/", "/:")


def decode_dir(directory: str) -> str:
    """``"/:Music/:House/:"`` -> ``"/Music/House/"``."""
    return directory.replace("/:", "/")


def location_to_path(volume: str, directory: str, file: str) -> str:
    """Return the filesystem path (forward slashes) of an NML location.

    Windows drive volumes (``"C:"``) map to ``C:/dir/file``; any other
    volume name is treated as a macOS volume under ``/Volumes``.
    """
    decoded = decode_dir(directory) if directory else "/"
    if _DRIVE_RE.match(volume):
        return f"{volume}{decoded}{file}"
    return f"/Volumes/{volume}{decoded}{file}"


def _normalize_path(path: str | os.PathLike[str]) -> str:
    text = os.fspath(path).replace("\\", "/")
    while "//" in text[1:]:
        text = text[0] + text[1:].replace("//", "/")
    return text


class Location(NamedTuple):
    """A file location as stored in NML (``DIR`` uses ``/:`` separators)."""

    volume: str
    dir: str
    file: str
    volume_id: str | None = None

    @property
    def key(self) -> str:
        """The playlist key Traktor uses for this file."""
        return f"{self.volume}{self.dir}{self.file}"

    @property
    def path(self) -> str:
        return location_to_path(self.volume, self.dir, self.file)


def path_to_location(path: str | os.PathLike[str]) -> Location:
    """Convert a filesystem path to an NML :class:`Location`.

    Accepts Windows paths (``D:\\Music\\a.mp3``) and macOS ``/Volumes/...``
    paths; a file on the macOS startup disk must be given through its
    ``/Volumes/<startup disk name>/...`` link (``/Users/...`` is refused).
    ``volume_id`` is left empty.

    Raises:
        ValueError: if the path has no file name or no recognizable volume.
    """
    text = _normalize_path(path)
    if len(text) >= 2 and _DRIVE_RE.match(text[:2]):
        volume, rest = text[:2].upper(), text[2:] or "/"
        if not rest.startswith("/"):  # "Z:a.mp3" is relative to Z:'s current folder
            raise ValueError(f"Path {text!r} is not absolute (no '/' after the drive)")
    elif text.startswith("/Volumes/"):
        volume, _, rest = text[len("/Volumes/"):].partition("/")
        rest = "/" + rest
    elif text.startswith("/"):
        raise ValueError(
            f"Cannot determine the volume of path {text!r}: on macOS write it with its "
            "disk, as /Volumes/<disk>/... (a file on the startup disk is "
            "/Volumes/<startup disk name>/Users/..., e.g. /Volumes/Macintosh HD/Users/me/Music/a.mp3)")
    else:
        raise ValueError(
            f"Cannot determine the volume of path {text!r}: give an absolute path "
            "(D:\\Music\\a.mp3 on Windows, /Volumes/<disk>/... on macOS)")
    directory, _, file = rest.rpartition("/")
    if not file:
        raise ValueError(f"Path {text!r} has no file name")
    return Location(volume, encode_dir(directory + "/"), file)


def _windows_volume_id(volume: str) -> str | None:
    """Return the volume serial number as Traktor writes it (8 hex digits)."""
    if sys.platform != "win32" or not _DRIVE_RE.match(volume):
        return None
    serial = ctypes.c_uint32(0)
    try:
        ok = ctypes.windll.kernel32.GetVolumeInformationW(  # type: ignore[attr-defined]
            ctypes.c_wchar_p(volume + "\\"), None, 0, ctypes.byref(serial),
            None, None, None, 0,
        )
    except (AttributeError, OSError):
        return None
    return f"{serial.value:08x}" if ok else None


# ---------------------------------------------------------------------------
# Value objects
# ---------------------------------------------------------------------------


class CueType(IntEnum):
    """``CUE_V2 TYPE`` values."""

    CUE = 0
    FADE_IN = 1
    FADE_OUT = 2
    LOAD = 3
    GRID = 4
    LOOP = 5

    @classmethod
    def parse(cls, value: CueType | int | str) -> CueType:
        """Accept a CueType, its number or its name (``"fade-in"``...)."""
        if isinstance(value, str):
            name = value.strip().upper().replace("-", "_").replace(" ", "_")
            if name.isdigit():
                return cls(int(name))
            try:
                return cls[name]
            except KeyError:
                raise CueError(f"Unknown cue type {value!r}") from None
        try:
            return cls(int(value))
        except ValueError:
            raise CueError(f"Unknown cue type {value!r}") from None


@dataclass(frozen=True)
class Cue:
    """One ``CUE_V2`` of a track. ``hotcue`` is 1..8 (None: no hot cue).

    ``kind`` is a :class:`CueType`, or a plain int for unknown cue types.
    """

    index: int
    name: str
    kind: CueType | int
    start_ms: float
    length_ms: float
    hotcue: int | None
    repeats: int = -1
    display_order: int = 0
    grid_bpm: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "name": self.name,
            "type": self.kind.name.lower() if isinstance(self.kind, CueType) else str(self.kind),
            "start_ms": self.start_ms,
            "length_ms": self.length_ms,
            "hotcue": self.hotcue,
            "grid_bpm": self.grid_bpm,
        }


class Grid(NamedTuple):
    """Beat grid summary: first grid marker, its BPM and the track lock."""

    anchor_ms: float
    bpm: float
    locked: bool


class GridMarker(NamedTuple):
    start_ms: float
    bpm: float


class OffBeatCue(NamedTuple):
    """A cue that is not on beat 1 of a bar (``offset_ms`` is signed)."""

    track_key: str
    cue_index: int
    hotcue: int | None
    start_ms: float
    offset_ms: float


@dataclass(frozen=True)
class RemixCell:
    set_title: str
    slot: int
    index: int
    name: str
    location: Location

    @property
    def path(self) -> str:
        return self.location.path

    def to_dict(self) -> dict[str, Any]:
        return {
            "set": self.set_title, "slot": self.slot, "index": self.index,
            "name": self.name, "path": self.path,
        }


@dataclass(frozen=True)
class RemixSet:
    title: str
    cells: tuple[RemixCell, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"title": self.title, "cells": [cell.to_dict() for cell in self.cells]}


@dataclass
class PlaylistNode:
    """A node of the playlist tree (``kind``: folder, playlist, smartlist)."""

    name: str
    kind: str
    path: tuple[str, ...]
    uuid: str | None = None
    track_keys: list[str] = field(default_factory=list)
    children: list[PlaylistNode] = field(default_factory=list)

    def walk(self) -> Iterator[PlaylistNode]:
        yield self
        for child in self.children:
            yield from child.walk()

    def to_dict(self, include_tracks: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {"name": self.name, "kind": self.kind, "path": "/".join(self.path)}
        if self.kind == "playlist":
            data["entries"] = len(self.track_keys)
            if include_tracks:
                data["tracks"] = list(self.track_keys)
        if self.children:
            data["children"] = [c.to_dict(include_tracks) for c in self.children]
        return data


@dataclass(frozen=True)
class RelocateResult:
    """What a relocation changed (or would change, when ``dry_run``).

    ``sets`` counts remix set files (``SET/LOCATION``) that were moved.
    """

    tracks: int
    playlist_entries: int
    cells: int
    changes: tuple[tuple[str, str], ...]
    dry_run: bool = False
    sets: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "tracks": self.tracks, "playlist_entries": self.playlist_entries,
            "cells": self.cells, "sets": self.sets, "dry_run": self.dry_run,
            "changes": [list(change) for change in self.changes],
        }


@dataclass
class AuditReport:
    no_grid: list[str] = field(default_factory=list)
    no_hotcues: list[str] = field(default_factory=list)
    off_beat_cues: list[OffBeatCue] = field(default_factory=list)
    missing_files: list[str] = field(default_factory=list)
    duplicate_locations: list[list[str]] = field(default_factory=list)
    duplicate_audio_ids: list[list[str]] = field(default_factory=list)
    duplicate_titles: list[list[str]] = field(default_factory=list)
    missing_remix_cells: list[RemixCell] = field(default_factory=list)
    orphan_playlist_entries: list[tuple[str, str]] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        return {name: len(value) for name, value in vars(self).items()}

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"counts": self.counts()}
        for name, value in vars(self).items():
            if name == "off_beat_cues":
                data[name] = [cue._asdict() for cue in value]
            elif name == "missing_remix_cells":
                data[name] = [cell.to_dict() for cell in value]
            else:
                data[name] = [list(item) if isinstance(item, tuple) else item for item in value]
        return data


@dataclass(frozen=True)
class SaveResult:
    path: Path
    md5: str
    backup_path: Path | None = None
    backup_md5: str | None = None


# ---------------------------------------------------------------------------
# Musical keys
# ---------------------------------------------------------------------------

_PITCHES = ("C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B")


def musical_key_name(value: int, notation: str = "musical") -> str:
    """Name of a ``MUSICAL_KEY VALUE`` (0-11 major, 12-23 minor).

    ``notation`` is ``"musical"`` (``"Ebm"``) or ``"open"`` (``"7m"``).
    """
    if not 0 <= value <= 23:
        raise ValueError(f"Musical key value out of range: {value}")
    pitch, minor = value % 12, value >= 12
    if notation == "open":
        major = (pitch + 3) % 12 if minor else pitch
        return f"{major * 7 % 12 + 1}{'m' if minor else 'd'}"
    return _PITCHES[pitch] + ("m" if minor else "")


# ---------------------------------------------------------------------------
# Track
# ---------------------------------------------------------------------------


def _float(value: str | None) -> float | None:
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _fmt(value: float) -> str:
    """Format a number like Traktor (six decimals)."""
    return f"{value:.6f}"


def _finite(name: str, value: Any, error: type[NmlError]) -> float:
    """``value`` as a float; bools, non-numbers, NaN and infinity raise ``error``.

    Without this check ``float("nan")`` would be written as ``START="nan"``.
    """
    if isinstance(value, bool) or not isinstance(value, numbers.Real) or not math.isfinite(value):
        raise error(f"{name} must be a finite number, got {value!r}")
    return float(value)


def _cue_kind(value: int) -> CueType | int:
    """Known cue types as CueType; unknown (newer) types stay plain ints."""
    try:
        return CueType(value)
    except ValueError:
        logger.debug("Unknown cue type %d kept as is", value)
        return value


def _read_cue(index: int, element: Element) -> Cue:
    hotcue = _int(element.get("HOTCUE"))
    repeats = _int(element.get("REPEATS"))
    grid = element.find("GRID")
    return Cue(
        index=index,
        name=element.get("NAME", "") or "",
        kind=_cue_kind(_int(element.get("TYPE")) or 0),
        start_ms=_float(element.get("START")) or 0.0,
        length_ms=_float(element.get("LEN")) or 0.0,
        hotcue=hotcue + 1 if hotcue is not None and hotcue >= 0 else None,
        repeats=-1 if repeats is None else repeats,
        display_order=_int(element.get("DISPL_ORDER")) or 0,
        grid_bpm=_float(grid.get("BPM")) if grid is not None else None,
    )


class Track:
    """A collection ``ENTRY``. Read-only view; edit through Collection."""

    __slots__ = ("_element",)

    def __init__(self, element: Element) -> None:
        self._element = element

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Track) and other._element is self._element

    def __hash__(self) -> int:
        return id(self._element)

    def __repr__(self) -> str:
        return f"Track(key={self.key!r})"

    @property
    def element(self) -> Element:
        return self._element

    def _child_attr(self, tag: str, name: str) -> str | None:
        child = self._element.find(tag)
        return child.get(name) if child is not None else None

    @property
    def location(self) -> Location:
        loc = self._element.find("LOCATION")
        if loc is None:
            return Location("", "", "")
        return Location(
            loc.get("VOLUME", "") or "", loc.get("DIR", "") or "",
            loc.get("FILE", "") or "", loc.get("VOLUMEID"),
        )

    @property
    def key(self) -> str:
        return self.location.key

    @property
    def path(self) -> str:
        return self.location.path

    @property
    def title(self) -> str | None:
        return self._element.get("TITLE")

    @property
    def artist(self) -> str | None:
        return self._element.get("ARTIST")

    @property
    def audio_id(self) -> str | None:
        return self._element.get("AUDIO_ID")

    @property
    def album(self) -> str | None:
        return self._child_attr("ALBUM", "TITLE")

    @property
    def genre(self) -> str | None:
        return self._child_attr("INFO", "GENRE")

    @property
    def comment(self) -> str | None:
        return self._child_attr("INFO", "COMMENT")

    @property
    def comment2(self) -> str | None:
        return self._child_attr("INFO", "RATING")

    @property
    def label(self) -> str | None:
        return self._child_attr("INFO", "LABEL")

    @property
    def key_text(self) -> str | None:
        return self._child_attr("INFO", "KEY")

    @property
    def ranking(self) -> int | None:
        return _int(self._child_attr("INFO", "RANKING"))

    @property
    def playtime_s(self) -> float | None:
        precise = _float(self._child_attr("INFO", "PLAYTIME_FLOAT"))
        return precise if precise is not None else _float(self._child_attr("INFO", "PLAYTIME"))

    @property
    def bpm(self) -> float | None:
        return _float(self._child_attr("TEMPO", "BPM"))

    @property
    def musical_key(self) -> int | None:
        return _int(self._child_attr("MUSICAL_KEY", "VALUE"))

    @property
    def locked(self) -> bool:
        return self._element.get("LOCK") == "1"

    @property
    def is_sample(self) -> bool:
        """True for one-shot/loop samples (entries with ``LOOPINFO``)."""
        return self._element.find("LOOPINFO") is not None

    @property
    def modified(self) -> tuple[str | None, int | None]:
        return self._element.get("MODIFIED_DATE"), _int(self._element.get("MODIFIED_TIME"))

    @property
    def cues(self) -> list[Cue]:
        return [_read_cue(i, el) for i, el in enumerate(self._element.findall("CUE_V2"))]

    def to_dict(self) -> dict[str, Any]:
        key_value = self.musical_key
        key_names: tuple[str | None, str | None] = (None, None)
        if key_value is not None and 0 <= key_value <= 23:
            key_names = (musical_key_name(key_value), musical_key_name(key_value, "open"))
        cues = self.cues
        return {
            "key": self.key,
            "path": self.path,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "genre": self.genre,
            "comment": self.comment,
            "bpm": self.bpm,
            "musical_key": key_names[0],
            "open_key": key_names[1],
            "playtime_s": self.playtime_s,
            "ranking": self.ranking,
            "locked": self.locked,
            "hotcues": sorted(c.hotcue for c in cues if c.hotcue is not None),
            "has_grid": any(c.kind is CueType.GRID for c in cues),
        }


TrackRef = Union[Track, str]

_SEARCH_FIELDS: dict[str, Callable[[Track], str | None]] = {
    "title": lambda t: t.title,
    "artist": lambda t: t.artist,
    "album": lambda t: t.album,
    "genre": lambda t: t.genre,
    "comment": lambda t: t.comment,
    "comment2": lambda t: t.comment2,
    "label": lambda t: t.label,
    "key_text": lambda t: t.key_text,
    "file": lambda t: t.location.file,
    "path": lambda t: t.path,
    "key": lambda t: t.key,
}

#: set_metadata field -> (child tag or "" for ENTRY itself, attribute).
_METADATA_FIELDS: dict[str, tuple[str, str]] = {
    "title": ("", "TITLE"),
    "artist": ("", "ARTIST"),
    "album": ("ALBUM", "TITLE"),
    "track_number": ("ALBUM", "TRACK"),
    "genre": ("INFO", "GENRE"),
    "comment": ("INFO", "COMMENT"),
    "comment2": ("INFO", "RATING"),
    "label": ("INFO", "LABEL"),
    "producer": ("INFO", "PRODUCER"),
    "remixer": ("INFO", "REMIXER"),
    "mix": ("INFO", "MIX"),
    "catalog_no": ("INFO", "CATALOG_NO"),
    "key_text": ("INFO", "KEY"),
    "ranking": ("INFO", "RANKING"),
    "color": ("INFO", "COLOR"),
    "release_date": ("INFO", "RELEASE_DATE"),
    "musical_key": ("MUSICAL_KEY", "VALUE"),
}
_INT_RANGES = {
    "ranking": (0, 255), "color": (0, 7), "musical_key": (0, 23), "track_number": (0, 9999),
}


def _md5_bytes(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()  # noqa: S324 - integrity check only


def _md5_file(path: Path) -> str:
    digest = hashlib.md5()  # noqa: S324 - integrity check only
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _replace(
    source: str | os.PathLike[str],
    target: str | os.PathLike[str],
    before_each: Callable[[], None] | None = None,
) -> None:
    """``os.replace``, retried for a moment when Windows reports the file in use.

    ``before_each`` runs before every attempt, retries included: a file in
    use may mean Traktor is opening it, so the checks must be repeated.
    """
    for delay in (*_REPLACE_RETRY_DELAYS, None):
        if before_each is not None:
            before_each()
        try:
            os.replace(source, target)
            return
        except PermissionError as exc:
            if sys.platform != "win32" or delay is None:
                raise
            logger.info("Replacing %s failed (%s); retrying in %.2f s", target, exc, delay)
            time.sleep(delay)


def _remove_quietly(path: str | os.PathLike[str]) -> None:
    """Delete a leftover file; a failure is logged, never raised (cleanup only)."""
    try:
        if os.path.exists(path):
            os.unlink(path)
    except OSError as exc:
        logger.warning("Could not remove %s: %s", path, exc)


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------


class Collection:
    """An editable Traktor ``collection.nml``.

    Every method that takes a ``track`` accepts a :class:`Track`, a track key
    (``"D:/:Music/:a.mp3"``) or a filesystem path (``"D:/Music/a.mp3"``).
    Edits only happen in memory until :meth:`save` is called.
    """

    def __init__(
        self,
        text: str,
        *,
        path: str | os.PathLike[str] | None = None,
        bom: bool = False,
        source_md5: str | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._document = parse_document(text)
        self._root = self._document.children[0]
        if self._root.tag != "NML":
            raise NmlParseError(f"root element is <{self._root.tag}>, expected <NML>")
        collection = self._root.find("COLLECTION")
        if collection is None:
            raise NmlParseError("missing <COLLECTION> element")
        self._collection = collection
        self.path = Path(path) if path is not None else None
        self._bom = bom
        self._source_md5 = source_md5
        self.clock: Callable[[], datetime] = clock or datetime.now
        self._index: dict[str, list[Element]] | None = None

    # -- loading and saving -------------------------------------------------

    @classmethod
    def load(
        cls, path: str | os.PathLike[str], *, clock: Callable[[], datetime] | None = None
    ) -> Collection:
        """Read a collection file (UTF-8, with or without BOM)."""
        file_path = Path(path)
        data = file_path.read_bytes()
        bom = data.startswith(UTF8_BOM)
        try:
            text = data[len(UTF8_BOM) if bom else 0:].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise NmlParseError(f"{file_path.name} is not valid UTF-8: {exc}") from exc
        logger.info("Loaded %s (%d bytes)", file_path.name, len(data))
        return cls(text, path=file_path, bom=bom, source_md5=_md5_bytes(data), clock=clock)

    @classmethod
    def from_string(cls, text: str, *, clock: Callable[[], datetime] | None = None) -> Collection:
        return cls(text, clock=clock)

    def to_string(self) -> str:
        return serialize_document(self._document)

    def to_bytes(self) -> bytes:
        return (UTF8_BOM if self._bom else b"") + self.to_string().encode("utf-8")

    def save(
        self,
        path: str | os.PathLike[str] | None = None,
        backup_dir: str | os.PathLike[str] | None = None,
        *,
        check_running: bool = True,
        force: bool = False,
    ) -> SaveResult:
        """Write the collection safely.

        Steps: refuse if Traktor is running; refuse if the file on disk
        changed since it was loaded (unless ``force``); copy the current file
        to ``backup_dir`` (default ``<file dir>/Backup/traktor-mcp``) with a
        timestamp and verify the copy by MD5; write to a temporary file and
        atomically replace the target; verify the written file by MD5.

        Raises:
            TraktorRunningError, ConcurrentModificationError, BackupError,
            NmlError; ``process.ProcessCheckError`` when it cannot be
            checked whether Traktor is running (nothing is written then).
        """
        target = Path(path) if path is not None else self.path
        if target is None:
            raise NmlError("No path given and the collection was not loaded from a file")
        if check_running and is_traktor_running():
            raise TraktorRunningError("Traktor is running; close it before saving the collection")
        data = self.to_bytes()
        backup_path = backup_md5 = None
        if target.exists():
            self._check_unchanged_on_disk(target, force)
            backup_path, backup_md5 = self._backup(target, backup_dir)
            if (not force and self.path is not None and self._source_md5 is not None
                    and self._same_file(target, self.path) and backup_md5 != self._source_md5):
                # Changed between the first check and the copy: the backup
                # holds the new content, and the file is left as it is.
                raise ConcurrentModificationError(
                    f"{target.name} changed on disk while saving; nothing was written "
                    f"(its new content is also in {backup_path.name}). Reload it or use force=True"
                )

        def recheck() -> None:
            # Serialising and backing up take time: Traktor may have started,
            # or written the file, since the first checks. The file replaced
            # must be exactly the one in the backup (even with force).
            if check_running and is_traktor_running():
                raise TraktorRunningError(
                    "Traktor started while saving; nothing was written. Close it and try again"
                )
            current = _md5_file(target) if target.exists() else None
            if current != backup_md5:
                raise ConcurrentModificationError(
                    f"{target.name} changed on disk while saving; nothing was written"
                )

        self._atomic_write(target, data, before_replace=recheck)
        md5 = _md5_bytes(data)
        if _md5_file(target) != md5:
            raise NmlError(f"Verification failed after writing {target.name}")
        if self.path is None or self._same_file(target, self.path):
            self.path, self._source_md5 = target, md5
        logger.info("Saved %s (md5 %s)", target.name, md5)
        return SaveResult(target, md5, backup_path, backup_md5)

    @staticmethod
    def _same_file(first: Path, second: Path) -> bool:
        return os.path.normcase(os.path.abspath(first)) == os.path.normcase(os.path.abspath(second))

    def _check_unchanged_on_disk(self, target: Path, force: bool) -> None:
        if force or self.path is None or self._source_md5 is None:
            return
        if self._same_file(target, self.path) and _md5_file(target) != self._source_md5:
            raise ConcurrentModificationError(
                f"{target.name} changed on disk after it was loaded; reload it or use force=True"
            )

    def _backup(self, target: Path, backup_dir: str | os.PathLike[str] | None) -> tuple[Path, str]:
        directory = Path(backup_dir) if backup_dir is not None else target.parent / BACKUP_SUBDIR
        directory.mkdir(parents=True, exist_ok=True)
        stamp = self.clock().strftime("%Y%m%d-%H%M%S")
        # The name is reserved with an exclusive create, so a copy made at the
        # same time (another thread or process) never overwrites this one.
        for counter in range(10000):
            suffix = f"_{counter}" if counter else ""
            backup = directory / f"{target.stem}_{stamp}{suffix}{target.suffix}"
            try:
                with open(backup, "xb"):
                    pass
            except FileExistsError:
                continue
            break
        else:
            raise BackupError(f"no free name for a backup of {target.name}")
        # The copy is made in a temporary file and only takes the reserved name
        # once it is on disk and verified, so a bad copy never stays behind.
        temp_name = None
        try:
            handle, temp_name = tempfile.mkstemp(prefix=".traktor-mcp-", suffix=".tmp", dir=directory)
            os.close(handle)
            shutil.copy2(target, temp_name)
            with open(temp_name, "r+b") as stream:
                os.fsync(stream.fileno())
            original_md5, backup_md5 = _md5_file(target), _md5_file(Path(temp_name))
            if original_md5 != backup_md5:
                raise BackupError(f"Backup {backup.name} does not match the original (MD5)")
            _replace(temp_name, backup)
        except BaseException:
            if temp_name is not None:
                _remove_quietly(temp_name)
            _remove_quietly(backup)  # the empty file that reserved the name
            raise
        logger.info("Backup written to %s", backup.name)
        return backup, backup_md5

    @staticmethod
    def _atomic_write(
        target: Path, data: bytes, *, before_replace: Callable[[], None] | None = None
    ) -> None:
        """Write ``data`` to a temporary file, then replace ``target`` with it.

        ``before_replace`` runs just before the replace, and again before
        each retry of it; if it raises, nothing is replaced.
        """
        target.parent.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(
            prefix=".traktor-mcp-", suffix=".tmp", dir=target.parent
        )
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if os.name != "nt" and target.exists():
                shutil.copymode(target, temp_name)  # mkstemp creates the file as 0600
            _replace(temp_name, target, before_replace)
        except BaseException:
            _remove_quietly(temp_name)
            raise

    # -- tracks ---------------------------------------------------------------

    def _entries(self) -> list[Element]:
        return self._collection.findall("ENTRY")

    def _key_index(self) -> dict[str, list[Element]]:
        if self._index is None:
            index: dict[str, list[Element]] = defaultdict(list)
            for entry in self._entries():
                index[Track(entry).key].append(entry)
            self._index = dict(index)
        return self._index

    def __len__(self) -> int:
        return len(self._entries())

    def tracks(self) -> list[Track]:
        return [Track(entry) for entry in self._entries()]

    def track(self, ref: TrackRef) -> Track:
        """Resolve a Track, a track key or a filesystem path."""
        if isinstance(ref, Track):
            if ref.element.parent is not self._collection:
                raise TrackNotFoundError("The track does not belong to this collection")
            return ref
        index = self._key_index()
        matches = index.get(ref)
        if not matches:
            try:
                matches = index.get(path_to_location(ref).key)
            except ValueError:
                matches = None
        if not matches:
            matches = self._casefold_matches(ref)
        if not matches:
            raise TrackNotFoundError(f"No track with key or path {ref!r}")
        if len(matches) > 1:
            logger.warning("%d entries share the same location; using the first", len(matches))
        return Track(matches[0])

    def _casefold_matches(self, ref: str) -> list[Element] | None:
        """Windows paths ignore case: match ``ref`` ignoring case if unambiguous."""
        text = os.fspath(ref)
        if not _DRIVE_RE.match(text[:2]):
            return None
        wanted = {text.casefold()}
        try:
            wanted.add(path_to_location(text).key.casefold())
        except ValueError:
            pass
        index = self._key_index()
        found = [key for key in index if key.casefold() in wanted]
        if len(found) > 1:
            raise TrackNotFoundError(
                f"{ref!r} matches {len(found)} tracks whose paths differ only in case; "
                "give the exact key"
            )
        return index[found[0]] if found else None

    def find(self, query: str, field: str | None = None, limit: int | None = None) -> list[Track]:
        """Case-insensitive search; every word of ``query`` must match.

        ``field`` limits the search to one of: title, artist, album, genre,
        comment, comment2, label, key_text, file, path, key.
        """
        if field is not None and field not in _SEARCH_FIELDS:
            raise ValueError(f"Unknown search field {field!r}; use one of {sorted(_SEARCH_FIELDS)}")
        getters = [_SEARCH_FIELDS[field]] if field else list(_SEARCH_FIELDS.values())
        words = query.casefold().split()
        results = []
        for track in self.tracks():
            haystack = " ".join(value for get in getters if (value := get(track))).casefold()
            if all(word in haystack for word in words):
                results.append(track)
                if limit is not None and len(results) >= limit:
                    break
        return results

    def _touch(self, entry: Element) -> None:
        """Mark a track as modified now so Traktor keeps our values."""
        now = self.clock()
        entry.set("MODIFIED_DATE", f"{now.year}/{now.month}/{now.day}")
        entry.set("MODIFIED_TIME", str(now.hour * 3600 + now.minute * 60 + now.second))
        info = entry.find("MODIFICATION_INFO")
        if info is not None:
            info.set("AUTHOR_TYPE", "user")

    # -- cues -----------------------------------------------------------------

    def cues(self, track: TrackRef) -> list[Cue]:
        return self.track(track).cues

    @staticmethod
    def _cue_elements(entry: Element) -> list[Element]:
        return entry.findall("CUE_V2")

    @staticmethod
    def _check_hotcue(hotcue: int | None) -> None:
        if hotcue is not None and not 1 <= hotcue <= MAX_HOTCUES:
            raise CueError(f"Hot cue must be between 1 and {MAX_HOTCUES}, got {hotcue}")

    def _select_cue(
        self, entry: Element, hotcue: int | None, index: int | None
    ) -> tuple[int, Element]:
        if (hotcue is None) == (index is None):
            raise CueError("Give exactly one of hotcue or index to select a cue")
        elements = self._cue_elements(entry)
        if index is not None:
            if not 0 <= index < len(elements):
                raise CueError(f"No cue with index {index} (track has {len(elements)} cues)")
            return index, elements[index]
        self._check_hotcue(hotcue)
        for position, element in enumerate(elements):
            if element.get("HOTCUE") == str(hotcue - 1):  # type: ignore[operator]
                return position, element
        raise CueError(f"Hot cue {hotcue} is not set on this track")

    def _resolve_position(
        self, track: Track, start_ms: float | None, bar: float | None, beat: float
    ) -> float:
        if start_ms is not None and bar is None:
            position = _finite("start_ms", start_ms, CueError)
        elif bar is not None and start_ms is None:
            position = self.bar_to_ms(
                track, _finite("bar", bar, CueError), _finite("beat", beat, CueError)
            )
        else:
            raise CueError("Give exactly one of start_ms or bar")
        if not math.isfinite(position):  # a grid BPM read from the file may be odd
            raise CueError(f"Cue position {position!r} is not a finite number")
        if position < 0:
            raise CueError(f"Cue position {position:.3f} ms is before the start of the track")
        playtime = track.playtime_s
        if playtime and position > playtime * 1000:
            raise CueError(f"Cue position {position:.3f} ms is after the end of the track")
        return position

    def set_cue(
        self,
        track: TrackRef,
        kind: CueType | int | str = CueType.CUE,
        start_ms: float | None = None,
        *,
        bar: float | None = None,
        beat: float = 1.0,
        hotcue: int | None = None,
        name: str | None = None,
        length_ms: float | None = None,
        length_beats: float | None = None,
        replace: bool = True,
    ) -> Cue:
        """Add a cue (or loop), optionally on hot cue 1..8.

        The position is either ``start_ms`` or ``bar``/``beat`` (1-based,
        using the beat grid). Loops need ``length_ms`` or ``length_beats``.
        An existing cue on the same hot cue is replaced unless
        ``replace=False``. Grid markers are set with :meth:`set_grid`.
        """
        resolved = self.track(track)
        cue_type = CueType.parse(kind)
        if cue_type is CueType.GRID:
            raise CueError("grid markers are changed with the grid_set tool (Collection.set_grid)")
        self._check_hotcue(hotcue)
        start = self._resolve_position(resolved, start_ms, bar, beat)
        length = self._cue_length(resolved, cue_type, length_ms, length_beats, start)
        element = Element.new(
            "CUE_V2",
            [
                ("NAME", DEFAULT_CUE_NAME if name is None else name),
                ("DISPL_ORDER", "0"),
                ("TYPE", str(int(cue_type))),
                ("START", _fmt(start)),
                ("LEN", _fmt(length)),
                ("REPEATS", "-1"),
                ("HOTCUE", str(hotcue - 1) if hotcue is not None else "-1"),
            ],
        )
        entry = resolved.element
        self._place_cue(entry, element, hotcue, replace)
        self._touch(entry)
        return _read_cue(self._cue_elements(entry).index(element), element)

    def _cue_length(
        self,
        track: Track,
        cue_type: CueType,
        length_ms: float | None,
        length_beats: float | None,
        start_ms: float,
    ) -> float:
        if length_ms is not None and length_beats is not None:
            raise CueError("Give at most one of length_ms or length_beats")
        if length_beats is not None:
            beats = _finite("length_beats", length_beats, CueError)
            length_ms = _finite("length", beats * 60000.0 / self._bpm_at(track, start_ms), CueError)
        elif length_ms is not None:
            length_ms = _finite("length_ms", length_ms, CueError)
        if cue_type is CueType.LOOP:
            if not length_ms or length_ms <= 0:
                raise CueError("A loop needs a positive length_ms or length_beats")
            playtime = track.playtime_s
            if playtime and start_ms + length_ms > playtime * 1000:
                raise CueError("The loop would end after the end of the track")
            return float(length_ms)
        if length_ms:
            raise CueError("Only loops have a length")
        return 0.0

    def _replaceable_hotcue(
        self, entry: Element, hotcue: int | None, replace: bool
    ) -> Element | None:
        """The cue now on ``hotcue`` if it may be replaced (None if free).

        A grid marker stored on a hot cue is never replaced implicitly, so a
        new cue cannot silently delete the beat grid.
        """
        if hotcue is None:
            return None
        existing = next(
            (e for e in self._cue_elements(entry) if e.get("HOTCUE") == str(hotcue - 1)), None
        )
        if existing is None:
            return None
        if not replace:
            raise CueError(f"Hot cue {hotcue} is already set")
        if existing.get("TYPE") == str(int(CueType.GRID)):
            raise CueError(f"Hot cue {hotcue} holds a grid marker; delete it first")
        return existing

    def _place_cue(
        self, entry: Element, element: Element, hotcue: int | None, replace: bool
    ) -> None:
        existing = self._replaceable_hotcue(entry, hotcue, replace)
        if existing is not None:
            entry.insert(entry.children.index(existing), element)
            entry.remove_child(existing)
        else:
            _insert_entry_child(entry, element)

    def move_cue(
        self,
        track: TrackRef,
        *,
        hotcue: int | None = None,
        index: int | None = None,
        start_ms: float | None = None,
        bar: float | None = None,
        beat: float = 1.0,
        to_hotcue: int | None = None,
    ) -> Cue:
        """Move a cue to a new position and/or another hot cue slot."""
        resolved = self.track(track)
        entry = resolved.element
        position, element = self._select_cue(entry, hotcue, index)
        if element.get("TYPE") == str(int(CueType.GRID)):
            raise CueError("grid markers are moved with the grid_set tool (Collection.set_grid)")
        if start_ms is None and bar is None and to_hotcue is None:
            raise CueError("Nothing to change: give start_ms, bar or to_hotcue")
        new_start = None  # validate everything before changing anything
        if start_ms is not None or bar is not None:
            new_start = self._resolve_position(resolved, start_ms, bar, beat)
        if to_hotcue is not None:
            self._check_hotcue(to_hotcue)
            for other in self._cue_elements(entry):
                if other is not element and other.get("HOTCUE") == str(to_hotcue - 1):
                    raise CueError(f"Hot cue {to_hotcue} is already set")
        if new_start is not None:
            element.set("START", _fmt(new_start))
        if to_hotcue is not None:
            element.set("HOTCUE", str(to_hotcue - 1))
        self._touch(entry)
        return _read_cue(position, element)

    def rename_cue(
        self, track: TrackRef, name: str, *, hotcue: int | None = None, index: int | None = None
    ) -> Cue:
        entry = self.track(track).element
        position, element = self._select_cue(entry, hotcue, index)
        element.set("NAME", name)
        self._touch(entry)
        return _read_cue(position, element)

    def delete_cue(
        self, track: TrackRef, *, hotcue: int | None = None, index: int | None = None
    ) -> Cue:
        """Remove a cue and return what it was."""
        entry = self.track(track).element
        position, element = self._select_cue(entry, hotcue, index)
        removed = _read_cue(position, element)
        entry.remove_child(element)
        self._touch(entry)
        return removed

    # -- beat grid ------------------------------------------------------------

    @staticmethod
    def _grid_elements(entry: Element) -> list[Element]:
        grid_type = str(int(CueType.GRID))
        return [e for e in entry.findall("CUE_V2") if e.get("TYPE") == grid_type]

    def grid_markers(self, track: TrackRef) -> list[GridMarker]:
        markers = []
        for element in self._grid_elements(self.track(track).element):
            grid = element.find("GRID")
            bpm = _float(grid.get("BPM")) if grid is not None else None
            markers.append(GridMarker(_float(element.get("START")) or 0.0, bpm or 0.0))
        return sorted(markers)

    def grid(self, track: TrackRef) -> Grid | None:
        """Return the first grid marker, its BPM and the lock state."""
        resolved = self.track(track)
        elements = self._grid_elements(resolved.element)
        if not elements:
            return None
        first = min(elements, key=lambda e: _float(e.get("START")) or 0.0)
        grid = first.find("GRID")
        bpm = _float(grid.get("BPM")) if grid is not None else None
        if not bpm:
            bpm = resolved.bpm or 0.0
        return Grid(_float(first.get("START")) or 0.0, bpm, resolved.locked)

    def _require_grid(self, track: Track) -> Grid:
        grid = self.grid(track)
        if grid is None:
            raise GridError("The track has no beat grid")
        if grid.bpm <= 0:
            raise GridError("The beat grid has no valid BPM")
        return grid

    def set_grid(
        self,
        track: TrackRef,
        anchor_ms: float | None = None,
        bpm: float | None = None,
        lock: bool | None = None,
    ) -> Grid:
        """Change the first grid marker, the BPM and/or the track lock.

        Creates a grid marker when the track has none (``anchor_ms`` is then
        required; ``bpm`` defaults to the track BPM). The BPM is written to
        the first marker and to ``TEMPO``; later markers keep their own BPM,
        and the first marker cannot be moved past the second one.
        """
        resolved = self.track(track)
        entry = resolved.element
        if anchor_ms is not None:
            anchor_ms = _finite("anchor_ms", anchor_ms, GridError)
            if anchor_ms < 0:
                raise GridError("anchor_ms cannot be negative")
        if bpm is not None:
            bpm = _finite("bpm", bpm, GridError)
            if bpm <= 0:
                raise GridError("bpm must be positive")
        elements = sorted(self._grid_elements(entry), key=lambda e: _float(e.get("START")) or 0.0)
        if len(elements) > 1 and anchor_ms is not None:
            next_start = _float(elements[1].get("START")) or 0.0
            if anchor_ms >= next_start - MARKER_TOLERANCE_MS:
                raise GridError(
                    f"anchor_ms must stay before the next grid marker ({next_start:.3f} ms)"
                )
        changed = False
        if elements:
            marker = elements[0]
        else:
            marker = self._create_grid_marker(resolved, anchor_ms, bpm)
            changed = True
        if anchor_ms is not None:
            changed |= marker.set("START", _fmt(anchor_ms))
        if bpm is not None:
            changed |= self._set_grid_bpm(entry, marker, bpm)
        if lock is not None and bool(lock) != resolved.locked:
            entry.set("LOCK", "1" if lock else "0")
            entry.set("LOCK_MODIFICATION_TIME", self.clock().strftime("%Y-%m-%dT%H:%M:%S"))
            changed = True
        if changed:  # an edit that changes nothing leaves the entry as it was
            self._touch(entry)
        return self._require_grid(resolved)

    def _create_grid_marker(
        self, track: Track, anchor_ms: float | None, bpm: float | None
    ) -> Element:
        bpm = bpm or track.bpm
        if anchor_ms is None or not bpm:
            raise GridError("The track has no grid: give anchor_ms (and bpm if the track has none)")
        marker = Element.new(
            "CUE_V2",
            [
                ("NAME", NEW_GRID_NAME), ("DISPL_ORDER", "0"), ("TYPE", str(int(CueType.GRID))),
                ("START", _fmt(anchor_ms)), ("LEN", _fmt(0.0)), ("REPEATS", "-1"), ("HOTCUE", "-1"),
            ],
        )
        marker.append(Element.new("GRID", [("BPM", _fmt(bpm))]))
        _insert_entry_child(track.element, marker, first_of_tag=True)
        return marker

    @staticmethod
    def _set_grid_bpm(entry: Element, marker: Element, bpm: float) -> bool:
        """Write the BPM to the marker and to ``TEMPO``; True if anything changed."""
        changed = True
        grid = marker.find("GRID")
        if grid is None:
            marker.append(Element.new("GRID", [("BPM", _fmt(bpm))]))
        else:
            changed = grid.set("BPM", _fmt(bpm))
        tempo = entry.find("TEMPO")
        if tempo is None:
            _insert_entry_child(entry, Element.new("TEMPO", [("BPM", _fmt(bpm))]))
            return True
        return tempo.set("BPM", _fmt(bpm)) or changed

    def _grid_sections(
        self, track: Track, beats_per_bar: int = BEATS_PER_BAR
    ) -> list[_GridSection]:
        """Tempo sections of the grid (one per marker); see the module notes."""
        if isinstance(beats_per_bar, bool) or not isinstance(beats_per_bar, int) or beats_per_bar < 1:
            raise GridError(f"beats_per_bar must be a positive integer, got {beats_per_bar!r}")
        self._require_grid(track)
        fallback = track.bpm or 0.0
        markers = []
        for marker in self.grid_markers(track):
            bpm = marker.bpm if marker.bpm > 0 else fallback
            if bpm <= 0:
                raise GridError(f"The grid marker at {marker.start_ms:.3f} ms has no valid BPM")
            markers.append((marker.start_ms, bpm))
        return _grid_sections(markers, beats_per_bar)

    def _bpm_at(self, track: Track, position_ms: float) -> float:
        """BPM of the grid section that contains ``position_ms``."""
        sections = self._grid_sections(track)
        return _last_section(sections, lambda s: s.start_ms <= position_ms).bpm

    def bar_to_ms(
        self, track: TrackRef, bar: float, beat: float = 1.0, beats_per_bar: int = BEATS_PER_BAR
    ) -> float:
        """Position of ``bar``/``beat`` (1-based; bar 1 beat 1 = first grid marker).

        With several grid markers, each one starts a new bar at its own BPM.
        """
        bar, beat = _finite("bar", bar, GridError), _finite("beat", beat, GridError)
        sections = self._grid_sections(self.track(track), beats_per_bar)
        index = bar - 1
        section = _last_section(sections, lambda s: s.first_bar <= index)
        beats = (index - section.first_bar) * beats_per_bar + (beat - 1)
        return section.start_ms + beats * 60000.0 / section.bpm

    def ms_to_bar(
        self, track: TrackRef, ms: float, beats_per_bar: int = BEATS_PER_BAR
    ) -> tuple[int, float]:
        """Inverse of :meth:`bar_to_ms`: returns ``(bar, beat)``, beat in [1, 5)."""
        ms = _finite("ms", ms, GridError)
        sections = self._grid_sections(self.track(track), beats_per_bar)
        section = _last_section(sections, lambda s: s.start_ms <= ms)
        # Rounded to a millionth of a beat (well under a microsecond) so float noise
        # such as 31.9999999996 beats counts as bar 9, beat 1 and not bar 8, beat 4.99...
        beats = round((ms - section.start_ms) * section.bpm / 60000.0, 6)
        bar_index, beat_offset = divmod(beats, beats_per_bar)
        return section.first_bar + int(bar_index) + 1, beat_offset + 1

    def house_cues(
        self,
        track: TrackRef,
        drop_bar: int,
        loop_bar: int,
        *,
        loop_bars: int = 8,
        names: bool = True,
    ) -> list[Cue]:
        """Apply the house hot cue pattern (bars are 1-based on the grid).

        1 = first beat of the grid, 2 = ``drop_bar - 16``, 3 = ``drop_bar - 8``,
        4 = ``drop_bar``, 5 = loop of ``loop_bars`` bars starting at
        ``loop_bar``. Existing cues on hot cues 1-5 are replaced.
        """
        resolved = self.track(track)
        self._require_grid(resolved)
        if drop_bar - 16 < 1:
            raise CueError("drop_bar must be at least 17 (a cue goes 16 bars before the drop)")
        if loop_bar < 1 or loop_bars < 1:
            raise CueError("loop_bar and loop_bars must be at least 1")
        loop_end = self.bar_to_ms(resolved, loop_bar + loop_bars)
        loop_length = loop_end - self.bar_to_ms(resolved, loop_bar)
        playtime = resolved.playtime_s
        if playtime and loop_end > playtime * 1000:
            raise CueError("The loop would end after the end of the track")
        plan = [
            (1, 1, "Start", CueType.CUE, None),
            (2, drop_bar - 16, "Drop -16", CueType.CUE, None),
            (3, drop_bar - 8, "Drop -8", CueType.CUE, None),
            (4, drop_bar, "Drop", CueType.CUE, None),
            (5, loop_bar, f"Loop {loop_bars}", CueType.LOOP, loop_length),
        ]
        for slot, bar, _label, _kind, _length in plan:  # validate all before changing any
            self._resolve_position(resolved, None, bar, 1.0)
            self._replaceable_hotcue(resolved.element, slot, replace=True)
        return [
            self.set_cue(resolved, kind, bar=bar, hotcue=slot,
                         name=label if names else None, length_ms=length)
            for slot, bar, label, kind, length in plan
        ]

    # -- metadata -------------------------------------------------------------

    def set_metadata(self, track: TrackRef, **fields: Any) -> Track:
        """Set track metadata. ``None`` or ``""`` removes a field.

        Fields: title, artist, album, track_number, genre, comment, comment2,
        label, producer, remixer, mix, catalog_no, key_text, ranking (0-255),
        rating (0-5 stars, stored as ranking), color (0-7), release_date
        (``YYYY/M/D``), musical_key (0-23).
        """
        resolved = self.track(track)
        if "rating" in fields:
            stars = fields.pop("rating")
            valid = isinstance(stars, int) and not isinstance(stars, bool) and 0 <= stars <= 5
            if stars is not None and not valid:
                raise MetadataError("rating must be an integer between 0 and 5")
            fields["ranking"] = None if stars is None else stars * 51
        unknown = sorted(set(fields) - set(_METADATA_FIELDS))
        if unknown:
            raise MetadataError(f"Unknown metadata field(s): {', '.join(unknown)}")
        values = {name: self._metadata_value(name, value) for name, value in fields.items()}
        entry = resolved.element
        changed = False
        for name, value in values.items():
            changed |= self._apply_metadata(entry, *_METADATA_FIELDS[name], value)
        if changed:
            self._touch(entry)
        return resolved

    @staticmethod
    def _metadata_value(name: str, value: Any) -> str | None:
        if value is None or value == "":
            return None
        if name in _INT_RANGES:
            low, high = _INT_RANGES[name]
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise MetadataError(f"{name} must be an integer between {low} and {high}")
            return str(value)
        if name == "release_date" and not re.fullmatch(r"\d{4}/\d{1,2}/\d{1,2}", str(value)):
            raise MetadataError("release_date must look like YYYY/M/D")
        _check_xml_text(str(value))  # validate every field before changing any
        return str(value)

    @staticmethod
    def _apply_metadata(entry: Element, tag: str, attr: str, value: str | None) -> bool:
        target = entry if not tag else entry.find(tag)
        if value is None:
            return target.remove(attr) if target is not None else False
        if target is None:
            target = Element.new(tag)
            _insert_entry_child(entry, target)
        return target.set(attr, value)

    # -- playlists ------------------------------------------------------------

    @staticmethod
    def _split_path(path: str | Sequence[str]) -> tuple[str, ...]:
        if isinstance(path, str):
            return tuple(part for part in path.split("/") if part)
        return tuple(path)

    def _playlist_root(self, create: bool = False) -> Element | None:
        playlists = self._root.find("PLAYLISTS")
        if playlists is None:
            if not create:
                return None
            playlists = Element.new("PLAYLISTS")
            anchor = self._root.find("INDEXING")
            children = self._root.children
            position = children.index(anchor) if anchor is not None else len(children)
            self._root.insert(position, playlists)
        root = playlists.find("NODE")
        if root is None and create:
            root = self._new_node("$ROOT", folder=True)
            playlists.append(root)
        return root

    @staticmethod
    def _new_node(name: str, *, folder: bool) -> Element:
        node = Element.new("NODE", [("TYPE", "FOLDER" if folder else "PLAYLIST"), ("NAME", name)])
        if folder:
            node.append(Element.new("SUBNODES", [("COUNT", "0")]))
        else:
            attrs = [("ENTRIES", "0"), ("TYPE", "LIST"), ("UUID", uuid.uuid4().hex)]
            node.append(Element.new("PLAYLIST", attrs))
        return node

    @staticmethod
    def _subnodes(node: Element) -> Element | None:
        return node.find("SUBNODES") if node.get("TYPE") == "FOLDER" else None

    def _child_node(self, node: Element, name: str) -> Element | None:
        subnodes = self._subnodes(node)
        if subnodes is None:
            return None
        return next((n for n in subnodes.findall("NODE") if n.get("NAME") == name), None)

    def _find_node(self, path: str | Sequence[str]) -> Element:
        parts = self._split_path(path)
        node = self._playlist_root()
        if node is None:
            raise PlaylistError("The collection has no playlists")
        for depth, name in enumerate(parts):
            child = self._child_node(node, name)
            if child is None:
                raise PlaylistError(f"Playlist node not found: {'/'.join(parts[: depth + 1])}")
            node = child
        return node

    def _node_to_model(self, node: Element, path: tuple[str, ...]) -> PlaylistNode:
        kind = (node.get("TYPE") or "").lower()
        model = PlaylistNode(name=node.get("NAME") or "", kind=kind, path=path)
        playlist = node.find("PLAYLIST")
        if playlist is not None:
            model.uuid = playlist.get("UUID")
            model.track_keys = [
                key.get("KEY") or ""
                for entry in playlist.findall("ENTRY")
                for key in entry.findall("PRIMARYKEY")
            ]
        subnodes = self._subnodes(node)
        if subnodes is not None:
            model.children = [
                self._node_to_model(child, path + (child.get("NAME") or "",))
                for child in subnodes.findall("NODE")
            ]
        return model

    def playlists(self) -> PlaylistNode:
        """The playlist tree; the returned root is ``$ROOT`` with path ``()``."""
        root = self._playlist_root()
        if root is None:
            return PlaylistNode(name="$ROOT", kind="folder", path=())
        return self._node_to_model(root, ())

    def playlist(self, path: str | Sequence[str]) -> PlaylistNode:
        parts = self._split_path(path)
        return self._node_to_model(self._find_node(parts), parts)

    @staticmethod
    def _update_count(subnodes: Element) -> None:
        subnodes.set("COUNT", str(len(subnodes.findall("NODE"))))

    def create_playlist(
        self, path: str | Sequence[str], *, folder: bool = False, exist_ok: bool = False
    ) -> PlaylistNode:
        """Create a playlist (or folder), creating missing parent folders."""
        parts = self._split_path(path)
        if not parts:
            raise PlaylistError("A playlist path cannot be empty")
        for name in parts:  # validate every name before creating any folder
            _check_xml_text(name)
        node = self._playlist_root(create=True)
        assert node is not None
        for depth, name in enumerate(parts):
            last = depth == len(parts) - 1
            subnodes = self._subnodes(node)
            if subnodes is None and node.get("TYPE") == "FOLDER":
                subnodes = Element.new("SUBNODES", [("COUNT", "0")])  # an empty folder
                node.append(subnodes)
            if subnodes is None:
                raise PlaylistError(f"{'/'.join(parts[:depth])} is not a folder")
            child = self._child_node(node, name)
            if child is None:
                child = self._new_node(name, folder=folder or not last)
                subnodes.append(child)
                self._update_count(subnodes)
            elif last and not exist_ok:
                raise PlaylistError(f"Playlist node already exists: {'/'.join(parts)}")
            elif last and child.get("TYPE") != ("FOLDER" if folder else "PLAYLIST"):
                kind = (child.get("TYPE") or "unknown").lower()
                raise PlaylistError(f"{'/'.join(parts)} exists as a {kind}, not a "
                                    f"{'folder' if folder else 'playlist'}")
            node = child
        return self._node_to_model(node, parts)

    def create_folder(self, path: str | Sequence[str], *, exist_ok: bool = False) -> PlaylistNode:
        return self.create_playlist(path, folder=True, exist_ok=exist_ok)

    def rename_playlist(self, path: str | Sequence[str], new_name: str) -> PlaylistNode:
        parts = self._split_path(path)
        if not parts:
            raise PlaylistError("The root folder cannot be renamed")
        if not new_name or "/" in new_name:
            raise PlaylistError("The new name must be non-empty and must not contain '/'")
        node = self._find_node(parts)
        parent = self._find_node(parts[:-1])
        if new_name != parts[-1] and self._child_node(parent, new_name) is not None:
            raise PlaylistError(f"A node named {new_name!r} already exists in that folder")
        node.set("NAME", new_name)
        return self._node_to_model(node, parts[:-1] + (new_name,))

    def delete_playlist(self, path: str | Sequence[str]) -> None:
        """Delete a playlist or a folder with everything inside it."""
        parts = self._split_path(path)
        if not parts:
            raise PlaylistError("The root folder cannot be deleted")
        node = self._find_node(parts)
        subnodes = node.parent
        assert subnodes is not None
        subnodes.remove_child(node)
        self._update_count(subnodes)

    def _list_playlist(self, path: str | Sequence[str]) -> Element:
        node = self._find_node(path)
        playlist = node.find("PLAYLIST")
        if node.get("TYPE") != "PLAYLIST" or playlist is None:
            raise PlaylistError(f"{'/'.join(self._split_path(path))} is not a playlist")
        if playlist.get("TYPE", "LIST") != "LIST":
            raise PlaylistError("Only static playlists (TYPE LIST) can be edited")
        return playlist

    @staticmethod
    def _playlist_entry(key: str) -> Element:
        entry = Element.new("ENTRY")
        entry.append(Element.new("PRIMARYKEY", [("TYPE", "TRACK"), ("KEY", key)]))
        return entry

    @staticmethod
    def _entry_key(entry: Element) -> str | None:
        primary = entry.find("PRIMARYKEY")
        return primary.get("KEY") if primary is not None else None

    def add_tracks(
        self,
        path: str | Sequence[str],
        tracks: Iterable[TrackRef],
        *,
        allow_duplicates: bool = False,
    ) -> int:
        """Append tracks to a playlist; returns how many were added."""
        playlist = self._list_playlist(path)
        keys = [self.track(ref).key for ref in tracks]
        present = {self._entry_key(e) for e in playlist.findall("ENTRY")}
        added = 0
        for key in keys:
            if not allow_duplicates and key in present:
                continue
            playlist.append(self._playlist_entry(key))
            present.add(key)
            added += 1
        playlist.set("ENTRIES", str(len(playlist.findall("ENTRY"))))
        return added

    def remove_tracks(self, path: str | Sequence[str], tracks: Iterable[TrackRef | str]) -> int:
        """Remove every occurrence of the tracks; returns how many entries went.

        Keys and paths are accepted even if the track is not in the collection,
        so orphan entries can be cleaned up. A key or path that is literally
        in the playlist is used as is; otherwise it is resolved like
        :meth:`track` (which also ignores case in Windows paths).
        """
        playlist = self._list_playlist(path)
        present = {self._entry_key(e) for e in playlist.findall("ENTRY")}
        keys = set()
        for ref in tracks:
            if isinstance(ref, Track):
                keys.add(self.track(ref).key)
                continue
            exact = {ref}
            try:
                exact.add(path_to_location(ref).key)
            except ValueError:
                pass
            if exact & present:
                keys |= exact & present
                continue
            try:
                keys.add(self.track(ref).key)
            except TrackNotFoundError:
                pass  # in neither the playlist nor the collection: nothing to remove
        removed = 0
        for entry in playlist.findall("ENTRY"):
            if self._entry_key(entry) in keys:
                playlist.remove_child(entry)
                removed += 1
        playlist.set("ENTRIES", str(len(playlist.findall("ENTRY"))))
        return removed

    # -- relocation -----------------------------------------------------------

    def _volume_id(self, volume: str) -> str | None:
        live = _windows_volume_id(volume)
        if live:
            return live
        seen = Counter(
            loc.get("VOLUMEID")
            for loc in self._collection.iter("LOCATION")
            if loc.get("VOLUME") == volume and loc.get("VOLUMEID")
        )
        return seen.most_common(1)[0][0] if seen else None

    @staticmethod
    def _cell_location(cell: Element) -> Location:
        return Location(
            cell.get("VOLUME", "") or "", cell.get("DIR", "") or "", cell.get("FILE", "") or ""
        )

    def relocate(
        self,
        old_prefix: str | os.PathLike[str],
        new_prefix: str | os.PathLike[str],
        *,
        case_sensitive: bool = False,
        dry_run: bool = False,
        touch: bool = True,
    ) -> RelocateResult:
        """Move every track and remix cell under ``old_prefix`` to ``new_prefix``.

        Prefixes are filesystem paths (``"D:/Music"``) matched on whole path
        components. Updates track ``LOCATION``, playlist ``PRIMARYKEY``,
        every ``CELL`` and remix set file locations in one go. Every new
        location is validated before anything changes; nothing is changed
        when ``dry_run`` is True.
        """
        old = _normalize_path(old_prefix).rstrip("/")
        new = _normalize_path(new_prefix).rstrip("/")
        if not old or not new:
            raise RelocateError("Prefixes cannot be empty")
        return self._relocate(
            _prefix_mapper(old, new, case_sensitive), None, dry_run=dry_run, touch=touch
        )

    def relocate_track(
        self,
        track: TrackRef,
        new_path: str | os.PathLike[str],
        *,
        dry_run: bool = False,
        touch: bool = True,
    ) -> RelocateResult:
        """Point one track (and its playlist entries and cells) to ``new_path``."""
        resolved = self.track(track)
        old_path, target = resolved.path, _normalize_path(new_path)

        def mapper(path: str) -> str | None:
            return target if path == old_path else None

        return self._relocate(mapper, resolved.element, dry_run=dry_run, touch=touch)

    def _relocate(
        self,
        mapper: Callable[[str], str | None],
        only: Element | None,
        *,
        dry_run: bool,
        touch: bool,
    ) -> RelocateResult:
        entries = [only] if only is not None else self._entries()
        volume_ids: dict[str, str | None] = {}  # looked up once per volume
        plan: list[tuple[Element, Location, Location]] = []
        for entry in entries:
            old_location = Track(entry).location
            new_path = mapper(old_location.path)
            if new_path is not None and new_path != old_location.path:
                plan.append((entry, old_location,
                             self._new_location(old_location, new_path, volume_ids)))
        self._check_relocation(plan)
        cells = self._plan_cells(mapper)
        sets = self._plan_set_files(mapper, volume_ids)
        # Playlists may also point to a remix set file by its location key.
        key_map = {old.key: new.key for _, old, new in (*plan, *sets)}
        keys = [
            primary for primary in self._iter_primary_keys() if primary.get("KEY") in key_map
        ]
        result = RelocateResult(
            tracks=len(plan), playlist_entries=len(keys), cells=len(cells),
            changes=tuple((old.path, new.path) for _, old, new in plan), dry_run=dry_run,
            sets=len(sets),
        )
        if dry_run:
            return result
        for entry, _old, new in plan:
            self._write_location(entry, new, touch)
        for primary in keys:
            primary.set("KEY", key_map[primary.get("KEY") or ""])
        for cell, location in cells:
            cell.set("DIR", location.dir)
            cell.set("FILE", location.file)
            cell.set("VOLUME", location.volume)
        for element, _old, location in sets:
            self._write_location_element(element, location)
        self._index = None
        logger.info("Relocated %d tracks, %d playlist entries, %d cells, %d set files",
                    result.tracks, result.playlist_entries, result.cells, result.sets)
        return result

    def _plan_cells(self, mapper: Callable[[str], str | None]) -> list[tuple[Element, Location]]:
        moves = []
        for cell in self._root.iter("CELL"):
            old_path = self._cell_location(cell).path
            new_path = mapper(old_path)
            if new_path is not None and new_path != old_path:
                moves.append((cell, _relocation_target(new_path)))
        return moves

    def _plan_set_files(
        self, mapper: Callable[[str], str | None], volume_ids: dict[str, str | None]
    ) -> list[tuple[Element, Location, Location]]:
        sets_element = self._root.find("SETS")
        if sets_element is None:
            return []
        moves = []
        for set_element in sets_element.findall("SET"):
            element = set_element.find("LOCATION")
            if element is None:
                continue
            old = Location(
                element.get("VOLUME", "") or "", element.get("DIR", "") or "",
                element.get("FILE", "") or "", element.get("VOLUMEID"),
            )
            new_path = mapper(old.path)
            if new_path is not None and new_path != old.path:
                moves.append((element, old, self._new_location(old, new_path, volume_ids)))
        return moves

    def _new_location(
        self, old: Location, new_path: str, volume_ids: dict[str, str | None]
    ) -> Location:
        location = _relocation_target(new_path)
        if location.volume == old.volume:
            return location._replace(volume_id=old.volume_id)
        if location.volume not in volume_ids:
            volume_ids[location.volume] = self._volume_id(location.volume)
        return location._replace(volume_id=volume_ids[location.volume])

    def _check_relocation(self, plan: list[tuple[Element, Location, Location]]) -> None:
        new_keys = Counter(new.key for _, _, new in plan)
        clashes = [key for key, count in new_keys.items() if count > 1]
        moving = {id(entry) for entry, _, _ in plan}
        index = self._key_index()
        clashes += [
            key for key in new_keys
            if any(id(e) not in moving for e in index.get(key, []))
        ]
        if clashes:
            raise RelocateError(f"Relocation would create {len(clashes)} duplicate location(s), "
                                f"e.g. {clashes[0]!r}")

    def _write_location(self, entry: Element, location: Location, touch: bool) -> None:
        element = entry.find("LOCATION")
        if element is None:
            element = Element.new("LOCATION")
            _insert_entry_child(entry, element)
        self._write_location_element(element, location)
        if touch:
            self._touch(entry)

    @staticmethod
    def _write_location_element(element: Element, location: Location) -> None:
        element.set("DIR", location.dir)
        element.set("FILE", location.file)
        element.set("VOLUME", location.volume)
        if location.volume_id:
            element.set("VOLUMEID", location.volume_id)
        elif element.remove("VOLUMEID"):
            logger.warning("Unknown volume id for %s; VOLUMEID removed", location.volume)

    def _iter_primary_keys(self) -> Iterator[Element]:
        playlists = self._root.find("PLAYLISTS")
        if playlists is None:
            return
        # Every type: a key is the location of the file it points to, so a
        # moved file's key is stale whatever the entry type.
        yield from playlists.iter("PRIMARYKEY")

    # -- remix sets -------------------------------------------------------------

    def remix_sets(self) -> list[RemixSet]:
        sets_element = self._root.find("SETS")
        if sets_element is None:
            return []
        result = []
        for set_element in sets_element.findall("SET"):
            title = set_element.get("TITLE") or ""
            cells = []
            for slot_index, slot in enumerate(set_element.findall("SLOT")):
                for cell in slot.findall("CELL"):
                    cells.append(RemixCell(
                        set_title=title, slot=slot_index, index=_int(cell.get("INDEX")) or 0,
                        name=cell.get("CELLNAME") or "", location=self._cell_location(cell),
                    ))
            result.append(RemixSet(title, tuple(cells)))
        return result

    # -- audit ------------------------------------------------------------------

    def audit(
        self,
        *,
        tolerance_ms: float = 10.0,
        check_files: bool = True,
        include_samples: bool = False,
        path_exists: Callable[[str], bool] = os.path.exists,
    ) -> AuditReport:
        """Find common problems in the collection.

        Grid, hot cue and off-beat checks skip samples (entries with
        ``LOOPINFO``) unless ``include_samples``. A cue is off-beat when it
        is more than ``tolerance_ms`` away from beat 1 of a bar, measured from
        the closest preceding grid marker.
        """
        report = AuditReport()
        tracks = self.tracks()
        for track in tracks:
            if check_files and not path_exists(track.path):
                report.missing_files.append(track.key)
            if track.is_sample and not include_samples:
                continue
            self._audit_cues(track, tolerance_ms, report)
        self._audit_duplicates(tracks, report)
        if check_files:
            report.missing_remix_cells = [
                cell
                for remix in self.remix_sets()
                for cell in remix.cells
                if not path_exists(cell.path)
            ]
        known = set(self._key_index())
        for node in self.playlists().walk():
            for key in node.track_keys:
                if key not in known:
                    report.orphan_playlist_entries.append(("/".join(node.path), key))
        return report

    def _audit_cues(self, track: Track, tolerance_ms: float, report: AuditReport) -> None:
        cues = track.cues
        markers = sorted(
            (c.start_ms, c.grid_bpm or track.bpm or 0.0) for c in cues if c.kind is CueType.GRID
        )
        if not markers:
            report.no_grid.append(track.key)
        if not any(c.hotcue is not None for c in cues):
            report.no_hotcues.append(track.key)
        if not markers:
            return
        for cue in cues:
            if cue.kind is CueType.GRID:
                continue
            offset = _downbeat_offset(cue.start_ms, markers)
            if offset is not None and abs(offset) > tolerance_ms:
                report.off_beat_cues.append(
                    OffBeatCue(track.key, cue.index, cue.hotcue, cue.start_ms, offset)
                )

    @staticmethod
    def _audit_duplicates(tracks: list[Track], report: AuditReport) -> None:
        by_key: dict[str, list[str]] = defaultdict(list)
        by_audio: dict[str, list[str]] = defaultdict(list)
        by_title: dict[tuple[str, str], list[str]] = defaultdict(list)
        for track in tracks:
            by_key[track.key].append(track.key)
            if track.audio_id:
                by_audio[track.audio_id].append(track.key)
            if track.title and not track.is_sample:
                artist = (track.artist or "").casefold().strip()
                by_title[(artist, track.title.casefold().strip())].append(track.key)
        report.duplicate_locations = [keys for keys in by_key.values() if len(keys) > 1]
        report.duplicate_audio_ids = [keys for keys in by_audio.values() if len(set(keys)) > 1]
        report.duplicate_titles = [keys for keys in by_title.values() if len(set(keys)) > 1]


def _prefix_mapper(old: str, new: str, case_sensitive: bool) -> Callable[[str], str | None]:
    """Map paths under ``old`` to ``new``, comparing whole path components."""
    fold: Callable[[str], str] = (lambda part: part) if case_sensitive else str.casefold
    old_parts = [fold(part) for part in old.split("/")]
    size = len(old_parts)

    def mapper(path: str) -> str | None:
        parts = path.split("/")
        if len(parts) < size or [fold(part) for part in parts[:size]] != old_parts:
            return None
        return "/".join([new, *parts[size:]])

    return mapper


def _relocation_target(new_path: str) -> Location:
    try:
        return path_to_location(new_path)
    except ValueError as exc:
        raise RelocateError(str(exc)) from exc


class _GridSection(NamedTuple):
    start_ms: float
    bpm: float
    first_bar: int  # 0-based number of the bar that starts on this marker


def _grid_sections(
    markers: Sequence[tuple[float, float]], beats_per_bar: int
) -> list[_GridSection]:
    """Number the bars of a grid given its sorted ``(start_ms, bpm)`` markers.

    Each marker is a downbeat. A section holds the downbeats from its marker
    up to (not including) the next marker, so bar numbers keep counting
    across markers even when a marker is not a whole number of bars away.
    Markers closer than :data:`MARKER_TOLERANCE_MS` to the previous one are
    ignored.
    """
    sections: list[_GridSection] = []
    for start, bpm in markers:
        if not sections:
            sections.append(_GridSection(start, bpm, 0))
            continue
        previous = sections[-1]
        span = start - previous.start_ms - MARKER_TOLERANCE_MS
        if span <= 0:
            continue
        bar_ms = beats_per_bar * 60000.0 / previous.bpm
        sections.append(_GridSection(start, bpm, previous.first_bar + math.ceil(span / bar_ms)))
    return sections


def _last_section(
    sections: list[_GridSection], applies: Callable[[_GridSection], bool]
) -> _GridSection:
    """The last section for which ``applies`` is true, else the first one."""
    chosen = sections[0]
    for section in sections:
        if applies(section):
            chosen = section
    return chosen


def _downbeat_offset(position_ms: float, markers: list[tuple[float, float]]) -> float | None:
    """Signed distance from ``position_ms`` to the nearest downbeat."""
    start, bpm = markers[0]
    for marker_start, marker_bpm in markers:
        if marker_start <= position_ms:
            start, bpm = marker_start, marker_bpm
    if bpm <= 0:
        return None
    bar_ms = BEATS_PER_BAR * 60000.0 / bpm
    phase = (position_ms - start) % bar_ms
    return phase if phase <= bar_ms / 2 else phase - bar_ms
