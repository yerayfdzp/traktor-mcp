"""Read and edit Traktor Pro settings files (``.tsi``).

A ``.tsi`` file is a small XML document::

    <?xml version="1.0" encoding="UTF-8" standalone="no" ?>
    <NIXML><TraktorSettings><Entry Name="..." Type="N" Value="..."></Entry>
    ...
    </TraktorSettings>
    </NIXML>

This module offers three layers:

* **Settings** -- :func:`settings` lists the entries (optionally hiding
  private ones such as browser history or folder paths) and
  :func:`set_setting` changes one value while keeping every other byte of
  the file untouched.
* **Controller codec** -- the ``DeviceIO.Config.Controller`` entry holds a
  Base64 blob with every controller mapping.  :func:`parse` turns the blob
  into a tree of :class:`Frame` objects and :func:`serialize` turns it back
  into bytes.  ``serialize(parse(blob)) == blob`` holds for files written by
  Traktor Pro 4.1.
* **Blob access** -- :func:`read_controller_blob` and
  :func:`write_controller_blob` move that blob in and out of a ``.tsi``
  file.

Binary format reference: the public specification at
https://github.com/ivanz/TraktorMappingFileFormat/wiki and the CMDR editor
(https://github.com/cmdr-editor/cmdr).  Every frame is a 4-byte ASCII tag,
a 4-byte big-endian body size (header excluded) and the body.  Strings are
UTF-16BE prefixed by their length in characters.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import math
import os
import re
import shutil
import struct
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Sequence, Union

from lxml import etree

from . import process

__all__ = [
    "ENTRY_TYPES",
    "CONTROLLER_ENTRY",
    "PROTECTED_SETTINGS",
    "TsiError",
    "TsiFormatError",
    "SettingNotFoundError",
    "ProtectedSettingError",
    "SettingValueError",
    "CodecError",
    "Setting",
    "Frame",
    "settings",
    "get_setting",
    "set_setting",
    "is_private",
    "format_value",
    "parse",
    "serialize",
    "read_controller_blob",
    "write_controller_blob",
    "replace_entry_value",
    "build_tsi_document",
    "assignments",
    "float_to_bits",
    "bits_to_float",
]

logger = logging.getLogger(__name__)

PathLike = Union[str, "os.PathLike[str]"]

#: Entry ``Type`` attribute -> human readable kind.
ENTRY_TYPES: dict[int, str] = {
    0: "bool",
    1: "int",
    2: "float",
    3: "string",
    4: "enum",
    5: "int_list",
    6: "float_list",
    7: "string_list",
}

CONTROLLER_ENTRY = "DeviceIO.Config.Controller"
KEYBOARD_ENTRY = "DeviceIO.Config.Keyboard"

#: Entries that hold binary mapping blobs; :func:`set_setting` refuses them.
PROTECTED_SETTINGS: frozenset[str] = frozenset({CONTROLLER_ENTRY, KEYBOARD_ENTRY})

XML_DECLARATION = b'<?xml version="1.0" encoding="UTF-8" standalone="no" ?>\n'


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------


class TsiError(Exception):
    """Base class for every error raised by this module."""


class TsiFormatError(TsiError):
    """The file is not a well-formed Traktor settings document."""


class SettingNotFoundError(TsiError, KeyError):
    """The requested entry does not exist (or exists more than once)."""


class ProtectedSettingError(TsiError):
    """The entry may not be edited through :func:`set_setting`."""


class SettingValueError(TsiError, ValueError):
    """The new value does not match the entry type."""


class CodecError(TsiError):
    """The controller blob could not be decoded or encoded."""


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Setting:
    """One ``<Entry>`` of a settings file.

    ``value`` is the raw attribute text (XML entities already resolved).
    """

    name: str
    type: int
    value: str

    @property
    def kind(self) -> str:
        """Human readable name of :attr:`type` (``'int'``, ``'string'``...)."""
        return ENTRY_TYPES.get(self.type, f"type{self.type}")


_ENTRY_RE = re.compile(
    rb'<Entry Name="(?P<name>[^"]*)" Type="(?P<type>-?\d+)" Value="(?P<value>[^"]*)"'
)
# Text that looks like an entry inside these is not an entry.
_NOT_MARKUP_RE = re.compile(rb"<!--.*?-->|<!\[CDATA\[.*?\]\]>", re.DOTALL)

# Name fragments of entries that may reveal personal data (folders, history,
# account names, passwords...).  Matched case-insensitively.
_PRIVATE_NAME_PARTS: tuple[str, ...] = (
    "browser.dir.",
    "browser.list.",
    "browser.tree.",
    "browser.shortcuts",
    "browser.preparationlist",
    "history",
    "path",
    "folder",
    "directory",
    "user",
    "account",
    "login",
    "password",
    "email",
    "broadcast.",
    "recording.prefix",
    "proxy.",
    "sync.osc.sendcontrolsto",
    "lastfile",
    "recent",
)

# Values that look like file system paths, URLs or e-mail addresses.
_PRIVATE_VALUE_RE = re.compile(
    r"(^|[;\s])[A-Za-z]:[\\/]"  # Windows drive path
    r"|[\\/]:"  # Traktor-style "C:/:Users/:" path separator
    r"|\\\\"  # UNC path or escaped backslash
    r"|\\[^;]"  # any backslash path
    r"|(^|[;\s])/(Users|home|Volumes|mnt|media|private)/"  # POSIX home paths
    r"|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"  # e-mail address
    r"|https?://"  # URLs
)


def is_private(name: str, value: str) -> bool:
    """Return ``True`` if an entry may contain personal data.

    The check looks at the entry name (browser history, folders, account
    names...) and at the value (anything that looks like a path, URL or
    e-mail address).  Mapping blobs are not considered private.
    """
    if name in PROTECTED_SETTINGS:
        return False
    lowered = name.lower()
    if any(part in lowered for part in _PRIVATE_NAME_PARTS):
        return True
    return bool(_PRIVATE_VALUE_RE.search(value))


def _read_bytes(source: PathLike | bytes) -> bytes:
    if isinstance(source, (bytes, bytearray)):
        return bytes(source)
    try:
        return Path(source).read_bytes()
    except OSError as exc:
        raise TsiError(f"cannot read settings file: {exc}") from exc


_XML_ENTITIES: dict[str, str] = {
    "quot": '"', "apos": "'", "lt": "<", "gt": ">", "amp": "&",
}
_REFERENCE_RE = re.compile(r"&(#x[0-9A-Fa-f]+|#[0-9]+|quot|apos|lt|gt|amp);")


def _resolve_reference(match: re.Match[str]) -> str:
    ref = match.group(1)
    if not ref.startswith("#"):
        return _XML_ENTITIES[ref]
    code = int(ref[2:], 16) if ref.startswith("#x") else int(ref[1:])
    if code > 0x10FFFF:
        raise TsiFormatError(f"invalid character reference: {match.group(0)}")
    return chr(code)


def _unescape(raw: bytes) -> str:
    """Resolve the predefined XML entities and numeric character references."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TsiFormatError(f"invalid UTF-8 in settings file: {exc}") from exc
    return _REFERENCE_RE.sub(_resolve_reference, text)


