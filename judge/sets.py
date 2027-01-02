"""Deterministic offline set builder. Sources are caller-selected, non-secret JSON.

Target maps contain {evidence_ids: [...], definition: JSON}; unit targets are
maps of category to IDs. No path in content is opened. Dependencies include
all selected evidence plus caller-declared surrounding evidence.
"""
import os
from pathlib import Path
import re
import stat
from contextlib import contextmanager, ExitStack
import fcntl
import time
import uuid

from . import paths, secrets

MAX_SOURCE_BYTES = 16 * 1024 * 1024
MAX_UNITS = 1024
MAX_MANIFEST_BYTES = 1024 * 1024
CATEGORIES = ('requirements', 'changes', 'findings', 'relations')
KINDS = dict(zip(('requirement', 'change', 'finding', 'relation'), CATEGORIES))
ID = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}\Z')
ERRORS = frozenset(('coverage_incomplete', 'forbidden_path', 'suspected_secret', 'record_invalid'))


_CLEAN_MAX_STRINGS = 65536
_CLEAN_MAX_POLICIES = 8
_CLEAN_MAX_LENGTH = 1024
_clean = {}


def _policy_fingerprint(paths, secrets):
    return (secrets.suspected_secret, secrets.suspected_secret.__code__,
            tuple((pattern.pattern, pattern.flags) for pattern in secrets.SECRET_PATTERNS),
            paths.invalid_path_reason, paths.invalid_path_reason.__code__,
            paths.is_secret, paths.is_secret.__code__,
            tuple((pattern.pattern, pattern.flags) for pattern in paths.SECRET_PATTERNS))


def _remember_clean(values, value):
    values.add(value)
    if len(values) > _CLEAN_MAX_STRINGS:
        values.clear()


def _walk_safe(c, value, paths, secrets, secret_ok, path_ok):
    """Inspect values recursively, reusing only successful string derivations."""
    if isinstance(value, str):
        cacheable = type(value) is str and len(value) <= _CLEAN_MAX_LENGTH
        if not (cacheable and value in secret_ok):
            c.require(not secrets.suspected_secret(value), 'suspected_secret')
            if cacheable:
                _remember_clean(secret_ok, value)
    elif isinstance(value, dict):
        for key, item in value.items():
            c.require(isinstance(key, str))
            _walk_safe(c, key, paths, secrets, secret_ok, path_ok)
            if key in ('path', 'file', 'paths', 'files'):
                names = item if isinstance(item, list) else [item]
                def clean_path(name):
                    cacheable = type(name) is str and len(name) <= _CLEAN_MAX_LENGTH
                    if cacheable and name in path_ok:
                        return True
                    valid = (isinstance(name, str) and
                             paths.invalid_path_reason(name) is None and
                             not paths.is_secret(name))
                    if valid and cacheable:
                        _remember_clean(path_ok, name)
                    return valid
                c.require(all(clean_path(name) for name in names), 'forbidden_path')
            _walk_safe(c, item, paths, secrets, secret_ok, path_ok)
    elif isinstance(value, list):
        for item in value:
            _walk_safe(c, item, paths, secrets, secret_ok, path_ok)
    else:
        c.require(value is None or type(value) in (bool, int, float))


def _safe(c, value, paths, secrets):
    """Inspect all strings, including keys, before hashing or saving anything."""
    fingerprint = _policy_fingerprint(paths, secrets)
    if fingerprint not in _clean and len(_clean) >= _CLEAN_MAX_POLICIES:
        _clean.clear()
    if fingerprint not in _clean:
        _clean[fingerprint] = (set(), set())
    secret_ok, path_ok = _clean[fingerprint]
    _walk_safe(c, value, paths, secrets, secret_ok, path_ok)


def _ids(c, value, known=None, nonempty=False):
    c.require(isinstance(value, list) and (value or not nonempty))
    c.require(all(isinstance(v, str) and ID.fullmatch(v) for v in value))
    c.require(len(set(value)) == len(value))
    if known is not None:
        c.require(set(value) <= set(known), 'reference_unavailable')
    return sorted(value)


def _object(c, value, keys):
    c.require(isinstance(value, dict) and set(value) == set(keys))


def _parse(c, value):
    if isinstance(value, bytes):
        c.require(len(value) <= MAX_SOURCE_BYTES, 'request_too_large')
        value = c.strict_json(value)
    # Canonical roundtrip also rejects nonfinite numbers and unsupported types.
    return c.strict_json(c.encoded(value))


def prepare(c, snapshot, units, backend=None):
    """Return (immutable definition, {relative filename: canonical bytes})."""
    if backend is None:
        backend = getattr(c, "DEFAULT_BACKEND", None)
    source_size = sum(len(value) if isinstance(value, bytes) else len(c.encoded(value))
                      for value in (snapshot, units))
    c.require(source_size <= MAX_SOURCE_BYTES, 'request_too_large')
    try:
        adapter = c.backends.resolve_by_name(backend)
    except ValueError:
        # Preserve cold validation order and refusal reasons for invalid inputs.
        return _prepare(c, snapshot, units, backend)
    return c.memoized('judge-sets.prepare', (snapshot, units, backend),
        lambda: _prepare(c, snapshot, units, backend),
        dependencies=c.memo_dependencies(globals(), adapters=(adapter,)))


