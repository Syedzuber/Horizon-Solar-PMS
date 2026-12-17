"""
O&M Residential maintenance plan — OM-R-B6a (docs/om-residential-rulings.md RR-1, RR-4,
RR-8; the B6a prompt's rulings B6a-P1 to B6a-P11 as amended by the pre-flight answers of
6 Dec 2026, Q1 to Q12).

WHAT IS PLANNED. Visit types ("Panel cleaning", "Preventive inspection"), the one visit
checklist, and for each AMC site its schedule lines — a visit type every N months from a
first due date — and the dated visit slots those lines generate for the AMC period. Each
slot keeps its original due date and a current one that O&M may move with a reason, so
slippage stays visible. Doing the visit (assignment, answers, photos, tickets) is
OM-R-B6b; nothing here can be done yet, so a past-due slot simply shows as overdue.

ONLY AMC SITES (B6a-P1, RR-1): a line is saved only while the site has an ACTIVE
ResidentialHandover with a paid or complimentary AMC (active_amc). B1's handover writers
are not touched: when the AMC changes, is withdrawn or set to none, the site page shows
"Plan out of date with the AMC — review" (computed on read, rebuild_plan) and nothing
changes until an O&M manager presses "Rebuild from AMC".

DATES (answer Q3): slot k of a line falls on first_due + (k - 1) x interval months, each
computed from the first due date and clamped to the month's last day (31 Jan monthly ->
28/29 Feb, 31 Mar, 30 Apr), up to and including the AMC end. visit_dates() is the one
pure function that does it.

CHANGES (B6a-P7, answers Q4, Q5, Q7). Changing a line's interval or first due cancels
its Planned slots due today or later ('schedule_changed'), raises the line's
rule_version and generates the new rule's dates FROM TODAY only; past-due Planned slots
stay. A new line creates every date from its first due, past ones too, but only after
the person ticks "create N visits before today as overdue". Ending a line cancels its
slots due today or later ('schedule_ended'); its past-due ones stay Planned (Q10).
"Rebuild from AMC" cancels Planned slots due today or later that fall outside the AMC
('amc_changed') and creates the rule's missing dates inside it, from today; it refills a
date only when its earlier slot was cancelled as 'amc_changed' (Q5).

THE ONLY WRITERS of OMVisitType, OMVisitTypeEvent, OMChecklistPoint, OMChecklistEvent,
ResidentialScheduleLine, ResidentialVisitSlot and ResidentialScheduleEvent (after the
0170 seed): the functions under "Writers" below, and — for a slot's Site Engineer and
its visit (OM-R-B6b) — om_visits' assign / unassign / start / submit writers. Each locks
what it changes (the project row for a site's plan, the type row, or every checklist
point), asks its permission helper again under the lock and writes its event row in the
same transaction. No ActivityLog lines (answer Q9): the event tables are the history.

OM-R-B6b (pre-flight answers of 6 Dec 2026). Slots may now be Assigned (an SE, not
started), In progress (visit started) or Done. A plan change — rule change, end, rebuild —
cancels Assigned slots as it cancels Planned ones (the SE is cleared and a slot event
names who lost it), never touches In progress or Done ones (answer 10). A person may move
or cancel a Planned or Assigned slot, never an In progress one. Overdue counts Planned,
Assigned and In progress. T0 (B6b-P10): adding or changing a schedule line, and "Rebuild
from AMC", need an O&M site — Completed since CX-B3 (P1, Project.OM_SITE_STATUSES; it was
Active); ending a line, moving, cancelling and assigning do not, and the site page and
card show a banner when the site is not Completed and visits are still planned. Planned
visits leaves Cancelled sites out; their open slots stay as they are (CX-A answer 7).

AUTHORITY (B6a-P2, RR-4): permissions.user_can_manage_om_schedules /
user_can_manage_om_checklist (the O&M head and role Admin) and user_can_view_om_schedule
(those plus the CEO and the site's PM and coordinators, read only). None of them is asked
by _project_visibility(): the plan widens nobody's view of a site and opens no work gate.

A separate module from views.py, as om_tickets.py is. It imports views (for
_active_project); om_residential imports it for the card's maintenance line; views never
imports it.
"""

import calendar
from datetime import date, timedelta

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Min, Prefetch, Q
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .decorators import login_required
from .forms import (
    OMChecklistPointForm, OMChecklistRetireForm, OMVisitTypeForm, ResidentialScheduleLineEditForm,
    ResidentialScheduleLineEndForm, ResidentialScheduleLineForm, ResidentialVisitSlotCancelForm,
    ResidentialVisitSlotMoveForm,
)
from .models import (
    OMChecklistEvent, OMChecklistPoint, OMVisitType, OMVisitTypeEvent, Project,
    ResidentialHandover, ResidentialScheduleEvent, ResidentialScheduleLine, ResidentialVisitSlot,
    UserProfile,
)
from .permissions import (
    PROJECT_STATUS_CANCELLED, om_ticket_assignees_q, user_can_manage_om_checklist,
    user_can_manage_om_schedules,
    user_can_view_om_schedule, user_can_view_project,
)
from .site_pm import refuse_site_view_404
from .views import _active_project

S = ResidentialVisitSlot
EV = ResidentialScheduleEvent

#: B6a-P1: the AMC types that carry a maintenance plan.
PLAN_AMC_TYPES = (ResidentialHandover.AMC_PAID, ResidentialHandover.AMC_COMPLIMENTARY)
#: B6a-P10: upcoming slots drawn per line before the rest are folded away.
UPCOMING_SHOWN = 12
#: The site page's recent plan changes.
SITE_EVENTS_SHOWN = 20
#: The checklist page's recent changes.
CHECKLIST_EVENTS_SHOWN = 30

NO_AMC = 'No AMC — no maintenance schedule.'
NOT_ALLOWED = 'Only the O&M head or the Admin can change the maintenance plan.'
CHECKLIST_NOT_ALLOWED = 'Only the O&M head or the Admin can change the checklist.'

#: B6a-P10: the Planned visits page's tabs, in order.
VISIT_TABS = (
    ('overdue',    'Overdue'),
    ('this_month', 'Due this month'),
    ('next_month', 'Next month'),
    ('upcoming',   'All upcoming'),
)


class PlanRefused(Exception):
    """A plan writer refused: the message is shown to the person as it is."""


class OverdueConfirmNeeded(PlanRefused):
    """save_line() would create `count` visits dated before today, and the person has not
    ticked to accept them as overdue (answer Q4)."""

    def __init__(self, count):
        self.count = count
        super().__init__(f'{count} visit{"s" if count != 1 else ""} before today will be '
                         f'created as overdue. Tick the box below to create '
                         f'{"them" if count != 1 else "it"}.')


# ---------------------------------------------------------------------------
# Dates — pure, no database
# ---------------------------------------------------------------------------

def add_months(day, months):
    """`day` moved by whole `months`, clamped to the target month's last day (31 Jan + 1
    month = 28 or 29 Feb). The standard library's calendar only: no new dependency."""
    index = day.year * 12 + day.month - 1 + months
    year, month0 = divmod(index, 12)
    month = month0 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def visit_dates(first_due, interval_months, last_day):
    """[(sequence, date)] for a rule (B6a-P6, answer Q3): sequence k (from 1) falls on
    first_due + (k - 1) x interval_months, each COMPUTED FROM first_due — never from the
    previous date, so a month-end clamp does not drift the rhythm — up to and including
    `last_day`. Empty when first_due is after last_day."""
    if interval_months < 1:
        raise ValueError('interval_months must be at least 1')
    dates = []
    k = 0
    while True:
        day = add_months(first_due, k * interval_months)
        if day > last_day:
            return dates
        dates.append((k + 1, day))
        k += 1


