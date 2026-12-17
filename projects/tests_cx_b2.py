"""
CX-B2 — the Completed and Cancelled lists, and the screens that count closed sites.

WHAT IS PINNED HERE
-------------------
    sets       every Project status sits in a named set or is named as in no set; a status
               added to the choices without a place fails
    readers    the Site Dashboard's live list, the digest (per person, its send gate, the
               CEO total, the coordinator site count), SCM "BOQ awaiting ack.", PM
               "Awaiting re-verification", Finance "Milestones awaiting", the morning task
               report, SE My Tasks, the Design dashboard, the Activity report (site roster,
               open tasks per person, the completion credited in its period)
    money      CEO "Payment Pending" (Completed kept; Cancelled only while Invoiced), the
               BD home, the Finance Residential page ("money to return"), Finance Head
               coverage, the Finance dashboard's Residential card
    tabs       Live by default; each tab its status only; a PM sees only their own closed
               sites; the Completed tab is Residential only; the tiles count Live only;
               search inside a tab; the tab carried by the search form and the sort links;
               the switch off hides the tabs; the same query count for 3 and 30 sites
    columns    date, person and reason from the latest ledger row (cancel, undo, cancel
               again shows the second reason); "Not recorded" with no commissioned_at; no
               amount for a role that may not see money
    banner, badges   the overview banner on both closed statuses; "Completed" on the
               overview and on the admin list (the two templates that are rendered)
    tenders    a tender's breakdown is unchanged when a Residential site closes

Run with:
    python manage.py test projects.tests_cx_b2 --settings=solarpms.test_settings
"""
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from . import permissions as P
from . import project_status as PS
from .dashboard_strips import (milestones_awaiting_count, pm_awaiting_reverification,
                               scm_tile_counts)
from .finance_head import _incoming
from .models import (BOQ, SUBJECT_PROJECT, PaymentMilestone, Program, Project,
                     StatusTransition, Task)
from .report_activity import activity_report, site_roster, open_tasks_no_activity
from .report_periods import PERIOD_TODAY, build_period
from .site_breakdown import site_breakdown
from .task_report import report_tasks_q
from .tests_cx_b1 import REASON, CxFixture
from .tests_residential_baseline import _client_for, _profile
from .utils import record_transition
from .views import CONTEXT_RESIDENTIAL, _get_ceo_dashboard_context
from .views_finance_dashboard import _site_figures

URL = reverse('site_dashboard')
SECOND_REASON = 'Customer cancelled again after the site visit.'
OFF = override_settings(PROJECT_CLOSE_ACTIONS_LIVE=False)


class ClosedFixture(CxFixture):
    """CX-B1's fixture with project A (pm_a, coord_a, se_a) Completed and project B
    (pm_b, se_b) Cancelled, both through the real writers, so each has its ledger row."""

    def setUp(self):
        super().setUp()
        self.a, self.b = self.project_a, self.project_b
        self.completed_on = self.today   # not before activation (today, in the fixture)
        PS.complete_project(self.fresh(self.a), self.pm_a.user, self.completed_on)
        PS.cancel_project(self.fresh(self.b), self.pm_b.user, REASON)
        self.a, self.b = self.fresh(self.a), self.fresh(self.b)

    def live_site(self, name='Charlie Residence', pm=None, project_type='Residential',
                  status='Active', **extra):
        """A bare site (no tasks) in `status`, managed by `pm` (pm_a by default)."""
        return Project.objects.create(
            customer_name=name, customer_phone='9876543210', site_address='2 Sun Road',
            city='Lucknow', project_type=project_type, status=status,
            assigned_pm=pm or self.pm_a, activated_at=timezone.now(), **extra)

    def closed_site(self, status, name, pm=None, project_type='Residential', reason=REASON):
        """A bare site moved into a closed status with one ledger row naming pm_a."""
        site = self.live_site(name, pm=pm, project_type=project_type)
        Project.objects.filter(pk=site.pk).update(status=status)
        site.refresh_from_db()
        record_transition(site, to_status=status, from_status='Active', actor=self.pm_a,
                          reason_code='project_cancelled', remark=reason, notify=False)
        return site

    def get(self, profile, **params):
        return _client_for(profile).get(URL, params)


