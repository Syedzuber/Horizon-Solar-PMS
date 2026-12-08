"""
DW-14C — the Formulas page's logic: see every BOQ formula, try it on a site, try a change
and see its effect. NOTHING HERE WRITES. The views are in formula_page_views.py.

ONE ENGINE (C2). Every figure, working and effect comes from the server: evaluate() for a
site, formula_versions.try_formula()/formula_effect() (DW-14B's _propose, _load_boqs and
_compare) for a change. This module only reads the form, words the rule and decides which
sites a person may see figures for. No arithmetic is done in JavaScript.

THE STORED SHAPE (C6). A formula is shown the way it is stored: R20 is a sum x 4 + 4, never
rewritten into an equivalent. An unchanged formula posts back exactly as stored: its driver
labels and its summary are carried over (Zuber, answers 2 and "old descriptions"). Once a
formula is CHANGED its stored summary is dropped and the item's catalogue description opens
the words and the working instead, so the text can never contradict the new sum.

KEYS. With versions the key is the version's; without (production before go-live) it is
the rules file's, and hidden where the live rule differs from the file (C11, answer 7). A
formula the page must check under no known key (a new one, or a live rule no file or
version names) uses PLACEHOLDER_KEY, which is never shown: next_free_key() would say R1 on a
database with no versions, the file's R1 (Zuber, answer on Add a formula).

ACCESS (C5, B-5a Q-B: no read widens). Totals are for everyone; a figure from one site is
shown only to someone who can open that site's BOQ (permissions.boq_readable_projects_q).
"""
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from django.db.models import Q
from django.utils import formats, timezone

from . import formula_versions as fv
from .accb import ACCB_CONFIGURED_CODE
from .boq_formulas import (
    DRIVER_ROLE_CHECK, FormulaError, ROUND_NONE, ROUND_UP, SITE_FACTOR_MODULE_WP, evaluate,
    read_sheet, sheet_inputs,
)
from .formula_checks import LOCKED_KEYS, LOCKED_TARGETS
from .management.commands.load_formula_rules import (
    DEFAULT_FILE, _PLACES, _plain, _rules_with_drivers, read_file,
)
from .management.commands.recalculate_open_boqs import OPEN_STATUSES
from .models import (
    BOQ, BOQFormulaRule, BOQFormulaVersion, BOQItemGroup, BOQItemGroupMember, BOQItemMaster,
    DESIGN_ASSIGNMENT_STATUS_CHOICES, FORMULA_VERSION_PUBLISHED, Project,
)

PROJECT_TYPE = fv.PROJECT_TYPE

#: The key a formula is checked under when it has none to show. KEY_RE accepts it, no rule
#: or version uses it, and it is stripped from every sentence before a person reads it.
PLACEHOLDER_KEY = 'TRYNEW'

#: The column limits (BOQFormulaRule / BOQFormulaDriver): 12 digits, 6 places (4 for the
#: constant). A figure the column could not hold is refused here, beside the field.
MAX_DIGITS = 12
LABEL_MAX = 64          # BOQFormulaDriver.label
SUMMARY_MAX = 200       # BOQFormulaRule.summary
SHORT_DESCRIPTION = 40  # A new item row's name: this much of the description, then the code

# --- Words a person reads (P8, approved 7 Dec) ------------------------------------------
TEST_LINE = 'This is a test. Nothing is saved and no BOQ changes.'
LOCKED_NOTE = fv.LOCKED_NOTE       # one sentence, shared with DW-14D's draft refusals
NOT_A_DESIGN_USER = fv.NOT_A_DESIGN_USER
PICK_SITE = 'Pick a site from the list.'
PICK_REF = 'Pick an item or group from the list.'
PICK_ITEM = 'Pick an item from the list.'
ENTER_NUMBER = 'Enter a number.'
NOT_NEGATIVE = 'Use 0 or more.'
DIVISOR_ABOVE_ZERO = 'Divide by a number above 0.'
TOO_LARGE = 'That number is too large.'
OWN_ITEM = "An item can't be worked out from itself."
NOTHING_TO_ADD = "Add an item or a 'Then add' number."
ACCB_DRIVER = "{code} is changed only in the ACCB section, so a formula can't read it."
MODULE_TARGET = "Modules are typed in by hand, so they can't have a formula."
MANDATORY_TARGET = "{code} is filled in by hand on every BOQ, so it can't have a formula."
ACCB_TARGET = "{code} is set by the ACCB section, so it can't have a formula."
HAS_FORMULA = '{code} already has a formula.'
ALREADY_IN = '{name} is already in this formula.'
LOOP = 'This would make a loop: {codes} would each need the other worked out first.'
COUNTED_TWICE_ITEM = '{code} is counted twice: it is in {group} and also has its own row.'
COUNTED_TWICE_GROUPS = '{a} and {b} share {codes}, so those are counted twice.'
TOO_LARGE_AT_SITE = 'the figure would be too large for a BOQ line'
CANNOT_WORK_OUT = "the formula can't be worked out there"
ALL_IN_GROUP = 'Every inverter, DCDB, ACDB, module and structure is in its group.'
NO_HISTORY = 'History starts when the editor goes live.'
KEY_HIDDEN = "This formula differs from the rules file, so its key isn't shown."
NO_MORE_TO_ADD = 'Every item that can have a formula already has one.'
# DW-14D (P7, approved 8 Dec; "the Design Head", never a name, in status lines: answer 5).
TEST_LINE_LIVE = ('Try a change and see its effect. Save it as a draft, then submit it to '
                  'the Design Head. Only the Design Head publishes, and no BOQ changes '
                  'until it is next saved.')
