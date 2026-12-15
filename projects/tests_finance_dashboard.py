"""
FIN-D-B1 — the Finance dashboard (/finance/) and Finance landing on it (Zuber, 14 Dec 2026:
FIN-D D1, D2, D8/D11, D10, D18, D20, H21, O3; pre-flight answers 1-11).

WHAT THIS PINS
    Access        active Finance and the Finance Head 200; CEO, Admin, System Admin, PM,
                  Coordinator, SCM, BD, Site Engineer and Design 403; an inactive profile
                  403; an inactive login is signed out (login redirect); anonymous login
                  redirect; POST 405.
    Landing       Finance and the Finance Head land here after login, from `/`, from
                  Home, from the 403 page's return link and from /dashboard/finance/
                  (D1, superseding R16 and H13). CEO, Admin and System Admin land where they
                  did. An inactive-profile Finance user is not sent here (answer 7).
    Cards = lists every Do now card's count equals the row count of the list its button
                  opens (cards 1, 2, 3, 5, 6 against Finance work with the same filter;
                  card 4 against APPROVED over scoped_payments(), answer 3).
    Card 3        absent with the switch off, and for a user user_is_receipt_finance refuses.
    Card 4        H21 wording with no payment in scope; the per-type split leaves zero types
                  out; the button opens the type of the oldest approved_at (answer 4).
    Scope         test and deleted sites are never counted on any card or type card.
    Links         each "Everything else" link only for users its page admits; no
                  Contractor bills, Reports or Delivery challans link.
    More row      "Finance dashboard" first in the Site Dashboard's Finance group for
                  Finance and the Head; absent for CEO and PM.
    Read only     no <form method="post">.
    Queries       the same number at 3 and 30 sites and 0 and 10 payments, switch on and
                  off, for plain Finance and the Finance Head.

Run with:
    python manage.py test projects.tests_finance_dashboard --settings=solarpms.test_settings
"""
from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import Client, RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from django.utils import timezone
from django.utils.html import escape

from .context_processors import home_url
from .decorators import SITE_DASHBOARD_URL, get_post_login_url, get_user_dashboard
from .finance_head import scoped_payments
from .models import PaymentMilestone, PaymentRequest, Program
from .tests_fin_d_b0a import B0aFixture
from .tests_finance_work import _profile

URL = '/finance/'
FINANCE_WORK = '/finance/work/'
ON = override_settings(CLIENT_RECEIPTS_LIVE=True)
OFF = override_settings(CLIENT_RECEIPTS_LIVE=False)
H21 = 'No payment requests in PMS yet.'


class DashboardFixture(B0aFixture):

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.head = _profile('fd_head', 'Finance', is_finance_head=True)

    def client_for(self, profile):
        client = Client()
        client.force_login(profile.user)
        return client

    def dash(self, profile=None):
        response = self.client_for(profile or self.finance).get(URL)
        self.assertEqual(response.status_code, 200)
        return response

    def cards(self, profile=None):
        return {c['key']: c for c in self.dash(profile).context['cards']}

    def type_cards(self, profile=None):
        return {t['key']: t for t in self.dash(profile).context['type_cards']}

    def links(self, profile):
        return {link['label']: link['href']
                for g in self.dash(profile).context['groups'] for link in g['links']}

    def login(self, profile):
        return Client().post('/login/', {'username': profile.user.username,
                                         'password': 'pw12345'})

    def approve(self, payment, days_ago):
        """Stamp approved_at `days_ago` days back (None leaves it blank, as before O4)."""
        PaymentRequest.objects.filter(pk=payment.pk).update(
            approved_at=None if days_ago is None else timezone.now() - timedelta(days=days_ago))


# ---------------------------------------------------------------------------
# Access (O3)
# ---------------------------------------------------------------------------

