"""MCP server: let an AI assistant work with Traktor Pro.

Two ways of working, chosen per tool:

* **Collection, settings** (``collection_*``, ``cue_*``, ``grid_set``,
  ``playlist_*``, ``setting_*``...): edit ``collection.nml`` or
  ``Traktor Settings.tsi`` directly.  Exact (milliseconds, names, whole
  collection at once) but only while Traktor is **closed**, because Traktor
  rewrites both files when it quits.  Every change is previewed first: call
  with ``apply=false`` (default) to see the diff, then again with
  ``apply=true`` to write it.  A dated copy with its MD5 is made before
  every write.
* **Live** (``live_*``): drive a running Traktor over MIDI through two
  virtual ports (loopMIDI on Windows) and the generated "Claude Control"
  mapping.  Refuses whatever would stop, replace or move the music of a deck
  that is playing (or whose state is unknown) unless ``force=true``; faders
  move in small steps.  See :mod:`traktor_mcp.live` for the exact list.

Run with ``python -m traktor_mcp`` (stdio transport).
"""

from __future__ import annotations

import contextlib
import difflib
import functools
import hashlib
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__, catalog, config, nml, process, tsi
from .live import LiveError, TraktorLive
from .midi import MidiError, MidiLink

__all__ = ["server", "main"]

logger = logging.getLogger(__name__)

INSTRUCTIONS = """Traktor Pro control.
- Collection/settings tools edit files and need Traktor CLOSED to write (traktor_close / traktor_open). They preview by default: call once with apply=false, check the diff, then repeat with apply=true.
- Live tools need Traktor OPEN with the 'Claude Control' mapping (mapping_export, then Preferences > Controller Manager > Add... > Import from disk..., called Add... > Import TSI > Import Other... in older Traktor versions; NEVER the Import button at the bottom of Preferences, which can replace all the person's controller mappings) and the loopMIDI ports. To re-import, first delete the old 'Claude Control' device (select it, check the Device dropdown shows Claude Control and never their own controller, Edit... > Delete): each import adds a device and all stay active, so two copies would act twice.
- Live safety: on a deck that is playing, or whose play state is unknown (no feedback from Traktor yet), these need force=true: loading/unloading, play_pause (it would stop the deck), cue, cup, hotcue jumps, jump_next_cue/jump_prev_cue, beatjumps, every loop action, grid edits (tap included; only lock/unlock are not) and seek_position. Faders and knobs (volume, gain, EQ, filter, tempo, crossfader, master volume, FX dry/wet, FX knobs 1-3) move in small steps while a deck that hears them may play (tempo: any deck, since synced decks follow the master) and need force=true only if their current value is unknown. Not guarded, because they change the sound on purpose or not at all: sync (may jump tempo/phase), keylock (may jump pitch), tempo_up/tempo_down (one small tempo step), tempo master, snap, quant, FX/filter switches, monitor, remix slots (start or cut their audio), hotcue delete and delete_current_hotcue, hotcue set with overwrite=true (without it, set is refused while the deck may play because it could jump), browser, save. Never force while the person is playing a set without asking.
- Tracks are referred to by their path (as collection_search returns it) or their collection key.
- Bars are 1-based and counted from the beat grid; hotcues are 1-8 as in Traktor.
- collection_backups restore previews what it would change; a settings restore keeps the current controller/keyboard mappings unless include_mappings=true.
- traktor_close refuses while a deck plays, while a deck's play state is unknown (usual right after the MIDI link opens) or when the MIDI ports are missing; ask the person, then pass assume_stopped=[decks they confirmed stopped], or ignore_playback=true only if they say so. It never kills Traktor."""

# MCPServer configures the root logger when it is created (default INFO), so the
# level is set here: INFO lines (every load/save) would flood the client's MCP log.
server = MCPServer("traktor", instructions=INSTRUCTIONS, version=__version__,
                   log_level="WARNING")

_MAX_DIFF_LINES = 120
_MAX_ATTR_CHARS = 80  # longer attribute values are shortened in diffs
_KEEP_BACKUPS = 60  # newest copies kept per file (collection, settings)
_KEEP_DAILY_DAYS = 30  # ...plus the first copy of each of these last days
_STAMP_FORMAT = "%Y%m%d-%H%M%S"
_LOCK_NAME = ".write.lock"  # in the backup folder: one writer across server processes
_LOCK_TIMEOUT_S = 60.0
# mcp runs sync tools in worker threads: one lock for every tool that writes
# files, another (reentrant) for everything that talks MIDI.
_write_lock = threading.Lock()
_live_lock = threading.RLock()
_live: TraktorLive | None = None
_link: MidiLink | None = None

#: Names of the copies made before a write (``stamp`` = %Y%m%d-%H%M%S).
#: Only files matching these are listed, restored or pruned.
_BACKUP_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "collection": (
        # nml.Collection.save: collection_<stamp>[_<n>].nml
        re.compile(r"^collection_(?P<stamp>\d{8}-\d{6})(?:_(?P<n>\d+))?\.nml$"),
        # earlier versions of restore
        re.compile(r"^collection-before-restore-(?P<stamp>\d{8}-\d{6})(?:_(?P<n>\d+))?\.nml$"),
    ),
    "settings": (
        re.compile(r"^Traktor Settings-(?P<stamp>\d{8}-\d{6})(?:_(?P<n>\d+))?\.tsi$"),
    ),
}


# Failures the person or the assistant can act on: their message is shown as is.
_EXPECTED = (nml.NmlError, tsi.TsiError, process.TraktorRunningError, process.ProcessCheckError,
             config.ConfigError, catalog.CatalogError, LiveError, MidiError,
             ValueError, KeyError, RuntimeError, FileNotFoundError, PermissionError)


