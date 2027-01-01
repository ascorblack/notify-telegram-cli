# notify-telegram-cli

Send a clear Telegram DM from an agent to one paired developer. Pass facts as JSON. The CLI lays out the report, embeds screenshots, sends files as quiet replies, updates progress in place and returns a receipt. No background service is needed for outbound reports.

**Upgrading from 0.2:** sending now requires one-time operator pairing. Local Markdown image syntax no longer reads files. Declare attachments explicitly. Use the full checkout, not a standalone copy of `notify_cli.py`.

## Preview without a bot

Python 3.10+ on Linux, macOS or Windows. No runtime dependencies outside the standard library. Run from the project containing the files to send. From this checkout:

```bash
uv run --no-project python notify_cli.py --validate --json - <<'JSON'
{
  "op": "report",
  "run": "checkout/deploy/123",
  "revision": 1,
  "project": "Checkout",
  "state": "blocked",
  "summary": "Production is unchanged. Two payment tests failed.",
  "decision": "Retry the tests or leave the release paused?",
  "metrics": {"Passed": 246, "Failed": 2},
  "links": [{"label": "Open logs", "url": "https://example.com/run/123"}],
  "details": "Timeout waiting for the payment sandbox."
}
JSON
```

The first phone screen should tell the developer what happened and what to do:

> **⛔ Checkout**
>
> **Blocked.** Production is unchanged. Two payment tests failed.
>
> **Decision:** Retry the tests or leave the release paused?
>
> **Passed:** 246 · **Failed:** 2
>
> ▸ Details
>
> **Open logs**

This is a formatting example, not a Telegram screenshot. `--validate` and `--dry-run` use the same planner and local file checks as delivery, without contacting Telegram or writing the journal. Previews show upload sizes, estimated notifications, symbolic IDs and redacted query strings. They cannot verify Telegram permissions, server-side validation or actual display.

## Install and pair

### Put `notify` on PATH

From a trusted `git clone` of this repository, run **one** command. Use a permanent Python 3.10+ installation. The installer works offline, bundles the CLI into a single launcher, and adds its directory to the persistent `PATH`. The source checkout is not needed to run it. Keep the selected Python interpreter installed.

| Platform | Current user (recommended) | All users (administrator) |
|---|---|---|
| macOS or Linux | `python3 install.py` | `sudo python3 install.py --system` |
| Windows, PowerShell or cmd | `py -3 install.py` | `py -3 install.py --system` in an elevated terminal |

Use a trusted, **machine-wide** Python for `--system`, not a virtual environment or a Python installed under a user's home. Windows needs the standard Python distribution with `ensurepip` for the native `.exe` launcher. If `py` is unavailable, use `python` instead.

**Restart the terminal and the agent process** so they inherit the new environment. If a desktop launcher still has the old `PATH`, sign out and back in. Check `notify --help` from another directory. Use `command -v notify` on macOS/Linux or `where.exe notify` on Windows to detect another installation taking precedence. Services and IDEs with a custom `PATH` may need the full executable path.

- **Linux/macOS:** user installs go to `~/.local/share/notify-telegram-cli/bin`. The installer adds a guarded block to `.profile`, `.bashrc`, existing Bash login files, `.zprofile`, `.zshrc` and a Fish 3.2+ `conf.d` file. It respects `ZDOTDIR` and `XDG_CONFIG_HOME`. All-users installs go to `/usr/local/bin` with `/etc/profile.d/notify-telegram-cli.sh` on Linux or `/etc/paths.d/notify-telegram-cli` on macOS.
- **Windows:** `%LOCALAPPDATA%\notify-telegram-cli\bin` (User Path) or `%ProgramFiles%\notify-telegram-cli\bin` (Machine Path). Existing entries and unexpanded environment variables are preserved. Use forward slashes for relative paths in JSON.
- **Preview, update, remove:** append `--dry-run` to preview. Run the same command again after `git pull --ff-only` to upgrade. Append `--uninstall` to remove the managed launcher and PATH changes; repeat `--system` for all-users removal. Existing unrelated launchers are not overwritten. Remove any older checkout-linked launcher separately if it shadows this one.

Only the executable is shared. **No Telegram credentials are written to PATH, shell profiles or the registry.** Each account keeps its own configuration and pairing. The installer does not send a message or change those files.

<details>
<summary>Alternative: checkout-linked Bash launchers and agent skills</summary>

