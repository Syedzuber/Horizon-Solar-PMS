"""
FIN-D-B3a — the Residential page for Finance (/finance/residential/), the second return
marker value (finance_residential) and the dashboard's Residential card (Zuber, 15 Dec
2026: FIN-D D5, D10-D12, D15, D16, O3; pre-flight answers 1-13).

WHAT THIS PINS
    Access      Finance, the Finance Head, CEO, Admin and System Admin 200; PM, Coordinator,
                SCM, BD, Site Engineer and Design 403; an inactive profile 403; an inactive
                login and an anonymous user go to the login page; POST 405.
    Scope       test and deleted sites never listed; Draft under "All" only with its pill;
                Cancelled only with an Invoiced milestone or a receipt waiting for Finance,
                with its pill.
    Chips       each chip's rule; Needs Finance is the default; chip, search and page ride
                in every link (chips, tiles, paging, and the return marker of each button).
    Figures     the tiles equal the Finance dashboard's / Finance work's same figures and
                the header equals the dashboard's live-site count; the received totals add
                up to the Finance Head page's all-time money in (switch on and off).
    Rows        status pill precedence; contract value only where the helper admits;
                "amount not set" text and no button.
    Buttons     each opens the right URL (and that URL opens for the viewer); CEO, Admin
                and System Admin get no action button and no receipt link.
    Return      every P5 save path returns here with the same chip, search and page
                (receipt_record's save is pinned in tests_fin_d_b3b); a refusal keeps the
                marker; the receipt page's
                back link follows the marker; a tampered marker or a role the page refuses
                is ignored; Finance work's own marker still works.
    P4          the three public names in finance_head_items return what the private
                functions return (the Head page's capture diff is in the report).
    Read only   no <form> posting from this page's own markup.
    Queries     the same number at 3 and 30 sites and 0 and 10 receipts, switch on and
                off, for Finance and the CEO.

Run with:
    python manage.py test projects.tests_fin_d_b3a --settings=solarpms.test_settings
"""
from datetime import timedelta
from decimal import Decimal
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlparse

from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from django.utils import timezone

from . import finance_head_items as fhi
from .finance_head import finance_head_summary
from .models import PaymentMilestone, PaymentReceipt, Project
from .receipts import confirm_receipt, record_receipt
from .site_bd import display_name, sites_without_bd
from .tests_finance_dashboard import OFF, ON, DashboardFixture
from .tests_finance_return import FinanceReturnBase
from .tests_finance_work import HANDOVER, PO_BC
from .views_finance_work import rupees

URL = '/finance/residential/'
FINANCE_WORK = '/finance/work/'
PENDING, INVOICED, RECEIVED = (PaymentMilestone.PENDING, PaymentMilestone.INVOICED,
                               PaymentMilestone.RECEIVED)
AMOUNT = Decimal('25000')


def _rq(href):
    """The `rq` value of a link's return marker."""
    return parse_qs(urlparse(href).query)['rq'][0]


class B3aFixture(DashboardFixture):

    def get(self, profile=None, query=''):
        response = self.client_for(profile or self.finance).get(URL + query)
        self.assertEqual(response.status_code, 200)
        return response

    def rows(self, profile=None, query='?chip=all'):
        return {r.project.project_id: r for r in self.get(profile, query).context['rows']}

    def row(self, site, profile=None, query='?chip=all'):
        return self.rows(profile, query)[site.project_id]

    def tiles(self, profile=None, query=''):
        return {t['key']: t for t in self.get(profile, query).context['tiles']}

    def card(self, site, name, profile=None):
        return self.row(site, profile).cards[('M1', 'M2', 'M3').index(name)]

    # -- milestone builders -------------------------------------------------

    def m1_due(self, site, amount=AMOUNT):
        return self.milestone(site, 'M1', amount=amount)

    def m2_due(self, site, amount=AMOUNT):
        self.trigger(site, PO_BC)
        return self.milestone(site, 'M2', amount=amount)

    def m3_not_due(self, site, amount=AMOUNT):
        self.trigger(site, HANDOVER, status='Not Started')
        return self.milestone(site, 'M3', amount=amount)

    def invoiced(self, site, name='M3', invoice_amount=Decimal('40000'), **fields):
        return self.milestone(site, name, status=INVOICED, invoice_number=f'INV-{site.pk}',
                              invoice_amount=invoice_amount,
                              invoice_date=self.today - timedelta(days=4), **fields)

    def received(self, site, name, amount=AMOUNT, **fields):
        fields.setdefault('received_date', self.today)
        return self.milestone(site, name, status=RECEIVED, amount=amount,
                              amount_received=amount, **fields)

    def all_received(self, site):
        for name in ('M1', 'M2', 'M3'):
            self.received(site, name)


