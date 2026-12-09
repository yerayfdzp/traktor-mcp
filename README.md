# traktor-mcp

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant (Claude or any other MCP client) work with Traktor Pro 4: edit cues, beat grids, playlists and preferences in Traktor's files, and (experimental) control a running Traktor over MIDI.

> Unofficial. Not affiliated with or endorsed by Native Instruments. Traktor is a trademark of Native Instruments GmbH.

## Before you start

> [!WARNING]
> - **Close Traktor before any file edit.** Traktor overwrites `collection.nml` and `Traktor Settings.tsi` when it quits, so changes made while it runs would be lost. The tools refuse to write while Traktor is running.
> - **Never use the *Import* button at the bottom of Traktor's Preferences** to add the mapping. With *Controller Mappings* ticked it can replace all your controller mappings. Use *Controller Manager > Add... > Import from disk...* as described below.
> - **Keep your own backups** of your Traktor folder. The server copies each file before writing it, but this is young software.

> [!IMPORTANT]
> **Status.** The offline tools have been tested against copies of a real Traktor Pro 4.1.1 collection and settings (Windows 11). Live control was tested once with a running Traktor Pro 4.1.1 on Windows 11 (sync, tempo, monitor cue, hotcues, load/unload, collection save, feedback from faders and knobs); its automated tests use a simulated MIDI link. The mapping uses 61 Traktor command IDs; 23 of them were checked against a mapping saved by Traktor 4.1.1, and the other 38 come from public community lists (the CMDR editor and the TraktorMappingFileFormat wiki).

## How it works

| | Offline (files) | Live (MIDI) — experimental |
|---|---|---|
| Traktor | must be **closed** to write | must be **open** |
| How | edits `collection.nml` and `Traktor Settings.tsi` | sends MIDI through two virtual ports to a generated mapping |
| Good for | exact cues by bar/beat, beat grids, tags, playlists, relocating a library, auditing, preferences | transport, loops, hotcues, mixer, FX, loading tracks, browsing |

## Offline (files)

- Search tracks; show a track's grid and cues with their bar and beat.
- Set, move, rename and delete cues and loops by bar/beat or milliseconds (hotcues 1-8, memory cues, fade in/out, load markers).
- Apply a standard 5-hotcue pattern in one call (first downbeat, drop-16 bars, drop-8, drop, and a loop of `loop_bars` bars, 8 by default).
- Change the beat grid (anchor, BPM, lock), track tags, rating and color.
- Create, rename and delete playlists and folders; add and remove tracks.
- Relocate a whole library to another folder or drive (tracks, playlists and remix sets together).
- Audit the collection: tracks without grid or hotcues, cues off the beat, missing files, duplicates.
- Read and change Traktor's preferences (entries that may reveal personal data are hidden).

### Safety of file edits

