"""
FIN-D-B0a — Finance work (/finance/work/) follows the Finance Head page's scope, amount and
ageing rules (Zuber, 14 Dec 2026: D11, D12; pre-flight answers Q1-Q7).

WHAT THIS PINS
    Scope (D11)   a test site and a soft-deleted site appear in none of Finance work's
                  tiles or sections (milestones, invoiced, client receipts to confirm and
                  confirmed, payment requests, goods received); the same rows on a normal
                  site appear in all. A Cancelled site's invoiced milestone stays (money is
                  owed); its Pending not-due milestone is neither listed nor counted.
    Payments      counted and listed through finance_head.scoped_payments(): an order whose
                  only site is a test site is out; one covering a test and a normal site is
                  in (Q1: the rows follow the counts).
    Amount (D12)  an invoice with no invoice amount shows the agreed amount, marked
                  "agreed amount, no invoice amount", and the tile sum uses it (Q4).
    Ageing (D12)  over 30 days counts from the invoice date, else the trigger task's Done
                  date; neither is "age unknown" and never over 30 (Q5).
    Match         for the same fixtures Finance work's figures equal
                  finance_head_summary()'s, switch on and off.
    Queries       the same number at 3 and 30 sites and 0 and 10 payments, switch on and
                  off; switch on costs exactly one more (the client-receipt read).

Run with:
    python manage.py test projects.tests_fin_d_b0a --settings=solarpms.test_settings
"""
from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from .finance_head import finance_head_summary
from .models import PaymentMilestone, PaymentReceipt, PaymentRequest, VendorOrderSite
from .tests_finance_work import HANDOVER, PO_BC, URL, FinanceWorkFixture
from .views_finance_work import rupees

ON = override_settings(CLIENT_RECEIPTS_LIVE=True)
OFF = override_settings(CLIENT_RECEIPTS_LIVE=False)
AGREED_MARKER = 'agreed amount, no invoice amount'
OVER_30_BUCKETS = ('31-60', '61-90', '90+')


class B0aFixture(FinanceWorkFixture):

    def order_payment(self, sites, status=PaymentRequest.APPROVED, amount='100000',
                      project_type='Residential', days_ago=1):
        """A payment request on a new order sized against `sites` (VendorOrderSite). An
        approved one carries its approved amount (payment_request_approval_has_amount)."""
        p = self.payment(project_type, status=status, amount=amount, days_ago=days_ago,
                         approved=amount if status == PaymentRequest.APPROVED else None)
        for s in sites:
            VendorOrderSite.objects.create(order=p.vendor_order, project=s)
        return p

    def client_receipt(self, milestone, status=PaymentReceipt.RECORDED, days_ago=1):
        """A client receipt (money a client paid us) on `milestone`. Created directly: the
        page only reads the rows, and no writer's recompute is wanted here."""
        now = timezone.now()
        fields = {}
        if status == PaymentReceipt.CONFIRMED:
            fields = {'confirmed_by': self.finance, 'confirmed_at': now}
        return PaymentReceipt.objects.create(
            milestone=milestone, status=status, amount=Decimal('1000'),
            date_received=self.today, mode=PaymentReceipt.UPI, recorded_by=self.pm,
            recorded_at=now - timedelta(days=days_ago), **fields)

    def populate(self, site, payments=True):
        """Everything Finance work shows, on `site`: a due M1, a due M2, an invoiced M3,
        a receipt to confirm, a confirmed receipt, a payment to pay and one awaiting
        approval (unless `payments` is False), and a goods receipt this week. Returns the
        objects by name."""
        m1 = self.milestone(site, 'M1')
        m2 = self.milestone(site, 'M2', amount=Decimal('150000'))
        self.trigger(site, PO_BC, done_days_ago=4)
        m3 = self.milestone(site, 'M3', status=PaymentMilestone.INVOICED,
                            invoice_number=f'INV-{site.project_id}',
                            invoice_amount=Decimal('200000'),
                            invoice_date=self.today - timedelta(days=5))
        made = {
            'm1': m1, 'm2': m2, 'm3': m3,
            'to_confirm': self.client_receipt(m1),
            'confirmed': self.client_receipt(m2, status=PaymentReceipt.CONFIRMED),
            'grn': self.receipt(site),
        }
        if payments:
            made['to_pay'] = self.order_payment([site])
            made['awaiting'] = self.order_payment([site],
                                                  status=PaymentRequest.PENDING_APPROVAL)
        return made

    def seen(self, ctx):
        """Every object id Finance work shows, by section."""
        return {
            'to_act': {r.milestone.pk for r in ctx['to_act']},
            'invoiced': {r.milestone.pk for r in ctx['invoiced']},
            'to_confirm': {r.receipt.pk for r in ctx['to_confirm']},
            'confirmed': {r.receipt.pk for r in ctx['confirmed_recent']},
            'payments': {r.payment.pk for r in ctx['payments']['rows']},
            'grn': {r.receipt.pk for r in ctx['receipts']},
        }

    def tiles(self, ctx):
        return {t['label']: t['value'] for t in ctx['tiles']}

    def invoiced_row(self, ctx, milestone):
        return next(r for r in ctx['invoiced'] if r.milestone.pk == milestone.pk)

    def invoiced_html(self, milestone):
        """The invoiced row's own markup (its button and detail)."""
        html = self.get(self.finance).content.decode()
        return html.split(f'data-milestone="{milestone.pk}"')[1].split('data-milestone=')[0]


