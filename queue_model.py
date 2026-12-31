"""Queue planning and CSV loading independent of browser and GUI side effects."""
import csv
import hashlib
from dataclasses import dataclass

from account_store import is_completed, should_open_resume


@dataclass
class AccountTask:
    row: int
    email: str
    proxy: str
    state: str = 'queued'
    saved_step: str = 'pending'
    saved_status: str = 'pending'
    signed_up: bool = False
    password_ready: bool = False
    signup_clicked: bool = False
    fingerprint_id: str = ''
    profile: str = ''
    mail_attempts: int = 0
    api_username: str = ''
    api_remaining: int = 0
    diagnosis: str = ''
    attempts: int = 0
    last_error: str = ''
    stage_since: float = 0.0
    mail_last_at: float = 0.0
    close_sent_at: float = 0.0
    process: object = None
    proxy_key: str = ''


def extract_row_email(row):
    for key in ('UID', 'uid', 'email', 'Email', 'EMAIL', 'Mail', 'mail'):
        value = (row.get(key) or '').strip()
        if value:
            return value
    account_col = (row.get('T\u00e0i kho\u1ea3n') or row.get('Account') or row.get('account') or '').strip()
    if '|' in account_col:
        return account_col.split('|', 1)[0].strip()
    return ''


def read_csv_emails(csv_path):
    with open(csv_path, encoding='utf-8-sig', newline='') as stream:
        return [extract_row_email(row) for row in csv.DictReader(stream)]


def proxy_key(proxy):
    """An opaque pool reference; credentials stay in the protected pool."""
    return hashlib.sha256(proxy.strip().encode()).hexdigest() if proxy else 'direct'


def pick_proxy(proxies, row_number, attempts=0, signed_up=False, *, rotate=False, saved_key=''):
    stable = signed_up or not rotate
    if saved_key == 'direct' and stable:
        return ''
    previous = next((i for i, value in enumerate(proxies) if proxy_key(value) == saved_key), None)
    if saved_key and saved_key != 'direct' and previous is None and stable:
        raise ValueError('The saved proxy is missing from the pool. Restore it before resuming this session.')
    if not proxies:
        return ''
    if previous is not None:
        if stable or attempts == 0:
            return proxies[previous]
        candidates = [proxies[(previous + offset) % len(proxies)] for offset in range(1, len(proxies) + 1)]
        previous_host = proxies[previous].split(':', 1)[0].casefold()
        return next((value for value in candidates if value.split(':', 1)[0].casefold() != previous_host), candidates[0])
    offset = max(0, attempts) if rotate and not signed_up else 0
    return proxies[(row_number - 1 + offset) % len(proxies)]


def proxy_available(task, tasks):
    """Serialize sessions sharing an exit host, including different ports on one IP."""
    host = (task.proxy or '').split(':', 1)[0].strip().casefold()
    for other in tasks:
        if other is task or other.process is None or other.process.poll() is not None:
            continue
        if (other.proxy or '').split(':', 1)[0].strip().casefold() == host:
            return False
    return True


def plan_tasks(rows, start, end, proxies, verified=(), skip_verified=True, states=None):
    if not rows:
        raise ValueError('CSV file has no account rows.')
    if not 1 <= start <= end <= len(rows):
        raise ValueError('Choose a valid CSV row range.')
    known = {value.casefold() for value in verified}
    seen = set()
    tasks = []
    pool_keys = {proxy_key(value) for value in proxies} | {'direct'}
    for number in range(start, end + 1):
        email = rows[number - 1]
        if not email or email.casefold() in seen:
            continue
        seen.add(email.casefold())
        rec = states.get(email.casefold()) if isinstance(states, dict) else None
        signed_up = should_open_resume(rec)
        attempts = int(rec.get('attempts', 0) or 0) if rec else 0
        saved_key = rec.get('proxy_key', '') if rec else ''
        task = AccountTask(
            number,
            email,
            # Preview remains available even if a saved proxy was removed. Launch
            # validates the reference before starting a worker.
            pick_proxy(proxies, number, attempts=attempts, signed_up=signed_up,
                       saved_key=saved_key if saved_key in pool_keys else ''),
            saved_step=rec.get('step', 'pending') if rec else 'pending',
            saved_status=rec.get('status', 'pending') if rec else 'pending',
            signed_up=signed_up,
            fingerprint_id=rec.get('fingerprint_id', '') if rec else '',
            profile=rec.get('profile', '') if rec else '',
            api_username=rec.get('api_username', '') if rec else '',
            api_remaining=int(rec.get('api_remaining', 0) or 0) if rec else 0,
            diagnosis=rec.get('diagnosis', '') if rec else '',
            attempts=attempts,
            last_error=rec.get('last_error', '') if rec else '',
            proxy_key=saved_key,
        )
        if states is not None:
            completed = is_completed(rec)
            if skip_verified and completed:
                task.state = 'skipped'
        elif skip_verified and email.casefold() in known:
            task.state = 'skipped'
        tasks.append(task)
    return tasks


def available_slots(tasks, limit):
    active = sum(task.process is not None and task.process.poll() is None for task in tasks)
    return max(0, limit - active)
