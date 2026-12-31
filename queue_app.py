"""Multi-profile EchoTik controller with full CSV preview, step checkpoints, fingerprint/proxy rotation, live diagnosis, auto-close on error/stuck & API extraction."""
import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import account_store
from local_secret import load_default, save_default, transform
from queue_model import available_slots, pick_proxy, plan_tasks, proxy_available, read_csv_emails
from register import proxy_config

ROOT = Path(__file__).resolve().parent
POOL = ROOT / 'private' / 'proxies.dpapi'

# Automatic per-stage timeouts (seconds) so a broken proxy or stuck page closes and moves on.
STAGE_TIMEOUTS = {
    'launching': 120,
    'submitted': 45,
    'review': 40,
    'api_claiming': 65,
    'login_submitted': 45,
}


def load_pool():
    if POOL.exists():
        return json.loads(transform(POOL.read_bytes(), decrypt=True).decode())
    try:
        config = json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))
        return [config['proxy']] if config.get('proxy') else []
    except (OSError, ValueError):
        return []


def load_saved_csv():
    try:
        config = json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))
        if config.get('csv') and Path(config['csv']).exists():
            return config['csv']
    except (OSError, ValueError):
        pass
    return str(Path.home() / 'Downloads' / 'K61X6b34787682f1b_181.csv')


