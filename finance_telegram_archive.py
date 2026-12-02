"""Owner-confirmed operations on stored transactions."""
import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime

from finance_storage import ArchiveLimit, ArchivePreview, ArchiveScope, StaleVersion, Transaction
from finance_telegram_language import MAKASSAR
from finance_telegram_reads import _period, rupiah

# Destructive scope has a distinct approval; never let generic save or model output approve it.
CONSENT = re.compile(r'(?:(?:iya|ya|oke|inggih|tolong|silakan|lanjut)[, ]+)*'
                     r'(arsip(?:kan)?|hapus(?:kan)?|pulihkan|kembalikan|balikin)'
                     r'(?: (?:aja|saja|haja|ya|semua|semuanya|yang tadi|sekarang))*')
_SCOPE_QUESTION = ('Saya hanya bisa mengarsipkan satu transaksi berdasarkan ID, atau pengeluaran pada periode tertentu. '
                   'Yang mana yang mau kamu arsipkan?')
_ALL = re.compile(r'\b(?:semua(?:nya)?|seluruh(?:nya)?|keseluruhan(?:nya)?)\b')
_CORRECTION_REASON = 'Koreksi dikonfirmasi oleh pemilik melalui Telegram'


def transaction_line(row):
    day = datetime.fromisoformat(row.occurred_at).astimezone(MAKASSAR).date()
    kind = 'Pengeluaran' if row.transaction_type == 'expense' else 'Pemasukan'
    detail = f' · {row.description[:80]}' if row.description else ''
    return f'{kind} {rupiah(row.amount_rupiah)} · {row.category}{detail} · {day} (WITA)'


@dataclass(frozen=True)
class SavedCorrection:
    before: Transaction
    version: int
    changes: dict
    key: str
    expires: float

    def preview(self):
        return (f'Koreksi transaksi {self.before.id} (versi {self.version}):\n'
                f'Sebelum: {transaction_line(self.before)}\n'
                f'Sesudah: {transaction_line(replace(self.before, **self.changes))}\n'
                'Catatannya belum berubah. Bila sudah pas, bilang “Iya, koreksi” atau “Batal”.')

    def commit(self, writer, reader):
        tid = self.before.id
        try:
            writer.correct_transaction(tid, expected_version=self.version, changes=self.changes,
                                       reason=_CORRECTION_REASON, idempotency_key=self.key)
        except StaleVersion:
            return 'Catatannya berubah sejak pratinjau. Minta pratinjau baru dulu; koreksi ini belum disimpan.', True
        except (OSError, sqlite3.Error, ValueError, LookupError):
            pass
        try:
            _, revisions = reader.transaction_history(tid)
        except (OSError, sqlite3.Error, ValueError, LookupError):
            revisions = []
        after = replace(self.before, **self.changes)
        if any((row.idempotency_key, row.version, row.reason, row.before, row.after)
               == (self.key, self.version + 1, _CORRECTION_REASON, self.before, after) for row in revisions):
            return f'Koreksi tersimpan: {transaction_line(after)}. ID: {tid}.', True
        return f'Hasil koreksi belum terverifikasi. Jangan ulangi dulu. Referensi: {self.key}.', False


