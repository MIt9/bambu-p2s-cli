---
name: bambu-cli-usage
description: How to drive the `bambu` CLI (slicer, preset and printer tooling for the Bambu Lab P2S) as a user of the finished tool, not as its developer. Use whenever asked to slice a model for the P2S, choose or inspect Bambu Studio presets, analyze a model or get recommended settings, check printer status, AMS or the chamber camera, preview or preflight-check a slice, start or control a print (pause, resume, stop, skip objects, light, speed, AI detectors), use the local model catalog, search MakerWorld or Printables, or diagnose why the `bambu` CLI fails.
---

# bambu CLI usage

`bambu` slices models with the official Bambu Studio CLI and talks to one P2S over the LAN. It controls real hardware: follow the safety rules below.

## 1. Invocation

The command is not on PATH. Always call it as:

```
uv run --project /path/to/bambu-cli bambu <command> [options]
```

- `bambu --help` lists all commands; `bambu <command> --help` shows the parameters and the full docstring. Check `--help` before using a parameter you have not used before.
- Parameter names are the docstring names with `_` replaced by `-` (`model_paths` becomes `--model-paths`).
- `bambu --out-dir DIR <command>` is a global option and goes BEFORE the command name.
- Run `bambu doctor` first in a new session: it prints local paths and whether Studio, printer IP and serial are configured (plain text, exit 1 if something is missing). By default it never contacts the printer and does not check the access code. `bambu doctor --live` probes printer ports and optional mini host over TCP; `bambu doctor --json` emits structured checks. The flags can be combined.

## 2. Output contract

- Success: JSON on stdout, exit 0. (`doctor`, `init` and `handoff-to-official-studio` print plain text.)
- Failure: `{"error": "...", "code": "..."}` on stderr, exit 1. Codes: `printer_unreachable`, `printer_no_report`, `auth_failed`, `commands_disabled`, `not_configured`, `error`. Usage errors (missing or invalid argument) exit 2 with argparse text on stderr. Set `BAMBU_DEBUG=1` to also get a traceback on stderr.
- Types: `str` values are passed verbatim; `bool` is `true` or `false` (also `1/0`, `yes/no`); numbers are plain; lists and dicts are one JSON string in single quotes:

```
uv run --project /path/to/bambu-cli bambu slice-model \
  --model-paths '["/path/to/part.stl"]' \
  --machine "Bambu Lab P2S 0.4 nozzle" --process "0.20mm Standard @BBL P2S" \
  --filaments '["Bambu PLA Basic @BBL P2S"]' \
  --process-overrides '{"sparse_infill_density": "25%", "wall_loops": 3}'
```

- Commands that return images (`get-camera-frame`, `get-plate-preview`, `get-gcode-preview`) write PNG/JPEG files and return `{"image_path": "...", "format": "..."}` (`get-gcode-preview` returns a list: the image plus statistics). Default directory is `<workdir>/cli-out`; choose another with `--out-dir`. Open the file with your image-reading tool to look at it, then describe it to the user.
- Job directories (`job_dir`) come from `slice-model` and must live under `<workdir>/jobs/`. Reuse the returned `job_dir` for every later command.

## 3. Command map

Legend: LOCAL = no printer contact; READ = reads the printer, changes nothing; WRITE = changes printer state (needs `BAMBU_ALLOW_COMMANDS=1`, see section 5).

