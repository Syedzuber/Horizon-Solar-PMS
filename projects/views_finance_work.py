"""
FIN-M-B8a — the Finance work page (/finance/work/): what Finance has to act on today, on a
phone or a desktop. Prototype: "Horizon Site Dashboards", tab Finance work (v6, 12 Nov).

READ ONLY. The page writes nothing and posts nothing. Every action is a link to a screen
that already exists and keeps its own gate:

    milestone to invoice / advance to confirm / receipt to record
        -> the project page's milestone card (#payment-milestones), where Finance's B3
           invoice form and Finance pencil live (milestone_invoice, update_milestone).
           FIN-M-RT: the link carries ?return=finance_work&rq=<this page's filters>, so
           a save there comes back here with the same filters (see finance_work_return)
    payment requests
        -> the payments queue tab for that project type and status (payment_views)
    goods receipts
        -> the delivery challan page, at that receipt's own anchor (#grn-000123)

SECTIONS, IN THE RULED ORDER (dashboard thread, 11-12 Nov)
    1. Milestones to act on    Residential, project not deleted and not a test site, status
                               not Draft or Cancelled (ruling 3). M1 Pending = "confirm
                               advance" (R4: no invoice). M2/M3 Pending and due per R8;
                               not-yet-due ones are a number only.
    2. Invoiced, awaiting      Residential, not deleted, not a test site, ANY status (ruling
       payment                 3: money is owed whatever the site's state). Due = invoice
                               amount, else the agreed amount, marked (D12). Aged from the
                               invoice date, else the trigger's Done date (D12). Oldest first.
    3. Payment requests        One button per project type (Residential / RESCO / CAPEX;
                               CAPEX only when the queue would show it). Counts, plus the 5
                               oldest awaiting approval or approved, each linking into the
                               queue. Not a second copy of the queue.
    4. Goods received,         By receipt date, imported receipts left out, every project
       last 7 days             type with a type tag (ruling 7). Damaged first. Test and
                               deleted sites out; Cancelled kept (a vendor may be owed).

FIN-D-B0a — ONE SCOPE WITH THE FINANCE HEAD PAGE (Zuber, 14 Dec 2026). D11: every figure
here uses finance_head's scope — milestones and client receipts through
live_residential_milestones(), payment requests through scoped_payments() — so a count
here equals the Finance Head page's, and a dashboard card built from these helpers equals
the list it opens. D12: an invoice with no invoice amount is due at the agreed amount,
marked "agreed amount, no invoice amount"; "over 30 days" counts from the invoice date,
else the trigger task's Done date (finance_head._incoming's receivables ageing). The
payments queue still counts test-site payments, so its tab counts can be higher than the
buttons here (a recorded follow-up, not changed here).

FIN-M-B5-4a — two CLIENT-receipt sections (PaymentReceipt, money a client paid us; not the
goods receipts of section 4), drawn only while CLIENT_RECEIPTS_LIVE is on AND only for
active Finance users (ruling 4: CEO, Admin and System Admin read this page but never open
a receipt). They sit after "Invoiced, awaiting payment", money in beside money owed:
    Receipts to confirm        every `recorded` and `queried` receipt on a live Residential
                               site (Cancelled stays; test and deleted sites out, FIN-D D11,
                               which supersedes ruling 7), oldest recorded first; a tile
                               counts them.
    Confirmed receipts,        confirmed in the last 14 days (IST), newest first, collapsed
    last 14 days               — so a mistaken confirmation can be found and undone (FR35).
Both come from ONE query whatever the number of receipts (_client_receipt_rows), and the
tile is counted from that list, so it costs nothing more. Each row links to the receipt
page with this page's return marker, so an action there comes back here.

"DUE" (R8) for M2/M3: the task before the send-invoice task is Done — "PO for B & C Class
Items" for M2, "Customer Handover" for M3 (TRIGGER_TASKS). A site with no such task, or
with it marked Not Applicable, counts as due and says so (ruling 4). Read with the
milestones in the same query, as correlated subqueries, so it is never a query per site.

QUERIES. A fixed number whatever the number of sites, milestones, payment requests or
receipts (tests_finance_work and tests_fin_d_b0a pin it): one for the milestones, four for
the payment counts (three per-type counts over scoped_payments() and the queue's CAPEX
test), one for the payment rows, two
for the receipts and their lines, and — for Finance with the switch on — one for the client
receipts (FIN-M-B5-4a). The lines are fetched by the same window filter rather
than prefetched, because Django skips a prefetch when there are no receipts and the count
would then depend on the data.

STATE LIVES IN THE URL: q (search), focus (one section), ptype (payment type) and, with
focus=milestones only, kind (FIN-D-B0b: 'advance' = M1 only, 'invoice' = M2/M3 due only,
cut after the tiles are counted). Alpine holds only whether a row is open. No fetch, no
XHR.

AMOUNTS are whole rupees in Indian grouping (views._format_inr) everywhere on the page; a
blank amount reads "amount not set", never ₹0 (76 of 78 milestones have no agreed amount).
"""
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal
from urllib.parse import urlencode

from django.db.models import Count, Exists, Min, OuterRef, Q, Sum
from django.http import QueryDict
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .decorators import _forbidden, login_required
# FIN-D-B0a (D11): the Finance Head page's own scope helpers, imported as they are, so the
# two pages count the same rows. Not circular: finance_head imports models, payments,
# milestone_queries and client_money only, never views or this module.
from .finance_head import live_residential_milestones, scoped_payments
from .models import (DCLineDamagePhoto, DeliveryChallanAttachment, GoodsReceipt,
                     GoodsReceiptLine, PaymentMilestone, PaymentReceipt, PaymentRequest, Task,
                     VendorOrder, effective_amount_sum, GOODS_RECEIPT_CORRECTION,
                     GOODS_RECEIPT_IMPORTED, GOODS_RECEIPT_RECEIPT)
from .milestone_queries import annotate_trigger_done
from .client_money import owed, unreceived_money  # FIN-M-B5-6 (J2), switch on only
from .money_format import format_rupees
from .payments import PaymentTotals, payment_type_q
from .permissions import (milestone_card_mode, user_can_enter_epc_profit,
                          user_can_invoice_milestone,
                          user_can_see_contract_value, user_can_view_finance_work,
                          user_has_dc_read_role, user_is_receipt_finance)
from .receipts import receipts_live
from .site_bd import display_name
from .utils import INVOICE_DUE_TRIGGERS
# views.py imports this module only inside a function (FIN-M-B4's lazy import, at call
# time, when both modules are loaded), so this top-level import is not circular
# (dashboard_strips imports from views the same way). _format_inr is the one Indian
# grouping rule (whole rupees), already used by the CEO strips.
from .views import _format_inr

