"""Opt-in finance-only Telegram runner and adapter for Hermes v0.23.4.

Reuse the Telegram transport, not the general message dispatcher. This is
not an auto-loaded plugin, launcher or replacement for the Lesson 7 fixture.
"""
import asyncio
import logging

from gateway.config import Platform
from gateway.platforms._shared import get_scoped_secret
from gateway.platforms.base import SendResult
from gateway.run_adapters import GatewayAdapterLifecycleMixin
from plugins.platforms.telegram.adapter import TelegramAdapter, telegram_deps_present

from finance_telegram import TelegramSource
from finance_telegram_abacus import AbacusFinanceText
from finance_telegram_conversation import FinanceConversation
from finance_telegram_scope import reply_with_model

log = logging.getLogger(__name__)


def _numeric_id(value):
    return type(value) is int and 0 < value < 2**52


def _validate_owner(owner_id):
    if not _numeric_id(owner_id):
        raise ValueError('Finance scope requires one numeric Telegram owner ID')


def _validate_transport(config):
    if config.home_channel is not None or any(config.extra.get(key) for key in (
            'base_url', 'base_file_url', 'local_mode', 'webhook_url')):
        raise ValueError('Finance scope requires official Bot API polling and no home channel')


class FinanceScopeTelegramAdapter(TelegramAdapter):
    def __init__(self, config, *, owner_id: int, api_key: str | None = None,
                 conversation: FinanceConversation | None = None):
        _validate_owner(owner_id)
        _validate_transport(config)
        super().__init__(config)
        self._finance_owner_id = owner_id
        self._finance_completion = AbacusFinanceText(api_key)
        self._finance_conversation = conversation

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        _validate_transport(self.config)
        if (get_scoped_secret('TELEGRAM_WEBHOOK_URL') or '').strip():
            self._set_fatal_error('invalid_config', 'Finance scope does not support Telegram webhooks', retryable=False)
            return False
        return await super().connect(is_reconnect=is_reconnect)

    async def _start_webhook_mode(self, *args, **kwargs):
        # Fail closed even if the environment changes after the connection preflight.
        raise RuntimeError('Finance scope does not support Telegram webhooks')

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        # Disallow generic sends, including notices and replay of a prior run's responses.
        return SendResult(success=False, error='Finance scope replies only to validated DMs')

    async def _set_status_indicator(self, online: bool) -> None:
        return None  # No bot profile changes during shutdown either.

    def _wire_plugin_handlers(self, native=None):
        # Don't load additional native Telegram handlers into this route.
        return None

    def _start_post_connect_housekeeping(self):
        # No Hermes slash menus, auto-topics or status indicator.
        return None

    def _admit_topic_follow(self, message):
        # The SDK update processor runs before the callback; keep topic/session state out.
        return None

    async def handle_message(self, event):
        # A synthetic or delayed event must never reach the gateway callback.
        return None

    def _register_handlers(self, app):
        from telegram import Update  # pyright: ignore[reportMissingImports]  # Optional Hermes SDK
        from telegram.ext import TypeHandler  # pyright: ignore[reportMissingImports]

        if not isinstance(app.handlers, dict) or app.handlers:
            raise RuntimeError('Finance scope requires an empty Telegram handler table')

        # Every update is routed here instead of the inherited command/media/etc. handlers.
        # A bound callback lets Hermes distinguish a preparation failure from a completed update.
        app.add_handler(TypeHandler(Update, self._receive_finance_update, block=True))

    def _reply_bot(self, app):
        runner = self.gateway_runner
        if (self.has_fatal_error or app is not self._app
                or (runner is not None and runner.adapters.get(Platform.TELEGRAM) is not self)):
            return None
        return self._bot

    async def _receive_finance_update(self, update, context):
        from telegram import Message, Update  # pyright: ignore[reportMissingImports]

        raw = getattr(update, 'message', None)  # Never use effective_message: includes edits and guests.
        if not isinstance(update, Update) or not isinstance(raw, Message):
            return
        sender, chat, text = (getattr(raw, key, None) for key in ('from_user', 'chat', 'text'))
        uid, chat_id = getattr(sender, 'id', None), getattr(chat, 'id', None)
        if (type(uid) is not int or type(chat_id) is not int or uid != self._finance_owner_id or chat_id != uid
                or getattr(sender, 'is_bot', None) is not False or getattr(chat, 'type', None) != 'private'
                or any(getattr(raw, key, None) is not None for key in (
                    'edit_date', 'forward_origin', 'forward_date', 'sender_chat', 'via_bot',
                    'business_connection_id', 'guest_query_id', 'message_thread_id', 'reply_to_message',
                    'external_reply', 'quote')) or type(text) is not str):
            return
        app = context.application
        bot = self._reply_bot(app)
        if bot is None:
            self._fail_update_preparation()
            return
        # Mark handoff before calling the bounded model or the finance engine. No generic dispatch.
        self._accept_update()

        def ready():
            return self._reply_bot(app) is bot

        async def deliver(reply):
            if not ready():
                return None
            async with asyncio.timeout(5):
                sent = await bot.send_message(chat_id=chat_id, text=reply,
                                              parse_mode=None, disable_web_page_preview=True)
            return getattr(sent, 'message_id', None)

        async def deliver_document(content):
            if not ready():
                return None
            async with asyncio.timeout(25):
                sent = await bot.send_document(chat_id=chat_id, document=content, filename='laporan-keuangan.xlsx',
                                               protect_content=True)
            file_id = getattr(getattr(sent, 'document', None), 'file_id', None)
            if getattr(sent, 'chat_id', None) != chat_id or type(file_id) is not str or not file_id:
                return None
            return getattr(sent, 'message_id', None)

        try:
            if self._finance_conversation is not None and not text.lstrip().startswith('/'):
                await self._finance_conversation.reply(
                    TelegramSource(str(uid), str(chat_id), 'dm', text),
                    message_id=getattr(raw, 'message_id', None), message_date=getattr(raw, 'date', None),
                    complete=self._finance_completion.complete, deliver=deliver, ready=ready,
                    scope=app, bot_id=bot.id, deliver_document=deliver_document,
                )
            else:
                await deliver(await reply_with_model(text, self._finance_completion.complete))
        except Exception:
            log.warning('Finance scope reply delivery unverified')


