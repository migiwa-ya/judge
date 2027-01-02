"""Offline configuration, credentials and worker snapshot checks."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from judge_tmpdir import judge_tmpdir, requires_cli
from test_judge_cli import daily, ROOT
from test_judge_core import FakeOpener

core = daily.core
backends = core.backends
HTTP = dict(type='http', url='https://judge.example.com/ask', model='example')
COMMAND = dict(type='command', command=[str(ROOT / 'examples/echo-adapter')], model='offline')
REQUEST = dict(state='offline', questions={'q': dict(type='noul', instructions='Ready?')})


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.root = judge_tmpdir(self)
        self.path = self.root / 'config.json'
        os.environ['JUDGE_CONFIG'] = str(self.path)
        self.session = self.root / 'session'

    def write(self, **config):
        self.path.write_bytes(core.encoded(config))
        self.path.chmod(0o600)

    def cli(self, *args, code=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = daily.main(list(map(str, args)))
        self.assertEqual(result, code, (out.getvalue(), err.getvalue()))
        self.err = err.getvalue()
        return json.loads(out.getvalue())

    def init(self, config):
        self.write(test=config)
        backends.load()
        result = core.init_session(self.session, 10, time.time() + 600, 'test')
        self.assertEqual(result['status'], 'ok')

    @requires_cli
    def test_missing_and_path_precedence(self):
        del os.environ['JUDGE_CONFIG']
        os.environ['XDG_CONFIG_HOME'] = str(self.root)
        path = self.root / 'judge/backends.json'
        self.cli('start', code=2)
        for word in (str(path), 'create', 'docs/backends.md'):
            self.assertIn(word, self.err)
        path.parent.mkdir()
        path.write_bytes(core.encoded(dict(single=HTTP)))
        self.assertEqual(self.cli('auth-check')['auth'], 'not_required')
        os.environ['JUDGE_CONFIG'] = str(self.path)
        self.write(test=dict(HTTP, apiKeyEnv='TEST_KEY'))
        os.environ.pop('TEST_KEY', None)
        self.assertEqual(self.cli('auth-check')['auth'], 'missing')
        for args in (('auth-check', '--config', path), ('--config', path, 'auth-check')):
            self.assertEqual(self.cli(*args)['auth'], 'not_required')

    @requires_cli
    def test_bad_fields_and_duplicates(self):
        for field, value in [('type', 'other'), ('model', ''), ('model', 2), ('url', []),
                             ('timeout', True), ('timeout', 0), ('timeout', 46),
                             ('longContext', 1), ('apiKeyEnv', None), ('apiKeyEnv', 'bad-key'),
                             ('apiKey', 'private-value'), ('command', ['/bin/true'])]:
            with self.subTest(field=field, value=value):
                self.write(test={**HTTP, field: value})
                self.cli('auth-check', code=2)
                for word in (str(self.path), 'test', field):
                    self.assertIn(word, self.err)
                self.assertNotIn('private-value', self.err)
        for command in ('/bin/true', [], ['relative'], ['/bin/true', 1], ['/path\0']):
            self.write(test=dict(COMMAND, command=command))
            self.cli('start', code=2)
            self.assertIn('command', self.err)
        for raw in ('{"test":{},"test":{}}', '{"test":{"model":"a","model":"b"}}'):
            self.path.write_text(raw)
            self.cli('start', code=2)
            for word in ('test', 'duplicate', str(self.path)):
                self.assertIn(word, self.err)

    def test_file_safety(self):
        self.write(test=HTTP)
        link = self.root / 'link'
        link.symlink_to(self.path)
        fifo = self.root / 'fifo'
        os.mkfifo(fifo)
        for path in (self.root, link, fifo):
            self.cli('start', '--config', path, code=2)
        with patch.object(os, 'getuid', return_value=-1):
            if self.path.stat().st_uid:
                self.cli('start', code=2)
        for mode in (0o620, 0o602):
            self.path.chmod(mode)
            self.cli('start', code=2)

    @requires_cli
    def test_url_policy(self):
        for url in ('http://127.0.0.1:8080/q', 'http://127.1.2.3', 'http://[::1]',
                    'http://localhost', 'https://example.com:443/path'):
            self.write(test=dict(HTTP, url=url))
            self.cli('auth-check')
        for url in ('http://example.com', 'http://localhost.example.com', 'http://0.0.0.0',
                    'http://[::]', 'http://127.0.0.1@evil.example', 'https://a:b@example.com',
                    'https:///nohost', 'file:///path', 'https://example.com?token=x',
                    'https://example.com/#x', 'https://example.com:65536', 'https://x\ny',
                    'https://x%40example.com', 'http://[::1]suffix', 'https://x\\y'):
            with self.subTest(url=url):
                self.write(test=dict(HTTP, url=url))
                self.cli('auth-check', code=2)
                self.assertIn('url', self.err)

    @requires_cli
    def test_session_binds_name_and_effective_settings(self):
        self.init(HTTP)
        flags = ('status', '--session', self.session)
        self.write(other=HTTP)
        self.assertEqual(self.cli(*flags, code=2)['reason'], 'backend_changed')
        for change in (dict(model='changed'), dict(timeout=6), dict(longContext=True),
                       dict(apiKeyEnv='TEST_KEY'), dict(url='https://other.example.com')):
            self.write(test=dict(HTTP, **change))
            self.assertEqual(self.cli(*flags, code=2)['reason'], 'backend_changed')
        self.write(test=dict(HTTP, timeout=5.0), other=HTTP)
        os.environ['JUDGE_BACKEND'] = 'other'
        self.assertEqual(self.cli(*flags)['reserved'], 0)

    def test_authenticated_success_and_private_failure(self):
        key = 'synthetic-test-token'
        os.environ['TEST_KEY'] = key
        self.init(dict(HTTP, apiKeyEnv='TEST_KEY', timeout=7))
        document = dict(model=HTTP['model'], answers={'q': dict(type='noul', noul=0.5)},
                        usage=dict(input_tokens=1, output_tokens=1))
        opener = FakeOpener(core.encoded(document))
        result = daily.worker.ask(self.session, REQUEST, backend='test', opener=opener)
        self.assertEqual(result['status'], 'ok')
        request, timeout = opener.calls[0]
        self.assertEqual(timeout, 7)
        self.assertEqual(request.get_header('Authorization'), 'Bearer ' + key)
        self.assertNotIn(key.encode(), request.data)
        failed = daily.worker.ask(self.session, REQUEST, backend='test',
                                  opener=FakeOpener(error=OSError(key)))
        self.assertEqual(failed['reason'], 'provider_failed')
        self.assertNotIn(key, str(failed))
        for path in self.session.iterdir():
            self.assertNotIn(key.encode(), path.read_bytes())

    @requires_cli
    def test_selected_http_key_only_and_no_echo(self):
        key = 'synthetic-test-token'
        self.init(dict(HTTP, apiKeyEnv='TEST_KEY'))
        os.environ.update(TEST_KEY=key, OTHER_KEY='unrelated')
        self.write(test=dict(HTTP, apiKeyEnv='TEST_KEY'), other=dict(HTTP, apiKeyEnv='OTHER_KEY'))
        os.environ['JUDGE_BACKEND'] = 'test'
        with patch.object(daily, 'run_child') as child:
            self.assertEqual(self.cli('auth-check')['auth'], 'present')
            child.assert_not_called()
        adapter = backends.resolve_by_name('test')
        env = backends.worker_environment(adapter)
        self.assertEqual(env['TEST_KEY'], key)
        self.assertNotIn('OTHER_KEY', env)
        self.assertNotIn(key, str(daily.core_command(self.session, adapter, 'ask')))
        self.assertNotIn(key, env[backends.SNAPSHOT])
        for raw in (key.encode(), core.encoded(dict(model=key)), b'{"model":"\\u0073ynthetic-test-token"}'):
            opener = FakeOpener(raw)
            result = daily.worker.ask(self.session, REQUEST, backend='test', opener=opener)
            self.assertEqual(opener.calls[0][0].get_header('Authorization'), 'Bearer ' + key)
            self.assertEqual(result['reason'], 'secret_echo')
            self.assertNotIn(key, str(result))
        del os.environ['TEST_KEY']
        self.assertEqual(self.cli('auth-check', '--session', self.session)['auth'], 'missing')
        result = daily.ask(self.session, core.encoded(REQUEST))
        self.assertEqual((result['reason'], result['api_calls']), ('auth_unavailable', 0))
        for path in self.session.iterdir():
            self.assertNotIn(key.encode(), path.read_bytes())

    @requires_cli
    def test_offline_example_and_snapshot_before_file_change(self):
        self.init(COMMAND)
        before = daily.run_child

        def replace_file(*args, **kwargs):
            self.write(test=dict(COMMAND, command=['/bin/false']))
            return before(*args, **kwargs)

        with patch.object(daily, 'run_child', side_effect=replace_file):
            result = daily.ask(self.session, core.encoded(REQUEST))
        self.assertEqual(result['answers']['q']['noul'], 0.5)
        status = self.cli('status', '--session', self.session, code=2)
        self.assertEqual(status['reason'], 'backend_changed')
        config = (self.session / 'config.json').read_text()
        self.assertNotIn(str(self.path), config)
        self.assertNotIn('echo-adapter', config)
