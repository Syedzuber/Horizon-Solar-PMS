"""BOS-B1 — the BOS delivery task is Done only when SCM confirms all BOS is delivered.

Pinned here: the rule on RESCO and CAPEX sites (C1), confirm (C2) and undo (C3), a line
added later (C4), nothing moving on deploy (C5), short and damaged lines accepted as SCM saw
them (Q2), the Material Status box agreeing with the task (C10, Q1), the task page card (C7),
bos_done_check (C9), the other three delivery tasks and Residential unchanged, and on
Postgres only, two real connections at once (Q3).

The delivery derivation is not named in this module: tests_design_mirror_derivation keeps a
closed list of its callers. It is reached through receipts, creates, edits and the writers.

Run with:
    python manage.py test projects.tests_bos_delivery --settings=solarpms.test_settings
The two-connection class needs the real settings (a throwaway Postgres test database):
    python manage.py test projects.tests_bos_delivery.TwoConnectionTests
"""
import threading
import time
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock, skipUnless

from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from . import bos_delivery
from .bos_delivery import (
    ALREADY_CONFIRMED, FIGURES_CHANGED, NOTE_TOO_SHORT, REASON_TOO_SHORT, SITE_CANCELLED,
    WRONG_TYPE, BosDeliveryRefused, bos_lines, confirm_bos_delivery, figures_token,
    undo_bos_delivery,
)
from .models import (
    ActivityLog, AppendOnlyViolation, BOQItemMaster, BOSDeliveryConfirmation, DCLineItem,
    DeliveryChallan, Project, StatusTransition, Task, first_component_received, get_material_status,
    recalculate_dc_status,
)
from .tests_capex_template import _activate, _profile, _project, _seed_capex, _seed_opex
from .tests_grn_damage import with_page_figures
from .utils import resolve_residential_template
from .tests_dc_vendor_tbd import dc_vendor_id

NOTE = 'Checked against the order list'
REASON = 'One cable drum is still to come'
C7_TEXT = 'All challans received. Waiting for SCM to confirm that all BOS is delivered.'
OTHER_CODES = ('DELIVERY_SOLAR_PANELS', 'DELIVERY_INVERTERS', 'DELIVERY_MMS')


class BosHelpers:
    """A site builder and the acts, shared by the ordinary and the two-connection tests."""

    def build(self):
        resolve_residential_template()
        _seed_opex()
        _seed_capex()
        self.pm = _profile('bos_pm', 'PM')
        self.scm = _profile('bos_scm', 'SCM')
        self.site = self.make_site('OPEX', 'RESCO site')

    def make_site(self, project_type, name):
        site = _project(project_type, self.pm, name)
        _activate(self.pm, site)
        assert site.status == 'Active', site.status
        return site

    def challan(self, number, *lines, site=None, category='BOS'):
        """A challan raised through no view: `lines` are (description, unit, ordered)."""
        dc = DeliveryChallan.objects.create(project=site or self.site, dc_number=number,
                                            dc_date=date(2026, 12, 1), created_by=self.scm)
        for description, unit, ordered in lines:
            DCLineItem.objects.create(challan=dc, boq_category=category, unit=unit,
                                      item_description=description,
                                      ordered_quantity=Decimal(ordered))
        recalculate_dc_status(dc)
        return dc

    def lugs(self):
        """A BOS catalogue item: since BOS-B2a the create form names one."""
        return BOQItemMaster.objects.create(
            code='T-LUG', description='Lugs', unit='Nos', category='Ring Type Lug',
            project_type='OPEX')

    def client_for(self, profile):
        client = Client(SERVER_NAME='localhost')
        client.force_login(profile.user)
        return client

    def receive(self, dc, received='1', damaged='0', client=None):
        """A receipt through SCM's real endpoint, the same figures on every line."""
        data = {'grn_on_behalf_reason': 'Engineer not on site'}
        for line in dc.line_items.all():
            data[f'received_qty_{line.pk}'] = received
            data[f'damaged_qty_{line.pk}'] = damaged
        # Damage needs photos and an Issue, which are not this module's subject; the
        # figures are what the rule reads.
        with mock.patch('projects.views.plan_damage', return_value=(None, [])), \
                mock.patch('projects.views.recheck_damage_plan'), \
                mock.patch('projects.views.upload_planned_photos', return_value=[]), \
                mock.patch('projects.views.record_damage', return_value=None):
            response = (client or self.client_for(self.scm)).post(
                reverse('override_grn', args=[dc.project.project_id, dc.pk]),
                with_page_figures(data))   # GRN-S
        assert response.status_code == 302, response.status_code

    def task(self, code='DELIVERY_BOS_KIT', site=None):
        return Task.objects.get(phase__project=site or self.site, template_task__code=code)

    def confirm(self, site=None, note=NOTE, token=None):
        site = site or self.site
        return confirm_bos_delivery(
            site, self.scm.user, note, token or figures_token(bos_lines(site)))


