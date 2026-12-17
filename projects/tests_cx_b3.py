"""
CX-B3 — O&M works from Completed sites, a handover needs a Completed site and shares its
date, the EPC report says "Completed", and the one-time day-one command
(mark_finished_sites_completed). Pre-flight answers of 17 Dec 2026.

WHAT IS PINNED HERE
-------------------
    P1   Project.OM_SITE_STATUSES = ('Commissioned',), inside the work-open set, never
         Cancelled
    P1/answer 1  om_residential_candidate means "O&M site": Residential, not deleted,
         not test, Completed. Every O&M action (view grant, equipment, tickets, handover,
         schedules, visits) is allowed on Completed and refused on Active, Cancelled and
         Draft; a recorded handover keeps the grant, equipment and tickets working
    P2   the O&M list's tabs: Completed with no record (candidates / done-not-recorded),
         a record moves the site to "Handed over", a withdrawn one brings it back; Active
         sites are not listed. Planned visits leaves Cancelled sites out, slots untouched
    P3   a handover on a site that is not Completed is refused: "Mark this site
         Completed first."; on Completed it is recorded and Customer Handover moves Done
    P4   one date: the site's date shown read only and used; a blank one asked for and
         written to commissioned_at (activity line, no ledger row); the record and the
         site never differ; reopen is refused while the record is active (B1)
    P5   EPC: "Completed" for a Completed site, Completed On from commissioned_at or "Not
         recorded", costs needed starts at Completed, a Cancelled site stays out
    P6   day-one: dry run writes nothing; the rule; 013 by name; apply writes status,
         date, one ledger row and one activity line per site and sends nothing; actor an
         active Admin; a second run skips; reopen works after it; one failure leaves the
         others applied; a site no longer qualifying is skipped and named
    Q6   the two codes: day-one is not activity, the completion date line is
    tenders  never picked by day-one; tender sites are never O&M sites

Run with:
    python manage.py test projects.tests_cx_b3 --settings=solarpms.test_settings
"""
import io
from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from django.utils import timezone

from . import om_residential as om
from . import om_schedules as OS
from . import permissions as P
from . import project_status as PS
from .activity_codes import (NON_ACTIVITY_CODES, PROJECT_COMPLETED_DAY_ONE_CODE,
                             PROJECT_COMPLETION_DATE_RECORDED_CODE)
from .epc_profit import NOT_RECORDED, entry_rows, profit_report
from .management.commands import mark_finished_sites_completed as day_one
from .models import (SUBJECT_PROJECT, ActivityLog, Project, ProjectPhase, ResidentialHandover,
                     ResidentialTicket, ResidentialVisitSlot, StatusTransition, Task)
from .report_activity import action_category
from .site_dashboard import is_human_activity
from .tests_epc_profit_b5 import MARCH_12, FactsBase
from .tests_om_r_b1 import CH, OmFixture
from .tests_om_r_b3a import TicketFixture
from .tests_om_r_b6a import PlanFixture
from .tests_residential_baseline import _client_for, _profile

COMPLETED = 'Commissioned'


def _status(project, status, **fields):
    Project.objects.filter(pk=project.pk).update(status=status, **fields)
    project.refresh_from_db()


# ---------------------------------------------------------------------------
# P1 — the set
# ---------------------------------------------------------------------------

class OmSetTests(OmFixture):

    def test_the_set_is_completed_only_and_inside_work_open(self):
        self.assertEqual(Project.OM_SITE_STATUSES, ('Commissioned',))
        self.assertTrue(set(Project.OM_SITE_STATUSES) <= set(Project.WORK_OPEN_SITE_STATUSES))
        self.assertNotIn('Cancelled', Project.OM_SITE_STATUSES)

    def test_per_site_rule_and_queryset_agree(self):
        site = self.project_a
        for status in ('Draft', 'Active', 'In Progress', 'On Hold', COMPLETED, 'Cancelled'):
            for is_test in (False, True):
                for deleted in (False, True):
                    with self.subTest(status=status, is_test=is_test, deleted=deleted):
                        _status(site, status, is_test=is_test, is_deleted=deleted)
                        in_q = Project.objects.filter(P.om_residential_candidates_q(),
                                                      pk=site.pk).exists()
                        self.assertEqual(P.om_residential_candidate(site), in_q)
                        self.assertEqual(in_q, status == COMPLETED and not is_test
                                         and not deleted)

    def test_a_tender_site_is_never_an_om_site(self):
        opex = Project.objects.create(customer_name='Rooftop', project_type='OPEX',
                                      status=COMPLETED, assigned_pm=self.pm_a)
        self.assertFalse(P.om_residential_candidate(opex))
        self.assertFalse(P.user_can_raise_om_ticket(self.sayan.user, opex))
        self.assertEqual(_client_for(self.admin).get(
            reverse('om_handover_record', args=[opex.project_id])).status_code, 404)


