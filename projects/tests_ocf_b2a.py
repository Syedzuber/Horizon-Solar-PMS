"""OCF-B2a — the price, the payment terms and M1-M3 on the Order Confirmation form.

WHY THIS FILE EXISTS
--------------------
Confirm is the first thing on this form that changes the project's money. What is pinned
(Zuber's rulings and pre-flight answers, 30 Dec 2026):
* M2, A6. The PM side's page carries no trace of the money.   * M3. Only the site's BD confirms.
* M4. A draft touches no project money; Confirm is all or nothing.
* M5, M6, M10. Terms, rounding and reading numbers.           * M7. Locked milestones (P6).
* No milestone and no percentage may be 0, typed, worked out or already in PMS.
* M8, M9, A2, A4, Q5. Ticks and reasons, worked out by the server.
* M11, A5. Anything that changed after the check page refuses the Confirm.
* M12. What the form says after a Confirm.   * M13. No price and no reason in the feed.
* M14. No deadlock with receipts, the amounts save or activation.
* M15. The amounts view behaves, and costs, exactly as before.
* A1, A3. Money already received is shown, and stays as it was.

Run with:
    python manage.py test projects.tests_ocf_b2a --settings=solarpms.test_settings
The two-connection tests need Postgres and are skipped on SQLite:
    python manage.py test projects.tests_ocf_b2a.SimultaneousTests
"""
import re
import threading
from datetime import date
from decimal import Decimal as D
from unittest import mock, skipUnless

from django.contrib.messages import get_messages
from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from . import order_confirmation as oc, receipts, views
from . import tests_ocf_0b as ocf_0b
from .models import (
    ActivityLog, OrderConfirmation, OrderConfirmationVersion as Version, PaymentMilestone,
    PaymentReceipt, Project, ProjectFieldEditLog, StatusTransition,
)
from .tests_milestone_log import _client, _profile
from .tests_ocf_b1 import FULL, LIVE, ON_POSTGRES, Form, _people, _site as _any_site

NAMES = ('M1', 'M2', 'M3')
MONEY = {'money': '1', 'project_cost': '300000', 'terms': '20/70/10',
         'm1_amount': '', 'm2_amount': ''}
RECEIPTS_ON = override_settings(CLIENT_RECEIPTS_LIVE=True)


def _site(test, **changes):
    """A site that already holds the details the form (FULL) carries, so that Confirm writes
    money only. The details have their own tests (tests_ocf_b2b)."""
    return _any_site(test, **{'site_address': '12 Sun Road\nNear the park, 110001',
                              'state': 'Delhi', **changes})


def _now(**milestones):
    """{'M1': MilestoneNow} from {'M1': dict(status=…, amount=…, receipts=[…])}, unsaved."""
    now = {}
    for name in NAMES:
        fields = dict(milestones.get(name, {}))
        paid = [(number, status, D(1000)) for number, status
                in enumerate(fields.pop('receipts', ()))]
        now[name] = oc.MilestoneNow(name, PaymentMilestone(milestone_name=name, **fields), paid)
    return now


def _values(price='300000', terms='20/70/10', **amounts):
    raw = {'project_cost': price, 'terms': terms, **amounts}
    cleaned = oc.clean_money(raw)
    assert not cleaned.errors, cleaned.errors
    return {**dict.fromkeys(oc.MONEY_COLUMNS), **cleaned.values}


# ---------------------------------------------------------------------------
# M5, M10 — reading what was typed
# ---------------------------------------------------------------------------

class ReadingTests(SimpleTestCase):

    def test_amounts_that_are_read(self):
        for text, value in (('195000', '195000'), ('1,95,000', '195000'), ('1,000', '1000'),
                            ('12,34,567.50', '1234567.50'), (' 333333.33 ', '333333.33'),
                            ('1,11,75,000', '11175000'), ('950', '950'), ('950.5', '950.5')):
            with self.subTest(text):
                cleaned = oc.clean_money({'project_cost': text})
                self.assertEqual((cleaned.values['project_cost'], cleaned.errors), (D(value), {}))

    def test_amounts_that_are_refused(self):
        for text in ('11.75 LACS', '1,95,00', '2 lakh', '195,000', '1,95,000.555', '1.234',
                     '₹195000', '1 95 000', '1e5', '-5', '+5', '0', '0.00', '1,95,000.', ',000',
                     '0,95,000', 'NaN', '१९५०००', '10000000000', '195000/-', '1_000'):
            with self.subTest(text):
                cleaned = oc.clean_money({'project_cost': text})
                self.assertIsNone(cleaned.values['project_cost'])
                self.assertIn('project_cost', cleaned.errors)

    def test_no_milestone_may_be_typed_as_0(self):
        for zero in ('0', '0.00', '000'):
            with self.subTest(zero):
                cleaned = oc.clean_money({'m1_amount': zero, 'm2_amount': zero,
                                          'm3_amount': zero})
                self.assertEqual(cleaned.errors, dict.fromkeys(
                    ('m1_amount', 'm2_amount', 'm3_amount'), 'The amount must be more than ₹0.'))

    def test_no_percentage_may_be_0(self):
        for terms in (('0', '95', '5'), ('95', '0', '5'), ('95', '5', '0'), ('0', '0', '100'),
                      ('0.00', '95', '5'), ('0', '', '')):
            with self.subTest(terms):
                self.assertEqual(self.other(*terms).errors,
                                 {'terms': 'Each percentage must be more than 0.'})

    def other(self, *terms):
        return oc.clean_money({'terms': 'other', **dict(zip(oc.TERM_COLUMNS, terms))})

    def test_terms_must_add_up_to_100(self):
        for terms in (('20', '70', '9'), ('20', '70', '10.01'),
                      ('50', '50', '50')):
            with self.subTest(terms):
                self.assertIn('must add up to 100', self.other(*terms).errors['terms'])
        for terms in (('20', '70', '10'), ('33.33', '33.33', '33.34'),
                      ('0.01', '99.98', '0.01')):
            with self.subTest(terms):
                self.assertEqual(self.other(*terms).errors, {})

    def test_a_draft_may_leave_a_term_blank_but_not_wrong(self):
        self.assertEqual(self.other('20', '', '10').errors, {})
        for wrong in ('20%', 'a', '-20', '120', '20.555'):
            with self.subTest(wrong):
                self.assertIn('terms', self.other(wrong, '', '').errors)

    def test_a_choice_that_was_not_offered_is_refused(self):
        self.assertIn('terms', oc.clean_money({'terms': '50/40/10'}).errors)

    def test_nothing_is_chosen_beforehand(self):
        self.assertEqual(oc.terms_choice(oc.money_values(None)), '')

    def test_a_box_that_was_not_on_the_page_keeps_its_saved_figure(self):
        self.assertNotIn('m1_amount', oc.clean_money({'project_cost': '1'}).values)
        self.assertEqual(oc.clean_money(None).values, {})


# ---------------------------------------------------------------------------
# M6, M7, Q4 — working out the amounts
# ---------------------------------------------------------------------------

