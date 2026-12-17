"""
CX-B1 — cancel, undo, Mark Completed and reopen a Residential project; the task gate on
a closed site; the notifications; the warnings; the overview's buttons and the switch.

WHAT IS PINNED HERE
-------------------
    who        each action for the site's BD, another BD, an inactive BD, the PM, an
               active and an inactive coordinator, the CEO, the Admin, System Admin,
               Finance and SE; a site with no BD; an inactive assigned PM (F1)
    refusals   Draft, deleted, non-Residential, wrong starting status, empty / short /
               long reason, future date, date before activation, an active O&M handover
               (cancel Q7, reopen A3), no ledger row to return to
    writes     the status, commissioned_at set and cleared, one ledger row and one
               activity line per action, all rolled back together; undo and reopen
               return the ledger's from_status (Active, In Progress, On Hold)
    concurrency  the second of two cancels on the same stale row is refused after the lock
    gate (A5)  every kind on Cancelled refused except the three exceptions; on Completed
               add / rename / assign refused and the rest allowed; from_handover; live
               sites unchanged; the gate at the status helper and at the views
    alerts (A6)  recipients per event, actor and inactive people dropped, Finance
               fallback, O&M heads by flag AND role, no rupee amount, nothing on rollback
    warnings (P3)  content and pinned query counts
    screens (P4, F3)  buttons only for permitted viewers, POST only, the switch off hides
               the buttons and refuses the POSTs

Run with:
    python manage.py test projects.tests_cx_b1 --settings=solarpms.test_settings
"""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone

from . import permissions as P
from . import project_status as PS
from .models import (
    REASON_PROJECT_CANCEL_UNDONE, REASON_PROJECT_CANCELLED, REASON_PROJECT_COMPLETED,
    REASON_PROJECT_REOPENED, SUBJECT_PROJECT, ActivityLog, Comment, DCLineItem,
    DeliveryChallan, PaymentMilestone, PaymentRequest, Project,
    ResidentialHandover, StatusTransition, Task, Vendor, VendorOrder, VendorOrderSite,
)
from .tests_notify_migration_a import GoldenBase
from .tests_residential_baseline import _client_for, _profile
from .views import _TASK_STATUS_REFUSED, _apply_task_status_change

REASON = 'The customer withdrew the order.'
LIVE = override_settings(PROJECT_CLOSE_ACTIONS_LIVE=True)


@LIVE
class CxFixture(GoldenBase):
    """GoldenBase's Residential project A (pm_a, coord_a, se_a), with the shared BD set as
    its BD, plus: another BD, an inactive BD, an inactive coordinator on A, an O&M head,
    an O&M-flagged SE (wrong role: never a recipient), and Finance as the Finance Head."""

    def setUp(self):
        super().setUp()
        self.p = self.project_a
        Project.objects.filter(pk=self.p.pk).update(bd=self.bd)
        self.other_bd = _profile('bd_other', 'BD')
        self.inactive_bd = _profile('bd_gone', 'BD', is_active=False)
        self.inactive_coord = _profile('coord_gone', 'Project Coordinator', is_active=False)
        self.p.coordinators.add(self.inactive_coord)
        self.om_head = _profile('om_head', 'PM', is_om=True)
        self.om_se = _profile('om_se', 'Site Engineer', is_om=True)
        self.finance.is_finance_head = True
        self.finance.save(update_fields=['is_finance_head'])
        self.today = timezone.localdate()

    # -- helpers -------------------------------------------------------------

    def fresh(self, project=None):
        return Project.objects.select_related('assigned_pm__user', 'bd__user').get(
            pk=(project or self.p).pk)

    def set_status(self, status, project=None):
        Project.objects.filter(pk=(project or self.p).pk).update(status=status)

    def ledger(self, project=None):
        return list(StatusTransition.objects.filter(
            subject_type=SUBJECT_PROJECT, subject_id=(project or self.p).pk,
            reason_code__startswith='project_').order_by('pk'))

    def log_lines(self, code, project=None):
        return list(ActivityLog.objects.filter(project=project or self.p, action_code=code))

    def cancel(self, who, reason=REASON, project=None):
        return PS.cancel_project(self.fresh(project), who.user, reason)

    def complete(self, who, on=None, project=None, remark=''):
        return PS.complete_project(self.fresh(project), who.user, on or self.today, remark)

    def recipients(self, event):
        return {log.recipient_id for log in self.logs
                if log.event_code == event and log.channel == 'in_app'}

    def handover(self, project=None):
        return ResidentialHandover.objects.create(
            project=project or self.p, commissioning_date=self.today,
            net_meter_date=self.today, net_meter_document_name='m.pdf',
            net_meter_document_bucket='b', net_meter_document_path='p/m.pdf',
            customer_rep_name='R. Kumar', customer_signed_sheet_name='s.png',
            customer_signed_sheet_bucket='b', customer_signed_sheet_path='p/s.png',
            amc_type='none', recorded_by=self.pm_a)


