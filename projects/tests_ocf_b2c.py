"""OCF-B2c (31 Dec 2026) — the two older amount screens refuse ₹0 and keep the total.

The screens: the three-amount save (set_milestone_amounts: the card's pencil, the Done-gate
pop-up and the new "Change all three amounts" panel) and the PM side's one-milestone edit
(update_milestone on the project page).

Rulings: C1 no ₹0; C2 the exact total once all three are set; C3/Q1 the panel, for the site's
PM, its active Coordinators and its own active BD; C4 other fields still save; C5 a refusal
saves nothing; C6/A5 the site's lock, then the milestones by name; C7/Q2 no figures for the PM
side; Q4 paise; Q5 a contract value of 0 counts as none; A1/A2 the hidden copies; A3/A4 what
the panel shows; A6 who is refused.

Receipts are switched ON throughout, as on production (A7).

The two-connection tests need Postgres and are skipped on SQLite:
    python manage.py test projects.tests_ocf_b2c.SimultaneousTests
"""
import json
import re
import threading
from datetime import date
from decimal import Decimal as D
from unittest import mock, skipUnless

from django.contrib.messages import get_messages
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from . import order_confirmation as oc, receipts, tests_ocf_b2a as b2a, views
from .models import (
    ActivityLog, PaymentMilestone, PaymentReceipt, Project, ProjectPhase, StatusTransition, Task,
)
from .tests_contract_value import ContractValueBase, _client, _profile
from .tests_ocf_b1 import LIVE, ON_POSTGRES, _people

RECEIPTS_ON = override_settings(CLIENT_RECEIPTS_LIVE=True)
NAMES = ('M1', 'M2', 'M3')
PANEL, BUTTON = 'id="allAmountsPanel"', 'Change all three amounts</button>'
ZERO = '{} not updated. The amount must be more than ₹0.'
ONE_TOTAL = ("{} not updated. M1, M2 and M3 would no longer add up to the contract price. To "
             "move money between milestones, use 'Change all three amounts'.")
ONE_OLD = ('{} not updated. Its amount was changed in PMS after you opened the page. Check the '
           'amount and try again.')
THREE_TOTAL = 'The three amounts do not add up to the contract price. No change was made.'
THREE_OLD = ('The amounts were changed in PMS after you opened this page. Nothing was saved. '
             'Reload the page and try again.')
NOT_THE_BD = "Only this site's BD can set the amounts. No change was made."


class Screens:
    """Both screens, called as the browser calls them."""

    def three(self, who, m1=None, m2=None, m3=None, shown=None):
        """(status, JSON or None). `shown`: the panel's three hidden copies."""
        body = {'m1_amount': m1, 'm2_amount': m2, 'm3_amount': m3}
        if shown is not None:
            body.update(zip(('m1_shown', 'm2_shown', 'm3_shown'), shown))
        response = _client(who).post(
            reverse('set_milestone_amounts', args=[self.project.project_id]),
            json.dumps(body), content_type='application/json')
        is_json = response.get('Content-Type') == 'application/json'
        return response.status_code, response.json() if is_json else None

    def one(self, who, name, amount, **fields):
        """The messages after the one-milestone edit. shown=…: its hidden copy."""
        data = {'action': 'update_milestone', 'amount': amount, 'due_date': '2027-02-01',
                'milestone_pk': self.project.milestones.get(milestone_name=name).pk,
                'milestone_description': 'New note'}
        if 'shown' in fields:
            data['initial-amount'] = fields['shown']
        response = _client(who).post(
            reverse('project_overview', args=[self.project.project_id]), data)
        self.assertEqual(response.status_code, 302)
        return [str(m) for m in get_messages(response.wsgi_request)]


