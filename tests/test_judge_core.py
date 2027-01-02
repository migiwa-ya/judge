"""Offline behavior tests for the generic Judge tool; never contact a provider."""
import copy
import fcntl
import hashlib
import json
import marshal
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest
import urllib.error
from collections import OrderedDict
from types import MappingProxyType
from unittest.mock import patch

from judge_tmpdir import judge_tmpdir, requires_cli

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


sys.path.insert(0, str(ROOT))
from judge import core as shared, worker
from judge.worker import core as judge

FAKE_KEY = 'offline-unit-test-key-never-a-real-secret'
BASE_RESULT_KEYS = {'status', 'reason', 'answers', 'model', 'usage', 'api_calls',
                    'elapsed_seconds', 'advisory', 'execution_authorized'}
ASK_RESULT_KEYS = BASE_RESULT_KEYS | {'call'}


def raw_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()


class FakeResponse:
    def __init__(self, raw):
        self.raw = raw
        self.read_sizes = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size):
        self.read_sizes.append(size)
        return self.raw[:size]


class FakeOpener:
    def __init__(self, raw=b'', error=None, before=None):
        self.response = FakeResponse(raw)
        self.error = error
        self.before = before
        self.calls = []

    def open(self, request, timeout):
        self.calls.append((request, timeout))
        if self.before:
            self.before(request)
        if self.error:
            raise self.error
        return self.response


class InterruptTests(unittest.TestCase):
    def test_interrupt_before_result_is_not_replaced(self):
        with patch.object(judge.backends, 'resolve_by_name', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                judge.ask(judge, '/nonexistent', {}, backend='local', send=None)


class DuplicateTests(unittest.TestCase):
    def test_duplicate_preserves_types_order_aliases_and_independence(self):
        shared = [{'nested': [1, 'two']}]
        value = {
            'bool': True,
            'int': 1,
            'float': 1.25,
            'str': 'text',
            'bytes': b'canonical',
            'tuple': ('item', 2, [3]),
            'left': shared,
            'right': shared,
            'ordered': {'z': 1, 'a': 2},
        }

        duplicate = judge.duplicate(value)

        self.assertEqual(duplicate, copy.deepcopy(value))
        self.assertEqual(list(duplicate), list(value))
        seen, reverse = {}, {}

        def assert_type_shape(original, cloned):
            self.assertIs(type(cloned), type(original))
            if type(original) not in (dict, list, tuple):
                return
            if id(original) in seen:
                self.assertIs(cloned, seen[id(original)])
                return
            self.assertNotIn(id(cloned), reverse)
            seen[id(original)] = cloned
            reverse[id(cloned)] = original
            self.assertIsNot(cloned, original)
            if type(original) is dict:
                self.assertEqual(list(cloned), list(original))
                for key in original:
                    assert_type_shape(original[key], cloned[key])
            else:
                self.assertEqual(len(cloned), len(original))
                for original_item, cloned_item in zip(original, cloned):
                    assert_type_shape(original_item, cloned_item)

        assert_type_shape(value, duplicate)
        self.assertIs(duplicate['left'], duplicate['right'])
        self.assertIsNot(duplicate['left'], shared)

        duplicate['left'][0]['nested'].append('changed')
        duplicate['tuple'][2].append(4)
        self.assertEqual(shared, [{'nested': [1, 'two']}])
        self.assertEqual(value['tuple'], ('item', 2, [3]))

    def test_duplicate_falls_back_and_propagates_deepcopy_errors(self):
        class Dictionary(dict):
            pass

        class Sequence(list):
            pass

        class TupleSequence(tuple):
            def __new__(cls, values):
                return super().__new__(cls, values)

        values = (
            OrderedDict((('first', [1]), ('second', 2))),
            Dictionary(first=[1]),
            Sequence([1, {'two': 2}]),
            TupleSequence((1, [2])),
        )
        for index, value in enumerate(values):
            with self.subTest(index=index, type=type(value).__name__):
                expected = copy.deepcopy(value)
                duplicate = judge.duplicate(value)
                self.assertIs(type(duplicate), type(expected))
                self.assertEqual(duplicate, expected)
                self.assertIsNot(duplicate, value)

        mapping = MappingProxyType({'items': []})
        deepcopy = copy.deepcopy
        with self.assertRaises(TypeError):
            deepcopy(mapping)
        with patch.object(judge.copy, 'deepcopy', wraps=deepcopy) as fallback:
            with self.assertRaises(TypeError):
                judge.duplicate(mapping)
        fallback.assert_called_once_with(mapping)

        nested = []
        for _ in range(2500):
            nested = [nested]
        with patch.object(judge.copy, 'deepcopy', wraps=deepcopy) as fallback:
            with self.assertRaises(RecursionError):
                judge.duplicate(nested)
        fallback.assert_called_once_with(nested)

    def test_marshal_rejects_mapping_subclasses(self):
        class Dictionary(dict):
            pass

        with self.assertRaises(ValueError):
            marshal.dumps(Dictionary(value=1))
        with self.assertRaises(ValueError):
            marshal.dumps(OrderedDict((('value', 1),)))


class JudgeMemoTests(unittest.TestCase):

    def test_memo_hit_returns_independent_copies(self):
        calls = []
        def derive():
            calls.append(1)
            return {'rows': [1]}
        dependencies = judge.memo_dependencies()
        first = judge.memoized(self.id(), ({'a': 1},), derive, dependencies=dependencies)
        first['rows'].append(2)
        second = judge.memoized(self.id(), ({'a': 1},), derive, dependencies=dependencies)
        self.assertEqual(second, {'rows': [1]})
        second['rows'].append(3)
        self.assertEqual(judge.memoized(self.id(), ({'a': 1},), derive,
            dependencies=dependencies), {'rows': [1]})
        self.assertEqual(len(calls), 1)

    def test_memo_evicts_oldest_and_rederives_same_result(self):
        calls = []
        def get(value):
            def derive():
                calls.append(value)
                return [value]
            return judge.memoized(self.id(), (value,), derive,
                dependencies=judge.memo_dependencies(), limit=2)
        for value in (1, 2, 1, 3, 2, 1):
            self.assertEqual(get(value), [value])
        self.assertEqual(calls, [1, 2, 3, 1])

    def test_memo_never_remembers_failure(self):
        calls = []
        def fail():
            calls.append(1)
            raise ValueError('record_invalid')
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, '^record_invalid$'):
                judge.memoized(self.id(), (b'bad',), fail,
                    dependencies=judge.memo_dependencies())
        self.assertEqual(len(calls), 2)

    def test_memo_separates_derivation_kinds_and_current_dependencies(self):
        calls = []
        policy = {'LIMIT': 1, 'TUPLE': ('a', 1), 'SET': frozenset(('a', 'b'))}
        def get(kind):
            def derive():
                calls.append(kind)
                return policy['LIMIT']
            return judge.memoized(self.id() + kind, (b'same',), derive,
                dependencies=judge.memo_dependencies(policy))
        self.assertEqual(get('one'), 1)
        self.assertEqual(get('two'), 1)
        self.assertEqual(get('one'), 1)
        policy['LIMIT'] = 2
        self.assertEqual(get('one'), 2)
        policy['TUPLE'] = ('a', 2)
        self.assertEqual(get('one'), 2)
        policy['SET'] = frozenset(('a', 'c'))
        self.assertEqual(get('one'), 2)
        self.assertEqual(calls, ['one', 'two', 'one', 'one', 'one'])

    def test_memo_unsupported_types_and_cycles_always_derive(self):
        class Dictionary(dict):
            pass
        class Sequence(list):
            pass
        cycle = []
        cycle.append(cycle)
        for index, value in enumerate(({1: 'a'}, (1,), Dictionary(a=1), Sequence([1]),
                                       {'nested': (1,)}, cycle, float('nan'))):
            with self.subTest(index=index):
                calls = []
                def derive():
                    calls.append(1)
                    return 'cold'
                for _ in range(2):
                    self.assertEqual(judge.memoized(self.id() + str(index), (value,), derive,
                        dependencies=judge.memo_dependencies()), 'cold')
                self.assertEqual(len(calls), 2)

    def test_memo_keys_preserve_order_types_and_input_boundaries(self):
        calls = []
        rows = (({'a': 1, 'b': 2},), ({'b': 2, 'a': 1},), (True,), (1,), (1.0,),
                (b'{}',), ({},), (b'a', b'bc'), (b'ab', b'c'))
        for index, inputs in enumerate(rows):
            def derive():
                calls.append(index)
                return index
            for _ in range(2):
                self.assertEqual(judge.memoized(self.id(), inputs, derive,
                    dependencies=judge.memo_dependencies()), index)
        self.assertEqual(calls, list(range(len(rows))))