class AccessTests(DashboardFixture):

    def test_the_url_is_the_dashboard_view(self):
        from . import decorators
        self.assertEqual(resolve(URL).url_name, 'finance_dashboard')
        self.assertEqual(reverse('finance_dashboard'), URL)
        self.assertEqual(decorators.FINANCE_DASHBOARD_URL, URL)

    def test_active_finance_and_the_finance_head_open_it(self):
        for profile in (self.finance, self.head):
            with self.subTest(user=profile.user.username):
                self.assertEqual(self.client_for(profile).get(URL).status_code, 200)

    def test_every_other_role_is_refused(self):
        for profile in (self.ceo, self.admin, self.sysadmin, self.pm, self.coord, self.scm,
                        self.bd, self.se, self.designer):
            with self.subTest(role=profile.role):
                self.assertEqual(self.client_for(profile).get(URL).status_code, 403)

    def test_an_inactive_profile_is_refused(self):
        self.finance.is_active = False
        self.finance.save()
        self.assertEqual(self.client_for(self.finance).get(URL).status_code, 403)

    def test_an_inactive_login_never_reaches_it(self):
        # Django signs out a deactivated login on its next request, so it is sent to the
        # login page rather than shown a 403; the helper refuses it as well.
        from .permissions import user_can_view_finance_dashboard
        client = self.client_for(self.finance)
        self.finance.user.is_active = False
        self.finance.user.save()
        response = client.get(URL)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response['Location'])
        self.assertFalse(user_can_view_finance_dashboard(self.finance.user))

    def test_anonymous_goes_to_login(self):
        response = Client().get(URL)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], '/login/')

    def test_post_is_refused(self):
        self.assertEqual(self.client_for(self.finance).post(URL, {}).status_code, 405)


# ---------------------------------------------------------------------------
# Landing (D1, supersedes R16 and H13; answer 7)
# ---------------------------------------------------------------------------

class LandingTests(DashboardFixture):

    def test_finance_and_the_head_land_here_after_login(self):
        for profile in (self.finance, self.head):
            with self.subTest(user=profile.user.username):
                response = self.login(profile)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response['Location'], URL)
                self.assertEqual(get_post_login_url(profile.user), URL)

    def test_root_and_home_send_them_here(self):
        for profile in (self.finance, self.head):
            with self.subTest(user=profile.user.username):
                response = self.client_for(profile).get('/', follow=True)
                self.assertEqual(response.redirect_chain[-1][0], URL)
                self.assertEqual(response.status_code, 200)
                self.assertContains(
                    response, f'<a href="{URL}" class="nav-link text-white small" title="Home">')
                request = RequestFactory().get('/')
                request.user = profile.user
                self.assertEqual(home_url(request), {'home_url': URL})

    def test_the_403_page_returns_them_here(self):
        for profile in (self.finance, self.head):
            with self.subTest(user=profile.user.username):
                response = self.client_for(profile).get('/dashboard/bd/')
                self.assertEqual(response.status_code, 403)
                self.assertContains(response, f'href="{URL}"', status_code=403)

    def test_the_retired_finance_url_sends_them_here(self):
        for profile in (self.finance, self.head):
            with self.subTest(user=profile.user.username):
                response = self.client_for(profile).get('/dashboard/finance/')
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response['Location'], URL)

    def test_ceo_admin_and_system_admin_land_where_they_did(self):
        for profile in (self.ceo, self.admin, self.sysadmin):
            with self.subTest(role=profile.role):
                self.assertEqual(get_user_dashboard(profile.user), SITE_DASHBOARD_URL)
                self.assertEqual(self.login(profile)['Location'], SITE_DASHBOARD_URL)

    def test_an_inactive_profile_finance_user_is_not_sent_here(self):
        # Answer 7: the landing asks the dashboard's own helper; a Finance user it refuses
        # falls through to the next branch (the Site Dashboard, which admits Finance).
        self.finance.is_active = False
        self.finance.save()
        self.assertEqual(get_user_dashboard(self.finance.user), SITE_DASHBOARD_URL)


# ---------------------------------------------------------------------------
# Every Do now card equals the list its button opens (D8/D11)
# ---------------------------------------------------------------------------

