"""BD-1b — the PM side may set the site BD on sites they manage (ruling BD8, 10 Dec 2026).

Rule under test (permissions.user_can_set_site_bd_on):
* CEO, Admin, System Admin: any site, as before (user_can_set_site_bd, the company-wide
  rule the backfill's --actor still uses).
* The assigned PM and active Coordinators (user_can_manage_project): on sites they manage,
  with the same pencil and powers — set, change, clear — through the same logged writer.
* Refused: a PM or Coordinator of another site, a PM who sees the site only as its QA/QC
  engineer, a deactivated Coordinator (profile off: 403; login off: Django logs them out,
  302 to login), BD, SE, Finance, SCM.
* Scope is unchanged: tender, test and Cancelled sites are 404 for a PM as for Admin.

Fixture: tests_site_bd.SiteBdBase — every site has sb_pm as assigned PM and sb_pc as
Coordinator, the same shape the FIN-M-B5-1 tests use.

Run with:
    python manage.py test projects.tests_site_bd_pm --settings=solarpms.test_settings
"""
from decimal import Decimal

from django.contrib.auth.models import AnonymousUser, User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .models import Project, ProjectPhase, SiteQaqcAssignment, Task
from .permissions import (
    user_can_manage_project, user_can_set_site_bd, user_can_set_site_bd_on,
)
from .tests_site_bd import SiteBdBase, _bd_pill, _client, _profile


class PmSideBase(SiteBdBase):
    """SiteBdBase plus the people BD-1b is about."""

    def setUp(self):
        super().setUp()
        self.pm_other = _profile('sb_pm_other', 'PM')            # manages another site only
        self.pc_off = _profile('sb_pc_off', 'Project Coordinator', active=False)
        self.pc_nologin = _profile('sb_pc_nl', 'Project Coordinator', login_active=False)
        self.se = _profile('sb_se', 'Site Engineer')
        self.qaqc_pm = _profile('sb_qaqc_pm', 'PM')              # QA/QC engineer only

    def set_url(self, project):
        return reverse('project_set_bd', args=[project.project_id])

    def post(self, profile, project, bd, expected=''):
        return _client(profile).post(self.set_url(project), {
            'bd': '' if bd is None else bd.pk,
            'expected_bd': expected,
        })

    def overview(self, profile, project):
        return _client(profile).get(reverse('project_overview', args=[project.project_id]))

    def assert_refused(self, profile, project, status=403):
        """GET and a hand-made POST both get `status`; nothing is written or logged."""
        client = _client(profile)
        self.assertEqual(client.get(self.set_url(project)).status_code, status)
        response = client.post(self.set_url(project), {'bd': self.bd1.pk, 'expected_bd': ''})
        self.assertEqual(response.status_code, status)
        project.refresh_from_db()
        self.assertIsNone(project.bd)
        self.assertEqual(self.bd_logs(project), [])


# ---------------------------------------------------------------------------
# The PM side on a site they manage
# ---------------------------------------------------------------------------

class PmSideSetsBdTests(PmSideBase):

    def test_pm_and_coordinator_see_the_pencil(self):
        for profile in (self.pm, self.pc):
            with self.subTest(role=profile.role):
                project = self.site()
                response = self.overview(profile, project)
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                self.assertIn(self.set_url(project), _bd_pill(html))
                self.assertIn('id="bdEditModal"', html)

    def test_pm_and_coordinator_open_the_modal_body(self):
        for profile in (self.pm, self.pc):
            with self.subTest(role=profile.role):
                project = self.site(bd=self.bd1)
                response = _client(profile).get(self.set_url(project))
                self.assertEqual(response.status_code, 200)
                self.assertIn(f'name="expected_bd" value="{self.bd1.pk}"',
                              response.content.decode())

    def test_pm_and_coordinator_set_change_and_clear_logged_old_to_new(self):
        for actor in (self.pm, self.pc):
            with self.subTest(role=actor.role):
                project = self.site()
                response = self.post(actor, project, self.bd1)
                self.assertRedirects(response, reverse('project_overview',
                                                       args=[project.project_id]),
                                     fetch_redirect_response=False)
                project.refresh_from_db()
                self.assertEqual(project.bd, self.bd1)

                self.post(actor, project, self.bd2, expected=self.bd1.pk)
                project.refresh_from_db()
                self.assertEqual(project.bd, self.bd2)

                self.post(actor, project, None, expected=self.bd2.pk)
                project.refresh_from_db()
                self.assertIsNone(project.bd)

                # The existing writer's lines, naming the PM side as actor.
                self.assertEqual(self.bd_logs(project), [
                    ('BD: blank → Sb_Bd1 Test', actor.pk),
                    ('BD: Sb_Bd1 Test → Sb_Bd2 Test', actor.pk),
                    ('BD: Sb_Bd2 Test → blank', actor.pk),
                ])

    def test_a_stale_form_is_refused_for_the_pm(self):
        project = self.site(bd=self.bd2)       # someone set bd2 after the form showed blank
        self.post(self.pm, project, self.bd1, expected='')
        project.refresh_from_db()
        self.assertEqual(project.bd, self.bd2)
        self.assertEqual(self.bd_logs(project), [])


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------

