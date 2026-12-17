"""
O&M Residential — OM-R-B1 (docs/om-residential-rulings.md RR-2 to RR-4).

A Residential site's handover to its customer is a ResidentialHandover record: typed
commissioning and net-meter dates, the net-meter document, the customer's sign-off and
the AMC type. The record DRIVES the site's Customer Handover task (RR-2): recording it
moves the task to Done through views._apply_task_status_change(from_handover=True), and
withdrawing it moves the task back to In Progress through this module's own writer. The
human status path refuses that task to and from Done for everyone (views rung 0c), and
marking it Not Applicable (task_set_not_applicable), so the task and the record cannot
disagree.

BACKFILL (RR-3) is the same form, pre-filled: on a site with no active record the
net-meter date starts from the Meter Installation by DISCOM task's completed_at (the IST
day someone clicked Done), labelled as such. A person must submit; no command writes
records. The row remembers whether each date was submitted unchanged from that pre-fill
(commissioning_date_prefilled / net_meter_date_prefilled).

CX-B3: A HANDOVER NEEDS A COMPLETED SITE (P3, CX9), and the commissioning date IS the
site's completion date (P4, CX-A2 answer 2). The form shows the site's date read only;
a site with none (a day-one site) is asked for it once, typed and never pre-filled
(answer Q5), and record_handover() stores it on the site through
project_status.set_completion_date() in the same transaction. New records therefore have
commissioning_date_prefilled False; only records made before CX-B3 (043) can be True.

THE ONLY WRITERS of ResidentialHandover: record_handover() and withdraw_handover().

BOTH FILES ARE PRIVATE (go-ahead answer 8): the delivery bucket under
handover/<project pk>/<uuid>.<ext>, the challan documents' checks, a link signed per
click (handover_file). Nothing lists, cleans up or expires objects in that bucket by
prefix (checked 4 Dec: the only prefix-lister, delete_video_proto, refuses the delivery
bucket and touches video-proto/ only).

NO NOTIFICATIONS of its own in B1 (B1-P6); the existing M3 "Invoice due" alert still fires
when recording completes the task (answer 2), and is sent at most once per site.

A separate module from views.py, as cod_views.py is: its own screens and URLs. It imports
views (for _active_project and the status helper), so views imports it lazily.
"""

import logging
import uuid
from dataclasses import dataclass

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import F
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html

from .decorators import login_required
from .delivery_storage import DeliveryStorageError, delivery_bucket, validate_dc_document
from .design_storage import DesignStorageError, _client, get_design_file_url
from .forms import ResidentialHandoverForm
from .models import (
    REASON_HANDOVER_WITHDRAWN, Project, ResidentialHandover, Task, UserProfile, log_activity,
)
from .permissions import (
    COMPLETABLE_STATUSES, om_residential_candidates_q, user_can_edit_om_targets,
    user_can_record_residential_handover,
    user_can_view_om_residential, user_can_view_project,
    user_can_withdraw_residential_handover,
)
from .om_equipment import equipment_count_parts, equipment_counts
from .om_tickets import open_ticket_counts, ticket_card_context
from .om_schedules import schedule_card_context
from .project_status import (MARK_COMPLETED_FIRST, ProjectStatusRefused,
                             set_completion_date, status_label)
from .punch_points import open_punch_points_for_project
from .scheduling import schedule_site_safely, status_change_reschedules
from .site_pm import refuse_site_view_404
from .utils import record_transition
from .views import _TASK_STATUS_APPLIED, _active_project, _apply_task_status_change

logger = logging.getLogger(__name__)

# The Residential template codes the form reads (RR-3 pre-fill, B1-P2 warnings).
PLANT_COMMISSIONING_CODE = 'PLANT_COMMISSIONING'
METER_INSTALLATION_CODE = 'METER_INSTALLATION_BY_DISCOM'

#: The first path segment for every handover file in the delivery bucket. Challan files
#: start with a project pk, receipt proofs with 'receipt_proofs' and tender documents with
#: 'program', and every path ends in a fresh uuid4, so the kinds cannot collide.
HANDOVER_PATH_PREFIX = 'handover'

#: How long a signed link works: minted on click, so it only has to survive the redirect.
#: The same 300 seconds as challan documents, receipt proofs and tender documents.
HANDOVER_LINK_SECONDS = 300

#: The two files on a record, as the file URL names them -> the row's field prefix.
HANDOVER_FILES = {
    'net-meter':    'net_meter_document',
    'signed-sheet': 'customer_signed_sheet',
}

#: ActivityLog action codes (RPT-C1: every write is coded).
CODE_RECORDED = 'residential_handover_recorded'
CODE_WITHDRAWN = 'residential_handover_withdrawn'

PREFILL_LABEL = 'date marked Done, not a confirmed date'

HANDOVER_RESIDENTIAL_ONLY = 'A handover is recorded on Residential sites only.'
HANDOVER_ALREADY_RECORDED = ('This site already has a handover on record. Withdraw it '
                             'first to record a different one.')
HANDOVER_TASK_NA = ('Customer Handover is marked Not Applicable on this site, so there is '
                    'no handover to record. Un-mark the task first if the handover does '
                    'apply.')