class BosBase(BosHelpers, TestCase):
    def setUp(self):
        self.build()

    def assert_state(self, status, site=None):
        """The task, its completed date and the Material Status box all say `status`."""
        site = site or self.site
        task = self.task(site=site)
        self.assertEqual(task.status, status)
        self.assertEqual(task.completed_at is not None, status == Task.DONE)
        box = {Task.DONE: 'Received', Task.IN_PROGRESS: 'In Progress',
               Task.NOT_STARTED: 'Pending'}[status]
        self.assertEqual(get_material_status(site)['BOS'], box)

    def refused(self, message, act, *args, **kwargs):
        rows = list(BOSDeliveryConfirmation.objects.order_by('pk').values())
        with self.assertRaises(BosDeliveryRefused) as caught:
            act(*args, **kwargs)
        self.assertIn(message, str(caught.exception))
        self.assertEqual(list(BOSDeliveryConfirmation.objects.order_by('pk').values()), rows)

    def box_row(self, site=None):
        page = self.client_for(self.pm).get(
            reverse('project_overview', args=[(site or self.site).project_id]))
        return next(r for r in page.context['material_status_by_category'] if r['name'] == 'BOS')

    def page(self, profile=None):
        return self.client_for(profile or self.scm).get(
            reverse('task_detail', args=[self.site.project_id, self.task().pk]))

    def confirm_url(self, site=None):
        return reverse('bos_delivery_confirm', args=[(site or self.site).project_id])


