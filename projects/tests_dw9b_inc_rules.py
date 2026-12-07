"""
DW-9B — INC rules by module wattage (DW-R17), the mandatory structure line (DW-R16) and the
mixed-wattage guard (DW-R19: G1-G3). Zuber's pre-flight answers Q1-Q8, 30 Nov 2026.

    OPX-204 INC Tin Shade = the number on the Tin Shade line (OPX-038) x module Wp / 1000
    OPX-205 INC Ballast   = the number on the Ballast line (OPX-037) x module Wp / 1000
    Mark complete needs a line with a quantity on one of the 33 MMS items ("all structures").
    A site that mixes module wattages warns (G2: on each INC line on the picker, correction
    screen and QC panel; once per site on the BOQ view and design groups), and Mark complete
    names each INC line still calculated until it is overridden (G3).

Covered: the file (R24/R25 and the new group; every other rule unchanged on DW-6's 25
anonymised real sheets); R24/R25 figures and wording; the loader on the production state
and a second --apply; apply_dw5_modules after the load; no_structure on Mark complete, the
group warnings and DW-7's Required column; group data version 4 and older snapshots; the
guard; query pins.
"""
import json
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from openpyxl import load_workbook

from .boq_formulas import (
    DRIVER_ROLE_SUM, ROUND_NONE, SITE_FACTOR_MODULE_WP, WARNING_MIXED_WATTAGE, evaluate,
    load_rules, mixed_wattage_calculated_lines, mixed_wattage_text, read_module_wattages,
    read_warning_rules, sheet_warnings, split_mixed,
)
from .design_boq_group_views import hydrate, snapshot_fingerprint, warning_lines
from .management.commands.load_formula_rules import (
    DEFAULT_FILE, _db_definition, _file_definition, parse_rules,
)
from .models import (
    BOQ_GAP_WORDS, BOQFormulaDriver, BOQFormulaRule, BOQItem, BOQItemGroupMember,
    BOQItemMaster, BOQLineOverride, DesignBOQGroup, DesignBOQGroupMembership,
    DesignBOQGroupSnapshot, DesignSettings, OVERRIDE_SET_AS_QC, STRUCTURE_GROUP_NAME,
)
from .tests_b2c_rules import B2cBase
from .tests_dw5_modules import REQUIRED_COL, WP, _client_login
from .tests_dw6_inc2p import BASELINE_FILE, DW6_FILE, PINS, DW6Base, QueryTests
from .views import BOQ_DOWNLOAD_SHEET

D = Decimal

DW5_FILE = Path(DEFAULT_FILE).parent / 'dw5_formula_rules_27nov.json'
#: DW-11 moved the loader's default to its own file (R1 driven by OPX-176 only). These tests
#: are about the DW-9B file, so they name it; tests_dw11_ese_earthing covers DW-11's.
DW9B_FILE = Path(DEFAULT_FILE).parent / 'dw9b_formula_rules_30nov.json'

#: The 33 MMS items of ruling DW-R16 (amended), written out so a change to the file's group
#: fails here.
STRUCTURES = ['OPX-%03d' % i for i in list(range(23, 39)) + list(range(220, 237))]
INC = ('OPX-203', 'OPX-204', 'OPX-205')
NO_STRUCTURE = 'no structure line (MMS) with a quantity'
MIXED_REFUSAL = 'Mixed module wattages: override each INC line with its per-wattage figure'


def parsed(path=DW9B_FILE):
    return parse_rules(Path(path).read_bytes())


def file_rule(key, path=DW9B_FILE):
    """One rule of the rules file, parsed (Decimals normalised)."""
    return next(r for r in parsed(path)[1] if r['key'] == key)


def file_group(name, path=DW9B_FILE):
    return next(g for g in parsed(path)[0] if g['name'] == name)


# ═════════════════════════════════════════════════════════════════════════════
# The file (R1)
# ═════════════════════════════════════════════════════════════════════════════