@RECEIPTS_ON
class Base(Screens, ContractValueBase):
    """An Active Residential site: contract ₹3,00,000, M1-M3 at ₹1,00,000 each, one person per
    role. self.bd is the site's BD, self.pc its Coordinator."""

    def setUp(self):
        super().setUp()
        self.change_site(bd=self.bd)

    def change_site(self, **values):
        # A test-only write standing in for another user; no race to guard.
        Project.objects.filter(pk=self.project.pk).update(**values)
        self.project.refresh_from_db()

    def stored(self):
        return [self.project.milestones.get(milestone_name=n).amount for n in NAMES]

    def everything(self):
        """All that either screen could write, but not the sign-in lines of the tests."""
        return [list(model.objects.order_by('pk').values()) for model in (
            Project, PaymentMilestone, StatusTransition)] + [
            list(ActivityLog.objects.exclude(action_code='user_login').order_by('pk').values())]

    def lines(self):
        return list(ActivityLog.objects.filter(
            project=self.project, action_code='milestone_amounts_set')
            .order_by('pk').values_list('action', flat=True))

    def assertNothingWritten(self, act, answer):
        before = self.everything()
        self.assertEqual(act(), answer)
        self.assertEqual(self.everything(), before)

    def error(self, text):
        return 200, {'success': False, 'error': text}

    def html(self, who):
        response = _client(who).get(reverse('project_overview', args=[self.project.project_id]))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def panel(self, who):
        """The panel's markup for `who`, or '' when it is not drawn."""
        html = self.html(who)
        self.assertEqual(PANEL in html, BUTTON in html)
        return html[html.index('id="allAmounts"'):html.index('Save all</button>')] \
            if PANEL in html else ''


# ---------------------------------------------------------------------------
# C1 — no ₹0
# ---------------------------------------------------------------------------

class ZeroTests(Base):

    def test_zero_is_refused_on_both_screens_for_each_milestone(self):
        for place, name in enumerate(NAMES):
            for zero in ('0', '0.00', '-0'):
                with self.subTest(name=name, zero=zero):
                    # The other two hold the whole price, so only the 0 can be what is refused.
                    amounts = ['150000'] * 3
                    amounts[place] = zero
                    self.assertNothingWritten(lambda: self.three(self.bd, *amounts),
                                              self.error(ZERO.format(name)))
                    self.assertNothingWritten(lambda: self.one(self.pm, name, zero),
                                              [ZERO.format(name)])

    def test_zero_is_refused_by_the_pencil_and_with_no_contract_value(self):
        self.change_site(contract_value=None)
        self.assertNothingWritten(lambda: self.three(self.bd, m2='0'),
                                  self.error(ZERO.format('M2')))
        self.assertNothingWritten(lambda: self.one(self.pc, 'M2', '0'), [ZERO.format('M2')])

    def test_the_page_no_longer_offers_zero(self):
        """Q3: the pop-up's sentence, its three errors, and the pencil's error."""
        html = self.html(self.bd).lower()
        for old in ('enter 0', '0 is valid', 'not applicable)'):
            self.assertNotIn(old, html)
        self.assertGreaterEqual(html.count('each amount must be more than ₹0.'), 5)


# ---------------------------------------------------------------------------
# C2, C4, C5, Q4, Q5 — the total
# ---------------------------------------------------------------------------

