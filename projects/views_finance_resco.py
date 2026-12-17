"""
FIN-D-B4a — the RESCO page for Finance (/finance/resco/): RESCO money out per tender, then
the RESCO sites grouped by tender, defaulting to the sites with money to act on (FIN-D D6).
Client billing for tenders is not in PMS, so the page is money OUT only: vendor orders and
contractor bills. Its second view, /finance/resco/items/, is the Finance Head page's
"Every item" list fixed to RESCO (stored type OPEX), as B3c did for Residential.

READ ONLY. Writes nothing, posts nothing: tiles, chips and buttons are links, the search
is a GET form, a site row opens and closes with Alpine (no XHR), and every link opens an
existing page that keeps its own gate.

WHO (O3): permissions.user_can_view_finance_type_pages — Finance (the Finance Head
included), CEO, Admin and System Admin with an active login and profile. Money items (D13):
permissions.user_can_view_finance_head_page — the Finance Head, CEO, Admin and System Admin.

AN ORDER IS NEVER SPLIT (D6, D18, D19). VendorOrderProgram and VendorOrderSite say what an
order was SIZED AGAINST; neither is an allocation and neither carries a share of the
order's amount (models.VendorOrderProgram / VendorOrderSite). So:
    * a tender row counts an order with open payments under EVERY tender the order names,
      at its full open amount, and the table draws no total across tenders (the D18 note
      under it says why);
    * a site never shows an amount from an order — only that it is named on one with an
      open payment ("Named on an order with an open payment"), and in its expanded row the
      orders naming it with their open payment status, no amount;
    * the only per-site money figure is "Approved contractor bills ₹": a bill belongs to
      exactly one site (O4, answer 3).

SCOPE (D11, D23)
    sites        permissions.dashboard_not_cancelled_sites() (not deleted, not test, not
                 Cancelled; a money scope that keeps Completed sites, CX-B2 answer 7),
                 RESCO — the dashboard card's own count. Listed: sites in execution (not
                 Draft, TB-1), grouped by tender; a site with no tender, or on a deleted
                 tender, is listed in a last "No tender" group (Zuber, 15 Dec), so the
                 page's site count equals the card's. Draft sites count only in a tender
                 row's "N Draft, none in execution".
    tenders      one row per tender that is not deleted (D23) and has a listed site or a
                 Draft. "No tender" has no row.
    payments     finance_head.scoped_payments(), RESCO by payments.payment_type_q().
                 "Open" = awaiting approval or approved, to pay (D19).
    bills open   finance_head.unforwarded_bills() on RESCO sites: approved bills not yet
                 fully forwarded to Finance, the amount left to forward (answer 2) — the
                 Finance Head page's own rule, so the two pages cannot disagree.
    goods        Finance work's 7-day window (views_finance_work._receipt_window: imported
                 receipts out, deleted and test sites out), RESCO sites (answer 7).

THE QUERIES, fixed whatever the number of sites, orders, bills or payments:
    1. sites            live RESCO sites on a live tender, Draft included, with the tender
                        and the last goods receipt (two correlated subqueries)
    2. stage            site_breakdown.site_breakdown() over them (TB-1, answer 5)
    3. payment counts   scoped payments grouped by type and status (tiles, H21)
    4. open payments    scoped RESCO payments awaiting approval or to pay
    5. order tenders    VendorOrderProgram rows of the orders those payments are on
    6. order sites      every VendorOrderSite naming a listed site, with order and vendor
    7. bills            every contractor bill on a listed site, with its approval, vendor
                        and whether any payment points at it (one EXISTS on the statement)
    8. bills open       unforwarded RESCO bills grouped by tender
    9. goods received   RESCO receipts in the 7-day window grouped by tender
    (+1)                the approvals-list check, for a viewer whose role does not decide it
The tiles, tender rows, chips and site rows are then worked out in Python.
"""
from dataclasses import dataclass, field
from decimal import Decimal
from urllib.parse import urlencode

