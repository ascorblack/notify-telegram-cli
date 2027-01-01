import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import notify_reports as nr  # noqa: E402
from notify_reports import plan_report, report_identity, report_schema  # noqa: E402

BASE = {"state": "succeeded", "summary": "Production is healthy."}
FID = "AgACAgIAAxkBAAIBQ2Zabcdef"


def rep(**extra):
    d = dict(BASE)
    d.update(extra)
    return d


def md(steps):
    return steps[0]["payload"]["rich_message"]["markdown"]


class MinimalReport(unittest.TestCase):
    def test_minimal_is_one_rich_step(self):
        steps = plan_report(BASE)
        self.assertEqual(len(steps), 1)
        step = steps[0]
        self.assertEqual(step["method"], "sendRichMessage")
        self.assertNotIn("chat_id", step["payload"])
        self.assertNotIn("files", step)
        self.assertNotIn("reply_to_first", step)
        self.assertNotIn("reply_markup", step["payload"])
        self.assertNotIn("disable_notification", step["payload"])
        self.assertEqual(list(step["payload"]["rich_message"]), ["markdown"])
        text = md(steps)
        self.assertTrue(text.startswith("**✅ Succeeded**"))
        self.assertIn("Production is healthy\\.".replace("\\.", "."), text)

    def test_json_serializable(self):
        steps = plan_report(
            rep(
                links=[{"label": "Logs", "url": "https://example.com/r/1"}],
                attachments=[{"kind": "photo", "path": "a/b.png"}, {"kind": "document", "path": "log.txt"}],
            )
        )
        json.dumps(steps, ensure_ascii=False)

    def test_version_and_op_optional_but_checked(self):
        plan_report(rep(version=2, op="report"))
        for bad in ({"version": 1}, {"version": "2"}, {"version": True}, {"op": "send"}, {"op": "edit"}):
            with self.assertRaises(ValueError, msg=bad):
                plan_report(rep(**bad))

    def test_input_not_mutated(self):
        data = rep(evidence=["a"], metrics={"k": 1})
        before = json.dumps(data, sort_keys=True)
        plan_report(data)
        self.assertEqual(json.dumps(data, sort_keys=True), before)


class Layout(unittest.TestCase):
    def test_header_project_title_and_label(self):
        text = md(plan_report(rep(project="Nightly deploy", title="Production")))
        self.assertTrue(text.startswith("**✅ Nightly deploy · Production**\n\n**Succeeded.** "))

    def test_summary_precedes_everything_else(self):
        text = md(plan_report(rep(evidence=["e1"], decision="Retry?", details="log", metrics={"a": 1})))
        order = [text.index(x) for x in ("Production is healthy", "e1", "Decision", "**a:**", "<details>")]
        self.assertEqual(order, sorted(order))

    def test_evidence_first_three_then_collapsed(self):
        text = md(plan_report(rep(evidence=["e1", "e2", "e3", "e4", "e5"])))
        head, _, rest = text.partition("<details>")
        for x in ("e1", "e2", "e3"):
            self.assertIn(f"- {x}", head)
        self.assertNotIn("e4", head)
        self.assertIn("- e4", rest)
        self.assertIn("More evidence", rest)

    def test_decision_and_blocked(self):
        text = md(plan_report(rep(state="blocked", summary="Paused.", decision="Retry the tests?")))
        self.assertIn("**⛔ Blocked**", text)
        self.assertIn("**Decision:** Retry the tests?", text)

    def test_metrics_inline_up_to_three(self):
        text = md(plan_report(rep(metrics={"Tests": 120, "Time": "4m", "Ok": True})))
        self.assertIn("**Tests:** 120 · **Time:** 4m · **Ok:** yes", text)
        self.assertNotIn("<details>", text)

    def test_metrics_more_than_three_collapse(self):
        text = md(plan_report(rep(metrics={"a": 1, "b": 2.5, "c": "x", "d": False})))
        head, _, rest = text.partition("<details>")
        self.assertNotIn("**a:**", head)
        self.assertIn("- **b:** 2.5", rest)
        self.assertIn("- **d:** no", rest)

    def test_details_literal_in_fence(self):
        log = "line1\n```\n</details>\n**bold** [x](y)"
        text = md(plan_report(rep(details=log)))
        self.assertIn("<summary>Details</summary>", text)
        self.assertIn("````\nline1\n```\n</details>\n**bold** [x](y)\n````", text)
        self.assertEqual(text.count("<details>"), 1)

    def test_details_sections_with_titles(self):
        text = md(plan_report(rep(details=[{"title": "Stderr *x*", "text": "boom"}, "plain"])))
        self.assertIn("**Stderr \\*x\\***", text)
        self.assertIn("```\nboom\n```", text)
        self.assertIn("```\nplain\n```", text)

    def test_details_single_object(self):
        text = md(plan_report(rep(details={"title": "T", "text": "body"})))
        self.assertIn("**T**", text)

    def test_phone_first_screen_has_no_machine_fields(self):
        text = md(plan_report(rep(run="deploy/1", revision=3, topic_id=5)))
        for x in ("deploy/1", "revision", "topic"):
            self.assertNotIn(x, text)


