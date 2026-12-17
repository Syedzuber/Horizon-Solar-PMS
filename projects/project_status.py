"""
CX-B1 — THE ONE WRITER of the four project close moves on a Residential site (P1):

    cancel_project()    Active / In Progress / On Hold -> Cancelled   (CX1, reason required)
    undo_cancel()       Cancelled -> the status it was cancelled from  (CX5, reason required)
    complete_project()  Active / In Progress -> Commissioned           (CX7, date completed)
    reopen_project()    Commissioned -> the status it was completed from (reason required)

Commissioned is shown as "Completed" (CX10, A8). No other code sets Cancelled or
Commissioned on a Project; a new path that needs to goes through here.

CX-B3 adds two writers here, both on the same lock and helpers (answer Q3):

    mark_completed_day_one()  Active / In Progress -> Commissioned, for the one-time
                              day-one command only: no notification, date may be blank
    set_completion_date()     a Completed site's missing completion date, typed on the
                              O&M handover form (P4): no status move, so no ledger row

EVERY WRITER, THE SAME SHAPE (P1, A7):
  1. the reason (or remark) is checked before anything is locked;
  2. transaction.atomic(), the project row locked with select_for_update();
  3. the site, the status, the person and the action's own rules re-checked on the LOCKED
     row, so two people acting at once cannot both pass (the second sees the first's move);
  4. the status written, one StatusTransition (record_transition, reason REASON_PROJECT_*,
     remark = the reason) and one ActivityLog line, all inside the same transaction: an
     exception anywhere leaves none of them;
  5. the notifications, through notify(), which sends only after commit; each send runs in
     its own savepoint (the receipt_alerts precedent), so a failing alert never undoes the
     move and a rolled-back move sends nothing.

THE SWITCH (F3). PROJECT_CLOSE_ACTIONS_LIVE hides the buttons and makes the four POST
views refuse. The writers do NOT read it, as the receipt writers do not read theirs: a
command (CX-B3's day-one command) must not be blocked by a display setting.

WARNINGS (P3). cancel_warning() and complete_warning() describe what is still open on the
site. They are shown to the person acting, before the reason box, and never stored. They
block nothing. Set-based: a fixed number of queries per site, never one per row.

Role strings stay in permissions.py: every "who" question is asked of its helpers.
"""
import functools
import logging

from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Sum
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils import timezone

from django.conf import settings

from .activity_codes import (PROJECT_CANCELLED_CODE, PROJECT_CANCEL_UNDONE_CODE,
                             PROJECT_COMPLETED_CODE, PROJECT_COMPLETED_DAY_ONE_CODE,
                             PROJECT_COMPLETION_DATE_RECORDED_CODE, PROJECT_REOPENED_CODE)
from .models import (APPROVAL_REJECTED, APPROVAL_WITHDRAWN, REASON_PROJECT_CANCELLED,
                     REASON_PROJECT_CANCEL_UNDONE, REASON_PROJECT_COMPLETED,
                     REASON_PROJECT_REOPENED, SUBJECT_PROJECT, ContractorBillDetail,
                     DCLineItem, DeliveryChallan, GoodsReceipt, PaymentMilestone,
                     PaymentReceipt, PaymentRequest, Project, ResidentialHandover,
                     StatusTransition, Task, VendorOrder, VendorOrderSite, log_activity)
from .money_format import format_rupees
from .notify import notify
from .permissions import (CANCELLABLE_STATUSES, CLOSE_ACTION_PROJECT_TYPE,
                          COMPLETABLE_STATUSES, PROJECT_STATUS_CANCELLED,
                          PROJECT_STATUS_COMPLETED, active_ceos, active_finance_heads,
                          active_finance_users, active_om_heads, active_pm_side_profiles,
                          profile_is_active_bd, user_can_cancel_project,
                          user_can_complete_project, user_can_reopen_project,
                          user_can_run_day_one, user_can_undo_cancel)
from .receipts import UNCONFIRMED_STATUSES, receipts_live
from .site_bd import display_name
from .utils import record_transition

logger = logging.getLogger(__name__)

#: P2: a reason (cancel, undo, reopen) is 10 to 500 characters after trimming.
REASON_MIN_LENGTH = 10
REASON_MAX_LENGTH = 500

