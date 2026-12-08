"""
DW-14D — draft, submit and publish BOQ formulas: the editor goes live.

Covered (T7): every cell of L3 by button and by forged post, plus PM, SCM, Finance, Admin,
superuser, deputy, inactive and logged out, refusals writing nothing; no versions = DW-14C's
try-only page with every write refused; the full path draft -> submit -> return -> edit ->
submit -> publish (live rule, version, activity, notifications, no BOQ line touched); a BOQ
saved after the publish follows it, one not saved keeps its figure, an override stays; L5's
three stale checks and the lower typed count; L2 in the service and the database; L6; the
races of P6; switch off and on; go back to v1 (rule row and export checksum); a new formula
as R26 and discarded; the locked three; "busy" and "would stop a BOQ" as messages with the
draft kept; a failing send; no site figure to someone who can't open the site; escaping;
Addition A (the Head's discard needs a reason and tells the drafter), Addition C (typed
values kept, the key retry); a deleted profile that returned a published version; filters,
the waiting count and pinned query counts.

RUNNER: manage.py test projects.tests_dw14d_formula_drafts --settings=solarpms.test_settings
"""
import re
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.db import IntegrityError, OperationalError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape

import requests

from . import formula_page as fp
from . import formula_versions as fv
from . import notify as notify_module
from .models import (
    ActivityLog, BOQFormulaRule, BOQFormulaVersion, BOQItem, BOQLineOverride, Notification,
    NotificationLog, SystemSettings, FORMULA_VERSION_DRAFT, FORMULA_VERSION_PUBLISHED,
    FORMULA_VERSION_RETURNED, FORMULA_VERSION_SUBMITTED,
)
from .tests_boq_formula_apply import _profile
from .tests_dw14c_formulas_page import ADD, LIST, PageBase, _body, detail

D = Decimal
R20 = 'OPX-194'          # Fasteners: (all inverters + all DCDBs + all ACDBs) x 4 + 4
NEW_ITEM = 'OPX-144'     # an item with no formula (Add a formula)


def change_url(version):
    return reverse('design_formula_change', kwargs={'pk': version.pk})


def start_url(code):
    return reverse('design_formula_start', kwargs={'code': code})


class DraftBase(PageBase):
    """DW-14C's page fixture with the starting versions made (the editor live), the
    Head's named deputy and a soft-deactivated designer."""

    def setUp(self):
        super().setUp()
        self.start()
        self.v1_fingerprint = fv.live_fingerprint()
        self.v1_checksum = fv.export_rules().checksum
        self.deputy = _profile('fxdep', 'PM')
        self.head.design_head_deputy = self.deputy
        self.head.save()
        self.gone = _profile('fxgone', 'Design')
        self.gone.is_active = False
        self.gone.save()
        for p in (self.designer, self.other, self.qc, self.head, self.deputy):
            p.user.email = f'{p.user.username}@example.com'
            p.user.save(update_fields=['email'])

    # -- the service, as the page calls it -------------------------------------------

    def r20(self, **changes):
        entry = self.rule_entry(R20)
        entry.update({k: D(v) for k, v in changes.items()})
        return entry

    def drafted(self, who=None, **changes):
        return fv.save_change((who or self.designer).user, target=self.opx[R20],
                              definition=self.r20(**(changes or {'constant': '0'})),
                              reason='No spare 4')

    def submitted(self, who=None, **changes):
        v = self.drafted(who, **changes)
        return fv.submit_change((who or self.designer).user, v, reason='No spare 4')

    def returned(self):
        v = self.submitted()
        return fv.return_change(self.head.user, v, note='Keep the 4 for 60 kW')

    # -- the page ----------------------------------------------------------------------

    def effect_then(self, who, url, data, do, typed_ok=False, **extra):
        """"See the effect", then Submit or Publish with what it showed (L4)."""
        self.as_(who)
        shown = self.client.post(url, {**data, 'do': 'effect'})
        self.assertEqual(shown.status_code, 200)
        ctx = shown.context
        send = {**data, 'do': do, 'seen': ctx['seen'], **extra}
        if do == 'publish':
            send.update(fingerprint=ctx['fingerprint'], typed_count=str(ctx['typed_count']))
            if typed_ok:
                send['typed_ok'] = '1'
        return self.client.post(url, send)

    def review_values(self, who, version):
        self.as_(who)
        response = self.client.get(change_url(version))
        self.assertEqual(response.status_code, 200)
        c = response.context
        return {'do': 'publish', 'fingerprint': c['fingerprint'], 'updated': c['updated'],
                'typed_count': str(c['typed_count'])}

    def publish_review(self, who, version, typed_ok=False, **over):
        data = self.review_values(who, version)
        if typed_ok:
            data['typed_ok'] = '1'
        data.update(over)
        return self.client.post(change_url(version), data)

    def written(self):
        """Everything a refusal must leave alone. Taken after logging in (a login writes
        its own activity row)."""
        return (fv.live_fingerprint(), BOQFormulaRule.objects.count(),
                list(BOQFormulaVersion.objects.order_by('pk').values_list(
                    'pk', 'status', 'reason', 'return_note', 'definition', 'updated_at')),
                ActivityLog.objects.exclude(action_code='user_login').count(),
                Notification.objects.count(),
                list(BOQItem.objects.order_by('pk').values_list('pk', 'boq_quantity')))

    def messages_of(self, response):
        return [str(m) for m in response.context['messages']] if response.context else []


# ═════════════════════════════════════════════════════════════════════════════
# L1: no versions, the page is DW-14C's
# ═════════════════════════════════════════════════════════════════════════════

