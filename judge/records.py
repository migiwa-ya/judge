"""Private judge records. All helpers receive core explicitly to avoid cycles.

Locked helpers never acquire another lock. Callers acquire journal before
records, and retain both until the returned in-memory snapshot is complete.
"""
from contextlib import contextmanager
import fcntl
import hashlib
import os
import re
import uuid

MAX_ASSESSMENT_BYTES = 262144 + 32768
MAX_INTERNAL_BYTES = MAX_ASSESSMENT_BYTES + 32768
MAX_RECORD_BYTES = 16 * 65536
DIGEST = re.compile(r'[0-9a-f]{64}\Z')
IDENTIFIER = re.compile(r'[a-z0-9][a-z0-9-]{0,63}\Z')
UUID_PATTERN = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
SESSION_NAMES = (
    ('call', re.compile(r'call-[0-9]{6}\.(?:request|binding|result|raw)\.json')),
    # ask uses uuid.hex, assess uses the hyphenated UUID.
    ('invocation', re.compile(rf'invocation-({UUID_PATTERN}|[0-9a-f]{{32}})\.json')),
    ('set', re.compile(rf'set-({UUID_PATTERN})\.json')),
    ('set_lock', re.compile(rf'set-({UUID_PATTERN})\.lock')),
    ('pending', re.compile(r'pending-([0-9a-f]{32})\.json')),
)


def session_record(name):
    """Classify a basename without inspecting the directory entry."""
    if name in ('config.json', 'journal.jsonl', 'records.lock', 'sets.lock'):
        return name, 0o400 if name == 'config.json' else 0o600, None
    for kind, pattern in SESSION_NAMES:
        match = pattern.fullmatch(name)
        if match:
            return kind, 0o600, match[1] if match.lastindex else None
    return None


def session_records(root):
    for path in root.iterdir():
        record = session_record(path.name)
        if record:
            yield path, *record


def canonical_uuid(c, value):
    c.require(isinstance(value, str))
    try:
        c.require(str(uuid.UUID(value)) == value)
    except (ValueError, AttributeError):
        raise ValueError('input_invalid') from None
    return value


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def read_private(c, path, mode=0o600, limit=MAX_RECORD_BYTES, target=None):
    target = target or c.file_target(path)
    fd = c._open(path, os.O_RDONLY, mode, target)
    try:
        with c.diagnostic(target, 'read'):
            return _read_bytes(c, fd, limit)
    finally:
        os.close(fd)


