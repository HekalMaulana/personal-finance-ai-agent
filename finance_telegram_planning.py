"""Validated planning operations over the existing Financial Engine stores."""
import sqlite3
from dataclasses import dataclass


from finance_budgets import BudgetStore
from finance_emergency import EmergencyFundStore
from finance_savings import SavingsStore
from finance_storage import StaleVersion, _amount
from finance_telegram_language import MAKASSAR
from finance_telegram_reads import _period, rupiah

PLANNING_ACTIONS = ('budget', 'budget_set', 'emergency', 'savings')
_REASON = 'Penyesuaian yang diminta pengguna melalui Telegram'
_ENGINE_ERRORS = (OSError, sqlite3.Error, ValueError, LookupError)


@dataclass(frozen=True)
class BudgetChange:
    period: str
    category: str
    amount: int
    key: str
    expires: float
    version: int | None
    previous: int | None

    def preview(self):
        old = 'belum ada' if self.previous is None else rupiah(self.previous)
        return (f'Anggaran {self.category} {self.period} (WITA): {old} → {rupiah(self.amount)}. '
                'Belum disimpan. Kalau sudah pas, bilang “Iya, simpan” atau “Batal”.')

    def commit(self, path):
        store = BudgetStore(path)
        lookup = {'period': self.period, 'category': self.category}
        stale = False
        try:
            if self.version is None:
                store.create_budget(**lookup, amount_rupiah=self.amount, idempotency_key=self.key)
            else:
                store.update_budget(**lookup, amount_rupiah=self.amount, idempotency_key=self.key,
                                    expected_version=self.version, confirmed=True, reason=_REASON)
        except StaleVersion:
            stale = True
        except _ENGINE_ERRORS:
            pass  # Check the journal even if the engine's acknowledgement was lost.
        try:
            row = next((r for r in store.budget_history(**lookup) if r.idempotency_key == self.key), None)
        except _ENGINE_ERRORS:
            row = None
        expected = (0 if self.version is None else self.version + 1, self.amount, self.previous,
                    None if self.version is None else _REASON)
        if row and (row.version, row.amount_rupiah, row.previous_amount_rupiah, row.reason) == expected:
            return f'Anggaran tersimpan: {self.category} {self.period} · {rupiah(self.amount)}.', True
        if stale:
            return 'Anggaran berubah setelah pratinjau. Lihat anggaran terbaru sebelum mengonfirmasi lagi.', True
        return f'Penyimpanan anggaran tidak terverifikasi. Jangan kirim ulang. Referensi: {self.key}.', False


def _money(value):
    return 'belum dicatat' if value is None else rupiah(value)


def planning(path, proposal, current, text, today, categories, key, expires):
    action = proposal['action']
    fields = set(proposal) - {'action'}
    if current.other_date or current.fraction is not None:
        raise ValueError('Ambiguous input')
    if action in ('budget', 'budget_set'):
        if action == 'budget_set':
            valid = fields == {'period', 'category', 'amount'} and list(current.amounts) == [proposal['amount']]
        else:
            valid = fields in ({'period'}, {'period', 'category'}) and not current.amounts
        if not valid:
            raise ValueError('Invalid budget proposal')
        category = proposal.get('category')
        if category is not None and (type(category) is not str or category not in categories):
            raise ValueError('Invalid budget category')
        window = _period(proposal['period'], current, text, today, None)
        if window.unit != 'month':
            return 'Anggaran dihitung per bulan. Bulan mana yang mau kamu cek?', None
        month = str(window.start)[:7]
        store = BudgetStore(path)
        category = categories.get(category) if category is not None else None
        if action == 'budget_set':
            if category is None or window.start < today.replace(day=1):
                return 'Untuk mengatur anggaran, sebutkan kategori dan gunakan bulan berjalan.', None
            previous = store.get_budget(period=month, category=category)
            amount = _amount(current.amounts[proposal['amount']])
            if previous and previous.amount_rupiah == amount:
                return 'Anggarannya sudah sebesar itu. Tidak ada perubahan.', None
            change = BudgetChange(month, category, amount, key, expires, None if previous is None else previous.version,
                                  None if previous is None else previous.amount_rupiah)
            return change.preview(), change
        rows = store.budget_summary(period=month, category=category, calendar_zone=MAKASSAR)
        if not rows:
            return f'Belum ada anggaran yang cocok untuk {month} (WITA).', None
        lines = [f'{row.category}: terpakai {rupiah(row.spent_rupiah)} dari {rupiah(row.amount_rupiah)}, '
                 + (f'sisa {rupiah(row.remaining_rupiah)}.' if row.remaining_rupiah >= 0
                    else f'lewat {rupiah(-row.remaining_rupiah)}.') for row in rows[:8]]
        lines.append('Kalau perlu mengurangi belanja, prioritaskan kebutuhan pokok dan tagihan wajib.')
        return f'Anggaran {month} (WITA) · {min(8, len(rows))} dari {len(rows)} pos:\n' + '\n'.join(lines), None
    if fields or current.amounts or current.dates or current.relative:
        raise ValueError('Only the current planning snapshot is supported')
    if action == 'emergency':
        fund = EmergencyFundStore(path).summary()
        parts = [f'Dana darurat: alokasi {_money(fund.balance_rupiah)}; target {_money(fund.target_rupiah)}.']
        if fund.coverage_months is not None:
            parts.append(f'Cukup untuk sekitar {fund.coverage_months:.1f} bulan kebutuhan pokok.')
        if fund.shortfall_rupiah is not None:
            parts.append(f'Kekurangan {rupiah(fund.shortfall_rupiah)}.')
        parts.append('Alokasi ini berasal dari catatanmu, bukan saldo bank.')
        return ' '.join(parts), None
    if action == 'savings':
        goals = SavingsStore(path).list_goals()
        if not goals:
            return 'Belum ada target tabungan tercatat.', None
        lines = [f'{goal["name"]}: alokasi {_money(goal["balance_rupiah"])} dari {rupiah(goal["target_rupiah"])}'
                 + (f', tenggat {goal["due_date"]}' if goal['due_date'] else '') + '.' for goal in goals[:8]]
        return (f'Target tabungan · {min(8, len(goals))} dari {len(goals)}:\n' + '\n'.join(lines)
                + '\nIni alokasi yang dicatat, bukan saldo bank.'), None
    raise ValueError('Unknown planning action')
