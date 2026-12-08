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
"""
import datetime
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.db.models import Min
from django.utils import timezone

from .models import (
    EpcProfitHistory,
    EpcProfitRecord,
    PaymentMilestone,
    PaymentReceipt,
    Project,
)
from .permissions import (
    user_can_confirm_epc_profit,
    user_can_enter_epc_order_amount,
    user_can_enter_epc_profit,
)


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


def in_scope(project):
    """True when `project` may get a record or be linked: Residential, not soft-deleted,
    not test data. Cancelled sites are in scope (answer 6). No query."""
    return (project.project_type == SCOPE_PROJECT_TYPE
            and not project.is_deleted
            and not project.is_test)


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


def prefill_for_projects(projects):
    """{project pk: Prefill} for the in-scope projects given (out-of-scope ones are left
    out). Same query count as pms_figures(). A Cancelled site gets its name only
    (answer 6); a non-positive contract value is not offered (the column must be > 0)."""
    projects = [p for p in projects if in_scope(p)]
    raw = pms_figures(projects)
    out = {}
    for p in projects:
        pms = raw[p.pk]
        if p.status in NO_PREFILL_STATUSES:
            out[p.pk] = Prefill(pms.customer_name, None, None, None)
            continue
        amount = pms.order_amount if pms.order_amount and pms.order_amount > 0 else None
        out[p.pk] = Prefill(
            customer_name=pms.customer_name,
            advance_month=pms.advance_month,
            sold_size_kw=round_sold_size(pms.dc_capacity_kw),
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
    return month


def _clean_figure(name, value):
    if name == 'advance_month':
        return _clean_month(value)
    if name == 'sold_size_kw':
        return _clean_decimal(value, FIGURE_LABELS[name], SIZE_LIMIT)
    return _clean_decimal(value, FIGURE_LABELS[name], MONEY_LIMIT)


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

    def __init__(self, profile, now):
        self.profile = profile
        self.now = now
        self.rows = []

    def add(self, action, field='', old='', new='', source='', note=''):
        self.rows.append(dict(action=action, field=field, old_value=_text(old),
                              new_value=_text(new), source=source, note=note))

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
                 source=EpcProfitRecord.SOURCE_TYPED, complete=None, customer_name=None):
    """Set, change or clear figures on a customer's record; returns the record.

    Pass `project` from the entry screen's live list: the first save creates the site's
    record (F16), later ones change it. Pass `record` for an existing record, hand-added
    customers included. `values` maps figure -> value (blank = no change); `clear` names
    figures to empty (Finance only); `complete` True/False marks the direct cost; and
    `customer_name` renames (Finance only). Access: active Finance for everything; the
    site's own BD for the order amount only.
    """
    if (project is None) == (record is None):
        raise EpcProfitRefused('Save against either a site or a customer record.')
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
                created = _create_for_project(user, profile, project.pk, request, now)
                if created is not None:
                    return created
                # Lost a race with another first save for the same site: carry on as an
                # ordinary change to the record that one created.
                current = EpcProfitRecord.objects.select_for_update().get(project_id=project.pk)
        else:
            current = _lock_record(record.pk)
        return _change(user, profile, current, request, now)


def _create_for_project(user, profile, project_pk, request, now):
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
        # on a Cancelled one; Finance may rename it in this same save.
        customer_name=_clean_name(fresh.customer_name),
        created_by=profile, created_at=now,
    )
    _stamp(rec, profile, now)
    history = _History(profile, now)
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


def _change(user, profile, rec, request, now):
    """A change to an existing, locked record. Its project may since have left scope;
    the record is still Finance's and stays editable (answer 7)."""
    _refuse_if_confirmed(rec)
    fresh = _fresh_project(rec.project_id)
    _check_request_allowed(user, fresh, request)
    prefill = prefill_for_projects([fresh]).get(fresh.pk) if fresh is not None else None
    history = _History(profile, now)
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


def confirm(user, record):
    """Confirm and lock a complete row (F4, F5, F6); returns the record. Stores what PMS
    holds now (order amount, advance month) beside it. Access: the Finance Head only,
    including on rows he entered himself."""
    # F4: confirming is the Finance Head's; other Finance users enter, he confirms.
    if not user_can_confirm_epc_profit(user):
        raise EpcProfitRefused('Only the Finance Head can confirm.')
    profile = user.profile
    with transaction.atomic():
        rec = _lock_record(record.pk)
        if not user_can_confirm_epc_profit(user):
            raise EpcProfitRefused('Only the Finance Head can confirm.')
        _refuse_if_confirmed(rec)
        if rec.left_out:
            raise EpcProfitRefused('This customer is left out of the report. Bring it back '
                                   'before confirming.')
        missing = [FIGURE_LABELS[name] for name in FIGURES if getattr(rec, name) is None]
        if missing:
            raise EpcProfitRefused(f'Enter the {", ".join(missing)} before confirming.')
        if not rec.direct_cost_complete:
            raise EpcProfitRefused('Mark the direct cost complete before confirming.')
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


def undo_confirm(user, record, note):
    """Undo a confirmation (F6): the row returns to entered and may be edited. The undo's
    history row keeps who had confirmed, when, and the PMS snapshot (answer 9). Access:
    the Finance Head only, with a note."""
    # Follow-up answer 1: undo unlocks the row, so it stays with the one who confirms.
    if not user_can_confirm_epc_profit(user):
        raise EpcProfitRefused('Only the Finance Head can undo a confirmation.')
    note = _required_note(note, 'Say why the confirmation is being undone.')
    profile = user.profile
    with transaction.atomic():
        rec = _lock_record(record.pk)
        if not user_can_confirm_epc_profit(user):
            raise EpcProfitRefused('Only the Finance Head can undo a confirmation.')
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


def leave_out(user, record, note):
    """Leave a customer out of the report (F8), with a note; returns the record. Not on a
    confirmed row. Figures stay editable while left out. Access: active Finance only."""
    # F8 / F11: what the report includes is Finance's call; BD never touches it.
    if not user_can_enter_epc_profit(user):
        raise EpcProfitRefused('Only Finance can leave a customer out.')
    note = _required_note(note, 'Say why this customer is left out.')
    profile = user.profile
    with transaction.atomic():
        rec = _lock_record(record.pk)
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


def bring_back(user, record, note):
    """Bring a left-out customer back into the report (F8), with a note; returns the
    record. The leave-out note moves to the history row. Access: active Finance only."""
    # F8 / F11: the reverse of leave_out, the same people.
    if not user_can_enter_epc_profit(user):
        raise EpcProfitRefused('Only Finance can bring a customer back.')
    note = _required_note(note, 'Say why this customer is brought back.')
    profile = user.profile
    with transaction.atomic():
        rec = _lock_record(record.pk)
        if not user_can_enter_epc_profit(user):
            raise EpcProfitRefused('Only Finance can bring a customer back.')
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
