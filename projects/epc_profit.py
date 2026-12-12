"""
FIN-P-B1 — the EPC profit report's Finance record: THE ONLY WRITER of EpcProfitRecord and
EpcProfitHistory, plus the read-only PMS pre-fill the entry screen (next session) uses.

WHAT THE RECORD IS (F1). Finance's own copy, per Residential customer, of four figures
that all include GST (F3): advance month, sold size, order amount and direct cost. PMS
figures only pre-fill it. Nothing here writes a project, milestone, receipt, order,
payment or bill, and nothing here writes ActivityLog or StatusTransition (F12): project
timelines show those to PMs and Site Engineers. Every change writes EpcProfitHistory rows
instead, and no function here edits or deletes one (a test pins that).

THE ACTIONS
-----------
    save_figures(project=…)   first save for a site creates its record (F16); later
                              saves change it. Finance: any figure; the site's BD: the
                              order amount only (F17, F19).
    save_figures(record=…)    the same on an existing record, hand-added ones included.
    add_by_hand()             Finance adds a customer with no project (F7).
    confirm()                 Finance Head locks a complete row (F4, F5, F6).
    undo_confirm()            Finance Head unlocks it, with a note (F6).
    leave_out() / bring_back()  Finance, with a note; not on a confirmed row (F8).
    leave_out_site()          the same for a site with nothing saved yet: creates its
                              record, left out, in one step (FIN-P-B2 ruling 1).
    link_to_project()         Finance links a hand-added customer to a site (F7).

EVERY WRITER, THE SAME SHAPE (the receipts.py precedent): ask the permission helper and
clean the input BEFORE anything is locked; then, inside one transaction.atomic(), lock the
record with select_for_update(), ask the helper AGAIN against what the locked row and a
fresh read of its project now say (a second user may have changed them since the page was
drawn), write the row and its history. A refusal raises EpcProfitRefused, whose message is
written for the person who asked, and writes nothing.

FIGURE RULES (task 4, answers 4 and 11)
---------------------------------------
* A blank value means "no change"; clearing is explicit (`clear=`), and only Finance clears.
* A value equal to the one the record holds is no change: no history row, source kept.
* The caller passes source `typed` or `uploaded`. For month, size and amount the writer
  stores `pms` instead when the value equals the live pre-fill. Direct cost is never `pms`.
  `calculated` exists for the purchases-based direct cost (F18) and is refused here.
* Changing the direct cost clears "complete" unless the same save marks it complete.
* The advance month is stored as the 1st and may not be after the current month in IST.

LOCKING: a record is locked alone, never with its project (select_related under FOR UPDATE
would lock the site row on Postgres and stall unrelated edits to the site). The project is
read fresh, unlocked: what is rechecked on it (its BD, type, test flag, deleted flag) is
only ever changed by administrators, and a race there decides one save at most.

FIN-P-B2 — THE VERSION CHECK (G9: nobody saves over or confirms figures they did not see).
A record's version is its `updated_at`, which every write that changes it stamps, as whole
microseconds since 1970 (record_version); a site with no record yet is NEW_VERSION. A
screen hands the version its form was drawn with to the writer as `expected_version`, and
the writer compares it UNDER THE ROW LOCK, so two saves of the same row cannot both pass.
None means "not checked", for callers without a drawn form (the B2b upload, the BD path);
the EPC costs screen always passes one (a test pins it).

FIN-P-B2 also adds the screen's reads: entry_rows() (every row of the screen, a fixed
number of queries), record_for_screen() and history_for(). They write nothing.

FIN-P-B3 adds profit_report(): the EPC revenue and expenses report's one calculation,
which the report page, its Excel download and the tests all read. It writes nothing.

FIN-P-B2b (the Excel upload, epc_profit_upload.py) adds only clean_figure(), the public
name of the writer's own figure check, and save_figures(via=VIA_EXCEL_UPLOAD), which marks
the history rows an upload writes (J13). The upload writes through save_figures alone.

FIN-P-B4 makes profit_report() match Finance's own sheet: lots are three size bands
(LOT_BAND_LIMITS), Average Margin is the lot's profit per customer in whole rupees, the
default period is All, and the totals carry profit per kW. The writer is unchanged.
"""
import datetime
from dataclasses import dataclass, field
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.db.models import Exists, Min, OuterRef, Subquery
from django.utils import timezone

from .models import (
    EpcProfitHistory,
    EpcProfitRecord,
    PaymentMilestone,
    PaymentReceipt,
    Project,
    ResidentialHandover,
    Task,
)
from .permissions import (
    user_can_confirm_epc_profit,
    user_can_enter_epc_order_amount,
    user_can_enter_epc_profit,
)
from .utils import applicable_tasks_q


class EpcProfitRefused(Exception):
    """A write this module refused. The message is plain and meant for the person."""


# ---------------------------------------------------------------------------
# Scope and figure vocabulary
# ---------------------------------------------------------------------------

#: The report covers Residential sites only (scope ruling).
SCOPE_PROJECT_TYPE = 'Residential'

#: Cancelled sites are listed and may get a record, but get no pre-filled figures
#: (answer 6). Their customer name still pre-fills: it is identity, not a figure.
NO_PREFILL_STATUSES = frozenset({'Cancelled'})

#: The four figures, in the order history rows are written.
FIGURES = ('advance_month', 'sold_size_kw', 'order_amount', 'direct_cost')

#: Column prefix of each figure's source / entered_by / entered_role trio.
FIGURE_PREFIX = {
    'advance_month': 'advance_month',
    'sold_size_kw':  'sold_size',
    'order_amount':  'order_amount',
    'direct_cost':   'direct_cost',
}

#: The figures PMS can pre-fill, so the ones whose source can become `pms` (answer 4).
PMS_FIGURES = frozenset({'advance_month', 'sold_size_kw', 'order_amount'})

FIGURE_LABELS = {
    'advance_month': 'advance month',
    'sold_size_kw':  'sold size',
    'order_amount':  'order amount',
    'direct_cost':   'direct cost',
}

#: What a caller may say a value came from. `pms` is decided here, never passed in.
CALLER_SOURCES = frozenset({EpcProfitRecord.SOURCE_TYPED, EpcProfitRecord.SOURCE_UPLOADED})

MONEY_PLACES = Decimal('0.01')
MONEY_LIMIT = Decimal('10000000000')   # max_digits=12, decimal_places=2
SIZE_LIMIT = Decimal('10000')          # max_digits=6, decimal_places=2

#: F9: a capacity at most this far above a whole number is sold as that whole number
#: (3.10 -> 3, 6.10 -> 6; answer 1: "any whole number plus up to 0.10").
SOLD_SIZE_TOLERANCE = Decimal('0.10')

#: G12 (accepted after B1): no advance month before January 2020, the first Residential
#: order Finance holds; an earlier month is a typing slip (2002 for 2022).
MONTH_FLOOR = datetime.date(2020, 1, 1)

#: G7: a margin above this many per cent of the order amount is worth a second look.
MARGIN_CHECK_ABOVE = Decimal('25')

#: G9: the version of a site that has no record yet.
NEW_VERSION = 'new'

#: G9's refusal, word for word as ruled.
STALE_MESSAGE = 'Someone changed this customer. Check the figures and try again.'

#: FIN-P-B2b J13 (answer 6): the marker save_figures(via=…) stores in the `note` of every
#: history row the Excel upload writes, so the history can say "from Excel upload" even
#: where the source became `pms` or the row is the "All costs are in" tick. Only these
#: values are accepted; '' means an ordinary save.
VIA_EXCEL_UPLOAD = 'Excel upload'
VIA_MARKERS = frozenset({'', VIA_EXCEL_UPLOAD})

_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
_MICROSECOND = datetime.timedelta(microseconds=1)


def in_scope(project):
    """True when `project` may get a record or be linked: Residential, not soft-deleted,
    not test data. Cancelled sites are in scope (answer 6). No query."""
    return (project.project_type == SCOPE_PROJECT_TYPE
            and not project.is_deleted
            and not project.is_test)


def _squash(text):
    return ''.join(text.split()).casefold()


def prefill_name(name):
    """The customer name a site pre-fills (FIN-P-B2 ruling 11, FIN-P-B3 H12): the text
    after a single " - " is dropped when it repeats the last whole word or words before
    it, ignoring case and spaces. "Kapil Acharya - Kapil Acharya" and "Saurabh Rana -
    Rana" both pre-fill as the part before the dash; "Ram Kumar - Sita" and "Suresh
    Tanwar - Suresh" (a FIRST name repeated, B3 answer 8b) are kept as they are. The CRM
    import writes "<person> - <contact>", which repeats the name, or its surname, when
    the two are one person. Pre-fill only: a saved record and the project's own name are
    never changed (B3 answer 8c)."""
    name = (name or '').strip()
    parts = name.split(' - ')
    if len(parts) == 2:
        left, right = parts[0].strip(), parts[1].strip()
        words = left.split()
        tail = _squash(right)
        # Whole words only, counted from the end: "Ram Kumar - umar" is not a repeat,
        # and comparing squashed text lets "Manoj Thakur - manojthakur" still match.
        if tail and any(_squash(' '.join(words[-k:])) == tail
                        for k in range(1, len(words) + 1)):
            return left
    return name


