"""
WRN-B1 — pallets and the equipment register on RESCO (OPEX) sites: data, helpers, writers.
Rulings WR1 to WR5 and the 23 Dec 2026 pre-flight answers.

  T1   the database checks; the per-site HU unique; PROTECT; Residential rows stay blank
  WR2  which sites may be written
  WR5  who may add, by which path, and who may void; the helper against the real
       confirm_grn view (the drift test)
  T3   the writers' refusals, all-or-nothing clashes, void cascade, re-check under the lock
  P7   the same query count for 5 and 36 serials
"""
from datetime import date
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.db import IntegrityError, connection, transaction
from django.db.models import ProtectedError
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from . import equipment_pallets as ep
from . import om_equipment as eq
from . import permissions as P
from .models import (
    ActivityLog, DCLineItem, DeliveryChallan, GoodsReceipt, Pallet, Project, ProjectPhase,
    ResidentialEquipment, ResidentialEquipmentChange, ResidentialEquipmentUpload,
    SiteQaqcAssignment, Task,
)

E = ResidentialEquipment
DC = DeliveryChallan


def _profile(username, role, **flags):
    profile = User.objects.create_user(username=username, password='x').profile
    profile.role = role
    for name, value in flags.items():
        setattr(profile, name, value)
    profile.save()
    return profile


class PalletFixture(TestCase):
    """Two RESCO sites. site: pm, coord, se (holds a task), qaqc (its QA/QC engineer, who
    also holds a task). other: other_pm, other_se. `dc` is Received with a modules line."""

    @classmethod
    def setUpTestData(cls):
        cls.pm = _profile('wr_pm', 'PM')
        cls.coord = _profile('wr_coord', 'Project Coordinator')
        cls.se = _profile('wr_se', 'Site Engineer')
        cls.qaqc = _profile('wr_qaqc', 'Site Engineer')
        cls.other_pm = _profile('wr_pm2', 'PM')
        cls.other_se = _profile('wr_se2', 'Site Engineer')
        cls.om_head = _profile('wr_om', 'PM', is_om=True)
        cls.admin = _profile('wr_admin', 'Admin')
        cls.scm = _profile('wr_scm', 'SCM')
        cls.outsiders = [_profile('wr_bd', 'BD'), _profile('wr_fin', 'Finance'),
                         _profile('wr_sys', 'System Admin'), _profile('wr_ceo', 'CEO'),
                         _profile('wr_des', 'Design'), cls.other_pm, cls.om_head]
        cls.site = cls.make_site('Alpha', cls.pm)
        cls.site.coordinators.add(cls.coord)
        cls.other = cls.make_site('Bravo', cls.other_pm)
        cls.give_task(cls.site, cls.se)
        cls.give_task(cls.site, cls.qaqc)
        cls.give_task(cls.other, cls.other_se)
        SiteQaqcAssignment.objects.create(project=cls.site, engineer=cls.qaqc,
                                          assigned_by=cls.pm)
        cls.dc = cls.make_dc(cls.site)
        cls.other_dc = cls.make_dc(cls.other)

    @classmethod
    def make_site(cls, name, pm, project_type='OPEX', status='Active', **kw):
        return Project.objects.create(
            customer_name=name, customer_phone='9876543210', site_address='1 Road',
            city='Lucknow', project_type=project_type, status=status, assigned_pm=pm, **kw)

    @classmethod
    def give_task(cls, site, profile):
        phase, _ = ProjectPhase.objects.get_or_create(
            project=site, phase_name='Execution', defaults={'phase_order': 1})
        return Task.objects.create(phase=phase, task_name=f'T {profile.pk}', task_order=1,
                                   assigned_role='Site Engineer', assigned_to=profile)

    @classmethod
    def make_dc(cls, site, status=DC.RECEIVED, category=DCLineItem.SOLAR_MODULES):
        dc = DC.objects.create(project=site, dc_number=f'DC-{DC.objects.count() + 1}',
                               dc_date=date(2026, 12, 1), status=status)
        DCLineItem.objects.create(challan=dc, boq_category=category, item_description='x',
                                  ordered_quantity=Decimal('36'))
        return dc

    def grn(self, dc):
        return GoodsReceipt.objects.create(challan=dc, kind='receipt', recorded_by=self.se,
                                           receipt_date=date(2026, 12, 2))

    def add(self, actor=None, site=None, n=3, prefix='SS', **kw):
        data = {'hu_number': 'HU-1', 'item_code': 'IC', 'model': 'SAT-625', 'watts': 625,
                'printed_count': n, 'make': 'Saatvik', 'challan': self.dc,
                'serials': [f'{prefix}{i:04d}' for i in range(n)], **kw}
        # A fresh User each time, as a request has: no relation cached by an earlier call.
        user = User.objects.get(pk=(actor or self.pm).user_id)
        return ep.add_pallet(user, site or self.site, **data)

    def refused(self, *words, **kw):
        """add() is refused with every one of `words`, and nothing at all is written."""
        before = (Pallet.objects.count(), E.objects.count())
        with self.assertRaises(ep.PalletRefused) as caught:
            self.add(**kw)
        for word in words:
            self.assertIn(word, str(caught.exception))
        self.assertEqual((Pallet.objects.count(), E.objects.count()), before)
        return caught.exception