# ---------------------------------------------------------------------------
# Access (O3)
# ---------------------------------------------------------------------------

class AccessTests(B3aFixture):

    def test_the_url(self):
        self.assertEqual(resolve(URL).url_name, 'finance_residential')
        self.assertEqual(reverse('finance_residential'), URL)

    def test_finance_the_head_ceo_admin_and_system_admin_open_it(self):
        for profile in (self.finance, self.head, self.ceo, self.admin, self.sysadmin):
            with self.subTest(role=profile.role, user=profile.user.username):
                self.assertEqual(self.client_for(profile).get(URL).status_code, 200)

    def test_every_other_role_is_refused(self):
        for profile in (self.pm, self.coord, self.scm, self.bd, self.se, self.designer):
            with self.subTest(role=profile.role):
                self.assertEqual(self.client_for(profile).get(URL).status_code, 403)

    def test_an_inactive_profile_is_refused(self):
        self.finance.is_active = False
        self.finance.save()
        self.assertEqual(self.client_for(self.finance).get(URL).status_code, 403)

    def test_an_inactive_login_goes_to_the_login_page(self):
        client = self.client_for(self.finance)
        self.finance.user.is_active = False
        self.finance.user.save()
        response = client.get(URL)
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response['Location'])

    def test_anonymous_goes_to_the_login_page_and_post_is_refused(self):
        response = Client().get(URL)
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response['Location'])
        self.assertEqual(self.client_for(self.finance).post(URL).status_code, 405)


# ---------------------------------------------------------------------------
# Scope (P2, answers 5 and 6)
# ---------------------------------------------------------------------------

class ScopeTests(B3aFixture):

    def test_test_and_deleted_sites_are_never_listed(self):
        for fields in ({'is_test': True}, {'is_deleted': True}):
            site = self.site(**fields)
            self.m1_due(site)
            self.invoiced(site)
            with self.subTest(**fields):
                self.assertNotIn(site.project_id, self.rows())

    def test_draft_is_listed_under_all_only_with_its_pill(self):
        draft = self.site(status='Draft', activated_at=None)
        self.m1_due(draft, amount=None)          # H26: neither due nor not due
        row = self.row(draft)
        self.assertEqual(row.site_pill, 'Draft')
        self.assertEqual(row.chips, {'all'})
        self.assertIn('data-site-pill>Draft<', self.get(query='?chip=all').content.decode())
        for chip in ('needs', 'awaiting', 'no_amount', 'paid'):
            with self.subTest(chip=chip):
                self.assertNotIn(draft.project_id, self.rows(query=f'?chip={chip}'))

    def test_cancelled_is_listed_only_while_money_is_owed(self):
        quiet = self.site(status='Cancelled')
        self.m1_due(quiet)                       # Pending on Cancelled: not owed (H26)
        refund = self.site(status='Cancelled')
        self.received(refund, 'M2')              # CX-B2: money received stays, to return
        owing = self.site(status='Cancelled')
        self.invoiced(owing)
        rows = self.rows()
        self.assertNotIn(quiet.project_id, rows)
        self.assertEqual(rows[refund.project_id].site_pill,
                         'Cancelled · money to return ₹25,000')
        self.assertEqual(rows[owing.project_id].site_pill, 'Cancelled')
        self.assertIn('awaiting', rows[owing.project_id].chips)

    @ON
    def test_cancelled_with_a_receipt_waiting_is_listed(self):
        site = self.site(status='Cancelled')
        self.client_receipt(self.m1_due(site))
        row = self.row(site)
        self.assertEqual(row.site_pill, 'Cancelled')
        self.assertIn('needs', row.chips)


# ---------------------------------------------------------------------------
# Chips (answer 7)
# ---------------------------------------------------------------------------

