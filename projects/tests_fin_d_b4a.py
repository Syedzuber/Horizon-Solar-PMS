"""
FIN-D-B4a — the RESCO page for Finance (/finance/resco/) and its Money items view
(/finance/resco/items/) (Zuber, 14-15 Dec 2026: FIN-D D6, D11, D13, D18, D19, D23, D24,
O3, O4; B4a pre-flight answers 1-7).

WHAT THIS PINS
    Access      Sites: Finance (the Head included), CEO, Admin, System Admin 200; other
                roles 403; inactive 403; anonymous to login; POST 405; never cached.
                Money items: the Head, CEO, Admin, System Admin 200; plain Finance 403.
    Scope       test, deleted and Cancelled sites and Residential sites never shown; a
                deleted tender has no row and its sites, with tender-less ones, sit in a
                last "No tender" group, so the site count equals the dashboard card's; a
                Draft-only tender reads "N Draft, none in execution", its Drafts unlisted.
    Tenders     an order sized against two tenders shows under both at its full amount;
                no total across tenders; the D18 note; Pay (the queue) / Open (?tender=); bills open (the Head
                page's unforwarded rule); goods received in the 7-day window, imported out.
    D19         a bill-backed payment marks its site; an order naming two sites marks both
                with "Named on an order with an open payment" and no amount on either; an
                order with no sites marks none; "Has money to act on" is the default chip.
    Sites       "Approved contractor bills ₹" sums approved bills only; the stage label
                is TB-1's; last goods receipt or "Not yet received"; bill links per P5.
    Tiles       equal the dashboard's RESCO card and the scoped counts; D24 / H21 wording;
                the dashboard's "Awaiting approval" reads "Nothing awaiting approval".
    Empty       no payment in scope: H21 on the tiles and the tender table; every site
                under "All"; the default chip shows its empty message.
    Items       RESCO items only; ?type=Residential cannot widen it; tab for D13 only.
    Read only   no <form method="post">.
    Queries     fixed at 3 / 30 sites and 0 / 10 payments, switch on and off, as
                Finance, Head and CEO, on both views.

Run with:
    python manage.py test projects.tests_fin_d_b4a --settings=solarpms.test_settings
"""
from decimal import Decimal
from unittest import mock

from django.db import connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from django.utils import timezone

from .models import (APPROVAL_OPEN, GOODS_RECEIPT_IMPORTED, ApprovalRequest, PaymentRequest,
                     Program, VendorOrder, VendorOrderProgram, VendorOrderSite)
from .payments import exclude_test_site_payments, payment_counts
from .site_breakdown import SiteBreakdown
from .tests_finance_dashboard import OFF, ON
from .tests_finance_head_items import ItemsFixture
from .views_finance_work import _scoped_counts

URL = '/finance/resco/'
ITEMS_URL = '/finance/resco/items/'
DASHBOARD_URL = '/finance/'
H21 = 'No payment requests in PMS yet.'
NOTHING_APPROVED = 'Nothing approved to pay'
NOTHING_AWAITING = 'Nothing awaiting approval'
D18_NOTE = "An order sized against several tenders appears under each. Don't add these up."
D = Decimal
AWAITING, APPROVED = PaymentRequest.PENDING_APPROVAL, PaymentRequest.APPROVED


