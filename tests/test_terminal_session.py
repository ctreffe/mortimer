from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch

from flask import Flask

from mortimer.web_experiments import alfredo


class TestTerminalSession(TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = "test-only"
        self.app.register_blueprint(alfredo.alfredo)
        self.manager = alfredo.ExperimentManager()
        self.enterContext(patch.object(alfredo, "experiment_manager", self.manager))
        self.enterContext(patch.object(alfredo, "current_user", is_authenticated=False))
        self.log = self.enterContext(
            patch.object(alfredo.alfredlog, "QueuedLoggingInterface")
        )
        self.exp = Mock(exp_id="synthetic", finished=False, aborted=False)
        self.exp.current_page.name = "survey"
        self.exp.ui.render_html.return_value = "input form"
        self.manager.save("first", self.exp)
        self.client = self.session_client("first")
        self.form = {"page_token": "token", "move": "forward"}

    def session_client(self, sid):
        client = self.app.test_client()
        with client.session_transaction() as state:
            state["sid"] = sid
            state["page_tokens"] = {"survey" + sid: "token"}
        return client

    def assert_terminal(self, response):
        self.assertEqual(response.status_code, 500)
        self.assertTrue(response.cache_control.no_store)
        self.assertEqual(
            response.text, "This session has ended due to a technical problem."
        )

    def test_failed_move_stays_terminal_even_with_an_old_cookie(self):
        stale = self.session_client("first")
        move = self.exp.movement_manager.move
        move.side_effect = RuntimeError("private diagnostic")
        self.assert_terminal(self.client.post("/experiment", data=self.form))
        self.assert_terminal(self.client.get("/experiment"))
        self.assert_terminal(stale.post("/experiment", data=self.form))
        self.assert_terminal(stale.get("/experiment?page=survey"))
        self.assert_terminal(stale.post("/callable/action"))
        self.assert_terminal(stale.get("/staticfile/file"))
        self.assert_terminal(stale.get("/dynamicfile/file"))
        self.exp.user_interface_controller.get_callable.assert_not_called()
        self.exp.ui.render_html.assert_not_called()
        self.exp.abort.assert_called_once_with(reason="error")
        move.assert_called_once_with(direction="forward")
        self.log.return_value.exception.assert_called_once()

    def test_failed_abort_does_not_reopen_page(self):
        self.exp.ui.render_html.side_effect = ValueError()
        self.exp.abort.side_effect = OSError()
        self.assert_terminal(self.client.get("/experiment"))
        self.assert_terminal(self.client.get("/experiment"))
        self.exp.ui.render_html.assert_called_once()
        self.exp.abort.assert_called_once()

    def test_invalid_token_and_unknown_callback_are_recoverable(self):
        self.exp.user_interface_controller.get_callable.side_effect = KeyError
        self.assertEqual(self.client.post("/experiment").status_code, 302)
        self.assertEqual(self.client.get("/callable/missing").status_code, 404)
        self.assertEqual(self.client.get("/experiment").text, "input form")
        self.exp.abort.assert_not_called()

    def test_valid_callback_leaves_page_available(self):
        callback = Mock(return_value={"value": 1})
        self.exp.user_interface_controller.get_callable.return_value = callback
        response = self.client.post("/callable/action", json={"key": "input"})
        self.assertEqual(response.json, {"value": 1})
        callback.assert_called_once_with(key="input")
        self.assertEqual(self.client.get("/experiment").text, "input form")
        self.exp.abort.assert_not_called()

    def test_callback_failure_prevents_replay_and_navigation(self):
        callback = Mock(side_effect=RuntimeError("private diagnostic"))
        self.exp.user_interface_controller.get_callable.return_value = callback
        self.assert_terminal(self.client.post("/callable/action"))
        self.assert_terminal(self.client.get("/callable/action"))
        self.assert_terminal(self.client.post("/experiment", data=self.form))
        callback.assert_called_once_with()
        self.exp.movement_manager.move.assert_not_called()
        self.exp.abort.assert_called_once_with(reason="error")

    def test_render_error_after_completion_does_not_abort_finished_session(self):
        self.exp.finished = True
        self.exp.ui.render_html.side_effect = RuntimeError()
        self.assert_terminal(self.client.get("/experiment"))
        self.assert_terminal(self.client.get("/experiment"))
        self.exp.abort.assert_not_called()

    def test_removing_failed_session_preserves_missing_session_response(self):
        self.exp.ui.render_html.side_effect = RuntimeError()
        self.assert_terminal(self.client.get("/experiment"))
        self.manager.remove("first")
        self.assertEqual(self.client.get("/experiment").status_code, 412)

    def test_overlapping_posts_apply_only_the_first_submission(self):
        moving, release = Event(), Event()
        stale = self.session_client("first")
        entry = self.manager.get_session("first")
        lock = entry.lock

        def advance(direction):
            if moving.is_set():
                # Expose a duplicate move without making both requests wait.
                release.set()
                return
            moving.set()
            if not release.wait(5):
                raise TimeoutError("Second POST did not reach the session")
            self.exp.current_page.name = "checkpoint"

        @contextmanager
        def observe_second_post():
            # Keep the real lock and signal before the second request blocks.
            release.set()
            with lock:
                yield

        movement = self.exp.movement_manager
        movement.move.side_effect = advance
        answer = dict(self.form, x="11", y="101")
        other = dict(self.form, x="22", y="202")
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.client.post, "/experiment", data=answer)
            self.assertTrue(moving.wait(3))
            with patch.object(entry, "lock", observe_second_post()):
                second = stale.post("/experiment", data=other)
            self.assertEqual(first.result(timeout=3).status_code, 302)

        self.assertEqual(second.status_code, 302)
        movement.current_page._set_data.assert_called_once()
        data = movement.current_page._set_data.call_args.args[0]
        self.assertEqual((data["x"], data["y"]), ("11", "101"))
        movement.move.assert_called_once_with(direction="forward")
        self.exp.abort.assert_not_called()

    def test_concurrent_request_waits_only_in_same_session(self):
        entered, release = Event(), Event()

        def fail(direction):
            entered.set()
            release.wait(5)
            raise RuntimeError()

        self.exp.movement_manager.move.side_effect = fail
        other = Mock()
        other.current_page.name = "survey"
        other.ui.render_html.return_value = "another session"
        self.manager.save("second", other)
        stale = self.session_client("first")
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.client.post, "/experiment", data=self.form)
            try:
                self.assertTrue(entered.wait(3))
                second = pool.submit(stale.get, "/experiment")
                page = self.session_client("second").get("/experiment")
                self.assertEqual(page.text, "another session")
            finally:
                release.set()
            self.assert_terminal(first.result(timeout=3))
            self.assert_terminal(second.result(timeout=3))
        self.exp.ui.render_html.assert_not_called()
