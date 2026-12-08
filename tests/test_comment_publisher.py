import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from soop_timeline.services.comment_publisher import (
    PublicationPlan,
    build_comment_dump_script,
    build_login_probe_script,
    build_post_reply_script,
    build_post_root_script,
    build_verify_root_script,
    build_cancel_publish_script,
    vod_page_url,
)
from soop_timeline.ui.comment_publisher_window import (
    SoopCommentPublisher,
    _MAX_VERIFY_ATTEMPTS,
)


class VodPageUrlTests(unittest.TestCase):
    def test_builds_watch_page_not_embed(self):
        url = vod_page_url("123456")
        self.assertEqual(url, "https://vod.sooplive.com/player/123456")
        self.assertNotIn("/embed", url)

    def test_trims_whitespace(self):
        self.assertEqual(
            vod_page_url("  99  "), "https://vod.sooplive.com/player/99"
        )

    def test_rejects_empty(self):
        with self.assertRaises(ValueError):
            vod_page_url("   ")

    def test_rejects_synthetic_live_session_id(self):
        with self.assertRaises(ValueError):
            vod_page_url("live-98765-20260721")


class PublicationPlanTests(unittest.TestCase):
    def test_first_block_is_root_rest_are_replies(self):
        plan = PublicationPlan.from_blocks(["댓글", "대댓글1", "대댓글2"])
        self.assertEqual(plan.root_comment, "댓글")
        self.assertEqual(plan.replies, ("대댓글1", "대댓글2"))

    def test_single_block_has_no_replies(self):
        plan = PublicationPlan.from_blocks(["하나뿐"])
        self.assertEqual(plan.root_comment, "하나뿐")
        self.assertEqual(plan.replies, ())

    def test_empty_blocks_raise(self):
        with self.assertRaises(ValueError):
            PublicationPlan.from_blocks([])


class ScriptBuilderTests(unittest.TestCase):
    def test_untrusted_text_is_a_json_literal(self):
        text = 'a"b\n` ${window.alert(1)} <script> & 한글'
        for script in (
            build_post_root_script(text, "run", "123"),
            build_post_reply_script(text, "321", "run", 1),
        ):
            self.assertIn(json.dumps(text, ensure_ascii=False), script)
            self.assertNotIn("scrollIntoView", script)
            self.assertNotIn(".click()", script)

    def test_login_probe_does_not_open_comment_tab(self):
        script = build_login_probe_script()
        self.assertIn("pageReady", script)
        self.assertNotIn(".click()", script)
        self.assertNotIn("scrollIntoView", script)

    def test_diagnostic_dump_is_bounded(self):
        self.assertIn("5000", build_comment_dump_script(5000))


