"""High-level live control of Traktor Pro over MIDI.

Setup flow
----------
1. **loopMIDI**: create two virtual ports, ``Claude to Traktor`` (the
   assistant writes, Traktor reads) and ``Traktor to Claude`` (Traktor writes
   its feedback, the assistant reads).  Keep loopMIDI running.
2. **Traktor**: *Preferences > Controller Manager > Add... > Import from
   disk...* (older versions: *Add... > Import TSI > Import Other...*) the
   generated ``Claude Control.tsi``
   (:func:`traktor_mcp.catalog.generate_mapping`) and check that its In-Port
   is ``Claude to Traktor`` and its Out-Port is ``Traktor to Claude``.  Not
   the *Import* button at the bottom of Preferences: with controller
   mappings ticked it replaces every mapping already there.  To re-import,
   first select the old *Claude Control* device (never the person's own
   controller) and *Edit... > Delete* it: every import adds a device and all
   stay active.
3. **Use**::

       from traktor_mcp import catalog
       from traktor_mcp.midi import MidiLink
       from traktor_mcp.live import TraktorLive

       with MidiLink() as link:
           live = TraktorLive(link, catalog)
           live.load_selected("B")          # refused if deck B is playing
           live.hotcue("B", 1, "jump")
           live.set_value("volume", "B", 0.8)  # ramps if deck B is playing

Every action is translated with :func:`traktor_mcp.catalog.midi_for`:
buttons send a press (Note On velocity 127, or CC 127) and a release (Note
Off, or CC 0); faders and knobs send one Control Change 0-127 (``Direct``
interaction).  What Traktor is doing is read from the feedback it sends on
its MIDI Out (commands with ``out=True`` in the catalog).

Safety rules
------------
* Whatever would stop, replace or move the music of a deck is refused while
  the deck is playing, and also while its play state is unknown (no feedback
  yet) when ``strict_state`` is on (the default); ``force=True`` overrides.
  That is :data:`GUARDED_COMMANDS` (loading and unloading, ``play_pause``,
  ``cue``, ``cup``, hotcue jumps, ``jump_next_cue``/``jump_prev_cue``,
  beatjumps, every loop command, beat grid edits including ``tap``) and the
  ``seek_position`` value.  ``play_pause`` on a deck known to be stopped
  starts it without ``force``.
* Volume, gain, EQ, filter, tempo, crossfader, master volume, FX dry/wet and
  FX knobs 1-3 never jump while a relevant deck plays (or may play): the
  value moves in small steps.  For tempo every deck counts (synced decks
  follow the tempo master); for mixer controls of one deck, that deck; for
  global and FX controls, any deck.  If the current value is unknown the
  change is refused unless ``force=True``.
* Not guarded: these change the sound on purpose, or not at all:
  ``sync_on`` (may jump tempo and phase), ``keylock`` (may jump the pitch),
  ``tempo_up``/``tempo_down`` (one small tempo step each), tempo master,
  snap, quant, FX and filter switches, monitor cue, remix slots (trigger
  and stop start or cut their audio), hotcue delete,
  ``delete_current_hotcue``, grid lock, browser, saving the collection.
* Toggles are only sent when the target state is known, so "loop off"
  never switches a loop *on* by mistake.
* ``hotcue(..., 'set')`` on a hotcue that may exist is refused while the
  deck plays or may play (Traktor would jump to it); ``overwrite=True``
  deletes it first.
* Every press is followed by its release, even if the hold is interrupted.
"""

from __future__ import annotations

import logging
import math
import re
import time
from typing import Any, Callable, Iterable, Protocol

from . import catalog as default_catalog
from .catalog import CatalogError, Command
from .midi import MidiMessage, MidiTransport, MidiValue

__all__ = [
    "LiveError",
    "InvalidActionError",
    "UnsafeActionError",
    "DeckPlayingError",
    "StateUnknownError",
    "CatalogLike",
    "TraktorLive",
    "DECKS",
    "GUARDED_COMMANDS",
    "GUARDED_VALUES",
    "RAMPED_COMMANDS",
    "LOOP_ACTIONS",
    "HOTCUE_ACTIONS",
    "GRID_ACTIONS",
    "BROWSER_ACTIONS",
    "PRESS_VALUE",
]

logger = logging.getLogger(__name__)

