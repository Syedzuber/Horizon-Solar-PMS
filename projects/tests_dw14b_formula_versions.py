"""
DW-14B — formula versions, the publish service, the preview and the loader guard.

Covered (T7): the three file commands with no versions (as before) and with one (refused,
nothing written, the default file and an older one); start_formula_versions (40, a second run
nothing, refused when the live rules differ, the dry run writes nothing); DW-11's and DW-12's
changes published as edits giving what the loader gave; a new rule; switch off and back on;
go back to v1; Addition A (two drafts from v1); every refusal, with nothing written; a
published version never changed or deleted; a failure halfway leaving the live rules as they
were; no BOQ line, recalculation record or notification written; the preview (typed figures,
overrides, chain effects, the open / PM approval / released / other split, a fixed query
count); the export and its checksum; the activity codes and their labels.

The two-connection lock check (a save during a publish waits, then uses the new rules) needs
row locks, which SQLite lacks: it is run on local Postgres in T8 instead.
"""
import json
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext

from . import formula_versions as fv
from .activity_codes import NON_ACTIVITY_CODES
from .boq_formulas import evaluate, load_rules
from .formula_checks import GUARD_NOTICE, LOCKED_KEYS
from .management.commands.load_formula_rules import (
    DEFAULT_FILE, _db_definition, _file_definition, read_file,
)
from .models import (
    ActivityLog, BOQ, BOQFormulaRule, BOQFormulaVersion, BOQItem, BOQItemGroup,
    BOQItemGroupMember, BOQItemMaster, BOQLineOverride, BOQRecalculation,
    DESIGN_AWAITING_PM_APPROVAL, DESIGN_IN_DESIGN, DESIGN_RELEASED,
    FORMULA_VERSION_DRAFT, FORMULA_VERSION_PUBLISHED, FORMULA_VERSION_RETURNED,
    FORMULA_VERSION_SUBMITTED, FormulaVersionImmutableError, MODULE_GROUP_NAME, Notification,
)
from .report_activity import action_category, action_kind_label
from .tests_b2c_rules import B2cBase, rules_data
from .tests_boq_formula_apply import _profile
from .tests_dw6_inc2p import BASELINE_FILE

D = Decimal
DATA = Path(DEFAULT_FILE).parent
DW6_FILE = DATA / 'dw6_formula_rules_27nov.json'
DW11_FILE = DATA / 'dw11_formula_rules_30nov.json'
DW12_FILE = DATA / 'dw12_formula_rules_2dec.json'
DW16_CHECKSUM = '2a883eb6de32509b1240c0ec79aca9513aa20b70cfd3228825fc71c24bb73c10'


class VersionBase(B2cBase):
    """The DW-16 file loaded (as production), the users the refusals need, helpers."""

    def setUp(self):
        super().setUp()
        self.load('--apply')
        self.admin_role = _profile('fxadmin', 'Admin')
        self.root = _profile('fxroot', 'Admin')
        self.root.user.is_superuser = True
        self.root.user.is_staff = True
        self.root.user.save()

    # -- helpers ------------------------------------------------------------------------

    def start(self, path=None):
        """Starting versions as the command makes them (on DEFAULT_FILE), or from `path`."""
        if path is None:
            out = StringIO()
            call_command('start_formula_versions', '--apply', '--as', 'fxhead', stdout=out)
            return out.getvalue()
        return fv.start_versions(Path(path), profile=self.head)

    def live(self, key):
        return fv.live_version(key)

    def draft(self, key, user=None, **changes):
        """A draft of `key` from its live version with `changes` to the definition."""
        live = self.live(key)
        definition = dict(live.definition)
        definition.update(changes)
        return fv.draft_version(user=(user or self.head).user, definition=definition,
                                based_on=live)

    def publish(self, version, user=None, reason='Praveen asked'):
        preview = fv.preview_version(version)
        return fv.publish_version(version, user=(user or self.head).user, reason=reason,
                                  preview=preview)

    def state(self):
        """Everything a refused publish must leave as it was."""
        return (fv.live_fingerprint(), BOQFormulaRule.objects.count(),
                list(BOQFormulaVersion.objects.order_by('pk').values_list('pk', 'status')),
                ActivityLog.objects.count())

    def assertRefused(self, version, words, user=None, reason='Praveen asked', preview=None):
        before = self.state()
        preview = preview or fv.preview_version(version)
        with self.assertRaises(fv.FormulaRefused) as caught:
            fv.publish_version(version, user=(user or self.head).user, reason=reason,
                               preview=preview)
        self.assertIn(words, caught.exception.message)
        self.assertEqual(self.state(), before)
        return caught.exception.message

    def calc_codes(self, sheet):
        """{item code: quantity} from the live rules for a sheet {code: qty}: for a rule
        whose key the rules file does not know (R26)."""
        rules = load_rules('OPEX')
        pk = {code: m.pk for code, m in self.opx.items()}
        got = evaluate({pk[c]: D(str(q)) for c, q in sheet.items()}, rules)
        return {rules.codes[i]: r.quantity for i, r in got.items()}

    def rule_of(self, code):
        return BOQFormulaRule.objects.filter(target__code=code, is_active=True).first()


