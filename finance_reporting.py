"""Explicit XLSX exports from read-only, named fictional ledgers."""

import os
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from math import isclose
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Iterable, Never
from zipfile import BadZipFile

from finance_budgets import BudgetStore, BudgetSummary
from finance_cli import _Parser, _emit, ledger_path, reject_hardlinked_ledger
from finance_emergency import FundSummary, read_fund_summary
from finance_savings import read_savings_summaries
from finance_storage import DEFAULT_DB_PATH, PONTIANAK, Transaction

if TYPE_CHECKING:
    from openpyxl import Workbook
    from openpyxl.worksheet.worksheet import Worksheet

ROOT = Path(__file__).resolve().parent
REPORT = Path("reports/laporan-keuangan.xlsx")
SHEETS = ("Dashboard", "Transaksi", "Bulanan", "Anggaran", "Dana Darurat", "Target Tabungan")
RUPIAH = '"Rp" #,##0;[Red]-"Rp" #,##0;"Rp" 0'
# Excel retains only 15 significant decimal digits for numeric values.
MAX_EXCEL_INTEGER = 10**15 - 1
Totals = tuple[int, int, int, int]
BUDGET_HEADER = ("Periode", "Kategori", "Anggaran (Rp)", "Realisasi (Rp)", "Sisa (Rp)", "Penggunaan", "Status")
BudgetCells = tuple[str, str, int, int, int, float, str]
FUND_HEADER = ("Saldo alokasi (Rp)", "Esensial / bulan (Rp)", "Target (bulan)", "Target (Rp)",
               "Progres", "Cakupan (bulan)", "Kekurangan (Rp)")
FundCells = tuple[int | None, int | None, int | None, int | None, float | None, float | None, int | None]
SAVINGS_HEADER = ("ID target", "Nama", "Tenggat", "Target (Rp)", "Saldo alokasi (Rp)", "Progres", "Kekurangan (Rp)")
SavingsCells = tuple[str, str, str | None, int, int | None, float | None, int | None]


class WorkbookValidationError(OSError):
    """The generated workbook could not be reopened or did not match the ledger snapshot."""


class ReportLedgerError(ValueError):
    """The selected ledger or one of its planning schemas cannot be exported."""


def reporting_available() -> bool:
    """Test real imports in the interpreter that will generate the workbook."""
    try:
        from openpyxl import Workbook, load_workbook
        from openpyxl.chart.data_source import StrData as chart_data
    except Exception:
        return False
    return callable(Workbook) and callable(load_workbook) and callable(chart_data)


def _excel_text(value: str) -> str:
    return re.sub(r"[^\x09\x0A\x0D\x20-\uD7FF\uE000-\uFFFD\U00010000-\U0010FFFF]", "\ufffd", value)


def summarize(rows: list[tuple[Transaction, int]], *, calendar_zone: timezone = PONTIANAK
              ) -> tuple[Totals, list[tuple[str, Totals]]]:
    """Calculate exact Rupiah totals, grouped by the effective local month."""
    months: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    for row, _ in rows:
        month = datetime.fromisoformat(row.occurred_at).astimezone(calendar_zone).isoformat()[:7]
        group = months[month]
        group[0 if row.transaction_type == "income" else 1] += row.amount_rupiah
        group[2] += 1
    income = sum(group[0] for group in months.values())
    expense = sum(group[1] for group in months.values())
    totals = income, expense, income - expense, len(rows)
    return totals, [(month, (inc, exp, inc - exp, count)) for month, (inc, exp, count) in sorted(months.items())]


def _sheet_header(ws: "Worksheet", title: str, subtitle: str, widths: tuple[int, ...]) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    ws.sheet_view.showGridLines = False
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(widths))
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=len(widths))
    ws["A1"] = title
    ws["A1"].font = Font(color="FFFFFF", bold=True, size=17)
    ws["A1"].fill = PatternFill("solid", fgColor="173650")
    ws["A1"].alignment = Alignment(vertical="center", indent=1)
    ws.row_dimensions[1].height = 32
    ws["A2"] = subtitle
    ws["A2"].font = Font(color="315665", italic=True)
    ws.row_dimensions[2].height = 20
    for col, width in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(col)].width = width


