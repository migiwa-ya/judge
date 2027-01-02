"""Standalone worker for the child CLI."""
import argparse
import errno
import os
from pathlib import Path
import selectors
import signal
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

if __name__ == '__main__' and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = 'judge'

from . import cli_backends as backends, core as shared, records
from .core import (MAX_ASSESS_BATCH_BYTES, MAX_ASSESS_BATCH_REQUESTS,
                   MAX_BATCH_BYTES, MAX_REQUEST_BYTES, MAX_RESPONSE_BYTES,
                   _path, _reason, _result, encoded, require,
                   split_batch, strict_json)


class CliCore:
    """Use the standalone registry for the shared session and record operations."""
    backends = backends
    DEFAULT_MODEL = None

    def __getattr__(self, name):
        return getattr(shared, name)

    def validate_request(self, request, backend):
        return shared.validate_request(request, backend, registry=self.backends)

    def validate_response(self, document, questions, backend):
        return shared.validate_response(document, questions, backend, registry=self.backends)

    def init_session(self, path, max_calls, deadline, backend):
        return shared.init_session(path, max_calls, deadline, backend, c=self)


core = CliCore()

CHILD_EXIT_SECONDS = 5
STOPPED = 75
_stopping = False
_in_http = False


def _stop(signum, frame):
    # Never interrupt Popen, PID assignment, record writes or group cleanup.
    global _stopping
    if not _stopping:
        _stopping = True
        if _in_http:
            raise TimeoutError()


def unsupported():
    if hasattr(os, 'waitid'):
        return False
    print('judge: os.waitid is required. Use Python 3.11+ on Linux or 3.13+ on macOS.',
          file=sys.stderr)
    print(encoded(_result(reason='python_unsupported')).decode())
    return True


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _timeout(signum, frame):
    raise TimeoutError()


def _exited(pid):
    # Retain the leader PID until killpg, including when only descendants remain.
    info = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    return info is not None and info.si_pid == pid


def _kill_child_group(pid):
    leader_exited = sys.platform == 'darwin' and _exited(pid)
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError as error:
        # Darwin can report EPERM for a group containing only its zombie leader.
        if not leader_exited or error.errno != errno.EPERM:
            raise


def _kill_and_reap(proc, timeout):
    try:
        _kill_child_group(proc.pid)
    finally:
        proc.wait(timeout=timeout)


def _run_command(adapter, wire, result, seconds):
    deadline = time.monotonic() + seconds
    pending = memoryview(encoded(wire) + b'\n')
    command = adapter.COMMAND
    try:
        # The kernel discards stderr without buffering any of it in Judge.
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL,
                                start_new_session=True)
    except (OSError, ValueError):
        raise ValueError('transport_unavailable') from None

    result['api_calls'] = 1
    output = bytearray()
    try:
        with selectors.DefaultSelector() as selector:
            for stream, event in ((proc.stdin, selectors.EVENT_WRITE),
                                  (proc.stdout, selectors.EVENT_READ)):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, event)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if _stopping or remaining <= 0:
                    raise TimeoutError()
                for key, event in selector.select(min(remaining, 0.1)):
                    if _stopping:
                        raise TimeoutError()
                    if event == selectors.EVENT_WRITE:
                        try:
                            pending = pending[os.write(key.fd, pending[:65536]):]
                        except BlockingIOError:
                            continue
                        except BrokenPipeError:
                            pass
                        else:
                            if pending:
                                continue
                    else:
                        try:
                            chunk = os.read(key.fd, min(65536, MAX_RESPONSE_BYTES + 1 - len(output)))
                        except BlockingIOError:
                            continue
                        if chunk:
                            output.extend(chunk)
                            require(len(output) <= MAX_RESPONSE_BYTES, 'response_invalid')
                            continue
                    selector.unregister(key.fileobj)
                    key.fileobj.close()
        # Keep the leader's PID until the whole group is stopped, including
        # when the leader exits while descendants are still running.
        while True:
            remaining = deadline - time.monotonic()
            if _stopping or remaining <= 0:
                raise TimeoutError()
            if _exited(proc.pid):
                break
            time.sleep(min(0.01, remaining))
    finally:
        try:
            _kill_and_reap(proc, CHILD_EXIT_SECONDS)
        except Exception as error:
            # Ordinary transport errors are converted to exit 2 by main.
            # Failed cleanup must never acknowledge a stopped adapter.
            raise SystemExit(1) from error
        finally:
            proc.stdin.close()
            proc.stdout.close()
    if proc.returncode == 0:
        require(not pending, 'response_invalid')
    return proc.returncode, bytes(output)