class NoVersionsTests(PageBase):

    def test_try_only_and_every_write_refused(self):
        self.r20_sites()
        for who in (self.designer, self.head):
            self.as_(who)
            response = self.client.get(detail(R20))
            self.assertContains(response, fp.TEST_LINE)
            self.assertNotContains(response, 'data-fx="save"')
            self.assertNotContains(response, 'data-fx="filters"')
            effect = self.client.post(detail(R20), self.form_data(R20, constant='0',
                                                                  do='effect'))
            self.assertNotContains(effect, 'data-fx="submit"')
            self.assertNotContains(effect, 'data-fx="publish"')
            before = self.tables()
            for do in ('save', 'submit', 'publish'):
                response = self.client.post(detail(R20), self.form_data(
                    R20, constant='0', do=do, reason='x', seen='x'))
                self.assertEqual(response.context['action_error'], fv.NOT_LIVE, (who, do))
                response = self.client.post(ADD, self.form_data(
                    rows=[('g:all inverters', '1')], item=NEW_ITEM, do=do, reason='x'))
                self.assertEqual(response.context['action_error'], fv.NOT_LIVE, (who, do))
            for kind in ('off', 'on', 'back'):
                response = self.client.post(start_url(R20), {'kind': kind, 'number': '1'},
                                            follow=True)
                self.assertContains(response, fv.NOT_LIVE)
            self.assertEqual(self.tables(), before, who)

    def test_no_waiting_badge_and_no_change(self):
        self.as_(self.head)
        self.assertNotContains(self.client.get(reverse('dashboard_design')),
                               'data-fx="formulas-waiting"')
        with self.assertRaises(fv.FormulaRefused) as caught:
            fv.save_change(self.head.user, target=self.opx[R20],
                           definition=self.rule_entry(R20))
        self.assertEqual(caught.exception.message, fv.NOT_LIVE)


# ═════════════════════════════════════════════════════════════════════════════
# L3: who may do what, by button and by forged post
# ═════════════════════════════════════════════════════════════════════════════

ACTIONS = (fv.EDIT, fv.SUBMIT, fv.TAKE_BACK, fv.DISCARD, fv.RETURN, fv.PUBLISH)
BUTTON = {fv.EDIT: 'data-fx="edit"', fv.SUBMIT: 'data-fx="submit"',
          fv.TAKE_BACK: 'data-fx="take-back"', fv.DISCARD: 'data-fx="discard"',
          fv.RETURN: 'data-fx="return"', fv.PUBLISH: 'data-fx="publish"'}


class PermissionTests(DraftBase):

    def people(self):
        return {'designer': self.designer, 'other': self.other, 'qc': self.qc,
                'deputy': self.deputy, 'head': self.head}

    def expected(self):
        """L3, cell by cell: (state, who drafted) -> {person: allowed actions}."""
        nothing = {name: set() for name in self.people()}
        return {
            ('draft', 'designer'): {**nothing, 'designer': {fv.EDIT, fv.SUBMIT, fv.DISCARD},
                                    'head': {fv.DISCARD}},
            ('submitted', 'designer'): {**nothing, 'designer': {fv.TAKE_BACK},
                                        'head': {fv.RETURN, fv.PUBLISH, fv.DISCARD}},
            ('returned', 'designer'): {**nothing, 'designer': {fv.EDIT, fv.SUBMIT,
                                                               fv.DISCARD},
                                       'head': {fv.DISCARD}},
            ('draft', 'head'): {**nothing, 'head': {fv.EDIT, fv.SUBMIT, fv.DISCARD,
                                                    fv.PUBLISH}},
            ('submitted', 'head'): {**nothing, 'head': {fv.TAKE_BACK, fv.DISCARD,
                                                        fv.PUBLISH}},
        }

    def make(self, state, drafter):
        who = self.designer if drafter == 'designer' else self.head
        if state == 'draft':
            return self.drafted(who)
        if state == 'submitted':
            return self.submitted(who)
        return self.returned()

    def forged(self, action):
        return {'do': action, 'reason': 'forged', 'note': 'forged',
                'discard_reason': 'forged', 'fingerprint': fv.live_fingerprint(),
                'typed_count': '0'}

    def test_every_cell_by_button_and_by_forged_post(self):
        for (state, drafter), cells in self.expected().items():
            version = self.make(state, drafter)
            for name, who in self.people().items():
                with self.subTest(state=state, drafter=drafter, who=name):
                    self.assertEqual(fv.allowed_actions(who.user, version), cells[name])
                    self.as_(who)
                    page = self.client.get(change_url(version))
                    for action in ACTIONS:
                        if action in cells[name]:
                            self.assertContains(page, BUTTON[action])
                        else:
                            self.assertNotContains(page, BUTTON[action])
                    # Every action not allowed, by forged post: refused, nothing written.
                    for action in set(ACTIONS) - cells[name] - {fv.EDIT}:
                        data = self.forged(action)
                        if action == fv.PUBLISH:
                            data['updated'] = BOQFormulaVersion.objects.get(
                                pk=version.pk).updated_at.isoformat()
                        before = self.written()
                        response = self.client.post(change_url(version), data, follow=True)
                        self.assertEqual(self.written(), before, action)
                        self.assertTrue(
                            response.status_code == 200
                            and (response.context.get('error') or self.messages_of(response)),
                            action)
                    # Editing someone else's change by a forged form post.
                    if fv.EDIT not in cells[name]:
                        before = self.written()
                        response = self.client.post(detail(R20), self.form_data(
                            R20, constant='9', do='save', reason='forged'))
                        self.assertEqual(self.written(), before)
                        self.assertIn('action_error', response.context)
            BOQFormulaVersion.objects.filter(pk=version.pk).delete()

    def test_outsiders_are_refused_everywhere(self):
        version = self.submitted()
        for who in (self.pm, self.scm, self.finance, self.admin_role, self.root, self.se):
            with self.subTest(who=who.user.username):
                self.as_(who)
                before = self.written()
                self.assertEqual(self.client.get(change_url(version)).status_code, 403)
                for action in ACTIONS:
                    self.assertEqual(self.client.post(change_url(version),
                                                      self.forged(action)).status_code, 403)
                self.assertEqual(self.client.post(start_url(R20), {'kind': 'off'}).status_code,
                                 403)
                self.assertEqual(self.client.post(detail(R20), self.form_data(
                    R20, do='save')).status_code, 403)
                self.assertFalse(fv.allowed_actions(who.user, version))
                self.assertEqual(self.written(), before)
        # The superuser and an Admin are not publishers, even through the service.
        for who in (self.admin_role, self.root, self.deputy):
            with self.assertRaises(fv.FormulaRefused):
                fv.publish_reviewed(who.user, version, reason='x', fingerprint='',
                                    updated='', confirmed_typed=0)

    def test_a_deactivated_designer_can_do_nothing(self):
        mine = fv.save_change(self.designer.user, target=self.opx[R20],
                              definition=self.r20(constant='0'))
        BOQFormulaVersion.objects.filter(pk=mine.pk).update(drafted_by=self.gone)
        mine.refresh_from_db()
        self.assertFalse(fv.can_draft(self.gone.user))
        self.assertEqual(fv.allowed_actions(self.gone.user, mine), set())
        with self.assertRaises(fv.FormulaRefused) as caught:
            fv.submit_change(self.gone.user, mine, reason='x')
        self.assertEqual(caught.exception.message, fv.NOT_A_DESIGN_USER)
        # Their open change keeps the item blocked until the Head discards it (P4).
        self.assertEqual(fv.allowed_actions(self.head.user, mine), {fv.DISCARD})
        fv.discard_change(self.head.user, mine, reason='Left the company')
        self.assertIsNone(fv.open_change(self.opx[R20]))

    def test_logged_out_goes_to_login(self):
        version = self.drafted()
        self.client.logout()
        for response in (self.client.get(change_url(version)),
                         self.client.post(change_url(version), {'do': 'discard'}),
                         self.client.post(start_url(R20), {'kind': 'off'})):
            self.assertEqual(response.status_code, 302)
            self.assertIn('login', response['Location'])
        self.assertTrue(BOQFormulaVersion.objects.filter(pk=version.pk).exists())

    def test_the_other_designer_sees_the_change_and_cannot_start_another(self):
        self.drafted()
        self.as_(self.other)
        response = self.client.get(detail(R20))
        self.assertContains(response, fv.OPEN_ELSEWHERE.format(name='Fxdes'))
        self.assertNotContains(response, 'data-fx="save"')
        self.assertNotContains(response, 'data-fx="switch"')
        self.assertNotContains(response, 'data-fx="go-back"')
        response = self.client.post(start_url(R20), {'kind': 'off'}, follow=True)
        self.assertContains(response, fv.OPEN_ELSEWHERE.format(name='Fxdes'))


