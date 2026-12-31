"""Bounded native registration queue with exact ID exports and existing-key reads."""
import argparse
import csv
import json
import os
import queue
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import account_store
from exact_ids import exact_id
from local_secret import load_default, transform
from queue_app import load_pool, load_saved_csv
from queue_model import pick_proxy, read_csv_emails
from register import proxy_config

ROOT = Path(__file__).resolve().parent
MIN_LAUNCH_GAP = 5
POLL_INTERVAL = 0.2


def now():
    return datetime.now(timezone.utc).isoformat()


@dataclass
class Job:
    row: int
    email: str
    proxy: str
    process: object = None
    launched_at: float = 0.0
    close_at: float = 0.0
    retries: int = 0
    stage: str = 'queued'
    outcome: str = ''
    data: dict = field(default_factory=dict)
    reader: object = None
    keep_identity: bool = False
    retained: bool = False
    recover_at: float = 0.0
    followup_retries: int = 0

    @property
    def host(self):
        return self.proxy.split(':', 1)[0].casefold() if self.proxy else 'direct'


def select_rows(rows, states, first_row, count):
    selected, seen = [], set()
    for number in range(first_row, len(rows) + 1):
        email = rows[number - 1]
        rec = states.get(email.casefold()) or {}
        if not email or email.casefold() in seen or account_store.should_open_resume(rec) or int(rec.get('attempts', 0) or 0):
            continue
        seen.add(email.casefold())
        selected.append(number)
        if len(selected) == count:
            return selected
    raise ValueError(f'Only {len(selected)} unused unsigned accounts are available; {count} requested.')


def load_test_pool():
    supplied = ROOT / 'private' / 'supplied-proxy-test.dpapi'
    pool = json.loads(transform(supplied.read_bytes(), decrypt=True).decode('utf-8')) if supplied.exists() else []
    pool.extend(load_pool())
    unique = list(dict.fromkeys(value.strip().rstrip('\\') for value in pool if value.strip()))
    for value in unique:
        proxy_config(value)
    return unique


def read_batch_states(root):
    """Read the atomic JSON snapshot without competing with checkpoint writers."""
    path = Path(root) / 'account_state.json'
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError('The account-state snapshot must be an object.')
    return value


def protect_registered_session(job, state):
    return bool(account_store.should_open_resume(state) or job.stage in (
        'onboarding', 'email_link', 'review', 'success', 'api_claiming', 'followup_wait'))


