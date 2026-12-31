"""Regression coverage for accepted CAPTCHA followed by signup rejection."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from browser_flow import EchoTikFlow
from controller_worker import save_diagnostics
from flow_state import AutoSteps
from mail_otp import MailAccount


class SignupRejectionTests(unittest.IsolatedAsyncioTestCase):
    def test_script_error_metadata_omits_messages_and_query_secrets(self):
        flow = self.flow()
        error = SimpleNamespace(name='TypeError', message='private message',
                                stack='fn@https://echotik.live/_next/static/collector.js?token=private-token:1:2\nhttps://echotik.live/api/v1/email/verify/private-path')
        flow._on_page_error(error)
        record = json.dumps(flow.script_errors)
        self.assertIn('collector.js', record)
        for secret in ('private-token', 'private-path', 'private message'):
            self.assertNotIn(secret, record)

    def flow(self):
        return EchoTikFlow(SimpleNamespace(on=Mock()), MailAccount('fixture@example.com', 'fake', 'fake'))

    async def test_10017_without_message_still_registers_as_a_rejection(self):
        flow = self.flow()
        response = SimpleNamespace(url='https://echotik.live/api/v1/users/signup', status=200,
                                   headers={'content-type': 'application/json', 'x-request-id': 'fixture-request'},
                                   request=SimpleNamespace(resource_type='xhr', method='POST', post_data_json={}),
                                   json=AsyncMock(return_value={'code': '10017', 'data': None}))
        await flow._on_response(response)
        self.assertIn('10017', flow.signup_abnormal)
        self.assertEqual(flow.signup_response['request_ids'], {'x-request-id': 'fixture-request'})
        self.assertFalse(flow.signup_retry_allowed)
        with self.assertRaisesRegex(ValueError, 'retry stopped'):
            await flow.submit()

    async def test_successful_captcha_stops_signup_and_redacts_diagnostics(self):
        flow = self.flow()
        response = SimpleNamespace(url='https://echotik.live/api/v1/tools/captcha', status=200,
                                   headers={'content-type': 'application/json'},
                                   request=SimpleNamespace(resource_type='xhr', method='POST', post_data_json={
                                       'ticket': 'private-ticket', 'rand_str': 'private-rand'}),
                                   json=AsyncMock(return_value={'code': 0, 'msg': 'ok'}))
        await flow._on_response(response)
        self.assertTrue(flow.captcha_api_accepted)
        self.assertFalse(flow.signup_retry_allowed)
        with self.assertRaisesRegex(ValueError, 'retry stopped'):
            await flow.submit()
        flow.capture_environment = AsyncMock()
        with tempfile.TemporaryDirectory() as folder, patch('controller_worker.ROOT', Path(folder)):
            path = await save_diagnostics(flow, Path(folder) / 'fixture', 'fixture-fp', 'fixture-route')
            saved = path.read_text(encoding='utf-8')
            record = json.loads(saved)
            self.assertTrue(record['captcha_api_accepted'])
            self.assertEqual(record['fingerprint_id'], 'fixture-fp')
            self.assertNotIn('private-ticket', saved)
            self.assertNotIn('private-rand', saved)


class SignupRejectionBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_captcha_accepted_then_10017_is_not_submitted_twice(self):
        from camoucat.async_api import AsyncNewBrowser
        from playwright.async_api import async_playwright
        requests = []

        async def route(request_route):
            request = request_route.request
            path = request.url.split('echotik.live', 1)[-1]
            if path == '/api/v1/tools/captcha':
                requests.append(path)
                await request_route.fulfill(status=200, content_type='application/json',
                                            body=json.dumps({'code': 0, 'msg': 'ok', 'data': []}))
            elif path == '/api/v1/users/signup':
                requests.append(path)
                await request_route.fulfill(status=200, content_type='application/json',
                                            headers={'x-request-id': 'fixture-10017'}, body=json.dumps({
                                                'code': 10017, 'msg': 'Registration failed due to abnormal operation.'}))
            elif path == '/register':
                await request_route.fulfill(status=200, content_type='text/html', body='''
                  <input id="register-email"><input id="register-password" type="password">
                  <button onclick="signup()">Sign Up</button><div id="result"></div>
                  <script>async function signup() {
                    document.body.dataset.clicks = Number(document.body.dataset.clicks || 0) + 1;
                    await fetch('/api/v1/tools/captcha', {method:'POST',headers:{'Content-Type':'application/json'},
                      body:JSON.stringify({ticket:'private-ticket',rand_str:'private-rand',email:'fixture@example.com'})});
                    const response=await fetch('/api/v1/users/signup', {method:'POST',headers:{'Content-Type':'application/json'},
                      body:JSON.stringify({email:'fixture@example.com',password:'private-password',
                                           _registration_fingerprint_result:'private-proof'})});
                    document.querySelector('#result').textContent=(await response.json()).msg;
                  }</script>''')
            else:
                await request_route.fulfill(status=200, content_type='text/html', body='')

        async with async_playwright() as pw:
            browser = await AsyncNewBrowser(pw, headless=True, os='windows', telemetry=False)
            try:
                page = await browser.new_page()
                await page.route('**/*', route)
                flow = EchoTikFlow(page, MailAccount('fixture@example.com', 'fake', 'fake'))
                await page.goto('https://echotik.live/register')
                await page.locator('#register-email').fill('fixture@example.com')
                await page.locator('#register-password').fill('fixture-password')
                await flow.submit()
                await page.get_by_text('Registration failed due to abnormal operation.', exact=True).wait_for()
                flow.last_submit_mono -= 5
                probe = await flow.inspect()
                self.assertEqual(probe['stage'], 'signup_abnormal')
                self.assertTrue(probe['captcha_api_accepted'])
                self.assertIsNone(AutoSteps().next_action(probe, submitted=True))
                with self.assertRaisesRegex(ValueError, 'retry stopped'):
                    await flow.submit()
                self.assertEqual(await page.locator('body').get_attribute('data-clicks'), '1')
                self.assertEqual(requests, ['/api/v1/tools/captcha', '/api/v1/users/signup'])
                await flow.capture_environment()
                self.assertIn('cpu', flow.runtime_metadata)
                self.assertEqual(flow.signup_response['request_ids']['x-request-id'], 'fixture-10017')
                diagnostics = json.dumps(flow.diagnostics())
                for secret in ('private-ticket', 'private-rand', 'private-password', 'private-proof'):
                    self.assertNotIn(secret, diagnostics)
                self.assertTrue(flow.signup_request_shape['fields']['_registration_fingerprint_result']['nonempty'])
            finally:
                await browser.close()