WAITING = 'Waiting for the Design Head'
DRAFT_BY = 'Draft by {name}, saved {when}'
RETURNED_LINE = 'Returned by {name}: {note}'
SWITCHED_OFF = 'Switched off'
DRAFT_SAVED = 'Draft saved.'
SUBMITTED_DONE = 'Submitted to the Design Head.'
TAKEN_BACK_DONE = 'Taken back. It is a draft again.'
RETURNED_DONE = 'Returned with your note.'
DISCARDED_DONE = 'Discarded.'
FILTERS = (('all', 'All'), ('waiting', 'Waiting'), ('drafts', 'Drafts'),
           ('off', 'Switched off'))

STATUS_LABELS = dict(DESIGN_ASSIGNMENT_STATUS_CHOICES)


def _num(value):
    """A number as a person writes it: 4.000000 -> '4', 0.100000 -> '0.1'."""
    return format(_plain(Decimal(value)), 'f')


def short_description(description, limit=SHORT_DESCRIPTION):
    """The catalogue description cut at a word boundary to `limit` characters, with '…'."""
    text = ' '.join((description or '').split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(' ', 1)[0] or text[:limit]
    return cut.rstrip(' ,;:-') + '…'


def item_label(code, description):
    """What a NEW item row is called (Zuber, answer 2): a short description and the code,
    e.g. 'ESE Type II Lightning Arresters… (OPX-176)'. Fits BOQFormulaDriver.label."""
    tail = f' ({code})'
    return short_description(description, LABEL_MAX - len(tail)) + tail


def new_summary(description):
    """The opening words of a changed or new formula: the item's catalogue description
    ("old descriptions" answer), cut to BOQFormulaRule.summary's length."""
    return short_description(description, SUMMARY_MAX) or 'Calculated'


# ---------------------------------------------------------------------------
# The formula in words (answer 4: ×, ÷ and "rounded up", built from the rule's fields)
# ---------------------------------------------------------------------------

def driver_name(driver, descriptions):
    """A driver as the words name it: its label; else a group's name; else an item's short
    description and code. `descriptions` is {item code: description}."""
    if driver.get('label'):
        return driver['label']
    if 'group' in driver:
        return driver['group']
    code = driver['item']
    return item_label(code, descriptions.get(code, '')) if descriptions.get(code) else code


def formula_words(entry, descriptions):
    """The rule in one line for this page, e.g.
    '= (all inverters + all DCDBs + all ACDBs) × 4 + 4, rounded up'.

    BUILT FROM THE FIELDS AS STORED (C6): the multiplier, divisor and constant are written
    even where another arrangement would read shorter. A negative weight (INC 2P, locked)
    is written with a minus; the wattage factor, the clamp and the cross-check are named
    after the rounding. formula_text() in the loader is left alone (answer 4)."""
    summed = [d for d in entry['drivers'] if d.get('role') != DRIVER_ROLE_CHECK]
    if not summed:
        return f"= {_num(entry['constant'])}, a fixed figure"
    joined = ''
    for n, d in enumerate(summed):
        weight = Decimal(d['weight'])
        size = -weight if weight < 0 else weight
        name = driver_name(d, descriptions)
        if name.startswith('on the '):
            # L12: R24/R25's stored label "on the Tin Shade line" reads as the number on
            # it. Page wording only; the stored label is not changed.
            name = 'number ' + name
        term = name if size == 1 else f'{_num(size)} × {name}'
        if n == 0:
            joined = ('− ' + term) if weight < 0 else term
        else:
            joined += (' − ' if weight < 0 else ' + ') + term
    text = '= ' + (joined if len(summed) == 1 else f'({joined})')
    if Decimal(entry['multiplier']) != 1:
        text += f" × {_num(entry['multiplier'])}"
    if entry.get('site_factor') == SITE_FACTOR_MODULE_WP:
        text += ' × module wattage'      # L12: words only; the factor is the module's Wp
    if Decimal(entry['divisor']) != 1:
        text += f" ÷ {_num(entry['divisor'])}"
    if Decimal(entry['constant']):
        text += f" + {_num(entry['constant'])}"
    text += ', rounded up' if entry['rounding'] == ROUND_UP else ', exact to 0.01'
    if entry['floor_one_when_driven']:
        # Short in the sentence: 34 of the 40 formulas have it, and the form's checkbox
        # carries the full wording ("At least 1 when any of these items is on the BOQ").
        text += ', at least 1'
    if entry.get('clamp_at_zero'):
        text += ', below 0 set to 0 with a warning'
    if entry.get('warning_check'):
        checks = len(entry['drivers']) - len(summed)
        text += f', checked against {checks} structure lines'
    return text


# ---------------------------------------------------------------------------
# The live formulas, their keys and the catalogue
# ---------------------------------------------------------------------------

@dataclass
class Formula:
    """One live formula as the list and the open pane show it."""
    rule: object                    # BOQFormulaRule, drivers joined in
    entry: dict                     # rule_to_entry(), with 'key' set to the check key
    target: object                  # BOQItemMaster
    shown_key: str | None           # None: no key shown (C11)
    check_key: str                  # the key _propose() is given (never shown if placeholder)
    own_rule_key: str | None        # passed to _propose() when no version records the key
    words: str = ''
    key_note: str = ''
    # DW-14D, with versions only:
    switched_off: bool = False      # its live version is off: no active rule, still listed (L7)
    live_number: int | None = None  # the live version's number
    change: object = None           # the item's open change (BOQFormulaVersion), or None

    @property
    def locked(self):
        return self.check_key in LOCKED_KEYS or self.target.code in LOCKED_TARGETS


def has_versions():
    """True once start_formula_versions has run (the database is in charge). One query."""
    return BOQFormulaVersion.objects.exists()


@dataclass
class VersionState:
    """Every version in one read (DW-14D): each target's key, each key's live version and
    each target's open change."""
    keys: dict = field(default_factory=dict)      # target code -> key (V3: fixed for ever)
    live: dict = field(default_factory=dict)      # key -> newest published version
    open: dict = field(default_factory=dict)      # target code -> open change


def version_state():
    """One query, whatever the number of versions: every version with its target, without
    the stored preview (the only large column, never shown here)."""
    state = VersionState()
    for v in (BOQFormulaVersion.objects.select_related('target').defer('preview')
              .order_by('key', 'number')):
        state.keys[v.target.code] = v.key
        if v.status == FORMULA_VERSION_PUBLISHED:
            state.live[v.key] = v
        elif v.status in fv.OPEN_CHANGE_STATUSES:
            state.open[v.target.code] = v
    return state


def live_formulas(descriptions, versions, group_names=None, state=None):
    """Every active RESCO formula on an active target, in catalogue order, with its keys;
    with versions also every switched-off formula (L7) and each one's open change.

    Queries: the rules, their drivers, the drivers' items and groups (_rules_with_drivers,
    four), plus one (version_state) when versions exist. The rules file is read from disk
    (no query) when they do not. `group_names` parses a switched-off version; the page
    passes the groups it has already read, and `state` when it has read version_state()."""
    rules = _rules_with_drivers(BOQFormulaRule.objects.filter(
        is_active=True, target__is_active=True, target__project_type=PROJECT_TYPE))
    out = []
    if versions:
        state = state or version_state()
        keys = state.keys
        for rule in rules:
            entry = fv.rule_to_entry(rule)
            key = keys.get(rule.target.code)
            if key is None:
                # An active rule with no version (written outside the publish service):
                # shown, checked under the placeholder, its own rule not counted twice.
                out.append(Formula(rule, {**entry, 'key': PLACEHOLDER_KEY}, rule.target,
                                   None, PLACEHOLDER_KEY, PLACEHOLDER_KEY))
            else:
                out.append(Formula(rule, {**entry, 'key': key}, rule.target, key, key, None))
        # L7: a formula switched off has no active rule but stays listed, from its live
        # version (the formula as it was, marked off).
        listed = {f.target.code for f in out}
        for key, live in state.live.items():
            target = live.target
            if (live.definition.get('active', True) or target.code in listed
                    or not target.is_active or target.project_type != PROJECT_TYPE):
                continue
            entry = fv.parse_definition(live.definition, group_names or set())
            out.append(Formula(None, {**entry, 'key': key}, target, key, key, None,
                               switched_off=True))
        for f in out:
            live = state.live.get(f.check_key)
            f.live_number = live.number if live is not None else None
            f.change = state.open.get(f.target.code)
    else:
        _groups, file_rules, _sha = read_file(DEFAULT_FILE)
        in_file = {r['target']: r for r in file_rules}
        for rule in rules:
            entry = fv.rule_to_entry(rule)
            f = in_file.get(rule.target.code)
            key = f['key'] if f is not None else PLACEHOLDER_KEY
            entry = {**entry, 'key': key}
            # C11 (answer 7): the key is shown only where the live rule is the file's.
            same = f is not None and fv._same_formula(entry, f)
            out.append(Formula(rule, entry, rule.target, key if same else None, key, key,
                               key_note='' if same else KEY_HIDDEN))
    for f in out:
        f.words = formula_words(f.entry, descriptions)
    out.sort(key=lambda f: (f.target.sort_order, f.target.code))
    return out


def new_changes(state, formulas):
    """Open changes for an item that has no formula yet (a new formula's draft), in code
    order: listed under All, Drafts and Waiting beside the formulas. No query: they are in
    version_state()'s read."""
    if state is None:
        return []
    listed = {f.target.code for f in formulas}
    return [v for code, v in sorted(state.open.items()) if code not in listed]


def status_line(change):
    """The open change in a line (P7): "Draft by …, saved …", "Waiting for the Design
    Head" or "Returned by …: note". Names only for who did something (answer 5)."""
    if change is None:
        return ''
    if change.status == fv.FORMULA_VERSION_SUBMITTED:
        return WAITING
    if change.status == fv.FORMULA_VERSION_RETURNED:
        return RETURNED_LINE.format(name=change.returned_by_name, note=change.return_note)
    when = formats.date_format(timezone.localtime(change.updated_at), 'j M Y, H:i')
    return DRAFT_BY.format(name=change.drafted_by_name, when=when)


def filter_kind(change, switched_off=False):
    """Which filters (L7) a row falls under, besides All."""
    kinds = set()
    if switched_off:
        kinds.add('off')
    if change is not None:
        kinds.add('waiting' if change.status == fv.FORMULA_VERSION_SUBMITTED else 'drafts')
    return kinds


def search(formulas, query):
    """The formulas whose item name, code or key contains `query` (any case)."""
    q = (query or '').strip().lower()
    if not q:
        return formulas
    return [f for f in formulas
            if q in f.target.description.lower() or q in f.target.code.lower()
            or (f.shown_key and q in f.shown_key.lower())]


def catalogue():
    """{code: BOQItemMaster} for every RESCO item. One query; the item list, the names in
    the words and the Add a formula candidates all come from it."""
    return {m.code: m for m in BOQItemMaster.objects.filter(project_type=PROJECT_TYPE)
            .order_by('category', 'sort_order', 'code')}


def add_candidates(items, formulas):
    """C10: active RESCO items that may get a formula: not mandatory, not a module, not
    the configured ACCB item (OPX-273), no active formula. No query."""
    taken = {f.target.code for f in formulas}
    return [m for m in items.values()
            if m.is_active and not m.is_mandatory and not m.is_module
            and m.code != ACCB_CONFIGURED_CODE and m.code not in taken]


def target_refusal(item, formulas):
    """The refusal for Add a formula on `item`, or ''. A forged post meets these words."""
    if item is None or not item.is_active or item.project_type != PROJECT_TYPE:
        return PICK_ITEM
    if item.code == ACCB_CONFIGURED_CODE:
        return ACCB_TARGET.format(code=item.code)
    if item.is_module:
        return MODULE_TARGET
    if item.is_mandatory:
        return MANDATORY_TARGET.format(code=item.code)
    if any(f.target.code == item.code for f in formulas):
        return HAS_FORMULA.format(code=item.code)
    return ''


def new_formula_keys(item):
    """(check key, own rule key) for Add a formula on `item`. An item that ever had a
    version keeps its key for ever (V3); otherwise the placeholder, never next_free_key().
    One query."""
    key = (BOQFormulaVersion.objects.filter(target=item)
           .values_list('key', flat=True).first())
    return (key or PLACEHOLDER_KEY), None


# ---------------------------------------------------------------------------
# Groups (C7)
# ---------------------------------------------------------------------------

@dataclass
class Group:
    name: str
    label: str
    members: list = field(default_factory=list)     # [(code, description)]
    pk: int = 0                                     # DW-14E: the group page's address


def read_groups():
    """{name: Group} with members, in two queries."""
    groups = {g.name: Group(g.name, g.label, pk=g.pk)
              for g in BOQItemGroup.objects.order_by('name')}
    for name, code, description in (BOQItemGroupMember.objects.order_by('group__name',
                                                                         'item__code')
                                    .values_list('group__name', 'item__code',
                                                 'item__description')):
        groups[name].members.append((code, description))
    return groups


def group_gaps(groups, items):
    """C7, rule (a) (Zuber, 7 Dec): active RESCO items that look as if they belong to a group
    but are not in it. A group is checked only when all its members share ONE category and
    no other group takes members from that category, so the earthing groups, which share
    "Earthing" with the strip, bolts and pits, are not. Returns [(code, description,
    category, group name)]. No query: `items` is catalogue()."""
    cats = {}
    for g in groups.values():
        cats[g.name] = {items[c].category for c, _d in g.members if c in items}
    owners = {}
    for name, found in cats.items():
        for c in found:
            owners.setdefault(c, set()).add(name)
    gaps = []
    for g in groups.values():
        found = cats[g.name]
        if len(found) != 1:
            continue
        category = next(iter(found))
        if owners[category] != {g.name}:
            continue
        members = {c for c, _d in g.members}
        for m in items.values():
            if (m.is_active and m.category == category and m.code not in members):
                gaps.append((m.code, m.description, category, g.name))
    return sorted(gaps)


# ---------------------------------------------------------------------------
# The form: Try a change / Add a formula
# ---------------------------------------------------------------------------

def ref_of(driver):
    return f"g:{driver['group']}" if 'group' in driver else f"i:{driver['item']}"


@dataclass
class Row:
    ref: str = ''
    number: str = ''
    error: str = ''


@dataclass
class ChangeForm:
    rows: list = field(default_factory=list)
    multiplier: str = '1'
    divisor: str = '1'
    constant: str = '0'
    rounding: str = ROUND_UP
    floor: bool = False
    errors: dict = field(default_factory=dict)      # field -> sentence; 'form' for the whole
    warnings: list = field(default_factory=list)

    @property
    def has_errors(self):
        return bool(self.errors) or any(r.error for r in self.rows)


def form_from_entry(entry):
    """The form showing a stored formula exactly as stored (C6). Check lines are not rows
    (only the locked INC 2P has them, and it has no form)."""
    rows = [Row(ref_of(d), _num(d['weight'])) for d in entry['drivers']
            if d.get('role') != DRIVER_ROLE_CHECK]
    return ChangeForm(rows=rows, multiplier=_num(entry['multiplier']),
                      divisor=_num(entry['divisor']), constant=_num(entry['constant']),
                      rounding=entry['rounding'], floor=entry['floor_one_when_driven'])


def blank_form():
    return ChangeForm(rows=[Row()])


def ref_choices(items, groups, target, stored_entry=None):
    """{ref: name} a row may name: every group, then active RESCO items by category,
    WITHOUT the target itself and WITHOUT OPX-273 (answer 5: ACCB saves do not recalculate,
    so a formula reading it would go stale). A driver the stored formula already has is
    kept even if its item has since been retired, so an unchanged formula posts back."""
    out = {f'g:{name}': name for name in groups}
    for m in items.values():
        if m.is_active and m.code not in (target.code, ACCB_CONFIGURED_CODE):
            out[f'i:{m.code}'] = f'{m.code} · {short_description(m.description, 60)}'
    for d in (stored_entry or {}).get('drivers', []):
        if d.get('role') != DRIVER_ROLE_CHECK:
            out.setdefault(ref_of(d), driver_name(d, {}))
    return out


def choice_groups(choices, items):
    """The item list's sections for the template: groups first, then items by category."""
    groups = [(ref, name) for ref, name in choices.items() if ref.startswith('g:')]
    by_cat = {}
    for ref, name in choices.items():
        if ref.startswith('i:'):
            item = items.get(ref[2:])
            by_cat.setdefault(item.category if item else 'Other', []).append((ref, name))
    return [('Groups', groups)] + [(c or 'Other', rows) for c, rows in sorted(by_cat.items())]


def _number(text, places, *, divisor=False):
    """(Decimal or None, error). Blank, not a number, below 0, too many places, too large."""
    text = (text or '').strip()
    if not text:
        return None, ENTER_NUMBER
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError):
        return None, ENTER_NUMBER
    if not value.is_finite():
        return None, ENTER_NUMBER
    if divisor and value <= 0:
        return None, DIVISOR_ABOVE_ZERO
    if value < 0:
        return None, NOT_NEGATIVE
    if value.as_tuple().exponent < -places:
        return None, f'Use at most {places} decimal places.'
    if abs(value) >= Decimal(10) ** (MAX_DIGITS - places):
        return None, TOO_LARGE
    return _plain(value), ''


