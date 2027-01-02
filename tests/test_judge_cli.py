import fcntl
import ctypes
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import os
from unittest.mock import patch, Mock
import json
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from judge_tmpdir import judge_tmpdir, requires_cli

ROOT = Path(__file__).resolve().parents[1]


sys.path.insert(0, str(ROOT))
from judge import cli as daily


@requires_cli
class AuthCheckTests(unittest.TestCase):

    def setUp(self):
        self.parent = judge_tmpdir(self, prefix='judge-auth-check-')
        self.session = self.parent / 'session'
        self.assertEqual(daily.core.init_session(self.session, 20, time.time() + 86400, backend='custom')['status'], 'ok')

    def invoke(self, session=None):
        before = {p.name: p.read_bytes() for p in self.session.iterdir()}
        output = StringIO()
        with patch.object(daily, 'run_child') as child, redirect_stdout(output):
            status = daily.main(['auth-check', '--session', str(session or self.session)])
        child.assert_not_called()
        self.assertEqual({p.name: p.read_bytes() for p in self.session.iterdir()}, before)
        return status, json.loads(output.getvalue())

    def test_session_validation(self):
        self.assertEqual(self.invoke(), (0, dict(status='ok', auth='not_required')))
        status, result = self.invoke(session=self.parent / 'missing')
        self.assertEqual(status, 2)
        self.assertEqual(result['status'], 'unavailable')

    def test_backend_selection(self):
        from contextlib import redirect_stderr
        for command in (['start'], ['auth-check'], ['build-set', '--snapshot', 'x',
                         '--units', 'y', '--output-dir', 'z']):
            with patch.dict(os.environ, JUDGE_CONFIG=os.environ['JUDGE_CONFIG'], clear=True), redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()):
                self.assertEqual(daily.main(command), 2)
                for name in ('--backend', 'JUDGE_BACKEND', *daily.core.backends.REGISTRY):
                    self.assertIn(name, err.getvalue())
        with patch.dict(os.environ, JUDGE_BACKEND='unknown'), redirect_stdout(StringIO()):
            self.assertEqual(daily.main(['auth-check', '--backend', 'local']), 0)
            self.assertEqual(self.invoke()[0], 0)

    def test_session_backend_without_auth_never_launches(self):
        other = self.parent / 'other'
        self.assertEqual(daily.core.init_session(other, 20, time.time() + 86400,
                                               'local')['status'], 'ok')
        before = {p.name: p.read_bytes() for p in other.iterdir()}
        self.assertEqual(self.invoke(session=other), (0, dict(status='ok', auth='not_required')))
        self.assertEqual({p.name: p.read_bytes() for p in other.iterdir()}, before)


class DailyTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        self.parent = judge_tmpdir(self, prefix='judge-cli-test-')
        self.session = self.parent / 'session'
        self.assertEqual(daily.core.init_session(self.session, 20, time.time()+86400, backend='local')['status'], 'ok')
        self.raw = json.dumps({'state': 'Synthetic observation.', 'questions': {
            'q': {'type': 'noul', 'instructions': 'Is the observation present?'}}}).encode()

    def test_child_route_and_failure_evidence(self):
        calls = []
        expected = daily.core._result(reason='transport_unavailable', model=daily.core.backends.REGISTRY['local'].MODEL)
        def runner(command, raw):
            calls.append((command, raw))
            return 2, daily.core.encoded(expected)
        result = daily.ask(self.session, self.raw, runner=runner)
        self.assertEqual(result, expected)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0][0], sys.executable)
        self.assertEqual(calls[0][0][-2:], ['--backend', 'local'])
        self.assertEqual(calls[0][1], self.raw)
        record = json.loads(next(self.session.glob('invocation-*.json')).read_text())
        self.assertEqual(record['result'], expected)
        self.assertGreaterEqual(record['elapsed_seconds'], 0)
        summary = daily.status(self.session)
        self.assertEqual(summary['invocation_failures'], 1)
        self.assertEqual(summary['reserved'], 0)

    def test_status_accepts_session_with_failed_response_raw(self):
        opener = Mock()
        opener.open.return_value = BytesIO(b'{broken')
        result = daily.worker.ask(self.session, self.raw, backend='local', opener=opener)
        self.assertEqual(result['status'], 'unavailable')
        self.assertEqual(result['reason'], 'response_invalid')
        self.assertEqual((self.session / 'call-000001.raw.json').read_bytes(), b'{broken')
        summary = daily.status(self.session)
        self.assertEqual(summary['status'], 'ok')
        self.assertEqual(summary['reserved'], 1)
        self.assertEqual(summary['successes'], 0)
        self.assertEqual(summary['unknown_usage_calls'], 1)

    def test_invalid_input_is_logged_without_dispatch(self):
        def forbidden(*args):
            self.fail('child must not run')
        result = daily.ask(self.session, b'{broken', runner=forbidden)
        self.assertEqual(result['reason'], 'input_invalid')
        self.assertEqual(daily.status(self.session)['invocation_failures'], 1)

    def test_failed_child_and_unknown_usage(self):
        result = daily.ask(self.session, self.raw, runner=lambda *_: (1, b'not json'))
        self.assertEqual(result['status'], 'unavailable')
        self.assertEqual(result['reason'], 'worker_unavailable')
        journal = self.session/'journal.jsonl'
        saved = daily.core.encoded(daily.core.validate_request(daily.core.strict_json(self.raw), backend='local'))
        daily.core._create(self.session/'call-000001.request.json', saved)
        with journal.open('ab') as f:
            f.write(daily.core.encoded(dict(event='reserved', call=1,
                    request_sha256=daily.records.digest(saved)))+b'\n')
        summary = daily.status(self.session)
        self.assertEqual(summary['unknown_usage_calls'], 1)
        self.assertEqual(summary['successes'], 0)

    def test_success_passthrough(self):
        expected = daily.core._result('ok', model=daily.core.backends.REGISTRY['local'].MODEL)
        expected.update(answers={'q': {'type':'noul', 'noul':0.9}}, usage={'input_tokens':20,'output_tokens':3})
        self.assertEqual(daily.ask(self.session, self.raw, runner=lambda *_: (0, daily.core.encoded(expected))), expected)
        evidence=json.loads(next(self.session.glob('invocation-*.json')).read_text())
        self.assertEqual(evidence['status'], 'finished')

    @requires_cli
    def test_start_and_guide_cli(self):
        proc = subprocess.run([sys.executable, str(ROOT/'bin/judge'), 'start', '--backend', 'local'], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        session = Path(json.loads(proc.stdout)['session'])
        try:
            config = json.loads((session/'config.json').read_text())
            self.assertEqual(config['max_calls'], 500)
            self.assertAlmostEqual(config['deadline']-time.time(), 86400, delta=5)
        finally:
            shutil.rmtree(session.parent)
        proc = subprocess.run([sys.executable, str(ROOT/'bin/judge'), 'guide'], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertIn('judge ask', proc.stdout)

    def test_cap_and_deadline_skip_child(self):
        def forbidden(*args):
            self.fail('child must not run')
        with (self.session/'journal.jsonl').open('ab') as stream:
            for n in range(1, 21):
                saved = daily.core.encoded(daily.core.validate_request(daily.core.strict_json(self.raw), backend='local'))
                daily.core._create(self.session/f'call-{n:06d}.request.json', saved)
                stream.write(json.dumps(dict(event='reserved',call=n,
                    request_sha256=daily.records.digest(saved))).encode()+b'\n')
        result=daily.ask(self.session,self.raw,runner=forbidden)
        self.assertEqual(result['reason'],'budget_exhausted')
        fresh=self.parent/'fresh'
        daily.core.init_session(fresh,20,time.time()+30, backend='local')
        with patch.object(daily.time,'time',return_value=time.time()+60):
            result=daily.ask(fresh,self.raw,runner=forbidden)
        self.assertEqual(result['reason'],'deadline_exceeded')

    def test_status_busy(self):
        with (self.session/'journal.jsonl').open('rb') as stream:
            fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError,'session_busy'):
                daily.status(self.session)

    def test_status_rejects_missing_or_symlink_config(self):
        config=self.session/'config.json'
        config.rename(self.parent/'config')
        with self.assertRaises(OSError):daily.status(self.session)
        config.symlink_to(self.parent/'config')
        with self.assertRaises(OSError):daily.status(self.session)

    def test_status_corrupt_result_and_pending_record(self):
        daily.core._create(self.session / ('pending-' + 'a'*32 + '.json'), b'{}')
        self.assertEqual(daily.status(self.session)['pending_records'],1)
        with (self.session/'journal.jsonl').open('ab') as stream:
            saved = daily.core.encoded(daily.core.validate_request(daily.core.strict_json(self.raw), backend='local'))
            daily.core._create(self.session/'call-000001.request.json', saved)
            stream.write(daily.core.encoded(dict(event='reserved', call=1,
                    request_sha256=daily.records.digest(saved)))+b'\n')
        daily.core._create(self.session/'call-000001.result.json',b'{broken')
        with self.assertRaises(ValueError):daily.status(self.session)

    def test_child_timeout_records_failure(self):
        # The real subprocess/kill/reap checks live in BatchDailyTests below.
        with patch.object(daily, 'run_child', side_effect=TimeoutError()) as run:
            result=daily.ask(self.session,self.raw)
        self.assertEqual(result['status'],'unavailable')
        self.assertEqual(result['reason'], 'worker_unavailable')
        run.assert_called_once()
        self.assertEqual(daily.status(self.session)['invocation_failures'],1)

    @requires_cli
    def test_snapshot_guide_layout(self):
        install=self.parent/'installed'
        shutil.copytree(ROOT/'judge', install/'judge', ignore=shutil.ignore_patterns('__pycache__'))
        for name in ['bin/judge','docs/usage.md']:
            dest=install/name;dest.parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(ROOT/name,dest)
        link=self.parent/'judge';link.symlink_to(install/'bin/judge')
        result=subprocess.run([str(link),'guide'],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(result.stdout.strip(),(ROOT/'docs/usage.md').read_text().strip())

    @requires_cli
    def test_cli_imports_do_not_create_bytecode(self):
        copied = self.parent / 'copied-bin'
        (copied / 'bin').mkdir(parents=True)
        shutil.copytree(ROOT / 'judge', copied / 'judge', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copy2(ROOT / 'bin/judge', copied / 'bin/judge')
        environment = dict(os.environ)
        environment.pop('PYTHONDONTWRITEBYTECODE', None)
        result = subprocess.run([sys.executable, str(copied / 'bin/judge'), '--help'],
                                capture_output=True, text=True, env=environment)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual([], list(copied.rglob('__pycache__')))
        self.assertEqual([], list(copied.rglob('*.pyc')))
        probe = 'import sys, judge.core; print(sys.dont_write_bytecode)'
        leaked = subprocess.run([sys.executable, '-c', probe], capture_output=True, cwd=copied,
                                text=True, env=environment)
        self.assertEqual(0, leaked.returncode, leaked.stderr)
        self.assertEqual('False', leaked.stdout.strip())

    def test_failed_core_load_restores_bytecode_setting(self):
        broken = self.parent / 'broken' / 'bin'
        broken.mkdir(parents=True)
        shutil.copytree(ROOT / 'judge', broken.parent / 'judge', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copy2(ROOT / 'bin/judge', broken / 'judge')
        (broken.parent / 'judge/core.py').write_text("raise RuntimeError('broken core')\n")
        probe = ('import importlib.util, sys\n'
                 'from importlib.machinery import SourceFileLoader\n'
                 'loader = SourceFileLoader("m", %r)\n'
                 'spec = importlib.util.spec_from_loader(loader.name, loader)\n'
                 'module = importlib.util.module_from_spec(spec)\n'
                 'try:\n'
                 '    loader.exec_module(module)\n'
                 'except RuntimeError:\n'
                 '    print(sys.dont_write_bytecode)\n'
                 'else:\n'
                 '    raise AssertionError("the broken core did not raise")\n'
                 % str(broken / 'judge'))
        environment = dict(os.environ)
        environment.pop('PYTHONDONTWRITEBYTECODE', None)
        result = subprocess.run([sys.executable, '-c', probe], capture_output=True,
                                text=True, env=environment)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual('False', result.stdout.strip())

    def test_custom_backend_child_selection(self):
        class Alternative(daily.core.backends.REGISTRY['local']):
            NAME = 'alternative'
            MODEL = 'alternative-model'
            ENDPOINT = 'https://alternative.invalid/evaluate'

        session = self.parent / 'alternative-session'
        expected = daily.core._result(reason='transport_unavailable', model=Alternative.MODEL)
        calls = []

        def runner(command, raw):
            calls.append(command)
            return 2, daily.core.encoded(expected)

        with patch.dict(daily.core.backends.REGISTRY, {Alternative.NAME: Alternative}):
            self.assertEqual(daily.core.init_session(session, 2, time.time() + 60,
                                                     Alternative.NAME)['status'], 'ok')
            result = daily.ask(session, self.raw, Alternative.NAME, runner=runner)
        self.assertNotIn(Alternative.NAME, daily.core.backends.REGISTRY)
        with self.assertRaisesRegex(ValueError, 'input_invalid'):
            daily.core.backends.resolve_by_name(Alternative.NAME)
        self.assertEqual(result, expected)
        self.assertEqual(calls[0][0], sys.executable)
        self.assertEqual(calls[0][-2:], ['--backend', Alternative.NAME])

    def test_temporary_backend_is_removed_after_patch(self):
        class Temporary(daily.core.backends.REGISTRY['local']):
            NAME = 'temporary'
            MODEL = 'temporary-model'
            ENDPOINT = 'https://temporary.invalid/evaluate'

        with patch.dict(daily.core.backends.REGISTRY, {Temporary.NAME: Temporary}):
            self.assertIs(daily.core.backends.resolve_by_name(Temporary.NAME), Temporary)
        with self.assertRaisesRegex(ValueError, 'input_invalid'):
            daily.core.backends.resolve_by_name(Temporary.NAME)

    def test_start_uses_selected_backend_config(self):
        class Alternative(daily.core.backends.REGISTRY['local']):
            NAME = 'alternative-start'
            MODEL = 'alternative-start-model'
            ENDPOINT = 'https://alternative.invalid/start'

        with patch.dict(daily.core.backends.REGISTRY, {Alternative.NAME: Alternative}):
            result = daily.start(Alternative.NAME)
        self.assertEqual(result['status'], 'ok', result)
        session = Path(result['session'])
        self.addCleanup(shutil.rmtree, session.parent)
        config = json.loads((session / 'config.json').read_text())
        self.assertEqual(config['model'], Alternative.MODEL)
        self.assertEqual(config['endpoint'], Alternative.ENDPOINT)

    def test_unknown_start_backend_precedes_directory_creation(self):
        with patch.object(daily.tempfile, 'mkdtemp') as make_directory:
            with self.assertRaisesRegex(ValueError, 'input_invalid'):
                daily.start('unknown')
        make_directory.assert_not_called()


@requires_cli
class BatchDailyTests(unittest.TestCase):
    def setUp(self):
        self.root = judge_tmpdir(self, prefix='judge-batch-test-')
        self.session = self.root / 'session'
        self.assertEqual(daily.core.init_session(self.session, 500, time.time()+86400, backend='local')['status'], 'ok')
        self.raw = json.dumps(dict(state='first', questions={'q': dict(type='noul', instructions='Check')})).encode()
        self.calls = self.root / 'child-calls'
        self.pid = self.root / 'child-pid'
        self.helper = self.root / 'fake-core'
        self.success_child = '''
lines = sys.stdin.buffer.read().splitlines()
for line in lines:
    value=json.loads(line)
    print(json.dumps(dict(status='ok', answers={'state': value['state']})),flush=True)
'''

    def child(self, body):
        self.helper.write_text('#!' + sys.executable + '\nimport os,sys,json,time\n' +
            'with open('+repr(str(self.calls))+',"a") as stream: stream.write("child\\n")\n' +
            'with open('+repr(str(self.pid))+',"w") as stream: stream.write(str(os.getpid()))\n' + body)
        self.helper.chmod(0o700)

    def run_batch(self, raw=None):
        with patch.object(daily, 'core_command', return_value=[str(self.helper)]):
            result = daily.ask_batch(self.session, self.raw if raw is None else raw)
        self.assert_no_workers()
        return result

    def run_ask(self):
        with patch.object(daily, 'core_command', return_value=[str(self.helper)]):
            result = daily.ask(self.session, self.raw)
        self.assert_no_workers()
        return result

    def assert_no_workers(self):
        self.assertEqual([t.name for t in threading.enumerate() if t.name in ('judge-stdin', 'judge-stderr')], [])

    def assert_child_reaped(self):
        pid = int(self.pid.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def records(self):
        return [json.loads(p.read_bytes()) for p in self.session.glob('invocation-*.json')]

    def test_batch_single_child_order_and_per_request_records(self):
        self.child(self.success_child)
        second = self.raw.replace(b'first', b'second')
        third = self.raw.replace(b'first', b'third')
        results = self.run_batch(b'\n'.join([self.raw, second, third])+b'\n')
        self.assertEqual([r['answers']['state'] for r in results], ['first', 'second', 'third'])
        self.assertEqual(self.calls.read_text().splitlines(), ['child'])
        self.assertEqual(len(self.records()), 3)
        self.assertEqual([r['status'] for r in self.records()], ['finished']*3)
        self.assertEqual(daily.status(self.session)['invocations'], 3)
        self.assert_child_reaped()

    def test_batch_invalid_lines_keep_positions_and_skip_child(self):
        self.child(self.success_child)
        results = self.run_batch(self.raw+b'\n{broken\n'+self.raw)
        self.assertEqual([r['status'] for r in results], ['ok', 'unavailable', 'ok'])
        self.assertEqual(results[1]['reason'], 'input_invalid')
        self.assertEqual(self.calls.read_text().splitlines(), ['child'])
        with patch.object(daily, 'run_child') as forbidden:
            results = self.run_batch(b'\n{broken')
        forbidden.assert_not_called()
        self.assertEqual([r['reason'] for r in results], ['input_invalid']*2)
        self.assertEqual(daily.status(self.session)['incomplete_invocations'], 0)

    def test_batch_budget_and_deadline_skip_child(self):
        config, entries = daily.ledger(self.session)
        for configuration, why in ((dict(config, max_calls=1), 'budget_exhausted'),
                                   (dict(config, deadline=0), 'deadline_exceeded')):
            with self.subTest(reason=why), patch.object(daily, 'ledger', return_value=(configuration,
                    entries+[dict(event='reserved', call=1)])), patch.object(daily, 'run_child') as forbidden:
                results = self.run_batch(self.raw+b'\n'+self.raw)
            forbidden.assert_not_called()
            self.assertEqual([r['reason'] for r in results], [why]*2)
        self.assertFalse(self.calls.exists())

    def test_batch_physical_line_and_whole_input_boundaries(self):
        self.child(self.success_child)
        for raw in (b'', self.raw+b'\n'*1001, b'x'*(daily.core.MAX_BATCH_BYTES+1)):
            with self.subTest(size=len(raw)), patch.object(daily, 'run_child') as forbidden:
                results = self.run_batch(raw)
            self.assertEqual([r['reason'] for r in results], ['input_invalid'])
            forbidden.assert_not_called()
        self.assertEqual(self.records(), [])
        exact = self.raw + b' '*(262144-len(self.raw))
        results = self.run_batch(exact+b'\n'+exact+b' \n'+self.raw)
        self.assertEqual([r['reason'] if r['status']=='unavailable' else None for r in results],
                         [None, 'request_too_large', None])
        self.assertEqual(self.calls.read_text().splitlines(), ['child'])
        self.assertEqual([r['status'] for r in self.run_batch(self.raw+b'\n')], ['ok'])
        self.assertEqual([r['status'] for r in self.run_batch(b'\n')], ['unavailable'])
        self.assertEqual(len(self.run_batch((self.raw+b'\n')*1000)), 1000)

    def test_batch_pipe_capacity_and_multiple_complete_lines(self):
        # Emit >64KiB before reading requests; a sequential writer/reader deadlocks.
        self.child('''
for n in range(3):
    print(json.dumps(dict(status='ok', answers={'n':n, 'text':'x'*70000})),flush=True)
raw=sys.stdin.buffer.read()
assert len(raw)>65536
''')
        large = self.raw.replace(b'first', b'x'*30000)
        with patch.object(daily, 'CHILD_TIMEOUT_SECONDS', 3):
            results = self.run_batch(b'\n'.join([large]*3))
        self.assertEqual([r['answers']['n'] for r in results], [0,1,2])
        self.assert_child_reaped()
        self.child('''
sys.stdin.buffer.read()
sys.stdout.write(''.join(json.dumps(dict(status='ok',answers={'n':n}))+'\\n' for n in range(3)))
sys.stdout.flush()
''')
        results = self.run_batch(b'\n'.join([self.raw]*3))
        self.assertEqual([r['answers']['n'] for r in results], [0,1,2])

    def test_partial_line_timeout_kills_and_reaps_process_group(self):
        self.child("sys.stdout.write('{');sys.stdout.flush();time.sleep(30)\n")
        original_kill = os.killpg
        for operation in ('ask', 'batch'):
            with self.subTest(operation=operation), patch.object(daily, 'CHILD_TIMEOUT_SECONDS', 0.3), \
                 patch.object(daily.os, 'killpg', wraps=original_kill) as kill:
                results = [self.run_ask()] if operation=='ask' else self.run_batch(self.raw+b'\n'+self.raw)
            self.assertEqual([r['reason'] for r in results],
                             ['worker_unavailable']*(1 if operation=='ask' else 2))
            kill.assert_called_once_with(int(self.pid.read_text()), signal.SIGKILL)
            self.assert_child_reaped()

    def test_batch_timeout_resets_after_each_result(self):
        self.child('''
sys.stdin.buffer.read()
for n in range(3):
    time.sleep(0.5)
    print(json.dumps(dict(status='ok',answers={'n':n})),flush=True)
''')
        with patch.object(daily, 'CHILD_TIMEOUT_SECONDS', 1.2):
            results = self.run_batch(b'\n'.join([self.raw]*3))
        self.assertEqual([r['answers']['n'] for r in results], [0,1,2])
        for record in self.records():
            self.assertGreater(record['elapsed_seconds'], 0)
        self.assert_child_reaped()

    def test_hung_worker_cannot_confirm_buffered_results(self):
        self.child('import signal\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n' +
                   self.success_child + 'time.sleep(30)\n')
        with patch.object(daily, 'CHILD_EXIT_SECONDS', 0.3):
            results = self.run_batch(self.raw+b'\n'+self.raw)
        self.assertEqual([r['status'] for r in results], ['unavailable', 'unavailable'])
        self.assert_child_reaped()

    def test_exited_leader_group_is_killed_before_reaping(self):
        self.child(self.success_child)
        original_popen, original_kill = subprocess.Popen, os.killpg
        events = []
        children = []

        def launch(*args, **kwargs):
            child = original_popen(*args, **kwargs)
            children.append(child)
            original_wait = child.wait

            def wait(*args, **kwargs):
                events.append('reap')
                return original_wait(*args, **kwargs)

            child.wait = wait
            return child

        def kill(pid, sig):
            info = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            events.append(('kill', info.si_pid, info.si_status, children[0].returncode))
            return original_kill(pid, sig)

        with patch.object(daily.subprocess, 'Popen', side_effect=launch), \
             patch.object(daily.os, 'killpg', side_effect=kill):
            results = self.run_batch(self.raw+b'\n'+self.raw)
        self.assertEqual([r['status'] for r in results], ['ok', 'ok'])
        self.assertEqual(events, [('kill', int(self.pid.read_text()), 0, None), 'reap'])
        self.assert_child_reaped()

    @unittest.skipUnless(sys.platform == "linux", "requires Linux prctl child subreaper")
    def test_exited_leader_descendants_are_stopped(self):
        # Linux subreaper makes orphaned fixture children ours, so we can check
        # their actual exit and reap them rather than relying on init's timing.
        libc = ctypes.CDLL(None, use_errno=True)
        previous_subreaper = ctypes.c_int()
        self.assertEqual(libc.prctl(37, ctypes.byref(previous_subreaper), 0, 0, 0), 0)
        self.assertEqual(libc.prctl(36, 1, 0, 0, 0), 0)
        descendant = self.root / 'descendant-pid'
        original_handler = signal.getsignal(signal.SIGALRM)
        original_timer = signal.getitimer(signal.ITIMER_REAL)
        self.assertEqual(original_timer, (0.0, 0.0))

        def timeout(signum, frame):
            raise TimeoutError('descendant fixture exceeded outer test deadline')

        try:
            signal.signal(signal.SIGALRM, timeout)
            for operation in ('ask', 'batch'):
                for mode in ('sleep', 'noise'):
                    with self.subTest(operation=operation, mode=mode):
                        descendant.unlink(missing_ok=True)
                        self.child("sys.stderr.write('discarded fixture\\n');sys.stderr.flush()\n"+
                            "ready_read,ready_write=os.pipe()\nchild=os.fork()\n"+
                            "if child==0:\n"+
                            "    os.close(ready_read)\n"+
                            "    os.close(0);os.close(1)\n"+
                            "    with open("+repr(str(descendant))+",'w') as stream: stream.write(str(os.getpid()))\n"+
                            "    os.write(ready_write,b'x');os.close(ready_write)\n"+
                            ("    time.sleep(30)\n" if mode == 'sleep' else
                             "    while True: os.write(2,b'synthetic-noise'*4096)\n")+
                            "    os._exit(0)\n"+
                            "os.close(ready_write);os.read(ready_read,1);os.close(ready_read)\n"+
                            "print(json.dumps(dict(status='ok',answers={'q':'first'})),flush=True)\n"+
                            # A batch is finalized only after a confirmed stop.
                            "sys.exit(%d)\n" % (1 if operation == 'ask' else daily.worker.STOPPED))
                        signal.setitimer(signal.ITIMER_REAL, 3)
                        before = set(self.session.glob('invocation-*.json'))
                        begin = time.monotonic()
                        reaped = False
                        try:
                            with patch.object(daily, 'CHILD_TIMEOUT_SECONDS', 0.5), \
                                 patch.object(daily, 'CHILD_EXIT_SECONDS', 0.3):
                                results = [self.run_ask()] if operation == 'ask' else \
                                    self.run_batch(self.raw+b'\n'+self.raw)
                            self.assertLess(time.monotonic()-begin, 2)
                            expected = ['unavailable'] if operation == 'ask' else ['ok', 'unavailable']
                            self.assertEqual([r['status'] for r in results], expected)
                            self.assertEqual(results[-1]['reason'], 'worker_unavailable')
                            pid = int(descendant.read_text())
                            exit_info = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
                            self.assertIsNotNone(exit_info)
                            self.assertEqual(exit_info.si_code, os.CLD_KILLED)
                            self.assertEqual(exit_info.si_status, signal.SIGKILL)
                            self.assertEqual(os.waitpid(pid, os.WNOHANG), (pid, signal.SIGKILL))
                            reaped = True
                            with self.assertRaises(ProcessLookupError):
                                os.kill(pid, 0)
                            added = set(self.session.glob('invocation-*.json'))-before
                            records = [json.loads(p.read_bytes()) for p in added]
                            failed = [r for r in records if r['result']['status']=='unavailable']
                            self.assertEqual(len(failed), 1)
                            self.assert_child_reaped()
                            self.assert_no_workers()
                        finally:
                            signal.setitimer(signal.ITIMER_REAL, 0)
                            # Runs even when the assertions or the outer deadline
                            # fail, so a broken implementation cannot hang tests.
                            if descendant.exists() and not reaped:
                                pid = int(descendant.read_text())
                                try:
                                    os.kill(pid, signal.SIGKILL)
                                except ProcessLookupError:
                                    pass
                                try:
                                    os.waitpid(pid, 0)
                                except ChildProcessError:
                                    pass
                            for thread in threading.enumerate():
                                if thread.name in ('judge-stdin', 'judge-stderr'):
                                    thread.join(1)
        finally:
            signal.setitimer(signal.ITIMER_REAL, *original_timer)
            signal.signal(signal.SIGALRM, original_handler)
            self.assertEqual(libc.prctl(36, previous_subreaper.value, 0, 0, 0), 0)

    def test_partial_results_and_malformed_child_output(self):
        for suffix in ("sys.exit(1)\n", "print('{broken',flush=True);time.sleep(30)\n",
                       "sys.stdout.write('x'*1100000);sys.stdout.flush();time.sleep(30)\n"):
            with self.subTest(suffix=suffix):
                self.child("sys.stdin.buffer.read()\nprint(json.dumps(dict(status='ok')),flush=True)\n"+suffix)
                results = self.run_batch(self.raw+b'\n'+self.raw)
                self.assertEqual([r['status'] for r in results], ['unavailable', 'unavailable'])
                self.assertEqual(results[1]['reason'], 'worker_unavailable')
                self.assert_child_reaped()

    def test_noisy_stderr_is_discarded(self):
        self.child("sys.stderr.write('private-body' * 100000)\nsys.exit(1)\n")
        self.assertEqual(self.run_ask()['status'], 'unavailable')
        self.assertEqual(self.run_batch()[0]['status'], 'unavailable')
        self.assertEqual(len(self.records()), 2)
        for record in self.records():
            self.assertNotIn('private-body', json.dumps(record))

    def test_large_normal_core_result_is_accepted_by_both_commands(self):
        document = dict(model='test-model', answers={'q': dict(type='score', score=0, confidence=1,
            probabilities={'0':1, '1':0}, legend={'0':'', '1':'other'})},
            usage=dict(input_tokens=1, output_tokens=1))
        document['answers']['q']['legend']['0'] = 'x'*(65530-len(daily.core.encoded(document)))
        response = daily.core.encoded(document)
        request = dict(state='synthetic', questions={'q': dict(type='score', instructions='Check',
            criteria=[document['answers']['q']['legend']['0'], 'other'])})
        self.assertLessEqual(len(response), 65536)
        self.raw = daily.core.encoded(request)
        opener = Mock()
        opener.open.return_value = BytesIO(response)
        result = daily.worker.ask(self.session, self.raw, backend='local', opener=opener)
        self.assertEqual(result['status'], 'ok')
        output = daily.core.encoded(result)
        self.assertGreater(len(output), 65536)
        # Each wrapper call receives a newly reserved real-core result, rather
        # than replaying the setup call. Compare its complete returned bytes
        # with that new call's real-core saved result.
        self.child("import importlib.util\nfrom io import BytesIO\n"
            "sys.dont_write_bytecode=True\nsys.path.insert(0, "+repr(str(ROOT))+")\nfrom judge import worker as core\ncore.backends.load_snapshot()\n"
            "class Transport:\n    def open(self, request, timeout): return BytesIO("+repr(response)+")\n"
            "for line in sys.stdin.buffer.read().splitlines():\n"
            "    value=core.ask("+repr(str(self.session))+", line, backend='local', opener=Transport())\n"
            "    print(core.encoded(value).decode(),flush=True)\n")
        actual = self.run_ask()
        result = json.loads((self.session/'call-000002.result.json').read_bytes())
        self.assertEqual(result['call'], 2)
        self.assertEqual(result['answers'], document['answers'])
        self.assertGreater(len(daily.core.encoded(result)), 65536)
        self.assertEqual(actual, result)
        actual_batch = self.run_batch()
        result = json.loads((self.session/'call-000003.result.json').read_bytes())
        self.assertEqual(result['call'], 3)
        self.assertEqual(result['answers'], document['answers'])
        self.assertGreater(len(daily.core.encoded(result)), 65536)
        self.assertEqual(actual_batch, [result])

    def test_batch_cli_file_stdin_exit_and_safe_file_read(self):
        from io import StringIO
        expected = dict(status='ok', answers={'q':1})
        requests = self.root / 'requests.jsonl'
        requests.write_bytes(self.raw+b'\n')
        for extra in ([], ['--requests', str(requests)]):
            output = StringIO()
            stdin = type('Input', (), {'buffer':BytesIO(self.raw+b'\n')})()
            with patch.object(daily.sys, 'stdin', stdin), patch.object(daily.sys, 'stdout', output), \
                 patch.object(daily, 'ask_batch', return_value=[expected]*2) as batch:
                code = daily.main(['ask-batch', '--session', str(self.session), *extra])
            self.assertEqual(code, 0)
            self.assertEqual([json.loads(line) for line in output.getvalue().splitlines()], [expected]*2)
            self.assertEqual(batch.call_args.args[1], self.raw+b'\n')
        link = self.root / 'link.jsonl'
        link.symlink_to(requests)
        with self.assertRaises(ValueError):
            daily.read_requests(str(link), daily.core.MAX_BATCH_BYTES)
        # The existing --request reader rejects a directory at fdopen, with OSError.
        with self.assertRaises(IsADirectoryError):
            daily.read_requests(str(self.root), daily.core.MAX_BATCH_BYTES)
        output = StringIO()
        with patch.object(daily.sys, 'stdout', output), \
             patch.object(daily, 'ask_batch', return_value=[dict(status='unavailable',reason='input_invalid')]):
            code = daily.main(['ask-batch', '--session', str(self.session), '--requests', str(requests)])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(output.getvalue())['reason'], 'input_invalid')


@requires_cli
class HttpDailyTests(unittest.TestCase):
    def setUp(self):
        self.root = judge_tmpdir(self, prefix='judge-local-cli-')
        fixture = json.loads((Path(__file__).parent /
                              'fixtures/questions.json').read_bytes())
        self.request = {k: fixture['request'][k] for k in ('state', 'questions')}
        self.document = fixture['response']
        self.raw = daily.core.encoded(self.request)
        self.counter = 0
        self.environment = patch.dict(os.environ, {'API_KEY': 'offline-parent-key', 'JUDGE_CONFIG': os.environ['JUDGE_CONFIG']}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def session(self, backend):
        self.counter += 1
        path = self.root / str(self.counter)
        result = daily.core.init_session(path, 3, time.time()+60, backend)
        self.assertEqual(result['status'], 'ok')
        return path

    def invoke_child(self, path, backend, operation, mode='ok', *, omit_backend=False):
        """Record the actual Popen boundary; only its executable is a test child."""
        stdin_path = path.with_name(path.name+'-stdin')
        expected = daily.core._result('ok', model=daily.core.backends.REGISTRY[backend].MODEL)
        expected.update(answers=self.document['answers'], usage=self.document['usage'], api_calls=1)
        script = ('import json,sys\nfrom pathlib import Path\n'
                  'raw=sys.stdin.buffer.read()\n'
                  f'Path({str(stdin_path)!r}).write_bytes(raw)\n')
        if mode == 'ok':
            script += (f'result=json.loads({json.dumps(expected)!r})\n'
                       'for line in raw.splitlines():\n'
                       '    print(json.dumps(result),flush=True)\n')
        elif mode == 'exit':
            script += "sys.stderr.write('synthetic child failure\\n')\nsys.exit(1)\n"
        elif mode == 'malformed':
            script += "sys.stderr.write('synthetic child failure\\n')\nprint('not json',flush=True)\nsys.exit(1)\n"
        else:
            raise AssertionError('unknown test child mode')
        original_popen = subprocess.Popen
        calls = []

        def launch(command, **kwargs):
            calls.append((command, kwargs.get('env')))
            return original_popen([sys.executable, '-c', script], **kwargs)

        raw = self.raw if operation == 'ask' else self.raw+b'\n'+self.raw+b'\n'
        with patch.object(daily.subprocess, 'Popen', side_effect=launch):
            if omit_backend:
                stdin = type('Input', (), {'buffer': BytesIO(raw)})()
                output = StringIO()
                with patch.object(daily.sys, 'stdin', stdin), redirect_stdout(output):
                    self.assertEqual(daily.main([operation, '--session', str(path)]), 0)
                results = [json.loads(line) for line in output.getvalue().splitlines()]
            else:
                results = ([daily.ask(path, raw, backend)] if operation == 'ask' else
                           daily.ask_batch(path, raw, backend))
        self.assertEqual(len(calls), 1)
        self.assertEqual(stdin_path.read_bytes(), raw)
        self.assertEqual([t.name for t in threading.enumerate()
                          if t.name in ('judge-stdin', 'judge-stderr')], [])
        return results, calls[0], expected

    def test_ask_without_backend_uses_session(self):
        for backend in ('custom', 'local'):
            with self.subTest(backend=backend):
                path = self.session(backend)
                results, (command, environment), expected = self.invoke_child(
                    path, backend, 'ask', omit_backend=True)
                self.assertEqual(command[-5:], ['ask', '--session', str(path), '--backend', backend])
                self.assertEqual('API_KEY' in environment, backend == 'custom')
                self.assertEqual(command[0], sys.executable)
                self.assertEqual(results, [expected])

    def test_local_ask_and_batch_child_env_argv_and_stdin(self):
        for operation in ('ask', 'ask-batch'):
            with self.subTest(operation=operation):
                path = self.session('local')
                results, (command, environment), expected = self.invoke_child(
                    path, 'local', operation)
                self.assertEqual(command, [sys.executable, '-I', '-B', str(ROOT/'judge/worker.py'), '--checked',
                                          operation, '--session', str(path),
                                          '--backend', 'local'])
                self.assertIsInstance(environment, dict)
                self.assertNotIn('API_KEY', environment)
                self.assertEqual(os.environ['API_KEY'], 'offline-parent-key')
                self.assertEqual(results, [expected]*(1 if operation == 'ask' else 2))
                records = [json.loads(p.read_bytes()) for p in path.glob('invocation-*.json')]
                self.assertEqual(len(records), len(results))
                for record in records:
                    self.assertEqual(record['status'], 'finished')
                    self.assertEqual(record['result'], expected)

    def test_local_child_failures_are_recorded(self):
        for operation in ('ask', 'ask-batch'):
            for mode in ('exit', 'malformed'):
                with self.subTest(operation=operation, mode=mode):
                    path = self.session('local')
                    results, (_, environment), _ = self.invoke_child(
                        path, 'local', operation, mode)
                    self.assertNotIn('API_KEY', environment)
                    self.assertEqual([r['status'] for r in results],
                                     ['unavailable']*(1 if operation == 'ask' else 2))
                    self.assertEqual([r['reason'] for r in results],
                                     ['worker_unavailable']*len(results))
                    records = [json.loads(p.read_bytes()) for p in path.glob('invocation-*.json')]
                    self.assertEqual(len(records), len(results))
                    for record in records:
                        if operation == 'ask-batch':
                            self.assertEqual(record['status'], 'started')
                        else:
                            self.assertEqual(record['status'], 'finished')
                            self.assertEqual(record['result']['reason'], 'worker_unavailable')


@requires_cli
class StartFailureStageTests(unittest.TestCase):
    def setUp(self):
        judge_tmpdir(self)

    LEAK = 'leak-fragment-9f3a/secret-path'

    def run_start(self, *extra):
        output = StringIO()
        with redirect_stdout(output):
            status = daily.main(['start', *(extra or ('--backend', 'local'))])
        text = output.getvalue()
        return status, json.loads(text), text

    def assert_no_leak(self, text):
        for fragment in (self.LEAK, 'leak-fragment', 'Errno', 'errno', 'Permission denied', 'Traceback'):
            self.assertNotIn(fragment, text)

    def test_mkdtemp_oserror_is_state_dir_unavailable(self):
        error = OSError(13, 'Permission denied', self.LEAK)
        with patch.object(daily.tempfile, 'mkdtemp', side_effect=error):
            status, result, text = self.run_start()
        self.assertEqual((status, result['status'], result['reason']),
                         (2, 'unavailable', 'state_dir_unavailable'))
        self.assert_no_leak(text)

    def test_mkdtemp_non_oserror_stays_local_operation_failed(self):
        with patch.object(daily.tempfile, 'mkdtemp', side_effect=RuntimeError(self.LEAK)):
            status, result, text = self.run_start()
        self.assertEqual((status, result['reason']), (2, 'local_operation_failed'))
        self.assert_no_leak(text)

    def test_backend_resolution_failure_is_backend_unavailable(self):
        for error in (RuntimeError(self.LEAK), OSError(5, 'io', self.LEAK),
                      ValueError(self.LEAK), ValueError('not_a_core_reason')):
            with self.subTest(error=repr(error)):
                with patch.object(daily.core.backends, 'resolve_by_name',
                                  side_effect=error), \
                        patch.object(daily.tempfile, 'mkdtemp') as mkdtemp:
                    status, result, text = self.run_start()
                self.assertEqual((status, result['reason']), (2, 'backend_unavailable'))
                self.assert_no_leak(text)
                mkdtemp.assert_not_called()

    def test_core_reason_from_resolution_is_kept(self):
        with patch.object(daily.core.backends, 'resolve_by_name',
                          side_effect=ValueError('input_invalid')), \
                patch.object(daily.tempfile, 'mkdtemp') as mkdtemp:
            status, result, _ = self.run_start()
        self.assertEqual((status, result['reason']), (2, 'input_invalid'))
        mkdtemp.assert_not_called()

    def test_unknown_backend_name_stays_input_invalid(self):
        with patch.object(daily.tempfile, 'mkdtemp') as mkdtemp:
            status, result, _ = self.run_start('--backend', 'no-such-backend-451')
        self.assertEqual((status, result['reason']), (2, 'input_invalid'))
        mkdtemp.assert_not_called()

    def test_init_io_failure_after_mkdtemp_is_persistence_failed(self):
        parents = []
        real = tempfile.mkdtemp

        def recording(*args, **kwargs):
            parents.append(real(*args, **kwargs))
            return parents[-1]

        error = PermissionError(13, 'Permission denied', self.LEAK)
        try:
            with patch.object(daily.tempfile, 'mkdtemp', side_effect=recording), \
                    patch.object(Path, 'mkdir', side_effect=error):
                status, result, text = self.run_start()
        finally:
            for parent in parents:
                shutil.rmtree(parent)
        self.assertEqual(len(parents), 1)
        self.assertEqual((status, result['reason']), (2, 'persistence_failed'))
        self.assert_no_leak(text)
        self.assertNotIn(parents[0], text)


if __name__ == '__main__':
    unittest.main()
