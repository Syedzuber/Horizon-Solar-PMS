"""
recalculate_open_boqs — bring the calculated lines of BOQs that are not yet released up to
the current formula rules (DW-13, ruling DW-R22, Zuber 2 Dec 2026).

    python manage.py recalculate_open_boqs                                # dry run
    python manage.py recalculate_open_boqs --site JKPCH064 MB0203         # dry run, two sites
    python manage.py recalculate_open_boqs --only OPX-174,OPX-089         # dry run, two items
    python manage.py recalculate_open_boqs --include-pm-approval          # dry run, + PM approval
    python manage.py recalculate_open_boqs --apply --expect 9edcfc7120cb --as admin

WHY: a rules change reaches a BOQ only when that BOQ is next saved (B-2c). A BOQ waiting for
review cannot be saved by its designer, so it would go forward with the old figure unless a
reviewer corrected it. DW-R22 lifts the 24 Nov "no catch-up command" ruling FOR OPEN BOQs
ONLY. Released BOQs are never touched.

WHICH BOQs: RESCO BOQs whose design status is in OPEN_STATUSES (everything before the Head's
approval, Design Hold included, plus awaiting_head_arka, qc_failed and pm_rejected: Zuber
Q-C7). awaiting_pm_approval only with --include-pm-approval (Q-A: the Head has approved those
figures). Test, deleted and Cancelled sites never. --site narrows the list to named sites.

WHICH LINES: every calculated line, under every active rule, because rules chain (DW-12's
insulators follow the earthing strip). --only CODES narrows the WRITTEN lines to the named
targets (Q-C5): the engine is handed only those rules, so a named item is worked out from
the SAVED figure of any calculated item it reads that is not named. The plan warns when that
saved figure is itself out of date.

THE SAME ENGINE AND WRITE PATH AS A SAVE, NOTHING OF ITS OWN (DW-13 MODE). The plan is
read_sheet() + work_out_formulas(); the write is prepare_formula_save() (the BOQ row lock)
then apply_formulas(), both unchanged, on the REVIEWER PATH (remove_zero=False, Q-B): a line
that works out to 0 is set to 0, never deleted, and the designer's next save removes it (D1).

WHAT IS LEFT ALONE, AND LISTED:
  * an overridden line keeps its figure and note (the engine skips it);
  * an item on 2+ lines is not written (the engine skips it, Q9);
  * a WHOLE BOQ is skipped when one of the lines it would write is ordered (an ordered
    quantity or an order line, formula_line_blocked()'s test) — Q-C1. The engine itself
    protects an ordered line only when it falls to 0, and changing that is a write-path
    change, so the command declines the BOQ instead;
  * a WHOLE BOQ is skipped when the site is in a locked procurement group (Q-C2), the lock
    every BOQ write path obeys;
  * a BOQ where a rule cannot produce its figure is refused, as a save would be.

THE CHECKSUM: the first CHECKSUM_LENGTH hex digits of a SHA-256 over every line the plan
writes and every BOQ it skips. --apply plans again and refuses, writing nothing, unless the
checksum equals --expect: what is written is exactly what the person read. Each BOQ is then
written in its own transaction, under the same row lock as a save, after planning it once
more under that lock; a BOQ saved in between is skipped and listed, not written blind.

THE RECORD: each changed line gets a BOQRecalculation, source 'catch_up', actor the user
named by --as (required with --apply). One activity entry per BOQ written ("Calculated lines
brought up to date: OPX-174 107 → 400, ..."), split into continuation entries past the
column's 255 characters (Q-C4). Its code is in NON_ACTIVITY_CODES (Q-C3): it shows on the
site's overview feed and timeline but does not make a site "Active today".

NO NOTIFICATIONS (C6): nothing here sends an email, a WhatsApp or an in-app notice, and
neither apply_formulas() nor log_activity() does.
"""
import hashlib
from dataclasses import dataclass, field, replace

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from projects.boq_formulas import (
    ACTION_REMOVE, ACTION_SKIP_MULTIPLE, ACTION_SKIP_OVERRIDE, FormulaError, FormulaSave, _num, apply_formulas, prepare_formula_save, read_formula_rules,
    read_sheet, work_out_formulas,
)
from projects.models import (
    BOQ, DESIGN_ARKA_REJECTED, DESIGN_ARKA_SUBMITTED, DESIGN_ARTIFACTS_UPLOADED,
    DESIGN_AWAITING_HEAD_ARKA, DESIGN_AWAITING_HEAD_QC, DESIGN_AWAITING_PM_APPROVAL,
    DESIGN_IN_DESIGN, DESIGN_IN_QC, DESIGN_PM_REJECTED, DESIGN_QC_FAILED,
    DESIGN_SURVEY_RETURNED, FORMULA_SOURCE_CATCH_UP, ActivityLog, BOQItem, DesignAssignment,
    log_activity,
)
from projects.permissions import project_boq_is_group_locked

