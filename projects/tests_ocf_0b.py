"""OCF-0b — one milestone per name per site, enforced by the database.

WHY THIS FILE EXISTS
--------------------
OCF-0 made activation create only the missing milestones, under the site's row lock. The
"Create M1 / M2 / M3" button (milestone_create) and the amounts save (set_milestone_amounts)
took no lock, so either could still make a second set at the same instant as an activation.

What is pinned here (Zuber's rulings, 30 Dec 2026):
* Y1. The database refuses a second milestone of one name on one site.
* Y2, Q3. The migration removes a later row only when it is empty and its site is deleted.
* Y3. Any other duplicate stops the migration; nothing is removed and the site is named.
* Y4, Q1. Button, amounts save and activation wait for one another.
* A3. An amounts save and a receipt being recorded or confirmed at the same moment both
  succeed. With the plain row lock Postgres failed one of them ("deadlock detected").
* A4. Of two amounts saves at once, the second works from what the first one saved.
* A5, A6. Refusals, messages and the treatment of every site status are unchanged.
* Y6. Reversing the migration drops the rule and recreates nothing.

Run with:
    python manage.py test projects.tests_ocf_0b --settings=solarpms.test_settings
The migration itself and the two-connection tests need Postgres, so they are skipped on
SQLite. They run under the real settings, on a throwaway Postgres test database:
    python manage.py test projects.tests_ocf_0b
"""
import json
import threading
from datetime import date
from decimal import Decimal
from importlib import import_module
from unittest import mock, skipUnless

from django.apps import apps
from django.contrib.messages import get_messages
from django.db import IntegrityError, connection, transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import receipts, views
from .models import (
    ActivityLog, PaymentMilestone, PaymentReceipt, Project, StatusTransition,
)
from .tests_milestone_log import _client, _profile
from .utils import RESIDENTIAL_FINANCE_ASSIGNEE_EMAIL

migration_0183 = import_module('projects.migrations.0183_ocf0b_one_milestone_per_name')

ON_POSTGRES = connection.vendor == 'postgresql'
RULE = 'one_milestone_per_name_per_site'
NAMES = ['M1', 'M2', 'M3']
EQUAL = {'m1_amount': 100000, 'm2_amount': 100000, 'm3_amount': 100000}

CREATED = 'Payment milestones created.'
ALREADY_THERE = 'Milestones already exist for this project.'
NOT_THE_BD = "Only this site's BD can set the amounts. No change was made."
RESIDENTIAL_ONLY = 'Milestone amounts are set on Residential sites only. No change was made.'


def _people(test):
    """The Finance user is required data: a Residential activation needs that account."""
    test.finance = _profile('ocf0b_fin', 'Finance', email=RESIDENTIAL_FINANCE_ASSIGNEE_EMAIL)
    test.pm = _profile('ocf0b_pm', 'PM')
    test.other_pm = _profile('ocf0b_pm2', 'PM')
    test.bd = _profile('ocf0b_bd', 'BD')
    test.other_bd = _profile('ocf0b_bd2', 'BD')
    test.designer = _profile('ocf0b_design', 'Design')


def _site(test, **changes):
    values = dict(
        customer_name='OCF Zero B', status='Draft', project_type='Residential',
        customer_phone='9876543210', site_address='1 Sun Road', city='Lucknow',
        state='Uttar Pradesh', dc_capacity_kw=Decimal('5.00'), assigned_pm=test.pm,
        bd=test.bd, contract_value=Decimal('300000.00'))
    return Project.objects.create(**{**values, **changes})


