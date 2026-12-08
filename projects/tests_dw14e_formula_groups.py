"""
DW-14E-1 — formula groups kept up to date by the Design Head; the catalogue's group
question; the published message and the history line.

Covered (T7, 14E-1 part): only the active Design Head adds or removes a member, by button
and by forged post (designer, QC, deputy, Admin, superuser, PM, inactive, logged out are
refused and nothing is written); no versions = nothing new and posts refused; OPX-279 out
of "all ACDBs" and back: R20 moves in the effect, no BOQ line changes, the next save gives
the new figure; Mark complete gaps gained and lost for an ACDB and a structure; the
refusals (stale fingerprint, last member, "all modules", counted twice, a loop, a BOQ that
would stop saving, blank reason, busy lock); an open formula review reloads after a group
change; the catalogue question (yes, no, unanswered, earthing, an error keeps the answer,
modules join by themselves, the Admin form asks nothing); G8's note; S1, S2; escaping;
pinned query counts.

RUNNER: manage.py test projects.tests_dw14e_formula_groups --settings=solarpms.test_settings
"""
from decimal import Decimal
from unittest import mock

from django.db import OperationalError, connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape

from . import formula_groups as fg
from . import formula_page as fp
from . import formula_versions as fv
from .boq_formulas import DriverSpec, RuleSpec
from .models import (
    ActivityLog, BOQItemGroup, BOQItemGroupMember, BOQItemMaster, DESIGN_RELEASED,
    Notification, FORMULA_VERSION_SUBMITTED,
)
from .tests_boq_formula_apply import _profile
from .tests_dw14c_formulas_page import LIST, PageBase, detail
from .tests_dw14d_formula_drafts import R20, DraftBase, _LockTimeout, change_url

D = Decimal
CREATE = reverse('design_boq_catalogue_create')
CATCH_UP = reverse('design_formula_catch_up')     # DW-14E-2 (K1)

#: Pinned query counts (measured on this fixture; a change here is a decision, not drift).
QUERIES = {'group_page': 15, 'effect': 36, 'confirm': 35}


def group_url(name):
    return reverse('design_formula_group', kwargs={'pk': BOQItemGroup.objects.get(name=name).pk})


class GroupBase(DraftBase):
    """DraftBase (versions started) with FX-A carrying an inverter, OPX-279 and R20 at
    (1 + 1) x 4 + 4 = 12."""

    def setUp(self):
        super().setUp()
        self.acdbs = BOQItemGroup.objects.get(name='all ACDBs')
        self.opx279 = BOQItemMaster.objects.get(code='OPX-279')
        self._line('OPX-008', 1)
        self._line('OPX-279', 1)
        self._line(R20, 12)

    def members(self, name='all ACDBs'):
        return sorted(BOQItemGroupMember.objects.filter(group__name=name)
                      .values_list('item__code', flat=True))

    def state(self):
        return (self.written(), sorted(BOQItemGroupMember.objects.values_list(
            'group_id', 'item_id')))

    def effect(self, who, name, code, adding):
        self.as_(who)
        word = 'add' if adding else 'remove'
        return self.client.get(group_url(name) + f'?{word}={code}')

    def confirm(self, who, name, code, adding, reason='Wrong group', fingerprint=None):
        """See the effect as the Head, then post the change as `who` with what it showed."""
        if fingerprint is None:
            fingerprint = self.effect(self.head, name, code, adding).context['fingerprint']
        self.as_(who)
        return self.client.post(group_url(name), {
            'action': 'add' if adding else 'remove', 'item': code, 'reason': reason,
            'fingerprint': fingerprint})

    def service(self, who, name, code, adding, reason='Wrong group'):
        group = BOQItemGroup.objects.get(name=name)
        item = BOQItemMaster.objects.get(code=code)
        effect = fg.group_effect(group, item, adding=adding)
        return fg.change_member(who.user, group=group, item=item, adding=adding,
                                reason=reason, fingerprint=effect.fingerprint)


# ═════════════════════════════════════════════════════════════════════════════
# Who may change a group (DW-R24), by button and by forged post
# ═════════════════════════════════════════════════════════════════════════════