# ---------------------------------------------------------------------------
# Who
# ---------------------------------------------------------------------------

class WhoTests(CxFixture):

    def check(self, helper, status, allowed, refused):
        self.set_status(status)
        project = self.fresh()
        for profile in allowed:
            self.assertTrue(helper(profile.user, project), profile.user.username)
        for profile in refused:
            self.assertFalse(helper(profile.user, project), profile.user.username)

    def test_cancel_is_the_site_bd_and_the_pm_side_only(self):
        self.check(P.user_can_cancel_project, 'Active',
                   allowed=[self.bd, self.pm_a, self.coord_a],
                   refused=[self.other_bd, self.inactive_bd, self.inactive_coord, self.ceo,
                            self.admin, self.sysadmin, self.finance, self.se_a, self.pm_b])

    def test_undo_complete_reopen_are_ceo_admin_and_pm_side(self):
        refused = [self.bd, self.other_bd, self.inactive_coord, self.sysadmin, self.finance,
                   self.se_a, self.pm_b]
        allowed = [self.ceo, self.admin, self.pm_a, self.coord_a]
        self.check(P.user_can_undo_cancel, 'Cancelled', allowed, refused)
        self.check(P.user_can_complete_project, 'Active', allowed, refused)
        self.check(P.user_can_reopen_project, 'Commissioned', allowed, refused)

    def test_an_inactive_site_bd_cannot_cancel(self):
        Project.objects.filter(pk=self.p.pk).update(bd=self.inactive_bd)
        self.assertFalse(P.user_can_cancel_project(self.inactive_bd.user, self.fresh()))

    def test_site_with_no_bd_is_the_pm_side_only(self):
        Project.objects.filter(pk=self.p.pk).update(bd=None)
        project = self.fresh()
        self.assertTrue(P.user_can_cancel_project(self.pm_a.user, project))
        self.assertFalse(P.user_can_cancel_project(self.bd.user, project))

    def test_an_inactive_or_re_roled_assigned_pm_is_refused(self):
        self.pm_a.is_active = False
        self.pm_a.save(update_fields=['is_active'])
        project = self.fresh()
        for helper in (P.user_can_cancel_project, P.user_can_complete_project):
            self.assertFalse(helper(self.pm_a.user, project))
        self.pm_a.is_active = True
        self.pm_a.role = 'Site Engineer'
        self.pm_a.save(update_fields=['is_active', 'role'])
        self.assertFalse(P.user_can_complete_project(self.pm_a.user, self.fresh()))

    def test_the_overview_can_manage_answer_is_used_without_a_query(self):
        project = self.fresh()
        coord_user, pm_user = self.coord_a.user, self.pm_a.user   # loaded outside the count
        coord_user.profile, pm_user.profile
        with self.assertNumQueries(0):
            self.assertTrue(P.user_can_cancel_project(coord_user, project, can_manage=True))
            self.assertTrue(P.user_can_complete_project(pm_user, project, can_manage=True))

    def test_the_writer_re_asks_who(self):
        with self.assertRaises(PS.ProjectStatusRefused):
            self.cancel(self.ceo)
        with self.assertRaises(PS.ProjectStatusRefused):
            self.complete(self.bd)
        self.assertEqual(self.fresh().status, 'Active')
        self.assertEqual(self.ledger(), [])

    def test_recipient_helpers_need_the_role_as_well_as_the_flag(self):
        self.assertEqual(set(P.active_om_heads()), {self.om_head})
        self.assertEqual(set(P.active_finance_heads()), {self.finance})
        self.finance.role = 'SCM'
        self.finance.save(update_fields=['role'])
        self.assertEqual(list(P.active_finance_heads()), [])

    def test_pm_side_recipients_drop_an_inactive_pm(self):
        self.assertEqual(P.active_pm_side_profiles(self.fresh()), [self.pm_a, self.coord_a])
        self.pm_a.is_active = False
        self.pm_a.save(update_fields=['is_active'])
        self.assertEqual(P.active_pm_side_profiles(self.fresh()), [self.coord_a])


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------

