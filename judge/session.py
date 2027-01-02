"""Session operations shared by the CLI and embedded callers."""
import os
import time
import uuid

from . import backends, core, gate, records, sets
from .core import MAX_CALLS, DEADLINE_SECONDS


def create_invocation(root, evidence, record):
    with records.lock(core, root / 'records.lock', True):
        core._create(evidence, core.encoded(record))
        core._sync_dir(root)


def session_path(value):
    return core.private_dir(value)


def evaluation_session(path, backend, *, core):
    adapter = core.backends.resolve_by_name(backend) if backend is not None else None
    root = session_path(path)
    stored = records.session_backend(core, root)
    return root, adapter if adapter is not None else stored


def read_private(path, mode=0o600, limit=1048576):
    return records.read_private(core, path, mode, limit)


def read_input(value, role, root=None, limit=records.MAX_RECORD_BYTES):
    core.require(role in ('assessment', 'receipt', 'policy'))
    target = 'input=' + role
    with core.diagnostic(target, 'path'):
        path = core._path(value, target)
        if root is None:
            root = path.parent
        core.require(root in path.parents)
        for parent in path.parents:
            core.private_dir(parent, target=target)
            if parent == root:
                break
    return records.read_private(core, path, target=target, limit=limit)


def ledger(root, adapter=None, *, core):
    with records.lock(core, root / 'journal.jsonl') as fd:
        with records.lock(core, root / 'records.lock'):
            return records.ledger_locked(core, root, fd, adapter)


def begin_assessment(root, raw, adapter, run_id=None, member=None, *, core):
    """Validate the target and persist its run ID before dispatch."""
    with core.diagnostic('input=assessment', 'assessment'):
        assessment, wire = records.envelope(core, raw, adapter)
    run_id = run_id if run_id is not None else str(uuid.uuid4())
    records.binding(core, assessment, wire, adapter, run_id, member)
    path = root / f'invocation-{run_id}.json'
    record = dict(schema=1, run_id=run_id, start_epoch=time.time(), status='started')
    create_invocation(root, path, record)
    target = dict(run_id=run_id, assessment=assessment)
    if member is not None:
        target['membership'] = member
    return path, record, target, wire


def finish_assessment(root, started, result, elapsed, adapter, *, core):
    """Validate saved evidence and publish a receipt after dispatch ends."""
    path, record, target, wire = started
    run_id = target['run_id']
    try:
        with records.snapshot(core, root, True) as fd:
            _, entries = records.ledger_locked(core, root, fd, adapter)
            notification = records.finalize_locked(core, root, path, record, result,
                elapsed, adapter, run_id, target['assessment'], wire, entries,
                target.get('membership'))
        return dict(result, run_id=run_id, record_state='complete', receipt=notification)
    except Exception as error:
        reason = core._reason(error, 'persistence_failed')
        return dict(core._result(reason=reason, model=adapter.MODEL),
                    run_id=run_id, record_state='incomplete', receipt=None)


def check(path, run_id, raw, notification=None, backend=None, member=None, *, core):
    """Read-only check. Use the session's identity when backend is omitted."""
    answer = dict(status='unavailable', match='unavailable', reason=None, run_id=run_id,
                  target_matched=False, record_ref=None, result=None,
                  advisory=True, execution_authorized=False)
    inspecting = False
    try:
        adapter = core.backends.resolve_by_name(backend) if backend is not None else None
        records.canonical_uuid(core, run_id)
        if adapter is not None:
            with core.diagnostic('input=assessment', 'assessment'):
                assessment, wire = records.envelope(core, raw, adapter)
            if member is not None:
                records.membership(core, member, wire['questions'])
        if notification is not None:
            with core.diagnostic('input=receipt', 'receipt'):
                records.receipt(core, notification, run_id)
        inspecting = True
        root = session_path(path)
        with records.snapshot(core, root) as fd:
            config, entries = records.ledger_locked(core, root, fd)
            stored_adapter = records.configured_backend(core, config)
            if adapter is None:
                with core.diagnostic('input=assessment', 'assessment'):
                    assessment, wire = records.envelope(core, raw, stored_adapter)
                if member is not None:
                    records.membership(core, member, wire['questions'])
            return records.check_locked(core, root, entries, stored_adapter, assessment,
                                        wire, run_id, notification, member, expected_adapter=adapter)
    except FileNotFoundError:
        answer.update(match='reference_unavailable', reason='reference_unavailable')
    except Exception as error:
        reason = core._reason(error, 'record_invalid' if inspecting else 'input_invalid')
        if reason in ('session_busy', 'backend_changed'):
            answer.update(reason=reason)
        elif inspecting:
            answer.update(match='record_invalid', reason='record_invalid')
        else:
            answer.update(reason=reason)
    return answer