class B4aFixture(ItemsFixture):

    _tenders = 0

    def tender(self, code=None, **fields):
        B4aFixture._tenders += 1
        n = B4aFixture._tenders
        return Program.objects.create(name=f'Tender {n}', program_type='OPEX',
                                      client_name='Client', status='Active',
                                      short_tender_code=code or f'T{n}', **fields)

    def rsite(self, tender, **fields):
        """A RESCO site on `tender` (None: no tender)."""
        return self.site(project_type='OPEX', program=tender, **fields)

    def order(self, sites=(), tenders=(), status=AWAITING, amount='1000', approved=None,
              po='', ptype='OPEX'):
        """One order sized against `sites` and `tenders`, with one payment on it. An
        approved or paid payment carries an approved amount (the CHECK
        payment_request_approval_has_amount): `approved`, else the amount asked."""
        if approved is None and status in (APPROVED, PaymentRequest.CONFIRMED):
            approved = amount
        order = VendorOrder.objects.create(vendor=self.vendor, project_type=ptype,
                                           total_amount=D('10000000'), created_by=self.scm,
                                           po_number=po)
        for s in sites:
            VendorOrderSite.objects.create(order=order, project=s)
        for t in tenders:
            VendorOrderProgram.objects.create(order=order, program=t)
        PaymentRequest.objects.create(
            vendor_order=order, vendor=self.vendor, project=sites[0] if sites else None,
            amount=D(amount), approved_amount=D(approved) if approved else None,
            requested_by=self.scm.user, status=status,
            decision_reason='Duplicate' if status == PaymentRequest.REJECTED else '')
        return order

    def bill_payment(self, bill, amount, status=AWAITING, approved=None):
        # The CHECK payment_request_approval_has_amount: an approved or paid payment
        # carries its approved amount.
        if approved is None and status in (APPROVED, PaymentRequest.CONFIRMED):
            approved = amount
        return super().bill_payment(bill, amount, status=status, approved=approved)

    def open_bill(self, site, amount='100'):
        """A contractor bill still open for approval (not approved)."""
        bill = self.bill(site, amount)
        ApprovalRequest.objects.filter(pk=bill.request_id).update(status=APPROVAL_OPEN,
                                                                  closed_at=None)
        return bill

    def get(self, profile=None, query='', url=URL):
        return self.client_for(profile or self.finance).get(url + query)

    def ctx(self, profile=None, query=''):
        response = self.get(profile, query)
        self.assertEqual(response.status_code, 200)
        return response.context

    def html(self, profile=None, query=''):
        return self.get(profile, query).content.decode()

    def rows(self, profile=None, query=''):
        return {r.project.project_id: r
                for g in self.ctx(profile, query)['groups'] for r in g['rows']}

    def tenders(self, profile=None, query=''):
        return {t.program.pk: t for t in self.ctx(profile, query)['tenders']}

    def tiles(self, profile=None):
        return {t['key']: t for t in self.ctx(profile)['tiles']}

    def site_markup(self, html, project_id):
        """One site row's markup: from its data-site to the next row (or the page end)."""
        return html.split(f'data-site="{project_id}"', 1)[1].split('data-site=', 1)[0]


# ---------------------------------------------------------------------------
# Access (O3, D13)
# ---------------------------------------------------------------------------

