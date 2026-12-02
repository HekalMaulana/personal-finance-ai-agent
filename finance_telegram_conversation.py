"""Structured finance conversation shared with the disposable offline fixture."""
import asyncio
import json
import re
import sqlite3
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, uuid5

from finance_storage import PONTIANAK, TransactionStore, _add_payload, _amount
from finance_telegram import TelegramSource, _TTL_SECONDS
from finance_telegram_abacus import _ENDPOINT, _completion_request, _completion_text
from finance_telegram_bridge import _owner_id, _unique_object

_CATEGORIES = {'makan': 'Makan', 'transportasi': 'Transportasi', 'belanja': 'Belanja',
               'tagihan': 'Tagihan', 'gaji': 'Gaji', 'bonus': 'Bonus', 'lainnya': 'Lainnya'}
_EXPENSE = frozenset('habis keluar pengeluaran belanja beli bayar biaya pakai'.split())
_INCOME = frozenset('masuk pemasukan terima dapat gaji bonus pendapatan'.split())
_NO_DRAFT = frozenset('tidak belum jangan bukan kalau jika misalnya simulasi contoh'.split())
_REVISION = frozenset('koreksi revisi ralat ganti maksudku harusnya seharusnya sebenarnya'.split())
_SUMMARY = frozenset('berapa total ringkas ringkasan cek'.split())
_ADVICE = frozenset('boros hemat saran analisis'.split())
_WORDS = _EXPENSE | _INCOME | _NO_DRAFT | _REVISION | _SUMMARY | _ADVICE | _CATEGORIES.keys() | set((
    'aku saya ku tadi hari ini baru buat untuk catat mencatat tolong dong ya nih uang rupiah '
    'bulan lalu pengeluaranku pemasukanku arus kas '
    'gimana bagaimana terlalu menurut kamu apa nominal jadi yang'
).split())
_ALIASES = {'makanan': 'makan', 'ojek': 'transportasi', 'bensin': 'transportasi',
            'ongkos': 'transportasi', 'menghabiskan': 'habis', 'membayar': 'bayar',
            'membeli': 'beli', 'pengeluarannya': 'pengeluaran', 'pengeluaran-ku': 'pengeluaranku',
            'gajian': 'gaji', 'nggak': 'tidak', 'enggak': 'tidak', 'gak': 'tidak'}
_AMOUNT = re.compile(r'(?<![\w.,+\-])(?:rp\s*)?([0-9]{1,15}(?:[.,][0-9]{1,3})*)'
                     r'(?:\s*(ribu|rb|juta|jt))?(?!\w|[.,][0-9])')
_CONFIRM = {'iya, simpan', 'iya simpan', 'ya, simpan', 'ya simpan', 'simpan', 'simpan sekarang'}
_CANCEL = {'batal', 'batalkan', 'jangan simpan', 'tidak, batal', 'nggak jadi', 'tidak jadi'}
_UNCLEAR = 'Saya belum bisa memahami permintaan itu. Sebutkan satu transaksi, nominal dan kategori, atau tanyakan ringkasan bulan ini.'
_INSTRUCTIONS = (
    'Klasifikasikan satu kalimat keuangan bahasa Indonesia. Balas hanya satu objek JSON. '
    'Untuk transaksi yang terjadi, respons {"action":"draft","kind":"expense"|"income",'
    '"category":"makan"|"transportasi"|"belanja"|"tagihan"|"gaji"|"bonus"|"lainnya"}. '
    'Pilih kategori hanya jika ada di kalimat; NOMINAL adalah placeholder. '
    'Jika draf aktif dan pengguna meralat satu nominal, respons {"action":"revise_amount"}. '
    'Untuk pertanyaan total arus kas gunakan {"action":"summary","period":"current_month"|"previous_month"}; '
    'untuk evaluasi pengeluaran gunakan format yang sama dengan "action":"advice". '
    'Periode default current_month; previous_month hanya jika pengguna menyebut bulan lalu. '
    'Jika maksud atau kategori tidak jelas, hipotetis, atau di luar cakupan, '
    'gunakan {"action":"clarify"}. Jangan mengonfirmasi atau mengusulkan operasi lain.'
)


def _tokens(text):
    # Project onto a closed vocabulary: no original chat, unknown words, numbers or metadata in the prompt.
    matches = list(_AMOUNT.finditer(text))
    if len(matches) > 1:
        return None
    amount = None
    if matches:
        digits, scale = matches[0].groups()
        if not re.fullmatch(r'[0-9]{1,15}|[0-9]{1,3}(?:\.[0-9]{3}){1,4}', digits):
            return None
        amount = int(digits.replace('.', '')) * {None: 1, 'ribu': 1000, 'rb': 1000,
                                                  'juta': 1000000, 'jt': 1000000}[scale]
        text = _AMOUNT.sub(' NOMINAL ', text)
    words = [_ALIASES.get(word, word) for word in text.replace(',', ' ').rstrip('.!?').split()]
    if not words or any(word != 'NOMINAL' and word not in _WORDS for word in words):
        return None
    return words, amount