class PlanTests(SimpleTestCase):

    def plan(self, values=None, **milestones):
        return oc.money_plan(values or _values(), _now(**milestones))

    def kinds(self, plan):
        return [line.kind for line in plan.lines]

    def test_rounding_adds_up_exactly_with_every_quick_choice(self):
        for terms, amounts in (('20/70/10', ('66667', '233333', '33333.33')),
                               ('30/60/10', ('100000', '200000', '33333.33')),
                               ('30/65/5', ('100000', '216667', '16666.33'))):
            with self.subTest(terms):
                plan = self.plan(_values('3,33,333.33', terms))
                self.assertEqual(list(plan.amounts().values()), [D(a) for a in amounts])
                self.assertEqual(sum(plan.amounts().values()), D('333333.33'))
                self.assertEqual((plan.ready, plan.differs), (True, False))

    def test_the_bds_own_amounts_move_the_balance_and_are_said(self):
        plan = self.plan(_values(m1_amount='70000', m2_amount=''))
        self.assertEqual(plan.amounts(), {'M1': 70000, 'M2': 210000, 'M3': 20000})
        self.assertTrue(plan.differs)

    def test_a_posted_m3_is_not_used_while_m3_is_the_balance(self):
        plan = self.plan(_values(m3_amount='1'))
        self.assertEqual(plan.amounts()['M3'], 30000)

    def test_m3_must_stay_above_zero(self):
        for m1, m2 in (('100000', '200000'), ('200000', '200000')):
            with self.subTest(m1=m1, m2=m2):
                plan = self.plan(_values(m1_amount=m1, m2_amount=m2))
                self.assertFalse(plan.ready)
                self.assertIn('It must be more than ₹0', plan.problem)

    def test_an_amount_that_works_out_to_0_is_refused(self):
        values = {**_values('40'), **dict(zip(oc.TERM_COLUMNS, (D(1), D(89), D(10))))}
        plan = self.plan(values)          # 1% of ₹40 rounds to ₹0
        self.assertFalse(plan.ready)
        self.assertIn('M1 works out to ₹0.', plan.problem)
        self.assertTrue(self.plan({**values, 'm1_amount': D(1)}).ready)

    def test_a_locked_milestone_at_0_in_pms_is_refused_and_named(self):
        for name in NAMES:
            with self.subTest(name):
                plan = self.plan(**{name: dict(status='Invoiced', amount=D(0))})
                self.assertFalse(plan.ready)
                self.assertIn(f'{name} is Invoiced with an agreed amount of ₹0 in PMS.',
                              plan.problem)
        # Still open, so the form replaces it.
        self.assertEqual(self.plan(M1=dict(amount=D(0))).amounts()['M1'], 60000)

    def test_each_state_of_a_milestone(self):
        """The table of pre-flight P6, on M1."""
        locked = {
            'Invoiced': dict(status='Invoiced'),
            'Received': dict(status='Received'),
            'before receipts': dict(status='Received', received_before_receipts=True),
            'recorded': dict(receipts=['recorded']), 'queried': dict(receipts=['queried']),
            'confirmed': dict(receipts=['confirmed']),
            'amount needed': dict(receipts=['amount_needed']),
            'rejected and recorded': dict(receipts=['rejected', 'recorded']),
        }
        open_ = {'Pending': {}, 'rejected only': dict(receipts=['rejected', 'rejected'])}
        for label, fields in locked.items():
            with self.subTest(label, amount='set'):
                plan = self.plan(_values(m1_amount='1'), M1=dict(fields, amount=D(50000)))
                self.assertEqual(self.kinds(plan), ['kept', 'open', 'balance'])
                self.assertEqual(plan.amounts(), {'M1': 50000, 'M2': 210000, 'M3': 40000})
            with self.subTest(label, amount='blank'):
                plan = self.plan(M1=fields)
                self.assertEqual(self.kinds(plan), ['typed', 'open', 'balance'])
                self.assertEqual(plan.missing, {'m1_amount': 'Type the agreed amount of M1.'})
                plan = self.plan(_values(m1_amount='55000'), M1=fields)
                self.assertEqual((plan.ready, plan.amounts()['M1'], plan.amounts()['M3']),
                                 (True, 55000, 35000))
        for label, fields in open_.items():
            for amount in (None, D(50000)):
                with self.subTest(label, amount=amount):
                    plan = self.plan(M1=dict(fields, amount=amount))
                    self.assertEqual(self.kinds(plan), ['open', 'open', 'balance'])
                    self.assertEqual(plan.amounts()['M1'], 60000)

    def test_with_m3_locked_the_balance_falls_on_m2_then_m1(self):
        held = dict(status='Received', amount=D(50000))
        self.assertEqual(self.plan(M3=held).amounts(), {'M1': 60000, 'M2': 190000, 'M3': 50000})
        self.assertEqual(self.plan(M2=held, M3=held).amounts(),
                         {'M1': 200000, 'M2': 50000, 'M3': 50000})

    def test_a_locked_milestone_that_leaves_nothing_is_named(self):
        plan = self.plan(M1=dict(status='Received', amount=D(90000)))
        self.assertFalse(plan.ready)
        self.assertIn('M3 is the rest of the price', plan.problem)
        self.assertIn('In the way: M1 (Received, ₹90,000)', plan.problem)

    def test_all_three_locked_must_add_up_to_the_price(self):
        three = {name: dict(status='Received') for name in NAMES}
        self.assertEqual(set(self.plan(**three).missing), {'m1_amount', 'm2_amount', 'm3_amount'})
        typed = dict(m1_amount='60000', m2_amount='200000')
        self.assertTrue(self.plan(_values(**typed, m3_amount='40000'), **three).ready)
        for m3, words in (('30000', '₹10,000 less than'), ('45000', '₹5,000 more than')):
            with self.subTest(m3):
                plan = self.plan(_values(**typed, m3_amount=m3), **three)
                self.assertFalse(plan.ready)
                self.assertIn(words, plan.problem)
                for name in NAMES:
                    self.assertIn(f'{name} (Received, ', plan.problem)

    def test_nothing_is_guessed_while_the_price_or_terms_are_blank(self):
        plan = self.plan(_values(price='', terms=''))
        self.assertEqual(set(plan.missing), {'project_cost', 'terms'})
        self.assertEqual(set(plan.amounts().values()), {None})

    def test_money_already_received_in_words(self):
        """A1."""
        for fields, words in (
                (dict(status='Received', amount_received=D(45000)), '₹45,000 already received'),
                (dict(status='Received', received_before_receipts=True,
                      legacy_amount_received=D(45000)), '₹45,000 already received'),
                (dict(status='Received'), 'Amount received not recorded'),
                (dict(receipts=['confirmed', 'confirmed', 'recorded']),
                 '₹2,000 already received'),
                (dict(receipts=['recorded']), '₹1,000 recorded, not yet confirmed by Finance')):
            with self.subTest(words):
                self.assertEqual(_now(M1=fields)['M1'].received_text, words)


# ---------------------------------------------------------------------------
# The page and Confirm
# ---------------------------------------------------------------------------