from django.db.models import Count, Exists, OuterRef, Subquery, Sum
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .decorators import _forbidden, login_required
from .finance_head import payment_type_expr, scoped_payments, unforwarded_bills
from .finance_head_items import DEFAULT_SORT, clean_item_params, finance_head_items
from .models import (APPROVAL_APPROVED, APPROVAL_KIND_CONTRACTOR_BILL,
                     APPROVAL_STATUS_CHOICES, GOODS_RECEIPT_IMPORTED, ContractorBillDetail,
                     GoodsReceipt, PaymentRequest, VendorOrderProgram, VendorOrderSite,
                     effective_amount_sum)
from .payments import payment_type_q
from .permissions import (dashboard_not_cancelled_sites, user_can_view_approval_list,
                          user_can_view_finance_head_page, user_can_view_finance_type_pages)
from .receipts import receipts_live
from .site_breakdown import site_breakdown
# The dashboard's wording constants (H21, D24), so the RESCO card and this page's tiles
# read the same words. Not circular: views_finance_dashboard never imports this module.
from .views_finance_dashboard import (NO_PAYMENTS_TEXT, NOTHING_APPROVED_TEXT,
                                      NOTHING_AWAITING_TEXT)
# _header is the Residential page's header rule (back link and crumb), shared so the two
# Finance type pages cannot drift. Not circular: views_finance_residential never imports
# this module.
from .views_finance_residential import _header
# _receipt_window is Finance work's 7-day goods-received filter, reused rather than copied
# so the window, the imported-receipt rule and the site scope stay one definition.
from .views_finance_work import SEARCH_MAX, _receipt_window, rupees

RESCO = 'OPEX'                      # RESCO's stored project type
DRAFT = 'Draft'
PAGE_SIZE = 50                      # sites per page (as the Residential page)
ZERO = Decimal('0')

AWAITING, APPROVED = PaymentRequest.PENDING_APPROVAL, PaymentRequest.APPROVED
OPEN_STATUSES = (AWAITING, APPROVED)

#: The fixed line under the tender table (D18).
SHARED_ORDER_NOTE = ("An order sized against several tenders appears under each. "
                     "Don't add these up.")
NO_OPEN_PAYMENT_TEXT = 'No open payment'
NOT_RECEIVED_TEXT = 'Not yet received'
#: The last group's heading: sites with no tender, or on a deleted one (Zuber, 15 Dec).
NO_TENDER_TEXT = 'No tender'

CHIPS = (('money', 'Has money to act on'), ('all', 'All'))
CHIP_LABELS = dict(CHIPS)
DEFAULT_CHIP = 'money'

#: A site's pill: the FIRST of these that applies (the prompt's order), with its tone.
SITE_STATES = (
    ('bill_to_pay', 'Bill payment to pay', 'crit'),
    ('bill_awaiting', 'Bill awaiting approval', 'warn'),
    ('order_open', 'Named on an order with an open payment', 'info'),
    ('nothing', 'Nothing to act on', 'mut'),
)

#: The TB-1 stage label (answer 5), the furthest that applies.
STAGE_WORK_STARTED = 'Work started'
STAGE_MOBILIZED = 'Mobilized'
STAGE_IN_EXECUTION = 'In execution'

APPROVAL_STATUS_LABELS = dict(APPROVAL_STATUS_CHOICES)


# ---------------------------------------------------------------------------
# Parameters
# ---------------------------------------------------------------------------

