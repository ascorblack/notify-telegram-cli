"""Offline tests for notify_methods: typed Telegram method planning.

Run: uv run --offline --no-project python -m unittest discover -s tests -p test_methods.py
"""

import copy
import json
import random
import socket
import sys
import unittest
from pathlib import Path
from unittest import mock

MODULE_DIR = Path(__file__).resolve().parent.parent
if str(MODULE_DIR) not in sys.path:
    sys.path.insert(0, str(MODULE_DIR))

import notify_methods as nm  # noqa: E402

FILE_ID = "AgACAgIAAxkBAAIBcGZ0"
BTN = {"inline_keyboard": [[{"text": "Open", "url": "https://example.com/run/1"}]]}

# One minimal valid request per supported method; the test below keeps this
# table in step with the registry.
FIXTURES = {
    "createForumTopic": ({"name": "Checkout"}, {}),
    "editForumTopic": ({"message_thread_id": 7, "name": "Checkout CI"}, {}),
    "sendMessage": ({"text": "Deploy finished"}, {}),
    "sendRichMessage": ({"rich_message": {"markdown": "**Done**"}}, {}),
    "sendPhoto": ({"photo": "attach://file0"}, {"file0": "artifacts/a.png"}),
    "sendLivePhoto": ({"live_photo": "attach://v", "photo": "attach://p"}, {"v": "a.mov", "p": "a.jpg"}),
    "sendVideo": ({"video": "attach://file0"}, {"file0": "artifacts/a.mp4"}),
    "sendAnimation": ({"animation": FILE_ID}, {}),
    "sendAudio": ({"audio": "attach://a"}, {"a": "a.mp3"}),
    "sendVoice": ({"voice": FILE_ID}, {}),
    "sendDocument": ({"document": "attach://d"}, {"d": "report.pdf"}),
    "sendVideoNote": ({"video_note": FILE_ID}, {}),
    "sendSticker": ({"sticker": FILE_ID}, {}),
    "sendMediaGroup": (
        {"media": [{"type": "photo", "media": "attach://a"}, {"type": "photo", "media": FILE_ID}]},
        {"a": "a.png"},
    ),
    "sendWidget": ({"html": "<b>ok</b>", "caption": "ok"}, {}),
    "sendSharedWidget": ({"widget_id": "w-1", "caption": "ok"}, {}),
    "sendLocation": ({"latitude": 52.5, "longitude": 13.4}, {}),
    "sendVenue": ({"latitude": 1, "longitude": 2, "title": "HQ", "address": "Main St"}, {}),
    "sendContact": ({"phone_number": "+1 555 0100", "first_name": "Ada"}, {}),
    "sendPoll": ({"question": "Ship?", "options": [{"text": "Yes"}, {"text": "No"}]}, {}),
    "sendDice": ({}, {}),
    "sendGame": ({"game_short_name": "tetris"}, {}),
    "sendChatAction": ({"action": "typing"}, {}),
    "sendMessageDraft": ({"draft_id": 1, "text": "Working"}, {}),
    "sendRichMessageDraft": ({"draft_id": 1, "rich_message": {"markdown": "Working"}}, {}),
    "forwardMessage": ({"message_id": 5}, {}),
    "forwardMessages": ({"message_ids": [5, 6]}, {}),
    "copyMessage": ({"message_id": 5}, {}),
    "copyMessages": ({"message_ids": [5, 6]}, {}),
    "editMessageText": ({"message_id": 5, "text": "new"}, {}),
    "editMessageCaption": ({"message_id": 5, "caption": "new"}, {}),
    "editMessageMedia": (
        {"message_id": 5, "media": {"type": "photo", "media": "attach://a"}},
        {"a": "a.png"},
    ),
    "editMessageLiveLocation": ({"message_id": 5, "latitude": 1, "longitude": 2}, {}),
    "stopMessageLiveLocation": ({"message_id": 5}, {}),
    "editMessageReplyMarkup": ({"message_id": 5, "reply_markup": BTN}, {}),
    "editMessageWidgetData": ({"message_id": 5, "public_data": "x"}, {}),
    "editSharedWidgetData": ({"widget_id": "w-1", "public_data": "x"}, {}),
    "stopPoll": ({"message_id": 5}, {}),
    "setMessageReaction": ({"message_id": 5, "reaction": [{"type": "emoji", "emoji": "\U0001f44d"}]}, {}),
    "deleteMessage": ({"message_id": 5}, {}),
    "deleteMessages": ({"message_ids": [5, 7]}, {}),
    "pinChatMessage": ({"message_id": 5}, {}),
    "unpinChatMessage": ({"message_id": 5}, {}),
}

SEND_METHODS = (
    "sendMessage sendPhoto sendLivePhoto sendAudio sendDocument sendVideo sendAnimation sendVoice sendVideoNote "
    "sendWidget sendSharedWidget sendPaidMedia sendMediaGroup sendLocation sendVenue sendContact sendPoll "
    "sendChecklist sendDice sendMessageDraft sendChatAction sendChatJoinRequestWebApp sendGift sendSticker "
    "sendRichMessage sendRichMessageDraft sendInvoice sendGame"
).split()


def req(method, params=None, files=None, **extra):
    d = {"version": 2, "op": "method", "method": method, "params": params or {}}
    if files:
        d["files"] = files
    d.update(extra)
    return d


class Base(unittest.TestCase):
    def ok(self, method, params=None, files=None, **extra):
        out = nm.plan_method(req(method, params, files, **extra))
        self.assertEqual(len(out), 1)
        return out[0]

    def bad(self, method_or_req, params=None, files=None, needle=None, **extra):
        d = method_or_req if isinstance(method_or_req, dict) else req(method_or_req, params, files, **extra)
        with self.assertRaises(ValueError) as cm:
            nm.plan_method(d)
        if needle:
            self.assertIn(needle, str(cm.exception))
        return str(cm.exception)


class RegistryTests(Base):
    def test_fixture_for_every_supported_method(self):
        self.assertEqual(set(FIXTURES), set(nm.REGISTRY))

    def test_every_fixture_plans_one_step(self):
        for name, (params, files) in FIXTURES.items():
            with self.subTest(name):
                step = self.ok(name, copy.deepcopy(params), files)
                self.assertEqual(step["method"], name)
                self.assertEqual(step["payload"], params)
                self.assertEqual(step["files"], files)
                self.assertNotIn("chat_id", step["payload"])

    def test_capabilities_is_json_and_stable(self):
        a = nm.capabilities()
        b = nm.capabilities()
        self.assertEqual(json.loads(json.dumps(a)), a)
        self.assertEqual(a, b)
        self.assertEqual(a["schema_version"], 2)
        self.assertEqual(a["api_version"], "10.5")
        self.assertEqual(set(a["methods"]), set(nm.REGISTRY))
        # mutating a result must not leak into the next one
        a["methods"].clear()
        self.assertTrue(nm.capabilities()["methods"])

    def test_all_28_send_methods_are_classified_once(self):
        caps = nm.capabilities()
        self.assertEqual(len(SEND_METHODS), 28)
        for name in SEND_METHODS:
            homes = [name in caps["methods"], name in caps["gated"], name in caps["excluded"]]
            self.assertEqual(sum(homes), 1, name)
            self.assertIn(name, caps["send_method_coverage"])
        for name in ("sendPaidMedia", "sendInvoice", "sendGift", "sendChecklist"):
            self.assertIn(name, caps["gated"])
        self.assertIn("sendChatJoinRequestWebApp", caps["excluded"])
        for name in set(caps["gated"]) | set(caps["excluded"]):
            self.assertNotIn(name, caps["methods"])

    def test_capabilities_describe_ownership_and_injection(self):
        m = nm.capabilities()["methods"]
        self.assertEqual(m["editMessageText"]["message_id_fields"], ["message_id"])
        self.assertEqual(m["editMessageText"]["message_scope"], "bot_message")
        self.assertEqual(m["deleteMessages"]["message_ids_fields"], ["message_ids"])
        self.assertEqual(m["copyMessage"]["inject"], ["chat_id", "from_chat_id"])
        self.assertEqual(m["sendMessage"]["inject"], ["chat_id"])
        self.assertEqual(m["editSharedWidgetData"]["inject"], [])
        self.assertIn("video", m["sendVideo"]["upload_fields"])
        self.assertEqual(m["sendMessage"]["upload_fields"], [])
        for name, info in m.items():
            self.assertIn("chat_id", nm.capabilities()["forbidden_fields"], name)
            self.assertNotIn("chat_id", info["fields"], name)
            self.assertNotIn("from_chat_id", info["fields"], name)

    def test_forbidden_fields_never_appear_in_any_schema(self):
        caps = nm.capabilities()
        banned = set(caps["forbidden_fields"])
        for name, info in caps["methods"].items():
            self.assertFalse(banned & set(info["fields"]), name)
        for name, d in caps["definitions"].items():
            self.assertFalse(banned & set(d.get("fields", {})), name)

    def test_docs_mention_every_supported_method(self):
        doc = (MODULE_DIR / "docs" / "methods.md").read_text(encoding="utf-8")
        for name in set(nm.REGISTRY) | set(nm.GATED) | set(nm.EXCLUDED):
            self.assertTrue(name in doc, f"docs/methods.md does not mention {name}")


