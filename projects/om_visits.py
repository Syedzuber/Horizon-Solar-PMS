"""
O&M Residential maintenance visits — OM-R-B6b (docs/om-residential-rulings.md RR-4, RR-8;
the B6b prompt's rulings B6b-P1 to B6b-P12 as amended by the pre-flight answers of 6 Dec
2026, answers 1-16, plus two later rulings: unassign only while Assigned, and an SE may
start a visit on any day).

WHAT HAPPENS. The O&M head (or Admin) gives a planned visit slot to one Site Engineer
(B6b-P1). That SE opens the visit page on a phone, starts the visit — which snapshots the
confirmed checklist's active points (B6b-P3, P4) — answers every point Yes / No / N/A with
photos on Yes and No and a remark on No (P5), and submits (P6, P7). The slot is then Done,
with the days it was late; if any answer is No, ONE ticket is raised, Medium and
unassigned, for O&M to prioritise and assign (P8, via om_tickets.raise_ticket_from_visit).

THE ASSIGNMENT GRANTS NO SITE VIEW (RR-4, the B3a ticket pattern). The SE works through
this module's pages only; the visit page carries a read-only summary of the site and its
equipment (om_tickets._site_summary). permissions._project_visibility() is untouched, so
every site page and work gate answers for that SE exactly as before
(tests_access_isolation.OmVisitGrantsNoSiteTripwireTests).

SLOT STATES (models.ResidentialVisitSlot). Planned -> Assigned (assign) -> In progress
(start) -> Done (submit). Assigned -> Planned (unassign). Assigned or In progress ->
another SE (reassign; answers already saved stay, each with who answered). Planned or
Assigned -> Cancelled (om_schedules). Every change writes a ResidentialScheduleEvent.

THE ONLY WRITERS of ResidentialVisit, ResidentialVisitPoint, ResidentialVisitAnswer,
ResidentialVisitPhoto and ResidentialVisitNote, and of a slot's SE and its Assigned /
In progress / Done moves: assign_slot, unassign_slot, start_visit, save_answer,
submit_visit and add_visit_note below. Each takes the project row lock first — the lock
every om_schedules plan writer takes, so a rebuild or rule change cannot cancel a slot
while a visit writer works on it — then locks the slot, asks its permission helper under
the lock, refuses a slot that is no longer in the status the person saw, applies a
conditional update and writes its event in the same transaction. No ActivityLog lines and
no notifications (B6b-P12: notifications are B7).

PHOTOS (B6b-P5, answer 12): the ticket photo checks — the QA/QC visit rules (jpg / jpeg /
png, 20 MB, MIME matching the extension) plus the challan documents' first-bytes check —
stored under the CHECKED type in the private bills bucket at <site>/om-visit/<uuid>.<ext>,
opened by a link signed at the click (visit_photo). At most 3 current photos per point;
the signature is one. These helpers mirror om_tickets' (which are bound to the om-ticket
folder and ResidentialTicketPhoto) on the same primitives.

A separate module from views.py, as om_tickets.py and om_schedules.py are. It imports
views (for _active_project), om_tickets (the system ticket writer, the site summary and
the ticket list timing) and om_schedules (the checklist confirmation and the SE list);
views never imports it.
"""

import logging
from datetime import timedelta

from django.contrib import messages
from django.db import transaction
from django.db.models import Prefetch, Q
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .bill_storage import bill_pdf_url, bills_bucket
from .decorators import login_required
from .delivery_storage import DeliveryStorageError, validate_dc_document
from .design_storage import _client, build_design_path
from .forms import (
    ResidentialVisitAnswerForm, ResidentialVisitAssignForm, ResidentialVisitNoteForm,
    ResidentialVisitSubmitForm, ResidentialVisitUnassignForm,
)
from .models import (
    OMChecklistPoint, Project, ResidentialScheduleEvent, ResidentialTicket, ResidentialVisit,
    ResidentialVisitAnswer, ResidentialVisitNote, ResidentialVisitPhoto, ResidentialVisitPoint,
    ResidentialVisitSlot, UserProfile,
)
from .om_schedules import checklist_confirmation
from .om_tickets import TicketRefused, _site_summary, annotate_timing, raise_ticket_from_visit
from .permissions import (
    om_ticket_holder_ok, user_can_act_on_om_visit, user_can_assign_om_visit,
    user_can_note_om_visit, user_can_read_om_ticket, user_can_read_om_visit,
    user_can_view_my_om_tickets, user_can_view_om_schedule, user_can_view_project,
)
from .qaqc_views import QaqcVisitRefused, validate_visit_photo
from .site_pm import refuse_site_view_404
from .views import _active_project

logger = logging.getLogger(__name__)

S = ResidentialVisitSlot
V = ResidentialVisit
VP = ResidentialVisitPoint
EV = ResidentialScheduleEvent
T = ResidentialTicket