class RuleTests(BosBase):

    def test_site_2209_one_lot_received_is_in_progress_not_done(self):
        self.assert_state(Task.NOT_STARTED)
        dc = self.challan('DC-1', ('BOS', 'LOT', '1'))
        self.assert_state(Task.IN_PROGRESS)
        row = self.box_row()
        self.assertEqual((row['status'], row['lines_text']), ('In Progress', '0 of 1 lines'))
        self.receive(dc)
        dc.refresh_from_db()
        self.assertEqual(dc.status, DeliveryChallan.RECEIVED)   # C8: the challan as before
        self.assert_state(Task.IN_PROGRESS)
        row = self.box_row()
        self.assertEqual((row['status'], row['lines_text']), ('In Progress', '1 of 1 lines'))

    def test_confirm_makes_it_done_and_undo_reopens_it(self):
        self.receive(self.challan('DC-1', ('BOS', 'LOT', '1')))
        row = self.confirm()
        self.assert_state(Task.DONE)
        self.assertEqual(self.box_row()['status'], 'Received')
        undo_bos_delivery(self.site, self.scm.user, row.pk, REASON)
        self.assert_state(Task.IN_PROGRESS)
        row.refresh_from_db()
        self.assertEqual((row.undone_by, row.undo_reason), (self.scm, REASON))
        self.assertIsNotNone(row.undone_at)
        # C3: a later confirmation is a new row; the undone one stays.
        again = self.confirm()
        self.assertNotEqual(again.pk, row.pk)
        self.assertEqual(BOSDeliveryConfirmation.objects.count(), 2)
        self.assert_state(Task.DONE)
        self.assertEqual(
            list(ActivityLog.objects.filter(action_code__startswith='bos_delivery_')
                 .order_by('pk').values_list('action_code', flat=True)),
            ['bos_delivery_confirmed', 'bos_delivery_undone', 'bos_delivery_confirmed'])

    def test_a_line_added_later_reopens_until_received_with_no_second_confirmation(self):
        self.receive(self.challan('DC-1', ('BOS', 'LOT', '1')))
        self.confirm()
        # Raised through the real create view, one of the derivation's callers.
        response = self.client_for(self.scm).post(
            reverse('create_delivery_challan', args=[self.site.project_id]),
            {'dc_number': 'DC-2', 'vendor_id': dc_vendor_id(), 'dc_date': '2026-12-20',
             'line_item_item_0': str(self.lugs().pk), 'line_item_qty_0': '1'})
        self.assertEqual(response.status_code, 302)
        self.assert_state(Task.IN_PROGRESS)
        self.receive(DeliveryChallan.objects.get(dc_number='DC-2'))
        self.assert_state(Task.DONE)
        self.assertEqual(BOSDeliveryConfirmation.objects.count(), 1)

    def test_capex_follows_the_same_rule(self):
        site = self.make_site('CAPEX', 'CAPEX site')
        self.receive(self.challan('DC-C', ('BOS', 'LOT', '1'), site=site))
        self.assert_state(Task.IN_PROGRESS, site)
        self.confirm(site)
        self.assert_state(Task.DONE, site)
        self.assertEqual(self.box_row(site)['lines_text'], '1 of 1 lines')

    def test_the_other_three_tasks_still_turn_done_on_receipt_alone(self):
        for code, category in zip(OTHER_CODES, ('Solar Modules', 'Inverter', 'Structure')):
            with self.subTest(code=code):
                dc = self.challan(f'DC-{code}', ('Item', 'Nos', '5'), category=category)
                self.assertEqual(self.task(code).status, Task.IN_PROGRESS)
                self.receive(dc, received='5')
                self.assertEqual(self.task(code).status, Task.DONE)
        # And a BOS confirmation moves none of them.
        self.receive(self.challan('DC-B', ('BOS', 'LOT', '1')))
        row = self.confirm()
        undo_bos_delivery(self.site, self.scm.user, row.pk, REASON)
        self.assertEqual({self.task(code).status for code in OTHER_CODES}, {Task.DONE})
        self.assertEqual(get_material_status(self.site)['Structure'], 'Received')

    def test_the_first_consignment_rule_is_unchanged(self):
        self.assertFalse(first_component_received(self.site))
        self.receive(self.challan('DC-1', ('BOS', 'LOT', '1')))
        self.assertTrue(first_component_received(self.site))   # with nothing confirmed

    def test_a_task_done_before_deploy_stays_until_the_next_event(self):
        dc = self.challan('DC-1', ('BOS', 'LOT', '3'))
        self.receive(dc, received='3')
        # What BOS-B1 finds on production: Done, with nobody's confirmation.
        done_at = timezone.now() - timedelta(days=40)
        Task.objects.filter(pk=self.task().pk).update(status=Task.DONE, completed_at=done_at)
        self.assertEqual(self.box_row()['status'], 'Received')   # Q1: the box reads the task
        self.assertContains(self.page(), 'marked Done before SCM confirmations began')
        self.assertEqual(self.task().completed_at, done_at)
        self.receive(dc, received='4')
        self.assert_state(Task.IN_PROGRESS)

    def test_confirming_an_old_done_site_keeps_its_date_and_the_next_receipt_keeps_it_done(self):
        dc = self.challan('DC-1', ('BOS', 'LOT', '3'))
        self.receive(dc, received='3')
        done_at = timezone.now() - timedelta(days=40)
        Task.objects.filter(pk=self.task().pk).update(status=Task.DONE, completed_at=done_at)
        self.confirm()
        self.receive(dc, received='4')
        self.assert_state(Task.DONE)
        self.assertEqual(self.task().completed_at, done_at)

    def test_a_site_with_no_bos_task_yet_asks_the_rule(self):
        site = _project('OPEX', self.pm, 'Draft site')
        self.assertEqual(get_material_status(site)['BOS'], 'Pending')
        self.challan('DC-D', ('BOS', 'LOT', '1'), site=site)
        self.assertEqual(get_material_status(site)['BOS'], 'In Progress')