#: The formula rules are per project type; the catch-up is for RESCO BOQs (DW-R22).
PROJECT_TYPE = 'OPEX'

#: C1 + Q-C7 — every design status before the Head's approval of the package. A BOQ here is
#: not released, so SCM has not ordered from it, and its figures can still change at review.
OPEN_STATUSES = (
    DESIGN_IN_DESIGN, DESIGN_ARKA_SUBMITTED, DESIGN_AWAITING_HEAD_ARKA, DESIGN_ARKA_REJECTED,
    DESIGN_SURVEY_RETURNED, DESIGN_ARTIFACTS_UPLOADED, DESIGN_IN_QC, DESIGN_AWAITING_HEAD_QC,
    DESIGN_QC_FAILED, DESIGN_PM_REJECTED,
)

ACTION_CODE = 'boq_formula_catch_up'
ACTIVITY_PREFIX = 'Calculated lines brought up to date: '
ACTIVITY_CONTINUED = 'Calculated lines brought up to date (continued): '
_ACTION_MAX = ActivityLog._meta.get_field('action').max_length

CHECKSUM_LENGTH = 12


@dataclass(frozen=True)
class Write:
    """One calculated line the catch-up writes (or would)."""
    code: str
    line_id: int | None        # None: the line is added
    before: object             # Decimal, or None for an added line or a blank quantity
    after: object              # Decimal; never None on the reviewer path (nothing is removed)
    unit: str


@dataclass
class BoqPlan:
    """What the catch-up does to one BOQ. `skip` is set when the whole BOQ is left alone."""
    boq: BOQ
    site: str
    status: str
    writes: list = field(default_factory=list)        # Write
    overridden: list = field(default_factory=list)    # (code, override figure, rule's figure, unit)
    multiple: list = field(default_factory=list)      # item codes on 2+ lines
    warnings: list = field(default_factory=list)      # --only: unnamed drivers out of date
    skip: str = ''


def _blocked_line_ids(boq):
    """Ids of the lines on `boq` that formula_line_blocked() would call ordered: an ordered
    quantity or an order line. One query for the whole BOQ instead of one per line, so the
    plan costs one query per BOQ, not one per line it writes (Q-C6).

    THE SAME TWO TERMS AS boq_formulas.formula_line_blocked(); tests_recalculate_open_boqs
    pins the two equal line by line, so a third term added there fails the suite here."""
    return set(BOQItem.objects.filter(boq=boq)
               .filter(Q(ordered_quantity__isnull=False) | Q(vendor_order_lines__isnull=False))
               .values_list('pk', flat=True))


def narrow(prepared, only_ids):
    """The rules limited to the targets named by --only (Q-C5). The other calculated items
    become plain inputs to evaluate(): their saved figures are read, not recalculated. The
    module wattages and default are kept, so 'module_wp' rules work out as on a save."""
    rules = tuple(rule for rule in prepared.rules.rules if rule.target_id in only_ids)
    return FormulaSave(rules=replace(prepared.rules, rules=rules))