HANDOVER_STORAGE_OFF = ('Handover files cannot be stored right now: the private delivery '
                        'bucket is not configured. Nothing was saved.')
HANDOVER_STORAGE_NOT_READY = ('A handover cannot be recorded yet: the private store for '
                              'handover files is not configured.')
PC_NOT_DONE_WARNING = 'Plant Commissioning is not marked Done on this site.'
METER_NOT_DONE_WARNING = 'Meter Installation by DISCOM is not marked Done on this site.'


class HandoverRefused(Exception):
    """A rule refused recording or withdrawing. str(exc) is the user-facing message;
    `open_points` lists the punch points behind a B1-P2 refusal, for the page to name."""

    def __init__(self, message, open_points=None):
        super().__init__(message)
        self.open_points = open_points or []


# ---------------------------------------------------------------------------
# Storage — the receipt_storage.py pattern, its own prefix
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class StoredFile:
    """Where one handover file was stored — the row's *_name / *_bucket / *_path."""
    bucket: str
    path: str
    name: str


def _handover_path(project_pk, filename):
    """handover/<project pk>/<uuid4 hex>.<ext>. Only the extension of the uploaded name
    reaches the path — validate_dc_document has already limited it to pdf, jpg, jpeg or
    png — so user-supplied text cannot choose the storage location."""
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in (filename or '') else ''
    suffix = f'.{ext}' if ext else ''
    return f'{HANDOVER_PATH_PREFIX}/{project_pk}/{uuid.uuid4().hex}{suffix}'


def store_handover_file(project, upload):
    """Store one already-validated handover file (ResidentialHandoverForm ran
    validate_dc_document) in the private delivery bucket. Returns a StoredFile; never a
    URL. Raises DeliveryStorageError — whose str() is the message for the person — when
    the bucket is not configured, the file cannot be read, or the upload fails.

    The object's content type is the CHECKED type validate_dc_document() returns for the
    extension whose leading bytes it matched (application/pdf, image/jpeg, image/png),
    never the type the browser claimed. A browser may claim application/octet-stream or
    nothing (validate_dc_document accepts both), and an object stored under that claim
    downloads instead of opening when its signed link is clicked. upload_dc_document()
    stores the checked type for the same reason."""
    bucket = delivery_bucket()
    if not bucket:
        raise DeliveryStorageError(HANDOVER_STORAGE_OFF)
    # Asked again here, not carried over from the form: it is a few bytes' read, and it
    # keeps this function correct for a caller that did not go through the form.
    content_type = validate_dc_document(upload)
    path = _handover_path(project.pk, upload.name)
    try:
        upload.seek(0)
        payload = upload.read()
    except Exception:
        raise DeliveryStorageError(f'{upload.name}: the file could not be read.')
    try:
        _client().storage.from_(bucket).upload(
            path=path, file=payload, file_options={'content-type': content_type})
    except DesignStorageError as exc:
        # _client() raises this when SUPABASE_URL / SUPABASE_KEY are unset; its message
        # carries nothing secret.
        raise DeliveryStorageError(str(exc))
    except Exception as exc:
        logger.error('Handover file upload failed — %s', exc)
        raise DeliveryStorageError(f'Upload to storage failed: {type(exc).__name__}. '
                                   f'Nothing was saved.')
    return StoredFile(bucket=bucket, path=path, name=upload.name)


def discard_handover_file(stored):
    """Remove an object store_handover_file() stored whose record was then refused or
    rolled back. Refuses anything a ResidentialHandover row records (a recorded file is
    evidence), anything outside the delivery bucket, and anything outside handover/.
    Never raises: a failed cleanup leaves a logged orphan, never a failed request."""
    if stored is None:
        return False
    bucket, path = stored.bucket, stored.path
    if (not bucket or not path or bucket != delivery_bucket()
            or not path.startswith(f'{HANDOVER_PATH_PREFIX}/')):
        return False
    recorded = (ResidentialHandover.objects.filter(net_meter_document_bucket=bucket,
                                                   net_meter_document_path=path).exists()
                or ResidentialHandover.objects.filter(customer_signed_sheet_bucket=bucket,
                                                      customer_signed_sheet_path=path).exists())
    if recorded:
        return False
    try:
        _client().storage.from_(bucket).remove([path])
        return True
    except Exception as exc:
        logger.error('Handover file cleanup failed for %s/%s — %s', bucket, path, exc)
        return False


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def handover_task(project):
    """The site's Customer Handover task, found by template code (RR-2), or None — an old
    template without one is allowed a record that drives nothing (edge case)."""
    return (Task.objects
            .filter(phase__project=project, template_task__code=ResidentialHandover.TASK_CODE)
            .first())


def _is_handover_task(task):
    """True if `task` carries the CUSTOMER_HANDOVER template code. One query; asked only
    after the caller's free name test has matched."""
    return Task.objects.filter(pk=task.pk,
                               template_task__code=ResidentialHandover.TASK_CODE).exists()