def _escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _check_document(data: bytes) -> None:
    """Raise :class:`TsiFormatError` unless ``data`` is a settings document."""
    parser = etree.XMLParser(huge_tree=True, resolve_entities=False, no_network=True)
    try:
        root = etree.fromstring(data, parser)
    except etree.XMLSyntaxError as exc:
        raise TsiFormatError(f"invalid XML: {exc}") from exc
    if root.tag != "NIXML" or root.find("TraktorSettings") is None:
        raise TsiFormatError("missing <NIXML><TraktorSettings> root")


def _iter_entries(data: bytes) -> Iterator[re.Match[bytes]]:
    skipped = [match.span() for match in _NOT_MARKUP_RE.finditer(data)]
    for match in _ENTRY_RE.finditer(data):
        if not any(start <= match.start() < end for start, end in skipped):
            yield match


def settings(
    source: PathLike | bytes,
    *,
    hide_private: bool = True,
    max_value_length: int | None = None,
) -> list[Setting]:
    """List the entries of a settings file.

    Args:
        source: path of the ``.tsi`` file or its raw bytes.
        hide_private: leave out entries that may contain personal data
            (see :func:`is_private`).
        max_value_length: if given, longer values (such as mapping blobs)
            are cut and end with ``"...(N chars)"``.

    Returns:
        The entries in file order.
    """
    data = _read_bytes(source)
    _check_document(data)
    result: list[Setting] = []
    for match in _iter_entries(data):
        name = _unescape(match["name"])
        value = _unescape(match["value"])
        if hide_private and is_private(name, value):
            continue
        if max_value_length is not None and len(value) > max_value_length:
            value = f"{value[:max_value_length]}...({len(value)} chars)"
        result.append(Setting(name, int(match["type"]), value))
    logger.debug("read %d settings", len(result))
    return result