# ---------------------------------------------------------------------------
# The sets (P1)
# ---------------------------------------------------------------------------

def unplaced(choices):
    """The statuses in `choices` that no named set places and that are not named as in no
    set: what a new status added without a decision would show up as."""
    placed = (set(Project.LIVE_SITE_STATUSES) | set(Project.WORK_OPEN_SITE_STATUSES)
              | set(Project.NOT_YET_LIVE_SITE_STATUSES) | set(Project.SITE_STATUSES_IN_NO_SET))
    return [value for value, _ in choices if value not in placed]


class SetTests(CxFixture):

    def test_every_status_is_placed(self):
        self.assertEqual(unplaced(Project.STATUS_CHOICES), [])

    def test_a_new_status_without_a_place_fails(self):
        self.assertEqual(unplaced(Project.STATUS_CHOICES + [('Archived', 'Archived')]),
                         ['Archived'])

    def test_the_sets_say_what_the_rulings_say(self):
        self.assertEqual(Project.LIVE_SITE_STATUSES, ('Active', 'In Progress', 'On Hold'))
        self.assertEqual(set(Project.WORK_OPEN_SITE_STATUSES),
                         set(Project.LIVE_SITE_STATUSES) | {'Commissioned'})
        self.assertEqual(Project.NOT_YET_LIVE_SITE_STATUSES, ('Draft',))
        self.assertEqual(Project.SITE_STATUSES_IN_NO_SET, ('Cancelled',))
        for named in (Project.LIVE_SITE_STATUSES, Project.WORK_OPEN_SITE_STATUSES,
                      Project.NOT_YET_LIVE_SITE_STATUSES):
            self.assertNotIn('Cancelled', named)


# ---------------------------------------------------------------------------
# Readers (P2)
# ---------------------------------------------------------------------------