def _whole(value):
    """`value` as a whole number, else None. Never raises."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clean_params(data):
    """chip (one of CHIPS, else the default), q (trimmed, at most SEARCH_MAX characters),
    page (a whole number, at least 1; past the last page is clamped later) and tender (a
    tender's pk, or None; one with no row on this page is dropped later). Anything else is
    dropped, so no parameter can raise."""
    chip = data.get('chip', '')
    tender = _whole(data.get('tender'))
    return {'chip': chip if chip in CHIP_LABELS else DEFAULT_CHIP,
            'q': (data.get('q', '') or '').strip()[:SEARCH_MAX],
            'page': max(_whole(data.get('page') or 1) or 1, 1),
            'tender': tender if tender and tender > 0 else None}


#: Every filter at its default: where a tender's "Open" button starts from.
DEFAULT_PARAMS = {'chip': DEFAULT_CHIP, 'q': '', 'page': 1, 'tender': None}


def _href(params, **changes):
    """This page's URL with `changes` applied; defaults left out of the query."""
    merged = {**params, **changes}
    query = {}
    if merged['chip'] != DEFAULT_CHIP:
        query['chip'] = merged['chip']
    if merged['q']:
        query['q'] = merged['q']
    if merged['page'] > 1:
        query['page'] = merged['page']
    if merged['tender']:
        query['tender'] = merged['tender']
    return reverse('finance_resco') + (f'?{urlencode(query)}' if query else '')


def _queue(**params):
    return reverse('payment_queue') + (f'?{urlencode(params)}' if params else '')


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def _sites_qs():
    """Live RESCO sites (via dashboard_not_cancelled_sites), Draft included, whatever their
    tender: one with no tender or a deleted tender is listed under "No tender" (Zuber,
    15 Dec), so this is the Finance dashboard RESCO card's own site scope."""
    return dashboard_not_cancelled_sites().filter(project_type=RESCO)


def _sites():
    """Query 1. The sites with their tender and their newest goods receipt (number and
    date) — imported receipts left out, as Finance work leaves them out (answer 7). Two
    correlated subqueries on the same statement, not a query per site."""
    newest = (GoodsReceipt.objects.filter(challan__project=OuterRef('pk'))
              .exclude(kind=GOODS_RECEIPT_IMPORTED)
              .order_by('-receipt_date', '-pk'))
    return list(_sites_qs()
                .annotate(last_grn_number=Subquery(newest.values('number')[:1]),
                          last_grn_date=Subquery(newest.values('receipt_date')[:1]))
                .select_related('program')
                .order_by('program__name', 'program_id', 'site_code', 'project_id'))


def _payment_counts():
    """Query 3. ({status: (count, effective sum, requested sum)} for RESCO, whether ANY
    payment of any type is in scope). Scoped payments grouped by type and status: the
    figures the Finance dashboard's RESCO card shows (views_finance_work._scoped_counts,
    the same sums), and H21's "any request in scope" (the dashboard's has_payment_data), in
    one query. Grouping by payment_type_expr() never repeats a row: both its joins are
    many-to-one."""
    rows = (scoped_payments().order_by()
            .values('status', ptype=payment_type_expr())
            .annotate(n=Count('pk'), effective=effective_amount_sum(), requested=Sum('amount')))
    counts, any_in_scope = {}, False
    for row in rows:
        any_in_scope = any_in_scope or bool(row['n'])
        if row['ptype'] == RESCO:
            counts[row['status']] = (row['n'], row['effective'] or ZERO,
                                     row['requested'] or ZERO)
    return counts, any_in_scope


def _open_payments_qs():
    """Scoped RESCO payments awaiting approval or approved, to pay (D19). A queryset, so
    query 5 can use it as a subquery."""
    return scoped_payments().filter(payment_type_q([RESCO]), status__in=OPEN_STATUSES)


def _open_payments():
    """Query 4. _open_payments_qs(), light: its order or its bill (exactly one is set), and
    the amount each tile shows — the requested amount while awaiting, the effective amount
    once approved (the dashboard's rule: approved_amount, else amount)."""
    return list(_open_payments_qs().order_by()
                .values('pk', 'status', 'amount', 'approved_amount', 'vendor_order_id',
                        'contractor_bill_id'))


def _order_tenders():
    """Query 5. {order id: [tender ids]} for the orders with open payments: every tender
    each was sized against (D18), so the order counts under each. The orders come as a
    subquery, never a Python list: Django skips a query whose `__in` list is empty, and
    the page's query count must not depend on the data."""
    open_orders = _open_payments_qs().filter(vendor_order__isnull=False).values('vendor_order')
    tenders = {}
    for row in (VendorOrderProgram.objects.filter(order__in=open_orders)
                .order_by().values('order_id', 'program_id')):
        tenders.setdefault(row['order_id'], []).append(row['program_id'])
    return tenders


def _order_sites(sites_qs):
    """Query 6. Every order naming a listed site (answer 4: every one, open or not), with
    its PO/PI and vendor, as light rows — one per (order, site), never an amount."""
    return list(VendorOrderSite.objects.filter(project__in=sites_qs)
                .order_by('order_id')
                .values('project_id', 'order_id', 'order__po_number', 'order__pi_number',
                        'order__vendor__name'))


def _bills(sites_qs):
    """Query 7. Every contractor bill on a listed site, with its approval's status and pk,
    its contractor, and `forwarded`: whether ANY payment request points at it, whatever
    that payment's status — the very fact user_can_view_forwarded_bill() asks for Finance
    (one EXISTS per bill on this statement, instead of one query per bill)."""
    return list(ContractorBillDetail.objects
                .filter(project__in=sites_qs, request__kind=APPROVAL_KIND_CONTRACTOR_BILL)
                .annotate(forwarded=Exists(PaymentRequest.objects.filter(
                    contractor_bill=OuterRef('pk'))))
                .order_by('bill_date', 'pk')
                .values('pk', 'project_id', 'bill_number', 'bill_date', 'amount',
                        'request_id', 'request__status', 'request__vendor__name',
                        'forwarded'))


def _bills_open_by_tender():
    """Query 8. Unforwarded RESCO bills (finance_head.unforwarded_bills, answer 2) grouped
    by the bill site's tender: {tender id: (count, amount left)}. Every RESCO bill the Head
    page counts is in some group (a Draft site's, a deleted tender's), so the tile, the sum
    of all groups, equals the Head page's RESCO figure."""
    return {row['project__program']: (row['n'], row['left'] or ZERO)
            for row in (unforwarded_bills().filter(project__project_type=RESCO)
                        .order_by().values('project__program')
                        .annotate(n=Count('pk'), left=Sum('remainder')))}


def _goods_by_tender(today):
    """Query 9. RESCO goods receipts in Finance work's 7-day window, grouped by tender:
    {tender id: count}. The tile is the sum of every group."""
    return {row['challan__project__program']: row['n']
            for row in (GoodsReceipt.objects
                        .filter(_receipt_window(today), challan__project__project_type=RESCO)
                        .order_by().values('challan__project__program')
                        .annotate(n=Count('pk')))}


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------

@dataclass
class OpenTotals:
    """Open payments: how many, and the amount the tiles show for them."""
    awaiting: int = 0
    awaiting_sum: Decimal = ZERO
    to_pay: int = 0
    to_pay_sum: Decimal = ZERO


@dataclass
class TenderRow:
    program: object
    in_execution: int = 0
    drafts: int = 0
    dc_kwp: Decimal = ZERO
    orders: OpenTotals = field(default_factory=OpenTotals)   # ORDERS with open payments
    bills_open: tuple = (0, ZERO)
    goods: int = 0
    bills_to_pay: int = 0     # approved bill payments on its sites (the "Pay" button)
    orders_text: str = ''
    bills_text: str = ''
    button: str = ''
    href: str = ''

    @property
    def draft_only(self):
        return not self.in_execution


@dataclass
class SiteRow:
    project: object
    code: str
    tender_pk: object          # the live tender's pk; None under "No tender"
    tender_name: str
    stage: str
    state: str = 'nothing'
    state_label: str = ''
    tone: str = 'mut'
    approved_bills: Decimal = ZERO
    approved_bills_text: str = ''
    grn_text: str = ''
    bills: list = field(default_factory=list)
    orders: list = field(default_factory=list)
    has_money: bool = False
    haystack: str = ''


def _site_code(project):
    # Finance work's rule (views_finance_work._site_code): the site code, else the id.
    return project.site_code or project.project_id


def _tender_name(program):
    return program.short_tender_code or program.name


def _live_tender(project):
    """The site's tender, or None when it has none or it is deleted (D23). No query: the
    tender is joined in query 1."""
    program = project.program
    return None if program is None or program.is_deleted else program


def _date_text(value):
    return f'{value.day} {value:%b %Y}' if value else ''


def _order_ref(po, pi, order_id):
    """'PO x · PI y', else 'Order #n' — the item list's own wording for an order."""
    numbers = [f'PO {po}' if po else '', f'PI {pi}' if pi else '']
    return ' · '.join(n for n in numbers if n) or f'Order #{order_id}'


def _open_text(statuses):
    """An order's or bill's open payment status in words, from the set of statuses of its
    open payments; no amount (D19)."""
    words = []
    if AWAITING in statuses:
        words.append('Awaiting approval')
    if APPROVED in statuses:
        words.append('Approved, to pay')
    return ' · '.join(words) or NO_OPEN_PAYMENT_TEXT


def _open_cell(totals):
    """A tender row's "Orders with open payments" cell: awaiting and to pay, count · ₹,
    each part left out at 0."""
    parts = []
    if totals.awaiting:
        parts.append(f'Awaiting {totals.awaiting} · {rupees(totals.awaiting_sum)}')
    if totals.to_pay:
        parts.append(f'To pay {totals.to_pay} · {rupees(totals.to_pay_sum)}')
    return ' / '.join(parts) or 'None open'


def _stage(pk, breakdown):
    # Answer 5: the TB-1 figures, the furthest that applies. Work started (the Civil anchor
    # In Progress or Done) is further than Mobilized (a challan and design started).
    if pk in breakdown.active_ids:
        return STAGE_WORK_STARTED
    if pk in breakdown.mobilized_ids:
        return STAGE_MOBILIZED
    return STAGE_IN_EXECUTION


def _build(sites, breakdown, payments, order_tenders, order_sites, bills,
           bills_open, goods, viewer_can_open_approvals):
    """(tender rows, site rows) from the reads. No query."""
    # Each payment's amount as the tiles count it: requested while awaiting, the effective
    # amount once approved (models.effective_amount_sum's rule).
    def amount(p):
        if p['status'] == APPROVED and p['approved_amount'] is not None:
            return p['approved_amount']
        return p['amount']

    order_open, bill_open = {}, {}
    for p in payments:
        if p['vendor_order_id'] is not None:
            order_open.setdefault(p['vendor_order_id'], []).append(p)
        else:
            bill_open.setdefault(p['contractor_bill_id'], []).append(p)

    tenders = {}
    for project in sites:
        # D23: a deleted tender, like a missing one, gets no row; its sites are listed
        # under "No tender".
        if _live_tender(project) is None:
            continue
        t = tenders.setdefault(project.program_id, TenderRow(program=project.program))
        if project.status == DRAFT:
            t.drafts += 1
        else:
            t.in_execution += 1
            t.dc_kwp += project.dc_capacity_kw or ZERO

    # D18: an order with open payments counts under EVERY tender it was sized against, at
    # its full open amount; an order naming no listed tender shows in no row (the tiles
    # still count its payments).
    for order_id, open_payments in order_open.items():
        statuses = {p['status'] for p in open_payments}
        for program_id in order_tenders.get(order_id, ()):
            t = tenders.get(program_id)
            if t is None:
                continue
            if AWAITING in statuses:
                t.orders.awaiting += 1
                t.orders.awaiting_sum += sum(amount(p) for p in open_payments
                                             if p['status'] == AWAITING)
            if APPROVED in statuses:
                t.orders.to_pay += 1
                t.orders.to_pay_sum += sum(amount(p) for p in open_payments
                                           if p['status'] == APPROVED)

    for program_id, t in tenders.items():
        t.bills_open = bills_open.get(program_id, (0, ZERO))
        t.goods = goods.get(program_id, 0)

    # Site rows: sites in execution only; Drafts live in their tender's row.
    by_site_orders = {}
    for row in order_sites:
        by_site_orders.setdefault(row['project_id'], []).append(row)
    by_site_bills = {}
    for b in bills:
        by_site_bills.setdefault(b['project_id'], []).append(b)

    rows = []
    for project in sites:
        if project.status == DRAFT:
            continue
        tender = _live_tender(project)
        row = SiteRow(project=project, code=_site_code(project),
                      tender_pk=tender.pk if tender else None,
                      tender_name=_tender_name(tender) if tender else NO_TENDER_TEXT,
                      stage=_stage(project.pk, breakdown))
        bill_statuses, order_named_open = set(), False
        for b in by_site_bills.get(project.pk, []):
            statuses = {p['status'] for p in bill_open.get(b['pk'], [])}
            bill_statuses |= statuses
            if b['request__status'] == APPROVAL_APPROVED:
                row.approved_bills += b['amount']
            # Bill links (P5, agreed 15 Dec): approval_detail admits CEO, Admin and System
            # Admin on every bill, and Finance only on a bill a payment points at
            # (user_can_view_forwarded_bill, D-A58). The approvals-list check answers the
            # first; `forwarded` is the fact the second asks — the item list's own rule
            # (finance_head_items: a bill-backed payment always links). Anyone else gets
            # the bill as text, never a link to a 403.
            linked = b['forwarded'] or viewer_can_open_approvals
            row.bills.append({
                'number': b['bill_number'], 'date': _date_text(b['bill_date']),
                'amount': rupees(b['amount']), 'vendor': b['request__vendor__name'] or '',
                'status': APPROVAL_STATUS_LABELS.get(b['request__status'],
                                                     b['request__status']),
                'payment': _open_text(statuses) if statuses else '',
                'href': (reverse('approval_detail', args=[b['request_id']]) if linked
                         else ''),
            })
        for o in by_site_orders.get(project.pk, []):
            statuses = {p['status'] for p in order_open.get(o['order_id'], [])}
            order_named_open = order_named_open or bool(statuses)
            # The order page admits Finance, CEO, Admin and System Admin by role
            # (user_can_view_vendor_order: VENDOR_ORDER_PORTFOLIO_ROLES), every viewer this
            # page admits, so every order links. No amount: D19.
            row.orders.append({
                'ref': _order_ref(o['order__po_number'], o['order__pi_number'],
                                  o['order_id']),
                'vendor': o['order__vendor__name'] or '',
                'status': _open_text(statuses),
                'open': bool(statuses),
                'href': reverse('vendor_order_detail', args=[o['order_id']]),
            })
        for b in by_site_bills.get(project.pk, []):
            if tender and APPROVED in {p['status'] for p in bill_open.get(b['pk'], [])}:
                tenders[tender.pk].bills_to_pay += 1

        applies = {'bill_to_pay': APPROVED in bill_statuses,
                   'bill_awaiting': AWAITING in bill_statuses,
                   'order_open': order_named_open,
                   'nothing': True}
        row.state, row.state_label, row.tone = next(s for s in SITE_STATES if applies[s[0]])
        # D19: "Has money to act on" = a bill on the site has a payment awaiting approval
        # or to pay, or the site is named on an order with an open payment.
        row.has_money = row.state != 'nothing'
        row.approved_bills_text = rupees(row.approved_bills) if row.approved_bills else ''
        row.grn_text = (f'{project.last_grn_number} · {_date_text(project.last_grn_date)}'
                        if project.last_grn_number else NOT_RECEIVED_TEXT)
        row.haystack = ' '.join(v for v in (
            row.code, project.project_id, row.tender_name,
            tender.name if tender else '', tender.short_tender_code if tender else '',
            *[o['ref'] for o in row.orders], *[o['vendor'] for o in row.orders],
            *[b['vendor'] for b in row.bills], *[b['number'] for b in row.bills]) if v).lower()
        rows.append(row)

    for t in tenders.values():
        t.orders_text = _open_cell(t.orders)
        n, left = t.bills_open
        t.bills_text = f'{n} · {rupees(left)}' if n else 'None'
        # "Pay" when anything under the tender is approved, to pay — an order's payment or
        # a bill payment on one of its sites — to the RESCO tab of the payments queue,
        # approved (every viewer here may open it: user_can_view_payment_queue admits all
        # four roles). Else "Open": this tender's sites on this page, every chip (Zuber,
        # 15 Dec), landing on the Sites section.
        if t.orders.to_pay or t.bills_to_pay:
            t.button, t.href = 'Pay', _queue(tab=RESCO, status=APPROVED)
        else:
            t.button = 'Open'
            t.href = _href(DEFAULT_PARAMS, chip='all', tender=t.program.pk) + '#sites'
    tender_rows = sorted(tenders.values(),
                         key=lambda t: (t.draft_only, _tender_name(t.program).lower(),
                                        t.program.pk))
    # Groups in the tender table's order, "No tender" last; site code within a group.
    rows.sort(key=lambda r: (r.tender_pk is None, r.tender_name.lower(), r.tender_pk or 0,
                             r.code, r.project.project_id))
    return tender_rows, rows


def _money_tile(key, label, totals, any_in_scope, nothing_text, use_requested):
    """One money tile, D24/H21 wording: no payment in scope at all -> H21; some, but none
    of this kind -> `nothing_text`; else count · ₹ (never 0 · ₹0)."""
    n, effective, requested = totals
    if not any_in_scope:
        value, detail = '', NO_PAYMENTS_TEXT
    elif not n:
        value, detail = '', nothing_text
    else:
        value, detail = n, rupees(requested if use_requested else effective)
    return {'key': key, 'label': label, 'value': value, 'detail': detail,
            'tone': 'warn' if n else ''}


def _tabs(user, active):
    """The "Sites / Money items" tabs, or [] for a viewer who may not open Money items."""
    # D13: Money items is the Finance Head page's list, so only that page's audience — the
    # Finance Head, CEO, Admin and System Admin — is shown the tab; plain Finance would
    # only reach a 403 through it.
    if not user_can_view_finance_head_page(user):
        return []
    return [{'key': 'sites', 'label': 'Sites', 'href': reverse('finance_resco'),
             'active': active == 'sites'},
            {'key': 'items', 'label': 'Money items', 'href': reverse('finance_resco_items'),
             'active': active == 'items'}]


# ---------------------------------------------------------------------------
# The requests
# ---------------------------------------------------------------------------

@login_required
@never_cache
@require_safe
def finance_resco(request):
    """
    The RESCO page for Finance: money-out tiles, one row per RESCO tender, then the RESCO
    sites in execution grouped by tender with what Finance has to act on (FIN-D-B4a, D6).
    Read only.
    Access: Finance (the Finance Head included), CEO, Admin and System Admin with an
    active login and profile (permissions.user_can_view_finance_type_pages, O3); everyone
    else gets the 403 page, anonymous users the login redirect. GET only (require_safe).
    never_cache, because Back from the payments queue must not show old figures.
    """
    # O3: Finance works here; CEO, Admin and System Admin read it. Every other role reads
    # no portfolio money and is refused with the same 403 every wrong-role page gives.
    if not user_can_view_finance_type_pages(request.user):
        return _forbidden(request)

    user = request.user
    today = timezone.localdate()
    params = _clean_params(request.GET)

    sites = _sites()
    in_execution = [s.pk for s in sites if s.status != DRAFT]
    # The listed sites as a SUBQUERY for queries 2, 6 and 7, never the Python list above:
    # Django skips a query whose `__in` list is empty, and the query count must not
    # depend on the data.
    listed_qs = _sites_qs().exclude(status=DRAFT).values('pk')
    breakdown = site_breakdown(listed_qs, timezone.now())
    counts, any_in_scope = _payment_counts()
    payments = _open_payments()
    order_tenders = _order_tenders()
    order_sites = _order_sites(listed_qs)
    bills = _bills(listed_qs)
    bills_open = _bills_open_by_tender()
    goods = _goods_by_tender(today)
    tender_rows, rows = _build(sites, breakdown, payments, order_tenders, order_sites,
                               bills, bills_open, goods, user_can_view_approval_list(user))

    zero = (0, ZERO, ZERO)
    open_bills_n = sum(n for n, _ in bills_open.values())
    open_bills_sum = sum((left for _, left in bills_open.values()), ZERO)
    tiles = [
        _money_tile('to_pay', 'Approved, to pay', counts.get(APPROVED, zero), any_in_scope,
                    NOTHING_APPROVED_TEXT, use_requested=False),
        _money_tile('awaiting', 'Awaiting approval', counts.get(AWAITING, zero),
                    any_in_scope, NOTHING_AWAITING_TEXT, use_requested=True),
        {'key': 'goods', 'label': 'Goods received, last 7 days',
         'value': sum(goods.values()), 'detail': 'RESCO sites', 'tone': ''},
        {'key': 'bills', 'label': 'Contractor bills open', 'value': open_bills_n,
         'detail': (f'{rupees(open_bills_sum)} not yet forwarded to Finance'
                    if open_bills_n else 'None to forward'),
         'tone': 'warn' if open_bills_n else ''},
    ]
    # The queue's RESCO tab, approved: where the "Approved, to pay" tile leads.
    tiles[0]['href'] = _queue(tab=RESCO, status=APPROVED)
    tiles[1]['href'] = _queue(tab=RESCO, status=AWAITING)

    # ?tender= (a tender's "Open" button) narrows the list to that tender's sites; a pk
    # with no row here is dropped, so the filter never hides every site silently.
    by_pk = {t.program.pk: t for t in tender_rows}
    tender_row = by_pk.get(params['tender'])
    params = {**params, 'tender': tender_row.program.pk if tender_row else None}
    scoped = [r for r in rows if not tender_row or r.tender_pk == params['tender']]
    chip_counts = {'money': sum(1 for r in scoped if r.has_money), 'all': len(scoped)}
    q = params['q'].lower()
    kept = [r for r in scoped
            if (params['chip'] == 'all' or r.has_money) and (not q or q in r.haystack)]
    count = len(kept)
    pages = max(1, -(-count // PAGE_SIZE))
    page = min(params['page'], pages)       # past the last page: the last page
    params = {**params, 'page': page}
    shown = kept[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]
    groups = []
    for r in shown:
        if not groups or groups[-1]['pk'] != r.tender_pk:
            groups.append({'pk': r.tender_pk, 'tender': r.tender_name, 'rows': []})
        groups[-1]['rows'].append(r)

    live_tenders = sum(1 for t in tender_rows if not t.draft_only)
    return render(request, 'projects/finance_resco.html', {
        'params': params,
        'tiles': tiles,
        'tenders': tender_rows,
        'any_in_scope': any_in_scope,
        'no_payments_text': NO_PAYMENTS_TEXT,
        'shared_order_note': SHARED_ORDER_NOTE,
        'sites_in_execution': len(in_execution),
        'live_tenders': live_tenders,
        'chips': [{'key': key, 'label': label, 'count': chip_counts[key],
                   'href': _href(params, chip=key, page=1),
                   'active': key == params['chip']} for key, label in CHIPS],
        'groups': groups,
        'count': count,
        'page': page,
        'pages': pages,
        'prev_href': _href(params, page=page - 1) if page > 1 else '',
        'next_href': _href(params, page=page + 1) if page < pages else '',
        'clear_search_href': _href(params, q='', page=1) if params['q'] else '',
        'tender_filter': _tender_name(tender_row.program) if tender_row else '',
        'clear_tender_href': _href(params, tender=None, page=1) if tender_row else '',
        **_header(user),
        'tabs': _tabs(user, 'sites'),
    })


@login_required
@never_cache
@require_safe
def finance_resco_items(request):
    """
    The RESCO page's "Money items" view (FIN-D-B4a, D13): the Finance Head page's "Every
    item" list fixed to RESCO — payment requests and contractor bills on RESCO — each row
    expandable to its history. Read only.
    Access: the Finance Head, CEO, Admin and System Admin
    (permissions.user_can_view_finance_head_page, D13); plain Finance and every other role
    get the 403 page, anonymous users the login redirect. GET only (require_safe).
    never_cache, because Back from a queue must not show items as they were.
    """
    # D13: exactly the Finance Head page's audience, since this is that page's list. Plain
    # Finance works from the Sites view; every other role reads no portfolio money.
    # Refused with the same 403 as the Head page, so a probe learns nothing.
    if not user_can_view_finance_head_page(request.user):
        return _forbidden(request)

    user = request.user
    # The switch, read once, so the rows and their history agree mid-request (as B3c).
    receipts_on = receipts_live()
    # As B3c: the type is this page's whatever ?type= says (overridden, not refused); no
    # `checks` is passed, so ?check= is blanked; no period rides along.
    items = finance_head_items({**clean_item_params(request.GET), 'type': RESCO},
                               # R-B4-7: an unforwarded bill links to its approval only
                               # for a viewer the approvals list admits; at most one query.
                               user_can_view_approval_list(user),
                               receipts_on=receipts_on, viewer=user)
    # The forced type would make the list count as filtered on every visit; only the
    # viewer's own filters count (B3c's rule).
    p = items['filters']['values']
    items['filters']['filtered'] = bool(p['dir'] or p['status'] or p['q']
                                        or p['sort'] != DEFAULT_SORT)
    return render(request, 'projects/finance_resco_items.html', {
        'items': items,
        'tabs': _tabs(user, 'items'),
        **_header(user),
    })