class Money(Form):
    """The BD's three presses, and what the database holds."""

    def milestone(self, name, **fields):
        return PaymentMilestone.objects.create(project=self.site, milestone_name=name, **fields)

    def three(self, **fields):
        return [self.milestone(name, **fields) for name in NAMES]

    def change_site(self, **values):
        # A test-only write standing in for another user; no race to guard.
        Project.objects.filter(pk=self.site.pk).update(**values)
        self.site.refresh_from_db()

    def save(self, **changes):
        response = self.post(self.bd, {**FULL, **MONEY, **changes})
        self.assertEqual(response.status_code, 302)
        return self.version()

    def check(self):
        return _client(self.bd).get(self.url() + '?check=1')

    def press(self, page=None, who=None, **ticks):
        """The final press on `page` (a check page), as the browser sends it."""
        page = page if page is not None else self.check()
        return _client(who or self.bd).post(self.url(), {
            'action': 'confirm', 'fingerprint': page.context['fingerprint'], **ticks})

    def fingerprint(self):
        self.site.refresh_from_db()
        return oc.check_fingerprint(self.site, self.version(), oc.milestones_now(self.site))

    def amounts(self):
        rows = dict(PaymentMilestone.objects.filter(project=self.site)
                    .values_list('milestone_name', 'amount'))
        return [rows.get(name) for name in NAMES]

    def price(self):
        return Project.objects.values_list('contract_value', flat=True).get(pk=self.site.pk)

    def everything(self):
        """Every row Confirm could touch, so "nothing written" means all of it. The log's
        sign-in lines are left out: every request of these tests signs in afresh."""
        rows = {model.__name__: list(model.objects.order_by('pk').values()) for model in (
            Project, PaymentMilestone, PaymentReceipt, Version, ProjectFieldEditLog,
            StatusTransition)}
        rows['ActivityLog'] = list(ActivityLog.objects.exclude(action_code='user_login')
                                   .order_by('pk').values())
        return rows

    def assertConfirmed(self, response, text='Confirmed. PMS now holds'):
        self.assertRedirects(response, self.url(), fetch_redirect_response=False)
        words = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertIn(text, words[0])
        return words


@LIVE
class MoneyCase(Money, TestCase):

    def setUp(self):
        _people(self)
        self.site = _site(self)


class DraftTests(MoneyCase):

    def test_a_draft_touches_neither_project_nor_milestones(self):
        self.three(amount=D(1))
        self.change_site(contract_value=D(5))
        before = self.everything()
        version = self.save(m1_amount='70000')
        after = self.everything()
        for table in ('Project', 'PaymentMilestone', 'ProjectFieldEditLog', 'StatusTransition'):
            self.assertEqual(after[table], before[table], table)
        self.assertEqual((version.project_cost, version.m1_amount, version.m2_amount,
                          version.confirmed_at), (300000, 70000, None, None))
        self.assertEqual(ActivityLog.objects.filter(project=self.site).count(), 1)   # "started"

    def test_wrong_figures_refuse_the_save_and_stay_in_their_boxes(self):
        page = self.post(self.bd, {**FULL, **MONEY, 'project_cost': '2 lakh', 'terms': 'other',
                                   'payment_term_1_pct': '20', 'payment_term_2_pct': '70',
                                   'payment_term_3_pct': '9', 'm1_amount': '1,95,00'})
        self.assertContains(page, '3 details need correcting')
        self.assertContains(page, 'value="2 lakh"')
        self.assertContains(page, 'value="1,95,00"')
        self.assertContains(page, 'Now they add up to 99.')
        for name in ('project_cost', 'terms', 'm1_amount'):
            self.assertContains(page, f'href="#f-{name}"')
        self.assertFalse(Version.objects.exists())

    def test_an_old_page_shows_which_figures_differ(self):
        self.save()
        page = self.post(self.bd, {**FULL, **MONEY, 'project_cost': '310000',
                                   'terms': '30/60/10'}, token='1.0')
        self.assertContains(page, '2 details differ from what is saved.')
        self.assertContains(page, 'Saved now: ₹3,00,000')
        self.assertContains(page, 'Saved now: 20% / 70% / 10%')
        self.assertEqual(self.version().project_cost, 300000)

    def test_the_form_shows_the_amounts_worked_out(self):
        self.save(project_cost='3,33,333.33')
        page = self.open(self.bd)
        for text in ('₹66,667', '₹2,33,333', '₹33,333.33', 'Not confirmed yet.'):
            self.assertContains(page, text)
        self.assertNotContains(page, 'data-differs>')

    def test_check_and_confirm_saves_the_draft_first(self):
        response = self.post(self.bd, {**FULL, **MONEY, 'action': 'check'})
        self.assertRedirects(response, self.url() + '?check=1', fetch_redirect_response=False)
        self.assertEqual(self.version().project_cost, 300000)
        self.assertContains(self.check(), 'Confirm price, amounts and details')

    def test_an_incomplete_form_says_what_is_missing(self):
        self.save(project_cost='', terms='')
        page = self.check()
        self.assertContains(page, 'Draft saved, but not ready to confirm.')
        self.assertContains(page, 'Enter the contract price.')
        self.assertContains(page, 'Choose the payment terms.')
        self.assertNotContains(page, 'Confirm price, amounts and details')

    def test_the_money_received_is_beside_a_box_that_must_be_filled(self):
        """A1."""
        self.milestone('M1', status='Received', amount_received=D(45000))
        self.milestone('M2', status='Received')
        self.save()
        page = self.open(self.bd)
        self.assertContains(page, 'Received. ₹45,000 already received.')
        self.assertContains(page, 'Received. Amount received not recorded.')

    def test_a_0_is_refused_on_save_and_on_check(self):
        for action in ('', 'check'):
            for changes, name, words in (
                    ({'m1_amount': '0'}, 'm1_amount', 'The amount must be more than ₹0.'),
                    ({'m2_amount': '0'}, 'm2_amount', 'The amount must be more than ₹0.'),
                    ({'terms': 'other', 'payment_term_1_pct': '0', 'payment_term_2_pct': '95',
                      'payment_term_3_pct': '5'}, 'terms', 'Each percentage must be more than 0.')):
                with self.subTest(name, action=action):
                    page = self.post(self.bd, {**FULL, **MONEY, **changes, 'action': action})
                    self.assertContains(page, words)
                    self.assertContains(page, f'href="#f-{name}"')
                    self.assertFalse(Version.objects.exists())

    def test_the_database_refuses_wrong_terms_and_every_0(self):
        self.save()
        self.press()
        for values, rule in (
                ({'payment_term_3_pct': D(11)}, 'ocf_terms_add_up'),
                ({'payment_term_1_pct': D(0), 'payment_term_2_pct': D(90)}, 'ocf_terms_positive'),
                ({'payment_term_1_pct': D(-1), 'payment_term_2_pct': None}, 'ocf_terms_positive'),
                ({'m1_amount': D(0)}, 'ocf_amounts_positive'),
                ({'m2_amount': D(0)}, 'ocf_amounts_positive'),
                ({'m3_amount': D(0)}, 'ocf_amounts_positive'),
                ({'project_cost': D(0)}, 'ocf_price_positive'),
                ({'confirmed_m1_amount': D(0)}, 'ocf_confirmed_complete'),
                ({'confirmed_m2_amount': None}, 'ocf_confirmed_complete')):
            with self.subTest(values), self.assertRaisesMessage(IntegrityError, rule), \
                    transaction.atomic():
                # A test-only write past the form; no race to guard.
                Version.objects.update(**values)