class EnvelopeTests(Base):
    def test_version_is_optional_but_must_be_2(self):
        step = nm.plan_method({"op": "method", "method": "sendMessage", "params": {"text": "x"}})
        self.assertEqual(step[0]["payload"], {"text": "x"})
        self.bad(req("sendMessage", {"text": "x"}, version=3), needle="version")
        self.bad(req("sendMessage", {"text": "x"}, version=True), needle="version")
        self.bad(req("sendMessage", {"text": "x"}, version="2"), needle="version")

    def test_op_must_be_method(self):
        self.bad(
            {"op": "edit", "method": "sendMessage", "params": {"text": "x"}}, needle="unsupported op 'edit'"
        )
        self.bad({"method": "sendMessage", "params": {"text": "x"}}, needle="op")
        self.bad({"op": "report", "state": "ok", "summary": "x"}, needle="unsupported op")

    def test_top_level_unknown_and_forbidden(self):
        self.bad(req("sendMessage", {"text": "x"}, chat_id=1), needle="request.chat_id")
        self.bad(req("sendMessage", {"text": "x"}, parms={}), needle="unknown field")
        self.bad(req("sendMessage", {"text": "x"}, extra=1), needle="request.extra")

    def test_method_names(self):
        self.bad("sendMesage", {"text": "x"}, needle="did you mean 'sendMessage'")
        self.bad("sendmessage", {"text": "x"}, needle="unsupported method")
        self.bad("getMe", needle="unsupported method")
        self.bad("setWebhook", {"url": "https://x.y"}, needle="unsupported method")
        self.bad("banChatMember", needle="unsupported method")
        self.bad({"op": "method", "params": {}}, needle="request.method")
        self.bad({"op": "method", "method": 5}, needle="request.method")

    def test_gated_and_excluded_explain_themselves(self):
        self.assertIn("commerce", self.bad("sendInvoice", {}))
        self.assertIn("business", self.bad("sendChecklist", {}))
        self.assertIn("callback receiver", self.bad("answerCallbackQuery", {"callback_query_id": "1"}))
        self.assertIn("excluded", self.bad("sendChatJoinRequestWebApp", {}))
        self.assertIn("excluded", self.bad("unpinAllChatMessages", {}))

    def test_params_and_files_shapes(self):
        self.bad(req("sendMessage", params=[1]), needle="params")
        self.bad(
            {"op": "method", "method": "sendMessage", "params": {"text": "x"}, "files": ["a"]}, needle="files"
        )
        self.assertEqual(self.ok("sendDice")["payload"], {})
        self.bad({"op": "method", "method": "sendDice", "params": None}, needle="null")

    def test_not_a_dict(self):
        for bad in (None, [], "sendMessage", 3):
            with self.assertRaises(ValueError):
                nm.plan_method(bad)

    def test_non_json_values_are_rejected(self):
        self.bad("sendMessage", {"text": "x", "disable_notification": None}, needle="null")
        self.bad("sendMessage", {"text": "bad\x00"}, needle="NUL")
        self.bad("sendMessage", {"text": "bad\ud800"}, needle="Unicode")
        self.bad("sendLocation", {"latitude": float("nan"), "longitude": 1}, needle="finite")
        self.bad("sendMessage", {"text": ("tuple",)}, needle="not JSON")
        self.bad("sendMessage", {"text": {1: 2}}, needle="keys")

    def test_request_size_cap(self):
        self.bad("sendMessage", {"text": "x" * (nm.MAX_REQUEST_BYTES + 1)}, needle="larger than")

    def test_input_is_not_mutated_and_output_is_detached(self):
        d = req("sendMessage", {"text": "x", "reply_markup": BTN})
        before = copy.deepcopy(d)
        out = nm.plan_method(d)
        self.assertEqual(d, before)
        out[0]["payload"]["reply_markup"]["inline_keyboard"][0][0]["text"] = "changed"
        self.assertEqual(d, before)

    def test_no_io_during_planning(self):
        with (
            mock.patch("builtins.open", side_effect=AssertionError("open")),
            mock.patch.object(socket, "socket", side_effect=AssertionError("socket")),
            mock.patch("os.stat", side_effect=AssertionError("stat")),
        ):
            self.ok("sendVideo", {"video": "attach://f"}, {"f": "does/not/exist.mp4"})


class AddressSafetyTests(Base):
    def test_chat_ids_never_accepted(self):
        for method, params in (
            ("sendMessage", {"text": "x", "chat_id": 1}),
            ("copyMessage", {"message_id": 1, "from_chat_id": 1}),
            ("deleteMessage", {"message_id": 1, "chat_id": "@chan"}),
            ("sendMessage", {"text": "x", "reply_parameters": {"message_id": 1, "chat_id": 2}}),
            ("sendPoll", {"question": "q", "options": [{"text": "a"}], "chat_id": 1}),
        ):
            with self.subTest(method=method):
                self.bad(method, params, needle="not allowed")

    def test_unsafe_options_are_named(self):
        cases = {
            "business_connection_id": "business",
            "direct_messages_topic_id": "direct-message",
            "ephemeral_message_parameters": "ephemeral",
            "suggested_post_parameters": "suggested",
            "allow_paid_broadcast": "Stars",
        }
        for key, word in cases.items():
            with self.subTest(key):
                self.bad(
                    "sendMessage", {"text": "x", key: {} if key.endswith("parameters") else "1"}, needle=word
                )

    def test_nested_unsafe_keys_found_anywhere(self):
        self.bad(
            "sendRichMessage",
            {"rich_message": {"blocks": [{"type": "paragraph", "text": "x", "chat_id": 5}]}},
            needle="rich_message.blocks[0].chat_id",
        )
        self.bad(
            "sendMessage",
            {"text": "x", "reply_markup": {"inline_keyboard": [[{"text": "pay", "pay": True}]]}},
            needle="payment",
        )
        self.bad(
            "sendMessage", {"text": "x", "reply_parameters": {"ephemeral_message_id": 3}}, needle="ephemeral"
        )

    def test_reply_parameters_allow_native_replies_and_quotes(self):
        step = self.ok(
            "sendMessage",
            {
                "text": "x",
                "reply_parameters": {
                    "message_id": 7,
                    "quote": "excerpt",
                    "quote_position": 3,
                    "allow_sending_without_reply": True,
                },
            },
        )
        self.assertEqual(step["payload"]["reply_parameters"]["message_id"], 7)
        self.bad("sendMessage", {"text": "x", "reply_parameters": {"quote": "q"}}, needle="message_id")
        self.bad("sendMessage", {"text": "x", "reply_parameters": {"message_id": 0}}, needle=">= 1")
        self.bad(
            "sendMessage",
            {
                "text": "x",
                "reply_parameters": {"message_id": 1, "quote_parse_mode": "HTML", "quote_entities": []},
            },
            needle="mutually exclusive",
        )

    def test_thread_id_is_a_plain_positive_int(self):
        self.assertEqual(
            self.ok("sendMessage", {"text": "x", "message_thread_id": 12})["payload"]["message_thread_id"], 12
        )
        self.bad("sendMessage", {"text": "x", "message_thread_id": "12"}, needle="integer")
        self.bad("sendMessage", {"text": "x", "message_thread_id": 0}, needle=">= 1")

    def test_unsafe_inline_buttons_rejected(self):
        for key, value in (
            ("web_app", {"url": "https://a.b"}),
            ("login_url", {"url": "https://a.b"}),
            ("switch_inline_query", "q"),
            ("switch_inline_query_chosen_chat", {}),
            ("callback_game", {}),
            ("pay", True),
        ):
            with self.subTest(key):
                self.bad(
                    "sendMessage",
                    {"text": "x", "reply_markup": {"inline_keyboard": [[{"text": "b", key: value}]]}},
                    needle="not allowed",
                )

    def test_reply_keyboard_requests_rejected(self):
        for key in ("request_contact", "request_location", "request_users", "request_chat", "request_poll"):
            with self.subTest(key):
                self.bad(
                    "sendMessage",
                    {"text": "x", "reply_markup": {"keyboard": [[{"text": "b", key: True}]]}},
                    needle="not allowed",
                )

    def test_commerce_fields_rejected(self):
        self.bad("sendMessage", {"text": "x", "star_count": 5}, needle="commerce")
        self.bad("sendMessage", {"text": "x", "prices": []}, needle="commerce")

    def test_inline_message_and_user_addresses_rejected(self):
        self.bad("editMessageText", {"inline_message_id": "abc", "text": "x"}, needle="inline_message_id")
        self.bad("setMessageReaction", {"message_id": 1, "user_id": 5}, needle="user_id")

    def test_stop_buttons_on_drafts_rejected(self):
        self.bad("sendMessageDraft", {"draft_id": 1, "text": "x", "can_stop": True}, needle="receiver")

    def test_dangerous_urls_rejected(self):
        for url in (
            "javascript:alert(1)",
            "file:///etc/passwd",
            "ftp://example.com/x",
            "https://u:p@example.com/",
            "https://",
            "//example.com",
            "tg://login?token=1",
            "https://exa mple.com",
            "data:text/html,x",
        ):
            with self.subTest(url):
                self.bad(
                    "sendMessage",
                    {"text": "x", "reply_markup": {"inline_keyboard": [[{"text": "b", "url": url}]]}},
                )
        self.ok(
            "sendMessage",
            {"text": "x", "reply_markup": {"inline_keyboard": [[{"text": "b", "url": "tg://user?id=1"}]]}},
        )
        self.bad("sendMessage", {"text": "x", "link_preview_options": {"url": "file:///x"}})


