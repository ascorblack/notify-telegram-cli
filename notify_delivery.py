"""Private recipient pinning, run revisions, typed receipts and serialized delivery."""

from __future__ import annotations

from contextlib import contextmanager, closing
from datetime import datetime
import copy
import json
import math
import os
import re
import sqlite3
import time

from notify_blocks import count_empty_blocks
from notify_methods import REGISTRY, callback_data
from notify_transport import (
    Rejection,
    build_json_request,
    build_multipart_request,
    call_telegram_json_method,
    compute_upload_timeout,
    digest,
    perform,
    redact,
)


class Journal:
    def __init__(self, db=None):
        self.db = db

    def get(self, key, default=None):
        row = self.db and self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (key, json.dumps(value)))


@contextmanager
def journal(directory, preview=False):
    """One writer per bot profile. Commit each in-flight marker *before* sending."""
    path = directory / "delivery.sqlite3"
    if path.is_symlink():
        raise ValueError("Unsafe delivery journal path.")
    if preview:
        if not path.exists():
            yield Journal()
        else:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                yield Journal(db)
        return
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # macOS flock and Windows byte-range locks conflict with SQLite's own locks.
    # Serialize senders on a separate inode, leaving the database readable.
    with _journal_lock(path.with_suffix(".lock")):
        if os.name != "nt":
            os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600))
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            yield Journal(db)


@contextmanager
def _journal_lock(path):
    if os.name == "nt":
        import msvcrt

        if path.is_symlink():
            raise ValueError("Unsafe delivery lock path.")
        with path.open("a+b") as stream:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def verify_identity(bot, chat, chat_id):
    if not isinstance(bot, dict) or not isinstance(chat, dict):
        raise ValueError("Missing bot or chat identity in Telegram response.")
    if not (bot.get("is_bot") is True and type(bot.get("id")) is int and bot["id"] > 0):
        raise ValueError("Cannot verify the bot identity.")
    if not (
        re.fullmatch("[1-9][0-9]*", chat_id)
        and chat.get("type") == "private"
        and str(chat.get("id")) == chat_id
        and chat_id != str(bot["id"])
    ):
        raise ValueError("Expected the configured developer’s numeric private chat ID.")


def pair(store, token, chat_id, opener, args):
    bot = call_telegram_json_method(token, "getMe", {}, opener, args.timeout, args.retries)["result"]
    chat = call_telegram_json_method(
        token, "getChat", {"chat_id": chat_id}, opener, args.timeout, args.retries
    )["result"]
    verify_identity(bot, chat, chat_id)
    previous = store.get("pair")
    identity = {"bot": bot["id"], "chat": chat_id, "credential": digest(token)}
    if previous and (previous["bot"], previous["chat"]) != (identity["bot"], chat_id):
        raise ValueError("A different bot or recipient is pinned. Use a separate trusted profile.")
    store.put("pair", identity)
    return {"ok": True, "paired": True, "sent": False, "bot": bot.get("username")}


def require_pair(store, token, chat_id):
    identity = store.get("pair")
    if not identity:
        raise ValueError("No paired developer. Check the configured private chat and run notify --pair.")
    if identity["chat"] != chat_id or identity["credential"] != digest(token):
        raise ValueError("The bot or recipient differs from the paired developer profile. Check settings.")
    return identity


def _buttons(payload):
    return [digest(value) for value in callback_data({"payload": payload})]


