"""Run an explicitly requested, bounded live batch through the existing worker.

Passwords and mailbox/proxy credentials are sent only through the worker's stdin.
The report contains outcome metadata, never API passwords or mailbox tokens.
"""
import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import account_store
from local_secret import load_default
from queue_app import load_pool, load_saved_csv
from queue_model import pick_proxy, read_csv_emails

ROOT = Path(__file__).resolve().parent


def now():
    return datetime.now(timezone.utc).isoformat()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--csv')
    parser.add_argument('--first-row', type=int, required=True)
    parser.add_argument('--count', type=int, default=10)
    parser.add_argument('--gap', type=int, default=30)
    parser.add_argument('--session-timeout', type=int, default=420)
    parser.add_argument('--report', default='runtime/live-batch-test.json')
    parser.add_argument('--keep-unsigned-identity', action='store_true')
    parser.add_argument('--no-auto-api', action='store_true', help='Stop after email verification without requesting an API trial.')
    parser.add_argument('--fingerprint-mode', choices=('saved', 'native'),
                        help='native uses the actual machine without injected identity settings.')
    args = parser.parse_args()
    if not 1 <= args.count <= 10 or args.gap < 30:
        parser.error('A test batch supports 1-10 accounts and at least 30 seconds between starts.')
    csv_path = args.csv or load_saved_csv()
    rows = read_csv_emails(csv_path)
    numbers = list(range(args.first_row, args.first_row + args.count))
    if not numbers or numbers[0] < 1 or numbers[-1] > len(rows):
        parser.error('Requested row range is outside the CSV.')
    password, proxies = load_default(), load_pool()
    if len(password) < 8:
        raise ValueError('No saved signup password is configured.')
    report_path = ROOT / args.report
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report = {'started_at': now(), 'requested_rows': numbers, 'results': [], 'status': 'running'}

    def save():
        temp = report_path.with_suffix('.tmp')
        temp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        temp.replace(report_path)

    def out(row, event, **data):
        print(json.dumps({'row': row, 'event': event, **data}, ensure_ascii=True), flush=True)

    save()
    last_launch = 0
    for number in numbers:
        email = rows[number - 1]
        saved = account_store.get_account_state(email) or {}
        if account_store.is_completed(saved):
            report['results'].append({'row': number, 'email': email, 'outcome': 'already_completed'})
            save()
            continue
        gap_left = args.gap - (time.monotonic() - last_launch)
        if gap_left > 0:
            out(number, 'cooldown', seconds=round(gap_left, 1))
            time.sleep(gap_left)
        result = {'row': number, 'email': email, 'started_at': now(), 'outcome': 'running',
                  'captcha_seen': False, 'captcha_attempted': False, 'events': []}
        rotate = not args.keep_unsigned_identity
        selected_proxy = pick_proxy(proxies, number, attempts=int(saved.get('attempts', 0) or 0),
                                    signed_up=account_store.should_open_resume(saved), rotate=rotate,
                                    saved_key=saved.get('proxy_key', ''))
        report['results'].append(result)
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        process = subprocess.Popen(
            [sys.executable, '-u', str(ROOT / 'controller_worker.py')], cwd=ROOT,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8', env=dict(os.environ, PYTHONUTF8='1', PYTHONUNBUFFERED='1'),
            creationflags=flags,
        )
        messages = queue.Queue()

        def reader(stream, kind, target_queue):
            for line in stream:
                try:
                    data = json.loads(line)
                    if isinstance(data, dict) and data.get('event'):
                        target_queue.put(data)
                except ValueError:
                    # Browser stderr may include URLs or page internals; don't echo it.
                    pass
            if kind == 'stdout':
                target_queue.put({'event': 'process_exit'})

        readers = [threading.Thread(target=reader, args=(process.stdout, 'stdout', messages), daemon=True),
                   threading.Thread(target=reader, args=(process.stderr, 'stderr', messages), daemon=True)]
        for thread in readers:
            thread.start()

        def send(action, **data):
            if process.poll() is None:
                try:
                    process.stdin.write(json.dumps({'action': action, **data}) + '\n')
                    process.stdin.flush()
                except (OSError, BrokenPipeError):
                    pass

        send('start', row=number, csv=csv_path, password=password,
             proxy=selected_proxy, rotate_fingerprint=rotate,
             fingerprint_mode=args.fingerprint_mode,
             auto_submit=True, auto_complete=True, auto_api=not args.no_auto_api, auto_captcha=True,
             mail_interval=3, mail_timeout=150, capture_states=True)
        last_launch = time.monotonic()
        out(number, 'started', email=email)
        save()
        deadline = time.monotonic() + args.session_timeout
        terminal_at = None
        last_stage = ''
        stop_batch = False
        try:
            while process.poll() is None:
                if time.monotonic() >= deadline:
                    result.update(outcome='timeout', reason=f'Session exceeded {args.session_timeout}s')
                    send('diagnose')
                    terminal_at = time.monotonic()
                    deadline += 15
                if terminal_at and time.monotonic() - terminal_at >= 10:
                    break
                try:
                    data = messages.get(timeout=1)
                except queue.Empty:
                    continue
                event = data['event']
                if event == 'state':
                    stage = data.get('stage', '')
                    if stage != last_stage:
                        last_stage = stage
                        result['events'].append({'at': now(), 'stage': stage})
                        out(number, 'state', stage=stage)
                    if stage in ('captcha', 'captcha_solving'):
                        result['captcha_seen'] = True
                    if stage == 'captcha_solving':
                        result['captcha_attempted'] = True
                elif event == 'profile':
                    result['profile'] = data.get('profile', '')
                    result['fingerprint_id'] = data.get('fingerprint_id', '')
                elif event == 'captcha_progress':
                    result['captcha_attempted'] = True
                    out(number, event, message=data.get('message', ''))
                elif event == 'captcha_result':
                    result['captcha_result'] = data.get('status', '')
                    out(number, event, status=data.get('status', ''))
                elif event == 'signup_blocked':
                    result['reason'] = data.get('message', '')
                    result['signup_code'] = data.get('code')
                    result['captcha_api_accepted'] = data.get('captcha_api_accepted', False)
                    result['diagnostics'] = data.get('diagnostics', '')
                    out(number, event, message=result['reason'])
                    result['outcome'] = 'rate_limited' if '429' in result['reason'] else 'signup_blocked'
                    stop_batch = True
                    break
                elif event in ('captcha_failed', 'error'):
                    result.update(outcome=event, reason=data.get('message', ''))
                    out(number, event, message=result['reason'])
                    send('pause')
                    send('diagnose')
                    terminal_at = time.monotonic()
                    if event == 'captcha_failed':
                        # Preserve evidence and stop for adapter diagnosis before more accounts.
                        stop_batch = True
                elif event == 'success':
                    result['outcome'] = 'success'
                    out(number, event)
                    break
                elif event == 'diagnosed':
                    result['diagnostics'] = data.get('path', '')
                    if terminal_at:
                        break
                elif event in ('closed', 'process_exit'):
                    break
                save()
        finally:
            send('close')
            try:
                process.wait(timeout=12)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(timeout=10)
            for thread in readers:
                thread.join(timeout=2)
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
            latest = account_store.get_account_state(email) or {}
            result.update(finished_at=now(), saved_step=latest.get('step', ''),
                          email_verified=bool(latest.get('email_verified')),
                          api_fetched=bool(latest.get('api_fetched')),
                          api_remaining=latest.get('api_remaining', 0))
            if result['outcome'] == 'running':
                result.update(outcome='closed', reason=latest.get('last_error', 'Worker closed without completion.'))
            save()
            out(number, 'finished', outcome=result['outcome'], saved_step=result['saved_step'])
        if stop_batch:
            report['status'] = 'stopped_for_review'
            break
    else:
        report['status'] = 'finished'
    report['finished_at'] = now()
    save()
    out(0, 'batch_finished', report=str(report_path), status=report['status'], attempted=len(report['results']))


if __name__ == '__main__':
    main()