def read_form(post):
    """The form as posted, every typed value kept as typed (an error never loses a row).
    A row with neither an item nor a number is a blank row and is dropped."""
    refs, numbers = post.getlist('ref'), post.getlist('number')
    rows = []
    for n in range(max(len(refs), len(numbers))):
        ref = refs[n].strip() if n < len(refs) else ''
        number = numbers[n].strip() if n < len(numbers) else ''
        if ref or number:
            rows.append(Row(ref, number))
    return ChangeForm(rows=rows, multiplier=post.get('multiplier', '').strip(),
                      divisor=post.get('divisor', '').strip(),
                      constant=post.get('constant', '').strip(),
                      rounding=post.get('rounding', ROUND_UP),
                      floor=post.get('floor') == '1')


def build_entry(form, *, target, key, stored_entry, choices, items, groups):
    """The rules-file entry the form describes, or None when the form has errors (set on
    the form, beside each field). Pure apart from what the caller passed in.

    UNCHANGED FORMULAS POST BACK UNCHANGED: a row that keeps a stored driver's item or
    group keeps its label (answer 2), and the stored summary is kept only when the whole
    formula is the same; otherwise the item's description opens it ("old descriptions")."""
    stored_labels = {ref_of(d): d['label'] for d in (stored_entry or {}).get('drivers', [])
                     if d.get('role') != DRIVER_ROLE_CHECK}
    seen, drivers = {}, []
    for row in form.rows:
        if not row.ref:
            row.error = PICK_REF
            continue
        if row.ref == f'i:{target.code}':
            row.error = OWN_ITEM
            continue
        if row.ref == f'i:{ACCB_CONFIGURED_CODE}':
            row.error = ACCB_DRIVER.format(code=ACCB_CONFIGURED_CODE)
            continue
        if row.ref not in choices:
            row.error = PICK_REF
            continue
        name = row.ref[2:]
        if row.ref in seen:
            row.error = ALREADY_IN.format(name=name)
            continue
        weight, error = _number(row.number, _PLACES['weight'])
        if error:
            row.error = error
            continue
        seen[row.ref] = True
        if row.ref.startswith('g:'):
            driver = {'group': name}
        else:
            item = items[name]
            driver = {'item': name, 'unit': item.unit}
        driver['weight'] = weight
        driver['label'] = stored_labels.get(row.ref) if row.ref in stored_labels else (
            '' if row.ref.startswith('g:') else item_label(name, items[name].description))
        drivers.append(driver)
    values = {}
    for name in ('multiplier', 'divisor', 'constant'):
        value, error = _number(getattr(form, name), _PLACES[name], divisor=name == 'divisor')
        if error:
            form.errors[name] = error
        values[name] = value
    if form.rounding not in (ROUND_UP, ROUND_NONE):
        form.rounding = ROUND_UP
    if form.has_errors:
        return None
    if not drivers and not values['constant']:
        form.errors['form'] = NOTHING_TO_ADD
        return None
    form.warnings = counted_twice(drivers, groups)
    entry = {
        'key': key, 'target': target.code, 'unit': target.unit,
        'summary': new_summary(target.description),
        'drivers': drivers, 'multiplier': values['multiplier'],
        'divisor': values['divisor'], 'constant': values['constant'],
        'rounding': form.rounding, 'floor_one_when_driven': form.floor, 'active': True,
        'excel': fv.NO_EXCEL,
    }
    if stored_entry is not None:
        # The stored check lines and DW-6 extras ride along unchanged (no changeable rule
        # has any today; the locked ones never reach here).
        entry['drivers'] += [d for d in stored_entry['drivers']
                             if d.get('role') == DRIVER_ROLE_CHECK]
        for extra in ('site_factor', 'clamp_at_zero', 'warning_check'):
            if extra in stored_entry:
                entry[extra] = stored_entry[extra]
        if fv._same_formula({**entry, 'summary': stored_entry['summary']}, stored_entry):
            entry['summary'] = stored_entry['summary']
    return entry