# ---------------------------------------------------------------------------
# D11: test and deleted sites are out of every figure; Cancelled stays where owed
# ---------------------------------------------------------------------------

@ON
class ScopeTests(B0aFixture):

    def test_a_normal_site_appears_in_every_section_and_tile(self):
        o = self.populate(self.site())
        ctx = self.ctx()
        seen = self.seen(ctx)
        self.assertEqual(seen['to_act'], {o['m1'].pk, o['m2'].pk})
        self.assertEqual(seen['invoiced'], {o['m3'].pk})
        self.assertEqual(seen['to_confirm'], {o['to_confirm'].pk})
        self.assertEqual(seen['confirmed'], {o['confirmed'].pk})
        self.assertEqual(seen['payments'], {o['to_pay'].pk, o['awaiting'].pk})
        self.assertEqual(seen['grn'], {o['grn'].pk})
        self.assertEqual(self.tiles(ctx), {
            'M1 advances to confirm': 1, 'M2/M3 due to invoice': 1,
            'Invoiced, awaiting payment': 1, 'Receipts to confirm': 1,
            'Payments awaiting approval': 1, 'Approved, to pay': 1, 'Receipts with damage': 0})
        self.assertEqual(ctx['payments']['awaiting'] + ctx['payments']['to_pay'], 2)

    def assert_nowhere(self, **site_fields):
        self.populate(self.site(**site_fields))
        ctx = self.ctx()
        for section, ids in self.seen(ctx).items():
            with self.subTest(section=section):
                self.assertEqual(ids, set())
        self.assertEqual(set(self.tiles(ctx).values()), {0})
        self.assertEqual(ctx['not_due'], 0)
        payments = ctx['payments']
        self.assertEqual((payments['awaiting'], payments['to_pay'], payments['more']), (0, 0, 0))
        self.assertEqual([b['open'] for b in payments['buttons']], [0] * len(payments['buttons']))
        self.assertIn('₹0 due', self.tile(ctx, 'Invoiced, awaiting payment')['detail'])

    def test_a_test_site_appears_nowhere(self):
        self.assert_nowhere(is_test=True)

    def test_a_deleted_site_appears_nowhere(self):
        self.assert_nowhere(is_deleted=True)

    def test_a_cancelled_sites_invoice_stays_and_its_pending_not_due_milestone_does_not(self):
        cancelled = self.site(status='Cancelled')
        invoice = self.milestone(cancelled, 'M2', status=PaymentMilestone.INVOICED,
                                 invoice_amount=Decimal('50000'),
                                 invoice_date=self.today - timedelta(days=3))
        pending = self.milestone(cancelled, 'M3')
        self.trigger(cancelled, HANDOVER, status='Not Started')
        ctx = self.ctx()
        self.assertEqual(self.seen(ctx)['invoiced'], {invoice.pk})
        self.assertNotIn(pending.pk, self.seen(ctx)['to_act'])
        self.assertEqual(ctx['not_due'], 0)

    def test_a_cancelled_site_with_only_a_pending_not_due_milestone_is_not_shown(self):
        cancelled = self.site(status='Cancelled')
        self.milestone(cancelled, 'M2')
        self.trigger(cancelled, PO_BC, status='Not Started')
        ctx = self.ctx()
        self.assertEqual((self.seen(ctx)['to_act'], self.seen(ctx)['invoiced'], ctx['not_due']),
                         (set(), set(), 0))

    def test_a_goods_receipt_on_a_cancelled_site_stays(self):
        # A vendor may still be owed for goods delivered to a site later cancelled.
        grn = self.receipt(self.site(status='Cancelled'))
        self.assertEqual(self.seen(self.ctx())['grn'], {grn.pk})