def _find_entry(data: bytes, name: str) -> re.Match[bytes]:
    matches = [m for m in _iter_entries(data) if _unescape(m["name"]) == name]
    if not matches:
        raise SettingNotFoundError(f"setting not found: {name!r}")
    if len(matches) > 1:
        raise SettingNotFoundError(f"setting appears {len(matches)} times: {name!r}")
    return matches[0]


def _setting(data: bytes, name: str) -> Setting:
    match = _find_entry(data, name)
    return Setting(name, int(match["type"]), _unescape(match["value"]))


def get_setting(source: PathLike | bytes, name: str) -> Setting:
    """Return one entry by its exact name (private entries included).

    Raises:
        TsiFormatError: the file is not a valid settings document.
        SettingNotFoundError: the entry is missing or appears more than once.
    """
    data = _read_bytes(source)
    _check_document(data)
    return _setting(data, name)


def _format_bool(value: Any) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int) and value in (0, 1):
        return str(value)
    if isinstance(value, str) and value.strip().lower() in ("0", "1", "true", "false"):
        return "1" if value.strip().lower() in ("1", "true") else "0"
    raise SettingValueError(f"expected a boolean, got {value!r}")


def _to_int(value: Any) -> int:
    if isinstance(value, bool):
        raise SettingValueError(f"expected an integer, got {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            pass
    raise SettingValueError(f"expected an integer, got {value!r}")


def _to_float(value: Any) -> float:
    if isinstance(value, bool):
        raise SettingValueError(f"expected a number, got {value!r}")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise SettingValueError(f"expected a number, got {value!r}") from None
    if not math.isfinite(number):
        raise SettingValueError(f"expected a finite number, got {value!r}")
    return number


def _compact_float(number: float) -> str:
    """Format like Traktor's list values (``0.5``, ``176.243``, ``0``)."""
    text = format(number, ".6g")
    if "e" in text:
        text = f"{number:.6f}".rstrip("0").rstrip(".")
    return text


def _split_list(value: Any) -> list[Any]:
    if isinstance(value, str):
        return value.split(";") if value else []
    if isinstance(value, (list, tuple)):
        return list(value)
    raise SettingValueError(f"expected a list or a ';'-separated string, got {value!r}")


# XML parsers turn tab/CR/LF inside attributes into spaces and reject the
# other control characters, so such text would not read back as written.
# Lone surrogates cannot be encoded as UTF-8 and U+FFFE/U+FFFF are not XML
# characters.
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff￾￿]")


def _check_text(text: str) -> str:
    if _CONTROL_CHAR_RE.search(text):
        raise SettingValueError(f"control characters are not allowed: {text!r}")
    return text


def format_value(entry_type: int, value: Any) -> str:
    """Convert ``value`` to the text Traktor stores for ``entry_type``.

    Raises:
        SettingValueError: the value does not fit the type.
    """
    if entry_type == 0:
        return _format_bool(value)
    if entry_type in (1, 4):
        return str(_to_int(value))
    if entry_type == 2:
        return f"{_to_float(value):.6f}"
    if entry_type == 3:
        if not isinstance(value, str):
            raise SettingValueError(f"expected a string, got {value!r}")
        return _check_text(value)
    if entry_type == 5:
        return ";".join(str(_to_int(item)) for item in _split_list(value))
    if entry_type == 6:
        return ";".join(_compact_float(_to_float(item)) for item in _split_list(value))
    if entry_type == 7:
        items = _split_list(value)
        if not all(isinstance(item, str) and ";" not in item for item in items):
            raise SettingValueError("string list items must be strings without ';'")
        return _check_text(";".join(items))
    raise SettingValueError(f"unsupported entry type {entry_type}")