def decode_reply(raw, attempt, key=None):
    # An authenticated service can echo the header even in malformed JSON.
    if key is None:
        attempt['received'] = raw
    elif key.encode() in raw:
        raise ValueError('secret_echo')
    try:
        document = strict_json(raw.decode('utf-8'))
        canonical = encoded(document)
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError('response_invalid') from None
    if key and key.encode() in canonical:
        raise ValueError('secret_echo')
    return document


class Transport:
    def __init__(self, opener):
        self.opener = opener

    def prepare(self, adapter):
        require(not _stopping, 'transport_unavailable')
        self.adapter = adapter
        if adapter.TRANSPORT == 'http':
            self.key = None
            if adapter.KEY_ENV:
                self.key = os.environ.get(adapter.KEY_ENV)
                require(self.key and self.key.isascii() and self.key.isprintable()
                        and not any(c.isspace() for c in self.key), 'auth_unavailable')
            require(threading.current_thread() is threading.main_thread()
                    and signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0), 'transport_unavailable')

    def __call__(self, session, binding, wire, attempt):
        global _in_http
        adapter = self.adapter
        seconds = core.timeout_seconds(adapter)
        if _stopping:
            raise TimeoutError()
        if adapter.TRANSPORT == 'command':
            exit_code, raw = _run_command(adapter, wire, attempt, seconds)
            require(exit_code == 0, 'provider_failed')
            return decode_reply(raw, attempt)
        previous = signal.getsignal(signal.SIGALRM)
        try:
            _in_http = True
            if _stopping:
                raise TimeoutError()
            signal.signal(signal.SIGALRM, _timeout)
            signal.setitimer(signal.ITIMER_REAL, seconds)
            transport = self.opener if self.opener is not None else urllib.request.build_opener(
                urllib.request.ProxyHandler({}), NoRedirect())
            headers = {'Content-Type': 'application/json', 'User-Agent': 'judge'}
            if self.key:
                headers['Authorization'] = 'Bearer ' + self.key
            outbound = urllib.request.Request(adapter.ENDPOINT, data=encoded(wire),
                                              method='POST', headers=headers)
            attempt['api_calls'] = 1
            with transport.open(outbound, timeout=seconds) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            require(len(raw) <= MAX_RESPONSE_BYTES, 'response_invalid')
            return decode_reply(raw, attempt, self.key)
        except urllib.error.HTTPError as error:
            error.close()
            raise
        finally:
            _in_http = False
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)


def ask(session, request, *, backend, opener=None, target=None):
    transport = Transport(opener)
    return core.ask(core, session, request, backend=backend, target=target,
                    send=transport, prepare=transport.prepare)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError('input_invalid')


def assess(session, raw, *, backend, opener=None):
    """Internal stdin document: run_id, assessment, optional membership."""
    adapter = backends.resolve_by_name(backend)
    try:
        if isinstance(raw, bytes):
            require(len(raw) <= records.MAX_INTERNAL_BYTES, 'request_too_large')
            target = strict_json(raw)
        else:
            target = raw
            require(len(encoded(target)) <= records.MAX_INTERNAL_BYTES, 'request_too_large')
        require(isinstance(target, dict) and set(target) in
                ({'run_id', 'assessment'}, {'run_id', 'assessment', 'membership'}))
        assessment, wire = records.envelope(core, target['assessment'], adapter)
        records.binding(core, assessment, wire, adapter, target['run_id'],
                        target.get('membership'))
        return ask(session, assessment['request'], backend=backend, opener=opener, target=target)
    except Exception as error:
        return _result(reason=_reason(error, 'input_invalid'), model=adapter.MODEL)