def _tabular_rows(ws: "Worksheet", header: tuple[str, ...],
                  rows: Iterable[tuple[str | int | float | None, ...]], currency: tuple[int, ...],
                  *, wrap_column: int | None = None, filter_rows: bool = True) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    heading = PatternFill("solid", fgColor="216A70")
    alternate = PatternFill("solid", fgColor="EDF6F6")
    white_bold = Font(color="FFFFFF", bold=True)
    wrapped = Alignment(wrap_text=True, vertical="top")
    for col, label in enumerate(header, 1):
        cell = ws.cell(4, col, label)
        cell.fill, cell.font = heading, white_bold
    ws.row_dimensions[4].height = 22
    for i, values in enumerate(rows, 5):
        for col, value in enumerate(values, 1):
            if isinstance(value, str):
                value = _excel_text(value)
            cell = ws.cell(i, col, value)
            if isinstance(value, str):
                # Always serialize text as text, even if openpyxl inferred formula/error.
                cell.data_type = "s"
            if col in currency:
                cell.number_format = RUPIAH
            if col == wrap_column:
                cell.alignment = wrapped
            if i % 2 == 1:
                cell.fill = alternate
    ws.freeze_panes = "A5"
    if filter_rows:
        ws.auto_filter.ref = f"A4:{get_column_letter(len(header))}{ws.max_row}"


def _workbook(rows: list[tuple[Transaction, int]], ledger: str, totals: Totals,
              months: list[tuple[str, Totals]], budgets: list[BudgetCells], fund: FundCells | None,
              goals: list[SavingsCells], *, calendar_zone: timezone = PONTIANAK,
              fictional: bool = True) -> "Workbook":
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.chart.data_source import AxDataSource, StrData, StrRef, StrVal

    wb = Workbook()
    dashboard = wb.active
    assert dashboard is not None
    dashboard.title = SHEETS[0]
    data, monthly, budget_sheet, fund_sheet, savings = [wb.create_sheet(name) for name in SHEETS[1:]]
    scope = "Simulasi — data fiktif" if fictional else "Pribadi — jangan dibagikan"
    subtitle = f"{scope} | Ledger: {ledger} | {calendar_zone}"
    _sheet_header(dashboard, "Laporan Keuangan", subtitle, (26, 26, 24, 24, 20))
    _tabular_rows(dashboard, ("Metrik", "Nilai"), zip(
        ("Total pemasukan", "Total pengeluaran", "Arus kas bersih", "Jumlah transaksi"), totals,
    ), (), filter_rows=False)
    for row in range(5, 8):
        dashboard.cell(row, 2).number_format = RUPIAH
    dashboard.merge_cells("A10:E10")
    dashboard["A10"] = "Arus kas bersih = pemasukan − pengeluaran; bukan saldo rekening aktual."
    _sheet_header(data, "Transaksi — versi efektif", subtitle, (39, 37, 15, 27, 48, 24, 17))
    _tabular_rows(data, ("ID transaksi", "Tanggal transaksi", "Jenis transaksi", "Kategori", "Deskripsi",
                         "Nominal (Rp)", "Versi efektif"), (
        (row.id, datetime.fromisoformat(row.occurred_at).astimezone(calendar_zone).isoformat(timespec='microseconds'),
         row.transaction_type, row.category, row.description, row.amount_rupiah, version)
        for row, version in rows
    ), (6,), wrap_column=5)
    _sheet_header(monthly, "Rekap Bulanan", subtitle, (19, 23, 23, 23, 20))
    _tabular_rows(monthly, ("Bulan", "Total pemasukan", "Total pengeluaran", "Arus kas bersih", "Jumlah transaksi"),
                  ((month, *group) for month, group in months), (2, 3, 4))
    if months:
        chart = BarChart()
        chart.type = "col"
        chart.title = "Pemasukan dan Pengeluaran Bulanan"
        chart.y_axis.title = "Rupiah"
        chart.x_axis.title = f"Bulan ({calendar_zone})"
        chart.width, chart.height = 23, 12
        chart.add_data(Reference(monthly, min_col=2, max_col=3, min_row=4, max_row=monthly.max_row),
                       titles_from_data=True)
        categories = Reference(monthly, min_col=1, min_row=5, max_row=monthly.max_row)
        labels = StrData(ptCount=len(months), pt=[StrVal(idx=i, v=month) for i, (month, _) in enumerate(months)])
        for series, color in zip(chart.series, ("216A70", "C16A3B")):
            series.cat = AxDataSource(strRef=StrRef(f=str(categories), strCache=labels))
            series.graphicalProperties.solidFill = color
        dashboard.add_chart(chart, "A12")
    _sheet_header(budget_sheet, "Anggaran Bulanan", subtitle, (15, 30, 22, 22, 22, 17, 22))
    if budgets:
        _tabular_rows(budget_sheet, BUDGET_HEADER, budgets, (3, 4, 5))
        for index in range(5, len(budgets) + 5):
            budget_sheet.cell(index, 6).number_format = "0.00%"
    else:
        budget_sheet["A4"] = "Belum dikonfigurasi"
        budget_sheet.freeze_panes = "A4"
    _sheet_header(fund_sheet, fund_sheet.title, "Simulasi — alokasi dilaporkan pengguna; bukan saldo bank terverifikasi",
                  (23, 26, 17, 22, 16, 20, 22))
    if fund is None:
        fund_sheet["A4"] = "Belum dikonfigurasi"
        fund_sheet.freeze_panes = "A4"
    else:
        _tabular_rows(fund_sheet, FUND_HEADER, [fund], (1, 2, 4, 7), filter_rows=False)
        fund_sheet["E5"].number_format = "0.00%"
        fund_sheet["F5"].number_format = "0.00"
        if any(value is None for value in fund):
            fund_sheet["A7"] = "Belum dikonfigurasi lengkap; sel kosong berarti data belum tersedia."
    _sheet_header(savings, savings.title, subtitle + " | Alokasi pengguna; bukan saldo bank",
                  (39, 32, 16, 22, 24, 16, 22))
    if goals:
        _tabular_rows(savings, SAVINGS_HEADER, goals, (4, 5, 7))
        for index in range(5, len(goals) + 5):
            savings.cell(index, 6).number_format = "0.00%"
    else:
        savings["A4"] = "Belum dikonfigurasi"
        savings.freeze_panes = "A4"
    return wb