# ---------------------------------------------------------------------------
# Payments through scoped_payments()
# ---------------------------------------------------------------------------

@ON
class PaymentScopeTests(B0aFixture):

    def test_an_order_covering_only_a_test_site_is_not_counted_or_listed(self):
        self.order_payment([self.site(is_test=True)])
        ctx = self.ctx()
        self.assertEqual(self.tiles(ctx)['Approved, to pay'], 0)
        self.assertEqual(ctx['payments']['rows'], [])
        self.assertEqual(ctx['payments']['to_pay'], 0)

    def test_an_order_covering_a_test_and_a_normal_site_is_counted_and_listed(self):
        p = self.order_payment([self.site(is_test=True), self.site()])
        ctx = self.ctx()
        self.assertEqual(self.tiles(ctx)['Approved, to pay'], 1)
        self.assertEqual(self.seen(ctx)['payments'], {p.pk})

    def test_an_order_naming_no_site_is_still_counted(self):
        p = self.order_payment([])
        ctx = self.ctx()
        self.assertEqual(self.tiles(ctx)['Approved, to pay'], 1)
        self.assertEqual(self.seen(ctx)['payments'], {p.pk})

    def test_more_counts_only_scoped_payments(self):
        real = self.site()
        for i in range(6):
            self.order_payment([real], days_ago=i + 1)
        self.order_payment([self.site(is_test=True)], days_ago=30)  # oldest, but test only
        payments = self.ctx()['payments']
        self.assertEqual((len(payments['rows']), payments['more']), (5, 1))
        self.assertEqual(payments['buttons'][0]['open'], 6)


# ---------------------------------------------------------------------------
# D12: the invoice amount, else the agreed amount, marked
# ---------------------------------------------------------------------------

