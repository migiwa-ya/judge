"""Bounded judge ledger and validators."""
from collections import OrderedDict
from contextlib import contextmanager, suppress
from contextvars import ContextVar
import copy
import fcntl
import hashlib
import json
import marshal
import math
import os
from pathlib import Path
import stat
import sys
import threading
import time

from . import backends, records

MAX_CALLS = 500
DEADLINE_SECONDS = 86400
PROOFS = False
SET_ROOT = None
MAX_REQUEST_BYTES = 262144
MAX_RESPONSE_BYTES = 65536
MAX_BATCH_REQUESTS = 1000
MAX_BATCH_BYTES = MAX_BATCH_REQUESTS * (65536 + 1)
MAX_ASSESS_BATCH_REQUESTS = 16
MAX_ASSESS_BATCH_BYTES = MAX_ASSESS_BATCH_REQUESTS * (131072 + 1)
ERRORS = frozenset(('judge_disabled', 'judge_unknown', 'judge_duplicate', 'judge_invalid',
    'input_invalid', 'request_too_large', 'session_invalid',
    'backend_changed', 'session_busy', 'budget_exhausted', 'deadline_exceeded', 'auth_unavailable',
    'secret_echo', 'transport_unavailable', 'response_invalid', 'model_mismatch',
    'timeout', 'provider_failed', 'persistence_failed', 'target_mismatch',
    'record_invalid', 'reference_unavailable', 'completion_unconfirmed',
    'execution_incomplete', 'not_run'))


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'),
                      sort_keys=True, allow_nan=False).encode('utf-8')


def duplicate(value):
    """Copy eligible JSON values, exact bytes, and tuples through marshal.

    Callers must provide only JSON types, exact bytes, and tuples. In particular,
    bytearray, memoryview, array.array, and arbitrary objects are outside this
    helper's eligible input domain. If marshal rejects a value, fall back to
    copy.deepcopy.
    """
    try:
        return marshal.loads(marshal.dumps(value))
    except (ValueError, TypeError, OverflowError, RecursionError):
        return copy.deepcopy(value)


_memo = {}
_memo_lock = threading.RLock()


def _memo_input(value):
    """Order-preserving, type-exact input; unsupported graphs use the cold path."""
    if type(value) is bytes:
        return b'bytes\0' + value
    active = set()

    def supported(node, depth):
        if depth > 64:
            return False
        kind = type(node)
        if kind in (str, int, float, bool, type(None)):
            return True
        if kind not in (dict, list) or id(node) in active:
            return False
        active.add(id(node))
        try:
            if kind is dict:
                return all(type(key) is str and supported(item, depth + 1)
                           for key, item in node.items())
            return all(supported(item, depth + 1) for item in node)
        finally:
            active.remove(id(node))

    if not supported(value, 0):
        return None
    try:
        return b'json\0' + json.dumps(value, ensure_ascii=False, separators=(',', ':'),
            sort_keys=False, allow_nan=False).encode('utf-8')
    except (ValueError, TypeError, OverflowError, UnicodeError, RecursionError):
        # Only key construction is optional; derivation errors are never caught.
        return None


def _memo_constant(value):
    kind = type(value)
    if kind in (str, int, float, bool):
        return (kind.__name__, value)
    if kind in (tuple, frozenset):
        items = [_memo_constant(item) for item in value]
        if any(item is None for item in items):
            return None
        if kind is frozenset:
            items.sort(key=encoded)
        return (kind.__name__, items)
    return None


def memo_dependencies(*namespaces, adapters=()):
    """Snapshot current scalar/tuple/frozenset policy constants, never file state.

    Core, records and backend constants are shared dependencies of all callers.
    Keep adapters alive alongside each memo entry so their id cannot be recycled.
    """
    values = []
    for namespace in (globals(), vars(records), vars(backends), *namespaces):
        constants = []
        for name, value in sorted(namespace.items()):
            if name.isupper():
                item = _memo_constant(value)
                if item is not None:
                    constants.append((name, item))
        values.append(constants)
    values.append([(id(adapter), adapter.NAME, adapter.MODEL, adapter.ENDPOINT)
                   for adapter in adapters])
    return hashlib.sha256(encoded(values)).digest(), tuple(adapters)


def memoized(kind, inputs, derive, *, dependencies, limit=8):
    """Bounded process-local pure derivations; never a stored-file verdict.

    Inputs are separate, length-delimited parts so raw and JSON cannot alias.
    Eight large results bound retained working sets; ledgers use 4096 small
    successful validation markers (four full 1000-call sessions plus headroom).
    """
    key = hashlib.sha256(dependencies[0])
    for value in inputs:
        raw = _memo_input(value)
        if raw is None:
            return derive()
        key.update(len(raw).to_bytes(8, 'big'))
        key.update(raw)
    key = key.digest()
    with _memo_lock:
        cache = _memo.setdefault(kind, OrderedDict())
        if key in cache:
            return duplicate(cache[key][0])
    result = derive()
    with _memo_lock:
        cache[key] = (duplicate(result), dependencies[1])
        while len(cache) > limit:
            cache.popitem(last=False)
    return result


