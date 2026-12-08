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

DW-14D adds the draft services the Formulas page calls (section at the end): save_change,
submit_change, take_back, return_change, discard_change, start_switch, start_go_back and
publish_reviewed (L5: publish what the Head saw), with allowed_actions() deciding L3 once
for the page and the services alike, one open change per item (L2) and the notifications.

A PUBLISH CHANGES NO BOQ. It writes rule rows, one version and one activity entry. Each
BOQ follows the new rule on its next save (B-2c), or through DW-13's catch-up for open BOQs.
No BOQ line or recalculation record is written here; publish_version() sends no notification
(DW-14D's publish_reviewed() sends "published" after it returns).

GROUPS ARE NOT VERSIONED here (not in DW-14B): the catalogue's "all modules" sync still adds
members, which changes the fingerprint, so a preview made before it is refused as stale.
"""
import hashlib
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.models import Max, Q
from django.urls import reverse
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
    FORMULA_VERSION_DRAFT, FORMULA_VERSION_PUBLISHED, FORMULA_VERSION_RETURNED,
    FORMULA_VERSION_SUBMITTED, MODULE_GROUP_NAME, UserProfile, log_activity,
)
from .notify import notify
from .permissions import user_can_use_design_boq_groups, user_is_design_head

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

    WHO MAY DRAFT is decided by DW-14D's draft services (save_change, start_switch,
    start_go_back: can_draft, L1 and L2), which are the only callers outside tests and
    commands; this helper checks nothing about the user. Publishing is gated in
    publish_version itself (the Head).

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

    data = _keyed_definition(definition, key, target, based_on)
    number = (BOQFormulaVersion.objects.filter(key=key).aggregate(n=Max('number'))['n']
              or 0) + 1
    profile = user.profile
    return BOQFormulaVersion.objects.create(
        key=key, number=number, target=target, definition=data,
        status=FORMULA_VERSION_DRAFT, based_on=based_on, replaces=live_version(key),
        drafted_by=profile, drafted_by_name=_name(profile))


def _keyed_definition(definition, key, target, based_on):
    """`definition` as a version stores it: JSON-safe, with the version's key and target,
    and the Excel reference by Q10 (kept from `based_on` when the formula is unchanged,
    blank otherwise). Shared by draft_version() and DW-14D's edit of a saved draft, so an
    edited draft is stored exactly as a new one would be."""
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
    return data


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
    edited = _edited_ids(proposal)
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
                                                  _kind(before, later), target_id in edited))
        if moved and bucket != BUCKET_OPEN:
            preview.later[bucket] = preview.later.get(bucket, 0) + 1
            preview.later_lines[bucket] = preview.later_lines.get(bucket, 0) + moved
    return failures, below


def _edited_ids(proposal):
    """The targets whose moved lines the effect calls the change's own (LineChange.edited);
    every other moved line is a chain effect. A formula change edits its one target. DW-14E:
    a group change edits every formula that reads the group, so its proposal carries
    `edited_ids`. A proposal without that attribute is DW-14B's and is read as before."""
    edited = getattr(proposal, 'edited_ids', None)
    return set(edited) if edited is not None else {proposal.target.pk}


def _failure_text(failures, below, nothing='Nothing was published.'):
    """The refusal for a change that would stop a BOQ from saving or go below 0, naming the
    first site (Q8) and how many more. `nothing` is the closing sentence: DW-14E's group
    change says "Nothing was changed."; the default keeps DW-14B's words exactly."""
    if failures:
        site, why = failures[0]
        more = f' (and {len(failures) - 1} more BOQs)' if len(failures) > 1 else ''
        return (f"This change would stop {site}'s BOQ from saving{more}: {why} "
                f"{nothing}")
    site, code, raw = below[0]
    more = f' (and {len(below) - 1} more)' if len(below) > 1 else ''
    return (f'{code} would work out below 0 on {site} ({_plain(raw.quantize(Decimal("0.0001")))})'
            f'{more}. {nothing}')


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


# ═══════════════════════════════════════════════════════════════════════════════
# DW-14D — drafts: save, edit, submit, take back, return, discard and the reviewed publish
# ═══════════════════════════════════════════════════════════════════════════════
#
# THE SWITCH IS "VERSIONS EXIST" (L1). Until start_formula_versions has run, every function
# below refuses with NOT_LIVE and the Formulas page stays DW-14C's try-only page.
#
# WHO MAY DO WHAT (L3) is decided ONCE, by allowed_actions(); the page shows a button only
# when the action is allowed and every service calls _require() again under a row lock, so a
# forged post meets the same answer as a hidden button. Publishing stays gated a second time
# by publish_version() itself (DW-R24).
#
# ONE OPEN CHANGE PER ITEM (L2): open_change() is checked first, so the refusal can name who
# has it open; the partial UNIQUE index boqformulaversion_one_open_per_target is the backstop
# for two saves at the same moment.
#
# STATUS CHANGES HAPPEN ONLY HERE: no signal and no save() side effect. Notifications go
# through notify(), which sends after commit and never raises, so a failed message cannot
# undo the change that caused it.

#: Draft, submitted and returned: a change still open on its item (L2).
OPEN_CHANGE_STATUSES = (FORMULA_VERSION_DRAFT, FORMULA_VERSION_SUBMITTED,
                        FORMULA_VERSION_RETURNED)

SUBMITTED_ACTION_CODE = 'boq_formula_version_submitted'
RETURNED_ACTION_CODE = 'boq_formula_version_returned'
DISCARDED_ACTION_CODE = 'boq_formula_version_discarded'

SUBMITTED_EVENT = 'formula_change_submitted'
RETURNED_EVENT = 'formula_change_returned'     # also the Head's discard (Addition A)
PUBLISHED_EVENT = 'formula_published'

# The actions allowed_actions() names.
EDIT, SUBMIT, TAKE_BACK, DISCARD, RETURN, PUBLISH = (
    'edit', 'submit', 'take_back', 'discard', 'return', 'publish')

# --- The words a person reads (P7, approved 8 Dec) --------------------------------------
NOT_LIVE = 'Formula changes open when the editor goes live.'
NOT_A_DESIGN_USER = 'Formulas are for design users.'
LOCKED_NOTE = ('INC 2P, INC Tin Shade and INC Ballast are locked. You can read them here '
               'but not change them.')
OPEN_ELSEWHERE = '{name} has a change open on this formula.'
ALREADY_PUBLISHED = 'Already published as version {number}.'
TAKEN_BACK = '{name} took this change back.'
DISCARDED = 'This change was discarded.'
RETURNED_BY = '{name} returned this change.'
NOT_ALLOWED = "You can't do that on this change."
NOTE_NEEDED = 'Add a note saying what to change.'
DISCARD_REASON_NEEDED = 'Say why you are discarding this change.'
HAS_ERRORS = 'Fix the errors before submitting.'
CHANGED_SINCE = 'The change was edited since you opened it. Here is the new effect.'
FORMULAS_CHANGED = 'Formulas changed since you opened this. Here is the new effect.'
TYPED_MORE = '{now} typed quantities would now be replaced; you confirmed {confirmed}.'
TRY_AGAIN = 'Someone started another new formula at the same moment. Try again.'
SEE_EFFECT_AGAIN = 'The formula changed since you saw its effect. See the effect again.'
PUBLISHED_DONE = ('Published as version {number}. Open BOQs change when they are next '
                  'saved.')


class _KeyTaken(Exception):
    """A new formula's R number was taken by another new formula between next_free_key()
    and the INSERT (draft_version()'s "belong to different rules" check saw it first)."""


class PublishStale(FormulaRefused):
    """L5: something changed since the Head opened the review; nothing published. The page
    reloads the review with a fresh effect and this sentence."""


def versions_exist():
    """L1: the editor is live once start_formula_versions has run. One query."""
    return BOQFormulaVersion.objects.exists()


def _profile_of(user):
    return getattr(user, 'profile', None)


def can_draft(user):
    """L3: design users (role Design or Design Head authority, the page's own gate) on an
    active account, both flags: a deactivated person keeps no right to change formulas."""
    profile = _profile_of(user)
    return bool(user.is_active and profile is not None and profile.is_active
                and user_can_use_design_boq_groups(user))


def is_publisher(user):
    """DW-R24: the Design Head flag on an active account. The deputy, Admin and a superuser
    without the flag are NOT publishers: the ruling names one person, because a publish
    changes every RESCO BOQ's next save. Mirrors publish_version()'s own check (plus the
    profile's soft-deactivation flag)."""
    profile = _profile_of(user)
    return bool(user.is_active and profile is not None and profile.is_active
                and user_is_design_head(user))


def is_own(user, version):
    profile = _profile_of(user)
    return profile is not None and version.drafted_by_id == profile.pk


def allowed_actions(user, version):
    """The set of actions `user` may take on `version` now (L3). Pure: no query.

    Drafter: edit and submit their own draft or returned change; take back their own
    submitted change; discard their own unless submitted. The Head: discard any open
    change, return one submitted by someone else, publish any submitted change or his own
    draft. Everyone else (other design users included): nothing but looking."""
    allowed = set()
    status = version.status
    if status not in OPEN_CHANGE_STATUSES or not can_draft(user):
        return allowed
    own = is_own(user, version)
    head = is_publisher(user)
    if own and status in (FORMULA_VERSION_DRAFT, FORMULA_VERSION_RETURNED):
        allowed |= {EDIT, SUBMIT}
    if own and status == FORMULA_VERSION_SUBMITTED:
        allowed.add(TAKE_BACK)
    if (own and status != FORMULA_VERSION_SUBMITTED) or head:
        allowed.add(DISCARD)
    if head and status == FORMULA_VERSION_SUBMITTED and not own:
        allowed.add(RETURN)
    if head and (status == FORMULA_VERSION_SUBMITTED
                 or (own and status == FORMULA_VERSION_DRAFT)):
        allowed.add(PUBLISH)
    return allowed


def discard_needs_reason(user, version):
    """Addition A: the Head discarding someone else's change says why; your own needs none."""
    return not is_own(user, version)


def state_refusal(version, user=None):
    """What happened to a change that is no longer in the state an action needs: the
    sentence for a lost race or a stale page. None when nothing tells it apart.

    Someone else's DRAFT, seen by the Head, can only have been taken back: he is shown
    nothing but submitted changes of others to act on."""
    if version is None:
        return DISCARDED
    if version.status == FORMULA_VERSION_PUBLISHED:
        return ALREADY_PUBLISHED.format(number=version.number)
    if version.status == FORMULA_VERSION_RETURNED:
        return RETURNED_BY.format(name=version.returned_by_name)
    if (version.status == FORMULA_VERSION_DRAFT and user is not None
            and is_publisher(user) and not is_own(user, version)):
        return TAKEN_BACK.format(name=version.drafted_by_name)
    return None


def _require_editor_live(user):
    # Who may start or save a change: design users only (L3), and only once the editor is
    # live (L1). Everyone else is refused before anything is read or written.
    if not can_draft(user):
        raise FormulaRefused(NOT_A_DESIGN_USER)
    if not versions_exist():
        raise FormulaRefused(NOT_LIVE)


def _require(user, version, action):
    """Refuse unless `action` is allowed (allowed_actions); with the sentence for what
    happened to the change when it has moved on."""
    _require_editor_live(user)
    if action in allowed_actions(user, version):
        return
    raise FormulaRefused(state_refusal(version, user) or NOT_ALLOWED)


def _locked(pk):
    """The version row, locked FOR UPDATE until the transaction ends, so two actions on one
    change (take back and publish, discard and publish, two tabs) run one after the other
    and the second sees what the first did. A deleted row is a discarded change."""
    version = (BOQFormulaVersion.objects.select_for_update().select_related('target')
               .filter(pk=pk).first())
    if version is None:
        raise FormulaRefused(DISCARDED)
    return version


def _refuse_locked_item(key, target):
    # V7: INC 2P, INC Tin Shade and INC Ballast are not changed here, not even as a draft
    # (switch off and go back included), so a forged post on one is refused at once.
    if key in LOCKED_KEYS or target.code in LOCKED_TARGETS:
        raise FormulaRefused(LOCKED_NOTE)


def open_change(target):
    """The item's open change (draft, submitted or returned), or None. One query."""
    return (BOQFormulaVersion.objects.filter(target=target, status__in=OPEN_CHANGE_STATUSES)
            .first())


def live_version_of(target):
    """The item's live version: the newest published one of its key, or None. One query."""
    return (BOQFormulaVersion.objects.filter(target=target, status=FORMULA_VERSION_PUBLISHED)
            .order_by('-number').first())


def _formula_name(target):
    return f'{target.description} ({target.code})'


def _log(profile, text, version, code):
    # No site: a formula belongs to no project (L11), so the entry never makes a site
    # "Active today". entity_id points at the version; a discarded draft's row is gone.
    log_activity(None, profile, text, entity_type='BOQFormulaVersion', entity_id=version.pk,
                 action_code=code)


def _create_draft(user, target, make, reason):
    """Run `make()` (a DW-14B draft helper) for `target` under L2, with `reason` stored.

    RACE (L2, Addition C): two people saving a first draft of one item at the same moment
    both pass open_change(); the second INSERT fails on the one-open-per-item index (or on
    the key's number) and writes nothing; it is then refused naming the other drafter.
    Two NEW formulas on different items both read next_free_key() as the same R number;
    the second fails on (key, number) and is retried once, when it reads the next key."""
    for attempt in (1, 2):
        other = open_change(target)
        if other is not None:
            raise FormulaRefused(OPEN_ELSEWHERE.format(name=other.drafted_by_name))
        try:
            with transaction.atomic():
                version = make()
                version.reason = reason
                version.save(update_fields=['reason', 'updated_at'])
                return version
        except (IntegrityError, _KeyTaken):
            other = open_change(target)
            if other is not None:
                raise FormulaRefused(OPEN_ELSEWHERE.format(name=other.drafted_by_name))
            if attempt == 2:
                raise FormulaRefused(TRY_AGAIN)
    raise AssertionError('unreachable')


def save_change(user, *, target, definition, reason='', version=None):
    """Save a draft (L4): a new one on `target`, or `version` (the drafter's own draft or
    returned change) edited. A draft may be saved with errors; `definition` is then the
    form as typed, which only submitting refuses. Saving writes no activity entry (L11).

    A new draft copies the item's live version (its key, Q10's Excel reference and
    `replaces`); an item with no version yet is a new formula and takes the next R number."""
    reason = (reason or '').strip()
    if version is not None:
        with transaction.atomic():
            version = _locked(version.pk)
            _require(user, version, EDIT)
            version.definition = _keyed_definition(definition, version.key, version.target,
                                                   version.based_on)
            version.reason = reason
            version.save(update_fields=['definition', 'reason', 'updated_at'])
            return version
    _require_editor_live(user)
    live = live_version_of(target)
    key = live.key if live is not None else (
        BOQFormulaVersion.objects.filter(target=target).values_list('key', flat=True).first())
    _refuse_locked_item(key, target)
    if live is not None:
        return _create_draft(user, target, lambda: draft_version(
            user=user, definition=definition, based_on=live), reason)
    def new_formula():
        try:
            return draft_version(user=user, definition=definition, target=target)
        except FormulaRefused as exc:
            # An item with no version takes next_free_key(); the only refusal it can meet
            # is that key now naming another item: another new formula took it a moment
            # ago. Retried once by _create_draft (Addition C), when the next key is read.
            raise _KeyTaken() from exc
    return _create_draft(user, target, new_formula, reason)


def start_switch(user, target, *, active):
    """A draft switching the item's formula off (active=False) or back on (True), copied
    from its live version (draft_switch). L2 and the lock apply as to any change."""
    _require_editor_live(user)
    live = live_version_of(target)
    if live is None:
        raise FormulaRefused(NOT_ALLOWED)
    _refuse_locked_item(live.key, target)
    if bool(parse_definition(live.definition, _group_names())['active']) == active:
        raise FormulaRefused(NOT_ALLOWED)
    return _create_draft(user, target, lambda: draft_switch(live.key, user=user,
                                                            active=active), '')


def start_go_back(user, target, number):
    """L8: a draft copying published version `number` of the item, which must have been on
    and must not be the live one. Going back restores it exactly, summary included."""
    _require_editor_live(user)
    live = live_version_of(target)
    if live is not None:
        _refuse_locked_item(live.key, target)
    old = (BOQFormulaVersion.objects.filter(target=target, number=number,
                                            status=FORMULA_VERSION_PUBLISHED).first()
           if live is not None else None)
    if old is None or old.pk == live.pk or not old.definition.get('active', True):
        raise FormulaRefused(NOT_ALLOWED)
    return _create_draft(user, target, lambda: go_back(old, user=user), '')


def _group_names():
    return set(BOQItemGroup.objects.values_list('name', flat=True))


def change_problems(version):
    """The refusals that stop `version` being published, as sentences ([] when none): the
    parser's and _propose()'s (V5, V6, V7, the graph). Reads only."""
    try:
        return list(_propose(version).problems)
    except FormulaRefused as exc:
        return [exc.message]


def submit_change(user, version, *, reason, definition=None):
    """Submit the drafter's own draft or returned change to the Design Head (L4), saving
    `definition` first when the form posted one. Refused with nothing written when the
    reason is blank or the formula has errors. Writes the activity entry and tells the
    Head (in-app and email), after commit."""
    reason = (reason or '').strip()
    with transaction.atomic():
        version = _locked(version.pk)
        _require(user, version, SUBMIT)
        if not reason:
            raise FormulaRefused(REASON_NEEDED)
        if definition is not None:
            version.definition = _keyed_definition(definition, version.key, version.target,
                                                   version.based_on)
        if change_problems(version):
            raise FormulaRefused(HAS_ERRORS)
        version.reason = reason
        version.status = FORMULA_VERSION_SUBMITTED
        version.submitted_at = timezone.now()
        version.save(update_fields=['definition', 'reason', 'status', 'submitted_at',
                                    'updated_at'])
        profile = user.profile
        _log(profile, f'Formula change {version.key} v{version.number} '
                      f'({version.target.code}) submitted by {_name(profile)}. '
                      f'Reason: {reason}', version, SUBMITTED_ACTION_CODE)
        _notify_submitted(version, profile)
    return version


def take_back(user, version):
    """The drafter takes their submitted change back to a draft (L3), e.g. to edit it. No
    activity entry and no message (L11 lists none)."""
    with transaction.atomic():
        version = _locked(version.pk)
        _require(user, version, TAKE_BACK)
        version.status = FORMULA_VERSION_DRAFT
        version.submitted_at = None
        version.save(update_fields=['status', 'submitted_at', 'updated_at'])
    return version


def return_change(user, version, *, note):
    """The Head returns a change someone else submitted, with a note (L3). Writes the
    activity entry and tells the drafter in-app, after commit."""
    note = (note or '').strip()
    with transaction.atomic():
        version = _locked(version.pk)
        _require(user, version, RETURN)
        if not note:
            raise FormulaRefused(NOTE_NEEDED)
        profile = user.profile
        version.status = FORMULA_VERSION_RETURNED
        version.return_note = note
        version.returned_by = profile
        version.returned_by_name = _name(profile)
        version.returned_at = timezone.now()
        version.save(update_fields=['status', 'return_note', 'returned_by', 'returned_by_name',
                                    'returned_at', 'updated_at'])
        _log(profile, f'Formula change {version.key} v{version.number} '
                      f'({version.target.code}) returned by {_name(profile)}. Note: {note}',
             version, RETURNED_ACTION_CODE)
        _notify_drafter(version, profile, 'returned', f'Note: {note}')
    return version


def discard_change(user, version, *, reason=''):
    """Delete an unpublished change (Zuber, answer 1): the drafter's own unless submitted,
    or any open change by the Head, who must say why when it is someone else's
    (Addition A); that drafter is told in-app. Writes the activity entry. A discarded
    change's number is used again by the item's next draft."""
    reason = (reason or '').strip()
    with transaction.atomic():
        version = _locked(version.pk)
        _require(user, version, DISCARD)
        others = discard_needs_reason(user, version)
        if others and not reason:
            raise FormulaRefused(DISCARD_REASON_NEEDED)
        profile = user.profile
        text = (f'Formula change {version.key} v{version.number} ({version.target.code}) '
                f'discarded by {_name(profile)}')
        _log(profile, text + (f'. Reason: {reason}' if reason else ''), version,
             DISCARDED_ACTION_CODE)
        if others:
            _notify_drafter(version, profile, 'discarded', f'Reason: {reason}')
        version.delete()
    return version


def publish_reviewed(user, version, *, reason, fingerprint, updated, confirmed_typed):
    """L5: publish what the Head saw. `fingerprint`, `updated` (the change's updated_at as
    isoformat) and `confirmed_typed` are what his screen showed. Raises PublishStale when
    the live rules, the change or the typed count moved on (nothing published), else
    FormulaRefused as publish_version() does. Returns (published version, fresh preview).

    The reason is the drafter's, as submitted (Zuber, answer 2); only for his own draft does
    the Head give one here."""
    # DW-R24: checked here before any preview is worked out, and again by publish_version().
    if not is_publisher(user):
        raise FormulaRefused(HEAD_ONLY)
    current = BOQFormulaVersion.objects.select_related('target').filter(pk=version.pk).first()
    if current is None:
        raise FormulaRefused(DISCARDED)
    _require(user, current, PUBLISH)
    if current.updated_at.isoformat() != (updated or ''):
        raise PublishStale(CHANGED_SINCE)
    fresh = preview_version(current)
    if fresh.fingerprint != fingerprint:
        raise PublishStale(FORMULAS_CHANGED)
    # Fewer typed quantities than he confirmed is fine; more is not (L5).
    # TODO(DW-14D, Zuber answer 4): the typed count is checked here, not under
    # publish_version()'s locks, so a BOQ save in the moment between could add one more
    # typed quantity. Accepted: re-checking under the lock would change the publish
    # service, and the old typed figure is still kept in the recalculation record.
    if len(fresh.typed) > confirmed_typed:
        raise PublishStale(TYPED_MORE.format(now=len(fresh.typed), confirmed=confirmed_typed))
    if is_own(user, current) and current.status == FORMULA_VERSION_DRAFT:
        reason = (reason or '').strip()
    else:
        reason = current.reason
    try:
        published = publish_version(current, user=user, reason=reason, preview=fresh)
    except FormulaRefused as exc:
        # A race lost after the checks above (taken back, discarded, published in another
        # tab): say what happened to the change rather than the service's sentence.
        after = BOQFormulaVersion.objects.filter(pk=current.pk).first()
        if after is None or after.status != current.status:
            raise FormulaRefused(state_refusal(after, user) or exc.message) from exc
        raise
    _notify_published(published, user.profile)
    return published, fresh


# --- Notifications (L: submitted -> Head; returned/discarded -> drafter; published -> design)

def _words_of(definition):
    """A version's formula in the page's words, or '' for one the parser refuses. Lazy
    import: formula_page imports this module."""
    from .formula_page import formula_words  # circular: formula_page imports formula_versions
    try:
        entry = parse_definition(definition, _group_names())
    except FormulaRefused:
        return ''
    if not entry['active']:
        return 'switched off'
    return formula_words(entry, {}).lstrip('= ')


def _change_link(version):
    return reverse('design_formula_change', kwargs={'pk': version.pk})


def _notify_submitted(version, actor):
    # The Head only (the flag, active): he is the one person who can act on it (DW-R24).
    heads = UserProfile.objects.filter(is_design_head=True, is_active=True,
                                       user__is_active=True).select_related('user')
    notify(SUBMITTED_EVENT, recipients=list(heads), actor=actor,
           link=_change_link(version), values={
               'drafter_name': _name(actor), 'formula': _formula_name(version.target),
               'version': f'{version.key} v{version.number}',
               'new_words': _words_of(version.definition), 'reason': version.reason})


def _notify_drafter(version, actor, outcome, note):
    # The drafter only. A deactivated drafter is dropped by notify(). Addition A: the
    # Head's discard reuses the "returned" event, with "discarded" and the reason.
    if version.drafted_by_id is None:
        return
    link = (_change_link(version) if outcome == 'returned'
            else reverse('design_formula_detail', kwargs={'code': version.target.code}))
    notify(RETURNED_EVENT, recipients=[version.drafted_by], actor=actor, link=link, values={
        'head_name': _name(actor), 'outcome': outcome,
        'formula': _formula_name(version.target),
        'version': f'{version.key} v{version.number}', 'note': note})


def _notify_published(version, actor):
    # Every active design user (the page's gate: role Design, the Head, his deputy); the
    # Head himself is dropped as the actor. No site and no site's figure.
    # DW-14E (Zuber, 8 Dec, answer 4): no open-BOQ count either. The count was "would
    # change" measured rule against rule, which overstates after a quick back-and-forth.
    people = (UserProfile.objects.filter(is_active=True, user__is_active=True)
              .filter(Q(role='Design') | Q(is_design_head=True)
                      | Q(deputy_for__is_design_head=True))
              .select_related('user').distinct())
    notify(PUBLISHED_EVENT, recipients=list(people), actor=actor,
           link=reverse('design_formula_detail', kwargs={'code': version.target.code}),
           values={'head_name': _name(actor), 'formula': _formula_name(version.target),
                   'version': f'{version.key} v{version.number}',
                   'new_words': _words_of(version.definition)})


def save_and_submit(user, *, target, definition, reason, version=None):
    """The form's "Submit to the Design Head": save the change (a new draft, or the
    drafter's own edited) and submit it, in ONE transaction, so a refused submit (no
    reason, errors, not allowed) leaves no new draft behind."""
    with transaction.atomic():
        if version is None:
            version = save_change(user, target=target, definition=definition, reason=reason)
        return submit_change(user, version, reason=reason, definition=definition)


def save_and_publish(user, *, target, definition, reason, fingerprint, confirmed_typed,
                     version=None):
    """The Head's "Publish" on his own change from the form: save it, then publish what
    the effect he saw showed (publish_reviewed), in ONE transaction, so a refused publish
    leaves the draft as it was before."""
    # DW-R24: only the Head publishes; refused before anything is saved.
    if not is_publisher(user):
        raise FormulaRefused(HEAD_ONLY)
    with transaction.atomic():
        version = save_change(user, target=target, definition=definition, reason=reason,
                              version=version)
        return publish_reviewed(user, version, reason=reason, fingerprint=fingerprint,
                                updated=version.updated_at.isoformat(),
                                confirmed_typed=confirmed_typed)