class ChipTests(B3aFixture):

    def setUp(self):
        super().setUp()
        self.bd_site = lambda **f: self.site(bd=self.bd, **f)

    def test_needs_finance_is_the_default_chip(self):
        site = self.bd_site()
        self.m1_due(site)
        response = self.get()
        self.assertEqual(response.context['params']['chip'], 'needs')
        self.assertEqual([c['key'] for c in response.context['chips'] if c['active']],
                         ['needs'])
        self.assertIn(site.project_id, self.rows(query=''))

    def test_needs_finance(self):
        m1, m2, inv, done = (self.bd_site() for _ in range(4))
        self.m1_due(m1)
        self.m2_due(m2)
        self.invoiced(inv)
        self.all_received(done)
        rows = self.rows(query='?chip=needs')
        self.assertIn(m1.project_id, rows)
        self.assertIn(m2.project_id, rows)
        self.assertNotIn(inv.project_id, rows)
        self.assertNotIn(done.project_id, rows)

    @ON
    def test_needs_finance_includes_a_receipt_waiting(self):
        site = self.bd_site()
        self.received(site, 'M1')
        self.client_receipt(self.m3_not_due(site))
        self.assertIn(site.project_id, self.rows(query='?chip=needs'))

    def test_awaiting_client_and_needs_finance_overlap(self):
        site = self.bd_site()
        self.m1_due(site)
        self.invoiced(site)
        self.assertEqual(self.row(site).chips, {'all', 'needs', 'awaiting'})

    def test_no_amount_or_bd(self):
        no_amount_open = self.bd_site()
        self.m3_not_due(no_amount_open, amount=None)   # open, not due, no amount
        no_bd = self.site()                             # M1 due with an amount, no BD
        self.m1_due(no_bd)
        stale_bd = self.site(bd=self.pm)                # a "BD" who is not an active BD
        self.m1_due(stale_bd)
        fine = self.bd_site()
        self.m1_due(fine)
        closed = self.site()                            # nothing open: received, no amount
        self.received(closed, 'M1', amount=None)
        invoice_set = self.bd_site()                    # invoice amount, no agreed amount
        self.invoiced(invoice_set, amount=None)
        no_amount_invoice = self.bd_site()
        self.invoiced(no_amount_invoice, invoice_amount=None, amount=None)
        rows = self.rows(query='?chip=no_amount')
        for site in (no_amount_open, no_bd, stale_bd, no_amount_invoice):
            with self.subTest(site=site.customer_name):
                self.assertIn(site.project_id, rows)
        for site in (fine, closed, invoice_set):
            with self.subTest(site=site.customer_name):
                self.assertNotIn(site.project_id, rows)
        # "No BD" is the No BD set list's own rule.
        listed = set(sites_without_bd().values_list('project_id', flat=True))
        self.assertIn(no_bd.project_id, listed)
        self.assertIn(stale_bd.project_id, listed)
        self.assertNotIn(fine.project_id, listed)

    def test_fully_paid(self):
        paid, two = self.bd_site(), self.bd_site()
        self.all_received(paid)
        self.received(two, 'M1')
        self.received(two, 'M2')
        rows = self.rows(query='?chip=paid')
        self.assertIn(paid.project_id, rows)
        self.assertNotIn(two.project_id, rows)

    def test_a_bad_chip_is_the_default_and_a_page_past_the_end_is_the_last(self):
        self.m1_due(self.bd_site())
        response = self.get(query='?chip=bogus&page=99')
        self.assertEqual(response.context['params'], {'chip': 'needs', 'q': '', 'page': 1})
        self.assertEqual(self.get(query='?page=abc').context['page'], 1)

    def test_search_by_code_customer_city_and_bd(self):
        site = self.site(bd=self.bd)
        Project.objects.filter(pk=site.pk).update(site_code='JHN-07', city='Jhansi',
                                                  customer_name='Asha Verma')
        other = self.site()
        for q in ('jhn-07', 'asha', 'JHANSI', display_name(self.bd)[:4]):
            with self.subTest(q=q):
                rows = self.rows(query=f'?chip=all&q={q}')
                self.assertIn(site.project_id, rows)
                self.assertNotIn(other.project_id, rows)

    def test_chip_search_and_page_ride_in_every_link(self):
        for _ in range(51):
            self.site()
        response = self.get(query='?chip=all&q=fw&page=2')
        ctx = response.context
        self.assertEqual((ctx['page'], ctx['pages']), (2, 2))
        self.assertEqual(ctx['prev_href'], f'{URL}?chip=all&q=fw')
        for chip in ctx['chips']:
            with self.subTest(chip=chip['key']):
                self.assertIn('q=fw', chip['href'])
                self.assertNotIn('page=', chip['href'])
        for tile in ctx['tiles']:
            with self.subTest(tile=tile['key']):
                self.assertIn('q=fw', tile['href'])
        for row in ctx['rows']:
            self.assertEqual(_rq(row.open_href), 'chip=all&q=fw&page=2')
            self.assertEqual(_rq(row.activity_href), 'chip=all&q=fw&page=2')
        html = response.content.decode()
        self.assertIn('name="chip" value="all"', html)       # the search form keeps it


# ---------------------------------------------------------------------------
# Figures match (answers 8, 9, 13)
# ---------------------------------------------------------------------------

