"""Ask typed questions and verify saved answers. Run `judge guide` for usage."""
import argparse
from functools import partial
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from . import gate, records, session, sets, worker
from .session import MAX_CALLS, DEADLINE_SECONDS, create_invocation, read_private, session_path
from .worker import core

begin_assessment = partial(session.begin_assessment, core=core)
check = partial(session.check, core=core)
evaluation_session = partial(session.evaluation_session, core=core)
finish_assessment = partial(session.finish_assessment, core=core)
ledger = partial(session.ledger, core=core)
status = partial(session.status, core=core)

_PopenBase = subprocess.Popen
BASE = Path(__file__).resolve().parent.parent

CHILD_TIMEOUT_SECONDS = 60
CHILD_EXIT_SECONDS = 5
MAX_RESULT_LINE_BYTES = 16 * core.MAX_RESPONSE_BYTES


def core_command(root, adapter, operation):
    return [sys.executable, '-I', '-B', worker.__file__, '--checked', operation,
            '--session', str(root), '--backend', adapter.NAME]


def _child_identity(pid):
    # Start ticks bind the saved PID to this incarnation. No old-PID recovery
    # is attempted; ticks are diagnostic only and unavailable on Darwin.
    def ticks(value):
        if sys.platform == 'darwin':
            return None
        text = Path(f'/proc/{value}/stat').read_text()
        return int(text.rsplit(')', 1)[1].split()[19])
    owner = os.getpid()
    return dict(pid=pid, process_group=pid, process_start_ticks=ticks(pid),
                owner_pid=owner, owner_start_ticks=ticks(owner))


def run_child(command, raw, on_result=None, count=None, env=None,
              on_spawn=None, on_terminated=None, on_not_spawned=None):
    """Drain all pipes concurrently; batch callbacks run in the parent thread."""
    interrupted = None

    def interrupt(signum, frame):
        nonlocal interrupted
        interrupted = signum

    def check_interrupt():
        if interrupted:
            raise SystemExit(128 + interrupted)

    handlers = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            handlers[sig] = signal.signal(sig, interrupt)
    try:
        result = _run_child(command, raw, on_result, count, env, on_spawn,
                            on_terminated, on_not_spawned, check_interrupt)
    finally:
        for sig, previous in handlers.items():
            signal.signal(sig, previous)
        check_interrupt()
    return result