class FileTests(B2cBase):

    def test_the_default_has_moved_on_to_the_dw16_file(self):
        # DW-16 (T2): the default is DW-16's file (DW-11 and DW-12 moved it first); DW-9B's
        # stays for the record.
        self.assertEqual(Path(DEFAULT_FILE).name, 'dw16_formula_rules_7dec.json')
        self.assertTrue(DW9B_FILE.is_file())

    def test_it_is_the_dw6_file_with_r24_r25_and_all_structures(self):
        groups6, rules6 = parsed(DW6_FILE)
        groups9, rules9 = parsed()
        self.assertEqual(groups9[:-1], groups6)
        self.assertEqual(groups9[-1], {'name': STRUCTURE_GROUP_NAME, 'label': 'structure lines',
                                       'members': STRUCTURES})          # closed: no "open"
        changed = {r['key'] for r6, r in zip(rules6, rules9) if r6 != r}
        self.assertEqual(changed, {'R24', 'R25'})
        self.assertEqual([r['key'] for r in rules9], [r['key'] for r in rules6])
        self.assertEqual(file_rule('INC2P'), file_rule('INC2P', DW6_FILE))

    def test_r24_and_r25_are_the_number_on_the_line_times_wattage_over_1000(self):
        for key, item, line in (('R24', 'OPX-038', 'on the Tin Shade line'),
                                ('R25', 'OPX-037', 'on the Ballast line')):
            rule = file_rule(key)
            with self.subTest(key=key):
                self.assertEqual(
                    (rule['multiplier'], rule['divisor'], rule['constant'], rule['rounding'],
                     rule['floor_one_when_driven'], rule['site_factor'], rule['unit']),
                    (D(1), D(1000), D(0), ROUND_NONE, False, SITE_FACTOR_MODULE_WP, 'KWp'))
                self.assertNotIn('clamp_at_zero', rule)
                self.assertEqual(rule['drivers'], [{'item': item, 'unit': 'Nos', 'weight': D(1),
                                                    'label': line}])
                # A2: the line is named, never "structures" or "modules on".
                self.assertIn('the number on the', rule['summary'])
                self.assertNotIn('structure', rule['summary'].lower())


class UnchangedRulesTests(B2cBase):
    """Every rule but R24, R25 and INC2P gives exactly what it gave on 3c2b17f on DW-6's 25
    anonymised real sheets (the stored baseline), with the DW-9B file loaded."""

    def test_every_other_rule_is_unchanged_on_25_real_sheets(self):
        sheets = json.loads(BASELINE_FILE.read_text(encoding='utf-8'))['sheets']
        for sheet in sheets:
            for code in list(sheet['quantities']) + list(sheet['overrides']):
                BOQItemMaster.objects.get_or_create(code=code, defaults={
                    'description': f'{code} item', 'unit': 'Nos', 'project_type': 'OPEX',
                    'category': 'Other', 'sort_order': 9000})
        self.load('--apply', path=str(DW9B_FILE))
        rules = load_rules('OPEX')
        pk = {m.code: m.pk for m in BOQItemMaster.objects.all()}
        compared = 0
        for n, sheet in enumerate(sheets):
            got = evaluate({pk[c]: D(q) for c, q in sheet['quantities'].items()}, rules,
                           {pk[c]: D(q) for c, q in sheet['overrides'].items()})
            after = {rules.codes[i]: [str(r.quantity), str(r.computed), r.explanation,
                                      r.overridden] for i, r in got.items()}
            before = dict(sheet['before'])
            for code in INC:
                after.pop(code)
                before.pop(code, None)
            with self.subTest(sheet=n):
                self.assertEqual(after, before)
            compared += len(after)
        self.assertEqual(compared, 25 * 37)


class LoaderTests(B2cBase):
    """The loader on the production state (DW-5 loaded: no INC2P, R24/R25 at 0.64/0.62)."""

    def test_the_production_plan_then_apply_then_nothing_to_do(self):
        self.load('--apply', path=str(DW5_FILE))
        dry = self.load(path=str(DW9B_FILE))
        self.assertIn('Summary: rules same 37, replace 2, create 1; groups same 6, create 1',
                      dry)
        self.assertIn('create  all structures  (33 members)', dry)
        applied = self.load('--apply', path=str(DW9B_FILE))
        self.assertIn('Written: 1 group create, 2 replace, 1 create', applied)
        self.assertIn('Summary: rules same 40; groups same 7', self.load(path=str(DW9B_FILE)))
        for key in ('R24', 'R25', 'INC2P'):
            entry = file_rule(key)
            rule = (BOQFormulaRule.objects.filter(target__code=entry['target'], is_active=True)
                    .prefetch_related('drivers__item', 'drivers__group').get())
            with self.subTest(key=key):
                self.assertEqual(_db_definition(rule), _file_definition(entry))
        self.assertEqual(sorted(BOQItemGroupMember.objects.filter(
            group__name=STRUCTURE_GROUP_NAME).values_list('item__code', flat=True)), STRUCTURES)


