"""
FIN-D-B4b — the CAPEX page for Finance (/finance/capex/) (Zuber, 14-15 Dec 2026: FIN-D D7,
D23, O3; B4b pre-flight answers 1-5).

WHAT THIS PINS
    Access      Finance (the Head included), CEO, Admin, System Admin 200; other roles
                403; inactive profile or login 403; anonymous to login; POST 405; never
                cached.
    Scope       test, deleted and Cancelled CAPEX sites and other types never listed;
                Draft only under "All", with a grey Draft pill; "In execution" is the
                default and equals the dashboard CAPEX card's count; ordered by project id.
    Fields      kW, PM, dates and contract value as the row draws them; "No PM" and "—"
                for empty fields; activation shown as the IST date.
    Contract    shown only where permissions.user_can_see_contract_value allows.
    D7          the fixed note under the title; no money figure but the contract value.
    Read only   no form at all in the page's own markup.
    Dashboard   the CAPEX card's "Open CAPEX sites" opens this page; the link is listed.
    Queries     fixed at 3 / 30 sites, as Finance, Head and CEO.

Run with:
    python manage.py test projects.tests_fin_d_b4b --settings=solarpms.test_settings
"""
import datetime
from decimal import Decimal
from unittest import mock

from django.db import connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse

from .models import Project
from .tests_finance_head_page import PageFixture
from .views_finance_capex import CAPEX_PAGE_NOTE

URL = '/finance/capex/'
DASHBOARD_URL = '/finance/'
D7_NOTE = ('CAPEX money is not tracked in PMS yet: payment milestones are not defined and '
           'payment requests are not raised for CAPEX.')
UTC = datetime.timezone.utc


class B4bFixture(PageFixture):

    def csite(self, **fields):
        """A live CAPEX site (the fixture's PM unless `assigned_pm` is given, activated 10
        days ago, Delhi). The base builder always passes its PM, so another PM (or None)
        is written after the insert."""
        pm = fields.pop('assigned_pm', self.pm)
        site = self.site(project_type='CAPEX', **fields)
        if pm != self.pm:
            Project.objects.filter(pk=site.pk).update(assigned_pm=pm)
            site.refresh_from_db()
        return site

    def get(self, profile=None, query=''):
        return self.client_for(profile or self.finance).get(URL + query)

    def ctx(self, profile=None, query=''):
        response = self.get(profile, query)
        self.assertEqual(response.status_code, 200)
        return response.context

    def html(self, profile=None, query=''):
        return self.get(profile, query).content.decode()

    def page_markup(self, profile=None, query=''):
        """The page's own markup: its wrapper to its end marker. base.html draws the
        logout form before it and a task modal form after it on every page."""
        html = self.html(profile, query)
        self.assertIn('<!-- /finance-capex -->', html)
        return html.split('id="finance-capex"', 1)[1].split('<!-- /finance-capex -->', 1)[0]

    def rows(self, profile=None, query=''):
        return {r.project.project_id: r for r in self.ctx(profile, query)['rows']}

    def site_markup(self, html, project_id):
        return html.split(f'data-site="{project_id}"', 1)[1].split('data-site=', 1)[0]


# ---------------------------------------------------------------------------
# Access (O3)
# ---------------------------------------------------------------------------

