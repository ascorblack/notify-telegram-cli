"""Typed Telegram Bot API method registry for agent direct messages.

Stdlib only, no I/O, no network.  The module turns one closed, versioned
request describing a Telegram method into a single plan step the delivery
layer can execute::

    plan_method({"version": 2, "op": "method", "method": "sendVideo",
                 "params": {"video": "attach://file0", "caption": "Demo"},
                 "files": {"file0": "artifacts/demo.mp4"}})
    -> [{"method": "sendVideo",
         "payload": {"video": "attach://file0", "caption": "Demo"},
         "files": {"file0": "artifacts/demo.mp4"}}]

The caller (not this module) injects ``chat_id`` (and ``from_chat_id`` for
copy/forward), checks that the chat is the pinned private chat, resolves and
limits the files, checks message ownership through the id fields reported by
``capabilities()``, owns the callback receiver, state, HTTP and credentials.

Everything is validated against a closed schema derived from Bot API 10.5.
Unknown fields, wrong types, other-chat addresses, paid/commerce/business
options and inconsistent file references raise ``ValueError`` with a message
naming the offending path.  Reference: https://core.telegram.org/bots/api
"""

from __future__ import annotations

import difflib
import ipaddress
import json
import math
import re
import threading
import zlib
from typing import Any
from urllib.parse import urlsplit

API_VERSION = "10.5"
SCHEMA_VERSION = 2

MAX_REQUEST_BYTES = 1 << 20
MAX_JSON_DEPTH = 100
MAX_FILES = 50

# --------------------------------------------------------------------------
# Policy tables
# --------------------------------------------------------------------------

# Keys that are refused anywhere inside a request, at any nesting level.
FORBIDDEN_FIELDS: dict[str, str] = {
    "chat_id": "the target chat is injected by the sender and can never be chosen by the request",
    "from_chat_id": "the source chat is injected by the sender (always the pinned chat)",
    "business_connection_id": "business-account delivery is not supported for agent DMs",
    "direct_messages_topic_id": "channel direct-message topics are not supported",
    "ephemeral_message_parameters": "ephemeral messages can address other users and are not supported",
    "ephemeral_message_id": "ephemeral messages are not supported",
    "receiver_user_id": "ephemeral messages are not supported",
    "suggested_post_parameters": "suggested posts are channel direct-message features",
    "allow_paid_broadcast": "paid broadcasts spend Telegram Stars",
    "inline_message_id": "inline messages belong to other chats; address a message with message_id",
    "user_id": "addressing a user id is not supported; the chat is fixed",
    "actor_chat_id": "addressing other chats is not supported",
    "can_stop": "stop buttons need an update receiver for stopped_message_generation",
    "keep_on_stop": "stop buttons need an update receiver for stopped_message_generation",
    "pay": "payment buttons are commerce and are not supported",
    "callback_game": "game buttons are not supported; sendGame adds its own Play button",
    "login_url": "login buttons share the developer's identity with a website",
    "web_app": "Web App buttons run arbitrary pages with the developer's identity",
    "switch_inline_query": "inline-switch buttons push the developer into other chats",
    "switch_inline_query_current_chat": "inline-switch buttons need inline mode",
    "switch_inline_query_chosen_chat": "inline-switch buttons push the developer into other chats",
    "request_users": "reply-keyboard requests collect personal data or chats",
    "request_chat": "reply-keyboard requests collect personal data or chats",
    "request_managed_bot": "reply-keyboard requests are not supported",
    "request_contact": "reply-keyboard requests collect personal data",
    "request_location": "reply-keyboard requests collect personal data",
    "request_poll": "reply-keyboard requests are not supported",
    "prices": "invoices and paid media are commerce and are not supported",
    "star_count": "paid media is commerce and is not supported",
    "provider_token": "invoices are commerce and are not supported",
}

# Files that must never be uploaded from a request (path components).
_SENSITIVE_NAMES = {
    ".git",
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
    ".docker",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".pgpass",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "credentials",
    "credentials.json",
    "shadow",
    "passwd",
}
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx", ".keystore")

_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,256}$")
_ATTACH_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_RICH_MEDIA_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_RICH_REF_RE = re.compile(r"tg://(photo|video|audio|document)\?id=([A-Za-z0-9_-]+)")
_ATTACH_PREFIX = "attach://"

PARSE_MODES = ("MarkdownV2", "HTML", "Markdown")
_TG_HOSTS = {"user", "resolve", "privatepost", "msg_url", "openmessage", "addstickers", "addemoji"}
_CHAT_ACTIONS = (
    "typing",
    "upload_photo",
    "record_video",
    "upload_video",
    "record_voice",
    "upload_voice",
    "upload_document",
    "choose_sticker",
    "find_location",
    "record_video_note",
    "upload_video_note",
)
_DICE = ("\U0001f3b2", "\U0001f3af", "\U0001f3c0", "\u26bd", "\U0001f3b3", "\U0001f3b0")
_ENTITY_TYPES = (
    "mention",
    "hashtag",
    "cashtag",
    "bot_command",
    "url",
    "email",
    "phone_number",
    "bank_card_number",
    "bold",
    "italic",
    "underline",
    "strikethrough",
    "spoiler",
    "blockquote",
    "expandable_blockquote",
    "code",
    "pre",
    "text_link",
    "custom_emoji",
    "date_time",
)


def _err(path: str, msg: str) -> "ValueError":
    return ValueError(f"{path}: {msg}")


# --------------------------------------------------------------------------
# Validation context and primitive validators
# --------------------------------------------------------------------------


class _Ctx:
    """Mutable state for one validation run."""

    def __init__(self, method: str, files: dict[str, str]):
        self.method = method
        self.files = files
        self.used: dict[str, str] = {}
        self.media_mode = "full"  # "full" or "file_id" (no uploads, no URLs)
        self.blocks = 0
        self.block_depth = 0
        self.text_depth = 0
        self.text_chars = 0


class V:
    """Base validator: ``check`` returns a validated deep copy."""

    def check(self, v: Any, c: _Ctx, p: str) -> Any:  # pragma: no cover
        raise NotImplementedError

    def describe(self) -> Any:  # pragma: no cover
        raise NotImplementedError


class Str(V):
    def __init__(
        self,
        min=0,
        max=None,
        max_bytes=None,
        pattern=None,
        enum=None,
        nonblank=False,
        max_lf=None,
        label=None,
    ):
        self.min, self.max, self.max_bytes = min, max, max_bytes
        self.pattern = re.compile(pattern) if pattern else None
        self.enum, self.nonblank, self.max_lf, self.label = enum, nonblank, max_lf, label

    def check(self, v, c, p):
        if not isinstance(v, str):
            raise _err(p, f"must be a string, got {_tname(v)}")
        if self.enum is not None and v not in self.enum:
            raise _err(p, f"must be one of {list(self.enum)}, got {v!r}")
        if len(v) < self.min:
            raise _err(p, f"must have at least {self.min} character(s)")
        if self.max is not None and len(v) > self.max:
            raise _err(p, f"is {len(v)} characters; the limit is {self.max}")
        if self.max_bytes is not None and len(v.encode("utf-8")) > self.max_bytes:
            raise _err(p, f"is {len(v.encode('utf-8'))} bytes; the limit is {self.max_bytes}")
        if self.nonblank and not v.strip():
            raise _err(p, "must not be empty or whitespace only")
        if self.max_lf is not None and v.count("\n") > self.max_lf:
            raise _err(p, f"may contain at most {self.max_lf} line feeds")
        if self.pattern and not self.pattern.fullmatch(v):
            raise _err(p, self.label or f"does not match {self.pattern.pattern}")
        return v

    def describe(self):
        d: dict[str, Any] = {"type": "string"}
        if self.enum is not None:
            d["enum"] = list(self.enum)
        if self.min:
            d["min_chars"] = self.min
        if self.max is not None:
            d["max_chars"] = self.max
        if self.max_bytes is not None:
            d["max_bytes"] = self.max_bytes
        if self.pattern:
            d["pattern"] = self.pattern.pattern
        return d


class Int(V):
    def __init__(self, min=None, max=None, nonzero=False):
        self.min, self.max, self.nonzero = min, max, nonzero

    def check(self, v, c, p):
        if isinstance(v, bool) or not isinstance(v, int):
            raise _err(p, f"must be an integer, got {_tname(v)}")
        if self.min is not None and v < self.min:
            raise _err(p, f"must be >= {self.min}")
        if self.max is not None and v > self.max:
            raise _err(p, f"must be <= {self.max}")
        if self.nonzero and v == 0:
            raise _err(p, "must be non-zero")
        return v

    def describe(self):
        d: dict[str, Any] = {"type": "integer"}
        if self.min is not None:
            d["min"] = self.min
        if self.max is not None:
            d["max"] = self.max
        return d


class Num(V):
    def __init__(self, min=None, max=None):
        self.min, self.max = min, max

    def check(self, v, c, p):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise _err(p, f"must be a number, got {_tname(v)}")
        if isinstance(v, float) and not math.isfinite(v):
            raise _err(p, "must be finite")
        if self.min is not None and v < self.min:
            raise _err(p, f"must be >= {self.min}")
        if self.max is not None and v > self.max:
            raise _err(p, f"must be <= {self.max}")
        return v

    def describe(self):
        d: dict[str, Any] = {"type": "number"}
        if self.min is not None:
            d["min"] = self.min
        if self.max is not None:
            d["max"] = self.max
        return d


class Bool(V):
    def check(self, v, c, p):
        if not isinstance(v, bool):
            raise _err(p, f"must be true or false, got {_tname(v)}")
        return v

    def describe(self):
        return {"type": "boolean"}


class TrueOnly(Bool):
    def check(self, v, c, p):
        super().check(v, c, p)
        if v is not True:
            raise _err(p, "must be true (omit the field instead of passing false)")
        return v


class Const(V):
    def __init__(self, value):
        self.value = value

    def check(self, v, c, p):
        if v != self.value or isinstance(v, bool) != isinstance(self.value, bool):
            raise _err(p, f"must be {self.value!r}")
        return v

    def describe(self):
        return {"const": self.value}


