"""
FIN-P-B2b — the Excel upload of EPC costs: Finance downloads the live customer list, fills
month, size, order amount, direct cost and "All Costs In", uploads it, checks a preview
and applies it. Uploaded rows still need the Finance Head's confirmation on the screen
(F4); confirmed rows are never changed (F6).

THIS MODULE HOLDS THE UPLOAD'S RULES; the views only turn its results into a page.

    sheet_rows() / build_sheet()   the download (J2, J3, J4; answers 1a, 1e, 9)
    read_sheet()                   the uploaded file -> plain items + file errors (J4, J7,
                                   J11, J12)
    plan()                         THE ONE PLANNING FUNCTION. The preview and Apply both
                                   call it, so the preview cannot promise what Apply would
                                   not do (J9)
    sign_preview() / unsign_preview()   carry the preview's items to Apply (no storage)
    apply_upload()                 one transaction, all or nothing, through
                                   epc_profit.save_figures (J9)

NOTHING IS STORED (J12). The file is read in memory and dropped. What Apply needs travels
in one hidden field of the preview page: the items read from the sheet and a fingerprint
of the plan the preview showed, SIGNED with Django's signing (HMAC on SECRET_KEY, a salt
of its own) and tied to the user. A changed or hand-made field fails the signature and is
refused. A good one goes back through plan() against the database as it is now; if that
plan's fingerprint is not the signed one, nothing is written and a fresh preview is drawn
(J9). The signature proves only that the items are the ones read from the file: what an
edited POST could say, an edited sheet could say too, and plan() checks both alike.

ALL WRITES GO THROUGH epc_profit.save_figures (source "uploaded", via VIA_EXCEL_UPLOAD),
inside one transaction.atomic(). Each save is a savepoint holding its row lock until the
outer commit; a refusal (someone changed or confirmed a row after the plan) is not caught
here, so it unwinds every earlier row too. Nothing writes ActivityLog or StatusTransition
(F12).

NUMBERS (J11, pre-flight 4). openpyxl hands back a float for every number with a decimal
point, and a formula's saved result can carry float noise (195990.59999999998). No sum is
ever done on the float: it is turned into text at 15 significant digits, Excel's own
precision and what Excel shows, and only then into a Decimal. Text cells lose ₹, commas
and spaces. FIN-P-B4 K6: an order amount or direct cost with more than two decimals
(Finance's 195990.597) is rounded half up to paise in plan() and the preview says
"rounded to paise"; a size is not rounded (answer 5). The writer's own check
(epc_profit.clean_figure) then decides, and stays strict.

FILE SAFETY (J12, pre-flight 5), cheapest check first, all before openpyxl opens it: the
name ends in .xlsx; at most 2 MB; it is a zip of at most 100 parts that unpacks to at most
20 MB (a 2 MB zip bomb could unpack to ~2 GB, and zipfile never reads past a part's
declared size, so the declared sizes are a real ceiling). openpyxl then reads the "EPC
costs" sheet only, by name, streaming, 16 columns wide, and stops after 5,000 lines. Its
sheet XML parser is the standard library's expat (entity-expansion limits, no external
entities); its other parts go through lxml with entities off.
"""
import calendar
import datetime
import hashlib
import json
import re
import zipfile
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from io import BytesIO

from django.core import signing
from django.db import transaction
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import TYPE_STRING
from openpyxl.styles import Alignment, Font, PatternFill, Protection
from openpyxl.worksheet.datavalidation import DataValidation

from . import epc_profit
from .epc_profit import (
    CANCELLED_ONLY, TAB_CONFIRMED, TAB_FILL, TAB_LEFT, TAB_READY, VIA_EXCEL_UPLOAD,
    EpcProfitRefused, in_scope, profit_of,
)
from .models import EpcProfitRecord

XLSX_TYPE = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'

SHEET_NAME = 'EPC costs'
INSTRUCTIONS_SHEET = 'Instructions'

#: J2: the sheet's columns, in its order. Customer Name to Direct Cost follow Finance's
#: own sheet. (key, heading)
COLUMNS = (
    ('code', 'PMS Project Code'),
    ('name', 'Customer Name'),
    ('month', 'Month'),
    ('size', 'Capacity (kW)'),
    ('amount', 'Order Amount Including GST'),
    ('cost', 'Direct Cost'),
    ('all_in', 'All Costs In'),
    ('version', 'Row version'),
)
HEADINGS = dict(COLUMNS)
KEYS = tuple(key for key, _heading in COLUMNS)

#: The sheet's figure columns and the writer's figure each one fills.
FIGURE_OF = {'month': 'advance_month', 'size': 'sold_size_kw', 'amount': 'order_amount',
             'cost': 'direct_cost'}

#: Answer 1a: Finance types only in Month to All Costs In, and only on listed rows. Code,
#: Customer Name and Row version are locked and grey.
EDITABLE_KEYS = ('month', 'size', 'amount', 'cost', 'all_in')