class FileReferenceTests(Base):
    def test_attach_must_be_declared(self):
        self.bad("sendPhoto", {"photo": "attach://nope"}, {"file0": "a.png"}, needle="declares ['file0']")
        self.bad("sendPhoto", {"photo": "attach://file0"}, needle="declares nothing")

    def test_declared_files_must_be_used(self):
        self.bad("sendPhoto", {"photo": FILE_ID}, {"file0": "a.png"}, needle="never referenced")
        self.bad("sendPhoto", {"photo": "attach://a"}, {"a": "a.png", "b": "b.png"}, needle="files.b")

    def test_one_use_per_name(self):
        self.bad(
            "sendMediaGroup",
            {"media": [{"type": "photo", "media": "attach://a"}, {"type": "photo", "media": "attach://a"}]},
            {"a": "a.png"},
            needle="already used",
        )
        # two names may share a path
        step = self.ok(
            "sendMediaGroup",
            {"media": [{"type": "photo", "media": "attach://a"}, {"type": "photo", "media": "attach://b"}]},
            {"a": "a.png", "b": "a.png"},
        )
        self.assertEqual(step["files"], {"a": "a.png", "b": "a.png"})

    def test_bare_path_or_name_is_not_a_reference(self):
        msg = self.bad("sendPhoto", {"photo": "artifacts/a.png"}, {"file0": "artifacts/a.png"})
        self.assertIn("files", msg)
        msg = self.bad(
            "sendPhoto", {"photo": "reportfile"}, {"file0": "dir/reportfile"}, needle="attach://file0"
        )
        self.bad("sendPhoto", {"photo": "short"}, needle="not a usable")
        self.bad("sendPhoto", {"photo": "/etc/passwd"}, needle="not a usable")
        self.bad("sendPhoto", {"photo": "C:\\Users\\x.png"}, needle="not a usable")

    def test_path_rules(self):
        bad_paths = [
            "/etc/passwd",
            "../x.png",
            "a/../x.png",
            "a//b.png",
            "./a.png",
            "a/./b.png",
            "~/x.png",
            "C:/x.png",
            "a\\b.png",
            "",
            "file:///x.png",
            "https://x.y/a.png",
            "a/.git/config",
            ".env",
            ".env.local",
            "home/.ssh/id_rsa",
            "keys/server.pem",
            "x/id_ed25519",
            ".aws/credentials",
            "a/\x01b",
        ]
        for p in bad_paths:
            with self.subTest(p):
                self.bad("sendDocument", {"document": "attach://d"}, {"d": p})
        self.bad("sendDocument", {"document": "attach://d"}, {"d": 5}, needle="files.d")
        self.bad("sendDocument", {"document": "attach://d"}, {"bad name": "a.pdf"}, needle="file names")
        self.ok("sendDocument", {"document": "attach://d"}, {"d": "reports/2026/summary final.pdf"})

    def test_file_count_cap(self):
        files = {f"f{i}": f"a/{i}.png" for i in range(nm.MAX_FILES + 1)}
        self.bad("sendPhoto", {"photo": "attach://f0"}, files, needle="limit")

    def test_urls(self):
        self.ok("sendPhoto", {"photo": "https://example.com/a.png"})
        self.ok("sendPhoto", {"photo": "http://example.com/a.png?sig=abc"})
        for url in (
            "https://user:pw@example.com/a.png",
            "https://localhost/a.png",
            "https://127.0.0.1/a.png",
            "https://10.0.0.5/a.png",
            "https://intranet/a.png",
            "https://[::1]/a.png",
            "ftp://example.com/a",
            "https://exa mple.com/a.png",
        ):
            with self.subTest(url):
                self.bad("sendPhoto", {"photo": url})

    def test_thumbnail_is_upload_only(self):
        self.ok("sendVideo", {"video": FILE_ID, "thumbnail": "attach://t"}, {"t": "thumb.jpg"})
        self.bad("sendVideo", {"video": FILE_ID, "thumbnail": FILE_ID}, needle="thumbnail")
        self.bad(
            "sendVideo", {"video": FILE_ID, "thumbnail": "https://example.com/t.jpg"}, needle="thumbnail"
        )

    def test_unknown_fields_per_method(self):
        self.bad(
            "sendVideoNote", {"video_note": FILE_ID, "caption": "no caption here"}, needle="unknown field"
        )
        self.bad("sendPhoto", {"photo": FILE_ID, "supports_streaming": True}, needle="unknown field")
        self.bad("sendVoice", {"voice": FILE_ID, "show_caption_above_media": True}, needle="unknown field")
        self.bad(
            "sendRichMessage",
            {"rich_message": {"markdown": "x"}, "link_preview_options": {}},
            needle="unknown field",
        )