def plan_boq(boq, status, prepared, full=None):
    """The catch-up's plan for one BOQ: its sheet through the save's own work_out_formulas()
    on the reviewer path. Reads only. One query for the sheet, plus two (the group lock and
    the ordered lines) only when something would be written.

    `full` is the whole rule set when `prepared` is narrowed by --only; it is used for the
    warnings alone (which unnamed drivers are themselves out of date), never for a write."""
    plan = BoqPlan(boq=boq, site=boq.project.project_id, status=status)
    codes, units = prepared.rules.codes, prepared.rules.units
    sheet = read_sheet(boq)
    try:
        _results, actions = work_out_formulas(sheet, prepared, remove_zero=False)
    except FormulaError as exc:
        plan.skip = f'a rule cannot be worked out: {exc}'
        return plan

    for action in actions:
        result = action.result
        code, unit = codes.get(result.item_id, ''), units.get(result.item_id, '')
        if action.kind == ACTION_SKIP_MULTIPLE:
            plan.multiple.append(code)
        elif action.kind == ACTION_SKIP_OVERRIDE:
            # Listed only when the rule now gives another figure: an override equal to the
            # rule's figure holds nothing back.
            if action.line.boq_quantity != result.computed:
                plan.overridden.append((code, action.line.boq_quantity, result.computed, unit))
        elif action.kind == ACTION_REMOVE:
            # remove_zero=False never yields a removal; if the engine ever did, the catch-up
            # must not delete a line it was told to keep.
            raise CommandError(f'{plan.site} {code}: the engine planned a removal on the '
                               f'reviewer path. Nothing was written.')
        else:
            line = action.line
            plan.writes.append(Write(code=code, line_id=line.pk if line else None,
                                     before=line.boq_quantity if line else None,
                                     after=result.computed, unit=unit))

    if full is not None:
        plan.warnings = _unnamed_driver_warnings(sheet, prepared, full)

    if plan.writes:
        if project_boq_is_group_locked(boq.project):
            plan.skip = 'locked procurement group'
        else:
            blocked = _blocked_line_ids(boq)
            ordered = [w.code for w in plan.writes if w.line_id in blocked]
            if ordered:
                plan.skip = 'ordered line ' + ', '.join(ordered)
    return plan


def _unnamed_driver_warnings(sheet, narrowed, full):
    """--only (Q-C5): for each named rule, the calculated items it reads that are NOT named
    and are themselves out of date under the full rules. The named item is then worked out
    from a stale saved figure. Pure: the full plan is evaluate() on the sheet already read."""
    try:
        _results, actions = work_out_formulas(sheet, full, remove_zero=False)
    except FormulaError:
        return []
    stale = {a.result.item_id: a for a in actions
             if a.kind not in (ACTION_SKIP_MULTIPLE, ACTION_SKIP_OVERRIDE)}
    named = narrowed.targets
    codes = full.rules.codes
    warnings = []
    for rule in narrowed.rules.rules:
        for dep in sorted(rule.dependency_ids() & (full.targets - named)):
            action = stale.get(dep)
            if action is None:
                continue
            before = action.line.boq_quantity if action.line else None
            warnings.append(
                f'{codes.get(rule.target_id, "")} is worked out from {codes.get(dep, "")} as '
                f'saved ({_qty(before)}), which is itself out of date ({_qty(before)} -> '
                f'{_qty(action.result.computed)}). Name {codes.get(dep, "")} in --only too, '
                f'or run without --only.')
    return warnings


def _qty(value):
    return 'blank' if value is None else _num(value)


def change_words(code, before, after, unit, arrow, added):
    """'OPX-174 107 -> 400 Nos', 'OPX-203 added: 473.6 kWp'. The console passes '->' (a
    Windows console writing cp1252 has no '→'); the activity log, UTF-8, passes '→'.
    `added` is the engine's word, not a blank `before`: a stored line can be blank too."""
    if added:
        text = f'{code} added: {_qty(after)} {unit}'
    else:
        text = f'{code} {_qty(before)} {arrow} {_qty(after)} {unit}'
    return text.rstrip()


