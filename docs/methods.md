# Typed Telegram methods (`notify_methods.py`)

A closed registry of Telegram Bot API methods an agent may use in a direct
message with the developer. It is the "explicit exceptions" layer next to the
report interface: the agent names a method and sends native Bot API JSON, the
module checks every field against a schema derived from **Bot API 10.5**
([reference](https://core.telegram.org/bots/api)) and returns one plan step.

It is not an API proxy. A method, field, button type or address that is not in
the registry is an error, never a pass-through. The module is stdlib only and
performs no file access, network access or state changes.

## Interface

```python
import notify_methods

steps = notify_methods.plan_method({
    "version": 2,                      # optional; must be 2 when present
    "op": "method",                    # required
    "method": "sendVideo",             # exact Telegram name
    "params": {"video": "attach://file0", "caption": "Demo", "supports_streaming": True},
    "files": {"file0": "artifacts/demo.mp4"},   # optional: name -> relative path
})
# [{"method": "sendVideo",
#   "payload": {"video": "attach://file0", "caption": "Demo", "supports_streaming": True},
#   "files": {"file0": "artifacts/demo.mp4"}}]

notify_methods.capabilities()          # JSON dict, see below
notify_methods.callback_data(step)     # ['retry:123', ...] for the receiver
```

* `plan_method(data) -> list[dict]` always returns **one** step:
  `{"method": TelegramName, "payload": native JSON, "files": {name: path}}`.
  `payload` is ready to send (nested objects stay JSON; the sender serializes
  them for multipart). `files` lists only the uploads that `payload` references.
* It raises `ValueError` for invalid types, unknown or forbidden fields,
  unsupported ops, versions, gated or excluded methods, unsafe addresses and
  inconsistent file references. The message starts with the path
  (`params.reply_markup.inline_keyboard[0][1].url: …`) and suggests a near
  match for typos. No other exception type escapes (the test-suite fuzzes this).
* Input is never modified; output is a detached copy.
* Requests larger than 1 MiB, nested deeper than 100 levels, with `null`,
  NUL characters, non-finite numbers or non-JSON values are refused.

### Delivery layer responsibilities

| Duty | Notes |
|---|---|
| Inject `chat_id` | The pinned private chat. The request can never carry `chat_id`, `from_chat_id`, `business_connection_id` or any other address; the key is refused at any depth. |
| Inject `from_chat_id` | Only for `forwardMessage(s)` / `copyMessage(s)` (`inject` in `capabilities()`), always the same pinned chat. |
| DM check | Verify the pinned chat is the developer's private chat before any call. |
| Files | Resolve each `files` path inside the workspace, reject symlinks and non-regular files, enforce type and byte limits (photo 10 MB upload / 5 MB URL, others 50 MB; `thumbnail` < 200 kB JPEG), stream the multipart body, never guess a path from a `file_id`. The module only checks the *shape* of paths and rejects obviously sensitive names (`.env*`, `.git`, `.ssh`, `*.pem`, …). |
| Message ownership | Use `message_id_fields` / `message_ids_fields` and `message_scope` from `capabilities()` (below). |
| Callback receiver | Needed for `callback_data` buttons; see [Buttons](#buttons-and-callbacks). |
| State, HTTP, retries, receipts, credentials | Not in this module. Record every returned `message_id` and `file_id`. |

### `capabilities()`

JSON-serializable and detached from internal state (safe to mutate).

| Key | Content |
|---|---|
| `schema_version`, `api_version` | `2`, `"10.5"` |
| `request`, `step` | Shapes of input and output |
| `sender_duties` | The list above in one line each |
| `methods` | Per supported method: `family`, `doc` link, `response`, `chat_scoped`, `inject`, `required`, `one_of`, `fields` (types and limits; shared objects are `$ref`s into `definitions`), `upload_fields`, `message_id_fields`, `message_ids_fields`, `message_scope`, `notes` |
| `definitions` | Shared object schemas (InputMedia variants, buttons, reply parameters, rich blocks, …) |
| `gated` | Recognised but not plannable: `{reason, needs}` |
| `excluded` | Deliberately never plannable: reason |
| `forbidden_fields` | Keys refused anywhere, with the reason |
| `send_method_coverage` | All 28 `send*` methods of Bot API 10.5 → `supported` / `gated` / `excluded` |
| `limits` | Numeric limits enforced here |

`message_scope`:

* `bot_message` — the id must be a message this bot sent in the pinned chat
  (edits, `stopPoll`, delete, pin/unpin, widget data).
* `chat_message` — any message in the pinned chat may be named (reactions,
  forward/copy of earlier messages). The sender decides whether to restrict it.
* `none` — no message id.

## Uploads and file references

A media field accepts exactly three forms:

| Form | Example | Notes |
|---|---|---|
| Telegram file id | `"AgACAgIAAxkB…"` | 8–256 characters of `A-Za-z0-9_-`. A value equal to a declared path or its file name is refused as ambiguous. |
| Public URL | `"https://example.com/a.png"` | `http(s)` only; no credentials; no localhost, private or single-label hosts. |
| Upload | `"attach://file0"` | Must be declared in `files` and used **exactly once**. |

Everything else (a bare `"artifacts/a.png"`, `file://`, `..`) is an error that
tells the agent to declare the path under `files`. Rules enforced here:

* every `attach://name` has a `files` entry, every `files` entry is referenced;
* names are `A-Za-z0-9_`, at most 64 characters, at most 50 files;
* paths are relative, normalised (no `..`, `.`, `//`, `\`, `~`, drive letters,
  URLs or control characters) and free of sensitive names;
* `thumbnail` is upload-only (Telegram cannot reuse thumbnails);
* drafts (`sendRichMessageDraft`) accept `file_id` only, as documented;
* `editMessageMedia` may upload (not for inline messages, which are unsupported).

## Supported methods

Each row lists the required fields; every method also accepts
`message_thread_id`, `disable_notification`, `protect_content`,
`message_effect_id`, `reply_parameters` and `reply_markup` unless noted.
Call `capabilities()` for the complete field list.

### Text and rich reports

| Method | Required | Notes |
|---|---|---|
| `sendMessage` | `text` | ≤ 4096 characters after parsing; `parse_mode` **or** `entities`; `link_preview_options`. |
| `sendRichMessage` | `rich_message` | See [Rich messages](#rich-messages). No `link_preview_options` (not documented for this method). |

### Single media

| Method | Required | Extra fields |
|---|---|---|
| `sendPhoto` | `photo` | `caption`, `show_caption_above_media`, `has_spoiler` |
| `sendLivePhoto` | `live_photo`, `photo` | as photo |
| `sendVideo` | `video` | `duration`, `width`, `height`, `thumbnail`, `cover`, `start_timestamp`, `supports_streaming`, caption fields, `has_spoiler` |
| `sendAnimation` | `animation` | `duration`, `width`, `height`, `thumbnail`, caption fields, `has_spoiler` |
| `sendAudio` | `audio` | `duration`, `performer`, `title`, `thumbnail`, caption |
| `sendVoice` | `voice` | `duration`, caption |
| `sendDocument` | `document` | `thumbnail`, `disable_content_type_detection`, caption |
| `sendVideoNote` | `video_note` | `duration`, `length`, `thumbnail` (no caption) |
| `sendSticker` | `sticker` | `emoji` |
| `sendMediaGroup` | `media` (2–10) | Items are `InputMedia` objects with their own captions. `photo`, `video`, `live_photo` mix; `document` and `audio` albums must be uniform. No `reply_markup` (not documented). |

Captions are ≤ 1024 characters after parsing. The module counts raw
characters: exact when no `parse_mode` is set, and capped at twice the limit
when markup is used, so a markup-heavy string is not rejected early but a
clearly oversized one is. Telegram makes the final count.
Photo dimensions/ratio and byte sizes are for the sender to verify.

### Feedback and drafts

| Method | Required | Notes |
|---|---|---|
| `sendChatAction` | `action` | `typing`, `upload_photo`, … ≤ 5 s. |
| `sendMessageDraft` | `draft_id` (≠ 0) | `text` (empty shows "Thinking…"). Temporary 30 s preview; a persisted send is still required. |
| `sendRichMessageDraft` | `draft_id`, `rich_message` | `file_id` media only; `thinking` blocks allowed. |

`can_stop` / `keep_on_stop` are refused: they need an update receiver for
`stopped_message_generation`.

### Decisions and interactive content

| Method | Required | Notes |
|---|---|---|
| `sendPoll` | `question`, `options` | 1–12 options (≤ 100 characters), quiz needs `correct_option_ids` (strictly increasing, in range), explanation ≤ 200 characters and ≤ 2 line feeds, `open_period` xor `close_date`, `allow_adding_options` needs `is_anonymous: false` and a regular poll, media via `attach://`. Polls are not authorization. |
| `sendWidget` | `html`, `caption` | ≤ 32768 bytes and ≤ 4096 bytes zlib-compressed (checked here). Private chats only. **`caption` is mandatory** as the plain-text equivalent. HTML with frames, forms, external resources or network calls is refused; `allow_queries` is refused (needs a widget-query receiver). |
| `sendSharedWidget` | `widget_id` | The id must come from a shared widget this bot created (`sendWidget` with `is_shared`); the sender confirms that from its receipts. |
| `sendLocation` | `latitude`, `longitude` | Live: `live_period` 60–86400 or 2147483647; `heading` / `proximity_alert_radius` only for live locations. |
| `sendVenue` | `latitude`, `longitude`, `title`, `address` | |
| `sendContact` | `phone_number`, `first_name` | Personal data; send only on explicit instruction. |
| `sendDice` | – | `emoji` from the six supported dice. |
| `sendGame` | `game_short_name` | Needs a BotFather game; no `reply_markup` (the Play button is added automatically). |

### Private project topics

In a private bot chat with topic mode enabled, `createForumTopic` accepts `name` and optional `icon_color` or `icon_custom_emoji_id`. Use the returned `parts[0].message_thread_id` as `topic_id` on reports. `editForumTopic` renames a topic created in this profile. It requires `message_thread_id` and at least one changed field (`name` or `icon_custom_emoji_id`). Deleting a whole topic is intentionally not exposed.

### Lifecycle

All take `message_id` (integer ≥ 1) or `message_ids`. `inline_message_id` is
refused: inline messages belong to other chats.

| Method | Required | Notes |
|---|---|---|
| `editMessageText` | `message_id`, `text` **or** `rich_message` | Rich status messages are updated with `rich_message`. An edit does not notify. |
| `editMessageCaption` | `message_id` | Omit `caption` to remove it. |
| `editMessageMedia` | `message_id`, `media` | photo, video, animation, audio, document or live_photo. |
| `editMessageLiveLocation`, `stopMessageLiveLocation` | `message_id` (+ coordinates) | |
| `editMessageReplyMarkup` | `message_id` | Omit `reply_markup` to remove the keyboard. Only inline keyboards when editing. |
| `editMessageWidgetData`, `editSharedWidgetData` | `message_id` / `widget_id` | `editSharedWidgetData` is not chat-scoped (`inject: []`): the sender must own `widget_id`. |
| `stopPoll` | `message_id` | |
| `setMessageReaction` | `message_id` | One reaction (`emoji` or `custom_emoji`); `[]` clears; paid reactions refused. |
| `deleteMessage`, `deleteMessages` | `message_id` / `message_ids` (1–100, unique) | Telegram deletes only messages younger than 48 h. |
| `pinChatMessage`, `unpinChatMessage` | `message_id` | `unpinChatMessage` requires `message_id` (Telegram would otherwise unpin the latest pin, which cannot be checked for ownership). |
| `forwardMessage`, `forwardMessages`, `copyMessage`, `copyMessages` | `message_id` / `message_ids` (strictly increasing) | The sender adds `from_chat_id`. Copy supports `caption`, `parse_mode`, `caption_entities`, `show_caption_above_media`, `reply_markup`, `remove_caption`. |

## Rich messages

`rich_message` is an `InputRichMessage` with **exactly one** of `markdown`,
`html`, `blocks`, plus optional `media`, `is_rtl`, `skip_entity_detection`.

* Limits: 32768 characters (markup source and block text, formula source and
  custom-emoji alternative text included), 500 blocks including nested ones,
  depth 16, 50 media. These are the Bot API 10.5 server limits; the 4096 and
  1024 limits above apply to plain text and captions, not to rich content.
* Declared media: reference `tg://photo?id=chart`, `tg://video?id=…`,
  `tg://audio?id=…` or `tg://document?id=…` in `markdown`/`html` and list the
  same ids in `media: [{"id": "chart", "media": {"type": "photo", "media": "attach://file0"}}]`.
  A referenced id without a `media` entry, an unused entry or a duplicate id is
  an error. With `blocks`, media sit inside the block (`{"type": "photo", "photo": {...}}`)
  and `media` must be absent. Markdown image captions use the optional quoted
  title: `![alt](tg://photo?id=chart "Caption")`.
* Blocks: `paragraph`, `heading`, `pre`, `footer`, `divider`,
  `mathematical_expression`, `anchor`, `list`, `blockquote`,
  `expandable_blockquote`, `pullquote`, `collage`, `slideshow`, `table`,
  `details`, `map`, `buttons`, `animation`, `audio`, `document`, `photo`,
  `video`, `voice_note`, and `thinking` (drafts only). Rich text may be a
  string, an array, or typed objects (`bold`, `url`, `date_time`, …; `text_mention`
  is refused). Task lists are `list` items with `has_checkbox` / `is_checked`.
* The module does not parse your Markdown or HTML; Telegram does.

## Buttons and callbacks

`reply_markup` is one of:

| Form | Allowed content |
|---|---|
| `{"inline_keyboard": [[…]]}` | Buttons with `text` plus **exactly one** of `url` (`http`, `https`, selected `tg://` links), `callback_data` (1–64 bytes), `copy_text` (≤ 256 characters) or `disabled`; optional `style`, `icon_custom_emoji_id`. ≤ 8 per row, ≤ 100 total. |
| `{"keyboard": [[…]]}` | Plain text buttons (strings or `{text, style}`), `resize_keyboard`, `one_time_keyboard`, `is_persistent`, `input_field_placeholder`, `selective`. |
| `{"remove_keyboard": true}` | |
| `{"force_reply": true}` | `input_field_placeholder`, `selective`. |

Refused anywhere: `web_app`, `login_url`, `pay`, `callback_game`, all
`switch_inline_query*`, and reply-keyboard requests (`request_contact`,
`request_location`, `request_users`, `request_chat`, `request_managed_bot`,
`request_poll`).

URL and `copy_text` buttons need no listener. `callback_data` buttons, reply
keyboards and `force_reply` only work if the sender runs a receiver: one owner
of Telegram updates (webhook or polling), an immediate `answerCallbackQuery`,
check of the pressing user and originating message, expiring single-use action
ids, and a predefined action table. `notify_methods.callback_data(step)` lists
the values in a step so the sender can register them before sending. Do not
show a callback button when no receiver is running.
`answerCallbackQuery` itself is *gated*: the receiver calls it, not the agent.

## Coverage of Bot API 10.5 `send*` methods

| Status | Methods |
|---|---|
| Supported (23) | `sendMessage`, `sendRichMessage`, `sendPhoto`, `sendLivePhoto`, `sendAudio`, `sendDocument`, `sendVideo`, `sendAnimation`, `sendVoice`, `sendVideoNote`, `sendSticker`, `sendMediaGroup`, `sendWidget`, `sendSharedWidget`, `sendLocation`, `sendVenue`, `sendContact`, `sendPoll`, `sendDice`, `sendGame`, `sendChatAction`, `sendMessageDraft`, `sendRichMessageDraft` |
| Gated | `sendChecklist` (business account; use rich task lists), `sendPaidMedia`, `sendInvoice`, `sendGift` (Stars/commerce policy) |
| Excluded | `sendChatJoinRequestWebApp` (join-request flow) |

(`capabilities()["send_method_coverage"]` is the authoritative list; a test
checks that all 28 are classified exactly once.)

Other gated methods: `answerCallbackQuery`, `editMessageChecklist`,
`approveSuggestedPost`, `declineSuggestedPost`, `editEphemeralMessageText`,
`editEphemeralMessageMedia`, `editEphemeralMessageCaption`,
`editEphemeralMessageReplyMarkup`, `deleteEphemeralMessage`. Excluded: `unpinAllChatMessages` (would clear
pins the bot did not create), `deleteMessageReaction`, `deleteAllMessageReactions`
(group moderation), `answerWidgetQuery`.

## Refused options

| Option | Why |
|---|---|
| `chat_id`, `from_chat_id`, `reply_parameters.chat_id`, `user_id`, `actor_chat_id`, `inline_message_id` | The target is fixed by the sender; no other chat or user can be addressed or replied across. |
| `business_connection_id`, `direct_messages_topic_id`, `suggested_post_parameters` | Business accounts and channel direct messages. |
| `ephemeral_message_parameters`, `ephemeral_message_id`, `receiver_user_id` | Ephemeral messages address other users. |
| `allow_paid_broadcast`, `star_count`, `prices`, `provider_token`, `pay` | Spends Stars / commerce. |
| URLs with `user:pass@`, `javascript:`, `file:`, `data:`, local hosts for media | Credential leaks and unfetchable or dangerous targets. |

`message_thread_id` is accepted as a positive integer; it only works in a
private chat with topic mode enabled, which the sender knows.

## Limitations

* **Schema, not oracle.** Server-side rules (file type and size, photo ratio,
  48-hour delete window, quote exact-match, effect availability, whether an id
  exists) are Telegram's. The limits enforced here are those stated in the
  reference, counted in Unicode characters rather than UTF-16 units.
* **Reply quotes.** `quote_rich_texts` is not supported; use `quote`.
* **Entities.** `text_mention` is refused. Offsets are not validated against the
  text.
* **Emoji sets.** Reaction emoji and message-effect ids are not checked against
  Telegram's current lists.
* **Widgets.** The HTML scan is a conservative pattern check, not a sandbox.
* **No automatic fallback.** Each request maps to exactly one API call; there is
  no retry, splitting or substitution here.
* **Inline mode, stickers sets, payments, passport, bot administration,
  chat administration, business and gifts** are out of
  scope.

## Keeping up with the API

The registry was derived from the official reference (retrieved 30 December
2026, Bot API 10.5). When Telegram publishes a new version, diff method and
object field tables against `capabilities()["methods"]`, add fixtures to
`tests/test_methods.py` (`FIXTURES` must cover every supported method), and
update `API_VERSION` in `notify_methods.py` and this page.

## Tests

```bash
uv run --offline --no-project python -m unittest discover -s tests -p test_methods.py
```

The tests make no network requests and read nothing but this page; one test
asserts that planning performs no `open`, `stat` or socket call.