class MediaMethodTests(Base):
    def test_every_media_method_accepts_its_options(self):
        full = {
            "sendPhoto": {
                "photo": FILE_ID,
                "caption": "c",
                "parse_mode": "HTML",
                "show_caption_above_media": True,
                "has_spoiler": True,
            },
            "sendVideo": {
                "video": FILE_ID,
                "duration": 5,
                "width": 640,
                "height": 480,
                "cover": "attach://c",
                "thumbnail": "attach://t",
                "start_timestamp": 3,
                "supports_streaming": True,
                "has_spoiler": True,
                "caption": "c",
                "show_caption_above_media": True,
            },
            "sendAnimation": {
                "animation": FILE_ID,
                "duration": 2,
                "width": 10,
                "height": 10,
                "has_spoiler": True,
            },
            "sendAudio": {"audio": FILE_ID, "performer": "P", "title": "T", "duration": 60},
            "sendVoice": {"voice": FILE_ID, "duration": 4, "caption": "c"},
            "sendDocument": {"document": FILE_ID, "disable_content_type_detection": True, "caption": "c"},
            "sendVideoNote": {"video_note": FILE_ID, "length": 240, "duration": 10},
            "sendSticker": {"sticker": FILE_ID, "emoji": "\U0001f44d"},
            "sendLivePhoto": {"live_photo": FILE_ID, "photo": FILE_ID, "has_spoiler": True},
        }
        for method, params in full.items():
            files = {}
            if "cover" in params:
                files = {"c": "c.png", "t": "t.jpg"}
            with self.subTest(method):
                self.ok(method, params, files)

    def test_common_send_options(self):
        params = {
            "text": "x",
            "disable_notification": True,
            "protect_content": True,
            "message_effect_id": "5104841245755180586",
            "reply_markup": BTN,
        }
        self.assertEqual(self.ok("sendMessage", params)["payload"], params)
        self.bad("sendMessage", {"text": "x", "message_effect_id": "boom"}, needle="effect")
        self.bad("sendMessage", {"text": "x", "disable_notification": "yes"}, needle="true or false")

    def test_caption_rules(self):
        self.ok("sendPhoto", {"photo": FILE_ID, "caption": "x" * 1024})
        self.bad("sendPhoto", {"photo": FILE_ID, "caption": "x" * 1025}, needle="1024")
        self.bad(
            "sendPhoto",
            {"photo": FILE_ID, "caption": "x", "parse_mode": "HTML", "caption_entities": []},
            needle="mutually exclusive",
        )
        self.bad("sendPhoto", {"photo": FILE_ID, "caption": "x", "parse_mode": "BBCode"}, needle="parse_mode")
        # markup may push the raw string past the limit, but not past twice the limit
        self.ok("sendPhoto", {"photo": FILE_ID, "caption": "*" * 1500, "parse_mode": "MarkdownV2"})
        self.bad(
            "sendPhoto",
            {"photo": FILE_ID, "caption": "*" * 2100, "parse_mode": "MarkdownV2"},
            needle="after parsing",
        )

    def test_numeric_ranges(self):
        self.bad("sendVideo", {"video": FILE_ID, "duration": -1}, needle=">= 0")
        self.bad("sendVideo", {"video": FILE_ID, "width": 0}, needle=">= 1")
        self.bad("sendVideo", {"video": FILE_ID, "duration": 1.5}, needle="integer")
        self.bad("sendVideo", {"video": FILE_ID, "duration": True}, needle="integer")
        self.bad("sendVideoNote", {"video_note": FILE_ID, "length": 10000}, needle="<=")

    def test_live_photo_needs_both_parts(self):
        self.bad("sendLivePhoto", {"live_photo": FILE_ID}, needle="photo")
        self.bad("sendLivePhoto", {"photo": FILE_ID}, needle="live_photo")


class AlbumTests(Base):
    def photo(self, ref="attach://a"):
        return {"type": "photo", "media": ref}

    def test_mixed_visual_album_with_item_captions(self):
        files = {"a": "a.png", "b": "b.mp4", "c": "c.mov", "d": "c.jpg", "t": "t.jpg"}
        step = self.ok(
            "sendMediaGroup",
            {
                "media": [
                    {"type": "photo", "media": "attach://a", "caption": "one", "has_spoiler": True},
                    {
                        "type": "video",
                        "media": "attach://b",
                        "thumbnail": "attach://t",
                        "supports_streaming": True,
                    },
                    {"type": "live_photo", "media": "attach://c", "photo": "attach://d"},
                ],
                "disable_notification": True,
            },
            files,
        )
        self.assertEqual(set(step["files"]), set(files))

    def test_size_limits(self):
        self.bad("sendMediaGroup", {"media": [self.photo(FILE_ID)]}, needle="at least 2")
        self.bad("sendMediaGroup", {"media": [self.photo(FILE_ID)] * 11}, needle="at most 10")
        self.ok("sendMediaGroup", {"media": [self.photo(FILE_ID)] * 10})

    def test_document_and_audio_albums_are_uniform(self):
        doc = {"type": "document", "media": FILE_ID}
        aud = {"type": "audio", "media": FILE_ID}
        self.ok("sendMediaGroup", {"media": [doc, doc]})
        self.ok("sendMediaGroup", {"media": [aud, aud]})
        self.bad("sendMediaGroup", {"media": [doc, aud]}, needle="own kind")
        self.bad("sendMediaGroup", {"media": [doc, self.photo(FILE_ID)]}, needle="own kind")
        self.bad("sendMediaGroup", {"media": [self.photo(FILE_ID), aud]}, needle="own kind")

    def test_item_validation(self):
        self.bad(
            "sendMediaGroup",
            {"media": [self.photo(FILE_ID), {"type": "animation", "media": FILE_ID}]},
            needle="unsupported media type",
        )
        self.bad("sendMediaGroup", {"media": [self.photo(FILE_ID), {"type": "photo"}]}, needle="media")
        self.bad(
            "sendMediaGroup",
            {"media": [self.photo(FILE_ID), {"type": "photo", "media": FILE_ID, "bogus": 1}]},
            needle="media[1].bogus",
        )
        self.bad(
            "sendMediaGroup",
            {"media": [self.photo(FILE_ID), self.photo(FILE_ID)], "reply_markup": BTN},
            needle="reply_markup",
        )
        self.bad(
            "sendMediaGroup",
            {"media": [self.photo(FILE_ID), {"type": "photo", "media": FILE_ID, "caption": "x" * 1025}]},
            needle="1024",
        )