def _prepare(c, snapshot, units, backend):
    with c.diagnostic('input=snapshot', 'json'):
        snapshot = _parse(c, snapshot)
    with c.diagnostic('input=units', 'json'):
        units = _parse(c, units)
    c.require(len(c.encoded(snapshot)) + len(c.encoded(units)) <= MAX_SOURCE_BYTES,
              'request_too_large')
    _safe(c, snapshot, paths, secrets)
    _safe(c, units, paths, secrets)
    _object(c, snapshot, ('schema', 'snapshot_id', 'work_id', 'purpose', 'revision',
                         'policy_version', 'mapping_version', 'evidence', 'targets'))
    c.require(type(snapshot['schema']) is int and snapshot['schema'] == 1)
    c.records.canonical_uuid(c, snapshot['snapshot_id'])
    for name in ('policy_version', 'mapping_version'):
        c.require(isinstance(snapshot[name], str) and ID.fullmatch(snapshot[name]))
    evidence, targets = snapshot['evidence'], snapshot['targets']
    c.require(isinstance(evidence, dict) and evidence)
    for eid, entry in evidence.items():
        c.require(ID.fullmatch(eid))
        _object(c, entry, ('kind', 'content'))
        c.require(isinstance(entry['kind'], str) and ID.fullmatch(entry['kind']))
    _object(c, targets, CATEGORIES)
    for category, entries in targets.items():
        c.require(isinstance(entries, dict))
        for tid, entry in entries.items():
            c.require(ID.fullmatch(tid))
            _object(c, entry, ('evidence_ids', 'definition'))
            entry['evidence_ids'] = _ids(c, entry['evidence_ids'], evidence, True)
    c.require(isinstance(units, dict) and set(units) in
              ({'schema', 'units'}, {'schema', 'units', 'reuse_selectors'}))
    selectors = units.get('reuse_selectors', {})
    c.require(isinstance(selectors, dict))
    c.require(type(units['schema']) is int and units['schema'] == 1)
    c.require(isinstance(units['units'], list) and 1 <= len(units['units']) <= MAX_UNITS)
    adapter = c.backends.resolve_by_name(backend)
    seen, seen_questions = set(), set()
    covered = {cat: set() for cat in CATEGORIES}
    definitions, groups = [], []
    for unit in sorted(units['units'], key=lambda u: u.get('id', '') if isinstance(u, dict) else ''):
        _object(c, unit, ('id', 'kind', 'targets', 'evidence_ids', 'dependency_ids',
                          'dependencies_complete', 'questions'))
        uid = unit['id']
        c.require(isinstance(uid, str) and ID.fullmatch(uid) and uid not in seen)
        seen.add(uid)
        c.require(isinstance(unit['kind'], str) and unit['kind'] in KINDS)
        c.require(type(unit['dependencies_complete']) is bool)
        _object(c, unit['targets'], CATEGORIES)
        selected_targets = {}
        original_ids = set()
        for cat in CATEGORIES:
            ids = _ids(c, unit['targets'][cat], targets[cat], cat == KINDS[unit['kind']])
            unit['targets'][cat] = ids
            selected_targets[cat] = {tid: targets[cat][tid] for tid in ids}
            original_ids.update(eid for tid in ids for eid in targets[cat][tid]['evidence_ids'])
        # Coverage counts the corresponding directional unit, not incidental references.
        cat = KINDS[unit['kind']]
        covered[cat].update(unit['targets'][cat])
        sent = _ids(c, unit['evidence_ids'], evidence, True)
        deps = _ids(c, unit['dependency_ids'], evidence, True)
        c.require(original_ids <= set(sent) <= set(deps), 'reference_unavailable')
        unit['evidence_ids'], unit['dependency_ids'] = sent, deps
        questions = unit['questions']
        c.validate_criteria(dict(state={}, questions=questions))
        c.require(all(ID.fullmatch(q) and q not in seen_questions for q in questions))
        seen_questions.update(questions)
        state = dict(evidence={eid: evidence[eid] for eid in sent}, targets=selected_targets)
        assessment = dict(schema=1, work_id=snapshot['work_id'], purpose=snapshot['purpose'],
                          revision=snapshot['revision'], request=dict(state=state, questions=questions))
        c.records.envelope(c, assessment, adapter)
        dependency_manifest = dict(complete=unit['dependencies_complete'], evidence={
            eid: c.records.digest(c.encoded(evidence[eid])) for eid in deps})
        definitions.append(dict(unit=unit, definition_sha256=c.records.digest(c.encoded(dict(
            unit=unit, policy_version=snapshot['policy_version'], mapping_version=snapshot['mapping_version']))),
            dependencies=dependency_manifest,
            dependencies_sha256=c.records.digest(c.encoded(dependency_manifest))))
        group = None
        # Only identical selected material is grouped; declaration boundaries stay intact.
        for candidate in groups:
            if candidate['assessment']['request']['state'] != state:
                continue
            combined = dict(candidate['assessment']['request']['questions'], **questions)
            if len(combined) > 16:
                continue
            trial = dict(assessment, request=dict(state=state, questions=combined))
            try:
                c.records.envelope(c, trial, adapter)
            except ValueError as error:
                if str(error) != 'request_too_large':
                    raise
                continue
            candidate['assessment'] = trial
            group = candidate
            break
        if group is None:
            group = dict(assessment=assessment, unit_ids=[])
            groups.append(group)
        group['unit_ids'].append(uid)
    c.require(all(covered[cat] == set(targets[cat]) for cat in CATEGORIES), 'coverage_incomplete')
    c.require(set(selectors) <= seen, 'reference_unavailable')
    for uid, selector in selectors.items():
        _object(c, selector, ('set_run_id', 'request_id', 'unit_id', 'run_id', 'receipt'))
        c.records.canonical_uuid(c, selector['set_run_id'])
        c.records.canonical_uuid(c, selector['run_id'])
        c.require(all(isinstance(selector[k], str) and ID.fullmatch(selector[k])
                      for k in ('request_id', 'unit_id')))
        c.records.receipt(c, selector['receipt'], selector['run_id'])
    units['units'] = [entry['unit'] for entry in definitions]
    artifacts = {'snapshot.json': c.encoded(snapshot), 'units.json': c.encoded(units)}
    requests = []
    for n, group in enumerate(groups, 1):
        rid = f'request-{n:04d}'
        path = rid + '.json'
        raw = c.encoded(group['assessment'])
        artifacts[path] = raw
        _, wire = c.records.envelope(c, group['assessment'], adapter)
        requests.append(dict(id=rid, path=path, assessment_sha256=c.records.digest(raw),
                             wire_sha256=c.records.digest(c.encoded(wire)), unit_ids=group['unit_ids']))
    definition = dict(schema=1, backend=backend, snapshot_path='snapshot.json',
        snapshot_sha256=c.records.digest(artifacts['snapshot.json']), units_path='units.json',
        units_sha256=c.records.digest(artifacts['units.json']),
        targets={cat: sorted(targets[cat]) for cat in CATEGORIES}, units=definitions,
        requests=requests, reuse_selectors=selectors)
    c.require(len(c.encoded(definition)) <= MAX_MANIFEST_BYTES, 'request_too_large')
    return definition, artifacts


