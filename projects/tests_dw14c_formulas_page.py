"""
DW-14C — the Formulas page: see every formula, try it on a site, try a change and see its
effect. NOTHING ON THE PAGE IS SAVED.

Covered (T7): access and the links; all 40 formulas shown, the three locked ones read-only
and a forged post on one refused; the words of all 40 pinned; Try it equal to what a save
works out on DW-6's 25 real sheets; a site the user can't open refused by list and by
forged id; R20 without "+ 4" giving DW-14B's preview figures, with and without versions;
a new formula counting typed figures, an override kept and counted, a chain listed; every
refusal beside the form with the typed values kept; a plain designer's effect (totals,
own sites only, the "can't open" line, no other site's figure anywhere); no writes; the
live rules differing from the file; the C7 groups box; escaping; pinned query counts; the
placeholder key for Add a formula with no versions; the no-version fix in _propose (Q1).

RUNNER: manage.py test projects.tests_dw14c_formulas_page --settings=solarpms.test_settings
"""
import json
import re
from decimal import Decimal
from types import SimpleNamespace

from django.contrib.sessions.models import Session
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape

from . import formula_page as fp
from . import formula_versions as fv
from .boq_formulas import read_formula_rules, read_sheet, work_out_formulas
from .management.commands.load_formula_rules import DEFAULT_FILE, read_file
from .models import (
    ActivityLog, BOQ, BOQFormulaDriver, BOQFormulaRule, BOQFormulaVersion, BOQItem,
    BOQItemGroup, BOQItemGroupMember, BOQItemMaster, BOQLineOverride, BOQRecalculation,
    DESIGN_IN_DESIGN, Notification,
)
from .tests_b2c_rules import rules_data
from .tests_boq_formula_apply import _profile
from .tests_dw14b_formula_versions import VersionBase
from .tests_dw6_inc2p import BASELINE_FILE

D = Decimal
LIST = reverse('design_formulas')
ADD = reverse('design_formula_add')


def _body(response):
    """The page without its CSRF tokens, so a random token can't contain a figure."""
    return re.sub(r'name="csrfmiddlewaretoken" value="[^"]*"', '', response.content.decode())


def detail(code):
    return reverse('design_formula_detail', kwargs={'code': code})


#: The words of every rule in the DW-16 file (answer 4: ×, ÷, "rounded up"), as stored.
WORDS = {
    'R1': '= ESE lightning arresters (OPX-176) × 5, rounded up, at least 1',
    'R2a': '= m of 32/40 pipe × 0.1, rounded up, at least 1',
    'R2b': '= m of 32/40 pipe × 0.1, rounded up, at least 1',
    'R2c': '= m of 32/40 pipe × 0.1, rounded up, at least 1',
    'R3a': '= m of 50/63 pipe × 0.1, rounded up, at least 1',
    'R3b': '= m of 50/63 pipe × 0.1, rounded up, at least 1',
    'R3c': '= m of 50/63 pipe × 0.1, rounded up, at least 1',
    'R4a': '= m of 100 mm pipe × 0.1, rounded up, at least 1',
    'R4b': '= m of 100 mm pipe × 0.1, rounded up, at least 1',
    'R4c': '= m of 100 mm pipe × 0.1, rounded up, at least 1',
    'R5': '= m of 32/40 pipe ÷ 150, rounded up, at least 1',
    'R6': '= m of 50/63 pipe ÷ 150, rounded up, at least 1',
    'R7a': '= (packs of 40 mm saddles + packs of 63 mm saddles) × 2, rounded up, at least 1',
    'R7b': '= (packs of 40 mm saddles + packs of 63 mm saddles) × 2, rounded up, at least 1',
    'R8': '= all inverters × 5, rounded up, at least 1',
    'R9': '= m of GI strip ÷ 2, rounded up, at least 1',
    'R10a': '= earthing electrodes, rounded up, at least 1',
    'R10b': '= earthing electrodes, rounded up, at least 1',
    'R11': '= m of GI earthing strip (OPX-168), rounded up, at least 1',
    'R12': '= all modules × 2, rounded up, at least 1',
    'R13': '= all inverters, rounded up, at least 1',
    'R14': '= data loggers × 5, rounded up, at least 1',
    'R15': '= 1, a fixed figure',
    'R16': '= (m of 32 mm flexible conduit + m of DC red cable) ÷ 150, rounded up, at least 1',
    'R17': '= packs of 250 mm ties, rounded up, at least 1',
    'R18a': '= 1, a fixed figure', 'R18b': '= 16, a fixed figure', 'R18c': '= 1, a fixed figure',
    'R18d': '= 1, a fixed figure', 'R18e': '= 1, a fixed figure', 'R18f': '= 1, a fixed figure',
    'R19': '= m of trench ÷ 5, rounded up, at least 1',
    'R20': '= (all inverters + all DCDBs + all ACDBs) × 4 + 4, rounded up, at least 1',
    'R21a': '= all inverters, rounded up, at least 1',
    'R21b': '= all inverters, rounded up, at least 1',
    'R22': '= fire extinguishers × 2, rounded up, at least 1',
    'R23': '= fire extinguishers, rounded up, at least 1',
    # DW-14D (L12): "number on the … line" and "module wattage", in the page's words only.
    'R24': '= number on the Tin Shade line × module wattage ÷ 1000, exact to 0.01',
    'R25': '= number on the Ballast line × module wattage ÷ 1000, exact to 0.01',
    'INC2P': ('= (all modules − 3P structures − Other structures − Ballast − Tin Shade) × '
              'module wattage ÷ 1000, exact to 0.01, below 0 set to 0 with a warning, checked '
              'against 25 structure lines'),
}


