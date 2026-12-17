"""BD-1 — the BD home lists only the BD's own Residential sites; giving a site's OCR task
to a BD fills the site's BD.

Rulings (9 Dec 2026):
* BD1: BD home = Residential sites, not deleted, status Active / In Progress, where the
  user is the site BD (Project.bd) OR holds any task. Tender (OPEX/RESCO) and CAPEX
  sites never appear. Tiles count the same set.
* BD2: dashboard list only — who may open a project page is unchanged.
* BD4: assigning the OCR task ("OCR, Documentation & Verification") to an active BD on
  a site with no BD sets the BD through set_site_bd(), logged "BD: blank → name (OCR
  task assigned)" with the assigner. Never overwrites; unassign / reassign never
  change it. Real changes only (Q3); the writer's own scope, so test and Cancelled
  sites are skipped too (Q4).

Assignment paths that can put an OCR task on a BD, both covered here: task_assign (the
PM's assign modal) and TaskAdmin.save_model (Django admin). Every other path either
never targets a BD or goes through assign_task_to(), which is tested directly too.

Run with:
    python manage.py test projects.tests_bd_scope --settings=solarpms.test_settings
"""
from django.contrib import admin as django_admin
from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .models import Issue, PaymentMilestone, ProjectPhase, Task
from .permissions import sites_visible_on_bd_dashboard, user_can_view_project
from .tests_site_bd import SiteBdBase, _client
from .utils import assign_task_to


class BdScopeBase(SiteBdBase):
    """SiteBdBase's people and site builder, plus one ordinary (non-OCR) task builder."""

    def held_task(self, project, assignee, *, status=Task.NOT_STARTED, name='Site survey'):
        """A non-OCR task on `project` held by `assignee`."""
        phase = (ProjectPhase.objects.filter(project=project).first()
                 or ProjectPhase.objects.create(project=project, phase_name='Execution',
                                                phase_order=2))
        return Task.objects.create(phase=phase, task_name=name, task_order=99,
                                   assigned_role=Task.BD, assigned_to=assignee,
                                   status=status)

    def visible(self, profile):
        return set(sites_visible_on_bd_dashboard(profile.user).values_list('pk', flat=True))

    def dashboard(self, profile):
        response = _client(profile).get(reverse('dashboard_bd'))
        self.assertEqual(response.status_code, 200)
        return response


# ---------------------------------------------------------------------------
# BD1 — who sees which site
# ---------------------------------------------------------------------------

class ScopeTests(BdScopeBase):

    def test_site_where_she_is_bd(self):
        site = self.site(bd=self.bd1)
        self.assertEqual(self.visible(self.bd1), {site.pk})

    def test_site_where_she_holds_only_a_task(self):
        site = self.site()
        self.held_task(site, self.bd1)
        self.assertEqual(self.visible(self.bd1), {site.pk})

    def test_done_and_not_applicable_tasks_count_too(self):
        done = self.site()
        self.held_task(done, self.bd1, status=Task.DONE)
        na = self.site()
        Task.objects.filter(pk=self.held_task(na, self.bd1).pk).update(is_not_applicable=True)
        self.assertEqual(self.visible(self.bd1), {done.pk, na.pk})

    def test_residential_site_with_neither_is_hidden(self):
        self.site(bd=self.bd2)
        self.assertEqual(self.visible(self.bd1), set())

    def test_resco_site_where_she_holds_a_task_is_hidden(self):
        site = self.site(project_type='OPEX')
        self.held_task(site, self.bd1)
        self.assertEqual(self.visible(self.bd1), set())

    def test_capex_site_is_hidden(self):
        site = self.site(project_type='CAPEX')
        self.held_task(site, self.bd1)
        self.assertEqual(self.visible(self.bd1), set())

    def test_deleted_site_is_hidden(self):
        site = self.site(bd=self.bd1, is_deleted=True)
        self.held_task(site, self.bd1)
        self.assertEqual(self.visible(self.bd1), set())

    def test_site_outside_the_status_filter_is_hidden(self):
        # CX-B2: BD home reads the work-open set, so a Completed site (stored
        # 'Commissioned') and an On Hold site stay; Draft and Cancelled are hidden.
        for status in ('Draft', 'Cancelled'):
            self.site(bd=self.bd1, status=status)
        kept = {self.site(bd=self.bd1, status=status).pk
                for status in ('In Progress', 'Commissioned', 'On Hold')}
        self.assertEqual(self.visible(self.bd1), kept)

    def test_test_site_stays_listed_as_before(self):
        """Ruling Q4: is_test sites were on the list before BD-1 and stay."""
        site = self.site(bd=self.bd1, is_test=True)
        self.assertEqual(self.visible(self.bd1), {site.pk})

    def test_two_bds_on_one_site_both_see_it_once(self):
        site = self.site(bd=self.bd1)
        self.held_task(site, self.bd2)
        self.held_task(site, self.bd1, name='Second task')
        self.assertEqual(list(sites_visible_on_bd_dashboard(self.bd1.user)
                              .values_list('pk', flat=True)), [site.pk])
        self.assertEqual(self.visible(self.bd2), {site.pk})

    def test_page_lists_exactly_the_helper_set(self):
        mine = self.site(bd=self.bd1)
        held = self.site()
        self.held_task(held, self.bd1)
        tender = self.site(project_type='OPEX')
        self.held_task(tender, self.bd1)
        self.site()  # nobody's
        rows = self.dashboard(self.bd1).context['project_rows']
        self.assertEqual({r['project'].pk for r in rows}, {mine.pk, held.pk})

    def test_empty_list_wording(self):
        self.site(project_type='OPEX')
        response = self.dashboard(self.bd1)
        self.assertEqual(response.context['project_rows'], [])
        self.assertContains(response, 'No Residential sites assigned to you right now.')