class JudgeCoreTests(unittest.TestCase):
    def setUp(self):
        self.root = judge_tmpdir(self, prefix='judge-core-ut-')
        self.counter = 0
        self.request = dict(state={'ticket': 'The export is slow.', 'events': ['reproduced']}, questions={
            'route': dict(type='choice', instructions='Choose the support queue.',
                          criteria={'performance': 'Speed problem', 'format': 'Output format problem'}),
            'quality': dict(type='score', instructions='Rate reproducibility.',
                            criteria=['No reproduction', 'Partial reproduction', 'Fully reproduced']),
            'observed': dict(type='noul', instructions='Was the problem reproduced?',
                             criteria={'true': 'Explicitly reproduced', 'false': 'Not reproduced'})})
        self.document = dict(model='test-model', answers={
            'route': dict(type='choice', choice='performance', confidence=0.9,
                          probabilities={'performance': 0.9, 'format': 0.1}),
            'quality': dict(type='score', score=1.75, confidence=0.8,
                            probabilities={'0': 0.05, '1': 0.15, '2': 0.8},
                            legend={'0': 'No reproduction', '1': 'Partial reproduction', '2': 'Fully reproduced'}),
            'observed': dict(type='noul', noul=0.95)}, usage={'input_tokens': 123, 'output_tokens': 8})

    def session(self, max_calls=3, deadline=None):
        self.counter += 1
        path = self.root / str(self.counter)
        result = judge.init_session(path, max_calls, time.time() + 60 if deadline is None else deadline, backend='local')
        self.assertEqual(result['status'], 'ok', result)
        return path

    def opener(self, document=None):
        return FakeOpener(raw_json(self.document if document is None else document))

    def unavailable(self, result, calls):
        self.assertEqual(result['status'], 'unavailable')
        self.assertEqual(result['answers'], {})
        self.assertIsNone(result['usage'])
        self.assertEqual(result['api_calls'], calls)
        self.assertIs(result['execution_authorized'], False)

    def test_malformed_request_reason(self):
        for raw in (b'{broken', b'\xff\xfe{'):
            with self.subTest(raw=raw):
                path, opener = self.session(), self.opener()
                result = worker.ask(path, raw, backend='local', opener=opener)
                self.unavailable(result, 0)
                self.assertEqual(result['reason'], 'input_invalid')
                self.assertEqual(opener.calls, [])
                self.assertEqual(len((path / 'journal.jsonl').read_text().splitlines()), 1)

    def test_mixed_questions_preserved(self):
        original = copy.deepcopy(self.request)
        wire = judge.validate_request(self.request, backend='local')
        self.assertEqual(wire['model'], 'test-model')
        self.assertEqual(json.loads(wire['state']), original['state'])
        self.assertEqual(wire['questions'], original['questions'])
        self.assertEqual(self.request, original)
        response = copy.deepcopy(self.document)
        response['private_provider_metadata'] = 'discard-this'
        response['usage']['extra'] = 'discard-this'
        response['answers']['route']['extra'] = 'discard-this'
        self.assertEqual(judge.validate_response(response, self.request['questions'], backend='local'), self.document)
        del self.request['questions']['observed']['criteria']
        self.assertEqual(judge.validate_request(self.request, backend='local')['questions'], self.request['questions'])

    def test_invalid_request_shapes_never_send(self):
        invalid = [None, [], {}, b'{broken', b'{"state":"a","state":"b","questions":{}}']
        for field, value in [('state', None), ('questions', []), ('questions', {})]:
            request = copy.deepcopy(self.request)
            request[field] = value
            invalid.append(request)
        for field, value in [('type', []), ('type', 'unknown'), ('instructions', ''), ('criteria', ['a', 'b'])]:
            request = copy.deepcopy(self.request)
            request['questions']['route'][field] = value
            invalid.append(request)
        request = copy.deepcopy(self.request)
        request['questions']['observed']['criteria'] = {'true': 'yes'}
        invalid.append(request)
        path = self.session()
        for request in invalid:
            with self.subTest(request=request):
                opener = self.opener()
                self.unavailable(worker.ask(path, request, backend='local', opener=opener), 0)
                self.assertEqual(opener.calls, [])
        self.assertEqual(len((path / 'journal.jsonl').read_text().splitlines()), 1)

    def test_question_count_and_criteria_boundaries(self):
        for count in (1, 16):
            request = dict(state='text', questions={str(i): self.request['questions']['observed'] for i in range(count)})
            self.assertEqual(len(judge.validate_request(request, backend='local')['questions']), count)
        request['questions']['overflow'] = self.request['questions']['observed']
        with self.assertRaises(ValueError):
            judge.validate_request(request, backend='local')
        for kind, limits in [('choice', (1, 2, 255, 256)), ('score', (1, 2, 10, 11))]:
            for count in limits:
                with self.subTest(kind=kind, count=count):
                    criteria = {str(i): str(i) for i in range(count)} if kind == 'choice' else [str(i) for i in range(count)]
                    request = dict(state='text', questions={'q': dict(type=kind, instructions='Evaluate', criteria=criteria)})
                    if count in limits[1:3]:
                        self.assertEqual(judge.validate_request(request, backend='local')['questions'], request['questions'])
                    else:
                        with self.assertRaises(ValueError):
                            judge.validate_request(request, backend='local')

    def test_long_context_semantic_thresholds_and_multibyte_state(self):
        questions = {'q': dict(type='noul', instructions='€€')}
        question_bytes = len(judge.encoded(questions))
        for delta in (-1, 0, 1):
            wire = dict(state='x'*(32768-question_bytes+delta), questions=questions)
            self.assertEqual(judge.backends.long_context(wire), delta == 1)
        questions = {str(n): dict(type='noul', instructions='x'*4000) for n in range(16)}
        remaining = 65536-len(judge.encoded(questions))
        for delta in (-1, 0, 1):
            qs = copy.deepcopy(questions)
            qs['0']['instructions'] += 'x'*(remaining+delta)
            wire = dict(state='', questions=qs)
            self.assertTrue(all(len(judge.encoded({q: v})) < 32768 for q, v in qs.items()))
            self.assertEqual(len(judge.encoded(qs)), 65536+delta)
            self.assertEqual(judge.backends.long_context(wire), delta == 1)
        for state in ('€€€€code\n'*3000, {'code': 'print("€€")\n'*3000}):
            wire = judge.validate_request(dict(state=state, questions={'q': self.request['questions']['observed']}), backend='local')
            expected = (len(wire['state'].encode()) +
                        len(judge.encoded({'q': wire['questions']['q']})) > 32768)
            self.assertTrue(expected)
            self.assertEqual(judge.backends.long_context(wire), expected)
        # Escaping outer JSON does not add model-visible content.
        wire = dict(state='"'*17000, questions={'q': dict(type='noul', instructions='Check')})
        self.assertGreater(len(judge.encoded(wire)), 32768)
        self.assertFalse(judge.backends.long_context(wire))

    def test_request_mode_usage_bounds_and_public_validation(self):
        adapter = judge.backends.REGISTRY['custom']
        for state, limit in (('short', 65536), ('x'*40000, 262144)):
            wire = judge.validate_request(dict(self.request, state=state), adapter.NAME)
            for field, bound in (('input_tokens', limit), ('output_tokens', 65536)):
                for delta in (-1, 0, 1):
                    document = copy.deepcopy(self.document)
                    document['model'] = adapter.MODEL
                    document['usage'][field] = bound+delta
                    with self.subTest(limit=limit, field=field, delta=delta):
                        if delta == 1:
                            with self.assertRaisesRegex(ValueError, 'response_invalid'):
                                judge.backends.validate_usage(adapter, document, wire)
                        else:
                            judge.backends.validate_usage(adapter, document, wire)
        document = dict(self.document, model=adapter.MODEL, usage=dict(input_tokens=65537, output_tokens=1))
        with self.assertRaisesRegex(ValueError, 'response_invalid'):
            judge.validate_response(document, self.request['questions'], backend=adapter.NAME)
        for other in (judge.backends.REGISTRY['local'], type('Inherited', (adapter,), {})):
            with self.assertRaisesRegex(ValueError, 'response_invalid'):
                other.validate_response(dict(document, model=other.MODEL), self.request['questions'])

    def test_token_rejection_both_modes_keeps_one_spent_reservation(self):
        for state, long in (('€€€\nprint("€€")\n'*100, False), ('€€€code\n'*4000, True)):
            path = self.session(max_calls=1)
            opener = FakeOpener(error=urllib.error.HTTPError('https://offline.invalid', 400,
                'max_tokens_exceeded private error body', {}, None))
            result = worker.ask(path, dict(self.request, state=state), backend='local', opener=opener)
            self.assertEqual((result['status'], result['reason'], result['api_calls']),
                             ('unavailable', 'provider_failed', 1))
            self.assertEqual(len(opener.calls), 1)
            self.assertEqual(judge.backends.long_context(json.loads(opener.calls[0][0].data)), long)
            denied = worker.ask(path, self.request, backend='local', opener=opener)
            self.assertEqual(denied['reason'], 'budget_exhausted')
            self.assertEqual(len(opener.calls), 1)
            self.assertEqual(len((path / 'journal.jsonl').read_bytes().splitlines()), 2)
            self.assertEqual(list(path.glob('*.raw.json')), [])
            self.assertNotIn(b'max_tokens_exceeded', (path / 'call-000001.result.json').read_bytes())

    def test_logical_request_bytes_and_escaped_wire_boundaries(self):
        request = dict(state='', questions=self.request['questions'])
        raw = judge.encoded(request)
        for size in (262143, 262144, 262145):
            incoming = raw+b' '*(size-len(raw))
            opener = self.opener()
            result = worker.ask(self.session(), incoming, backend='local', opener=opener)
            self.assertEqual(result['status'], 'unavailable' if size > 262144 else 'ok')
            self.assertEqual(len(opener.calls), int(size <= 262144))
        request['state'] = {'code': '\n"€€"'*1000}
        base = len(judge.encoded(judge.validate_request(request, backend='local')))
        for delta in (-1, 0, 1):
            candidate = copy.deepcopy(request)
            candidate['state']['padding'] = ''
            overhead = len(judge.encoded(judge.validate_request(candidate, backend='local')))-base
            candidate['state']['padding'] = 'x'*(262144-base-overhead+delta)
            self.assertLess(len(judge.encoded(candidate)), 262144)
            opener = self.opener()
            result = worker.ask(self.session(), candidate, backend='local', opener=opener)
            self.assertEqual(result['status'], 'unavailable' if delta == 1 else 'ok')
            self.assertEqual(len(opener.calls), int(delta <= 0))
            if delta <= 0:
                self.assertEqual(len(opener.calls[0][0].data), 262144+delta)

    def test_wire_and_response_byte_limits(self):
        request = dict(state='', questions=self.request['questions'])
        base = len(judge.encoded(judge.validate_request(request, backend='local')))
        request['state'] = 'x' * (262144 - base)
        path, opener = self.session(), self.opener()
        self.assertEqual(worker.ask(path, request, backend='local', opener=opener)['status'], 'ok')
        self.assertEqual(len(opener.calls[0][0].data), 262144)
        request['state'] += 'x'
        self.unavailable(worker.ask(path, request, backend='local', opener=opener), 0)
        self.assertEqual(len(opener.calls), 1)
        raw = raw_json(self.document)
        for size, status in [(65536, 'ok'), (65537, 'unavailable')]:
            with self.subTest(response_bytes=size):
                opener = FakeOpener(raw + b' ' * (size - len(raw)))
                result = worker.ask(self.session(), self.request, backend='local', opener=opener)
                self.assertEqual(result['status'], status)
                self.assertEqual(opener.response.read_sizes, [65537])

    def test_transport_and_actual_usage(self):
        path, opener = self.session(), self.opener()
        result = worker.ask(path, raw_json(self.request), backend='local', opener=opener)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['answers'], self.document['answers'])
        self.assertEqual(result['usage'], {'input_tokens': 123, 'output_tokens': 8})
        self.assertEqual(result['api_calls'], 1)
        self.assertIs(result['advisory'], True)
        self.assertIs(result['execution_authorized'], False)
        self.assertEqual(set(result), ASK_RESULT_KEYS)
        request, timeout = opener.calls[0]
        self.assertEqual(request.full_url, judge.backends.REGISTRY['local'].ENDPOINT)
        self.assertEqual(request.get_method(), 'POST')
        self.assertIsNone(request.get_header('Authorization'))
        self.assertEqual(timeout, 5)
        self.assertEqual(json.loads(request.data), judge.validate_request(self.request, backend='local'))
        self.assertEqual(json.loads((path / 'call-000001.result.json').read_bytes()), result)

    def test_invalid_responses_are_charged_without_retry(self):
        invalid = [dict(self.document, model='another-model'), dict(self.document, answers={}),
                   dict(self.document, usage={'input_tokens': True, 'output_tokens': 1})]
        for qid, field, value in [('route', 'choice', 'invented'), ('route', 'confidence', -0.1),
                                  ('route', 'probabilities', {'performance': 0.2, 'format': 0.2}),
                                  ('quality', 'score', 3), ('quality', 'score', True),
                                  ('quality', 'score', float('nan')), ('quality', 'legend', {}),
                                  ('observed', 'noul', True), ('observed', 'noul', 1.1)]:
            document = copy.deepcopy(self.document)
            document['answers'][qid][field] = value
            invalid.append(document)
        for document in invalid:
            with self.subTest(document=document):
                path, opener = self.session(1), self.opener(document)
                self.unavailable(worker.ask(path, self.request, backend='local', opener=opener), 1)
                self.assertEqual(len(opener.calls), 1)
                result = worker.ask(path, self.request, backend='local', opener=opener)
                self.assertEqual(result['reason'], 'budget_exhausted')
                self.assertEqual(len(opener.calls), 1)

    def test_probability_rounding_tolerance_preserves_values(self):
        cases = [('choice', 30, [0.033] * 30),
                 ('choice', 10, [0.15] + [0.09] * 9),
                 ('choice', 2, [0.505, 0.5]),
                 ('score', 3, [0.333] * 3)]
        for kind, count, values in cases:
            with self.subTest(kind=kind, count=count, values=values):
                descriptions = ['Candidate %d' % i for i in range(count)]
                criteria = (dict(zip(map(str, range(count)), descriptions))
                            if kind == 'choice' else descriptions)
                request = {'state': 'Synthetic rounding observation.', 'questions': {
                    'q': {'type': kind, 'instructions': 'Evaluate.', 'criteria': criteria}}}
                probabilities = dict(zip(map(str, range(count)), values))
                answer = {'type': kind, kind: '0' if kind == 'choice' else 1,
                          'confidence': 0.9, 'probabilities': probabilities}
                if kind == 'score':
                    answer['legend'] = dict(zip(map(str, range(count)), descriptions))
                document = {'model': 'test-model', 'answers': {'q': answer},
                            'usage': {'input_tokens': 10, 'output_tokens': 5}}
                path = self.session()
                result = worker.ask(path, request, backend='local', opener=FakeOpener(raw_json(document)))
                self.assertEqual(result['status'], 'ok')
                saved = json.loads((path / 'call-000001.result.json').read_bytes())
                self.assertEqual(saved, result)
                self.assertIsNone(result['reason'])
                self.assertEqual(result['answers']['q']['probabilities'], probabilities)
                self.assertEqual(saved['answers']['q']['probabilities'], probabilities)

    def test_probabilities_outside_rounding_tolerance_are_rejected(self):
        choice30 = {'type': 'choice', 'instructions': 'Choose.',
                    'criteria': {str(i): 'Candidate %d' % i for i in range(30)}}
        answer30 = {'type': 'choice', 'choice': '0', 'confidence': 0.9,
                    'probabilities': {str(i): 0.028 for i in range(30)}}
        cases = [('q', choice30, answer30),
                 ('route', self.request['questions']['route'],
                  dict(self.document['answers']['route'],
                       probabilities={'performance': 0.45, 'format': 0.5})),
                 ('quality', self.request['questions']['quality'],
                  dict(self.document['answers']['quality'],
                       probabilities={'0': 0.3, '1': 0.3, '2': 0.3}))]
        for value in (0, 0.002, 0.006):
            keys = [str(i) for i in range(200)]
            cases.append(('q', dict(choice30, criteria=dict(zip(keys, keys))),
                          dict(answer30, probabilities=dict.fromkeys(keys, value))))
        for qid, question, answer in cases:
            with self.subTest(qid=qid):
                request = {'state': 'Synthetic observation.', 'questions': {qid: question}}
                document = {'model': 'test-model', 'answers': {qid: answer},
                            'usage': {'input_tokens': 10, 'output_tokens': 5}}
                path = self.session()
                result = worker.ask(path, request, backend='local', opener=FakeOpener(raw_json(document)))
                self.unavailable(result, 1)
                self.assertEqual(result['reason'], 'response_invalid')
                self.assertEqual(json.loads((path / 'call-000001.result.json').read_bytes()), result)

    def test_invalid_response_raw_bytes_are_private_and_preserved(self):
        invalid = copy.deepcopy(self.document)
        invalid['answers']['route']['probabilities'] = {'performance': 0.45, 'format': 0.5}
        slash = chr(92)
        cases = [(raw_json(invalid), 'response_invalid'),
                 (b'{broken', 'response_invalid'),
                 (raw_json(dict(self.document, model='another-model')), 'model_mismatch'),
                 ('{"x":0,"x":1}'.encode('utf-16-le'), 'response_invalid'),
                 ('{"x":0,"x":1}'.encode('utf-32-be'), 'response_invalid'),
                 (('{"x":"' + slash + 'uZZZZ"}').encode(), 'response_invalid'),
                 (('{"x":"' + slash + 'u12').encode(), 'response_invalid')]
        for raw, reason in cases:
            with self.subTest(raw=raw, reason=reason):
                path = self.session()
                opener = FakeOpener(raw)
                result = worker.ask(path, self.request, backend='local', opener=opener)
                self.unavailable(result, 1)
                self.assertEqual(result['reason'], reason)
                self.assertEqual(len(opener.calls), 1)
                saved_raw = path / 'call-000001.raw.json'
                self.assertTrue(saved_raw.is_file())
                self.assertEqual(saved_raw.stat().st_mode & 0o777, 0o600)
                self.assertEqual(saved_raw.read_bytes(), raw)
                self.assertEqual(json.loads((path / 'call-000001.result.json').read_bytes()), result)

    def test_oversize_and_transport_errors_never_create_raw(self):
        cases = [(FakeOpener(b'x' * 65537), 'response_invalid'),
                 (FakeOpener(error=urllib.error.URLError('offline failure')), 'provider_failed'),
                 (FakeOpener(error=TimeoutError()), 'timeout')]
        for opener, reason in cases:
            with self.subTest(reason=reason):
                path = self.session()
                result = worker.ask(path, self.request, backend='local', opener=opener)
                self.unavailable(result, 1)
                self.assertEqual(result['reason'], reason)
                self.assertFalse((path / 'call-000001.raw.json').exists())
                self.assertEqual(json.loads((path / 'call-000001.result.json').read_bytes()), result)

    def test_raw_persistence_failure_is_reported_in_result(self):
        path = self.session()
        create = judge._create

        def fail_raw(target, raw, mode=0o600):
            if target.name.endswith('.raw.json'):
                raise OSError('offline persistence failure')
            return create(target, raw, mode)

        with patch.object(shared, '_create', side_effect=fail_raw):
            result = worker.ask(path, self.request, backend='local', opener=FakeOpener(b'{broken'))
        self.unavailable(result, 1)
        self.assertEqual(result['reason'], 'persistence_failed')
        self.assertFalse((path / 'call-000001.raw.json').exists())
        self.assertEqual(json.loads((path / 'call-000001.result.json').read_bytes()), result)

    def test_next_ask_succeeds_with_saved_raw(self):
        path = self.session(2)
        failed = worker.ask(path, self.request, backend='local', opener=FakeOpener(b'{broken'))
        self.assertEqual(failed['reason'], 'response_invalid')
        self.assertEqual((path / 'call-000001.raw.json').read_bytes(), b'{broken')
        result = worker.ask(path, self.request, backend='local', opener=self.opener())
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['call'], 2)
        self.assertEqual(result['answers'], self.document['answers'])
        self.assertEqual(json.loads((path / 'call-000002.result.json').read_bytes()), result)
        self.assertEqual((path / 'call-000001.raw.json').read_bytes(), b'{broken')

    def test_transport_exception_text_never_persists(self):
        openers = [FakeOpener(error=urllib.error.URLError(FAKE_KEY)),
                   FakeOpener(error=urllib.error.HTTPError('https://example.invalid', 500, FAKE_KEY, {}, None))]
        for opener in openers:
            path = self.session()
            result = worker.ask(path, self.request, backend='local', opener=opener)
            self.unavailable(result, 1)
            self.assertEqual(len(opener.calls), 1)
            self.assertNotIn(FAKE_KEY, json.dumps(result))
            for child in path.iterdir():
                self.assertNotIn(FAKE_KEY.encode(), child.read_bytes())
                self.assertNotIn(b'\\u006f\\u0066\\u0066', child.read_bytes())

    def test_timeout_is_bounded_and_next_call_can_recover(self):
        path = self.session(2)
        opener = FakeOpener(error=TimeoutError(FAKE_KEY))
        result = worker.ask(path, self.request, backend='local', opener=opener)
        self.unavailable(result, 1)
        self.assertEqual(result['reason'], 'timeout')
        self.assertEqual(len(opener.calls), 1)
        self.assertNotIn(FAKE_KEY, json.dumps(result))
        result = worker.ask(path, self.request, backend='local', opener=self.opener())
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['call'], 2)
        self.assertEqual(len((path / 'journal.jsonl').read_text().splitlines()), 3)

    def test_wall_timer_covers_transport_and_restores_handler(self):
        previous = signal.getsignal(signal.SIGALRM)
        def before(request):
            remaining, interval = signal.getitimer(signal.ITIMER_REAL)
            self.assertGreater(remaining, 0)
            self.assertLessEqual(remaining, 5)
            self.assertEqual(interval, 0)
            os.kill(os.getpid(), signal.SIGALRM)
        opener = FakeOpener(raw_json(self.document), before=before)
        result = worker.ask(self.session(), self.request, backend='local', opener=opener)
        self.assertEqual(result['reason'], 'timeout')
        self.unavailable(result, 1)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
        self.assertEqual(signal.getsignal(signal.SIGALRM), previous)

    def test_persistence_failure_and_symlink_file_prevent_send(self):
        path, opener = self.session(), self.opener()
        with patch.object(os, 'fsync', side_effect=OSError('offline disk failure')):
            self.unavailable(worker.ask(path, self.request, backend='local', opener=opener), 0)
        self.assertEqual(opener.calls, [])
        path = self.session()
        target = self.root / 'external-journal'
        target.write_bytes((path / 'journal.jsonl').read_bytes())
        (path / 'journal.jsonl').unlink()
        (path / 'journal.jsonl').symlink_to(target)
        self.unavailable(worker.ask(path, self.request, backend='local', opener=opener), 0)
        self.assertEqual(opener.calls, [])

    def test_durable_reservation_before_transport(self):
        path = self.session()
        synced = []
        real_fsync = os.fsync
        def fsync(fd):
            synced.extend(item.name for item in path.iterdir() if os.path.samestat(item.stat(), os.fstat(fd)))
            return real_fsync(fd)
        def before(request):
            self.assertIn('call-000001.request.json', synced)
            self.assertIn('journal.jsonl', synced)
            saved = (path / 'call-000001.request.json').read_bytes()
            self.assertEqual(saved, request.data)
            entry = json.loads((path / 'journal.jsonl').read_text().splitlines()[1])
            self.assertEqual(entry, dict(event='reserved', call=1, request_sha256=hashlib.sha256(saved).hexdigest()))
        opener = FakeOpener(raw_json(self.document), before=before)
        with patch.object(os, 'fsync', side_effect=fsync):
            result = worker.ask(path, self.request, backend='local', opener=opener)
        self.assertEqual(result['status'], 'ok', result)
        self.assertEqual(len(opener.calls), 1)

    def test_caps_and_deadline_prevent_send(self):
        path, opener = self.session(1), self.opener()
        self.assertEqual(worker.ask(path, self.request, backend='local', opener=opener)['status'], 'ok')
        result = worker.ask(path, self.request, backend='local', opener=opener)
        self.assertEqual(result['reason'], 'budget_exhausted')
        self.unavailable(result, 0)
        self.assertEqual(len(opener.calls), 1)
        deadline = time.time() + 60
        path, opener = self.session(deadline=deadline), self.opener()
        with patch.object(judge.time, 'time', return_value=deadline):
            result = worker.ask(path, self.request, backend='local', opener=opener)
        self.assertEqual(result['reason'], 'deadline_exceeded')
        self.unavailable(result, 0)
        self.assertEqual(opener.calls, [])

    def test_git_ancestor_rejects_session(self):
        parent = self.root / 'tmp'
        parent.mkdir()
        (self.root / '.git').mkdir()
        (self.root / '.git' / 'HEAD').touch()
        result = judge.init_session(parent / 'session', 1, time.time() + 60, backend='custom')
        self.assertEqual((result['status'], result['reason']), ('unavailable', 'session_invalid'))
        self.assertEqual(list(parent.iterdir()), [])

    def test_private_paths_and_directory_reuse(self):
        path = self.session()
        self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        self.assertEqual((path / 'config.json').stat().st_mode & 0o777, 0o400)
        self.assertEqual((path / 'journal.jsonl').stat().st_mode & 0o777, 0o600)
        original = (path / 'config.json').read_bytes()
        self.assertEqual(judge.init_session(path, 100, time.time() + 600, backend='local')['status'], 'unavailable')
        self.assertEqual((path / 'config.json').read_bytes(), original)
        alias = self.root / 'alias'
        alias.symlink_to(path, target_is_directory=True)
        opener = self.opener()
        self.unavailable(worker.ask(alias, self.request, backend='local', opener=opener), 0)
        self.assertEqual(judge.init_session(alias / 'child', 1, time.time() + 60, backend='local')['status'], 'unavailable')
        path.chmod(0o755)
        self.unavailable(worker.ask(path, self.request, backend='local', opener=opener), 0)
        self.assertEqual(opener.calls, [])

    def test_corruption_and_locked_ledger_prevent_send(self):
        for name, raw in [('config.json', b'{}'), ('journal.jsonl', b'{broken\n'),
                          ('journal.jsonl', b'')]:
            with self.subTest(name=name, raw=raw):
                path, opener = self.session(), self.opener()
                original_mode = (path / name).stat().st_mode & 0o777
                (path / name).chmod(0o600)
                (path / name).write_bytes(raw)
                (path / name).chmod(original_mode)
                self.unavailable(worker.ask(path, self.request, backend='local', opener=opener), 0)
                self.assertEqual(opener.calls, [])
        path, opener = self.session(), self.opener()
        with (path / 'journal.jsonl').open('rb') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = worker.ask(path, self.request, backend='local', opener=opener)
            self.assertEqual(result['reason'], 'session_busy')
            self.unavailable(result, 0)
        self.assertEqual(opener.calls, [])
        self.assertEqual(worker.ask(path, self.request, backend='local', opener=opener)['status'], 'ok')
        (path / 'call-000001.request.json').write_bytes(b'{}')
        self.unavailable(worker.ask(path, self.request, backend='local', opener=opener), 0)
        self.assertEqual(len(opener.calls), 1)

    @requires_cli
    def test_cli_stdin_file_and_no_fake_mode(self):
        env = dict(os.environ)
        env.pop('API_KEY', None)
        path = self.root / 'cli'
        command = [sys.executable, '-I', '-B', str(ROOT / 'judge/worker.py')]
        result = subprocess.run(command + ['init', '--session', str(path), '--max-calls', '1',
                                '--deadline', str(time.time() + 15), '--backend', 'custom'], capture_output=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'ok')
        request_path = self.root / 'request.json'
        request_path.write_bytes(raw_json(self.request))
        for extra in ([], ['--request', str(request_path)]):
            result = subprocess.run(command + ['ask', '--session', str(path)] + extra,
                                    input=raw_json(self.request), capture_output=True, env=env)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(json.loads(result.stdout)['reason'], 'deadline_exceeded')
            self.assertEqual(result.stderr, b'')
        result = subprocess.run(command + ['ask', '--session', str(path), '--fake'],
                                capture_output=True, env=env)
        self.assertEqual(result.returncode, 2)
        document = json.loads(result.stdout)
        self.assertEqual(document['reason'], 'input_invalid')
        self.assertEqual(document['model'], None)
        self.assertEqual(set(document), BASE_RESULT_KEYS)

    def test_batch_reuses_reservations_and_stops_at_budget(self):
        path, opener = self.session(max_calls=2), self.opener()
        results = list(worker.ask_batch(path, b'\n'.join([raw_json(self.request)]*3), backend='local', opener=opener))
        self.assertEqual([r['status'] for r in results], ['ok', 'ok', 'unavailable'])
        self.assertEqual([r.get('call') for r in results], [1, 2, None])
        self.assertEqual(results[2]['reason'], 'budget_exhausted')
        self.assertEqual(len(opener.calls), 2)
        entries = [json.loads(line) for line in (path / 'journal.jsonl').read_bytes().splitlines()]
        self.assertEqual([e['event'] for e in entries], ['init', 'reserved', 'reserved'])
        self.assertEqual(len(list(path.glob('call-*.request.json'))), 2)
        self.assertEqual(len(list(path.glob('call-*.result.json'))), 2)

    def test_batch_invalid_line_and_deadline_do_not_reserve(self):
        path, opener = self.session(), self.opener()
        raw = b'\n'.join([b'{broken', raw_json(self.request)])
        results = list(worker.ask_batch(path, raw, backend='local', opener=opener))
        self.assertEqual([r['reason'] for r in results], ['input_invalid', None])
        self.assertEqual(results[1]['call'], 1)
        self.assertEqual(len(opener.calls), 1)
        with patch.object(judge.time, 'time', return_value=time.time()+120):
            results = list(worker.ask_batch(path, raw_json(self.request), backend='local', opener=opener))
        self.assertEqual(results[0]['reason'], 'deadline_exceeded')
        self.assertEqual(len(opener.calls), 1)

    def test_batch_physical_line_boundaries(self):
        for raw in (b'', b'x\n'*1001, b'x'*(judge.MAX_BATCH_BYTES+1)):
            with self.subTest(size=len(raw)):
                reason, lines = judge.split_batch(raw)
                self.assertEqual(reason, 'input_invalid')
                self.assertEqual(lines, [])
        for raw in (b'x', b'x\n'):
            self.assertEqual(judge.split_batch(raw), (None, [(b'x', None)]))
        self.assertEqual(judge.split_batch(b'\n'), (None, [(b'', 'input_invalid')]))
        reason, lines = judge.split_batch(b'x'*262144+b'\n'+b'y'*262145+b'\n{}')
        self.assertIsNone(reason)
        self.assertEqual([len(line) for line, _ in lines], [262144, 262145, 2])
        self.assertEqual([why for _, why in lines], [None, 'request_too_large', None])
        self.assertEqual(len(judge.split_batch(b'x\n'*1000)[1]), 1000)
        path, opener = self.session(), self.opener()
        results = list(worker.ask_batch(path, b'x'*262145+b'\n'+raw_json(self.request), backend='local', opener=opener))
        self.assertEqual(results[0]['reason'], 'request_too_large')
        self.assertEqual(results[1]['status'], 'ok')
        self.assertEqual(len(opener.calls), 1)

    def test_preserved_ask_aggregate_actual_byte_boundaries(self):
        self.assertEqual(judge.MAX_BATCH_BYTES, 65537000)
        for delta in (-1, 0, 1):
            size = 65537000+delta
            count, tail = divmod(size, 262145)
            raw = (b'x'*262144+b'\n')*count+b'y'*tail
            self.assertEqual(len(raw), size)
            reason, lines = judge.split_batch(raw)
            self.assertEqual(reason, 'input_invalid' if delta == 1 else None)
            if delta <= 0:
                self.assertEqual(len(lines), count+1)
                self.assertTrue(all(why is None for line, why in lines))
                self.assertEqual(sum(len(line) for line, why in lines)+count, size)
            else:
                self.assertEqual(lines, [])

    @requires_cli
    def test_raw_ask_stdin_actual_read_cap(self):
        from io import BytesIO, StringIO
        class Input(BytesIO):
            def read(self, size=-1):
                self.read_sizes.append(size)
                return super().read(size)
        stream = Input(b'x'*262146)
        stream.read_sizes = []
        with patch.object(judge.sys, 'stdin', type('Stdin', (), {'buffer': stream})()), \
             patch.object(judge.sys, 'stdout', StringIO()), \
             patch.object(worker, 'ask', return_value=dict(status='unavailable')) as operation:
            self.assertEqual(worker.main(['ask', '--session', str(self.root / 'unused'),
                                         '--backend', 'local']), 2)
        self.assertEqual(stream.read_sizes, [262145])
        self.assertEqual(stream.tell(), 262145)
        self.assertEqual(len(operation.call_args.args[1]), 262145)

    @requires_cli
    def test_batch_main_flushes_each_result_and_exit_codes(self):
        from io import BytesIO, StringIO
        output = StringIO()
        for status, code in (('ok', 0), ('unavailable', 2)):
            expected = judge._result(status=status)
            stdin = type('Input', (), {'buffer': BytesIO(b'{}\n{}\n')})()
            with patch.object(judge.sys, 'stdin', stdin), patch.object(judge.sys, 'stdout', output), \
                 patch.object(worker, 'ask', return_value=expected), patch.object(output, 'flush') as flush:
                actual = worker.main(['ask-batch', '--session', str(self.root / 'unused'),
                                     '--backend', 'local'])
            self.assertEqual(actual, code)
            self.assertEqual([json.loads(line) for line in output.getvalue().splitlines()], [expected]*2)
            self.assertEqual(flush.call_count, 2)
            output.seek(0)
            output.truncate()


    @requires_cli
    def test_cli_rejects_free_model_and_endpoint(self):
        command = [sys.executable, '-I', '-B', str(ROOT / 'judge/worker.py')]
        for option in ('--model', '--endpoint'):
            result = subprocess.run(command + ['ask', '--session', str(self.root / 'unused'),
                                    option, 'x'], capture_output=True)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(json.loads(result.stdout)['reason'], 'input_invalid')

    def test_registry_validation_and_unknown_backend(self):
        base = judge.backends.REGISTRY['local']

        class WrongName(base):
            NAME = 'wrong'

        class EmptyEndpoint(base):
            NAME = 'empty'
            MODEL = 'empty-model'
            ENDPOINT = ''

        class Duplicate(base):
            NAME = 'duplicate'

        class MissingMethod:
            NAME = 'missing'
            MODEL = 'missing-model'
            ENDPOINT = 'https://missing.invalid'
            TRANSPORT = 'http'

        invalid = [
            {'key': WrongName},
            {'empty': EmptyEndpoint},
            {'local': base, 'duplicate': Duplicate},
            {'missing': MissingMethod},
        ]
        for registry in invalid:
            with self.subTest(registry=registry):
                with self.assertRaisesRegex(ValueError, 'input_invalid'):
                    judge.backends.validate_registry(registry)
        opener = self.opener()
        with patch.dict(judge.backends.REGISTRY, {'empty': EmptyEndpoint}):
            with self.assertRaisesRegex(ValueError, 'input_invalid'):
                judge.backends.resolve_by_name('empty')
            result = worker.ask(self.root / 'invalid-registry', self.request,
                               backend='empty', opener=opener)
            self.unavailable(result, 0)
            self.assertEqual(result['reason'], 'input_invalid')
        self.assertEqual(opener.calls, [])
        result = worker.ask(self.root / 'does-not-exist', self.request,
                           backend='unknown', opener=self.opener())
        self.unavailable(result, 0)
        self.assertEqual(result['reason'], 'input_invalid')
        self.assertFalse((self.root / 'does-not-exist').exists())

    def test_registry_without_selected_backend_returns_known_error_without_io(self):
        class Alternative(judge.backends.REGISTRY['local']):
            NAME = 'alternative-only'
            MODEL = 'alternative-only-model'
            ENDPOINT = 'https://alternative.invalid/only'

        for registry in ({}, {Alternative.NAME: Alternative}):
            with self.subTest(registry=registry):
                init_path = self.root / ('missing-backend-init-' + str(len(registry)))
                ask_path = self.root / ('missing-backend-ask-' + str(len(registry)))
                opener = self.opener()
                with patch.dict(judge.backends.REGISTRY, registry, clear=True):
                    initialized = judge.init_session(init_path, 1, time.time() + 60, backend='custom')
                    result = worker.ask(ask_path, self.request, opener=opener, backend='custom')
                self.assertEqual(initialized['reason'], 'input_invalid')
                self.assertEqual(initialized['model'], None)
                self.assertEqual(result['reason'], 'input_invalid')
                self.assertEqual(result['model'], None)
                self.assertEqual(opener.calls, [])
                self.assertFalse(init_path.exists())
                self.assertFalse(ask_path.exists())

    def test_size_error_precedes_invalid_session(self):
        request = dict(state='', questions=self.request['questions'])
        base_size = len(judge.encoded(judge.validate_request(request, backend='custom')))
        request['state'] = 'x' * (262145 - base_size)
        missing = self.root / 'invalid-session'
        opener = self.opener()

        result = worker.ask(missing, request, opener=opener, backend='custom')

        self.assertEqual(result['reason'], 'request_too_large')
        self.assertEqual(result['model'], judge.backends.REGISTRY['custom'].MODEL)
        self.assertEqual(set(result), BASE_RESULT_KEYS)
        self.assertEqual(opener.calls, [])
        self.assertFalse(missing.exists())

    def test_adapter_response_contract_is_harness_enforced(self):
        class Unsafe(judge.backends.REGISTRY['local']):
            NAME = 'unsafe-response'
            MODEL = 'unsafe-response-model'
            ENDPOINT = 'https://alternative.invalid/unsafe-response'
            RESPONSE = None

            @classmethod
            def validate_response(cls, document, questions):
                return cls.RESPONSE

        document = copy.deepcopy(self.document)
        document['model'] = Unsafe.MODEL
        cases = [
            ('not-dict', []),
            ('missing-key', {'model': Unsafe.MODEL, 'answers': {}}),
            ('harness-keys', {'model': Unsafe.MODEL, 'answers': {}, 'usage': None,
                              'execution_authorized': True, 'advisory': False,
                              'status': 'ok', 'api_calls': 999, 'surprise': True}),
        ]
        with patch.dict(judge.backends.REGISTRY, {Unsafe.NAME: Unsafe}):
            for name, response in cases:
                with self.subTest(case=name):
                    Unsafe.RESPONSE = response
                    opener = self.opener(document)
                    result = worker.ask(self._alternative_session(Unsafe), self.request,
                                       backend=Unsafe.NAME, opener=opener)
                    self.assertEqual(result['status'], 'unavailable')
                    self.assertEqual(result['reason'], 'response_invalid')
                    self.assertEqual(result['model'], Unsafe.MODEL)
                    self.assertEqual(result['api_calls'], 1)
                    self.assertIs(result['advisory'], True)
                    self.assertIs(result['execution_authorized'], False)
                    self.assertNotIn('surprise', result)
                    self.assertEqual(set(result), ASK_RESULT_KEYS)
                    self.assertEqual(len(opener.calls), 1)

    def test_adapter_response_model_is_harness_enforced(self):
        class WrongModel(judge.backends.REGISTRY['local']):
            NAME = 'wrong-response-model'
            MODEL = 'expected-response-model'
            ENDPOINT = 'https://alternative.invalid/wrong-response-model'

            @classmethod
            def validate_response(cls, document, questions):
                return {'model': 'unexpected-response-model', 'answers': {}, 'usage': None}

        document = copy.deepcopy(self.document)
        document['model'] = WrongModel.MODEL
        opener = self.opener(document)
        with patch.dict(judge.backends.REGISTRY, {WrongModel.NAME: WrongModel}):
            result = worker.ask(self._alternative_session(WrongModel), self.request,
                               backend=WrongModel.NAME, opener=opener)

        self.assertEqual(result['status'], 'unavailable')
        self.assertEqual(result['reason'], 'response_invalid')
        self.assertEqual(result['model'], WrongModel.MODEL)
        self.assertEqual(result['answers'], {})
        self.assertIsNone(result['usage'])
        self.assertEqual(set(result), ASK_RESULT_KEYS)

    def test_adapter_selection_controls_wire_headers_and_response(self):
        class Alternative(judge.backends.REGISTRY['local']):
            NAME = 'alternative-contract'
            MODEL = 'alternative-contract-model'
            ENDPOINT = 'https://alternative.invalid/contract'

        document = copy.deepcopy(self.document)
        document['model'] = Alternative.MODEL
        with patch.dict(judge.backends.REGISTRY, {Alternative.NAME: Alternative}):
            adapter = judge.backends.resolve_by_name(Alternative.NAME)
            wire = judge.validate_request(self.request, Alternative.NAME)
            response = judge.validate_response(document, self.request['questions'],
                                               Alternative.NAME)
        self.assertEqual(adapter.MODEL, Alternative.MODEL)
        self.assertEqual(wire['model'], Alternative.MODEL)
        self.assertEqual(adapter.TRANSPORT, 'http')
        self.assertEqual(response['model'], Alternative.MODEL)

    def test_custom_adapter_preserves_harness_guarantees(self):
        class Alternative(judge.backends.REGISTRY['local']):
            NAME = 'alternative'
            MODEL = 'alternative-model'
            ENDPOINT = 'https://alternative.invalid/evaluate'

        document = copy.deepcopy(self.document)
        document['model'] = Alternative.MODEL
        with patch.dict(judge.backends.REGISTRY, {Alternative.NAME: Alternative}):
            path = self.root / 'alternative-ok'
            self.assertEqual(judge.init_session(path, 1, time.time() + 60,
                                                Alternative.NAME)['model'], Alternative.MODEL)
            synced = []
            real_fsync = os.fsync

            def fsync(fd):
                synced.extend(item.name for item in path.iterdir() if os.path.samestat(item.stat(), os.fstat(fd)))
                return real_fsync(fd)

            def before(request):
                self.assertIn('call-000001.request.json', synced)
                self.assertIn('journal.jsonl', synced)
                self.assertEqual(len((path / 'journal.jsonl').read_text().splitlines()), 2)

            opener = FakeOpener(raw_json(document), before=before)
            with patch.object(os, 'fsync', side_effect=fsync):
                result = worker.ask(path, self.request, backend=Alternative.NAME, opener=opener)
            self.assertEqual(result['status'], 'ok', result)
            self.assertEqual(result['model'], Alternative.MODEL)
            self.assertEqual(opener.calls[0][0].full_url, Alternative.ENDPOINT)
            self.assertEqual(len((path / 'journal.jsonl').read_text().splitlines()), 2)
            self.assertTrue((path / 'call-000001.request.json').is_file())
            saved_result = json.loads((path / 'call-000001.result.json').read_text())
            self.assertEqual(saved_result['model'], Alternative.MODEL)
            exhausted = worker.ask(path, self.request, backend=Alternative.NAME,
                                  opener=self.opener(document))
            self.assertEqual(exhausted['reason'], 'budget_exhausted')
            self.assertEqual(exhausted['model'], Alternative.MODEL)

            bad = copy.deepcopy(document)
            bad['answers'] = {}
            invalid = worker.ask(self._alternative_session(Alternative), self.request,
                                backend=Alternative.NAME, opener=self.opener(bad))
            self.assertEqual(invalid['reason'], 'response_invalid')
            self.assertEqual(invalid['model'], Alternative.MODEL)

            request = dict(state='', questions=self.request['questions'])
            base_size = len(judge.encoded(judge.validate_request(request, Alternative.NAME)))
            request['state'] = 'x' * (262144 - base_size)
            self.assertEqual(worker.ask(self._alternative_session(Alternative), request,
                                       backend=Alternative.NAME,
                                       opener=self.opener(document))['status'], 'ok')
            request['state'] += 'x'
            oversized_opener = self.opener(document)
            oversized = worker.ask(self._alternative_session(Alternative), request,
                                  backend=Alternative.NAME, opener=oversized_opener)
            self.assertEqual(oversized['reason'], 'request_too_large')
            self.assertEqual(oversized['model'], Alternative.MODEL)
            self.assertEqual(oversized_opener.calls, [])

            timeout_opener = FakeOpener(error=TimeoutError('synthetic'))
            timed = worker.ask(self._alternative_session(Alternative), self.request,
                              backend=Alternative.NAME,
                              opener=timeout_opener)
            self.assertEqual(timed['reason'], 'timeout')
            self.assertEqual(timed['model'], Alternative.MODEL)
            self.assertEqual(len(timeout_opener.calls), 1)

        self.assertNotIn(Alternative.NAME, judge.backends.REGISTRY)

    def test_session_must_match_selected_adapter(self):
        class Alternative(judge.backends.REGISTRY['local']):
            NAME = 'alternative-config'
            MODEL = 'alternative-config-model'
            ENDPOINT = 'https://alternative.invalid/config'

        opener = self.opener()
        with patch.dict(judge.backends.REGISTRY, {Alternative.NAME: Alternative}):
            path = self._alternative_session(Alternative)
            result = worker.ask(path, self.request, backend='local', opener=opener)
        self.assertEqual(result['reason'], 'session_invalid')
        self.assertEqual(result['model'], 'test-model')
        self.assertEqual(opener.calls, [])

    def _alternative_session(self, adapter):
        self.counter += 1
        path = self.root / ('alternative-' + str(self.counter))
        result = judge.init_session(path, 3, time.time() + 60, adapter.NAME)
        self.assertEqual(result['status'], 'ok', result)
        return path


