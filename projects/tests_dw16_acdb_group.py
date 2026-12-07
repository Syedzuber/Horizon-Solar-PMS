"""
DW-16 — the two 60 kW ACDBs, OPX-279 (Type-1) and OPX-280 (Type-2), join the closed group
"all ACDBs" (ruling F4-15, Praveen, 22 Nov 2026: the fasteners count DCDBs and EVERY ACDB).
Zuber's pre-flight answers, 7 Dec 2026.

They were added to the catalogue on 30 Nov 2026 and never to the group, so:
  * R20 (fasteners, OPX-194 = 4 x (inverters + DCDBs + ACDBs) + 4) did not count them:
    JKKTH142 (one of each) got 12 instead of 20, JKUDH046 (OPX-279 only) 12 instead of 16;
  * Mark complete's board test ("a DCDB, ACDB or ACCB line with a quantity") did not take
    them as the site's ACDB.

No rule changes: the DW-16 file is the DW-12 file with the two codes added to that group.

Covered: the file (DW-12's with only that group changed; the default moved; the checksum
production must print); R20 counting both, at the two real sites' shapes, and nothing else on
those sheets changing; a BOQ whose only ACDB is OPX-279 passing the board test, through the
helper and the workspace route; every rule unchanged on DW-6's 25 anonymised real sheets; the
loader on the production state (DW-12 loaded): one group update, no rule row written, DW-12's
R11 unchanged, then nothing to do.

THE FIGURE AND MARK COMPLETE TESTS LOAD THE REAL FILE (DEFAULT_FILE) through the loader, so
taking OPX-280 (or OPX-279) back out of the group in it is what turns them red (the red check).
"""
import json
from decimal import Decimal
from pathlib import Path

from django.contrib import messages
from django.urls import reverse

from .boq_formulas import evaluate, load_rules
from .management.commands.load_formula_rules import (
    DEFAULT_FILE, _db_definition, _file_definition, parse_rules, read_file,
)
from .models import (
    BOQFormulaRule, BOQItemGroup, BOQItemMaster, DesignAttempt, boq_minimum_content_gaps,
)
from .tests_b2c_rules import B2cBase
from .tests_dw6_inc2p import BASELINE_FILE

D = Decimal

#: The file before DW-16: the database state production has (DW-12 loaded).
DW12_FILE = Path(DEFAULT_FILE).parent / 'dw12_formula_rules_2dec.json'

#: The parsed-rules checksum of the DW-16 file: what the production dry run must print.
DW16_CHECKSUM = '2a883eb6de32509b1240c0ec79aca9513aa20b70cfd3228825fc71c24bb73c10'

NEW_ACDBS = ['OPX-279', 'OPX-280']
ACDB_GROUP = 'all ACDBs'

#: The two real sites' inverter/board lines (6 Dec production dump): one OPX-018 inverter
#: and one OPX-004 DCDB each, plus the new ACDBs.
JKKTH142 = {'OPX-018': 1, 'OPX-004': 1, 'OPX-279': 1, 'OPX-280': 1}
JKUDH046 = {'OPX-018': 1, 'OPX-004': 1, 'OPX-279': 1}


def parsed(path=DEFAULT_FILE):
    return parse_rules(Path(path).read_bytes())


def make_new_acdbs(test):
    """OPX-279 and OPX-280 as catalogue rows, whatever the file names. make_catalogue()
    builds only the codes the default file names, so without this the red check (an item
    taken out of the group) would fail on a missing item instead of on R20's figure, as
    tests_b2c_rules' EXTRA_CODES does for OPX-218."""
    for code in NEW_ACDBS:
        test.opx[code], _ = BOQItemMaster.objects.get_or_create(code=code, defaults={
            'description': f'{code} ACDB (For 60KW INV)', 'unit': 'Nos', 'project_type': 'OPEX',
            'category': 'ACDB', 'sort_order': int(code[4:]) * 10, 'is_active': True})


def group(name, path=DEFAULT_FILE):
    return next(g for g in parsed(path)[0] if g['name'] == name)


# ═════════════════════════════════════════════════════════════════════════════
# The file (T1)
# ═════════════════════════════════════════════════════════════════════════════

