import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from contextlib import contextmanager, closing
from pathlib import Path
from unittest.mock import patch
import controller_worker


@contextmanager
def browser_fixture_root():
    directory = Path(tempfile.mkdtemp(prefix='reg-cookie-fixture-')).resolve()
    try:
        yield str(directory)
    finally:
        # Firefox extension filenames exceed MAX_PATH once the profile is
        # archived. Use Windows' long-path prefix for fixture cleanup.
        if directory.parent != Path(tempfile.gettempdir()).resolve() or not directory.name.startswith('reg-cookie-fixture-'):
            raise ValueError('Unexpected browser fixture cleanup path.')
        target = '\\\\?\\' + str(directory) if os.name == 'nt' else str(directory)
        shutil.rmtree(target)


class ProfileTests(unittest.TestCase):
    def test_storage_audit_counts_old_cookies_then_confirms_fresh_directory(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(controller_worker, 'ROOT', Path(folder)):
            profile = controller_worker.profile_for('fixture@example.com')
            browser = profile / 'firefox'
            browser.mkdir()
            with closing(sqlite3.connect(browser / 'cookies.sqlite')) as connection:
                connection.execute('CREATE TABLE moz_cookies (value TEXT)')
                connection.executemany('INSERT INTO moz_cookies VALUES (?)', [('private-1',), ('private-2',)])
                connection.commit()
            before = controller_worker.profile_storage_metadata(profile)
            self.assertEqual(before['cookie_count'], 2)
            self.assertNotIn('private-', str(before))
            controller_worker.archive_identity(profile)
            after = controller_worker.profile_storage_metadata(profile)
            self.assertFalse(after['browser_directory_exists'])
            self.assertEqual(after['cookie_count'], 0)

    def test_native_mode_uses_passthrough_without_any_identity_override(self):
        options = controller_worker.browser_launch_options(Path('fixture'), None, {'server': 'http://fixture:1234'}, 'native')
        self.assertTrue(options['passthrough'])
        for key in ('fingerprint', 'os', 'geoip', 'locale', 'screen', 'config', 'webgl_config', 'canvas_noise'):
            self.assertNotIn(key, options)
        self.assertEqual(options['proxy'], {'server': 'http://fixture:1234'})

    def test_resume_retains_native_mode_and_rejects_identity_switch(self):
        saved = {'signed_up': True, 'fingerprint_mode': 'native'}
        self.assertEqual(controller_worker.select_fingerprint_mode({}, saved), 'native')
        self.assertEqual(controller_worker.select_fingerprint_mode({}, {'signed_up': True}), 'saved')
        with self.assertRaisesRegex(ValueError, 'Resume must keep'):
            controller_worker.select_fingerprint_mode({'fingerprint_mode': 'saved'}, saved)
        self.assertEqual(controller_worker.select_fingerprint_mode({}, {}), 'native')
        self.assertEqual(controller_worker.select_fingerprint_mode({'fingerprint_mode': 'native'}, {}), 'native')
        self.assertEqual(controller_worker.select_fingerprint_mode({'fingerprint_mode': 'saved'}, {}), 'saved')

    @unittest.skipUnless(os.name == 'nt', 'Windows profile lock')
    def test_rotation_does_not_move_a_profile_still_held_by_a_browser(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(controller_worker, 'ROOT', Path(folder)):
            profile = controller_worker.profile_for('fixture@example.com')
            (profile / 'firefox').mkdir()
            with (profile / 'firefox' / 'parent.lock').open('wb'):
                with self.assertRaisesRegex(ValueError, 'still in use or locked'):
                    controller_worker.archive_identity(profile)
            self.assertTrue((profile / 'firefox' / 'parent.lock').exists())

    def test_rotation_archives_browser_with_its_fingerprint_and_preserves_owner(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(controller_worker, 'ROOT', Path(folder)):
            profile = controller_worker.profile_for('a@test.net')
            (profile / 'firefox').mkdir()
            (profile / 'firefox' / 'cookies.sqlite').write_bytes(b'fixture-cookies')
            (profile / 'fingerprint.json').write_text('{"identity":"old"}', encoding='utf-8')
            archive = controller_worker.archive_identity(profile)
            self.assertEqual((archive / 'firefox' / 'cookies.sqlite').read_bytes(), b'fixture-cookies')
            self.assertEqual((archive / 'fingerprint.json').read_text(), '{"identity":"old"}')
            self.assertTrue((profile / 'owner.json').exists())
            self.assertFalse((profile / 'firefox').exists())
            with patch('camoucat.fingerprints.generate_fingerprint', return_value={'identity': 'new'}):
                self.assertEqual(controller_worker.load_fingerprint(profile), {'identity': 'new'})

    def test_rotation_never_resets_signed_verified_or_explicit_resume_sessions(self):
        start = {'rotate_fingerprint': True}
        self.assertTrue(controller_worker.should_rotate_identity(start, {}))
        for saved in ({'signed_up': True}, {'email_verified': True}, {'step': 'onboarding'}, {'api_fetched': True}):
            self.assertFalse(controller_worker.should_rotate_identity(start, saved))
        self.assertFalse(controller_worker.should_rotate_identity({**start, 'resume': True}, {}))
        self.assertFalse(controller_worker.should_rotate_identity({'rotate_fingerprint': False}, {}))

    def test_archive_rejects_paths_outside_project(self):
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as outside:
            with patch.object(controller_worker, 'ROOT', Path(folder)):
                with self.assertRaisesRegex(ValueError, 'inside the project'):
                    controller_worker.archive_identity(Path(outside))

    def test_different_accounts_get_different_profiles_and_fingerprints(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(controller_worker, 'ROOT', Path(folder)):
            first = controller_worker.profile_for('a@test.net')
            second = controller_worker.profile_for('b@test.net')
            self.assertNotEqual(first, second)
            self.assertEqual(controller_worker.profile_for('A@test.net'), first)
            with patch('camoucat.fingerprints.generate_fingerprint', side_effect=[{'identity': 'first'}, {'identity': 'second'}]) as generate:
                a = controller_worker.load_fingerprint(first)
                b = controller_worker.load_fingerprint(second)
                self.assertNotEqual(a, b)
                self.assertEqual(controller_worker.load_fingerprint(first), a)
                self.assertEqual(generate.call_count, 2)

    def test_legacy_profile_is_not_reused_for_another_email(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(controller_worker, 'ROOT', Path(folder)):
            legacy = Path(folder) / 'profile'
            legacy.mkdir()
            (legacy / 'owner.json').write_text('{"email":"a@test.net"}', encoding='utf-8')
            self.assertEqual(controller_worker.profile_for('a@test.net'), legacy)
            self.assertNotEqual(controller_worker.profile_for('b@test.net'), legacy)


class CookieIsolationBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_rotated_persistent_profile_does_not_reuse_cookies_or_local_storage(self):
        from camoucat.async_api import AsyncNewBrowser
        from playwright.async_api import async_playwright

        with browser_fixture_root() as folder, patch.object(controller_worker, 'ROOT', Path(folder)):
            profile = controller_worker.profile_for('fixture@example.com')
            original = controller_worker.load_fingerprint(profile)
            async with async_playwright() as pw:
                context = await AsyncNewBrowser(pw, persistent_context=True,
                                                user_data_dir=str(profile / 'firefox'), fingerprint=original,
                                                headless=True, os='windows', telemetry=False)
                try:
                    await context.route('**/*', lambda route: route.fulfill(status=200,
                                                                         content_type='text/html', body='Fixture'))
                    await context.add_cookies([{'name': 'fixture_old_session', 'value': 'old',
                                               'domain': 'echotik.live', 'path': '/',
                                               'expires': time.time() + 86400, 'secure': True}])
                    page = context.pages[0] if context.pages else await context.new_page()
                    await page.goto('https://echotik.live/register')
                    await page.evaluate("() => localStorage.setItem('fixture_session', 'old')")
                    self.assertTrue(any(c['name'] == 'fixture_old_session' for c in await context.cookies()))
                finally:
                    await context.close()
                archive = controller_worker.archive_identity(profile)
                self.assertTrue((archive / 'firefox' / 'cookies.sqlite').exists())
                fresh = controller_worker.load_fingerprint(profile)
                self.assertNotEqual(original, fresh)
                context = await AsyncNewBrowser(pw, persistent_context=True,
                                                user_data_dir=str(profile / 'firefox'), fingerprint=fresh,
                                                headless=True, os='windows', telemetry=False)
                try:
                    await context.route('**/*', lambda route: route.fulfill(status=200,
                                                                         content_type='text/html', body='Fixture'))
                    self.assertFalse(any(c['name'] == 'fixture_old_session' for c in await context.cookies()))
                    page = context.pages[0] if context.pages else await context.new_page()
                    await page.goto('https://echotik.live/register')
                    self.assertIsNone(await page.evaluate("() => localStorage.getItem('fixture_session')"))
                finally:
                    await context.close()
