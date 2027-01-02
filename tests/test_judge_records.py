"""Offline target execution, durable evidence and read-only checks."""
import copy
import fcntl
from io import BytesIO, StringIO
import json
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
from judge import core as shared

c = daily.core
r = c.records


class JudgeRecordTests(unittest.TestCase):
    def setUp(self):
        self.root = judge_tmpdir(self, prefix='judge-record-test-')
        self.session = self.root / 'session'
        self.assertEqual(c.init_session(self.session, 30, time.time()+86400, backend='local')['status'], 'ok')
        self.env = patch.dict(os.environ, JUDGE_CONFIG=os.environ['JUDGE_CONFIG'], clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.assessment = dict(schema=1, work_id=str(uuid.uuid4()), purpose='implementation-return',
            revision=dict(contract=2, plan=2, stage=1), request=dict(
                state={'instruction': 'Add a timeout', 'files': ['client.py', 'config.py']},
                questions={
                    'q': dict(type='noul', instructions='Is the timeout used?'),
                    'choice': dict(type='choice', instructions='Classify',
                                   criteria={'yes': 'consistent', 'no': 'inconsistent'}),
                    'score': dict(type='score', instructions='Assess evidence',
                                  criteria=['missing', 'present'])}))
        self.document = dict(model=c.backends.REGISTRY['local'].MODEL, answers={
            'q': dict(type='noul', noul=0.2),
            'choice': dict(type='choice', choice='no', confidence=0.8,
                           probabilities={'yes': 0.1, 'no': 0.9}),
            'score': dict(type='score', score=0.75, confidence=0.5,
                          probabilities={'0': 0.25, '1': 0.75},
                          legend={'0': 'missing', '1': 'present'})},
            usage=dict(input_tokens=100, output_tokens=7))
        self.opener = FakeOpener(c.encoded(self.document))

    def runner(self, command, raw):
        self.assertEqual(command[-4:], ['--session', str(self.session), '--backend', 'local'])
        self.assertEqual(command[-5], 'assess')
        result = daily.worker.assess(self.session, raw, backend='local', opener=self.opener)
        return (0 if result['status'] == 'ok' else 2), c.encoded(result)

    def execute(self, assessment=None):
        return daily.assess(self.session, c.encoded(self.assessment if assessment is None else assessment),
                            runner=self.runner)

    def check(self, result, assessment=None, receipt=True):
        return daily.check(self.session, result['run_id'],
                           c.encoded(self.assessment if assessment is None else assessment),
                           result['receipt'] if receipt else None)

    def invocation(self, result):
        return self.session / ('invocation-' + result['run_id'] + '.json')

    def test_receipt_binds_each_input_with_fixed_ids_times_and_answers(self):
        run_id = str(uuid.uuid4())
        adapter = c.backends.REGISTRY['local']
        receipts = []
        now = time.time()
        for index, changes in enumerate(({}, dict(work_id=str(uuid.uuid4())),
                dict(revision=dict(self.assessment['revision'], plan=3)),
                dict(request=dict(self.assessment['request'], state='Different')))):
            self.session = self.root / str(index)
            c.init_session(self.session, 1, time.time()+3600, 'local')
            assessment = dict(self.assessment, **changes)
            with patch.object(time, 'time', return_value=now), patch.object(time, 'monotonic', return_value=10):
                started = daily.begin_assessment(self.session, assessment, adapter, run_id)
                result = daily.worker.assess(self.session, started[2], backend='local', opener=self.opener)
                finished = daily.finish_assessment(self.session, started, result, 0, adapter)
            self.assertEqual(self.check(finished, assessment)['match'], 'success')
            self.assertNotIn(finished['receipt'], receipts)
            receipts.append(finished['receipt'])
        record = c.strict_json(started[0].read_bytes())
        self.assertEqual(record['binding_sha256'], r.digest((self.session / record['binding_ref']).read_bytes()))
        record['binding_sha256'] = '0'*64
        raw = c.encoded(record)
        r.atomic_write(c, self.session, started[0], raw)
        finished['receipt']['invocation_sha256'] = r.digest(raw)
        self.assertEqual(self.check(finished, assessment)['match'], 'record_invalid')

    def test_failed_receipt_digest_checked(self):
        self.opener = FakeOpener(error=TimeoutError())
        failed = self.execute()
        self.assertEqual(self.check(failed)['match'], 'failed')
        failed['receipt']['invocation_sha256'] = '0'*64
        self.assertEqual(self.check(failed)['match'], 'record_invalid')

    def test_warm_ledger_rechecks_request_and_binding_bytes(self):
        self.assertEqual(self.execute()['status'], 'ok')
        def ledger():
            with r.snapshot(c, self.session) as journal_fd:
                return r.ledger_locked(c, self.session, journal_fd)
        expected = ledger()
        with patch.object(r, '_validate_call', wraps=r._validate_call) as derive:
            self.assertEqual(ledger(), expected)
            self.assertEqual(derive.call_count, 0)
        for filename in ('call-000001.request.json', 'call-000001.binding.json'):
            with self.subTest(filename=filename):
                path = self.session / filename
                original = path.read_bytes()
                path.write_bytes(original + b' ')
                with self.assertRaisesRegex(ValueError, '^session_invalid$'):
                    ledger()
                path.write_bytes(original)
                self.assertEqual(ledger(), expected)

    def replace(self, path, value):
        path.write_bytes(c.encoded(value))

    def test_warm_ledger_preserves_first_refusal_for_multiple_corrupt_files(self):
        self.assertEqual(self.execute()['status'], 'ok')
        path = self.session / 'call-000001.request.json'
        wire = c.strict_json(path.read_bytes())
        wire['questions'] = []
        path.write_bytes(c.encoded(wire))
        journal = self.session / 'journal.jsonl'
        entries = [c.strict_json(line) for line in journal.read_bytes().splitlines()]
        entries[1]['request_sha256'] = r.digest(path.read_bytes())
        journal.write_bytes(b''.join(c.encoded(entry) + b'\n' for entry in entries))
        bound = self.session / 'call-000001.binding.json'
        bound.write_bytes(bound.read_bytes() + b' ')
        with r.snapshot(c, self.session) as journal_fd:
            with self.assertRaisesRegex(ValueError, '^input_invalid$'):
                r.ledger_locked(c, self.session, journal_fd)

    def test_expanded_envelope_internal_and_nested_limits_are_independent(self):
        adapter = c.backends.REGISTRY['local']
        raw = c.encoded(self.assessment)
        for size in (294911, 294912, 294913):
            padded = raw+b' '*(size-len(raw))
            if size <= 294912:
                value, wire = r.envelope(c, padded, adapter)
                self.assertEqual(value, self.assessment)
            else:
                with self.assertRaisesRegex(ValueError, 'request_too_large'):
                    r.envelope(c, padded, adapter)
        for size in (327679, 327680, 327681):
            target = dict(run_id=str(uuid.uuid4()), assessment=self.assessment)
            encoded = c.encoded(target)
            result = daily.worker.assess(self.session, encoded+b' '*(size-len(encoded)), backend='local', opener=self.opener)
            self.assertEqual(result['status'], 'unavailable' if size == 327681 else 'ok')
            if size == 327681:
                self.assertEqual(result['reason'], 'request_too_large')
        self.assertEqual(len(self.opener.calls), 2)
        nested = copy.deepcopy(self.assessment)
        nested['request']['state'] = 'x'*262144
        self.assertLess(len(c.encoded(nested)), 294912)
        with self.assertRaisesRegex(ValueError, 'request_too_large'):
            r.envelope(c, nested, adapter)
        self.assertEqual((r.MAX_RECORD_BYTES, c.MAX_RESPONSE_BYTES), (1048576, 65536))

    def test_long_usage_reconstruction_rejects_standard_spoof(self):
        large = copy.deepcopy(self.assessment)
        large['request']['state'] = 'x'*40000
        adapter = c.backends.REGISTRY['custom']
        self.session = self.root / 'long'
        self.assertEqual(c.init_session(self.session, 2, time.time()+600, backend='custom')['status'], 'ok')
        document = dict(model=adapter.MODEL, answers=self.document['answers'],
                        usage=dict(input_tokens=262144, output_tokens=65536))

        def reply(adapter, wire, result, seconds):
            result['api_calls'] = 1
            return 0, c.encoded(document)

        def runner(command, raw):
            with patch.object(daily.worker, '_run_command', side_effect=reply):
                value = daily.worker.assess(self.session, raw, backend='custom')
            return 0, c.encoded(value)

        result = daily.assess(self.session, c.encoded(large), runner=runner)
        self.assertEqual(result['status'], 'ok', result)
        checked = self.check(result, large)
        self.assertEqual(checked['status'], 'ok', checked)
        self.assertEqual(checked['result']['usage'], document['usage'])
        saved = c.strict_json((self.session / 'call-000001.result.json').read_bytes())
        smallwire = c.validate_request(self.assessment['request'], backend=adapter.NAME)
        with self.assertRaisesRegex(ValueError, 'response_invalid'):
            r.validate_result(c, saved, smallwire, adapter, 1)
        longwire = c.validate_request(large['request'], backend=adapter.NAME)
        saved['usage']['input_tokens'] += 1
        with self.assertRaisesRegex(ValueError, 'response_invalid'):
            r.validate_result(c, saved, longwire, adapter, 1)

    @requires_cli
    def test_expanded_single_stdin_reads_only_limit_plus_sentinel(self):
        class Input(BytesIO):
            def read(self, size=-1):
                self.read_sizes.append(size)
                return super().read(size)
        stream = Input(b'x'*327682)
        stream.read_sizes = []
        with patch.object(c.sys, 'stdin', type('Stdin', (), {'buffer': stream})()), \
             patch.object(c.sys, 'stdout', StringIO()), \
             patch.object(daily.worker, 'assess', return_value=dict(status='unavailable')) as operation:
            self.assertEqual(daily.worker.main(['assess', '--session', str(self.session)]), 2)
        self.assertEqual(stream.read_sizes, [327681])
        self.assertEqual(stream.tell(), 327681)
        self.assertEqual(len(operation.call_args.args[1]), 327681)

    def test_wrapper_request_read_and_preserved_record_boundaries(self):
        for limit in (262144, 294912):
            path = self.root / ('input-'+str(limit)+'.json')
            c._create(path, b'x'*(limit+2))
            raw = daily.read_requests(str(path), limit)
            self.assertEqual(len(raw), limit+1)
        for size in (1048575, 1048576, 1048577):
            path = self.root / ('record-'+str(size)+'.json')
            c._create(path, b'x'*size)
            if size <= 1048576:
                self.assertEqual(len(r.read_private(c, path)), size)
            else:
                with self.assertRaisesRegex(ValueError, 'session_invalid'):
                    r.read_private(c, path)

    def test_success_returns_original_answers_and_check_has_no_effects(self):
        result = self.execute()
        self.assertEqual((result['status'], result['record_state']), ('ok', 'complete'))
        self.assertEqual(result['answers'], self.document['answers'])
        self.assertEqual(result['receipt']['run_id'], result['run_id'])
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.session.iterdir()}
        with patch.object(daily, 'core_command', side_effect=AssertionError('core command')), \
             patch.object(daily, 'run_child', side_effect=AssertionError('child')), \
             patch.object(shared, '_create', side_effect=AssertionError('write')), \
             patch.object(c.time, 'time', return_value=time.time()+172800):
            checked = self.check(result)
        self.assertEqual((checked['status'], checked['match'], checked['target_matched']),
                         ('ok', 'success', True))
        self.assertEqual(checked['result'], {k: v for k, v in result.items()
                                           if k not in ('run_id', 'receipt', 'record_state')})
        self.assertEqual(checked['record_ref'], dict(invocation=self.invocation(result).name, call=1))
        self.assertFalse(checked['execution_authorized'])
        self.assertEqual(before, {p.name: (p.read_bytes(), p.stat().st_mtime_ns)
                                  for p in self.session.iterdir()})
        self.assertEqual(len(self.opener.calls), 1)
        sent = json.loads(self.opener.calls[0][0].data)
        self.assertEqual(set(sent), {'model', 'state', 'questions'})
        self.assertNotIn(self.assessment['work_id'], self.opener.calls[0][0].data.decode())
        self.assertEqual(daily.status(self.session)['reserved'], 1)

    def test_outer_format_normalizes_but_target_values_do_not(self):
        result = self.execute()
        pretty = json.dumps(self.assessment, indent=2).encode()
        self.assertEqual(daily.check(self.session, result['run_id'], pretty, result['receipt'])['match'], 'success')
        changes = []
        for key, value in [('work_id', str(uuid.uuid4())), ('purpose', 'review-return')]:
            changed = copy.deepcopy(self.assessment)
            changed[key] = value
            changes.append(changed)
        for key in ('contract', 'plan', 'stage'):
            changed = copy.deepcopy(self.assessment)
            changed['revision'][key] += 1
            changes.append(changed)
        for state in ({'instruction': 'Add a timeout ', 'files': ['client.py', 'config.py']},
                      {'instruction': 'Add a timeout', 'files': ['config.py', 'client.py']}):
            changed = copy.deepcopy(self.assessment)
            changed['request']['state'] = state
            changes.append(changed)
        changed = copy.deepcopy(self.assessment)
        changed['request']['questions']['q']['instructions'] += '\n'
        changes.append(changed)
        changed = copy.deepcopy(self.assessment)
        changed['request']['questions']['choice']['criteria']['no'] = 'not covered'
        changes.append(changed)
        fields = ['work_id', 'purpose', 'revision', 'revision', 'revision',
                  'request', 'request', 'request', 'request']
        for changed, field in zip(changes, fields, strict=True):
            with self.subTest(changed=changed):
                checked = self.check(result, changed)
                self.assertEqual(checked['match'], 'target_mismatch')
                self.assertEqual(checked['mismatch_fields'], [field])
                self.assertFalse(checked['target_matched'])
                self.assertIsNone(checked['result'])
        checked = daily.check(self.session, result['run_id'], c.encoded(self.assessment),
                              result['receipt'], 'custom')
        self.assertEqual(checked['match'], 'target_mismatch')

    def test_envelope_schema_uuid_and_size_boundaries_refuse_before_child(self):
        bad = []
        for key, value in [('schema', True), ('work_id', '../escape'), ('purpose', 'Free text'),
                           ('revision', {'contract': 0, 'plan': 1, 'stage': None})]:
            changed = copy.deepcopy(self.assessment)
            changed[key] = value
            bad.append(c.encoded(changed))
        bad.append(c.encoded(dict(self.assessment, membership={})))
        bad.append(b'{"schema":1,"schema":1}')
        bad.append(b'NaN')
        bad.append(c.encoded(self.assessment)+b' '*(r.MAX_ASSESSMENT_BYTES+1))
        for raw in bad:
            with self.subTest(raw_size=len(raw)), patch.object(daily, 'run_child') as child:
                result = daily.assess(self.session, raw)
                self.assertEqual(result['status'], 'unavailable')
                self.assertNotIn('run_id', result)
                child.assert_not_called()
        self.assertEqual(list(self.session.glob('invocation-*')), [])
        exact = c.encoded(self.assessment)
        exact += b' '*(r.MAX_ASSESSMENT_BYTES-len(exact))
        result = daily.assess(self.session, exact, runner=self.runner)
        self.assertEqual(result['status'], 'ok')
        large = copy.deepcopy(self.assessment)
        large['request']['state'] = 'x' * c.MAX_REQUEST_BYTES
        self.assertEqual(self.execute(large)['reason'], 'request_too_large')
        self.assertEqual(len(self.opener.calls), 1)

    def test_receipt_missing_wrong_run_modified_and_unknown_keys(self):
        result = self.execute()
        checked = self.check(result, receipt=False)
        self.assertEqual((checked['match'], checked['reason']), ('incomplete', 'completion_unconfirmed'))
        for notification in (dict(result['receipt'], run_id=str(uuid.uuid4())),
                             dict(result['receipt'], invocation_sha256='0'*64),
                             dict(result['receipt'], other=True)):
            with self.subTest(notification=notification):
                checked = daily.check(self.session, result['run_id'], c.encoded(self.assessment), notification)
                self.assertEqual(checked['status'], 'unavailable')
                self.assertIsNone(checked['result'])

    def test_not_run_started_missing_session_and_missing_invocation(self):
        absent = str(uuid.uuid4())
        checked = daily.check(self.session, absent, c.encoded(self.assessment))
        self.assertEqual(checked['match'], 'not_run')
        started = daily.begin_assessment(self.session, self.assessment, c.backends.REGISTRY['local'])
        checked = daily.check(self.session, started[2]['run_id'], c.encoded(self.assessment))
        self.assertEqual((checked['match'], checked['target_matched']), ('incomplete', False))
        self.assertEqual(daily.check(self.root/'missing', absent, c.encoded(self.assessment))['match'],
                         'reference_unavailable')
        result = self.execute()
        self.invocation(result).unlink()
        self.assertEqual(self.check(result)['match'], 'reference_unavailable')

    def test_unbound_record_never_becomes_target_success(self):
        run_id = str(uuid.uuid4())
        c._create(self.session/f'invocation-{run_id}.json', c.encoded(dict(status='finished',
                  start_epoch=time.time(), elapsed_seconds=0, result=c._result('ok', model=c.backends.REGISTRY['local'].MODEL))))
        self.assertEqual(daily.check(self.session, run_id, c.encoded(self.assessment))['match'], 'record_invalid')

    def test_failure_without_binding_and_reserved_failure_keep_unknown_usage(self):
        failed = daily.assess(self.session, c.encoded(self.assessment),
            runner=lambda *_: (2, c.encoded(c._result(reason='auth_unavailable', model=c.backends.REGISTRY['local'].MODEL))))
        self.assertEqual((failed['record_state'], self.check(failed)['match']), ('complete', 'failed'))
        self.assertFalse(self.check(failed)['target_matched'])
        self.assertIsNone(failed['usage'])
        self.opener = FakeOpener(error=OSError('offline provider error'))
        reserved = self.execute()
        self.assertEqual((reserved['reason'], self.check(reserved)['match']), ('provider_failed', 'failed'))
        self.assertTrue(self.check(reserved)['target_matched'])
        changed = copy.deepcopy(self.assessment)
        changed['revision']['plan'] = 3
        self.assertEqual(self.check(reserved, changed)['match'], 'target_mismatch')
        self.assertEqual(daily.status(self.session)['unknown_usage_calls'], 1)
        self.assertEqual(len(self.opener.calls), 1)

    def test_stdout_success_requires_matching_saved_result(self):
        def wrong(command, raw):
            result = daily.worker.assess(self.session, raw, backend='local', opener=self.opener)
            result['answers']['q']['noul'] = 0.99
            return 0, c.encoded(result)
        result = daily.assess(self.session, c.encoded(self.assessment), runner=wrong)
        self.assertEqual((result['status'], result['record_state'], result['receipt']),
                         ('unavailable', 'incomplete', None))
        self.assertEqual(self.check(result)['match'], 'incomplete')
        fake = daily.assess(self.session, c.encoded(self.assessment),
            runner=lambda *_: (0, c.encoded(c._result('ok', model=c.backends.REGISTRY['local'].MODEL))))
        self.assertEqual(fake['record_state'], 'incomplete')
        self.assertIsNone(fake['receipt'])

    def test_result_revalidation_rejects_coherently_rehashed_bad_answers(self):
        mutations = [lambda d: d.update(model='wrong'),
                     lambda d: d['answers'].pop('q'),
                     lambda d: d['answers']['q'].update(noul=1.1),
                     lambda d: d['answers']['choice'].update(choice='missing'),
                     lambda d: d['answers']['choice'].update(confidence=True),
                     lambda d: d['answers']['choice'].update(probabilities={'yes': 0, 'no': 0}),
                     lambda d: d['answers']['score'].update(score=2),
                     lambda d: d['answers']['score'].update(legend={'0': 'wrong', '1': 'present'}),
                     lambda d: d.update(usage=None),
                     lambda d: d.update(usage=dict(input_tokens=-1, output_tokens=0)),
                     lambda d: d.update(api_calls=0),
                     lambda d: d.update(execution_authorized=True)]
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                result = self.execute()
                path = self.session/f"call-{result['call']:06d}.result.json"
                saved = json.loads(path.read_bytes())
                mutate(saved)
                self.replace(path, saved)
                invocation = json.loads(self.invocation(result).read_bytes())
                invocation.update(result=saved, result_sha256=r.digest(path.read_bytes()))
                self.replace(self.invocation(result), invocation)
                result['receipt']['invocation_sha256'] = r.digest(self.invocation(result).read_bytes())
                self.assertEqual(self.check(result)['match'], 'record_invalid')

    def test_missing_result_and_binding_are_reference_unavailable(self):
        first = self.execute()
        (self.session/'call-000001.result.json').unlink()
        self.assertEqual(self.check(first)['match'], 'reference_unavailable')
        (self.session/'call-000001.binding.json').unlink()
        self.assertEqual(self.check(first)['match'], 'reference_unavailable')

    def test_corrupt_request_binding_journal_and_invocation_are_not_mismatch(self):
        for artifact, next_status, new_calls in (('request', 'unavailable', 0),
                                                ('binding', 'unavailable', 0),
                                                ('journal', 'unavailable', 0),
                                                ('invocation', 'ok', 1)):
            with self.subTest(artifact=artifact):
                # Independent session so one corruption cannot mask another.
                self.session = self.root / artifact
                self.assertEqual(c.init_session(self.session, 30, time.time()+86400, backend='local')['status'], 'ok')
                result = self.execute()
                path = (self.session/'journal.jsonl' if artifact == 'journal' else
                        self.invocation(result) if artifact == 'invocation' else
                        self.session/f'call-000001.{artifact}.json')
                path.write_bytes(b'{broken')
                changed = copy.deepcopy(self.assessment)
                changed['purpose'] = 'different'
                self.assertEqual(self.check(result, changed)['match'], 'record_invalid')
                before = len(self.opener.calls)
                failed = self.execute()
                self.assertEqual(failed['status'], next_status)
                self.assertEqual(len(self.opener.calls), before+new_calls)

    def test_permissions_symlink_hardlink_fifo_and_owner_refuse(self):
        result = self.execute()
        path = self.invocation(result)
        original = path.read_bytes()
        path.chmod(0o644)
        self.assertEqual(self.check(result)['match'], 'record_invalid')
        path.chmod(0o600)
        path.unlink()
        outside = self.root/'outside'
        outside.write_bytes(original)
        outside.chmod(0o600)
        path.symlink_to(outside)
        self.assertEqual(self.check(result)['match'], 'record_invalid')
        path.unlink()
        os.link(outside, path)
        self.assertEqual(self.check(result)['match'], 'record_invalid')
        path.unlink()
        os.mkfifo(path, 0o600)
        self.assertEqual(self.check(result)['match'], 'record_invalid')
        path.unlink()
        c._create(path, original)
        with patch.object(c.os, 'getuid', return_value=os.getuid()+1):
            self.assertEqual(self.check(result)['match'], 'record_invalid')

    def test_journal_and_records_contention_refuse_without_wait_or_provider(self):
        result = self.execute()
        for name in ('journal.jsonl', 'records.lock'):
            with self.subTest(lock=name), (self.session/name).open('rb') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                before = time.monotonic()
                checked = self.check(result)
                self.assertEqual((checked['match'], checked['reason']), ('unavailable', 'session_busy'))
                self.assertLess(time.monotonic()-before, 0.2)
                with patch.object(daily, 'run_child') as child:
                    refused = daily.assess(self.session, c.encoded(self.assessment))
                child.assert_not_called()
                self.assertEqual(refused['reason'], 'session_busy')
        self.assertEqual(len(self.opener.calls), 1)

    def test_check_never_creates_missing_records_lock_or_repairs_session(self):
        (self.session/'records.lock').unlink()
        self.assertEqual(daily.check(self.session, str(uuid.uuid4()), c.encoded(self.assessment))['match'],
                         'reference_unavailable')
        self.assertFalse((self.session/'records.lock').exists())
        result = self.execute()
        self.assertEqual(result['status'], 'unavailable')
        self.assertFalse((self.session/'records.lock').exists())

    def test_binding_failure_prevents_reservation_and_transport(self):
        original = c._create
        def create(path, raw, mode=0o600):
            if path.name.endswith('.binding.json'):
                raise OSError('offline disk error')
            return original(path, raw, mode)
        with patch.object(shared, '_create', side_effect=create):
            result = self.execute()
        self.assertEqual(result['status'], 'unavailable')
        self.assertEqual(len(self.opener.calls), 0)
        self.assertEqual(len((self.session/'journal.jsonl').read_bytes().splitlines()), 1)
        self.assertEqual(self.check(result)['match'], 'failed')

    def test_journal_sync_failure_never_starts_transport(self):
        original = c._write
        def write(fd, raw):
            if raw.endswith(b'\n') and b'"reserved"' in raw:
                raise OSError('offline journal sync error')
            return original(fd, raw)
        with patch.object(shared, '_write', side_effect=write):
            result = self.execute()
        self.assertEqual(result['status'], 'unavailable')
        self.assertEqual(len(self.opener.calls), 0)
        self.assertEqual(len((self.session/'journal.jsonl').read_bytes().splitlines()), 1)
        self.assertEqual(self.check(result)['match'], 'failed')

    def test_result_persistence_failure_remains_incomplete_after_real_reservation(self):
        original = c._create
        def create(path, raw, mode=0o600):
            if path.name.endswith('.result.json'):
                raise OSError('offline result persistence error')
            return original(path, raw, mode)
        with patch.object(shared, '_create', side_effect=create):
            result = self.execute()
        self.assertEqual((result['status'], result['record_state'], result['receipt']),
                         ('unavailable', 'incomplete', None))
        self.assertEqual(len(self.opener.calls), 1)
        self.assertEqual(daily.status(self.session)['unknown_usage_calls'], 1)
        checked = self.check(result)
        self.assertEqual((checked['match'], checked['target_matched']), ('incomplete', True))

    def test_binding_and_request_are_durable_before_transport_and_reuse_run_refuses(self):
        target = dict(run_id=str(uuid.uuid4()), assessment=self.assessment)
        def before(request):
            entries = [json.loads(line) for line in (self.session/'journal.jsonl').read_bytes().splitlines()]
            self.assertEqual(entries[-1]['run_id'], target['run_id'])
            binding = (self.session/'call-000001.binding.json').read_bytes()
            self.assertEqual(entries[-1]['binding_sha256'], r.digest(binding))
            self.assertEqual(entries[-1]['request_sha256'], r.digest(request.data))
        opener = FakeOpener(c.encoded(self.document), before=before)
        first = daily.worker.assess(self.session, target, backend='local', opener=opener)
        second = daily.worker.assess(self.session, target, backend='local', opener=opener)
        self.assertEqual(first['status'], 'ok')
        self.assertEqual(second['status'], 'unavailable')
        self.assertEqual(len(opener.calls), 1)

    def test_malformed_partial_record_cannot_hide_behind_target_mismatch(self):
        result = self.execute()
        path = self.invocation(result)
        value = json.loads(path.read_bytes())
        value.update(status='started')
        self.replace(path, value)
        changed = copy.deepcopy(self.assessment)
        changed['purpose'] = 'other-purpose'
        self.assertEqual(self.check(result, changed)['match'], 'record_invalid')

    def test_stdout_numeric_representation_difference_is_rejected(self):
        self.document['answers']['q']['noul'] = 1
        self.opener = FakeOpener(c.encoded(self.document))
        def changed(command, raw):
            result = daily.worker.assess(self.session, raw, backend='local', opener=self.opener)
            result['answers']['q']['noul'] = 1.0
            return 0, c.encoded(result)
        result = daily.assess(self.session, c.encoded(self.assessment), runner=changed)
        self.assertEqual(result['record_state'], 'incomplete')
        self.assertIsNone(result['receipt'])

    def test_directory_sync_failure_after_replace_never_issues_receipt(self):
        original = c._sync_dir
        def sync(path):
            if any(json.loads(p.read_bytes()).get('status') == 'finished'
                   for p in self.session.glob('invocation-*')):
                raise OSError('offline directory sync error')
            return original(path)
        with patch.object(shared, '_sync_dir', side_effect=sync):
            result = self.execute()
        self.assertEqual((result['reason'], result['record_state'], result['receipt']),
                         ('persistence_failed', 'incomplete', None))
        self.assertEqual(self.check(result)['reason'], 'completion_unconfirmed')
        self.assertEqual(len(self.opener.calls), 1)

    def test_membership_is_reserved_and_full_match_required(self):
        member = dict(set_run_id=str(uuid.uuid4()), set_sha256='a'*64, snapshot_sha256='b'*64,
            request_id='request-1', units=[dict(unit_id='unit-1', question_ids=['q', 'choice', 'score'],
                definition_sha256='c'*64, dependencies_sha256='d'*64)])
        started = daily.begin_assessment(self.session, self.assessment, c.backends.REGISTRY['local'], member=member)
        result = daily.worker.assess(self.session, c.encoded(started[2]), backend='local', opener=self.opener)
        finished = daily.finish_assessment(self.session, started, result, 0.1, c.backends.REGISTRY['local'])
        self.assertEqual(finished['status'], 'ok')
        bound = json.loads((self.session/'call-000001.binding.json').read_bytes())
        self.assertEqual(bound['membership'], member)
        normal = self.check(finished)
        self.assertEqual(normal['match'], 'target_mismatch')
        checked = daily.check(self.session, finished['run_id'], c.encoded(self.assessment),
                              finished['receipt'], member=member)
        self.assertEqual(checked['match'], 'success')
        changed = copy.deepcopy(member)
        changed['snapshot_sha256'] = 'e'*64
        self.assertEqual(daily.check(self.session, finished['run_id'], c.encoded(self.assessment),
                                    finished['receipt'], member=changed)['match'], 'target_mismatch')
        invalid = copy.deepcopy(member)
        invalid['units'][0]['question_ids'].append('q')
        with self.assertRaises(ValueError):
            r.membership(c, invalid, self.assessment['request']['questions'])

    def test_assess_and_ask_share_budget_and_new_run_is_explicit(self):
        self.session = self.root/'bounded'
        self.assertEqual(c.init_session(self.session, 2, time.time()+86400, backend='local')['status'], 'ok')
        first = self.execute()
        ordinary = daily.worker.ask(self.session, self.assessment['request'], backend='local', opener=self.opener)
        self.assertEqual(ordinary['call'], 2)
        self.assertNotIn('run_id', ordinary)
        second = self.execute()
        self.assertNotEqual(first['run_id'], second['run_id'])
        self.assertEqual(second['reason'], 'budget_exhausted')
        self.assertEqual(len(self.opener.calls), 2)
        self.assertEqual(self.check(first)['match'], 'success')

    @requires_cli
    def test_cli_assessment_and_receipt_files_and_exit_codes(self):
        assessment_path = self.root/'assessment.json'
        assessment_path.write_bytes(c.encoded(self.assessment))
        result = self.execute()
        receipt_path = self.root/'receipt.json'
        receipt_path.write_bytes(c.encoded(result['receipt']))
        command = [sys.executable, '-B', str(ROOT/'bin/judge'), 'check', '--session', str(self.session),
                   '--assessment', str(assessment_path), '--run-id', result['run_id'],
                   '--receipt', str(receipt_path)]
        process = subprocess.run(command, capture_output=True, timeout=5)
        self.assertEqual(process.returncode, 0)
        self.assertEqual(json.loads(process.stdout)['match'], 'success')
        receipt_path.write_bytes(b'x'*1025)
        process = subprocess.run(command, capture_output=True, timeout=5)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(json.loads(process.stdout)['reason'], 'input_invalid')
        link = self.root/'linked'
        link.symlink_to(assessment_path)
        command[command.index(str(assessment_path))] = str(link)
        process = subprocess.run(command, capture_output=True, timeout=5)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(json.loads(process.stdout)['reason'], 'input_invalid')
        with patch.object(daily.sys, 'stdout', StringIO()) as output, \
             patch.object(daily, 'assess', return_value=result) as assess:
            code = daily.main(['assess', '--session', str(self.session),
                               '--assessment', str(assessment_path)])
        self.assertEqual(code, 0)
        assess.assert_called_once_with(str(self.session), c.encoded(self.assessment), None)
        self.assertEqual(json.loads(output.getvalue())['run_id'], result['run_id'])

    @requires_cli
    def test_cli_session_assessment_aliases_refuse_before_save_auth_or_dispatch(self):
        internal = self.session/'assessment-input.json'
        c._create(internal, c.encoded(self.assessment))
        alias = self.root/'session-alias'
        alias.symlink_to(self.session, target_is_directory=True)
        other = self.root/'other'
        other.mkdir(mode=0o700)
        lexical = other/'..'/'session'/'assessment-input.json'
        paths = (internal, alias/'assessment-input.json', lexical,
                 Path(os.path.normpath(str(lexical))))
        before = {p.name: p.read_bytes() for p in self.session.iterdir()}
        for command in ('assess', 'check'):
            for path in paths:
                with self.subTest(command=command, path=str(path)):
                    argv = [command, '--session', str(self.session), '--assessment', str(path)]
                    if command == 'check':
                        argv += ['--run-id', str(uuid.uuid4())]
                    output = StringIO()
                    with patch.object(daily.sys, 'stdout', output), \
                         patch.object(daily, 'assess') as assess, \
                         patch.object(daily, 'check') as check, \
                         patch.object(shared, '_create') as save, \
                         patch.object(daily, 'core_command') as make_command, \
                         patch.object(daily, 'run_child') as child:
                        code = daily.main(argv)
                    self.assertEqual(code, 2)
                    self.assertEqual(json.loads(output.getvalue())['reason'], 'input_invalid')
                    assess.assert_not_called()
                    check.assert_not_called()
                    save.assert_not_called()
                    make_command.assert_not_called()
                    child.assert_not_called()
                    self.assertEqual(before, {p.name: p.read_bytes() for p in self.session.iterdir()})

    @requires_cli
    def test_cli_external_private_assessment_passes_both_single_command_guards(self):
        external = self.root/'external-assessment.json'
        c._create(external, c.encoded(self.assessment))
        run_id = str(uuid.uuid4())
        expected = c._result('ok', model=c.backends.REGISTRY['local'].MODEL)
        for command in ('assess', 'check'):
            with self.subTest(command=command):
                argv = [command, '--session', str(self.session), '--assessment', str(external)]
                if command == 'check':
                    argv += ['--run-id', run_id]
                output = StringIO()
                with patch.object(daily.sys, 'stdout', output), \
                     patch.object(daily, command, return_value=expected) as operation:
                    code = daily.main(argv)
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(output.getvalue()), expected)
                expected_args = ((str(self.session), c.encoded(self.assessment), None)
                                 if command == 'assess' else
                                 (str(self.session), run_id, c.encoded(self.assessment), None, None))
                operation.assert_called_once_with(*expected_args)


