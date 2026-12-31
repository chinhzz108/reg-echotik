"""Use the user's ZIP slider engine through Playwright, without a Chrome extension.

Only visible Tencent puzzle sliders are supported. The original image-matching
engine is kept byte-for-byte in vendor/auto_captcha_tiktok/slider_solver.js.
"""
import asyncio
import base64
import hashlib
import io
import json
import math
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image

ROOT = Path(__file__).resolve().parent
BACKGROUND = '#slideBg, .tc-bg-img, .tcaptcha-bg-img, .tencent-captcha-dy__verify-bg-img'
PIECE = '#slideBlock, .tc-fg-img, .tc-fg-item, .tcaptcha-jigsaw, .tencent-captcha-dy__fg-item'
HANDLE = '#tcaptcha_drag_thumb, #tcaptcha_drag_button, .tc-drag-thumb, .tcaptcha-drag-thumb, .tcaptcha-drag-button, .tencent-captcha-dy__slider-block'
FRAME_WORDS = ('captcha', 'turing', 'cap_union')

ELEMENT_VISIBLE = r'''el => {
 const r = el.getBoundingClientRect();
 if (r.width < 4 || r.height < 4 || r.right < 4 || r.bottom < 4 ||
     r.left > innerWidth - 4 || r.top > innerHeight - 4) return false;
 for (let node=el; node; node=node.parentElement) {
   const s=getComputedStyle(node);
   if (s.display==='none' || s.visibility==='hidden' || Number(s.opacity)<=0.05) return false;
 }
 return true;
}'''

IMAGE_INFO = r'''el => {
 const style = getComputedStyle(el), r = el.getBoundingClientRect();
 const image = el instanceof HTMLImageElement;
 let pixels = null;
 if (image && el.complete && el.naturalWidth) {
   try {
     const c = document.createElement('canvas');
     c.width = el.naturalWidth; c.height = el.naturalHeight;
     c.getContext('2d').drawImage(el, 0, 0);
     pixels = c.toDataURL('image/png');
   } catch (_) {}
 }
 const match = style.backgroundImage.match(/^url\(["']?(.*?)["']?\)$/);
 return {image, pixels, url:image ? (el.currentSrc || el.src) : (match ? match[1] : ''),
   width:r.width, height:r.height, size:style.backgroundSize,
   position:style.backgroundPosition, opacity:Number(style.opacity)};
}'''


class CaptchaError(ValueError):
    pass


def load_engine():
    directory = ROOT / 'vendor' / 'auto_captcha_tiktok'
    source = (directory / 'slider_solver.js').read_bytes()
    record = json.loads((directory / 'provenance.json').read_text(encoding='utf-8-sig'))
    if hashlib.sha256(source).hexdigest() != record['source_sha256']:
        raise CaptchaError('ZIP slider engine checksum mismatch.')
    # The CommonJS branch captures exports locally; no extension globals/hooks.
    return ('options => { const module = {exports:{}};\n' + source.decode('utf-8') +
            '\noptions.bg.data = Uint8ClampedArray.from(options.bg.data);'
            'options.piece.data = Uint8ClampedArray.from(options.piece.data);'
            'return module.exports.solve(options); }')


def _length(value, reference, default):
    try:
        if value.endswith('%'):
            return reference * float(value[:-1]) / 100
        return float(value.removesuffix('px'))
    except ValueError:
        return default


