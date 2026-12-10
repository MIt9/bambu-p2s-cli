# Portable setup — stage 1

The Python package now includes `bambu-ai init` and `bambu-ai doctor`. This is the
configuration foundation, not a standalone macOS installer. Official
Bambu Studio, Python >=3.12 and uv are still required. Intel Macs need an x86_64
or universal Studio build; the existing arm64 build cannot run on Intel.

From the project directory:

```sh
uv sync --locked
uv run bambu-ai init
uv run bambu-ai doctor
```

`init` creates `~/.bambu-studio-ai/config.json` only if it does not exist. It never
rewrites an existing file. All commands honor `BAMBU_STUDIO_AI_HOME` for an alternate
configuration directory. Existing printer fields and `.secrets.json` remain supported.

Example configuration (replace the printer placeholders):

```json
{
  "printer_ip": "192.168.1.150",
  "serial": "YOUR_PRINTER_SERIAL",
  "studio_bin": "runtime/BambuStudio.app/Contents/MacOS/BambuStudio",
  "user_datadir": "studio-data",
  "workdir": "~/BambuAI"
}
```

Relative paths resolve against the configuration directory, independently of the
working directory used by the CLI or launchd. Existing environment variables
override the corresponding JSON keys:

| JSON key | Environment override |
| --- | --- |
| studio_bin | BAMBU_STUDIO_BIN |
| user_datadir | BAMBU_USER_DATADIR |
| workdir | BAMBU_MCP_WORKDIR |
| supervisor_dir | BAMBU_SUPERVISOR_DIR |
| official_app | BAMBU_OFFICIAL_APP |

With no explicit Studio path, discovery prefers the app under the configuration
directory's `runtime/`, then the development build for the host architecture. It
does not select the official Studio automatically. The official application remains
the optional target for manual handoff.

`doctor` reports paths, executable presence, Mach-O architecture compatibility on
macOS, printer IP/serial presence and optional ffmpeg/Claude executables. Exit code
1 means required local checks failed. It does not execute Studio, access Keychain,
read the access code, contact services, or verify Studio CLI capabilities. Optional
tool availability does not fail the basic slicing check. Supervisor credentials,
Claude authorization, native dylib dependencies and live connectivity still need
separate checks before deployment.

Keep the access code in `.secrets.json` with restricted permissions; Telegram tokens
remain in Keychain. Printer commands retain the existing `BAMBU_ALLOW_COMMANDS=1`
opt-in, which cannot be enabled by config.json.

The CLI and supervisor share the configured workdir; migrate jobs, catalog, models and
supervisor state together. Existing absolute model/job paths are not rewritten.
No services are installed or started by these commands.

Build the Python distribution with `uv build`. It contains the CLI and
supervisor code, but not Studio, Python, ffmpeg, Claude or user data. Native Intel
Studio packaging and launchd installation are the next release stage.
