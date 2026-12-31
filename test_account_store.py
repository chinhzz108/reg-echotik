import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import account_store


class AccountStoreTests(unittest.TestCase):
    def test_atomic_state_write_retries_transient_windows_replace_denial(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            path.write_text('old', encoding='utf-8')
            original = Path.replace
            calls = []

            def replace(source, destination):
                calls.append(str(destination))
                if len(calls) == 1:
                    raise PermissionError('fixture temporary sharing violation')
                return original(source, destination)

            with patch.object(Path, 'replace', replace):
                account_store._atomic_write_text(path, 'new')
            self.assertEqual(path.read_text(encoding='utf-8'), 'new')
            self.assertEqual(len(calls), 2)

    def test_proxy_reference_survives_milestones_without_storing_credentials(self):
        from queue_model import proxy_key
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            route = proxy_key('198.51.100.1:3000:fixture-user:fixture-password')
            account_store.update_account('a@test.net', proxy_key=route, fingerprint_mode='native', root=root)
            account_store.update_account('a@test.net', signed_up=True, step='onboarding', root=root)
            rec = account_store.get_account_state('a@test.net', root=root)
            self.assertEqual(rec['proxy_key'], route)
            self.assertEqual(rec['fingerprint_mode'], 'native')
            self.assertNotIn('fixture-password', (root / 'account_state.json').read_text())

    def test_step_progression_and_resume_detection(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            rec = account_store.update_account('a@test.net', step='form_filled', row=1, root=root)
            self.assertEqual(rec['step'], 'form_filled')
            self.assertFalse(account_store.should_open_resume(rec))

            rec = account_store.update_account('a@test.net', step='signed_up_unverified', signed_up=True, root=root)
            self.assertTrue(rec['signed_up'])
            self.assertTrue(account_store.should_open_resume(rec))

            rec = account_store.record_verified('a@test.net', 'register', row=1, user_id='999', root=root)
            self.assertTrue(rec['email_verified'])
            self.assertEqual(rec['status'], 'email_verified')
            self.assertFalse(account_store.is_completed(rec))

            rec = account_store.record_api_key(
                'a@test.net',
                {'username': '999', 'password': 'secret-password-hex', 'token': 'Basic OT Tokens', 'remaining_count': 500},
                row=1,
                root=root,
            )
            self.assertEqual(rec['status'], 'success')
            self.assertEqual(rec['step'], 'success')
            self.assertTrue(account_store.is_completed(rec))

            # Completed account must never regress when an error/update arrives later.
            rec2 = account_store.update_account('a@test.net', step='login_required', status='needs_review', root=root)
            self.assertEqual(rec2['status'], 'success')
            self.assertEqual(rec2['step'], 'success')

            # API files must be exported cleanly with user_id & api_username formatted as Text for Excel.
            with (root / 'api_keys.csv').open(encoding='utf-8-sig', newline='') as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['email'], 'a@test.net')
            self.assertEqual(rows[0]['user_id'], '="999"')
            self.assertEqual(rows[0]['api_username'], '="999"')
            self.assertEqual(rows[0]['api_password'], 'secret-password-hex')
            self.assertEqual(rows[0]['api_remaining'], '500')
            self.assertTrue((root / 'api_keys.xlsx').exists())

    def test_18_digit_ids_preserved_as_text_in_csv_and_xlsx(self):
        import zipfile
        snowflake = '261230880674828288'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            account_store.record_api_key(
                'b@test.net',
                {
                    'user_id': snowflake,
                    'username': snowflake,
                    'password': 'fixture-password-1234',
                    'token': 'Basic Zml4dHVyZQ==',
                    'remaining_count': 50,
                },
                row=1,
                root=root,
            )
            with (root / 'api_keys.csv').open(encoding='utf-8-sig', newline='') as stream:
                row = next(csv.DictReader(stream))
            self.assertEqual(row['user_id'], f'="{snowflake}"')
            self.assertEqual(row['api_username'], f'="{snowflake}"')

            with zipfile.ZipFile(root / 'api_keys.xlsx') as zf:
                sheet_xml = zf.read('xl/worksheets/sheet1.xml').decode('utf-8')
            self.assertEqual(sheet_xml.count(f'>{snowflake}</t>'), 2)

    def test_legacy_results_jsonl_migrates_as_verified_needing_api(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'results.jsonl').write_text(
                json.dumps({'email': 'Legacy@Test.Net', 'status': 'email_verified', 'at': '2026-12-30T04:00:00+00:00'}) + '\n',
                encoding='utf-8',
            )
            states = account_store.load_all_states(root=root)
            rec = states['legacy@test.net']
            self.assertTrue(rec['email_verified'])
            self.assertFalse(rec['api_fetched'])
            self.assertEqual(rec['step'], 'email_verified')
            self.assertTrue(account_store.should_open_resume(rec))
            self.assertFalse(account_store.is_completed(rec))


if __name__ == '__main__':
    unittest.main()
