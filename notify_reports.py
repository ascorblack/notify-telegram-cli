"""Structured report renderer: facts in, a Telegram send plan out.

Pure standard library, no I/O, no network, no chat id. The caller (the
delivery layer) owns path checks, state, receipts, retries and HTTP.

    plan_report(data)    -> list of steps; raises ValueError for any invalid input
    report_schema()      -> JSON Schema (draft 2020-12) of the accepted input
    report_identity(data) -> run key, revision and policy facts for the state layer

Each step is a dict:

    {"method": "sendRichMessage" | "sendPhoto" | "sendVideo" | "sendAudio" | "sendDocument",
     "payload": {...},                      # Bot API fields without chat_id
     "files": {"file0": "relative/path"},  # optional; payload refers to attach://file0
     "fallback_text": "plain summary",     # literal text for a plain sendMessage
     "reply_to_first": True}               # only on follow-up steps

Step 0 is always the summary (sendRichMessage). Follow-up steps are silent
replies to it.
"""

from __future__ import annotations

import html
import ipaddress
import math
import re
import unicodedata
from pathlib import PurePosixPath
from urllib.parse import urlsplit

__all__ = [
    "REPORT_VERSION",
    "STATES",
    "LOCALES",
    "plan_report",
    "report_schema",
    "report_identity",
]

REPORT_VERSION = 2
STATES = ("progress", "succeeded", "failed", "blocked", "recovered")
KINDS = ("photo", "video", "audio", "document")

RICH_MESSAGE_LIMIT = 32768  # UTF-8 characters, Bot API rich message limit
MESSAGE_LIMIT = 4096  # sendMessage text (also the fallback budget)
CAPTION_LIMIT = 1024

MAX_SUMMARY = 500
MAX_TITLE = 120
MAX_PROJECT = 80
MAX_EVIDENCE = 10
MAX_EVIDENCE_LEN = 300
MAX_DECISION = 400
MAX_LINKS = 5
MAX_LABEL = 64
MAX_URL = 2000
MAX_METRICS = 30
MAX_METRIC_KEY = 40
MAX_METRIC_VALUE = 100
MAX_DETAIL_SECTIONS = 5
MAX_DETAIL_TEXT = 6000
MAX_DETAIL_TOTAL = 12000
MAX_ATTACHMENTS = 10
MAX_INLINE_PHOTOS_BY_DEFAULT = 4
MAX_PATH = 1024
MAX_RUN = 200
MAX_REVISION = 2**31 - 1
INLINE_METRICS = 3
INLINE_EVIDENCE = 3

_EMOJI = {"progress": "🔄", "succeeded": "✅", "failed": "❌", "blocked": "⛔", "recovered": "🟢"}