#: The notification events (registered in notify_registry, A6).
EVENT_CANCELLED = 'project_cancelled'
EVENT_CANCEL_UNDONE = 'project_cancel_undone'
EVENT_OM_HANDOVER_READY = 'om_handover_ready'
EVENT_REOPENED = 'project_reopened'

#: The statuses undo and reopen may return a site to: the ones it may have been cancelled
#: or completed from (A2, A3). A ledger row naming anything else is refused, not obeyed.
RETURNABLE_STATUSES = frozenset(CANCELLABLE_STATUSES) | frozenset(COMPLETABLE_STATUSES)

# Refusal wording, one place, so the views and the tests read the same text.
NOT_LIVE_MESSAGE = ('Cancelling, completing and reopening sites is not switched on yet.')
REASON_MESSAGE = (f'Give a reason of {REASON_MIN_LENGTH} to {REASON_MAX_LENGTH} characters.')
NOT_RESIDENTIAL_MESSAGE = 'Only a Residential site can be cancelled, completed or reopened.'
HANDOVER_MESSAGE = 'This site has an O&M handover record. Withdraw it first.'
NO_LEDGER_MESSAGE = ('This site has no recorded move into {label}, so the status to return '
                     'to is not known. Ask the Admin.')
CANCELLED_TASK_REFUSAL = ('This site is cancelled: its tasks can no longer be changed.')
COMPLETED_TASK_REFUSAL = ('This site is completed: tasks can no longer be added, renamed '
                          'or assigned.')


class ProjectStatusRefused(Exception):
    """A close action refused for a reason the person can act on. The message is theirs
    to read; the view shows it and nothing was written."""


def close_actions_live():
    """True when the four close actions are switched on (settings.PROJECT_CLOSE_ACTIONS_LIVE,
    F3). Read at call time so tests can switch it with override_settings. The overview's
    buttons and the four POST views ask this; the writers do not (see the module note)."""
    return bool(getattr(settings, 'PROJECT_CLOSE_ACTIONS_LIVE', False))


def closed_site_task_refusal(project):
    """The message a task write refused by permissions.site_task_write_allowed() shows."""
    if project.status == PROJECT_STATUS_CANCELLED:
        return CANCELLED_TASK_REFUSAL
    return COMPLETED_TASK_REFUSAL


def status_label(status):
    """A stored status as people read it ('Commissioned' -> 'Completed', A8)."""
    return dict(Project.STATUS_CHOICES).get(status, status)


def clean_reason(reason):
    """The reason trimmed, or ProjectStatusRefused when it is outside 10-500 characters."""
    reason = (reason or '').strip()
    if not (REASON_MIN_LENGTH <= len(reason) <= REASON_MAX_LENGTH):
        raise ProjectStatusRefused(REASON_MESSAGE)
    return reason


def _lock(project):
    """The project row, locked for the rest of the caller's transaction."""
    return Project.objects.select_for_update().get(pk=project.pk)


def _check_site(locked):
    """A9: Residential and not deleted, on the locked row."""
    if locked.is_deleted or locked.project_type != CLOSE_ACTION_PROJECT_TYPE:
        raise ProjectStatusRefused(NOT_RESIDENTIAL_MESSAGE)


def _active_handover_exists(project):
    """A3 / Q7: True while `project` has an active (not withdrawn) ResidentialHandover —
    the same test om_residential uses for "a handover is on record". One query."""
    return ResidentialHandover.objects.filter(project=project,
                                              withdrawn_at__isnull=True).exists()


def latest_from_status(project, to_status):
    """A3: the from_status of `project`'s latest ledger move INTO `to_status`, or None.

    What it fetches: one value, from the newest StatusTransition of this project subject
    whose to_status is `to_status` (the sttrans_subject_idx index covers it). pk breaks a
    tie between two rows stamped in the same instant, so the later write wins."""
    return (StatusTransition.objects
            .filter(subject_type=SUBJECT_PROJECT, subject_id=project.pk, to_status=to_status)
            .order_by('-occurred_at', '-pk')
            .values_list('from_status', flat=True)
            .first())


