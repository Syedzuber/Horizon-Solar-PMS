"""
FIN-D-B5 — Finance links go straight to the Finance dashboard (15 Dec 2026; rulings
Q1 Finance only, Q2 a None entry in both maps meaning "ask get_user_dashboard", Q3 the
same target with the RETIRED_DASHBOARDS_REDIRECT switch off).

WHAT THIS PINS
    Back link    the task drill-down's back link is /finance/ for Finance (it named the
                 retired /dashboard/finance/, one 302 short of the landing); following it
                 opens the page with no redirect hop, switch on or off
    /admin/      AdminAccessMiddleware sends Finance to /finance/ in exactly one hop,
                 switch on or off (it went through /dashboard/finance/ before)
    Unchanged    every other role's back link and /admin/ target is what it was
    Old URLs     /dashboard/finance/ (with or without ?context=) and /landing/ still 302
                 Finance to /finance/; with the switch off /dashboard/finance/ still serves
                 the old page (bookmarks keep working, FIN-D-A T5 points 3 and 4)

The landing URL is written out here, not imported from decorators, so a change to the
constant cannot quietly move what these tests expect.

BD is not pinned in "Unchanged": its back link is a known pre-existing defect (the map's
'BD / Sales' key never matches the stored role 'BD', so it falls back to a page that
refuses BD). Pinning it here would lock the defect in; it is out of this session's scope.

Today is frozen at 9 Nov 2026 by SchedFixture (through DashFixture).

Run with:
    python manage.py test projects.tests_fin_d_b5 --settings=solarpms.test_settings
"""
from django.test import override_settings

from . import views
from .tests_dash_b4 import B4Fixture, _client

LANDING = '/finance/'
DRILL_DOWNS = ('/tasks/due-today/', '/tasks/due-soon/', '/tasks/overdue/')


class FinDB5Fixture(B4Fixture):

    def back_link(self, profile, url=DRILL_DOWNS[0]):
        response = _client(profile).get(url)
        self.assertEqual(response.status_code, 200)
        return response.context['back_url']

    def unchanged_back_links(self):
        """Every role but Finance (and BD, see the module docstring), with the back link
        it had before FIN-D-B5."""
        return ((self.pm, '/dashboard/pm/'), (self.coord, '/dashboard/pm/'),
                (self.ceo, '/dashboard/ceo/'), (self.scm, '/dashboard/scm/'),
                (self.admin, '/dashboard/pm/'), (self.sysadmin, '/dashboard/pm/'),
                (self.se, '/dashboard/site-engineer/'),
                (self.designer, '/dashboard/design/'), (self.head, '/dashboard/design/'))

    def unchanged_admin_targets(self):
        """Every non-Admin role but Finance, with where /admin/ sent it before FIN-D-B5."""
        return ((self.pm, '/dashboard/pm/'), (self.coord, '/dashboard/admin/'),
                (self.ceo, '/dashboard/ceo/'), (self.scm, '/dashboard/scm/'),
                (self.sysadmin, '/dashboard/admin/'),
                (self.se, '/dashboard/site-engineer/'),
                (self.designer, '/dashboard/design/'), (self.head, '/dashboard/design/'),
                (self.bd, '/dashboard/admin/'))


# ---------------------------------------------------------------------------
# 1. The task drill-down back link
# ---------------------------------------------------------------------------