class Writers:
    """The three writers of milestones, called as their users call them."""

    def press_button(self, client):
        response = client.post(reverse('milestone_create', args=[self.site.project_id]))
        return response.status_code, [str(m) for m in get_messages(response.wsgi_request)]

    def save_amounts(self, client, **amounts):
        response = client.post(
            reverse('set_milestone_amounts', args=[self.site.project_id]),
            json.dumps(amounts or EQUAL), content_type='application/json')
        body = (response.json() if response['Content-Type'] == 'application/json' else None)
        return response.status_code, body

    def activate(self, client):
        response = client.post(reverse('project_activate', args=[self.site.project_id]),
                               {'assigned_design_id': self.designer.pk})
        return response.status_code, [str(m) for m in get_messages(response.wsgi_request)]

    def rows(self):
        """Every column of every milestone of the site, so "untouched" means all of it."""
        return list(PaymentMilestone.objects.filter(project=self.site)
                    .order_by('milestone_name', 'pk').values())

    def names(self):
        return [row['milestone_name'] for row in self.rows()]

    def amounts(self):
        return [row['amount'] for row in self.rows()]

    def lines(self):
        """The site's milestone log lines, oldest first."""
        return list(ActivityLog.objects.filter(project=self.site, entity_type='Milestone')
                    .order_by('pk').values_list('action', flat=True))


class WriterBase(Writers, TestCase):

    def setUp(self):
        _people(self)
        self.site = _site(self)


# ---------------------------------------------------------------------------
# Y1 — the database rule
# ---------------------------------------------------------------------------

class DatabaseRuleTests(WriterBase):

    def test_a_second_row_of_one_name_is_refused(self):
        PaymentMilestone.objects.create(project=self.site, milestone_name='M1')
        with self.assertRaises(IntegrityError), transaction.atomic():
            PaymentMilestone.objects.create(project=self.site, milestone_name='M1')
        self.assertEqual(self.names(), ['M1'])

    def test_two_sites_may_both_hold_m1(self):
        for site in (self.site, _site(self)):
            PaymentMilestone.objects.create(project=site, milestone_name='M1')
        self.assertEqual(PaymentMilestone.objects.filter(milestone_name='M1').count(), 2)


# ---------------------------------------------------------------------------
# Y2, Q3 — which later row counts as empty
# ---------------------------------------------------------------------------

def _receipt(row, profile):
    PaymentReceipt.objects.create(
        milestone=row, status=PaymentReceipt.RECORDED, amount=Decimal('1.00'),
        date_received=date.today(), mode=PaymentReceipt.CASH, recorded_by=profile)


def _history(row, profile):
    StatusTransition.objects.create(project=row.project, subject_type='payment_milestone',
                                    subject_id=row.pk, to_status='Pending')


def _log_line(row, profile):
    ActivityLog.objects.create(project=row.project, actor=profile, action='M1: changed',
                               entity_type='Milestone', entity_id=row.pk)


#: (what is broken, the column values that break it, the reason the message must give).
COLUMN_CASES = [
    ('amount', {'amount': Decimal('5.00')}, 'an amount is set'),
    ('amount of zero', {'amount': Decimal('0.00')}, 'an amount is set'),
    ('invoiced', {'status': 'Invoiced'}, 'its status is Invoiced'),
    ('received', {'status': 'Received'}, 'its status is Received'),
    ('amount received', {'amount_received': Decimal('5.00')}, 'it has received data'),
    ('received date', {'received_date': date(2026, 8, 1)}, 'it has received data'),
    ('variance reason', {'variance_reason': 'Short'}, 'it has received data'),
    ('invoice number', {'invoice_number': 'A1'}, 'it has invoice data'),
    ('invoice date', {'invoice_date': date(2026, 8, 1)}, 'it has invoice data'),
    ('invoice amount', {'invoice_amount': Decimal('5.00')}, 'it has invoice data'),
    ('legacy flag', {'received_before_receipts': True}, 'it has a legacy mark'),
    ('legacy amount', {'legacy_amount_received': Decimal('5.00')}, 'it has a legacy mark'),
    ('legacy date', {'legacy_received_date': date(2026, 8, 1)}, 'it has a legacy mark'),
    ('legacy time', {'legacy_marked_at': timezone.now()}, 'it has a legacy mark'),
    ('due date', {'due_date': date(2026, 8, 1)}, 'a due date is set'),
]
#: (what points at the row, how to make it, the reason the message must give).
POINTER_CASES = [
    ('receipt', _receipt, 'a PaymentReceipt points at it'),
    ('status history', _history, 'the status history points at it'),
    ('activity log', _log_line, 'the activity log points at it'),
]