class AssessBatchBoundsTests(unittest.TestCase):
    """Internal batch limits match the production set's sixteen targets."""
    setUp = JudgeRecordTests.setUp

    def targets(self, count):
        return [dict(run_id=str(uuid.uuid4()), assessment=self.assessment) for _ in range(count)]

    def test_core_sixteen_requests_execute_but_seventeen_refuse_whole_batch(self):
        targets = self.targets(16)
        raw = b'\n'.join(c.encoded(target) for target in targets)+b'\n'
        results = list(daily.worker.assess_batch(self.session, raw, backend='local', opener=self.opener))
        self.assertEqual([result['status'] for result in results], ['ok']*16)
        self.assertEqual([result['call'] for result in results], list(range(1, 17)))
        self.assertEqual(len(self.opener.calls), 16)
        before = {p.name: p.read_bytes() for p in self.session.iterdir()}
        refused = list(daily.worker.assess_batch(self.session, raw+c.encoded(self.targets(1)[0])+b'\n',
                                     backend='local', opener=self.opener))
        self.assertEqual(len(refused), 1)
        self.assertEqual((refused[0]['status'], refused[0]['reason']), ('unavailable', 'input_invalid'))
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.session.iterdir()})
        self.assertEqual(len(self.opener.calls), 16)

    def test_whole_input_bytes_refuse_before_provider_or_storage(self):
        raw = b'x' * (c.MAX_ASSESS_BATCH_BYTES+1)
        before = {p.name: p.read_bytes() for p in self.session.iterdir()}
        results = list(daily.worker.assess_batch(self.session, raw, backend='local', opener=self.opener))
        self.assertEqual(len(results), 1)
        self.assertEqual((results[0]['status'], results[0]['reason']), ('unavailable', 'input_invalid'))
        self.assertEqual(len(self.opener.calls), 0)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.session.iterdir()})

    def test_assess_aggregate_below_exact_and_plus_one(self):
        self.assertEqual(c.MAX_ASSESS_BATCH_BYTES, 2097168)
        target = c.encoded(self.targets(1)[0])
        for delta in (-1, 0, 1):
            # Seven maximum-size physical rows fit individually; the tail is
            # another complete target padded to the exact aggregate boundary.
            prefix = (target+b' '*(327680-len(target))+b'\n')*6
            tail = target+b' '*(2097168+delta-len(prefix)-len(target))
            raw = prefix+tail
            self.assertEqual(len(raw), 2097168+delta)
            self.assertTrue(all(len(line) <= 327680 for line in raw.splitlines()))
            with patch.object(daily.worker, 'assess', return_value=dict(status='ok')) as operation:
                results = list(daily.worker.assess_batch(self.session, raw, backend='local', opener=self.opener))
            self.assertEqual(len(results), 1 if delta == 1 else 7)
            self.assertEqual(operation.call_count, 0 if delta == 1 else 7)
            if delta == 1:
                self.assertEqual(results[0]['reason'], 'input_invalid')
        self.assertEqual(len(self.opener.calls), 0)

    @requires_cli
    def test_internal_main_consumes_only_two_mib_bound_plus_sentinel(self):
        # The stream contains more data than the CLI may consume. Inspect the
        # actual requested read and stream position, rather than allocating the
        # previous 131 MB buffer or only asserting a named constant.
        class Input(BytesIO):
            def read(self, size=-1):
                self.read_sizes.append(size)
                return super().read(size)
        stream = Input(b'x' * 2097170)
        stream.read_sizes = []
        stdin = type('Stdin', (), {'buffer': stream})()
        output = StringIO()
        with patch.object(c.sys, 'stdin', stdin), patch.object(c.sys, 'stdout', output), \
             patch.object(daily.worker, 'assess', side_effect=AssertionError('dispatch forbidden')):
            code = daily.worker.main(['assess-batch', '--session', str(self.session)])
        self.assertEqual(code, 2)
        self.assertEqual(stream.read_sizes, [2097169])
        self.assertEqual(stream.tell(), 2097169)
        self.assertEqual(stream.getbuffer().nbytes-stream.tell(), 1)
        self.assertEqual(json.loads(output.getvalue())['reason'], 'input_invalid')
        self.assertEqual(list(self.session.glob('call-*')), [])

    def test_wrapper_sixteen_and_seventeen_share_preflight_limit(self):
        targets = self.targets(16)
        def runner(command, raw, **hooks):
            self.assertEqual(hooks['count'], 16)
            for result in daily.worker.assess_batch(self.session, raw, backend='local', opener=self.opener):
                hooks['on_result'](result)
            hooks['on_terminated']()
            return 0, b''
        results = daily.assess_batch(self.session, targets, runner=runner)
        self.assertEqual([result['status'] for result in results], ['ok']*16)
        self.assertEqual([result['run_id'] for result in results], [target['run_id'] for target in targets])
        before = {p.name: p.read_bytes() for p in self.session.iterdir()}
        with patch.object(daily, 'run_child') as child, patch.object(daily, 'core_command') as make_command:
            with self.assertRaisesRegex(ValueError, 'input_invalid'):
                daily.assess_batch(self.session, self.targets(17))
        child.assert_not_called()
        make_command.assert_not_called()
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.session.iterdir()})
        self.assertEqual(len(self.opener.calls), 16)

    def test_wrapper_oversized_request_and_aggregate_refuse_before_invocation(self):
        large = copy.deepcopy(self.assessment)
        large['request']['state'] = 'x'*262144
        invalid = dict(run_id=str(uuid.uuid4()), assessment=large)
        before = {p.name: p.read_bytes() for p in self.session.iterdir()}
        with patch.object(daily, 'run_child') as child, patch.object(daily, 'core_command') as make_command:
            with self.assertRaisesRegex(ValueError, 'request_too_large'):
                daily.assess_batch(self.session, [invalid])
        child.assert_not_called()
        make_command.assert_not_called()
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.session.iterdir()})
        # A smaller injected aggregate budget exercises its separate guard even
        # though every target individually fits the normal internal/wire caps.
        targets = self.targets(2)
        raw = b'\n'.join(c.encoded(target) for target in targets)+b'\n'
        with patch.object(c, 'MAX_ASSESS_BATCH_BYTES', len(raw)-1), \
             patch.object(daily, 'run_child') as child, patch.object(daily, 'core_command') as make_command:
            with self.assertRaisesRegex(ValueError, 'request_too_large'):
                daily.assess_batch(self.session, targets)
        child.assert_not_called()
        make_command.assert_not_called()
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.session.iterdir()})