def _run_child(command, raw, on_result, count, env, on_spawn, on_terminated,
               on_not_spawned, check_interrupt):
    stop = threading.Event()
    errors = []

    def write_requests():
        try:
            fd = proc.stdin.fileno()
            os.set_blocking(fd, False)
            view = memoryview(raw)
            while view and not stop.is_set():
                if select.select([], [fd], [], 0.1)[1]:
                    try:
                        written = os.write(fd, view[:65536])
                        view = view[written:]
                    except BlockingIOError:
                        continue
        except BrokenPipeError:
            pass
        except OSError:
            errors.append('stdin')
        finally:
            proc.stdin.close()

    threads = []
    output = bytearray()
    pending = b''
    received = 0
    deadline = time.monotonic() + CHILD_TIMEOUT_SECONDS
    proc = None
    spawn_failed = False
    native_constructor = False
    try:
        try:
            factory = subprocess.Popen
            native_constructor = isinstance(factory, type) and issubclass(factory, _PopenBase)
            options = dict(stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, start_new_session=True, env=env)
            if native_constructor:
                # Retain ownership before __init__: a constructor exception
                # can occur after fork, before Popen returns to the caller.
                proc = object.__new__(factory)
                # The worker inherits the mask and unblocks only after installing
                # its handler. An early stop therefore waits for that handler.
                if worker.__file__ in command:
                    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
                    try:
                        factory.__init__(proc, command, **options)
                    finally:
                        signal.pthread_sigmask(signal.SIG_SETMASK, previous)
                else:
                    factory.__init__(proc, command, **options)
            else:
                # Callable instrumentation remains a private fixture seam.
                # Its exception cannot prove whether a child was created.
                proc = factory(command, **options)
        except Exception:
            spawn_failed = True
            raise
        # The durable identity callback must finish before any stdin is sent.
        # Callback and thread setup failures still enter group cleanup below.
        if on_spawn is not None:
            on_spawn(_child_identity(proc.pid))
        check_interrupt()
        thread = threading.Thread(target=write_requests, name='judge-stdin')
        threads.append(thread)
        thread.start()
        fd = proc.stdout.fileno()
        while True:
            remaining = deadline - time.monotonic()
            check_interrupt()
            if remaining <= 0:
                raise TimeoutError()
            if not select.select([fd], [], [], min(remaining, 0.1))[0]:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                if on_result is not None and pending:
                    raise ValueError('worker_unavailable')
                break
            if on_result is None:
                output.extend(chunk)
                continue
            pending += chunk
            while b'\n' in pending:
                line, pending = pending.split(b'\n', 1)
                if received >= count or len(line) > MAX_RESULT_LINE_BYTES:
                    raise ValueError('worker_unavailable')
                result = core.strict_json(line)
                core.require(isinstance(result, dict) and
                             result.get('status') in ('ok', 'unavailable'))
                on_result(result)
                received += 1
                deadline = time.monotonic() + (
                    CHILD_EXIT_SECONDS if received == count else CHILD_TIMEOUT_SECONDS)
            if len(pending) > MAX_RESULT_LINE_BYTES:
                raise ValueError('worker_unavailable')
        while not worker._exited(proc.pid):
            check_interrupt()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError()
            select.select([], [], [], min(0.01, remaining))
    finally:
        # Always terminate the group before wait/poll can release the leader's
        # PID. This also removes descendants of an already exited leader.
        if proc is None:
            # An opaque factory supplied no owned instance. Absence is not
            # proof of non-creation, even for an ordinary exception.
            pass
        elif native_constructor and getattr(proc, '_child_created', None) is False and \
                getattr(proc, 'pid', None) is None:
            _close_constructor_pipes(proc)
            if spawn_failed and on_not_spawned is not None:
                on_not_spawned()
        elif spawn_failed and getattr(proc, 'returncode', None) is not None:
            # Popen may already have reaped an exec-failure leader. Never
            # reuse its released PID for killpg or infer group termination.
            _close_constructor_pipes(proc)
        else:
            _stop_child(proc, stop, threads, errors, on_terminated)
    return proc.returncode, bytes(output)


def _close_constructor_pipes(proc):
    for name in ('stdin', 'stdout', 'stderr'):
        stream = getattr(proc, name, None)
        if stream is not None:
            stream.close()