class ReaderTests(ClosedFixture):

    def test_dashboard_lists(self):
        live = set(P.dashboard_live_sites().values_list('pk', flat=True))
        open_ = set(P.dashboard_not_cancelled_sites().values_list('pk', flat=True))
        self.assertNotIn(self.a.pk, live)
        self.assertNotIn(self.b.pk, live)
        self.assertIn(self.a.pk, open_)
        self.assertNotIn(self.b.pk, open_)
        draft = self.live_site('Draft Residence', status='Draft')
        self.assertIn(draft.pk, set(P.dashboard_live_sites().values_list('pk', flat=True)))

    def digest(self, profile):
        out = StringIO()
        call_command('send_eod_digest', '--dry-run', '--user', profile.user.email,
                     stdout=out, stderr=StringIO())
        return out.getvalue()

    def test_digest_does_not_send_for_open_tasks_on_a_cancelled_site(self):
        self.assertTrue(Task.objects.filter(assigned_to=self.se_b).exclude(status='Done')
                        .exists())
        self.assertIn('[dry-run][skip]', self.digest(self.se_b))

    def test_digest_lists_open_tasks_on_a_completed_site(self):
        expected = (Task.objects.filter(assigned_to=self.se_a, is_mirror=False,
                                        is_not_applicable=False).exclude(status='Done')
                    .count())
        self.assertGreater(expected, 0)
        self.assertIn(f'assigned={expected} ', self.digest(self.se_a))

    def test_digest_leaves_out_tasks_on_a_deleted_site(self):
        Project.objects.filter(pk=self.a.pk).update(is_deleted=True)
        self.assertIn('[dry-run][skip]', self.digest(self.se_a))

    def test_scm_boq_awaiting_counts_live_sites_only(self):
        BOQ.objects.filter(project__in=[self.a, self.b]).update(status='Submitted')
        before = scm_tile_counts(self.today)['boq_awaiting']
        self.assertEqual(before, 0)
        live = self.live_site('Delta Residence')
        BOQ.objects.create(project=live, status='Submitted')
        self.assertEqual(scm_tile_counts(self.today)['boq_awaiting'], 1)

    def test_pm_reverification_reads_work_open_sites(self):
        with mock.patch('projects.dashboard_strips.awaiting_reverification',
                        return_value=[]) as call:
            pm_awaiting_reverification(self.pm_a)
            pm_awaiting_reverification(self.pm_b)
        self.assertIn(self.a.pk, call.call_args_list[0].args[0])
        self.assertNotIn(self.b.pk, call.call_args_list[1].args[0])

    def test_milestones_awaiting_keeps_completed_and_drops_cancelled(self):
        on_a = PaymentMilestone.objects.filter(project=self.a, status='Pending').count()
        self.assertGreater(on_a, 0)
        self.assertEqual(milestones_awaiting_count(), on_a)

    def test_morning_report_keeps_completed_and_drops_cancelled(self):
        sites = set(Task.objects.filter(report_tasks_q())
                    .values_list('phase__project_id', flat=True))
        self.assertIn(self.a.pk, sites)
        self.assertNotIn(self.b.pk, sites)

    def test_site_engineer_my_tasks_keep_the_completed_site(self):
        cards = _client_for(self.se_a).get(reverse('dashboard_site_engineer')).context['projects']
        self.assertIn(self.a.pk, [c['pk'] for c in cards])
        cards = _client_for(self.se_b).get(reverse('dashboard_site_engineer')).context['projects']
        self.assertNotIn(self.b.pk, [c['pk'] for c in cards])

    def test_design_dashboard_leaves_closed_sites_out(self):
        page = _client_for(self.design_a).get(reverse('dashboard_design'))
        self.assertNotContains(page, self.a.project_id)

    def test_reports_site_roster_leaves_a_completed_site_out(self):
        ids = {r.site.id for r in site_roster()}
        self.assertNotIn(self.a.pk, ids)
        self.assertNotIn(self.b.pk, ids)

    def test_reports_period_shows_the_completion_and_keeps_open_tasks(self):
        period = build_period(PERIOD_TODAY, self.today, self.today, self.today)
        report = activity_report(period).current
        row = next(r for r in report.active_users.rows if r.profile_id == self.pm_a.pk)
        self.assertGreaterEqual(row.actions, 1)
        # A completed site credits people but is never counted as an active site.
        self.assertNotIn(self.a.pk, {r.site.id for r in report.active_sites.rows})
        # Open tasks per person still count a Completed site's tasks (work-open).
        task_rows = Task.objects.filter(assigned_to=self.se_a, phase__project=self.a)
        self.assertTrue(task_rows.exclude(status='Done').exists())
        holders = {r.profile_id for r in open_tasks_no_activity(period).current}
        self.assertIn(self.se_a.pk, holders)


# ---------------------------------------------------------------------------
# Money readers (P4)
# ---------------------------------------------------------------------------

class MoneyTests(ClosedFixture):

    def invoice(self, project, name='M2', amount='50000.00'):
        PaymentMilestone.objects.filter(project=project, milestone_name=name).update(
            status='Invoiced', amount=Decimal(amount), amount_received=None)

    def receive(self, project, name='M1', amount='25000.00'):
        PaymentMilestone.objects.filter(project=project, milestone_name=name).update(
            status='Received', amount=Decimal(amount), amount_received=Decimal(amount))

    def ceo_pending(self):
        return _get_ceo_dashboard_context(CONTEXT_RESIDENTIAL)['fin_client_payment_pending']

    def test_ceo_payment_pending_keeps_a_completed_site(self):
        self.invoice(self.a)
        self.assertEqual(self.ceo_pending(), Decimal('50000.00'))

    def test_ceo_payment_pending_keeps_a_cancelled_site_only_while_invoiced(self):
        self.invoice(self.b, amount='40000.00')
        self.assertEqual(self.ceo_pending(), Decimal('40000.00'))
        # Received but part-paid: no longer an Invoiced milestone, so out (answer 9).
        PaymentMilestone.objects.filter(project=self.b, milestone_name='M2').update(
            status='Received', amount_received=Decimal('10000.00'))
        self.assertEqual(self.ceo_pending(), 0)

    def test_bd_home_keeps_completed_and_drops_cancelled(self):
        Project.objects.filter(pk__in=[self.a.pk, self.b.pk]).update(bd=self.bd)
        sites = set(P.sites_visible_on_bd_dashboard(self.bd.user).values_list('pk', flat=True))
        self.assertIn(self.a.pk, sites)
        self.assertNotIn(self.b.pk, sites)

    def finance_rows(self, viewer=None):
        page = _client_for(viewer or self.finance).get(reverse('finance_residential'),
                                                       {'chip': 'all'})
        self.assertEqual(page.status_code, 200)
        return {r.project.pk: r for r in page.context['rows']}, page

    def test_finance_page_keeps_a_cancelled_site_with_money_received(self):
        rows, _ = self.finance_rows()
        self.assertNotIn(self.b.pk, rows)
        self.receive(self.b)
        rows, page = self.finance_rows()
        self.assertIn(self.b.pk, rows)
        self.assertEqual(rows[self.b.pk].site_pill,
                         'Cancelled · money to return ₹25,000')
        self.assertContains(page, 'money to return')

    def test_finance_head_coverage_counts_a_cancelled_site_while_money_is_in_play(self):
        start = self.today.replace(day=1)
        on_b = PaymentMilestone.objects.filter(project=self.b).count()
        without = _incoming(self.today, start)['coverage']['total']
        self.receive(self.b)
        with_money = _incoming(self.today, start)['coverage']['total']
        self.assertEqual(with_money - without, on_b)

    def test_finance_dashboard_card_keeps_a_completed_site(self):
        figures = _site_figures()
        self.assertEqual(figures['residential'], 1)   # A (Completed); B is Cancelled


