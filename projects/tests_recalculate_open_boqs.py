"""
DW-13 — recalculate_open_boqs: open BOQs brought up to the current formula rules.

WHAT THIS FILE PROVES
  * An open BOQ with a stale calculated line is brought up to date: one BOQRecalculation
    (source catch_up, actor the --as user) and one activity entry per BOQ.
  * A released BOQ is untouched; so is one at PM approval unless --include-pm-approval (Q-A).
    Test, deleted and Cancelled sites are left out.
  * An overridden line is skipped and listed. A BOQ with an ordered line (an ordered quantity
    or an order line) that would change is skipped whole and listed (Q-C1); so is a BOQ in a
    locked procurement group (Q-C2).
  * The reviewer path (Q-B): a line that works out to 0 is set to 0 and kept.
  * A chained rule follows its recalculated driver.
  * --only writes only the named targets, and warns about an unnamed stale driver (Q-C5).
  * A dry run writes nothing. --apply without --as, or with a wrong --expect, refuses and
    writes nothing. A second dry run after --apply finds nothing.
  * No notification is sent (C6).
  * Queries (Q-C6): the same for a small and a large sheet, plus one per line written.
  * The activity text is split into "(continued)" entries past 255 characters (Q-C4); the
    code is not counted as human activity (Q-C3).
  * _blocked_line_ids() agrees with formula_line_blocked() line by line.

RUNNER: manage.py test projects.tests_recalculate_open_boqs --settings=solarpms.test_settings
"""
import re
import uuid
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from .activity_codes import NON_ACTIVITY_CODES
from .boq_formulas import FormulaChange, FormulaSummary, formula_line_blocked, sheet_line
from .management.commands import recalculate_open_boqs as cmd
from .models import (
    ActivityLog, BOQItem, BOQLineOverride, BOQRecalculation, Notification, SiteGroup,
    SiteGroupMembership, Vendor, VendorOrder, VendorOrderLine,
    DESIGN_AWAITING_HEAD_QC, DESIGN_AWAITING_PM_APPROVAL, DESIGN_IN_QC, DESIGN_RELEASED,
    FORMULA_SOURCE_CATCH_UP, SITE_GROUP_LOCKED,
)
from .tests_boq_formula_apply import FormulaBase, _profile

D = Decimal


class CatchUpBase(FormulaBase):
    """FormulaBase's three rules (FX-EARTH = 5 x arresters, FX-LOG = inverters / 10 at least
    1, FX-RS485 = 5 x FX-LOG) and a site at the Head's approval whose earthing line is stale:
    two arresters give 10 m, the line holds 4."""

    def setUp(self):
        super().setUp()
        self._rules()
        self.admin = _profile('fxadmin', 'Admin')
        self.open_site = self._stale_site('FX-OPEN')

    def _stale_site(self, code, design=DESIGN_AWAITING_HEAD_QC, earth=4, **fields):
        """`design` is the design status; `fields` are written on the Project."""
        site, _assignment = self._opex_site(code, status=design)
        if fields:
            type(site).objects.filter(pk=site.pk).update(**fields)
        self._line('FX-LA1', 2, site)
        self._line('FX-EARTH', earth, site)
        self._line('FX-INV1', 5, site)
        self._line('FX-LOG', 1, site)
        self._line('FX-RS485', 5, site)
        return site

    def _run(self, *args):
        out = StringIO()
        call_command('recalculate_open_boqs', *args, stdout=out)
        return out.getvalue()

    def _checksum(self, *args):
        return re.search(r'Checksum: ([0-9a-f]{12})', self._run(*args)).group(1)

    def _apply(self, *args):
        digest = self._checksum(*args)
        return self._run(*args, '--apply', '--expect', digest, '--as', 'fxadmin')

    def _state(self):
        """Everything the command could write: every line's quantity, and the row counts of
        the records and the activity log."""
        return (sorted(BOQItem.objects.values_list('pk', 'boq_quantity')),
                BOQRecalculation.objects.count(), ActivityLog.objects.count(),
                BOQLineOverride.objects.count())