| Group | Command | Purpose |
|---|---|---|
| Setup | `init`, `doctor` | create config file if missing; report paths and binaries (LOCAL; `doctor --live` also resolves `printer_mac` and probes ports) |
| Presets | `list-presets` | list machine/process/filament preset names (LOCAL) |
| | `get-preset-settings` | resolved keys and values of one preset (LOCAL) |
| Model | `check-model` | bounding box, triangle count, fits-bed; no slicing (LOCAL) |
| | `analyze-model` | printability metrics, overhangs, best orientation (LOCAL) |
| | `recommend-settings` | suggested `process_overrides`, `ask_human` flag (LOCAL) |
| Slice | `slice-model` | slice to .3mf + G-code in a job dir; never prints (LOCAL; READ if `--slots` is used, it reads the AMS) |
| | `get-slice-result` | re-read a job's result summary (LOCAL) |
| | `cleanup-jobs` | delete old job dirs; dry run by default (LOCAL) |
| | `handoff-to-official-studio` | open a sliced .3mf in the Bambu Studio app for the human (LOCAL) |
| Preview | `get-plate-preview` | plate image from the .3mf (LOCAL) |
| | `get-gcode-preview` | toolpath render, red=support, blue=brim (LOCAL) |
| | `preflight-check` | PASS/WARN checks plus manual checklist (LOCAL) |
| | `list-print-objects` | object ids/names/plates of a job, for `skip-objects` (LOCAL) |
| Printer state | `get-printer-status` | state, progress, temperatures, errors, AMS (READ) |
| | `get-ams-state` | AMS slots and external spool (READ) |
| | `get-camera-frame` | live chamber camera image (READ) |
| | `get-ai-detectors` | AI detector configuration (READ) |
| Print control | `start-print` | upload job and start printing (WRITE, human approval) |
| | `pause-print`, `resume-print`, `stop-print` | pause, resume, cancel (WRITE) |
| | `skip-objects` | skip failed objects by id (WRITE) |
| | `set-chamber-light`, `set-print-speed` | light on/off; speed silent/standard/sport (WRITE) |
| | `set-ai-detector` | enable/disable a detector, sensitivity (WRITE) |
| Catalog | `catalog-add`, `catalog-search`, `catalog-get`, `catalog-update`, `catalog-remove` | local model index with tags and slice history; `catalog-remove` never deletes files (LOCAL) |
| Search | `search-models` | MakerWorld/Printables metadata only, nothing downloaded (network, no printer) |
| History | `get-print-feedback` | recent post-print feedback (LOCAL) |
| | `get-supervisor-events` | supervisor daemon journal, `--min-severity` info/warn/alarm (LOCAL) |
| | `supervisor-status` | local journal location and freshness (LOCAL) |

Every parameter of every command is in [reference.md](reference.md).

## 4. Standard workflow: model to print

1. `doctor`, then `get-printer-status` to see the printer is `IDLE` and nothing else is running.
2. Find exact preset names (section 6): `list-presets --type machine --query P2S`, same for `process` and `filament`. Default machine is `Bambu Lab P2S 0.4 nozzle`.
3. Optional but recommended for unknown models: `check-model --model-paths '[...]'`, `analyze-model --model-path ...`, then `recommend-settings --model-path ... --filament-type PLA`. If the result has `ask_human: true`, stop and show the user `ask_reasons` before slicing. Pass the returned `process_overrides` to `slice-model --process-overrides`.
4. `slice-model` with `--model-paths`, `--machine`, `--process`, and exactly one of `--filaments` (preset names) or `--slots` (AMS labels such as `'["A1"]'`). Optional: `--bed-type`, `--transform`, `--process-overrides`, `--name`. Multi-colour: several files plus `--object-filaments` (and `--assemble true`); see the docstring.
5. Read the result: `job_dir`, `three_mf`, `predicted_seconds`, `filament_grams`, `warnings`, `presets_used`. `get-slice-result --job-dir ...` re-reads it later.
6. `preflight-check --job-dir ...` and `get-gcode-preview --job-dir ...` (and optionally `get-plate-preview`). Look at the images.
7. Show the user a summary: model, presets, overrides, time, grams, every WARN item, the `manual_checklist` (dry filament, clean bed), the preview images.
8. Ask for explicit approval of THIS print. Only after a clear yes in the conversation, start it (section 5). Alternative that needs no approval from you: `handoff-to-official-studio --three-mf-path <three_mf>` and the human presses Print in the app.
9. During the print: `get-printer-status`, `get-camera-frame`. After: `get-print-feedback`.

## 5. Safety rules (read before any printer command)

- WRITE commands only work when `BAMBU_ALLOW_COMMANDS=1` is set in the environment of the call; otherwise they fail with `commands disabled: set BAMBU_ALLOW_COMMANDS=1 in the environment` without contacting the printer. Do not set this variable on your own initiative. Set it for a single call only when the user has asked for that action.
- `start-print`: never pass `--confirmed-by-user true` and never set `BAMBU_ALLOW_COMMANDS=1` for it unless the user explicitly approved this specific print in the current conversation, after you showed the preflight result and the G-code preview. With the switch set but without the flag, it uploads nothing and returns `needs_confirmation` with a summary (it reads printer state); show that summary and a `get-camera-frame` image to the user before asking.
- `pause-print`, `stop-print`, `skip-objects`, `resume-print`, `set-print-speed`, `set-chamber-light`, `set-ai-detector`: do them only on the user's instruction. Never switch an AI detector off on your own. Speed `ludicrous` does not exist. Resuming a pause the printer made itself (spaghetti, runout, HMS error) is allowed only if `get-camera-frame` shows a clean nozzle and the cause is resolved; otherwise leave it paused and ask.
- Not available at all: axis moves, heating outside a print, arbitrary G-code, firmware, calibration.
- Never print, log or paste the printer access code or serial. The CLI masks them in errors; do not read `.secrets.json` aloud or echo `BAMBU_ACCESS_CODE`.
- A Telegram bot and a supervisor daemon may control the same printer. Run `get-printer-status` before any state change and again after it; if the job name or state is not what you expect, stop and ask the user.
- `cleanup-jobs` defaults to a dry run; use `--dry-run false` only when the user asked for deletion. Catalog slice history of deleted jobs disappears.

