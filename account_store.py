"""Process-safe persistent account progress and EchoTik API key storage."""
from contextlib import contextmanager
import csv
import json
import os
import re
import time
import random
from xml.sax.saxutils import escape as xml_escape
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from exact_ids import exact_id

ROOT = Path(__file__).resolve().parent

STEP_ORDER = {
    'pending': 0,
    'form_filled': 10,
    'signup_submitted': 20,
    'signed_up_unverified': 30,
    'login_required': 35,
    'login_submitted': 40,
    'onboarding': 50,
    'profile_completed': 60,
    'verify_email_sent': 70,
    'email_verified': 80,
    'api_claiming': 90,
    'success': 100,
}

RESUME_STEPS = {
    'signed_up_unverified',
    'login_required',
    'login_submitted',
    'onboarding',
    'profile_completed',
    'verify_email_sent',
    'email_verified',
    'api_claiming',
    'success',
}

STEP_LABELS = {
    'pending': 'Chưa chạy',
    'form_filled': 'Đã điền form',
    'signup_submitted': 'Đã bấm Sign Up',
    'signed_up_unverified': 'Đã signup - chưa verify',
    'login_required': 'Cần đăng nhập lại',
    'login_submitted': 'Đã bấm Login',
    'onboarding': 'Đang điền hồ sơ',
    'profile_completed': 'Đã xong hồ sơ',
    'verify_email_sent': 'Đã gửi mail verify',
    'email_verified': 'Đã verify - chờ lấy API',
    'api_claiming': 'Đang lấy API key',
    'success': 'Thành công (đã có API)',
}

API_CSV_FIELDS = [
    'row',
    'email',
    'status',
    'step',
    'user_id',
    'api_username',
    'api_password',
    'api_token',
    'api_remaining',
    'api_created_at',
    'email_verified_at',
    'updated_at',
]

EXCEL_TEXT_FIELDS = ('user_id', 'api_username')
_ILLEGAL_XML_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')


def format_excel_csv_cell(field, value):
    """Force Excel to keep 18-digit Snowflake IDs (user_id, api_username) as Text in CSV."""
    if value is None:
        return ''
    text = exact_id(value, field) if field in EXCEL_TEXT_FIELDS else str(value)
    if field in EXCEL_TEXT_FIELDS and text.strip():
        if text.startswith('="') and text.endswith('"'):
            return text
        escaped = text.replace('"', '""')
        return f'="{escaped}"'
    return text


def _write_xlsx_atomic(xlsx_path, records, fields=None):
    """Write a dependency-free OpenXML .xlsx with user_id & api_username explicitly typed as Text (@)."""
    fields = API_CSV_FIELDS if fields is None else fields
    col_widths = {
        'row': 7, 'email': 32, 'status': 14, 'step': 14,
        'user_id': 23, 'api_username': 23, 'api_password': 36, 'api_token': 42,
        'api_remaining': 14, 'api_created_at': 21, 'email_verified_at': 21, 'updated_at': 27,
    }

    def _col_letter(idx):
        out = ''
        n = idx + 1
        while n:
            n, rem = divmod(n - 1, 26)
            out = chr(65 + rem) + out
        return out

    def _clean(val):
        return xml_escape(_ILLEGAL_XML_RE.sub('', str(val if val is not None else '')))

    cols_xml = ''.join(
        f'<col min="{i + 1}" max="{i + 1}" width="{col_widths.get(f, 18)}" customWidth="1"/>'
        for i, f in enumerate(fields)
    )
    rows_xml = []
    header_cells = ''.join(
        f'<c r="{_col_letter(c)}1" s="1" t="inlineStr"><is><t>{_clean(field)}</t></is></c>'
        for c, field in enumerate(fields)
    )
    rows_xml.append(f'<row r="1">{header_cells}</row>')

    int_fields = {'row', 'api_remaining'}
    for r_idx, rec in enumerate(records, start=2):
        cells = []
        for c_idx, field in enumerate(fields):
            ref = f'{_col_letter(c_idx)}{r_idx}'
            raw = rec.get(field, '')
            if field in EXCEL_TEXT_FIELDS:
                raw = exact_id(raw, field)
            if field in int_fields and str(raw).strip().lstrip('-').isdigit():
                cells.append(f'<c r="{ref}" s="0"><v>{int(raw)}</v></c>')
            else:
                text = _clean(raw)
                cells.append(f'<c r="{ref}" s="2" t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>')
        rows_xml.append(f'<row r="{r_idx}">{"".join(cells)}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<cols>{cols_xml}</cols>'
        f'<sheetData>{"".join(rows_xml)}</sheetData>'
        '</worksheet>'
    )
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="2">'
        '<font><sz val="11"/><name val="Segoe UI"/></font>'
        '<font><b/><sz val="11"/><name val="Segoe UI"/></font>'
        '</fonts>'
        '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="3">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="49" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1" applyNumberFormat="1"/>'
        '<xf numFmtId="49" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
        '</cellXfs>'
        '</styleSheet>'
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="API Keys" sheetId="1" r:id="rId1"/></sheets>'
        '</workbook>'
    )
    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '</Relationships>'
    )
    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '</Types>'
    )

    xlsx_path = Path(xlsx_path)
    tmp_xlsx = xlsx_path.with_suffix(f'.{os.getpid()}.tmp')
    try:
        with zipfile.ZipFile(tmp_xlsx, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('[Content_Types].xml', content_types_xml)
            zf.writestr('_rels/.rels', root_rels_xml)
            zf.writestr('xl/workbook.xml', workbook_xml)
            zf.writestr('xl/_rels/workbook.xml.rels', wb_rels_xml)
            zf.writestr('xl/styles.xml', styles_xml)
            zf.writestr('xl/worksheets/sheet1.xml', sheet_xml)
        tmp_xlsx.replace(xlsx_path)
        return True
    except PermissionError:
        if tmp_xlsx.exists():
            tmp_xlsx.unlink(missing_ok=True)
        return False


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def _state_lock(root=ROOT):
    directory = Path(root) / 'runtime'
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / 'state.lock'
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR)
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b'0')
        os.lseek(fd, 0, os.SEEK_SET)
        if os.name == 'nt':
            import msvcrt
            deadline = time.monotonic() + 90
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in (11, 13, 36) or time.monotonic() >= deadline:
                        raise
                    time.sleep(random.uniform(0.025, 0.12))
        try:
            yield
        finally:
            if os.name == 'nt':
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