class AmountTests(B0aFixture):

    def setUp(self):
        super().setUp()
        self.with_invoice = self.milestone(self.site(), 'M2', status=PaymentMilestone.INVOICED,
                                           amount=Decimal('80000'),
                                           invoice_amount=Decimal('250000'),
                                           invoice_date=self.today - timedelta(days=2))
        self.agreed_only = self.milestone(self.site(), 'M2', status=PaymentMilestone.INVOICED,
                                          amount=Decimal('99000'),
                                          invoice_date=self.today - timedelta(days=1))
        self.neither = self.milestone(self.site(), 'M3', status=PaymentMilestone.INVOICED,
                                      invoice_date=self.today)

    def check(self):
        ctx = self.ctx()
        row = self.invoiced_row(ctx, self.agreed_only)
        self.assertEqual((row.due, row.due_value, row.agreed_fallback),
                         ('₹99,000', Decimal('99000'), True))
        self.assertIsNone(row.invoiced)
        own = self.invoiced_row(ctx, self.with_invoice)
        self.assertEqual((own.due, own.agreed_fallback), ('₹2,50,000', False))
        none = self.invoiced_row(ctx, self.neither)
        self.assertEqual((none.due, none.agreed_fallback), (None, False))
        self.assertEqual(self.tile(ctx, 'Invoiced, awaiting payment')['detail'],
                         '₹3,49,000 due · 1 amount not set · '
                         f'1 {AGREED_MARKER} · 0 over 30 days')
        block = self.invoiced_html(self.agreed_only)
        self.assertIn('data-due>₹99,000</span>', block)
        self.assertIn(f'data-agreed-fallback>{AGREED_MARKER}</span>', block)
        self.assertNotIn(AGREED_MARKER, self.invoiced_html(self.with_invoice))
        self.assertIn('amount not set', self.invoiced_html(self.neither))
        self.assertIn('Due = invoice amount (else the agreed amount) less what has been '
                      'received.', self.get(self.finance).content.decode())

    def test_switch_on(self):
        with ON:
            self.check()

    def test_switch_off(self):
        with OFF:
            self.check()

    def test_switch_on_nets_confirmed_money_from_the_agreed_amount(self):
        PaymentMilestone.objects.filter(pk=self.agreed_only.pk).update(
            amount_received=Decimal('9000'))
        with ON:
            row = self.invoiced_row(self.ctx(), self.agreed_only)
        self.assertEqual((row.due, row.agreed_fallback), ('₹90,000', True))

    def test_no_marker_in_the_tile_when_every_invoice_has_an_amount(self):
        PaymentMilestone.objects.filter(pk=self.agreed_only.pk).update(
            invoice_amount=Decimal('99000'))
        with ON:
            detail = self.tile(self.ctx(), 'Invoiced, awaiting payment')['detail']
        self.assertNotIn(AGREED_MARKER, detail)


# ---------------------------------------------------------------------------
# D12: ageing from the invoice date, else the trigger task's Done date
# ---------------------------------------------------------------------------

@ON
class AgeingTests(B0aFixture):

    def setUp(self):
        super().setUp()
        self.by_invoice = self.milestone(self.site(), 'M2', status=PaymentMilestone.INVOICED,
                                         invoice_amount=Decimal('1000'),
                                         invoice_date=self.today - timedelta(days=40))
        trigger_site = self.site()
        self.by_trigger = self.milestone(trigger_site, 'M3', status=PaymentMilestone.INVOICED,
                                         invoice_amount=Decimal('1000'))
        self.trigger(trigger_site, HANDOVER, done_days_ago=45)
        undated_site = self.site()
        self.undated = self.milestone(undated_site, 'M3', status=PaymentMilestone.INVOICED,
                                      invoice_amount=Decimal('1000'))
        # A trigger that is not Done gives no date to count from.
        self.trigger(undated_site, HANDOVER, status='In Progress')
        self.recent = self.milestone(self.site(), 'M2', status=PaymentMilestone.INVOICED,
                                     invoice_amount=Decimal('1000'),
                                     invoice_date=self.today - timedelta(days=10))

    def test_invoice_date_40_days_ago_is_over_30(self):
        row = self.invoiced_row(self.ctx(), self.by_invoice)
        self.assertEqual((row.waiting, row.age_basis, row.tone), (40, 'invoice_date', 'crit'))
        self.assertIn('40d since invoice</span>', self.invoiced_html(self.by_invoice))

    def test_no_invoice_date_counts_from_the_trigger_tasks_done_date(self):
        row = self.invoiced_row(self.ctx(), self.by_trigger)
        self.assertEqual((row.waiting, row.age_basis, row.tone), (45, 'trigger_date', 'crit'))
        self.assertEqual(row.since, self.today - timedelta(days=45))
        block = self.invoiced_html(self.by_trigger)
        self.assertIn(f'45d since {HANDOVER} Done</span>', block)
        self.assertIn('trigger Done, no invoice date', block)

    def test_neither_date_is_age_unknown_and_never_over_30(self):
        row = self.invoiced_row(self.ctx(), self.undated)
        self.assertEqual((row.waiting, row.since, row.age_basis, row.tone),
                         (None, None, 'unknown', 'mut'))
        block = self.invoiced_html(self.undated)
        self.assertIn('<span class="pill mut" data-age-unknown>age unknown</span>', block)

    def test_the_tile_counts_both_dated_rows_over_30_and_not_the_undated_one(self):
        detail = self.tile(self.ctx(), 'Invoiced, awaiting payment')['detail']
        self.assertTrue(detail.endswith('· 2 over 30 days'), detail)

    def test_sorted_by_the_ageing_date_undated_last(self):
        order = [r.milestone.pk for r in self.ctx()['invoiced']]
        self.assertEqual(order, [self.by_trigger.pk, self.by_invoice.pk, self.recent.pk,
                                 self.undated.pk])

    def test_an_invoice_date_wins_over_the_trigger_date(self):
        PaymentMilestone.objects.filter(pk=self.by_trigger.pk).update(
            invoice_date=self.today - timedelta(days=3))
        row = self.invoiced_row(self.ctx(), self.by_trigger)
        self.assertEqual((row.waiting, row.age_basis), (3, 'invoice_date'))