# ═════════════════════════════════════════════════════════════════════════════
# The full path, and what a publish does (and does not do) to BOQs
# ═════════════════════════════════════════════════════════════════════════════

class FullPathTests(DraftBase):

    def setUp(self):
        super().setUp()
        self.r20_sites()

    def test_draft_submit_return_edit_submit_publish(self):
        boq_lines = list(BOQItem.objects.order_by('pk').values_list('pk', 'boq_quantity'))
        url = detail(R20)
        # Draft, saved with the Save button: no activity entry (L11).
        self.as_(self.designer)
        activity = ActivityLog.objects.exclude(action_code='user_login').count()
        response = self.client.post(url, self.form_data(R20, constant='0', do='save',
                                                        reason='No spare 4'), follow=True)
        self.assertContains(response, fp.DRAFT_SAVED)
        draft = BOQFormulaVersion.objects.get(status=FORMULA_VERSION_DRAFT)
        self.assertEqual((draft.key, draft.number, draft.drafted_by_id), ('R20', 2,
                                                                         self.designer.pk))
        self.assertEqual(ActivityLog.objects.exclude(action_code='user_login').count(),
                         activity)
        # The form reopens with the draft as saved, and the reason.
        response = self.client.get(url)
        self.assertEqual(response.context['form'].constant, '0')
        self.assertContains(response, 'No spare 4')
        # Submit after the effect.
        with self.captureOnCommitCallbacks(execute=True):
            response = self.effect_then(self.designer, url, self.form_data(
                R20, constant='0', reason='No spare 4'), 'submit')
        self.assertRedirects(response, change_url(draft))
        draft.refresh_from_db()
        self.assertEqual(draft.status, FORMULA_VERSION_SUBMITTED)
        head_note = Notification.objects.get(recipient=self.head)
        self.assertIn('Fxdes submitted a formula change', head_note.message)
        self.assertEqual(head_note.link, change_url(draft))
        # The dashboard: "1 waiting", for the Head only.
        self.as_(self.head)
        self.assertContains(self.client.get(reverse('dashboard_design')), '1 waiting')
        self.as_(self.designer)
        self.assertNotContains(self.client.get(reverse('dashboard_design')),
                               'data-fx="formulas-waiting"')
        # Returned with a note: the drafter is told in-app.
        self.as_(self.head)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(change_url(draft), {'do': 'return',
                                                            'note': 'Keep it at 2'},
                                        follow=True)
        self.assertContains(response, fp.RETURNED_DONE)
        note = Notification.objects.get(recipient=self.designer)
        self.assertIn('Fxhead returned your formula change', note.message)
        self.assertIn('Note: Keep it at 2', note.message)
        # Edited and submitted again.
        self.as_(self.designer)
        response = self.client.get(url)
        self.assertContains(response, 'Returned by Fxhead: Keep it at 2')
        with self.captureOnCommitCallbacks(execute=True):
            response = self.effect_then(self.designer, url, self.form_data(
                R20, constant='2', reason='Two spare'), 'submit')
        draft.refresh_from_db()
        self.assertEqual((draft.status, draft.reason, draft.return_note),
                         (FORMULA_VERSION_SUBMITTED, 'Two spare', 'Keep it at 2'))
        # Published from the review.
        with self.captureOnCommitCallbacks(execute=True):
            response = self.publish_review(self.head, draft)
        self.assertRedirects(response, url, fetch_redirect_response=False)
        response = self.client.get(url)
        self.assertContains(response, 'Published as version 2.')
        draft.refresh_from_db()
        self.assertEqual((draft.status, draft.reason, draft.published_by_id),
                         (FORMULA_VERSION_PUBLISHED, 'Two spare', self.head.pk))
        self.assertEqual(self.rule_of(R20).constant, D(2))
        self.assertEqual(fv.live_version('R20').number, 2)
        codes = list(ActivityLog.objects.filter(entity_type='BOQFormulaVersion',
                                                entity_id=draft.pk)
                     .order_by('pk').values_list('action_code', flat=True))
        self.assertEqual(codes, [fv.SUBMITTED_ACTION_CODE, fv.RETURNED_ACTION_CODE,
                                 fv.SUBMITTED_ACTION_CODE, fv.PUBLISHED_ACTION_CODE])
        self.assertTrue(all(row.project_id is None for row in ActivityLog.objects.filter(
            entity_type='BOQFormulaVersion')))
        # Published: every active design user but the Head, in-app.
        told = set(Notification.objects.filter(message__contains='published').values_list(
            'recipient__user__username', flat=True))
        self.assertEqual(told, {'fxdes', 'fxother', 'fxqc', 'fxdep'})
        # No BOQ line was changed by any of it.
        self.assertEqual(list(BOQItem.objects.order_by('pk').values_list('pk', 'boq_quantity')),
                         boq_lines)

    def test_a_boq_saved_after_follows_one_not_saved_keeps_its_figure_overrides_stay(self):
        line = self._line('OPX-198', 9)          # a calculated item, overridden
        BOQLineOverride.objects.create(line=line, note='combined', set_by=self.designer)
        version = self.submitted(constant='0')
        self.publish_review(self.head, version)
        self.assertEqual(self._qty(R20), D(8))                       # not saved yet
        self.assertEqual(self._qty(R20, site=self.site_b), D(496))
        self.as_(self.designer)
        self.save({'OPX-008': 1})
        self.assertEqual(self._qty(R20), D(4))                       # 1 x 4, no spare 4
        self.assertEqual(self._qty(R20, site=self.site_b), D(496))   # other BOQ unchanged
        self.assertEqual(self._qty('OPX-198'), D(9))                 # the override stays
        self.assertTrue(BOQLineOverride.objects.filter(line=line).exists())