class RerunSafetyTests(B2cBase):
    """R2 (Zuber, Q5): apply_dw5_modules after the DW-9B load changes no rule."""

    def setUp(self):
        super().setUp()
        # The DW-5 state apply_dw5_modules itself leaves: the four module items, OPX-001 a
        # retired module, the settings row.
        for code, wp in ((WP[550], 550), (WP[620], 620), (WP[630], 630), (WP[640], 640)):
            BOQItemMaster.objects.filter(code=code).update(is_module=True, module_wp=wp)
        BOQItemMaster.objects.filter(code='OPX-001').update(is_module=True, is_active=False)
        DesignSettings.objects.create(pk=1, default_module_wp=640)
        self.load('--apply', path=str(DW5_FILE))
        self.load('--apply', path=str(DW9B_FILE))

    def rules_state(self):
        return (list(BOQFormulaRule.objects.order_by('pk').values_list(
                    'pk', 'is_active', 'multiplier', 'divisor', 'site_factor', 'updated_at')),
                list(BOQFormulaDriver.objects.order_by('pk').values_list('pk', 'rule_id')),
                list(BOQItemGroupMember.objects.order_by('pk').values_list('pk', 'group_id')))

    def test_apply_dw5_modules_refuses_and_changes_no_rule(self):
        before = self.rules_state()
        for args in ((), ('--apply',)):
            with self.subTest(args=args), self.assertRaisesMessage(
                    CommandError, 'the rules file would also change rule R24 (replace), '
                                  'rule R25 (replace)'):
                call_command('apply_dw5_modules', *args, stdout=StringIO())
        self.assertEqual(self.rules_state(), before)
        self.assertTrue(BOQFormulaRule.objects.filter(target__code='OPX-203',
                                                      is_active=True).exists())


# ═════════════════════════════════════════════════════════════════════════════
# The screen fixture: DW-6's, plus R24/R25 and "all structures" exactly as the file has them
# ═════════════════════════════════════════════════════════════════════════════

class DW9BBase(DW6Base):
    """DW6Base (the DW-5 catalogue, R12, the INC 2P rule, default 640 Wp) plus, exactly as
    the DW-9B rules file states them:

        OPX-204 / OPX-205   INC work Tin Shade / Ballast (KWp), R24 / R25 on them
        the 33 MMS items    the closed group "all structures", its members READ FROM THE FILE
                            (so the red check, editing the file, moves this fixture)
    """

    def setUp(self):
        super().setUp()
        make = BOQItemMaster.objects.create
        for code, description in (('OPX-204', 'INC work Tin shade'),
                                  ('OPX-205', 'INC work Ballast structure')):
            self.items[code] = make(code=code, description=description, unit='KWp',
                                    category='BOS', project_type='OPEX',
                                    sort_order=int(code[4:]) * 10)
        for code in STRUCTURES:
            if code not in self.items:
                self.items[code] = make(code=code, description=f'{code} structure', unit='Nos',
                                        category='MMS', project_type='OPEX',
                                        sort_order=int(code[4:]) * 10)
        group = file_group(STRUCTURE_GROUP_NAME)
        self.structures = self._group(group['name'], group['label'], group['members'])
        self.r24 = self._file_rule('R24')
        self.r25 = self._file_rule('R25')

    def _file_rule(self, key):
        """The file's rule, stored the way the loader stores it (checked equal below)."""
        entry = file_rule(key)
        rule = BOQFormulaRule(
            target=self.items[entry['target']], summary=entry['summary'],
            multiplier=entry['multiplier'], divisor=entry['divisor'],
            constant=entry['constant'], rounding=entry['rounding'],
            floor_one_when_driven=entry['floor_one_when_driven'],
            site_factor=entry.get('site_factor', ''))
        rule.save()
        for d in entry['drivers']:
            BOQFormulaDriver(rule=rule, item=self.items[d['item']], weight=d['weight'],
                             label=d['label'], role=d.get('role', DRIVER_ROLE_SUM)).save()
        return rule

    # ── helpers ─────────────────────────────────────────────────────────────

    def complete_url(self, site=None):
        return reverse('design_boq_complete', args=[(site or self.site).project_id])

    def complete(self, site=None):
        _client_login(self, self.designer)
        return self.client.post(self.complete_url(site), {'boq_remarks': ''}, follow=True)

    def stamped(self):
        attempt = self.assignment.attempts.first()
        return attempt is not None and attempt.boq_submitted_at is not None

    def errors(self, response):
        return [str(m) for m in response.context['messages'] if m.level == 40]

    def results(self, site=None):
        """{code: Result} for the INC items on the site's stored sheet, as the screens see it."""
        rules = load_rules('OPEX')
        quantities = {}
        for line in BOQItem.objects.filter(boq__project=site or self.site):
            if line.item_master_id and line.boq_quantity is not None:
                quantities[line.item_master_id] = (quantities.get(line.item_master_id, D(0))
                                                   + line.boq_quantity)
        got = evaluate(quantities, rules)
        return {code: got[self.items[code].pk] for code in INC}

    def build(self, sheet, site=None):
        """Hand-entered lines {code: qty}, then a designer's picker save so the INC lines
        are calculated."""
        for code, qty in sheet.items():
            self._line(code, qty, site=site)
        self.save({c: q for c, q in sheet.items() if not self.items[c].is_module}, site=site)

    def passing_site(self):
        """A single-wattage (640) site that passes every Mark complete test."""
        self.build({WP[640]: 40, 'FX-INV1': 1, 'FX-DCDB': 1, 'OPX-027': 2, 'OPX-038': 10})

    def mixed_site(self, site=None):
        """550 Wp 40 + 640 Wp 60, an inverter, a DCDB, one 2P, a Tin Shade and a Ballast
        line: INC 2P, INC Tin Shade and INC Ballast are all calculated."""
        self.build({WP[550]: 40, WP[640]: 60, 'FX-INV1': 1, 'FX-DCDB': 1, 'OPX-027': 2,
                    'OPX-038': 20, 'OPX-037': 10}, site=site)

    def picker_rows(self, site=None):
        page = self.client.get(reverse('opex_boq_entry', kwargs={
            'project_id': (site or self.site).project_id}))
        rows = {row['id']: row for row in json.loads(page.context['added_json'])}
        return {code: rows.get(self.items[code].pk) for code in INC}