# ---------------------------------------------------------------------------
# P1 / answer 1 — every O&M action follows Completed
# ---------------------------------------------------------------------------

class OmActionTests(TicketFixture):

    def answers(self):
        site = Project.objects.get(pk=self.project_a.pk)
        try:
            om.record_refusal(site)
            may_record = True
        except om.HandoverRefused:
            may_record = False
        return {
            'site': P.om_residential_candidate(site),
            'grant': P.user_has_om_view_grant(self.sayan.user, site),
            'equipment': P.user_can_edit_residential_equipment(self.sayan.user, site),
            'ticket': P.user_can_raise_om_ticket(self.sayan.user, site),
            'handover': may_record,
        }

    def test_allowed_on_completed_refused_on_active_cancelled_and_draft(self):
        for status, allowed in ((COMPLETED, True), ('Active', False), ('Cancelled', False),
                                ('Draft', False)):
            with self.subTest(status=status):
                _status(self.project_a, status)
                self.assertEqual(self.answers(), dict.fromkeys(self.answers(), allowed))

    def test_a_handed_over_site_keeps_view_equipment_and_tickets(self):
        # Answer 1: the grant, equipment and tickets work after the handover is recorded.
        self.assertEqual(self.record().status_code, 302)
        self.assertIsNotNone(self.active())
        site = Project.objects.get(pk=self.project_a.pk)
        self.assertTrue(P.user_can_view_project(self.sayan.user, site))
        self.assertTrue(P.user_can_edit_residential_equipment(self.sayan.user, site))
        self.assertEqual(_client_for(self.sayan).get(
            reverse('om_equipment_add', args=[site.project_id])).status_code, 200)
        self.assertEqual(self.raise_().status_code, 302)
        self.assertEqual(ResidentialTicket.objects.filter(project=site).count(), 1)

    def test_a_test_site_leaves_om(self):
        # Q7: test sites are not O&M sites, Completed or not.
        _status(self.project_a, COMPLETED, is_test=True)
        self.assertFalse(P.user_can_view_project(self.sayan.user, self.project_a))
        # The ticket screen's own rule: O&M staff on a site that is no O&M site get 403.
        self.assertEqual(self.raise_().status_code, 403)
        self.assertFalse(ResidentialTicket.objects.exists())


class OmScheduleAndVisitTests(PlanFixture):

    def test_schedule_writers_follow_completed(self):
        self.handover()
        self.line()
        for status in ('Active', 'Cancelled', 'Draft'):
            with self.subTest(status=status):
                _status(self.project_a, status)
                with self.assertRaisesMessage(OS.PlanRefused, OS.NOT_ACTIVE_LINE):
                    self.line(visit_type=self.inspection)
                with self.assertRaisesMessage(OS.PlanRefused, OS.NOT_ACTIVE_REBUILD):
                    OS.rebuild_from_amc(self.project_a, self.sayan.user)
        _status(self.project_a, COMPLETED)
        self.assertIsNotNone(self.line(visit_type=self.inspection))

    def test_planned_visits_leave_cancelled_sites_out_and_keep_their_slots(self):
        self.handover()
        line = self.line(first_due=self.today + timedelta(days=5))
        open_before = sorted(ResidentialVisitSlot.objects.filter(line=line)
                             .values_list('pk', 'status', 'current_due'))
        url = reverse('om_planned_visits') + '?tab=upcoming'
        listed = lambda: [s.line.project_id for s in
                          _client_for(self.sayan).get(url).context['rows']]
        self.assertIn(self.project_a.pk, listed())
        _status(self.project_a, 'Cancelled')
        self.assertNotIn(self.project_a.pk, listed())
        # CX-A answer 7: the slots stay exactly as they were.
        self.assertEqual(sorted(ResidentialVisitSlot.objects.filter(line=line)
                                .values_list('pk', 'status', 'current_due')), open_before)
        # Only Cancelled is left out: a site reopened to Active is listed again.
        _status(self.project_a, 'Active')
        self.assertIn(self.project_a.pk, listed())