def _return_status(locked, to_status):
    """The status undo or reopen returns `locked` to (A3), or ProjectStatusRefused when the
    ledger has no move into `to_status` or names a status outside RETURNABLE_STATUSES."""
    back = latest_from_status(locked, to_status)
    if back not in RETURNABLE_STATUSES:
        raise ProjectStatusRefused(NO_LEDGER_MESSAGE.format(label=status_label(to_status)))
    return back


def _write(locked, actor, to_status, reason_code, remark, log_text, action_code, **fields):
    """Steps 4 of the module note: the status (and `fields`), the ledger row and the log
    line, inside the caller's transaction.

    filter().update() on the locked row, not save(): the row lock taken by _lock() means
    no other writer can move this project between the re-checks and this write (race
    safe), and Project.save() would re-run the program-link checks for nothing."""
    from_status = locked.status
    Project.objects.filter(pk=locked.pk).update(status=to_status, **fields)
    locked.status = to_status
    for name, value in fields.items():
        setattr(locked, name, value)
    record_transition(locked, to_status=to_status, from_status=from_status, actor=actor,
                      reason_code=reason_code, remark=remark)
    # Inside the transaction (A7): log_activity() writes in its own savepoint, so its row
    # rolls back with the move and a failed log line never undoes the move.
    log_activity(locked, actor, log_text, entity_type='Project', entity_id=locked.pk,
                 action_code=action_code)
    return from_status


# ---------------------------------------------------------------------------
# The four writers
# ---------------------------------------------------------------------------

def cancel_project(project, user, reason):
    """Cancel `project` with a mandatory reason (CX1). Instant: no approval. Changes and
    blocks nothing else (CX3): DCs, orders, payments and receipts carry on; tasks close
    through the gate in permissions.site_task_write_allowed(). Returns the locked row,
    re-read; raises ProjectStatusRefused otherwise."""
    reason = clean_reason(reason)
    actor = user.profile
    with transaction.atomic():
        locked = _lock(project)
        _check_site(locked)
        if locked.status not in CANCELLABLE_STATUSES:
            raise ProjectStatusRefused(
                f'This site is {status_label(locked.status)}; only an Active, In Progress '
                f'or On Hold site can be cancelled.')
        # CX1: the site's BD or its PM side, re-asked on the locked row.
        if not user_can_cancel_project(user, locked):
            raise ProjectStatusRefused("Only the site's BD or its PM and coordinators can "
                                       "cancel it.")
        # Q7: an O&M handover on record would be orphaned; it is withdrawn first.
        if _active_handover_exists(locked):
            raise ProjectStatusRefused(HANDOVER_MESSAGE)
        money_received = client_money_received(locked) > 0
        from_status = _write(locked, actor, PROJECT_STATUS_CANCELLED, REASON_PROJECT_CANCELLED,
                             reason, f'Cancelled the site (was {status_label(locked.status)}). '
                                     f'Reason: {reason}',
                             PROJECT_CANCELLED_CODE)
        _alert_cancelled(locked, actor, reason, from_status, money_received)
    return locked


def undo_cancel(project, user, reason):
    """Undo `project`'s cancellation with a mandatory reason (CX5), returning it to the
    status the latest cancellation moved it from (A3). Raises ProjectStatusRefused."""
    reason = clean_reason(reason)
    actor = user.profile
    with transaction.atomic():
        locked = _lock(project)
        _check_site(locked)
        if locked.status != PROJECT_STATUS_CANCELLED:
            raise ProjectStatusRefused(
                f'This site is {status_label(locked.status)}, not Cancelled: there is '
                f'nothing to undo.')
        # CX5: the CEO, the Admin or the PM side, re-asked on the locked row.
        if not user_can_undo_cancel(user, locked):
            raise ProjectStatusRefused('Only the CEO, the Admin or the site\'s PM and '
                                       'coordinators can undo a cancellation.')
        back = _return_status(locked, PROJECT_STATUS_CANCELLED)
        _write(locked, actor, back, REASON_PROJECT_CANCEL_UNDONE, reason,
               f'Undid the cancellation; the site is {status_label(back)} again. '
               f'Reason: {reason}', PROJECT_CANCEL_UNDONE_CODE)
        _alert_cancel_undone(locked, actor, reason)
    return locked


