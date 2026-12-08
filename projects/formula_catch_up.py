"""
DW-14E-2 — "Check open BOQs": bring open BOQs up to date from the Formulas page (K1-K5).

WHY. A formula publish or a group change reaches a BOQ only when the BOQ is next saved. A
BOQ waiting for review cannot be saved by its designer, so it would go forward with the old
figure. Until now Zuber ran recalculate_open_boqs; this puts the same step in the Design
Head's hands.

DW-13's OWN CODE, NOTHING OF ITS OWN. The list is open_boqs() (DW-13's scope: OPEN_STATUSES,
never PM approval or released, ruling DW-R22) planned by plan_boq(); the write is
apply_boq(), the command's own write: one transaction and BOQ row lock per BOQ, the
reviewer path (a line working out to 0 is set to 0, never deleted), a recalculation record
per line and one activity entry per BOQ, credited to the Head. Overridden lines, ordered
lines and locked procurement groups are left alone by those functions, as in the command.
No notification is sent (C6).

WHAT IS WRITTEN IS WHAT HE READ (K3). Each row of the list carries DW-13's checksum of its
own plan, and the page posts the ticked rows' checksums and the live-rules fingerprint it
was worked out against (Zuber, 8 Dec, answer 1: the ticked BOQs only). The server plans
again; if the fingerprint or any ticked row differs, nothing is written and the new list
is shown.

MIDWAY (K4). Before each BOQ, under its row lock, the fingerprint is checked again
(apply_boq's `check`); if formulas or groups changed, the run stops and says so.

THE TIME LIMIT (Addition A). After about TIME_LIMIT seconds the BOQ in hand is finished and
the run stops: "{n} done, {m} left. Press again to continue." A production request has a
30 s worker timeout (gunicorn's default; see SECONDARY_FINDINGS), and a killed worker would
leave the person with no report. The command has no limit. Running again is always safe:
every BOQ is planned afresh.
"""
import time
from dataclasses import dataclass, field

from . import formula_versions as fv
from .management.commands.recalculate_open_boqs import (
    OPEN_STATUSES, PROJECT_TYPE, apply_boq, change_words, checksum, open_boqs, plan_boq,
)
from .boq_formulas import read_formula_rules
from .models import DESIGN_ASSIGNMENT_STATUS_CHOICES, DesignAssignment

#: Addition A: seconds after which the run finishes the BOQ in hand and stops.
TIME_LIMIT = 15

# The words a person reads (P8, approved 8 Dec).
HEAD_ONLY = 'Only the Design Head brings open BOQs up to date.'
NOTHING_TO_DO = 'Nothing to bring up to date.'
LIST_CHANGED = ('The list changed since you opened it. Nothing was written. Here is the new '
                'list.')
TICK_ONE = 'Tick at least one BOQ.'
DONE = '{n} BOQ{s} brought up to date.'
NOT_WRITTEN = 'Not written: {site}: {why}'
STOPPED = 'Stopped after {n}: formulas changed. {m} not done. Check again.'
TIME_UP = '{n} done, {m} left. Press again to continue.'

STATUS_LABELS = dict(DESIGN_ASSIGNMENT_STATUS_CHOICES)
_MOVED = 'its design status moved to '


def _clock():
    """The clock the time limit reads; a test replaces it."""
    return time.monotonic()


class FormulasMoved(Exception):
    """Raised under a BOQ's lock when the live rules are no longer the ones planned."""


class CatchUpRefused(fv.FormulaRefused):
    """Nothing written; the sentence a person reads."""


@dataclass
class Row:
    """One open BOQ on the list."""
    plan: object               # recalculate_open_boqs.BoqPlan
    site: str
    status: str                # its label
    designer: str
    digest: str                # checksum([plan]): what the page posts back for this row
    ticked: bool = True        # K2: every row ticked, unless the person unticked it

    @property
    def skip(self):
        return self.plan.skip

    @property
    def changes(self):
        """Each line old -> new, in the command's own words (change_words)."""
        return [change_words(w.code, w.before, w.after, w.unit, '→', w.line_id is None)
                for w in self.plan.writes]

    @property
    def overrides_kept(self):
        return len(self.plan.overridden)


@dataclass
class OpenList:
    fingerprint: str
    rows: list = field(default_factory=list)       # BOQs with lines to write
    skipped: list = field(default_factory=list)    # Rows left alone, with plan.skip
    current: int = 0                               # open BOQs already up to date


def status_label(status):
    return STATUS_LABELS.get(status, status)