class ConfirmTests(MoneyCase):

    def feed(self):
        return list(ActivityLog.objects.filter(project=self.site).order_by('pk')
                    .values_list('action', 'action_code'))

    def test_price_and_amounts_are_written_together(self):
        self.save(project_cost='3,33,333.33')
        self.assertConfirmed(self.press())
        self.assertEqual((self.price(), self.amounts()),
                         (D('333333.33'), [D(66667), D(233333), D('33333.33')]))
        version = self.version()
        self.assertEqual(oc.confirmed_figures(version), {
            'price': D('333333.33'), 'M1': 66667, 'M2': 233333, 'M3': D('33333.33')})
        self.assertEqual((version.confirmed_by, version.confirmed_save, version.state),
                         (self.bd, version.save_count, 'draft'))
        self.assertEqual(ProjectFieldEditLog.objects.values_list(
            'field_name', 'old_value', 'new_value', 'edited_by', 'reason').get(),
            ('contract_value', '', '333333.33', self.bd.pk, ''))
        self.assertEqual(self.feed()[1:], [
            ('Edited project fields: contract_value', 'project_fields_edited'),
            ('Set milestone amounts: M1 blank → ₹66,667, M2 blank → ₹2,33,333, '
             'M3 blank → ₹33,333.33', 'milestone_amounts_set')])

    def test_the_same_price_asks_nothing_and_logs_no_price(self):
        self.change_site(contract_value=D(300000))
        self.save()
        page = self.check()
        self.assertEqual(page.context['needs'], [])
        self.assertConfirmed(self.press(page))
        self.assertFalse(ProjectFieldEditLog.objects.exists())
        self.assertEqual(self.amounts(), [60000, 210000, 30000])

    def test_nil_in_pms_counts_as_blank_and_is_still_logged(self):
        """Q5."""
        self.change_site(contract_value=D(0))
        self.save()
        self.assertEqual(self.check().context['needs'], [])
        self.assertConfirmed(self.press())
        log = ProjectFieldEditLog.objects.get()
        self.assertEqual((log.old_value, log.new_value), ('0.00', '300000.00'))

    def test_another_price_needs_the_tick_and_the_reason(self):
        self.change_site(contract_value=D(250000))
        self.save()
        page = self.check()
        self.assertContains(page, '₹2,50,000')
        self.assertContains(page, '₹3,00,000')
        before = self.everything()
        for sent, wrong in (({}, {'ok_price', 'reason'}), ({'ok_price': '1'}, {'reason'}),
                            ({'reason': 'Extra module'}, {'ok_price'}),
                            ({'ok_price': '1', 'reason': '  '}, {'reason'}),
                            ({'ok_price': '1', 'reason': 'x' * 301}, {'reason'}),
                            ({'ok_price': '1', 'reason': '1234 5678 9012'}, {'reason'})):
            with self.subTest(sent):
                response = self.press(page, **sent)
                self.assertContains(response, 'Not confirmed.')
                self.assertEqual(response.content.count(b'data-error'), len(wrong))
                if 'ok_price' in sent:
                    self.assertContains(response, 'value="1" checked')
                self.assertEqual(self.everything(), before)
        self.assertConfirmed(self.press(page, ok_price='1', reason=' Two  more modules '))
        log = ProjectFieldEditLog.objects.get()
        self.assertEqual((log.old_value, log.new_value, log.reason),
                         ('250000.00', '300000.00', 'Two more modules'))
        self.assertEqual(self.version().price_change_reason, 'Two more modules')
        # M13: neither the price nor the reason reaches the feed.
        for action, _code in self.feed():
            for text in ('3,00,000', '300000', '2,50,000', '250000', 'Two more'):
                self.assertNotIn(text, action)

    def test_an_odd_price_per_kw_needs_a_tick(self):
        """M9 at both edges, on 10 kW."""
        self.change_site(dc_capacity_kw=D(10))
        for price, asked in (('249999', True), ('250000', False), ('1500000', False),
                             ('1500001', True)):
            with self.subTest(price):
                self.save(project_cost=price, size_kw='10')
                page = self.check()
                self.assertEqual([n['name'] for n in page.context['needs']],
                                 ['ok_rate'] if asked else [])
        before = self.everything()
        self.assertContains(self.press(page), 'Tick this to confirm.')
        self.assertEqual(self.everything(), before)
        self.assertConfirmed(self.press(page, ok_rate='1'))

    def test_the_size_is_the_forms_then_pms_then_unchecked(self):
        self.save(project_cost='1000000', size_kw='')
        self.assertContains(self.check(), 'for 5.5 kW (PMS)')
        self.save(project_cost='1000000', size_kw='5')
        self.assertContains(self.check(), 'for 5 kW (this form)')
        self.change_site(dc_capacity_kw=None)
        self.save(project_cost='1000000', size_kw='')
        page = self.check()
        self.assertEqual(page.context['needs'], [])
        self.assertContains(page, 'was not checked')

    def test_an_amount_below_the_money_received_needs_a_tick(self):
        """A2."""
        self.milestone('M1', status='Received', amount_received=D(65000))
        self.save(m1_amount='60000')
        page, before = self.check(), None
        self.assertEqual([n['name'] for n in page.context['needs']], ['ok_m1'])
        self.assertContains(page, 'less than the ₹65,000 already received')
        before = self.everything()
        self.assertContains(self.press(page), 'Tick this to confirm.')
        self.assertEqual(self.everything(), before)
        self.assertConfirmed(self.press(page, ok_m1='1'))
        self.assertEqual(self.amounts(), [60000, 210000, 30000])
        self.save(m1_amount='65000')   # equal is not below
        self.assertEqual([line.kind for line in self.check().context['needs']], [])

    def test_a_tick_that_was_not_needed_changes_nothing(self):
        self.save()
        self.assertConfirmed(self.press(ok_price='1', ok_m1='1', reason='No reason'))
        self.assertEqual(self.version().price_change_reason, '')
        self.assertEqual(ProjectFieldEditLog.objects.get().reason, '')

    def test_figures_sent_by_the_browser_are_not_used(self):
        self.save()
        self.assertConfirmed(self.press(project_cost='1', m1_amount='1', contract_value='1'))
        self.assertEqual((self.price(), self.amounts()), (300000, [60000, 210000, 30000]))

    def test_an_agreed_locked_amount_is_kept_and_not_logged(self):
        self.milestone('M1', status='Invoiced', amount=D(50000))
        self.save()
        self.assertContains(self.check(), 'Invoiced, cannot be changed')
        self.assertConfirmed(self.press())
        self.assertEqual(self.amounts(), [50000, 210000, 40000])
        self.assertNotIn('M1', self.feed()[-1][0])

    def test_a_locked_milestone_in_the_way_refuses(self):
        self.milestone('M1', status='Received', amount=D(90000))
        self.save()
        page = self.check()
        self.assertContains(page, 'In the way: M1 (Received, ₹90,000)')
        before = self.everything()
        response = self.client_post(fingerprint=self.fingerprint())
        self.assertRedirects(response, self.url() + '?check=1', fetch_redirect_response=False)
        self.assertEqual(self.everything(), before)

    def test_a_milestone_at_0_refuses_on_check_and_on_confirm(self):
        """Worked out to 0, and locked at 0 in PMS."""
        for locked in (False, True):
            with self.subTest(locked=locked):
                self.site = _site(self)
                if locked:
                    self.milestone('M1', status='Invoiced', amount=D(0))
                    self.save()
                    words = 'M1 is Invoiced with an agreed amount of ₹0 in PMS.'
                else:
                    self.save(project_cost='40', terms='other', payment_term_1_pct='1',
                              payment_term_2_pct='89', payment_term_3_pct='10')
                    words = 'M1 works out to ₹0.'
                page = self.check()
                self.assertContains(page, 'not ready to confirm')
                self.assertContains(page, words)
                self.assertNotContains(page, 'Confirm price, amounts and details')
                before = self.everything()
                response = self.client_post(fingerprint=self.fingerprint())
                self.assertRedirects(response, self.url() + '?check=1',
                                     fetch_redirect_response=False)
                self.assertEqual(self.everything(), before)

    def client_post(self, who=None, **data):
        return _client(who or self.bd).post(self.url(), {'action': 'confirm', **data})

    def test_all_three_received_and_blank(self):
        """Q4."""
        self.three(status='Received')
        self.save(m1_amount='60000', m2_amount='200000', m3_amount='30000')
        page = self.check()
        self.assertContains(page, '₹10,000 less than the contract price')
        self.save(m1_amount='60000', m2_amount='200000', m3_amount='40000')
        self.assertConfirmed(self.press())
        self.assertEqual(self.amounts(), [60000, 200000, 40000])
        # The boxes are gone now, and a later save of an address is not a money change.
        self.assertEqual(self.post(self.bd, {
            **FULL, 'money': '1', 'project_cost': '300000', 'terms': '20/70/10',
            'city': 'Agra'}).status_code, 302)
        self.assertFalse(oc.changed_since_confirmed(self.version()))

    def test_a_failure_half_way_writes_nothing(self):
        self.three(amount=D(1))
        self.change_site(contract_value=D(250000))
        self.save()
        page, before = self.check(), self.everything()
        real, calls = PaymentMilestone.objects.update_or_create, []

        def fail_on_the_second(**kwargs):
            calls.append(kwargs['milestone_name'])
            if len(calls) == 2:
                raise RuntimeError('relation "secret" broke')
            return real(**kwargs)

        with mock.patch.object(PaymentMilestone.objects, 'update_or_create', fail_on_the_second), \
                self.assertLogs('projects.order_confirmation', 'ERROR'):
            response = self.press(page, ok_price='1', reason='New roof')
        self.assertEqual(calls, ['M1', 'M2'])
        words = self.assertConfirmed(response, 'Not confirmed. PMS could not save it')
        self.assertNotIn('secret', words[0])
        self.assertEqual(self.everything(), before)

    def test_confirming_twice_writes_nothing_the_second_time(self):
        self.save()
        page = self.check()
        self.assertConfirmed(self.press(page))
        before = self.everything()
        self.assertConfirmed(self.press(page), 'Already confirmed.')
        self.assertEqual(self.everything(), before)
        self.assertContains(self.check(), 'Already confirmed. PMS holds these figures.')

    def test_a_site_without_a_saved_form(self):
        before = self.everything()
        self.assertEqual(self.client_post(fingerprint='x').status_code, 302)
        self.assertNotContains(self.check(), 'Confirm price, amounts and details')
        self.assertEqual(self.everything()['Project'], before['Project'])

    def test_a_form_that_is_no_longer_a_draft(self):
        self.save()
        mark = self.fingerprint()
        Version.objects.update(state='sent')
        before = self.everything()
        with self.assertRaises(oc.VersionFrozen):
            oc.confirm_order_confirmation(self.bd.user, self.site, mark)
        self.assertEqual(self.everything(), before)