# ═════════════════════════════════════════════════════════════════════════════
# No versions: the three commands behave as today (V11)
# ═════════════════════════════════════════════════════════════════════════════

class NoVersionTests(VersionBase):

    def test_the_loader_dry_run_and_apply_say_nothing_new(self):
        self.assertEqual(BOQFormulaVersion.objects.count(), 0)
        out = self.load()
        self.assertIn('Summary: rules same 40; groups same 7', out)
        self.assertNotIn('NOTE', out)
        out = self.load('--apply')
        self.assertIn('Written: nothing', out)

    def test_seed_formula_demo_refuses_for_its_own_reason_only(self):
        # Tests run with DEBUG off: the command's own interlock, not the guard.
        with self.assertRaises(CommandError) as caught:
            call_command('seed_formula_demo', '--remove', stdout=StringIO())
        self.assertNotIn('in charge', str(caught.exception))

    def test_apply_dw5_modules_is_not_guarded(self):
        try:
            call_command('apply_dw5_modules', stdout=StringIO())
        except CommandError as exc:
            self.assertNotIn('in charge', str(exc))


# ═════════════════════════════════════════════════════════════════════════════
# start_formula_versions (V10)
# ═════════════════════════════════════════════════════════════════════════════

class StartTests(VersionBase):

    def test_dry_run_writes_nothing(self):
        out = StringIO()
        call_command('start_formula_versions', stdout=out)
        self.assertIn('Would create: 40 starting version(s).', out.getvalue())
        self.assertEqual(BOQFormulaVersion.objects.count(), 0)

    def test_creates_40_then_a_second_run_does_nothing(self):
        fingerprint = fv.live_fingerprint()
        out = self.start()
        self.assertIn('Created: 40 starting version(s).', out)
        _groups, rules, sha = read_file(DEFAULT_FILE)
        versions = list(BOQFormulaVersion.objects.order_by('pk'))
        self.assertEqual([v.key for v in versions], [r['key'] for r in rules])
        for version, entry in zip(versions, rules):
            self.assertEqual((version.number, version.status, version.target.code),
                             (1, FORMULA_VERSION_PUBLISHED, entry['target']))
            self.assertEqual(version.definition['excel'],
                             {'row': entry['excel']['row'], 'formula': entry['excel']['formula']})
            self.assertEqual(version.rule, self.rule_of(entry['target']))
            self.assertEqual(version.published_by, self.head)
            self.assertIn(sha[:12], version.reason)
        # The live rules are untouched; exactly one activity entry, a non-activity code.
        self.assertEqual(fv.live_fingerprint(), fingerprint)
        entry = ActivityLog.objects.get(action_code=fv.STARTED_ACTION_CODE)
        self.assertIsNone(entry.project)
        out = self.start()
        self.assertIn('already exist: nothing to do', out)
        self.assertEqual(BOQFormulaVersion.objects.count(), 40)
        self.assertEqual(ActivityLog.objects.filter(action_code=fv.STARTED_ACTION_CODE).count(), 1)

    def test_refused_when_a_rule_differs_from_the_file(self):
        data = rules_data()
        r20 = next(r for r in data['rules'] if r['key'] == 'R20')
        r20['constant'] = '0'
        self.load('--apply', path=self.write_rules(data))
        with self.assertRaises(CommandError):
            self.start()
        self.assertEqual(BOQFormulaVersion.objects.count(), 0)

    def test_refused_when_the_open_group_has_an_extra_member(self):
        group = BOQItemGroup.objects.get(name=MODULE_GROUP_NAME)
        BOQItemGroupMember(group=group, item=self.opx['OPX-144']).save()
        out = StringIO()
        with self.assertRaises(CommandError):
            call_command('start_formula_versions', stdout=out)
        self.assertIn("group 'all modules'", out.getvalue())
        self.assertEqual(BOQFormulaVersion.objects.count(), 0)

    def test_apply_needs_as(self):
        with self.assertRaises(CommandError):
            call_command('start_formula_versions', '--apply', stdout=StringIO())