#: Deck labels.
DECKS: tuple[str, ...] = ("A", "B", "C", "D")
_SIZES = (1, 2, 4, 8, 16, 32)
#: Deck buttons refused while the deck plays or may play (they stop, replace
#: or move the music); ``force=True`` overrides.
GUARDED_COMMANDS: frozenset[str] = frozenset(
    {"load_selected", "load_next", "load_previous", "unload", "cue", "cup",
     "play_pause", "jump_next_cue", "jump_prev_cue",
     "loop_in", "loop_out", "loop_active", "loop_set", "loop_size_up", "loop_size_down",
     "set_grid_marker", "delete_grid_marker", "move_grid_marker_right",
     "move_grid_marker_left", "bpm_up_fine", "bpm_down_fine", "bpm_x2", "bpm_div2",
     "autogrid", "tap"}
    | {f"hotcue_{n}" for n in range(1, 9)}
    | {f"loop_{s}" for s in _SIZES} | {f"backward_loop_{s}" for s in _SIZES}
    | {f"beatjump_{d}_{s}" for d in ("fwd", "back") for s in _SIZES}
)
#: Deck values refused while the deck plays or may play (they jump the music).
GUARDED_VALUES: frozenset[str] = frozenset({"seek_position"})
#: Value commands that move in steps instead of jumping while music plays.
RAMPED_COMMANDS: frozenset[str] = frozenset(
    {"volume", "gain", "eq_high", "eq_mid", "eq_low", "filter", "tempo", "crossfader",
     "master_volume", "fx_dry_wet", "fx_knob_1", "fx_knob_2", "fx_knob_3"}
)
#: Value commands that are audible when *any* deck plays, even if they belong
#: to one deck: the tempo of the tempo master is followed by synced decks.
_AUDIBLE_ON_ANY_DECK: frozenset[str] = frozenset({"tempo"})
#: MIDI value of a button press (release is 0).
PRESS_VALUE = 127

HOTCUE_ACTIONS: tuple[str, ...] = ("set", "jump", "delete")
LOOP_ACTIONS: tuple[str, ...] = (
    "set", "set_backward", "set_selected", "in", "out", "on", "off", "toggle",
    "double", "halve",
)
#: grid action -> catalog command (``lock``/``unlock`` use ``bpm_lock``).
GRID_ACTIONS: dict[str, str] = {
    "set_marker": "set_grid_marker",
    "delete_marker": "delete_grid_marker",
    "move_right": "move_grid_marker_right",
    "move_left": "move_grid_marker_left",
    "bpm_up": "bpm_up_fine",
    "bpm_down": "bpm_down_fine",
    "bpm_x2": "bpm_x2",
    "bpm_div2": "bpm_div2",
    "autogrid": "autogrid",
    "tap": "tap",
    "lock": "bpm_lock",
    "unlock": "bpm_lock",
}
#: browser action -> catalog command.
BROWSER_ACTIONS: dict[str, str] = {
    "up": "browser_list_up",
    "down": "browser_list_down",
    "tree_up": "browser_tree_up",
    "tree_down": "browser_tree_down",
    "expand": "browser_tree_expand",
    "collapse": "browser_tree_collapse",
    "search": "browser_search",
    "search_clear": "browser_search_clear",
}

_REPEATABLE_GRID = frozenset({"move_right", "move_left", "bpm_up", "bpm_down", "tap"})
_GRID_EDITS = frozenset(GRID_ACTIONS) - {"lock", "unlock"}
_REPEATABLE_BROWSER = frozenset({"up", "down", "tree_up", "tree_down"})
_MAX_STEPS = 500
#: Several taps are spaced 60/bpm seconds apart; at most this many per call.
_MAX_TAPS = 32
_TAP_BPM_RANGE = (40.0, 250.0)
_MAX_BEATJUMP = 256
#: Longest button hold, in seconds (a longer one would block the caller).
_MAX_HOLD_S = 10.0
_LOOP_RE = re.compile(r"^loop_(\d+)$")
_BEATJUMP_RE = re.compile(r"^beatjump_fwd_(\d+)$")


class LiveError(Exception):
    """Base class of the errors raised by :class:`TraktorLive`."""


class InvalidActionError(LiveError, ValueError):
    """Unknown command, action, target or value."""


class UnsafeActionError(LiveError):
    """The action could interrupt or jump audible music."""