class Arr(V):
    def __init__(self, item: V, min=0, max=None, unique=False):
        self.item, self.min, self.max, self.unique = item, min, max, unique

    def check(self, v, c, p):
        if not isinstance(v, list):
            raise _err(p, f"must be an array, got {_tname(v)}")
        if len(v) < self.min:
            raise _err(p, f"needs at least {self.min} item(s), got {len(v)}")
        if self.max is not None and len(v) > self.max:
            raise _err(p, f"allows at most {self.max} item(s), got {len(v)}")
        out = [self.item.check(x, c, f"{p}[{i}]") for i, x in enumerate(v)]
        if self.unique and len({json.dumps(x, sort_keys=True) for x in out}) != len(out):
            raise _err(p, "must not contain duplicates")
        return out

    def describe(self):
        d: dict[str, Any] = {"type": "array", "items": self.item.describe()}
        if self.min:
            d["min_items"] = self.min
        if self.max is not None:
            d["max_items"] = self.max
        return d


class Obj(V):
    def __init__(
        self, fields: dict[str, V], required=(), one_of=(), at_most_one=(), post=None, name="object"
    ):
        self.fields, self.required = fields, tuple(required)
        self.one_of = tuple(tuple(g) for g in one_of)
        self.at_most_one = tuple(tuple(g) for g in at_most_one)
        self.post, self.name = post, name

    def check(self, v, c, p):
        if not isinstance(v, dict):
            raise _err(p, f"must be an object, got {_tname(v)}")
        for k in v:
            if k in FORBIDDEN_FIELDS:
                raise _err(f"{p}.{k}", f"field not allowed: {FORBIDDEN_FIELDS[k]}")
            if k not in self.fields:
                hint = difflib.get_close_matches(k, list(self.fields), n=1)
                extra = f" (did you mean '{hint[0]}'?)" if hint else ""
                raise _err(f"{p}.{k}", f"unknown field{extra}; allowed: {sorted(self.fields)}")
        for k in self.required:
            if k not in v:
                raise _err(f"{p}.{k}", "required field is missing")
        for g in self.one_of:
            n = sum(1 for k in g if k in v)
            if n != 1:
                raise _err(p, f"exactly one of {list(g)} is required (got {n})")
        for g in self.at_most_one:
            if sum(1 for k in g if k in v) > 1:
                raise _err(p, f"at most one of {list(g)} may be given")
        out = {k: self.fields[k].check(x, c, f"{p}.{k}") for k, x in v.items()}
        if self.post:
            self.post(out, c, p)
        return out

    def describe(self):
        return self.describe_full() if self.name == "object" else _define(self.name, self.describe_full)

    def describe_full(self):
        d: dict[str, Any] = {
            "type": "object",
            "fields": {k: f.describe() for k, f in self.fields.items()},
        }
        if self.required:
            d["required"] = list(self.required)
        if self.one_of:
            d["one_of"] = [list(g) for g in self.one_of]
        return d


class Union(V):
    """Object variants chosen by a ``type`` discriminator."""

    def __init__(self, variants: dict[str, V], key="type", label="object"):
        self.variants, self.key, self.label = variants, key, label

    def check(self, v, c, p):
        if not isinstance(v, dict):
            raise _err(p, f"must be an object, got {_tname(v)}")
        t = v.get(self.key)
        if not isinstance(t, str):
            raise _err(f"{p}.{self.key}", f"required; one of {sorted(self.variants)}")
        if t not in self.variants:
            hint = difflib.get_close_matches(t, list(self.variants), n=1)
            extra = f" (did you mean '{hint[0]}'?)" if hint else ""
            raise _err(
                f"{p}.{self.key}",
                f"unsupported {self.label} type {t!r}{extra}; allowed: {sorted(self.variants)}",
            )
        return self.variants[t].check(v, c, p)

    def describe(self):
        return {
            "type": "union",
            "discriminator": self.key,
            "variants": {k: x.describe() for k, x in self.variants.items()},
        }


_DEFS: dict[str, Any] = {}
_DEFS_LOCK = threading.Lock()


def _define(name: str, build) -> dict[str, str]:
    """Register a shared definition once and return a reference to it."""
    if name not in _DEFS:
        _DEFS[name] = {}  # guards against recursion
        _DEFS[name] = build()
    return {"$ref": f"#/definitions/{name}"}


def _tname(v: Any) -> str:
    return "null" if v is None else type(v).__name__


# --------------------------------------------------------------------------
# URLs, file references
# --------------------------------------------------------------------------


def _check_url(v: Any, p: str, schemes=("http", "https"), public=False) -> str:
    if not isinstance(v, str):
        raise _err(p, f"must be a string URL, got {_tname(v)}")
    if not v or len(v) > 2048 or re.search(r"[\s\x00-\x1f\x7f]", v):
        raise _err(p, "must be a non-empty URL up to 2048 characters without whitespace")
    try:
        u = urlsplit(v)
        host = u.hostname
        u.port  # noqa: B018 - validates the port
    except ValueError:
        raise _err(p, "is not a valid URL") from None
    scheme = (u.scheme or "").lower()
    if scheme not in schemes:
        raise _err(p, f"URL scheme {scheme or '(none)'!r} is not allowed; use one of {list(schemes)}")
    if scheme in ("http", "https"):
        if not host:
            raise _err(p, "URL has no host")
        if u.username is not None or u.password is not None:
            raise _err(p, "URLs with embedded credentials (user:pass@) are not allowed")
        if public and _is_private_host(host):
            raise _err(p, "host is local or private; Telegram cannot fetch it")
    elif scheme == "tg":
        if (u.netloc or "").lower() not in _TG_HOSTS:
            raise _err(p, f"tg:// link host must be one of {sorted(_TG_HOSTS)}")
    return v


def _is_private_host(host: str) -> bool:
    h = host.strip("[]").lower()
    if (
        h == "localhost"
        or h.endswith((".localhost", ".local", ".internal", ".lan"))
        or "." not in h
        and ":" not in h
    ):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    return not ip.is_global


class Url(V):
    def __init__(self, schemes=("http", "https", "tg")):
        self.schemes = schemes

    def check(self, v, c, p):
        return _check_url(v, p, self.schemes)

    def describe(self):
        return {"type": "string", "format": "url", "schemes": list(self.schemes)}


class Media(V):
    """A file reference: file_id, public http(s) URL or ``attach://name``."""

    def __init__(self, upload=True, url=True, file_id=True, label="file"):
        self.upload, self.url, self.file_id, self.label = upload, url, file_id, label

    def check(self, v, c, p):
        if not isinstance(v, str):
            raise _err(p, f"must be a string reference, got {_tname(v)}")
        if v.startswith(_ATTACH_PREFIX):
            name = v[len(_ATTACH_PREFIX) :]
            if not self.upload or c.media_mode != "full":
                raise _err(
                    p,
                    "new uploads are not supported here; use a Telegram file_id"
                    + (" or an https URL" if self.url and c.media_mode == "full" else ""),
                )
            if name not in c.files:
                raise _err(p, f"refers to {v!r} but 'files' declares {sorted(c.files) or 'nothing'}")
            if name in c.used:
                raise _err(p, f"file {name!r} is already used at {c.used[name]}; declare one name per use")
            c.used[name] = p
            return v
        if "://" in v:
            if not self.url or c.media_mode != "full":
                raise _err(
                    p,
                    "URLs are not supported here"
                    if c.media_mode == "full"
                    else "URLs are not supported here; use a Telegram file_id",
                )
            return _check_url(v, p, ("http", "https"), public=True)
        if self.file_id and _FILE_ID_RE.fullmatch(v):
            for name, path in c.files.items():
                if v == path or v == path.rsplit("/", 1)[-1]:
                    raise _err(
                        p,
                        f"{v!r} looks like the declared file {name!r}; pass 'attach://{name}' to upload it, never a bare name",
                    )
            return v
        hint = " or 'attach://<name>' for a declared upload" if self.upload else ""
        raise _err(
            p,
            f"{v!r} is not a usable {self.label} reference: pass a Telegram file_id (8+ chars of A-Za-z0-9_-), an https URL{hint}; local paths belong in 'files', not here",
        )

    def describe(self):
        modes = (
            (["file_id"] if self.file_id else [])
            + (["https_url"] if self.url else [])
            + (["attach://name"] if self.upload else [])
        )
        return {"type": "string", "format": "file_ref", "accepts": modes}


def _check_rel_path(name: str, path: Any) -> str:
    p = f"files.{name}"
    if not isinstance(path, str) or not path:
        raise _err(p, "must be a non-empty relative path string")
    if len(path) > 1024 or re.search(r"[\x00-\x1f\x7f\\]", path):
        raise _err(p, "path is too long or contains control characters or backslashes")
    if path.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", path) or "://" in path:
        raise _err(p, "must be a relative path inside the workspace (no absolute paths, ~, drives or URLs)")
    parts = path.split("/")
    if any(x in ("", ".", "..") for x in parts):
        raise _err(p, "must be normalized: no '..', '.', or empty path segments")
    for seg in parts:
        low = seg.lower()
        if low in _SENSITIVE_NAMES or low.startswith(".env") or low.endswith(_SENSITIVE_SUFFIXES):
            raise _err(p, f"path component {seg!r} looks sensitive and will not be uploaded")
    return path


# --------------------------------------------------------------------------
# Entities, text and captions
# --------------------------------------------------------------------------

_entity = Obj(
    {
        "type": Str(enum=_ENTITY_TYPES),
        "offset": Int(min=0),
        "length": Int(min=1),
        "url": Url(("http", "https", "tg")),
        "language": Str(max=64),
        "custom_emoji_id": Str(pattern=r"[0-9]{1,32}", label="must be a numeric custom emoji id"),
        "unix_time": Int(min=0),
        "date_time_format": Str(max=32),
    },
    required=("type", "offset", "length"),
    name="MessageEntity",
)


def _entity_post(d, c, p):
    t = d["type"]
    if t == "text_link" and "url" not in d:
        raise _err(p, "text_link entities need 'url'")
    if t == "custom_emoji" and "custom_emoji_id" not in d:
        raise _err(p, "custom_emoji entities need 'custom_emoji_id'")
    if t == "date_time" and "unix_time" not in d:
        raise _err(p, "date_time entities need 'unix_time'")


_entity.post = _entity_post
ENTITIES = Arr(_entity, max=100)

PARSE_MODE = Str(enum=PARSE_MODES)


def _text_post(field: str, mode: str, ents: str, limit: int, min_len=0, required=False):
    """post hook checking the text length and parse_mode/entities exclusivity."""

    def post(d, c, p):
        if mode in d and ents in d:
            raise _err(p, f"'{mode}' and '{ents}' are mutually exclusive")
        if field in d:
            s = d[field]
            cap = limit * 2 if mode in d else limit  # markup characters are not parsed text
            if len(s) > cap:
                raise _err(
                    f"{p}.{field}",
                    f"is {len(s)} characters; the limit is {limit}" + (" after parsing" if mode in d else ""),
                )
            if min_len and not s.strip():
                raise _err(f"{p}.{field}", "must not be empty or whitespace only")

    return post