class HttpCoreTests(unittest.TestCase):
    def setUp(self):
        self.root = judge_tmpdir(self, prefix='judge-local-ut-')
        self.counter = 0
        fixture = json.loads((HERE / 'fixtures/questions.json').read_bytes())
        self.wire = fixture['request']
        self.request = {k: self.wire[k] for k in ('state', 'questions')}
        self.document = fixture['response']
        self.environment = patch.dict(os.environ, JUDGE_CONFIG=os.environ['JUDGE_CONFIG'], clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def session(self, backend='local'):
        self.counter += 1
        path = self.root / str(self.counter)
        result = judge.init_session(path, 3, time.time() + 60, backend)
        self.assertEqual(result['status'], 'ok', result)
        self.assertEqual(result['model'], judge.backends.REGISTRY[backend].MODEL)
        return path

    def test_start_ask_accepts_real_response_without_api_key(self):
        path = self.session()
        opener = FakeOpener(raw_json(self.document))
        result = worker.ask(path, raw_json(self.request), backend='local', opener=opener)
        self.assertEqual(result['status'], 'ok', result)
        self.assertEqual(result['model'], self.document['model'])
        self.assertEqual(result['answers'], self.document['answers'])
        self.assertEqual(result['usage'], self.document['usage'])
        self.assertEqual(result['api_calls'], 1)
        self.assertFalse(result['execution_authorized'])
        self.assertTrue(result['advisory'])
        self.assertEqual(len(opener.calls), 1)
        outbound, timeout = opener.calls[0]
        self.assertEqual(outbound.full_url, 'http://127.0.0.1:8080/judge')
        self.assertEqual(outbound.get_method(), 'POST')
        self.assertEqual(timeout, 5)
        self.assertEqual(dict(outbound.header_items()), {
            'Content-type': 'application/json', 'User-agent': 'judge'})
        self.assertEqual(json.loads(outbound.data), self.wire)
        self.assertEqual(json.loads((path/'call-000001.request.json').read_bytes()), self.wire)
        self.assertEqual(json.loads((path/'call-000001.result.json').read_bytes()), result)
        config = json.loads((path/'config.json').read_bytes())
        self.assertEqual(config['schema'], 1)
        self.assertEqual(config['model'], self.document['model'])
        self.assertEqual(config['endpoint'], outbound.full_url)

    def test_ambient_api_key_is_not_read_sent_or_persisted(self):
        class UnreadableKey(dict):
            def get(self, name, *args):
                if name == 'API_KEY':
                    raise AssertionError('local core must not read API_KEY')
                return super().get(name, *args)

        ambient = 'offline-local-ambient-key'
        with patch.object(judge.os, 'environ', UnreadableKey(API_KEY=ambient)):
            path = self.session()
            opener = FakeOpener(raw_json(self.document))
            result = worker.ask(path, self.request, backend='local', opener=opener)
            invalid = worker.ask(path, self.request, backend='local',
                                opener=FakeOpener(b'{broken'))
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(invalid['reason'], 'response_invalid')
        self.assertEqual((path/'call-000002.raw.json').read_bytes(), b'{broken')
        outbound = opener.calls[0][0]
        self.assertEqual(dict(outbound.header_items()), {
            'Content-type': 'application/json', 'User-agent': 'judge'})
        self.assertEqual(json.loads(outbound.data), self.wire)
        for saved in path.iterdir():
            with self.subTest(saved=saved.name):
                self.assertNotIn(ambient.encode(), saved.read_bytes())

    def test_stopped_daemon_consumes_reservation_without_success(self):
        self.assert_transport_failure(urllib.error.URLError(ConnectionRefusedError()))

    def test_unpulled_model_http_404_is_unavailable(self):
        from io import BytesIO
        body = raw_json({'error': 'model "missing-model:latest" not found…',
                         'code': 'MODEL_NOT_FOUND'})
        self.assert_transport_failure(urllib.error.HTTPError(
            'http://127.0.0.1:8080/judge', 404, 'Not Found', {}, BytesIO(body)))

    def assert_transport_failure(self, error):
        path = self.session()
        opener = FakeOpener(error=error)
        result = worker.ask(path, self.request, backend='local', opener=opener)
        self.assertEqual(result['status'], 'unavailable')
        self.assertEqual(result['reason'], 'provider_failed')
        self.assertEqual(result['api_calls'], 1)
        self.assertEqual(result['call'], 1)
        self.assertEqual(result['answers'], {})
        self.assertIsNone(result['usage'])
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual(len((path/'journal.jsonl').read_bytes().splitlines()), 2)
        self.assertEqual(json.loads((path/'call-000001.result.json').read_bytes()), result)
        self.assertEqual(list(path.glob('*.raw.json')), [])

    def test_model_mismatch_preserves_raw_response(self):
        document = copy.deepcopy(self.document)
        document['model'] = 'other-model'
        self.assert_invalid_response(document, 'model_mismatch')

    def test_malformed_answer_is_response_invalid(self):
        document = copy.deepcopy(self.document)
        document['answers']['severity']['confidence'] = None
        self.assert_invalid_response(document, 'response_invalid')

    def assert_invalid_response(self, document, reason):
        path = self.session()
        raw = raw_json(document)
        result = worker.ask(path, self.request, backend='local', opener=FakeOpener(raw))
        self.assertEqual(result['status'], 'unavailable')
        self.assertEqual(result['reason'], reason)
        self.assertEqual(result['answers'], {})
        self.assertIsNone(result['usage'])
        self.assertEqual(result['api_calls'], 1)
        saved = path/'call-000001.raw.json'
        self.assertEqual(saved.read_bytes(), raw)
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)

    def test_batch_accepts_two_real_responses_without_api_key(self):
        path = self.session()
        opener = FakeOpener(raw_json(self.document))
        raw = raw_json(self.request)
        results = list(worker.ask_batch(path, raw+b'\n'+raw+b'\n',
                                      backend='local', opener=opener))
        self.assertEqual([r['status'] for r in results], ['ok', 'ok'])
        self.assertEqual([r['call'] for r in results], [1, 2])
        self.assertEqual([r['answers'] for r in results], [self.document['answers']]*2)
        self.assertEqual([r['usage'] for r in results], [self.document['usage']]*2)
        self.assertEqual(len(opener.calls), 2)
        self.assertEqual(len((path/'journal.jsonl').read_bytes().splitlines()), 3)
        for n, result in enumerate(results, 1):
            self.assertEqual(json.loads((path/f'call-{n:06d}.result.json').read_bytes()), result)


