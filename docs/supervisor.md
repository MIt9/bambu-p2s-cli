# Bambu AI Supervisor Daemon (Part 4b-1 & 4b-2)

The `bambu-supervisor` daemon monitors the 3D printer over local MQTT, detects anomalies, evaluates camera frames using Claude Code CLI, and sends alerts with camera snapshots to authorized Telegram chats.

> [!NOTE]
> Automatic pause and light-on require `BAMBU_ALLOW_COMMANDS=1`. Without it the daemon reports alarms with “commands disabled, not paused”. It never automatically resumes, stops, skips objects, or switches the light off. In Part 4b-2, Telegram buttons for vision recommendations execute commands *only upon human approval* when `BAMBU_ALLOW_COMMANDS=1`, the printer is in `PAUSE`, and the recommendation is fresh (<30 min).

## Attribution, guarded commands and feedback

- Every successful MCP printer command records an informational `own_command` with `command` and `source: mcp`. Start records include the uploaded filename, job directory, presets, process overrides, bed and available filament metadata.
- A `RUNNING -> PAUSE` transition within 90 seconds of a pause marker from MCP or supervisor is informational (“paused by us”) and is not sent to Telegram. Otherwise it is an alarm (“Printer paused by itself”), including current print_error/HMS codes and known meanings, with photo and Так/Ні/Стоп buttons.
- Layer stall, temperature deviation, and new HMS alarms while RUNNING can trigger one automatic pause attempt per print job when commands are enabled. Cancellation code `0300400C` remains informational. A successful pause records `own_command` with `source: supervisor` and an `auto_pause` alarm with photo and buttons. Resuming a paused job does not reset this allowance.
- Before any Telegram photo, a reported off chamber light is turned on when commands are enabled, journaled as a supervisor command, and given two seconds to illuminate. Failed capture falls back to a text notification.
- `RUNNING -> FINISH` sends all allowed chats “Друк <file> завершено. Як результат?” with a photo and five buttons: `ok`, `підтримки`, `спагеті`, `відклеїлось`, `інше`. Each press is acknowledged and journaled as `print_feedback`, linked to the latest start marker for that filename or the matching subtask name from the start payload. The prompt retains that job context even if another job starts before the reply.
- Choosing `інше` asks for text; the next non-command text from that allowed chat within 30 minutes adds a `print_feedback` entry with `note`. Pending text requests live in memory and expire on bot restart.
- Read-only MCP tool `get_print_feedback(limit=20)` returns recent feedback entries, most recent last, for learning. Token retrieval remains Keychain-only; tokens and printer secrets are sanitized.

---

## Camera Frame Evaluation & Vision Approval Loop (Part 4b-2)

The supervisor integrates multi-tier vision inspection using the local Claude Code CLI subscription (Plan D8: no API key required, subscription-backed).

### Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `BAMBU_CLAUDE_BIN` | `claude` | Path to the Claude Code CLI binary. |
| `BAMBU_VISION_INTERVAL_MIN` | `10` | Periodic inspection interval (in minutes) while `RUNNING` and `layer >= 2`. |
| `BAMBU_VISION_MIN_CONFIDENCE` | `0.6` | Minimum confidence threshold for Haiku defect detection to trigger escalation. |
| `BAMBU_ALLOW_COMMANDS` | `0` | Master guard: must be `1` to allow auto-pause or execution of human-approved commands. |

### Cost & Resource Note

- **Haiku checks**: Each routine check is ~ one short `claude -p` invocation with `--model haiku`, strictly scoped tools (`--allowedTools Read`), and `--no-session-persistence`. Fast (90 s timeout) and lightweight.
- **Opus escalation**: `--model opus` is invoked only when Haiku detects `suspicious` or `failure` with `confidence >= BAMBU_VISION_MIN_CONFIDENCE`. Opus calls are capped at a hard maximum of **3 calls per print job**.
- Both tiers execute under the existing Claude Code CLI local subscription without per-token API charges.

### Two-Tier Vision Architecture

1. **Tier 1 (Haiku Routine Check)**:
   - Evaluates while `gcode_state == "RUNNING"` and `layer >= 2`, every `BAMBU_VISION_INTERVAL_MIN` (default 10) minutes.
   - Also triggers immediately on any `warn` or `alarm` event and on printer self-pause.
   - Grabs the current frame via `grab_frame`.
   - Context provided: print filename, layer `x/y`, progress `%`, and the expected top-down plate preview image extracted from the job's `.3mf` archive (if available).
   - Schema: `{verdict: ok|suspicious|failure|no_print, confidence: 0..1, reason: str}`.
   - Journaled as `vision_check` (`info` for `ok`/`no_print`; `warn` for `suspicious`/`failure`).
   - Single-flight guarantee: at most 1 vision check in flight at any given time.