def rebuild_plan(amc, lines, slots, today):
    """What "Rebuild from AMC" would do on one site, as (cancel, create) — the banner's
    whole test (B6a-P7, answer Q7) and the rebuild writer's work list. Pure.

    `amc` is the active paid/complimentary handover or None; `lines` every schedule line
    of the site; `slots` every slot of those lines.

    cancel — Planned or Assigned slots due today or later outside the AMC period (all of
             them when there is no active AMC): causes (a) and (b). In progress and Done
             slots are never cancelled (B6b answer 10), so they never hold the banner up.
    create — (line, sequence, date) for each ACTIVE line's current rule dates from today
             inside the AMC period that have no slot, or whose slot was cancelled as
             'amc_changed' (answer Q5) — after this rebuild's own cancellations: cause (c).
    """
    def outside(slot):
        return amc is None or slot.current_due < amc.amc_start or slot.current_due > amc.amc_end

    cancel = [s for s in slots
              if s.status in S.MOVABLE_STATUSES and s.current_due >= today and outside(s)]
    if amc is None:
        return cancel, []
    cancelled_now = {s.pk for s in cancel}
    # A rule date is taken while any slot of it is live (not cancelled, and not about to
    # be), or was cancelled for any reason other than the AMC (a person cancelled it, or
    # it belongs to a schedule change) — those are never refilled (answer Q5).
    taken = set()
    for s in slots:
        live = s.status != S.CANCELLED and s.pk not in cancelled_now
        if live or (s.status == S.CANCELLED and s.cancel_kind != S.CANCEL_AMC_CHANGED):
            taken.add((s.line_id, s.rule_version, s.sequence))
    create = []
    for line in lines:
        if line.ended_at is not None:
            continue
        for sequence, day in visit_dates(line.first_due, line.interval_months, amc.amc_end):
            if day < today or day < amc.amc_start:
                continue
            if (line.pk, line.rule_version, sequence) not in taken:
                create.append((line, sequence, day))
    return cancel, create


def plan_out_of_date_causes(amc, cancel, create):
    """The banner's lines (answer Q7) from rebuild_plan()'s answer; empty = in date."""
    causes = []
    n = len(cancel)
    if cancel and amc is None:
        causes.append(f'The site has no active paid or complimentary AMC, but {n} planned '
                      f'visit{"s are" if n != 1 else " is"} still due.')
    elif cancel:
        causes.append(f'{n} planned visit{"s fall" if n != 1 else " falls"} outside the AMC '
                      f'period ({amc.amc_start:%d %b %Y} to {amc.amc_end:%d %b %Y}).')
    if create:
        m = len(create)
        causes.append(f'{m} visit{"s" if m != 1 else ""} inside the AMC period '
                      f'{"are" if m != 1 else "is"} not planned yet.')
    return causes


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def active_amc(project):
    """The site's active ResidentialHandover with a paid or complimentary AMC, or None
    (B6a-P1). One query. "Active" is withdrawn_at NULL, as everywhere in O&M."""
    return (ResidentialHandover.objects
            .filter(project=project, withdrawn_at__isnull=True, amc_type__in=PLAN_AMC_TYPES)
            .first())


def visit_assignees():
    """The Site Engineers a visit slot may be given (B6b-P1): everyone
    permissions.om_ticket_holder_ok() admits — the same rule as a ticket's holder — named
    for the assign forms. One query; the assign writer asks om_ticket_holder_ok() again
    under its lock."""
    return list(UserProfile.objects.filter(om_ticket_assignees_q()).select_related('user')
                .order_by('user__first_name', 'user__last_name', 'pk'))


def checklist_confirmation():
    """The checklist's single 'confirmed' event with its actor, or None while the list is
    still a draft (B6a-P4, answer Q6). One query."""
    return (OMChecklistEvent.objects.filter(kind=OMChecklistEvent.CONFIRMED)
            .select_related('actor__user').first())


def schedule_card_context(project, user, active, *, is_staff=None, today=None):
    """The Handover & AMC card's maintenance line (B6a-P10, answer Q1), given the card's
    already-loaded active handover `active` and its user_is_om_ticket_staff answer
    `is_staff` (passed on, so no second coordinator lookup).

    No AMC (no active record, or AMC none): "No AMC — no maintenance schedule" for every
    viewer of the card — the card already shows the AMC type to all of them — and no
    query. An AMC site: for readers of the plan (user_can_view_om_schedule) ONE aggregate
    query — active lines, the next Planned visit from today, and the overdue count —
    whatever the number of slots; nothing for anyone else.
    """
    if active is None or active.amc_type not in PLAN_AMC_TYPES:
        return {'schedule_no_amc': True, 'schedule_line': None}
    # B6a-P2: the managers, the CEO and the site's PM / coordinators read the plan.
    if not user_can_view_om_schedule(user, project, is_staff=is_staff):
        return {'schedule_no_amc': False, 'schedule_line': None}
    today = today or timezone.localdate()
    # One query over lines LEFT JOIN slots: lines counted once each (distinct), overdue
    # and next taken from every line, ended ones too — an ended line's past-due slots
    # stay overdue (answer Q10). OM-R-B6b (answer 10): overdue and next count Planned,
    # Assigned and In progress; `assigned` is the slots an SE holds now, any date;
    # `future_open` (Planned / Assigned from today) feeds the not-Completed banner
    # (B6b-P10; CX-B3 P1).
    line = ResidentialScheduleLine.objects.filter(project=project).aggregate(
        lines=Count('pk', filter=Q(ended_at__isnull=True), distinct=True),
        next_due=Min('slots__current_due',
                     filter=Q(slots__status__in=S.OPEN_STATUSES, slots__current_due__gte=today)),
        overdue=Count('slots', filter=Q(slots__status__in=S.OPEN_STATUSES,
                                        slots__current_due__lt=today)),
        assigned=Count('slots', filter=Q(slots__status__in=S.HELD_STATUSES)),
        future_open=Count('slots', filter=Q(slots__status__in=S.MOVABLE_STATUSES,
                                            slots__current_due__gte=today)))
    line['site_not_active'] = project.status not in Project.OM_SITE_STATUSES
    return {'schedule_no_amc': False, 'schedule_line': line}


# ---------------------------------------------------------------------------
# Writers — the only writers of the plan tables
# ---------------------------------------------------------------------------

def _lock_site(project, user):
    """Lock the project row — the handover writers lock the same row, so the AMC read
    after this cannot change until commit — and ask the manager helper under it."""
    locked = Project.objects.select_for_update().get(pk=project.pk)
    # B6a-P2: the O&M head and role Admin manage every site's plan.
    if not user_can_manage_om_schedules(user):
        raise PlanRefused(NOT_ALLOWED)
    if locked.is_deleted or locked.project_type != 'Residential':
        raise PlanRefused('This site has no maintenance plan.')
    return locked


def _require_om_site(locked, what):
    """T0 (B6b-P10): refuse a writer that plans new visits on a site that is not an O&M
    site — Completed, Project.OM_SITE_STATUSES (CX-B3 P1; it was Active). Read on the
    locked project row, so a status change cannot slip in before commit; the status
    writer itself is not touched (no hook)."""
    if locked.status not in Project.OM_SITE_STATUSES:
        raise PlanRefused(f'Site is {locked.get_status_display()} — {what}')


#: T0 (B6b-P10): the refusals of save_line and rebuild_from_amc on a site not Completed.
NOT_ACTIVE_LINE = 'schedules can only be added on Completed sites.'
NOT_ACTIVE_REBUILD = 'the plan can only be rebuilt on a Completed site.'


def _create_slots(line, dates, now):
    S.objects.bulk_create(
        S(line=line, rule_version=line.rule_version, sequence=sequence, original_due=day,
          current_due=day, status=S.PLANNED, created_at=now)
        for sequence, day in dates)
    return len(dates)


