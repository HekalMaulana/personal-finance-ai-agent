"""Foreground entry point for the existing finance-only Telegram runner."""
import argparse
import asyncio
from contextlib import contextmanager
import logging
import os
from pathlib import Path
import stat
import sys


class _ExcelDependencyUnavailable(RuntimeError):
    """The launcher cannot initialize Excel in this interpreter."""


def _private_ledger(path: Path, project: Path) -> Path:
    if (not path.is_absolute() or path.is_relative_to(project) or path.resolve(strict=True) != path
            or (os.name == 'nt' and (path.drive.startswith('\\\\') or ':' in path.name))):
        raise ValueError('Unsafe ledger path')

    def check_private(info):
        if os.name == 'posix' and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError('Ledger and directory must be private to the current account')

    check_private(path.parent.stat())
    if not os.access(path.parent, os.W_OK | os.X_OK):
        raise ValueError('Ledger directory must allow SQLite sidecars')
    for suffix in ('', '-journal', '-wal', '-shm'):
        entry = path.with_name(path.name + suffix)
        try:
            info = entry.lstat()
        except FileNotFoundError:
            if suffix:
                continue
            raise
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.access(entry, os.R_OK | os.W_OK):
            raise ValueError('Unsafe ledger file or SQLite sidecar')
        check_private(info)

    # Verify access and the file format without creating, truncating or opening a SQLite connection.
    with path.open('r+b') as file:
        if file.read(16) != b'SQLite format 3\x00':
            raise ValueError('Expected an existing SQLite database')
    return path


@contextmanager
def private_runner(ledger_path: Path | None = None):
    # Resolve the explicit profile before importing Hermes (which caches its home).
    raw = os.environ.get('HERMES_HOME', '')
    home = Path(raw)
    project = Path(__file__).resolve().parent
    if (not raw or not home.is_absolute() or not home.is_dir()
            or home.resolve() != home or home.is_relative_to(project)
            or project.is_relative_to(home)):
        raise ValueError('Unsafe profile')
    for path in (home, home / 'config.yaml', home / '.env'):
        if path.is_symlink() or not path.exists():
            raise ValueError('Missing or linked private configuration')
        if os.name == 'posix':
            stat = path.stat()
            if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
                raise ValueError('Profile must be private to the current account')
    if (home / 'gateway.json').exists():
        raise ValueError('Legacy configuration is not supported')
    if ledger_path is not None:
        ledger_path = _private_ledger(ledger_path, project)
    # Never borrow credentials or transport overrides from a developer's shell.
    if any(value and (key.startswith(('TELEGRAM_', 'GATEWAY_', 'ABACUS_')))
           for key, value in os.environ.items()):
        raise ValueError('Use only the private profile configuration')

    if ledger_path is not None:
        # Initialize the XLSX imports before Hermes, not for the first time in a DM.
        from finance_reporting import reporting_available

        if not reporting_available():
            raise _ExcelDependencyUnavailable

    from hermes_constants import account_default_hermes_home, get_hermes_home
    if home == account_default_hermes_home().resolve() or home != Path(get_hermes_home()).resolve():
        raise ValueError('A dedicated private profile is required')
    from agent.secret_scope import load_env_file, reset_secret_scope, set_secret_scope
    secrets = load_env_file(home / '.env')
    allowed = {'TELEGRAM_BOT_TOKEN', 'ABACUS_API_KEY',
               'TELEGRAM_ALLOWED_USERS', 'TELEGRAM_ALLOWED_CHATS'}
    if any(value and key.startswith(('TELEGRAM_', 'GATEWAY_', 'ABACUS_')) and key not in allowed
           for key, value in secrets.items()):
        raise ValueError('Unsafe transport overrides')
    if any(not isinstance(secrets.get(key), str) or not secrets[key].strip()
           for key in ('TELEGRAM_BOT_TOKEN', 'ABACUS_API_KEY')):
        raise ValueError('Missing private credentials')
    token = set_secret_scope(secrets, profile_home=str(home))
    try:
        from gateway.config import Platform, load_gateway_config
        from finance_telegram_scope_adapter import FinanceScopeGatewayRunner, telegram_deps_present
        config = load_gateway_config(strict=True)
        if (not telegram_deps_present()
                or config.platforms[Platform.TELEGRAM].token != secrets['TELEGRAM_BOT_TOKEN']):
            raise ValueError('Missing SDK or mismatched credentials')
        # Existing constructor owns single-owner, platform, multiplex and transport validation.
        if ledger_path is None:
            yield FinanceScopeGatewayRunner(config)
        else:
            yield FinanceScopeGatewayRunner(config, ledger_path=ledger_path)
    finally:
        reset_secret_scope(token)


async def serve(runner):
    try:
        if await runner.start() is not True:
            raise RuntimeError('Finance transport did not start')
        while True:
            adapters = list(runner.adapters.values())
            if (len(adapters) != 1 or not adapters[0].is_connected
                    or adapters[0].has_fatal_error):
                raise RuntimeError('Finance transport stopped')
            await asyncio.sleep(0.5)
    finally:
        await runner.stop()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preflight', action='store_true', help='Validate locally without connecting')
    parser.add_argument('--ledger-path', type=Path, help='Explicit absolute path to an existing private SQLite ledger')
    args = parser.parse_args(argv)
    # Upstream config/transport exceptions can contain credentials or URLs. Never echo them.
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with private_runner(args.ledger_path) as runner:
            if args.preflight:
                print('Finance-only preflight OK; no connection started.')
            else:
                asyncio.run(serve(runner))
        return 0
    except _ExcelDependencyUnavailable:
        print('Finance-only launcher: Excel unavailable; install requirements-reporting.txt '
              'in the Python environment that runs this launcher.', file=sys.stderr)
        print('finance_excel:dependency (openpyxl import failed)', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('Finance-only launcher stopped.')
        return 130
    except Exception:
        print('Finance-only launcher refused or stopped; check private profile, SDK and transport locally.',
              file=sys.stderr)
        if args.ledger_path is not None:
            print('Also check that the SQLite ledger path and permissions are safe.', file=sys.stderr)
        return 1
    finally:
        logging.disable(previous)


if __name__ == '__main__':
    raise SystemExit(main())