def activity_texts(summary):
    """The activity entries for one BOQ's FormulaSummary: one entry, or more when the list
    passes the column's length (Q-C4), each later one marked "(continued)". log_activity would
    otherwise cut the list with "…" and lose figures."""
    added = {id(c) for c in summary.added}
    parts = [change_words(c.code, c.before, c.after, '', '→', id(c) in added)
             for c in summary.changes]
    entries, current, empty = [], ACTIVITY_PREFIX, True
    for part in parts:
        candidate = current + ('' if empty else ', ') + part
        if not empty and len(candidate) > _ACTION_MAX:
            entries.append(current)
            current, empty = ACTIVITY_CONTINUED + part, False
        else:
            current, empty = candidate, False
    entries.append(current)
    return entries


def checksum(plans):
    """The first CHECKSUM_LENGTH hex digits of a SHA-256 over every line the plan writes and
    every BOQ it skips, in a fixed order. Equal plans give equal checksums."""
    rows = []
    for plan in plans:
        if plan.skip:
            rows.append(f'{plan.boq.pk}|{plan.site}|skip|{plan.skip}')
            continue
        for w in plan.writes:
            rows.append(f'{plan.boq.pk}|{plan.site}|{w.code}|{w.line_id or "new"}|'
                        f'{w.before}|{w.after}')
    return hashlib.sha256('\n'.join(sorted(rows)).encode('utf-8')).hexdigest()[:CHECKSUM_LENGTH]


class _NotWritten(Exception):
    """Raised inside a BOQ's transaction to roll it back; the message says why."""


# ── the scope and the write, shared with the Formulas page's catch-up (DW-14E-2) ──────
# Module functions, not Command methods, so the page runs exactly this code. The command's
# methods below call them unchanged; tests_recalculate_open_boqs pins its output.

def open_boqs(statuses, sites=(), notice=None):
    """RESCO BOQs in `statuses`, live sites only, in site-code order. Test, deleted and
    Cancelled sites are left out; a site with no design assignment has no status, so the
    join on it leaves it out as well. --site names are checked: an unknown code is an
    error, a known site outside the statuses is reported through `notice` (the command's
    stdout) and left alone."""
    live = (BOQ.objects
            .filter(project__project_type=PROJECT_TYPE, project__is_deleted=False,
                    project__is_test=False)
            .exclude(project__status='Cancelled')
            .select_related('project__design_assignment'))
    if sites:
        named = {s.strip() for s in sites if s.strip()}
        found = {b.project.project_id: b for b in live.filter(project__project_id__in=named)}
        unknown = sorted(named - set(found))
        if unknown:
            raise CommandError(f'--site: no live RESCO BOQ for {", ".join(unknown)}.')
        for code in sorted(found):
            assignment = getattr(found[code].project, 'design_assignment', None)
            status = assignment.status if assignment is not None else '(no design)'
            if status not in statuses and notice is not None:
                notice(f'{code}: design status {status}, not open - left alone.')
        live = live.filter(project__project_id__in=named)
    return list(live.filter(project__design_assignment__status__in=statuses)
                .order_by('project__project_id', 'pk'))


def apply_boq(plan, statuses, only_codes, profile, check=None):
    """Write one BOQ in its own transaction. Returns '' when written, else why not.

    `check` (DW-14E-2, K4; the command passes none) is called under the BOQ row lock,
    before anything is planned or written; it raises to stop the whole run, and the BOQ
    is rolled back. The catch-up uses it to re-check the live-rules fingerprint: a publish
    or group change needs every BOQ lock, so with this one held the check is exact.

    RACE: the BOQ row lock (prepare_formula_save) is the one every save takes, so no
    save can move a line between the re-plan below and apply_formulas(). The design
    status is not under that lock: a Head approval in the same instant can land just
    before this BOQ's write, which then reaches a BOQ at PM approval. The window is one
    BOQ's transaction wide, and the activity entry shows it on the site's feed."""
    boq = plan.boq
    try:
        with transaction.atomic():
            locked = prepare_formula_save(boq, PROJECT_TYPE)
            if not locked.active:
                raise _NotWritten('the formula rules were switched off')
            if check is not None:
                check()
            prepared = locked
            if only_codes:
                codes = locked.rules.codes
                prepared = narrow(locked, {i for i in locked.targets
                                           if codes.get(i) in only_codes})
            status = (DesignAssignment.objects.filter(project_id=boq.project_id)
                      .values_list('status', flat=True).first())
            if status not in statuses:
                raise _NotWritten(f'its design status moved to {status}')
            # Planned again under the lock: a save since the dry run changes the plan,
            # and the BOQ is then left for a fresh dry run rather than written blind.
            now = plan_boq(boq, status, prepared)
            if now.skip:
                raise _NotWritten(now.skip)
            if now.writes != plan.writes:
                raise _NotWritten('changed since the plan was made')
            summary = apply_formulas(boq, prepared, source=FORMULA_SOURCE_CATCH_UP,
                                     actor=profile, remove_zero=False)
            written = sorted((c.code, c.before, c.after) for c in summary.changes)
            planned = sorted((w.code, w.before, w.after) for w in plan.writes)
            if written != planned:
                raise _NotWritten('the engine wrote something other than the plan')
            for text in activity_texts(summary):
                log_activity(boq.project, profile, text, entity_type='BOQ',
                             entity_id=boq.pk, action_code=ACTION_CODE)
    except _NotWritten as exc:
        return str(exc)
    except ValidationError as exc:
        # apply_formulas() refuses a figure the column cannot hold; the BOQ rolled back.
        return 'a rule cannot be worked out: ' + ' '.join(exc.messages)
    return ''


