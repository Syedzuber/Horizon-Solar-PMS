"""
DW-11 — the earthing cable (OPX-089, R1) counts ESE lightning arresters only (ruling DW-R20,
design team, 30 Nov 2026). Zuber's pre-flight answers Q1-Q7, 30 Nov 2026.

    R1  OPX-089 = 5 m x ESE lightning arresters (OPX-176), round up, at least 1 when driven

A conventional arrester (OPX-175) adds nothing: a BOQ with only conventional arresters gets
no earthing cable from this rule. The "lightning arresters" group is unchanged, and no rule
reads it any more.

Covered: the file (DW-9B's with only R1 changed; the group kept; the default moved); R1's
figures for OPX-176 only, OPX-175 only, both and neither; every other rule unchanged on
DW-6's 25 anonymised real sheets; the explanation; the designer path (no line; an existing
line removed on the next save, none before: no catch-up), the reviewer path (kept at 0);
an override surviving; the loader on the production state (DW-9B loaded) and a second run.

The figure tests load THE REAL DW-11 FILE (DW11_FILE) through the loader, so putting OPX-175
back as a driver in it is what turns them red (the red check). Since DW-12 the loader's
default is DW-12's file, so every load here names DW-11's.
"""
import json
from decimal import Decimal
from pathlib import Path

from .boq_formulas import evaluate, load_rules
from .management.commands.load_formula_rules import (
    DEFAULT_FILE, _db_definition, _file_definition, parse_rules, read_file,
)
from .models import BOQFormulaRule, BOQItem, BOQItemGroupMember, BOQItemMaster, BOQLineOverride
from .tests_b2c_rules import B2cBase
from .tests_dw6_inc2p import BASELINE_FILE

D = Decimal

DW9B_FILE = Path(DEFAULT_FILE).parent / 'dw9b_formula_rules_30nov.json'
#: DW-12 moved the loader's default to its own file (R11, the epoxy insulators, equal to the
#: earthing strip). These tests are about the DW-11 file, so they name it;
#: tests_dw12_epoxy_insulators covers DW-12's.
DW11_FILE = Path(DEFAULT_FILE).parent / 'dw11_formula_rules_30nov.json'

#: The parsed-rules checksum of the DW-11 file: what the production dry run must print.
DW11_CHECKSUM = 'fa3cb81e3d4a7cf28a395990dfb29f7db84d6becaf80d9417acfed0669c3022f'

SUMMARY = '5 m of earthing cable per ESE lightning arrester'
LABEL = 'ESE lightning arresters (OPX-176)'


def parsed(path=DW11_FILE):
    return parse_rules(Path(path).read_bytes())


def file_rule(key, path=DW11_FILE):
    return next(r for r in parsed(path)[1] if r['key'] == key)


# ═════════════════════════════════════════════════════════════════════════════
# The file (E1, E2)
# ═════════════════════════════════════════════════════════════════════════════

class FileTests(B2cBase):

    def test_the_dw11_file_is_kept_and_its_checksum_is_unchanged(self):
        # DW-12 (T2) moved the default on to DW-12's file, DW-16 (T2) to its own; DW-11's
        # stays for the record.
        self.assertEqual(Path(DEFAULT_FILE).name, 'dw16_formula_rules_7dec.json')
        self.assertEqual(read_file(DW11_FILE)[2], DW11_CHECKSUM)

    def test_it_is_the_dw9b_file_with_only_r1_changed(self):
        groups9, rules9 = parsed(DW9B_FILE)
        groups11, rules11 = parsed()
        self.assertEqual(groups11, groups9)
        self.assertEqual([r['key'] for r in rules11], [r['key'] for r in rules9])
        changed = {r['key'] for r9, r in zip(rules9, rules11) if r9 != r}
        self.assertEqual(changed, {'R1'})
        r9, r11 = file_rule('R1', DW9B_FILE), file_rule('R1')
        # Only the driver, the summary that names it and the Excel note differ (Q1, Q3).
        differing = {k for k in r9 if r9[k] != r11[k]}
        self.assertEqual(differing, {'drivers', 'summary', 'excel'})

    def test_r1_is_driven_by_the_ese_arrester_alone(self):
        rule = file_rule('R1')
        self.assertEqual(rule['target'], 'OPX-089')
        self.assertEqual(rule['summary'], SUMMARY)
        self.assertEqual(rule['drivers'], [{'item': 'OPX-176', 'unit': 'Nos', 'weight': D(1),
                                            'label': LABEL}])
        self.assertEqual((rule['multiplier'], rule['divisor'], rule['constant'],
                          rule['rounding'], rule['floor_one_when_driven'], rule['unit']),
                         (D(5), D(1), D(0), 'up', True, 'Meter'))

    def test_the_lightning_arresters_group_is_unchanged_and_no_rule_reads_it(self):
        group = next(g for g in parsed()[0] if g['name'] == 'lightning arresters')
        self.assertEqual(group['members'], ['OPX-175', 'OPX-176'])
        readers = [r['key'] for r in parsed()[1]
                   if any(d.get('group') == 'lightning arresters' for d in r['drivers'])]
        self.assertEqual(readers, [])
        self.assertFalse([r['key'] for r in parsed()[1]
                          if any(d.get('item') == 'OPX-175' for d in r['drivers'])])


