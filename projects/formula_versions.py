"""
DW-14B — formula versions, the impact preview and the one publish service (no screen yet).

WHY. The design team will draft formula changes on a screen (DW-14D) and Praveen, the Design
Head, will publish them (ruling DW-R24: only he; no deputy, no Admin or superuser bypass).
Before any screen exists the system needs history (BOQFormulaVersion), one safe way to
publish (publish_version), and protection against the rules file undoing a published change
(the guard in formula_checks, used by the three file commands).

STORAGE (V1). A version holds one rule as a rules-file entry in JSON. The live tables
(BOQFormulaRule, BOQFormulaDriver) are written ONLY by publish_version(), exactly the way the
loader's replace writes them: the old row retired, an identical retired row switched back on
if there is one (Q4), otherwise a new row through save(). load_rules() and evaluate() are
untouched and never read versions.

    draft_version()    a numbered draft (R20 v2): its key, the version it copies (based_on)
                       and the key's live version when it was made (replaces, Addition A)
    submit_version()   draft -> submitted
    preview_version()  what publishing would do to every RESCO BOQ (V9); fixed query count
    publish_version()  the only writer of the live rule rows (V8)
    start_versions()   v1 of every rule in the rules file (V10; start_formula_versions)
    export_rules()     the live rules in the rules-file format, with its checksum (V12)

A PUBLISH CHANGES NO BOQ. It writes rule rows, one version and one activity entry. Each
BOQ follows the new rule on its next save (B-2c), or through DW-13's catch-up for open BOQs.
No BOQ line, recalculation record or notification is written here.

GROUPS ARE NOT VERSIONED here (not in DW-14B): the catalogue's "all modules" sync still adds
members, which changes the fingerprint, so a preview made before it is refused as stale.
"""
import hashlib
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import OperationalError, connection, transaction
from django.db.models import Max
from django.utils import timezone

from .boq_formulas import (
    DRIVER_ROLE_CHECK, DriverSpec, FormulaError, RuleSpec, _load_specs, build_rule_set,
    evaluate, load_rules, sheet_inputs, sheet_line,
)
from .formula_checks import (
    LOCKED_KEYS, LOCKED_TARGETS, graph_problems, rule_problems, v5_problems,
)
from .management.commands.load_formula_rules import (
    DEFAULT_FILE, G_SAME, KEY_RE, OFF, SAME, RulesFileError, _create_rule, _db_definition,
    _file_definition, _plain, _rules_with_drivers, _set_active, checksum, formula_text,
    parse_rule_entry, plan_load, read_file,
)
from .management.commands.recalculate_open_boqs import OPEN_STATUSES
from .models import (
    BOQ, BOQFormulaDriver, BOQFormulaRule, BOQFormulaVersion, BOQItem, BOQItemGroup,
    BOQItemGroupMember, BOQItemMaster, DESIGN_AWAITING_PM_APPROVAL, DESIGN_RELEASED,
    FORMULA_VERSION_DRAFT, FORMULA_VERSION_PUBLISHED, FORMULA_VERSION_SUBMITTED,
    MODULE_GROUP_NAME, log_activity,
)
from .permissions import user_is_design_head

#: Every formula rule is RESCO (Q9 and the loader's check).
PROJECT_TYPE = 'OPEX'

#: Q3: how long a publish waits for a BOQ another person is saving, then gives up.
LOCK_TIMEOUT = '5s'

PUBLISHED_ACTION_CODE = 'boq_formula_version_published'
STARTED_ACTION_CODE = 'boq_formula_versions_started'

# The refusals a person will read (DW-14D shows them on the screen).
HEAD_ONLY = 'Only the Design Head publishes formulas.'
REASON_NEEDED = 'Say why this formula is changing.'
STALE = 'Formulas changed since this preview. Run it again.'
BUSY = 'Someone is saving a BOQ. Try again in a minute.'
REPLACED = 'This formula changed after the draft was made. Start again from the current one.'
LOCKED = ('{key} ({target}) cannot be changed here: INC 2P, INC Tin Shade and INC Ballast '
          'are locked.')

#: The Excel reference an edited version carries (Q10): blank, as the file's parser reads a
#: missing one. v1 keeps the file's, and a version that copies a formula unchanged (go back,
#: switch off or on) keeps the one it copies.
NO_EXCEL = {'row': None, 'formula': ''}

#: V9: PM-approval, released and other BOQs are counted, not listed, and say this.
LATER_NOTE = 'change only if reopened and saved'
BUCKET_OPEN, BUCKET_PM, BUCKET_RELEASED, BUCKET_OTHER = 'open', 'pm_approval', 'released', 'other'


class FormulaRefused(Exception):
    """A publish (or a preview) refused, with the sentence a person reads. Nothing written."""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


# ---------------------------------------------------------------------------
# A rule as JSON
# ---------------------------------------------------------------------------

def definition_json(entry):
    """A rules-file entry as JSON-safe data: Decimals as plain strings ('0.1', '150'), the
    way the rules file writes them, so the file's parser reads it back to the same value."""
    def plain(value):
        if isinstance(value, Decimal):
            return format(_plain(value), 'f')
        if isinstance(value, dict):
            return {k: plain(v) for k, v in value.items()}
        if isinstance(value, list):
            return [plain(v) for v in value]
        return value
    return plain(entry)


def parse_definition(definition, group_names):
    """A version's JSON as a parsed entry, through the loader's own entry parser. Raises
    FormulaRefused with the parser's sentence."""
    try:
        return parse_rule_entry(definition, group_names)
    except RulesFileError as exc:
        raise FormulaRefused(str(exc))


