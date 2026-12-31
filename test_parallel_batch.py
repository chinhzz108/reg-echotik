import csv
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from browser_flow import EchoTikFlow
from exact_ids import exact_id
from mail_otp import MailAccount
from run_parallel_batch import Job, export_exact_ids, select_rows, protect_registered_session


class ExactIDTests(unittest.TestCase):
    def test_registered_followup_is_protected_from_auto_close(self):
        job = Job(1, 'fixture@example.com', '')
        self.assertFalse(protect_registered_session(job, {}))
        self.assertTrue(protect_registered_session(job, {'signed_up': True}))
        for stage in ('onboarding', 'email_link', 'api_claiming', 'followup_wait'):
            job.stage = stage
            self.assertTrue(protect_registered_session(job, {}))

    def test_large_integer_and_leading_zero_text_are_lossless(self):
        self.assertEqual(exact_id(261230880674828289), '261230880674828289')
        self.assertEqual(exact_id('00261230880674828289'), '00261230880674828289')
        with self.assertRaises(ValueError):
            exact_id(float(261230880674828289))

    def test_two_column_export_is_text_and_keeps_every_digit(self):
        with tempfile.TemporaryDirectory() as folder:
            ids = {'user_id': '261230880674828289', 'api_username': '261230880674828291'}
            jobs = [Job(1, 'fixture@example.com', 'fixture:1234:u:p')]
            export_exact_ids(Path(folder), jobs, {'fixture@example.com': ids})
            self.assertEqual(json.loads((Path(folder) / 'account_ids.json').read_text(encoding='utf-8')), [ids])
            with zipfile.ZipFile(Path(folder) / 'account_ids.xlsx') as archive:
                sheet = ET.fromstring(archive.read('xl/worksheets/sheet1.xml'))
            ns = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
            cells = sheet.findall('.//m:row[@r="2"]/m:c', ns)
            self.assertEqual([cell.attrib['t'] for cell in cells], ['inlineStr', 'inlineStr'])
            self.assertEqual([''.join(cell.itertext()) for cell in cells], list(ids.values()))
            self.assertFalse(sheet.findall('.//m:f', ns))
            with (Path(folder) / 'account_ids.csv').open(encoding='utf-8-sig', newline='') as stream:
                saved = next(csv.DictReader(stream))
            self.assertEqual(saved['user_id'], '="261230880674828289"')

    def test_selection_skips_used_verified_and_duplicate_emails(self):
        rows = ['used@x.test', 'ok@x.test', 'OK@x.test', 'done@x.test', 'other@x.test']
        states = {'used@x.test': {'attempts': 1}, 'done@x.test': {'email_verified': True}}
        self.assertEqual(select_rows(rows, states, 1, 2), [2, 5])


class ExistingAPITests(unittest.IsolatedAsyncioTestCase):
    async def test_received_verification_link_does_not_require_send_button(self):
        page = SimpleNamespace(on=Mock(), goto=AsyncMock(), get_by_role=Mock())
        flow = EchoTikFlow(page, MailAccount('fixture@example.com', 'fake', 'fake'))
        flow.dismiss_popups = AsyncMock()
        flow.inspect = AsyncMock(return_value={'stage': 'email_link', 'text': 'Please verify fixture@example.com'})
        link = {'url': 'https://echotik.live/api/v1/email/verify/fixture/token?email=fixture%40example.com'}
        flow._poll_for_link = AsyncMock(return_value=link)
        await flow.verify_email(timeout=4)
        page.get_by_role.assert_not_called()
        page.goto.assert_awaited_once_with(link['url'], wait_until='domcontentloaded', timeout=60000)

    async def test_absent_existing_key_does_not_apply_for_trial(self):
        button = SimpleNamespace(count=AsyncMock(return_value=0), click=AsyncMock())
        page = SimpleNamespace(on=Mock(), goto=AsyncMock(), get_by_role=Mock(return_value=button))
        flow = EchoTikFlow(page, MailAccount('fixture@example.com', 'fake', 'fake'))
        flow.dismiss_popups = AsyncMock()
        flow._extract_api_key_from_dom = AsyncMock(return_value=None)

        async def no_key(**kwargs):
            flow.api_keys_seen = True
            return None

        flow._wait_for_api_key = no_key
        self.assertIsNone(await flow.fetch_api_key(allow_trial=False))
        button.click.assert_not_awaited()