def _cancel_slots(queryset, kind, profile, now):
    """Cancel the Planned and Assigned slots of `queryset` as `kind` and return how many
    (B6b answer 10). An Assigned slot loses its SE (answer 9) and gets its own
    'slot_cancelled' event naming who held it, so the SE's loss is on the record; In
    progress and Done slots are never in the set.

    Race: none — every caller holds the project row lock, which every plan and visit
    writer takes first, so no other writer changes these slots before commit; the status
    filter keeps a slot that moved meanwhile from being written twice."""
    movable = queryset.filter(status__in=S.MOVABLE_STATUSES)
    held = list(movable.filter(status=S.ASSIGNED).values('pk', 'line_id', 'assigned_to_id',
                                                         'current_due'))
    cancelled = movable.update(status=S.CANCELLED, cancel_kind=kind, cancelled_by=profile,
                               cancelled_at=now, assigned_to=None)
    reason = dict(S.CANCEL_KIND_CHOICES)[kind]
    EV.objects.bulk_create(
        EV(line_id=row['line_id'], slot_id=row['pk'], kind=EV.SLOT_CANCELLED,
           old_date=row['current_due'], previous_assignee_id=row['assigned_to_id'],
           reason=f'{reason} — the visit was assigned', actor=profile, at=now)
        for row in held)
    return cancelled


def _cancel_from_today(line, kind, profile, now, today):
    """Cancel `line`'s Planned and Assigned slots due today or later as `kind`; returns
    how many (see _cancel_slots)."""
    return _cancel_slots(S.objects.filter(line=line, current_due__gte=today), kind, profile,
                         now)


def _check_first_due(amc, interval, first_due):
    """The first due date the line will use (B6a-P5): AMC start + interval when left
    blank, and inside the AMC period either way."""
    if first_due is None:
        first_due = add_months(amc.amc_start, interval)
        if first_due > amc.amc_end:
            raise PlanRefused(
                f'Every {interval} month{"s" if interval != 1 else ""} from the AMC start '
                f'({amc.amc_start:%d %b %Y}) lands after the AMC ends ({amc.amc_end:%d %b %Y}),'
                f' so no visit would fall inside the AMC period. Choose an earlier first '
                f'visit date or a shorter interval.')
    if not (amc.amc_start <= first_due <= amc.amc_end):
        raise PlanRefused(f'The first visit must fall inside the AMC period, '
                          f'{amc.amc_start:%d %b %Y} to {amc.amc_end:%d %b %Y}.')
    return first_due


def save_line(project, user, *, interval_months, first_due=None, visit_type_pk=None,
              line_pk=None, accept_overdue=False, today=None):
    """Add a schedule line (`visit_type_pk`) or change one's rule (`line_pk`) and generate
    its slots, in one transaction (B6a-P5, B6a-P6, B6a-P7, answers Q4, Q5).

    Returns (line, created, cancelled). A changed line whose interval and first due are
    both as they were changes nothing and returns (line, 0, 0).

    Refused (PlanRefused): not an O&M manager; the site not Active (T0, B6b-P10); no active
    paid/complimentary AMC (B6a-P1, Q8); interval outside 1-24; first due outside the AMC
    period; an inactive or unknown visit type, or one this site already has an active line
    for; an ended line. A NEW line whose dates start before today raises
    OverdueConfirmNeeded until the person ticks to accept them as overdue (Q4).

    A rule change cancels the line's Planned and Assigned slots from today; In progress
    ones stay on the old rule and may still be submitted (B6b answer 10).
    """
    today = today or timezone.localdate()
    if not (ResidentialScheduleLine.INTERVAL_MIN <= interval_months
            <= ResidentialScheduleLine.INTERVAL_MAX):
        raise PlanRefused('The interval must be a whole number of months from 1 to 24.')
    with transaction.atomic():
        locked = _lock_site(project, user)
        _require_om_site(locked, NOT_ACTIVE_LINE)
        amc = active_amc(locked)
        if amc is None:
            raise PlanRefused(NO_AMC)
        first_due = _check_first_due(amc, interval_months, first_due)
        profile = user.profile
        now = timezone.now()
        if line_pk is None:
            # The type row is locked too, so set_visit_type_active() cannot switch it off
            # between this check and the new slots (it locks the same row).
            visit_type = OMVisitType.objects.select_for_update().filter(pk=visit_type_pk).first()
            if visit_type is None or not visit_type.is_active:
                raise PlanRefused('Choose an active visit type.')
            if ResidentialScheduleLine.objects.filter(project=locked, visit_type=visit_type,
                                                      ended_at__isnull=True).exists():
                raise PlanRefused(f'This site already has a {visit_type.name} schedule. '
                                  f'Change that one instead.')
            dates = visit_dates(first_due, interval_months, amc.amc_end)
            overdue = sum(1 for _, day in dates if day < today)
            if overdue and not accept_overdue:
                raise OverdueConfirmNeeded(overdue)
            line = ResidentialScheduleLine.objects.create(
                project=locked, visit_type=visit_type, interval_months=interval_months,
                first_due=first_due, rule_version=1, created_by=profile, created_at=now)
            created = _create_slots(line, dates, now)
            EV.objects.create(line=line, kind=EV.LINE_ADDED, new_interval=interval_months,
                              new_first_due=first_due, slots_created=created, actor=profile,
                              at=now)
            return line, created, 0

        line = (ResidentialScheduleLine.objects.select_for_update()
                .filter(pk=line_pk, project=locked).first())
        if line is None:
            raise PlanRefused('That schedule is not on this site.')
        if line.ended_at is not None:
            raise PlanRefused('This schedule has ended and cannot be changed.')
        if (line.interval_months, line.first_due) == (interval_months, first_due):
            return line, 0, 0
        # A switched-off type keeps no visit due from today (B6a-P3), so its line's rule
        # cannot make new ones; the row lock pairs with set_visit_type_active().
        if not OMVisitType.objects.select_for_update().get(pk=line.visit_type_id).is_active:
            raise PlanRefused('This visit type is switched off. Switch it on first, or end '
                              'the schedule.')
        old_interval, old_first_due = line.interval_months, line.first_due
        cancelled = _cancel_from_today(line, S.CANCEL_SCHEDULE_CHANGED, profile, now, today)
        # Race: none — the line row is locked above (and the project row before it), so
        # rule_version is read and raised by one writer at a time.
        ResidentialScheduleLine.objects.filter(pk=line.pk).update(
            interval_months=interval_months, first_due=first_due,
            rule_version=F('rule_version') + 1, updated_by=profile, updated_at=now)
        line.refresh_from_db()
        # Q4: the new rule's dates from today only; past-due slots of the old rule stay.
        dates = [(sequence, day) for sequence, day
                 in visit_dates(first_due, interval_months, amc.amc_end) if day >= today]
        created = _create_slots(line, dates, now)
        EV.objects.create(line=line, kind=EV.LINE_CHANGED, old_interval=old_interval,
                          new_interval=interval_months, old_first_due=old_first_due,
                          new_first_due=first_due, slots_created=created,
                          slots_cancelled=cancelled, actor=profile, at=now)
        return line, created, cancelled


def end_line(project, user, line_pk, note, today=None):
    """End a schedule line with a note (B6a-P5, B6a-P7): its Planned and Assigned slots due
    today or later are cancelled ('schedule_ended'); past-due ones stay overdue (answer
    Q10) and In progress ones stay (B6b answer 10). Allowed with or without an active AMC
    (Q8) and on a site that is not Active (B6b-P10). Returns the number cancelled."""
    today = today or timezone.localdate()
    note = (note or '').strip()
    if not note:
        raise PlanRefused('Say why the schedule is being ended.')
    with transaction.atomic():
        locked = _lock_site(project, user)
        line = (ResidentialScheduleLine.objects.select_for_update()
                .filter(pk=line_pk, project=locked).first())
        if line is None:
            raise PlanRefused('That schedule is not on this site.')
        if line.ended_at is not None:
            raise PlanRefused('This schedule has already ended.')
        profile = user.profile
        now = timezone.now()
        cancelled = _cancel_from_today(line, S.CANCEL_SCHEDULE_ENDED, profile, now, today)
        # Race: none — the line row is locked above; ended_at NULL in the filter keeps a
        # second end from overwriting the first.
        ResidentialScheduleLine.objects.filter(pk=line.pk, ended_at__isnull=True).update(
            ended_at=now, ended_by=profile, end_note=note)
        EV.objects.create(line=line, kind=EV.LINE_ENDED, slots_cancelled=cancelled,
                          reason=note, actor=profile, at=now)
        return cancelled