# ═════════════════════════════════════════════════════════════════════════════
# The guard (V11)
# ═════════════════════════════════════════════════════════════════════════════

class GuardTests(VersionBase):

    def setUp(self):
        super().setUp()
        self.start()
        self.before = self.state()

    def assertNothingWritten(self):
        self.assertEqual(self.state(), self.before)

    def test_loader_apply_is_refused_with_the_default_and_an_older_file(self):
        for path in (str(DEFAULT_FILE), str(DW12_FILE)):
            with self.subTest(path=path), self.assertRaises(CommandError) as caught:
                self.load('--apply', path=path)
            self.assertIn('in charge', str(caught.exception))
            self.assertNothingWritten()

    def test_loader_deactivate_apply_is_refused_and_its_dry_run_notes_it(self):
        with self.assertRaises(CommandError):
            self.load('--deactivate', 'R15', '--apply')
        self.assertNothingWritten()
        out = self.load('--deactivate', 'R15')
        self.assertIn('NOTE: ' + GUARD_NOTICE.format(n=40), out)
        self.assertNothingWritten()

    def test_the_loader_dry_run_still_compares(self):
        out = self.load()
        self.assertIn('NOTE: ' + GUARD_NOTICE.format(n=40), out)
        self.assertIn('Summary: rules same 40; groups same 7', out)
        out = self.load(path=str(DW12_FILE))
        self.assertIn('remove OPX-279, OPX-280', out)
        self.assertNothingWritten()

    def test_apply_dw5_modules_is_refused_dry_run_included(self):
        for args in ((), ('--apply',)):
            with self.subTest(args=args), self.assertRaises(CommandError) as caught:
                call_command('apply_dw5_modules', *args, stdout=StringIO())
            self.assertIn('in charge', str(caught.exception))
        self.assertNothingWritten()

    def test_seed_formula_demo_is_refused_both_ways(self):
        for args in (('--site', 'FX-A'), ('--remove',)):
            with self.subTest(args=args), self.assertRaises(CommandError) as caught:
                call_command('seed_formula_demo', *args, stdout=StringIO())
            self.assertIn('in charge', str(caught.exception))
        self.assertNothingWritten()



class DraftOnlyGuardTests(VersionBase):

    def test_a_single_draft_switches_the_guard_on(self):
        # "Once ANY version exists": a draft counts, before any starting version.
        BOQFormulaVersion.objects.create(
            key='R26', number=1, target=self.opx['OPX-144'], definition={'summary': 'x'},
            drafted_by=self.designer, drafted_by_name='x')
        with self.assertRaises(CommandError) as caught:
            self.load('--apply')
        self.assertIn(GUARD_NOTICE.format(n=1), str(caught.exception))


# ═════════════════════════════════════════════════════════════════════════════
# Publishing (V8)
# ═════════════════════════════════════════════════════════════════════════════

class Dw11Dw12AsEditsTests(VersionBase):
    """DW-11's (R1) and DW-12's (R11) changes, published as edits on the rules as they were
    before DW-11, give exactly what the loader gave from the DW-11 and DW-12 files."""

    def test_same_rules_and_figures_as_the_loader(self):
        dw11 = json.loads(DW11_FILE.read_text(encoding='utf-8'))
        dw6 = json.loads(DW6_FILE.read_text(encoding='utf-8'))
        before11 = json.loads(json.dumps(dw11))
        index = next(n for n, r in enumerate(before11['rules']) if r['key'] == 'R1')
        before11['rules'][index] = next(r for r in dw6['rules'] if r['key'] == 'R1')
        path = self.write_rules(before11, 'pre_dw11.json')
        self.load('--apply', path=path)
        self.start(path)
        self.assertEqual(self.calc({'OPX-175': 2, 'OPX-176': 1})['R1'], D(15))

        _g, rules12, _s = read_file(DW12_FILE)
        def formula(entry):
            return {k: v for k, v in entry.items() if k not in ('key', 'excel')}

        self.publish(self.draft('R1', **formula(next(r for r in dw11['rules']
                                                      if r['key'] == 'R1'))))
        dw12 = json.loads(DW12_FILE.read_text(encoding='utf-8'))
        self.publish(self.draft('R11', **formula(next(r for r in dw12['rules']
                                                       if r['key'] == 'R11'))))

        # The live rules are now exactly the DW-12 file's: the loader's dry run says so.
        out = self.load(path=str(DW12_FILE))
        self.assertIn('Summary: rules same 40; groups same 7', out)
        for entry in rules12:
            self.assertEqual(_db_definition(BOQFormulaRule.objects.prefetch_related(
                'drivers__item', 'drivers__group').get(target__code=entry['target'],
                                                       is_active=True)),
                             _file_definition(entry))
        self.assertEqual(self.calc({'OPX-175': 2, 'OPX-176': 1})['R1'], D(5))
        self.assertEqual(self.calc({'OPX-168': '280.5'})['R11'], D(281))
        # An edited version carries no Excel reference (Q10).
        self.assertEqual(self.live('R1').definition['excel'], fv.NO_EXCEL)


