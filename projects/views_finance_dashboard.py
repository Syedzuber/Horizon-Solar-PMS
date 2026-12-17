"""
FIN-D-B1 — the Finance dashboard (/finance/): the landing page of every Finance user, the
Finance Head included (FIN-D D1, 14 Dec 2026, which supersedes FIN-M-B8b R16 and FIN-H-B3
H13). Not to be confused with the RETIRED views.dashboard_finance (/dashboard/finance/),
which now only redirects here.

READ ONLY. Writes nothing, posts nothing; every button and link opens an existing page that
keeps its own gate.

TOP TO BOTTOM (D2)
    Do now             six cards, each a count, a title, one context line and a button to
                       the exact list it counts
    Projects by type   Residential, RESCO, CAPEX: one big number and a few key figures each
    Everything else    links in four groups, each shown only to users its page admits,
                       asked through that page's own helper

WHERE EVERY COUNT COMES FROM (D8/D11). Cards 1, 2, 3, 5 and 6 are the lengths and sums of
the lists views_finance_work.finance_work_figures() returns — the very function the Finance
work page draws its sections from — read with no search and no kind, so each card equals
the Finance work list its button opens (the kind filter cuts the list after the tiles are
counted, FIN-D-B0b). Card 4 and the RESCO card count APPROVED payment requests over
finance_head.scoped_payments(), all types (the same per-type counts). Nothing is
recomputed by hand.

QUERIES, fixed whatever the number of sites, milestones, payments or receipts: those of
finance_work_figures (milestones 1, payment counts 3, CAPEX tab 1, goods receipts 2, client
receipts 1 with the switch on and Finance only), plus the site figures (1 aggregate) and
the "No BD set" count (1). tests_finance_dashboard pins the total.

FIN-D-B2 — THE FINANCE HEAD'S MONEY BLOCK (D3, D13, D14, D17). For the Finance Head only,
the page also draws the Finance Head page's own blocks from the same source,
views_finance_head.finance_head_blocks(), and the same templates
(templates/projects/includes/): between Do now and Projects by type, "Money in and out"
(the period line, the period switch, the 7 tiles, Incoming and Outgoing with ageing, the
8-week chart); below Projects by type, Net by project type, Who recorded what and the
trust checks; "Everything else" stays last. No "Every item" list (D13): a check count
opens the Finance Head page's list, at this page's period (D14 as refined 15 Dec).
?period=month|30d|fy switches only that block (bad or missing -> month); the cards are
"now" and never read it. Queries for the Head: + finance_head_blocks() (11 off / 14 on),
and with the switch on the "No BD set" figure is the trust check's own count instead of
its own query (-1). Plain Finance never runs any of it (14 off / 15 on, unchanged).
"""
from decimal import Decimal
from urllib.parse import urlencode

from django.db.models import Count, Q
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .decorators import _forbidden, login_required
from .models import PaymentRequest
from .permissions import (dashboard_not_cancelled_sites, user_can_enter_epc_profit,
                          user_can_view_epc_profit, user_can_view_finance_dashboard,
                          user_can_view_finance_head_page,
                          user_can_view_finance_type_pages, user_can_view_finance_work,
                          user_can_view_goods_received, user_can_view_payment_queue,
                          user_can_view_purchases_workspace, user_can_view_site_dashboard,
                          user_has_dc_read_role, user_is_finance_head,
                          user_is_receipt_finance)
from .receipts import receipts_live
from .site_bd import sites_without_bd
# views_finance_head imports views_finance_work and views at module level, never this
# module, so this import is not circular.
from .views_finance_head import finance_head_blocks
from .views_finance_work import (INVOICE_OLD_DAYS, PAYMENT_TYPES, RECEIPT_DAYS,
                                 TYPE_LABELS, finance_work_figures, rupees)

#: H21: the money-out wording when no payment request is in the Finance Head page's scope
#: (answer 5: scoped, the Head page's own has_payment_data rule). Never ₹0.
NO_PAYMENTS_TEXT = 'No payment requests in PMS yet.'

#: The fixed lines on the RESCO and CAPEX cards (D2): PMS does not hold that money yet.
RESCO_BILLING_TEXT = 'Client billing for tenders is not in PMS yet.'
CAPEX_MONEY_TEXT = 'CAPEX money is not tracked in PMS yet.'

