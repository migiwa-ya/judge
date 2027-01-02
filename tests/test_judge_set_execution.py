"""Set history, offline workflows and child processes."""
from contextlib import contextmanager
import copy
import io
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
import uuid
from unittest.mock import patch

from judge_tmpdir import judge_tmpdir, requires_cli
from test_judge_cli import daily, ROOT
from test_judge_core import FakeOpener
import test_judge_sets as builder_tests

sets = builder_tests.sets

c = daily.core


class SetExecutionTests(unittest.TestCase):
    def setUp(self):
        self.root = judge_tmpdir(self, prefix='judge-set-test-')
        builder_tests.JudgeSetTests.setup_inputs(self)
        self.session = self.root / 'session'
        self.assertEqual(c.init_session(self.session, 100, time.time()+86400, backend='local')['status'], 'ok')
        self.env = patch.dict(os.environ, JUDGE_CONFIG=os.environ['JUDGE_CONFIG'], clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.batches = []
        self.outcome = 0.0

    def build(self, name='prepared'):
        return sets.build(c, self.snapshot, self.units, self.root / name, backend='local')['set']

    def runner(self, command, raw, on_result, count, env, on_spawn, on_terminated):
        self.batches.append([c.strict_json(line) for line in raw.splitlines()])
        on_spawn(daily._child_identity(os.getpid()))
        for target in self.batches[-1]:
            questions = target['assessment']['request']['questions']
            answers = {}
            for q, question in questions.items():
                if question['type'] == 'choice':
                    answers[q] = dict(type='choice', choice=self.outcome, confidence=1.0,
                        probabilities={k: float(k == self.outcome) for k in question['criteria']})
                else:
                    answers[q] = dict(type='noul', noul=self.outcome if type(self.outcome) is float else 0.5)
            document = dict(model=c.backends.REGISTRY['local'].MODEL,
                answers=answers,
                usage=dict(input_tokens=11, output_tokens=2))
            result = daily.worker.assess(self.session, c.encoded(target), backend='local', opener=FakeOpener(c.encoded(document)))
            on_result(result)
        on_terminated()
        return 0, b''

    def execute(self, path, **kwargs):
        return sets.assess_set(daily, self.session, path, runner=self.runner, **kwargs)

    def test_wrong_backend_leaves_no_set_files(self):
        other = sets.build(c, self.snapshot, self.units, self.root / 'other', backend='custom')['set']
        before = set(self.session.iterdir())
        result = self.execute(other, backend='custom')
        self.assertEqual(result['reason'], 'target_mismatch')
        self.assertEqual(set(self.session.iterdir()), before)
        del c.backends.REGISTRY['custom']
        self.assertEqual(self.execute(self.build())['status'], 'ok')

    def test_termination_check_does_not_need_unrelated_backend(self):
        path = self.build()
        old = self.record(self.execute(path))
        old['definition']['backend'] = 'custom'
        old['set_sha256'] = c.records.digest(c.encoded(old['definition']))
        self.save(old)
        del c.backends.REGISTRY['custom']
        self.assertEqual(self.execute(path)['status'], 'ok')

    def test_history_locks_released_after_each_check(self):
        path = self.build()
        for _ in range(3):
            self.assertEqual(self.execute(path)['status'], 'ok')
        original = sets.set_lock
        active = []
        @contextmanager
        def tracked(*args):
            with original(*args):
                active.append(args[2])
                try:
                    self.assertEqual(len(active), 1)
                    yield
                finally:
                    active.pop()
        with patch.object(sets, 'set_lock', tracked):
            result = self.execute(path)
        self.assertEqual(result['status'], 'ok', result)

    def test_set_receipt_covers_member_binding(self):
        path = self.build()
        result = self.execute(path)
        report = self.check(path, result)
        member = report['units']['u0']
        saved = self.record(result)['requests'][member['request_id']]['attempts'][-1]
        self.assertEqual(saved['receipt'], member['receipt'])
        invocation = self.session / member['record_ref']['invocation']
        record = c.strict_json(invocation.read_bytes())
        self.assertEqual(record['binding_sha256'], c.records.digest(
            (self.session / record['binding_ref']).read_bytes()))
        self.assertEqual(member['receipt']['invocation_sha256'], c.records.digest(invocation.read_bytes()))
        self.assertEqual(result['receipt']['set_sha256'], c.records.digest(
            (self.session / f"set-{result['set_run_id']}.json").read_bytes()))

    def test_non_records_not_inspected(self):
        manifest = self.build()
        root = self.session
        records = set(root.iterdir())
        work = root / 'work'
        work.mkdir()
        outside = self.root / 'outside'
        outside.touch()
        (work / 'config.json').symlink_to(outside)
        (root / 'notes').symlink_to(outside)
        (root / 'dangling').symlink_to(work / 'absent')
        (root / 'alias').hardlink_to(outside)
        os.mkfifo(root / 'pipe')
        for name in ('invocation-notes.json', 'pending-review.json', 'set-receipt.json'):
            (root / name).write_text('invalid')
        ignored = set(root.iterdir()) - records
        stat, original_open = Path.stat, os.open

        def guarded_stat(path, *args, **kwargs):
            self.assertNotIn(path, ignored)
            return stat(path, *args, **kwargs)

        def guarded_open(path, *args, **kwargs):
            self.assertNotIn(Path(path), ignored)
            return original_open(path, *args, **kwargs)

        with patch.object(Path, 'stat', guarded_stat), patch.object(os, 'open', guarded_open), \
                patch('sys.stderr', new_callable=io.StringIO) as err:
            result = self.execute(manifest)
            self.assertEqual(result['status'], 'ok', result)
            self.assertEqual(self.check(manifest, result)['status'], 'ok')
            summary = daily.status(root)
        self.assertEqual(err.getvalue(), '')
        self.assertEqual((summary['invocations'], summary['pending_records']), (1, 0))

    def check(self, path, result, receipt=True):
        return sets.check_set(daily, self.session, path, result['set_run_id'],
                              result['receipt'] if receipt else None)

    def record(self, result):
        return c.strict_json(c.records.read_private(c, self.session / f"set-{result['set_run_id']}.json",
                                                    limit=sets.MAX_HISTORY_BYTES))

    def save(self, run):
        sets._save_run(c, self.session, run)

    def make_separate_requests(self):
        # Distinct selected state prevents grouping; every direction remains covered.
        for n, unit in enumerate(self.units['units']):
            eid = 'extra'+str(n)
            self.snapshot['evidence'][eid] = dict(kind='code', content='unit material '+str(n))
            unit['evidence_ids'].append(eid)
            unit['dependency_ids'].append(eid)

    def selectors(self, result, request_ids=None):
        run = self.record(result)
        selected = {}
        for request in run['definition']['requests']:
            if request_ids is not None and request['id'] not in request_ids:
                continue
            attempt = run['requests'][request['id']]['attempts'][-1]
            for uid in request['unit_ids']:
                selected[uid] = dict(set_run_id=result['set_run_id'], request_id=request['id'],
                    unit_id=uid, run_id=attempt['run_id'], receipt=attempt['receipt'])
        return selected

    def large_complete_set(self):
        original = copy.deepcopy(self.units['units'])
        self.units['units'] = []
        for n in range(16):
            unit = copy.deepcopy(original[n % 4])
            unit['id'] = 'large'+str(n)
            unit['questions'] = {'largeq'+str(n): dict(type='noul', instructions='Check complete material')}
            eid = 'complete'+str(n)
            self.snapshot['evidence'][eid] = dict(kind='code', content=str(n)+'x'*240000)
            unit['evidence_ids'].append(eid)
            unit['dependency_ids'].append(eid)
            self.units['units'].append(unit)
        return self.build()

    def test_byte_bounded_complete_targets_and_real_receipt_reconstruction(self):
        path = self.large_complete_set()
        result = self.execute(path)
        self.assertEqual(result['status'], 'ok', result)
        self.assertEqual([len(batch) for batch in self.batches], [8, 8])
        run = self.record(result)
        self.assertEqual(len(run['dispatches']), 2)
        for batch in self.batches:
            self.assertLessEqual(sum(len(c.encoded(target))+1 for target in batch), 2097168)
            self.assertLessEqual(len(batch), 16)
            for target in batch:
                self.assertLessEqual(len(c.encoded(target)), 327680)
                wire = c.validate_request(target['assessment']['request'], backend='local')
                self.assertLessEqual(len(c.encoded(wire)), 262144)
                evidence = target['assessment']['request']['state']['evidence']
                complete = [v['content'] for k, v in evidence.items() if k.startswith('complete')]
                self.assertEqual(len(complete), 1)
                self.assertEqual(complete[0][len(complete[0])-240000:], 'x'*240000)
                rid = target['membership']['request_id']
                self.assertEqual(run['requests'][rid]['attempts'][0]['run_id'], target['run_id'])
        self.assertTrue(all(len(row['attempts']) == 1 for row in run['requests'].values()))
        checked = self.check(path, result)
        self.assertEqual((checked['execution_complete'], checked['coverage_complete'], checked['input_current']),
                         (True, True, True))
        self.assertEqual(len(checked['units']), 16)
        self.assertEqual(checked['usage'], dict(input_tokens=176, output_tokens=32))
        self.assertEqual(daily.status(self.session)['reserved'], 16)
        for pattern in ('call-*.binding.json', 'call-*.result.json', 'invocation-*.json'):
            files = list(self.session.glob(pattern))
            self.assertEqual(len(files), 16)
            for file in files:
                self.assertLessEqual(len(file.read_bytes()), 1048576)

    def test_deadline_expiry_between_byte_batches_retains_prior_receipts(self):
        path = self.large_complete_set()
        original = self.runner
        now = time.time()
        clock = [now]
        def expires(*args, **kwargs):
            result = original(*args, **kwargs)
            clock[0] = now+86400
            return result
        with patch.object(sets.time, 'time', side_effect=lambda: clock[0]):
            result = sets.assess_set(daily, self.session, path, runner=expires)
        self.assertEqual((result['status'], result['reason'], result['record_state']),
                         ('unavailable', 'deadline_exceeded', 'partial'))
        self.assertIsNone(result['receipt'])
        self.assertEqual([len(batch) for batch in self.batches], [8])
        run = self.record(result)
        self.assertEqual(len(run['dispatches']), 1)
        self.assertTrue(next(iter(run['dispatches'].values()))['terminated'])
        self.assertEqual([row['state'] for row in run['requests'].values()].count('succeeded'), 8)
        self.assertEqual([row['state'] for row in run['requests'].values()].count('not_started'), 8)
        succeeded = [row for row in run['requests'].values() if row['state'] == 'succeeded']
        self.assertTrue(all(row['attempts'][0]['receipt'] is not None for row in succeeded))
        checked = self.check(path, result, False)
        self.assertFalse(checked['execution_complete'])
        self.assertEqual(checked['usage'], dict(input_tokens=88, output_tokens=16))
        status = daily.status(self.session)
        self.assertEqual((status['reserved'], status['max_calls']-status['reserved']), (8, 92))

    def test_near_wire_bound_sixteen_question_membership_fits_record_guard(self):
        original = copy.deepcopy(self.units['units'])
        self.units['units'] = []
        for n in range(16):
            unit = copy.deepcopy(original[n % 4])
            unit['id'] = 'capacity'+str(n)
            unit['questions'] = {'cq'+str(n): dict(type='noul', instructions='Check complete evidence')}
            self.units['units'].append(unit)
        self.snapshot['evidence']['delta']['content'] = ''
        definition, artifacts = sets.prepare(c, self.snapshot, self.units, backend='local')
        assessment = c.strict_json(artifacts['request-0001.json'])
        size = len(c.encoded(c.validate_request(assessment['request'], backend='local')))
        self.snapshot['evidence']['delta']['content'] = 'x'*(262143-size)
        path = self.build()
        definition, artifacts = sets.load(c, path)
        assessment = c.strict_json(artifacts['request-0001.json'])
        wire = c.validate_request(assessment['request'], backend='local')
        self.assertEqual(len(c.encoded(wire)), 262143)
        self.assertEqual(len(wire['questions']), 16)
        result = self.execute(path)
        self.assertEqual(result['status'], 'ok', result)
        target = self.batches[0][0]
        self.assertEqual(len(target['membership']['units']), 16)
        self.assertLessEqual(len(c.encoded(assessment)), 294912)
        self.assertLessEqual(len(c.encoded(target)), 327680)
        checked = self.check(path, result)
        self.assertTrue(checked['execution_complete'])
        self.assertEqual(len(checked['units']), 16)
        for pattern in ('call-*.binding.json', 'call-*.result.json', 'invocation-*.json'):
            files = list(self.session.glob(pattern))
            self.assertEqual(len(files), 1)
            self.assertLessEqual(len(files[0].read_bytes()), 1048576)

    def test_late_byte_batch_failure_retains_success_and_spent_calls(self):
        path = self.large_complete_set()
        original = self.runner
        def fails(command, raw, **hooks):
            if not self.batches:
                return original(command, raw, **hooks)
            targets = [c.strict_json(line) for line in raw.splitlines()]
            self.batches.append(targets)
            hooks['on_spawn'](daily._child_identity(os.getpid()))
            for target in targets:
                result = daily.worker.assess(self.session, c.encoded(target),
                                  backend='local', opener=FakeOpener(error=OSError('offline failure')))
                hooks['on_result'](result)
            hooks['on_terminated']()
            return 2, b''
        result = sets.assess_set(daily, self.session, path, runner=fails)
        self.assertEqual(result['reason'], 'set_incomplete')
        run = self.record(result)
        self.assertEqual([len(batch) for batch in self.batches], [8, 8])
        states = [row['state'] for row in run['requests'].values()]
        self.assertEqual((states.count('succeeded'), states.count('failed')), (8, 8))
        self.assertTrue(all(len(row['attempts']) == 1 for row in run['requests'].values()))
        checked = self.check(path, result, False)
        self.assertEqual(checked['usage'], dict(input_tokens=88, output_tokens=16))
        self.assertEqual(checked['unknown_usage_attempts'], 8)
        self.assertEqual(daily.status(self.session)['reserved'], 16)

    def test_unconfirmed_byte_batch_termination_blocks_next_dispatch(self):
        path = self.large_complete_set()
        original = self.runner
        def unconfirmed(command, raw, **hooks):
            hooks['on_terminated'] = lambda: None
            return original(command, raw, **hooks)
        result = sets.assess_set(daily, self.session, path, runner=unconfirmed)
        self.assertEqual(result['reason'], 'execution_unconfirmed')
        self.assertEqual([len(batch) for batch in self.batches], [8])
        self.assertEqual(len(self.record(result)['dispatches']), 1)
        self.assertEqual(daily.status(self.session)['reserved'], 8)

    def test_target_packing_exact_bytes_count_and_single_row_overflow(self):
        self.make_separate_requests()
        path = self.build()
        definition, artifacts = sets.load(c, path)
        rid = str(uuid.uuid4())
        todo = definition['requests']
        baseline = sets._target_batches(c, todo, artifacts, definition, rid)
        exact = sum(len(c.encoded(target))+1 for request, target in baseline[0])
        for delta, expected in ((-1, 2), (0, 1), (1, 1)):
            with patch.object(c, 'MAX_ASSESS_BATCH_BYTES', exact+delta):
                packed = sets._target_batches(c, todo, artifacts, definition, rid)
            self.assertEqual(len(packed), expected)
            self.assertEqual([request['id'] for batch in packed for request, target in batch],
                             [r['id'] for r in todo])
        size = len(c.encoded(baseline[0][0][1]))
        with patch.object(c.records, 'MAX_INTERNAL_BYTES', size-1), \
             patch.object(daily, 'assess_batch') as dispatch:
            refused = self.execute(path)
        self.assertEqual(refused['reason'], 'request_too_large')
        dispatch.assert_not_called()
        run = self.record(refused)
        self.assertEqual(run['dispatches'], {})
        self.assertTrue(all(row['attempts'] == [] for row in run['requests'].values()))
        self.assertEqual(daily.status(self.session)['reserved'], 0)

    def test_success_negative_unknown_and_original_result_references(self):
        path = self.build()
        for outcome in (0.0, 0.5):
            self.outcome = outcome
            result = self.execute(path)
            self.assertEqual(result['status'], 'ok')
            checked = self.check(path, result)
            self.assertEqual((checked['execution_complete'], checked['coverage_complete'],
                              checked['input_current']), (True, True, True))
            self.assertEqual(checked['usage'], dict(input_tokens=11, output_tokens=2))
            self.assertEqual(checked['unknown_usage_attempts'], 0)
            for n, unit in enumerate(checked['units'].values()):
                self.assertEqual(list(unit['answers'].values())[0]['noul'], outcome)
                self.assertIsNotNone(unit['run_id'])
                self.assertIsNotNone(unit['receipt'])
                self.assertIsNotNone(unit['record_ref']['invocation'])
                self.assertEqual(unit['evidence_ids'], ['delta', 'original'])
            self.assertFalse(checked['execution_authorized'])

    def test_no_receipt_diagnoses_but_never_confirms_completion_or_reissues(self):
        path = self.build()
        result = self.execute(path)
        self.assertEqual(self.check(path, result, False)['reason'], 'completion_unconfirmed')
        before = len(self.batches)
        resumed = self.execute(path, resume_set_run=result['set_run_id'])
        self.assertEqual(resumed['reason'], 'completion_unconfirmed')
        self.assertIsNone(resumed['receipt'])
        self.assertEqual(len(self.batches), before)

    def test_false_unknown_classification_is_separate_from_technical_completion(self):
        self.units['units'][0]['questions']['q0'] = dict(type='choice', instructions='Classify conformance',
            criteria={'true': 'supported', 'false': 'contradiction', 'unknown': 'insufficient evidence'})
        path = self.build()
        for classification in ('false', 'unknown'):
            self.outcome = classification
            result = self.execute(path)
            checked = self.check(path, result)
            self.assertTrue(checked['execution_complete'])
            self.assertTrue(checked['coverage_complete'])
            self.assertEqual(checked['units']['u0']['answers']['q0']['choice'], classification)
            self.assertFalse(checked['execution_authorized'])

    def test_receipt_changed_or_wrong_run_rejected(self):
        path = self.build()
        result = self.execute(path)
        for field, value in (('set_run_id', str(uuid.uuid4())), ('set_sha256', '0'*64), ('schema', True)):
            notification = dict(result['receipt'], **{field: value})
            self.assertEqual(sets.check_set(daily, self.session, path, result['set_run_id'],
                                           notification)['reason'], 'record_invalid')

    def test_same_wire_different_snapshot_is_not_normal_membership(self):
        path = self.build()
        result = self.execute(path)
        self.snapshot['snapshot_id'] = str(uuid.uuid4())
        changed = self.build('changed')
        old, artifacts = sets.load(c, path)
        new, new_artifacts = sets.load(c, changed)
        self.assertEqual(artifacts['request-0001.json'], new_artifacts['request-0001.json'])
        self.assertEqual(sets.check_set(daily, self.session, changed, result['set_run_id'],
                                       result['receipt'])['reason'], 'target_mismatch')
        self.assertEqual(self.execute(changed, resume_set_run=result['set_run_id'])['reason'],
                         'target_mismatch')

    def test_explicit_reuse_new_snapshot_no_new_call(self):
        path = self.build()
        result = self.execute(path)
        self.units['reuse_selectors'] = self.selectors(result)
        self.snapshot['snapshot_id'] = str(uuid.uuid4())
        changed = self.build('changed')
        reused = self.execute(changed)
        self.assertEqual(reused['status'], 'ok', reused)
        self.assertEqual(len(self.batches), 1)
        checked = self.check(changed, reused)
        self.assertTrue(checked['execution_complete'])
        self.assertEqual(checked['usage'], dict(input_tokens=0, output_tokens=0))
        self.assertEqual(checked['reused_usage'], dict(input_tokens=11, output_tokens=2))
        for unit in checked['units'].values():
            self.assertEqual(unit['source']['set_run_id'], result['set_run_id'])
            self.assertEqual(unit['run_id'], unit['source']['run_id'])

    def test_reuse_outside_excerpt_dependency_change_and_unknown_dependencies_rejected(self):
        for incomplete in (False, True):
            with self.subTest(incomplete=incomplete):
                self.units.pop('reuse_selectors', None)
                self.snapshot['snapshot_id'] = str(uuid.uuid4())
                self.snapshot['evidence']['surrounding']['content']['text'] = 'unchanged retry'
                for u in self.units['units']:
                    u['dependencies_complete'] = not incomplete
                result = self.execute(self.build('old'+str(incomplete)))
                self.units['reuse_selectors'] = self.selectors(result)
                self.snapshot['snapshot_id'] = str(uuid.uuid4())
                if not incomplete:
                    self.snapshot['evidence']['surrounding']['content']['text'] = 'changed retry'
                path = self.build('new'+str(incomplete))
                before = len(self.batches)
                self.assertEqual(self.execute(path)['reason'], 'reuse_invalid')
                self.assertEqual(len(self.batches), before)

    def test_partial_source_reuse_requires_its_exact_durable_receipt(self):
        self.make_separate_requests()
        path = self.build()
        original = self.runner
        def failed(*args, **kwargs):
            command, raw = args
            kwargs['on_spawn'](daily._child_identity(os.getpid()))
            first = raw.splitlines()[0]
            original(command, first+b'\n', kwargs['on_result'], 1, kwargs['env'],
                     lambda identity: None, lambda: None)
            kwargs['on_terminated']()
            raise ValueError('worker_unavailable')
        with patch.object(self, 'runner', side_effect=failed):
            source = self.execute(path)
        self.assertEqual(source['reason'], 'set_incomplete')
        self.assertEqual(self.record(source)['requests']['request-0001']['state'], 'succeeded')
        self.units['reuse_selectors'] = self.selectors(source, {'request-0001'})
        self.snapshot['snapshot_id'] = str(uuid.uuid4())
        updated = self.build('updated')
        new = self.execute(updated)
        self.assertEqual(new['status'], 'ok', new)
        self.assertEqual(len(self.batches[-1]), 3)
        checked = self.check(updated, new)
        self.assertTrue(checked['execution_complete'])
        self.assertEqual(checked['units']['u0']['source']['set_run_id'], source['set_run_id'])

    def test_selector_receipt_source_membership_and_group_mapping_tampering(self):
        path = self.build()
        source = self.execute(path)
        selectors = self.selectors(source)
        self.snapshot['snapshot_id'] = str(uuid.uuid4())
        variants = []
        bad = copy.deepcopy(selectors)
        bad['u0']['receipt']['invocation_sha256'] = '0'*64
        variants.append(bad)
        bad = copy.deepcopy(selectors)
        bad['u0']['unit_id'] = 'u1'
        variants.append(bad)
        bad = copy.deepcopy(selectors)
        bad['u0']['request_id'] = 'request-9999'
        variants.append(bad)
        variants.append({'u0': selectors['u0']})
        for n, selected in enumerate(variants):
            self.units['reuse_selectors'] = selected
            before = len(self.batches)
            self.assertEqual(self.execute(self.build('bad-selector-'+str(n)))['reason'], 'reuse_invalid')
            self.assertEqual(len(self.batches), before)

    def test_success_membership_injected_from_other_run_cannot_pass(self):
        path = self.build()
        first = self.execute(path)
        second = self.execute(path)
        old = self.record(first)
        new = self.record(second)
        old['requests'] = new['requests']
        old['dispatches'] = new['dispatches']
        self.save(old)
        self.assertEqual(self.check(path, first, False)['reason'], 'record_invalid')

    def test_set_read_lock_keeps_snapshot_and_locks_precede_journal(self):
        path = self.build()
        source = self.execute(path)
        self.units['reuse_selectors'] = self.selectors(source)
        self.snapshot['snapshot_id'] = str(uuid.uuid4())
        new_path = self.build('reuse')
        reused = self.execute(new_path)
        events = []
        original = c.records.lock
        original_set = sets.set_lock
        from contextlib import contextmanager
        @contextmanager
        def record_lock(c_, target, exclusive=False):
            events.append(target.name)
            with original(c_, target, exclusive) as fd:
                yield fd
        @contextmanager
        def setlock(c_, root, rid, exclusive=False):
            events.append('set-'+rid)
            with original_set(c_, root, rid, exclusive):
                yield
        with patch.object(c.records, 'lock', side_effect=record_lock), \
             patch.object(sets, 'set_lock', side_effect=setlock):
            result = self.check(new_path, reused)
        self.assertTrue(result['execution_complete'])
        self.assertEqual(events[:4], ['set-'+reused['set_run_id'], 'set-'+source['set_run_id'],
                                     'journal.jsonl', 'records.lock'])

    def test_new_set_still_shares_budget_after_ordinary_reservation(self):
        self.make_separate_requests()
        path = self.build()
        self.session = self.root / 'shared-budget'
        c.init_session(self.session, 4, time.time()+86400, backend='local')
        ordinary = daily.worker.ask(self.session, dict(state='baseline', questions={
            'q': dict(type='noul', instructions='baseline')}), backend='local', opener=FakeOpener(c.encoded(dict(
            model=c.backends.REGISTRY['local'].MODEL, answers={'q': dict(type='noul', noul=0.5)},
            usage=dict(input_tokens=1, output_tokens=1)))))
        self.assertEqual(ordinary['status'], 'ok')
        self.assertEqual(self.execute(path)['reason'], 'budget_exhausted')
        self.assertEqual(self.batches, [])

    def test_production_batch_bound_and_durable_receipts_before_next_spawn(self):
        originals = self.units['units']
        self.units['units'] = []
        for n in range(20):
            unit = copy.deepcopy(originals[n % 4])
            unit['id'] = 'unit-'+str(n)
            unit['questions'] = {'question-'+str(n): dict(type='noul', instructions='Check unit')}
            self.units['units'].append(unit)
        self.make_separate_requests()
        path = self.build()
        original = self.runner
        def observe(*args, **kwargs):
            if self.batches:
                run = c.strict_json(next(self.session.glob('set-*.json')).read_bytes())
                first_ids = next(d for d in run['dispatches'].values() if d['terminated'])['request_ids']
                self.assertEqual(len(first_ids), 16)
                for rid in first_ids:
                    self.assertEqual(run['requests'][rid]['state'], 'succeeded')
                    self.assertIsNotNone(run['requests'][rid]['attempts'][0]['receipt'])
            return original(*args, **kwargs)
        with patch.object(self, 'runner', side_effect=observe):
            result = self.execute(path)
        self.assertEqual(result['status'], 'ok', result)
        self.assertEqual([len(batch) for batch in self.batches], [16, 4])
        self.assertTrue(self.check(path, result)['execution_complete'])

    def test_check_reports_unconfirmed_after_runner_interruption(self):
        path = self.build()
        def orphan(command, raw, **kwargs):
            self.batches.append([])
            kwargs['on_spawn'](daily._child_identity(os.getpid()))
            raise RuntimeError('fake orphan owner interruption')
        with patch.object(self, 'runner', side_effect=orphan):
            result = self.execute(path)
        checked = self.check(path, result)
        self.assertEqual(checked['reason'], 'execution_unconfirmed')
        self.assertFalse(checked['execution_complete'])

    def child_command(self, partial=False, received_path=None):
        script = '''import importlib.util,json,sys
from io import BytesIO
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from judge import worker as core
core.backends.load_snapshot()
raw=sys.stdin.buffer.read()
if sys.argv[4]!='none': Path(sys.argv[4]).write_bytes(raw)
class Transport:
 def open(self,request,timeout):
  wire=json.loads(request.data)
  return BytesIO(core.encoded(dict(model=wire['model'],answers={q:dict(type='noul',noul=0.5) for q in wire['questions']},usage=dict(input_tokens=11,output_tokens=2))))
for n,line in enumerate(raw.splitlines()):
 result=core.assess(sys.argv[2],line,backend='local',opener=Transport()) if sys.argv[5].startswith('assess') else core.ask(sys.argv[2],line,backend='local',opener=Transport())
 print(core.encoded(result).decode(),flush=True)
 if sys.argv[3]=='partial' and n==0:
  sys.exit(core.STOPPED)
'''
        return lambda root, adapter, operation: [sys.executable, '-B', '-c', script,
            str(ROOT), str(root), 'partial' if partial else 'full',
            str(received_path) if received_path else 'none', operation]

    @requires_cli
    def test_real_child_set_execution_and_partial_transport_retains_success(self):
        self.make_separate_requests()
        path = self.build()
        for partial in (False, True):
            self.session = self.root / ('real-partial' if partial else 'real-full')
            c.init_session(self.session, 100, time.time()+86400, backend='local')
            with patch.object(daily, 'core_command', side_effect=self.child_command(partial)):
                result = sets.assess_set(daily, self.session, path)
            self.assertEqual(result['status'], 'unavailable' if partial else 'ok', result)
            run = self.record(result)
            self.assertTrue(next(iter(run['dispatches'].values()))['terminated'])
            self.assertEqual(run['requests']['request-0001']['state'], 'succeeded')
            checked = self.check(path, result)
            self.assertEqual(checked['execution_complete'], not partial)
            self.assertEqual(checked['units']['u0']['status'], 'ok')
            self.assertEqual(checked['units']['u1']['status'], 'unavailable' if partial else 'ok')
            if partial:
                self.assertIn('u1', checked['unresolved_ids']['units'])
                self.assertEqual(checked['unknown_usage_attempts'], 3)

    @requires_cli
    def test_real_identity_save_failure_confirms_cleanup_but_sends_no_input(self):
        path = self.build()
        received_path = self.root / 'received'
        save = sets._save_run
        def fail_identity(c_, root, run):
            if any(d['identity'] is not None and not d['terminated'] for d in run['dispatches'].values()):
                raise OSError('fake identity persistence failure')
            save(c_, root, run)
        with patch.object(daily, 'core_command', side_effect=self.child_command(received_path=received_path)), \
             patch.object(sets, '_save_run', side_effect=fail_identity):
            result = sets.assess_set(daily, self.session, path)
        self.assertEqual(result['reason'], 'set_incomplete')
        self.assertFalse(received_path.exists())
        run = self.record(result)
        self.assertTrue(next(iter(run['dispatches'].values()))['terminated'])
        self.assertEqual(run['requests']['request-0001']['state'], 'failed')
        self.assertEqual(self.execute(path, resume_set_run=result['set_run_id'])['reason'],
                         'reassessment_required')

    def test_live_preflight_failure_confirms_no_child_without_poisoning_session(self):
        path = self.build()
        for reason in ('session_busy', 'budget_exhausted', 'deadline_exceeded'):
            with self.subTest(reason=reason):
                self.session = self.root / ('preflight-'+reason)
                c.init_session(self.session, 100, time.time()+86400, backend='local')
                self.batches = []
                with patch.object(daily, 'ledger', side_effect=ValueError(reason)):
                    failed = self.execute(path)
                self.assertEqual(failed['reason'], 'set_incomplete')
                run = self.record(failed)
                dispatch = next(iter(run['dispatches'].values()))
                self.assertIsNone(dispatch['identity'])
                self.assertTrue(dispatch['terminated'])
                self.assertEqual(run['requests']['request-0001']['state'], 'failed')
                self.assertIsNotNone(run['requests']['request-0001']['attempts'][0]['receipt'])
                self.assertEqual(self.batches, [])
                self.assertEqual(daily.status(self.session)['reserved'], 0)
                self.assertEqual(self.execute(path, resume_set_run=failed['set_run_id'])['reason'],
                                 'reassessment_required')
                resumed = self.execute(path, resume_set_run=failed['set_run_id'],
                                       reassess_requests=['request-0001'])
                self.assertEqual(resumed['status'], 'ok', resumed)
                self.assertEqual(len(self.batches), 1)
                self.assertEqual(self.execute(path)['status'], 'ok')

    def test_popen_failure_no_child_proof_allows_explicit_reassessment(self):
        path = self.build()
        class BeforeForkFailure(daily._PopenBase):
            def __init__(self, *args, **kwargs):
                raise OSError('fake known before-fork failure')
        with patch.object(daily.subprocess, 'Popen', BeforeForkFailure):
            failed = sets.assess_set(daily, self.session, path)
        self.assertEqual(failed['reason'], 'set_incomplete')
        run = self.record(failed)
        dispatch = next(iter(run['dispatches'].values()))
        self.assertEqual((dispatch['identity'], dispatch['terminated']), (None, True))
        self.assertEqual(run['requests']['request-0001']['state'], 'failed')
        self.assertEqual(self.execute(path, resume_set_run=failed['set_run_id'])['reason'],
                         'reassessment_required')
        resumed = self.execute(path, resume_set_run=failed['set_run_id'],
                               reassess_requests=['request-0001'])
        self.assertEqual(resumed['status'], 'ok', resumed)
        self.assertEqual(len(self.batches), 1)

    def test_popen_interruption_does_not_infer_no_child_from_missing_identity(self):
        path = self.build()
        with patch.object(daily.subprocess, 'Popen', side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                sets.assess_set(daily, self.session, path)
        run = c.strict_json(next(self.session.glob('set-*.json')).read_bytes())
        dispatch = next(iter(run['dispatches'].values()))
        self.assertEqual((dispatch['identity'], dispatch['terminated']), (None, False))
        self.assertEqual(self.execute(path)['reason'], 'execution_unconfirmed')
        self.assertEqual(self.batches, [])

    def test_native_preinit_interrupt_preserves_exception_without_false_termination(self):
        path = self.build()
        interrupt = KeyboardInterrupt()
        instances, confirmations = [], []
        class NativePreinitInterrupt(daily._PopenBase):
            def __init__(self, *args, **kwargs):
                instances.append(self)
                # This class default exists before base __init__ assigns any
                # instance attributes; cleanup must not enter pid-based stop.
                self_test.assertIs(getattr(self, '_child_created', None), False)
                self_test.assertIsNone(getattr(self, 'pid', None))
                raise interrupt
        self_test = self
        with patch.object(daily.subprocess, 'Popen', NativePreinitInterrupt), \
             patch.object(daily, '_stop_child', side_effect=AssertionError('pid-less cleanup')) as stop:
            with self.assertRaises(KeyboardInterrupt) as raised:
                daily.run_child([sys.executable, '-B', '-c', 'pass'], b'no input',
                    on_terminated=lambda: confirmations.append('terminated'),
                    on_not_spawned=lambda: confirmations.append('not_spawned'))
            self.assertIs(raised.exception, interrupt)
            with self.assertRaises(KeyboardInterrupt):
                sets.assess_set(daily, self.session, path)
        stop.assert_not_called()
        self.assertEqual(len(instances), 2)
        self.assertEqual(confirmations, [])
        run = c.strict_json(next(self.session.glob('set-*.json')).read_bytes())
        dispatch = next(iter(run['dispatches'].values()))
        self.assertEqual((dispatch['identity'], dispatch['terminated']), (None, False))
        self.assertEqual(self.execute(path)['reason'], 'execution_unconfirmed')
        self.assertEqual(self.batches, [])

    @requires_cli
    def test_owned_popen_post_fork_failure_stops_reaps_without_sending_input(self):
        path = self.build()
        received = self.root / 'received'
        processes = []
        class AfterForkFailure(daily._PopenBase):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                processes.append(self)
                raise OSError('fake constructor error after fork')
        with patch.object(daily, 'core_command', side_effect=self.child_command(received_path=received)), \
             patch.object(daily.subprocess, 'Popen', AfterForkFailure):
            failed = sets.assess_set(daily, self.session, path)
        self.assertEqual(failed['reason'], 'set_incomplete')
        self.assertFalse(received.exists())
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].returncode)
        with self.assertRaises(ChildProcessError):
            os.waitpid(processes[0].pid, os.WNOHANG)
        dispatch = next(iter(self.record(failed)['dispatches'].values()))
        self.assertEqual((dispatch['identity'], dispatch['terminated']), (None, True))
        self.assertEqual(self.execute(path, resume_set_run=failed['set_run_id'],
            reassess_requests=['request-0001'])['status'], 'ok')

    def test_constructor_reaped_leader_does_not_reuse_pid_or_confirm_group(self):
        path = self.build()
        processes = []
        class ReapedConstructorFailure(daily._PopenBase):
            def __init__(self, command, **kwargs):
                super().__init__([sys.executable, '-B', '-c', 'pass'], **kwargs)
                self.wait(timeout=daily.CHILD_EXIT_SECONDS)
                processes.append(self)
                raise OSError('fake constructor error after reaping')
        with patch.object(daily.subprocess, 'Popen', ReapedConstructorFailure), \
             patch.object(daily.os, 'killpg', side_effect=AssertionError('released PID reused')) as kill:
            failed = sets.assess_set(daily, self.session, path)
        kill.assert_not_called()
        self.assertEqual(failed['reason'], 'execution_unconfirmed')
        self.assertEqual(len(processes), 1)
        dispatch = next(iter(self.record(failed)['dispatches'].values()))
        self.assertEqual((dispatch['identity'], dispatch['terminated']), (None, False))
        self.assertEqual(self.execute(path)['reason'], 'execution_unconfirmed')

    def test_opaque_popen_factory_exception_is_not_no_child_proof(self):
        path = self.build()
        with patch.object(daily.subprocess, 'Popen', side_effect=OSError('opaque factory failure')):
            failed = sets.assess_set(daily, self.session, path)
        self.assertEqual(failed['reason'], 'execution_unconfirmed')
        dispatch = next(iter(self.record(failed)['dispatches'].values()))
        self.assertEqual((dispatch['identity'], dispatch['terminated']), (None, False))
        self.assertEqual(self.execute(path)['reason'], 'execution_unconfirmed')
        self.assertEqual(self.batches, [])

    def test_partial_begin_failure_returns_all_targets_and_preserves_history(self):
        self.make_separate_requests()
        path = self.build()
        original = daily.begin_assessment
        calls = []
        def start(*args, **kwargs):
            calls.append(True)
            if len(calls) == 2:
                raise ValueError('session_busy')
            return original(*args, **kwargs)
        with patch.object(daily, 'begin_assessment', side_effect=start):
            failed = self.execute(path)
        self.assertEqual(failed['reason'], 'set_incomplete')
        run = self.record(failed)
        self.assertTrue(next(iter(run['dispatches'].values()))['terminated'])
        self.assertEqual([row['state'] for row in run['requests'].values()],
                         ['failed', 'unconfirmed', 'unconfirmed', 'unconfirmed'])
        first = run['requests']['request-0001']['attempts'][0]
        self.assertIsNotNone(first['receipt'])
        invocation = c.strict_json((self.session / f"invocation-{first['run_id']}.json").read_bytes())
        self.assertEqual((invocation['status'], invocation['result']['status']), ('finished', 'unavailable'))
        for rid in ('request-0002', 'request-0003', 'request-0004'):
            attempt = run['requests'][rid]['attempts'][0]
            self.assertIsNone(attempt['receipt'])
            self.assertFalse((self.session / f"invocation-{attempt['run_id']}.json").exists())
        self.assertEqual(self.batches, [])
        self.assertEqual(daily.status(self.session)['reserved'], 0)
        self.assertEqual(self.execute(path, resume_set_run=failed['set_run_id'])['reason'],
                         'reassessment_required')
        resumed = self.execute(path, resume_set_run=failed['set_run_id'],
                               reassess_requests=list(run['requests']))
        self.assertEqual(resumed['status'], 'ok', resumed)
        self.assertEqual([len(row['attempts']) for row in self.record(resumed)['requests'].values()], [2]*4)
        self.assertEqual(len(self.batches), 1)

    def test_no_spawn_proof_save_failure_still_preserves_unknown_termination(self):
        path = self.build()
        save = sets._save_run
        def fail(c_, root, run):
            if any(d['terminated'] for d in run['dispatches'].values()):
                raise OSError('fake no-child proof save failure')
            return save(c_, root, run)
        with patch.object(daily, 'ledger', side_effect=ValueError('session_busy')), \
             patch.object(sets, '_save_run', side_effect=fail):
            failed = self.execute(path)
        self.assertEqual(failed['reason'], 'execution_unconfirmed')
        self.assertFalse(next(iter(self.record(failed)['dispatches'].values()))['terminated'])
        self.assertEqual(self.execute(path)['reason'], 'execution_unconfirmed')
        self.assertEqual(self.batches, [])

    def test_saved_identity_none_is_not_no_child_proof(self):
        path = self.build()
        def missing_callbacks(command, raw, **kwargs):
            self.batches.append([])
            raise RuntimeError('fake runner missing all callbacks')
        with patch.object(self, 'runner', side_effect=missing_callbacks):
            failed = self.execute(path)
        self.assertEqual(failed['reason'], 'execution_unconfirmed')
        dispatch = next(iter(self.record(failed)['dispatches'].values()))
        self.assertEqual((dispatch['identity'], dispatch['terminated']), (None, False))
        self.assertEqual(self.execute(path)['reason'], 'execution_unconfirmed')
        self.assertEqual(len(self.batches), 1)

    def test_refused_new_set_creates_no_artifacts_for_unknown_old_execution(self):
        path = self.build()
        def missing_callbacks(command, raw, **kwargs):
            self.batches.append([])
            raise RuntimeError('fake interrupted owner')
        with patch.object(self, 'runner', side_effect=missing_callbacks):
            first = self.execute(path)
        self.assertEqual(first['reason'], 'execution_unconfirmed')
        before = {p.name: p.read_bytes() for p in self.session.iterdir()}
        for _ in range(3):
            refused = self.execute(path)
            self.assertEqual(refused['reason'], 'execution_unconfirmed')
            self.assertEqual({p.name: p.read_bytes() for p in self.session.iterdir()}, before)
        self.assertEqual(len(self.batches), 1)

    def test_refused_new_set_creates_no_artifacts_for_corrupt_metadata_or_busy_session(self):
        path = self.build()
        result = self.execute(path)
        run = self.record(result)
        run['schema'] = 2
        self.save(run)
        before = {p.name: p.read_bytes() for p in self.session.iterdir()}
        for _ in range(3):
            self.assertEqual(self.execute(path)['status'], 'unavailable')
            self.assertEqual({p.name: p.read_bytes() for p in self.session.iterdir()}, before)
        with sets.execution_lock(c, self.session):
            refused = self.execute(path)
        self.assertEqual(refused['reason'], 'session_busy')
        self.assertEqual({p.name: p.read_bytes() for p in self.session.iterdir()}, before)
        self.assertEqual(len(self.batches), 1)

    def test_missing_old_prepared_material_does_not_block_unrelated_new_run(self):
        path = self.build()
        source = self.execute(path)
        original_dir = Path(path).parent
        original_dir.rename(self.root / 'retained-elsewhere')
        self.snapshot['snapshot_id'] = str(uuid.uuid4())
        current = self.build('current')
        newer = self.execute(current)
        self.assertEqual(newer['status'], 'ok', newer)
        self.assertTrue(self.check(current, newer)['execution_complete'])
        # Resume/check/reuse still require exact original artifacts; metadata
        # validation supplies termination evidence only, never result success.
        self.assertEqual(self.check(path, source)['reason'], 'reference_unavailable')
        self.units['reuse_selectors'] = self.selectors(source)
        reused = self.execute(self.build('explicit-reuse'))
        self.assertNotEqual(reused['status'], 'ok')
        self.assertEqual(len(self.batches), 2)

    def test_missing_prepared_does_not_bypass_corrupt_or_unknown_old_metadata(self):
        path = self.build()
        source = self.execute(path)
        old = self.record(source)
        Path(path).parent.rename(self.root / 'retained-elsewhere')
        current = self.build('current')
        corrupted = copy.deepcopy(old)
        corrupted['state'] = 'partial'
        rid = next(iter(corrupted['requests']))
        corrupted['requests'][rid]['state'] = 'dispatched'
        attempt = corrupted['requests'][rid]['attempts'][-1]
        attempt.update(state='dispatched', receipt=None)
        corrupted['dispatches'][attempt['dispatch_id']]['terminated'] = False
        self.save(corrupted)
        self.assertEqual(self.execute(current)['reason'], 'execution_unconfirmed')
        corrupted = copy.deepcopy(old)
        next(iter(corrupted['dispatches'].values()))['terminated'] = 'true'
        self.save(corrupted)
        self.assertEqual(self.execute(current)['status'], 'unavailable')
        corrupted = copy.deepcopy(old)
        next(iter(corrupted['requests'].values()))['attempts'][0]['dispatch_id'] = str(uuid.uuid4())
        self.save(corrupted)
        self.assertEqual(self.execute(current)['status'], 'unavailable')
        self.assertEqual(len(self.batches), 1)

    def test_termination_metadata_rejects_schema_digest_definition_tampering_without_materials(self):
        path = self.build()
        source = self.execute(path)
        old = self.record(source)
        Path(path).parent.rename(self.root / 'retained-elsewhere')
        current = self.build('current')
        variants = []
        corrupted = dict(old, schema=2)
        variants.append(corrupted)
        variants.append(dict(old, set_sha256='0'*64))
        variants.append(dict(old, unrecognized=True))
        corrupted = copy.deepcopy(old)
        corrupted['definition']['units'][0]['dependencies_sha256'] = '0'*64
        corrupted['set_sha256'] = c.records.digest(c.encoded(corrupted['definition']))
        variants.append(corrupted)
        corrupted = copy.deepcopy(old)
        corrupted['definition']['requests'][0]['unit_ids'] = ['u0']
        corrupted['set_sha256'] = c.records.digest(c.encoded(corrupted['definition']))
        variants.append(corrupted)
        for corrupted in variants:
            self.save(corrupted)
            self.assertEqual(self.execute(current)['status'], 'unavailable')
        self.assertEqual(len(self.batches), 1)

    @requires_cli
    def test_real_termination_save_failure_leaves_unconfirmed_permanently(self):
        path = self.build()
        save = sets._save_run
        def fail_termination(c_, root, run):
            if any(d['terminated'] for d in run['dispatches'].values()):
                raise OSError('fake termination persistence failure')
            save(c_, root, run)
        with patch.object(daily, 'core_command', side_effect=self.child_command()), \
             patch.object(sets, '_save_run', side_effect=fail_termination):
            result = sets.assess_set(daily, self.session, path)
        self.assertEqual(result['reason'], 'execution_unconfirmed')
        run = self.record(result)
        self.assertFalse(next(iter(run['dispatches'].values()))['terminated'])
        # The child really was reaped: individual finalization may complete,
        # while failed set termination persistence still blocks all set reuse.
        run_id = run['requests']['request-0001']['attempts'][0]['run_id']
        invocation = c.strict_json((self.session / f'invocation-{run_id}.json').read_bytes())
        self.assertEqual(invocation['status'], 'finished')
        self.assertEqual(invocation['result']['status'], 'ok')
        self.assertEqual(self.execute(path)['reason'], 'execution_unconfirmed')
        self.assertEqual(self.batches, [])

    def test_buffered_success_without_termination_never_finalizes_individual_receipt(self):
        path = self.build()
        definition, artifacts = sets.load(c, path)
        target = dict(run_id=str(uuid.uuid4()), assessment=c.strict_json(artifacts['request-0001.json']))
        finished = daily.finish_assessment
        def unconfirmed(command, raw, on_result, count, env, on_terminated):
            document = dict(model=c.backends.REGISTRY['local'].MODEL, answers={q: dict(type='noul', noul=0.5)
                for q in target['assessment']['request']['questions']},
                usage=dict(input_tokens=11, output_tokens=2))
            on_result(daily.worker.assess(self.session, raw.strip(), backend='local', opener=FakeOpener(c.encoded(document))))
            raise RuntimeError('fake cleanup failure')
        with patch.object(daily, 'finish_assessment', wraps=finished) as finalize:
            results = daily.assess_batch(self.session, [target], runner=unconfirmed)
        finalize.assert_not_called()
        self.assertEqual(results[0]['status'], 'unavailable')
        self.assertEqual(results[0]['reason'], 'execution_unconfirmed')
        self.assertIsNone(results[0]['receipt'])
        invocation = c.strict_json((self.session / f"invocation-{target['run_id']}.json").read_bytes())
        self.assertEqual(invocation['status'], 'started')
        self.assertEqual(daily.check(self.session, target['run_id'], c.encoded(target['assessment']))['match'],
                         'incomplete')

    @requires_cli
    def test_real_cleanup_kill_wait_and_worker_failure_suppress_individual_success(self):
        path = self.build()
        definition, artifacts = sets.load(c, path)
        original_popen = daily.subprocess.Popen
        original_stop = daily._stop_child
        original_kill = os.killpg
        for failure in ('kill', 'wait', 'worker'):
            with self.subTest(failure=failure):
                processes = []
                target = dict(run_id=str(uuid.uuid4()),
                              assessment=c.strict_json(artifacts['request-0001.json']))
                def launch(*args, **kwargs):
                    proc = original_popen(*args, **kwargs)
                    processes.append(proc)
                    return proc
                def cleanup(proc, stop, threads, errors, callback):
                    if failure == 'worker':
                        errors.append('stderr')
                        return original_stop(proc, stop, threads, errors, callback)
                    if failure == 'wait':
                        wait = proc.wait
                        def failed_wait(*args, **kwargs):
                            wait(*args, **kwargs)
                            raise subprocess.TimeoutExpired('fake wait failure', daily.CHILD_EXIT_SECONDS)
                        with patch.object(proc, 'wait', side_effect=failed_wait):
                            return original_stop(proc, stop, threads, errors, callback)
                    def failed_kill(pid, sig):
                        try:
                            original_kill(pid, sig)
                        finally:
                            raise OSError('fake kill confirmation failure')
                    with patch.object(daily.os, 'killpg', side_effect=failed_kill):
                        return original_stop(proc, stop, threads, errors, callback)
                try:
                    with patch.object(daily, 'core_command', side_effect=self.child_command()), \
                         patch.object(daily.subprocess, 'Popen', side_effect=launch), \
                         patch.object(daily, '_stop_child', side_effect=cleanup), \
                         patch.object(daily, 'finish_assessment', wraps=daily.finish_assessment) as finalize:
                        results = daily.assess_batch(self.session, [target])
                    finalize.assert_not_called()
                    self.assertEqual(results[0]['reason'], 'execution_unconfirmed')
                    self.assertIsNone(results[0]['receipt'])
                    invocation = c.strict_json((self.session / f"invocation-{target['run_id']}.json").read_bytes())
                    self.assertEqual(invocation['status'], 'started')
                    reserved = daily.status(self.session)['reserved']
                    saved_result = c.strict_json((self.session / f'call-{reserved:06d}.result.json').read_bytes())
                    self.assertEqual(saved_result['status'], 'ok')
                finally:
                    # Fault injection may hide wait's success; independently
                    # reap the synthetic fixture after the production call.
                    for proc in processes:
                        proc.wait(timeout=daily.CHILD_EXIT_SECONDS)

    @requires_cli
    def test_ordinary_batch_cleanup_failure_keeps_invocations_started(self):
        path = self.build()
        _, artifacts = sets.load(c, path)
        assessment = c.strict_json(artifacts['request-0001.json'])
        raw = c.encoded(assessment['request'])
        original_stop = daily._stop_child
        def fail_confirmation(proc, stop, threads, errors, callback):
            original_stop(proc, stop, threads, errors, None)
            raise RuntimeError('fake cleanup confirmation failure')
        with patch.object(daily, 'core_command', side_effect=self.child_command()), \
             patch.object(daily, '_stop_child', side_effect=fail_confirmation), \
             patch.object(daily, 'finalize_ordinary', wraps=daily.finalize_ordinary) as finalize:
            results = daily.ask_batch(self.session, raw+b'\n'+raw+b'\n')
        finalize.assert_not_called()
        self.assertEqual([v['status'] for v in results], ['unavailable', 'unavailable'])
        invocations = [c.strict_json(p.read_bytes()) for p in self.session.glob('invocation-*.json')]
        self.assertEqual([v['status'] for v in invocations], ['started', 'started'])
        self.assertEqual(daily.status(self.session)['successes'], 2)

    @requires_cli
    def test_ordinary_partial_success_preserved_after_confirmed_cleanup(self):
        path = self.build()
        _, artifacts = sets.load(c, path)
        raw = c.encoded(c.strict_json(artifacts['request-0001.json'])['request'])
        with patch.object(daily, 'core_command', side_effect=self.child_command(partial=True)):
            results = daily.ask_batch(self.session, raw+b'\n'+raw+b'\n')
        self.assertEqual([v['status'] for v in results], ['ok', 'unavailable'])
        invocations = [c.strict_json(p.read_bytes()) for p in self.session.glob('invocation-*.json')]
        self.assertEqual([v['status'] for v in invocations], ['finished', 'finished'])
        self.assertEqual(sum(v['result']['status'] == 'ok' for v in invocations), 1)

    @requires_cli
    def test_single_ask_and_assess_reject_success_after_cleanup_exception(self):
        path = self.build()
        _, artifacts = sets.load(c, path)
        assessment = artifacts['request-0001.json']
        raw = c.encoded(c.strict_json(assessment)['request'])
        original_stop = daily._stop_child
        def fail_confirmation(proc, stop, threads, errors, callback):
            original_stop(proc, stop, threads, errors, None)
            raise RuntimeError('fake cleanup confirmation failure')
        for operation in ('ask', 'assess'):
            with self.subTest(operation=operation):
                self.session = self.root / ('single-'+operation)
                c.init_session(self.session, 100, time.time()+86400, backend='local')
                with patch.object(daily, 'core_command', side_effect=self.child_command()), \
                     patch.object(daily, '_stop_child', side_effect=fail_confirmation):
                    result = daily.ask(self.session, raw) if operation == 'ask' else daily.assess(self.session, assessment)
                self.assertEqual(result['status'], 'unavailable')
                if operation == 'assess':
                    self.assertIsNone(result['receipt'])
                    self.assertEqual(result['record_state'], 'incomplete')
                saved = c.strict_json((self.session / 'call-000001.result.json').read_bytes())
                self.assertEqual(saved['status'], 'ok')

    @requires_cli
    def test_check_set_cli_real_read_only_and_receipt_exit_codes(self):
        path = self.build()
        result = self.execute(path)
        notification = self.root / 'notification.json'
        notification.write_bytes(c.encoded(result['receipt']))
        before = {p.name: p.read_bytes() for p in self.session.iterdir()}
        command = [sys.executable, '-B', str(ROOT / 'bin/judge'), 'check-set',
            '--session', str(self.session), '--set', path, '--set-run-id', result['set_run_id']]
        proc = subprocess.run(command+['--receipt', str(notification)], capture_output=True, timeout=5)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertTrue(c.strict_json(proc.stdout)['execution_complete'])
        proc = subprocess.run(command, capture_output=True, timeout=5)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(c.strict_json(proc.stdout)['reason'], 'completion_unconfirmed')
        self.assertEqual({p.name: p.read_bytes() for p in self.session.iterdir()}, before)

    def test_failed_requests_need_explicit_reassessment_history_preserved(self):
        path = self.build()
        def failed(command, raw, **kwargs):
            self.batches.append([])
            kwargs['on_spawn'](daily._child_identity(os.getpid()))
            kwargs['on_terminated']()
            raise RuntimeError('fake child failure')
        with patch.object(self, 'runner', side_effect=failed):
            result = self.execute(path)
        self.assertEqual(result['reason'], 'set_incomplete')
        before = len(self.batches)
        self.assertEqual(self.execute(path, resume_set_run=result['set_run_id'])['reason'],
                         'reassessment_required')
        self.assertEqual(len(self.batches), before)
        result = self.execute(path, resume_set_run=result['set_run_id'],
                              reassess_requests=['request-0001'])
        self.assertEqual(result['status'], 'ok', result)
        run = self.record(result)
        self.assertEqual([a['state'] for a in run['requests']['request-0001']['attempts']],
                         ['failed', 'succeeded'])
        self.assertEqual(self.check(path, result)['unknown_usage_attempts'], 1)

    def test_unknown_termination_blocks_resume_reassess_unstarted_and_new_set(self):
        self.make_separate_requests()
        path = self.build()
        def orphan(command, raw, **kwargs):
            self.batches.append([])
            kwargs['on_spawn'](daily._child_identity(os.getpid()))
            raise RuntimeError('fake owner interruption')
        with patch.object(sets, 'BATCH_SIZE', 1), patch.object(self, 'runner', side_effect=orphan):
            result = self.execute(path)
        self.assertEqual(result['reason'], 'execution_unconfirmed')
        self.assertEqual(self.record(result)['requests']['request-0002']['state'], 'not_started')
        for options in ({'resume_set_run': result['set_run_id']},
                        {'resume_set_run': result['set_run_id'], 'reassess_requests': ['request-0001']}, {}):
            self.assertEqual(self.execute(path, **options)['reason'], 'execution_unconfirmed')
        self.snapshot['snapshot_id'] = str(uuid.uuid4())
        self.assertEqual(self.execute(self.build('new-snapshot'))['reason'], 'execution_unconfirmed')
        self.assertEqual(len(self.batches), 1)

    def test_resume_not_started_reuses_success_and_preserves_ids(self):
        self.make_separate_requests()
        path = self.build()
        save = sets._save_run
        def interrupt(c_, root, run):
            if run['requests']['request-0001']['state'] == 'succeeded':
                save(c_, root, run)
                raise KeyboardInterrupt()
            save(c_, root, run)
        with patch.object(sets, 'BATCH_SIZE', 1), patch.object(sets, '_save_run', side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.execute(path)
        runfile = next(self.session.glob('set-*.json'))
        run = c.strict_json(runfile.read_bytes())
        old_id = run['requests']['request-0001']['attempts'][0]['run_id']
        result = self.execute(path, resume_set_run=run['set_run_id'])
        self.assertEqual(result['status'], 'ok', result)
        self.assertEqual(self.record(result)['requests']['request-0001']['attempts'][0]['run_id'], old_id)
        self.assertEqual([len(b) for b in self.batches], [1, 3])

    def test_individual_receipt_save_loss_requires_explicit_reassessment(self):
        self.make_separate_requests()
        path = self.build()
        save = sets._save_run
        def fail(c_, root, run):
            if run['requests']['request-0001']['state'] == 'succeeded':
                raise OSError('fake persistence failure')
            save(c_, root, run)
        with patch.object(sets, 'BATCH_SIZE', 1), patch.object(sets, '_save_run', side_effect=fail):
            result = self.execute(path)
        self.assertEqual(result['reason'], 'persistence_failed')
        run = self.record(result)
        self.assertTrue(next(iter(run['dispatches'].values()))['terminated'])
        self.assertIsNone(run['requests']['request-0001']['attempts'][0]['receipt'])
        before = len(self.batches)
        self.assertEqual(self.execute(path, resume_set_run=result['set_run_id'])['reason'],
                         'reassessment_required')
        self.assertEqual(len(self.batches), before)

    def test_termination_save_failure_does_not_allow_next_batch(self):
        path = self.build()
        save = sets._save_run
        def fail(c_, root, run):
            if any(d['terminated'] for d in run['dispatches'].values()):
                raise OSError('fake termination save failure')
            save(c_, root, run)
        with patch.object(sets, '_save_run', side_effect=fail):
            result = self.execute(path)
        self.assertEqual(result['reason'], 'execution_unconfirmed')
        self.assertFalse(next(iter(self.record(result)['dispatches'].values()))['terminated'])
        self.assertEqual(self.execute(path)['reason'], 'execution_unconfirmed')
        self.assertEqual(len(self.batches), 1)

    def test_final_save_notification_loss_never_reissued(self):
        path = self.build()
        save = sets._save_run
        def lose(c_, root, run):
            save(c_, root, run)
            if run['state'] == 'complete':
                raise OSError('fake notification loss after fsync')
        with patch.object(sets, '_save_run', side_effect=lose):
            result = self.execute(path)
        self.assertEqual(result['reason'], 'persistence_failed')
        self.assertEqual(self.execute(path, resume_set_run=result['set_run_id'])['reason'],
                         'completion_unconfirmed')
        self.assertEqual(self.check(path, result)['reason'], 'completion_unconfirmed')
        self.assertEqual(len(self.batches), 1)

    def test_set_execution_lock_check_and_double_resume_are_immediate(self):
        path = self.build()
        original = self.runner
        def running(*args, **kwargs):
            run = c.strict_json(next(self.session.glob('set-*.json')).read_bytes())
            start = time.monotonic()
            checked = sets.check_set(daily, self.session, path, run['set_run_id'])
            self.assertEqual(checked['reason'], 'set_busy')
            resumed = self.execute(path, resume_set_run=run['set_run_id'])
            self.assertEqual(resumed['reason'], 'session_busy')
            self.assertLess(time.monotonic()-start, 1)
            return original(*args, **kwargs)
        with patch.object(self, 'runner', side_effect=running):
            result = self.execute(path)
        self.assertEqual(result['status'], 'ok', result)

    def test_whole_set_budget_and_deadline_preflight_share_ordinary_ledger(self):
        self.make_separate_requests()
        path = self.build()
        self.session = self.root / 'budget-session'
        c.init_session(self.session, 3, time.time()+86400, backend='local')
        self.assertEqual(self.execute(path)['reason'], 'budget_exhausted')
        self.session = self.root / 'deadline-session'
        c.init_session(self.session, 100, time.time()+1, backend='local')
        self.assertEqual(self.execute(path)['reason'], 'deadline_exceeded')
        self.assertEqual(self.batches, [])

    def test_reuse_after_unrelated_evidence_refresh(self):
        path = self.build('baseline')
        first = self.execute(path)
        report = self.check(path, first)
        self.assertTrue(report['execution_complete'])
        self.snapshot['snapshot_id'] = str(uuid.uuid4())
        self.snapshot['evidence']['delta']['content']['text'] = 'fixed implementation return'
        changed = self.build('implementation-fixed')
        second = self.execute(changed)
        review = self.check(changed, second)
        self.assertTrue(review['coverage_complete'])
        # An unrelated evidence refresh permits explicit reuse without AI remapping.
        self.snapshot['snapshot_id'] = str(uuid.uuid4())
        self.snapshot['evidence']['review']['content'] = 'review return: follow up required'
        self.units['reuse_selectors'] = self.selectors(second)
        refreshed = self.build('review-return')
        third = self.execute(refreshed)
        confirmed = self.check(refreshed, third)
        self.assertTrue(confirmed['execution_complete'])
        self.assertIsNotNone(confirmed['units']['u0']['source']['receipt'])
        self.assertEqual(len(self.batches), 2)


@requires_cli
class SetProcessBoundaryTests(unittest.TestCase):
    def setUp(self):
        builder_tests.JudgeSetTests.setUp(self)

    def test_spawn_identity_before_first_input(self):
        output = self.root / 'received'
        command = [sys.executable, '-B', '-c',
                   'import sys,pathlib; data=sys.stdin.buffer.read(); pathlib.Path(sys.argv[1]).write_bytes(data)',
                   str(output)]
        def spawned(identity):
            if sys.platform == 'darwin':
                self.assertIsNone(identity['process_start_ticks'])
                self.assertIsNone(identity['owner_start_ticks'])
            else:
                self.assertGreater(identity['process_start_ticks'], 0)
            self.assertEqual(identity['owner_pid'], os.getpid())
            self.assertFalse(output.exists())
        done = []
        code, raw = daily.run_child(command, b'hello',
                                    on_spawn=spawned, on_terminated=lambda: done.append(True))
        self.assertEqual((code, raw), (0, b''))
        self.assertEqual(output.read_bytes(), b'hello')
        self.assertEqual(done, [True])

    def test_identity_save_failure_and_interrupt_reap_before_confirmation(self):
        for error in (OSError('fake save failure'), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                pids, done = [], []
                original = subprocess.Popen
                def launched(*args, **kwargs):
                    proc = original(*args, **kwargs)
                    pids.append(proc.pid)
                    return proc
                def spawned(identity):
                    raise error
                with patch.object(daily.subprocess, 'Popen', side_effect=launched):
                    with self.assertRaises(type(error)):
                        daily.run_child([sys.executable, '-B', '-c', 'import time; time.sleep(30)'],
                            b'no input', on_spawn=spawned,
                            on_terminated=lambda: done.append(True))
                with self.assertRaises(ChildProcessError):
                    os.waitpid(pids[0], os.WNOHANG)
                self.assertEqual(done, [True])

    def test_thread_start_failure_still_stops_and_reaps(self):
        done = []
        with patch.object(daily.threading.Thread, 'start', side_effect=RuntimeError('fake thread start')):
            with self.assertRaisesRegex(RuntimeError, 'fake thread start'):
                daily.run_child([sys.executable, '-B', '-c', 'import time; time.sleep(30)'], b'x', on_spawn=lambda identity: None,
                    on_terminated=lambda: done.append(True))
        self.assertEqual(done, [True])

    def test_cli_set_options_dispatch_and_read_only_receipt(self):
        with patch.object(daily, 'assess_batch') as batch, patch('sys.stdout', new_callable=io.StringIO):
            # This parser check fails before dispatch because no such set exists.
            code = daily.main(['assess-set', '--session', '/var/tmp/missing-judge-test-session',
                              '--set', '/var/tmp/missing-judge-test-set.json'])
        self.assertEqual(code, 2)
        batch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