class PublishTests(VersionBase):

    def setUp(self):
        super().setUp()
        self.start()
        self.start_fingerprint = fv.live_fingerprint()
        self.start_rules = dict(BOQFormulaRule.objects.filter(is_active=True)
                                .values_list('target__code', 'pk'))

    def test_an_edit_then_go_back_to_v1(self):
        self._line('OPX-012', 2)
        self._line('OPX-194', 12)
        v2 = self.draft('R20', constant='0')
        self.assertEqual((v2.number, v2.based_on, v2.replaces), (2, self.live('R20'), self.live('R20')))
        before = self.calc({'OPX-012': 2})['R20']
        self.publish(v2)
        self.assertEqual(self.calc({'OPX-012': 2})['R20'], before - 4)
        self.assertNotEqual(self.rule_of('OPX-194').pk, self.start_rules['OPX-194'])
        v2.refresh_from_db()
        self.assertEqual((v2.status, v2.rule), (FORMULA_VERSION_PUBLISHED, self.rule_of('OPX-194')))
        self.assertEqual(v2.preview['lines'], {'down': 1})

        v1 = BOQFormulaVersion.objects.get(key='R20', number=1)
        v3 = fv.go_back(v1, user=self.designer.user)
        fv.submit_version(v3)
        self.assertEqual((v3.based_on, v3.replaces), (v1, v2))
        self.assertEqual(v3.definition['excel'], v1.definition['excel'])
        self.publish(v3)
        # The v1 row is switched back on (Q4): every rule row and the fingerprint are back.
        self.assertEqual(self.calc({'OPX-012': 2})['R20'], before)
        self.assertEqual(dict(BOQFormulaRule.objects.filter(is_active=True)
                              .values_list('target__code', 'pk')), self.start_rules)
        self.assertEqual(fv.live_fingerprint(), self.start_fingerprint)
        self.assertEqual(fv.export_rules().checksum, DW16_CHECKSUM)

    def test_one_activity_entry_with_before_and_after(self):
        v2 = self.draft('R20', constant='0')
        self.publish(v2, reason='The + 4 was for nothing')
        entry = ActivityLog.objects.get(action_code=fv.PUBLISHED_ACTION_CODE)
        self.assertIn('Formula R20 v2 (OPX-194) published by Fxhead', entry.action)
        self.assertIn('x 4 + 4, round up → ', entry.action)
        self.assertIsNone(entry.project)
        self.assertEqual(entry.actor, self.head)

    def test_a_new_rule_takes_the_next_key(self):
        self._line('OPX-012', 3)
        self._line('OPX-144', 7)
        v = fv.draft_version(user=self.head.user, target=self.opx['OPX-144'], definition={
            'unit': 'Meter', 'summary': '5 m of flexible conduit per inverter',
            'drivers': [{'group': 'all inverters', 'weight': '1', 'label': ''}],
            'multiplier': '5', 'divisor': '1', 'constant': '0', 'rounding': 'up',
            'floor_one_when_driven': True, 'active': True})
        self.assertEqual((v.key, v.number, v.replaces, v.definition['excel']),
                         ('R26', 1, None, fv.NO_EXCEL))
        preview = fv.preview_version(v)
        self.assertEqual(preview.typed, [('FX-A', DESIGN_IN_DESIGN, 'OPX-144', D(7), D(15))])
        fv.publish_version(v, user=self.head.user, reason='New rule', preview=preview)
        self.assertEqual(self.calc_codes({'OPX-012': 3})['OPX-144'], D(15))
        self.assertEqual(fv.export_rules().data['rules'][-1]['key'], 'R26')
        # Keys are never reused, even one that only ever had a draft.
        fv.draft_version(user=self.head.user, target=self.opx['OPX-218'],
                         definition={'summary': 'x'})
        self.assertEqual(fv.next_free_key(), 'R28')

    def test_switch_off_then_back_on(self):
        line = self._line('OPX-186', 1)
        original = self.rule_of('OPX-186')
        off = fv.draft_switch('R15', user=self.designer.user, active=False)
        fv.submit_version(off)
        self.publish(off)
        off.refresh_from_db()
        # Stored as a published version saying "active": false, with no rule row; the row
        # is retired; the line keeps its quantity and is an ordinary line.
        self.assertEqual((off.definition['active'], off.rule), (False, None))
        self.assertIsNone(self.rule_of('OPX-186'))
        original.refresh_from_db()
        self.assertFalse(original.is_active)
        line.refresh_from_db()
        self.assertEqual(line.boq_quantity, D(1))
        self.assertNotIn('R15', self.calc({}))
        v1 = BOQFormulaVersion.objects.get(key='R15', number=1)
        self.assertEqual(off.definition['excel'], v1.definition['excel'])

        on = fv.draft_switch('R15', user=self.head.user, active=True)
        self.publish(on)
        self.assertEqual(self.rule_of('OPX-186').pk, original.pk)
        self.assertEqual(self.calc({})['R15'], D(1))
        self.assertEqual(fv.live_fingerprint(), self.start_fingerprint)

    def test_two_drafts_from_v1_the_second_is_refused(self):
        # DW-14D (L2): an item has one open change at a time, so the second draft from v1
        # is made after the first is published and then pointed back at v1, as a draft
        # made before that publish would be.
        a = self.draft('R20', constant='0')
        v1 = a.replaces
        self.publish(a)
        b = self.draft('R20', user=self.designer, constant='8')
        BOQFormulaVersion.objects.filter(pk=b.pk).update(replaces=v1)
        b.refresh_from_db()
        fv.submit_version(b)
        self.assertEqual(a.replaces, b.replaces)
        self.assertRefused(b, fv.REPLACED)
        b.delete()
        # Going back to v1 still works.
        v1 = BOQFormulaVersion.objects.get(key='R20', number=1)
        self.publish(fv.go_back(v1, user=self.head.user))
        self.assertEqual(fv.live_fingerprint(), self.start_fingerprint)

    def test_no_boq_line_record_or_notification_is_written(self):
        self._line('OPX-012', 2)
        self._line('OPX-194', 12)
        counts = (BOQItem.objects.count(), BOQRecalculation.objects.count(),
                  Notification.objects.count(),
                  list(BOQItem.objects.order_by('pk').values_list('pk', 'boq_quantity')))
        self.publish(self.draft('R20', constant='0'))
        self.assertEqual((BOQItem.objects.count(), BOQRecalculation.objects.count(),
                          Notification.objects.count(),
                          list(BOQItem.objects.order_by('pk').values_list('pk', 'boq_quantity'))),
                         counts)

    def test_a_failure_halfway_leaves_the_live_rules_as_they_were(self):
        v2 = self.draft('R20', constant='0')
        preview = fv.preview_version(v2)
        before = self.state()
        with mock.patch.object(fv, '_create_rule', side_effect=RuntimeError('disk full')):
            with self.assertRaises(RuntimeError):
                fv.publish_version(v2, user=self.head.user, reason='x', preview=preview)
        self.assertEqual(self.state(), before)
        self.assertTrue(self.rule_of('OPX-194').is_active)
        v2.refresh_from_db()
        self.assertEqual(v2.status, FORMULA_VERSION_DRAFT)


