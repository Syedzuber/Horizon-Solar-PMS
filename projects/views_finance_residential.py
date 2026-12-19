"""
FIN-D-B3a — the Residential page for Finance (/finance/residential/): one row per live
Residential site, its client milestones M1-M3 inside, each with one button to the form
that already exists for it. Prototype: claude/fin-dash-prototype.html, Residential page.

READ ONLY. The page writes nothing and posts nothing: the tiles and chips are links, the
search is a GET form, a row opens and closes with Alpine (no XHR), and every button opens
an existing screen that keeps its own gate.

WHO (O3): permissions.user_can_view_finance_type_pages — Finance (the Finance Head
included), CEO, Admin and System Admin, with an active login and profile. Buttons are drawn
only where the form's own helper admits the viewer, so CEO, Admin and System Admin get the
links only (no button: they never record or invoice client money).

SITES (FIN-D-B3 answers P2, 5, 6). The Finance Head page's site scope: Residential, not
soft-deleted (R3), not a test site (H14). Draft sites are listed under "All" only, with a
Draft pill (their Pending milestones are nobody's to act on, H26). Cancelled sites are
listed only while money is still in play: an Invoiced milestone (the Head page counts it in
"to collect" whatever the site's state) or, with the switch on, a receipt waiting for
Finance (Finance work lists those on any site, FR28) — with a Cancelled pill.

RULES ARE BORROWED, NEVER COPIED
    due / not yet due        finance_head.due_state (H25), the Head page's and Finance
                             work's one rule; Pending on Draft or Cancelled is neither (H26)
    invoiced, to collect     the invoice amount, else the agreed amount (D12), less what
                             was received: Finance work's own sum (FIN-D answer 8), so the
                             tile equals the dashboard's "To collect"
    received total           the stored amount received: Received milestones with the
                             switch off (the Head page's H17), every milestone with it on
                             (recompute keeps the cache equal to the confirmed receipts),
                             so the sum equals the Head page's all-time money in (answer 13)
    no BD                    the "No BD set" list's rule (site_bd.sites_without_bd: no BD,
                             or one who is no longer an active BD), asked in the site query
    last movement            the Head page's item list (finance_head_items: movement from
                             query 1, who from the history), P4

THE QUERIES, fixed whatever the number of sites, milestones or receipts:
    1. sites            live Residential sites with their BD, and whether that BD is active
    2. milestone rows   finance_head_items.milestone_rows (trigger state, movement times)
    3. receipts         switch on only: every receipt waiting for Finance in scope
    4-7 (8)             finance_head_items.load_history for the latest-moving milestone of
                        each SHOWN site (who moved it last); 8 with the switch on
The tiles, chips and rows are then worked out in Python from those reads.

RETURN (FIN-D-B3a). Each button to the project page's milestone card carries
?return=finance_residential&rq=<chip, q, page>, so a save there comes back here with the
same filters: views_finance_work.finance_work_return / finance_work_url dispatch to
residential_return / residential_url below. The record-receipt form reads it too since
FIN-D-B3b, so "Record advance" and "Record payment" come back here as well, at the
receipts tile (#sec-to-confirm).

MONEY ITEMS (FIN-D-B3c, D4, D13). /finance/residential/items/ is this page's second view:
the Finance Head page's "Every item" list (finance_head_items, its markup in
includes/fhi.html) with ?type= forced to Residential, so money in (M1-M3) and money out
(payment requests and contractor bills on Residential sites) both show. Its audience is
the Finance Head page's exactly (user_can_view_finance_head_page): the Finance Head, CEO,
Admin and System Admin; plain Finance gets the same 403 the Head page gives, and the
Sites view draws the "Sites / Money items" tabs for that audience only. No trust check
(?check= is ignored: the checks live on the Head page and some span every type) and no
period (the list's 30-day window does not read it). Queries: the list's 7 (8 with the
switch on) plus the approvals-list check (at most 1), fixed whatever the data.
"""
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from urllib.parse import urlencode

from django.db.models import Exists, OuterRef
from django.http import QueryDict
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .client_money import owed
from .decorators import _forbidden, get_user_dashboard, login_required
from .finance_head import (NOT_ACTIONABLE_STATUSES, RESIDENTIAL, due_state,
                           live_residential_milestones)
from .finance_head_items import (DEFAULT_SORT, clean_item_params, finance_head_items,
                                 load_history, milestone_items, milestone_rows)
