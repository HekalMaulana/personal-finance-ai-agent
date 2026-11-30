"""Foreground entry point for the existing finance-only Telegram runner."""
import argparse
import asyncio
from contextlib import contextmanager
import logging
import os
from pathlib import Path
import sys


@contextmanager
def private_runner():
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
    # Never borrow credentials or transport overrides from a developer's shell.
    if any(value and (key.startswith(('TELEGRAM_', 'GATEWAY_', 'ABACUS_')))
           for key, value in os.environ.items()):
        raise ValueError('Use only the private profile configuration')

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
        yield FinanceScopeGatewayRunner(config)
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
    args = parser.parse_args(argv)
    # Upstream config/transport exceptions can contain credentials or URLs. Never echo them.
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with private_runner() as runner:
            if args.preflight:
                print('Finance-only preflight OK; no connection started.')
            else:
                asyncio.run(serve(runner))
        return 0
    except KeyboardInterrupt:
        print('Finance-only launcher stopped.')
        return 130
    except Exception:
        print('Finance-only launcher refused or stopped; check private profile, SDK and transport locally.',
              file=sys.stderr)
        return 1
    finally:
        logging.disable(previous)


if __name__ == '__main__':
    raise SystemExit(main())