class TotalTests(Base):

    def test_one_edit_that_breaks_the_total_saves_nothing(self):
        for who in (self.pm, self.pc):
            with self.subTest(who.role):
                self.assertNothingWritten(lambda: self.one(who, 'M2', '120000'),
                                          [ONE_TOTAL.format('M2')])

    def test_one_edit_that_completes_a_right_total_is_saved_and_logged(self):
        for before in (None, D(90000), D(0)):
            with self.subTest(before=before):
                self.set_amounts(D(100000), D(100000), before)
                ActivityLog.objects.all().delete()
                self.assertEqual(self.one(self.pm, 'M3', '100000'), ['M3 updated.'])
                self.assertEqual(self.stored(), [100000] * 3)
                old = {None: 'blank', D(90000): '₹90,000', D(0): '₹0'}[before]
                self.assertEqual(self.lines(), [f'M3: amount {old} → ₹1,00,000'])

    def test_no_check_while_an_amount_is_blank_or_there_is_no_contract_value(self):
        self.set_amounts(D(100000), None, None)
        self.assertEqual(self.one(self.pm, 'M2', '999999'), ['M2 updated.'])
        self.assertEqual(self.stored(), [100000, 999999, None])
        for value in (None, D(0)):      # Q5: a contract value of 0 counts as none
            with self.subTest(contract_value=value):
                self.change_site(contract_value=value)
                self.set_amounts(D(1), D(2), D(3))
                self.assertEqual(self.one(self.pm, 'M1', '777'), ['M1 updated.'])
                self.assertEqual(self.three(self.bd, '5', '6', '7'), (200, {'success': True}))
                self.assertEqual(self.stored(), [5, 6, 7])

    def test_other_fields_save_on_a_site_with_a_wrong_total_or_a_zero(self):
        for amounts in ((D(100000), D(100000), D(5)), (D(0), D(100000), D(100000))):
            for sent, shown in ((str(amounts[0]), {}), (str(amounts[0]), {'shown': str(amounts[0])}),
                                ('', {}), ('', {'shown': str(amounts[0])})):
                with self.subTest(amounts=amounts, sent=sent, shown=shown):
                    self.set_amounts(*amounts)
                    PaymentMilestone.objects.filter(project=self.project).update(
                        milestone_description='Old', due_date=None)
                    self.assertEqual(self.one(self.pm, 'M1', sent, **shown), ['M1 updated.'])
                    m1 = self.project.milestones.get(milestone_name='M1')
                    self.assertEqual((m1.milestone_description, m1.due_date),
                                     ('New note', date(2027, 2, 1)))
                    self.assertEqual(self.stored(), list(amounts))
                    self.assertEqual(self.lines(), [])

    def test_paise_are_compared_exactly(self):
        self.change_site(contract_value=D('300000.50'))
        self.assertNothingWritten(lambda: self.one(self.pm, 'M1', '100000.49'),
                                  [ONE_TOTAL.format('M1')])
        self.assertEqual(self.one(self.pm, 'M1', '100000.50'), ['M1 updated.'])
        self.assertEqual(self.three(self.pm, '100000.25', '100000.25', '100000'),
                         (200, {'success': True}))

    def test_paise_in_the_message_only_when_there_are_any(self):
        self.assertNothingWritten(
            lambda: self.three(self.bd, '100000.50', '100000', '100000'),
            self.error('Milestone amounts must sum to ₹300,000 (contract value). Current '
                       'total: ₹300,000.50. Difference: ₹0.50.'))
        self.assertNothingWritten(
            lambda: self.three(self.bd, '110000', '100000', '100000'),
            self.error('Milestone amounts must sum to ₹300,000 (contract value). Current '
                       'total: ₹310,000. Difference: ₹10,000.'))

    def test_the_pm_side_sees_no_figure(self):
        """C7, Q2. The one-milestone edit's text is pinned above; it has none either."""
        for who in (self.pm, self.pc):
            with self.subTest(who.role):
                self.assertNothingWritten(
                    lambda: self.three(who, '110000', '100000', '100000'),
                    self.error(THREE_TOTAL))

    def test_a_bd_who_only_manages_the_site_sees_no_figure(self):
        other = _profile('b2c_bd_pm', 'BD')
        self.change_site(assigned_pm=other)
        self.assertNothingWritten(lambda: self.three(other, '110000', '100000', '100000'),
                                  self.error(THREE_TOTAL))

    def test_the_figures_follow_the_order_confirmation_helper(self):
        """One change to that helper covers this message too."""
        with mock.patch('projects.views.user_can_see_order_confirmation_money',
                        lambda user, project: True):
            self.assertIn('₹300,000', self.three(self.pm, '1', '2', '3')[1]['error'])

    def test_the_status_of_the_site_changes_nothing(self):
        for status in ('Draft', 'On Hold', 'Cancelled', 'Commissioned'):
            with self.subTest(status):
                self.change_site(status=status)
                self.set_amounts(D(100000), D(100000), D(90000))
                self.assertNothingWritten(lambda: self.one(self.pm, 'M3', '0'),
                                          [ZERO.format('M3')])
                self.assertNothingWritten(lambda: self.one(self.pm, 'M3', '95000'),
                                          [ONE_TOTAL.format('M3')])
                self.assertEqual(self.one(self.pm, 'M3', '100000'), ['M3 updated.'])
                self.assertEqual(self.three(self.bd, '120000', '80000', '100000'),
                                 (200, {'success': True}))


# ---------------------------------------------------------------------------
# A1, A2 — the hidden copies
# ---------------------------------------------------------------------------