class KeyboardTests(Base):
    def test_callback_data_buttons_and_helper(self):
        step = self.ok(
            "sendMessage",
            {
                "text": "Retry?",
                "reply_markup": {
                    "inline_keyboard": [
                        [
                            {"text": "Retry", "callback_data": "retry:run-123", "style": "primary"},
                            {"text": "Keep paused", "callback_data": "pause:run-123"},
                        ],
                        [
                            {"text": "Logs", "url": "https://example.com/logs"},
                            {"text": "Copy ID", "copy_text": {"text": "run-123"}},
                        ],
                    ]
                },
            },
        )
        self.assertEqual(nm.callback_data(step), ["retry:run-123", "pause:run-123"])
        self.assertEqual(nm.callback_data({"payload": {"text": "x"}}), [])

    def test_callback_data_limits(self):
        self.ok(
            "sendMessage",
            {"text": "x", "reply_markup": {"inline_keyboard": [[{"text": "b", "callback_data": "a" * 64}]]}},
        )
        self.ok(
            "sendMessage",
            {
                "text": "x",
                "reply_markup": {"inline_keyboard": [[{"text": "b", "callback_data": "\u00e9" * 32}]]},
            },
        )
        self.bad(
            "sendMessage",
            {"text": "x", "reply_markup": {"inline_keyboard": [[{"text": "b", "callback_data": "a" * 65}]]}},
            needle="64",
        )
        self.bad(
            "sendMessage",
            {
                "text": "x",
                "reply_markup": {"inline_keyboard": [[{"text": "b", "callback_data": "\u00e9" * 33}]]},
            },
            needle="bytes",
        )
        self.bad(
            "sendMessage",
            {"text": "x", "reply_markup": {"inline_keyboard": [[{"text": "b", "callback_data": ""}]]}},
        )

    def test_button_needs_exactly_one_action(self):
        self.bad(
            "sendMessage",
            {"text": "x", "reply_markup": {"inline_keyboard": [[{"text": "b"}]]}},
            needle="exactly one",
        )
        self.bad(
            "sendMessage",
            {
                "text": "x",
                "reply_markup": {
                    "inline_keyboard": [[{"text": "b", "url": "https://a.b", "callback_data": "x"}]]
                },
            },
            needle="exactly one",
        )
        self.bad(
            "sendMessage",
            {
                "text": "x",
                "reply_markup": {
                    "inline_keyboard": [[{"text": "b", "callback_data": "x", "style": "rainbow"}]]
                },
            },
            needle="style",
        )

    def test_keyboard_shape_limits(self):
        row = [{"text": str(i), "callback_data": str(i)} for i in range(9)]
        self.bad("sendMessage", {"text": "x", "reply_markup": {"inline_keyboard": [row]}}, needle="at most 8")
        self.bad("sendMessage", {"text": "x", "reply_markup": {"inline_keyboard": []}}, needle="at least 1")
        self.bad("sendMessage", {"text": "x", "reply_markup": {"inline_keyboard": [[]]}}, needle="at least 1")
        many = [[{"text": "b", "callback_data": "x"}] for _ in range(101)]
        self.bad("sendMessage", {"text": "x", "reply_markup": {"inline_keyboard": many}}, needle="100")

    def test_reply_keyboard_remove_and_force_reply(self):
        self.ok(
            "sendMessage",
            {
                "text": "x",
                "reply_markup": {
                    "keyboard": [["Yes", {"text": "No", "style": "danger"}]],
                    "resize_keyboard": True,
                    "one_time_keyboard": True,
                },
            },
        )
        self.ok("sendMessage", {"text": "x", "reply_markup": {"remove_keyboard": True}})
        self.ok(
            "sendMessage",
            {"text": "x", "reply_markup": {"force_reply": True, "input_field_placeholder": "Reason"}},
        )
        self.bad("sendMessage", {"text": "x", "reply_markup": {"remove_keyboard": False}}, needle="true")
        self.bad("sendMessage", {"text": "x", "reply_markup": {}}, needle="inline_keyboard")
        self.bad("sendMessage", {"text": "x", "reply_markup": "keyboard"}, needle="object")

    def test_editing_accepts_only_inline_keyboards(self):
        self.ok("editMessageReplyMarkup", {"message_id": 3, "reply_markup": BTN})
        self.ok("editMessageReplyMarkup", {"message_id": 3})  # removes the keyboard
        self.bad(
            "editMessageReplyMarkup",
            {"message_id": 3, "reply_markup": {"remove_keyboard": True}},
            needle="inline",
        )
        self.bad(
            "editMessageText",
            {"message_id": 3, "text": "x", "reply_markup": {"keyboard": [["a"]]}},
            needle="inline",
        )

    def test_rich_buttons(self):
        step = self.ok(
            "sendRichMessage",
            {
                "rich_message": {
                    "blocks": [
                        {"type": "paragraph", "text": "Decide"},
                        {
                            "type": "buttons",
                            "align": "center",
                            "buttons": [
                                {"text": "Retry", "callback_data": "retry:1", "style": "primary"},
                                {
                                    "text": ["Open ", {"type": "bold", "text": "logs"}],
                                    "url": "https://example.com/x",
                                    "style": "link",
                                },
                            ],
                        },
                    ]
                }
            },
        )
        self.assertEqual(nm.callback_data(step), ["retry:1"])
        self.bad(
            "sendRichMessage",
            {
                "rich_message": {
                    "blocks": [
                        {"type": "buttons", "buttons": [{"text": "x", "web_app": {"url": "https://a.b"}}]}
                    ]
                }
            },
            needle="not allowed",
        )
        self.bad(
            "sendRichMessage",
            {"rich_message": {"blocks": [{"type": "buttons", "buttons": []}]}},
            needle="at least 1",
        )
        self.bad(
            "sendRichMessage",
            {
                "rich_message": {
                    "blocks": [{"type": "buttons", "buttons": [{"text": "x", "url": "https://a.b"}] * 9}]
                }
            },
            needle="at most 8",
        )


class TextTests(Base):
    def test_text_rules(self):
        self.ok("sendMessage", {"text": "x" * 4096})
        self.bad("sendMessage", {"text": "x" * 4097}, needle="4096")
        self.bad("sendMessage", {"text": ""}, needle="at least 1")
        self.bad("sendMessage", {"text": "   \n"}, needle="whitespace")
        self.bad("sendMessage", {}, needle="params.text")
        self.bad("sendMessage", {"text": 5}, needle="string")
        self.ok(
            "sendMessage",
            {"text": "\u041f\u0440\u0438\u0432\u0435\u0442 \u05e9\u05dc\u05d5\u05dd \U0001f680"},
        )

    def test_entities(self):
        self.ok(
            "sendMessage",
            {
                "text": "hello world",
                "entities": [
                    {"type": "bold", "offset": 0, "length": 5},
                    {"type": "text_link", "offset": 6, "length": 5, "url": "https://example.com"},
                    {"type": "pre", "offset": 0, "length": 3, "language": "py"},
                ],
            },
        )
        self.bad(
            "sendMessage",
            {"text": "x", "entities": [{"type": "text_link", "offset": 0, "length": 1}]},
            needle="url",
        )
        self.bad(
            "sendMessage",
            {
                "text": "x",
                "entities": [{"type": "text_mention", "offset": 0, "length": 1, "user": {"id": 1}}],
            },
            needle="type",
        )
        self.bad(
            "sendMessage",
            {"text": "x", "entities": [{"type": "bold", "offset": -1, "length": 1}]},
            needle=">= 0",
        )
        self.bad(
            "sendMessage",
            {"text": "x", "entities": [{"type": "bold", "offset": 0, "length": 1}], "parse_mode": "HTML"},
            needle="mutually exclusive",
        )

    def test_link_preview_only_where_documented(self):
        self.ok("sendMessage", {"text": "x", "link_preview_options": {"is_disabled": True}})
        self.ok(
            "editMessageText",
            {"message_id": 1, "text": "x", "link_preview_options": {"url": "https://example.com"}},
        )
        self.bad(
            "sendMessage",
            {"text": "x", "link_preview_options": {"prefer_small_media": True, "prefer_large_media": True}},
        )
        self.bad(
            "sendRichMessage",
            {"rich_message": {"markdown": "x"}, "link_preview_options": {"is_disabled": True}},
            needle="unknown field",
        )