def _chain(*posts):
    def post(d, c, p):
        for fn in posts:
            fn(d, c, p)

    return post


def _caption_fields(limit=1024):
    return {"caption": Str(), "parse_mode": PARSE_MODE, "caption_entities": ENTITIES}


def _caption_post(limit=1024):
    return _text_post("caption", "parse_mode", "caption_entities", limit)


# --------------------------------------------------------------------------
# Reply parameters and markup
# --------------------------------------------------------------------------

MESSAGE_ID = Int(min=1, max=2**31 - 1)


def _reply_post(d, c, p):
    if "quote_parse_mode" in d and "quote_entities" in d:
        raise _err(p, "'quote_parse_mode' and 'quote_entities' are mutually exclusive")


REPLY_PARAMETERS = Obj(
    {
        "message_id": MESSAGE_ID,
        "allow_sending_without_reply": Bool(),
        "quote": Str(max=2048),
        "quote_parse_mode": PARSE_MODE,
        "quote_entities": ENTITIES,
        "quote_position": Int(min=0),
        "poll_option_id": Str(min=1, max=64),
    },
    required=("message_id",),
    post=_reply_post,
    name="ReplyParameters",
)

_BUTTON_STYLE = Str(enum=("danger", "success", "primary"))
_CUSTOM_EMOJI_ID = Str(pattern=r"[0-9]{1,32}", label="must be a numeric custom emoji id")


def _inline_button_post(d, c, p):
    if sum(1 for k in ("url", "callback_data", "copy_text", "disabled") if k in d) != 1:
        raise _err(
            p,
            "a button needs exactly one of url, callback_data, copy_text, disabled (web_app, login_url, pay, switch_inline_* and callback_game are not supported)",
        )


INLINE_BUTTON = Obj(
    {
        "text": Str(min=1, max=128, nonblank=True),
        "icon_custom_emoji_id": _CUSTOM_EMOJI_ID,
        "style": _BUTTON_STYLE,
        "url": Url(("http", "https", "tg")),
        "callback_data": Str(min=1, max_bytes=64),
        "copy_text": Obj({"text": Str(min=1, max=256)}, required=("text",), name="CopyTextButton"),
        "disabled": Obj({}, name="DisabledButton"),
    },
    required=("text",),
    post=_inline_button_post,
    name="InlineKeyboardButton",
)


def _grid(item: V, label: str, max_row=8, max_total=100):
    row = Arr(item, min=1, max=max_row)

    class Grid(Arr):
        def check(self, v, c, p):
            out = super().check(v, c, p)
            total = sum(len(r) for r in out)
            if total > max_total:
                raise _err(p, f"has {total} buttons; the limit is {max_total}")
            return out

        def describe(self):
            d = super().describe()
            d["max_total_buttons"] = max_total
            return d

    return Grid(row, min=1, max=max_total)


_INLINE_MARKUP = Obj(
    {"inline_keyboard": _grid(INLINE_BUTTON, "inline_keyboard"), "force_reply": TrueOnly()},
    required=("inline_keyboard",),
    name="InlineKeyboardMarkup",
)

_REPLY_BUTTON = Obj(
    {
        "text": Str(min=1, max=128, nonblank=True),
        "icon_custom_emoji_id": _CUSTOM_EMOJI_ID,
        "style": _BUTTON_STYLE,
    },
    required=("text",),
    name="KeyboardButton",
)


class _KeyboardButton(V):
    def check(self, v, c, p):
        if isinstance(v, str):
            return Str(min=1, max=128, nonblank=True).check(v, c, p)
        return _REPLY_BUTTON.check(v, c, p)

    def describe(self):
        return {"type": "string_or_object", "object": _REPLY_BUTTON.describe()}


_REPLY_MARKUP = Obj(
    {
        "keyboard": _grid(_KeyboardButton(), "keyboard", max_row=12),
        "is_persistent": Bool(),
        "resize_keyboard": Bool(),
        "one_time_keyboard": Bool(),
        "input_field_placeholder": Str(min=1, max=64),
        "selective": Bool(),
    },
    required=("keyboard",),
    name="ReplyKeyboardMarkup",
)
_REMOVE_MARKUP = Obj(
    {"remove_keyboard": TrueOnly(), "selective": Bool()},
    required=("remove_keyboard",),
    name="ReplyKeyboardRemove",
)
_FORCE_MARKUP = Obj(
    {"force_reply": TrueOnly(), "input_field_placeholder": Str(min=1, max=64), "selective": Bool()},
    required=("force_reply",),
    name="ForceReply",
)


class Markup(V):
    """reply_markup: inline keyboard, reply keyboard, remove or force_reply."""

    def __init__(self, inline_only=False):
        self.inline_only = inline_only

    def check(self, v, c, p):
        if not isinstance(v, dict):
            raise _err(p, f"must be an object, got {_tname(v)}")
        if "inline_keyboard" in v:
            return _INLINE_MARKUP.check(v, c, p)
        if self.inline_only:
            raise _err(p, "only an inline keyboard ({'inline_keyboard': [[...]]}) can be used when editing")
        if "keyboard" in v:
            return _REPLY_MARKUP.check(v, c, p)
        if "remove_keyboard" in v:
            return _REMOVE_MARKUP.check(v, c, p)
        if "force_reply" in v:
            return _FORCE_MARKUP.check(v, c, p)
        raise _err(p, "must contain inline_keyboard, keyboard, remove_keyboard or force_reply")

    def describe(self):
        d: dict[str, Any] = {"type": "union", "variants": {"inline_keyboard": _INLINE_MARKUP.describe()}}
        if not self.inline_only:
            d["variants"].update(
                {
                    "keyboard": _REPLY_MARKUP.describe(),
                    "remove_keyboard": _REMOVE_MARKUP.describe(),
                    "force_reply": _FORCE_MARKUP.describe(),
                }
            )
        d["note"] = "callback_data buttons need a callback receiver owned by the sender"
        return d


LINK_PREVIEW = Obj(
    {
        "is_disabled": Bool(),
        "url": Url(("http", "https")),
        "prefer_small_media": Bool(),
        "prefer_large_media": Bool(),
        "show_above_text": Bool(),
    },
    at_most_one=(("prefer_small_media", "prefer_large_media"),),
    name="LinkPreviewOptions",
)


# --------------------------------------------------------------------------
# InputMedia objects (albums, edits, poll media, rich media)
# --------------------------------------------------------------------------

_THUMB = Media(upload=True, url=False, file_id=False, label="thumbnail")  # thumbnails are uploads only
_MEDIA = Media()
_DURATION = Int(min=0, max=86400)
_DIM = Int(min=1, max=20000)


def _input_media(kind: str, fields: dict[str, V], required=("media",), caption=True, post=None):
    f: dict[str, V] = {"type": Const(kind)}
    f.update(fields)
    if caption:
        f.update(_caption_fields())
    posts = [_caption_post()] if caption else []
    if post:
        posts.append(post)
    return Obj(
        f,
        required=("type",) + tuple(required),
        post=_chain(*posts) if posts else None,
        name=f"InputMedia({kind})",
    )


_SPOILER = {"show_caption_above_media": Bool(), "has_spoiler": Bool()}

IM_PHOTO = _input_media("photo", {"media": _MEDIA, **_SPOILER})
IM_VIDEO = _input_media(
    "video",
    {
        "media": _MEDIA,
        "thumbnail": _THUMB,
        "cover": _MEDIA,
        "start_timestamp": Int(min=0),
        "width": _DIM,
        "height": _DIM,
        "duration": _DURATION,
        "supports_streaming": Bool(),
        **_SPOILER,
    },
)
IM_ANIMATION = _input_media(
    "animation",
    {"media": _MEDIA, "thumbnail": _THUMB, "width": _DIM, "height": _DIM, "duration": _DURATION, **_SPOILER},
)
IM_AUDIO = _input_media(
    "audio",
    {
        "media": _MEDIA,
        "thumbnail": _THUMB,
        "duration": _DURATION,
        "performer": Str(max=256),
        "title": Str(max=256),
    },
)
IM_DOCUMENT = _input_media(
    "document", {"media": _MEDIA, "thumbnail": _THUMB, "disable_content_type_detection": Bool()}
)
IM_LIVE_PHOTO = _input_media(
    "live_photo", {"media": _MEDIA, "photo": _MEDIA, **_SPOILER}, required=("media", "photo")
)
IM_VOICE_NOTE = _input_media("voice_note", {"media": _MEDIA, "duration": _DURATION})
IM_STICKER = _input_media("sticker", {"media": _MEDIA, "emoji": Str(min=1, max=16)}, caption=False)
IM_LINK = _input_media("link", {"url": Url(("http", "https"))}, required=("url",), caption=False)

_LAT = Num(min=-90, max=90)
_LON = Num(min=-180, max=180)
_ACCURACY = Num(min=0, max=1500)
IM_LOCATION = _input_media(
    "location",
    {"latitude": _LAT, "longitude": _LON, "horizontal_accuracy": _ACCURACY},
    required=("latitude", "longitude"),
    caption=False,
)
IM_VENUE = _input_media(
    "venue",
    {
        "latitude": _LAT,
        "longitude": _LON,
        "title": Str(min=1, max=256),
        "address": Str(min=1, max=256),
        "foursquare_id": Str(max=128),
        "foursquare_type": Str(max=128),
        "google_place_id": Str(max=128),
        "google_place_type": Str(max=128),
    },
    required=("latitude", "longitude", "title", "address"),
    caption=False,
)


def _union(*items: Obj, label="media") -> Union:
    return Union({o.fields["type"].value: o for o in items}, label=label)


EDIT_MEDIA = _union(IM_PHOTO, IM_VIDEO, IM_ANIMATION, IM_AUDIO, IM_DOCUMENT, IM_LIVE_PHOTO)
POLL_MEDIA = _union(
    IM_ANIMATION, IM_AUDIO, IM_DOCUMENT, IM_LIVE_PHOTO, IM_LOCATION, IM_PHOTO, IM_VENUE, IM_VIDEO
)
POLL_OPTION_MEDIA = _union(
    IM_ANIMATION, IM_LINK, IM_LIVE_PHOTO, IM_LOCATION, IM_PHOTO, IM_STICKER, IM_VENUE, IM_VIDEO
)
RICH_MEDIA = _union(IM_ANIMATION, IM_AUDIO, IM_DOCUMENT, IM_PHOTO, IM_VIDEO, IM_LIVE_PHOTO, IM_VOICE_NOTE)