def _atomic_write_text(path, content, encoding='utf-8'):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f'.{os.getpid()}.tmp')
    tmp.write_text(content, encoding=encoding)
    # Antivirus and short snapshot reads can momentarily deny replace on
    # Windows. Keep the previous complete state and retry this same write.
    deadline = time.monotonic() + 5
    while True:
        try:
            tmp.replace(path)
            break
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _default_record(email):
    return {
        'email': email,
        'row': None,
        'step': 'pending',
        'status': 'pending',
        'signed_up': False,
        'profile_completed': False,
        'email_verified': False,
        'email_verified_at': '',
        'api_fetched': False,
        'user_id': '',
        'api_username': '',
        'api_password': '',
        'api_token': '',
        'api_remaining': 0,
        'api_created_at': '',
        'diagnosis': '',
        'attempts': 0,
        'last_error': '',
        'fingerprint_id': '',
        'fingerprint_mode': 'saved',
        'proxy_key': '',
        'profile': '',
        'updated_at': '',
    }


def _read_states_unlocked(root=ROOT):
    root = Path(root)
    state_path = root / 'account_state.json'
    states = {}
    if state_path.exists():
        try:
            raw = json.loads(state_path.read_text(encoding='utf-8'))
            if isinstance(raw, dict):
                for key, item in raw.items():
                    if isinstance(item, dict) and item.get('email'):
                        merged = _default_record(item['email'])
                        merged.update(item)
                        states[item['email'].casefold()] = merged
        except (OSError, ValueError):
            pass

    # Merge legacy results.jsonl records if not already tracked as verified/success.
    results_path = root / 'results.jsonl'
    if results_path.exists():
        try:
            for line in results_path.read_text(encoding='utf-8').splitlines():
                if not line.strip():
                    continue
                item = json.loads(line)
                email = (item.get('email') or '').strip()
                if not email:
                    continue
                key = email.casefold()
                rec = states.setdefault(key, _default_record(email))
                if item.get('status') in ('email_verified', 'success'):
                    rec['signed_up'] = True
                    rec['profile_completed'] = True
                    rec['email_verified'] = True
                    if not rec.get('email_verified_at') and item.get('at'):
                        rec['email_verified_at'] = item['at']
                    if not rec.get('api_fetched'):
                        if STEP_ORDER.get(rec.get('step', 'pending'), 0) < STEP_ORDER['email_verified']:
                            rec['step'] = 'email_verified'
                        if rec.get('status') not in ('success',):
                            rec['status'] = 'email_verified'
                    if not rec.get('updated_at') and item.get('at'):
                        rec['updated_at'] = item['at']
        except (OSError, ValueError):
            pass
    return states


def _write_states_unlocked(states, root=ROOT):
    root = Path(root)
    _atomic_write_text(
        root / 'account_state.json',
        json.dumps(states, indent=2, ensure_ascii=False),
        encoding='utf-8',
    )


