"""
FIN-P-B1 — the EPC profit report's Finance record: EpcProfitRecord, EpcProfitHistory, the
single writer projects/epc_profit.py and its four permission helpers.

Pins: every role against the four helpers (F11, F17, F19); BD limited to the order amount
of their own sites, never clearing it (answer 11); source rules (typed/uploaded in, `pms`
decided here, `calculated` refused, direct cost never `pms`); the figure rules (blank is no
change, clearing is explicit, a new cost un-completes, the month is the 1st and not in the
future); each writer action allowed and refused; every database constraint; the confirmed
lock, undo with a note and its history; no ActivityLog or StatusTransition row and no
project field changed; a PMS change after confirmation detected; the pre-fill ignoring
the old received_date and unconfirmed receipts, in a fixed number of queries; and the
module never editing or deleting a history row.
"""
import ast
import datetime
import re
import inspect
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import AnonymousUser, User
from django.db import IntegrityError, transaction
from django.forms.models import model_to_dict
from django.test import TestCase
from django.utils import timezone

from . import epc_profit
from .epc_profit import (
    NEW_VERSION, STALE_MESSAGE, EpcProfitRefused, add_by_hand, bring_back, confirm,
    leave_out, leave_out_site, link_to_project, pms_changes_since_confirmation, pms_figures,
    prefill_for_projects, prefill_name, profit_of, record_version, round_sold_size,
    save_figures, undo_confirm,
)
from .models import (
    ActivityLog, EpcProfitHistory, EpcProfitRecord, PaymentMilestone, PaymentReceipt,
    Project, StatusTransition,
)
from .permissions import (
    user_can_confirm_epc_profit, user_can_enter_epc_order_amount, user_can_enter_epc_profit,
    user_can_view_epc_profit,
)

D = Decimal


def _profile(username, role, *, head=False, active=True, login_active=True):
    """A post_save signal creates the UserProfile; fetch and set, never create."""
    user = User.objects.create_user(username=username, password='x',
                                    first_name=username.title(), last_name='Test')
    if not login_active:
        user.is_active = False
        user.save(update_fields=['is_active'])
    profile = user.profile
    profile.role = role
    profile.is_active = active
    profile.is_finance_head = head
    profile.save()
    return profile


def _this_month():
    return timezone.localdate().replace(day=1)


def _next_month():
    first = _this_month()
    return (first + datetime.timedelta(days=32)).replace(day=1)


class EpcBase(TestCase):

    def setUp(self):
        self.fin = _profile('ep_fin', 'Finance')
        self.fin2 = _profile('ep_fin2', 'Finance')
        self.head = _profile('ep_head', 'Finance', head=True)
        self.ceo = _profile('ep_ceo', 'CEO')
        self.admin_p = _profile('ep_admin', 'Admin')
        self.sysadmin = _profile('ep_sysadmin', 'System Admin')
        self.scm = _profile('ep_scm', 'SCM')
        self.pm = _profile('ep_pm', 'PM')
        self.coord = _profile('ep_coord', 'Project Coordinator')
        self.se = _profile('ep_se', 'Site Engineer')
        self.design = _profile('ep_design', 'Design')
        self.bd = _profile('ep_bd', 'BD')
        self.bd_other = _profile('ep_bd_other', 'BD')
        self.site = self.make_site(name='Kapil Acharya', dc='3.00', value='180000.00')

    def make_site(self, *, name='Customer', dc='5.00', value='300000.00', status='Active',
                  project_type='Residential', bd='default', is_deleted=False, is_test=False):
        return Project.objects.create(
            customer_name=name, status=status, project_type=project_type,
            customer_phone='9876543210', site_address='1 Sun Road', city='Jaipur',
            state='Rajasthan', dc_capacity_kw=D(dc) if dc is not None else None,
            contract_value=D(value) if value is not None else None,
            bd=self.bd if bd == 'default' else bd, is_deleted=is_deleted, is_test=is_test)

    def receipt(self, project, day, *, status=PaymentReceipt.CONFIRMED, milestone='M1'):
        """A receipt row written directly: these tests read receipts, they do not test
        their writer. Constraint-valid for each status used."""
        ms, _ = PaymentMilestone.objects.get_or_create(project=project, milestone_name=milestone)
        kw = dict(milestone=ms, status=status, amount=D('50000'), date_received=day,
                  mode=PaymentReceipt.UPI, recorded_by=self.fin)
        if status == PaymentReceipt.CONFIRMED:
            kw.update(confirmed_by=self.fin2, confirmed_at=timezone.now())
        return PaymentReceipt.objects.create(**kw)

    def full(self, who=None, project=None, **extra):
        """Every figure set by Finance and the cost marked complete."""
        values = {'advance_month': '2026-05', 'sold_size_kw': '3', 'order_amount': '180000',
                  'direct_cost': '174664'}
        values.update(extra)
        return save_figures((who or self.fin).user, project=project or self.site,
                            values=values, complete=True)

    def history(self, rec):
        return list(EpcProfitHistory.objects.filter(record=rec).order_by('pk')
                    .values_list('action', 'field', 'old_value', 'new_value', 'source'))

    def assertRefused(self, text, fn, *args, **kwargs):
        before = (EpcProfitRecord.objects.count(), EpcProfitHistory.objects.count())
        with self.assertRaises(EpcProfitRefused) as cm:
            fn(*args, **kwargs)
        self.assertIn(text, str(cm.exception))
        self.assertEqual(before, (EpcProfitRecord.objects.count(),
                                  EpcProfitHistory.objects.count()))


# ---------------------------------------------------------------------------
# 1. Permission helpers — every role
# ---------------------------------------------------------------------------