class AccessTests(B4bFixture):

    def test_the_url(self):
        self.assertEqual(resolve(URL).url_name, 'finance_capex')
        self.assertEqual(reverse('finance_capex'), URL)

    def test_finance_head_ceo_admin_and_system_admin_open_it(self):
        for profile in (self.finance, self.head, self.ceo, self.admin, self.sysadmin):
            with self.subTest(role=profile.role, user=profile.user.username):
                self.assertEqual(self.get(profile).status_code, 200)

    def test_every_other_role_is_refused(self):
        for profile in (self.pm, self.scm, self.bd, self.coord, self.se, self.designer):
            with self.subTest(role=profile.role):
                self.assertEqual(self.get(profile).status_code, 403)

    def test_an_inactive_profile_or_login_is_refused(self):
        self.finance.is_active = False
        self.finance.save()
        self.assertEqual(self.get(self.finance).status_code, 403)
        # A deactivated login cannot log in at all: the login redirect.
        self.ceo.user.is_active = False
        self.ceo.user.save()
        self.assertEqual(self.get(self.ceo).status_code, 302)

    def test_anonymous_goes_to_login(self):
        response = Client().get(URL)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response['Location'])

    def test_get_only_and_never_cached(self):
        self.assertEqual(self.client_for(self.finance).post(URL).status_code, 405)
        self.assertIn('no-cache', self.get(self.finance)['Cache-Control'])

    def test_header_back_link_per_audience(self):
        # Finance goes back to its dashboard; CEO, whom that dashboard refuses, to their
        # own landing page with a plain "Finance" crumb (the Residential page's rule).
        ctx = self.ctx(self.finance)
        self.assertEqual((ctx['back_href'], ctx['dashboard_href']),
                         (DASHBOARD_URL, DASHBOARD_URL))
        ctx = self.ctx(self.ceo)
        self.assertEqual(ctx['dashboard_href'], '')
        self.assertNotEqual(ctx['back_href'], DASHBOARD_URL)


# ---------------------------------------------------------------------------
# Scope (D23) and chips
# ---------------------------------------------------------------------------

class ScopeTests(B4bFixture):

    def test_test_deleted_cancelled_and_other_types_never_listed(self):
        live = self.csite()
        hidden = [self.csite(is_test=True), self.csite(is_deleted=True),
                  self.csite(status='Cancelled'), self.site(),
                  self.site(project_type='OPEX')]
        for chip in ('', '?chip=all'):
            with self.subTest(chip=chip):
                self.assertEqual(set(self.rows(query=chip)), {live.project_id})
                html = self.html(query=chip)
                for s in hidden:
                    self.assertNotIn(f'data-site="{s.project_id}"', html)

    def test_draft_only_under_all_with_a_grey_pill(self):
        active = self.csite()
        draft = self.csite(status='Draft', activated_at=None)
        self.assertEqual(set(self.rows()), {active.project_id})
        rows = self.rows(query='?chip=all')
        self.assertEqual(set(rows), {active.project_id, draft.project_id})
        self.assertEqual((rows[draft.project_id].draft, rows[draft.project_id].tone),
                         (True, 'mut'))
        html = self.html(query='?chip=all')
        self.assertIn('<span class="pill mut" data-pill>Draft</span>',
                      self.site_markup(html, draft.project_id))
        self.assertIn('<span class="pill info" data-pill>Active</span>',
                      self.site_markup(html, active.project_id))

    def test_chips_default_counts_and_a_bad_chip(self):
        self.csite()
        self.csite(status='In Progress')
        self.csite(status='On Hold')
        self.csite(status='Commissioned')
        self.csite(status='Draft')
        ctx = self.ctx()
        self.assertEqual(ctx['chip'], 'execution')
        self.assertEqual([(c['key'], c['label'], c['count'], c['active'], c['href'])
                          for c in ctx['chips']],
                         [('execution', 'In execution', 4, True, URL),
                          ('all', 'All', 5, False, URL + '?chip=all')])
        self.assertEqual(self.ctx(query='?chip=bogus')['chip'], 'execution')
        self.assertIn('4 sites in execution (+ 1 Draft)', self.html())

    def test_in_execution_equals_the_dashboard_card(self):
        for status in ('Active', 'In Progress', 'On Hold', 'Commissioned', 'Draft',
                       'Cancelled'):
            self.csite(status=status)
        self.csite(is_test=True)
        self.csite(is_deleted=True)
        cards = {t['key']: t for t in
                 self.client_for(self.finance).get(DASHBOARD_URL).context['type_cards']}
        self.assertEqual(cards['capex']['big'], self.ctx()['count'])
        self.assertEqual(self.ctx()['count'], 4)

    def test_ordered_by_project_id(self):
        made = [self.csite() for _ in range(3)]
        # Created out of order on purpose: the list follows the id, not the insert.
        made[0].project_id, made[2].project_id = 'FW-Z99', 'FW-A00'
        made[0].save()
        made[2].save()
        self.assertEqual(list(self.rows()), sorted(p.project_id for p in made))

    def test_empty_states(self):
        self.assertIn('No CAPEX site in execution.', self.html())
        self.assertIn('No live CAPEX site.', self.html(query='?chip=all'))
        self.csite(status='Draft')
        self.assertIn('No CAPEX site in execution.', self.html())