class AlbumItems(V):
    """sendMediaGroup items: 2-10; documents and audio only with their own kind."""

    _item = _union(IM_PHOTO, IM_VIDEO, IM_LIVE_PHOTO, IM_DOCUMENT, IM_AUDIO)

    def check(self, v, c, p):
        out = Arr(self._item, min=2, max=10).check(v, c, p)
        kinds = {x["type"] for x in out}
        if ("document" in kinds or "audio" in kinds) and len(kinds) > 1:
            raise _err(p, f"documents and audio can only be grouped with their own kind; got {sorted(kinds)}")
        return out

    def describe(self):
        d = Arr(self._item, min=2, max=10).describe()
        d["note"] = "photo, video and live_photo may mix; document and audio albums must be uniform"
        return d


# --------------------------------------------------------------------------
# Rich messages (InputRichMessage)
# --------------------------------------------------------------------------

RICH_MAX_CHARS = 32768
RICH_MAX_BLOCKS = 500
RICH_MAX_DEPTH = 16
RICH_MAX_MEDIA = 50


class RichText(V):
    """Plain string, array of RichText, or a typed object."""

    _WRAP = (
        "bold",
        "italic",
        "underline",
        "strikethrough",
        "spoiler",
        "subscript",
        "superscript",
        "marked",
        "code",
    )

    def __init__(self):
        self.simple: dict[str, tuple[dict[str, V], tuple[str, ...]]] = {}
        for t in self._WRAP:
            self.simple[t] = ({"text": self}, ("text",))
        s = lambda **kw: Str(**kw)  # noqa: E731
        self.simple.update(
            {
                "date_time": (
                    {"text": self, "unix_time": Int(min=0), "date_time_format": s(max=32)},
                    ("text", "unix_time"),
                ),
                "custom_emoji": (
                    {"custom_emoji_id": _CUSTOM_EMOJI_ID, "alternative_text": s(max=16)},
                    ("custom_emoji_id",),
                ),
                "mathematical_expression": ({"expression": s(min=1, max=4096)}, ("expression",)),
                "url": ({"text": self, "url": Url(("http", "https", "tg"))}, ("text", "url")),
                "email_address": (
                    {"text": self, "email_address": s(min=3, max=256)},
                    ("text", "email_address"),
                ),
                "phone_number": ({"text": self, "phone_number": s(min=3, max=64)}, ("text", "phone_number")),
                "bank_card_number": (
                    {"text": self, "bank_card_number": s(min=8, max=32)},
                    ("text", "bank_card_number"),
                ),
                "ton_address": ({"text": self, "address": s(min=1, max=128)}, ("text", "address")),
                "mention": ({"text": self, "username": s(min=1, max=64)}, ("text", "username")),
                "hashtag": ({"text": self, "hashtag": s(min=1, max=256)}, ("text", "hashtag")),
                "cashtag": ({"text": self, "cashtag": s(min=1, max=256)}, ("text", "cashtag")),
                "bot_command": ({"text": self, "bot_command": s(min=1, max=64)}, ("text", "bot_command")),
                "anchor": ({"name": s(max=128)}, ("name",)),
                "anchor_link": ({"text": self, "anchor_name": s(max=128)}, ("text", "anchor_name")),
                "reference": ({"text": self, "name": s(min=1, max=128)}, ("text", "name")),
                "reference_link": (
                    {"text": self, "reference_name": s(min=1, max=128)},
                    ("text", "reference_name"),
                ),
                "button": ({"button": RICH_BUTTON}, ("button",)),
            }
        )
        self.objs = {
            t: Obj({"type": Const(t), **f}, required=("type",) + req, name=f"RichText({t})")
            for t, (f, req) in self.simple.items()
        }

    def check(self, v, c, p):
        c.text_depth += 1
        try:
            if c.text_depth > RICH_MAX_DEPTH:
                raise _err(p, f"rich text is nested deeper than {RICH_MAX_DEPTH}")
            if isinstance(v, str):
                c.text_chars += len(v)
                return v
            if isinstance(v, list):
                return [self.check(x, c, f"{p}[{i}]") for i, x in enumerate(v)]
            if isinstance(v, dict):
                t = v.get("type")
                if t not in self.objs:
                    raise _err(f"{p}.type", f"unsupported rich text type {t!r}; allowed: {sorted(self.objs)}")
                out = self.objs[t].check(v, c, p)
                for k in ("expression", "alternative_text"):
                    if isinstance(out.get(k), str):
                        c.text_chars += len(out[k])
                return out
            raise _err(p, f"must be a string, array or typed object, got {_tname(v)}")
        finally:
            c.text_depth -= 1

    def describe(self):
        return {
            "type": "rich_text",
            "forms": ["string", "array", "object"],
            "object_types": sorted(self.objs),
        }


def _rich_button_post(d, c, p):
    if sum(1 for k in ("url", "callback_data", "copy_text", "disabled") if k in d) != 1:
        raise _err(p, "a rich button needs exactly one of url, callback_data, copy_text, disabled")


class _LazyRichText(V):
    def check(self, v, c, p):
        return RICH_TEXT.check(v, c, p)

    def describe(self):
        return {"type": "rich_text"}


_LAZY_TEXT = _LazyRichText()
RICH_BUTTON = Obj(
    {
        "text": _LAZY_TEXT,
        "style": Str(enum=("danger", "success", "primary", "link")),
        "url": Url(("http", "https", "tg")),
        "callback_data": Str(min=1, max_bytes=64),
        "copy_text": Obj({"text": Str(min=1, max=256)}, required=("text",), name="CopyTextButton"),
        "disabled": Obj({}, name="DisabledButton"),
    },
    required=("text",),
    post=_rich_button_post,
    name="RichMessageButton",
)
RICH_TEXT = RichText()
_CAPTION = Obj({"text": RICH_TEXT, "credit": RICH_TEXT}, required=("text",), name="RichBlockCaption")


class RichBlocks(V):
    """Array of InputRichBlock with global depth/count accounting."""

    def __init__(self):
        t = RICH_TEXT
        blocks = self
        cap = {"caption": _CAPTION}
        item = Obj(
            {
                "blocks": blocks,
                "has_checkbox": TrueOnly(),
                "is_checked": TrueOnly(),
                "value": Int(min=0),
                "type": Str(enum=("a", "A", "i", "I", "1")),
            },
            required=("blocks",),
            name="InputRichBlockListItem",
        )
        cell = Obj(
            {
                "text": t,
                "is_header": TrueOnly(),
                "colspan": Int(min=1, max=20),
                "rowspan": Int(min=1, max=100),
                "align": Str(enum=("left", "center", "right")),
                "valign": Str(enum=("top", "middle", "bottom")),
            },
            name="RichBlockTableCell",
        )
        loc = Obj(
            {"latitude": _LAT, "longitude": _LON, "horizontal_accuracy": _ACCURACY},
            required=("latitude", "longitude"),
            name="Location",
        )

        def media_block(kind: str, field: str, im: Obj):
            return {"type": Const(kind), field: im, **cap}, ("type", field)

        specs: dict[str, tuple[dict[str, V], tuple[str, ...]]] = {
            "paragraph": ({"type": Const("paragraph"), "text": t}, ("type", "text")),
            "heading": ({"type": Const("heading"), "text": t, "size": Int(min=1, max=6)}, ("type", "text")),
            "pre": ({"type": Const("pre"), "text": t, "language": Str(max=64)}, ("type", "text")),
            "footer": ({"type": Const("footer"), "text": t}, ("type", "text")),
            "divider": ({"type": Const("divider")}, ("type",)),
            "mathematical_expression": (
                {"type": Const("mathematical_expression"), "expression": Str(min=1, max=8192)},
                ("type", "expression"),
            ),
            "anchor": ({"type": Const("anchor"), "name": Str(max=128)}, ("type", "name")),
            "list": ({"type": Const("list"), "items": Arr(item, min=1)}, ("type", "items")),
            "blockquote": ({"type": Const("blockquote"), "blocks": blocks, "credit": t}, ("type", "blocks")),
            "expandable_blockquote": (
                {"type": Const("expandable_blockquote"), "blocks": blocks, "credit": t},
                ("type", "blocks"),
            ),
            "pullquote": ({"type": Const("pullquote"), "text": t, "credit": t}, ("type", "text")),
            "collage": ({"type": Const("collage"), "blocks": blocks, **cap}, ("type", "blocks")),
            "slideshow": ({"type": Const("slideshow"), "blocks": blocks, **cap}, ("type", "blocks")),
            "table": (
                {
                    "type": Const("table"),
                    "cells": Arr(Arr(cell, min=1, max=20), min=1),
                    "is_bordered": TrueOnly(),
                    "is_striped": TrueOnly(),
                    "is_compact": TrueOnly(),
                    "caption": t,
                },
                ("type", "cells"),
            ),
            "details": (
                {"type": Const("details"), "summary": t, "blocks": blocks, "is_open": TrueOnly()},
                ("type", "summary", "blocks"),
            ),
            "map": (
                {
                    "type": Const("map"),
                    "location": loc,
                    "zoom": Int(min=0, max=24),
                    "width": Int(min=0, max=10000),
                    "height": Int(min=0, max=10000),
                    **cap,
                },
                ("type", "location"),
            ),
            "buttons": (
                {
                    "type": Const("buttons"),
                    "buttons": Arr(RICH_BUTTON, min=1, max=8),
                    "align": Str(enum=("left", "center", "right")),
                },
                ("type", "buttons"),
            ),
            "animation": media_block("animation", "animation", IM_ANIMATION),
            "audio": media_block("audio", "audio", IM_AUDIO),
            "document": media_block("document", "document", IM_DOCUMENT),
            "photo": media_block("photo", "photo", IM_PHOTO),
            "video": media_block("video", "video", IM_VIDEO),
            "voice_note": media_block("voice_note", "voice_note", IM_VOICE_NOTE),
            "thinking": ({"type": Const("thinking"), "text": t}, ("type", "text")),
        }
        self.objs = {k: Obj(f, required=r, name=f"InputRichBlock({k})") for k, (f, r) in specs.items()}

    def check(self, v, c, p):
        if not isinstance(v, list):
            raise _err(p, f"must be an array of blocks, got {_tname(v)}")
        c.block_depth += 1
        try:
            if c.block_depth > RICH_MAX_DEPTH:
                raise _err(p, f"blocks are nested deeper than {RICH_MAX_DEPTH}")
            out = []
            for i, b in enumerate(v):
                bp = f"{p}[{i}]"
                if not isinstance(b, dict):
                    raise _err(bp, f"must be a block object, got {_tname(b)}")
                t = b.get("type")
                if t not in self.objs:
                    hint = difflib.get_close_matches(str(t), list(self.objs), n=1)
                    extra = f" (did you mean '{hint[0]}'?)" if hint else ""
                    raise _err(
                        f"{bp}.type", f"unsupported block type {t!r}{extra}; allowed: {sorted(self.objs)}"
                    )
                if t == "thinking" and c.method != "sendRichMessageDraft":
                    raise _err(f"{bp}.type", "'thinking' blocks are only valid in sendRichMessageDraft")
                c.blocks += 1
                if c.blocks > RICH_MAX_BLOCKS:
                    raise _err(p, f"more than {RICH_MAX_BLOCKS} blocks including nested ones")
                out.append(self.objs[t].check(b, c, bp))
            return out
        finally:
            c.block_depth -= 1

    def describe(self):
        return {"type": "array", "items": {"type": "block", "block_types": sorted(self.objs)}}


