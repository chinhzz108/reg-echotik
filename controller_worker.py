"""One persistent Camoucat session, with step persistence, fingerprint rotation, live diagnosis, auto-login, verify & API fetch."""
import asyncio
import hashlib
import json
import os
import sqlite3
import sys
import time
import warnings
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from contextlib import closing

import account_store
from browser_flow import EchoTikFlow, official_page
from captcha_solver import ZipCaptchaSolver
from flow_state import AutoSteps
from mail_otp import MailError, load_account
from register import proxy_config
from queue_model import proxy_key
from exact_ids import exact_id

ROOT = Path(__file__).resolve().parent
OUTPUT_CONNECTED = True


def emit(event, **data):
    global OUTPUT_CONNECTED
    if OUTPUT_CONNECTED:
        try:
            print(json.dumps({'event': event, **data}, ensure_ascii=True), flush=True)
        except (BrokenPipeError, OSError):
            OUTPUT_CONNECTED = False


def profile_for(email):
    legacy = ROOT / 'profile'
    owner = legacy / 'owner.json'
    if owner.exists():
        if json.loads(owner.read_text(encoding='utf-8'))['email'].casefold() == email.casefold():
            return legacy
    elif (legacy / 'firefox').exists() and (ROOT / 'results.jsonl').exists():
        records = [json.loads(line) for line in (ROOT / 'results.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
        if records and records[0].get('email', '').casefold() == email.casefold():
            owner.write_text(json.dumps({'email': email}), encoding='utf-8')
            return legacy
    directory = ROOT / 'profiles' / hashlib.sha256(email.casefold().encode()).hexdigest()[:20]
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'owner.json').write_text(json.dumps({'email': email}), encoding='utf-8')
    return directory


def load_fingerprint(profile, force_new=False):
    from camoucat.fingerprints import generate_fingerprint
    identity = profile / 'fingerprint.json'
    if force_new or not identity.exists():
        fingerprint = generate_fingerprint(os='windows')
        temp = identity.with_suffix('.tmp')
        temp.write_text(json.dumps(fingerprint, indent=2), encoding='utf-8')
        temp.replace(identity)
    return json.loads(identity.read_text(encoding='utf-8'))


def should_rotate_identity(start, saved):
    return bool(start.get('rotate_fingerprint')) and not start.get('resume') and not account_store.should_open_resume(saved)


def select_fingerprint_mode(start, saved):
    resume = bool(start.get('resume')) or account_store.should_open_resume(saved)
    previous = saved.get('fingerprint_mode', 'saved')
    mode = start.get('fingerprint_mode') or (previous if resume else 'native')
    if mode not in ('saved', 'native'):
        raise ValueError('Fingerprint mode must be saved or native.')
    if resume and mode != previous:
        raise ValueError('Resume must keep the account\'s saved fingerprint mode.')
    return mode


def browser_launch_options(profile, fingerprint, proxy, mode):
    options = dict(persistent_context=True, user_data_dir=str(profile / 'firefox'),
                   headless=False, proxy=proxy, telemetry=False)
    if mode == 'native':
        # Removing only fingerprint= would cause Camoucat to draw another
        # synthetic identity. Passthrough disables identity injection itself.
        options['passthrough'] = True
    else:
        options.update(os='windows', fingerprint=fingerprint, geoip=bool(proxy), locale='en-US')
    return options


def check_browser_closed(directory):
    """Refuse to move a Windows profile still held by an orphaned browser."""
    lock = directory / 'firefox' / 'parent.lock'
    if os.name != 'nt' or not lock.exists():
        return
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateFileW(str(lock), 0x80000000, 0, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        if ctypes.get_last_error() in (2, 3):
            return
        raise ValueError('Previous Firefox profile is still in use or locked. Close that browser before rotating.')
    kernel.CloseHandle(handle)


def archive_identity(profile):
    """Retain the old browser and matching fingerprint before starting a new pair."""
    directory = Path(profile).resolve()
    workspace = ROOT.resolve()
    if directory == workspace or not directory.is_relative_to(workspace):
        raise ValueError('Profile archive must stay inside the project.')
    sources = [directory / name for name in ('firefox', 'fingerprint.json') if (directory / name).exists()]
    if not sources:
        return None
    history = directory / 'identity-history'
    if not history.resolve().is_relative_to(directory):
        raise ValueError('Profile archive location escapes the account directory.')
    if any(source.is_symlink() or not source.resolve().is_relative_to(directory) for source in sources):
        raise ValueError('Profile identity must stay inside the account directory.')
    check_browser_closed(directory)
    archive = history / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S') + '-' + uuid4().hex[:8])
    archive.mkdir(parents=True)
    moved = []
    try:
        for source in sources:
            target = archive / source.name
            source.rename(target)
            moved.append((source, target))
    except OSError:
        for source, target in reversed(moved):
            target.rename(source)
        raise
    return archive


def profile_storage_metadata(profile):
    """Count storage without reading cookie names, values or session tokens."""
    browser = Path(profile) / 'firefox'
    database = browser / 'cookies.sqlite'
    metadata = {'browser_directory_exists': browser.exists(), 'cookie_database_exists': database.exists(),
                'cookie_count': 0, 'storage_origin_directories': 0}
    if database.exists():
        try:
            with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as connection:
                metadata['cookie_count'] = connection.execute('SELECT COUNT(*) FROM moz_cookies').fetchone()[0]
        except sqlite3.Error as error:
            metadata['cookie_count'] = None
            metadata['cookie_read_error'] = type(error).__name__
    origin_directory = browser / 'storage' / 'default'
    if origin_directory.exists():
        metadata['storage_origin_directories'] = sum(p.is_dir() for p in origin_directory.iterdir())
    return metadata


def record_verified(email, mode, **kwargs):
    return account_store.record_verified(email, mode, root=ROOT, **kwargs)


async def save_diagnostics(flow, profile, fingerprint_id, route_key, frames=None):
    await flow.capture_environment()
    runtime = ROOT / 'runtime' / profile.name
    runtime.mkdir(parents=True, exist_ok=True)
    path = runtime / 'browser-diagnostics.json'
    diagnostics = flow.diagnostics()
    diagnostics.update(fingerprint_id=fingerprint_id, proxy_key=route_key,
                       fingerprint_mode='native' if fingerprint_id == 'native' else 'saved')
    if frames is not None:
        diagnostics['frames'] = frames
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(diagnostics, indent=2, ensure_ascii=False), encoding='utf-8')
    temp.replace(path)
    return path


def _safe_checkpoint_payload(record):
    if not record:
        return {}
    return {
        'step': record.get('step', 'pending'),
        'status': record.get('status', 'pending'),
        'signed_up': bool(record.get('signed_up')),
        'profile_completed': bool(record.get('profile_completed')),
        'email_verified': bool(record.get('email_verified')),
        'api_fetched': bool(record.get('api_fetched')),
        'api_username': record.get('api_username', ''),
        'api_remaining': record.get('api_remaining', 0),
        'diagnosis': record.get('diagnosis', ''),
        'attempts': int(record.get('attempts', 0) or 0),
        'proxy_key': record.get('proxy_key', ''),
        'user_id': record.get('user_id', ''),
        'fingerprint_mode': record.get('fingerprint_mode', 'saved'),
        'last_error': record.get('last_error', ''),
    }


async def main():
    start = json.loads(sys.stdin.readline())
    if start.get('action') != 'start':
        raise ValueError('Missing startup command')
    if os.environ.get('CODEX_SANDBOX_NETWORK_DISABLED') == '1':
        emit('error', message='This execution environment disables network access.')
        return
    row_number = int(start['row'])
    account = load_account(start['csv'], row_number)
    proxy = proxy_config(start.get('proxy'))
    password = start.pop('password', '') or ''
    explicit_resume = bool(start.get('resume'))
    automatic = bool(start.get('auto_complete', True))
    auto_fetch_api = bool(start.get('auto_api', True))
    existing_api_only = bool(start.get('existing_api_only', True))
    profile = profile_for(account.email)

    saved = account_store.get_account_state(account.email, root=ROOT) or {}
    smart_resume = explicit_resume or account_store.should_open_resume(saved)
    mode_label = 'resume' if smart_resume else 'register'
    fingerprint_mode = select_fingerprint_mode(start, saved)
    rotate_fp = should_rotate_identity(start, saved) or (
        not smart_resume and fingerprint_mode != saved.get('fingerprint_mode', 'saved'))
    current_proxy_key = proxy_key(start.get('proxy', ''))
    if saved.get('proxy_key') and not rotate_fp and saved['proxy_key'] != current_proxy_key:
        emit('error', message='This session requires its saved proxy. Restore that proxy before resuming.')
        return

    import msvcrt
    lock_fd = os.open(profile / 'controller.lock', os.O_CREAT | os.O_RDWR)
    if os.fstat(lock_fd).st_size == 0:
        os.write(lock_fd, b'0')
    os.lseek(lock_fd, 0, os.SEEK_SET)
    try:
        msvcrt.locking(lock_fd, msvcrt.LK_NBLCK, 1)
    except OSError:
        os.close(lock_fd)
        emit('error', message='This account profile is already open in another controller.')
        return
    reader = operation = None
    queue = asyncio.Queue()
    try:
        from camoucat.async_api import AsyncNewBrowser
        from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

        storage_before = profile_storage_metadata(profile)
        archive = None
        if rotate_fp:
            archive = archive_identity(profile)
            if archive:
                emit('stage', message=f'Previous unsigned fingerprint and browser session archived at {archive}.')

        identity = profile / 'fingerprint.json'
        if fingerprint_mode == 'native':
            fingerprint, fp_id = None, 'native'
        else:
            fingerprint = await asyncio.to_thread(load_fingerprint, profile)
            fp_id = hashlib.sha256(identity.read_bytes()).hexdigest()[:12]
        storage_start = profile_storage_metadata(profile)
        storage_audit = {'at': datetime.now(timezone.utc).isoformat(), 'row': row_number,
                         'fingerprint_mode': fingerprint_mode, 'resuming_registered_account': smart_resume,
                         'reset_requested': rotate_fp, 'previous_storage_archived': bool(archive),
                         'before_reset': storage_before, 'before_browser_launch': storage_start,
                         'starts_without_previous_storage': not storage_start['browser_directory_exists']}
        runtime = ROOT / 'runtime' / profile.name
        runtime.mkdir(parents=True, exist_ok=True)
        account_store._atomic_write_text(runtime / 'profile-start.json', json.dumps(storage_audit, indent=2))
        with (runtime / 'profile-start-history.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(storage_audit) + '\n')
        emit('profile_storage', **storage_audit)
        rec_start = account_store.update_account(
            account.email,
            row=row_number,
            fingerprint_id=fp_id,
            proxy_key=current_proxy_key,
            fingerprint_mode=fingerprint_mode,
            profile=str(profile),
            increment_attempts=True,
            diagnosis='Đang mở Camoucat + kiểm tra tình trạng profile...',
            root=ROOT,
        )
        emit('profile', profile=str(profile), fingerprint_id=fp_id)
        emit('checkpoint', **_safe_checkpoint_payload(rec_start))
        proxy_host = proxy['server'].replace('http://', '') if proxy else 'Direct'
        emit(
            'stage',
            message=f'Starting Camoucat ({mode_label}, identity={fingerprint_mode}, FP={fp_id}{" [NEW]" if rotate_fp else ""}, Proxy={proxy_host}).',
        )

        def save_checkpoint(**kwargs):
            rec = account_store.update_account(
                account.email,
                row=row_number,
                fingerprint_id=fp_id,
                profile=str(profile),
                root=ROOT,
                **kwargs,
            )
            emit('checkpoint', **_safe_checkpoint_payload(rec))
            return rec

        def notify_event(event, **data):
            if event == 'mail_wait':
                save_checkpoint(step='verify_email_sent', signed_up=True, status='in_progress', diagnosis='Đã bấm gửi mail verify -> đang đọc Outlook...')
            emit(event, **data)

        async def read_commands():
            while True:
                line = await asyncio.to_thread(sys.stdin.readline)
                if not line:
                    await queue.put({'action': 'controller_disconnected' if start.get('retain_on_disconnect') else 'close'})
                    return
                try:
                    await queue.put(json.loads(line))
                except ValueError:
                    emit('error', message='Invalid local controller command.')

        async with async_playwright() as pw:
            with warnings.catch_warnings(record=True) as launch_warnings:
                warnings.simplefilter('always')
                context = await AsyncNewBrowser(pw, **browser_launch_options(profile, fingerprint, proxy, fingerprint_mode))
            for warning in launch_warnings:
                emit('stage', message=f'Camoucat {warning.category.__name__}: {warning.message}')
            try:
                context.set_default_timeout(12000)
                page = context.pages[0] if context.pages else await context.new_page()
                for extra in list(context.pages):
                    if extra != page and extra.url in ('about:blank', 'about:newtab'):
                        await extra.close()

                flow = EchoTikFlow(page, account, notify_event, password=password)
                flow.expect_authenticated = smart_resume

                if saved.get('email_verified') and not saved.get('api_fetched') and auto_fetch_api:
                    start_url = 'https://echotik.live/platform/api-keys'
                elif smart_resume:
                    start_url = 'https://echotik.live/board'
                else:
                    start_url = 'https://echotik.live/register'

                await page.goto(start_url, wait_until='load', timeout=60000)
                if not official_page(page.url):
                    raise ValueError('Unexpected browser destination.')

                if not smart_resume and page.url.split('?')[0].endswith('/register'):
                    try:
                        await page.locator('#register-email').wait_for(state='visible', timeout=15000)
                    except Exception:
                        if page.url.split('?')[0].endswith('/register'):
                            raise
                if await page.locator('#register-email').is_visible():
                    await page.locator('#register-email').fill(account.email)
                    if password:
                        await page.locator('#register-password').fill(password)
                    save_checkpoint(step='form_filled', status='in_progress', diagnosis='Chưa signup -> đã điền form /register')
                elif await page.locator('#email').is_visible() and await page.locator('#password').is_visible():
                    await flow.fill_login_form()
                    save_checkpoint(step='login_required', signed_up=True, status='in_progress', diagnosis='Cần đăng nhập -> đã điền form /login')

                reader = asyncio.create_task(read_commands())
                previous = None
                verified_saved = bool(saved.get('email_verified'))
                api_saved = bool(saved.get('api_fetched'))
                completed_emitted = False
                review_since = None
                board_reprobed = False
                email_opened_count = 0
                captcha_retry_after = 0.0
                signup_failure_reported = False
                transition_timeouts = 0
                followup_rechecks = {}
                steps = AutoSteps(
                    auto_submit=bool(start.get('auto_submit', True)) and not smart_resume,
                    auto_login=True,
                    auto_api=auto_fetch_api,
                    auto_captcha=bool(start.get('auto_captcha', True)),
                )

                async def operate(action):
                    nonlocal verified_saved, api_saved, completed_emitted, email_opened_count, board_reprobed, automatic, captcha_retry_after, auto_fetch_api
                    try:
                        if action == 'submit':
                            await flow.submit()
                            save_checkpoint(step='signup_submitted', status='in_progress', diagnosis='Đã bấm Sign Up -> chờ phản hồi / CAPTCHA')
                            emit('submitted', message='Sign Up clicked automatically. Waiting for the next browser step.')
                        elif action == 'retry_submit':
                            if not flow.signup_retry_allowed:
                                return
                            await flow.submit()
                            steps.attempted.discard('solve_captcha')
                            save_checkpoint(step='signup_submitted', status='in_progress', diagnosis='Đã bấm Sign Up thêm một lần sau abnormal -> chờ CAPTCHA')
                            emit('submitted', message='Sign Up clicked once more after abnormal, as requested; cookies and proxy are unchanged.')
                        elif action == 'solve_captcha':
                            emit('state', stage='captcha_solving', password_ready=False,
                                 diagnosis='Đang giải Tencent slider bằng engine trong ZIP đã cung cấp')
                            solver = ZipCaptchaSolver(flow, notify_event)
                            result = await solver.solve()
                            if result['status'] == 'not_ready':
                                steps.attempted.discard('solve_captcha')
                                captcha_retry_after = time.monotonic() + 3
                                emit('stage', message='CAPTCHA iframe changed before puzzle loading; waiting for the visible challenge.')
                            else:
                                emit('captcha_result', **result,
                                     message='CAPTCHA closed after ZIP solver; checking the actual application state.')
                        elif action == 'switch_to_login':
                            save_checkpoint(step='login_required', signed_up=True, status='in_progress', diagnosis='Đã signup từ trước / hết phiên -> chuyển sang /login')
                            emit('stage', message='Account already signed up or session needs login; switching to Login page.')
                            await flow.open_login()
                        elif action == 'login':
                            await flow.login()
                            save_checkpoint(step='login_submitted', signed_up=True, status='in_progress', diagnosis='Đã bấm Login -> chờ vào dashboard / verify')
                            emit('stage', message='Login clicked automatically. Waiting for verification or dashboard.')
                        elif action == 'profile':
                            save_checkpoint(step='onboarding', signed_up=True, status='in_progress', diagnosis='Đã signup, đang điền Onboarding...')
                            await flow.finish_profile()
                            save_checkpoint(step='profile_completed', profile_completed=True, status='in_progress', diagnosis='Đã xong Onboarding -> chờ bước verify email')
                            emit('profile_completed', message='Onboarding profile completed.')
                        elif action == 'email':
                            board_reprobed = False
                            await flow.verify_email(
                                timeout=int(start.get('mail_timeout', 180)),
                                interval=int(start.get('mail_interval', 3)),
                            )
                            email_opened_count += 1
                        elif action == 'probe_board':
                            emit('stage', message='Checking /board to confirm live account verification status.')
                            await flow.probe_board_status()
                        elif action == 'fetch_api':
                            save_checkpoint(step='api_claiming', email_verified=True, status='email_verified', diagnosis='Đã verify email -> đang đọc API key')
                            emit('state', stage='api_claiming', password_ready=False, diagnosis='Đã verify email -> đang đọc API key')
                            api_info = await flow.fetch_api_key(allow_trial=not existing_api_only)
                            if api_info is None:
                                steps.auto_api = False
                                automatic = False
                                save_checkpoint(step='email_verified', email_verified=True, status='email_verified',
                                                user_id=exact_id((flow.api_user or {}).get('user_id') or '', 'user_id'),
                                                diagnosis='Đã verify; tài khoản chưa có API username được cấp sẵn')
                                emit('api_unavailable', message='Email verified; no existing API username has been provisioned.',
                                     observation=flow.api_key_observation)
                                emit('state', stage='api_not_provisioned', password_ready=False,
                                     diagnosis='Đã verify; chưa có API key, giữ nguyên trang API để kiểm tra')
                                return
                            rec = account_store.record_api_key(
                                account.email,
                                api_info,
                                mode=mode_label,
                                row=row_number,
                                fingerprint_id=fp_id,
                                profile=str(profile),
                                root=ROOT,
                            )
                            api_saved = True
                            verified_saved = True
                            emit('checkpoint', **_safe_checkpoint_payload(rec))
                            emit(
                                'api_saved',
                                email=account.email,
                                api_username=rec.get('api_username', ''),
                                api_remaining=rec.get('api_remaining', 0),
                                message=f"EchoTik API key saved (username={rec.get('api_username', '')}, remaining={rec.get('api_remaining', 0)}).",
                            )
                            if not completed_emitted:
                                completed_emitted = True
                                emit('success', email=account.email, api_username=rec.get('api_username', ''), api_remaining=rec.get('api_remaining', 0))
                        elif action == 'mail':
                            await flow.check_mail()
                            emit('mail_ok')
                    except Exception as error:
                        signup_accepted = (flow.signup_response or {}).get('code') in (0, '0')
                        timed_followup = (isinstance(error, PlaywrightTimeoutError)
                                          and action in ('profile', 'email', 'probe_board', 'fetch_api')
                                          and (action != 'fetch_api' or existing_api_only))
                        unread_api = (existing_api_only and action == 'fetch_api' and isinstance(error, ValueError)
                                      and str(error) == 'The existing API key list could not be confirmed.')
                        if ((signup_accepted or smart_resume) and (timed_followup or unread_api)
                                and followup_rechecks.get(action, 0) < 2):
                            followup_rechecks[action] = followup_rechecks.get(action, 0) + 1
                            steps.attempted.discard(action)
                            emit('stage', message=f'Rechecking {action} after a delayed page response ({followup_rechecks[action]}/2); keeping this registered browser open.')
                            await asyncio.sleep(1)
                            return
                        if isinstance(error, (MailError, ValueError)):
                            reason = str(error)
                        else:
                            detail = ' '.join(str(error).split())[:100]
                            reason = f'{type(error).__name__}: {detail}' if detail else type(error).__name__
                        save_checkpoint(status='needs_review', diagnosis=f'Lỗi bước {action}: {reason}', last_error=f'{action}: {reason}')
                        if action == 'solve_captcha':
                            automatic = False
                            emit('captcha_failed', message=f'ZIP CAPTCHA solver stopped: {reason}. The current profile is retained.')
                        else:
                            emit('error', message=f'{action.capitalize()} step failed: {reason}. Progress is saved.')

                emit('ready', email=account.email, mode=mode_label, profile=str(profile), fingerprint_id=fp_id)
                while not page.is_closed():
                    try:
                        if operation is None or operation.done():
                            await flow.dismiss_popups()
                            probe = await flow.inspect()
                            stage = probe['stage']
                            diagnosis = probe.get('diagnosis', '')
                            snapshot = (stage, probe['password_ready'], probe.get('login_password_ready', False), diagnosis)
                            if snapshot != previous:
                                emit('state', stage=stage, password_ready=probe['password_ready'], diagnosis=diagnosis)
                                previous = snapshot
                                if start.get('capture_states'):
                                    runtime = ROOT / 'runtime' / profile.name
                                    runtime.mkdir(parents=True, exist_ok=True)
                                    await page.screenshot(path=str(runtime / 'page.png'), full_page=True)

                                if stage == 'existing':
                                    save_checkpoint(step='login_required', signed_up=True, status='in_progress', diagnosis=diagnosis)
                                elif stage == 'login_required':
                                    save_checkpoint(step='login_required', signed_up=True, status='in_progress', diagnosis=diagnosis)
                                elif stage == 'login':
                                    await flow.fill_login_form()
                                    probe = await flow.inspect()
                                elif stage == 'login_failed':
                                    err_msg = probe.get('login_error') or 'Login rejected (check password or account status).'
                                    save_checkpoint(step='login_required', signed_up=True, status='needs_review', diagnosis=diagnosis, last_error=err_msg)
                                    emit('error', message=f'Login failed: {err_msg}')
                                elif stage == 'onboarding':
                                    save_checkpoint(step='onboarding', signed_up=True, user_id=probe.get('user_id') or None, status='in_progress', diagnosis=diagnosis)
                                elif stage == 'email_link':
                                    cur = account_store.get_account_state(account.email, root=ROOT) or {}
                                    next_step = cur.get('step') if cur.get('step') in ('profile_completed', 'verify_email_sent') else 'signed_up_unverified'
                                    save_checkpoint(step=next_step, signed_up=True, user_id=probe.get('user_id') or None, status='in_progress', diagnosis=diagnosis)
                                    # If an opened verification link bounced back to unverified, retry once with a fresh link.
                                    if email_opened_count > 0:
                                        if steps.allow_email_retry(max_attempts=2):
                                            emit('stage', message='Previous verification link did not verify account; retrying with a fresh link.')
                                        else:
                                            save_checkpoint(status='needs_review', diagnosis='Kẹt verify email (đã thử 2 link vẫn chưa verify)', last_error='Email still unverified after 2 verification links.')
                                            emit('error', message='Email still unverified after 2 attempts. Closing profile to move next.')
                                elif stage == 'captcha':
                                    save_checkpoint(diagnosis=diagnosis)
                                elif stage == 'signup_abnormal':
                                    err_msg = probe.get('abnormal_error') or 'Abnormal signup response.'
                                    save_checkpoint(diagnosis=diagnosis, last_error=err_msg)

                            if (stage == 'signup_abnormal' and not signup_failure_reported
                                    and ('retry_submit' in steps.attempted or not flow.signup_retry_allowed)):
                                signup_failure_reported = True
                                automatic = False
                                code = (flow.signup_response or {}).get('code', '')
                                message = (flow.signup_abnormal or 'abnormal response').rstrip('. ')
                                reason = f'Signup rejected (code {code}): {message}. Automatic submission stopped.'
                                save_checkpoint(status='needs_review', diagnosis=reason, last_error=reason)
                                path = await save_diagnostics(flow, profile, fp_id, current_proxy_key)
                                emit('signup_blocked', message=reason, diagnostics=str(path),
                                     code=code, captcha_api_accepted=flow.captcha_api_accepted)

                            if stage == 'verify_failed' and automatic:
                                emit('stage', message='Verification link failed/expired; returning to /board to resend a fresh link.')
                                board_reprobed = True
                                operation = asyncio.create_task(operate('probe_board'))
                                continue

                            if stage == 'review':
                                if review_since is None:
                                    review_since = time.monotonic()
                                elif not board_reprobed and (time.monotonic() - review_since) >= 10 and automatic:
                                    board_reprobed = True
                                    operation = asyncio.create_task(operate('probe_board'))
                                    continue
                            else:
                                review_since = None

                            if stage == 'success' and not verified_saved:
                                rec = record_verified(
                                    account.email,
                                    mode_label,
                                    row=row_number,
                                    user_id=probe.get('user_id') or None,
                                    email_verified_at=probe.get('email_verified_at') or None,
                                    fingerprint_id=fp_id,
                                    profile=str(profile),
                                )
                                verified_saved = True
                                emit('checkpoint', **_safe_checkpoint_payload(rec))
                                emit('verified', email=account.email, message='Email verified confirmed. Proceeding to fetch EchoTik API key.')

                            if stage == 'success' and verified_saved and (api_saved or not auto_fetch_api) and not completed_emitted:
                                completed_emitted = True
                                emit('success', email=account.email)

                            if automatic and not completed_emitted:
                                next_action = None
                                if not (stage == 'captcha' and time.monotonic() < captcha_retry_after):
                                    next_action = steps.next_action(
                                        probe,
                                        submitted=flow.submitted,
                                        login_submitted=flow.login_submitted,
                                        api_fetched=api_saved,
                                    )
                                if next_action:
                                    operation = asyncio.create_task(operate(next_action))
                        transition_timeouts = 0
                        try:
                            command = await asyncio.wait_for(queue.get(), timeout=1)
                        except asyncio.TimeoutError:
                            continue
                        action = command.get('action')
                        if action == 'close':
                            break
                        if action == 'controller_disconnected':
                            automatic = False
                            if operation and not operation.done():
                                operation.cancel()
                                await asyncio.gather(operation, return_exceptions=True)
                            emit('stage', message='Controller disconnected; this browser remains open with its saved session.')
                            continue
                        if action == 'pause':
                            automatic = False
                            if operation and not operation.done():
                                operation.cancel()
                                await asyncio.gather(operation, return_exceptions=True)
                            emit('stage', message='Automatic flow paused. The browser remains open.')
                            continue
                        if action == 'resume':
                            automatic = True
                            if 'auto_submit' in command:
                                steps.auto_submit = bool(command['auto_submit']) and not smart_resume
                            if 'auto_captcha' in command:
                                steps.auto_captcha = bool(command['auto_captcha'])
                            steps.retry_followup()
                            emit('stage', message='Automatic signup, login, verification and API flow resumed.')
                            continue
                        if action == 'capture':
                            runtime = ROOT / 'runtime' / profile.name
                            runtime.mkdir(parents=True, exist_ok=True)
                            await page.screenshot(path=str(runtime / 'page.png'), full_page=True)
                            emit('captured')
                            continue
                        if action == 'diagnose':
                            runtime = ROOT / 'runtime' / profile.name
                            runtime.mkdir(parents=True, exist_ok=True)
                            frames = []
                            for frame in page.frames:
                                try:
                                    details = await frame.evaluate(r'''() => {
                                      const nodes = [...document.querySelectorAll('img, canvas, button, [role="button"], [class*="drag"], [class*="slider"], [class*="tc-"], [class*="tencent"], [id*="slide"]')];
                                      return {text:(document.body?.innerText || '').slice(0,500), elements:nodes.slice(0,160).map(el => {
                                        const r=el.getBoundingClientRect(), s=getComputedStyle(el);
                                        return {tag:el.tagName,id:el.id,classes:String(el.className || ''),role:el.getAttribute('role'),
                                          x:r.x,y:r.y,width:r.width,height:r.height,display:s.display,opacity:s.opacity,
                                          background:!!(s.backgroundImage && s.backgroundImage !== 'none'),
                                          backgroundSize:s.backgroundSize,backgroundPosition:s.backgroundPosition,
                                          naturalWidth:el.naturalWidth || 0,naturalHeight:el.naturalHeight || 0};
                                      })};
                                    }''')
                                    frames.append({'url': frame.url.split('?')[0].split('#')[0], **details})
                                except Exception as error:
                                    frames.append({'error': type(error).__name__})
                            path = await save_diagnostics(flow, profile, fp_id, current_proxy_key, frames=frames)
                            await page.screenshot(path=str(runtime / 'page.png'), full_page=True)
                            emit('diagnosed', path=str(path))
                            continue
                        if action == 'focus':
                            await page.bring_to_front()
                            continue
                        if operation and not operation.done():
                            emit('stage', message='A browser or mail step is still in progress.')
                            continue
                        if action == 'submit':
                            if command.get('confirmed') is not True:
                                emit('error', message='Confirm registration in the local interface before sending.')
                            else:
                                steps.attempted.add('submit')
                                await flow.submit()
                                save_checkpoint(step='signup_submitted', status='in_progress', diagnosis='Đã bấm Sign Up -> chờ phản hồi / CAPTCHA')
                                emit('submitted', message='Sign Up clicked. Waiting for the next browser step.')
                        elif action == 'login':
                            steps.attempted.discard('login')
                            operation = asyncio.create_task(operate('switch_to_login'))
                        elif action == 'check_mail':
                            operation = asyncio.create_task(operate('mail'))
                        elif action == 'finish_profile':
                            operation = asyncio.create_task(operate('profile'))
                        elif action == 'verify_email':
                            steps.attempted.discard('email')
                            operation = asyncio.create_task(operate('email'))
                        elif action == 'fetch_api':
                            steps.attempted.discard('fetch_api')
                            operation = asyncio.create_task(operate('fetch_api'))
                        elif action == 'set_password':
                            value = command.pop('password', '')
                            if len(value) < 8:
                                emit('error', message='Password must contain at least 8 characters.')
                            else:
                                flow.password = value
                                cur_stage = (await flow.inspect())['stage']
                                if cur_stage == 'form':
                                    await page.locator('#register-password').fill(value)
                                elif cur_stage == 'login':
                                    await page.locator('#password').fill(value)
                                emit('stage', message='Password applied without logging or browser password saving.')
                            value = None
                    except Exception as error:
                        signup_accepted = (flow.signup_response or {}).get('code') in (0, '0')
                        if isinstance(error, PlaywrightTimeoutError) and (signup_accepted or smart_resume) and transition_timeouts < 2:
                            transition_timeouts += 1
                            emit('stage', message=f'Page transition timed out after registration; rechecking the saved session ({transition_timeouts}/2).')
                            await asyncio.sleep(1)
                            continue
                        save_checkpoint(status='needs_review', diagnosis=f'Lỗi trình duyệt: {type(error).__name__}', last_error=f'Loop error: {type(error).__name__}')
                        emit('error', message=f'Browser operation failed ({type(error).__name__}); progress is saved.')
                        await asyncio.sleep(1)
            finally:
                if operation:
                    operation.cancel()
                    await asyncio.gather(operation, return_exceptions=True)
                await context.close()
                # Preserve challenge/session cookies even when signup is incomplete.
    except Exception as error:
        account_store.update_account(
            account.email,
            row=row_number,
            status='needs_review',
            diagnosis=f'Lỗi mở phiên ({type(error).__name__})',
            last_error=f'Session failed ({type(error).__name__})',
            root=ROOT,
        )
        emit('error', message=f'Session failed ({type(error).__name__}). Check proxy/network.')
    finally:
        if reader:
            reader.cancel()
        os.lseek(lock_fd, 0, os.SEEK_SET)
        msvcrt.locking(lock_fd, msvcrt.LK_UNLCK, 1)
        os.close(lock_fd)
        emit('closed')
        sys.stdout.flush()
        os._exit(0)


if __name__ == '__main__':
    asyncio.run(main())
