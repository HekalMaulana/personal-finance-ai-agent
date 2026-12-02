"""Local calendar and numeric evidence for the Telegram intent classifier."""
import re
from dataclasses import dataclass
from datetime import date, timedelta, timezone
from decimal import Decimal

from finance_storage import _amount

MAKASSAR = timezone(timedelta(hours=8), 'Asia/Makassar')
BATCH_LIMIT = 6

_UNITS = dict(zip('nol satu dua tiga empat lima enam tujuh delapan sembilan'.split(), range(10)))
_SCALES = {'ribu': 1000, 'rb': 1000, 'k': 1000, 'juta': 10**6, 'jt': 10**6,
           'miliar': 10**9, 'milyar': 10**9}
_SINGLE = {'seribu': 1000, 'sejuta': 10**6, 'semiliar': 10**9, 'semilyar': 10**9}
_WORDS = _UNITS.keys() | _SCALES.keys() | _SINGLE.keys() | {
    'sepuluh', 'sebelas', 'seratus', 'belas', 'puluh', 'ratus', 'setengah',
}
_DIGITS = r'[0-9]+(?:[.,][0-9]+)*'
_TOKEN = _DIGITS + '|' + '|'.join(sorted(_WORDS, key=lambda word: (-len(word), word)))
_NUMBER = re.compile(rf'(?<!\w)(?:rp\.?\s*)?(?:{_TOKEN})(?:(?:\s+|(?<=[0-9]))(?:{_TOKEN}))*'
                     r'(?!\w|[.,][0-9])')
_TOKENS = re.compile(_TOKEN)
_SENSITIVE = re.compile(
    r'@|\b(?:https?://|www\.|sk-|gh[pousr]_|github_pat_|bearer\s+)|\btoken\b(?!\s+listrik\b)|'
    r'\b(?:kredensial|password|passphrase|kata\s+sandi|api[ _-]?key|otp|pin|nik|ktp|'
    r'email|alamat\s+rumah|nama\s+lengkap|telegram\s+id|(?:nomor|no\.?)\s+(?:rekening|hp|telepon|kartu))\b'
)
_TRANSACTION_REF = re.compile(r'(?<![\w-])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![\w-])')
_ITEM_REF = re.compile(r'\b(?:nomor\s+|no\.?\s+|ke-)([1-9][0-9]?)\b(?![.,][0-9])')
_TOOL_COMMAND = re.compile(r'\b(?:jalankan|eksekusi|run)\s+(?:shell|sql|terminal|command)\b')
_RELATIVE = {'hari ini': 'today', 'kemarin': 'yesterday', 'kemaren': 'yesterday', 'besok': 'tomorrow',
             'minggu ini': 'current_week', 'minggu lalu': 'previous_week', 'pekan ini': 'current_week',
             'pekan lalu': 'previous_week',
             'bulan ini': 'current_month', 'bulan lalu': 'previous_month'}
_MONTHS = 'januari februari maret april mei juni juli agustus september oktober november desember'.split()
_DATE = re.compile(r'(?<!\w)(?:[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}|'
                   r'[0-9]{1,2}/[0-9]{1,2}(?:/[0-9]{2,4})?|'
                   r'[0-9]{1,2}\s+(?:' + '|'.join(_MONTHS) + r')(?:\s+[0-9]{4})?)(?!\w)')
_RELATIVE_DATE = re.compile(r'\b(?:' + '|'.join(_RELATIVE) + r')\b')
_OTHER_DATE = re.compile(r'\b(?:lusa|(?:hari|minggu|pekan|bulan|tahun)\s+(?:lalu|depan))\b|'
                         r'\b(?:tgl|tanggal|jam|pukul)\s*[0-9]|[0-9]+:[0-9]+')
_FRACTION = re.compile(r'(?<!\w)(?:setengah\b(?!\s+(?:' + '|'.join(_SCALES) + r')\b)|'
                       r'[0-9]{1,3}\s*(?:%|persen\b))')
_RESERVED = re.compile(r'\b(?:dulu_(?:nominal|porsi)|nominal_[a-z]|tanggal_slot|id_transaksi_slot|item_slot)(?:_[a-z])?\b')


def _small(tokens):
    if len(tokens) == 1:
        word = tokens[0]
        if word in _UNITS:
            return _UNITS[word]
        if word in ('sepuluh', 'sebelas', 'seratus'):
            return {'sepuluh': 10, 'sebelas': 11, 'seratus': 100}[word]
        if re.fullmatch(r'[0-9]{1,15}|[0-9]{1,3}(?:\.[0-9]{3}){1,4}', word):
            return int(word.replace('.', ''))
    if tokens and tokens[0] == 'seratus':
        rest = _small(tokens[1:])
        if 0 < rest < 100:
            return 100 + rest
    if len(tokens) >= 2 and tokens[0] in _UNITS and _UNITS[tokens[0]] >= 2:
        digit, unit, *tail = tokens
        if unit == 'belas' and not tail:
            return 10 + _UNITS[digit]
        if unit in ('puluh', 'ratus'):
            base = 10 if unit == 'puluh' else 100
            rest = _small(tail) if tail else 0
            if rest < base:
                return _UNITS[digit] * base + rest
    raise ValueError('Ambiguous number')