class FigureTests(B3aFixture):

    def build(self):
        a, b = self.site(bd=self.bd), self.site()
        self.populate(a, payments=False)
        self.populate(b, payments=False)
        cancelled = self.site(status='Cancelled')
        self.invoiced(cancelled, name='M2', amount_received=Decimal('5000'))
        part = self.site()
        self.invoiced(part, invoice_amount=None, amount=Decimal('90000'),
                      amount_received=Decimal('10000'))      # agreed fallback, part paid
        self.received(part, 'M1', amount=Decimal('30000'))
        self.site(status='Draft', activated_at=None)
        test_site = self.site(is_test=True)
        self.populate(test_site, payments=False)

    def check(self, receipts_on):
        tiles = self.tiles()
        dashboard = dict(self.type_cards()['residential']['figures'])
        self.assertEqual(tiles['to_act']['value'], dashboard['Milestones due'])
        self.assertEqual(tiles['to_collect']['value'], dashboard['To collect'])
        response = self.get()
        self.assertEqual(response.context['live_sites'],
                         self.type_cards()['residential']['big'])
        fw = self.client_for(self.finance).get(FINANCE_WORK).context
        self.assertEqual(tiles['to_act']['value'], len(fw['to_act']))
        if receipts_on:
            self.assertEqual(tiles['receipts']['value'], len(fw['to_confirm']))
            self.assertEqual(tiles['receipts']['value'],
                             {c['key']: c for c in self.dash().context['cards']}
                             ['to_confirm']['count'])
        else:
            self.assertNotIn('receipts', tiles)
        chips = {c['key']: c['count'] for c in response.context['chips']}
        self.assertEqual(tiles['no_amount']['value'], chips['no_amount'])

    def test_tiles_equal_the_dashboard_and_finance_work_switch_off(self):
        self.build()
        with OFF:
            self.check(False)

    def test_tiles_equal_the_dashboard_and_finance_work_switch_on(self):
        self.build()
        with ON:
            self.check(True)

    def received_total(self):
        return sum((r.received for r in self.get(query='?chip=all').context['rows']),
                   Decimal('0'))

    def test_received_totals_equal_the_head_pages_money_in_switch_off(self):
        site = self.site()
        self.received(site, 'M1', amount=Decimal('30000'))
        self.invoiced(site, amount_received=Decimal('7000'))   # part paid: not money in (H17)
        other = self.site()
        self.received(other, 'M2', amount=Decimal('45000'))
        with OFF:
            head = finance_head_summary(receipts_on=False)['received_all_time']['sum']
            self.assertEqual(head, Decimal('75000'))
            self.assertEqual(self.received_total(), head)

    def test_received_totals_equal_the_head_pages_money_in_switch_on(self):
        site = self.site(bd=self.bd)
        m1 = self.milestone(site, 'M1', amount=Decimal('20000'))
        m3 = self.invoiced(site)
        legacy = self.site()
        self.received(legacy, 'M1', amount=Decimal('11000'), received_before_receipts=True,
                      legacy_amount_received=Decimal('11000'),
                      legacy_received_date=self.today)
        straggler = self.site()
        self.received(straggler, 'M2', amount=Decimal('3000'))
        other_finance = self.head
        with ON:
            for milestone, amount in ((m1, '20000'), (m3, '15000')):
                result = record_receipt(self.pm.user, milestone, Decimal(amount), self.today,
                                        PaymentReceipt.UPI)
                confirm_receipt(other_finance.user, result.receipt)
            head = finance_head_summary(receipts_on=True)['received_all_time']['sum']
            self.assertEqual(head, Decimal('49000'))
            self.assertEqual(self.received_total(), head)


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------