MAX_BYTES = 2 * 1024 * 1024        # J12
MAX_ROWS = 500                     # J12: customer rows, blank lines not counted
MAX_LINES = 5000                   # lines read at most, blank ones included
MAX_UNPACKED = 20 * 1024 * 1024    # the zip's declared unpacked size
MAX_PARTS = 100                    # the zip's parts (a real .xlsx has about 10)
READ_COLUMNS = 16                  # wide enough to find the 8 headings if one moved

#: J4: the month list in the sheet starts here and runs to the current month.
MONTH_LIST_FROM = datetime.date(2024, 4, 1)

#: 1c: an order amount further than this from PMS's is flagged.
AMOUNT_FLAG_ABOVE = Decimal('1')

#: FIN-P-B4 K6 / answer 5: the money columns, rounded half up to paise before the
#: writer's check. Capacity is not here: a size with three decimals is still refused.
ROUNDED_KEYS = frozenset({'amount', 'cost'})
PAISE = Decimal('0.01')
ROUNDED_TEXT = 'rounded to paise'

# Plan statuses.
CHANGE, SAME, SKIP, ERROR = 'change', 'same', 'skip', 'error'

# Ruled wording.
CHOOSE_MONTH = 'Choose the month from the list.'
NAME_MISMATCH = ("This row's customer doesn't match its project code. Download the sheet "
                 "again.")
FLAG_TEXT = 'Different from PMS: is this the right customer?'
SKIP_NOT_IN_PMS = 'Not in PMS yet.'
SKIP_CONFIRMED = 'Confirmed. An upload never changes a confirmed customer.'
SKIP_LEFT_OUT = 'Left out of the report.'
SKIP_NOT_OPEN = 'No longer open for filling in PMS.'
SKIP_CHANGED = 'Changed in PMS since you downloaded the sheet.'
SKIP_BAD_VERSION = 'Download the sheet again.'
UNREADABLE = ('Could not read this file. Upload the .xlsx you downloaded from EPC costs, '
              'with your figures filled in.')


class SheetRefused(Exception):
    """The whole file cannot be read. The message is plain and meant for Finance."""


class PreviewRefused(Exception):
    """An Apply POST whose preview field is missing, changed or someone else's."""


class PlanChanged(Exception):
    """Apply found a different plan from the one the preview showed (J9); carries it."""

    def __init__(self, plan):
        super().__init__('The figures in PMS changed since the preview.')
        self.plan = plan


class TickNeeded(Exception):
    """Apply without the 1d tick while rows are flagged; carries the plan."""

    def __init__(self, plan):
        super().__init__('Tick the box to say you have checked the customers marked above.')
        self.plan = plan


# ---------------------------------------------------------------------------
# The download (J2, J3, J4)
# ---------------------------------------------------------------------------

def sheet_rows(rows=None):
    """The customers the sheet lists (J3), in the screen's order: rows in To fill and
    Ready to confirm whose site is live in PMS. Answer 2: hand-added customers (no code)
    are left out. Answer 5: a row whose site was deleted, became test data or another
    type is not open for filling, so it is not listed either (an upload would skip it).
    `rows` may be an entry_rows() result; otherwise it is read (3 queries)."""
    rows = epc_profit.entry_rows() if rows is None else rows
    return [r for r in rows
            if r.tab in (TAB_FILL, TAB_READY) and r.project is not None
            and in_scope(r.project)]


def month_list(today=None):
    """J4: 'Dec-26', 'Nov-26', … 'Apr-24': the dropdown's months, newest first."""
    today = (today or timezone.localdate()).replace(day=1)
    out, month = [], MONTH_LIST_FROM
    while month <= today:
        out.append(month.strftime('%b-%y'))
        month = (month + datetime.timedelta(days=32)).replace(day=1)
    out.reverse()
    return out


def file_name():
    """'EPC costs upload sheet 9 Dec 2026.xlsx': fixed words and today's date only, safe
    in a Content-Disposition header."""
    today = timezone.localdate()
    return f'EPC costs upload sheet {today.day} {today:%b %Y}.xlsx'


_GREY = PatternFill('solid', fgColor='E6E6E6')
_HEAD = PatternFill('solid', fgColor='E8F1EC')
_WIDTHS = {'code': 18, 'name': 32, 'month': 10, 'size': 13, 'amount': 18, 'cost': 15,
           'all_in': 13, 'version': 20}