from .models import PaymentMilestone, PaymentReceipt, Project, Task
from .permissions import (active_bd_profiles, milestone_card_mode, user_can_confirm_receipt,
                          user_can_invoice_milestone, user_can_record_receipt,
                          user_can_see_contract_value, user_can_view_approval_list,
                          user_can_view_finance_dashboard, user_can_view_finance_head_page,
                          user_can_view_finance_type_pages, user_can_view_receipt,
                          user_is_receipt_finance)
from .receipts import receipts_live
from .site_bd import display_name
# Not circular: views_finance_work imports this module only inside two functions.
from .views_finance_work import (AGREED_FALLBACK_LABEL, RECEIPTS_TO_CONFIRM_ANCHOR,
                                 RETURN_FINANCE_RESIDENTIAL, RQ_MAX, SEARCH_MAX,
                                 return_query, rupees)

PAGE_SIZE = 50                      # P8: sites per page

#: The chips, in the order drawn (D5, D15). The first is the default (FIN-D-B3 answer 7).
CHIPS = (
    ('needs', 'Needs Finance'),
    ('awaiting', 'Awaiting client'),
    ('no_amount', 'No amount or BD'),
    ('paid', 'Fully paid'),
    ('all', 'All'),
)
CHIP_LABELS = dict(CHIPS)
DEFAULT_CHIP = 'needs'

#: A row's status pill: the FIRST of these that applies (the prompt's order), with tone.
SITE_STATES = (
    ('m1_unset', 'M1 due · amount not set', 'warn'),
    ('m1_due', 'M1 advance to confirm', 'crit'),
    ('invoice', 'M2/M3 invoice to raise', 'crit'),
    ('receipt', 'Receipt to confirm', 'warn'),
    ('invoiced', 'Invoiced, unpaid', 'info'),
    ('paid', 'Fully paid', 'ok'),
    ('nothing', 'Nothing due', 'mut'),
)

MILESTONE_NAMES = (PaymentMilestone.M1, PaymentMilestone.M2, PaymentMilestone.M3)
CANCELLED = 'Cancelled'
DRAFT = 'Draft'
ZERO = Decimal('0')

#: Where the card's buttons land on the project page, and where the Activity link goes.
CARD_ANCHOR = '#payment-milestones'
ACTIVITY_ANCHOR = '#activityCollapse'

AMOUNT_NOT_SET_TEXT = 'Amount not set · BD or PM side sets it'
WAITING_OTHER_FINANCE_TEXT = 'Waiting for another Finance user'
QUERIED_TEXT = 'Queried · waiting for an answer'


# ---------------------------------------------------------------------------
# Parameters and the return marker
# ---------------------------------------------------------------------------

def _clean_params(data):
    """The page's parameters from `data` (a QueryDict): chip (one of CHIPS, else the
    default), q (trimmed, at most SEARCH_MAX characters) and page (a whole number of at
    least 1; past the last page is clamped later, once the count is known). Anything else
    is dropped, so no parameter can raise. Shared by the page's GET and the return marker,
    so a save returns to filters cleaned by exactly the page's own rule."""
    chip = data.get('chip', '')
    try:
        page = int(data.get('page', '') or 1)
    except (TypeError, ValueError):
        page = 1
    return {
        'chip': chip if chip in CHIP_LABELS else DEFAULT_CHIP,
        'q': (data.get('q', '') or '').strip()[:SEARCH_MAX],
        'page': max(page, 1),
    }


def _query(params, **changes):
    """The page's query string (no ?) with `changes` applied; defaults left out."""
    merged = {**params, **changes}
    query = {}
    if merged['chip'] != DEFAULT_CHIP:
        query['chip'] = merged['chip']
    if merged['q']:
        query['q'] = merged['q']
    if merged['page'] > 1:
        query['page'] = merged['page']
    return urlencode(query)


def _href(params, **changes):
    query = _query(params, **changes)
    return reverse('finance_residential') + (f'?{query}' if query else '')


def return_marker(params):
    """{'return': 'finance_residential', 'rq': '<chip, q and page, no ?>'} for cleaned
    `params`; rq is '' when every filter is at its default."""
    return {'return': RETURN_FINANCE_RESIDENTIAL, 'rq': _query(params)}


def residential_return(data, user):
    """The cleaned Residential return marker in `data` (request.POST or request.GET), or
    None. Called through views_finance_work.finance_work_return, which every save path
    already asks.

    None unless `return` is exactly RETURN_FINANCE_RESIDENTIAL (a fixed name, so no URL
    from the request is ever redirected to) and `user` may open this page
    (user_can_view_finance_type_pages); anyone else would land on a 403, so they keep the
    save's own redirect. rq is cut to RQ_MAX, re-parsed and passed through _clean_params,
    so only chip, q and page survive, each checked as the page checks it. No query."""
    if data.get('return') != RETURN_FINANCE_RESIDENTIAL:
        return None
    # The page's own gate: Finance, CEO, Admin, System Admin with an active login and
    # profile. Everyone else is never sent here, since this page would refuse them.
    if not user_can_view_finance_type_pages(user):
        return None
    return return_marker(_clean_params(QueryDict(data.get('rq', '')[:RQ_MAX])))


