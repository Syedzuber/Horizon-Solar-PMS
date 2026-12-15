"""
FIN-D-B3c — the Residential page's "Money items" view (/finance/residential/items/): the
Finance Head page's "Every item" list fixed to Residential, for the Finance Head, CEO,
Admin and System Admin, as a tab on the Residential page (Zuber, 15 Dec 2026: FIN-D D4,
D13, O1; B3c pre-flight answers 1-7).

WHAT THIS PINS
    Access      the Finance Head, CEO, Admin and System Admin 200; plain Finance 403 by
                any URL (D13: the Head page's audience exactly); PM, SCM, BD, Coordinator,
                Site Engineer and Design 403; an inactive Head profile 403; anonymous to
                the login page; POST 405.
    Scope       Residential items only, money in (milestones) and out (order payments and
                contractor bills); the same items the Head page lists under
                ?type=Residential; ?type=OPEX / CAPEX cannot widen it; ?check= is ignored
                (answer 2) and draws no banner.
    Form        no Type control, no period or check hidden input; "Clear" only for the
                viewer's own filters (answer 1).
    Links       filters, sort and paging links are relative, carry no period, and land
                on this page (page 2 opens here, still Residential only).
    Tabs        "Sites / Money items" on the Sites view for the four roles only; absent for
                plain Finance; the crumb follows the Sites view's rule (answer 3).
    Head page   the list include is the Head page's, with the Type control and the period
                input still drawn there; markers and wrapper stay. The byte-for-byte guard
                is the 168-capture diff in the report (plus tests_fin_d_b2's flatten test).
    Queries     Head 13 off / 14 on, CEO and System Admin 11 / 12, fixed at 3 / 30 sites
                and 0 / 10 payments; the Sites view's counts unchanged for the Head and CEO
                (11 / 13 and 10 / 12, as tests_fin_d_b3a pins for Finance and the CEO).

Run with:
    python manage.py test projects.tests_fin_d_b3c --settings=solarpms.test_settings
"""
from decimal import Decimal
from pathlib import Path

from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse

from .models import PaymentRequest
from .tests_finance_dashboard import OFF, ON
from .tests_finance_head_items import PO_BC, ItemsFixture

URL = '/finance/residential/items/'
SITES_URL = '/finance/residential/'
HEAD_URL = '/finance/head/'
TEMPLATES = Path(__file__).resolve().parent / 'templates'
D = Decimal


class B3cFixture(ItemsFixture):

    def items_page(self, profile=None, query=''):
        response = self.client_for(profile or self.head).get(URL + query)
        self.assertEqual(response.status_code, 200)
        return response

    def keys(self, profile=None, query='', url=URL):
        """Every item key the page lists for `query`, over all its pages."""
        client = self.client_for(profile or self.head)
        sep = '&' if '?' in query else '?'
        found, page = [], 1
        while True:
            response = client.get(f'{url}{query}{sep}page={page}' if page > 1 else url + query)
            self.assertEqual(response.status_code, 200)
            items = response.context['items']
            found += [i.key for i in items['items']]
            if page >= items['pages']:
                return found
            page += 1

    def html(self, response):
        return response.content.decode()

    def list_markup(self, response):
        """The list's own markup, between the fhi markers."""
        return self.html(response).split('<!-- fhi:start -->', 1)[1].split('<!-- fhi:end -->', 1)[0]

    def money(self):
        """One of each kind on a Residential site and the same kinds on OPEX and CAPEX
        sites. Returns the expected Residential keys (in and out) and the others."""
        res, opex, capex = self.site(), self.site(project_type='OPEX'), self.site(project_type='CAPEX')
        m1 = self.milestone(res, 'M1', amount=D('25000'))
        res_pay = self.pay(sites=[res], ptype='Residential')
        res_bill = self.bill(res, '5000')
        opex_pay = self.pay(sites=[opex], ptype='OPEX')
        opex_bill = self.bill(opex, '6000')
        capex_pay = self.pay(sites=[capex], ptype='CAPEX')
        return ({f'milestone-{m1.pk}', f'payment-{res_pay.pk}', f'bill-{res_bill.pk}'},
                {f'payment-{opex_pay.pk}', f'bill-{opex_bill.pk}', f'payment-{capex_pay.pk}'})


# ---------------------------------------------------------------------------
# Access (D13)
# ---------------------------------------------------------------------------