def complete_project(project, user, completed_on, remark=''):
    """Mark `project` Completed (CX7, CX9): execution finished, ready for O&M handover.

    `completed_on` is the typed date completed (A4): required, not in the future, not
    before the site was activated (its IST date). Stored in commissioned_at. `remark` is
    optional (P2) and goes in the ledger row and the log line, trimmed and capped at 500.
    Raises ProjectStatusRefused."""
    remark = (remark or '').strip()[:REASON_MAX_LENGTH]
    actor = user.profile
    if completed_on is None:
        raise ProjectStatusRefused('Give the date the site was completed.')
    if completed_on > timezone.localdate():
        raise ProjectStatusRefused('The date completed cannot be in the future.')
    with transaction.atomic():
        locked = _lock(project)
        _check_site(locked)
        if locked.status not in COMPLETABLE_STATUSES:
            raise ProjectStatusRefused(
                f'This site is {status_label(locked.status)}; only an Active or In '
                f'Progress site can be marked Completed.')
        # CX7: the CEO, the Admin or the PM side, re-asked on the locked row.
        if not user_can_complete_project(user, locked):
            raise ProjectStatusRefused('Only the CEO, the Admin or the site\'s PM and '
                                       'coordinators can mark it Completed.')
        # A4: read on the locked row. A site with no activation date (none today) has no
        # lower bound rather than a refusal nobody could clear.
        if locked.activated_at is not None:
            activated_on = timezone.localtime(locked.activated_at).date()
            if completed_on < activated_on:
                raise ProjectStatusRefused(
                    f'The date completed cannot be before the site was activated '
                    f'({activated_on:%d %b %Y}).')
        log_text = f'Marked the site Completed on {completed_on:%d %b %Y}.'
        if remark:
            log_text += f' Remark: {remark}'
        _write(locked, actor, PROJECT_STATUS_COMPLETED, REASON_PROJECT_COMPLETED, remark,
               log_text, PROJECT_COMPLETED_CODE, commissioned_at=completed_on)
        _alert_om_handover_ready(locked, actor, completed_on, remark)
    return locked


def reopen_project(project, user, reason):
    """Reopen a Completed `project` with a mandatory reason, returning it to the status
    the latest completion moved it from (A3) and clearing the date completed (A4; the
    ledger keeps the history). Refused while an active O&M handover exists (A3).
    Raises ProjectStatusRefused."""
    reason = clean_reason(reason)
    actor = user.profile
    with transaction.atomic():
        locked = _lock(project)
        _check_site(locked)
        if locked.status != PROJECT_STATUS_COMPLETED:
            raise ProjectStatusRefused(
                f'This site is {status_label(locked.status)}, not Completed: there is '
                f'nothing to reopen.')
        # Q3: the same people as undo and Mark Completed, re-asked on the locked row.
        if not user_can_reopen_project(user, locked):
            raise ProjectStatusRefused('Only the CEO, the Admin or the site\'s PM and '
                                       'coordinators can reopen it.')
        if _active_handover_exists(locked):
            raise ProjectStatusRefused(HANDOVER_MESSAGE)
        back = _return_status(locked, PROJECT_STATUS_COMPLETED)
        _write(locked, actor, back, REASON_PROJECT_REOPENED, reason,
               f'Reopened the site; it is {status_label(back)} again. Reason: {reason}',
               PROJECT_REOPENED_CODE, commissioned_at=None)
        _alert_reopened(locked, actor, reason)
    return locked


# ---------------------------------------------------------------------------
# CX-B3: the completion date, and the day-one writer
# ---------------------------------------------------------------------------

#: P6: the ledger remark of every day-one move, word for word.
DAY_ONE_LEDGER_REMARK = 'Day-one: marked Completed (CX-A2 answer 1)'
DAY_ONE_NOT_ALLOWED = 'Only an active Admin can mark sites Completed with the day-one command.'
#: P3: what a handover on a site that is not Completed is refused with (om_residential).
MARK_COMPLETED_FIRST = 'Mark this site Completed first.'