def _read_bytes(c, fd, limit):
    chunks, size = [], 0
    while size <= limit:
        chunk = os.read(fd, min(65536, limit + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    c.require(size <= limit, 'session_invalid')
    return b''.join(chunks)


@contextmanager
def lock(c, path, exclusive=False):
    fd = c._open(path, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('session_busy') from None
        yield fd
    finally:
        os.close(fd)


@contextmanager
def snapshot(c, root, exclusive=False):
    with lock(c, root / 'journal.jsonl') as journal_fd:
        with lock(c, root / 'records.lock', exclusive):
            yield journal_fd


def atomic_write(c, root, path, raw):
    temporary = root / ('pending-' + uuid.uuid4().hex + '.json')
    c._create(temporary, raw)
    os.replace(temporary, path)
    c._sync_dir(root)


def envelope(c, raw, adapter):
    if isinstance(raw, bytes):
        c.require(len(raw) <= MAX_ASSESSMENT_BYTES, 'request_too_large')
        value = c.strict_json(raw)
    else:
        value = raw
        c.require(len(c.encoded(value)) <= MAX_ASSESSMENT_BYTES, 'request_too_large')
    c.require(isinstance(value, dict) and set(value) ==
              {'schema', 'work_id', 'purpose', 'revision', 'request'})
    c.require(type(value['schema']) is int and value['schema'] == 1)
    canonical_uuid(c, value['work_id'])
    c.require(isinstance(value['purpose'], str) and IDENTIFIER.fullmatch(value['purpose']))
    revision = value['revision']
    c.require(isinstance(revision, dict) and set(revision) == {'contract', 'plan', 'stage'})
    c.require(all(v is None or type(v) is int and v >= 1 for v in revision.values()))
    c.require(len(c.encoded(value['request'])) <= c.MAX_REQUEST_BYTES, 'request_too_large')
    wire = c.validate_request(value['request'], adapter.NAME)
    return value, wire


def membership(c, value, questions):
    """Validate the internal, immutable set membership (never an outer key).

    units is an ordered list of {unit_id, question_ids, definition_sha256,
    dependencies_sha256}. Every wire question belongs to exactly one unit.
    """
    c.require(isinstance(value, dict) and set(value) ==
              {'set_run_id', 'set_sha256', 'snapshot_sha256', 'request_id', 'units'})
    canonical_uuid(c, value['set_run_id'])
    for key in ('set_sha256', 'snapshot_sha256'):
        c.require(isinstance(value[key], str) and DIGEST.fullmatch(value[key]))
    c.require(c.nonempty(value['request_id']) and len(value['request_id']) <= 128)
    c.require(isinstance(value['units'], list) and 1 <= len(value['units']) <= 16)
    ids, qids = set(), []
    for unit in value['units']:
        c.require(isinstance(unit, dict) and set(unit) ==
                  {'unit_id', 'question_ids', 'definition_sha256', 'dependencies_sha256'})
        c.require(c.nonempty(unit['unit_id']) and len(unit['unit_id']) <= 128
                  and unit['unit_id'] not in ids)
        ids.add(unit['unit_id'])
        for key in ('definition_sha256', 'dependencies_sha256'):
            c.require(isinstance(unit[key], str) and DIGEST.fullmatch(unit[key]))
        c.require(isinstance(unit['question_ids'], list) and unit['question_ids'])
        c.require(all(isinstance(q, str) and q in questions for q in unit['question_ids']))
        qids.extend(unit['question_ids'])
    c.require(len(qids) == len(set(qids)) and set(qids) == set(questions))
    return value


def binding(c, assessment, wire, adapter, run_id, member=None):
    canonical_uuid(c, run_id)
    result = dict(schema=1, run_id=run_id, work_id=assessment['work_id'],
                  purpose=assessment['purpose'], revision=assessment['revision'],
                  backend=adapter.NAME, model=adapter.MODEL,
                  request_sha256=digest(c.encoded(wire)))
    if member is not None:
        result['membership'] = membership(c, member, wire['questions'])
    return result


def validate_binding(c, value, wire, adapter):
    keys = {'schema', 'run_id', 'work_id', 'purpose', 'revision', 'backend',
            'model', 'request_sha256'}
    c.require(isinstance(value, dict) and set(value) in (keys, keys | {'membership'}),
              'session_invalid')
    assessment = dict(schema=value['schema'], work_id=value['work_id'],
                      purpose=value['purpose'], revision=value['revision'],
                      request=dict(state=wire['state'], questions=wire['questions']))
    envelope(c, assessment, adapter)
    c.require(value == binding(c, assessment, wire, adapter, value['run_id'],
                              value.get('membership')), 'session_invalid')
    return value


def _validate_call(c, entry, saved, bound, adapter):
    """Pure call expansion only; the caller always reads and checks live files."""
    wire = c.strict_json(saved)
    c.require(isinstance(wire, dict) and set(wire) == {'model', 'state', 'questions'}
              and wire['model'] == adapter.MODEL and isinstance(wire['state'], str),
              'session_invalid')
    c.require(saved == c.encoded(wire), 'session_invalid')
    c.validate_criteria(dict(state=wire['state'], questions=wire['questions']))
    if bound is not None:
        value = validate_binding(c, c.strict_json(bound), wire, adapter)
        c.require(value['run_id'] == entry['run_id'] and
                  value['request_sha256'] == entry['request_sha256'], 'session_invalid')


def read_config(c, root):
    config_raw = read_private(c, root / 'config.json', 0o400, c.MAX_REQUEST_BYTES)
    with c.diagnostic('file=config.json', 'config'):
        config = c.strict_json(config_raw)
        c.require(isinstance(config, dict) and set(config) ==
                  {'schema', 'backend', 'model', 'endpoint', 'settings', 'max_calls', 'deadline'}, 'session_invalid')
        c.require(type(config['schema']) is int and config['schema'] == 1 and
                  type(config['max_calls']) is int and 1 <= config['max_calls'] <= c.MAX_CALLS
                  and c.number(config['deadline']), 'session_invalid')
    return config, config_raw


def configured_backend(c, config):
    try:
        adapter = c.backends.resolve_by_name(config['backend'])
    except ValueError:
        raise ValueError('backend_changed') from None
    c.require(config['model'] == adapter.MODEL and config['endpoint'] == adapter.ENDPOINT
              and config['settings'] == getattr(adapter, 'SETTINGS_DIGEST', None),
              'backend_changed')
    return adapter


def session_backend(c, root):
    """Select an adapter before request validation. Ledger checks still apply."""
    config, _ = read_config(c, root)
    with c.diagnostic('file=config.json', 'backend'):
        return configured_backend(c, config)


def ledger_locked(c, root, journal_fd, adapter=None):
    with c.diagnostic('file=journal.jsonl', 'read'):
        os.lseek(journal_fd, 0, os.SEEK_SET)
        raw = os.read(journal_fd, 1048577)
        c.require(len(raw) <= 1048576 and raw.endswith(b'\n'), 'session_invalid')
    config, config_raw = read_config(c, root)
    with c.diagnostic('file=config.json', 'backend'):
        stored = configured_backend(c, config)
        c.require(adapter is None or adapter.NAME == stored.NAME, 'session_invalid')
        adapter = stored
    with c.diagnostic('file=journal.jsonl', 'journal'):
        entries = _entries(c, root, raw, config, config_raw, adapter)
    return config, entries


def _entries(c, root, raw, config, config_raw, adapter):
    lines = raw.splitlines()
    entries = [c.strict_json(line) for line in lines]
    c.require(entries and entries[0] == dict(event='init', config_sha256=digest(config_raw)),
              'session_invalid')
    runs = set()
    dependencies = c.memo_dependencies(globals(), adapters=(adapter,))
    for n, entry in enumerate(entries[1:], 1):
        keys = {'event', 'call', 'request_sha256'}
        c.require(isinstance(entry, dict) and set(entry) in
                  (keys, keys | {'run_id', 'binding_sha256'}) and
                  entry['event'] == 'reserved' and type(entry['call']) is int
                  and entry['call'] == n, 'session_invalid')
        saved = read_private(c, root / f'call-{n:06d}.request.json', limit=c.MAX_REQUEST_BYTES)
        with c.diagnostic(f'file=call-{n:06d}.request.json', 'digest'):
            c.require(digest(saved) == entry['request_sha256'], 'session_invalid')
        bound = None
        try:
            if 'run_id' in entry:
                canonical_uuid(c, entry['run_id'])
                c.require(entry['run_id'] not in runs, 'session_invalid')
                runs.add(entry['run_id'])
                bound = read_private(c, root / f'call-{n:06d}.binding.json')
                with c.diagnostic(f'file=call-{n:06d}.binding.json', 'digest'):
                    c.require(digest(bound) == entry['binding_sha256'], 'session_invalid')
        except (OSError, ValueError):
            # Report invalid wire data first if both files are malformed.
            _validate_call(c, entry, saved, None, adapter)
            raise
        c.memoized('judge-records.call', (lines[n], n, saved, bound),
            lambda: _validate_call(c, entry, saved, bound, adapter),
            dependencies=dependencies, limit=4096)
    c.require(len(entries) - 1 <= config['max_calls'], 'session_invalid')
    return entries


def validate_result(c, value, wire, adapter, call):
    keys = {'status', 'reason', 'answers', 'model', 'usage', 'api_calls',
            'elapsed_seconds', 'advisory', 'execution_authorized', 'call'}
    c.require(isinstance(value, dict) and set(value) == keys, 'session_invalid')
    c.require(type(value['call']) is int and value['call'] == call and
              value['model'] == adapter.MODEL and value['advisory'] is True and
              value['execution_authorized'] is False and type(value['api_calls']) is int
              and value['api_calls'] in (0, 1) and c.number(value['elapsed_seconds'])
              and value['elapsed_seconds'] >= 0, 'session_invalid')
    if value['status'] == 'ok':
        c.require(value['reason'] is None and value['api_calls'] == 1, 'session_invalid')
        clean = adapter.validate_response(value, wire['questions'])
        c.backends.validate_usage(adapter, clean, wire)
        c.require(clean == {k: value[k] for k in ('model', 'answers', 'usage')},
                  'session_invalid')
    else:
        c.require(value['status'] == 'unavailable' and value['reason'] in c.ERRORS
                  and value['answers'] == {} and value['usage'] is None, 'session_invalid')
    return value


def validate_unreserved_result(c, value, adapter):
    keys = {'status', 'reason', 'answers', 'model', 'usage', 'api_calls',
            'elapsed_seconds', 'advisory', 'execution_authorized'}
    c.require(isinstance(value, dict) and set(value) == keys and
              value['status'] == 'unavailable' and isinstance(value['reason'], str)
              and value['reason'] in c.ERRORS | {'worker_unavailable'}
              and value['answers'] == {} and value['usage'] is None and
              value['model'] == adapter.MODEL and type(value['api_calls']) is int
              and value['api_calls'] == 0 and c.number(value['elapsed_seconds'])
              and value['elapsed_seconds'] >= 0 and value['advisory'] is True
              and value['execution_authorized'] is False, 'session_invalid')


def call_locked(c, root, entries, adapter, run_id):
    matches = [e for e in entries[1:] if e.get('run_id') == run_id]
    if not matches:
        return None
    c.require(len(matches) == 1, 'session_invalid')
    entry = matches[0]
    call = entry['call']
    wire = c.strict_json(read_private(c, root / f'call-{call:06d}.request.json',
                                      limit=c.MAX_REQUEST_BYTES))
    binding_raw = read_private(c, root / f'call-{call:06d}.binding.json')
    result_path = root / f'call-{call:06d}.result.json'
    result_raw = read_private(c, result_path) if os.path.lexists(result_path) else None
    with c.diagnostic(c.file_target(result_path), 'result'):
        result = (validate_result(c, c.strict_json(result_raw), wire, adapter, call)
                  if result_raw is not None else None)
    return dict(call=call, wire=wire, binding=c.strict_json(binding_raw), result=result,
                binding_sha256=digest(binding_raw),
                result_sha256=digest(result_raw) if result_raw is not None else None)


def receipt(c, value, run_id):
    c.require(isinstance(value, dict) and set(value) == {'schema', 'run_id', 'invocation_sha256'}
              and type(value['schema']) is int and value['schema'] == 1)
    canonical_uuid(c, value['run_id'])
    c.require(value['run_id'] == run_id and isinstance(value['invocation_sha256'], str)
              and DIGEST.fullmatch(value['invocation_sha256']))
    return value


RESERVATION_FIELDS = {'call', 'binding_ref', 'binding_sha256', 'result_sha256'}


def finalize_locked(c, root, path, record, result, elapsed, adapter, run_id,
                    assessment, wire, entries, member=None):
    """Caller holds journal SH and records EX after child termination."""
    with_data = dict(record, status='finished', elapsed_seconds=elapsed, result=result)
    # Reservation evidence is authoritative, including failures after reservation.
    saved = call_locked(c, root, entries, adapter, run_id)
    if saved is None:
        c.require(RESERVATION_FIELDS.isdisjoint(record), 'session_invalid')
    if saved is not None:
        c.require(saved['binding'] == binding(c, assessment, wire, adapter, run_id, member)
                  and c.encoded(saved['wire']) == c.encoded(wire), 'session_invalid')
        if saved['result'] is not None:
            c.require(c.encoded(saved['result']) == c.encoded(result), 'session_invalid')
        else:
            validate_unreserved_result(c, result, adapter)
        with_data.update(call=saved['call'], binding_ref=f"call-{saved['call']:06d}.binding.json",
                         binding_sha256=saved['binding_sha256'], result_sha256=saved['result_sha256'])
    if saved is None:
        validate_unreserved_result(c, result, adapter)
    raw = c.encoded(with_data)
    atomic_write(c, root, path, raw)
    return dict(schema=1, run_id=run_id, invocation_sha256=digest(raw))


def check_locked(c, root, entries, adapter, assessment, wire, run_id, notification=None,
                 member=None, expected_adapter=None):
    """Read and validate one target using the caller's already locked snapshot."""
    answer = dict(status='unavailable', match='unavailable', reason=None, run_id=run_id,
                  target_matched=False, record_ref=None, result=None,
                  advisory=True, execution_authorized=False)
    def refusal(match, reason):
        answer.update(match=match, reason=reason)
        return answer
    path = root / f'invocation-{run_id}.json'
    reserved = any(e.get('run_id') == run_id for e in entries[1:])
    if not os.path.lexists(path):
        if reserved or notification is not None:
            c.diagnose(c.file_target(path), 'missing')
        return refusal('reference_unavailable' if reserved else 'not_run',
                       'reference_unavailable' if reserved else 'not_run')
    raw = read_private(c, path)
    with c.diagnostic(c.file_target(path), 'invocation'):
        record = c.strict_json(raw)
    base = {'schema', 'run_id', 'start_epoch', 'status'}
    finished = {'elapsed_seconds', 'result'}
    c.require(isinstance(record, dict) and base <= set(record) and
              set(record) <= base | finished | RESERVATION_FIELDS and type(record['schema']) is int
              and record['schema'] == 1 and record['run_id'] == run_id and
              c.number(record['start_epoch']) and record['start_epoch'] >= 0 and
              record['status'] in ('started', 'finished'), 'session_invalid')
    if record['status'] == 'started':
        c.require(set(record) == base, 'session_invalid')
    else:
        c.require(finished <= set(record) and c.number(record['elapsed_seconds'])
                  and record['elapsed_seconds'] >= 0 and isinstance(record['result'], dict),
                  'session_invalid')
    saved = call_locked(c, root, entries, adapter, run_id)
    if saved is None:
        c.require(RESERVATION_FIELDS.isdisjoint(record), 'session_invalid')
        if record['status'] == 'finished':
            validate_unreserved_result(c, record['result'], adapter)
    if saved is not None:
        answer['record_ref'] = dict(invocation=path.name, call=saved['call'])
        # Validate every available record before deciding target mismatch.
        if record['status'] == 'finished':
            c.require(finished <= set(record) and c.number(record['elapsed_seconds'])
                      and record['elapsed_seconds'] >= 0, 'session_invalid')
            if record.get('result_sha256') is not None and saved['result'] is None:
                c.diagnose(f"file=call-{saved['call']:06d}.result.json", 'missing')
                return refusal('reference_unavailable', 'reference_unavailable')
            c.require(RESERVATION_FIELDS <= set(record) and record.get('call') == saved['call'] and
                      record.get('binding_ref') == f"call-{saved['call']:06d}.binding.json"
                      and record.get('binding_sha256') == saved['binding_sha256']
                      and record.get('result_sha256') == saved['result_sha256'], 'session_invalid')
            if saved['result'] is not None:
                c.require(c.encoded(record['result']) == c.encoded(saved['result']), 'session_invalid')
            else:
                validate_unreserved_result(c, record['result'], adapter)
        expected = binding(c, assessment, wire, expected_adapter or adapter, run_id, member)
        if saved['binding'] != expected or \
                c.encoded(saved['wire']) != c.encoded(wire):
            fields = {('request' if key == 'request_sha256' else key)
                      for key in ('work_id', 'purpose', 'revision', 'backend', 'model', 'request_sha256')
                      if saved['binding'].get(key) != expected.get(key)}
            if c.encoded(saved['wire']) != c.encoded(wire):
                fields.add('request')
            answer['mismatch_fields'] = sorted(fields)
            return refusal('target_mismatch', 'target_mismatch')
        answer['target_matched'] = True
    if record['status'] == 'started':
        c.require(set(record) == base, 'session_invalid')
        return refusal('incomplete', 'execution_incomplete')
    c.require(finished <= set(record) and c.number(record['elapsed_seconds'])
              and record['elapsed_seconds'] >= 0, 'session_invalid')
    result = record['result']
    c.require(isinstance(result, dict) and result.get('status') in ('ok', 'unavailable'),
              'session_invalid')
    if notification is not None:
        receipt(c, notification, run_id)
        c.require(notification['invocation_sha256'] == digest(raw), 'session_invalid')
    if result['status'] == 'unavailable':
        if saved is None or saved['result'] is None:
            validate_unreserved_result(c, result, adapter)
        return refusal('failed', result['reason'])
    c.require(saved is not None and saved['result'] is not None, 'session_invalid')
    if notification is None:
        return refusal('incomplete', 'completion_unconfirmed')
    if c.PROOFS:
        clean = {k: saved['result'][k] for k in ('model', 'answers', 'usage')}
        answer['proof'] = c.proof(root.name, expected, clean)
    answer.update(status='ok', match='success', reason=None, result=saved['result'])
    return answer
