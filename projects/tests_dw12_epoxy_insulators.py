"""
DW-12 — the 40 mm epoxy insulators (OPX-174, R11) equal the metres on the GI earthing strip
(OPX-168): one insulator per metre (ruling DW-R21, design team, 2 Dec 2026). Zuber's
pre-flight answers Q1-Q4, 2 Dec 2026.

    R11  OPX-174 = m of GI earthing strip (OPX-168) x 1, round up, at least 1 when driven

It replaces 40% of the strip / 1.5 (DW-11's file and every one before it). OPX-168 is typed
by the designer, not calculated, and no rule reads OPX-174, so nothing chains on this change.

Covered: the file (DW-11's with only R11 changed; the default moved); R11's figures, whole
and fractional strip, 0 and absent; no chain into or out of R11; every other rule unchanged
on DW-6's 25 anonymised real sheets; the explanation; the designer path (strip added,
changed, removed; no catch-up), the reviewer path (kept at 0); an override surviving; the
loader on the production state (DW-11 loaded) and a second run.

The figure tests load THE REAL FILE (the DW-12 file) through the loader, so putting R11's old
multiplier and divisor back in it is what turns them red (the red check). DW-16 moved the
loader's default on to its own file (two ACDBs added to "all ACDBs", no rule changed), so
these tests name the DW-12 file; tests_dw16_acdb_group covers DW-16's.
"""
import json
from decimal import ROUND_CEILING, Decimal
from pathlib import Path

from .boq_formulas import evaluate, load_rules
from .management.commands.load_formula_rules import (
    DEFAULT_FILE, _db_definition, _file_definition, parse_rules, read_file,
)
from .models import BOQFormulaRule, BOQItem, BOQItemMaster, BOQLineOverride
from .tests_b2c_rules import B2cBase
from .tests_dw6_inc2p import BASELINE_FILE

D = Decimal

DW11_FILE = Path(DEFAULT_FILE).parent / 'dw11_formula_rules_30nov.json'
#: DW-16 moved the loader's default to its own file. These tests are about the DW-12 file,
#: so they name it.
DW12_FILE = Path(DEFAULT_FILE).parent / 'dw12_formula_rules_2dec.json'

#: The parsed-rules checksum of the DW-12 file: what the production dry run must print.
DW12_CHECKSUM = '40eb84a92eed5bfffbacd092942dd13d4090977582d3c35f7d068a6b3a0bef6d'

SUMMARY = 'One epoxy insulator per metre of GI earthing strip'
LABEL = 'm of GI earthing strip (OPX-168)'


def parsed(path=DW12_FILE):
    return parse_rules(Path(path).read_bytes())


def file_rule(key, path=DW12_FILE):
    return next(r for r in parsed(path)[1] if r['key'] == key)


# ═════════════════════════════════════════════════════════════════════════════
# The file (T1)
# ═════════════════════════════════════════════════════════════════════════════

class FileTests(B2cBase):

    def test_the_dw12_file_is_kept_and_its_checksum_is_unchanged(self):
        # DW-16 (T2): the default moved on to DW-16's file; DW-12's stays for the record.
        self.assertEqual(Path(DEFAULT_FILE).name, 'dw16_formula_rules_7dec.json')
        self.assertEqual(read_file(DW12_FILE)[2], DW12_CHECKSUM)
        self.assertTrue(DW11_FILE.is_file())

    def test_it_is_the_dw11_file_with_only_r11_changed(self):
        groups11, rules11 = parsed(DW11_FILE)
        groups12, rules12 = parsed()
        self.assertEqual(groups12, groups11)
        self.assertEqual([r['key'] for r in rules12], [r['key'] for r in rules11])
        changed = {r['key'] for r11, r in zip(rules11, rules12) if r11 != r}
        self.assertEqual(changed, {'R11'})
        old, new = file_rule('R11', DW11_FILE), file_rule('R11')
        # The driver keeps its item and unit; only its label, the figures, the summary that
        # describes them and the Excel note differ (I3).
        differing = {k for k in old if old[k] != new[k]}
        self.assertEqual(differing, {'drivers', 'multiplier', 'divisor', 'summary', 'excel'})

    def test_r11_is_one_per_metre_of_strip(self):
        rule = file_rule('R11')
        self.assertEqual(rule['target'], 'OPX-174')
        self.assertEqual(rule['summary'], SUMMARY)
        self.assertEqual(rule['drivers'], [{'item': 'OPX-168', 'unit': 'Meter', 'weight': D(1),
                                            'label': LABEL}])
        self.assertEqual((rule['multiplier'], rule['divisor'], rule['constant'],
                          rule['rounding'], rule['floor_one_when_driven'], rule['unit']),
                         (D(1), D(1), D(0), 'up', True, 'Nos'))

    def test_nothing_chains_into_or_out_of_r11(self):
        rules = parsed()[1]
        # OPX-168 is typed by the designer: no rule calculates it.
        self.assertEqual([r['key'] for r in rules if r['target'] == 'OPX-168'], [])
        # No rule reads OPX-174, as an item or through a group.
        self.assertEqual([r['key'] for r in rules
                          if any(d.get('item') == 'OPX-174' for d in r['drivers'])], [])
        self.assertFalse([g['name'] for g in parsed()[0] if 'OPX-174' in g['members']])