# ---------------------------------------------------------------------------
# Fields
# ---------------------------------------------------------------------------

class FieldTests(B4bFixture):

    def test_a_full_row(self):
        site = self.csite(dc_capacity_kw=Decimal('180.00'), ac_capacity_kw=Decimal('150.50'),
                          contract_value=Decimal('18000000'),
                          target_commissioning_date=datetime.date(2026, 12, 31),
                          activated_at=datetime.datetime(2026, 11, 5, 10, 1, tzinfo=UTC))
        r = self.rows()[site.project_id]
        self.assertEqual((r.dc_text, r.ac_text), ('180 kW', '150.5 kW'))
        self.assertEqual(r.pm_text, 'Fw_Pm')
        self.assertEqual((r.activated_text, r.target_text), ('5 Nov 2026', '31 Dec 2026'))
        self.assertEqual(r.contract_text, '₹1,80,00,000')
        self.assertEqual(r.href, reverse('project_overview', args=[site.project_id]))
        row = self.site_markup(self.html(), site.project_id)
        for text in (site.customer_name, 'Delhi', '180 kW / 150.5 kW', 'Fw_Pm', '5 Nov 2026',
                     '31 Dec 2026', '₹1,80,00,000', 'Open site page',
                     f'href="/projects/{site.project_id}/'):
            with self.subTest(text=text):
                self.assertIn(text, row)

    def test_activation_is_the_ist_date(self):
        # 20:00 UTC on 4 Nov is 01:30 IST on 5 Nov: the row shows 5 Nov.
        site = self.csite(activated_at=datetime.datetime(2026, 11, 4, 20, 0, tzinfo=UTC))
        self.assertEqual(self.rows()[site.project_id].activated_text, '5 Nov 2026')

    def test_empty_fields_read_no_pm_and_a_dash(self):
        site = self.csite(assigned_pm=None, activated_at=None)
        r = self.rows()[site.project_id]
        self.assertEqual((r.pm_text, r.dc_text, r.ac_text, r.activated_text, r.target_text,
                          r.contract_text), ('No PM', '—', '—', '—', '—', '—'))
        row = self.site_markup(self.html(), site.project_id)
        self.assertIn('No PM', row)
        self.assertIn('— / —', row)


# ---------------------------------------------------------------------------
# Contract value (R12) and D7
# ---------------------------------------------------------------------------

class ContractValueTests(B4bFixture):

    def test_shown_to_every_viewer_the_gate_admits(self):
        site = self.csite(contract_value=Decimal('500000'))
        for profile in (self.finance, self.head, self.ceo, self.admin, self.sysadmin):
            with self.subTest(role=profile.role, user=profile.user.username):
                self.assertIn('₹5,00,000', self.site_markup(self.html(profile),
                                                             site.project_id))

    def test_hidden_where_the_gate_refuses(self):
        site = self.csite(contract_value=Decimal('500000'))
        with mock.patch('projects.views_finance_capex.user_can_see_contract_value',
                        return_value=False) as gate:
            ctx = self.ctx()
            html = self.html()
        gate.assert_called()
        r = {r.project.project_id: r for r in ctx['rows']}[site.project_id]
        self.assertEqual((r.contract_shown, r.contract_text), (False, ''))
        self.assertFalse(ctx['contract_column'])
        self.assertNotIn('₹5,00,000', html)
        self.assertNotIn('Contract value', html)

    def test_the_gate_is_asked_per_site(self):
        a = self.csite(contract_value=Decimal('100'))
        b = self.csite(contract_value=Decimal('200'))
        with mock.patch('projects.views_finance_capex.user_can_see_contract_value',
                        side_effect=lambda user, project: project.pk == a.pk):
            ctx = self.ctx()
            html = self.html()
        rows = {r.project.project_id: r for r in ctx['rows']}
        self.assertTrue(ctx['contract_column'])
        self.assertIn('₹100', self.site_markup(html, a.project_id))
        self.assertNotIn('₹200', self.site_markup(html, b.project_id))
        self.assertFalse(rows[b.project_id].contract_shown)


