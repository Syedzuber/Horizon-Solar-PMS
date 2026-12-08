"""
DW-14E-1 — formula groups kept up to date by the Design Head (G1-G8).

WHY. Once the editor is live the rules file can no longer change production, so the groups
the formulas sum ("all inverters", "all ACDBs", ...) need a screen. A new inverter, DCDB or
ACDB joins no group by itself: two 60 kW ACDBs were missed that way (DW-16) and left sites
short of fasteners.

WHAT CAN CHANGE. One member added to or removed from an existing group, by the Design Head
only (DW-R24: the flag on an active account; no deputy, Admin or superuser bypass), with a
reason. No group is created, renamed or deleted: Mark complete, the Required column and the
ACCB gate find groups by name (DW-14A T3). "all modules" is read-only here because the
catalogue's Module tick keeps it in step (sync_module_group_membership).

THE SAME SAFETY AS A PUBLISH (G2), FROM THE SAME CODE (formula_versions): one transaction,
every RESCO BOQ row locked with the same timeout and message (_lock_boqs, BUSY), refused if
the live-rules fingerprint moved since the screen opened (live_fingerprint includes every
member), if a BOQ that saves today would stop saving (_load_boqs + _compare, as a publish),
if a formula would loop (graph_problems, as a publish) or if an item would newly be counted
twice by one formula. It writes the member row and one activity entry; never a BOQ line.
Open BOQs follow on their next save, or through the catch-up (DW-14E-2).

THE EFFECT (G3) is DW-14B's preview, worked out by _compare() on a proposal whose rules
are the live ones with this group's members swapped, plus how many open BOQs would gain or
lose a Mark complete gap (models.minimum_content_gaps, the rule Mark complete uses).

Also here: the catalogue question for a new item (G7) and the gap note for an existing
one (G8), used by the Head's catalogue views.
"""
from dataclasses import dataclass, field, replace

from django.core.exceptions import ValidationError
from django.db import OperationalError, transaction

from . import formula_page as fp
from . import formula_versions as fv
from .accb import ACCB_CONFIGURED_CODE
from .boq_formulas import _load_specs, build_rule_set, load_rules
from .formula_checks import graph_problems
from .models import (
    BOQ_MINIMUM_CONTENT, BOQFormulaRule, BOQFormulaVersion, BOQItemGroup,
    BOQItemGroupMember, BOQItemMaster, FORMULA_VERSION_PUBLISHED, MODULE_GROUP_NAME,
    STRUCTURE_GROUP_NAME, boq_minimum_content_rules, log_activity, minimum_content_gaps,
)

PROJECT_TYPE = fv.PROJECT_TYPE

# The words a person reads (P8, approved 8 Dec).
HEAD_ONLY = 'Only the Design Head changes formula groups.'
REASON_NEEDED = 'Say why this group is changing.'
LAST_MEMBER = '“{group}” must keep at least one item.'
MODULES_READ_ONLY = "“all modules” follows the catalogue's Module tick; change it there."
ALREADY_IN = '{code} is already in “{group}”.'
NOT_IN = '{code} is not in “{group}”.'
NOT_OFFERED = '{code} is not an active {category} item, so it is not offered for “{group}”.'
TWICE_IN_GROUP = '{code} would be counted twice by {key}: it is also in “{other}”.'
TWICE_OWN_ROW = '{code} would be counted twice by {key}: it also has its own row there.'
NOTHING_CHANGED = 'Nothing was changed.'
ADDED_DONE = '{code} added to “{group}”. Open BOQs change when they are next saved.'
REMOVED_DONE = '{code} removed from “{group}”. Open BOQs change when they are next saved.'
NO_FORMULA = 'No formula reads this group.'
NO_BOQ_CHANGES = 'No BOQ changes now. Open BOQs change when they are next saved.'

#: The activity codes the catalogue's module sync already writes (boq_modules); a group
#: change from this screen is the same event with a person's reason.
ADDED_CODE = 'boq_group_member_added'
REMOVED_CODE = 'boq_group_member_removed'


class GroupRefused(fv.FormulaRefused):
    """A group change refused, with the sentence a person reads. Nothing written."""


