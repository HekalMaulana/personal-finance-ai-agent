"""Read-only queries and grounded replies; no ledger content is sent to GLM."""
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime

from finance_telegram_language import MAKASSAR, Period, relative_period

PERIOD_ACTIONS = ('summary', 'history', 'archive_history', 'advice', 'largest', 'reduce', 'capacity', 'cut', 'followup')


def rupiah(amount):
    return ('-' if amount < 0 else '') + f'Rp{abs(amount):,}'.replace(',', '.')


@dataclass(frozen=True)
class PaydayInputs:
    balance: int | None = None
    needs: int | None = None
    payday: date | None = None

    def check(self, proposal, current, today):
        if (proposal.keys() - {'action', 'balance', 'needs', 'payday'} or current.other_date
                or current.fraction is not None):
            raise ValueError('Invalid payday proposal')
        slots = [proposal[field] for field in ('balance', 'needs') if field in proposal]
        if (any(type(slot) is not str for slot in slots) or len(slots) != len(set(slots))
                or set(slots) != set(current.amounts)):
            raise ValueError('Unmatched amounts')
        when = self.payday
        if 'payday' in proposal or current.dates or current.relative:
            spec = proposal.get('payday')
            if spec not in ('today', 'tomorrow') and (type(spec) is not str or spec not in current.dates):
                raise ValueError('Unmatched payday')
            when = _period(spec, current, current.text, today, None).start
        if when and when < today:
            when = None
        return PaydayInputs(current.amounts[proposal['balance']] if 'balance' in proposal else self.balance,
                            current.amounts[proposal['needs']] if 'needs' in proposal else self.needs, when)

    def result(self):
        if self.balance is None or self.needs is None or self.payday is None:
            missing = [label for value, label in ((self.balance, 'berapa uang yang bisa dipakai sekarang'),
                (self.payday, 'kapan gajian'), (self.needs, 'berapa kebutuhan wajib sampai saat itu')) if value is None]
            return 'Catatan arus kas bukan saldo. Untuk menghitungnya, beri tahu ' + '; '.join(missing) + '?', False
        remaining = self.balance - self.needs
        status = f'masih ada {rupiah(remaining)}' if remaining >= 0 else f'masih kurang {rupiah(-remaining)}'
        return (f'Untuk kebutuhan yang kamu sebut sampai {self.payday} (WITA), {status}. '
                f'Hitungannya: {rupiah(self.balance)} − {rupiah(self.needs)} = {rupiah(remaining)}. '
                'Ini perkiraan dari angka yang kamu berikan, belum termasuk biaya lain.'), True


def _period(spec, current, text, today, previous):
    if current.other_date:
        raise ValueError('Ambiguous calendar')
    if current.dates:
        slots = list(current.dates)
        if current.relative or (spec != slots and (len(slots) != 1 or spec != slots[0])):
            raise ValueError('Unmatched dates')
        start, end = current.dates[slots[0]], current.dates[slots[-1]]
        if start > end:
            raise ValueError('Reversed dates')
        return Period(start, end, 'day' if start == end else 'range')
    if type(spec) is not str or (current.relative and current.relative != {spec}):
        raise ValueError('Unmatched calendar')
    earlier = re.search(r'\b(?:(hari|minggu|bulan|periode)\s+)?sebelumnya\b', text)
    if spec in ('same', 'earlier'):
        if not previous or (spec == 'earlier' and not earlier) or (spec == 'same' and earlier):
            raise ValueError('Missing prior period')
        units = {'hari': 'day', 'minggu': 'week', 'bulan': 'month'}
        if earlier and earlier[1] in units and previous.unit != units[earlier[1]]:
            raise ValueError('Prior window differs')
        return previous if spec == 'same' else previous.preceding()
    if not current.relative and (spec != 'current_month' or earlier):
        raise ValueError('Ungrounded period')
    return relative_period(spec, today)