def render_image(raw, info):
    """Render a CSS image/sprite at its displayed size, preserving piece alpha."""
    image = Image.open(io.BytesIO(raw))
    if image.width * image.height > 6_000_000:
        raise CaptchaError('Challenge image exceeds the pixel limit.')
    image = image.convert('RGBA')
    width, height = round(info['width']), round(info['height'])
    if not 4 <= width <= 1200 or not 4 <= height <= 800:
        raise CaptchaError('Unsupported challenge image dimensions.')
    if info['image']:
        return image.resize((width, height), Image.Resampling.BILINEAR)
    parts = info['size'].split()
    if parts and parts[0] in ('cover', 'contain'):
        scale = (max if parts[0] == 'cover' else min)(width / image.width, height / image.height)
        sw, sh = image.width * scale, image.height * scale
    else:
        sw = _length(parts[0], width, image.width) if parts else image.width
        sh = _length(parts[1], height, image.height) if len(parts) > 1 else image.height * sw / image.width
        if parts and parts[0] == 'auto' and len(parts) > 1 and parts[1] != 'auto':
            sw = image.width * sh / image.height
        elif len(parts) > 1 and parts[1] == 'auto':
            sh = image.height * sw / image.width
    if not 1 <= sw <= 6000 or not 1 <= sh <= 6000 or sw * sh > 6_000_000:
        raise CaptchaError('Unsupported challenge sprite dimensions.')
    image = image.resize((round(sw), round(sh)), Image.Resampling.BILINEAR)
    pos = info['position'].split()
    aliases = {'left': '0%', 'top': '0%', 'center': '50%', 'right': '100%', 'bottom': '100%'}
    px = aliases.get(pos[0], pos[0]) if pos else '0%'
    py = aliases.get(pos[1], pos[1]) if len(pos) > 1 else '50%'
    x = _length(px, width - image.width, 0)
    y = _length(py, height - image.height, 0)
    return image.crop((-round(x), -round(y), -round(x) + width, -round(y) + height))


def _pixels(image):
    return {'width': image.width, 'height': image.height, 'data': list(image.tobytes())}