class OldPageTests(Base):

    def test_an_amount_left_alone_keeps_what_pms_has_now(self):
        """The page showed 1,00,000; the BD has since moved 20,000 from M2 to M1."""
        self.set_amounts(D(120000), D(80000), D(100000))
        self.assertEqual(self.one(self.pm, 'M1', '100000', shown='100000.00'), ['M1 updated.'])
        self.assertEqual(self.stored(), [120000, 80000, 100000])
        self.assertEqual(self.project.milestones.get(milestone_name='M1')
                         .milestone_description, 'New note')
        self.assertEqual(self.lines(), [])

    def test_a_third_figure_refuses_the_whole_save(self):
        for stored in ((D(120000), D(80000), D(100000)), (D(120000), None, None)):
            with self.subTest(stored=stored):
                self.set_amounts(*stored)
                self.assertNothingWritten(
                    lambda: self.one(self.pm, 'M1', '110000', shown='100000.00'),
                    [ONE_OLD.format('M1')])

    def test_a_blank_that_was_filled_meanwhile_is_a_third_figure(self):
        self.set_amounts(D(120000), None, None)
        self.assertNothingWritten(lambda: self.one(self.pm, 'M1', '110000', shown=''),
                                  [ONE_OLD.format('M1')])

    def test_typing_what_pms_already_holds_is_no_change(self):
        self.set_amounts(D(120000), D(80000), D(100000))
        self.assertEqual(self.one(self.pm, 'M1', '120000', shown='100000.00'), ['M1 updated.'])
        self.assertEqual(self.lines(), [])

    def test_without_a_copy_or_with_an_unreadable_one_it_works_as_before(self):
        self.set_amounts(D(90000), D(100000), D(100000))
        self.assertEqual(self.one(self.pm, 'M1', '100000'), ['M1 updated.'])
        self.set_amounts(D(90000), D(100000), D(100000))
        self.assertEqual(self.one(self.pm, 'M1', '100000', shown='x'), ['M1 updated.'])
        self.assertEqual(self.stored(), [100000] * 3)

    def test_the_form_carries_the_copy(self):
        self.set_amounts(D(100000), D(0), None)
        copies = re.findall(r'name="initial-amount" value="([^"]*)"', self.html(self.pm))
        self.assertEqual(copies, ['100000.00', '0.00', ''])

    def test_an_old_panel_cannot_undo_newer_amounts(self):
        """The old three add up as well, so the total alone would let them through."""
        self.set_amounts(D(60000), D(210000), D(30000))
        old = ['100000.00'] * 3
        for who in (self.pm, self.pc, self.bd):
            with self.subTest(who.role):
                self.assertNothingWritten(lambda: self.three(who, *old, shown=old),
                                          self.error(THREE_OLD))

    def test_one_stale_amount_of_the_three_is_enough(self):
        self.set_amounts(D(100000), D(100000), None)
        self.assertNothingWritten(
            lambda: self.three(self.pm, '150000', '50000', '100000',
                               shown=['100000.00', '90000.00', '']), self.error(THREE_OLD))
        self.assertEqual(self.three(self.pm, '150000', '50000', '100000',
                                    shown=['100000.00', '100000.00', '']),
                         (200, {'success': True}))
        self.assertEqual(self.lines(), ['Set milestone amounts: M1 ₹1,00,000 → ₹1,50,000, '
                                        'M2 ₹1,00,000 → ₹50,000, M3 blank → ₹1,00,000'])


    def test_typing_what_pms_holds_now_is_no_change_on_an_old_panel(self):
        self.set_amounts(D(60000), D(210000), D(30000))
        new = ['60000', '210000', '30000']
        self.assertEqual(self.three(self.pm, *new, shown=['100000.00'] * 3),
                         (200, {'success': True}))
        self.assertEqual((self.stored(), self.lines()), ([60000, 210000, 30000], []))

    def test_every_editor_carries_the_copy(self):
        self.set_amounts(D(100000), D(0), None)
        html = self.html(self.bd)
        self.assertEqual(re.findall(r'id="bdAmtInput\d+"[^>]*data-shown="([^"]*)"', html),
                         ['100000.00', '0.00', ''])
        self.assertEqual(html.count("_shown'] = inputEl.dataset.shown;"), 1)
        for name in ('m1', 'm2', 'm3'):
            self.assertIn(f"{name}_shown: milestoneGateEl.dataset.{name} || ''", html)