def residential_url(marker):
    """This page's URL with the filters a cleaned `marker` carries."""
    return reverse('finance_residential') + (f'?{marker["rq"]}' if marker['rq'] else '')


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------

@dataclass
class MilestoneCard:
    name: str                 # 'M1', 'M2' or 'M3'
    pk: int
    pill: str = ''
    tone: str = 'mut'
    amount: object = None     # formatted, or None = amount not set
    amount_label: str = ''
    fact: str = ''            # one line: due since / invoice no. and date / received date
    fallback: str = ''        # Invoiced with no invoice amount: the agreed-amount marker (D12)
    receipt_text: str = ''    # a receipt waiting for Finance, in words
    button: str = ''          # the one action, for a viewer its form admits
    target: str = ''          # where the button goes: 'card', 'record' or 'receipt'
    receipt: object = None    # the receipt a 'receipt' button or the link opens
    link: str = ''            # a receipt page link with no action (see _receipt_action)
    note: str = ''            # said where no button is drawn
    href: str = ''            # set for the shown page only (_set_links)
    link_href: str = ''


@dataclass
class SiteRow:
    project: object
    code: str
    bd_text: str
    no_bd: bool
    state: str = 'nothing'
    state_label: str = ''
    tone: str = 'mut'
    site_pill: str = ''       # 'Draft', 'Cancelled' or 'Cancelled · money to return ₹x' (CX-B2)
    chips: set = field(default_factory=set)
    has_due: bool = False     # something is due from Finance or the client (sort group 1)
    since: object = None      # the oldest date that due thing waits from
    contract: object = None
    contract_shown: bool = False
    received: Decimal = ZERO
    movement: object = None   # aware datetime of the newest movement of its milestones
    latest_item: object = None
    last_date: object = None
    last_who: str = ''
    cards: list = field(default_factory=list)   # M1, M2, M3; None where not created
    open_href: str = ''
    activity_href: str = ''
    haystack: str = ''

    @property
    def received_text(self):
        return rupees(self.received)


def _site_code(project):
    # Finance work's rule (views_finance_work._site_code): the site code, else the id.
    return project.site_code or project.project_id


def _date_text(value):
    return f'{value.day} {value:%b %Y}' if value else ''


def _bd_text(project):
    """The BD as the row shows it. `bd_active` is the site query's annotation."""
    if project.bd_id is None:
        return 'No BD'
    name = display_name(project.bd)
    return name if project.bd_active else f'{name} (not an active BD)'


def _sites():
    """Query 1. Every live Residential site (the Finance Head page's scope: R3, H14),
    Draft and Cancelled included (the view decides which to list), with its BD and user
    in the same query, and `bd_active`: whether that BD is still an active BD — an Exists
    over permissions.active_bd_profiles(), the very set site_bd.sites_without_bd()
    excludes, so "no BD" here is that list's rule. A correlated subquery, not a query."""
    return list(Project.objects
                .filter(project_type=RESIDENTIAL, is_deleted=False, is_test=False)
                .annotate(bd_active=Exists(active_bd_profiles().filter(pk=OuterRef('bd'))))
                .select_related('bd__user')
                .order_by('project_id'))


def _awaiting_receipts():
    """Query 3 (switch on only). Every receipt waiting for Finance (recorded or queried)
    on a milestone in finance_head.live_residential_milestones() — the very filter Finance
    work's "Receipts to confirm" uses (_client_receipt_rows), so the tile equals that
    count. Milestone and site joined, because the receipt helpers read the site. Oldest
    recorded first: a card links the oldest one."""
    return list(PaymentReceipt.objects
                .filter(milestone__in=live_residential_milestones().order_by().values('pk'),
                        status__in=(PaymentReceipt.RECORDED, PaymentReceipt.QUERIED))
                .select_related('milestone__project')
                .order_by('recorded_at', 'pk'))


