"""Advisory decisions over verified answers."""
from . import core, records


def _require(condition):
    if not condition:
        raise ValueError('policy_invalid')


def _limit(value, maximum):
    _require(type(value) in (int, float) and 0 <= value <= maximum)


def _choices(values, criteria):
    _require(isinstance(values, list) and values and
             all(isinstance(v, str) and v in criteria for v in values) and
             len(set(values)) == len(values))


def validate_policy(policy, questions):
    """Return a validated policy from JSON bytes or a dictionary for known questions."""
    try:
        if isinstance(policy, bytes):
            _require(len(policy) <= core.MAX_REQUEST_BYTES)
            policy = core.strict_json(policy.decode('utf-8'))
        else:
            policy = core.duplicate(policy)
        _require(len(core.encoded(policy)) <= core.MAX_REQUEST_BYTES)
    except (ValueError, TypeError, OverflowError, RecursionError) as error:
        raise ValueError('policy_invalid') from error
    _require(isinstance(policy, dict) and set(policy) == {'schema', 'rules'} and
             type(policy['schema']) is int and policy['schema'] == 1)
    rules = policy['rules']
    _require(isinstance(rules, dict) and rules and rules.keys() == questions.keys())
    for key, rule in rules.items():
        question = questions[key]
        kind = question['type']
        _require(isinstance(rule, dict) and rule.get('type') == kind)
        if 'min_confidence' in rule:
            _require(kind != 'noul')
            _limit(rule['min_confidence'], 1)
        if kind == 'choice':
            _require(set(rule) <= {'type', 'pass', 'fail', 'min_confidence'})
            _choices(rule.get('pass'), question['criteria'])
            if 'fail' in rule:
                _choices(rule['fail'], question['criteria'])
                _require(set(rule['pass']).isdisjoint(rule['fail']))
        else:
            _require(kind in ('noul', 'score') and
                     set(rule) <= {'type', 'pass_min', 'fail_max', 'min_confidence'})
            maximum = 1 if kind == 'noul' else len(question['criteria']) - 1
            _limit(rule.get('pass_min'), maximum)
            if 'fail_max' in rule:
                _limit(rule['fail_max'], maximum)
                _require(rule['fail_max'] < rule['pass_min'])
    return policy


def _item(rule, answer):
    kind = rule['type']
    _require(answer['type'] == kind)
    value = answer[kind]
    item = dict(value=value, verdict='undetermined', reason='no_match')
    if kind != 'noul':
        item['confidence'] = answer['confidence']
    if 'min_confidence' in rule and answer['confidence'] < rule['min_confidence']:
        item['reason'] = 'low_confidence'
        return item
    if kind == 'choice':
        failed = value in rule.get('fail', ())
        passed = value in rule['pass']
    else:
        failed = 'fail_max' in rule and value <= rule['fail_max']
        passed = value >= rule['pass_min']
    if failed:
        item.update(verdict='fail', reason='fail_condition')
    elif passed:
        item.update(verdict='pass', reason='pass_condition')
    return item


def apply_policy(policy, answers):
    """Return (verdict, items) for a validated policy and verified answers."""
    rules = policy['rules']
    _require(rules and rules.keys() == answers.keys())
    items = {key: _item(rule, answers[key]) for key, rule in rules.items()}
    verdicts = {item['verdict'] for item in items.values()}
    overall = next(v for v in ('fail', 'undetermined', 'pass') if v in verdicts)
    return overall, items


def unavailable(run_id, reason):
    return dict(status='unavailable', reason=reason, run_id=run_id, verdict=None,
                items={}, policy_sha256=None, advisory=True, execution_authorized=False)


def from_check(checked, raw, policy):
    """Build the shared gate report only after successful receipt verification."""
    report = unavailable(checked['run_id'], checked['reason'])
    if checked['status'] != 'ok' or checked['match'] != 'success':
        return report
    assessment = core.strict_json(raw) if isinstance(raw, bytes) else raw
    try:
        validated = validate_policy(policy, assessment['request']['questions'])
    except ValueError:
        report['reason'] = 'policy_invalid'
        return report
    verdict, items = apply_policy(validated, checked['result']['answers'])
    report.update(status='ok', verdict=verdict, items=items,
                  policy_sha256=records.digest(core.encoded(validated)))
    return report