#: The bucket folder between the site and the file (build_design_path's `kind`).
VISIT_PHOTO_KIND = 'om-visit'
#: B6b-P5: the most photos one point may carry at a time.
POINT_PHOTOS_MAX = 3
#: B6b-P6: the customer's signature is one photo.
SIGNATURE_PHOTOS_MAX = 1
#: B6b-P11: "My O&M work" lists visits done in this many days.
DONE_RECENT_DAYS = 30

STALE_REFUSAL = ('This visit is now {status}: someone changed it while you were looking. '
                 'Nothing was saved — the page below shows it as it is now.')
STORAGE_OFF = ('Visit photos cannot be stored right now: the private bills bucket is not '
               'configured. Nothing was saved.')
CHECKLIST_DRAFT = 'Checklist not confirmed by O&M yet — the visit cannot be started.'
ONLY_ASSIGNEE = 'Only the Site Engineer this visit is assigned to can do this.'
NOT_ALLOWED = 'Only the O&M head or the Admin can assign visits.'


class VisitRefused(Exception):
    """A rule refused a visit action. str(exc) is the message for the person."""


# ---------------------------------------------------------------------------
# Photos — private bills bucket, the ticket photo checks
# ---------------------------------------------------------------------------

def check_visit_photos(files, *, max_photos):
    """Check every photo of one save before any is stored (B6b-P5, answer 12). Returns
    [(file, checked content type)]; raises VisitRefused naming the file. Whether a photo
    is REQUIRED depends on the answer and the point's current photos, which only the
    writer knows under its lock."""
    files = [f for f in files if f]
    if len(files) > max_photos:
        raise VisitRefused(f'At most {max_photos} photo{"s" if max_photos != 1 else ""} — '
                           f'{len(files)} were chosen.')
    checked = []
    for upload in files:
        try:
            validate_visit_photo(upload)
        except QaqcVisitRefused as exc:
            raise VisitRefused(f'{upload.name}: {exc}')
        try:
            content_type = validate_dc_document(upload)
        except DeliveryStorageError as exc:
            raise VisitRefused(str(exc))
        checked.append((upload, content_type))
    return checked