@dataclass(frozen=True)
class ArchiveChange:
    selection: ArchivePreview
    key: str
    expires: float

    def preview(self):
        scope = self.selection.scope
        if scope.transaction_id:
            row = self.selection.rows[0][0]
            day = datetime.fromisoformat(row.occurred_at).astimezone(MAKASSAR).date()
            kind = 'pengeluaran' if row.transaction_type == 'expense' else 'pemasukan'
            detail = f' · {row.description[:80]}' if row.description else ''
            label = f'1 {kind} · {day} (WITA) · {row.category}{detail}. ID: {row.id}'
        else:
            period = scope.start_date if scope.start_date == scope.end_date else f'{scope.start_date} s.d. {scope.end_date}'
            label = f'{len(self.selection.rows)} pengeluaran, seluruh pengeluaran aktif pada {period} (WITA)'
        total = rupiah(self.selection.total_rupiah)
        if scope.restore:
            return f'{label}. Total {total}. Mau dikembalikan ke catatan aktif? Belum berubah. Bilang “Iya, pulihkan” atau “Batal”.'
        return (f'Ada {label}. Total {total}. Mau keluarkan dari catatan aktif? '
                'Belum diarsipkan dan datanya nanti masih bisa dipulihkan. Bilang “Iya, arsipkan” atau “Batal”.')

    def commit(self, writer, reader):
        try:
            writer.commit_archive(self.selection, idempotency_key=self.key)
        except StaleVersion:
            return 'Catatannya berubah sejak pratinjau. Belum ada perubahan dari permintaan ini. Minta pratinjau baru dulu.', True
        except (OSError, sqlite3.Error, ValueError):
            pass  # A lost acknowledgement does not prove the operation failed.
        try:
            verified = reader.verify_archive(self.selection, idempotency_key=self.key)
        except (OSError, sqlite3.Error, ValueError):
            verified = False
        if not verified:
            return f'Hasilnya belum terverifikasi. Jangan ulangi dulu. Referensi: {self.key}.', False
        count = len(self.selection.rows)
        if self.selection.scope.restore:
            return '1 transaksi dipulihkan ke catatan aktif.', True
        return (f'{count} transaksi diarsipkan. Tidak masuk lagi ke catatan aktif. '
                'Bilang “lihat arsip” untuk menemukan ID yang ingin dipulihkan.'), True

    def matches_consent(self, verb, decision):
        scope = self.selection.scope
        restoring = verb in ('pulihkan', 'kembalikan', 'balikin')
        return restoring == scope.restore and not (scope.transaction_id and _ALL.search(decision))


def propose_archive(reader, proposal, current, text, today, query, key, expires):
    restore = proposal['action'] == 'restore'
    if current.amounts or current.item is not None or current.fraction is not None or current.other_date:
        return _SCOPE_QUESTION, None
    if re.search(r'\b(?:database|ledger|sqlite|file)\b', text):
        return 'Saya tidak bisa menghapus database atau file. Saya hanya bisa mengarsipkan transaksi dengan ID atau periode tertentu.', None
    if proposal.keys() == {'action', 'transaction'} and proposal['transaction'] == 'ID_TRANSAKSI_SLOT':
        if not current.transaction_id or current.relative or current.dates:
            return 'Bisa kirim satu ID transaksi dari riwayat atau arsipnya?', None
        scope = ArchiveScope(transaction_id=current.transaction_id, restore=restore, calendar_zone=MAKASSAR)
    elif restore:
        return 'Transaksi mana yang mau dipulihkan? Minta lihat arsip, lalu kirim satu ID dari daftar itu.', None
    elif proposal.keys() == {'action', 'period'} and not current.transaction_id:
        spec = proposal['period']
        if not (current.relative or current.dates or (spec == 'same' and query and _ALL.search(text))):
            return _SCOPE_QUESTION, None
        try:
            period = _period(spec, current, text, today, query[1] if query else None)
        except (ValueError, OverflowError):
            return 'Periode mana yang mau diarsipkan? Sebutkan hari atau rentang tanggalnya.', None
        if period.end > today:
            return 'Periode itu mencakup tanggal yang belum lewat. Mau arsipkan sampai tanggal berapa?', None
        scope = ArchiveScope(start_date=str(period.start), end_date=str(period.end), calendar_zone=MAKASSAR)
    else:
        return _SCOPE_QUESTION, None
    try:
        selection = reader.preview_archive(scope)
    except ArchiveLimit:
        return 'Terlalu banyak pengeluaran untuk sekali arsip. Bisa pilih periode yang lebih pendek?', None
    except ValueError:
        return 'ID atau tanggalnya belum valid. Bisa cek lagi di riwayat?', None
    except (OSError, sqlite3.Error):
        return 'Catatannya belum bisa dibuka. Belum ada yang diubah.', None
    if not selection.rows:
        return ('Tidak ada transaksi arsip dengan ID itu.' if restore else
                'Nggak ada transaksi aktif yang cocok. Tidak ada yang diarsipkan.'), None
    change = ArchiveChange(selection, key, expires)
    return change.preview(), change