@ON
class CardsEqualListsTests(DashboardFixture):

    def setUp(self):
        super().setUp()
        for _ in range(2):
            self.populate(self.site())
        extra = self.site()
        self.milestone(extra, 'M1')                          # a second advance, no date issue
        self.receipt(extra, lines=((10, 8, 2),))             # a damaged goods receipt
        # Rows that must count nowhere.
        self.populate(self.site(is_test=True))
        self.populate(self.site(is_deleted=True))

    def list_length(self, href, key):
        response = self.client_for(self.finance).get(href)
        self.assertEqual(response.status_code, 200)
        return len(response.context[key])

    def test_cards_1_2_3_5_and_6_equal_finance_work_with_the_same_filter(self):
        cards = self.cards()
        for card, key in (('advances', 'to_act'), ('invoices', 'to_act'),
                          ('to_confirm', 'to_confirm'), ('invoiced', 'invoiced'),
                          ('receipts', 'receipts')):
            with self.subTest(card=card):
                self.assertEqual(cards[card]['count'],
                                 self.list_length(cards[card]['href'], key))
        self.assertEqual((cards['advances']['count'], cards['invoices']['count'],
                          cards['to_confirm']['count'], cards['invoiced']['count'],
                          cards['receipts']['count']), (3, 2, 2, 2, 3))

    def test_the_buttons_open_the_ruled_lists(self):
        cards = self.cards()
        self.assertEqual(cards['advances']['href'], f'{FINANCE_WORK}?focus=milestones&kind=advance')
        self.assertEqual(cards['invoices']['href'], f'{FINANCE_WORK}?focus=milestones&kind=invoice')
        self.assertEqual(cards['to_confirm']['href'], f'{FINANCE_WORK}?focus=to_confirm')
        self.assertEqual(cards['invoiced']['href'], f'{FINANCE_WORK}?focus=invoiced')
        self.assertEqual(cards['receipts']['href'], f'{FINANCE_WORK}?focus=receipts')

    def test_card_4_equals_approved_over_scoped_payments(self):
        self.assertEqual(self.cards()['to_pay']['count'],
                         scoped_payments().filter(status=PaymentRequest.APPROVED).count())
        self.assertEqual(self.cards()['to_pay']['count'], 2)

    def test_the_context_lines(self):
        cards = self.cards()
        self.assertIn('oldest due since', cards['advances']['context'])
        self.assertIn('amount not set on 3', cards['advances']['context'])
        self.assertEqual(cards['invoices']['context'], '0 more not yet due')
        self.assertEqual(cards['to_confirm']['context'], '₹2,000 to check against the bank')
        self.assertEqual(cards['invoiced']['context'], '₹4,00,000 due · 0 over 30 days')
        self.assertEqual(cards['receipts']['context'], '1 damaged')
        self.assertEqual(cards['to_pay']['context'], '₹2,00,000 · Residential 2')

    def test_the_tones(self):
        cards = self.cards()
        self.assertEqual({k: c['tone'] for k, c in cards.items()},
                         {'advances': 'crit', 'invoices': 'crit', 'to_confirm': 'warn',
                          'to_pay': 'ok', 'invoiced': 'warn', 'receipts': ''})


class ZeroCardsTests(DashboardFixture):

    def test_every_card_is_grey_at_zero_and_keeps_its_button(self):
        with ON:
            response = self.dash()
        for card in response.context['cards']:
            with self.subTest(card=card['key']):
                self.assertEqual(card['count'], 0)
                self.assertEqual(card['tone'], 'zero')
                self.assertContains(response, f'href="{escape(card["href"])}"')

    def test_card_6_says_what_receipts_are_for_when_none_is_damaged(self):
        self.receipt(self.site())
        self.assertEqual(self.cards()['receipts']['context'], 'for vendor payment matching')


# ---------------------------------------------------------------------------
# Card 3 (D10)
# ---------------------------------------------------------------------------

class ReceiptsCardTests(DashboardFixture):

    def setUp(self):
        super().setUp()
        self.populate(self.site())

    def test_drawn_with_the_switch_on(self):
        with ON:
            self.assertIn('to_confirm', self.cards())

    def test_absent_with_the_switch_off(self):
        with OFF:
            cards = self.cards()
            html = self.dash().content.decode()
        self.assertNotIn('to_confirm', cards)
        self.assertNotIn('Receipts recorded by BD / PM', html)
        self.assertNotIn('Receipts to confirm', html)

    def test_absent_for_a_user_user_is_receipt_finance_refuses(self):
        with ON, mock.patch('projects.views_finance_dashboard.user_is_receipt_finance',
                            return_value=False):
            cards = self.cards()
            links = self.links(self.finance)
        self.assertNotIn('to_confirm', cards)
        self.assertNotIn('Receipts to confirm', links)


# ---------------------------------------------------------------------------
# Card 4 (D18, H21; answers 3-5)
# ---------------------------------------------------------------------------