# ---------------------------------------------------------------------------
# P2 — the O&M list's tabs
# ---------------------------------------------------------------------------

class CandidateListTests(OmFixture):

    def tab_sites(self, tab):
        response = _client_for(self.admin).get(reverse('om_residential_list'), {'tab': tab})
        return {row.pk for row in response.context['rows']}

    def test_completed_with_no_record_is_a_candidate_and_active_sites_are_not_listed(self):
        self.assertEqual(self.tab_sites('candidates'), {self.project_a.pk})
        self.assertNotIn(self.project_b.pk, self.tab_sites('candidates')
                         | self.tab_sites('done') | self.tab_sites('handed'))

    def test_customer_handover_done_without_a_record_is_in_done_not_recorded(self):
        # Answer Q2: the day-one sites land here.
        self.set_task(self.project_a, CH, Task.DONE)
        self.assertEqual(self.tab_sites('done'), {self.project_a.pk})
        self.assertEqual(self.tab_sites('candidates'), set())

    def test_a_record_moves_the_site_out_and_a_withdrawal_brings_it_back(self):
        self.record()
        self.assertEqual(self.tab_sites('candidates'), set())
        self.assertEqual(self.tab_sites('handed'), {self.project_a.pk})
        self.withdraw()
        self.assertEqual(self.tab_sites('candidates'), {self.project_a.pk})
        self.assertEqual(self.tab_sites('handed'), set())


# ---------------------------------------------------------------------------
# P3 / P4 — the handover
# ---------------------------------------------------------------------------

class HandoverTests(OmFixture):

    def site(self):
        return Project.objects.get(pk=self.project_a.pk)

    def test_refused_on_an_active_site_with_the_message(self):
        _status(self.project_a, 'Active')
        response = self.record()
        self.assertContains(response, 'Mark this site Completed first.')
        self.assertIsNone(self.active())
        self.storage.return_value.storage.from_.return_value.upload.assert_not_called()

    def test_recorded_on_a_completed_site_and_customer_handover_moves_done(self):
        self.assertEqual(self.record().status_code, 302)
        self.assertIsNotNone(self.active())
        self.assertEqual(self.task(self.project_a, CH).status, Task.DONE)

    def test_the_card_tells_the_pm_to_complete_an_active_site_first(self):
        url = reverse('project_overview', args=[self.project_a.project_id])
        page = _client_for(self.pm_a).get(url)
        self.assertContains(page, 'id="handover-record-btn"')
        self.assertNotContains(page, 'id="handover-card-needs-completion"')
        _status(self.project_a, 'Active')
        page = _client_for(self.pm_a).get(url)
        self.assertNotContains(page, 'id="handover-record-btn"')
        self.assertContains(page, 'id="handover-card-needs-completion"')
        self.assertContains(page, 'Mark this site Completed first.')

    def test_a_site_date_is_shown_read_only_and_used(self):
        site_day = self.today - timedelta(days=20)
        _status(self.project_a, COMPLETED, commissioned_at=site_day)
        page = _client_for(self.pm_a).get(self.record_url())
        self.assertContains(page, 'id="hoCommissioningSiteDate"')
        self.assertNotContains(page, 'name="commissioning_date"')
        # A posted date is ignored: the record takes the site's.
        self.record(commissioning_date=(self.today - timedelta(days=3)).isoformat())
        self.assertEqual(self.active().commissioning_date, site_day)
        self.assertFalse(self.active().commissioning_date_prefilled)
        self.assertEqual(self.site().commissioned_at, site_day)
        self.assertFalse(ActivityLog.objects.filter(
            action_code=PROJECT_COMPLETION_DATE_RECORDED_CODE).exists())

    def test_a_blank_site_date_is_asked_for_and_written_to_the_site(self):
        page = _client_for(self.pm_a).get(self.record_url())
        self.assertContains(page, 'id="hoCommissioningAsk"')
        self.assertEqual(page.context['alpine_state']['cd'], '')       # Q5: never pre-filled
        typed = self.today - timedelta(days=10)
        ledger_before = StatusTransition.objects.filter(subject_type=SUBJECT_PROJECT).count()
        self.assertEqual(self.record(commissioning_date=typed.isoformat()).status_code, 302)
        self.assertEqual(self.site().commissioned_at, typed)
        self.assertEqual(self.active().commissioning_date, typed)
        line = ActivityLog.objects.get(action_code=PROJECT_COMPLETION_DATE_RECORDED_CODE)
        self.assertEqual((line.project_id, line.actor_id), (self.project_a.pk, self.pm_a.pk))
        # No status move, so no ledger row.
        self.assertEqual(StatusTransition.objects.filter(subject_type=SUBJECT_PROJECT).count(),
                         ledger_before)

    def test_a_date_before_activation_is_refused_and_nothing_is_written(self):
        self.record(commissioning_date=(self.today - timedelta(days=90)).isoformat())
        self.assertIsNone(self.active())
        self.assertIsNone(self.site().commissioned_at)

    def test_the_record_and_the_site_never_hold_different_dates(self):
        first = self.today - timedelta(days=10)
        self.record(commissioning_date=first.isoformat())
        self.withdraw()
        self.record(commissioning_date=(self.today - timedelta(days=2)).isoformat())
        for row in ResidentialHandover.objects.filter(project=self.project_a):
            self.assertEqual(row.commissioning_date, self.site().commissioned_at)

    def test_set_completion_date_never_overwrites_and_needs_completed(self):
        day = self.today - timedelta(days=5)
        locked = self.site()
        PS.set_completion_date(locked, self.pm_a, day)
        with self.assertRaises(PS.ProjectStatusRefused):
            PS.set_completion_date(self.site(), self.pm_a, day - timedelta(days=1))
        self.assertEqual(self.site().commissioned_at, day)
        _status(self.project_a, 'Active', commissioned_at=None)
        with self.assertRaisesMessage(PS.ProjectStatusRefused, PS.MARK_COMPLETED_FIRST):
            PS.set_completion_date(self.site(), self.pm_a, day)

    def test_reopen_is_refused_while_the_record_is_active(self):
        # B1 regression: complete through the writer (ledger row), record, try to reopen.
        _status(self.project_a, 'Active')
        PS.complete_project(self.project_a, self.pm_a.user, self.today - timedelta(days=4))
        self.record()
        with self.assertRaisesMessage(PS.ProjectStatusRefused, PS.HANDOVER_MESSAGE):
            PS.reopen_project(self.project_a, self.pm_a.user, 'Wrong site completed')
        self.withdraw()
        PS.reopen_project(self.project_a, self.pm_a.user, 'Wrong site completed')
        self.assertEqual((self.site().status, self.site().commissioned_at), ('Active', None))