def _budget_cells(row: BudgetSummary) -> BudgetCells:
    return (row.period, _excel_text(row.category), row.amount_rupiah, row.spent_rupiah,
            row.remaining_rupiah, row.spent_rupiah / row.amount_rupiah, row.status)


def _verify_budgets(ws: "Worksheet", expected: list[BudgetCells]) -> None:
    if ws.max_row != len(expected) + 4:
        raise OSError("Jumlah baris anggaran gagal diverifikasi.")
    rows = ws.iter_rows(min_row=4, max_col=7, values_only=True)
    header = next(rows)
    if not expected:
        if header[0] != "Belum dikonfigurasi":
            raise OSError("Status anggaran kosong gagal diverifikasi.")
        return
    if header != BUDGET_HEADER:
        raise OSError("Kolom anggaran gagal diverifikasi.")
    for actual, budget in zip(rows, expected, strict=True):
        if (actual[:5] != budget[:5] or actual[6] != budget[6]
                or not isinstance(actual[5], (int, float)) or isinstance(actual[5], bool) or not isclose(actual[5], budget[5], rel_tol=1e-14)):
            raise OSError("Nilai anggaran gagal diverifikasi.")


def _fund_cells(fund: FundSummary) -> FundCells | None:
    if fund.config_version is None and fund.balance_revision is None:
        return None
    progress = fund.progress_percent / 100 if fund.progress_percent is not None else None
    return (fund.balance_rupiah, fund.essential_rupiah, fund.target_months, fund.target_rupiah,
            progress, fund.coverage_months, fund.shortfall_rupiah)


def _verify_fund(ws: "Worksheet", expected: FundCells | None) -> None:
    if expected is None:
        if ws['A4'].value != "Belum dikonfigurasi":
            raise OSError("Status dana darurat kosong gagal diverifikasi.")
        return
    header, actual = ws.iter_rows(min_row=4, max_row=5, max_col=7, values_only=True)
    if header != FUND_HEADER:
        raise OSError("Kolom dana darurat gagal diverifikasi.")
    for value, wanted in zip(actual, expected, strict=True):
        if isinstance(wanted, float):
            valid = isinstance(value, (int, float)) and not isinstance(value, bool) and isclose(value, wanted, rel_tol=1e-14)
        elif wanted is None:
            valid = value is None
        else:
            valid = type(value) is int and value == wanted
        if not valid:
            raise OSError("Nilai dana darurat gagal diverifikasi.")


def _verify_savings(ws: "Worksheet", expected: list[SavingsCells]) -> None:
    if ws.max_row != len(expected) + 4:
        raise OSError("Jumlah baris target tabungan gagal diverifikasi.")
    if not expected:
        if ws["A4"].value != "Belum dikonfigurasi":
            raise OSError("Status target tabungan kosong gagal diverifikasi.")
        return
    rows = ws.iter_rows(min_row=4, max_col=7)
    if tuple(cell.value for cell in next(rows)) != SAVINGS_HEADER:
        raise OSError("Kolom target tabungan gagal diverifikasi.")
    for cells, wanted in zip(rows, expected, strict=True):
        for cell, value in zip(cells, wanted, strict=True):
            actual = cell.value
            if isinstance(value, float):
                valid = isinstance(actual, (int, float)) and not isinstance(actual, bool) and isclose(actual, value, rel_tol=1e-14)
            else:
                valid = type(actual) is type(value) and actual == value
                if isinstance(value, str):
                    valid = valid and cell.data_type == "s"
            if not valid:
                raise OSError("Nilai target tabungan gagal diverifikasi.")