class BringsUpToDateTests(CatchUpBase):

    def test_a_stale_line_is_brought_up_to_date_with_its_record_and_activity_entry(self):
        out = self._apply()
        self.assertIn('FX-OPEN (awaiting_head_qc)', out)
        self.assertIn('FX-EARTH 4 -> 10', out)
        self.assertEqual(self._qty('FX-EARTH', self.open_site), D('10'))
        record = BOQRecalculation.objects.get()
        self.assertEqual((record.item_code, record.quantity_before, record.quantity_after,
                          record.source, record.actor),
                         ('FX-EARTH', D('4'), D('10'), FORMULA_SOURCE_CATCH_UP, self.admin))
        self.assertIsNotNone(record.line)
        entry = ActivityLog.objects.get(action_code=cmd.ACTION_CODE)
        self.assertEqual((entry.project, entry.actor, entry.entity_type),
                         (self.open_site, self.admin, 'BOQ'))
        self.assertEqual(entry.action, 'Calculated lines brought up to date: FX-EARTH 4 → 10')

    def test_a_second_dry_run_after_apply_finds_nothing(self):
        self._apply()
        out = self._run()
        self.assertIn('Nothing to bring up to date.', out)
        self.assertIn('0 to write, 0 line(s)', out)

    def test_a_chained_rule_follows_its_recalculated_driver(self):
        BOQItem.objects.filter(boq__project=self.open_site, item_master__code='FX-INV1') \
            .update(boq_quantity=D('25'))
        self._apply()
        # 25 inverters: 3 loggers, and the RS485 follows the NEW logger count, not the old 1.
        self.assertEqual(self._qty('FX-LOG', self.open_site), D('3'))
        self.assertEqual(self._qty('FX-RS485', self.open_site), D('15'))

    def test_a_line_that_works_out_to_zero_is_set_to_zero_and_kept(self):
        BOQItem.objects.filter(boq__project=self.open_site, item_master__code='FX-LA1') \
            .update(boq_quantity=D('0'))
        self._apply()
        lines = self._lines('FX-EARTH', self.open_site)
        self.assertEqual([line.boq_quantity for line in lines], [D('0')])
        record = BOQRecalculation.objects.get()
        self.assertEqual((record.quantity_before, record.quantity_after), (D('4'), D('0')))

    def test_a_missing_calculated_line_is_added(self):
        BOQItem.objects.filter(boq__project=self.open_site, item_master__code='FX-EARTH').delete()
        out = self._apply()
        self.assertIn('FX-EARTH added: 10 Meter', out)
        self.assertEqual(self._qty('FX-EARTH', self.open_site), D('10'))
        self.assertIn('FX-EARTH added: 10', ActivityLog.objects.get(
            action_code=cmd.ACTION_CODE).action)

    def test_every_open_status_is_in_scope_and_the_two_later_ones_are_not(self):
        for status in ('awaiting_head_arka', 'qc_failed', 'pm_rejected', 'survey_returned',
                       'in_design', 'arka_submitted', 'arka_rejected', 'artifacts_uploaded',
                       'in_qc', 'awaiting_head_qc'):
            self.assertIn(status, cmd.OPEN_STATUSES)
        self.assertNotIn(DESIGN_RELEASED, cmd.OPEN_STATUSES)
        self.assertNotIn(DESIGN_AWAITING_PM_APPROVAL, cmd.OPEN_STATUSES)


