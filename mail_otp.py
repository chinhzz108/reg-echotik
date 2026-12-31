"""Read recent EchoTik verification mail using the selected CSV account."""
import argparse
import csv
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


class MailError(Exception):
    """A safe-to-display error without account tokens or message contents."""
    def __init__(self, message, http_status=None, retry_after=None):
        super().__init__(message)
        self.http_status = http_status
        self.retry_after = retry_after


@dataclass
class MailAccount:
    email: str
    refresh_token: str = field(repr=False)
    client_id: str = field(repr=False)


def load_account(filename, row_number=1):
    if row_number < 1:
        raise MailError('CSV row must be positive.')
    with open(filename, encoding='utf-8-sig', newline='') as stream:
        row = next((r for i, r in enumerate(csv.DictReader(stream), 1)
                    if i == row_number), None)
    if row is None:
        raise MailError('CSV row does not exist.')
    parts = row.get('T\u00e0i kho\u1ea3n', '').split('|')
    if len(parts) != 4 or not all(parts):
        raise MailError('Expected email|password|refresh_token|client_id in account column.')
    email, _, token, client = parts
    if email.casefold() != row.get('UID', '').strip().casefold():
        raise MailError('CSV email and account identity do not match.')
    return MailAccount(email, token, client)


def request_json(url, *, form=None, token=None):
    headers = {'Accept': 'application/json'}
    data = None
    if form is not None:
        data = urlencode(form).encode('utf-8')
        headers['Content-Type'] = 'application/x-www-form-urlencoded'
    if token:
        headers['Authorization'] = 'Bearer ' + token
    request = Request(url, data=data, headers=headers)
    try:
        with urlopen(request, timeout=20) as response:
            return json.load(response)
    except HTTPError as error:
        # Do not echo provider error descriptions, request URLs or tokens.
        retry = error.headers.get('Retry-After', '') if error.headers else ''
        raise MailError(f'Microsoft rejected the mail request (HTTP {error.code}).',
                        http_status=error.code, retry_after=int(retry) if retry.isdigit() else None) from None
    except (URLError, TimeoutError, OSError):
        raise MailError('Mail connection failed or timed out.') from None


def access_token(account):
    result = request_json(
        'https://login.microsoftonline.com/consumers/oauth2/v2.0/token',
        form={'client_id': account.client_id,
              'grant_type': 'refresh_token',
              'refresh_token': account.refresh_token},
    )
    token = result.get('access_token')
    if not token:
        raise MailError('Microsoft did not return an access token.')
    # Refresh only the existing grant; never start consent or broaden scopes.
    account.refresh_token = result.get('refresh_token', account.refresh_token)
    return token


def utc_datetime(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise MailError('Message timestamp must include a timezone.')
    return parsed.astimezone(timezone.utc)


def is_echotik(message):
    subject = message.get('subject', '').casefold()
    sender = message.get('from', {}).get('emailAddress', {}).get('address', '').casefold()
    domain = sender.rpartition('@')[2]
    return ('echotik' in subject or domain in ('echotik.live', 'echotik.com')
            or domain.endswith(('.echotik.live', '.echotik.com')))


class TextParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def extract_code(message):
    if not is_echotik(message):
        return None
    parser = TextParser()
    parser.feed(message.get('body', {}).get('content', ''))
    text = ' '.join([message.get('subject', ''), *parser.parts])
    pattern = r'(?:verification\s+code|security\s*code|code|OTP|\u9a8c\u8bc1\u7801)\D{0,40}(\d{4,8})(?!\d)'
    match = re.search(pattern, text, re.IGNORECASE)
    if match:
        return match.group(1)
    # Require one unambiguous six-digit code when the layout splits its label.
    codes = set(re.findall(r'(?<!\d)\d{6}(?!\d)', text))
    return codes.pop() if len(codes) == 1 else None


def recent_headers(token, since):
    params = urlencode({
        '$select': 'id,subject,from,receivedDateTime',
        '$filter': 'receivedDateTime ge ' + since.isoformat().replace('+00:00', 'Z'),
        '$orderby': 'receivedDateTime desc', '$top': '25',
    })
    result = request_json('https://graph.microsoft.com/v1.0/me/messages?' + params, token=token)
    return result.get('value', [])


def find_otp(token, since):
    for header in recent_headers(token, since):
        if not is_echotik(header):
            continue
        if utc_datetime(header['receivedDateTime']) < since:
            continue
        message_id = quote(header['id'], safe='')
        message = request_json(
            'https://graph.microsoft.com/v1.0/me/messages/' + message_id
            + '?$select=subject,body,from,receivedDateTime', token=token)
        if utc_datetime(message['receivedDateTime']) < since:
            continue
        code = extract_code(message)
        if code:
            return code
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--csv', required=True)
    parser.add_argument('--row', type=int, default=1)
    parser.add_argument('--check', action='store_true', help='Offline CSV validation only')
    parser.add_argument('--check-mail', action='store_true', help='Check Microsoft mailbox access without displaying messages')
    parser.add_argument('--since', help='UTC timestamp when you requested the verification code')
    parser.add_argument('--wait', type=int, default=120, help='Maximum wait, 1-300 seconds')
    args = parser.parse_args()
    try:
        account = load_account(args.csv, args.row)
        if args.check:
            print('OK: selected email and OAuth credential fields match.')
            return
        if os.environ.get('CODEX_SANDBOX_NETWORK_DISABLED') == '1':
            raise MailError('This execution environment disables network access.')
        if not 1 <= args.wait <= 300:
            raise MailError('--wait must be between 1 and 300 seconds.')
        if not args.check_mail and not args.since:
            raise MailError('Provide --since with the timestamp when you requested OTP.')
        since = utc_datetime(args.since) if args.since else datetime.now(timezone.utc) - timedelta(minutes=5)
        token = access_token(account)
        if args.check_mail:
            recent_headers(token, since)
            print('OK: Microsoft mailbox is accessible. No mail contents displayed.')
            return
        deadline = time.monotonic() + args.wait
        while True:
            code = find_otp(token, since)
            if code:
                print('EchoTik verification code: ' + code)
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MailError('No fresh EchoTik verification code received before timeout.')
            time.sleep(min(5, remaining))
    except (MailError, ValueError, KeyError, OSError) as error:
        print(str(error) if isinstance(error, MailError) else 'Unable to read the selected mail account.')
        raise SystemExit(1)


if __name__ == '__main__':
    main()