@LIVE
@RECEIPTS_ON
class AfterAConfirmTests(b2a.MoneyCase):
    """Point 4: the BD's order-task pop-up and pencil on a page made before a Confirm, as a
    phone's Back button shows it. Confirm writes 60,000 / 2,10,000 / 30,000."""

    CONFIRMED = [60000, 210000, 30000]

    def setUp(self):
        super().setUp()
        self.change_site(contract_value=D(300000))
        phase = ProjectPhase.objects.create(project=self.site, phase_name='Sales', phase_order=1)
        self.task = Task.objects.create(
            phase=phase, task_order=1, task_name='OCR, Documentation & Verification',
            assigned_role=Task.BD, assigned_to=self.bd)

    def confirm(self):
        self.save()
        self.assertConfirmed(self.press())
        self.assertEqual(self.amounts(), self.CONFIRMED)

    def save_amounts(self, **body):
        response = _client(self.bd).post(
            reverse('set_milestone_amounts', args=[self.site.project_id]), json.dumps(body),
            content_type='application/json')
        return response.json()

    def popup(self, amounts, shown):
        """What the pop-up does: the amounts first, and Done only if they were accepted."""
        answer = self.save_amounts(**{f'm{n}_amount': a for n, a in enumerate(amounts, 1)},
                                   **{f'm{n}_shown': s for n, s in enumerate(shown, 1)})
        if answer['success']:
            _client(self.bd).post(reverse('task_status_update',
                                          args=[self.site.project_id, self.task.pk]),
                                  {'status': Task.DONE})
        self.task.refresh_from_db()
        return answer

    def amount_lines(self):
        return ActivityLog.objects.filter(project=self.site,
                                          action_code='milestone_amounts_set').count()

    def test_an_old_pop_up_with_old_amounts_that_add_up_is_refused(self):
        self.three(amount=D(100000))
        self.confirm()
        old, before = ['100000.00'] * 3, self.everything()
        self.assertEqual(self.popup(old, old), {'success': False, 'error': THREE_OLD})
        self.assertEqual(self.everything(), before)
        self.assertEqual(self.task.status, Task.NOT_STARTED)

    def test_a_pop_up_opened_while_blank_with_the_confirmed_amounts_is_accepted(self):
        self.three()
        self.confirm()
        self.assertEqual(self.amount_lines(), 1)
        self.assertEqual(self.popup(['60000', '210000', '30000'], ['', '', '']),
                         {'success': True})
        self.assertEqual(self.amounts(), self.CONFIRMED)
        self.assertEqual(self.amount_lines(), 1)
        self.assertEqual(self.task.status, Task.DONE)

    def test_a_pop_up_opened_while_blank_with_other_amounts_is_refused(self):
        self.three()
        self.confirm()
        self.assertEqual(self.popup(['100000'] * 3, ['', '', '']),
                         {'success': False, 'error': THREE_OLD})
        self.assertEqual((self.amounts(), self.task.status), (self.CONFIRMED, Task.NOT_STARTED))

    def test_an_old_pencil(self):
        self.three(amount=D(100000))
        self.confirm()
        before = self.everything()
        for typed in ('100000', '110000'):
            with self.subTest(typed):
                self.assertEqual(self.save_amounts(m1_amount=typed, m2_amount=None,
                                                   m3_amount=None, m1_shown='100000.00'),
                                 {'success': False, 'error': THREE_OLD})
                self.assertEqual(self.everything(), before)
        self.assertEqual(self.save_amounts(m1_amount='60000', m1_shown='100000.00'),
                         {'success': True})
        self.assertEqual((self.amounts(), self.amount_lines()), (self.CONFIRMED, 1))

    def test_no_copy_sent_works_as_before(self):
        self.three(amount=D(100000))
        self.confirm()
        self.assertEqual(self.save_amounts(m1_amount=100000, m2_amount=100000, m3_amount=100000),
                         {'success': True})
        self.assertEqual(self.amounts(), [100000] * 3)


# ---------------------------------------------------------------------------
# Q1, A6 — who
# ---------------------------------------------------------------------------

