"""Policy boundaries and offline receipt-to-verdict checks."""
from contextlib import redirect_stdout
from io import StringIO
import json
import math
import os
import subprocess
import sys
import time
import unittest
import uuid
from unittest.mock import patch

from judge_tmpdir import judge_tmpdir, requires_cli
from test_judge_cli import ROOT, daily
from judge import core, gate, records


class RuleTests(unittest.TestCase):
    questions = {
        'n': dict(type='noul', instructions='True?'),
        's': dict(type='score', instructions='Rate', criteria=['Low', 'Medium', 'High']),
        'c': dict(type='choice', instructions='Pick', criteria=dict(a='A', b='B', c='C')),
    }
    rules = {
        'n': dict(type='noul', pass_min=0.8, fail_max=0.3),
        's': dict(type='score', pass_min=1.5, fail_max=1, min_confidence=0.6),
        'c': {'type': 'choice', 'pass': ['a'], 'fail': ['b'], 'min_confidence': 0.6},
    }

    def decide(self, key, value, confidence, expected, reason=None):
        kind = self.questions[key]['type']
        answer = {'type': kind, kind: value}
        if kind != 'noul':
            answer['confidence'] = confidence
        policy = gate.validate_policy(dict(schema=1, rules={key: self.rules[key]}),
                                      {key: self.questions[key]})
        verdict, items = gate.apply_policy(policy, {key: answer})
        self.assertEqual(verdict, expected)
        self.assertEqual(items[key]['verdict'], expected)
        self.assertEqual(items[key]['value'], value)
        self.assertEqual(items[key].get('confidence'), confidence)
        if reason:
            self.assertEqual(items[key]['reason'], reason)

    def test_inclusive_boundaries(self):
        for key, confidence in [('n', None), ('s', 0.6)]:
            for field, expected in [('pass_min', ('undetermined', 'pass', 'pass')),
                                    ('fail_max', ('fail', 'fail', 'undetermined'))]:
                limit = self.rules[key][field]
                for direction, verdict in zip((-math.inf, limit, math.inf), expected):
                    self.decide(key, math.nextafter(limit, direction), confidence, verdict)
        for key, value, expected in [('s', 1, 'fail'), ('s', 2, 'pass'),
                                     ('c', 'b', 'fail'), ('c', 'a', 'pass')]:
            self.decide(key, value, math.nextafter(0.6, 0), 'undetermined', 'low_confidence')
            self.decide(key, value, 0.6, expected)
            self.decide(key, value, math.nextafter(0.6, 1), expected)
        self.decide('c', 'c', 1, 'undetermined', 'no_match')

    def test_optional_conditions(self):
        policy = gate.validate_policy(dict(schema=1, rules={
            'n': dict(type='noul', pass_min=0),
            's': dict(type='score', pass_min=2),
            'c': {'type': 'choice', 'pass': ['a', 'b']},
        }), self.questions)
        answers = dict(n=dict(type='noul', noul=0), s=dict(type='score', score=2, confidence=0),
                       c=dict(type='choice', choice='b', confidence=0))
        self.assertEqual(gate.apply_policy(policy, answers)[0], 'pass')
        answers['c']['choice'] = 'c'
        answers['s']['score'] = 0
        verdict, items = gate.apply_policy(policy, answers)
        self.assertEqual(verdict, 'undetermined')
        for key in ('s', 'c'):
            self.assertEqual(items[key]['reason'], 'no_match')
        with self.assertRaises(ValueError):
            gate.apply_policy(policy, {})
        answers['c']['type'] = 'score'
        with self.assertRaises(ValueError):
            gate.apply_policy(policy, answers)

    def test_precedence(self):
        policy = gate.validate_policy(dict(schema=1, rules=self.rules), self.questions)
        answers = dict(n=dict(type='noul', noul=1), s=dict(type='score', score=0, confidence=0),
                       c=dict(type='choice', choice='b', confidence=1))
        for choice, confidence, expected in [('b', 0, 'fail'), ('a', 0, 'undetermined'), ('a', 1, 'pass')]:
            answers['c']['choice'] = choice
            answers['s'].update(score=2, confidence=confidence)
            verdict, items = gate.apply_policy(policy, answers)
            self.assertEqual(verdict, expected)
            self.assertEqual(items.keys(), self.questions.keys())

    def test_policy_errors(self):
        policy = dict(schema=1, rules=self.rules)
        bad = [None, [], {}, dict(policy, extra=0), dict(policy, schema=True),
               dict(policy, schema=1.0), dict(policy, schema=2), dict(policy, rules=[]),
               dict(policy, rules={}), dict(policy, rules=dict(self.rules, extra={})),
               b'{"schema":1,"schema":1,"rules":{}}', b'{"schema":NaN}', b'\xff',
               b' ' * core.MAX_REQUEST_BYTES + core.encoded(policy)]
        for key, rule in self.rules.items():
            required = 'pass' if key == 'c' else 'pass_min'
            changes = [None, [], dict(rule, extra=1), dict(rule, type='wrong'),
                       {k: v for k, v in rule.items() if k != required},
                       {k: v for k, v in rule.items() if k != 'type'}]
            if key == 'c':
                for field in ('pass', 'fail'):
                    for value in ([], None, 'a', ['a', 'a'], ['unknown'], [1], [[]], ['a', 'b']):
                        changes.append({**rule, field: value})
            else:
                changes.extend([dict(rule, fail_max=rule['pass_min']), dict(rule, fail_max=0.9, pass_min=0.8)])
                for field in ('pass_min', 'fail_max'):
                    for value in (True, None, -0.1, 2.1, '1', math.inf, math.nan):
                        changes.append({**rule, field: value})
            for value in (False, None, -0.1, 1.1, math.inf, '0'):
                changes.append(dict(rule, min_confidence=value))
            if key == 'n':
                changes.extend([dict(rule, min_confidence=0), dict(rule, pass_min=1.01)])
            bad.extend(dict(policy, rules={**self.rules, key: change}) for change in changes)
        for invalid in bad:
            with self.subTest(policy=str(invalid)[:300]), self.assertRaisesRegex(ValueError, 'policy_invalid'):
                gate.validate_policy(invalid, self.questions)