# ═════════════════════════════════════════════════════════════════════════════
# R11's figures, from the real file
# ═════════════════════════════════════════════════════════════════════════════

class FigureTests(B2cBase):

    def setUp(self):
        super().setUp()
        self.load('--apply', path=str(DW12_FILE))

    def test_a_whole_strip_gives_the_same_number(self):
        for metres in (1, 50, 120, 280, 1525):
            with self.subTest(metres=metres):
                self.assertEqual(self.calc({'OPX-168': metres})['R11'], D(metres))

    def test_a_fractional_strip_rounds_up(self):
        for metres, insulators in (('82.5', '83'), ('280.01', '281'), ('0.4', '1')):
            with self.subTest(metres=metres):
                self.assertEqual(self.calc({'OPX-168': metres})['R11'], D(insulators))

    def test_no_strip_is_0_and_the_floor_does_not_apply(self):
        self.assertEqual(self.calc({})['R11'], D(0))
        self.assertEqual(self.calc({'OPX-168': 0})['R11'], D(0))

    def test_it_was_74_66_to_75_on_the_dw11_file(self):
        self.assertEqual(self.calc({'OPX-168': 280})['R11'], D(280))
        self.load('--apply', path=str(DW11_FILE))
        self.assertEqual(self.calc({'OPX-168': 280})['R11'], D(75))

    def test_r9_on_the_same_strip_is_unchanged(self):
        self.assertEqual(self.calc({'OPX-168': 281})['R9'], D(141))

    def _explanation(self, sheet):
        rules = load_rules('OPEX')
        pk = {code: m.pk for code, m in self.opx.items()}
        results = evaluate({pk[c]: D(q) for c, q in sheet.items()}, rules)
        return results[pk['OPX-174']].explanation

    def test_the_explanation_names_the_earthing_strip(self):
        self.assertEqual(self._explanation({'OPX-168': '280'}),
                         f'{SUMMARY}: 280 {LABEL} = 280 Nos')
        self.assertEqual(self._explanation({'OPX-168': '82.5'}),
                         f'{SUMMARY}: 82.5 {LABEL} = 82.5, rounded up to 83 Nos')
        self.assertIn('OPX-168', self._explanation({'OPX-168': '1'}))


# ═════════════════════════════════════════════════════════════════════════════
# Every other rule, exactly as before
# ═════════════════════════════════════════════════════════════════════════════

class UnchangedRulesTests(B2cBase):
    """DW-6's 25 anonymised real sheets evaluated with the DW-11 file and then the DW-12
    file: every rule but OPX-174 gives the same quantity, figure, explanation, override flag
    and warnings; OPX-174 is the strip in metres, rounded up."""

    def test_every_rule_but_opx174_is_unchanged_on_25_real_sheets(self):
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

        self.load('--apply', path=str(DW11_FILE))
        before = run()
        self.load('--apply', path=str(DW12_FILE))
        after = run()
        compared, changed_figures = 0, 0
        for n, (old, new, sheet) in enumerate(zip(before, after, sheets)):
            old_ins, new_ins = old.pop('OPX-174'), new.pop('OPX-174')
            with self.subTest(sheet=n):
                self.assertEqual(new, old)
                strip = D(sheet['quantities'].get('OPX-168', '0'))
                self.assertEqual(new_ins[1], strip.to_integral_value(ROUND_CEILING))
                changed_figures += old_ins[1] != new_ins[1]
            compared += len(new)
        self.assertEqual(compared, 25 * 39)
        # Every sheet with a strip moves (one per metre is never 40% / 1.5 of it).
        self.assertEqual(changed_figures, sum(
            1 for s in sheets if D(s['quantities'].get('OPX-168', '0')) > 0))