def require(condition, reason='input_invalid'):
    if not condition:
        raise ValueError(reason)


def strict_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result)
            result[key] = value
        return result
    def constant(value):
        raise ValueError('input_invalid')
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def validate_criteria(request):
    """Validate backend-neutral caller criteria without performing I/O."""
    require(isinstance(request, dict) and set(request) == {'state', 'questions'})
    state, questions = request['state'], request['questions']
    require(isinstance(state, (str, dict, list)))
    require(isinstance(questions, dict) and 1 <= len(questions) <= 16)
    for qid, q in questions.items():
        require(nonempty(qid) and isinstance(q, dict))
        require(set(q) <= {'type', 'instructions', 'criteria'})
        require(nonempty(q.get('instructions')))
        kind, criteria = q.get('type'), q.get('criteria')
        require(isinstance(kind, str) and kind in ('choice', 'score', 'noul'))
        if kind == 'choice':
            require(isinstance(criteria, dict) and 2 <= len(criteria) <= 255)
            require(all(nonempty(k) and nonempty(v) for k, v in criteria.items()))
        elif kind == 'score':
            require(isinstance(criteria, list) and 2 <= len(criteria) <= 10)
            require(all(nonempty(v) for v in criteria))
        elif 'criteria' in q:
            require(isinstance(criteria, dict) and set(criteria) == {'true', 'false'})
            require(all(nonempty(v) for v in criteria.values()))
    return request


def validate_request(request, backend, *, registry):
    """Validate caller criteria and return the selected backend's wire document."""
    adapter = registry.resolve_by_name(backend)
    validate_criteria(request)
    require(len(encoded(request)) <= MAX_REQUEST_BYTES, 'request_too_large')
    wire = adapter.build_wire(request)
    require(len(encoded(wire)) <= MAX_REQUEST_BYTES, 'request_too_large')
    return wire


def validate_response(document, questions, backend, *, registry):
    adapter = registry.resolve_by_name(backend)
    clean = adapter.validate_response(document, questions)
    backends.validate_usage(adapter, clean)
    return clean


def _check_git_marker(marker):
    try:
        try:
            info = marker.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return
        require(stat.S_ISDIR(info.st_mode), 'session_invalid')
        fd = os.open(marker, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            require(os.path.samestat(info, os.fstat(fd)), 'session_invalid')
            with os.scandir(fd) as entries:
                require(next(entries, None) is None, 'session_invalid')
        finally:
            os.close(fd)
    except OSError as error:
        raise ValueError('session_invalid') from error


def file_target(path):
    return 'file=' + path.name if records.session_record(path.name) else None


_reported = ContextVar('judge_diagnostics', default=None)


@contextmanager
def assessment_diagnostics():
    # Finalization rereads the ledger even after an unsuccessful ask.
    token = _reported.set(set())
    try:
        yield
    finally:
        _reported.reset(token)


def diagnose(target, check):
    # Only fixed roles, validated record names and numeric attributes.
    if target is None:
        return
    seen = _reported.get()
    if seen is not None:
        if (target, check) in seen:
            return
        seen.add((target, check))
    with suppress(Exception):
        print(f'judge: session_invalid {target} check={check}', file=sys.stderr)


def invalid(target, check):
    with diagnostic(target, check):
        raise ValueError('session_invalid')


@contextmanager
def diagnostic(target, check):
    """Report the innermost failure without changing the original exception."""
    try:
        yield
    except Exception as error:
        if not getattr(error, 'judge_reported', False):
            if isinstance(error, FileNotFoundError):
                check = 'missing'
            elif isinstance(error, FileExistsError):
                check = 'collision'
            diagnose(target, check)
            error.judge_reported = True
        raise


def _path(path, target='directory=session'):
    path = Path(path).expanduser().absolute()
    if '..' in path.parts:
        invalid(target, 'path')
    for ancestor in (path, *path.parents):
        if ancestor.is_symlink():
            invalid(target, 'symlink')
        with diagnostic(target, 'git_marker'):
            _check_git_marker(ancestor / '.git')
    return path


def _attribute_error(info, mode, directory=False):
    if stat.S_ISLNK(info.st_mode):
        return 'symlink'
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            return 'directory'
    elif not stat.S_ISREG(info.st_mode):
        return 'regular'
    if info.st_uid != os.getuid():
        return 'owner'
    if not directory and info.st_nlink != 1:
        return f'nlink expected=1 actual={info.st_nlink}'
    actual = stat.S_IMODE(info.st_mode)
    if actual != mode:
        return f'mode expected={mode:04o} actual={actual:04o}'


def _check_attributes(info, mode, target, *, directory=False):
    check = _attribute_error(info, mode, directory)
    if check:
        invalid(target, check)


def _open(path, flags, mode=0o600, target=None):
    target = target or file_target(path)
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode)
    except FileExistsError:
        # Existing shared locks are expected and checked on reopen.
        if path.name not in ('records.lock', 'sets.lock'):
            diagnose(target, 'collision')
        raise
    except OSError as error:
        check = 'missing' if isinstance(error, FileNotFoundError) else 'open'
        with suppress(OSError):
            check = _attribute_error(path.lstat(), mode) or check
        diagnose(target, check)
        error.judge_reported = True
        raise
    try:
        with diagnostic(target, 'stat'):
            _check_attributes(os.fstat(fd), mode, target)
    except Exception:
        os.close(fd)
        raise
    return fd