# ---------------------------------------------------------------------------
# The Site Dashboard tabs (P3)
# ---------------------------------------------------------------------------

class TabTests(ClosedFixture):

    def test_live_is_the_default_and_closed_sites_leave_it(self):
        page = self.get(self.ceo)
        ids = {v.card.id for v in page.context['cards']}
        self.assertNotIn(self.a.pk, ids)
        self.assertNotIn(self.b.pk, ids)
        self.assertEqual([t['key'] for t in page.context['tabs']],
                         ['live', 'completed', 'cancelled'])
        self.assertTrue(page.context['tabs'][0]['active'])

    def test_each_tab_shows_its_status_only(self):
        done = self.get(self.ceo, tab='completed').context['closed_rows']
        gone = self.get(self.ceo, tab='cancelled').context['closed_rows']
        self.assertEqual([v['row'].id for v in done], [self.a.pk])
        self.assertEqual([v['row'].id for v in gone], [self.b.pk])

    def test_a_pm_sees_only_their_own_closed_sites(self):
        self.assertEqual(self.get(self.pm_b, tab='completed').context['closed_rows'], [])
        self.assertEqual([v['row'].id for v in
                          self.get(self.pm_b, tab='cancelled').context['closed_rows']],
                         [self.b.pk])
        self.assertEqual(self.get(self.pm_a, tab='cancelled').context['closed_rows'], [])

    def test_completed_tab_is_residential_only(self):
        tender = self.closed_site('Commissioned', 'Tender Site', project_type='OPEX')
        cancelled_tender = self.closed_site('Cancelled', 'Tender Gone', project_type='OPEX')
        done = {v['row'].id for v in self.get(self.ceo, tab='completed').context['closed_rows']}
        gone = {v['row'].id for v in self.get(self.ceo, tab='cancelled').context['closed_rows']}
        self.assertNotIn(tender.pk, done)
        self.assertIn(cancelled_tender.pk, gone)

    def test_tiles_count_live_sites_only(self):
        live = self.live_site('Echo Residence')
        page = self.get(self.ceo)
        tile = next(t for t in page.context['kpis'] if t['label'] == 'Sites in execution')
        self.assertEqual(tile['value'], 1)
        self.assertEqual({v.card.id for v in page.context['cards']}, {live.pk})

    def test_search_works_inside_a_tab(self):
        other = self.closed_site('Commissioned', 'Foxtrot Villa')
        rows = self.get(self.ceo, tab='completed', q='Foxtrot').context['closed_rows']
        self.assertEqual([v['row'].id for v in rows], [other.pk])
        rows = self.get(self.ceo, tab='completed', q='nothing like this').context['closed_rows']
        self.assertEqual(rows, [])

    def test_the_tab_stays_in_the_url(self):
        page = self.get(self.ceo, tab='cancelled', q='Bravo')
        self.assertContains(page, '<input type="hidden" name="tab" value="cancelled">',
                            html=True)
        for link in page.context['sort_links']:
            self.assertIn('tab=cancelled', link['href'])
        self.assertIn('tab=cancelled', page.context['clear_href'])
        live_tab = page.context['tabs'][0]
        self.assertNotIn('tab=', live_tab['href'])
        self.assertIn('q=Bravo', live_tab['href'])

    @OFF
    def test_switch_off_hides_the_tabs(self):
        page = self.get(self.ceo, tab='completed')
        self.assertEqual(page.context['tabs'], [])
        self.assertNotIn('closed_rows', page.context)
        self.assertNotContains(page, 'aria-label="Site status"')

    def count(self, tab):
        client = _client_for(self.ceo)
        client.get(URL, {'tab': tab})          # warm the session
        with CaptureQueriesContext(connection) as captured:
            response = client.get(URL, {'tab': tab})
        return len(captured.captured_queries), len(response.context['closed_rows'])

    def test_the_same_query_count_for_3_and_30_closed_sites(self):
        for status, tab in (('Commissioned', 'completed'), ('Cancelled', 'cancelled')):
            with self.subTest(tab=tab):
                for n in range(2):
                    self.closed_site(status, f'{tab} {n}')
                small = self.count(tab)
                self.assertEqual(small[1], 3)
                for n in range(2, 29):
                    self.closed_site(status, f'{tab} {n}')
                big = self.count(tab)
                self.assertEqual(big[1], 30)
                self.assertEqual(big[0], small[0])