def _tool(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Register ``fn`` as a tool whose errors reach the assistant with their reason.

    The MCP SDK hides the text of any exception that is not a ``ToolError``;
    here every failure is turned into one, and unexpected ones are also logged
    with their traceback.
    """
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported to the assistant
            if not isinstance(exc, _EXPECTED):
                logger.exception("tool %s failed", fn.__name__)
            message = str(exc.args[0] if isinstance(exc, KeyError) and exc.args else exc)
            name = type(exc).__name__
            raise ToolError(_home(f"{name}: {message}" if message.strip() else name)) from exc
    return server.tool()(wrapper)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def _home(value: Any) -> Any:
    """``value`` as text with the user's home folder shown as ``~``."""
    text = str(value)
    home = str(Path.home())
    if not home or home in (os.sep, "/"):
        return text
    flags = re.IGNORECASE if os.name == "nt" else 0
    # Also the escaped form 'C:\\Users\\name' of repr() and of every OSError text;
    # longest first, so the escaped form is not half replaced by the plain one.
    variants = {home, home.replace("\\", "/"), home.replace("\\", "\\\\")}
    for variant in sorted(variants, key=len, reverse=True):
        text = re.sub(re.escape(variant) + r"(?!\w)", lambda _m: "~", text, flags=flags)
    return text


def _backup_key(name: str, kind: str) -> tuple[str, int] | None:
    """``(stamp, counter)`` of a backup file name of ``kind``, or None if it is not one."""
    for pattern in _BACKUP_PATTERNS[kind]:
        match = pattern.match(name)
        if match:
            try:  # a stray file with an impossible date is not one of our copies
                time.strptime(match["stamp"], _STAMP_FORMAT)
            except ValueError:
                return None
            return match["stamp"], int(match["n"] or 0)
    return None


def _backups(folder: Path, kind: str) -> list[Path]:
    """The backups of ``kind`` in ``folder``, newest first (by the time in their name)."""
    found = [(key, p) for p in folder.iterdir()
             if p.is_file() and (key := _backup_key(p.name, kind)) is not None]
    return [p for _key, p in sorted(found, key=lambda item: item[0], reverse=True)]


def _prune_backups(folder: Path, kind: str, keep: int = _KEEP_BACKUPS,
                   daily_days: int = _KEEP_DAILY_DAYS, now: float | None = None) -> int:
    """Delete all but the ``keep`` newest backups of ``kind``; return how many went.

    The oldest copy of each of the last ``daily_days`` days is always kept:
    it holds the file as it was before that day's changes, so a long batch
    of edits never pushes out the state from before it started.  Only files
    named exactly like the copies this server makes are touched.
    """
    copies = _backups(folder, kind)  # newest first
    cutoff = time.strftime("%Y%m%d", time.localtime((time.time() if now is None else now)
                                                    - daily_days * 86400))
    first_of_day: dict[str, Path] = {}
    for copy in copies:  # newest first: the last one seen of a day is its oldest
        stamp = (_backup_key(copy.name, kind) or ("", 0))[0]
        first_of_day[stamp[:8]] = copy
    protected = {copy for day, copy in first_of_day.items() if daily_days > 0 and day >= cutoff}
    removed = 0
    for old in copies[keep:]:
        if old in protected:
            continue
        try:
            old.unlink()
            removed += 1
        except OSError:
            logger.warning("could not delete old copy %s", old.name)
    return removed


def _backup_copy(source: Path, folder: Path, prefix: str, suffix: str) -> Path:
    """Copy ``source`` to a new ``<prefix><stamp>[_n]<suffix>`` in ``folder``.

    The name is created exclusively (never overwrites), the copy gets a fresh
    modification time and is verified by MD5 against ``source``.
    """
    folder.mkdir(parents=True, exist_ok=True)
    data = source.read_bytes()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for counter in range(1000):
        copy = folder / f"{prefix}{stamp}{f'_{counter}' if counter else ''}{suffix}"
        try:
            with open(copy, "xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            continue
        if _md5(copy) != hashlib.md5(data).hexdigest() or _md5(source) != _md5(copy):
            raise RuntimeError(f"the copy {copy.name} does not match {source.name}; nothing changed")
        return copy
    raise RuntimeError(f"could not find a free name for a copy of {source.name}")


def _lock_file(handle: Any) -> None:
    """Take the exclusive OS lock on an open lock file, waiting up to _LOCK_TIMEOUT_S."""
    deadline = time.monotonic() + _LOCK_TIMEOUT_S
    while True:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise RuntimeError("another traktor-mcp server has been writing Traktor's "
                                   f"files for {_LOCK_TIMEOUT_S:g} s; try again later") from None
            time.sleep(0.05)


def _unlock_file(handle: Any) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def _writing() -> Iterator[None]:
    """One writer at a time: across threads (_write_lock) and across server
    processes (each MCP client starts its own), with a lock file in the backup folder."""
    with _write_lock:
        folder = config.backup_dir()
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / _LOCK_NAME, "a+b") as handle:
            _lock_file(handle)
            try:
                yield
            finally:
                _unlock_file(handle)


_LONG_ATTR_RE = re.compile(r'="([^"]{%d,})"' % (_MAX_ATTR_CHARS + 1))


def _shorten_attrs(text: str) -> str:
    """Replace attribute values longer than _MAX_ATTR_CHARS by a short marker.

    The marker carries a hash, so a change in a long value still shows up.
    """
    def marker(match: re.Match[str]) -> str:
        value = match.group(1)
        digest = hashlib.md5(value.encode("utf-8")).hexdigest()[:8]
        return f'="[{len(value)} chars #{digest}]"'
    return _LONG_ATTR_RE.sub(marker, text)


def _diff(before: str, after: str, name: str) -> dict[str, Any]:
    lines = list(difflib.unified_diff(_shorten_attrs(before).splitlines(),
                                      _shorten_attrs(after).splitlines(),
                                      f"{name} (now)", f"{name} (after)", n=1, lineterm=""))
    return {
        "changed": bool(lines),
        "diff": "\n".join(lines[:_MAX_DIFF_LINES]),
        "diff_truncated": len(lines) > _MAX_DIFF_LINES,
        "diff_lines": len(lines),
    }


def _saved(result: nml.SaveResult) -> dict[str, Any]:
    """A SaveResult as data, with the home folder shown as ``~``."""
    data = _plain(result)
    for key in ("path", "backup_path"):
        if data.get(key):
            data[key] = _home(data[key])
    return data


def _edit_collection(apply: bool, change: Callable[[nml.Collection], Any]) -> dict[str, Any]:
    """Load the collection, apply ``change``, preview or save it."""
    with _writing():
        path = config.collection_path()
        col = nml.Collection.load(path)
        before = col.to_string()
        result = change(col)
        after = col.to_string()
        out: dict[str, Any] = {"result": _plain(result)}
        out.update(_diff(before, after, path.name))
        if not out["changed"]:
            out["applied"] = False
            out["note"] = "nothing to change"
            return out
        if not apply:
            out["applied"] = False
            out["note"] = "preview only: call again with apply=true to write it (Traktor must be closed)"
            return out
        folder = config.backup_dir()
        saved = col.save(path, backup_dir=folder)
        pruned = _prune_backups(folder, "collection")
        out["applied"] = True
        out["saved"] = _saved(saved)
        if pruned:
            out["old_copies_deleted"] = pruned
        return out


def _plain(value: Any) -> Any:
    """Turn library results into JSON-friendly data."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if hasattr(value, "_asdict"):
        return {k: _plain(v) for k, v in value._asdict().items()}
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "__dict__"):
        return {k: _plain(v) for k, v in vars(value).items() if not k.startswith("_")}
    return str(value)


def _bar_beat(bar: int, beat: float, beats_per_bar: int = nml.BEATS_PER_BAR) -> tuple[int, float]:
    """Bar and beat for display: beat rounded to 0.001, carrying into the next bar.

    Traktor stores cue positions with limited precision, so a cue on a downbeat can
    read back as beat 4.99996; rounded alone that would show as "bar 8, beat 5"."""
    beat = round(beat, 3)
    if beat >= beats_per_bar + 1:
        bar, beat = bar + 1, round(beat - beats_per_bar, 3)
    return bar, beat


def _track_summary(col: nml.Collection, track: nml.Track) -> dict[str, Any]:
    info: dict[str, Any] = {
        "path": track.path,
        "key": track.key,
        "artist": track.artist,
        "title": track.title,
        "bpm": track.bpm,
        "musical_key": nml.musical_key_name(track.musical_key) if track.musical_key is not None else None,
        "playtime_s": track.playtime_s,
        "comment": track.comment,
    }
    grid = col.grid(track)
    info["grid"] = _plain(grid)
    cues = []
    for cue in col.cues(track):
        data = _plain(cue)
        if grid is not None and cue.kind != nml.CueType.GRID:
            data["bar"], data["beat"] = _bar_beat(*col.ms_to_bar(track, cue.start_ms))
        cues.append(data)
    info["cues"] = cues
    return info


def _live_ctl() -> TraktorLive:
    """The shared live controller, opening the MIDI ports on first use."""
    global _live, _link
    with _live_lock:
        if _live is None or _link is None or not _link.is_open:
            _link = MidiLink(config.out_port(), config.in_port()).open()
            _live = TraktorLive(_link, catalog)
        return _live


def _reset_live() -> None:
    """Close the MIDI link so the next live call opens the ports again."""
    global _live, _link
    with _live_lock:
        link, _link, _live = _link, None, None
        close = getattr(link, "close", None)
        if close is not None:
            try:
                close()
            except Exception:  # noqa: BLE001 - best effort
                logger.warning("could not close the MIDI link", exc_info=True)


def _close_live_on_exit(timeout_s: float = 5.0) -> None:
    """Close the MIDI ports when the server stops.

    Waits at most ``timeout_s`` for a live action still running (a ramp), so
    a stuck worker thread never keeps the process from exiting.
    """
    if not _live_lock.acquire(timeout=timeout_s):
        logger.warning("a live action is still running; MIDI ports left to the OS")
        return
    try:
        _reset_live()
    finally:
        _live_lock.release()


def _live_call(action: Callable[[TraktorLive], Any]) -> Any:
    """Run ``action`` on the live controller, one live action at a time.

    Ramps and presses of different calls never interleave.  After a MIDI
    error the link is closed, so the next call reopens the ports.
    """
    with _live_lock:
        try:
            return action(_live_ctl())
        except MidiError:
            _reset_live()
            raise


def _sent(messages: list[Any]) -> dict[str, Any]:
    return {"sent": len(messages), "messages": [_plain(m) for m in messages]}


def _ports_ready() -> bool:
    """Do both MIDI ports of the live link exist?"""
    from .midi import find_port, list_ports

    try:
        ports = list_ports()
    except Exception:  # noqa: BLE001 - no MIDI backend = no ports
        logger.warning("cannot list MIDI ports", exc_info=True)
        return False
    return (find_port(ports["outputs"], config.out_port()) is not None
            and find_port(ports["inputs"], config.in_port()) is not None)


# --------------------------------------------------------------------------
# Status and Traktor itself
# --------------------------------------------------------------------------

@_tool
def traktor_status() -> dict[str, Any]:
    """Is Traktor open, where are its files, and do the MIDI ports exist.

    midi_ports_ready only says the two virtual ports exist; whether Traktor has
    the 'Claude Control' mapping imported and listening on them cannot be read
    from here (live_state shows feedback once Traktor sends some)."""
    from .midi import list_ports

    status: dict[str, Any] = {"traktor_running": process.is_traktor_running()}
    try:
        root = config.traktor_root()
        status["data_folder"] = _home(root)
        status["collection_modified"] = time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(config.collection_path().stat().st_mtime))
    except (config.ConfigError, OSError) as exc:
        status["data_folder_error"] = _home(exc)
    exe = config.traktor_exe()
    status["executable"] = _home(exe) if exe else None
    try:
        ports = list_ports()
        status["midi_ports"] = ports
        status["midi_ports_ready"] = (any(config.out_port().lower() in p.lower() for p in ports["outputs"])
                                and any(config.in_port().lower() in p.lower() for p in ports["inputs"]))
    except Exception as exc:  # noqa: BLE001 - report, do not fail
        status["midi_error"] = _home(exc)
    status["live_link_open"] = bool(_link is not None and _link.is_open)
    status["backup_dir"] = _home(config.backup_dir())
    return status


@_tool
def traktor_open() -> dict[str, Any]:
    """Start Traktor (after offline edits)."""
    if process.is_traktor_running():
        return {"started": False, "note": "Traktor is already running"}
    exe = config.traktor_exe()
    if exe is None or not exe.exists():
        raise RuntimeError("Traktor's executable was not found; set TRAKTOR_MCP_EXE")
    _reset_live()  # feedback from an earlier Traktor session must not carry over
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(exe)], **_detached())
    else:
        subprocess.Popen([str(exe)], cwd=str(exe.parent), **_detached())
    return {"started": True, "executable": _home(exe)}


def _detached() -> dict[str, Any]:
    """Popen options so Traktor shares nothing with this server.

    stdin/stdout carry the MCP JSON-RPC stream: an inherited handle would let
    Traktor's output corrupt it and keep the pipes open after the server exits.
    """
    options: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                               "stderr": subprocess.DEVNULL, "close_fds": True}
    if sys.platform == "win32":
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        options["start_new_session"] = True
    return options


def _check_nothing_plays(assume_stopped: list[str] | None = None) -> None:
    """Refuse unless every deck is reported stopped or confirmed stopped by the person.

    A deck reported as playing is refused even if it is in ``assume_stopped``.
    """
    assumed = {str(d).strip().upper() for d in assume_stopped or ()}
    if not assumed <= set("ABCD"):
        raise ValueError(f"assume_stopped takes decks A-D, not {sorted(assumed - set('ABCD'))}")
    if not _ports_ready():
        raise RuntimeError(
            f"cannot tell whether music is playing: the MIDI ports {config.out_port()!r} / "
            f"{config.in_port()!r} are missing. Check Traktor yourself (ask the person), "
            "then call with ignore_playback=true")
    states = _live_call(lambda live: {d: live.is_playing(d) for d in "ABCD"})
    playing = [d for d, s in states.items() if s]
    unknown = [d for d, s in states.items() if s is None and d not in assumed]
    if playing:
        raise RuntimeError(f"deck(s) {', '.join(playing)} are playing; stop them first "
                           "(or ask the person and use ignore_playback=true)")
    if unknown:
        raise RuntimeError(
            f"play state of deck(s) {', '.join(unknown)} is unknown (Traktor only reports "
            "changes, so this is usual right after the MIDI link opens): ask the person "
            f"whether they are stopped, then call with assume_stopped={unknown!r}")


@_tool
def traktor_close(confirm: bool = False, assume_stopped: list[str] | None = None,
                  ignore_playback: bool = False, timeout_s: int = 60) -> dict[str, Any]:
    """Quit Traktor normally (it saves its collection), to allow offline edits.

    Never kills it: it is asked to quit, as closing its window does (no
    parameter forces a kill). Refused unless confirm=true (ask the person
    first). Also refused while a deck plays, while the play state of a deck
    is unknown (read over the live MIDI link; usual right after it opens,
    since Traktor only reports changes) and when the MIDI ports are missing.
    assume_stopped=["C", "D"]: decks with unknown state that the person
    confirmed are stopped (a deck reported playing is still refused).
    ignore_playback=true skips the whole playing check.
    """
    if not process.is_traktor_running():
        return {"closed": True, "note": "Traktor was not running"}
    if not confirm:
        raise RuntimeError("closing Traktor stops any music: ask the person, then call with confirm=true")
    # The live lock is held from the check to the quit request, so no live
    # action (play_pause...) can start a deck in between.
    with _live_lock:
        if not ignore_playback:
            _check_nothing_plays(assume_stopped)
        names = process.traktor_process_names()
        if not names:
            _reset_live()
            return {"closed": True, "note": "Traktor was not running"}
        for name in names:
            if sys.platform == "win32":  # without /F: Traktor is asked to quit and saves
                subprocess.run(["taskkill", "/IM", name], capture_output=True, check=False)
            elif sys.platform == "darwin":
                subprocess.run(["osascript", "-e", f'quit app "{name}"'], capture_output=True, check=False)
    deadline = time.monotonic() + max(5, min(timeout_s, 300))
    while time.monotonic() < deadline:
        if not process.is_traktor_running():
            # Feedback of this Traktor session (play, loop, faders) is stale now.
            _reset_live()
            return {"closed": True}
        time.sleep(1)
    return {"closed": False, "note": "Traktor is still open (a dialog may be waiting): check its window"}


# --------------------------------------------------------------------------
# Collection: read
# --------------------------------------------------------------------------

@_tool
def collection_search(query: str = "", field: str | None = None, limit: int = 25) -> dict[str, Any]:
    """Find tracks by text (artist, title, path, comment...). field limits the search to one field.

    Reads the collection as Traktor last saved it.
    """
    col = nml.Collection.load(config.collection_path())
    limit = max(1, min(limit, 200))
    found = col.find(query, field=field, limit=limit) if query else col.tracks()[:limit]
    return {
        "total_tracks": len(col),
        "matches": [{"path": t.path, "artist": t.artist, "title": t.title, "bpm": t.bpm,
                     "musical_key": nml.musical_key_name(t.musical_key) if t.musical_key is not None else None,
                     "hotcues": sum(1 for c in t.cues if c.hotcue)} for t in found],
    }


@_tool
def collection_track(track: str) -> dict[str, Any]:
    """Everything about one track: metadata, beat grid and cues (with their bar and beat)."""
    col = nml.Collection.load(config.collection_path())
    return _track_summary(col, col.track(track))


@_tool
def collection_audit(tolerance_ms: float = 10.0, check_files: bool = True,
                     limit_per_check: int = 30) -> dict[str, Any]:
    """Check the whole collection: tracks without grid or hotcues, cues off the beat,
    missing files, duplicates, broken remix cells and playlist entries.

    tolerance_ms: how far (ms, >= 0) a cue may be from a beat; limit_per_check: 1-500."""
    if (isinstance(tolerance_ms, bool) or not isinstance(tolerance_ms, (int, float))
            or not math.isfinite(tolerance_ms) or tolerance_ms < 0):
        raise ValueError(f"tolerance_ms must be a number >= 0, not {tolerance_ms!r}")
    limit_per_check = max(1, min(limit_per_check, 500))
    col = nml.Collection.load(config.collection_path())
    report = col.audit(tolerance_ms=tolerance_ms, check_files=check_files)
    data = report.to_dict()
    limited = {k: (v[:limit_per_check] if isinstance(v, list) else v) for k, v in data.items()}
    return {"counts": report.counts(), "items": _plain(limited),
            "note": f"at most {limit_per_check} items per check"}


@_tool
def collection_playlists(path: str | None = None, include_tracks: bool = False) -> dict[str, Any]:
    """The playlist tree, or one playlist/folder by path ("Folder/Playlist")."""
    col = nml.Collection.load(config.collection_path())
    node = col.playlist(path) if path else col.playlists()
    return node.to_dict(include_tracks=include_tracks)


@_tool
def collection_remix_sets() -> list[dict[str, Any]]:
    """Remix sets in the collection, with their cells."""
    col = nml.Collection.load(config.collection_path())
    return [_plain(s) for s in col.remix_sets()]


# --------------------------------------------------------------------------
# Collection: edit (Traktor closed; preview first)
# --------------------------------------------------------------------------

@_tool
def cue_set(track: str, hotcue: int | None = None, kind: str = "cue",
            bar: float | None = None, beat: float = 1.0, start_ms: float | None = None,
            name: str | None = None, length_beats: float | None = None,
            apply: bool = False) -> dict[str, Any]:
    """Add or replace a cue. Position by bar (and beat, from the grid) or by start_ms: exactly one.

    kind: cue, fade_in, fade_out, load, loop (length_beats for loops).
    The beat grid is changed with grid_set. hotcue 1-8 or none for a memory cue.
    """
    if (bar is None) == (start_ms is None):
        raise ValueError("give the position as bar (with beat) or as start_ms, exactly one of them")

    def change(col: nml.Collection) -> Any:
        t = col.track(track)
        if bar is not None:
            return col.set_cue(t, kind, bar=bar, beat=beat, hotcue=hotcue, name=name,
                               length_beats=length_beats)
        return col.set_cue(t, kind, start_ms, hotcue=hotcue, name=name, length_beats=length_beats)
    return _edit_collection(apply, change)


@_tool
def cue_edit(track: str, action: str, hotcue: int | None = None, index: int | None = None,
             bar: float | None = None, beat: float = 1.0, start_ms: float | None = None,
             to_hotcue: int | None = None, name: str | None = None,
             apply: bool = False) -> dict[str, Any]:
    """Move, rename or delete a cue, chosen by hotcue (1-8) or by index (collection_track).

    action: move (bar/beat or start_ms, and/or to_hotcue), rename (name), delete.
    """
    def change(col: nml.Collection) -> Any:
        t = col.track(track)
        if action == "move":
            return col.move_cue(t, hotcue=hotcue, index=index, start_ms=start_ms,
                                bar=bar, beat=beat, to_hotcue=to_hotcue)
        if action == "rename":
            if name is None:
                raise ValueError("rename needs name")
            return col.rename_cue(t, name, hotcue=hotcue, index=index)
        if action == "delete":
            return col.delete_cue(t, hotcue=hotcue, index=index)
        raise ValueError("action must be move, rename or delete")
    return _edit_collection(apply, change)


@_tool
def cues_house_pattern(track: str, drop_bar: int, loop_bar: int, loop_bars: int = 8,
                       apply: bool = False) -> dict[str, Any]:
    """Set the 5 standard hotcues: 1 first downbeat, 2 drop-16 bars, 3 drop-8 bars,
    4 drop, 5 a loop of loop_bars bars (8 by default) starting at loop_bar.

    Replaces whatever hotcues 1-5 hold now (hotcues 6-8 and memory cues stay)."""
    return _edit_collection(apply, lambda col: col.house_cues(col.track(track), drop_bar, loop_bar,
                                                              loop_bars=loop_bars))


@_tool
def grid_set(track: str, anchor_ms: float | None = None, bpm: float | None = None,
             lock: bool | None = None, apply: bool = False) -> dict[str, Any]:
    """Change the beat grid: anchor (first downbeat, ms), BPM and/or lock."""
    return _edit_collection(apply, lambda col: col.set_grid(col.track(track), anchor_ms=anchor_ms,
                                                            bpm=bpm, lock=lock))


@_tool
def metadata_set(track: str, fields: dict[str, Any], apply: bool = False) -> dict[str, Any]:
    """Change track tags: title, artist, album, genre, comment, comment2, label, remixer,
    mix, key_text, rating (0-5), color (0-7), musical_key (0-23)... None/"" clears a field."""
    return _edit_collection(apply, lambda col: col.set_metadata(col.track(track), **fields))


@_tool
def playlist_edit(action: str, path: str, new_name: str | None = None,
                  tracks: list[str] | None = None, apply: bool = False) -> dict[str, Any]:
    """Playlists: action create, create_folder, rename (new_name), delete, add or remove (tracks).

    add needs tracks of the collection; remove also takes entries whose track is no
    longer in the collection (by the key or path the playlist holds)."""
    def change(col: nml.Collection) -> Any:
        if action == "create":
            return col.create_playlist(path)
        if action == "create_folder":
            return col.create_folder(path)
        if action == "rename":
            if not new_name:
                raise ValueError("rename needs new_name")
            return col.rename_playlist(path, new_name)
        if action == "delete":
            return col.delete_playlist(path)
        if action in ("add", "remove"):
            if not tracks:
                raise ValueError(f"{action} needs tracks")
            if action == "add":
                return col.add_tracks(path, [col.track(t) for t in tracks])
            # As given: remove_tracks also finds orphan entries (track gone from the collection).
            return col.remove_tracks(path, list(tracks))
        raise ValueError("action must be create, create_folder, rename, delete, add or remove")
    return _edit_collection(apply, change)


@_tool
def tracks_relocate(old_prefix: str, new_prefix: str, apply: bool = False) -> dict[str, Any]:
    """Point tracks at a new folder or drive (e.g. E:\\Music -> D:\\Music): changes the track
    locations, every playlist entry and every remix cell together."""
    return _edit_collection(apply, lambda col: col.relocate(old_prefix, new_prefix))


@_tool
def collection_backups(restore: str | None = None, apply: bool = False,
                       file: str = "collection", include_mappings: bool = False) -> dict[str, Any]:
    """List the copies made before each change, or restore one (restore=file name, apply=true).

    file: "collection" (collection.nml, default) or "settings" (Traktor Settings.tsi).
    The preview (apply=false) shows what the restore would change: a diff for the
    collection, the changed preferences for the settings.  A settings restore keeps
    the current controller and keyboard mappings unless include_mappings=true.
    Restoring needs Traktor closed; the current file is copied first (verified by MD5)
    and the copy is written atomically.
    """
    if file not in _BACKUP_PATTERNS:
        raise ValueError(f"file must be one of {', '.join(_BACKUP_PATTERNS)}")
    folder = config.backup_dir()
    copies = _backups(folder, file)
    listing = []
    for p in copies[:50]:
        stamp, counter = _backup_key(p.name, file) or ("", 0)
        taken = time.strftime("%Y-%m-%d %H:%M:%S", time.strptime(stamp, _STAMP_FORMAT))
        listing.append({"name": p.name, "taken": taken + (f" (#{counter})" if counter else ""),
                        "size": p.stat().st_size})
    if restore is None:
        return {"file": file, "backup_dir": _home(folder), "count": len(copies), "copies": listing}
    source = folder / restore
    if _backup_key(restore, file) is None or not source.is_file() or source.parent != folder:
        other = next((k for k in _BACKUP_PATTERNS if k != file and _backup_key(restore, k)), None)
        hint = f" (that is a {other} copy: call with file={other!r})" if other else ""
        raise ValueError(f"no {file} copy named {restore!r} in the backup folder{hint}")
    if file == "collection":
        restored = nml.Collection.load(source)  # must parse
        if restored.to_bytes() != source.read_bytes():
            raise RuntimeError(f"{restore} does not read back byte for byte; not restored")
    else:
        tsi.settings(source, hide_private=True)  # must parse
    if not apply:
        out: dict[str, Any] = {"note": "preview: call again with apply=true (Traktor closed) to restore",
                               "file": file, "copy": restore}
        if file == "collection":
            path = config.collection_path()
            try:
                current = nml.Collection.load(path).to_string()
            except (nml.NmlError, OSError):  # a broken current file is a reason to restore
                current = path.read_bytes().decode("utf-8", "replace") if path.exists() else ""
            out.update(_diff(current, restored.to_string(), path.name))
        else:
            out.update(_settings_preview(source, include_mappings))
        return out
    with _writing():
        if file == "collection":
            saved = restored.save(config.collection_path(), backup_dir=folder)
            pruned = _prune_backups(folder, "collection")
            return {"restored": restore, "md5": saved.md5,
                    "previous_saved_as": saved.backup_path.name if saved.backup_path else None,
                    **({"old_copies_deleted": pruned} if pruned else {})}
        return _restore_settings(source, folder, include_mappings)


def _settings_to_write(source: Path, include_mappings: bool) -> tuple[bytes, list[str]]:
    """The bytes a restore of ``source`` writes, and the mapping entries kept as they are now.

    Unless ``include_mappings``, the controller and keyboard mappings
    (tsi.PROTECTED_SETTINGS, never edited by setting_set) keep their current value.
    """
    data = source.read_bytes()
    target = config.settings_path()
    if include_mappings or not target.exists():
        return data, []
    current = target.read_bytes()
    kept: list[str] = []
    for name in sorted(tsi.PROTECTED_SETTINGS):
        try:
            now = tsi._find_entry(current, name)["value"]
        except tsi.SettingNotFoundError:
            now = None
        try:
            then = tsi._find_entry(data, name)
        except tsi.SettingNotFoundError:
            then = None
        if now is None and then is None:
            continue
        if now is None or then is None:
            raise ValueError(f"{name} exists only in {'the copy' if now is None else 'the current file'}, "
                             "so the current mapping cannot be kept; restore with "
                             "include_mappings=true only if the person wants that mapping")
        if now != then["value"]:
            data = data[:then.start("value")] + now + data[then.end("value"):]
            kept.append(name)
    tsi._check_document(data)
    return data, kept


def _settings_preview(source: Path, include_mappings: bool) -> dict[str, Any]:
    """Which preferences a restore of ``source`` would change (private values hidden)."""
    data, kept = _settings_to_write(source, include_mappings)
    target = config.settings_path()
    now = {s.name: s.value for s in tsi.settings(target, hide_private=False)} if target.exists() else {}
    after = {s.name: s.value for s in tsi.settings(data, hide_private=False)}
    changed = [n for n in dict.fromkeys([*now, *after]) if now.get(n) != after.get(n)]

    def shown(name: str, value: str | None) -> str | None:
        if value is None:
            return None
        if name in tsi.PROTECTED_SETTINGS:
            return f"(mapping, {len(value)} chars)"
        if tsi.is_private(name, value):
            return "(private, hidden)"
        return value if len(value) <= _MAX_ATTR_CHARS else f"{value[:_MAX_ATTR_CHARS]}...({len(value)} chars)"

    return {
        "changed": bool(changed),
        "settings_changed": [{"name": n, "now": shown(n, now.get(n)), "after": shown(n, after.get(n))}
                             for n in changed[:_MAX_DIFF_LINES]],
        "settings_changed_count": len(changed),
        "mappings_restored": [n for n in changed if n in tsi.PROTECTED_SETTINGS],
        "mappings_kept_current": kept,
    }


def _restore_settings(source: Path, folder: Path, include_mappings: bool = False) -> dict[str, Any]:
    """Put a settings copy back: Traktor closed, verified copy of the current file, atomic write."""
    if process.is_traktor_running():
        raise process.TraktorRunningError("close Traktor before restoring its settings")
    target = config.settings_path()
    data, kept = _settings_to_write(source, include_mappings)
    previous = _backup_copy(target, folder, "Traktor Settings-", ".tsi") if target.exists() else None
    # The copy takes time: Traktor may have started, or the file changed, since the first check.
    tsi._refuse_if_running(True)
    if previous is not None and _md5(target) != _md5(previous):
        raise RuntimeError(f"{target.name} changed while restoring; nothing was written "
                           f"(its new content is in {previous.name})")
    tsi._write_atomic(target, data)
    if _md5(target) != hashlib.md5(data).hexdigest():
        raise RuntimeError(f"verification failed after writing {target.name}")
    pruned = _prune_backups(folder, "settings")
    return {"restored": source.name, "md5": _md5(target),
            "previous_saved_as": previous.name if previous else None,
            "mappings_kept_current": kept,
            **({"old_copies_deleted": pruned} if pruned else {})}


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

@_tool
def settings_list(contains: str | None = None, limit: int = 100) -> dict[str, Any]:
    """Traktor's preferences (name, type, value), filtered by text. Private entries are hidden."""
    rows = tsi.settings(config.settings_path(), hide_private=True, max_value_length=200)
    if contains:
        rows = [r for r in rows if contains.lower() in r.name.lower()]
    return {"count": len(rows), "settings": [{"name": r.name, "type": r.kind, "value": r.value}
                                             for r in rows[:max(1, min(limit, 1000))]]}


@_tool
def setting_set(name: str, value: str, apply: bool = False) -> dict[str, Any]:
    """Change one preference in Traktor Settings.tsi (Traktor closed). Never the controller mappings."""
    if name in tsi.PROTECTED_SETTINGS:
        raise tsi.ProtectedSettingError(f"{name} holds controller mappings and is never edited here")
    path = config.settings_path()
    current = tsi.get_setting(path, name)
    private = tsi.is_private(name, current.value)
    # Same conversion and checks as tsi.set_setting, so a bad value fails here.
    formatted = tsi.format_value(current.type, value)
    tsi._check_list_length(current.type, current.value, formatted, name)
    result: dict[str, Any] = {"name": name, "current": "(private, hidden)" if private else current.value,
                              "new": formatted, "type": current.kind}
    if formatted == current.value:
        result.update(applied=False, note="nothing to change")
        return result
    if not apply:
        result["note"] = "preview: call again with apply=true (Traktor must be closed)"
        return result
    with _writing():
        if process.is_traktor_running():
            raise nml.TraktorRunningError("close Traktor before changing its settings")
        folder = config.backup_dir()
        copy = _backup_copy(path, folder, "Traktor Settings-", ".tsi")
        before = copy.read_bytes()  # = the file now (verified by _backup_copy)
        # Read from the verified copy, so the change applies to exactly what was backed up.
        written = tsi.set_setting(copy, path, name, value)
        expected = tsi.replace_entry_value(before, name, written.value)
        if _md5(path) != hashlib.md5(expected).hexdigest():
            raise RuntimeError(f"verification failed after writing {path.name}; "
                               f"the previous file is the copy {copy.name}")
        pruned = _prune_backups(folder, "settings")
        result.update(applied=True, written="(private, hidden)" if private else written.value,
                      backup=copy.name, backup_md5=_md5(copy))
        if pruned:
            result["old_copies_deleted"] = pruned
        return result


@_tool
def mapping_export(folder: str | None = None) -> dict[str, Any]:
    """Write 'Claude Control.tsi' (the MIDI mapping for live control) to import in
    Traktor: Preferences > Controller Manager > Add... > Import from disk... (in older
    versions Add... > Import TSI > Import Other...). That adds one device and keeps the
    person's other mappings. Each import adds a new device, so to re-import they
    first select the old 'Claude Control' device (never their own controller's)
    and use Edit... > Delete. Never tell them to use the Import button at the
    bottom of Preferences: with Controller Mappings ticked it replaces all their mappings.

    An existing file with other content is kept as 'Claude Control.tsi.<time>.bak'."""
    target_dir = Path(folder).expanduser() if folder else config.backup_dir().parent
    # Ports are named from this server's side; Traktor sees them the other way
    # round: it reads (In-Port) what we send on out_port and writes (Out-Port)
    # its feedback on in_port, which we read.
    traktor_in, traktor_out = config.out_port(), config.in_port()
    data = catalog.generate_mapping(None, traktor_in, traktor_out)
    with _write_lock:
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / "Claude Control.tsi"
        previous = None
        if target.exists() and target.read_bytes() != data:
            previous = _backup_copy(target, target_dir, "Claude Control.tsi.", ".bak")
        tsi._write_atomic(target, data)
    return {"file": _home(target), "bytes": len(data), "in_port": traktor_in,
            "out_port": traktor_out, "commands": len(catalog.names()),
            "previous_saved_as": previous.name if previous else None,
            "next": "Traktor > Preferences > Controller Manager. If a 'Claude Control' device is "
                    "already in the Device list, select it (check the Device dropdown shows "
                    "Claude Control, never your own controller) and use "
                    "Edit... > Delete: each import adds a new device and all of them stay "
                    "active, so two copies would act on every message twice. Then "
                    "Add... > Import from disk... "
                    "(older versions: Add... > Import TSI > Import Other...) > this file; "
                    f"then check In-Port '{traktor_in}' and Out-Port '{traktor_out}'. "
                    "Do NOT use the Import button at the bottom of Preferences: it can "
                    "replace all the existing controller mappings."}


# --------------------------------------------------------------------------
# Live (Traktor open, MIDI)
# --------------------------------------------------------------------------

@_tool
def live_commands(contains: str | None = None) -> list[dict[str, Any]]:
    """Commands available for live control (use their name in live_press / live_value)."""
    out = []
    for name in catalog.names():
        if contains and contains.lower() not in name:
            continue
        c = catalog.get(name)
        out.append({"name": c.name, "kind": c.kind, "targets": list(c.targets),
                    "feedback": c.out, "description": c.description})
    return out


@_tool
def live_state(deck: str | None = None) -> dict[str, Any]:
    """What Traktor reports over MIDI: per deck (play, cue, sync, loop, volume...) or global."""
    def read(live: TraktorLive) -> dict[str, Any]:
        if deck:
            return live.state(deck)
        return {"decks": {d: live.state(d) for d in "ABCD"}, "global": live.global_state()}
    return _live_call(read)


@_tool
def live_press(command: str, target: str | None = None, force: bool = False,
               hold: float | None = None) -> dict[str, Any]:
    """Press a button command (see live_commands) on a deck (A-D), FX unit or remix slot.

    Commands that stop, replace or move the music (load, unload, play_pause, cue, cup,
    hotcue_N, jump_next_cue/jump_prev_cue, beatjump_*, loop commands, grid edits) are
    refused while the deck plays or its play state is unknown, unless force=true.
    hold: seconds (0-10) between press and release, for commands that act while held
    (cue previews from the cue point until released); default a short tap."""
    return _live_call(lambda live: _sent(live.press(command, target, hold=hold, force=force)))


@_tool
def live_switch(command: str, on: bool, target: str | None = None,
                force: bool = False) -> dict[str, Any]:
    """Turn a toggle (sync_on, loop_active, keylock, snap, quant...) on or off; nothing is
    sent if already so. target: deck A-D, FX unit 1-4, or none for global toggles (snap,
    quant). force=true toggles when the state is unknown, and lets loop_active/play_pause
    change a deck that plays or may play."""
    return _live_call(lambda live: _sent(live.switch(command, target, on, force=force)))


@_tool
def live_value(command: str, value: float, target: str | None = None,
               force: bool = False) -> dict[str, Any]:
    """Set a fader or knob (volume, eq_low, filter, crossfader, tempo, fx_knob_N...) to 0.0-1.0.
    target: deck A-D, FX unit 1-4, or none for global controls (crossfader, master_volume).
    Every control except seek_position moves in small steps if a deck that can hear it may
    be playing (for tempo: any deck, synced decks follow the master); force=true sets it
    directly when its current value is unknown. seek_position needs the deck stopped or
    force=true."""
    return _live_call(lambda live: _sent(live.set_value(command, target, value, force=force)))


@_tool
def live_hotcue(deck: str, number: int, action: str = "jump", overwrite: bool = False,
                force: bool = False) -> dict[str, Any]:
    """Hotcue 1-8 of a deck: jump, set (at the playhead) or delete.
    jump is refused while the deck plays or its state is unknown unless force=true.

    Traktor does not report over MIDI which hotcues exist, and its hotcue button
    jumps to a hotcue that exists but STORES a new one at the playhead if it is
    empty: a 'jump' to an empty hotcue sets one there. To know which exist, call
    live_save_collection and then collection_track for the loaded track."""
    return _live_call(lambda live: _sent(live.hotcue(deck, number, action,
                                                     overwrite=overwrite, force=force)))


@_tool
def live_loop(deck: str, action: str, size: int | None = None, force: bool = False) -> dict[str, Any]:
    """Loops: set / set_backward (size in beats), set_selected, in, out, on, off, toggle, double, halve.
    All change what is heard: refused while the deck plays or its state is unknown unless
    force=true (which also lets on/off toggle when the loop state is unknown)."""
    return _live_call(lambda live: _sent(live.loop(deck, action, size, force=force)))


@_tool
def live_beatjump(deck: str, beats: int, force: bool = False) -> dict[str, Any]:
    """Jump forward (positive) or back (negative) by beats.
    Refused while the deck plays or its state is unknown unless force=true."""
    return _live_call(lambda live: _sent(live.beatjump(deck, beats, force=force)))


@_tool
def live_grid(deck: str, action: str, steps: int = 1, force: bool = False,
              bpm: float | None = None) -> dict[str, Any]:
    """Beat grid on a deck. action: set_marker, delete_marker, move_left, move_right, bpm_up,
    bpm_down, bpm_x2, bpm_div2, autogrid, tap, lock, unlock. steps repeats move_left,
    move_right, bpm_up, bpm_down and tap. Edits (tap included: it sets the tempo) are
    refused if the grid is locked, and while the deck plays or its state is unknown unless
    force=true; force=true also lets lock/unlock toggle when the lock state is unknown.
    More than one tap (steps) needs bpm (40-250): taps are spaced 60/bpm s, at most 32."""
    return _live_call(lambda live: _sent(live.grid(deck, action, steps, force=force, bpm=bpm)))


@_tool
def live_load(deck: str, action: str = "selected", force: bool = False) -> dict[str, Any]:
    """Load the track selected in the browser (action selected) or unload the deck (unload).
    Refused while the deck plays or its state is unknown unless force=true."""
    if action not in ("selected", "unload"):
        raise ValueError("action must be selected or unload")

    def run(live: TraktorLive) -> dict[str, Any]:
        if action == "selected":
            return _sent(live.load_selected(deck, force=force))
        return _sent(live.unload(deck, force=force))
    return _live_call(run)


@_tool
def live_browser(action: str, steps: int = 1) -> dict[str, Any]:
    """Move in Traktor's browser: up, down, tree_up, tree_down, expand, collapse..."""
    return _live_call(lambda live: _sent(live.browser(action, steps)))


@_tool
def live_save_collection() -> dict[str, Any]:
    """Ask Traktor to save its collection now (to read it with the collection tools)."""
    return _live_call(lambda live: _sent(live.save_collection()))


def main() -> None:
    try:
        server.run("stdio")
    finally:
        _close_live_on_exit()


if __name__ == "__main__":
    main()