class AccessTests(B4aFixture):

    def test_the_urls(self):
        self.assertEqual(resolve(URL).url_name, 'finance_resco')
        self.assertEqual(resolve(ITEMS_URL).url_name, 'finance_resco_items')

    def test_finance_head_ceo_admin_and_system_admin_open_the_sites_view(self):
        for profile in (self.finance, self.head, self.ceo, self.admin, self.sysadmin):
            with self.subTest(role=profile.role, user=profile.user.username):
                self.assertEqual(self.get(profile).status_code, 200)

    def test_every_other_role_is_refused(self):
        for profile in (self.pm, self.scm, self.bd, self.coord, self.se, self.designer):
            with self.subTest(role=profile.role):
                self.assertEqual(self.get(profile).status_code, 403)
                self.assertEqual(self.get(profile, url=ITEMS_URL).status_code, 403)

    def test_an_inactive_finance_profile_is_refused(self):
        self.finance.is_active = False
        self.finance.save()
        self.assertEqual(self.get(self.finance).status_code, 403)

    def test_anonymous_goes_to_login(self):
        for url in (URL, ITEMS_URL):
            response = Client().get(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn('/login/', response['Location'])

    def test_get_only_and_never_cached(self):
        self.assertEqual(self.client_for(self.finance).post(URL).status_code, 405)
        self.assertEqual(self.client_for(self.head).post(ITEMS_URL).status_code, 405)
        self.assertIn('no-cache', self.get(self.finance)['Cache-Control'])
        self.assertIn('no-cache', self.get(self.head, url=ITEMS_URL)['Cache-Control'])

    def test_money_items_for_the_d13_audience_only(self):
        for profile in (self.head, self.ceo, self.admin, self.sysadmin):
            with self.subTest(role=profile.role, user=profile.user.username):
                self.assertEqual(self.get(profile, url=ITEMS_URL).status_code, 200)
        for query in ('', '?type=Residential', '?type=OPEX', '?check=no_amount'):
            with self.subTest(query=query):
                self.assertEqual(self.get(self.finance, query, url=ITEMS_URL).status_code, 403)

    def test_tabs_only_for_the_d13_audience(self):
        self.assertEqual(self.ctx(self.finance)['tabs'], [])
        self.assertNotIn('data-tab=', self.html(self.finance))
        for profile in (self.head, self.ceo):
            with self.subTest(role=profile.role, user=profile.user.username):
                self.assertIn(f'href="{ITEMS_URL}"', self.html(profile))

    def test_read_only_no_post_form(self):
        self.rsite(self.tender())
        for url, profile in ((URL, self.finance), (URL, self.head), (ITEMS_URL, self.head)):
            with self.subTest(url=url):
                # The page's own markup only (its wrapper to its closing script):
                # base.html draws the logout form before it and a task modal form after
                # it on every page.
                html = self.get(profile, url=url).content.decode().lower()
                page = html.split('id="finance-resco', 1)[1].split('// draw the lucide', 1)[0]
                self.assertNotIn('method="post"', page)
                self.assertNotIn("method='post'", page)


# ---------------------------------------------------------------------------
# Scope (D11, D23)
# ---------------------------------------------------------------------------

class ScopeTests(B4aFixture):

    def test_test_deleted_cancelled_and_residential_sites_never_listed(self):
        t = self.tender()
        live = self.rsite(t)
        hidden = [self.rsite(t, is_test=True), self.rsite(t, is_deleted=True),
                  self.rsite(t, status='Cancelled'), self.site()]
        rows = self.rows(query='?chip=all')
        self.assertEqual(set(rows), {live.project_id})
        html = self.html(query='?chip=all')
        for s in hidden:
            self.assertNotIn(f'data-site="{s.project_id}"', html)

    def test_a_deleted_tender_has_no_row_and_its_sites_go_under_no_tender(self):
        # Zuber, 15 Dec: listed in a last "No tender" group, not left out.
        live = self.tender(code='AAA')
        gone = self.tender(code='ZZZ', is_deleted=True, deleted_at=timezone.now())
        on_live, on_gone, no_tender = self.rsite(live), self.rsite(gone), self.rsite(None)
        self.assertEqual(set(self.tenders()), {live.pk})
        groups = self.ctx(query='?chip=all')['groups']
        self.assertEqual([g['tender'] for g in groups], ['AAA', 'No tender'])
        self.assertEqual({r.project.project_id for r in groups[-1]['rows']},
                         {on_gone.project_id, no_tender.project_id})
        self.assertEqual([r.project.project_id for r in groups[0]['rows']],
                         [on_live.project_id])

    def test_site_count_equals_the_dashboard_card(self):
        live, gone = self.tender(), self.tender(is_deleted=True, deleted_at=timezone.now())
        self.rsite(live)
        self.rsite(gone)
        self.rsite(None)
        self.rsite(live, status='Draft')
        card = self.client_for(self.finance).get(DASHBOARD_URL).context['type_cards'][1]
        ctx = self.ctx()
        self.assertEqual(ctx['sites_in_execution'], card['big'])
        self.assertEqual(ctx['sites_in_execution'], 3)
        self.assertEqual(f'across {ctx["live_tenders"]} tender', card['aside'])

    def test_a_draft_only_tender(self):
        live, drafts = self.tender(), self.tender(code='JKD')
        self.rsite(live)
        d = [self.rsite(drafts, status='Draft') for _ in range(3)]
        row = self.tenders()[drafts.pk]
        self.assertTrue(row.draft_only)
        self.assertIn('3 Draft, none in execution', self.html())
        self.assertFalse(set(s.project_id for s in d) & set(self.rows(query='?chip=all')))
        # The header counts sites in execution and the tenders holding them.
        ctx = self.ctx()
        self.assertEqual((ctx['sites_in_execution'], ctx['live_tenders']), (1, 1))

    def test_header_line(self):
        t = self.tender()
        self.rsite(t)
        self.rsite(t)
        self.assertIn('2 sites in execution across 1 tender · money out only (vendor orders, '
                      'contractor bills). Client billing for tenders is not in PMS yet.',
                      self.html())


# ---------------------------------------------------------------------------
# Tender table (D6, D18)
# ---------------------------------------------------------------------------

class TenderTableTests(B4aFixture):

    def setUp(self):
        super().setUp()
        self.t1, self.t2 = self.tender(code='MPV'), self.tender(code='IPG')
        self.s1, self.s2 = self.rsite(self.t1), self.rsite(self.t2)

    def test_an_order_on_two_tenders_shows_under_both_at_its_full_amount(self):
        self.order([self.s1, self.s2], [self.t1, self.t2], status=APPROVED, amount='5000',
                   approved='5000')
        rows = self.tenders()
        for t in (self.t1, self.t2):
            with self.subTest(tender=t.short_tender_code):
                self.assertEqual((rows[t.pk].orders.to_pay, rows[t.pk].orders.to_pay_sum),
                                 (1, D('5000')))
                self.assertEqual(rows[t.pk].orders_text, 'To pay 1 · ₹5,000')

    def test_no_total_across_tenders_and_the_d18_note(self):
        self.order([self.s1, self.s2], [self.t1, self.t2], amount='5000')
        html = self.html()
        tenders = html.split('id="tenders"', 1)[1].split('id="sites"', 1)[0]
        self.assertNotIn('Total', tenders)
        self.assertNotIn('₹10,000', tenders)
        self.assertIn(D18_NOTE.replace("'", '&#x27;'), tenders)

    def test_an_order_with_no_tender_shows_in_no_row_but_in_the_tiles(self):
        self.order([self.s1], [], status=APPROVED, amount='300')
        rows = self.tenders()
        self.assertEqual(rows[self.t1.pk].orders.to_pay, 0)
        self.assertEqual(self.tiles()['to_pay']['value'], 1)

    def test_pay_when_anything_is_to_pay_else_open(self):
        self.order([self.s1], [self.t1], status=APPROVED, amount='10')
        self.order([self.s2], [self.t2], status=AWAITING, amount='10')
        rows = self.tenders()
        queue = reverse('payment_queue')
        self.assertEqual((rows[self.t1.pk].button, rows[self.t1.pk].href),
                         ('Pay', f'{queue}?tab=OPEX&status=approved'))
        # Zuber, 15 Dec: "Open" shows this tender's sites on this page, every chip.
        self.assertEqual((rows[self.t2.pk].button, rows[self.t2.pk].href),
                         ('Open', f'{URL}?chip=all&tender={self.t2.pk}#sites'))

    def test_open_shows_only_that_tenders_sites(self):
        other = self.rsite(self.t1)
        href = self.tenders()[self.t2.pk].href.split('#')[0]
        response = self.client_for(self.finance).get(href)
        rows = {r.project.project_id for g in response.context['groups'] for r in g['rows']}
        self.assertEqual(rows, {self.s2.project_id})
        self.assertNotIn(other.project_id, rows)
        self.assertEqual({c['key']: c['count'] for c in response.context['chips']},
                         {'money': 0, 'all': 1})
        html = response.content.decode()
        self.assertIn('Tender IPG only', html)
        self.assertIn(f'name="tender" value="{self.t2.pk}"', html)
        self.assertIn(f'href="{URL}?chip=all" data-clear-tender', html)

    def test_a_bad_tender_parameter_is_ignored(self):
        for value in ('abc', '-3', '0', '999999'):
            with self.subTest(value=value):
                ctx = self.ctx(query=f'?chip=all&tender={value}')
                self.assertIsNone(ctx['params']['tender'])
                self.assertEqual(ctx['count'], 2)

    def test_an_approved_bill_payment_also_makes_pay(self):
        bill = self.bill(self.s2, '800')
        self.bill_payment(bill, '800', status=APPROVED)
        self.assertEqual(self.tenders()[self.t2.pk].button, 'Pay')

    def test_bills_open_is_the_head_pages_unforwarded_rule(self):
        self.bill(self.s1, '900')                         # approved, nothing forwarded
        half = self.bill(self.s1, '400')
        self.bill_payment(half, '100')                    # 300 left
        done = self.bill(self.s2, '50')
        self.bill_payment(done, '50')                     # fully forwarded: out
        self.open_bill(self.s2, '70')                     # not approved: out
        rows = self.tenders()
        self.assertEqual(rows[self.t1.pk].bills_open, (2, D('1200')))
        self.assertEqual(rows[self.t2.pk].bills_text, 'None')
        self.assertEqual(self.tiles()['bills']['value'], 2)

    def test_goods_received_in_the_window_imported_out(self):
        self.receipt(self.s1, days_ago=1)
        self.receipt(self.s1, days_ago=10)                # outside 7 days
        self.receipt(self.s2, days_ago=2, kind=GOODS_RECEIPT_IMPORTED)
        rows = self.tenders()
        self.assertEqual((rows[self.t1.pk].goods, rows[self.t2.pk].goods), (1, 0))
        self.assertEqual(self.tiles()['goods']['value'], 1)


# ---------------------------------------------------------------------------
# Sites and D19
# ---------------------------------------------------------------------------

class SiteTests(B4aFixture):

    def setUp(self):
        super().setUp()
        self.t = self.tender(code='MPV')
        self.s1, self.s2, self.s3 = self.rsite(self.t), self.rsite(self.t), self.rsite(self.t)

    def test_a_bill_payment_marks_its_site(self):
        bill = self.bill(self.s1, '500')
        self.bill_payment(bill, '500')
        rows = self.rows()
        self.assertEqual(set(rows), {self.s1.project_id})
        self.assertEqual(rows[self.s1.project_id].state_label, 'Bill awaiting approval')
        self.bill_payment(self.bill(self.s1, '200'), '200', status=APPROVED)
        self.assertEqual(self.rows()[self.s1.project_id].state_label, 'Bill payment to pay')

    def test_an_order_naming_two_sites_marks_both_with_no_amount(self):
        self.order([self.s1, self.s2], [self.t], amount='777777', po='PO-SHARED')
        rows = self.rows()
        self.assertEqual(set(rows), {self.s1.project_id, self.s2.project_id})
        html = self.html()
        for s in (self.s1, self.s2):
            with self.subTest(site=s.project_id):
                self.assertEqual(rows[s.project_id].state_label,
                                 'Named on an order with an open payment')
                markup = self.site_markup(html, s.project_id)
                self.assertIn('PO PO-SHARED', markup)
                self.assertIn('Awaiting approval', markup)
                self.assertNotIn('7,77,777', markup)
                self.assertNotIn('777777', markup)
                # No amount key on an order line at all.
                self.assertNotIn('amount', rows[s.project_id].orders[0])

    def test_an_order_with_no_sites_marks_none(self):
        self.order([], [self.t], amount='100')
        self.assertEqual(self.rows(), {})
        self.assertEqual(self.ctx()['chips'][0]['count'], 0)

    def test_a_closed_order_shows_no_open_payment(self):
        self.order([self.s3], [self.t], status=PaymentRequest.CONFIRMED, amount='10',
                   approved='10')
        row = self.rows(query='?chip=all')[self.s3.project_id]
        self.assertEqual(row.state, 'nothing')
        self.assertEqual(row.orders[0]['status'], 'No open payment')

    def test_chips(self):
        self.bill_payment(self.bill(self.s1, '5'), '5')
        chips = {c['key']: c['count'] for c in self.ctx()['chips']}
        self.assertEqual(chips, {'money': 1, 'all': 3})
        self.assertEqual(len(self.rows(query='?chip=all')), 3)

    def test_approved_contractor_bills_sum_approved_only(self):
        self.bill(self.s1, '1000')
        self.bill(self.s1, '250')
        self.open_bill(self.s1, '9999')
        row = self.rows(query='?chip=all')[self.s1.project_id]
        self.assertEqual(row.approved_bills, D('1250'))
        html = self.html(query='?chip=all')
        self.assertIn('Approved contractor bills ₹', self.site_markup(html, self.s1.project_id))
        # Zuber, 15 Dec: no approved bill reads "Approved contractor bills: none".
        self.assertIn('Approved contractor bills: none',
                      self.site_markup(html, self.s2.project_id))
        self.assertNotIn('₹ None', html)

    def test_last_goods_receipt(self):
        older = self.receipt(self.s1, days_ago=20)
        newer = self.receipt(self.s1, days_ago=3)
        self.receipt(self.s1, days_ago=1, kind=GOODS_RECEIPT_IMPORTED)
        rows = self.rows(query='?chip=all')
        self.assertTrue(rows[self.s1.project_id].grn_text.startswith(f'{newer.number} · '))
        self.assertNotEqual(older.number, newer.number)
        self.assertEqual(rows[self.s2.project_id].grn_text, 'Not yet received')

    def test_stage_is_tb1s(self):
        self.assertEqual(self.rows(query='?chip=all')[self.s1.project_id].stage,
                         'In execution')
        stub = SiteBreakdown(in_execution_ids=(self.s1.pk, self.s2.pk, self.s3.pk),
                             mobilized_ids=(self.s1.pk, self.s2.pk), active_ids=(self.s1.pk,),
                             active_today_ids=())
        with mock.patch('projects.views_finance_resco.site_breakdown', return_value=stub):
            rows = self.rows(query='?chip=all')
        self.assertEqual([rows[s.project_id].stage for s in (self.s1, self.s2, self.s3)],
                         ['Work started', 'Mobilized', 'In execution'])

    def test_search_by_tender_vendor_po(self):
        self.order([self.s2], [self.t], amount='5', po='PO-4411')
        for q in ('PO-4411', 'surya', ):
            with self.subTest(q=q):
                self.assertEqual(set(self.rows(query=f'?chip=all&q={q}')),
                                 {self.s2.project_id})
        self.assertEqual(len(self.rows(query='?chip=all&q=mpv')), 3)

    def test_bill_links_per_p5(self):
        unforwarded = self.bill(self.s1, '40')
        forwarded = self.bill(self.s1, '60')
        self.bill_payment(forwarded, '60', status=PaymentRequest.CONFIRMED, approved='60')
        link_u = reverse('approval_detail', args=[unforwarded.request_id])
        link_f = reverse('approval_detail', args=[forwarded.request_id])
        finance = self.site_markup(self.html(self.finance, '?chip=all'), self.s1.project_id)
        self.assertNotIn(link_u, finance)
        self.assertIn(f'Bill {unforwarded.bill_number}', finance)
        self.assertIn(link_f, finance)
        ceo = self.site_markup(self.html(self.ceo, '?chip=all'), self.s1.project_id)
        self.assertIn(link_u, ceo)
        self.assertIn(link_f, ceo)
        # Every link drawn opens for the viewer it is drawn for.
        self.assertEqual(self.client_for(self.finance).get(link_f).status_code, 200)

    def test_order_links_open_for_every_viewer(self):
        order = self.order([self.s1], [self.t], amount='5')
        href = reverse('vendor_order_detail', args=[order.pk])
        for profile in (self.finance, self.ceo, self.admin, self.sysadmin):
            with self.subTest(role=profile.role):
                self.assertIn(href, self.html(profile))
                self.assertEqual(self.client_for(profile).get(href).status_code, 200)


# ---------------------------------------------------------------------------
# Tiles and wording (D24, H21)
# ---------------------------------------------------------------------------

class TileTests(B4aFixture):

    def test_tiles_equal_the_dashboard_and_the_scoped_counts(self):
        t = self.tender()
        s = self.rsite(t)
        self.order([s], [t], status=APPROVED, amount='1000', approved='800')
        self.order([s], [t], status=AWAITING, amount='400')
        self.bill_payment(self.bill(s, '300'), '300')
        self.order([self.rsite(t, is_test=True)], [t], status=APPROVED, amount='9')
        self.order([self.site()], status=APPROVED, amount='5', ptype='Residential')
        tiles = self.tiles()
        page = {'Approved, to pay': f'{tiles["to_pay"]["value"]} · {tiles["to_pay"]["detail"]}',
                'Awaiting approval': f'{tiles["awaiting"]["value"]} · '
                                     f'{tiles["awaiting"]["detail"]}'}
        dashboard = dict(self.client_for(self.finance).get(DASHBOARD_URL)
                         .context['type_cards'][1]['figures'])
        self.assertEqual(page, dashboard)
        self.assertEqual(page, {'Approved, to pay': '1 · ₹800',
                                'Awaiting approval': '2 · ₹700'})
        counts, _ = _scoped_counts('OPEX')
        self.assertEqual((counts[APPROVED].count, counts[AWAITING].count), (1, 2))
        # The queue's own counter, less the test-site rows it still counts (D23).
        queue = payment_counts(['OPEX'])
        real = exclude_test_site_payments(PaymentRequest.objects.filter(
            vendor_order__project_type='OPEX') | PaymentRequest.objects.filter(
            contractor_bill__project__project_type='OPEX'))
        self.assertEqual(queue[APPROVED].count - 1, counts[APPROVED].count)
        self.assertEqual(real.filter(status=APPROVED).count(), counts[APPROVED].count)

    def test_nothing_approved_and_nothing_awaiting(self):
        self.rsite(self.tender())
        self.order([self.site()], status=APPROVED, amount='5', ptype='Residential')
        tiles = self.tiles()
        self.assertEqual(tiles['to_pay']['detail'], NOTHING_APPROVED)
        self.assertEqual(tiles['awaiting']['detail'], NOTHING_AWAITING)
        self.assertEqual(tiles['to_pay']['value'], '')
        figures = dict(self.client_for(self.finance).get(DASHBOARD_URL)
                       .context['type_cards'][1]['figures'])
        self.assertEqual(figures['Awaiting approval'], NOTHING_AWAITING)
        self.assertNotIn('0 · ₹0', self.html())

    def test_empty_state_is_h21_everywhere(self):
        t = self.tender()
        sites = [self.rsite(t) for _ in range(3)]
        tiles = self.tiles()
        self.assertEqual((tiles['to_pay']['detail'], tiles['awaiting']['detail']), (H21, H21))
        html = self.html()
        tenders = html.split('id="tenders"', 1)[1].split('id="sites"', 1)[0]
        self.assertIn(H21, tenders)
        self.assertNotIn('None open', tenders)
        # Every site under "All"; the default chip shows its empty message.
        self.assertEqual(len(self.rows(query='?chip=all')), len(sites))
        self.assertEqual(self.rows(), {})
        self.assertIn('No RESCO site has money to act on.', html)

    def test_dashboard_card_opens_this_page_and_the_link_is_listed(self):
        card = self.client_for(self.finance).get(DASHBOARD_URL).context['type_cards'][1]
        self.assertEqual((card['button'], card['href']), ('Open RESCO', URL))


# ---------------------------------------------------------------------------
# Money items (D13)
# ---------------------------------------------------------------------------

class MoneyItemsTests(B4aFixture):

    def keys(self, query=''):
        client, found, page = self.client_for(self.head), [], 1
        sep = '&' if '?' in query else '?'
        while True:
            response = client.get(ITEMS_URL + query + (f'{sep}page={page}' if page > 1 else ''))
            self.assertEqual(response.status_code, 200)
            items = response.context['items']
            found += [i.key for i in items['items']]
            if page >= items['pages']:
                return set(found)
            page += 1

    def test_resco_items_only_and_type_cannot_widen(self):
        res, opex, capex = self.site(), self.rsite(self.tender()), self.site(project_type='CAPEX')
        self.milestone(res, 'M1', amount=D('25000'))
        self.pay(sites=[res], ptype='Residential')
        self.bill(res, '5000')
        opex_pay = self.pay(sites=[opex], ptype='OPEX')
        opex_bill = self.bill(opex, '6000')
        self.pay(sites=[capex], ptype='CAPEX')
        expected = {f'payment-{opex_pay.pk}', f'bill-{opex_bill.pk}'}
        for query in ('', '?type=Residential', '?type=CAPEX', '?type='):
            with self.subTest(query=query):
                self.assertEqual(self.keys(query), expected)

    def test_no_type_control_and_the_tab_is_pressed(self):
        html = self.get(self.head, url=ITEMS_URL).content.decode()
        self.assertNotIn('name="type"', html)
        self.assertIn('data-tab="items"', html)


# ---------------------------------------------------------------------------
# Queries: fixed whatever the data
# ---------------------------------------------------------------------------

class QueryCountTests(B4aFixture):

    def build(self, n_sites, n_payments):
        t1, t2 = self.tender(), self.tender()
        sites = [self.rsite(t1 if i % 2 else t2) for i in range(n_sites)]
        self.rsite(t2, status='Draft')
        for i in range(n_payments):
            if i % 2:
                self.order(sites[:2], [t1, t2], status=APPROVED if i % 3 else AWAITING,
                           amount='10', approved='10')
            else:
                bill = self.bill(sites[i % n_sites], '50')
                self.bill_payment(bill, '10', status=APPROVED if i % 4 else AWAITING)
        for s in sites[:3]:
            self.receipt(s, days_ago=1)

    def count(self, profile, url):
        client = self.client_for(profile)
        with CaptureQueriesContext(connection) as ctx:
            response = client.get(url)
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries)

    def test_fixed_across_sizes(self):
        results = {}
        for switch_name, switch in (('off', OFF), ('on', ON)):
            for n_sites, n_payments in ((3, 0), (30, 0), (30, 10)):
                with self.subTest(switch=switch_name, sites=n_sites, payments=n_payments):
                    # Each size is built and measured inside a savepoint, then undone.
                    sp = transaction.savepoint()
                    self.build(n_sites, n_payments)
                    with switch:
                        for name, profile, url in (
                                ('finance', self.finance, URL), ('head', self.head, URL),
                                ('ceo', self.ceo, URL), ('head items', self.head, ITEMS_URL),
                                ('ceo items', self.ceo, ITEMS_URL)):
                            results.setdefault((name, switch_name), []).append(
                                self.count(profile, url))
                    transaction.savepoint_rollback(sp)
        print('\nFIN-D-B4a queries: ' + ', '.join(
            f'{name} {sw}={counts}' for (name, sw), counts in sorted(results.items())))
        for key, counts in results.items():
            with self.subTest(view=key):
                self.assertEqual(len(set(counts)), 1, f'{key}: {counts}')
        # The pinned totals, session and user reads included, measured 15 Dec 2026.
        # Money items equal B3c's pins for the Residential list exactly.
        pinned = {('finance', 'off'): 15, ('finance', 'on'): 15, ('head', 'off'): 15,
                  ('head', 'on'): 15, ('ceo', 'off'): 13, ('ceo', 'on'): 13,
                  ('head items', 'off'): 13, ('head items', 'on'): 14,
                  ('ceo items', 'off'): 11, ('ceo items', 'on'): 12}
        self.assertEqual({key: counts[0] for key, counts in results.items()}, pinned)