class ShortLineTests(BosBase):
    """Q2: the confirmation accepts short and damaged lines, as SCM saw them."""

    def setUp(self):
        super().setUp()
        self.dc = self.challan('DC-1', ('Cable', 'Mtr', '10'))
        self.receive(self.dc, received='6', damaged='2')
        self.line = self.dc.line_items.get()

    def test_accepted_lines_are_stored_and_the_task_is_done(self):
        row = self.confirm()
        row.refresh_from_db()
        self.assertEqual(row.accepted_lines,
                         [{'line': self.line.pk, 'received': '6.00', 'damaged': 2}])
        self.assert_state(Task.DONE)

    def test_no_worse_stays_done_and_worse_reopens(self):
        self.confirm()
        for received, damaged, state in (('8', '1', Task.DONE), ('6', '2', Task.DONE),
                                         ('5', '2', Task.IN_PROGRESS), ('6', '2', Task.DONE),
                                         ('6', '3', Task.IN_PROGRESS),
                                         ('10', '0', Task.DONE)):
            with self.subTest(received=received, damaged=damaged):
                self.receive(self.dc, received=received, damaged=damaged)
                self.assert_state(state)

    def test_a_line_short_later_is_not_covered(self):
        self.confirm()
        self.receive(self.challan('DC-2', ('Lugs', 'Nos', '4')), received='3')
        self.assert_state(Task.IN_PROGRESS)
        page = self.page()
        self.assertEqual(page.context['bos_card']['stage'], 'recheck')
        self.assertContains(page, 'not covered by the confirmation')

    def test_the_page_lists_the_line_and_its_figures_above_the_button(self):
        html = self.page().content.decode()
        listed = html.index('Cable <span class="text-muted">(DC-1)</span>')
        self.assertIn('received 6 of 10 Mtr', html)
        self.assertIn('2 damaged', html)
        self.assertLess(listed, html.index('Confirm all BOS delivered'))

    def test_refused_when_the_figures_changed_after_the_page_was_opened(self):
        seen = self.page().context['bos_card']['token']
        self.receive(self.dc, received='7', damaged='2')
        self.refused(FIGURES_CHANGED, self.confirm, token=seen)
        response = self.client_for(self.scm).post(
            self.confirm_url(), {'text': NOTE, 'seen': seen}, follow=True)
        self.assertContains(response, FIGURES_CHANGED)
        self.assertContains(response, f'>{NOTE}</textarea>')   # what was typed is kept
        self.refused(FIGURES_CHANGED, confirm_bos_delivery, self.site, self.scm.user, NOTE, '')