class PermissionHelperTests(EpcBase):

    def test_every_role_against_the_four_helpers(self):
        flagged_ceo = _profile('ep_ceo_flag', 'CEO', head=True)
        rows = [
            # profile,              view,  enter, confirm, order amount on self.site
            (self.fin,              False, True,  False,   True),
            (self.head,             True,  True,  True,    True),
            (self.ceo,              True,  False, False,   False),
            (flagged_ceo,           True,  False, False,   False),
            (self.admin_p,          True,  False, False,   False),
            (self.sysadmin,         False, False, False,   False),
            (self.scm,              False, False, False,   False),
            (self.pm,               False, False, False,   False),
            (self.coord,            False, False, False,   False),
            (self.se,               False, False, False,   False),
            (self.design,           False, False, False,   False),
            (self.bd,               False, False, False,   True),
            (self.bd_other,         False, False, False,   False),
        ]
        for profile, view, enter, conf, amount in rows:
            user = profile.user
            with self.subTest(role=profile.role, user=user.username):
                self.assertEqual(user_can_view_epc_profit(user), view)
                self.assertEqual(user_can_enter_epc_profit(user), enter)
                self.assertEqual(user_can_confirm_epc_profit(user), conf)
                self.assertEqual(user_can_enter_epc_order_amount(user, self.site), amount)

    def test_inactive_users_fail_all_four(self):
        people = [
            _profile('ep_head_off', 'Finance', head=True, active=False),
            _profile('ep_head_nl', 'Finance', head=True, login_active=False),
            _profile('ep_ceo_off', 'CEO', active=False),
            _profile('ep_admin_nl', 'Admin', login_active=False),
            _profile('ep_fin_off', 'Finance', active=False),
        ]
        bd_off = _profile('ep_bd_off', 'BD', active=False)
        people.append(bd_off)
        site = self.make_site(bd=bd_off)
        for profile in people:
            user = User.objects.get(pk=profile.user_id)
            with self.subTest(user=user.username):
                self.assertFalse(user_can_view_epc_profit(user))
                self.assertFalse(user_can_enter_epc_profit(user))
                self.assertFalse(user_can_confirm_epc_profit(user))
                self.assertFalse(user_can_enter_epc_order_amount(user, site))

    def test_anonymous_fails_all_four(self):
        anon = AnonymousUser()
        self.assertFalse(user_can_view_epc_profit(anon))
        self.assertFalse(user_can_enter_epc_profit(anon))
        self.assertFalse(user_can_confirm_epc_profit(anon))
        self.assertFalse(user_can_enter_epc_order_amount(anon, self.site))

    def test_bd_has_no_order_amount_right_on_a_hand_added_customer(self):
        self.assertFalse(user_can_enter_epc_order_amount(self.bd.user, None))
        self.assertTrue(user_can_enter_epc_order_amount(self.fin.user, None))

    def test_a_bd_moved_to_another_role_loses_the_site(self):
        self.bd.role = 'PM'
        self.bd.save()
        self.assertFalse(user_can_enter_epc_order_amount(self.bd.user, self.site))


# ---------------------------------------------------------------------------
# 2. Pre-fill (read only)
# ---------------------------------------------------------------------------

class PrefillTests(EpcBase):

    def test_sold_size_rounding_rule(self):
        cases = {
            '3.00': '3.00', '3.10': '3.00', '6.10': '6.00', '6.05': '6.00', '40.00': '40.00',
            '3.11': None, '8.68': None, '19.84': None, '0.00': None, '0.10': None,
        }
        for dc, want in cases.items():
            with self.subTest(dc=dc):
                got = round_sold_size(D(dc))
                self.assertEqual(got, D(want) if want else None)
        self.assertIsNone(round_sold_size(None))

    def test_prefill_name_amount_size(self):
        pre = prefill_for_projects([self.site])[self.site.pk]
        self.assertEqual(pre.customer_name, 'Kapil Acharya')
        self.assertEqual(pre.order_amount, D('180000.00'))
        self.assertEqual(pre.sold_size_kw, D('3.00'))
        self.assertIsNone(pre.advance_month)

    def test_month_is_earliest_confirmed_m1_receipt_only(self):
        ms = PaymentMilestone.objects.create(
            project=self.site, milestone_name='M1', status='Received',
            received_date=datetime.date(2026, 8, 12))   # the old save day: never used
        self.assertIsNone(prefill_for_projects([self.site])[self.site.pk].advance_month)
        self.receipt(self.site, datetime.date(2026, 3, 9), status=PaymentReceipt.RECORDED)
        self.receipt(self.site, datetime.date(2026, 2, 9), milestone='M2')
        self.assertIsNone(prefill_for_projects([self.site])[self.site.pk].advance_month)
        self.receipt(self.site, datetime.date(2026, 6, 20))
        self.receipt(self.site, datetime.date(2026, 5, 17))
        self.assertEqual(prefill_for_projects([self.site])[self.site.pk].advance_month,
                         datetime.date(2026, 5, 1))
        self.assertEqual(ms.pk, PaymentMilestone.objects.get(
            project=self.site, milestone_name='M1').pk)

    def test_cancelled_site_gets_its_name_only(self):
        site = self.make_site(name='Gone', status='Cancelled')
        self.receipt(site, datetime.date(2026, 5, 2))
        pre = prefill_for_projects([site])[site.pk]
        self.assertEqual((pre.customer_name, pre.advance_month, pre.sold_size_kw,
                          pre.order_amount), ('Gone', None, None, None))

    def test_out_of_scope_sites_are_left_out(self):
        opex = self.make_site(project_type='OPEX')
        deleted = self.make_site(is_deleted=True)
        test = self.make_site(is_test=True)
        draft = self.make_site(status='Draft')
        out = prefill_for_projects([opex, deleted, test, draft])
        self.assertEqual(set(out), {draft.pk})

    def test_fixed_query_count(self):
        sites = [self.make_site(name=f'S{i}') for i in range(6)]
        for s in sites[:3]:
            self.receipt(s, datetime.date(2026, 4, 3))
        with self.assertNumQueries(1):
            prefill_for_projects(sites)
        with self.assertNumQueries(2):
            prefill_for_projects(Project.objects.filter(pk__in=[s.pk for s in sites]))
        with self.assertNumQueries(1):
            prefill_for_projects(sites[:1])


# ---------------------------------------------------------------------------
# 3. BD: order amount of their own sites only
# ---------------------------------------------------------------------------

class BdTests(EpcBase):

    def test_bd_first_save_creates_the_record_with_order_amount(self):
        rec = save_figures(self.bd.user, project=self.site, values={'order_amount': '185000'})
        self.assertEqual(rec.order_amount, D('185000.00'))
        self.assertEqual(rec.order_amount_source, 'typed')
        self.assertEqual(rec.order_amount_entered_by, self.bd)
        self.assertEqual(rec.order_amount_entered_role, 'BD')
        self.assertEqual(rec.customer_name, 'Kapil Acharya')
        self.assertEqual(rec.created_by, self.bd)

    def test_bd_refused_on_every_other_figure(self):
        for figure, value in (('advance_month', '2026-05'), ('sold_size_kw', '3'),
                              ('direct_cost', '1000')):
            with self.subTest(figure=figure):
                self.assertRefused('only the order amount', save_figures, self.bd.user,
                                   project=self.site, values={figure: value})
        self.assertRefused('mark the direct cost complete', save_figures, self.bd.user,
                           project=self.site, values={'order_amount': '1'}, complete=True)
        self.assertRefused('customer name', save_figures, self.bd.user, project=self.site,
                           values={'order_amount': '1'}, customer_name='X')

    def test_bd_cannot_clear_the_order_amount(self):
        rec = save_figures(self.bd.user, project=self.site, values={'order_amount': '185000'})
        self.assertRefused('Only Finance can clear', save_figures, self.bd.user, record=rec,
                           clear=['order_amount'])

    def test_bd_refused_on_another_bds_site_and_hand_added(self):
        other = self.make_site(bd=self.bd_other)
        self.assertRefused('Only Finance', save_figures, self.bd.user, project=other,
                           values={'order_amount': '1000'})
        hand = add_by_hand(self.fin.user, 'Walk-in')
        self.assertRefused('Only Finance', save_figures, self.bd.user, record=hand,
                           values={'order_amount': '1000'})

    def test_bd_and_finance_overwrite_each_other_until_confirmed(self):
        rec = save_figures(self.fin.user, project=self.site, values={'order_amount': '170000'})
        rec = save_figures(self.bd.user, project=self.site, values={'order_amount': '175000'})
        self.assertEqual((rec.order_amount, rec.order_amount_entered_by), (D('175000'), self.bd))
        rec = save_figures(self.fin2.user, record=rec, values={'order_amount': '176000'})
        self.assertEqual(rec.order_amount_entered_by, self.fin2)
        sets = [(h[2], h[3]) for h in self.history(rec) if h[1] == 'order_amount']
        self.assertEqual(sets, [('', '170000.00'), ('170000.00', '175000.00'),
                                ('175000.00', '176000.00')])
        roles = list(EpcProfitHistory.objects.filter(record=rec, field='order_amount')
                     .order_by('pk').values_list('by_role', flat=True))
        self.assertEqual(roles, ['Finance', 'BD', 'Finance'])

    def test_bd_refused_once_confirmed(self):
        rec = self.full()
        confirm(self.head.user, rec)
        self.assertRefused('confirmed', save_figures, self.bd.user, project=self.site,
                           values={'order_amount': '1000'})

    def test_bd_change_of_site_is_rechecked_under_the_lock(self):
        rec = save_figures(self.bd.user, project=self.site, values={'order_amount': '185000'})
        self.site.bd = self.bd_other
        self.site.save()
        stale = Project.objects.get(pk=self.site.pk)
        stale.bd = self.bd    # the page was drawn when ep_bd was the BD
        self.assertRefused('Only Finance', save_figures, self.bd.user, project=stale,
                           values={'order_amount': '190000'})
        self.assertEqual(EpcProfitRecord.objects.get(pk=rec.pk).order_amount, D('185000'))