def rule_to_entry(rule):
    """A live rule row as a parsed entry, without key and Excel reference (the database
    holds neither). Its drivers, target and units must be joined in (_rules_with_drivers)."""
    drivers = []
    for d in sorted(rule.drivers.all(), key=lambda d: d.pk):
        if d.item_id:
            entry = {'item': d.item.code, 'unit': d.item.unit, 'weight': _plain(d.weight),
                     'label': d.label}
        else:
            entry = {'group': d.group.name, 'weight': _plain(d.weight), 'label': d.label}
        if d.role == DRIVER_ROLE_CHECK:
            entry['role'] = DRIVER_ROLE_CHECK
        drivers.append(entry)
    out = {'target': rule.target.code, 'unit': rule.target.unit, 'summary': rule.summary,
           'drivers': drivers, 'multiplier': _plain(rule.multiplier),
           'divisor': _plain(rule.divisor), 'constant': _plain(rule.constant),
           'rounding': rule.rounding, 'floor_one_when_driven': rule.floor_one_when_driven,
           'active': rule.is_active}
    # DW-6's keys only when not the default, as parse_rules() stores them.
    if rule.site_factor:
        out['site_factor'] = rule.site_factor
    if rule.clamp_at_zero:
        out['clamp_at_zero'] = True
    if rule.warning_check:
        out['warning_check'] = rule.warning_check
    return out


def _same_formula(a, b):
    """True if two parsed entries compute the same thing (target, unit and everything the
    loader compares); the key, the Excel reference and the on/off flag are not compared."""
    return ((a['target'], a['unit'], _file_definition(a))
            == (b['target'], b['unit'], _file_definition(b)))