class WhoTests(Base):

    MOVE = ('120000', '80000', '100000')

    def test_the_pm_the_coordinator_and_the_sites_bd(self):
        for who in (self.pm, self.pc, self.bd):
            with self.subTest(who.role):
                self.set_amounts(D(100000), D(100000), D(100000))
                self.assertTrue(self.panel(who))
                self.assertEqual(self.three(who, *self.MOVE, shown=['100000.00'] * 3),
                                 (200, {'success': True}))
                self.assertEqual(self.stored(), [120000, 80000, 100000])

    def test_nobody_else_sees_the_button_or_can_save(self):
        other_bd = _profile('b2c_other_bd', 'BD')
        for who in (self.finance, self.ceo, self.admin, self.sysadmin, self.scm, self.se,
                    self.designer):
            with self.subTest(who.role):
                self.assertEqual(self.panel(who), '')
                self.assertNothingWritten(lambda: self.three(who, *self.MOVE), (403, None))
        self.assertEqual(self.panel(other_bd), '')
        self.assertNothingWritten(lambda: self.three(other_bd, *self.MOVE),
                                  (403, {'success': False, 'error': NOT_THE_BD}))

    def test_a_pm_or_coordinator_of_another_site(self):
        for role in ('PM', 'Project Coordinator'):
            with self.subTest(role):
                who = _profile(f'b2c_{role[:2]}', role)
                elsewhere = Project.objects.create(
                    customer_name='Elsewhere', status='Active', project_type='Residential',
                    customer_phone='9876543210', site_address='2 Sun Road', city='Lucknow',
                    state='Uttar Pradesh', dc_capacity_kw=D(5), assigned_pm=who)
                elsewhere.coordinators.add(who)
                self.assertNothingWritten(lambda: self.three(who, *self.MOVE), (404, None))
                before = self.everything()
                response = _client(who).post(
                    reverse('project_overview', args=[self.project.project_id]),
                    {'action': 'update_milestone', 'amount': '5',
                     'milestone_pk': self.ms['M1'].pk})
                self.assertEqual(response.status_code, 404)
                self.assertEqual(self.everything(), before)

    def test_another_bd_cannot_use_the_one_milestone_edit(self):
        other_bd, before = _profile('b2c_other_bd', 'BD'), self.everything()
        _client(other_bd).post(reverse('project_overview', args=[self.project.project_id]),
                               {'action': 'update_milestone', 'amount': '5',
                                'milestone_pk': self.ms['M1'].pk})
        self.assertEqual(self.everything(), before)

    def test_an_inactive_coordinator_of_this_site(self):
        self.pc.is_active = False
        self.pc.save(update_fields=['is_active'])
        self.assertEqual(self.panel(self.pc), '')
        self.assertNothingWritten(lambda: self.three(self.pc, *self.MOVE), (404, None))

    def test_a_coordinator_moved_to_another_role(self):
        """The server refuses the role, so the button is not drawn either."""
        self.pc.role = 'Site Engineer'
        self.pc.save(update_fields=['role'])
        self.assertEqual(self.panel(self.pc), '')
        self.assertNothingWritten(lambda: self.three(self.pc, *self.MOVE), (403, None))

    def test_someone_replaced_after_the_first_check(self):
        """Asked again on the locked site: the answer is the one a stranger gets."""
        def replaced_before_the_lock(who, change):
            real = Project.objects.select_for_update

            def lock(*args, **kwargs):
                change()
                return real(*args, **kwargs)
            return mock.patch.object(Project.objects, 'select_for_update', lock)

        def new_pm():
            Project.objects.filter(pk=self.project.pk).update(assigned_pm=None)

        def no_seat():
            self.project.coordinators.clear()

        for who, change in ((self.pm, new_pm), (self.pc, no_seat)):
            with self.subTest(who.role), replaced_before_the_lock(who, change):
                self.assertEqual(self.three(who, *self.MOVE), (404, None))
                self.assertEqual(self.stored(), [100000] * 3)
        self.change_site(assigned_pm=self.pm)
        with replaced_before_the_lock(self.pm, new_pm):
            response = _client(self.pm).post(
                reverse('project_overview', args=[self.project.project_id]),
                {'action': 'update_milestone', 'amount': '5', 'milestone_description': 'x',
                 'milestone_pk': self.ms['M1'].pk})
        self.assertEqual((response.status_code, self.stored()), (404, [100000] * 3))


# ---------------------------------------------------------------------------
# A3, A4 — what the panel shows
# ---------------------------------------------------------------------------