class ConstraintTests(PalletFixture):

    def make(self, **kw):
        data = {'project': self.site, 'challan': self.dc, 'hu_number': 'H1',
                'hu_normalised': 'H1', 'model': 'M', 'watts': 625, 'printed_count': 36,
                'created_by': self.pm, **kw}
        return Pallet.objects.create(**data)

    def bad(self, name, **kw):
        with self.assertRaises(IntegrityError) as caught, transaction.atomic():
            self.make(**kw)
        self.assertIn(name, str(caught.exception))

    def test_hu_unique_per_site_among_active_only(self):
        first = self.make()
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make()
        self.make(project=self.other, challan=self.other_dc)  # another site: allowed
        Pallet.objects.filter(pk=first.pk).update(
            voided_at=timezone.now(), voided_by=self.pm, void_note='x')
        self.make()

    def test_checks(self):
        self.bad('pallet_hu_required', hu_number='', hu_normalised='')
        self.bad('pallet_printed_count', printed_count=0)
        self.bad('pallet_watts', watts=0)
        self.bad('pallet_challan_or_backfill_note', challan=None)
        self.bad('pallet_grn_needs_challan', challan=None, backfill_note='old',
                 grn=self.grn(self.dc))
        now = timezone.now()
        self.bad('pallet_void_fields', voided_at=now)
        self.bad('pallet_void_fields', voided_at=now, voided_by=self.pm)
        self.bad('pallet_void_fields', void_note='x')

    def test_sheet_photo_is_all_or_none(self):
        photo = {'sheet_photo_name': 'a.jpg', 'sheet_photo_bucket': 'b',
                 'sheet_photo_path': 'p', 'sheet_photo_mime': 'image/jpeg',
                 'sheet_photo_size': 1, 'sheet_photo_uploaded_by': self.se,
                 'sheet_photo_uploaded_at': timezone.now()}
        for missing in photo:
            with self.subTest(missing=missing):
                self.bad('pallet_sheet_photo_fields',
                         **{k: v for k, v in photo.items() if k != missing})
        self.make(**photo)

    def test_status_values_and_protect(self):
        pallet = self.add()
        with self.assertRaises(IntegrityError), transaction.atomic():
            pallet.items.update(status='lost')
        pallet.items.update(status=E.STATUS_INSTALLED)
        for target in (pallet, self.dc):
            with self.assertRaises(ProtectedError):
                target.delete()

    def test_residential_items_leave_both_columns_null(self):
        site = self.make_site('Res', self.pm, 'Residential', 'Commissioned')
        item = eq.add_equipment(site, self.pm.user, {'item_type': 'panel', 'serial': 'R1'})
        item.refresh_from_db()
        self.assertIsNone(item.status)
        self.assertIsNone(item.pallet_id)


