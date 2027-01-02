"""Backend adapters for the bounded Judge harness."""
import json
import math


def _require(condition, reason='input_invalid'):
    if not condition:
        raise ValueError(reason)


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def probability_tolerance(count):
    return min(0.1, 0.005 * count)


def long_context(wire):
    """Select long-context mode from decoded model content, not outer JSON escaping."""
    def size(value):
        return len(json.dumps(value, ensure_ascii=False, separators=(',', ':'),
                              sort_keys=True, allow_nan=False).encode('utf-8'))
    state_bytes = len(wire['state'].encode('utf-8'))
    questions = wire['questions']
    return (state_bytes + max(size({qid: question}) for qid, question in questions.items()) > 32768
            or state_bytes + size(questions) > 65536)


def validate_usage(adapter, document, wire=None):
    """Enforce selected request mode after every adapter response validation."""
    input_limit = (262144 if vars(adapter).get('LONG_CONTEXT', False) and wire is not None
                   and long_context(wire) else 65536)
    usage = document.get('usage') if isinstance(document, dict) else None
    _require(isinstance(usage, dict) and
             type(usage.get('input_tokens')) is int and 0 <= usage['input_tokens'] <= input_limit
             and type(usage.get('output_tokens')) is int and 0 <= usage['output_tokens'] <= 65536,
             'response_invalid')


class QuestionFormat:
    LONG_CONTEXT = False
    TIMEOUT_SECONDS = 5

    @classmethod
    def build_wire(cls, request):
        state = request['state']
        if not isinstance(state, str):
            state = json.dumps(state, ensure_ascii=False, separators=(',', ':'),
                               sort_keys=True, allow_nan=False)
        return {'model': cls.MODEL, 'state': state, 'questions': request['questions']}

    @classmethod
    def validate_response(cls, document, questions):
        _require(isinstance(document, dict), 'response_invalid')
        _require(document.get('model') == cls.MODEL, 'model_mismatch')
        answers, usage = document.get('answers'), document.get('usage')
        _require(isinstance(answers, dict) and set(answers) == set(questions), 'response_invalid')
        _require(isinstance(usage, dict) and all(type(usage.get(k)) is int and
                 0 <= usage[k] <= (262144 if k == 'input_tokens'
                                   and vars(cls).get('LONG_CONTEXT', False) else 65536)
                 for k in ('input_tokens', 'output_tokens')),
                 'response_invalid')
        clean = {}
        for qid, question in questions.items():
            answer, kind = answers[qid], question['type']
            _require(isinstance(answer, dict) and answer.get('type') == kind, 'response_invalid')
            value = answer.get(kind)
            if kind == 'noul':
                _require(_number(value) and 0 <= value <= 1, 'response_invalid')
                clean[qid] = {'type': kind, 'noul': value}
                continue
            keys = (set(question['criteria']) if kind == 'choice' else
                    {str(i) for i in range(len(question['criteria']))})
            if kind == 'choice':
                _require(isinstance(value, str) and value in keys, 'response_invalid')
            else:
                _require(_number(value) and 0 <= value <= len(keys) - 1, 'response_invalid')
            confidence, probabilities = answer.get('confidence'), answer.get('probabilities')
            _require(_number(confidence) and 0 <= confidence <= 1, 'response_invalid')
            _require(isinstance(probabilities, dict) and set(probabilities) == keys,
                     'response_invalid')
            _require(all(_number(v) and 0 <= v <= 1 for v in probabilities.values()),
                     'response_invalid')
            total = math.fsum(probabilities.values())
            _require(total > 0 and abs(total - 1) <= probability_tolerance(len(keys)),
                     'response_invalid')
            clean[qid] = {'type': kind, 'confidence': confidence,
                          'probabilities': probabilities, kind: value}
            if kind == 'score':
                legend = answer.get('legend')
                _require(isinstance(legend, dict) and set(legend) == keys and
                         all(legend[str(i)] == description
                             for i, description in enumerate(question['criteria'])),
                         'response_invalid')
                clean[qid]['legend'] = legend
        return {'model': cls.MODEL, 'answers': clean,
                'usage': {k: usage[k] for k in ('input_tokens', 'output_tokens')}}


def validate_registry(registry):
    _require(isinstance(registry, dict) and registry)
    identities = set()
    for name, adapter in registry.items():
        _require(_nonempty(name) and getattr(adapter, 'NAME', None) == name)
        for attribute in ('MODEL', 'ENDPOINT'):
            _require(_nonempty(getattr(adapter, attribute, None)))
        timeout = getattr(adapter, 'TIMEOUT_SECONDS', None)
        _require(_number(timeout) and timeout > 0)
        for method in ('build_wire', 'validate_response'):
            _require(callable(getattr(adapter, method, None)))
        identity = (adapter.MODEL, adapter.ENDPOINT)
        _require(identity not in identities)
        identities.add(identity)
    return registry


class Registry:
    """Resolve only the caller's adapters."""
    validate_usage = staticmethod(validate_usage)

    def __init__(self, adapters):
        self.adapters = adapters

    def validate(self):
        return validate_registry(self.adapters)

    def resolve_by_name(self, name):
        adapters = self.validate()
        try:
            return adapters[name]
        except (KeyError, TypeError):
            raise ValueError('input_invalid') from None