# ---------------------------------------------------------------------------
# G7 / G8 — the catalogue's group question
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Question:
    group: str          # the group a "Yes" joins
    label: str          # the question
    help: str           # one more sentence under it, or ''
    unanswered: str     # the error when neither Yes nor No is chosen


#: G7: the category (as typed, trimmed, any case) -> the question. Zuber, 8 Dec: earthing
#: asks only about electrodes (DW-R20: the earthing cable reads ESE arresters only, so the
#: "lightning arresters" group feeds no formula), and the MMS wording is his.
QUESTIONS = {
    'inverter': Question('all inverters', 'Count this item with “all inverters”?', '',
                         'Answer whether this item counts with “all inverters”.'),
    'dcdb': Question('all DCDBs', 'Count this item with “all DCDBs”?', '',
                     'Answer whether this item counts with “all DCDBs”.'),
    'acdb': Question('all ACDBs', 'Count this item with “all ACDBs”?', '',
                     'Answer whether this item counts with “all ACDBs”.'),
    'mms': Question(STRUCTURE_GROUP_NAME, f'Count this item with “{STRUCTURE_GROUP_NAME}”?',
                    "Mark complete will then accept it. INC 2P doesn't know new structures, "
                    "so tell the PMS team before using it on a site.",
                    f'Answer whether this item counts with “{STRUCTURE_GROUP_NAME}”.'),
    'earthing': Question('earthing electrodes', 'Is this an earthing electrode?', '',
                         'Answer whether this is an earthing electrode.'),
}

YES, NO = 'yes', 'no'


def question_for(category, existing_groups):
    """The G7 question for a typed category, or None: no question for another category, or
    when its group does not exist on this database (nothing to join; DW-1 Q7's rule for a
    missing group). Pure."""
    question = QUESTIONS.get((category or '').strip().lower())
    if question is None or question.group not in existing_groups:
        return None
    return question


def catalogue_questions():
    """{category in lower case: Question} for every G7 question whose group exists, for
    HeadCatalogueItemForm and the page's script. One query."""
    existing = set(BOQItemGroup.objects.values_list('name', flat=True))
    return {category: q for category, q in QUESTIONS.items() if q.group in existing}


def join_group(item, group_name, profile):
    """G7: put a new catalogue item in `group_name`, with the activity entry the module sync
    writes. Called inside the catalogue form's transaction, so a member the stored-rules
    check refuses (BOQItemGroupMember.save) leaves no item behind either."""
    group = BOQItemGroup.objects.get(name=group_name)
    BOQItemGroupMember(group=group, item=item).save()
    log_activity(None, profile, f"Added RESCO BOQ catalogue item '{item.code}' to the "
                                f"formula group '{group_name}'",
                 entity_type='BOQItemMaster', entity_id=item.pk, action_code=ADDED_CODE)


def gap_of(item):
    """G8: (category, group name, group pk) when `item` is now a "not in their group" gap
    (DW-14C's rule, fp.group_gaps), else None. Three queries."""
    groups = fp.read_groups()
    for code, _description, category, name in fp.group_gaps(groups, fp.catalogue()):
        if code == item.code:
            return category, name, groups[name].pk
    return None


# ---------------------------------------------------------------------------
# The proposal: the live rules with one group's members changed
# ---------------------------------------------------------------------------

@dataclass
class Reader:
    """A formula that reads the group."""
    key: str
    code: str
    summary: str


@dataclass
class GroupProposal:
    group: object               # BOQItemGroup
    item: object                # BOQItemMaster
    adding: bool
    current: object             # RuleSet, what saves load now
    proposed: object | None     # RuleSet after the change; None when problems stop it
    edited_ids: set             # targets of the formulas reading the group (_compare)
    readers: list               # Reader, by target code
    problems: list


def members_of(group):
    """The group's members, by item code, in one query."""
    return list(BOQItemGroupMember.objects.filter(group=group).select_related('item')
                .order_by('item__code', 'pk'))


def categories_of(members):
    """The categories the group's members are in: the add picker offers only these
    (Zuber, 8 Dec, answer 3)."""
    return {m.item.category for m in members}


def add_candidates(group, members):
    """Active RESCO items in the group's category that are not in it. One query."""
    return list(BOQItemMaster.objects.filter(
        project_type=PROJECT_TYPE, is_active=True, category__in=categories_of(members))
        .exclude(pk__in=[m.item_id for m in members]).order_by('code'))