def _milestone_card(user, project, r, receipts, receipts_on):
    """(MilestoneCard, facts) for the light row `r` (finance_head_items.milestone_rows)
    and the receipts waiting for Finance on it. `facts` is what the site row needs: kind
    ('m1_due', 'm23_due', 'not_due', 'invoiced', 'received', 'inactive'), since, the owed
    value and whether it is open with no amount. No query: every helper reads loaded
    objects."""
    name, status = r['milestone_name'], r['status']
    card = MilestoneCard(name=name, pk=r['pk'])
    facts = {'kind': '', 'since': None, 'owed': None, 'no_amount': False}

    if status == PaymentMilestone.PENDING and project.status in NOT_ACTIONABLE_STATUSES:
        # H26: a Pending milestone on a Draft or Cancelled site is nobody's to act on.
        facts['kind'] = 'inactive'
        card.pill = 'Pending'
        card.amount, card.amount_label = rupees(r['amount']), 'agreed'
        card.fact = f'Site is {project.status}'
    elif status == PaymentMilestone.PENDING:
        # H25: the Head page's and Finance work's one rule for due / not yet due.
        state, since = due_state(r)
        card.amount, card.amount_label = rupees(r['amount']), 'agreed'
        facts['no_amount'] = r['amount'] is None
        if state == 'due':
            facts['kind'] = 'm1_due' if name == PaymentMilestone.M1 else 'm23_due'
            facts['since'] = since
            card.pill, card.tone = 'Due', 'crit'
            if since:
                card.fact = f'Due since {_date_text(since)}'
            elif name == PaymentMilestone.M1:
                card.fact = 'Due · no activation date'
            elif r['trigger_status'] is None:
                card.fact = 'Due · no trigger task'
            else:
                card.fact = 'Due · trigger task Not Applicable'
        else:
            facts['kind'] = 'not_due'
            card.pill = 'Not yet due'
            card.fact = (f'Waiting for {r["trigger_name"]}' if r['trigger_name']
                         else 'Not yet due')
    elif status == PaymentMilestone.INVOICED:
        facts['kind'] = 'invoiced'
        # D12: the invoice amount, else the agreed amount (marked), less what was
        # received — Finance work's own rule (views_finance_work._milestone_rows), so the
        # "To collect" tile equals the dashboard's (answer 8). On: never below 0 (J2).
        base = r['invoice_amount'] if r['invoice_amount'] is not None else r['amount']
        got = r['amount_received'] or ZERO
        if base is not None:
            facts['owed'] = owed(base, got)[0] if receipts_on else base - got
        facts['no_amount'] = base is None
        card.pill, card.tone = 'Invoiced', 'info'
        card.amount, card.amount_label = rupees(facts['owed']), 'to collect'
        if r['invoice_amount'] is None and r['amount'] is not None:
            card.fallback = AGREED_FALLBACK_LABEL
        card.fact = (f'Invoice {r["invoice_number"] or "with no number"} · '
                     f'{_date_text(r["invoice_date"]) or "no invoice date"}')
        # Aged as the Head page's receivables: the invoice date, else the trigger's Done.
        if r['invoice_date'] is not None:
            facts['since'] = r['invoice_date']
        elif r['trigger_status'] == Task.DONE and r['trigger_done_at'] is not None:
            facts['since'] = timezone.localdate(r['trigger_done_at'])
    elif status == PaymentMilestone.RECEIVED:
        facts['kind'] = 'received'
        card.pill, card.tone = 'Received', 'ok'
        card.amount, card.amount_label = rupees(r['amount_received']), 'received'
        card.fact = (f'Received {_date_text(r["received_date"])}' if r['received_date']
                     else 'Received')
    else:
        card.pill = status

    if receipts:
        # A receipt waiting for Finance comes first: confirming money needs no agreed
        # amount (FR24), and it is what Finance has to do on this milestone now.
        _receipt_action(user, card, receipts)
    elif facts['kind'] in ('m1_due', 'm23_due', 'invoiced') and facts['no_amount']:
        # D5: no amount, no button — the BD (R6) or the PM side (R15) sets it first.
        card.note = AMOUNT_NOT_SET_TEXT
    else:
        _milestone_action(user, project, card, facts['kind'], receipts_on)
    return card, facts


def _receipt_action(user, card, receipts):
    """A receipt waiting for Finance on this milestone: "Confirm receipt" on the oldest
    one the viewer may confirm, else the oldest one's page with why this viewer cannot
    confirm it (FIN-D-B3 answer 4). No query: the helpers compare loaded ids."""
    first = receipts[0]
    more = f' (+{len(receipts) - 1} more)' if len(receipts) > 1 else ''
    card.receipt_text = (f'Receipt {rupees(first.amount)} recorded '
                         f'{_date_text(timezone.localdate(first.recorded_at))}{more}'
                         ' · waiting for Finance')
    # FR2/FR11/D4: only an active Finance user who did not record it confirms a receipt,
    # and only while it is `recorded` (a queried one is answered first). Asked per receipt
    # through the helper receipts.confirm_receipt also asks.
    confirmable = next((x for x in receipts if user_can_confirm_receipt(user, x)), None)
    if confirmable is not None:
        card.button, card.target, card.receipt = 'Confirm receipt', 'receipt', confirmable
        return
    # F5: CEO, Admin and System Admin never open a receipt's page; they read the line
    # above only. Finance always may (FR2).
    if not user_can_view_receipt(user, first):
        return
    card.link, card.receipt = 'Open receipt', first
    # A Finance user who may open a `recorded` receipt on a live site but not confirm it
    # is its recorder (FR11): someone else confirms. A queried one waits for its answer.
    card.note = (QUERIED_TEXT if first.status == PaymentReceipt.QUERIED
                 else WAITING_OTHER_FINANCE_TEXT)