def _rich_post(d, c, p):
    if c.text_chars > RICH_MAX_CHARS:
        raise _err(p, f"rich content is {c.text_chars} characters; the limit is {RICH_MAX_CHARS}")
    body = [k for k in ("markdown", "html", "blocks") if k in d]
    media = d.get("media")
    if "blocks" in d:
        if media:
            raise _err(
                f"{p}.media", "'media' only applies to markdown/html content; blocks carry their media inline"
            )
        return
    text = d[body[0]]
    if len(text) > RICH_MAX_CHARS:
        raise _err(f"{p}.{body[0]}", f"is {len(text)} characters; the limit is {RICH_MAX_CHARS}")
    refs = {m.group(2) for m in _RICH_REF_RE.finditer(text)}
    ids = [m["id"] for m in (media or [])]
    if len(set(ids)) != len(ids):
        raise _err(f"{p}.media", "media ids must be unique")
    missing = sorted(refs - set(ids))
    if missing:
        raise _err(f"{p}.{body[0]}", f"references tg://...?id={missing[0]} but 'media' declares no such id")
    unused = sorted(set(ids) - refs)
    if unused:
        raise _err(
            f"{p}.media",
            f"media id {unused[0]!r} is not referenced as tg://photo?id=, tg://video?id=, tg://audio?id= or tg://document?id= in the {body[0]}",
        )
    for i, m in enumerate(media or []):
        t = m["media"]["type"]
        if t not in ("photo", "video", "audio", "document", "animation", "live_photo", "voice_note"):
            raise _err(f"{p}.media[{i}].media.type", f"{t!r} cannot be referenced from markdown/html")


RICH_MESSAGE = Obj(
    {
        "markdown": Str(min=1, nonblank=True),
        "html": Str(min=1, nonblank=True),
        "blocks": RichBlocks(),
        "media": Arr(
            Obj(
                {
                    "id": Str(
                        pattern=_RICH_MEDIA_ID_RE.pattern, label="must be 1-64 characters of A-Za-z0-9_-"
                    ),
                    "media": RICH_MEDIA,
                },
                required=("id", "media"),
                name="InputRichMessageMedia",
            ),
            max=RICH_MAX_MEDIA,
        ),
        "is_rtl": Bool(),
        "skip_entity_detection": Bool(),
    },
    one_of=(("markdown", "html", "blocks"),),
    post=_rich_post,
    name="InputRichMessage",
)


class RichMessage(V):
    """InputRichMessage; per-request counters live in the context."""

    def check(self, v, c, p):
        c.blocks = c.block_depth = c.text_depth = c.text_chars = 0
        out = RICH_MESSAGE.check(v, c, p)
        n_media = sum(1 for _ in _walk_media_blocks(out))
        if n_media + len(out.get("media") or []) > RICH_MAX_MEDIA:
            raise _err(p, f"more than {RICH_MAX_MEDIA} media attachments")
        return out

    def describe(self):
        d = RICH_MESSAGE.describe()
        d["limits"] = {
            "max_chars": RICH_MAX_CHARS,
            "max_blocks": RICH_MAX_BLOCKS,
            "max_depth": RICH_MAX_DEPTH,
            "max_media": RICH_MAX_MEDIA,
        }
        return d


def _walk_media_blocks(x):
    if isinstance(x, dict):
        if (
            x.get("type") in ("photo", "video", "animation", "audio", "document", "voice_note")
            and x.get("type") in x
        ):
            yield x
        for y in x.values():
            yield from _walk_media_blocks(y)
    elif isinstance(x, list):
        for y in x:
            yield from _walk_media_blocks(y)


# --------------------------------------------------------------------------
# Method registry
# --------------------------------------------------------------------------


class Method:
    def __init__(
        self,
        name,
        family,
        fields,
        required=(),
        one_of=(),
        at_most_one=(),
        post=None,
        chat_scoped=True,
        from_chat=False,
        response="Message",
        message_id_fields=(),
        message_ids_fields=(),
        owner="none",
        notes="",
        media_mode="full",
        anchor=None,
    ):
        self.name, self.family, self.fields = name, family, fields
        self.required, self.one_of, self.at_most_one = tuple(required), tuple(one_of), tuple(at_most_one)
        self.post, self.chat_scoped, self.from_chat, self.response = post, chat_scoped, from_chat, response
        self.message_id_fields, self.message_ids_fields = tuple(message_id_fields), tuple(message_ids_fields)
        self.owner, self.notes, self.media_mode = owner, notes, media_mode
        self.anchor = anchor or name.lower()
        self.schema = Obj(
            fields, required=required, one_of=one_of, at_most_one=at_most_one, post=post, name=name
        )

    def upload_fields(self) -> list[str]:
        out: list[str] = []

        def walk(v: V, path: str, seen: set[int]):
            if id(v) in seen:
                return
            seen = seen | {id(v)}
            if isinstance(v, Media):
                if v.upload:
                    out.append(path)
            elif isinstance(v, Obj):
                for k, f in v.fields.items():
                    walk(f, f"{path}.{k}" if path else k, seen)
            elif isinstance(v, Arr):
                walk(v.item, f"{path}[]", seen)
            elif isinstance(v, Union):
                for k, f in v.variants.items():
                    walk(f, path, seen)
            elif isinstance(v, AlbumItems):
                walk(v._item, f"{path}[]", seen)
            elif isinstance(v, RichMessage):
                if self.media_mode == "full":
                    out.append(path + " (media / blocks)")

        walk(self.schema, "", set())
        return sorted(set(out))

    def describe(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "family": self.family,
            "doc": f"https://core.telegram.org/bots/api#{self.anchor}",
            "response": self.response,
            "chat_scoped": self.chat_scoped,
            "inject": (["chat_id"] if self.chat_scoped else [])
            + (["from_chat_id"] if self.from_chat else []),
            "required": list(self.required),
            "one_of": [list(g) for g in self.one_of],
            "fields": {k: f.describe() for k, f in self.fields.items()},
            "upload_fields": self.upload_fields(),
            "message_id_fields": list(self.message_id_fields),
            "message_ids_fields": list(self.message_ids_fields),
            "message_scope": self.owner,
            "notes": self.notes,
        }
        return d


REGISTRY: dict[str, Method] = {}


def _reg(m: Method) -> Method:
    REGISTRY[m.name] = m
    return m


_EFFECT = Str(pattern=r"[0-9]{1,32}", label="must be a numeric message effect id")


def _send_common(
    markup=True, effect=True, reply=True, notify=True, thread=True, protect=True
) -> dict[str, V]:
    f: dict[str, V] = {}
    if thread:
        f["message_thread_id"] = Int(min=1, max=2**31 - 1)
    if notify:
        f["disable_notification"] = Bool()
    if protect:
        f["protect_content"] = Bool()
    if effect:
        f["message_effect_id"] = _EFFECT
    if reply:
        f["reply_parameters"] = REPLY_PARAMETERS
    if markup:
        f["reply_markup"] = Markup()
    return f


def _fields(*dicts: dict[str, V]) -> dict[str, V]:
    out: dict[str, V] = {}
    for d in dicts:
        out.update(d)
    return out


def _send(name, family, own: dict[str, V], required=(), post=None, markup=True, **kw):
    return _reg(Method(name, family, _fields(own, _send_common(markup=markup)), required, post=post, **kw))


# --- text -----------------------------------------------------------------

_send(
    "sendMessage",
    "text",
    {
        "text": Str(min=1),
        "parse_mode": PARSE_MODE,
        "entities": ENTITIES,
        "link_preview_options": LINK_PREVIEW,
    },
    required=("text",),
    post=_text_post("text", "parse_mode", "entities", 4096, min_len=1),
    notes="text is limited to 4096 characters after parsing; markup raw length is only sanity-checked",
)
_send(
    "sendRichMessage",
    "text",
    {"rich_message": RichMessage()},
    required=("rich_message",),
    notes="InputRichMessage takes exactly one of markdown, html, blocks; media via tg://photo?id= plus 'media'; no link_preview_options",
)

# --- single media -------------------------------------------------------------

_cap = _caption_fields()
_cap_post = _caption_post()


def _media_send(
    name, field, own=None, required=None, family="media", notes="", caption=True, extra_post=None
):
    fields = {field: _MEDIA}
    fields.update(own or {})
    if caption:
        fields.update(_cap)
    posts = ([_cap_post] if caption else []) + ([extra_post] if extra_post else [])
    return _send(
        name,
        family,
        fields,
        required=required or (field,),
        post=_chain(*posts) if posts else None,
        notes=notes,
    )


_media_send(
    "sendPhoto",
    "photo",
    {**_SPOILER},
    notes="photo: 10 MB upload / 5 MB URL; validate dimensions and ratio before sending",
)
_media_send(
    "sendLivePhoto",
    "live_photo",
    {"photo": _MEDIA, **_SPOILER},
    required=("live_photo", "photo"),
    notes="live_photo video <= 10 seconds and <= 10 MB; 'photo' is the static image",
)
_media_send(
    "sendVideo",
    "video",
    {
        "duration": _DURATION,
        "width": _DIM,
        "height": _DIM,
        "thumbnail": _THUMB,
        "cover": _MEDIA,
        "start_timestamp": Int(min=0),
        "supports_streaming": Bool(),
        **_SPOILER,
    },
)
_media_send(
    "sendAnimation",
    "animation",
    {"duration": _DURATION, "width": _DIM, "height": _DIM, "thumbnail": _THUMB, **_SPOILER},
)
_media_send(
    "sendAudio",
    "audio",
    {"duration": _DURATION, "performer": Str(max=256), "title": Str(max=256), "thumbnail": _THUMB},
    notes="MP3 or M4A for the music player",
)
_media_send("sendVoice", "voice", {"duration": _DURATION}, notes="OGG/OPUS, MP3 or M4A")
_media_send(
    "sendDocument",
    "document",
    {"thumbnail": _THUMB, "disable_content_type_detection": Bool()},
    notes="use for originals when fidelity matters",
)
_send(
    "sendVideoNote",
    "video_note",
    {"video_note": _MEDIA, "duration": _DURATION, "length": Int(min=1, max=640), "thumbnail": _THUMB},
    required=("video_note",),
    notes="no caption; round MPEG4 up to 1 minute",
)
_send("sendSticker", "sticker", {"sticker": _MEDIA, "emoji": Str(min=1, max=16)}, required=("sticker",))