def completion_date_problem(project, day):
    """The refusal text for `day` as `project`'s completion date, or None when it may be
    stored: given, not in the future, not before the site was activated (its IST date).
    The A4 rules complete_project() applies, stated once for the CX-B3 writers and the
    day-one dry run. No query: reads only the row passed in, which a writer passes locked.
    A site with no activation date has no lower bound (complete_project()'s reasoning)."""
    if day is None:
        return 'Give the date the site was completed.'
    if day > timezone.localdate():
        return 'The date completed cannot be in the future.'
    if project.activated_at is not None:
        activated_on = timezone.localtime(project.activated_at).date()
        if day < activated_on:
            return (f'The date completed cannot be before the site was activated '
                    f'({activated_on:%d %b %Y}).')
    return None


def set_completion_date(locked, actor, day):
    """Store `day` as the completion date of `locked`, a Completed site that has none
    (CX-B3 P4): the day-one sites were marked Completed with no date, and the handover
    form asks for it once. The caller holds the transaction and the project row lock
    (om_residential.record_handover()), so the handover record and the site get the same
    date in one commit. The status does not move, so no ledger row; one activity line.
    Never overwrites a date: a site that has one gives it to the form instead. `actor` is
    a UserProfile. Raises ProjectStatusRefused."""
    if locked.status != PROJECT_STATUS_COMPLETED:
        raise ProjectStatusRefused(MARK_COMPLETED_FIRST)
    if locked.commissioned_at is not None:
        raise ProjectStatusRefused('This site already has its completion date. Reload the '
                                   'page.')
    problem = completion_date_problem(locked, day)
    if problem:
        raise ProjectStatusRefused(problem)
    # Race: the caller's row lock means no other writer can set or clear the date between
    # the checks above and this write; commissioned_at__isnull=True still turns a bypassed
    # lock into a reported no-op rather than an overwrite.
    updated = (Project.objects.filter(pk=locked.pk, commissioned_at__isnull=True)
               .update(commissioned_at=day))
    if updated != 1:
        raise ProjectStatusRefused('This site already has its completion date. Reload the '
                                   'page.')
    locked.commissioned_at = day
    # Inside the caller's transaction: log_activity() writes in its own savepoint, so the
    # line rolls back with the handover and a failed line never undoes it.
    log_activity(locked, actor, f'Recorded the completion date: {day:%d %b %Y} (on the '
                                f'O&M handover form).',
                 entity_type='Project', entity_id=locked.pk,
                 action_code=PROJECT_COMPLETION_DATE_RECORDED_CODE)
    return day


def mark_completed_day_one(project, user, completed_on, remark=''):
    """Mark `project` Completed for the one-time day-one command (CX-B3 P6, CX-A2 answer
    1): the sites already finished before Mark Completed existed.

    The shape of complete_project() — lock, site check, status re-checked on the locked
    row, then _write(): status, commissioned_at, ONE ledger row (from the current status,
    remark DAY_ONE_LEDGER_REMARK, so reopen and undo find it, A3) and ONE activity line —
    with three differences: the person must be an active Admin (user_can_run_day_one);
    `completed_on` may be None (no date known: "Not recorded"), and is checked like a
    typed date when given; and NOTHING IS SENT (no om_handover_ready: O&M already knows
    these sites). `remark` is the command's note for the activity line (where the date
    came from). Which sites qualify is the command's rule, re-asked under the same lock
    by the command. Returns the locked row; raises ProjectStatusRefused."""
    # P6: an active Admin only; see user_can_run_day_one for why the others are blocked.
    if not user_can_run_day_one(user):
        raise ProjectStatusRefused(DAY_ONE_NOT_ALLOWED)
    actor = user.profile
    with transaction.atomic():
        locked = _lock(project)
        _check_site(locked)
        if locked.status not in COMPLETABLE_STATUSES:
            raise ProjectStatusRefused(
                f'This site is {status_label(locked.status)}; only an Active or In '
                f'Progress site can be marked Completed.')
        if completed_on is not None:
            problem = completion_date_problem(locked, completed_on)
            if problem:
                raise ProjectStatusRefused(problem)
        log_text = 'Marked the site Completed (day-one, CX-A2 answer 1).'
        remark = (remark or '').strip()
        if remark:
            log_text = f'{log_text} {remark}'
        _write(locked, actor, PROJECT_STATUS_COMPLETED, REASON_PROJECT_COMPLETED,
               DAY_ONE_LEDGER_REMARK, log_text[:255], PROJECT_COMPLETED_DAY_ONE_CODE,
               commissioned_at=completed_on)
    return locked