def _money(raw):
    tokens = _TOKENS.findall(re.sub(r'^rp\.?\s*', '', raw))
    pending, total, ceiling = [], 0, 10**10
    for token in tokens:
        scale = _SCALES.get(token) or _SINGLE.get(token)
        if scale is None:
            pending.append(token)
            continue
        if scale >= ceiling or (token in _SINGLE) == bool(pending):
            raise ValueError('Ambiguous scale')
        if pending and pending[-1] == 'setengah':
            coefficient = Decimal('0.5') + (_small(pending[:-1]) if len(pending) > 1 else 0)
        elif len(pending) == 1 and re.fullmatch(r'[0-9]{1,12},[0-9]{1,6}', pending[0]):
            coefficient = Decimal(pending[0].replace(',', '.'))
        else:
            coefficient = _small(pending) if pending else 1
        total += coefficient * scale
        ceiling, pending = scale, []
    if pending == ['setengah'] and ceiling < 10**10:
        total += ceiling // 2
    elif pending:
        tail = _small(pending)
        # A trailing bare number after a scale could mean an omitted unit.
        if ceiling < 10**10 or tail >= ceiling:
            raise ValueError('Ambiguous trailing unit')
        total += tail
    if total != int(total):
        raise ValueError('Fractional rupiah')
    return _amount(int(total)) if total else 0


def _calendar_date(raw):
    if '-' in raw:
        return date.fromisoformat(raw)
    parts = raw.split('/') if '/' in raw else raw.split()
    if len(parts) != 3 or len(parts[2]) != 4:
        raise ValueError('Specify the year')
    month = int(parts[1]) if parts[1].isdigit() else _MONTHS.index(parts[1]) + 1
    return date(int(parts[2]), month, int(parts[0]))


@dataclass
class Evidence:
    text: str
    amounts: dict
    dates: dict
    relative: frozenset
    other_date: bool
    fraction: int | None
    item: int | None
    transaction_id: str | None


class InvalidCalendar(ValueError):
    """An absolute date was present but could not be normalized."""


def evidence(text, *, prefix='', selecting=False):
    """Mask monetary and absolute date spans; never pass unparsed numeric identifiers."""
    if not text or text.startswith('/') or _SENSITIVE.search(text) or _TOOL_COMMAND.search(text) or _RESERVED.search(text):
        raise ValueError('Unsafe input')
    dates = {}

    def redact_date(match):
        if len(dates) >= 2:
            raise InvalidCalendar('Too many date endpoints')
        label = prefix + 'TANGGAL_SLOT_' + chr(ord('A') + len(dates))
        try:
            dates[label] = _calendar_date(match[0])
        except ValueError as exc:
            raise InvalidCalendar('Invalid date') from exc
        return label

    ids = _TRANSACTION_REF.findall(text)
    refs = _ITEM_REF.findall(text)
    if selecting and not refs and (text in _UNITS or re.fullmatch(r'[1-9][0-9]?', text)):
        selected = _UNITS[text] if text in _UNITS else int(text)
        return Evidence('nomor ITEM_SLOT', {}, {}, frozenset(), False, None, selected, None)
    if len(ids) > 1 or len(refs) > 1:
        raise ValueError('Ambiguous transaction reference')
    masked = _TRANSACTION_REF.sub('ID_TRANSAKSI_SLOT', text)
    masked = _DATE.sub(redact_date, masked)
    masked = _ITEM_REF.sub('nomor ITEM_SLOT', masked)
    matches = list(_NUMBER.finditer(masked))
    fractions = [match for match in _FRACTION.finditer(masked)
                 if not any(span.start() < match.start() < span.end() and 'setengah' in match[0] for span in matches)]
    if len(fractions) > 1:
        raise ValueError('Ambiguous fraction')
    fraction = None
    if fractions:
        match = fractions[0]
        fraction = 50 if match[0] == 'setengah' else int(match[0].rstrip('%persen '))
        if not 1 <= fraction <= 100 or re.search(r'[-+−–—.,]\s*$', masked[:match.start()]):
            raise ValueError('Invalid fraction')
        masked = masked[:match.start()] + prefix + 'PORSI' + masked[match.end():]
        matches = list(_NUMBER.finditer(masked))
    if len(matches) > BATCH_LIMIT:
        raise ValueError('Too many amounts')
    amounts = {}
    for index, match in reversed(list(enumerate(matches))):
        if re.search(r'[-+−–—$€£¥]\s*$', masked[:match.start()]):
            raise ValueError('Signed amount')
        label = prefix + 'NOMINAL' + ('_' + chr(ord('A') + index) if len(matches) > 1 else '')
        amounts[label] = _money(match[0])
        masked = masked[:match.start()] + label + masked[match.end():]
    if any(char.isnumeric() for char in masked):
        raise ValueError('Unparsed numeric input')
    mentions = frozenset(_RELATIVE[m[0]] for m in _RELATIVE_DATE.finditer(text))
    other_date = bool(_OTHER_DATE.search(_RELATIVE_DATE.sub('', _DATE.sub('', text))))
    return Evidence(masked, dict(reversed(list(amounts.items()))), dates, mentions, other_date, fraction,
                    int(refs[0]) if refs else None, ids[0] if ids else None)


@dataclass(frozen=True)
class Period:
    start: date
    end: date
    unit: str

    def preceding(self):
        end = self.start - timedelta(days=1)
        if self.unit == 'month':
            return Period(end.replace(day=1), end, 'month')
        days = 7 if self.unit == 'week' else (self.end - self.start).days + 1
        return Period(self.start - timedelta(days=days), end, self.unit)


def relative_period(name, today):
    if name in ('today', 'yesterday', 'tomorrow'):
        day = today + timedelta(days={'today': 0, 'yesterday': -1, 'tomorrow': 1}[name])
        return Period(day, day, 'day')
    if name in ('current_week', 'previous_week'):
        current = Period(today - timedelta(days=today.weekday()), today, 'week')
    elif name in ('current_month', 'previous_month'):
        current = Period(today.replace(day=1), today, 'month')
    else:
        raise ValueError('Unknown period')
    return current.preceding() if name.startswith('previous') else current