def _swapper(group, new_ids, gated_rule_ids):
    """A function giving a RuleSpec with this group's members replaced by `new_ids` in
    every sum, every cross-check and (for a rule gated on the group) the gate."""
    def swap_driver(driver):
        if driver.group_id == group.pk:
            return replace(driver, member_ids=new_ids)
        return driver

    def swap(spec):
        changes = {'drivers': tuple(swap_driver(d) for d in spec.drivers),
                   'check_drivers': tuple(swap_driver(d) for d in spec.check_drivers)}
        if spec.rule_id in gated_rule_ids:
            changes['requires_member_ids'] = new_ids
        return replace(spec, **changes)
    return swap


def _reads(spec, group, gated_rule_ids):
    return (spec.rule_id in gated_rule_ids
            or any(d.group_id == group.pk for d in spec.drivers + spec.check_drivers))


def _twice(spec):
    """Every way one item is counted twice by one formula's sum: {(item id, where)}, where
    is ('own', group id) for an item with its own row that is also in a group the formula
    sums, or (group a, group b) for an item in two summed groups. Cross-checks never sum."""
    own = {d.item_id for d in spec.drivers if d.item_id is not None}
    summed = [(d.group_id, set(d.member_ids)) for d in spec.drivers if d.group_id is not None]
    found = set()
    for gid, ids in summed:
        for item_id in ids & own:
            found.add((item_id, ('own', gid)))
    for i, (a, a_ids) in enumerate(summed):
        for b, b_ids in summed[i + 1:]:
            for item_id in a_ids & b_ids:
                found.add((item_id, tuple(sorted((a, b)))))
    return found


def _reading(group):
    """(the live rules, ids of rules gated on the group, the RuleSpecs that read it, their
    keys {target id: key}, Readers by code). Five queries: the rules (3), gates, keys."""
    current = load_rules(PROJECT_TYPE)
    gated = set(BOQFormulaRule.objects.filter(is_active=True, requires_group=group)
                .values_list('pk', flat=True))
    reading = [s for s in current.rules if _reads(s, group, gated)]
    keys = dict(BOQFormulaVersion.objects.filter(
        status=FORMULA_VERSION_PUBLISHED, target_id__in=[s.target_id for s in reading])
        .values_list('target_id', 'key'))
    readers = sorted((Reader(keys.get(s.target_id, ''), s.target_code or
                             current.codes.get(s.target_id, ''), s.summary) for s in reading),
                     key=lambda r: r.code)
    return current, gated, reading, keys, readers


def readers_of(group):
    """The formulas that read `group` (the group page's "Used by"). Five queries."""
    return _reading(group)[4]