class SiteRuleTests(PalletFixture):

    def test_writable_statuses(self):
        for status, _label in Project.STATUS_CHOICES:
            with self.subTest(status=status):
                Project.objects.filter(pk=self.site.pk).update(status=status)
                if status == 'Cancelled':
                    self.refused(ep.SITE_CLOSED)
                else:
                    self.add(hu_number=f'HU {status}', prefix=status)

    def test_deleted_refused_and_test_site_allowed(self):
        Project.objects.filter(pk=self.site.pk).update(is_deleted=True)
        self.refused(ep.SITE_CLOSED)
        Project.objects.filter(pk=self.site.pk).update(is_deleted=False, is_test=True)
        self.add()

    def test_other_site_types_refused_by_every_writer(self):
        for kind in ('Residential', 'CAPEX'):
            with self.subTest(kind=kind):
                site = self.make_site(kind, self.pm, kind, 'Commissioned')
                for actor in (self.pm, self.admin):
                    self.refused(ep.NOT_A_RESCO_SITE, actor=actor, site=site,
                                 challan=self.make_dc(site))
                item = E.objects.create(project=site, item_type=E.PANEL, serial=kind,
                                        serial_normalised=kind.upper(), created_by=self.pm)
                pallet = Pallet.objects.create(
                    project=site, hu_number='H', hu_normalised='H', model='M', watts=1,
                    printed_count=1, backfill_note='x', created_by=self.pm)
                for writer, row in ((ep.void_opex_item, item), (ep.void_pallet, pallet)):
                    with self.assertRaisesMessage(ep.PalletRefused, ep.NOT_A_RESCO_SITE):
                        writer(self.pm.user, row, 'x')
                    row.refresh_from_db()
                    self.assertIsNone(row.voided_at)

    def test_closed_site_refuses_voids(self):
        pallet = self.add()
        Project.objects.filter(pk=self.site.pk).update(status='Cancelled')
        for writer, row in ((ep.void_pallet, pallet), (ep.void_opex_item, pallet.items.first())):
            with self.assertRaisesMessage(ep.PalletRefused, ep.SITE_CLOSED):
                writer(self.pm.user, row, 'x')

    def test_view_helper(self):
        self.assertTrue(P.user_can_view_opex_equipment(self.se.user, self.site))
        self.assertTrue(P.user_can_view_opex_equipment(self.qaqc.user, self.site))
        self.assertFalse(P.user_can_view_opex_equipment(self.other_se.user, self.site))
        self.assertFalse(P.user_can_view_opex_equipment(self.om_head.user, self.site))
        residential = self.make_site('Res', self.pm, 'Residential')
        self.assertFalse(P.user_can_view_opex_equipment(self.pm.user, residential))