class RowTests(B3aFixture):

    def state(self, site):
        return self.row(site).state_label

    def test_status_pill_precedence(self):
        unset = self.site(bd=self.bd)
        self.m1_due(unset, amount=None)
        self.m2_due(unset)
        m1 = self.site(bd=self.bd)
        self.m1_due(m1)
        self.m2_due(m1)
        m2 = self.site(bd=self.bd)
        self.received(m2, 'M1')
        self.m2_due(m2)
        self.invoiced(m2)
        inv = self.site(bd=self.bd)
        self.received(inv, 'M1')
        self.invoiced(inv)
        paid = self.site(bd=self.bd)
        self.all_received(paid)
        quiet = self.site(bd=self.bd)
        self.received(quiet, 'M1')
        self.m3_not_due(quiet)
        self.assertEqual(self.state(unset), 'M1 due · amount not set')
        self.assertEqual(self.state(m1), 'M1 advance to confirm')
        self.assertEqual(self.state(m2), 'M2/M3 invoice to raise')
        self.assertEqual(self.state(inv), 'Invoiced, unpaid')
        self.assertEqual(self.state(paid), 'Fully paid')
        self.assertEqual(self.state(quiet), 'Nothing due')

    @ON
    def test_receipt_to_confirm_comes_before_invoiced(self):
        site = self.site(bd=self.bd)
        self.received(site, 'M1')
        self.client_receipt(self.m3_not_due(site))
        self.invoiced(site, name='M2')
        self.assertEqual(self.state(site), 'Receipt to confirm')

    def test_contract_value_only_where_the_helper_admits(self):
        site = self.site(contract_value=Decimal('350000'))
        self.m1_due(site)
        html = self.get().content.decode()
        self.assertIn('data-contract', html)
        self.assertIn(rupees(Decimal('350000')), html)
        with mock.patch('projects.views_finance_residential.user_can_see_contract_value',
                        return_value=False):
            html = self.get().content.decode()
        self.assertNotIn('data-contract', html)
        self.assertNotIn(rupees(Decimal('350000')), html)

    def test_amount_not_set_says_so_and_draws_no_button(self):
        site = self.site(bd=self.bd)
        self.m1_due(site, amount=None)
        self.m2_due(site, amount=None)
        for name in ('M1', 'M2'):
            card = self.card(site, name)
            with self.subTest(name=name):
                self.assertEqual(card.note, 'Amount not set · BD or PM side sets it')
                self.assertEqual(card.button, '')
        html = self.get().content.decode()
        self.assertIn('Amount not set · BD or PM side sets it', html)
        self.assertNotIn('data-action=', html)

    def test_oldest_due_first_then_latest_movement(self):
        old = self.site(bd=self.bd, activated_at=self.today_dt(-30))
        self.m1_due(old)
        new = self.site(bd=self.bd, activated_at=self.today_dt(-2))
        self.m1_due(new)
        quiet_old = self.site(bd=self.bd, activated_at=self.today_dt(-40))
        self.received(quiet_old, 'M1', received_date=self.today - timedelta(days=20))
        quiet_new = self.site(bd=self.bd, activated_at=self.today_dt(-30))
        self.received(quiet_new, 'M1', received_date=self.today - timedelta(days=1))
        order = [r.project.project_id
                 for r in self.get(query='?chip=all').context['rows']]
        self.assertEqual(order, [old.project_id, new.project_id, quiet_new.project_id,
                                 quiet_old.project_id])

    def today_dt(self, days):
        return timezone.now() + timedelta(days=days)

    def test_last_movement_is_the_item_lists(self):
        # The site's activation is its M1's only movement (the milestones are created
        # then), so the row's date is that day, as the Head page's item list reads it.
        site = self.site(bd=self.bd, activated_at=self.today_dt(-6))
        self.m1_due(site)
        row = self.row(site)
        self.assertEqual(row.last_date, timezone.localdate(site.activated_at))
        self.assertIn(timezone.localdate(site.activated_at).strftime('%b'),
                      self.get(query='?chip=all').content.decode())


# ---------------------------------------------------------------------------
# Buttons (P6, answers 4, 9)
# ---------------------------------------------------------------------------

