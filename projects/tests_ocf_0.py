"""OCF-0 — activating a site never creates M1-M3 twice.

WHY THIS FILE EXISTS
--------------------
project_activate created M1, M2 and M3 whatever the site already held. A Draft can hold
them: the milestone card's "Create M1 / M2 / M3" button (milestone_create) and the amounts
save (set_milestone_amounts) both work on a Draft. Either one followed by Activate gave six
rows, and nothing in the database refuses that.

What is pinned here (Zuber's rulings, 30 Dec 2026):
* Z1. Activation creates only the missing milestones; an existing row keeps every column.
* Z2. A repeated or simultaneous activation gives one set. The site row is locked, and the
  Draft check and the permission check are asked again on the locked row, so a PM who was
  replaced a moment earlier is refused (A2).
* Z3. A name held twice: activation succeeds, adds nothing for it and logs a warning.
* Z5. A site with no milestones activates exactly as before.
* Q3. The creation log line names only what was created; nothing created, no line.
* RESCO and CAPEX activation create no milestones, as before.

Run with:
    python manage.py test projects.tests_ocf_0 --settings=solarpms.test_settings
SimultaneousActivationTests needs two real connections and row locks, so it is skipped on
SQLite. It runs under the real settings, on a throwaway Postgres test database:
    python manage.py test projects.tests_ocf_0
"""
import json
import threading
from datetime import date
from decimal import Decimal
from unittest import mock, skipUnless

from django.contrib.messages import get_messages
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from . import views
from .models import (
    ActivityLog, Notification, NotificationLog, PaymentMilestone, PaymentReceipt, Project,
    ProjectPhase, StatusTransition, Task,
)
from .tests_capex_template import _activate as activate_tender_site
from .tests_capex_template import _project as tender_site
from .tests_capex_template import _seed_capex, _seed_opex
from .tests_milestone_log import _client, _profile
from .utils import RESIDENTIAL_FINANCE_ASSIGNEE_EMAIL

ON_POSTGRES = connection.vendor == 'postgresql'

#: What activation gives a site that has none: name, description, amount, status.
STANDARD_ROWS = [
    ('M1', 'On Survey Completion', None, PaymentMilestone.PENDING),
    ('M2', 'On Material Supply', None, PaymentMilestone.PENDING),
    ('M3', 'On Commissioning', None, PaymentMilestone.PENDING),
]
ALREADY_ACTIVE = 'Project is already active.'


def _people(test):
    """The cast activation needs. The Finance user is required data: without that account
    a Residential activation raises and rolls back."""
    test.finance = _profile('ocf0_fin', 'Finance', email=RESIDENTIAL_FINANCE_ASSIGNEE_EMAIL)
    test.pm = _profile('ocf0_pm', 'PM')
    test.other_pm = _profile('ocf0_pm2', 'PM')
    test.bd = _profile('ocf0_bd', 'BD')
    test.designer = _profile('ocf0_design', 'Design')


def _draft_site(test):
    return Project.objects.create(
        customer_name='OCF Zero', status='Draft', project_type='Residential',
        customer_phone='9876543210', site_address='1 Sun Road', city='Lucknow',
        state='Uttar Pradesh', dc_capacity_kw=Decimal('5.00'), assigned_pm=test.pm,
        bd=test.bd, contract_value=Decimal('300000.00'))


class ActivationBase(TestCase):
    """One Draft Residential site with its PM, its BD and a designer."""

    def setUp(self):
        _people(self)
        self.site = _draft_site(self)

    def activate(self, actor=None):
        response = _client(actor or self.pm).post(
            reverse('project_activate', args=[self.site.project_id]),
            {'assigned_design_id': self.designer.pk})
        self.site.refresh_from_db()
        return response

    def full_rows(self):
        """Every column of every milestone of the site, so "untouched" means all of it."""
        return list(PaymentMilestone.objects.filter(project=self.site).order_by('pk').values())

    def standard_rows(self):
        return list(PaymentMilestone.objects.filter(project=self.site)
                    .order_by('milestone_name', 'pk')
                    .values_list('milestone_name', 'milestone_description', 'amount', 'status'))

    def names(self):
        return [row[0] for row in self.standard_rows()]

    def creation_lines(self):
        return list(ActivityLog.objects
                    .filter(project=self.site, action__startswith='Payment milestones')
                    .order_by('pk').values_list('action', 'action_code', 'actor_id'))

    def assertActivatedOnce(self):
        """Active, one template set, one ledger move, one "activated" line."""
        self.assertEqual(self.site.status, 'Active')
        self.assertEqual(self.site.assigned_design_id, self.designer.pk)
        self.assertEqual(ProjectPhase.objects.filter(project=self.site).count(), 9)
        self.assertEqual(Task.objects.filter(phase__project=self.site).count(), 52)
        self.assertEqual(StatusTransition.objects.filter(
            project=self.site, from_status='Draft', to_status='Active').count(), 1)
        self.assertEqual(ActivityLog.objects.filter(
            project=self.site, action_code='project_activated').count(), 1)