class PageBase(VersionBase):
    """The DW-16 rules loaded (production: no versions), two designers' sites and the
    users the access rules name."""

    def setUp(self):
        super().setUp()
        self.other = _profile('fxother', 'Design')
        self.scm = _profile('fxscm', 'SCM')
        self.finance = _profile('fxfin', 'Finance')
        self.se = _profile('fxse', 'Site Engineer')
        # FX-A is self.designer's; FX-B another designer's, which self.designer can't open.
        self.site_b, _ = self._opex_site('FX-B')
        self.site_b.assigned_design = self.other
        self.site_b.save()

    def as_(self, profile):
        self.client.force_login(profile.user)

    def rule_entry(self, code):
        return fv.rule_to_entry(BOQFormulaRule.objects.get(target__code=code, is_active=True))

    def form_data(self, code=None, entry=None, rows=None, **fields):
        """POST data for the change form: the stored formula as stored, then `rows`
        [(ref, number)] and `fields` replacing what is given."""
        form = fp.form_from_entry(entry or self.rule_entry(code)) if (code or entry) \
            else fp.blank_form()
        data = {'ref': [r.ref for r in form.rows], 'number': [r.number for r in form.rows],
                'multiplier': form.multiplier, 'divisor': form.divisor,
                'constant': form.constant, 'rounding': form.rounding, 'do': 'work'}
        if form.floor:
            data['floor'] = '1'
        if rows is not None:
            data['ref'] = [r for r, _n in rows]
            data['number'] = [n for _r, n in rows]
        data.update(fields)
        return data

    def r20_sites(self):
        """FX-A (self.designer's): 1 inverter, R20 at 8. FX-B (another designer's): 123
        inverters, R20 at 496 — figures that appear nowhere else on the page."""
        self._line('OPX-008', 1)
        self._line('OPX-194', 8)
        self._line('OPX-008', 123, site=self.site_b)
        self._line('OPX-194', 496, site=self.site_b)

    def tables(self):
        """Every row count the page must leave alone, and the logged-in session's data."""
        session = Session.objects.get(session_key=self.client.session.session_key)
        return (BOQFormulaRule.objects.count(), BOQFormulaDriver.objects.count(),
                BOQFormulaVersion.objects.count(), BOQItemGroup.objects.count(),
                BOQItemGroupMember.objects.count(), BOQItem.objects.count(),
                list(BOQItem.objects.order_by('pk').values_list('pk', 'boq_quantity')),
                BOQLineOverride.objects.count(), BOQRecalculation.objects.count(),
                ActivityLog.objects.count(), Notification.objects.count(),
                BOQItemMaster.objects.count(), session.get_decoded())


# ═════════════════════════════════════════════════════════════════════════════
# Access and links (C1)
# ═════════════════════════════════════════════════════════════════════════════

class AccessTests(PageBase):

    def test_design_users_open_it(self):
        for who in (self.designer, self.qc, self.head):
            self.as_(who)
            for url in (LIST, detail('OPX-194'), ADD):
                self.assertEqual(self.client.get(url).status_code, 200, (who, url))

    def test_everyone_else_is_refused(self):
        for who in (self.pm, self.scm, self.finance, self.admin_role, self.se):
            self.as_(who)
            for url in (LIST, detail('OPX-194'), ADD):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 403, (who, url))
                self.assertEqual(response.content.decode(), fp.NOT_A_DESIGN_USER)
            self.assertEqual(self.client.post(detail('OPX-194'),
                                              self.form_data('OPX-194')).status_code, 403)

    def test_logged_out_goes_to_login(self):
        self.client.logout()
        response = self.client.get(LIST)
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response['Location'])

    def test_the_links_follow_the_gate(self):
        link = f'href="{LIST}"'
        self.as_(self.designer)
        self.assertContains(self.client.get(reverse('dashboard_design')), link)
        self.assertContains(self.client.get(reverse('design_my_sites')), link)
        self.as_(self.head)
        self.assertContains(self.client.get(reverse('design_boq_catalogue')), link)
        for who in (self.pm, self.scm):
            self.as_(who)
            self.assertNotContains(self.client.get(reverse('design_my_sites')), link)

    def test_a_list_post_is_not_allowed(self):
        self.as_(self.head)
        self.assertEqual(self.client.post(LIST, {}).status_code, 405)


# ═════════════════════════════════════════════════════════════════════════════
# The list, the words and the locked formulas
# ═════════════════════════════════════════════════════════════════════════════