class Command(BaseCommand):
    help = ('Bring the calculated lines of RESCO BOQs that are not yet released up to the '
            'current formula rules. Dry run unless --apply (with --expect and --as).')

    def add_arguments(self, parser):
        parser.add_argument('--site', nargs='+', metavar='CODE', default=[],
                            help='Only these sites (project codes).')
        parser.add_argument('--only', metavar='CODES',
                            help='Only write these calculated items, e.g. OPX-089,OPX-174.')
        parser.add_argument('--include-pm-approval', action='store_true',
                            help='Also BOQs awaiting the PM\'s approval.')
        parser.add_argument('--as', dest='as_user', metavar='USERNAME',
                            help='The user the records and activity entries are credited to. '
                                 'Required with --apply.')
        parser.add_argument('--expect', metavar='CHECKSUM',
                            help='The dry run\'s checksum. Required with --apply.')
        parser.add_argument('--apply', action='store_true',
                            help='Write. Without it, only print the plan.')

    # ── options ──────────────────────────────────────────────────────────────

    def handle(self, *args, **options):
        apply = options['apply']
        if apply and not options['as_user']:
            raise CommandError('--apply needs --as USERNAME: the user the recalculation '
                               'records and activity entries are credited to.')
        if apply and not options['expect']:
            raise CommandError('--apply needs --expect CHECKSUM: run the dry run first and '
                               'pass the checksum it prints.')
        if options['expect'] and not apply:
            raise CommandError('--expect goes only with --apply.')
        profile = self._profile(options['as_user']) if options['as_user'] else None

        statuses = OPEN_STATUSES + ((DESIGN_AWAITING_PM_APPROVAL,)
                                    if options['include_pm_approval'] else ())
        full = read_formula_rules(PROJECT_TYPE)
        if not full.active:
            self.stdout.write('No active RESCO formula rule: nothing to bring up to date.')
            return
        only_codes = self._only_codes(options['only'], full)
        prepared = full
        if only_codes:
            codes = full.rules.codes
            prepared = narrow(full, {i for i in full.targets if codes.get(i) in only_codes})

        boqs = self._boqs(statuses, options['site'])
        plans = [plan_boq(boq, boq.project.design_assignment.status, prepared,
                          full if only_codes else None) for boq in boqs]
        digest = checksum(plans)

        mode = 'APPLY' if apply else 'DRY RUN (nothing written)'
        self.stdout.write(f'recalculate_open_boqs - {mode}')
        self.stdout.write(f'Rules: {len(prepared.rules.rules)} active RESCO rule(s)'
                          + (f', limited by --only to {", ".join(sorted(only_codes))}'
                             if only_codes else '') + '.')
        self.stdout.write(f'Design statuses: {", ".join(statuses)}.')

        if not apply:
            self._report(plans, {}, digest, apply=False)
            return

        if options['expect'].strip().lower() != digest:
            raise CommandError(
                f'The plan is not the one the dry run showed: its checksum is now {digest}, '
                f'--expect was {options["expect"]}. Nothing was written. Run the dry run '
                f'again, read it, and pass its checksum.')

        outcomes = {}
        for plan in plans:
            if plan.writes and not plan.skip:
                outcomes[plan.boq.pk] = self._apply_one(plan, statuses, only_codes, profile)
        self._report(plans, outcomes, digest, apply=True)

    def _profile(self, username):
        user = User.objects.filter(username=username).select_related('profile').first()
        if user is None or not user.is_active:
            raise CommandError(f'--as {username}: no active user with that username.')
        profile = getattr(user, 'profile', None)
        if profile is None:
            raise CommandError(f'--as {username}: that user has no profile to credit.')
        return profile

    def _only_codes(self, raw, full):
        """The item codes --only names, each an active calculated item; empty without it."""
        if raw is None:
            return set()
        named = {part.strip().upper() for part in raw.split(',') if part.strip()}
        if not named:
            raise CommandError('--only needs item codes, e.g. --only OPX-089,OPX-174.')
        calculated = {full.rules.codes.get(i) for i in full.targets}
        unknown = sorted(named - calculated)
        if unknown:
            raise CommandError(f'--only: not a calculated item under an active rule: '
                               f'{", ".join(unknown)}.')
        return named

    def _boqs(self, statuses, sites):
        """open_boqs(), with its "left alone" lines written to the console."""
        return open_boqs(statuses, sites, notice=self.stdout.write)

    # ── the write ────────────────────────────────────────────────────────────

    def _apply_one(self, plan, statuses, only_codes, profile):
        """apply_boq(), with no extra check: the command behaves as before (K5)."""
        return apply_boq(plan, statuses, only_codes, profile)

    # ── the report ───────────────────────────────────────────────────────────

    def _report(self, plans, outcomes, digest, apply):
        out = self.stdout.write
        lines = {'added': 0, 'changed': 0, 'zero': 0}
        written_boqs, not_written, skipped, current, overridden = 0, [], [], 0, 0
        for plan in plans:
            overridden += len(plan.overridden)
            outcome = outcomes.get(plan.boq.pk)
            if plan.skip:
                skipped.append(plan)
            elif not plan.writes:
                current += 1
            elif apply and outcome:
                not_written.append((plan, outcome))
            else:
                written_boqs += 1
                for w in plan.writes:
                    key = ('added' if w.line_id is None
                           else 'zero' if w.after == 0 else 'changed')
                    lines[key] += 1
            if not (plan.writes or plan.overridden or plan.multiple or plan.skip
                    or plan.warnings):
                continue
            head = f'{plan.site} ({plan.status})'
            if plan.skip:
                head += f' - SKIPPED: {plan.skip}'
            elif apply and outcome:
                head += f' - NOT WRITTEN: {outcome}'
            out(head)
            for w in plan.writes:
                out(f'    {change_words(w.code, w.before, w.after, w.unit, "->", w.line_id is None)}')
            for code, quantity, rule_gives, unit in plan.overridden:
                out(f'    left at its override: {code} {_qty(quantity)} {unit} '
                    f'(the rule gives {_qty(rule_gives)})')
            for code in plan.multiple:
                out(f'    left alone: {code} is on 2 or more lines')
            for text in plan.warnings:
                out(f'    WARNING: {text}')

        verb = 'written' if apply else 'to write'
        total = sum(lines.values())
        if not total:
            out('Nothing to bring up to date.' if not apply else 'Nothing was written.')
        out(f'Summary: {len(plans)} BOQ(s) in scope; {written_boqs} {verb}, {total} line(s) '
            f'({lines["added"]} added, {lines["changed"]} changed, {lines["zero"]} set to 0); '
            f'{current} already up to date; {len(skipped)} skipped; '
            f'{len(not_written)} not written at apply; {overridden} overridden line(s) left '
            f'at their override.')
        out(f'Checksum: {digest}')
        if not apply and total:
            out(f'To write: python manage.py recalculate_open_boqs --apply --expect {digest} '
                f'--as USERNAME (with the same --site / --only / --include-pm-approval).')