class Escaping(unittest.TestCase):
    def test_markup_is_literal(self):
        nasty = "*b* _i_ `c` [l](http://x) <b>h</b> # h | $x$ ~s~ ![i](tg://photo?id=z) &amp;"
        text = md(
            plan_report(
                rep(
                    summary=nasty,
                    title=nasty,
                    project=nasty,
                    evidence=[nasty],
                    decision=nasty,
                    metrics={nasty[:40]: nasty},
                )
            )
        )
        # no unescaped control characters survive in any dynamic run
        import re

        for ch in "*_`[]<>#|~$":
            for m in re.finditer(re.escape(ch), text):
                backslashes = 0
                i = m.start() - 1
                while i >= 0 and text[i] == "\\":
                    backslashes += 1
                    i -= 1
                if backslashes % 2 == 0:
                    # allowed only where the template itself uses it
                    ctx = text[max(0, m.start() - 3) : m.start() + 3]
                    self.assertTrue(ch in "*" and ("**" in ctx), (ch, ctx))

    def test_tg_scheme_cannot_be_injected(self):
        text = md(plan_report(rep(summary="![x](tg://photo?id=m0)")))
        self.assertNotIn("](tg://", text.replace("\\](", ""))

    def test_line_start_markers(self):
        self.assertEqual(nr._md("- item"), "\\- item")
        self.assertEqual(nr._md("1. item"), "1\\. item")
        self.assertEqual(nr._md("12) item"), "12\\) item")
        self.assertEqual(nr._md("+ x"), "\\+ x")
        self.assertEqual(nr._md("a\\b"), "a\\\\b")
        evidence = md(plan_report(rep(evidence=["- nested", "# head"])))
        self.assertIn("- \\- nested", evidence)
        self.assertIn("- \\# head", evidence)

    def test_whitespace_collapsed_no_injected_blocks(self):
        text = md(plan_report(rep(summary="one\n\n# two\n- three")))
        self.assertIn("one \\# two - three", text)

    def test_unicode_preserved(self):
        s = "Сборка прошла ✅ مرحبا 日本語 e\u0301"
        text = md(plan_report(rep(summary=s, locale="ru")))
        self.assertIn(s, text)

    def test_control_and_bidi_rejected(self):
        for bad in ("a\x00b", "a\x1bb", "a\u202eb", "a\ud800b", "a\x0bb"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                plan_report(rep(summary=bad))
        with self.assertRaises(ValueError):
            plan_report(rep(details="x\x00y"))

    def test_caption_title_quoting(self):
        steps = plan_report(
            rep(attachments=[{"kind": "photo", "path": "a.png", "caption": 'He said "hi" \\ [x]'}])
        )
        self.assertIn('"He said \\"hi\\" \\\\ [x]")', md(steps))


class Links(unittest.TestCase):
    def test_native_url_buttons(self):
        steps = plan_report(
            rep(
                links=[
                    {"label": "Open run #123", "url": "https://example.com/r?a=1&b=2"},
                    {"label": "Logs", "url": "http://ci.example.org/x"},
                ]
            )
        )
        kb = steps[0]["payload"]["reply_markup"]["inline_keyboard"]
        self.assertEqual(
            kb,
            [
                [{"text": "Open run #123", "url": "https://example.com/r?a=1&b=2"}],
                [{"text": "Logs", "url": "http://ci.example.org/x"}],
            ],
        )
        self.assertNotIn("example.com", md(steps))
        self.assertIn("Logs:", steps[0]["fallback_text"])
        self.assertIn("https://example.com/r?a=1&b=2", steps[0]["fallback_text"])

    def test_bad_links(self):
        bad = [
            "ftp://example.com/x",
            "javascript:alert(1)",
            "https://user:pw@example.com/",
            "https://localhost/x",
            "https://127.0.0.1/x",
            "https://intranet/x",
            "https:///x",
            "https://exa mple.com",
            "example.com",
            "https://example.com:99999/",
            "https://a.example.com/\x00",
        ]
        for url in bad:
            with self.assertRaises(ValueError, msg=url):
                plan_report(rep(links=[{"label": "x", "url": url}]))

    def test_link_shape(self):
        for links in (
            "https://example.com",
            ["https://example.com"],
            [{"url": "https://example.com"}],
            [{"label": "x", "url": "https://example.com", "extra": 1}],
            [{"label": "", "url": "https://e.com"}],
            [{"label": "x", "url": "https://e.com"}] * 6,
        ):
            with self.assertRaises(ValueError, msg=links):
                plan_report(rep(links=links))


class Attachments(unittest.TestCase):
    def test_photo_inline_with_declared_media(self):
        steps = plan_report(
            rep(
                attachments=[
                    {"kind": "photo", "path": "artifacts/shot.png", "caption": "Production after deploy"}
                ]
            )
        )
        self.assertEqual(len(steps), 1)
        s = steps[0]
        self.assertEqual(s["files"], {"file0": "artifacts/shot.png"})
        rich = s["payload"]["rich_message"]
        self.assertEqual(rich["media"], [{"id": "m0", "media": {"type": "photo", "media": "attach://file0"}}])
        self.assertIn(
            '![Production after deploy](tg://photo?id=m0 "Production after deploy")', rich["markdown"]
        )
        self.assertLess(rich["markdown"].index("Production is healthy"), rich["markdown"].index("tg://photo"))
        self.assertIn("Attachment: Production after deploy", s["fallback_text"])

    def test_url_and_file_id_not_files(self):
        steps = plan_report(
            rep(
                attachments=[
                    {"kind": "photo", "url": "https://example.com/a.png"},
                    {"kind": "photo", "file_id": FID},
                ]
            )
        )
        self.assertNotIn("files", steps[0])
        media = steps[0]["payload"]["rich_message"]["media"]
        self.assertEqual([m["media"]["media"] for m in media], ["https://example.com/a.png", FID])
        self.assertIn("![Image](tg://photo?id=m0)", md(steps))

    def test_document_is_silent_reply_step(self):
        steps = plan_report(
            rep(
                attachments=[{"kind": "document", "path": "logs/run.txt", "caption": "Full log"}],
                protect_content=True,
                topic_id=7,
            )
        )
        self.assertEqual(len(steps), 2)
        f = steps[1]
        self.assertEqual(f["method"], "sendDocument")
        self.assertTrue(f["reply_to_first"])
        self.assertEqual(f["files"], {"file0": "logs/run.txt"})
        self.assertEqual(
            f["payload"],
            {
                "document": "attach://file0",
                "caption": "Full log",
                "disable_notification": True,
                "protect_content": True,
                "message_thread_id": 7,
            },
        )
        self.assertEqual(f["fallback_text"], "Attachment: Full log")
        self.assertEqual(steps[0]["payload"]["message_thread_id"], 7)
        self.assertTrue(steps[0]["payload"]["protect_content"])
        self.assertNotIn("tg://document", md(steps))

    def test_methods_per_kind_and_order(self):
        steps = plan_report(
            rep(
                attachments=[
                    {"kind": "video", "path": "v.mp4"},
                    {"kind": "audio", "url": "https://e.com/a.mp3"},
                    {"kind": "document", "file_id": FID},
                    {"kind": "photo", "path": "p.png", "inline": False},
                ]
            )
        )
        self.assertEqual(
            [s["method"] for s in steps],
            ["sendRichMessage", "sendVideo", "sendAudio", "sendDocument", "sendPhoto"],
        )
        self.assertTrue(all(s["reply_to_first"] for s in steps[1:]))
        self.assertEqual(steps[3]["payload"]["document"], FID)
        self.assertNotIn("files", steps[2])
        self.assertEqual(steps[1]["fallback_text"], "Attachment: v.mp4")

    def test_inline_override_and_default_cap(self):
        photos = [{"kind": "photo", "path": f"p{i}.png"} for i in range(6)]
        steps = plan_report(rep(attachments=photos))
        self.assertEqual(len(steps[0]["payload"]["rich_message"]["media"]), 4)
        self.assertEqual(len(steps), 3)
        steps = plan_report(rep(attachments=[{"kind": "video", "path": "v.mp4", "inline": True}]))
        self.assertIn("tg://video?id=m0", md(steps))
        self.assertEqual(len(steps), 1)

    def test_file_names_unique_within_step(self):
        steps = plan_report(
            rep(attachments=[{"kind": "photo", "path": "a.png"}, {"kind": "photo", "path": "b.png"}])
        )
        self.assertEqual(steps[0]["files"], {"file0": "a.png", "file1": "b.png"})
        refs = [m["media"]["media"] for m in steps[0]["payload"]["rich_message"]["media"]]
        self.assertEqual(refs, ["attach://file0", "attach://file1"])

    def test_inline_media_false_replans_as_followups(self):
        data = rep(attachments=[{"kind": "photo", "path": "a.png", "caption": "A"}])
        steps = plan_report(data, inline_media=False)
        self.assertEqual([s["method"] for s in steps], ["sendRichMessage", "sendPhoto"])
        self.assertNotIn("media", steps[0]["payload"]["rich_message"])
        self.assertNotIn("files", steps[0])
        self.assertNotIn("tg://", md(steps))
        self.assertTrue(steps[1]["reply_to_first"])

    def test_path_rules(self):
        bad = [
            "/etc/passwd",
            "../x.png",
            "a/../../x",
            "~/x",
            "C:\\x",
            "a\\b",
            "https://e.com/x.png",
            "dir/",
            "",
            ".",
            " a.png",
            "a\x00.png",
            "a/..",
            "x" * 1100,
        ]
        for p in bad:
            with self.assertRaises(ValueError, msg=repr(p)):
                plan_report(rep(attachments=[{"kind": "document", "path": p}]))
        steps = plan_report(rep(attachments=[{"kind": "document", "path": "./a//b.txt"}]))
        self.assertEqual(steps[1]["files"], {"file0": "a/b.txt"})

    def test_source_rules(self):
        bad = [
            {"kind": "photo"},
            {"kind": "photo", "path": "a.png", "url": "https://e.com/a.png"},
            {"kind": "photo", "path": "a.png", "file_id": FID},
            {"kind": "photo", "url": "http://e.com/a.png"},
            {"kind": "photo", "file_id": "a.png"},
            {"kind": "photo", "file_id": "has space 12345"},
            {"kind": "sticker", "path": "a.png"},
            {"path": "a.png"},
            {"kind": "photo", "path": "a.png", "caption": "x" * 1025},
            {"kind": "photo", "path": "a.png", "caption": ""},
            {"kind": "photo", "path": "a.png", "inline": "yes"},
            {"kind": "photo", "path": "a.png", "mime": "image/png"},
            "a.png",
        ]
        for att in bad:
            with self.assertRaises(ValueError, msg=att):
                plan_report(rep(attachments=[att]))
        with self.assertRaises(ValueError):
            plan_report(rep(attachments=[{"kind": "document", "path": f"{i}.txt"} for i in range(11)]))
        with self.assertRaises(ValueError):
            plan_report(rep(attachments={"kind": "photo", "path": "a.png"}))

    def test_file_id_equal_to_filename_is_never_a_path(self):
        for name in ("report_final.pdf", "shot.png", "logs/run.txt"):
            with self.assertRaises(ValueError, msg=name):
                plan_report(rep(attachments=[{"kind": "document", "file_id": name}]))
        steps = plan_report(rep(attachments=[{"kind": "document", "file_id": "report_final"}]))
        self.assertNotIn("files", steps[1])


class Delivery(unittest.TestCase):
    def test_silent_defaults(self):
        self.assertTrue(plan_report(rep(state="progress"))[0]["payload"]["disable_notification"])
        for state in ("succeeded", "failed", "blocked", "recovered"):
            self.assertNotIn("disable_notification", plan_report(rep(state=state))[0]["payload"])
        self.assertTrue(plan_report(rep(silent=True))[0]["payload"]["disable_notification"])
        self.assertNotIn(
            "disable_notification", plan_report(rep(state="progress", silent=False))[0]["payload"]
        )

    def test_topic_and_protect(self):
        p = plan_report(rep(topic_id=12, protect_content=True))[0]["payload"]
        self.assertEqual(p["message_thread_id"], 12)
        self.assertIs(p["protect_content"], True)
        p = plan_report(rep(protect_content=False))[0]["payload"]
        self.assertNotIn("protect_content", p)

    def test_bad_delivery_options(self):
        for kw in (
            {"silent": "yes"},
            {"silent": 1},
            {"topic_id": 0},
            {"topic_id": True},
            {"topic_id": "3"},
            {"topic_id": 1.5},
            {"protect_content": "true"},
        ):
            with self.assertRaises(ValueError, msg=kw):
                plan_report(rep(**kw))

    def test_no_chat_id_anywhere(self):
        steps = plan_report(rep(attachments=[{"kind": "document", "path": "a.txt"}], topic_id=2))
        self.assertNotIn("chat_id", json.dumps(steps))
        with self.assertRaises(ValueError):
            plan_report(rep(chat_id="1"))


class Identity(unittest.TestCase):
    def test_defaults(self):
        i = report_identity(BASE)
        self.assertEqual((i["run"], i["revision"], i["state"]), (None, 1, "succeeded"))

    def test_run_string_and_revision(self):
        i = report_identity(rep(run="checkout/deploy/123", revision=4))
        self.assertEqual((i["run"], i["revision"]), ("checkout/deploy/123", 4))

    def test_run_object_with_and_without_revision(self):
        self.assertEqual(report_identity(rep(run={"id": "r1"}))["revision"], 1)
        self.assertEqual(report_identity(rep(run={"id": "r1", "revision": 7}))["revision"], 7)
        self.assertEqual(report_identity(rep(run={"key": "r1"}))["run"], "r1")
        self.assertEqual(report_identity(rep(run={"id": "r1", "revision": 7}, revision=7))["revision"], 7)
        plan_report(rep(run={"id": "r1", "revision": 2}))

    def test_bad_runs(self):
        bad = [
            {"run": ""},
            {"run": "has space"},
            {"run": "x" * 201},
            {"run": 5},
            {"run": ["a"]},
            {"run": {}},
            {"run": {"id": "a", "key": "b"}},
            {"run": {"id": 1}},
            {"run": {"id": "a", "extra": 1}},
            {"run": "a", "revision": 0},
            {"run": "a", "revision": -1},
            {"run": "a", "revision": 1.0},
            {"run": "a", "revision": "1"},
            {"run": "a", "revision": True},
            {"run": "a", "revision": None},
            {"run": "a", "revision": 2**31},
            {"revision": 2},
            {"run": {"id": "a", "revision": 1}, "revision": 2},
            {"run": {"id": "a", "revision": 0}},
            {"run": {"id": "a", "revision": True}},
        ]
        for kw in bad:
            with self.assertRaises(ValueError, msg=kw):
                plan_report(rep(**kw))


class Locales(unittest.TestCase):
    def test_all_locales_complete(self):
        base = nr._TEXT["en"]
        for loc, table in nr._TEXT.items():
            self.assertEqual(set(table), set(base), loc)
            self.assertEqual(set(table["states"]), set(nr.STATES), loc)
            self.assertTrue(all(table["states"].values()))

    def test_russian(self):
        steps = plan_report(
            rep(locale="ru", decision="Повторить?", details="x", state="failed", metrics={"a": True})
        )
        text = md(steps)
        self.assertIn("**❌ Ошибка**", text)
        self.assertIn("**Решение:** Повторить?", text)
        self.assertIn("**a:** да", text)
        self.assertIn("<summary>Подробности</summary>", text)
        self.assertIn("Решение: Повторить?", steps[0]["fallback_text"])

    def test_each_locale_state_label(self):
        for loc in nr.LOCALES:
            for state in nr.STATES:
                text = md(plan_report(rep(locale=loc, state=state)))
                self.assertIn(nr._TEXT[loc]["states"][state], text)

    def test_region_suffix_and_bad_locale(self):
        self.assertIn("Erfolgreich", md(plan_report(rep(locale="de_DE"))))
        for bad in ("xx", "", 5, None, "klingon"):
            with self.assertRaises(ValueError, msg=bad):
                plan_report(rep(locale=bad))

    def test_attachment_default_labels_localized(self):
        steps = plan_report(rep(locale="fr", attachments=[{"kind": "document", "file_id": FID}]))
        self.assertEqual(steps[1]["fallback_text"], "Pièce jointe: Pièce jointe")


class Fallback(unittest.TestCase):
    def test_fallback_is_plain_and_complete(self):
        steps = plan_report(
            rep(
                project="P",
                title="T",
                summary="*bold* ok",
                evidence=["e1", "e2", "e3", "e4"],
                decision="Go?",
                metrics={"a": 1, "b": 2},
                details="secret log",
                links=[{"label": "Run", "url": "https://example.com/1"}],
            )
        )
        fb = steps[0]["fallback_text"]
        self.assertIn("✅ Succeeded — P · T", fb)
        self.assertIn("*bold* ok", fb)
        self.assertIn("• e4", fb)
        self.assertIn("Decision: Go?", fb)
        self.assertIn("a: 1; b: 2", fb)
        self.assertIn("Run: https://example.com/1", fb)
        self.assertNotIn("secret log", fb)
        self.assertNotIn("<details>", fb)
        self.assertNotIn("\\", fb)

    def test_fallback_within_limit(self):
        steps = plan_report(
            rep(
                summary="s" * 500,
                evidence=["e" * 300] * 10,
                links=[{"label": "l" * 64, "url": "https://example.com/" + "p" * 1900}] * 5,
            )
        )
        self.assertLessEqual(len(steps[0]["fallback_text"]), 4096)
        self.assertTrue(steps[0]["fallback_text"].endswith("…"))

    def test_every_step_has_fallback(self):
        steps = plan_report(
            rep(attachments=[{"kind": "document", "path": "a.txt"}, {"kind": "photo", "path": "b.png"}])
        )
        for s in steps:
            self.assertTrue(s["fallback_text"].strip())


class Limits(unittest.TestCase):
    def test_large_report_fits_rich_limit(self):
        steps = plan_report(
            rep(
                summary="é" * 500,
                title="t" * 120,
                project="p" * 80,
                evidence=["e" * 300] * 10,
                decision="d" * 400,
                metrics={f"k{i}": "v" * 100 for i in range(30)},
                details=[{"title": "x", "text": "log " * 1500}] * 2,
                links=[{"label": "l", "url": "https://e.com/"}] * 5,
                attachments=[{"kind": "photo", "path": f"{i}.png", "caption": "c" * 1024} for i in range(4)],
            )
        )
        self.assertLessEqual(len(md(steps)), 32768)

    def test_pathological_escaping_is_a_valueerror_not_an_oversized_send(self):
        try:
            steps = plan_report(
                rep(
                    summary="*" * 500,
                    evidence=["*" * 300] * 10,
                    decision="*" * 400,
                    metrics={f"k{i}": "*" * 100 for i in range(30)},
                    details=[{"title": "x", "text": "`" * 2400}] * 5,
                    attachments=[
                        {"kind": "photo", "path": f"{i}.png", "caption": "*" * 1024} for i in range(4)
                    ],
                )
            )
        except ValueError as exc:
            self.assertIn("limit", str(exc))
        else:
            self.assertLessEqual(len(md(steps)), 32768)

    def test_field_limits(self):
        cases = {
            "summary": "x" * 501,
            "title": "x" * 121,
            "project": "x" * 81,
            "decision": "x" * 401,
            "evidence": ["x" * 301],
            "details": "x" * 6001,
        }
        for k, v in cases.items():
            with self.assertRaises(ValueError, msg=k):
                plan_report(rep(**{k: v}))
        with self.assertRaises(ValueError):
            plan_report(rep(evidence=["a"] * 11))
        with self.assertRaises(ValueError):
            plan_report(rep(details=["x" * 5000] * 3))
        with self.assertRaises(ValueError):
            plan_report(rep(details=["a"] * 6))
        with self.assertRaises(ValueError):
            plan_report(rep(metrics={str(i): i for i in range(31)}))


class StrictInput(unittest.TestCase):
    def test_not_a_dict(self):
        for bad in (None, [], "x", 1, [BASE]):
            with self.assertRaises(ValueError):
                plan_report(bad)

    def test_missing_required(self):
        for key in ("state", "summary"):
            d = dict(BASE)
            del d[key]
            with self.assertRaises(ValueError, msg=key):
                plan_report(d)
        with self.assertRaises(ValueError):
            plan_report({})

    def test_unknown_keys_everywhere(self):
        for bad in (
            rep(x=1),
            rep(attachments=[{"kind": "photo", "path": "a", "x": 1}]),
            rep(links=[{"label": "a", "url": "https://e.com", "x": 1}]),
            rep(details=[{"text": "a", "x": 1}]),
            rep(run={"id": "a", "x": 1}),
            rep(parse_mode="HTML"),
            rep(reply_markup={}),
        ):
            with self.assertRaises(ValueError):
                plan_report(bad)

    def test_bad_types_and_values(self):
        cases = [
            {"state": "done"},
            {"state": None},
            {"state": 1},
            {"state": "SUCCEEDED"},
            {"summary": ""},
            {"summary": "   "},
            {"summary": 5},
            {"summary": None},
            {"summary": ["a"]},
            {"project": ""},
            {"title": 3},
            {"evidence": "a"},
            {"evidence": [1]},
            {"evidence": [""]},
            {"decision": ""},
            {"metrics": []},
            {"metrics": {"a": None}},
            {"metrics": {"a": [1]}},
            {"metrics": {"a": {"b": 1}}},
            {"metrics": {"a": float("nan")}},
            {"metrics": {"a": float("inf")}},
            {"metrics": {"": 1}},
            {"metrics": {"k" * 41: 1}},
            {"metrics": {"a": "v" * 101}},
            {"details": ""},
            {"details": []},
            {"details": 5},
            {"details": [{"title": "t"}]},
            {"details": [[]]},
            {"attachments": []} if False else {"attachments": "a"},
        ]
        for kw in cases:
            with self.assertRaises(ValueError, msg=kw):
                plan_report(rep(**kw))

    def test_empty_optional_lists_ok(self):
        steps = plan_report(rep(evidence=[], links=[], attachments=[], metrics={}))
        self.assertEqual(len(steps), 1)

    def test_only_valueerror_for_garbage(self):
        garbage = [
            object(),
            {1: 2},
            {"state": {}, "summary": {}},
            rep(summary=b"bytes"),
            rep(links=[None]),
            rep(attachments=[None]),
            rep(details=[None]),
            rep(metrics={1: 2}),
            rep(run=object()),
            rep(evidence=[None]),
        ]
        for g in garbage:
            try:
                plan_report(g)
            except ValueError:
                pass
            except Exception as exc:  # noqa: BLE001
                self.fail(f"{g!r} raised {type(exc).__name__}")
            else:
                self.fail(f"{g!r} was accepted")

    def test_unusable_inline_media_argument_is_keyword_only(self):
        with self.assertRaises(TypeError):
            plan_report(BASE, False)


class Schema(unittest.TestCase):
    def test_schema_matches_parser(self):
        schema = report_schema()
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(set(schema["properties"]), set(nr._TOP_KEYS))
        self.assertEqual(schema["required"], ["state", "summary"])
        self.assertEqual(schema["properties"]["state"]["enum"], list(nr.STATES))
        att = schema["properties"]["attachments"]["items"]
        self.assertEqual(set(att["properties"]), set(nr._ATTACHMENT_KEYS))
        link = schema["properties"]["links"]["items"]
        self.assertEqual(set(link["properties"]), set(nr._LINK_KEYS))
        self.assertEqual(set(schema["properties"]["run"]["oneOf"][1]["properties"]), set(nr._RUN_KEYS))
        json.dumps(schema)

    def test_schema_is_fresh_copy(self):
        report_schema()["properties"].clear()
        self.assertTrue(report_schema()["properties"])

    def test_audit_example_is_valid(self):
        example = {
            "version": 2,
            "op": "report",
            "run": "checkout/deploy/123",
            "revision": 4,
            "state": "blocked",
            "summary": "Checkout deploy paused. Production unchanged.",
            "evidence": ["Two payment tests failed.", "Previous version still serving traffic."],
            "decision": "Retry the failed tests or leave this release paused?",
            "links": [{"label": "Open logs", "url": "https://example.com/run/123"}],
            "attachments": [
                {"kind": "photo", "path": "artifacts/tests.png", "caption": "Failing assertions"}
            ],
        }
        steps = plan_report(example)
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["files"], {"file0": "artifacts/tests.png"})
        self.assertEqual(steps[0]["payload"]["reply_markup"]["inline_keyboard"][0][0]["text"], "Open logs")
        self.assertEqual(report_identity(example)["revision"], 4)


if __name__ == "__main__":
    unittest.main()