# ═════════════════════════════════════════════════════════════════════════════
# L5: what the Head saw is what is published
# ═════════════════════════════════════════════════════════════════════════════

class ReviewTests(DraftBase):

    def setUp(self):
        super().setUp()
        self.r20_sites()

    def test_opening_the_review_writes_nothing(self):
        version = self.submitted()
        self.as_(self.head)
        before = self.written()
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(change_url(version)).status_code, 200)
        writes = [q['sql'] for q in ctx.captured_queries
                  if re.match(r'\s*(INSERT|UPDATE|DELETE)', q['sql'], re.I)
                  and 'django_session' not in q['sql']]
        self.assertEqual(writes, [])
        self.assertEqual(self.written(), before)

    def test_live_rules_changed_since_it_opened(self):
        version = self.submitted()
        data = self.review_values(self.head, version)
        other = fv.save_change(self.head.user, target=self.opx[self.targets['R13']],
                               definition={**fv.rule_to_entry(self.rule_of(
                                   self.targets['R13'])), 'multiplier': D(2)})
        fv.publish_reviewed(self.head.user, other, reason='R13 doubled',
                            fingerprint=fv.preview_version(other).fingerprint,
                            updated=other.updated_at.isoformat(), confirmed_typed=0)
        before = self.written()
        response = self.client.post(change_url(version), data)
        self.assertEqual(response.context['error'], fv.FORMULAS_CHANGED)
        self.assertEqual(self.written(), before)
        self.assertEqual(response.context['fingerprint'], fv.live_fingerprint())

    def test_the_change_edited_since_it_opened(self):
        version = self.submitted()
        data = self.review_values(self.head, version)
        fv.take_back(self.designer.user, version)
        fv.save_change(self.designer.user, target=self.opx[R20],
                       definition=self.r20(constant='1'), version=version)
        fv.submit_change(self.designer.user, version, reason='One spare')
        self.as_(self.head)
        before = self.written()
        response = self.client.post(change_url(version), data)
        self.assertEqual(response.context['error'], fv.CHANGED_SINCE)
        self.assertEqual(self.written(), before)
        self.assertIn('+ 1', response.context['new_words'])

    def new_formula(self, typed_lines):
        for n, site in enumerate((self.site, self.site_b)[:typed_lines]):
            self._line(NEW_ITEM, 7 + n, site=site)
        entry = {'target': NEW_ITEM, 'unit': self.opx[NEW_ITEM].unit, 'summary': 'x',
                 'drivers': [{'group': 'all inverters', 'weight': D(1), 'label': ''}],
                 'multiplier': D(1), 'divisor': D(1), 'constant': D(0), 'rounding': 'up',
                 'floor_one_when_driven': False, 'active': True}
        version = fv.save_change(self.designer.user, target=self.opx[NEW_ITEM],
                                 definition=entry)
        return fv.submit_change(self.designer.user, version, reason='New')

    def test_more_typed_quantities_than_confirmed_refuses(self):
        version = self.new_formula(1)
        data = self.review_values(self.head, version)
        self.assertEqual(data['typed_count'], '1')
        self._line(NEW_ITEM, 3, site=self.site_b)     # a second typed figure, since
        before = self.written()
        response = self.client.post(change_url(version), {**data, 'typed_ok': '1'})
        self.assertEqual(response.context['error'],
                         fv.TYPED_MORE.format(now=2, confirmed=1))
        self.assertEqual(self.written(), before)
        # Not ticked at all: 0 confirmed.
        response = self.client.post(change_url(version), self.review_values(self.head,
                                                                            version))
        self.assertEqual(response.context['error'], fv.TYPED_MORE.format(now=2, confirmed=0))

    def test_fewer_typed_quantities_than_confirmed_publishes(self):
        version = self.new_formula(2)
        data = self.review_values(self.head, version)
        self.assertEqual(data['typed_count'], '2')
        BOQItem.objects.filter(boq__project=self.site_b, item_master__code=NEW_ITEM).delete()
        response = self.client.post(change_url(version), {**data, 'typed_ok': '1'})
        self.assertEqual(response.status_code, 302)
        version.refresh_from_db()
        self.assertEqual((version.status, version.key), (FORMULA_VERSION_PUBLISHED, 'R26'))


# ═════════════════════════════════════════════════════════════════════════════
# L2, L6 and the races of P6
# ═════════════════════════════════════════════════════════════════════════════

