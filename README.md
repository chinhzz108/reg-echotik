# EchoTik registration assistant

## Current tool

Double-click `RUN.cmd` to open the multi-profile queue. `Start queue` fills the account and automatically clicks Sign Up once by default. `Auto CAPTCHA (ZIP)` uses the offline slider engine from the supplied `auto_captcha_tiktok.zip`, connected to supported Tencent puzzle iframes through Playwright. It supports separate puzzle images and CSS sprites; image-selection, text, and other challenge types are not implemented by this adapter. See `GUIDE.md` for usage and validation.

New registrations use the browser's native identity (`passthrough=True`), with no generated fingerprint, OS, CPU/GPU, locale or timezone overrides. Each account still has separate cookies and browser storage. A controlled check of row 35 with the same proxy changed signup from `10017` with the injected identity to `code: 0` in native mode; the account subsequently completed email verification. This is one confirmed successful account, not a guarantee for every registration. See [the proxy and native checks](runtime/supplied-proxy-test-results.md).

`Fresh unsigned session + proxy` is enabled by default. A new launch of an unsigned account archives its entire Firefox directory and any previous fingerprint before starting with empty cookies and local storage. On retries, the pool selection advances and prefers a different host. Signed/verified accounts and explicit resume sessions retain their saved identity mode, cookies and proxy reference, including after pool reordering. Older signed accounts keep their saved generated fingerprint. Disable the fresh-session option (or use `--keep-unsigned-identity`) to retain an incomplete native session. Switching an unsigned account between saved and native identity requires one archive/reset. No proxy or identity changes occur inside an active registration attempt.

The worker waits for the initial page load and inspects the DOM in the isolated world. Camoucat launch warnings are forwarded to the queue log. An abnormal response before CAPTCHA permits exactly one extra Sign Up click; after any observed CAPTCHA or CAPTCHA API acceptance, further signup clicks stop. HTTP 429 never retries. A rejection saves runtime metadata, timestamps, request IDs when returned, and redacted request shapes to `runtime/<profile>/browser-diagnostics.json`. Browser launches remain spaced by 30 seconds, with sessions sharing a proxy host serialized. A solver failure or signup block pauses new launches and retains the current browser.

A previous check of row 30 showed that rotating generated fingerprints alone did not resolve `10017`; [that evidence](runtime/identity-rotation-validation.md) is retained separately from the later successful native test.

## Verified live flow (2026-12-30)

CSV row 1 was registered in Camoucat using the configured proxy. The site required a CAPTCHA, an onboarding form, and a verification link delivered by email. It did not request a numeric email OTP in this observed run. The newest official verification link was opened in the same Camoucat session. The authenticated dashboard loaded with the selected account greeting, live data, and no unverified-email access block.

`mail_verify.py` supports this email-link variant. It selects a recent matching EchoTik email and validates HTTPS, the official hostname and the recipient before returning the link. The queue integrates onboarding, repeated mail polling, same-profile link opening and dashboard verification. The ZIP adapter has now solved live Tencent puzzles: recorded verification responses include `errorCode: "0"`, and EchoTik's CAPTCHA endpoint returned `code: 0` on instrumented runs. A live batch of rows 21–30 nevertheless confirmed zero completed registrations; signup returned business code `10017` on captured failures. See `ABNORMAL_DIAGNOSIS_PLAN.md` for evidence and the next investigation steps. The numeric-OTP helper is a fallback, not the observed email-link flow.

## Outlook verification mail

`mail_otp.py` reads the selected CSV account using Microsoft OAuth and Microsoft Graph. It does not send mailbox tokens to Shopvia1s or EchoTik. Tokens remain in memory; the source CSV is not modified. Only headers of recent mail and bodies of matching EchoTik messages are requested.

Offline validation: `python mail_otp.py --csv "path.csv" --row 1 --check`.

Mailbox connectivity check: `python mail_otp.py --csv "path.csv" --row 1 --check-mail`.

After requesting an OTP in the browser, use its request time to avoid old codes: `python mail_otp.py --csv "path.csv" --row 1 --since "2026-12-30T04:00:00Z" --wait 120`. Replace the example timestamp with the actual request time. This command displays the matching code in the terminal, so do not share its output publicly.

The helper needs an existing Microsoft Graph mail grant. If Microsoft requires sign-in, additional consent, or the token only permits another mail protocol, it stops with an error. Live mailbox access and successful account/email verification for CSV row 1 were confirmed on 2026-12-30. A numeric OTP was not required in that live run. The remaining single-session notes below describe the legacy CLI; use `GUIDE.md` for the queue.

CLI cũ (`register.py`) cho một phiên đăng ký: chạy Camoucat có giao diện, dùng một proxy cố định và lưu fingerprint Windows cùng profile để sử dụng lại. CLI cũ không tích hợp bộ giải CAPTCHA; giao diện hàng đợi dùng `Auto CAPTCHA (ZIP)` như mô tả ở đầu tài liệu.

## Chạy

1. Dùng môi trường Python đã cài Camoucat và Playwright trong dự án `Cào dữ liệu`.
2. Sao chép `config.example.json` thành `config.json`, điền một proxy theo dạng `HOST:PORT:USER:PASS`. Để `proxy` là chuỗi rỗng nếu chạy mạng trực tiếp.
3. Chạy `python register.py --csv "đường-dẫn-file.csv" --row 1`, hoặc `python register.py --email "email-cua-ban@example.com"`.
4. Tool nhập email; bạn nhập mật khẩu, xử lý CAPTCHA, xem và xác nhận điều khoản, nhập OTP trực tiếp trong trình duyệt. Nhấn Enter trong terminal sau khi hoàn tất để đóng phiên.

`--row` là số thứ tự dòng dữ liệu, không tính tiêu đề. CSV hỗ trợ cột `UID` hoặc `email`. Tool không đọc hay gửi refresh token trong cột `Tài khoản`. API Shopvia1s được cung cấp chỉ mô tả mua hàng, tài khoản, sản phẩm và đơn hàng nên chưa tích hợp lấy OTP qua API đó.

Thêm `--check` để kiểm tra CSV, cú pháp proxy và thư viện mà không mở trình duyệt. Nếu môi trường thực thi tắt mạng, tool báo lỗi ngay và thoát mã 2, tránh treo trong bước khởi tạo asyncio của Windows. Kiểm tra này không xác nhận proxy còn hoạt động hay đăng ký thành công.

Thư mục `profile` chứa phiên đăng nhập; `config.json` chứa thông tin proxy. Giữ riêng các dữ liệu này. Tool chưa xác nhận tự động kết quả đăng ký; kiểm tra thông báo thành công trên trang.