class LeftAloneTests(CatchUpBase):

    def test_a_released_boq_is_untouched(self):
        released = self._stale_site('FX-REL', design=DESIGN_RELEASED)
        self._apply()
        self.assertEqual(self._qty('FX-EARTH', released), D('4'))
        self.assertFalse(BOQRecalculation.objects.filter(boq__project=released).exists())
        self.assertFalse(ActivityLog.objects.filter(project=released,
                                                    action_code=cmd.ACTION_CODE).exists())
        self.assertEqual(self._qty('FX-EARTH', self.open_site), D('10'))   # the run did run

    def test_pm_approval_only_with_its_flag(self):
        at_pm = self._stale_site('FX-PM', design=DESIGN_AWAITING_PM_APPROVAL)
        self._apply()
        self.assertEqual(self._qty('FX-EARTH', at_pm), D('4'))
        self._apply('--include-pm-approval')
        self.assertEqual(self._qty('FX-EARTH', at_pm), D('10'))

    def test_test_deleted_and_cancelled_sites_are_left_out(self):
        sites = [self._stale_site('FX-TEST', is_test=True),
                 self._stale_site('FX-DEL', is_deleted=True),
                 self._stale_site('FX-CAN', status='Cancelled')]
        out = self._apply()
        for site in sites:
            with self.subTest(site=site.project_id):
                self.assertEqual(self._qty('FX-EARTH', site), D('4'))
                self.assertNotIn(site.project_id, out)

    def test_an_overridden_line_is_skipped_and_listed(self):
        line = self._lines('FX-EARTH', self.open_site)[0]
        BOQLineOverride.objects.create(line=line, note='Measured on site',
                                       set_by=self.designer)
        out = self._apply()
        self.assertEqual(self._qty('FX-EARTH', self.open_site), D('4'))
        self.assertIn('left at its override: FX-EARTH 4 Meter (the rule gives 10)', out)
        self.assertEqual(BOQLineOverride.objects.get().note, 'Measured on site')
        self.assertFalse(BOQRecalculation.objects.exists())

    def test_a_boq_with_an_ordered_line_is_skipped_whole_and_listed(self):
        # The logger is stale too, so the BOQ has two writes; neither happens.
        BOQItem.objects.filter(boq__project=self.open_site, item_master__code='FX-INV1') \
            .update(boq_quantity=D('25'))
        BOQItem.objects.filter(boq__project=self.open_site, item_master__code='FX-EARTH') \
            .update(ordered_quantity=D('4'))
        before = self._state()
        out = self._apply()
        self.assertIn('FX-OPEN (awaiting_head_qc) - SKIPPED: ordered line FX-EARTH', out)
        self.assertEqual(self._state(), before)

    def test_a_boq_with_an_order_line_is_skipped_whole_and_listed(self):
        line = self._lines('FX-EARTH', self.open_site)[0]
        self._order_line(line)
        before = self._state()
        out = self._apply()
        self.assertIn('SKIPPED: ordered line FX-EARTH', out)
        self.assertEqual(self._state(), before)

    def test_a_boq_in_a_locked_procurement_group_is_skipped_and_listed(self):
        group = SiteGroup.objects.create(
            program=self.program, name='Batch 1', status=SITE_GROUP_LOCKED,
            created_by=self.pm, locked_by=self.pm, locked_at=timezone.now())
        SiteGroupMembership.objects.create(group=group, project=self.open_site, added_by=self.pm)
        before = self._state()
        out = self._apply()
        self.assertIn('SKIPPED: locked procurement group', out)
        self.assertEqual(self._state(), before)

    def _order_line(self, line):
        scm = _profile('fxscm', 'SCM')
        order = VendorOrder.objects.create(
            vendor=Vendor.objects.create(name='FX Vendor'), project_type='OPEX',
            total_amount=D('5000'), created_by=scm, client_uuid=uuid.uuid4())
        return VendorOrderLine.objects.create(
            order=order, item_master=line.item_master, item_code=line.item_master.code,
            item_description=line.description, item_unit=line.uom, quantity=D('4'),
            boq_item=line)


