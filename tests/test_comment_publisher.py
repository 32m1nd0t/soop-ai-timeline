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
    build_verify_reply_script,
    build_verify_root_script,
    root_needle,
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


class RootNeedleTests(unittest.TestCase):
    def test_collapses_whitespace(self):
        self.assertEqual(root_needle("00:00:00   시작\n다음"), "00:00:00 시작 다음")

    def test_keeps_full_normalized_text(self):
        self.assertEqual(root_needle("가" * 200), "가" * 200)

    def test_common_notice_prefix_does_not_collide(self):
        common = "공통 안내문 " * 20
        first = root_needle(common + "오늘의 콘텐츠: 첫 번째 방송")
        second = root_needle(common + "오늘의 콘텐츠: 두 번째 방송")
        self.assertNotEqual(first, second)


class ScriptBuilderTests(unittest.TestCase):
    """The scripts run as async function bodies inside WebView2.evaluate_js.

    We cannot execute the DOM here, but we can guarantee the builders emit a
    single well-formed body and embed user text as a safe JS literal so a
    timeline containing quotes, newlines, or backslashes cannot break out of
    the string or inject code.
    """

    HOSTILE = 'a"b\'c`d\\e\n</script> {x}'

    def _assert_body_shape(self, script: str) -> None:
        self.assertIn("return", script)
        # Balanced braces are a cheap guard against an unterminated literal
        # swallowing the rest of the body.
        self.assertEqual(script.count("{"), script.count("}"))

    def test_login_probe_is_well_formed(self):
        script = build_login_probe_script()
        self._assert_body_shape(script)
        self.assertIn("commentClickTarget", script)
        self.assertIn('li[click-target="btn_comment"] button', script)

    def test_dump_script_respects_limit(self):
        script = build_comment_dump_script(5000)
        self._assert_body_shape(script)
        self.assertIn("5000", script)

    def test_root_script_embeds_text_safely(self):
        script = build_post_root_script(self.HOSTILE, "run-123")
        self._assert_body_shape(script)
        # The exact JSON encoding of the hostile text must appear verbatim.
        self.assertIn(json.dumps(self.HOSTILE, ensure_ascii=False), script)
        self.assertIn(json.dumps("run-123", ensure_ascii=False), script)
        self.assertIn("__markExistingComments", script)
        self.assertIn("data-soop-timeline-before-id", script)
        # And the raw closing tag must not leak in unescaped.
        self.assertNotIn("</script>{", script)

    def test_verify_script_embeds_needle(self):
        script = build_verify_root_script('quote " here', "run-verify")
        self._assert_body_shape(script)
        self.assertIn(json.dumps('quote " here', ensure_ascii=False), script)
        self.assertIn(json.dumps("run-verify", ensure_ascii=False), script)
        self.assertIn("data-soop-timeline-publish-id", script)

    def test_reply_script_embeds_text_and_needle(self):
        script = build_post_reply_script(self.HOSTILE, "찾을 댓글", "run-reply")
        self._assert_body_shape(script)
        self.assertIn(json.dumps(self.HOSTILE, ensure_ascii=False), script)
        self.assertIn(json.dumps("찾을 댓글", ensure_ascii=False), script)
        self.assertIn(json.dumps("run-reply", ensure_ascii=False), script)

    def test_reply_verification_embeds_text_safely(self):
        script = build_verify_reply_script(self.HOSTILE, "원댓글", "run-reply", 2)
        self._assert_body_shape(script)
        self.assertIn(json.dumps(self.HOSTILE, ensure_ascii=False), script)


