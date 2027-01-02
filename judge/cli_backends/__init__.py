"""Load user-defined CLI transports. No configuration is read at import time."""
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit

from ..backends import QuestionFormat, long_context, validate_registry, validate_usage
from ..core import encoded

REGISTRY = {}
SNAPSHOT = '_JUDGE_WORKER_CONFIG'
MAX_CONFIG_BYTES = 65536


def resolve_by_name(name):
    # Different names may address the same model and endpoint with different keys.
    try:
        adapter = REGISTRY[name]
    except (KeyError, TypeError):
        raise ValueError('input_invalid') from None
    validate_registry({name: adapter})
    return adapter


class ConfigError(ValueError):
    """Safe diagnostic without field values or parser exception text."""


class Pairs(list):
    """Keep object keys until we know the containing backend name."""


def _object(value, path, name):
    if not isinstance(value, Pairs) or (not value and name == '<root>'):
        raise ConfigError(f'{path}: backend {name!r}: expected a nonempty object')
    result = {}
    for key, item in value:
        if key in result:
            raise ConfigError(f'{path}: backend {name!r}: duplicate key {key!r}')
        result[key] = item
    return result


def _text(value):
    return isinstance(value, str) and value.strip() and value.isprintable()


def _url(value):
    if not _text(value) or not value.isascii() or any(c in value for c in ' ?#\\'):
        return False
    try:
        url = urlsplit(value)
        host = url.hostname
        if (not host or '@' in url.netloc or '%' in url.netloc or url.port == 0
                or url.netloc.endswith(':')):
            return False
        if ':' in host:
            address = ipaddress.IPv6Address(host)
            if not re.fullmatch(r'\[[^]]+\](?::[0-9]+)?', url.netloc):
                return False
        else:
            if not re.fullmatch(r'[a-z0-9.-]+', host):
                return False
            try:
                address = ipaddress.IPv4Address(host)
            except ValueError:
                address = None
        return url.scheme == 'https' or (url.scheme == 'http' and
            (host == 'localhost' or (address is not None and address.is_loopback)))
    except ValueError:
        return False


def _adapter(path, name, fields):
    def check(condition, key, reason='invalid or missing'):
        if not condition:
            raise ConfigError(f'{path}: backend {name!r}: {reason} field {key!r}')

    check(_text(name) and not name.startswith('-'), 'name')
    kind = fields.get('type')
    check(kind in ('command', 'http'), 'type')
    allowed = {'type', 'model', 'timeout', 'longContext'}
    allowed.update(('url', 'apiKeyEnv') if kind == 'http' else ('command',))
    for key in fields:
        check(key in allowed, key, 'unknown')
    check(_text(fields.get('model')), 'model')
    timeout = fields.setdefault('timeout', 5)
    check(type(timeout) in (int, float) and 0 < timeout <= 45, 'timeout')
    fields['timeout'] = float(timeout)
    check(type(fields.setdefault('longContext', False)) is bool, 'longContext')
    command = fields.get('command')
    key = fields.get('apiKeyEnv')
    if kind == 'http':
        endpoint = fields.get('url')
        check(_url(endpoint), 'url')
        if 'apiKeyEnv' in fields:
            check(isinstance(key, str) and re.fullmatch('[A-Za-z_][A-Za-z0-9_]*', key)
                  and key != SNAPSHOT, 'apiKeyEnv')
    else:
        check(type(command) is list and command and
              all(isinstance(arg, str) and '\0' not in arg and not re.search(r'[\ud800-\udfff]', arg)
                  for arg in command)
              and os.path.isabs(command[0]), 'command')
        endpoint = 'command:' + hashlib.sha256(encoded(command)).hexdigest()
    return type('ConfiguredBackend', (QuestionFormat,), dict(
        NAME=name, TRANSPORT=kind, MODEL=fields['model'], ENDPOINT=endpoint,
        TIMEOUT_SECONDS=timeout, LONG_CONTEXT=fields['longContext'], KEY_ENV=key,
        COMMAND=command, SETTINGS_DIGEST=hashlib.sha256(encoded(fields)).hexdigest(),
        SNAPSHOT=json.dumps({name: fields}, ensure_ascii=False, separators=(',', ':'))))


def configure(raw, path):
    try:
        pairs = json.loads(raw, object_pairs_hook=Pairs)
        adapters = {}
        for name, value in _object(pairs, path, '<root>').items():
            adapter = _adapter(path, name, _object(value, path, name))
            adapters[name] = adapter
    except ConfigError:
        raise
    except (ValueError, UnicodeError, RecursionError):
        raise ConfigError(f'{path}: invalid JSON') from None
    REGISTRY.clear()
    REGISTRY.update(adapters)


def load(filename=None):
    home = os.environ.get('XDG_CONFIG_HOME') or '~/.config'
    if filename is None:
        filename = os.environ.get('JUDGE_CONFIG') or Path(home) / 'judge/backends.json'
    path = Path(filename).expanduser()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.getuid())
                    or info.st_mode & 0o022):
                raise ConfigError(f'{path}: unsafe file ownership, type or permissions')
            raw = stream.read(MAX_CONFIG_BYTES + 1)
            if len(raw) > MAX_CONFIG_BYTES:
                raise ConfigError(f'{path}: configuration exceeds {MAX_CONFIG_BYTES} bytes')
            configure(raw.decode('utf-8'), path)
    except FileNotFoundError:
        raise ConfigError(f'create {path} as documented in docs/backends.md') from None
    except (OSError, UnicodeError):
        raise ConfigError(f'{path}: cannot read UTF-8 configuration') from None


def worker_environment(adapter):
    if adapter.TRANSPORT == 'command':
        env = os.environ.copy()
    else:
        key = adapter.KEY_ENV
        env = {key: os.environ[key]} if key and key in os.environ else {}
    env[SNAPSHOT] = adapter.SNAPSHOT
    return env


def load_snapshot():
    configure(os.environ.pop(SNAPSHOT), '<worker>')
