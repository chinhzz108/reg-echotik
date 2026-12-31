# EchoTik Profile Queue

Double-click `RUN.cmd`. The Python environment already installed in the neighboring crawler project is used; no executable build is required.

## Run accounts

1. Choose the CSV and its data-row range. Row numbers start at 1, excluding the header.
2. Choose 1-10 parallel profiles and a `Start gap (s)` (default 30 seconds). Each email has an independent browser directory. New registrations use the actual machine/browser identity, without injected fingerprints. `Fresh unsigned session + proxy` is enabled by default: a new launch of an unsigned account archives the old Firefox directory and any old fingerprint under `profiles/<account>/identity-history`, then starts with empty cookies and local storage. The legacy `profile` directory follows the same archive rule when unsigned. Uncheck this option to retain an incomplete native challenge/session. Switching unsigned identity modes resets once. Signed/verified accounts and `Force resume` keep their saved identity mode; older signed accounts keep their original generated fingerprint.
3. Set the masked signup password. `Save default` protects it with Windows user-scoped DPAPI. The default previously specified by the user has been saved this way.
4. `Proxy pool` accepts one `HOST:PORT:USER:PASS` per line. Unsigned retries rotate the selection when identity rotation is enabled, preferring a different host. The selected proxy stays fixed throughout a live session. Signed/verified sessions use their saved opaque proxy reference even if the pool is reordered; restore a removed entry before resuming. Proxy credentials remain in the protected pool. Profiles using the same host/IP, including different ports, wait for each other. Direct sessions are serialized. Different configured hosts do not prove different upstream exit IPs; one host cannot provide host rotation.
5. Click `Start queue`. Verified accounts are skipped by default. Automatic Sign Up is enabled: each worker fills the account and clicks Sign Up once when the form is ready, accepting the signup terms shown by EchoTik. No per-account popup or extra submit click is needed. Disable the automatic checkbox (or use `--manual-signup`) to leave submission to `Sign Up selected`.
6. Leave `Auto CAPTCHA (ZIP)` checked to run the offline engine from the supplied archive on supported Tencent puzzle sliders. The adapter reads the iframe's background and piece images, calls the original ZIP engine, and drags through Playwright. It does not load the Chrome extension or use a paid solver API. Image-selection/text challenges are unsupported. A low-confidence result, unsupported widget, or rejected bounded attempt stops the solver and pauses new launches with an explicit error; the browser remains open. It does not silently switch to manual solving.
7. The worker selects preset onboarding options (Creator when available, never Other), closes blocking promotions/tours using their dismiss controls, requests a verification email, polls that account's Outlook mailbox, and opens the fresh official link in the same browser context. Popup handling runs before actions and retries a blocked click after dismissing a newly appeared popup.
8. Only the matching authenticated dashboard without an unverified-email block is marked successful. The completed profile is then closed, its data retained, and the next queued account started when a slot is free.

`Show browser`, `Retry verify mail`, `Capture selected`, and `Stop selected` act on the selected row. `Pause queue` pauses automatic steps and new launches; existing browsers stay open. `Start queue` resumes paused workers.

The queue does not apply a 90-second watchdog to CAPTCHA. The ZIP solver has its own 75-second step budget and at most two attempts on different puzzle images. Repeated drags on an unchanged challenge stop. An `abnormal` response permits one extra Sign Up click only before CAPTCHA has been observed or accepted. After CAPTCHA, rejection immediately saves diagnostics and pauses automatic submission; HTTP 429 never retries. The browser stays open in the GUI. Nested iframe visibility checks include every ancestor, so a hidden preloader does not count as a visible challenge. Camoucat launch warnings remain visible; regular DOM inspection uses the isolated world.

Mail is checked every 3 seconds by default, for up to 180 seconds. The interval and wait are configurable. An expired access token is refreshed once; Microsoft throttling and temporary server errors cause a bounded wait. The tool does not repeatedly resend verification emails during polling. A timeout or error is not reported as success.

## Resume and results

Use `Resume saved accounts instead of creating` to inspect existing sessions. Disable `Skip verified accounts` when deliberately testing a previously verified account.

`results.jsonl` stores email, verification status, timestamp and evidence, without passwords or mailbox tokens. Per-profile screenshots and queue state are under `runtime`. Rejections also save browser/runtime metadata, script-error types, CAPTCHA acceptance, signup code, response timing and available request IDs. The fingerprint proof itself, tickets and password values are not collected in this diagnostic report. These files and the archived browser sessions stay on your machine.

The bounded runner uses the same rotation rules and stops the batch on a signup rejection. For one controlled check without requesting an API trial:

```text
python run_batch_test.py --first-row 30 --count 1 --no-auto-api --report runtime/identity-rotation-live-check.json
```

The earlier generated-fingerprint checks still returned `10017`. A later native check on row 35, using the same email/proxy as its failed generated run, returned signup `code: 0` and completed email verification. See `runtime/supplied-proxy-test-results.md`. Native identity is now the default for unsigned registrations; `--fingerprint-mode saved` remains available to reproduce the older mode. Resumes keep the mode already saved for the account.

