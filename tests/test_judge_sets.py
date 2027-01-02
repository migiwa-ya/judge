"""Offline source expansion, bidirectional coverage and bounds."""
import copy
import json
import os
import re
import subprocess
import sys
import types
import unittest
import uuid
from unittest.mock import patch

from judge_tmpdir import judge_tmpdir, requires_cli
from test_judge_cli import daily, ROOT

c = daily.core
from judge import core as shared, sets


class JudgeSetTests(unittest.TestCase):
    def setUp(self):
        self.root = judge_tmpdir(self, prefix='judge-set-test-')
        JudgeSetTests.setup_inputs(self)

    def setup_inputs(self):
        self.snapshot = dict(schema=1, snapshot_id=str(uuid.uuid4()), work_id=str(uuid.uuid4()),
            purpose='implementation-return', revision=dict(contract=2, plan=2, stage=2),
            policy_version='r1', mapping_version='r1', evidence={
                'original': dict(kind='instruction', content='Add timeout; preserve retry.'),
                'delta': dict(kind='diff', content={'files': ['config.py', 'client.py', 'test_client.py',
                                                           'timeout.md'], 'text': 'new and modified files'}),
                'review': dict(kind='review', content='The timeout must be used.'),
                'surrounding': dict(kind='code', content={'path': 'retry.py', 'text': 'unchanged retry'})},
            targets={cat: {cat[0]: dict(evidence_ids=['original', 'delta'],
                                      definition={'description': cat})} for cat in sets.CATEGORIES})
        self.units = dict(schema=1, units=[dict(id='u'+str(n), kind=kind,
            targets={cat: [cat[0]] for cat in sets.CATEGORIES}, evidence_ids=['delta', 'original'],
            dependency_ids=['delta', 'original', 'surrounding'], dependencies_complete=True,
            questions={'q'+str(n): dict(type='noul', instructions='Is this consistent?')})
            for n, kind in enumerate(sets.KINDS)])

    def prepare(self):
        return sets.prepare(c, self.snapshot, self.units, backend='custom')

    def reject_without_save(self, reason):
        with self.assertRaisesRegex(ValueError, '^'+reason+'$'):
            sets.build(c, self.snapshot, self.units, self.root / 'output', backend='custom')
        self.assertEqual(list(self.root.iterdir()), [])

    def test_four_file_coverage_originals_grouping_membership_and_private_output(self):
        with patch.object(subprocess, 'Popen', side_effect=AssertionError('external process')):
            result = sets.build(c, self.snapshot, self.units, self.root / 'output', backend='custom')
        self.assertEqual((result['coverage_complete'], result['unit_count'], result['request_count']),
                         (True, 4, 1))
        definition, artifacts = sets.load(c, result['set'])
        self.assertEqual(definition['targets'], {cat: [cat[0]] for cat in sets.CATEGORIES})
        assessment = c.strict_json(artifacts['request-0001.json'])
        self.assertEqual(assessment['request']['state']['evidence']['original']['content'],
                         'Add timeout; preserve retry.')
        self.assertNotIn('surrounding', assessment['request']['state']['evidence'])
        self.assertEqual(set(definition['units'][0]['dependencies']['evidence']),
                         {'original', 'delta', 'surrounding'})
        member = sets.membership(c, definition, 'request-0001', str(uuid.uuid4()))
        self.assertEqual([u['unit_id'] for u in member['units']], ['u0', 'u1', 'u2', 'u3'])
        self.assertEqual(c.records.membership(c, member, assessment['request']['questions']), member)
        self.assertEqual((self.root / 'output').stat().st_mode & 0o777, 0o700)
        self.assertEqual({p.stat().st_mode & 0o777 for p in (self.root / 'output').iterdir()}, {0o600})

    def test_determinism_for_key_order_unit_order_and_evidence_order(self):
        before = self.prepare()
        self.units['units'].reverse()
        for unit in self.units['units']:
            unit['evidence_ids'].reverse()
            unit['dependency_ids'].reverse()
        self.snapshot['evidence'] = dict(reversed(list(self.snapshot['evidence'].items())))
        self.assertEqual(self.prepare(), before)

    def test_missing_each_direction_and_relation_even_when_incidentally_referenced(self):
        original = copy.deepcopy(self.units)
        for n in range(4):
            with self.subTest(direction=n):
                self.units = copy.deepcopy(original)
                del self.units['units'][n]
                self.reject_without_save('coverage_incomplete')

    def test_unassigned_hunk_and_new_file(self):
        self.snapshot['targets']['changes']['new-hunk'] = dict(
            evidence_ids=['delta'], definition={'path': 'new.py', 'hunk': '+new'})
        self.reject_without_save('coverage_incomplete')

    def test_unknown_reference_original_source_and_dependency_superset(self):
        original = copy.deepcopy(self.units)
        for key, value in [('evidence_ids', ['missing']), ('dependency_ids', ['original']),
                           ('evidence_ids', ['delta'])]:
            with self.subTest(key=key, value=value):
                self.units = copy.deepcopy(original)
                self.units['units'][0][key] = value
                self.reject_without_save('reference_unavailable')

    def test_unknown_target(self):
        self.units['units'][0]['targets']['requirements'] = ['missing']
        self.reject_without_save('reference_unavailable')

    def test_duplicate_unit_question_and_source_id(self):
        original = copy.deepcopy(self.units)
        for mutation in ('unit', 'question', 'evidence'):
            with self.subTest(mutation=mutation):
                self.units = copy.deepcopy(original)
                if mutation == 'unit':
                    self.units['units'][1]['id'] = 'u0'
                elif mutation == 'question':
                    self.units['units'][1]['questions'] = self.units['units'][0]['questions']
                else:
                    self.units['units'][0]['evidence_ids'] = ['original', 'original']
                self.reject_without_save('input_invalid')

    def test_strict_json_unknown_keys_nonfinite_and_uuid(self):
        with self.assertRaises(ValueError):
            sets.prepare(c, b'{"schema":1,"schema":1}', self.units, backend='custom')
        with self.assertRaises(ValueError):
            sets.prepare(c, b'{"n":NaN}', self.units, backend='custom')
        original = copy.deepcopy(self.snapshot)
        for key, value in [('extra', True), ('schema', True), ('snapshot_id', 'NOT-UUID')]:
            with self.subTest(key=key):
                self.snapshot = dict(original, **{key: value})
                self.reject_without_save('input_invalid')

    def test_forbidden_and_unsafe_nested_paths_not_saved(self):
        for path in ('.env', '.ssh/id_ed25519', 'credentials.json', '/absolute', '../escape',
                     'dir//file', 'dir/./file', 'file\nname'):
            with self.subTest(path=path):
                self.snapshot['evidence']['delta']['content'] = {'nested': [{'path': path}]}
                self.reject_without_save('forbidden_path')

    def test_mock_secret_markers_in_body_and_nested_json_keys_not_saved(self):
        for value in ('-----BEGIN ' + 'PRIVATE KEY-----', 'AKIA' + 'X' * 16,
                      'ghp_' + 'a' * 36, 'sk-' + 'x' * 20, 'xoxb-' + 'x' * 10):
            for content in (value, {'nested': [{value: 'safe'}]}):
                with self.subTest(content=content):
                    self.snapshot['evidence']['delta']['content'] = content
                    self.reject_without_save('suspected_secret')

    def test_safe_reuses_successful_string_derivations(self):
        sets._clean.clear()
        paths, secrets = sets.paths, sets.secrets
        calls = []
        original = secrets.suspected_secret

        def observed(value):
            calls.append(value)
            return original(value)

        value = {'text': 'safe-cache-sentinel', 'path': 'src/cache-sentinel.py'}
        with patch.object(secrets, 'suspected_secret', observed):
            sets._safe(c, value, paths, secrets)
            first_count = len(calls)
            self.assertGreater(first_count, 0)
            sets._safe(c, value, paths, secrets)
            self.assertEqual(len(calls), first_count)

    def test_safe_rechecks_changed_strings_and_paths(self):
        sets._clean.clear()
        paths, secrets = sets.paths, sets.secrets
        value = {'text': 'safe-cache-sentinel', 'path': 'src/cache-sentinel.py'}
        sets._safe(c, value, paths, secrets)
        value['text'] = 'ghp_' + 'a'*36
        with self.assertRaisesRegex(ValueError, '^suspected_secret$'):
            sets._safe(c, value, paths, secrets)
        value['text'] = 'safe-cache-sentinel'
        value['path'] = '.env'
        with self.assertRaisesRegex(ValueError, '^forbidden_path$'):
            sets._safe(c, value, paths, secrets)

    def test_safe_rekeys_when_secret_or_path_policy_changes(self):
        sets._clean.clear()
        paths, secrets = sets.paths, sets.secrets
        secret_value = 'secret-policy-sentinel'
        sets._safe(c, secret_value, paths, secrets)
        with patch.object(secrets, 'SECRET_PATTERNS',
                          secrets.SECRET_PATTERNS + (re.compile('^'+secret_value+'$'),)):
            with self.assertRaisesRegex(ValueError, '^suspected_secret$'):
                sets._safe(c, secret_value, paths, secrets)
        sets._safe(c, secret_value, paths, secrets)

        secret_value = 'function-policy-sentinel'
        sets._safe(c, secret_value, paths, secrets)
        original_secret = secrets.suspected_secret

        def changed_secret(value):
            return original_secret(value) or value == secret_value

        with patch.object(secrets, 'suspected_secret', changed_secret):
            with self.assertRaisesRegex(ValueError, '^suspected_secret$'):
                sets._safe(c, secret_value, paths, secrets)
        sets._safe(c, secret_value, paths, secrets)

        path_value = 'path-policy-sentinel'
        sets._safe(c, {'path': path_value}, paths, secrets)
        with patch.object(paths, 'SECRET_PATTERNS',
                          paths.SECRET_PATTERNS + (re.compile('^'+path_value+'$'),)):
            with self.assertRaisesRegex(ValueError, '^forbidden_path$'):
                sets._safe(c, {'path': path_value}, paths, secrets)
        sets._safe(c, {'path': path_value}, paths, secrets)

        path_value = 'invalid-policy-sentinel'
        sets._safe(c, {'path': path_value}, paths, secrets)
        original_invalid = paths.invalid_path_reason

        def changed_invalid(value):
            return 'policy-block' if value == path_value else original_invalid(value)

        with patch.object(paths, 'invalid_path_reason', changed_invalid):
            with self.assertRaisesRegex(ValueError, '^forbidden_path$'):
                sets._safe(c, {'path': path_value}, paths, secrets)
        sets._safe(c, {'path': path_value}, paths, secrets)

    def test_safe_cache_bounds_failures_and_module_policies(self):
        sets._clean.clear()
        paths, secrets = sets.paths, sets.secrets
        long_value = 'x' * 1025
        sets._safe(c, long_value, paths, secrets)
        fingerprint = sets._policy_fingerprint(paths, secrets)
        secret_ok, path_ok = sets._clean[fingerprint]
        self.assertNotIn(long_value, secret_ok)

        class StringSubclass(str):
            pass

        subclass_value = StringSubclass('subclass-cache-value')
        sets._safe(c, subclass_value, paths, secrets)
        self.assertNotIn(subclass_value, secret_ok)
        secret = 'ghp_' + 'b'*36
        with self.assertRaisesRegex(ValueError, '^suspected_secret$'):
            sets._safe(c, secret, paths, secrets)
        self.assertNotIn(secret, secret_ok)
        with self.assertRaisesRegex(ValueError, '^forbidden_path$'):
            sets._safe(c, {'path': '.env'}, paths, secrets)
        self.assertNotIn('.env', path_ok)

        values = set()
        for index in range(sets._CLEAN_MAX_STRINGS + 1):
            sets._remember_clean(values, 'cache-boundary-%d' % index)
        self.assertEqual(values, set())

        for index in range(9):
            pattern = re.compile('^never-match-%d$' % index)
            with patch.object(secrets, 'SECRET_PATTERNS', (pattern,)):
                sets._safe(c, 'policy-cache-%d' % index, paths, secrets)
        self.assertLessEqual(len(sets._clean), sets._CLEAN_MAX_POLICIES)

        def secret_module(pattern):
            module = types.SimpleNamespace()
            module.SECRET_PATTERNS = (re.compile(pattern),)

            def suspected_secret(value):
                return any(item.search(value) for item in module.SECRET_PATTERNS)

            module.suspected_secret = suspected_secret
            return module

        permissive = secret_module('^no-match$')
        restrictive = secret_module('^module-policy-sentinel$')
        sets._safe(c, 'module-policy-sentinel', paths, permissive)
        with self.assertRaisesRegex(ValueError, '^suspected_secret$'):
            sets._safe(c, 'module-policy-sentinel', paths, restrictive)

    def test_dependency_change_outside_sent_material_changes_manifest_only(self):
        before, files_before = self.prepare()
        self.snapshot['evidence']['surrounding']['content']['text'] = 'changed retry'
        after, files_after = self.prepare()
        self.assertEqual(files_before['request-0001.json'], files_after['request-0001.json'])
        self.assertNotEqual(before['snapshot_sha256'], after['snapshot_sha256'])
        self.assertNotEqual(before['units'][0]['dependencies_sha256'], after['units'][0]['dependencies_sha256'])
        self.assertEqual(before['units'][0]['definition_sha256'], after['units'][0]['definition_sha256'])

    def test_incomplete_dependencies_are_explicit(self):
        self.units['units'][0]['dependencies_complete'] = False
        definition, _ = self.prepare()
        self.assertIs(definition['units'][0]['dependencies']['complete'], False)

    def test_sixteen_questions_group_and_seventeen_split_on_unit_boundary(self):
        first = self.units['units'][0]
        first['questions'] = {'a'+str(n): dict(type='noul', instructions='Check') for n in range(13)}
        definition, _ = self.prepare()
        self.assertEqual(len(definition['requests']), 1)
        first['questions']['a13'] = dict(type='noul', instructions='Check')
        definition, artifacts = self.prepare()
        self.assertEqual([len(c.strict_json(artifacts[r['path']])['request']['questions'])
                          for r in definition['requests']], [16, 1])
        first['questions'] = {'a'+str(n): dict(type='noul', instructions='Check') for n in range(17)}
        self.reject_without_save('input_invalid')

    def test_request_overflow_is_rejected_without_truncation(self):
        self.snapshot['evidence']['delta']['content'] = 'x' * 262144
        self.reject_without_save('request_too_large')

    def test_source_unit_and_manifest_limits(self):
        original = copy.deepcopy(self.units)
        with self.assertRaisesRegex(ValueError, 'request_too_large'):
            sets.prepare(c, b' '*(sets.MAX_SOURCE_BYTES+1), self.units, backend='custom')
        self.units['units'] = self.units['units'] * 257
        self.reject_without_save('input_invalid')
        self.units = original
        with patch.object(sets, 'MAX_MANIFEST_BYTES', 1):
            self.reject_without_save('request_too_large')

    def test_combined_source_limit_counts_raw_whitespace(self):
        raw = c.encoded(self.snapshot)
        raw += b' ' * (sets.MAX_SOURCE_BYTES - len(raw))
        with self.assertRaisesRegex(ValueError, 'request_too_large'):
            sets.prepare(c, raw, c.encoded(self.units), backend='custom')

    def test_1024_units_and_exact_manifest_boundary(self):
        self.units['units'] = [dict(copy.deepcopy(self.units['units'][n % 4]), id=f'u{n:04d}',
            questions={f'q{n:04d}': dict(type='noul', instructions='Check')}) for n in range(1024)]
        definition, _ = self.prepare()
        self.assertEqual(len(definition['units']), 1024)
        self.assertEqual(len(definition['requests']), 64)
        size = len(c.encoded(definition))
        with patch.object(sets, 'MAX_MANIFEST_BYTES', size):
            self.assertEqual(self.prepare()[0], definition)
        with patch.object(sets, 'MAX_MANIFEST_BYTES', size-1):
            self.reject_without_save('request_too_large')
        self.units['units'].append(copy.deepcopy(self.units['units'][0]))
        self.reject_without_save('input_invalid')

    def test_group_wire_size_split_and_single_unit_exact_size_limit(self):
        self.units['units'][0]['questions']['q0']['instructions'] = 'a' * 33000
        self.units['units'][1]['questions']['q1']['instructions'] = 'b' * 33000
        definition, artifacts = self.prepare()
        self.assertEqual(len(definition['requests']), 1)
        old_assessment = c.strict_json(artifacts['request-0001.json'])
        old_wire = c.validate_request(old_assessment['request'], backend='custom')
        self.assertGreater(len(c.encoded(old_wire)), 65536)
        self.assertLessEqual(len(c.encoded(old_wire)), 262144)
        self.assertEqual(old_wire['questions']['q0']['instructions'], 'a'*33000)
        self.assertEqual(old_wire['questions']['q1']['instructions'], 'b'*33000)
        self.units['units'][0]['questions']['q0']['instructions'] = 'a' * 132000
        self.units['units'][1]['questions']['q1']['instructions'] = 'b' * 132000
        combined = copy.deepcopy(old_assessment['request'])
        combined['questions'] = {qid: question for unit in self.units['units']
                                 for qid, question in unit['questions'].items()}
        adapter = c.backends.resolve_by_name(definition['backend'])
        self.assertGreater(len(c.encoded(adapter.build_wire(combined))), 262144)
        definition, artifacts = self.prepare()
        self.assertEqual(len(definition['requests']), 2)
        recovered = {}
        for request in definition['requests']:
            assessment = c.strict_json(artifacts[request['path']])
            wire = c.validate_request(assessment['request'], backend='custom')
            self.assertLessEqual(len(c.encoded(assessment['request'])), 262144)
            self.assertLessEqual(len(c.encoded(wire)), 262144)
            self.assertEqual(assessment['request']['state'], old_assessment['request']['state'])
            self.assertTrue(set(recovered).isdisjoint(wire['questions']))
            recovered.update(wire['questions'])
        self.assertEqual(recovered, combined['questions'])
        # Isolate one declared unit and its directional targets to test exact wire bound.
        self.units['units'] = [self.units['units'][0]]
        for cat in ('changes', 'findings', 'relations'):
            self.snapshot['targets'][cat] = {}
            self.units['units'][0]['targets'][cat] = []
        baseline, generated = self.prepare()
        assessment = c.strict_json(generated['request-0001.json'])
        wire = c.records.envelope(c, assessment, c.backends.resolve_by_name(baseline['backend']))[1]
        limit = len(c.encoded(wire))
        with patch.object(shared, 'MAX_REQUEST_BYTES', limit):
            self.assertEqual(self.prepare()[0], baseline)
        with patch.object(shared, 'MAX_REQUEST_BYTES', limit-1):
            self.reject_without_save('request_too_large')

    def test_source_reader_rejects_secret_filename_before_open_and_special_files(self):
        with patch.object(os, 'open', side_effect=AssertionError('opened prohibited input')):
            with self.assertRaisesRegex(ValueError, 'forbidden_path'):
                sets.read_source(c, self.root / '.env.mock')
        fifo = self.root / 'fifo'
        os.mkfifo(fifo)
        with self.assertRaises(ValueError):
            sets.read_source(c, fifo)
        self.assertEqual(list(self.root.iterdir()), [fifo])

    def test_existing_output_is_unchanged_and_symlink_rejected(self):
        output = self.root / 'output'
        output.mkdir()
        (output / 'keep').write_text('preserve')
        with self.assertRaises(FileExistsError):
            sets.build(c, self.snapshot, self.units, output, backend='custom')
        self.assertEqual((output / 'keep').read_text(), 'preserve')
        link = self.root / 'link'
        link.symlink_to(output)
        with self.assertRaises(ValueError):
            sets.build(c, self.snapshot, self.units, link / 'child', backend='custom')
        self.assertFalse((output / 'child').exists())

    def test_generated_source_manifest_request_and_permissions_tampering(self):
        for filename in ('snapshot.json', 'units.json', 'set.json', 'request-0001.json'):
            with self.subTest(filename=filename):
                root = self.root / filename.replace('.', '-')
                result = sets.build(c, self.snapshot, self.units, root, backend='custom')
                path = root / filename
                original = path.read_bytes()
                path.write_bytes(original+b' ')
                with self.assertRaises(ValueError):
                    sets.load(c, result['set'])
                path.write_bytes(original)
                path.chmod(0o644)
                with self.assertRaises(ValueError):
                    sets.load(c, result['set'])

    def test_warm_load_rechecks_each_file_and_returns_independent_definition(self):
        result = sets.build(c, self.snapshot, self.units, self.root / 'warm', backend='custom')
        with patch.object(sets, '_prepare', wraps=sets._prepare) as derive:
            first, _ = sets.load(c, result['set'])
            expected = copy.deepcopy(first)
            first['requests'].clear()
            second, _ = sets.load(c, result['set'])
            self.assertEqual(second, expected)
            self.assertEqual(derive.call_count, 1)
        for filename in ('snapshot.json', 'units.json', 'set.json', 'request-0001.json'):
            with self.subTest(filename=filename):
                path = self.root / 'warm' / filename
                original = path.read_bytes()
                path.write_bytes(original + b' ')
                with self.assertRaisesRegex(ValueError, '^record_invalid$'):
                    sets.load(c, result['set'])
                path.write_bytes(original)
                self.assertEqual(sets.load(c, result['set'])[0], expected)

    def test_warm_prepare_obeys_manifest_and_wire_limits(self):
        definition, _ = self.prepare()
        size = len(c.encoded(definition))
        with patch.object(sets, 'MAX_MANIFEST_BYTES', size):
            self.assertEqual(self.prepare()[0], definition)
        with patch.object(sets, 'MAX_MANIFEST_BYTES', size - 1):
            with self.assertRaisesRegex(ValueError, '^request_too_large$'):
                self.prepare()
        self.units['units'] = [self.units['units'][0]]
        for category in ('changes', 'findings', 'relations'):
            self.snapshot['targets'][category] = {}
            self.units['units'][0]['targets'][category] = []
        baseline, artifacts = self.prepare()
        assessment = c.strict_json(artifacts['request-0001.json'])
        wire = c.records.envelope(c, assessment, c.backends.resolve_by_name(baseline['backend']))[1]
        size = len(c.encoded(wire))
        with patch.object(shared, 'MAX_REQUEST_BYTES', size):
            self.assertEqual(self.prepare()[0], baseline)
        with patch.object(shared, 'MAX_REQUEST_BYTES', size - 1):
            with self.assertRaisesRegex(ValueError, '^request_too_large$'):
                self.prepare()

    @requires_cli
    def test_cli_build_uses_environment(self):
        snapshot, units = self.root / 'snapshot.json', self.root / 'units.json'
        snapshot.write_bytes(c.encoded(self.snapshot))
        units.write_bytes(c.encoded(self.units))
        process = subprocess.run([sys.executable, '-B', str(ROOT / 'bin/judge'), 'build-set',
            '--snapshot', str(snapshot), '--units', str(units), '--output-dir', str(self.root / 'built')],
            env=dict(os.environ, JUDGE_BACKEND='local'), capture_output=True)
        self.assertEqual(process.returncode, 0, process.stdout.decode())
        self.assertEqual(json.loads(process.stdout)['coverage_complete'], True)
        definition, _ = sets.load(c, self.root / 'built/set.json')
        self.assertEqual(len(definition['units']), 4)
        self.assertEqual(definition['backend'], 'local')

    @requires_cli
    def test_cli_coverage_reason_and_no_output(self):
        snapshot, units = self.root / 'snapshot.json', self.root / 'units.json'
        snapshot.write_bytes(c.encoded(self.snapshot))
        del self.units['units'][3]
        units.write_bytes(c.encoded(self.units))
        process = subprocess.run([sys.executable, '-B', str(ROOT / 'bin/judge'), 'build-set', '--backend', 'custom',
            '--snapshot', str(snapshot), '--units', str(units), '--output-dir', str(self.root / 'built')],
            capture_output=True)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(json.loads(process.stdout)['reason'], 'coverage_incomplete')
        self.assertFalse((self.root / 'built').exists())

    def test_package_import_keeps_bytecode_setting(self):
        import shutil
        shutil.copytree(ROOT / 'judge', self.root / 'judge', ignore=shutil.ignore_patterns('__pycache__'))
        code = 'import sys, judge.sets; print(sys.dont_write_bytecode)'
        process = subprocess.run([sys.executable, '-B', '-c', code], cwd=self.root,
                                 capture_output=True)
        self.assertEqual(process.returncode, 0, process.stderr.decode())
        self.assertEqual(process.stdout, b'True\n')
        self.assertEqual(list(self.root.rglob('__pycache__')), [])


if __name__ == '__main__':
    unittest.main()