class PermissionTests(GroupBase):

    def refused_people(self):
        pm = self.pm
        inactive = _profile('fxoldhead', 'Design', is_design_head=True)
        inactive.is_active = False
        inactive.save()
        return {'designer': self.designer, 'qc': self.qc, 'deputy': self.deputy,
                'admin': self.admin_role, 'superuser': self.root, 'pm': pm,
                'inactive': inactive}

    def test_only_the_head_sees_the_effect_and_the_buttons(self):
        self.as_(self.head)
        page = self.client.get(group_url('all ACDBs'))
        self.assertContains(page, 'data-fx="remove"')
        self.assertContains(page, 'data-fx="add-form"')
        self.assertEqual(self.effect(self.head, 'all ACDBs', 'OPX-279', False).status_code, 200)
        for name, who in self.refused_people().items():
            with self.subTest(who=name):
                self.as_(who)
                page = self.client.get(group_url('all ACDBs'))
                if page.status_code == 200:          # a design user: the read-only list
                    self.assertNotContains(page, 'data-fx="remove"')
                    self.assertNotContains(page, 'data-fx="add-form"')
                    self.assertContains(page, 'OPX-279')
                else:
                    self.assertEqual(page.status_code, 403)
                response = self.client.get(group_url('all ACDBs') + '?remove=OPX-279')
                self.assertEqual(response.status_code, 403)

    def test_a_forged_post_from_anyone_else_writes_nothing(self):
        fingerprint = self.effect(self.head, 'all ACDBs', 'OPX-279', False).context['fingerprint']
        for name, who in self.refused_people().items():
            with self.subTest(who=name):
                self.as_(who)
                before = self.state()
                self.confirm(who, 'all ACDBs', 'OPX-279', False, fingerprint=fingerprint)
                self.assertEqual(self.state(), before)
                with self.assertRaises(fv.FormulaRefused) as caught:
                    self.service(who, 'all ACDBs', 'OPX-279', False)
                self.assertEqual(caught.exception.message, fg.HEAD_ONLY)
                self.assertEqual(self.state(), before)

    def test_an_inactive_account_and_logged_out_write_nothing(self):
        fingerprint = self.effect(self.head, 'all ACDBs', 'OPX-279', False).context['fingerprint']
        gone = _profile('fxgonehead', 'Design', is_design_head=True)
        gone.user.is_active = False
        gone.user.save()
        before = self.state()
        self.client.force_login(gone.user)
        response = self.client.post(group_url('all ACDBs'), {
            'action': 'remove', 'item': 'OPX-279', 'reason': 'x', 'fingerprint': fingerprint})
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response['Location'])
        self.client.logout()
        response = self.client.post(group_url('all ACDBs'), {
            'action': 'remove', 'item': 'OPX-279', 'reason': 'x', 'fingerprint': fingerprint})
        self.assertIn('login', response['Location'])
        self.assertIn('OPX-279', self.members())
        self.assertEqual(self.state()[1], before[1])


# ═════════════════════════════════════════════════════════════════════════════
# M1: no versions, nothing new
# ═════════════════════════════════════════════════════════════════════════════

class NoVersionsTests(PageBase):

    def test_nothing_new_and_posts_refused(self):
        url = reverse('design_formula_group',
                      kwargs={'pk': BOQItemGroup.objects.get(name='all ACDBs').pk})
        for who in (self.designer, self.head):
            self.as_(who)
            self.assertEqual(self.client.get(url).status_code, 404)
            self.assertEqual(self.client.get(url + '?remove=OPX-279').status_code, 404)
            page = self.client.get(LIST)
            self.assertNotContains(page, 'data-fx="group-list"')
            self.assertNotContains(page, 'data-fx="add-to-group"')
            before = self.tables()
            response = self.client.post(url, {'action': 'remove', 'item': 'OPX-279',
                                               'reason': 'x', 'fingerprint': 'x'}, follow=True)
            self.assertContains(response, fv.NOT_LIVE)
            self.assertEqual(self.tables()[:-1], before[:-1])
        with self.assertRaises(fv.FormulaRefused) as caught:
            fg.change_member(self.head.user, group=BOQItemGroup.objects.get(name='all ACDBs'),
                             item=BOQItemMaster.objects.get(code='OPX-279'), adding=False,
                             reason='x', fingerprint=fv.live_fingerprint())
        self.assertEqual(caught.exception.message, fv.NOT_LIVE)

    def test_the_catalogue_form_is_as_today(self):
        self.as_(self.head)
        self.assertNotContains(self.client.get(CREATE), 'data-group-field')
        response = self.client.post(CREATE, {
            'code': 'OPX-901', 'description': 'Test inverter', 'unit': 'Nos',
            'category': 'Inverter', 'is_active': 'on', 'sort_order': '99010'})
        self.assertEqual(response.status_code, 302)
        item = BOQItemMaster.objects.get(code='OPX-901')
        self.assertFalse(BOQItemGroupMember.objects.filter(item=item).exists())


