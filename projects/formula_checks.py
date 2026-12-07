"""
DW-14B — the formula checks shared by the rules-file loader and the publish service (V6),
and the guard that ends the rules file's authority once formula versions exist (V11).

ONE SET OF CHECKS, TWO CALLERS. load_formula_rules checks a whole rules file;
formula_versions.publish_version checks the live rules with one version put in. Both pass
rules-file entries (parse_rules()'s form) and get back plain sentences, so a rule the loader
refuses is refused by the publish service in the same words. The messages that were the
loader's before DW-14B are unchanged, word for word.

  rule_problems()   per item and per rule: a code missing from the catalogue, a non-RESCO
                    item, the configured-ACCB item as a target, a retired, mandatory or
                    module target, a unit that is not the catalogue's, a target that is its
                    own driver, two active rules on one item.
  graph_problems()  the rules as a whole: a loop, and a rule that raises warnings reading a
                    calculated line (it may read only lines entered by hand).
  v5_problems()     publish only (V5): no number below 0 in an edited rule, so "at least 1"
                    can never hide a negative.

Every save of a rule, driver or group member still re-checks the stored whole
(validate_formula_rules); these checks refuse first, before anything is written.

THIS MODULE IMPORTS NO MANAGEMENT COMMAND, so the loader can import it and
formula_versions can import both without a circular import.
"""
from .accb import ACCB_CONFIGURED_CODE
from .boq_formulas import FormulaError, build_rule_set

#: V7 — rules the publish service refuses outright, switch-off included: INC 2P (negative
#: weights, the 2P structure check) and the two INC rules at the site's module wattage. Their
#: wording (mixed_wattage_text, the INC 2P warnings) assumes their shape. Keys and targets
#: both, so neither a renamed key nor a moved target slips through.
LOCKED_KEYS = frozenset({'INC2P', 'R24', 'R25'})
LOCKED_TARGETS = frozenset({'OPX-203', 'OPX-204', 'OPX-205'})

#: The words both guarded commands and the loader's dry run print (V11).
GUARD_NOTICE = ('The database is in charge of the formula rules: {n} formula version(s) '
                'exist. Formulas are changed only by publishing a version.')
GUARD_REFUSAL = (GUARD_NOTICE + ' {command} would write formula rules or groups, so it is '
                 'refused. Nothing was written.')


def formula_version_count():
    """How many formula versions exist (0 = the rules file is still in charge). One query."""
    # Lazy import: models.py imports boq_formulas, which this module imports; importing
    # models at module level here is not circular today, but keeping it lazy lets models
    # import this module later without one.
    from .models import BOQFormulaVersion
    return BOQFormulaVersion.objects.count()


def named_codes(rules, groups):
    """Every catalogue code the entries and the groups name: targets, item drivers, members."""
    codes = {r['target'] for r in rules}
    for r in rules:
        codes.update(d['item'] for d in r['drivers'] if 'item' in d)
    for g in groups:
        codes.update(g['members'])
    return codes


def rule_problems(rules, groups, items):
    """Sentences for every per-item and per-rule refusal. Pure: `items` is {code:
    BOQItemMaster} for every code named_codes() returns that exists.

    The loader's checks, moved here unchanged in wording and order; DW-14B adds three (a
    module item as target, a target that is its own driver, two active rules on one item).
    A rules file never meets the last one: parse_rules refuses a target named twice first."""
    problems = []
    codes = named_codes(rules, groups)
    for code in sorted(codes - set(items)):
        problems.append(f'{code} is not in the catalogue.')
    for code in sorted(c for c in codes & set(items) if items[c].project_type != 'OPEX'):
        problems.append(f'{code} is not a RESCO item; every rule here is RESCO.')
    seen = {}
    for r in rules:
        if r['active']:
            if r['target'] in seen:
                problems.append(f"{r['key']}: {r['target']} is also the target of "
                                f"{seen[r['target']]}; an item has at most one rule.")
            seen.setdefault(r['target'], r['key'])
        item = items.get(r['target'])
        if item is None:
            continue
        if r['target'] == ACCB_CONFIGURED_CODE:
            problems.append(f"{r['key']}: {ACCB_CONFIGURED_CODE} is written only by the "
                            f"ACCB section and cannot be calculated.")
        if not item.is_active:
            problems.append(f"{r['key']}: the target {item.code} is retired.")
        if item.is_mandatory:
            problems.append(f"{r['key']}: the target {item.code} is mandatory; a "
                            f"calculated item cannot also be filled in by hand on "
                            f"every BOQ.")
        # DW-14B (V6): a module is entered in the Modules pop-up and read by the earthing
        # and INC rules; calculating one would feed those rules a figure nobody typed.
        if item.is_module:
            problems.append(f"{r['key']}: the target {item.code} is a module item; modules "
                            f"are entered by hand, never calculated.")
        if item.unit != r['unit']:
            problems.append(f"{r['key']}: {item.code} is in {item.unit} in the "
                            f"catalogue, not {r['unit']}.")
        if any(d.get('item') == r['target'] for d in r['drivers']):
            problems.append(f"{r['key']}: the target {item.code} cannot be one of its own "
                            f"drivers.")
        for d in r['drivers']:
            driver = items.get(d.get('item'))
            if driver is not None and driver.unit != d['unit']:
                problems.append(f"{r['key']}: the driver {driver.code} is in "
                                f"{driver.unit} in the catalogue, not {d['unit']}.")
    return problems


def graph_problems(specs, codes):
    """Sentences for the rules as a whole: a loop, or a rule that raises warnings reading a
    calculated line. `specs` are RuleSpecs for every active rule; `codes` {item id: code}.
    Pure. The same two tests validate_formula_rules() makes at save time."""
    try:
        build_rule_set(specs, codes, {})
    except FormulaError as exc:
        return [str(exc)]
    problems = []
    targets = {s.target_id for s in specs}
    for s in specs:
        if s.raises_warnings and s.dependency_ids() & targets:
            problems.append(
                f'{codes[s.target_id]}: a rule that raises warnings may read only lines '
                f'entered by hand, not ' + ', '.join(sorted(codes[i] for i in
                                                          s.dependency_ids() & targets)) + '.')
    return problems


def v5_problems(entry):
    """V5, publish only: every number in the rule is 0 or more and the divisor above 0, so
    the rule cannot work out below 0 and "at least 1" cannot hide a negative. INC 2P's
    negative weights are locked (LOCKED_KEYS), never edited."""
    problems = []
    key = entry['key']
    for name in ('multiplier', 'constant'):
        if entry[name] < 0:
            problems.append(f'{key}: the {name} is {entry[name]}; it must be 0 or more.')
    if entry['divisor'] <= 0:
        problems.append(f'{key}: the divisor must be above 0.')
    for d in entry['drivers']:
        if d['weight'] < 0:
            what = d.get('item') or d.get('group')
            problems.append(f'{key}: the number on {what} is {d["weight"]}; it must be 0 or '
                            f'more.')
    return problems