class QueueApp:
    def __init__(self, root, args):
        self.root, self.args = root, args
        self.all_rows = []
        self.tasks = []
        self.events = queue.Queue()
        self.running = False
        self.last_status = None
        self.session_settings = {}
        self.next_launch_at = 0.0
        root.title('EchoTik Register - Profile Queue & API Extractor')
        root.geometry('1420x890')
        root.minsize(1180, 740)
        root.configure(bg='#edf2f7')
        root.protocol('WM_DELETE_WINDOW', self.close)
        style = ttk.Style()
        style.theme_use('clam')
        style.configure('TButton', font=('Segoe UI', 9), padding=(10, 7))
        style.configure('Accent.TButton', font=('Segoe UI Semibold', 9), padding=(12, 7), background='#087f8c', foreground='white')
        style.map('Accent.TButton', background=[('active', '#066773')])
        style.configure('TEntry', padding=6)
        style.configure('Treeview', rowheight=28, font=('Segoe UI', 9))
        style.configure('Treeview.Heading', font=('Segoe UI Semibold', 9))

        initial_csv = args.csv or load_saved_csv()
        self.csv = tk.StringVar(value=initial_csv)
        self.first = tk.IntVar(value=args.row)
        self.last = tk.IntVar(value=args.end_row or args.row)
        self.limit = tk.IntVar(value=args.parallel)
        self.interval, self.timeout = tk.IntVar(value=3), tk.IntVar(value=150)
        self.resume = tk.BooleanVar(value=args.resume)
        self.skip = tk.BooleanVar(value=not args.resume)
        self.auto_submit = tk.BooleanVar(value=not args.manual_signup)
        self.auto_api = tk.BooleanVar(value=True)
        self.auto_captcha = tk.BooleanVar(value=True)
        self.launch_gap = tk.IntVar(value=30)
        self.auto_skip_stuck = tk.BooleanVar(value=True)
        self.rotate_fp = tk.BooleanVar(value=not getattr(args, 'keep_unsigned_identity', False))
        try:
            self.proxies = load_pool()
            password = load_default()
        except OSError:
            self.proxies, password = [], ''
        self.password = tk.StringVar(value=password)
        self.summary = tk.StringVar(value='Import a CSV file to view all accounts and saved progress.')
        self.csv_count_label = tk.StringVar(value='0 accounts')
        self.pool_label = tk.StringVar(value=f'{len(self.proxies)} proxies configured')
        self.build()
        if Path(initial_csv).exists():
            self.load_csv_preview(reset_range=(args.end_row is None))
        root.after(200, self.tick)
        if args.autostart:
            root.after(500, self.start)

    def build(self):
        header = tk.Frame(self.root, bg='#14273f', height=72)
        header.pack(fill='x')
        header.pack_propagate(False)
        tk.Label(header, text='EchoTik  /  ACCOUNT QUEUE + API', bg='#14273f', fg='white', font=('Segoe UI Semibold', 20)).pack(side='left', padx=22)
        tk.Label(header, text='ZIP Auto CAPTCHA  /  Saved Sessions  /  Live Diagnosis', bg='#14273f', fg='#a9dce2', font=('Segoe UI', 10)).pack(side='right', padx=22)

        setup = tk.Frame(self.root, bg='white', padx=16, pady=12)
        setup.pack(fill='x', padx=18, pady=(12, 8))
        tk.Label(setup, text='CSV file', bg='white').grid(row=0, column=0, sticky='w')
        ttk.Entry(setup, textvariable=self.csv).grid(row=0, column=1, columnspan=5, sticky='ew', padx=8)
        ttk.Button(setup, text='Import CSV', command=self.browse, style='Accent.TButton').grid(row=0, column=6, padx=4)
        ttk.Button(setup, text='Reload', command=lambda: self.load_csv_preview(reset_range=False)).grid(row=0, column=7, padx=4)
        tk.Label(setup, textvariable=self.csv_count_label, bg='white', fg='#087f8c', font=('Segoe UI Semibold', 9)).grid(row=0, column=8, sticky='w', padx=(6, 0))

        fields = [('From row', self.first), ('To row', self.last), ('Parallel profiles', self.limit), ('Start gap (s)', self.launch_gap), ('Mail interval (s)', self.interval), ('Mail wait (s)', self.timeout)]
        line = tk.Frame(setup, bg='white')
        line.grid(row=1, column=0, columnspan=9, sticky='ew', pady=(10, 8))
        for label, variable in fields:
            tk.Label(line, text=label, bg='white').pack(side='left', padx=(0, 5))
            ttk.Entry(line, textvariable=variable, width=6).pack(side='left', padx=(0, 15))

        tk.Label(setup, text='Account password', bg='white').grid(row=2, column=0, sticky='w')
        ttk.Entry(setup, textvariable=self.password, show='*').grid(row=2, column=1, columnspan=3, sticky='ew', padx=8)
        ttk.Button(setup, text='Save default', command=self.save_password).grid(row=2, column=4, padx=4)
        ttk.Button(setup, text='Proxy pool', command=self.edit_proxies).grid(row=2, column=5, padx=4)
        tk.Label(setup, textvariable=self.pool_label, bg='white', fg='#64748b').grid(row=2, column=6, columnspan=3, sticky='w', padx=(6, 0))

        options = tk.Frame(setup, bg='white')
        options.grid(row=3, column=0, columnspan=9, sticky='w', pady=(8, 0))
        tk.Checkbutton(options, text='Skip completed (Verified + API)', variable=self.skip, bg='white').pack(side='left')
        tk.Checkbutton(options, text='Auto Sign Up & Login', variable=self.auto_submit, bg='white').pack(side='left', padx=10)
        tk.Checkbutton(options, text='Auto fetch API key', variable=self.auto_api, bg='white').pack(side='left', padx=10)
        tk.Checkbutton(options, text='Auto CAPTCHA (ZIP)', variable=self.auto_captcha, bg='white').pack(side='left', padx=10)
        tk.Checkbutton(options, text='Auto-close error/stuck & next', variable=self.auto_skip_stuck, bg='white').pack(side='left', padx=10)
        tk.Checkbutton(options, text='Fresh unsigned session + proxy', variable=self.rotate_fp, bg='white').pack(side='left', padx=10)
        tk.Checkbutton(options, text='Force resume (/board)', variable=self.resume, bg='white').pack(side='left', padx=10)
        setup.columnconfigure(1, weight=1)
        setup.columnconfigure(3, weight=1)

        actions = tk.Frame(self.root, bg='#edf2f7')
        actions.pack(fill='x', padx=18, pady=(0, 8))
        buttons = [
            ('Start queue', self.start, True),
            ('Retry failed', self.retry_failed, False),
            ('Run selected', self.run_selected, False),
            ('Pause queue', self.pause, False),
            ('Show browser', lambda: self.send_selected('focus'), False),
            ('Retry login', lambda: self.send_selected('login'), False),
            ('Retry verify mail', lambda: self.send_selected('verify_email'), False),
            ('Fetch API', lambda: self.send_selected('fetch_api'), False),
            ('Copy API', self.copy_selected_api, False),
            ('Export API CSV', self.export_api_csv, False),
            ('Stop selected', lambda: self.send_selected('close'), False),
        ]
        for label, command, accent in buttons:
            ttk.Button(actions, text=label, command=command, style='Accent.TButton' if accent else 'TButton').pack(side='left', padx=(0, 6))

        tk.Label(self.root, textvariable=self.summary, bg='#edf2f7', fg='#087f8c', font=('Segoe UI Semibold', 10), anchor='w').pack(fill='x', padx=20, pady=(0, 7))

        holder = tk.Frame(self.root, bg='white')
        holder.pack(fill='both', expand=True, padx=18)
        cols = ('row', 'email', 'step', 'state', 'api', 'fp', 'proxy', 'mail', 'note')
        self.tree = ttk.Treeview(holder, columns=cols, show='headings', selectmode='browse')
        headers = [
            ('row', 'Row', 42),
            ('email', 'Account', 225),
            ('step', 'Saved Step', 165),
            ('state', 'Live State', 110),
            ('api', 'API Key', 165),
            ('fp', 'FP ID', 95),
            ('proxy', 'Proxy', 135),
            ('mail', 'Mail', 42),
            ('note', 'Live Diagnosis / Error', 260),
        ]
        for key, title, width in headers:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=38, stretch=key in ('email', 'note'))
        self.tree.pack(side='left', fill='both', expand=True)
        scrollbar = ttk.Scrollbar(holder, orient='vertical', command=self.tree.yview)
        scrollbar.pack(side='right', fill='y')
        self.tree.configure(yscrollcommand=scrollbar.set)

        self.tree.tag_configure('success', foreground='#087f52')
        self.tree.tag_configure('email_verified', foreground='#0b6bcb')
        self.tree.tag_configure('captcha', foreground='#a56b00')
        self.tree.tag_configure('captcha_solving', foreground='#a56b00')
        self.tree.tag_configure('captcha_failed', foreground='#b42318')
        self.tree.tag_configure('signup_abnormal', foreground='#b42318')
        self.tree.tag_configure('login', foreground='#8a5300')
        self.tree.tag_configure('login_required', foreground='#8a5300')
        self.tree.tag_configure('existing', foreground='#8a5300')
        self.tree.tag_configure('email_link', foreground='#8a5300')
        self.tree.tag_configure('api_claiming', foreground='#0b6bcb')
        self.tree.tag_configure('skipped', foreground='#64748b')
        self.tree.tag_configure('needs_review', foreground='#b42318')
        self.tree.tag_configure('login_failed', foreground='#b42318')
        self.tree.tag_configure('error', foreground='#b42318')

        self.log = tk.Text(self.root, height=7, font=('Segoe UI', 9), bg='#f7f9fc', fg='#43556b', relief='flat', state='disabled', padx=10, pady=7)
        self.log.pack(fill='x', padx=18, pady=(8, 12))
        self.log_line('Auto CAPTCHA uses the slider engine from your ZIP. Sessions are retained; a solver failure or signup block pauses new launches. Profiles sharing a proxy host run one at a time.')

    def log_line(self, message):
        line = datetime.now().strftime('%Y-%m-%d %H:%M:%S') + '  ' + message + '\n'
        try:
            directory = ROOT / 'runtime'
            directory.mkdir(exist_ok=True)
            with (directory / 'queue.events.log').open('a', encoding='utf-8') as stream:
                stream.write(line)
        except OSError:
            pass
        self.log.configure(state='normal')
        self.log.insert('end', line)
        self.log.see('end')
        self.log.configure(state='disabled')

    def _save_csv_config(self, path):
        cfg_path = ROOT / 'config.json'
        config = {}
        try:
            if cfg_path.exists():
                config = json.loads(cfg_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            config = {}
        config['csv'] = path
        try:
            cfg_path.write_text(json.dumps(config, indent=2), encoding='utf-8')
        except OSError:
            pass

    def browse(self):
        path = filedialog.askopenfilename(filetypes=[('CSV files', '*.csv'), ('All files', '*.*')], parent=self.root)
        if path:
            self.csv.set(path)
            self._save_csv_config(path)
            self.load_csv_preview(reset_range=True)

    def load_csv_preview(self, reset_range=True):
        if any(task.process and task.process.poll() is None for task in self.tasks):
            messagebox.showinfo('Queue active', 'Stop active profiles before reloading the CSV.', parent=self.root)
            return
        path = self.csv.get().strip()
        if not path or not Path(path).exists():
            messagebox.showerror('CSV file', 'Selected CSV file does not exist.', parent=self.root)
            return
        try:
            rows = read_csv_emails(path)
            if not rows:
                raise ValueError('No account rows found in this CSV.')
            self.all_rows = rows
            if reset_range:
                self.first.set(1)
                self.last.set(len(rows))
            else:
                if self.last.get() < 1 or self.last.get() > len(rows):
                    self.last.set(len(rows))
                if self.first.get() < 1 or self.first.get() > self.last.get():
                    self.first.set(1)
            states = account_store.load_all_states(root=ROOT)
            self.tasks = plan_tasks(rows, 1, len(rows), self.proxies, skip_verified=self.skip.get(), states=states)
            for task in self.tasks:
                if task.state != 'skipped':
                    if task.saved_status == 'success':
                        task.state = 'success'
                    elif task.saved_status == 'email_verified':
                        task.state = 'email_verified'
                    elif task.saved_status == 'needs_review':
                        task.state = 'needs_review'
                    else:
                        task.state = 'ready'
        except (ValueError, OSError) as error:
            messagebox.showerror('CSV import', str(error), parent=self.root)
            return
        self.csv_count_label.set(f'{len(self.tasks)} accounts')
        self.tree.delete(*self.tree.get_children())
        for task in self.tasks:
            self.tree.insert('', 'end', iid=str(task.row), values=self.values(task), tags=(self.row_tag(task),))
        self.refresh_summary()
        self.log_line(f'Loaded {len(self.tasks)} accounts from CSV (rows 1..{len(rows)}).')

    def save_password(self):
        try:
            save_default(self.password.get())
            self.log_line('Default password saved with Windows user protection.')
        except (ValueError, OSError) as error:
            messagebox.showerror('Password', str(error), parent=self.root)

    def edit_proxies(self):
        dialog = tk.Toplevel(self.root)
        dialog.title('Proxy pool - one HOST:PORT:USER:PASS per line')
        dialog.geometry('690x430')
        editor = tk.Text(dialog, wrap='none')
        editor.pack(fill='both', expand=True, padx=12, pady=12)
        editor.insert('1.0', '\n'.join(self.proxies))

        def save():
            try:
                values = [line.strip().rstrip('\\') for line in editor.get('1.0', 'end').splitlines() if line.strip()]
                for value in values:
                    proxy_config(value)
                POOL.parent.mkdir(exist_ok=True)
                POOL.write_bytes(transform(json.dumps(values).encode()))
                self.proxies = values
                self.pool_label.set(f'{len(values)} proxies configured')
                dialog.destroy()
                if self.all_rows and not any(t.process and t.process.poll() is None for t in self.tasks):
                    self.load_csv_preview(reset_range=False)
            except (ValueError, OSError) as error:
                messagebox.showerror('Proxy pool', str(error), parent=dialog)

        ttk.Button(dialog, text='Save protected pool', command=save).pack(pady=(0, 12))

    def _validate_session_settings(self):
        limit, interval, timeout = self.limit.get(), self.interval.get(), self.timeout.get()
        if not 1 <= limit <= 10 or not 2 <= interval <= 15 or not 30 <= timeout <= 600:
            raise ValueError('Use 1-10 parallel profiles, 2-15 seconds between mail checks, and 30-600 seconds mail wait.')
        launch_gap = self.launch_gap.get()
        if not 5 <= launch_gap <= 3600:
            raise ValueError('Use 5-3600 seconds between browser launches.')
        if self.auto_submit.get() and len(self.password.get()) < 8:
            raise ValueError('Enter an account password of at least 8 characters before starting.')
        for proxy in self.proxies:
            proxy_config(proxy)
        return {
            'csv': self.csv.get(),
            'password': self.password.get(),
            'resume': self.resume.get(),
            'auto_submit': self.auto_submit.get() and not self.resume.get(),
            'auto_api': self.auto_api.get(),
            'auto_captcha': self.auto_captcha.get(),
            'launch_gap': launch_gap,
            'rotate_fingerprint': self.rotate_fp.get(),
            'mail_interval': interval,
            'mail_timeout': timeout,
            'limit': limit,
        }

    def start(self):
        if any(task.process and task.process.poll() is None for task in self.tasks):
            self.running = True
            for task in self.tasks:
                self.send(task, 'resume', auto_submit=self.auto_submit.get(), auto_captcha=self.auto_captcha.get())
            self.log_line('Continuing the current queue.')
            return
        try:
            settings = self._validate_session_settings()
            rows = read_csv_emails(self.csv.get())
            self.all_rows = rows
            start_row, end_row = self.first.get(), self.last.get()
            if not 1 <= start_row <= end_row <= len(rows):
                raise ValueError(f'Choose a valid row range between 1 and {len(rows)}.')
            states = account_store.load_all_states(root=ROOT)
            all_tasks = plan_tasks(rows, 1, len(rows), self.proxies, skip_verified=self.skip.get(), states=states)
            queued_count = 0
            for task in all_tasks:
                in_range = start_row <= task.row <= end_row
                if not in_range:
                    if task.state != 'skipped':
                        task.state = task.saved_status if task.saved_status in ('success', 'email_verified', 'needs_review') else 'ready'
                elif task.state != 'skipped':
                    task.state = 'queued'
                    queued_count += 1
            self.tasks = all_tasks
            self.session_settings = settings
        except (ValueError, OSError, tk.TclError) as error:
            messagebox.showerror('Queue configuration', str(error), parent=self.root)
            return
        self.csv_count_label.set(f'{len(self.tasks)} accounts')
        self.tree.delete(*self.tree.get_children())
        for task in self.tasks:
            self.tree.insert('', 'end', iid=str(task.row), values=self.values(task), tags=(self.row_tag(task),))
        self.running = True
        self.log_line(f'Queue started for rows {start_row}..{end_row}: {queued_count} queued (of {len(self.tasks)} total), up to {settings["limit"]} parallel profiles.')

    def retry_failed(self):
        if any(task.process and task.process.poll() is None for task in self.tasks):
            messagebox.showinfo('Queue active', 'Wait for active profiles to finish or pause/stop them before starting Retry failed.', parent=self.root)
            return
        try:
            settings = self._validate_session_settings()
            rows = read_csv_emails(self.csv.get())
            self.all_rows = rows
            start_row, end_row = self.first.get(), self.last.get()
            if not 1 <= start_row <= end_row <= len(rows):
                raise ValueError(f'Choose a valid row range between 1 and {len(rows)}.')
            states = account_store.load_all_states(root=ROOT)
            all_tasks = plan_tasks(rows, 1, len(rows), self.proxies, skip_verified=True, states=states)
            queued_count = 0
            for task in all_tasks:
                in_range = start_row <= task.row <= end_row
                is_incomplete = task.saved_status in ('needs_review', 'in_progress', 'email_verified', 'failed')
                if in_range and task.state != 'skipped' and is_incomplete:
                    task.state = 'queued'
                    queued_count += 1
                elif task.state != 'skipped':
                    task.state = task.saved_status if task.saved_status in ('success', 'email_verified', 'needs_review') else 'ready'
            if queued_count == 0:
                messagebox.showinfo('Retry failed', f'No failed or incomplete accounts found in rows {start_row}..{end_row}.', parent=self.root)
                return
            self.tasks = all_tasks
            self.session_settings = settings
        except (ValueError, OSError, tk.TclError) as error:
            messagebox.showerror('Retry failed', str(error), parent=self.root)
            return
        self.tree.delete(*self.tree.get_children())
        for task in self.tasks:
            self.tree.insert('', 'end', iid=str(task.row), values=self.values(task), tags=(self.row_tag(task),))
        self.running = True
        self.log_line(f'Retrying {queued_count} incomplete/failed accounts in rows {start_row}..{end_row}.')

    def run_selected(self):
        task = self.selected()
        if not task:
            messagebox.showinfo('Select an account', 'Select a row in the table first.', parent=self.root)
            return
        if task.process and task.process.poll() is None:
            self.send(task, 'focus')
            return
        try:
            self.session_settings = self._validate_session_settings()
        except (ValueError, OSError, tk.TclError) as error:
            messagebox.showerror('Queue configuration', str(error), parent=self.root)
            return
        task.state = 'queued'
        self.tree.item(str(task.row), values=self.values(task), tags=(self.row_tag(task),))
        try:
            launched = self.launch(task)
            self.tree.item(str(task.row), values=self.values(task), tags=(self.row_tag(task),))
            if launched:
                self.log_line(f'Row {task.row} ({task.email}) started manually.')
            else:
                self.log_line(f'Row {task.row}: proxy host is already in use; waiting for the active profile to close.')
        except (OSError, ValueError) as error:
            task.state = 'needs_review'
            self.log_line(f'Row {task.row}: {error}')

    def _set_task_state(self, task, new_state):
        if task.state != new_state:
            task.state = new_state
            task.stage_since = time.monotonic()

    def _close_task(self, task, reason=''):
        if reason:
            task.last_error = reason
            task.diagnosis = reason
            account_store.update_account(task.email, row=task.row, status='needs_review', diagnosis=reason, last_error=reason, root=ROOT)
            self.log_line(f'Row {task.row}: {reason} -> closing profile to move to next account.')
        if task.process and task.process.poll() is None:
            if not task.close_sent_at:
                task.close_sent_at = time.monotonic()
            self.send(task, 'close')

    def launch(self, task):
        saved = account_store.get_account_state(task.email, root=ROOT) or {}
        task.signed_up = task.signed_up or account_store.should_open_resume(saved)
        task.attempts = int(saved.get('attempts', task.attempts) or 0)
        task.proxy_key = saved.get('proxy_key', task.proxy_key)
        rotate = bool(self.session_settings.get('rotate_fingerprint')) and not self.session_settings.get('resume')
        task.proxy = pick_proxy(self.proxies, task.row, attempts=task.attempts, signed_up=task.signed_up,
                                rotate=rotate, saved_key=task.proxy_key)
        if not proxy_available(task, self.tasks):
            return False
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        task.process = subprocess.Popen(
            [sys.executable, '-u', str(ROOT / 'controller_worker.py')],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding='utf-8',
            env=dict(os.environ, PYTHONUTF8='1', PYTHONUNBUFFERED='1'),
            creationflags=flags,
        )
        settings = {key: value for key, value in self.session_settings.items() if key not in ('limit', 'launch_gap')}
        settings.update(action='start', row=task.row, proxy=task.proxy, auto_complete=True, capture_states=self.args.capture)
        task.process.stdin.write(json.dumps(settings) + '\n')
        task.process.stdin.flush()
        if rotate and not task.signed_up:
            self.log_line(f'Row {task.row}: starting a fresh browser session; previous session is archived. '
                          f'Proxy: {proxy_config(task.proxy)["server"] if task.proxy else "Direct"}.')
            if len({p.split(':', 1)[0].casefold() for p in self.proxies}) < 2:
                self.log_line('Proxy pool has fewer than two hosts; a different exit IP cannot be selected from this pool.')
        task.close_sent_at = 0.0
        task.mail_attempts = 0
        task.mail_last_at = 0.0
        self._set_task_state(task, 'launching')
        self.next_launch_at = time.monotonic() + self.session_settings.get('launch_gap', 30)
        threading.Thread(target=self.read, args=(task,), daemon=True).start()
        return True

    def read(self, task):
        try:
            for line in task.process.stdout:
                try:
                    data = json.loads(line)
                    if isinstance(data, dict) and 'event' in data:
                        self.events.put((task.row, data))
                except ValueError:
                    pass
        finally:
            self.events.put((task.row, {'event': 'exit'}))

    def send(self, task, action, **data):
        if task.process and task.process.poll() is None:
            try:
                task.process.stdin.write(json.dumps({'action': action, **data}) + '\n')
                task.process.stdin.flush()
            except (OSError, BrokenPipeError):
                self.log_line(f'Row {task.row}: controller disconnected.')

    def selected(self):
        selection = self.tree.selection()
        return next((task for task in self.tasks if selection and str(task.row) == selection[0]), None)

    def send_selected(self, action):
        task = self.selected()
        if task:
            self.send(task, action)

    def copy_selected_api(self):
        task = self.selected()
        if not task:
            messagebox.showinfo('Copy API', 'Select an account row first.', parent=self.root)
            return
        rec = account_store.get_account_state(task.email, root=ROOT)
        if not rec or not rec.get('api_fetched'):
            messagebox.showinfo('Copy API', f'No API key saved yet for {task.email}.', parent=self.root)
            return
        text = f"email={rec['email']}\nusername={rec.get('api_username', '')}\npassword={rec.get('api_password', '')}\ntoken={rec.get('api_token', '')}\nremaining={rec.get('api_remaining', 0)}"
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.log_line(f'Copied API credentials for row {task.row} ({task.email}) to clipboard.')

    def export_api_csv(self):
        count = account_store.export_api_files(root=ROOT)
        csv_path = ROOT / 'api_keys.csv'
        xlsx_path = ROOT / 'api_keys.xlsx'
        self.log_line(f'Exported {count} API keys to {xlsx_path} and {csv_path}.')
        messagebox.showinfo(
            'Export API CSV',
            f'Saved {count} API key(s) (user_id & api_username as Text) to:\n{xlsx_path}\n{csv_path}\nand:\n{ROOT / "api_keys.json"}',
            parent=self.root,
        )

    def pause(self):
        self.running = False
        for task in self.tasks:
            self.send(task, 'pause')
        self.log_line('Queue paused. Existing browser windows remain open.')

    def row_tag(self, task):
        if task.state in ('success', 'captcha', 'captcha_solving', 'captcha_failed', 'signup_abnormal', 'login', 'login_required', 'existing', 'email_link', 'api_claiming', 'skipped', 'needs_review', 'login_failed', 'error', 'email_verified'):
            return task.state
        if task.saved_status == 'success':
            return 'success'
        if task.saved_status == 'email_verified':
            return 'email_verified'
        if task.saved_status == 'needs_review':
            return 'needs_review'
        return ''

    def values(self, task):
        proxy = proxy_config(task.proxy)
        step_label = account_store.STEP_LABELS.get(task.saved_step, task.saved_step)
        api_text = f"✓ {task.api_username} ({task.api_remaining})" if task.api_username else '—'
        note = task.last_error[:90] if task.last_error else (task.diagnosis[:90] if task.diagnosis else '')
        return (
            task.row,
            task.email,
            step_label,
            task.state,
            api_text,
            task.fingerprint_id or '—',
            proxy['server'].replace('http://', '') if proxy else 'Direct',
            task.mail_attempts,
            note,
        )

    def refresh_summary(self):
        total = len(self.tasks)
        done_api = sum(task.saved_status == 'success' or task.state == 'success' for task in self.tasks)
        verified_only = sum(task.saved_status == 'email_verified' and task.state != 'success' for task in self.tasks)
        active = sum(task.process is not None and task.process.poll() is None for task in self.tasks)
        waiting = sum(task.state == 'queued' for task in self.tasks)
        review = sum(task.state in ('needs_review', 'login_failed') or task.saved_status == 'needs_review' for task in self.tasks)
        self.summary.set(
            f'CSV: {total} acc  |  Success(API): {done_api}  |  Verified(no API): {verified_only}  |  Active: {active}  |  Waiting: {waiting}  |  Review: {review}'
        )

    def _run_watchdog(self):
        now = time.monotonic()
        for task in self.tasks:
            alive = task.process is not None and task.process.poll() is None
            if not alive:
                task.close_sent_at = 0.0
                continue
            # Force-terminate a browser process that ignores close for >8s so it never blocks a slot.
            if task.close_sent_at and (now - task.close_sent_at) >= 8:
                try:
                    task.process.terminate()
                except OSError:
                    pass
                self.log_line(f'Row {task.row}: force-closed unresponsive worker to free slot.')
                task.close_sent_at = now
                continue
            if task.state in ('captcha', 'captcha_solving', 'captcha_failed', 'signup_abnormal'):
                continue
            if not self.auto_skip_stuck.get() or not self.running or task.close_sent_at:
                continue
            if not task.stage_since:
                task.stage_since = now
                continue
            elapsed = now - task.stage_since
            stuck_stage = task.state
            limit = STAGE_TIMEOUTS.get(stuck_stage)
            if limit and elapsed >= limit:
                self._set_task_state(task, 'needs_review')
                self._close_task(task, f'Kẹt tại bước {stuck_stage} quá {limit}s')
                self.tree.item(str(task.row), values=self.values(task), tags=(self.row_tag(task),))
            elif stuck_stage == 'email_link' and elapsed >= 55:
                # Only treat email_link as stuck if mail polling has stopped for >45s.
                last_activity = max(task.stage_since, task.mail_last_at)
                if (now - last_activity) >= 45:
                    self._set_task_state(task, 'needs_review')
                    self._close_task(task, 'Kẹt bước verify email (>45s không phản hồi)')
                    self.tree.item(str(task.row), values=self.values(task), tags=(self.row_tag(task),))

    def tick(self):
        while True:
            try:
                row, data = self.events.get_nowait()
            except queue.Empty:
                break
            task = next((task for task in self.tasks if task.row == row), None)
            if not task:
                continue
            event = data['event']
            if event == 'checkpoint':
                task.saved_step = data.get('step', task.saved_step)
                task.saved_status = data.get('status', task.saved_status)
                task.signed_up = bool(data.get('signed_up', task.signed_up))
                task.attempts = int(data.get('attempts', task.attempts) or task.attempts)
                task.proxy_key = data.get('proxy_key', task.proxy_key)
                if data.get('diagnosis'):
                    task.diagnosis = data['diagnosis']
                if data.get('api_username'):
                    task.api_username = data['api_username']
                if 'api_remaining' in data:
                    task.api_remaining = int(data.get('api_remaining', 0) or 0)
                task.last_error = data.get('last_error', '')
            elif event == 'state':
                stage = data['stage']
                if task.state == 'captcha_failed' and stage == 'captcha':
                    stage = 'captcha_failed'
                self._set_task_state(task, stage)
                task.password_ready = data.get('password_ready', False)
                if data.get('diagnosis'):
                    task.diagnosis = data['diagnosis']
                diag_txt = f" — {data['diagnosis']}" if data.get('diagnosis') else ''
                self.log_line(f'Row {row}: {task.state}{diag_txt}')
            elif event == 'profile':
                task.fingerprint_id = data['fingerprint_id']
                task.profile = data['profile']
            elif event == 'ready':
                task.fingerprint_id = data['fingerprint_id']
                task.profile = data['profile']
                if self.args.autocheck:
                    self.send(task, 'check_mail')
            elif event == 'mail_poll':
                task.mail_attempts = data['attempt']
                task.mail_last_at = time.monotonic()
            elif event == 'submitted':
                self._set_task_state(task, 'submitted')
                task.signup_clicked = True
                self.log_line(f'Row {row}: {data.get("message", "Sign Up clicked.")}')
            elif event == 'verified':
                task.saved_status = 'email_verified'
                task.saved_step = 'email_verified'
                self.log_line(f'Row {row}: {data.get("message", "Email verified.")}')
            elif event == 'api_saved':
                task.api_username = data.get('api_username', task.api_username)
                task.api_remaining = int(data.get('api_remaining', 0) or 0)
                task.saved_step = 'success'
                task.saved_status = 'success'
                task.last_error = ''
                task.diagnosis = f"Thành công (API={task.api_username}, quota={task.api_remaining})"
                self.log_line(f'Row {row}: {data.get("message", "API key saved.")}')
            elif event == 'success':
                self._set_task_state(task, 'success')
                task.saved_status = 'success'
                task.saved_step = 'success'
                self.log_line(f'Row {row}: completed successfully. Closing profile before next account.')
                self._close_task(task)
            elif event in ('captcha_failed', 'signup_blocked'):
                self._set_task_state(task, 'captcha_failed' if event == 'captcha_failed' else 'signup_abnormal')
                task.last_error = data.get('message', '')
                task.diagnosis = task.last_error
                self.running = False
                self.log_line(f'Row {row}: {task.last_error}')
                self.log_line('Queue paused after a CAPTCHA solver failure or signup block. The browser and cookies are retained.')
            elif event in ('closed', 'exit'):
                task.close_sent_at = 0.0
                if task.state not in ('success', 'needs_review', 'login_failed', 'skipped'):
                    self._set_task_state(task, task.saved_status if task.saved_status in ('success', 'email_verified') else 'closed')
            elif event == 'error':
                challenge_active = task.state in ('captcha', 'captcha_solving', 'captcha_failed', 'signup_abnormal')
                self._set_task_state(task, 'captcha_failed' if challenge_active else 'needs_review')
                task.last_error = data.get('message', '')
                self.log_line(f'Row {row}: {data["message"]}')
                if challenge_active:
                    self.running = False
                elif self.auto_skip_stuck.get() and self.running:
                    self._close_task(task)
                    self.log_line(f'Row {row}: auto-closing failed profile and moving to next account.')
            elif event == 'mail_ok':
                self.log_line(f'Row {row}: Microsoft mailbox connection verified.')
            elif data.get('message'):
                self.log_line(f'Row {row}: {data["message"]}')
            self.tree.item(str(row), values=self.values(task), tags=(self.row_tag(task),))

        self._run_watchdog()

        solving = any(task.state in ('captcha', 'captcha_solving', 'captcha_failed', 'signup_abnormal')
                      and task.process and task.process.poll() is None for task in self.tasks)
        if self.running and self.tasks and self.session_settings and not solving and time.monotonic() >= self.next_launch_at:
            slots = available_slots(self.tasks, self.session_settings['limit'])
            for task in [task for task in self.tasks if task.state == 'queued']:
                if slots <= 0:
                    break
                try:
                    if self.launch(task):
                        self.tree.item(str(task.row), values=self.values(task), tags=(self.row_tag(task),))
                        break  # The next launch observes the configured gap as well.
                except (OSError, ValueError) as error:
                    self._set_task_state(task, 'needs_review')
                    self.log_line(f'Row {task.row}: {error}')
                self.tree.item(str(task.row), values=self.values(task), tags=(self.row_tag(task),))

        self.refresh_summary()
        status = [
            {
                'row': task.row,
                'email': task.email,
                'saved_step': task.saved_step,
                'saved_status': task.saved_status,
                'stage': task.state,
                'diagnosis': task.diagnosis,
                'api_username': task.api_username,
                'api_remaining': task.api_remaining,
                'fingerprint_id': task.fingerprint_id,
                'proxy': proxy_config(task.proxy)['server'].replace('http://', '') if task.proxy else 'Direct',
                'attempts': task.attempts,
                'signup_clicked': task.signup_clicked,
                'profile': task.profile,
                'mail_checks': task.mail_attempts,
                'last_error': task.last_error,
                'pid': task.process.pid if task.process and task.process.poll() is None else None,
            }
            for task in self.tasks
            if task.state not in ('ready', 'skipped') or task.saved_step != 'pending'
        ]
        if status != self.last_status:
            try:
                directory = ROOT / 'runtime'
                directory.mkdir(exist_ok=True)
                temp = directory / 'queue_status.tmp'
                temp.write_text(json.dumps(status, indent=2, ensure_ascii=False), encoding='utf-8')
                temp.replace(directory / 'queue_status.json')
                self.last_status = status
            except OSError:
                pass
        self.root.after(300, self.tick)

    def close(self):
        for task in self.tasks:
            self.send(task, 'close')
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--csv')
    parser.add_argument('--row', type=int, default=1)
    parser.add_argument('--end-row', type=int)
    parser.add_argument('--parallel', type=int, default=2)
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--autostart', action='store_true')
    parser.add_argument('--autocheck', action='store_true')
    parser.add_argument('--capture', action='store_true')
    parser.add_argument('--manual-signup', action='store_true', help='Fill the form but leave Sign Up to the operator.')
    parser.add_argument('--keep-unsigned-identity', action='store_true', help='Retain the unsigned fingerprint, cookies and proxy on retry.')
    args = parser.parse_args()
    root = tk.Tk()
    QueueApp(root, args)
    root.mainloop()


if __name__ == '__main__':
    main()