# ---------------------------------------------------------------------------
# Finance work's figures equal finance_head_summary()'s
# ---------------------------------------------------------------------------

class MatchTests(B0aFixture):

    def setUp(self):
        super().setUp()
        days = timedelta(days=1)
        for fields in ({}, {}, {'is_test': True}, {'is_deleted': True}):
            self.populate(self.site(**fields))
            not_due = self.site(**fields)
            self.milestone(not_due, 'M2')                             # trigger not Done
            self.trigger(not_due, PO_BC, status='Not Started')
        # An agreed-amount fallback (over 30 by its invoice date) with a queried receipt.
        a = self.site()
        fallback = self.milestone(a, 'M2', status=PaymentMilestone.INVOICED,
                                  amount=Decimal('99000'), invoice_date=self.today - 35 * days)
        self.client_receipt(fallback, status=PaymentReceipt.QUERIED)
        # No invoice date: aged from the trigger's Done date (70 days, over 30).
        b = self.site()
        self.milestone(b, 'M3', status=PaymentMilestone.INVOICED, invoice_amount=Decimal('7000'))
        self.trigger(b, HANDOVER, done_days_ago=70)
        # Neither date: 'unknown', never over 30.
        self.milestone(self.site(), 'M3', status=PaymentMilestone.INVOICED,
                       invoice_amount=Decimal('3000'))
        # A Cancelled site's invoice (owed) and its Pending M1 (nobody's to act on).
        c = self.site(status='Cancelled')
        self.milestone(c, 'M2', status=PaymentMilestone.INVOICED,
                       invoice_amount=Decimal('11000'), invoice_date=self.today - 100 * days)
        self.milestone(c, 'M1')
        # Payments: test + normal site (in), test site only (out), no site at all (in).
        self.order_payment([self.site(is_test=True), a], amount='5000')
        self.order_payment([self.site(is_test=True)], amount='6000')
        self.order_payment([], status=PaymentRequest.PENDING_APPROVAL, amount='7000',
                           project_type='OPEX')

    def compare(self, on):
        ctx = self.ctx()
        s = finance_head_summary('month', receipts_on=on)
        invoiced = ctx['invoiced']
        over_30 = sum(1 for r in invoiced if (r.waiting or 0) > 30)
        figures = {
            'm1_due': sum(1 for r in ctx['to_act'] if r.kind == 'advance'),
            'm2_m3_due': sum(1 for r in ctx['to_act'] if r.kind == 'invoice'),
            'not_due': ctx['not_due'],
            'invoiced': len(invoiced),
            'invoiced_sum': sum((r.due_value for r in invoiced if r.due_value is not None),
                                Decimal('0')),
            'over_30': over_30,
            'awaiting': self.tiles(ctx)['Payments awaiting approval'],
            'to_pay': self.tiles(ctx)['Approved, to pay'],
        }
        head = {
            'm1_due': s['due']['m1']['count'],
            'm2_m3_due': s['due']['m2_m3']['count'],
            'not_due': s['not_due']['count'],
            'invoiced': s['invoiced']['count'],
            'invoiced_sum': s['invoiced']['sum'],
            'over_30': sum(s['receivables_ageing']['buckets'][b]['count']
                           for b in OVER_30_BUCKETS),
            'awaiting': s['awaiting']['count'],
            'to_pay': s['to_pay']['count'],
        }
        if on:
            figures['to_confirm'] = self.tiles(ctx)['Receipts to confirm']
            head['to_confirm'] = s['awaiting_receipts']['count']
        self.assertEqual(figures, head)
        self.assertEqual(ctx['payments']['totals']['to_pay_sum'], rupees(s['to_pay']['sum']))
        return figures

    def test_switch_on(self):
        with ON:
            figures = self.compare(on=True)
        # The fixture is not empty: every figure is exercised.
        self.assertEqual(figures, {
            'm1_due': 2, 'm2_m3_due': 2, 'not_due': 2, 'invoiced': 6,
            'invoiced_sum': Decimal('520000'), 'over_30': 3, 'awaiting': 3, 'to_pay': 3,
            'to_confirm': 3})

    def test_switch_off(self):
        with OFF:
            figures = self.compare(on=False)
        self.assertEqual(figures['invoiced_sum'], Decimal('520000'))