class WhoMayAddTests(PalletFixture):

    def test_paths(self):
        for actor, with_dc, without in (
                (self.admin, 'admin', 'admin'), (self.pm, 'manager', 'manager'),
                (self.coord, 'manager', 'manager'), (self.se, 'site_engineer', ''),
                (self.scm, 'scm', ''), (self.qaqc, '', ''), (self.other_se, '', ''),
                *((outsider, '', '') for outsider in self.outsiders)):
            with self.subTest(actor=actor.user.username):
                self.assertEqual(P.user_can_add_pallet(actor.user, self.site, self.dc), with_dc)
                self.assertEqual(P.user_can_add_pallet(actor.user, self.site, None), without)

    def test_each_allowed_actor_adds(self):
        for i, (actor, extra) in enumerate((
                (self.se, {}), (self.pm, {}), (self.coord, {}), (self.admin, {}),
                (self.scm, {'on_behalf_reason': 'Engineer on leave'}),
                (self.pm, {'challan': None, 'backfill_note': 'Delivered in 2025'}),
                (self.admin, {'challan': None, 'backfill_note': 'Delivered in 2025'}))):
            with self.subTest(i=i):
                pallet = self.add(actor, hu_number=f'H{i}', prefix=f'P{i}-', **extra)
                self.assertEqual(pallet.created_by, actor)
                self.assertEqual(pallet.on_behalf_reason, extra.get('on_behalf_reason', ''))
                self.assertEqual(pallet.backfill_note, extra.get('backfill_note', ''))

    def test_outsiders_refused(self):
        for actor in (*self.outsiders, self.qaqc, self.other_se):
            with self.subTest(actor=actor.user.username):
                self.refused(ep.MAY_NOT_ADD, actor=actor)
        self.refused(ep.MAY_NOT_ADD, actor=self.se, challan=None, backfill_note='x')
        self.refused(ep.MAY_NOT_ADD, actor=self.scm, challan=None, backfill_note='x')

    def test_om_head_allowed_only_as_assigned_pm(self):
        Project.objects.filter(pk=self.site.pk).update(assigned_pm=self.om_head)
        self.add(self.om_head)

    def test_another_sites_challan_refused(self):
        for actor in (self.se, self.pm, self.admin, self.scm):
            self.refused(ep.CHALLAN_NOT_THIS_SITE, actor=actor, challan=self.other_dc)

    def test_reason_and_note_only_on_their_own_path(self):
        self.refused('Say why you are adding', actor=self.scm)
        self.refused('Say why you are adding', actor=self.scm, on_behalf_reason='  ')
        self.refused('or say in the note', actor=self.pm, challan=None)
        for actor in (self.se, self.pm, self.admin):
            self.refused('on-behalf reason is only', actor=actor, on_behalf_reason='x')
            self.refused('backfill note is only', actor=actor, backfill_note='x')
        self.refused('backfill note is only', actor=self.scm, on_behalf_reason='x',
                     backfill_note='x')

    def test_inactive_people_refused(self):
        for actor in (self.pm, self.admin, self.scm, self.se):
            actor.is_active = False
            actor.save()
            self.refused(ep.MAY_NOT_ADD, actor=actor)


class ReceiptGateDriftTests(PalletFixture):
    """Answer 1: user_can_receive_on_challan() names the same people confirm_grn admits."""

    def view_admits(self, profile, dc):
        """Whether the real view lets this person past its gate. An empty post is refused
        later, for its content, with a redirect back to the challan; the gate answers 403
        or 404, and a dead login is sent to the login page."""
        client = Client()
        client.force_login(profile.user)
        response = client.post(reverse('confirm_grn', args=[dc.project.project_id, dc.pk]))
        self.assertIn(response.status_code, (302, 403, 404))
        return (response.status_code == 302
                and response.url == reverse('delivery_challan_detail',
                                            args=[dc.project.project_id, dc.pk]))

    def test_same_answer_for_every_kind_of_user(self):
        dc = self.make_dc(self.site, status=DC.EXPECTED)
        gone = _profile('wr_gone', 'Site Engineer')
        self.give_task(self.site, gone)
        User.objects.filter(pk=gone.user_id).update(is_active=False)
        gone.user.refresh_from_db()
        admitted = []
        for actor in (self.se, self.other_se, self.qaqc, self.pm, self.coord, self.scm,
                      self.admin, gone, *self.outsiders):
            with self.subTest(actor=actor.user.username):
                answer = P.user_can_receive_on_challan(actor.user, dc)
                self.assertEqual(answer, self.view_admits(actor, dc))
                if answer:
                    admitted.append(actor)
        self.assertEqual(admitted, [self.se])

    def test_known_difference_deactivated_profile_with_a_live_login(self):
        """confirm_grn does not ask UserProfile.is_active (SECONDARY_FINDINGS, WRN-B1). If
        this fails because the view now refuses, move the case into the test above."""
        dc = self.make_dc(self.site, status=DC.EXPECTED)
        self.se.is_active = False
        self.se.save()
        self.assertFalse(P.user_can_receive_on_challan(self.se.user, dc))
        self.assertTrue(self.view_admits(self.se, dc))

    def test_known_difference_received_challan(self):
        self.assertTrue(P.user_can_receive_on_challan(self.se.user, self.dc))
        self.assertFalse(self.view_admits(self.se, self.dc))