def rebuild_from_amc(project, user, today=None):
    """"Rebuild from AMC" (B6a-P7, answers Q5, Q7): cancel the Planned and Assigned slots
    due today or later that fall outside the active AMC (all of them when there is none)
    as 'amc_changed', and create each active line's missing rule dates inside it from
    today. The only path by which an AMC change reaches the plan; B1's writers never call
    it. Refused on a site that is not Completed (T0, answer 8; CX-B3 P1). Returns (created, cancelled);
    (0, 0) when the plan was already in date."""
    today = today or timezone.localdate()
    with transaction.atomic():
        locked = _lock_site(project, user)
        _require_om_site(locked, NOT_ACTIVE_REBUILD)
        amc = active_amc(locked)
        lines = list(ResidentialScheduleLine.objects.select_for_update().filter(project=locked))
        slots = list(S.objects.filter(line__project=locked))
        cancel, create = rebuild_plan(amc, lines, slots, today)
        if not cancel and not create:
            return 0, 0
        profile = user.profile
        now = timezone.now()
        # Assigned slots lose their SE and get a slot event naming them (_cancel_slots).
        cancelled = _cancel_slots(S.objects.filter(pk__in=[s.pk for s in cancel]),
                                  S.CANCEL_AMC_CHANGED, profile, now)
        S.objects.bulk_create(
            S(line=line, rule_version=line.rule_version, sequence=sequence, original_due=day,
              current_due=day, status=S.PLANNED, created_at=now)
            for line, sequence, day in create)
        by_line = {}
        for slot in cancel:
            by_line.setdefault(slot.line_id, [0, 0])[1] += 1
        for line, _, _ in create:
            by_line.setdefault(line.pk, [0, 0])[0] += 1
        EV.objects.bulk_create(
            EV(line_id=line_id, kind=EV.REBUILT, slots_created=made, slots_cancelled=gone,
               actor=profile, at=now)
            for line_id, (made, gone) in sorted(by_line.items()))
        return len(create), cancelled


def _locked_slot(locked, slot_pk):
    slot = (S.objects.select_for_update().select_related('line')
            .filter(pk=slot_pk, line__project=locked).first())
    if slot is None:
        raise PlanRefused('That visit is not on this site.')
    # B6b-P1: a started (In progress) or Done visit is never moved or cancelled.
    if slot.status not in S.MOVABLE_STATUSES:
        raise PlanRefused('Only a planned or assigned visit can be moved or cancelled.')
    return slot


def move_slot(project, user, slot_pk, new_date, reason, today=None):
    """Move one Planned or Assigned slot's current due date, with a reason (B6a-P8, answer
    Q8, B6b-P1); an Assigned slot keeps its SE. The original due never changes, and no
    other slot moves. The new date is today or later and, while the site has an active
    AMC, on or before its end."""
    today = today or timezone.localdate()
    reason = (reason or '').strip()
    if not reason:
        raise PlanRefused('Say why the visit is being moved.')
    if new_date is None:
        raise PlanRefused('Choose the new date.')
    with transaction.atomic():
        locked = _lock_site(project, user)
        slot = _locked_slot(locked, slot_pk)
        if new_date < today:
            raise PlanRefused('A visit cannot be moved to a date before today.')
        amc = active_amc(locked)
        if amc is not None and new_date > amc.amc_end:
            raise PlanRefused(f'A visit cannot be moved past the AMC end '
                              f'({amc.amc_end:%d %b %Y}).')
        if new_date == slot.current_due:
            raise PlanRefused('The visit is already due on that date.')
        profile = user.profile
        now = timezone.now()
        old = slot.current_due
        # Race: none — the slot row is locked above; the status filter keeps a slot
        # cancelled or started meanwhile from being moved.
        S.objects.filter(pk=slot.pk, status__in=S.MOVABLE_STATUSES).update(current_due=new_date)
        EV.objects.create(line=slot.line, slot=slot, kind=EV.SLOT_MOVED, old_date=old,
                          new_date=new_date, reason=reason, actor=profile, at=now)
        return slot


def cancel_slot(project, user, slot_pk, note):
    """Cancel one Planned or Assigned slot with a reason (B6a-P8, B6b-P1): kind 'user',
    which a rebuild never refills (answer Q5). An Assigned slot loses its SE (answer 9);
    the event names who held it. Allowed with or without an active AMC (Q8)."""
    note = (note or '').strip()
    if not note:
        raise PlanRefused('Say why the visit is being cancelled.')
    with transaction.atomic():
        locked = _lock_site(project, user)
        slot = _locked_slot(locked, slot_pk)
        profile = user.profile
        now = timezone.now()
        # Race: none — the slot row is locked above; the status filter keeps it from
        # being cancelled twice or after a start.
        S.objects.filter(pk=slot.pk, status__in=S.MOVABLE_STATUSES).update(
            status=S.CANCELLED, cancel_kind=S.CANCEL_USER, cancel_note=note,
            cancelled_by=profile, cancelled_at=now, assigned_to=None)
        EV.objects.create(line=slot.line, slot=slot, kind=EV.SLOT_CANCELLED,
                          old_date=slot.current_due, reason=note,
                          previous_assignee_id=slot.assigned_to_id, actor=profile, at=now)
        return slot


# -- checklist ---------------------------------------------------------------

def _lock_checklist(user):
    """Lock every checklist point (a small, company-wide list), so checklist writers run
    one at a time, and ask the helper under the lock. Returns the points in order."""
    points = list(OMChecklistPoint.objects.select_for_update().order_by('order', 'pk'))
    # B6a-P4: the O&M head and role Admin manage the checklist.
    if not user_can_manage_om_checklist(user):
        raise PlanRefused(CHECKLIST_NOT_ALLOWED)
    return points


def _point(points, point_pk):
    point = next((p for p in points if p.pk == point_pk), None)
    if point is None:
        raise PlanRefused('That checklist point does not exist.')
    return point


def add_point(user, text, help_text=''):
    """Add a point at the end of the list (B6a-P4). Allowed draft or confirmed; logged."""
    text, help_text = (text or '').strip(), (help_text or '').strip()
    if not text:
        raise PlanRefused('Write the checklist point.')
    with transaction.atomic():
        points = _lock_checklist(user)
        profile = user.profile
        now = timezone.now()
        point = OMChecklistPoint.objects.create(
            text=text, help_text=help_text,
            order=max((p.order for p in points), default=0) + 1,
            created_by=profile, created_at=now)
        OMChecklistEvent.objects.create(kind=OMChecklistEvent.ADDED, point=point,
                                        actor=profile, at=now)
        return point


def edit_point(user, point_pk, text, help_text=''):
    """Edit a point's wording in place — only while the list is a draft (answer Q6).
    After "Confirm checklist" a wording change is retire + add, so OM-R-B6b answers always
    match the words they were given. Returns True when something changed."""
    text, help_text = (text or '').strip(), (help_text or '').strip()
    if not text:
        raise PlanRefused('Write the checklist point.')
    with transaction.atomic():
        points = _lock_checklist(user)
        if checklist_confirmation() is not None:
            raise PlanRefused('The checklist is confirmed: retire this point and add a new '
                              'one to change its wording.')
        point = _point(points, point_pk)
        if point.retired_at is not None:
            raise PlanRefused('This point is retired.')
        if (point.text, point.help_text) == (text, help_text):
            return False
        profile = user.profile
        old_text = point.text
        # Race: none — every checklist point is locked by _lock_checklist above.
        OMChecklistPoint.objects.filter(pk=point.pk).update(text=text, help_text=help_text)
        OMChecklistEvent.objects.create(kind=OMChecklistEvent.EDITED, point=point,
                                        old_text=old_text, actor=profile)
        return True


