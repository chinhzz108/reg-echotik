"""Local-only validation: synthetic puzzles, no live registration or paid API."""
import asyncio
import base64
import hashlib
import io
import json
import random
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlparse

from PIL import Image, ImageDraw

from browser_flow import EchoTikFlow
from captcha_solver import CaptchaError, ZipCaptchaSolver, load_engine, render_image
from flow_state import AutoSteps
from mail_otp import MailAccount


def png_bytes(image):
    output = io.BytesIO()
    image.save(output, format='PNG')
    return output.getvalue()


def data_url(image):
    return 'data:image/png;base64,' + base64.b64encode(png_bytes(image)).decode()


def puzzle_images():
    rng = random.Random(5837)
    bg = Image.new('RGBA', (300, 160))
    bg.putdata([(rng.randrange(50, 240), rng.randrange(50, 240), rng.randrange(50, 240), 255)
                for _ in range(bg.width * bg.height)])
    target, top, size = 190, 55, 48
    piece = bg.crop((target, top, target + size, top + size))
    mask = Image.new('L', (size, size))
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle((4, 8, 43, 43), radius=4, fill=255)
    draw.ellipse((16, 0, 31, 15), fill=255)
    draw.ellipse((0, 18, 13, 31), fill=0)
    piece.putalpha(mask)
    dark = piece.copy()
    rgba = piece.tobytes()
    dark.putdata([(round(rgba[i] * 0.35), round(rgba[i+1] * 0.35),
                   round(rgba[i+2] * 0.35), rgba[i+3]) for i in range(0, len(rgba), 4)])
    bg.alpha_composite(dark, (target, top))
    return bg, piece, target, top