class AddPalletRuleTests(PalletFixture):

    def test_writes_the_pallet_and_its_items_and_no_other_rows(self):
        grn = self.grn(self.dc)
        logs = ActivityLog.objects.count()
        pallet = self.add(self.se, hu_number='  hu 9 ', grn=grn)
        pallet.refresh_from_db()
        self.assertEqual((pallet.hu_number, pallet.hu_normalised), ('hu 9', 'HU9'))
        self.assertEqual((pallet.challan, pallet.grn, pallet.watts, pallet.printed_count),
                         (self.dc, grn, 625, 3))
        self.assertEqual(pallet.sheet_photo_path, '')
        items = list(pallet.items.order_by('pk'))
        self.assertEqual([i.serial for i in items], ['SS0000', 'SS0001', 'SS0002'])
        for i in items:
            self.assertEqual((i.project, i.item_type, i.make, i.model, i.rating, i.status,
                              i.created_by),
                             (self.site, 'panel', 'Saatvik', 'SAT-625', Decimal('625'),
                              'received', self.se))
        self.assertFalse(ResidentialEquipmentChange.objects.exists())
        self.assertFalse(ResidentialEquipmentUpload.objects.exists())
        self.assertEqual(ActivityLog.objects.count(), logs)

    def test_challan_status_for_every_path(self):
        actors = ((self.se, {}), (self.scm, {'on_behalf_reason': 'x'}), (self.pm, {}),
                  (self.admin, {}))
        for a, (actor, extra) in enumerate(actors):
            for s, (status, _label) in enumerate(DC.STATUS_CHOICES):
                with self.subTest(actor=actor.role, status=status):
                    kw = dict(extra, actor=actor, challan=self.make_dc(self.site, status),
                              hu_number=f'H{a}{s}', prefix=f'{a}{s}-')
                    if status == DC.EXPECTED:
                        self.refused(ep.RECEIPT_FIRST, **kw)
                    else:
                        self.add(**kw)

    def test_challan_without_modules_refused(self):
        for actor in (self.se, self.admin):
            self.refused(ep.NO_MODULES_LINE, actor=actor,
                         challan=self.make_dc(self.site, category=DCLineItem.BOS))

    def test_receipt_must_be_the_challans(self):
        self.refused('another challan', grn=self.grn(self.make_dc(self.site)))
        self.refused('needs its delivery challan', challan=None, backfill_note='x',
                     grn=self.grn(self.dc))

    def test_serial_list(self):
        self.refused('at least one serial', serials=[])
        self.refused('Serial 2 is blank', serials=['A', ' ', 'B'])
        self.refused('Serial a 1 is in the list more than once', serials=['A1', 'a 1', 'B'])
        self.refused('4 serials were entered, but the sheet says 3', printed_count=3,
                     serials=list('ABCD'))
        self.refused('Serial 1 is longer than', serials=['A' * 101, 'B', 'C'])

    def test_shortfall(self):
        self.refused('2 of 3 serials', serials=['A', 'B'])
        self.refused('2 of 3 serials', serials=['A', 'B'], shortfall_reason='  ')
        self.refused('none are missing', shortfall_reason='torn')
        pallet = self.add(serials=['A', 'B'], shortfall_reason='Label torn')
        self.assertEqual((pallet.shortfall_reason, pallet.items.count()), ('Label torn', 2))

    def test_sheet_values(self):
        self.refused('Enter the pallet', hu_number=' ')
        self.refused('Enter the module model', model='')
        for value in (0, -1, None, '625', True, 625.5, ep.WATTS_MAX + 1):
            self.refused('Watts must be', watts=value)
        for value in (0, None, True, ep.PRINTED_COUNT_MAX + 1):
            self.refused('The printed count must be', printed_count=value)
        self.refused('The item code is longer than 64', item_code='x' * 65)

    def test_every_fault_is_told_at_once(self):
        exc = self.refused(hu_number='', model='', watts=0)
        self.assertEqual(len(exc.errors), 3)

    def test_same_pallet_number_on_one_site(self):
        self.add(hu_number='HU 123')
        self.refused('Pallet HU 123 is already recorded', hu_number='hu123', prefix='X')
        self.add(self.other_pm, site=self.other, challan=self.other_dc, hu_number='hu123',
                 prefix='X')

    def test_clashes_are_all_or_nothing_and_name_every_serial(self):
        self.add(self.other_pm, site=self.other, challan=self.other_dc,
                 serials=['Q1', 'Q2', 'Q3'])
        self.add(serials=['L1'], printed_count=1)
        exc = self.refused(hu_number='HU-2', serials=['q 1', 'NEW', 'Q3', 'L1'],
                           printed_count=4)
        there = f'already registered as an active panel on site {self.other.project_id}.'
        self.assertEqual(exc.errors, [
            f'Serial q 1 is {there}', f'Serial Q3 is {there}',
            'Serial L1 is already registered as an active panel on this site.'])

    def test_clash_with_a_residential_site_and_not_with_another_type(self):
        home = self.make_site('Res', self.pm, 'Residential', 'Commissioned')
        eq.add_equipment(home, self.pm.user, {'item_type': 'panel', 'serial': 'R1'})
        eq.add_equipment(home, self.pm.user, {'item_type': 'inverter', 'serial': 'R2'})
        self.refused(f'on site {home.project_id}', serials=['R1'], printed_count=1)
        self.add(serials=['R2'], printed_count=1)

    def test_serial_taken_in_the_same_instant_is_a_refusal(self):
        self.add(self.other_pm, site=self.other, challan=self.other_dc, serials=['Q1'],
                 printed_count=1)
        with mock.patch.object(ep, '_serial_clashes', return_value={}):
            self.refused('by someone else just now', serials=['Q1', 'Q2'], printed_count=2)

    def test_right_removed_between_load_and_write_is_refused(self):
        user = User.objects.get(pk=self.se.user_id)
        self.assertEqual(P.user_can_add_pallet(user, self.site, self.dc), 'site_engineer')
        Task.objects.filter(assigned_to=self.se).delete()
        self.refused(ep.MAY_NOT_ADD, actor=self.se)
        # The page's own copies of the site and the challan are stale; the locked rows decide.
        Project.objects.filter(pk=self.site.pk).update(status='Cancelled')
        self.assertEqual(self.site.status, 'Active')
        self.refused(ep.SITE_CLOSED, actor=self.pm)
        Project.objects.filter(pk=self.site.pk).update(status='Active')
        DC.objects.filter(pk=self.dc.pk).update(status=DC.EXPECTED)
        self.refused(ep.RECEIPT_FIRST, actor=self.pm)

    def test_the_challan_is_locked_before_the_project(self):
        order = []
        lock_dc, lock_project = ep.lock_challan, ep._lock_project
        with mock.patch.object(ep, 'lock_challan',
                               side_effect=lambda c: order.append('challan') or lock_dc(c)), \
             mock.patch.object(ep, '_lock_project',
                               side_effect=lambda p: order.append('project') or lock_project(p)):
            self.add()
        self.assertEqual(order, ['challan', 'project'])

    def test_query_count_is_flat_and_bounded(self):
        for actor, extra in ((self.se, {}), (self.pm, {}), (self.coord, {}), (self.admin, {}),
                             (self.scm, {'on_behalf_reason': 'x'})):
            counts = []
            for n in (5, 36):
                kw = dict(extra, n=n, hu_number=f'{actor.pk}/{n}', prefix=f'{actor.pk}/{n}/')
                with CaptureQueriesContext(connection) as queries:
                    self.add(actor, **kw)
                counts.append(len(queries) - 1)  # less add()'s own read of the User
            with self.subTest(actor=actor.role):
                print(f'\nWRN-B1 queries, {actor.role}: 5 serials {counts[0]}, '
                      f'36 serials {counts[1]}')
                self.assertEqual(counts[0], counts[1])
                self.assertLessEqual(counts[0], 20)