def retire_point(user, point_pk, note=''):
    """Retire a point (B6a-P4): kept, never deleted, and no longer on new visits."""
    with transaction.atomic():
        points = _lock_checklist(user)
        point = _point(points, point_pk)
        if point.retired_at is not None:
            raise PlanRefused('This point is already retired.')
        profile = user.profile
        now = timezone.now()
        # Race: none — every checklist point is locked by _lock_checklist above.
        OMChecklistPoint.objects.filter(pk=point.pk, retired_at__isnull=True).update(
            retired_at=now, retired_by=profile)
        OMChecklistEvent.objects.create(kind=OMChecklistEvent.RETIRED, point=point,
                                        note=(note or '').strip(), actor=profile, at=now)


def move_point(user, point_pk, direction):
    """Move an in-use point one place 'up' or 'down' (answer Q6: order stays editable).
    The in-use points are renumbered 1..n first, so equal or gapped orders cannot stall a
    move. Returns False at the top or bottom."""
    if direction not in ('up', 'down'):
        raise PlanRefused('Move a point up or down.')
    with transaction.atomic():
        points = [p for p in _lock_checklist(user) if p.retired_at is None]
        point = _point(points, point_pk)
        index = points.index(point)
        other = index - 1 if direction == 'up' else index + 1
        if other < 0 or other >= len(points):
            return False
        points[index], points[other] = points[other], points[index]
        for order, p in enumerate(points, start=1):
            if p.order != order:
                # Race: none — every checklist point is locked by _lock_checklist above.
                OMChecklistPoint.objects.filter(pk=p.pk).update(order=order)
        OMChecklistEvent.objects.create(kind=OMChecklistEvent.MOVED, point=point,
                                        note=direction, actor=user.profile)
        return True


def confirm_checklist(user):
    """Confirm the draft list once (B6a-P4): recorded with who and when; from then on a
    wording change is retire + add. Refused when already confirmed or empty."""
    with transaction.atomic():
        points = _lock_checklist(user)
        if checklist_confirmation() is not None:
            raise PlanRefused('The checklist is already confirmed.')
        if not any(p.retired_at is None for p in points):
            raise PlanRefused('Add at least one point before confirming the checklist.')
        try:
            # The partial unique constraint is the backstop for two confirms at once; the
            # point lock above already serialises them.
            with transaction.atomic():
                return OMChecklistEvent.objects.create(kind=OMChecklistEvent.CONFIRMED,
                                                       actor=user.profile)
        except IntegrityError:
            raise PlanRefused('The checklist is already confirmed.')


# -- visit types -------------------------------------------------------------

def _clean_type_name(name):
    name = ' '.join((name or '').split())
    if not name:
        raise PlanRefused('Write the visit type name.')
    return name


def _name_taken(name, exclude_pk=None):
    clash = OMVisitType.objects.filter(name__iexact=name)
    if exclude_pk is not None:
        clash = clash.exclude(pk=exclude_pk)
    return clash.exists()


def add_visit_type(user, name):
    """Add a visit type at the end of the list (B6a-P3). Names are unique ignoring case."""
    name = _clean_type_name(name)
    with transaction.atomic():
        # Every type row is locked, so two adds of the same name run one at a time; the
        # case-insensitive unique constraint is the backstop.
        types = list(OMVisitType.objects.select_for_update().order_by('order', 'pk'))
        # B6a-P2/P3: the O&M head and role Admin manage the visit types.
        if not user_can_manage_om_schedules(user):
            raise PlanRefused(NOT_ALLOWED)
        if _name_taken(name):
            raise PlanRefused(f'There is already a visit type called "{name}".')
        profile = user.profile
        visit_type = OMVisitType.objects.create(
            name=name, order=max((t.order for t in types), default=0) + 1, created_by=profile)
        OMVisitTypeEvent.objects.create(visit_type=visit_type, kind=OMVisitTypeEvent.ADDED,
                                        actor=profile)
        return visit_type


def _locked_type(user, type_pk):
    visit_type = OMVisitType.objects.select_for_update().filter(pk=type_pk).first()
    # B6a-P2/P3: the O&M head and role Admin manage the visit types.
    if not user_can_manage_om_schedules(user):
        raise PlanRefused(NOT_ALLOWED)
    if visit_type is None:
        raise PlanRefused('That visit type does not exist.')
    return visit_type


def rename_visit_type(user, type_pk, name):
    """Rename a visit type (B6a-P3: allowed while in use — lines point at the row, not the
    name). Returns False when the name is unchanged."""
    name = _clean_type_name(name)
    with transaction.atomic():
        visit_type = _locked_type(user, type_pk)
        if visit_type.name == name:
            return False
        if _name_taken(name, exclude_pk=visit_type.pk):
            raise PlanRefused(f'There is already a visit type called "{name}".')
        old_name = visit_type.name
        # Race: none — the type row is locked by _locked_type above.
        OMVisitType.objects.filter(pk=visit_type.pk).update(name=name)
        OMVisitTypeEvent.objects.create(visit_type=visit_type, kind=OMVisitTypeEvent.RENAMED,
                                        old_name=old_name, actor=user.profile)
        return True


def future_planned_count(visit_type, today):
    """Planned, Assigned or In progress slots of `visit_type` due today or later on sites
    that are not deleted — what blocks switching the type off (B6a-P3, B6b answer 10).
    One query."""
    return S.objects.filter(line__visit_type=visit_type, status__in=S.OPEN_STATUSES,
                            current_due__gte=today, line__project__is_deleted=False).count()


def set_visit_type_active(user, type_pk, active, today=None):
    """Switch a visit type on or off (B6a-P3). Off is refused while any Planned slot of it
    is due today or later: end those schedules first. An inactive type takes no new line
    (save_line locks the same row, so the two cannot cross). Returns False when the type
    was already in that state."""
    today = today or timezone.localdate()
    with transaction.atomic():
        visit_type = _locked_type(user, type_pk)
        if visit_type.is_active == active:
            return False
        if not active:
            due = future_planned_count(visit_type, today)
            if due:
                raise PlanRefused(f'{visit_type.name} has {due} planned visit'
                                  f'{"s" if due != 1 else ""} due from today. End those '
                                  f'schedules first.')
        # Race: none — the type row is locked by _locked_type above.
        OMVisitType.objects.filter(pk=visit_type.pk).update(is_active=active)
        OMVisitTypeEvent.objects.create(
            visit_type=visit_type,
            kind=OMVisitTypeEvent.REACTIVATED if active else OMVisitTypeEvent.DEACTIVATED,
            actor=user.profile)
        return True


# ---------------------------------------------------------------------------
# Screens
# ---------------------------------------------------------------------------

def _schedule_site(project_id):
    """The site for a schedule screen: a deleted site is a 404 (_active_project), and so is
    any site that is not Residential, where the plan does not exist."""
    project = _active_project(project_id, select_related=('assigned_pm__user',))
    if project.project_type != 'Residential':
        raise Http404
    return project


def _schedule_url(project):
    return reverse('om_site_schedule', args=[project.project_id])


def _refuse_reader(request, project):
    """The refusal for someone user_can_view_om_schedule turned away: 403 for a viewer of
    the site (Finance, BD, SCM, a Site Engineer), the site 404 for anyone else."""
    if user_can_view_project(request.user, project):
        return HttpResponseForbidden('The maintenance plan is for O&M and the site team.')
    return refuse_site_view_404(request, project)


def _plural(n, word):
    return f'{n} {word}{"s" if n != 1 else ""}'