def active_handover(project):
    """The site's active ResidentialHandover with its recorder joined, or None."""
    return (ResidentialHandover.objects
            .filter(project=project, withdrawn_at__isnull=True)
            .select_related('recorded_by__user')
            .first())


def _form_url(project):
    return reverse('om_handover_record', args=[project.project_id])


def _card_url(project):
    return reverse('project_overview', args=[project.project_id]) + '#handover-card'


def handover_task_refusal(task, project):
    """views rung 0c's message for a hand move of `task` to or out of Done, or None when
    `task` is not the site's Customer Handover task (a same-named task without the code
    is not driven by the record). The message links to where the move can be made."""
    if not _is_handover_task(task):
        return None
    if task.status == Task.DONE:
        if ResidentialHandover.objects.filter(project=project,
                                              withdrawn_at__isnull=True).exists():
            return format_html(
                "'{}' is Done because the handover is recorded. To reopen it, withdraw the "
                "handover on the <a href=\"{}\">Handover &amp; AMC card</a>. No change was "
                "made.", task.task_name, _card_url(project))
        # B1-P4: Done before B1, with no record. It stays Done; the record is the way on.
        return format_html(
            "'{}' follows the handover record and cannot be moved by hand. "
            "<a href=\"{}\">Record the handover</a> for this site. No change was made.",
            task.task_name, _form_url(project))
    return format_html(
        "'{}' is completed by recording the handover. <a href=\"{}\">Open the handover "
        "form</a>. No change was made.", task.task_name, _form_url(project))


def handover_na_refusal(task, project):
    """task_set_not_applicable's message for marking `task` Not Applicable (answer 5), or
    None when `task` is not the site's Customer Handover task."""
    if not _is_handover_task(task):
        return None
    return (f"'{task.task_name}' follows the handover record and cannot be marked Not "
            f"Applicable. No change was made.")


def _prior_task_states(project):
    """{template code: (status, completed_at)} for the two tasks the form reads (RR-3,
    B1-P2), in one query. A site without one of them simply lacks the key."""
    return {
        code: (status, completed_at)
        for code, status, completed_at in Task.objects.filter(
            phase__project=project,
            template_task__code__in=(PLANT_COMMISSIONING_CODE, METER_INSTALLATION_CODE),
        ).values_list('template_task__code', 'status', 'completed_at')
    }


def handover_prefill(states):
    """RR-3: the pre-filled dates — the IST day each task was clicked Done — or None when
    the task is not Done or has no completed_at (edge case: blank, no label)."""
    def day(code):
        status, completed_at = states.get(code, (None, None))
        if status == Task.DONE and completed_at is not None:
            return timezone.localdate(completed_at)
        return None
    return {'commissioning_date': day(PLANT_COMMISSIONING_CODE),
            'net_meter_date': day(METER_INSTALLATION_CODE)}


def handover_warnings(states):
    """B1-P2: warn, never block, when Plant Commissioning or Meter Installation by DISCOM
    is not Done. Silent for a task the site does not have."""
    warnings = []
    if PLANT_COMMISSIONING_CODE in states and states[PLANT_COMMISSIONING_CODE][0] != Task.DONE:
        warnings.append(PC_NOT_DONE_WARNING)
    if METER_INSTALLATION_CODE in states and states[METER_INSTALLATION_CODE][0] != Task.DONE:
        warnings.append(METER_NOT_DONE_WARNING)
    return warnings


def _open_point_rows(project):
    """B1-P2's open punch points as the refusal names them, oldest first. Reads
    open_punch_points_for_project() and nothing else — the one definition (CL-2)."""
    return [
        {'task': point.task.task_name, 'reason': point.reason, 'raised_at': point.created_at}
        for point in open_punch_points_for_project(project)
    ]


def record_refusal(project):
    """Raise HandoverRefused if a handover cannot be recorded on `project` now (B1-P2):
    not Residential or deleted, not Completed (CX-B3 P3), a handover already on record,
    the Customer Handover task Not Applicable, or open punch points. Asked by the screen
    before anything is uploaded, and again by record_handover() under its lock."""
    if project.project_type != 'Residential' or project.is_deleted:
        raise HandoverRefused(HANDOVER_RESIDENTIAL_ONLY)
    # CX-B3 P3 (CX9): Completed comes BEFORE the handover, so any other status — Active,
    # In Progress, On Hold, Cancelled — is refused, naming what to do.
    if project.status not in Project.OM_SITE_STATUSES:
        raise HandoverRefused(f'This site is {status_label(project.status)}. '
                              f'{MARK_COMPLETED_FIRST}')
    if ResidentialHandover.objects.filter(project=project, withdrawn_at__isnull=True).exists():
        raise HandoverRefused(HANDOVER_ALREADY_RECORDED)
    task = handover_task(project)
    if task is not None and task.is_not_applicable:
        raise HandoverRefused(HANDOVER_TASK_NA)
    rows = _open_point_rows(project)
    if rows:
        count = len(rows)
        raise HandoverRefused(
            f"A handover cannot be recorded while {count} punch point"
            f"{'s are' if count != 1 else ' is'} open on this site.", open_points=rows)