- **Preview first.** Tools that change the collection or the settings show what they would change (`apply=false`, the default: a diff, or the changed preferences) and only write when called again with `apply=true`.
- **Refused while Traktor runs.**
- **A copy before each write.** The current file is copied to the backup folder with a timestamp, verified by MD5, and never overwritten by a later copy. The new file is written atomically and verified. The collection is rewritten byte for byte except for what changed.
- **Pruning.** For each file (collection, settings) the 60 newest copies are kept, plus the first copy of each of the last 30 days (the state before that day's changes). Only files named like those copies are ever deleted, and a result says when old copies were deleted.
- **Restoring.** `collection_backups` lists the copies and restores one (`file="collection"` or `"settings"`), with a preview first.
- **Several clients.** Writes from several server processes (one per MCP client) wait for each other through a lock file in the backup folder.
- **`mapping_export`** writes its own file, `Claude Control.tsi`, without a preview; if a different file with that name is already there, it is kept as `Claude Control.tsi.<time>.bak`.

### Your controller mappings

- `setting_set` refuses to change the controller and keyboard mapping entries.
- A settings restore keeps your current controller and keyboard mappings unless you pass `include_mappings=true`.
- Live control uses its own *Claude Control* Generic MIDI device on its own ports; it does not change your controller's mapping.

## Live (MIDI) — experimental

**What it can do:** transport (play/pause, cue, CUP), sync, tempo master, keylock, tempo (fader and fine steps), loops (set by size, in/out, on/off, double/halve), beatjump, hotcues (jump, set, delete), beat grid edits (markers, BPM, tap, autogrid, lock), mixer (volume, gain, EQ, filter, crossfader, master volume, monitor cue), FX units (on, buttons 1-3, dry/wet, knobs 1-3), remix slot trigger and stop, snap and quantize, track position, browser navigation (it can focus and clear the search field but cannot type a search; find tracks with `collection_search`), loading and unloading decks, and saving the collection.

**What it can read back** (Traktor's MIDI feedback): play, cue, CUP, sync, keylock, loop on/off, grid lock, monitor cue, filter on, snap, quantize, FX switches, and the position of faders and knobs (volume, gain, EQ, filter, tempo, track position, crossfader, master volume, FX dry/wet and knobs). No level meters. Traktor only sends a value when it changes, so every state starts **unknown** until it changes.

### Notes from the live test

- **Start Traktor after the MIDI ports exist.** In the first test Traktor sent feedback but ignored the commands; it worked after starting Traktor with everything (loopMIDI ports and the controller) already connected.
- **Tempo is not linear.** 0.5 is 0.0 %, but 0.6 gave +8.2 % (and Traktor reported 0.5748 back). To reach a given percentage, set a value and read Traktor's feedback, or use `tempo_up`/`tempo_down`.
- **A hotcue button on an empty slot stores a new hotcue** at the playhead (Traktor's behaviour): `live_hotcue` warns about it.
- Tracks whose file is missing do not load (Traktor shows "File can not be played").

### Safety rules

- **Actions that stop, replace or move the music** of a deck that is playing, or whose play state is unknown, need `force=true`: loading/unloading, `play_pause` (it would stop the deck; starting a deck known to be stopped is allowed), `cue`, `cup`, hotcue jumps, `jump_next_cue`/`jump_prev_cue`, beatjumps, every loop action, beat grid edits (`tap` included, since it sets the tempo; not lock/unlock) and `seek_position`. Several taps need a `bpm` and are spaced to it.
- **Faders and knobs** that change what is heard (volume, gain, EQ, filter, tempo, crossfader, master volume, FX dry/wet, FX knobs 1-3) move in small steps when a deck that hears them may be playing. An unknown play state counts as playing. For a channel control that is its own deck; for tempo every deck counts (synced decks follow the tempo master); for crossfader, master volume and FX, any deck. In that case, if the control's current value is unknown, the change is refused unless `force=true` (which sets it directly). When every relevant deck is known to be stopped, the value is set at once.
- **Not guarded**, because they change the sound on purpose or not at all: `sync_on` (may jump tempo and phase), `keylock` (may jump the pitch), `tempo_up`/`tempo_down` (one small tempo step each), tempo master, snap, quant, FX and filter switches, monitor cue, remix slots (trigger and stop start or cut their audio), hotcue delete and `delete_current_hotcue`, hotcue set with `overwrite=true` (without it, set is refused while the deck may play, since Traktor would jump to an existing hotcue), browser, saving the collection.
- `live_switch` (and `live_loop` on/off, `live_grid` lock/unlock) only sends a toggle when its current state is known (`force=true` toggles anyway), so "loop off" never switches a loop on by mistake; `live_press` on a toggle simply flips it.
- Live actions run one at a time (ramps never interleave); after a MIDI error the ports are reopened on the next call.

### Closing Traktor

`traktor_close` quits Traktor so the files can be edited. The assistant has to pass `confirm=true`, which it should only do after asking you. Before quitting, it checks over MIDI that no deck is playing, and refuses if a deck is playing, if a deck's play state is unknown (usual right after the MIDI link opens) or if the MIDI ports are missing. If you tell the assistant that some decks are stopped (for example you only use A and B), it passes `assume_stopped=["C", "D"]`; a deck reported as playing is still refused. `ignore_playback=true` skips the check, only if you say so. It never kills Traktor: it asks it to quit, as closing its window does, so Traktor saves its collection.

## Install

Requires Python 3.10 to 3.12 and Traktor Pro 4 (used with 4.1.1 on Windows 11). The `python-rtmidi` dependency has no prebuilt wheels for Python 3.13 or newer yet, so there pip has to build it from source, which needs a C++ compiler (on Windows, the Microsoft C++ Build Tools).

```bash
git clone https://github.com/yerayfdzp/traktor-mcp.git
cd traktor-mcp
python -m venv .venv
```

On macOS use `python3 -m venv .venv`.

Then install it into that environment:

- Windows: `.venv\Scripts\python -m pip install .`
- macOS: `.venv/bin/python -m pip install .`

The server is then:

- Windows: `C:\path\to\traktor-mcp\.venv\Scripts\traktor-mcp.exe`
- macOS: `/path/to/traktor-mcp/.venv/bin/traktor-mcp`

### Claude Code

```bash
claude mcp add traktor --scope user -- "C:\path\to\traktor-mcp\.venv\Scripts\traktor-mcp.exe"
```

On macOS use `/path/to/traktor-mcp/.venv/bin/traktor-mcp` instead.

### Claude Desktop and other clients

Windows (backslashes doubled in JSON):

```json
{
  "mcpServers": {
    "traktor": { "command": "C:\\path\\to\\traktor-mcp\\.venv\\Scripts\\traktor-mcp.exe" }
  }
}
```

macOS:

```json
{
  "mcpServers": {
    "traktor": { "command": "/path/to/traktor-mcp/.venv/bin/traktor-mcp" }
  }
}
```

### Live control setup (optional)

1. **Create two virtual MIDI ports** named `Claude to Traktor` and `Traktor to Claude`. On Windows use [loopMIDI](https://www.tobias-erichsen.de/software/loopmidi.html) and keep it running. On macOS use the IAC Driver (*Audio MIDI Setup > MIDI Studio > IAC Driver*, tick *Device is online*, add the two ports).
2. **Generate the mapping.** Ask the assistant to run `mapping_export`. It writes `Claude Control.tsi` to `%LOCALAPPDATA%\traktor-mcp\` on Windows and `~/.traktor-mcp/` elsewhere (if you set `TRAKTOR_MCP_BACKUP_DIR`, the folder that contains it; the result shows the exact path), or to the `folder` you give it. A different file already there is kept as `Claude Control.tsi.<time>.bak`.
3. **Import it in Traktor:** *Preferences > Controller Manager > Add... > Import from disk...* (in older versions *Add... > Import TSI > Import Other...*) and pick that file. This adds one device, *Claude Control*, and leaves your other mappings alone. Check that its In-Port is `Claude to Traktor` and its Out-Port is `Traktor to Claude` (the file already sets them).

To re-import after a new `mapping_export`, first delete the old device: select *Claude Control* in the *Device* dropdown (make sure it shows *Claude Control*, never your own controller) and use *Edit... > Delete*. Every import adds a new device and all of them stay active, so two copies would act on every message twice.

## Configuration

All optional, as environment variables:

| Variable | Windows default | macOS default |
|---|---|---|
| `TRAKTOR_MCP_ROOT` | newest `Documents\Native Instruments\Traktor <version>` that has a `collection.nml`; `Documents` is the folder Windows reports (it follows OneDrive or a moved Documents folder) | newest `~/Documents/Native Instruments/Traktor <version>` that has a `collection.nml` |
| `TRAKTOR_MCP_BACKUP_DIR` | `%LOCALAPPDATA%\traktor-mcp\backups` | `~/.traktor-mcp/backups` |
| `TRAKTOR_MCP_EXE` | newest `%ProgramFiles%\Native Instruments\Traktor Pro *\Traktor Pro *.exe` | newest `/Applications/Native Instruments/Traktor Pro */Traktor Pro *.app` |
| `TRAKTOR_MCP_OUT_PORT` / `TRAKTOR_MCP_IN_PORT` | `Claude to Traktor` / `Traktor to Claude` | same |

## Tools

`traktor_status`, `traktor_open`, `traktor_close`,
`collection_search`, `collection_track`, `collection_audit`, `collection_playlists`, `collection_remix_sets`, `collection_backups`,
`cue_set`, `cue_edit`, `cues_house_pattern`, `grid_set`, `metadata_set`, `playlist_edit`, `tracks_relocate`,
`settings_list`, `setting_set`, `mapping_export`,
`live_commands`, `live_state`, `live_press`, `live_switch`, `live_value`, `live_hotcue`, `live_loop`, `live_beatjump`, `live_grid`, `live_load`, `live_browser`, `live_save_collection`.

## Limits

- Offline edits need Traktor closed (see *Before you start*).
- Hotcue state is not reported over MIDI; use the collection tools to read cues. Traktor's hotcue button jumps to a hotcue that exists and stores one at the playhead if it is empty, so jumping to an empty hotcue creates one at the playhead.
- The live mapping covers 105 commands, the most used ones, not every Traktor command.
- macOS: not tested with Traktor; the server has only been used with Traktor on Windows. Track paths on macOS must be given as `/Volumes/<disk>/...`; a file on the startup disk is `/Volumes/<startup disk name>/Users/...` (for example `/Volumes/Macintosh HD/Users/me/Music/a.mp3`), not `/Users/...`.
- CI runs the unit tests on Windows and macOS.

## Development

```bash
pip install -e ".[test]"
pytest
```

Tests that need real files read them from `TRAKTOR_MCP_REAL_DIR` (a folder with `collection.nml`, `Traktor Settings.tsi` and optionally `Claude Control.tsi`) and from Traktor's factory mappings (`TRAKTOR_MCP_FACTORY_DIR`, default the Factory Settings folder under ProgramData); they only read those files or work on temporary copies, and are skipped without them. The live tools are tested against a fake MIDI link. Tests never use your real Traktor folder or backup folder.

## License

MIT, see [LICENSE](LICENSE).
