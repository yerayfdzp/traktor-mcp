"""Detect whether Traktor Pro is running.

Editing ``collection.nml`` or ``Traktor Settings.tsi`` while Traktor is open is
unsafe: Traktor keeps both files in memory and overwrites them on exit, so any
external change would be lost (or would corrupt the file). Writers in this
package call :func:`is_traktor_running` before touching those files.
"""

from __future__ import annotations

import csv
import io
import logging
import os
import re
import subprocess
import sys

__all__ = [
    "ProcessCheckError",
    "TraktorRunningError",
    "TRAKTOR_PROCESS_RE",
    "is_traktor_running",
    "list_process_names",
    "traktor_process_names",
]

logger = logging.getLogger(__name__)

#: Name of Traktor Pro without extension: ``Traktor``, ``Traktor Pro 4``,
#: ``Traktor Pro 4.1``, ``Traktor Pro 4 Beta``... Helpers and other programs
#: (``TraktorHelper``, ``traktor-mcp``, ``Traktor Kontrol ...``) do not match.
_NAME = r"traktor(?: pro)?(?: \d+(?:\.\d+)*)?(?: (?:beta|preview))?"
#: Executable names of Traktor Pro on Windows (``Traktor Pro 4.exe``...).
TRAKTOR_PROCESS_RE = re.compile(rf"^{_NAME}\.exe$", re.IGNORECASE)
#: Executable names on macOS (``.../Contents/MacOS/Traktor Pro 4``).
_POSIX_PROCESS_RE = re.compile(rf"^{_NAME}$", re.IGNORECASE)

_TASKLIST_TIMEOUT_S = 20
_CREATE_NO_WINDOW = 0x08000000


class TraktorRunningError(RuntimeError):
    """Raised when a write is refused because Traktor Pro is running."""


class ProcessCheckError(RuntimeError):
    """Raised when the list of running processes cannot be obtained."""


def _decode(raw: bytes) -> str:
    """Decode ``tasklist`` output (OEM code page on Windows)."""
    for encoding in ("oem", "utf-8"):
        try:
            return raw.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def _run(command: list[str]) -> bytes:
    flags = _CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            timeout=_TASKLIST_TIMEOUT_S,
            check=True,
            creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProcessCheckError(f"Could not list running processes: {exc}") from exc
    return completed.stdout


def list_process_names() -> list[str]:
    """Return the names of all running processes.

    On Windows these are image names from ``tasklist`` (``"Traktor Pro 4.exe"``);
    elsewhere they are the executable names reported by ``ps``, without
    their directory.

    Raises:
        ProcessCheckError: if the process list cannot be obtained, or comes
            back empty (a real system always has processes, so an empty list
            means the check did not work; writers must not take it as "safe").
    """
    if sys.platform == "win32":
        reader = csv.reader(io.StringIO(_decode(_run(["tasklist", "/FO", "CSV", "/NH"]))))
        names = [row[0] for row in reader if row and row[0].strip()]
    else:
        lines = _decode(_run(["ps", "-A", "-o", "comm="])).splitlines()
        names = [line.strip().rsplit("/", 1)[-1] for line in lines if line.strip()]
    if not names:
        raise ProcessCheckError("The list of running processes came back empty")
    return names


def _configured_exe_name() -> str | None:
    """Process name of ``TRAKTOR_MCP_EXE`` (``.app`` bundles: the bundle name)."""
    value = os.environ.get("TRAKTOR_MCP_EXE", "").strip().rstrip("/\\")
    name = re.split(r"[\\/]", value)[-1]
    if name.lower().endswith(".app"):
        name = name[:-4]
    return name or None


def _is_traktor(name: str) -> bool:
    pattern = TRAKTOR_PROCESS_RE if sys.platform == "win32" else _POSIX_PROCESS_RE
    if pattern.match(name):
        return True
    configured = _configured_exe_name()
    return configured is not None and name.casefold() == configured.casefold()


def traktor_process_names() -> list[str]:
    """Return the distinct names of the running Traktor Pro processes, sorted.

    Raises:
        ProcessCheckError: if the process list is unavailable.
    """
    return sorted({n for n in list_process_names() if _is_traktor(n)})


def is_traktor_running() -> bool:
    """Return True if a Traktor Pro process is running.

    Uses ``tasklist`` on Windows and ``ps`` on macOS/Linux.

    Raises:
        ProcessCheckError: if the process list is unavailable. Callers that
            write Traktor files must treat this as "unsafe" and not write.
    """
    running = traktor_process_names()
    if running:
        logger.info("Traktor is running: %s", ", ".join(running))
    return bool(running)