# ---------------------------------------------------------------------------
# 4. Sources
# ---------------------------------------------------------------------------

class SourceTests(EpcBase):

    def test_value_equal_to_prefill_is_pms_else_caller_source(self):
        rec = save_figures(self.fin.user, project=self.site,
                           values={'order_amount': '180000', 'sold_size_kw': '3.00'})
        self.assertEqual((rec.order_amount_source, rec.sold_size_source), ('pms', 'pms'))
        rec = save_figures(self.fin.user, record=rec, values={'order_amount': '181000'})
        self.assertEqual(rec.order_amount_source, 'typed')
        rec = save_figures(self.fin.user, record=rec, values={'order_amount': '180000'},
                           source='uploaded')
        self.assertEqual(rec.order_amount_source, 'pms')
        rec = save_figures(self.fin.user, record=rec, values={'sold_size_kw': '4'},
                           source='uploaded')
        self.assertEqual(rec.sold_size_source, 'uploaded')

    def test_month_from_receipt_is_pms(self):
        self.receipt(self.site, datetime.date(2026, 5, 17))
        rec = save_figures(self.fin.user, project=self.site,
                           values={'advance_month': datetime.date(2026, 5, 30)})
        self.assertEqual((rec.advance_month, rec.advance_month_source),
                         (datetime.date(2026, 5, 1), 'pms'))

    def test_direct_cost_is_never_pms(self):
        rec = save_figures(self.fin.user, project=self.site, values={'direct_cost': '180000'})
        self.assertEqual(rec.direct_cost_source, 'typed')
        rec = save_figures(self.fin.user, record=rec, values={'direct_cost': '170000'},
                           source='uploaded')
        self.assertEqual(rec.direct_cost_source, 'uploaded')

    def test_calculated_and_pms_refused_from_callers(self):
        self.assertRefused('calculated direct cost cannot be saved yet', save_figures,
                           self.fin.user, project=self.site, values={'direct_cost': '1'},
                           source='calculated')
        self.assertRefused('typed or uploaded', save_figures, self.fin.user,
                           project=self.site, values={'order_amount': '1'}, source='pms')

    def test_cancelled_site_values_are_never_pms(self):
        site = self.make_site(status='Cancelled', value='180000', dc='3')
        rec = save_figures(self.fin.user, project=site,
                           values={'order_amount': '180000', 'sold_size_kw': '3'})
        self.assertEqual((rec.order_amount_source, rec.sold_size_source), ('typed', 'typed'))
        self.assertEqual(rec.customer_name, 'Customer')


# ---------------------------------------------------------------------------
# 5. Figure rules
# ---------------------------------------------------------------------------

class FigureRuleTests(EpcBase):

    def test_blank_is_no_change_and_clear_is_explicit(self):
        rec = self.full()
        rec = save_figures(self.fin.user, record=rec,
                           values={'order_amount': '', 'sold_size_kw': None})
        self.assertEqual((rec.order_amount, rec.sold_size_kw), (D('180000'), D('3')))
        rec = save_figures(self.fin.user, record=rec, clear=['sold_size_kw'])
        self.assertIsNone(rec.sold_size_kw)
        self.assertEqual((rec.sold_size_source, rec.sold_size_entered_by_id,
                          rec.sold_size_entered_role), ('', None, ''))
        self.assertEqual(self.history(rec)[-1][:3], ('cleared', 'sold_size_kw', '3.00'))

    def test_the_same_value_again_writes_nothing(self):
        rec = save_figures(self.fin.user, project=self.site, values={'order_amount': '181000'})
        n = EpcProfitHistory.objects.count()
        rec = save_figures(self.fin2.user, record=rec, values={'order_amount': '181000.00'})
        self.assertEqual(EpcProfitHistory.objects.count(), n)
        self.assertEqual(rec.order_amount_entered_by, self.fin)

    def test_changing_the_cost_clears_complete_unless_the_save_sets_it(self):
        rec = self.full()
        self.assertTrue(rec.direct_cost_complete)
        rec = save_figures(self.fin.user, record=rec, values={'direct_cost': '170000'})
        self.assertFalse(rec.direct_cost_complete)
        rec = save_figures(self.fin.user, record=rec, values={'direct_cost': '171000'},
                           complete=True)
        self.assertTrue(rec.direct_cost_complete)
        rec = save_figures(self.fin.user, record=rec, clear=['direct_cost'])
        self.assertFalse(rec.direct_cost_complete)

    def test_complete_needs_a_cost(self):
        rec = save_figures(self.fin.user, project=self.site, values={'order_amount': '1'})
        self.assertRefused('Enter the direct cost before marking it complete', save_figures,
                           self.fin.user, record=rec, complete=True)

    def test_month_rules(self):
        self.assertRefused('cannot be after this month', save_figures, self.fin.user,
                           project=self.site, values={'advance_month': _next_month()})
        rec = save_figures(self.fin.user, project=self.site,
                           values={'advance_month': timezone.localdate()})
        self.assertEqual(rec.advance_month, _this_month())
        self.assertRefused('like 2026-05', save_figures, self.fin.user, record=rec,
                           values={'advance_month': 'May'})

    def test_month_future_is_judged_in_ist(self):
        # 1 Jan 2027 00:30 IST is still 31 Dec 2026 in UTC; January is this month in IST.
        ist_now = datetime.datetime(2026, 12, 31, 19, 0, tzinfo=datetime.timezone.utc)
        with mock.patch('django.utils.timezone.now', return_value=ist_now):
            rec = save_figures(self.fin.user, project=self.site,
                               values={'advance_month': '2027-01'})
        self.assertEqual(rec.advance_month, datetime.date(2027, 1, 1))

    def test_number_rules(self):
        for value, text in (('0', 'more than zero'), ('-5', 'more than zero'),
                            ('1.234', 'two decimal places'), ('abc', 'must be a number'),
                            (1.5, 'at most two'), ('10000000000', 'too large')):
            with self.subTest(value=value):
                self.assertRefused(text, save_figures, self.fin.user, project=self.site,
                                   values={'order_amount': value})
        self.assertRefused('too large', save_figures, self.fin.user, project=self.site,
                           values={'sold_size_kw': '10000'})
        rec = save_figures(self.fin.user, project=self.site, values={'order_amount': '1,80,000'})
        self.assertEqual(rec.order_amount, D('180000'))

    def test_set_and_clear_together_and_unknown_figures_refused(self):
        self.assertRefused('set and cleared', save_figures, self.fin.user, project=self.site,
                           values={'order_amount': '5'}, clear=['order_amount'])
        self.assertRefused('Unknown figure', save_figures, self.fin.user, project=self.site,
                           values={'profit': '5'})

    def test_finance_renames_and_nothing_to_save_is_refused(self):
        self.assertRefused('nothing to save', save_figures, self.fin.user, project=self.site)
        rec = save_figures(self.fin.user, project=self.site, customer_name='Kapil Acharya Jr')
        self.assertEqual(rec.customer_name, 'Kapil Acharya Jr')
        self.assertEqual(self.history(rec)[-1][:4],
                         ('set', 'customer_name', 'Kapil Acharya', 'Kapil Acharya Jr'))