class WhoTests(MoneyCase):

    def test_only_the_sites_bd_confirms(self):
        """M3, by hand-made posts."""
        self.save()
        mark, before = self.fingerprint(), self.everything()
        for who, status in ((self.other_bd, 404), (self.pm, 403), (self.pc, 403),
                            (self.finance, 403), (_profile('c_ceo', 'CEO'), 403),
                            (_profile('c_admin', 'Admin'), 403), (_profile('c_scm', 'SCM'), 404)):
            with self.subTest(who.role):
                response = _client(who).post(self.url(), {'action': 'confirm',
                                                          'fingerprint': mark})
                self.assertEqual(response.status_code, status)
                with self.assertRaises(oc.NotAllowed):
                    oc.confirm_order_confirmation(who.user, self.site, mark)
                self.assertEqual(self.everything(), before)

    def plain(self, page):
        """The page without what differs between any two requests."""
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        return re.sub(r'((?:csrfmiddlewaretoken" value|X-CSRFToken")(?:=|: )")\w+', r'\1', html, flags=re.I)

    def test_the_pm_sides_page_is_the_same_with_and_without_money(self):
        """M2, A6. The strongest form of "no hint": byte for byte the same page."""
        self.three()
        self.post(self.bd, {**FULL, 'roof_type': ''})
        stamp = self.version().updated_at
        without = {who.pk: self.plain(self.open(who)) for who in (self.pm, self.pc)}
        for step in ('typed', 'confirmed', 'changed'):
            if step == 'confirmed':
                self.assertConfirmed(self.press())
            else:
                self.save(roof_type='', project_cost='333333.33' if step == 'typed' else '340000')
            Version.objects.update(updated_at=stamp)
            for who in (self.pm, self.pc):
                with self.subTest(step, who=who.role):
                    html = self.plain(self.open(who))
                    self.assertEqual(html, without[who.pk])
                    self.assertIn('1 detail still missing', html)
                    for text in ('Contract price', 'Payment terms', 'data-money', '333333',
                                 '3,33,333', '66,667', '20/70/10', 'onfirmed by'):
                        self.assertNotIn(text, html)
                    self.assertEqual(self.plain(_client(who).get(self.url() + '?check=1')), html)

    def test_finance_and_the_ceo_read_the_money(self):
        self.save()
        self.press()
        for who in (self.finance, _profile('s_ceo', 'CEO'), _profile('s_admin', 'Admin'),
                    _profile('s_sys', 'System Admin')):
            with self.subTest(who.role):
                page = self.open(who)
                for text in ('₹3,00,000', '20% / 70% / 10%', '₹60,000', '₹2,10,000', '₹30,000',
                             'Confirmed by'):
                    self.assertContains(page, text)
                self.assertNotContains(page, 'name="project_cost"')
                self.assertNotContains(page, 'Check and confirm')

    def test_a_missing_price_is_not_in_the_list_of_missing_details(self):
        self.post(self.bd)
        for who in (self.bd, self.pm, self.finance):
            self.assertNotContains(self.open(who), 'still missing')