def _rupiah(amount):
    return ('-' if amount < 0 else '') + f'Rp{abs(amount):,}'.replace(',', '.')


@dataclass(frozen=True)
class _Draft:
    kind: str
    amount: int
    category: str
    occurred_at: str
    key: str
    expires: float

    def preview(self):
        kind = 'Pengeluaran' if self.kind == 'expense' else 'Pemasukan'
        return (f'{kind} {_rupiah(self.amount)} · {self.category} · {self.occurred_at}. Belum disimpan. '
                'Balas “Iya, simpan” untuk mencatat atau “Batal”.')


class FinanceConversation:
    """Validated finance turns for one owner and one explicitly supplied ledger."""

    def __init__(self, owner_id, ledger_path, *, clock=lambda: datetime.now(PONTIANAK), steady=time.monotonic):
        if not _owner_id(owner_id):
            raise ValueError('Expected a single owner ID')
        self._owner = str(owner_id)
        self._clock = clock
        self._steady = steady
        self._lock = asyncio.Lock()
        self._last_message = 0
        self._draft = None
        self._uncertain = False
        self._scope = None
        self._preview_id = 0
        self._store = TransactionStore(ledger_path, defer_init=True)
        self._reader = TransactionStore(ledger_path, read_only=True)

    async def reply(self, source, *, message_id, complete, message_date=None,
                    deliver=None, ready=lambda: True, scope=None, bot_id=0):
        if (type(source) is not TelegramSource or type(source.user_id) is not str
                or type(source.chat_id) is not str or type(source.chat_type) is not str or source.user_id != self._owner
                or source.chat_id != self._owner or source.chat_type != 'dm'
                or not _owner_id(message_id) or type(source.message_text) is not str
                or not 1 <= len(source.message_text) <= 256
                or not all(c.isprintable() for c in source.message_text)):
            return None
        async with self._lock:
            if not ready() or message_id <= self._last_message:
                return None
            now = self._clock()
            if deliver is not None and (not _owner_id(bot_id) or not isinstance(message_date, datetime)
                    or message_date.utcoffset() is None
                    or not timedelta(0) <= now - message_date < timedelta(seconds=_TTL_SECONDS)):
                return None
            if self._scope is not scope:
                self._scope = scope
                self._draft = None
                self._preview_id = 0
            self._last_message = message_id
            key = str(uuid5(NAMESPACE_URL, f'finance-telegram:{bot_id}:{self._owner}:{message_id}'))
            text = await self._turn(source.message_text.lower().strip(), complete=complete,
                                    occurred_at=message_date or now, key=key,
                                    can_confirm=message_id > self._preview_id, ready=ready)
            if deliver is None:
                self._preview_id = message_id
                return text
            # A draft is only confirmable after the active Bot API client acknowledges its preview.
            pending, self._draft = self._draft, None
            if not ready():
                return None
            preview_id = await deliver(text)
            if pending and _owner_id(preview_id) and preview_id > message_id and ready():
                self._draft, self._preview_id = pending, preview_id
            return None

    async def _turn(self, text, *, complete, occurred_at, key, can_confirm, ready):
        draft, self._draft = self._draft, None
        if draft is not None and not self._steady() < draft.expires:
            draft = None
        decision = text.rstrip('.!')
        if decision in _CONFIRM:
            return self._save(draft) if draft and can_confirm else 'Tidak ada transaksi menunggu konfirmasi.'
        if decision in _CANCEL:
            return 'Draf dibatalkan; tidak disimpan.' if draft else 'Tidak ada transaksi untuk dibatalkan.'
        parsed = _tokens(text)
        if parsed is None:
            return _UNCLEAR
        words, amount = parsed
        sentence = ' '.join(words)
        try:
            async with asyncio.timeout(10):
                context = 'Draf aktif.' if draft else 'Tidak ada draf aktif.'
                punctuation = '?' if '?' in text else '.'
                raw = await complete(f'{context} Kalimat: {sentence}{punctuation}', instructions=_INSTRUCTIONS)
            proposal = json.loads(raw, object_pairs_hook=_unique_object) if raw else None
        except Exception:
            return 'Respons GLM tidak tersedia atau tidak valid. Tidak ada transaksi yang disimpan.'
        if not ready() or type(proposal) is not dict:
            return _UNCLEAR
        action = proposal.get('action')
        terms = set(words)
        if action in ('summary', 'advice') and proposal.keys() == {'action', 'period'} and amount is None:
            previous = 'bulan lalu' in sentence
            if previous and 'bulan ini' in sentence:
                return _UNCLEAR
            period = 'previous_month' if previous else 'current_month'
            intent_words = _SUMMARY if action == 'summary' else _ADVICE
            if terms & intent_words and proposal['period'] == period:
                return self._summary(previous=previous, advice=action == 'advice')
            return _UNCLEAR
        if amount is None or '?' in text or terms & (_NO_DRAFT | {'bulan', 'lalu'}):
            return _UNCLEAR
        if self._uncertain:
            return 'Penyimpanan sebelumnya belum terverifikasi. Jangan kirim ulang transaksi.'
        if action == 'revise_amount' and proposal.keys() == {'action'}:
            if (draft is None or not self._steady() < draft.expires or not terms & _REVISION
                    or terms & (_EXPENSE | _INCOME | _CATEGORIES.keys())):
                return _UNCLEAR
            try:
                amount = _amount(amount)
            except ValueError:
                return _UNCLEAR
            self._draft = replace(draft, amount=amount, expires=self._steady() + _TTL_SECONDS)
            return f'Koreksi {_rupiah(draft.amount)} → {_rupiah(amount)}. {self._draft.preview()}'
        if (action != 'draft' or proposal.keys() != {'action', 'kind', 'category'}
                or type(proposal['kind']) is not str or type(proposal['category']) is not str):
            return _UNCLEAR
        kind, category = proposal['kind'], proposal['category']
        indicated = {kind for kind, signals in (('expense', _EXPENSE), ('income', _INCOME)) if terms & signals}
        if indicated != {kind} or terms & _REVISION or (terms & _CATEGORIES.keys()) != {category}:
            return _UNCLEAR
        now = occurred_at.astimezone(PONTIANAK).isoformat(timespec='microseconds')
        try:
            kind, amount, category, _, now = _add_payload(kind, amount, _CATEGORIES[category], None, now)
        except ValueError:
            return _UNCLEAR
        self._draft = _Draft(kind, amount, category, now, key, self._steady() + _TTL_SECONDS)
        return self._draft.preview()

    def _summary(self, *, previous, advice):
        end = self._clock().astimezone(PONTIANAK).date()
        if previous:
            end = end.replace(day=1) - timedelta(days=1)
        start = end.replace(day=1)
        period = f'{start} s.d. {end} (WIB)'
        try:
            result = self._reader.cash_flow(start_date=start.isoformat(), end_date=end.isoformat())
        except (OSError, sqlite3.Error, ValueError):
            return 'Ringkasan ledger tidak tersedia.'
        if not result.transaction_count:
            return f'Belum ada transaksi tercatat pada {period}.'
        summary = (f'{period}. Pengeluaran {_rupiah(result.total_expense)}; '
                   f'pemasukan {_rupiah(result.total_income)}. Arus kas bersih (pemasukan − pengeluaran): '
                   f'{_rupiah(result.net_cash_flow)}. Ini bukan saldo rekening.')
        if not advice:
            return summary
        if not result.total_income:
            tip = 'Tidak ada pemasukan tercatat. Lengkapi catatan pemasukan sebelum membandingkan.'
        elif result.net_cash_flow < 0:
            tip = 'Arus kas tercatat defisit. Utamakan kebutuhan pokok dan tinjau pengeluaran yang dapat ditunda.'
        else:
            tip = 'Pengeluaran tercatat tidak melebihi pemasukan. Pisahkan kebutuhan pokok dan pengeluaran opsional.'
        return summary + ' ' + tip + ' Angka ini belum cukup untuk menyimpulkan boros.'

    def _save(self, draft):
        payload = {'transaction_type': draft.kind, 'amount_rupiah': draft.amount, 'category': draft.category,
                   'occurred_at': draft.occurred_at, 'description': None}
        try:
            prepared = self._store.prepare_add(**payload, idempotency_key=draft.key)
            self._store.commit_add(operation_id=prepared['operation_id'])
        except (OSError, sqlite3.Error, ValueError):
            pass  # A failed acknowledgement is not proof that the write failed.
        try:
            status = self._reader.operation_status(idempotency_key=draft.key)
        except (OSError, sqlite3.Error, ValueError):
            status = None
        if status and status['status'] == 'committed' and status['payload'] == payload:
            record = status['transaction']
            if (record and record['idempotency_key'] == draft.key
                    and all(record[field] == value for field, value in payload.items())):
                return (f'Transaksi tersimpan: {_rupiah(draft.amount)} · {draft.category} · '
                        f'{draft.occurred_at}. ID: {record["id"]}.')
        self._uncertain = True
        return f'Penyimpanan tidak terverifikasi. Jangan kirim ulang. Referensi: {draft.key}.'


class FictionalFinanceConversation:
    """Always creates a disposable ledger and uses an offline provider double."""

    def __init__(self, owner_id, post, **clocks):
        self._post = post
        self._temp = TemporaryDirectory(prefix='finance-conversation-')
        self.ledger_path = Path(self._temp.name).resolve() / 'fictional.db'
        try:
            self._conversation = FinanceConversation(owner_id, self.ledger_path, **clocks)
            TransactionStore(self.ledger_path)
        except Exception:
            self._temp.cleanup()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._temp.cleanup()

    async def reply(self, source, *, message_id):
        async def complete(prompt, *, instructions):
            return _completion_text(await self._post(_ENDPOINT, _completion_request(prompt, instructions)))

        reply = await self._conversation.reply(source, message_id=message_id, complete=complete)
        return f'Simulasi — data fiktif. {reply}' if reply is not None else None