# ---------------------------------------------------------------------------
# Z5 — a site without milestones: nothing changes
# ---------------------------------------------------------------------------

class NoRowsTests(ActivationBase):
    """Passes on the code before OCF-0 too: that is what "exactly as today" means."""

    def test_rows_log_lines_and_notifications_are_the_same_as_before(self):
        response = self.activate()

        self.assertEqual([str(m) for m in get_messages(response.wsgi_request)],
                         ['Project activated. 52 tasks created. '
                          'Set the first task due date to calculate all dates.'])
        self.assertActivatedOnce()
        self.assertEqual(self.standard_rows(), STANDARD_ROWS)
        self.assertEqual({row['created_by_id'] for row in self.full_rows()}, {self.pm.pk})
        self.assertEqual(
            list(ActivityLog.objects.filter(project=self.site).order_by('pk')
                 .values_list('action', 'action_code', 'entity_type', 'entity_id', 'actor_id')),
            [(f'Activated project: {self.site.project_id}', 'project_activated', 'Project',
              self.site.pk, self.pm.pk),
             ('Payment milestones M1–M3 created', 'milestone_updated', 'Milestone',
              None, self.pm.pk)])
        self.assertEqual(Notification.objects.count(), 0)
        self.assertEqual(NotificationLog.objects.count(), 0)


# ---------------------------------------------------------------------------
# Z1 — existing rows are kept, only the missing ones are added
# ---------------------------------------------------------------------------

class ExistingRowsTests(ActivationBase):

    def test_amounts_saved_on_the_draft_are_kept_and_there_are_still_three(self):
        """The amounts route: the site's BD saves M1-M3 on the Draft, then Activate."""
        response = _client(self.bd).post(
            reverse('set_milestone_amounts', args=[self.site.project_id]),
            data=json.dumps({'m1_amount': 100000, 'm2_amount': 150000, 'm3_amount': 50000}),
            content_type='application/json')
        self.assertEqual(response.json(), {'success': True})
        before = self.full_rows()
        self.assertEqual(len(before), 3)

        self.activate()

        self.assertActivatedOnce()
        self.assertEqual(self.full_rows(), before)
        self.assertEqual(self.creation_lines(), [])   # Q3: nothing created, no line

    def test_the_create_button_on_the_draft_then_activate_gives_three(self):
        """The button route (A4): offered on the Draft page, pressed, then Activate."""
        client = _client(self.pm)
        page = client.get(reverse('project_overview', args=[self.site.project_id]))
        self.assertContains(page, 'Create M1 / M2 / M3')
        client.post(reverse('milestone_create', args=[self.site.project_id]))
        before = self.full_rows()
        self.assertEqual(self.standard_rows(), STANDARD_ROWS)
        self.assertEqual(len(self.creation_lines()), 1)

        self.activate()

        self.assertActivatedOnce()
        self.assertEqual(self.full_rows(), before)
        self.assertEqual(len(self.creation_lines()), 1)   # the button's line, no second one

    def test_only_m1_present_adds_m2_and_m3(self):
        m1 = PaymentMilestone.objects.create(
            project=self.site, milestone_name='M1', amount=Decimal('100000.00'))
        before = self.full_rows()

        self.activate()

        self.assertActivatedOnce()
        self.assertEqual([r for r in self.full_rows() if r['id'] == m1.pk], before)
        self.assertEqual(self.standard_rows()[1:], STANDARD_ROWS[1:])
        self.assertEqual(self.names(), ['M1', 'M2', 'M3'])
        self.assertEqual(self.creation_lines(), [
            ('Payment milestones created: M2, M3', 'milestone_updated', self.pm.pk)])

    def test_m1_with_a_recorded_receipt_keeps_it(self):
        m1 = PaymentMilestone.objects.create(
            project=self.site, milestone_name='M1', amount=Decimal('100000.00'))
        receipt = PaymentReceipt.objects.create(
            milestone=m1, status=PaymentReceipt.RECORDED, amount=Decimal('100000.00'),
            date_received=date(2026, 12, 20), mode=PaymentReceipt.UPI, recorded_by=self.bd)

        self.activate()

        self.assertActivatedOnce()
        self.assertEqual(self.names(), ['M1', 'M2', 'M3'])
        receipt.refresh_from_db()
        self.assertEqual(receipt.milestone_id, m1.pk)
        self.assertEqual(self.site.milestones.get(milestone_name='M1').pk, m1.pk)
        self.assertEqual(PaymentReceipt.objects.count(), 1)

    def test_status_dates_invoice_and_legacy_marks_are_kept(self):
        PaymentMilestone.objects.create(
            project=self.site, milestone_name='M1', milestone_description='Advance',
            amount=Decimal('100000.00'), amount_received=Decimal('99000.00'),
            variance_reason='Bank charge', due_date=date(2026, 11, 1),
            received_date=date(2026, 11, 3), status=PaymentMilestone.RECEIVED,
            created_by=self.bd, received_before_receipts=True,
            legacy_amount_received=Decimal('99000.00'), legacy_received_date=date(2026, 11, 3),
            legacy_marked_at=timezone.now())
        PaymentMilestone.objects.create(
            project=self.site, milestone_name='M2', amount=Decimal('150000.00'),
            invoice_date=date(2026, 12, 1), invoice_number='INV-7',
            invoice_amount=Decimal('149000.00'), status=PaymentMilestone.INVOICED)
        before = self.full_rows()

        self.activate()

        self.assertEqual(self.full_rows()[:2], before)
        self.assertEqual(self.names(), ['M1', 'M2', 'M3'])
        self.assertEqual([line[0] for line in self.creation_lines()],
                         ['Payment milestones created: M3'])