class PublisherWindowLogicTests(unittest.TestCase):
    def _publisher(self, replies=("대댓글 1", "대댓글 2")):
        publisher = SimpleNamespace(
            _busy=True,
            _closed=False,
            _publish_cancelled=False,
            _publish_generation=1,
            _publication_id="run-1",
            _blocks=["원댓글", *replies],
            _parent_id="",
            _replies=list(replies),
            _posted_count=0,
            _verify_attempts=0,
            scheduled=[],
            scripts=[],
            failures=[],
            completions=[],
            statuses=[],
            _payload=SoopCommentPublisher._payload,
            _finish_busy=lambda: None,
        )
        publisher.web_view = SimpleNamespace(
            evaluate_js=lambda script, callback=None: publisher.scripts.append((script, callback))
        )
        publisher._schedule_publish = lambda delay, callback, generation: (
            publisher.scheduled.append((callback.__name__, generation))
        )
        publisher._set_status = publisher.statuses.append
        publisher._publish_failed = lambda *args: publisher.failures.append(args)
        publisher._publish_done = publisher.completions.append
        for name in (
            "_publish_is_current", "_on_root_result", "_verify_root", "_on_verify_result",
            "_post_next_reply", "_on_reply_result",
        ):
            setattr(publisher, name, getattr(SoopCommentPublisher, name).__get__(publisher))
        return publisher

    @staticmethod
    def _result(**payload):
        return {"success": True, "result": payload}

    def test_slow_root_is_polled_until_confirmed_before_any_reply(self):
        publisher = self._publisher()
        publisher._on_root_result(self._result(ok=True), 1)
        for _ in range(5):  # Longer than the previous three-attempt cutoff.
            publisher._on_verify_result(self._result(found=False), 1)
        self.assertTrue(all(name == "_verify_root" for name, _ in publisher.scheduled))
        self.assertEqual(publisher._posted_count, 1)
        self.assertFalse(publisher.failures)
        self.assertFalse(publisher.completions)

        publisher._on_verify_result(self._result(found=True, parentId="321"), 1)
        self.assertEqual(publisher._posted_count, 1)
        self.assertEqual(publisher.scheduled[-1], ("_post_next_reply", 1))

    def test_unconfirmed_root_never_continues_or_reports_success(self):
        for replies in ((), ("대댓글",)):
            with self.subTest(replies=replies):
                publisher = self._publisher(replies)
                for _ in range(_MAX_VERIFY_ATTEMPTS):
                    publisher._on_verify_result(self._result(found=False), 1)
                self.assertEqual(publisher._posted_count, 0)
                self.assertFalse(publisher.completions)
                self.assertFalse(publisher.scripts)
                self.assertTrue(all(name == "_verify_root" for name, _ in publisher.scheduled))
                self.assertEqual(publisher.failures[-1][1]["stage"], "verify-root")

    def test_each_reply_waits_for_server_success_including_the_last(self):
        publisher = self._publisher()
        publisher._posted_count = 1
        publisher._parent_id = "321"
        for index in (1, 2):
            publisher._post_next_reply(1)
            self.assertEqual(publisher._posted_count, index)
            self.assertFalse(publisher.completions)
            publisher.scripts[-1][1](self._result(ok=True, stage="confirmed"))
            self.assertEqual(publisher._posted_count, index + 1)
        self.assertEqual(publisher._replies, [])
        self.assertEqual(publisher.completions, [1])

    def test_uncertain_reply_is_not_resubmitted_or_consumed(self):
        publisher = self._publisher()
        publisher._posted_count = 1
        publisher._on_reply_result(self._result(ok=False, stage="write-uncertain"), 1)
        self.assertEqual(publisher._replies, ["대댓글 1", "대댓글 2"])
        self.assertEqual(publisher._posted_count, 1)
        self.assertFalse(publisher.scheduled)
        self.assertEqual(publisher.failures[-1][1]["stage"], "write-uncertain")

    def test_root_only_completes_on_server_acknowledgement(self):
        publisher = self._publisher(())
        publisher._on_root_result(self._result(ok=True), 1)
        self.assertEqual(publisher.completions, [1])
        self.assertFalse(publisher.scheduled)

    def test_cancel_during_reply_ignores_late_success(self):
        publisher = self._publisher()
        publisher._posted_count = 1
        SoopCommentPublisher.cancel_publish(publisher)
        publisher._on_reply_result(self._result(ok=True), 1)
        self.assertEqual(publisher._posted_count, 1)
        self.assertFalse(publisher.scheduled)
        self.assertFalse(publisher.completions)
        self.assertIn("cancelled = true", publisher.scripts[-1][0])

    def test_parent_id_is_required_even_if_found_is_true(self):
        publisher = self._publisher()
        publisher._on_verify_result(self._result(found=True), 1)
        self.assertEqual(publisher.scheduled[-1], ("_verify_root", 1))
        self.assertEqual(publisher._parent_id, "")

    def test_background_mode_keeps_webview_normally_rendered_offscreen(self):
        calls: list[object] = []
        publisher = SimpleNamespace(
            _auto_confirmed=False,
            _background_rendering=False,
            _closed=False,
            _reopen_lifecycle=lambda: None,
            setAttribute=lambda *args: calls.append(("attribute", args)),
            move=lambda *args: calls.append(("move", args)),
            showNormal=lambda: calls.append("show-normal"),
            lower=lambda: calls.append("lower"),
            _mute_timer=SimpleNamespace(start=lambda: calls.append("mute")),
            _loaded=True,
        )

        SoopCommentPublisher.open_in_background(publisher)

        self.assertTrue(publisher._auto_confirmed)
        self.assertTrue(publisher._background_rendering)
        self.assertIn("show-normal", calls)
        self.assertIn("lower", calls)
        self.assertTrue(
            any(
                isinstance(call, tuple)
                and call[0] == "move"
                and call[1] == (-10_000, -10_000)
                for call in calls
            )
        )

    def test_cancel_publish_invalidates_delayed_callbacks(self):
        statuses: list[str] = []
        publisher = SimpleNamespace(
            _busy=True,
            _publish_generation=7,
            _publish_cancelled=False,
            _replies=["reply one", "reply two"],
            _finish_busy=lambda: None,
            _set_status=statuses.append,
        )

        cancelled = SoopCommentPublisher.cancel_publish(publisher)

        self.assertTrue(cancelled)
        self.assertEqual(publisher._publish_generation, 8)
        self.assertTrue(publisher._publish_cancelled)
        self.assertEqual(publisher._replies, [])
        self.assertIn("취소", statuses[-1])

    def test_stale_publish_timer_does_not_run(self):
        calls: list[int] = []
        publisher = SimpleNamespace(
            _closed=False,
            _busy=True,
            _publish_cancelled=False,
            _publish_generation=4,
        )
        publisher._publish_is_current = lambda generation: (
            SoopCommentPublisher._publish_is_current(publisher, generation)
        )

        with patch(
            "soop_timeline.ui.comment_publisher_window.QTimer.singleShot",
            side_effect=lambda _delay, callback: callback(),
        ):
            SoopCommentPublisher._schedule_publish(
                publisher,
                1,
                calls.append,
                3,
            )

        self.assertEqual(calls, [])

    def test_stale_webview_callback_is_ignored(self):
        calls: list[object] = []
        publisher = SimpleNamespace(
            _closed=False,
            _busy=True,
            _publish_cancelled=False,
            _publish_generation=11,
            _payload=lambda result: result,
            _publish_failed=lambda *args: calls.append(("failed", args)),
            _set_status=calls.append,
            _schedule_publish=lambda *args: calls.append(("scheduled", args)),
        )
        publisher._publish_is_current = lambda generation: (
            SoopCommentPublisher._publish_is_current(publisher, generation)
        )

        SoopCommentPublisher._on_root_result(
            publisher,
            {"success": True, "result": {"ok": True}},
            10,
        )

        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