class OnlyTests(CatchUpBase):

    def setUp(self):
        super().setUp()
        # The logger is stale (25 inverters: 3, the line holds 1); the RS485 holds 2, stale
        # against both the saved logger (5) and the recalculated one (15).
        BOQItem.objects.filter(boq__project=self.open_site, item_master__code='FX-INV1') \
            .update(boq_quantity=D('25'))
        BOQItem.objects.filter(boq__project=self.open_site, item_master__code='FX-RS485') \
            .update(boq_quantity=D('2'))

    def test_only_writes_the_named_targets(self):
        self._apply('--only', 'FX-LOG')
        self.assertEqual(self._qty('FX-LOG', self.open_site), D('3'))
        self.assertEqual(self._qty('FX-EARTH', self.open_site), D('4'))
        self.assertEqual(self._qty('FX-RS485', self.open_site), D('2'))
        self.assertEqual(list(BOQRecalculation.objects.values_list('item_code', flat=True)),
                         ['FX-LOG'])

    def test_an_unnamed_stale_driver_is_read_as_saved_and_warned_about(self):
        out = self._run('--only', 'FX-RS485')
        self.assertIn('WARNING: FX-RS485 is worked out from FX-LOG as saved (1), which is '
                      'itself out of date (1 -> 3)', out)
        self._apply('--only', 'FX-RS485')
        self.assertEqual(self._qty('FX-RS485', self.open_site), D('5'))   # 5 x the saved 1
        self.assertEqual(self._qty('FX-LOG', self.open_site), D('1'))

    def test_an_unknown_or_uncalculated_code_is_refused(self):
        with self.assertRaisesMessage(CommandError, 'FX-LA1, FX-NOPE'):
            self._run('--only', 'FX-NOPE,FX-LA1')


class RefusalTests(CatchUpBase):

    def test_a_dry_run_writes_nothing(self):
        before = self._state()
        out = self._run()
        self.assertIn('FX-EARTH 4 -> 10', out)
        self.assertIn('DRY RUN', out)
        self.assertEqual(self._state(), before)

    def test_apply_without_as_refuses(self):
        digest = self._checksum()
        before = self._state()
        with self.assertRaisesMessage(CommandError, '--apply needs --as USERNAME'):
            self._run('--apply', '--expect', digest)
        self.assertEqual(self._state(), before)

    def test_apply_without_expect_refuses(self):
        with self.assertRaisesMessage(CommandError, '--apply needs --expect CHECKSUM'):
            self._run('--apply', '--as', 'fxadmin')

    def test_a_wrong_expect_refuses_and_writes_nothing(self):
        before = self._state()
        with self.assertRaisesMessage(CommandError, 'Nothing was written'):
            self._run('--apply', '--expect', '000000000000', '--as', 'fxadmin')
        self.assertEqual(self._state(), before)

    def test_a_change_after_the_dry_run_changes_the_checksum(self):
        digest = self._checksum()
        BOQItem.objects.filter(boq__project=self.open_site, item_master__code='FX-EARTH') \
            .update(boq_quantity=D('6'))
        with self.assertRaisesMessage(CommandError, 'Nothing was written'):
            self._run('--apply', '--expect', digest, '--as', 'fxadmin')
        self.assertEqual(self._qty('FX-EARTH', self.open_site), D('6'))

    def test_an_unknown_as_user_refuses(self):
        with self.assertRaisesMessage(CommandError, 'no active user'):
            self._run('--apply', '--expect', self._checksum(), '--as', 'nobody')

    def test_an_unknown_site_refuses(self):
        with self.assertRaisesMessage(CommandError, 'FX-NOPE'):
            self._run('--site', 'FX-NOPE')

    def test_a_named_site_outside_the_statuses_is_reported_and_left_alone(self):
        released = self._stale_site('FX-REL', design=DESIGN_RELEASED)
        out = self._apply('--site', 'FX-REL')
        self.assertIn('FX-REL: design status released, not open - left alone.', out)
        self.assertEqual(self._qty('FX-EARTH', released), D('4'))