# ═════════════════════════════════════════════════════════════════════════════
# OPX-279 out of "all ACDBs" and back (T7)
# ═════════════════════════════════════════════════════════════════════════════

class RemoveAndAddBackTests(GroupBase):

    def test_r20_moves_in_the_effect_no_line_changes_the_next_save_follows(self):
        lines = list(self._boq().items.order_by('pk').values_list('pk', 'boq_quantity'))
        response = self.effect(self.head, 'all ACDBs', 'OPX-279', False)
        self.assertContains(response, 'Remove OPX-279 from “all ACDBs”')
        self.assertContains(response, fg.NO_BOQ_CHANGES)
        row = next(r for r in response.context['rows'] if r.code == R20)
        self.assertEqual((row.key, row.boqs, row.down, row.up), ('R20', 1, 1, 0))
        biggest = response.context['effect'].biggest
        self.assertEqual([(c.site, c.code, c.before, c.after) for c in biggest],
                         [('FX-A', R20, D(12), D(8))])

        response = self.confirm(self.head, 'all ACDBs', 'OPX-279', False, reason='Test it')
        self.assertRedirects(response, group_url('all ACDBs'), fetch_redirect_response=False)
        self.assertNotIn('OPX-279', self.members())
        self.assertEqual(list(self._boq().items.order_by('pk')
                              .values_list('pk', 'boq_quantity')), lines)
        log = ActivityLog.objects.get(action_code=fg.REMOVED_CODE)
        self.assertEqual(log.action, "Removed RESCO BOQ catalogue item 'OPX-279' from the "
                                     "formula group 'all ACDBs'. Reason: Test it")
        self.assertEqual(log.actor_id, self.head.pk)
        self.assertEqual(log.entity_id, self.opx279.pk)
        page = self.client.get(group_url('all ACDBs'))
        self.assertContains(page, fg.REMOVED_DONE.format(code='OPX-279', group='all ACDBs'))
        # DW-14E-2 (K1): the message links to Check open BOQs.
        self.assertContains(page, f'next saved. <a href="{CATCH_UP}">Check open BOQs</a>')

        # The box now lists it, with "Add to group" leading back to the effect.
        box = self.client.get(LIST)
        self.assertContains(box, f'{group_url("all ACDBs")}?add=OPX-279')

        self.as_(self.designer)
        self.save({'OPX-008': 1, 'OPX-279': 1})
        self.assertEqual(self._qty(R20), D(8))

        response = self.effect(self.head, 'all ACDBs', 'OPX-279', True)
        row = next(r for r in response.context['rows'] if r.code == R20)
        self.assertEqual((row.boqs, row.up), (1, 1))
        self.confirm(self.head, 'all ACDBs', 'OPX-279', True, reason='Back in')
        self.assertIn('OPX-279', self.members())
        self.assertEqual(self._qty(R20), D(8))                     # no line written
        self.assertEqual(ActivityLog.objects.filter(action_code=fg.ADDED_CODE).count(), 1)
        self.as_(self.designer)
        self.save({'OPX-008': 1, 'OPX-279': 1})
        self.assertEqual(self._qty(R20), D(12))

    def test_retired_members_may_stay(self):
        BOQItemMaster.objects.filter(code='OPX-279').update(is_active=False)
        self.as_(self.head)
        page = self.client.get(group_url('all ACDBs'))
        self.assertContains(page, 'Retired')
        self.assertIn('OPX-279', self.members())