def _milestone_action(user, project, card, kind, receipts_on):
    """The one button for an M1 due (amount set), an M2/M3 due or an Invoiced milestone,
    drawn only where the form's own helper admits `user`. No query."""
    if kind == 'm23_due':
        # FIN-M-B3 ruling (a): Finance alone records an invoice (milestone_invoice asks the
        # same helper); the card's invoice fold-out is where it is typed.
        if user_can_invoice_milestone(user, project):
            card.button, card.target = 'Raise invoice', 'card'
        return
    if kind not in ('m1_due', 'invoiced'):
        return
    if receipts_on:
        # D10: with the switch on, money comes in through the receipt path. D6/FR11:
        # active Finance on a live, non-Cancelled site may record; CEO, Admin and System
        # Admin never do. The helper reads only the milestone's name and its site, so an
        # unsaved instance carrying the loaded site is enough (never saved, no query).
        # can_manage=False: no role this page admits records as the PM side.
        milestone = PaymentMilestone(pk=card.pk, milestone_name=card.name, project=project)
        if user_can_record_receipt(user, milestone, can_manage=False):
            card.button = 'Record advance' if kind == 'm1_due' else 'Record payment'
            card.target = 'record'
        return
    # Switch off: Finance's pencil on the card records the money (update_milestone admits
    # the Finance role); milestone_card_mode answers 'finance' for exactly that role, and
    # can_manage=False because only that answer matters here. No query.
    if milestone_card_mode(user, project, can_manage=False) == 'finance':
        card.button = 'Confirm advance' if kind == 'm1_due' else 'Record payment'
        card.target = 'card'


