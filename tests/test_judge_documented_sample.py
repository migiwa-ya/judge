"""Execute the guide's actual JSON through CLI dispatch using fake transport only."""
import copy
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from judge_tmpdir import judge_tmpdir, requires_cli
from test_judge_cli import daily, ROOT
from test_judge_core import FakeOpener

c = daily.core


@requires_cli
class DocumentedSampleTests(unittest.TestCase):
    def setUp(self):
        self.root = judge_tmpdir(self, prefix='judge-guide-test-')
        self.session = self.root / 'session'
        self.assertEqual(c.init_session(self.session, 100, time.time()+86400, backend='local')['status'], 'ok')
        text = (ROOT / 'docs/usage.md').read_text()
        self.sources = {}
        for name in ('snapshot', 'units'):
            match = re.search(name+r'\.json".*?\n(.*?)\nJSON', text, re.S)
            self.assertIsNotNone(match)
            self.sources[name] = json.loads(match.group(1))
            (self.root / (name+'.json')).write_bytes(c.encoded(self.sources[name]))
        self.calls = 0

    def cli(self, *args, expected=0):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = daily.main(list(map(str, args)))
        result = json.loads(output.getvalue())
        self.assertEqual(code, expected, result)
        return result

    def runner(self, command, raw, on_result, count, env, on_spawn, on_terminated,
               on_not_spawned=None):
        self.calls += 1
        on_spawn(daily._child_identity(os.getpid()))
        lines = raw.splitlines()
        self.assertEqual(len(lines), count)
        for line in lines:
            target = c.strict_json(line)
            document = dict(model=c.backends.REGISTRY['local'].MODEL, answers={
                q: dict(type='noul', noul=0.5) for q in target['assessment']['request']['questions']},
                usage=dict(input_tokens=11, output_tokens=2))
            on_result(daily.worker.assess(self.session, line, backend='local', opener=FakeOpener(c.encoded(document))))
        on_terminated()
        return 0, b''

    def test_documented_four_file_cli_round_trip_and_no_receipt_repair(self):
        self.assertEqual(self.sources['snapshot']['evidence']['delta']['content']['files'],
                         ['config.py', 'client.py', 'test_client.py', 'timeout.md'])
        built = self.cli('build-set', '--backend', 'local', '--snapshot', self.root/'snapshot.json', '--units',
                         self.root/'units.json', '--output-dir', self.root/'prepared')
        self.assertEqual((built['unit_count'], built['request_count']), (4, 1))
        with patch.dict(os.environ, JUDGE_CONFIG=os.environ['JUDGE_CONFIG'], clear=True), \
                patch.object(daily, 'run_child', side_effect=self.runner):
            result = self.cli('assess-set', '--session', self.session, '--set', built['set'])
        self.assertEqual(self.calls, 1)
        receipt = self.root/'receipt.json'
        receipt.write_bytes(c.encoded(result['receipt']))
        with patch.object(daily, 'run_child', side_effect=AssertionError('unexpected child')), \
                patch.object(daily, 'core_command', side_effect=AssertionError('unexpected core command')):
            checked = self.cli('check-set', '--session', self.session, '--set', built['set'],
                '--set-run-id', result['set_run_id'], '--receipt', receipt)
            missing = self.cli('check-set', '--session', self.session, '--set', built['set'],
                '--set-run-id', result['set_run_id'], expected=2)
        self.assertEqual(missing['reason'], 'completion_unconfirmed')
        self.assertEqual((checked['execution_complete'], checked['coverage_complete'],
                          checked['input_current']), (True, True, True))
        self.assertEqual(checked['usage'], dict(input_tokens=11, output_tokens=2))
        self.assertEqual(checked['unknown_usage_attempts'], 0)
        self.assertFalse(checked['execution_authorized'])
        self.assertEqual(checked['unresolved_ids'], {k: [] for k in
            ('requirements', 'changes', 'findings', 'relations', 'units')})
        for n in range(4):
            unit = checked['units']['u'+str(n)]
            self.assertEqual(unit['answers'], {'q'+str(n): dict(type='noul', noul=0.5)})
            self.assertEqual(unit['evidence_ids'], ['delta', 'original', 'review'])
            self.assertIsNotNone(unit['receipt'])
            self.assertIsNotNone(unit['record_ref'])

    def test_guide_missing_direction_and_original_review_are_rejected(self):
        for mutation, reason in [('relation', 'coverage_incomplete'),
                                 ('review', 'reference_unavailable')]:
            value = copy.deepcopy(self.sources['units'])
            if mutation == 'relation':
                value['units'].pop()
            else:
                value['units'][0]['evidence_ids'].remove('review')
            path = self.root/(mutation+'.json')
            path.write_bytes(c.encoded(value))
            output = self.root/mutation
            result = self.cli('build-set', '--backend', 'local', '--snapshot', self.root/'snapshot.json',
                '--units', path, '--output-dir', output, expected=2)
            self.assertEqual(result['reason'], reason)
            self.assertFalse(output.exists())

    def test_new_help_and_copied_builder_distribution_without_bytecode(self):
        copied = self.root/'bin'
        copied.mkdir()
        shutil.copytree(ROOT/'judge', self.root/'judge', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copyfile(ROOT/'bin/judge', copied/'judge')
        for command, options in [('assess', ('--assessment',)),
                ('check', ('--run-id', '--receipt')), ('build-set', ('--snapshot', '--units')),
                ('assess-set', ('--resume-set-run', '--reassess-request')),
                ('check-set', ('--set-run-id', '--receipt'))]:
            process = subprocess.run([sys.executable, str(copied/'judge'), command, '--help'],
                                     capture_output=True, timeout=5)
            self.assertEqual(process.returncode, 0, process.stderr)
            for option in options:
                self.assertIn(option.encode(), process.stdout)
        process = subprocess.run([sys.executable, str(copied/'judge'), 'build-set', '--backend', 'local', '--snapshot',
            str(self.root/'snapshot.json'), '--units', str(self.root/'units.json'),
            '--output-dir', str(self.root/'copied-output')], capture_output=True, timeout=5)
        self.assertEqual(process.returncode, 0, process.stdout+process.stderr)
        self.assertEqual(json.loads(process.stdout)['request_count'], 1)
        self.assertEqual(list(copied.rglob('__pycache__')), [])
        self.assertEqual(list(copied.rglob('*.pyc')), [])


if __name__ == '__main__':
    unittest.main()