#: FIN-D-B2 (Zuber, 15 Dec): card 1's context line at 0.
NOTHING_TO_CONFIRM_TEXT = 'Nothing to confirm'
#: FIN-D-B2: card 4's context line, and the RESCO card's "Approved, to pay", when payment
#: requests are in scope but none (of that type) is approved — never "₹0" / "0 · ₹0".
#: With no request in scope at all, H21's NO_PAYMENTS_TEXT still applies.
NOTHING_APPROVED_TEXT = 'Nothing approved to pay'
#: FIN-D-B4a (D24, 15 Dec): the RESCO card's "Awaiting approval" when payment requests are
#: in scope but none of RESCO awaits approval — never "0 · ₹0". The RESCO page's tile
#: reads the same constant.
NOTHING_AWAITING_TEXT = 'Nothing awaiting approval'

#: Card 6's context line when nothing received in the window was damaged.
RECEIPTS_PLAIN_TEXT = 'for vendor payment matching'

DRAFT = 'Draft'


def _date(value):
    """'12 Nov 2026' — portable (strftime's %-d is not on Windows)."""
    return f'{value.day} {value:%b %Y}'


def _finance_work(**params):
    return f'{reverse("finance_work")}?{urlencode(params)}'


def _queue(**params):
    return reverse('payment_queue') + (f'?{urlencode(params)}' if params else '')


def _card(key, count, title, context, button, href, tone):
    """One Do now card. `tone` is the colour above 0 (D2: 'crit' red, 'warn' amber, 'ok'
    green); at 0 the card is grey and its button is still drawn."""
    return {'key': key, 'count': count, 'title': title, 'context': context,
            'button': button, 'href': href, 'tone': tone if count else 'zero'}


def _site_figures():
    """The project-type cards' site counts, ONE aggregate over
    permissions.dashboard_not_cancelled_sites() (not deleted, not a test site, not
    Cancelled; CX-B2 answer 7: a money scope, so a Completed site stays counted and the
    Residential card still equals the Finance Head's booked-sites count):

        residential        live Residential sites that are not Draft (activated: Active,
                           In Progress, Commissioned, On Hold — finance_head's
                           ACTIVATED_STATUSES, the Head page's booked-sites count)
        residential_draft  live Residential sites in Draft ("+ N Draft")
        resco              RESCO (stored OPEX) sites in execution: live and not Draft,
                           TB-1's definition (site_breakdown.in_execution), read here
                           directly because site_breakdown() would also work out
                           mobilized, active and the rest for every site, and cannot split
                           by type without a second query (pre-flight P4)
        resco_tenders      the tenders those sites belong to, deleted tenders left out
                           (answer 6). Project.program is a foreign key, so the join adds
                           at most one row per site and the other counts are not inflated
        capex              CAPEX sites in execution, the RESCO rule (answer 6)
    """
    in_execution = ~Q(status=DRAFT)
    return dashboard_not_cancelled_sites().aggregate(
        residential=Count('pk', filter=Q(project_type='Residential') & in_execution),
        residential_draft=Count('pk', filter=Q(project_type='Residential', status=DRAFT)),
        resco=Count('pk', filter=Q(project_type='OPEX') & in_execution),
        resco_tenders=Count('program', distinct=True,
                            filter=Q(project_type='OPEX', program__is_deleted=False)
                            & in_execution),
        capex=Count('pk', filter=Q(project_type='CAPEX') & in_execution),
    )


def _oldest_approved_type(figures, to_pay):
    """D18 (answer 4): the project type of the oldest APPROVED request by approved_at, the
    queue tab card 4 opens. Read from the per-type minimum finance_work_figures already
    fetched, so no query. When no approved request has an approval date (approvals before
    O4 have none), the first type in tab order with any approved; None with 0 approved,
    which opens the queue's default tab."""
    dated = [(figures.oldest_approved[value], index, value)
             for index, (value, _) in enumerate(PAYMENT_TYPES)
             if to_pay[value].count and figures.oldest_approved[value] is not None]
    if dated:
        return min(dated)[2]
    return next((value for value, _ in PAYMENT_TYPES if to_pay[value].count), None)


def _link(label, href, hint):
    return {'label': label, 'href': href, 'hint': hint}