def _build_rows(user, sites, rows, items, receipts, receipts_on):
    """(listed SiteRows, tile figures) from the reads. The tiles are counted over every
    site in scope, not cut by chip or search, as the dashboard's figures are. No query."""
    by_site = {}
    for r in rows:
        by_site.setdefault(r['project'], []).append(r)
    item_by_pk = {i.pk: i for i in items}
    receipts_by_ms = {}
    for x in receipts:
        receipts_by_ms.setdefault(x.milestone_id, []).append(x)

    tiles = {'m1_due': 0, 'm23_due': 0, 'receipts': len(receipts),
             'receipts_sum': sum((x.amount or ZERO for x in receipts), ZERO),
             'to_collect': ZERO, 'invoices': 0}
    listed = []
    for project in sites:
        ms = sorted(by_site.get(project.pk, []), key=lambda r: r['milestone_name'])
        row = SiteRow(project=project, code=_site_code(project), bd_text=_bd_text(project),
                      no_bd=not project.bd_active)
        cards, kinds, dates = {}, [], []
        for r in ms:
            mine = receipts_by_ms.get(r['pk'], [])
            card, facts = _milestone_card(user, project, r, mine, receipts_on)
            cards[r['milestone_name']] = card
            kinds.append((r, facts))
            if mine:
                dates.append(timezone.localdate(mine[0].recorded_at))
            # Answer 13: the stored amount received — with the switch off Received
            # milestones only (H17, the Head page's money in); on, every milestone's,
            # which recompute keeps equal to its confirmed money.
            if receipts_on or r['status'] == PaymentMilestone.RECEIVED:
                row.received += r['amount_received'] or ZERO
            item = item_by_pk.get(r['pk'])
            if item is not None and item.movement is not None and (
                    row.movement is None or item.movement > row.movement):
                row.movement, row.latest_item = item.movement, item
        waiting = any(receipts_by_ms.get(r['pk']) for r in ms)

        m1_due = [r for r, f in kinds if f['kind'] == 'm1_due']
        m23_due = [r for r, f in kinds if f['kind'] == 'm23_due']
        invoiced = [f for r, f in kinds if f['kind'] == 'invoiced']
        tiles['m1_due'] += len(m1_due)
        tiles['m23_due'] += len(m23_due)
        tiles['invoices'] += len(invoiced)
        tiles['to_collect'] += sum((f['owed'] for f in invoiced if f['owed'] is not None),
                                   ZERO)

        # Answers 5 and 6: a Cancelled site is listed only while money is in play. CX-B2
        # (CX-A answer 5, pre-flight answer 10): confirmed money received counts as in
        # play too, since it is owed back to the customer, until the refund record exists.
        # row.received is that confirmed money (answer 13 above), so "money to return" is
        # the same figure the row already shows.
        money_back = project.status == CANCELLED and row.received > ZERO
        if project.status == CANCELLED and not (invoiced or waiting or money_back):
            continue
        if project.status in (DRAFT, CANCELLED):
            row.site_pill = project.status
        if money_back:
            row.site_pill = f'Cancelled · money to return {rupees(row.received)}'

        # The chips (answer 7). A Draft site is under "All" only (answer 6).
        row.chips.add('all')
        if project.status != DRAFT:
            if m1_due or m23_due or waiting:
                row.chips.add('needs')
            if invoiced:
                row.chips.add('awaiting')
            # "Open" = Pending where the Head counts it (due or not yet due) or Invoiced.
            open_unset = any(f['no_amount'] for r, f in kinds
                             if f['kind'] in ('m1_due', 'm23_due', 'not_due', 'invoiced'))
            # BD-2 (P8): "or BD" counts any due milestone, not M1 only. Since MSR-B1 the
            # site's BD records receipts on M1-M3, so a due M2/M3 on a site with no BD
            # needs a BD as much as a due M1 does.
            if open_unset or ((m1_due or m23_due) and row.no_bd):
                row.chips.add('no_amount')
            if (len(ms) == len(MILESTONE_NAMES)
                    and all(r['status'] == PaymentMilestone.RECEIVED for r in ms)):
                row.chips.add('paid')

        # The status pill: the first state that applies, in SITE_STATES' order.
        applies = {
            'm1_unset': any(r['amount'] is None for r in m1_due),
            'm1_due': bool(m1_due),
            'invoice': bool(m23_due),
            'receipt': waiting,
            'invoiced': bool(invoiced),
            'paid': 'paid' in row.chips,
            'nothing': True,
        }
        row.state, row.state_label, row.tone = next(s for s in SITE_STATES if applies[s[0]])

        # Answer 12: due = anything Finance or the client owes a move on. Its date is the
        # oldest of the due milestones' since, the invoices' age and the oldest waiting
        # receipt's recorded day.
        row.has_due = bool(m1_due or m23_due or invoiced or waiting)
        dates += [f['since'] for r, f in kinds
                  if f['kind'] in ('m1_due', 'm23_due', 'invoiced') and f['since']]
        row.since = min(dates) if dates else None

        # R12: the contract value only for a viewer the helper admits. No query.
        row.contract_shown = user_can_see_contract_value(user, project)
        if row.contract_shown:
            row.contract = rupees(project.contract_value)
        row.cards = [cards.get(name) for name in MILESTONE_NAMES]
        row.haystack = ' '.join(v for v in (
            row.code, project.project_id, project.customer_name, project.city,
            display_name(project.bd) if project.bd_id else '') if v).lower()
        listed.append(row)
    return listed, tiles


def _receipt_url(receipt, marker_query):
    return (reverse('receipt_detail', args=[receipt.milestone.project.project_id, receipt.pk])
            + f'?{marker_query}')


def _set_links(row, marker_query):
    """Every link of a SHOWN row, carrying this page's return marker (`marker_query`), so
    a save started from it comes back here with the same chip, search and page. The
    record-receipt form reads it too (FIN-D-B3b): its save lands on this page's receipts
    tile (#sec-to-confirm)."""
    project = row.project
    site_page = reverse('project_overview', args=[project.project_id])
    row.open_href = f'{site_page}?{marker_query}'
    row.activity_href = f'{site_page}?{marker_query}{ACTIVITY_ANCHOR}'
    for card in row.cards:
        if card is None:
            continue
        if card.target == 'card':
            card.href = f'{site_page}?{marker_query}{CARD_ANCHOR}'
        elif card.target == 'record':
            card.href = (reverse('receipt_record', args=[project.project_id, card.pk])
                         + f'?{marker_query}')
        elif card.target == 'receipt':
            card.href = _receipt_url(card.receipt, marker_query)
        if card.link:
            card.link_href = _receipt_url(card.receipt, marker_query)