class ListTests(PageBase):

    def test_all_forty_show_with_their_words(self):
        self.as_(self.designer)
        body = self.client.get(LIST).content.decode()
        _groups, rules, _sha = read_file(DEFAULT_FILE)
        self.assertEqual(len(rules), 40)
        for r in rules:
            self.assertIn(r['target'], body)
            response = self.client.get(detail(r['target']))
            self.assertEqual(response.status_code, 200, r['key'])
            self.assertEqual(response.context['formula'].words, WORDS[r['key']], r['key'])
            self.assertContains(response, WORDS[r['key']])

    def test_the_words_function_on_all_forty(self):
        _groups, rules, _sha = read_file(DEFAULT_FILE)
        self.assertEqual({r['key']: fp.formula_words(r, {}) for r in rules}, WORDS)

    def test_r20_is_shown_as_stored_not_rewritten(self):
        self.assertEqual(fp.formula_words(self.rule_entry('OPX-194'), {}), WORDS['R20'])
        form = fp.form_from_entry(self.rule_entry('OPX-194'))
        self.assertEqual((form.multiplier, form.divisor, form.constant), ('4', '1', '4'))
        self.assertEqual([r.number for r in form.rows], ['1', '1', '1'])

    def test_search_by_name_or_code(self):
        self.as_(self.designer)
        response = self.client.get(LIST + '?q=opx-194')
        self.assertEqual([f.target.code for f in response.context['formulas']], ['OPX-194'])
        BOQItemMaster.objects.filter(code='OPX-194').update(description='Fasteners for ACDB')
        response = self.client.get(LIST + '?q=FASTENERS')
        self.assertEqual([f.target.code for f in response.context['formulas']], ['OPX-194'])
        response = self.client.get(LIST + '?q=nothing-like-this')
        self.assertContains(response, 'No formula matches')

    def test_the_three_locked_ones_are_shown_locked_with_no_form(self):
        self.as_(self.head)
        for code in ('OPX-203', 'OPX-204', 'OPX-205'):
            response = self.client.get(detail(code))
            self.assertTrue(response.context['formula'].locked)
            self.assertContains(response, 'Locked')
            self.assertContains(response, fp.LOCKED_NOTE)
            self.assertNotContains(response, 'data-fx="change-form"')
        self.assertFalse(next(f for f in fp.live_formulas({}, False)
                              if f.target.code == 'OPX-194').locked)

    def test_a_forged_post_on_a_locked_one_is_refused(self):
        self.as_(self.head)
        data = self.form_data(rows=[('g:all modules', '1')], multiplier='1', divisor='1000',
                              constant='0', rounding='none', do='effect')
        response = self.client.post(detail('OPX-203'), data)
        self.assertContains(response, fp.LOCKED_NOTE)
        self.assertNotContains(response, 'data-fx="new-formula"')
        self.assertNotIn('effect', response.context)


# ═════════════════════════════════════════════════════════════════════════════
# Try it on a site (C4)
# ═════════════════════════════════════════════════════════════════════════════

class TryItTests(PageBase):

    def test_equals_what_a_save_works_out_on_the_25_real_sheets(self):
        sheets = json.loads(BASELINE_FILE.read_text(encoding='utf-8'))['sheets']
        self.assertEqual(len(sheets), 25)
        for sheet in sheets:
            for code in list(sheet['quantities']) + list(sheet['overrides']):
                BOQItemMaster.objects.get_or_create(code=code, defaults={
                    'description': f'{code} item', 'unit': 'Nos', 'project_type': 'OPEX',
                    'category': 'Other', 'sort_order': 9000})
        prepared = read_formula_rules('OPEX')
        checked = 0
        for n, sheet in enumerate(sheets):
            site, _ = self._opex_site(f'FX-S{n:02d}')
            for code, qty in sheet['quantities'].items():
                if code not in sheet['overrides']:
                    self._line(code, qty, site=site)
            for code, qty in sheet['overrides'].items():
                line = self._line(code, qty, site=site)
                BOQLineOverride.objects.create(line=line, note='by hand', set_by=self.designer)
            rows = read_sheet(site.boq)
            saved, _actions = work_out_formulas(rows, prepared)     # the save's own decision
            for rule in prepared.rules.rules:
                got = fp.figure_on(rows, prepared.rules, rule.target_id)
                self.assertEqual(got.computed, saved[rule.target_id].computed, (n, rule.target_code))
                if not saved[rule.target_id].overridden:
                    self.assertEqual(got.working, saved[rule.target_id].explanation)
                checked += 1
        self.assertEqual(checked, 25 * 40)

    def test_the_page_shows_the_site_figure_and_the_boq_line(self):
        self._line('OPX-008', 2)
        line = self._line('OPX-194', 9)
        BOQLineOverride.objects.create(line=line, note='one ACDB only', set_by=self.designer)
        self.as_(self.designer)
        response = self.client.get(detail('OPX-194') + '?site=FX-A')
        self.assertEqual(response.context['now'].computed, D('12'))
        self.assertContains(response, 'The formula gives <strong>12 Nos</strong>', html=False)
        self.assertContains(response, 'Note: one ACDB only')

    def test_use_other_quantities(self):
        self._line('OPX-008', 2)
        self.as_(self.designer)
        data = self.form_data('OPX-194', site='FX-A', use_own='1', **{'q_OPX-008': '5'})
        response = self.client.post(detail('OPX-194'), data)
        self.assertEqual(response.context['now'].computed, D('24'))     # 5 x 4 + 4
        self.assertEqual(response.context['after'].computed, D('24'))
        data['q_OPX-008'] = '-2'
        response = self.client.post(detail('OPX-194'), data)
        self.assertEqual(response.context['typed_errors'], {'OPX-008': fp.NOT_NEGATIVE})

    def test_a_site_the_user_cant_open_is_refused_by_list_and_by_forged_id(self):
        self._boq()                                  # FX-A: an open BOQ of the designer's
        self._line('OPX-008', 123, site=self.site_b)
        self.as_(self.designer)
        response = self.client.get(detail('OPX-194'))
        self.assertEqual([s[1] for s in response.context['sites']], ['FX-A'])
        for url, data in ((detail('OPX-194') + '?site=FX-B', None),
                          (detail('OPX-194') + '?site=NO-SUCH', None),
                          (detail('OPX-194'), self.form_data('OPX-194', site='FX-B'))):
            response = (self.client.post(url, data) if data else self.client.get(url))
            self.assertContains(response, fp.PICK_SITE)
            self.assertIsNone(response.context['site'])
            self.assertNotIn('now', response.context)
            self.assertNotIn('123', _body(response))
        self.as_(self.head)
        response = self.client.get(detail('OPX-194') + '?site=FX-B')
        self.assertEqual(response.context['now'].computed, D('496'))