class RefusalTests(CxFixture):

    def assertRefused(self, fn, text=None):
        with self.assertRaises(PS.ProjectStatusRefused) as caught:
            fn()
        if text:
            self.assertIn(text, str(caught.exception))
        return str(caught.exception)

    def test_draft_and_wrong_starting_status(self):
        for status in ('Draft', 'Cancelled', 'Commissioned'):
            self.set_status(status)
            self.assertRefused(lambda: self.cancel(self.pm_a), 'can be cancelled')
        for status in ('Draft', 'On Hold', 'Cancelled', 'Commissioned'):
            self.set_status(status)
            self.assertRefused(lambda: self.complete(self.pm_a), 'marked Completed')
        self.set_status('Active')
        self.assertRefused(lambda: PS.undo_cancel(self.fresh(), self.pm_a.user, REASON),
                           'nothing to undo')
        self.assertRefused(lambda: PS.reopen_project(self.fresh(), self.pm_a.user, REASON),
                           'nothing to reopen')

    def test_deleted_and_non_residential(self):
        Project.objects.filter(pk=self.p.pk).update(project_type='OPEX')
        self.assertRefused(lambda: self.cancel(self.pm_a), PS.NOT_RESIDENTIAL_MESSAGE)
        self.assertFalse(P.user_can_cancel_project(self.pm_a.user, self.fresh()))
        Project.objects.filter(pk=self.p.pk).update(project_type='Residential', is_deleted=True)
        self.assertRefused(lambda: self.complete(self.pm_a), PS.NOT_RESIDENTIAL_MESSAGE)

    def test_reason_length(self):
        for bad in ('', '   ', 'too short', 'x' * 501):
            self.assertRefused(lambda: self.cancel(self.pm_a, bad), PS.REASON_MESSAGE)
        self.assertEqual(self.fresh().status, 'Active')
        self.assertEqual(self.ledger(), [])
        self.cancel(self.pm_a, 'x' * 500)
        self.assertEqual(self.fresh().status, 'Cancelled')

    def test_reason_is_trimmed_and_ten_is_enough(self):
        self.cancel(self.pm_a, '  abcdefghij  ')
        self.assertEqual(self.ledger()[0].remark, 'abcdefghij')

    def test_dates(self):
        self.assertRefused(lambda: PS.complete_project(self.fresh(), self.pm_a.user, None),
                           'Give the date')
        self.assertRefused(lambda: self.complete(self.pm_a, self.today + timedelta(days=1)),
                           'future')
        Project.objects.filter(pk=self.p.pk).update(
            activated_at=timezone.now() - timedelta(days=10))
        self.assertRefused(lambda: self.complete(self.pm_a, self.today - timedelta(days=20)),
                           'before the site was activated')
        self.complete(self.pm_a, self.today - timedelta(days=5))
        self.assertEqual(self.fresh().commissioned_at, self.today - timedelta(days=5))

    def test_an_active_handover_refuses_cancel_and_reopen(self):
        row = self.handover()
        self.assertRefused(lambda: self.cancel(self.pm_a), PS.HANDOVER_MESSAGE)
        self.complete(self.pm_a)
        self.assertRefused(lambda: PS.reopen_project(self.fresh(), self.pm_a.user, REASON),
                           PS.HANDOVER_MESSAGE)
        ResidentialHandover.objects.filter(pk=row.pk).update(
            withdrawn_at=timezone.now(), withdrawn_by=self.pm_a, withdraw_reason='mistake')
        PS.reopen_project(self.fresh(), self.pm_a.user, REASON)
        self.assertEqual(self.fresh().status, 'Active')

    def test_no_ledger_row_to_return_to(self):
        self.set_status('Cancelled')
        self.assertRefused(lambda: PS.undo_cancel(self.fresh(), self.ceo.user, REASON),
                           'no recorded move into Cancelled')
        self.set_status('Commissioned')
        self.assertRefused(lambda: PS.reopen_project(self.fresh(), self.ceo.user, REASON),
                           'no recorded move into Completed')


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------