INSTRUCTIONS = (
    'How to fill this sheet',
    '1. Fill Month, Capacity, Order Amount and Direct Cost. All amounts include GST.',
    '2. Month: choose it from the list (May-26 is May 2026). You may also type "May 2026".',
    '3. All Costs In: Yes when every cost for the customer is in; No if not; blank changes nothing.',
    '4. A blank cell changes nothing. An upload never empties a figure.',
    '5. Match costs customer by customer. Do not paste a whole block from another sheet:',
    '   a block in a different order puts costs on the wrong customers.',
    '6. PMS Project Code, Customer Name and Row version are grey and cannot be changed.',
    '7. Upload the file on EPC costs > Upload Excel. Check the preview, then Apply.',
    '8. Confirmed and left-out customers, and customers changed in PMS since you downloaded',
    '   the sheet, are skipped. The Finance Head still confirms every customer on the screen.',
    '',
    'Example',
)
_EXAMPLE = ('HRP-RES-2026-000', 'Example Customer', 'May-26', 3, 180000, 151230.5, 'Yes',
            '1765000000000000')


def _text(ws, row, column, value, **style):
    """Write `value` as text whatever it starts with: openpyxl reads a string starting
    with '=' as a formula when assigned, and setting the type back stores it as text (the
    B3 H9 precedent). The row version must stay text too: Excel keeps 15 digits of a
    number and the version has 16."""
    cell = ws.cell(row=row, column=column)
    cell.value = value
    cell.data_type = TYPE_STRING
    for name, setting in style.items():
        setattr(cell, name, setting)
    return cell


def build_sheet(rows, today=None):
    """The download as an openpyxl Workbook (J2, J3, J4). `rows` is sheet_rows()'s result.
    Figures are the saved ones, or the PMS pre-fill where nothing is saved. No query."""
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    col = {key: i for i, key in enumerate(KEYS, start=1)}
    for key, heading in COLUMNS:
        _text(ws, 1, col[key], heading, font=Font(bold=True), fill=_HEAD,
              alignment=Alignment(wrap_text=True, vertical='center'))

    last = len(rows) + 1
    for i, row in enumerate(rows, start=2):
        figures = {key: row.figures[FIGURE_OF[key]][0] for key in FIGURE_OF}
        _text(ws, i, col['code'], row.project.project_id)
        _text(ws, i, col['name'], row.name)
        if figures['month'] is not None:
            _text(ws, i, col['month'], figures['month'].strftime('%b-%y'))
        for key in ('size', 'amount', 'cost'):
            if figures[key] is not None:
                ws.cell(row=i, column=col[key], value=figures[key])
        if row.record is not None and row.record.direct_cost_complete:
            _text(ws, i, col['all_in'], 'Yes')
        _text(ws, i, col['version'], row.version)
        for key in KEYS:
            cell = ws.cell(row=i, column=col[key])
            # Answer 1a: only Month to All Costs In open, only on listed rows; every
            # other cell stays locked once the sheet is protected.
            if key in EDITABLE_KEYS:
                cell.protection = Protection(locked=False)
            else:
                cell.fill = _GREY
        # J4: a Text cell keeps "May-26" as typed or picked; a General one lets Excel turn
        # it into 26 May of this year (Zuber checked both in Excel, 9 Dec).
        ws.cell(row=i, column=col['month']).number_format = '@'
        for key in ('amount', 'cost'):
            ws.cell(row=i, column=col[key]).number_format = '#,##0.00'

    months = month_list(today)
    if rows:
        # Answer 9: the month list does not block other text (months before April 2024
        # are typed); PMS checks every month on upload. All Costs In takes Yes or No only.
        month_dv = DataValidation(
            type='list', formula1=f"'{INSTRUCTIONS_SHEET}'!$J$2:$J${len(months) + 1}",
            allow_blank=True, showErrorMessage=False)
        yes_dv = DataValidation(type='list', formula1='"Yes,No"', allow_blank=True,
                                showErrorMessage=True, errorTitle='All Costs In',
                                error='Choose Yes or No, or leave it blank.')
        ws.add_data_validation(month_dv)
        ws.add_data_validation(yes_dv)
        month_dv.add(f'C2:C{last}')
        yes_dv.add(f'G2:G{last}')
    for key, width in _WIDTHS.items():
        ws.column_dimensions[chr(64 + col[key])].width = width
    ws.row_dimensions[1].height = 32
    ws.freeze_panes = 'C2'
    # Answer 9: protected without a password. It is an aid against slips, not a lock:
    # every rule is checked again on upload. Column widths and row heights stay free.
    ws.protection.sheet = True
    ws.protection.formatColumns = False
    ws.protection.formatRows = False

    ins = wb.create_sheet(INSTRUCTIONS_SHEET)
    for r, line in enumerate(INSTRUCTIONS, start=1):
        _text(ins, r, 1, line, font=Font(bold=line in ('How to fill this sheet', 'Example')))
    example_row = len(INSTRUCTIONS) + 1
    for key, heading in COLUMNS:
        _text(ins, example_row, col[key], heading, font=Font(bold=True), fill=_HEAD)
    for c, value in enumerate(_EXAMPLE, start=1):
        if isinstance(value, str):
            _text(ins, example_row + 1, c, value)
        else:
            ins.cell(row=example_row + 1, column=c, value=value)
    _text(ins, 1, 10, 'Months you can choose', font=Font(bold=True))
    for r, text in enumerate(months, start=2):
        _text(ins, r, 10, text)
    ins.column_dimensions['A'].width = 18
    ins.column_dimensions['B'].width = 20
    ins.column_dimensions['J'].width = 22
    return wb