def handover_card_context(project, user):
    """Context for the Handover & AMC card on project_overview. Residential only: on any
    other site the card is not drawn and no query is spent.

    Every viewer of the site sees the state and the record, and may open both files
    through handover_file (signed at the click). Record / Withdraw are drawn per the
    permission helpers.

    QUERY BUDGET (the overview's query counts are pinned in tests_site_bd,
    tests_milestone_invoice and tests_readers_follow_receipts). A Draft site gets no card
    and spends nothing: it has no tasks yet and record_refusal() refuses it. Otherwise:
    the history, then ONE task query for Customer Handover, Plant Commissioning and Meter
    Installation together (the card's state and the B1-P2 warnings), then the permission
    only when a button or the CX-B3 "Mark this site Completed first" line could be drawn
    (a Completed, Active or In Progress site with nothing recorded, or an active record to
    withdraw), and the open punch point count only for a viewer who may record.
    OM-R-B2 (T5) adds ONE grouped query for the equipment count line, for every viewer.
    OM-R-B3a (T4) adds the ticket line for those who may read the site's tickets: ONE
    aggregate query for them, none for anyone else (om_tickets.ticket_card_context).
    """
    if project.project_type != 'Residential' or project.status == 'Draft':
        return {'show_handover_card': False}
    history = list(
        ResidentialHandover.objects.filter(project=project)
        .select_related('recorded_by__user', 'withdrawn_by__user')
        .order_by('-recorded_at', '-pk'))
    active = next((row for row in history if row.withdrawn_at is None), None)
    # The three Residential tasks the card reads, by template code, in one query; `code`
    # is annotated so each row says which it is without joining again.
    tasks = {t.code: t for t in Task.objects.filter(
        phase__project=project,
        template_task__code__in=(ResidentialHandover.TASK_CODE, PLANT_COMMISSIONING_CODE,
                                 METER_INSTALLATION_CODE),
    ).annotate(code=F('template_task__code')).order_by('pk')}
    task = tasks.get(ResidentialHandover.TASK_CODE)
    # CX-B3 P3: a record is possible on a Completed site. On an Active or In Progress site
    # the same people are told to mark it Completed first, so the permission is asked on
    # those too (the query count an Active site spent before CX-B3 is unchanged).
    nothing_recorded = active is None and not (task is not None and task.is_not_applicable)
    record_possible = nothing_recorded and project.status in Project.OM_SITE_STATUSES
    record_asked = record_possible or (nothing_recorded
                                       and project.status in COMPLETABLE_STATUSES)
    # At most one permission call per page: record is asked only while a record is
    # possible (or waits on Completed), withdraw only while one is active, and the two
    # never hold together.
    record_allowed = record_asked and user_can_record_residential_handover(user, project)
    may_record = record_allowed and record_possible
    needs_completion = record_allowed and not record_possible
    may_withdraw = active is not None and user_can_withdraw_residential_handover(user, project)
    warnings, open_points = [], 0
    if may_record:
        warnings = handover_warnings({code: (t.status, t.completed_at)
                                      for code, t in tasks.items()
                                      if code != ResidentialHandover.TASK_CODE})
        open_points = open_punch_points_for_project(project).count()
    # OM-R-B2 (T5): the equipment count line — ONE grouped query, the card's only B2 cost.
    equipment_parts = equipment_count_parts(equipment_counts(project))
    # OM-R-B3a (T4): the ticket line. Whoever may record or withdraw the handover is O&M
    # ticket staff on this site (the same people: Admin, the O&M head, the site's managers
    # — tests_om_r_b3a pins it), so when one of those answers was computed above it is
    # passed on and the reader check costs no second coordinator lookup.
    if record_asked:
        ticket_staff = record_allowed
    elif active is not None:
        ticket_staff = may_withdraw
    else:
        ticket_staff = None
    ticket_context = ticket_card_context(project, user, is_staff=ticket_staff)
    # OM-R-B6a (answer Q1): the maintenance line — no query without an AMC, ONE aggregate
    # for readers of the plan on an AMC site, reusing ticket_staff as is_staff.
    schedule_context = schedule_card_context(project, user, active, is_staff=ticket_staff)
    if active is not None:
        state = 'recorded'
    elif task is not None and task.status == Task.DONE:
        state = 'done_not_recorded'
    else:
        state = 'not_recorded'
    return {
        'show_handover_card':     True,
        'handover_active':        active,
        'handover_history':       history,
        'handover_state':         state,
        'handover_task':          task,
        'handover_can_record':    may_record,
        # CX-B3 P3: drawn instead of the button for someone who could record once the
        # site is Completed.
        'handover_needs_completion': needs_completion,
        'handover_needs_completion_text': MARK_COMPLETED_FIRST,
        'handover_can_withdraw':  may_withdraw,
        'handover_warnings':      warnings,
        'handover_open_points':   open_points,
        'equipment_parts':        equipment_parts,
        **ticket_context,
        **schedule_context,
    }


# ---------------------------------------------------------------------------
# Writers — the only writers of ResidentialHandover
# ---------------------------------------------------------------------------