# ---------------------------------------------------------------------------
# BD1 — the tiles count the same set
# ---------------------------------------------------------------------------

class TileTests(BdScopeBase):

    def blocked(self, project):
        Issue.objects.create(project=project, title='Roof access', raised_by=self.pm)

    def invoiced(self, project, name):
        PaymentMilestone.objects.create(project=project, milestone_name=name,
                                        status=PaymentMilestone.INVOICED, created_by=self.pm)

    def test_tiles_count_only_the_visible_sites(self):
        mine = self.site(bd=self.bd1)
        self.blocked(mine)
        self.invoiced(mine, 'M1')
        self.invoiced(mine, 'M2')
        held = self.site()
        self.held_task(held, self.bd1)
        self.invoiced(held, 'M1')
        # Outside the set: each would move a tile if it were counted.
        other = self.site(bd=self.bd2)
        self.blocked(other)
        self.invoiced(other, 'M1')
        tender = self.site(project_type='OPEX')
        self.held_task(tender, self.bd1)
        self.blocked(tender)
        self.invoiced(tender, 'M1')

        ctx = self.dashboard(self.bd1).context
        rows = ctx['project_rows']
        self.assertEqual(len(rows), 2)
        self.assertEqual(ctx['total_blocked_projects'], 1)
        self.assertEqual(ctx['total_milestones_awaiting'], 3)
        self.assertEqual(ctx['total_orc_overdue'], 0)
        # And they are exactly the sums over the rows the page lists.
        self.assertEqual(ctx['total_blocked_projects'],
                         sum(1 for r in rows if r['blocked_issue_count'] > 0))
        self.assertEqual(ctx['total_milestones_awaiting'],
                         sum(r['milestones_awaiting'] for r in rows))


# ---------------------------------------------------------------------------
# Query count — fixed, whatever the number of sites
# ---------------------------------------------------------------------------

class QueryCountTests(BdScopeBase):

    def sites_with_work(self, n):
        for i in range(n):
            site = self.site(bd=self.bd1 if i % 2 else None)
            self.held_task(site, self.bd1)
            PaymentMilestone.objects.create(project=site, milestone_name='M1',
                                            created_by=self.pm)

    def count_for_page(self):
        client = _client(self.bd1)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(client.get(reverse('dashboard_bd')).status_code, 200)
        return len(ctx.captured_queries)

    def test_same_count_for_1_and_30_sites(self):
        self.sites_with_work(1)
        one = self.count_for_page()
        self.sites_with_work(29)
        client = _client(self.bd1)
        with self.assertNumQueries(one):
            response = client.get(reverse('dashboard_bd'))
        self.assertEqual(len(response.context['project_rows']), 30)