# ---------------------------------------------------------------------------
# 6. Writer actions
# ---------------------------------------------------------------------------

class ActionTests(EpcBase):

    def test_first_save_then_ordinary_saves_one_record(self):
        save_figures(self.fin.user, project=self.site, values={'order_amount': '1000'})
        save_figures(self.fin.user, project=self.site, values={'order_amount': '2000'})
        self.assertEqual(EpcProfitRecord.objects.filter(project=self.site).count(), 1)

    def test_first_save_refused_outside_scope(self):
        for site in (self.make_site(project_type='OPEX'), self.make_site(is_deleted=True),
                     self.make_site(is_test=True)):
            with self.subTest(site=site.project_type):
                self.assertRefused('not part of the EPC profit report', save_figures,
                                   self.fin.user, project=site, values={'order_amount': '1'})

    def test_roles_outside_finance_and_bd_refused(self):
        for p in (self.ceo, self.admin_p, self.sysadmin, self.scm, self.pm, self.coord,
                  self.se, self.design):
            with self.subTest(role=p.role):
                self.assertRefused('Only Finance', save_figures, p.user, project=self.site,
                                   values={'order_amount': '1'})

    def test_add_by_hand(self):
        rec = add_by_hand(self.fin.user, '  Walk-in Customer ', values={'order_amount': '5000'})
        self.assertIsNone(rec.project)
        self.assertEqual(rec.customer_name, 'Walk-in Customer')
        self.assertEqual(rec.order_amount_source, 'typed')
        self.assertEqual([h[0] for h in self.history(rec)], ['added_by_hand', 'set'])
        for p in (self.bd, self.ceo, self.admin_p):
            self.assertRefused('Only Finance', add_by_hand, p.user, 'X')
        self.assertRefused('Enter the customer name', add_by_hand, self.fin.user, '  ')

    def test_two_hand_added_customers_may_share_no_project(self):
        add_by_hand(self.fin.user, 'A')
        add_by_hand(self.fin.user, 'B')
        self.assertEqual(EpcProfitRecord.objects.filter(project__isnull=True).count(), 2)

    def test_confirm_needs_the_head_and_a_complete_row(self):
        rec = save_figures(self.fin.user, project=self.site,
                           values={'advance_month': '2026-05', 'order_amount': '180000'})
        self.assertRefused('Only the Finance Head', confirm, self.fin.user, rec)
        self.assertRefused('Only the Finance Head', confirm, self.ceo.user, rec)
        self.assertRefused('sold size, direct cost', confirm, self.head.user, rec)
        rec = save_figures(self.fin.user, record=rec,
                           values={'sold_size_kw': '3', 'direct_cost': '174664'})
        self.assertRefused('Mark the direct cost complete', confirm, self.head.user, rec)
        rec = save_figures(self.fin.user, record=rec, complete=True)
        rec = confirm(self.head.user, rec)
        self.assertEqual((rec.status, rec.confirmed_by), ('confirmed', self.head))
        self.assertEqual(rec.pms_order_amount_at_confirm, D('180000'))
        self.assertIsNone(rec.pms_advance_month_at_confirm)

    def test_head_confirms_rows_he_entered(self):
        rec = self.full(who=self.head)
        self.assertEqual(confirm(self.head.user, rec).status, 'confirmed')

    def test_confirm_refused_when_left_out(self):
        rec = self.full()
        leave_out(self.fin.user, rec, 'Duplicate of 036')
        self.assertRefused('left out', confirm, self.head.user, rec)

    def test_confirm_refused_when_the_site_became_test_or_another_type(self):
        rec = self.full()
        Project.objects.filter(pk=self.site.pk).update(is_test=True)  # test set-up only
        self.assertRefused('no longer a live Residential', confirm, self.head.user, rec)
        Project.objects.filter(pk=self.site.pk).update(is_test=False, project_type='CAPEX')
        self.assertRefused('no longer a live Residential', confirm, self.head.user, rec)

    def test_confirm_allowed_when_the_site_was_soft_deleted(self):
        rec = self.full()
        Project.objects.filter(pk=self.site.pk).update(is_deleted=True)  # test set-up only
        self.assertEqual(confirm(self.head.user, rec).status, 'confirmed')

    def test_existing_record_stays_editable_after_the_site_left_scope(self):
        rec = save_figures(self.fin.user, project=self.site, values={'order_amount': '1'})
        Project.objects.filter(pk=self.site.pk).update(is_deleted=True)  # test set-up only
        rec = save_figures(self.fin.user, record=rec, values={'order_amount': '2'})
        self.assertEqual(rec.order_amount, D('2'))

    def test_confirmed_row_is_locked(self):
        rec = confirm(self.head.user, self.full())
        for fn, args, kw in (
                (save_figures, (self.fin.user,), {'record': rec, 'values': {'order_amount': '9'}}),
                (save_figures, (self.head.user,), {'project': self.site, 'customer_name': 'Y'}),
                (save_figures, (self.fin.user,), {'record': rec, 'clear': ['direct_cost']}),
                (save_figures, (self.fin.user,), {'record': rec, 'complete': False}),
                (leave_out, (self.fin.user, rec, 'note'), {}),
                (confirm, (self.head.user, rec), {})):
            with self.subTest(fn=fn.__name__, kw=kw):
                self.assertRefused('confirmed', fn, *args, **kw)

    def test_undo_needs_the_head_and_a_note_and_keeps_the_confirmation_in_history(self):
        rec = confirm(self.head.user, self.full())
        self.assertRefused('Say why', undo_confirm, self.head.user, rec, '  ')
        self.assertRefused('Only the Finance Head', undo_confirm, self.fin.user, rec, 'x')
        rec = undo_confirm(self.head.user, rec, 'Amount revised by customer')
        self.assertEqual(rec.status, 'entered')
        self.assertEqual((rec.confirmed_by, rec.confirmed_at, rec.pms_order_amount_at_confirm),
                         (None, None, None))
        undo = EpcProfitHistory.objects.filter(record=rec, action='undone').get()
        self.assertIn('confirmed by Ep_Head Test (Finance)', undo.old_value)
        self.assertIn('PMS order amount 180000.00', undo.old_value)
        self.assertEqual(undo.note, 'Amount revised by customer')
        rec = save_figures(self.fin.user, record=rec, values={'order_amount': '185000'})
        self.assertEqual(rec.order_amount, D('185000'))
        self.assertRefused('not confirmed', undo_confirm, self.head.user, rec, 'again')

    def test_leave_out_and_bring_back(self):
        rec = save_figures(self.fin.user, project=self.site, values={'order_amount': '1'})
        self.assertRefused('Say why', leave_out, self.fin.user, rec, '')
        self.assertRefused('Only Finance', leave_out, self.bd.user, rec, 'x')
        self.assertRefused('Only Finance', leave_out, self.ceo.user, rec, 'x')
        rec = leave_out(self.fin.user, rec, 'Duplicate of HRP-RES-2026-036')
        self.assertRefused('already left out', leave_out, self.fin.user, rec, 'x')
        # Follow-up answer 2: figures stay editable while left out.
        rec = save_figures(self.fin.user, record=rec, values={'order_amount': '2'})
        self.assertRefused('Say why', bring_back, self.fin.user, rec, ' ')
        self.assertRefused('Only Finance', bring_back, self.bd.user, rec, 'x')
        rec = bring_back(self.fin.user, rec, 'Not a duplicate after all')
        self.assertEqual((rec.left_out, rec.left_out_note), (False, ''))
        back = EpcProfitHistory.objects.get(record=rec, action='brought_back')
        self.assertEqual((back.old_value, back.note),
                         ('Duplicate of HRP-RES-2026-036', 'Not a duplicate after all'))
        self.assertRefused('not left out', bring_back, self.fin.user, rec, 'x')

    def test_link_to_project(self):
        hand = add_by_hand(self.fin.user, 'Walk-in',
                           values={'order_amount': '5000', 'sold_size_kw': '3'})
        before = model_to_dict(EpcProfitRecord.objects.get(pk=hand.pk))
        self.assertRefused('Only Finance', link_to_project, self.bd.user, hand, self.site)
        for site in (self.make_site(project_type='OPEX'), self.make_site(is_deleted=True),
                     self.make_site(is_test=True)):
            self.assertRefused('not part of the EPC profit report', link_to_project,
                               self.fin.user, hand, site)
        save_figures(self.fin.user, project=self.site, values={'order_amount': '1'})
        self.assertRefused('already has a customer record', link_to_project, self.fin.user,
                           hand, self.site)
        target = self.make_site(name='Walk-in Site', value='5000', dc='3')
        rec = link_to_project(self.fin.user, hand, target)
        after = model_to_dict(EpcProfitRecord.objects.get(pk=hand.pk))
        self.assertEqual(after.pop('project'), target.pk)
        before.pop('project')
        for key in ('updated_at', 'updated_by'):
            before.pop(key), after.pop(key)
        self.assertEqual(before, after)   # answer 10: linking never changes a figure
        self.assertEqual(self.history(rec)[-1][:4], ('linked', '', '', target.project_id))
        self.assertRefused('already linked', link_to_project, self.fin.user, rec,
                           self.make_site())

    def test_link_refused_on_a_confirmed_record(self):
        hand = add_by_hand(self.fin.user, 'Walk-in', values={
            'advance_month': '2026-05', 'sold_size_kw': '3', 'order_amount': '5000',
            'direct_cost': '4000'}, complete=True)
        confirm(self.head.user, hand)
        self.assertRefused('confirmed', link_to_project, self.fin.user, hand, self.make_site())

    def test_losing_a_first_save_race_becomes_an_ordinary_change(self):
        winner = save_figures(self.fin.user, project=self.site, values={'order_amount': '1000'})
        manager = EpcProfitRecord.objects
        real = manager.select_for_update
        calls = []

        def first_sees_nothing():
            calls.append(1)
            # The first lookup runs before the winner's row is visible to this save.
            return manager.none() if len(calls) == 1 else real()

        with mock.patch.object(manager, 'select_for_update', side_effect=first_sees_nothing):
            rec = save_figures(self.fin2.user, project=self.site,
                               values={'order_amount': '2000'})
        self.assertEqual(rec.pk, winner.pk)
        self.assertEqual(EpcProfitRecord.objects.get().order_amount, D('2000'))