def sheet_bytes(rows=None):
    """The download's bytes. 3 queries (entry_rows) unless `rows` is given."""
    buffer = BytesIO()
    build_sheet(sheet_rows(rows)).save(buffer)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Reading the upload (J4, J7, J11, J12)
# ---------------------------------------------------------------------------

@dataclass
class SheetRead:
    """What the file said. `items` are plain dicts of text, safe to sign and send:
    {'n': Excel row, 'code', 'name', 'month' ('YYYY-MM' or ''), 'size', 'amount', 'cost'
    (number text or ''), 'all_in' ('yes', 'no' or ''), 'version' (text, or None when the
    cell was blank or a number)}. `errors` are the file's own problems, with row numbers;
    `bad` maps a row to the keys already reported, so plan() does not report them twice."""
    items: list
    errors: list = field(default_factory=list)
    bad: dict = field(default_factory=dict)


_MONTH_WORDS = {}
for _n in range(1, 13):
    _MONTH_WORDS[calendar.month_abbr[_n].lower()] = _n
    _MONTH_WORDS[calendar.month_name[_n].lower()] = _n
_MONTH_WORDS['sept'] = 9
_MONTH_TEXT = re.compile(r"^([a-z]+)\.?[\s\-/']*(\d{2}|\d{4})$")
#: Spaces Excel and phones put in numbers: ordinary, no-break, narrow no-break, thin.
_SPACES = re.compile('[\\s   ]')


def _blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _plain_text(value):
    """A code, name or version cell as text: whole numbers without '.0'."""
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _read_month(value):
    """(text 'YYYY-MM' or '', error or None) for a Month cell (J4). Text "May-26",
    "May 26", "May 2026", "May-2026" and full month names; a real date only when it is the
    1st (Excel turns a typed "May-2026" into 1 May 2026, but a typed "May-25" into 25 May
    of this year, silently the wrong year). Any other date, number or text is refused. The
    earliest and latest months are the writer's check (clean_figure), run by plan()."""
    if _blank(value):
        return '', None
    if isinstance(value, datetime.datetime):
        if value.day == 1 and value.time() == datetime.time(0, 0):
            return value.strftime('%Y-%m'), None
        return '', CHOOSE_MONTH
    if isinstance(value, datetime.date):
        return (value.strftime('%Y-%m'), None) if value.day == 1 else ('', CHOOSE_MONTH)
    if not isinstance(value, str):
        return '', CHOOSE_MONTH
    match = _MONTH_TEXT.match(value.strip().casefold())
    if not match or match.group(1) not in _MONTH_WORDS:
        return '', CHOOSE_MONTH
    year = int(match.group(2))
    year = year + 2000 if year < 100 else year
    return f'{year:04d}-{_MONTH_WORDS[match.group(1)]:02d}', None


def _read_number(value, label):
    """(number text or '', error or None) for a size or money cell (J11). Never sums on
    a float: see NUMBERS in the module docstring."""
    if _blank(value):
        return '', None
    if isinstance(value, bool) or isinstance(value, (datetime.date, datetime.time,
                                                     datetime.timedelta)):
        return '', f'The {label} must be a number.'
    if isinstance(value, int):
        return str(value), None
    if isinstance(value, float):
        # 15 significant digits: Excel's own precision, so 195990.59999999998 (a formula's
        # saved result) reads as the 195990.6 Excel shows.
        return format(value, '.15g'), None
    text = _SPACES.sub('', str(value)).replace('₹', '').replace(',', '')
    if not text:
        return '', f'The {label} must be a number.'
    return text, None


def _read_all_in(value):
    if _blank(value):
        return '', None
    if isinstance(value, str) and value.strip().casefold() in ('yes', 'no'):
        return value.strip().casefold(), None
    return '', 'All Costs In must be Yes, No or blank.'


def _check_file(uploaded):
    """The checks made before openpyxl opens anything (J12). Returns the file's bytes."""
    name = (getattr(uploaded, 'name', '') or '')
    if not name.lower().endswith('.xlsx'):
        raise SheetRefused(f'"{name}" is not an .xlsx file. Upload the sheet you downloaded '
                           f'from EPC costs.')
    if uploaded.size > MAX_BYTES:
        raise SheetRefused(f'That file is {uploaded.size / 1024 / 1024:.1f} MB. The limit '
                           f'is {MAX_BYTES // 1024 // 1024} MB.')
    data = uploaded.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise SheetRefused(f'That file is larger than {MAX_BYTES // 1024 // 1024} MB.')
    try:
        parts = zipfile.ZipFile(BytesIO(data)).infolist()
    except (zipfile.BadZipFile, ValueError, OSError):
        raise SheetRefused(UNREADABLE)
    # A zip bomb is refused on its declared sizes, before a byte is unpacked.
    if len(parts) > MAX_PARTS or sum(p.file_size for p in parts) > MAX_UNPACKED:
        raise SheetRefused('This file unpacks to far more than an EPC costs sheet. Upload '
                           'the sheet you downloaded from EPC costs.')
    return data