def _log_after_commit(project_pk, actor_pk, action, entity_type, entity_id, action_code):
    """Write the ActivityLog line once the writer's transaction has committed, so a
    rolled-back record leaves no line saying it happened. Takes pks, never ORM objects
    from the writer's transaction (the cod_views precedent)."""
    def log():
        project = Project.objects.get(pk=project_pk)
        actor = UserProfile.objects.get(pk=actor_pk)
        log_activity(project, actor, action[:255], entity_type=entity_type,
                     entity_id=entity_id, action_code=action_code)
    transaction.on_commit(log, robust=True)


def _amc_text(row):
    if not row.has_amc:
        return row.get_amc_type_display()
    return f'{row.get_amc_type_display()} {row.amc_start:%d %b %Y} to {row.amc_end:%d %b %Y}'


def record_handover(project, user, request, *, cleaned, net_meter_file, signed_sheet_file):
    """Record `project`'s handover and move its Customer Handover task to Done.

    Atomic: the project row is locked; the permission and the site rules (B1-P2) are
    re-checked under the lock; the pre-fill is recomputed there, so the net-meter flag
    compares against what the database says now. ONE DATE (CX-B3 P4): the commissioning
    date is the LOCKED site's completion date when it has one, whatever was posted; a
    site with none (day-one) takes the typed date, stored on the site too through
    project_status.set_completion_date(), so the record and the site cannot differ. The
    commissioning date is never a pre-fill now, so its flag is False. The row is
    inserted; the task (locked) is
    completed through views._apply_task_status_change(from_handover=True), which writes
    the ledger row, the activity line and the M3 "Invoice due" alert like any Done. A task
    already Done (B1-P4 backfill) is left alone; a site without the task drives nothing.
    Returns the new row; raises HandoverRefused — the caller then discards the files.
    """
    actor = user.profile
    with transaction.atomic():
        # Serialises two people recording at once, and a punch point being raised while
        # the handover is recorded: the second writer waits here and re-checks.
        locked = Project.objects.select_for_update().get(pk=project.pk)
        # B1-P1: the site's PM or a coordinator, the O&M head, or the Admin — asked again
        # because a coordinator removed (or a flag cleared) since the page loaded must not.
        if not user_can_record_residential_handover(user, locked):
            raise HandoverRefused('Only the site\'s PM or a coordinator, the O&M head or '
                                  'the Admin can record a handover.')
        record_refusal(locked)
        prefill = handover_prefill(_prior_task_states(locked))
        # CX-B3 P4: the site's date wins; a site without one gets the typed date stored.
        commissioning_date = locked.commissioned_at
        if commissioning_date is None:
            commissioning_date = cleaned['commissioning_date']
            try:
                set_completion_date(locked, actor, commissioning_date)
            except ProjectStatusRefused as exc:
                raise HandoverRefused(str(exc))
        try:
            # A savepoint, so the backstop constraint's refusal leaves the outer
            # transaction usable for the clean rollback below.
            with transaction.atomic():
                row = ResidentialHandover.objects.create(
                    project=locked,
                    commissioning_date=commissioning_date,
                    net_meter_date=cleaned['net_meter_date'],
                    # CX-B3 (Q5): typed at Mark Completed or here, never a pre-fill.
                    commissioning_date_prefilled=False,
                    net_meter_date_prefilled=(
                        prefill['net_meter_date'] is not None
                        and cleaned['net_meter_date'] == prefill['net_meter_date']),
                    net_meter_document_name=net_meter_file.name,
                    net_meter_document_bucket=net_meter_file.bucket,
                    net_meter_document_path=net_meter_file.path,
                    customer_rep_name=cleaned['customer_rep_name'],
                    customer_signed_sheet_name=signed_sheet_file.name,
                    customer_signed_sheet_bucket=signed_sheet_file.bucket,
                    customer_signed_sheet_path=signed_sheet_file.path,
                    amc_type=cleaned['amc_type'],
                    amc_start=cleaned['amc_start'],
                    amc_end=cleaned['amc_end'],
                    note=cleaned['note'],
                    recorded_by=actor,
                )
        except IntegrityError:
            # uniq_residential_handover_active: only reachable if the lock was bypassed.
            raise HandoverRefused(HANDOVER_ALREADY_RECORDED)
        # Locked so no hand move (refused anyway by rung 0c) or second writer can land
        # between this read of its status and the helper's write.
        task = (Task.objects.select_for_update()
                .filter(phase__project=locked, template_task__code=ResidentialHandover.TASK_CODE)
                .first())
        if task is not None and task.status != Task.DONE:
            outcome = _apply_task_status_change(task, Task.DONE, actor, request, locked,
                                                from_handover=True)
            if outcome != _TASK_STATUS_APPLIED:
                # The helper has already told the person why; nothing is kept.
                raise HandoverRefused('The Customer Handover task could not be completed, '
                                      'so the handover was not recorded.')
        _log_after_commit(
            locked.pk, actor.pk,
            f"Recorded handover: commissioned {row.commissioning_date:%d %b %Y}, net meter "
            f"{row.net_meter_date:%d %b %Y}, {_amc_text(row)}",
            'ResidentialHandover', row.pk, CODE_RECORDED)
    return row