def _as_typed(value):
    """A stored draft value as the form shows it: a number as a person writes it, anything
    else (a draft saved with errors keeps what was typed) as it was."""
    text = '' if value is None else str(value)
    try:
        return _num(text)
    except (InvalidOperation, ValueError):
        return text


def form_from_definition(definition):
    """DW-14D: the form showing a saved draft, complete or not, exactly as it was saved:
    rows, numbers, rounding and the floor. Check lines are not rows (as form_from_entry)."""
    rows = []
    for d in definition.get('drivers') or []:
        if d.get('role') == DRIVER_ROLE_CHECK:
            continue
        ref = (f"g:{d['group']}" if d.get('group') else
               f"i:{d['item']}" if d.get('item') else '')
        rows.append(Row(ref, _as_typed(d.get('weight'))))
    return ChangeForm(rows=rows or [Row()],
                      multiplier=_as_typed(definition.get('multiplier', '1')),
                      divisor=_as_typed(definition.get('divisor', '1')),
                      constant=_as_typed(definition.get('constant', '0')),
                      rounding=definition.get('rounding') or ROUND_UP,
                      floor=bool(definition.get('floor_one_when_driven')))


def draft_definition(form, *, target, items):
    """L4: a draft may be saved with errors. The form as typed, in the rules-file entry's
    shape: what the parser would refuse (a blank number, an unknown item) is kept as typed,
    so the draft reopens exactly as it was left; submitting refuses it until it is fixed.
    Labels are not kept: build_entry() works them out again from the live formula."""
    drivers = []
    for row in form.rows:
        if row.ref.startswith('g:'):
            driver = {'group': row.ref[2:]}
        elif row.ref.startswith('i:'):
            code = row.ref[2:]
            driver = {'item': code, 'unit': items[code].unit if code in items else ''}
        else:
            driver = {'item': ''}
        driver.update(weight=row.number, label='')
        drivers.append(driver)
    return {'target': target.code, 'unit': target.unit,
            'summary': new_summary(target.description), 'drivers': drivers,
            'multiplier': form.multiplier, 'divisor': form.divisor, 'constant': form.constant,
            'rounding': form.rounding, 'floor_one_when_driven': form.floor, 'active': True,
            'excel': fv.NO_EXCEL}


