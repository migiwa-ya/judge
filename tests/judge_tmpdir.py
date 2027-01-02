"""Private temporary directories for offline sessions."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

requires_cli = unittest.skipUnless(hasattr(os, 'waitid'),
                                   'CLI needs os.waitid (Python 3.13+ on macOS)')


def offline_backends(case):
    from judge import cli_backends
    source = Path(__file__).resolve().parent / 'fixtures/backends.json'
    # judge refuses group-writable files, which umask 002 creates.
    case.addCleanup(os.umask, os.umask(0o077))
    directory = tempfile.TemporaryDirectory(prefix='judge-config-')
    case.addCleanup(directory.cleanup)
    path = Path(directory.name) / 'backends.json'
    path.write_bytes(source.read_bytes())
    path.chmod(0o600)
    env = patch.dict(os.environ, JUDGE_CONFIG=str(path))
    env.start()
    case.addCleanup(env.stop)
    os.environ.pop('JUDGE_BACKEND', None)
    registry = patch.dict(cli_backends.REGISTRY)
    registry.start()
    case.addCleanup(registry.stop)
    cli_backends.load()


def judge_tmpdir(case, prefix='judge-test-'):
    offline_backends(case)
    from judge.core import _check_git_marker
    try:
        parent = Path(os.environ.get('TMPDIR') or tempfile.gettempdir())
        if not parent.is_absolute() or '..' in parent.parts:
            raise ValueError
        for path in (parent, *parent.parents):
            if path.is_symlink():
                raise ValueError
            _check_git_marker(path / '.git')
        temporary = tempfile.TemporaryDirectory(prefix=prefix, dir=parent)
    except (OSError, ValueError):
        case.fail('Set TMPDIR to a writable, executable absolute directory outside Git '
                  'with no symlinks, such as a private directory under your home directory.')
    case.addCleanup(temporary.cleanup)
    return Path(temporary.name)