def _other_links(user, figures, client_receipts_shown):
    """"Everything else" (D2), four groups with empty ones left out. Each link is shown
    only when its page's own access helper admits `user`, so no link here leads to a 403.
    No query: every helper reads the loaded profile, and the CAPEX tab test was read by
    finance_work_figures. FIN-D-A answers 2, 3 and 5: no Contractor bills, Reports or
    Delivery challans link."""
    money_in, money_out, deliveries, sites = [], [], [], []

    if user_can_view_finance_work(user):
        money_in.append(_link('Finance work', reverse('finance_work'), 'every list in one page'))
    # FIN-D-B3a: the Residential page, for whoever it admits (its own helper).
    if user_can_view_finance_type_pages(user):
        money_in.append(_link('Residential sites', reverse('finance_residential'),
                              'M1–M3 per site'))
    # The receipt sections exist only with the switch on and for active Finance
    # (FIN-M-B5-4a ruling 4); Finance work drops the focus for anyone else.
    if client_receipts_shown:
        money_in.append(_link('Receipts to confirm', _finance_work(focus='to_confirm'),
                              'recorded by BD / PM'))
    if user_can_enter_epc_profit(user):
        money_in.append(_link('EPC entry', reverse('finance_epc'), 'costs per site'))

    if user_can_view_payment_queue(user):
        for value, label in PAYMENT_TYPES:
            # The queue draws its CAPEX tab only once CAPEX money exists (A5); a link to a
            # tab it does not draw would open the Residential one.
            if value == 'CAPEX' and not figures.capex_shown:
                continue
            money_out.append(_link(f'Payments queue · {label}', _queue(tab=value),
                                   'approve and pay'))
    # FIN-D-B4a: the RESCO page, for whoever it admits (its own helper).
    if user_can_view_finance_type_pages(user):
        money_out.append(_link('RESCO tenders', reverse('finance_resco'),
                               'money out per tender'))
    if user_can_view_purchases_workspace(user):
        money_out.append(_link('Purchases (PO/PI)', reverse('purchases_workspace'),
                               'orders and their money'))

    if user_can_view_goods_received(user):
        deliveries.append(_link('Goods received', reverse('goods_received'),
                                'every challan, read only'))
    if user_can_view_epc_profit(user):
        deliveries.append(_link('EPC report', reverse('finance_epc_report'),
                                'revenue and expenses'))

    # The Site Dashboard and the Tenders Gantt share one gate (views_tenders_gantt asks
    # user_can_view_site_dashboard too).
    if user_can_view_site_dashboard(user):
        sites.append(_link('Site Dashboard', reverse('site_dashboard'), 'every live site'))
        sites.append(_link('Tenders Gantt', reverse('tenders_gantt'), 'RESCO tenders'))
    # FIN-D-B4b: the CAPEX page, for whoever it admits (its own helper), after the Tenders
    # Gantt and before the Finance Head page (answer 1).
    if user_can_view_finance_type_pages(user):
        sites.append(_link('CAPEX sites', reverse('finance_capex'), 'site list'))
    if user_can_view_finance_head_page(user):
        sites.append(_link('Finance Head page', reverse('finance_head'), 'money in and out'))

    groups = [('Money in', money_in), ('Money out', money_out),
              ('Deliveries and cost', deliveries), ('Sites and reports', sites)]
    return [{'label': label, 'links': links} for label, links in groups if links]