def record_version(record):
    """G9: the version a form carries for `record`, or NEW_VERSION for None. Whole
    microseconds since 1970 of `updated_at`, computed exactly (no float), so the text
    round-trips through a hidden field unchanged."""
    if record is None:
        return NEW_VERSION
    return str((record.updated_at - _EPOCH) // _MICROSECOND)


def _check_version(record, expected_version):
    """Refuse when the caller's drawn version is not the row's version now (G9). Call it
    with the row LOCKED (or, for a site, with its record lookup locked). None skips it."""
    if expected_version is None:
        return
    if record_version(record) != str(expected_version):
        raise EpcProfitRefused(STALE_MESSAGE)


def confirm_blockers(record):
    """Why `record` cannot be confirmed yet, as [message], or [] when it is complete (F5).
    confirm() refuses with the first message; the screen's Ready to confirm tab is exactly
    the rows this returns [] for, so the tab and the button never disagree. Not about
    status or left-out: those are the caller's. No query."""
    missing = [FIGURE_LABELS[name] for name in FIGURES if getattr(record, name) is None]
    if missing:
        return [f'Enter the {", ".join(missing)} before confirming.']
    if not record.direct_cost_complete:
        return ['Mark the direct cost complete before confirming.']
    return []


@dataclass(frozen=True)
class Profit:
    """G7: profit and margin on an order amount and a direct cost, both GST-inclusive (F3)."""
    amount: Decimal       # order amount less direct cost; negative is a loss
    margin: Decimal       # per cent of the order amount, 2 places (ruling 10: as Finance's Excel)
    check: bool           # a loss, or a margin above MARGIN_CHECK_ABOVE: a warning, never a block


def profit_of(order_amount, direct_cost):
    """Profit for the two figures, or None while either is missing (G7). No query."""
    if order_amount is None or direct_cost is None or order_amount <= 0:
        return None
    amount = order_amount - direct_cost
    margin = (amount * 100 / order_amount).quantize(MONEY_PLACES, rounding=ROUND_HALF_UP)
    # Judged on the exact ratio, not the rounded one: 25.004 % is above 25 %.
    check = amount < 0 or amount * 100 > MARGIN_CHECK_ABOVE * order_amount
    return Profit(amount, margin, check)


# ---------------------------------------------------------------------------
# PMS figures and pre-fill (read only)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PmsFigures:
    """What PMS holds for a site today, unrounded: the confirmation snapshot compares
    against these (F6)."""
    customer_name: str
    order_amount: object     # Project.contract_value, or None
    dc_capacity_kw: object   # Project.dc_capacity_kw, or None
    advance_month: object    # 1st of the month of the earliest confirmed M1 receipt, or None


@dataclass(frozen=True)
class Prefill:
    """What the entry screen offers for a site (F16). Every figure may be None."""
    customer_name: str
    advance_month: object
    sold_size_kw: object
    order_amount: object


def round_sold_size(dc_capacity_kw):
    """F9 (answer 1): the sold size suggested for a DC capacity, or None.

    A whole number of kW is kept; a whole number plus up to 0.10 rounds down to it (3.10
    -> 3, 6.05 -> 6); anything else (8.68, 19.84) and 0.00 or less give None, because a
    guess there would be a figure nobody chose."""
    if dc_capacity_kw is None:
        return None
    value = Decimal(dc_capacity_kw)
    whole = value.to_integral_value(rounding=ROUND_FLOOR)
    if whole <= 0:
        return None
    if value - whole <= SOLD_SIZE_TOLERANCE:
        return whole.quantize(MONEY_PLACES)
    return None


def pms_figures(projects):
    """{project pk: PmsFigures} for every project given. Two queries at most whatever the
    number of projects: the projects themselves when a queryset is passed, and one
    aggregate over receipts.

    The advance month is the earliest `date_received` on a CONFIRMED receipt against the
    site's M1, as the 1st of its month. The old PaymentMilestone.received_date is never
    used: it is the day the milestone was saved, not the day money came (FIN-P-A, 30 of
    30 verified), and unconfirmed receipts are not money yet (FR2)."""
    projects = list(projects)
    pks = [p.pk for p in projects]
    # One GROUP BY over confirmed M1 receipts of the given sites: the earliest typed day
    # money arrived per site. Rejected, queried and amount-needed rows are left out.
    first_days = dict(
        PaymentReceipt.objects
        .filter(status=PaymentReceipt.CONFIRMED,
                milestone__milestone_name=PaymentMilestone.M1,
                milestone__project_id__in=pks)
        .values('milestone__project_id')
        .annotate(first=Min('date_received'))
        .values_list('milestone__project_id', 'first')
    ) if pks else {}
    out = {}
    for p in projects:
        first = first_days.get(p.pk)
        out[p.pk] = PmsFigures(
            customer_name=p.customer_name,
            order_amount=p.contract_value,
            dc_capacity_kw=p.dc_capacity_kw,
            advance_month=first.replace(day=1) if first else None,
        )
    return out


def prefill_for_projects(projects, pms=None):
    """{project pk: Prefill} for the in-scope projects given (out-of-scope ones are left
    out). Same query count as pms_figures(), or none when `pms` (a pms_figures() result
    covering them) is passed. A Cancelled site gets its name only (answer 6); a
    non-positive contract value is not offered (the column must be > 0). The name is
    prefill_name()'s (ruling 11)."""
    projects = [p for p in projects if in_scope(p)]
    raw = pms if pms is not None else pms_figures(projects)
    out = {}
    for p in projects:
        pms_now = raw[p.pk]
        name = prefill_name(pms_now.customer_name)
        if p.status in NO_PREFILL_STATUSES:
            out[p.pk] = Prefill(name, None, None, None)
            continue
        amount = (pms_now.order_amount
                  if pms_now.order_amount and pms_now.order_amount > 0 else None)
        out[p.pk] = Prefill(
            customer_name=name,
            advance_month=pms_now.advance_month,
            sold_size_kw=round_sold_size(pms_now.dc_capacity_kw),
            order_amount=amount,
        )
    return out


def pms_changes_since_confirmation(record, pms=None):
    """[(field, value at confirmation, value now)] for each PMS figure that changed since
    `record` was confirmed (F6). Empty for an entered or hand-added record. `pms` may be
    passed (a PmsFigures from a page-wide pms_figures() call) to save the two queries."""
    if record.status != EpcProfitRecord.CONFIRMED or record.project_id is None:
        return []
    if pms is None:
        pms = pms_figures([record.project])[record.project_id]
    changes = []
    if pms.order_amount != record.pms_order_amount_at_confirm:
        changes.append(('order_amount', record.pms_order_amount_at_confirm, pms.order_amount))
    if pms.advance_month != record.pms_advance_month_at_confirm:
        changes.append(('advance_month', record.pms_advance_month_at_confirm, pms.advance_month))
    return changes


# ---------------------------------------------------------------------------
# Cleaning — before any lock
# ---------------------------------------------------------------------------

def _is_blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _clean_decimal(value, label, limit):
    """`value` as a 2-place Decimal > 0 below `limit`, or EpcProfitRefused."""
    if isinstance(value, float):
        # A float has already lost the paise; screens and the upload hand over text or
        # Decimal, so a float is a caller's bug, refused rather than rounded.
        raise EpcProfitRefused(f'The {label} must be given as a number with at most two '
                               f'decimal places.')
    try:
        number = Decimal(str(value).strip().replace(',', ''))
    except (InvalidOperation, ValueError):
        raise EpcProfitRefused(f'The {label} must be a number.')
    if not number.is_finite():
        raise EpcProfitRefused(f'The {label} must be a number.')
    if number <= 0:
        raise EpcProfitRefused(f'The {label} must be more than zero.')
    if number != number.quantize(MONEY_PLACES):
        raise EpcProfitRefused(f'The {label} can have at most two decimal places.')
    if number >= limit:
        raise EpcProfitRefused(f'The {label} is too large.')
    return number.quantize(MONEY_PLACES)


def _clean_month(value):
    """`value` as the 1st of its month, not after the current month in IST, or
    EpcProfitRefused. Takes a date, an aware datetime, or text 'YYYY-MM' / 'YYYY-MM-DD'."""
    if isinstance(value, datetime.datetime):
        # A datetime is a date subclass; take its IST calendar day, never its UTC one.
        value = (timezone.localtime(value).date() if timezone.is_aware(value)
                 else value.date())
    elif isinstance(value, str):
        text = value.strip()
        try:
            if len(text) == 7:
                value = datetime.date.fromisoformat(text + '-01')
            else:
                value = datetime.date.fromisoformat(text)
        except ValueError:
            raise EpcProfitRefused('The advance month must be a month, like 2026-05.')
    if not isinstance(value, datetime.date):
        raise EpcProfitRefused('The advance month must be a month, like 2026-05.')
    month = value.replace(day=1)
    # timezone.localdate() is today in Asia/Kolkata: at 00:30 IST on the 1st the UTC date
    # is still last month, and the IST month is the one the person means.
    if month > timezone.localdate().replace(day=1):
        raise EpcProfitRefused('The advance month cannot be after this month.')
    # G12: the writer, not the screen, holds the earliest month, so the upload and any
    # later caller get the same refusal.
    if month < MONTH_FLOOR:
        raise EpcProfitRefused('The advance month cannot be before January 2020.')
    return month


def _clean_figure(name, value):
    if name == 'advance_month':
        return _clean_month(value)
    if name == 'sold_size_kw':
        return _clean_decimal(value, FIGURE_LABELS[name], SIZE_LIMIT)
    return _clean_decimal(value, FIGURE_LABELS[name], MONEY_LIMIT)


def clean_figure(name, value):
    """FIN-P-B2b (answer 7): the writer's own check of one figure, for a caller that must
    know before writing whether a value would be refused (the Excel upload's preview).
    Returns the cleaned value (the 1st of the month, or a 2-place Decimal) or raises
    EpcProfitRefused with the writer's own message. `value` must not be blank. No query.
    Public so the upload never imports a private name; save_figures runs the same check."""
    if name not in FIGURES:
        raise EpcProfitRefused(f'Unknown figure: {name}.')
    return _clean_figure(name, value)


def _clean_name(name):
    name = (name or '').strip()
    if not name:
        raise EpcProfitRefused('Enter the customer name.')
    if len(name) > EpcProfitRecord._meta.get_field('customer_name').max_length:
        raise EpcProfitRefused('The customer name is too long.')
    return name


def _required_note(note, message):
    note = (note or '').strip()
    if not note:
        raise EpcProfitRefused(message)
    return note


def _clean_source(source):
    if source == EpcProfitRecord.SOURCE_CALCULATED:
        # F18: the calculated direct cost comes from purchases, bills and expenses, which
        # a later session adds; until then nobody may store a figure claiming that source.
        raise EpcProfitRefused('A calculated direct cost cannot be saved yet.')
    if source not in CALLER_SOURCES:
        raise EpcProfitRefused('The source must be typed or uploaded.')
    return source


@dataclass(frozen=True)
class _Request:
    """One save, cleaned: what to set, what to clear, and the name / complete changes."""
    values: dict          # figure -> cleaned value
    clear: frozenset      # figures to clear
    source: str
    complete: object      # True / False / None (no change)
    customer_name: object  # cleaned name or None (no change)


def _clean_request(values, clear, source, complete, customer_name):
    values = dict(values or {})
    unknown = (set(values) | set(clear or ())) - set(FIGURES)
    if unknown:
        raise EpcProfitRefused(f'Unknown figure: {", ".join(sorted(unknown))}.')
    source = _clean_source(source)
    cleaned = {name: _clean_figure(name, value)
               for name, value in values.items() if not _is_blank(value)}
    clear = frozenset(clear or ())
    both = clear & set(cleaned)
    if both:
        raise EpcProfitRefused(
            f'The {FIGURE_LABELS[sorted(both)[0]]} cannot be set and cleared in one save.')
    if complete not in (None, True, False):
        raise EpcProfitRefused('"Complete" must be yes or no.')
    name = None if _is_blank(customer_name) else _clean_name(customer_name)
    return _Request(cleaned, clear, source, complete, name)


def _check_request_allowed(user, project, request):
    """Per-figure permission (F17, F19, answer 11), asked before the lock and again under
    it. Finance may do everything; the site's BD may set the order amount only."""
    # Finance enters every figure, on every record (F11, F17).
    if user_can_enter_epc_profit(user):
        return
    # Anyone else must be the site's own BD, and then only for the order amount (F19):
    # BD never sees or enters cost, month or size, and does not own a hand-added customer.
    if not user_can_enter_epc_order_amount(user, project):
        raise EpcProfitRefused('Only Finance, or the site\'s BD for its order amount, can '
                               'enter these figures.')
    if set(request.values) - {'order_amount'}:
        raise EpcProfitRefused('A BD can enter only the order amount.')
    # Answer 11: a BD changes the order amount but never empties it.
    if request.clear:
        raise EpcProfitRefused('Only Finance can clear a figure.')
    if request.complete is not None:
        raise EpcProfitRefused('Only Finance can mark the direct cost complete.')
    if request.customer_name is not None:
        raise EpcProfitRefused('Only Finance can change the customer name.')


# ---------------------------------------------------------------------------
# Shared pieces
# ---------------------------------------------------------------------------

def _text(value):
    """A value as the history stores it."""
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'yes' if value else 'no'
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.isoformat()
    return str(value)


def _person(profile):
    if profile is None:
        return ''
    user = profile.user
    return user.get_full_name() or user.username


def _lock_record(pk):
    """The record row, locked until the transaction ends (alone; see LOCKING above)."""
    try:
        return EpcProfitRecord.objects.select_for_update().get(pk=pk)
    except EpcProfitRecord.DoesNotExist:
        raise EpcProfitRefused('This customer record no longer exists.')


def _fresh_project(project_id):
    """The record's project as it stands now, or None for a hand-added customer."""
    if project_id is None:
        return None
    return Project.objects.get(pk=project_id)


def _refuse_if_confirmed(record):
    if record.status == EpcProfitRecord.CONFIRMED:
        raise EpcProfitRefused('This customer\'s figures are confirmed. The Finance Head '
                               'must undo the confirmation before anything changes.')


class _History:
    """History rows collected during one write, saved once the record has a pk."""

    def __init__(self, profile, now, via=''):
        self.profile = profile
        self.now = now
        self.via = via        # J13: VIA_EXCEL_UPLOAD on an upload's rows, else ''
        self.rows = []

    def add(self, action, field='', old='', new='', source='', note=''):
        # J13: the rows a save writes (created, set, cleared) never carry a person's note,
        # so the upload's marker goes in the same column without hiding one.
        self.rows.append(dict(action=action, field=field, old_value=_text(old),
                              new_value=_text(new), source=source, note=note or self.via))

    def save(self, record):
        for row in self.rows:
            EpcProfitHistory.objects.create(
                record=record, at=self.now, by=self.profile,
                by_role=self.profile.role, **row)


def _apply(record, profile, request, prefill, history):
    """Apply a cleaned, permitted request to `record` in memory. Returns True when
    anything changed. Writes nothing to the database."""
    changed = False
    cost_changed = False
    for name in FIGURES:
        prefix = FIGURE_PREFIX[name]
        old = getattr(record, name)
        if name in request.values:
            new = request.values[name]
            if new == old:
                continue   # the same value again is no change: source and history kept
            source = request.source
            # Answer 4: a value equal to the live PMS pre-fill is a PMS figure, however
            # it reached us (accepted on screen or uploaded).
            if (name in PMS_FIGURES and prefill is not None
                    and getattr(prefill, name) is not None
                    and getattr(prefill, name) == new):
                source = EpcProfitRecord.SOURCE_PMS
            setattr(record, name, new)
            setattr(record, f'{prefix}_source', source)
            setattr(record, f'{prefix}_entered_by', profile)
            setattr(record, f'{prefix}_entered_role', profile.role)
            history.add(EpcProfitHistory.SET, name, old, new, source=source)
            changed = True
            cost_changed = cost_changed or name == 'direct_cost'
        elif name in request.clear and old is not None:
            setattr(record, name, None)
            setattr(record, f'{prefix}_source', '')
            setattr(record, f'{prefix}_entered_by', None)
            setattr(record, f'{prefix}_entered_role', '')
            history.add(EpcProfitHistory.CLEARED, name, old, '')
            changed = True
            cost_changed = cost_changed or name == 'direct_cost'

    # Task 4: a new or cleared direct cost is not "complete" until someone says so again,
    # unless this same save says so.
    if cost_changed and record.direct_cost_complete and request.complete is not True:
        record.direct_cost_complete = False
        history.add(EpcProfitHistory.SET, 'direct_cost_complete', True, False)
        changed = True
    if request.complete is not None and request.complete != record.direct_cost_complete:
        if request.complete and record.direct_cost is None:
            raise EpcProfitRefused('Enter the direct cost before marking it complete.')
        history.add(EpcProfitHistory.SET, 'direct_cost_complete',
                    record.direct_cost_complete, request.complete)
        record.direct_cost_complete = request.complete
        changed = True

    if request.customer_name is not None and request.customer_name != record.customer_name:
        history.add(EpcProfitHistory.SET, 'customer_name', record.customer_name,
                    request.customer_name)
        record.customer_name = request.customer_name
        changed = True
    return changed


def _stamp(record, profile, now):
    record.updated_by = profile
    record.updated_at = now


# ---------------------------------------------------------------------------
# Writers
# ---------------------------------------------------------------------------

def save_figures(user, *, project=None, record=None, values=None, clear=(),
                 source=EpcProfitRecord.SOURCE_TYPED, complete=None, customer_name=None,
                 expected_version=None, via=''):
    """Set, change or clear figures on a customer's record; returns the record.

    Pass `project` from the entry screen's live list: the first save creates the site's
    record (F16), later ones change it. Pass `record` for an existing record, hand-added
    customers included. `values` maps figure -> value (blank = no change); `clear` names
    figures to empty (Finance only); `complete` True/False marks the direct cost; and
    `customer_name` renames (Finance only). `expected_version` is the version the
    caller's form was drawn with (G9; NEW_VERSION for a site with no record then), or
    None to skip the check. `via` (FIN-P-B2b J13) is VIA_EXCEL_UPLOAD when the Excel upload
    saves, stored in the note of every history row this save writes. Access: active
    Finance for everything; the site's own BD for the order amount only.

    Inside a caller's transaction this runs as a savepoint and holds its row lock until
    the caller commits; a refusal raises out of it, so the caller's whole transaction
    rolls back unless the caller catches it (the upload does not).
    """
    if (project is None) == (record is None):
        raise EpcProfitRefused('Save against either a site or a customer record.')
    if via not in VIA_MARKERS:
        raise EpcProfitRefused('Unknown save marker.')
    request = _clean_request(values, clear, source, complete, customer_name)
    profile = user.profile
    # First check against what the caller holds; the same check runs again under the lock.
    _check_request_allowed(user, project if project is not None else record.project, request)

    with transaction.atomic():
        now = timezone.now()
        if project is not None:
            # The site's record if one exists, locked; None means this is the first save.
            current = EpcProfitRecord.objects.select_for_update().filter(
                project_id=project.pk).first()
            if current is None:
                # G9: a form drawn for an existing record finds none (cannot happen while
                # records are never deleted, but the check costs nothing).
                _check_version(None, expected_version)
                created = _create_for_project(user, profile, project.pk, request, now, via)
                if created is not None:
                    return created
                # Lost a race with another first save for the same site: carry on as an
                # ordinary change to the record that one created — unless the caller drew
                # its form before that record existed, which the version check refuses.
                current = EpcProfitRecord.objects.select_for_update().get(project_id=project.pk)
        else:
            current = _lock_record(record.pk)
        _check_version(current, expected_version)
        return _change(user, profile, current, request, now, via)


def _create_for_project(user, profile, project_pk, request, now, via=''):
    """The first save for a site (F16). Returns the new record, or None when another
    save created the site's record first (the one-to-one refused this one)."""
    fresh = _fresh_project(project_pk)
    # F7 / scope: only a live, Residential, non-test site gets a record. Cancelled is
    # allowed (answer 6).
    if not in_scope(fresh):
        raise EpcProfitRefused('This site is not part of the EPC profit report.')
    # Recheck against the site as it is now: its BD may have changed since the page.
    _check_request_allowed(user, fresh, request)
    prefill = prefill_for_projects([fresh]).get(fresh.pk)
    rec = EpcProfitRecord(
        project=fresh,
        # Answer 3 of the follow-up: the name is identity, so it comes from the site even
        # on a Cancelled one; Finance may rename it in this same save. B2 ruling 11: a
        # repeated "X - X" is stored once (prefill_name); the project keeps its own.
        customer_name=_clean_name(prefill_name(fresh.customer_name)),
        created_by=profile, created_at=now,
    )
    _stamp(rec, profile, now)
    history = _History(profile, now, via)
    history.add(EpcProfitHistory.CREATED, new=rec.customer_name)
    if not _apply(rec, profile, request, prefill, history):
        raise EpcProfitRefused('There is nothing to save.')
    try:
        # A savepoint, so a losing race leaves the outer transaction usable.
        with transaction.atomic():
            rec.save()
    except IntegrityError:
        if EpcProfitRecord.objects.filter(project_id=project_pk).exists():
            return None
        raise
    history.save(rec)
    return rec


def _change(user, profile, rec, request, now, via=''):
    """A change to an existing, locked record. Its project may since have left scope;
    the record is still Finance's and stays editable (answer 7)."""
    _refuse_if_confirmed(rec)
    fresh = _fresh_project(rec.project_id)
    _check_request_allowed(user, fresh, request)
    prefill = prefill_for_projects([fresh]).get(fresh.pk) if fresh is not None else None
    history = _History(profile, now, via)
    if not _apply(rec, profile, request, prefill, history):
        return rec
    _stamp(rec, profile, now)
    rec.save()
    history.save(rec)
    return rec


def add_by_hand(user, customer_name, *, values=None, source=EpcProfitRecord.SOURCE_TYPED,
                complete=None):
    """Add a customer that has no PMS project (F7); returns the record. Access: active
    Finance only — BD supplies amounts for their own sites, never new customers."""
    # F7 / F11: adding a customer is Finance's; the report's customer list is otherwise
    # the PMS site list.
    if not user_can_enter_epc_profit(user):
        raise EpcProfitRefused('Only Finance can add a customer by hand.')
    name = _clean_name(customer_name)
    request = _clean_request(values, (), source, complete, None)
    profile = user.profile
    with transaction.atomic():
        now = timezone.now()
        rec = EpcProfitRecord(customer_name=name, created_by=profile, created_at=now)
        _stamp(rec, profile, now)
        history = _History(profile, now)
        history.add(EpcProfitHistory.ADDED_BY_HAND, new=name)
        _apply(rec, profile, request, None, history)
        rec.save()
        history.save(rec)
        return rec


def confirm(user, record, *, expected_version=None):
    """Confirm and lock a complete row (F4, F5, F6); returns the record. Stores what PMS
    holds now (order amount, advance month) beside it. `expected_version`: G9, as in
    save_figures. Access: the Finance Head only, including on rows he entered himself."""
    # F4: confirming is the Finance Head's; other Finance users enter, he confirms.
    if not user_can_confirm_epc_profit(user):
        raise EpcProfitRefused('Only the Finance Head can confirm.')
    profile = user.profile
    with transaction.atomic():
        rec = _lock_record(record.pk)
        if not user_can_confirm_epc_profit(user):
            raise EpcProfitRefused('Only the Finance Head can confirm.')
        _check_version(rec, expected_version)
        _refuse_if_confirmed(rec)
        if rec.left_out:
            raise EpcProfitRefused('This customer is left out of the report. Bring it back '
                                   'before confirming.')
        blockers = confirm_blockers(rec)
        if blockers:
            raise EpcProfitRefused(blockers[0])
        fresh = _fresh_project(rec.project_id)
        pms = None
        if fresh is not None:
            # Answer 7: a site that has since become test data or another type is no
            # longer a Residential customer; a soft-deleted one still is for Finance.
            if fresh.project_type != SCOPE_PROJECT_TYPE or fresh.is_test:
                raise EpcProfitRefused('The linked site is no longer a live Residential '
                                       'site, so this row cannot be confirmed.')
            pms = pms_figures([fresh])[fresh.pk]
        now = timezone.now()
        rec.status = EpcProfitRecord.CONFIRMED
        rec.confirmed_by = profile
        rec.confirmed_at = now
        rec.pms_order_amount_at_confirm = pms.order_amount if pms else None
        rec.pms_advance_month_at_confirm = pms.advance_month if pms else None
        _stamp(rec, profile, now)
        rec.save()
        history = _History(profile, now)
        history.add(EpcProfitHistory.CONFIRMED,
                    new=(f'PMS order amount {_text(rec.pms_order_amount_at_confirm) or "none"}; '
                         f'PMS advance month {_text(rec.pms_advance_month_at_confirm) or "none"}'))
        history.save(rec)
        return rec


def undo_confirm(user, record, note, *, expected_version=None):
    """Undo a confirmation (F6): the row returns to entered and may be edited. The undo's
    history row keeps who had confirmed, when, and the PMS snapshot (answer 9).
    `expected_version`: G9. Access: the Finance Head only, with a note."""
    # Follow-up answer 1: undo unlocks the row, so it stays with the one who confirms.
    if not user_can_confirm_epc_profit(user):
        raise EpcProfitRefused('Only the Finance Head can undo a confirmation.')
    note = _required_note(note, 'Say why the confirmation is being undone.')
    profile = user.profile
    with transaction.atomic():
        rec = _lock_record(record.pk)
        if not user_can_confirm_epc_profit(user):
            raise EpcProfitRefused('Only the Finance Head can undo a confirmation.')
        _check_version(rec, expected_version)
        if rec.status != EpcProfitRecord.CONFIRMED:
            raise EpcProfitRefused('This row is not confirmed.')
        confirmer = rec.confirmed_by
        old = (f'confirmed by {_person(confirmer)} ({confirmer.role if confirmer else ""}) '
               f'at {_text(timezone.localtime(rec.confirmed_at))}; '
               f'PMS order amount {_text(rec.pms_order_amount_at_confirm) or "none"}; '
               f'PMS advance month {_text(rec.pms_advance_month_at_confirm) or "none"}')
        now = timezone.now()
        rec.status = EpcProfitRecord.ENTERED
        rec.confirmed_by = None
        rec.confirmed_at = None
        rec.pms_order_amount_at_confirm = None
        rec.pms_advance_month_at_confirm = None
        _stamp(rec, profile, now)
        rec.save()
        history = _History(profile, now)
        history.add(EpcProfitHistory.UNDONE, old=old, note=note)
        history.save(rec)
        return rec


def leave_out(user, record, note, *, expected_version=None):
    """Leave a customer out of the report (F8), with a note; returns the record. Not on a
    confirmed row. Figures stay editable while left out. `expected_version`: G9. Access:
    active Finance only."""
    # F8 / F11: what the report includes is Finance's call; BD never touches it.
    if not user_can_enter_epc_profit(user):
        raise EpcProfitRefused('Only Finance can leave a customer out.')
    note = _required_note(note, 'Say why this customer is left out.')
    profile = user.profile
    with transaction.atomic():
        rec = _lock_record(record.pk)
        _check_version(rec, expected_version)
        return _leave_out_locked(user, profile, rec, note)


def _leave_out_locked(user, profile, rec, note):
    """leave_out's write on a record already locked and version-checked."""
    # Rechecked under the lock: the person may have been deactivated since the page.
    if not user_can_enter_epc_profit(user):
        raise EpcProfitRefused('Only Finance can leave a customer out.')
    _refuse_if_confirmed(rec)
    if rec.left_out:
        raise EpcProfitRefused('This customer is already left out.')
    now = timezone.now()
    rec.left_out = True
    rec.left_out_note = note
    _stamp(rec, profile, now)
    rec.save()
    history = _History(profile, now)
    history.add(EpcProfitHistory.LEFT_OUT, note=note)
    history.save(rec)
    return rec


def leave_out_site(user, project, note, *, expected_version=None):
    """Leave a site out of the report before anything was saved for it (FIN-P-B2 ruling
    1); returns the record. One transaction creates the site's record with no figures,
    left out with the note, and writes its two history rows (created, left out). If the
    site has a record by then, that record is left out instead — unless the caller drew
    its form before the record existed (expected_version NEW_VERSION), which is refused
    as stale (G9). Access: active Finance only."""
    # F8 / F11: what the report includes is Finance's call; BD never touches it.
    if not user_can_enter_epc_profit(user):
        raise EpcProfitRefused('Only Finance can leave a customer out.')
    note = _required_note(note, 'Say why this customer is left out.')
    profile = user.profile
    with transaction.atomic():
        current = EpcProfitRecord.objects.select_for_update().filter(
            project_id=project.pk).first()
        if current is not None:
            _check_version(current, expected_version)
            return _leave_out_locked(user, profile, current, note)
        _check_version(None, expected_version)
        if not user_can_enter_epc_profit(user):
            raise EpcProfitRefused('Only Finance can leave a customer out.')
        fresh = _fresh_project(project.pk)
        # Scope as for a first save: a live, Residential, non-test site (Cancelled allowed).
        if not in_scope(fresh):
            raise EpcProfitRefused('This site is not part of the EPC profit report.')
        now = timezone.now()
        rec = EpcProfitRecord(
            project=fresh, customer_name=_clean_name(prefill_name(fresh.customer_name)),
            created_by=profile, created_at=now, left_out=True, left_out_note=note)
        _stamp(rec, profile, now)
        history = _History(profile, now)
        history.add(EpcProfitHistory.CREATED, new=rec.customer_name)
        history.add(EpcProfitHistory.LEFT_OUT, note=note)
        try:
            # Savepoint: a first save for the same site that won the race makes the
            # one-to-one refuse this one; the refusal must not poison the caller.
            with transaction.atomic():
                rec.save()
        except IntegrityError:
            if EpcProfitRecord.objects.filter(project_id=project.pk).exists():
                raise EpcProfitRefused(STALE_MESSAGE)
            raise
        history.save(rec)
        return rec


def bring_back(user, record, note, *, expected_version=None):
    """Bring a left-out customer back into the report (F8), with a note; returns the
    record. The leave-out note moves to the history row. `expected_version`: G9. Access:
    active Finance only."""
    # F8 / F11: the reverse of leave_out, the same people.
    if not user_can_enter_epc_profit(user):
        raise EpcProfitRefused('Only Finance can bring a customer back.')
    note = _required_note(note, 'Say why this customer is brought back.')
    profile = user.profile
    with transaction.atomic():
        rec = _lock_record(record.pk)
        if not user_can_enter_epc_profit(user):
            raise EpcProfitRefused('Only Finance can bring a customer back.')
        _check_version(rec, expected_version)
        if not rec.left_out:
            raise EpcProfitRefused('This customer is not left out.')
        now = timezone.now()
        old_note = rec.left_out_note
        rec.left_out = False
        rec.left_out_note = ''
        _stamp(rec, profile, now)
        rec.save()
        history = _History(profile, now)
        history.add(EpcProfitHistory.BROUGHT_BACK, old=old_note, note=note)
        history.save(rec)
        return rec


def link_to_project(user, record, project):
    """Link a hand-added customer to a site (F7); returns the record. Never changes a
    figure (answer 10). Refused on a confirmed row, an already-linked record, a site
    outside scope, or a site that already has a record. Access: active Finance only."""
    # F7 / F11: linking decides which site a Finance record speaks for; Finance only.
    if not user_can_enter_epc_profit(user):
        raise EpcProfitRefused('Only Finance can link a customer to a site.')
    profile = user.profile
    with transaction.atomic():
        rec = _lock_record(record.pk)
        if not user_can_enter_epc_profit(user):
            raise EpcProfitRefused('Only Finance can link a customer to a site.')
        _refuse_if_confirmed(rec)
        if rec.project_id is not None:
            raise EpcProfitRefused('This customer is already linked to a site.')
        fresh = _fresh_project(project.pk)
        if not in_scope(fresh):
            raise EpcProfitRefused('This site is not part of the EPC profit report.')
        if EpcProfitRecord.objects.filter(project_id=fresh.pk).exists():
            raise EpcProfitRefused('This site already has a customer record.')
        now = timezone.now()
        rec.project = fresh
        _stamp(rec, profile, now)
        try:
            # Savepoint: a record created for the site since the check above makes the
            # one-to-one refuse this save, and the refusal must not poison the caller.
            with transaction.atomic():
                rec.save()
        except IntegrityError:
            raise EpcProfitRefused('This site already has a customer record.')
        history = _History(profile, now)
        history.add(EpcProfitHistory.LINKED, new=fresh.project_id)
        history.save(rec)
        return rec


# ---------------------------------------------------------------------------
# FIN-P-B2 — reads for the EPC costs screen. Nothing below writes.
# ---------------------------------------------------------------------------

#: The screen's tabs (G2). Every row is in exactly one of the first four, except a
#: Cancelled site's, which is in All only (G11).
TAB_FILL, TAB_READY, TAB_CONFIRMED, TAB_LEFT, TAB_ALL = (
    'fill', 'ready', 'confirmed', 'left', 'all')
WORK_TABS = (TAB_FILL, TAB_READY, TAB_CONFIRMED, TAB_LEFT)
TAB_LABELS = {
    TAB_FILL: 'To fill', TAB_READY: 'Ready to confirm', TAB_CONFIRMED: 'Confirmed',
    TAB_LEFT: 'Left out', TAB_ALL: 'All',
}
#: Not a tab: the work-tab slot of a Cancelled site's row (All only).
CANCELLED_ONLY = 'cancelled'


def tab_of(record, project):
    """The work tab a row belongs to (G2, G11), or CANCELLED_ONLY. `record` may be None
    (nothing saved yet); `project` may be None (hand-added). No query.

    A Cancelled site's row is in All only, whatever its record says (G11). A record whose
    site was deleted, or left scope, stays in the tab its record puts it in (G11, B2
    ruling 3). Otherwise: left out, then confirmed, then Ready to confirm when
    confirm_blockers() has nothing to say, else To fill."""
    if project is not None and project.status in NO_PREFILL_STATUSES:
        return CANCELLED_ONLY
    if record is None:
        return TAB_FILL
    if record.left_out:
        return TAB_LEFT
    if record.status == EpcProfitRecord.CONFIRMED:
        return TAB_CONFIRMED
    if not confirm_blockers(record):
        return TAB_READY
    return TAB_FILL


@dataclass
class EntryRow:
    """One row of the EPC costs screen: a site with or without a record, or a record
    whose site is gone or hand-added. Figures are raw (Decimal / date / None); the view
    formats them."""
    key: str                  # 'p<project pk>' for a site's row, 'r<record pk>' otherwise; stable across the first save
    project: object           # Project or None (hand-added)
    record: object            # EpcProfitRecord or None (nothing saved yet)
    prefill: object           # Prefill or None (site out of scope, hand-added)
    pms: object               # PmsFigures or None (hand-added)
    handover_done: bool       # F13: the site's Customer Handover task is Done (and applicable)
    tab: str                  # a WORK_TABS value or CANCELLED_ONLY
    name: str                 # the record's name, else the pre-filled one
    figures: dict = field(default_factory=dict)   # figure -> (value, from_pms); from_pms = unsaved PMS pre-fill
    version: str = NEW_VERSION
    sort_key: tuple = ()

    @property
    def costs_needed(self):
        """F13: handed over, and the direct cost is not complete (or nothing saved)."""
        return self.handover_done and (self.record is None
                                       or not self.record.direct_cost_complete)

    @property
    def is_draft(self):
        return self.project is not None and self.project.status == 'Draft'

    @property
    def is_cancelled(self):
        return self.tab == CANCELLED_ONLY

    @property
    def site_deleted(self):
        return self.project is not None and self.project.is_deleted

    @property
    def site_out_of_scope(self):
        """B2 ruling 3: a linked site that became test data or another type."""
        return (self.project is not None and not self.project.is_deleted
                and not in_scope(self.project))

    @property
    def missing(self):
        """What the row still lacks before it can be confirmed, in plain words: figures
        with no value at all (a PMS pre-fill counts as a value: saving keeps it, G6), then
        the "all costs are in" tick. Empty for confirmed and left-out rows."""
        if self.tab in (TAB_CONFIRMED, TAB_LEFT):
            return []
        out = [FIGURE_LABELS[name] for name in FIGURES if self.figures[name][0] is None]
        if (self.figures['direct_cost'][0] is not None
                and not (self.record is not None and self.record.direct_cost_complete)):
            out.append('"All costs are in" tick')
        return out

    @property
    def profit(self):
        """G7: on the order amount and direct cost shown (saved or pre-filled)."""
        return profit_of(self.figures['order_amount'][0], self.figures['direct_cost'][0])

    @property
    def pms_changes(self):
        """F6: what PMS changed since this row was confirmed, [] otherwise."""
        if self.record is None or self.pms is None:
            return []
        return pms_changes_since_confirmation(self.record, pms=self.pms)

    def matches(self, q):
        """Search (G2): customer name (Finance's or the site's) or project code, any case."""
        if not q:
            return True
        q = q.casefold()
        texts = [self.name]
        if self.project is not None:
            texts += [self.project.customer_name, self.project.project_id]
        return any(q in (t or '').casefold() for t in texts)


def _row(key, project, record, prefill, pms, handover_done):
    figures = {}
    confirmed = record is not None and record.status == EpcProfitRecord.CONFIRMED
    for name in FIGURES:
        saved = getattr(record, name) if record is not None else None
        if saved is not None:
            figures[name] = (saved, False)
        elif (not confirmed and prefill is not None and name in PMS_FIGURES
              and getattr(prefill, name) is not None):
            # G4: a figure not saved yet shows its PMS pre-fill, marked as such. A
            # confirmed row shows only what was confirmed.
            figures[name] = (getattr(prefill, name), True)
        else:
            figures[name] = (None, False)
    if record is not None:
        name = record.customer_name
    elif prefill is not None:
        name = prefill.customer_name
    else:
        name = prefill_name(project.customer_name) if project is not None else ''
    created = (project.created_at if project is not None else record.created_at)
    row = EntryRow(key=key, project=project, record=record, prefill=prefill, pms=pms,
                   handover_done=handover_done, tab=tab_of(record, project), name=name,
                   figures=figures, version=record_version(record))
    # G3 and B2 ruling 2: costs needed first, then the oldest site (created_at, then pk);
    # Draft sites after every other row. Used for every tab, so a row keeps its place
    # when it moves between them.
    row.sort_key = (row.is_draft, not row.costs_needed, created,
                    0 if project is not None else 1,
                    project.pk if project is not None else record.pk)
    return row


def entry_rows():
    """Every row of the EPC costs screen, sorted (G3): one per in-scope Residential site
    (F16: no record needed), and one per record whose site is not in scope (deleted, test,
    another type) or that has no site. THREE QUERIES whatever the number of sites:

        1. in-scope sites, each with whether its Customer Handover task is Done (F13) as
           an EXISTS subquery — template code CUSTOMER_HANDOVER, the stable identity
           om_residential uses; Not Applicable tasks do not count (B2 ruling 4);
        2. every record, with its site and confirmer joined;
        3. the confirmed-M1 receipt aggregate behind every site's advance month
           (pms_figures), shared by the pre-fill and the F6 comparison.
    """
    handover_done = Task.objects.filter(
        applicable_tasks_q(), phase__project=OuterRef('pk'),
        template_task__code=ResidentialHandover.TASK_CODE, status=Task.DONE)
    projects = list(
        Project.objects.filter(project_type=SCOPE_PROJECT_TYPE, is_deleted=False,
                               is_test=False)
        .annotate(epc_handover_done=Exists(handover_done)))
    records = list(EpcProfitRecord.objects.select_related(
        'project', 'confirmed_by__user'))
    by_project = {r.project_id: r for r in records if r.project_id is not None}
    in_scope_ids = {p.pk for p in projects}
    others = [r for r in records if r.project_id not in in_scope_ids]
    # One aggregate for every site the screen shows: the in-scope ones and the sites of
    # records that left scope (their confirmed rows still compare against PMS, F6).
    all_sites = projects + [r.project for r in others if r.project is not None]
    pms = pms_figures(all_sites)
    prefill = prefill_for_projects(projects, pms=pms)

    rows = [_row(f'p{p.pk}', p, by_project.get(p.pk), prefill.get(p.pk), pms[p.pk],
                 p.epc_handover_done)
            for p in projects]
    for r in others:
        site = r.project
        rows.append(_row(f'p{site.pk}' if site is not None else f'r{r.pk}', site, r, None,
                         pms.get(site.pk) if site is not None else None, False))
    rows.sort(key=lambda row: row.sort_key)
    return rows


def rows_in_tab(rows, tab):
    """The rows a tab shows: All shows every row (Cancelled included); a work tab shows
    its own."""
    if tab == TAB_ALL:
        return list(rows)
    return [r for r in rows if r.tab == tab]


def tab_counts(rows):
    """{tab: count} for the five tabs, from the rows given (G2: counts agree with what
    each tab lists, after the search)."""
    counts = {tab: 0 for tab in WORK_TABS}
    for r in rows:
        if r.tab in counts:
            counts[r.tab] += 1
    counts[TAB_ALL] = len(rows)
    return counts


def form_figures(record, posted):
    """(values, clear) for one row form of the screen (G5, B2 ruling 8). A filled field
    sets its figure (G6: pre-filled values are submitted and saved too); a field emptied
    of a figure the record holds clears it (Finance only, which the writer enforces); an
    empty field for a figure the record lacks is no change. `record` is the record as
    read for the request, or None; a stale read is caught by the version check."""
    values, clear = {}, []
    for name in FIGURES:
        text = (posted.get(name) or '').strip()
        if text:
            values[name] = text
        elif record is not None and getattr(record, name) is not None:
            clear.append(name)
    return values, clear


def record_for_screen(pk):
    """The record with this pk and its site, or None. One query."""
    return EpcProfitRecord.objects.select_related('project').filter(pk=pk).first()


def record_for_site(project_id):
    """The record of the site with this pk, or None. One query."""
    return EpcProfitRecord.objects.filter(project_id=project_id).first()


def history_for(record):
    """The record's history, newest first (G10), with who did each thing. One query.
    Read only: this is the module's one read of EpcProfitHistory (the tripwire test allows
    .filter here and nowhere else)."""
    return list(EpcProfitHistory.objects.filter(record_id=record.pk)
                .select_related('by__user').order_by('-at', '-pk'))


# ---------------------------------------------------------------------------
# FIN-P-B3 — the EPC revenue and expenses report (read only)
# ---------------------------------------------------------------------------
#
# ONE function, profit_report(), works out every figure the report shows: the rows, the
# lots, the totals, what is left out and how many customers are not ready. The page
# (views_epc_profit.epc_report_page), the Excel download (epc_profit_excel) and the tests
# all read its result and calculate nothing of their own, so the page and the Excel can
# never disagree (B3 stop condition). The Excel holds plain values, never formulas (B3
# change to H8): formulas openpyxl writes have no stored result and show blank in phone
# and email previews.

#: F14: the period switch's value for every year at once. FIN-P-B4 K4: also the default,
#: and what an unknown value falls back to (answer 1): Finance's sheet is all-time.
PERIOD_ALL = 'all'

#: FIN-P-B4 K1: the lots are size bands on the confirmed sold size, and these two limits
#: are the only place the bands are defined: below the first is the small band, from the
#: first to the second (both included) the middle band, above the second the large band.
#: 3.10 is in the small band, 4 and 6 in the middle one, 6.60 in the large one.
LOT_BAND_LIMITS = (Decimal('4'), Decimal('6'))

#: K1 / answer 4: the bands' names as Finance's sheet writes them (plain hyphen), in band
#: order. Finance's names, not a restatement of the limits above: "3 kW" is the small band
#: whatever sizes it holds.
LOT_BAND_LABELS = ('3 kW', '4-6 kW', '>6 kW')

#: Answer 3: Average Margin and profit per kW are averages, shown in whole rupees.
RUPEE = Decimal('1')

#: F14: the financial year runs April to March.
FY_START_MONTH = 4

#: Finance's own sheet: its title and its ten columns, in its order (B3 ruling).
REPORT_TITLE = 'EPC Project wise Revenue and Expenses'
REPORT_COLUMNS = (
    'S. No.', 'Customer Name', 'Month', 'Capacity', 'Order Amount Including GST',
    'Direct Cost', 'Profit/(Loss)', 'Profit %age', 'Lot of', 'Average Margin',
)

#: FIN-P-B5 P2: facts PMS already holds about each customer's site, after Finance's
#: columns, in this order on the page and in the Excel. Read live from the site each time
#: the report is built and never stored in the record or its history (P1): they are facts
#: about the project, not Finance's figures. Completion Deadline is left out (Zuber,
#: 12 Dec): target_commissioning_date holds Zoho's deal close date on most sites, not a
#: deadline, and the column comes back when BDs can enter one.
PROJECT_COLUMNS = ('Location', 'Status', 'Responsible BD', 'Completed On')

#: S13: a fact PMS does not hold yet.
NOT_SET = 'Not set'
#: P7: the site has no active handover record, so no completion date.
NOT_RECORDED = 'Not recorded'
#: P8: every project column of a customer with no site in PMS; and P5: the Responsible BD
#: of a completed site with no BD, where "Not set" would ask for something no longer due.
DASH = '—'
#: P4 (changed 12 Dec): the status a completed site shows instead of its project status.
HANDED_OVER = 'Handed over'
#: P7: marks a handover date submitted unchanged from the form's pre-fill, which is the
#: day someone clicked a task Done, not a date anyone confirmed.
NOT_CONFIRMED = '(not confirmed)'


def fy_of(month):
    """F14: the financial year a month falls in, as its starting calendar year: March 2027
    is FY 2026-27 (2026), April 2027 is FY 2027-28 (2027). No query."""
    return month.year if month.month >= FY_START_MONTH else month.year - 1


def fy_label(year):
    """'FY 2026-27' for 2026."""
    return f'FY {year}-{(year + 1) % 100:02d}'


def lot_band(size):
    """K1: the band a sold size falls in, 0 (below 4 kW), 1 (4 to 6 kW, both included) or
    2 (above 6 kW), from LOT_BAND_LIMITS. No query."""
    low, high = LOT_BAND_LIMITS
    if size < low:
        return 0
    if size <= high:
        return 1
    return 2


def lot_label(band, count):
    """K1: '3 kW (17 No.)', as Finance's Lot of column writes it."""
    return f'{LOT_BAND_LABELS[band]} ({count} No.)'


def whole_rupees(value):
    """Answer 3: an average to the whole rupee, half up (a loss rounds away from zero)."""
    return value.quantize(RUPEE, rounding=ROUND_HALF_UP)


def day_text(day):
    """'12 Mar 2026': how the report writes a day (FIN-P-B5 P9, the Excel's d mmm yyyy)."""
    return f'{day.day} {day:%b %Y}'


@dataclass(frozen=True)
class ProjectFacts:
    """FIN-P-B5: one line's project columns (P1-P8). The texts are final, so the page and
    the Excel show the same words; the completion date also stays a date, so the Excel can
    write a confirmed one as a real date (P9)."""
    location: str             # P3: the site's city as typed, NOT_SET when blank
    status: str               # P4: HANDED_OVER when completed, else the project status label
    bd: str                   # P5: the site BD's name; NOT_SET in progress, DASH when completed
    completed: bool           # handover record active OR Customer Handover task Done (Zuber, 12 Dec)
    completed_on: object      # P7: the active handover record's commissioning date, or None
    completed_on_prefilled: bool  # P7: that date came unchanged from the form's pre-fill
    completed_on_text: str    # '12 Mar 2026', '12 Mar 2026 (not confirmed)', NOT_RECORDED or DASH


#: P8: a customer with no site in PMS (added by hand) has nothing to read.
NO_PROJECT_FACTS = ProjectFacts(
    location=DASH, status=DASH, bd=DASH, completed=False, completed_on=None,
    completed_on_prefilled=False, completed_on_text=DASH)


def _facts_of(site):
    """The ProjectFacts of a site read by _project_facts(). No query: the BD and the three
    handover annotations came with the site.

    COMPLETED (Zuber, 12 Dec): an active handover record, OR the Customer Handover task
    Done. The task leg counts sites handed over before handover records existed (OM-R-B1),
    which are Done with no record. The rule decides only WHETHER a site is done, never a
    date: Completed On comes from the record alone (P7), never from a task's completed_at,
    which is the time someone clicked, so a site Done with no record shows "Not recorded".
    """
    has_record = site.epc_handover_on is not None
    completed = has_record or site.epc_handover_done
    if has_record:
        on_text = day_text(site.epc_handover_on)
        if site.epc_handover_prefilled:
            on_text = f'{on_text} {NOT_CONFIRMED}'
    else:
        on_text = NOT_RECORDED
    if site.bd_id is not None:
        bd = _person(site.bd)
    else:
        bd = DASH if completed else NOT_SET
    return ProjectFacts(
        # P3: as typed; no cleaning this session (the messy values are logged in
        # SECONDARY_FINDINGS). Only an empty or all-space city counts as blank.
        location=site.city if (site.city or '').strip() else NOT_SET,
        status=HANDED_OVER if completed else site.get_status_display(),
        bd=bd,
        completed=completed,
        completed_on=site.epc_handover_on,
        completed_on_prefilled=bool(has_record and site.epc_handover_prefilled),
        completed_on_text=on_text,
    )


def _project_facts(project_ids):
    """{site pk: ProjectFacts} for the report's lines (FIN-P-B5). ONE QUERY whatever the
    number of sites, none when `project_ids` is empty.

    Reads the sites by pk with NO is_deleted or scope filter, on purpose: a line whose site
    was deleted stays on the report (H5) and its facts are still read (P8). Each site comes
    with its BD's user (select_related) and three subquery annotations on the same row:
    the ACTIVE handover record's commissioning date and pre-fill flag (withdrawn rows are
    history; at most one active row per site, a database constraint), and whether the
    Customer Handover task is Done. That task leg is entry_rows()' F13 definition: found
    by template code, the stable identity om_residential uses, and a Not Applicable task
    does not count."""
    if not project_ids:
        return {}
    # order_by() clears the model's default ordering, which would join the project table
    # only to sort; at most one row is active, so there is nothing to order.
    active = ResidentialHandover.objects.filter(project=OuterRef('pk'),
                                                withdrawn_at__isnull=True).order_by()
    handover_done = Task.objects.filter(
        applicable_tasks_q(), phase__project=OuterRef('pk'),
        template_task__code=ResidentialHandover.TASK_CODE, status=Task.DONE)
    sites = (Project.objects.filter(pk__in=project_ids)
             .select_related('bd__user')
             .annotate(epc_handover_on=Subquery(active.values('commissioning_date')[:1]),
                       epc_handover_prefilled=Subquery(
                           active.values('commissioning_date_prefilled')[:1]),
                       epc_handover_done=Exists(handover_done)))
    return {site.pk: _facts_of(site) for site in sites}


@dataclass(frozen=True)
class ReportLine:
    """One customer in the report. Every figure is the record's own, confirmed one (F5)."""
    serial: int               # S. No., 1 upwards in the report's order (H2)
    record: object            # the confirmed EpcProfitRecord
    name: str                 # Finance's customer name, as saved
    month: object             # advance month, the 1st
    size: Decimal             # sold size in kW; its band (lot_band) is the lot (B4 K1)
    band: int                 # K1: 0, 1 or 2, LOT_BAND_LABELS' index
    band_first: bool          # the first line of its lot: the page rules a line above it
    order_amount: Decimal
    direct_cost: Decimal
    profit: Profit            # amount and margin (per cent, 2 places), GST-inclusive (F3)
    # K2: the lot's figures, on the lot's LAST line only (as Finance's sheet), else None.
    lot_label: object         # '3 kW (17 No.)'
    lot_count: object         # customers in the lot
    lot_average: object       # Average Margin: lot profit ÷ customers, whole rupees (answer 3)
    lot_margin: object        # Lot margin %: lot profit ÷ lot order amount, per cent, 2 places; page only
    pms_changes: tuple        # F6 / H6: what PMS changed since confirmation, () if nothing
    project_deleted: bool     # H5: the linked site was deleted in PMS; the line stays
    facts: ProjectFacts = NO_PROJECT_FACTS   # FIN-P-B5: Location, Status, Responsible BD, Completed On

    @property
    def is_loss(self):
        return self.profit.amount < 0


@dataclass(frozen=True)
class ReportTotals:
    """H3 (and the Excel's total row): over the report's lines."""
    customers: int
    capacity: Decimal         # total sold kW (B3 answer 2: the Excel's total row)
    order_amount: Decimal
    direct_cost: Decimal
    profit: object            # Profit on the totals (margin = total profit ÷ total order), None with no lines
    profit_per_kw: object     # B4 K5: total profit ÷ total kW, whole rupees (answer 3); None with no lines


@dataclass(frozen=True)
class ProfitReport:
    period: str               # PERIOD_ALL or a year as text, '2026'
    period_label: str         # 'FY 2026-27' or 'All years'
    periods: tuple            # ((value, label), …): current year, earlier years with confirmed rows, All
    lines: tuple
    totals: ReportTotals
    # H5, for the chosen period (B3 answer 3): confirmed rows left out of the report.
    not_shown_cancelled: int
    not_shown_out_of_scope: int   # test data or no longer Residential
    # H4, as of now and for every year: B2's own tab counts.
    to_fill: int
    to_fill_costs_needed: int     # of to_fill: handed over and the direct cost not complete
    waiting: int                  # Ready to confirm: waiting for the Finance Head
    left_out: int

    @property
    def not_shown(self):
        return self.not_shown_cancelled + self.not_shown_out_of_scope


def _report_excluded(project):
    """H5: a confirmed row whose site is now Cancelled, test data or not Residential is
    not in the report. Checked BEFORE deletion: a deleted test site is still test data,
    and only a site that belonged to the report stays as "Project deleted in PMS". A
    hand-added customer (no site) is never excluded (B3 answer 4). No query."""
    if project is None:
        return None
    if project.status in NO_PREFILL_STATUSES:
        return 'cancelled'
    if project.is_test or project.project_type != SCOPE_PROJECT_TYPE:
        return 'out_of_scope'
    return None


def profit_report(period=None, rows=None):
    """The EPC revenue and expenses report for `period` (F14): PERIOD_ALL, or a financial
    year's starting year as text ('2026'); None or anything unknown gives All (B4 K4,
    answer 1). THE ONE CALCULATION behind the page, the Excel and the tests.

    FOUR QUERIES whatever the number of customers: it reads entry_rows(), the EPC costs
    screen's own list (sites, records with their sites, and the receipt aggregate behind
    the F6 comparison), then the report's sites once more for their project columns
    (FIN-P-B5, _project_facts; skipped when no line has a site, so three), and works out
    everything else in Python. `rows` (an entry_rows() result) may be passed to reuse one
    already read. Writes nothing.

    Only confirmed rows are in it (F5). Order (B4 K3): size band, smallest first, then
    advance month, then customer name; the record pk breaks a tie so the order is stable.
    A lot (B4 K1) is every line in the same size band (lot_band), so 3 and 3.10 share one."""
    rows = entry_rows() if rows is None else rows
    current = fy_of(timezone.localdate())

    shown, excluded = [], []
    for row in rows:
        record = row.record
        if record is None or record.status != EpcProfitRecord.CONFIRMED:
            continue
        reason = _report_excluded(row.project)
        if reason is None:
            shown.append(row)
        else:
            excluded.append((row, reason))

    # B3 answer 1: the current year, then every earlier year back to the earliest
    # confirmed advance month, then All. Excluded rows count too: they are confirmed, and
    # a year holding only them must still be reachable for its H5 "not shown" line. A
    # confirmed month is never after the current one (the writer's G12 check), so no year
    # is later than `current`.
    earliest = min((fy_of(r.record.advance_month)
                    for r in shown + [row for row, _reason in excluded]), default=current)
    years = list(range(current, min(earliest, current) - 1, -1))
    periods = tuple((str(y), fy_label(y)) for y in years) + ((PERIOD_ALL, 'All years'),)
    # B4 K4 / answer 1: no period, or an unknown one, gives All, never an error page.
    if period not in dict(periods):
        period = PERIOD_ALL

    def in_period(record):
        return period == PERIOD_ALL or fy_of(record.advance_month) == int(period)

    shown = [r for r in shown if in_period(r.record)]
    shown.sort(key=lambda r: (lot_band(r.record.sold_size_kw), r.record.advance_month,
                              r.record.customer_name.casefold(), r.record.pk))

    # K1 / K2: each band's order amount, direct cost and customers, over the period's
    # lines only. Average Margin is the lot's total profit ÷ its customers, which equals
    # Finance's =AVERAGE() of the lines' profits.
    lots = {}
    for r in shown:
        band = lot_band(r.record.sold_size_kw)
        order, cost, count = lots.get(band, (Decimal(0), Decimal(0), 0))
        lots[band] = (order + r.record.order_amount, cost + r.record.direct_cost, count + 1)

    # FIN-P-B5: the project columns, for the period's lines only, in one query. Read here
    # rather than in entry_rows() so the EPC costs screen and the upload sheet, which also
    # read entry_rows(), pay nothing for columns they do not show.
    facts = _project_facts([r.project.pk for r in shown if r.project is not None])

    lines = []
    for i, r in enumerate(shown):
        rec = r.record
        band = lot_band(rec.sold_size_kw)
        first = i == 0 or lot_band(shown[i - 1].record.sold_size_kw) != band
        # K2: the lot's figures go on its last line, as Finance's sheet puts them.
        last = i == len(shown) - 1 or lot_band(shown[i + 1].record.sold_size_kw) != band
        lot_order, lot_cost, lot_count = lots[band]
        lot_profit = profit_of(lot_order, lot_cost)
        lines.append(ReportLine(
            serial=i + 1, record=rec, name=rec.customer_name, month=rec.advance_month,
            size=rec.sold_size_kw, band=band, band_first=first,
            order_amount=rec.order_amount, direct_cost=rec.direct_cost,
            profit=profit_of(rec.order_amount, rec.direct_cost),
            lot_label=lot_label(band, lot_count) if last else None,
            lot_count=lot_count if last else None,
            lot_average=whole_rupees(lot_profit.amount / lot_count) if last else None,
            lot_margin=lot_profit.margin if last else None,
            pms_changes=tuple(r.pms_changes), project_deleted=r.site_deleted,
            facts=(facts[r.project.pk] if r.project is not None else NO_PROJECT_FACTS)))

    order_total = sum((ln.order_amount for ln in lines), Decimal(0))
    cost_total = sum((ln.direct_cost for ln in lines), Decimal(0))
    capacity = sum((ln.size for ln in lines), Decimal(0))
    profit_total = profit_of(order_total, cost_total) if lines else None
    totals = ReportTotals(
        customers=len(lines), capacity=capacity,
        order_amount=order_total, direct_cost=cost_total, profit=profit_total,
        # K5: Finance's "Avg Gross Margin per kw". A confirmed size is always above zero
        # (the writer's check), so a report with lines never divides by zero.
        profit_per_kw=whole_rupees(profit_total.amount / capacity) if lines else None)

    period_excluded = [reason for r, reason in excluded if in_period(r.record)]
    counts = tab_counts(rows)
    return ProfitReport(
        period=period,
        period_label=dict(periods)[period],
        periods=periods,
        lines=tuple(lines),
        totals=totals,
        not_shown_cancelled=period_excluded.count('cancelled'),
        not_shown_out_of_scope=period_excluded.count('out_of_scope'),
        to_fill=counts[TAB_FILL],
        to_fill_costs_needed=sum(1 for r in rows if r.tab == TAB_FILL and r.costs_needed),
        waiting=counts[TAB_READY],
        left_out=counts[TAB_LEFT],
    )