def seen_digest(entry):
    """L4: the formula whose effect was shown, as a fingerprint the form posts back with
    Submit or Publish, so a change edited after "See the effect" is not sent unseen."""
    return fv._digest(fv.definition_json(entry))


def counted_twice(drivers, groups):
    """Answer 6: warnings (never refusals) for an item counted twice, through its own row
    and a group, or through two groups that share a member."""
    members = {d['group']: {c for c, _d in groups[d['group']].members}
               for d in drivers if 'group' in d and d['group'] in groups}
    out = []
    for d in drivers:
        if 'item' in d:
            for name, codes in members.items():
                if d['item'] in codes:
                    out.append(COUNTED_TWICE_ITEM.format(code=d['item'], group=name))
    names = sorted(members)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            shared = sorted(members[a] & members[b])
            if shared:
                out.append(COUNTED_TWICE_GROUPS.format(a=a, b=b, codes=', '.join(shared)))
    return out


_LOOP_RE = re.compile(r'Formula rules form a loop; none of these can be worked out first: '
                      r'(?P<codes>.+)\.$')


def plain_problem(text, key):
    """DW-14B's refusal reworded for this page: a loop in Zuber's words, and the placeholder
    key never shown (answer on Add a formula)."""
    m = _LOOP_RE.match(text)
    if m:
        return LOOP.format(codes=m.group('codes'))
    if key == PLACEHOLDER_KEY:
        text = text.replace(f'rule {PLACEHOLDER_KEY}: ', '').replace(f'{PLACEHOLDER_KEY}: ', '')
        text = text.replace(PLACEHOLDER_KEY, 'this formula')
    return text