class RefusalTests(VersionBase):

    def setUp(self):
        super().setUp()
        self.start()

    def test_only_the_design_head_on_an_active_account(self):
        v = self.draft('R20', constant='0')
        fv.submit_version(v)
        for who in (self.designer, self.qc, self.admin_role, self.root):
            with self.subTest(who=who.user.username):
                self.assertRefused(v, fv.HEAD_ONLY, user=who)
        self.head.user.is_active = False
        self.head.user.save()
        self.assertRefused(v, fv.HEAD_ONLY)

    def test_a_blank_reason(self):
        self.assertRefused(self.draft('R20', constant='0'), fv.REASON_NEEDED, reason='  ')

    def test_a_stale_fingerprint(self):
        a = self.draft('R20', constant='0')
        stale = fv.preview_version(a)
        self.publish(self.draft('R13', multiplier='2'))
        self.assertRefused(a, fv.STALE, preview=stale)

    def test_a_catalogue_module_sync_makes_the_preview_stale(self):
        a = self.draft('R20', constant='0')
        stale = fv.preview_version(a)
        BOQItemGroupMember(group=BOQItemGroup.objects.get(name=MODULE_GROUP_NAME),
                           item=self.opx['OPX-144']).save()
        self.assertRefused(a, fv.STALE, preview=stale)

    def test_a_draft_edited_after_its_preview(self):
        a = self.draft('R20', constant='0')
        stale = fv.preview_version(a)
        a.definition = {**a.definition, 'constant': '1'}
        a.save()
        self.assertRefused(a, fv.STALE, preview=stale)

    def test_a_loop(self):
        message = self.assertRefused(
            self.draft('R13', drivers=[{'item': 'OPX-185', 'unit': 'Meter', 'label': ''}]),
            'loop')
        self.assertIn('OPX-184', message)

    def test_a_negative_number(self):
        draft = self.draft('R20', constant='-1')
        self.assertRefused(draft, 'must be 0 or more')
        draft.delete()      # DW-14D (L2): one open change per item
        self.assertRefused(self.draft('R20', multiplier='-4'), 'must be 0 or more')
        self.assertRefused(
            self.draft('R5', drivers=[{'item': 'OPX-130', 'unit': 'Meter', 'weight': '-1'}]),
            'must be 0 or more')

    def test_a_zero_divisor(self):
        self.assertRefused(self.draft('R20', divisor='0'), 'the divisor must be above 0')

    def test_a_second_rule_for_an_item(self):
        # The draft helpers keep a target on one key; a version written past them with a
        # new key for a calculated item is refused at publish.
        v = BOQFormulaVersion.objects.create(
            key='R26', number=1, target=self.opx['OPX-194'],
            definition={**self.live('R20').definition, 'key': 'R26'},
            status=FORMULA_VERSION_SUBMITTED, drafted_by=self.designer, drafted_by_name='x')
        self.assertRefused(v, 'at most one rule')

    def test_a_module_or_mandatory_or_retired_target(self):
        cases = (('OPX-901', 'is_module', True, 'module item'),
                 ('OPX-902', 'is_mandatory', True, 'mandatory'),
                 ('OPX-903', 'is_active', False, 'retired'))
        for code, name, value, words in cases:
            with self.subTest(name=name):
                item = BOQItemMaster.objects.create(
                    code=code, description='x', unit='Nos',
                    project_type='OPEX', category='BOS', sort_order=900, **{name: value})
                v = fv.draft_version(user=self.head.user, target=item, definition={
                    'unit': 'Nos', 'summary': 'x', 'drivers': [{'group': 'all inverters'}],
                    'multiplier': '1', 'divisor': '1', 'constant': '0', 'rounding': 'up',
                    'floor_one_when_driven': True, 'active': True})
                self.assertRefused(v, words)

    def test_a_unit_changed_since_the_draft(self):
        v = self.draft('R20', constant='0')
        BOQItemMaster.objects.filter(code='OPX-194').update(unit='Set')
        self.assertRefused(v, 'in Set in the catalogue, not Nos')

    def test_a_locked_rule_switch_off_included(self):
        for key in sorted(LOCKED_KEYS):
            with self.subTest(key=key):
                draft = fv.draft_switch(key, user=self.head.user, active=False)
                self.assertRefused(draft, 'locked')
                draft.delete()      # DW-14D (L2): one open change per item
        self.assertRefused(self.draft('R24', multiplier='2'), 'locked')

    def test_a_rule_that_overflows_on_one_boq_names_the_site(self):
        # 200 inverters x 999999 is past what a BOQ line holds (99,999,999.99).
        self._line('OPX-012', 200)
        message = self.assertRefused(self.draft('R20', multiplier='999999'),
                                     "stop FX-A's BOQ from saving")
        self.assertIn('Nothing was published', message)

    def test_whose_draft_and_which_status(self):
        others = self.draft('R20', user=self.designer, constant='0')
        self.assertRefused(others, 'only a submitted version, or your own draft')
        returned = self.draft('R13', user=self.designer, multiplier='2')
        BOQFormulaVersion.objects.filter(pk=returned.pk).update(status=FORMULA_VERSION_RETURNED)
        returned.refresh_from_db()
        self.assertRefused(returned, 'cannot be published')
        v1 = self.live('R9')
        self.assertRefused(v1, 'cannot be published')

    def test_newly_below_zero_is_found_even_when_at_least_1_hides_it(self):
        # V5 keeps an edited rule from going below 0, so this is the check underneath it:
        # R1 = 5 x ESE - 10 gives -5 on one arrester, and "at least 1" would write 1.
        self._line('OPX-176', 1)
        v = self.draft('R1', constant='0')
        proposal = fv._propose(v)
        spec = next(s for s in proposal.proposed.rules if s.target_code == 'OPX-089')
        from dataclasses import replace
        bad = replace(spec, constant=D(-10))
        proposal.proposed = replace(proposal.proposed, rules=tuple(
            bad if s is spec else s for s in proposal.proposed.rules))
        boqs, sheets, ordered = fv._load_boqs()
        failures, below = fv._compare(proposal, boqs, sheets, ordered)
        self.assertEqual(failures, [])
        self.assertEqual([(site, code, raw) for site, code, raw in below],
                         [('FX-A', 'OPX-089', D(-5))])
        self.assertIn('OPX-089 would work out below 0 on FX-A (-5)',
                      fv._failure_text(failures, below))