def _export_api_files_unlocked(states, root=ROOT):
    root = Path(root)
    api_records = [
        rec for rec in states.values()
        if rec.get('api_fetched') and (rec.get('api_username') or rec.get('api_token'))
    ]
    api_records.sort(key=lambda r: (r.get('row') if isinstance(r.get('row'), int) else 10**9, r.get('email', '').casefold()))
    _atomic_write_text(
        root / 'api_keys.json',
        json.dumps(api_records, indent=2, ensure_ascii=False),
        encoding='utf-8',
    )
    _write_xlsx_atomic(root / 'api_keys.xlsx', api_records)
    csv_path = root / 'api_keys.csv'
    tmp_csv = csv_path.with_suffix(f'.{os.getpid()}.tmp')
    try:
        with tmp_csv.open('w', encoding='utf-8-sig', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=API_CSV_FIELDS)
            writer.writeheader()
            for rec in api_records:
                writer.writerow({field: format_excel_csv_cell(field, rec.get(field, '')) for field in API_CSV_FIELDS})
        tmp_csv.replace(csv_path)
    except PermissionError:
        if tmp_csv.exists():
            tmp_csv.unlink(missing_ok=True)


def _append_result_unlocked(email, status, mode, evidence, *, api_saved=False, root=ROOT):
    path = Path(root) / 'results.jsonl'
    records = []
    if path.exists():
        try:
            records = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
        except (OSError, ValueError):
            records = []
    already = any(
        r.get('email', '').casefold() == email.casefold()
        and r.get('status') == status
        and bool(r.get('api_saved', False)) == bool(api_saved)
        for r in records
    )
    if already:
        return
    entry = {
        'email': email,
        'status': status,
        'mode': mode,
        'api_saved': bool(api_saved),
        'at': _now_iso(),
        'evidence': evidence,
    }
    with path.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(entry, ensure_ascii=True) + '\n')


def load_all_states(root=ROOT):
    with _state_lock(root):
        return _read_states_unlocked(root)


def get_account_state(email, root=ROOT):
    if not email:
        return None
    states = load_all_states(root)
    return states.get(email.casefold())


def is_completed(record):
    if not record:
        return False
    return bool(record.get('status') == 'success' and record.get('api_fetched'))


def should_open_resume(record):
    if not record:
        return False
    return bool(
        record.get('signed_up')
        or record.get('profile_completed')
        or record.get('email_verified')
        or record.get('api_fetched')
        or record.get('step') in RESUME_STEPS
    )


def update_account(
    email,
    *,
    step=None,
    status=None,
    row=None,
    signed_up=None,
    profile_completed=None,
    email_verified=None,
    email_verified_at=None,
    user_id=None,
    diagnosis=None,
    increment_attempts=False,
    last_error=None,
    fingerprint_id=None,
    profile=None,
    proxy_key=None,
    fingerprint_mode=None,
    root=ROOT,
):
    if not email:
        return None
    key = email.casefold()
    with _state_lock(root):
        states = _read_states_unlocked(root)
        rec = states.setdefault(key, _default_record(email))
        rec['email'] = email
        if row is not None:
            rec['row'] = int(row)
        if increment_attempts:
            rec['attempts'] = int(rec.get('attempts', 0) or 0) + 1
        if diagnosis is not None:
            rec['diagnosis'] = str(diagnosis)[:180]
        if fingerprint_id:
            rec['fingerprint_id'] = fingerprint_id
        if proxy_key is not None:
            rec['proxy_key'] = proxy_key
        if fingerprint_mode is not None:
            rec['fingerprint_mode'] = fingerprint_mode
        if profile:
            rec['profile'] = str(profile)
        if user_id:
            rec['user_id'] = exact_id(user_id, 'user_id')

        # Sticky milestone flags (never regress from True back to False).
        if signed_up:
            rec['signed_up'] = True
        if profile_completed:
            rec['signed_up'] = True
            rec['profile_completed'] = True
        if email_verified:
            rec['signed_up'] = True
            rec['profile_completed'] = True
            rec['email_verified'] = True
        if email_verified_at:
            rec['email_verified_at'] = str(email_verified_at)

        already_done = bool(rec.get('api_fetched') and rec.get('email_verified'))
        if step is not None:
            if step in ('signed_up_unverified', 'login_required', 'login_submitted', 'onboarding'):
                rec['signed_up'] = True
            elif step in ('profile_completed', 'verify_email_sent'):
                rec['signed_up'] = True
                rec['profile_completed'] = True
            elif step in ('email_verified', 'api_claiming'):
                rec['signed_up'] = True
                rec['profile_completed'] = True
                rec['email_verified'] = True
            elif step == 'success':
                rec['signed_up'] = True
                rec['profile_completed'] = True
                rec['email_verified'] = True
            if not already_done or step == 'success':
                rec['step'] = step

        if status is not None:
            if not already_done or status == 'success':
                rec['status'] = status
        elif already_done:
            rec['status'] = 'success'
            rec['step'] = 'success'
        elif rec['email_verified']:
            if rec['status'] not in ('needs_review', 'failed'):
                rec['status'] = 'email_verified'
        elif step and step != 'pending':
            if rec['status'] in ('pending', 'needs_review', 'failed', ''):
                rec['status'] = 'in_progress'

        if last_error is not None:
            rec['last_error'] = str(last_error)
        elif status in ('in_progress', 'email_verified', 'success'):
            rec['last_error'] = ''

        rec['updated_at'] = _now_iso()
        _write_states_unlocked(states, root)
        return dict(rec)


