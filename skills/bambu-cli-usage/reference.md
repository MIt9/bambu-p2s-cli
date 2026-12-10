# bambu CLI parameter reference

Taken from `bambu <command> --help`. Call as
`uv run --project /path/to/bambu-cli bambu [--out-dir DIR] <command> ...`.
Lists and dicts are JSON strings in single quotes; booleans are `true`/`false`. `*` marks a required parameter. Run `bambu <command> --help` for the full docstring.

## Presets
- `list-presets`: `--type` machine|process|filament, `--source` system|user, `--query` substring, `--limit` (default 50), `--refresh` bool. Returns `[{type, name, source}]`.
- `get-preset-settings`: `--type`*, `--name`* (exact), `--keys` list of exact keys, `--query` key substring. Returns `{type, name, source, settings}`.

## Model analysis
- `check-model`: `--model-paths`* list, `--machine` (default `Bambu Lab P2S 0.4 nozzle`), `--transform` dict. Per model: size, bounding_box, triangle_count, fits. `.step`/`.stp` report `supported: false`.
- `analyze-model`: `--model-path`*, `--transform`, `--overhang-angle` degrees (default 45). Returns volume, contact and overhang ratios, `fits_bed`, `orientation_candidates`, `best_orientation`.
- `recommend-settings`: `--model-path`*, `--transform`, `--filament-type` (PLA, PETG, ABS, ASA, PC), `--printer-model`, `--bed-temperature` (C). Returns `analysis`, `process_overrides`, `explanations`, `ask_human`, `ask_reasons`, `confidence`.
- `transform` dict keys: `scale` (>0, <=10), `rotate_x`/`rotate_y`/`rotate_z` (-360..360), `orient` bool, `arrange` bool, `copies` (1..50). Example: `--transform '{"scale": 1.2, "rotate_z": 90}'`.

## Slicing and jobs
- `slice-model`: `--model-paths`* list (.stl .3mf .obj .step .stp), `--machine`*, `--process`*, exactly one of `--filaments` (preset names) or `--slots` (e.g. `'["A1","A4"]'`), `--filament-colors` list of `#RRGGBB` (not with `--slots`), `--bed-type` (Cool Plate, Engineering Plate, High Temp Plate, Textured PEI Plate, Supertack Plate; default Textured PEI Plate), `--name`, `--process-overrides` dict, `--transform` dict, `--object-filaments` list of 1-based indices parallel to `--model-paths` (STL/OBJ only), `--assemble` bool (merge parts into one multi-part object; not with `copies` > 1). Returns `job_dir, three_mf, gcode_files, predicted_seconds, filament_grams, warnings, presets_used, process_overrides, slot_mapping, filament_colors, transform, object_filaments, assemble`. Never starts a print.
- `get-slice-result`: `--job-dir`*.
- `cleanup-jobs`: `--older-than-days`, `--keep-last`, `--dry-run` (default true). Returns `would_delete`/`deleted`, `kept`, `freed_bytes`.
- `handoff-to-official-studio`: `--three-mf-path`* (absolute, under the workdir). The human checks AMS mapping and presses Print.

## Previews and preflight
- `get-plate-preview`: `--job-dir`*, `--plate` (1-based, default 1), `--view` plate|top|small. Image.
- `get-gcode-preview`: `--job-dir`*, `--plate`. Image plus stats (segments, support ratio, max Z, support max Z).
- `preflight-check`: `--job-dir`*, `--plate`. Returns `status` PASS|WARN, `checks [{id, status, detail}]`, `manual_checklist`.
- `list-print-objects`: `--job-dir`*. Returns `{"objects": [{id, name, plate}]}`.

## Printer state (read-only)
- `get-printer-status`: `--timeout` seconds (1-60, default 20). Returns state, progress_pct, layer, remaining_minutes, job_name, temperatures, chamber_light, errors, ams_trays.
- `get-ams-state`: `--timeout`. Returns `trays` (label, material, name, color, remaining_pct, active, ...).
- `get-ai-detectors`: `--timeout`. Returns each detector `{enabled, sensitivity?}`.
- `get-camera-frame`: `--width` (160..1920, default 960), `--timeout`. Image; needs "LAN Only Liveview" on the printer.

## Print control (need `BAMBU_ALLOW_COMMANDS=1`, see SKILL.md section 5)
All return `{sent, command, state_before, state_after, note}`; disabled returns an error and sends nothing.
- `start-print`: `--job-dir`*, `--confirmed-by-user` (default false; true only after explicit user approval), `--plate`, `--storage` emmc|sdcard (default auto), `--bed-levelling` (default true).
- `pause-print` (needs RUNNING), `resume-print` (needs PAUSE), `stop-print` (RUNNING or PAUSE): no parameters.
- `skip-objects`: `--obj-ids`* list of ids from `list-print-objects`, max 64, e.g. `--obj-ids '[2, 3]'`.
- `set-chamber-light`: `--on`* true|false.
- `set-print-speed`: `--level`* silent|standard|sport.
- `set-ai-detector`: `--module`* (spaghetti_detector, pileup_detector, clump_detector, airprint_detector, printing_monitor, first_layer_inspector, buildplate_marker_detector, plate_offset_switch), `--enabled`* bool, `--sensitivity` low|medium|high (only for the first four modules), `--collect-timeout` seconds (default 5).

## Catalog (local index, content-hash ids of 12 hex chars)
- `catalog-add`: exactly one of `--paths` list or `--folder`; `--recursive` (default true), `--tags` list, `--source` URL or designer, `--license`.
- `catalog-search`: `--query`, `--tags` list (all must match), `--limit` (default 20).
- `catalog-get`: `--id`*. Includes `slice_history`.
- `catalog-update`: `--id`*, `--name`, `--tags` (replace), `--add-tags`, `--remove-tags`, `--notes`, `--source`, `--license`.
- `catalog-remove`: `--id`*. Removes the entry only.

## Model search
- `search-models`: `--query`*, `--source` makerworld|printables (default both), `--limit` (default 10), `--sort` downloads|likes|newest|relevance. Metadata only: title, url, author, license, likes, downloads. After the user downloads a file, index it with `catalog-add --paths ... --source <url> --license <license>`.

## History and supervisor
- `get-print-feedback`: `--limit`.
- `get-supervisor-events`: `--limit` (default 50), `--min-severity` info|warn|alarm.
- `supervisor-status`: local journal path, event count, last event and age, and daemon status if known.

## Setup
- `init`: plain-text output. `doctor`: local checks by default; `--live` probes TCP ports and optional `mini_host` / `BAMBU_MINI_HOST`; `--json` emits structured checks; with a MAC configured `--live` first resolves it (check `mac`, `ok`/`unreachable`) and probes that IP, falling back to `printer_ip`. Only MQTT reachability affects the live exit status.

Errors have an `error` message and a `code`: `printer_unreachable`, `printer_no_report`, `auth_failed`, `commands_disabled`, `not_configured`, or `error`. Set `printer_ca_file` or `BAMBU_PRINTER_CA_FILE` to enable certificate verification; MQTT verifies the chain only.
- Printer address: `printer_ip` (`BAMBU_IP`) and/or `printer_mac` (`BAMBU_MAC`; any notation, e.g. `aa:bb:cc:00:11:22`). MAC only: the IP is looked up in the ARP table (`arp -an`, plus a UDP wake-up sweep of the local /24) and failure is `printer_unreachable`. Both: MAC lookup first, silently falls back to `printer_ip`. IP only: no lookup. Same-subnet only (assumes a /24).