def assess_batch(session, raw, *, backend, opener=None):
    """Internal JSONL path; run identities are fixed before dispatch."""
    adapter = backends.resolve_by_name(backend)
    if not raw or len(raw) > MAX_ASSESS_BATCH_BYTES:
        yield _result(reason='input_invalid', model=adapter.MODEL)
        return
    lines = raw.split(b'\n')
    if raw.endswith(b'\n'):
        lines.pop()
    if not 1 <= len(lines) <= MAX_ASSESS_BATCH_REQUESTS:
        yield _result(reason='input_invalid', model=adapter.MODEL)
        return
    for line in lines:
        yield assess(session, line, backend=backend, opener=opener)


def ask_batch(session, raw, *, backend, opener=None):
    """Yield one result per physical line, retaining ask's reservation path."""
    adapter = backends.resolve_by_name(backend)
    reason, lines = split_batch(raw)
    if reason:
        yield _result(reason=reason, model=adapter.MODEL)
        return
    for line, reason in lines:
        yield (_result(reason=reason, model=adapter.MODEL) if reason else
               ask(session, line, backend=backend, opener=opener))


def main(argv=None):
    if unsupported():
        return 2
    try:
        parser = Parser(description=__doc__)
        parser.add_argument('--checked', action='store_true')
        commands = parser.add_subparsers(dest='command', required=True, parser_class=Parser)
        init = commands.add_parser('init', help='create a new bounded private session')
        init.add_argument('--session', required=True)
        init.add_argument('--max-calls', required=True, type=int)
        init.add_argument('--deadline', required=True, type=float, help='absolute Unix time in seconds')
        init.add_argument('--backend', required=True)
        session_backend_help = 'registered backend (default: the session backend)'
        evaluate = commands.add_parser('ask', help='read state/questions JSON and request advice')
        evaluate.add_argument('--session', required=True)
        evaluate.add_argument('--request', help='JSON file; default: standard input')
        evaluate.add_argument('--backend', help=session_backend_help)
        batch = commands.add_parser('ask-batch', help='read one request per JSONL line')
        batch.add_argument('--session', required=True)
        batch.add_argument('--backend', help=session_backend_help)
        for name in ('assess', 'assess-batch'):
            internal = commands.add_parser(name, help='internal target-bound stdin operation')
            internal.add_argument('--session', required=True)
            internal.add_argument('--backend', help=session_backend_help)
        args = parser.parse_args(argv)
        if args.checked:
            backends.load_snapshot()
        else:
            backends.load()
        if args.command == 'init':
            result = core.init_session(args.session, args.max_calls, args.deadline, args.backend)
        else:
            operations = {
                'ask': (ask, MAX_REQUEST_BYTES),
                'ask-batch': (ask_batch, MAX_BATCH_BYTES),
                'assess': (assess, records.MAX_INTERNAL_BYTES),
                'assess-batch': (assess_batch, MAX_ASSESS_BATCH_BYTES),
            }
            if _stopping:
                return STOPPED
            operation, limit = operations[args.command]
            if args.command == 'ask' and args.request:
                path = Path(args.request).absolute()
                require(not any(p.is_symlink() for p in (path, *path.parents)))
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, 'rb') as stream:
                    require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode))
                    raw = stream.read(limit + 1)
            else:
                raw = sys.stdin.buffer.read(limit + 1)
            if _stopping:
                return STOPPED
            backend = args.backend
            if backend is None:
                backend = records.session_backend(core, _path(args.session)).NAME
            if args.command in ('ask-batch', 'assess-batch'):
                ok = True
                for result in operation(args.session, raw, backend=backend):
                    print(encoded(result).decode('utf-8'), flush=True)
                    if _stopping:
                        return STOPPED
                    ok = ok and result['status'] == 'ok'
                return 0 if ok else 2
            result = operation(args.session, raw, backend=backend)
    except Exception as error:
        result = core._result(reason=_reason(error, 'input_invalid'))
    print(encoded(result).decode('utf-8'))
    return 0 if result['status'] == 'ok' else 2


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, _stop)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
    code = main()
    sys.exit(STOPPED if _stopping else code)