def _reopen_handover_task(task, actor, project, reason):
    """Move the Customer Handover task from Done back to In Progress because its record
    was withdrawn (B1-P3, go-ahead answer 3). THE ONE PLACE this move is written: the human
    status path refuses Done -> In Progress for every task, and rung 0c refuses any move
    of this task out of Done. The receipts.apply_confirmation_task_status() pattern:
    status, completed_at cleared (a reopened task with a completed_at would still read as
    finished), one StatusTransition with REASON_HANDOVER_WITHDRAWN and the reason as its
    remark, the activity line after commit, the reschedule check. No alerts (answer 3).

    In Progress without a due date is possible here (44 of 55 Residential Customer
    Handover tasks have none, 4 Dec); the human path's due-date guard is a rule about a
    person starting work, which this is not. Caller owns the atomic block and the lock.
    """
    old_status = task.status
    task.status = Task.IN_PROGRESS
    task.completed_at = None
    task.save(update_fields=['status', 'completed_at'])
    record_transition(task, to_status=Task.IN_PROGRESS, from_status=old_status, actor=actor,
                      reason_code=REASON_HANDOVER_WITHDRAWN, remark=reason)
    _log_after_commit(project.pk, actor.pk,
                      f'Changed task status to {Task.IN_PROGRESS}: {task.task_name} '
                      f'(handover withdrawn)',
                      'Task', task.pk, 'task_status_in_progress')
    if status_change_reschedules(task, old_status, Task.IN_PROGRESS):
        transaction.on_commit(lambda: schedule_site_safely(project, actor))


def withdraw_handover(project, user, record_pk, reason):
    """Withdraw `project`'s active handover `record_pk` with a mandatory reason (B1-P3),
    and move the Customer Handover task back to In Progress if it is Done. Never refused
    for open punch points: it only moves the site backwards. Returns the withdrawn row
    (re-read); raises HandoverRefused otherwise."""
    actor = user.profile
    reason = (reason or '').strip()
    if not reason:
        raise HandoverRefused('Give a reason for withdrawing the handover.')
    with transaction.atomic():
        locked = Project.objects.select_for_update().get(pk=project.pk)
        # B1-P3: the same people as recording (user_can_withdraw_residential_handover).
        if not user_can_withdraw_residential_handover(user, locked):
            raise HandoverRefused('Only the site\'s PM or a coordinator, the O&M head or '
                                  'the Admin can withdraw a handover.')
        # Race: the project row lock above serialises writers, so no second withdrawal of
        # this row can run concurrently; the withdrawn_at__isnull=True term still makes a
        # bypassed lock a no-op (0 rows, reported) rather than a double stamp, and
        # project=locked keeps a pk from another site out.
        updated = (ResidentialHandover.objects
                   .filter(pk=record_pk, project=locked, withdrawn_at__isnull=True)
                   .update(withdrawn_at=timezone.now(), withdrawn_by=actor,
                           withdraw_reason=reason))
        if updated != 1:
            raise HandoverRefused('This handover is not on record any more — it was '
                                  'already withdrawn. Reload the page.')
        row = ResidentialHandover.objects.get(pk=record_pk)
        task = (Task.objects.select_for_update()
                .filter(phase__project=locked, template_task__code=ResidentialHandover.TASK_CODE)
                .first())
        if task is not None and task.status == Task.DONE:
            _reopen_handover_task(task, actor, locked, reason)
        _log_after_commit(locked.pk, actor.pk,
                          f'Withdrew handover recorded {row.recorded_at:%d %b %Y}: {reason}',
                          'ResidentialHandover', row.pk, CODE_WITHDRAWN)
    return row


# ---------------------------------------------------------------------------
# Screens
# ---------------------------------------------------------------------------

def _handover_site(request, project_id):
    """Resolve the site for a handover screen, or raise Http404: 404 for a person who
    cannot see the site (the 0.2 shape) and on any non-Residential site, where the URLs
    do not exist."""
    project = _active_project(project_id)
    if not user_can_view_project(request.user, project):
        raise Http404
    if project.project_type != 'Residential':
        raise Http404
    return project


