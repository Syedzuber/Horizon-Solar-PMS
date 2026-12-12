"""
FIN-P-B3 — the EPC revenue and expenses report as an Excel file (H8, H9).

Writes the result of epc_profit.profit_report() and calculates nothing: every number in
the file is the report's own figure, so the file and the page cannot disagree (B3 stop
condition). Every figure is a PLAIN VALUE, never a formula (B3 change to H8): formulas
written by openpyxl carry no stored result, so phone and email previews, which do not
recalculate, would show them blank.

LAYOUT (H8): the title, Finance's ten column headings and FIN-P-B5's four project
columns after them (Location, Status, Responsible BD, Completed On), one row per customer,
one total row and FIN-P-B4's "Avg gross margin per kW" line (K5, as Finance's sheet
closes), then the notes (period, GST-inclusive, confirmed rows only, the date made). One
sheet, landscape, one page wide. Months are real dates shown as May-26; amounts and sizes
are numbers; percentages are fractions shown with two decimals (0.0296 shows 2.96%).
Lot of is text ('3 kW (17 No.)') and Average Margin is whole rupees, both on each lot's
last row (B4 K1, K2). Completed On is a real date shown as 12 Mar 2026 (FIN-P-B5 P9),
except a date not confirmed, which is the text "12 Mar 2026 (not confirmed)" (P7), and
"Not recorded" / "—", which are text.

TEXT IS ALWAYS TEXT (H9): every string cell is written as a string, so a customer name
that starts with = + - or @ can never become a formula.

Reads nothing from the database and writes nothing.
"""
from decimal import Decimal
from io import BytesIO

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell.cell import TYPE_STRING
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .epc_profit import PERIOD_ALL, PROJECT_COLUMNS, REPORT_COLUMNS, REPORT_TITLE

XLSX_TYPE = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'

#: B3 answer 7: Finance's sheet groups thousands (180,000, not 1,80,000), shows paise
#: only when there are some, and puts a loss in brackets.
MONEY_FORMAT = '#,##0;(#,##0)'
MONEY_PAISE_FORMAT = '#,##0.00;(#,##0.00)'
#: B3 answer 7: percentages are stored as fractions and shown with two decimals.
#: FIN-P-B2b J14: a negative one in brackets, as the amounts are.
PERCENT_FORMAT = '0.00%;(0.00%)'
MONTH_FORMAT = 'mmm-yy'
#: FIN-P-B5 P9: a completion date, 12 Mar 2026.
DAY_FORMAT = 'd mmm yyyy'
SIZE_FORMAT = '0'
SIZE_PART_FORMAT = '0.00'
COUNT_FORMAT = '0'

TITLE_ROW = 1
HEADER_ROW = 3
FIRST_LINE_ROW = 4

NO_LINES_TEXT = 'No confirmed customers in this period'

#: B4 K5: Finance's closing line, under the total row; the figure sits in Profit/(Loss).
PER_KW_TEXT = 'Avg gross margin per kW'

#: Finance's ten columns, then FIN-P-B5's four (Location, Status, Responsible BD,
#: Completed On; the last fits "12 Mar 2026 (not confirmed)").
_WIDTHS = (7, 30, 9, 10, 16, 14, 14, 11, 14, 12, 18, 13, 20, 25)
_HEAD_FILL = PatternFill('solid', fgColor='E8F1EC')
_THIN = Side(style='thin', color='B7C4BC')
_RULE = Border(top=_THIN, bottom=_THIN)


def file_name(report):
    """'EPC Project wise Revenue and Expenses FY 2026-27.xlsx', or '… All.xlsx' (H8).
    Fixed words and a year only: safe in a Content-Disposition header."""
    label = 'All' if report.period == PERIOD_ALL else report.period_label
    return f'{REPORT_TITLE} {label}.xlsx'


def period_note(report):
    """'Period: FY 2026-27 (April 2026 to March 2027).' or 'Period: all years.'"""
    if report.period == PERIOD_ALL:
        return 'Period: all years.'
    year = int(report.period)
    return f'Period: {report.period_label} (April {year} to March {year + 1}).'


def fraction(per_cent):
    """2.96 (per cent, as the report holds it) -> 0.0296, exactly, as a Decimal."""
    return per_cent / Decimal(100)


def _has_paise(value):
    return value != value.to_integral_value()


def _money_format(value):
    return MONEY_PAISE_FORMAT if _has_paise(value) else MONEY_FORMAT


def _size_format(value):
    return SIZE_PART_FORMAT if _has_paise(value) else SIZE_FORMAT


def _text(ws, row, column, value, **style):
    """H9: write `value` as a string whatever it starts with. openpyxl reads a string
    starting with '=' as a formula when it is assigned; setting the type back to string
    after the assignment stores it as plain text."""
    cell = ws.cell(row=row, column=column)
    cell.value = value
    cell.data_type = TYPE_STRING
    for name, setting in style.items():
        setattr(cell, name, setting)
    return cell


def _number(ws, row, column, value, number_format, **style):
    cell = ws.cell(row=row, column=column, value=value)
    cell.number_format = number_format
    for name, setting in style.items():
        setattr(cell, name, setting)
    return cell