def _digest(definition):
    """sha256 of a version's JSON in a fixed form: the preview records it, the publish
    compares it, so a draft edited after its preview is refused as stale."""
    text = json.dumps(definition, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


# ---------------------------------------------------------------------------
# The live-rules fingerprint (V8)
# ---------------------------------------------------------------------------

def live_fingerprint():
    """sha256 of everything that decides what the live rules compute: every active rule
    (its row id, target and the target's active flag (Q16), every figure and flag), its
    drivers, and every group with its members. Four queries, always four.

    THE ROW ID IS INCLUDED ON PURPOSE: any publish retires or switches on a row, so it
    always moves the fingerprint, even one that ends with the same definitions; going back
    by reactivating the old row brings it back exactly (Q4)."""
    rules = list(BOQFormulaRule.objects.filter(is_active=True)
                 .select_related('target', 'requires_group').order_by('pk'))
    drivers = list(BOQFormulaDriver.objects.filter(rule__is_active=True)
                   .select_related('item', 'group').order_by('pk'))
    groups = list(BOQItemGroup.objects.order_by('name').values_list('pk', 'name', 'label'))
    members = list(BOQItemGroupMember.objects.order_by('item__code', 'pk')
                   .values_list('group_id', 'item__code'))
    by_rule = {}
    for d in drivers:
        by_rule.setdefault(d.rule_id, []).append([
            d.item.code if d.item_id else None, d.group.name if d.group_id else None,
            format(_plain(d.weight), 'f'), d.label, d.role])
    members_of = {}
    for group_id, code in members:
        members_of.setdefault(group_id, []).append(code)
    data = {
        'rules': [[r.pk, r.target.code, r.target.is_active, r.summary,
                   format(_plain(r.multiplier), 'f'), format(_plain(r.divisor), 'f'),
                   format(_plain(r.constant), 'f'), r.rounding, r.floor_one_when_driven,
                   r.requires_group.name if r.requires_group_id else None, r.site_factor,
                   r.clamp_at_zero, r.warning_check, by_rule.get(r.pk, [])] for r in rules],
        'groups': [[name, label, members_of.get(pk, [])] for pk, name, label in groups],
    }
    text = json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


# ---------------------------------------------------------------------------
# Versions and drafts
# ---------------------------------------------------------------------------

def _name(profile):
    """The display name stored beside a user link, so the record survives the profile."""
    user = profile.user
    return user.get_full_name() or user.username


def live_version(key):
    """The key's live version: its newest published one, or None. One query."""
    return (BOQFormulaVersion.objects.filter(key=key, status=FORMULA_VERSION_PUBLISHED)
            .order_by('-number').first())


def next_free_key():
    """V3: the next R number never used by any version (R26 after R25). Keys are never
    reused, so a key that only ever had a draft is skipped too. One query."""
    used = [int(m.group(1)) for m in
            (re.fullmatch(r'R(\d+)[a-z]?', k) for k in
             BOQFormulaVersion.objects.values_list('key', flat=True).distinct())
            if m]
    return f'R{max(used, default=0) + 1}'


def draft_version(*, user, definition, key=None, target=None, based_on=None):
    """Create a numbered draft and return it.

    WHO MAY DRAFT is the DW-14D view's decision, not this function's; publishing is the only
    gated step (publish_version checks the Head).

    The key and target come from `based_on` (the version copied), else from `key`, else from
    `target`: a target that ever had a version keeps its key for ever (V3), a new one takes
    next_free_key(). `replaces` is the key's live version now (Addition A). The Excel
    reference follows Q10: kept from `based_on` when the formula is unchanged (go back,
    switch off or on), blank for an edited or new rule.

    RACE: two drafts of one key at once both read the same highest number; the second
    INSERT fails on the (key, number) UNIQUE and nothing of it is written."""
    if based_on is not None:
        key, target = based_on.key, based_on.target
    elif key is not None:
        first = BOQFormulaVersion.objects.filter(key=key).select_related('target').first()
        if first is None:
            raise FormulaRefused(f'{key} has no version; name the target for a new rule.')
        target = first.target
    elif target is not None:
        first = BOQFormulaVersion.objects.filter(target=target).first()
        key = first.key if first is not None else next_free_key()
    else:
        raise FormulaRefused('A draft needs the version it copies, a key or a target.')
    if not KEY_RE.fullmatch(key):
        raise FormulaRefused(f'{key} is not a formula key.')
    if BOQFormulaVersion.objects.filter(key=key).exclude(target=target).exists() or \
            BOQFormulaVersion.objects.filter(target=target).exclude(key=key).exists():
        raise FormulaRefused(f'{key} and {target.code} belong to different rules.')

    data = dict(definition_json(definition))
    data['key'], data['target'] = key, target.code
    data['excel'] = NO_EXCEL
    if based_on is not None:
        group_names = set(BOQItemGroup.objects.values_list('name', flat=True))
        try:
            same = _same_formula(parse_rule_entry(data, group_names),
                                 parse_rule_entry(based_on.definition, group_names))
        except RulesFileError:
            same = False        # an incomplete draft is an edit
        if same:
            data['excel'] = based_on.definition.get('excel') or NO_EXCEL
    number = (BOQFormulaVersion.objects.filter(key=key).aggregate(n=Max('number'))['n']
              or 0) + 1
    profile = user.profile
    return BOQFormulaVersion.objects.create(
        key=key, number=number, target=target, definition=data,
        status=FORMULA_VERSION_DRAFT, based_on=based_on, replaces=live_version(key),
        drafted_by=profile, drafted_by_name=_name(profile))


def go_back(version, *, user):
    """A new draft that copies an older version, Excel reference included (Q10)."""
    return draft_version(user=user, definition=version.definition, based_on=version)


def draft_switch(key, *, user, active):
    """A new draft of the key's live version with "active" set: false switches the rule
    off, true switches it back on. The formula is copied unchanged."""
    live = live_version(key)
    if live is None:
        raise FormulaRefused(f'{key} has no published version.')
    definition = dict(live.definition)
    definition['active'] = active
    return draft_version(user=user, definition=definition, based_on=live)


def submit_version(version):
    """Draft -> submitted, for the Head to publish."""
    if version.status != FORMULA_VERSION_DRAFT:
        raise FormulaRefused('Only a draft can be submitted.')
    version.status = FORMULA_VERSION_SUBMITTED
    version.submitted_at = timezone.now()
    version.save(update_fields=['status', 'submitted_at', 'updated_at'])
    return version


# ---------------------------------------------------------------------------
# The proposed rules
# ---------------------------------------------------------------------------

@dataclass
class _Groups:
    """Every group: id, label and members (ids and codes), from two queries."""
    by_name: dict             # name -> BOQItemGroup
    member_ids: dict          # group id -> tuple of item ids, ordered as _load_specs orders them
    member_codes: dict        # group name -> sorted codes


def _read_groups():
    groups = {g.name: g for g in BOQItemGroup.objects.all()}
    member_ids, member_codes = {}, {}
    names = {g.pk: g.name for g in groups.values()}
    for group_id, item_id, code in (BOQItemGroupMember.objects.order_by('item__code', 'pk')
                                    .values_list('group_id', 'item_id', 'item__code')):
        member_ids.setdefault(group_id, []).append(item_id)
        member_codes.setdefault(names[group_id], []).append(code)
    return _Groups(groups, {k: tuple(v) for k, v in member_ids.items()},
                   {k: sorted(v) for k, v in member_codes.items()})


def _spec(entry, items, groups, rule_id=-1):
    """A RuleSpec for a parsed entry, as _load_specs would build it from the rows the
    publish will write, so the preview and the refusals evaluate what will be live."""
    def driver(d):
        if 'item' in d:
            item = items[d['item']]
            return DriverSpec(weight=d['weight'], label=d['label'] or item.code,
                              item_id=item.pk)
        group = groups.by_name[d['group']]
        return DriverSpec(weight=d['weight'], label=d['label'] or group.label,
                          group_id=group.pk, member_ids=groups.member_ids.get(group.pk, ()))
    target = items[entry['target']]
    return RuleSpec(
        rule_id=rule_id, target_id=target.pk, summary=entry['summary'],
        drivers=tuple(driver(d) for d in entry['drivers'] if d.get('role') != DRIVER_ROLE_CHECK),
        multiplier=entry['multiplier'], divisor=entry['divisor'], constant=entry['constant'],
        rounding=entry['rounding'], floor_one_when_driven=entry['floor_one_when_driven'],
        site_factor=entry.get('site_factor', ''),
        clamp_at_zero=entry.get('clamp_at_zero', False),
        warning_check=entry.get('warning_check', ''),
        check_drivers=tuple(driver(d) for d in entry['drivers']
                            if d.get('role') == DRIVER_ROLE_CHECK),
        target_code=target.code)


@dataclass
class _Proposal:
    entry: dict
    target: object             # BOQItemMaster
    items: dict                # code -> BOQItemMaster, every code the entry or its groups name
    groups: _Groups
    current: object            # RuleSet: load_rules('OPEX'), what saves use now
    proposed: object | None    # RuleSet with the version put in; None when problems stop it
    problems: list


def _propose(version, *, own_rule_key=None):
    """Parse the version, check it (V5, V6, V7) and build the proposed rule set beside the
    current one. Reads: load_rules (3), groups (2), items (1), the whole graph (3).

    `own_rule_key` (DW-14C, Zuber's answer 1; OFF by default, so the publish service is
    unchanged): the Formulas page passes the key it knows owns the target's active rule
    when no version records it (production before go-live: the key comes from the rules
    file). Only then is "already has an active rule" skipped, because that rule IS this
    formula's own and the proposed set replaces it (the target's spec is filtered out
    below). A different key on a calculated item is still refused, and so is a second rule
    named in the entry (rule_problems)."""
    groups = _read_groups()
    entry = parse_definition(version.definition, set(groups.by_name))
    problems = []
    if entry['key'] != version.key or entry['target'] != version.target.code:
        problems.append(f'{version.key}: the version names {entry["key"]} / '
                        f'{entry["target"]}, not {version.key} / {version.target.code}.')
    if version.key in LOCKED_KEYS or entry['target'] in LOCKED_TARGETS:
        problems.append(LOCKED.format(key=version.key, target=entry['target']))
    used = [g for g in (d.get('group') for d in entry['drivers']) if g]
    group_entries = [{'name': n, 'members': groups.member_codes.get(n, [])} for n in used]
    codes = {entry['target']} | {d['item'] for d in entry['drivers'] if 'item' in d}
    for g in group_entries:
        codes.update(g['members'])
    items = {m.code: m for m in BOQItemMaster.objects.filter(code__in=codes)}
    problems += rule_problems([entry], group_entries, items)
    # V5 is the publish service's check; the preview runs it too, so a person sees the
    # refusal before pressing Publish rather than after.
    problems += v5_problems(entry)
    current = load_rules(PROJECT_TYPE)
    target = items.get(entry['target'])
    # V6: one active rule per item. The draft helpers keep a target on one key for ever
    # (V3), so this catches a version written past them: a target that belongs to another
    # key, or a new key on an item that is already calculated.
    other = (BOQFormulaVersion.objects.filter(target=version.target)
             .exclude(key=version.key).values_list('key', flat=True).first())
    if other is not None:
        problems.append(f'{version.key}: {version.target.code} is also the target of '
                        f'{other}; an item has at most one rule.')
    elif (own_rule_key != version.key and live_version(version.key) is None
          and BOQFormulaRule.objects.filter(target=version.target, is_active=True).exists()):
        problems.append(f'{version.key}: {version.target.code} already has an active rule; '
                        f'an item has at most one rule.')
    if target is None or problems:
        return _Proposal(entry, target, items, groups, current, None, problems)

    # The whole graph, retired targets included, as validate_formula_rules() checks it.
    specs, codes_all, _units, _types, _wp, _default = _load_specs(True)
    whole = [s for s in specs if s.target_id != target.pk]
    if entry['active']:
        whole.append(_spec(entry, items, groups))
    codes_all = {**codes_all, **{m.pk: m.code for m in items.values()}}
    problems += graph_problems(whole, codes_all)
    if problems:
        return _Proposal(entry, target, items, groups, current, None, problems)

    # What saves will load after the publish: the current set with this target's rule
    # replaced, added or removed. A retired target is never loaded (refused above anyway).
    specs = [s for s in current.rules if s.target_id != target.pk]
    if entry['active']:
        specs.append(_spec(entry, items, groups))
    codes = {**current.codes, **{m.pk: m.code for m in items.values()}}
    units = {**current.units, **{m.pk: m.unit for m in items.values()}}
    module_wp = {**current.module_wp,
                 **{m.pk: m.module_wp for m in items.values() if m.is_module}}
    proposed = build_rule_set(specs, codes, units, module_wp, current.default_module_wp)
    return _Proposal(entry, target, items, groups, current, proposed, problems)


# ---------------------------------------------------------------------------
# Every RESCO BOQ, and what the change does to it (V9)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Boq:
    pk: int
    site: str
    status: str | None
    counted: bool           # False for test and Cancelled sites: blocking checks only (Q8)


def _load_boqs():
    """Every RESCO BOQ on a site that is not deleted, its sheet and its ordered lines, in
    three queries however many BOQs. Test and Cancelled sites are read too: a change that
    stops one of them from saving is refused (Q8), though the preview does not count them."""
    live = dict(project__project_type=PROJECT_TYPE, project__is_deleted=False)
    boqs = [_Boq(pk, site, status, not is_test and project_status != 'Cancelled')
            for pk, site, status, is_test, project_status in
            BOQ.objects.filter(**live).order_by('project__project_id', 'pk').values_list(
                'pk', 'project__project_id', 'project__design_assignment__status',
                'project__is_test', 'project__status')]
    lines = {f'boq__{k}': v for k, v in live.items()}
    sheets = {}
    for line in (BOQItem.objects.filter(**lines)
                 .select_related('formula_override__set_by__user').order_by('boq_id', 'pk')):
        sheets.setdefault(line.boq_id, []).append(sheet_line(line))
    # formula_line_blocked()'s second term, for every BOQ at once (its first term, an
    # ordered quantity, is on the sheet line already).
    ordered = set(BOQItem.objects.filter(**lines, vendor_order_lines__isnull=False)
                  .values_list('pk', flat=True))
    return boqs, sheets, ordered


def _bucket(status):
    if status in OPEN_STATUSES:
        return BUCKET_OPEN
    if status == DESIGN_AWAITING_PM_APPROVAL:
        return BUCKET_PM
    if status == DESIGN_RELEASED:
        return BUCKET_RELEASED
    return BUCKET_OTHER


def _sheet_total(own):
    return sum((line.boq_quantity or Decimal(0) for line in own), Decimal(0))


def _outcome(result, own, ordered):
    """What the sheet holds for one item after the designer's next save (None: no line),
    by work_out_formulas()'s write rules on the designer path."""
    if len(own) > 1:
        return _sheet_total(own)              # 2+ lines: not written (Q9)
    if result is None or (own and own[0].overridden):
        return own[0].boq_quantity if own else None
    new = result.computed
    if not own:
        return new if new > 0 else None
    if new == 0:
        line = own[0]
        kept = line.ordered_quantity is not None or line.pk in ordered
        return Decimal(0) if kept else None   # D1: removed at 0 unless ordered
    return new


@dataclass(frozen=True)
class LineChange:
    site: str
    status: str | None
    code: str
    before: Decimal | None     # None: no line
    after: Decimal | None
    kind: str                  # 'added', 'up', 'down' or 'to 0'
    edited: bool               # False: a chain effect (another calculated item moves)

    @property
    def size(self):
        return abs((self.after or Decimal(0)) - (self.before or Decimal(0)))


def _kind(before, after):
    if before is None:
        return 'added'
    if after is None or after == 0:
        return 'to 0'
    return 'up' if after > (before or 0) else 'down'


@dataclass
class FormulaPreview:
    """What publishing one version would do, against the CURRENT RULES (not the stored
    figures), so a BOQ already out of date is not blamed on the change (V9)."""
    version_id: int
    key: str
    number: int
    target_code: str
    fingerprint: str                       # the live rules the preview was made against
    digest: str                            # the version's JSON it was made for
    problems: list = field(default_factory=list)     # refusals that stop the publish
    open_boqs: int = 0                     # open BOQs in scope (DW-13's scope)
    changes: list = field(default_factory=list)      # LineChange on open BOQs, in full
    typed: list = field(default_factory=list)        # (site, status, code, typed, after)
    overrides_kept: list = field(default_factory=list)  # (site, status, code, override, rule now, rule after)
    later: dict = field(default_factory=dict)        # bucket -> BOQs whose figures would change
    later_lines: dict = field(default_factory=dict)  # bucket -> lines
    failures: list = field(default_factory=list)     # (site, why): would stop a BOQ from saving
    below_zero: list = field(default_factory=list)   # (site, code, raw): newly below 0

    @property
    def changed_open_boqs(self):
        return len({c.site for c in self.changes})

    @property
    def lines_by_kind(self):
        out = {}
        for c in self.changes:
            out[c.kind] = out.get(c.kind, 0) + 1
        return out

    @property
    def chain(self):
        return [c for c in self.changes if not c.edited]

    @property
    def biggest(self):
        return sorted(self.changes, key=lambda c: (-c.size, c.site, c.code))[:10]

    def figures(self):
        """The preview as JSON-safe data, stored on the version when it is published."""
        def q(value):
            return None if value is None else format(_plain(value), 'f')
        return {
            'fingerprint': self.fingerprint, 'open_boqs_in_scope': self.open_boqs,
            'open_boqs_changed': self.changed_open_boqs, 'lines': self.lines_by_kind,
            'typed_replaced': len(self.typed), 'overrides_kept': len(self.overrides_kept),
            'chain_lines': len(self.chain),
            'biggest': [[c.site, c.code, q(c.before), q(c.after)] for c in self.biggest],
            'later': {'boqs': self.later, 'lines': self.later_lines, 'note': LATER_NOTE},
        }


def _compare(proposal, boqs, sheets, ordered, preview=None):
    """Evaluate every BOQ under the current and the proposed rules. Fills `preview` (when
    given) and returns (failures, below_zero) over every BOQ, test and Cancelled included.
    Pure: no query."""
    current, proposed = proposal.current, proposal.proposed
    cur_t = {r.target_id for r in current.rules}
    new_t = {r.target_id for r in proposed.rules}
    clamped = {r.target_id for r in proposed.rules if r.clamp_at_zero}
    codes = proposed.codes
    edited = proposal.target.pk
    failures, below = [], []
    for boq in boqs:
        sheet = sheets.get(boq.pk, [])
        q1, lines_of, o1 = sheet_inputs(sheet, cur_t)
        try:
            now = evaluate(q1, current, o1)
        except FormulaError:
            continue                          # fails today already: not this change's doing
        q2, _lines, o2 = sheet_inputs(sheet, new_t)
        try:
            after = evaluate(q2, proposed, o2)
        except FormulaError as exc:
            failures.append((boq.site, str(exc)))
            continue
        for target_id, result in after.items():
            was = now.get(target_id)
            if (result.raw < 0 and target_id not in clamped
                    and (was is None or was.raw >= 0)):
                below.append((boq.site, codes.get(target_id, ''), result.raw))
        if preview is None or not boq.counted:
            continue
        bucket = _bucket(boq.status)
        if bucket == BUCKET_OPEN:
            preview.open_boqs += 1
        moved = 0
        for target_id in sorted(cur_t | new_t, key=lambda t: codes.get(t, '')):
            own = lines_of.get(target_id, [])
            before = _outcome(now.get(target_id), own, ordered)
            later = _outcome(after.get(target_id), own, ordered)
            code = codes.get(target_id, '')
            if bucket == BUCKET_OPEN:
                single = own[0] if len(own) == 1 else None
                if single is not None and single.overridden and target_id in new_t and (
                        target_id not in cur_t
                        or now[target_id].computed != after[target_id].computed):
                    preview.overrides_kept.append((
                        boq.site, boq.status, code, single.boq_quantity,
                        now[target_id].computed if target_id in cur_t else None,
                        after[target_id].computed))
                if (single is not None and not single.overridden
                        and target_id in new_t - cur_t and single.boq_quantity is not None
                        and single.boq_quantity != later):
                    preview.typed.append((boq.site, boq.status, code, single.boq_quantity,
                                          later))
            if before == later:
                continue
            moved += 1
            if bucket == BUCKET_OPEN:
                preview.changes.append(LineChange(boq.site, boq.status, code, before, later,
                                                  _kind(before, later), target_id == edited))
        if moved and bucket != BUCKET_OPEN:
            preview.later[bucket] = preview.later.get(bucket, 0) + 1
            preview.later_lines[bucket] = preview.later_lines.get(bucket, 0) + moved
    return failures, below


def _failure_text(failures, below):
    """The refusal for a change that would stop a BOQ from saving or go below 0, naming the
    first site (Q8) and how many more."""
    if failures:
        site, why = failures[0]
        more = f' (and {len(failures) - 1} more BOQs)' if len(failures) > 1 else ''
        return (f"This change would stop {site}'s BOQ from saving{more}: {why} "
                f"Nothing was published.")
    site, code, raw = below[0]
    more = f' (and {len(below) - 1} more)' if len(below) > 1 else ''
    return (f'{code} would work out below 0 on {site} ({_plain(raw.quantize(Decimal("0.0001")))})'
            f'{more}. Nothing was published.')


def preview_version(version):
    """The impact preview of publishing `version` (V9). Reads only; a fixed number of
    queries whatever the number of BOQs (fingerprint 4, the rules 11, the BOQs 3)."""
    fingerprint = live_fingerprint()
    preview = FormulaPreview(version.pk, version.key, version.number,
                             version.target.code, fingerprint, _digest(version.definition))
    try:
        proposal = _propose(version)
    except FormulaRefused as exc:
        # A draft whose JSON the parser refuses (a divisor of 0, a missing value): shown as
        # the refusal publishing would give, with no figures.
        preview.problems = [exc.message]
        return preview
    preview.problems = list(proposal.problems)
    if proposal.proposed is None:
        return preview
    boqs, sheets, ordered = _load_boqs()
    failures, below = _compare(proposal, boqs, sheets, ordered, preview)
    preview.failures, preview.below_zero = failures, below
    return preview


# ---------------------------------------------------------------------------
# DW-14C — the Formulas page's reads: a formula that is never saved
# ---------------------------------------------------------------------------

def try_formula(definition, *, key, target, own_rule_key=None):
    """The checks and the proposed rule set for a formula typed on the Formulas page.

    NOTHING IS SAVED: the BOQFormulaVersion below is built in memory only and never
    .save()d; _propose() reads only its key, target and definition. Returns a _Proposal; a
    definition the parser refuses raises FormulaRefused, as preview_version() reports it."""
    unsaved = BOQFormulaVersion(key=key, number=0, target=target,
                                definition=definition_json(definition))
    return _propose(unsaved, own_rule_key=own_rule_key)


def formula_effect(proposal):
    """What the proposal would do to every RESCO BOQ: preview_version()'s figures, from the
    same _load_boqs() and _compare(), so the page and the publish service cannot disagree.
    Reads only, three queries whatever the number of BOQs. No fingerprint or digest: the
    page publishes nothing, so there is nothing for them to guard."""
    preview = FormulaPreview(None, proposal.entry['key'], 0, proposal.entry['target'], '', '')
    preview.problems = list(proposal.problems)
    if proposal.proposed is None:
        return preview
    boqs, sheets, ordered = _load_boqs()
    preview.failures, preview.below_zero = _compare(proposal, boqs, sheets, ordered, preview)
    return preview


# ---------------------------------------------------------------------------
# The publish service (V8)
# ---------------------------------------------------------------------------

def _lock_boqs():
    """Lock every RESCO BOQ row, in pk order, waiting at most LOCK_TIMEOUT (Q3).

    WHY EVERY BOQ: each hooked save locks its own BOQ row (prepare_formula_save) BEFORE
    load_rules(), whose three queries could otherwise straddle this publish's commit and
    see the old rule without its drivers. Holding every BOQ row makes a save either finish
    before the publish writes, or wait and then read the published rules. It also queues
    two publishes. No path locks two BOQs in one transaction, so one statement taking them
    in pk order cannot deadlock with a save.

    OF SELF: without it Postgres would lock the joined Project rows as well. The timeout is
    set for this statement only and put back, so the rest of the publish waits as usual.
    SQLite has no row locks; Django drops FOR UPDATE there."""
    postgres = connection.vendor == 'postgresql'
    if postgres:
        with connection.cursor() as cursor:
            cursor.execute('SHOW lock_timeout')
            previous = cursor.fetchone()[0]
            cursor.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    list(BOQ.objects.select_for_update(of=('self',))
         .filter(project__project_type=PROJECT_TYPE).order_by('pk')
         .values_list('pk', flat=True))
    if postgres:
        with connection.cursor() as cursor:
            cursor.execute('SELECT set_config(%s, %s, true)', ['lock_timeout', previous])


def _is_lock_timeout(exc):
    """True for Postgres's lock_not_available (55P03), what LOCK_TIMEOUT raises."""
    return getattr(exc.__cause__, 'pgcode', None) == '55P03'


def publish_version(version, *, user, reason, preview):
    """Publish `version`: the ONLY writer of the live formula rows once versions exist.
    Returns the version, published. Raises FormulaRefused with nothing written.

    `preview` is the FormulaPreview the person confirmed; its fingerprint must still be the
    live one, and it must be of this version's JSON as it stands (else STALE).

    ONE TRANSACTION, every check made under the locks before the first write: a refusal at
    any step, or an error halfway through the writes, leaves the live rules as they were.
    Writes: the rule rows (as the loader's replace), the version, one activity entry. No
    BOQ line, no recalculation record, no notification."""
    if preview.version_id != version.pk:
        raise ValueError('The preview is of another version.')
    # DW-R24: only the Design Head publishes. The flag alone (user_is_design_head), on an
    # active account (Q2): the deputy, Admin and a superuser without the flag are refused,
    # because publishing changes every RESCO BOQ's next save and the ruling names one person.
    if not (user.is_active and user_is_design_head(user)):
        raise FormulaRefused(HEAD_ONLY)
    reason = (reason or '').strip()
    if not reason:
        raise FormulaRefused(REASON_NEEDED)
    profile = user.profile
    try:
        with transaction.atomic():
            _lock_boqs()
            version = BOQFormulaVersion.objects.select_for_update().select_related(
                'target').get(pk=version.pk)
            # Q9: a submitted version from anyone, or a draft the publisher wrote himself;
            # never someone else's unsubmitted draft, a returned or a published one.
            own_draft = (version.status == FORMULA_VERSION_DRAFT
                         and version.drafted_by_id == profile.pk)
            if not (version.status == FORMULA_VERSION_SUBMITTED or own_draft):
                raise FormulaRefused(f'{version} cannot be published: only a submitted '
                                     f'version, or your own draft, can.')
            if live_fingerprint() != preview.fingerprint \
                    or _digest(version.definition) != preview.digest:
                raise FormulaRefused(STALE)
            live = live_version(version.key)
            if (live.pk if live else None) != version.replaces_id:
                raise FormulaRefused(REPLACED)
            proposal = _propose(version)
            if proposal.problems:
                raise FormulaRefused('Refused: ' + ' '.join(proposal.problems))
            boqs, sheets, ordered = _load_boqs()
            failures, below = _compare(proposal, boqs, sheets, ordered)
            if failures or below:
                raise FormulaRefused(_failure_text(failures, below))
            try:
                before, rule = _write_rule(proposal)
            except ValidationError as exc:
                # A row save() refuses (a figure the column cannot hold, the whole-graph
                # re-check): the transaction rolls back, as the loader's apply does.
                raise FormulaRefused('Refused while saving, nothing written: '
                                     + ' '.join(exc.messages))
            version.status = FORMULA_VERSION_PUBLISHED
            version.reason = reason
            version.published_by = profile
            version.published_by_name = _name(profile)
            version.published_at = timezone.now()
            version.rule = rule
            version.preview = preview.figures()
            version.preview_fingerprint = preview.fingerprint
            version.save()
            after = formula_text(proposal.entry) if proposal.entry['active'] else 'switched off'
            log_activity(None, profile,
                         f'Formula {version.key} v{version.number} ({version.target.code}) '
                         f'published by {version.published_by_name}: {before} → {after}. '
                         f'Reason: {reason}',
                         entity_type='BOQFormulaVersion', entity_id=version.pk,
                         action_code=PUBLISHED_ACTION_CODE)
    except OperationalError as exc:
        if _is_lock_timeout(exc):
            raise FormulaRefused(BUSY)
        raise
    return version


def _write_rule(proposal):
    """Write the live rows the way the loader's replace does. Returns (the old formula's
    text for the activity entry, the rule row now active or None for a switch-off).

    Retired first (one active rule per target is a database UNIQUE), then an identical
    retired row switched back on (Q4: going back keeps one row's history), else a new row
    through save(), each save re-checking the whole stored graph (B-2a)."""
    target, entry = proposal.target, proposal.entry
    active = (BOQFormulaRule.objects.filter(target=target, is_active=True)
              .select_related('target').prefetch_related('drivers__item', 'drivers__group')
              .first())
    before = formula_text(rule_to_entry(active)) if active is not None else 'no rule'
    if active is not None:
        _set_active(active, False)
    if not entry['active']:
        return before, None
    want = _file_definition(entry)
    reuse = next((r for r in _rules_with_drivers(
        BOQFormulaRule.objects.filter(target=target, is_active=False))
        if _db_definition(r) == want), None)
    if reuse is not None:
        _set_active(reuse, True)
        return before, reuse
    return before, _create_rule(entry, proposal.items, proposal.groups.by_name)


# ---------------------------------------------------------------------------
# Starting versions (V10)
# ---------------------------------------------------------------------------

START_REASON = 'Starting version: the rules as loaded from {file} (checksum {sha})'


@dataclass
class StartPlan:
    path: object
    checksum: str
    entries: list = field(default_factory=list)     # (parsed entry, live rule row or None)
    problems: list = field(default_factory=list)
    existing: int = 0                               # versions already on the database


def plan_start(path=DEFAULT_FILE):
    """What start_formula_versions would create: v1 of every rule in the file. Refused
    unless the live rules and groups match the file EXACTLY (every rule same, or off where
    the file says off; every group same, open ones included; no active rule the file does
    not name). Reads only."""
    groups, rules, sha = read_file(path)
    plan = StartPlan(path=path, checksum=sha, existing=BOQFormulaVersion.objects.count())
    if plan.existing:
        return plan
    loaded = plan_load(groups, rules)
    plan.problems += loaded.problems
    for step in loaded.steps:
        if step.kind not in (SAME, OFF):
            plan.problems.append(f"{step.entry['key']} {step.entry['target']}: the live rule "
                                 f"is not the file's ({step.kind}).")
        plan.entries.append((step.entry, step.active_rule if step.kind == SAME else None))
    stored = {g.name: g for g in BOQItemGroup.objects.prefetch_related('members__item')}
    for step in loaded.groups:
        group = stored.get(step.entry['name'])
        have = sorted(m.item.code for m in group.members.all()) if group else None
        if step.kind != G_SAME or have != step.entry['members']:
            plan.problems.append(f"group {step.entry['name']!r}: the live group is not the "
                                 f"file's.")
    for rule in loaded.others:
        plan.problems.append(f'{rule.target.code}: an active rule the file does not name '
                             f'(rule #{rule.pk}).')
    return plan


def start_versions(path, *, profile):
    """Create v1 of every rule in the file, published, credited to `profile`. Planned again
    inside the transaction and refused if anything changed; one activity entry."""
    with transaction.atomic():
        plan = plan_start(path)
        if plan.existing:
            return plan, 0
        if plan.problems:
            raise FormulaRefused('Refused: ' + ' '.join(plan.problems))
        fingerprint = live_fingerprint()
        name = _name(profile)
        now = timezone.now()
        reason = START_REASON.format(file=path.name, sha=plan.checksum[:12])
        targets = {m.code: m for m in BOQItemMaster.objects.filter(
            code__in=[e['target'] for e, _rule in plan.entries])}
        for entry, rule in plan.entries:
            BOQFormulaVersion.objects.create(
                key=entry['key'], number=1, target=targets[entry['target']],
                definition=definition_json(entry), status=FORMULA_VERSION_PUBLISHED,
                reason=reason, drafted_by=profile, drafted_by_name=name,
                published_by=profile, published_by_name=name, published_at=now, rule=rule,
                preview_fingerprint=fingerprint)
        log_activity(None, profile,
                     f'start_formula_versions: {len(plan.entries)} starting formula versions '
                     f'from {path.name} (checksum {plan.checksum[:12]}); the database is now '
                     f'in charge of the formula rules',
                     entity_type='BOQFormulaVersion', action_code=STARTED_ACTION_CODE)
    return plan, len(plan.entries)


# ---------------------------------------------------------------------------
# Export (V12)
# ---------------------------------------------------------------------------

@dataclass
class Export:
    data: dict
    checksum: str
    notes: list = field(default_factory=list)
    warnings: list = field(default_factory=list)


def _ordered_drivers(entry, reference):
    """`entry`'s drivers in `reference`'s order (the order the rule was written in), so the
    checksum, which is order-sensitive, matches the file's; any others after, as stored."""
    def ident(d):
        return d.get('item'), d.get('group'), d.get('role', '')
    position = {ident(d): n for n, d in enumerate(reference['drivers'])}
    return sorted(entry['drivers'], key=lambda d: position.get(ident(d), len(position)))


def export_rules():
    """The live rules and groups in the rules-file format, with the loader's checksum of
    them. Reads only.

    WITH VERSIONS: each rule's key and Excel reference come from its versions, rules in the
    order their keys first appear (the file's, then new keys). A target whose live version
    is switched off is written "active": false. A live version that differs from the live
    row is a warning (the row is what is exported); an active rule with no version at all
    is refused: something wrote the rule table outside the publish service.

    WITHOUT VERSIONS (Q11): keys from the default rules file, with a note, and refused
    unless the live rules match that file exactly."""
    groups_rows = list(BOQItemGroup.objects.prefetch_related('members__item'))
    active = {r.target.code: r for r in
              _rules_with_drivers(BOQFormulaRule.objects.filter(is_active=True))}
    file_groups, file_rules, _sha = read_file(DEFAULT_FILE)
    out = Export(data={}, checksum='')
    rules = []
    versions = list(BOQFormulaVersion.objects.select_related('target').order_by('pk'))
    if versions:
        first, latest = {}, {}
        for v in versions:
            first.setdefault(v.key, v)
            if v.status == FORMULA_VERSION_PUBLISHED and (
                    v.key not in latest or v.number > latest[v.key].number):
                latest[v.key] = v
        names = {g.name for g in groups_rows}
        keyed = set()
        for key in sorted(first, key=lambda k: first[k].pk):
            live = latest.get(key)
            if live is None:
                continue                              # a draft only: no live rule
            stored = parse_definition(live.definition, names)
            row = active.get(live.target.code)
            keyed.add(live.target.code)
            if row is None:
                if stored['active']:
                    out.warnings.append(f'{key}: its live version is on, but no rule is '
                                        f'active on {live.target.code}.')
                entry = stored
            else:
                entry = rule_to_entry(row)
                if not stored['active'] or not _same_formula(stored, entry):
                    out.warnings.append(f'{key}: the live rule row #{row.pk} is not its live '
                                        f'version v{live.number}; the row is exported.')
                entry = {'key': key, **entry, 'excel': stored['excel']}
                entry['drivers'] = _ordered_drivers(entry, stored)
            rules.append(entry)
        loose = sorted(set(active) - keyed)
        if loose:
            raise FormulaRefused('Refused: active rules with no version: ' + ', '.join(loose)
                                 + '. Something changed the rule table outside the publish '
                                   'service.')
    else:
        start = plan_start(DEFAULT_FILE)
        if start.problems:
            raise FormulaRefused('Refused: no formula versions yet, and the live rules are not '
                                 'the default rules file: ' + ' '.join(start.problems))
        out.notes.append(f'No formula versions on this database: keys and Excel references '
                         f'are taken from {DEFAULT_FILE.name}, which the live rules match.')
        for f in file_rules:
            row = active.get(f['target'])
            if row is None:
                rules.append(f)
                continue
            entry = {'key': f['key'], **rule_to_entry(row), 'excel': f['excel']}
            entry['drivers'] = _ordered_drivers(entry, f)
            rules.append(entry)

    order = {g['name']: n for n, g in enumerate(file_groups)}
    groups = []
    for g in sorted(groups_rows, key=lambda g: (order.get(g.name, len(order)), g.name)):
        entry = {'name': g.name, 'label': g.label,
                 'members': sorted(m.item.code for m in g.members.all())}
        # "all modules" is the one open group: the Head's catalogue form keeps it complete.
        if g.name == MODULE_GROUP_NAME:
            entry['open'] = True
        groups.append(entry)
    out.checksum = checksum(groups, rules)
    out.data = {'checksum': out.checksum, 'groups': definition_json(groups),
                'rules': definition_json(rules)}
    return out