# ---------------------------------------------------------------------------
# Client money received (cancel warning and the "money received: yes/no" alert)
# ---------------------------------------------------------------------------

def client_money_received(project):
    """The client money received on `project`, as a Decimal (0 when none).

    Switch on: client_money.milestone_money(), the one read of client money (ruling J2):
    Finance-confirmed receipts, plus an old record's old amount while it has no confirmed
    receipt (FR37). Two queries. Switch off: the milestones' amount_received on Received
    milestones, as every page read it before receipts. One query."""
    if receipts_live():
        # Lazy import: client_money imports receipts, which imports views lazily, and
        # views imports this module at load; importing it here keeps that chain open.
        from .client_money import milestone_money
        milestones = list(PaymentMilestone.objects.filter(project=project))
        money = milestone_money(milestones)
        total = sum((money[m.pk].confirmed for m in milestones), 0)
        total += sum((m.legacy_amount_received or 0 for m in milestones
                      if money[m.pk].old_record), 0)
        return total
    return (PaymentMilestone.objects
            .filter(project=project, status=PaymentMilestone.RECEIVED)
            .aggregate(total=Sum('amount_received'))['total']) or 0


# ---------------------------------------------------------------------------
# Warnings (P3): what is still open on the site, shown before the reason box
# ---------------------------------------------------------------------------

#: The payment request statuses that still owe a vendor money.
OPEN_PAYMENT_STATUSES = (PaymentRequest.PENDING_APPROVAL, PaymentRequest.APPROVED,
                         PaymentRequest.ON_HOLD)

WARNING_EMPTY = 'Nothing open on this site.'


def _plural(n, word, plural=None):
    return f'{n} {word if n == 1 else (plural or word + "s")}'


def _open_tasks(project):
    """Tasks still to do: not Done and not marked Not Applicable."""
    return (Task.objects.filter(phase__project=project, is_not_applicable=False)
            .exclude(status=Task.DONE))


def _dc_lines_not_received(project):
    """Lines of the site's DCs (Rejected DCs left out) not fully received. One query."""
    return (DCLineItem.objects
            .filter(challan__project=project)
            .exclude(challan__status=DeliveryChallan.REJECTED)
            .filter(Q(received_quantity__isnull=True)
                    | Q(received_quantity__lt=F('ordered_quantity')))
            .count())


def _payment_requests(project):
    """One aggregate: open requests (count, amount) and paid ones (count, amount)."""
    open_q = Q(status__in=OPEN_PAYMENT_STATUSES)
    paid_q = Q(status=PaymentRequest.CONFIRMED)
    return PaymentRequest.objects.filter(project=project).aggregate(
        open_n=Count('pk', filter=open_q), open_amount=Sum('amount', filter=open_q),
        paid_n=Count('pk', filter=paid_q), paid_amount=Sum('amount', filter=paid_q))


