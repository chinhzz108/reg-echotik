"""Observed EchoTik signup, login, onboarding, email-verification and API-key flow."""
import asyncio
import base64
import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse
from exact_ids import exact_id

from flow_state import ABNORMAL_SIGNUP_RE, EXISTING_RE, LOGIN_ERROR_RE, classify, otp_indices
from mail_otp import MailError, access_token, recent_headers
from mail_verify import find_verification_link

PROBE = r'''() => {
 const visible = e => !!(e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
 const text = document.body ? document.body.innerText : '';
 const field = id => document.getElementById(id);
 const inputs = Array.from(document.querySelectorAll('input')).map((e,index) => ({
   index, visible:visible(e), id:e.id, name:e.name, type:e.type, placeholder:e.placeholder,
   autocomplete:e.autocomplete, maxlength:e.maxLength,
   label:Array.from(e.labels || []).map(l=>l.innerText).join(' ')
 })).filter(e=>e.visible);
 const regEmail = field('register-email');
 const regPass = field('register-password');
 const loginEmail = field('email');
 const loginPass = field('password');
 const signup_form = visible(regEmail);
 const login_form = !signup_form && visible(loginEmail) && visible(loginPass);
 const headerLinks = Array.from(document.querySelectorAll('header a, header button, nav a, nav button'))
   .filter(visible).map(e => (e.innerText || '').trim().toLowerCase());
 const hasLogin = headerLinks.some(t => t === 'login' || t === 'log in' || t === 'sign in');
 const hasSignUp = headerLinks.some(t => t === 'sign up' || t === 'signup' || t === 'register');
 return {text, inputs,
   signup_form,
   password_ready:!!(regPass && regPass.value.length >= 8),
   login_form,
   login_email:loginEmail ? loginEmail.value : '',
   login_password_ready:!!(loginPass && loginPass.value.length >= 8),
   guest_header:hasLogin && hasSignUp,
   onboarding:visible(field('role_input')) && visible(field('name_input')),
   onboarding_email:field('email_input') ? field('email_input').value : '',
   display_name:field('name_input') ? field('name_input').value : '',
   email_unverified:/The registered email is not verified|Please verify your email:|Your email address is not verified/i.test(text),
   captcha:/slide to complete the puzzle|drag.*puzzle|\u62d6\u52a8\u4e0b\u65b9\u62fc\u56fe/i.test(text),
   buttons:Array.from(document.querySelectorAll('button')).filter(visible).map(e=>(e.innerText || e.getAttribute('aria-label') || '').trim())};
}'''

# The Tencent SDK preloads an iframe before a challenge is shown. Playwright's
# is_visible() also accepts a one-pixel frame or an opacity-zero ancestor.
CHALLENGE_VISIBLE = r'''element => {
 const rect = element.getBoundingClientRect();
 if (rect.width < 80 || rect.height < 80) return false;
 const width = Math.min(rect.right, innerWidth) - Math.max(rect.left, 0);
 const height = Math.min(rect.bottom, innerHeight) - Math.max(rect.top, 0);
 if (width < 80 || height < 80) return false;
 for (let node = element; node; node = node.parentElement) {
   const style = getComputedStyle(node);
   if (style.display === 'none' || style.visibility === 'hidden' ||
       style.visibility === 'collapse' || Number(style.opacity) <= 0.05) return false;
 }
 return true;
}'''


def official_page(url):
    parsed = urlparse(url)
    return parsed.scheme == 'https' and parsed.hostname == 'echotik.live'


def _flatten_error_text(payload):
    if not isinstance(payload, dict):
        return ''
    parts = []
    for key in ('msg', 'message', 'error'):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    errors = payload.get('errors')
    if isinstance(errors, dict):
        for val in errors.values():
            if isinstance(val, list):
                parts.extend(str(item) for item in val if item)
            elif val:
                parts.append(str(val))
    elif isinstance(errors, list):
        parts.extend(str(item) for item in errors if item)
    return ' | '.join(parts)