class ChangedAfterCheckTests(MoneyCase):
    """M11 and A5: anything that changed after the check page was made."""

    def refused(self, change, status=302):
        self.site = _site(self, contract_value=D(300000))
        self.rows = self.three()
        self.receipt = PaymentReceipt.objects.create(
            milestone=self.rows[1], amount=D(500), date_received=date(2026, 12, 1), mode='cash',
            status='recorded', recorded_by=self.pm)
        PaymentReceipt.objects.create(
            milestone=self.rows[0], amount=D(500), date_received=date(2026, 12, 1), mode='cash',
            status='rejected', recorded_by=self.pm, rejected_by=self.finance,
            rejected_at=timezone.now(), reject_reason='Twice')
        self.save(m2_amount='210000')
        page = self.check()
        self.assertContains(page, 'Confirm price, amounts and details')
        change()
        before = self.everything()
        response = self.press(page)
        self.assertEqual(response.status_code, status)
        self.assertEqual(self.everything(), before)
        return response

    def row(self, model, pk, **values):
        # A test-only write standing in for another user; no race to guard.
        return lambda: model.objects.filter(pk=pk()).update(**values)

    def test_the_form_or_a_figure(self):
        m1, m2 = lambda: self.rows[0].pk, lambda: self.rows[1].pk
        changes = {
            'price saved again': lambda: self.save(project_cost='310000', m2_amount='210000'),
            'address saved again': lambda: self.save(city='Agra', m2_amount='210000'),
            'contract value': lambda: self.change_site(contract_value=D(290000)),
            'an amount': self.row(PaymentMilestone, m1, amount=D(5)),
            'a status': self.row(PaymentMilestone, m1, status='Invoiced'),
            'marked before receipts': self.row(PaymentMilestone, m1,
                                               received_before_receipts=True),
            'a new receipt': lambda: PaymentReceipt.objects.create(
                milestone=self.rows[0], amount=D(1), date_received=date(2026, 12, 1),
                mode='cash', status='recorded', recorded_by=self.pm),
            'a receipt confirmed': self.row(PaymentReceipt, lambda: self.receipt.pk,
                                            status='confirmed', confirmed_by=self.finance,
                                            confirmed_at=timezone.now()),
            'a receipt rejected': self.row(PaymentReceipt, lambda: self.receipt.pk,
                                           status='rejected', rejected_by=self.finance,
                                           rejected_at=timezone.now(), reject_reason='No'),
            'a receipt amount': self.row(PaymentReceipt, lambda: self.receipt.pk, amount=D(6)),
            'another milestone': self.row(PaymentMilestone, m2, amount=D(7)),
        }
        for label, change in changes.items():
            with self.subTest(label):
                response = self.refused(change)
                self.assertRedirects(response, self.url() + '?check=1',
                                     fetch_redirect_response=False)
                words = [str(m) for m in get_messages(response.wsgi_request)]
                self.assertIn('changed after this page was made', words[-1])

    def test_a_cancelled_site(self):
        self.refused(lambda: self.change_site(status='Cancelled'), status=403)

    def test_another_bd(self):
        self.refused(lambda: self.change_site(bd=self.other_bd), status=404)

    def test_both_again_inside_the_writer(self):
        """The change lands after the page had let the press through."""
        for values in ({'status': 'Cancelled'}, {'bd': self.other_bd}, {'bd': None},
                       {'is_deleted': True}):
            with self.subTest(values):
                self.site = _site(self)
                self.save()
                stale, mark = Project.objects.get(pk=self.site.pk), self.fingerprint()
                Project.objects.filter(pk=self.site.pk).update(**values)
                before = self.everything()
                with self.assertRaises(oc.NotAllowed):
                    oc.confirm_order_confirmation(self.bd.user, stale, mark)
                self.assertEqual(self.everything(), before)

    def test_a_made_up_fingerprint(self):
        self.save()
        before = self.everything()
        for mark in ('', 'x', 'é', '0' * 64):
            response = _client(self.bd).post(self.url(), {'action': 'confirm',
                                                          'fingerprint': mark})
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.everything(), before)


class AfterConfirmTests(MoneyCase):
    """M12."""

    def setUp(self):
        super().setUp()
        self.save()
        self.press()

    def test_who_and_when_are_shown(self):
        page = self.open(self.bd)
        self.assertContains(page, 'Confirmed by ')
        for absent in ('data-changed-since', 'data-changed-elsewhere'):
            self.assertNotContains(page, absent)

    def test_only_a_change_of_money_counts_as_changed(self):
        self.save(city='Agra')
        self.assertNotContains(self.open(self.bd), 'data-changed-since')
        for change in ({'project_cost': '310000'}, {'terms': '30/60/10'},
                       {'m1_amount': '70000'}):
            with self.subTest(change):
                self.save(**change)
                self.assertContains(self.open(self.bd), 'Changed since confirmed')
                self.assertEqual((self.price(), self.amounts()),
                                 (300000, [60000, 210000, 30000]))
        page = self.check()
        self.assertConfirmed(self.press(page, ok_price='1', reason='More'))\
            if page.context['needs'] else self.assertConfirmed(self.press(page))
        self.assertNotContains(self.open(self.bd), 'data-changed-since')
        self.assertEqual(self.amounts()[0], 70000)

    def test_a_change_made_elsewhere_is_said_with_the_projects_figure(self):
        PaymentMilestone.objects.filter(milestone_name='M1').update(amount=D(65000))
        self.change_site(contract_value=D(305000))
        for who in (self.bd, self.finance):
            page = self.open(who)
            self.assertContains(page, 'M1: confirmed ₹60,000, PMS now has ₹65,000')
            self.assertContains(page, 'Contract price: confirmed ₹3,00,000, PMS now has ₹3,05,000')
            self.assertNotContains(page, 'data-changed-since')

    def test_it_is_still_said_once_that_milestone_is_locked(self):
        PaymentMilestone.objects.filter(milestone_name='M1').update(amount=D(65000),
                                                                    status='Invoiced')
        self.assertContains(self.open(self.bd), 'M1: confirmed ₹60,000, PMS now has ₹65,000')


# ---------------------------------------------------------------------------
# Receipts and Confirm
# ---------------------------------------------------------------------------