def _sort_key(row):
    """Due sites first, oldest date first, undated due sites after the dated ones; then
    sites with nothing due, newest movement first (answer 12). The code breaks ties."""
    if row.has_due:
        return (0, row.since is None, row.since or date.max, row.code)
    return (1, row.movement is None,
            -row.movement.timestamp() if row.movement is not None else 0, row.code)


# ---------------------------------------------------------------------------
# The request
# ---------------------------------------------------------------------------

#: Which chip each tile opens (and shows as pressed).
TILE_CHIPS = {'to_act': 'needs', 'receipts': 'needs', 'to_collect': 'awaiting',
              'no_amount': 'no_amount'}


def _tiles(params, tiles, chip_counts, receipts_on, receipt_finance):
    """The four tiles (answers 8, 9), each a link to its chip."""
    to_act = tiles['m1_due'] + tiles['m23_due']
    out = [{'key': 'to_act', 'value': to_act, 'label': 'To confirm / invoice',
            'detail': f'M1 {tiles["m1_due"]} · M2/M3 {tiles["m23_due"]}',
            'tone': 'crit' if to_act else ''}]
    if receipts_on:
        out.append({'key': 'receipts', 'value': tiles['receipts'],
                    'label': 'Receipts to confirm',
                    'detail': f'{rupees(tiles["receipts_sum"])} recorded by BD / PM',
                    # Answer 3: the anchor a receipt action's return lands on.
                    'anchor': RECEIPTS_TO_CONFIRM_ANCHOR[1:],
                    'tone': 'warn' if tiles['receipts'] else ''})
    n = tiles['invoices']
    out += [
        {'key': 'to_collect', 'value': rupees(tiles['to_collect']), 'label': 'To collect',
         'detail': f'{n} invoice{"s" if n != 1 else ""}, unpaid', 'tone': ''},
        {'key': 'no_amount', 'value': chip_counts['no_amount'], 'label': 'No amount or BD',
         'detail': 'sites', 'tone': 'warn' if chip_counts['no_amount'] else ''},
    ]
    for t in out:
        chip = TILE_CHIPS[t['key']]
        # Answer 9: CEO, Admin and System Admin see the receipts count with no link; only
        # Finance checks receipts against the bank (FR2), so only Finance is led to them.
        linked = t['key'] != 'receipts' or receipt_finance
        t['href'] = _href(params, chip=chip, page=1) if linked else ''
        t['active'] = linked and params['chip'] == chip
    return out


def _tabs(user, active):
    """The "Sites / Money items" tabs (D4) with `active` ('sites' or 'items') pressed, or
    [] for a viewer who may not open Money items, so the Sites view draws no tab bar for
    them (its output stays what it was). No query: the profile is already loaded."""
    # D13: Money items is the Finance Head page's list, so only that page's audience — the
    # Finance Head, CEO, Admin and System Admin — is shown the tab. Plain Finance works the
    # Sites view and would only reach a 403 through it.
    if not user_can_view_finance_head_page(user):
        return []
    return [{'key': 'sites', 'label': 'Sites', 'href': reverse('finance_residential'),
             'active': active == 'sites'},
            {'key': 'items', 'label': 'Money items',
             'href': reverse('finance_residential_items'), 'active': active == 'items'}]


def _header(user):
    """The header's links (D5), the same on both views: Finance goes back to its
    dashboard; CEO, Admin and System Admin, whom the Finance dashboard refuses, back to
    their own landing page, with a plain "Finance" crumb. No query."""
    on_dashboard = user_can_view_finance_dashboard(user)
    return {
        'back_href': (reverse('finance_dashboard') if on_dashboard
                      else get_user_dashboard(user)),
        'back_label': '← Back to dashboard' if on_dashboard else '← Back',
        'dashboard_href': reverse('finance_dashboard') if on_dashboard else '',
    }


