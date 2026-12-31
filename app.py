"""Desktop controller for a single, reviewable EchoTik signup session."""
import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from mail_otp import load_account
from register import proxy_config
from local_secret import load_default, save_default

ROOT = Path(__file__).resolve().parent
BG, CARD, INK, MUTED, ACCENT = '#edf2f7', '#ffffff', '#172b4d', '#64748b', '#087f8c'


class RegisterApp:
    def __init__(self, root, args):
        self.root, self.args = root, args
        self.proc = None
        self.events = queue.Queue()
        self.stage = 'idle'
        self.password_ready = False
        self.mail_ok = False
        self.has_otp = False
        self.selected_email = ''
        self.buttons = {}
        self.session_settings = None
        self._last_status = None
        root.title('EchoTik Register')
        root.geometry('1100x900')
        root.minsize(980, 800)
        root.configure(bg=BG)
        root.protocol('WM_DELETE_WINDOW', self.close)
        self.style()
        config = {}
        try:
            config = json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            pass
        default_csv = str(Path.home() / 'Downloads' / 'K61X6b34787682f1b_181.csv')
        self.csv = tk.StringVar(value=args.csv or config.get('csv', default_csv))
        self.row = tk.IntVar(value=args.row)
        self.proxy = tk.StringVar(value=config.get('proxy', ''))
        self.email = tk.StringVar(value='Choose a CSV account')
        self.status = tk.StringVar(value='Ready to start')
        self.detail = tk.StringVar(value='Check your account, then open registration.')
        self.code = tk.StringVar(value='')
        try:
            default_password = load_default()
        except OSError:
            default_password = ''
        self.password = tk.StringVar(value=default_password)
        self.resume = tk.BooleanVar(value=args.resume)
        self.automatic = tk.BooleanVar(value=True)
        self.build()
        self.preview()
        self.refresh_controls()
        self.root.after(150, self.drain)
        if args.autostart:
            self.root.after(500, self.start)

    def style(self):
        style = ttk.Style()
        style.theme_use('clam')
        style.configure('TEntry', padding=8, fieldbackground='white', bordercolor='#d6e0eb')
        style.configure('TSpinbox', padding=8, fieldbackground='white')
        style.configure('TButton', font=('Segoe UI', 10), padding=(14, 10), background='#e6edf5', foreground=INK, borderwidth=0)
        style.map('TButton', background=[('active', '#d6e4ef')])
        style.configure('Accent.TButton', background=ACCENT, foreground='white', font=('Segoe UI Semibold', 10))
        style.map('Accent.TButton', background=[('active', '#066773'), ('disabled', '#b8cbd0')], foreground=[('disabled', '#f4f8fa')])

    def label(self, parent, text, *, size=10, color=INK, bold=False, **kwargs):
        return tk.Label(parent, text=text, bg=parent.cget('bg'), fg=color,
                        font=('Segoe UI Semibold' if bold else 'Segoe UI', size), **kwargs)

    def card(self, parent):
        return tk.Frame(parent, bg=CARD, highlightbackground='#dce4ee', highlightthickness=1)

    def build(self):
        header = tk.Frame(self.root, bg='#14273f', height=91)
        header.pack(fill='x')
        header.pack_propagate(False)
        self.label(header, 'EchoTik', size=24, color='white', bold=True).pack(side='left', padx=(27, 10), pady=17)
        self.label(header, 'REGISTER', size=11, color='#7fdbdf', bold=True).pack(side='left', pady=(20, 12))
        self.label(header, 'Account setup  /  Email verification  /  Result', size=10, color='#b7c7da').pack(side='right', padx=28)

        body = tk.Frame(self.root, bg=BG)
        body.pack(fill='both', expand=True, padx=24, pady=20)
        sidebar = tk.Frame(body, bg=BG, width=190)
        sidebar.pack(side='left', fill='y', padx=(0, 20))
        sidebar.pack_propagate(False)
        self.label(sidebar, 'YOUR SESSION', size=10, color=MUTED, bold=True).pack(anchor='w', pady=(4, 15))
        self.steps = []
        for number, title, subtitle in [('01', 'Account', 'CSV and selected email'), ('02', 'Browser', 'Camoucat and fixed proxy'),
                                        ('03', 'Sign up', 'Submit and finish profile'), ('04', 'Verify email', 'Open the official mail link'),
                                        ('05', 'Result', 'Verify the final state')]:
            tile = tk.Frame(sidebar, bg=BG)
            tile.pack(fill='x', pady=(0, 17))
            number_label = self.label(tile, number, size=12, color=MUTED, bold=True)
            number_label.pack(anchor='w')
            self.label(tile, title, size=12, bold=True).pack(anchor='w', pady=(2, 1))
            self.label(tile, subtitle, size=9, color=MUTED, wraplength=180, justify='left').pack(anchor='w')
            self.steps.append(number_label)
        self.label(sidebar, 'Fingerprint and browser profile\nare kept for the next session.', size=9, color=MUTED, justify='left').pack(side='bottom', anchor='w', pady=10)

        content = tk.Frame(body, bg=BG)
        content.pack(side='left', fill='both', expand=True)
        setup = self.card(content)
        setup.pack(fill='x')
        self.label(setup, 'Selected account', size=14, bold=True).grid(row=0, column=0, columnspan=3, sticky='w', padx=18, pady=(14, 9))
        self.label(setup, 'CSV file', color=MUTED).grid(row=1, column=0, sticky='w', padx=18)
        self.csv_entry = ttk.Entry(setup, textvariable=self.csv)
        self.csv_entry.grid(row=2, column=0, columnspan=2, sticky='ew', padx=(18, 8), pady=(5, 12))
        self.browse_button = ttk.Button(setup, text='Browse', command=self.browse)
        self.browse_button.grid(row=2, column=2, padx=(0, 18), pady=(5, 12))
        rowline = tk.Frame(setup, bg=CARD)
        rowline.grid(row=3, column=0, columnspan=3, sticky='ew', padx=18, pady=(0, 12))
        self.label(rowline, 'Data row', color=MUTED).pack(side='left')
        self.row_entry = ttk.Spinbox(rowline, from_=1, to=100000, width=6, textvariable=self.row, command=self.preview)
        self.row_entry.pack(side='left', padx=(9, 15))
        self.row_entry.bind('<FocusOut>', lambda _: self.preview())
        self.label(rowline, '', color=ACCENT, bold=True, textvariable=self.email).pack(side='left', fill='x', expand=True)
        self.label(setup, 'Proxy  (HOST:PORT:USER:PASS)', color=MUTED).grid(row=4, column=0, columnspan=2, sticky='w', padx=18)
        self.proxy_entry = ttk.Entry(setup, textvariable=self.proxy, show='*')
        self.proxy_entry.grid(row=5, column=0, columnspan=2, sticky='ew', padx=(18, 8), pady=(5, 16))
        self.show_proxy_button = ttk.Button(setup, text='Show / hide', command=self.toggle_proxy)
        self.show_proxy_button.grid(row=5, column=2, padx=(0, 18), pady=(5, 16))
        self.label(setup, 'Signup password (masked; never written to logs)', color=MUTED).grid(row=6, column=0, columnspan=3, sticky='w', padx=18)
        self.password_entry = ttk.Entry(setup, textvariable=self.password, show='*')
        self.password_entry.grid(row=7, column=0, columnspan=2, sticky='ew', padx=(18, 8), pady=(5, 12))
        self.password_button = ttk.Button(setup, text='Apply / save', command=self.apply_password)
        self.password_button.grid(row=7, column=2, padx=(0, 18), pady=(5, 12))
        options = tk.Frame(setup, bg=CARD)
        options.grid(row=8, column=0, columnspan=3, sticky='w', padx=18, pady=(0, 12))
        self.resume_toggle = tk.Checkbutton(options, text='Resume saved account', variable=self.resume, bg=CARD, activebackground=CARD)
        self.resume_toggle.pack(side='left', padx=(0, 13))
        self.auto_toggle = tk.Checkbutton(options, text='Finish profile + verify email automatically', variable=self.automatic, bg=CARD, activebackground=CARD)
        self.auto_toggle.pack(side='left')
        setup.columnconfigure(0, weight=1)
        setup.columnconfigure(1, weight=1)

        progress = self.card(content)
        progress.pack(fill='x', pady=(12, 0))
        self.label(progress, '', size=14, bold=True, textvariable=self.status).pack(anchor='w', padx=18, pady=(14, 5))
        self.label(progress, '', color=MUTED, wraplength=690, justify='left', textvariable=self.detail).pack(anchor='w', padx=18, pady=(0, 12))
        actions = tk.Frame(progress, bg=CARD)
        actions.pack(fill='x', padx=18, pady=(0, 12))
        for key, text, function, accent in [
            ('start', 'Open registration', self.start, True),
            ('mail', 'Check mailbox', lambda: self.send('check_mail'), False),
            ('submit', 'Submit registration', self.submit, False),
            ('stop', 'Close session', self.stop, False),
        ]:
            button = ttk.Button(actions, text=text, command=function, style='Accent.TButton' if accent else 'TButton')
            button.pack(side='left', padx=(0, 7))
            self.buttons[key] = button
        verification = tk.Frame(progress, bg=CARD)
        verification.pack(fill='x', padx=18, pady=(0, 15))
        for key, text, function in [('profile', 'Finish profile', lambda: self.send('finish_profile')),
                                    ('link', 'Verify email', lambda: self.send('verify_email')),
                                    ('capture', 'Capture browser', lambda: self.send('capture')),
                                    ('pause', 'Pause flow', lambda: self.send('pause'))]:
            button = ttk.Button(verification, text=text, command=function)
            button.pack(side='left', padx=(0, 7))
            self.buttons[key] = button

        logbox = self.card(content)
        logbox.pack(fill='both', expand=True, pady=(12, 0))
        self.label(logbox, 'Session activity', size=11, bold=True).pack(anchor='w', padx=16, pady=(10, 7))
        self.log = tk.Text(logbox, height=6, bg='#f7f9fc', fg='#43556b', relief='flat', wrap='word', font=('Segoe UI', 9), padx=12, pady=7, state='disabled')
        self.log.pack(fill='both', expand=True, padx=12, pady=(0, 12))
        self.log_line('Select an account and open the browser. CAPTCHA is completed directly in Camoucat; profile and mail verification can then continue automatically.')

    def log_line(self, text):
        self.log.configure(state='normal')
        self.log.insert('end', datetime.now().strftime('%H:%M:%S') + '  ' + text + '\n')
        self.log.see('end')
        self.log.configure(state='disabled')

    def browse(self):
        filename = filedialog.askopenfilename(filetypes=[('CSV files', '*.csv')], parent=self.root)
        if filename:
            self.csv.set(filename)
            self.preview()

    def toggle_proxy(self):
        self.proxy_entry.configure(show='' if self.proxy_entry.cget('show') else '*')

    def apply_password(self):
        try:
            save_default(self.password.get())
        except (ValueError, OSError) as error:
            messagebox.showerror('Default password', str(error), parent=self.root)
            return
        self.log_line('Default password protected for this Windows user; no plaintext password saved in config.')
        if self.stage == 'form':
            self.send('set_password', password=self.password.get())

    def preview(self):
        try:
            account = load_account(self.csv.get(), self.row.get())
            self.email.set(account.email)
            return account
        except Exception:
            self.email.set('Select a valid CSV account')
            return None

    def start(self):
        if self.proc and self.proc.poll() is None:
            return
        account = self.preview()
        if account is None:
            messagebox.showerror('Account required', 'Choose a CSV file and valid data row.', parent=self.root)
            return
        try:
            proxy_config(self.proxy.get())
        except ValueError as error:
            messagebox.showerror('Proxy configuration', str(error), parent=self.root)
            return
        if os.environ.get('CODEX_SANDBOX_NETWORK_DISABLED') == '1':
            self.log_line('This execution environment disables network access. The browser was not started.')
            return
        self.selected_email = account.email
        self.session_settings = {'action': 'start', 'csv': self.csv.get(), 'row': self.row.get(),
                                 'proxy': self.proxy.get(), 'password': self.password.get(),
                                 'resume': self.resume.get(), 'auto_complete': self.automatic.get(),
                                 'capture_states': self.args.capture}
        (ROOT / 'config.json').write_text(json.dumps({'proxy': self.proxy.get(), 'csv': self.csv.get()}, indent=2), encoding='utf-8')
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        env = dict(os.environ, PYTHONUTF8='1', PYTHONUNBUFFERED='1')
        self.proc = subprocess.Popen([sys.executable, '-u', str(ROOT / 'controller_worker.py')], cwd=ROOT,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True, encoding='utf-8', env=env, creationflags=flags)
        self.stage = 'launching'
        self.mail_ok = self.has_otp = self.password_ready = False
        self.code.set('')
        self.status.set('Opening registration')
        self.detail.set('Starting Camoucat. The same fingerprint and selected proxy are used for this session.')
        self.log_line('Opening the saved EchoTik account.' if self.resume.get() else 'Opening the EchoTik registration form.')
        self.proc.stdin.write(json.dumps(self.session_settings) + '\n')
        self.proc.stdin.flush()
        self.session_settings.pop('password', None)
        threading.Thread(target=self.read_events, args=(self.proc,), daemon=True).start()
        self.refresh_controls()

    def read_events(self, proc):
        try:
            for line in proc.stdout:
                try:
                    event = json.loads(line)
                    if isinstance(event, dict) and 'event' in event:
                        self.events.put(event)
                except ValueError:
                    pass  # Never forward raw third-party output that could expose secrets.
        finally:
            self.events.put({'event': 'process_exit', 'process_id': proc.pid})

    def send(self, action, **data):
        if not self.proc or self.proc.poll() is not None:
            return
        try:
            self.proc.stdin.write(json.dumps({'action': action, **data}) + '\n')
            self.proc.stdin.flush()
        except (OSError, BrokenPipeError):
            self.log_line('Browser controller disconnected.')

    def submit(self):
        if not self.password_ready:
            messagebox.showinfo('Password required', 'Enter a password of at least 8 characters directly in the EchoTik browser.', parent=self.root)
            return
        if messagebox.askyesno('Confirm EchoTik registration',
            f'Submit registration for {self.selected_email} to echotik.live?\n\nClicking Sign Up accepts EchoTik Terms of Service and Privacy Policy. Complete any CAPTCHA directly in the browser.\n\nContinue?', parent=self.root):
            self.send('submit', confirmed=True)

    def stop(self):
        self.send('close')
        self.status.set('Closing browser session')

    def refresh_controls(self):
        active = self.proc is not None and self.proc.poll() is None
        for control in (self.csv_entry, self.row_entry, self.proxy_entry, self.browse_button):
            control.configure(state='disabled' if active else 'normal')
        for control in (self.password_entry, self.password_button):
            control.configure(state='normal' if not active or self.stage == 'form' else 'disabled')
        for control in (self.resume_toggle, self.auto_toggle):
            control.configure(state='disabled' if active else 'normal')
        states = {'start': not active, 'stop': active, 'mail': active and self.stage != 'launching',
                  'submit': active and self.stage == 'form' and self.password_ready,
                  'profile': active and self.stage == 'onboarding',
                  'link': active and self.stage == 'email_link',
                  'capture': active and self.stage != 'launching', 'pause': active}
        for key, button in self.buttons.items():
            button.configure(state='normal' if states[key] else 'disabled')
        current = {'idle': 0, 'launching': 1, 'form': 2, 'captcha': 2, 'onboarding': 2, 'email_link': 3,
                   'otp': 3, 'success': 4, 'existing': 4, 'review': 4}.get(self.stage, 0)
        for i, label in enumerate(self.steps):
            label.configure(fg=ACCENT if i <= current else MUTED)
        runtime = ROOT / 'runtime'
        runtime.mkdir(exist_ok=True)
        status = {'stage': self.stage, 'running': active, 'email': self.selected_email,
                  'mail_ok': self.mail_ok, 'password_ready': self.password_ready, 'has_otp': self.has_otp,
                  'controller_pid': self.proc.pid if active else None}
        if status != self._last_status:
            try:
                temp = runtime / 'ui_status.tmp'
                temp.write_text(json.dumps(status, indent=2), encoding='utf-8')
                temp.replace(runtime / 'ui_status.json')
                self._last_status = status
            except OSError:
                pass  # A status-file reader must not freeze the GUI event loop.

    def drain(self):
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            name = event['event']
            if name == 'ready':
                self.log_line('Saved account opened.' if event.get('mode') == 'resume' else 'Registration browser opened for the selected email.')
                self.root.lift()
                if self.args.autocheck:
                    self.send('check_mail')
                if self.args.capture:
                    self.send('capture')
            elif name == 'state':
                self.stage = event['stage']
                self.password_ready = event.get('password_ready', False)
                titles = {'form': 'Registration form ready', 'captcha': 'Complete the CAPTCHA in the browser',
                          'registered': 'Account created; checking verification',
                          'onboarding': 'Completing the account profile', 'email_link': 'Verifying email by official link',
                          'otp': 'Email verification', 'success': 'Account registration verified',
                          'existing': 'This email is already registered', 'review': 'Review the current browser page'}
                details = {'form': 'Your selected password is filled when configured. Submit registration is available when the form is ready.',
                           'registered': 'A registration message is not yet treated as completed email verification.',
                           'onboarding': 'The observed profile form uses Creator and Other sources / Direct website link.',
                           'email_link': 'Send the verification email, read its fresh official link and open it in this same Camoucat session.',
                           'captcha': 'The session is paused for the visible challenge. Monitoring continues after you finish it.',
                           'otp': 'The tool reads fresh EchoTik mail. Review the code step before sending it.',
                           'success': 'The selected account is on its authenticated dashboard with no unverified-email block.',
                           'existing': 'Existing accounts are not reported as a new successful registration.',
                           'review': 'The page changed. A redirect alone is not counted as successful registration.'}
                old_title = self.status.get()
                self.status.set(titles.get(self.stage, self.stage))
                self.detail.set(details.get(self.stage, ''))
                if old_title != self.status.get():
                    self.log_line(self.status.get())
            elif name == 'mail_ok':
                self.mail_ok = True
                self.log_line('Microsoft mailbox access verified.')
            elif name == 'otp_found':
                self.has_otp = True
                self.code.set(event['code'])
                self.log_line('A fresh EchoTik verification code is ready. Choose Fill code.')
            elif name == 'otp_filled':
                self.log_line('Verification code filled. Check the browser or choose Confirm verification.')
            elif name == 'success':
                self.log_line('Account and email verification confirmed; result saved without passwords or tokens.')
            elif name == 'profile_completed':
                self.log_line('Profile submitted. Waiting for the email-verification step.')
            elif name == 'verification_link_opened':
                self.log_line(event['message'])
            elif name in ('submitted', 'verification_submitted'):
                self.log_line('Request sent. Waiting for the actual response and page state.')
            elif name == 'captured':
                self.log_line('Browser view captured for the requested visual review.')
            elif name in ('error', 'mail_wait', 'stage'):
                self.log_line(event.get('message', 'Operation needs review.'))
            elif name in ('closed', 'process_exit'):
                if name == 'process_exit' and self.proc and event['process_id'] != self.proc.pid:
                    continue
                if self.stage != 'success':
                    self.stage = 'idle'
                    self.status.set('Session closed')
                    self.detail.set('Settings and fingerprint are retained. No success is assumed.')
                self.log_line('Browser session closed.')
        self.refresh_controls()
        self.root.after(250, self.drain)

    def close(self):
        if self.proc and self.proc.poll() is None:
            if not messagebox.askyesno('Close controller', 'Close this controller and its browser session?', parent=self.root):
                return
            self.send('close')
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--csv')
    parser.add_argument('--row', type=int, default=1)
    parser.add_argument('--autostart', action='store_true')
    parser.add_argument('--autocheck', action='store_true')
    parser.add_argument('--capture', action='store_true')
    parser.add_argument('--resume', action='store_true')
    args = parser.parse_args()
    root = tk.Tk()
    RegisterApp(root, args)
    root.mainloop()


if __name__ == '__main__':
    from queue_app import main as queue_main
    queue_main()