_TEXT: dict[str, dict[str, object]] = {
    "en": {
        "states": {
            "progress": "In progress",
            "succeeded": "Succeeded",
            "failed": "Failed",
            "blocked": "Blocked",
            "recovered": "Recovered",
        },
        "decision": "Decision",
        "details": "Details",
        "more_evidence": "More evidence",
        "metrics": "Metrics",
        "links": "Links",
        "attachment": "Attachment",
        "attachments": "Attachments",
        "image": "Image",
        "yes": "yes",
        "no": "no",
    },
    "ru": {
        "states": {
            "progress": "В процессе",
            "succeeded": "Успешно",
            "failed": "Ошибка",
            "blocked": "Заблокировано",
            "recovered": "Восстановлено",
        },
        "decision": "Решение",
        "details": "Подробности",
        "more_evidence": "Ещё факты",
        "metrics": "Метрики",
        "links": "Ссылки",
        "attachment": "Вложение",
        "attachments": "Вложения",
        "image": "Изображение",
        "yes": "да",
        "no": "нет",
    },
    "de": {
        "states": {
            "progress": "In Arbeit",
            "succeeded": "Erfolgreich",
            "failed": "Fehlgeschlagen",
            "blocked": "Blockiert",
            "recovered": "Wiederhergestellt",
        },
        "decision": "Entscheidung",
        "details": "Details",
        "more_evidence": "Weitere Belege",
        "metrics": "Kennzahlen",
        "links": "Links",
        "attachment": "Anhang",
        "attachments": "Anhänge",
        "image": "Bild",
        "yes": "ja",
        "no": "nein",
    },
    "es": {
        "states": {
            "progress": "En curso",
            "succeeded": "Completado",
            "failed": "Fallido",
            "blocked": "Bloqueado",
            "recovered": "Recuperado",
        },
        "decision": "Decisión",
        "details": "Detalles",
        "more_evidence": "Más evidencia",
        "metrics": "Métricas",
        "links": "Enlaces",
        "attachment": "Adjunto",
        "attachments": "Adjuntos",
        "image": "Imagen",
        "yes": "sí",
        "no": "no",
    },
    "fr": {
        "states": {
            "progress": "En cours",
            "succeeded": "Réussi",
            "failed": "Échec",
            "blocked": "Bloqué",
            "recovered": "Rétabli",
        },
        "decision": "Décision",
        "details": "Détails",
        "more_evidence": "Autres éléments",
        "metrics": "Métriques",
        "links": "Liens",
        "attachment": "Pièce jointe",
        "attachments": "Pièces jointes",
        "image": "Image",
        "yes": "oui",
        "no": "non",
    },
}
LOCALES = tuple(_TEXT)

_TOP_KEYS = frozenset(
    {
        "version",
        "op",
        "run",
        "revision",
        "state",
        "project",
        "title",
        "summary",
        "evidence",
        "decision",
        "metrics",
        "links",
        "details",
        "attachments",
        "locale",
        "silent",
        "topic_id",
        "protect_content",
    }
)
_RUN_KEYS = frozenset({"id", "key", "revision"})
_LINK_KEYS = frozenset({"label", "url"})
_ATTACHMENT_KEYS = frozenset({"kind", "path", "url", "file_id", "caption", "inline"})
_DETAIL_KEYS = frozenset({"title", "text"})

_RUN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+=-]*$")
_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,256}$")
_BAD_BIDI = frozenset("\u202a\u202b\u202c\u202d\u202e")


# ---------------------------------------------------------------- validation


def _fail(message: str) -> None:
    raise ValueError(message)


def _check_keys(obj: dict, allowed: frozenset, where: str) -> None:
    for key in obj:
        if not isinstance(key, str):
            _fail(f"{where}: keys must be strings")
    unknown = sorted(set(obj) - allowed)
    if unknown:
        _fail(f"{where}: unknown field(s) {', '.join(unknown)}; allowed: {', '.join(sorted(allowed))}")


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_chars(text: str, where: str, *, multiline: bool) -> None:
    for ch in text:
        cat = unicodedata.category(ch)
        if cat == "Cs":
            _fail(f"{where}: lone surrogate is not valid text")
        if cat == "Cc" and not (multiline and ch in "\n\t\r"):
            if ch in "\n\t\r":
                continue  # collapsed to a space for single-line fields
            _fail(f"{where}: control character U+{ord(ch):04X} is not allowed")
        if ch in _BAD_BIDI:
            _fail(f"{where}: bidirectional override U+{ord(ch):04X} is not allowed")


def _line(value: object, where: str, limit: int, *, required: bool = True) -> str:
    """A single-line text value: whitespace collapsed, length-checked."""
    if not isinstance(value, str):
        _fail(f"{where} must be a string")
    _check_chars(value, where, multiline=False)
    text = " ".join(value.split())
    if not text:
        if required:
            _fail(f"{where} must not be empty")
        return text
    if len(text) > limit:
        _fail(f"{where} is {len(text)} characters; the limit is {limit}")
    return text


def _block(value: object, where: str, limit: int) -> str:
    if not isinstance(value, str):
        _fail(f"{where} must be a string")
    _check_chars(value, where, multiline=True)
    text = value.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    text = "\n".join(line.rstrip() for line in text.split("\n")).strip()
    if not text:
        _fail(f"{where} must not be empty")
    if len(text) > limit:
        _fail(f"{where} is {len(text)} characters; the limit is {limit}")
    return text