# ---------------------------------------------------------------------------
# 7. Database constraints
# ---------------------------------------------------------------------------

class ConstraintTests(EpcBase):

    def base(self, **kw):
        row = dict(customer_name='C', created_by=self.fin, updated_by=self.fin)
        row.update(kw)
        return row

    def figure(self, prefix, by=None):
        return {f'{prefix}_source': 'typed', f'{prefix}_entered_by': by or self.fin,
                f'{prefix}_entered_role': 'Finance'}

    def complete_row(self, **kw):
        row = self.base(advance_month=datetime.date(2026, 5, 1), sold_size_kw=D('3'),
                        order_amount=D('1'), direct_cost=D('1'), direct_cost_complete=True,
                        **self.figure('advance_month'), **self.figure('sold_size'),
                        **self.figure('order_amount'), **self.figure('direct_cost'))
        row.update(kw)
        return row

    def assertViolates(self, names, **row):
        """The insert fails naming one of `names`. A row breaking two checks is reported
        by either: SQLite names the first in definition order, Postgres the first by name.
        SQLite does not name a UNIQUE constraint, so `names` is empty for that one."""
        if isinstance(names, str):
            names = (names,)
        with self.assertRaises(IntegrityError) as cm, transaction.atomic():
            EpcProfitRecord.objects.create(**row)
        if names:
            self.assertTrue(any(n in str(cm.exception) for n in names), str(cm.exception))

    def test_a_valid_row_saves(self):
        EpcProfitRecord.objects.create(**self.complete_row())
        EpcProfitRecord.objects.create(**self.complete_row(
            status='confirmed', confirmed_by=self.head, confirmed_at=timezone.now()))

    def test_one_record_per_project(self):
        EpcProfitRecord.objects.create(**self.base(project=self.site))
        self.assertViolates((), **self.base(project=self.site))

    def test_each_check_constraint(self):
        now = timezone.now()
        cases = {
            'epc_profit_name_required': self.base(customer_name=''),
            ('epc_profit_status_valid', 'epc_profit_confirmed_complete'):
                self.base(status='draft'),
            'epc_profit_month_is_first': self.base(advance_month=datetime.date(2026, 5, 2),
                                                   **self.figure('advance_month')),
            'epc_profit_size_positive': self.base(sold_size_kw=D('0'), **self.figure('sold_size')),
            'epc_profit_order_amount_positive': self.base(order_amount=D('-1'),
                                                          **self.figure('order_amount')),
            'epc_profit_direct_cost_positive': self.base(direct_cost=D('0'),
                                                         **self.figure('direct_cost')),
            'epc_profit_complete_needs_cost': self.base(direct_cost_complete=True),
            'epc_profit_month_source_valid': self.base(
                advance_month=datetime.date(2026, 5, 1),
                **{**self.figure('advance_month'), 'advance_month_source': 'calculated'}),
            'epc_profit_size_source_valid': self.base(
                sold_size_kw=D('3'), **{**self.figure('sold_size'), 'sold_size_source': 'calculated'}),
            'epc_profit_order_amount_source_valid': self.base(
                order_amount=D('3'),
                **{**self.figure('order_amount'), 'order_amount_source': 'calculated'}),
            'epc_profit_direct_cost_source_valid': self.base(
                direct_cost=D('3'), **{**self.figure('direct_cost'), 'direct_cost_source': 'pms'}),
            'epc_profit_month_provenance': self.base(advance_month=datetime.date(2026, 5, 1)),
            'epc_profit_size_provenance': self.base(**self.figure('sold_size')),
            'epc_profit_order_amount_provenance': self.base(
                order_amount=D('3'), **{**self.figure('order_amount'), 'order_amount_entered_role': ''}),
            'epc_profit_direct_cost_provenance': self.base(
                direct_cost=D('3'), **{**self.figure('direct_cost'), 'direct_cost_entered_by': None}),
            'epc_profit_left_out_needs_note': self.base(left_out=True),
        }
        confirmed_cases = {
            'missing month': self.complete_row(
                status='confirmed', confirmed_by=self.head, confirmed_at=now,
                advance_month=None, advance_month_source='', advance_month_entered_by=None,
                advance_month_entered_role=''),
            'not complete': self.complete_row(status='confirmed', confirmed_by=self.head,
                                              confirmed_at=now, direct_cost_complete=False),
            'no who': self.complete_row(status='confirmed', confirmed_at=now),
            'no when': self.complete_row(status='confirmed', confirmed_by=self.head),
            'left out': self.complete_row(status='confirmed', confirmed_by=self.head,
                                          confirmed_at=now, left_out=True, left_out_note='x'),
            'entered with a stamp': self.complete_row(confirmed_by=self.head),
            'entered with a snapshot': self.complete_row(pms_order_amount_at_confirm=D('1')),
        }
        for name, row in cases.items():
            with self.subTest(constraint=name):
                self.assertViolates(name, **row)
        for label, row in confirmed_cases.items():
            with self.subTest(confirmed=label):
                self.assertViolates('epc_profit_confirmed_complete', **row)

    def test_project_hard_delete_is_protected(self):
        from django.db.models import ProtectedError
        save_figures(self.fin.user, project=self.site, values={'order_amount': '1'})
        with self.assertRaises(ProtectedError):
            self.site.delete()