def poll_actions(store, token, chat_id, opener, args):
    """Explicit one-shot poll for a dedicated bot. Return data, never execute it."""

    def call(method, params):
        return call_telegram_json_method(token, method, params, opener, args.timeout, args.retries)["result"]

    if call("getWebhookInfo", {}).get("url"):
        raise ValueError("This bot uses a webhook. Do not start a second updates consumer.")
    updates = call(
        "getUpdates", {"offset": store.get("offset", 0), "allowed_updates": ["callback_query"], "timeout": 0}
    )
    actions = []
    for update in updates:
        if update["update_id"] < store.get("offset", 0):
            continue
        query = update.get("callback_query")
        if query:
            message = query.get("message") or {}
            chat = message.get("chat") or {}
            mid = message.get("message_id")
            key = f"message:{mid}"
            owner = store.get(key) or {}
            data = query.get("data")
            valid = (
                str(query.get("from", {}).get("id")) == chat_id
                and chat.get("type") == "private"
                and str(chat.get("id")) == chat_id
                and owner.get("expires", 0) > time.time()
                and isinstance(data, str)
                and digest(data) in owner.get("buttons", [])
            )
            try:
                call(
                    "answerCallbackQuery",
                    {"callback_query_id": query["id"], "text": "Received" if valid else "Not available"},
                )
            except Rejection as exc:
                # Telegram expires callbacks quickly; a stale one must not block the queue.
                if exc.code != 400:
                    raise
                valid = False
            if valid:
                store.put(key, {**owner, "buttons": []})
                actions.append({"message_id": mid, "action": data, "update_id": update["update_id"]})
        store.put("offset", update["update_id"] + 1)
    return {"ok": True, "sent": False, "actions": actions}


def _guard(store, step, preview):
    method, payload = step["method"], step["payload"]
    if "chat_id" in payload or "from_chat_id" in payload:
        raise ValueError("The destination is fixed by the paired profile.")
    if method in {"sendSharedWidget", "editSharedWidgetData"}:
        if not preview and not store.get("widget:" + digest(payload["widget_id"])):
            raise ValueError("Use a widget ID created by this paired profile.")
        return
    if method == "editForumTopic" and not preview and not store.get(f"topic:{payload['message_thread_id']}"):
        raise ValueError("Only topics created by this profile can be renamed.")
    if REGISTRY[method].owner == "bot_message":
        ids = payload.get("message_ids", [payload.get("message_id")])
        if not ids or any(type(mid) is not int or mid <= 0 for mid in ids):
            raise ValueError("An explicit message ID is required.")
        if not preview and not all(store.get(f"message:{mid}") for mid in ids):
            raise ValueError("Only messages recorded in this paired profile can be changed.")


def _file_ids(item):
    if isinstance(item, list):
        for child in item:
            yield from _file_ids(child)
    if isinstance(item, dict):
        for key, value in item.items():
            if key == "file_id" and isinstance(value, str):
                yield value
            elif key not in {"reply_to_message", "external_reply", "from", "chat", "pinned_message"}:
                yield from _file_ids(value)


def _accepted(store, step, result):
    method = step["method"]
    payload = step["payload"]
    messages = result if isinstance(result, list) else [result]
    ids = [
        m["message_id"]
        for m in messages
        if isinstance(m, dict) and type(m.get("message_id")) is int and m["message_id"] > 0
    ]
    part = {
        "method": method,
        "state": "accepted",
        "message_ids": ids,
        "file_ids": list(dict.fromkeys(_file_ids(result))),
    }
    if method == "editMessageReplyMarkup" and not ids:
        store.put(
            f"message:{payload['message_id']}", {"buttons": _buttons(payload), "expires": time.time() + 3600}
        )
    if method.startswith("deleteMessage"):
        for mid in payload.get("message_ids", [payload.get("message_id")]):
            store.put(f"message:{mid}", None)
    for mid in ids:
        key = f"message:{mid}"
        owner = store.get(key) or {}
        if (
            method in {"editMessageReplyMarkup", "editMessageText", "editMessageMedia"}
            or not method.startswith("edit")
            or "reply_markup" in payload
        ):
            owner = {"buttons": _buttons(payload), "expires": time.time() + 3600}
        store.put(key, owner or {"buttons": []})
    if isinstance(result, dict):
        if method == "createForumTopic" and result.get("message_thread_id"):
            store.put(f"topic:{result['message_thread_id']}", True)
        widget = (result.get("widget") or {}).get("id")
        if widget and method == "sendWidget":
            store.put("widget:" + digest(widget), True)
            part["widget_id"] = widget
        for field in ("message_thread_id", "media_group_id", "widget_id"):
            if field in result:
                part[field] = result[field]
        rich = result.get("rich_message") or {}
        if "blocks" in rich and (not rich["blocks"] or count_empty_blocks(rich["blocks"])):
            part["warning"] = "Telegram returned empty rich content. Inspect and edit this message."
    expected = method.startswith(("send", "forward", "copy")) and method not in {
        "sendChatAction",
        "sendMessageDraft",
        "sendRichMessageDraft",
    }
    count = len(payload["media"]) if method == "sendMediaGroup" else len(payload.get("message_ids", [1]))
    if expected and len(ids) < count:
        part["warning"] = "Accepted but missing usable message IDs. Do not replay automatically."
    return part