@RECEIPTS_ON
class ReceiptTests(MoneyCase):

    def pay(self, milestone, amount):
        receipt = receipts.record_receipt(self.pm.user, milestone, amount, date(2026, 12, 1),
                                          'cash').receipt
        receipts.confirm_receipt(self.finance.user, receipt)

    def result(self):
        """What an amounts save leaves behind, without keys and times."""
        rows = list(PaymentMilestone.objects.filter(project=self.site).order_by('milestone_name')
                    .values('milestone_name', 'amount', 'status', 'amount_received',
                            'received_date', 'invoice_date'))
        moves = list(StatusTransition.objects.filter(project=self.site).order_by('pk')
                     .values('subject_type', 'from_status', 'to_status', 'reason_code', 'remark'))
        lines = list(ActivityLog.objects.filter(project=self.site, entity_type='Milestone')
                     .order_by('pk').values_list('action', 'action_code'))
        return rows, moves, lines

    def test_recalculated_exactly_as_after_an_amounts_save(self):
        results = []
        for confirm in (False, True):
            self.site = _site(self, contract_value=D(300000))
            m1, m2, _m3 = self.three()
            self.pay(m1, '60000')          # reaches the agreed amount: Received
            self.pay(m2, '1000')           # does not: stays Pending
            if confirm:
                self.save(m1_amount='60000', m2_amount='210000')
                self.assertConfirmed(self.press())
            else:
                response = _client(self.bd).post(
                    reverse('set_milestone_amounts', args=[self.site.project_id]),
                    {'m1_amount': 60000, 'm2_amount': 210000, 'm3_amount': 30000},
                    content_type='application/json')
                self.assertEqual(response.json(), {'success': True})
            results.append(self.result())
        self.assertEqual(results[0], results[1])
        self.assertEqual([row['status'] for row in results[1][0]],
                         ['Received', 'Pending', 'Pending'])

    def test_a_milestone_received_before_receipts_stays_as_it_was(self):
        """A3: an amount equal to, above and below the old money."""
        for typed, ticks in (('60000', {}), ('70000', {}), ('50000', {'ok_m1': '1'})):
            with self.subTest(typed):
                self.site = _site(self)
                m1 = self.milestone(
                    'M1', status='Received', received_before_receipts=True,
                    amount_received=D(60000), received_date=date(2026, 6, 1),
                    legacy_amount_received=D(60000), legacy_received_date=date(2026, 6, 1))
                before = PaymentMilestone.objects.values().get(pk=m1.pk)
                self.save(m1_amount=typed)
                page = self.check()
                self.assertEqual([n['name'] for n in page.context['needs']], list(ticks))
                self.assertConfirmed(self.press(page, **ticks))
                self.assertEqual(PaymentMilestone.objects.values().get(pk=m1.pk),
                                 {**before, 'amount': D(typed)})
                self.assertFalse(StatusTransition.objects.filter(project=self.site).exists())

    def test_a_status_that_cannot_follow_is_named_and_the_rest_go_on(self):
        self.save()
        real = receipts.recompute_milestone_from_receipts

        def fail_on_m1(milestone, *args):
            if milestone.milestone_name == 'M1':
                raise receipts.ReceiptRefused('no')
            done.append(milestone.milestone_name)
            return real(milestone, *args)

        done = []
        with mock.patch('projects.milestone_amounts.recompute_milestone_from_receipts',
                        fail_on_m1), self.assertLogs('projects.milestone_amounts', 'ERROR'):
            words = self.assertConfirmed(self.press())
        self.assertIn('The status of M1 could not be updated', words[1])
        self.assertEqual(done, ['M2', 'M3'])
        self.assertEqual((self.price(), self.amounts()), (300000, [60000, 210000, 30000]))


# ---------------------------------------------------------------------------
# M15 — the amounts view is what it was
# ---------------------------------------------------------------------------

class AmountsViewUnchangedTests(ocf_0b.Writers, TestCase):

    #: Measured on fa00f2b, before the body moved, on SQLite: (receipts on, who, save) -> queries.
    BEFORE = {
        (False, 'bd'): (29, 20, 8, 19), (False, 'pm'): (31, 22, 10, 21),
        (True, 'bd'): (41, 20, 8, 27), (True, 'pm'): (43, 22, 10, 29),
    }

    def test_query_counts(self):
        ocf_0b._people(self)
        for (live, who), expected in self.BEFORE.items():
            self.site = ocf_0b._site(self)
            client, counts = _client(getattr(self, who)), []
            with override_settings(CLIENT_RECEIPTS_LIVE=live):
                for amounts in ({}, {}, {'m1_amount': 5},
                                {'m1_amount': 120000, 'm2_amount': 80000}):
                    with CaptureQueriesContext(connection) as queries:
                        self.save_amounts(client, **amounts)
                    counts.append(len(queries))
            print(f'\n[amounts view] receipts {"on" if live else "off"}, {who}: '
                  f'before {expected}, after {tuple(counts)}')
            self.assertEqual(tuple(counts), expected, (live, who))

    def test_a_failure_after_the_commit_still_reads_as_before(self):
        ocf_0b._people(self)
        self.site = ocf_0b._site(self)
        with mock.patch('projects.milestone_amounts.recompute_milestone_from_receipts',
                        side_effect=RuntimeError('x')) as follow, \
                self.assertLogs('projects.views', 'ERROR'):
            answer = self.save_amounts(_client(self.bd))
        self.assertEqual(answer, (200, {
            'success': False, 'error': 'The amounts could not be saved — tell Admin.'}))
        self.assertEqual(follow.call_count, 1)
        self.assertEqual(self.amounts(), [100000] * 3)


# ---------------------------------------------------------------------------
# M14 — two real connections
# ---------------------------------------------------------------------------