def membership(c, definition, request_id, set_run_id):
    request = next((r for r in definition['requests'] if r['id'] == request_id), None)
    c.require(request is not None, 'reference_unavailable')
    indexed = {u['unit']['id']: u for u in definition['units']}
    rows = [dict(unit_id=uid, question_ids=sorted(indexed[uid]['unit']['questions']),
                 definition_sha256=indexed[uid]['definition_sha256'],
                 dependencies_sha256=indexed[uid]['dependencies_sha256']) for uid in request['unit_ids']]
    result = dict(set_run_id=set_run_id, set_sha256=c.records.digest(c.encoded(definition)),
                  snapshot_sha256=definition['snapshot_sha256'], request_id=request_id, units=rows)
    return c.records.membership(c, result, [q for row in rows for q in row['question_ids']])


def _output_path(c, value, exists=False):
    with c.diagnostic('input=set', 'path'):
        if c.SET_ROOT is None:
            root = Path(value).absolute()
            c.require('..' not in root.parts)
            with c.diagnostic('input=set', 'symlink'):
                c.require(not any(p.is_symlink() for p in (root, *root.parents)))
            if exists:
                c._check_attributes(root.lstat(), 0o700, 'input=set', directory=True)
            return root
        root = c._path(value, 'input=set')
        c.require(root.parent.parent == c.SET_ROOT)
        c.private_dir(c.SET_ROOT.parent, target='directory=private_root')
        c.private_dir(c.SET_ROOT, target='input=set')
        c.private_dir(root.parent, target='input=set')
        if exists:
            c.private_dir(root, target='input=set')
    return root


def read_source(c, filename):
    """Read only explicit source files; deny known secret names before opening."""
    path = Path(filename).absolute()
    c.require(not paths.is_secret(path.as_posix()), 'forbidden_path')
    c.require('..' not in path.parts and not any(p.is_symlink() for p in (path, *path.parents)))
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        c.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        raw = stream.read(MAX_SOURCE_BYTES + 1)
    c.require(len(raw) <= MAX_SOURCE_BYTES, 'request_too_large')
    return raw


def build(c, snapshot, units, output_dir, backend=None):
    if backend is not None:
        c.backends.resolve_by_name(backend)
    definition, artifacts = prepare(c, snapshot, units, backend)
    root = _output_path(c, output_dir)
    root.mkdir(mode=0o700)  # Exclusive: never overwrite any existing output.
    _output_path(c, root, exists=True)
    for path, raw in artifacts.items():
        c._create(root / path, raw)
    c._create(root / 'set.json', c.encoded(definition))
    c._sync_dir(root)
    return dict(status='ok', set=str(root / 'set.json'),
                set_sha256=c.records.digest(c.encoded(definition)),
                snapshot_sha256=definition['snapshot_sha256'], coverage_complete=True,
                unit_count=len(definition['units']), request_count=len(definition['requests']))


def load(c, set_path):
    """Read private generated files and compare with their original expansion."""
    with c.diagnostic('input=set', 'set'):
        return _load(c, set_path)


def _load(c, set_path):
    path = Path(set_path).absolute()
    c.require(path.name == 'set.json')
    root = _output_path(c, path.parent, exists=True)
    raw = c.records.read_private(c, path, limit=MAX_MANIFEST_BYTES, target='input=set')
    definition = c.strict_json(raw)
    c.require(isinstance(definition, dict) and isinstance(definition.get('backend'), str))
    snapshot = c.records.read_private(c, root / 'snapshot.json', limit=MAX_SOURCE_BYTES, target='input=set')
    units = c.records.read_private(c, root / 'units.json', limit=MAX_SOURCE_BYTES, target='input=set')
    expected, artifacts = prepare(c, snapshot, units, definition['backend'])
    c.require(definition == expected and raw == c.encoded(expected), 'record_invalid')
    for filename, content in artifacts.items():
        saved = c.records.read_private(c, root / filename, limit=MAX_SOURCE_BYTES, target='input=set')
        c.require(saved == content, 'record_invalid')
    return definition, artifacts


# A set lock precedes journal/records. The mutable record is not a receipt:
# success still requires the notification returned after the final fsync.
MAX_HISTORY_BYTES = 16 * 1024 * 1024
BATCH_SIZE = 16
RUN_KEYS = {'schema', 'set_run_id', 'set_path', 'definition', 'set_sha256',
            'snapshot_sha256', 'state', 'requests', 'dispatches'}
STATES = {'not_started', 'dispatched', 'succeeded', 'failed', 'unconfirmed', 'reused'}


