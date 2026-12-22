"""
BOS-B1: "All BOS delivered" — SCM's confirmation, and the BOS task rule it feeds.

BOS arrives in many parts, so a challan received in full never proves the kit is
complete; only SCM knows. On RESCO (stored OPEX) and CAPEX sites the BOS delivery task is
therefore Done only while SCM's confirmation stands (rulings BT8, BT9).

ONE RULE, HERE. bos_state() is the only place the BOS task's state is worked out.
design_views.sync_delivery_mirrors() calls it for the BOS bucket and still writes the
task through the single mirror writer; nothing in this module writes a Task. The Material
Status box does not work it out again: it reads the task (bos_material_status).

THE ONLY WRITER of BOSDeliveryConfirmation: confirm_bos_delivery() and
undo_bos_delivery(). Each re-derives the task in the same transaction.

THE LOCK is the site's BOS task row (lock_bos_task). Every path that decides the BOS
state takes it first and reads the lines and the confirmation after it, so two receipts,
or a receipt and a confirmation, run one after the other and the later one sees what the
earlier one committed. Not the project row: a goods receipt already holds this task when
its activity line takes a key-share lock on the project, so taking the project first here
could deadlock with it.
"""

import hashlib
from collections import namedtuple

from django.db import IntegrityError, transaction
from django.db.models import Exists, F, Max, OuterRef, Q, Subquery
from django.utils import timezone

from .models import (
    BOS_KIND_ALL, BOSDeliveryConfirmation, DC_CATEGORY_TO_MIRROR_CODE, DCLineItem,
    GoodsReceiptLine, Project, Task, _dc_item_severity, log_activity,
)
from .permissions import PROJECT_STATUS_CANCELLED, user_can_confirm_bos_delivery

BOS_MIRROR_CODE = DC_CATEGORY_TO_MIRROR_CODE[DCLineItem.BOS]
#: Every challan category that feeds the BOS task (one today; the map may gain more).
BOS_CATEGORIES = [category for category, code in DC_CATEGORY_TO_MIRROR_CODE.items()
                  if code == BOS_MIRROR_CODE]
#: The site types that have a BOS delivery task (C1). 'OPEX' is shown as RESCO.
BOS_PROJECT_TYPES = ('OPEX', 'CAPEX')

#: The note and the undo reason, after trimming (C2, C3).
TEXT_MIN = 10

NOTE_TOO_SHORT = f'Write a note of at least {TEXT_MIN} characters.'
REASON_TOO_SHORT = f'Give a reason of at least {TEXT_MIN} characters.'
NOT_ALLOWED = 'Only SCM can confirm or undo the BOS delivery.'
WRONG_TYPE = 'BOS delivery is confirmed on RESCO and CAPEX sites only.'
NOT_ACTIVATED = 'BOS delivery can be confirmed once the site is activated.'
SITE_CANCELLED = 'This site is cancelled, so its BOS confirmation cannot be changed.'
NO_BOS_LINES = 'There is no BOS line on any challan of this site yet.'
ALREADY_CONFIRMED = 'All BOS is already confirmed as delivered on this site.'
FIGURES_CHANGED = 'Receipts changed, please check again.'
NOT_STANDING = 'This confirmation is no longer standing. Nothing was changed.'

#: One BOS challan line, as every function below reads it.
BosLine = namedtuple('BosLine', 'pk received ordered damaged challan_id dc_number '
                                'description unit grn_date')


class BosDeliveryRefused(Exception):
    """A rule refused a confirmation or an undo. `str(exc)` is the message to show;
    nothing was written."""


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def bos_lines(project):
    """Every BOS line on every challan of `project`, oldest challan first. Any challan
    status, Rejected included, as sync_delivery_mirrors() reads them. One query."""
    return [BosLine(*row) for row in
            DCLineItem.objects
            .filter(challan__project=project, boq_category__in=BOS_CATEGORIES)
            .order_by('challan__dc_date', 'challan_id', 'pk')
            .values_list('pk', 'received_quantity', 'ordered_quantity', 'damaged_quantity',
                         'challan_id', 'challan__dc_number', 'item_description', 'unit',
                         'grn_date')]


