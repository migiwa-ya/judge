"""Offline regressions for macOS session paths and child process handling."""
import errno
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from judge_tmpdir import requires_cli
from test_judge_cli import daily


class MacOSJudgeTests(unittest.TestCase):
    def test_missing_waitid_stops_before_start(self):
        from io import StringIO
        import json
        if hasattr(os, 'waitid'):
            self.addCleanup(setattr, os, 'waitid', os.waitid)
            del os.waitid
        with patch.object(sys, 'stdout', StringIO()) as out, \
             patch.object(sys, 'stderr', StringIO()) as err, patch.object(daily.core.backends, 'load') as load:
            self.assertEqual(daily.main(['start', '--backend', 'local']), 2)
            load.assert_not_called()
            self.assertEqual(json.loads(out.getvalue())['reason'], 'python_unsupported')
            self.assertIn('3.13', err.getvalue())

    def test_start_resolves_symlinked_parent(self):
        from judge_tmpdir import offline_backends
        offline_backends(self)
        with tempfile.TemporaryDirectory(prefix='judge-mac-') as temporary:
            root = Path(os.path.realpath(temporary))
            real_var = root / 'private-var'
            real_tmp = real_var / 'tmp'
            real_tmp.mkdir(parents=True)
            alias = root / 'var'
            alias.symlink_to(real_var, target_is_directory=True)
            realpath = os.path.realpath

            def resolve(path, *args, **kwargs):
                if path == tempfile.gettempdir():
                    path = alias / 'tmp'
                return realpath(path, *args, **kwargs)

            with patch.object(os.path, 'realpath', side_effect=resolve), \
                 patch.object(daily.tempfile, 'mkdtemp', return_value=str(real_tmp / 'judge-task')) as make, \
                 patch.object(daily.core, 'init_session'):
                daily.start('local')
            make.assert_called_once_with(prefix='judge-task-', dir=str(real_tmp))

    def test_darwin_identity_without_proc(self):
        with patch.object(sys, 'platform', 'darwin'), \
             patch.object(Path, 'read_text', side_effect=FileNotFoundError):
            self.assertEqual(daily._child_identity(123), {
                'pid': 123, 'process_group': 123, 'process_start_ticks': None,
                'owner_pid': os.getpid(), 'owner_start_ticks': None,
            })

    @requires_cli
    def test_daily_reaps_exited_leader_when_killpg_returns_eperm(self):
        terminated = Mock()
        command = [sys.executable, '-c', 'import sys; sys.stdin.buffer.read()']
        with patch.object(sys, 'platform', 'darwin'), \
             patch.object(os, 'killpg', side_effect=PermissionError(errno.EPERM, 'test EPERM')) as kill:
            result = daily.run_child(command, b'question',
                                     on_terminated=terminated)
        self.assertEqual(result, (0, b''))
        kill.assert_called_once()
        with self.assertRaises(ChildProcessError):
            os.waitpid(kill.call_args.args[0], os.WNOHANG)
        terminated.assert_called_once_with()

    @requires_cli
    def test_command_reaps_exited_leader_when_killpg_returns_eperm(self):
        adapter = Mock()
        adapter.COMMAND = [
            sys.executable, '-c', 'import sys; sys.stdin.buffer.read(); print("{}")',
        ]
        with patch.object(sys, 'platform', 'darwin'), \
             patch.object(os, 'killpg', side_effect=PermissionError(errno.EPERM, 'test EPERM')) as kill:
            result = daily.worker._run_command(adapter, {'state': '', 'questions': {}}, {}, 5)
        self.assertEqual(result, (0, b'{}\n'))
        kill.assert_called_once()
        with self.assertRaises(ChildProcessError):
            os.waitpid(kill.call_args.args[0], os.WNOHANG)

    @requires_cli
    def test_live_leader_eperm_still_fails(self):
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                                start_new_session=True)
        try:
            with patch.object(sys, 'platform', 'darwin'), \
                 patch.object(os, 'killpg', side_effect=PermissionError(errno.EPERM, 'test EPERM')):
                with self.assertRaises(PermissionError):
                    daily.worker._kill_child_group(proc.pid)
        finally:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