def _bool(value: object, where: str) -> bool:
    if not isinstance(value, bool):
        _fail(f"{where} must be true or false")
    return value


def _url(value: object, where: str) -> str:
    if not isinstance(value, str):
        _fail(f"{where} must be a string")
    if not value or len(value) > MAX_URL:
        _fail(f"{where} must be 1..{MAX_URL} characters")
    if any(ch.isspace() or unicodedata.category(ch) in ("Cc", "Cs") for ch in value):
        _fail(f"{where} must not contain whitespace or control characters")
    try:
        parts = urlsplit(value)
        host = parts.hostname
        parts.port  # noqa: B018  (raises ValueError on a bad port)
    except ValueError:
        _fail(f"{where} is not a valid URL")
    if parts.scheme not in ("http", "https"):
        _fail(f"{where} must start with http:// or https://")
    if not host:
        _fail(f"{where} has no host")
    if "@" in parts.netloc:
        _fail(f"{where} must not carry credentials (user:password@)")
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        if host == "localhost" or host.endswith(".localhost") or "." not in host:
            _fail(f"{where} points at a local host that Telegram rejects")
    else:
        if not addr.is_global:
            _fail(f"{where} points at a local address that Telegram rejects")
    return value


def _rel_path(value: object, where: str) -> str:
    if not isinstance(value, str):
        _fail(f"{where} must be a string")
    if not value or len(value) > MAX_PATH:
        _fail(f"{where} must be 1..{MAX_PATH} characters")
    if value != value.strip():
        _fail(f"{where} must not start or end with whitespace")
    if any(unicodedata.category(ch) in ("Cc", "Cs") for ch in value):
        _fail(f"{where} must not contain control characters")
    if (
        "\\" in value
        or value.startswith(("/", "~"))
        or re.match(r"^[A-Za-z]:", value)
        or "://" in value
        or value.endswith("/")
    ):
        _fail(f"{where} must be a relative file path (got an absolute path, URL or directory)")
    parts = PurePosixPath(value).parts
    if not parts or ".." in parts:
        _fail(f"{where} must not contain '..'")
    normalized = str(PurePosixPath(value))
    if normalized == ".":
        _fail(f"{where} must name a file")
    return normalized


def _parse_run(data: dict) -> tuple[str | None, int]:
    run = data.get("run")
    top_revision = data.get("revision")
    revision: int | None = None
    key: str | None = None
    if run is not None:
        if isinstance(run, str):
            key = run
        elif isinstance(run, dict):
            _check_keys(run, _RUN_KEYS, "run")
            ids = [k for k in ("id", "key") if k in run]
            if len(ids) != 1:
                _fail("run must have exactly one of 'id' or 'key'")
            key = run[ids[0]]
            if "revision" in run:
                revision = run["revision"]
        else:
            _fail("run must be a string or an object {id, revision}")
        if not isinstance(key, str):
            _fail("run id must be a string")
        if not key or len(key) > MAX_RUN or not _RUN_RE.match(key):
            _fail(f"run id must match {_RUN_RE.pattern} and be at most {MAX_RUN} characters")
    if "revision" in data:
        if top_revision is None:
            _fail("revision must be an integer")
        if revision is not None and revision != top_revision:
            _fail("revision is given twice with different values")
        revision = top_revision
    if revision is None:
        revision = 1
    if not _is_int(revision) or not 1 <= revision <= MAX_REVISION:
        _fail(f"revision must be an integer from 1 to {MAX_REVISION}")
    if key is None and "revision" in data:
        _fail("revision needs a run")
    return key, revision