def _sheet_of(wb):
    """The data sheet: named SHEET_NAME, ignoring case and spaces; no fallback, so the
    Instructions sheet is never read as data (the BOQ upload precedent)."""
    if SHEET_NAME in wb.sheetnames:
        return wb[SHEET_NAME]
    wanted = SHEET_NAME.casefold()
    for name in wb.sheetnames:
        if name.strip().casefold() == wanted:
            return wb[name]
    found = ', '.join(f'"{name}"' for name in wb.sheetnames)
    raise SheetRefused(f'This file has no sheet named "{SHEET_NAME}" (found: {found}). '
                       f'Download the sheet from EPC costs and fill that one.')


def _lines(ws, cells):
    """(Excel row number, tuple) for each line, at most MAX_LINES, READ_COLUMNS wide.
    `cells` False gives values; True gives cells (for the formula check)."""
    for n, line in enumerate(ws.iter_rows(min_row=1, max_col=READ_COLUMNS,
                                          values_only=not cells), start=1):
        if n > MAX_LINES:
            raise SheetRefused(f'This sheet has more than {MAX_LINES:,} lines. An upload '
                               f'takes at most {MAX_ROWS} customers.')
        yield n, line


def _normal_heading(value):
    return ' '.join(_plain_text(value).split()).casefold()


def _formula_cells(data):
    """{(row, column)} of every formula in the data sheet. Read separately because a
    formula with no saved result reads as None, the same as a blank cell, which would
    quietly mean "no change" (J11)."""
    wb = load_workbook(BytesIO(data), read_only=True, data_only=False)
    try:
        ws = _sheet_of(wb)
        out = set()
        for n, line in _lines(ws, cells=True):
            for c, cell in enumerate(line, start=1):
                if getattr(cell, 'data_type', None) == 'f':
                    out.add((n, c))
        return out
    finally:
        wb.close()


def read_sheet(uploaded):
    """Read an uploaded file into a SheetRead, or raise SheetRefused for a file that
    cannot be read at all. Never stores the file. No query."""
    data = _check_file(uploaded)
    try:
        formulas = _formula_cells(data)
        wb = load_workbook(BytesIO(data), read_only=True, data_only=True)
    except SheetRefused:
        raise
    except Exception:
        # Deliberately broad: openpyxl raises many kinds of error on a damaged or
        # hand-built file, and every one of them means the same thing to Finance.
        raise SheetRefused(UNREADABLE)
    try:
        ws = _sheet_of(wb)
        try:
            lines = list(_lines(ws, cells=False))
        except SheetRefused:
            raise
        except Exception:
            raise SheetRefused(UNREADABLE)
    finally:
        wb.close()
    return _read_lines(lines, formulas)


def _read_lines(lines, formulas):
    if not lines:
        raise SheetRefused(f'The "{SHEET_NAME}" sheet is empty.')
    header = [_normal_heading(v) for v in lines[0][1]]
    where = {}
    for key, heading in COLUMNS:
        wanted = _normal_heading(heading)
        if wanted in header:
            where[key] = header.index(wanted)
    missing = [HEADINGS[key] for key in KEYS if key not in where]
    if missing:
        raise SheetRefused('The sheet has no column ' + ', '.join(f'"{m}"' for m in missing)
                           + '. Download the sheet again and fill that one.')

    read = SheetRead(items=[])
    count = 0
    for n, values in lines[1:]:
        cells = {key: (values[i] if i < len(values) else None) for key, i in where.items()}
        no_result = {key for key, i in where.items() if (n, i + 1) in formulas
                     and cells[key] is None}
        if all(_blank(v) for v in cells.values()) and not no_result:
            continue   # a blank line, as Excel leaves them
        count += 1
        if count > MAX_ROWS:
            raise SheetRefused(f'This file has more than {MAX_ROWS} customer rows.')
        item = {'n': n, 'code': _plain_text(cells['code']).upper(),
                'name': _plain_text(cells['name'])}
        bad = set()

        def fail(key, message):
            read.errors.append(f'Row {n}, {HEADINGS[key]}: {message}')
            bad.add(key)

        for key in sorted(no_result, key=KEYS.index):
            fail(key, 'has a formula with no saved result. Open the file in Excel, save it '
                      'and upload it again.')
        month, problem = _read_month(cells['month'])
        if problem and 'month' not in bad:
            fail('month', problem)
        item['month'] = month
        for key in ('size', 'amount', 'cost'):
            text, problem = _read_number(cells[key], epc_profit.FIGURE_LABELS[FIGURE_OF[key]])
            if problem and key not in bad:
                fail(key, problem)
            item[key] = text
        all_in, problem = _read_all_in(cells['all_in'])
        if problem and 'all_in' not in bad:
            fail('all_in', problem)
        item['all_in'] = all_in
        # The row version is the text written into the download. Excel keeps 15 digits of
        # a number and the version has 16, so a version that came back as a number (or
        # blank) is not used: the row is skipped with "Download the sheet again" (Zuber,
        # B2b approval).
        version = cells['version']
        item['version'] = version.strip() if isinstance(version, str) and version.strip() \
            else None
        read.items.append(item)
        if bad:
            read.bad[n] = bad
    if not read.items:
        raise SheetRefused(f'The "{SHEET_NAME}" sheet has no customer rows.')
    return read


