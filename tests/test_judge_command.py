"""Offline command adapters, saved results, and the public judge entry points."""
from contextlib import redirect_stdout
from io import StringIO
import signal
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from judge_tmpdir import judge_tmpdir, requires_cli
from test_judge_cli import ROOT, daily
from test_judge_core import FakeOpener
import test_judge_sets as builder_tests

core = daily.core


FAKE = r'''
import json
import os
from pathlib import Path
import subprocess
import sys
import time

mode, *args = json.loads(os.environ['TEST_MODE'])
capture = sys.argv[1]
assert os.environ['API_KEY'] == 'synthetic-parent-key'
assert '_JUDGE_WORKER_CONFIG' not in os.environ
capture = Path(capture)
if mode == 'sleep':
    import fcntl
    lock = capture.with_suffix('.leader').open('w')
    fcntl.flock(lock, fcntl.LOCK_EX)
    child = subprocess.Popen([sys.executable, '-c', """
import fcntl, pathlib, sys, time
lock = pathlib.Path(sys.argv[1]).open('w')
fcntl.flock(lock, fcntl.LOCK_EX)
print('ready', flush=True)
time.sleep(20)
""", str(capture.with_suffix('.child'))], stdout=subprocess.PIPE)
    assert child.stdout.readline()
    capture.write_text(json.dumps([os.getppid(), os.getpid()]))
    time.sleep(20)
if mode == 'overflow':
    sys.stdout.buffer.write(b'x' * int(args[0]))
    sys.stdout.buffer.flush()
    time.sleep(10)
if mode == 'closed_pipes':
    capture.write_text(json.dumps([os.getpid()]))
    for fd in (0, 1, 2):
        os.close(fd)
    time.sleep(10)
if mode == 'exited_leader':
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'])
    capture.write_text(json.dumps([os.getpid(), child.pid]))
    sys.exit(0)

# stderr can fill a pipe before the CLI starts reading a large request.
sys.stderr.buffer.write(b'fake-stderr-body\n' * 20000)
raw = sys.stdin.buffer.read()
capture.write_bytes(raw)
assert raw.endswith(b'\n') and raw.count(b'\n') == 1
wire = json.loads(raw)
assert set(wire) == {'model', 'state', 'questions'}
assert wire['model'] == 'test-command' and isinstance(wire['state'], str)
if mode == 'error':
    print(json.dumps(dict(reason=args[0], details='fake-error-details')))
    sys.exit(1)
if mode == 'broken':
    print('invalid JSON')
    sys.exit(int(args[0]))

answers = {}
for qid, question in wire['questions'].items():
    if question['type'] == 'noul':
        answers[qid] = dict(noul=0.75)
    elif question['type'] == 'choice':
        choices = question['criteria']
        choice = next((key for key in ('consistent', 'full', 'actual') if key in choices),
                      sorted(choices)[0])
        answers[qid] = dict(choice=choice, confidence=0.7,
                            probabilities={key: float(key == choice) for key in choices})
    else:
        answers[qid] = dict(score=0.5, confidence=0.2)
        if mode != 'no_probabilities':
            answers[qid]['probabilities'] = {'0': 0.5, '1': 0.5}
        answers[qid]['legend'] = dict(enumerate(question['criteria']))
    answers[qid]['type'] = question['type']
reply = dict(model='wrong-model' if mode == 'wrong_model' else wire['model'],
             answers=answers, usage=dict(input_tokens=int(args[0]) if args else 21, output_tokens=3))
if mode == 'missing_type':
    del answers['ready']['type']
if mode == 'missing_legend':
    del answers['quality']['legend']
if mode == 'two_documents':
    print(json.dumps(reply))
print(json.dumps(reply, indent=2))
'''