class PmSideRefusalTests(PmSideBase):

    def test_pm_of_another_site_has_no_pencil_and_gets_403(self):
        project = self.site()                  # sb_pm's site, not sb_pm_other's
        Project.objects.create(                # the site sb_pm_other does manage
            customer_name='Other', status='Active', project_type='Residential',
            customer_phone='9876543210', site_address='2 Sun Road', city='Lucknow',
            state='Uttar Pradesh', dc_capacity_kw=Decimal('5.00'),
            assigned_pm=self.pm_other, cascade_scheduling=False)
        self.assertNotIn(self.set_url(project),
                         self.overview(self.pm_other, project).content.decode())
        self.assert_refused(self.pm_other, project)

    def test_qaqc_only_pm_has_no_pencil_and_gets_403(self):
        """CL-I: a PM named as a site's QA/QC engineer gets what a Site Engineer gets
        there, not management. QA/QC rows exist on OPEX sites only, where there is no BD
        line at all; the role check runs before the scope check, so this person gets 403,
        not the 404 an allowed setter would get."""
        project = self.site(project_type='OPEX')
        SiteQaqcAssignment.objects.create(project=project, engineer=self.qaqc_pm,
                                          assigned_by=self.pm)
        response = self.overview(self.qaqc_pm, project)
        self.assertEqual(response.status_code, 200)      # they do see the site
        html = response.content.decode()
        self.assertNotIn(self.set_url(project), html)
        self.assertNotIn('id="bdEditModal"', html)
        self.assert_refused(self.qaqc_pm, project)
        self.assertFalse(user_can_set_site_bd_on(self.qaqc_pm.user, project))

    def test_qaqc_only_pm_is_refused_by_the_helper_on_a_residential_site_too(self):
        """A hand-made row on a Residential site (the writer refuses one) still grants no
        BD choice: the QA/QC seat is not a management seat."""
        project = self.site()
        SiteQaqcAssignment.objects.create(project=project, engineer=self.qaqc_pm,
                                          assigned_by=self.pm)
        self.assertFalse(user_can_set_site_bd_on(self.qaqc_pm.user, project))
        self.assert_refused(self.qaqc_pm, project)

    def test_coordinator_with_profile_deactivated_gets_403(self):
        project = self.site()
        project.coordinators.add(self.pc_off)
        # The management helper alone would let them through (logged in SECONDARY_FINDINGS).
        self.assertTrue(user_can_manage_project(self.pc_off.user, project))
        self.assertFalse(user_can_set_site_bd_on(self.pc_off.user, project))
        self.assertFalse(user_can_set_site_bd_on(self.pc_off.user, project, can_manage=True))
        self.assert_refused(self.pc_off, project, status=403)

    def test_coordinator_with_login_switched_off_is_logged_out_302(self):
        project = self.site()
        project.coordinators.add(self.pc_nologin)
        self.assertFalse(user_can_set_site_bd_on(self.pc_nologin.user, project))
        client = _client(self.pc_nologin)
        response = client.post(self.set_url(project), {'bd': self.bd1.pk, 'expected_bd': ''})
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(reverse('project_overview', args=[project.project_id]),
                         response['Location'])
        self.assertEqual(client.get(self.set_url(project)).status_code, 302)
        project.refresh_from_db()
        self.assertIsNone(project.bd)
        self.assertEqual(self.bd_logs(project), [])

    def test_bd_se_finance_and_scm_have_no_pencil_and_get_403(self):
        project = self.site()
        # The SE sees the site through a held task, so the overview opens for them too.
        phase = ProjectPhase.objects.create(project=project, phase_name='Install',
                                            phase_order=1)
        Task.objects.create(phase=phase, task_name='Install', task_order=1,
                            assigned_role=Task.SITE_ENGINEER, assigned_to=self.se)
        for profile in (self.bd1, self.se, self.finance, self.scm):
            with self.subTest(role=profile.role):
                response = self.overview(profile, project)
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                self.assertTrue(_bd_pill(html))          # the line itself is shown
                self.assertNotIn(self.set_url(project), html)
                self.assertNotIn('id="bdEditModal"', html)
                self.assert_refused(profile, project)

    def test_tender_test_and_cancelled_sites_are_404_for_the_pm_as_for_admin(self):
        for label, project in (('tender', self.site(project_type='OPEX')),
                               ('test', self.site(is_test=True)),
                               ('cancelled', self.site(status='Cancelled'))):
            for actor in (self.pm, self.pc, self.admin):
                with self.subTest(site=label, role=actor.role):
                    self.assert_refused(actor, project, status=404)


# ---------------------------------------------------------------------------
# The helper itself
# ---------------------------------------------------------------------------

