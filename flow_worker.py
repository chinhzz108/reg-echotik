"""One visible browser session controlled by local JSON commands from the GUI."""
import asyncio
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from flow_state import classify, otp_indices
from mail_otp import MailError, access_token, find_otp, load_account, recent_headers
from register import proxy_config

ROOT = Path(__file__).resolve().parent


def emit(event, **data):
    print(json.dumps({'event': event, **data}, ensure_ascii=True), flush=True)


def safe_page(url):
    return urlparse(url).hostname == 'echotik.live'


PROBE = r'''() => {
  const visible = e => !!(e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
  const text = document.body ? document.body.innerText : '';
  const inputs = Array.from(document.querySelectorAll('input')).map((e,index) => ({
    index, visible: visible(e), id:e.id, name:e.name, type:e.type,
    placeholder:e.placeholder, autocomplete:e.autocomplete, maxlength:e.maxLength,
    label:Array.from(e.labels || []).map(l => l.innerText).join(' ')
  })).filter(e => e.visible);
  const buttons = Array.from(document.querySelectorAll('button')).filter(visible)
    .map(e => (e.innerText || e.getAttribute('aria-label') || '').trim());
  const email = document.querySelector('#register-email');
  const password = document.querySelector('#register-password');
  const signup_form = !!(email && visible(email));
  const logged = Array.from(document.querySelectorAll('button,a')).filter(visible)
    .some(e => /^(log\s*out|sign\s*out)$/i.test((e.innerText || '').trim()));
  return {text, inputs, buttons, signup_form, authenticated:logged,
    password_ready:!!(password && password.value.length >= 8),
    captcha:/drag.*(?:puzzle|slider)|slide.*verify|\u62d6\u52a8\u4e0b\u65b9\u62fc\u56fe|\u6ed1\u52a8.*\u9a8c\u8bc1/i.test(text)};
}'''