# ═════════════════════════════════════════════════════════════════════════════
# Try a change and its effect (C5, T7)
# ═════════════════════════════════════════════════════════════════════════════

class EffectTests(PageBase):

    def effect_of(self, who, code, **fields):
        self.as_(who)
        response = self.client.post(detail(code), self.form_data(code, do='effect', **fields))
        self.assertEqual(response.status_code, 200)
        return response

    def test_r20_without_plus_4_matches_dw14b_with_and_without_versions(self):
        self.r20_sites()
        self._line('OPX-194', 4, site=self._opex_site('FX-C')[0])   # no drivers: falls to 0
        without = self.effect_of(self.head, 'OPX-194', constant='0').context['effect']
        self.assertEqual((without.open_boqs, without.changed, without.to_zero), (3, 3, 1))
        self.start()
        with_versions = self.effect_of(self.head, 'OPX-194', constant='0').context['effect']
        self.assertEqual(without, with_versions)
        items = fp.catalogue()
        preview = fv.preview_version(self.draft('R20', constant='0'))
        self.assertEqual(preview.problems, [])
        self.assertEqual(fp.shape_effect(preview, None, items), with_versions)

    def test_no_versions_replaces_the_old_rule_rather_than_adding_one(self):
        # Q1: with no versions the formula's own rule is skipped by the one-rule check and
        # replaced in the proposed set; a different key on the same item is still refused.
        target = BOQItemMaster.objects.get(code='OPX-194')
        entry = {**self.rule_entry('OPX-194'), 'key': 'R20', 'excel': fv.NO_EXCEL}
        self.assertIn('already has an active rule', ' '.join(
            fv.try_formula(entry, key='R20', target=target).problems))
        proposal = fv.try_formula(entry, key='R20', target=target, own_rule_key='R20')
        self.assertEqual(proposal.problems, [])
        self.assertEqual(len([r for r in proposal.proposed.rules if r.target_id == target.pk]), 1)
        other = fv.try_formula({**entry, 'key': fp.PLACEHOLDER_KEY}, key=fp.PLACEHOLDER_KEY,
                               target=target, own_rule_key='R20')
        self.assertIn('already has an active rule', ' '.join(other.problems))

    def test_a_plain_designer_sees_totals_and_only_their_own_sites(self):
        self.r20_sites()
        response = self.effect_of(self.designer, 'OPX-194', constant='0')
        effect = response.context['effect']
        self.assertEqual((effect.open_boqs, effect.changed, effect.down), (2, 2, 2))
        self.assertEqual([c.site for c in effect.biggest], ['FX-A'])
        self.assertEqual(effect.hidden_sites, 1)
        self.assertContains(response, "and 1 on sites you can't open")
        body = _body(response)
        for figure in ('496', '492', '123', 'FX-B'):
            self.assertNotIn(figure, body)
        head = self.effect_of(self.head, 'OPX-194', constant='0')
        self.assertEqual([c.site for c in head.context['effect'].biggest], ['FX-A', 'FX-B'])
        self.assertContains(head, '492')
        self.assertNotContains(head, "sites you can't open")

    def test_a_failing_site_is_named_without_a_figure(self):
        self.r20_sites()
        response = self.effect_of(self.designer, 'OPX-194', multiplier='999999.999999')
        effect = response.context['effect']
        self.assertEqual(effect.failures, 1)                     # FX-B's figure overflows
        self.assertEqual(effect.failure_rows, [])
        self.assertEqual(effect.hidden_failures, 1)
        self.assertContains(response, "And 1 on sites you can't open.")
        self.assertNotContains(response, 'FX-B')
        head = self.effect_of(self.head, 'OPX-194', multiplier='999999.999999')
        self.assertEqual(head.context['effect'].failure_rows, [('FX-B', fp.TOO_LARGE_AT_SITE)])

    def test_a_new_formula_counts_the_typed_figures(self):
        self._line('OPX-008', 1)
        self._line('OPX-144', 7)
        self.as_(self.designer)
        data = self.form_data(rows=[('g:all inverters', '1')], item='OPX-144', do='effect')
        response = self.client.post(ADD, data)
        effect = response.context['effect']
        self.assertEqual(effect.typed, 1)
        self.assertEqual(effect.typed_rows, [('FX-A', 'OPX-144', D(7), D(1))])
        self.assertContains(response, 'Typed quantities that would be replaced')

    def test_an_override_is_kept_and_counted(self):
        self._line('OPX-008', 1)
        line = self._line('OPX-198', 9)
        BOQLineOverride.objects.create(line=line, note='combined', set_by=self.designer)
        effect = self.effect_of(self.designer, 'OPX-198', multiplier='3').context['effect']
        self.assertEqual(effect.overrides_kept, 1)
        self.assertEqual(effect.override_rows, [('FX-A', 'OPX-198', D(9), D(3))])
        self.assertEqual(effect.changed, 0)                      # the override holds

    def test_a_chain_lists_the_items_that_follow(self):
        self._line('OPX-008', 2)
        effect = self.effect_of(self.designer, 'OPX-184', multiplier='2').context['effect']
        self.assertEqual([code for code, _name in effect.chain], ['OPX-185'])

    def test_a_changed_formula_opens_with_the_items_description(self):
        self.as_(self.designer)
        BOQItemMaster.objects.filter(code='OPX-194').update(description='Fasteners for mounting')
        self._line('OPX-008', 1)
        response = self.client.post(detail('OPX-194'), self.form_data(
            'OPX-194', constant='0', site='FX-A'))
        self.assertTrue(response.context['after'].working.startswith('Fasteners for mounting:'))
        response = self.client.post(detail('OPX-194'), self.form_data('OPX-194', site='FX-A'))
        self.assertTrue(response.context['after'].working.startswith(
            '4 fasteners per inverter, DCDB and ACDB, plus 4:'))