class ButtonTests(B3aFixture):

    def card_url(self, site):
        return reverse('project_overview', args=[site.project_id])

    def marker_qs(self, rq=''):
        return urlencode({'return': 'finance_residential', **({'rq': rq} if rq else {})})

    def test_switch_off_buttons_open_the_milestone_card_with_the_marker(self):
        site = self.site(bd=self.bd)
        self.m1_due(site)
        self.m2_due(site)
        self.invoiced(site)
        with OFF:
            row = self.row(site, query='?chip=awaiting&q=fw')
        expected = (self.card_url(site) + '?' + self.marker_qs('chip=awaiting&q=fw')
                    + '#payment-milestones')
        self.assertEqual([(c.button, c.href) for c in row.cards], [
            ('Confirm advance', expected), ('Raise invoice', expected),
            ('Record payment', expected)])
        with OFF:
            self.assertEqual(self.client_for(self.finance).get(expected).status_code, 200)

    def test_switch_on_m1_and_invoiced_open_the_record_receipt_form(self):
        site = self.site(bd=self.bd)
        m1 = self.m1_due(site)
        m3 = self.invoiced(site)
        with ON:
            row = self.row(site)
            m1_card, _, m3_card = row.cards
            # FIN-D-B3b: the form reads this page's marker, so its link carries it.
            self.assertEqual((m1_card.button, m1_card.href),
                             ('Record advance', reverse('receipt_record',
                                                        args=[site.project_id, m1.pk])
                              + '?' + self.marker_qs('chip=all')))
            self.assertEqual((m3_card.button, m3_card.href),
                             ('Record payment', reverse('receipt_record',
                                                        args=[site.project_id, m3.pk])
                              + '?' + self.marker_qs('chip=all')))
            self.assertEqual(self.client_for(self.finance).get(m1_card.href).status_code, 200)

    def test_switch_on_no_record_button_on_a_cancelled_site(self):
        site = self.site(status='Cancelled')
        self.invoiced(site)
        with ON:
            card = self.card(site, 'M3')
        self.assertEqual((card.button, card.href), ('', ''))

    @ON
    def test_a_receipt_waiting_opens_its_page_to_confirm(self):
        site = self.site(bd=self.bd)
        receipt = self.client_receipt(self.m1_due(site))           # recorded by the PM
        card = self.card(site, 'M1')
        expected = (reverse('receipt_detail', args=[site.project_id, receipt.pk]) + '?'
                    + self.marker_qs('chip=all'))
        self.assertEqual((card.button, card.href), ('Confirm receipt', expected))
        self.assertIn('waiting for Finance', card.receipt_text)
        self.assertEqual(self.client_for(self.finance).get(expected).status_code, 200)

    @ON
    def test_a_receipt_the_viewer_recorded_is_a_link_for_another_finance_user(self):
        site = self.site(bd=self.bd)
        receipt = self.client_receipt(self.m1_due(site))
        PaymentReceipt.objects.filter(pk=receipt.pk).update(recorded_by=self.finance)
        card = self.card(site, 'M1')
        self.assertEqual(card.button, '')
        self.assertEqual(card.link, 'Open receipt')
        self.assertEqual(card.note, 'Waiting for another Finance user')
        # The Finance Head, another Finance user, may confirm it.
        self.assertEqual(self.card(site, 'M1', profile=self.head).button, 'Confirm receipt')

    @ON
    def test_a_queried_receipt_says_it_waits_for_an_answer(self):
        site = self.site(bd=self.bd)
        self.client_receipt(self.m1_due(site), status=PaymentReceipt.QUERIED)
        card = self.card(site, 'M1')
        self.assertEqual((card.button, card.link), ('', 'Open receipt'))
        self.assertEqual(card.note, 'Queried · waiting for an answer')

    def test_ceo_admin_and_system_admin_get_no_action_button(self):
        site = self.site(bd=self.bd)
        self.m1_due(site)
        self.m2_due(site)
        self.invoiced(site)
        other = self.site(bd=self.bd)
        self.client_receipt(self.m1_due(other))
        for setting in (ON, OFF):
            for profile in (self.ceo, self.admin, self.sysadmin):
                with setting, self.subTest(role=profile.role, on=setting is ON):
                    html = self.get(profile, '?chip=all').content.decode()
                    self.assertNotIn('data-action=', html)
                    self.assertNotIn('data-receipt-link', html)
                    self.assertIn('data-open-site', html)
                    self.assertIn('data-activity', html)

    def test_open_site_and_activity_links(self):
        site = self.site(bd=self.bd)
        self.m1_due(site)
        row = self.row(site, query='')
        base = self.card_url(site) + '?' + self.marker_qs()
        self.assertEqual(row.open_href, base)
        self.assertEqual(row.activity_href, base + '#activityCollapse')

    def test_receipts_tile_has_no_link_for_ceo(self):
        with ON:
            self.assertEqual(self.tiles(self.ceo)['receipts']['href'], '')
            self.assertTrue(self.tiles(self.finance)['receipts']['href'])
            html = self.get(self.ceo).content.decode()
        self.assertIn('id="sec-to-confirm"', html)

    def test_the_dashboard_card_and_link_open_this_page(self):
        card = self.type_cards()['residential']
        self.assertEqual(card['href'], URL)
        self.assertEqual(self.links(self.finance)['Residential sites'], URL)
        self.assertEqual(self.client_for(self.finance).get(card['href']).status_code, 200)

    def test_back_button(self):
        ctx = self.get(self.finance).context
        self.assertEqual((ctx['back_href'], ctx['back_label']),
                         ('/finance/', '← Back to dashboard'))
        ctx = self.get(self.ceo).context
        self.assertEqual(ctx['back_label'], '← Back')
        self.assertNotEqual(ctx['back_href'], '/finance/')


# ---------------------------------------------------------------------------
# Return (P5): every save path (receipt_record's in tests_fin_d_b3b)
# ---------------------------------------------------------------------------

RQ = 'chip=awaiting&q=RN2&page=2'
MARKER = {'return': 'finance_residential', 'rq': RQ}
BACK = f'{URL}?{RQ}'