MIXED_WORDS = mixed_wattage_text((550, 640), 640)


class FixtureTests(DW9BBase):

    def test_r24_and_r25_here_are_the_files_own(self):
        for key, rule in (('R24', self.r24), ('R25', self.r25)):
            rule = BOQFormulaRule.objects.prefetch_related('drivers__item').get(pk=rule.pk)
            with self.subTest(key=key):
                self.assertEqual(_db_definition(rule), _file_definition(file_rule(key)))


# ═════════════════════════════════════════════════════════════════════════════
# R24 / R25 (DW-R17)
# ═════════════════════════════════════════════════════════════════════════════

class IncRuleTests(DW9BBase):

    def figures(self, sheet):
        pk = {code: self.items[code].pk for code in sheet}
        got = evaluate({pk[c]: D(str(q)) for c, q in sheet.items()}, load_rules('OPEX'))
        return {code: got[self.items[code].pk] for code in ('OPX-204', 'OPX-205')}

    def test_a_640_site_is_wattage_times_the_number_over_1000(self):
        got = self.figures({WP[640]: 100, 'OPX-038': 20, 'OPX-037': 3})
        self.assertEqual((got['OPX-204'].computed, got['OPX-205'].computed),
                         (D('12.80'), D('1.92')))
        self.assertEqual(
            got['OPX-204'].explanation,
            "INC work Tin Shade: the number on the Tin Shade line at the site's module "
            "wattage, in kWp: 20 on the Tin Shade line × 640 Wp ÷ 1000 = 12.8 KWp; 640 Wp is "
            "the site's module wattage")
        self.assertIn('3 on the Ballast line × 640 Wp ÷ 1000 = 1.92 KWp',
                      got['OPX-205'].explanation)

    def test_ballast_is_0_64_per_unit_at_640_where_it_was_0_62(self):
        self.assertEqual(self.figures({WP[640]: 10, 'OPX-037': 1})['OPX-205'].computed,
                         D('0.64'))

    def test_a_550_only_site_uses_550_to_2_decimals(self):
        got = self.figures({WP[550]: 10, 'OPX-038': 3, 'OPX-037': D('0.25')})
        self.assertEqual((got['OPX-204'].computed, got['OPX-205'].computed),
                         (D('1.65'), D('0.14')))                  # 0.1375 -> 0.14, no floor
        self.assertIn("550 Wp is the site's module wattage", got['OPX-204'].explanation)
        self.assertIn('= 0.1375, rounded to 0.14 KWp', got['OPX-205'].explanation)

    def test_an_opx001_only_site_uses_the_default(self):
        self.design_settings.default_module_wp = 550
        self.design_settings.save()
        got = self.figures({'OPX-001': 10, 'OPX-038': 2})
        self.assertEqual(got['OPX-204'].computed, D('1.10'))
        self.assertIn("550 Wp is the default wattage, because the site's module lines record "
                      "no wattage", got['OPX-204'].explanation)

    def test_no_line_means_0_and_no_warning(self):
        got = self.figures({WP[640]: 10})
        self.assertEqual((got['OPX-204'].computed, got['OPX-205'].computed), (D(0), D(0)))
        self.assertEqual((got['OPX-204'].warnings, got['OPX-205'].warnings), ((), ()))

    def test_a_picker_save_writes_them(self):
        self.build({WP[640]: 50, 'OPX-038': 20, 'OPX-037': 5})
        self.assertEqual((self._qty('OPX-204'), self._qty('OPX-205')), (D('12.80'), D('3.20')))