@requires_cli
class CommandTests(unittest.TestCase):
    def setUp(self):
        self.root = judge_tmpdir(self, prefix='judge-command-')
        self.fake = self.root / 'fake command.py'
        self.fake.write_text(FAKE)
        self.capture = self.root / 'captured'
        self.session = self.root / 'session'
        config = json.loads(Path(os.environ['JUDGE_CONFIG']).read_text())
        config['custom']['command'] = [sys.executable, '-B', str(self.fake), str(self.capture)]
        path = self.root / 'backends.json'
        path.write_bytes(core.encoded(config))
        core.backends.load(path)
        self.backend = core.backends.REGISTRY['custom']
        self.assertEqual(core.init_session(self.session, 40, time.time() + 3600, 'custom')['status'], 'ok')
        self.request = dict(state={'weather': ['snow', 'sun'], 'time': 9}, questions={
            'ready': dict(type='noul', instructions='Ready?'),
            'day': dict(type='choice', instructions='Which day?', criteria={'a': 'Monday', 'b': 'Tuesday'}),
            'quality': dict(type='score', instructions='How clear?', criteria=['Low', 'High']),
        })
        environment = patch.dict(os.environ, {'HOME': str(self.root), 'JUDGE_CONFIG': str(path), 'PATH': os.defpath,
                                              'API_KEY': 'synthetic-parent-key'}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.set_command('ok')

    def set_command(self, mode, *args):
        os.environ['TEST_MODE'] = json.dumps([mode, *args])

    def run_cli(self, entry, *args, raw=None, exit_code=0, stderr=b''):
        response = subprocess.run([sys.executable, '-B', str(ROOT / entry if entry == 'judge/worker.py' else ROOT / 'bin' / entry), *args],
                                  input=raw, capture_output=True, timeout=10)
        self.assertEqual(response.stderr, stderr)
        self.assertEqual(response.returncode, exit_code, response.stdout)
        return [json.loads(line) for line in response.stdout.splitlines()]

    def ask(self, request=None, session=None):
        return daily.worker.ask(session or self.session, request or self.request, backend=self.backend.NAME)

    def assessment(self):
        return dict(schema=1, work_id='00000000-0000-4000-8000-000000000001',
                    purpose='command-test', revision=dict(contract=1, plan=None, stage=None),
                    request=self.request)

    def start(self, *args):
        parent = self.root / 'started'
        parent.mkdir(mode=0o700)
        output = StringIO()
        with patch.object(daily.tempfile, 'mkdtemp', return_value=str(parent)), redirect_stdout(output):
            self.assertEqual(daily.main(['start', *args]), 0)
        return json.loads(output.getvalue())['session']

    def test_start_uses_environment(self):
        os.environ['JUDGE_BACKEND'] = self.backend.NAME
        session = self.start()
        config, _ = daily.ledger(Path(session))
        self.assertEqual((config['model'], config['endpoint']), ('test-command', self.backend.ENDPOINT))
        self.assertEqual(daily.auth_check(session), dict(status='ok', auth='not_required'))
        self.assertFalse(self.capture.exists())
        result = daily.ask(session, core.encoded(self.request))
        self.assertEqual((result['status'], result['model']), ('ok', self.backend.MODEL))
        self.assertEqual(json.loads(self.capture.read_bytes())['model'], self.backend.MODEL)

    def test_worker_limits(self):
        for calls, hours in ((501, 1), (1, 25)):
            with self.subTest(calls=calls):
                path = self.root / str(calls)
                self.run_cli('judge/worker.py', 'init', '--backend', 'custom', '--session', str(path),
                             '--max-calls', str(calls), '--deadline', str(time.time()+3600*hours), exit_code=2)
                self.assertFalse(path.exists())

    def test_interrupt_stops_adapter_and_descendant(self):
        for operation in ('ask', 'assess-set'):
            for sig in (signal.SIGINT, signal.SIGTERM):
                with self.subTest(operation=operation, sig=sig):
                    self.interrupt(operation, sig)

    def test_stop_before_worker_is_ready_and_second_signal_during_cleanup(self):
        command = daily.core_command(self.session, self.backend, 'ask')
        confirmed = []
        kill = os.kill
        def interrupt(identity):
            kill(os.getpid(), signal.SIGINT)
        def second_signal(pid, sig):
            kill(pid, sig)
            kill(os.getpid(), signal.SIGINT)
        with patch.object(os, 'kill', side_effect=second_signal) as send, \
             self.assertRaises(SystemExit):
            daily.run_child(command, core.encoded(self.request),
                            env=core.backends.worker_environment(self.backend),
                            on_spawn=interrupt, on_terminated=lambda: confirmed.append(True))
        self.assertEqual(send.call_args.args[1], signal.SIGTERM)
        self.assertEqual(confirmed, [True])
        self.assertFalse(self.capture.exists())
        self.assertEqual(daily.status(self.session)['reserved'], 0)

    def test_stop_during_adapter_spawn_is_deferred_until_cleanup(self):
        worker = daily.worker
        launch = subprocess.Popen
        processes = []

        def interrupt_spawn(*args, **kwargs):
            proc = launch(*args, **kwargs)
            processes.append(proc)
            worker._stop(signal.SIGTERM, None)
            return proc

        with patch.object(worker, '_stopping', False), patch.object(subprocess, 'Popen', interrupt_spawn):
            result = self.ask()
        self.assertEqual(result['reason'], 'timeout')
        self.assertEqual(processes[0].returncode, -signal.SIGKILL)
        with self.assertRaises(ChildProcessError):
            os.waitpid(processes[0].pid, os.WNOHANG)

    def test_killed_worker_blocks_resume(self):
        self.interrupt('assess-set', signal.SIGKILL)

    def interrupt(self, operation, sig):
        self.set_command('sleep')
        self.capture.unlink(missing_ok=True)
        args = [sys.executable, '-B', str(ROOT / 'bin/judge'), operation, '--session', str(self.session)]
        if operation == 'assess-set':
            fixture = builder_tests.JudgeSetTests()
            fixture.setup_inputs()
            path = daily.sets.build(core, fixture.snapshot, fixture.units, self.root / sig.name, 'custom')['set']
            args += ['--set', path]
        with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as cli:
            cli.stdin.write(core.encoded(self.request))
            cli.stdin.close()
            cli.stdin = None
            deadline = time.monotonic()+5
            while not self.capture.exists() or not self.capture.stat().st_size:
                if cli.poll() is not None or time.monotonic() > deadline:
                    cli.kill()
                    self.fail(cli.communicate())
                time.sleep(0.01)
            worker, leader = json.loads(self.capture.read_bytes())
            try:
                os.kill(worker if sig == signal.SIGKILL else cli.pid, sig)
                output, _ = cli.communicate(timeout=8)
                self.assertNotEqual(cli.returncode, 0)
                if sig == signal.SIGKILL:
                    result = json.loads(output)
                    self.assertEqual(result['reason'], 'execution_unconfirmed')
                    retry, = self.run_cli('judge', *args[3:], '--resume-set-run', result['set_run_id'],
                                          '--reassess-request', 'request-0001', exit_code=2)
                    self.assertEqual(retry['reason'], 'execution_unconfirmed')
                    return
                self.assertEqual(cli.returncode, 128 + sig)
                for suffix in ('.child', '.leader'):
                    with self.capture.with_suffix(suffix).open() as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if operation == 'assess-set':
                    runs = [json.loads(file.read_bytes()) for file in self.session.glob('set-*.json')]
                    run, = [r for r in runs if r['set_path'] == str(path)]
                    self.assertTrue(all(d['terminated'] for d in run['dispatches'].values()))
                    report, = self.run_cli('judge', 'check-set', *args[4:], '--set-run-id',
                                           run['set_run_id'], exit_code=2)
                    self.assertEqual(report['reason'], 'set_incomplete')
                    unit = report['units']['u0']
                    self.assertEqual(unit['match'], 'dispatched')
                    self.set_command('ok')
                    self.run_cli('judge', *args[3:], '--resume-set-run', run['set_run_id'],
                                 '--reassess-request', unit['request_id'])
            finally:
                try:
                    os.killpg(leader, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_core_init_command(self):
        session = str(self.root / 'init')
        result, = self.run_cli('judge/worker.py', 'init', '--backend', self.backend.NAME, '--session', session, '--max-calls', '1',
                               '--deadline', str(time.time() + 3600))
        self.assertEqual(result['model'], self.backend.MODEL)
        self.assertEqual(daily.ledger(Path(session))[0]['endpoint'], self.backend.ENDPOINT)

    def test_public_ask_uses_backend_from_start(self):
        os.environ['JUDGE_BACKEND'] = 'local'
        session = self.start('--backend', self.backend.NAME)
        result, = self.run_cli('judge', 'ask', '--session', session, raw=core.encoded(self.request))
        self.assertEqual((result['status'], result['model'], result['call']), ('ok', self.backend.MODEL, 1))
        self.assertEqual(json.loads(self.capture.read_bytes())['model'], self.backend.MODEL)

    def test_public_ask_keeps_explicit_backend_mismatch(self):
        result, = self.run_cli('judge', 'ask', '--session', str(self.session), '--backend', 'local',
                               raw=core.encoded(self.request), exit_code=2,
                               stderr=b'judge: session_invalid file=config.json check=backend\n')
        self.assertEqual((result['reason'], result['model'], result['api_calls']),
                         ('session_invalid', core.backends.REGISTRY['local'].MODEL, 0))
        self.assertEqual(daily.status(self.session)['reserved'], 0)
        self.assertFalse(self.capture.exists())

    def test_public_ask_matches_local_record_format(self):
        config, _ = daily.ledger(self.session)
        self.assertEqual((config['model'], config['endpoint']), ('test-command', self.backend.ENDPOINT))
        auth, = self.run_cli('judge', 'auth-check', '--session', str(self.session))
        self.assertEqual(auth, {'status': 'ok', 'auth': 'not_required'})
        result, = self.run_cli('judge', 'ask', '--session', str(self.session), '--backend', self.backend.NAME,
                               raw=core.encoded(self.request))
        wire = json.loads((self.session / 'call-000001.request.json').read_bytes())
        self.assertEqual(wire, dict(model=self.backend.MODEL, state=core.encoded(self.request['state']).decode(),
                                    questions=self.request['questions']))
        self.assertEqual(json.loads(self.capture.read_bytes()), wire)
        self.assertEqual(json.loads((self.session / 'call-000001.result.json').read_bytes()), result)
        self.assertEqual(os.environ['API_KEY'], 'synthetic-parent-key')
        invocation = next(self.session.glob('invocation-*.json')).read_text()
        for discarded in ('fake-stderr-body', 'synthetic-parent-key'):
            self.assertNotIn(discarded, invocation)

        local = self.root / 'local'
        core.init_session(local, 2, time.time() + 3600, backend='local')
        document = dict(model=core.backends.REGISTRY['local'].MODEL, usage={'input_tokens': 21, 'output_tokens': 3}, answers={
            'ready': dict(type='noul', noul=0.75),
            'day': dict(type='choice', choice='a', confidence=0.7, probabilities={'a': 1.0, 'b': 0.0}),
            'quality': dict(type='score', score=0.5, confidence=0.2, probabilities={'0': 0.5, '1': 0.5},
                            legend={'0': 'Low', '1': 'High'}),
        })
        daily.worker.ask(local, self.request, backend='local', opener=FakeOpener(core.encoded(document)))
        local_wire = json.loads((local / 'call-000001.request.json').read_bytes())
        self.assertEqual(wire, dict(local_wire, model=self.backend.MODEL))
        local_result = json.loads((local / 'call-000001.result.json').read_bytes())
        self.assertEqual(result, dict(local_result, model=self.backend.MODEL,
                                      elapsed_seconds=result['elapsed_seconds']))

    def test_public_batch_starts_one_command_process_per_valid_line(self):
        raw = core.encoded(self.request)
        results = self.run_cli('judge', 'ask-batch', '--session', str(self.session),
                               raw=raw + b'\n{broken\n' + raw + b'\n', exit_code=2)
        self.assertEqual([(row['status'], row.get('call')) for row in results],
                         [('ok', 1), ('unavailable', None), ('ok', 2)])
        self.assertEqual(results[1]['reason'], 'input_invalid')
        self.assertEqual(daily.status(self.session)['usage'], {'input_tokens': 42, 'output_tokens': 6})

    def test_cli_accepts_0644_assessment_in_git_worktree(self):
        work = self.root / 'work'
        subprocess.run(['git', 'init', '-q', work], check=True)
        work.chmod(0o755)
        assessment = work / 'assessment.json'
        assessment.write_bytes(core.encoded(self.assessment()))
        assessment.chmod(0o644)
        result, = self.run_cli('judge', 'assess', '--session', self.session,
                               '--assessment', assessment)
        self.assertEqual(result['status'], 'ok')

    def test_public_assess_and_check_use_session_backend(self):
        assessment = self.root / 'assessment.json'
        assessment.write_bytes(core.encoded(self.assessment()))
        flags = ('--session', str(self.session), '--assessment', str(assessment))
        result, = self.run_cli('judge', 'assess', *flags)
        self.assertEqual((result['status'], result['model']), ('ok', self.backend.MODEL))
        receipt = self.root / 'receipt.json'
        receipt.write_bytes(core.encoded(result['receipt']))
        checked, = self.run_cli('judge', 'check', *flags, '--run-id', result['run_id'],
                                '--receipt', str(receipt))
        self.assertEqual(checked['status'], 'ok')
        self.assertEqual(checked['result']['model'], self.backend.MODEL)

    def test_internal_assess_batch_uses_session_backend(self):
        target = dict(run_id='00000000-0000-4000-8000-000000000002', assessment=self.assessment())
        result, = self.run_cli('judge/worker.py', 'assess-batch', '--session', str(self.session),
                               raw=core.encoded(target) + b'\n')
        self.assertEqual((result['status'], result['model'], result['call']), ('ok', self.backend.MODEL, 1))

    def test_success_payload_errors_and_raw_evidence(self):
        for i, (mode, reason, args) in enumerate((
                ('missing_type', 'response_invalid', ()),
                ('missing_legend', 'response_invalid', ()),
                ('two_documents', 'response_invalid', ()),
                ('no_probabilities', 'response_invalid', ()),
                ('wrong_model', 'model_mismatch', ()),
                ('broken', 'response_invalid', (0,))), 1):
            with self.subTest(mode=mode):
                self.set_command(mode, *args)
                result = self.ask()
                self.assertEqual((result['reason'], result['api_calls'], result['usage']), (reason, 1, None))
                raw = self.session / f'call-{i:06d}.raw.json'
                self.assertTrue(raw.is_file())
                self.assertNotIn(b'fake-stderr-body', raw.read_bytes())

    def test_command_failure_codes_are_fixed_and_error_bodies_are_discarded(self):
        for code in ('auth_unavailable', 'timeout', 'future_code'):
            reason = 'provider_failed'
            with self.subTest(code=code):
                self.set_command('error', code)
                result = self.ask()
                self.assertEqual((result['reason'], result['api_calls'], result['usage']), (reason, 1, None))
        self.set_command('broken', 1)
        self.assertEqual(self.ask()['reason'], 'provider_failed')
        self.assertEqual(list(self.session.glob('*.raw.json')), [])
        for path in self.session.glob('call-*.result.json'):
            self.assertNotIn(b'fake-error-details', path.read_bytes())
            self.assertNotIn(b'fake-stderr-body', path.read_bytes())

    def test_spawn_failure_does_not_count_as_sent(self):
        with patch.object(daily.worker.subprocess, 'Popen', side_effect=FileNotFoundError):
            result = self.ask()
        self.assertEqual((result['reason'], result['api_calls']), ('transport_unavailable', 0))
        self.assertEqual(daily.status(self.session)['reserved'], 1)
        self.assertFalse(self.capture.exists())

    def test_usage_bounds_follow_the_same_decoded_context_threshold(self):
        question = {'q': self.request['questions']['ready']}
        threshold = 32768 - len(core.encoded(question))
        for size, tokens, reason in ((threshold, 65536, None), (threshold, 65537, 'response_invalid'),
                                    (threshold + 1, 262144, None), (threshold + 1, 262145, 'response_invalid')):
            with self.subTest(size=size, tokens=tokens):
                self.set_command('ok', tokens)
                result = self.ask({'state': 'a' * size, 'questions': question})
                self.assertEqual(result['reason'], reason)
                if reason is None:
                    self.assertEqual(result['usage']['input_tokens'], tokens)

    def test_session_deadline_uses_backend_time_before_reservation_or_spawn(self):
        short = self.root / 'short'
        core.init_session(short, 10, time.time() + 15, self.backend.NAME)
        for result in (self.ask(session=short), daily.ask(short, core.encoded(self.request), self.backend.NAME)):
            self.assertEqual((result['reason'], result['api_calls']), ('deadline_exceeded', 0))
            self.assertNotIn('call', result)
        self.assertEqual(daily.status(short)['reserved'], 0)
        self.assertFalse(self.capture.exists())

    def test_timeout_covers_open_pipes_and_wait_and_stops_the_group(self):
        for mode in ('closed_pipes', 'exited_leader'):
            with self.subTest(mode=mode), patch.object(self.backend, 'TIMEOUT_SECONDS', 0.8):
                self.set_command(mode)
                start = time.monotonic()
                result = self.ask()
                self.assertEqual((result['reason'], result['api_calls']), ('timeout', 1))
                self.assertLess(time.monotonic() - start, 3)
                pid, *children = json.loads(self.capture.read_bytes())
                with self.assertRaises(ChildProcessError):
                    os.waitpid(pid, os.WNOHANG)
                for child in children:
                    limit = time.monotonic() + 1
                    while time.monotonic() < limit:
                        try:
                            os.kill(child, 0)
                        except ProcessLookupError:
                            break
                        if sys.platform == 'linux':
                            # The orphan may remain a zombie until init reaps it.
                            try:
                                stat = Path(f'/proc/{child}/stat').read_text()
                            except FileNotFoundError:
                                break
                            if stat.rsplit(')', 1)[1].split()[0] == 'Z':
                                break
                        time.sleep(0.01)
                    else:
                        self.fail('CLI descendant is still running')

    def test_stdout_cap_interrupts_child_while_stdin_is_still_pending(self):
        self.set_command('overflow', core.MAX_RESPONSE_BYTES + 1)
        request = dict(self.request, state='x' * 200000)
        start = time.monotonic()
        result = self.ask(request)
        self.assertEqual((result['reason'], result['api_calls']), ('response_invalid', 1))
        self.assertLess(time.monotonic() - start, 3)
        self.assertFalse((self.session / 'call-000001.raw.json').exists())

    def test_command_identity_excludes_arguments(self):
        config, _ = daily.ledger(self.session)
        self.assertRegex(config['endpoint'], r'^command:[0-9a-f]{64}$')
        for path in self.session.iterdir():
            self.assertNotIn(str(self.fake).encode(), path.read_bytes())

    def test_build_set_selects_local_session_and_rejects_conflicting_flags(self):
        fixture = builder_tests.JudgeSetTests()
        fixture.setup_inputs()
        self.addCleanup(fixture.doCleanups)
        for name in ('snapshot', 'units'):
            (self.root / name).write_bytes(core.encoded(getattr(fixture, name)))
        session = self.start('--backend', 'local')
        args = ('build-set', '--session', session, '--snapshot', str(self.root / 'snapshot'),
                '--units', str(self.root / 'units'), '--output-dir', str(self.root / 'set'))
        rejected, = self.run_cli('judge', *args, '--backend', self.backend.NAME, exit_code=2)
        self.assertEqual(rejected['reason'], 'input_invalid')
        nested = Path(session) / 'set'
        self.run_cli('judge', *args[:-1], str(nested), exit_code=2)
        self.assertFalse(nested.exists())
        built, = self.run_cli('judge', *args)
        self.assertEqual(json.loads(Path(built['set']).read_bytes())['backend'], 'local')
        self.assertEqual(daily.status(session)['reserved'], 0)

    def test_public_set_can_build_assess_and_check_command_records(self):
        fixture = builder_tests.JudgeSetTests()
        fixture.setup_inputs()
        self.addCleanup(fixture.doCleanups)
        snapshot = self.root / 'snapshot.json'
        units = self.root / 'units.json'
        snapshot.write_bytes(core.encoded(fixture.snapshot))
        units.write_bytes(core.encoded(fixture.units))
        definition, = self.run_cli('judge', 'build-set', '--backend', self.backend.NAME,
                                   '--snapshot', str(snapshot), '--units', str(units),
                                   '--output-dir', str(self.root / 'set'))
        self.assertEqual(json.loads(Path(definition['set']).read_bytes())['backend'], self.backend.NAME)
        flags = ('--session', str(self.session), '--set', definition['set'])
        mismatch, = self.run_cli('judge', 'assess-set', *flags, '--backend', 'local', exit_code=2)
        self.assertEqual(mismatch['reason'], 'target_mismatch')
        self.assertEqual(daily.status(self.session)['reserved'], 0)
        result, = self.run_cli('judge', 'assess-set', *flags)
        receipt = self.root / 'receipt.json'
        receipt.write_bytes(core.encoded(result['receipt']))
        flags += ('--set-run-id', result['set_run_id'], '--receipt', str(receipt))
        checked, = self.run_cli('judge', 'check-set', *flags)
        self.assertTrue(checked['execution_complete'])
        self.assertTrue(checked['coverage_complete'])
        mismatch, = self.run_cli('judge', 'check-set', *flags, '--backend', 'local', exit_code=2)
        self.assertEqual(mismatch['reason'], 'target_mismatch')