#: R8: the task whose Done makes an M2/M3 invoice fall due (the task before the
#: send-invoice task in the Residential template). Matched by name, as the B3 and B9a
#: task maps are. The table lives in utils as INVOICE_DUE_TRIGGERS (FIN-M-B4) so the
#: "Invoice due" alert reads the same one; this name is kept for the page and its tests.
TRIGGER_TASKS = INVOICE_DUE_TRIGGERS

#: Ruling 3: a Pending milestone on a Draft or Cancelled site is not Finance's to act on.
#: (A Draft Residential site has no milestones yet; Cancelled is excluded by the ruling.)
#: The "Invoice due" alert (FIN-M-B4) reads this same list, so the two agree.
NOT_ACTIONABLE_STATUSES = ('Draft', 'Cancelled')

#: How many payment requests the section lists per type (ruling 8); the rest are in the queue.
PAYMENT_ROWS = 5

#: The payment types, as the queue's tabs: (stored project_type, label). RESCO is the
#: business's word for the stored OPEX.
PAYMENT_TYPES = (('Residential', 'Residential'), ('OPEX', 'RESCO'), ('CAPEX', 'CAPEX'))
TYPE_LABELS = {'Residential': 'Residential', 'OPEX': 'RESCO', 'CAPEX': 'CAPEX'}

#: The goods-receipt window in days, today included (ruling 7: by receipt date).
RECEIPT_DAYS = 7

#: An invoice older than this many days counts in the tile's "30+ days" figure.
INVOICE_OLD_DAYS = 30

#: FIN-D D12 (Q4): the mark on an invoiced row due at the agreed amount because no invoice
#: amount was recorded, and the tile's count of them. One string, so the two never differ.
AGREED_FALLBACK_LABEL = 'agreed amount, no invoice amount'

#: FIN-M-B5-4a: how many days of confirmed client receipts the page lists, today included.
CONFIRMED_RECEIPT_DAYS = 14

#: The sections, in the ruled order: focus key -> heading. 'receipts' is GOODS receipts
#: (B8a).
SECTIONS = {
    'milestones': 'Milestones to act on',
    'invoiced': 'Invoiced, awaiting payment',
    'payments': 'Payment requests',
    'receipts': 'Goods received, last 7 days',
}

#: FIN-M-B5-4a: the two CLIENT-receipt sections, kept apart from SECTIONS so that for
#: anyone who does not see them (switch off, or not Finance) the page — its section map
#: included — is exactly what it was before. Drawn after "Invoiced, awaiting payment".
CLIENT_RECEIPT_SECTIONS = {
    'to_confirm': 'Receipts to confirm',
    'confirmed_recent': f'Confirmed receipts, last {CONFIRMED_RECEIPT_DAYS} days',
}

#: FIN-M-B5-4a: where an action on a receipt page returns to on this page (ruling 1).
RECEIPTS_TO_CONFIRM_ANCHOR = '#sec-to-confirm'

#: FIN-D-B0b (D2): the `kind` filter on "Milestones to act on" -> the pill's words. The
#: keys are MilestoneRow.kind values of the to-act list, so the Finance dashboard's cards 1
#: (M1 advances to confirm) and 2 (Invoices to raise) open exactly the rows they count.
MILESTONE_KINDS = {
    'advance': 'M1 advances only',
    'invoice': 'M2/M3 due to invoice only',
}


SEARCH_MAX = 100

#: FIN-M-RT: the one value of the `return` marker that sends a milestone save back to
#: this page. A fixed name, never a URL: the redirect target is always this page.
RETURN_FINANCE_WORK = 'finance_work'

#: FIN-D-B3a: the second value, which sends the same saves back to the Residential page
#: (views_finance_residential) instead. Also a fixed name, never a URL. Defined here,
#: beside the first, because finance_work_return below is where every save path reads it.
RETURN_FINANCE_RESIDENTIAL = 'finance_residential'

#: FIN-M-RT: `rq` is cut to this many characters before it is parsed. Enough for the
#: longest real value (a 100-character search of 3-byte characters, percent-encoded, is
#: 900, plus focus and ptype), and short enough that it can never hold the 1000 fields
#: that would make QueryDict raise after the milestone has already been saved.
RQ_MAX = 1200


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def rupees(value):
    """'₹1,35,000' in Indian grouping, whole rupees; None stays None so the template says
    "amount not set" (never ₹0). A negative figure keeps its sign in front, because
    _format_inr groups a negative wrongly ('-,50,000')."""
    if value is None:
        return None
    value = Decimal(value)
    sign = '−' if value < 0 else ''
    return f'{sign}₹{_format_inr(abs(value))}'


def _short_date(value):
    """'12 Nov' — portable (strftime's %-d is not on Windows)."""
    return f'{value.day} {value:%b}' if value else None


def _days(today, value):
    return (today - value).days if value else None


def _tone(days, warn, crit):
    """The waiting pill's colour: crit at `crit` days or more, warn at `warn`, else muted."""
    if days is None:
        return 'mut'
    if days >= crit:
        return 'crit'
    if days >= warn:
        return 'warn'
    return 'mut'


# ---------------------------------------------------------------------------
# Milestones
# ---------------------------------------------------------------------------

@dataclass
class MilestoneRow:
    milestone: object
    project: object
    code: str
    kind: str                 # 'advance' (M1), 'invoice' (M2/M3 due) or 'invoiced'
    since: object = None      # the date the wait is counted from
    waiting: object = None    # days since `since`
    tone: str = 'mut'
    note: str = ''            # 'trigger N/A' / 'no trigger task' (ruling 4)
    trigger: str = ''         # the R8 trigger task's name, M2/M3 only
    agreed: object = None     # BD's amount, formatted; None = amount not set
    invoiced: object = None   # invoice amount, formatted; None = amount not set
    received: object = None   # amount received so far, formatted; None = nothing
    due: object = None        # invoiced - received, formatted; None = amount not set
    due_value: object = None  # the same as a Decimal, for the tile's sum
    agreed_fallback: bool = False  # Invoiced, no invoice amount: due is the agreed amount (D12)
    age_basis: str = ''       # Invoiced: 'invoice_date', 'trigger_date' or 'unknown' (D12)
    contract: object = None   # contract value, formatted, R12 viewers only
    contract_shown: bool = False
    action: str = ''          # the link's words for this viewer
    href: str = ''
    # FIN-M-B5-6 (ruling Q9), set only while CLIENT_RECEIPTS_LIVE is on; '' otherwise, so
    # the switch-off page draws exactly what it drew before.
    confirmed_so_far: str = ''  # "₹x" Finance-confirmed on a part-paid row
    label: str = ''             # M1 with confirmed money and no agreed amount: the receipt label, in the pill's place
    over_invoice: str = ''      # Invoiced: confirmed money beyond the invoice amount