_reg(
    Method(
        "sendMediaGroup",
        "album",
        _fields({"media": AlbumItems()}, _send_common(markup=False, effect=True)),
        required=("media",),
        response="Array<Message>",
        notes="2-10 items; photo/video/live_photo may mix; document and audio albums must be uniform; the caption of each item is per item",
    )
)

# --- widgets -----------------------------------------------------------------

_WIDGET_BAD = re.compile(
    r"<\s*(?:iframe|object|embed|form|base|meta\s+http-equiv)\b"
    r"|\b(?:src|href|action|poster|data|srcset|formaction)\s*=\s*[\"']?\s*(?:https?:)?//"
    r"|url\(\s*[\"']?\s*(?:https?:)?//|@import"
    r"|\b(?:fetch|importScripts|sendBeacon)\s*\(|\bXMLHttpRequest\b|\bWebSocket\b|\bEventSource\b",
    re.I,
)


def _widget_post(d, c, p):
    html = d.get("html")
    if html is not None:
        raw = html.encode("utf-8")
        if len(raw) > 32768:
            raise _err(f"{p}.html", f"is {len(raw)} bytes; the limit is 32768")
        z = len(zlib.compress(raw, 9))
        if z > 4096:
            raise _err(f"{p}.html", f"compresses to {z} bytes with zlib level 9; the limit is 4096")
        m = _WIDGET_BAD.search(html)
        if m:
            raise _err(
                f"{p}.html",
                f"contains {m.group(0).strip()!r}: widgets must be self-contained (no frames, forms, external resources or network calls)",
            )
    if d.get("allow_queries"):
        raise _err(f"{p}.allow_queries", "widget queries need a widget-query receiver and are not supported")
    if "caption" not in d or not d["caption"].strip():
        raise _err(f"{p}.caption", "required: a widget must carry a plain-text equivalent in its caption")
    _caption_post()(d, c, p)


def _bytes(limit):
    return Str(max_bytes=limit)


_WIDGET_CAPTION = {
    "caption": Str(),
    "parse_mode": PARSE_MODE,
    "caption_entities": ENTITIES,
    "show_caption_above_media": Bool(),
}

_send(
    "sendWidget",
    "widget",
    {
        "html": Str(min=1),
        "width": Int(min=1, max=4096),
        "height": Int(min=1, max=8192),
        "public_data": _bytes(1024),
        "chat_data": _bytes(1024),
        "allow_queries": Bool(),
        "is_shared": Bool(),
        **_WIDGET_CAPTION,
    },
    required=("html", "caption"),
    post=_widget_post,
    notes="private chats only; protected from forwarding; caption (text equivalent) is mandatory; allow_queries is not supported; use trusted templates",
)

_WIDGET_ID = Str(pattern=r"[A-Za-z0-9_-]{1,128}", label="must be 1-128 characters of A-Za-z0-9_-")


def _shared_widget_post(d, c, p):
    _caption_post()(d, c, p)


_send(
    "sendSharedWidget",
    "widget",
    {"widget_id": _WIDGET_ID, "chat_data": _bytes(1024), **_WIDGET_CAPTION},
    required=("widget_id",),
    post=_shared_widget_post,
    owner="none",
    notes="widget_id must come from a shared widget created by this bot (sendWidget with is_shared)",
)
REGISTRY["sendSharedWidget"].notes += "; the sender should confirm the id from its own receipts"

# --- locations, contacts, dice, game ----------------------------------------------

_HEADING = Int(min=1, max=360)
_PROXIMITY = Int(min=1, max=100000)


def _live_post(d, c, p):
    lp = d.get("live_period")
    if lp is not None and not (60 <= lp <= 86400 or lp == 0x7FFFFFFF):
        raise _err(
            f"{p}.live_period",
            "must be between 60 and 86400, or 2147483647 for an indefinitely editable location",
        )
    if lp is None and ("heading" in d or "proximity_alert_radius" in d):
        raise _err(p, "heading and proximity_alert_radius only apply to live locations (set live_period)")


_send(
    "sendLocation",
    "location",
    {
        "latitude": _LAT,
        "longitude": _LON,
        "horizontal_accuracy": _ACCURACY,
        "live_period": Int(min=60, max=0x7FFFFFFF),
        "heading": _HEADING,
        "proximity_alert_radius": _PROXIMITY,
    },
    required=("latitude", "longitude"),
    post=_live_post,
    notes="live locations can be moved with editMessageLiveLocation",
)
_send(
    "sendVenue",
    "location",
    {
        "latitude": _LAT,
        "longitude": _LON,
        "title": Str(min=1, max=256),
        "address": Str(min=1, max=256),
        "foursquare_id": Str(max=128),
        "foursquare_type": Str(max=128),
        "google_place_id": Str(max=128),
        "google_place_type": Str(max=128),
    },
    required=("latitude", "longitude", "title", "address"),
)
_send(
    "sendContact",
    "contact",
    {
        "phone_number": Str(
            min=3, max=64, pattern=r"\+?[0-9 ()\-.]{3,64}", label="must look like a phone number"
        ),
        "first_name": Str(min=1, max=256, nonblank=True),
        "last_name": Str(max=256),
        "vcard": Str(max_bytes=2048),
    },
    required=("phone_number", "first_name"),
    notes="carries personal data; send only on explicit instruction",
)
_send("sendDice", "dice", {"emoji": Str(enum=_DICE)})
_send(
    "sendGame",
    "game",
    {"game_short_name": Str(pattern=r"[A-Za-z0-9_]{1,64}", label="must be 1-64 characters of A-Za-z0-9_")},
    required=("game_short_name",),
    markup=False,
    notes="needs a game configured in BotFather; no reply_markup because a Play button is added automatically",
)

# --- polls --------------------------------------------------------------------


def _poll_option_post(d, c, p):
    if "text_parse_mode" in d and "text_entities" in d:
        raise _err(p, "'text_parse_mode' and 'text_entities' are mutually exclusive")


_POLL_OPTION = Obj(
    {
        "text": Str(min=1, max=100),
        "text_parse_mode": PARSE_MODE,
        "text_entities": ENTITIES,
        "media": POLL_OPTION_MEDIA,
    },
    required=("text",),
    post=_poll_option_post,
    name="InputPollOption",
)


def _poll_post(d, c, p):
    for pm, en, label in (
        ("question_parse_mode", "question_entities", "question"),
        ("explanation_parse_mode", "explanation_entities", "explanation"),
        ("description_parse_mode", "description_entities", "description"),
    ):
        if pm in d and en in d:
            raise _err(p, f"'{pm}' and '{en}' are mutually exclusive")
    quiz = d.get("type") == "quiz"
    n = len(d["options"])
    if quiz:
        ids = d.get("correct_option_ids")
        if not ids:
            raise _err(f"{p}.correct_option_ids", "required for quiz polls")
        if any(b <= a for a, b in zip(ids, ids[1:])) or ids[0] < 0 or ids[-1] >= n:
            raise _err(f"{p}.correct_option_ids", f"must be strictly increasing 0-based indexes below {n}")
        if len(ids) > 1 and not d.get("allows_multiple_answers"):
            raise _err(f"{p}.correct_option_ids", "several correct options need allows_multiple_answers")
        if d.get("allow_adding_options"):
            raise _err(f"{p}.allow_adding_options", "not supported for quizzes")
    else:
        for k in (
            "correct_option_ids",
            "explanation",
            "explanation_parse_mode",
            "explanation_entities",
            "explanation_media",
        ):
            if k in d:
                raise _err(f"{p}.{k}", "only valid for type 'quiz'")
    if d.get("allow_adding_options") and d.get("is_anonymous", True):
        raise _err(f"{p}.allow_adding_options", "not supported for anonymous polls; set is_anonymous false")
    if "open_period" in d and "close_date" in d:
        raise _err(p, "'open_period' and 'close_date' cannot be used together")
    if len(d["question"]) > 300:
        raise _err(f"{p}.question", f"is {len(d['question'])} characters; the limit is 300")


_send(
    "sendPoll",
    "poll",
    {
        "question": Str(min=1, max=300),
        "question_parse_mode": PARSE_MODE,
        "question_entities": ENTITIES,
        "options": Arr(_POLL_OPTION, min=1, max=12),
        "is_anonymous": Bool(),
        "type": Str(enum=("regular", "quiz")),
        "allows_multiple_answers": Bool(),
        "allows_revoting": Bool(),
        "shuffle_options": Bool(),
        "allow_adding_options": Bool(),
        "hide_results_until_closes": Bool(),
        "members_only": Bool(),
        "country_codes": Arr(
            Str(pattern=r"[A-Z]{2}", label="must be an ISO 3166-1 alpha-2 code"), max=12, unique=True
        ),
        "correct_option_ids": Arr(Int(min=0, max=11), min=1, max=12),
        "explanation": Str(max=200, max_lf=2),
        "explanation_parse_mode": PARSE_MODE,
        "explanation_entities": ENTITIES,
        "explanation_media": POLL_MEDIA,
        "open_period": Int(min=5, max=2628000),
        "close_date": Int(min=1),
        "is_closed": Bool(),
        "description": Str(max=1024),
        "description_parse_mode": PARSE_MODE,
        "description_entities": ENTITIES,
        "media": POLL_MEDIA,
    },
    required=("question", "options"),
    post=_poll_post,
    notes="polls are not authorization; votes arrive as updates (receiver needed); stopPoll returns the final tally",
)

# --- ephemeral feedback ---------------------------------------------------------