class ZipCaptchaSolver:
    def __init__(self, flow, notify=lambda *a, **k: None, max_attempts=2, min_confidence=0.12):
        self.flow, self.page, self.notify = flow, flow.page, notify
        self.max_attempts = max(1, min(int(max_attempts), 3))
        self.min_confidence = min_confidence
        self.engine = load_engine()

    async def _visible(self, frame, selector):
        locators = frame.locator(selector)
        for number in range(min(await locators.count(), 12)):
            locator = locators.nth(number)
            if await locator.is_visible() and await locator.evaluate(ELEMENT_VISIBLE):
                box = await locator.bounding_box()
                if box and box['width'] >= 4 and box['height'] >= 4:
                    yield locator, box

    async def _widget(self):
        for frame in self.page.frames:
            is_main = frame == self.page.main_frame
            if not is_main and not any(word in frame.url.lower() for word in FRAME_WORDS):
                continue
            try:
                if is_main:
                    if not await self.flow.challenge_visible():
                        continue
                elif not await self.flow.frame_visible(frame):
                    continue
                async for background, bg_box in self._visible(frame, BACKGROUND):
                    async for piece, piece_box in self._visible(frame, PIECE):
                        if not (piece_box['width'] < bg_box['width'] * 0.6 and
                                bg_box['y'] - 4 <= piece_box['y'] < bg_box['y'] + bg_box['height']):
                            continue
                        async for handle, handle_box in self._visible(frame, HANDLE):
                            return frame, background, bg_box, piece, piece_box, handle, handle_box
            except Exception:
                # A provider may replace its iframe while loading a new challenge.
                continue
        return None

    async def _image(self, locator, frame, cache):
        info = await locator.evaluate(IMAGE_INFO)
        source = info['pixels'] or info['url']
        if not source:
            raise CaptchaError('Tencent widget does not expose a supported puzzle image.')
        if source.startswith('data:image/'):
            if len(source) > 12_000_000:
                raise CaptchaError('Challenge image exceeds the byte limit.')
            raw = base64.b64decode(source.split(',', 1)[1], validate=True)
        else:
            parsed = urlparse(source)
            host = parsed.hostname or ''
            same_host = host == urlparse(frame.url).hostname
            provider_host = any(host == domain or host.endswith('.' + domain)
                                for domain in ('qq.com', 'qcloud.com', 'gtimg.com', 'tencent.com'))
            if parsed.scheme != 'https' or not (same_host or provider_host):
                raise CaptchaError('Unsupported challenge image host.')
            if source not in cache:
                response = await self.page.context.request.get(source, timeout=12000)
                try:
                    if not response.ok:
                        raise CaptchaError(f'Challenge image returned HTTP {response.status}.')
                    raw = await response.body()
                    if len(raw) > 8_000_000:
                        raise CaptchaError('Challenge image exceeds the byte limit.')
                    cache[source] = raw
                finally:
                    await response.dispose()
            raw = cache[source]
        return render_image(raw, info)

    async def _read(self, widget):
        frame, background, bg_box, piece, piece_box, handle, handle_box = widget
        cache = {}
        bg_image = await self._image(background, frame, cache)
        piece_image = await self._image(piece, frame, cache)
        signature = hashlib.sha256(bg_image.tobytes() + piece_image.tobytes()).hexdigest()
        return bg_image, piece_image, signature

    async def solve(self):
        # Limit the whole step as well as its retries; pause/close can cancel it.
        async with asyncio.timeout(75):
            return await self._solve()

    async def _solve(self):
        seen = set()
        for attempt in range(1, self.max_attempts + 1):
            deadline = asyncio.get_running_loop().time() + 20
            widget = None
            while asyncio.get_running_loop().time() < deadline:
                widget = await self._widget()
                if widget:
                    break
                if not await self.flow.challenge_visible():
                    if attempt == 1:
                        return {'status': 'not_ready', 'attempts': 0}
                    return {'status': 'challenge_closed', 'attempts': attempt - 1}
                await asyncio.sleep(0.4)
            if not widget:
                raise CaptchaError('Unsupported CAPTCHA: the ZIP adapter supports Tencent puzzle sliders only.')
            bg_image, piece_image, signature = await self._read(widget)
            if signature in seen:
                raise CaptchaError('Tencent has not accepted this challenge; duplicate drags were stopped.')
            seen.add(signature)
            frame, _, bg_box, piece, piece_box, handle, handle_box = widget
            self.notify('captcha_progress', attempt=attempt,
                        message=f'ZIP slider engine: analyzing Tencent puzzle ({attempt}/{self.max_attempts}).')
            answer = await frame.evaluate(self.engine, {
                'bg': _pixels(bg_image), 'piece': _pixels(piece_image),
                'yHint': piece_box['y'] - bg_box['y'], 'yRange': 6,
                'xMin': max(0, piece_box['x'] - bg_box['x'] + piece_box['width'] * 0.5),
            })
            if not answer or not all(math.isfinite(answer.get(key, float('nan'))) for key in ('x', 'confidence')):
                raise CaptchaError('ZIP slider engine could not locate a puzzle gap.')
            if answer['confidence'] < self.min_confidence:
                raise CaptchaError(f"ZIP slider confidence too low ({answer['confidence']:.3f}).")
            distance = answer['x'] - (piece_box['x'] - bg_box['x'])
            if not 2 <= distance <= bg_box['width'] - piece_box['width'] + 4:
                raise CaptchaError('ZIP slider produced an out-of-bounds drag distance.')
            # Recheck geometry after image loading; never drag a replaced widget.
            current_box = await handle.bounding_box()
            if not current_box or any(abs(current_box[key] - handle_box[key]) > 2 for key in ('x', 'y')):
                raise CaptchaError('Challenge moved during analysis; drag was cancelled.')
            start_x = handle_box['x'] + handle_box['width'] / 2
            start_y = handle_box['y'] + handle_box['height'] / 2
            self.notify('captcha_progress', attempt=attempt,
                        message=f"ZIP slider engine: dragging puzzle (confidence={answer['confidence']:.3f}).")
            await self.page.mouse.move(start_x, start_y)
            await self.page.mouse.down()
            try:
                # Measure the UI's actual piece/handle ratio rather than assume
                # identical travel ranges for different Tencent layouts.
                probe_distance = min(12, distance * 0.1)
                await self.page.mouse.move(start_x + probe_distance, start_y)
                await asyncio.sleep(0.15)
                moved_piece = await piece.bounding_box()
                ratio = (moved_piece['x'] - piece_box['x']) / probe_distance if moved_piece else 0
                if not 0.25 <= ratio <= 4:
                    raise CaptchaError('The puzzle did not track its drag handle as expected.')
                handle_distance = distance / ratio
                for step in range(1, 26):
                    position = probe_distance + (handle_distance - probe_distance) * step / 25
                    await self.page.mouse.move(start_x + position, start_y)
                    await asyncio.sleep(0.025)
            finally:
                await self.page.mouse.up()
            deadline = asyncio.get_running_loop().time() + 8
            while asyncio.get_running_loop().time() < deadline:
                if not await self.flow.challenge_visible():
                    # App verification is checked by EchoTikFlow, not inferred here.
                    return {'status': 'challenge_closed', 'attempts': attempt}
                await asyncio.sleep(0.4)
        raise CaptchaError('Tencent challenge remained visible after the bounded ZIP solver attempts.')