class RichMessageTests(Base):
    def test_exactly_one_content_form(self):
        self.ok("sendRichMessage", {"rich_message": {"html": "<p>x</p>"}})
        self.ok("sendRichMessage", {"rich_message": {"blocks": [{"type": "paragraph", "text": "x"}]}})
        self.bad("sendRichMessage", {"rich_message": {}}, needle="exactly one")
        self.bad("sendRichMessage", {"rich_message": {"markdown": "x", "html": "x"}}, needle="exactly one")
        self.bad("sendRichMessage", {"rich_message": {"markdown": "x", "blocks": []}}, needle="exactly one")
        self.bad("sendRichMessage", {"rich_message": "x"}, needle="object")

    def test_options(self):
        step = self.ok(
            "sendRichMessage",
            {
                "rich_message": {
                    "markdown": "\u0645\u0631\u062d\u0628\u0627",
                    "is_rtl": True,
                    "skip_entity_detection": True,
                },
                "reply_markup": BTN,
            },
        )
        self.assertTrue(step["payload"]["rich_message"]["is_rtl"])

    def test_declared_media_via_tg_links(self):
        md = '![Chart](tg://photo?id=chart "Failing assertions")\n\n<tg://video?id=clip>'
        params = {
            "rich_message": {
                "markdown": md,
                "media": [
                    {"id": "chart", "media": {"type": "photo", "media": "attach://f0"}},
                    {"id": "clip", "media": {"type": "video", "media": FILE_ID}},
                ],
            }
        }
        step = self.ok("sendRichMessage", params, {"f0": "artifacts/chart.png"})
        self.assertEqual(step["files"], {"f0": "artifacts/chart.png"})

    def test_media_and_text_must_agree(self):
        self.bad(
            "sendRichMessage",
            {"rich_message": {"markdown": "![x](tg://photo?id=a)"}},
            needle="declares no such id",
        )
        self.bad(
            "sendRichMessage",
            {
                "rich_message": {
                    "markdown": "text",
                    "media": [{"id": "a", "media": {"type": "photo", "media": FILE_ID}}],
                }
            },
            needle="not referenced",
        )
        self.bad(
            "sendRichMessage",
            {
                "rich_message": {
                    "html": "<img src='tg://photo?id=a'>tg://photo?id=a",
                    "media": [
                        {"id": "a", "media": {"type": "photo", "media": FILE_ID}},
                        {"id": "a", "media": {"type": "photo", "media": FILE_ID}},
                    ],
                }
            },
            needle="unique",
        )
        self.bad(
            "sendRichMessage",
            {
                "rich_message": {
                    "blocks": [{"type": "paragraph", "text": "x"}],
                    "media": [{"id": "a", "media": {"type": "photo", "media": FILE_ID}}],
                }
            },
            needle="blocks carry their media",
        )
        self.bad(
            "sendRichMessage",
            {
                "rich_message": {
                    "markdown": "tg://photo?id=a",
                    "media": [{"id": "a", "media": {"type": "photo", "media": "attach://x"}}],
                }
            },
            needle="declares nothing",
        )

    def test_block_media_with_uploads(self):
        step = self.ok(
            "sendRichMessage",
            {
                "rich_message": {
                    "blocks": [
                        {
                            "type": "collage",
                            "blocks": [
                                {"type": "photo", "photo": {"type": "photo", "media": "attach://a"}},
                                {"type": "photo", "photo": {"type": "photo", "media": "attach://b"}},
                            ],
                            "caption": {"text": "Before and after", "credit": "CI"},
                        },
                        {"type": "document", "document": {"type": "document", "media": "attach://c"}},
                    ]
                }
            },
            {"a": "a.png", "b": "b.png", "c": "log.txt"},
        )
        self.assertEqual(set(step["files"]), {"a", "b", "c"})

    def test_block_catalogue(self):
        blocks = [
            {"type": "heading", "size": 2, "text": "Title"},
            {
                "type": "paragraph",
                "text": [
                    "a ",
                    {"type": "italic", "text": "b"},
                    {"type": "url", "text": "c", "url": "https://x.y"},
                    {"type": "mathematical_expression", "expression": "x^2"},
                    {"type": "custom_emoji", "custom_emoji_id": "5368324170671202286"},
                    {"type": "date_time", "text": "now", "unix_time": 1767000000},
                ],
            },
            {"type": "pre", "language": "python", "text": "print(1)"},
            {
                "type": "list",
                "items": [
                    {
                        "blocks": [{"type": "paragraph", "text": "task"}],
                        "has_checkbox": True,
                        "is_checked": True,
                    },
                    {"blocks": [{"type": "paragraph", "text": "next"}], "has_checkbox": True},
                ],
            },
            {"type": "blockquote", "credit": "me", "blocks": [{"type": "paragraph", "text": "q"}]},
            {"type": "expandable_blockquote", "blocks": [{"type": "paragraph", "text": "q"}]},
            {"type": "pullquote", "text": "q", "credit": "c"},
            {
                "type": "table",
                "is_bordered": True,
                "caption": "T",
                "cells": [
                    [
                        {"text": "Name", "is_header": True},
                        {"text": "Status", "is_header": True, "align": "center"},
                    ],
                    [{"text": "api"}, {"text": "ok", "colspan": 1}],
                ],
            },
            {
                "type": "details",
                "summary": "Failed assertions (2)",
                "is_open": True,
                "blocks": [{"type": "paragraph", "text": "x"}],
            },
            {
                "type": "map",
                "location": {"latitude": 1, "longitude": 2},
                "zoom": 10,
                "width": 300,
                "height": 200,
            },
            {"type": "mathematical_expression", "expression": "E=mc^2"},
            {"type": "divider"},
            {"type": "anchor", "name": "top"},
            {"type": "footer", "text": "run 123"},
            {
                "type": "slideshow",
                "blocks": [{"type": "photo", "photo": {"type": "photo", "media": FILE_ID}}],
            },
        ]
        self.ok("sendRichMessage", {"rich_message": {"blocks": blocks}})

    def test_block_errors(self):
        self.bad(
            "sendRichMessage",
            {"rich_message": {"blocks": [{"type": "paragrph", "text": "x"}]}},
            needle="did you mean 'paragraph'",
        )
        self.bad(
            "sendRichMessage",
            {"rich_message": {"blocks": [{"type": "heading", "text": "x", "size": 7}]}},
            needle="<= 6",
        )
        self.bad("sendRichMessage", {"rich_message": {"blocks": [{"type": "paragraph"}]}}, needle="text")
        self.bad(
            "sendRichMessage",
            {"rich_message": {"blocks": [{"type": "paragraph", "text": {"type": "blink", "text": "x"}}]}},
            needle="unsupported rich text type",
        )
        self.bad(
            "sendRichMessage",
            {
                "rich_message": {
                    "blocks": [
                        {"type": "paragraph", "text": {"type": "url", "text": "x", "url": "javascript:1"}}
                    ]
                }
            },
            needle="scheme",
        )
        self.bad(
            "sendRichMessage",
            {
                "rich_message": {
                    "blocks": [{"type": "paragraph", "text": {"type": "text_mention", "text": "x"}}]
                }
            },
            needle="unsupported rich text type",
        )
        self.bad(
            "sendRichMessage",
            {"rich_message": {"blocks": [{"type": "thinking", "text": "x"}]}},
            needle="only valid in sendRichMessageDraft",
        )
        self.bad(
            "sendRichMessage",
            {"rich_message": {"blocks": [{"type": "map", "location": {"latitude": 91, "longitude": 0}}]}},
            needle="<= 90",
        )

    def test_limits(self):
        self.ok("sendRichMessage", {"rich_message": {"markdown": "x" * 32768}})
        self.bad("sendRichMessage", {"rich_message": {"markdown": "x" * 32769}}, needle="32768")
        self.bad(
            "sendRichMessage",
            {
                "rich_message": {
                    "blocks": [
                        {"type": "paragraph", "text": "x" * 20000},
                        {"type": "paragraph", "text": "y" * 20000},
                    ]
                }
            },
            needle="32768",
        )
        many = [{"type": "divider"}] * 500
        self.ok("sendRichMessage", {"rich_message": {"blocks": many}})
        self.bad("sendRichMessage", {"rich_message": {"blocks": many + [{"type": "divider"}]}}, needle="500")
        # nested items count toward the 500
        nested = [{"type": "blockquote", "blocks": [{"type": "divider"}] * 300}] * 2
        self.bad("sendRichMessage", {"rich_message": {"blocks": nested}}, needle="500")

    def test_depth_limit(self):
        def nest(n):
            b = {"type": "paragraph", "text": "leaf"}
            for _ in range(n - 1):
                b = {"type": "blockquote", "blocks": [b]}
            return [b]

        self.ok("sendRichMessage", {"rich_message": {"blocks": nest(16)}})
        self.bad("sendRichMessage", {"rich_message": {"blocks": nest(17)}}, needle="deeper than 16")

    def test_media_count_limit(self):
        photo = {"type": "photo", "photo": {"type": "photo", "media": FILE_ID}}
        self.ok("sendRichMessage", {"rich_message": {"blocks": [photo] * 50}})
        self.bad("sendRichMessage", {"rich_message": {"blocks": [photo] * 51}}, needle="50 media")

    def test_drafts_take_file_ids_only(self):
        self.ok(
            "sendRichMessageDraft",
            {
                "draft_id": 3,
                "rich_message": {
                    "blocks": [
                        {"type": "thinking", "text": "Checking"},
                        {"type": "photo", "photo": {"type": "photo", "media": FILE_ID}},
                    ]
                },
            },
        )
        self.bad(
            "sendRichMessageDraft",
            {
                "draft_id": 3,
                "rich_message": {
                    "blocks": [{"type": "photo", "photo": {"type": "photo", "media": "attach://a"}}]
                },
            },
            {"a": "a.png"},
            needle="new uploads",
        )
        self.bad(
            "sendRichMessageDraft",
            {
                "draft_id": 3,
                "rich_message": {
                    "blocks": [
                        {"type": "photo", "photo": {"type": "photo", "media": "https://example.com/a.png"}}
                    ]
                },
            },
            needle="URLs",
        )
        self.bad(
            "sendRichMessageDraft", {"draft_id": 0, "rich_message": {"markdown": "x"}}, needle="non-zero"
        )
        self.bad("sendMessageDraft", {"draft_id": 0, "text": "x"}, needle="non-zero")
        self.ok("sendMessageDraft", {"draft_id": 4})  # empty draft shows the thinking placeholder