@contextmanager
def set_lock(c, root, run_id, exclusive=False):
    c.records.canonical_uuid(c, run_id)
    fd = c._open(root / f'set-{run_id}.lock', os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('set_busy') from None
        yield
    finally:
        os.close(fd)


@contextmanager
def execution_lock(c, root):
    try:
        c._create(root / 'sets.lock', b'')
        c._sync_dir(root)
    except FileExistsError:
        pass
    with c.records.lock(c, root / 'sets.lock', True):
        yield


def _source_locks(c, root, run, definition, locks, all_runs=False):
    reuse = {s['set_run_id'] for s in definition['reuse_selectors'].values()}
    ids = reuse.copy()
    if all_runs:
        # Inspect only fixed private set records in this explicit session.
        ids.update(uid for _, kind, _, uid in c.records.session_records(root) if kind == 'set')
    ids.discard(run['set_run_id'])
    for source_id in sorted(ids):
        with ExitStack() as temporary:
            owner = locks if source_id in reuse else temporary
            owner.enter_context(set_lock(c, root, source_id))
            source, _ = _read_run_metadata(c, root, source_id)
            if all_runs:
                c.require(all(d['terminated'] for d in source['dispatches'].values()),
                          'execution_unconfirmed')


def _save_run(c, root, run):
    raw = c.encoded(run)
    c.require(len(raw) <= MAX_HISTORY_BYTES, 'request_too_large')
    c.records.atomic_write(c, root, root / f"set-{run['set_run_id']}.json", raw)


def _definition_metadata(c, definition):
    """Validate retained definition structure without reopening old materials.

    This validates termination metadata only. Resume, reuse and check still
    require load() to reproduce every original artifact exactly.
    """
    _object(c, definition, ('schema', 'backend', 'snapshot_path', 'snapshot_sha256',
        'units_path', 'units_sha256', 'targets', 'units', 'requests', 'reuse_selectors'))
    c.require(len(c.encoded(definition)) <= MAX_MANIFEST_BYTES, 'record_invalid')
    c.require(type(definition['schema']) is int and definition['schema'] == 1, 'record_invalid')
    c.require(isinstance(definition['backend'], str) and definition['backend'].strip(),
              'record_invalid')
    c.require(definition['snapshot_path'] == 'snapshot.json' and
              definition['units_path'] == 'units.json', 'record_invalid')
    def checksum(value):
        c.require(isinstance(value, str) and c.records.DIGEST.fullmatch(value), 'record_invalid')
    checksum(definition['snapshot_sha256'])
    checksum(definition['units_sha256'])
    _object(c, definition['targets'], CATEGORIES)
    for values in definition['targets'].values():
        _ids(c, values)
    c.require(isinstance(definition['units'], list) and
              1 <= len(definition['units']) <= MAX_UNITS, 'record_invalid')
    indexed, questions = {}, set()
    covered = {cat: set() for cat in CATEGORIES}
    for entry in definition['units']:
        _object(c, entry, ('unit', 'definition_sha256', 'dependencies', 'dependencies_sha256'))
        unit = entry['unit']
        _object(c, unit, ('id', 'kind', 'targets', 'evidence_ids', 'dependency_ids',
                          'dependencies_complete', 'questions'))
        _ids(c, [unit['id']], nonempty=True)
        c.require(unit['id'] not in indexed and unit['kind'] in KINDS and
                  type(unit['dependencies_complete']) is bool, 'record_invalid')
        indexed[unit['id']] = entry
        _object(c, unit['targets'], CATEGORIES)
        for cat in CATEGORIES:
            _ids(c, unit['targets'][cat], definition['targets'][cat], cat == KINDS[unit['kind']])
        covered[KINDS[unit['kind']]].update(unit['targets'][KINDS[unit['kind']]])
        _ids(c, unit['evidence_ids'], nonempty=True)
        _ids(c, unit['dependency_ids'], nonempty=True)
        c.require(set(unit['evidence_ids']) <= set(unit['dependency_ids']), 'record_invalid')
        c.validate_criteria(dict(state={}, questions=unit['questions']))
        c.require(not (questions & set(unit['questions'])), 'record_invalid')
        _ids(c, list(unit['questions']), nonempty=True)
        questions.update(unit['questions'])
        checksum(entry['definition_sha256'])
        checksum(entry['dependencies_sha256'])
        deps = entry['dependencies']
        _object(c, deps, ('complete', 'evidence'))
        c.require(type(deps['complete']) is bool and deps['complete'] == unit['dependencies_complete']
                  and isinstance(deps['evidence'], dict) and
                  set(deps['evidence']) == set(unit['dependency_ids']), 'record_invalid')
        for value in deps['evidence'].values():
            checksum(value)
        c.require(c.records.digest(c.encoded(deps)) == entry['dependencies_sha256'], 'record_invalid')
    c.require(all(covered[cat] == set(definition['targets'][cat]) for cat in CATEGORIES), 'record_invalid')
    c.require(isinstance(definition['requests'], list) and
              1 <= len(definition['requests']) <= MAX_UNITS, 'record_invalid')
    requests, assigned = set(), set()
    for request in definition['requests']:
        _object(c, request, ('id', 'path', 'assessment_sha256', 'wire_sha256', 'unit_ids'))
        _ids(c, [request['id']], nonempty=True)
        c.require(request['id'] not in requests and request['path'] == request['id']+'.json', 'record_invalid')
        requests.add(request['id'])
        _ids(c, request['unit_ids'], indexed, True)
        c.require(not (assigned & set(request['unit_ids'])), 'record_invalid')
        assigned.update(request['unit_ids'])
        c.require(sum(len(indexed[uid]['unit']['questions']) for uid in request['unit_ids']) <= 16,
                  'record_invalid')
        checksum(request['assessment_sha256'])
        checksum(request['wire_sha256'])
    c.require(assigned == set(indexed), 'record_invalid')
    selectors = definition['reuse_selectors']
    c.require(isinstance(selectors, dict) and set(selectors) <= set(indexed), 'record_invalid')
    for selector in selectors.values():
        _object(c, selector, ('set_run_id', 'request_id', 'unit_id', 'run_id', 'receipt'))
        c.records.canonical_uuid(c, selector['set_run_id'])
        c.records.canonical_uuid(c, selector['run_id'])
        _ids(c, [selector['request_id']])
        _ids(c, [selector['unit_id']])
        c.records.receipt(c, selector['receipt'], selector['run_id'])


def _read_run_metadata(c, root, run_id):
    c.records.canonical_uuid(c, run_id)
    path = root / f'set-{run_id}.json'
    raw = c.records.read_private(c, path, limit=MAX_HISTORY_BYTES)
    with c.diagnostic(c.file_target(path), 'set_metadata'):
        return _validate_run_metadata(c, raw, run_id)


def _validate_run_metadata(c, raw, run_id):
    run = c.strict_json(raw)
    c.require(raw == c.encoded(run), 'record_invalid')
    c.require(isinstance(run, dict) and set(run) == RUN_KEYS and run['schema'] == 1
              and type(run['schema']) is int and run['set_run_id'] == run_id
              and run['state'] in ('partial', 'complete'), 'record_invalid')
    c.require(isinstance(run['set_path'], str) and Path(run['set_path']).is_absolute()
              and Path(run['set_path']).name == 'set.json' and '..' not in Path(run['set_path']).parts,
              'record_invalid')
    definition = run['definition']
    _definition_metadata(c, definition)
    c.require(run['set_sha256'] == c.records.digest(c.encoded(definition)) and
              run['snapshot_sha256'] == definition['snapshot_sha256'], 'record_invalid')
    expected_ids = {r['id'] for r in definition['requests']}
    c.require(isinstance(run['requests'], dict) and set(run['requests']) == expected_ids
              and isinstance(run['dispatches'], dict), 'record_invalid')
    runs = set()
    for rid, row in run['requests'].items():
        _object(c, row, ('state', 'attempts'))
        c.require(row['state'] in STATES and isinstance(row['attempts'], list), 'record_invalid')
        c.require(bool(row['attempts']) == (row['state'] not in ('not_started', 'reused')),
                  'record_invalid')
        request = next(r for r in definition['requests'] if r['id'] == rid)
        if row['state'] == 'reused':
            c.require(set(request['unit_ids']) <= set(definition['reuse_selectors']), 'record_invalid')
        for attempt in row['attempts']:
            _object(c, attempt, ('run_id', 'state', 'receipt', 'dispatch_id'))
            c.records.canonical_uuid(c, attempt['run_id'])
            c.require(attempt['run_id'] not in runs and attempt['state'] in
                      ('dispatched', 'succeeded', 'failed', 'unconfirmed'), 'record_invalid')
            runs.add(attempt['run_id'])
            c.require(attempt['dispatch_id'] in run['dispatches'], 'record_invalid')
            dispatch = run['dispatches'][attempt['dispatch_id']]
            c.require(rid in dispatch['request_ids'], 'record_invalid')
            if attempt['receipt'] is not None:
                c.records.receipt(c, attempt['receipt'], attempt['run_id'])
            if attempt['state'] == 'succeeded':
                c.require(attempt['receipt'] is not None and dispatch['terminated'] is True,
                          'record_invalid')
            if attempt['state'] == 'failed':
                c.require(dispatch['terminated'] is True and attempt['receipt'] is not None,
                          'record_invalid')
            if attempt['state'] in ('dispatched', 'unconfirmed'):
                c.require(attempt['receipt'] is None, 'record_invalid')
        if row['attempts']:
            c.require(row['state'] == row['attempts'][-1]['state'], 'record_invalid')
    for did, dispatch in run['dispatches'].items():
        c.records.canonical_uuid(c, did)
        _object(c, dispatch, ('request_ids', 'identity', 'terminated'))
        _ids(c, dispatch['request_ids'], expected_ids, True)
        c.require(type(dispatch['terminated']) is bool, 'record_invalid')
        if dispatch['identity'] is not None:
            _object(c, dispatch['identity'], ('pid', 'process_group', 'process_start_ticks',
                                             'owner_pid', 'owner_start_ticks'))
            c.require(type(dispatch['identity']['pid']) is int and dispatch['identity']['pid'] > 0
                      and dispatch['identity']['process_group'] == dispatch['identity']['pid'],
                      'record_invalid')
            identity = dispatch['identity']
            c.require(type(identity['owner_pid']) is int and identity['owner_pid'] > 0,
                      'record_invalid')
            ticks = (identity['process_start_ticks'], identity['owner_start_ticks'])
            c.require(ticks == (None, None) or all(type(tick) is int and tick > 0 for tick in ticks),
                      'record_invalid')
        c.require(all(sum(a['dispatch_id'] == did for a in run['requests'][rid]['attempts']) == 1
                      for rid in dispatch['request_ids']), 'record_invalid')
    if run['state'] == 'complete':
        c.require(all(row['state'] in ('succeeded', 'reused') for row in run['requests'].values()),
                  'record_invalid')
    return run, raw


def _read_run(c, root, run_id):
    run, raw = _read_run_metadata(c, root, run_id)
    definition, artifacts = load(c, run['set_path'])
    c.require(run['definition'] == definition, 'record_invalid')
    return run, definition, artifacts, raw


def _checked_attempt(c, root, run, definition, artifacts, rid, attempt, entries, adapter):
    request = next(r for r in definition['requests'] if r['id'] == rid)
    assessment, wire = c.records.envelope(c, artifacts[request['path']], adapter)
    return c.records.check_locked(c, root, entries, adapter, assessment, wire,
        attempt['run_id'], attempt['receipt'], membership(c, definition, rid, run['set_run_id']))


def _validate_history(c, root, run, definition, artifacts, entries, adapter):
    for rid, row in run['requests'].items():
        for attempt in row['attempts']:
            checked = _checked_attempt(c, root, run, definition, artifacts, rid, attempt, entries, adapter)
            c.require(checked['match'] not in ('target_mismatch', 'record_invalid'), 'record_invalid')
            if attempt['state'] == 'succeeded':
                c.require(checked['status'] == 'ok', 'record_invalid')
            if attempt['state'] == 'failed':
                c.require(checked['match'] == 'failed', 'record_invalid')
            if attempt['receipt'] is not None:
                raw = c.records.read_private(c, root / f"invocation-{attempt['run_id']}.json")
                c.require(c.records.digest(raw) == attempt['receipt']['invocation_sha256'], 'record_invalid')


def _reuse(c, root, run, definition, artifacts, request, entries, adapter):
    """Explicit source receipts only; a partial source need not have other successes."""
    selectors = definition['reuse_selectors']
    c.require(set(request['unit_ids']) <= set(selectors), 'reuse_invalid')
    chosen = [selectors[uid] for uid in request['unit_ids']]
    first = chosen[0]
    c.require(all(all(s[k] == first[k] for k in ('set_run_id', 'request_id', 'run_id', 'receipt'))
                  for s in chosen) and first['set_run_id'] != run['set_run_id'], 'reuse_invalid')
    # Caller already holds every source set SH, before journal/records.
    return _reuse_locked(c, root, run, definition, artifacts, request, entries, adapter, chosen, first)


def _reuse_locked(c, root, run, definition, artifacts, request, entries, adapter, chosen, first):
    source, source_def, source_artifacts, _ = _read_run(c, root, first['set_run_id'])
    c.require(source_def['backend'] == definition['backend'], 'reuse_invalid')
    old_request = next((r for r in source_def['requests'] if r['id'] == first['request_id']), None)
    c.require(old_request is not None and old_request['wire_sha256'] == request['wire_sha256'],
              'reuse_invalid')
    row = source['requests'][first['request_id']]
    matches = [a for a in row['attempts'] if a['run_id'] == first['run_id']]
    c.require(len(matches) == 1 and matches[0]['state'] == 'succeeded'
              and matches[0]['receipt'] == first['receipt'], 'reuse_invalid')
    old_units = {u['unit']['id']: u for u in source_def['units']}
    new_units = {u['unit']['id']: u for u in definition['units']}
    c.require(len({s['unit_id'] for s in chosen}) == len(chosen) and
              set(s['unit_id'] for s in chosen) == set(old_request['unit_ids']), 'reuse_invalid')
    for uid, selector in zip(request['unit_ids'], chosen):
        old = old_units[selector['unit_id']]
        new = new_units[uid]
        c.require(old['definition_sha256'] == new['definition_sha256']
                  and old['dependencies'] == new['dependencies']
                  and old['dependencies_sha256'] == new['dependencies_sha256'], 'reuse_invalid')
        if not new['dependencies']['complete']:
            c.require(source_def['snapshot_sha256'] == definition['snapshot_sha256'], 'reuse_invalid')
    # The envelope adds work/purpose/revision beyond the external wire.
    old_assessment = c.strict_json(source_artifacts[old_request['path']])
    new_assessment = c.strict_json(artifacts[request['path']])
    c.require(old_assessment == new_assessment, 'reuse_invalid')
    checked = _checked_attempt(c, root, source, source_def, source_artifacts,
                               first['request_id'], matches[0], entries, adapter)
    c.require(checked['status'] == 'ok', 'reuse_invalid')
    return checked


def _results_locked(c, root, run, definition, artifacts, entries, adapter):
    checked = {}
    for request in definition['requests']:
        rid = request['id']
        row = run['requests'][rid]
        if row['state'] == 'reused':
            checked[rid] = _reuse(c, root, run, definition, artifacts, request, entries, adapter)
        elif row['attempts']:
            checked[rid] = _checked_attempt(c, root, run, definition, artifacts, rid,
                                           row['attempts'][-1], entries, adapter)
            if row['state'] != 'succeeded' or not run['dispatches'][row['attempts'][-1]['dispatch_id']]['terminated']:
                checked[rid].update(status='unavailable', match=row['state'], result=None)
        else:
            checked[rid] = dict(status='unavailable', match='not_run', result=None)
    return checked


def _target_batches(c, todo, artifacts, definition, run_id):
    """Pack complete targets in source order; validate all rows before intent."""
    batches, batch, total = [], [], 0
    for request in todo:
        target = dict(run_id=str(uuid.uuid4()),
                      assessment=c.strict_json(artifacts[request['path']]),
                      membership=membership(c, definition, request['id'], run_id))
        line_bytes = len(c.encoded(target))
        c.require(line_bytes <= c.records.MAX_INTERNAL_BYTES and
                  line_bytes + 1 <= c.MAX_ASSESS_BATCH_BYTES, 'request_too_large')
        if batch and (len(batch) >= min(BATCH_SIZE, c.MAX_ASSESS_BATCH_REQUESTS) or
                      total + line_bytes + 1 > c.MAX_ASSESS_BATCH_BYTES):
            batches.append(batch)
            batch, total = [], 0
        batch.append((request, target))
        total += line_bytes + 1
    if batch:
        batches.append(batch)
    return batches


def assess_set(wrapper, session, set_path, resume_set_run=None, reassess_requests=None,
               backend=None, runner=None):
    c = wrapper.core
    run_id = resume_set_run
    try:
        root, adapter = wrapper.evaluation_session(session, None)
        c.require(backend is None or backend == adapter.NAME, 'target_mismatch')
        definition, artifacts = load(c, set_path)
        c.require(definition['backend'] == adapter.NAME, 'target_mismatch')
        reassess = reassess_requests or []
        _ids(c, reassess, [r['id'] for r in definition['requests']])
        c.require(not reassess or resume_set_run is not None)
        if run_id is None:
            run_id = str(uuid.uuid4())
        with ExitStack() as locks:
            locks.enter_context(execution_lock(c, root))
            if resume_set_run is None:
                run = dict(schema=1, set_run_id=run_id, set_path=str(Path(set_path).absolute()),
                    definition=definition, set_sha256=c.records.digest(c.encoded(definition)),
                    snapshot_sha256=definition['snapshot_sha256'], state='partial',
                    requests={r['id']: dict(state='not_started', attempts=[]) for r in definition['requests']},
                    dispatches={})
                # Check old execution metadata under the session execution
                # lock before publishing any artifact for this in-memory UUID.
                _source_locks(c, root, run, definition, locks, all_runs=True)
                c._create(root / f'set-{run_id}.lock', b'')
                c._sync_dir(root)
                locks.enter_context(set_lock(c, root, run_id, True))
                c._create(root / f'set-{run_id}.json', c.encoded(run))
                c._sync_dir(root)
            else:
                locks.enter_context(set_lock(c, root, run_id, True))
                run, old, _, _ = _read_run(c, root, run_id)
                c.require(old == definition, 'target_mismatch')
                # Never infer termination from PID existence or a released journal.
                c.require(all(d['terminated'] for d in run['dispatches'].values()), 'execution_unconfirmed')
                c.require(run['state'] != 'complete', 'completion_unconfirmed')
                _source_locks(c, root, run, definition, locks, all_runs=True)
            for rid, row in run['requests'].items():
                if rid in reassess:
                    c.require(row['state'] in ('failed', 'unconfirmed', 'dispatched'), 'input_invalid')
                elif row['state'] in ('failed', 'unconfirmed', 'dispatched'):
                    raise ValueError('reassessment_required')
            todo = []
            # Validate every reused/succeeded receipt and the entire remaining
            # budget before the first new dispatch.
            with c.records.snapshot(c, root) as fd:
                config, entries = c.records.ledger_locked(c, root, fd, adapter)
                _validate_history(c, root, run, definition, artifacts, entries, adapter)
                for request in definition['requests']:
                    rid = request['id']
                    row = run['requests'][rid]
                    if row['state'] == 'succeeded':
                        checked = _checked_attempt(c, root, run, definition, artifacts, rid,
                            row['attempts'][-1], entries, adapter)
                        c.require(checked['status'] == 'ok', 'completion_unconfirmed')
                    elif row['state'] == 'reused' or any(uid in definition['reuse_selectors']
                                                        for uid in request['unit_ids']):
                        _reuse(c, root, run, definition, artifacts, request, entries, adapter)
                        row['state'] = 'reused'
                    else:
                        todo.append(request)
                c.require(config['max_calls'] - (len(entries)-1) >= len(todo), 'budget_exhausted')
                if todo:
                    c.require(config['deadline'] - time.time() >= c.timeout_seconds(adapter),
                              'deadline_exceeded')
            _save_run(c, root, run)
            batches = _target_batches(c, todo, artifacts, definition, run_id)
            for packed in batches:
                # Earlier batches can consume budget/time. Recheck the live
                # ledger before publishing the next dispatch intent.
                with c.records.snapshot(c, root) as fd:
                    config, entries = c.records.ledger_locked(c, root, fd, adapter)
                    c.require(config['max_calls'] - (len(entries)-1) >= len(packed),
                              'budget_exhausted')
                    c.require(config['deadline'] - time.time() >= c.timeout_seconds(adapter),
                              'deadline_exceeded')
                batch = [request for request, target in packed]
                did = str(uuid.uuid4())
                dispatch = dict(request_ids=[r['id'] for r in batch], identity=None, terminated=False)
                run['dispatches'][did] = dispatch
                targets = []
                for request, target in packed:
                    rid = request['id']
                    attempt = dict(run_id=target['run_id'], state='dispatched', receipt=None,
                                   dispatch_id=did)
                    run['requests'][rid]['attempts'].append(attempt)
                    run['requests'][rid]['state'] = 'dispatched'
                    targets.append(target)
                _save_run(c, root, run)  # fixed membership/dispatch intent before spawn
                def spawned(identity):
                    dispatch['identity'] = identity
                    _save_run(c, root, run)
                def terminated():
                    dispatch['terminated'] = True
                    try:
                        _save_run(c, root, run)
                    except BaseException:
                        dispatch['terminated'] = False
                        raise
                results = wrapper.assess_batch(root, targets, adapter.NAME, runner=runner,
                                              on_spawn=spawned, on_terminated=terminated)
                # Only the termination callback can authorize post-child progress.
                c.require(dispatch['terminated'], 'execution_unconfirmed')
                for request, result in zip(batch, results):
                    row = run['requests'][request['id']]
                    attempt = row['attempts'][-1]
                    state = ('succeeded' if result['status'] == 'ok' and
                             result['record_state'] == 'complete' and result['receipt'] is not None
                             else 'failed' if result['record_state'] == 'complete' else 'unconfirmed')
                    attempt.update(state=state, receipt=result['receipt'])
                    row['state'] = state
                # Individual notification loss is never repaired by rehashing.
                _save_run(c, root, run)
                if any(run['requests'][r['id']]['state'] != 'succeeded' for r in batch):
                    return dict(status='unavailable', reason='set_incomplete', set_run_id=run_id,
                                record_state='partial', receipt=None)
            run['state'] = 'complete'
            _save_run(c, root, run)
            notification = dict(schema=1, set_run_id=run_id, set_sha256=c.records.digest(c.encoded(run)))
            return dict(status='ok', reason=None, set_run_id=run_id, record_state='complete', receipt=notification)
    except Exception as error:
        return dict(status='unavailable', reason=str(error) if str(error) in {
            'set_busy', 'session_busy', 'backend_changed', 'target_mismatch', 'execution_unconfirmed',
            'completion_unconfirmed', 'reassessment_required', 'reuse_invalid',
            'budget_exhausted', 'deadline_exceeded', 'record_invalid', 'reference_unavailable',
            'input_invalid', 'request_too_large'} else 'persistence_failed',
            set_run_id=run_id, record_state='partial', receipt=None)


def check_set(wrapper, session, set_path, run_id, notification=None, backend=None):
    c = wrapper.core
    answer = dict(status='unavailable', reason=None, set_run_id=run_id,
        execution_complete=False, coverage_complete=False, input_current=False,
        units={}, unresolved_ids={}, usage={'input_tokens': 0, 'output_tokens': 0},
        reused_usage={'input_tokens': 0, 'output_tokens': 0},
        unknown_usage_attempts=0, advisory=True, execution_authorized=False)
    try:
        root, adapter = wrapper.evaluation_session(session, None)
        c.require(backend is None or backend == adapter.NAME, 'target_mismatch')
        definition, artifacts = load(c, set_path)
        with ExitStack() as locks:
            locks.enter_context(set_lock(c, root, run_id))
            run, old, _, raw = _read_run(c, root, run_id)
            c.require(old == definition and definition['backend'] == adapter.NAME, 'target_mismatch')
            _source_locks(c, root, run, definition, locks)
            with c.records.snapshot(c, root) as fd:
                _, entries = c.records.ledger_locked(c, root, fd, adapter)
                _validate_history(c, root, run, definition, artifacts, entries, adapter)
                checked = _results_locked(c, root, run, definition, artifacts, entries, adapter)
                if c.PROOFS:
                    answer['proofs'] = [row['proof'] for row in checked.values() if row['status'] == 'ok']
                indexed = {u['unit']['id']: u for u in definition['units']}
                covered = {cat: set() for cat in CATEGORIES}
                for request in definition['requests']:
                    result = checked[request['id']]
                    if run['requests'][request['id']]['state'] == 'reused' and result['status'] == 'ok':
                        for key in answer['reused_usage']:
                            answer['reused_usage'][key] += result['result']['usage'][key]
                    for uid in request['unit_ids']:
                        unit = indexed[uid]['unit']
                        ok = result['status'] == 'ok'
                        answer['units'][uid] = dict(status=result['status'],
                            match=result['match'], targets=unit['targets'], evidence_ids=unit['evidence_ids'],
                            dependency_ids=unit['dependency_ids'], request_id=request['id'],
                            run_id=result.get('run_id'), record_ref=result.get('record_ref'),
                            receipt=(definition['reuse_selectors'][uid]['receipt'] if
                                     run['requests'][request['id']]['state'] == 'reused' else
                                     run['requests'][request['id']]['attempts'][-1]['receipt'] if
                                     run['requests'][request['id']]['attempts'] else None),
                            source=definition['reuse_selectors'].get(uid) if
                                   run['requests'][request['id']]['state'] == 'reused' else None,
                            answers={q: result['result']['answers'][q] for q in unit['questions']} if ok else {})
                        if ok:
                            cat = KINDS[unit['kind']]
                            covered[cat].update(unit['targets'][cat])
                for row in run['requests'].values():
                    for attempt in row['attempts']:
                        saved = c.records.call_locked(c, root, entries, adapter, attempt['run_id'])
                        usage = saved['result']['usage'] if saved and saved['result'] else None
                        if usage is None:
                            answer['unknown_usage_attempts'] += 1
                        else:
                            for key in answer['usage']:
                                answer['usage'][key] += usage[key]
                answer['unresolved_ids'] = {cat: sorted(set(definition['targets'][cat])-covered[cat])
                                            for cat in CATEGORIES}
                answer['unresolved_ids']['units'] = sorted(uid for uid, v in answer['units'].items()
                                                           if v['status'] != 'ok')
                answer['input_current'] = True
                answer['coverage_complete'] = not any(answer['unresolved_ids'].values())
                complete = (run['state'] == 'complete' and answer['coverage_complete'] and
                            all(d['terminated'] for d in run['dispatches'].values()))
                if notification is not None:
                    _object(c, notification, ('schema', 'set_run_id', 'set_sha256'))
                    c.require(type(notification['schema']) is int and notification['schema'] == 1
                              and notification['set_run_id'] == run_id
                              and notification['set_sha256'] == c.records.digest(raw), 'record_invalid')
                answer['execution_complete'] = complete and notification is not None
                answer['status'] = 'ok' if answer['execution_complete'] else 'unavailable'
                answer['reason'] = None if answer['execution_complete'] else (
                    'completion_unconfirmed' if complete else 'execution_unconfirmed' if
                    any(not d['terminated'] for d in run['dispatches'].values()) else 'set_incomplete')
                return answer
    except FileNotFoundError:
        answer['reason'] = 'reference_unavailable'
        return answer
    except Exception as error:
        answer['reason'] = str(error) if str(error) in {
            'set_busy', 'session_busy', 'backend_changed', 'target_mismatch', 'reuse_invalid', 'input_invalid',
            'record_invalid', 'reference_unavailable'} else 'record_invalid'
        return answer