@login_required
@never_cache
@require_safe
def finance_dashboard(request):
    """
    The Finance dashboard: six Do now cards, three project-type cards and every Finance
    link the user may open (FIN-D-B1). Read only.
    Access: active Finance users, the Finance Head included
    (permissions.user_can_view_finance_dashboard, O3); everyone else gets the 403 page,
    anonymous users the login redirect. GET only (require_safe). never_cache, because Back
    from a list Finance has just worked through must not show the old counts.
    """
    # Only active Finance users (the Head included) land and work here. CEO, Admin and
    # System Admin keep the Site Dashboard and read the Finance Head page; every other role
    # has no Finance work. Refused with the same 403 every wrong-role page gives.
    if not user_can_view_finance_dashboard(request.user):
        return _forbidden(request)

    user = request.user
    today = timezone.localdate()
    receipts_on = receipts_live()
    # Card 3 exists only with the switch on (D10) and for users the receipt sections are
    # drawn for (Finance work's own rule), so its button never opens a dropped focus.
    client_receipts_shown = receipts_on and user_is_receipt_finance(user)
    figures = finance_work_figures(user, today, receipts_on=receipts_on,
                                   client_receipts_shown=client_receipts_shown,
                                   dc_readable=user_has_dc_read_role(user))

    # Cards 1 and 2: the to-act milestones split by kind, as Finance work's two milestone
    # tiles count them.
    advances = [r for r in figures.to_act if r.kind == 'advance']
    to_invoice = sum(1 for r in figures.to_act if r.kind == 'invoice')
    advance_context = []
    dated = [r.since for r in advances if r.since is not None]
    if dated:
        advance_context.append(f'oldest due since {_date(min(dated))}')
    amount_unset = sum(1 for r in advances if r.milestone.amount is None)
    if amount_unset:
        advance_context.append(f'amount not set on {amount_unset}')
    if not advances:
        advance_context = [NOTHING_TO_CONFIRM_TEXT]

    # Card 5: Finance work's invoiced tile, the same sums (FIN-D-B0a, D12).
    due_sum = sum((r.due_value for r in figures.invoiced if r.due_value is not None),
                  Decimal('0'))
    old_invoices = sum(1 for r in figures.invoiced if (r.waiting or 0) > INVOICE_OLD_DAYS)

    # Card 4 and the RESCO card: APPROVED requests over scoped_payments(), all types.
    # Queue tabs still count test-site payments (FIN-D follow-up: scope the payments queue),
    # so a tab can show more than this card (answer 3: accepted).
    approved, awaiting = PaymentRequest.APPROVED, PaymentRequest.PENDING_APPROVAL
    counts = figures.payment_counts
    to_pay = {value: counts[value][approved] for value, _ in PAYMENT_TYPES}
    to_pay_n = sum(t.count for t in to_pay.values())
    to_pay_sum = sum((t.amount for t in to_pay.values()), Decimal('0'))
    # H21 (answer 5): any request in the Head page's scope, any status — read off the
    # counts already fetched, so no query.
    has_payment_data = any(t.count for per_type in counts.values() for t in per_type.values())
    if has_payment_data and not to_pay_n:
        pay_context = NOTHING_APPROVED_TEXT
    elif has_payment_data:
        pay_context = ' · '.join(
            [rupees(to_pay_sum)] + [f'{TYPE_LABELS[value]} {to_pay[value].count}'
                                    for value, _ in PAYMENT_TYPES if to_pay[value].count])
    else:
        pay_context = NO_PAYMENTS_TEXT
    oldest_type = _oldest_approved_type(figures, to_pay)
    pay_href = (_queue(tab=oldest_type, status=approved) if oldest_type
                else _queue(status=approved))

    damaged = sum(1 for r in figures.receipts if r.state == 'damaged')

    cards = [
        _card('advances', len(advances), 'M1 advances to confirm', ' · '.join(advance_context),
              'Confirm advances', _finance_work(focus='milestones', kind='advance'), 'crit'),
        _card('invoices', to_invoice, 'Invoices to raise (M2/M3 due)',
              f'{figures.not_due} more not yet due',
              'Raise invoices', _finance_work(focus='milestones', kind='invoice'), 'crit'),
    ]
    if client_receipts_shown:
        receipts_sum = sum((r.receipt.amount for r in figures.to_confirm), Decimal('0'))
        # Answer 9: whole rupees, like every other card.
        cards.append(_card('to_confirm', len(figures.to_confirm), 'Receipts recorded by BD / PM',
                           f'{rupees(receipts_sum)} to check against the bank',
                           'Confirm receipts', _finance_work(focus='to_confirm'), 'warn'))
    cards += [
        _card('to_pay', to_pay_n, 'Approved payments to pay', pay_context,
              'Pay now', pay_href, 'ok'),
        _card('invoiced', len(figures.invoiced), 'Invoiced, awaiting client payment',
              f'{rupees(due_sum)} due · {old_invoices} over {INVOICE_OLD_DAYS} days',
              'Follow up', _finance_work(focus='invoiced'), 'warn'),
        _card('receipts', len(figures.receipts), f'Goods received, last {RECEIPT_DAYS} days',
              f'{damaged} damaged' if damaged else RECEIPTS_PLAIN_TEXT,
              'Check receipts', _finance_work(focus='receipts'), ''),
    ]

    # FIN-D-B2: the Finance Head's money block. user_is_finance_head (permissions.py) admits
    # only an active Finance user holding the Head flag: the blocks show company-wide money
    # in and out, which the Finance Head page shows only to the Head (and CEO / Admin /
    # System Admin, who do not open this page). Plain Finance gets none of it, and none of
    # its queries run.
    head = None
    if user_is_finance_head(user):
        # The raw ?period= value: finance_head_blocks() cleans it (bad or missing -> month).
        head = finance_head_blocks(user, request.GET.get('period', ''), receipts_on)

    sites = _site_figures()
    # "No BD set" (D8, FIN-D-B2 answer 8): site_bd.sites_without_bd(), the trust check's own
    # definition. For the Head with the switch on, the trust check on this same page has
    # already listed those sites, so its count is reused: no second query, and the card and
    # the check can never show two numbers.
    no_bd_check = (next((c for c in head.checks['checks'] if c['key'] == 'no_bd'), None)
                   if head else None)
    no_bd = no_bd_check['count'] if no_bd_check else sites_without_bd().count()
    opex_to_pay, opex_awaiting = counts['OPEX'][approved], counts['OPEX'][awaiting]
    type_cards = [
        {'key': 'residential', 'name': 'Residential', 'big': sites['residential'],
         'big_label': 'live sites',
         'aside': f'+ {sites["residential_draft"]} Draft' if sites['residential_draft'] else '',
         'figures': [('Milestones due', len(advances) + to_invoice),
                     ('To collect', rupees(due_sum)),
                     ('No BD set', no_bd)],
         'money_note': '', 'note': '',
         # FIN-D-B3a: the Residential page. Everyone this page admits (active Finance)
         # is admitted there too (user_can_view_finance_type_pages), so no 403 behind it.
         'button': 'Open Residential', 'href': reverse('finance_residential')},
        {'key': 'resco', 'name': 'RESCO', 'big': sites['resco'],
         'big_label': 'sites in execution',
         'aside': f'across {sites["resco_tenders"]} tender{"s" if sites["resco_tenders"] != 1 else ""}',
         # H21: the money-out figures read the H21 wording when no payment is in scope.
         # Queue tabs still count test-site payments (FIN-D follow-up: scope the payments
         # queue), so the RESCO tab can show more than these.
         'figures': ([('Approved, to pay',
                       f'{opex_to_pay.count} · {rupees(opex_to_pay.amount)}'
                       if opex_to_pay.count else NOTHING_APPROVED_TEXT),
                      ('Awaiting approval',
                       f'{opex_awaiting.count} · {rupees(opex_awaiting.requested)}'
                       if opex_awaiting.count else NOTHING_AWAITING_TEXT)]
                     if has_payment_data else []),
         'money_note': '' if has_payment_data else NO_PAYMENTS_TEXT,
         'note': RESCO_BILLING_TEXT,
         # FIN-D-B4a: the RESCO page. Everyone this page admits (active Finance) is
         # admitted there too (user_can_view_finance_type_pages), so no 403 behind it.
         'button': 'Open RESCO', 'href': reverse('finance_resco')},
        {'key': 'capex', 'name': 'CAPEX', 'big': sites['capex'],
         'big_label': 'sites in execution', 'aside': '', 'figures': [],
         'money_note': '', 'note': CAPEX_MONEY_TEXT,
         # FIN-D-B4b: the CAPEX page, always drawn (it lists sites, so it never depends on
         # the queue's CAPEX tab). Everyone this page admits (active Finance) is admitted
         # there too (user_can_view_finance_type_pages), so no 403 behind it.
         'button': 'Open CAPEX sites', 'href': reverse('finance_capex')},
    ]

    context = {
        'today': today,
        'cards': cards,
        'type_cards': type_cards,
        'groups': _other_links(user, figures, client_receipts_shown),
        'site_dashboard_shown': user_can_view_site_dashboard(user),
        'head_block': head is not None,
    }
    if head:
        # The blocks read the Finance Head page's own context keys. Its `cards` (Net by
        # project type) would hide this page's Do now `cards`, so they ride as `net_cards`
        # and the template hands them to the include as `cards`.
        context.update({k: v for k, v in head.context.items() if k != 'cards'})
        context['net_cards'] = head.context['cards']
        context['finance_head_url'] = reverse('finance_head')
    return render(request, 'projects/finance_dashboard.html', context)