# ---------------------------------------------------------------------------
# The plan (J5-J10, answers 1b-1d, 3-5) — read only
# ---------------------------------------------------------------------------

@dataclass
class Line:
    """One sheet row in the plan."""
    n: int                     # Excel row number
    code: str
    sheet_name: str
    status: str                # CHANGE, SAME, SKIP or ERROR
    reason: str = ''           # why skipped, or ''
    row: object = None         # the screen's EntryRow, or None (no code, unknown code)
    errors: list = field(default_factory=list)
    changes: list = field(default_factory=list)   # [(figure, old value or None, new value)]
    tick: object = None        # True / False: "All costs are in" ticked / unticked by the sheet
    untick: bool = False       # J10: unticked because the direct cost changed, cell blank
    values: dict = field(default_factory=dict)    # what save_figures gets (CHANGE only)
    complete: object = None    # save_figures' `complete` (CHANGE only)
    version: str = ''          # the version save_figures checks (CHANGE only)
    profit: object = None      # Profit on the figures after the upload, or None
    flagged: bool = False      # 1c: order amount or size not what PMS holds
    rounded: set = field(default_factory=set)     # B4 K6: figures rounded to paise

    @property
    def name(self):
        return self.row.name if self.row is not None else self.sheet_name

    @property
    def project(self):
        return self.row.project if self.row is not None else None

    @property
    def after(self):
        """{figure: value after the upload} for a planned row."""
        out = {f: (self.row.figures[f][0] if self.row is not None else None)
               for f in epc_profit.FIGURES}
        out.update(self.values)
        return out


@dataclass
class Plan:
    lines: list                # display order: errors, flagged changes, changes, skipped, no change
    errors: list               # every error, with its row number (J7)
    fingerprint: str

    def _count(self, status):
        return sum(1 for line in self.lines if line.status == status)

    @property
    def to_change(self):
        return self._count(CHANGE)

    @property
    def no_change(self):
        return self._count(SAME)

    @property
    def skipped(self):
        return self._count(SKIP)

    @property
    def flagged(self):
        return sum(1 for line in self.lines if line.status == CHANGE and line.flagged)

    @property
    def can_apply(self):
        """J8: only with no errors and something to change."""
        return not self.errors and self.to_change > 0


def _same_name(a, b):
    """Names compared ignoring case and spacing, as the pre-flight proposed."""
    return ' '.join((a or '').split()).casefold() == ' '.join((b or '').split()).casefold()