def _stop_child(proc, stop, threads, errors, on_terminated):
    stop.set()
    writer_started = any(thread.ident is not None for thread in threads)
    forced = False
    try:
        if not writer_started and proc.stdin is not None:
            proc.stdin.close()
        if not worker._exited(proc.pid):
            try:
                os.kill(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + CHILD_EXIT_SECONDS
            while not worker._exited(proc.pid):
                if time.monotonic() >= deadline:
                    forced = True
                    break
                time.sleep(0.01)
        worker._kill_and_reap(proc, CHILD_EXIT_SECONDS)
    finally:
        proc.stdout.close()
        # Workers close their own pipe; close unused pipes on setup failure.
        for thread in threads:
            if thread.ident is not None:
                thread.join(CHILD_EXIT_SECONDS)
        if not any(thread.is_alive() for thread in threads):
            if proc.stdin is not None:
                proc.stdin.close()
    if any(thread.is_alive() for thread in threads) or errors:
        raise RuntimeError('worker_unavailable')
    # Before the writer starts, no request could have reached an adapter.
    if forced or (writer_started and proc.returncode not in (0, 2, worker.STOPPED)):
        raise RuntimeError('worker_unavailable')
    if on_terminated is not None:
        on_terminated()


def validate_request(raw, adapter):
    core.require(len(raw) <= core.MAX_REQUEST_BYTES, 'request_too_large')
    try:
        request = core.strict_json(raw)
        core.validate_criteria(request)
        wire = adapter.build_wire(request)
        core.require(len(core.encoded(wire)) <= core.MAX_REQUEST_BYTES,
                     'request_too_large')
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ValueError(core._reason(error, 'input_invalid')) from None


def finish_invocation(root, evidence, record, result, elapsed, *,
                      request=None, minimum_call=None, diagnostic=None):
    record.update(status='finished', elapsed_seconds=elapsed, result=result)
    with records.snapshot(core, root, True) as fd:
        # Match reported calls against their saved results.
        if 'call' in result:
            configuration, entries = records.ledger_locked(core, root, fd)
            adapter = records.configured_backend(core, configuration)
            call = result['call']
            core.require(type(call) is int and type(minimum_call) is int and
                         minimum_call <= call < len(entries) and
                         'run_id' not in entries[call], 'session_invalid')
            wire = core.strict_json(read_private(root / f'call-{call:06d}.request.json'))
            expected = core.validate_request(core.strict_json(request), adapter.NAME)
            core.require(core.encoded(wire) == core.encoded(expected), 'session_invalid')
            # Retain the call only after locating a new ordinary reservation
            # for this request. A child-supplied number alone is not evidence.
            if diagnostic is not None:
                diagnostic['call'] = call
            try:
                saved = core.strict_json(read_private(root / f'call-{call:06d}.result.json'))
            except FileNotFoundError:
                # A normal core result-save failure still reports its attempt
                # and elapsed time. Validate those fields before retaining them;
                # missing durable answers never become success or known usage.
                records.validate_result(core, result, wire, adapter, call)
                if diagnostic is not None:
                    diagnostic.update(api_calls=result['api_calls'],
                                      elapsed_seconds=result['elapsed_seconds'])
                raise
            records.validate_result(core, saved, wire, adapter, call)
            core.require(core.encoded(saved) == core.encoded(result), 'session_invalid')
            if diagnostic is not None:
                diagnostic.update(api_calls=saved['api_calls'],
                                  elapsed_seconds=saved['elapsed_seconds'])
        records.atomic_write(core, root, evidence, core.encoded(record))


def finalize_ordinary(root, evidence, record, result, elapsed, *,
                      request=None, minimum_call=None, adapter=None):
    diagnostic = {}
    try:
        finish_invocation(root, evidence, record, result, elapsed,
                          request=request, minimum_call=minimum_call, diagnostic=diagnostic)
        return result
    except Exception as error:
        failed = core._result(reason=core._reason(error, 'persistence_failed'),
                              model=adapter.MODEL if adapter is not None else None)
        failed.update(diagnostic)
        return failed


class StartStageError(Exception):
    """A `start` failure whose stage is public as a fixed vocabulary word."""

    STAGES = frozenset(('backend_unavailable', 'state_dir_unavailable'))

    def __init__(self, stage):
        assert stage in self.STAGES
        super().__init__(stage)
        self.stage = stage


def start(backend):
    try:
        adapter = core.backends.resolve_by_name(backend)
    except Exception as error:
        # Reasons core already maps (e.g. input_invalid for an unknown name) stay.
        if core._reason(error, None) is not None:
            raise
        raise StartStageError('backend_unavailable') from None
    try:
        parent = Path(tempfile.mkdtemp(prefix='judge-task-', dir=os.path.realpath(tempfile.gettempdir())))
    except OSError:
        raise StartStageError('state_dir_unavailable') from None
    return core.init_session(parent / 'session', MAX_CALLS,
                             time.time() + DEADLINE_SECONDS, adapter.NAME)


def auth_check(path=None, backend=None):
    if path is not None:
        config, _ = ledger(session_path(path))
        backend = config['backend']
    key = core.backends.resolve_by_name(backend).KEY_ENV
    auth = 'not_required' if key is None else ('present' if os.environ.get(key) else 'missing')
    return dict(status='ok', auth=auth)


def preflight(root, adapter):
    # Child stderr stays private. Report local evidence failures here too.
    config, entries = ledger(root, adapter)
    core.check_directory(root)
    core.available_paths(root, len(entries))
    return config, entries


def ask(path, raw, backend=None, runner=None):
    root, adapter = evaluation_session(path, backend)
    evidence = root / ('invocation-' + uuid.uuid4().hex + '.json')
    record = dict(start_epoch=time.time(), status='started')
    create_invocation(root, evidence, record)
    begin = time.monotonic()
    command = core_command(root, adapter, 'ask')
    minimum_call = None
    try:
        validate_request(raw, adapter)
        config, entries = preflight(root, adapter)
        minimum_call = len(entries)
        core.require(len(entries)-1 < config['max_calls'], 'budget_exhausted')
        core.require(config['deadline']-time.time() >= core.timeout_seconds(adapter), 'deadline_exceeded')
        if runner is not None:
            code, output = runner(command, raw)
        else:
            code, output = run_child(command, raw, env=core.backends.worker_environment(adapter))
        result = core.strict_json(output)
        core.require(isinstance(result, dict) and result.get('status') in ('ok', 'unavailable'))
        core.require(code == (0 if result['status'] == 'ok' else 2))
    except Exception as error:
        result = core._result(reason=core._reason(error, 'worker_unavailable'),
                              model=adapter.MODEL)
    # Atomic replacement: an interrupted invocation remains visibly incomplete.
    return finalize_ordinary(root, evidence, record, result, time.monotonic() - begin,
                             request=raw, minimum_call=minimum_call, adapter=adapter)


def ask_batch(path, raw, backend=None):
    reason, lines = core.split_batch(raw)
    if reason and backend is not None:
        adapter = core.backends.resolve_by_name(backend)
        return [core._result(reason=reason, model=adapter.MODEL)]
    root, adapter = evaluation_session(path, backend)
    if reason:
        return [core._result(reason=reason, model=adapter.MODEL)]
    invocations, results, valid = [], [None] * len(lines), []
    for n, (line, reason) in enumerate(lines):
        evidence = root / ('invocation-' + uuid.uuid4().hex + '.json')
        record = dict(start_epoch=time.time(), status='started')
        create_invocation(root, evidence, record)
        invocations.append((evidence, record))
        begin = time.monotonic()
        try:
            if reason:
                raise ValueError(reason)
            validate_request(line, adapter)
            valid.append(n)
        except Exception as error:
            result = core._result(reason=core._reason(error, 'input_invalid'),
                                  model=adapter.MODEL)
            results[n] = finalize_ordinary(root, evidence, record, result, time.monotonic()-begin,
                                           adapter=adapter)
    if not valid:
        return results
    previous = time.monotonic()
    received = 0
    elapsed = {}
    child_terminated = False
    operation_started = False
    minimum_call = None

    def accept(result):
        nonlocal previous, received
        now = time.monotonic()
        n = valid[received]
        # The child may already hold journal EX for its next row. Only retain
        # bounded data here; no parent writer competes with that next row.
        results[n] = result
        elapsed[n] = now-previous
        previous = now
        received += 1

    def confirm_termination():
        nonlocal child_terminated
        child_terminated = True

    failure = 'worker_unavailable'
    try:
        config, entries = preflight(root, adapter)
        minimum_call = len(entries)
        core.require(len(entries)-1 < config['max_calls'], 'budget_exhausted')
        core.require(config['deadline']-time.time() >= core.timeout_seconds(adapter), 'deadline_exceeded')
        previous = time.monotonic()
        operation_started = True
        run_child(core_command(root, adapter, 'ask-batch'),
                  b'\n'.join(lines[n][0] for n in valid) + b'\n',
                  on_result=accept, count=len(valid), env=core.backends.worker_environment(adapter),
                  on_terminated=confirm_termination, on_not_spawned=confirm_termination)
    except Exception as error:
        # A malformed child JSON is a tool failure, not invalid caller input.
        failure = core._reason(error, 'worker_unavailable')
        if failure == 'input_invalid':
            failure = 'worker_unavailable'
    if operation_started and not child_terminated:
        for n in valid:
            results[n] = core._result(reason='worker_unavailable', model=adapter.MODEL)
        return results
    for n in valid[:received]:
        results[n] = finalize_ordinary(root, *invocations[n], results[n], elapsed[n],
                                      request=lines[n][0], minimum_call=minimum_call, adapter=adapter)
        if 'call' in results[n]:
            minimum_call = results[n]['call'] + 1
    for n in valid[received:]:
        result = core._result(reason=failure, model=adapter.MODEL)
        results[n] = finalize_ordinary(root, *invocations[n], result, time.monotonic()-previous,
                                      adapter=adapter)
        previous = time.monotonic()
    return results


@core.assessment_diagnostics()
def assess(path, raw, backend=None, runner=None):
    started = None
    adapter = None
    try:
        root, adapter = evaluation_session(path, backend)
        started = begin_assessment(root, raw, adapter)
        begin = time.monotonic()
        try:
            config, entries = preflight(root, adapter)
            core.require(len(entries)-1 < config['max_calls'], 'budget_exhausted')
            core.require(config['deadline']-time.time() >= core.timeout_seconds(adapter), 'deadline_exceeded')
            command = core_command(root, adapter, 'assess')
            incoming = core.encoded(started[2])
            if runner is not None:
                code, output = runner(command, incoming)
            else:
                code, output = run_child(command, incoming, env=core.backends.worker_environment(adapter))
            result = core.strict_json(output)
            core.require(isinstance(result, dict) and result.get('status') in ('ok', 'unavailable'))
            core.require(code == (0 if result['status'] == 'ok' else 2))
        except Exception as error:
            result = core._result(reason=core._reason(error, 'worker_unavailable'),
                                  model=adapter.MODEL)
        return finish_assessment(root, started, result, time.monotonic()-begin, adapter)
    except Exception as error:
        return core._result(reason=core._reason(error, 'input_invalid'),
                            model=adapter.MODEL if adapter else None,
                            record_state='incomplete', receipt=None)


def assess_batch(path, targets, backend=None, runner=None,
                 on_spawn=None, on_terminated=None):
    """Dispatch fixed targets in one child and finalize after it exits.

    runner uses run_child's signature. It must confirm cleanup through
    on_terminated after stopping and reaping, even when it then raises.
    """
    root, adapter = evaluation_session(path, backend)
    # Validate the entire batch before writing a started record.
    identities = set()
    incoming_lines = []
    try:
        core.require(isinstance(targets, list) and 1 <= len(targets) <= core.MAX_ASSESS_BATCH_REQUESTS)
        for target in targets:
            core.require(isinstance(target, dict) and set(target) in
                         ({'run_id', 'assessment'}, {'run_id', 'assessment', 'membership'}))
            assessment, wire = records.envelope(core, target['assessment'], adapter)
            records.binding(core, assessment, wire, adapter, target['run_id'], target.get('membership'))
            core.require(target['run_id'] not in identities)
            identities.add(target['run_id'])
            line = core.encoded(target)
            core.require(len(line) <= records.MAX_INTERNAL_BYTES, 'request_too_large')
            incoming_lines.append(line)
        incoming = b'\n'.join(incoming_lines)+b'\n'
        core.require(len(incoming) <= core.MAX_ASSESS_BATCH_BYTES, 'request_too_large')
    except Exception:
        # No invocation or runner has been entered in this live call.
        if on_terminated is not None:
            on_terminated()
        raise
    starts = [None] * len(targets)
    received, durations = [], []
    operation_started = False
    child_terminated = False
    previous = time.monotonic()
    def accept(result):
        nonlocal previous
        core.require(len(received) < len(starts))
        now = time.monotonic()
        received.append(result)
        durations.append(now-previous)
        previous = now
    def confirm_termination():
        nonlocal child_terminated
        # Actual cleanup and the set's durable termination notification are
        # distinct. A set-save failure does not undo a completed stop/reap.
        child_terminated = True
        if on_terminated is not None:
            on_terminated()
    failure = 'worker_unavailable'
    try:
        for n, target in enumerate(targets):
            starts[n] = begin_assessment(root, target['assessment'], adapter, target['run_id'],
                                          target.get('membership'))
        config, entries = preflight(root, adapter)
        core.require(config['max_calls']-(len(entries)-1) >= len(starts), 'budget_exhausted')
        core.require(config['deadline']-time.time() >= core.timeout_seconds(adapter), 'deadline_exceeded')
        operation = run_child if runner is None else runner
        hooks = {}
        if on_spawn is not None:
            hooks['on_spawn'] = on_spawn
        hooks['on_terminated'] = confirm_termination
        if runner is None:
            # Only the live production runner can prove Popen returned no
            # child. A fake runner omitting callbacks remains unconfirmed.
            hooks['on_not_spawned'] = confirm_termination
        command = core_command(root, adapter, 'assess-batch')
        environment = core.backends.worker_environment(adapter)
        operation_started = True
        operation(command, incoming,
                  on_result=accept, count=len(starts), env=environment, **hooks)
    except Exception as error:
        failure = core._reason(error, 'worker_unavailable')
    if not operation_started:
        # This live caller never entered a runner. Preserve that positive
        # proof before finalizing any already-created unreserved failures.
        try:
            confirm_termination()
        except Exception as error:
            failure = core._reason(error, 'persistence_failed')
    if operation_started and not child_terminated:
        # Even valid buffered stdout is not publishable while child cleanup
        # remains unconfirmed. Keep the durable invocation visibly started.
        return [dict(core._result(reason='execution_unconfirmed', model=adapter.MODEL),
                     run_id=start[2]['run_id'], record_state='incomplete', receipt=None)
                for start in starts]
    results = []
    for n, start in enumerate(starts):
        if start is None:
            results.append(dict(core._result(reason=failure, model=adapter.MODEL),
                                run_id=targets[n]['run_id'], record_state='incomplete', receipt=None))
            continue
        received_row = n < len(received)
        result = received[n] if received_row else core._result(reason=failure, model=adapter.MODEL)
        duration = durations[n] if received_row else time.monotonic()-previous
        results.append(finish_assessment(root, start, result, duration, adapter))
    return results


def read_requests(filename, limit, role='request'):
    if not filename:
        return sys.stdin.buffer.read(limit + 1)
    target = 'input=' + role
    with core.diagnostic(target, 'read'):
        path = Path(filename).absolute()
        with core.diagnostic(target, 'symlink'):
            core.require(not any(p.is_symlink() for p in (path, *path.parents)))
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            with core.diagnostic(target, 'regular'):
                core.require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode))
            return stream.read(limit + 1)