# ═════════════════════════════════════════════════════════════════════════════
# no_structure (S1)
# ═════════════════════════════════════════════════════════════════════════════

class StructureTests(DW9BBase):

    def setUp(self):
        super().setUp()
        for code, qty in ((WP[640], 40), ('FX-INV1', 1), ('FX-DCDB', 1)):
            self._line(code, qty)

    def test_only_a_2p_line_from_023_034_passes(self):
        self._line('OPX-027', 2)
        self.assertEqual(self.errors(self.complete()), [])
        self.assertTrue(self.stamped())

    def test_only_a_tin_shade_line_passes(self):
        self._line('OPX-038', 4)
        self.assertEqual(self.errors(self.complete()), [])
        self.assertTrue(self.stamped())

    def test_structure_lines_all_at_0_or_blank_fail_with_the_words(self):
        self._line('OPX-027', 0)
        self._line('OPX-220', None)
        self.assertEqual(self.errors(self.complete()), [
            f"FX-A: can't mark this BOQ complete: it has {NO_STRUCTURE}. Add it and save "
            f"first."])
        self.assertFalse(self.stamped())

    def test_the_words_are_q1s(self):
        self.assertEqual(BOQ_GAP_WORDS['no_structure'], NO_STRUCTURE)

    def test_it_joins_the_other_gaps_in_one_sentence(self):
        BOQItem.objects.filter(boq__project=self.site, item_master__code='FX-DCDB').delete()
        self.assertEqual(self.errors(self.complete()), [
            "FX-A: can't mark this BOQ complete: it has no DCDB, ACDB or ACCB line with a "
            f"quantity, and {NO_STRUCTURE}. Add them and save first. An ACCB saves from its "
            "own card."])

    def test_an_already_stamped_boq_keeps_its_stamp(self):
        self._line('OPX-027', 2)
        self.complete()
        self.assertTrue(self.stamped())
        BOQItem.objects.filter(boq__project=self.site, item_master__code='OPX-027').delete()
        stamp = self.assignment.attempts.first().boq_submitted_at
        self.complete()                         # "already marked complete": never re-checked
        self.assertEqual(self.assignment.attempts.first().boq_submitted_at, stamp)

    def test_skipped_while_the_group_is_not_loaded(self):
        self.structures.delete()
        with self.assertLogs('projects.models', 'WARNING'):
            self.assertEqual(self.errors(self.complete()), [])
        self.assertTrue(self.stamped())

    def test_the_group_screen_lists_it(self):
        review = self._review_site('FX-NS')
        for code, qty in ((WP[640], 40), ('FX-INV1', 1), ('FX-DCDB', 1)):
            self._line(code, qty, site=review)
        group = DesignBOQGroup.objects.create(name='DW9B S', created_by=self.head)
        DesignBOQGroupMembership.objects.create(group=group, project=review, added_by=self.head)
        _client_login(self, self.head)
        page = self.client.get(reverse('design_boq_group_detail', args=[group.pk]))
        self.assertContains(page, f'FX-NS: {NO_STRUCTURE}. Still counted in the totals.')

    def test_dw7_required_column_marks_the_33_rows(self):
        _client_login(self, self.designer)
        response = self.client.get(reverse('opex_boq_download', args=[self.site.project_id]))
        wb = load_workbook(BytesIO(response.content))
        rows = {row[0]: row for row in wb[BOQ_DOWNLOAD_SHEET].iter_rows(min_row=2,
                                                                         values_only=True)}
        for code in STRUCTURES:
            with self.subTest(code=code):
                self.assertEqual(rows[code][REQUIRED_COL], 'At least one structure line')
        self.assertNotIn('structure', str(rows['OPX-204'][REQUIRED_COL]))


# ═════════════════════════════════════════════════════════════════════════════
# The guard (G1-G3)
# ═════════════════════════════════════════════════════════════════════════════

class SingleWattageTests(DW9BBase):

    def test_no_warning_and_no_gap(self):
        self.passing_site()
        _client_login(self, self.designer)
        for code, row in self.picker_rows().items():
            with self.subTest(code=code):
                self.assertNotIn(MIXED_WORDS[:30], json.dumps(row or {}))
        self.assertFalse(any(w.kind == WARNING_MIXED_WATTAGE
                             for r in self.results().values() for w in r.warnings))
        self.assertEqual(mixed_wattage_calculated_lines(self._boq()), [])
        self.assertEqual(self.errors(self.complete()), [])
        self.assertTrue(self.stamped())

    def test_opx001_with_the_default_wattage_is_not_mixed(self):
        self.build({'OPX-001': 10, WP[640]: 30, 'FX-INV1': 1, 'FX-DCDB': 1, 'OPX-038': 5})
        self.assertEqual(mixed_wattage_calculated_lines(self._boq()), [])
        self.assertEqual(self.errors(self.complete()), [])