class RefusalTests(BosBase):

    def test_an_unrecorded_line_refuses_and_names_its_challan(self):
        self.receive(self.challan('DC-1', ('BOS', 'LOT', '1')))
        self.challan('DC-WAIT', ('Lugs', 'Nos', '4'))
        self.refused('DC-WAIT', self.confirm)
        page = self.page()
        self.assertContains(page, 'Waiting for receipts on:')
        self.assertNotContains(page, 'Confirm all BOS delivered')

    def test_no_bos_line_refuses(self):
        self.refused('no BOS line', self.confirm)

    def test_a_short_note_and_a_short_reason_refuse(self):
        self.receive(self.challan('DC-1', ('BOS', 'LOT', '1')))
        self.refused(NOTE_TOO_SHORT, self.confirm, note='  too short ')   # 9 after trimming
        row = self.confirm(note='ten chars.')
        self.refused(REASON_TOO_SHORT, undo_bos_delivery, self.site, self.scm.user, row.pk,
                     'nine char')
        self.assert_state(Task.DONE)

    def test_only_an_active_scm_user_may_act(self):
        self.receive(self.challan('DC-1', ('BOS', 'LOT', '1')))
        token = figures_token(bos_lines(self.site))
        row = self.confirm()
        undo_url = reverse('bos_delivery_undo', args=[self.site.project_id, row.pk])
        people = [self.pm] + [_profile(f'bos_{role[:3].lower()}{i}', role) for i, role in
                              enumerate(('Admin', 'CEO', 'Finance'))]
        gone = _profile('bos_gone', 'SCM')
        gone.is_active = False
        gone.save(update_fields=['is_active'])
        for profile in people + [gone]:
            with self.subTest(role=profile.role):
                client = self.client_for(profile)
                self.assertEqual(client.post(self.confirm_url(),
                                             {'text': NOTE, 'seen': token}).status_code, 403)
                self.assertEqual(client.post(undo_url, {'text': REASON}).status_code, 403)
                self.assertNotContains(self.page(profile), 'Undo the confirmation')
        self.assert_state(Task.DONE)
        self.refused('Only SCM', undo_bos_delivery, self.site, self.pm.user, row.pk, REASON)

    def test_a_deleted_site_is_a_404(self):
        # SCM sees every live site, so a deleted one is the only site they cannot view.
        self.receive(self.challan('DC-1', ('BOS', 'LOT', '1')))
        Project.objects.filter(pk=self.site.pk).update(is_deleted=True)
        response = self.client_for(self.scm).post(self.confirm_url(), {'text': NOTE})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(BOSDeliveryConfirmation.objects.exists())

    def test_a_residential_site_refuses_and_keeps_its_own_box(self):
        site = Project.objects.create(
            customer_name='Home', customer_phone='9876543210', site_address='1 Road',
            city='Delhi', project_type='Residential', status='Active', assigned_pm=self.pm)
        self.receive(self.challan('DC-R', ('BOS', 'LOT', '1'), site=site))
        self.refused(WRONG_TYPE, self.confirm, site)
        self.assertEqual(get_material_status(site)['BOS'], 'Received')
        row = self.box_row(site)
        self.assertEqual((row['status'], row['lines_text']), ('Received', ''))

    def test_cancelled_refuses_both_and_completed_allows_both(self):
        self.receive(self.challan('DC-1', ('BOS', 'LOT', '1')))
        Project.objects.filter(pk=self.site.pk).update(status='Commissioned')
        row = self.confirm()
        Project.objects.filter(pk=self.site.pk).update(status='Cancelled')
        self.refused(SITE_CANCELLED, undo_bos_delivery, self.site, self.scm.user, row.pk, REASON)
        self.assertNotContains(self.page(), 'Undo the confirmation')
        Project.objects.filter(pk=self.site.pk).update(status='Commissioned')
        undo_bos_delivery(self.site, self.scm.user, row.pk, REASON)
        Project.objects.filter(pk=self.site.pk).update(status='Cancelled')
        self.refused(SITE_CANCELLED, self.confirm)

    def test_a_second_confirmation_and_a_second_undo_refuse(self):
        self.receive(self.challan('DC-1', ('BOS', 'LOT', '1')))
        row = self.confirm()
        self.refused(ALREADY_CONFIRMED, self.confirm)
        # The database's own rule, with the writer's check out of the way.
        with self.assertRaises(IntegrityError), transaction.atomic():
            BOSDeliveryConfirmation.objects.create(project=self.site, note=NOTE,
                                                   confirmed_by=self.scm)
        with mock.patch('projects.bos_delivery.standing_confirmation', return_value=None):
            self.refused(ALREADY_CONFIRMED, self.confirm)
        undo_bos_delivery(self.site, self.scm.user, row.pk, REASON)
        self.refused('no longer standing', undo_bos_delivery, self.site, self.scm.user,
                     row.pk, REASON)

    def test_rows_cannot_be_edited_or_deleted(self):
        self.receive(self.challan('DC-1', ('BOS', 'LOT', '1')))
        row = self.confirm()
        row.note = 'Something else entirely'
        with self.assertRaises(AppendOnlyViolation):
            row.save()
        with self.assertRaises(AppendOnlyViolation):
            row.delete()

    def test_get_changes_nothing(self):
        self.receive(self.challan('DC-1', ('BOS', 'LOT', '1')))
        self.assertEqual(self.client_for(self.scm).get(self.confirm_url()).status_code, 302)
        self.assertFalse(BOSDeliveryConfirmation.objects.exists())