def receipt(filename):
    if filename:
        raw = read_requests(filename, 1024, 'receipt')
        with core.diagnostic('input=receipt', 'receipt'):
            core.require(len(raw) <= 1024)
            return core.strict_json(raw)


def _write_gate(result):
    try:
        line = core.encoded(result).decode() + '\n'
        if sys.stdout.write(line) != len(line):
            return 2
        sys.stdout.flush()
        return {'pass': 0, 'fail': 1, 'undetermined': 3, None: 2}[result['verdict']]
    except (KeyboardInterrupt, Exception):
        # A second flush at interpreter shutdown could replace exit code 2.
        if sys.stdout is sys.__stdout__ and sys.stdout is not None:
            try:
                with open(os.devnull, 'w') as sink:
                    os.dup2(sink.fileno(), sys.stdout.fileno())
            except (OSError, ValueError):
                pass
        return 2


def main(argv=None):
    args = argparse.Namespace(command=None)
    if worker.unsupported():
        return 2
    try:
        parser = worker.Parser(description=__doc__)
        parser.add_argument('--config', metavar='FILE', help='backend JSON file')
        commands = parser.add_subparsers(dest='command', required=True, parser_class=worker.Parser)
        for name, purpose in (
            ('start', f'create a session for {MAX_CALLS} calls over {DEADLINE_SECONDS // 3600} hours'),
            ('auth-check', 'report authentication requirements without contacting the backend'),
            ('guide', 'print the usage guide'),
            ('ask', 'send one JSON request'),
            ('ask-batch', 'send one request per JSON line'),
            ('status', 'show reservations, usage and deadline'),
            ('assess', 'save an assessment and return a run_id and receipt'),
            ('check', 'verify a saved assessment against its input and receipt'),
            ('gate', 'apply a policy to a single assessment verified with a receipt'),
            ('build-set', 'prepare a set without contacting the backend'),
            ('assess-set', 'evaluate a set or resume an incomplete run'),
            ('check-set', 'verify a completed set and its coverage'),
        ):
            sub = commands.add_parser(name, help=purpose, description=purpose,
                epilog=('Exit codes are 0 for pass, 1 for fail, 3 for undetermined and 2 for errors.'
                        if name == 'gate' else
                        'Exit codes are 0 for success and 2 for unavailable or invalid input.'))
            if name == 'guide':
                continue
            sub.add_argument('--config', metavar='FILE', default=argparse.SUPPRESS,
                             help='backend JSON file (default JUDGE_CONFIG or XDG config)')
            if name in ('start', 'build-set', 'auth-check'):
                selection = sub.add_mutually_exclusive_group() if name != 'start' else sub
                selection.add_argument('--backend', help='backend name (default JUDGE_BACKEND or the only backend)')
                if name != 'start':
                    selection.add_argument('--session', help='use the backend stored in this session')
            else:
                sub.add_argument('--session', required=True, help='absolute session directory')
                if name != 'status':
                    sub.add_argument('--backend', help='must match the session if supplied')
            if name in ('ask', 'ask-batch'):
                sub.add_argument('--request' if name == 'ask' else '--requests',
                                 help='input file (default stdin)')
            if name in ('assess', 'check', 'gate'):
                sub.add_argument('--assessment', required=True,
                    help='JSON file with schema, work_id, purpose, revision and request')
            if name == 'build-set':
                sub.add_argument('--snapshot', required=True, help='evidence and targets JSON')
                sub.add_argument('--units', required=True, help='questions and coverage JSON')
                sub.add_argument('--output-dir', required=True, help='new directory outside the session')
            if name in ('assess-set', 'check-set'):
                sub.add_argument('--set', required=True, help='absolute path to set.json')
            if name == 'assess-set':
                sub.add_argument('--resume-set-run', help='incomplete set run UUID')
                sub.add_argument('--reassess-request', action='append', default=[],
                                 help='request ID to retry (repeatable)')
            if name in ('check', 'gate', 'check-set'):
                sub.add_argument('--run-id' if name != 'check-set' else '--set-run-id', required=True)
                sub.add_argument('--receipt', required=name == 'gate',
                                 help='receipt JSON file required to confirm success')
            if name == 'gate':
                sub.add_argument('--policy', required=True, metavar='FILE', help='JSON rules for all questions')
        parser.parse_args(argv, namespace=args)
        if args.command == 'guide':
            print((BASE / 'docs/usage.md').read_text())
            return 0
        core.backends.load(args.config)
        if args.command in ('start', 'build-set', 'auth-check') and getattr(args, 'session', None) is None:
            names = list(core.backends.REGISTRY)
            if args.backend is None:
                args.backend = os.environ.get('JUDGE_BACKEND')
            if args.backend is None and len(names) == 1:
                args.backend = names[0]
            if args.backend not in names:
                print(f"judge: select a backend with --backend or JUDGE_BACKEND ({', '.join(names)})",
                      file=sys.stderr)
                raise ValueError('input_invalid')
        if args.command == 'start':
            result = start(args.backend)
        elif args.command == 'auth-check':
            result = auth_check(args.session, args.backend)
        elif args.command in ('build-set', 'assess-set', 'check-set'):
            try:
                if args.command == 'build-set':
                    backend = args.backend
                    if args.session is not None:
                        root = session_path(args.session)
                        core.require(root not in Path(args.output_dir).absolute().parents)
                        config, _ = ledger(root)
                        backend = records.configured_backend(core, config).NAME
                    with core.diagnostic('input=snapshot', 'read'):
                        snapshot = sets.read_source(core, args.snapshot)
                    with core.diagnostic('input=units', 'read'):
                        units = sets.read_source(core, args.units)
                    result = sets.build(core, snapshot, units, args.output_dir, backend)
                else:
                    wrapper = sys.modules[__name__]
                    if args.command == 'assess-set':
                        result = sets.assess_set(wrapper, args.session, args.set,
                            args.resume_set_run, args.reassess_request, args.backend)
                    else:
                        notification = receipt(args.receipt)
                        result = sets.check_set(wrapper, args.session, args.set,
                                                args.set_run_id, notification, args.backend)
            except ValueError as error:
                if str(error) not in sets.ERRORS:
                    raise
                result = core._result(reason=str(error))
        elif args.command == 'status':
            result = status(args.session)
        elif args.command in ('assess', 'check', 'gate'):
            assessment_path = Path(args.assessment).absolute()
            root = session_path(args.session)
            with core.diagnostic('input=assessment', 'path'):
                core.require('..' not in assessment_path.parts and
                             root != assessment_path and root not in assessment_path.parents)
            raw = read_requests(args.assessment, records.MAX_ASSESSMENT_BYTES, 'assessment')
            if args.command == 'assess':
                result = assess(args.session, raw, args.backend)
            else:
                notification = receipt(args.receipt)
                result = check(args.session, args.run_id, raw, notification, args.backend)
                if args.command == 'gate':
                    policy = None
                    if result['match'] == 'success':
                        core.require(args.policy)
                        policy = read_requests(args.policy, core.MAX_REQUEST_BYTES, 'policy')
                    result = gate.from_check(result, raw, policy)
        elif args.command == 'ask-batch':
            raw = read_requests(args.requests, core.MAX_BATCH_BYTES)
            results = ask_batch(args.session, raw, args.backend)
            for result in results:
                print(core.encoded(result).decode(), flush=True)
            return 0 if all(result['status'] == 'ok' for result in results) else 2
        else:
            raw = read_requests(args.request, core.MAX_REQUEST_BYTES)
            result = ask(args.session, raw, args.backend)
    except SystemExit:
        if args.command != 'gate':
            raise
        # Even help must not signal a passing decision.
        return 2
    except KeyboardInterrupt:
        if args.command != 'gate':
            raise
        result = gate.unavailable(getattr(args, 'run_id', None), 'interrupted')
    except core.backends.ConfigError as error:
        print(f'judge: {error}', file=sys.stderr)
        result = core._result(reason='input_invalid')
    except StartStageError as error:
        result = core._result(reason=error.stage)
    except Exception as error:
        result = core._result(reason=core._reason(error, 'local_operation_failed'))
    if args.command == 'gate':
        if 'verdict' not in result:
            result = gate.unavailable(getattr(args, 'run_id', None), result['reason'])
        return _write_gate(result)
    print(core.encoded(result).decode())
    return 0 if result['status'] == 'ok' else 2


if __name__ == '__main__':
    sys.exit(main())