class MixedWattageTests(DW9BBase):

    def setUp(self):
        super().setUp()
        self.mixed_site()

    def test_the_wording(self):
        self.assertEqual(
            MIXED_WORDS,
            "This site mixes module wattages (550, 640 Wp). INC 2P, INC Tin Shade and INC "
            "Ballast use the default 640 Wp; per-wattage figures aren't built yet. Work each "
            "out per wattage and override the line with a note.")
        self.assertIn('This site mixes module wattages (550 Wp, wattage not recorded). ',
                      mixed_wattage_text((550, None), 640))

    def test_each_inc_rule_raises_it_with_the_wattages_and_the_default(self):
        for code, result in self.results().items():
            with self.subTest(code=code):
                self.assertIn(MIXED_WORDS, result.warning_texts)

    def test_the_default_named_is_the_current_one(self):
        self.design_settings.default_module_wp = 550
        self.design_settings.save()
        self.assertIn(mixed_wattage_text((550, 640), 550),
                      self.results()['OPX-204'].warning_texts)

    def test_picker_correction_and_qc_panel_show_it_on_each_inc_line(self):
        _client_login(self, self.designer)
        for code, row in self.picker_rows().items():
            with self.subTest(code=code):
                self.assertIn(MIXED_WORDS, row['warn'])
        review = self._review_site('FX-MX')
        self.mixed_lines_on(review)
        _client_login(self, self.qc)
        page = self.client.get(reverse('boq_correct', args=[review.project_id]))
        self.assertEqual(page.content.decode().count(MIXED_WORDS.replace("'", '&#x27;')), 3)
        for who in (self.qc, self.head):
            _client_login(self, who)
            with self.subTest(who=who.user.username):
                page = self.client.get(reverse('design_qc_review', args=[review.project_id]))
                self.assertEqual(
                    page.content.decode().count(MIXED_WORDS.replace("'", '&#x27;')), 3)

    def mixed_lines_on(self, site):
        """The mixed sheet with its three INC lines at the default-wattage figures, on a
        review site (stamped, in QC)."""
        for code, qty in ((WP[550], 40), (WP[640], 60), ('FX-INV1', 1), ('FX-DCDB', 1),
                          ('OPX-027', 2), ('OPX-038', 20), ('OPX-037', 10),
                          ('OPX-203', '44.8'), ('OPX-204', '12.8'), ('OPX-205', '6.4')):
            self._line(code, qty, site=site)

    def test_the_boq_view_and_the_group_show_it_once_per_site(self):
        review = self._review_site('FX-MX')
        self.mixed_lines_on(review)
        _client_login(self, self.qc)
        page = self.client.get(reverse('boq_detail', args=[review.project_id])).content.decode()
        self.assertEqual(page.count(MIXED_WORDS.replace("'", '&#x27;')), 1)
        self.assertIn(f'<div class="boq-rule-warning">{MIXED_WORDS}'.replace("'", '&#x27;'),
                      page)                               # no item code before it
        group = DesignBOQGroup.objects.create(name='DW9B M', created_by=self.head)
        DesignBOQGroupMembership.objects.create(group=group, project=review, added_by=self.head)
        _client_login(self, self.head)
        screen = self.client.get(reverse('design_boq_group_detail', args=[group.pk]))
        self.assertEqual(screen.content.decode().count(MIXED_WORDS.replace("'", '&#x27;')), 1)
        self.assertContains(screen, f'FX-MX: {MIXED_WORDS}'.replace("'", '&#x27;'))
        workbook = load_workbook(BytesIO(self.client.get(
            reverse('design_boq_group_excel', args=[group.pk])).content))
        cells = [str(c) for ws in workbook.worksheets for row in ws.iter_rows(values_only=True)
                 for c in row if c]
        self.assertEqual(cells.count(f'FX-MX: {MIXED_WORDS}'), 1)

    def test_mark_complete_is_refused_naming_each_calculated_inc_line(self):
        self.assertEqual(self.errors(self.complete()), [
            f"FX-A: can't mark this BOQ complete. {MIXED_REFUSAL} (OPX-203, OPX-204, "
            f"OPX-205)."])
        self.assertFalse(self.stamped())

    def test_it_follows_the_other_gaps(self):
        BOQItem.objects.filter(boq__project=self.site, item_master__code='OPX-027').delete()
        BOQItem.objects.filter(boq__project=self.site, item_master__code='OPX-038').delete()
        BOQItem.objects.filter(boq__project=self.site, item_master__code='OPX-037').delete()
        self.assertEqual(self.errors(self.complete()), [
            f"FX-A: can't mark this BOQ complete: it has {NO_STRUCTURE}. Add it and save "
            f"first. {MIXED_REFUSAL} (OPX-203, OPX-204, OPX-205)."])

    def test_passes_once_each_is_overridden_including_a_remove(self):
        _client_login(self, self.designer)
        lines = {code: self._lines(code)[0] for code in INC}
        self._override('set', lines['OPX-203'], quantity='40', note='550 x 40 + 640 x 32')
        self.assertIn('(OPX-204, OPX-205).', self.errors(self.complete())[0])
        self._override('set', lines['OPX-204'], quantity='11.9', note='per wattage')
        self._override('set', lines['OPX-205'], quantity='0', note='Ballast not used')  # Remove
        self.assertEqual(BOQLineOverride.objects.count(), 3)
        self.assertEqual(self.errors(self.complete()), [])
        self.assertTrue(self.stamped())

    def test_a_reviewers_override_counts(self):
        lines = {code: self._lines(code)[0] for code in INC}
        for code in INC:
            BOQLineOverride.objects.create(line=lines[code], note='by QC', set_by=self.qc,
                                           set_as=OVERRIDE_SET_AS_QC)
        self.assertEqual(mixed_wattage_calculated_lines(self._boq()), [])
        self.assertEqual(self.errors(self.complete()), [])

    def test_a_calculated_item_with_no_line_is_not_checked(self):
        BOQItem.objects.filter(boq__project=self.site, item_master__code='OPX-205').delete()
        self.assertEqual(mixed_wattage_calculated_lines(self._boq()), ['OPX-203', 'OPX-204'])

    def test_deleting_the_second_wattage_lifts_both(self):
        BOQItem.objects.filter(boq__project=self.site, item_master__code=WP[550]).delete()
        self.save({'FX-INV1': 1, 'FX-DCDB': 1, 'OPX-027': 2, 'OPX-038': 20, 'OPX-037': 10})
        self.assertFalse(any(w.kind == WARNING_MIXED_WATTAGE
                             for r in self.results().values() for w in r.warnings))
        self.assertEqual(self.errors(self.complete()), [])
        self.assertTrue(self.stamped())

    def test_the_reader_says_what_the_picker_says(self):
        specs = read_warning_rules('OPEX')
        with self.assertNumQueries(1):
            wattages = read_module_wattages(specs, 'OPEX')
        quantities = {}
        for line in BOQItem.objects.filter(boq__project=self.site):
            quantities[line.item_master_id] = quantities.get(line.item_master_id, D(0)) + \
                line.boq_quantity
        warnings = sheet_warnings(specs, quantities, wattages)
        self.assertEqual(
            [w for w in warnings],
            [w for code in INC for w in self.results()[code].warnings])
        others, mixed = split_mixed(warnings)
        self.assertEqual(mixed.wattages, (550, 640))
        self.assertTrue(all(w.kind != WARNING_MIXED_WATTAGE for w in others))

    def test_no_wattage_rule_reads_no_wattages(self):
        self.assertIsNone(read_module_wattages([], 'OPEX'))