def _write(fd, raw):
    view = memoryview(raw)
    while view:
        written = os.write(fd, view)
        require(written > 0, 'persistence_failed')
        view = view[written:]
    os.fsync(fd)


def _create(path, raw, mode=0o600):
    fd = _open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        _write(fd, raw)
    finally:
        os.close(fd)


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _result(status='unavailable', reason=None, model=None, **extra):
    return dict(status=status, reason=reason, answers={}, model=model, usage=None,
                api_calls=0, elapsed_seconds=0.0, advisory=True,
                execution_authorized=False, **extra)


def _reason(error, default):
    return str(error) if type(error) is ValueError and str(error) in ERRORS else default


def init_session(path, max_calls, deadline, backend, *, c):
    """Create a new bounded session; never reuse or overwrite an existing path."""
    adapter = None
    try:
        adapter = c.backends.resolve_by_name(backend)
        require(type(max_calls) is int and 1 <= max_calls <= c.MAX_CALLS)
        now = time.time()
        require(number(deadline) and now < deadline <= now + DEADLINE_SECONDS)
        with diagnostic('directory=session', 'directory'):
            root = _path(path)
            require(root.parent.is_dir(), 'session_invalid')
            root.mkdir(mode=0o700)
            _check_attributes(root.lstat(), 0o700, 'directory=session', directory=True)
        config = encoded(dict(schema=1, backend=adapter.NAME, model=adapter.MODEL,
                              endpoint=adapter.ENDPOINT, settings=getattr(adapter, 'SETTINGS_DIGEST', None),
                              max_calls=max_calls, deadline=deadline))
        _create(root / 'config.json', config, 0o400)
        _create(root / 'journal.jsonl', encoded(dict(event='init',
                    config_sha256=hashlib.sha256(config).hexdigest())) + b'\n')
        _create(root / 'records.lock', b'')
        _sync_dir(root)
        return _result('ok', model=adapter.MODEL, session=str(root))
    except OSError as error:
        # An existing path is a validation failure; any other raw I/O failure
        # while initializing is a persistence failure.
        model = adapter.MODEL if adapter else c.DEFAULT_MODEL
        reason = 'session_invalid' if isinstance(error, FileExistsError) else 'persistence_failed'
        return _result(reason=reason, model=model)
    except Exception as error:
        model = adapter.MODEL if adapter else c.DEFAULT_MODEL
        return _result(reason=_reason(error, 'session_invalid'), model=model)


def private_dir(path, create=False, target='directory=session'):
    with diagnostic(target, 'directory'):
        path = _path(path, target)
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
        _check_attributes(path.lstat(), 0o700, target, directory=True)
    return path


def timeout_seconds(adapter):
    return adapter.TIMEOUT_SECONDS


def proof(session, bound, response):
    return dict(judge_session=session, run_id=bound['run_id'],
                set_run_id=bound.get('membership', {}).get('set_run_id'),
                purpose=bound['purpose'], request_sha256=bound['request_sha256'],
                binding_sha256=records.digest(encoded(bound)),
                response_sha256=records.digest(encoded(response)))


def split_batch(raw):
    """Return (whole-input refusal, [(physical line, preflight reason), ...])."""
    if not raw or len(raw) > MAX_BATCH_BYTES:
        return 'input_invalid', []
    lines = raw.split(b'\n')
    if raw.endswith(b'\n'):
        lines.pop()
    if not 1 <= len(lines) <= MAX_BATCH_REQUESTS:
        return 'input_invalid', []
    return None, [(line, 'input_invalid' if not line else
                   'request_too_large' if len(line) > MAX_REQUEST_BYTES else None)
                  for line in lines]