# ---------------------------------------------------------------------------
# BD4 — the OCR assignment fills an empty BD seat
# ---------------------------------------------------------------------------

class AutoFillBase(BdScopeBase):

    def ocr(self, project):
        return Task.objects.get(phase__project=project, template_task=self.ocr_tt)

    def assign_via_view(self, project, task, assignee):
        """The PM's assign modal (task_assign), as the site's PM."""
        response = _client(self.pm).post(
            reverse('task_assign', args=[project.project_id, task.pk]),
            {'assigned_to': assignee.pk if assignee else ''})
        self.assertIn(response.status_code, (200, 302))

    def assign_via_admin(self, task, assignee, by):
        """Django admin's TaskAdmin.save_model, the way the change form calls it."""
        model_admin = django_admin.site._registry[Task]
        request = RequestFactory().post('/')
        request.user = by.user
        previous = task.assigned_to_id

        class Form:
            changed_data = ['assigned_to']
            initial = {'assigned_to': previous}
            cleaned_data = {}

        task.assigned_to = assignee
        model_admin.save_model(request, task, Form(), True)

    def bd_of(self, project):
        project.refresh_from_db()
        return project.bd


class AutoFillViewTests(AutoFillBase):
    """Through task_assign, the path a PM uses."""

    def test_ocr_to_an_active_bd_on_an_empty_seat_sets_the_bd(self):
        site = self.site(ocr=[None])
        self.assign_via_view(site, self.ocr(site), self.bd1)
        self.assertEqual(self.bd_of(site), self.bd1)
        self.assertEqual(self.bd_logs(site),
                         [('BD: blank → Sb_Bd1 Test (OCR task assigned)', self.pm.pk)])

    def test_a_set_bd_is_never_overwritten(self):
        site = self.site(ocr=[None], bd=self.bd2)
        self.assign_via_view(site, self.ocr(site), self.bd1)
        self.assertEqual(self.bd_of(site), self.bd2)
        self.assertEqual(self.bd_logs(site), [])

    def test_assignee_who_is_a_pm_changes_nothing(self):
        # A PM cannot be picked for a BD-role task here, so retarget the task's role to
        # make the PM a valid candidate: the rule under test is the assignee's role.
        site = self.site(ocr=[None])
        task = self.ocr(site)
        Task.objects.filter(pk=task.pk).update(assigned_role=Task.PM)
        self.assign_via_view(site, self.ocr(site), self.pm)
        self.assertEqual(self.ocr(site).assigned_to, self.pm)
        self.assertIsNone(self.bd_of(site))
        self.assertEqual(self.bd_logs(site), [])

    def test_resco_site_is_unchanged(self):
        site = self.site(ocr=[None], project_type='OPEX')
        self.assign_via_view(site, self.ocr(site), self.bd1)
        self.assertEqual(self.ocr(site).assigned_to, self.bd1)
        self.assertIsNone(self.bd_of(site))
        self.assertEqual(self.bd_logs(site), [])

    def test_a_non_ocr_task_given_to_a_bd_changes_nothing(self):
        site = self.site(ocr=[None])
        task = Task.objects.create(phase=self.ocr(site).phase, task_name='Agreement',
                                   task_order=2, assigned_role=Task.BD)
        self.assign_via_view(site, task, self.bd1)
        self.assertEqual(Task.objects.get(pk=task.pk).assigned_to, self.bd1)
        self.assertIsNone(self.bd_of(site))

    def test_reassigning_to_a_second_bd_after_the_fill_changes_nothing(self):
        site = self.site(ocr=[None])
        self.assign_via_view(site, self.ocr(site), self.bd1)
        self.assign_via_view(site, self.ocr(site), self.bd2)
        self.assertEqual(self.ocr(site).assigned_to, self.bd2)
        self.assertEqual(self.bd_of(site), self.bd1)
        self.assertEqual(len(self.bd_logs(site)), 1)

    def test_unassigning_after_the_fill_changes_nothing(self):
        site = self.site(ocr=[None])
        self.assign_via_view(site, self.ocr(site), self.bd1)
        self.assign_via_view(site, self.ocr(site), None)
        self.assertIsNone(self.ocr(site).assigned_to)
        self.assertEqual(self.bd_of(site), self.bd1)
        self.assertEqual(len(self.bd_logs(site)), 1)