class OrdinaryPersistenceTests(unittest.TestCase):
    """Ordinary output keeps only diagnostics tied to this new reservation."""
    setUp = JudgeRecordTests.setUp

    def request(self):
        return c.encoded(self.assessment['request'])

    def run_ordinary(self, alter=None):
        self.child_result = None
        def runner(command, raw):
            result = daily.worker.ask(self.session, raw, backend='local', opener=self.opener)
            self.child_result = copy.deepcopy(result)
            if alter is not None:
                alter(result)
            return (0 if result['status'] == 'ok' else 2), c.encoded(result)
        return daily.ask(self.session, self.request(), runner=runner)

    def test_real_core_result_save_failure_keeps_call_attempt_and_elapsed(self):
        original = c._create
        def create(path, raw, mode=0o600):
            if path.name.endswith('.result.json'):
                raise OSError('offline result save failure')
            return original(path, raw, mode)
        with patch.object(shared, '_create', side_effect=create):
            result = self.run_ordinary()
        self.assertEqual((result['status'], result['reason'], result['call'], result['api_calls']),
                         ('unavailable', 'persistence_failed', 1, 1))
        self.assertEqual(result['elapsed_seconds'], self.child_result['elapsed_seconds'])
        self.assertEqual(result['answers'], {})
        self.assertIsNone(result['usage'])
        self.assertIsNone(self.child_result['usage'])
        self.assertEqual(len(self.opener.calls), 1)
        self.assertEqual(daily.status(self.session)['reserved'], 1)
        self.assertEqual(daily.status(self.session)['unknown_usage_calls'], 1)
        invocation = json.loads(next(self.session.glob('invocation-*')).read_bytes())
        self.assertEqual(invocation['status'], 'started')

    def test_lost_success_result_never_returns_answers_or_usage(self):
        result = self.run_ordinary(lambda value: (self.session/f"call-{value['call']:06d}.result.json").unlink())
        self.assertEqual((result['status'], result['reason'], result['call'], result['api_calls']),
                         ('unavailable', 'persistence_failed', 1, 1))
        self.assertEqual(result['elapsed_seconds'], self.child_result['elapsed_seconds'])
        self.assertEqual(self.child_result['usage'], self.document['usage'])
        self.assertIsNone(result['usage'])
        self.assertEqual(result['answers'], {})
        self.assertEqual(daily.status(self.session)['unknown_usage_calls'], 1)

    def test_invalid_stdout_never_preserves_unverified_attempt_or_elapsed(self):
        def alter(value):
            (self.session/f"call-{value['call']:06d}.result.json").unlink()
            value.update(api_calls=99, elapsed_seconds=-1, usage={'input_tokens': 999999, 'output_tokens': 1})
        result = self.run_ordinary(alter)
        self.assertEqual((result['status'], result['reason'], result['call']),
                         ('unavailable', 'session_invalid', 1))
        self.assertEqual((result['api_calls'], result['elapsed_seconds']), (0, 0.0))
        self.assertIsNone(result['usage'])
        self.assertEqual(result['answers'], {})

    def test_saved_stdout_disagreement_does_not_preserve_attempt_diagnostics(self):
        result = self.run_ordinary(lambda value: value.update(elapsed_seconds=value['elapsed_seconds']+1))
        self.assertEqual((result['status'], result['reason'], result['call']),
                         ('unavailable', 'session_invalid', 1))
        self.assertEqual((result['api_calls'], result['elapsed_seconds']), (0, 0.0))
        self.assertEqual(daily.status(self.session)['usage'], self.document['usage'])

    def test_final_invocation_failure_keeps_validated_diagnostics_but_not_usage(self):
        with patch.object(r, 'atomic_write', side_effect=OSError('offline invocation save failure')):
            result = self.run_ordinary()
        self.assertEqual((result['status'], result['reason'], result['call'], result['api_calls']),
                         ('unavailable', 'persistence_failed', 1, 1))
        self.assertEqual(result['elapsed_seconds'], self.child_result['elapsed_seconds'])
        self.assertIsNone(result['usage'])
        self.assertEqual(daily.status(self.session)['usage'], self.document['usage'])

    def test_other_request_old_call_and_target_reservation_are_not_retained(self):
        ordinary = daily.worker.ask(self.session, self.request(), backend='local', opener=self.opener)
        old = daily.ask(self.session, self.request(),
                        runner=lambda *_: (0, c.encoded(ordinary)))
        self.assertEqual(old['status'], 'unavailable')
        self.assertNotIn('call', old)
        target = dict(run_id=str(uuid.uuid4()), assessment=self.assessment)
        def targeted(command, raw):
            value = daily.worker.assess(self.session, target, backend='local', opener=self.opener)
            return 0, c.encoded(value)
        rejected = daily.ask(self.session, self.request(), runner=targeted)
        self.assertEqual(rejected['status'], 'unavailable')
        self.assertNotIn('call', rejected)
        def different(command, raw):
            request = copy.deepcopy(self.assessment['request'])
            request['state'] = 'another request'
            value = daily.worker.ask(self.session, request, backend='local', opener=self.opener)
            (self.session/f"call-{value['call']:06d}.result.json").unlink()
            return 0, c.encoded(value)
        rejected = daily.ask(self.session, self.request(), runner=different)
        self.assertEqual(rejected['status'], 'unavailable')
        self.assertNotIn('call', rejected)
        self.assertEqual(rejected['api_calls'], 0)
        self.assertIsNone(rejected['usage'])