class PageTests(BosBase):

    def test_the_card_through_its_stages(self):
        self.assertEqual(self.page().context['bos_card']['stage'], 'none')
        self.receive(self.challan('DC-1', ('BOS', 'LOT', '1')))
        self.assertContains(self.page(), C7_TEXT)
        self.assertContains(self.page(), 'Confirm all BOS delivered')
        pm_page = self.page(self.pm)
        self.assertContains(pm_page, C7_TEXT)
        self.assertNotContains(pm_page, 'Confirm all BOS delivered')
        token = self.page().context['bos_card']['token']
        done = self.client_for(self.scm).post(
            self.confirm_url(), {'text': NOTE, 'seen': token}, follow=True)
        self.assertContains(done, 'Confirmed: all BOS is delivered on this site.')
        self.assertContains(done, NOTE)
        self.assertContains(
            done, f'Last material received on {timezone.localdate():%d %b %Y}')
        row = BOSDeliveryConfirmation.objects.get()
        undone = self.client_for(self.scm).post(
            reverse('bos_delivery_undo', args=[self.site.project_id, row.pk]),
            {'text': REASON}, follow=True)
        self.assertContains(undone, 'Earlier confirmations (1)')
        self.assertContains(undone, REASON)

    def test_the_card_is_on_the_bos_task_only(self):
        for code in OTHER_CODES + ('HOTO',):
            page = self.client_for(self.scm).get(
                reverse('task_detail', args=[self.site.project_id, self.task(code).pk]))
            self.assertIsNone(page.context['bos_card'])
            self.assertNotContains(page, 'bosDeliveryCard')

    def test_a_damage_correction_does_not_move_the_last_received_date(self):
        dc = self.challan('DC-1', ('Cable', 'Mtr', '10'))
        with mock.patch('projects.views.date', wraps=date) as day:
            day.today.return_value = date(2026, 12, 5)
            self.receive(dc, received='6')
            day.today.return_value = date(2026, 12, 9)
            self.receive(dc, received='6', damaged='1')
        self.assertEqual(dc.line_items.get().grn_date, date(2026, 12, 9))
        self.assertEqual(bos_delivery.last_received_dates([self.site.pk]),
                         {self.site.pk: date(2026, 12, 5)})


class CommandTests(BosBase):

    def test_both_lists_and_nothing_written(self):
        old, ready, waiting, confirmed, cancelled = sites = [
            self.make_site('OPEX', f'Site {i}') for i in range(5)]
        for site in sites:
            self.receive(self.challan(f'DC-{site.pk}', ('BOS', 'LOT', '1'), site=site))
        self.challan('DC-OPEN', ('Lugs', 'Nos', '1'), site=waiting)
        self.confirm(confirmed)
        Task.objects.filter(pk=self.task(site=old).pk).update(
            status=Task.DONE, completed_at=timezone.now())
        Project.objects.filter(pk=cancelled.pk).update(status='Cancelled')
        before = (list(Task.objects.order_by('pk').values()), StatusTransition.objects.count(),
                  ActivityLog.objects.count(), BOSDeliveryConfirmation.objects.count())
        out = StringIO()
        call_command('bos_done_check', stdout=out)
        first, second = out.getvalue().split('2. ALL BOS LINES RECORDED')
        today = f'{timezone.localdate():%d %b %Y}'
        self.assertIn(f'{old.project_id} | - | {today} | DC-{old.pk}', first)
        self.assertIn(f'{ready.project_id} | - | {today} | DC-{ready.pk}', second)
        self.assertIn('BY SCM: 1\n', first)
        self.assertIn('CONFIRM: 1\n', second)
        self.assertEqual(before, (
            list(Task.objects.order_by('pk').values()), StatusTransition.objects.count(),
            ActivityLog.objects.count(), BOSDeliveryConfirmation.objects.count()))