# ═════════════════════════════════════════════════════════════════════════════
# The stored shape: every changeable formula posts back unchanged (C6, answer 2)
# ═════════════════════════════════════════════════════════════════════════════

class RoundTripTests(PageBase):

    def test_the_37_changeable_formulas_post_back_unchanged(self):
        items, groups = fp.catalogue(), fp.read_groups()
        formulas = [f for f in fp.live_formulas({}, False) if not f.locked]
        self.assertEqual(len(formulas), 37)
        for f in formulas:
            data = self.form_data(entry=f.entry)
            form = fp.read_form(_QueryDict(data))
            choices = fp.ref_choices(items, groups, f.target, f.entry)
            entry = fp.build_entry(form, target=f.target, key=f.check_key, stored_entry=f.entry,
                                   choices=choices, items=items, groups=groups)
            self.assertIsNotNone(entry, (f.check_key, form.errors, [r.error for r in form.rows]))
            self.assertTrue(fv._same_formula(entry, f.entry), f.check_key)
            self.assertEqual(entry['summary'], f.entry['summary'])
            self.assertEqual([d['label'] for d in entry['drivers']],
                             [d['label'] for d in f.entry['drivers']])

    def test_a_new_item_row_is_named_by_description_and_code(self):
        BOQItemMaster.objects.filter(code='OPX-144').update(
            description='40mm flexible conduit, heavy duty, UV stabilised, black')
        items, groups = fp.catalogue(), fp.read_groups()
        target = items['OPX-194']
        stored = self.rule_entry('OPX-194')
        data = self.form_data('OPX-194')
        data['ref'].append('i:OPX-144')
        data['number'].append('1')
        entry = fp.build_entry(fp.read_form(_QueryDict(data)), target=target, key='R20',
                               stored_entry=stored, choices=fp.ref_choices(items, groups, target, stored),
                               items=items, groups=groups)
        new = entry['drivers'][-1]
        self.assertEqual(new['label'], fp.item_label('OPX-144', items['OPX-144'].description))
        self.assertTrue(new['label'].endswith(' (OPX-144)'))
        self.assertLessEqual(len(new['label']), fp.LABEL_MAX)
        self.assertIn('all inverters', fp.formula_words(entry, {}))
        self.assertEqual(entry['summary'], fp.new_summary(target.description))


class _QueryDict(dict):
    """A dict with QueryDict's getlist(), for read_form() outside a request."""

    def getlist(self, key):
        value = self.get(key, [])
        return value if isinstance(value, list) else [value]


# ═════════════════════════════════════════════════════════════════════════════
# Refusals beside the form, typed values kept
# ═════════════════════════════════════════════════════════════════════════════