# ---------------------------------------------------------------------------
# The closed-tab columns and the overview banner (P3, P5)
# ---------------------------------------------------------------------------

class ColumnAndBannerTests(ClosedFixture):

    def row(self, tab, viewer=None, project=None):
        if project is None:
            project = self.a if tab == 'completed' else self.b
        rows = self.get(viewer or self.ceo, tab=tab).context['closed_rows']
        return next(v for v in rows if v['row'].id == project.pk)

    def test_completed_row(self):
        v = self.row('completed')
        self.assertEqual(v['row'].closed_on, self.completed_on)
        self.assertEqual(v['row'].closed_by, self.pm_a.user.get_full_name()
                         or self.pm_a.user.username)
        self.assertFalse(v['row'].handover)
        self.handover(self.a)
        self.assertTrue(self.row('completed')['row'].handover)

    def test_not_recorded_without_a_completion_date(self):
        Project.objects.filter(pk=self.a.pk).update(commissioned_at=None)
        self.assertContains(self.get(self.ceo, tab='completed'), 'Completed · Not recorded')
        page = _client_for(self.pm_a).get(reverse('project_overview', args=[self.a.project_id]))
        self.assertContains(page, 'Completion date not recorded.')

    def test_the_latest_cancellation_reason_shows(self):
        PS.undo_cancel(self.fresh(self.b), self.pm_b.user, 'Customer came back for now.')
        PS.cancel_project(self.fresh(self.b), self.pm_b.user, SECOND_REASON)
        v = self.row('cancelled')
        self.assertEqual(v['row'].reason, SECOND_REASON)
        page = _client_for(self.pm_b).get(reverse('project_overview', args=[self.b.project_id]))
        self.assertContains(page, f'Reason: {SECOND_REASON}')
        # The first reason may still appear in the page's history; the banner has the second.
        self.assertEqual(page.context['closed_banner']['reason'], SECOND_REASON)

    def test_a_long_reason_is_cut_with_the_full_text_kept(self):
        long_reason = 'x' * 200
        site = self.closed_site('Cancelled', 'Golf Residence', reason=long_reason)
        v = self.row('cancelled', project=site)
        self.assertEqual(len(v['row'].reason_short), 120)
        self.assertTrue(v['row'].reason_cut)
        self.assertEqual(v['row'].reason, long_reason)

    def test_money_pill_has_no_amount_for_a_role_that_may_not_see_money(self):
        PaymentMilestone.objects.filter(project=self.b, milestone_name='M1').update(
            status='Received', amount=Decimal('25000.00'),
            amount_received=Decimal('25000.00'))
        self.assertEqual(self.row('cancelled', viewer=self.pm_b)['money_text'],
                         'Money to return')
        self.assertEqual(self.row('cancelled')['money_text'], 'Money to return ₹25,000')

    @staticmethod
    def day(d):
        return f'{d.day} {d:%b %Y}'

    def test_banners(self):
        page = _client_for(self.pm_b).get(reverse('project_overview', args=[self.b.project_id]))
        name = self.pm_b.user.get_full_name() or self.pm_b.user.username
        self.assertContains(page, 'data-closed-banner="cancelled"')
        self.assertContains(
            page, f'Cancelled on {self.day(self.today)} by {name}. Reason: {REASON}')
        page = _client_for(self.pm_a).get(reverse('project_overview', args=[self.a.project_id]))
        self.assertContains(page, 'data-closed-banner="completed"')
        self.assertContains(page, f'Completed on {self.day(self.completed_on)}.')

    def test_undo_removes_the_banner(self):
        PS.undo_cancel(self.fresh(self.b), self.pm_b.user, 'Customer came back for now.')
        page = _client_for(self.pm_b).get(reverse('project_overview', args=[self.b.project_id]))
        self.assertNotContains(page, 'data-closed-banner')