These older scripts require the checkout to stay in place. They do not persist PATH changes. Use them instead of the bundled installer, or copy the [agent skill](skills/notify-telegram/SKILL.md) separately. The Python package also provides `notify` and `notify-telegram-cli` entry points.

```bash
./scripts/install-notify.sh         # just ~/.local/bin/notify
./scripts/install-codex-skill.sh    # launcher + Codex and ~/.agents skills
./scripts/install-claude-skill.sh   # launcher + Claude skill
```

</details>

### Pair the developer account

1. The developer starts a private conversation with their bot. Configure `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` through the runtime's secret environment. Use the developer's **positive numeric private chat ID**. Environment variables take precedence over the optional local `~/.config/notify-telegram-cli/config.json` ([template](config.example.json)). Never put secrets in this repository, arguments or chat. Keep any existing local config owner-readable only.
2. The existing proxy default is `http://127.0.0.1:10809`. Set `TELEGRAM_PROXY_URL=none` for a direct connection or supply a trusted proxy. No automatic bypass.
3. **Operator only:** check the configured recipient, then run `notify --pair`. It verifies `getMe` and `getChat` and pins the bot, recipient and credential fingerprint. It sends no message. `notify --doctor --json-output` checks configuration, the launcher, skills, reachability and pairing. Check `ready_to_send`, not just `ok`. Reachability is not proof of write permission.
4. Send with `notify --json @report.json` or pipe a JSON object to `notify --json -`. Re-run `--pair` after rotating a token for the same bot. A different bot or recipient requires a different trusted `NOTIFY_INSTALL_CONFIG_DIR` profile.

The local profile is a trust boundary, not a sandbox for arbitrary shell commands. Protect the configuration, environment and journal from untrusted writers. For multiple agents, share **one** private profile on a local filesystem. The profile is not part of the JSON request. Pairing checks chat type and configured identity; only the operator can confirm whose account that is.

## Choose an interface

| Need | Command |
|---|---|
| A finished job | `notify --json '{"state":"succeeded","summary":"All checks passed."}'` |
| Available report fields | `notify --schema` · [report contract](docs/reports.md) |
| Method parameters | `notify --describe sendVideo` · [method reference](docs/methods.md) |
| Full machine-readable registry | `notify --capabilities` |
| One rich Markdown note | `notify --json-output 'Build **passed**'` |
| Raw line or stdin | `notify --plain --json-output -` |
| Offline preflight | `notify --validate --json @report.json` |

Prefer stdin for private payloads. Use `--json-output` for machine receipts on legacy flags; `--json` enables it automatically. [Agent instructions](skills/notify-telegram/SKILL.md) · [setup prompts](prompts/agent-self-setup.md).

### Reports and updates

`state` and `summary` are sufficient for an isolated report. Choose `progress`, `blocked`, `failed`, `succeeded` or `recovered`. Text is literal. Use `locale` (`en`, `ru`, `de`, `es`, `fr`) for template labels. A stable `run` enables deduplication and recovery. Scope it to one attempt. Increase `revision` whenever facts change.

- First progress is silent by default; subsequent progress edits the same message. A state change sends a reply that can notify. Use `silent:true` to suppress sound. Agents decide when a milestone is worth reporting; set `NOTIFY_QUIET_HOURS=22:00-08:00` to force silent delivery during a local-time window, including across midnight.
- The same revision and content reuses the receipt. Changed content at the same revision, stale revisions and progress after a terminal state are refused. A new attempt needs a new key. Runs are scoped by paired profile and topic.
- Add `"attachments":[{"kind":"photo","path":"artifacts/after.png","caption":"Updated layout"},{"kind":"document","path":"artifacts/results.csv"}]`. Photos appear inline by default (up to four); documents, audio and video default to silent replies. Set `inline` per attachment. Use `file_id` or `url` instead of `path` for existing Telegram files or public HTTPS resources.
- `createForumTopic` returns a `message_thread_id` in the first receipt part. Use it as report `topic_id` if the bot has private topics enabled. `editForumTopic` only changes topics created by this profile.

### Typed operations

