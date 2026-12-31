"""Queue watchdog/event regression tests without launching a GUI or browser."""
import queue
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from queue_app import QueueApp
from queue_model import plan_tasks, proxy_key
import account_store


class QueueAppTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root_patch = patch('queue_app.ROOT', Path(self.folder.name))
        root_patch.start()
        self.addCleanup(root_patch.stop)
        clock_patch = patch('queue_app.time.monotonic', return_value=1000.0)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)
        app = QueueApp.__new__(QueueApp)
        app.tasks = plan_tasks(['first@example.com', 'second@example.com'], 1, 2, [])
        app.tasks[0].process = Mock(pid=123)
        app.tasks[0].process.poll.return_value = None
        app.tasks[0].stage_since = 1
        app.tasks[0].state = 'captcha'
        app.events = queue.Queue()
        app.root = Mock()
        app.tree = Mock()
        app.log_line = Mock()
        app.refresh_summary = Mock()
        app.auto_skip_stuck = Mock()
        app.auto_skip_stuck.get.return_value = True
        app.running = True
        app.session_settings = {'limit': 2, 'launch_gap': 30}
        app.next_launch_at = 0
        app.last_status = None
        app.args = SimpleNamespace(autocheck=False)
        app.launch = Mock(return_value=True)
        app._close_task = Mock()
        app.send = Mock()
        self.app = app

    def test_watchdog_retains_challenges_and_blocks_after_more_than_90_seconds(self):
        for stage in ('captcha', 'captcha_solving', 'captcha_failed', 'signup_abnormal'):
            with self.subTest(stage=stage):
                self.app.tasks[0].state = stage
                self.app._run_watchdog()
                self.app._close_task.assert_not_called()
                self.app.tasks[0].process.terminate.assert_not_called()

    def test_watchdog_still_closes_unresponsive_navigation(self):
        self.app.tasks[0].state = 'launching'
        self.app._run_watchdog()
        self.app._close_task.assert_called_once()

    def test_explicit_stop_can_still_force_close_an_unresponsive_solver(self):
        self.app.tasks[0].close_sent_at = 950
        self.app._run_watchdog()
        self.app.tasks[0].process.terminate.assert_called_once()

    def test_active_captcha_prevents_new_launches(self):
        self.app.tick()
        self.app.launch.assert_not_called()

    def test_solver_failure_and_following_captcha_state_keep_queue_paused(self):
        self.app.events.put((1, {'event': 'captcha_failed', 'message': 'unsupported fixture'}))
        self.app.events.put((1, {'event': 'state', 'stage': 'captcha'}))
        self.app.tick()
        self.assertFalse(self.app.running)
        self.assertEqual(self.app.tasks[0].state, 'captcha_failed')
        self.app._close_task.assert_not_called()
        self.app.launch.assert_not_called()

    def test_abnormal_response_pauses_queue_without_closing_session(self):
        self.app.events.put((1, {'event': 'signup_blocked', 'message': 'abnormal fixture'}))
        self.app.tick()
        self.assertFalse(self.app.running)
        self.assertEqual(self.app.tasks[0].state, 'signup_abnormal')
        self.app._close_task.assert_not_called()
        self.app.launch.assert_not_called()

    def test_error_during_challenge_preserves_session(self):
        self.app.events.put((1, {'event': 'error', 'message': 'fixture error'}))
        self.app.tick()
        self.assertFalse(self.app.running)
        self.assertEqual(self.app.tasks[0].state, 'captcha_failed')
        self.app._close_task.assert_not_called()

    def test_launch_gap_is_observed_then_only_one_account_starts(self):
        self.app.tasks[0].state = 'form'
        self.app.next_launch_at = 1100
        self.app.tick()
        self.app.launch.assert_not_called()
        self.app.next_launch_at = 950
        self.app.tick()
        self.app.launch.assert_called_once_with(self.app.tasks[1])

    def test_launch_rotates_unsigned_proxy_but_pins_signed_proxy(self):
        app = self.app
        app.proxies = ['198.51.100.1:3000:u:p', '198.51.100.2:3000:u:p']
        app.args.capture = False
        app.session_settings.update(rotate_fingerprint=True)
        task = app.tasks[1]
        task.process = None
        previous = app.proxies[0]
        for signed_up, expected in ((False, app.proxies[1]), (True, previous)):
            with self.subTest(signed_up=signed_up):
                account_store.update_account(task.email, proxy_key=proxy_key(previous),
                                             signed_up=signed_up, increment_attempts=True, root=Path(self.folder.name))
                with patch('queue_app.subprocess.Popen') as popen, patch('queue_app.threading.Thread'):
                    self.assertTrue(QueueApp.launch(app, task))
                    command = json.loads(popen.return_value.stdin.write.call_args.args[0])
                    self.assertEqual(command['proxy'], expected)

    def test_removed_saved_proxy_does_not_launch_signed_session(self):
        app = self.app
        app.proxies = []
        task = app.tasks[1]
        account_store.update_account(task.email, proxy_key=proxy_key('removed'), signed_up=True,
                                     root=Path(self.folder.name))
        with patch('queue_app.subprocess.Popen') as popen:
            with self.assertRaisesRegex(ValueError, 'saved proxy'):
                QueueApp.launch(app, task)
            popen.assert_not_called()