class NoNotificationTests(CatchUpBase):

    def test_no_notification_is_sent(self):
        notices = Notification.objects.count()
        with mock.patch('projects.notifications.send_notification') as send, \
                mock.patch('projects.notifications._zeptomail_post') as email, \
                mock.patch('requests.post') as post, \
                mock.patch('requests.Session.request') as session:
            self._apply()
        self.assertEqual(self._qty('FX-EARTH', self.open_site), D('10'))
        for patched in (send, email, post, session):
            patched.assert_not_called()
        self.assertEqual(Notification.objects.count(), notices)
        self.assertEqual(mail.outbox, [])


class QueryTests(CatchUpBase):
    """Q-C6: per BOQ, the same for a small and a large sheet, plus one per line written."""

    def _apply_queries(self, site):
        digest = self._checksum('--site', site.project_id)
        with CaptureQueriesContext(connection) as ctx:
            self._run('--site', site.project_id, '--apply', '--expect', digest,
                      '--as', 'fxadmin')
        return len(ctx.captured_queries)

    def test_queries_do_not_grow_with_the_sheet_and_grow_by_one_per_line_written(self):
        small = self.open_site                                   # 1 stale line, 5 lines
        large = self._stale_site('FX-LARGE')                     # 1 stale line, 25 lines
        for code in ('FX-LA2', 'FX-INV2', 'FX-PANEL'):
            self._line(code, 0, large)
        for n in range(17):
            BOQItem.objects.create(boq=self._boq(large), serial_no=9500 + n, category='Misc',
                                   description=f'Ad hoc {n}', uom='Nos', boq_quantity=D('1'))
        two = self._stale_site('FX-TWO')                         # 2 stale lines, 5 lines
        BOQItem.objects.filter(boq__project=two, item_master__code='FX-RS485') \
            .update(boq_quantity=D('9'))

        small_n, large_n, two_n = (self._apply_queries(s) for s in (small, large, two))
        self.assertEqual(large_n, small_n)
        self.assertEqual(two_n, small_n + 1)
        self.assertEqual(self._qty('FX-RS485', two), D('5'))


class PieceTests(CatchUpBase):

    def test_blocked_line_ids_agree_with_formula_line_blocked(self):
        lines = {code: self._lines(code, self.open_site)[0]
                 for code in ('FX-LA1', 'FX-EARTH', 'FX-LOG')}
        BOQItem.objects.filter(pk=lines['FX-EARTH'].pk).update(ordered_quantity=D('3'))
        LeftAloneTests._order_line(self, lines['FX-LOG'])
        boq = self._boq(self.open_site)
        blocked = cmd._blocked_line_ids(boq)
        for line in boq.items.select_related('formula_override__set_by__user'):
            with self.subTest(line=line.description):
                self.assertEqual(line.pk in blocked, formula_line_blocked(sheet_line(line)))
        self.assertEqual(blocked, {lines['FX-EARTH'].pk, lines['FX-LOG'].pk})

    def test_activity_text_is_split_past_the_column(self):
        changes = [FormulaChange(code=f'OPX-{n:03d}', before=D('1234.56'),
                                 after=D('6543.21'), unit='Nos') for n in range(30)]
        summary = FormulaSummary(changed=changes)
        texts = cmd.activity_texts(summary)
        self.assertGreater(len(texts), 1)
        self.assertTrue(texts[0].startswith(cmd.ACTIVITY_PREFIX))
        for text in texts:
            self.assertLessEqual(len(text), 255)
        for text in texts[1:]:
            self.assertTrue(text.startswith(cmd.ACTIVITY_CONTINUED))
        joined = ' '.join(texts)
        for change in changes:
            self.assertIn(f'{change.code} 1234.56 → 6543.21', joined)

    def test_the_code_is_not_counted_as_human_activity(self):
        self.assertIn(cmd.ACTION_CODE, NON_ACTIVITY_CODES)

    def test_the_in_qc_status_is_in_scope(self):
        site = self._stale_site('FX-INQC', design=DESIGN_IN_QC)
        self._apply()
        self.assertEqual(self._qty('FX-EARTH', site), D('10'))