def _parse_metrics(value: object) -> list[tuple[str, str]]:
    if not isinstance(value, dict):
        _fail("metrics must be an object of name: value")
    if len(value) > MAX_METRICS:
        _fail(f"metrics has {len(value)} entries; the limit is {MAX_METRICS}")
    out: list[tuple[str, object]] = []
    for name, raw in value.items():
        if not isinstance(name, str):
            _fail("metrics names must be strings")
        key = _line(name, f"metrics key {name!r}", MAX_METRIC_KEY)
        where = f"metrics[{key!r}]"
        if isinstance(raw, bool):
            out.append((key, raw))
        elif _is_int(raw):
            out.append((key, str(raw)))
        elif isinstance(raw, float):
            if not math.isfinite(raw):
                _fail(f"{where} must be a finite number")
            out.append((key, format(raw, ".10g")))
        elif isinstance(raw, str):
            out.append((key, _line(raw, where, MAX_METRIC_VALUE)))
        else:
            _fail(f"{where} must be a string, number or boolean")
    return out  # type: ignore[return-value]


def _parse_links(value: object) -> list[tuple[str, str]]:
    if not isinstance(value, list):
        _fail("links must be an array of {label, url}")
    if len(value) > MAX_LINKS:
        _fail(f"links has {len(value)} entries; the limit is {MAX_LINKS}")
    out = []
    for i, item in enumerate(value):
        where = f"links[{i}]"
        if not isinstance(item, dict):
            _fail(f"{where} must be an object {{label, url}}")
        _check_keys(item, _LINK_KEYS, where)
        if "label" not in item or "url" not in item:
            _fail(f"{where} needs both label and url")
        out.append((_line(item["label"], f"{where}.label", MAX_LABEL), _url(item["url"], f"{where}.url")))
    return out


def _parse_details(value: object) -> list[tuple[str | None, str]]:
    items = [value] if isinstance(value, (str, dict)) else value
    if not isinstance(items, list):
        _fail("details must be a string or an array of strings / {title, text}")
    if not items:
        _fail("details must not be empty")
    if len(items) > MAX_DETAIL_SECTIONS:
        _fail(f"details has {len(items)} sections; the limit is {MAX_DETAIL_SECTIONS}")
    out: list[tuple[str | None, str]] = []
    for i, item in enumerate(items):
        where = f"details[{i}]" if isinstance(value, list) else "details"
        if isinstance(item, str):
            out.append((None, _block(item, where, MAX_DETAIL_TEXT)))
        elif isinstance(item, dict):
            _check_keys(item, _DETAIL_KEYS, where)
            if "text" not in item:
                _fail(f"{where} needs text")
            title = _line(item["title"], f"{where}.title", MAX_LABEL) if "title" in item else None
            out.append((title, _block(item["text"], f"{where}.text", MAX_DETAIL_TEXT)))
        else:
            _fail(f"{where} must be a string or {{title, text}}")
    if sum(len(t) for _, t in out) > MAX_DETAIL_TOTAL:
        _fail(f"details exceed {MAX_DETAIL_TOTAL} characters in total; attach a document instead")
    return out


def _parse_attachments(value: object) -> list[dict]:
    if not isinstance(value, list):
        _fail("attachments must be an array")
    if len(value) > MAX_ATTACHMENTS:
        _fail(f"attachments has {len(value)} entries; the limit is {MAX_ATTACHMENTS}")
    out = []
    for i, item in enumerate(value):
        where = f"attachments[{i}]"
        if not isinstance(item, dict):
            _fail(f"{where} must be an object")
        _check_keys(item, _ATTACHMENT_KEYS, where)
        kind = item.get("kind")
        if kind not in KINDS:
            _fail(f"{where}.kind must be one of {', '.join(KINDS)}")
        sources = [k for k in ("path", "url", "file_id") if k in item]
        if len(sources) != 1:
            _fail(f"{where} needs exactly one of path, url, file_id")
        src = sources[0]
        if src == "path":
            ref = _rel_path(item["path"], f"{where}.path")
        elif src == "url":
            ref = _url(item["url"], f"{where}.url")
            if not ref.startswith("https://"):
                _fail(f"{where}.url must be https:// (Telegram fetches it itself)")
        else:
            ref = item["file_id"]
            if not isinstance(ref, str) or not _FILE_ID_RE.match(ref):
                _fail(f"{where}.file_id must be a Telegram file id (8-256 of A-Z a-z 0-9 _ -)")
        caption = None
        if "caption" in item:
            caption = _line(item["caption"], f"{where}.caption", CAPTION_LIMIT)
        inline = _bool(item["inline"], f"{where}.inline") if "inline" in item else None
        out.append({"kind": kind, "source": src, "ref": ref, "caption": caption, "inline": inline})
    return out