_reg(
    Method(
        "sendChatAction",
        "feedback",
        {"message_thread_id": Int(min=1, max=2**31 - 1), "action": Str(enum=_CHAT_ACTIONS)},
        required=("action",),
        response="True",
        notes="lasts <= 5 seconds; use only when a response takes noticeable time",
    )
)
_reg(
    Method(
        "sendMessageDraft",
        "feedback",
        {
            "message_thread_id": Int(min=1, max=2**31 - 1),
            "draft_id": Int(nonzero=True, min=-(2**31), max=2**31 - 1),
            "text": Str(),
            "parse_mode": PARSE_MODE,
            "entities": ENTITIES,
        },
        required=("draft_id",),
        response="True",
        post=_text_post("text", "parse_mode", "entities", 4096),
        notes="temporary 30-second preview; a persisted sendMessage is still required; empty text shows a Thinking placeholder",
    )
)
_reg(
    Method(
        "sendRichMessageDraft",
        "feedback",
        {
            "message_thread_id": Int(min=1, max=2**31 - 1),
            "draft_id": Int(nonzero=True, min=-(2**31), max=2**31 - 1),
            "rich_message": RichMessage(),
        },
        required=("draft_id", "rich_message"),
        response="True",
        media_mode="file_id",
        notes="no uploads or URLs in drafts (file_id only); 'thinking' blocks allowed; finish with sendRichMessage",
    )
)

# --- forward / copy ------------------------------------------------------------

_IDS = Arr(MESSAGE_ID, min=1, max=100, unique=True)


def _increasing(field):
    def post(d, c, p):
        ids = d[field]
        if any(b <= a for a, b in zip(ids, ids[1:])):
            raise _err(f"{p}.{field}", "identifiers must be in strictly increasing order")

    return post


_fwd = {
    "message_thread_id": Int(min=1, max=2**31 - 1),
    "disable_notification": Bool(),
    "protect_content": Bool(),
}
_reg(
    Method(
        "forwardMessage",
        "lifecycle",
        {**_fwd, "message_id": MESSAGE_ID, "video_start_timestamp": Int(min=0), "message_effect_id": _EFFECT},
        required=("message_id",),
        from_chat=True,
        message_id_fields=("message_id",),
        owner="chat_message",
        notes="the sender adds from_chat_id = the pinned chat; protected messages cannot be forwarded",
    )
)
_reg(
    Method(
        "forwardMessages",
        "lifecycle",
        {**_fwd, "message_ids": _IDS},
        required=("message_ids",),
        from_chat=True,
        response="Array<MessageId>",
        message_ids_fields=("message_ids",),
        owner="chat_message",
        post=_increasing("message_ids"),
    )
)
_reg(
    Method(
        "copyMessage",
        "lifecycle",
        {
            **_fwd,
            "message_id": MESSAGE_ID,
            "video_start_timestamp": Int(min=0),
            "message_effect_id": _EFFECT,
            **_cap,
            "show_caption_above_media": Bool(),
            "reply_parameters": REPLY_PARAMETERS,
            "reply_markup": Markup(),
        },
        required=("message_id",),
        from_chat=True,
        response="MessageId",
        message_id_fields=("message_id",),
        owner="chat_message",
        post=_cap_post,
        notes="from_chat_id is injected; widget, invoice, paid-media messages cannot be copied",
    )
)
_reg(
    Method(
        "copyMessages",
        "lifecycle",
        {**_fwd, "message_ids": _IDS, "remove_caption": Bool()},
        required=("message_ids",),
        from_chat=True,
        response="Array<MessageId>",
        message_ids_fields=("message_ids",),
        owner="chat_message",
        post=_increasing("message_ids"),
    )
)

# --- edits, reactions, delete, pin -----------------------------------------------

_INLINE_ONLY = Markup(inline_only=True)
_MSG = {"message_id": MESSAGE_ID}


def _edit(name, own, required=(), post=None, **kw):
    fields = _fields(_MSG, own)
    return _reg(
        Method(
            name,
            "lifecycle",
            fields,
            required=("message_id",) + tuple(required),
            post=post,
            message_id_fields=("message_id",),
            owner="bot_message",
            **kw,
        )
    )


def _edit_text_post(d, c, p):
    _text_post("text", "parse_mode", "entities", 4096, min_len=1)(d, c, p)
    if "rich_message" in d and any(
        k in d for k in ("text", "parse_mode", "entities", "link_preview_options")
    ):
        raise _err(
            p, "rich_message cannot be combined with text, parse_mode, entities or link_preview_options"
        )


_edit(
    "editMessageText",
    {
        "text": Str(min=1),
        "parse_mode": PARSE_MODE,
        "entities": ENTITIES,
        "link_preview_options": LINK_PREVIEW,
        "rich_message": RichMessage(),
        "reply_markup": _INLINE_ONLY,
    },
    one_of=(("text", "rich_message"),),
    post=_edit_text_post,
    notes="edits text and rich messages; use rich_message to update a rich status message; an edit does not notify",
)
_edit(
    "editMessageCaption",
    {**_cap, "show_caption_above_media": Bool(), "reply_markup": _INLINE_ONLY},
    post=_cap_post,
    notes="omit caption to remove it",
)
_edit(
    "editMessageMedia",
    {"media": EDIT_MEDIA, "reply_markup": _INLINE_ONLY},
    required=("media",),
    notes="albums: audio->audio, document->document, otherwise photo/live_photo/video",
)
_edit(
    "editMessageLiveLocation",
    {
        "latitude": _LAT,
        "longitude": _LON,
        "live_period": Int(min=0, max=0x7FFFFFFF),
        "horizontal_accuracy": _ACCURACY,
        "heading": _HEADING,
        "proximity_alert_radius": _PROXIMITY,
        "reply_markup": _INLINE_ONLY,
    },
    required=("latitude", "longitude"),
)
_edit("stopMessageLiveLocation", {"reply_markup": _INLINE_ONLY})
_edit(
    "editMessageReplyMarkup", {"reply_markup": _INLINE_ONLY}, notes="omit reply_markup to remove the keyboard"
)


def _widget_data_post(d, c, p):
    if "public_data" not in d and "chat_data" not in d:
        raise _err(p, "give public_data and/or chat_data")


_edit(
    "editMessageWidgetData",
    {"public_data": _bytes(1024), "chat_data": _bytes(1024)},
    response="True",
    post=_widget_data_post,
)
_edit("stopPoll", {"reply_markup": _INLINE_ONLY}, response="Poll")

_reg(
    Method(
        "editSharedWidgetData",
        "lifecycle",
        {"widget_id": _WIDGET_ID, "public_data": _bytes(1024), "cache_time": Int(min=5, max=3600)},
        required=("widget_id", "public_data"),
        chat_scoped=False,
        response="True",
        notes="not chat-scoped: updates every message of a shared widget created by this bot; the sender must own widget_id",
    )
)

_REACTION = Union(
    {
        "emoji": Obj(
            {"type": Const("emoji"), "emoji": Str(min=1, max=16)},
            required=("type", "emoji"),
            name="ReactionTypeEmoji",
        ),
        "custom_emoji": Obj(
            {"type": Const("custom_emoji"), "custom_emoji_id": _CUSTOM_EMOJI_ID},
            required=("type", "custom_emoji_id"),
            name="ReactionTypeCustomEmoji",
        ),
    },
    label="reaction",
)
_reg(
    Method(
        "setMessageReaction",
        "lifecycle",
        {"message_id": MESSAGE_ID, "reaction": Arr(_REACTION, max=1), "is_big": Bool()},
        required=("message_id",),
        response="True",
        message_id_fields=("message_id",),
        owner="chat_message",
        notes="bots set at most one reaction; omit or pass [] to clear; paid reactions are not available",
    )
)
_reg(
    Method(
        "deleteMessage",
        "lifecycle",
        {"message_id": MESSAGE_ID},
        required=("message_id",),
        response="True",
        message_id_fields=("message_id",),
        owner="bot_message",
        notes="only messages younger than 48 hours",
    )
)
_reg(
    Method(
        "deleteMessages",
        "lifecycle",
        {"message_ids": _IDS},
        required=("message_ids",),
        response="True",
        message_ids_fields=("message_ids",),
        owner="bot_message",
    )
)
_reg(
    Method(
        "pinChatMessage",
        "lifecycle",
        {"message_id": MESSAGE_ID, "disable_notification": Bool()},
        required=("message_id",),
        response="True",
        message_id_fields=("message_id",),
        owner="bot_message",
    )
)
_reg(
    Method(
        "unpinChatMessage",
        "lifecycle",
        {"message_id": MESSAGE_ID},
        required=("message_id",),
        response="True",
        message_id_fields=("message_id",),
        owner="bot_message",
        notes="message_id is required here so ownership can be checked",
    )
)

# --------------------------------------------------------------------------
# Private chat topics (topic mode must be enabled in BotFather).


def _check_color(d, c, p):
    if "icon_color" in d and d["icon_color"] not in (
        7322096,
        16766590,
        13338331,
        9367192,
        16749490,
        16478047,
    ):
        raise _err(p, "choose one of the six Telegram forum topic icon colors")


def _topic_change(d, c, p):
    if not ("name" in d or "icon_custom_emoji_id" in d):
        raise _err(p, "include name or icon_custom_emoji_id")


_reg(
    Method(
        "createForumTopic",
        "topics",
        {
            "name": Str(min=1, max=128, nonblank=True),
            "icon_color": Int(),
            "icon_custom_emoji_id": Str(min=1, max=64),
        },
        required=("name",),
        post=_check_color,
        response="ForumTopic",
    )
)
_reg(
    Method(
        "editForumTopic",
        "topics",
        {
            "message_thread_id": Int(min=1),
            "name": Str(min=1, max=128, nonblank=True),
            "icon_custom_emoji_id": Str(max=64),
        },
        required=("message_thread_id",),
        post=_topic_change,
        response="True",
    )
)


# Gated and excluded
# --------------------------------------------------------------------------

GATED: dict[str, dict[str, str]] = {
    "answerCallbackQuery": {
        "reason": "answers button presses; belongs to the sender's callback receiver, not to an agent request",
        "needs": "callback receiver",
    },
    "sendChecklist": {
        "reason": "requires a connected business account; use a rich message with task-list items",
        "needs": "business connection",
    },
    "editMessageChecklist": {
        "reason": "requires a connected business account",
        "needs": "business connection",
    },
    "sendPaidMedia": {
        "reason": "spends Telegram Stars; needs an explicit commerce policy",
        "needs": "commerce policy",
    },
    "sendInvoice": {
        "reason": "payments; needs an explicit commerce policy and payment handling",
        "needs": "commerce policy",
    },
    "sendGift": {
        "reason": "spends Telegram Stars; needs an explicit commerce policy",
        "needs": "commerce policy",
    },
    "approveSuggestedPost": {"reason": "channel direct-message feature", "needs": "channel DM policy"},
    "declineSuggestedPost": {"reason": "channel direct-message feature", "needs": "channel DM policy"},
    "editEphemeralMessageText": {
        "reason": "ephemeral messages address other users",
        "needs": "ephemeral message policy",
    },
    "editEphemeralMessageMedia": {
        "reason": "ephemeral messages address other users",
        "needs": "ephemeral message policy",
    },
    "editEphemeralMessageCaption": {
        "reason": "ephemeral messages address other users",
        "needs": "ephemeral message policy",
    },
    "editEphemeralMessageReplyMarkup": {
        "reason": "ephemeral messages address other users",
        "needs": "ephemeral message policy",
    },
    "deleteEphemeralMessage": {
        "reason": "ephemeral messages address other users",
        "needs": "ephemeral message policy",
    },
}