class RaceTests(DraftBase):

    def test_one_open_change_per_item_in_the_service(self):
        self.drafted()
        with self.assertRaises(fv.FormulaRefused) as caught:
            self.drafted(self.other)
        self.assertEqual(caught.exception.message, fv.OPEN_ELSEWHERE.format(name='Fxdes'))
        for active in (False, True):
            with self.assertRaises(fv.FormulaRefused):
                fv.start_switch(self.other.user, self.opx[R20], active=active)
        with self.assertRaises(fv.FormulaRefused):
            fv.start_go_back(self.other.user, self.opx[R20], 1)

    def test_one_open_change_per_item_in_the_database(self):
        first = self.drafted()
        for status in (FORMULA_VERSION_DRAFT, FORMULA_VERSION_SUBMITTED,
                       FORMULA_VERSION_RETURNED):
            with self.subTest(status=status), self.assertRaises(IntegrityError), \
                    transaction.atomic():
                BOQFormulaVersion.objects.create(
                    key='R20', number=9, target=self.opx[R20], definition=first.definition,
                    status=status, drafted_by=self.other, drafted_by_name='x')

    def test_two_saves_at_once_the_second_is_refused_naming_the_first(self):
        # Both pass open_change(): the designer's draft lands just after the other's check
        # read nothing, so the other's INSERT meets it on the one-open-per-item index.
        self.drafted()
        real = fv.open_change
        calls = []

        def stale(target):
            if not calls:
                calls.append(1)
                return None
            return real(target)
        with mock.patch.object(fv, 'open_change', side_effect=stale):
            with self.assertRaises(fv.FormulaRefused) as caught:
                self.drafted(self.other)
        self.assertEqual(caught.exception.message, fv.OPEN_ELSEWHERE.format(name='Fxdes'))
        self.assertEqual(BOQFormulaVersion.objects.exclude(
            status=FORMULA_VERSION_PUBLISHED).count(), 1)

    def test_two_new_formulas_on_one_key_retry_once(self):
        entry = {'target': NEW_ITEM, 'unit': self.opx[NEW_ITEM].unit, 'summary': 'x',
                 'drivers': [{'group': 'all inverters', 'weight': D(1), 'label': ''}],
                 'multiplier': D(1), 'divisor': D(1), 'constant': D(0), 'rounding': 'up',
                 'floor_one_when_driven': False, 'active': True}
        real = fv.next_free_key
        other_item = [m for code, m in sorted(self.opx.items())
                      if code not in self.keys and code != NEW_ITEM][0]
        # Another new formula took R26 just after this save read the next free key.
        BOQFormulaVersion.objects.create(
            key='R26', number=1, target=other_item, definition={},
            status=FORMULA_VERSION_DRAFT, drafted_by=self.other, drafted_by_name='Fxother')
        calls = []

        def stale():
            calls.append(1)
            return 'R26' if len(calls) == 1 else real()
        with mock.patch.object(fv, 'next_free_key', side_effect=stale):
            version = fv.save_change(self.designer.user, target=self.opx[NEW_ITEM],
                                     definition=entry)
        self.assertEqual((len(calls), version.key), (2, 'R27'))

        # Taken on both attempts: "try again", nothing written.
        version.delete()
        with mock.patch.object(fv, 'next_free_key', return_value='R26'):
            with self.assertRaises(fv.FormulaRefused) as caught:
                fv.save_change(self.designer.user, target=self.opx[NEW_ITEM],
                               definition=entry)
        self.assertEqual(caught.exception.message, fv.TRY_AGAIN)
        self.assertFalse(BOQFormulaVersion.objects.filter(target=self.opx[NEW_ITEM]).exists())

    def test_l6_two_tabs_the_second_publish_says_already_published(self):
        version = self.submitted()
        data = self.review_values(self.head, version)
        self.client.post(change_url(version), data)
        before = self.written()
        response = self.client.post(change_url(version), data, follow=True)
        self.assertContains(response, fv.ALREADY_PUBLISHED.format(number=2))
        self.assertEqual(self.written(), before)

    def test_take_back_before_the_publish(self):
        version = self.submitted()
        data = self.review_values(self.head, version)
        fv.take_back(self.designer.user, version)
        self.as_(self.head)
        before = self.written()
        response = self.client.post(change_url(version), data)
        self.assertEqual(response.context['error'], fv.TAKEN_BACK.format(name='Fxdes'))
        self.assertEqual(self.written(), before)

    def test_taken_back_inside_the_publish(self):
        # The take back lands after publish_reviewed()'s checks, before the locks.
        version = self.submitted()
        data = self.review_values(self.head, version)
        real = fv.publish_version

        def late(v, **kwargs):
            BOQFormulaVersion.objects.filter(pk=v.pk).update(status=FORMULA_VERSION_DRAFT)
            return real(v, **kwargs)
        with mock.patch.object(fv, 'publish_version', side_effect=late):
            response = self.client.post(change_url(version), data)
        self.assertEqual(response.context['error'], fv.TAKEN_BACK.format(name='Fxdes'))
        self.assertEqual(fv.live_fingerprint(), self.v1_fingerprint)

    def test_discard_before_the_publish(self):
        version = self.submitted()
        data = self.review_values(self.head, version)
        fv.discard_change(self.head.user, version, reason='Not needed')
        response = self.client.post(change_url(version), data, follow=True)
        self.assertContains(response, fv.DISCARDED)
        self.assertEqual(fv.live_fingerprint(), self.v1_fingerprint)

    def test_take_back_after_the_publish(self):
        version = self.submitted()
        self.publish_review(self.head, version)
        with self.assertRaises(fv.FormulaRefused) as caught:
            fv.take_back(self.designer.user, version)
        self.assertEqual(caught.exception.message, fv.ALREADY_PUBLISHED.format(number=2))


# ═════════════════════════════════════════════════════════════════════════════
# Switch off and on, go back, a new formula, the locked three
# ═════════════════════════════════════════════════════════════════════════════