def _parse(data: object) -> dict:
    if not isinstance(data, dict):
        _fail("report must be a JSON object")
    _check_keys(data, _TOP_KEYS, "report")
    if "version" in data and (not _is_int(data["version"]) or data["version"] != REPORT_VERSION):
        _fail(f"version must be the integer {REPORT_VERSION}")
    if "op" in data and data["op"] != "report":
        _fail("op must be 'report'")
    run, revision = _parse_run(data)
    state = data.get("state")
    if not isinstance(state, str) or state not in STATES:
        _fail(f"state must be one of {', '.join(STATES)}")
    if "summary" not in data:
        _fail("summary is required")
    locale = "en"
    if "locale" in data:
        raw = data["locale"]
        if not isinstance(raw, str):
            _fail("locale must be a string")
        locale = raw.replace("_", "-").split("-")[0].lower()
        if locale not in _TEXT:
            _fail(f"locale must be one of {', '.join(LOCALES)}")
    report = {
        "run": run,
        "revision": revision,
        "state": state,
        "locale": locale,
        "summary": _line(data["summary"], "summary", MAX_SUMMARY),
        "project": _line(data["project"], "project", MAX_PROJECT) if "project" in data else None,
        "title": _line(data["title"], "title", MAX_TITLE) if "title" in data else None,
        "evidence": [],
        "decision": None,
        "metrics": [],
        "links": [],
        "details": [],
        "attachments": [],
    }
    if "evidence" in data:
        ev = data["evidence"]
        if not isinstance(ev, list):
            _fail("evidence must be an array of strings")
        if len(ev) > MAX_EVIDENCE:
            _fail(f"evidence has {len(ev)} entries; the limit is {MAX_EVIDENCE}")
        report["evidence"] = [_line(x, f"evidence[{i}]", MAX_EVIDENCE_LEN) for i, x in enumerate(ev)]
    if "decision" in data:
        report["decision"] = _line(data["decision"], "decision", MAX_DECISION)
    if "metrics" in data:
        report["metrics"] = _parse_metrics(data["metrics"])
    if "links" in data:
        report["links"] = _parse_links(data["links"])
    if "details" in data:
        report["details"] = _parse_details(data["details"])
    if "attachments" in data:
        report["attachments"] = _parse_attachments(data["attachments"])
    # delivery options
    if "silent" in data:
        report["silent"] = _bool(data["silent"], "silent")
    else:
        report["silent"] = state == "progress"
    if "protect_content" in data:
        report["protect_content"] = _bool(data["protect_content"], "protect_content")
    else:
        report["protect_content"] = False
    topic = data.get("topic_id")
    if "topic_id" in data:
        if not _is_int(topic) or not 1 <= topic <= MAX_REVISION:
            _fail("topic_id must be a positive integer")
    report["topic_id"] = topic
    return report


# ------------------------------------------------------------------ escaping

_MD_ESCAPE = re.compile(r"[\\`*_\[\]()<>#|~$&!]")
_MD_LEAD = re.compile(r"^(?:([-+=:])|(\d+)([.)]))(?=\s|$)")


def _md(text: str) -> str:
    """Make dynamic text literal inside Telegram rich Markdown (CommonMark escapes)."""
    out = _MD_ESCAPE.sub(lambda m: "\\" + m.group(0), text)
    m = _MD_LEAD.match(out)
    if m:
        if m.group(1):
            out = "\\" + out
        else:
            n = len(m.group(2))
            out = out[:n] + "\\" + out[n:]
    return out