class D7Tests(B4bFixture):

    def test_the_note_is_under_the_title(self):
        self.assertEqual(CAPEX_PAGE_NOTE, D7_NOTE)
        page = self.page_markup()
        self.assertIn(f'<p class="cx-note" data-capex-note>{D7_NOTE}</p>', page)
        self.assertLess(page.index('<h1>CAPEX sites</h1>'), page.index('data-capex-note'))

    def test_no_money_figure_but_the_contract_value(self):
        # A CAPEX payment exists: the page still shows none of it.
        site = self.csite(contract_value=None)
        self.pay(sites=[site], ptype='CAPEX', amount='75000')
        page = self.page_markup()
        self.assertNotIn('₹', page)
        for words in ('Paid', 'To pay', 'Awaiting approval', 'Milestone', 'Received'):
            with self.subTest(words=words):
                self.assertNotIn(words, page)

    def test_read_only_no_form(self):
        self.csite()
        for profile in (self.finance, self.head, self.ceo):
            with self.subTest(user=profile.user.username):
                page = self.page_markup(profile, '?chip=all').lower()
                self.assertNotIn('<form', page)
                self.assertNotIn('method="post"', page)


# ---------------------------------------------------------------------------
# The dashboard's CAPEX card and link
# ---------------------------------------------------------------------------

class DashboardTests(B4bFixture):

    def test_the_card_opens_this_page_and_the_link_is_listed(self):
        self.csite()
        response = self.client_for(self.finance).get(DASHBOARD_URL)
        cards = {t['key']: t for t in response.context['type_cards']}
        self.assertEqual((cards['capex']['button'], cards['capex']['href']),
                         ('Open CAPEX sites', URL))
        html = response.content.decode()
        card = html.split('data-type-card="capex"', 1)[1].split('data-type-card=', 1)[0]
        self.assertIn(f'<a class="fd-btn" href="{URL}" data-button>Open CAPEX sites</a>', card)
        links = [link for g in response.context['groups'] for link in g['links']]
        capex = [link for link in links if link['label'] == 'CAPEX sites']
        self.assertEqual([link['href'] for link in capex], [URL])
        self.assertEqual(self.client_for(self.finance).get(URL).status_code, 200)


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------

class QueryCountTests(B4bFixture):

    def build(self, n_sites):
        for i in range(n_sites):
            self.csite(contract_value=Decimal('1000') if i % 2 else None,
                       assigned_pm=self.pm if i % 3 else None)
        self.csite(status='Draft')

    def count(self, profile, query):
        client = self.client_for(profile)
        with CaptureQueriesContext(connection) as ctx:
            response = client.get(URL + query)
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries)

    def test_fixed_across_sizes(self):
        results = {}
        for n_sites in (3, 30):
            # Each size is built and measured inside a savepoint, then undone.
            sp = transaction.savepoint()
            self.build(n_sites)
            for name, profile in (('finance', self.finance), ('head', self.head),
                                  ('ceo', self.ceo)):
                for query in ('', '?chip=all'):
                    results.setdefault((name, query), []).append(self.count(profile, query))
            transaction.savepoint_rollback(sp)
        print('\nFIN-D-B4b queries: ' + ', '.join(
            f'{name} {query or "default"}={counts}'
            for (name, query), counts in sorted(results.items())))
        for key, counts in results.items():
            with self.subTest(view=key):
                self.assertEqual(len(set(counts)), 1, f'{key}: {counts}')
        # The pinned totals, session and user reads included, measured 15 Dec 2026: the
        # page's one query plus base.html's; Finance has one more there than CEO (base.html's
        # design-deputy check, as on the Residential page).
        pinned = {('finance', ''): 6, ('finance', '?chip=all'): 6,
                  ('head', ''): 6, ('head', '?chip=all'): 6,
                  ('ceo', ''): 5, ('ceo', '?chip=all'): 5}
        self.assertEqual({key: counts[0] for key, counts in results.items()}, pinned)