class WhyKeptTests(WriterBase):
    """The migration's own test of one row. Runs on SQLite too, where no duplicate can be
    stored: the function judges one row and never asks whether it is a duplicate."""

    def setUp(self):
        super().setUp()
        self.dead = _site(self, is_deleted=True, project_type='CAPEX')

    def why(self, site, **columns):
        row = PaymentMilestone.objects.create(project=site, milestone_name='M1', **columns)
        try:
            return migration_0183._why_kept(apps, row, site)
        finally:
            row.delete()

    def test_an_empty_row_on_a_deleted_site_may_go(self):
        self.assertEqual(self.why(self.dead, milestone_description='On Survey Completion',
                                  created_by=self.pm), '')

    def test_a_row_on_a_live_site_is_kept(self):
        self.assertEqual(self.why(self.site), 'the site is not deleted')

    def test_every_value_keeps_the_row(self):
        for label, columns, reason in COLUMN_CASES:
            with self.subTest(label):
                self.assertEqual(self.why(self.dead, **columns), reason)

    def test_every_column_is_judged_or_known_to_be_harmless(self):
        """A column added to the model later is not this migration's concern, but one that
        exists today and is in neither list would be removed unseen."""
        judged = {name for _, columns, _ in COLUMN_CASES for name in columns}
        harmless = {'id', 'project', 'milestone_name', 'milestone_description', 'created_by'}
        self.assertEqual({f.name for f in PaymentMilestone._meta.concrete_fields},
                         judged | harmless)

    def test_anything_pointing_at_the_row_keeps_it(self):
        for label, point, reason in POINTER_CASES:
            with self.subTest(label):
                row = PaymentMilestone.objects.create(project=_site(self, is_deleted=True),
                                                      milestone_name='M1')
                point(row, self.finance)
                self.assertEqual(migration_0183._why_kept(apps, row, row.project), reason)


@skipUnless(ON_POSTGRES, 'the migration is Postgres DDL inside a transaction')
class MigrationTests(WriterBase):
    """Migration 0183 itself, forwards and back, on real duplicates. Each test drops the
    rule, stores duplicates and applies the migration's own operations; the TestCase
    transaction undoes all of it, the table change included."""

    def setUp(self):
        super().setUp()
        self.dead = _site(self, is_deleted=True, project_type='CAPEX')
        self.operations = migration_0183.Migration('0183', 'projects').operations
        # The deferred foreign key checks of the rows above must run before a table change.
        self.settle()
        with connection.schema_editor() as editor:
            editor.remove_constraint(PaymentMilestone, self.rule())
        self.assertFalse(self.rule_exists())

    def rule(self):
        return next(c for c in PaymentMilestone._meta.constraints if c.name == RULE)

    def settle(self):
        with connection.cursor() as cursor:
            cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')
            cursor.execute('SET CONSTRAINTS ALL DEFERRED')

    def rule_exists(self):
        with connection.cursor() as cursor:
            return RULE in connection.introspection.get_constraints(
                cursor, PaymentMilestone._meta.db_table)

    def migrate(self):
        """What `migrate` does: every operation in one transaction."""
        self.settle()
        with transaction.atomic(), connection.schema_editor() as editor:
            remove, _add = self.operations
            remove.code(apps, editor)
            editor.add_constraint(PaymentMilestone, self.rule())

    def add(self, site, name, **columns):
        return PaymentMilestone.objects.create(project=site, milestone_name=name, **columns)

    def test_the_six_rows_of_the_known_site_become_three(self):
        first = [self.add(self.dead, name).pk for name in NAMES]
        spare = [self.add(self.dead, name).pk for name in NAMES]
        live = [self.add(self.site, name).pk for name in NAMES]
        self.migrate()
        self.assertEqual(
            list(PaymentMilestone.objects.order_by('pk').values_list('pk', flat=True)),
            first + live)
        self.assertFalse(PaymentMilestone.objects.filter(pk__in=spare).exists())
        self.assertTrue(self.rule_exists())

    def assertStops(self, site, reason):
        before = list(PaymentMilestone.objects.order_by('pk').values())
        with self.assertRaises(RuntimeError) as stop:
            self.migrate()
        self.assertIn(f'{site.project_id} M1: {reason}', str(stop.exception))
        self.assertIn('Nothing was changed.', str(stop.exception))
        self.assertEqual(list(PaymentMilestone.objects.order_by('pk').values()), before)
        self.assertFalse(self.rule_exists())

    def test_a_duplicate_on_a_live_site_stops_it(self):
        self.add(self.site, 'M1'), self.add(self.site, 'M1')
        self.assertStops(self.site, 'the site is not deleted')

    def test_every_broken_condition_stops_it_and_an_empty_spare_beside_it_stays(self):
        cases = [(label, columns, None, reason) for label, columns, reason in COLUMN_CASES]
        cases += [(label, {}, point, reason) for label, point, reason in POINTER_CASES]
        for label, columns, point, reason in cases:
            with self.subTest(label):
                dead = _site(self, is_deleted=True)
                self.add(dead, 'M1'), self.add(dead, 'M2'), self.add(dead, 'M2')
                extra = self.add(dead, 'M1', **columns)
                if point:
                    point(extra, self.finance)
                self.assertStops(dead, reason)
                PaymentReceipt.objects.filter(milestone__project=dead).delete()
                PaymentMilestone.objects.filter(project=dead).delete()

    def test_reversing_drops_the_rule_and_recreates_nothing(self):
        for _ in range(2):
            self.add(self.dead, 'M1')
        self.migrate()
        remove, _add = self.operations
        self.settle()
        with connection.schema_editor() as editor:
            editor.remove_constraint(PaymentMilestone, self.rule())
            remove.reverse_code(apps, editor)
        self.assertFalse(self.rule_exists())
        self.assertEqual(PaymentMilestone.objects.count(), 1)