async def main():
    first = sys.stdin.readline()
    start = json.loads(first)
    if start.get('action') != 'start':
        raise ValueError('Missing startup command')
    if os.environ.get('CODEX_SANDBOX_NETWORK_DISABLED') == '1':
        emit('error', message='Network access is disabled in this execution environment.')
        return
    account = load_account(start['csv'], int(start['row']))
    proxy = proxy_config(start.get('proxy'))
    initial_password = start.pop('password', '')
    profile = ROOT / 'profile'
    profile.mkdir(exist_ok=True)
    lock_path = profile / 'controller.lock'
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR)
    if os.fstat(lock_fd).st_size == 0:
        os.write(lock_fd, b'0')
    os.lseek(lock_fd, 0, os.SEEK_SET)
    import msvcrt
    try:
        msvcrt.locking(lock_fd, msvcrt.LK_NBLCK, 1)
    except OSError:
        os.close(lock_fd)
        emit('error', message='Another controller is using this browser profile. Close that session first.')
        return
    context = None
    mail_task = None
    reader_task = None
    try:
        from camoucat.async_api import AsyncNewBrowser
        from camoucat.fingerprints import generate_fingerprint
        from playwright.async_api import async_playwright
        identity = profile / 'fingerprint.json'
        if not identity.exists():
            fingerprint = await asyncio.to_thread(generate_fingerprint, os='windows')
            temporary = identity.with_suffix('.tmp')
            temporary.write_text(json.dumps(fingerprint, indent=2), encoding='utf-8')
            temporary.replace(identity)
        fingerprint = json.loads(identity.read_text(encoding='utf-8'))
        emit('stage', stage='launching', message='Starting Camoucat with the saved fingerprint and selected proxy.')
        async with async_playwright() as pw:
            context = await AsyncNewBrowser(
                pw, persistent_context=True, user_data_dir=str(profile / 'firefox'),
                headless=False, os='windows', fingerprint=fingerprint, proxy=proxy,
                geoip=bool(proxy), locale='en-US', telemetry=False,
                main_world_eval=True, i_know_what_im_doing=True,
            )
            context.set_default_timeout(10000)
            # Reuse the startup page instead of opening a second blank window.
            page = context.pages[0] if context.pages else await context.new_page()
            for extra in list(context.pages):
                if extra != page and extra.url in ('about:blank', 'about:newtab'):
                    await extra.close()
            await page.goto('https://echotik.live/register', wait_until='domcontentloaded', timeout=60000)
            if not safe_page(page.url):
                raise ValueError('Unexpected registration destination')
            await page.locator('#register-email').fill(account.email)
            if initial_password:
                if len(initial_password) < 8:
                    emit('error', message='Password must contain at least 8 characters.')
                else:
                    await page.locator('#register-password').fill(initial_password)
            initial_password = None
            session_started = datetime.now(timezone.utc)
            requested_since = None
            cached_code = None
            token = None
            previous = None
            poll_started = False
            success_written = False
            flow_started = False
            queue = asyncio.Queue()

            async def read_commands():
                while True:
                    line = await asyncio.to_thread(sys.stdin.readline)
                    if not line:
                        await queue.put({'action': 'close'})
                        return
                    try:
                        await queue.put(json.loads(line))
                    except ValueError:
                        emit('error', message='Invalid local controller command.')

            async def check_mail():
                nonlocal token
                try:
                    token = await asyncio.to_thread(access_token, account)
                    await asyncio.to_thread(recent_headers, token, session_started)
                    emit('mail_ok')
                except MailError as error:
                    emit('error', message=str(error))

            async def poll_mail():
                nonlocal token, cached_code
                try:
                    emit('mail_wait', message='Waiting up to 120 seconds for a fresh EchoTik verification email.')
                    if token is None:
                        token = await asyncio.to_thread(access_token, account)
                    since = requested_since or session_started
                    deadline = asyncio.get_running_loop().time() + 120
                    while asyncio.get_running_loop().time() < deadline:
                        code = await asyncio.to_thread(find_otp, token, since)
                        if code:
                            cached_code = code
                            emit('otp_found', code=code)
                            return
                        await asyncio.sleep(5)
                    emit('error', message='No new EchoTik code arrived within 120 seconds. You may retry Read OTP.')
                except MailError as error:
                    emit('error', message=str(error))

            reader_task = asyncio.create_task(read_commands())
            emit('ready', email=account.email)
            while not page.is_closed():
                try:
                    probe = await page.evaluate('mw:' + PROBE)
                    probe['otp_indices'] = otp_indices(probe['inputs'], probe['text'])
                    stage = classify(probe, submitted=flow_started) if safe_page(page.url) else 'review'
                    snapshot = (stage, probe['password_ready'], tuple(probe['buttons']))
                    if snapshot != previous:
                        emit('state', stage=stage, password_ready=probe['password_ready'],
                             buttons=probe['buttons'], url=page.url.split('?')[0])
                        previous = snapshot
                    if stage == 'success' and not success_written:
                        result = {'email': account.email, 'status': 'success',
                                  'at': datetime.now(timezone.utc).isoformat(),
                                  'evidence': 'Visible registration success message or authenticated sign-out control.'}
                        with (ROOT / 'results.jsonl').open('a', encoding='utf-8') as out:
                            out.write(json.dumps(result) + '\n')
                        success_written = True
                        emit('success', email=account.email, evidence=result['evidence'])
                    if stage == 'otp' and not poll_started:
                        flow_started = True
                        if mail_task and not mail_task.done():
                            await mail_task
                        poll_started = True
                        mail_task = asyncio.create_task(poll_mail())
                    try:
                        command = await asyncio.wait_for(queue.get(), timeout=1)
                    except asyncio.TimeoutError:
                        continue
                    action = command.get('action')
                    if action == 'close':
                        break
                    if action == 'capture':
                        runtime = ROOT / 'runtime'
                        runtime.mkdir(exist_ok=True)
                        await page.screenshot(path=str(runtime / 'page.png'), full_page=True)
                        emit('captured', path=str(runtime / 'page.png'))
                    elif action == 'check_mail':
                        if not mail_task or mail_task.done():
                            mail_task = asyncio.create_task(check_mail())
                    elif action == 'read_otp':
                        if stage != 'otp' and requested_since is None:
                            emit('error', message='Request registration/verification on EchoTik before reading an OTP.')
                        elif not mail_task or mail_task.done():
                            mail_task = asyncio.create_task(poll_mail())
                    elif action == 'submit':
                        if command.get('confirmed') is not True:
                            emit('error', message='Confirm the registration terms in the local controller first.')
                        elif stage != 'form' or not probe['password_ready']:
                            emit('error', message='Enter a password of at least 8 characters in the EchoTik browser first.')
                        elif not safe_page(page.url) or await page.locator('#register-email').input_value() != account.email:
                            emit('error', message='The browser email or destination no longer matches the selected account.')
                        else:
                            requested_since = datetime.now(timezone.utc)
                            await page.get_by_role('button', name='Sign Up', exact=True).click()
                            flow_started = True
                            emit('submitted', at=requested_since.isoformat())
                    elif action == 'fill_otp':
                        if command.get('confirmed') is not True or not safe_page(page.url):
                            emit('error', message='Confirm sending the code to EchoTik in the controller first.')
                        elif not cached_code or not probe['otp_indices']:
                            emit('error', message='No matching verification field or fresh code is ready.')
                        else:
                            fields = probe['otp_indices']
                            if len(fields) == 1:
                                await page.locator('input').nth(fields[0]).fill(cached_code)
                            elif len(fields) == len(cached_code):
                                for index, digit in zip(fields, cached_code):
                                    await page.locator('input').nth(index).fill(digit)
                            else:
                                emit('error', message='Code length does not match the visible verification fields.')
                                continue
                            emit('otp_filled')
                    elif action == 'verify':
                        names = [name for name in probe['buttons'] if re.fullmatch(
                            r'(verify(?:\s+(?:email|code))?|confirm|activate|complete(?:\s+registration)?|submit|continue|sign\s*up)', name, re.I)]
                        if command.get('confirmed') is not True or stage != 'otp' or not safe_page(page.url):
                            emit('error', message='A visible verification step and your confirmation are required.')
                        elif len(names) != 1:
                            emit('error', message='The final button is ambiguous. Review it directly in the browser.')
                        else:
                            await page.get_by_role('button', name=names[0], exact=True).click()
                            emit('verification_submitted')
                except Exception as error:
                    if page.is_closed():
                        break
                    emit('error', message=f'Browser operation failed ({type(error).__name__}). No automatic resubmission was made.')
                    try:
                        command = await asyncio.wait_for(queue.get(), timeout=2)
                        if command.get('action') == 'close':
                            break
                    except asyncio.TimeoutError:
                        pass
    except Exception as error:
        emit('error', message=f'Session could not start ({type(error).__name__}). Check network, proxy and existing browser sessions.')
    finally:
        if mail_task:
            mail_task.cancel()
        if reader_task:
            reader_task.cancel()
        if context:
            try:
                await context.close()
            except Exception:
                pass
        os.lseek(lock_fd, 0, os.SEEK_SET)
        msvcrt.locking(lock_fd, msvcrt.LK_UNLCK, 1)
        os.close(lock_fd)
        emit('closed')
    # A stdin-reader thread may still be blocked; do not keep a closed browser alive.
    sys.stdout.flush()
    os._exit(0)


if __name__ == '__main__':
    asyncio.run(main())