def plain_why(why):
    """apply_boq()'s reason in the page's words: a design status by its label."""
    if why.startswith(_MOVED):
        return _MOVED + status_label(why[len(_MOVED):])
    return why


def open_list():
    """K2: every open BOQ the catch-up would write or leave alone, from DW-13's own scope
    and plan. Reads only. The fingerprint is read FIRST, so a change after it is caught at
    apply. Queries: the fingerprint (4), the rules (4), the BOQs (1), the designers (1),
    then DW-13's one per BOQ plus two per BOQ with lines to write."""
    fingerprint = fv.live_fingerprint()
    out = OpenList(fingerprint)
    rules = read_formula_rules(PROJECT_TYPE)
    if not rules.active:
        return out
    boqs = open_boqs(OPEN_STATUSES)
    plans = [plan_boq(b, b.project.design_assignment.status, rules) for b in boqs]
    wanted = [p for p in plans if p.writes or p.skip]
    designers = {}
    for project_id, first, last, username in (DesignAssignment.objects.filter(
            project_id__in=[p.boq.project_id for p in wanted]).values_list(
            'project_id', 'assigned_to__user__first_name', 'assigned_to__user__last_name',
            'assigned_to__user__username')):
        designers[project_id] = (f'{first or ""} {last or ""}'.strip() or username or '')
    for plan in plans:
        if not (plan.writes or plan.skip):
            out.current += 1
            continue
        row = Row(plan, plan.site, status_label(plan.status),
                  designers.get(plan.boq.project_id, ''), checksum([plan]))
        (out.skipped if plan.skip else out.rows).append(row)
    return out


@dataclass
class Result:
    """What one press did. Kept in the session for the page after the redirect."""
    done: list = field(default_factory=list)          # sites written
    not_written: list = field(default_factory=list)   # (site, why)
    left: list = field(default_factory=list)          # ticked sites not reached
    stopped: bool = False                             # formulas changed midway (K4)
    timed_out: bool = False                           # Addition A

    def as_dict(self):
        return {'done': self.done, 'not_written': [list(x) for x in self.not_written],
                'left': self.left, 'stopped': self.stopped, 'timed_out': self.timed_out}


def bring_up_to_date(user, *, ticked, fingerprint):
    """K3/K4: write the ticked BOQs. `ticked` is {site: the row's digest as shown}.
    Raises CatchUpRefused with nothing written, or returns a Result (which may say some
    were not written, the run stopped, or time ran out)."""
    # DW-R24: only the Design Head (the flag, an active account and profile). The deputy,
    # an Admin and a superuser without the flag are refused: this writes BOQ lines on
    # sites across the portfolio in his name, and the ruling names one person.
    if not fv.is_publisher(user):
        raise CatchUpRefused(HEAD_ONLY)
    # M1: nothing new until the editor is live.
    if not fv.versions_exist():
        raise CatchUpRefused(fv.NOT_LIVE)
    if not ticked:
        raise CatchUpRefused(TICK_ONE)
    now = open_list()
    by_site = {r.site: r for r in now.rows}
    if now.fingerprint != fingerprint or any(
            site not in by_site or by_site[site].digest != digest
            for site, digest in ticked.items()):
        raise CatchUpRefused(LIST_CHANGED)

    def still_current():
        # Under the BOQ's lock (apply_boq's `check`): a publish or a group change needs
        # every BOQ lock, so this read cannot be overtaken by one.
        if fv.live_fingerprint() != fingerprint:
            raise FormulasMoved()

    profile = user.profile
    result = Result()
    sites = sorted(ticked)
    started = _clock()
    for n, site in enumerate(sites):
        if n and _clock() - started >= TIME_LIMIT:
            result.timed_out = True
            result.left = sites[n:]
            break
        try:
            why = apply_boq(by_site[site].plan, OPEN_STATUSES, set(), profile,
                            check=still_current)
        except FormulasMoved:
            result.stopped = True
            result.left = sites[n:]
            break
        if why:
            result.not_written.append((site, plain_why(why)))
        else:
            result.done.append(site)
    return result


def result_lines(result):
    """The sentences for a Result, in order."""
    lines = []
    n = len(result['done'])
    if n:
        lines.append(DONE.format(n=n, s='' if n == 1 else 's'))
    for site, why in result['not_written']:
        lines.append(NOT_WRITTEN.format(site=site, why=why))
    if result['stopped']:
        lines.append(STOPPED.format(n=n, m=len(result['left'])))
    elif result['timed_out']:
        lines.append(TIME_UP.format(n=n, m=len(result['left'])))
    return lines