def _request(token, chat_id, step, args):
    method = step["method"]
    target = int(chat_id) if method in ("sendMessageDraft", "sendRichMessageDraft") else chat_id
    fields = {"chat_id": target, **step["payload"]}
    if not REGISTRY[method].chat_scoped:
        del fields["chat_id"]
    if REGISTRY[method].from_chat:
        fields["from_chat_id"] = chat_id
    if not step.get("files"):
        return build_json_request(token, method, fields), args.timeout
    size = sum(info["bytes"] for info in step["assets"].values())
    return (
        build_multipart_request(token, method, fields, step["files"], step["assets"]),
        compute_upload_timeout(args, size),
    )


def _plain_steps(step):
    """Preserve declared media as silent replies when rich messages are unavailable."""
    payload = step["payload"]
    body = step["fallback_text"]
    common = {k: v for k, v in payload.items() if k not in {"rich_message", "reply_markup"}}
    out = []
    for i in range(0, len(body), 4096):
        fields = {**common, "text": body[i : i + 4096]}
        if i:
            fields["disable_notification"] = True
        elif "reply_markup" in payload:
            fields["reply_markup"] = payload["reply_markup"]
        out.append({"method": "sendMessage", "payload": fields})
    for index, entry in enumerate(payload["rich_message"].get("media", [])):
        media = entry["media"]
        kind, source = media["type"], media["media"]
        common = {k: v for k, v in common.items() if k in {"protect_content", "message_thread_id"}}
        item = {
            "method": "send" + kind.title(),
            "payload": {**common, kind: source, "disable_notification": True},
            "reply_to_first": True,
        }
        if step.get("media_captions") and step["media_captions"][index]:
            item["payload"]["caption"] = step["media_captions"][index]
        if source.startswith("attach://"):
            key = source[9:]
            item.update(files={key: step["files"][key]}, assets={key: step["assets"][key]})
        out.append(item)
    return out


def _preview(steps, start, parts):
    requests = []
    for step in steps[start:]:
        fields = {"chat_id": "<chat_id>", **step["payload"]}
        if not REGISTRY[step["method"]].chat_scoped:
            del fields["chat_id"]
        if REGISTRY[step["method"]].from_chat:
            fields["from_chat_id"] = "<chat_id>"
        if step.get("reply_to_first"):
            ids = parts[0]["message_ids"] if parts else []
            fields["reply_parameters"] = {"message_id": ids[0] if ids else "<first_message_id>"}
        requests.append(
            {
                "method": step["method"],
                "payload": fields,
                "files": {k: v["bytes"] for k, v in step.get("assets", {}).items()},
            }
        )
    return redact(requests)


def _pace(store):
    remaining = store.get("next", 0) - time.time()
    if remaining > 5:
        raise Rejection(429, "Wait for the current chat cooldown.", math.ceil(remaining))
    if remaining > 0:
        time.sleep(remaining)


