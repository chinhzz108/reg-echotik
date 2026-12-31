"""Browser integration with locally fulfilled pages; never creates a remote account."""
import json
import unittest
from unittest.mock import patch
from urllib.parse import urlparse

from browser_flow import EchoTikFlow
from flow_state import AutoSteps
from mail_otp import MailAccount, MailError


class BrowserFlowTest(unittest.IsolatedAsyncioTestCase):
    async def test_complete_flow_in_camoucat_fixture(self):
        from playwright.async_api import async_playwright
        from camoucat.async_api import AsyncNewBrowser
        fixture_email = 'fixture@example.com'
        requests = []
        trial_claimed = {'value': False}

        async def route(request_route):
            path = urlparse(request_route.request.url).path
            requests.append(path)
            if path == '/api/v1/open/apikey':
                data = [] if not trial_claimed['value'] else [{
                    'name': 'API Key', 'username': '261230000001', 'password': 'abcdef1234567890abcdef1234567890',
                    'token': 'Basic MjYxMjMwMDAwMDAxOmFiY2RlZjEyMzQ1Njc4OTBhYmNkZWYxMjM0NTY3ODkw',
                    'create_time': '2026-12-30 12:00:00',
                }]
                await request_route.fulfill(status=200, content_type='application/json', body=json.dumps({'code': 0, 'msg': 'ok', 'data': data}))
                return
            if path == '/api/v1/open/pay/trial':
                trial_claimed['value'] = True
                await request_route.fulfill(status=200, content_type='application/json', body=json.dumps({'code': 0, 'msg': 'ok', 'data': []}))
                return
            if path == '/api/v1/open/overview':
                await request_route.fulfill(status=200, content_type='application/json', body=json.dumps({'code': 0, 'msg': 'ok', 'data': {'remaining_count': 500}}))
                return
            if path == '/register':
                body = '''<input id="register-email"><input id="register-password" type="password">
                <button onclick="sessionStorage.setItem('signupClicks', Number(sessionStorage.getItem('signupClicks') || 0) + 1);location.href='/challenge'">Sign Up</button>
                <div role="dialog" style="position:fixed;inset:0;background:white;z-index:100"><h1>Get free trial</h1>
                <button onclick="sessionStorage.setItem('unwantedAction','trial')">Start trial</button>
                <button aria-label="Close" onclick="this.parentElement.remove()">X</button></div>
                <iframe src="/captcha-preload" width="1" height="1"></iframe>
                <div style="opacity:0"><iframe src="/captcha-hidden" width="400" height="200"></iframe></div>
                <iframe src="/captcha-offscreen" width="400" height="200" style="position:absolute;left:-5000px"></iframe>'''
            elif path == '/challenge':
                body = '<iframe src="/captcha-fixture" width="400" height="200"></iframe>'
            elif path == '/captcha-fixture':
                body = '''Synthetic fixture challenge (not a real CAPTCHA).
                <button onclick="parent.location.href='/onboarding'">Continue fixture</button>'''
            elif path == '/onboarding':
                body = '''<h1>Welcome!</h1><input id="name_input" value="fixture">
                <input id="email_input" disabled value="fixture@example.com">
                <div id="role_input" role="combobox" onclick="document.querySelector('#roles').hidden=false">Select role</div>
                <div id="roles" hidden><div role="option" onclick="window.chosenRole='Other';this.parentElement.hidden=true">Other</div>
                <div role="option" onclick="window.chosenRole='Creator';this.parentElement.hidden=true">Creator</div></div>
                <div id="user_source_input" role="combobox" onclick="document.querySelector('#sources').hidden=false"><input></div>
                <div id="sources" hidden><div role="option" onclick="window.chosenSource='Other sources';this.parentElement.hidden=true">Other sources</div>
                <div role="option" onclick="window.chosenSource='Google';this.parentElement.hidden=true">Google</div></div>
                <input id="other_source_input">
                <button onclick="if(window.chosenRole==='Creator' && window.chosenSource==='Google' && !document.querySelector('#other_source_input').value)location.href='/not-verified'">GET STARTED</button>'''
            elif path == '/not-verified':
                body = '''The registered email is not verified. Please verify your email: fixture@example.com
                <button onclick="document.querySelector('#sent').innerText='Email sent'">Send verification email</button><span id="sent"></span>
                <div role="dialog" style="position:fixed;inset:0;background:white;z-index:100"><h1>Join our community</h1>
                <button onclick="sessionStorage.setItem('unwantedAction','join')">Join</button><button onclick="this.parentElement.remove()">Not now</button></div>'''
            elif path.startswith('/api/v1/email/verify/'):
                body = '<script>location.href="/board"</script>'
            elif path == '/board':
                body = '<h1>Hi, fixture</h1><main>Authenticated dashboard fixture</main>'
            elif path == '/platform/api-keys':
                body = '''<h1>API Key Management</h1>
                <button id="trial-btn" onclick="fetch('/api/v1/open/pay/trial').then(()=>location.href='/platform/billing')">Apply for free trial</button>
                <script>fetch('/api/v1/open/apikey');</script>'''
            elif path == '/platform/billing':
                body = '<h1>Billing</h1>'
            elif path == '/platform/dashboard':
                body = '<h1>API Dashboard</h1><script>fetch("/api/v1/open/overview");</script>'
            else:
                body = ''
            await request_route.fulfill(status=200, content_type='text/html', body=body)

        async with async_playwright() as pw:
            browser = await AsyncNewBrowser(pw, headless=True, os='windows', telemetry=False,
                                           main_world_eval=True, i_know_what_im_doing=True)
            try:
                page = await browser.new_page()
                await page.route('**/*', route)
                await page.goto('https://echotik.live/register')
                await page.locator('#register-email').fill(fixture_email)
                await page.locator('#register-password').fill('fixture-password-only')
                self.assertEqual(await page.locator('iframe').count(), 3)
                events = []
                flow = EchoTikFlow(page, MailAccount(fixture_email, 'fake-refresh', 'fake-client'),
                                   lambda event, **data: events.append(event), password='fixture-password-only')
                steps = AutoSteps()
                probe = await flow.inspect()
                self.assertEqual(probe['stage'], 'form')
                self.assertEqual(steps.next_action(probe), 'submit')
                await flow.submit()
                await page.locator('iframe').wait_for()
                await page.frame_locator('iframe').get_by_role('button', name='Continue fixture').wait_for()
                self.assertEqual((await flow.inspect())['stage'], 'captcha')
                self.assertEqual(await flow.dismiss_popups(), 0)
                self.assertEqual(await page.evaluate("mw:() => sessionStorage.getItem('signupClicks')"), '1')
                self.assertIsNone(steps.next_action({'stage': 'form', 'password_ready': True}, submitted=flow.submitted))
                await page.frame_locator('iframe').get_by_role('button', name='Continue fixture').click()
                await page.locator('#role_input').wait_for()
                self.assertEqual((await flow.inspect())['stage'], 'onboarding')
                await flow.finish_profile()
                await page.get_by_role('button', name='Send verification email', exact=True).wait_for()
                self.assertEqual((await flow.inspect())['stage'], 'email_link')
                link = {'url': 'https://echotik.live/api/v1/email/verify/fixture/token?email=fixture%40example.com&nonce=unchanged'}
                with patch('browser_flow.access_token', return_value='fake-access') as refresh, patch('browser_flow.find_verification_link', side_effect=[None, MailError('Expired fixture token', http_status=401), None, link]) as fetch:
                    await flow.verify_email(timeout=8, interval=0.05)
                    self.assertEqual(fetch.call_args.args[2], fixture_email)
                    self.assertEqual(fetch.call_count, 4)
                    self.assertEqual(refresh.call_count, 2)
                await page.get_by_role('heading', name='Hi, fixture').wait_for()
                self.assertEqual((await flow.inspect())['stage'], 'success')
                self.assertEqual(steps.next_action(await flow.inspect(), api_fetched=False), 'fetch_api')
                api_info = await flow.fetch_api_key()
                self.assertEqual(api_info['api_username'], '261230000001')
                self.assertEqual(api_info['api_password'], 'abcdef1234567890abcdef1234567890')
                self.assertEqual(api_info['api_remaining'], 500)
                self.assertIn('verification_link_opened', events)
                self.assertEqual(events.count('mail_poll'), 4)
                self.assertEqual(events.count('popup_closed'), 2)
                self.assertIsNone(await page.evaluate("mw:() => sessionStorage.getItem('unwantedAction')"))
                self.assertTrue(any(path.startswith('/api/v1/email/verify/') for path in requests))
            finally:
                await browser.close()

    async def test_existing_account_auto_login_dock_covered_verify_and_api(self):
        from playwright.async_api import async_playwright
        from camoucat.async_api import AsyncNewBrowser
        fixture_email = 'existing@example.com'
        verified = {'value': False}

        async def route(request_route):
            path = urlparse(request_route.request.url).path
            if path == '/api/v1/auth/register':
                await request_route.fulfill(status=200, content_type='application/json',
                                            body=json.dumps({'code': 422, 'msg': 'The email has already been taken.'}))
                return
            if path == '/api/v1/users':
                await request_route.fulfill(status=200, content_type='application/json', body=json.dumps({
                    'code': 0, 'msg': 'ok',
                    'data': {'user_id': '261230999999', 'name': 'Existing', 'email': fixture_email,
                             'email_verified_at': '2026-12-30 05:00:00' if verified['value'] else None},
                }))
                return
            if path == '/api/v1/open/apikey':
                await request_route.fulfill(status=200, content_type='application/json', body=json.dumps({
                    'code': 0, 'msg': 'ok',
                    'data': [{'name': 'API Key', 'username': '261230999999', 'password': '11223344556677889900aabbccddeeff',
                              'token': 'Basic dGVzdDp0ZXN0', 'create_time': '2026-12-30 05:01:00'}],
                }))
                return
            if path == '/api/v1/open/overview':
                await request_route.fulfill(status=200, content_type='application/json', body=json.dumps({'code': 0, 'msg': 'ok', 'data': {'remaining_count': 200}}))
                return
            if path == '/register':
                body = '''<input id="register-email"><input id="register-password" type="password">
                <button onclick="fetch('/api/v1/auth/register',{method:'POST'})">Sign Up</button>'''
            elif path == '/login':
                body = '''<h1>Welcome to EchoTik</h1>
                <input id="email" type="email"><input id="password" type="password">
                <button onclick="if(document.getElementById('email').value && document.getElementById('password').value.length>=8)location.href='/board'">Login</button>'''
            elif path == '/board':
                if not verified['value']:
                    # Floating AI dock directly covers the Send Verification Email button!
                    body = '''<h1>Hi, Existing</h1>
                    <div style="position:fixed;bottom:0;left:0;right:0;height:50px;background:red">
                      Please verify your email: existing@example.com
                      <button id="send-ver" style="position:fixed;bottom:10px;left:400px;width:200px;height:30px;z-index:1"
                        onclick="window.__sent=true">Send Verification Email</button>
                    </div>
                    <input class="et-board-agent-dock-input" style="position:fixed;bottom:5px;left:380px;width:260px;height:40px;z-index:99">
                    <script>fetch('/api/v1/users');</script>'''
                else:
                    body = '<h1>Hi, Existing</h1><main>Verified!</main><script>fetch("/api/v1/users");</script>'
            elif path.startswith('/api/v1/email/verify/'):
                verified['value'] = True
                body = '<script>location.href="/board"</script>'
            elif path == '/platform/api-keys':
                body = '<h1>API Key Management</h1><script>fetch("/api/v1/open/apikey");</script>'
            elif path == '/platform/dashboard':
                body = '<h1>API Dashboard</h1><script>fetch("/api/v1/open/overview");</script>'
            else:
                body = ''
            await request_route.fulfill(status=200, content_type='text/html', body=body)

        async with async_playwright() as pw:
            browser = await AsyncNewBrowser(pw, headless=True, os='windows', telemetry=False,
                                           main_world_eval=True, i_know_what_im_doing=True)
            try:
                page = await browser.new_page()
                await page.route('**/*', route)
                await page.goto('https://echotik.live/register')
                await page.locator('#register-email').fill(fixture_email)
                await page.locator('#register-password').fill('existing-pass-123')
                flow = EchoTikFlow(page, MailAccount(fixture_email, 'fake-refresh', 'fake-client'),
                                   password='existing-pass-123')
                steps = AutoSteps()
                async with page.expect_response(lambda r: '/api/v1/auth/register' in r.url, timeout=10000):
                    await flow.submit()
                await page.wait_for_timeout(200)
                probe = await flow.inspect()
                self.assertEqual(probe['stage'], 'existing')
                self.assertEqual(steps.next_action(probe, submitted=True), 'switch_to_login')

                await flow.open_login()
                probe = await flow.inspect()
                self.assertEqual(probe['stage'], 'login')
                self.assertTrue(probe['login_password_ready'])
                self.assertEqual(steps.next_action(probe, submitted=True), 'login')
                await flow.login()

                await page.locator('#send-ver').wait_for()
                await page.wait_for_timeout(200)
                probe = await flow.inspect()
                self.assertEqual(probe['stage'], 'email_link')
                link = {'url': 'https://echotik.live/api/v1/email/verify/ex/tok?email=existing%40example.com'}
                with patch('browser_flow.access_token', return_value='fake-access'), patch('browser_flow.find_verification_link', return_value=link):
                    await flow.verify_email(timeout=5, interval=0.05)

                await page.get_by_text('Verified!').wait_for()
                probe = await flow.inspect()
                self.assertEqual(probe['stage'], 'success')
                api_info = await flow.fetch_api_key()
                self.assertEqual(api_info['api_username'], '261230999999')
                self.assertEqual(api_info['api_password'], '11223344556677889900aabbccddeeff')
                self.assertEqual(api_info['api_remaining'], 200)
            finally:
                await browser.close()


if __name__ == '__main__':
    unittest.main()