class FileTests(B2cBase):

    def test_the_default_is_the_dw16_file(self):
        self.assertEqual(Path(DEFAULT_FILE).name, 'dw16_formula_rules_7dec.json')
        self.assertEqual(read_file(DEFAULT_FILE)[2], DW16_CHECKSUM)
        self.assertTrue(DW12_FILE.is_file())

    def test_it_is_the_dw12_file_with_only_the_two_acdbs_added(self):
        groups12, rules12 = parsed(DW12_FILE)
        groups16, rules16 = parsed()
        # Every rule exactly as DW-12's: no rule change (MODE).
        self.assertEqual(rules16, rules12)
        # Every other group exactly as DW-12's, in the same order.
        self.assertEqual([g['name'] for g in groups16], [g['name'] for g in groups12])
        self.assertEqual([g for g in groups16 if g['name'] != ACDB_GROUP],
                         [g for g in groups12 if g['name'] != ACDB_GROUP])
        old, new = group(ACDB_GROUP, DW12_FILE), group(ACDB_GROUP)
        self.assertEqual(new['members'], old['members'] + NEW_ACDBS)
        self.assertEqual({k: v for k, v in new.items() if k != 'members'},
                         {k: v for k, v in old.items() if k != 'members'})

    def test_the_acdb_group_stays_closed(self):
        # Closed: the file's list is the whole list (only "all modules" is open).
        self.assertFalse(group(ACDB_GROUP).get('open', False))

    def test_only_r20_reads_the_acdb_group(self):
        readers = [r['key'] for r in parsed()[1]
                   if any(d.get('group') == ACDB_GROUP for d in r['drivers'])]
        self.assertEqual(readers, ['R20'])


# ═════════════════════════════════════════════════════════════════════════════
# R20 counts both (T2)
# ═════════════════════════════════════════════════════════════════════════════

class FigureTests(B2cBase):

    def setUp(self):
        super().setUp()
        make_new_acdbs(self)
        self.load('--apply')

    def test_r20_counts_each_new_acdb(self):
        self.assertEqual(self.calc({'OPX-279': 1})['R20'], D(8))          # 4 x 1 + 4
        self.assertEqual(self.calc({'OPX-280': 1})['R20'], D(8))
        self.assertEqual(self.calc({'OPX-279': 2, 'OPX-280': 3})['R20'], D(24))

    def test_the_two_real_sites(self):
        self.assertEqual(self.calc(JKKTH142)['R20'], D(20))
        self.assertEqual(self.calc(JKUDH046)['R20'], D(16))

    def test_it_was_12_on_the_dw12_file_and_only_r20_moves(self):
        after = {name: self.calc(sheet) for name, sheet in
                 (('JKKTH142', JKKTH142), ('JKUDH046', JKUDH046))}
        self.load('--apply', path=str(DW12_FILE))
        before = {name: self.calc(sheet) for name, sheet in
                  (('JKKTH142', JKKTH142), ('JKUDH046', JKUDH046))}
        for name in after:
            with self.subTest(site=name):
                self.assertEqual(before[name]['R20'], D(12))
                changed = {k for k in after[name] if after[name][k] != before[name][k]}
                self.assertEqual(changed, {'R20'})

    def test_the_older_acdbs_count_as_before(self):
        self.assertEqual(self.calc({'OPX-039': 1, 'OPX-242': 2})['R20'], D(16))


# ═════════════════════════════════════════════════════════════════════════════
# Mark complete takes OPX-279 as the site's ACDB (T2)
# ═════════════════════════════════════════════════════════════════════════════

class MarkCompleteTests(B2cBase):
    """A BOQ with a module, an inverter and a structure line, and OPX-279 as its only
    board: no DCDB, no other ACDB, no ACCB. Only the board test is in question."""

    def setUp(self):
        super().setUp()
        make_new_acdbs(self)
        self.load('--apply')
        for code, quantity in (('OPX-001', 120), ('OPX-018', 1), ('OPX-023', 10),
                               ('OPX-279', 1)):
            self._line(code, quantity)
        self._login(self.designer)

    def workspace_post(self):
        return self.client.post(
            reverse('design_boq_complete', kwargs={'project_id': self.site.project_id}),
            {'boq_remarks': ''}, follow=True)

    def errors(self, response):
        # By level, not tag: settings.MESSAGE_TAGS maps ERROR to Bootstrap's 'danger'.
        return [str(m) for m in response.context['messages'] if m.level == messages.ERROR]

    def stamped(self):
        attempt = DesignAttempt.objects.filter(assignment=self.assignment).first()
        return attempt is not None and attempt.boq_submitted_at is not None

    def test_the_board_test_passes(self):
        self.assertEqual(boq_minimum_content_gaps(self._boq()), [])

    def test_opx_280_alone_passes_too(self):
        self._lines('OPX-279')[0].delete()
        self._line('OPX-280', 1)
        self.assertEqual(boq_minimum_content_gaps(self._boq()), [])

    def test_on_the_dw12_file_it_was_refused_for_the_board(self):
        self.load('--apply', path=str(DW12_FILE))
        self.assertEqual(boq_minimum_content_gaps(self._boq()), ['no_dcdb_acdb_accb'])

    def test_the_workspace_route_stamps(self):
        response = self.workspace_post()
        self.assertEqual(self.errors(response), [])
        self.assertTrue(self.stamped())