class WriteTests(CxFixture):

    def test_cancel_writes_status_ledger_and_log(self):
        self.cancel(self.bd)
        self.assertEqual(self.fresh().status, 'Cancelled')
        [row] = self.ledger()
        self.assertEqual((row.from_status, row.to_status, row.reason_code, row.remark,
                          row.actor_id, row.actor_role_code),
                         ('Active', 'Cancelled', REASON_PROJECT_CANCELLED, REASON,
                          self.bd.pk, 'BD'))
        [line] = self.log_lines('project_cancelled')
        self.assertIn(REASON, line.action)
        self.assertEqual((line.actor_id, line.entity_type, line.entity_id),
                         (self.bd.pk, 'Project', self.p.pk))

    def test_complete_sets_and_reopen_clears_commissioned_at(self):
        self.complete(self.coord_a, remark='Net meter fitted.')
        project = self.fresh()
        self.assertEqual((project.status, project.commissioned_at),
                         ('Commissioned', self.today))
        self.assertEqual(project.get_status_display(), 'Completed')
        self.assertEqual(len(self.log_lines('project_completed')), 1)
        PS.reopen_project(project, self.ceo.user, REASON)
        project = self.fresh()
        self.assertEqual((project.status, project.commissioned_at), ('Active', None))
        self.assertEqual([r.reason_code for r in self.ledger()],
                         [REASON_PROJECT_COMPLETED, REASON_PROJECT_REOPENED])
        self.assertEqual(len(self.log_lines('project_reopened')), 1)

    def test_undo_returns_the_status_it_was_cancelled_from(self):
        for status in ('Active', 'In Progress', 'On Hold'):
            self.set_status(status)
            self.cancel(self.pm_a)
            PS.undo_cancel(self.fresh(), self.admin.user, REASON)
            self.assertEqual(self.fresh().status, status)
        self.assertEqual(self.ledger()[-1].reason_code, REASON_PROJECT_CANCEL_UNDONE)
        self.assertEqual(len(self.log_lines('project_cancel_undone')), 3)

    def test_reopen_returns_the_status_it_was_completed_from(self):
        for status in ('Active', 'In Progress'):
            self.set_status(status)
            self.complete(self.pm_a)
            PS.reopen_project(self.fresh(), self.pm_a.user, REASON)
            self.assertEqual(self.fresh().status, status)

    def test_an_exception_after_the_status_write_leaves_nothing(self):
        with mock.patch('projects.project_status.log_activity',
                        side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                self.cancel(self.pm_a)
        self.assertEqual(self.fresh().status, 'Active')
        self.assertEqual(self.ledger(), [])
        self.assertEqual(self.log_lines('project_cancelled'), [])

    def test_two_cancels_the_second_is_refused_after_the_lock(self):
        stale = self.fresh()
        PS.cancel_project(stale, self.pm_a.user, REASON)
        with self.assertRaises(PS.ProjectStatusRefused) as caught:
            PS.cancel_project(stale, self.coord_a.user, REASON)
        self.assertIn('This site is Cancelled', str(caught.exception))
        self.assertEqual(len(self.ledger()), 1)


# ---------------------------------------------------------------------------
# The task gate (A5)
# ---------------------------------------------------------------------------

class GateTests(CxFixture):

    ALL_KINDS = sorted(P.TASK_WRITE_KINDS)

    def any_task(self, role=None):
        qs = Task.objects.filter(phase__project=self.p, is_not_applicable=False,
                                 status=Task.NOT_STARTED)
        if role:
            qs = qs.filter(assigned_role=role)
        return qs.exclude(task_name=ResidentialHandover.TASK_NAME).order_by('pk').first()

    def apply(self, task, new_status, profile, **kw):
        project = self.fresh()
        request = RequestFactory().post('/', {'status': new_status})
        request.user = profile.user
        request.session = {}
        request._messages = FallbackStorage(request)
        outcome = _apply_task_status_change(task, new_status, profile, request, project, **kw)
        return outcome, [str(m) for m in request._messages]

    def test_helper_on_each_status(self):
        project = self.fresh()
        task = self.any_task()
        for kind in self.ALL_KINDS:
            self.assertTrue(P.site_task_write_allowed(project, kind, user=self.pm_a.user,
                                                      task=task))
        project.status = 'Cancelled'
        for kind in self.ALL_KINDS:
            self.assertFalse(P.site_task_write_allowed(project, kind, user=self.pm_a.user,
                                                       task=task), kind)
            self.assertTrue(P.site_task_write_allowed(project, kind, from_milestone=True))
        self.assertFalse(P.site_task_write_allowed(project, P.TASK_WRITE_STATUS,
                                                   from_handover=True))
        project.status = 'Commissioned'
        for kind in self.ALL_KINDS:
            expected = kind not in {'add', 'rename', 'assign'}
            self.assertEqual(P.site_task_write_allowed(project, kind), expected, kind)
        self.assertTrue(P.site_task_write_allowed(project, P.TASK_WRITE_STATUS,
                                                  from_handover=True))
        with self.assertRaises(ValueError):
            P.site_task_write_allowed(project, 'teleport')

    def test_finance_task_moved_by_finance_on_a_cancelled_site(self):
        project = self.fresh()
        project.status = 'Cancelled'
        finance_task = Task(assigned_role='Finance')
        pm_task = Task(assigned_role='PM')
        self.assertTrue(P.site_task_write_allowed(project, P.TASK_WRITE_STATUS,
                                                  user=self.finance.user, task=finance_task))
        self.assertFalse(P.site_task_write_allowed(project, P.TASK_WRITE_STATUS,
                                                   user=self.pm_a.user, task=finance_task))
        self.assertFalse(P.site_task_write_allowed(project, P.TASK_WRITE_STATUS,
                                                   user=self.finance.user, task=pm_task))
        self.assertFalse(P.site_task_write_allowed(project, P.TASK_WRITE_ASSIGN,
                                                   user=self.finance.user, task=finance_task))
        self.finance.is_active = False
        self.finance.save(update_fields=['is_active'])
        self.finance.user.refresh_from_db()
        self.assertFalse(P.site_task_write_allowed(project, P.TASK_WRITE_STATUS,
                                                   user=self.finance.user, task=finance_task))

    def test_the_status_helper_refuses_on_a_cancelled_site(self):
        task = self.any_task('PM')
        self.set_status('Cancelled')
        outcome, msgs = self.apply(task, Task.IN_PROGRESS, self.pm_a)
        self.assertEqual(outcome, _TASK_STATUS_REFUSED)
        self.assertIn(PS.CANCELLED_TASK_REFUSAL, msgs)
        task.refresh_from_db()
        self.assertEqual(task.status, Task.NOT_STARTED)
        # The milestone path passes the gate (whatever later rungs decide).
        _, msgs = self.apply(task, Task.IN_PROGRESS, self.pm_a, from_milestone=True)
        self.assertNotIn(PS.CANCELLED_TASK_REFUSAL, msgs)

    def test_the_status_helper_allows_moves_on_a_completed_site(self):
        task = self.any_task('PM')
        # An unrelated rule wants a due date before In Progress; give it one.
        Task.objects.filter(pk=task.pk).update(due_date=self.today + timedelta(days=2))
        task.refresh_from_db()
        self.set_status('Commissioned')
        _, msgs = self.apply(task, Task.IN_PROGRESS, self.pm_a)
        self.assertNotIn(PS.COMPLETED_TASK_REFUSAL, msgs, msgs)
        task.refresh_from_db()
        self.assertEqual(task.status, Task.IN_PROGRESS)

    def test_views_on_a_cancelled_site_write_nothing(self):
        task = self.any_task('PM')
        Task.objects.filter(pk=task.pk).update(assigned_to=self.pm_a)
        self.set_status('Cancelled')
        c = _client_for(self.pm_a)
        pid = self.p.project_id
        before_due = task.due_date

        c.post(reverse('task_set_due_date', args=[pid, task.pk]),
               {'due_date': (self.today + timedelta(days=3)).isoformat()})
        c.post(reverse('task_assign', args=[pid, task.pk]), {'assigned_to': self.coord_a.pk})
        c.post(reverse('task_set_not_applicable', args=[pid, task.pk]),
               {'not_applicable': '1', 'not_applicable_reason': 'Out of scope now.'})
        c.post(reverse('create_task_comment', args=[pid, task.pk]), {'body': 'hello'})

        task.refresh_from_db()
        self.assertEqual(task.due_date, before_due)
        self.assertEqual(task.assigned_to_id, self.pm_a.pk)
        self.assertFalse(task.is_not_applicable)
        self.assertFalse(Comment.objects.filter(task=task).exists())
        response = c.get(reverse('task_add', args=[pid]), follow=True)
        self.assertContains(response, PS.CANCELLED_TASK_REFUSAL)

    def test_views_on_a_completed_site(self):
        task = self.any_task('PM')
        Task.objects.filter(pk=task.pk).update(assigned_to=self.pm_a)
        self.set_status('Commissioned')
        c = _client_for(self.pm_a)
        pid = self.p.project_id
        new_due = self.today + timedelta(days=3)

        c.post(reverse('task_assign', args=[pid, task.pk]), {'assigned_to': self.coord_a.pk})
        c.post(reverse('task_set_due_date', args=[pid, task.pk]),
               {'due_date': new_due.isoformat()})
        c.post(reverse('create_task_comment', args=[pid, task.pk]), {'body': 'closing note'})
        task.refresh_from_db()
        self.assertEqual(task.assigned_to_id, self.pm_a.pk)      # assign refused
        self.assertEqual(task.due_date, new_due)                  # due date allowed
        self.assertTrue(Comment.objects.filter(task=task).exists())  # comment allowed


# ---------------------------------------------------------------------------
# Notifications (A6)
# ---------------------------------------------------------------------------

class AlertTests(CxFixture):

    def test_cancel_and_undo_recipients(self):
        ceo_gone = _profile('ceo_gone', 'CEO', is_active=False)
        fin2 = _profile('fin_two', 'Finance')
        self.act(lambda: self.cancel(self.pm_a))
        expected = {self.ceo.pk, self.finance.pk, self.bd.pk, self.coord_a.pk}
        self.assertEqual(self.recipients(PS.EVENT_CANCELLED), expected)
        self.assertNotIn(ceo_gone.pk, self.recipients(PS.EVENT_CANCELLED))
        self.assertNotIn(fin2.pk, self.recipients(PS.EVENT_CANCELLED))
        self.act(lambda: PS.undo_cancel(self.fresh(), self.ceo.user, REASON))
        self.assertEqual(self.recipients(PS.EVENT_CANCEL_UNDONE),
                         {self.finance.pk, self.bd.pk, self.pm_a.pk, self.coord_a.pk})

    def test_finance_fallback_when_no_finance_head(self):
        fin2 = _profile('fin_two', 'Finance')
        self.finance.is_finance_head = False
        self.finance.save(update_fields=['is_finance_head'])
        self.act(lambda: self.cancel(self.pm_a))
        self.assertTrue({self.finance.pk, fin2.pk} <= self.recipients(PS.EVENT_CANCELLED))

    def test_complete_tells_the_om_heads_only(self):
        self.act(lambda: self.complete(self.coord_a))
        self.assertEqual(self.recipients(PS.EVENT_OM_HANDOVER_READY), {self.om_head.pk})

    def test_reopen_recipients(self):
        self.complete(self.pm_a)
        self.act(lambda: PS.reopen_project(self.fresh(), self.ceo.user, REASON))
        self.assertEqual(self.recipients(PS.EVENT_REOPENED),
                         {self.om_head.pk, self.pm_a.pk, self.coord_a.pk, self.bd.pk})

    def test_an_inactive_pm_is_not_told(self):
        self.pm_a.is_active = False
        self.pm_a.save(update_fields=['is_active'])
        self.act(lambda: self.cancel(self.coord_a))
        self.assertNotIn(self.pm_a.pk, self.recipients(PS.EVENT_CANCELLED))

    def test_no_amount_in_any_text_and_money_is_yes_or_no(self):
        PaymentMilestone.objects.filter(project=self.p, milestone_name='M1').update(
            status=PaymentMilestone.RECEIVED, amount_received=Decimal('50000'))
        self.act(lambda: self.cancel(self.pm_a))
        messages = [log.message for log in self.logs]
        self.assertTrue(messages)
        self.assertTrue(all('₹' not in m and '50,000' not in m and '50000' not in m
                            for m in messages))
        self.assertTrue(any('Money received: yes' in m for m in messages))

    def test_nothing_is_sent_when_the_move_rolls_back(self):
        def failing():
            with mock.patch('projects.project_status.log_activity',
                            side_effect=RuntimeError('boom')):
                try:
                    self.cancel(self.pm_a)
                except RuntimeError:
                    pass
        self.act(failing)
        self.assertEqual(self.logs, [])
        self.assertEqual(self.notes, [])


# ---------------------------------------------------------------------------
# Warnings (P3)
# ---------------------------------------------------------------------------

class WarningTests(CxFixture):

    def add_material_and_money(self):
        challan = DeliveryChallan.objects.create(project=self.p, dc_number='DC-1',
                                                 dc_date=self.today, status='Expected')
        DCLineItem.objects.create(challan=challan, boq_category='BOS', item_description='Cable',
                                  ordered_quantity=Decimal('10'), received_quantity=Decimal('4'))
        DCLineItem.objects.create(challan=challan, boq_category='BOS', item_description='Lugs',
                                  ordered_quantity=Decimal('5'), received_quantity=Decimal('5'))
        vendor = Vendor.objects.create(name='Volt Ltd', contact_person='A', phone='9000000001')
        order = VendorOrder.objects.create(vendor=vendor, project_type='Residential',
                                           po_number='PO-1', total_amount=Decimal('120000'),
                                           created_by=self.pm_a)
        VendorOrderSite.objects.create(order=order, project=self.p)
        PaymentRequest.objects.create(project=self.p, vendor=vendor, vendor_order=order,
                                      amount=Decimal('30000'), requested_by=self.scm.user)
        PaymentMilestone.objects.filter(project=self.p, milestone_name='M1').update(
            status=PaymentMilestone.RECEIVED, amount_received=Decimal('75000'))
        PaymentMilestone.objects.filter(project=self.p, milestone_name='M2').update(
            status=PaymentMilestone.INVOICED, invoice_amount=Decimal('60000'))

    def test_cancel_warning_content_and_query_count(self):
        self.add_material_and_money()
        project = self.fresh()
        with self.assertNumQueries(8):
            warning = PS.cancel_warning(project)
        text = '\n'.join(warning['lines'])
        self.assertIn('open tasks. They stay as they are and can no longer be changed.', text)
        self.assertIn('Material: 1 delivery challan (1 Expected); 1 line not fully received.',
                      text)
        self.assertIn('1 vendor order worth ₹1,20,000.', text)
        self.assertIn('Payment requests: 1 open (₹30,000), 0 paid (₹0).', text)
        self.assertIn('Client money received: ₹75,000. Finance will need to refund it.', text)
        self.assertNotIn('goods receipt', text)
        self.assertNotIn('contractor bill', text)
        self.assertTrue(warning['footer'].startswith('Nothing is changed or blocked'))

    def test_multi_site_order_says_it_is_the_whole_order_value(self):
        # Build answer 3: an order that also names another site keeps the same count and
        # the same query count; only the wording changes.
        self.add_material_and_money()
        other = Project.objects.create(
            customer_name='Gamma Villa', customer_phone='9876543210',
            site_address='2 Sun Road', city='Delhi', project_type='Residential',
            status='Active')
        VendorOrderSite.objects.create(order=VendorOrder.objects.get(po_number='PO-1'),
                                       project=other)
        project = self.fresh()
        with self.assertNumQueries(8):
            warning = PS.cancel_warning(project)
        self.assertIn('1 vendor order worth ₹1,20,000 (whole order value; some orders '
                      'cover other sites too).', warning['lines'])

    @override_settings(CLIENT_RECEIPTS_LIVE=True)
    def test_cancel_warning_with_receipts_on_is_one_query_more(self):
        project = self.fresh()
        with self.assertNumQueries(9):
            PS.cancel_warning(project)

    def test_complete_warning_content_and_query_count(self):
        self.add_material_and_money()
        project = self.fresh()
        with self.assertNumQueries(5):
            warning = PS.complete_warning(project)
        text = '\n'.join(warning['lines'])
        self.assertIn('They stay open for closing paperwork; no new tasks or assignments.', text)
        self.assertIn('₹60,000 invoiced and not yet collected', text)
        self.assertIn('Material: 1 delivery challan line not fully received.', text)
        self.assertIn('Vendors still owed: ₹30,000.', text)
        open_roles = text.split('(')[1].split(')')[0]
        self.assertNotIn('Customer Handover', open_roles)

    def test_complete_warning_leaves_out_customer_handover(self):
        Task.objects.filter(phase__project=self.p).update(status=Task.DONE)
        Task.objects.filter(phase__project=self.p,
                            template_task__code=ResidentialHandover.TASK_CODE).update(
            status=Task.NOT_STARTED)
        PaymentMilestone.objects.filter(project=self.p).update(status=PaymentMilestone.RECEIVED)
        warning = PS.complete_warning(self.fresh())
        self.assertEqual(warning['lines'], [])
        self.assertEqual(warning['empty'], 'Nothing open on this site.')


# ---------------------------------------------------------------------------
# Screens (P4) and the switch (F3)
# ---------------------------------------------------------------------------

class ScreenTests(CxFixture):

    BUTTONS = ('markCompletedBtn', 'cancelProjectBtn', 'undoCancelBtn', 'reopenProjectBtn')

    def page(self, profile):
        return _client_for(profile).get(reverse('project_overview', args=[self.p.project_id]))

    def shown(self, response):
        html = response.content.decode()
        return {b for b in self.BUTTONS if f'id="{b}"' in html}

    def test_buttons_only_for_permitted_viewers(self):
        self.assertEqual(self.shown(self.page(self.pm_a)), {'markCompletedBtn', 'cancelProjectBtn'})
        self.assertEqual(self.shown(self.page(self.bd)), {'cancelProjectBtn'})
        self.assertEqual(self.shown(self.page(self.ceo)), {'markCompletedBtn'})
        self.assertEqual(self.shown(self.page(self.se_a)), set())
        self.assertEqual(self.shown(self.page(self.finance)), set())
        self.set_status('Cancelled')
        self.assertEqual(self.shown(self.page(self.pm_a)), {'undoCancelBtn'})
        self.set_status('Commissioned')
        self.assertEqual(self.shown(self.page(self.admin)), {'reopenProjectBtn'})

    def test_the_modal_renders_its_warning_and_is_mobile_safe(self):
        response = self.page(self.pm_a)
        self.assertContains(response, 'id="cancelProjectModal"')
        self.assertContains(response, 'Before you cancel this site')
        self.assertContains(response, 'Before you mark this site Completed')
        self.assertContains(response, 'modal-fullscreen-sm-down')
        self.assertContains(response, 'name="completed_on"')
        self.assertContains(response, 'alpinejs')

    def test_post_only(self):
        c = _client_for(self.pm_a)
        for name in ('project_cancel', 'project_undo_cancel', 'project_complete',
                     'project_reopen'):
            self.assertEqual(c.get(reverse(name, args=[self.p.project_id])).status_code, 405)

    def test_post_round_trip(self):
        c = _client_for(self.pm_a)
        response = c.post(reverse('project_cancel', args=[self.p.project_id]),
                          {'reason': REASON}, follow=True)
        self.assertContains(response, 'is cancelled.')
        self.assertEqual(self.fresh().status, 'Cancelled')
        response = c.post(reverse('project_undo_cancel', args=[self.p.project_id]),
                          {'reason': 'x'}, follow=True)
        self.assertContains(response, PS.REASON_MESSAGE)
        self.assertEqual(self.fresh().status, 'Cancelled')

    def test_complete_post_with_a_bad_date(self):
        c = _client_for(self.pm_a)
        c.post(reverse('project_complete', args=[self.p.project_id]),
               {'completed_on': 'not-a-date'})
        self.assertEqual(self.fresh().status, 'Active')
        c.post(reverse('project_complete', args=[self.p.project_id]),
               {'completed_on': self.today.isoformat()})
        self.assertEqual(self.fresh().status, 'Commissioned')

    def test_an_outsider_gets_404(self):
        response = _client_for(self.pm_b).post(
            reverse('project_cancel', args=[self.p.project_id]), {'reason': REASON})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.fresh().status, 'Active')

    def test_tender_site_shows_no_button(self):
        Project.objects.filter(pk=self.p.pk).update(project_type='OPEX')
        self.assertEqual(self.shown(self.page(self.pm_a)), set())


@override_settings(PROJECT_CLOSE_ACTIONS_LIVE=False)
class SwitchOffTests(CxFixture):
    """F3: switched off, no button and no write, whoever asks."""

    def test_buttons_hidden_and_post_refused(self):
        response = _client_for(self.pm_a).get(
            reverse('project_overview', args=[self.p.project_id]))
        self.assertNotContains(response, 'cancelProjectBtn')
        self.assertNotContains(response, 'markCompletedBtn')
        self.assertNotContains(response, 'alpinejs')
        response = _client_for(self.pm_a).post(
            reverse('project_cancel', args=[self.p.project_id]), {'reason': REASON},
            follow=True)
        self.assertContains(response, PS.NOT_LIVE_MESSAGE)
        self.assertEqual(self.fresh().status, 'Active')
        self.assertEqual(self.ledger(), [])

    def test_the_switch_reads_the_setting(self):
        self.assertFalse(PS.close_actions_live())
        with self.settings(PROJECT_CLOSE_ACTIONS_LIVE=True):
            self.assertTrue(PS.close_actions_live())