@requires_cli
class GateCliTests(unittest.TestCase):
    def setUp(self):
        self.root = judge_tmpdir(self)
        self.session = self.root / 'session'
        self.policy = self.root / 'policy'
        self.receipt = self.root / 'receipt'
        self.input = self.root / 'assessment'
        self.marker = self.root / 'sent'
        adapter = self.root / 'adapter.py'
        adapter.write_text(f'open({str(self.marker)!r}, "a").write("sent")\n' +
                           (ROOT / 'examples/echo-adapter').read_text())
        config = dict(demo=dict(type='command', command=[sys.executable, str(adapter)], model='offline'))
        with open(os.environ['JUDGE_CONFIG'], 'w') as stream:
            json.dump(config, stream)
        daily.core.backends.load()
        daily.core.init_session(self.session, 5, time.time()+600, backend='demo')
        self.assessment = dict(schema=1, work_id=str(uuid.uuid4()), purpose='test',
                               revision=dict(contract=1, plan=None, stage=None),
                               request=dict(state='test', questions={'n': RuleTests.questions['n']}))
        self.input.write_bytes(core.encoded(self.assessment))
        self.base = ['--session', str(self.session), '--assessment', str(self.input)]
        self.command = [sys.executable, '-B', str(ROOT / 'bin/judge')]
        self.assess()
        self.set_policy(0.5)

    def assess(self, code=0):
        result = self.invoke(['assess', *self.base], code)
        self.receipt.write_bytes(core.encoded(result['receipt']))
        self.args = ['gate', *self.base, '--run-id', result['run_id'], '--policy', str(self.policy),
                     '--receipt', str(self.receipt)]

    def set_policy(self, threshold, **extra):
        policy = dict(schema=1, rules=dict(n=dict(type='noul', pass_min=threshold, **extra)))
        self.policy.write_text(json.dumps(policy, indent=2))
        return records.digest(core.encoded(policy))

    def invoke(self, args, code):
        proc = subprocess.run(self.command + args, capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, code, (proc.stdout, proc.stderr))
        result = json.loads(proc.stdout)
        if args[0] == 'gate':
            self.assertEqual(result['verdict'], {0: 'pass', 1: 'fail', 2: None, 3: 'undetermined'}[code])
            self.assertEqual(result['status'], 'unavailable' if code == 2 else 'ok')
            self.assertTrue(result['advisory'])
            self.assertFalse(result['execution_authorized'])
        return result

    def test_verdicts_are_read_only(self):
        before = {p: p.read_bytes() for p in self.session.iterdir()}
        for code, threshold, extra in [(0, 0.5, {}), (1, 1, dict(fail_max=0.5)), (3, 1, {})]:
            digest = self.set_policy(threshold, **extra)
            report = self.invoke(self.args + ['--backend', 'demo'], code)
            self.assertEqual(report['policy_sha256'], digest)
            self.assertEqual(report['items']['n']['value'], 0.5)
        self.assertEqual(self.marker.read_text(), 'sent')
        self.assertEqual(before, {p: p.read_bytes() for p in self.session.iterdir()})

    def test_invalid_inputs(self):
        self.invoke(self.args[:-2], 2)
        self.invoke(self.args[:-4] + self.args[-2:], 2)
        self.invoke(self.args + ['--backend', 'missing'], 2)
        valid = self.policy.read_bytes()
        self.policy.write_bytes(valid.replace(b'"pass_min"', b'"pass_min": 0, "pass_min"'))
        self.assertEqual(self.invoke(self.args, 2)['reason'], 'policy_invalid')
        self.policy.write_bytes(b' ' * core.MAX_REQUEST_BYTES + valid)
        self.invoke(self.args, 2)
        self.policy.unlink()
        target = self.root / 'valid'
        target.write_bytes(valid)
        self.policy.symlink_to(target)
        self.invoke(self.args, 2)
        self.input.write_bytes(core.encoded(dict(self.assessment, purpose='changed')))
        self.assertEqual(self.invoke(self.args, 2)['reason'], 'target_mismatch')
        self.input.write_bytes(core.encoded(self.assessment))
        self.policy.unlink()
        self.set_policy(0)
        receipt = json.loads(self.receipt.read_bytes())
        self.receipt.write_bytes(core.encoded(dict(receipt, invocation_sha256='0'*64)))
        self.assertEqual(self.invoke(self.args, 2)['reason'], 'record_invalid')

    def test_failed_evaluation(self):
        (self.root / 'adapter.py').write_text('raise SystemExit(1)')
        self.assess(2)
        self.assertEqual(self.invoke(self.args, 2)['reason'], 'provider_failed')

    def test_output_and_interrupt(self):
        help_result = subprocess.run(self.command + ['gate', '--help'], capture_output=True, timeout=10)
        self.assertEqual(help_result.returncode, 2)
        self.assertIn(b'--policy', help_result.stdout)
        for error in (RuntimeError, KeyboardInterrupt):
            with patch.object(daily, 'check', side_effect=error), redirect_stdout(StringIO()) as out:
                self.assertEqual(daily.main(self.args), 2)
                self.assertIsNone(json.loads(out.getvalue())['verdict'])
        with redirect_stdout(StringIO()) as out, patch.object(out, 'flush', side_effect=BrokenPipeError):
            self.assertEqual(daily.main(self.args), 2)
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        with os.fdopen(write_fd, 'wb') as stream:
            proc = subprocess.run(self.command + self.args, stdout=stream, timeout=10)
        self.assertEqual(proc.returncode, 2)