def _list_length(text: str) -> int:
    return text.count(";") + 1 if text else 0


def _check_list_length(entry_type: int, old: str, new: str, name: str) -> None:
    if entry_type in (5, 6) and old and _list_length(old) != _list_length(new):
        raise SettingValueError(
            f"{name!r} holds {_list_length(old)} values; got {_list_length(new)}"
        )


def replace_entry_value(data: bytes, name: str, new_text: str) -> bytes:
    """Return ``data`` with the ``Value`` of entry ``name`` replaced.

    ``new_text`` is the unescaped value; it is XML-escaped here.  Every
    other byte of ``data`` is kept as it was.  No type checks are made.
    """
    match = _find_entry(data, name)
    encoded = _escape(new_text).encode("utf-8")
    return data[: match.start("value")] + encoded + data[match.end("value"):]


def _check_md5(path: Path, expected: str) -> None:
    if hashlib.md5(path.read_bytes()).hexdigest() != expected:
        raise TsiError(f"verification failed: {path.name} does not hold the bytes written")


def _write_atomic(path_out: PathLike, data: bytes) -> None:
    """Write ``data`` to a temporary file, check it and move it over ``path_out``.

    The MD5 of the temporary file is checked before it replaces the target
    (so a bad write never replaces it) and the target is checked afterwards.

    Raises:
        TsiError: the bytes on disk differ from ``data``.
    """
    target = Path(path_out)
    target.parent.mkdir(parents=True, exist_ok=True)
    expected = hashlib.md5(data).hexdigest()
    fd, tmp_name = tempfile.mkstemp(prefix=".tsi-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())  # on disk before it replaces the target
        _check_md5(Path(tmp_name), expected)
        if os.name != "nt" and target.exists():
            shutil.copymode(target, tmp_name)  # mkstemp creates the file as 0600
        os.replace(tmp_name, target)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    _check_md5(target, expected)


def _refuse_if_running(check_running: bool) -> None:
    if check_running and process.is_traktor_running():
        raise process.TraktorRunningError("Traktor is running; close it before changing its settings")


def set_setting(
    path_in: PathLike,
    path_out: PathLike,
    name: str,
    value: Any,
    *,
    check_running: bool = True,
) -> Setting:
    """Copy ``path_in`` to ``path_out`` with one entry changed.

    The output is byte-for-byte identical to the input except for the
    ``Value`` attribute of ``name``.  The value is converted according to
    the entry type (see :func:`format_value`); list entries must keep their
    number of items.  The result is parsed again before it is written.

    Traktor keeps its settings in memory and overwrites the file on exit, so
    with ``check_running`` (the default) nothing is written while it runs.

    Raises:
        TraktorRunningError: Traktor is running (``check_running``).
        ProcessCheckError: the running processes could not be listed.
        ProtectedSettingError: ``name`` is a mapping blob.
        SettingNotFoundError: the entry does not exist.
        SettingValueError: ``value`` does not fit the entry type.
        TsiFormatError: the input (or the result) is not valid XML.

    Returns:
        The entry as written.
    """
    if name in PROTECTED_SETTINGS:
        raise ProtectedSettingError(
            f"{name!r} holds a binary mapping; edit it with the controller codec"
        )
    data = _read_bytes(path_in)
    _check_document(data)
    match = _find_entry(data, name)
    entry_type = int(match["type"])
    new_text = format_value(entry_type, value)
    _check_list_length(entry_type, _unescape(match["value"]), new_text, name)
    result = replace_entry_value(data, name, new_text)
    _check_document(result)
    written = _setting(result, name)
    if written.value != new_text:
        raise TsiFormatError(f"value of {name!r} did not survive a re-read")
    _refuse_if_running(check_running)
    _write_atomic(path_out, result)
    logger.info("set %s (type %d) in %s", name, entry_type, Path(path_out).name)
    return written


# --------------------------------------------------------------------------
# Controller blob <-> .tsi
# --------------------------------------------------------------------------


def read_controller_blob(source: PathLike | bytes, name: str = CONTROLLER_ENTRY) -> bytes:
    """Return the decoded binary mapping stored in a settings file."""
    setting = get_setting(source, name)
    try:
        return base64.b64decode(setting.value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise CodecError(f"{name!r} is not valid Base64: {exc}") from exc


def write_controller_blob(
    path_in: PathLike,
    path_out: PathLike,
    blob: bytes,
    name: str = CONTROLLER_ENTRY,
    *,
    check_running: bool = True,
) -> None:
    """Copy ``path_in`` to ``path_out`` with the mapping blob replaced.

    ``blob`` must be a valid controller blob (it is parsed first).  Only the
    Base64 value changes; the rest of the file is kept byte for byte.  With
    ``check_running`` (the default) nothing is written while Traktor runs.

    Raises:
        TraktorRunningError: Traktor is running (``check_running``).
        ProcessCheckError: the running processes could not be listed.
        SettingValueError: ``name`` is not one of :data:`PROTECTED_SETTINGS`
            (only mapping entries hold a controller blob).
        CodecError: ``blob`` is not a valid controller blob.
    """
    if name not in PROTECTED_SETTINGS:
        raise SettingValueError(f"{name!r} does not hold a mapping blob")
    parse(blob)
    data = _read_bytes(path_in)
    _check_document(data)
    encoded = base64.b64encode(blob).decode("ascii")
    result = replace_entry_value(data, name, encoded)
    _check_document(result)
    _refuse_if_running(check_running)
    _write_atomic(path_out, result)
    logger.info("wrote %d-byte controller blob to %s", len(blob), Path(path_out).name)


def build_tsi_document(entries: Sequence[tuple[str, int, str]]) -> bytes:
    """Build a settings document in the layout Traktor writes.

    ``entries`` are ``(name, type, text)`` tuples written in the given
    order; ``text`` is escaped here.
    """
    lines = [
        f'<Entry Name="{_escape(name)}" Type="{entry_type}" '
        f'Value="{_escape(text)}"></Entry>'
        for name, entry_type, text in entries
    ]
    body = "\n".join(lines).encode("utf-8")
    data = (
        XML_DECLARATION
        + b"<NIXML><TraktorSettings>"
        + body
        + b"\n</TraktorSettings>\n</NIXML>\n"
    )
    _check_document(data)
    return data


# --------------------------------------------------------------------------
# Binary codec
# --------------------------------------------------------------------------

# Field kinds: i32 (signed), u32 (raw 32 bits), f32 (float), wstr
# (UTF-16BE with character count), astr (ASCII with byte count).
_I32 = "i32"
_U32 = "u32"
_F32 = "f32"
_WSTR = "wstr"
_ASTR = "astr"

FieldSpec = tuple[str, str]


@dataclass(frozen=True)
class _Schema:
    fields: tuple[FieldSpec, ...] = ()
    children: bool = False
    counted: bool = False
    # Number of leading fields that are always present; later ones are read
    # only while bytes remain (CMAD differs between device kinds).
    required: int | None = None


_MAPPING_SETTINGS_FIELDS: tuple[FieldSpec, ...] = (
    ("device_type", _I32),
    ("control_type", _I32),
    ("interaction_mode", _I32),
    ("target", _I32),
    ("auto_repeat", _I32),
    ("invert", _I32),
    ("soft_takeover", _I32),
    ("rotary_sensitivity", _F32),
    ("rotary_acceleration", _F32),
    ("has_value_ui", _I32),
    ("value_ui_type", _I32),
    ("set_value_to", _U32),
    ("comment", _WSTR),
    ("modifier1_id", _I32),
    ("modifier1_target", _I32),
    ("modifier1_value", _U32),
    ("modifier2_id", _I32),
    ("modifier2_target", _I32),
    ("modifier2_value", _U32),
    ("led_min_value_ui_type", _I32),
    ("led_min_controller_range", _U32),
    ("led_max_value_ui_type", _I32),
    ("led_max_controller_range", _U32),
    ("led_min_midi_range", _I32),
    ("led_max_midi_range", _I32),
    ("led_invert", _I32),
    ("led_blend", _I32),
    ("resolution_value_ui_type", _I32),
    ("resolution", _U32),
    ("use_factory_map", _I32),
)

_SCHEMAS: dict[str, _Schema] = {
    "DIOM": _Schema(children=True),
    "DIOI": _Schema(fields=(("unknown", _I32),)),
    "DEVS": _Schema(children=True, counted=True),
    "DEVI": _Schema(fields=(("device_type", _WSTR),), children=True),
    "DDAT": _Schema(children=True),
    "DDIF": _Schema(fields=(("target", _I32),)),
    "DDIV": _Schema(fields=(("version", _WSTR), ("revision", _I32))),
    "DDIC": _Schema(fields=(("comment", _WSTR),)),
    "DDPT": _Schema(fields=(("in_port", _WSTR), ("out_port", _WSTR))),
    "DDDC": _Schema(children=True),
    "DDCI": _Schema(children=True, counted=True),
    "DDCO": _Schema(children=True, counted=True),
    "DCDT": _Schema(
        fields=(
            ("midi_note", _WSTR),
            ("control_type", _I32),
            ("min_value", _F32),
            ("max_value", _F32),
            ("encoder_mode", _I32),
            ("control_id", _I32),
        )
    ),
    "DDCB": _Schema(children=True),
    "CMAS": _Schema(children=True, counted=True),
    "CMAI": _Schema(
        fields=(("binding_id", _I32), ("mapping_type", _I32), ("command_id", _I32)),
        children=True,
    ),
    "CMAD": _Schema(fields=_MAPPING_SETTINGS_FIELDS, required=25),
    "DVST": _Schema(
        fields=(
            ("unknown1", _I32),
            ("unknown2", _I32),
            ("unknown3", _I32),
            ("unknown4", _I32),
            ("xml", _ASTR),
        )
    ),
}

# DCBM is used both for the binding list (inside DDCB) and for its items.
_BINDING_LIST = _Schema(children=True, counted=True)
_BINDING_ITEM = _Schema(fields=(("binding_id", _I32), ("midi_note", _WSTR)))


def _schema_for(tag: str, parent: str | None) -> _Schema | None:
    if tag == "DCBM":
        return _BINDING_ITEM if parent == "DCBM" else _BINDING_LIST
    return _SCHEMAS.get(tag)


@dataclass
class Frame:
    """One frame of the controller blob.

    Attributes:
        tag: four-character frame identifier (``"CMAI"``...).
        fields: decoded leading values, in file order.  Counted lists have no
            ``count`` field: it is ``len(children)``.
        children: nested frames.
        extra: trailing body bytes this codec does not understand; they are
            written back unchanged.
    """

    tag: str
    fields: dict[str, Any] = field(default_factory=dict)
    children: list["Frame"] = field(default_factory=list)
    extra: bytes = b""

    def find(self, tag: str) -> "Frame | None":
        """Return the first direct child with ``tag``."""
        return next((child for child in self.children if child.tag == tag), None)

    def child(self, tag: str) -> "Frame":
        """Return the first direct child with ``tag`` or raise CodecError."""
        found = self.find(tag)
        if found is None:
            raise CodecError(f"{self.tag} has no {tag} frame")
        return found

    def iter(self, tag: str | None = None) -> Iterator["Frame"]:
        """Yield this frame and all descendants (optionally only ``tag``)."""
        if tag is None or self.tag == tag:
            yield self
        for child in self.children:
            yield from child.iter(tag)

    def __getitem__(self, key: str) -> Any:
        return self.fields[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.fields[key] = value


class _Reader:
    """Big-endian cursor over a byte buffer."""

    def __init__(self, data: bytes, start: int, end: int) -> None:
        self.data = data
        self.pos = start
        self.end = end

    @property
    def remaining(self) -> int:
        return self.end - self.pos

    def take(self, size: int) -> bytes:
        if size < 0 or self.pos + size > self.end:
            raise CodecError(f"truncated data at offset {self.pos} (need {size} bytes)")
        chunk = self.data[self.pos:self.pos + size]
        self.pos += size
        return chunk

    def i32(self) -> int:
        return struct.unpack(">i", self.take(4))[0]

    def u32(self) -> int:
        return struct.unpack(">I", self.take(4))[0]

    def read(self, kind: str) -> Any:
        if kind == _I32:
            return self.i32()
        if kind == _U32:
            return self.u32()
        if kind == _F32:
            raw = self.take(4)
            value = struct.unpack(">f", raw)[0]
            # Keep the raw bits if a float round trip would change them (NaN).
            return value if struct.pack(">f", value) == raw else raw
        if kind == _WSTR:
            length = self.i32()
            # surrogatepass keeps unpaired surrogates so the bytes round-trip.
            return self.take(length * 2).decode("utf-16-be", "surrogatepass")
        if kind == _ASTR:
            length = self.i32()
            return self.take(length).decode("latin-1")
        raise CodecError(f"unknown field kind {kind}")


def _read_fields(reader: _Reader, schema: _Schema) -> dict[str, Any]:
    values: dict[str, Any] = {}
    required = len(schema.fields) if schema.required is None else schema.required
    for index, (name, kind) in enumerate(schema.fields):
        if index >= required and reader.remaining < 4:
            break
        values[name] = reader.read(kind)
    return values


def _read_frame(reader: _Reader, parent: str | None) -> Frame:
    header = reader.take(8)
    try:
        tag = header[:4].decode("ascii")
    except UnicodeDecodeError as exc:
        raise CodecError(f"bad frame tag at offset {reader.pos - 8}") from exc
    size = struct.unpack(">I", header[4:])[0]
    body_start = reader.pos
    reader.take(size)
    body = _Reader(reader.data, body_start, body_start + size)
    schema = _schema_for(tag, parent)
    if schema is None:
        logger.debug("unknown frame %s kept as raw bytes", tag)
        return Frame(tag, extra=body.take(size))
    frame = Frame(tag, fields=_read_fields(body, schema))
    if schema.children:
        _read_children(body, frame, schema)
    frame.extra = body.take(body.remaining)
    return frame


def _read_children(body: _Reader, frame: Frame, schema: _Schema) -> None:
    if schema.counted:
        count = body.i32()
        if count < 0:
            raise CodecError(f"{frame.tag} has a negative item count")
        for _ in range(count):
            frame.children.append(_read_frame(body, frame.tag))
        return
    while body.remaining >= 8:
        frame.children.append(_read_frame(body, frame.tag))


def parse(blob: bytes) -> Frame:
    """Decode a controller blob into a :class:`Frame` tree.

    Args:
        blob: the decoded (binary) value of ``DeviceIO.Config.Controller``.

    Raises:
        CodecError: the data is truncated or malformed.
    """
    reader = _Reader(bytes(blob), 0, len(blob))
    try:
        root = _read_frame(reader, None)
    except RecursionError:
        raise CodecError("frames are nested too deeply") from None
    if reader.remaining:
        raise CodecError(f"{reader.remaining} unexpected bytes after the root frame")
    if root.tag != "DIOM":
        raise CodecError(f"root frame is {root.tag}, expected DIOM")
    return root


def _write_value(kind: str, value: Any, name: str) -> bytes:
    try:
        if kind == _I32:
            return struct.pack(">i", value)
        if kind == _U32:
            return struct.pack(">I", value)
        if kind == _F32:
            if isinstance(value, (bytes, bytearray)) and len(value) == 4:
                return bytes(value)
            return struct.pack(">f", value)
        if kind == _WSTR:
            encoded = value.encode("utf-16-be", "surrogatepass")
            return struct.pack(">i", len(encoded) // 2) + encoded
        if kind == _ASTR:
            encoded = value.encode("latin-1")
            return struct.pack(">i", len(encoded)) + encoded
    except (struct.error, AttributeError, UnicodeEncodeError) as exc:
        raise CodecError(f"cannot encode field {name!r}={value!r}: {exc}") from exc
    raise CodecError(f"unknown field kind {kind}")


def _frame_body(frame: Frame, parent: str | None) -> bytes:
    schema = _schema_for(frame.tag, parent)
    if schema is None:
        return frame.extra
    parts: list[bytes] = []
    required = len(schema.fields) if schema.required is None else schema.required
    present = [name in frame.fields for name, _ in schema.fields]
    # Optional fields are read while bytes remain, so only a prefix of them
    # can be written; trailing bytes would then be read as the next field.
    written = present.index(False) if False in present else len(present)
    if written < required:
        raise CodecError(f"{frame.tag} lacks field {schema.fields[written][0]!r}")
    if any(present[written:]):
        raise CodecError(f"{frame.tag} lacks field {schema.fields[written][0]!r} "
                         "but has later ones")
    if written < len(present) and not schema.children and len(frame.extra) >= 4:
        raise CodecError(f"{frame.tag} lacks field {schema.fields[written][0]!r} "
                         "but has trailing bytes")
    for name, kind in schema.fields[:written]:
        parts.append(_write_value(kind, frame.fields[name], name))
    if schema.children:
        if schema.counted:
            parts.append(struct.pack(">i", len(frame.children)))
        parts.extend(_frame_bytes(child, frame.tag) for child in frame.children)
    parts.append(frame.extra)
    return b"".join(parts)


def _frame_bytes(frame: Frame, parent: str | None) -> bytes:
    if len(frame.tag) != 4:
        raise CodecError(f"frame tag must have 4 characters: {frame.tag!r}")
    body = _frame_body(frame, parent)
    return frame.tag.encode("ascii") + struct.pack(">I", len(body)) + body


def serialize(root: Frame) -> bytes:
    """Encode a :class:`Frame` tree back into a controller blob."""
    try:
        return _frame_bytes(root, None)
    except RecursionError:
        raise CodecError("frames are nested too deeply") from None


# --------------------------------------------------------------------------
# Helpers for mappings
# --------------------------------------------------------------------------


def float_to_bits(value: float) -> int:
    """Return the IEEE-754 bits of ``value`` as an unsigned 32-bit int."""
    return struct.unpack(">I", struct.pack(">f", value))[0]


def bits_to_float(bits: int) -> float:
    """Inverse of :func:`float_to_bits`."""
    return struct.unpack(">f", struct.pack(">I", bits))[0]


def assignments(root: Frame) -> list[dict[str, Any]]:
    """Flatten every mapping of every device into plain dictionaries.

    Each dictionary has ``device_index``, ``device`` (device kind such as
    ``"Generic MIDI"``), ``device_comment`` (name given in the Controller
    Manager), ``midi_note`` (``None`` if unbound), ``binding_id``,
    ``mapping_type`` (0 in, 1 out), ``command_id`` and the ``CMAD`` settings
    fields (whose ``comment`` is the comment of that single assignment).
    Devices without mappings (no ``DDAT``, ``DDCB`` or ``CMAS`` frame) add
    no rows.
    """
    rows: list[dict[str, Any]] = []
    devices = root.find("DEVS")
    if devices is None:
        return rows
    for index, device in enumerate(devices.children):
        data = device.find("DDAT")
        container = data.find("DDCB") if data is not None else None
        mappings = container.find("CMAS") if container is not None else None
        if mappings is None:
            continue
        comment_frame = data.find("DDIC")
        comment = comment_frame["comment"] if comment_frame is not None else ""
        bindings = container.find("DCBM")
        notes = {
            item["binding_id"]: item["midi_note"]
            for item in (bindings.children if bindings is not None else [])
            if item.tag == "DCBM"
        }
        for mapping in mappings.children:
            if mapping.tag != "CMAI":
                continue
            row: dict[str, Any] = {
                "device_index": index,
                "device": device.fields.get("device_type"),
                "device_comment": comment,
                "midi_note": notes.get(mapping["binding_id"]),
            }
            row.update(mapping.fields)
            settings_frame = mapping.find("CMAD")
            if settings_frame is not None:
                row.update(settings_frame.fields)
            rows.append(row)
    return rows