2. **Tier 2 (Escalation & Opus Recommendation)**:
   - Triggered when Haiku returns `suspicious` or `failure` with `confidence >= 0.6`.
   - If printer is `RUNNING` and `BAMBU_ALLOW_COMMANDS=1`: attempts a single auto-pause (counts as the print job's single auto-pause allowance; if already used, does not pause again, just alarms). Journaled as `own_command` with `source: supervisor`.
   - Invokes Claude Opus (`--model opus`, 240 s timeout) with frame, plate preview, current printer status snapshot, last 10 journal events, and sliced object list (`list_print_objects`).
   - Schema: `{action: resume|skip_objects|stop|wait_human, object_ids: [int], confidence: float, reason: str}`.
   - Capped at max 3 Opus calls per job. Subsequent detections send an alarm notification stating the Opus limit was reached.

### Human-in-the-Loop Approval Flow

- When Opus produces a recommendation, an alarm is sent to authorized Telegram chats with the camera photo, Haiku defect reason, Opus recommendation, and inline action buttons:
  - `Так (виконати: <action>)`
  - `Ні (лишити паузу)`
  - `Стоп`
- **Execution Rules**:
  - **Так**: Daemon executes the recommended action via standard command plumbing **only if**:
    1. `BAMBU_ALLOW_COMMANDS=1` is set.
    2. Printer is currently in `PAUSE` state.
    3. The recommendation is not older than 30 minutes (freshness check).
    4. The active job matches the job key of the recommendation.
    5. If `action == "wait_human"`, `Так` merely acknowledges without issuing printer commands.
  - **Стоп**: Executes `stop_print` if `BAMBU_ALLOW_COMMANDS=1` and printer is in `PAUSE`.
  - **Ні**: Retains pause state, issues no commands.
  - Every executed command is recorded in the journal as `own_command` with `source: "telegram_approved"`.
  - **Safety invariants**: Nothing executes without explicit human button press. The daemon never auto-resumes a printer-initiated pause, never sends raw G-code, and never alters temperatures or axes. Subprocess failures, timeouts, or invalid JSON schema are logged as `vision_error` (`warn`, journal only) with no action taken.

---

## Architecture & Responsibilities

1. **MQTT Monitoring**: Subscribes to `device/<serial>/report` with automatic exponential backoff reconnects, merging incremental status pushes into a unified state snapshot.
2. **Rule Engine & Health Checks**:
   - **State transitions**: `gcode_state` changes (e.g. `RUNNING -> PAUSE`, `FAILED`, `FINISH`).
   - **Printer errors & HMS codes**: Detected and decoded via `ERROR_CODE_MEANINGS` (e.g. `0300400C` is treated as informational print cancellation).
   - **Layer stall**: Layer count failing to advance for >15 minutes while in `RUNNING` state.
   - **Temperature deviation**: Nozzle or bed temperature deviating by >15°C from non-zero target for >3 minutes while `RUNNING`.
   - **MQTT disconnection**: Broker connection lost for >2 minutes.
   - **Debouncing**: Identical event `(kind, code)` pairs are suppressed for 10 minutes.
3. **Structured Journal**: Appends JSONL events to `~/BambuAI/supervisor/events.jsonl`.
4. **Telegram Bot**:
   - Token retrieved securely from macOS Keychain:
     ```bash
     security find-generic-password -a bambu -s bambu-telegram-bot -w
     ```
   - Token and printer credentials are automatically sanitized from all logs, URLs, and journal entries.
   - Dynamic owner binding: The first private chat to send `/start` becomes the owner.
   - Access control allowlist stored at `~/BambuAI/supervisor/allowed_chats.json`.
   - Unknown chats are silently ignored (no response sent; security log recorded in journal).
   - Commands:
     - `/status`: Short summary of current state, progress, layer, and temperatures.
     - `/photo`: Live frame captured via `grab_frame` and sent as a photo.
     - `/allow <chat_id>`: Owner-only command to grant access to another chat.
     - `/revoke <chat_id>`: Owner-only command to revoke access from a chat.
   - Inline alert buttons: "Так", "Ні", "Стоп" on alarm events only log a `human_reply` entry to the journal. No printer commands are issued.

---

## Manual Execution

### 1. Configure Credentials

Ensure printer settings are present in `~/.bambu-studio-ai/config.json` and `~/.bambu-studio-ai/.secrets.json`, or exported as environment variables:

```bash
export BAMBU_IP="192.168.1.150"
export BAMBU_SERIAL="01P00A123456789"
export BAMBU_ACCESS_CODE="12345678"
```

Store the Telegram bot token in the macOS Keychain:

```bash
security add-generic-password -a bambu -s bambu-telegram-bot -w "<YOUR_BOT_TOKEN>"
```

### 2. Run from CLI

Run the supervisor daemon directly using `uv`:

```bash
cd mcp-server
BAMBU_ALLOW_COMMANDS=1 uv run bambu-supervisor
```

Stop it with Ctrl+C or `pkill -f bambu-supervisor`. A daemon started from a Claude Code session dies with that session; use launchd (below) for anything long-lived.

---

## Moving to Another Machine

The daemon and the MCP server **must run on the same machine and share `~/BambuAI/supervisor/`**. MCP writes `own_command` markers (start_print, pause, ...) into the same `events.jsonl` that the daemon reads. If the two are split, our own pauses look like "Printer paused by itself" alarms, and FINISH feedback can no longer find the job. If MCP stays on the laptop, the daemon stays there too.

Checklist for the target Mac:

1. **Same LAN as the printer.** The P2S must be in LAN-only + Developer Mode (for commands) with "LAN Only Liveview" enabled on the printer screen (for the camera). Reserve the printer IP in DHCP; it is stored in `config.json`.
2. **Tools:** `uv` (Python ≥ 3.12 is fetched by uv), `ffmpeg` (`brew install ffmpeg`, camera frames), `claude` CLI logged in to the subscription (`claude` once interactively; vision checks run `claude -p`). Set `BAMBU_CLAUDE_BIN` if `claude` is not on launchd's PATH.
3. **Code:** clone this repo, then `uv sync`.
4. **Printer credentials:** copy `~/.bambu-studio-ai/config.json` and `~/.bambu-studio-ai/.secrets.json` (contains the access code; copy via a private channel, `chmod 600`).
5. **Telegram token:** Keychain does not migrate on its own. On the new Mac:
   `security add-generic-password -a bambu -s bambu-telegram-bot -w` (it prompts for the token, so the token stays out of shell history). On first read, macOS may ask for Keychain access; choose "Always Allow", otherwise launchd starts fail silently.
6. **Owner binding:** copy `~/BambuAI/supervisor/allowed_chats.json`. Without it the **first chat to send `/start` becomes owner**, so send `/start` from your own account immediately after the first start. Copy `events.jsonl` too if feedback history matters.
7. **Only one daemon per bot token.** Stop the old one first (`pkill -f bambu-supervisor`). Two pollers on one token get Telegram `409 Conflict`, and both may act on alarms.
8. **Smoke test:** run it manually (`BAMBU_ALLOW_COMMANDS=1 uv run bambu-supervisor`), then in Telegram `/status` and `/photo`. Then install the launchd job below.

---

## Launchd Service Template (Mac mini)

> [!IMPORTANT]
> **TEMPLATE ONLY — DO NOT INSTALL ON DEVELOPMENT LAPTOP.**
> This template is designed for deployment on the dedicated Mac mini host once migration takes place.

Create the file `~/Library/LaunchAgents/com.bambu.supervisor.plist` on the target machine:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.bambu.supervisor</string>

    <key>ProgramArguments</key>
    <array>
        <!-- Path to uv or virtualenv python executable -->
        <string>/Users/bambu/.cargo/bin/uv</string>
        <string>run</string>
        <string>--directory</string>
        <string>/Users/bambu/bambu-cli</string>
        <string>bambu-supervisor</string>
    </array>

    <key>RunAtLoad</key>
    <true/>

    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key>
        <false/>
        <key>NetworkState</key>
        <true/>
    </dict>

    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/Users/bambu/.cargo/bin:/Users/bambu/.local/bin</string>
        <key>BAMBU_ALLOW_COMMANDS</key>
        <string>1</string>
        <key>BAMBU_MCP_WORKDIR</key>
        <string>/Users/bambu/BambuAI</string>
    </dict>

    <key>StandardOutPath</key>
    <string>/Users/bambu/BambuAI/supervisor/supervisor.log</string>

    <key>StandardErrorPath</key>
    <string>/Users/bambu/BambuAI/supervisor/supervisor.err.log</string>

    <key>ProcessType</key>
    <string>Background</string>
</dict>
</plist>
```

### Target Host Management Commands

```bash
# Load and start daemon
launchctl load ~/Library/LaunchAgents/com.bambu.supervisor.plist

# Check status
launchctl list | grep com.bambu.supervisor

# View logs
tail -f ~/BambuAI/supervisor/supervisor.log
tail -f ~/BambuAI/supervisor/events.jsonl

# Unload daemon
launchctl unload ~/Library/LaunchAgents/com.bambu.supervisor.plist
```