def _md_title(text: str) -> str:
    """A quoted image title: escape the quote and backslash only."""
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _fence(text: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"


# ------------------------------------------------------------------ rendering


def _heading(r: dict, t: dict) -> str:
    parts = [p for p in (r["project"], r["title"]) if p]
    return " · ".join(parts) if parts else t["states"][r["state"]]


def _metric_text(value: object, t: dict) -> str:
    if isinstance(value, bool):
        return str(t["yes"] if value else t["no"])
    return str(value)


def _step_sources(r: dict, inline_media: bool) -> tuple[list[dict], list[dict]]:
    inline: list[dict] = []
    standalone: list[dict] = []
    photos = 0
    for att in r["attachments"]:
        want = att["inline"]
        if want is None:
            if att["kind"] == "photo" and photos < MAX_INLINE_PHOTOS_BY_DEFAULT:
                want = True
            else:
                want = False
        if want and inline_media:
            if att["kind"] == "photo":
                photos += 1
            inline.append(att)
        else:
            standalone.append(att)
    return inline, standalone


def _media_ref(att: dict, files: dict[str, str]) -> str:
    if att["source"] == "path":
        name = f"file{len(files)}"
        files[name] = att["ref"]
        return f"attach://{name}"
    return att["ref"]


def _render_markdown(r: dict, t: dict, inline: list[dict], files: dict[str, str]) -> tuple[str, list[dict]]:
    state_label = t["states"][r["state"]]
    heading = _heading(r, t)
    blocks = [f"**{_EMOJI[r['state']]} {_md(heading)}**"]
    summary = _md(r["summary"])
    blocks.append(summary if heading == state_label else f"**{_md(state_label)}.** {summary}")

    shown = r["evidence"][:INLINE_EVIDENCE]
    extra_evidence = r["evidence"][INLINE_EVIDENCE:]
    if shown:
        blocks.append("\n".join(f"- {_md(x)}" for x in shown))
    if r["decision"]:
        blocks.append(f"**{_md(str(t['decision']))}:** {_md(r['decision'])}")

    metrics = r["metrics"]
    extra_metrics: list[tuple[str, object]] = []
    if metrics:
        if len(metrics) <= INLINE_METRICS:
            blocks.append(" · ".join(f"**{_md(k)}:** {_md(_metric_text(v, t))}" for k, v in metrics))
        else:
            extra_metrics = metrics

    media_entries: list[dict] = []
    for i, att in enumerate(inline):
        ident = f"m{i}"
        ref = _media_ref(att, files)
        media_entries.append(_rich_media_entry(ident, att["kind"], ref))
        alt = _md(_clip(att["caption"], 100) if att["caption"] else str(t["image"]))
        title = f' "{_md_title(att["caption"])}"' if att["caption"] else ""
        blocks.append(f"![{alt}](tg://{att['kind']}?id={ident}{title})")

    inner: list[str] = []
    if extra_evidence:
        inner.append(
            f"**{_md(str(t['more_evidence']))}**\n\n" + "\n".join(f"- {_md(x)}" for x in extra_evidence)
        )
    if extra_metrics:
        inner.append(
            f"**{_md(str(t['metrics']))}**\n\n"
            + "\n".join(f"- **{_md(k)}:** {_md(_metric_text(v, t))}" for k, v in extra_metrics)
        )
    for title, text in r["details"]:
        section = f"**{_md(title)}**\n\n" if title else ""
        inner.append(section + _fence(text))
    if inner:
        blocks.append(
            f"<details>\n<summary>{html.escape(str(t['details']), quote=False)}</summary>\n\n"
            + "\n\n".join(inner)
            + "\n\n</details>"
        )
    markdown = "\n\n".join(blocks)
    if len(markdown) > RICH_MESSAGE_LIMIT:
        _fail(f"rendered report is {len(markdown)} characters; the limit is {RICH_MESSAGE_LIMIT}")
    return markdown, media_entries


def _rich_media_entry(ident: str, kind: str, ref: str) -> dict:
    """InputRichMessageMedia: the one place that knows the declared-media shape.

    Referenced from Markdown as tg://<kind>?id=<ident>. Verify this shape
    against a supported server before relying on it (see docs/reports.md).
    """
    return {"id": ident, "media": {"type": kind, "media": ref}}


def _fallback_text(r: dict, t: dict, inline: list[dict]) -> str:
    state_label = str(t["states"][r["state"]])
    emoji = _EMOJI[r["state"]]
    head = f"{emoji} {state_label}"
    parts = [p for p in (r["project"], r["title"]) if p]
    if parts:
        head += " — " + " · ".join(parts)
    lines = [head, r["summary"]]
    for x in r["evidence"]:
        lines.append(f"• {x}")
    if r["decision"]:
        lines.append(f"{t['decision']}: {r['decision']}")
    if r["metrics"]:
        lines.append("; ".join(f"{k}: {_metric_text(v, t)}" for k, v in r["metrics"]))
    for att in inline:
        lines.append(f"{t['attachment']}: {att['caption'] or t['image']}")
    if r["links"]:
        lines.append(f"{t['links']}:")
        lines.extend(f"{label}: {url}" for label, url in r["links"])
    return _clip("\n".join(lines), MESSAGE_LIMIT)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _common(r: dict, payload: dict, *, silent: bool) -> dict:
    if silent:
        payload["disable_notification"] = True
    if r["protect_content"]:
        payload["protect_content"] = True
    if r["topic_id"] is not None:
        payload["message_thread_id"] = r["topic_id"]
    return payload


_SEND_METHOD = {"photo": "sendPhoto", "video": "sendVideo", "audio": "sendAudio", "document": "sendDocument"}


def plan_report(data: dict, *, inline_media: bool = True) -> list[dict]:
    """Validate a v2 report and plan the Telegram calls for it.

    Raises ValueError for any invalid input and performs no I/O. With
    inline_media=False every attachment becomes a follow-up step; the delivery
    layer can re-plan that way when Telegram rejects an inline media item, so
    the summary still arrives.
    """
    r = _parse(data)
    t = _TEXT[r["locale"]]
    inline, standalone = _step_sources(r, bool(inline_media))

    files: dict[str, str] = {}
    markdown, media = _render_markdown(r, t, inline, files)
    rich: dict[str, object] = {"markdown": markdown}
    if media:
        rich["media"] = media
    payload: dict[str, object] = {"rich_message": rich}
    if r["links"]:
        payload["reply_markup"] = {
            "inline_keyboard": [[{"text": label, "url": url}] for label, url in r["links"]]
        }
    _common(r, payload, silent=r["silent"])
    first: dict[str, object] = {
        "method": "sendRichMessage",
        "payload": payload,
        "fallback_text": _fallback_text(r, t, inline),
    }
    if inline:
        first["media_captions"] = [a["caption"] for a in inline]
    if files:
        first["files"] = files
    steps = [first]

    for att in standalone:
        step_files: dict[str, str] = {}
        ref = _media_ref(att, step_files)
        body: dict[str, object] = {att["kind"]: ref}
        if att["caption"]:
            body["caption"] = att["caption"]
        _common(r, body, silent=True)
        label = att["caption"] or (
            att["ref"].rsplit("/", 1)[-1] if att["source"] == "path" else str(t["attachment"])
        )
        step: dict[str, object] = {
            "method": _SEND_METHOD[att["kind"]],
            "payload": body,
            "fallback_text": _clip(f"{t['attachment']}: {label}", MESSAGE_LIMIT),
            "reply_to_first": True,
        }
        if step_files:
            step["files"] = step_files
        steps.append(step)
    return steps


def report_identity(data: dict) -> dict:
    """Facts the state layer needs: run key (or None), revision, state, silent policy.

    Raises ValueError for invalid input, like plan_report.
    """
    r = _parse(data)
    return {
        "run": r["run"],
        "revision": r["revision"],
        "state": r["state"],
        "silent": r["silent"],
        "topic_id": r["topic_id"],
        "protect_content": r["protect_content"],
        "locale": r["locale"],
    }


# -------------------------------------------------------------------- schema


def report_schema() -> dict:
    """JSON Schema (draft 2020-12) for the report input accepted by plan_report."""
    line = lambda n: {"type": "string", "minLength": 1, "maxLength": n}  # noqa: E731
    url = {"type": "string", "pattern": "^https?://[^\\s@/]+(?:[/?#]\\S*)?$", "maxLength": MAX_URL}
    run_id = {"type": "string", "pattern": _RUN_RE.pattern, "maxLength": MAX_RUN}
    revision = {"type": "integer", "minimum": 1, "maximum": MAX_REVISION, "default": 1}
    text_block = {"type": "string", "minLength": 1, "maxLength": MAX_DETAIL_TEXT}
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://example.invalid/notify-telegram/report-v2.json",
        "title": "Telegram report, version 2",
        "type": "object",
        "additionalProperties": False,
        "required": ["state", "summary"],
        "properties": {
            "version": {"const": REPORT_VERSION},
            "op": {"const": "report"},
            "run": {
                "oneOf": [
                    run_id,
                    {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {"id": run_id, "key": run_id, "revision": revision},
                        "oneOf": [{"required": ["id"]}, {"required": ["key"]}],
                    },
                ],
                "description": "Stable run key; an object may carry its revision.",
            },
            "revision": {**revision, "description": "Increasing revision of the run; needs run. Default 1."},
            "state": {"enum": list(STATES)},
            "project": line(MAX_PROJECT),
            "title": line(MAX_TITLE),
            "summary": line(MAX_SUMMARY),
            "evidence": {
                "type": "array",
                "maxItems": MAX_EVIDENCE,
                "items": line(MAX_EVIDENCE_LEN),
                "description": f"First {INLINE_EVIDENCE} are shown; the rest are collapsed.",
            },
            "decision": line(MAX_DECISION),
            "metrics": {
                "type": "object",
                "maxProperties": MAX_METRICS,
                "propertyNames": {"minLength": 1, "maxLength": MAX_METRIC_KEY},
                "additionalProperties": {
                    "oneOf": [
                        {"type": "string", "maxLength": MAX_METRIC_VALUE},
                        {"type": "number"},
                        {"type": "boolean"},
                    ]
                },
            },
            "links": {
                "type": "array",
                "maxItems": MAX_LINKS,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["label", "url"],
                    "properties": {"label": line(MAX_LABEL), "url": url},
                },
            },
            "details": {
                "oneOf": [
                    text_block,
                    {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["text"],
                        "properties": {"title": line(MAX_LABEL), "text": text_block},
                    },
                    {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": MAX_DETAIL_SECTIONS,
                        "items": {
                            "oneOf": [
                                text_block,
                                {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["text"],
                                    "properties": {"title": line(MAX_LABEL), "text": text_block},
                                },
                            ]
                        },
                    },
                ]
            },
            "attachments": {
                "type": "array",
                "maxItems": MAX_ATTACHMENTS,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["kind"],
                    "properties": {
                        "kind": {"enum": list(KINDS)},
                        "path": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": MAX_PATH,
                            "description": "Relative path; the delivery layer checks access.",
                        },
                        "url": {"type": "string", "pattern": "^https://", "maxLength": MAX_URL},
                        "file_id": {"type": "string", "pattern": _FILE_ID_RE.pattern},
                        "caption": line(CAPTION_LIMIT),
                        "inline": {
                            "type": "boolean",
                            "description": "Embed in the summary. Default: first photos only.",
                        },
                    },
                    "oneOf": [{"required": ["path"]}, {"required": ["url"]}, {"required": ["file_id"]}],
                },
            },
            "locale": {"enum": list(LOCALES), "default": "en"},
            "silent": {"type": "boolean", "description": "Default: true for progress, else false."},
            "topic_id": {"type": "integer", "minimum": 1},
            "protect_content": {"type": "boolean", "default": False},
        },
    }