def bos_mirror_task(project):
    """The site's BOS delivery task, or None. As design_views' own lookups: only RESCO and
    CAPEX templates have this mirror code, so a Residential or Draft site gives None."""
    return (Task.objects.filter(phase__project=project, is_mirror=True,
                                template_task__code=BOS_MIRROR_CODE).first())


def standing_confirmation(project):
    """The site's standing "all BOS delivered" row with its person joined, or None."""
    return (BOSDeliveryConfirmation.objects
            .filter(project=project, kind=BOS_KIND_ALL, undone_at__isnull=True)
            .select_related('confirmed_by__user').first())


def _is_full(line):
    """Received in full and undamaged: the challan rule's own 'green'."""
    return _dc_item_severity(line.received, line.ordered, line.damaged) == 'green'


def _is_accepted(line, confirmation):
    """True while `line` is no worse than SCM saw it when confirming: received not lower,
    damaged not higher (ruling Q2). A line SCM did not see is never accepted, so one that
    arrives short later puts the task back to In Progress."""
    seen = confirmation.accepted_by_line().get(line.pk)
    if seen is None or line.received is None:
        return False
    received, damaged = seen
    return line.received >= received and line.damaged <= damaged


def bos_state(project, lines):
    """THE RULE (C1, Q2): the BOS task's status for a RESCO or CAPEX site.

        no BOS line                                         Not Started
        SCM's confirmation stands, and every line is
        received in full or accepted by it                  Done
        everything else                                     In Progress

    `lines` need only pk, received, ordered and damaged. The confirmation is read (one
    query) only when every line is recorded; before that the answer is In Progress
    whatever SCM said.
    """
    if not lines:
        return Task.NOT_STARTED
    if any(line.received is None for line in lines):
        return Task.IN_PROGRESS
    confirmation = standing_confirmation(project)
    if confirmation is None:
        return Task.IN_PROGRESS
    settled = all(_is_full(line) or _is_accepted(line, confirmation) for line in lines)
    return Task.DONE if settled else Task.IN_PROGRESS


def bos_material_status(project):
    """The BOS row of the project page's Material Status box (C10, Q1), or None when the
    site is not RESCO or CAPEX and the caller's old rule applies.

    READ FROM THE TASK, not worked out again, so the box and the task cannot disagree —
    a task that was Done before BOS-B1 included, which stays Done until the site's next
    receipt. Only a site with no BOS task yet (a challan before activation) asks the rule.
    """
    if project.project_type not in BOS_PROJECT_TYPES:
        return None
    # The task's saved status (None: no such task) and whether any BOS line exists, in ONE
    # query, so a site with neither costs the project page no more than it did before.
    state, has_lines = (Project.objects.filter(pk=project.pk).values_list(
        Subquery(Task.objects.filter(phase__project=OuterRef('pk'), is_mirror=True,
                                     template_task__code=BOS_MIRROR_CODE)
                 .values('status')[:1]),
        Exists(DCLineItem.objects.filter(challan__project=OuterRef('pk'),
                                         boq_category__in=BOS_CATEGORIES))).get())
    if state is None:
        state = bos_state(project, bos_lines(project)) if has_lines else Task.NOT_STARTED
    return {Task.DONE: 'Received', Task.NOT_STARTED: 'Pending'}.get(state, 'In Progress')


def last_received_dates(project_ids):
    """{project pk: date BOS material last arrived} for the sites that have one.

    From the goods receipts: the latest one that RAISED a BOS line's received quantity.
    Not DCLineItem.grn_date, which a later correction of the damage or the notes also
    moves. A line recorded before goods receipts existed has only grn_date, so a site with
    no such receipt falls back to it. Two queries.
    """
    dates = dict(
        DCLineItem.objects
        .filter(challan__project_id__in=project_ids, boq_category__in=BOS_CATEGORIES,
                received_quantity__gt=0, grn_date__isnull=False)
        .values_list('challan__project_id').annotate(d=Max('grn_date')).order_by())
    dates.update(
        GoodsReceiptLine.objects
        .filter(Q(received_before__isnull=True) | Q(received_after__gt=F('received_before')),
                dc_line__challan__project_id__in=project_ids,
                dc_line__boq_category__in=BOS_CATEGORIES, received_after__gt=0)
        .values_list('dc_line__challan__project_id')
        .annotate(d=Max('receipt__receipt_date')).order_by())
    return dates