def _write_facts(ws, row, first_column, facts):
    """FIN-P-B5: a line's four project columns from `first_column` on. Every one is text
    (H9) except a confirmed completion date, which is a real date (P9). A date not
    confirmed is text with its mark (P7), so it can never be read as a confirmed one."""
    _text(ws, row, first_column, facts.location,
          alignment=Alignment(wrap_text=True, vertical='top'))
    _text(ws, row, first_column + 1, facts.status)
    _text(ws, row, first_column + 2, facts.bd)
    if facts.completed_on is not None and not facts.completed_on_prefilled:
        _number(ws, row, first_column + 3, facts.completed_on, DAY_FORMAT)
    else:
        _text(ws, row, first_column + 3, facts.completed_on_text)


def build_workbook(report):
    """The report as an openpyxl Workbook, ready to save. No query."""
    wb = Workbook()
    ws = wb.active
    ws.title = 'EPC Revenue and Expenses'

    _text(ws, TITLE_ROW, 1, f'{REPORT_TITLE} · {report.period_label}',
          font=Font(bold=True, size=13))

    # FIN-P-B5 P2: Finance's ten, then the project columns. Lot margin % is the page's alone.
    columns = REPORT_COLUMNS + PROJECT_COLUMNS
    for column, heading in enumerate(columns, start=1):
        _text(ws, HEADER_ROW, column, heading, font=Font(bold=True), fill=_HEAD_FILL,
              border=_RULE, alignment=Alignment(wrap_text=True, vertical='center'))

    row = FIRST_LINE_ROW
    for line in report.lines:
        _number(ws, row, 1, line.serial, COUNT_FORMAT)
        _text(ws, row, 2, line.name)
        _number(ws, row, 3, line.month, MONTH_FORMAT)
        _number(ws, row, 4, line.size, _size_format(line.size))
        _number(ws, row, 5, line.order_amount, _money_format(line.order_amount))
        _number(ws, row, 6, line.direct_cost, _money_format(line.direct_cost))
        _number(ws, row, 7, line.profit.amount, _money_format(line.profit.amount))
        _number(ws, row, 8, fraction(line.profit.margin), PERCENT_FORMAT)
        # B4 K1 / K2: the lot's label and Average Margin (rupees per customer) on the
        # lot's last row only; the other rows leave both cells empty, as Finance's sheet
        # does. The Lot margin % is the page's alone.
        if line.lot_label is not None:
            _text(ws, row, 9, line.lot_label)
            _number(ws, row, 10, line.lot_average, _money_format(line.lot_average))
        _write_facts(ws, row, len(REPORT_COLUMNS) + 1, line.facts)
        row += 1

    if report.lines:
        # B3 answer 2: sums for capacity and the three amounts, the overall margin under
        # Profit %age (H3's margin), and Lot of / Average Margin left empty.
        t = report.totals
        bold = Font(bold=True)
        _text(ws, row, 2, 'Total', font=bold, border=_RULE)
        # FIN-P-B5 P9: the project columns stay blank on the closing rows; only the rule
        # runs across them.
        for column in (1, 3, 9, 10) + tuple(range(len(REPORT_COLUMNS) + 1,
                                                  len(columns) + 1)):
            ws.cell(row=row, column=column).border = _RULE
        _number(ws, row, 4, t.capacity, _size_format(t.capacity), font=bold, border=_RULE)
        _number(ws, row, 5, t.order_amount, _money_format(t.order_amount), font=bold,
                border=_RULE)
        _number(ws, row, 6, t.direct_cost, _money_format(t.direct_cost), font=bold,
                border=_RULE)
        _number(ws, row, 7, t.profit.amount, _money_format(t.profit.amount), font=bold,
                border=_RULE)
        _number(ws, row, 8, fraction(t.profit.margin), PERCENT_FORMAT, font=bold,
                border=_RULE)
        row += 1
        # B4 K5: total profit ÷ total kW, whole rupees, under Profit/(Loss) as in
        # Finance's sheet.
        _text(ws, row, 2, PER_KW_TEXT, font=bold)
        _number(ws, row, 7, t.profit_per_kw, _money_format(t.profit_per_kw), font=bold)
    else:
        # H7's wording; no total row of zeros.
        _text(ws, row, 2, NO_LINES_TEXT, font=Font(italic=True))
    row += 2

    today = timezone.localdate()
    notes = (
        period_note(report),
        'All amounts include GST. Profit is GST-inclusive.',
        'Confirmed customers only. Capacity is the sold size in kW.',
        f'Made on {today.day} {today:%b %Y} from Horizon PMS.',
    )
    for note in notes:
        _text(ws, row, 1, note, font=Font(size=9, color='555555'))
        row += 1

    for column, width in enumerate(_WIDTHS, start=1):
        ws.column_dimensions[get_column_letter(column)].width = width
    ws.row_dimensions[HEADER_ROW].height = 32
    ws.freeze_panes = ws.cell(row=FIRST_LINE_ROW, column=3)

    # H8: landscape, one page wide, as many pages tall as it needs; the headings repeat.
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.print_title_rows = f'{HEADER_ROW}:{HEADER_ROW}'
    return wb


def workbook_bytes(report):
    """The .xlsx file's bytes."""
    buffer = BytesIO()
    build_workbook(report).save(buffer)
    return buffer.getvalue()