class AccessTests(B3cFixture):

    def test_the_url(self):
        self.assertEqual(resolve(URL).url_name, 'finance_residential_items')
        self.assertEqual(reverse('finance_residential_items'), URL)

    def test_the_head_ceo_admin_and_system_admin_open_it(self):
        for profile in (self.head, self.ceo, self.admin, self.sysadmin):
            with self.subTest(role=profile.role, user=profile.user.username):
                self.assertEqual(self.client_for(profile).get(URL).status_code, 200)

    def test_plain_finance_is_refused_by_any_url(self):
        client = self.client_for(self.finance)
        for query in ('', '?type=Residential', '?type=OPEX', '?check=no_amount',
                      '?period=fy', '?dir=out&status=paid&page=2', '?sort=largest&q=a'):
            with self.subTest(query=query):
                self.assertEqual(client.get(URL + query).status_code, 403)
        # The same 403 the Finance Head page gives them.
        self.assertEqual(client.get(HEAD_URL).status_code, 403)

    def test_every_other_role_is_refused(self):
        for profile in (self.pm, self.scm, self.bd, self.coord, self.se, self.designer):
            with self.subTest(role=profile.role):
                self.assertEqual(self.client_for(profile).get(URL).status_code, 403)

    def test_an_inactive_finance_head_is_refused(self):
        self.head.is_active = False
        self.head.save()
        self.assertEqual(self.client_for(self.head).get(URL).status_code, 403)

    def test_anonymous_goes_to_login(self):
        response = Client().get(URL)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response['Location'])

    def test_get_only(self):
        self.assertEqual(self.client_for(self.head).post(URL).status_code, 405)

    def test_never_cached(self):
        self.assertIn('no-cache', self.items_page()['Cache-Control'])


# ---------------------------------------------------------------------------
# Scope: Residential only, in and out (P3, P4)
# ---------------------------------------------------------------------------

class ScopeTests(B3cFixture):

    def test_only_residential_items_in_and_out(self):
        residential, others = self.money()
        keys = set(self.keys())
        self.assertEqual(keys, residential)
        self.assertFalse(keys & others)
        items = self.items_page().context['items']['items']
        self.assertEqual({i.ptype for i in items}, {'Residential'})
        self.assertEqual({i.direction for i in items}, {'in', 'out'})
        self.assertEqual({i.kind for i in items}, {'milestone', 'payment', 'bill'})

    def test_the_same_items_the_head_page_lists_under_type_residential(self):
        self.money()
        for query in ('', '?dir=out', '?dir=in', '?sort=largest', '?status=awaiting'):
            with self.subTest(query=query):
                head_query = (query + '&' if query else '?') + 'type=Residential'
                self.assertEqual(self.keys(query=query),
                                 self.keys(query=head_query, url=HEAD_URL))

    def test_type_in_the_url_cannot_widen_it(self):
        residential, _ = self.money()
        for query in ('?type=OPEX', '?type=CAPEX', '?type=', '?type=bogus'):
            with self.subTest(query=query):
                self.assertEqual(set(self.keys(query=query)), residential)

    def test_money_out_filter_keeps_residential_payments_and_bills(self):
        residential, _ = self.money()
        self.assertEqual(set(self.keys(query='?dir=out')),
                         {k for k in residential if not k.startswith('milestone-')})

    def test_a_check_in_the_url_is_ignored(self):
        site = self.site()
        unset = self.milestone(site, 'M1')                      # no amount: the check's
        other = self.site()
        self.milestone(other, 'M1', amount=D('1000'))
        self.pay(sites=[other], ptype='Residential')
        everything = set(self.keys())
        # On the Head page the check narrows the list to the unset milestone ...
        self.assertEqual(self.keys(query='?check=no_amount&type=Residential', url=HEAD_URL),
                         [f'milestone-{unset.pk}'])
        # ... here it changes nothing and draws no banner.
        self.assertEqual(set(self.keys(query='?check=no_amount')), everything)
        self.assertEqual(len(everything), 3)
        response = self.items_page(query='?check=no_amount')
        self.assertNotIn('data-items-check', self.html(response))
        self.assertIsNone(response.context['items']['filters']['check'])


# ---------------------------------------------------------------------------
# The filter form (answers 1, 2)
# ---------------------------------------------------------------------------

class FormTests(B3cFixture):

    def test_no_type_control_and_no_period_or_check_input(self):
        self.money()
        markup = self.list_markup(self.items_page(query='?check=no_amount&period=fy'))
        self.assertIn('name="dir"', markup)
        self.assertIn('name="sort"', markup)
        for name in ('type', 'period', 'check'):
            with self.subTest(name=name):
                self.assertNotIn(f'name="{name}"', markup)

    def test_clear_only_for_the_viewers_own_filters(self):
        self.money()
        self.assertNotIn('data-items-clear', self.html(self.items_page()))
        self.assertNotIn('data-items-clear', self.html(self.items_page(query='?type=OPEX')))
        for query in ('?dir=in', '?status=awaiting', '?q=a', '?sort=largest'):
            with self.subTest(query=query):
                response = self.items_page(query=query)
                self.assertTrue(response.context['items']['filters']['filtered'])
                self.assertIn('href="?#items" class="btn btn-sm btn-outline-secondary" data-items-clear',
                              self.html(response))

    def test_the_form_submits_to_this_page(self):
        markup = self.list_markup(self.items_page())
        self.assertIn('<form method="get" action="#items"', markup)