def apply_quiet_hours(steps, now=None):
    window = os.environ.get("NOTIFY_QUIET_HOURS")
    if not window:
        return
    hour = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"
    if not re.fullmatch(f"{hour}-{hour}", window):
        raise ValueError("Set NOTIFY_QUIET_HOURS to HH:MM-HH:MM in local time.")
    start, end = window.split("-")
    clock = (now or datetime.now()).strftime("%H:%M")
    if (start <= clock < end) or (start > end and (clock >= start or clock < end)):
        for step in steps:
            if "disable_notification" in REGISTRY[step["method"]].fields:
                step["payload"]["disable_notification"] = True


def _resolve_run(store, data, steps):
    if not data.get("run"):
        return None, {"parts": []}
    key = "run:" + digest([data.get("topic_id"), data["run"]])
    old = store.get(key, {})
    rev = data.get("revision", 1)
    content = digest([{k: v for k, v in s.items() if k != "files"} for s in steps])
    status = data["state"]
    if rev < old.get("revision", 0):
        raise ValueError("Stale run revision. Use the newest receipt.")
    if rev == old.get("revision"):
        if old["content"] != content or old["status"] != status:
            raise ValueError("Revision conflict. Increment revision when content changes.")
        return key, old
    if old.get("status") in {"succeeded", "recovered", "failed"} and status == "progress":
        raise ValueError("Progress cannot overwrite a terminal state. Start a new run.")
    if old.get("uncertain"):
        raise ValueError("Previous delivery is uncertain. Inspect the chat and start a new run.")
    anchor = old.get("anchor")
    if anchor and not store.get(f"message:{anchor}"):
        anchor = None
    if old.get("complete") and content == old["content"] and anchor and status == old["status"]:
        return key, {**old, "revision": rev}
    return key, {
        "parts": [],
        "revision": rev,
        "status": status,
        "content": content,
        "prior": anchor,
        "edit": bool(anchor and old.get("status") == status == "progress"),
        "plain": bool(anchor and old.get("plain") and old.get("status") == status == "progress"),
    }


def _apply_run(steps, record):
    prior = record.get("prior")
    if prior:
        fields = steps[0]["payload"]
        if record["edit"]:
            steps[0]["method"] = "editMessageText"
            for name in ("disable_notification", "protect_content", "message_thread_id", "reply_parameters"):
                fields.pop(name, None)
            fields["message_id"] = prior
        else:
            fields["reply_parameters"] = {"message_id": prior}
    if record.get("plain"):
        steps[:1] = _plain_steps(steps[0])
        if record.get("edit"):
            steps[0]["method"] = "editMessageText"