class PaymentsCardTests(DashboardFixture):

    def test_h21_wording_with_no_payment_in_scope(self):
        # A payment on a test site only is out of scope: still "no payment requests".
        self.order_payment([self.site(is_test=True)])
        cards, types = self.cards(), self.type_cards()
        self.assertEqual(cards['to_pay']['count'], 0)
        self.assertEqual(cards['to_pay']['context'], H21)
        self.assertEqual(types['resco']['money_note'], H21)
        self.assertEqual(types['resco']['figures'], [])
        # H21 is about money out: neither card 4 nor the RESCO card shows ₹0.
        self.assertNotIn('₹', cards['to_pay']['context'])

    def test_the_split_leaves_zero_types_out(self):
        self.order_payment([self.site()])
        self.order_payment([self.site()])
        self.order_payment([self.site('CAPEX')], project_type='CAPEX', amount='50000')
        self.order_payment([self.site('OPEX')], project_type='OPEX',
                           status=PaymentRequest.PENDING_APPROVAL)
        self.assertEqual(self.cards()['to_pay']['context'],
                         '₹2,50,000 · Residential 2 · CAPEX 1')

    def test_the_button_opens_the_type_of_the_oldest_approval(self):
        self.approve(self.order_payment([self.site()]), days_ago=2)
        self.approve(self.order_payment([self.site('OPEX')], project_type='OPEX'), days_ago=5)
        self.approve(self.order_payment([self.site('OPEX')], project_type='OPEX'), days_ago=1)
        self.assertEqual(self.cards()['to_pay']['href'],
                         reverse('payment_queue') + '?tab=OPEX&status=approved')

    def test_no_approval_dates_opens_the_first_type_in_tab_order_with_any(self):
        self.approve(self.order_payment([self.site('OPEX')], project_type='OPEX'), None)
        self.approve(self.order_payment([self.site('CAPEX')], project_type='CAPEX'), None)
        self.assertEqual(self.cards()['to_pay']['href'],
                         reverse('payment_queue') + '?tab=OPEX&status=approved')

    def test_zero_approved_opens_the_default_tab(self):
        self.order_payment([self.site()], status=PaymentRequest.PENDING_APPROVAL)
        card = self.cards()['to_pay']
        self.assertEqual(card['count'], 0)
        self.assertEqual(card['href'], reverse('payment_queue') + '?status=approved')


# ---------------------------------------------------------------------------
# Projects by type (D2; answer 6)
# ---------------------------------------------------------------------------

class TypeCardTests(DashboardFixture):

    def test_the_site_counts(self):
        tender = Program.objects.create(name='T1', program_type='OPEX', client_name='C',
                                        status='Active', short_tender_code='FDONE')
        gone = Program.objects.create(name='T2', program_type='OPEX', client_name='C',
                                      status='Active', short_tender_code='FDTWO',
                                      is_deleted=True)
        self.site()
        self.site(status='In Progress')
        self.site(status='Draft')
        self.site(status='Cancelled')
        self.site(is_test=True)
        self.site(is_deleted=True)
        self.site('OPEX', program=tender)
        self.site('OPEX', program=tender)
        self.site('OPEX', program=gone)
        self.site('OPEX', status='Draft', program=tender)
        self.site('OPEX', is_test=True, program=tender)
        self.site('CAPEX')
        self.site('CAPEX', status='Draft')
        types = self.type_cards()
        self.assertEqual((types['residential']['big'], types['residential']['aside']),
                         (2, '+ 1 Draft'))
        self.assertEqual((types['resco']['big'], types['resco']['aside']),
                         (3, 'across 1 tender'))
        self.assertEqual(types['capex']['big'], 1)

    def test_residential_key_figures(self):
        self.populate(self.site(), payments=False)
        self.populate(self.site(is_test=True), payments=False)
        figures = dict(self.type_cards()['residential']['figures'])
        self.assertEqual(figures['Milestones due'], 2)
        self.assertEqual(figures['To collect'], '₹2,00,000')
        # Both populated sites are Active Residential with no BD; the test site is out.
        self.assertEqual(figures['No BD set'], 1)

    def test_resco_payments_and_fixed_line(self):
        self.order_payment([self.site('OPEX')], project_type='OPEX')
        self.order_payment([self.site('OPEX')], project_type='OPEX',
                           status=PaymentRequest.PENDING_APPROVAL, amount='40000')
        resco = self.type_cards()['resco']
        self.assertEqual(dict(resco['figures']), {'Approved, to pay': '1 · ₹1,00,000',
                                                  'Awaiting approval': '1 · ₹40,000'})
        self.assertEqual(resco['note'], 'Client billing for tenders is not in PMS yet.')
        # FIN-D-B4a: the card opens the RESCO page (was the queue's RESCO tab).
        self.assertEqual(resco['href'], reverse('finance_resco'))

    def test_capex_button_always_opens_the_capex_page(self):
        # FIN-D-B4b: the card opens the CAPEX page, with or without CAPEX payments (was
        # "Open CAPEX payments" to the queue's CAPEX tab, drawn only when that tab was).
        for with_payment in (False, True):
            if with_payment:
                self.order_payment([self.site('CAPEX')], project_type='CAPEX')
            with self.subTest(with_payment=with_payment):
                capex = self.type_cards()['capex']
                self.assertEqual((capex['button'], capex['href']),
                                 ('Open CAPEX sites', reverse('finance_capex')))
                self.assertNotIn('Open CAPEX payments', self.dash().content.decode())

    def test_the_residential_button_opens_the_residential_page(self):
        # FIN-D-B3a replaced the interim target (Finance work, focus=milestones).
        self.assertEqual(self.type_cards()['residential']['href'],
                         reverse('finance_residential'))