class PollTests(Base):
    opts = [{"text": "Retry"}, {"text": "Keep paused"}]

    def test_regular_and_quiz(self):
        self.ok(
            "sendPoll",
            {
                "question": "What next?",
                "options": self.opts,
                "is_anonymous": False,
                "allows_multiple_answers": True,
                "open_period": 3600,
                "description": "Pick",
            },
        )
        self.ok(
            "sendPoll",
            {
                "question": "Which?",
                "options": self.opts,
                "type": "quiz",
                "correct_option_ids": [0],
                "explanation": "Because",
                "explanation_parse_mode": "HTML",
            },
        )

    def test_quiz_rules(self):
        self.bad(
            "sendPoll", {"question": "q", "options": self.opts, "type": "quiz"}, needle="correct_option_ids"
        )
        self.bad(
            "sendPoll",
            {"question": "q", "options": self.opts, "type": "quiz", "correct_option_ids": [2]},
            needle="below 2",
        )
        self.bad(
            "sendPoll",
            {"question": "q", "options": self.opts, "type": "quiz", "correct_option_ids": [0, 1]},
            needle="allows_multiple_answers",
        )
        self.bad(
            "sendPoll",
            {
                "question": "q",
                "options": self.opts,
                "type": "quiz",
                "correct_option_ids": [1, 0],
                "allows_multiple_answers": True,
            },
            needle="increasing",
        )
        self.bad(
            "sendPoll", {"question": "q", "options": self.opts, "correct_option_ids": [0]}, needle="quiz"
        )
        self.bad("sendPoll", {"question": "q", "options": self.opts, "explanation": "x"}, needle="quiz")
        self.bad(
            "sendPoll",
            {
                "question": "q",
                "options": self.opts,
                "type": "quiz",
                "correct_option_ids": [0],
                "explanation": "a\nb\nc\nd",
            },
            needle="line feeds",
        )

    def test_limits_and_conflicts(self):
        self.bad("sendPoll", {"question": "q" * 301, "options": self.opts}, needle="300")
        self.bad("sendPoll", {"question": "q", "options": [{"text": "o"}] * 13}, needle="at most 12")
        self.bad("sendPoll", {"question": "q", "options": [{"text": "o" * 101}]}, needle="100")
        self.bad("sendPoll", {"question": "q", "options": []}, needle="at least 1")
        self.bad("sendPoll", {"question": "q", "options": ["a", "b"]}, needle="object")
        self.bad(
            "sendPoll",
            {"question": "q", "options": self.opts, "open_period": 3600, "close_date": 2000000000},
            needle="cannot be used together",
        )
        self.bad("sendPoll", {"question": "q", "options": self.opts, "open_period": 1}, needle=">= 5")
        self.bad(
            "sendPoll",
            {"question": "q", "options": self.opts, "allow_adding_options": True},
            needle="anonymous",
        )
        self.ok(
            "sendPoll",
            {"question": "q", "options": self.opts, "allow_adding_options": True, "is_anonymous": False},
        )
        self.bad(
            "sendPoll", {"question": "q", "options": self.opts, "country_codes": ["usa"]}, needle="alpha-2"
        )
        self.bad(
            "sendPoll",
            {"question": "q", "options": self.opts, "question_parse_mode": "HTML", "question_entities": []},
            needle="mutually exclusive",
        )

    def test_poll_media_uploads_are_tracked(self):
        step = self.ok(
            "sendPoll",
            {
                "question": "q",
                "options": [{"text": "a", "media": {"type": "photo", "media": "attach://a"}}, {"text": "b"}],
                "media": {"type": "video", "media": "attach://v"},
            },
            {"a": "a.png", "v": "v.mp4"},
        )
        self.assertEqual(set(step["files"]), {"a", "v"})
        self.bad(
            "sendPoll",
            {"question": "q", "options": self.opts, "media": {"type": "sticker", "media": FILE_ID}},
            needle="unsupported media type",
        )

    def test_stop_poll(self):
        self.ok("stopPoll", {"message_id": 9})
        self.bad("stopPoll", {}, needle="message_id")


class WidgetTests(Base):
    def test_widget_requires_text_equivalent(self):
        self.bad("sendWidget", {"html": "<b>x</b>"}, needle="caption")
        self.bad("sendWidget", {"html": "<b>x</b>", "caption": "  "}, needle="caption")
        step = self.ok(
            "sendWidget",
            {
                "html": "<b>x</b>",
                "caption": "x",
                "width": 300,
                "height": 200,
                "public_data": "p",
                "chat_data": "c",
                "is_shared": True,
            },
        )
        self.assertTrue(step["payload"]["is_shared"])

    def test_widget_safety(self):
        for html in (
            "<script src='https://evil.example/x.js'></script>",
            "<iframe src='x'></iframe>",
            '<img src="//evil.example/p.png">',
            "<style>@import 'x.css'</style>",
            "<script>fetch('/x')</script>",
            "<form action='/x'></form>",
            '<div style="background:url(https://evil.example/a.png)"></div>',
            "<script>new WebSocket('wss://x')</script>",
        ):
            with self.subTest(html):
                self.bad("sendWidget", {"html": html, "caption": "x"}, needle="self-contained")
        self.bad("sendWidget", {"html": "<b>x</b>", "caption": "x", "allow_queries": True}, needle="receiver")

    def test_widget_size_limits(self):
        self.bad("sendWidget", {"html": "x" * 32769, "caption": "x"}, needle="32768")
        rng = random.Random(7)
        noise = "".join(chr(rng.randrange(33, 126)) for _ in range(12000))  # incompressible enough
        self.bad("sendWidget", {"html": noise, "caption": "x"}, needle="compresses")
        self.bad("sendWidget", {"html": "<b>x</b>", "caption": "x", "public_data": "x" * 1025}, needle="1024")

    def test_shared_widgets(self):
        self.ok("sendSharedWidget", {"widget_id": "abc_123-x"})
        self.bad("sendSharedWidget", {"widget_id": "has space"}, needle="widget_id")
        self.ok("editSharedWidgetData", {"widget_id": "abc", "public_data": "", "cache_time": 60})
        self.bad(
            "editSharedWidgetData", {"widget_id": "abc", "public_data": "x", "cache_time": 1}, needle=">= 5"
        )
        self.bad("editMessageWidgetData", {"message_id": 1}, needle="public_data")


