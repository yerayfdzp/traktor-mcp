"""Where Traktor keeps its files, and where this server keeps its own.

Everything can be overridden with environment variables, so the server also
works with a non-standard Documents folder or another Traktor version:

``TRAKTOR_MCP_ROOT``
    Traktor's data folder (the one with ``collection.nml`` and
    ``Traktor Settings.tsi``).  Default: the newest
    ``Documents/Native Instruments/Traktor <version>`` that has a collection.
``TRAKTOR_MCP_BACKUP_DIR``
    Where copies are written before every change.  Default:
    ``%LOCALAPPDATA%/traktor-mcp/backups`` (``~/.traktor-mcp/backups`` elsewhere).
``TRAKTOR_MCP_EXE``
    Traktor's executable, for ``traktor_open``. A process with its file name
    also counts as Traktor when checking whether Traktor is running.
``TRAKTOR_MCP_OUT_PORT`` / ``TRAKTOR_MCP_IN_PORT``
    MIDI port names (default ``Claude to Traktor`` / ``Traktor to Claude``).
"""

from __future__ import annotations

import os
import re
import sys
import uuid
from pathlib import Path

__all__ = [
    "ConfigError",
    "traktor_root",
    "collection_path",
    "settings_path",
    "backup_dir",
    "traktor_exe",
    "out_port",
    "in_port",
]

COLLECTION_FILE = "collection.nml"
SETTINGS_FILE = "Traktor Settings.tsi"
_VERSION_DIR = re.compile(r"^Traktor (\d+(?:\.\d+)*)$")


class ConfigError(RuntimeError):
    """Traktor's files could not be found."""


#: FOLDERID_Documents (KnownFolders.h).
_FOLDERID_DOCUMENTS = "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}"
_EXE_VERSION = re.compile(r"(\d+(?:\.\d+)*)")


def _windows_documents() -> Path | None:
    """The Documents folder as Windows reports it (follows OneDrive/redirection)."""
    import ctypes
    from ctypes import wintypes

    class _Guid(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    guid = _Guid.from_buffer_copy(uuid.UUID(_FOLDERID_DOCUMENTS).bytes_le)
    buffer = ctypes.c_wchar_p()
    try:
        shell32, ole32 = ctypes.windll.shell32, ctypes.windll.ole32  # type: ignore[attr-defined]
        result = shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(buffer))
    except (AttributeError, OSError):
        return None
    try:
        return Path(buffer.value) if result == 0 and buffer.value else None
    finally:
        if buffer:
            ole32.CoTaskMemFree(buffer)


def _documents() -> Path:
    if sys.platform == "win32":
        known = _windows_documents()
        if known is not None:
            return known
    return Path.home() / "Documents"


def _version_key(path: Path) -> tuple[int, ...]:
    match = _VERSION_DIR.match(path.name)
    return tuple(int(p) for p in match.group(1).split(".")) if match else ()


def _exe_version(path: Path) -> tuple[int, ...]:
    """``Traktor Pro 4.1.exe`` -> ``(4, 1)``, compared as numbers (10 > 4)."""
    match = _EXE_VERSION.search(path.stem)
    return tuple(int(p) for p in match.group(1).split(".")) if match else ()


def traktor_root() -> Path:
    """Traktor's data folder."""
    override = os.environ.get("TRAKTOR_MCP_ROOT")
    if override:
        root = Path(override)
        if not (root / COLLECTION_FILE).is_file():
            raise ConfigError(f"TRAKTOR_MCP_ROOT={root} has no {COLLECTION_FILE}")
        return root
    base = _documents() / "Native Instruments"
    candidates = sorted(
        (p for p in base.glob("Traktor *") if p.is_dir() and _version_key(p)
         and (p / COLLECTION_FILE).is_file()),
        key=_version_key,
        reverse=True,
    )
    if not candidates:
        raise ConfigError(
            f"no Traktor data folder with {COLLECTION_FILE} under {base}; "
            "set TRAKTOR_MCP_ROOT"
        )
    return candidates[0]


def collection_path() -> Path:
    return traktor_root() / COLLECTION_FILE


def settings_path() -> Path:
    return traktor_root() / SETTINGS_FILE


def backup_dir() -> Path:
    override = os.environ.get("TRAKTOR_MCP_BACKUP_DIR")
    if override:
        path = Path(override)
    elif sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        path = Path(os.environ["LOCALAPPDATA"]) / "traktor-mcp" / "backups"
    else:
        path = Path.home() / ".traktor-mcp" / "backups"
    path.mkdir(parents=True, exist_ok=True)
    return path


def traktor_exe() -> Path | None:
    override = os.environ.get("TRAKTOR_MCP_EXE")
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        found = base.glob("Native Instruments/Traktor Pro */Traktor Pro *.exe")
        for exe in sorted(found, key=lambda p: (_exe_version(p), p.name), reverse=True):
            if "Backup" not in exe.parts:
                return exe
    elif sys.platform == "darwin":
        found = Path("/Applications/Native Instruments").glob("Traktor Pro */Traktor Pro *.app")
        for app in sorted(found, key=lambda p: (_exe_version(p), p.name), reverse=True):
            return app
    return None


def out_port() -> str:
    return os.environ.get("TRAKTOR_MCP_OUT_PORT", "Claude to Traktor")


def in_port() -> str:
    return os.environ.get("TRAKTOR_MCP_IN_PORT", "Traktor to Claude")