class ImmutableTests(VersionBase):

    def setUp(self):
        super().setUp()
        self.start()
        self.v1 = self.live('R20')

    def test_a_published_version_is_never_changed_or_deleted(self):
        self.v1.reason = 'rewritten'
        with self.assertRaises(FormulaVersionImmutableError):
            self.v1.save()
        with self.assertRaises(FormulaVersionImmutableError):
            self.v1.delete()
        qs = BOQFormulaVersion.objects.filter(pk=self.v1.pk)
        with self.assertRaises(FormulaVersionImmutableError):
            qs.update(reason='rewritten')
        with self.assertRaises(FormulaVersionImmutableError):
            qs.delete()
        with self.assertRaises(FormulaVersionImmutableError):
            BOQFormulaVersion.objects.bulk_update([self.v1], ['reason'])
        self.v1.refresh_from_db()
        self.assertIn('Starting version', self.v1.reason)

    def test_a_draft_can_be_changed_and_deleted(self):
        draft = fv.draft_version(user=self.designer.user, definition=self.v1.definition,
                                 based_on=self.v1)
        draft.definition = {**draft.definition, 'constant': '0'}
        draft.save()
        draft.delete()
        self.assertFalse(BOQFormulaVersion.objects.filter(pk=draft.pk).exists())

    def test_a_departed_user_keeps_the_names(self):
        self.head.user.delete()
        self.v1.refresh_from_db()
        self.assertIsNone(self.v1.published_by)
        self.assertEqual(self.v1.published_by_name, 'Fxhead')