def store_visit_photos(project, checked):
    """Store already-checked photos in the bills bucket under <site>/om-visit/. Returns
    one dict per photo (file_name, bucket, path, content_type, size_kb); never a URL.
    All or nothing: when one upload fails, the ones already stored are removed and
    VisitRefused is raised, so no row ever points at a missing object."""
    if not checked:
        return []
    bucket = bills_bucket()
    if not bucket:
        raise VisitRefused(STORAGE_OFF)
    stored = []
    for upload, content_type in checked:
        path = build_design_path(project.project_id, VISIT_PHOTO_KIND, upload.name)
        try:
            upload.seek(0)
            _client().storage.from_(bucket).upload(
                path=path, file=upload.read(), file_options={'content-type': content_type})
        except Exception as exc:
            logger.error('Visit photo upload failed — %s', exc)
            discard_unrecorded_visit_photos(stored)
            raise VisitRefused(f'{upload.name}: upload failed ({type(exc).__name__}). '
                               f'Nothing was saved.')
        stored.append({'file_name': upload.name, 'bucket': bucket, 'path': path,
                       'content_type': content_type,
                       'size_kb': max(1, (upload.size or 0) // 1024)})
    return stored


def discard_unrecorded_visit_photos(stored):
    """Remove photos a writer then refused or rolled back. Refuses any object a
    ResidentialVisitPhoto row records (a recorded photo is evidence), anything outside the
    bills bucket and anything outside an om-visit folder, so a bill, ticket or COD file in
    the same bucket is never reachable from here. Never raises."""
    removed = 0
    for item in stored or ():
        bucket, path = item.get('bucket'), item.get('path')
        if not bucket or not path or bucket != bills_bucket():
            continue
        if f'/{VISIT_PHOTO_KIND}/' not in path:
            continue
        if ResidentialVisitPhoto.objects.filter(bucket=bucket, path=path).exists():
            continue
        try:
            _client().storage.from_(bucket).remove([path])
            removed += 1
        except Exception as exc:
            logger.error('Visit photo cleanup failed for %s/%s — %s', bucket, path, exc)
    return removed


def _write_photos(visit, visit_point, answer, stored, profile, now):
    ResidentialVisitPhoto.objects.bulk_create(
        ResidentialVisitPhoto(
            visit=visit, visit_point=visit_point, answer=answer, file_name=item['file_name'],
            bucket=item['bucket'], path=item['path'], content_type=item['content_type'],
            size_kb=item['size_kb'], uploaded_by=profile, uploaded_at=now)
        for item in stored)


# ---------------------------------------------------------------------------
# Writers — the only writers of the visit tables and of a slot's SE / visit moves
# ---------------------------------------------------------------------------

def _name(profile):
    if profile is None:
        return ''
    return profile.user.get_full_name() or profile.user.username


def _lock_slot(project, slot_pk):
    """Lock the project row (taken first by every plan and visit writer, so a rebuild or
    rule change and a visit action run one at a time), then the slot row alone. Returns
    (locked project, slot with its line and visit type)."""
    locked = Project.objects.select_for_update().get(pk=project.pk)
    if locked.is_deleted or locked.project_type != 'Residential':
        raise VisitRefused('This site has no maintenance plan.')
    slot = (S.objects.select_for_update(of=('self',)).select_related('line__visit_type')
            .filter(pk=slot_pk, line__project=locked).first())
    if slot is None:
        raise VisitRefused('That visit is not on this site.')
    return locked, slot


def _check_expected(slot, expected_status):
    """Refuse when the slot is no longer in the state the person acted on."""
    if expected_status is not None and slot.status != expected_status:
        raise VisitRefused(STALE_REFUSAL.format(status=slot.get_status_display()))


def _conditional_update(slot, expected_status, **fields):
    """Apply `fields` only if the slot still has the status and SE read under the lock.
    Race: the WHERE on status and assigned_to makes the write conditional, so if the row
    lock were ever bypassed, two people acting at once cannot both win — the second
    updates 0 rows and is refused, and the first person's change is never overwritten."""
    updated = (S.objects.filter(pk=slot.pk, status=expected_status,
                                assigned_to_id=slot.assigned_to_id)
               .update(**fields))
    if updated != 1:
        raise VisitRefused(STALE_REFUSAL.format(status='changed'))
    for name, value in fields.items():
        setattr(slot, name, value)


def _slot_event(slot, kind, profile, now, assignee=None, previous_assignee_id=None):
    return EV.objects.create(line_id=slot.line_id, slot=slot, kind=kind, assignee=assignee,
                             previous_assignee_id=previous_assignee_id, actor=profile, at=now)


def assign_slot(project, user, slot_pk, expected_status, assignee):
    """Assign a Planned slot, or reassign an Assigned or In progress one, to one active
    Site Engineer (B6b-P1). Planned becomes Assigned; a reassign keeps the status, and an
    In progress visit keeps every answer already saved (each with who answered). The SE
    who lost the slot loses its authority in the same commit. Allowed whatever the site's
    status (B6b-P10) and before the checklist is confirmed (B6b-P3)."""
    with transaction.atomic():
        locked, slot = _lock_slot(project, slot_pk)
        # B6b-P1: the O&M head and role Admin give out visits; see user_can_assign_om_visit.
        if not user_can_assign_om_visit(user):
            raise VisitRefused(NOT_ALLOWED)
        _check_expected(slot, expected_status)
        if slot.status not in S.OPEN_STATUSES:
            raise VisitRefused(f'A visit that is {slot.get_status_display()} cannot be assigned.')
        se = UserProfile.objects.select_related('user').filter(pk=assignee.pk).first()
        # B6b-P1: only an active Site Engineer may be given a visit (the ticket rule).
        if not om_ticket_holder_ok(se):
            raise VisitRefused('Only an active Site Engineer can be given a visit.')
        if slot.assigned_to_id == se.pk:
            raise VisitRefused(f'This visit is already with {_name(se)}.')
        previous_id = slot.assigned_to_id
        from_status = slot.status
        new_status = S.IN_PROGRESS if from_status == S.IN_PROGRESS else S.ASSIGNED
        now = timezone.now()
        _conditional_update(slot, from_status, status=new_status, assigned_to=se)
        _slot_event(slot, EV.SLOT_REASSIGNED if previous_id else EV.SLOT_ASSIGNED,
                    user.profile, now, assignee=se, previous_assignee_id=previous_id)
        return slot


def unassign_slot(project, user, slot_pk, expected_status):
    """Take an Assigned slot back from its SE: Planned again (B6b-P1). Refused once the
    visit is started — an In progress visit is reassigned instead (ruling of 6 Dec)."""
    with transaction.atomic():
        locked, slot = _lock_slot(project, slot_pk)
        # B6b-P1: the O&M head and role Admin; see user_can_assign_om_visit.
        if not user_can_assign_om_visit(user):
            raise VisitRefused(NOT_ALLOWED)
        _check_expected(slot, expected_status)
        if slot.status != S.ASSIGNED:
            raise VisitRefused('Only a visit that has not been started can be unassigned. '
                               'A started visit can be reassigned.')
        previous_id = slot.assigned_to_id
        now = timezone.now()
        _conditional_update(slot, S.ASSIGNED, status=S.PLANNED, assigned_to=None)
        _slot_event(slot, EV.SLOT_UNASSIGNED, user.profile, now,
                    previous_assignee_id=previous_id)
        return slot


def start_visit(project, user, slot_pk):
    """The assigned Site Engineer starts the visit (B6b-P3, P4): the confirmed checklist's
    active points are snapshotted (text, hint, order) into the new visit, the slot moves
    to In progress, and the visit date is today's IST date. Allowed on any day, before
    or after the due date (ruling of 6 Dec); several visits on one site on one day are
    allowed. Refused while the checklist is a draft, on a site that is not Completed
    (answer 7; CX-B3 P1, Project.OM_SITE_STATUSES) and by anyone but the assigned SE."""
    with transaction.atomic():
        locked, slot = _lock_slot(project, slot_pk)
        # B6b-P2: only the SE the slot is assigned to; see user_can_act_on_om_visit.
        if not user_can_act_on_om_visit(user, slot):
            raise VisitRefused(ONLY_ASSIGNEE)
        if slot.status != S.ASSIGNED:
            raise VisitRefused(STALE_REFUSAL.format(status=slot.get_status_display()))
        if locked.status not in Project.OM_SITE_STATUSES:
            raise VisitRefused(f'Site is {locked.get_status_display()} — a visit can only be '
                               f'started on a Completed site.')
        if checklist_confirmation() is None:
            raise VisitRefused(CHECKLIST_DRAFT)
        points = list(OMChecklistPoint.objects.filter(retired_at__isnull=True)
                      .order_by('order', 'pk'))
        if not points:
            raise VisitRefused('The checklist has no points in use. Ask O&M to add them.')
        profile = user.profile
        now = timezone.now()
        visit = V.objects.create(slot=slot, project=locked, started_by=profile, started_at=now,
                                 visit_date=timezone.localdate(now), status=V.IN_PROGRESS)
        # B6b-P4: the snapshot — later retirements, additions and reorders leave it alone.
        VP.objects.bulk_create(
            VP(visit=visit, point=p, text=p.text, help_text=p.help_text, order=n)
            for n, p in enumerate(points, start=1))
        _conditional_update(slot, S.ASSIGNED, status=S.IN_PROGRESS)
        _slot_event(slot, EV.VISIT_STARTED, profile, now)
        return visit


def _locked_visit(slot):
    """The slot's visit, locked, while it is In progress; refused otherwise."""
    visit = V.objects.select_for_update().filter(slot=slot).first()
    if visit is None or slot.status != S.IN_PROGRESS:
        raise VisitRefused('Start the visit first.' if visit is None else
                           STALE_REFUSAL.format(status=slot.get_status_display()))
    if visit.status != V.IN_PROGRESS:
        raise VisitRefused('This visit has been submitted; its answers can no longer change.')
    return visit


def save_answer(project, user, slot_pk, point_pk, answer, remark, stored_photos):
    """Save the answer to one point of an In progress visit (B6b-P5, answer 11).

    Yes and No need at least one photo; N/A needs none (photos optional). No needs a
    remark. New photos REPLACE the point's current set — the earlier ones stay as history
    with the save they came with — and a save without new photos keeps the current set.
    Answers may change until submit: the point holds the latest, and every save is kept
    as a ResidentialVisitAnswer. Only the assigned SE."""
    remark = (remark or '').strip()
    with transaction.atomic():
        locked, slot = _lock_slot(project, slot_pk)
        # B6b-P2: only the SE the slot is assigned to; see user_can_act_on_om_visit.
        if not user_can_act_on_om_visit(user, slot):
            raise VisitRefused(ONLY_ASSIGNEE)
        visit = _locked_visit(slot)
        point = visit.points.filter(pk=point_pk).first()
        if point is None:
            raise VisitRefused('That point is not on this visit.')
        if answer not in (VP.YES, VP.NO, VP.NA):
            raise VisitRefused('Choose Yes, No or N/A.')
        if answer == VP.NO and not remark:
            raise VisitRefused('Say what is wrong — a remark is required on No.')
        if len(stored_photos) > POINT_PHOTOS_MAX:
            raise VisitRefused(f'At most {POINT_PHOTOS_MAX} photos per point.')
        current = point.photos.filter(replaced_at__isnull=True).count()
        if answer in (VP.YES, VP.NO) and not stored_photos and not current:
            raise VisitRefused('Add at least one photo — every Yes and No answer needs one.')
        profile = user.profile
        now = timezone.now()
        history = ResidentialVisitAnswer.objects.create(
            visit_point=point, answer=answer, remark=remark, answered_by=profile,
            answered_at=now)
        if stored_photos:
            # Race: none — the visit row is locked above (and the slot and project before
            # it), so no other save on this visit runs until commit.
            point.photos.filter(replaced_at__isnull=True).update(replaced_at=now)
            _write_photos(visit, point, history, stored_photos, profile, now)
        # Race: none — the visit row lock above serialises every answer to this visit.
        VP.objects.filter(pk=point.pk).update(answer=answer, remark=remark,
                                              answered_by=profile, answered_at=now)
        return point


def visit_path(project, slot):
    return reverse('om_visit', args=[project.project_id, slot.pk])


def submit_visit(project, user, slot_pk, customer_name, signature_stored):
    """Submit an In progress visit (B6b-P6, P7). Refused until every snapshotted point is
    answered. In one transaction: the visit is Submitted with the optional customer name
    and signature photo, the slot Done, the days late recorded (IST submit day minus the
    slot's current due, when positive — answer 16), and when any answer is No, ONE ticket
    raised through om_tickets.raise_ticket_from_visit (B6b-P8). Allowed on a site that has
    left Active since the start (answer 7). No reopen in v1. Only the assigned SE."""
    customer_name = (customer_name or '').strip()
    with transaction.atomic():
        locked, slot = _lock_slot(project, slot_pk)
        # B6b-P2: only the SE the slot is assigned to; see user_can_act_on_om_visit.
        if not user_can_act_on_om_visit(user, slot):
            raise VisitRefused(ONLY_ASSIGNEE)
        visit = _locked_visit(slot)
        points = list(visit.points.order_by('order', 'pk'))
        blank = [p.order for p in points if not p.answer]
        if blank:
            listed = ', '.join(str(n) for n in blank)
            raise VisitRefused(f'Answer every point before submitting — {len(blank)} not '
                               f'answered yet (point{"s" if len(blank) != 1 else ""} '
                               f'{listed}).')
        if len(signature_stored) > SIGNATURE_PHOTOS_MAX:
            raise VisitRefused('One signature photo only.')
        profile = user.profile
        now = timezone.now()
        late = max(0, (timezone.localdate(now) - slot.current_due).days)
        visit.slot, visit.customer_name = slot, customer_name
        no_points = [(p.text, p.remark) for p in points if p.answer == VP.NO]
        ticket = None
        if no_points:
            try:
                ticket = raise_ticket_from_visit(locked, visit, profile, no_points,
                                                 visit_path(locked, slot), now)
            except TicketRefused as exc:
                raise VisitRefused(str(exc))
        # Race: none — the visit row is locked by _locked_visit; the status filter keeps
        # a second submit from overwriting the first.
        V.objects.filter(pk=visit.pk, status=V.IN_PROGRESS).update(
            status=V.SUBMITTED, submitted_by=profile, submitted_at=now,
            customer_name=customer_name, done_late_days=late, ticket=ticket)
        _write_photos(visit, None, None, signature_stored, profile, now)
        _conditional_update(slot, S.IN_PROGRESS, status=S.DONE)
        _slot_event(slot, EV.VISIT_DONE, profile, now)
        visit.refresh_from_db()
        return visit


def add_visit_note(project, user, slot_pk, note):
    """Add a staff note to a submitted visit (B6b-P7): how a visit is corrected, since it
    is never reopened in v1. The O&M head and role Admin; logged with who and when."""
    note = (note or '').strip()
    if not note:
        raise VisitRefused('Write the note.')
    with transaction.atomic():
        locked, slot = _lock_slot(project, slot_pk)
        visit = V.objects.filter(slot=slot).first()
        # B6b-P7: O&M managers on a submitted visit; see user_can_note_om_visit.
        if not user_can_note_om_visit(user, visit):
            raise VisitRefused('Only the O&M head or the Admin can add a note to a '
                               'submitted visit.')
        return ResidentialVisitNote.objects.create(visit=visit, note=note, actor=user.profile)


# ---------------------------------------------------------------------------
# Screens
# ---------------------------------------------------------------------------

def _visit_site(project_id):
    """The site for a visit screen: a deleted site is a 404 (_active_project), and so is
    any site that is not Residential, where visits do not exist."""
    project = _active_project(project_id, select_related=('assigned_pm__user',))
    if project.project_type != 'Residential':
        raise Http404
    return project


def _readable_slot(request, project_id, slot_pk):
    """(project, slot) for a visit screen, or Http404 — for a slot that is not this
    site's AND for one the person may not read (answer 14), so a forwarded link reveals
    nothing. The visit page never asks for a view of the site (RR-4)."""
    project = _visit_site(project_id)
    slot = (S.objects.select_related('line__visit_type', 'assigned_to__user')
            .filter(pk=slot_pk, line__project=project).first())
    # B6b-P2 / answer 14: the plan's readers, the slot's SE and any SE who ever held it.
    if slot is None or not user_can_read_om_visit(request.user, slot, project):
        raise Http404
    return project, slot


def _visit_context(request, project, slot, *, point_errors=None, submit_form=None,
                   note_form=None):
    """Everything the visit page draws. `point_errors` ({point pk: refused form}) and
    `submit_form` / `note_form` carry a refused action, so the person's input stays with
    the reason.

    Flat in the number of points and photos: the visit (one query), its points with their
    answerers and current photos (two), the signature (one), the notes (one), the site
    summary (two), and — only while a start is possible — the checklist confirmation."""
    user = request.user
    today = timezone.localdate()
    visit = (V.objects.select_related('started_by__user', 'submitted_by__user', 'ticket')
             .filter(slot=slot).first())
    points, signature, notes = [], None, []
    if visit is not None:
        points = list(visit.points.select_related('answered_by__user').prefetch_related(
            Prefetch('photos', to_attr='current_photos',
                     queryset=ResidentialVisitPhoto.objects.filter(replaced_at__isnull=True)
                     .order_by('pk')))
            .order_by('order', 'pk'))
        if visit.status == V.SUBMITTED:
            signature = visit.photos.filter(visit_point__isnull=True).first()
            notes = list(visit.notes.select_related('actor__user'))
    point_errors = point_errors or {}
    for point in points:
        point.form = point_errors.get(point.pk)
    can_act = user_can_act_on_om_visit(user, slot)
    can_start = can_act and slot.status == S.ASSIGNED
    start_block = ''
    if can_start:
        if project.status not in Project.OM_SITE_STATUSES:
            start_block = (f'Site is {project.get_status_display()} — a visit can only be '
                           f'started on a Completed site.')
        elif checklist_confirmation() is None:
            start_block = CHECKLIST_DRAFT
    can_answer = (can_act and visit is not None and visit.status == V.IN_PROGRESS
                  and slot.status == S.IN_PROGRESS)
    ticket = visit.ticket if visit is not None else None
    can_note = user_can_note_om_visit(user, visit)
    return {
        'project':        project,
        'slot':           slot,
        'visit':          visit,
        'points':         points,
        'answered':       sum(1 for p in points if p.answer),
        'signature':      signature,
        'notes':          notes,
        'today':          today,
        'days_overdue':   ((today - slot.current_due).days
                           if slot.status in S.OPEN_STATUSES and slot.current_due < today else 0),
        'can_act':        can_act,
        'can_start':      can_start,
        'start_block':    start_block,
        'can_answer':     can_answer,
        'can_note':       can_note,
        'ticket':         ticket,
        'ticket_link':    ticket is not None and user_can_read_om_ticket(user, ticket),
        # The plan's readers go back to the site's schedule; an SE to "My O&M work".
        'show_schedule_link': user_can_view_om_schedule(user, project),
        # Only people who can see the site get the link to it (RR-4).
        'show_site_link': user_can_view_project(user, project),
        'site_not_active': project.status not in Project.OM_SITE_STATUSES,
        'photos_max':     POINT_PHOTOS_MAX,
        'submit_form':    submit_form or ResidentialVisitSubmitForm(),
        'note_form':      note_form or (ResidentialVisitNoteForm() if can_note else None),
        **_site_summary(project),
    }


def _visit_url(project, slot, anchor=''):
    return visit_path(project, slot) + (f'#{anchor}' if anchor else '')


@login_required
def visit_page(request, project_id, slot_pk):
    """
    One maintenance visit (B6b-P11, phone first): the slot (type, due, SE, overdue /
    late), a Start button for the assigned SE, then every snapshotted point with its
    answer controls — Yes / No / N/A, remark, up to 3 photos, one Save per point — the
    submit box (customer name, signature photo), and once submitted the answers, photos,
    "Ticket #N raised" and staff notes; below, the read-only site summary and equipment
    list (RR-4).

    Access: user_can_read_om_visit — the plan's readers (the O&M head, Admin, the CEO,
    the site's PM and coordinators), the slot's SE and any SE who ever held it; a 404 for
    everyone else. Actions are drawn per their helpers and re-checked by each action URL
    and writer.
    """
    project, slot = _readable_slot(request, project_id, slot_pk)
    return render(request, 'projects/om/visit.html', _visit_context(request, project, slot))


def _act_refused(request, project, slot_pk, **context):
    """Redraw the visit page with a refused action, re-reading the slot (it may have moved
    on), with status 200 so the person sees the reason where they acted."""
    project, slot = _readable_slot(request, project.project_id, slot_pk)
    return render(request, 'projects/om/visit.html',
                  _visit_context(request, project, slot, **context))


@login_required
@require_POST
def visit_start(request, project_id, slot_pk):
    """Start the visit (B6b-P3, P4). POST only. Access: user_can_act_on_om_visit — the SE
    the slot is assigned to; the writer also needs the site Active and the checklist
    confirmed."""
    project, slot = _readable_slot(request, project_id, slot_pk)
    # B6b-P2: the assigned SE only; other readers are refused here.
    if not user_can_act_on_om_visit(request.user, slot):
        return HttpResponseForbidden(ONLY_ASSIGNEE)
    try:
        start_visit(project, request.user, slot.pk)
    except VisitRefused as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, 'Visit started. Answer every point, then submit.')
    return redirect(_visit_url(project, slot))


@login_required
@require_POST
def visit_answer(request, project_id, slot_pk, point_pk):
    """
    Save the answer to one point (B6b-P5): Yes / No / N/A, the remark, up to 3 photos.
    POST only, one point per POST, then a full-page redirect back to that point (no
    fetch). A refused save redraws the page with the reason at that point and the typed
    remark kept; photos stored before the refusal are removed.

    Access: user_can_act_on_om_visit — the SE the slot is assigned to, while In progress.
    """
    project, slot = _readable_slot(request, project_id, slot_pk)
    # B6b-P2: the assigned SE only; other readers are refused here.
    if not user_can_act_on_om_visit(request.user, slot):
        return HttpResponseForbidden(ONLY_ASSIGNEE)
    form = ResidentialVisitAnswerForm(request.POST)
    stored = []
    try:
        if not form.is_valid():
            raise VisitRefused('')
        checked = check_visit_photos(request.FILES.getlist('photos'),
                                     max_photos=POINT_PHOTOS_MAX)
        stored = store_visit_photos(project, checked)
        save_answer(project, request.user, slot.pk, point_pk, form.cleaned_data['answer'],
                    form.cleaned_data['remark'], stored)
    except VisitRefused as exc:
        discard_unrecorded_visit_photos(stored)
        if str(exc):
            form.add_error(None, str(exc))
        return _act_refused(request, project, slot_pk, point_errors={int(point_pk): form})
    except Exception:
        discard_unrecorded_visit_photos(stored)
        raise
    return redirect(_visit_url(project, slot, f'point-{point_pk}'))


@login_required
@require_POST
def visit_submit(request, project_id, slot_pk):
    """
    Submit the visit (B6b-P6, P7): the optional customer name and signature photo. POST
    only. Refused until every point is answered; then the slot is Done and any No raises
    one ticket (B6b-P8).

    Access: user_can_act_on_om_visit — the SE the slot is assigned to, while In progress.
    """
    project, slot = _readable_slot(request, project_id, slot_pk)
    # B6b-P2: the assigned SE only; other readers are refused here.
    if not user_can_act_on_om_visit(request.user, slot):
        return HttpResponseForbidden(ONLY_ASSIGNEE)
    form = ResidentialVisitSubmitForm(request.POST)
    stored = []
    try:
        if not form.is_valid():
            raise VisitRefused('')
        checked = check_visit_photos(request.FILES.getlist('signature'),
                                     max_photos=SIGNATURE_PHOTOS_MAX)
        stored = store_visit_photos(project, checked)
        visit = submit_visit(project, request.user, slot.pk, form.cleaned_data['customer_name'],
                             stored)
    except VisitRefused as exc:
        discard_unrecorded_visit_photos(stored)
        if str(exc):
            form.add_error(None, str(exc))
        return _act_refused(request, project, slot_pk, submit_form=form)
    except Exception:
        discard_unrecorded_visit_photos(stored)
        raise
    if visit.ticket_id:
        messages.success(request, f'Visit submitted. Ticket #{visit.ticket_id} raised for the '
                                  f'No answers.')
    else:
        messages.success(request, 'Visit submitted.')
    return redirect(_visit_url(project, slot))


@login_required
@require_POST
def visit_note(request, project_id, slot_pk):
    """Add a staff note to a submitted visit (B6b-P7). POST only. Access:
    user_can_note_om_visit — the O&M head and role Admin."""
    project, slot = _readable_slot(request, project_id, slot_pk)
    visit = V.objects.filter(slot=slot).first()
    # B6b-P7: O&M managers on a submitted visit; other readers are refused here.
    if not user_can_note_om_visit(request.user, visit):
        return HttpResponseForbidden('Only the O&M head or the Admin can add a note.')
    form = ResidentialVisitNoteForm(request.POST)
    try:
        if not form.is_valid():
            raise VisitRefused('')
        add_visit_note(project, request.user, slot.pk, form.cleaned_data['note'])
    except VisitRefused as exc:
        if str(exc):
            form.add_error(None, str(exc))
        return _act_refused(request, project, slot_pk, note_form=form)
    messages.success(request, 'Note added.')
    return redirect(_visit_url(project, slot, 'visit-notes'))


@login_required
def visit_photo(request, project_id, slot_pk, photo_pk):
    """
    One visit photo: a redirect to a link signed now (bill_pdf_url, the ticket photo
    pattern). The page signs nothing; each <img> asks here.

    Access: whoever may read the visit (user_can_read_om_visit). 404 for everyone else,
    for a photo that is not this visit's, and when no link can be signed.
    """
    project, slot = _readable_slot(request, project_id, slot_pk)
    photo = ResidentialVisitPhoto.objects.filter(pk=photo_pk, visit__slot=slot).first()
    if photo is None:
        raise Http404
    url = bill_pdf_url(photo.bucket, photo.path)
    if url is None:
        raise Http404
    return redirect(url)


def _back_url(project, slot, data):
    """Where an assign / unassign goes back to — only the fixed places _SlotActionForm
    accepts: the Planned visits page (with its tab and filter), the visit page, or the
    site's schedule (default)."""
    back = data.get('back')
    if back == 'planned':
        query = f'?tab={data.get("tab") or "overdue"}'
        if data.get('unassigned'):
            query += '&unassigned=1'
        return reverse('om_planned_visits') + query + f'#slot-{slot.pk}'
    if back == 'visit':
        return _visit_url(project, slot)
    return reverse('om_site_schedule', args=[project.project_id]) + f'#slot-{slot.pk}'


def _manager_slot(request, project_id, slot_pk):
    """(project, slot, refusal) for an assign / unassign POST: the site 404 / 403 for
    someone who may not read the plan, 403 for a reader who may not assign (B6b-P1), 404
    for a slot that is not this site's."""
    project = _visit_site(project_id)
    if not user_can_assign_om_visit(request.user):
        # B6b-P1: only the O&M head and Admin assign. Someone who may read the plan or see
        # the site gets 403; anyone else the site's 404, so the link reveals nothing.
        if (user_can_view_om_schedule(request.user, project)
                or user_can_view_project(request.user, project)):
            return project, None, HttpResponseForbidden(NOT_ALLOWED)
        return project, None, refuse_site_view_404(request, project)
    slot = S.objects.filter(pk=slot_pk, line__project=project).first()
    if slot is None:
        raise Http404
    return project, slot, None


@login_required
@require_POST
def slot_assign(request, project_id, slot_pk):
    """
    Assign or reassign a visit slot to one active Site Engineer (B6b-P1), from the
    Planned visits page or the site's schedule. POST only; a refusal comes back as a
    message on the page the person came from.

    Access: user_can_assign_om_visit — the O&M head and role Admin; 403 for the plan's
    other readers, the site 404 / 403 for everyone else. The writer asks again.
    """
    project, slot, refusal = _manager_slot(request, project_id, slot_pk)
    if refusal:
        return refusal
    form = ResidentialVisitAssignForm(request.POST)
    data = form.data
    if form.is_valid():
        data = form.cleaned_data
        try:
            assign_slot(project, request.user, slot.pk, data['expected_status'],
                        data['assignee'])
        except VisitRefused as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, f'{project.project_id}: visit due '
                                      f'{slot.current_due:%d %b} given to '
                                      f'{_name(data["assignee"])}.')
    else:
        messages.error(request, ' '.join(e for errors in form.errors.values() for e in errors))
        data = {}
    return redirect(_back_url(project, slot, data))


@login_required
@require_POST
def slot_unassign(request, project_id, slot_pk):
    """
    Take an Assigned visit back from its SE: Planned again (B6b-P1; refused once
    started). POST only.

    Access: user_can_assign_om_visit — the O&M head and role Admin; see slot_assign.
    """
    project, slot, refusal = _manager_slot(request, project_id, slot_pk)
    if refusal:
        return refusal
    form = ResidentialVisitUnassignForm(request.POST)
    data = {}
    if form.is_valid():
        data = form.cleaned_data
        try:
            unassign_slot(project, request.user, slot.pk, data['expected_status'])
        except VisitRefused as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, 'Visit unassigned; it is planned again.')
    else:
        messages.error(request, ' '.join(e for errors in form.errors.values() for e in errors))
    return redirect(_back_url(project, slot, data))