class InsideATransactionTests(BosHelpers, TransactionTestCase):
    """Q3: every path to the lock is already inside a transaction. TransactionTestCase, so
    the test itself opens none and in_atomic_block is the code's own answer."""

    def test_create_edit_receipt_confirm_and_undo(self):
        self.build()
        seen = []
        real = bos_delivery.lock_bos_task

        def spy(task):
            seen.append(connection.in_atomic_block)
            return real(task)

        def locks(act):
            seen.clear()
            result = act()
            self.assertTrue(seen, 'the lock was not taken')
            self.assertTrue(all(seen), 'the lock was taken outside a transaction')
            return result

        client = self.client_for(self.scm)
        with mock.patch('projects.bos_delivery.lock_bos_task', spy), \
                mock.patch('projects.design_views.lock_bos_task', spy):
            locks(lambda: client.post(
                reverse('create_delivery_challan', args=[self.site.project_id]),
                {'dc_number': 'DC-T', 'vendor_id': dc_vendor_id(), 'dc_date': '2026-12-20',
                 'line_item_item_0': str(self.lugs().pk), 'line_item_qty_0': '1'}))
            dc = DeliveryChallan.objects.get(dc_number='DC-T')
            line = dc.line_items.get()
            locks(lambda: client.post(
                reverse('delivery_challan_edit', args=[self.site.project_id, dc.pk]),
                {'revision_count': '0', 'line_ids': str(line.pk),
                 'editable_line_ids': str(line.pk), 'dc_number': 'DC-T',
                 'vendor_id': dc_vendor_id(),
                 'po_number': '', 'issued_from_warehouse': '', 'dc_date': '2026-12-20',
                 'expected_delivery_date': '', 'notes': '', 'reason': 'Wrong quantity',
                 # BOS-B2b: a line that names an item can change its quantity only.
                 f'line_{line.pk}_qty': '2'}))
            line.refresh_from_db()
            self.assertEqual(line.ordered_quantity, 2)
            locks(lambda: self.receive(dc, client=client))
            row = locks(self.confirm)
            locks(lambda: undo_bos_delivery(self.site, self.scm.user, row.pk, REASON))


@skipUnless(connection.vendor == 'postgresql',
            'select_for_update is a no-op on SQLite; run under the real settings.')
