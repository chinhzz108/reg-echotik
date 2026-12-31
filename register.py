"""Interactive EchoTik signup assistant with a persistent Camoucat profile."""
import argparse
import asyncio
import csv
import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def proxy_config(value):
    if not value:
        return None
    parts = value.strip().rstrip('\\').split(':', 3)
    if len(parts) != 4 or not parts[1].isdigit():
        raise ValueError('Proxy must be HOST:PORT:USER:PASS')
    host, port, username, password = parts
    if not 1 <= int(port) <= 65535:
        raise ValueError('Invalid proxy port')
    return dict(server=f'http://{host}:{port}', username=username, password=password)


def selected_email(args):
    if args.csv:
        with Path(args.csv).open(encoding='utf-8-sig', newline='') as stream:
            rows = csv.DictReader(stream)
            row = next((row for i, row in enumerate(rows, 1) if i == args.row), None)
        if row is None:
            raise ValueError('CSV row does not exist')
        email = (row.get('UID') or row.get('email') or '').strip()
    else:
        email = (args.email or '').strip()
    if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email):
        raise ValueError('Provide a valid email or CSV with UID/email column')
    return email


async def run(args):
    print('Loading browser libraries...', flush=True)
    from playwright.async_api import async_playwright
    from camoucat.async_api import AsyncNewBrowser
    from camoucat.fingerprints import generate_fingerprint

    print('Reading selected email...', flush=True)
    email = selected_email(args)
    config_path = ROOT / 'config.json'
    config = json.loads(config_path.read_text(encoding='utf-8')) if config_path.exists() else {}
    proxy = proxy_config(config.get('proxy'))
    profile = ROOT / 'profile'
    profile.mkdir(exist_ok=True)
    identity = profile / 'fingerprint.json'
    if not identity.exists():
        fingerprint = await asyncio.to_thread(generate_fingerprint, os='windows')
        identity.write_text(json.dumps(fingerprint, indent=2), encoding='utf-8')
    fingerprint = json.loads(identity.read_text(encoding='utf-8'))
    print('Starting Camoucat...', flush=True)
    async with async_playwright() as playwright:
        context = await AsyncNewBrowser(
            playwright, persistent_context=True,
            user_data_dir=str(profile / 'firefox'), headless=False,
            os='windows', fingerprint=fingerprint, proxy=proxy,
            geoip=bool(proxy), locale='en-US', telemetry=False,
            i_know_what_im_doing=True,
        )
        try:
            page = await context.new_page()
            await page.goto('https://echotik.live/register', wait_until='domcontentloaded', timeout=60000)
            await page.locator('#register-email').fill(email)
            print('Email filled. Complete password, CAPTCHA, terms confirmation and OTP in the browser.')
            print('The same browser profile and fingerprint are retained between runs.')
            await asyncio.to_thread(input, 'Press Enter here after finishing to close the browser: ')
        finally:
            await context.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--email')
    source.add_argument('--csv')
    parser.add_argument('--row', type=int, default=1, help='Data row, starting at 1')
    parser.add_argument('--check', action='store_true', help='Validate inputs and installed libraries without network or browser startup')
    args = parser.parse_args()
    if args.row < 1:
        parser.error('--row must be positive')
    try:
        selected_email(args)
        config_path = ROOT / 'config.json'
        config = json.loads(config_path.read_text(encoding='utf-8')) if config_path.exists() else {}
        proxy_config(config.get('proxy'))
        from camoucat.async_api import AsyncNewBrowser
        from camoucat.fingerprints import generate_fingerprint
        if args.check:
            print('OK: selected CSV/email, proxy syntax, Camoucat imports.')
            print('Browser launch, proxy connectivity and signup are not tested by --check.')
            return
        if os.environ.get('CODEX_SANDBOX_NETWORK_DISABLED') == '1':
            print('Cannot start: this execution environment disables network access, including the local connection required by Windows asyncio. No signup was attempted.')
            raise SystemExit(2)
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass
    except Exception as error:
        # Third-party exceptions can include proxy credentials or access tokens.
        print(f'Unable to complete browser session ({type(error).__name__}). Check network, config and browser installation.')
        raise SystemExit(1)


if __name__ == '__main__':
    main()