def period_query(reader, proposal, current, text, today, previous, categories):
    action = proposal['action']
    expected = {'action', 'period'} | ({'category', 'fraction'} if action == 'cut' else set())
    if (proposal.keys() != expected or current.amounts or current.transaction_id or current.item is not None
            or (current.fraction is not None and action != 'cut')):
        raise ValueError('Invalid query')
    category, fraction = None, None
    if action == 'cut':
        category = proposal['category']
        fraction = current.fraction
        if type(category) is not str or category not in categories or proposal['fraction'] != 'PORSI' or not fraction:
            return 'Yang mau dikurangi pengeluaran apa, dan berapa porsinya?', None
        category = categories[category]
    if action == 'followup':
        if not previous or previous[0] == 'cut':
            return 'Ringkasan atau pengeluaran apa yang mau dibandingkan?', None
        action = previous[0]
    period = _period(proposal['period'], current, text, today, previous[1] if previous else None)
    bounds = {'start_date': str(period.start), 'end_date': str(period.end), 'calendar_zone': MAKASSAR}
    label = f'{period.start} s.d. {period.end} (WITA)'
    if period.end > today:
        return f'{label} mencakup tanggal yang belum lewat. Catatan transaksi tidak bisa memprediksi masa depan.', None
    try:
        if action in ('history', 'archive_history'):
            archived = action == 'archive_history'
            rows = reader.list_transactions(**bounds, archived=archived)
            lines = [f'{datetime.fromisoformat(row.occurred_at).astimezone(MAKASSAR).date()} · '
                     f'{"Masuk" if row.transaction_type == "income" else "Keluar"} {rupiah(row.amount_rupiah)}'
                     f' · {row.category}' + (f' · {row.description[:80]}' if row.description else '') + f' · ID {row.id}'
                     for row in reversed(rows[-8:])]
            source = 'di arsip' if archived else 'aktif'
            response = f'{label}: tidak ada transaksi {source}.' if not lines else (
                f'{label}: {len(lines)} terbaru dari {len(rows)} transaksi {source}.\n' + '\n'.join(lines))
        elif action in ('largest', 'reduce', 'cut'):
            response = _spending(action, label, reader.spending_by_category(**bounds), category, fraction)
        else:
            response = _cash(action, label, reader.cash_flow(**bounds))
    except (OSError, sqlite3.Error, ValueError):
        return 'Saya belum bisa membaca catatan keuangan. Coba lagi nanti.', None
    return response, (action, period)


def _spending(action, label, totals, category, fraction):
    if action == 'cut':
        actual = next((value for name, value in totals if name.casefold() == category.casefold()), None)
        if actual is None:
            return f'Tidak ada pengeluaran {category} tercatat pada {label}.'
        saving = actual * fraction // 100
        return (f'Simulasi {label}: {category} tercatat {rupiah(actual)}. '
                f'Kalau dikurangi {fraction}%: {rupiah(actual)} × {fraction}% = hemat {rupiah(saving)} '
                '(dibulatkan ke bawah). Berlaku jika belanja lain tidak ikut naik.')
    if not totals:
        return f'Tidak ada pengeluaran tercatat pada {label}.'
    top = '; '.join(f'{name} {rupiah(value)}' for name, value in totals[:3])
    tip = (' Cek apakah ada bagian yang bisa ditunda, diganti lebih murah, atau dikurangi frekuensinya. '
           'Jaga kebutuhan pokok dan tagihan wajib dulu.') if action == 'reduce' else ''
    return f'Pengeluaran terbesar {label}: {top}.' + tip


def _cash(action, label, result):
    if not result.transaction_count:
        return f'Belum ada transaksi tercatat pada {label}.'
    summary = (f'{label}. Pengeluaran {rupiah(result.total_expense)}; '
               f'pemasukan {rupiah(result.total_income)}. Arus kas bersih (pemasukan − pengeluaran): '
               f'{rupiah(result.net_cash_flow)}. Ini bukan saldo rekening.')
    if action == 'capacity':
        if not result.total_income or result.net_cash_flow <= 0:
            return summary + ' Belum ada surplus tercatat yang bisa dijadikan patokan menabung.'
        return summary + (' Kalau catatan lengkap, surplus itu batas atas kasar, bukan target pasti. '
                          'Sisihkan dulu tagihan yang belum dibayar dan alokasi lain.')
    if action != 'advice':
        return summary
    if not result.total_income:
        tip = 'Tidak ada pemasukan tercatat. Lengkapi catatan pemasukan sebelum membandingkan.'
    elif result.net_cash_flow < 0:
        tip = 'Arus kas tercatat defisit. Utamakan kebutuhan pokok dan tinjau pengeluaran yang dapat ditunda.'
    else:
        tip = 'Pengeluaran tercatat tidak melebihi pemasukan. Pisahkan kebutuhan pokok dan pengeluaran opsional.'
    return summary + ' ' + tip + ' Angka ini belum cukup untuk menyimpulkan boros.'
