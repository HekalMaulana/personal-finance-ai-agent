"""Closed finance grammar; only canonical education/scenario prompts can reach completion."""
import re
from collections.abc import Awaitable, Callable

_REFUSAL = 'Di luar cakupan. Saya hanya menangani keuangan pribadi. Ketik /finance bantuan.'
_LOCAL = ('Permintaan keuangan dikenali, tetapi akses ledger Telegram belum aktif. '
          'Gunakan CLI lokal untuk ledger uji fiktif; tidak ada data yang dibaca, disimpan, atau diekspor.')
_HELP = ('Simulasi — data fiktif saja. Gunakan Rupiah bulat tanpa pemisah:\n'
         '/finance arus-kas <pemasukan> <pengeluaran>\n'
         '/finance anggaran <pagu> <realisasi>\n'
         '/finance dana-darurat <pengeluaran-esensial-bulanan> <bulan>\n'
         '/finance target-tabungan <target> <saldo> <setoran-bulanan>')
_TOPICS = {'arus-kas': 'arus kas pribadi', 'anggaran': 'anggaran bulanan',
           'dana-darurat': 'dana darurat', 'target-tabungan': 'target tabungan'}
_EDUCATION = {f'/finance edukasi {name}': title for name, title in _TOPICS.items()}
_ANALYSIS_PREFIX = '/finance analisis '
_UNAVAILABLE = 'Respons GLM saat ini tidak tersedia.'
_NOT_SAVED = 'Tidak ada data yang disimpan ke ledger.'
_LEDGER_REQUESTS = frozenset({
    'catat pemasukan', 'catat pengeluaran', 'baca ringkasan transaksi', 'buat anggaran',
    'kelola target tabungan', 'minta analisis keuangan', 'buat laporan excel',
    '/finance catat', '/finance ringkasan', '/finance anggaran', '/finance dana-darurat',
    '/finance tabungan', '/finance target-tabungan', '/finance excel',
})
_AMOUNT = r'([0-9]{1,15})'
_SIMULATION = re.compile(
    rf'/finance (arus-kas|anggaran|dana-darurat|target-tabungan) {_AMOUNT} {_AMOUNT}(?: {_AMOUNT})?'
)


def _normalized(text: str) -> str:
    return text.lower() if type(text) is str and len(text) <= 128 and text.isascii() else ''


def _simulation(text: str) -> tuple[str, str, str] | None:
    match = _SIMULATION.fullmatch(text)
    if match is None:
        return None
    kind, first, second, third = match.groups()
    if (kind == 'target-tabungan') != (third is not None):
        return None
    a, b = int(first), int(second)

    def rupiah(amount):
        return ('-' if amount < 0 else '') + f'Rp{abs(amount):,}'.replace(',', '.')

    if kind == 'arus-kas':
        result = f'Arus kas bersih = {rupiah(a)} − {rupiah(b)} = {rupiah(a - b)}.'
        fact = 'Arus kas defisit' if a < b else 'Arus kas surplus' if a > b else 'Arus kas impas'
    elif kind == 'anggaran':
        result = f'Sisa pagu = {rupiah(a)} − {rupiah(b)} = {rupiah(a - b)}.'
        fact = ('Pengeluaran melampaui pagu' if b > a else 'Pengeluaran di bawah pagu'
                if b < a else 'Pengeluaran tepat pada pagu')
    elif kind == 'dana-darurat':
        if not 1 <= b <= 120:
            return None
        result = f'Target dana darurat = {rupiah(a)}/bulan × {b} bulan = {rupiah(a * b)}.'
        horizon = 'horizon pendek' if b < 3 else 'horizon menengah' if b <= 6 else 'horizon panjang'
        fact = f'Target dana darurat memakai {horizon}' if a else 'Asumsi pengeluaran esensial nol perlu ditinjau'
    else:
        assert third is not None  # Guaranteed by the input grammar above.
        contribution = int(third)
        if not contribution:
            return None
        remaining = max(0, a - b)
        months = (remaining + contribution - 1) // contribution
        result = (f'Sisa = maks(0, {rupiah(a)} − {rupiah(b)}) = {rupiah(remaining)}. '
                  f'Estimasi = {rupiah(remaining)} ÷ {rupiah(contribution)}/bulan, '
                  f'dibulatkan ke atas: {months} bulan tanpa bunga atau penarikan.')
        fact = ('Target sudah tercapai' if not remaining else 'Estimasi tercapai dalam setahun'
                if months <= 12 else 'Estimasi membutuhkan lebih dari setahun')
    return kind, result, fact


def reply_for_text(text: str) -> str:
    """Local-only help, refusal, and deterministic fictional calculations."""
    text = _normalized(text)
    if text in ('/start', '/finance', '/finance bantuan'):
        return (_HELP + '\n\nEdukasi via Abacus.AI:\n' + '\n'.join(_EDUCATION)
                + '\nAnalisis via Abacus.AI: sisipkan analisis setelah /finance, misalnya '
                '/finance analisis arus-kas 5000000 3500000. Jangan kirim data keuangan asli.\n'
                'Untuk operasi ledger atau laporan Excel, gunakan CLI lokal.')
    if text in _LEDGER_REQUESTS:
        return _LOCAL
    scenario = _simulation(text)
    if scenario is not None:
        return f'Simulasi — data fiktif. {scenario[1]} {_NOT_SAVED}'
    return _REFUSAL


async def reply_with_model(text: str, complete: Callable[[str], Awaitable[str | None]]) -> str:
    """Allowlist before calling GLM; never pass verbatim chat text or an operation to it."""
    text = _normalized(text)
    topic = _EDUCATION.get(text)
    if topic is not None:
        generated = await complete(f'Jelaskan konsep {topic} secara umum. Beri satu contoh fiktif sederhana.')
        return f'Edukasi — {generated}' if generated else _UNAVAILABLE
    if text.startswith(_ANALYSIS_PREFIX):
        scenario = _simulation('/finance ' + text[len(_ANALYSIS_PREFIX):])
        if scenario is not None:
            kind, result, fact = scenario
            generated = await complete(
                f'Topik: {_TOPICS[kind]}. Ringkasan kualitatif skenario fiktif: {fact}. '
                'Berikan interpretasi singkat dan satu saran tanpa menebak nominal atau mengulang perhitungan.'
            )
            explanation = f'Interpretasi GLM: {generated}' if generated else _UNAVAILABLE
            return f'Simulasi — data fiktif. {result}\n\n{explanation}\n\n{_NOT_SAVED}'
    return reply_for_text(text)