def record_verified(
    email,
    mode='register',
    *,
    row=None,
    user_id=None,
    email_verified_at=None,
    fingerprint_id=None,
    profile=None,
    root=ROOT,
):
    key = email.casefold()
    with _state_lock(root):
        states = _read_states_unlocked(root)
        rec = states.setdefault(key, _default_record(email))
        rec['email'] = email
        if row is not None:
            rec['row'] = int(row)
        if user_id:
            rec['user_id'] = exact_id(user_id, 'user_id')
        if fingerprint_id:
            rec['fingerprint_id'] = fingerprint_id
        if profile:
            rec['profile'] = str(profile)
        rec['signed_up'] = True
        rec['profile_completed'] = True
        rec['email_verified'] = True
        rec['email_verified_at'] = str(email_verified_at or rec.get('email_verified_at') or _now_iso())
        if rec.get('api_fetched'):
            rec['step'] = 'success'
            rec['status'] = 'success'
        else:
            if STEP_ORDER.get(rec.get('step', 'pending'), 0) < STEP_ORDER['email_verified']:
                rec['step'] = 'email_verified'
            rec['status'] = 'email_verified'
        rec['last_error'] = ''
        rec['updated_at'] = _now_iso()
        _write_states_unlocked(states, root)
        _append_result_unlocked(
            email,
            'email_verified',
            mode,
            'Matching authenticated account with verified email confirmed.',
            api_saved=bool(rec.get('api_fetched')),
            root=root,
        )
        return dict(rec)


def record_api_key(
    email,
    api_info,
    mode='register',
    *,
    row=None,
    fingerprint_id=None,
    profile=None,
    root=ROOT,
):
    key = email.casefold()
    username = exact_id(api_info.get('api_username') or api_info.get('username') or '', 'api_username').strip()
    password = str(api_info.get('api_password') or api_info.get('password') or '').strip()
    token = str(api_info.get('api_token') or api_info.get('token') or '').strip()
    if not username and not token:
        raise ValueError('API credentials must include username or token.')
    with _state_lock(root):
        states = _read_states_unlocked(root)
        rec = states.setdefault(key, _default_record(email))
        rec['email'] = email
        if row is not None:
            rec['row'] = int(row)
        if fingerprint_id:
            rec['fingerprint_id'] = fingerprint_id
        if profile:
            rec['profile'] = str(profile)
        if api_info.get('user_id'):
            rec['user_id'] = exact_id(api_info['user_id'], 'user_id')
        if api_info.get('email_verified_at'):
            rec['email_verified_at'] = str(api_info['email_verified_at'])
        rec['signed_up'] = True
        rec['profile_completed'] = True
        rec['email_verified'] = True
        rec['api_fetched'] = True
        rec['api_username'] = username
        rec['api_password'] = password
        rec['api_token'] = token
        rec['api_remaining'] = int(api_info.get('api_remaining', api_info.get('remaining_count', 0)) or 0)
        rec['api_created_at'] = str(api_info.get('api_created_at') or api_info.get('create_time') or '')
        rec['step'] = 'success'
        rec['status'] = 'success'
        rec['last_error'] = ''
        rec['updated_at'] = _now_iso()
        _write_states_unlocked(states, root)
        _export_api_files_unlocked(states, root)
        _append_result_unlocked(
            email,
            'email_verified',
            mode,
            'Email verified and EchoTik Open API credentials fetched and saved.',
            api_saved=True,
            root=root,
        )
        return dict(rec)


def export_api_files(root=ROOT):
    with _state_lock(root):
        states = _read_states_unlocked(root)
        _export_api_files_unlocked(states, root)
        return sum(1 for r in states.values() if r.get('api_fetched'))
