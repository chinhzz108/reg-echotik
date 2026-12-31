"""Fifty local worker processes; no browsers, mailboxes or remote accounts."""
import contextlib
import io
import json
import sys
import os
import subprocess
import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import account_store
import run_parallel_batch as batch


class ParallelFixtureTests(unittest.TestCase):
    def test_signup_rejection_stops_launching_remaining_accounts(self):
        worker = '''import json,sys
from pathlib import Path
start=json.loads(sys.stdin.readline())
root=Path(__file__).resolve().parent
with (root/'launched.jsonl').open('a') as stream:
    stream.write(json.dumps({'row':start['row']})+'\\n')
print(json.dumps({'event':'signup_blocked','code':10017,
                  'captcha_api_accepted':True,'message':'Signup rejected.'}),flush=True)
for line in sys.stdin:
    if json.loads(line)['action']=='close':break
'''
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'controller_worker.py').write_text(worker, encoding='utf-8')
            csv_path = root / 'accounts.csv'
            csv_path.write_text('email\nfirst@invalid.test\nsecond@invalid.test\n', encoding='utf-8')
            arguments = ['run_parallel_batch.py', '--csv', str(csv_path), '--first-row', '1',
                         '--count', '2', '--parallel', '2', '--gap', '5', '--output', 'outputs/fixture']
            with (patch.object(batch, 'ROOT', root),
                  patch.object(batch, 'load_default', return_value='fixture-password'),
                  patch.object(batch, 'load_test_pool', return_value=['198.51.100.1:3000:u:p', '198.51.100.2:3000:u:p']),
                  patch.object(account_store, 'load_all_states', return_value={}),
                  patch.object(sys, 'argv', arguments), contextlib.redirect_stdout(io.StringIO())):
                batch.main()
            launched = [json.loads(line) for line in (root / 'launched.jsonl').read_text().splitlines()]
            self.assertEqual([item['row'] for item in launched], [1])
            report = json.loads((root / 'outputs/fixture/report.json').read_text())
            self.assertEqual(report['status'], 'stopped_signup_rejection')
            self.assertEqual(report['results'][0]['outcome'], 'signup_blocked')
            self.assertEqual(report['results'][1]['outcome'], 'queued')

    def test_missing_api_does_not_send_close_or_count_complete(self):
        project = Path(__file__).resolve().parent
        worker = '''import json,sys
from pathlib import Path
sys.path.insert(0, ROOT_LITERAL)
import account_store
root=Path(__file__).resolve().parent
start=json.loads(sys.stdin.readline())
account_store.record_verified('fixture@invalid.test',row=1,user_id='261230880674828289',root=root)
print(json.dumps({'event':'api_unavailable','observation':{'key_count':0}}),flush=True)
commands=[]
for line in sys.stdin:
    commands.append(json.loads(line)['action'])
    if commands[-1]=='close':break
(root/'retained_commands.json').write_text(json.dumps(commands))
'''.replace('ROOT_LITERAL',repr(str(project)))
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            (root/'controller_worker.py').write_text(worker,encoding='utf-8')
            csv_path=root/'accounts.csv';csv_path.write_text('email\nfixture@invalid.test\n',encoding='utf-8')
            get_states=account_store.load_all_states
            popen=subprocess.Popen
            processes=[]
            def track_process(*args, **kwargs):
                process=popen(*args,**kwargs)
                processes.append(process)
                return process
            arguments=['run_parallel_batch.py','--csv',str(csv_path),'--first-row','1','--count','1','--output','outputs/fixture']
            with (patch.object(batch,'ROOT',root),patch.object(batch,'load_default',return_value='fixture-password'),
                  patch.object(batch,'load_test_pool',return_value=['198.51.100.1:3000:u:p']),
                  patch.object(batch.subprocess,'Popen',side_effect=track_process),
                  patch.object(account_store,'load_all_states',side_effect=lambda *a,**k:get_states(root=root)),
                  patch.object(sys,'argv',arguments),contextlib.redirect_stdout(io.StringIO())):
                batch.main()
            for process in processes:
                process.wait(timeout=5)
            deadline=time.monotonic()+5
            while not (root/'retained_commands.json').exists() and time.monotonic()<deadline:
                time.sleep(0.05)
            commands=json.loads((root/'retained_commands.json').read_text())
            self.assertNotIn('close',commands)
            self.assertIn('pause',commands)
            report=json.loads((root/'outputs/fixture/report.json').read_text())
            self.assertEqual(report['completed'],0)
            self.assertEqual(report['status'],'awaiting_followup_review')
            self.assertEqual(report['results'][0]['outcome'],'api_unavailable')

    def test_followup_error_resumes_same_worker_before_any_close(self):
        project = Path(__file__).resolve().parent
        worker = '''import json,sys
from pathlib import Path
sys.path.insert(0, ROOT_LITERAL)
import account_store
root=Path(__file__).resolve().parent
start=json.loads(sys.stdin.readline())
assert start['retain_on_disconnect']
email='fixture@invalid.test'
account_store.update_account(email,row=1,signed_up=True,step='profile_completed',root=root)
print(json.dumps({'event':'state','stage':'email_link'}),flush=True)
print(json.dumps({'event':'error','message':'fixture delayed send button'}),flush=True)
resumed=False
for line in sys.stdin:
    action=json.loads(line)['action']
    if action=='resume':
        resumed=True
        account_store.record_verified(email,row=1,user_id='261230880674828289',root=root)
        print(json.dumps({'event':'success'}),flush=True)
    if action=='close':
        (root/'fixture_outcome.json').write_text(json.dumps({'resumed_before_close':resumed}))
        break
'''.replace('ROOT_LITERAL', repr(str(project)))
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            (root/'controller_worker.py').write_text(worker,encoding='utf-8')
            csv_path=root/'accounts.csv'; csv_path.write_text('email\nfixture@invalid.test\n',encoding='utf-8')
            get_states=account_store.load_all_states
            arguments=['run_parallel_batch.py','--csv',str(csv_path),'--first-row','1','--count','1','--gap','5','--output','outputs/fixture']
            captured=io.StringIO()
            with (patch.object(batch,'ROOT',root),patch.object(batch,'load_default',return_value='fixture-password'),
                  patch.object(batch,'load_test_pool',return_value=['198.51.100.1:3000:u:p']),
                  patch.object(account_store,'load_all_states',side_effect=lambda *a,**k:get_states(root=root)),
                  patch.object(sys,'argv',arguments),contextlib.redirect_stdout(captured)):
                batch.main()
            self.assertTrue(json.loads((root/'fixture_outcome.json').read_text())['resumed_before_close'])
            report=json.loads((root/'outputs/fixture/report.json').read_text())
            self.assertEqual(report['verified'],1)
            self.assertEqual(captured.getvalue().count('"event": "launched"'),1)

    @unittest.skipUnless(os.name == 'nt', 'Windows file locking')
    def test_state_lock_waits_past_the_windows_ten_second_retry_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'runtime').mkdir()
            lock_path = root / 'runtime' / 'state.lock'
            lock_path.write_bytes(b'0')
            script = "import msvcrt,sys,time; stream=open(sys.argv[1],'r+b'); msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1); print('locked',flush=True); time.sleep(12); stream.close()"
            process = subprocess.Popen([sys.executable, '-u', '-c', script, str(lock_path)], stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(process.stdout.readline().strip(), 'locked')
                started = time.monotonic()
                self.assertEqual(account_store.load_all_states(root=root), {})
                self.assertGreaterEqual(time.monotonic() - started, 10)
            finally:
                process.wait(timeout=15)
                process.stdout.close()

    def test_report_snapshot_reads_without_checkpoint_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            states = {'fixture@invalid.test': {'user_id': '261230880674828289'}}
            (root / 'account_state.json').write_text(json.dumps(states), encoding='utf-8')
            with account_store._state_lock(root):
                self.assertEqual(batch.read_batch_states(root), states)

    def test_fifty_accounts_ten_workers_and_exact_exports(self):
        project = Path(__file__).resolve().parent
        worker = '''import json,sys,time
from pathlib import Path
sys.path.insert(0, ROOT_LITERAL)
import account_store
root=Path(__file__).resolve().parent
start=json.loads(sys.stdin.readline())
assert start['existing_api_only'] is True and start['fingerprint_mode']=='native'
row=int(start['row']); email=f'fixture{row}@invalid.test'
print(json.dumps({'event':'profile','profile':str(root/'profiles'/str(row)),'fingerprint_id':'native'}),flush=True)
print(json.dumps({'event':'state','stage':'onboarding'}),flush=True)
time.sleep(0.7)
uid=261230880674828289+row
account_store.update_account(email,row=row,user_id=uid,signed_up=True,increment_attempts=True,root=root)
account_store.record_verified(email,row=row,user_id=uid,root=root)
account_store.record_api_key(email,{'user_id':uid,'username':uid+1000,'password':'fixture-only'},row=row,root=root)
print(json.dumps({'event':'success'}),flush=True)
for line in sys.stdin:
    if json.loads(line).get('action')=='close':break
'''.replace('ROOT_LITERAL', repr(str(project)))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'controller_worker.py').write_text(worker, encoding='utf-8')
            csv_path = root / 'accounts.csv'
            csv_path.write_text('email\n' + ''.join(f'fixture{i}@invalid.test\n' for i in range(1, 51)), encoding='utf-8')
            get_states, get_state = account_store.load_all_states, account_store.get_account_state
            arguments = ['run_parallel_batch.py', '--csv', str(csv_path), '--first-row', '1', '--count', '50',
                         '--parallel', '10', '--gap', '0.04', '--output', 'outputs/fixture']
            captured = io.StringIO()
            with (patch.object(batch, 'ROOT', root), patch.object(batch, 'MIN_LAUNCH_GAP', 0.01),
                  patch.object(batch, 'POLL_INTERVAL', 0.005), patch.object(batch, 'load_default', return_value='fixture-password'),
                  patch.object(batch, 'load_test_pool', return_value=[f'198.51.100.{i}:3000:u:p' for i in range(1, 11)]),
                  patch.object(account_store, 'load_all_states', side_effect=lambda *a, **k: get_states(root=root)),
                  patch.object(account_store, 'get_account_state', side_effect=lambda email: get_state(email, root=root)),
                  patch.object(sys, 'argv', arguments), contextlib.redirect_stdout(captured)):
                batch.main()
            report = json.loads((root / 'outputs/fixture/report.json').read_text())
            identifiers = json.loads((root / 'outputs/fixture/account_ids.json').read_text())
            self.assertEqual((report['verified'], report['with_api_username'], report['completed']), (50, 50, 50))
            self.assertEqual(report['peak_profiles'], 10)
            self.assertEqual(identifiers[0]['user_id'], '261230880674828290')
            self.assertEqual(identifiers[-1]['user_id'], '261230880674828339')
            self.assertTrue(all(isinstance(value, str) for record in identifiers for value in record.values()))
            launches = [item for line in captured.getvalue().splitlines() if (item := json.loads(line)).get('event') == 'launched']
            self.assertEqual(len(launches), 50)
            self.assertEqual(max(item['active'] for item in launches), 10)