def deliver(store, steps, data, args, token=None, chat_id=None, opener=None):
    """Execute the exact planned steps in order, resuming only known rejections."""
    steps = copy.deepcopy(steps)
    key, record = _resolve_run(store, data, steps)
    parts = record["parts"]
    _apply_run(steps, record)
    apply_quiet_hours(steps)
    if not record.get("complete"):
        for step in steps[len(parts) :]:
            _guard(store, step, args.dry_run)
    if record.get("uncertain"):
        return _receipt(
            steps,
            record,
            False,
            {
                "state": "unknown",
                "index": len(parts),
                "method": steps[len(parts)]["method"],
                "error": "Inspect chat before retrying.",
            },
        )
    if args.dry_run:
        requests = _preview(steps, len(parts), parts)
        return {
            "ok": True,
            "sent": False,
            "state": "preview",
            "requests": requests,
            "media_sent": False,
            "followup_sent": False,
            "fallback_sent": False,
            "method": steps[0]["method"],
            "methods": [item["method"] for item in requests],
            "deduplicated": bool(record.get("complete")),
            "parts": parts,
            "notifications": sum(
                1
                for item in requests
                if not item["payload"].get("disable_notification")
                and item["method"].startswith(("send", "copy", "forward"))
                and item["method"] not in {"sendChatAction", "sendRichMessageDraft", "sendMessageDraft"}
            ),
        }
    if record.get("complete"):
        store.put(key, record)
        return _receipt(steps, record, True)

    def save():
        if key:
            store.put(key, record)

    while len(parts) < len(steps):
        i = len(parts)
        step = steps[i]
        method = step["method"]
        try:
            if step.get("reply_to_first"):
                if not parts[0]["message_ids"]:
                    raise Rejection(400, "No anchor ID. Inspect the accepted summary before retrying.")
                step["payload"]["reply_parameters"] = {"message_id": parts[0]["message_ids"][0]}
            _pace(store)
            request, timeout = _request(token, chat_id, step, args)
            record["uncertain"] = True
            save()
            store.put("next", time.time() + 1)
            result = perform(opener, request, timeout, args.retries)["result"]
            store.put("next", time.time() + 1)
            part = _accepted(store, step, result)
        except (OSError, ValueError) as exc:
            return _receipt(
                steps,
                record,
                False,
                {"state": "rejected", "method": method, "index": i, "error": redact(str(exc))},
            )
        except Rejection as exc:
            record["uncertain"] = exc.state == "unknown"
            if exc.code == 429:
                store.put("next", time.time() + (exc.delay or 1))
            if (
                method == "sendRichMessage"
                and step.get("fallback_text")
                and (
                    exc.code == 404
                    or (
                        exc.code == 400
                        and (
                            "method not found" in exc.detail.lower()
                            or "unknown method" in exc.detail.lower()
                            or step["payload"]["rich_message"].get("media")
                        )
                    )
                )
            ):
                record["plain"] = True
                steps[i : i + 1] = _plain_steps(step)
                if not key:
                    for j in range(len(steps) - 1, i, -1):
                        if steps[j]["method"] == "sendRichMessage" and steps[j].get("fallback_text"):
                            steps[j : j + 1] = _plain_steps(steps[j])
                save()
                continue
            save()
            failure = {"method": method, "index": i, "state": exc.state, "code": exc.code, "error": str(exc)}
            if exc.code == 429:
                failure["retry_after"] = exc.delay or 1
            return _receipt(steps, record, False, failure)
        parts.append(part)
        if i == 0 and part["message_ids"]:
            record["anchor"] = part["message_ids"][0]
        record["uncertain"] = False
        record["complete"] = len(parts) == len(steps)
        save()
    return _receipt(steps, record, False)


def _receipt(steps, record, duplicate, failure=None):
    accepted = record["parts"]
    methods = [part["method"] for part in accepted]
    ids = [mid for p in accepted for mid in p["message_ids"]]
    media = [
        m
        for m in methods
        if m
        in {
            "sendPhoto",
            "sendDocument",
            "sendMediaGroup",
            "sendVideo",
            "sendLivePhoto",
            "sendVoice",
            "sendVideoNote",
            "sendAudio",
            "sendAnimation",
            "sendSticker",
        }
    ]
    result = {
        "ok": failure is None,
        "sent": bool(accepted) and not duplicate,
        "state": "accepted" if not failure else "partial" if accepted else failure["state"],
        "deduplicated": duplicate,
        "parts": accepted + ([failure] if failure else []),
        "message_ids": ids,
        "method": steps[0]["method"],
        "methods": methods,
        "file_ids": [fid for p in accepted for fid in p["file_ids"]],
        "media_sent": bool(media),
        "album": "sendMediaGroup" in methods,
        "followup_sent": bool(media and any(m in ("sendMessage", "sendRichMessage") for m in methods)),
        "degraded_to_plain": bool(record.get("plain")),
        "fallback_sent": bool(steps[0].get("fallback")),
        "warnings": [p["warning"] for p in accepted if p.get("warning")],
    }
    if ids:
        result["message_id"] = ids[0]
    if "revision" in record:
        result["revision"] = record["revision"]
    if failure:
        result["error"] = failure["error"]
        result["retry_parts"] = [failure["index"]] if failure["state"] == "deferred" else []
    return result