def figures_token(lines):
    """A fingerprint of every BOS line's figures. The page posts back the one it was drawn
    with; a different one means a receipt, a correction or a new line came in since."""
    text = ';'.join(f'{line.pk}:{line.received}:{line.damaged}:{line.ordered}'
                    for line in sorted(lines))
    return hashlib.sha256(text.encode()).hexdigest()


def _challan_numbers(lines):
    """The challans of `lines` as (id, number), each once, in order."""
    return list(dict.fromkeys((line.challan_id, line.dc_number) for line in lines))


def bos_card_context(task, project, user):
    """The "All BOS delivered" card on the BOS task page, or None for any other task.

    `stage` picks the text: 'none' no BOS line; 'waiting' some line has no receipt;
    'ready' every line recorded, no confirmation; 'confirmed' the confirmation covers
    every line; 'recheck' it stands, but a line came in later that it does not cover.
    `problem_lines` are the short or damaged lines SCM must see before confirming.
    """
    if (not task.is_mirror or task.template_task_id is None
            or task.template_task.code != BOS_MIRROR_CODE):
        return None
    lines = bos_lines(project)
    # Every confirmation ever made on the site, newest first; the standing one is in it.
    history = list(BOSDeliveryConfirmation.objects
                   .filter(project=project, kind=BOS_KIND_ALL)
                   .select_related('confirmed_by__user', 'undone_by__user'))
    standing = next((row for row in history if row.undone_at is None), None)
    waiting = [line for line in lines if line.received is None]
    problems = [line for line in lines if line.received is not None and not _is_full(line)]
    accepted = [line for line in problems if standing and _is_accepted(line, standing)]
    not_accepted = [line for line in problems if line not in accepted]
    if not lines:
        stage = 'none'
    elif standing is None:
        stage = 'waiting' if waiting else 'ready'
    else:
        stage = 'recheck' if waiting or not_accepted else 'confirmed'
    # SCM only, and never on a cancelled site (ruling Q4); the writers ask both again.
    can_act = (user_can_confirm_bos_delivery(user, project)
               and project.status != PROJECT_STATUS_CANCELLED)
    return {
        'stage':            stage,
        'can_act':          can_act,
        'waiting_challans': _challan_numbers(waiting),
        'problem_lines':    not_accepted,
        'accepted_lines':   accepted,
        'token':            figures_token(lines),
        'standing':         standing,
        'past':             [row for row in history if row.undone_at is not None],
        'last_received':    last_received_dates([project.pk]).get(project.pk),
        # Done from before BOS-B1, with nobody's confirmation behind it (C5).
        'done_unconfirmed': task.status == Task.DONE and standing is None,
        'text_min':         TEXT_MIN,
    }


# ---------------------------------------------------------------------------
# The lock and the two writers
# ---------------------------------------------------------------------------

def lock_bos_task(task):
    """The BOS task re-read under a row lock held to the end of the caller's transaction;
    Postgres refuses the call outside one. Take it BEFORE reading lines or confirmation.

    RACE (BOS-B1): two receipts on different challans of one site, or a receipt and a
    confirmation. Each would otherwise read the site without the other's uncommitted
    change and leave the task wrong until the next event. `no_key` because nothing here
    changes the task's key, so rows that only point at the task (comments, attachments)
    are not held up. A no-op on SQLite.
    """
    return (Task.objects.select_for_update(of=('self',), no_key=True)
            .select_related('template_task').get(pk=task.pk))