def cancel_warning(project):
    """The cancel modal's warning (P3, answers to the pre-flight): a dict with `title`,
    `lines` (only those with something in them), `empty` (the text when there are none)
    and `footer`. Eight queries with the receipts switch off, nine with it on; never one
    per row. Amounts use format_rupees. Shown, never stored; it blocks nothing (CX3)."""
    lines = []

    open_tasks = _open_tasks(project).count()
    if open_tasks:
        lines.append(f'{_plural(open_tasks, "open task")}. They stay as they are and can no '
                     f'longer be changed.')

    # What it fetches: the site's DCs counted by status, one row per status.
    by_status = dict(DeliveryChallan.objects.filter(project=project)
                     .values_list('status').annotate(n=Count('pk')).order_by('status'))
    lines_open = _dc_lines_not_received(project)
    if by_status or lines_open:
        statuses = ', '.join(f'{n} {s}' for s, n in by_status.items())
        lines.append(f'Material: {_plural(sum(by_status.values()), "delivery challan")} '
                     f'({statuses}); {_plural(lines_open, "line")} not fully received.')

    receipts = GoodsReceipt.objects.filter(challan__project=project).count()
    if receipts:
        lines.append(f'{_plural(receipts, "goods receipt")} recorded.')

    # What it fetches: the vendor orders that name this site, each once (an order reaches
    # a site through VendorOrderSite; pk__in keeps one row per order without DISTINCT),
    # their totals summed, and how many of them also name another site — an EXISTS inside
    # the same aggregate, so the multi-site wording costs no extra query.
    # TODO: a multi-site order's WHOLE total is counted here, not this site's share — the
    # order keeps no per-site amount. Deferred: a warning, not a figure anyone books; the
    # line says so in words when it happens (CX-B1 build answer 3).
    other_site = VendorOrderSite.objects.filter(order=OuterRef('pk')).exclude(project=project)
    orders = (VendorOrder.objects
              .filter(pk__in=VendorOrderSite.objects.filter(project=project).values('order'))
              .aggregate(n=Count('pk'), total=Sum('total_amount'),
                         shared=Count('pk', filter=Q(Exists(other_site)))))
    if orders['n']:
        shared_note = (' (whole order value; some orders cover other sites too)'
                       if orders['shared'] else '')
        lines.append(f'{_plural(orders["n"], "vendor order")} worth '
                     f'{format_rupees(orders["total"] or 0)}{shared_note}.')

    pay = _payment_requests(project)
    if pay['open_n'] or pay['paid_n']:
        lines.append(f'Payment requests: {pay["open_n"]} open '
                     f'({format_rupees(pay["open_amount"] or 0)}), {pay["paid_n"]} paid '
                     f'({format_rupees(pay["paid_amount"] or 0)}).')

    # Contractor bills still standing: rejected and withdrawn ones are not owed.
    bills = (ContractorBillDetail.objects.filter(project=project)
             .exclude(request__status__in=(APPROVAL_REJECTED, APPROVAL_WITHDRAWN))
             .aggregate(n=Count('pk'), total=Sum('amount')))
    if bills['n']:
        lines.append(f'{_plural(bills["n"], "contractor bill")} worth '
                     f'{format_rupees(bills["total"] or 0)}.')

    received = client_money_received(project)
    if received:
        lines.append(f'Client money received: {format_rupees(received)}. Finance will need '
                     f'to refund it.')

    return {
        'title': 'Before you cancel this site',
        'lines': lines,
        'empty': WARNING_EMPTY,
        'footer': ('Nothing is changed or blocked by cancelling. The CEO, Admin or the PM '
                   'side can undo it later.'),
    }


def complete_warning(project):
    """The Mark Completed modal's warning (P3), in cancel_warning()'s shape. Five queries.
    Customer Handover is left out of the open tasks: it closes with the O&M handover,
    which comes after Completed (CX9)."""
    lines = []

    # What it fetches: open tasks counted per role, Customer Handover left out, one row
    # per role.
    by_role = dict(_open_tasks(project)
                   .exclude(template_task__code=ResidentialHandover.TASK_CODE)
                   .values_list('assigned_role').annotate(n=Count('pk'))
                   .order_by('assigned_role'))
    open_tasks = sum(by_role.values())
    if open_tasks:
        roles = ', '.join(f'{role}: {n}' for role, n in by_role.items())
        lines.append(f'{_plural(open_tasks, "open task")} ({roles}). They stay open for '
                     f'closing paperwork; no new tasks or assignments.')

    # What it fetches: one aggregate over the site's milestones — how many are not
    # Received, and what the Invoiced ones were invoiced for (the agreed amount where no
    # invoice amount was recorded, as on older milestones).
    invoiced_q = Q(status=PaymentMilestone.INVOICED)
    ms = PaymentMilestone.objects.filter(project=project).aggregate(
        not_received=Count('pk', filter=~Q(status=PaymentMilestone.RECEIVED)),
        invoiced=Sum(Coalesce('invoice_amount', 'amount'), filter=invoiced_q))
    awaiting = PaymentReceipt.objects.filter(milestone__project=project,
                                             status__in=UNCONFIRMED_STATUSES).count()
    owed = []
    if ms['not_received']:
        owed.append(f'{_plural(ms["not_received"], "milestone")} not received')
    if ms['invoiced']:
        owed.append(f'{format_rupees(ms["invoiced"])} invoiced and not yet collected')
    if awaiting:
        owed.append(f'{_plural(awaiting, "receipt")} awaiting Finance confirmation')
    if owed:
        lines.append('Client money still owed: ' + '; '.join(owed) + '.')

    lines_open = _dc_lines_not_received(project)
    if lines_open:
        lines.append(f'Material: {_plural(lines_open, "delivery challan line")} not fully '
                     f'received.')

    pay = _payment_requests(project)
    if pay['open_n']:
        lines.append(f'Vendors still owed: {format_rupees(pay["open_amount"] or 0)}.')

    return {
        'title': 'Before you mark this site Completed',
        'lines': lines,
        'empty': WARNING_EMPTY,
        'footer': 'Nothing is blocked. O&M will be told the site is ready for handover.',
    }