def _site_context(request, project, *, add_form=None, line_forms=None, slot_error=None,
                  overdue_needed=None):
    """Everything the site schedule page draws. Flat in query count whatever the number of
    slots: the AMC, the lines with their types and people, every slot (one prefetch), the
    add form's visit types, and the recent events.

    `add_form` / `line_forms` ({line pk: (edit form, end form)}) carry a refused form so
    the person's input stays with the reason; `slot_error` is (slot pk, action, message,
    posted data) for a refused move or cancel; `overdue_needed` the count behind the tick.
    """
    user = request.user
    today = timezone.localdate()
    amc = active_amc(project)
    lines = list(
        ResidentialScheduleLine.objects.filter(project=project)
        .select_related('visit_type', 'created_by__user', 'ended_by__user')
        # OM-R-B6b: each slot's SE and its visit (a LEFT JOIN on the one-to-one), so the
        # page stays flat whatever the number of slots.
        .prefetch_related(Prefetch('slots', queryset=S.objects.select_related(
            'cancelled_by__user', 'assigned_to__user', 'visit').order_by('current_due', 'pk')))
        .order_by(F('ended_at').asc(nulls_first=True), 'visit_type__order', 'pk'))
    all_slots = [slot for line in lines for slot in line.slots.all()]
    cancel, create = rebuild_plan(amc, lines, all_slots, today)
    can_manage = user_can_manage_om_schedules(user)
    # T0 (B6b-P10): no new or changed line, and no rebuild, while the site is not
    # Completed (CX-B3 P1).
    site_active = project.status in Project.OM_SITE_STATUSES
    line_forms = line_forms or {}
    for line in lines:
        slots = list(line.slots.all())
        for slot in slots:
            slot.days_overdue = ((today - slot.current_due).days
                                 if slot.status in S.OPEN_STATUSES and slot.current_due < today
                                 else 0)
        line.overdue_slots = [s for s in slots
                              if s.status in S.OPEN_STATUSES and s.current_due < today]
        upcoming = [s for s in slots if s.status in S.OPEN_STATUSES and s.current_due >= today]
        line.upcoming_shown = upcoming[:UPCOMING_SHOWN]
        line.upcoming_more = upcoming[UPCOMING_SHOWN:]
        line.done_slots = [s for s in slots if s.status == S.DONE]
        line.cancelled_slots = [s for s in slots if s.status == S.CANCELLED]
        if can_manage and line.ended_at is None:
            edit, end = line_forms.get(line.pk, (None, None))
            line.edit_form = (edit or ResidentialScheduleLineEditForm(
                prefix=f'line{line.pk}',
                initial={'interval_months': line.interval_months, 'first_due': line.first_due})
            ) if site_active or edit is not None else None
            line.end_form = end or ResidentialScheduleLineEndForm(prefix=f'end{line.pk}')
            line.form_open = line.pk in line_forms
    if can_manage and amc is not None and add_form is None and site_active:
        add_form = ResidentialScheduleLineForm(project=project)
    events = list(EV.objects.filter(line__project=project)
                  .select_related('actor__user', 'line__visit_type', 'slot', 'assignee__user',
                                  'previous_assignee__user')
                  .order_by('-at', '-pk')[:SITE_EVENTS_SHOWN])
    future_open = sum(1 for s in all_slots
                      if s.status in S.MOVABLE_STATUSES and s.current_due >= today)
    return {
        'project':        project,
        'amc':            amc,
        'today':          today,
        'lines':          lines,
        'can_manage':     can_manage,
        'site_active':    site_active,
        # B6b-P10: visits still planned on a site that is not Active stay, flagged for
        # O&M to end or cancel by hand.
        'not_active_open': 0 if site_active else future_open,
        # B6b-P1: the assign forms' Site Engineers, for managers only (one query).
        'se_choices':     visit_assignees() if can_manage else [],
        # A refused add on a site that has no AMC (any more) is drawn too, so its reason
        # shows; otherwise the form needs an AMC to plan against (B6a-P1).
        'add_form':       add_form if can_manage and (amc is not None or (
                              add_form is not None and add_form.is_bound)) else None,
        'overdue_needed': overdue_needed,
        'slot_error':     slot_error,
        'out_of_date':    plan_out_of_date_causes(amc, cancel, create),
        'events':         events,
        'no_amc_message': NO_AMC,
        'upcoming_shown': UPCOMING_SHOWN,
    }


@login_required
def site_schedule(request, project_id):
    """
    A Residential site's maintenance plan (B6a-P10, phone first): the AMC period, each
    schedule line with its overdue visits, the next UPCOMING_SHOWN upcoming visits (the
    rest folded away) and its cancelled ones; move / cancel per Planned visit, change /
    end per line, "Add schedule", the "Plan out of date with the AMC" banner with
    "Rebuild from AMC" (B6a-P7), and the recent changes.

    Access: user_can_view_om_schedule — the O&M head, Admin, the CEO and the site's PM and
    coordinators read; only the O&M head and Admin see the forms
    (user_can_manage_om_schedules), and every action URL and writer asks again. A viewer
    of the site outside that list gets 403; anyone else the site 404. A site with no AMC
    shows "No AMC — no maintenance schedule" and its history, if any.
    """
    project = _schedule_site(project_id)
    # B6a-P2: the managers, the CEO and the site's PM / coordinators read the plan.
    if not user_can_view_om_schedule(request.user, project):
        return _refuse_reader(request, project)
    return render(request, 'projects/om/schedule_site.html', _site_context(request, project))


def _manager_post(request, project_id):
    """The shared start of every schedule action: the site, then 404 / 403 for someone who
    may not read the plan, and 403 for a reader who may not manage it (B6a-P2)."""
    project = _schedule_site(project_id)
    # B6a-P2: readers who are not O&M managers are refused the actions.
    if not user_can_view_om_schedule(request.user, project):
        return project, _refuse_reader(request, project)
    # B6a-P2: only the O&M head and role Admin change the plan.
    if not user_can_manage_om_schedules(request.user):
        return project, HttpResponseForbidden(NOT_ALLOWED)
    return project, None


@login_required
@require_POST
def schedule_line_add(request, project_id):
    """
    Add a schedule line (B6a-P5): visit type, interval in months, first due (blank = AMC
    start + interval). When the dates start before today the page comes back asking the
    person to tick "create N visits before today as overdue" (answer Q4).

    Access: user_can_manage_om_schedules (the O&M head, Admin) — 403 for the plan's other
    readers, the site 404 / 403 for everyone else; save_line() asks again under its lock.
    """
    project, refusal = _manager_post(request, project_id)
    if refusal:
        return refusal
    form = ResidentialScheduleLineForm(request.POST, project=project)
    overdue_needed = None
    if form.is_valid():
        data = form.cleaned_data
        try:
            line, created, _ = save_line(
                project, request.user, visit_type_pk=data['visit_type'].pk,
                interval_months=data['interval_months'], first_due=data['first_due'],
                accept_overdue=data['accept_overdue'])
        except OverdueConfirmNeeded as exc:
            overdue_needed = exc.count
            form.add_error(None, str(exc))
        except PlanRefused as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, f'{line.visit_type.name} schedule added: '
                                      f'{_plural(created, "visit")} planned.')
            return redirect(_schedule_url(project))
    return render(request, 'projects/om/schedule_site.html',
                  _site_context(request, project, add_form=form, overdue_needed=overdue_needed))


def _site_line(project, line_pk):
    line = ResidentialScheduleLine.objects.filter(pk=line_pk, project=project).first()
    if line is None:
        raise Http404
    return line


@login_required
@require_POST
def schedule_line_edit(request, project_id, line_pk):
    """
    Change a line's interval or first due (B6a-P7): its Planned visits from today are
    cancelled and the new rule's visits from today are created; past-due ones stay.

    Access: user_can_manage_om_schedules (the O&M head, Admin); see schedule_line_add.
    """
    project, refusal = _manager_post(request, project_id)
    if refusal:
        return refusal
    line = _site_line(project, line_pk)
    form = ResidentialScheduleLineEditForm(request.POST, prefix=f'line{line.pk}')
    if form.is_valid():
        try:
            _, created, cancelled = save_line(
                project, request.user, line_pk=line.pk,
                interval_months=form.cleaned_data['interval_months'],
                first_due=form.cleaned_data['first_due'])
        except PlanRefused as exc:
            form.add_error(None, str(exc))
        else:
            if created or cancelled:
                messages.success(request, f'Schedule changed: {_plural(cancelled, "visit")} '
                                          f'cancelled, {_plural(created, "visit")} planned.')
            else:
                messages.info(request, 'Nothing changed.')
            return redirect(_schedule_url(project))
    return render(request, 'projects/om/schedule_site.html',
                  _site_context(request, project, line_forms={line.pk: (form, None)}))