@mock.patch('projects.receipt_alerts.notify')
@mock.patch('projects.views.notify')
class ReturnTests(FinanceReturnBase):

    def setUp(self):
        super().setUp()
        self.head = self.make_head()

    def make_head(self):
        from .tests_rn2_guards import _profile
        profile = _profile('b3a_head', 'Finance')
        profile.is_finance_head = True
        profile.save()
        return profile

    def refused_url_r(self, rq=RQ):
        return (self.overview + '?' + urlencode({'return': 'finance_residential', 'rq': rq})
                + '#payment-milestones')

    # -- the milestone card -------------------------------------------------

    def test_invoice_returns_here(self, *mocks):
        self.assert_goes_to(self.invoice(**MARKER), BACK)

    def test_refused_invoice_keeps_the_marker(self, *mocks):
        self.assert_goes_to(self.invoice(amount='-5', **MARKER), self.refused_url_r())

    def test_pencil_returns_here(self, *mocks):
        with OFF:
            self.assert_goes_to(self.pencil(**MARKER), BACK)

    def test_refused_pencil_keeps_the_marker(self, *mocks):
        with OFF:
            response = _post(self.finance, self.overview, {
                'action': 'update_milestone', 'milestone_pk': '999999', **MARKER})
        self.assert_goes_to(response, self.refused_url_r())

    def test_milestone_receive_returns_here(self, *mocks):
        with OFF:
            self.assert_goes_to(self.receive(**MARKER), BACK)

    def test_refused_receive_keeps_the_marker(self, *mocks):
        with OFF:
            self.assert_goes_to(self.receive(amount='', **MARKER), self.refused_url_r())

    def test_the_card_forms_carry_the_marker(self, *mocks):
        with OFF:
            response = _client(self.finance).get(self.overview + '?' + urlencode(
                {'return': 'finance_residential', 'rq': RQ + '&next=https://evil.example'}))
        self.assertEqual(response.context['finance_return'], MARKER)
        html = response.content.decode()
        self.assertEqual(html.count('name="return" value="finance_residential"'), 2)
        self.assertNotIn('evil.example', html)

    def test_rq_is_cleaned_by_the_pages_own_rule(self, *mocks):
        response = self.invoice(**{'return': 'finance_residential',
                                   'rq': 'chip=bogus&q=RN2&page=-4&focus=x'})
        self.assert_goes_to(response, f'{URL}?q=RN2')

    def test_a_tampered_marker_or_a_refused_role_changes_nothing(self, *mocks):
        for value in ('https://evil.example', '/finance/residential/', 'Finance_Residential'):
            with self.subTest(value=value):
                response = self.invoice(**{'return': value, 'rq': RQ})
                self.assert_goes_to(response, self.overview)
                PaymentMilestone.objects.filter(pk=self.m3.pk).update(
                    status=PENDING, invoice_number='', invoice_date=None,
                    invoice_amount=None)
        # A PM cannot open this page, so the marker is dropped: today's redirect.
        response = _client(self.pm).get(self.overview + '?' + urlencode(MARKER))
        self.assertIsNone(response.context.get('finance_return'))

    def test_finance_works_own_marker_still_returns_there(self, *mocks):
        response = self.invoice(**{'return': 'finance_work', 'rq': 'q=RN2'})
        self.assert_goes_to(response, f'{self.finance_work}?q=RN2')

    # -- the receipt page ---------------------------------------------------

    def receipt(self, status=PaymentReceipt.RECORDED, by=None):
        now = timezone.now()
        fields = {}
        if status == PaymentReceipt.CONFIRMED:
            fields = {'confirmed_by': self.head, 'confirmed_at': now}
        return PaymentReceipt.objects.create(
            milestone=self.m3, status=status, amount=Decimal('1000'),
            date_received=timezone.localdate(), mode=PaymentReceipt.UPI,
            recorded_by=by or self.pm, recorded_at=now, **fields)

    def act(self, name, receipt, profile=None, **data):
        return _post(profile or self.finance,
                     reverse(name, args=[self.project.project_id, receipt.pk]),
                     {**data, **MARKER})

    def test_receipt_actions_return_here_at_the_receipts_tile(self, *mocks):
        with ON:
            cases = (
                ('receipt_confirm', self.receipt(), {}),
                ('receipt_query', self.receipt(), {'reason': 'Which bank?'}),
                ('receipt_reject', self.receipt(), {'reason': 'Not ours'}),
                ('receipt_unconfirm', self.receipt(PaymentReceipt.CONFIRMED),
                 {'note': 'Bank reversed it'}),
            )
            for name, receipt, data in cases:
                with self.subTest(action=name):
                    self.assert_goes_to(self.act(name, receipt, **data),
                                        BACK + '#sec-to-confirm')

    def test_a_refused_receipt_action_keeps_the_marker(self, *mocks):
        with ON:
            mine = self.receipt(by=self.finance)                   # FR11: not my own
            response = self.act('receipt_confirm', mine)
        self.assert_goes_to(response, reverse(
            'receipt_detail', args=[self.project.project_id, mine.pk]) + '?'
            + urlencode(MARKER))

    def test_an_answer_by_the_pm_keeps_todays_return(self, *mocks):
        with ON:
            receipt = self.receipt()
            self.act('receipt_query', receipt, reason='Which bank?')
            response = self.act('receipt_answer', receipt, profile=self.pm,
                                answer='HDFC')
        self.assert_goes_to(response, reverse(
            'receipt_detail', args=[self.project.project_id, receipt.pk]))

    def test_the_receipt_pages_back_link_follows_the_marker(self, *mocks):
        with ON:
            receipt = self.receipt()
            url = reverse('receipt_detail', args=[self.project.project_id, receipt.pk])
            html = _client(self.finance).get(url + '?' + urlencode(MARKER)).content.decode()
            self.assertIn('Back to Residential sites', html)
            self.assertIn(f'href="{BACK.replace("&", "&amp;")}#sec-to-confirm"', html)
            self.assertIn('name="return" value="finance_residential"', html)
            html = _client(self.finance).get(
                url + '?return=finance_work&rq=q%3DRN2').content.decode()
            self.assertIn('Back to Finance work', html)
            self.assertNotIn('Residential sites', html)