@requires_cli
class TargetBatchTests(unittest.TestCase):
    """Real subprocess core with a synthetic stdlib opener, no network."""
    setUp = JudgeRecordTests.setUp

    def script(self, partial=False, lose_result=False):
        path = self.root/'offline-child.py'
        path.write_text('''import importlib.util,json,sys
from io import BytesIO
from pathlib import Path
sys.path.insert(0, %r)
from judge import worker as core
core.backends.load_snapshot()
document=json.loads(%r)
class Transport:
    def open(self, request, timeout):
        return BytesIO(core.encoded(document))
operation=sys.argv[1]
session=sys.argv[2]
raw=sys.stdin.buffer.read()
lines=raw.splitlines()
for n,line in enumerate(lines):
    value=core.assess(session,line,backend='local',opener=Transport()) if operation=='assess-batch' else core.ask(session,line,backend='local',opener=Transport())
    if %r:
        (Path(session)/('call-%%06d.result.json' %% value['call'])).unlink()
    print(core.encoded(value).decode(),flush=True)
    if %r and n==0:
        sys.exit(core.STOPPED)
''' % (str(ROOT), json.dumps(dict(self.document, model='test-model')), lose_result, partial))
        return path

    def batch_command(self, script):
        return lambda root, adapter, operation: [sys.executable, '-B', str(script), operation, str(root)]

    def local(self):
        self.session = self.root/'local'
        self.assertEqual(c.init_session(self.session, 30, time.time()+86400, 'local')['status'], 'ok')

    def test_target_batch_finalizes_after_child_stop_and_preserves_partial_success(self):
        for partial in (False, True):
            with self.subTest(partial=partial):
                self.session = self.root/('partial' if partial else 'complete')
                self.assertEqual(c.init_session(self.session, 30, time.time()+86400, 'local')['status'], 'ok')
                targets = [dict(run_id=str(uuid.uuid4()), assessment=self.assessment) for _ in range(2)]
                script = self.script(partial)
                original = daily.finish_assessment
                def finish(*args, **kwargs):
                    # Child leader has been reaped before any records publication.
                    self.assertEqual(c.threading.enumerate(), [c.threading.main_thread()])
                    return original(*args, **kwargs)
                with patch.object(daily, 'core_command', side_effect=self.batch_command(script)), \
                     patch.object(daily, 'finish_assessment', side_effect=finish):
                    results = daily.assess_batch(self.session, targets, 'local')
                self.assertEqual(results[0]['status'], 'ok')
                self.assertEqual(results[0]['run_id'], targets[0]['run_id'])
                self.assertEqual(results[1]['status'], 'unavailable' if partial else 'ok')
                checked = daily.check(self.session, results[0]['run_id'], c.encoded(self.assessment),
                                      results[0]['receipt'], 'local')
                self.assertEqual(checked['match'], 'success')
                self.assertEqual(daily.status(self.session)['reserved'], 1 if partial else 2)

    def test_normal_batch_parent_does_not_compete_with_next_core_row(self):
        self.local()
        script = self.script()
        raw = c.encoded(self.assessment['request'])
        with patch.object(daily, 'core_command', side_effect=self.batch_command(script)):
            results = daily.ask_batch(self.session, raw+b'\n'+raw+b'\n', 'local')
        self.assertEqual([result['status'] for result in results], ['ok', 'ok'])
        self.assertEqual([result['call'] for result in results], [1, 2])
        self.assertEqual(daily.status(self.session)['incomplete_invocations'], 0)

    def test_normal_batch_lost_results_preserve_new_call_numbers_and_attempts(self):
        self.local()
        script = self.script(lose_result=True)
        raw = c.encoded(self.assessment['request'])
        with patch.object(daily, 'core_command', side_effect=self.batch_command(script)):
            results = daily.ask_batch(self.session, raw+b'\n'+raw+b'\n', 'local')
        self.assertEqual([result['status'] for result in results], ['unavailable', 'unavailable'])
        self.assertEqual([result['reason'] for result in results], ['persistence_failed', 'persistence_failed'])
        self.assertEqual([result['call'] for result in results], [1, 2])
        self.assertEqual([result['api_calls'] for result in results], [1, 1])
        self.assertEqual([result['usage'] for result in results], [None, None])
        self.assertEqual(daily.status(self.session)['reserved'], 2)
        self.assertEqual(daily.status(self.session)['unknown_usage_calls'], 2)


if __name__ == '__main__':
    unittest.main()