class RefusalTests(PageBase):

    def post(self, code, **kwargs):
        self.as_(self.designer)
        before = self.tables()
        response = self.client.post(detail(code), self.form_data(code, **kwargs))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'data-fx="new-formula"')
        self.assertEqual(self.tables(), before)
        return response

    R20_ROWS = [('g:all inverters', '1'), ('g:all DCDBs', '1'), ('g:all ACDBs', '1')]

    def test_negative_beside_its_row_other_entries_kept(self):
        response = self.post('OPX-194', rows=[('g:all inverters', '1'), ('g:all DCDBs', '-1')],
                             multiplier='4', constant='4')
        self.assertContains(response, fp.NOT_NEGATIVE)
        self.assertContains(response, 'value="-1"')
        self.assertContains(response, 'name="multiplier" value="4"')
        self.assertEqual([r.error for r in response.context['form'].rows], ['', fp.NOT_NEGATIVE])

    def test_negative_multiplier_and_then_add(self):
        response = self.post('OPX-194', multiplier='-4', constant='-1')
        self.assertEqual(response.context['form'].errors,
                         {'multiplier': fp.NOT_NEGATIVE, 'constant': fp.NOT_NEGATIVE})

    def test_zero_divisor(self):
        response = self.post('OPX-194', divisor='0')
        self.assertEqual(response.context['form'].errors, {'divisor': fp.DIVISOR_ABOVE_ZERO})
        self.assertContains(response, 'name="divisor" value="0"')

    def test_blank_number(self):
        response = self.post('OPX-194', rows=[('g:all inverters', '')])
        self.assertEqual(response.context['form'].rows[0].error, fp.ENTER_NUMBER)
        response = self.post('OPX-194', multiplier='')
        self.assertEqual(response.context['form'].errors, {'multiplier': fp.ENTER_NUMBER})

    def test_same_item_twice(self):
        response = self.post('OPX-194', rows=self.R20_ROWS + [('g:all inverters', '2')])
        self.assertEqual(response.context['form'].rows[3].error,
                         fp.ALREADY_IN.format(name='all inverters'))

    def test_a_loop(self):
        # R14 (OPX-185) reads OPX-184; R13 reading OPX-185 would be a loop.
        response = self.post('OPX-184', rows=[('i:OPX-185', '1')])
        self.assertTrue(response.context['problems'][0].startswith('This would make a loop:'))
        self.assertContains(response, 'OPX-184')

    def test_its_own_item(self):
        response = self.post('OPX-184', rows=[('i:OPX-184', '1')])
        self.assertEqual(response.context['form'].rows[0].error, fp.OWN_ITEM)

    def test_the_accb_item_as_a_driver(self):
        response = self.post('OPX-194', rows=self.R20_ROWS + [('i:OPX-273', '1')])
        self.assertEqual(response.context['form'].rows[3].error,
                         fp.ACCB_DRIVER.format(code='OPX-273'))
        self.assertNotIn('i:OPX-273', response.context['ref_names'])

    def test_an_unknown_or_retired_item(self):
        BOQItemMaster.objects.filter(code='OPX-144').update(is_active=False)
        for ref in ('i:NO-SUCH', 'i:OPX-144', 'g:no such group'):
            response = self.post('OPX-194', rows=[(ref, '1')])
            self.assertEqual(response.context['form'].rows[0].error, fp.PICK_REF)
            self.assertContains(response, f'value="{ref}" selected')

    def test_too_many_decimals(self):
        response = self.post('OPX-194', multiplier='0.1234567', constant='0.12345')
        self.assertEqual(response.context['form'].errors, {
            'multiplier': 'Use at most 6 decimal places.',
            'constant': 'Use at most 4 decimal places.'})

    def test_nothing_to_add(self):
        response = self.post('OPX-186', rows=[], constant='0')
        self.assertEqual(response.context['form'].errors, {'form': fp.NOTHING_TO_ADD})

    def test_add_a_formula_refuses_module_mandatory_accb_and_taken_targets(self):
        BOQItemMaster.objects.filter(code='OPX-001').update(is_module=True)
        BOQItemMaster.objects.filter(code='OPX-144').update(is_mandatory=True)
        self.as_(self.designer)
        cases = {'OPX-001': fp.MODULE_TARGET,
                 'OPX-144': fp.MANDATORY_TARGET.format(code='OPX-144'),
                 'OPX-273': fp.ACCB_TARGET.format(code='OPX-273'),
                 'OPX-194': fp.HAS_FORMULA.format(code='OPX-194'),
                 'NO-SUCH': fp.PICK_ITEM}
        before = self.tables()
        for code, words in cases.items():
            response = self.client.post(ADD, self.form_data(rows=[('g:all inverters', '1')],
                                                            item=code))
            self.assertContains(response, escape(words))
            self.assertNotContains(response, 'data-fx="new-formula"')
        candidates = {m.code for m in self.client.get(ADD).context['candidates']}
        self.assertFalse(candidates & set(cases))
        self.assertEqual(self.tables(), before)

    def test_double_count_warnings(self):
        response = self.client_post_ok('OPX-194', rows=self.R20_ROWS + [('i:OPX-040', '1')])
        self.assertIn(fp.COUNTED_TWICE_ITEM.format(code='OPX-040', group='all ACDBs'),
                      response.context['form'].warnings)
        BOQItemGroupMember.objects.create(group=BOQItemGroup.objects.get(name='all DCDBs'),
                                          item=BOQItemMaster.objects.get(code='OPX-008'))
        response = self.client_post_ok('OPX-194', rows=self.R20_ROWS)
        self.assertIn(fp.COUNTED_TWICE_GROUPS.format(a='all DCDBs', b='all inverters',
                                                     codes='OPX-008'),
                      response.context['form'].warnings)

    def client_post_ok(self, code, **kwargs):
        self.as_(self.designer)
        response = self.client.post(detail(code), self.form_data(code, **kwargs))
        self.assertContains(response, 'data-fx="new-formula"')       # a warning, not a refusal
        return response