@login_required
def my_work(request):
    """
    "My O&M work" (B6b-P11, the rename of "My O&M tickets"): two sections. Visits — the
    slots this Site Engineer holds now (Assigned / In progress, soonest due first, with
    overdue days), then the ones they finished in the last DONE_RECENT_DAYS days. Tickets —
    those held now, then every other ticket they ever held (B3a's list). Every row opens
    the visit or ticket page only, never the site (RR-4).

    Access: user_can_view_my_om_tickets — an active Site Engineer; 403 for every other
    role. Two queries whatever the number of visits and tickets.
    """
    # B6b-P11 / B3a-P10: the Site Engineer's own list; other roles work from the queues.
    if not user_can_view_my_om_tickets(request.user):
        return HttpResponseForbidden()
    profile = request.user.profile
    now = timezone.now()
    today = timezone.localdate(now)
    # The slots held now, and those done in the last 30 days, that this SE holds (a Done
    # slot keeps its SE). One query with the site, type and visit; a deleted site's visits
    # are not listed (the visit page would 404 for them).
    slots = list(
        S.objects.filter(assigned_to=profile, line__project__is_deleted=False)
        .filter(Q(status__in=S.HELD_STATUSES)
                | Q(status=S.DONE, visit__submitted_at__gte=now - timedelta(days=DONE_RECENT_DAYS)))
        .select_related('line__project', 'line__visit_type', 'visit')
        .order_by('current_due', 'pk'))
    for slot in slots:
        slot.days_overdue = ((today - slot.current_due).days
                             if slot.status in S.HELD_STATUSES and slot.current_due < today
                             else 0)
    visits_done = sorted((s for s in slots if s.status == S.DONE),
                         key=lambda s: s.visit.submitted_at, reverse=True)
    # Every ticket this engineer holds or ever held (the B3a "My O&M tickets" query);
    # distinct() because one ticket may name them on several events.
    tickets = annotate_timing(list(
        T.objects.filter(Q(assigned_to=profile) | Q(events__assignee=profile)).distinct()
        .select_related('project', 'assigned_to__user')
        .order_by('-raised_at', '-pk')), now)
    current = [t for t in tickets
               if t.assigned_to_id == profile.pk and t.status in T.HELD_STATUSES]
    current_pks = {t.pk for t in current}
    return render(request, 'projects/om/my_work.html', {
        'visits_now':  [s for s in slots if s.status in S.HELD_STATUSES],
        'visits_done': visits_done,
        'done_days':   DONE_RECENT_DAYS,
        'current':     current,
        'past':        [t for t in tickets if t.pk not in current_pks],
    })