# ═════════════════════════════════════════════════════════════════════════════
# Mark complete gaps gained and lost (G3)
# ═════════════════════════════════════════════════════════════════════════════

class GapTests(GroupBase):

    def test_an_acdb_the_only_board_on_a_site(self):
        # FX-A's only board is OPX-279: removing it gives FX-A a board gap.
        effect = fg.group_effect(self.acdbs, self.opx279, adding=False)
        self.assertEqual((effect.gaps_gained, effect.gaps_lost), (1, 0))
        self._line('OPX-002', 1)                      # a DCDB too: no gap then
        effect = fg.group_effect(self.acdbs, self.opx279, adding=False)
        self.assertEqual((effect.gaps_gained, effect.gaps_lost), (0, 0))

    def test_adding_back_loses_the_gap(self):
        self.service(self.head, 'all ACDBs', 'OPX-279', False)
        effect = fg.group_effect(self.acdbs, self.opx279, adding=True)
        self.assertEqual((effect.gaps_gained, effect.gaps_lost), (0, 1))

    def test_a_structure(self):
        site, _ = self._opex_site('FX-S')
        self._line('OPX-023', 2, site=site)
        structures = BOQItemGroup.objects.get(name='all structures')
        item = BOQItemMaster.objects.get(code='OPX-023')
        effect = fg.group_effect(structures, item, adding=False)
        self.assertEqual((effect.gaps_gained, effect.gaps_lost), (1, 0))
        self.assertEqual(effect.rows, [])            # no formula reads the group
        self.service(self.head, 'all structures', 'OPX-023', False)
        effect = fg.group_effect(structures, item, adding=True)
        self.assertEqual((effect.gaps_gained, effect.gaps_lost), (0, 1))

    def test_pm_approval_and_released_boqs_are_not_counted(self):
        self.assignment.status = DESIGN_RELEASED
        self.assignment.save(update_fields=['status'])
        effect = fg.group_effect(self.acdbs, self.opx279, adding=False)
        self.assertEqual((effect.gaps_gained, effect.gaps_lost), (0, 0))


# ═════════════════════════════════════════════════════════════════════════════
# Refusals: nothing written, the effect shown again with what was typed
# ═════════════════════════════════════════════════════════════════════════════