@login_required
@require_POST
def schedule_line_end(request, project_id, line_pk):
    """
    End a line with a note (B6a-P7): its Planned visits from today are cancelled; past-due
    ones stay overdue (answer Q10).

    Access: user_can_manage_om_schedules (the O&M head, Admin); see schedule_line_add.
    """
    project, refusal = _manager_post(request, project_id)
    if refusal:
        return refusal
    line = _site_line(project, line_pk)
    form = ResidentialScheduleLineEndForm(request.POST, prefix=f'end{line.pk}')
    if form.is_valid():
        try:
            cancelled = end_line(project, request.user, line.pk, form.cleaned_data['note'])
        except PlanRefused as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, f'Schedule ended: {_plural(cancelled, "visit")} '
                                      f'cancelled.')
            return redirect(_schedule_url(project))
    return render(request, 'projects/om/schedule_site.html',
                  _site_context(request, project, line_forms={line.pk: (None, form)}))


@login_required
@require_POST
def schedule_rebuild(request, project_id):
    """
    "Rebuild from AMC" (B6a-P7): bring the plan back in line with the active AMC.

    Access: user_can_manage_om_schedules (the O&M head, Admin); see schedule_line_add.
    """
    project, refusal = _manager_post(request, project_id)
    if refusal:
        return refusal
    try:
        created, cancelled = rebuild_from_amc(project, request.user)
    except PlanRefused as exc:
        messages.error(request, str(exc))
    else:
        if created or cancelled:
            messages.success(request, f'Rebuilt from the AMC: {_plural(cancelled, "visit")} '
                                      f'cancelled, {_plural(created, "visit")} planned.')
        else:
            messages.info(request, 'The plan already matches the AMC; nothing changed.')
    return redirect(_schedule_url(project))


def _site_slot(project, slot_pk):
    slot = S.objects.filter(pk=slot_pk, line__project=project).first()
    if slot is None:
        raise Http404
    return slot


@login_required
@require_POST
def slot_move(request, project_id, slot_pk):
    """
    Move one Planned visit's due date with a reason (B6a-P8). The original due date never
    changes and no other visit moves.

    Access: user_can_manage_om_schedules (the O&M head, Admin); see schedule_line_add.
    """
    project, refusal = _manager_post(request, project_id)
    if refusal:
        return refusal
    slot = _site_slot(project, slot_pk)
    form = ResidentialVisitSlotMoveForm(request.POST)
    if form.is_valid():
        try:
            move_slot(project, request.user, slot.pk, form.cleaned_data['new_date'],
                      form.cleaned_data['reason'])
        except PlanRefused as exc:
            error = str(exc)
        else:
            messages.success(request, f'Visit moved to '
                                      f'{form.cleaned_data["new_date"]:%d %b %Y}.')
            return redirect(_schedule_url(project) + f'#slot-{slot.pk}')
    else:
        error = ' '.join(e for errors in form.errors.values() for e in errors)
    return render(request, 'projects/om/schedule_site.html', _site_context(
        request, project, slot_error={'pk': slot.pk, 'action': 'move', 'message': error,
                                      'data': request.POST}))


@login_required
@require_POST
def slot_cancel(request, project_id, slot_pk):
    """
    Cancel one Planned visit with a reason (B6a-P8). A later rebuild never refills it.

    Access: user_can_manage_om_schedules (the O&M head, Admin); see schedule_line_add.
    """
    project, refusal = _manager_post(request, project_id)
    if refusal:
        return refusal
    slot = _site_slot(project, slot_pk)
    form = ResidentialVisitSlotCancelForm(request.POST)
    if form.is_valid():
        try:
            cancel_slot(project, request.user, slot.pk, form.cleaned_data['note'])
        except PlanRefused as exc:
            error = str(exc)
        else:
            messages.success(request, 'Visit cancelled.')
            return redirect(_schedule_url(project) + f'#line-{slot.line_id}')
    else:
        error = ' '.join(e for errors in form.errors.values() for e in errors)
    return render(request, 'projects/om/schedule_site.html', _site_context(
        request, project, slot_error={'pk': slot.pk, 'action': 'cancel', 'message': error,
                                      'data': request.POST}))


def _month_bounds(today):
    """(this month's last day, next month's first day, next month's last day)."""
    this_end = today.replace(day=calendar.monthrange(today.year, today.month)[1])
    next_start = this_end + timedelta(days=1)
    next_end = next_start.replace(day=calendar.monthrange(next_start.year,
                                                          next_start.month)[1])
    return this_end, next_start, next_end


@login_required
def planned_visits(request):
    """
    Visits still to be done across every Residential site (B6a-P10, B6b-P11): Planned,
    Assigned and In progress slots in four tabs: Overdue (due before today, IST), Due
    this month (today to the month's end), Next month, and All upcoming (today on). Rows:
    site, customer, visit type, current due (and the original when moved), days overdue,
    the Site Engineer, and Assign / Reassign (B6b-P1). "Unassigned only" (?unassigned=1)
    narrows rows and counts to Planned slots.

    Access: user_can_manage_om_schedules — the O&M head and the Admin; 403 for everyone
    else (site managers and the CEO read each site's plan from its card).

    Three queries whatever the number of slots: the tab counts, the active tab's rows with
    their site, visit type and SE, and the assign form's Site Engineers. Deleted and
    Cancelled sites are left out; their slots are kept as they are (CX-A answer 7).
    """
    # B6a-P10 / B6b-P1: the O&M head's planning and assignment queue.
    if not user_can_manage_om_schedules(request.user):
        return HttpResponseForbidden()
    today = timezone.localdate()
    this_end, next_start, next_end = _month_bounds(today)
    filters = {
        'overdue':    Q(current_due__lt=today),
        'this_month': Q(current_due__gte=today, current_due__lte=this_end),
        'next_month': Q(current_due__gte=next_start, current_due__lte=next_end),
        'upcoming':   Q(current_due__gte=today),
    }
    unassigned = request.GET.get('unassigned') == '1'
    # CX-A answer 7: a Cancelled site's open slots stay untouched but are not listed. Only
    # Cancelled is left out — a site reopened to Active keeps its slots on this list.
    open_slots = (S.objects.filter(status__in=(S.PLANNED,) if unassigned else S.OPEN_STATUSES,
                                   line__project__is_deleted=False)
                  .exclude(line__project__status=PROJECT_STATUS_CANCELLED))
    counts = open_slots.aggregate(**{key: Count('pk', filter=q) for key, q in filters.items()})
    active_tab = request.GET.get('tab', 'overdue')
    if active_tab not in filters:
        active_tab = 'overdue'
    rows = list(open_slots.filter(filters[active_tab])
                .select_related('line__project', 'line__visit_type', 'assigned_to__user')
                .order_by('current_due', 'line__project__project_id', 'pk'))
    for slot in rows:
        slot.days_overdue = (today - slot.current_due).days if slot.current_due < today else 0
    return render(request, 'projects/om/planned_visits.html', {
        'tabs':       [(key, label, counts[key]) for key, label in VISIT_TABS],
        'active_tab': active_tab,
        'unassigned': unassigned,
        'rows':       rows,
        'today':      today,
        'se_choices': visit_assignees(),
    })


# -- visit types screen --------------------------------------------------------