class FinanceScopeGatewayRunner(GatewayAdapterLifecycleMixin):
    """Use Hermes's adapter lifecycle without booting its agent or recovery machinery."""

    _platform_lock_takeover_on_start = False

    def __init__(self, config, *, ledger_path=None):
        enabled = {platform for platform, value in config.platforms.items() if value.enabled}
        if config.multiplex_profiles is not False or enabled != {Platform.TELEGRAM}:
            raise ValueError('Finance scope requires one private profile with only Telegram enabled')
        telegram = config.platforms[Platform.TELEGRAM]
        if 'finance_tester_id' in telegram.extra:
            raise ValueError('Remove the legacy finance_tester_id setting from the private profile')
        owner_id = telegram.extra.get('finance_owner_id')
        _validate_owner(owner_id)
        _validate_transport(telegram)
        self._finance_owner_id = owner_id
        # Only an explicit trusted caller can attach a ledger.
        self._finance_conversation = (FinanceConversation(owner_id, ledger_path)
                                      if ledger_path is not None else None)
        self.config = config
        self.adapters = {}
        self._lifecycle_lock = asyncio.Lock()
        self._telegram_seen_updates: dict[str, float] = {}
        self._telegram_inflight_updates: dict = {}

    def _instantiate_adapter(self, platform, config):
        if platform != Platform.TELEGRAM or not telegram_deps_present():
            return None
        adapter = FinanceScopeTelegramAdapter(config, owner_id=self._finance_owner_id,
                                              api_key=get_scoped_secret('ABACUS_API_KEY'),
                                              conversation=self._finance_conversation)
        # Hermes v0.23.4 polling claims are keyed by bot and update ID. Keep the same
        # maps for this runner: a long completion may outlive a retired adapter's stop.
        adapter._seen_update_ids = self._telegram_seen_updates
        adapter._inflight_update_ids = self._telegram_inflight_updates
        return adapter

    async def start(self) -> bool:
        async with self._lifecycle_lock:
            platform = Platform.TELEGRAM
            current = self.adapters.get(platform)
            if current is not None:
                if current.is_connected:
                    return True
                del self.adapters[platform]
                await self._safe_adapter_disconnect(current, platform)
            adapter = self._create_adapter(platform, self.config.platforms[platform])
            if adapter is None:
                return False
            # Polling can dispatch the first batch from inside connect(). Own the adapter before then.
            self.adapters[platform] = adapter
            connected = False
            try:
                connected = await self._connect_initial_adapter_with_timeout(adapter, platform) and adapter.is_connected
                return connected
            finally:
                if not connected:
                    del self.adapters[platform]
                    await self._safe_adapter_disconnect(adapter, platform)

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            platform = Platform.TELEGRAM
            adapter = self.adapters.pop(platform, None)
            if adapter is not None:
                await self._safe_adapter_disconnect(adapter, platform)