# ---------------------------------------------------------------------------
# Queries: fixed whatever the data, switch on and off
# ---------------------------------------------------------------------------

class QueryCountTests(B0aFixture):

    def add_sites(self, n):
        """n sites, every third a test site, each with every section's rows but no
        payment request (payments are added apart: 0, then 10)."""
        for i in range(n):
            self.populate(self.site(is_test=(i % 3 == 0)), payments=False)

    def count(self):
        client = Client()
        client.force_login(self.finance.user)
        client.get(URL)  # warm the session
        with CaptureQueriesContext(connection) as ctx:
            response = client.get(URL)
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries)

    def sizes(self):
        """{(switch, sites, payments): queries} for 3/30 sites x 0/10 payments, switch on
        and off."""
        result = {}
        self.add_sites(3)
        for on, setting in ((True, ON), (False, OFF)):
            with setting:
                result[(on, 3, 0)] = self.count()
        self.add_sites(27)
        for on, setting in ((True, ON), (False, OFF)):
            with setting:
                result[(on, 30, 0)] = self.count()
        test_site, real = self.site(is_test=True), self.site()
        for i in range(10):
            self.order_payment([test_site] if i % 2 else [real, test_site], days_ago=i + 1)
        for on, setting in ((True, ON), (False, OFF)):
            with setting:
                result[(on, 30, 10)] = self.count()
        return result

    def test_three_and_thirty_sites_zero_and_ten_payments_switch_on_and_off(self):
        result = self.sizes()
        print('\nFIN-D-B0a queries: ' + ', '.join(
            f'{"on" if on else "off"} {n} sites/{p} payments={q}'
            for (on, n, p), q in sorted(result.items())))
        on = {k: v for k, v in result.items() if k[0]}
        off = {k: v for k, v in result.items() if not k[0]}
        self.assertEqual(len(set(on.values())), 1, on)
        self.assertEqual(len(set(off.values())), 1, off)
        self.assertEqual(next(iter(on.values())), next(iter(off.values())) + 1)
        # tests_readers_follow_receipts pins the page at 13 off (login included).
        self.assertEqual(next(iter(off.values())), 13)