# ---------------------------------------------------------------------------
# 8. Isolation: no timeline rows, no project change; PMS change detected
# ---------------------------------------------------------------------------

class IsolationTests(EpcBase):

    def test_no_timeline_row_and_no_pms_row_changed(self):
        self.receipt(self.site, datetime.date(2026, 5, 17))
        hand = add_by_hand(self.fin.user, 'Walk-in')
        target = self.make_site(name='Walk-in Site')
        # Snapshots taken after every fixture row exists, so any difference is the writer's.
        sites_before = [model_to_dict(p) for p in Project.objects.order_by('pk')]
        milestones_before = list(PaymentMilestone.objects.order_by('pk').values())
        receipts_before = list(PaymentReceipt.objects.order_by('pk').values())
        logs, transitions = ActivityLog.objects.count(), StatusTransition.objects.count()

        rec = self.full()
        rec = save_figures(self.bd.user, project=self.site, values={'order_amount': '181000'})
        rec = save_figures(self.fin.user, record=rec, values={'order_amount': '180000'},
                           complete=True)
        rec = confirm(self.head.user, rec)
        rec = undo_confirm(self.head.user, rec, 'note')
        rec = save_figures(self.fin.user, record=rec, clear=['sold_size_kw'])
        rec = leave_out(self.fin.user, rec, 'note')
        bring_back(self.fin.user, rec, 'note')
        link_to_project(self.fin.user, hand, target)

        self.assertEqual((ActivityLog.objects.count(), StatusTransition.objects.count()),
                         (logs, transitions))
        self.assertEqual([model_to_dict(p) for p in Project.objects.order_by('pk')],
                         sites_before)
        self.assertEqual(list(PaymentMilestone.objects.order_by('pk').values()),
                         milestones_before)
        self.assertEqual(list(PaymentReceipt.objects.order_by('pk').values()), receipts_before)

    def test_writer_alone_writes_no_timeline_rows(self):
        hand = add_by_hand(self.fin.user, 'Walk-in')
        site = self.make_site()
        logs, transitions = ActivityLog.objects.count(), StatusTransition.objects.count()
        rec = self.full()
        rec = confirm(self.head.user, rec)
        rec = undo_confirm(self.head.user, rec, 'note')
        rec = save_figures(self.bd.user, record=rec, values={'order_amount': '170000'})
        leave_out(self.fin.user, rec, 'note')
        bring_back(self.fin.user, rec, 'note')
        link_to_project(self.fin.user, hand, site)
        self.assertEqual((ActivityLog.objects.count(), StatusTransition.objects.count()),
                         (logs, transitions))

    def test_pms_change_after_confirmation_is_detected(self):
        self.receipt(self.site, datetime.date(2026, 5, 17))
        rec = confirm(self.head.user, self.full())
        self.assertEqual(rec.pms_advance_month_at_confirm, datetime.date(2026, 5, 1))
        self.assertEqual(pms_changes_since_confirmation(rec), [])
        Project.objects.filter(pk=self.site.pk).update(contract_value=D('190000'))  # set-up
        self.receipt(self.site, datetime.date(2026, 4, 2))
        rec.refresh_from_db()
        self.assertEqual(pms_changes_since_confirmation(rec), [
            ('order_amount', D('180000.00'), D('190000.00')),
            ('advance_month', datetime.date(2026, 5, 1), datetime.date(2026, 4, 1)),
        ])
        # The record's own figures never follow PMS (F1).
        self.assertEqual((rec.order_amount, rec.advance_month),
                         (D('180000'), datetime.date(2026, 5, 1)))

    def test_no_change_reported_for_entered_or_hand_added(self):
        rec = self.full()
        self.assertEqual(pms_changes_since_confirmation(rec), [])
        hand = add_by_hand(self.fin.user, 'W', values={
            'advance_month': '2026-05', 'sold_size_kw': '3', 'order_amount': '5000',
            'direct_cost': '4000'}, complete=True)
        hand = confirm(self.head.user, hand)
        self.assertEqual((hand.pms_order_amount_at_confirm, hand.pms_advance_month_at_confirm),
                         (None, None))
        self.assertEqual(pms_changes_since_confirmation(hand), [])

    def test_pms_figures_raw_values(self):
        self.receipt(self.site, datetime.date(2026, 5, 17))
        pms = pms_figures([self.site])[self.site.pk]
        self.assertEqual((pms.order_amount, pms.dc_capacity_kw, pms.advance_month),
                         (D('180000'), D('3'), datetime.date(2026, 5, 1)))