def status(path, *, core):
    root = session_path(path)
    config, entries = ledger(root, core=core)
    calls = []
    for n in range(1, len(entries)):
        path = root / f'call-{n:06d}.result.json'
        if os.path.lexists(path):
            calls.append(core.strict_json(read_private(path)))
    invocations, pending = [], 0
    for path, kind, _, _ in records.session_records(root):
        if kind == 'invocation':
            invocations.append(core.strict_json(read_private(path)))
        elif kind == 'pending':
            pending += 1
    usage = [x['usage'] for x in calls if x.get('usage') is not None]
    reserved = len(entries) - 1
    return dict(status='ok', session=str(root), reserved=reserved, max_calls=config['max_calls'],
                deadline=config['deadline'], successes=sum(x.get('status') == 'ok' for x in calls),
                unknown_usage_calls=reserved-len(usage),
                usage={k: sum(x[k] for x in usage) for k in ('input_tokens', 'output_tokens')},
                pending_records=pending,
                invocations=len(invocations), incomplete_invocations=sum(x['status'] != 'finished' for x in invocations),
                invocation_failures=sum(x.get('result', {}).get('status') == 'unavailable' for x in invocations))


class EmbeddedCore:
    """Supply the same operations as core with a private backend and limits."""
    MAX_ASSESS_BATCH_REQUESTS = 1
    PROOFS = True

    def __init__(self, backend, set_root):
        self.backends = backends.Registry({backend.NAME: backend})
        self.backends.validate()
        self.DEFAULT_BACKEND = backend.NAME
        self.DEFAULT_MODEL = backend.MODEL
        self.SET_ROOT = set_root

    def __getattr__(self, name):
        return getattr(core, name)

    def validate_request(self, request, backend=None):
        return core.validate_request(request, self.DEFAULT_BACKEND if backend is None else backend,
                                     registry=self.backends)


class Session:
    """One private store, one registered backend and a synchronous sender."""
    def __init__(self, root, backend, send, *, set_directory='sets'):
        core.require(callable(send))
        core.require(set_directory not in ('', '.', '..') and '/' not in set_directory)
        self.root = core.private_dir(root, True, 'directory=private_root')
        self.core = EmbeddedCore(backend, self.root / set_directory)
        self.send = send

    def start(self):
        core.private_dir(self.root, target='directory=private_root')
        return core.init_session(self.root / str(uuid.uuid4()), MAX_CALLS,
                                 time.time() + DEADLINE_SECONDS, self.core.DEFAULT_BACKEND, c=self.core)

    def session_path(self, path):
        core.private_dir(self.root, target='directory=private_root')
        path = session_path(path)
        with core.diagnostic('directory=session', 'path'):
            core.require(path.parent == self.root, 'session_invalid')
            records.canonical_uuid(core, path.name)
        return path

    def read_input(self, path, role):
        return read_input(path, role, self.root)

    def evaluation_session(self, path, backend):
        root = self.session_path(path)
        adapter = records.session_backend(self.core, root)
        core.require(backend is None or backend == adapter.NAME, 'target_mismatch')
        return root, adapter

    def status(self, path):
        return status(self.session_path(path), core=self.core)

    def _send(self, session, binding, wire, attempt):
        attempt['api_calls'] = 1
        return self.send(session, binding, wire)

    @core.assessment_diagnostics()
    def assess(self, path, raw, run_id=None, member=None):
        root, adapter = self.evaluation_session(path, None)
        started = begin_assessment(root, raw, adapter, run_id, member, core=self.core)
        begin = time.monotonic()
        target = started[2]
        result = core.ask(self.core, root, target['assessment']['request'], backend=adapter.NAME,
                          target=target, send=self._send)
        return finish_assessment(root, started, result, time.monotonic()-begin, adapter, core=self.core)

    def assess_batch(self, root, targets, backend, *, runner, on_spawn, on_terminated):
        target, = targets
        result = self.assess(root, target['assessment'], target['run_id'], target['membership'])
        on_terminated()
        return [result]

    def check(self, path, run_id, raw, notification=None, member=None):
        return check(self.session_path(path), run_id, raw, notification, member=member, core=self.core)

    def gate(self, path, run_id, raw, notification, policy):
        raw = core.duplicate(raw)
        checked = self.check(path, run_id, raw, notification)
        return gate.from_check(checked, raw, policy)

    def build_set(self, snapshot, units, output_dir):
        return sets.build(self.core, snapshot, units, output_dir)

    def assess_set(self, path, manifest, resume_set_run=None, reassess_requests=None):
        return sets.assess_set(self, path, manifest, resume_set_run, reassess_requests)

    def check_set(self, path, manifest, run_id, notification=None):
        return sets.check_set(self, path, manifest, run_id, notification)