# ═════════════════════════════════════════════════════════════════════════════
# Every rule, exactly as before, on every other real sheet (T2)
# ═════════════════════════════════════════════════════════════════════════════

class UnchangedRulesTests(B2cBase):
    """DW-6's 25 anonymised real sheets evaluated with the DW-12 file and then the DW-16
    file: every rule gives the same quantity, figure, explanation, override flag and
    warnings. None of them carries OPX-279 or OPX-280."""

    def test_every_rule_is_unchanged_on_25_real_sheets(self):
        sheets = json.loads(BASELINE_FILE.read_text(encoding='utf-8'))['sheets']
        self.assertEqual(len(sheets), 25)
        for sheet in sheets:
            self.assertFalse(set(NEW_ACDBS) & (set(sheet['quantities']) | set(sheet['overrides'])))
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

        self.load('--apply', path=str(DW12_FILE))
        before = run()
        self.load('--apply')
        after = run()
        for n, (old, new) in enumerate(zip(before, after)):
            with self.subTest(sheet=n):
                self.assertEqual(new, old)
        self.assertEqual(sum(len(s) for s in after), 25 * 40)


# ═════════════════════════════════════════════════════════════════════════════
# The loader on the production state (T2)
# ═════════════════════════════════════════════════════════════════════════════

class LoaderTests(B2cBase):
    """Production has the DW-12 file loaded: one group update, no rule written, then
    nothing to do."""

    def members(self):
        return {g.name: sorted(g.members.values_list('item__code', flat=True))
                for g in BOQItemGroup.objects.all()}

    def test_the_production_plan_then_apply_then_nothing_to_do(self):
        self.load('--apply', path=str(DW12_FILE))
        rules_before = sorted(BOQFormulaRule.objects.values_list('pk', 'is_active', 'target_id'))
        members_before = self.members()

        dry = self.load()
        self.assertIn(f'checksum (parsed rules): {DW16_CHECKSUM}', dry)
        self.assertIn('Summary: rules same 40; groups same 6, update 1', dry)
        self.assertIn(f'update  {ACDB_GROUP}  add OPX-279, OPX-280', dry)

        applied = self.load('--apply')
        self.assertIn('Written: 1 group update', applied)
        self.assertIn('Summary: rules same 40; groups same 7', self.load())

        # No rule row created, retired or switched (MODE: no rule change).
        self.assertEqual(
            sorted(BOQFormulaRule.objects.values_list('pk', 'is_active', 'target_id')),
            rules_before)
        # Only the ACDB group moved, by exactly the two codes.
        members_after = self.members()
        self.assertEqual(sorted(set(members_after[ACDB_GROUP]) - set(members_before[ACDB_GROUP])),
                         NEW_ACDBS)
        members_after[ACDB_GROUP] = [c for c in members_after[ACDB_GROUP] if c not in NEW_ACDBS]
        self.assertEqual(members_after, members_before)

    def test_dw12s_rule_is_unchanged(self):
        self.load('--apply', path=str(DW12_FILE))
        self.load('--apply')
        r11 = next(r for r in parsed(DW12_FILE)[1] if r['key'] == 'R11')
        rule = (BOQFormulaRule.objects.filter(target__code='OPX-174', is_active=True)
                .prefetch_related('drivers__item', 'drivers__group').get())
        self.assertEqual(_db_definition(rule), _file_definition(r11))
        self.assertEqual(r11, next(r for r in parsed()[1] if r['key'] == 'R11'))