def propose(group, item, *, adding):
    """The checks of G1/G2/G4 and the rule set saves would load after the change. Reads
    only: members (1), the live rules (3), gated rules (1), the keys (1), and when no
    problem stops it, the whole graph (3) and the group names (1)."""
    members = members_of(group)
    member_ids = [m.item_id for m in members]
    problems = []
    if group.name == MODULE_GROUP_NAME:
        problems.append(MODULES_READ_ONLY)
    if adding:
        categories = categories_of(members)
        if item.pk in member_ids:
            problems.append(ALREADY_IN.format(code=item.code, group=group.name))
        elif not (item.is_active and item.project_type == PROJECT_TYPE
                  and item.category in categories):
            problems.append(NOT_OFFERED.format(code=item.code, group=group.name,
                                               category=' or '.join(sorted(categories))))
        # The engine's order (_load_specs): members by item code.
        codes = {m.item_id: m.item.code for m in members}
        codes[item.pk] = item.code
        new_ids = tuple(sorted(set(member_ids) | {item.pk}, key=lambda i: (codes[i], i)))
    else:
        if item.pk not in member_ids:
            problems.append(NOT_IN.format(code=item.code, group=group.name))
        elif len(member_ids) == 1:
            # G4: an empty group would silently drop its Mark complete test
            # (boq_minimum_content_rules treats empty as missing) and zero its formulas.
            problems.append(LAST_MEMBER.format(group=group.name))
        new_ids = tuple(i for i in member_ids if i != item.pk)

    current, gated, reading, keys, readers = _reading(group)
    swap = _swapper(group, new_ids, gated)
    proposal = GroupProposal(group, item, adding, current, None,
                             {s.target_id for s in reading}, readers, problems)
    if problems:
        return proposal

    # A loop, over the whole stored graph (retired targets too), as a publish checks it:
    # adding a calculated item to a group its own formula reads.
    specs_all, codes_all, _units, _types, _wp, _default = _load_specs(True)
    codes_all = {**codes_all, item.pk: item.code}
    problems += [fp.plain_problem(p, '') for p in
                 graph_problems([swap(s) for s in specs_all], codes_all)]
    # Counted twice: only what the change adds, never what was so before (G2).
    names = dict(BOQItemGroup.objects.values_list('pk', 'name'))
    for spec in reading:
        for item_id, where in sorted(_twice(swap(spec)) - _twice(spec),
                                     key=lambda t: (codes_all.get(t[0], ''), str(t[1]))):
            key = keys.get(spec.target_id) or spec.target_code
            code = codes_all.get(item_id, '')
            if where[0] == 'own':
                problems.append(TWICE_OWN_ROW.format(code=code, key=key))
            else:
                other = next((g for g in where if g != group.pk), where[0])
                problems.append(TWICE_IN_GROUP.format(code=code, key=key,
                                                      other=names.get(other, '')))
    if problems:
        return proposal
    proposal.proposed = build_rule_set(
        [swap(s) for s in current.rules], {**current.codes, item.pk: item.code},
        {**current.units, item.pk: item.unit}, current.module_wp,
        current.default_module_wp)
    return proposal


# ---------------------------------------------------------------------------
# The effect (G3)
# ---------------------------------------------------------------------------

@dataclass
class FormulaRow:
    """One formula that reads the group, and what the change does to it on open BOQs."""
    key: str
    code: str
    summary: str
    boqs: int = 0
    up: int = 0
    down: int = 0
    to_zero: int = 0
    added: int = 0
    overrides_kept: int = 0


@dataclass
class GroupEffect:
    proposal: GroupProposal
    fingerprint: str                 # the live rules it was worked out against (G2)
    preview: object                  # fv.FormulaPreview from _compare
    rows: list = field(default_factory=list)       # FormulaRow
    gaps_gained: int = 0
    gaps_lost: int = 0

    @property
    def problems(self):
        return self.proposal.problems


def group_effect(group, item, *, adding):
    """What adding or removing `item` would do (G3). Reads only; a fixed number of queries
    whatever the number of BOQs. The fingerprint is read FIRST, so anything that changes
    after it (a publish, another group change, a catalogue save) refuses the change."""
    fingerprint = fv.live_fingerprint()
    proposal = propose(group, item, adding=adding)
    preview = fv.FormulaPreview(None, '', 0, '', fingerprint, '')
    effect = GroupEffect(proposal, fingerprint, preview)
    if proposal.proposed is None:
        return effect
    boqs, sheets, ordered = fv._load_boqs()
    preview.failures, preview.below_zero = fv._compare(proposal, boqs, sheets, ordered,
                                                       preview)
    effect.rows = _rows(proposal, preview)
    effect.gaps_gained, effect.gaps_lost = _gap_moves(proposal, boqs, sheets)
    return effect


def _rows(proposal, preview):
    rows = {r.code: FormulaRow(r.key, r.code, r.summary) for r in proposal.readers}
    sites = {}
    for change in preview.changes:
        row = rows.get(change.code)
        if row is None:
            continue                  # a chain effect: shown in "Other items that move"
        sites.setdefault(change.code, set()).add(change.site)
        attr = {'up': 'up', 'down': 'down', 'to 0': 'to_zero', 'added': 'added'}[change.kind]
        setattr(row, attr, getattr(row, attr) + 1)
    for _site, _status, code, *_rest in preview.overrides_kept:
        if code in rows:
            rows[code].overrides_kept += 1
    for code, row in rows.items():
        row.boqs = len(sites.get(code, ()))
    return list(rows.values())