# ---------------------------------------------------------------------------
# Test and deleted sites count nowhere
# ---------------------------------------------------------------------------

@ON
class ScopeTests(DashboardFixture):

    def figures(self):
        cards = self.cards()
        types = self.type_cards()
        return ({k: c['count'] for k, c in cards.items()},
                {k: (t['big'], t['aside'], t['figures']) for k, t in types.items()})

    def test_a_test_or_deleted_site_moves_no_figure(self):
        before = self.figures()
        for fields in ({'is_test': True}, {'is_deleted': True}):
            for kind in ('Residential', 'OPEX', 'CAPEX'):
                site = self.site(kind, **fields)
                self.populate(site)
                if kind != 'Residential':
                    self.order_payment([site], project_type=kind)
        self.assertEqual(self.figures(), before)


# ---------------------------------------------------------------------------
# Everything else (D2; FIN-D-A answers 2, 3, 5)
# ---------------------------------------------------------------------------

class LinkTests(DashboardFixture):

    def test_plain_finance_links(self):
        with ON:
            links = self.links(self.finance)
        self.assertEqual(list(links), [
            'Finance work', 'Residential sites', 'Receipts to confirm', 'EPC entry',
            # FIN-D-B4a: 'RESCO tenders' under Money out, after the queue tabs.
            'Payments queue · Residential', 'Payments queue · RESCO', 'RESCO tenders',
            # FIN-D-B4b: 'CAPEX sites' under Sites and reports, after the Tenders Gantt.
            'Purchases (PO/PI)', 'Goods received', 'Site Dashboard', 'Tenders Gantt',
            'CAPEX sites'])
        self.assertEqual(links['RESCO tenders'], reverse('finance_resco'))
        self.assertEqual(links['CAPEX sites'], reverse('finance_capex'))
        self.assertEqual(links['Receipts to confirm'], f'{FINANCE_WORK}?focus=to_confirm')

    def test_the_finance_head_also_gets_the_epc_report_and_the_head_page(self):
        with ON:
            links = self.links(self.head)
        self.assertEqual(links['EPC report'], reverse('finance_epc_report'))
        self.assertEqual(links['Finance Head page'], reverse('finance_head'))

    def test_each_link_opens_for_the_user_it_is_shown_to(self):
        self.order_payment([self.site('CAPEX')], project_type='CAPEX')
        for profile in (self.finance, self.head):
            with ON:
                links = self.links(profile)
            self.assertIn('Payments queue · CAPEX', links)
            client = self.client_for(profile)
            for label, href in links.items():
                with self.subTest(user=profile.user.username, link=label):
                    self.assertEqual(client.get(href).status_code, 200)

    def test_switch_off_drops_receipts_to_confirm(self):
        with OFF:
            self.assertNotIn('Receipts to confirm', self.links(self.finance))

    def test_no_contractor_bills_reports_or_delivery_challans_link(self):
        # FIN-D-A answers 2, 3 and 5. Asked of the page's own links, not the whole page:
        # base.html's nav is not this page's to change.
        self.order_payment([self.site('CAPEX')], project_type='CAPEX')
        for profile in (self.finance, self.head):
            with ON:
                labels = ' '.join(self.links(profile)).lower()
            for words in ('contractor bill', 'report', 'delivery challan'):
                with self.subTest(user=profile.user.username, words=words):
                    # The Head's EPC report is a cost report, not the Reports section.
                    self.assertNotIn(words, labels.replace('epc report', ''))

    def test_read_only_no_post_form(self):
        # The page's own markup only: base.html draws its shared Block-task modal (a POST
        # form) on every page, which this page neither opens nor changes.
        html = self.dash(self.head).content.decode()
        page = html.split('id="finance-dashboard"')[1].split('id="blockTaskModal"')[0]
        self.assertNotIn('<form', page)
        self.assertNotIn('method="post"', page.lower())