# ---------------------------------------------------------------------------
# Y5, A5, A6 — what each writer does for one person is unchanged
# ---------------------------------------------------------------------------

STATUSES = [value for value, _label in Project._meta.get_field('status').choices]


class UnchangedTests(WriterBase):
    """Passes on the code before OCF-0b too: that is what "exactly as today" means."""

    def test_the_button_on_a_site_of_every_status(self):
        for status in STATUSES:
            with self.subTest(status):
                self.site = _site(self, status=status)
                client = _client(self.pm)
                self.assertEqual(self.press_button(client), (302, [CREATED]))
                self.assertEqual(
                    [(r['milestone_name'], r['milestone_description'], r['amount'],
                      r['status'], r['created_by_id']) for r in self.rows()],
                    [('M1', 'On Survey Completion', None, 'Pending', self.pm.pk),
                     ('M2', 'On Material Supply', None, 'Pending', self.pm.pk),
                     ('M3', 'On Commissioning', None, 'Pending', self.pm.pk)])
                self.assertEqual(self.lines(), ['Payment milestones M1–M3 created'])
                before = self.rows()
                self.assertEqual(self.press_button(client)[1][-1], ALREADY_THERE)
                self.assertEqual(self.rows(), before)
                self.assertEqual(len(self.lines()), 1)
                self.site.refresh_from_db()
                self.assertEqual(self.site.status, status)

    def test_the_amounts_save_on_a_site_of_every_status(self):
        for status in STATUSES:
            for profile in (self.bd, self.pm):
                with self.subTest(status=status, role=profile.role):
                    self.site = _site(self, status=status)
                    self.assertEqual(self.save_amounts(_client(profile)),
                                     (200, {'success': True}))
                    self.assertEqual(self.names(), NAMES)
                    self.assertEqual(self.amounts(), [Decimal('100000.00')] * 3)
                    self.assertEqual(self.lines(), [
                        'Set milestone amounts: M1 blank → ₹1,00,000, M2 blank → ₹1,00,000, '
                        'M3 blank → ₹1,00,000'])
                    self.site.refresh_from_db()
                    self.assertEqual(self.site.status, status)

    def test_a_repeated_amounts_save_updates_the_same_rows_and_logs_old_to_new(self):
        client = _client(self.bd)
        self.save_amounts(client)
        first = [row['id'] for row in self.rows()]
        self.assertEqual(self.save_amounts(client, m1_amount=120000, m2_amount=80000,
                                           m3_amount=100000), (200, {'success': True}))
        self.assertEqual([row['id'] for row in self.rows()], first)
        self.assertEqual(self.amounts(),
                         [Decimal('120000.00'), Decimal('80000.00'), Decimal('100000.00')])
        self.assertEqual(self.lines()[1:], [
            'Set milestone amounts: M1 ₹1,00,000 → ₹1,20,000, M2 ₹1,00,000 → ₹80,000'])

    def assertRefused(self, attempt, answer):
        before, logged = self.rows(), ActivityLog.objects.filter(project=self.site).count()
        self.assertEqual(attempt(), answer)
        self.assertEqual(self.rows(), before)
        self.assertEqual(ActivityLog.objects.filter(project=self.site).count(), logged)

    def test_every_refusal_of_the_amounts_save(self):
        bd, pm = _client(self.bd), _client(self.pm)
        self.save_amounts(bd)

        def error(text):
            return 200, {'success': False, 'error': text}

        self.assertRefused(lambda: self.save_amounts(bd, m1_amount=90000), error(
            'Milestone amounts must sum to ₹300,000 (contract value). Current total: '
            '₹290,000. Difference: ₹10,000.'))
        self.assertRefused(lambda: self.save_amounts(bd, m1_amount=None),
                           error('No amounts provided.'))
        self.assertRefused(lambda: self.save_amounts(bd, m2_amount=''),
                           error('M2 not updated. Amount is required.'))
        self.assertRefused(lambda: self.save_amounts(_client(self.other_bd)),
                           (403, {'success': False, 'error': NOT_THE_BD}))
        self.assertRefused(lambda: self.save_amounts(_client(self.other_pm)), (404, None))
        Project.objects.filter(pk=self.site.pk).update(project_type='CAPEX')
        self.assertRefused(lambda: self.save_amounts(pm), error(RESIDENTIAL_ONLY))
        Project.objects.filter(pk=self.site.pk).update(is_deleted=True)
        self.assertRefused(lambda: self.save_amounts(bd), (404, None))

    def test_every_refusal_of_the_button(self):
        self.assertRefused(lambda: _client(self.other_pm).post(
            reverse('milestone_create', args=[self.site.project_id])).status_code, 404)
        Project.objects.filter(pk=self.site.pk).update(project_type='CAPEX')
        client = _client(self.pm)
        self.assertRefused(lambda: self.press_button(client), (302, [
            'Payment milestones M1/M2/M3 describe a Residential contract and do not apply '
            'to a CAPEX project.']))
        Project.objects.filter(pk=self.site.pk).update(is_deleted=True)
        self.assertRefused(lambda: client.post(
            reverse('milestone_create', args=[self.site.project_id])).status_code, 404)