# ═════════════════════════════════════════════════════════════════════════════
# Nothing is written (C3)
# ═════════════════════════════════════════════════════════════════════════════

class NoWriteTests(PageBase):

    def test_every_action_writes_nothing(self):
        self.r20_sites()
        for versions in (False, True):
            if versions:
                self.start()
            for who in (self.designer, self.head):
                self.as_(who)
                before = self.tables()
                self.client.get(LIST + '?q=fast')
                self.client.get(detail('OPX-194') + '?site=FX-A')
                self.client.get(detail('OPX-203'))
                self.client.get(ADD + '?item=OPX-144&site=FX-A')
                for do in ('work', 'effect'):
                    self.client.post(detail('OPX-194'), self.form_data(
                        'OPX-194', constant='0', site='FX-A', do=do, use_own='1',
                        **{'q_OPX-008': '3'}))
                    self.client.post(ADD, self.form_data(rows=[('g:all inverters', '1')],
                                                         item='OPX-144', do=do))
                self.client.post(detail('OPX-194'), self.form_data('OPX-194', divisor='0'))
                self.client.post(detail('OPX-203'), self.form_data(
                    rows=[('g:all modules', '1')], do='effect'))
                self.assertEqual(self.tables(), before, (versions, who))


# ═════════════════════════════════════════════════════════════════════════════
# Versions, keys and history (C9, C11), and the placeholder key
# ═════════════════════════════════════════════════════════════════════════════

class KeyAndHistoryTests(PageBase):

    def test_without_versions_keys_come_from_the_file_and_history_waits(self):
        self.as_(self.designer)
        response = self.client.get(detail('OPX-194'))
        self.assertEqual(response.context['formula'].shown_key, 'R20')
        self.assertContains(response, fp.NO_HISTORY)

    def test_with_versions_the_history_lists_published_versions(self):
        self.start()
        self.publish(self.draft('R20', constant='0'), reason='Praveen: no spare 4')
        self.as_(self.designer)
        response = self.client.get(detail('OPX-194'))
        history = response.context['history']
        self.assertEqual([v['number'] for v in history], [2, 1])
        self.assertEqual(history[0]['words'],
                         '= (all inverters + all DCDBs + all ACDBs) × 4, rounded up, at least 1')
        self.assertContains(response, 'Praveen: no spare 4')
        self.assertEqual(response.context['formula'].words, history[0]['words'])

    def test_live_rules_differing_from_the_file_show_without_that_key(self):
        data = rules_data()
        next(r for r in data['rules'] if r['key'] == 'R20')['constant'] = '0'
        self.load('--apply', path=self.write_rules(data))
        self.as_(self.designer)
        response = self.client.get(LIST)
        self.assertEqual(response.status_code, 200)
        keys = {f.target.code: f.shown_key for f in response.context['formulas']}
        self.assertIsNone(keys['OPX-194'])
        self.assertEqual(keys['OPX-089'], 'R1')
        response = self.client.get(detail('OPX-194'))
        self.assertContains(response, 'differs from the rules file')
        self.assertNotContains(response, 'Key R20')
        self.r20_sites()
        response = self.client.post(detail('OPX-194'), self.form_data(
            'OPX-194', constant='4', site='FX-A'))
        self.assertEqual(response.context['problems'], [])
        self.assertEqual(response.context['after'].computed, D('8'))

    def test_add_a_formula_with_no_versions_uses_a_placeholder_never_shown(self):
        self.assertEqual(fv.next_free_key(), 'R1')         # why the placeholder exists
        self.assertEqual(fp.new_formula_keys(BOQItemMaster.objects.get(code='OPX-144')),
                         (fp.PLACEHOLDER_KEY, None))
        self._line('OPX-008', 2)
        self.as_(self.designer)
        response = self.client.post(ADD, self.form_data(
            rows=[('g:all inverters', '2')], item='OPX-144', site='FX-A', do='effect'))
        self.assertEqual(response.context['problems'], [])
        self.assertEqual(response.context['after'].computed, D('4'))
        body = response.content.decode()
        self.assertNotIn(fp.PLACEHOLDER_KEY, body)
        self.assertNotIn('Key R1', body)
        self.assertEqual(fp.plain_problem(f'{fp.PLACEHOLDER_KEY}: the target OPX-144 is retired.',
                                          fp.PLACEHOLDER_KEY), 'the target OPX-144 is retired.')

    def test_add_a_formula_with_versions_works_too(self):
        self.start()
        self.as_(self.designer)
        response = self.client.post(ADD, self.form_data(
            rows=[('g:all inverters', '2')], item='OPX-144', do='effect'))
        self.assertEqual(response.context['problems'], [])
        self.assertNotContains(response, fp.PLACEHOLDER_KEY)


# ═════════════════════════════════════════════════════════════════════════════
# Groups (C7), where it's used (C8), escaping
# ═════════════════════════════════════════════════════════════════════════════