class KindsOfChangeTests(DraftBase):

    def test_switch_off_then_on(self):
        code = self.targets['R23']
        line = self._line(code, 5)
        start_rule = self.rule_of(code)
        self.as_(self.designer)
        response = self.client.post(start_url(code), {'kind': 'off'})
        off = BOQFormulaVersion.objects.get(status=FORMULA_VERSION_DRAFT)
        self.assertRedirects(response, change_url(off), fetch_redirect_response=False)
        self.assertFalse(off.definition['active'])
        self.client.post(change_url(off), {'do': 'submit', 'reason': 'Not used'})
        self.publish_review(self.head, off)
        self.assertIsNone(self.rule_of(code))
        # Still listed, as switched off; the line keeps its figure as an ordinary line.
        self.as_(self.designer)
        response = self.client.get(LIST + '?show=off')
        self.assertEqual([f.target.code for f in response.context['formulas']], [code])
        self.assertIn(('off', 'Switched off', 1), response.context['filters'])
        response = self.client.get(detail(code))
        self.assertContains(response, 'Switched off')
        line.refresh_from_db()
        self.assertEqual(line.boq_quantity, D(5))
        # Back on: the same rule row, switched on again (Q4).
        self.client.post(start_url(code), {'kind': 'on'})
        on = BOQFormulaVersion.objects.get(status=FORMULA_VERSION_DRAFT)
        self.client.post(change_url(on), {'do': 'submit', 'reason': 'Used again'})
        # Switched off, the line's 5 is a typed figure; switching on replaces it, so the
        # Head confirms one typed quantity (L5).
        self.assertEqual(self.review_values(self.head, on)['typed_count'], '1')
        self.publish_review(self.head, on, typed_ok=True)
        self.assertEqual(self.rule_of(code).pk, start_rule.pk)

    def test_go_back_to_v1_restores_the_rule_row_and_the_export_checksum(self):
        start_rule = self.rule_of(R20)
        self.publish_review(self.head, self.submitted(constant='0'))
        self.assertNotEqual(fv.export_rules().checksum, self.v1_checksum)
        self.as_(self.other)
        response = self.client.get(detail(R20))
        self.assertEqual([(h['number'], h['can_go_back']) for h in response.context['history']],
                         [(2, False), (1, True)])
        self.assertContains(response, 'Go back to this')
        self.client.post(start_url(R20), {'kind': 'back', 'number': '1'})
        back = BOQFormulaVersion.objects.get(status=FORMULA_VERSION_DRAFT)
        self.assertEqual({k: v for k, v in back.definition.items()},
                         BOQFormulaVersion.objects.get(key='R20', number=1).definition)
        self.client.post(change_url(back), {'do': 'submit', 'reason': 'Back to v1'})
        self.publish_review(self.head, back)
        self.assertEqual(self.rule_of(R20).pk, start_rule.pk)
        self.assertEqual(fv.export_rules().checksum, self.v1_checksum)
        self.assertEqual(fv.live_fingerprint(), self.v1_fingerprint)

    def test_go_back_refuses_the_live_one_and_a_switched_off_one(self):
        with self.assertRaises(fv.FormulaRefused):
            fv.start_go_back(self.designer.user, self.opx[R20], 1)     # v1 is live
        with self.assertRaises(fv.FormulaRefused):
            fv.start_go_back(self.designer.user, self.opx[R20], 7)     # no such version

    def test_a_new_formula_gets_r26_and_a_discarded_one_leaves_nothing_live(self):
        rules = BOQFormulaRule.objects.count()
        fingerprint = fv.live_fingerprint()
        self.as_(self.designer)
        data = self.form_data(rows=[('g:all inverters', '1')], item=NEW_ITEM, do='save',
                              reason='New')
        response = self.client.post(ADD, data)
        self.assertEqual(response.status_code, 302)
        new = BOQFormulaVersion.objects.get(target__code=NEW_ITEM)
        self.assertEqual((new.key, new.number, new.replaces_id), ('R26', 1, None))
        response = self.client.get(LIST + '?show=drafts')
        self.assertEqual([r['change'].pk for r in response.context['fresh_rows']], [new.pk])
        response = self.client.post(change_url(new), {'do': 'discard'}, follow=True)
        self.assertContains(response, fp.DISCARDED_DONE)
        self.assertFalse(BOQFormulaVersion.objects.filter(target__code=NEW_ITEM).exists())
        self.assertEqual((BOQFormulaRule.objects.count(), fv.live_fingerprint()),
                         (rules, fingerprint))
        self.assertEqual(ActivityLog.objects.filter(
            action_code=fv.DISCARDED_ACTION_CODE).count(), 1)

    def test_the_locked_three_by_service_button_and_forged_post(self):
        self.as_(self.head)
        for key in ('INC2P', 'R24', 'R25'):
            code = self.targets[key]
            with self.subTest(key=key):
                before = self.written()
                response = self.client.get(detail(code))
                self.assertNotContains(response, 'data-fx="switch"')
                self.assertNotContains(response, 'data-fx="go-back"')
                response = self.client.post(detail(code), self.form_data(
                    rows=[('g:all modules', '1')], do='save', reason='x'))
                self.assertEqual(response.context['form'].errors['form'], fp.LOCKED_NOTE)
                for kind in ('off', 'back'):
                    response = self.client.post(start_url(code), {'kind': kind,
                                                                  'number': '1'},
                                                follow=True)
                    self.assertContains(response, 'locked')
                with self.assertRaises(fv.FormulaRefused) as caught:
                    fv.save_change(self.head.user, target=self.opx[code],
                                   definition=self.rule_entry(code))
                self.assertEqual(caught.exception.message, fv.LOCKED_NOTE)
                self.assertEqual(self.written(), before)


# ═════════════════════════════════════════════════════════════════════════════
# Refusals shown as messages, with what was typed kept (Addition C)
# ═════════════════════════════════════════════════════════════════════════════

class _LockTimeout(Exception):
    pgcode = '55P03'