class VoidTests(PalletFixture):

    def setUp(self):
        self.pallet = self.add(self.se)

    def test_only_the_manager_and_admin_void(self):
        item = self.pallet.items.first()
        for actor in (self.se, self.scm, self.qaqc, self.other_se, *self.outsiders):
            with self.subTest(actor=actor.user.username):
                for writer, row in ((ep.void_pallet, self.pallet), (ep.void_opex_item, item)):
                    with self.assertRaisesMessage(ep.PalletRefused, ep.MAY_NOT_VOID):
                        writer(actor.user, row, 'x')
        self.assertFalse(E.objects.filter(voided_at__isnull=False).exists())
        self.assertFalse(Pallet.objects.filter(voided_at__isnull=False).exists())
        for actor, row in zip((self.pm, self.coord, self.admin), self.pallet.items.all()):
            ep.void_opex_item(actor.user, row, 'Broken')
        self.pallet.refresh_from_db()
        self.assertTrue(self.pallet.is_active)  # stays active with no active item left
        ep.void_pallet(self.coord.user, self.pallet, 'x')

    def test_pallet_void_cascades_and_frees_number_and_serials(self):
        first = self.pallet.items.first()
        ep.void_opex_item(self.pm.user, first, 'Broken')
        for note in ('', '  ', None):
            with self.assertRaisesMessage(ep.PalletRefused, ep.VOID_NOTE_REQUIRED):
                ep.void_pallet(self.admin.user, self.pallet, note)
        self.assertEqual(self.pallet.items.filter(voided_at__isnull=True).count(), 2)
        ep.void_pallet(self.admin.user, self.pallet, ' Wrong site ')
        self.pallet.refresh_from_db()
        self.assertEqual((self.pallet.void_note, self.pallet.voided_by),
                         ('Wrong site', self.admin))
        first.refresh_from_db()
        self.assertEqual((first.void_note, first.voided_by), ('Broken', self.pm))
        others = self.pallet.items.exclude(pk=first.pk)
        self.assertEqual({(i.void_note, i.voided_by) for i in others},
                         {('Pallet voided: Wrong site', self.admin)})
        with self.assertRaisesMessage(ep.PalletRefused, 'already voided'):
            ep.void_pallet(self.pm.user, self.pallet, 'again')
        self.add(self.se)  # same number, same serials

    def test_item_void_needs_a_note_and_happens_once(self):
        item = self.pallet.items.first()
        with self.assertRaisesMessage(ep.PalletRefused, ep.VOID_NOTE_REQUIRED):
            ep.void_opex_item(self.pm.user, item, ' ')
        ep.void_opex_item(self.pm.user, item, 'Broken')
        with self.assertRaisesMessage(ep.PalletRefused, 'already voided'):
            ep.void_opex_item(self.admin.user, item, 'again')
        item.refresh_from_db()
        self.assertEqual(item.void_note, 'Broken')

    def test_pallet_void_touches_no_other_pallet(self):
        other = self.add(hu_number='HU-2', prefix='Z')
        ep.void_pallet(self.pm.user, self.pallet, 'x')
        self.assertEqual(other.items.filter(voided_at__isnull=True).count(), 3)