# ---------------------------------------------------------------------------
# Z3 — a name held twice
# ---------------------------------------------------------------------------

class DuplicateNameTests(ActivationBase):

    def test_activation_succeeds_adds_nothing_for_it_and_warns(self):
        for amount in ('100000.00', '90000.00'):
            PaymentMilestone.objects.create(project=self.site, milestone_name='M1',
                                            amount=Decimal(amount))
        before = self.full_rows()

        with self.assertLogs('projects.views', level='WARNING') as logs:
            self.activate()

        self.assertActivatedOnce()
        self.assertEqual(self.names(), ['M1', 'M1', 'M2', 'M3'])
        self.assertEqual(self.full_rows()[:2], before)
        self.assertEqual(logs.output, [
            f'WARNING:projects.views:project_activate: {self.site.project_id} already holds '
            f'more than one row for M1; none added'])


# ---------------------------------------------------------------------------
# Z2 and A2 — repeated activation, and what is asked again on the locked row
# ---------------------------------------------------------------------------

class LockedRowTests(ActivationBase):
    """Something changes AFTER the request first read the site and BEFORE it takes the lock.
    Reproduced by changing the database row straight after _active_project() returns."""

    def activate_after(self, **changes):
        """Activate as the PM, with `changes` written to the site inside that gap."""
        first_load = views._active_project

        def load_then_change(*args, **kwargs):
            project = first_load(*args, **kwargs)
            # The first check must run on the OLD values, so they are loaded before the
            # row changes underneath the request. A test-only write, no race to guard.
            self.assertEqual(project.assigned_pm, self.pm)
            Project.objects.filter(pk=project.pk).update(**changes)
            return project

        with mock.patch.object(views, '_active_project', load_then_change):
            return self.activate()

    def assertNothingWritten(self):
        self.assertIsNone(self.site.assigned_design_id)
        self.assertEqual(self.full_rows(), [])
        self.assertEqual(ProjectPhase.objects.filter(project=self.site).count(), 0)
        self.assertEqual(StatusTransition.objects.filter(project=self.site).count(), 0)
        self.assertEqual(ActivityLog.objects.filter(project=self.site).count(), 0)

    def test_a_second_activation_adds_nothing(self):
        self.activate()
        before = self.full_rows()
        response = self.activate()

        self.assertEqual([str(m) for m in get_messages(response.wsgi_request)],
                         [ALREADY_ACTIVE])
        self.assertActivatedOnce()
        self.assertEqual(self.full_rows(), before)
        self.assertEqual(len(self.creation_lines()), 1)

    def test_a_site_activated_in_the_gap_is_refused_with_the_usual_message(self):
        response = self.activate_after(status='Active')
        self.assertRedirects(response, reverse('project_overview', args=[self.site.project_id]),
                             fetch_redirect_response=False)
        self.assertEqual([str(m) for m in get_messages(response.wsgi_request)],
                         [ALREADY_ACTIVE])
        self.assertNothingWritten()

    def test_a_pm_replaced_in_the_gap_is_refused(self):
        response = self.activate_after(assigned_pm=self.other_pm)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.site.status, 'Draft')
        self.assertEqual(self.site.assigned_pm, self.other_pm)   # not written back
        self.assertNothingWritten()

    def test_a_site_deleted_in_the_gap_is_refused(self):
        response = self.activate_after(is_deleted=True)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.site.status, 'Draft')
        self.assertNothingWritten()

    def test_an_edit_saved_in_the_gap_is_not_overwritten(self):
        self.activate_after(city='Bhopal')
        self.assertEqual(self.site.city, 'Bhopal')
        self.assertActivatedOnce()