def check_change(entry, *, target, key, own_rule_key):
    """(proposal or None, problems as sentences). try_formula() reads only."""
    try:
        proposal = fv.try_formula(entry, key=key, target=target, own_rule_key=own_rule_key)
    except fv.FormulaRefused as exc:
        return None, [plain_problem(exc.message, key)]
    return proposal, [plain_problem(p, key) for p in proposal.problems]


# ---------------------------------------------------------------------------
# Sites the user can open (C4, C5)
# ---------------------------------------------------------------------------

def open_boq_q():
    """DW-13's scope of open BOQs, as _load_boqs() counts them: RESCO, not deleted, not a
    test or Cancelled site, design status before the Head's release (OPEN_STATUSES)."""
    return (Q(project__project_type=PROJECT_TYPE, project__is_deleted=False,
              project__is_test=False, project__design_assignment__status__in=OPEN_STATUSES)
            & ~Q(project__status='Cancelled'))


def open_sites(readable):
    """[(boq pk, project_id, status label)] of the open RESCO BOQs the user can open, by
    site code. One query. `readable` is readable_sites()'s answer (None: every site); the
    filter is applied to the answer rather than rebuilt as a second Q, which would repeat
    the deputy lookup boq_readable_projects_q() makes."""
    rows = (BOQ.objects.filter(open_boq_q())
            .values_list('pk', 'project__project_id', 'project__design_assignment__status')
            .order_by('project__project_id'))
    return [(pk, site, STATUS_LABELS.get(status, status)) for pk, site, status in rows
            if readable is None or site in readable]