class PanelTests(Base):

    WARNING = 'Changing this can change its status.'

    def receipt(self, name, confirm):
        made = receipts.record_receipt(self.pm.user, self.ms[name], '30000', date.today(),
                                       'cash').receipt
        if confirm:
            receipts.confirm_receipt(self.finance.user, made)

    def test_status_money_received_and_the_warning(self):
        self.receipt('M1', confirm=True)
        self.receipt('M2', confirm=False)
        for who in (self.pm, self.pc, self.bd):
            with self.subTest(who.role):
                text = self.panel(who)
                self.assertIn('Pending · ₹30,000 received', text)    # M1: confirmed money
                self.assertEqual(text.count(' received'), 1)         # M2's still waits
                self.assertEqual(text.count(self.WARNING), 2)        # M1 and M2, not M3

    def test_an_invoiced_or_received_milestone_carries_the_warning(self):
        PaymentMilestone.objects.filter(pk=self.ms['M2'].pk).update(status='Invoiced')
        PaymentMilestone.objects.filter(pk=self.ms['M1'].pk).update(
            status='Received', received_before_receipts=True, legacy_amount_received=D(95000))
        text = self.panel(self.pm)
        self.assertIn('Received · ₹95,000 received', text)
        self.assertIn('Invoiced', text)
        self.assertEqual(text.count(self.WARNING), 2)

    def test_the_contract_value_is_not_in_the_page_that_adds_up_the_totals(self):
        """A4: the browser adds up the three amounts; the server sends it no total."""
        self.change_site(contract_value=D(987654))
        for who in (self.pm, self.pc, self.bd):
            with self.subTest(who.role):
                self.assertRegex(self.panel(who), r'Total before: <span[^>]*></span>')
                html = self.html(who)
                for hidden in ('987654', '987,654', '9,87,654'):
                    self.assertNotIn(hidden, html)

    def test_a_missing_milestone_row_reads_as_a_blank(self):
        self.ms['M3'].delete()
        self.assertIn('data-name="m3"\n                         data-shown="" value=""',
                      self.panel(self.pm).replace('\r\n', '\n'))
        self.assertEqual(self.three(self.pm, '100000', '100000', '100000',
                                    shown=['100000.00', '100000.00', '']),
                         (200, {'success': True}))

    def test_not_drawn_without_milestones_or_on_another_site_type(self):
        PaymentMilestone.objects.filter(project=self.project).delete()
        self.assertEqual(self.panel(self.pm), '')
        self.change_site(project_type='CAPEX')
        self.assertEqual(self.panel(self.pm), '')

    def test_a_change_of_all_three_moves_a_status_as_before(self):
        """C8: the recompute from receipts still follows the save."""
        self.receipt('M1', confirm=True)
        self.assertEqual(self.three(self.pm, '30000', '170000', '100000'),
                         (200, {'success': True}))
        self.assertEqual(self.project.milestones.get(milestone_name='M1').status, 'Received')


# ---------------------------------------------------------------------------
# C6, A5 — two real connections
# ---------------------------------------------------------------------------