def export_exact_ids(directory, jobs, states):
    records = []
    for job in jobs:
        rec = states.get(job.email.casefold()) or {}
        records.append({name: exact_id(rec.get(name, ''), name) for name in ('user_id', 'api_username')})
    directory.mkdir(parents=True, exist_ok=True)
    account_store._atomic_write_text(directory / 'account_ids.json', json.dumps(records, ensure_ascii=False, indent=2))
    temporary = directory / 'account_ids.csv.tmp'
    with temporary.open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=('user_id', 'api_username'))
        writer.writeheader()
        writer.writerows({name: account_store.format_excel_csv_cell(name, value) for name, value in rec.items()}
                         for rec in records)
    temporary.replace(directory / 'account_ids.csv')
    account_store._write_xlsx_atomic(directory / 'account_ids.xlsx', records, fields=('user_id', 'api_username'))
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--csv')
    parser.add_argument('--first-row', type=int, default=36)
    parser.add_argument('--count', type=int, default=50)
    parser.add_argument('--parallel', type=int, default=10)
    parser.add_argument('--gap', type=float, default=5)
    parser.add_argument('--session-timeout', type=int, default=360)
    parser.add_argument('--output', default='outputs/batch50-native-20261230')
    parser.add_argument('--resume', action='store_true', help='Continue the exact accounts and sessions in an existing report.')
    parser.add_argument('--verified-api-only', action='store_true', help='Read existing keys only from verified accounts that have no saved API credentials.')
    args = parser.parse_args()
    if not 1 <= args.count <= 50 or not 1 <= args.parallel <= 10 or args.gap < MIN_LAUNCH_GAP or args.first_row < 1:
        parser.error('Use 1-50 accounts, 1-10 profiles and at least 5 seconds between launches.')
    csv_path = args.csv or load_saved_csv()
    rows, states = read_csv_emails(csv_path), account_store.load_all_states()
    output = (ROOT / args.output).resolve()
    if not output.is_relative_to(ROOT.resolve()):
        raise ValueError('Output must stay inside the project.')
    previous = None
    if args.verified_api_only and args.resume:
        parser.error('Choose a new verified-key audit or resume an existing report, not both.')
    if args.resume:
        previous = json.loads((output / 'report.json').read_text(encoding='utf-8'))
        numbers = previous['selected_rows']
    elif args.verified_api_only:
        numbers = [number for number, email in enumerate(rows, 1)
                   if (states.get(email.casefold()) or {}).get('email_verified')
                   and not (states.get(email.casefold()) or {}).get('api_fetched')][:args.count]
        if not numbers:
            parser.error('No verified accounts are missing saved API credentials.')
    else:
        numbers = select_rows(rows, states, args.first_row, args.count)
    password, proxies = load_default(), load_test_pool()
    if len(password) < 8 or not proxies:
        raise ValueError('A saved account password and configured proxies are required.')
    jobs = [Job(number, rows[number - 1], pick_proxy(proxies, index + 1)) for index, number in enumerate(numbers)]
    if args.verified_api_only:
        for job in jobs:
            rec = states[job.email.casefold()]
            job.proxy = pick_proxy(proxies, job.row, signed_up=True, saved_key=rec.get('proxy_key', ''))
            job.keep_identity = True
    if (output / 'report.json').exists() and not args.resume:
        raise ValueError('This output already contains a report; use a new output directory.')
    if previous:
        old_results = {item['row']: item for item in previous.get('results', [])}
        by_endpoint = {proxy_config(value)['server'].removeprefix('http://'): value for value in proxies}
        for job in jobs:
            old = old_results.get(job.row, {})
            if old.get('proxy'):
                if old['proxy'] not in by_endpoint:
                    raise ValueError(f'The saved proxy for row {job.row} is missing from the pool.')
                job.proxy = by_endpoint[old['proxy']]
            state = states.get(job.email.casefold()) or {}
            job.keep_identity = bool(state.get('attempts')) or old.get('outcome') != 'queued'
            job.data = {key: old[key] for key in ('profile', 'stages', 'api_status', 'fingerprint_mode', 'retries') if key in old}
            if state.get('email_verified') and old.get('outcome') == 'success':
                job.outcome, job.stage = 'success', 'finished'
            elif old.get('outcome') in ('signup_blocked', 'captcha_failed'):
                job.outcome, job.stage = old['outcome'], 'finished'
                job.data.update({key: old[key] for key in ('reason', 'signup_code', 'diagnostics') if key in old})
    output.mkdir(parents=True, exist_ok=True)
    events = queue.Queue()
    report = {'started_at': now(), 'requested': len(jobs), 'parallel_limit': args.parallel,
              'launch_gap_seconds': args.gap, 'identity': 'native', 'existing_api_only': True,
              'trial_activation': False, 'selected_rows': numbers, 'proxy_hosts': len({j.host for j in jobs}),
              'status': 'running', 'peak_profiles': 0, 'results': []}
    report['operation'] = 'read_existing_verified_api_keys' if args.verified_api_only else 'registration_batch'
    if previous:
        report['started_at'] = previous.get('started_at', report['started_at'])
        report['resumptions'] = previous.get('resumptions', []) + [{'at': now(), 'previous_status': previous.get('status')}]
    next_launch, last_save, halt = 0.0, 0.0, False
    peak = int(previous.get('peak_profiles', 0)) if previous else 0
    cached_states = states

    def say(event, **data):
        print(json.dumps({'at': now(), 'event': event, **data}, ensure_ascii=True), flush=True)

    def send(job, action, **data):
        if job.process and job.process.poll() is None:
            try:
                job.process.stdin.write(json.dumps({'action': action, **data}) + '\n')
                job.process.stdin.flush()
            except (OSError, BrokenPipeError):
                pass

    def close(job):
        if not job.close_at:
            job.close_at = time.monotonic()
            send(job, 'close')

    def reader(job, process):
        try:
            for line in process.stdout:
                try:
                    value = json.loads(line)
                    if isinstance(value, dict) and value.get('event'):
                        events.put((job, process, value))
                except ValueError:
                    pass
        finally:
            process.stdout.close()

    def save(final=False):
        nonlocal last_save, cached_states
        try:
            current = read_batch_states(ROOT)
            if current:
                cached_states = current
            records = export_exact_ids(output, jobs, cached_states)
        except (OSError, ValueError) as error:
            say('report_deferred', reason=type(error).__name__)
            last_save = time.monotonic()
            return False
        current = cached_states
        report['results'] = []
        for job, ids in zip(jobs, records):
            state = current.get(job.email.casefold()) or {}
            item = {'row': job.row, 'proxy': proxy_config(job.proxy)['server'].removeprefix('http://'),
                    'stage': job.stage, 'outcome': job.outcome or ('running' if job.process else 'queued'),
                    'email_verified': bool(state.get('email_verified')), 'signed_up': bool(state.get('signed_up')),
                    'saved_step': state.get('step', 'pending'), 'attempts': int(state.get('attempts', 0) or 0),
                    **ids, **job.data}
            report['results'].append(item)
        report['completed'] = sum(bool(job.outcome) and job.outcome not in ('followup_pending', 'api_unavailable') and job.process is None for job in jobs)
        report['verified'] = sum(item['email_verified'] for item in report['results'])
        report['with_api_username'] = sum(bool(item['api_username']) for item in report['results'])
        report['peak_profiles'] = peak
        report['updated_at'] = now()
        if final:
            report['finished_at'] = now()
        try:
            account_store._atomic_write_text(output / 'report.json', json.dumps(report, indent=2, ensure_ascii=False))
        except OSError as error:
            say('report_deferred', reason=type(error).__name__)
        last_save = time.monotonic()

    save()
    say('batch_started', rows=numbers, requested=len(jobs), parallel=args.parallel, proxy_hosts=report['proxy_hosts'], output=str(output))
    try:
        while True:
            dirty = False
            while True:
                try:
                    job, source_process, data = events.get_nowait()
                except queue.Empty:
                    break
                if job.process is not source_process:
                    continue
                event = data['event']
                dirty = True
                if event == 'state':
                    stage = data.get('stage', '')
                    if stage != job.stage:
                        job.stage = stage
                        job.data.setdefault('stages', []).append({'at': now(), 'stage': stage})
                        say('state', row=job.row, stage=stage)
                elif event == 'profile':
                    job.data['fingerprint_mode'] = 'native'
                    job.data['profile'] = data.get('profile', '')
                elif event == 'profile_storage':
                    job.data['profile_storage'] = {key: value for key, value in data.items() if key != 'event'}
                elif event == 'api_unavailable':
                    job.data['api_status'] = 'not_provisioned'
                    job.data['api_observation'] = data.get('observation', {})
                    job.retained, job.outcome = True, 'api_unavailable'
                    job.data['open_profile_pid'] = job.process.pid
                    send(job, 'capture')
                    send(job, 'pause')
                    say('api_page_retained', row=job.row, pid=job.process.pid)
                elif event == 'api_saved':
                    job.data['api_status'] = 'existing_key_read'
                elif event == 'success':
                    job.outcome = 'success'
                    job.retained = False
                    close(job)
                elif event in ('signup_blocked', 'captcha_failed', 'error'):
                    job.data['reason'] = data.get('message', '')
                    if data.get('diagnostics'):
                        job.data['diagnostics'] = data['diagnostics']
                    if data.get('code') is not None:
                        job.data['signup_code'] = data['code']
                    try:
                        cached_states = read_batch_states(ROOT) or cached_states
                    except (OSError, ValueError):
                        pass
                    state = cached_states.get(job.email.casefold()) or {}
                    rate_limited = data.get('code') in (429, '429') or '429' in job.data['reason']
                    if event == 'signup_blocked' or rate_limited:
                        halt = True
                        report['status'] = 'stopped_rate_limit' if rate_limited else 'stopped_signup_rejection'
                        for active in jobs:
                            if active.process:
                                send(active, 'pause')
                                if protect_registered_session(active, cached_states.get(active.email.casefold()) or {}):
                                    active.retained = True
                                    active.outcome = 'followup_pending'
                                else:
                                    close(active)
                    if event == 'error' and protect_registered_session(job, state):
                        send(job, 'pause')
                        if not halt and job.followup_retries < 2:
                            job.followup_retries += 1
                            job.recover_at = time.monotonic() + 5
                            job.stage = 'followup_wait'
                            job.outcome = ''
                            say('keeping_registered_browser', row=job.row, retry=job.followup_retries)
                        else:
                            job.outcome, job.retained = 'followup_pending', True
                            job.data['open_profile_pid'] = job.process.pid
                            say('registered_browser_retained', row=job.row, pid=job.process.pid)
                    elif not job.retained:
                        job.outcome = event
                        close(job)

            for job in jobs:
                if job.process is None:
                    continue
                if job.recover_at and time.monotonic() >= job.recover_at and not halt:
                    job.recover_at = 0.0
                    job.launched_at = time.monotonic()
                    send(job, 'resume')
                    say('followup_resumed_in_same_browser', row=job.row)
                if job.process.poll() is not None:
                    process = job.process
                    if job.reader:
                        job.reader.join(timeout=2)
                    for stream in (process.stdin, process.stdout):
                        stream.close()
                    job.process = None
                    try:
                        cached_states = read_batch_states(ROOT) or cached_states
                    except (OSError, ValueError):
                        pass
                    state = cached_states.get(job.email.casefold()) or {}
                    if not job.outcome:
                        job.outcome = 'success' if state.get('api_fetched') else 'closed_without_completion'
                    if (not halt and not state.get('api_fetched') and account_store.should_open_resume(state)
                            and job.retries < 1 and job.outcome in ('error', 'closed_without_completion', 'timeout')
                            and job.stage != 'login_failed'):
                        job.retries += 1
                        job.keep_identity = True
                        job.data.setdefault('retries', []).append({'at': now(), 'reason': job.outcome})
                        job.outcome, job.stage, job.close_at = '', 'queued', 0.0
                        say('resume_queued', row=job.row)
                    else:
                        job.stage = 'finished'
                        say('account_finished', row=job.row, outcome=job.outcome,
                            verified=bool(state.get('email_verified')), has_api_username=bool(state.get('api_username')))
                    dirty = True
                elif job.close_at and time.monotonic() - job.close_at > 12:
                    job.process.terminate()
                elif not job.close_at and not job.retained and time.monotonic() - job.launched_at > args.session_timeout:
                    state = cached_states.get(job.email.casefold()) or {}
                    if protect_registered_session(job, state):
                        send(job, 'pause')
                        job.retained, job.outcome = True, 'followup_pending'
                        job.data['reason'] = 'Follow-up needs review; registered browser retained.'
                        job.data['open_profile_pid'] = job.process.pid
                    else:
                        job.outcome = 'timeout'
                        job.data['reason'] = 'Per-account session budget exceeded.'
                        close(job)

            active = [job for job in jobs if job.process is not None]
            peak = max(peak, len(active))
            pending = [job for job in jobs if not job.process and not job.outcome]
            pending.sort(key=lambda job: (not account_store.should_open_resume(cached_states.get(job.email.casefold()) or {}), job.row))
            if not halt and pending and len(active) < args.parallel and time.monotonic() >= next_launch:
                occupied = {job.host for job in active}
                job = next((candidate for candidate in pending if candidate.host not in occupied), None)
                if job:
                    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
                    process = subprocess.Popen([sys.executable, '-u', str(ROOT / 'controller_worker.py')], cwd=ROOT,
                                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                               text=True, encoding='utf-8', creationflags=flags,
                                               env=dict(os.environ, PYTHONUTF8='1', PYTHONUNBUFFERED='1'))
                    job.process, job.launched_at, job.close_at = process, time.monotonic(), 0.0
                    job.stage = 'launching'
                    settings = dict(action='start', csv=csv_path, row=job.row, password=password,
                                    proxy=job.proxy, fingerprint_mode='native', rotate_fingerprint=not job.keep_identity,
                                    auto_submit=True, auto_complete=True, auto_captcha=True,
                                    auto_api=True, existing_api_only=True, mail_interval=3, mail_timeout=180,
                                    retain_on_disconnect=True)
                    process.stdin.write(json.dumps(settings) + '\n'); process.stdin.flush()
                    job.reader = threading.Thread(target=reader, args=(job, process), daemon=True)
                    job.reader.start()
                    next_launch = time.monotonic() + args.gap
                    peak = max(peak, len(active) + 1)
                    say('launched', row=job.row, active=len(active) + 1, limit=args.parallel)
                    dirty = True
            if dirty or time.monotonic() - last_save > 15:
                save()
            if not any(job.process for job in jobs) and (halt or all(job.outcome for job in jobs)):
                break
            if not pending and all(job.process is None or job.retained for job in jobs):
                if not halt:
                    report['status'] = 'awaiting_followup_review' if any(job.retained for job in jobs) else 'finished'
                break
            time.sleep(POLL_INTERVAL)
        if not halt and report['status'] == 'running':
            report['status'] = 'finished'
    except KeyboardInterrupt:
        report['status'] = 'interrupted'
        say('interrupted', message='Stopping workers and preserving their progress.')
    except Exception as error:
        report['status'] = 'failed_controller_error'
        report['controller_error'] = type(error).__name__
        raise
    finally:
        try:
            cached_states = read_batch_states(ROOT) or cached_states
        except (OSError, ValueError):
            pass
        for job in jobs:
            if job.retained:
                send(job, 'pause')
            elif job.process and job.process.poll() is None and job.outcome != 'success' and protect_registered_session(job, cached_states.get(job.email.casefold()) or {}):
                job.retained, job.outcome = True, 'followup_pending'
                job.data['open_profile_pid'] = job.process.pid
                send(job, 'pause')
        for job in jobs:
            if job.process and not job.retained:
                close(job)
        for job in jobs:
            if job.retained:
                if job.process and job.process.stdin:
                    job.process.stdin.close()
                job.process = None
                continue
            if job.process:
                try:
                    job.process.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    job.process.terminate(); job.process.wait(timeout=10)
                job.process = None
                job.outcome = job.outcome or 'interrupted'
        save(final=True)
        say('batch_finished', completed=report['completed'], verified=report['verified'],
            api_usernames=report['with_api_username'], status=report['status'], output=str(output))


if __name__ == '__main__':
    main()