# ═════════════════════════════════════════════════════════════════════════════
# R1's figures, from the real file
# ═════════════════════════════════════════════════════════════════════════════

class FigureTests(B2cBase):

    def setUp(self):
        super().setUp()
        self.load('--apply', path=str(DW11_FILE))

    def test_ese_only_is_as_before(self):
        for count, metres in ((1, '5'), (2, '10'), (10, '50')):
            with self.subTest(count=count):
                self.assertEqual(self.calc({'OPX-176': count})['R1'], D(metres))

    def test_conventional_only_is_0(self):
        for count in (1, 3, 4):
            with self.subTest(count=count):
                self.assertEqual(self.calc({'OPX-175': count})['R1'], D(0))

    def test_both_counts_only_the_ese_arresters(self):
        self.assertEqual(self.calc({'OPX-175': 2, 'OPX-176': 1})['R1'], D(5))
        self.assertEqual(self.calc({'OPX-175': 4, 'OPX-176': 3})['R1'], D(15))

    def test_neither_is_0_and_the_floor_does_not_apply(self):
        self.assertEqual(self.calc({})['R1'], D(0))
        self.assertEqual(self.calc({'OPX-175': 0, 'OPX-176': 0})['R1'], D(0))

    def test_ese_only_matches_the_dw9b_figure(self):
        sheets = [{'OPX-176': n} for n in (1, 2, 7, 10)]
        now = [self.calc(s)['R1'] for s in sheets]
        self.load('--apply', path=str(DW9B_FILE))
        self.assertEqual([self.calc(s)['R1'] for s in sheets], now)

    def _explanation(self, sheet):
        rules = load_rules('OPEX')
        pk = {code: m.pk for code, m in self.opx.items()}
        results = evaluate({pk[c]: D(q) for c, q in sheet.items()}, rules)
        return results[pk['OPX-089']].explanation

    def test_the_explanation_names_the_ese_arrester(self):
        self.assertEqual(self._explanation({'OPX-175': 3, 'OPX-176': 2}),
                         f'{SUMMARY}: 2 {LABEL} × 5 = 10 Meter')
        self.assertEqual(self._explanation({'OPX-175': 3}),
                         f'{SUMMARY}: 0 {LABEL} × 5 = 0 Meter')
        self.assertNotIn('OPX-175', self._explanation({'OPX-175': 3, 'OPX-176': 1}))


# ═════════════════════════════════════════════════════════════════════════════
# Every other rule, exactly as before
# ═════════════════════════════════════════════════════════════════════════════

class UnchangedRulesTests(B2cBase):
    """DW-6's 25 anonymised real sheets evaluated with the DW-9B file and then the DW-11
    file: every rule but OPX-089 gives the same quantity, figure, explanation, override flag
    and warnings; OPX-089 is 5 m per ESE arrester."""

    def test_every_rule_but_opx089_is_unchanged_on_25_real_sheets(self):
        sheets = json.loads(BASELINE_FILE.read_text(encoding='utf-8'))['sheets']
        self.assertEqual(len(sheets), 25)
        for sheet in sheets:
            for code in list(sheet['quantities']) + list(sheet['overrides']):
                BOQItemMaster.objects.get_or_create(code=code, defaults={
                    'description': f'{code} item', 'unit': 'Nos', 'project_type': 'OPEX',
                    'category': 'Other', 'sort_order': 9000})
        pk = {m.code: m.pk for m in BOQItemMaster.objects.all()}

        def run():
            rules = load_rules('OPEX')
            out = []
            for sheet in sheets:
                got = evaluate({pk[c]: D(q) for c, q in sheet['quantities'].items()}, rules,
                               {pk[c]: D(q) for c, q in sheet['overrides'].items()})
                out.append({rules.codes[i]: (r.quantity, r.computed, r.explanation,
                                             r.overridden, r.warnings)
                            for i, r in got.items()})
            return out

        self.load('--apply', path=str(DW9B_FILE))
        before = run()
        self.load('--apply', path=str(DW11_FILE))
        after = run()
        compared, changed_figures = 0, 0
        for n, (old, new, sheet) in enumerate(zip(before, after, sheets)):
            old_cable, new_cable = old.pop('OPX-089'), new.pop('OPX-089')
            with self.subTest(sheet=n):
                self.assertEqual(new, old)
                ese = D(sheet['quantities'].get('OPX-176', '0'))
                self.assertEqual(new_cable[1], ese * 5)
                changed_figures += old_cable[1] != new_cable[1]
            compared += len(new)
        self.assertEqual(compared, 25 * 39)
        # The sheets with a conventional arrester are exactly the ones whose figure moves.
        self.assertEqual(changed_figures, sum(
            1 for s in sheets if D(s['quantities'].get('OPX-175', '0')) > 0))