# ═════════════════════════════════════════════════════════════════════════════
# The preview (V9)
# ═════════════════════════════════════════════════════════════════════════════

class PreviewTests(VersionBase):

    def setUp(self):
        super().setUp()
        self.start()

    def _site_with(self, code, design_status, quantities, **flags):
        site, _assignment = self._opex_site(code, status=design_status)
        for name, value in flags.items():
            setattr(site, name, value)
        site.save()
        for item, qty in quantities.items():
            self._line(item, qty, site=site)
        return site

    def test_the_split_overrides_typed_and_chain(self):
        # Open (in design): R13 data loggers 2 -> 4 and its chain R14 RS485 10 -> 20.
        self._line('OPX-012', 2)
        self._line('OPX-184', 2)
        self._line('OPX-185', 10)
        override = self._line('OPX-198', 9)      # R22 danger boards, held by hand
        BOQLineOverride.objects.create(line=override, note='combined system', set_by=self.designer)
        self._site_with('FX-PM', DESIGN_AWAITING_PM_APPROVAL, {'OPX-012': 1})
        self._site_with('FX-REL', DESIGN_RELEASED, {'OPX-012': 1})
        self._site_with('FX-TEST', DESIGN_IN_DESIGN, {'OPX-012': 1}, is_test=True)
        self._site_with('FX-CAN', DESIGN_IN_DESIGN, {'OPX-012': 1}, status='Cancelled')

        preview = fv.preview_version(self.draft('R13', multiplier='2'))
        self.assertEqual(preview.problems, [])
        self.assertEqual(preview.open_boqs, 1)        # FX-A only: test and Cancelled left out
        changes = {(c.site, c.code): (c.before, c.after, c.kind, c.edited) for c in preview.changes}
        self.assertEqual(changes[('FX-A', 'OPX-184')], (D(2), D(4), 'up', True))
        self.assertEqual(changes[('FX-A', 'OPX-185')], (D(10), D(20), 'up', False))
        self.assertEqual([c.code for c in preview.chain], ['OPX-185'])
        self.assertEqual(preview.later, {fv.BUCKET_PM: 1, fv.BUCKET_RELEASED: 1})
        self.assertEqual(preview.figures()['later']['note'], 'change only if reopened and saved')
        self.assertEqual(preview.typed, [])
        self.assertEqual(preview.failures, [])
        # R22 reads fire extinguishers, not data loggers: the override does not move.
        self.assertEqual(preview.overrides_kept, [])
        preview = fv.preview_version(self.draft('R22', multiplier='3'))
        self.assertEqual(preview.overrides_kept,
                         [('FX-A', DESIGN_IN_DESIGN, 'OPX-198', D(9), D(4), D(6))])

    def test_compared_with_the_current_rules_not_the_stored_figures(self):
        # The stored R20 figure is out of date (999; the current rules give 12). That
        # backlog is not this change's doing, so R20 is not listed.
        self._line('OPX-012', 2)
        self._line('OPX-194', 999)
        preview = fv.preview_version(self.draft('R13', multiplier='2'))
        self.assertNotIn('OPX-194', {c.code for c in preview.changes})

    def test_a_fixed_number_of_queries(self):
        draft = self.draft('R13', multiplier='2')
        self._line('OPX-012', 1)

        def count():
            with CaptureQueriesContext(connection) as ctx:
                fv.preview_version(draft)
            return len(ctx.captured_queries)

        one = count()
        for n in range(3):
            self._site_with(f'FX-{n}', DESIGN_IN_DESIGN, {'OPX-012': n + 1, 'OPX-184': 1})
        self.assertEqual(count(), one)