def readable_sites(user_q, every_site):
    """The project_ids of RESCO sites the user can open, or None for a portfolio reader
    (the Head, his deputy, Design QC: boq_readable_projects_q() returned the empty Q).
    One query, none for a portfolio reader."""
    if every_site:
        return None
    return set(Project.objects.filter(user_q, project_type=PROJECT_TYPE)
               .values_list('project_id', flat=True).distinct())


# ---------------------------------------------------------------------------
# Try it on a site (C4)
# ---------------------------------------------------------------------------

@dataclass
class SiteFigure:
    """One formula on one site, for "Try it on a site"."""
    computed: Decimal | None = None
    working: str = ''
    error: str = ''


@dataclass
class SiteLine:
    """What the BOQ holds for the formula's item."""
    lines: int = 0
    total: Decimal | None = None
    overridden: bool = False
    override_by: str = ''
    note: str = ''


def site_sheet(boq_pk):
    """The site's BOQ lines as the engine reads them. One query."""
    return read_sheet(BOQ(pk=boq_pk))


def typed_values(post, codes, items):
    """{code: Decimal} typed under "Use other quantities", and {code: error}."""
    values, errors = {}, {}
    for code in codes:
        text = (post.get(f'q_{code}') or '').strip()
        if text == '':
            continue
        value, error = _number(text, 2)
        if error:
            errors[code] = error
        else:
            values[code] = value
    return values, errors


def figure_on(sheet, rules, target_id, typed_ids=None):
    """The rule's figure and working for `target_id` on one sheet under `rules`, as the
    next save works it out (sheet_inputs() and evaluate(), the save's own two steps).

    The formula's OWN override is not applied, so the working shown is the rule's; every
    other override and an item on 2+ lines feed later rules exactly as on a save.
    `typed_ids` {item id: Decimal}: "Use other quantities"; a typed calculated item is used
    as that item's figure, as an override would be."""
    targets = {r.target_id for r in rules.rules}
    quantities, _lines, overrides = sheet_inputs(sheet, targets)
    for item_id, value in (typed_ids or {}).items():
        quantities[item_id] = value
        if item_id in targets:
            overrides[item_id] = value
    overrides.pop(target_id, None)
    try:
        result = evaluate(quantities, rules, overrides).get(target_id)
    except FormulaError as exc:
        return SiteFigure(error=str(exc))
    if result is None:
        return SiteFigure()
    return SiteFigure(result.computed, result.explanation)


def line_on(sheet, target_id):
    """What the sheet holds for the item: none, one line (overridden or not) or several."""
    own = [s for s in sheet if s.item_master_id == target_id]
    if not own:
        return SiteLine()
    total = sum((s.boq_quantity or Decimal(0) for s in own), Decimal(0))
    if len(own) > 1:
        return SiteLine(len(own), total)
    line = own[0]
    return SiteLine(1, line.boq_quantity, line.overridden,
                    line.removed_label or line.override_label, line.override_note)


def quantity_inputs(entry, sheet, items, groups, typed):
    """The inputs "Use other quantities" offers: this formula's item rows, and each group's
    members, those on this BOQ first (answer 9: the rest behind "Show all")."""
    on_sheet = {}
    by_id = {m.pk: m.code for m in items.values()}
    for s in sheet:
        code = by_id.get(s.item_master_id)
        if code and s.boq_quantity is not None:
            on_sheet[code] = on_sheet.get(code, Decimal(0)) + s.boq_quantity

    def box(code):
        return {'code': code, 'name': short_description(items[code].description, 50)
                if code in items else code,
                'value': typed.get(code, on_sheet.get(code, '')), 'on_boq': code in on_sheet}
    singles, sets = [], []
    for d in entry['drivers']:
        if d.get('role') == DRIVER_ROLE_CHECK:
            continue
        if 'item' in d:
            singles.append(box(d['item']))
        elif d['group'] in groups:
            boxes = [box(c) for c, _d in groups[d['group']].members]
            sets.append({'name': d['group'], 'total': len(boxes),
                         'shown': [b for b in boxes if b['on_boq']],
                         'more': [b for b in boxes if not b['on_boq']]})
    return singles, sets


def input_codes(entry, groups):
    codes = []
    for d in entry['drivers']:
        if d.get('role') == DRIVER_ROLE_CHECK:
            continue
        if 'item' in d:
            codes.append(d['item'])
        elif d['group'] in groups:
            codes += [c for c, _d in groups[d['group']].members]
    return codes


# ---------------------------------------------------------------------------
# Where it's used (C8): counts only
# ---------------------------------------------------------------------------

@dataclass
class Usage:
    boqs: int = 0
    overridden: int = 0
    above: int = 0
    below: int = 0


def where_used(rules, target_id):
    """Open BOQs (DW-13's scope) with a line for the item; how many are overridden, and of
    those how many sit above or below the formula. Three queries (_load_boqs, every RESCO
    BOQ at once), never one per site; counts only, so no site's figure is shown."""
    usage = Usage()
    boqs, sheets, _ordered = fv._load_boqs()
    targets = {r.target_id for r in rules.rules}
    for boq in boqs:
        if not boq.counted or boq.status not in OPEN_STATUSES:
            continue
        sheet = sheets.get(boq.pk, [])
        own = [s for s in sheet if s.item_master_id == target_id]
        if not own:
            continue
        usage.boqs += 1
        if len(own) != 1 or not own[0].overridden:
            continue
        usage.overridden += 1
        figure = figure_on(sheet, rules, target_id)
        held = own[0].boq_quantity or Decimal(0)
        if figure.computed is None:
            continue
        if held > figure.computed:
            usage.above += 1
        elif held < figure.computed:
            usage.below += 1
    return usage


