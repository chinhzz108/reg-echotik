# User-provided slider engine

`slider_solver.js` is copied without modification from `src/content/slider_solver.js`
inside the user's `auto_captcha_tiktok.zip`. The archive and member SHA-256 hashes
are recorded in `provenance.json`. `captcha_solver.py` validates the member hash
before using it.

Only this pure image-matching module is loaded. The Chrome Manifest V3 extension,
background service worker, page hooks, remote solver clients, debugger permission,
and broad host permissions are not loaded. The Playwright adapter handles supported
Tencent puzzle iframe DOM and input, while the original module calculates the gap.

Local synthetic tests verify separate images, alpha-preserving CSS sprite cropping,
confidence handling, cancellation, and actual drag completion in Camoucat. They do
not establish compatibility with every Tencent widget or live verification success.