def _milestone_queryset():
    """Every Residential milestone Finance may still have to act on, with its site and the
    site's PM in the same query, and its R8 trigger task's state read as three correlated
    subqueries (status, Not Applicable flag, completion time). ONE query for any number
    of sites.

    Two halves, as ruling 3 puts them: Pending on a site that is not Draft or Cancelled
    (to act on), and Invoiced on any site (money owed whatever the site's state). Both
    start from finance_head.live_residential_milestones() (FIN-D D11), the Finance Head
    page's own scope: Residential (R2), not soft-deleted (R3), not a test site (H14).
    Received milestones are done and are not fetched.

    The trigger state (trigger_name, trigger_status, trigger_na, trigger_done_at) comes
    from milestone_queries.annotate_trigger_done, which documents how it is matched.
    """
    # FIN-H-B2-0: the trigger annotations live in milestone_queries.annotate_trigger_done
    # (shared with the Finance Head data layer); the filters, select_related and ordering
    # below are this page's own and stay here.
    return annotate_trigger_done(
        live_residential_milestones()
        .filter((Q(status=PaymentMilestone.PENDING)
                 & ~Q(project__status__in=NOT_ACTIONABLE_STATUSES))
                | Q(status=PaymentMilestone.INVOICED))
        .select_related('project', 'project__assigned_pm__user')
    ).order_by('project__project_id', 'milestone_name')


def _site_code(project):
    return project.site_code or project.project_id