class CaptchaUnitTests(unittest.IsolatedAsyncioTestCase):
    def test_vendored_engine_matches_zip_provenance(self):
        directory = Path(__file__).parent / 'vendor' / 'auto_captcha_tiktok'
        record = json.loads((directory / 'provenance.json').read_text(encoding='utf-8-sig'))
        self.assertEqual(hashlib.sha256((directory / 'slider_solver.js').read_bytes()).hexdigest(),
                         record['source_sha256'])
        self.assertIn('module.exports.solve', load_engine())

    def test_css_sprite_crop_preserves_transparent_piece(self):
        bg, piece, _, _ = puzzle_images()
        atlas = Image.new('RGBA', (348, 160))
        atlas.paste(bg, (0, 0))
        atlas.paste(piece, (300, 0))
        rendered = render_image(png_bytes(atlas), {
            'image': False, 'width': 48, 'height': 48,
            'size': '348px 160px', 'position': '-300px 0px',
        })
        self.assertEqual(rendered.tobytes(), piece.tobytes())

    def fake_solver(self):
        mouse = SimpleNamespace(move=AsyncMock(), down=AsyncMock(), up=AsyncMock())
        page = SimpleNamespace(mouse=mouse)
        flow = SimpleNamespace(page=page, challenge_visible=AsyncMock(return_value=True))
        solver = ZipCaptchaSolver(flow)
        box = {'x': 0, 'y': 0, 'width': 300, 'height': 160}
        piece_box = {'x': 10, 'y': 55, 'width': 48, 'height': 48}
        handle_box = {'x': 0, 'y': 180, 'width': 40, 'height': 30}
        frame = SimpleNamespace(evaluate=AsyncMock())
        handle = SimpleNamespace(bounding_box=AsyncMock(return_value=handle_box))
        solver._widget = AsyncMock(return_value=(frame, Mock(), box, Mock(), piece_box, handle, handle_box))
        solver._read = AsyncMock(return_value=(*puzzle_images()[:2], 'fixture-signature'))
        return solver, frame, mouse

    async def test_low_confidence_does_not_drag_or_submit(self):
        solver, frame, mouse = self.fake_solver()
        frame.evaluate.return_value = {'x': 190, 'confidence': 0.01}
        with self.assertRaisesRegex(CaptchaError, 'confidence too low'):
            await solver.solve()
        mouse.down.assert_not_awaited()

    async def test_cancel_during_drag_releases_mouse(self):
        solver, frame, mouse = self.fake_solver()
        frame.evaluate.return_value = {'x': 190, 'confidence': 0.8}
        mouse.move.side_effect = [None, asyncio.CancelledError()]
        with self.assertRaises(asyncio.CancelledError):
            await solver.solve()
        mouse.down.assert_awaited_once()
        mouse.up.assert_awaited_once()

    async def test_unrelated_image_host_is_not_fetched(self):
        solver, _, _ = self.fake_solver()
        locator = SimpleNamespace(evaluate=AsyncMock(return_value={
            'pixels': None, 'url': 'https://unrelated.example/image.png',
        }))
        with self.assertRaisesRegex(CaptchaError, 'image host'):
            await solver._image(locator, SimpleNamespace(url='https://captcha.qq.com/fixture'), {})

    async def test_non_json_429_response_stops_signup_requests(self):
        page = SimpleNamespace(on=Mock())
        flow = EchoTikFlow(page, MailAccount('fixture@example.com', 'fake', 'fake'))
        response = SimpleNamespace(url='https://echotik.live/api/v1/auth/register',
                                   status=429, headers={'content-type': 'text/html'}, json=AsyncMock())
        await flow._on_response(response)
        self.assertIn('HTTP 429', flow.signup_abnormal)
        response.json.assert_not_awaited()
        self.assertIsNone(AutoSteps().next_action({'stage': 'signup_abnormal', 'password_ready': True,
                                                 'abnormal_error': flow.signup_abnormal}, submitted=True))

    async def test_live_signup_endpoint_captures_application_rejection(self):
        flow = EchoTikFlow(SimpleNamespace(on=Mock()), MailAccount('fixture@example.com', 'fake', 'fake'))
        response = SimpleNamespace(url='https://echotik.live/api/v1/users/signup', status=200,
                                   headers={'content-type': 'application/json'},
                                   request=SimpleNamespace(resource_type='xhr'),
                                   json=AsyncMock(return_value={'code': 1003, 'msg': 'Registration abnormal'}))
        await flow._on_response(response)
        self.assertEqual(flow.signup_response['code'], 1003)
        self.assertIn('abnormal', flow.signup_abnormal)

    async def test_provider_success_code_is_recorded_without_ticket(self):
        flow = EchoTikFlow(SimpleNamespace(on=Mock()), MailAccount('fixture@example.com', 'fake', 'fake'))
        response = SimpleNamespace(url='https://turing.captcha.qcloud.com/cap_union_new_verify', status=200,
                                   headers={'content-type': 'application/json'},
                                   request=SimpleNamespace(resource_type='xhr'),
                                   text=AsyncMock(return_value=json.dumps({'errorCode': '0', 'ticket': 'private-fixture'})))
        await flow._on_response(response)
        self.assertEqual(flow.network_events[-1]['result'], {'errorCode': '0'})
        self.assertNotIn('private-fixture', json.dumps(flow.network_events))

    async def test_echotik_captcha_api_records_success_without_credentials(self):
        flow = EchoTikFlow(SimpleNamespace(on=Mock()), MailAccount('fixture@example.com', 'fake', 'fake'))
        response = SimpleNamespace(url='https://echotik.live/api/v1/tools/captcha', status=200,
                                   headers={'content-type': 'application/json'},
                                   request=SimpleNamespace(resource_type='xhr', method='POST', post_data_json={
                                       'ticket': 'private-fixture-ticket', 'rand_str': 'private-random', 'email': 'fixture@example.com'}),
                                   json=AsyncMock(return_value={'code': 0, 'msg': 'ok', 'data': []}))
        await flow._on_response(response)
        record = flow.captcha_api_responses[-1]
        self.assertEqual(record['code'], 0)
        self.assertTrue(record['request_fields']['ticket']['nonempty'])
        self.assertNotIn('private-fixture-ticket', json.dumps(record))
        self.assertNotIn('private-random', json.dumps(record))


class CaptchaBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_original_zip_engine_solves_img_and_css_sprite_iframes(self):
        from camoucat.async_api import AsyncNewBrowser
        from playwright.async_api import async_playwright
        bg, piece, target, top = puzzle_images()
        atlas = Image.new('RGBA', (348, 160))
        atlas.paste(bg, (0, 0))
        atlas.paste(piece, (300, 0))
        mode = {'value': 'img'}
        requests = []

        async def route(request):
            path = urlparse(request.request.url).path
            requests.append(path)
            if path == '/challenge':
                html = '<iframe src="/captcha-fixture" style="width:340px;height:250px;margin-left:90px;margin-top:40px"></iframe>'
            elif path == '/preload':
                html = ('<div style="opacity:0"><iframe src="/captcha-parent" width="400" height="300"></iframe></div>'
                        '<div id="tCaptchaDyContent" style="position:absolute;top:-1000000px;width:340px;height:250px">Slide to complete the puzzle</div>')
            elif path == '/captcha-parent':
                html = '<iframe src="/captcha-fixture" width="340" height="250"></iframe>'
            elif path == '/captcha-fixture':
                if mode['value'] == 'img':
                    images = f'<img id="slideBg" src="{data_url(bg)}"><img id="slideBlock" src="{data_url(piece)}">'
                else:
                    url = data_url(atlas)
                    images = (f'<div id="slideBg" style="background-image:url({url});background-size:348px 160px"></div>'
                              f'<div id="slideBlock" style="background-image:url({url});background-size:348px 160px;background-position:-300px 0px"></div>')
                html = f'''<style>
                 body {{margin:0}} #slideBg {{position:absolute;left:10px;top:10px;width:300px;height:160px}}
                 #slideBlock {{position:absolute;left:20px;top:{top+10}px;width:48px;height:48px}}
                 #tcaptcha_drag_thumb {{position:absolute;left:10px;top:185px;width:40px;height:30px;background:blue}}
                </style>{images}<div id="tcaptcha_drag_thumb"></div><script>
                 let start=null;
                 const piece=document.getElementById('slideBlock');
                 document.getElementById('tcaptcha_drag_thumb').addEventListener('mousedown',e=>start=e.clientX);
                 document.addEventListener('mousemove', e=>{{if(start!==null)piece.style.left=(20+e.clientX-start)+'px'}});
                 document.addEventListener('mouseup', e=>{{
                   if(start!==null && Math.abs(parseFloat(piece.style.left)-{target+10})<=3)
                     parent.location.href='/onboarding';
                   start=null;
                 }});
                </script>'''
                html = '<div id="tCaptchaDyContent" style="position:relative;width:340px;height:250px">' + html + '</div>'
                if mode['value'] == 'inline':
                    for element_id, class_name in (
                        ('slideBg', 'tencent-captcha-dy__verify-bg-img'),
                        ('slideBlock', 'tencent-captcha-dy__fg-item'),
                        ('tcaptcha_drag_thumb', 'tencent-captcha-dy__slider-block'),
                    ):
                        html = html.replace(f'id="{element_id}"', f'class="{class_name}"')
                        html = html.replace(f'#{element_id}', f'.{class_name}')
                        html = html.replace(f"document.getElementById('{element_id}')", f"document.querySelector('.{class_name}')")
            elif path == '/onboarding':
                html = '<input id="name_input" value="fixture"><input id="email_input" value="fixture@example.com"><select id="role_input"><option>Creator</option></select>'
            else:
                html = ''
            await request.fulfill(status=200, content_type='text/html', body=html)

        async with async_playwright() as pw:
            browser = await AsyncNewBrowser(pw, headless=True, os='windows', telemetry=False)
            try:
                page = await browser.new_page()
                await page.route('**/*', route)
                flow = EchoTikFlow(page, MailAccount('fixture@example.com', 'fake', 'fake'))
                await page.goto('https://echotik.live/preload', wait_until='load')
                self.assertFalse(await flow.challenge_visible(), 'Hidden ancestor iframe must hide nested challenges.')
                self.assertNotEqual((await flow.inspect())['stage'], 'captcha', 'Offscreen challenge text is only a preloader.')
                self.assertIsNone(await ZipCaptchaSolver(flow)._widget())
                for kind in ('img', 'sprite', 'inline'):
                    with self.subTest(kind=kind):
                        mode['value'] = kind
                        destination = 'captcha-fixture' if kind == 'inline' else 'challenge'
                        await page.goto(f'https://echotik.live/{destination}', wait_until='load')
                        self.assertEqual((await flow.inspect())['stage'], 'captcha')
                        self.assertEqual(AutoSteps().next_action({'stage': 'captcha'}), 'solve_captcha')
                        events = []
                        solver = ZipCaptchaSolver(flow, lambda event, **data: events.append((event, data)))
                        result = await solver.solve()
                        self.assertEqual(result['status'], 'challenge_closed')
                        await page.locator('#role_input').wait_for()
                        self.assertEqual((await flow.inspect())['stage'], 'onboarding')
                        self.assertTrue(any('dragging' in data['message'] for _, data in events))
                self.assertFalse(any('/api/' in path for path in requests))
            finally:
                await browser.close()


if __name__ == '__main__':
    unittest.main()
