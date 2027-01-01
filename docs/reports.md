# Structured reports (`notify_reports.py`)

A pure-stdlib renderer. It turns run facts into a **send plan**. It does no I/O,
touches no network, knows no chat id and imports no other module of this project.
The delivery layer owns path and access checks, state, receipts, chat pinning,
retries, HTTP and the CLI.

```python
from notify_reports import plan_report, report_schema, report_identity

steps = plan_report(data)                      # list[dict]; ValueError on any invalid input
steps = plan_report(data, inline_media=False)  # re-plan: every attachment becomes a follow-up
schema = report_schema()                       # JSON Schema, draft 2020-12
ident = report_identity(data)                  # {"run", "revision", "state", "silent", "topic_id", "protect_content", "locale"}
```

## Input (report v2)

Unknown keys are rejected at every level. Required: `state`, `summary`.

| Field | Type | Notes |
|---|---|---|
| `version` | `2` | optional |
| `op` | `"report"` | optional |
| `state` | `progress` `succeeded` `failed` `blocked` `recovered` | one symbol plus a word, never colour alone |
| `summary` | string ≤ 500 | what happened; first thing after the header |
| `project`, `title` | string ≤ 80 / ≤ 120 | header: `project · title`, else the state label |
| `evidence` | ≤ 10 strings ≤ 300 | first 3 shown as bullets, the rest collapsed |
| `decision` | string ≤ 400 | `Decision: …` |
| `metrics` | object, ≤ 30 scalars | string / number / boolean. ≤ 3 inline, more are collapsed |
| `links` | ≤ 5 × `{label ≤ 64, url}` | native URL buttons, one per row. `http(s)` only, no credentials, no localhost |
| `details` | string, `{title,text}` or an array of them (≤ 5 sections, ≤ 6000 each, 12000 total) | one collapsed block, text in a code fence |
| `attachments` | ≤ 10 × `{kind, path｜url｜file_id, caption?, inline?}` | see below |
| `run` | string `[A-Za-z0-9][A-Za-z0-9._:/@+=-]*` (≤ 200), or `{id｜key, revision?}` | stable run key |
| `revision` | integer 1…2³¹−1 | needs `run`; **defaults to 1** when absent; if given twice the values must match |
| `locale` | `en` `ru` `de` `es` `fr` | default `en`; a region suffix (`ru_RU`, `de-DE`) is tolerated |
| `silent` | bool | default `true` for `progress`, else `false` |
| `topic_id` | integer ≥ 1 | becomes `message_thread_id` on every step |
| `protect_content` | bool | applied to every step |

Text fields are single-line (whitespace collapses; control characters, lone
surrogates and bidi overrides U+202A–202E are rejected). Only `details` may span lines.
Everything is treated as **literal text**: Markdown punctuation is backslash-escaped,
detail text sits in a code fence that is longer than any backtick run inside it,
captions are plain text (no `parse_mode`).

### Attachments

Exactly one of `path`, `url`, `file_id`; these are never guessed from each other.

* `path`: relative POSIX path only (no `..`, absolute, `~`, drive letters, backslashes, URLs, directories).
  The renderer checks syntax only; **the caller must resolve, bound and read it**.
* `url`: `https://` only. `file_id`: Telegram id characters only (`A-Za-z0-9_-`, 8–256), so a file name such as `report.pdf` is rejected rather than uploaded.
* `kind`: `photo` `video` `audio` `document`. `caption` ≤ 1024.
* Default placement: the first 4 photos are **inline** evidence in the summary; everything else is a follow-up step. `inline: true/false` overrides.

## Output

A list of steps. Each step is

```json
{"method": "sendRichMessage",
 "payload": {"…": "Bot API fields without chat_id"},
 "files": {"file0": "relative/path"},
 "fallback_text": "plain summary",
 "reply_to_first": true}
```

* **Step 0** is always `sendRichMessage`: `rich_message.markdown`, plus `rich_message.media`
  when photos/video/audio/documents are inline, and `reply_markup.inline_keyboard` (URL buttons)
  when there are links. `disable_notification` follows `silent`.
* **Follow-up steps** (`sendPhoto`, `sendVideo`, `sendAudio`, `sendDocument`) carry
  `reply_to_first: true` (the caller supplies `reply_parameters` once the summary's message id is known),
  `disable_notification: true`, plain caption, optional `protect_content` / `message_thread_id`.
  The summary is always first, so a failed file never loses it.
* `files` exists only when something is uploaded; keys are `file0…` per step and the payload
  refers to them as `attach://file0`. URLs and file ids go straight into the payload.
* `fallback_text` is literal text (≤ 4096) for a plain `sendMessage` when rich messages are
  unavailable: state, heading, summary, all evidence, decision, metrics, link labels with URLs
  (buttons would be lost), attachment labels. Details are intentionally left out. A file step's
  fallback is a one-line `Attachment: caption/file name`.
* No `chat_id`, no `reply_parameters`, no `parse_mode` on rich steps.

### Example screen (phone)

```
⛔ Checkout · deploy #123

Blocked. Deploy paused. Production unchanged.

- Two payment tests failed.
- Previous version still serving traffic.

Decision: Retry the failed tests or leave paused?

[inline photo, caption "Failing assertions"]
▸ Details (collapsed)
[ Open logs ]   ← URL button
```

## Delivery behavior

On an unsupported rich method or rejected inline media, the CLI can issue a plain summary and silent attachment replies. A timeout is not a rejection: inspect the chat rather than repeating a potentially accepted send. For a known partial result with a run key, repeat the same revision after the indicated delay to resume the remaining parts.

Declared media use [InputRichMessageMedia](https://core.telegram.org/bots/api#inputrichmessagemedia): `{"id":"m0","media":{"type":"photo","media":"attach://file0"}}`. The Markdown uses Telegram's [rich syntax](https://core.telegram.org/bots/api#rich-markdown-style). Preview checks the request, not rendering in a live client.

* The renderer cannot check files, sizes, photo dimensions, server version or recipient;
  that is the delivery layer's job. Rendered Markdown above 32 768 characters (only reachable with
  near-maximum inputs full of escaped punctuation) raises `ValueError`. Prefer a document for long logs.
* `report_schema()` is stricter than the parser in two places: `locale` is the plain enum
  (no region suffix), and whitespace-only strings are not described by `minLength`.
  The parser is authoritative; the schema has no executable validator here.
* Local link checks are syntactic. Telegram may still refuse a URL.
* Bot-API acceptance is not proof the person read the report; the plan makes no such claim.
* Revisions, dedupe and "do not notify for stale progress" are the state layer's job; `report_identity`
  only exposes the key, revision and default `silent`.

Tests: `uv run --offline --no-project python -m unittest discover -s tests -p test_reports.py`