## 6. Presets

- Sources: the official Bambu Studio bundled profiles (`source` = `system`) plus the user's own presets from the Studio data dir (`source` = `user`). Inheritance is already resolved. Presets are resolved in Python from the profile JSON inside the Studio app (`Contents/Resources/profiles`, found relative to the Studio binary) plus the user data dir (default `~/Library/Application Support/BambuStudio`, read-only; override with `BAMBU_USER_DATADIR`). Studio is not launched to list presets, only to slice, but the app must still be installed.
- Names must be exact. Find them with filters:
  `list-presets --type filament --query "PLA" --limit 100` (`--type` machine/process/filament, `--source` system/user, `--query` substring, `--limit` default 50, `--refresh true` re-reads presets after the user changed presets).
- A wrong name fails with `No <type> preset named '...'. Close matches: [...]`; pick one from the list.
- Inspect values: `get-preset-settings --type process --name "0.20mm Standard @BBL P2S" --query infill` (`--query` filters keys by substring, `--keys '["wall_loops"]'` returns exact keys).
- Overrides: `slice-model --process-overrides '{"sparse_infill_density": "15%", "enable_support": true}'`. Only keys that already exist in the resolved process preset are accepted; a typo fails with `Unknown setting 'x'. Close matches: [...]`. Identity and credential keys cannot be overridden. A scalar given for a per-extruder list key is applied to every slot. The stored preset is not modified. Range and enum errors surface from the slicer in the slice log. Read current values with `get-preset-settings` first.

## 7. Troubleshooting

| Symptom | Cause and action |
|---|---|
| `Bambu Studio binary not found at: ...` | Run `bambu doctor`. Install official Bambu Studio in `/Applications`, or set `BAMBU_STUDIO_BIN` (or `studio_bin` in config.json) to the executable. Doctor also flags an architecture mismatch. |
| `No process preset named '...'` | Use `list-presets` with `--query`; take a name from `Close matches`. |
| `Unknown setting '...'` | Key not in the resolved preset; use `get-preset-settings --query` to find the real key. |
| `commands disabled: set BAMBU_ALLOW_COMMANDS=1 ...` | Working as designed. Ask the user whether to allow this action; do not enable it silently. |
| Printer unreachable, timeout, `MISSING: printer IP and serial` | Config lives in `~/.bambu-studio-ai/config.json` (`printer_ip` and/or `printer_mac`, `serial`, `workdir`, `studio_bin`, `user_datadir`, optional `mini_host`, `printer_ca_file`) and `~/.bambu-studio-ai/.secrets.json` (`access_code`). Env overrides: `BAMBU_IP`, `BAMBU_MAC`, `BAMBU_SERIAL`, `BAMBU_ACCESS_CODE`, `BAMBU_STUDIO_AI_HOME`, `BAMBU_MCP_WORKDIR`, `BAMBU_USER_DATADIR`, `BAMBU_SUPERVISOR_DIR`, `BAMBU_MINI_HOST`, `BAMBU_PRINTER_CA_FILE`. The CA enables printer certificate verification; MQTT checks the chain only. `bambu init` creates the file; tell the user to fill it in, do not guess values. With `printer_mac` set the IP is found via the local ARP table (same subnet only); see reference.md. |
| Telegram bot sends no photo, supervisor log shows the wrong printer IP | The printer got a new address. With `printer_mac` set, the daemon looks it up again about once a minute while MQTT is down; an older daemon needs a restart. |
| `Printer authentication failed` | Access code wrong or changed; the user must update `.secrets.json`. |
| `get-camera-frame` fails | The user must enable "LAN Only Liveview" on the printer screen. The nozzle tip is visible only when the toolhead is in the front half. |
| `Slice failed (exit N ...)` with log tail | Read the `Log tail` and the `Full log` path in the error. Check the model with `check-model` (fits bed, supported format; `.step` is not supported by the analyzers), then retry with simpler settings. `object_filaments` is not allowed on `.3mf` inputs; `filaments` and `slots` are mutually exclusive; `filament-colors` cannot be used with `--slots`. |
| `job_dir not found` / must be under jobs | Use the exact `job_dir` returned by `slice-model`. |
| Exit 2 with usage text | Missing required parameter or bad value; run `bambu <command> --help`. |
| Search fails on every site | Network or site outage; retry later, or ask the user for a model file. |

## 8. Language

When writing Ukrainian text for the user say «філамент», never «пруток».