# ---------------------------------------------------------------------------
# The Site Dashboard's More row
# ---------------------------------------------------------------------------

class MoreRowTests(DashboardFixture):

    def finance_group(self, profile):
        response = self.client_for(profile).get(SITE_DASHBOARD_URL)
        self.assertEqual(response.status_code, 200)
        groups = {g['label']: g['links'] for g in response.context['more_groups']}
        return [(link['label'], link['href']) for link in groups.get('Finance', [])]

    def test_first_in_the_finance_group_for_finance_and_the_head(self):
        for profile in (self.finance, self.head):
            with self.subTest(user=profile.user.username):
                self.assertEqual(self.finance_group(profile)[0], ('Finance dashboard', URL))

    def test_absent_for_ceo_and_pm(self):
        for profile in (self.ceo, self.pm):
            with self.subTest(role=profile.role):
                self.assertNotIn('Finance dashboard',
                                 [label for label, _ in self.finance_group(profile)])


# ---------------------------------------------------------------------------
# Queries: fixed whatever the data
# ---------------------------------------------------------------------------

class QueryCountTests(DashboardFixture):

    def add_sites(self, n):
        """n sites, every third a test site, a third of the rest RESCO, each with every
        list's rows but no payment request (payments are added apart: 0, then 10)."""
        for i in range(n):
            site = self.site('OPEX' if i % 3 == 1 else 'Residential', is_test=(i % 3 == 0))
            self.populate(site, payments=False)

    def count(self, profile):
        client = self.client_for(profile)
        client.get(URL)  # warm the session
        with CaptureQueriesContext(connection) as ctx:
            response = client.get(URL)
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries)

    def measure(self, result, sites, payments):
        # FIN-D-B2 (answer 6): plain Finance only. The Finance Head now also gets the
        # Finance Head page's blocks, a fixed number more; tests_fin_d_b2 pins those.
        for on, setting in ((True, ON), (False, OFF)):
            for who, profile in (('finance', self.finance),):
                with setting:
                    result[(who, on, sites, payments)] = self.count(profile)

    def test_fixed_across_sites_payments_switch_and_user(self):
        result = {}
        self.add_sites(3)
        self.measure(result, 3, 0)
        self.add_sites(27)
        self.measure(result, 30, 0)
        real, test_site = self.site(), self.site(is_test=True)
        for i in range(10):
            p = self.order_payment([test_site] if i % 2 else [real, test_site],
                                   project_type=('Residential', 'OPEX')[i % 2], days_ago=i + 1)
            self.approve(p, days_ago=i + 1)
        self.measure(result, 30, 10)
        print('\nFIN-D-B1 queries: ' + ', '.join(
            f'{who} {"on" if on else "off"} {s} sites/{p} payments={n}'
            for (who, on, s, p), n in sorted(result.items())))
        for on in (True, False):
            values = {n for (who, o, s, p), n in result.items() if o == on}
            with self.subTest(switch=on):
                self.assertEqual(len(values), 1, result)
        on_n = result[('finance', True, 3, 0)]
        off_n = result[('finance', False, 3, 0)]
        # Switch on costs exactly the one client-receipt read.
        self.assertEqual(on_n - off_n, 1)
        # FIN-D-B2: pinned, so the Head's block can never add a query for plain Finance.
        self.assertEqual((off_n, on_n), (14, 15))