@skipUnless(ON_POSTGRES, 'needs two connections and row locks')
@LIVE
@RECEIPTS_ON
class SimultaneousTests(b2a.Money, TransactionTestCase):
    """A site of ₹3,00,000. Whoever goes second waits, then judges the figures the first one
    saved: no deadlock, no server error, and the total is right at the end."""

    at_once = b2a.SimultaneousTests.at_once
    confirmer = b2a.SimultaneousTests.confirmer
    assertAddsUp = b2a.SimultaneousTests.assertAddsUp

    def setUp(self):
        _people(self)
        self.site = b2a._site(self, contract_value=D(300000))

    def edit(self, name, amount):
        client = _client(self.pm)
        client.raise_request_exception = False
        pk = PaymentMilestone.objects.get(project=self.site, milestone_name=name).pk

        def job():
            response = client.post(
                reverse('project_overview', args=[self.site.project_id]),
                {'action': 'update_milestone', 'milestone_pk': pk, 'amount': str(amount),
                 'milestone_description': 'Edited', 'due_date': ''})
            return response.status_code, [str(m) for m in get_messages(response.wsgi_request)]
        return job

    def amounts_save(self, *amounts):
        client = _client(self.pm)
        client.raise_request_exception = False

        def job():
            response = client.post(
                reverse('set_milestone_amounts', args=[self.site.project_id]),
                dict(zip(('m1_amount', 'm2_amount', 'm3_amount'), amounts)),
                content_type='application/json')
            return response.status_code, response.json().get('error', 'saved')
        return job

    def while_the_first_holds_the_locks(self, first, second):
        """Start `second` once `first` holds the site and its milestones. `second` then waits,
        so `first` gives up waiting for it after a second and finishes."""
        holding, second_done, here = threading.Event(), threading.Event(), threading.local()
        real_view, real_confirm = views.lock_milestones, oc.milestones_now

        def pause():
            if getattr(here, 'first', False) and not holding.is_set():
                holding.set()
                here.waited = not second_done.wait(1)
                self.second_had_to_wait = here.waited

        def lock(project):
            rows = real_view(project)
            pause()
            return rows

        def confirm_lock(project, *, lock=False):
            now = real_confirm(project, lock=lock)
            if lock:
                pause()
            return now

        def run_first():
            here.first = True
            return first()

        def run_second():
            holding.wait(10)
            try:
                return second()
            finally:
                second_done.set()

        with mock.patch.object(views, 'lock_milestones', lock), \
                mock.patch.object(oc, 'milestones_now', confirm_lock):
            results = self.at_once(first=run_first, second=run_second)
        self.assertTrue(self.second_had_to_wait)
        return results

    def test_one_edit_against_a_three_amount_save(self):
        """M3 is blank at the start: judged on that, the second would pass unchecked."""
        self.milestone('M1', amount=D(100000))
        self.milestone('M2', amount=D(100000))
        self.milestone('M3')
        results = self.while_the_first_holds_the_locks(
            self.amounts_save(100000, 100000, 100000), self.edit('M1', 90000))
        self.assertEqual(results, {'first': (200, 'saved'),
                                   'second': (302, [ONE_TOTAL.format('M1')])})
        self.assertEqual(self.amounts(), [100000] * 3)

    def test_a_three_amount_save_against_one_edit(self):
        self.milestone('M1', amount=D(100000))
        self.milestone('M2', amount=D(100000))
        self.milestone('M3')
        results = self.while_the_first_holds_the_locks(
            self.edit('M3', 100000), self.amounts_save(90000, 100000))
        self.assertEqual(results, {'first': (302, ['M3 updated.']),
                                   'second': (200, THREE_TOTAL)})
        self.assertAddsUp()

    def test_one_edit_against_a_confirm(self):
        self.three(amount=None)
        self.save()
        results = self.while_the_first_holds_the_locks(self.confirmer(), self.edit('M1', 90000))
        self.assertEqual(results, {'first': 'confirmed',
                                   'second': (302, [ONE_TOTAL.format('M1')])})
        self.assertEqual(self.amounts(), [60000, 210000, 30000])

    def test_a_confirm_against_one_edit(self):
        self.three(amount=None)
        self.save()
        results = self.while_the_first_holds_the_locks(self.edit('M1', 90000), self.confirmer())
        self.assertEqual(results, {'first': (302, ['M1 updated.']),
                                   'second': 'CheckOutOfDate'})
        self.assertEqual(self.amounts(), [90000, None, None])

    def against_a_receipt(self, save, receipt_job):
        """The receipt holds M1 and has still to write its log rows, which need the site, at
        the moment `save` holds the site and is about to lock M1."""
        both, here = threading.Barrier(2), threading.local()
        real_receipt, real_lock = receipts._lock_milestone, views.lock_milestones

        def meet_once():
            if not getattr(here, 'met', False):
                here.met = True
                both.wait(10)

        def lock_then_wait(pk):
            row = real_receipt(pk)
            meet_once()
            return row

        def wait_then_lock(project):
            meet_once()
            return real_lock(project)

        with mock.patch.object(receipts, '_lock_milestone', lock_then_wait), \
                mock.patch.object(views, 'lock_milestones', wait_then_lock):
            return self.at_once(save=save, receipt=receipt_job)

    def test_both_screens_against_a_receipt(self):
        for screen in ('edit', 'three'):
            for confirming in (False, True):
                with self.subTest(screen=screen, confirming=confirming):
                    self.site = b2a._site(self, contract_value=D(300000))
                    m1 = self.milestone('M1', amount=D(90000))
                    self.milestone('M2', amount=D(100000))
                    self.milestone('M3', amount=D(100000))
                    if confirming:
                        made = receipts.record_receipt(self.pm.user, m1, '1000', date.today(),
                                                       'cash').receipt

                        def job():
                            receipts.confirm_receipt(self.finance.user, made)
                            return 'saved'
                    else:
                        def job():
                            receipts.record_receipt(self.pm.user, m1, '1000', date.today(),
                                                    'cash')
                            return 'saved'
                    save, answer = ((self.edit('M1', 100000), (302, ['M1 updated.']))
                                    if screen == 'edit' else
                                    (self.amounts_save(100000, 100000, 100000), (200, 'saved')))
                    self.assertEqual(self.against_a_receipt(save, job),
                                     {'save': answer, 'receipt': 'saved'})
                    self.assertEqual(self.amounts(), [100000] * 3)
                    self.assertAddsUp()
                    self.assertEqual(
                        PaymentReceipt.objects.get(milestone=m1).status,
                        PaymentReceipt.CONFIRMED if confirming else PaymentReceipt.RECORDED)
                    m1.refresh_from_db()
                    self.assertEqual(m1.amount_received, D(1000) if confirming else None)