# ═════════════════════════════════════════════════════════════════════════════
# Group data version 4 (S2)
# ═════════════════════════════════════════════════════════════════════════════

class GroupDataTests(DW9BBase):

    def setUp(self):
        super().setUp()
        self.review = self._review_site('FX-MX')
        MixedWattageTests.mixed_lines_on(self, self.review)
        self.bare = self._review_site('FX-NS')
        for code, qty in ((WP[640], 40), ('FX-INV1', 1), ('FX-DCDB', 1)):
            self._line(code, qty, site=self.bare)
        self.group = DesignBOQGroup.objects.create(name='DW9B G', created_by=self.head)
        for site in (self.review, self.bare):
            DesignBOQGroupMembership.objects.create(group=self.group, project=site,
                                                    added_by=self.head)
        _client_login(self, self.head)
        self.client.post(reverse('design_boq_group_snapshot_take', args=[self.group.pk]),
                         {'note': ''})
        self.snap = DesignBOQGroupSnapshot.objects.get()

    def test_version_4_stores_the_facts_and_round_trips(self):
        data = self.snap.data
        self.assertEqual(data['version'], 4)
        self.assertEqual(data['mixed_wattages'],
                         [{'site': 'FX-MX', 'wattages': [550, 640], 'default_wp': 640}])
        self.assertEqual(data['content_gaps'], [{'site': 'FX-NS', 'gaps': ['no_structure']}])
        lines = warning_lines(hydrate(data)['boq'])
        self.assertIn(f'FX-MX: {MIXED_WORDS}', lines)
        self.assertIn(f'FX-NS: {NO_STRUCTURE}. Still counted in the totals.', lines)
        self.assertEqual(json.loads(json.dumps(data)), data)
        page = self.client.get(reverse('design_boq_group_snapshot_detail',
                                       args=[self.group.pk, self.snap.pk]))
        self.assertContains(page, f'FX-MX: {MIXED_WORDS}'.replace("'", '&#x27;'))

    def test_a_version_3_snapshot_opens_unchanged_and_the_fingerprint_is_the_same(self):
        live = self.snap.data
        old = {k: v for k, v in live.items() if k != 'mixed_wattages'}
        old['version'] = 3                                     # DW-6's shape exactly
        old['content_gaps'] = []                               # never checked for structures
        self.assertEqual(hydrate(old)['boq']['mixed_wattages'], [])
        self.assertEqual(snapshot_fingerprint(old), snapshot_fingerprint(live))
        self.assertEqual(self.snap.fingerprint, snapshot_fingerprint(old))
        counted = sum(1 for s in old['sites'] if s['counted'])
        older = DesignBOQGroupSnapshot.objects.create(
            group=self.group, taken_by=self.head, taken_by_name='Head', data=old,
            fingerprint=snapshot_fingerprint(old), site_ids=[s['id'] for s in old['sites']],
            sites_counted=counted, sites_not_counted=len(old['sites']) - counted)
        page = self.client.get(reverse('design_boq_group_snapshot_detail',
                                       args=[self.group.pk, older.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'mixes module wattages')
        self.assertNotContains(page, NO_STRUCTURE)
        screen = self.client.get(reverse('design_boq_group_detail', args=[self.group.pk]))
        self.assertNotContains(screen, 'id="boqGroupDiffers"')


# ═════════════════════════════════════════════════════════════════════════════
# Query pins (P10)
# ═════════════════════════════════════════════════════════════════════════════

#: Mark complete, measured on df8ba39 with this fixture before any change: 19 when it passes.
#: DW-9B adds ONE query, mixed_wattage_calculated_lines(), on every Mark complete; the
#: structure test rides on DW-1's group query. Flat in lines and sites.
MARK_COMPLETE_BASELINE = 19
#: A refusal returns before the attempt is stamped and logged, hence the lower count (the
#: same 12 as tests_dw5_modules' refused pin).
MARK_COMPLETE_PINS = {'mark complete, passes': 20, 'mark complete, refused (mixed)': 12}


class DW9BQueryTests(DW9BBase):
    """DW-6's screens, measured with DW-6's own harness on this fixture (R24/R25 and the
    structure group loaded as well), give DW-6's pins (which carry DW-9B's +1 on the four
    screens that read the module wattages): three wattage rules cost what one did."""

    _count = QueryTests._count
    _measure = QueryTests._measure
    _fixture = QueryTests._fixture

    def test_dw6s_screens_are_at_their_pins(self):
        self.assertEqual(self._measure(*self._fixture()), PINS)

    def test_and_flat_in_sites_and_lines(self):
        self.assertEqual(self._measure(*self._fixture(extra_sites=6)), PINS)

    def mark_complete(self):
        _client_login(self, self.designer)
        self.client.get(self.picker_url)
        with CaptureQueriesContext(connection) as ctx:
            self.client.post(self.complete_url(), {'boq_remarks': ''})
        return len(ctx.captured_queries)

    def test_mark_complete(self):
        self.mixed_site()
        refused = self.mark_complete()
        self.assertFalse(self.stamped())
        for code in INC:
            line = self._lines(code)[0]
            BOQLineOverride.objects.create(line=line, note='hand', set_by=self.designer)
        passes = self.mark_complete()
        self.assertTrue(self.stamped())
        measured = {'mark complete, passes': passes, 'mark complete, refused (mixed)': refused}
        print('\nDW-9B measured Mark complete queries:', measured)
        self.assertEqual(measured, MARK_COMPLETE_PINS)
        self.assertLessEqual(passes - MARK_COMPLETE_BASELINE, 1)

    def test_mark_complete_is_flat_in_lines(self):
        self.mixed_site()
        first = self.mark_complete()
        for code in ('OPX-028', 'OPX-029', 'OPX-221', 'OPX-035'):
            self._line(code, 1)
        self._line(WP[620], 5)
        self._line(WP[630], 5)
        self.assertEqual(self.mark_complete(), first)