# ---------------------------------------------------------------------------
# Y4, A4 — what is asked again on the locked row
# ---------------------------------------------------------------------------

class LockedRowTests(WriterBase):
    """Something changes after the request's first checks and just before it gets the lock:
    what a request that had to wait for the lock finds. A writer that took no lock would
    never meet the change, so in_the_gap() fails it."""

    def in_the_gap(self, happens, attempt):
        real_lock, done = Project.objects.select_for_update, []

        def change_then_lock(*args, **kwargs):
            if not done:                     # once: `happens` may itself be a request
                done.append(True)
                happens()
            return real_lock(*args, **kwargs)

        with mock.patch.object(Project.objects, 'select_for_update', change_then_lock):
            answer = attempt()
        self.assertTrue(done, 'the writer did not lock the site')
        return answer

    def change(self, **values):
        # A test-only write standing in for the other user; no race to guard.
        return lambda: Project.objects.filter(pk=self.site.pk).update(**values)

    def assertNothingWritten(self):
        self.assertEqual((self.rows(), self.lines()), ([], []))

    def test_the_button_after_another_press_or_an_amounts_save(self):
        pm, bd = _client(self.pm), _client(self.bd)
        for other in (lambda: self.press_button(_client(self.pm)),
                      lambda: self.save_amounts(bd)):
            self.site = _site(self)
            answer = self.in_the_gap(other, lambda: self.press_button(pm))
            self.assertEqual((answer[0], answer[1][-1]), (302, ALREADY_THERE))
            self.assertEqual(self.names(), NAMES)
            self.assertEqual(len(self.lines()), 1)

    def test_the_button_after_the_site_changed(self):
        client = _client(self.pm)
        for values, status in (({'assigned_pm': self.other_pm}, 404), ({'is_deleted': True}, 404),
                               ({'project_type': 'CAPEX'}, 302)):
            with self.subTest(values):
                self.site = _site(self)
                response = self.in_the_gap(self.change(**values), lambda: client.post(
                    reverse('milestone_create', args=[self.site.project_id])))
                self.assertEqual(response.status_code, status)
                self.assertNothingWritten()

    def test_the_amounts_save_after_the_site_changed(self):
        for profile, values, answer in (
                (self.pm, {'assigned_pm': self.other_pm}, (404, None)),
                (self.bd, {'is_deleted': True}, (404, None)),
                (self.bd, {'bd': self.other_bd}, (403, {'success': False, 'error': NOT_THE_BD})),
                (self.bd, {'project_type': 'CAPEX'},
                 (200, {'success': False, 'error': RESIDENTIAL_ONLY})),
                (self.bd, {'contract_value': Decimal('310000.00')}, (200, {
                    'success': False,
                    'error': 'Milestone amounts must sum to ₹310,000 (contract value). '
                             'Current total: ₹300,000. Difference: ₹10,000.'}))):
            with self.subTest(values):
                self.site = _site(self)
                client = _client(profile)
                self.assertEqual(
                    self.in_the_gap(self.change(**values), lambda: self.save_amounts(client)),
                    answer)
                self.assertNothingWritten()

    def test_the_second_of_two_amounts_saves_logs_the_first_ones_figures_as_old(self):
        first, second = _client(self.bd), _client(self.pm)
        self.assertEqual(self.in_the_gap(
            lambda: self.save_amounts(first),
            lambda: self.save_amounts(second, m1_amount=120000, m2_amount=80000,
                                      m3_amount=100000)), (200, {'success': True}))
        self.assertEqual(self.lines(), [
            'Set milestone amounts: M1 blank → ₹1,00,000, M2 blank → ₹1,00,000, '
            'M3 blank → ₹1,00,000',
            'Set milestone amounts: M1 ₹1,00,000 → ₹1,20,000, M2 ₹1,00,000 → ₹80,000'])

    def test_the_second_of_two_amounts_saves_checks_the_sum_on_saved_figures(self):
        """M3 is still blank when the second save starts. Judged on that, no sum would be
        checked and the site would hold 2,90,000 against a contract of 3,00,000."""
        first, second = _client(self.bd), _client(self.pm)
        self.save_amounts(first, m1_amount=100000, m2_amount=100000)
        answer = self.in_the_gap(lambda: self.save_amounts(first, m3_amount=100000),
                                 lambda: self.save_amounts(second, m1_amount=90000))
        self.assertEqual(answer, (200, {
            'success': False,
            'error': 'Milestone amounts must sum to ₹300,000 (contract value). Current '
                     'total: ₹290,000. Difference: ₹10,000.'}))
        self.assertEqual(self.amounts(), [Decimal('100000.00')] * 3)
        self.assertEqual(len(self.lines()), 2)