@skipUnless(ON_POSTGRES, 'needs two connections and row locks')
@LIVE
@RECEIPTS_ON
class SimultaneousTests(Money, TransactionTestCase):

    def setUp(self):
        _people(self)
        self.site = _site(self, contract_value=D(300000))

    def at_once(self, **jobs):
        """Run each job in its own thread, so on its own connection; {name: its result}."""
        results = {}

        def run(name, job):
            try:
                results[name] = job()
            except oc.OrderConfirmationRefused as refused:
                results[name] = type(refused).__name__
            except Exception as exc:          # surfaced by the caller's assertions
                results[name] = repr(exc)
            finally:
                connection.close()            # this thread's own connection

        threads = [threading.Thread(target=run, args=item) for item in jobs.items()]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        print(f'\n[two connections] {self._testMethodName}: {results} | price {self.price()}, '
              f'amounts {[str(a) for a in self.amounts()]}')
        return results

    def confirmer(self):
        """The press of a check page made now, called without the page."""
        site, mark = Project.objects.get(pk=self.site.pk), self.fingerprint()

        def confirm():
            oc.confirm_order_confirmation(self.bd.user, site, mark)
            return 'confirmed'
        return confirm

    def assertAddsUp(self):
        self.assertEqual(sum(self.amounts()), self.price())

    def record(self, m1):
        def job():
            receipts.record_receipt(self.pm.user, m1, '1000', date.today(), 'cash')
            return 'saved'
        return job

    def test_a_receipt_that_holds_m1_while_confirm_holds_the_site(self):
        """The ring a plain site lock would close: Confirm holds the site and needs M1; the
        receipt holds M1 and needs the site for its log rows."""
        for confirming in (False, True):
            with self.subTest(confirming_a_receipt=confirming):
                self.site = _site(self, contract_value=D(300000))
                m1 = self.three(amount=D(5000))[0]
                job, expected = self.record(m1), PaymentReceipt.RECORDED
                if confirming:
                    receipt = receipts.record_receipt(self.pm.user, m1, '1000', date.today(),
                                                      'cash').receipt
                    expected = PaymentReceipt.CONFIRMED

                    def job():
                        receipts.confirm_receipt(self.finance.user, receipt)
                        return 'saved'
                self.save()
                both, here = threading.Barrier(2), threading.local()
                real_lock, real_read = receipts._lock_milestone, oc.milestones_now

                def meet_once():
                    if not getattr(here, 'met', False):
                        here.met = True
                        both.wait(10)

                def lock_then_wait(pk):
                    row = real_lock(pk)
                    meet_once()
                    return row

                def wait_then_read(project, *, lock=False):
                    if lock:
                        meet_once()
                    return real_read(project, lock=lock)

                confirm = self.confirmer()
                with mock.patch.object(receipts, '_lock_milestone', lock_then_wait), \
                        mock.patch.object(oc, 'milestones_now', wait_then_read):
                    results = self.at_once(confirm=confirm, receipt=job)
                # The receipt came in after the check page: M11 refuses, nothing is written.
                self.assertEqual(results, {'confirm': 'CheckOutOfDate', 'receipt': 'saved'})
                self.assertEqual((self.price(), self.amounts()), (300000, [5000] * 3))
                self.assertEqual(PaymentReceipt.objects.get(milestone=m1).status, expected)

    def while_confirm_holds_its_locks(self, other):
        """Start `other` once Confirm holds the site and all three milestones. `other` then
        waits for it, so Confirm gives up waiting after a second and finishes."""
        holding, other_done = threading.Event(), threading.Event()
        real, here = oc.check_fingerprint, threading.local()

        def pause(*args):
            if getattr(here, 'confirming', False):
                holding.set()
                other_done.wait(1)
            return real(*args)

        confirm = self.confirmer()

        def run_confirm():
            here.confirming = True
            return confirm()

        def run_other():
            holding.wait(10)
            try:
                return other()
            finally:
                other_done.set()

        with mock.patch.object(oc, 'check_fingerprint', pause):
            return self.at_once(confirm=run_confirm, other=run_other)

    def test_a_receipt_recorded_while_confirm_is_writing(self):
        m1 = self.three()[0]
        self.save()
        self.assertEqual(self.while_confirm_holds_its_locks(self.record(m1)),
                         {'confirm': 'confirmed', 'other': 'saved'})
        self.assertEqual(self.amounts(), [60000, 210000, 30000])
        self.assertEqual(PaymentReceipt.objects.get().status, PaymentReceipt.RECORDED)

    def amounts_save(self, amount):
        client = _client(self.pm)
        client.raise_request_exception = False

        def job():
            response = client.post(
                reverse('set_milestone_amounts', args=[self.site.project_id]),
                {'m1_amount': amount, 'm2_amount': amount, 'm3_amount': amount},
                content_type='application/json')
            return response.status_code, response.json()['success']
        return job

    def test_an_amounts_save_that_waits_for_confirm(self):
        """Confirm changes the price, so the waiting save no longer adds up and is refused."""
        self.change_site(contract_value=None)
        self.save(project_cost='333333.33')
        self.assertEqual(self.while_confirm_holds_its_locks(self.amounts_save(100000)),
                         {'confirm': 'confirmed', 'other': (200, False)})
        self.assertAddsUp()
        self.assertEqual(self.price(), D('333333.33'))

    def test_confirm_that_waits_for_an_amounts_save(self):
        self.save()
        saving, confirm_done = threading.Event(), threading.Event()
        real, here = PaymentMilestone.objects.update_or_create, threading.local()

        def pause_then_save(**kwargs):
            if getattr(here, 'saving', False) and not saving.is_set():
                saving.set()
                confirm_done.wait(1)
            return real(**kwargs)

        confirm, save = self.confirmer(), self.amounts_save(100000)

        def run_save():
            here.saving = True
            return save()

        def run_confirm():
            saving.wait(10)
            try:
                return confirm()
            finally:
                confirm_done.set()

        with mock.patch.object(PaymentMilestone.objects, 'update_or_create', pause_then_save):
            results = self.at_once(save=run_save, confirm=run_confirm)
        self.assertEqual(results, {'save': (200, True), 'confirm': 'CheckOutOfDate'})
        self.assertEqual(self.amounts(), [100000] * 3)
        self.assertAddsUp()

    def test_confirm_and_activation(self):
        """A Draft site cannot hold a form through the screens, so it is put back to Draft
        here. Whichever goes first, neither fails and a fresh Confirm then adds up."""
        ocf_0b._profile('ocfb2a_fin', 'Finance', email=ocf_0b.RESIDENTIAL_FINANCE_ASSIGNEE_EMAIL)
        designer = _profile('ocfb2a_design', 'Design')
        for round_no in range(4):     # the overlap is a race, so it is run several times
            with self.subTest(round=round_no):
                self.site = _site(self, contract_value=D(300000))
                self.save()
                self.change_site(status='Draft')
                start, client = threading.Barrier(2), _client(self.pm)
                client.raise_request_exception = False
                confirm = self.confirmer()

                def activate():
                    start.wait(10)
                    return client.post(
                        reverse('project_activate', args=[self.site.project_id]),
                        {'assigned_design_id': designer.pk}).status_code

                def run_confirm():
                    start.wait(10)
                    return confirm()

                results = self.at_once(activation=activate, confirm=run_confirm)
                self.assertEqual(results['activation'], 302)
                self.assertIn(results['confirm'], ('NotAllowed', 'CheckOutOfDate'))
                self.site.refresh_from_db()
                self.assertEqual((self.site.status, self.amounts()), ('Active', [None] * 3))
                self.assertEqual(self.confirmer()(), 'confirmed')
                self.assertEqual(self.amounts(), [60000, 210000, 30000])
                self.assertAddsUp()

    def test_confirm_that_waits_for_an_activation(self):
        """Activation first, for certain: it holds the plain site lock and is creating the
        milestones when Confirm asks for the site."""
        ocf_0b._profile('ocfb2a_fin2', 'Finance', email=ocf_0b.RESIDENTIAL_FINANCE_ASSIGNEE_EMAIL)
        designer = _profile('ocfb2a_design2', 'Design')
        self.save()
        self.change_site(status='Draft')
        client = _client(self.pm)
        client.raise_request_exception = False
        activating, confirm_done = threading.Event(), threading.Event()
        real, confirm = views.attach_residential_template, self.confirmer()

        def pause_then_attach(project):
            activating.set()
            confirm_done.wait(1)
            return real(project)

        def activate():
            return client.post(reverse('project_activate', args=[self.site.project_id]),
                               {'assigned_design_id': designer.pk}).status_code

        def run_confirm():
            activating.wait(10)
            try:
                return confirm()
            finally:
                confirm_done.set()

        with mock.patch.object(views, 'attach_residential_template', pause_then_attach):
            results = self.at_once(activation=activate, confirm=run_confirm)
        self.assertEqual(results, {'activation': 302, 'confirm': 'CheckOutOfDate'})
        self.assertEqual(self.amounts(), [None] * 3)
        self.assertEqual(self.confirmer()(), 'confirmed')
        self.assertAddsUp()

    def test_two_presses_at_once_write_once(self):
        self.save()
        confirm = self.confirmer()
        self.assertEqual(self.while_confirm_holds_its_locks(confirm),
                         {'confirm': 'confirmed', 'other': 'confirmed'})
        self.assertEqual(ActivityLog.objects.filter(
            action_code='milestone_amounts_set').count(), 1)
        self.assertEqual(OrderConfirmation.objects.count(), 1)
