# bambu-cli

Command-line tools to slice 3D models for a Bambu Lab P2S using Bambu Studio and inspect or control a configured printer.

Physical printing initiation and printer runtime commands (pause, resume, stop, skip objects, light, speed, start_print) are opt-in and gated by a global safety switch (`BAMBU_ALLOW_COMMANDS=1`). Starting a print is the only action that initiates physical motion and heating, and it strictly requires explicit human confirmation in the current conversation.

## Installation

Agent skill for using this CLI (workflow, safety rules, troubleshooting): [skills/bambu-cli-usage/SKILL.md](skills/bambu-cli-usage/SKILL.md).

Telegram model upload, previews, ETA and printer controls: [Telegram workflow](docs/telegram-print.md).

Portable setup commands: `uv run bambu-ai init` and `uv run bambu-ai doctor`.
See [portable setup and packaging](docs/packaging.md) for shared configuration,
Intel/ARM discovery, and current packaging limitations. Environment overrides remain supported.

Prerequisites: Python >= 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run bambu --help
```

Examples:

```sh
uv run bambu list-presets
uv run bambu slice-model --model-paths '["model.stl"]' --machine 'Bambu Lab P2S 0.4 nozzle' --process '0.20mm Standard @BBL P2S' --filaments '["YOUR FILAMENT PRESET"]'
uv run bambu get-printer-status
```

Tool results are JSON on stdout (JSON strings are printed as returned); success exits 0, exceptions produce a JSON error on stderr and exit 1, and invalid arguments exit 2. Images are saved under `<workdir>/cli-out`, or the directory specified before the command with `--out-dir`; JSON contains their absolute paths and formats. `bambu-ai` remains an alias for `bambu`, including `init` and `doctor`.

## Configuration (Environment Variables)

| Variable | Description | Default |
|---|---|---|
| `BAMBU_STUDIO_BIN` | Path to Bambu Studio binary | `/Applications/BambuStudio.app/Contents/MacOS/BambuStudio` |
| `BAMBU_USER_DATADIR` | User datadir source for custom presets | `~/Library/Application Support/BambuStudio` (copied, never written); else `$BAMBU_STUDIO_AI_HOME/studio-data` |
| `BAMBU_OFFICIAL_APP` | Path to official Bambu Studio app bundle | `/Applications/BambuStudio.app` |
| `BAMBU_MCP_WORKDIR` | Working directory for slice jobs and cache | `~/BambuAI` |
| `BAMBU_IP` | Printer IP address on local network for MQTT status | `""` (or `printer_ip` in `config.json`) |
| `BAMBU_SERIAL` | Printer serial number | `""` (or `serial` in `config.json`) |
| `BAMBU_ACCESS_CODE` | Printer LAN access code | `""` (or `access_code` in `.secrets.json`) |
| `BAMBU_STUDIO_AI_HOME` | Directory for config/secrets fallback files | `~/.bambu-studio-ai` |
| `BAMBU_ALLOW_COMMANDS` | Safety switch to enable printer runtime commands (`1` to enable) | `""` (disabled) |

## Tools Exposed

1. `list_presets(type, source, query, limit, refresh)`: Browse machine, process, and filament presets.
2. `get_preset_settings(type, name, keys, query)`: Read resolved settings of one exported preset.
3. `check_model(model_paths, machine="Bambu Lab P2S 0.4 nozzle", transform=None)`: Inspect 3D model geometry without slicing. Returns bounding-box dimensions (x, y, z mm), triangle count, and whether the model fits within the machine's printable volume. Supports `.stl`, `.3mf`, and `.obj`; `.step`/`.stp` return `supported: false` (requires CAD kernel). Accepts an optional `transform` dict (`scale`, `rotate_x`, `rotate_y`, `rotate_z`) to evaluate dimensions after transformations.
4. `slice_model(model_paths, machine, process, filaments=None, slots=None, filament_colors=None, bed_type=None, name=None, process_overrides=None, transform=None, object_filaments=None, assemble=False)`: Slice model files (`.stl`, `.3mf`, `.obj`, `.step`, `.stp`) into `.3mf` and G-code. Never prints. Exactly one of `filaments` or `slots` must be given. When using `slots` (e.g. `["A1"]` or `["A1", "A4"]`), presets and colors are resolved from AMS trays. `bed_type` defaults to `"Textured PEI Plate"` (matching the user's installed build plate) when omitted. `filament_colors` allows specifying hex colors (`"#RRGGBB"`) with `filaments`. Accepts optional `transform` dict for model scaling, rotations, auto-orientation, auto-arrangement, and cloning. `object_filaments` assigns 1-based filament indices to input files. `assemble=True` merges separate STL/OBJ parts into a single multi-part object.
5. `handoff_to_official_studio(three_mf_path)`: Opens sliced `.3mf` in official Bambu Studio for human inspection and manual print triggering.
6. `get_slice_result(job_dir)`: Re-read slice results and summary for a previous job (includes `slot_mapping`, `filament_colors`, `transform`, `object_filaments`, and `assemble`).
7. `get_plate_preview(job_dir, plate=1, view="plate")`: Return the embedded plate preview PNG from a sliced `.3mf` archive as an MCP image (views: `"plate"`, `"top"`, `"small"`).
8. `get_gcode_preview(job_dir, plate=1)`: Render sliced toolpaths with highlighted supports from job's G-code (`plate_<plate>.gcode`). Returns a 6-panel PNG preview (5 3D views + 1 2D support panel coloured by height with 1st layer model in grey) and summary statistics (`segments`, `support_ratio`, `max_z`, `support_max_z`, `extrusion_mm`, `support_mass_ratio`).
9. `preflight_check(job_dir, plate=1)`: Pre-print sanity checks for a sliced job before printing. Evaluates `support_ratio` (WARN if support mass exceeds 50% of model), `slicer_warnings` (WARN on unsupported overhangs or slicer warnings from `result.json` / `slice.log`), `supports_on_model` (WARN if supports rest on top of model surfaces in 2 mm XY grid), `settings_summary` (INFO summary of bed type, nozzle/bed temperatures, support settings), and `manual_checklist` (operator reminders in Ukrainian).
10. `cleanup_jobs(older_than_days=30, keep_last=20, dry_run=True)`: Delete old slice job directories under `$BAMBU_MCP_WORKDIR/jobs/` to reclaim disk space. Preserves at least `keep_last` most recent jobs, skips non-matching directories or symlinks, and defaults to `dry_run=True`. Note that catalog slice history for deleted jobs disappears.
11. `get_ams_state(timeout)`: Read loaded AMS filament slots and external spool over local MQTT. Read-only.
12. `get_printer_status(timeout=20)`: Read current printer status (state, progress, current/total layers, remaining minutes, job name, nozzle/bed/chamber temperatures, chamber light, print error & HMS codes) and loaded AMS trays over local MQTT. Read-only.
13. `catalog_add(paths=None, folder=None, recursive=True, tags=None, source=None, license=None)`: Index 3D model files into the local catalog. Exactly one of `paths` or `folder` must be given. Deduplicates by file content SHA256 (merging new paths and unioning tags). Caps at 2000 supported model files per call (safety cap of 50000 scanned entries). Hidden directories and `$BAMBU_MCP_WORKDIR` are skipped.
14. `catalog_search(query=None, tags=None, limit=20)`: Search local catalog with case-insensitive substring matching against name, notes, source, and paths. Requires all specified tags to match. Reports `available_paths` (existing files with matching size) and `missing: bool`.
15. `catalog_get(id)`: Retrieve full catalog model entry and linked `slice_history` from previous jobs under `$BAMBU_MCP_WORKDIR/jobs/*/job_info.json`.
16. `catalog_update(id, name=None, tags=None, add_tags=None, remove_tags=None, notes=None, source=None, license=None)`: Update catalog metadata, tags, notes, source, or license.
17. `catalog_remove(id)`: Remove a model entry from the catalog. Removes only the catalog metadata; never deletes files on disk.
18. `search_models(query, source=None, limit=10, sort=None)`: Search MakerWorld and Printables for ready-made 3D models (metadata only, no file downloads). Returns merged results with title, page URL, author, license, and popularity metrics (`downloads`, `likes`, `prints`). After downloading files manually, they can be indexed via `catalog_add(..., source=<url>, license=<licence>)`.
19. `analyze_model(model_path, transform=None, overhang_angle=45.0)`: Pre-print printability analysis for Bambu Lab P2S (bed 256x256x256 mm). Computes bounding-box dimensions, triangle count, signed volume, surface area, bed contact area (downward-facing triangles with normal_z < -0.99 within 0.05 mm of bed), footprint area, contact ratio, overhang area (>45° from vertical), overhang ratio, aspect ratio, whether the model fits the bed, 6 axis-aligned `orientation_candidates` sorted by overhang area, and `best_orientation`.
20. `recommend_settings(model_path, transform=None, filament_type=None)`: Recommend Bambu Studio print process overrides based on printability analysis. Emits process overrides (`enable_support`, `support_type`, `support_on_build_plate_only`, `brim_type`, `brim_width`, `wall_loops`), explanations, confidence, and `ask_human` flag with reasons when human review or reorientation is advised.
21. `get_camera_frame(width=960, timeout=20)`: Capture a live JPEG camera frame from the Bambu Lab P2S chamber camera over RTSPS. Read-only, sends nothing to the printer. Requires **LAN Only Liveview** enabled on the printer screen. Camera sees the whole bed well, but sees the nozzle tip only when the toolhead is in the front half of the build chamber.
22. `pause_print()`: Pause an active print over local MQTT. Requires `BAMBU_ALLOW_COMMANDS=1` and `gcode_state` RUNNING.
23. `resume_print()`: Resume a paused print over local MQTT. Requires `BAMBU_ALLOW_COMMANDS=1` and `gcode_state` PAUSE.
24. `stop_print()`: Stop/cancel an active or paused print over local MQTT. Requires `BAMBU_ALLOW_COMMANDS=1` and `gcode_state` RUNNING or PAUSE.
25. `skip_objects(obj_ids)`: Skip specific object IDs during a print (omits failed parts). Requires `BAMBU_ALLOW_COMMANDS=1` and `gcode_state` RUNNING or PAUSE.
26. `set_chamber_light(on)`: Turn the printer chamber light on or off. Requires `BAMBU_ALLOW_COMMANDS=1`. Allowed in any state.
27. `set_print_speed(level)`: Set print speed profile (`"silent"`, `"standard"`, `"sport"`). Requires `BAMBU_ALLOW_COMMANDS=1` and `gcode_state` RUNNING or PAUSE. Ludicrous mode is not allowed.
28. `list_print_objects(job_dir)`: Read a sliced job's `.3mf` metadata (`Metadata/slice_info.config`) to list printable object IDs, names, and plate numbers. Read-only, no switch required.
29. `start_print(job_dir, confirmed_by_user=False, plate=1, storage=None, bed_levelling=True)`: Upload sliced `.3mf` to printer (eMMC via TLS port 6000 when no SD card, or implicit FTPS when SD card is present) and start print via `project_file` command. The only tool that starts physical motion and heating; strictly requires `BAMBU_ALLOW_COMMANDS=1` and explicit human confirmation (`confirmed_by_user=True`). Before asking the user for confirmation, the agent must call `get_gcode_preview` and `preflight_check`, and show the user the render, WARN items, and `manual_checklist`.
30. `get_ai_detectors(timeout=20)`: Read current status and sensitivity of printer AI detectors (`xcam`) and `xcam.cfg` bitfield (spaghetti detection, nozzle clumping, purge chute pile-up, air printing, first layer inspection, build plate marker detection, printing monitor, etc.). Read-only, operates without the command switch.
31. `set_ai_detector(module, enabled, sensitivity=None)`: Configure printer AI detector module and sensitivity over local MQTT. Requires `BAMBU_ALLOW_COMMANDS=1`. Valid modules: `spaghetti_detector`, `pileup_detector`, `clump_detector`, `airprint_detector`, `printing_monitor`, `first_layer_inspector`, `buildplate_marker_detector`, `plate_offset_switch`. Sensitivity (`"low"`, `"medium"`, `"high"`) applies to modules with levels. Note: The printer gives no ack for xcam commands; confirmation is via reported cfg in post-publish push_status messages. This is a printer configuration change; per project rules its first real execution happens with the human present; do not turn detectors OFF autonomously — only the human decides that.


## Printer commands (opt-in)

The server supports a set of runtime printer control commands over local MQTT. Because sending commands alters physical hardware state, these capabilities are protected by a global safety switch and strict command levels.

### Global Safety Switch (`BAMBU_ALLOW_COMMANDS`)

- **Default**: Off. All command tools (`pause_print`, `resume_print`, `stop_print`, `skip_objects`, `set_chamber_light`, `set_print_speed`, `set_ai_detector`, `start_print`) immediately return:
  ```json
  {"sent": false, "error": "commands disabled: set BAMBU_ALLOW_COMMANDS=1 in the MCP server env"}
  ```
  without attempting any network connection to the printer.
- **Enabling**: Set `BAMBU_ALLOW_COMMANDS=1` in the CLI environment. `start-print` also requires explicit user confirmation.

### Command Levels and Safety Rules

- **Allowed Automatically**:
  - `pause_print()`: Pause an active print (requires `gcode_state: RUNNING`).
  - `set_chamber_light(on)`: Toggle chamber LED on or off (allowed in any state).
  - `skip_objects(obj_ids)`: Skip failed objects mid-print (requires RUNNING or PAUSE; already-skipped IDs are ignored and reported).
  - `stop_print()`: Cancel print (requires RUNNING or PAUSE).
  - `resume_print()`: Resuming after the agent's or operator's own pause.
- **Configuration Changes (First Change with Human Present)**:
  - `set_ai_detector(module, enabled, sensitivity=None)`: This is a printer configuration change; per project rules its first real execution happens with the human present; do not turn detectors OFF autonomously — only the human decides that.
- **Conditional (Human Confirmation Required)**:
  - `start_print(...)`: The only command tool that starts physical motion and nozzle/bed heating. Never call with `confirmed_by_user=true` without an explicit "yes" from the user in the current conversation.
  - Resuming after a pause the **PRINTER made** (e.g. spaghetti detection, filament runout, or HMS error codes): allowed only if the chamber camera (`get_camera_frame`) shows a clean nozzle and the error trigger is false or resolved; otherwise leave paused and ask the human operator.
- **Not Available**:
  - Manual axis/stepper moves, heating outside a print job, arbitrary G-code execution, firmware updates, and calibration routines are strictly disabled.

### Runtime Command Tools (9 Tools)

Command sending uses a single MQTT session: it subscribes to `device/<serial>/report`, publishes the command to `device/<serial>/request`, and collects the printer's command acknowledgement (`ack: {result, err_code}`) as well as incremental `push_status` updates over a ~5-second window. For xcam commands, the printer gives no ack message; confirmation is via reported cfg in post-publish push_status. This ensures `state_after` reflects immediate post-command state without stale pushall lag. Command responses include `ack` (or `confirmed` for `set_ai_detector`) and command-specific fields: `spd_lvl`/`spd_mag` for `set_print_speed`, `s_obj` for `skip_objects`, and chamber light mode for `set_chamber_light`. If no ack arrives within the timeout, the command returns with a note rather than failing.

1. `pause_print()`: Pauses the print job. Returns `sent`, `command`, `state_before`, `state_after`, `ack`, and `note`.
2. `resume_print()`: Resumes the paused print job.
3. `stop_print()`: Cancels and stops the print job.
4. `skip_objects(obj_ids: list[int])`: Skips up to 64 object IDs. Object IDs already in `print.s_obj` are skipped and reported. Returns `s_obj`.
5. `set_chamber_light(on: bool)`: Controls chamber light state (`on` or `off`). Returns `chamber_light` and `lights_report`.
6. `set_print_speed(level: str)`: Adjusts speed multiplier to `"silent"` (1), `"standard"` (2), or `"sport"` (3). Ludicrous mode is disallowed for print reliability. Returns `spd_lvl` and `spd_mag`.
7. `set_ai_detector(module: str, enabled: bool, sensitivity: str | None = None)`: Configures an AI detector module (`spaghetti_detector`, `pileup_detector`, `clump_detector`, `airprint_detector`, `printing_monitor`, `first_layer_inspector`, `buildplate_marker_detector`, `plate_offset_switch`). Modules with levels support sensitivity (`"low"`, `"medium"`, `"high"`). Gated by `BAMBU_ALLOW_COMMANDS=1`. Note: The printer gives no ack for xcam commands; confirmation is via reported cfg in post-publish push_status messages. Returns `confirmed` (true/false/null), note (if unconfirmed), and decoded post-command `detectors`. Per project rules, its first real execution happens with the human present; do not turn detectors OFF autonomously — only the human decides that.
8. `list_print_objects(job_dir: str)`: Inspects a sliced job directory to list printable objects `[{"id": int, "name": str, "plate": int}]`. Read-only, safe, and operates without the safety switch.
9. `start_print(job_dir: str, confirmed_by_user: bool = False, plate: int = 1, storage: str | None = None, bed_levelling: bool = True)`:
   Uploads a sliced `.3mf` to the printer and initiates printing via `project_file`.
   - **Automatic Transport Selection**:
     - If the printer has an SD card (`print.sdcard == true`), uploads via implicit FTPS (`port 990`, user `bblp`, TLS session reuse) as `<sanitized>.gcode.3mf` and starts print with URL `ftp://<name>.gcode.3mf`.
     - If the printer has no SD card (`print.sdcard == false`, e.g. stock P2S) and supports eMMC (`print.fun2` bit 0 set), uploads directly to internal eMMC cache via the chunked pipeline over implicit TLS on port 6000, and starts print with URL `brtc://emmc/<name>.gcode.3mf`.
     - An explicit `storage` override (`"emmc"` or `"sdcard"`) can be passed if needed.
   - **Confirmation Gate**: When `confirmed_by_user=False` (the default), no files are uploaded and no print command is sent. It returns `{"sent": false, "needs_confirmation": true, "summary": {...}}` with the 3MF filename, plate number, slot mapping, derived AMS mapping, estimated time, filament usage, current printer state, chosen transport, resolved bed type, and instruction.
   - **Confirmation Flow**:
     1. Call `start_print(job_dir, confirmed_by_user=False)` to fetch the summary.
     2. Call `get_camera_frame()` to view the build plate.
     3. Ask the user: *"Is the bed empty and clean? Show this summary and a camera frame; call again with confirmed_by_user=true only after an explicit yes in this conversation."*
     4. Only after an explicit "yes" in the current conversation, call `start_print(job_dir, confirmed_by_user=True)`.
   - **Execution & Preconditions**:
     - Precondition: requires `gcode_state` in `IDLE`, `FINISH`, or `FAILED` (rejects `RUNNING`, `PAUSE`, `PREPARE`).
     - Uploads the job's `.3mf` as `<sanitized job name>.gcode.3mf` via the chosen transport (port 6000 eMMC or port 990 FTPS).
     - Resolves `bed_type` from `Metadata/project_settings.config` (`curr_bed_type`) inside the 3MF, falling back to slice result or `"auto"`.
     - Derives `ams_mapping` and `ams_mapping2` from the job's `slot_mapping` (`"A1"` -> 0, `"A4"` -> 3, `"B1"` -> 4; external spools -> `255/255`). If no slot mapping exists, prints with `use_ams=False` and empty mapping arrays.
     - Sends MQTT `project_file` command with a randomly seeded sequence ID in 20000–29999, waits ~5 seconds, and returns `state_after`.


### Chamber Camera Liveview (`get_camera_frame`)

To capture frames with `get_camera_frame`:
1. On the printer touchscreen, navigate to **Settings** → **Network** and enable **LAN Only Liveview**. When this toggle is off, port 322 refuses connections.
2. Ensure `ffmpeg` is installed (`shutil.which("ffmpeg")` or `/opt/homebrew/bin/ffmpeg`).
3. Connection credentials (`BAMBU_IP` and `BAMBU_ACCESS_CODE`) must be configured via environment variables or `config.json` / `.secrets.json`.

## Pre-Print Printability Analysis & Recommendations

`analyze_model` and `recommend_settings` provide pre-print validation for the Bambu Lab P2S build volume (256x256x256 mm) using pure standard-library mesh parsing (.stl, .3mf, .obj):

- **Geometric Analysis**: Calculates volume, surface area, footprint, bed contact ratio, aspect ratio, and downward-facing overhang area exceeding `overhang_angle`.
- **Settings Recommendations**: Produces ready-to-use `process_overrides` for `slice_model` (e.g. tree supports for overhangs >= 2%, outer brims for low contact ratio < 0.3 or tall aspect ratio > 3, and extra wall loops for tall models).
- **Human Review Flag**: When `ask_human` is `true` (e.g. model exceeds 256 mm bed, heavy overhangs > 25%, or almost no flat base with bed contact < 1.0 mm² or contact ratio < 0.05), callers should pause and ask the human operator before slicing.

## Model Transforms

`slice_model`, `check_model`, `analyze_model`, and `recommend_settings` support an optional `transform` dictionary:

```json
{
  "scale": 1.5,
  "rotate_x": 0,
  "rotate_y": 90,
  "rotate_z": 45,
  "orient": true,
  "arrange": true,
  "copies": 3
}
```

### Supported Keys and Constraints

| Key | Type | Valid Range / Values | Description |
|---|---|---|---|
| `scale` | `float` / `int` | `> 0` and `<= 10` | Uniform scale factor. |
| `rotate_x` | `float` / `int` | `[-360, 360]` | Rotation around X axis in degrees. |
| `rotate_y` | `float` / `int` | `[-360, 360]` | Rotation around Y axis in degrees. |
| `rotate_z` | `float` / `int` | `[-360, 360]` | Rotation around Z axis in degrees. |
| `orient` | `bool` | `true` / `false` | Automatic model orientation for optimal printing. |
| `arrange` | `bool` | `true` / `false` | Automatic plate arrangement. |
| `copies` | `int` | `1..50` | Number of instances to slice. Automatically arranges duplicate objects on the plate. |

- **Validation**: Any unrecognized key raises `ValueError` with the list of allowed keys.
- **Cloning Duplicates**: Slicing multiple copies (`copies > 1`) maps to Bambu Studio's `--clone-objects` CLI mechanism and automatically enables `--arrange 1` so objects do not overlap. Explicitly setting `arrange: false` when `copies > 1` raises a `ValueError`.
- **3MF Duplication Limitation**: Due to Bambu Studio CLI constraints (`can not load 3mf when set clone_objects`), duplicating `.3mf` models with `copies > 1` is rejected with `ValueError`. Use STL/OBJ for multi-copy slicing.
- **Pre-slice Fit Checks**: `check_model` applies `scale` and axis rotations (`rotate_x`, `rotate_y`, `rotate_z`) to vertex coordinates to recompute the exact bounding box and bed fit before slicing. Plate-level options (`copies`, `arrange`, `orient`) do not alter individual object dimensions.
- **Ensure on Bed**: When `scale`, `rotate_x`, or `rotate_y` is specified in `transform`, `build_slice_argv` automatically passes `--ensure-on-bed` before `--slice` so scaled or rotated models are dropped to the build plate instead of floating.

## Multi-Colour Printing

`slice_model` supports multi-colour printing across multiple filaments or AMS slots using per-object filament assignment and optional part assembly.

### Printing a 2-Colour Model (Separate STL Parts)

To print a multi-colour object composed of separate part files (e.g. body and accents):
1. Supply the part file paths in `model_paths`.
2. Map each part to its filament using 1-based indices in `object_filaments` parallel to `model_paths`.
3. Provide the filaments via `slots` (e.g. `["A1", "A4"]`) or `filaments` (with optional `filament_colors`).
4. Set `assemble=True` to assemble the parts into a single compound model on the build plate.

Example:
```json
{
  "model_paths": ["/path/to/part_black.stl", "/path/to/part_white.stl"],
  "machine": "Bambu Lab P2S 0.4 nozzle",
  "process": "0.20mm Standard @BBL P2S",
  "slots": ["A1", "A4"],
  "object_filaments": [1, 2],
  "assemble": true
}
```

### Human Confirmation in Official Bambu Studio
When `handoff_to_official_studio` opens the sliced `.3mf` in Bambu Studio, the actual physical AMS slot mapping is confirmed by the human operator in the official Bambu Studio print dialog prior to sending the print job to the printer.

### Painted Multi-Colour 3MFs
- Multi-colour painted models inside `.3mf` archives (stored as `slic3rpe:mmu_segmentation` facet data) preserve all painted colors when sliced directly via CLI without `object_filaments`.
- Do not pass `object_filaments` when slicing `.3mf` files; the Bambu Studio CLI only supports `--load-filament-ids` on raw mesh imports (STL/OBJ).

## Filament Preferences

When slicing by AMS slots (`slots`), the server resolves loaded spools to local filament presets using `filament_id` (from `tray_info_idx`) or material fallback. If multiple candidate presets exist for the machine, a preference file located at `$BAMBU_MCP_WORKDIR/filament_preferences.json` (defaults to `~/BambuAI/filament_preferences.json`) selects the preferred preset:

```json
{
  "GFG99": "Generic PETG 333"
}
```

If the preferred preset is not found or is incompatible with the selected machine, candidate search continues as normal. If candidates remain ambiguous, `slice_model` raises a `ValueError` listing the candidate preset names.

## Local Model Catalog

The server maintains a local 3D model catalog to help AI agents organize, search, and track 3D model assets and their slicing history.

### Storage Location
- Catalog file: `$BAMBU_MCP_WORKDIR/catalog.json` (defaults to `~/BambuAI/catalog.json`).
- Format: `{"version": 1, "models": {<id>: { ... }}}`.
- Model ID: First 12 hexadecimal characters of the file content SHA256.

### Deduplication Rule
- When adding a model whose content SHA256 is already present in the catalog, a duplicate entry is never created.
- Instead, the new file path is merged into the existing entry's `paths` list (if not already recorded), any newly supplied `tags` are unioned with existing tags (lowercase and deduped), and `updated_at` is refreshed. The model ID is returned in `updated`.

### Concurrency and Atomic Writes
- Writes are fully atomic: data is written to a temporary file in the same directory (`catalog_*.tmp`) followed by `os.replace` to `catalog.json`.
- All read-modify-write operations are synchronized using an exclusive `fcntl.flock` on a sibling lock file (`$BAMBU_MCP_WORKDIR/catalog.json.lock`).
- This allows multiple concurrent MCP server processes or tool calls to safely read and update the catalog without race conditions or lost entries.