def _to_paise(text):
    """FIN-P-B4 K6: (text, True) with a number of more than two decimals rounded half up
    to paise ('195990.597' -> '195990.60'); (text, False) unchanged otherwise. Text that is
    not a number, or too large to round, is handed on as it is: the writer's check then
    gives its own message."""
    try:
        number = Decimal(text)
        if not number.is_finite():
            return text, False
        rounded = number.quantize(PAISE, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return text, False
    if rounded == number:
        return text, False
    return str(rounded), True


def _clean(item, key, line):
    """The writer's check of one figure (answer 7); an error goes on the line. An amount
    is rounded to paise first (B4 K6) and the line remembers it for the preview."""
    text = item.get(key) or ''
    if not text:
        return None
    rounded = False
    if key in ROUNDED_KEYS:
        text, rounded = _to_paise(text)
    try:
        value = epc_profit.clean_figure(FIGURE_OF[key], text)
    except EpcProfitRefused as exc:
        line.errors.append(f'Row {line.n}, {HEADINGS[key]}: {exc}')
        return None
    if rounded:
        line.rounded.add(FIGURE_OF[key])
    return value


def plan(read, rows=None):
    """What the sheet would do, row by row (J6-J10). THE ONE PLANNING FUNCTION: the
    preview and apply_upload() both call it. Writes nothing and locks nothing.

    THREE QUERIES whatever the number of rows: it reads entry_rows(), the EPC costs
    screen's own list (`rows` may pass one already read), and matches the sheet's codes
    to it in Python.

    Every row's cells are checked, skipped rows included (J7: any error blocks the whole
    upload); the name check (1b) only on rows whose version is not stale. Then, for a row
    without errors, in this order: no code -> "Not in PMS yet";
    confirmed, left out, or no longer open for filling -> skipped; figures equal to what
    PMS shows -> "No change", whatever the version (J6); a row version that is not the
    download's -> skipped; else a change."""
    rows = epc_profit.entry_rows() if rows is None else rows
    # Every site the screen knows, by code: in-scope sites and sites whose record left
    # scope (they are skipped, answer 5); hand-added customers have no code.
    by_code = {r.project.project_id.upper(): r for r in rows
               if r.project is not None and r.project.project_id}
    # The file's own errors go on their rows too, so each row in error says why.
    read_errors = {}
    for message in read.errors:
        read_errors.setdefault(_row_of(message), []).append(message)
    errors = list(read_errors.pop(0, []))
    lines, seen = [], {}
    for item in read.items:
        n = item['n']
        code = (item.get('code') or '').strip().upper()
        line = Line(n=n, code=code, sheet_name=item.get('name') or '', status=SKIP,
                    errors=list(read_errors.get(n, [])))
        bad = read.bad.get(n, set())
        cleaned = {key: (None if key in bad else _clean(item, key, line))
                   for key in FIGURE_OF}
        all_in = item.get('all_in') or ''
        if all_in not in ('', 'yes', 'no') and 'all_in' not in bad:
            line.errors.append(f'Row {n}, {HEADINGS["all_in"]}: All Costs In must be Yes, '
                               f'No or blank.')
            all_in = ''
        if code:
            row = by_code.get(code)
            if row is None:
                line.errors.append(f'Row {n}: project code {code} is not a Residential '
                                   f'customer in PMS.')
            elif code in seen:
                line.errors.append(f'Row {n}: project code {code} is also on row '
                                   f'{seen[code]}.')
            else:
                seen[code] = n
                line.row = row
                # 1b: the name is locked in the sheet; a different one means the row is
                # not the one PMS wrote for this code. Not asked of a stale row (Zuber,
                # B2b follow-up): a customer renamed on the screen since the download has
                # a new version, so the row is skipped as changed in PMS below, instead
                # of its old name blocking the whole file. A row whose version is current,
                # or unreadable (None), still gets the check.
                version = item.get('version')
                stale = version is not None and version != row.version
                if not stale and not _same_name(line.sheet_name, row.name):
                    line.errors.append(f'Row {n}: {NAME_MISMATCH}')
        record = line.row.record if line.row is not None else None
        # Answer 4: Yes needs a direct cost after the upload: the sheet's, or one saved. A
        # filled cost cell counts even when it is wrong: its own error is already listed.
        if all_in == 'yes' and line.row is not None and not item.get('cost') \
                and 'cost' not in bad:
            if record is None or record.direct_cost is None:
                line.errors.append(f'Row {n}, {HEADINGS["all_in"]}: Yes, but there is no '
                                   f'direct cost.')
        if line.errors or bad:
            line.status = ERROR
            errors.extend(line.errors)
            lines.append(line)
            continue
        lines.append(line)
        if not code:
            line.reason = SKIP_NOT_IN_PMS
            continue
        row = line.row
        if row.tab == TAB_CONFIRMED:
            line.reason = SKIP_CONFIRMED
            continue
        if row.tab == TAB_LEFT:
            line.reason = SKIP_LEFT_OUT
            continue
        if row.tab == CANCELLED_ONLY or not in_scope(row.project):
            line.reason = SKIP_NOT_OPEN
            continue

        for key, value in cleaned.items():
            figure = FIGURE_OF[key]
            if value is not None and value != row.figures[figure][0]:
                line.changes.append((figure, row.figures[figure][0], value))
        complete_now = record is not None and record.direct_cost_complete
        if all_in == 'yes' and not complete_now:
            line.tick = True
        elif all_in == 'no' and complete_now:
            line.tick = False
        cost_changed = any(figure == 'direct_cost' for figure, _o, _n in line.changes)
        # J10: a new direct cost unticks "All costs are in" unless the sheet says Yes, as
        # the writer does; said here so the preview shows it.
        line.untick = cost_changed and complete_now and all_in == ''
        if not line.changes and line.tick is None:
            line.status = SAME
            continue
        version = item.get('version')
        if version is None:
            line.reason = SKIP_BAD_VERSION
            continue
        if version != row.version:
            line.reason = SKIP_CHANGED
            continue
        line.status = CHANGE
        # Answer 3: every filled figure goes to the writer, pre-filled ones too; the
        # writer keeps a value it already holds and marks one equal to the PMS pre-fill
        # as "PMS" (F2).
        line.values = {FIGURE_OF[key]: value for key, value in cleaned.items()
                       if value is not None}
        line.complete = {'yes': True, 'no': False}.get(all_in)
        line.version = version
        after = line.after
        line.profit = profit_of(after['order_amount'], after['direct_cost'])
        prefill = row.prefill
        # 1c: the order amount or size after the upload is not what PMS holds: the row may
        # carry another customer's figures. No flag where PMS has no figure.
        if prefill is not None:
            amount_off = (prefill.order_amount is not None
                          and after['order_amount'] is not None
                          and abs(after['order_amount'] - prefill.order_amount)
                          > AMOUNT_FLAG_ABOVE)
            size_off = (prefill.sold_size_kw is not None
                        and after['sold_size_kw'] is not None
                        and after['sold_size_kw'] != prefill.sold_size_kw)
            line.flagged = amount_off or size_off

    order = {ERROR: 0, CHANGE: 2, SKIP: 3, SAME: 4}
    # 1c: flagged changes first, after the rows in error.
    lines.sort(key=lambda ln: (order[ln.status] - (1 if ln.flagged else 0), ln.n))
    # J7: every error together, in the sheet's row order (a stable sort keeps a row's own
    # errors in the order they were found).
    errors.sort(key=_row_of)
    return Plan(lines=lines, errors=errors, fingerprint=_fingerprint(lines, errors))


_ROW_RE = re.compile(r'^Row (\d+)')


def _row_of(message):
    match = _ROW_RE.match(message)
    return int(match.group(1)) if match else 0


def _fingerprint(lines, errors):
    """A digest of everything the preview shows, so Apply can tell whether its plan is
    the one Finance looked at (J9)."""
    shown = [errors] + [[ln.n, ln.code, ln.status, ln.reason, ln.errors,
                         [[f, str(old), str(new)] for f, old, new in ln.changes],
                         ln.tick, ln.untick, ln.flagged, ln.version,
                         {k: str(v) for k, v in ln.values.items()}, sorted(ln.rounded)]
                        for ln in lines]
    return hashlib.sha256(json.dumps(shown, sort_keys=True, default=str)
                          .encode()).hexdigest()


# ---------------------------------------------------------------------------
# Preview -> Apply, and the write (J9)
# ---------------------------------------------------------------------------

SIGN_SALT = 'projects.epc_profit_upload.preview'
_ITEM_KEYS = {'n', 'code', 'name', 'month', 'size', 'amount', 'cost', 'all_in', 'version'}


def sign_preview(user, read, the_plan):
    """The preview's hidden field: the items and the plan's fingerprint, signed and tied
    to `user`. Answer 8: no expiry; Apply works the plan out again anyway."""
    items = [{key: item[key] for key in _ITEM_KEYS} for item in read.items]
    return signing.dumps({'u': user.pk, 'items': items, 'fp': the_plan.fingerprint},
                         salt=SIGN_SALT, compress=True)


def unsign_preview(user, token):
    """(SheetRead, fingerprint) from an Apply POST, or PreviewRefused when the field is
    missing, changed, or another user's."""
    try:
        data = signing.loads(token or '', salt=SIGN_SALT)
    except signing.BadSignature:
        raise PreviewRefused('This preview cannot be used. Upload the file again.')
    # The signature already proves the field is one this module made; these checks only
    # stop another user's preview and keep a malformed one from reaching plan().
    if not isinstance(data, dict) or data.get('u') != user.pk:
        raise PreviewRefused('This preview cannot be used. Upload the file again.')
    items = data.get('items')
    if (not isinstance(items, list)
            or not all(isinstance(i, dict) and set(i) == _ITEM_KEYS
                       and isinstance(i['n'], int) for i in items)):
        raise PreviewRefused('This preview cannot be used. Upload the file again.')
    return SheetRead(items=items), data.get('fp')


def apply_upload(user, read, fingerprint, checked):
    """Apply the previewed sheet (J9): one transaction, all or nothing. Returns the plan.

    Raises PlanChanged (nothing written) when the plan worked out now is not the one the
    preview showed; TickNeeded (nothing written) when rows are flagged and `checked` is
    False (1d, enforced here, not in the browser); EpcProfitRefused (everything rolled
    back) when the writer refuses a row under its lock. Access is the writer's: active
    Finance users only (save_figures asks user_can_enter_epc_profit for every row).

    Query growth: 3 for the plan, then per changed row about 6 (savepoint, row lock, site,
    receipt total, update, release) plus one per history row; a site's first save adds a
    savepoint and an insert. Unchanged and skipped rows cost nothing."""
    with transaction.atomic():
        current = plan(read)
        if current.fingerprint != fingerprint or not current.can_apply:
            raise PlanChanged(current)
        if current.flagged and not checked:
            raise TickNeeded(current)
        for line in current.lines:
            if line.status != CHANGE:
                continue
            # Not caught: a refusal on any row must unwind every row saved before it.
            epc_profit.save_figures(
                user, project=line.project, values=line.values,
                source=EpcProfitRecord.SOURCE_UPLOADED, complete=line.complete,
                expected_version=line.version, via=VIA_EXCEL_UPLOAD)
    return current