# ═════════════════════════════════════════════════════════════════════════════
# Export (V12) and the activity codes
# ═════════════════════════════════════════════════════════════════════════════

class ExportTests(VersionBase):

    def test_without_versions_it_reproduces_the_file_and_notes_it(self):
        export = fv.export_rules()
        self.assertEqual(export.checksum, DW16_CHECKSUM)
        self.assertTrue(export.notes)

    def test_without_versions_it_refuses_rules_that_differ_from_the_file(self):
        data = rules_data()
        next(r for r in data['rules'] if r['key'] == 'R20')['constant'] = '0'
        self.load('--apply', path=self.write_rules(data))
        with self.assertRaises(fv.FormulaRefused):
            fv.export_rules()

    def test_with_versions_the_file_reads_back_to_the_same_checksum(self):
        self.start()
        out = StringIO()
        path = Path(self.tmp) / 'export.json'
        call_command('export_formula_rules', '--output', str(path), stdout=out)
        self.assertIn(f'checksum (parsed rules): {DW16_CHECKSUM}', out.getvalue())
        self.assertEqual(read_file(path)[2], DW16_CHECKSUM)
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['checksum'], DW16_CHECKSUM)

    def test_a_switched_off_rule_is_exported_off(self):
        self.start()
        off = fv.draft_switch('R15', user=self.head.user, active=False)
        fv.publish_version(off, user=self.head.user, reason='x', preview=fv.preview_version(off))
        rules = {r['key']: r for r in fv.export_rules().data['rules']}
        self.assertIs(rules['R15']['active'], False)


class ActivityCodeTests(VersionBase):

    def test_codes_labels_and_the_non_activity_set(self):
        self.assertIn(fv.STARTED_ACTION_CODE, NON_ACTIVITY_CODES)
        self.assertNotIn(fv.PUBLISHED_ACTION_CODE, NON_ACTIVITY_CODES)
        self.assertEqual(action_kind_label(fv.PUBLISHED_ACTION_CODE),
                         'BOQ formula version published')
        self.assertEqual(action_kind_label(fv.STARTED_ACTION_CODE),
                         'BOQ formula versions started')
        self.assertEqual(action_category(fv.PUBLISHED_ACTION_CODE), 'Design')


class SheetsUnchangedTests(VersionBase):
    """DW-6's 25 anonymised real sheets give the same results before the starting versions,
    after them, and after an edit is published and gone back from."""

    def test_every_real_sheet_gives_the_same_results(self):
        sheets = json.loads(BASELINE_FILE.read_text(encoding='utf-8'))['sheets']
        for sheet in sheets:
            for code in list(sheet['quantities']) + list(sheet['overrides']):
                BOQItemMaster.objects.get_or_create(code=code, defaults={
                    'description': f'{code} item', 'unit': 'Nos', 'project_type': 'OPEX',
                    'category': 'Other', 'sort_order': 9000})
        pk = {m.code: m.pk for m in BOQItemMaster.objects.all()}

        def run():
            rules = load_rules('OPEX')
            return [{rules.codes[i]: (r.quantity, r.explanation, r.warnings) for i, r in
                     evaluate({pk[c]: D(q) for c, q in s['quantities'].items()}, rules,
                              {pk[c]: D(q) for c, q in s['overrides'].items()}).items()}
                    for s in sheets]

        before = run()
        self.start()
        self.assertEqual(run(), before)
        v2 = self.draft('R20', constant='0')
        self.publish(v2)
        self.assertNotEqual(run(), before)
        self.publish(fv.go_back(BOQFormulaVersion.objects.get(key='R20', number=1),
                                user=self.head.user))
        self.assertEqual(run(), before)