# ---------------------------------------------------------------------------
# Notifications (A6). Called by the writers inside their transaction; notify() sends after
# commit. No rupee amount in any text: cancel says only "money received: yes/no".
# ---------------------------------------------------------------------------

def _never_raises(func):
    """An alert never undoes the move that fired it (receipt_alerts precedent). The body
    runs in a savepoint, so a fault rolls back only the alert (its scheduled send
    included: Django discards a rolled-back savepoint's on_commit callbacks) and is
    logged; the writer's transaction goes on and commits."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            with transaction.atomic():
                func(*args, **kwargs)
        except Exception:
            logger.exception('project_status: %s failed', func.__name__)
    return wrapper


def _site_label(project):
    if project.customer_name:
        return f'{project.project_id} ({project.customer_name})'
    return project.project_id


def _link(project):
    return reverse('project_overview', args=[project.project_id])


def _site_bd(project):
    """The site's BD as a list, while still an active BD (F1's rule for every recipient)."""
    return [project.bd] if profile_is_active_bd(project.bd) else []


def _finance_heads_or_finance():
    """A6: every active Finance Head; when there is none, every active Finance user."""
    heads = list(active_finance_heads().select_related('user'))
    return heads or list(active_finance_users().select_related('user'))


def _cancel_people(project):
    """A6: the CEOs, the Finance Heads (or Finance), the site's BD and the PM side.
    notify() drops the actor and anyone inactive, and de-duplicates."""
    return (list(active_ceos().select_related('user')) + _finance_heads_or_finance()
            + _site_bd(project) + active_pm_side_profiles(project))


@_never_raises
def _alert_cancelled(project, actor, reason, from_status, money_received):
    notify(EVENT_CANCELLED, recipients=_cancel_people(project), actor=actor,
           related_project=project, link=_link(project),
           values={'site_label': _site_label(project), 'actor_name': display_name(actor),
                   'reason': reason, 'from_status': status_label(from_status),
                   'money_received': 'yes' if money_received else 'no'})


@_never_raises
def _alert_cancel_undone(project, actor, reason):
    notify(EVENT_CANCEL_UNDONE, recipients=_cancel_people(project), actor=actor,
           related_project=project, link=_link(project),
           values={'site_label': _site_label(project), 'actor_name': display_name(actor),
                   'reason': reason, 'to_status': status_label(project.status)})


@_never_raises
def _alert_om_handover_ready(project, actor, completed_on, remark):
    notify(EVENT_OM_HANDOVER_READY, recipients=list(active_om_heads().select_related('user')),
           actor=actor, related_project=project, link=_link(project),
           values={'site_label': _site_label(project), 'actor_name': display_name(actor),
                   'completed_on': f'{completed_on:%d %b %Y}',
                   'remark_line': f'Remark: {remark}' if remark else ''})


@_never_raises
def _alert_reopened(project, actor, reason):
    people = (list(active_om_heads().select_related('user'))
              + list(active_ceos().select_related('user'))
              + active_pm_side_profiles(project) + _site_bd(project))
    notify(EVENT_REOPENED, recipients=people, actor=actor, related_project=project,
           link=_link(project),
           values={'site_label': _site_label(project), 'actor_name': display_name(actor),
                   'reason': reason, 'to_status': status_label(project.status)})