def _client(profile):
    client = Client(SERVER_NAME='localhost')
    client.force_login(profile.user)
    return client


def _post(profile, url, data):
    return _client(profile).post(url, data)


# ---------------------------------------------------------------------------
# P4: the public names read what the private functions read
# ---------------------------------------------------------------------------

class PublicNamesTests(B3aFixture):

    def test_the_public_names_are_the_private_functions(self):
        site = self.site()
        self.populate(site, payments=False)
        for on in (False, True):
            with self.subTest(on=on):
                self.assertEqual(list(fhi.milestone_rows(on)), list(fhi._milestone_rows(on)))
                rows = list(fhi.milestone_rows(on))
                public = fhi.milestone_items(rows, on)
                private = fhi._milestone_items(rows, on)
                self.assertEqual([(i.key, i.status, i.movement) for i in public],
                                 [(i.key, i.status, i.movement) for i in private])
                fhi.load_history(public, on, self.finance.user, self.today)
                fhi._load_history(private, on, self.finance.user, self.today)
                self.assertEqual([(i.last_date, i.last_who, len(i.history)) for i in public],
                                 [(i.last_date, i.last_who, len(i.history)) for i in private])


# ---------------------------------------------------------------------------
# Read only, and queries
# ---------------------------------------------------------------------------

class ReadOnlyTests(B3aFixture):

    def test_no_form_posts_from_this_page(self):
        site = self.site(bd=self.bd)
        self.populate(site, payments=False)
        for setting in (ON, OFF):
            with setting:
                html = self.get(query='?chip=all').content.decode()
            page = html.split('id="finance-residential"')[1].split('id="blockTaskModal"')[0]
            self.assertNotIn('method="post"', page.lower())
            self.assertIn('<form method="get"', page)


class QueryCountTests(B3aFixture):

    def add_sites(self, n):
        """n Residential sites, every third a test site, each with a due M1, a due M2, an
        invoiced M3 and two client receipts (populate)."""
        made = []
        for i in range(n):
            site = self.site(is_test=(i % 3 == 0), bd=self.bd if i % 2 else None)
            made.append(self.populate(site, payments=False))
        return made

    def count(self, profile, query):
        client = self.client_for(profile)
        client.get(URL)  # warm the session
        with CaptureQueriesContext(connection) as ctx:
            response = client.get(URL + query)
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries)

    def measure(self, result, sites, receipts):
        for on, setting in ((True, ON), (False, OFF)):
            for who, profile in (('finance', self.finance), ('ceo', self.ceo)):
                for query in ('', '?chip=all'):
                    with setting:
                        result[(who, on, query, sites, receipts)] = self.count(profile, query)

    def test_fixed_across_sites_receipts_switch_and_view(self):
        result = {}
        made = self.add_sites(3)
        self.measure(result, 3, 0)
        made += self.add_sites(27)
        self.measure(result, 30, 0)
        for i in range(10):
            self.client_receipt(made[i % len(made)]['m3'], days_ago=i + 1)
        self.measure(result, 30, 10)
        print('\nFIN-D-B3a queries: ' + ', '.join(
            f'{who} {"on" if on else "off"} {q or "default"} {s} sites/{r} receipts={n}'
            for (who, on, q, s, r), n in sorted(result.items())))
        for who in ('finance', 'ceo'):
            for on in (True, False):
                values = {n for (w, o, q, s, r), n in result.items() if w == who and o == on}
                with self.subTest(who=who, switch=on):
                    self.assertEqual(len(values), 1, result)
        # Pinned: the reads in the module docstring plus the request's own (session,
        # user, profile and base.html's). Switch on costs the receipt read and query 8.
        self.assertEqual(result[('finance', True, '', 3, 0)]
                         - result[('finance', False, '', 3, 0)], 2)
        self.assertEqual({who: (result[(who, False, '', 3, 0)], result[(who, True, '', 3, 0)])
                          for who in ('finance', 'ceo')},
                         {'finance': (11, 13), 'ceo': (10, 12)})