# ---------------------------------------------------------------------------
# Links stay on this page
# ---------------------------------------------------------------------------

class LinkTests(B3cFixture):

    def test_paging_links_are_relative_and_page_2_opens_here(self):
        site = self.site()
        made = {f'payment-{self.pay(sites=[site], ptype="Residential").pk}' for _ in range(30)}
        self.pay(sites=[self.site(project_type='OPEX')], ptype='OPEX')
        first = self.items_page()
        filters = first.context['items']['filters']
        self.assertEqual(first.context['items']['pages'], 2)
        self.assertEqual(filters['next_href'], '?type=Residential&page=2#items')
        self.assertIn('href="?type=Residential&amp;page=2#items" rel="next"', self.html(first))
        second = self.items_page(query=filters['next_href'].split('#')[0])
        self.assertEqual(second.wsgi_request.path, URL)
        self.assertEqual(second.context['items']['page'], 2)
        self.assertEqual(second.context['items']['filters']['prev_href'], '?type=Residential#items')
        seen = {i.key for i in first.context['items']['items']} | {
            i.key for i in second.context['items']['items']}
        self.assertEqual(seen, made)

    def test_filtered_links_keep_the_filters_and_no_period(self):
        site = self.site()
        for _ in range(30):
            self.pay(sites=[site], ptype='Residential')
        filters = self.items_page(query='?dir=out&sort=largest&period=fy').context['items']['filters']
        self.assertEqual(filters['next_href'], '?dir=out&type=Residential&sort=largest&page=2#items')
        self.assertEqual(filters['clear_href'], '?#items')
        self.assertNotIn('period', filters['next_href'])


# ---------------------------------------------------------------------------
# The tabs and the header (D4, answers 3, 4)
# ---------------------------------------------------------------------------

class TabTests(B3cFixture):

    def tabs(self, html):
        return html.split('<nav class="rs-tabs"', 1)[1].split('</nav>', 1)[0]

    def test_the_sites_view_draws_the_tabs_for_the_four_roles(self):
        for profile in (self.head, self.ceo, self.admin, self.sysadmin):
            with self.subTest(role=profile.role):
                html = self.client_for(profile).get(SITES_URL).content.decode()
                tabs = self.tabs(html)
                self.assertIn(f'<a href="{SITES_URL}" aria-current="true" data-tab="sites">Sites</a>', tabs)
                self.assertIn(f'<a href="{URL}" aria-current="false" data-tab="items">Money items</a>', tabs)

    def test_plain_finance_gets_no_tab(self):
        response = self.client_for(self.finance).get(SITES_URL)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertNotIn('data-tab=', html)
        self.assertNotIn('rs-tabs', html)
        self.assertNotIn(URL, html)
        self.assertEqual(response.context['tabs'], [])

    def test_the_items_page_marks_its_own_tab(self):
        tabs = self.tabs(self.html(self.items_page(self.ceo)))
        self.assertIn(f'<a href="{SITES_URL}" aria-current="false" data-tab="sites">Sites</a>', tabs)
        self.assertIn(f'<a href="{URL}" aria-current="true" data-tab="items">Money items</a>', tabs)

    def test_crumb_heading_and_line(self):
        head = self.html(self.items_page(self.head))
        self.assertIn('<div class="eyebrow crumb"><a href="/finance/">Finance dashboard</a> › '
                      f'<a href="{SITES_URL}" data-crumb-sites>Residential</a> › Money items</div>', head)
        self.assertIn('<h1>Residential money items</h1>', head)
        self.assertIn('Money in (M1–M3) and out (payment requests and contractor bills) on '
                      'Residential sites. Read only; each row links to where the work is done.', head)
        self.assertIn('<title>Residential money items — SolarPMS</title>', head)
        for profile in (self.ceo, self.admin, self.sysadmin):
            with self.subTest(role=profile.role):
                self.assertIn('<div class="eyebrow crumb">Finance › '
                              f'<a href="{SITES_URL}" data-crumb-sites>Residential</a> › Money items</div>',
                              self.html(self.items_page(profile)))

    def test_css_order_and_scripts(self):
        html = self.html(self.items_page())
        self.assertLess(html.index('sd_base.css'), html.index('--fh-in'))       # fh_styles
        self.assertLess(html.index('--fh-in'), html.index('.sd .rs-tabs {'))
        self.assertLess(html.index('.sd .rs-tabs {'), html.index('sd_queue.css'))
        self.assertIn('alpinejs@3.14.8', html)
        self.assertIn('lucide@0.460.0', html)
        self.assertIn('<!-- fhi:start -->\n<div class="sd" id="finance-head-items">', html)