# ---------------------------------------------------------------------------
# Y4, A3, A4 — two real connections
# ---------------------------------------------------------------------------

@skipUnless(ON_POSTGRES, 'needs two connections and row locks')
class SimultaneousTests(Writers, TransactionTestCase):

    def setUp(self):
        _people(self)
        self.site = _site(self)

    def client_for(self, profile):
        client = Client(SERVER_NAME='localhost', raise_request_exception=False)
        client.force_login(profile.user)
        return client

    def at_once(self, **jobs):
        """Run each job in its own thread, so on its own connection; {name: its result}."""
        results = {}

        def run(name, job):
            try:
                results[name] = job()
            except Exception as exc:          # surfaced by the caller's assertions
                results[name] = repr(exc)
            finally:
                connection.close()            # this thread's own connection

        threads = [threading.Thread(target=run, args=item) for item in jobs.items()]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        print(f'\n[two connections] {self._testMethodName}: {results} | '
              f'{[(r["milestone_name"], str(r["amount"])) for r in self.rows()]}')
        return results

    def both_past_the_first_read(self, **jobs):
        """As at_once, but no request goes on until both have read the site: the exact
        overlap the unlocked checks cannot see."""
        first_load, both_read = views._active_project, threading.Barrier(2)

        def load_and_wait(*args, **kwargs):
            project = first_load(*args, **kwargs)
            both_read.wait(10)
            return project

        with mock.patch.object(views, '_active_project', load_and_wait):
            return self.at_once(**jobs)

    def test_button_and_activation(self):
        first, second = self.client_for(self.pm), self.client_for(self.pm)
        results = self.both_past_the_first_read(
            button=lambda: self.press_button(first), activation=lambda: self.activate(second))
        self.assertEqual((results['button'][0], results['activation'][0]), (302, 302))
        self.assertIn(results['button'][1], ([CREATED], [ALREADY_THERE]))
        self.assertEqual(self.names(), NAMES)
        self.assertEqual(self.lines(), ['Payment milestones M1–M3 created'])
        self.site.refresh_from_db()
        self.assertEqual(self.site.status, 'Active')

    def test_amounts_save_and_activation(self):
        first, second = self.client_for(self.bd), self.client_for(self.pm)
        results = self.both_past_the_first_read(
            amounts=lambda: self.save_amounts(first), activation=lambda: self.activate(second))
        self.assertEqual(results['amounts'], (200, {'success': True}))
        self.assertEqual(results['activation'][0], 302)
        self.assertEqual(self.names(), NAMES)
        self.assertEqual(self.amounts(), [Decimal('100000.00')] * 3)
        self.site.refresh_from_db()
        self.assertEqual(self.site.status, 'Active')

    def test_amounts_save_and_button(self):
        first, second = self.client_for(self.bd), self.client_for(self.pm)
        results = self.both_past_the_first_read(
            amounts=lambda: self.save_amounts(first), button=lambda: self.press_button(second))
        self.assertEqual(results['amounts'], (200, {'success': True}))
        self.assertEqual(results['button'][0], 302)
        self.assertEqual(self.names(), NAMES)
        self.assertEqual(self.amounts(), [Decimal('100000.00')] * 3)

    def while_the_first_is_saving(self, first, second):
        """Start `second` while `first` is inside its save, about to write. Without the site
        lock the second reads the figures the first has not saved yet; with it the second
        waits, so the first gives up waiting for it after a second and finishes."""
        first_is_writing, second_done = threading.Event(), threading.Event()
        real_save, here = PaymentMilestone.objects.update_or_create, threading.local()

        def pause_then_save(**kwargs):
            if getattr(here, 'first', False) and not first_is_writing.is_set():
                first_is_writing.set()
                second_done.wait(1)
            return real_save(**kwargs)

        def run_first():
            here.first = True
            return first()

        def run_second():
            first_is_writing.wait(10)
            try:
                return second()
            finally:
                second_done.set()

        with mock.patch.object(PaymentMilestone.objects, 'update_or_create', pause_then_save):
            return self.at_once(first=run_first, second=run_second)

    def test_the_second_of_two_amounts_saves_logs_the_first_ones_figures_as_old(self):
        bd, pm = self.client_for(self.bd), self.client_for(self.pm)
        results = self.while_the_first_is_saving(
            lambda: self.save_amounts(bd),
            lambda: self.save_amounts(pm, m1_amount=120000, m2_amount=80000, m3_amount=100000))
        self.assertEqual(results, {'first': (200, {'success': True}),
                                   'second': (200, {'success': True})})
        self.assertEqual(self.names(), NAMES)
        # Each line is written just after its own commit, so their order is not fixed; the
        # second line's old figures are what show it read the first save.
        self.assertCountEqual(self.lines(), [
            'Set milestone amounts: M1 blank → ₹1,00,000, M2 blank → ₹1,00,000, '
            'M3 blank → ₹1,00,000',
            'Set milestone amounts: M1 ₹1,00,000 → ₹1,20,000, M2 ₹1,00,000 → ₹80,000'])

    def test_the_second_of_two_amounts_saves_checks_the_sum_on_saved_figures(self):
        bd, pm = self.client_for(self.bd), self.client_for(self.pm)
        self.save_amounts(bd, m1_amount=100000, m2_amount=100000)
        results = self.while_the_first_is_saving(
            lambda: self.save_amounts(bd, m3_amount=100000),
            lambda: self.save_amounts(pm, m1_amount=90000))
        self.assertEqual(results['first'], (200, {'success': True}))
        self.assertEqual(results['second'], (200, {
            'success': False,
            'error': 'Milestone amounts must sum to ₹300,000 (contract value). Current '
                     'total: ₹290,000. Difference: ₹10,000.'}))
        self.assertEqual(self.amounts(), [Decimal('100000.00')] * 3)
        self.assertEqual(len(self.lines()), 2)

    def against_a_receipt(self, receipt_job):
        """The amounts save holds the site and is about to take M1 at the moment the receipt
        holds M1 and has still to write its log rows, which need the site."""
        both, here = threading.Barrier(2), threading.local()
        real_lock, real_save = receipts._lock_milestone, PaymentMilestone.objects.update_or_create

        def meet_once():
            if not getattr(here, 'met', False):
                here.met = True
                both.wait(10)

        def lock_then_wait(pk):
            row = real_lock(pk)
            meet_once()
            return row

        def wait_then_save(**kwargs):
            meet_once()
            return real_save(**kwargs)

        bd = self.client_for(self.bd)
        with mock.patch.object(receipts, '_lock_milestone', lock_then_wait), \
                mock.patch.object(PaymentMilestone.objects, 'update_or_create', wait_then_save):
            results = self.at_once(amounts=lambda: self.save_amounts(bd), receipt=receipt_job)
        self.assertEqual(results, {'amounts': (200, {'success': True}), 'receipt': 'saved'})
        self.assertEqual(self.amounts(), [Decimal('100000.00')] * 3)

    def receipt_site(self):
        self.site = _site(self, status='Active')
        return [PaymentMilestone.objects.create(project=self.site, milestone_name=name,
                                                amount=Decimal('50000.00')) for name in NAMES][0]

    @override_settings(CLIENT_RECEIPTS_LIVE=True)
    def test_amounts_save_while_a_receipt_is_recorded(self):
        m1 = self.receipt_site()

        def record():
            receipts.record_receipt(self.pm.user, m1, '1000', date.today(), 'cash')
            return 'saved'

        self.against_a_receipt(record)
        self.assertEqual(PaymentReceipt.objects.get().status, PaymentReceipt.RECORDED)

    @override_settings(CLIENT_RECEIPTS_LIVE=True)
    def test_amounts_save_while_a_receipt_is_confirmed(self):
        m1 = self.receipt_site()
        receipt = receipts.record_receipt(self.pm.user, m1, '1000', date.today(), 'cash').receipt

        def confirm():
            receipts.confirm_receipt(self.finance.user, receipt)
            return 'saved'

        self.against_a_receipt(confirm)
        self.assertEqual(PaymentReceipt.objects.get().status, PaymentReceipt.CONFIRMED)
        self.assertEqual(self.rows()[0]['amount_received'], Decimal('1000.00'))