class GroupAndUsageTests(PageBase):

    def test_the_head_sees_everything_in_its_group(self):
        self.as_(self.head)
        response = self.client.get(LIST)
        self.assertEqual(response.context['group_gaps'], [])
        self.assertContains(response, fp.ALL_IN_GROUP)

    def test_an_acdb_added_outside_the_group_is_listed_for_the_head_only(self):
        category = BOQItemMaster.objects.get(code='OPX-040').category
        BOQItemMaster.objects.create(code='OPX-901', description='100 kW ACDB', unit='Nos',
                                     category=category, project_type='OPEX', sort_order=901)
        self.as_(self.head)
        response = self.client.get(LIST)
        self.assertEqual(response.context['group_gaps'],
                         [('OPX-901', '100 kW ACDB', category, 'all ACDBs')])
        self.assertContains(response, 'OPX-901 100 kW ACDB')
        for who in (self.designer, self.qc):
            self.as_(who)
            response = self.client.get(LIST)
            self.assertNotContains(response, 'data-fx="group-gaps"')
            self.assertNotContains(response, 'OPX-901 100 kW ACDB')

    def test_groups_that_share_a_category_are_not_checked(self):
        items = {c: SimpleNamespace(code=c, category=cat, is_active=True, description=c)
                 for c, cat in [('E1', 'Earthing'), ('L1', 'Earthing'), ('S1', 'Earthing'),
                                ('A1', 'ACDB'), ('A2', 'ACDB')]}
        groups = {'electrodes': fp.Group('electrodes', 'e', [('E1', '')]),
                  'arresters': fp.Group('arresters', 'l', [('L1', '')]),
                  'all ACDBs': fp.Group('all ACDBs', 'a', [('A1', '')])}
        self.assertEqual(fp.group_gaps(groups, items), [('A2', 'A2', 'ACDB', 'all ACDBs')])

    def test_a_groups_members_open_from_its_name(self):
        self.as_(self.designer)
        response = self.client.get(detail('OPX-194'))
        self.assertContains(response, '<summary>all ACDBs (28)</summary>', html=False)

    def test_where_its_used_counts_only(self):
        self._line('OPX-008', 1)
        self._line('OPX-194', 8)
        line = self._line('OPX-194', 20, site=self.site_b)
        BOQLineOverride.objects.create(line=line, note='by hand', set_by=self.other)
        self.as_(self.designer)
        usage = self.client.get(detail('OPX-194')).context['usage']
        self.assertEqual((usage.boqs, usage.overridden, usage.above, usage.below), (2, 1, 1, 0))

    def test_script_in_a_search_or_a_title_is_escaped(self):
        BOQItemMaster.objects.filter(code='OPX-194').update(
            description='<script>alert(1)</script> fasteners')
        self.as_(self.designer)
        for url in (LIST + '?q=<script>alert(2)</script>', detail('OPX-194'),
                    detail('OPX-194') + '?q=<script>alert(2)</script>&site=<script>x</script>'):
            body = self.client.get(url).content.decode()
            self.assertNotIn('<script>alert', body)
            self.assertNotIn('<script>x', body)
        self.assertIn('&lt;script&gt;alert(1)', body)


# ═════════════════════════════════════════════════════════════════════════════
# Query counts (P7): fixed, never per formula or per site
# ═════════════════════════════════════════════════════════════════════════════

class QueryCountTests(PageBase):

    def counts(self, who):
        self.as_(who)
        out = {}
        actions = {
            'list': lambda: self.client.get(LIST),
            'open': lambda: self.client.get(detail('OPX-194')),
            'site': lambda: self.client.get(detail('OPX-194') + '?site=FX-A'),
            'work': lambda: self.client.post(detail('OPX-194'), self.form_data(
                'OPX-194', constant='0', site='FX-A')),
            'effect': lambda: self.client.post(detail('OPX-194'), self.form_data(
                'OPX-194', constant='0', site='FX-A', do='effect')),
        }
        for name, action in actions.items():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(action().status_code, 200)
            out[name] = len(ctx.captured_queries)
        return out

    PINNED = {
        'designer': {'list': 15, 'open': 23, 'site': 24, 'work': 40, 'effect': 43},
        'head': {'list': 12, 'open': 19, 'site': 20, 'work': 36, 'effect': 39},
    }

    def test_pinned_and_flat_as_sites_and_formulas_grow(self):
        self.r20_sites()
        first = {'designer': self.counts(self.designer), 'head': self.counts(self.head)}
        self.assertEqual(first, self.PINNED)
        for n in range(4):
            site, _ = self._opex_site(f'FX-Q{n}', status=DESIGN_IN_DESIGN)
            self._line('OPX-008', n + 1, site=site)
            self._line('OPX-194', 9, site=site)
        data = rules_data()
        data['rules'].append({**next(r for r in data['rules'] if r['key'] == 'R13'),
                              'key': 'R26', 'target': 'OPX-144', 'unit': 'Meter'})
        self.load('--apply', path=self.write_rules(data))
        self.assertEqual({'designer': self.counts(self.designer),
                          'head': self.counts(self.head)}, first)