@login_required
def handover_record(request, project_id):
    """
    Record a Residential site's handover (RR-2): commissioning date, net-meter date and
    document, the customer's representative and signed sheet, AMC type and dates, an
    optional note. GET shows the form, pre-filled per RR-3 on a site with no record — or,
    while the site cannot take a handover, why not. POST records it and completes the
    Customer Handover task.

    CX-B3: refused on a site that is not Completed (P3). The commissioning date is the
    site's completion date, shown read only; on a site with none it is asked for, blank
    (P4, answer Q5).

    Order on POST: validate the form (files checked, nothing stored) → pre-check the site
    rules → store both files → record_handover() (lock, re-check, write, task, after-commit
    log) → if the writer refuses after the upload, delete both orphan files.

    Access: the site's PM and coordinators, the O&M head on a site they can see, and the
    Admin (user_can_record_residential_handover). 404 for anyone who cannot see the site
    and on non-Residential sites; 403 for a viewer who may not record.
    """
    project = _active_project(project_id)
    # Anyone who cannot see the site: refused (0.2 shape; the PM-11 handover redirect).
    if not user_can_view_project(request.user, project):
        return refuse_site_view_404(request, project)
    # Handover is a Residential record; for other types the URL does not exist.
    if project.project_type != 'Residential':
        raise Http404
    # B1-P1: who may record and why the others are blocked is in the helper's docstring.
    if not user_can_record_residential_handover(request.user, project):
        return HttpResponseForbidden()

    states = _prior_task_states(project)
    # CX-B3 (Q5): the commissioning date is never pre-filled — it is the site's completion
    # date, and a task click time is not one (CX-A2 answer 2). The net-meter one stays.
    prefill = {**handover_prefill(states), 'commissioning_date': None}
    # P4: the site's completion date, shown read only; None asks for it.
    site_date = project.commissioned_at
    storage_ready = bool(delivery_bucket())

    def page(form, refusal=None, status=200):
        if refusal is None:
            try:
                record_refusal(project)
            except HandoverRefused as exc:
                refusal = exc
        # Date inputs need 'YYYY-MM-DD' strings: a bound form holds the typed string, an
        # unbound one its initial date, so both are normalised here, not in the template.
        values = {}
        for name in ('commissioning_date', 'net_meter_date', 'amc_start', 'amc_end',
                     'amc_type', 'customer_rep_name', 'note'):
            value = form[name].value()
            values[name] = value.isoformat() if hasattr(value, 'isoformat') else (value or '')
        return render(request, 'projects/om/handover_form.html', {
            'project':        project,
            'form':           form,
            'values':         values,
            # Alpine's starting state, through json_script so typed text never lands in
            # a JavaScript expression (the locked rule).
            'alpine_state':   {'cd': values['commissioning_date'],
                               'nm': values['net_meter_date'],
                               'amc': values['amc_type'] or ResidentialHandover.AMC_NONE,
                               'cdPrefill': prefill['commissioning_date'].isoformat()
                               if prefill['commissioning_date'] else '',
                               'nmPrefill': prefill['net_meter_date'].isoformat()
                               if prefill['net_meter_date'] else ''},
            'prefill':        {key: (day.isoformat() if day else '')
                               for key, day in prefill.items()},
            'prefill_label':  PREFILL_LABEL,
            'warnings':       handover_warnings(states),
            'refusal':        str(refusal) if refusal else '',
            'open_points':    refusal.open_points if refusal else [],
            'storage_ready':  storage_ready,
            'today':          timezone.localdate(),
            'site_date':      site_date,
            'amc_choices':    ResidentialHandover.AMC_TYPE_CHOICES,
            'no_task':        handover_task(project) is None,
            # A form drawn back after a POST (a field error, or storage refusing a file)
            # has lost both files: a browser never refills a file input, and the server
            # keeps nothing it has not stored. Typed fields come back; the files must be
            # chosen again, and the page says so.
            'choose_files_again': form.is_bound,
        }, status=status)

    if request.method != 'POST':
        return page(ResidentialHandoverForm(initial={
            'commissioning_date': site_date,
            'net_meter_date': prefill['net_meter_date'],
            'amc_type': ResidentialHandover.AMC_NONE,
        }, site_date=site_date))

    form = ResidentialHandoverForm(request.POST, request.FILES, site_date=site_date)
    try:
        record_refusal(project)
    except HandoverRefused as exc:
        # Nothing is uploaded for a site that cannot take a handover.
        return page(form, refusal=exc)
    if not form.is_valid():
        return page(form)

    stored = []
    try:
        net_meter_file = store_handover_file(project, form.cleaned_data['net_meter_document'])
        stored.append(net_meter_file)
        signed_sheet_file = store_handover_file(project,
                                                form.cleaned_data['customer_signed_sheet'])
        stored.append(signed_sheet_file)
    except DeliveryStorageError as exc:
        for item in stored:
            discard_handover_file(item)
        form.add_error(None, str(exc))
        return page(form)
    try:
        record_handover(project, request.user, request, cleaned=form.cleaned_data,
                        net_meter_file=net_meter_file, signed_sheet_file=signed_sheet_file)
    except HandoverRefused as exc:
        for item in stored:
            discard_handover_file(item)
        # Shown as the page's refusal: the writer's refusals are the site rules re-asked
        # under its lock, the permission, or the task helper's own refusal.
        return page(form, refusal=exc)

    messages.success(request, f'Handover recorded for {project.project_id}.')
    return redirect(_card_url(project))