Use `op:method` for exact Telegram formatting, replies and quotes, button keyboards, polls, widgets, drafts, video notes, voice, albums, reactions, edits, pins and more. Keep the chat ID out of the payload. No arbitrary API calls. The [Bot API](https://core.telegram.org/bots/api) registry supports 23 of 28 `send*` methods, plus lifecycle and topic methods. Business checklists, payments and gifts are gated; join-request Web Apps are unrelated to developer DMs. Some options within supported methods are deliberately restricted. See [coverage and restrictions](docs/methods.md).

```json
{"op":"method","method":"sendVideo","params":{"video":"attach://demo","supports_streaming":true,"caption":"Checkout on mobile"},"files":{"demo":"artifacts/checkout.mp4"}}
```

```json
{"op":"method","method":"editMessageText","params":{"message_id":91,"rich_message":{"markdown":"**Recovered**\n\nCheckout is healthy."}}}
```

An edit, pin or delete needs a registered bot message in this profile. Copy and forward are confined to this private chat. Drafts are temporary, not final delivery. Shared widget data can affect every instance of the same shared widget; only recorded widget IDs are accepted. Do not put sensitive data in a shared widget.

### Receipts and recovery

Exit code `0` means success (including preview or deduplication), `2` means invalid input or setup and `1` means runtime or delivery failure. Inspect `state`, `parts`, `message_ids`, `file_ids`, `warnings` and `deduplicated`. `accepted` means the API accepted the operation, **not** that a person read it. An empty echoed block or missing ID is a warning, not a reason to replay.

| State | What to do |
|---|---|
| `partial` | Inspect the final part. Earlier accepted parts are listed. A keyed report can resume at the failed step. Do not repeat an unkeyed batch. |
| `deferred` | Wait at least `retry_after` seconds. Short confirmed 429s can retry inline (`--retries`, default 2); longer waits return immediately and place the profile on cooldown. |
| `rejected` | Fix the API or input problem. If changing a keyed report, increase the revision. |
| `unknown` | A timeout, server failure or interrupted request may have delivered. Inspect the chat. Automatic replay of that run is blocked. Only after manual reconciliation, start another run if necessary. |

Reports with a `run` save per-part receipts in `delivery.sqlite3` beside the config, including content fingerprints, not the report body or token. This also serializes processes in the same profile. Do not remove the database to retry. One-shot methods and legacy sends do not provide run-level deduplication. Exactly-once delivery cannot be guaranteed after losing a server response.

### Interactive actions

URL and copy buttons need no receiver. For `callback_data`, use a dedicated bot and one trusted updates consumer. `notify --poll-actions` performs **one** nonblocking poll, refuses an active webhook, acknowledges callbacks and returns only registered choices from the paired user and originating message. Registrations expire after one hour; the first accepted choice consumes the message's choices. It never executes a command. Use fresh opaque action IDs and map them to an explicit allowlist. This is not a durable job queue. `getUpdates` changes update subscriptions and offsets; do not share it with other consumers. Reply keyboards and free-form messages need a separate receiver; this command processes callbacks only.

### Files and compatibility

Uploads and file inputs must be regular files under the current working directory. Symlinks, hard links, traversal and common credential paths are rejected. Validate your own artifacts: extension or path checks cannot detect private content. The planner hashes assets and rechecks them at upload. Limits: 10 MB photos, 50 MB other uploads, 100 MB total. PNG/GIF/JPEG dimensions are checked when recognized; thumbnails must be JPEG, below 200 kB and at most 320 px per side. Telegram is authoritative for media validity, remote sizes, formatting and permissions. Diagnostics redact common credential patterns and URL queries; do not rely on redaction to sanitize message bodies.

Legacy flags remain available: `--message-file`, `--quote`, `--photo`, `--file`, `--attach`, `--photo-id`, `--file-id`, `--album` (2–10 photos), `--caption`, `--caption-file`, `--fallback-link`, `--silent`, `--plain`, `--html`, `--markdownv2`. `--quote` reads a file, not a Telegram reply. Legacy metadata is displayed; do not put private fields there. The compatibility Markdown planner uses conservative 16,000-character chunks. Split long formatted blocks explicitly or attach a document. `--disable-web-preview` applies to ordinary text, not to rich reports. Use `notify --help` for flags and `--describe sendMediaGroup` for richer albums.

## Development

```bash
uv run --offline --no-project python -m unittest discover -s tests
```

Tests use synthetic accounts, isolated profiles and scripted responses. They do not require a Telegram bot. Test real client layout separately with a dedicated opt-in chat before relying on a particular Telegram client version.