class LifecycleTests(Base):
    def test_edit_text_or_rich(self):
        self.ok("editMessageText", {"message_id": 5, "text": "x", "parse_mode": "HTML"})
        self.ok(
            "editMessageText",
            {
                "message_id": 5,
                "rich_message": {"blocks": [{"type": "paragraph", "text": "x"}]},
                "reply_markup": BTN,
            },
        )
        self.bad("editMessageText", {"message_id": 5}, needle="exactly one")
        self.bad(
            "editMessageText",
            {"message_id": 5, "text": "x", "rich_message": {"markdown": "x"}},
            needle="exactly one",
        )
        self.bad("editMessageText", {"text": "x"}, needle="message_id")
        self.bad("editMessageText", {"message_id": 5, "text": ""}, needle="at least 1")

    def test_edit_media_allows_upload_and_checks_types(self):
        step = self.ok(
            "editMessageMedia",
            {"message_id": 5, "media": {"type": "document", "media": "attach://d", "caption": "new"}},
            {"d": "report.pdf"},
        )
        self.assertEqual(step["files"], {"d": "report.pdf"})
        self.bad(
            "editMessageMedia",
            {"message_id": 5, "media": {"type": "sticker", "media": FILE_ID}},
            needle="unsupported media type",
        )
        self.bad("editMessageMedia", {"message_id": 5}, needle="media")

    def test_edit_caption_and_location(self):
        self.ok("editMessageCaption", {"message_id": 5, "caption": "c", "show_caption_above_media": True})
        self.ok("editMessageCaption", {"message_id": 5})
        self.ok(
            "editMessageLiveLocation",
            {"message_id": 5, "latitude": 1, "longitude": 2, "live_period": 0x7FFFFFFF, "heading": 90},
        )
        self.bad("editMessageLiveLocation", {"message_id": 5, "latitude": 1}, needle="longitude")

    def test_message_ids(self):
        for method in (
            "deleteMessage",
            "pinChatMessage",
            "unpinChatMessage",
            "stopPoll",
            "setMessageReaction",
        ):
            with self.subTest(method):
                self.bad(method, {"message_id": 0}, needle=">= 1")
                self.bad(method, {"message_id": "5"}, needle="integer")
                self.bad(method, {}, needle="message_id")
        self.bad("deleteMessages", {"message_ids": []}, needle="at least 1")
        self.bad("deleteMessages", {"message_ids": list(range(1, 102))}, needle="at most 100")
        self.bad("deleteMessages", {"message_ids": [1, 1]}, needle="duplicates")
        self.bad("deleteMessages", {"message_ids": [1, "2"]}, needle="integer")
        self.bad("deleteMessage", {"message_id": 2**31})

    def test_forward_and_copy(self):
        self.ok("forwardMessage", {"message_id": 3, "disable_notification": True, "video_start_timestamp": 4})
        self.bad("forwardMessages", {"message_ids": [6, 5]}, needle="increasing")
        self.bad("copyMessages", {"message_ids": [6, 5]}, needle="increasing")
        self.ok("copyMessages", {"message_ids": [5, 6], "remove_caption": True})
        step = self.ok(
            "copyMessage",
            {
                "message_id": 3,
                "caption": "new",
                "show_caption_above_media": True,
                "reply_markup": BTN,
                "reply_parameters": {"message_id": 2},
            },
        )
        self.assertNotIn("from_chat_id", step["payload"])
        self.bad("copyMessage", {"message_id": 3, "caption": "x" * 1025}, needle="1024")
        self.bad("forwardMessage", {"message_id": 3, "reply_markup": BTN}, needle="unknown field")

    def test_reactions(self):
        self.ok(
            "setMessageReaction",
            {"message_id": 3, "reaction": [{"type": "emoji", "emoji": "\U0001f525"}], "is_big": True},
        )
        self.ok("setMessageReaction", {"message_id": 3, "reaction": []})
        self.ok("setMessageReaction", {"message_id": 3})
        self.ok(
            "setMessageReaction",
            {
                "message_id": 3,
                "reaction": [{"type": "custom_emoji", "custom_emoji_id": "5368324170671202286"}],
            },
        )
        self.bad(
            "setMessageReaction",
            {"message_id": 3, "reaction": [{"type": "paid"}]},
            needle="unsupported reaction type",
        )
        self.bad(
            "setMessageReaction",
            {"message_id": 3, "reaction": [{"type": "emoji", "emoji": "a"}, {"type": "emoji", "emoji": "b"}]},
            needle="at most 1",
        )
        self.bad("deleteMessageReaction", {"message_id": 3}, needle="excluded")

    def test_pin_and_unpin(self):
        self.ok("pinChatMessage", {"message_id": 3, "disable_notification": True})
        self.bad("unpinChatMessage", {}, needle="message_id")
        self.bad("unpinAllChatMessages", {}, needle="excluded")

    def test_ownership_metadata_matches_methods(self):
        caps = nm.capabilities()["methods"]
        for name, info in caps.items():
            with self.subTest(name):
                fields = set(info["fields"])
                for f in info["message_id_fields"] + info["message_ids_fields"]:
                    self.assertIn(f, fields)
        for name in (
            "editMessageText",
            "editMessageCaption",
            "editMessageMedia",
            "stopPoll",
            "deleteMessage",
            "deleteMessages",
            "pinChatMessage",
            "unpinChatMessage",
            "editMessageReplyMarkup",
            "editMessageLiveLocation",
            "stopMessageLiveLocation",
            "editMessageWidgetData",
        ):
            self.assertEqual(caps[name]["message_scope"], "bot_message", name)
        for name, info in caps.items():
            if info["message_scope"] != "none":
                self.assertTrue(info["message_id_fields"] or info["message_ids_fields"], name)


class SpecializedTests(Base):
    def test_location_rules(self):
        self.ok(
            "sendLocation",
            {
                "latitude": 51.5,
                "longitude": -0.1,
                "horizontal_accuracy": 50,
                "live_period": 3600,
                "heading": 90,
                "proximity_alert_radius": 100,
            },
        )
        self.ok("sendLocation", {"latitude": 1, "longitude": 1, "live_period": 0x7FFFFFFF})
        self.bad("sendLocation", {"latitude": 91, "longitude": 0}, needle="<= 90")
        self.bad("sendLocation", {"latitude": 0, "longitude": -181}, needle=">= -180")
        self.bad("sendLocation", {"latitude": 0, "longitude": 0, "live_period": 59}, needle=">= 60")
        self.bad("sendLocation", {"latitude": 0, "longitude": 0, "live_period": 100000}, needle="between 60")
        self.bad("sendLocation", {"latitude": 0, "longitude": 0, "heading": 90}, needle="live_period")
        self.bad("sendLocation", {"latitude": "1", "longitude": 0}, needle="number")

    def test_contact_dice_chat_action_game(self):
        self.bad("sendContact", {"phone_number": "call me", "first_name": "A"}, needle="phone")
        self.bad(
            "sendContact",
            {"phone_number": "+15550100", "first_name": "A", "vcard": "x" * 2049},
            needle="2048",
        )
        self.ok("sendDice", {"emoji": "\U0001f3af"})
        self.bad("sendDice", {"emoji": "x"}, needle="one of")
        self.ok("sendChatAction", {"action": "upload_document"})
        self.bad("sendChatAction", {"action": "dancing"}, needle="one of")
        self.bad("sendChatAction", {"action": "typing", "disable_notification": True}, needle="unknown field")
        self.bad("sendGame", {"game_short_name": "a b"}, needle="game_short_name")
        self.bad("sendGame", {"game_short_name": "g", "reply_markup": BTN}, needle="unknown field")

    def test_venue(self):
        self.bad("sendVenue", {"latitude": 1, "longitude": 2, "title": "HQ"}, needle="address")


class RobustnessTests(Base):
    def test_random_garbage_only_raises_value_error(self):
        rng = random.Random(1234)
        atoms = [
            None,
            True,
            False,
            0,
            -1,
            7,
            2**70,
            1.5,
            float("inf"),
            "",
            "x",
            "attach://file0",
            "tg://photo?id=a",
            FILE_ID,
            "\x00",
            {},
            [],
            {"type": "photo"},
            {"type": "paragraph", "text": "x"},
            "https://example.com",
        ]

        def junk(depth=0):
            r = rng.random()
            if depth > 3 or r < 0.5:
                return rng.choice(atoms)
            if r < 0.75:
                return [junk(depth + 1) for _ in range(rng.randrange(4))]
            return {
                rng.choice(
                    [
                        "text",
                        "media",
                        "type",
                        "photo",
                        "rich_message",
                        "blocks",
                        "message_id",
                        "options",
                        "reply_markup",
                        "inline_keyboard",
                        "chat_id",
                        "x",
                    ]
                ): junk(depth + 1)
                for _ in range(rng.randrange(4))
            }

        methods = sorted(nm.REGISTRY)
        for _ in range(3000):
            data = {
                "op": "method",
                "method": rng.choice(methods),
                "params": junk(),
                "files": rng.choice([{}, {"file0": "a/b.png"}, junk()]),
            }
            try:
                nm.plan_method(data)
            except ValueError:
                pass

    def test_mutated_valid_requests_only_raise_value_error(self):
        rng = random.Random(99)
        for name, (params, files) in FIXTURES.items():
            for _ in range(60):
                p = copy.deepcopy(params)
                if p:
                    key = rng.choice(list(p))
                    p[key] = rng.choice(
                        [None, 0, "", [], {}, "attach://zzz", -5, "x" * 5000, [None], {"type": "x"}, True]
                    )
                try:
                    nm.plan_method(req(name, p, files))
                except ValueError:
                    pass

    def test_deep_nesting_is_refused_cleanly(self):
        x = "leaf"
        for _ in range(500):
            x = [x]
        self.bad("sendMessage", {"text": x}, needle="nested deeper")

    def test_error_messages_name_the_path(self):
        msg = self.bad(
            "sendRichMessage",
            {
                "rich_message": {
                    "blocks": [{"type": "list", "items": [{"blocks": [{"type": "paragraph", "text": 5}]}]}]
                }
            },
        )
        self.assertIn("params.rich_message.blocks[0].items[0].blocks[0].text", msg)


if __name__ == "__main__":
    unittest.main()