# ---------------------------------------------------------------------------
# P5 — the EPC report
# ---------------------------------------------------------------------------

class EpcTests(FactsBase):

    def test_completed_label_and_date(self):
        rec = self.customer('Kapil Acharya')
        self.set_site(rec, status=COMPLETED, commissioned_at=MARCH_12)
        f = self.facts('Kapil Acharya')
        self.assertEqual((f.status, f.completed_on_text), ('Completed', '12 Mar 2026'))
        self.set_site(rec, commissioned_at=None)
        self.assertEqual(self.facts('Kapil Acharya').completed_on_text, NOT_RECORDED)

    def test_costs_needed_starts_at_completed(self):
        site = self.make_site('Busy Bose')
        costs = lambda: next(r for r in entry_rows() if r.project == site).costs_needed
        self.assertFalse(costs())
        Project.objects.filter(pk=site.pk).update(status=COMPLETED)
        self.assertTrue(costs())
        Project.objects.filter(pk=site.pk).update(status='Cancelled')
        self.assertFalse(costs())

    def test_a_cancelled_site_stays_out_of_the_report(self):
        rec = self.customer('Kapil Acharya')
        self.set_site(rec, status='Cancelled')
        report = profit_report()
        self.assertEqual(report.lines, ())
        self.assertEqual(report.not_shown_cancelled, 1)


# ---------------------------------------------------------------------------
# P6 — the day-one command
# ---------------------------------------------------------------------------