class AutoFillChokepointTests(AutoFillBase):
    """assign_task_to() directly: the cases no view can reach (a deleted site is a 404
    to task_assign, an inactive BD is not a candidate) still must not fill."""

    def test_inactive_bd_changes_nothing(self):
        for bd in (self.bd_off, self.bd_nologin):
            site = self.site(ocr=[None])
            self.assertTrue(assign_task_to(self.ocr(site), bd, actor=self.pm))
            self.assertIsNone(self.bd_of(site))
            self.assertEqual(self.bd_logs(site), [])

    def test_deleted_site_changes_nothing(self):
        site = self.site(ocr=[None], is_deleted=True)
        self.assertTrue(assign_task_to(self.ocr(site), self.bd1, actor=self.pm))
        self.assertIsNone(self.bd_of(site))

    def test_test_and_cancelled_sites_change_nothing(self):
        """Ruling Q4: the writer's own scope."""
        for kwargs in ({'is_test': True}, {'status': 'Cancelled'}):
            site = self.site(ocr=[None], **kwargs)
            assign_task_to(self.ocr(site), self.bd1, actor=self.pm)
            self.assertIsNone(self.bd_of(site))

    def test_a_no_op_re_save_of_the_same_holder_does_not_fill(self):
        """Ruling Q3: real changes only; already-held OCR tasks are the backfill's."""
        site = self.site(ocr=[self.bd1])
        self.assertFalse(assign_task_to(self.ocr(site), self.bd1, actor=self.pm))
        self.assertIsNone(self.bd_of(site))

    def test_a_non_bd_assignee_costs_no_extra_query(self):
        site = self.site(ocr=[None])
        task = self.ocr(site)
        with self.assertNumQueries(1):  # the UPDATE only
            assign_task_to(task, self.pm, actor=self.pm)

    def test_a_failed_fill_keeps_the_assignment(self):
        from unittest import mock
        site = self.site(ocr=[None])
        with mock.patch('projects.site_bd.set_site_bd', side_effect=RuntimeError('boom')), \
                self.assertLogs('projects.utils', level='WARNING') as logs:
            self.assertTrue(assign_task_to(self.ocr(site), self.bd1, actor=self.pm))
        self.assertIn('BD-1 auto-fill failed', logs.output[0])
        self.assertEqual(self.ocr(site).assigned_to, self.bd1)
        self.assertIsNone(self.bd_of(site))


class AutoFillAdminTests(AutoFillBase):
    """Through TaskAdmin.save_model, the Django admin path; the admin is the actor."""

    def test_admin_assignment_fills_with_the_admin_as_actor(self):
        site = self.site(ocr=[None])
        self.assign_via_admin(self.ocr(site), self.bd1, self.admin)
        self.assertEqual(self.ocr(site).assigned_to, self.bd1)
        self.assertEqual(self.bd_of(site), self.bd1)
        self.assertEqual(self.bd_logs(site),
                         [('BD: blank → Sb_Bd1 Test (OCR task assigned)', self.admin.pk)])

    def test_admin_never_overwrites_a_set_bd(self):
        site = self.site(ocr=[None], bd=self.bd2)
        self.assign_via_admin(self.ocr(site), self.bd1, self.admin)
        self.assertEqual(self.bd_of(site), self.bd2)
        self.assertEqual(self.bd_logs(site), [])

    def test_admin_giving_ocr_to_a_pm_changes_nothing(self):
        site = self.site(ocr=[None])
        self.assign_via_admin(self.ocr(site), self.pm, self.admin)
        self.assertIsNone(self.bd_of(site))


# ---------------------------------------------------------------------------
# BD2 — page access unchanged
# ---------------------------------------------------------------------------

class PageAccessTests(BdScopeBase):

    def test_bd_still_opens_a_resco_site_page_it_is_not_listed_on(self):
        tender = self.site(project_type='OPEX')
        self.assertNotIn(tender.pk, self.visible(self.bd1))
        self.assertTrue(user_can_view_project(self.bd1.user, tender))
        response = _client(self.bd1).get(reverse('project_overview', args=[tender.project_id]))
        self.assertEqual(response.status_code, 200)