@login_required
def handover_withdraw(request, project_id, record_pk):
    """
    Withdraw a site's active handover with a mandatory reason (B1-P3); the Customer
    Handover task returns to In Progress and the record stays in the history. GET shows
    the record and the reason box; POST withdraws. Never refused for open punch points.

    Access: the same people as recording (user_can_withdraw_residential_handover). 404 for
    anyone who cannot see the site, on non-Residential sites, and for a record that is not
    this site's; 403 for a viewer who may not withdraw.
    """
    project = _handover_site(request, project_id)
    # B1-P3: withdrawing unsays the record, so the people who may make it may take it back.
    if not user_can_withdraw_residential_handover(request.user, project):
        return HttpResponseForbidden()
    record = (ResidentialHandover.objects.select_related('recorded_by__user')
              .filter(pk=record_pk, project=project).first())
    if record is None:
        raise Http404

    errors = []
    if request.method == 'POST':
        try:
            withdraw_handover(project, request.user, record.pk, request.POST.get('reason', ''))
        except HandoverRefused as exc:
            errors.append(str(exc))
        else:
            messages.success(request, f'Handover withdrawn for {project.project_id}.')
            return redirect(_card_url(project))

    return render(request, 'projects/om/handover_withdraw.html', {
        'project': project,
        'record':  record,
        'errors':  errors,
        'reason':  request.POST.get('reason', '') if request.method == 'POST' else '',
    })


@login_required
def handover_file(request, project_id, record_pk, which):
    """
    Open one of a handover record's files (`which`: net-meter or signed-sheet): a redirect
    to a link signed now for HANDOVER_LINK_SECONDS, in the bucket recorded on the row.
    Withdrawn records' files open too — they are history.

    Access: every user who can see the site (the COD evidence rule, go-ahead Q10 there).
    404 for anyone else, on non-Residential sites, for a record that is not this site's,
    and for an unknown `which`. When no link can be signed the viewer is sent back to the
    card with a message, never to a stored or public URL.
    """
    # Every viewer of the site may read the evidence; _handover_site 404s anyone who
    # cannot see it, so a forwarded link opens nothing for them.
    project = _handover_site(request, project_id)
    prefix = HANDOVER_FILES.get(which)
    record = ResidentialHandover.objects.filter(pk=record_pk, project=project).first()
    if prefix is None or record is None:
        raise Http404
    bucket, path = getattr(record, f'{prefix}_bucket'), getattr(record, f'{prefix}_path')
    try:
        url = get_design_file_url(bucket, path, expires_in=HANDOVER_LINK_SECONDS)
    except DesignStorageError as exc:
        logger.error('Handover file link failed for %s/%s — %s', record.pk, which, exc)
        url = None
    if not url:
        messages.error(request, 'The handover file cannot be opened right now.')
        return redirect(_card_url(project))
    return redirect(url)


#: The O&M list's tabs, in order: key -> heading.
LIST_TABS = (
    ('candidates', 'Handover candidates'),
    ('done', 'Done, handover not recorded'),
    ('handed', 'Handed over'),
)


@login_required
def om_residential_list(request):
    """
    The O&M Residential list (T5): every Residential O&M site — Completed, CX-B3 (P2,
    answer 1) — in three tabs with counts: handover candidates (no record, Customer
    Handover not Done), Done but not recorded (B1-P4, the backfill queue; the day-one
    sites land here, answer Q2), and handed over (with AMC type and end). "No active
    handover record" is a tab rule here, never part of om_residential_candidate().

    Access: the O&M head and the Admin (user_can_view_om_residential); 403 for everyone
    else — site managers reach their own sites' handover card from the project page.
    Every row is an O&M site, which is exactly where the O&M head's view grant and both
    viewers' recording right apply, so no per-row permission query is needed.

    Three queries whatever the number of sites: the candidates (PM joined), their
    Customer Handover tasks' statuses, and their active handovers. OM-R-B3a adds the
    "Open tickets" column: ONE grouped query for the whole list.
    """
    # The list is the O&M head's work queue; see user_can_view_om_residential().
    if not user_can_view_om_residential(request.user):
        return HttpResponseForbidden()

    # Every O&M site, once: the Q reads the project row only (CX-B3), so no distinct().
    sites = list(Project.objects.filter(om_residential_candidates_q())
                 .select_related('assigned_pm__user').order_by('project_id'))
    site_pks = [site.pk for site in sites]
    task_status = dict(
        Task.objects.filter(phase__project__in=site_pks,
                            template_task__code=ResidentialHandover.TASK_CODE)
        .values_list('phase__project_id', 'status'))
    records = {row.project_id: row for row in
               ResidentialHandover.objects.filter(project__in=site_pks,
                                                  withdrawn_at__isnull=True)}

    open_tickets = open_ticket_counts(site_pks)

    tabs = {key: [] for key, _ in LIST_TABS}
    for site in sites:
        site.handover = records.get(site.pk)
        site.open_tickets = open_tickets.get(site.pk, 0)
        if site.handover is not None:
            tabs['handed'].append(site)
        elif task_status.get(site.pk) == Task.DONE:
            tabs['done'].append(site)
        else:
            tabs['candidates'].append(site)

    active_tab = request.GET.get('tab', 'candidates')
    if active_tab not in tabs:
        active_tab = 'candidates'
    return render(request, 'projects/om/residential_list.html', {
        'tabs':       [(key, label, len(tabs[key])) for key, label in LIST_TABS],
        'active_tab': active_tab,
        'rows':       tabs[active_tab],
        # OM-R-B3a: both of this list's viewers may open the ticket queue; the targets
        # link is drawn by its own helper (the O&M head and the Admin may both edit).
        'can_targets': user_can_edit_om_targets(request.user),
    })