class RefusalTests(GroupBase):

    def refused(self, name, code, adding, words, **post):
        before = self.state()
        response = self.confirm(self.head, name, code, adding, **post)
        self.assertEqual(response.status_code, 200)
        self.assertIn(words, response.context['error'])
        self.assertEqual(self.state(), before)
        return response

    def test_stale_fingerprint_shows_the_new_effect(self):
        stale = self.effect(self.head, 'all ACDBs', 'OPX-279', False).context['fingerprint']
        self.service(self.head, 'all DCDBs', 'OPX-002', False)
        response = self.refused('all ACDBs', 'OPX-279', False, fv.FORMULAS_CHANGED,
                                fingerprint=stale, reason='<script>alert(1)</script>')
        self.assertNotEqual(response.context['fingerprint'], stale)
        self.assertContains(response, escape('<script>alert(1)</script>'))
        self.assertNotContains(response, '<script>alert(1)</script>')

    def test_blank_reason(self):
        self.refused('all ACDBs', 'OPX-279', False, fg.REASON_NEEDED, reason='  ')

    def test_last_member(self):
        self.service(self.head, 'lightning arresters', 'OPX-175', False)
        self.as_(self.head)
        self.assertNotContains(self.client.get(group_url('lightning arresters')),
                               'data-fx="remove"')
        fingerprint = fv.live_fingerprint()
        self.refused('lightning arresters', 'OPX-176', False,
                     fg.LAST_MEMBER.format(group='lightning arresters'),
                     fingerprint=fingerprint)

    def test_all_modules_is_read_only(self):
        self.as_(self.head)
        page = self.client.get(group_url('all modules'))
        self.assertContains(page, 'data-fx="modules-read-only"')
        self.assertNotContains(page, 'data-fx="remove"')
        self.assertNotContains(page, 'data-fx="add-form"')
        self.refused('all modules', 'OPX-275', False, fg.MODULES_READ_ONLY,
                     fingerprint=fv.live_fingerprint())

    def test_counted_twice(self):
        # OPX-008 (an inverter) given the ACDBs' category, then put in "all ACDBs":
        # R20 would count it through both groups.
        BOQItemMaster.objects.filter(code='OPX-008').update(category=self.opx279.category)
        self.refused('all ACDBs', 'OPX-008', True, fg.TWICE_IN_GROUP.format(
            code='OPX-008', key='R20', other='all inverters'))

    def test_counted_twice_through_an_own_row(self):
        spec = RuleSpec(rule_id=1, target_id=9, summary='',
                        drivers=(DriverSpec(D(1), 'a', item_id=5),
                                 DriverSpec(D(1), 'g', group_id=7, member_ids=(5, 6))))
        self.assertEqual(fg._twice(spec), {(5, ('own', 7))})

    def test_a_loop(self):
        BOQItemMaster.objects.filter(code=R20).update(category=self.opx279.category)
        response = self.refused('all ACDBs', R20, True, 'This would make a loop')
        self.assertIn(R20, response.context['error'])

    def test_a_boq_that_would_stop_saving(self):
        big = BOQItemMaster.objects.create(code='OPX-901', description='Big ACDB', unit='Nos',
                                           category=self.opx279.category, project_type='OPEX',
                                           sort_order=99010, is_active=True)
        self._line(big.code, 30000000)
        response = self.refused('all ACDBs', 'OPX-901', True, "would stop FX-A's BOQ from saving")
        self.assertIn(fg.NOTHING_CHANGED, response.context['error'])

    def test_not_offered_outside_the_category(self):
        self.as_(self.head)
        page = self.client.get(group_url('all ACDBs'))
        offered = [c.code for c in page.context['candidates']]
        self.assertNotIn('OPX-008', offered)
        self.refused('all ACDBs', 'OPX-008', True, 'is not an active')

    def test_busy(self):
        fingerprint = self.effect(self.head, 'all ACDBs', 'OPX-279', False).context['fingerprint']
        busy = OperationalError('lock timeout')
        busy.__cause__ = _LockTimeout()
        before = self.state()
        with mock.patch.object(fv, '_lock_boqs', side_effect=busy):
            response = self.confirm(self.head, 'all ACDBs', 'OPX-279', False,
                                    fingerprint=fingerprint, reason='Keep this')
        self.assertEqual(response.context['error'], fv.BUSY)
        self.assertContains(response, 'Keep this')
        self.assertEqual(self.state(), before)


# ═════════════════════════════════════════════════════════════════════════════
# G5: an open formula review reloads after a group change
# ═════════════════════════════════════════════════════════════════════════════

class ReviewReloadTests(GroupBase):

    def test_the_review_is_stale_and_reloads(self):
        version = self.submitted(constant='0')
        data = self.review_values(self.head, version)
        self.service(self.head, 'all ACDBs', 'OPX-279', False)
        response = self.client.post(change_url(version), data)
        self.assertEqual(response.context['error'], fv.FORMULAS_CHANGED)
        self.assertNotEqual(response.context['fingerprint'], data['fingerprint'])
        version.refresh_from_db()
        self.assertEqual(version.status, FORMULA_VERSION_SUBMITTED)


# ═════════════════════════════════════════════════════════════════════════════
# G7: the catalogue's group question; G8: the gap note
# ═════════════════════════════════════════════════════════════════════════════

