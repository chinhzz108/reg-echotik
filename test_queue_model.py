import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from queue_model import available_slots, pick_proxy, plan_tasks, proxy_available, proxy_key, read_csv_emails


class QueueTests(unittest.TestCase):
    def test_range_duplicate_and_stable_proxy_mapping(self):
        tasks = plan_tasks(['a@test.net', 'b@test.net', 'B@test.net', 'c@test.net'], 1, 4, ['p1', 'p2'])
        self.assertEqual([t.row for t in tasks], [1, 2, 4])
        self.assertEqual([t.proxy for t in tasks], ['p1', 'p2', 'p2'])

    def test_verified_accounts_skipped_by_default(self):
        tasks = plan_tasks(['a@test.net', 'b@test.net'], 1, 2, [], ['A@test.net'])
        self.assertEqual([t.state for t in tasks], ['skipped', 'queued'])

    def test_state_based_planning_only_skips_completed_with_api(self):
        states = {
            'done@test.net': {'email': 'done@test.net', 'status': 'success', 'step': 'success', 'api_fetched': True, 'api_username': '101'},
            'noapi@test.net': {'email': 'noapi@test.net', 'status': 'email_verified', 'step': 'email_verified', 'api_fetched': False},
            'unver@test.net': {'email': 'unver@test.net', 'status': 'in_progress', 'step': 'signed_up_unverified', 'signed_up': True, 'api_fetched': False},
        }
        tasks = plan_tasks(['done@test.net', 'noapi@test.net', 'unver@test.net'], 1, 3, [], states=states, skip_verified=True)
        self.assertEqual([t.state for t in tasks], ['skipped', 'queued', 'queued'])
        self.assertEqual(tasks[0].api_username, '101')
        self.assertEqual(tasks[1].saved_step, 'email_verified')
        self.assertEqual(tasks[2].saved_step, 'signed_up_unverified')

    def test_read_csv_emails_supports_uid_and_account_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / 'accs.csv'
            p.write_text('UID,Tài khoản\na@x.com,a@x.com|p|t|c\n,b@x.com|p|t|c\n', encoding='utf-8-sig')
            self.assertEqual(read_csv_emails(p), ['a@x.com', 'b@x.com'])

    def test_resume_can_include_verified_accounts(self):
        tasks = plan_tasks(['a@test.net'], 1, 1, [], ['a@test.net'], skip_verified=False)
        self.assertEqual(tasks[0].state, 'queued')

    def test_verified_process_still_occupies_slot_until_it_exits(self):
        tasks = plan_tasks(['a@test.net', 'b@test.net'], 1, 2, [])
        tasks[0].state = 'success'
        tasks[0].process = Mock()
        tasks[0].process.poll.return_value = None
        self.assertEqual(available_slots(tasks, 1), 0)
        tasks[0].process.poll.return_value = 0
        self.assertEqual(available_slots(tasks, 1), 1)

    def test_invalid_range_is_rejected(self):
        for start, end in [(0, 1), (2, 1), (1, 3)]:
            with self.assertRaises(ValueError):
                plan_tasks(['a@test.net'], start, end, [])

    def test_retry_keeps_the_same_proxy(self):
        for attempts in (0, 1, 2, 12):
            self.assertEqual(pick_proxy(['p1', 'p2', 'p3'], 2, attempts=attempts), 'p2')

    def test_unsigned_rotation_uses_attempts_and_prefers_another_host(self):
        proxies = ['198.51.100.1:3000:u:p', '198.51.100.1:4000:u:p', '198.51.100.2:3000:u:p']
        self.assertEqual(pick_proxy(proxies, 1, attempts=2, rotate=True), proxies[2])
        self.assertEqual(pick_proxy(proxies, 1, attempts=1, rotate=True, saved_key=proxy_key(proxies[0])), proxies[2])
        self.assertEqual(pick_proxy(proxies, 1, attempts=2, rotate=True, saved_key=proxy_key(proxies[2])), proxies[0])

    def test_signed_account_pins_last_proxy_even_when_pool_is_reordered(self):
        proxies = ['first', 'rotated', 'last']
        self.assertEqual(pick_proxy(list(reversed(proxies)), 1, attempts=12, signed_up=True,
                                    rotate=True, saved_key=proxy_key('rotated')), 'rotated')
        self.assertEqual(pick_proxy(proxies, 1, signed_up=True, rotate=True, saved_key='direct'), '')
        with self.assertRaisesRegex(ValueError, 'saved proxy'):
            pick_proxy([], 1, signed_up=True, rotate=True, saved_key=proxy_key('rotated'))

    def test_rotation_off_retains_the_previous_unsigned_proxy(self):
        self.assertEqual(pick_proxy(['first', 'rotated'], 1, attempts=3,
                                    saved_key=proxy_key('rotated')), 'rotated')

    def test_legacy_verified_state_is_treated_as_signed_for_rotation(self):
        tasks = plan_tasks(['a@test.net'], 1, 1, ['first', 'rotated'], skip_verified=False,
                           states={'a@test.net': {'step': 'email_verified', 'email_verified': True,
                                                  'proxy_key': proxy_key('rotated')}})
        self.assertTrue(tasks[0].signed_up)
        self.assertEqual(tasks[0].proxy, 'rotated')

    def test_same_exit_ip_with_different_ports_waits_until_process_exits(self):
        tasks = plan_tasks(['a@test.net', 'b@test.net'], 1, 2,
                           ['198.51.100.1:3000:u:p', '198.51.100.1:4000:u:p'])
        tasks[0].process = Mock()
        tasks[0].process.poll.return_value = None
        self.assertFalse(proxy_available(tasks[1], tasks))
        self.assertTrue(proxy_available(tasks[0], tasks))
        tasks[0].process.poll.return_value = 0
        self.assertTrue(proxy_available(tasks[1], tasks))

    def test_direct_sessions_are_serialized_and_distinct_proxy_hosts_can_overlap(self):
        tasks = plan_tasks(['a@test.net', 'b@test.net'], 1, 2, [])
        tasks[0].process = Mock()
        tasks[0].process.poll.return_value = None
        self.assertFalse(proxy_available(tasks[1], tasks))
        tasks[1].proxy = '198.51.100.2:3000:u:p'
        self.assertTrue(proxy_available(tasks[1], tasks))
