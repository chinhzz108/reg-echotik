"""Find a recent official EchoTik email-verification link without opening it."""
import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, urlparse

from mail_otp import MailError, access_token, is_echotik, load_account, recent_headers, request_json, utc_datetime


class Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        if tag.lower() == 'a':
            self.current = {'url': dict(attrs).get('href', ''), 'label': ''}

    def handle_data(self, text):
        if self.current is not None:
            self.current['label'] += text

    def handle_endtag(self, tag):
        if tag.lower() == 'a' and self.current is not None:
            self.links.append(self.current)
            self.current = None


def verification_links(body):
    parser = Links()
    parser.feed(body)
    result = []
    for link in parser.links:
        parsed = urlparse(link['url'])
        host = (parsed.hostname or '').lower()
        official = host == 'echotik.live' or host.endswith('.echotik.live')
        hint = (link['label'] + ' ' + parsed.path).lower()
        if (official and parsed.scheme == 'https' and not parsed.username
                and parsed.port in (None, 443)
                and any(word in hint for word in ('verif', 'activat', 'confirm'))):
            if link['url'] not in [item['url'] for item in result]:
                result.append(link)
    return result


def find_verification_link(token, since, expected_email=None, exclude_urls=()):
    excluded = set(exclude_urls or ())
    for header in recent_headers(token, since):
        if not is_echotik(header) or utc_datetime(header['receivedDateTime']) < since:
            continue
        identifier = quote(header['id'], safe='')
        message = request_json('https://graph.microsoft.com/v1.0/me/messages/' + identifier
                               + '?$select=body,subject,from,receivedDateTime', token=token)
        if utc_datetime(message['receivedDateTime']) < since:
            continue
        links = verification_links(message.get('body', {}).get('content', ''))
        if expected_email:
            links = [link for link in links if not parse_qs(urlparse(link['url']).query).get('email')
                     or parse_qs(urlparse(link['url']).query)['email'][0].casefold() == expected_email.casefold()]
        links = [link for link in links if link['url'] not in excluded]
        if len(links) == 1:
            return dict(links[0], received=message['receivedDateTime'])
        if len(links) > 1:
            raise MailError('Multiple different verification links were found; review the email before proceeding.')
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--csv', required=True)
    parser.add_argument('--row', type=int, default=1)
    parser.add_argument('--since')
    parser.add_argument('--url', action='store_true', help='Output the sensitive link for an explicitly requested browser verification')
    args = parser.parse_args()
    try:
        if os.environ.get('CODEX_SANDBOX_NETWORK_DISABLED') == '1':
            raise MailError('This execution environment disables network access.')
        account = load_account(args.csv, args.row)
        token = access_token(account)
        since = utc_datetime(args.since) if args.since else datetime.now(timezone.utc) - timedelta(minutes=5)
        link = find_verification_link(token, since, account.email)
        if not link:
            raise MailError('No recent official EchoTik verification link was found.')
        if args.url:
            print(link['url'])
        else:
            parsed = urlparse(link['url'])
            print(json.dumps({'host': parsed.hostname, 'path': parsed.path,
                              'label': link['label'].strip(), 'received': link['received']}))
    except (MailError, ValueError, KeyError, OSError) as error:
        print(str(error) if isinstance(error, MailError) else 'Unable to inspect the verification email.')
        raise SystemExit(1)


if __name__ == '__main__':
    main()