EXCLUDED: dict[str, str] = {
    "sendChatJoinRequestWebApp": "belongs to a chat join-request flow, not to a developer DM",
    "unpinAllChatMessages": "would also clear pins the bot did not create; unpin single owned messages instead",
    "deleteMessageReaction": "group moderation method; not valid in private chats",
    "deleteAllMessageReactions": "group moderation method; not valid in private chats",
    "answerWidgetQuery": "widget queries are not supported",
}

SEND_METHODS_BOT_API_10_5 = (
    "sendMessage",
    "sendPhoto",
    "sendLivePhoto",
    "sendAudio",
    "sendDocument",
    "sendVideo",
    "sendAnimation",
    "sendVoice",
    "sendVideoNote",
    "sendWidget",
    "sendSharedWidget",
    "sendPaidMedia",
    "sendMediaGroup",
    "sendLocation",
    "sendVenue",
    "sendContact",
    "sendPoll",
    "sendChecklist",
    "sendDice",
    "sendMessageDraft",
    "sendChatAction",
    "sendChatJoinRequestWebApp",
    "sendGift",
    "sendSticker",
    "sendRichMessage",
    "sendRichMessageDraft",
    "sendInvoice",
    "sendGame",
)


# --------------------------------------------------------------------------
# Public interface
# --------------------------------------------------------------------------

_TOP_FIELDS = ("version", "op", "method", "params", "files")


def _clean_json(v: Any, path: str, depth: int = 0) -> Any:
    """Deep-copy a JSON-native value; refuse anything else."""
    if depth > MAX_JSON_DEPTH:
        raise _err(path, f"is nested deeper than {MAX_JSON_DEPTH} levels")
    if v is None:
        raise _err(path, "null is not allowed; omit the field instead")
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        if abs(v) >= 2**63:
            raise _err(path, "integer is out of range")
        return v
    if isinstance(v, float):
        if not math.isfinite(v):
            raise _err(path, "must be a finite number")
        return v
    if isinstance(v, str):
        try:
            v.encode("utf-8")
        except UnicodeEncodeError:
            raise _err(path, "is not valid Unicode text (lone surrogate)") from None
        if "\x00" in v:
            raise _err(path, "must not contain NUL characters")
        return v
    if isinstance(v, list):
        return [_clean_json(x, f"{path}[{i}]", depth + 1) for i, x in enumerate(v)]
    if isinstance(v, dict):
        out = {}
        for k, x in v.items():
            if not isinstance(k, str):
                raise _err(path, f"object keys must be strings, got {_tname(k)}")
            out[k] = _clean_json(x, f"{path}.{k}", depth + 1)
        return out
    raise _err(path, f"is not JSON data ({type(v).__name__})")


def _scan_forbidden(v: Any, path: str) -> None:
    if isinstance(v, dict):
        for k, x in v.items():
            if k in FORBIDDEN_FIELDS:
                raise _err(f"{path}.{k}", f"field not allowed: {FORBIDDEN_FIELDS[k]}")
            _scan_forbidden(x, f"{path}.{k}")
    elif isinstance(v, list):
        for i, x in enumerate(v):
            _scan_forbidden(x, f"{path}[{i}]")


def plan_method(data: dict) -> list[dict]:
    """Validate one typed method request and return its single plan step.

    ``data`` is ``{"version": 2, "op": "method", "method": <Telegram name>,
    "params": {...native Bot API JSON without chat_id...},
    "files": {"file0": "relative/path"}}``; ``version`` is optional and ``files``
    defaults to empty.  Uploads are referenced from ``params`` as
    ``"attach://file0"``.  Returns ``[{"method", "payload", "files"}]``.
    Raises ``ValueError`` on anything not explicitly supported.  Performs no I/O.
    """
    if not isinstance(data, dict):
        raise ValueError(f"request must be an object, got {_tname(data)}")
    data = _clean_json(data, "request")
    if len(json.dumps(data, ensure_ascii=False).encode("utf-8")) > MAX_REQUEST_BYTES:
        raise ValueError(
            f"request: larger than {MAX_REQUEST_BYTES} bytes; send big content as an attached file"
        )
    ver = data.get("version", SCHEMA_VERSION)
    if isinstance(ver, bool) or not isinstance(ver, int) or ver != SCHEMA_VERSION:
        raise _err(
            "request.version", f"unsupported version {ver!r}; this registry speaks version {SCHEMA_VERSION}"
        )
    op = data.get("op")
    if op != "method":
        raise _err(
            "request.op",
            f"unsupported op {op!r}; this planner only handles op 'method'"
            if op is not None
            else "required; use op 'method'",
        )
    for k in data:
        if k in FORBIDDEN_FIELDS:
            raise _err(f"request.{k}", f"field not allowed: {FORBIDDEN_FIELDS[k]}")
        if k not in _TOP_FIELDS:
            hint = difflib.get_close_matches(k, _TOP_FIELDS, n=1)
            extra = f" (did you mean '{hint[0]}'?)" if hint else ""
            raise _err(f"request.{k}", f"unknown field{extra}; allowed: {list(_TOP_FIELDS)}")
    name = data.get("method")
    if not isinstance(name, str) or not name:
        raise _err("request.method", "required: the Telegram method name, e.g. 'sendVideo'")
    if name in GATED:
        g = GATED[name]
        raise _err("request.method", f"{name} is gated ({g['reason']}); requires: {g['needs']}")
    if name in EXCLUDED:
        raise _err("request.method", f"{name} is excluded: {EXCLUDED[name]}")
    m = REGISTRY.get(name)
    if m is None:
        pool = list(REGISTRY) + list(GATED) + list(EXCLUDED)
        low = {x.lower(): x for x in pool}
        hint = [low[h] for h in difflib.get_close_matches(name.lower(), list(low), n=1)]
        extra = f" (did you mean '{hint[0]}'?)" if hint else ""
        raise _err(
            "request.method", f"unsupported method {name!r}{extra}; see capabilities() for the supported list"
        )

    params = data.get("params", {})
    if not isinstance(params, dict):
        raise _err("params", f"must be an object, got {_tname(params)}")
    _scan_forbidden(params, "params")

    files = data.get("files", {})
    if not isinstance(files, dict):
        raise _err("files", f"must be an object of name -> relative path, got {_tname(files)}")
    if len(files) > MAX_FILES:
        raise _err("files", f"declares {len(files)} files; the limit is {MAX_FILES}")
    for fname, path in files.items():
        if not _ATTACH_NAME_RE.fullmatch(fname):
            raise _err(f"files.{fname}", "file names must be 1-64 characters of A-Za-z0-9_")
        _check_rel_path(fname, path)

    ctx = _Ctx(name, dict(files))
    ctx.media_mode = m.media_mode
    payload = m.schema.check(params, ctx, "params")

    unused = [n for n in files if n not in ctx.used]
    if unused:
        raise _err(
            f"files.{unused[0]}",
            f"is declared but never referenced; use 'attach://{unused[0]}' in params or remove it",
        )
    return [{"method": name, "payload": payload, "files": {n: files[n] for n in files if n in ctx.used}}]


def callback_data(step: dict) -> list[str]:
    """Every callback_data value in a plan step's payload, in order.

    The sender uses it to register actions with its callback receiver.
    """
    found: list[str] = []

    def walk(x: Any) -> None:
        if isinstance(x, dict):
            for k, v in x.items():
                if k == "callback_data" and isinstance(v, str):
                    found.append(v)
                else:
                    walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(step.get("payload"))
    return found


def capabilities() -> dict:
    """JSON-serializable description of what ``plan_method`` accepts."""
    with _DEFS_LOCK:
        return _capabilities()


def _capabilities() -> dict:
    _DEFS.clear()
    coverage = {}
    for n in SEND_METHODS_BOT_API_10_5:
        coverage[n] = "supported" if n in REGISTRY else "gated" if n in GATED else "excluded"
    result = {
        "schema_version": SCHEMA_VERSION,
        "api_version": API_VERSION,
        "op": "method",
        "request": {
            "version": "optional, must be 2",
            "op": "method",
            "method": "Telegram method name (case-sensitive)",
            "params": "native Bot API JSON; no chat_id, from_chat_id or business/ephemeral/paid options",
            "files": "name -> relative workspace path; reference as 'attach://name' exactly once",
        },
        "step": {
            "method": "Telegram name",
            "payload": "native JSON including attach:// references",
            "files": "name -> relative path (only referenced ones)",
        },
        "sender_duties": [
            "inject chat_id (the pinned private chat) and from_chat_id for forward/copy",
            "resolve, limit and stream files; reject symlinks and out-of-root paths",
            "check message ownership via message_id_fields / message_ids_fields and message_scope",
            "own callback receiver for callback_data buttons and answerCallbackQuery",
            "state, retries, receipts, credentials",
        ],
        "methods": {n: m.describe() for n, m in REGISTRY.items()},
        "definitions": _DEFS,
        "gated": {n: dict(g) for n, g in GATED.items()},
        "excluded": dict(EXCLUDED),
        "forbidden_fields": dict(FORBIDDEN_FIELDS),
        "send_method_coverage": coverage,
        "limits": {
            "max_request_bytes": MAX_REQUEST_BYTES,
            "max_files": MAX_FILES,
            "text_chars": 4096,
            "caption_chars": 1024,
            "rich_chars": RICH_MAX_CHARS,
            "rich_blocks": RICH_MAX_BLOCKS,
            "rich_depth": RICH_MAX_DEPTH,
            "rich_media": RICH_MAX_MEDIA,
            "album_items": [2, 10],
            "callback_data_bytes": 64,
            "inline_buttons_total": 100,
            "inline_buttons_per_row": 8,
        },
    }
    return json.loads(json.dumps(result))  # detached, JSON-clean copy


__all__ = ["plan_method", "capabilities", "callback_data", "API_VERSION", "SCHEMA_VERSION"]