# ---------------------------------------------------------------------------
# The effect (C5): totals for everyone, site rows only where the user can open the site
# ---------------------------------------------------------------------------

@dataclass
class Effect:
    open_boqs: int = 0
    changed: int = 0
    up: int = 0
    down: int = 0
    to_zero: int = 0
    added: int = 0
    overrides_kept: int = 0
    typed: int = 0
    chain: list = field(default_factory=list)          # [(code, short description)]
    biggest: list = field(default_factory=list)        # LineChange, readable sites only
    typed_rows: list = field(default_factory=list)     # (site, code, typed, after), readable
    override_rows: list = field(default_factory=list)  # (site, code, held, after), readable
    hidden_sites: int = 0                              # changed open BOQs the user can't open
    pm_approval: int = 0
    released: int = 0
    failures: int = 0
    failure_rows: list = field(default_factory=list)   # (site, reason), readable, no figure
    hidden_failures: int = 0


def shape_effect(preview, readable, items):
    """The page's effect from formula_effect()'s preview. `readable` is a set of
    project_ids, or None for someone who can open every site. NO FIGURE FROM A SITE THE
    USER CAN'T OPEN REACHES THE RESULT: the ten biggest are chosen among readable sites
    only, and a failure shows its site and a reason but never a quantity (C5)."""
    def can(site):
        return readable is None or site in readable

    kinds = preview.lines_by_kind
    effect = Effect(
        open_boqs=preview.open_boqs, changed=preview.changed_open_boqs,
        up=kinds.get('up', 0), down=kinds.get('down', 0), to_zero=kinds.get('to 0', 0),
        added=kinds.get('added', 0), overrides_kept=len(preview.overrides_kept),
        typed=len(preview.typed),
        pm_approval=preview.later.get(fv.BUCKET_PM, 0),
        released=preview.later.get(fv.BUCKET_RELEASED, 0))
    effect.chain = [(code, short_description(items[code].description, 50)
                     if code in items else '')
                    for code in sorted({c.code for c in preview.chain})]
    seen = [c for c in preview.changes if can(c.site)]
    effect.biggest = sorted(seen, key=lambda c: (-c.size, c.site, c.code))[:10]
    effect.hidden_sites = len({c.site for c in preview.changes if not can(c.site)})
    effect.typed_rows = [(site, code, typed, after)
                         for site, _status, code, typed, after in preview.typed if can(site)]
    effect.override_rows = [(site, code, held, after) for site, _status, code, held, _now, after
                            in preview.overrides_kept if can(site)]
    failing = ([(site, why) for site, why in preview.failures]
               + [(site, 'below 0') for site, _code, _raw in preview.below_zero])
    effect.failures = len(failing)
    for site, why in failing:
        if can(site):
            reason = TOO_LARGE_AT_SITE if 'outside what a BOQ line can hold' in why \
                else CANNOT_WORK_OUT
            effect.failure_rows.append((site, reason))
        else:
            effect.hidden_failures += 1
    return effect


# ---------------------------------------------------------------------------
# History (C9)
# ---------------------------------------------------------------------------

def history(key, descriptions, group_names):
    """The key's published versions, newest first: number, formula, who, when, reason, and
    (DW-14D, L8) whether it may be gone back to: an older version that was on. One query.
    [] for a placeholder key."""
    if key == PLACEHOLDER_KEY:
        return []
    out = []
    for n, v in enumerate(BOQFormulaVersion.objects.filter(
            key=key, status=FORMULA_VERSION_PUBLISHED).defer('preview').order_by('-number')):
        active = False
        try:
            entry = fv.parse_definition(v.definition, group_names)
            active = entry['active']
            words = formula_words(entry, descriptions) if active else SWITCHED_OFF
        except fv.FormulaRefused:
            words = ''
        out.append({'number': v.number, 'words': words, 'who': who_line(v),
                    'when': v.published_at, 'reason': v.reason,
                    'can_go_back': n > 0 and active})
    return out


#: DW-14E (S2): how the history names who drafted and who published a version.
STARTING_VERSION = 'Starting version'
DRAFTED_AND_PUBLISHED = 'Drafted and published by {name}'
DRAFTED_THEN_PUBLISHED = 'Drafted by {drafter} · Published by {publisher}'
#: A starting version's reason begins with START_REASON's fixed words (start_versions()).
_START_PREFIX = fv.START_REASON.split('{')[0]


def who_line(version):
    """S2: "Drafted by X · Published by Y", one name when the same person did both, and
    "Starting version" for the v1 start_formula_versions made. Reads the stored names, so
    the line survives a deleted profile. No query."""
    if version.number == 1 and version.reason.startswith(_START_PREFIX):
        return STARTING_VERSION
    same = (version.drafted_by_id == version.published_by_id
            if version.drafted_by_id and version.published_by_id
            else version.drafted_by_name == version.published_by_name)
    if same:
        return DRAFTED_AND_PUBLISHED.format(name=version.published_by_name)
    return DRAFTED_THEN_PUBLISHED.format(drafter=version.drafted_by_name,
                                         publisher=version.published_by_name)