def _milestone_rows(user, today, params, receipts_on=False):
    """(to_act, invoiced, not_due) from the one milestone query.

    to_act    M1 Pending (kind 'advance', waiting since the site's activation) and M2/M3
              Pending that are due (kind 'invoice', waiting since the trigger was Done)
    invoiced  Invoiced milestones (kind 'invoiced'), waiting since the invoice date, else
              the trigger task's Done date (FIN-D D12); neither is age_basis 'unknown'
    not_due   how many M2/M3 Pending are not yet due — a number only

    `params` are this page's filters; every row's link carries them in the FIN-M-RT
    return marker ("Open site" rows too, by ruling), so a save on the card returns here.

    FIN-M-B5-6 (ruling Q9): `receipts_on` (CLIENT_RECEIPTS_LIVE, read once by the view)
    adds the confirmed money through client_money (J2) — NO query: every row here is
    Pending or Invoiced, whose cached amount_received recompute keeps equal to the
    confirmed receipts (client_money.unreceived_money says why). A part-paid row says
    "₹x confirmed so far"; an M1 with confirmed money and no agreed amount shows "Amount
    needed — ₹x confirmed" in place of its "Xd unconfirmed" pill; an Invoiced row's due
    is the invoice amount less the confirmed money, never below ₹0, with "₹x over
    invoice" when the money passed it. Off: none of this, and no extra query (J1).
    """
    # The marker is the same for every row; built once, not once per site.
    back = '?' + return_query(return_marker(params))
    site_page = {}
    to_act, invoiced = [], []
    not_due = 0
    for m in _milestone_queryset():
        project = m.project
        if project.project_id not in site_page:
            site_page[project.project_id] = (
                reverse('project_overview', args=[project.project_id]) + back
                + '#payment-milestones')
        # R12: the contract value only for the roles that may see it; every role this page
        # admits is one of them today, but the rule is asked, not assumed. No query.
        contract_shown = user_can_see_contract_value(user, project)
        row = MilestoneRow(
            milestone=m, project=project, code=_site_code(project), kind='',
            agreed=rupees(m.amount),
            contract=rupees(project.contract_value) if contract_shown else None,
            contract_shown=contract_shown, href=site_page[project.project_id])
        # FIN-M-B5-6 (Q9): None while the switch is off, so every line below behaves as
        # before. Rows here are Pending or Invoiced only, never legacy (those are Received).
        item = unreceived_money(m) if receipts_on else None
        if item is not None and item.confirmed:
            # Ruling 25 Nov: this page's own whole-rupee style (rupees), not format_rupees.
            row.confirmed_so_far = rupees(item.confirmed)

        if m.status == PaymentMilestone.INVOICED:
            row.kind = 'invoiced'
            row.invoiced = rupees(m.invoice_amount)
            # FIN-D D12 (supersedes ruling 5): the invoice amount, else the agreed amount —
            # finance_head._incoming's rule, so the tile's sum equals the Head page's. A
            # row due at the agreed amount is marked (AGREED_FALLBACK_LABEL), never shown
            # as a bare figure; one with neither amount still reads "amount not set".
            base = m.invoice_amount if m.invoice_amount is not None else m.amount
            row.agreed_fallback = m.invoice_amount is None and m.amount is not None
            if item is not None:
                # Switch on: what has been received is the confirmed money (FR2), and what
                # is due never goes below ₹0 (J2), with the excess said separately.
                row.received = rupees(item.confirmed) if item.confirmed else None
                if base is not None:
                    row.due_value, over = owed(base, item.confirmed)
                    row.due = rupees(row.due_value)
                    if over is not None:
                        row.over_invoice = rupees(over)
            else:
                row.received = rupees(m.amount_received)
                # Switch off: base less what has been received, as before (pre-flight Q3).
                # The Head page sums the gross amount here; that difference is a recorded
                # follow-up, and only matters when part of an invoice was received.
                if base is not None:
                    row.due_value = base - (m.amount_received or Decimal('0'))
                    row.due = rupees(row.due_value)
            # FIN-D D12: aged as the Head page's receivables ageing — from the invoice
            # date; an invoice saved without one (before B3) from the trigger task's Done
            # date; neither is "age unknown" and never counted over 30 days.
            if m.invoice_date is not None:
                row.since, row.age_basis = m.invoice_date, 'invoice_date'
            elif m.trigger_status == Task.DONE and m.trigger_done_at is not None:
                row.since = timezone.localdate(m.trigger_done_at)
                row.age_basis = 'trigger_date'
                row.trigger = m.trigger_name
            else:
                row.age_basis = 'unknown'
            row.waiting = _days(today, row.since)
            # The prototype's ageing: red past INVOICE_OLD_DAYS (the tile's figure), amber
            # past half of it.
            row.tone = ('crit' if (row.waiting or 0) > INVOICE_OLD_DAYS
                        else 'warn' if (row.waiting or 0) > INVOICE_OLD_DAYS // 2 else 'mut')
            # Finance records the receipt with the card's Finance pencil; milestone_card_mode
            # is asked with can_manage=False because only its Finance answer matters here
            # (a reader gets 'read' or None and is offered the site page). No query.
            row.action = ('Record receipt on the site page'
                          if milestone_card_mode(user, project, can_manage=False) == 'finance'
                          else 'Open site')
            invoiced.append(row)
            continue

        if m.milestone_name == PaymentMilestone.M1:
            # R4: the token advance is confirmed, never invoiced. It is owed from the day
            # the site was activated (activation creates the milestones).
            row.kind = 'advance'
            row.since = timezone.localdate(project.activated_at) if project.activated_at else None
            action = 'Confirm advance on the site page'
            if item is not None and item.confirmed and m.amount is None:
                # Ruling Q9: money is already confirmed but no agreed amount exists, so
                # the advance cannot be Received yet (FR24). The label says that in the
                # "Xd unconfirmed" pill's place; it carries the figure, so the "confirmed
                # so far" line is not repeated.
                # The wording is milestone_receipt_label's "Amount needed — ₹x confirmed"
                # branch (the only one an M1 with confirmed money and no agreed amount can
                # reach), with the figure in this page's whole-rupee style (ruling 25 Nov)
                # rather than the helper's paise-showing one.
                row.label = f'Amount needed — {rupees(item.confirmed)} confirmed'
                row.confirmed_so_far = ''
        else:
            row.trigger = TRIGGER_TASKS[m.milestone_name]
            # R8 with ruling 4: due when the trigger task is Done; a site with no trigger
            # task, or with it Not Applicable, is due too and says why (no date to count
            # from). Anything else is not yet due and is only counted.
            if m.trigger_status is None:
                row.note = 'no trigger task'
            elif m.trigger_status == Task.DONE:
                row.since = (timezone.localdate(m.trigger_done_at)
                             if m.trigger_done_at else None)
            elif m.trigger_na:
                row.note = 'trigger N/A'
            else:
                not_due += 1
                continue
            row.kind = 'invoice'
            action = f'Invoice {m.milestone_name} on the site page'
        row.waiting = _days(today, row.since)
        row.tone = _tone(row.waiting, 7, 14)
        # Finance only (ruling (a)): the invoice form and the receipt pencil are Finance's;
        # a reader is offered the site page instead of a verb they cannot carry out.
        row.action = action if user_can_invoice_milestone(user, project) else 'Open site'
        to_act.append(row)

    # Rows with no date to count from (no trigger task, trigger N/A, a site never
    # activated) come FIRST with a "check" pill (Zuber, B8a review): nothing says how long
    # they have waited, so Finance looks at them before the dated ones. Then longest wait.
    to_act.sort(key=lambda r: (r.since is not None, r.since or today, r.code,
                               r.milestone.milestone_name))
    # Oldest first (prototype) by the ageing date (FIN-D D12: invoice date, else the
    # trigger's Done date); a row with neither last.
    invoiced.sort(key=lambda r: (r.since is None, r.since or today, r.code, r.milestone.milestone_name))
    return to_act, invoiced, not_due


# ---------------------------------------------------------------------------
# Payment requests
# ---------------------------------------------------------------------------

def _capex_shown():
    """Whether the payments queue draws its CAPEX tab: a CAPEX order exists, or a payment
    on a CAPEX site's contractor bill. ONE query. The same test as
    payment_views.payment_queue (A5, 5a ruling Q1), so this page offers CAPEX exactly when
    the queue it links into has the tab.
    TODO: copied, not shared — payment_queue builds it inline; move both to one helper in
    payments.py when that view is next touched (out of B8a's scope)."""
    return (VendorOrder.objects.filter(project_type='CAPEX').values('pk')
            .union(PaymentRequest.objects
                   .filter(contractor_bill__project__project_type='CAPEX')
                   .values('pk'))).exists()


@dataclass
class PaymentRow:
    payment: object
    reference: str
    vendor: str
    amount: str
    requested: object      # what was asked, formatted, when an approval was for less
    status_label: str
    tone: str
    raised: str
    raised_by: str
    waiting: int
    href: str


def _scoped_counts(project_type):
    """({status: PaymentTotals}, oldest approved_at) for one project type, the counts
    zero-filled for every status, over finance_head.scoped_payments() (FIN-D D11): the
    Finance Head page's payments, without those whose order covers only test or deleted
    sites, or whose bill's site is one. ONE query.

    The same shape and sums as payments.payment_counts() (effective amount, and what was
    asked for), which is left unscoped because the payments queue and the Site Dashboard
    still count every row with it. The aggregation is repeated here rather than adding a
    scope argument there, which would change payments.py (out of B0a's scope).

    FIN-D-B1 (answer 4): the earliest approved_at of this type's APPROVED requests rides
    on the same grouped query (a Min per status group), so the Finance dashboard's card 4
    can open the type of the oldest approval for no extra query. None when no approved
    request of this type has an approval date (approvals before O4 have none). Finance
    work does not show it.
    """
    rows = (scoped_payments()
            .filter(payment_type_q([project_type]))
            # order_by() clears Meta.ordering so it cannot join the GROUP BY.
            .order_by()
            .values('status')
            .annotate(n=Count('pk'), effective_sum=effective_amount_sum(),
                      requested_sum=Sum('amount'), oldest_approved=Min('approved_at')))
    zero = Decimal('0')
    counts = {status: PaymentTotals(0, zero, zero)
              for status, _ in PaymentRequest.STATUS_CHOICES}
    oldest_approved = None
    for row in rows:
        counts[row['status']] = PaymentTotals(
            row['n'], row['effective_sum'] or zero, row['requested_sum'] or zero)
        if row['status'] == PaymentRequest.APPROVED:
            oldest_approved = row['oldest_approved']
    return counts, oldest_approved


def _payment_section(params, today, counts, capex_shown):
    """The payment section: `counts` per type (one _scoped_counts() each, read by
    finance_work_figures: the Finance Head page's scope, FIN-D D11), the type buttons,
    and the PAYMENT_ROWS oldest requests of the chosen type awaiting approval or approved
    to pay, from the same scope (pre-flight Q1), so a request is listed only where it is
    counted. The queue the buttons open still counts test-site payments, so its tab can
    show more (a recorded follow-up). `capex_shown` is _capex_shown(), read once by
    finance_work_figures.

    ONE query whatever the number of requests: the rows. (The three counts and the CAPEX
    test are finance_work_figures' since FIN-D-B1, so the Finance dashboard reads them
    without the rows; the page's total is unchanged.)"""
    shown = [(value, label) for value, label in PAYMENT_TYPES
             if value != 'CAPEX' or capex_shown]
    shown_values = [value for value, _ in shown]
    ptype = params['ptype'] if params['ptype'] in shown_values else shown_values[0]

    queue = reverse('payment_queue')
    awaiting, to_pay = PaymentRequest.PENDING_APPROVAL, PaymentRequest.APPROVED
    buttons = [{
        'value': value, 'label': label, 'active': value == ptype,
        'open': counts[value][awaiting].count + counts[value][to_pay].count,
        'href': _query(params, ptype=value),
    } for value, label in shown]

    # The oldest open requests of this type: awaiting approval and approved-to-pay, by
    # raise date, within scoped_payments() (FIN-D D11, Q1). The type is the order's or the
    # bill's site's (payment_type_q), never the nullable PaymentRequest.project anchor.
    # Joins carry everything the row prints.
    rows = []
    for p in (scoped_payments()
              .filter(payment_type_q([ptype]), status__in=[awaiting, to_pay])
              .select_related('vendor', 'vendor_order', 'contractor_bill', 'requested_by')
              .order_by('requested_date', 'pk')[:PAYMENT_ROWS]):
        if p.contractor_bill_id is not None:
            reference = f'Bill {p.contractor_bill.bill_number}'
        else:
            order = p.vendor_order
            numbers = [n for n in (order.po_number, order.pi_number) if n]
            reference = ' · '.join(numbers) if numbers else f'Order #{order.pk}'
        effective = p.effective_amount
        requester = p.requested_by
        rows.append(PaymentRow(
            payment=p, reference=reference,
            vendor=p.vendor.name if p.vendor else '—',
            amount=rupees(effective),
            requested=rupees(p.amount) if effective != p.amount else None,
            status_label=p.get_status_display(),
            tone='warn' if p.status == awaiting else 'info',
            raised=_short_date(timezone.localdate(p.requested_date)),
            raised_by=(requester.get_full_name() or requester.username) if requester else '—',
            waiting=(today - timezone.localdate(p.requested_date)).days,
            href=f'{queue}?{urlencode({"tab": ptype, "status": p.status})}'))

    def total(status):
        return (sum(counts[v][status].count for v, _ in PAYMENT_TYPES),
                sum((counts[v][status].amount for v, _ in PAYMENT_TYPES), Decimal('0')))

    awaiting_n, awaiting_sum = total(awaiting)
    to_pay_n, to_pay_sum = total(to_pay)
    return {
        'ptype': ptype,
        'ptype_label': TYPE_LABELS[ptype],
        'buttons': buttons,
        'rows': rows,
        'awaiting': counts[ptype][awaiting].count,
        'to_pay': counts[ptype][to_pay].count,
        'more': max(0, counts[ptype][awaiting].count + counts[ptype][to_pay].count - len(rows)),
        'queue_href': f'{queue}?{urlencode({"tab": ptype})}',
        'totals': {'awaiting': awaiting_n, 'awaiting_sum': rupees(awaiting_sum),
                   'to_pay': to_pay_n, 'to_pay_sum': rupees(to_pay_sum)},
    }


# ---------------------------------------------------------------------------
# Goods receipts
# ---------------------------------------------------------------------------

@dataclass
class ReceiptRow:
    receipt: object
    challan: object
    project: object
    code: str
    type_label: str
    state: str              # 'damaged', 'partial' or 'complete' (ruling 6)
    lines: list = field(default_factory=list)
    complete_lines: int = 0
    recorder: str = '—'
    who: str = ''           # 'Site engineer' or 'SCM correction'
    with_photo: bool = False
    href: object = None     # the DC page at this receipt; None for a role that cannot read DCs


def _receipt_window(today, prefix=''):
    """The receipts the section lists, as a filter both of its queries share: receipt date
    within the last RECEIPT_DAYS days (today included), not imported (ruling 7: the backfill
    stamps history in bulk), on a site that is not soft-deleted (R3) and not a test site
    (FIN-D D11). Cancelled sites stay: a vendor may still be owed for goods delivered.
    Every project type. `prefix` is 'receipt__' when filtering the receipts' lines."""
    start = today - timedelta(days=RECEIPT_DAYS - 1)
    return (Q(**{f'{prefix}receipt_date__gte': start, f'{prefix}receipt_date__lte': today,
                 f'{prefix}challan__project__is_deleted': False,
                 f'{prefix}challan__project__is_test': False})
            & ~Q(**{f'{prefix}kind': GOODS_RECEIPT_IMPORTED}))


def _receipt_rows(today, dc_readable):
    """The goods-received section's rows. TWO queries for any number of receipts.

    1. The receipts, with challan, site, vendor and recorder joined, and two EXISTS for
       R14's "confirmed with photo": a live receipt document that is an image, or a damage
       photo recorded with this receipt.
    2. Their lines, fetched by the same window (receipt__ prefixed) rather than prefetched:
       a prefetch is skipped when there are no receipts, and the page's query count must
       not depend on the data.

    Ruling 6: damaged (a line's damaged count went up in this receipt) is red and sorted
    first; a partial delivery (a line's received total still below ordered) is a neutral
    "partial", never "short"; everything else is complete and plain.
    """
    receipts = list(
        GoodsReceipt.objects.filter(_receipt_window(today))
        .select_related('challan__project', 'challan__vendor', 'recorded_by__user')
        .annotate(
            has_image=Exists(DeliveryChallanAttachment.objects.filter(
                receipt=OuterRef('pk'), withdrawn_at__isnull=True, mime__startswith='image/')),
            has_damage_photo=Exists(DCLineDamagePhoto.objects.filter(receipt=OuterRef('pk'))))
        .order_by('-receipt_date', '-pk'))
    lines = {}
    for line in (GoodsReceiptLine.objects.filter(_receipt_window(today, 'receipt__'))
                 .order_by('receipt_id', 'pk')):
        lines.setdefault(line.receipt_id, []).append(line)

    rows = []
    for receipt in receipts:
        challan = receipt.challan
        project = challan.project
        row = ReceiptRow(receipt=receipt, challan=challan, project=project,
                         code=_site_code(project),
                         type_label=TYPE_LABELS.get(project.project_type, project.project_type),
                         state='complete')
        damaged = partial = False
        for line in lines.get(receipt.pk, []):
            line_damaged = line.damaged_after > (line.damaged_before or 0)
            line_partial = line.received_after < line.ordered_quantity
            damaged = damaged or line_damaged
            partial = partial or line_partial
            if not line_partial:
                row.complete_lines += 1
            row.lines.append({
                'item': line.item_description,
                'received': _qty(line.received_after), 'ordered': _qty(line.ordered_quantity),
                'unit': line.unit, 'damaged': line.damaged_after if line_damaged else 0,
                'partial': line_partial,
            })
        row.state = 'damaged' if damaged else ('partial' if partial else 'complete')
        recorder = receipt.recorded_by
        if recorder is not None:
            row.recorder = recorder.user.get_full_name() or recorder.user.username
        row.who = ('Site engineer' if receipt.kind == GOODS_RECEIPT_RECEIPT
                   else 'SCM correction' if receipt.kind == GOODS_RECEIPT_CORRECTION
                   else receipt.get_kind_display())
        # R14: the match Finance relies on is the site engineer's own confirmation with
        # an image. An SCM correction is shown, but never as that match.
        row.with_photo = (receipt.kind == GOODS_RECEIPT_RECEIPT
                          and (receipt.has_image or receipt.has_damage_photo))
        # Drawn only where it would open (user_has_dc_read_role). Since GR-B1b every role
        # this page admits (Finance, CEO, Admin, System Admin) reads the DC page, so every
        # reader gets it.
        if dc_readable:
            row.href = (reverse('delivery_challan_detail', args=[project.project_id, challan.pk])
                        + '#' + (receipt.number or '').lower())
        rows.append(row)
    # Damaged first (ruling 6), then newest receipt first within each group.
    rows.sort(key=lambda r: r.state != 'damaged')
    return rows


# ---------------------------------------------------------------------------
# FIN-M-B5-4a — client receipts (PaymentReceipt)
# ---------------------------------------------------------------------------

@dataclass
class ClientReceiptRow:
    receipt: object
    project: object
    code: str
    amount: str                # formatted, paise shown when not zero
    recorder: str
    waiting: int = 0           # days since it was recorded (IST days)
    queried: bool = False      # "Queried — waiting for the recorder"
    confirmed_by: str = ''
    href: str = ''


def _client_receipt_rows(today, params):
    """(to confirm, confirmed in the last CONFIRMED_RECEIPT_DAYS days) — the two client-
    receipt sections' rows. ONE query for any number of receipts.

    The query fetches both sections at once: every `recorded` or `queried` receipt, plus
    every `confirmed` one confirmed since 00:00 IST on the first day of the window, on a
    milestone in finance_head.live_residential_milestones() (FIN-D D11: not deleted, not
    a test site; Cancelled stays — FR28 lets Finance act on it). The scope is a subquery
    inside the same statement, so it adds no query. Milestone, site, recorder and
    confirmer are joined for the row.
    amount_needed rows (FR34: never created) and rejected ones are not fetched.
    """
    start = timezone.make_aware(datetime.combine(
        today - timedelta(days=CONFIRMED_RECEIPT_DAYS - 1), time.min))
    receipts = (PaymentReceipt.objects
                # FIN-D D11 (14 Dec 2026), supersedes FIN-M-B5-4a ruling 7: the Finance Head
                # page's milestone scope, so test and deleted sites leave both sections.
                .filter(milestone__in=live_residential_milestones().order_by().values('pk'))
                .filter(Q(status__in=(PaymentReceipt.RECORDED, PaymentReceipt.QUERIED))
                        | Q(status=PaymentReceipt.CONFIRMED, confirmed_at__gte=start))
                .select_related('milestone__project', 'recorded_by__user',
                                'confirmed_by__user')
                .order_by('recorded_at', 'pk'))
    marker = return_query(return_marker(params))
    to_confirm, confirmed = [], []
    for r in receipts:
        project = r.milestone.project
        row = ClientReceiptRow(
            receipt=r, project=project, code=_site_code(project),
            amount=format_rupees(r.amount),
            # A recorder can be blank only on a migrated row (FR16), which FR34 says is
            # never created; say so rather than print "blank" if one ever appears.
            recorder=display_name(r.recorded_by) if r.recorded_by_id else 'migrated',
            waiting=(today - timezone.localtime(r.recorded_at).date()).days,
            queried=r.status == PaymentReceipt.QUERIED,
            confirmed_by=display_name(r.confirmed_by) if r.confirmed_by_id else '',
            href=(reverse('receipt_detail', args=[project.project_id, r.pk])
                  + (f'?{marker}' if marker else '')))
        (confirmed if r.status == PaymentReceipt.CONFIRMED else to_confirm).append(row)
    # To confirm: oldest recorded first (the query's order). Confirmed: newest first.
    confirmed.sort(key=lambda row: (row.receipt.confirmed_at, row.receipt.pk), reverse=True)
    return to_confirm, confirmed


def _client_receipt_hit(row, q):
    """Ruling 6: site code, customer, reference and recorder (and the site id and
    milestone name, as the milestone rows match)."""
    p, r = row.project, row.receipt
    return _matches(q, row.code, p.project_id, p.customer_name, r.reference, row.recorder,
                    r.milestone.milestone_name)


def _qty(value):
    """150.00 -> '150', 2.50 -> '2.5'."""
    return f'{value.normalize():f}' if value is not None else '—'


# ---------------------------------------------------------------------------
# FIN-D-B1 — the figures this page and the Finance dashboard share
# ---------------------------------------------------------------------------

@dataclass
class FinanceWorkFigures:
    """Everything finance_work_figures() reads. Lists are uncut: no search, no kind."""
    to_act: list            # MilestoneRow, kind 'advance' (M1) or 'invoice' (M2/M3 due)
    invoiced: list          # MilestoneRow, kind 'invoiced'
    not_due: int            # M2/M3 Pending not yet due — a number only
    payment_counts: dict    # {project_type: {status: PaymentTotals}}, scoped_payments()
    oldest_approved: dict   # {project_type: earliest approved_at of APPROVED, or None}
    capex_shown: bool       # whether the payments queue draws its CAPEX tab
    receipts: list          # ReceiptRow, goods received in the last RECEIPT_DAYS days
    to_confirm: list = field(default_factory=list)        # ClientReceiptRow, switch on + Finance
    confirmed_recent: list = field(default_factory=list)  # ClientReceiptRow, same


def finance_work_figures(user, today, params=None, *, receipts_on, client_receipts_shown,
                         dc_readable):
    """The rows and counts behind this page's tiles, read ONCE, for this page and the
    Finance dashboard (FIN-D-B1, D8/D11: a card's count is computed by the very code that
    builds the list its button opens, so the two can never diverge).

    `params` are this page's cleaned filters (only the return marker on each row reads
    them; nothing here cuts by them); None means no filter, the Finance dashboard's case,
    so its cards equal this page opened with no search. `receipts_on` is CLIENT_RECEIPTS_LIVE, read once by
    the caller; `client_receipts_shown` is that AND user_is_receipt_finance (FIN-M-B5-4a
    ruling 4); `dc_readable` is user_has_dc_read_role.

    QUERIES, fixed whatever the data: one for the milestones, three per-type payment
    counts (scoped_payments()), the queue's CAPEX test, two for the goods receipts and
    their lines, and — client_receipts_shown only — one for the client receipts. The
    payment ROWS are not read here (the dashboard does not draw them); _payment_section
    reads them, so this page's total is what it was before FIN-D-B1 (13 off / 14 on).
    """
    if params is None:
        params = _clean_params(QueryDict())
    to_act, invoiced, not_due = _milestone_rows(user, today, params, receipts_on=receipts_on)
    payment_counts, oldest_approved = {}, {}
    for value, _ in PAYMENT_TYPES:
        payment_counts[value], oldest_approved[value] = _scoped_counts(value)
    figures = FinanceWorkFigures(
        to_act=to_act, invoiced=invoiced, not_due=not_due,
        payment_counts=payment_counts, oldest_approved=oldest_approved,
        capex_shown=_capex_shown(),
        receipts=_receipt_rows(today, dc_readable))
    if client_receipts_shown:
        figures.to_confirm, figures.confirmed_recent = _client_receipt_rows(today, params)
    return figures


# ---------------------------------------------------------------------------
# The request
# ---------------------------------------------------------------------------

def _clean_params(data):
    """The page's parameters read from `data` (a QueryDict). Anything unknown is dropped,
    so no parameter can raise. ptype is checked against the types actually shown later
    (_payment_section). Shared by the page's own GET and the FIN-M-RT return marker, so
    the filters a save returns to are cleaned by exactly the rule the page applies."""
    focus = data.get('focus', '')
    focus = focus if focus in SECTIONS or focus in CLIENT_RECEIPT_SECTIONS else ''
    ptype = data.get('ptype', '')
    kind = data.get('kind', '')
    return {
        'q': data.get('q', '').strip()[:SEARCH_MAX],
        # A client-receipt focus is accepted here and dropped in the view for a viewer
        # who does not see those sections (FIN-M-B5-4a).
        'focus': focus,
        'ptype': ptype if ptype in TYPE_LABELS else '',
        # FIN-D-B0b (Q1): kept only with focus=milestones. An M1-only list beside every
        # other section would read as the whole page being cut, and no card opens that.
        # Decided here, not in the view, so the return marker obeys the same rule. Added
        # last so a query string without it is exactly what it was before.
        'kind': kind if focus == 'milestones' and kind in MILESTONE_KINDS else '',
    }


def _params(request):
    """The page's GET parameters (see _clean_params)."""
    return _clean_params(request.GET)


def _query(params, **changes):
    """The page's query string with `changes` applied; empty values left out."""
    merged = {**params, **changes}
    return '?' + urlencode({k: v for k, v in merged.items() if v})


# ---------------------------------------------------------------------------
# FIN-M-RT: returning here after a save on the milestone card
# ---------------------------------------------------------------------------

def return_marker(params):
    """The return marker for cleaned `params`: {'return': 'finance_work', 'rq': '<the
    page's query string, without the ?>'}. rq is '' when no filter is set."""
    return {'return': RETURN_FINANCE_WORK, 'rq': _query(params)[1:]}


def return_query(marker):
    """The marker as a query string (no ?), with an empty rq left out."""
    return urlencode({k: v for k, v in marker.items() if v})


def finance_work_return(data, user):
    """The cleaned return marker carried in `data` (request.POST or request.GET), or None.

    None unless `return` is exactly RETURN_FINANCE_WORK — a fixed name, so no URL from
    the request is ever redirected to — and `user` may open this page
    (permissions.user_can_view_finance_work: Finance, CEO, Admin, System Admin; anyone
    else would be sent to a 403, so they keep today's behaviour). rq is re-parsed and
    passed through _clean_params, so only q, focus, ptype and kind (FIN-D-B0b) survive,
    each checked as the page checks it; any other key in rq is dropped. Costs no query.

    FIN-D-B3a: `return` = RETURN_FINANCE_RESIDENTIAL is handed to the Residential page's
    own reader (views_finance_residential.residential_return), which applies that page's
    gate (user_can_view_finance_type_pages) and cleaning (chip, q, page). Every save path
    already calls this function, so each one honours the second value without a change of
    its own; only where it redirects differs (finance_work_url).
    """
    if data.get('return') == RETURN_FINANCE_RESIDENTIAL:
        # Lazy import: views_finance_residential imports this module at its top, so
        # importing it here at module level would be circular.
        from .views_finance_residential import residential_return
        return residential_return(data, user)
    if data.get('return') != RETURN_FINANCE_WORK:
        return None
    if not user_can_view_finance_work(user):
        return None
    return return_marker(_clean_params(QueryDict(data.get('rq', '')[:RQ_MAX])))


def finance_work_url(marker):
    """This page's URL with the filters a cleaned `marker` carries. FIN-D-B3a: a
    Residential marker gives the Residential page's URL with its filters instead."""
    if marker['return'] == RETURN_FINANCE_RESIDENTIAL:
        # Lazy import: see finance_work_return (circular at module level).
        from .views_finance_residential import residential_url
        return residential_url(marker)
    return reverse('finance_work') + (f'?{marker["rq"]}' if marker['rq'] else '')


def _matches(q, *values):
    return not q or q in ' '.join(str(v) for v in values if v).lower()


def _milestone_hit(row, q):
    m, p = row.milestone, row.project
    return _matches(q, row.code, p.project_id, p.customer_name, p.city, m.milestone_name,
                    m.invoice_number)


def _receipt_hit(row, q):
    c = row.challan
    return _matches(q, row.receipt.number, c.dc_number, c.po_number,
                    c.vendor.name if c.vendor else '', row.code, row.project.project_id,
                    row.project.customer_name)


@login_required
@never_cache
@require_safe
def finance_work(request):
    """
    The Finance work page: milestones to act on, invoices awaiting payment, payment
    requests and goods received in the last 7 days, with tiles (FIN-M-B8a).
    Access: Finance, CEO, Admin and System Admin (permissions.user_can_view_finance_work);
    everyone else gets the 403 page. GET only (require_safe): it reads, never writes —
    every action is a link to an existing screen. never_cache, because Back from a site
    page must not show the queue as it was before Finance acted.
    """
    # Finance works here; CEO, Admin and System Admin read it. Everyone else is refused
    # with the same 403 every wrong-role page gives, so a probe learns nothing.
    if not user_can_view_finance_work(request.user):
        return _forbidden(request)

    today = timezone.localdate()
    params = _params(request)
    q = params['q'].lower()
    # FIN-M-B5-4a, ruling 4: the client-receipt sections are Finance's alone, and only
    # while the receipt screens are switched on. For anyone else they cost no query, and
    # a focus on one of them is dropped so the page never shows an empty focus.
    client_receipts_shown = receipts_live() and user_is_receipt_finance(request.user)
    if not client_receipts_shown and params['focus'] in CLIENT_RECEIPT_SECTIONS:
        params = {**params, 'focus': ''}

    # FIN-D-B1: every row and count comes from finance_work_figures, the function the
    # Finance dashboard's cards also read, so a card and this page cannot disagree.
    # FIN-M-B5-6 (Q9): the switch read once here, for the milestone rows' receipt figures.
    # Who may follow a receipt to its challan page: the DC page's own role rule. No query.
    figures = finance_work_figures(
        request.user, today, params, receipts_on=receipts_live(),
        client_receipts_shown=client_receipts_shown,
        dc_readable=user_has_dc_read_role(request.user))
    payments = _payment_section(params, today, figures.payment_counts, figures.capex_shown)

    # Search cuts the milestone, invoice and receipt lists; the tiles are counted after the
    # cut, so a tile always equals the section it names. Payment rows are the queue's, so
    # the search is handed to the queue instead (its own search).
    to_act = [r for r in figures.to_act if _milestone_hit(r, q)]
    invoiced = [r for r in figures.invoiced if _milestone_hit(r, q)]
    not_due = figures.not_due
    receipts = [r for r in figures.receipts if _receipt_hit(r, q)]
    to_confirm = [r for r in figures.to_confirm if _client_receipt_hit(r, q)]
    confirmed_recent = [r for r in figures.confirmed_recent if _client_receipt_hit(r, q)]

    advances = sum(1 for r in to_act if r.kind == 'advance')
    to_invoice = sum(1 for r in to_act if r.kind == 'invoice')
    due_sum = sum((r.due_value for r in invoiced if r.due_value is not None), Decimal('0'))
    due_unset = sum(1 for r in invoiced if r.due_value is None)
    due_agreed = sum(1 for r in invoiced if r.agreed_fallback)
    # "Age unknown" rows have no waiting and are never counted here (FIN-D D12).
    old_invoices = sum(1 for r in invoiced if (r.waiting or 0) > INVOICE_OLD_DAYS)
    damaged = sum(1 for r in receipts if r.state == 'damaged')
    partial = sum(1 for r in receipts if r.state == 'partial')

    # FIN-D-B0b: the kind filter cuts "Milestones to act on" only, and only here, AFTER the
    # two milestone tiles were counted above, so a tile reads the same with or without it
    # (the Finance dashboard's card counts equal the tiles). A list cut in Python: no query.
    if params['kind']:
        to_act = [r for r in to_act if r.kind == params['kind']]

    def tile(key, label, value, detail, tone='', kind=''):
        # FIN-D-B0b (Q3): a milestone tile is pressed only when its own kind is the filter;
        # focus=milestones with no kind presses neither, and a click then narrows to the
        # tile's kind. Every other tile passes kind='' and behaves as before (kind is
        # always '' unless the focus is milestones).
        active = params['focus'] == key and params['kind'] == kind
        return {'key': key, 'label': label, 'value': value, 'detail': detail,
                'tone': tone if value else '', 'active': active,
                # A second click on the active tile shows every section again. Other tiles
                # drop kind (it means nothing outside the milestones focus).
                'href': _query(params, focus='' if active else key,
                               kind='' if active else kind)}

    invoiced_detail = f'{rupees(due_sum)} due'
    if due_unset:
        invoiced_detail += f' · {due_unset} amount not set'
    if due_agreed:
        # FIN-D D12 (Q4): the sum holds agreed amounts; the tile says how many.
        invoiced_detail += f' · {due_agreed} {AGREED_FALLBACK_LABEL}'
    invoiced_detail += f' · {old_invoices} over {INVOICE_OLD_DAYS} days'
    totals = payments['totals']
    tiles = [
        tile('milestones', 'M1 advances to confirm', advances, 'Residential, no invoice', 'warn',
             kind='advance'),
        tile('milestones', 'M2/M3 due to invoice', to_invoice,
             f'{not_due} more not yet due', 'warn', kind='invoice'),
        tile('invoiced', 'Invoiced, awaiting payment', len(invoiced), invoiced_detail,
             'crit' if old_invoices else ''),
    ]
    if client_receipts_shown:
        # Ruling 5: counted from the rows already loaded — no query of its own.
        queried = sum(1 for r in to_confirm if r.queried)
        tiles.append(tile('to_confirm', 'Receipts to confirm', len(to_confirm),
                          f'{queried} queried · {len(confirmed_recent)} confirmed, '
                          f'last {CONFIRMED_RECEIPT_DAYS} days', 'warn'))
    tiles += [
        # Both payment tiles count every project type (Zuber, B8a review), unlike the
        # section below, which shows one type; the second line says so first.
        tile('payments', 'Payments awaiting approval', totals['awaiting'],
             f'All types · {totals["awaiting_sum"]}', 'warn'),
        tile('payments', 'Approved, to pay', totals['to_pay'],
             f'All types · {totals["to_pay_sum"]}', 'warn'),
        tile('receipts', 'Receipts with damage', damaged,
             f'last {RECEIPT_DAYS} days · {partial} partial', 'crit'),
    ]

    focus = params['focus']
    show = {key: not focus or focus == key for key in SECTIONS}
    if client_receipts_shown:
        show.update({key: not focus or focus == key for key in CLIENT_RECEIPT_SECTIONS})
    return render(request, 'projects/finance_work.html', {
        'params': params,
        'tiles': tiles,
        'show': show,
        'sections': SECTIONS,
        'client_sections': CLIENT_RECEIPT_SECTIONS,
        'to_act': to_act,
        'not_due': not_due,
        # FIN-D-B0b (Q2): the pill's words while a kind filter is on ('' otherwise), and
        # its "Show all milestones" link: the filter off, the milestones focus and search
        # kept.
        'kind_label': MILESTONE_KINDS.get(params['kind'], ''),
        'all_milestones_href': _query(params, kind=''),
        'invoiced': invoiced,
        'agreed_fallback_label': AGREED_FALLBACK_LABEL,
        'payments': payments,
        'payment_search_href': (f'{reverse("payment_queue")}?'
                                f'{urlencode({"tab": payments["ptype"], "q": params["q"]})}'
                                if params['q'] else None),
        'receipts': receipts,
        'receipt_days': RECEIPT_DAYS,
        'client_receipts_shown': client_receipts_shown,
        'to_confirm': to_confirm,
        'confirmed_recent': confirmed_recent,
        # Collapsed by default (F7); open when it is the one section asked for.
        'confirmed_open': params['focus'] == 'confirmed_recent',
        'clear_href': _query(params, q='', focus='', kind=''),
        'filtered': bool(params['q'] or focus),
        'today': today,
        # FIN-P-B2 G13: the EPC costs link, only for those that screen admits (active
        # Finance, user_can_enter_epc_profit). CEO, Admin and System Admin read this page
        # but would get the EPC screen's 403, so are not shown the link. No query.
        'epc_costs_shown': user_can_enter_epc_profit(request.user),
    })
