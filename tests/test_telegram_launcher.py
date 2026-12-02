"""Offline launcher checks: no real Telegram, Abacus, or private profile."""
import asyncio
from contextlib import contextmanager
import io
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import finance_telegram_launcher as launcher
from finance_storage import TransactionStore


class LauncherTests(unittest.TestCase):
    def fictional_ledger(self, directory):
        directory.mkdir(mode=0o700)
        path = directory / 'fictional.db'
        TransactionStore(path)
        path.chmod(0o600)
        return path

    @contextmanager
    def runtime(self):
        with TemporaryDirectory() as directory:
            home = Path(directory).resolve() / 'private'
            home.mkdir(mode=0o700)
            for name in ('.env', 'config.yaml'):
                (home / name).touch(mode=0o600)
            secrets = {'TELEGRAM_BOT_TOKEN': 'offline-bot-placeholder',
                       'ABACUS_API_KEY': 'offline-abacus-placeholder'}
            config = SimpleNamespace(platforms={'telegram': SimpleNamespace(token=secrets['TELEGRAM_BOT_TOKEN'])})
            runner = SimpleNamespace(start=AsyncMock(return_value=True), stop=AsyncMock(), adapters={})
            factory = Mock(return_value=runner)
            scope = SimpleNamespace()
            scope.load_env_file = Mock(return_value=secrets)
            scope.set_secret_scope = Mock(return_value=object())
            scope.reset_secret_scope = Mock()
            constants = SimpleNamespace()
            constants.account_default_hermes_home = lambda: home.parent / 'default'
            constants.get_hermes_home = lambda: home
            gateway = SimpleNamespace()
            gateway.load_gateway_config = Mock(return_value=config)
            gateway.Platform = SimpleNamespace(TELEGRAM='telegram')
            adapter = SimpleNamespace()
            adapter.FinanceScopeGatewayRunner = factory
            adapter.telegram_deps_present = lambda: True
            modules = {'agent.secret_scope': scope, 'hermes_constants': constants,
                       'gateway.config': gateway, 'finance_telegram_scope_adapter': adapter}
            with patch.dict(os.environ, {'HERMES_HOME': str(home)}, clear=True), patch.dict(sys.modules, modules):
                yield SimpleNamespace(home=home, secrets=secrets, config=config, runner=runner,
                                      factory=factory, scope=scope, gateway=gateway, adapter=adapter)

    def test_preflight_selects_only_specific_runner_without_starting(self):
        with self.runtime() as fixture, patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(launcher.main(['--preflight']), 0)
            fixture.factory.assert_called_once_with(fixture.config)
            fixture.gateway.load_gateway_config.assert_called_once_with(strict=True)
            fixture.runner.start.assert_not_awaited()
            fixture.scope.reset_secret_scope.assert_called_once()

    def test_preflight_with_ledger_detects_missing_reporting_dependency(self):
        with (self.runtime() as f, patch.dict(sys.modules, {'openpyxl': None}),
              patch('sys.stderr', new_callable=io.StringIO) as err):
            path = self.fictional_ledger(f.home.parent / 'ledger')
            self.assertEqual(launcher.main(['--ledger-path', str(path), '--preflight']), 1)
            self.assertIn('openpyxl', err.getvalue())
            self.assertNotIn(str(path), err.getvalue())
            f.runner.start.assert_not_awaited()

    def test_explicit_ledger_passed_to_runner_without_modifying_it(self):
        for preflight in (False, True):
            with (self.subTest(preflight=preflight), self.runtime() as f,
                  patch('sys.stdout', new_callable=io.StringIO), patch.object(launcher, 'serve') as serve):
                path = self.fictional_ledger(f.home.parent / 'ledger')
                before = path.read_bytes()
                args = ['--ledger-path', str(path)] + (['--preflight'] if preflight else [])
                self.assertEqual(launcher.main(args), 0)
                f.factory.assert_called_once_with(f.config, ledger_path=path)
                if preflight:
                    serve.assert_not_awaited()
                else:
                    serve.assert_awaited_once_with(f.runner)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(list(path.parent.iterdir()), [path])

    def test_rejects_invalid_ledger_before_creating_runner(self):
        with self.runtime() as f, patch('sys.stderr', new_callable=io.StringIO) as err:
            project = f.home.parent / 'checkout'
            inside = self.fictional_ledger(project)
            wrong = f.home / 'not-a-ledger.db'
            wrong.write_bytes(b'not SQLite')
            missing = f.home / 'missing.db'
            with patch.object(launcher, '__file__', str(project / 'finance_telegram_launcher.py')):
                for path in (Path('fictional.db'), missing, f.home, inside, wrong):
                    with self.subTest(path=path.name):
                        self.assertEqual(launcher.main(['--ledger-path', str(path), '--preflight']), 1)
                        self.assertNotIn(str(path), err.getvalue())
                f.factory.assert_not_called()
            self.assertFalse(missing.exists())

    def test_rejects_hardlinked_ledger_or_sidecar(self):
        with self.runtime() as f, patch('sys.stderr', new_callable=io.StringIO):
            path = self.fictional_ledger(f.home.parent / 'ledger')
            link = path.with_name('alias.db')
            os.link(path, link)
            self.assertEqual(launcher.main(['--ledger-path', str(path), '--preflight']), 1)
            link.unlink()
            sidecar = path.with_name(path.name + '-wal')
            os.link(f.home / 'config.yaml', sidecar)
            self.assertEqual(launcher.main(['--ledger-path', str(path), '--preflight']), 1)
            f.factory.assert_not_called()

    @unittest.skipUnless(os.name == 'posix', 'POSIX ledger permissions and symlinks')
    def test_rejects_public_and_symlinked_ledger(self):
        with self.runtime() as f, patch('sys.stderr', new_callable=io.StringIO):
            path = self.fictional_ledger(f.home.parent / 'ledger')
            link = path.with_name('alias.db')
            link.symlink_to(path)
            self.assertEqual(launcher.main(['--ledger-path', str(link), '--preflight']), 1)
            path.chmod(0o644)
            self.assertEqual(launcher.main(['--ledger-path', str(path), '--preflight']), 1)
            path.chmod(0o600)
            path.parent.chmod(0o755)
            self.assertEqual(launcher.main(['--ledger-path', str(path), '--preflight']), 1)
            f.factory.assert_not_called()

    def test_unsafe_profile_or_credentials_never_construct_runner(self):
        cases = ('missing_home', 'default_home', 'missing_config', 'missing_secret',
                 'inherited_token', 'webhook', 'missing_sdk', 'wrong_runtime_home')
        for case in cases:
            with self.subTest(case=case), self.runtime() as f, patch('sys.stderr', new_callable=io.StringIO) as err:
                if case == 'missing_home':
                    os.environ.pop('HERMES_HOME')
                elif case == 'default_home':
                    with patch('hermes_constants.account_default_hermes_home', return_value=f.home):
                        self.assertEqual(launcher.main(['--preflight']), 1)
                    f.factory.assert_not_called()
                    continue
                elif case == 'missing_config':
                    (f.home / 'config.yaml').unlink()
                elif case == 'missing_secret':
                    f.secrets.pop('ABACUS_API_KEY')
                elif case == 'inherited_token':
                    os.environ['TELEGRAM_BOT_TOKEN'] = 'do-not-print-this'
                elif case == 'webhook':
                    f.secrets['TELEGRAM_WEBHOOK_URL'] = 'https://example.invalid'
                elif case == 'missing_sdk':
                    f.adapter.telegram_deps_present = lambda: False
                elif case == 'wrong_runtime_home':
                    import hermes_constants
                    hermes_constants.get_hermes_home = lambda: f.home.parent
                self.assertEqual(launcher.main(['--preflight']), 1)
                f.factory.assert_not_called()
                self.assertNotIn('do-not-print-this', err.getvalue())

    def test_runner_validation_failure_has_no_fallback_or_secret_traceback(self):
        with self.runtime() as f, patch('sys.stderr', new_callable=io.StringIO) as err:
            f.factory.side_effect = ValueError('do-not-print-this')
            self.assertEqual(launcher.main([]), 1)
            f.runner.start.assert_not_awaited()
            f.scope.reset_secret_scope.assert_called_once()
            self.assertNotIn('do-not-print-this', err.getvalue())

    @unittest.skipUnless(os.name == 'posix', 'POSIX profile permissions')
    def test_public_profile_is_rejected(self):
        with self.runtime() as f, patch('sys.stderr', new_callable=io.StringIO):
            f.home.chmod(0o755)
            self.assertEqual(launcher.main(['--preflight']), 1)
            f.factory.assert_not_called()

    def test_ctrl_c_returns_after_async_cleanup(self):
        with self.runtime() as f, patch('sys.stdout', new_callable=io.StringIO):
            with patch.object(launcher.asyncio, 'run') as run:
                # Close the unstarted coroutine, as asyncio.run normally owns it.
                run.side_effect = lambda coro: (coro.close(), interrupt())[1]
                self.assertEqual(launcher.main([]), 130)
            f.scope.reset_secret_scope.assert_called_once()


async def interrupted_shutdown(runner):
    task = asyncio.create_task(launcher.serve(runner))
    await asyncio.sleep(0)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def interrupt():
    raise KeyboardInterrupt


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_failure_and_transport_failure_always_cleanup(self):
        for result in (False, True):
            with self.subTest(start=result):
                runner = SimpleNamespace(start=AsyncMock(return_value=result), stop=AsyncMock(), adapters={})
                with self.assertRaises(RuntimeError):
                    await launcher.serve(runner)
                runner.stop.assert_awaited_once()

    async def test_start_exception_always_cleanup(self):
        runner = SimpleNamespace(start=AsyncMock(side_effect=RuntimeError('offline')), stop=AsyncMock())
        with self.assertRaises(RuntimeError):
            await launcher.serve(runner)
        runner.stop.assert_awaited_once()

    async def test_cancellation_stops_connected_runner(self):
        adapter = SimpleNamespace(is_connected=True, has_fatal_error=False)
        runner = SimpleNamespace(start=AsyncMock(return_value=True), stop=AsyncMock(), adapters={'telegram': adapter})
        await interrupted_shutdown(runner)
        runner.start.assert_awaited_once()
        runner.stop.assert_awaited_once()