class DrillDownBackLinkTests(FinDB5Fixture):

    def test_finance_back_link_is_the_finance_dashboard_on_every_filter(self):
        for url in DRILL_DOWNS:
            with self.subTest(url=url):
                self.assertEqual(self.back_link(self.finance, url), LANDING)

    def test_following_finance_back_link_takes_no_redirect_hop(self):
        response = _client(self.finance).get(self.back_link(self.finance), follow=True)
        self.assertEqual(response.redirect_chain, [])
        self.assertEqual(response.status_code, 200)

    @override_settings(RETIRED_DASHBOARDS_REDIRECT=False)
    def test_switch_off_finance_back_link_is_still_the_finance_dashboard(self):
        # Q3: the same as Home and login, which never read the switch.
        self.assertEqual(self.back_link(self.finance), LANDING)
        response = _client(self.finance).get(LANDING, follow=True)
        self.assertEqual(response.redirect_chain, [])
        self.assertEqual(response.status_code, 200)

    def test_other_roles_back_links_are_unchanged(self):
        for profile, expected in self.unchanged_back_links():
            with self.subTest(role=profile.role, design_head=profile.is_design_head):
                self.assertEqual(self.back_link(profile), expected)

    @override_settings(RETIRED_DASHBOARDS_REDIRECT=False)
    def test_switch_off_other_roles_back_links_are_unchanged(self):
        for profile, expected in self.unchanged_back_links():
            with self.subTest(role=profile.role, design_head=profile.is_design_head):
                self.assertEqual(self.back_link(profile), expected)

    def test_map_defers_finance_only(self):
        # Q1 + Q2: Finance's entry is None; every other entry is the URL name it was.
        self.assertIsNone(views._ROLE_DASHBOARD['Finance'])
        others = {k: v for k, v in views._ROLE_DASHBOARD.items() if k != 'Finance'}
        self.assertEqual(others, {
            'PM':            'dashboard_pm',
            'Design':        'dashboard_design',
            'SCM':           'dashboard_scm',
            'Site Engineer': 'dashboard_site_engineer',
            'BD / Sales':    'dashboard_bd',
            'CEO':           'dashboard_ceo',
        })


# ---------------------------------------------------------------------------
# 2. /admin/ (solarpms.middleware.AdminAccessMiddleware)
# ---------------------------------------------------------------------------

class AdminRedirectTests(FinDB5Fixture):

    def _assert_one_hop_to_landing(self):
        client = _client(self.finance)
        response = client.get('/admin/')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], LANDING)
        followed = client.get('/admin/', follow=True)
        self.assertEqual(followed.redirect_chain, [(LANDING, 302)])
        self.assertEqual(followed.status_code, 200)

    def test_finance_goes_to_the_finance_dashboard_in_one_hop(self):
        self._assert_one_hop_to_landing()

    @override_settings(RETIRED_DASHBOARDS_REDIRECT=False)
    def test_switch_off_finance_still_goes_to_the_finance_dashboard(self):
        self._assert_one_hop_to_landing()

    def test_other_roles_admin_targets_are_unchanged(self):
        for profile, expected in self.unchanged_admin_targets():
            with self.subTest(role=profile.role, design_head=profile.is_design_head):
                response = _client(profile).get('/admin/')
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response['Location'], expected)

    def test_admin_is_still_let_through_to_django_admin(self):
        # The middleware does not redirect Admin; whatever Django admin answers (its page,
        # or its own login for a non-staff account) stays under /admin/.
        response = _client(self.admin).get('/admin/')
        self.assertTrue(response.status_code == 200
                        or response['Location'].startswith('/admin/'))

    def test_map_defers_finance_only(self):
        from solarpms import middleware
        self.assertIsNone(middleware.ROLE_DASHBOARD['Finance'])
        others = {k: v for k, v in middleware.ROLE_DASHBOARD.items() if k != 'Finance'}
        self.assertEqual(others, {
            'Admin':         '/dashboard/admin/',
            'PM':            '/dashboard/pm/',
            'Site Engineer': '/dashboard/site-engineer/',
            'Design':        '/dashboard/design/',
            'SCM':           '/dashboard/scm/',
            'CEO':           '/dashboard/ceo/',
        })


# ---------------------------------------------------------------------------
# 3. The retired URLs keep working (by design, not changed by B5)
# ---------------------------------------------------------------------------

class RetiredUrlsStillRedirectTests(FinDB5Fixture):

    def test_retired_finance_url_and_landing_still_send_finance_to_its_dashboard(self):
        for url in ('/dashboard/finance/', '/dashboard/finance/?context=residential',
                    '/dashboard/finance/?context=tenders', '/landing/'):
            with self.subTest(url=url):
                response = _client(self.finance).get(url)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response['Location'], LANDING)

    @override_settings(RETIRED_DASHBOARDS_REDIRECT=False)
    def test_switch_off_retired_finance_url_still_serves_the_old_page(self):
        response = _client(self.finance).get('/dashboard/finance/')
        self.assertEqual(response.status_code, 200)
