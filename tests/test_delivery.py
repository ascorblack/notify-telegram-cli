"""Private-profile integration tests. Every request goes to ScriptedAPI, never Telegram."""

from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

import notify_cli as cli
import notify_delivery as delivery
from notify_transport import MB, prepare


class ScriptedAPI:
    def __init__(self):
        self.calls = []
        self.answers = []

    def open(self, req, timeout):
        body = req.data if isinstance(req.data, bytes) else req.data.read()
        self.calls.append((req.full_url.split("/")[-1], body, timeout))
        if not self.answers:
            raise AssertionError("Unplanned API call: " + self.calls[-1][0])
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(json.dumps({"ok": True, "result": answer}).encode())

    def body(self, n=-1):
        return json.loads(self.calls[n][1])

    def methods(self):
        return [item[0] for item in self.calls]


def rejection(code, delay=None):
    body = {"ok": False, "error_code": code, "description": "Rejected"}
    if delay:
        body["parameters"] = {"retry_after": delay}
    return urllib.error.HTTPError(
        "https://example.invalid", code, "Rejected", {}, io.BytesIO(json.dumps(body).encode())
    )


def report(**kwargs):
    return {"op": "report", "run": "deploy/123", "state": "progress", "summary": "Building", **kwargs}


def method(name, /, **params):
    return {"op": "method", "method": name, "params": params}


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(d.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(d.name)
        self.directory = Path(d.name) / "private"
        self.api = ScriptedAPI()
        for context in (
            patch.dict(
                os.environ,
                {
                    "HOME": d.name,
                    "USERPROFILE": d.name,
                    "TELEGRAM_BOT_TOKEN": "fixture",
                    "TELEGRAM_CHAT_ID": "123",
                    "NOTIFY_INSTALL_CONFIG_DIR": str(self.directory),
                },
                clear=True,
            ),
            patch("socket.socket.connect", side_effect=AssertionError("no network")),
            patch("time.sleep"),
        ):
            self.addCleanup(context.stop)
            context.start()

    def invoke(self, data=None, *flags, code=0):
        output = io.StringIO()
        argv = ["--json-output", *flags]
        if data is not None:
            argv.extend(["--json", "-"])
        status = cli.main(
            argv,
            stdin=io.StringIO(json.dumps(data) if data is not None else ""),
            stdout=output,
            stderr=io.StringIO(),
            opener_factory=lambda _: self.api,
        )
        result = json.loads(output.getvalue())
        self.assertEqual(status, code, result)
        return result

    def pair(self):
        self.api.answers.extend([{"id": 7, "is_bot": True}, {"id": 123, "type": "private"}])
        self.assertTrue(self.invoke(None, "--pair")["paired"])
        self.assertEqual(self.api.methods(), ["getMe", "getChat"])
        self.api.calls.clear()

    def test_pair_requires_verified_private_type_and_matching_numeric_id(self):
        self.invoke(report(), code=2)
        self.assertEqual(self.api.calls, [])
        for kind, chat in (("group", 123), ("private", 12)):
            self.api.answers.extend([{"id": 7, "is_bot": True}, {"id": chat, "type": kind}])
            self.invoke(None, "--pair", code=2)
        self.api.answers.extend([{"id": 7, "is_bot": True}, {"id": 123, "type": "group"}])
        self.assertFalse(self.invoke(None, "--doctor", code=1)["ready_to_send"])
        self.assertNotIn("sendRichMessage", self.api.methods())

    def test_pin_blocks_env_override_and_rebinding(self):
        self.pair()
        for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
            with patch.dict(os.environ, {key: "789"}):
                self.invoke(report(), code=2)
        self.assertEqual(self.api.calls, [])
        self.api.answers.extend([{"id": 8, "is_bot": True}, {"id": 123, "type": "private"}])
        self.invoke(None, "--pair", code=2)
        if os.name != "nt":
            self.assertEqual((self.directory / "delivery.sqlite3").stat().st_mode & 0o777, 0o600)

    def test_progress_edit_then_terminal_reply_and_stale_rejection(self):
        self.pair()
        self.api.answers.extend([{"message_id": 41}, {"message_id": 41}, {"message_id": 42}])
        self.assertEqual(self.invoke(report())["message_id"], 41)
        self.assertTrue(self.api.body()["disable_notification"])
        self.assertTrue(self.invoke(report())["deduplicated"])
        self.invoke(report(summary="different"), code=2)
        second = report(revision=2, summary="Testing")
        preview = self.invoke(second, "--validate")
        self.assertEqual(preview["notifications"], 0)
        self.invoke(second)
        self.assertEqual(self.api.body(), {**preview["requests"][0]["payload"], "chat_id": "123"})
        self.assertEqual(self.api.body()["message_id"], 41)
        final = report(revision=3, state="succeeded", summary="Healthy")
        self.invoke(final)
        self.assertEqual(self.api.body()["reply_parameters"]["message_id"], 41)
        self.assertNotIn("disable_notification", self.api.body())
        self.invoke(second, code=2)
        self.invoke(report(revision=4), code=2)
        self.assertTrue(self.invoke(dict(final, revision=5))["deduplicated"])
        self.assertEqual(self.api.methods(), ["sendRichMessage", "editMessageText", "sendRichMessage"])
        db = (self.directory / "delivery.sqlite3").read_bytes()
        for word in (b"fixture", b"Building", b"Healthy", b"deploy/123"):
            self.assertNotIn(word, db)

    def test_sender_lock_is_separate_from_sqlite_and_allows_readers(self):
        with delivery.journal(self.directory) as writer:
            writer.put("marker", "committed")
            lock = self.directory / "delivery.lock"
            self.assertTrue(lock.is_file())
            self.assertFalse(lock.samefile(self.directory / "delivery.sqlite3"))
            with delivery.journal(self.directory, preview=True) as reader:
                self.assertEqual(reader.get("marker"), "committed")

    def test_concurrent_same_revision_sends_once(self):
        self.pair()
        self.api.answers.append({"message_id": 9})
        with ThreadPoolExecutor(4) as pool:
            receipts = list(pool.map(self.invoke, [report()] * 4))
        self.assertEqual(sum(x["deduplicated"] for x in receipts), 3)
        self.assertEqual(self.api.methods(), ["sendRichMessage"])

    def test_429_after_success_resumes_only_deferred_attachment(self):
        self.pair()
        data = report(attachments=[{"kind": "document", "file_id": "ABCD_1234"}])
        self.api.answers.extend(
            [{"message_id": 51}, rejection(429, 37), {"message_id": 52, "document": {"file_id": "doc_234"}}]
        )
        first = self.invoke(data, code=1)
        self.assertEqual(first["state"], "partial")
        self.assertEqual(first["message_ids"], [51])
        self.assertEqual(first["parts"][1]["retry_after"], 37)
        self.assertEqual(first["retry_parts"], [1])
        self.invoke(data, code=1)
        self.assertEqual(self.invoke(data, "--validate")["methods"], ["sendDocument"])
        with patch("time.time", return_value=9999999999):
            last = self.invoke(data)
        self.assertEqual(last["message_ids"], [51, 52])
        self.assertEqual(last["file_ids"], ["doc_234"])
        self.assertEqual(self.api.methods(), ["sendRichMessage", "sendDocument", "sendDocument"])
        self.assertEqual(self.api.body()["reply_parameters"], {"message_id": 51})
        self.assertTrue(self.api.body()["disable_notification"])

    def test_timeout_is_unknown_not_replayed(self):
        self.pair()
        self.api.answers.append(TimeoutError())
        for _ in range(2):
            self.assertEqual(self.invoke(report(), code=1)["state"], "unknown")
        self.invoke(report(revision=2), code=2)
        self.assertEqual(len(self.api.calls), 1)

    def test_preview_and_multipart_media_and_caption_schema(self):
        Path("one.png").write_bytes(b"IMAGE_1")
        Path("two.png").write_bytes(b"IMAGE_2")
        data = report(
            attachments=[{"kind": "photo", "path": f"{name}.png", "caption": name} for name in ("one", "two")]
        )
        before = self.invoke(data, "--dry-run")
        self.assertFalse(self.directory.exists())
        self.assertEqual(len(before["requests"]), 1)
        part = before["requests"][0]
        rich = part["payload"]["rich_message"]
        for i, name in enumerate(("one", "two")):
            self.assertEqual(rich["media"][i]["media"], {"type": "photo", "media": f"attach://file{i}"})
            self.assertIn(f'tg://photo?id=m{i} "{name}"', rich["markdown"])
        self.pair()
        self.api.answers.extend([rejection(429, 1), {"message_id": 6}])
        self.invoke(data, "--upload-timeout", "300")
        self.assertEqual(self.api.calls[0], self.api.calls[1])
        self.assertEqual(self.api.calls[0][2], 300)
        self.assertIn(json.dumps(rich, ensure_ascii=False).encode(), self.api.calls[0][1])
        self.assertIn(b"IMAGE_2", self.api.calls[0][1])

    def test_unsupported_article_plain_fallback_then_silent_evidence(self):
        self.pair()
        data = report(attachments=[{"kind": "photo", "file_id": "photo_123"}])
        self.api.answers.extend([rejection(404), {"message_id": 9}, {"message_id": 10}])
        result = self.invoke(data)
        self.assertTrue(result["degraded_to_plain"])
        self.assertEqual(result["message_ids"], [9, 10])
        self.assertEqual(self.api.methods(), ["sendRichMessage", "sendMessage", "sendPhoto"])
        self.assertTrue(self.invoke(data)["deduplicated"])
        self.assertTrue(self.api.body()["disable_notification"])

    def test_bad_assets_dont_contact_bot(self):
        self.pair()
        Path("secret.pem").write_bytes(b"secret")
        try:
            Path("shortcut").symlink_to("secret.pem")
            Path("shortcut_dir").symlink_to(".", target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:  # Windows without symlink privilege
                raise
        Path("folder").mkdir()
        with open("big.png", "wb") as stream:
            stream.truncate(10 * MB + 1)
        for name in (
            "secret.pem",
            "shortcut",
            "shortcut_dir/big.png",
            "folder",
            "../outside",
            "big.png",
            "missing",
        ):
            data = report(attachments=[{"kind": "photo", "path": name}])
            self.invoke(data, "--validate", code=2)
            self.invoke(data, code=2)
        for argv in (
            ["--message-file", "secret.pem"],
            ["--caption-file", "secret.pem", "--photo", "missing"],
            ["--quote", "shortcut", "message"],
            ["--json", "@shortcut"],
        ):
            self.invoke(None, *argv, code=2)
        self.assertFalse(self.api.calls)

    def test_markup_cannot_read_files_or_reinterpret_ids(self):
        self.pair()
        Path("image.png").write_bytes(b"PRIVATE BYTES")
        self.api.answers.extend([{"message_id": 1}, {"message_id": 2}])
        self.invoke(None, "```md\n![test](image.png)\n```")
        self.invoke(None, "![test](image.png)", code=2)
        self.invoke(None, "--file-id", "image.png")
        self.assertEqual(self.api.body()["document"], "image.png")
        self.assertFalse(any(b"PRIVATE BYTES" in body for _, body, _ in self.api.calls))

    def test_changed_after_preflight_refused(self):
        self.pair()
        Path("data.txt").write_text("original")
        steps = prepare(
            [{"method": "sendDocument", "payload": {"document": "attach://f"}, "files": {"f": "data.txt"}}]
        )
        Path("data.txt").write_text("modified")
        with delivery.journal(self.directory) as store:
            receipt = delivery.deliver(
                store, steps, {}, cli.build_parser().parse_args([]), "fixture", "123", self.api
            )
        self.assertFalse(receipt["ok"])
        self.assertFalse(self.api.calls)

    def test_album_all_ids_and_ownership(self):
        self.pair()
        self.api.answers.extend(
            [
                [
                    {"message_id": 3, "photo": [{"file_id": "p123"}]},
                    {"message_id": 4, "video": {"file_id": "v456"}},
                ],
                True,
            ]
        )
        result = self.invoke(
            method(
                "sendMediaGroup",
                media=[
                    {"type": "photo", "media": "https://example.com/a.jpg"},
                    {"type": "video", "media": "https://example.com/v.mp4"},
                ],
            )
        )
        self.assertEqual(result["message_ids"], [3, 4])
        self.assertEqual(result["file_ids"], ["p123", "v456"])
        self.invoke(method("deleteMessages", message_ids=[3, 9]), code=2)
        self.invoke(method("deleteMessages", message_ids=[3, 4]))
        self.invoke(method("editMessageText", message_id=4, text="New"), code=2)
        self.assertEqual(len(self.api.calls), 2)

    def test_reject_unsupported_inputs_as_json(self):
        for value in (
            {"op": "edit", "message": "do not send"},
            {"message": "hello", "chat_id": 9},
            method("sendMessage", text="hello", chat_id=22),
            {"op": "method", "method": "sendGift"},
            report(summary="x" * 33000),
        ):
            self.invoke(value, code=2)
        self.invoke(None, "--bad-flag", code=2)
        self.invoke(None, "--html", "<b>" + "x" * 4300 + "</b>", code=2)
        self.invoke(None, "--json", '{"message":"a","message":"b"}', code=2)
        self.assertEqual(self.api.calls, [])

    def test_redacted_preview_and_unavailable_readback(self):
        data = report(links=[{"label": "Details", "url": "https://example.com/job?signature=private"}])
        self.assertNotIn("signature", json.dumps(self.invoke(data, "--validate")))
        self.pair()
        self.api.answers.append(
            {"message_id": 5, "rich_message": {"blocks": [{"type": "paragraph", "text": ""}]}}
        )
        result = self.invoke(data)
        self.assertEqual(result["message_id"], 5)
        self.assertTrue(result["warnings"])
        self.assertTrue(self.invoke(data)["deduplicated"])

    def test_callback_paired_user_only_and_single_use(self):
        self.pair()
        self.api.answers.append({"message_id": 17})
        self.invoke(
            method(
                "sendMessage",
                text="Pick",
                reply_markup={"inline_keyboard": [[{"text": "Retry", "callback_data": "retry:17"}]]},
            )
        )

        def update(i, uid, data):
            return {
                "update_id": i,
                "callback_query": {
                    "id": str(i),
                    "from": {"id": uid},
                    "data": data,
                    "message": {"message_id": 17, "chat": {"type": "private", "id": 123}},
                },
            }

        self.api.answers.extend(
            [
                {"url": ""},
                [
                    update(1, 999, "retry:17"),
                    update(2, 123, "bad"),
                    update(3, 123, "retry:17"),
                    update(4, 123, "retry:17"),
                ],
                True,
                True,
                True,
                True,
            ]
        )
        self.assertEqual(
            self.invoke(None, "--poll-actions")["actions"],
            [{"message_id": 17, "action": "retry:17", "update_id": 3}],
        )
        self.api.answers.append({"url": "https://example.com/handler"})
        self.invoke(None, "--poll-actions", code=2)
        self.assertEqual(self.api.methods()[-1], "getWebhookInfo")

    def test_quiet_hours_cross_midnight_without_mutating_edits(self):
        from datetime import datetime

        with patch.dict(os.environ, {"NOTIFY_QUIET_HOURS": "22:00-08:00"}):
            for hour, quiet in ((8, False), (21, False), (22, True), (2, True)):
                steps = [{"method": name, "payload": {}} for name in ("sendRichMessage", "editMessageText")]
                delivery.apply_quiet_hours(steps, datetime(2026, 1, 2, hour))
                self.assertEqual(steps[0]["payload"].get("disable_notification", False), quiet)
                self.assertEqual(steps[1]["payload"], {})

    def test_topic_widget_and_copy_scoping(self):
        self.pair()
        self.api.answers.extend(
            [
                {"message_thread_id": 77, "name": "Build"},
                True,
                {"message_id": 6, "widget": {"id": "w1"}},
                True,
                {"message_id": 7},
            ]
        )
        topic = self.invoke(method("createForumTopic", name="Build"))
        self.assertEqual(topic["parts"][0]["message_thread_id"], 77)
        self.invoke(method("editForumTopic", message_thread_id=55, name="X"), code=2)
        self.invoke(method("editForumTopic", message_thread_id=77, name="Y"))
        self.invoke(method("sendWidget", html="<b>ok</b>", caption="ok", is_shared=True))
        self.invoke(method("editSharedWidgetData", widget_id="wrong", public_data="x"), code=2)
        self.invoke(method("editSharedWidgetData", widget_id="w1", public_data="y"))
        self.assertNotIn("chat_id", self.api.body())
        self.invoke(method("copyMessage", message_id=6))
        self.assertEqual(self.api.body()["from_chat_id"], self.api.body()["chat_id"])

    def test_every_typed_fixture_through_cli_preflight(self):
        if __package__:
            from .test_methods import FIXTURES
        else:
            from test_methods import FIXTURES
        for name, (params, files) in FIXTURES.items():
            with self.subTest(method=name):
                for path in files.values():
                    Path(path).parent.mkdir(parents=True, exist_ok=True)
                    Path(path).write_bytes(b"fixture")
                result = self.invoke(
                    {"op": "method", "method": name, "params": params, "files": files}, "--validate"
                )
                self.assertEqual(result["methods"], [name])
                self.assertFalse(result["sent"])
        self.assertFalse(self.api.calls)

    def test_photo_dimensions_and_thumbnail_preflight(self):
        png_header = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR"
        Path("wide.png").write_bytes(png_header + (1000).to_bytes(4, "big") + (5).to_bytes(4, "big"))
        self.invoke(report(attachments=[{"kind": "photo", "path": "wide.png"}]), "--validate", code=2)
        self.invoke(
            {
                "op": "method",
                "method": "sendVideo",
                "params": {"video": "video_123", "thumbnail": "attach://thumb"},
                "files": {"thumb": "wide.png"},
            },
            "--validate",
            code=2,
        )

    def test_spooled_upload_rewinds_after_short_explicit_rejection(self):
        self.pair()
        Path("large.txt").write_bytes(b"a" * (MB + 1))
        self.api.answers.extend([rejection(429, 1), {"message_id": 2}])
        self.invoke(None, "--file", "large.txt")
        self.assertEqual(len(self.api.calls), 2)
        self.assertGreater(len(self.api.calls[0][1]), MB)
        self.assertEqual(self.api.calls[0], self.api.calls[1])