class DeckPlayingError(UnsafeActionError):
    """The deck is playing; the action would interrupt it."""


class StateUnknownError(UnsafeActionError):
    """Traktor has not reported the state the safety check needs."""


class CatalogLike(Protocol):
    """What :class:`TraktorLive` needs from :mod:`traktor_mcp.catalog`."""

    def get(self, name: str) -> Command:
        """Return the command called ``name``."""

    def names(self) -> list[str]:
        """Return every command name."""

    def midi_for(self, name: str, assignment: Any = None) -> tuple[str, int, int]:
        """Return ``(msg_type, channel, number)`` of a command target."""


Address = tuple[str, int, int]


class TraktorLive:
    """Drive Traktor through a :class:`~traktor_mcp.midi.MidiTransport`.

    Args:
        link: open MIDI link (or a fake one in tests).
        catalog: command catalog; defaults to :mod:`traktor_mcp.catalog`.
        press_seconds: time between press and release of a button.
        ramp_step: largest change (in MIDI units 0-127) per ramp step, for a
            control whose Traktor range is 0..1; wider ranges (tempo, -1..1)
            get a proportionally smaller step.
        ramp_interval: pause between ramp steps, in seconds.
        strict_state: treat an unknown play state as "may be playing".
        sleep: pause function (injectable for tests).

    Every action returns the list of :class:`~traktor_mcp.midi.MidiMessage`
    it sent (empty when nothing had to be done).
    """

    def __init__(
        self,
        link: MidiTransport,
        catalog: CatalogLike | None = None,
        *,
        press_seconds: float = 0.02,
        ramp_step: int = 4,
        ramp_interval: float = 0.02,
        strict_state: bool = True,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        for label, seconds in (("press_seconds", press_seconds),
                               ("ramp_interval", ramp_interval)):
            if not math.isfinite(seconds) or not 0 <= seconds <= _MAX_HOLD_S:
                raise InvalidActionError(
                    f"{label} must be 0-{_MAX_HOLD_S} seconds, not {seconds}"
                )
        if (isinstance(ramp_step, bool) or not isinstance(ramp_step, int)
                or not 1 <= ramp_step <= 127):
            raise InvalidActionError(f"ramp_step must be an integer 1-127, not {ramp_step!r}")
        self.link = link
        self.catalog: CatalogLike = catalog if catalog is not None else default_catalog
        self.press_seconds = press_seconds
        self.ramp_step = ramp_step
        self.ramp_interval = ramp_interval
        self.strict_state = strict_state
        self._sleep = sleep
        self._sent_values: dict[Address, tuple[int, float]] = {}

    # ------------------------------------------------------------------
    # Catalog helpers
    # ------------------------------------------------------------------

    def _command(self, name: str) -> Command:
        try:
            return self.catalog.get(name)
        except CatalogError as exc:
            raise InvalidActionError(str(exc)) from exc

    def _address(self, name: str, target: Any) -> Address:
        try:
            return self.catalog.midi_for(name, target)
        except CatalogError as exc:
            raise InvalidActionError(str(exc)) from exc

    def _has(self, name: str) -> bool:
        return name in self.catalog.names()

    @staticmethod
    def _deck(deck: Any) -> str:
        label = str(deck).strip().upper() if deck is not None else ""
        if label not in DECKS:
            raise InvalidActionError(f"deck must be one of {DECKS}, not {deck!r}")
        return label

    def _sizes(self, pattern: re.Pattern[str]) -> list[int]:
        sizes = [int(m.group(1)) for n in self.catalog.names() if (m := pattern.match(n))]
        return sorted(set(sizes))

    # ------------------------------------------------------------------
    # Sending
    # ------------------------------------------------------------------

    def _emit(self, message: MidiMessage, sent: list[MidiMessage]) -> None:
        if message.type == "note":
            self.link.send_note(message.channel, message.number, message.value)
        else:
            self.link.send_cc(message.channel, message.number, message.value)
        sent.append(message)

    def _press_address(self, address: Address, hold: float, sent: list[MidiMessage]) -> None:
        msg_type, channel, number = address
        self._emit(MidiMessage(msg_type, channel, number, PRESS_VALUE), sent)
        try:
            if hold:
                self._sleep(hold)
        finally:
            # Always release: a button left held (Cue, hotcue preview...) keeps
            # acting in Traktor until it gets its release.
            self._emit(MidiMessage(msg_type, channel, number, 0), sent)

    def _tap(self, name: str, target: Any, sent: list[MidiMessage],
             hold: float | None = None) -> None:
        command = self._command(name)
        if command.kind != "button":
            raise InvalidActionError(
                f"{name!r} is a {command.kind}: use the live_value tool (TraktorLive.set_value)")
        address = self._address(name, target)
        self._press_address(address, self.press_seconds if hold is None else hold, sent)

    def _send_value(self, address: Address, value: int, sent: list[MidiMessage]) -> None:
        self._emit(MidiMessage("cc", address[1], address[2], value), sent)
        self._sent_values[address] = (value, time.monotonic())

    # ------------------------------------------------------------------
    # Feedback
    # ------------------------------------------------------------------

    def _received(self, address: Address) -> MidiValue | None:
        return self.link.last_value(*address)

    def _flag(self, name: str, target: Any) -> bool | None:
        """State of an ``out`` button as reported by Traktor (None = unknown)."""
        if not self._has(name) or not self._command(name).out:
            return None
        received = self._received(self._address(name, target))
        return None if received is None else received.value > 0

    def _current_value(self, address: Address) -> int | None:
        """Newest of the value Traktor reported and the value last sent."""
        received = self._received(address)
        sent = self._sent_values.get(address)
        if received is None:
            return None if sent is None else sent[0]
        if sent is not None and sent[1] > received.monotonic:
            return sent[0]
        return received.value

    def is_playing(self, deck: Any) -> bool | None:
        """``True``/``False`` from Traktor's Play LED; ``None`` if unknown."""
        return self._flag("play_pause", self._deck(deck))

    def _ensure_stopped(self, deck: str, action: str, force: bool) -> None:
        if force:
            logger.warning("%s on deck %s forced", action, deck)
            return
        playing = self.is_playing(deck)
        if playing:
            raise DeckPlayingError(
                f"refusing to {action} on deck {deck}: it is playing (use force=True)"
            )
        if playing is None and self.strict_state:
            raise StateUnknownError(
                f"refusing to {action} on deck {deck}: its play state is unknown "
                "(no feedback from Traktor on the 'Traktor to Claude' port); "
                "use force=True if you are sure it is stopped"
            )

    # ------------------------------------------------------------------
    # Generic actions
    # ------------------------------------------------------------------

    def press(self, name: str, deck: Any = None, *, hold: float | None = None,
              force: bool = False) -> list[MidiMessage]:
        """Press and release the button command ``name``.

        Args:
            name: catalog command of kind ``'button'``.
            deck: target: deck ``'A'``-``'D'``, FX unit ``1``-``4``, remix
                slot ``'A1'``-``'D4'``, or ``None`` for global commands.
            hold: seconds between press and release (``Hold`` commands such
                as ``cue`` act while held); defaults to ``press_seconds``.
            force: skip the "deck is playing" check of
                :data:`GUARDED_COMMANDS` (load, play/pause, cue, jumps, loops...).

        ``Toggle`` commands flip on the press, ``Trigger``/``Direct``/``Inc``/
        ``Dec`` fire on the press, ``Hold`` commands act until the release.
        """
        if hold is not None and (
            isinstance(hold, bool) or not isinstance(hold, (int, float))
            or not math.isfinite(hold) or not 0 <= hold <= _MAX_HOLD_S
        ):
            raise InvalidActionError(f"hold must be 0-{_MAX_HOLD_S} seconds, not {hold!r}")
        if name in GUARDED_COMMANDS:
            self._ensure_stopped(self._deck(deck), name.replace("_", " "), force)
        sent: list[MidiMessage] = []
        self._tap(name, deck, sent, hold)
        logger.info("press %s %s", name, deck if deck is not None else "")
        return sent

    def switch(self, name: str, deck: Any, on: bool, *,
               force: bool = False) -> list[MidiMessage]:
        """Turn a toggle command (``sync_on``, ``loop_active``...) on or off.

        Nothing is sent if Traktor reports it is already in that state.  If
        the state is unknown the call is refused, unless ``force=True``, in
        which case the toggle is pressed once.  Toggles in
        :data:`GUARDED_COMMANDS` (``loop_active``, ``play_pause``) also need
        the deck stopped, or ``force=True``.
        """
        command = self._command(name)
        if command.interaction != "toggle":
            raise InvalidActionError(f"{name!r} is not a toggle command")
        state = self._flag(name, deck)
        if state is not None and state == bool(on):
            return []
        if state is None and not force:
            raise StateUnknownError(
                f"state of {name!r} on {deck!r} is unknown, so it cannot be set to "
                f"{'on' if on else 'off'} safely (use force=True to toggle anyway)"
            )
        if name in GUARDED_COMMANDS:
            self._ensure_stopped(self._deck(deck), f"turn {name} {'on' if on else 'off'}", force)
        sent: list[MidiMessage] = []
        self._tap(name, deck, sent)
        return sent

    def set_value(self, name: str, deck: Any, value: float, *,
                  force: bool = False) -> list[MidiMessage]:
        """Set fader/knob ``name`` to ``value`` (0.0-1.0) as CC 0-127.

        Volume-like commands (:data:`RAMPED_COMMANDS`) move in steps of at
        most ``ramp_step`` while the deck (for global and FX controls: any
        deck) plays or may play.  If their current value is unknown the call
        is refused unless ``force=True``, which then sets it directly.
        :data:`GUARDED_VALUES` (``seek_position``) need the deck stopped, or
        ``force=True``.
        """
        command = self._command(name)
        if command.kind != "value":
            raise InvalidActionError(
                f"{name!r} is a button: use the live_press tool (TraktorLive.press)")
        target_value = self._midi_value(value)
        address = self._address(name, deck)
        if name in GUARDED_VALUES:
            self._ensure_stopped(self._deck(deck), f"set {name}", force)
        sent: list[MidiMessage] = []
        steps = [target_value]
        if name in RAMPED_COMMANDS and self._may_be_audible(command, deck):
            steps = self._ramp_steps(name, address, target_value, force)
        for index, step in enumerate(steps):
            if index:
                self._sleep(self.ramp_interval)
            self._send_value(address, step, sent)
        logger.info("set %s %s = %d (%d step(s))", name, deck, target_value, len(steps))
        return sent

    @staticmethod
    def _midi_value(value: float) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InvalidActionError(f"value must be a number 0.0-1.0, not {value!r}")
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise InvalidActionError(f"value must be 0.0-1.0, not {value}")
        return int(round(value * 127))

    def _may_be_audible(self, command: Command, deck: Any) -> bool:
        own_deck = command.assignment == "deck" and command.name not in _AUDIBLE_ON_ANY_DECK
        decks = [self._deck(deck)] if own_deck else list(DECKS)
        return any(self.is_playing(d) is not False for d in decks)

    def _ramp_steps(self, name: str, address: Address, target: int,
                    force: bool) -> list[int]:
        current = self._current_value(address)
        if current is None:
            if force:
                logger.warning("%s: current value unknown, setting directly (forced)", name)
                return [target]
            raise StateUnknownError(
                f"current value of {name!r} is unknown and music may be playing, so a "
                "jump could be audible; wait for Traktor's feedback or use force=True"
            )
        # ramp_step is for a 0..1 control; a wider range (tempo: -1..1) gets a
        # proportionally smaller step, so each step moves it by the same amount.
        low, high = self._command(name).value_range
        width = max(1.0, float(high) - float(low))
        return _ramp(current, target, max(1, round(self.ramp_step / width)))

    # ------------------------------------------------------------------
    # Deck actions
    # ------------------------------------------------------------------

    def hotcue(self, deck: Any, n: int, action: str = "jump", *,
               overwrite: bool = False, force: bool = False) -> list[MidiMessage]:
        """Set, jump to or delete hotcue ``n`` (1-8) of ``deck``.

        Traktor's *Select/Set+Store Hotcue* jumps to the hotcue if it exists
        and stores it at the playhead if it does not.  Therefore ``'set'``
        with ``overwrite=True`` deletes the hotcue first; without it, a set
        on a hotcue known to exist is refused (it would jump instead), and so
        is a set on one that may exist while the deck plays or may play.
        ``'jump'`` is refused while the deck plays or may play unless
        ``force=True``.

        The default catalog has no hotcue feedback (``hotcue_N`` has
        ``out=False``), so whether a hotcue exists is unknown and a
        ``'jump'`` to an empty hotcue *stores* one at the playhead.  Only a
        catalog with hotcue feedback lets ``'jump'`` refuse a missing hotcue.
        """
        label = self._deck(deck)
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 8:
            raise InvalidActionError(f"hotcue number must be 1-8, not {n!r}")
        if action not in HOTCUE_ACTIONS:
            raise InvalidActionError(f"hotcue action must be one of {HOTCUE_ACTIONS}")
        exists = self._flag(f"hotcue_{n}", label)
        sent: list[MidiMessage] = []
        if action == "delete":
            self._tap(f"delete_hotcue_{n}", label, sent)
        elif action == "jump":
            if exists is False:
                raise InvalidActionError(f"hotcue {n} of deck {label} does not exist")
            self._ensure_stopped(label, f"jump to hotcue {n}", force)
            self._tap(f"hotcue_{n}", label, sent)
        else:
            self._set_hotcue(label, n, exists, overwrite, sent)
        return sent

    def _set_hotcue(self, deck: str, n: int, exists: bool | None, overwrite: bool,
                    sent: list[MidiMessage]) -> None:
        if exists and not overwrite:
            raise InvalidActionError(
                f"hotcue {n} of deck {deck} already exists (use overwrite=True)"
            )
        if overwrite and exists is not False:
            self._tap(f"delete_hotcue_{n}", deck, sent)
        elif exists is None:
            self._ensure_no_jump(deck, n)
        self._tap(f"hotcue_{n}", deck, sent)

    def _ensure_no_jump(self, deck: str, n: int) -> None:
        """Refuse a 'set' that could make a playing deck jump to hotcue ``n``."""
        playing = self.is_playing(deck)
        if playing or (playing is None and self.strict_state):
            raise StateUnknownError(
                f"hotcue {n} of deck {deck} may already exist and the deck is (or may "
                "be) playing, so 'set' could jump the music to it; use overwrite=True "
                "to delete it first"
            )
        logger.warning("hotcue %d of deck %s may exist; Traktor would jump to it",
                       n, deck)

    def loop(self, deck: Any, action: str, size: float | int | str | None = None, *,
             force: bool = False) -> list[MidiMessage]:
        """Loop control.

        Actions: ``set`` / ``set_backward`` (``size`` beats, see
        :meth:`loop_sizes`), ``set_selected`` (selected size), ``in``,
        ``out``, ``on``, ``off``, ``toggle``, ``double``, ``halve``.
        Every action changes what is heard, so all are refused while the
        deck plays or may play unless ``force=True`` (which also lets
        ``on``/``off`` toggle when the loop state is unknown).
        """
        label = self._deck(deck)
        if action not in LOOP_ACTIONS:
            raise InvalidActionError(f"loop action must be one of {LOOP_ACTIONS}")
        if action in ("set", "set_backward"):
            prefix = "loop" if action == "set" else "backward_loop"
            return self.press(f"{prefix}_{self._loop_size(size)}", label, force=force)
        if size is not None:
            raise InvalidActionError(f"loop action {action!r} takes no size")
        if action in ("on", "off"):
            return self.switch("loop_active", label, action == "on", force=force)
        simple = {"set_selected": "loop_set", "in": "loop_in", "out": "loop_out",
                  "toggle": "loop_active", "double": "loop_size_up",
                  "halve": "loop_size_down"}
        return self.press(simple[action], label, force=force)

    def loop_sizes(self) -> list[int]:
        """Loop sizes (beats) available in the catalog."""
        return self._sizes(_LOOP_RE)

    def _loop_size(self, size: float | int | str | None) -> int:
        beats = _integral(size, "loop size")
        if beats not in self.loop_sizes():
            raise InvalidActionError(
                f"loop size must be one of {self.loop_sizes()} beats, not {size!r}"
            )
        return beats

    def beatjump(self, deck: Any, beats: int, *, force: bool = False) -> list[MidiMessage]:
        """Jump ``beats`` beats (negative = backward).

        Sizes missing from the catalog are made of several jumps (12 = 8 + 4).
        Refused while the deck plays or may play unless ``force=True``.
        """
        label = self._deck(deck)
        amount = _integral(beats, "beats")
        if amount == 0 or abs(amount) > _MAX_BEATJUMP:
            raise InvalidActionError(f"beats must be 1-{_MAX_BEATJUMP} (or negative)")
        direction = "fwd" if amount > 0 else "back"
        sizes = _decompose(abs(amount), self._sizes(_BEATJUMP_RE))
        self._ensure_stopped(label, f"beatjump {amount}", force)
        sent: list[MidiMessage] = []
        for size in sizes:
            self._tap(f"beatjump_{direction}_{size}", label, sent)
        return sent

    def grid(self, deck: Any, action: str, steps: int = 1, *,
             force: bool = False, bpm: float | None = None) -> list[MidiMessage]:
        """Beatgrid editing: see :data:`GRID_ACTIONS`.

        ``steps`` repeats ``move_*``, ``bpm_up``/``bpm_down`` and ``tap``.
        Edits (``tap`` included: it sets the deck's tempo) are refused while
        Traktor reports the grid as locked, and while the deck plays or may
        play (a synced deck would follow the new grid) unless ``force=True``.
        More than one ``tap`` needs ``bpm``: the taps are spaced ``60/bpm``
        seconds apart (back-to-back taps would read as thousands of BPM), at
        most :data:`_MAX_TAPS` per call.  ``lock``/``unlock`` are not
        guarded; ``force=True`` lets them toggle when the lock state is
        unknown.
        """
        label = self._deck(deck)
        if action not in GRID_ACTIONS:
            raise InvalidActionError(f"grid action must be one of {tuple(GRID_ACTIONS)}")
        count = self._steps(steps, action in _REPEATABLE_GRID, f"grid {action}")
        gap = self._tap_gap(count, bpm) if action == "tap" else 0.0
        if action != "tap" and bpm is not None:
            raise InvalidActionError("bpm is only used by the tap action")
        if action in ("lock", "unlock"):
            return self.switch("bpm_lock", label, action == "lock", force=force)
        if action in _GRID_EDITS and self._flag("bpm_lock", label):
            raise InvalidActionError(f"the beatgrid of deck {label} is locked (unlock it)")
        if action in _GRID_EDITS:
            self._ensure_stopped(label, f"edit the grid ({action})", force)
        sent: list[MidiMessage] = []
        for index in range(count):
            if index and gap:
                self._sleep(gap)
            self._tap(GRID_ACTIONS[action], label, sent)
        return sent

    def _tap_gap(self, count: int, bpm: float | None) -> float:
        """Pause between two taps so that they beat at ``bpm``."""
        if bpm is None:
            if count > 1:
                raise InvalidActionError(
                    "more than one tap needs bpm: the taps are spaced 60/bpm seconds apart")
            return 0.0
        low, high = _TAP_BPM_RANGE
        if (isinstance(bpm, bool) or not isinstance(bpm, (int, float))
                or not math.isfinite(bpm) or not low <= bpm <= high):
            raise InvalidActionError(f"bpm must be {low:g}-{high:g}, not {bpm!r}")
        if count > _MAX_TAPS:
            raise InvalidActionError(f"at most {_MAX_TAPS} taps per call, not {count}")
        return max(0.0, 60.0 / bpm - self.press_seconds)

    def load_selected(self, deck: Any, force: bool = False) -> list[MidiMessage]:
        """Load the track selected in the browser into ``deck``.

        Refused while the deck plays (or its state is unknown, see
        ``strict_state``) unless ``force=True``.
        """
        return self.press("load_selected", self._deck(deck), force=force)

    def unload(self, deck: Any, force: bool = False) -> list[MidiMessage]:
        """Unload ``deck`` (same safety rule as :meth:`load_selected`)."""
        return self.press("unload", self._deck(deck), force=force)

    # ------------------------------------------------------------------
    # Global actions
    # ------------------------------------------------------------------

    def browser(self, action: str, steps: int = 1) -> list[MidiMessage]:
        """Browser navigation: see :data:`BROWSER_ACTIONS`.

        ``steps`` repeats ``up``, ``down``, ``tree_up`` and ``tree_down``.
        """
        if action not in BROWSER_ACTIONS:
            raise InvalidActionError(
                f"browser action must be one of {tuple(BROWSER_ACTIONS)}"
            )
        count = self._steps(steps, action in _REPEATABLE_BROWSER, f"browser {action}")
        sent: list[MidiMessage] = []
        for _ in range(count):
            self._tap(BROWSER_ACTIONS[action], None, sent)
        return sent

    def save_collection(self) -> list[MidiMessage]:
        """Ask Traktor to save its collection."""
        return self.press("save_collection")

    @staticmethod
    def _steps(steps: int, repeatable: bool, label: str) -> int:
        count = _integral(steps, "steps")
        if not repeatable and count != 1:
            raise InvalidActionError(f"{label} cannot be repeated (steps must be 1)")
        if not 1 <= count <= _MAX_STEPS:
            raise InvalidActionError(f"steps must be 1-{_MAX_STEPS}, not {steps}")
        return count

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    def state(self, deck: Any) -> dict[str, Any]:
        """What Traktor's feedback says about ``deck``.

        Keys are the catalog names of the deck commands with feedback
        (``play_pause``, ``cue``, ``sync_on``, ``loop_active``, ``volume``,
        ``tempo``...): ``bool`` for buttons, ``float`` 0-1 for values,
        ``None`` when Traktor has not reported them.  Also:

        * ``deck``; ``playing`` (= ``play_pause``);
        * ``hotcues``: numbers of the existing hotcues, or ``None`` when the
          mapping has no hotcue feedback;
        * ``known``: how many values have been reported;
        * ``age_s``: seconds since the newest report (``None`` if none).
        """
        label = self._deck(deck)
        result: dict[str, Any] = {"deck": label}
        result.update(self._feedback(self._out_commands("deck", exclude_hotcues=True),
                                     label))
        result["playing"] = result.get("play_pause")
        result["hotcues"] = self._hotcues(label)
        self._add_meta(result, [label])
        return result

    def global_state(self) -> dict[str, Any]:
        """Feedback of global commands (snap, quant, crossfader...) and FX units."""
        result: dict[str, Any] = self._feedback(self._out_commands("global"), None)
        fx_commands = self._out_commands("fx_unit")
        units = fx_commands[0].targets if fx_commands else ()
        result["fx_units"] = {unit: self._feedback(fx_commands, unit) for unit in units}
        return result

    def _out_commands(self, assignment: str, *, exclude_hotcues: bool = False
                      ) -> list[Command]:
        commands = [self._command(n) for n in self.catalog.names()]
        return [
            c for c in commands
            if c.out and c.assignment == assignment
            and not (exclude_hotcues and re.match(r"^hotcue_\d+$", c.name))
        ]

    def _feedback(self, commands: Iterable[Command], target: Any) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for command in commands:
            received = self._received(self._address(command.name, target))
            values[command.name] = _decode_feedback(command, received)
        return values

    def _hotcues(self, deck: str) -> list[int] | None:
        flags = {n: self._flag(f"hotcue_{n}", deck) for n in range(1, 9)
                 if self._has(f"hotcue_{n}")}
        if not flags or all(flag is None for flag in flags.values()):
            return None
        return [n for n, flag in flags.items() if flag]

    def _add_meta(self, result: dict[str, Any], targets: list[str]) -> None:
        received = [
            self._received(self._address(c.name, t))
            for c in self._out_commands("deck") for t in targets
        ]
        known = [r for r in received if r is not None]
        result["known"] = len(known)
        result["age_s"] = round(min(r.age() for r in known), 3) if known else None


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------


def _integral(value: Any, label: str) -> int:
    """Return ``value`` as an int if it is a whole number."""
    if isinstance(value, bool):
        raise InvalidActionError(f"{label} must be a whole number, not {value!r}")
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            raise InvalidActionError(f"{label} must be a number, not {value!r}") from None
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, int):
        return value
    raise InvalidActionError(f"{label} must be a whole number, not {value!r}")


def _decompose(amount: int, sizes: list[int]) -> list[int]:
    """Split ``amount`` into available ``sizes``, largest first."""
    parts: list[int] = []
    for size in sorted(sizes, reverse=True):
        while amount >= size:
            parts.append(size)
            amount -= size
    if amount:
        raise InvalidActionError(f"cannot build a beatjump from sizes {sizes}")
    return parts


def _ramp(current: int, target: int, max_step: int) -> list[int]:
    """Values from ``current`` (excluded) to ``target`` (included)."""
    if current == target:
        return [target]
    count = math.ceil(abs(target - current) / max_step)
    return [round(current + (target - current) * i / count) for i in range(1, count + 1)]


def _decode_feedback(command: Command, received: MidiValue | None) -> Any:
    if received is None:
        return None
    if command.kind == "value":
        return round(received.value / 127, 4)
    return received.value > 0