# ---------------------------------------------------------------------------
# Badges (P5)
# ---------------------------------------------------------------------------

class BadgeTests(ClosedFixture):

    def test_overview_badge_says_completed(self):
        page = _client_for(self.pm_a).get(reverse('project_overview', args=[self.a.project_id]))
        self.assertContains(page, '<span class="badge bg-success" data-status-badge>Completed</span>',
                            html=True)

    def test_admin_list_badge_says_completed(self):
        page = _client_for(self.admin).get(reverse('admin_project_list'), {'tab': 'completed'})
        self.assertContains(page, 'data-status-badge>Completed</span>')
        self.assertNotContains(page, '>Commissioned</span>')

    def test_admin_list_chips(self):
        client = _client_for(self.admin)
        live = [p.pk for p in client.get(reverse('admin_project_list')).context['projects']]
        done = [p.pk for p in client.get(reverse('admin_project_list'),
                                         {'tab': 'completed'}).context['projects']]
        gone = [p.pk for p in client.get(reverse('admin_project_list'),
                                         {'tab': 'cancelled'}).context['projects']]
        self.assertNotIn(self.a.pk, live)
        self.assertNotIn(self.b.pk, live)
        self.assertEqual(done, [self.a.pk])
        self.assertEqual(gone, [self.b.pk])

    @OFF
    def test_admin_list_without_the_switch_lists_every_status(self):
        page = _client_for(self.admin).get(reverse('admin_project_list'), {'tab': 'completed'})
        self.assertEqual(page.context['status_tabs'], [])
        self.assertEqual({p.pk for p in page.context['projects']}, {self.a.pk, self.b.pk})


# ---------------------------------------------------------------------------
# Tenders
# ---------------------------------------------------------------------------

class TenderTests(CxFixture):

    def test_a_tender_breakdown_is_unchanged_when_a_residential_site_closes(self):
        program = Program.objects.create(name='Tender One', short_tender_code='T1',
                                         program_type='OPEX')
        sites = [Project.objects.create(
            customer_name=f'Tender site {n}', customer_phone='9876543210',
            site_address='3 Sun Road', city='Lucknow', project_type='OPEX',
            status=status, program=program, assigned_pm=self.pm_a,
            activated_at=timezone.now() if status != 'Draft' else None)
            for n, status in enumerate(('Active', 'Active', 'Draft'))]
        now = timezone.now()
        before = site_breakdown(program.sites.all(), now)
        PS.complete_project(self.fresh(self.project_a), self.pm_a.user, self.today)
        PS.cancel_project(self.fresh(self.project_b), self.pm_b.user, REASON)
        after = site_breakdown(program.sites.all(), now)
        self.assertEqual(before, after)
        self.assertEqual(after.in_execution, 2)
        self.assertEqual(len(sites), 3)