# ═════════════════════════════════════════════════════════════════════════════
# The write paths (D1), overrides, no catch-up
# ═════════════════════════════════════════════════════════════════════════════

class PathTests(B2cBase):

    def test_designer_path_conventional_only_writes_no_line(self):
        self.load('--apply', path=str(DW11_FILE))
        self._login(self.designer)
        self.save({'OPX-175': 3})
        self.assertEqual(self.opx_qty('OPX-175'), D(3))
        self.assertEqual(self.opx_qty('OPX-089'), 'absent')

    def test_designer_path_adding_an_ese_arrester_adds_the_line(self):
        self.load('--apply', path=str(DW11_FILE))
        self._login(self.designer)
        self.save({'OPX-175': 3})
        self.save({'OPX-175': 3, 'OPX-176': 1})
        self.assertEqual(self.opx_qty('OPX-089'), D(5))

    def test_an_existing_line_stays_until_the_next_designer_save_then_goes(self):
        self.load('--apply', path=str(DW9B_FILE))
        self._login(self.designer)
        self.save({'OPX-175': 3})
        self.assertEqual(self.opx_qty('OPX-089'), D(15))      # DW-9B: 3 x 5
        self.load('--apply', path=str(DW11_FILE))
        self.assertEqual(self.opx_qty('OPX-089'), D(15))      # no catch-up sweep
        self.save({'OPX-175': 3})
        self.assertEqual(self.opx_qty('OPX-089'), 'absent')   # D1: removed on the next save

    def test_reviewer_path_keeps_the_line_at_0(self):
        self.load('--apply', path=str(DW11_FILE))
        review = self._review_site('FX-QC11')
        conventional = self._line('OPX-175', 3, site=review)
        self._line('OPX-089', 15, site=review)                # what DW-9B wrote
        self._login(self.qc)
        response = self._correct(review, 'set_quantity', item_id=str(conventional.pk),
                                 quantity='4')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.opx_qty('OPX-175', review), D(4))
        self.assertEqual(self.opx_qty('OPX-089', review), D(0))   # kept at 0 (Q4)

    def test_an_override_on_the_cable_line_survives(self):
        self.load('--apply', path=str(DW11_FILE))
        self._login(self.designer)
        self.save({'OPX-176': 2})
        line = BOQItem.objects.get(boq__project=self.site, item_master__code='OPX-089')
        self._override('set', line, quantity='12', note='Long run to the mast')
        self.assertEqual(self.opx_qty('OPX-089'), D(12))
        self.save({'OPX-175': 3})                             # the rule now gives 0
        self.assertEqual(self.opx_qty('OPX-089'), D(12))
        self.assertTrue(BOQLineOverride.objects.filter(line=line).exists())


# ═════════════════════════════════════════════════════════════════════════════
# The loader on the production state
# ═════════════════════════════════════════════════════════════════════════════

class LoaderTests(B2cBase):
    """Production has the DW-9B file loaded: one replace, then nothing to do."""

    def test_the_production_plan_then_apply_then_nothing_to_do(self):
        self.load('--apply', path=str(DW9B_FILE))
        dry = self.load(path=str(DW11_FILE))
        self.assertIn(f'checksum (parsed rules): {DW11_CHECKSUM}', dry)
        self.assertIn('Summary: rules replace 1, same 39; groups same 7', dry)
        self.assertIn(f'replace    R1    OPX-089  {SUMMARY}', dry)
        applied = self.load('--apply', path=str(DW11_FILE))
        self.assertIn('Written: 1 replace', applied)
        self.assertIn('Summary: rules same 40; groups same 7', self.load(path=str(DW11_FILE)))
        rule = (BOQFormulaRule.objects.filter(target__code='OPX-089', is_active=True)
                .prefetch_related('drivers__item', 'drivers__group').get())
        self.assertEqual(_db_definition(rule), _file_definition(file_rule('R1')))
        self.assertEqual(sorted(BOQItemGroupMember.objects.filter(
            group__name='lightning arresters').values_list('item__code', flat=True)),
            ['OPX-175', 'OPX-176'])