# ---------------------------------------------------------------------------
# The Finance Head page keeps its list (O1)
# ---------------------------------------------------------------------------

class HeadPageTests(B3cFixture):

    def test_the_head_page_draws_the_list_through_the_include(self):
        source = (TEMPLATES / 'projects' / 'finance_head.html').read_text(encoding='utf-8')
        self.assertIn('<!-- fhi:start -->\n<div class="sd" id="finance-head-items">\n'
                      '{% include "projects/includes/fhi.html" %}\n</div>\n<!-- fhi:end -->', source)
        self.assertFalse((TEMPLATES / 'projects' / 'includes' / 'fhi.html')
                         .read_bytes().endswith(b'\n'))

    def test_the_head_page_still_has_its_type_control_and_period_input(self):
        self.money()
        markup = self.list_markup(self.get(self.head, '?period=fy'))
        self.assertIn('<input type="hidden" name="period" value="fy">', markup)
        self.assertIn('<label>Type\n      <select name="type"', markup)
        self.assertIn('</select>\n    </label>\n    <label>Sort', markup)


# ---------------------------------------------------------------------------
# Queries (P7)
# ---------------------------------------------------------------------------

class QueryCountTests(B3cFixture):

    def add_sites(self, n):
        for _ in range(n):
            s = self.site(contract_value=D('500000'))
            self.milestone(s, 'M1')
            self.milestone(s, 'M2')
            self.trigger(s, PO_BC)
            self.milestone(s, 'M3', amount=D('1000'))

    def add_payments(self, n):
        sites = [self.site() for _ in range(2)]
        for i in range(n):
            status = (PaymentRequest.CONFIRMED if i % 3 == 0 else
                      PaymentRequest.APPROVED if i % 3 == 1 else
                      PaymentRequest.PENDING_APPROVAL)
            # payment_request_approval_has_amount: an approved or paid one carries its
            # approved amount (the item list's own query test builds them the same way).
            money = dict(status=status,
                         approved='100' if status != PaymentRequest.PENDING_APPROVAL else None,
                         payment_date=self.today if status == PaymentRequest.CONFIRMED else None,
                         hold_at=self.ago(1) if i == 2 else None)
            if i % 4 == 0:
                # A Residential contractor bill and its payment: money out on a bill.
                self.pay(bill=self.bill(sites[0], '9000'), amount='100', **money)
            else:
                self.pay(sites=sites, ptype='OPEX' if i % 2 else 'Residential', **money)

    def count(self, profile, url=URL):
        client = self.client_for(profile)
        client.get(url)  # warm the session
        with CaptureQueriesContext(connection) as ctx:
            response = client.get(url)
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries)

    def measure(self, result, size):
        for on, setting in ((False, OFF), (True, ON)):
            with setting:
                for who, profile in (('head', self.head), ('ceo', self.ceo),
                                     ('sysadmin', self.sysadmin)):
                    result.setdefault((who, on), {})[size] = self.count(profile)
                for who, profile in (('head', self.head), ('ceo', self.ceo)):
                    result.setdefault(('sites ' + who, on), {})[size] = self.count(profile, SITES_URL)

    def test_fixed_across_sites_and_payments_switch_on_and_off(self):
        result = {}
        self.add_sites(3)
        self.measure(result, '3/0')
        self.add_sites(27)
        self.measure(result, '30/0')
        self.add_payments(10)
        self.measure(result, '30/10')
        print('\nFIN-D-B3c queries: ' + '; '.join(
            f'{who} {"on" if on else "off"} ' + ', '.join(f'{s}={n}' for s, n in sizes.items())
            for (who, on), sizes in sorted(result.items())))
        for key, sizes in result.items():
            with self.subTest(key=key):
                self.assertEqual(len(set(sizes.values())), 1, sizes)
        pinned = {key: sizes['3/0'] for key, sizes in result.items()}
        self.assertEqual(pinned, {
            ('head', False): 13, ('head', True): 14,
            ('ceo', False): 11, ('ceo', True): 12,
            ('sysadmin', False): 11, ('sysadmin', True): 12,
            # The Sites view: unchanged by the tab (tests_fin_d_b3a pins Finance 11 / 13
            # and the CEO 10 / 12; the Head costs what plain Finance costs).
            ('sites head', False): 11, ('sites head', True): 13,
            ('sites ceo', False): 10, ('sites ceo', True): 12,
        })