def _visit_types_context(form=None, rename_error=None):
    """The visit types with, per type, its active lines and the visits still to do
    (Planned, Assigned, In progress — what blocks switching it off, B6b answer 10) due
    from today on sites that are not deleted — ONE annotated query."""
    today = timezone.localdate()
    types = list(OMVisitType.objects.annotate(
        active_lines=Count('schedule_lines', distinct=True,
                           filter=Q(schedule_lines__ended_at__isnull=True,
                                    schedule_lines__project__is_deleted=False)),
        future_planned=Count('schedule_lines__slots', distinct=True,
                             filter=Q(schedule_lines__slots__status__in=S.OPEN_STATUSES,
                                      schedule_lines__slots__current_due__gte=today,
                                      schedule_lines__project__is_deleted=False)),
    ).order_by('order', 'pk'))
    return {'types': types, 'form': form or OMVisitTypeForm(), 'rename_error': rename_error}


@login_required
def visit_types(request):
    """
    The visit types (B6a-P3): list with each type's use, add (POST), rename and switch
    on / off per row. Off is refused while a type has Planned visits due from today.

    Access: user_can_manage_om_schedules — the O&M head and the Admin; 403 for everyone
    else. Every writer asks again under its lock.
    """
    # B6a-P2/P3: the O&M head and role Admin manage the visit types.
    if not user_can_manage_om_schedules(request.user):
        return HttpResponseForbidden()
    form = OMVisitTypeForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        try:
            visit_type = add_visit_type(request.user, form.cleaned_data['name'])
        except PlanRefused as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, f'Visit type "{visit_type.name}" added.')
            return redirect('om_visit_types')
    return render(request, 'projects/om/visit_types.html', _visit_types_context(form))


@login_required
@require_POST
def visit_type_rename(request, type_pk):
    """
    Rename one visit type (B6a-P3); allowed while in use.

    Access: user_can_manage_om_schedules — the O&M head and the Admin; 403 for everyone
    else; rename_visit_type() asks again under its lock.
    """
    # B6a-P2/P3: the O&M head and role Admin manage the visit types.
    if not user_can_manage_om_schedules(request.user):
        return HttpResponseForbidden()
    form = OMVisitTypeForm(request.POST)
    if form.is_valid():
        try:
            changed = rename_visit_type(request.user, type_pk, form.cleaned_data['name'])
        except PlanRefused as exc:
            messages.error(request, str(exc))
        else:
            if changed:
                messages.success(request, 'Visit type renamed.')
    else:
        messages.error(request, 'Write the visit type name.')
    return redirect('om_visit_types')


@login_required
@require_POST
def visit_type_active(request, type_pk):
    """
    Switch one visit type on or off (B6a-P3): POST active=1 / active=0. Off is refused
    while it has Planned visits due from today.

    Access: user_can_manage_om_schedules — the O&M head and the Admin; 403 for everyone
    else; set_visit_type_active() asks again under its lock.
    """
    # B6a-P2/P3: the O&M head and role Admin manage the visit types.
    if not user_can_manage_om_schedules(request.user):
        return HttpResponseForbidden()
    active = request.POST.get('active') == '1'
    try:
        changed = set_visit_type_active(request.user, type_pk, active)
    except PlanRefused as exc:
        messages.error(request, str(exc))
    else:
        if changed:
            messages.success(request, 'Visit type switched on.' if active
                             else 'Visit type switched off.')
    return redirect('om_visit_types')


# -- checklist screen -----------------------------------------------------------

def _checklist_context(form=None, edit_forms=None):
    """The checklist page: in-use points in order, retired points, the confirmation and
    recent changes. Four queries whatever the list's length."""
    points = list(OMChecklistPoint.objects.select_related('retired_by__user')
                  .order_by('order', 'pk'))
    confirmation = checklist_confirmation()
    in_use = [p for p in points if p.retired_at is None]
    edit_forms = edit_forms or {}
    if confirmation is None:
        for point in in_use:
            point.edit_form = edit_forms.get(point.pk) or OMChecklistPointForm(
                prefix=f'p{point.pk}', initial={'text': point.text, 'help_text': point.help_text})
            point.form_open = point.pk in edit_forms
    events = list(OMChecklistEvent.objects.select_related('actor__user', 'point')
                  .order_by('-at', '-pk')[:CHECKLIST_EVENTS_SHOWN])
    return {
        'points':       in_use,
        'retired':      [p for p in points if p.retired_at is not None],
        'confirmation': confirmation,
        'form':         form or OMChecklistPointForm(),
        'retire_form':  OMChecklistRetireForm(),
        'events':       events,
    }


@login_required
def checklist(request):
    """
    The maintenance visit checklist (B6a-P4): the in-use points in order, add (POST),
    edit in place while the list is a draft, retire, move up / down, and "Confirm
    checklist" once. Retired points and recent changes are listed below.

    Access: user_can_manage_om_checklist — the O&M head and the Admin; 403 for everyone
    else. Every writer asks again under its lock.
    """
    # B6a-P4: the O&M head and role Admin manage the checklist.
    if not user_can_manage_om_checklist(request.user):
        return HttpResponseForbidden()
    form = OMChecklistPointForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        try:
            add_point(request.user, form.cleaned_data['text'], form.cleaned_data['help_text'])
        except PlanRefused as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, 'Point added at the end of the list.')
            return redirect('om_checklist')
    return render(request, 'projects/om/checklist.html', _checklist_context(form))


@login_required
@require_POST
def checklist_edit(request, point_pk):
    """
    Edit one point's wording while the checklist is a draft (answer Q6).

    Access: user_can_manage_om_checklist — the O&M head and the Admin; 403 for everyone
    else; edit_point() asks again under its lock and refuses once confirmed.
    """
    # B6a-P4: the O&M head and role Admin manage the checklist.
    if not user_can_manage_om_checklist(request.user):
        return HttpResponseForbidden()
    form = OMChecklistPointForm(request.POST, prefix=f'p{point_pk}')
    if form.is_valid():
        try:
            changed = edit_point(request.user, point_pk, form.cleaned_data['text'],
                                 form.cleaned_data['help_text'])
        except PlanRefused as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, 'Point updated.' if changed else 'Nothing changed.')
            return redirect('om_checklist')
    return render(request, 'projects/om/checklist.html',
                  _checklist_context(edit_forms={point_pk: form}))


@login_required
@require_POST
def checklist_retire(request, point_pk):
    """
    Retire one point (B6a-P4), with an optional note.

    Access: user_can_manage_om_checklist — the O&M head and the Admin; 403 for everyone
    else; retire_point() asks again under its lock.
    """
    # B6a-P4: the O&M head and role Admin manage the checklist.
    if not user_can_manage_om_checklist(request.user):
        return HttpResponseForbidden()
    form = OMChecklistRetireForm(request.POST)
    form.is_valid()
    try:
        retire_point(request.user, point_pk, form.cleaned_data.get('note', ''))
    except PlanRefused as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, 'Point retired.')
    return redirect('om_checklist')


@login_required
@require_POST
def checklist_move(request, point_pk):
    """
    Move one point up or down (answer Q6: order stays editable after confirmation).

    Access: user_can_manage_om_checklist — the O&M head and the Admin; 403 for everyone
    else; move_point() asks again under its lock.
    """
    # B6a-P4: the O&M head and role Admin manage the checklist.
    if not user_can_manage_om_checklist(request.user):
        return HttpResponseForbidden()
    try:
        move_point(request.user, point_pk, request.POST.get('direction'))
    except PlanRefused as exc:
        messages.error(request, str(exc))
    return redirect(reverse('om_checklist') + f'#point-{point_pk}')


@login_required
@require_POST
def checklist_confirm(request):
    """
    "Confirm checklist" (B6a-P4): once, recorded with who and when.

    Access: user_can_manage_om_checklist — the O&M head and the Admin; 403 for everyone
    else; confirm_checklist() asks again under its lock.
    """
    # B6a-P4: the O&M head and role Admin manage the checklist.
    if not user_can_manage_om_checklist(request.user):
        return HttpResponseForbidden()
    try:
        confirm_checklist(request.user)
    except PlanRefused as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, 'Checklist confirmed. From now on, change a point\'s '
                                  'wording by retiring it and adding a new one.')
    return redirect('om_checklist')