# ---------------------------------------------------------------------------
# 9. History is append-only, and only epc_profit.py writes these models
# ---------------------------------------------------------------------------

class WriterTripwireTests(TestCase):

    def test_epc_profit_never_edits_or_deletes_a_history_row(self):
        tree = ast.parse(inspect.getsource(epc_profit))
        # FIN-P-B2: history_for() is the screen's one read of the history (G10); a
        # .filter there reads, it cannot edit. Every other use must still be .create.
        reader = next(n for n in tree.body
                      if isinstance(n, ast.FunctionDef) and n.name == 'history_for')
        allowed = {id(node) for node in ast.walk(reader)
                   if isinstance(node, ast.Attribute) and node.attr == 'filter'}
        offenders = []
        for node in ast.walk(tree):
            if id(node) in allowed:
                continue
            # Any .delete(), .update(), .bulk_update() or .save() on something named for
            # history would edit it; the module saves only records.
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in ('delete', 'update', 'bulk_update', 'update_or_create',
                                      'get_or_create', 'bulk_create', 'raw'):
                    offenders.append(f'.{node.func.attr}() at line {node.lineno}')
            # EpcProfitHistory.objects.<x> must be .create.
            if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute)
                    and isinstance(node.value.value, ast.Name)
                    and node.value.value.id == 'EpcProfitHistory'
                    and node.value.attr == 'objects' and node.attr != 'create'):
                offenders.append(f'EpcProfitHistory.objects.{node.attr} at line {node.lineno}')
            # The reverse accessor record.history would reach existing rows.
            if isinstance(node, ast.Attribute) and node.attr == 'history':
                offenders.append(f'.history at line {node.lineno}')
        self.assertEqual(offenders, [])

    def test_no_other_product_module_names_the_models(self):
        root = Path(__file__).resolve().parent
        users = []
        for path in root.rglob('*.py'):
            if path.name.startswith('tests') or 'migrations' in path.parts:
                continue
            text = path.read_text(encoding='utf-8')
            # Building a row or reaching its manager; a mention in a comment is fine.
            if re.search(r'EpcProfit(Record|History)(\.objects|\()', text):
                users.append(path.name)
        # models.py matches through its own `class EpcProfitRecord(` lines only.
        self.assertEqual(sorted(users), ['epc_profit.py', 'models.py'])


# ---------------------------------------------------------------------------
# 10. FIN-P-B2 — what the screen added to the writer: the version check (G9), the month
#     floor (G12), leave_out_site (ruling 1), the name pre-fill (ruling 11), profit (G7,
#     ruling 10) and the readiness rule shared with the Ready to confirm tab.
# ---------------------------------------------------------------------------

class VersionCheckTests(EpcBase):

    def test_version_is_new_without_a_record_and_moves_on_every_change(self):
        self.assertEqual(record_version(None), NEW_VERSION)
        rec = save_figures(self.fin.user, project=self.site, values={'order_amount': '1000'})
        first = record_version(rec)
        self.assertTrue(first.isdigit())
        self.assertEqual(record_version(EpcProfitRecord.objects.get()), first)
        save_figures(self.fin.user, record=rec, values={'order_amount': '1000'})  # no change
        self.assertEqual(record_version(EpcProfitRecord.objects.get()), first)
        save_figures(self.fin.user, record=rec, values={'order_amount': '2000'})
        self.assertNotEqual(record_version(EpcProfitRecord.objects.get()), first)

    def test_every_writer_refuses_a_stale_version(self):
        rec = self.full()
        old = record_version(rec)
        save_figures(self.fin2.user, record=rec, values={'direct_cost': '100000'},
                     complete=True)
        rec.refresh_from_db()
        for fn, args in ((save_figures, dict(record=rec, values={'direct_cost': '1'})),
                         (confirm, dict(record=rec)),
                         (leave_out, dict(record=rec, note='n'))):
            who = self.head if fn is confirm else self.fin
            with self.subTest(fn=fn.__name__):
                self.assertRefused(STALE_MESSAGE, fn, who.user, expected_version=old, **args)
        confirm(self.head.user, rec)
        rec.refresh_from_db()
        self.assertRefused(STALE_MESSAGE, undo_confirm, self.head.user, rec, 'n',
                           expected_version=old)
        undo_confirm(self.head.user, rec, 'n', expected_version=record_version(rec))
        rec.refresh_from_db()
        leave_out(self.fin.user, rec, 'n', expected_version=record_version(rec))
        self.assertRefused(STALE_MESSAGE, bring_back, self.fin.user, rec, 'n',
                           expected_version=old)

    def test_the_right_version_passes_and_none_skips_the_check(self):
        rec = self.full()
        rec = save_figures(self.fin.user, record=rec, values={'direct_cost': '1000'},
                           complete=True, expected_version=record_version(rec))
        self.assertEqual(rec.direct_cost, D('1000'))
        rec = confirm(self.head.user, rec, expected_version=record_version(rec))
        self.assertEqual(rec.status, EpcProfitRecord.CONFIRMED)

    def test_a_first_save_drawn_before_another_first_save_is_refused(self):
        save_figures(self.fin.user, project=self.site, values={'order_amount': '1000'})
        self.assertRefused(STALE_MESSAGE, save_figures, self.fin2.user, project=self.site,
                           values={'order_amount': '2000'}, expected_version=NEW_VERSION)
        self.assertEqual(EpcProfitRecord.objects.get().order_amount, D('1000'))

    def test_losing_the_create_race_with_a_new_version_is_refused(self):
        save_figures(self.fin.user, project=self.site, values={'order_amount': '1000'})
        manager = EpcProfitRecord.objects
        real = manager.select_for_update
        calls = []

        def first_sees_nothing():
            calls.append(1)
            return manager.none() if len(calls) == 1 else real()

        with mock.patch.object(manager, 'select_for_update', side_effect=first_sees_nothing):
            self.assertRefused(STALE_MESSAGE, save_figures, self.fin2.user, project=self.site,
                               values={'order_amount': '2000'},
                               expected_version=NEW_VERSION)


class MonthFloorTests(EpcBase):

    def test_january_2020_is_the_earliest_month(self):
        self.assertRefused('before January 2020', save_figures, self.fin.user,
                           project=self.site, values={'advance_month': '2019-12'})
        rec = save_figures(self.fin.user, project=self.site,
                           values={'advance_month': '2020-01'})
        self.assertEqual(rec.advance_month, datetime.date(2020, 1, 1))


