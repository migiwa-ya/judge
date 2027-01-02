"""Exercise a vendored copy in a fresh interpreter without the CLI."""
from contextlib import redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import unittest
import uuid

from unittest.mock import Mock, patch

from judge_tmpdir import judge_tmpdir, requires_cli
from test_judge_cli import ROOT, daily
import test_judge_sets as builder


def vendored():
    import os
    if hasattr(os, 'waitid'):
        del os.waitid
    import sys
    from pathlib import Path
    from host.vendor import judge
    from host.vendor.judge import backends, core, gate

    class Backend(backends.QuestionFormat):
        NAME = 'offline'
        MODEL = 'local-test'
        ENDPOINT = 'broker:test'
        TIMEOUT_SECONDS = 45

    proofs = []

    def send(session, binding, wire):
        n = len(proofs) + 1
        assert session == path.name
        assert core.strict_json((path / f'call-{n:06d}.binding.json').read_bytes()) == binding
        assert core.strict_json((path / 'journal.jsonl').read_bytes().splitlines()[-1])['call'] == n
        assert wire['model'] == Backend.MODEL
        response = dict(model=Backend.MODEL, usage=dict(input_tokens=1, output_tokens=2),
                        answers={q: dict(type='noul', noul=0.5) for q in wire['questions']})
        proofs.append(judge.proof(session, binding, response))
        return response

    root = Path.cwd() / 'private'
    api = judge.Session(root, Backend, send)
    path = Path(api.start()['session'])
    snapshot, units = core.strict_json(sys.stdin.buffer.read())
    run_id = snapshot['work_id']
    assessment = dict(schema=1, work_id=run_id, purpose='test', revision=snapshot['revision'],
                      request=dict(state='test', questions={'q': dict(type='noul', instructions='ok?')}))
    result = api.assess(path, assessment, run_id)
    assert result['status'] == 'ok' and result['run_id'] == run_id, result
    checked = api.check(path, run_id, assessment, result['receipt'])
    assert checked['proof'] == proofs[0] and proofs[0]['set_run_id'] is None
    policy = dict(schema=1, rules={'q': dict(type='noul', pass_min=0.5)})
    report = api.gate(path, run_id, assessment, result['receipt'], policy)
    assert report['verdict'] == 'pass' and report['items']['q']['value'] == 0.5
    assert api.gate(path, run_id, assessment, None, policy)['verdict'] is None
    assert api.gate(path, run_id, assessment, result['receipt'], {})['reason'] == 'policy_invalid'
    assert len(proofs) == api.status(path)['reserved'] == 1
    parent = root / 'sets' / 'work'
    parent.parent.mkdir(mode=0o700)
    parent.mkdir(mode=0o700)
    manifest = api.build_set(snapshot, units, parent / 'output')['set']
    run = api.assess_set(path, manifest)
    assert run['status'] == 'ok', run
    checked = api.check_set(path, manifest, run['set_run_id'], run['receipt'])
    assert checked['status'] == 'ok' and checked['proofs'] == proofs[1:], checked
    for unit in units['units']:
        rules = {q: dict(type='noul', pass_min=0.6) for q in unit['questions']}
        policy = gate.validate_policy(dict(schema=1, rules=rules), unit['questions'])
        verdict, items = gate.apply_policy(policy, checked['units'][unit['id']]['answers'])
        assert verdict == 'undetermined' and items.keys() == rules.keys()
    assert len(proofs) == 3 and all(p['set_run_id'] == run['set_run_id'] for p in proofs[1:])
    history = core.strict_json((path / ('set-' + run['set_run_id'] + '.json')).read_bytes())
    assert len(history['dispatches']) == 2 and api.status(path)['reserved'] == 3
    assert not {'urllib.request', 'http', 'subprocess', 'host.vendor.judge.worker', 'judge'} & sys.modules.keys()


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.root = judge_tmpdir(self)

    def test_empty_git_directory_allows_start_and_status(self):
        from judge import Session
        marker = self.root / '.git'
        marker.mkdir(mode=0o555)
        api = Session(self.root, daily.core.backends.REGISTRY['custom'], self.fail)
        result = api.start()
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(api.status(result['session'])['max_calls'], 500)
        with patch.object(os, 'scandir', side_effect=PermissionError), redirect_stderr(StringIO()):
            with self.assertRaisesRegex(ValueError, 'session_invalid'):
                api.status(result['session'])

    def test_git_file_and_link_to_empty_directory_rejected(self):
        marker = self.root / '.git'
        marker.write_text('gitdir: /repo/worktrees/example')
        empty = self.root / 'empty'
        empty.mkdir()
        for kind in ('file', 'symlink'):
            if kind == 'symlink':
                marker.unlink()
                marker.symlink_to(empty)
            with self.subTest(kind=kind), redirect_stderr(StringIO()) as err:
                result = daily.core.init_session(self.root / 'session', 1, time.time()+600, backend='custom')
                self.assertEqual(result['reason'], 'session_invalid')
                self.assertIn('check=git_marker', err.getvalue())

    def test_vendored(self):
        import inspect
        source = ROOT / 'judge'
        target = self.root / 'host/vendor/judge'
        target.mkdir(parents=True)
        for name in json.loads((source / 'embed.json').read_text()):
            self.assertEqual(Path(name).name, name)
            self.assertNotRegex(name, r'(?i)cli_backends|worker\.py')
            copied = shutil.copyfile(source / name, target / name)
            self.assertNotRegex(copied.read_text(), r'(?i)cli_backends|worker\.py', name)
        builder.JudgeSetTests.setup_inputs(self)
        self.units['units'][0]['evidence_ids'].append('surrounding')
        proc = subprocess.run([sys.executable, '-B', '-S', '-c', inspect.getsource(vendored) + '\nvendored()'],
                              cwd=self.root, capture_output=True, timeout=10,
                              input=json.dumps([self.snapshot, self.units]).encode())
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())

    @requires_cli
    def test_cli_diagnostic(self):
        path = self.root / 'PRIVATE'
        daily.core.init_session(path, 1, time.time()+600, backend='custom')
        (path / 'journal.jsonl').chmod(0o644)
        proc = subprocess.run([ROOT/'bin/judge', 'status', '--session', path], capture_output=True)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stderr, b'judge: session_invalid file=journal.jsonl check=mode expected=0600 actual=0644\n')
        self.assertNotIn(b'PRIVATE', proc.stdout)

    def test_collision_stops_before_reservation(self):
        from judge import Session
        send = Mock()
        api = Session(self.root, daily.core.backends.REGISTRY['custom'], send)
        path = Path(api.start()['session'])
        result_file = path / 'call-000001.result.json'
        daily.core._create(result_file, b'SECRET')
        assessment = dict(schema=1, work_id=str(uuid.uuid4()), purpose='test',
                          revision=dict(contract=1, plan=None, stage=None),
                          request=dict(state='SECRET', questions={'q': dict(type='noul', instructions='ok?')}))
        with redirect_stderr(StringIO()) as err:
            result = api.assess(path, assessment)
        self.assertEqual(err.getvalue(), 'judge: session_invalid file=call-000001.result.json check=collision\n')
        self.assertEqual(result['api_calls'], 0)
        self.assertEqual(result_file.read_bytes(), b'SECRET')
        self.assertFalse((path / 'call-000001.request.json').exists())
        self.assertEqual(api.status(path)['reserved'], 0)
        send.assert_not_called()

    def test_embedded_diagnostics(self):
        from judge import Session
        api = Session(self.root, daily.core.backends.REGISTRY['custom'], self.fail)
        path = Path(api.start()['session'])
        private = self.root / 'PRIVATE'
        private.write_text('SECRET')
        private.chmod(0o644)
        with redirect_stderr(StringIO()) as err, self.assertRaises(ValueError):
            api.read_input(private, 'assessment')
        self.assertEqual(err.getvalue(), 'judge: session_invalid input=assessment check=mode expected=0600 actual=0644\n')
        (path/'journal.jsonl').chmod(0o400)
        assessment = dict(schema=1, work_id=str(uuid.uuid4()), purpose='test',
                          revision=dict(contract=1, plan=None, stage=None),
                          request=dict(state='SECRET', questions={'q': dict(type='noul', instructions='ok?')}))
        with redirect_stderr(StringIO()) as err:
            result = api.assess(path, assessment)
        self.assertEqual(result['reason'], 'session_invalid')
        self.assertEqual(err.getvalue(), 'judge: session_invalid file=journal.jsonl check=mode expected=0600 actual=0400\n')