class DayOneTests(OmFixture):
    """Project A: Active with an active handover record whose date was pre-filled (043's
    shape). Project B: Active with Customer Handover Done. Plus a 013 site, a test site, a
    deleted site and a tender site, each with Customer Handover Done."""

    def setUp(self):
        super().setUp()
        self.record_day = self.today - timedelta(days=30)
        _status(self.project_a, 'Active')
        ResidentialHandover.objects.create(
            project=self.project_a, commissioning_date=self.record_day,
            net_meter_date=self.record_day, commissioning_date_prefilled=True,
            net_meter_document_name='n.pdf', net_meter_document_bucket='b',
            net_meter_document_path='handover/a/n.pdf', customer_rep_name='R',
            customer_signed_sheet_name='s.png', customer_signed_sheet_bucket='b',
            customer_signed_sheet_path='handover/a/s.png',
            amc_type=ResidentialHandover.AMC_NONE, recorded_by=self.pm_a)
        self.set_task(self.project_b, CH, Task.DONE)
        self.ch_template = self.task(self.project_a, CH).template_task
        self.site_013 = self.done_site('HRP-RES-2026-013')
        self.test_site = self.done_site(is_test=True)
        self.deleted_site = self.done_site(is_deleted=True)
        self.tender_site = self.done_site(project_type='OPEX')

    def done_site(self, project_id=None, project_type='Residential', **fields):
        site = Project.objects.create(customer_name='Extra', project_type=project_type,
                                      status='Active', assigned_pm=self.pm_a, **fields)
        if project_id:
            Project.objects.filter(pk=site.pk).update(project_id=project_id)
            site.refresh_from_db()
        phase = ProjectPhase.objects.create(project=site, phase_name='Closure', phase_order=9)
        Task.objects.create(phase=phase, task_name='Customer Handover', task_order=1,
                            template_task=self.ch_template, status=Task.DONE)
        return site

    def run_command(self, *args):
        out = io.StringIO()
        call_command('mark_finished_sites_completed', *args, stdout=out)
        return out.getvalue()

    def apply(self, actor=None):
        return self.run_command('--apply', '--actor', (actor or self.admin).user.username)

    def picked(self):
        return {site.pk for site in day_one.qualifying_sites()}

    def snapshot(self):
        return (sorted(Project.objects.values_list('pk', 'status', 'commissioned_at')),
                StatusTransition.objects.count(), ActivityLog.objects.count())

    def test_the_rule_picks_a_handover_done_site_and_a_record_site_only(self):
        self.assertEqual(self.picked(), {self.project_a.pk, self.project_b.pk})

    def test_013_is_skipped_by_name(self):
        rule = {site.pk for site in day_one.rule_sites()}
        self.assertIn(self.site_013.pk, rule)
        self.assertNotIn(self.site_013.pk, self.picked())
        self.assertIn('HRP-RES-2026-013  would qualify, left out by name', self.run_command())

    def test_a_tender_site_with_customer_handover_done_is_never_picked(self):
        self.assertNotIn(self.tender_site.pk, {s.pk for s in day_one.rule_sites()})

    def test_the_dry_run_writes_nothing_and_says_what_it_would_do(self):
        before = self.snapshot()
        out = self.run_command()
        self.assertEqual(self.snapshot(), before)
        self.assertIn('DRY RUN: 2 site(s) qualify.', out)
        self.assertIn(f'{self.project_a.project_id}', out)
        self.assertIn(f'date: {self.record_day:%d %b %Y} (not confirmed)', out)
        self.assertIn('Customer Handover Done  date: blank', out)
        self.assertIn('Dry run: nothing written.', out)
        self.assertIn("Compared with the ruling's 10: added ", out)

    def test_apply_writes_status_date_one_ledger_row_and_one_line_and_sends_nothing(self):
        with mock.patch('projects.project_status.notify') as sent:
            out = self.act(self.apply)
        sent.assert_not_called()
        self.assertEqual((self.notes, self.logs), ([], []))
        self.assertIn('Applied: 2', out)
        a, b = (Project.objects.get(pk=p.pk) for p in (self.project_a, self.project_b))
        self.assertEqual((a.status, a.commissioned_at), (COMPLETED, self.record_day))
        self.assertEqual((b.status, b.commissioned_at), (COMPLETED, None))
        for site in (a, b):
            rows = StatusTransition.objects.filter(subject_type=SUBJECT_PROJECT,
                                                   subject_id=site.pk, to_status=COMPLETED)
            self.assertEqual([(r.from_status, r.remark, r.actor_id) for r in rows],
                             [('Active', PS.DAY_ONE_LEDGER_REMARK, self.admin.pk)])
            lines = ActivityLog.objects.filter(project=site,
                                               action_code=PROJECT_COMPLETED_DAY_ONE_CODE)
            self.assertEqual(lines.count(), 1)
        self.assertIn('date not confirmed', ActivityLog.objects.get(
            project=a, action_code=PROJECT_COMPLETED_DAY_ONE_CODE).action)
        for other in (self.site_013, self.test_site, self.deleted_site, self.tender_site):
            self.assertEqual(Project.objects.get(pk=other.pk).status, 'Active')

    def test_only_an_active_admin_may_apply(self):
        before = self.snapshot()
        system_admin = _profile('sys_admin_x', 'System Admin')
        for actor in (self.ceo, self.pm_a, system_admin):
            with self.subTest(role=actor.role):
                with self.assertRaisesMessage(CommandError, 'is not an active Admin'):
                    self.apply(actor)
        self.admin.user.is_active = False
        self.admin.user.save(update_fields=['is_active'])
        with self.assertRaisesMessage(CommandError, 'is not an active Admin'):
            self.apply()
        with self.assertRaisesMessage(CommandError, '--actor'):
            self.run_command('--apply')
        self.assertEqual(self.snapshot(), before)
        with self.assertRaisesMessage(PS.ProjectStatusRefused, PS.DAY_ONE_NOT_ALLOWED):
            PS.mark_completed_day_one(self.project_b, self.ceo.user, None)

    def test_a_second_run_skips_the_completed_sites(self):
        ruling = (self.project_a.project_id, self.project_b.project_id)
        with mock.patch.object(day_one, 'RULING_SITES', ruling):
            self.assertIn('added none; missing none.', self.apply())
            before = self.snapshot()
            out = self.apply()
        self.assertEqual(self.snapshot(), before)
        self.assertIn('Applied: 0', out)
        self.assertIn('Already Completed (skipped): ', out)
        # The ruling's sites already Completed are accounted for, not "missing".
        self.assertIn('added none; missing none; already Completed 2.', out)

    def test_a_day_one_site_can_be_reopened_because_its_ledger_row_exists(self):
        self.apply()
        PS.reopen_project(self.project_b, self.pm_b.user, 'Panels still to be fixed')
        b = Project.objects.get(pk=self.project_b.pk)
        self.assertEqual((b.status, b.commissioned_at), ('Active', None))

    def test_one_site_failing_leaves_the_others_applied(self):
        real = day_one.mark_completed_day_one

        def failing(site, *args, **kwargs):
            if site.pk == self.project_a.pk:
                raise RuntimeError('disk full')
            return real(site, *args, **kwargs)

        with mock.patch.object(day_one, 'mark_completed_day_one', side_effect=failing):
            with self.assertRaisesMessage(CommandError, '1 site(s) not applied'):
                self.apply()
        self.assertEqual(Project.objects.get(pk=self.project_a.pk).status, 'Active')
        self.assertEqual(Project.objects.get(pk=self.project_b.pk).status, COMPLETED)

    def test_a_site_that_stops_qualifying_is_skipped_and_named(self):
        real = day_one.qualifying_sites
        calls = []

        def moving():
            calls.append(1)
            sites = real()
            return sites if len(calls) == 1 else sites.exclude(pk=self.project_b.pk)

        with mock.patch.object(day_one, 'qualifying_sites', side_effect=moving):
            out = self.apply()
        self.assertIn(f'Skipped, no longer qualifying: {self.project_b.project_id}', out)
        self.assertEqual(Project.objects.get(pk=self.project_b.pk).status, 'Active')
        self.assertEqual(Project.objects.get(pk=self.project_a.pk).status, COMPLETED)

    def test_the_writer_refuses_a_completed_site_and_a_future_date(self):
        with self.assertRaises(PS.ProjectStatusRefused):
            PS.mark_completed_day_one(self.project_b, self.admin.user,
                                      self.today + timedelta(days=1))
        PS.mark_completed_day_one(self.project_b, self.admin.user, None)
        with self.assertRaises(PS.ProjectStatusRefused):
            PS.mark_completed_day_one(self.project_b, self.admin.user, None)


# ---------------------------------------------------------------------------
# Q6 — the two activity codes
# ---------------------------------------------------------------------------

class ActivityCodeTests(OmFixture):

    def test_day_one_is_not_activity_and_the_completion_date_is(self):
        self.assertIn(PROJECT_COMPLETED_DAY_ONE_CODE, NON_ACTIVITY_CODES)
        self.assertFalse(is_human_activity(PROJECT_COMPLETED_DAY_ONE_CODE))
        self.assertNotIn(PROJECT_COMPLETION_DATE_RECORDED_CODE, NON_ACTIVITY_CODES)
        self.assertTrue(is_human_activity(PROJECT_COMPLETION_DATE_RECORDED_CODE))
        for code in (PROJECT_COMPLETED_DAY_ONE_CODE, PROJECT_COMPLETION_DATE_RECORDED_CODE):
            self.assertEqual(action_category(code), 'Site setup')