@login_required
@never_cache
@require_safe
def finance_residential(request):
    """
    The Residential page for Finance: tiles, filter chips and search, one row per live
    Residential site with M1-M3 inside, each with one button to the existing form
    (FIN-D-B3a, D5). Read only.
    Access: Finance (the Finance Head included), CEO, Admin and System Admin with an
    active login and profile (permissions.user_can_view_finance_type_pages, O3); everyone
    else gets the 403 page, anonymous users the login redirect. GET only (require_safe).
    never_cache, because Back after a save must not show the site as it was before.
    """
    # O3: Finance works here; CEO, Admin and System Admin read it. Every other role has no
    # portfolio money to read and is refused with the same 403 every wrong-role page
    # gives, so a probe learns nothing.
    if not user_can_view_finance_type_pages(request.user):
        return _forbidden(request)

    user = request.user
    today = timezone.localdate()
    params = _clean_params(request.GET)
    # The switch, read once, so the rows, the tiles and the history agree mid-request.
    receipts_on = receipts_live()

    sites = _sites()
    rows = list(milestone_rows(receipts_on))
    items = milestone_items(rows, receipts_on)
    receipts = _awaiting_receipts() if receipts_on else []
    listed, tiles = _build_rows(user, sites, rows, items, receipts, receipts_on)

    chip_counts = {key: sum(1 for r in listed if key in r.chips) for key, _ in CHIPS}
    q = params['q'].lower()
    kept = sorted((r for r in listed
                   if params['chip'] in r.chips and (not q or q in r.haystack)),
                  key=_sort_key)
    count = len(kept)
    pages = max(1, -(-count // PAGE_SIZE))
    page = min(params['page'], pages)       # past the last page: the last page
    params = {**params, 'page': page}
    shown = kept[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]

    # P8: the marker carries chip, search and page, built once for the shown rows.
    marker_query = return_query(return_marker(params))
    for row in shown:
        _set_links(row, marker_query)

    # Who moved each shown site last: the item list's history, read once for the shown
    # sites' latest-moving milestones only (queries 4-7, 8 with the switch on).
    latest = [r.latest_item for r in shown if r.latest_item is not None]
    load_history(latest, receipts_on, user, today)
    for r in shown:
        if r.latest_item is not None:
            r.last_date, r.last_who = r.latest_item.last_date, r.latest_item.last_who

    return render(request, 'projects/finance_residential.html', {
        'params': params,
        'tiles': _tiles(params, tiles, chip_counts, receipts_on,
                        user_is_receipt_finance(user)),
        'chips': [{'key': key, 'label': label, 'count': chip_counts[key],
                   'href': _href(params, chip=key, page=1),
                   'active': key == params['chip']} for key, label in CHIPS],
        'rows': shown,
        'count': count,
        'page': page,
        'pages': pages,
        'prev_href': _href(params, page=page - 1) if page > 1 else '',
        'next_href': _href(params, page=page + 1) if page < pages else '',
        'clear_search_href': _href(params, q='', page=1) if params['q'] else '',
        # The dashboard's "live sites" (Draft and Cancelled apart) and its "+ N Draft".
        'live_sites': sum(1 for s in sites if s.status not in (DRAFT, CANCELLED)),
        'drafts': sum(1 for s in sites if s.status == DRAFT),
        **_header(user),
        # FIN-D-B3c: [] for plain Finance, so this page renders for them as before.
        'tabs': _tabs(user, 'sites'),
    })


@login_required
@never_cache
@require_safe
def finance_residential_items(request):
    """
    The Residential page's "Money items" view (FIN-D-B3c, D4): the Finance Head page's
    "Every item" list fixed to Residential — money in (M1-M3) and out (payment requests
    and contractor bills on Residential sites) — each row expandable to its history.
    Read only.
    Access: the Finance Head, CEO, Admin and System Admin
    (permissions.user_can_view_finance_head_page, D13); plain Finance and every other role
    get the 403 page, anonymous users the login redirect. GET only (require_safe).
    never_cache, because Back from a queue must not show items as they were.
    """
    # D13: exactly the Finance Head page's audience, since this is that page's list. Plain
    # Finance works from the Sites view and Finance work instead; every other role reads
    # no portfolio money. Refused with the same 403 as the Head page, so a probe learns
    # nothing.
    if not user_can_view_finance_head_page(request.user):
        return _forbidden(request)

    user = request.user
    # The switch, read once, so the rows and their history agree mid-request.
    receipts_on = receipts_live()
    # P3: the type is this page's, whatever ?type= says (overridden, not refused). P4: no
    # `checks` is passed, so finance_head_items blanks any ?check= (the trust checks live
    # on the Head page, and some span every type), and no 'period' rides along, because
    # the list's 30-day window does not read it — so no link carries one.
    items = finance_head_items({**clean_item_params(request.GET), 'type': RESIDENTIAL},
                               # R-B4-7: a bill links to its approval only for a viewer
                               # the approvals list admits; at most one query.
                               user_can_view_approval_list(user),
                               receipts_on=receipts_on, viewer=user)
    # The forced type would make the list count as filtered on every visit and always
    # draw "Clear"; here only the viewer's own filters count (the list's own test, less
    # type; a check is always blank here).
    p = items['filters']['values']
    items['filters']['filtered'] = bool(p['dir'] or p['status'] or p['q']
                                        or p['sort'] != DEFAULT_SORT)

    return render(request, 'projects/finance_residential_items.html', {
        'items': items,
        'tabs': _tabs(user, 'items'),
        **_header(user),
    })