class InitSessionIoFailureTests(unittest.TestCase):

    LEAK = 'leak-fragment-9f3a'

    def setUp(self):
        self.root = judge_tmpdir(self, prefix='judge-init-ut-')
        self.deadline = time.time() + 60

    def assert_clean(self, text):
        for fragment in (self.LEAK, 'Errno', 'Permission denied', 'Traceback', str(self.root)):
            self.assertNotIn(fragment, text)

    def test_mkdir_permission_error_is_persistence_failed(self):
        error = PermissionError(13, 'Permission denied', self.LEAK)
        with patch.object(Path, 'mkdir', side_effect=error):
            result = judge.init_session(self.root / 'a', 1, self.deadline, backend='custom')
        self.assertEqual((result['status'], result['reason']), ('unavailable', 'persistence_failed'))
        self.assertEqual(result['model'], judge.backends.REGISTRY['custom'].MODEL)
        self.assert_clean(json.dumps(result))
        self.assertFalse((self.root / 'a').exists())

    def test_other_raw_oserror_after_mkdir_is_persistence_failed(self):
        with patch.object(shared, '_create', side_effect=OSError(5, 'Input/output error', self.LEAK)):
            result = judge.init_session(self.root / 'b', 1, self.deadline, backend='custom')
        self.assertEqual(result['reason'], 'persistence_failed')
        self.assert_clean(json.dumps(result))

    def test_existing_path_is_session_invalid(self):
        path = self.root / 'c'
        path.mkdir()
        result = judge.init_session(path, 1, self.deadline, backend='custom')
        self.assertEqual((result['status'], result['reason']), ('unavailable', 'session_invalid'))
        self.assert_clean(json.dumps(result))

    def test_validation_failures_keep_their_reasons(self):
        self.assertEqual(judge.init_session(self.root / 'd', 0, self.deadline, backend='custom')['reason'],
                         'input_invalid')
        self.assertEqual(judge.init_session(self.root / 'e', 1, time.time() - 1, backend='custom')['reason'],
                         'input_invalid')
        self.assertEqual(judge.init_session(self.root / 'f' / 'g', 1, self.deadline, backend='custom')['reason'],
                         'session_invalid')

    CHILD = (
        'import sys\n'
        'from pathlib import Path\n'
        'sys.path.insert(0, str(Path(sys.argv[1]).parents[1]))\n'
        'from judge import worker as core\n'
        'def deny(*args, **kwargs):\n'
        '    raise PermissionError(13, "Permission denied", "leak-fragment-9f3a")\n'
        'Path.mkdir = deny\n'
        'sys.exit(core.main(sys.argv[2:]))\n')

    def run_init_cli(self, path, deny_mkdir=False):
        args = ['init', '--backend', 'custom', '--session', str(path), '--max-calls', '1',
                '--deadline', str(self.deadline)]
        script = str(ROOT / 'judge/worker.py')
        command = ([sys.executable, '-B', '-c', self.CHILD, script, *args] if deny_mkdir
                   else [sys.executable, '-B', script, *args])
        env = dict(os.environ)
        env.pop('API_KEY', None)
        return subprocess.run(command, capture_output=True, env=env, stdin=subprocess.DEVNULL)

    @requires_cli
    def test_init_command_reports_the_same_reasons(self):
        path = self.root / 'h'
        path.mkdir()
        result = self.run_init_cli(path)
        self.assertEqual((result.returncode, json.loads(result.stdout)['reason']),
                         (2, 'session_invalid'))
        self.assert_clean(result.stdout.decode())
        result = self.run_init_cli(self.root / 'i', deny_mkdir=True)
        self.assertEqual((result.returncode, json.loads(result.stdout)['reason']),
                         (2, 'persistence_failed'))
        self.assert_clean(result.stdout.decode())
        self.assertEqual(result.stderr, b'judge: session_invalid directory=session check=directory\n')

if __name__ == '__main__':
    unittest.main()