class CatalogueTests(DraftBase):

    def setUp(self):
        super().setUp()
        self.as_(self.head)

    def post_create(self, code='OPX-901', **fields):
        data = {'code': code, 'description': 'Test item', 'unit': 'Nos',
                'category': 'Inverter', 'is_active': 'on', 'sort_order': '99010'}
        data.update(fields)
        return self.client.post(CREATE, {k: v for k, v in data.items() if v is not None})

    def test_each_category_yes_no_and_unanswered(self):
        cases = {'Inverter': 'all inverters', 'DCDB': 'all DCDBs', 'ACDB': 'all ACDBs',
                 'MMS': 'all structures', 'Earthing': 'earthing electrodes'}
        for n, (category, group) in enumerate(cases.items()):
            with self.subTest(category=category):
                q = fg.QUESTIONS[category.lower()]
                response = self.post_create(f'OPX-9{n}0', category=category)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, escape(q.unanswered))
                self.assertFalse(BOQItemMaster.objects.filter(code=f'OPX-9{n}0').exists())

                response = self.post_create(f'OPX-9{n}1', category=category,
                                            sort_order=f'9{n}010', formula_group='no')
                self.assertEqual(response.status_code, 302)
                item = BOQItemMaster.objects.get(code=f'OPX-9{n}1')
                self.assertFalse(BOQItemGroupMember.objects.filter(item=item).exists())

                response = self.post_create(f'OPX-9{n}2', category=category,
                                            sort_order=f'9{n}020', formula_group='yes')
                self.assertEqual(response.status_code, 302)
                item = BOQItemMaster.objects.get(code=f'OPX-9{n}2')
                self.assertEqual(list(BOQItemGroupMember.objects.filter(item=item)
                                      .values_list('group__name', flat=True)), [group])
                log = ActivityLog.objects.filter(action_code=fg.ADDED_CODE,
                                                 entity_id=item.pk).get()
                self.assertIn(group, log.action)
                page = self.client.get(reverse('design_boq_catalogue'))
                self.assertContains(page, f'It is in “{group}”.')

    def test_the_questions_are_worded_as_ruled(self):
        self.assertEqual(fg.QUESTIONS['earthing'].label, 'Is this an earthing electrode?')
        mms = fg.QUESTIONS['mms']
        self.assertEqual(f'{mms.label} {mms.help}',
                         'Count this item with “all structures”? Mark complete will then '
                         'accept it. INC 2P doesn\'t know new structures, so tell the PMS team '
                         'before using it on a site.')
        response = self.post_create(category='MMS', unit='')
        self.assertContains(response, escape(mms.help))

    def test_an_error_keeps_the_answer(self):
        response = self.post_create(category='Inverter', unit='', formula_group='yes')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['form']['formula_group'].value(), 'yes')
        self.assertRegex(response.content.decode(), r'<input[^>]*value="yes"[^>]*checked')

    def test_another_category_asks_nothing(self):
        response = self.post_create(category='BOS')
        self.assertEqual(response.status_code, 302)
        self.assertFalse(BOQItemGroupMember.objects.filter(item__code='OPX-901').exists())

    def test_a_module_still_joins_by_itself(self):
        response = self.post_create('OPX-290', category='Module', description='Module 585 Wp',
                                    is_module='on', module_wp='585')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(list(BOQItemGroupMember.objects.filter(item__code='OPX-290')
                              .values_list('group__name', flat=True)), ['all modules'])

    def test_the_admin_form_asks_nothing(self):
        self.as_(self.admin_role)
        response = self.client.get(reverse('admin_boq_item_create'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'formula_group')
        self.assertNotContains(response, 'data-group-field')

    def test_the_question_is_only_for_the_publisher(self):
        self.head.is_active = False
        self.head.save()
        self.assertNotContains(self.client.get(CREATE), 'data-group-field')

    def test_g8_a_category_change_or_reactivation_says_so(self):
        acdb = BOQItemMaster.objects.get(code='OPX-279').category
        item = BOQItemMaster.objects.create(code='OPX-902', description='Spare ACDB',
                                            unit='Nos', category='BOS', project_type='OPEX',
                                            sort_order=99020, is_active=True)
        response = self.client.post(
            reverse('design_boq_catalogue_edit', kwargs={'item_id': item.pk}),
            {'description': 'Spare ACDB', 'unit': 'Nos', 'category': acdb,
             'is_active': 'on', 'sort_order': '99020'}, follow=True)
        url = f'{group_url("all ACDBs")}?add=OPX-902'
        self.assertContains(response, f'isn\'t in “all ACDBs”: <a href="{url}">Add to group</a>',
                            html=False)
        self.assertFalse(BOQItemGroupMember.objects.filter(item=item).exists())
        BOQItemMaster.objects.filter(pk=item.pk).update(is_active=False)
        response = self.client.post(
            reverse('design_boq_catalogue_toggle', kwargs={'item_id': item.pk}), follow=True)
        self.assertContains(response, 'activated. It is a')
        self.assertContains(response, url)
        self.assertFalse(BOQItemGroupMember.objects.filter(item=item).exists())


# ═════════════════════════════════════════════════════════════════════════════
# S1 and S2
# ═════════════════════════════════════════════════════════════════════════════

class MessageAndHistoryTests(DraftBase):

    def setUp(self):
        super().setUp()
        self.r20_sites()

    def test_s1_the_published_message_has_no_count(self):
        version = self.submitted(constant='0')
        with self.captureOnCommitCallbacks(execute=True):
            response = self.publish_review(self.head, version)
        page = self.client.get(response['Location'])
        shown = [str(m) for m in page.context['messages']]
        # DW-14E-2 (K1): then the link to Check open BOQs.
        self.assertEqual(shown, ['Published as version 2. Open BOQs change when they are '
                                 f'next saved. <a href="{CATCH_UP}">Check open BOQs</a>'])
        self.assertContains(page, f'<a href="{CATCH_UP}">Check open BOQs</a>', count=1)
        self.assertNotContains(page, 'open BOQ)')
        note = Notification.objects.filter(recipient=self.other,
                                           message__contains='published').get()
        self.assertTrue(note.message.endswith('Open BOQs change when they are next saved.'),
                        note.message)

    def test_s2_who_drafted_and_who_published(self):
        self.as_(self.designer)
        history = self.client.get(detail(R20)).context['history']
        self.assertEqual([h['who'] for h in history], [fp.STARTING_VERSION])
        version = self.submitted(constant='0')
        self.publish_review(self.head, version)
        own = fv.save_change(self.head.user, target=self.opx[R20],
                             definition=self.r20(constant='4'), reason='Back to 4')
        self.publish_review(self.head, own, reason='Back to 4')
        history = self.client.get(detail(R20)).context['history']
        self.assertEqual([h['who'] for h in history], [
            'Drafted and published by Fxhead',
            'Drafted by Fxdes · Published by Fxhead',
            'Starting version'])
        self.assertContains(self.client.get(detail(R20)),
                            'Drafted by Fxdes · Published by Fxhead')


# ═════════════════════════════════════════════════════════════════════════════
# Query counts
# ═════════════════════════════════════════════════════════════════════════════

class QueryCountTests(GroupBase):

    def count(self, call):
        with CaptureQueriesContext(connection) as ctx:
            response = call()
        return response, len(ctx.captured_queries)

    def test_pinned(self):
        got = {}
        self.as_(self.designer)
        self.client.get(group_url('all ACDBs'))          # warm the session
        _r, got['group_page'] = self.count(lambda: self.client.get(group_url('all ACDBs')))
        self.as_(self.head)
        self.client.get(group_url('all ACDBs'))
        response, got['effect'] = self.count(lambda: self.client.get(
            group_url('all ACDBs') + '?remove=OPX-279'))
        fingerprint = response.context['fingerprint']
        _r, got['confirm'] = self.count(lambda: self.client.post(group_url('all ACDBs'), {
            'action': 'remove', 'item': 'OPX-279', 'reason': 'x', 'fingerprint': fingerprint}))
        self.assertEqual(got, QUERIES)

    def test_the_effect_does_not_grow_with_the_boqs(self):
        self.as_(self.head)
        self.client.get(group_url('all ACDBs'))
        url = group_url('all ACDBs') + '?remove=OPX-279'
        _r, one = self.count(lambda: self.client.get(url))
        for n in range(5):
            site, _ = self._opex_site(f'FX-M{n}')
            self._line('OPX-279', 1, site=site)
        _r, six = self.count(lambda: self.client.get(url))
        self.assertEqual(one, six)