def _gap_moves(proposal, boqs, sheets):
    """(open BOQs that would gain a Mark complete gap, open BOQs that would lose one), by
    minimum_content_gaps(), the rule Mark complete itself runs, on each open BOQ's saved
    lines. Three queries. A test is changed only if it reads this group; on a removal the
    item still counts if it is in another of the test's groups."""
    rules = boq_minimum_content_rules()
    group, item = proposal.group, proposal.item
    tests = {key: names for key, names, _accb in BOQ_MINIMUM_CONTENT}
    elsewhere = set(BOQItemGroupMember.objects.filter(item=item).exclude(group=group)
                    .values_list('group__name', flat=True))
    after_rules = []
    for key, ids, accb in rules:
        names = tests.get(key, ())
        if group.name in names:
            if proposal.adding:
                ids = ids | {item.pk}
            elif not elsewhere & set(names):
                ids = ids - {item.pk}
        after_rules.append((key, ids, accb))
    accb_id = (BOQItemMaster.objects.filter(code=ACCB_CONFIGURED_CODE)
               .values_list('pk', flat=True).first())
    gained = lost = 0
    for boq in boqs:
        if not boq.counted or fv._bucket(boq.status) != fv.BUCKET_OPEN:
            continue
        ids = {line.item_master_id for line in sheets.get(boq.pk, [])
               if line.item_master_id is not None and (line.boq_quantity or 0) > 0}
        before = set(minimum_content_gaps(ids, accb_id in ids, rules))
        after = set(minimum_content_gaps(ids, accb_id in ids, after_rules))
        gained += bool(after - before)
        lost += bool(before - after)
    return gained, lost


# ---------------------------------------------------------------------------
# The change (G1, G2, G5)
# ---------------------------------------------------------------------------

def change_member(user, *, group, item, adding, reason, fingerprint):
    """Add `item` to `group` or remove it, as the Head confirmed on the effect screen.
    Raises GroupRefused (nothing written) or returns the member's group.

    ONE TRANSACTION under the publish's locks, every check before the write. Writes the
    member row and one activity entry; no BOQ line, recalculation record or notification."""
    # DW-R24: only the Design Head (the flag, an active account and profile). The deputy,
    # an Admin and a superuser without the flag are refused: a group change moves every
    # RESCO BOQ's next save, as a publish does, and the ruling names one person.
    if not fv.is_publisher(user):
        raise GroupRefused(HEAD_ONLY)
    # M1: nothing new until the editor is live (formula versions exist).
    if not fv.versions_exist():
        raise GroupRefused(fv.NOT_LIVE)
    reason = (reason or '').strip()
    if not reason:
        raise GroupRefused(REASON_NEEDED)
    profile = user.profile
    try:
        with transaction.atomic():
            fv._lock_boqs()
            # Under the locks: no publish or other group change can land after this read.
            if fv.live_fingerprint() != fingerprint:
                raise GroupRefused(fv.FORMULAS_CHANGED)
            group = BOQItemGroup.objects.get(pk=group.pk)
            item = BOQItemMaster.objects.get(pk=item.pk)
            proposal = propose(group, item, adding=adding)
            if proposal.problems:
                raise GroupRefused(' '.join(proposal.problems))
            boqs, sheets, ordered = fv._load_boqs()
            failures, below = fv._compare(proposal, boqs, sheets, ordered)
            if failures or below:
                raise GroupRefused(fv._failure_text(failures, below, NOTHING_CHANGED))
            try:
                if adding:
                    # save() re-checks the whole stored graph (B-2a); a refusal rolls back.
                    BOQItemGroupMember(group=group, item=item).save()
                else:
                    BOQItemGroupMember.objects.get(group=group, item=item).delete()
            except ValidationError as exc:
                raise GroupRefused('Refused while saving, nothing written: '
                                   + ' '.join(exc.messages))
            verb, word, code = (('Added', 'to', ADDED_CODE) if adding
                                else ('Removed', 'from', REMOVED_CODE))
            log_activity(None, profile,
                         f"{verb} RESCO BOQ catalogue item '{item.code}' {word} the formula "
                         f"group '{group.name}'. Reason: {reason}",
                         entity_type='BOQItemMaster', entity_id=item.pk, action_code=code)
    except OperationalError as exc:
        if fv._is_lock_timeout(exc):
            raise GroupRefused(fv.BUSY)
        raise
    return group