class TwoConnectionTests(BosHelpers, TransactionTestCase):
    """Q3, on Postgres with two real connections. The first act is held open, uncommitted,
    until the second is seen waiting on a lock; then both finish."""

    def setUp(self):
        self.build()

    def overlap(self, first, second):
        """Run `first`, then `second` while `first` has not committed. Returns
        ({name: result or exception}, whether the second had to wait)."""
        holding, release, results = threading.Event(), threading.Event(), {}

        def run(name, act):
            try:
                if name == 'first':
                    with transaction.atomic():
                        results[name] = act()
                        holding.set()
                        release.wait(20)
                else:
                    holding.wait(20)
                    results[name] = act()
            except Exception as exc:   # handed to the test, which asserts on it
                results[name] = exc
            finally:
                holding.set()
                connection.close()

        threads = [threading.Thread(target=run, args=spec)
                   for spec in (('first', first), ('second', second))]
        for thread in threads:
            thread.start()
        waited, deadline = False, time.monotonic() + 5
        while not waited and threads[1].is_alive() and time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = "
                               "current_database() AND wait_event_type = 'Lock'")
                waited = cursor.fetchone()[0] > 0
            time.sleep(0.05)
        release.set()
        for thread in threads:
            thread.join(30)
            self.assertFalse(thread.is_alive(), 'a thread never finished')
        return results, waited

    def test_a_receipt_first_then_confirm_is_refused_on_the_new_figures(self):
        dc = self.challan('DC-1', ('Cable', 'Mtr', '10'))
        self.receive(dc, received='6')
        token, client = figures_token(bos_lines(self.site)), self.client_for(self.scm)
        results, waited = self.overlap(lambda: self.receive(dc, received='5', client=client),
                                       lambda: self.confirm(token=token))
        self.assertTrue(waited)
        self.assertEqual(str(results['second']), FIGURES_CHANGED)
        self.assertEqual(self.task().status, Task.IN_PROGRESS)
        self.assertFalse(BOSDeliveryConfirmation.objects.exists())

    def test_a_confirm_first_then_a_worse_receipt_ends_in_progress(self):
        dc = self.challan('DC-1', ('Cable', 'Mtr', '10'))
        self.receive(dc, received='6')
        client = self.client_for(self.scm)
        results, waited = self.overlap(self.confirm,
                                       lambda: self.receive(dc, received='5', client=client))
        self.assertTrue(waited)
        self.assertIsNone(results['second'])
        self.assertEqual(BOSDeliveryConfirmation.objects.count(), 1)
        self.assertEqual(self.task().status, Task.IN_PROGRESS)

    def test_b_two_receipts_on_different_challans_end_done(self):
        self.receive(self.challan('DC-1', ('BOS', 'LOT', '1')))
        self.confirm()
        two, three = (self.challan(n, ('Lugs', 'Nos', '1')) for n in ('DC-2', 'DC-3'))
        self.assertEqual(self.task().status, Task.IN_PROGRESS)
        c1, c2 = self.client_for(self.scm), self.client_for(self.scm)
        results, waited = self.overlap(lambda: self.receive(two, client=c1),
                                       lambda: self.receive(three, client=c2))
        self.assertTrue(waited)
        self.assertEqual(results, {'first': None, 'second': None})
        self.assertEqual(self.task().status, Task.DONE)

    def test_c_two_confirmations_at_once_leave_one_row(self):
        self.receive(self.challan('DC-1', ('BOS', 'LOT', '1')))
        results, waited = self.overlap(self.confirm, self.confirm)
        self.assertTrue(waited)
        self.assertEqual(str(results['second']), ALREADY_CONFIRMED)
        self.assertEqual(BOSDeliveryConfirmation.objects.count(), 1)
        self.assertEqual(self.task().status, Task.DONE)

    def test_d_ten_rounds_with_no_hand_holding_never_deadlock(self):
        """Receipt, receipt and confirm released together, ten times: whatever order
        Postgres picks, no act errors and the task agrees with the rows left behind."""
        for i in range(10):
            site = self.make_site('OPEX', f'Round {i}')
            two, three = (self.challan(f'R{i}-{n}', ('Cable', 'Mtr', '10'), site=site)
                          for n in (2, 3))
            self.receive(two, received='6')
            self.receive(three, received='6')
            token = figures_token(bos_lines(site))
            clients = [self.client_for(self.scm) for _ in range(2)]
            barrier, errors = threading.Barrier(3), []

            def run(act):
                barrier.wait()
                try:
                    act()
                except BosDeliveryRefused:
                    pass   # a refusal is a correct answer here; a deadlock is not
                except Exception as exc:
                    errors.append(repr(exc))
                finally:
                    connection.close()

            threads = [threading.Thread(target=run, args=(act,)) for act in (
                lambda: self.receive(two, received='10', client=clients[0]),
                lambda: self.receive(three, received='10', client=clients[1]),
                lambda: self.confirm(site, token=token))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
            self.assertEqual(errors, [])
            standing = BOSDeliveryConfirmation.objects.filter(project=site).exists()
            self.assertEqual(self.task(site=site).status,
                             Task.DONE if standing else Task.IN_PROGRESS)