@skipUnless(ON_POSTGRES, 'needs two connections and row locks')
class SimultaneousActivationTests(TransactionTestCase):
    """A3: two real activations at once, each on its own Postgres connection."""

    def setUp(self):
        _people(self)
        self.site = _draft_site(self)
        self.coordinator = _profile('ocf0_coord', 'Project Coordinator')
        self.site.coordinators.add(self.coordinator)

    def test_one_set_of_everything_and_no_server_error(self):
        first_load, both_read_draft = views._active_project, threading.Barrier(2)

        def load_and_wait(*args, **kwargs):
            # Neither request goes on until both have read the site as Draft: the exact
            # overlap the unlocked check cannot see.
            project = first_load(*args, **kwargs)
            both_read_draft.wait(10)
            return project

        results = {}

        def activate(name, client):
            try:
                response = client.post(
                    reverse('project_activate', args=[self.site.project_id]),
                    {'assigned_design_id': self.designer.pk})
                results[name] = (response.status_code,
                                 [str(m) for m in get_messages(response.wsgi_request)])
            except Exception as exc:          # surfaced by the assertions below
                results[name] = exc
            finally:
                connection.close()            # this thread's own connection

        clients = {}
        for name, profile in (('pm', self.pm), ('coordinator', self.coordinator)):
            clients[name] = Client(SERVER_NAME='localhost', raise_request_exception=False)
            clients[name].force_login(profile.user)
        with mock.patch.object(views, '_active_project', load_and_wait):
            threads = [threading.Thread(target=activate, args=item) for item in clients.items()]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)

        self.site.refresh_from_db()
        counts = {
            'milestones': sorted(self.site.milestones.values_list('milestone_name', flat=True)),
            'phases': ProjectPhase.objects.filter(project=self.site).count(),
            'tasks': Task.objects.filter(phase__project=self.site).count(),
            'activated log lines': ActivityLog.objects.filter(
                project=self.site, action_code='project_activated').count(),
            'creation log lines': ActivityLog.objects.filter(
                project=self.site, action_code='milestone_updated').count(),
            'ledger moves': StatusTransition.objects.filter(
                project=self.site, to_status='Active').count(),
        }
        print(f'\n[two connections] responses: {results}\n[two connections] stored: {counts}')

        self.assertEqual([r[0] for r in results.values()], [302, 302])
        self.assertEqual(
            sorted(r[1][0] for r in results.values()),
            ['Project activated. 52 tasks created. '
             'Set the first task due date to calculate all dates.', ALREADY_ACTIVE])
        self.assertEqual(counts, {
            'milestones': ['M1', 'M2', 'M3'], 'phases': 9, 'tasks': 52,
            'activated log lines': 1, 'creation log lines': 1, 'ledger moves': 1})


# ---------------------------------------------------------------------------
# RESCO and CAPEX
# ---------------------------------------------------------------------------

class TenderSiteTests(TestCase):
    """opex_site_activate is not changed: no milestones created, existing ones left alone."""

    @classmethod
    def setUpTestData(cls):
        _seed_opex()
        _seed_capex()
        cls.pm = _profile('ocf0_tender_pm', 'PM')
        cls.designer = _profile('ocf0_tender_des', 'Design')

    def test_activation_creates_no_milestones(self):
        for project_type in ('OPEX', 'CAPEX'):
            with self.subTest(project_type=project_type):
                site = tender_site(project_type, self.pm, f'{project_type} Zero')
                activate_tender_site(self.pm, site)
                site.refresh_from_db()
                self.assertEqual(site.status, 'Active')
                self.assertTrue(Task.objects.filter(phase__project=site).exists())
                self.assertEqual(site.milestones.count(), 0)

    def test_the_residential_route_still_refuses_them(self):
        for project_type in ('OPEX', 'CAPEX'):
            with self.subTest(project_type=project_type):
                site = tender_site(project_type, self.pm, f'{project_type} Wrong Door')
                _client(self.pm).post(reverse('project_activate', args=[site.project_id]),
                                      {'assigned_design_id': self.designer.pk})
                site.refresh_from_db()
                self.assertEqual(site.status, 'Draft')
                self.assertEqual(site.milestones.count(), 0)