## Validation

The dedicated parallel runner supports a bounded 50-account check with ten worker slots. It selects unused CSV rows, keeps proxies fixed within a session, reads existing API keys, and exports exactly `user_id` and `api_username` as text. Accounts without a provisioned API key retain an empty username with an explicit status in `report.json`.

On a `signup_blocked` event, the parallel runner stops launching queued accounts and records `stopped_signup_rejection`. HTTP 429 records `stopped_rate_limit`. Already registered sessions are paused and retained; active unsigned workers are closed. Queued rows stay unattempted. Signup code `10017` also prevents another submit within that worker, even when no CAPTCHA event was captured. These stop rules do not resolve or bypass the server rejection.

```text
python run_parallel_batch.py --first-row 36 --count 50 --parallel 10 --gap 5 --output outputs/batch50-native-20261230
python run_parallel_batch.py --resume --parallel 10 --gap 5 --output outputs/batch50-native-20261230
```

Resume uses the original report's rows, proxies and cookies; signed accounts continue from their saved step. The report reader uses atomic JSON snapshots without taking the checkpoint writer lock. Windows writers use bounded nonblocking lock retries, including waits longer than the ten-second built-in Windows retry limit. Temporary export/report I/O failures defer reporting instead of terminating the entire batch.

Registered sessions are kept open on follow-up errors and retried twice in the same browser. A received verification link can be opened without waiting for a Send Email button; only when no recent matching link is found does the worker request a new mail. At the follow-up time budget, incomplete registered browsers are paused and retained for review. A batch controller disconnect also pauses and retains its browsers. The recovery supervisor can run independently with logs under `runtime`, so chat interruptions do not terminate it. Signup rejections remain explicit failures; no signup retry is added after accepted CAPTCHA or 429.

Every worker now saves `runtime/<account>/profile-start.json` plus a history file with the number of cookies and storage-origin directories before any reset and before browser launch. It logs counts, never cookie values. New registration directories can be confirmed empty before launch; verified/resume sessions deliberately retain their login cookies. A native session uses this machine's actual identity, not a different fake device per account.

To read existing keys from verified accounts missing API credentials, retaining their original cookies, mode and proxy:

```text
python run_parallel_batch.py --verified-api-only --parallel 3 --gap 10 --output outputs/verified-api-audit-20261230
```

The API audit records HTTP status, application code, list length and whether an activation control is displayed. It never claims a free trial. An empty key list is reported as `not_provisioned`; signup and email verification are separate from API-key provisioning.

An empty API list no longer produces a success/close event. The worker pauses on the loaded API page and the supervisor retains that browser for review, recording `api_unavailable` and its process ID. Such a row does not count as a completed API retrieval. A captured page and the API response metadata distinguish an unloaded page from a rendered `No data` state.

The ID JSON contains raw strings; XLSX cells use explicit text types and text number formats. CSV uses Excel text expressions for these two identifiers. Floats are rejected as identifiers rather than silently exporting rounded values. The scheduler is checked with 50 local worker processes reaching exactly ten concurrent workers, and a separate Windows test holds the state lock for twelve seconds before releasing it.

- Live account creation and verification were observed for CSV row 1, using the same Camoucat session throughout.
- The revised controller reopened that verified account, matched its dashboard greeting and confirmed mailbox access.
- Unit tests cover automatic signup scheduling, prevention of repeated submissions, OTP parsing, signed-link filtering, verification states, queue slots, proxy-host exclusion, watchdog retention and profile/fingerprint isolation.
- A Camoucat integration test uses locally fulfilled fixture pages for signup, preloaded/hidden challenge iframes, a visible synthetic challenge, onboarding, delayed email arrival, token refresh and verification. It makes no remote account and is distinct from a new live signup test.
- The ZIP adapter is tested in Camoucat with synthetic Tencent-style iframes and inline widgets for both separate images and CSS sprites, using the unmodified archived engine. Live runs also recorded Tencent `errorCode: "0"` and EchoTik CAPTCHA API `code: 0`; subsequent signup can still fail with EchoTik `10017`. The rows 21–30 batch confirmed zero completed registrations. It included adapter fixes between accounts and is not a uniform CAPTCHA accuracy benchmark. See `ABNORMAL_DIAGNOSIS_PLAN.md`.

Run checks with the installed Python environment:

```text
python -m unittest test_auto_steps test_mail_otp test_flow_state test_mail_verify test_queue_model test_queue_app test_profiles.ProfileTests test_account_store test_captcha_solver.CaptchaUnitTests test_signup_rejection.SignupRejectionTests
python -m unittest test_browser_flow test_profiles.CookieIsolationBrowserTests test_signup_rejection.SignupRejectionBrowserTests test_captcha_solver.CaptchaBrowserTests -v
```

`app.py` launches `queue_app.py`; each account runs `controller_worker.py` and `browser_flow.py`. The original `register.py` and `flow_worker.py` remain legacy single-session helpers. Default passwords and proxy pools are protected for the current Windows user; profiles retain login sessions. The source CSV is never modified.