# ═════════════════════════════════════════════════════════════════════════════
# The write paths (D1), overrides, no catch-up
# ═════════════════════════════════════════════════════════════════════════════

class PathTests(B2cBase):

    def test_designer_path_no_strip_writes_no_line(self):
        self.load('--apply', path=str(DW12_FILE))
        self._login(self.designer)
        self.save({'OPX-170': 2})
        self.assertEqual(self.opx_qty('OPX-174'), 'absent')

    def test_designer_path_the_line_follows_the_strip_and_goes_with_it(self):
        self.load('--apply', path=str(DW12_FILE))
        self._login(self.designer)
        self.save({'OPX-168': 120})
        self.assertEqual(self.opx_qty('OPX-174'), D(120))
        self.save({'OPX-168': '150.5'})
        self.assertEqual(self.opx_qty('OPX-174'), D(151))
        self.save({'OPX-170': 2})                              # strip removed
        self.assertEqual(self.opx_qty('OPX-168'), 'absent')
        self.assertEqual(self.opx_qty('OPX-174'), 'absent')   # D1: removed

    def test_an_existing_line_stays_until_the_next_designer_save(self):
        self.load('--apply', path=str(DW11_FILE))
        self._login(self.designer)
        self.save({'OPX-168': 280})
        self.assertEqual(self.opx_qty('OPX-174'), D(75))      # DW-11: 280 x 0.4 / 1.5
        self.load('--apply', path=str(DW12_FILE))
        self.assertEqual(self.opx_qty('OPX-174'), D(75))      # no catch-up sweep
        self.save({'OPX-168': 280})
        self.assertEqual(self.opx_qty('OPX-174'), D(280))

    def test_reviewer_path_keeps_the_line_at_0(self):
        self.load('--apply', path=str(DW12_FILE))
        review = self._review_site('FX-QC12')
        strip = self._line('OPX-168', 120, site=review)
        self._line('OPX-174', 120, site=review)
        self._login(self.qc)
        response = self._correct(review, 'set_quantity', item_id=str(strip.pk), quantity='0')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.opx_qty('OPX-168', review), D(0))
        self.assertEqual(self.opx_qty('OPX-174', review), D(0))   # kept at 0 (Q4)

    def test_an_override_on_the_insulator_line_survives(self):
        self.load('--apply', path=str(DW12_FILE))
        self._login(self.designer)
        self.save({'OPX-168': 120})
        line = BOQItem.objects.get(boq__project=self.site, item_master__code='OPX-174')
        self._override('set', line, quantity='100', note='Strip on the parapet needs fewer')
        self.assertEqual(self.opx_qty('OPX-174'), D(100))
        self.save({'OPX-168': 200})                           # the rule now gives 200
        self.assertEqual(self.opx_qty('OPX-174'), D(100))
        self.assertTrue(BOQLineOverride.objects.filter(line=line).exists())


# ═════════════════════════════════════════════════════════════════════════════
# The loader on the production state
# ═════════════════════════════════════════════════════════════════════════════

class LoaderTests(B2cBase):
    """Production will have the DW-11 file loaded: one replace, then nothing to do."""

    def test_the_production_plan_then_apply_then_nothing_to_do(self):
        self.load('--apply', path=str(DW11_FILE))
        dry = self.load(path=str(DW12_FILE))
        self.assertIn(f'checksum (parsed rules): {DW12_CHECKSUM}', dry)
        self.assertIn('Summary: rules same 39, replace 1; groups same 7', dry)
        self.assertIn(f'replace    R11   OPX-174  {SUMMARY}', dry)
        applied = self.load('--apply', path=str(DW12_FILE))
        self.assertIn('Written: 1 replace', applied)
        self.assertIn('Summary: rules same 40; groups same 7', self.load(path=str(DW12_FILE)))
        rule = (BOQFormulaRule.objects.filter(target__code='OPX-174', is_active=True)
                .prefetch_related('drivers__item', 'drivers__group').get())
        self.assertEqual(_db_definition(rule), _file_definition(file_rule('R11')))