class PublisherWindowLogicTests(unittest.TestCase):
    def _publisher(self, replies=("대댓글 1", "대댓글 2")):
        publisher = SimpleNamespace(
            _busy=True,
            _closed=False,
            _publish_cancelled=False,
            _publish_generation=1,
            _publication_id="run-1",
            _blocks=["원댓글", *replies],
            _needle="원댓글",
            _replies=list(replies),
            _posted_count=0,
            _verify_attempts=0,
            _reply_prepare_attempts=0,
            _reply_previous_matches=0,
            scheduled=[],
            scripts=[],
            failures=[],
            completions=[],
            statuses=[],
            _payload=SoopCommentPublisher._payload,
            _finish_busy=lambda: None,
        )
        publisher.web_view = SimpleNamespace(
            evaluate_js=lambda script, callback: publisher.scripts.append((script, callback))
        )
        publisher._schedule_publish = lambda delay, callback, generation: (
            publisher.scheduled.append((callback.__name__, generation))
        )
        publisher._set_status = publisher.statuses.append
        publisher._publish_failed = lambda *args: publisher.failures.append(args)
        publisher._publish_done = publisher.completions.append
        for name in (
            "_publish_is_current", "_on_root_result", "_verify_root", "_on_verify_result",
            "_post_next_reply", "_on_reply_result", "_verify_reply", "_on_verify_reply_result",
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
        self.assertEqual(publisher._posted_count, 0)
        self.assertFalse(publisher.failures)
        self.assertFalse(publisher.completions)

        publisher._on_verify_result(self._result(found=True), 1)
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

    def test_delayed_reply_editor_keeps_the_same_block_queued(self):
        publisher = self._publisher()
        publisher._posted_count = 1
        publisher._post_next_reply(1)
        callback = publisher.scripts[-1][1]
        callback(self._result(ok=False, pending=True, stage="find-reply-input"))
        self.assertEqual(publisher.scheduled[-1], ("_post_next_reply", 1))
        self.assertEqual(publisher._replies, ["대댓글 1", "대댓글 2"])
        self.assertEqual(publisher._posted_count, 1)
        self.assertFalse(publisher.failures)

    def test_reply_editor_timeout_stops_without_consuming_block(self):
        publisher = self._publisher()
        publisher._posted_count = 1
        for _ in range(_MAX_VERIFY_ATTEMPTS):
            publisher._on_reply_result(
                self._result(ok=False, pending=True, stage="find-reply-input"), 1
            )
        self.assertEqual(publisher._replies, ["대댓글 1", "대댓글 2"])
        self.assertEqual(publisher.failures[-1][1]["stage"], "find-reply-input")
        self.assertFalse(publisher.completions)

    def test_each_reply_waits_for_confirmation_including_the_last(self):
        publisher = self._publisher()
        publisher._posted_count = 1
        for index in (1, 2):
            publisher._post_next_reply(1)
            publisher.scripts[-1][1](self._result(ok=True, previousMatches=1))
            self.assertEqual(publisher._posted_count, index)
            self.assertEqual(publisher._reply_previous_matches, 1)
            self.assertEqual(publisher.scheduled[-1], ("_verify_reply", 1))
            self.assertFalse(publisher.completions)
            publisher._on_verify_reply_result(self._result(found=False), 1)
            self.assertEqual(publisher.scheduled[-1], ("_verify_reply", 1))
            publisher._verify_reply(1)
            publisher.scripts[-1][1](self._result(found=True))
            self.assertEqual(publisher._posted_count, index + 1)
        self.assertEqual(publisher._replies, [])
        self.assertEqual(publisher.completions, [1])

    def test_unconfirmed_reply_is_not_resubmitted_or_counted(self):
        publisher = self._publisher()
        publisher._posted_count = 1
        publisher._on_reply_result(self._result(ok=True), 1)
        for _ in range(_MAX_VERIFY_ATTEMPTS):
            publisher._on_verify_reply_result(self._result(found=False), 1)
        self.assertEqual(publisher._posted_count, 1)
        self.assertEqual(publisher._replies, ["대댓글 1", "대댓글 2"])
        self.assertTrue(all(name == "_verify_reply" for name, _ in publisher.scheduled))
        self.assertEqual(publisher.failures[-1][1]["stage"], "verify-reply")
        self.assertFalse(publisher.completions)

    def test_cancel_during_reply_verification_ignores_late_success(self):
        publisher = self._publisher()
        publisher._posted_count = 1
        SoopCommentPublisher.cancel_publish(publisher)
        publisher._on_verify_reply_result(self._result(found=True), 1)
        self.assertEqual(publisher._posted_count, 1)
        self.assertFalse(publisher.scheduled)
        self.assertFalse(publisher.completions)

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

    def test_comment_target_uses_trusted_webview_click_and_rechecks(self):
        clicks: list[tuple[float, float]] = []
        publisher = SimpleNamespace(
            _comment_click_in_flight=False,
            _comment_open_attempts=0,
            _closed=False,
            _publish_generation=0,
            web_view=SimpleNamespace(
                dispatch_page_click=lambda x, y: clicks.append((x, y)) or True
            ),
            _after_comment_tab_click=lambda: None,
        )
        publisher._schedule_lifecycle = lambda delay, callback: (
            SoopCommentPublisher._schedule_lifecycle(publisher, delay, callback)
        )

        with patch(
            "soop_timeline.ui.comment_publisher_window.QTimer.singleShot"
        ) as single_shot:
            opened = SoopCommentPublisher._try_open_comment_tab(
                publisher,
                {"commentClickTarget": {"x": 123.5, "y": 456.25}},
            )

        self.assertTrue(opened)
        self.assertEqual(clicks, [(123.5, 456.25)])
        self.assertTrue(publisher._comment_click_in_flight)
        self.assertEqual(publisher._comment_open_attempts, 1)
        single_shot.assert_called_once()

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