class MessageTests(DraftBase):

    def setUp(self):
        super().setUp()
        self.r20_sites()

    def test_returned_line_has_one_full_stop(self):
        # Found in T9: a note ending in "." showed "..".
        for note, shown in (('Keep the 4 for 60 kW', 'Keep the 4 for 60 kW.'),
                            ('Keep the 4 for 60 kW.', 'Keep the 4 for 60 kW.')):
            with self.subTest(note=note):
                v = fv.return_change(self.head.user, self.submitted(), note=note)
                self.as_(self.designer)
                response = self.client.get(detail(R20))
                self.assertContains(response, f'Returned by Fxhead: {shown}')
                self.assertNotContains(response, f'{shown}.')
                v.delete()

    def test_busy_shows_and_the_change_waits(self):
        version = self.submitted()
        data = self.review_values(self.head, version)
        busy = OperationalError('lock timeout')
        busy.__cause__ = _LockTimeout()
        with mock.patch.object(fv, '_lock_boqs', side_effect=busy):
            response = self.client.post(change_url(version), data)
        self.assertEqual(response.context['error'], fv.BUSY)
        version.refresh_from_db()
        self.assertEqual(version.status, FORMULA_VERSION_SUBMITTED)

    def test_would_stop_a_boq_from_saving_shows_and_the_draft_is_kept(self):
        self.as_(self.head)
        data = self.form_data(R20, multiplier='999999.999999', reason='Huge')
        before = BOQFormulaVersion.objects.count()
        response = self.effect_then(self.head, detail(R20), data, 'publish')
        self.assertIn("stop FX-B's BOQ from saving", response.context['action_error'])
        self.assertEqual(response.context['form'].multiplier, '999999.999999')
        self.assertEqual(response.context['reason'], 'Huge')
        self.assertEqual(BOQFormulaVersion.objects.count(), before)
        # Saved as a draft and submitted, it waits; the Head's publish shows the sentence.
        version = fv.save_and_submit(self.designer.user, target=self.opx[R20],
                                     definition=self.r20(multiplier='999999.999999'),
                                     reason='Huge')
        response = self.publish_review(self.head, version)
        self.assertIn("stop FX-B's BOQ from saving", response.context['error'])
        version.refresh_from_db()
        self.assertEqual(version.status, FORMULA_VERSION_SUBMITTED)

    def test_a_refused_submit_keeps_rows_numbers_and_reason(self):
        self.as_(self.designer)
        data = self.form_data(R20, rows=[('g:all inverters', '2'), ('g:all DCDBs', '3')],
                              constant='5', reason='')
        response = self.effect_then(self.designer, detail(R20), data, 'submit')
        self.assertEqual(response.context['action_error'], fv.REASON_NEEDED)
        form = response.context['form']
        self.assertEqual([(r.ref, r.number) for r in form.rows],
                         [('g:all inverters', '2'), ('g:all DCDBs', '3')])
        self.assertEqual(form.constant, '5')
        self.assertFalse(BOQFormulaVersion.objects.exclude(
            status=FORMULA_VERSION_PUBLISHED).exists())
        # With errors: refused, the typed values kept; saving it as a draft is allowed.
        data = self.form_data(R20, rows=[('g:all inverters', '')], constant='5',
                              reason='Why not', seen='x', do='submit')
        response = self.client.post(detail(R20), data)
        self.assertEqual(response.context['action_error'], fv.HAS_ERRORS)
        response = self.client.post(detail(R20), {**data, 'do': 'save'}, follow=True)
        self.assertContains(response, fp.DRAFT_SAVED)
        self.assertEqual(response.context['form'].rows[0].ref, 'g:all inverters')
        self.assertEqual(response.context['form'].rows[0].error, fp.ENTER_NUMBER)
        self.assertEqual(response.context['reason'], 'Why not')

    def test_submit_without_seeing_the_effect_again_is_refused(self):
        self.as_(self.designer)
        shown = self.client.post(detail(R20), self.form_data(R20, constant='0',
                                                             do='effect'))
        response = self.client.post(detail(R20), self.form_data(
            R20, constant='1', do='submit', reason='x', seen=shown.context['seen']))
        self.assertEqual(response.context['action_error'], fv.SEE_EFFECT_AGAIN)

    def test_return_and_discard_need_their_words_and_keep_them(self):
        version = self.submitted()
        self.as_(self.head)
        response = self.client.post(change_url(version), {'do': 'return', 'note': ' '})
        self.assertEqual(response.context['error'], fv.NOTE_NEEDED)
        response = self.client.post(change_url(version), {'do': 'discard',
                                                          'discard_reason': '',
                                                          'note': 'half typed'})
        self.assertEqual(response.context['error'], fv.DISCARD_REASON_NEEDED)
        self.assertEqual(response.context['note'], 'half typed')
        version.refresh_from_db()
        self.assertEqual(version.status, FORMULA_VERSION_SUBMITTED)

    def test_addition_a_the_heads_discard_tells_the_drafter_own_needs_no_reason(self):
        version = self.submitted()
        self.as_(self.head)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(change_url(version), {'do': 'discard',
                                                   'discard_reason': 'Duplicate'})
        note = Notification.objects.get(recipient=self.designer)
        self.assertIn('Fxhead discarded your formula change', note.message)
        self.assertIn('Reason: Duplicate', note.message)
        entry = ActivityLog.objects.get(action_code=fv.DISCARDED_ACTION_CODE)
        self.assertIn('Reason: Duplicate', entry.action)
        mine = self.drafted()
        self.as_(self.designer)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(change_url(mine), {'do': 'discard'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Notification.objects.filter(recipient=self.designer).count(), 1)


# ═════════════════════════════════════════════════════════════════════════════
# Notifications, escaping, access to site figures
# ═════════════════════════════════════════════════════════════════════════════

class NotificationTests(DraftBase):

    def setUp(self):
        super().setUp()
        self.r20_sites()
        switches = SystemSettings.get()
        switches.email_enabled = True
        switches.save()
        self.mail = []

        def record(to_email, to_name, subject, text_body, html_body=None):
            self.mail.append({'to': to_email, 'subject': subject, 'text': text_body,
                              'html': html_body})
            return True, ''
        for patch in (mock.patch('projects.notifications._zeptomail_post', side_effect=record),
                      mock.patch.object(requests.sessions.Session, 'request',
                                        side_effect=AssertionError('HTTP attempted'))):
            patch.start()
            self.addCleanup(patch.stop)

    def test_submitted_emails_the_head_returned_and_published_are_in_app_only(self):
        with self.captureOnCommitCallbacks(execute=True):
            version = self.submitted()
        self.assertEqual([m['to'] for m in self.mail], ['fxhead@example.com'])
        self.assertIn('Formula change to publish', self.mail[0]['subject'])
        with self.captureOnCommitCallbacks(execute=True):
            fv.return_change(self.head.user, version, note='n')
        with self.captureOnCommitCallbacks(execute=True):
            fv.submit_change(self.designer.user, version, reason='again')
        self.mail.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.publish_review(self.head, version)
        self.assertEqual(self.mail, [])                 # published: email off by default
        for code in (fv.RETURNED_EVENT, fv.PUBLISHED_EVENT):
            self.assertFalse(NotificationLog.objects.filter(
                event_code=code, channel='email', status='sent').exists(), code)
        self.assertTrue(Notification.objects.filter(recipient=self.other,
                                                    message__contains='published').exists())

    def test_a_failing_send_never_undoes_a_publish(self):
        version = self.submitted()
        with mock.patch.object(notify_module, 'send_notification',
                               side_effect=RuntimeError('provider down')):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.publish_review(self.head, version)
        self.assertEqual(response.status_code, 302)
        version.refresh_from_db()
        self.assertEqual(version.status, FORMULA_VERSION_PUBLISHED)
        self.assertEqual(self.rule_of(R20).constant, D(0))

    def test_script_in_a_reason_or_note_is_escaped_on_screen_and_in_email(self):
        script = '<script>alert(1)</script>'
        with self.captureOnCommitCallbacks(execute=True):
            version = fv.save_and_submit(self.designer.user, target=self.opx[R20],
                                         definition=self.r20(constant='0'), reason=script)
        html = self.mail[0]['html']
        self.assertNotIn(script, html)
        self.assertIn(escape(script), html)
        fv.return_change(self.head.user, version, note=script)
        for who in (self.head, self.designer):
            self.as_(who)
            for url in (change_url(version), detail(R20), LIST):
                body = self.client.get(url).content.decode()
                self.assertNotIn(script, body, (who, url))
            self.assertIn(escape(script), self.client.get(change_url(version))
                          .content.decode())

    def test_a_designer_who_cannot_open_a_site_never_gets_its_figures(self):
        # FX-B (another designer's, 123 inverters, R20 at 496) moves; self.designer can't
        # open it: totals only, on the review and in every message.
        with self.captureOnCommitCallbacks(execute=True):
            version = self.submitted(self.other, constant='0')
        self.as_(self.designer)
        response = self.client.get(change_url(version))
        body = _body(response)
        self.assertNotIn('FX-B', body)
        self.assertNotIn('496', body)
        self.assertNotIn('492', body)
        self.assertEqual(response.context['effect'].hidden_sites, 1)
        with self.captureOnCommitCallbacks(execute=True):
            self.publish_review(self.head, version)
        for note in Notification.objects.all():
            self.assertNotIn('FX-', note.message)
            self.assertNotIn('496', note.message)


# ═════════════════════════════════════════════════════════════════════════════
# The returned_by allowlist, filters and query counts
# ═════════════════════════════════════════════════════════════════════════════

class ProfileDeleteTests(DraftBase):

    def test_deleting_a_profile_that_returned_a_later_published_version(self):
        returner = _profile('fxret', 'Design', is_design_head=True)
        version = self.submitted()
        fv.return_change(returner.user, version, note='n')
        fv.submit_change(self.designer.user, version, reason='again')
        self.publish_review(self.head, version)
        returner.user.delete()
        version.refresh_from_db()
        self.assertEqual((version.status, version.returned_by_id, version.returned_by_name),
                         (FORMULA_VERSION_PUBLISHED, None, 'Fxret'))


class ListAndCountTests(DraftBase):

    def test_filters_count_and_list(self):
        self.submitted()                                         # R20 waiting
        fv.save_change(self.other.user, target=self.opx[self.targets['R13']],
                       definition={**self.rule_entry(self.targets['R13']),
                                   'multiplier': D(2)})          # R13 a draft
        self.as_(self.designer)
        response = self.client.get(LIST)
        self.assertEqual(response.context['filters'],
                         [('all', 'All', 40), ('waiting', 'Waiting', 1),
                          ('drafts', 'Drafts', 1), ('off', 'Switched off', 0)])
        self.assertContains(response, fp.WAITING)
        waiting = self.client.get(LIST + '?show=waiting')
        self.assertEqual([f.target.code for f in waiting.context['formulas']], [R20])
        drafts = self.client.get(LIST + '?show=drafts&q=' + self.targets['R13'])
        self.assertEqual([f.target.code for f in drafts.context['formulas']],
                         [self.targets['R13']])

    def test_the_filter_box_is_hidden_without_javascript_and_the_dropdown_whole(self):
        self.as_(self.designer)
        body = self.client.get(detail(R20)).content.decode()
        self.assertIn('placeholder="Type to filter" aria-label="Type to filter the items" '
                      'hidden x-init="$el.hidden = false"', body)
        first_select = body.split('<select name="ref"', 1)[1].split('</select>', 1)[0]
        self.assertEqual(first_select.count('<option'),
                         len(fp.ref_choices(fp.catalogue(), fp.read_groups(),
                                            self.opx[R20], self.rule_entry(R20))) + 1)

    PINNED = {
        # The designer's pages read which sites they can open (boq_readable_projects_q);
        # the Head sees every site. The dashboard's "N waiting" COUNT is the Head's only (L7).
        'designer': {'list': 16, 'open': 25, 'change': 31, 'dashboard_versions': 0},
        'head': {'list': 13, 'open': 21, 'change': 27, 'dashboard_versions': 1},
    }

    def counts(self, who, version):
        """Queries per page; for the dashboard only those reading formula versions (the
        "N waiting" COUNT: +1 for the Head, none for anyone else)."""
        self.as_(who)
        out = {}
        for name, url in (('list', LIST), ('open', detail(R20)),
                          ('change', change_url(version)),
                          ('dashboard_versions', reverse('dashboard_design'))):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.client.get(url).status_code, 200)
            out[name] = (len(ctx.captured_queries) if name != 'dashboard_versions' else
                         sum('projects_boqformulaversion' in q['sql']
                             for q in ctx.captured_queries))
        return out

    def test_pinned_and_flat(self):
        self.r20_sites()
        version = self.submitted()
        first = {'designer': self.counts(self.designer, version),
                 'head': self.counts(self.head, version)}
        self.assertEqual(first, self.PINNED)
        # Flat as sites, versions and changes grow.
        for n in range(3):
            site, _ = self._opex_site(f'FX-Q{n}')
            self._line('OPX-008', n + 1, site=site)
            self._line(R20, 9, site=site)
        self.publish_review(self.head, version)
        fv.save_change(self.other.user, target=self.opx[self.targets['R13']],
                       definition={**self.rule_entry(self.targets['R13']),
                                   'multiplier': D(2)})
        again = self.submitted(constant='1')
        self.assertEqual({'designer': self.counts(self.designer, again),
                          'head': self.counts(self.head, again)}, first)