class HelperTests(PmSideBase):

    def test_administrators_unchanged_on_any_site(self):
        project = self.site()                  # managed by sb_pm / sb_pc, not by them
        for profile in (self.ceo, self.admin, self.sysadmin):
            with self.subTest(role=profile.role):
                self.assertTrue(user_can_set_site_bd_on(profile.user, project))
                self.assertTrue(user_can_set_site_bd_on(profile.user, project,
                                                        can_manage=False))

    def test_company_wide_rule_is_unchanged(self):
        """The backfill's --actor asks user_can_set_site_bd: the PM side stays out."""
        for profile in (self.pm, self.pc):
            with self.subTest(role=profile.role):
                self.assertFalse(user_can_set_site_bd(profile.user))
                self.assertTrue(user_can_set_site_bd_on(profile.user, self.site()))

    def test_can_manage_passed_in_or_worked_out_gives_the_same_answer(self):
        mine = self.site()
        other = Project.objects.create(
            customer_name='Other', status='Active', project_type='Residential',
            customer_phone='9876543210', site_address='2 Sun Road', city='Lucknow',
            state='Uttar Pradesh', dc_capacity_kw=Decimal('5.00'),
            assigned_pm=self.pm_other, cascade_scheduling=False)
        mine.coordinators.add(self.pc_off)
        people = (self.ceo, self.admin, self.sysadmin, self.pm, self.pc, self.pm_other,
                  self.pc_off, self.pc_nologin, self.bd1, self.se, self.finance, self.scm,
                  self.qaqc_pm)
        expected_true = {(self.pm.pk, mine.pk), (self.pc.pk, mine.pk),
                         (self.pm_other.pk, other.pk)}
        for project in (mine, other):
            for profile in people:
                with self.subTest(site=project.customer_name, user=profile.user.username):
                    user = profile.user
                    worked_out = user_can_set_site_bd_on(user, project)
                    passed_in = user_can_set_site_bd_on(
                        user, project, can_manage=user_can_manage_project(user, project))
                    self.assertEqual(worked_out, passed_in)
                    admin = profile.role in ('CEO', 'Admin', 'System Admin')
                    self.assertEqual(worked_out,
                                     admin or (profile.pk, project.pk) in expected_true)

    def test_anonymous_and_no_project_are_refused(self):
        self.assertFalse(user_can_set_site_bd_on(AnonymousUser(), self.site()))
        self.assertFalse(user_can_set_site_bd_on(self.admin.user, None))

    def test_no_query_when_can_manage_is_passed_in(self):
        project = self.site()
        for profile in (self.pc, self.finance, self.admin):
            user = User.objects.select_related('profile').get(pk=profile.user.pk)
            with self.subTest(role=profile.role), self.assertNumQueries(0):
                user_can_set_site_bd_on(user, project, can_manage=False)


# ---------------------------------------------------------------------------
# Overview query count
# ---------------------------------------------------------------------------

class OverviewQueryCountTests(TestCase):
    """The pencil costs no query for anyone: the overview passes its own
    user_can_manage_project answer (is_assigned_pm) in as can_manage. Numbers measured on
    57770aa (before BD-1b) with this same fixture, and equal after it. Each is one more
    than tests_site_bd.OverviewQueryCountTests.BEFORE because this site has a Coordinator,
    whom the header lists.

    -1 since CX-B3 for those who may record a handover (the PM, the Coordinator, Admin):
    a handover needs a Completed site (P3), so on this Active site the card no longer
    reads the open punch count. The others never read it and are unchanged."""

    BEFORE = {'PM': 41, 'Project Coordinator': 48, 'Admin': 36, 'CEO': 37,
              'Finance': 37, 'BD': 37}

    def test_overview_query_count_unchanged(self):
        roles = {r: _profile(f'bq_{i}', r) for i, r in enumerate(self.BEFORE)}
        for role, expected in self.BEFORE.items():
            for bd in (None, roles['BD']):
                with self.subTest(role=role, bd=bool(bd)):
                    project = Project.objects.create(
                        customer_name='X', status='Active', project_type='Residential',
                        customer_phone='9876543210', site_address='a', city='Lucknow',
                        state='UP', dc_capacity_kw=Decimal('5'), assigned_pm=roles['PM'],
                        cascade_scheduling=False, bd=bd)
                    project.coordinators.add(roles['Project Coordinator'])
                    phase = ProjectPhase.objects.create(project=project, phase_name='I',
                                                        phase_order=1)
                    Task.objects.create(phase=phase, task_name='T', task_order=1,
                                        assigned_role=Task.PM, assigned_to=roles['PM'])
                    client = _client(roles[role])
                    url = reverse('project_overview', args=[project.project_id])
                    client.get(url)  # warm-up, as in the measurement
                    with CaptureQueriesContext(connection) as ctx:
                        self.assertEqual(client.get(url).status_code, 200)
                    self.assertEqual(len(ctx.captured_queries), expected)