class EchoTikFlow:
    def __init__(self, page, account, notify=lambda *a, **k: None, password=''):
        self.page, self.account, self.notify = page, account, notify
        self.password = password or ''
        self.name = account.email.split('@')[0]
        self.token = None
        self.submitted = False
        self.login_submitted = False
        self.expect_authenticated = False
        self.existing_detected = False
        self.signup_abnormal = ''
        self.signup_response = None
        self.network_events = []
        self.captcha_api_responses = []
        self.signup_request_shape = None
        self.captcha_started = False
        self.captcha_answer_accepted = False
        self.captcha_api_accepted = False
        self.runtime_metadata = {}
        self.script_errors = []
        self.last_submit_mono = 0.0
        self.login_error = ''
        self.last_api_error = ''
        self.api_user = None
        self.api_unauthenticated = False
        self.api_keys_payload = None
        self.api_keys_seen = False
        self.api_key_observation = {}
        self.api_overview = None
        self.trial_response = None
        self.opened_verify_urls = set()
        self.fresh_signup_at = None
        self._listener_attached = False
        self._attach_listeners()

    def _attach_listeners(self):
        if self._listener_attached:
            return
        self._listener_attached = True
        self.page.on('response', lambda resp: asyncio.create_task(self._on_response(resp)))
        self.page.on('requestfailed', self._on_request_failed)
        self.page.on('pageerror', self._on_page_error)

    def _on_page_error(self, error):
        if len(self.script_errors) < 40:
            item = {'type': str(getattr(error, 'name', type(error).__name__))[:80],
                    'at': datetime.now(timezone.utc).isoformat()}
            sources = []
            for source in re.findall(r'https?://[^\s)]+', str(getattr(error, 'stack', '') or '')):
                parsed = urlparse(source)
                path = re.sub(r':\d+(?::\d+)?$', '', parsed.path)
                if path.endswith('.js'):
                    metadata = {'host': parsed.hostname, 'file': path.rsplit('/', 1)[-1]}
                    if metadata not in sources:
                        sources.append(metadata)
            item['script_sources'] = sources[:8]
            self.script_errors.append(item)

    @property
    def signup_retry_allowed(self):
        return not (self.captcha_started or self.captcha_answer_accepted or self.captcha_api_accepted
                    or (self.signup_response or {}).get('code') in (10017, '10017')
                    or (self.signup_response or {}).get('http_status') == 429
                    or '429' in self.signup_abnormal)

    async def capture_environment(self):
        """Observe ordinary runtime metadata; never read or alter device-proof contents."""
        try:
            self.runtime_metadata = await self.page.evaluate(r'''() => {
              const gl = document.createElement('canvas').getContext('webgl');
              const ext = gl && gl.getExtension('WEBGL_debug_renderer_info');
              return {user_agent:navigator.userAgent, cpu:navigator.hardwareConcurrency,
                language:navigator.language, timezone:Intl.DateTimeFormat().resolvedOptions().timeZone,
                screen:{width:screen.width,height:screen.height,color_depth:screen.colorDepth},
                window:{width:innerWidth,height:innerHeight},
                webgl:ext ? {vendor:gl.getParameter(ext.UNMASKED_VENDOR_WEBGL),
                  renderer:gl.getParameter(ext.UNMASKED_RENDERER_WEBGL)} : null,
                scripts:[...document.scripts].filter(s=>s.src).slice(0,60).map(s=>{
                  const u=new URL(s.src);return {host:u.hostname,path:u.pathname};})};
            }''')
        except Exception:
            self.runtime_metadata = {'capture_failed': True}

    def diagnostics(self):
        return {'captured_at': datetime.now(timezone.utc).isoformat(),
                'signup_response': self.signup_response,
                'signup_request_shape': self.signup_request_shape,
                'captcha_api_responses': self.captcha_api_responses,
                'captcha_started': self.captcha_started,
                'captcha_answer_accepted': self.captcha_answer_accepted,
                'captcha_api_accepted': self.captcha_api_accepted,
                'signup_retry_allowed': self.signup_retry_allowed,
                'signup_abnormal': self.signup_abnormal,
                'last_api_error': self.last_api_error,
                'network_events': self.network_events,
                'runtime': self.runtime_metadata, 'script_errors': self.script_errors}

    def _on_request_failed(self, request):
        parsed = urlparse(request.url)
        host = parsed.hostname or ''
        if any(host == domain or host.endswith('.' + domain)
               for domain in ('echotik.live', 'echotik.com', 'qcloud.com', 'gtimg.com', 'qq.com')):
            self.network_events.append({'host': host, 'path': parsed.path,
                                        'failure': str(request.failure or '')[:120]})
            self.network_events = self.network_events[-80:]

    async def _on_response(self, resp):
        try:
            url = resp.url
            path = urlparse(url).path
            signup_path = bool(re.search(r'/(?:register|signup|sign-up|registrations?)(?:/|$)', path))
            request = getattr(resp, 'request', None)
            method = getattr(request, 'method', '')
            request_shape = {}
            if signup_path or path == '/api/v1/tools/captcha':
                try:
                    body = request.post_data_json
                    if isinstance(body, dict):
                        request_shape = {key: {'type': type(value).__name__, 'nonempty': bool(value)}
                                         for key, value in body.items()}
                except Exception:
                    pass
                if signup_path:
                    self.signup_request_shape = {'method': method, 'fields': request_shape}
            host = urlparse(url).hostname or ''
            related = any(host == domain or host.endswith('.' + domain)
                          for domain in ('echotik.live', 'echotik.com', 'qcloud.com', 'gtimg.com', 'qq.com'))
            if related and getattr(getattr(resp, 'request', None), 'resource_type', '') in ('fetch', 'xhr'):
                item = {'host': host, 'path': path, 'method': method, 'http_status': resp.status,
                        'at': datetime.now(timezone.utc).isoformat()}
                if not host.endswith(('echotik.live', 'echotik.com')) and 'verify' in path.lower():
                    try:
                        text = await resp.text()
                        # Read ordinary JSON/JSONP result codes; never keep tickets or payloads.
                        first, last = text.find('{'), text.rfind('}')
                        parsed_result = json.loads(text[first:last+1]) if first >= 0 and last > first else {}
                        item['result'] = {key: parsed_result[key] for key in
                                          ('errorCode', 'errorMessage', 'error_code', 'error_msg', 'ret', 'code', 'msg')
                                          if isinstance(parsed_result.get(key), (str, int, float, bool))}
                        if parsed_result.get('errorCode') in (0, '0'):
                            self.captcha_answer_accepted = True
                    except Exception:
                        pass
                self.network_events.append(item)
                self.network_events = self.network_events[-80:]
            if not official_page(url) or not path.startswith('/api/'):
                return
            if signup_path and resp.status == 429:
                self.signup_abnormal = 'HTTP 429: server rate limit; stop automatic signup requests.'
                self.last_api_error = self.signup_abnormal
                self.signup_response = {'http_status': 429, 'message': self.signup_abnormal}
                return
            ct = (resp.headers or {}).get('content-type', '')
            if 'json' not in ct.lower():
                return
            payload = await resp.json()
            if not isinstance(payload, dict):
                return
            code = payload.get('code')
            data = payload.get('data')
            if path == '/api/v1/tools/captcha':
                self.captcha_started = True
                if resp.status == 200 and code in (0, '0'):
                    self.captcha_api_accepted = True
                self.captcha_api_responses.append({
                    'method': method, 'http_status': resp.status, 'code': code,
                    'message': _flatten_error_text(payload)[:240],
                    'request_fields': request_shape,
                    'data_type': type(data).__name__,
                    'data_fields': list(data)[:20] if isinstance(data, dict) else [],
                })
                self.captcha_api_responses = self.captcha_api_responses[-8:]
            if signup_path:
                self.signup_response = {'http_status': resp.status, 'code': code,
                                        'message': _flatten_error_text(payload)[:240],
                                        'fields': list(payload)[:20],
                                        'at': datetime.now(timezone.utc).isoformat(),
                                        'request_ids': {key: str(value)[:160] for key, value in (resp.headers or {}).items()
                                                        if key.lower() in ('x-request-id', 'x-correlation-id', 'traceparent', 'cf-ray')}}
                if code in (0, '0'):
                    self.signup_abnormal = ''

            if path == '/api/v1/users':
                if code in (0, '0') and isinstance(data, dict) and data.get('email'):
                    self.api_user = data
                    self.api_unauthenticated = False
                    if data['email'].casefold() == self.account.email.casefold() and data.get('name'):
                        self.name = data['name']
                elif code in (1001, '1001') or resp.status == 401:
                    self.api_unauthenticated = True
            elif path == '/api/v1/open/apikey':
                self.api_key_observation = {'http_status': resp.status, 'code': code,
                                            'data_type': type(data).__name__,
                                            'key_count': len(data) if isinstance(data, list) else None}
                if code in (0, '0') and isinstance(data, list):
                    self.api_keys_payload = data
                    self.api_keys_seen = True
            elif path == '/api/v1/open/overview':
                if code in (0, '0') and isinstance(data, dict):
                    self.api_overview = data
            elif path == '/api/v1/open/pay/trial':
                self.trial_response = payload
            elif signup_path and code not in (0, '0', None):
                err = _flatten_error_text(payload) or ('Signup rejected (code 10017).' if code in (10017, '10017') else '')
                if err:
                    self.last_api_error = err[:240]
                    if EXISTING_RE.search(err):
                        self.existing_detected = True
                    elif code in (10017, '10017') or ABNORMAL_SIGNUP_RE.search(err) or re.search(r'abnormal|retry|busy|fail', err, re.I):
                        self.signup_abnormal = err[:200]
            elif 'login' in path and code not in (0, '0', None):
                err = _flatten_error_text(payload)
                if err and not re.search(r'captcha|slider|verify.*human', err, re.I):
                    self.last_api_error = err[:240]
                    if LOGIN_ERROR_RE.search(err) or resp.status in (401, 422):
                        self.login_error = err[:240]
        except Exception:
            pass

    async def frame_visible(self, frame):
        """A nested challenge is visible only when every ancestor iframe is visible."""
        current = frame
        try:
            while current != self.page.main_frame:
                element = await current.frame_element()
                if not await element.is_visible() or not await element.evaluate(CHALLENGE_VISIBLE):
                    return False
                current = current.parent_frame
                if current is None:
                    return False
            return True
        except Exception:
            return False

    async def challenge_visible(self):
        # Current Tencent builds can render in the main document, with an
        # offscreen (-1000000px) preloader that still contributes to innerText.
        inline = self.page.locator('#tCaptchaDyContent, .tencent-captcha-dy__content')
        for number in range(min(await inline.count(), 8)):
            element = inline.nth(number)
            if await element.is_visible() and await element.evaluate(CHALLENGE_VISIBLE):
                return True
        for frame in self.page.frames:
            if frame == self.page.main_frame or not re.search(r'captcha|turing|cap_union', frame.url, re.I):
                continue
            try:
                if await self.frame_visible(frame):
                    return True
            except Exception:
                pass
        return False

    async def dismiss_popups(self):
        """Dismiss visible promotions/tours, keeping account forms and challenges."""
        if not official_page(self.page.url) or await self.challenge_visible():
            return 0
        closed = 0
        close_name = re.compile(r'^(?:close(?: (?:dialog|popup|modal|window|messenger))?|dismiss|skip|not now|later|no thanks|cancel|got it|[x×✕]|关闭|跳过|取消)$', re.I)
        for _ in range(4):
            changed = False
            dialogs = self.page.locator('[role="dialog"], [role="alertdialog"], [aria-modal="true"], .ant-modal-content, .el-dialog, .modal-content')
            for index in reversed(range(min(await dialogs.count(), 10))):
                dialog = dialogs.nth(index)
                if not await dialog.is_visible():
                    continue
                if await dialog.locator('#register-email, #email, #role_input, input[autocomplete="one-time-code"], iframe[src*="captcha" i], iframe[src*="turing" i]').count():
                    continue
                buttons = dialog.get_by_role('button', name=close_name)
                for number in range(min(await buttons.count(), 8)):
                    button = buttons.nth(number)
                    if await button.is_visible() and await button.is_enabled():
                        try:
                            await button.click(timeout=1500)
                            await asyncio.sleep(0.15)
                            if not await dialog.is_visible():
                                changed = True
                                break
                        except Exception:
                            continue
                if not changed:
                    icons = dialog.locator('.ant-modal-close, .el-dialog__headerbtn, button[data-dismiss="modal"], button[data-testid="modal-close"]')
                    for number in range(min(await icons.count(), 3)):
                        if await icons.nth(number).is_visible():
                            try:
                                await icons.nth(number).click(timeout=1500)
                                await asyncio.sleep(0.15)
                                if not await dialog.is_visible():
                                    changed = True
                                    break
                            except Exception:
                                continue
                if changed:
                    break
                await self.page.keyboard.press('Escape')
                await asyncio.sleep(0.15)
                if not await dialog.is_visible():
                    changed = True
                    break
            if not changed:
                close = self.page.get_by_role('button', name=re.compile(r'^(?:close(?: (?:dialog|popup|modal|messenger))?|dismiss|关闭)$', re.I))
                for number in range(min(await close.count(), 5)):
                    btn = close.nth(number)
                    if await btn.is_visible() and await btn.is_enabled():
                        try:
                            await btn.click(timeout=1500)
                            await asyncio.sleep(0.15)
                            if not await btn.is_visible():
                                changed = True
                                break
                        except Exception:
                            continue
            if not changed:
                break
            closed += 1
            self.notify('popup_closed', message='Closed a blocking popup; continuing the account flow.')
        return closed

    async def click(self, locator):
        from playwright.async_api import TimeoutError as BrowserTimeout
        await self.dismiss_popups()
        try:
            # Page transitions are observed by inspect(); waiting for every
            # scheduled navigation here can report a completed click as failed.
            await locator.click(timeout=12000, no_wait_after=True)
        except BrowserTimeout:
            if not await self.dismiss_popups():
                raise
            await locator.click(timeout=12000, no_wait_after=True)

    async def safe_click(self, locator):
        """Clear any non-modal floating overlay (such as the AI agent dock) then perform a real click."""
        await self.dismiss_popups()
        try:
            await locator.evaluate(r'''el => {
                const r = el.getBoundingClientRect();
                if (!r.width || !r.height) return;
                for (let attempt = 0; attempt < 5; attempt++) {
                    const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                    if (!top || top === el || el.contains(top)) break;
                    if (top.closest('iframe, [role="dialog"], [aria-modal="true"]')) break;
                    let blocker = top;
                    while (blocker.parentElement && blocker.parentElement !== document.body) {
                        const pos = getComputedStyle(blocker).position;
                        if (pos === 'fixed' || pos === 'sticky') break;
                        blocker = blocker.parentElement;
                    }
                    if (blocker === document.body || blocker.contains(el)) break;
                    blocker.style.pointerEvents = 'none';
                    blocker.style.visibility = 'hidden';
                }
            }''')
        except Exception:
            pass
        await self.click(locator)

    async def choose_preset(self, selector, label, preferred=None, exclude_texts=()):
        excluded = {t.casefold() for t in exclude_texts}
        await self.click(self.page.locator(selector))
        options = self.page.get_by_role('option')
        await options.first.wait_for(state='visible', timeout=8000)
        candidates = []
        for index in range(await options.count()):
            option = options.nth(index)
            if not await option.is_visible() or not await option.is_enabled() or await option.get_attribute('aria-disabled') == 'true':
                continue
            text = (await option.inner_text()).strip()
            if not text or text.casefold() in excluded or re.search(r'\bother\b|khác|^(?:select|choose|please select)\b', text, re.I):
                continue
            candidates.append((text, option))
        if not candidates:
            raise ValueError(f'No preset {label} option is available; Other was not selected.')
        chosen = next((item for item in candidates if preferred and re.match(re.escape(preferred) + r'\b', item[0], re.I)), candidates[0])
        await self.click(chosen[1])
        self.notify('profile_option', message=f'{label}: {chosen[0][:100]} (preset option).')
        return chosen[0]

    async def inspect(self):
        if not official_page(self.page.url):
            return {'stage': 'review', 'password_ready': False, 'login_password_ready': False, 'buttons': []}
        probe = await self.page.evaluate(PROBE)
        if probe['onboarding']:
            onb_email = (probe['onboarding_email'] or '').strip()
            if onb_email and onb_email.casefold() != self.account.email.casefold():
                raise ValueError('The current browser account differs from the selected CSV account.')
            self.name = probe['display_name'] or self.name

        path = urlparse(self.page.url).path
        probe['dashboard'] = path == '/board'
        probe['api_platform'] = path.startswith('/platform/')
        probe['existing_account'] = self.existing_detected
        # Ignore stale abnormal toast immediately after a fresh click until toast settles (~4s).
        submit_settled = (asyncio.get_running_loop().time() - self.last_submit_mono) >= 4.0 if self.last_submit_mono else True
        probe['signup_abnormal'] = bool(self.signup_abnormal) if submit_settled else False
        probe['abnormal_error'] = self.signup_abnormal
        probe['captcha_answer_accepted'] = self.captcha_answer_accepted
        probe['captcha_api_accepted'] = self.captcha_api_accepted
        probe['login_failed'] = bool(self.login_error)
        probe['login_error'] = self.login_error
        probe['last_api_error'] = self.last_api_error
        probe['user_id'] = ''
        probe['email_verified_at'] = ''
        probe['api_user_unverified'] = False

        api_matches = False
        if isinstance(self.api_user, dict) and self.api_user.get('email'):
            api_email = self.api_user['email'].strip()
            if api_email.casefold() != self.account.email.casefold():
                raise ValueError('The current browser account differs from the selected CSV account.')
            probe['user_id'] = exact_id(self.api_user.get('user_id') or '', 'user_id')
            verified_at = self.api_user.get('email_verified_at') or ''
            probe['email_verified_at'] = str(verified_at)
            if verified_at:
                api_matches = True
            elif not probe['onboarding'] and not probe['signup_form'] and not probe['login_form']:
                probe['api_user_unverified'] = True

        # CAPTCHA is hosted in a separate iframe, not in the site's body text.
        probe['captcha'] = await self.challenge_visible()
        self.captcha_started = self.captcha_started or probe['captcha']
        probe['captcha_started'] = self.captcha_started
        probe['signup_retry_allowed'] = self.signup_retry_allowed
        probe['account_matches'] = api_matches or bool(re.search(r'Hi,?\s*' + re.escape(self.name) + r'(?![\w])', probe['text'], re.I))
        probe['login_required'] = bool(
            self.expect_authenticated
            and not probe['signup_form']
            and not probe['login_form']
            and not probe['onboarding']
            and not probe['account_matches']
            and not probe['email_unverified']
            and not probe['api_user_unverified']
            and (self.api_unauthenticated or probe.get('guest_header'))
        )
        probe['otp_indices'] = otp_indices(probe['inputs'], probe['text'])
        probe['path'] = path
        snippet = ' '.join((probe.get('text') or '').split())[:100]
        probe['snippet'] = snippet
        # Suppress DOM-text abnormal classification during the 4s cooldown right after a Sign Up click
        # so a fading toast from click #1 never triggers an immediate duplicate click #2.
        probe['stage'] = classify(probe, submitted=self.submitted and submit_settled)
        probe['diagnosis'] = self.describe_probe(probe)
        return probe

    def describe_probe(self, probe):
        stage = probe.get('stage', 'review')
        path = probe.get('path') or urlparse(self.page.url).path or '/'
        if stage == 'form':
            return 'Chưa signup (đang ở form /register)'
        if stage == 'signup_abnormal':
            if not probe.get('signup_retry_allowed', True):
                code = (self.signup_response or {}).get('code', '')
                return f"Đăng ký bị từ chối (code {code}); dừng gửi lại, lưu chẩn đoán"
            return f"Bị lỗi abnormal khi Sign Up ({probe.get('abnormal_error') or 'toast abnormal'}) -> cho phép thử thêm một lần, giữ nguyên phiên"
        if stage == 'existing':
            return 'Email đã signup trước đó -> tự chuyển /login'
        if stage == 'login_required':
            return 'Đã signup nhưng chưa đăng nhập -> tự chuyển /login'
        if stage == 'login':
            return 'Đang ở trang /login -> tự đăng nhập'
        if stage == 'login_failed':
            return f"Kẹt đăng nhập: {probe.get('login_error') or 'sai mật khẩu / lỗi login'}"
        if stage == 'captcha':
            return f'Phát hiện CAPTCHA tại {path} -> chờ bộ giải ZIP'
        if stage == 'onboarding':
            return 'Đã signup, chưa xong Onboarding -> tự điền hồ sơ'
        if stage == 'email_link':
            return 'Đã signup, CHƯA verify email -> tự gửi & mở link'
        if stage == 'verify_failed':
            return 'Link verify lỗi/hết hạn -> tự về /board gửi link mới'
        if stage == 'success':
            v_at = probe.get('email_verified_at') or 'OK'
            return f'Đã verify email ({v_at}) -> sẵn sàng lấy API key'
        if stage == 'registered':
            return 'Vừa đăng ký xong -> đang kiểm tra bước tiếp theo'
        if stage == 'otp':
            return 'Đang yêu cầu mã OTP xác minh'
        return f"Đang kiểm tra trang {path} ({probe.get('snippet', '')[:50]})"

    async def probe_board_status(self):
        """Navigate to /board briefly so /api/v1/users reveals ground-truth account status."""
        self.api_user = None
        await self.page.goto('https://echotik.live/board', wait_until='domcontentloaded', timeout=60000)
        deadline = asyncio.get_running_loop().time() + 5
        while asyncio.get_running_loop().time() < deadline and self.api_user is None and not self.api_unauthenticated:
            await asyncio.sleep(0.25)
        return await self.inspect()

    async def submit(self):
        if not self.signup_retry_allowed:
            raise ValueError('Signup retry stopped after CAPTCHA, signup rejection or HTTP 429; inspect the saved rejection diagnostics.')
        probe = await self.inspect()
        if not self.signup_retry_allowed:
            raise ValueError('Signup retry stopped after CAPTCHA, signup rejection or HTTP 429.')
        if probe['stage'] not in ('form', 'signup_abnormal') or not probe['password_ready']:
            raise ValueError('The signup form and a password of at least 8 characters are required.')
        email = await self.page.locator('#register-email').input_value()
        if email.casefold() != self.account.email.casefold():
            raise ValueError('The selected email no longer matches the browser form.')
        self.existing_detected = False
        self.signup_abnormal = ''
        self.last_api_error = ''
        await self.click(self.page.get_by_role('button', name='Sign Up', exact=True))
        self.submitted = True
        self.last_submit_mono = asyncio.get_running_loop().time()

    async def open_login(self):
        """Navigate to EchoTik login and fill the selected account credentials."""
        self.existing_detected = False
        self.signup_abnormal = ''
        self.last_submit_mono = 0.0
        self.login_error = ''
        self.login_submitted = False
        self.expect_authenticated = True
        await self.page.goto('https://echotik.live/login', wait_until='domcontentloaded', timeout=60000)
        if not official_page(self.page.url):
            raise ValueError('Unexpected login destination.')
        # Allow Next.js auth check to redirect away from /login if session cookie is already valid.
        await asyncio.sleep(1.0)
        if urlparse(self.page.url).path != '/login':
            return
        try:
            await self.page.locator('#email').wait_for(state='visible', timeout=8000)
        except Exception:
            return
        await self.fill_login_form()

    async def fill_login_form(self):
        if urlparse(self.page.url).path != '/login':
            return
        if isinstance(self.api_user, dict) and (self.api_user.get('email') or '').casefold() == self.account.email.casefold():
            return
        email_loc = self.page.locator('#email')
        pass_loc = self.page.locator('#password')
        try:
            if not await email_loc.is_visible():
                return
            if (await email_loc.input_value(timeout=2000)).strip().casefold() != self.account.email.casefold():
                await email_loc.fill(self.account.email, timeout=3000)
            if self.password and len(self.password) >= 8 and await pass_loc.is_visible():
                if len(await pass_loc.input_value(timeout=2000)) < 8:
                    await pass_loc.fill(self.password, timeout=3000)
        except Exception:
            # If EchoTik redirected away from /login mid-fill, let the next inspect() handle the new page.
            if urlparse(self.page.url).path != '/login':
                return
            raise

    async def login(self):
        await self.fill_login_form()
        probe = await self.inspect()
        if probe['stage'] != 'login' or not probe['login_password_ready']:
            raise ValueError('The login form and a password of at least 8 characters are required.')
        email = await self.page.locator('#email').input_value()
        if email.casefold() != self.account.email.casefold():
            raise ValueError('The selected email no longer matches the login form.')
        self.login_error = ''
        self.last_api_error = ''
        button = self.page.get_by_role('button', name=re.compile(r'^(?:Log\s*in|Sign\s*in)$', re.I)).first
        await self.click(button)
        self.login_submitted = True
        self.expect_authenticated = True

    async def finish_profile(self):
        probe = await self.inspect()
        if probe['stage'] != 'onboarding':
            raise ValueError('The onboarding form is not ready.')
        # Wait briefly if #email_input is still hydrating from /api/v1/users.
        for _ in range(10):
            onb_email = (probe.get('onboarding_email') or '').strip()
            if onb_email:
                if onb_email.casefold() != self.account.email.casefold():
                    raise ValueError('The current browser account differs from the selected CSV account.')
                break
            await asyncio.sleep(0.25)
            probe = await self.inspect()
        # The user explicitly authorized any role; Creator is a visible option.
        picked_role = await self.choose_preset('#role_input', 'Role', preferred='Creator')
        await asyncio.sleep(0.2)
        await self.choose_preset('#user_source_input', 'Source', exclude_texts=(picked_role,))
        await self.click(self.page.get_by_role('button', name='GET STARTED', exact=True))
        self.fresh_signup_at = datetime.now(timezone.utc).replace(microsecond=0)

    async def check_mail(self):
        self.token = await asyncio.to_thread(access_token, self.account)
        await asyncio.to_thread(recent_headers, self.token, datetime.now(timezone.utc))

    async def _poll_for_link(self, since, deadline, interval, *, allow_fallback=True):
        if self.token is None:
            self.token = await asyncio.to_thread(access_token, self.account)
        started = asyncio.get_running_loop().time()
        refreshed = False
        fallback_used = False
        attempt = 0
        while asyncio.get_running_loop().time() < deadline:
            attempt += 1
            self.notify('mail_poll', attempt=attempt)
            search_since = since
            if allow_fallback and not fallback_used and (asyncio.get_running_loop().time() - started) >= 30:
                search_since = (since - timedelta(minutes=60)).replace(microsecond=0)
                fallback_used = True
            try:
                if self.opened_verify_urls:
                    link = await asyncio.to_thread(
                        find_verification_link, self.token, search_since, self.account.email, self.opened_verify_urls
                    )
                else:
                    link = await asyncio.to_thread(find_verification_link, self.token, search_since, self.account.email)
            except MailError as error:
                if error.http_status == 401 and not refreshed:
                    self.token = await asyncio.to_thread(access_token, self.account)
                    refreshed = True
                    continue
                if error.http_status in (429, 502, 503, 504):
                    await asyncio.sleep(min(error.retry_after or 8, 30, max(0, deadline - asyncio.get_running_loop().time())))
                    continue
                raise
            if link and link['url'] not in self.opened_verify_urls:
                parsed = urlparse(link['url'])
                if not official_page(link['url']) or not parsed.path.startswith('/api/v1/email/verify/'):
                    raise ValueError('The email link is not the observed official verification endpoint.')
                recipients = parse_qs(parsed.query).get('email', [])
                if recipients and recipients[0].casefold() != self.account.email.casefold():
                    raise ValueError('The verification link belongs to another account.')
                return link
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(interval, remaining))
        return None

    async def verify_email(self, timeout=180, interval=3):
        await self.dismiss_popups()
        probe = await self.inspect()
        if probe['stage'] != 'email_link':
            raise ValueError('The account is not waiting for email verification.')
        # Wait briefly for banner email text or /api/v1/users response to finish hydrating.
        matched = False
        match_deadline = asyncio.get_running_loop().time() + 6
        while asyncio.get_running_loop().time() < match_deadline:
            try:
                probe = await self.inspect()
            except Exception:
                await asyncio.sleep(0.4)
                continue
            api_email = (self.api_user or {}).get('email', '')
            if (
                self.account.email.casefold() in probe['text'].casefold()
                or api_email.casefold() == self.account.email.casefold()
            ):
                matched = True
                break
            await asyncio.sleep(0.3)
        if not matched:
            raise ValueError('The verification page does not match the selected email.')

        now_mono = asyncio.get_running_loop().time()
        overall_deadline = now_mono + timeout
        link = None

        # On a fresh signup, EchoTik sends Email #1 automatically right after onboarding.
        # Check Outlook briefly first so we open Email #1 directly without invalidating it via resend.
        if not self.opened_verify_urls:
            self.notify('mail_wait', message='Checking Outlook for automatic signup verification email first.')
            first_window = min(10.0, max(1.5, timeout * 0.25))
            auto_since = ((self.fresh_signup_at - timedelta(seconds=30)) if self.fresh_signup_at else
                          datetime.now(timezone.utc) - timedelta(minutes=60)).replace(microsecond=0)
            link = await self._poll_for_link(
                auto_since,
                min(overall_deadline, now_mono + first_window),
                interval,
                allow_fallback=False,
            )

        if not link:
            send_name = re.compile(r'^(?:send|resend)(?:\s+(?:a|the))?\s+(?:verification\s+)?e-?mail$', re.I)
            buttons = self.page.get_by_role('button', name=send_name)
            try:
                await buttons.first.wait_for(state='visible', timeout=12000)
            except Exception:
                await self.page.goto('https://echotik.live/board', wait_until='domcontentloaded', timeout=60000)
                await self.dismiss_popups()
                fresh = await self.inspect()
                if fresh['stage'] == 'success':
                    return
                if fresh['stage'] != 'email_link':
                    raise ValueError('The account changed state before verification mail could be requested.')
                await buttons.first.wait_for(state='visible', timeout=15000)
            # Retry transient DOM click errors once (e.g. if /board re-renders mid-click).
            for click_try in range(2):
                try:
                    await self.safe_click(buttons.first)
                    break
                except Exception:
                    if click_try == 1:
                        raise
                    await asyncio.sleep(1.5)
                    buttons = self.page.get_by_role('button', name=send_name)
                    await buttons.first.wait_for(state='visible', timeout=8000)
            since = datetime.now(timezone.utc).replace(microsecond=0)
            self.notify('mail_wait', message='Verification email requested. Reading the newest official link.')
            link = await self._poll_for_link(since, overall_deadline, interval, allow_fallback=True)

        if not link:
            raise MailError('No fresh verification link arrived within the allowed wait.')

        # Keep the signed URL unchanged and use the current browser context.
        self.opened_verify_urls.add(link['url'])
        self.api_user = None
        await self.page.goto(link['url'], wait_until='domcontentloaded', timeout=60000)
        self.notify('verification_link_opened', message='Official verification link opened in the same Camoucat session.')
        return

    async def _wait_for_api_key(self, timeout=8):
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if isinstance(self.api_keys_payload, list) and self.api_keys_payload:
                item = self.api_keys_payload[0]
                if isinstance(item, dict) and (item.get('username') or item.get('token')):
                    return item
            if self.api_keys_seen and self.api_keys_payload == []:
                return None
            await asyncio.sleep(0.25)
        return None

    async def _extract_api_key_from_dom(self):
        """Fallback DOM extraction on /platform/api-keys if XHR was already cached."""
        try:
            # Reveal masked password if eye button exists inside API key card.
            eye = self.page.locator('button:has(svg.lucide-eye), button:has(svg.lucide-eye-off)')
            if await eye.count():
                text_before = await self.page.evaluate('() => document.body ? document.body.innerText : ""')
                if '****' in text_before:
                    await eye.first.click(timeout=3000)
                    await asyncio.sleep(0.4)
            text = await self.page.evaluate('() => document.body ? document.body.innerText : ""')
            user_match = re.search(r'username\s*:\s*([A-Za-z0-9_.-]+)', text, re.I)
            pass_match = re.search(r'password\s*:\s*([^\s*]{8,})', text, re.I)
            if user_match and pass_match:
                return {'username': user_match.group(1).strip(), 'password': pass_match.group(1).strip()}
        except Exception:
            pass
        return None

    async def fetch_api_key(self, allow_trial=True):
        """Ensure EchoTik Free Trial API key exists, then fetch and return credentials."""
        self.api_keys_payload = None
        self.api_keys_seen = False
        self.api_key_observation = {}
        self.api_overview = None
        self.trial_response = None
        await self.page.goto('https://echotik.live/platform/api-keys', wait_until='domcontentloaded', timeout=60000)
        await self.dismiss_popups()
        key_item = await self._wait_for_api_key(timeout=15 if not allow_trial else 8)
        if not key_item:
            key_item = await self._extract_api_key_from_dom()

        if not key_item and not allow_trial:
            if not self.api_keys_seen:
                raise ValueError('The existing API key list could not be confirmed.')
            apply_btn = self.page.get_by_role('button', name=re.compile(r'apply\s+for\s+free\s+trial', re.I))
            self.api_key_observation['trial_activation_button_visible'] = bool(
                await apply_btn.count() and await apply_btn.first.is_visible())
            return None

        if not key_item:
            apply_btn = self.page.get_by_role('button', name=re.compile(r'apply\s+for\s+free\s+trial', re.I))
            try:
                await apply_btn.first.wait_for(state='visible', timeout=12000)
            except Exception:
                # One reload fallback if /api/v1/users hydration lagged on a slower proxy.
                await self.page.reload(wait_until='domcontentloaded', timeout=45000)
                await self.dismiss_popups()
                key_item = await self._wait_for_api_key(timeout=6) or await self._extract_api_key_from_dom()
                if not key_item:
                    try:
                        await apply_btn.first.wait_for(state='visible', timeout=8000)
                    except Exception:
                        pass
            if not key_item and await apply_btn.count() and await apply_btn.first.is_visible():
                self.notify('api_trial', message='Applying for EchoTik API free trial to generate API key.')
                await self.safe_click(apply_btn.first)
                deadline = asyncio.get_running_loop().time() + 12
                while asyncio.get_running_loop().time() < deadline and self.trial_response is None:
                    await asyncio.sleep(0.25)
                if isinstance(self.trial_response, dict) and self.trial_response.get('code') not in (0, '0', None):
                    msg = _flatten_error_text(self.trial_response) or 'Free trial API rejected'
                    raise ValueError(f'Free trial API failed: {msg}')
                await asyncio.sleep(2.5)
                self.api_keys_payload = None
                self.api_keys_seen = False
                await self.page.goto('https://echotik.live/platform/api-keys', wait_until='domcontentloaded', timeout=60000)
                await self.dismiss_popups()
                key_item = await self._wait_for_api_key(timeout=10)
                if not key_item:
                    key_item = await self._extract_api_key_from_dom()

        if not key_item:
            raise ValueError('No EchoTik API key found on /platform/api-keys.')

        remaining = 0
        try:
            if not self.api_overview:
                await self.page.goto('https://echotik.live/platform/dashboard', wait_until='domcontentloaded', timeout=30000)
                deadline = asyncio.get_running_loop().time() + 10
                while asyncio.get_running_loop().time() < deadline and self.api_overview is None:
                    await asyncio.sleep(0.25)
            if isinstance(self.api_overview, dict):
                remaining = int(self.api_overview.get('remaining_count', 0) or 0)
            if remaining == 0:
                dash_txt = await self.page.evaluate('() => document.body ? document.body.innerText : ""')
                m = re.search(r'Remaining\s+count\D{0,20}(\d+)', dash_txt, re.I)
                if m:
                    remaining = int(m.group(1))
        except Exception:
            pass

        username = exact_id(key_item.get('username') or '', 'api_username').strip()
        password = str(key_item.get('password') or '').strip()
        token = str(key_item.get('token') or '').strip()
        if not token and username and password:
            token = 'Basic ' + base64.b64encode(f'{username}:{password}'.encode('utf-8')).decode('ascii')
        if not username and not token:
            raise ValueError('Extracted API key payload is empty.')
        return {
            'user_id': exact_id((self.api_user or {}).get('user_id') or username, 'user_id'),
            'email_verified_at': str((self.api_user or {}).get('email_verified_at') or ''),
            'api_username': username,
            'api_password': password,
            'api_token': token,
            'api_created_at': str(key_item.get('create_time') or ''),
            'api_remaining': remaining,
        }