class LeaveOutSiteTests(EpcBase):

    def test_creates_the_record_left_out_with_its_note_and_history(self):
        rec = leave_out_site(self.fin.user, self.site, 'Duplicate of another order',
                             expected_version=NEW_VERSION)
        self.assertTrue(rec.left_out)
        self.assertEqual(rec.left_out_note, 'Duplicate of another order')
        self.assertIsNone(rec.order_amount)
        self.assertEqual([a for a, *_ in self.history(rec)],
                         [EpcProfitHistory.CREATED, EpcProfitHistory.LEFT_OUT])
        self.assertEqual(EpcProfitHistory.objects.get(action='left_out').note,
                         'Duplicate of another order')

    def test_refusals(self):
        self.assertRefused('Only Finance', leave_out_site, self.ceo.user, self.site, 'n')
        self.assertRefused('Say why', leave_out_site, self.fin.user, self.site, '  ')
        self.assertRefused('not part of the EPC', leave_out_site, self.fin.user,
                           self.make_site(project_type='OPEX', name='O'), 'n')
        save_figures(self.fin.user, project=self.site, values={'order_amount': '1000'})
        self.assertRefused(STALE_MESSAGE, leave_out_site, self.fin.user, self.site, 'n',
                           expected_version=NEW_VERSION)

    def test_an_existing_record_without_a_version_is_left_out(self):
        rec = save_figures(self.fin.user, project=self.site, values={'order_amount': '1000'})
        out = leave_out_site(self.fin.user, self.site, 'n')
        self.assertEqual(out.pk, rec.pk)
        self.assertTrue(out.left_out)

    def test_no_timeline_rows(self):
        leave_out_site(self.fin.user, self.site, 'n')
        self.assertEqual(ActivityLog.objects.count(), 0)
        self.assertEqual(StatusTransition.objects.count(), 0)


class NamePrefillTests(EpcBase):

    def test_a_repeated_name_is_used_once(self):
        cases = [
            ('Kapil Acharya - Kapil Acharya', 'Kapil Acharya'),
            ('abdul jabbar - Abdul  Jabbar', 'abdul jabbar'),
            ('Manoj Thakur -  manojthakur', 'Manoj Thakur'),
            # FIN-P-B3 H12: the last words repeated are dropped too; the doubled first
            # name stays for Finance to fix by hand (B3 answer 8a).
            ('Mr. Yogesh Yogesh Kumar - Yogesh Kumar', 'Mr. Yogesh Yogesh Kumar'),
            ('Deepak Jain - SHRI AHIMSA MINES', 'Deepak Jain - SHRI AHIMSA MINES'),
            ('A - A - A', 'A - A - A'),
            ('Ramesh', 'Ramesh'),
            (' - ', '-'),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(prefill_name(raw), expected)

    def test_h12_a_repeated_surname_is_dropped(self):
        """FIN-P-B3 H12: the text after " - " repeating the last whole word or words
        before it, ignoring case and spaces, is dropped; nothing else changes."""
        cases = [
            ('Saurabh Rana - Rana', 'Saurabh Rana'),
            ('Gaurav Dimri - dimri', 'Gaurav Dimri'),
            ('Phoolwati Devi -  DEVI ', 'Phoolwati Devi'),
            ('Mr.Love Love Purohit - Love Purohit', 'Mr.Love Love Purohit'),
            ('Ram Kumar Singh - kumarsingh', 'Ram Kumar Singh'),
            # Must not change:
            ('Ram Kumar - Sita', 'Ram Kumar - Sita'),
            ('Suresh Tanwar - Suresh', 'Suresh Tanwar - Suresh'),     # B3 answer 8b
            ('Ram Kumar - umar', 'Ram Kumar - umar'),                 # not a whole word
            ('Ram Kumar - Kumar Ram', 'Ram Kumar - Kumar Ram'),
            ('Rana - Saurabh Rana', 'Rana - Saurabh Rana'),           # longer than before it
            ('Deepak Jain - SHRI AHIMSA MINES', 'Deepak Jain - SHRI AHIMSA MINES'),
            ('Rana - Rana - Rana', 'Rana - Rana - Rana'),             # two dashes
            ('Saurabh Rana -Rana', 'Saurabh Rana -Rana'),             # not " - "
            ('Saurabh Rana - ', 'Saurabh Rana -'),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(prefill_name(raw), expected)

    def test_h12_is_prefill_only(self):
        site = self.make_site(name='Saurabh Rana - Rana')
        self.assertEqual(prefill_for_projects([site])[site.pk].customer_name, 'Saurabh Rana')
        rec = save_figures(self.fin.user, project=site, values={'order_amount': '1000'},
                           customer_name='Saurabh Rana - Rana')
        site.refresh_from_db()
        rec.refresh_from_db()
        # A name saved as typed stays as typed (B3 answer 8c); the project keeps its own.
        self.assertEqual(rec.customer_name, 'Saurabh Rana - Rana')
        self.assertEqual(site.customer_name, 'Saurabh Rana - Rana')

    def test_prefill_record_and_project(self):
        site = self.make_site(name='Kapil Acharya - Kapil Acharya')
        self.assertEqual(prefill_for_projects([site])[site.pk].customer_name, 'Kapil Acharya')
        rec = save_figures(self.fin.user, project=site, values={'order_amount': '1000'})
        self.assertEqual(rec.customer_name, 'Kapil Acharya')
        site.refresh_from_db()
        self.assertEqual(site.customer_name, 'Kapil Acharya - Kapil Acharya')
        # The confirmation snapshot keeps PMS's own raw figures.
        self.assertEqual(pms_figures([site])[site.pk].customer_name,
                         'Kapil Acharya - Kapil Acharya')


class ProfitTests(TestCase):

    def test_margin_has_two_places_and_warnings(self):
        p = profit_of(D('180000'), D('174664'))
        self.assertEqual((p.amount, p.margin, p.check), (D('5336'), D('2.96'), False))
        loss = profit_of(D('175000'), D('181500'))
        self.assertTrue(loss.check)
        self.assertEqual(loss.margin, D('-3.71'))
        self.assertFalse(profit_of(D('100'), D('75')).check)      # exactly 25 %: no warning
        self.assertTrue(profit_of(D('100000'), D('74999.99')).check)  # just above
        self.assertFalse(profit_of(D('100'), D('100')).check)     # zero is not a loss
        self.assertIsNone(profit_of(None, D('1')))
        self.assertIsNone(profit_of(D('1'), None))


class ReadinessTests(EpcBase):

    def test_confirm_and_the_ready_rule_agree(self):
        rec = save_figures(self.fin.user, project=self.site,
                           values={'order_amount': '1000', 'direct_cost': '900'})
        self.assertEqual(epc_profit.confirm_blockers(rec),
                         ['Enter the advance month, sold size before confirming.'])
        self.assertRefused('advance month, sold size', confirm, self.head.user, rec)
        rec = save_figures(self.fin.user, record=rec,
                           values={'advance_month': '2026-05', 'sold_size_kw': '3'})
        self.assertEqual(epc_profit.confirm_blockers(rec),
                         ['Mark the direct cost complete before confirming.'])
        rec = save_figures(self.fin.user, record=rec, complete=True)
        self.assertEqual(epc_profit.confirm_blockers(rec), [])
        self.assertEqual(epc_profit.tab_of(rec, self.site), epc_profit.TAB_READY)