def _lock_site(project, user):
    """What both writers ask first, inside their transaction: returns the project re-read
    after the BOS task is locked, or raises BosDeliveryRefused."""
    if project.project_type not in BOS_PROJECT_TYPES:
        raise BosDeliveryRefused(WRONG_TYPE)
    task = bos_mirror_task(project)
    if task is None:
        raise BosDeliveryRefused(NOT_ACTIVATED)
    lock_bos_task(task)
    fresh = Project.objects.get(pk=project.pk)
    # SCM only: they alone know what was ordered and what is still to come. Asked again
    # here because the role or the login may have changed since the page was opened.
    if not user_can_confirm_bos_delivery(user, fresh):
        raise BosDeliveryRefused(NOT_ALLOWED)
    if fresh.status == PROJECT_STATUS_CANCELLED:
        raise BosDeliveryRefused(SITE_CANCELLED)
    return fresh


def _rederive(project):
    # Imported inside the function to avoid a circular import: design_views imports this
    # module for bos_state() and lock_bos_task().
    from .design_views import sync_delivery_mirrors
    sync_delivery_mirrors(project)


def confirm_bos_delivery(project, user, note, seen_token):
    """Record that all BOS is delivered on `project` and re-derive its BOS task (C2, C6).

    Refused without a note, while any BOS line has no receipt, when a confirmation already
    stands, and when the lines are no longer what the page showed (`seen_token`). Short
    and damaged lines are accepted as they are now, each stored with its figures (Q2).
    Returns the new row; raises BosDeliveryRefused with nothing written."""
    note = (note or '').strip()
    if len(note) < TEXT_MIN:
        raise BosDeliveryRefused(NOTE_TOO_SHORT)
    actor = user.profile
    with transaction.atomic():
        site = _lock_site(project, user)
        if standing_confirmation(site) is not None:
            raise BosDeliveryRefused(ALREADY_CONFIRMED)
        lines = bos_lines(site)
        if not lines:
            raise BosDeliveryRefused(NO_BOS_LINES)
        waiting = _challan_numbers([line for line in lines if line.received is None])
        if waiting:
            raise BosDeliveryRefused('No receipt recorded yet on: '
                                     + ', '.join(number for _pk, number in waiting) + '.')
        if seen_token != figures_token(lines):
            raise BosDeliveryRefused(FIGURES_CHANGED)
        try:
            # A savepoint, so the constraint's refusal leaves this transaction usable.
            with transaction.atomic():
                row = BOSDeliveryConfirmation.objects.create(
                    project=site, note=note, confirmed_by=actor,
                    accepted_lines=[
                        {'line': line.pk, 'received': str(line.received),
                         'damaged': line.damaged}
                        for line in lines if not _is_full(line)])
        except IntegrityError:
            # uniq_bos_confirmation_standing: reachable only if the lock was bypassed.
            raise BosDeliveryRefused(ALREADY_CONFIRMED)
        _rederive(site)
        log_activity(site, actor, f'Confirmed all BOS delivered: {note}',
                     entity_type='BOSDeliveryConfirmation', entity_id=row.pk,
                     action_code='bos_delivery_confirmed')
    return row


def undo_bos_delivery(project, user, confirmation_pk, reason):
    """Undo `project`'s standing confirmation `confirmation_pk` with a reason and re-derive
    the BOS task (C3, C6). The row stays, stamped with who, when and why. Raises
    BosDeliveryRefused with nothing written."""
    reason = (reason or '').strip()
    if len(reason) < TEXT_MIN:
        raise BosDeliveryRefused(REASON_TOO_SHORT)
    actor = user.profile
    with transaction.atomic():
        site = _lock_site(project, user)
        # RACE: two people undoing at once, or an old page undoing a row already undone.
        # The filter names the site and the still-standing state, so only the first write
        # matches; the second updates nothing and is refused.
        changed = (BOSDeliveryConfirmation.objects
                   .filter(pk=confirmation_pk, project=site, kind=BOS_KIND_ALL,
                           undone_at__isnull=True)
                   .update(undone_at=timezone.now(), undone_by=actor, undo_reason=reason))
        if not changed:
            raise BosDeliveryRefused(NOT_STANDING)
        _rederive(site)
        log_activity(site, actor, f'Undid the BOS delivery confirmation: {reason}',
                     entity_type='BOSDeliveryConfirmation', entity_id=confirmation_pk,
                     action_code='bos_delivery_undone')