def check_directory(root):
    with diagnostic('directory=session', 'list'):
        for child, _, mode, _ in records.session_records(root):
            name = 'file=' + child.name
            with diagnostic(name, 'stat'):
                _check_attributes(child.lstat(), mode, name)


def available_paths(root, call):
    paths = [root / f'call-{call:06d}.{kind}.json' for kind in ('request', 'binding', 'result')]
    for path in paths:
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            diagnose(file_target(path), 'stat')
            raise
        invalid(file_target(path), 'collision')
    return paths


def ask(c, session, request, *, backend, send, target=None, prepare=None):
    """Reserve durably, then send once. Only validated results enter the ledger."""
    start = time.monotonic()
    result, journal_fd, call_path = None, None, None
    try:
        adapter = c.backends.resolve_by_name(backend)
        result = _result(model=adapter.MODEL)
        if isinstance(request, bytes):
            require(len(request) <= MAX_REQUEST_BYTES, 'request_too_large')
            try:
                request = strict_json(request)
            except (ValueError, UnicodeError, RecursionError):
                raise ValueError('input_invalid') from None
        wire = c.validate_request(request, backend)
        body = encoded(wire)
        bound = None
        if target is not None:
            require(isinstance(target, dict) and set(target) in
                    ({'run_id', 'assessment'}, {'run_id', 'assessment', 'membership'}))
            assessment, target_wire = records.envelope(c, target['assessment'], adapter)
            require(encoded(target_wire) == body)
            bound = records.binding(c, assessment, wire, adapter,
                                    target['run_id'], target.get('membership'))
        root = private_dir(session)
        check_directory(root)
        journal_fd = _open(root / 'journal.jsonl', os.O_RDWR | os.O_APPEND)
        try:
            fcntl.flock(journal_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('session_busy') from None
        with records.lock(c, root / 'records.lock'):
            config, entries = records.ledger_locked(c, root, journal_fd, adapter)
        if bound is not None:
            require(all(entry.get('run_id') != bound['run_id'] for entry in entries[1:]),
                    'session_invalid')
        used = len(entries) - 1
        require(used < config['max_calls'], 'budget_exhausted')
        seconds = c.timeout_seconds(adapter)
        require(config['deadline'] - time.time() >= seconds, 'deadline_exceeded')
        if prepare is not None:
            prepare(adapter)
        call = used + 1
        reservation = dict(event='reserved', call=call, request_sha256=hashlib.sha256(body).hexdigest())
        with records.lock(c, root / 'records.lock', True):
            request_path, binding_path, result_path = available_paths(root, call)
            _create(request_path, body)
            if bound is not None:
                binding_raw = encoded(bound)
                _create(binding_path, binding_raw)
                reservation.update(run_id=bound['run_id'], binding_sha256=records.digest(binding_raw))
            _sync_dir(root)
            _write(journal_fd, encoded(reservation) + b'\n')
        call_path = result_path
        result['call'] = call
        require(config['deadline'] - time.time() >= seconds, 'deadline_exceeded')
        attempt = dict(api_calls=0)
        try:
            document = send(root.name, bound, wire, attempt)
            validated = adapter.validate_response(document, wire['questions'])
            backends.validate_usage(adapter, validated, wire)
            require(isinstance(validated, dict) and set(validated) ==
                    {'model', 'answers', 'usage'}, 'response_invalid')
            require(validated['model'] == adapter.MODEL, 'response_invalid')
            result['model'] = validated['model']
            result['answers'] = validated['answers']
            result['usage'] = validated['usage']
            result.update(status='ok', reason=None)
        except TimeoutError:
            result.update(status='unavailable', reason='timeout', answers={}, usage=None)
        except Exception as error:
            result.update(status='unavailable', reason=_reason(error, 'provider_failed'),
                          answers={}, usage=None)
            received = attempt.get('received')
            if result['reason'] in ('response_invalid', 'model_mismatch') and received is not None:
                try:
                    with records.lock(c, root / 'records.lock', True):
                        _create(root / f'call-{call:06d}.raw.json', received)
                        _sync_dir(root)
                except Exception:
                    result['reason'] = 'persistence_failed'
        finally:
            result['api_calls'] = attempt['api_calls']
    except Exception as error:
        if result is None:
            result = _result(reason=_reason(error, 'session_invalid'), model=c.DEFAULT_MODEL)
        else:
            result.update(status='unavailable', reason=_reason(error, 'session_invalid'))
    finally:
        if result is not None:
            result['elapsed_seconds'] = max(0.0, time.monotonic() - start)
        if call_path is not None:
            try:
                with records.lock(c, call_path.parent / 'records.lock', True):
                    _create(call_path, encoded(result))
                    _sync_dir(call_path.parent)
            except Exception:
                result.update(status='unavailable', reason='persistence_failed', answers={}, usage=None)
        if journal_fd is not None:
            os.close(journal_fd)
    return result