def export_report(db_path: Path, output: Path, *, ledger: str, calendar_zone: timezone = PONTIANAK,
                  fictional: bool = True) -> int:
    """Export from an explicitly supplied, trusted DB, never the default."""
    from openpyxl import load_workbook

    if db_path.resolve() == DEFAULT_DB_PATH or output.suffix.lower() != ".xlsx":
        raise ValueError("Gunakan ledger fiktif, dengan file keluaran .xlsx terpisah.")
    if output.resolve() == db_path.resolve():
        raise ValueError("Workbook tidak boleh menggantikan ledger.")
    reject_hardlinked_ledger(db_path)
    try:
        with BudgetStore(db_path).reporting_connection(calendar_zone=calendar_zone) as (conn, rows, budget_rows):
            fund = _fund_cells(read_fund_summary(conn))
            goals: list[SavingsCells] = [
                (row['id'], _excel_text(row['name']), row['due_date'], row['target_rupiah'], row['balance_rupiah'],
                 row['balance_rupiah'] / row['target_rupiah'] if row['balance_rupiah'] is not None else None,
                 row['shortfall_rupiah'])
                for row in read_savings_summaries(conn)
            ]
    except ValueError as exc:
        raise ReportLedgerError('Skema atau data ledger tidak dapat diekspor.') from exc
    budgets = [_budget_cells(row) for row in budget_rows]
    totals, months = summarize(rows, calendar_zone=calendar_zone)
    if (totals[0] > MAX_EXCEL_INTEGER or totals[1] > MAX_EXCEL_INTEGER
            or any(version > MAX_EXCEL_INTEGER for _, version in rows)
            or any(row.amount_rupiah > MAX_EXCEL_INTEGER for row in budget_rows)
            or any(type(value) is int and value > MAX_EXCEL_INTEGER for value in fund or ())
            or any(type(value) is int and value > MAX_EXCEL_INTEGER for row in goals for value in row)):
        raise ValueError("Nilai Rupiah atau versi melebihi batas presisi 15 digit Excel.")
    if max(len(rows), len(budgets), len(goals)) > 1_048_572:  # Four rows precede the details.
        raise ValueError("Jumlah transaksi, anggaran, atau target tabungan melebihi kapasitas worksheet Excel.")

    output.parent.mkdir(parents=True, exist_ok=True)
    with closing(_workbook(rows, ledger, totals, months, budgets, fund, goals,
                           calendar_zone=calendar_zone, fictional=fictional)) as wb:
        with NamedTemporaryFile(prefix=".laporan-", suffix=".xlsx", dir=output.parent, delete=False) as handle:
            temp = Path(handle.name)
        try:
            with temp.open("wb") as stream:
                wb.save(stream)
            try:
                with closing(load_workbook(temp, read_only=True)) as saved:
                    if tuple(saved.sheetnames) != SHEETS or saved["Transaksi"].max_row != len(rows) + 4:
                        raise OSError("Struktur workbook gagal diverifikasi.")
                    actual = tuple(row[0] for row in saved["Dashboard"].iter_rows(
                        min_row=5, max_row=8, min_col=2, max_col=2, values_only=True,
                    ))
                    if actual != totals:
                        raise OSError("Total workbook gagal diverifikasi.")
                    _verify_budgets(saved["Anggaran"], budgets)
                    _verify_fund(saved["Dana Darurat"], fund)
                    _verify_savings(saved["Target Tabungan"], goals)
            except PermissionError:
                raise
            except Exception as exc:
                raise WorkbookValidationError('Workbook tidak dapat diverifikasi.') from exc
            os.replace(temp, output)
        finally:
            temp.unlink(missing_ok=True)
    return len(rows)


class _ReportParser(_Parser):
    def error(self, message: str) -> Never:
        raise ValueError("Gunakan --ledger NAMA export; lihat --help.")


def main(argv: list[str] | None = None) -> int:
    parser = _ReportParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--ledger", required=True, help="nama ledger fiktif yang sudah ada")
    parser.add_argument("operation", choices=("export",))
    try:
        args = parser.parse_args(argv)
        db = ledger_path(args.ledger)
        if not db.is_file():
            return _emit(4, code="database_not_found", message="Ledger fiktif belum ada.")
        output = ROOT / REPORT
        if output.resolve() != output:
            raise ValueError("Lokasi laporan tidak boleh berupa tautan.")
        count = export_report(db, output, ledger=args.ledger)
    except ImportError:
        return _emit(7, code="dependency_missing", message="Gunakan Python dengan openpyxl (requirements-reporting.txt).")
    except ValueError as exc:
        return _emit(2, code="invalid_input", message=str(exc))
    except (sqlite3.Error, OSError, BadZipFile, RuntimeError):
        return _emit(5, code="export_error", message="Ekspor gagal; laporan sebelumnya tidak diganti.")
    return _emit(0, operation="export", data={"path": REPORT.as_posix(), "ledger": args.ledger,
                                             "transaction_count": count, "verified": True})


if __name__ == "__main__":
    raise SystemExit(main())
