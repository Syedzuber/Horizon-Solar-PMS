"""
O&M Residential tickets — OM-R-B3a (docs/om-residential-rulings.md RR-4, RR-6; the B3a
prompt's rulings B3a-P1 to B3a-P11 as amended by docs/om-r-b3a-preflight-answers.md).

A customer complaint on a handed-over Residential site — no generation, low generation,
damage, net meter or billing, other — logged by O&M, given to one Site Engineer, attended
within its priority's response target and closed with a remark and photos.

THE ASSIGNMENT GRANTS NO SITE VIEW (answer Q1 (c)). A Site Engineer holding a ticket
works through THIS module's pages only: the ticket page shows a read-only summary of the
site (code, customer, address, PM, DC capacity, handover state without files) and its
active equipment list. permissions._project_visibility() is untouched, so the site's own
pages, files and work gates answer for that engineer exactly as before.

STATES (B3a-P5): Open -> Assigned -> In progress -> Closed, Reopened back to Assigned (or
to Open when the engineer is no longer an active Site Engineer, answer 6), and Cancelled
from any unfinished state. Every change writes a ResidentialTicketEvent.

THE ONLY WRITERS of ResidentialTicket, ResidentialTicketEvent, ResidentialTicketPhoto and
OMPriorityTarget (after the seed): raise_ticket, assign_ticket, start_ticket,
add_ticket_update, close_ticket, reopen_ticket, cancel_ticket, change_ticket_priority,
save_targets and raise_ticket_from_visit. Each locks its row, re-asks its permission
helper under the lock, refuses when the ticket's status is not the one the person saw
(`expected_status`), applies a conditional update and writes the event in the same
transaction.

OM-R-B6b. raise_ticket_from_visit() is the SYSTEM writer a submitted maintenance visit
calls for its No answers (B6b-P8): it does not ask raise_ticket's staff gate, which stays
as it was — the visit's submit writer has already asked user_can_act_on_om_visit under the
project lock. change_ticket_priority() is the staff priority change (B6b-P9, answer 15).

PHOTOS (B3a-P8, answers 11-12): the QA/QC visit photo check (jpg / jpeg / png, 20 MB,
MIME matching the extension) PLUS the challan documents' first-bytes check, stored under
the CHECKED type in the private bills bucket at <site>/om-ticket/<uuid>.<ext>, opened by a
link signed at the click (ticket_photo). At most 5 per action; at least 1 on close.

NO NOTIFICATIONS (B3a-P11: until B7 the O&M head tells the engineer by phone) and NO
ActivityLog lines (answer 13): the event table is the ticket's history.

A separate module from views.py, as om_equipment.py is. It imports views (for
_active_project) and qaqc_views (the visit photo check); om_residential imports it for the
card's and the O&M list's ticket counts; views never imports it.
"""

import logging
import math
from datetime import timedelta

from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Prefetch, Q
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
    OMPriorityTargetsForm, ResidentialTicketAssignForm, ResidentialTicketCancelForm,
    ResidentialTicketCloseForm, ResidentialTicketPriorityForm, ResidentialTicketRaiseForm,
    ResidentialTicketReopenForm, ResidentialTicketStartForm, ResidentialTicketUpdateForm,
)
from .models import (
    OM_PRIORITY_CHOICES, OM_PRIORITY_MEDIUM, OMPriorityTarget, Project, ResidentialEquipment,
    ResidentialHandover, ResidentialTicket, ResidentialTicketEvent, ResidentialTicketPhoto,
    ResidentialVisit, UserProfile,
)
from .om_equipment import warranty_start
from .permissions import (
    om_residential_candidate, om_ticket_holder_ok, user_can_assign_om_ticket,
    user_can_cancel_om_ticket, user_can_change_ticket_priority, user_can_close_om_ticket,
    user_can_edit_om_targets, user_can_read_om_visit,
    user_can_raise_om_ticket, user_can_read_om_ticket, user_can_reopen_om_ticket,
    user_can_start_om_ticket, user_can_update_om_ticket, user_can_view_my_om_tickets,
    user_can_view_om_site_tickets, user_can_view_om_ticket_queue, user_can_view_project,
)
from .qaqc_views import QaqcVisitRefused, validate_visit_photo
from .site_pm import refuse_site_view_404
from .views import _active_project

logger = logging.getLogger(__name__)

T = ResidentialTicket
EV = ResidentialTicketEvent

#: The bucket folder between the site and the file (build_design_path's `kind`).
TICKET_PHOTO_KIND = 'om-ticket'
#: Answer 12: the most photos one action may carry.
TICKET_PHOTOS_MAX = 5
#: The Closed tab shows the latest this many tickets (newest first), so the page stays
#: one query whatever the history grows to.
QUEUE_CLOSED_LIMIT = 200

STALE_REFUSAL = ('This ticket is now {status}: someone changed it while you were looking. '
                 'Nothing was saved — the page below shows it as it is now.')
STORAGE_OFF = ('Ticket photos cannot be stored right now: the private bills bucket is not '
               'configured. Nothing was saved.')
NOT_A_CANDIDATE = ('Tickets can be raised only on a Residential site that is Active and '
                   'commissioned or handed over.')

#: The queue's tabs (B3a-P10, answer 8): key -> heading.
QUEUE_TABS = (
    ('open', 'Open / Assigned'),
    ('in_progress', 'In progress'),
    ('late', 'Late'),
    ('closed', 'Closed'),
)


class TicketRefused(Exception):
    """A rule refused a ticket action. str(exc) is the message for the person."""


# ---------------------------------------------------------------------------
# Photos — private bills bucket, the QA/QC visit pattern plus a first-bytes check
# ---------------------------------------------------------------------------

def check_ticket_photos(files, *, required):
    """Check every photo of one action before any is stored (answers 11-12). Returns
    [(file, checked content type)]; raises TicketRefused naming the file.

    The QA/QC visit rules first (validate_visit_photo: jpg / jpeg / png, not empty, at most
    20 MB, a MIME type matching the extension), then validate_dc_document's first-bytes
    check, which also returns the type the object is stored under — never the browser's
    claim, so a signed link opens the image instead of downloading it (the B1 fix)."""
    files = [f for f in files if f]
    if len(files) > TICKET_PHOTOS_MAX:
        raise TicketRefused(f'At most {TICKET_PHOTOS_MAX} photos at a time — '
                            f'{len(files)} were chosen.')
    if required and not files:
        raise TicketRefused('Add at least one photo of the finished work.')
    checked = []
    for upload in files:
        try:
            validate_visit_photo(upload)
        except QaqcVisitRefused as exc:
            raise TicketRefused(f'{upload.name}: {exc}')
        try:
            content_type = validate_dc_document(upload)
        except DeliveryStorageError as exc:
            raise TicketRefused(str(exc))
        checked.append((upload, content_type))
    return checked


def store_ticket_photos(project, checked):
    """Store already-checked photos in the bills bucket under <site>/om-ticket/. Returns
    one dict per photo (file_name, bucket, path, content_type, size_kb); never a URL.
    All or nothing: when one upload fails, the ones already stored are removed and
    TicketRefused is raised, so no row ever points at a missing object."""
    if not checked:
        return []
    bucket = bills_bucket()
    if not bucket:
        raise TicketRefused(STORAGE_OFF)
    stored = []
    for upload, content_type in checked:
        path = build_design_path(project.project_id, TICKET_PHOTO_KIND, upload.name)
        try:
            upload.seek(0)
            _client().storage.from_(bucket).upload(
                path=path, file=upload.read(), file_options={'content-type': content_type})
        except Exception as exc:
            logger.error('Ticket photo upload failed — %s', exc)
            discard_unrecorded_ticket_photos(stored)
            raise TicketRefused(f'{upload.name}: upload failed ({type(exc).__name__}). '
                                f'Nothing was saved.')
        stored.append({'file_name': upload.name, 'bucket': bucket, 'path': path,
                       'content_type': content_type,
                       'size_kb': max(1, (upload.size or 0) // 1024)})
    return stored


def discard_unrecorded_ticket_photos(stored):
    """Remove photos a writer then refused or rolled back. Refuses any object a
    ResidentialTicketPhoto row records (a recorded photo is evidence), anything outside the
    bills bucket and anything outside an om-ticket folder, so a bill, COD or visit file in
    the same bucket is never reachable from here. Never raises."""
    removed = 0
    for item in stored or ():
        bucket, path = item.get('bucket'), item.get('path')
        if not bucket or not path or bucket != bills_bucket():
            continue
        if f'/{TICKET_PHOTO_KIND}/' not in path:
            continue
        if ResidentialTicketPhoto.objects.filter(bucket=bucket, path=path).exists():
            continue
        try:
            _client().storage.from_(bucket).remove([path])
            removed += 1
        except Exception as exc:
            logger.error('Ticket photo cleanup failed for %s/%s — %s', bucket, path, exc)
    return removed


def _write_photos(ticket, event, stored, profile):
    for item in stored:
        ResidentialTicketPhoto.objects.create(
            ticket=ticket, event=event, file_name=item['file_name'], bucket=item['bucket'],
            path=item['path'], content_type=item['content_type'], size_kb=item['size_kb'],
            uploaded_by=profile)


# ---------------------------------------------------------------------------
# Writers — the only writers of the ticket tables
# ---------------------------------------------------------------------------

def _lock_ticket(project, ticket_pk):
    """The ticket row, locked (FOR UPDATE OF the ticket only), with its project. Http404
    for a ticket that is not this site's."""
    ticket = (T.objects.select_for_update(of=('self',)).select_related('project')
              .filter(pk=ticket_pk, project=project).first())
    if ticket is None:
        raise Http404
    return ticket


def _check_expected(ticket, expected_status):
    """Refuse when the ticket is no longer in the state the person acted on (T3)."""
    if ticket.status != expected_status:
        raise TicketRefused(STALE_REFUSAL.format(status=ticket.get_status_display()))


def _conditional_update(ticket, expected_status, **fields):
    """Apply `fields` only if the ticket still has the status and holder read under the
    lock. Race: the WHERE on status and assigned_to makes the write conditional, so if the
    row lock were ever bypassed, two people acting at once cannot both win — the second
    updates 0 rows and is refused, and the first person's change is never overwritten."""
    updated = (T.objects.filter(pk=ticket.pk, status=expected_status,
                                assigned_to_id=ticket.assigned_to_id)
               .update(**fields))
    if updated != 1:
        raise TicketRefused(STALE_REFUSAL.format(status='changed'))
    for name, value in fields.items():
        setattr(ticket, name, value)


def _event(ticket, kind, from_status, to_status, profile, at, note='', assignee=None,
           previous_assignee=None):
    return EV.objects.create(ticket=ticket, kind=kind, from_status=from_status,
                             to_status=to_status, actor=profile, at=at, note=note,
                             assignee=assignee, previous_assignee=previous_assignee)


def raise_ticket(project, user, cleaned, stored_photos):
    """Raise a ticket from ResidentialTicketRaiseForm's cleaned_data (B3a-P2). Returns it.

    Locks the project row (the handover and equipment writers lock the same row) and asks
    user_can_raise_om_ticket under it, so the candidate state and the person's right are
    read at the moment of writing. Snapshots the priority's target hours and the response
    due time (B3a-P3, answer 9); raised_on is today's IST date (answer 10)."""
    with transaction.atomic():
        locked = Project.objects.select_for_update().get(pk=project.pk)
        # B3a-P1/P2: O&M ticket staff on a Residential O&M candidate; see the helper.
        if not user_can_raise_om_ticket(user, locked):
            if locked.project_type == 'Residential' and not om_residential_candidate(locked):
                raise TicketRefused(NOT_A_CANDIDATE)
            raise TicketRefused('You cannot raise a ticket on this site.')
        target = OMPriorityTarget.objects.filter(priority=cleaned['priority']).first()
        if target is None:
            raise TicketRefused('This priority has no response target set. Ask the O&M head '
                                'or the Admin to set one.')
        now = timezone.now()
        raised_on = timezone.localdate(now)
        if cleaned['reported_on'] > raised_on:
            raise TicketRefused('The reported date cannot be in the future.')
        profile = user.profile
        ticket = T.objects.create(
            project=locked, category=cleaned['category'], priority=cleaned['priority'],
            description=cleaned['description'],
            customer_contact_name=cleaned.get('customer_contact_name', ''),
            customer_contact_phone=cleaned.get('customer_contact_phone', ''),
            reported_on=cleaned['reported_on'], raised_on=raised_on, raised_by=profile,
            raised_at=now, target_hours=target.hours,
            response_due_at=now + timedelta(hours=target.hours), status=T.OPEN)
        event = _event(ticket, EV.RAISE, '', T.OPEN, profile, now)
        _write_photos(ticket, event, stored_photos, profile)
        return ticket


def raise_ticket_from_visit(locked_project, visit, profile, no_points, visit_path, now):
    """Raise the ONE ticket for a maintenance visit's No answers (OM-R-B6b, B6b-P8, answers
    5-7). A system writer: called only by om_visits.submit_visit(), inside its transaction,
    which holds the project row lock and has already asked user_can_act_on_om_visit for
    `profile` (the submitting Site Engineer). raise_ticket's staff gate is not asked and
    not weakened; and the O&M candidate rule is skipped on purpose (answer 7): an In
    progress visit may be submitted after the site left Active, and the fault it found
    must still be followed up.

    The ticket: category Other, priority Medium with Medium's target snapshot as usual,
    Open (unassigned), source 'visit', raised_by the SE (who gains no ticket right from
    it: user_can_cancel_om_ticket skips the raiser term for visit tickets, answer 4),
    reported on the visit date, the customer name from the submit as contact. The
    description lists each No point with its remark and the visit's address.

    `no_points` is [(point text, remark)] in checklist order; `visit_path` the visit
    page's path. Raises TicketRefused when Medium has no target row (then the submit rolls
    back). Returns the ticket."""
    target = OMPriorityTarget.objects.filter(priority=OM_PRIORITY_MEDIUM).first()
    if target is None:
        raise TicketRefused('The Medium priority has no response target set, so the ticket '
                            'for the No answers cannot be raised. Ask the O&M head or the '
                            'Admin to set one. Nothing was saved.')
    slot = visit.slot
    lines = [f'Raised from the {slot.line.visit_type.name} visit due '
             f'{slot.current_due:%d %b %Y}, done on {visit.visit_date:%d %b %Y}.', '',
             f'{len(no_points)} point{"s" if len(no_points) != 1 else ""} answered No:']
    lines += [f'{n}. {text} — {remark}' for n, (text, remark) in enumerate(no_points, start=1)]
    lines += ['', f'Visit: {visit_path}']
    ticket = T.objects.create(
        project=locked_project, source=T.SOURCE_VISIT, category=T.CATEGORY_OTHER,
        priority=OM_PRIORITY_MEDIUM, description='\n'.join(lines),
        customer_contact_name=visit.customer_name, reported_on=visit.visit_date,
        raised_on=timezone.localdate(now), raised_by=profile, raised_at=now,
        target_hours=target.hours, response_due_at=now + timedelta(hours=target.hours),
        status=T.OPEN)
    _event(ticket, EV.RAISE, '', T.OPEN, profile, now)
    return ticket


def change_ticket_priority(project, user, ticket_pk, expected_status, priority, note):
    """Change an unfinished ticket's priority with a note (OM-R-B6b, B6b-P9 as changed by
    answer 15). The status does not change.

    Before the ticket is attended, the response is re-timed: target_hours becomes the new
    priority's current OMPriorityTarget and response_due_at = raised_at + that target —
    which may already be past (then the ticket shows overdue at once). After it is
    attended the response was already measured: target, due and the late result stay
    frozen, and the event says so (due_kept). The event records old and new priority and
    due either way."""
    with transaction.atomic():
        ticket = _lock_ticket(project, ticket_pk)
        # B6b-P9: O&M ticket staff on an unfinished ticket; see user_can_change_ticket_priority.
        if not user_can_change_ticket_priority(user, ticket):
            raise TicketRefused("You cannot change this ticket's priority.")
        _check_expected(ticket, expected_status)
        if priority not in dict(OM_PRIORITY_CHOICES):
            raise TicketRefused('Choose High, Medium or Low.')
        if priority == ticket.priority:
            raise TicketRefused(f'The ticket is already {ticket.get_priority_display()}.')
        old_priority, old_due = ticket.priority, ticket.response_due_at
        fields = {'priority': priority}
        due_kept = ticket.attended_at is not None
        if not due_kept:
            target = OMPriorityTarget.objects.filter(priority=priority).first()
            if target is None:
                raise TicketRefused('This priority has no response target set. Ask the O&M '
                                    'head or the Admin to set one.')
            fields.update(target_hours=target.hours,
                          response_due_at=ticket.raised_at + timedelta(hours=target.hours))
        _conditional_update(ticket, ticket.status, **fields)
        EV.objects.create(ticket=ticket, kind=EV.PRIORITY, from_status=ticket.status,
                          to_status=ticket.status, actor=user.profile, at=timezone.now(),
                          note=note, old_priority=old_priority, new_priority=priority,
                          old_due_at=old_due, new_due_at=ticket.response_due_at,
                          due_kept=due_kept)
        return ticket


def assign_ticket(project, user, ticket_pk, expected_status, assignee):
    """Assign an Open ticket, or reassign an Assigned / In progress one, to one active Site
    Engineer (B3a-P6). The ticket becomes Assigned; a reassigned engineer loses the
    ticket's authority in the same commit (user_can_act_on_om_ticket reads assigned_to).
    The first response time is kept (answer 7)."""
    with transaction.atomic():
        ticket = _lock_ticket(project, ticket_pk)
        # B3a-P6: O&M staff, on an unfinished ticket; see user_can_assign_om_ticket.
        if not user_can_assign_om_ticket(user, ticket):
            raise TicketRefused('You cannot assign this ticket.')
        _check_expected(ticket, expected_status)
        se = UserProfile.objects.select_related('user').filter(pk=assignee.pk).first()
        # B3a-P6: only an active Site Engineer may be given a ticket.
        if not om_ticket_holder_ok(se):
            raise TicketRefused('Only an active Site Engineer can be given a ticket.')
        if ticket.status in T.HELD_STATUSES and ticket.assigned_to_id == se.pk:
            raise TicketRefused(f'This ticket is already with {_name(se)}.')
        previous = ticket.assigned_to if ticket.status in T.HELD_STATUSES else None
        kind = EV.REASSIGN if previous is not None else EV.ASSIGN
        from_status = ticket.status
        now = timezone.now()
        _conditional_update(ticket, from_status, status=T.ASSIGNED, assigned_to=se)
        _event(ticket, kind, from_status, T.ASSIGNED, user.profile, now,
               assignee=se, previous_assignee=previous)
        return ticket


def start_ticket(project, user, ticket_pk, expected_status):
    """The assigned Site Engineer moves the ticket to In progress (answer 15). The first
    start is when the ticket was attended (B3a-P4); a later start keeps it (answer 7)."""
    with transaction.atomic():
        ticket = _lock_ticket(project, ticket_pk)
        # Answer 15: the assigned Site Engineer only; see user_can_start_om_ticket.
        if not user_can_start_om_ticket(user, ticket):
            raise TicketRefused('Only the Site Engineer the ticket is assigned to can start it.')
        _check_expected(ticket, expected_status)
        now = timezone.now()
        fields = {'status': T.IN_PROGRESS}
        if ticket.attended_at is None:
            fields.update(attended_at=now, attended_by=user.profile)
        _conditional_update(ticket, T.ASSIGNED, **fields)
        _event(ticket, EV.START, T.ASSIGNED, T.IN_PROGRESS, user.profile, now)
        return ticket


def add_ticket_update(project, user, ticket_pk, expected_status, note, stored_photos):
    """Add an update — a note and optional photos — to an Assigned or In progress ticket
    (answer 15). The status does not change; the event records the note."""
    with transaction.atomic():
        ticket = _lock_ticket(project, ticket_pk)
        # Answer 15: the assigned Site Engineer or O&M staff; see user_can_update_om_ticket.
        if not user_can_update_om_ticket(user, ticket):
            raise TicketRefused('You cannot add an update to this ticket.')
        _check_expected(ticket, expected_status)
        event = _event(ticket, EV.UPDATE, ticket.status, ticket.status, user.profile,
                       timezone.now(), note=note)
        _write_photos(ticket, event, stored_photos, user.profile)
        return ticket


def close_ticket(project, user, ticket_pk, expected_status, remark, stored_photos):
    """Close an Assigned or In progress ticket with a remark and at least one photo
    (B3a-P8). A close before any start is when the ticket was attended (answer 15)."""
    if not stored_photos:
        raise TicketRefused('Add at least one photo of the finished work.')
    with transaction.atomic():
        ticket = _lock_ticket(project, ticket_pk)
        # B3a-P8: the assigned Site Engineer or O&M staff; see user_can_close_om_ticket.
        if not user_can_close_om_ticket(user, ticket):
            raise TicketRefused('You cannot close this ticket.')
        _check_expected(ticket, expected_status)
        now = timezone.now()
        from_status = ticket.status
        fields = {'status': T.CLOSED, 'closed_at': now, 'closed_by': user.profile,
                  'close_remark': remark}
        if ticket.attended_at is None:
            fields.update(attended_at=now, attended_by=user.profile)
        _conditional_update(ticket, from_status, **fields)
        event = _event(ticket, EV.CLOSE, from_status, T.CLOSED, user.profile, now, note=remark)
        _write_photos(ticket, event, stored_photos, user.profile)
        return ticket


def reopen_ticket(project, user, ticket_pk, expected_status, reason):
    """Reopen a Closed ticket with a reason (B3a-P9). Back to Assigned with the same Site
    Engineer while they may still hold tickets; otherwise to Open, unassigned, with the
    previous engineer named on the event (answer 6). The close fields are cleared — the
    close event keeps them — and attended_at is kept (answer 7)."""
    with transaction.atomic():
        ticket = _lock_ticket(project, ticket_pk)
        # B3a-P9: O&M staff, not the engineer; see user_can_reopen_om_ticket.
        if not user_can_reopen_om_ticket(user, ticket):
            raise TicketRefused('You cannot reopen this ticket.')
        _check_expected(ticket, expected_status)
        holder = (UserProfile.objects.select_related('user')
                  .filter(pk=ticket.assigned_to_id).first())
        back_to = holder if om_ticket_holder_ok(holder) else None
        to_status = T.ASSIGNED if back_to is not None else T.OPEN
        now = timezone.now()
        _conditional_update(ticket, T.CLOSED, status=to_status, assigned_to=back_to,
                            closed_at=None, closed_by=None, close_remark='')
        _event(ticket, EV.REOPEN, T.CLOSED, to_status, user.profile, now, note=reason,
               assignee=back_to, previous_assignee=holder)
        return ticket


def cancel_ticket(project, user, ticket_pk, expected_status, note):
    """Cancel an unfinished ticket raised in error, with a note (B3a-P5). It leaves the
    response figures; the holder stays on the row as history, with no authority."""
    with transaction.atomic():
        ticket = _lock_ticket(project, ticket_pk)
        # B3a-P5: its raiser, the O&M head or role Admin; see user_can_cancel_om_ticket.
        if not user_can_cancel_om_ticket(user, ticket):
            raise TicketRefused('You cannot cancel this ticket.')
        _check_expected(ticket, expected_status)
        now = timezone.now()
        from_status = ticket.status
        _conditional_update(ticket, from_status, status=T.CANCELLED, cancelled_at=now,
                            cancelled_by=user.profile, cancel_note=note)
        _event(ticket, EV.CANCEL, from_status, T.CANCELLED, user.profile, now, note=note)
        return ticket


def save_targets(user, hours_by_priority):
    """Save the three response targets (B3a-P3). Saving confirms all three, so each row
    records who saved it and stops showing "placeholder"; tickets already raised keep
    their snapshot. Returns the priorities whose hours changed."""
    with transaction.atomic():
        # B3a-P3: the O&M head, Admin and CEO; see user_can_edit_om_targets.
        if not user_can_edit_om_targets(user):
            raise TicketRefused('You cannot change the response targets.')
        rows = list(OMPriorityTarget.objects.select_for_update().order_by('pk'))
        now, changed = timezone.now(), []
        for row in rows:
            hours = hours_by_priority.get(row.priority)
            if hours is None:
                continue
            if hours != row.hours:
                changed.append(row.priority)
            # Race: none left — the rows are locked above, so two people saving at once
            # apply one after the other and the later save is the one that stands.
            OMPriorityTarget.objects.filter(pk=row.pk).update(
                hours=hours, updated_by=user.profile, updated_at=now)
        return changed


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------

def _name(profile):
    if profile is None:
        return ''
    return profile.user.get_full_name() or profile.user.username


def _hours_up(delta):
    """A positive timedelta in whole hours, rounded up (a 10-minute lateness is 1 h)."""
    return max(1, math.ceil(delta.total_seconds() / 3600))


def _duration_text(delta):
    hours = _hours_up(delta)
    return f'{hours} h' if hours < 48 else f'{hours // 24} d {hours % 24} h'


def annotate_timing(tickets, now=None):
    """Set the response and resolution figures each list and page shows (B3a-P4, answer
    8), from columns already loaded — no query:

      response_late_h    attended after response_due_at: hours late (the badge)
      response_overdue_h not attended, unfinished and past due: hours overdue (Late tab)
      resolution_text    Closed: raised -> latest close
      assignee_inactive  Assigned / In progress with a holder who may no longer hold
                         tickets (needs assigned_to__user loaded)
    """
    now = now or timezone.now()
    for t in tickets:
        t.response_late_h = (_hours_up(t.attended_at - t.response_due_at)
                             if t.attended_at and t.attended_at > t.response_due_at else None)
        t.response_overdue_h = (_hours_up(now - t.response_due_at)
                                if (t.attended_at is None and t.status in (T.OPEN, T.ASSIGNED)
                                    and now > t.response_due_at) else None)
        t.resolution_text = (_duration_text(t.closed_at - t.raised_at)
                             if t.status == T.CLOSED and t.closed_at else '')
        t.assignee_inactive = (t.status in T.HELD_STATUSES
                               and not om_ticket_holder_ok(t.assigned_to))
    return tickets


def _late_q(now):
    """Answer 8: not yet attended and past its response due time (Open or Assigned —
    an In progress ticket has been attended by definition)."""
    return Q(status__in=(T.OPEN, T.ASSIGNED), attended_at__isnull=True,
             response_due_at__lt=now)


def ticket_counts(project, now=None):
    """{'open': unfinished tickets, 'late': of those, past due and not attended} for one
    site — ONE query, the Handover & AMC card's whole ticket cost (T4)."""
    now = now or timezone.now()
    return T.objects.filter(project=project).aggregate(
        open=Count('pk', filter=Q(status__in=T.LIVE_STATUSES)),
        late=Count('pk', filter=_late_q(now)))


def open_ticket_counts(project_pks):
    """{project pk: unfinished ticket count} for the O&M list's column — ONE grouped query
    whatever the number of sites; sites with none are absent."""
    if not project_pks:
        return {}
    return dict(T.objects.filter(project__in=project_pks, status__in=T.LIVE_STATUSES)
                .values_list('project_id').annotate(n=Count('pk')).order_by())


def ticket_card_context(project, user, *, is_staff=None):
    """The Handover & AMC card's ticket line (B3a-P10): "Tickets: N open · N late" and the
    link to the site's tickets, drawn only for someone who may read them (answer 3).

    `is_staff` is the card's own user_can_record_residential_handover() answer when it
    computed one — the same people as user_is_om_ticket_staff on a site the viewer can see
    (tests_om_r_b3a pins this) — so the line costs ONE query for a reader and none for
    anyone else."""
    if not user_can_view_om_site_tickets(user, project, is_staff=is_staff):
        return {'ticket_line': None}
    return {'ticket_line': ticket_counts(project)}


def _site_summary(project):
    """The read-only site summary on a ticket page (answer Q1 (c)): what a complaint visit
    needs, nothing more. Two queries: the active handover (its two dates only) and the
    active equipment, each item's warranty start computed from that handover (B2-P2). No
    files, tasks, money or challans."""
    handover = (ResidentialHandover.objects
                .filter(project=project, withdrawn_at__isnull=True)
                .only('pk', 'project_id', 'commissioning_date', 'recorded_at')
                .first())
    equipment = list(ResidentialEquipment.objects
                     .filter(project=project, voided_at__isnull=True)
                     .order_by('item_type', 'serial_normalised', 'pk'))
    for item in equipment:
        item.warranty_start_date, item.warranty_source = warranty_start(item, handover)
    return {'handover': handover, 'equipment': equipment}


# ---------------------------------------------------------------------------
# Screens
# ---------------------------------------------------------------------------

def _ticket_site(project_id):
    """The site for a ticket screen: a deleted site is a 404 (_active_project), and so is
    any site that is not Residential, where tickets do not exist."""
    project = _active_project(project_id, select_related=('assigned_pm__user',))
    if project.project_type != 'Residential':
        raise Http404
    return project


def _readable_ticket(request, project_id, ticket_pk):
    """(project, ticket) for a ticket screen, or Http404 — for a ticket that is not this
    site's AND for one the person may not read (answer 3), so a forwarded link reveals
    nothing. The ticket page never asks for a view of the site (answer Q1 (c))."""
    project = _ticket_site(project_id)
    ticket = (T.objects.select_related(
                  'project', 'raised_by__user', 'assigned_to__user', 'attended_by__user',
                  'closed_by__user', 'cancelled_by__user')
              .filter(pk=ticket_pk, project=project).first())
    # Answer 3: O&M staff, the CEO, Admin, and the Site Engineer who holds or held it.
    if ticket is None or not user_can_read_om_ticket(request.user, ticket):
        raise Http404
    return project, ticket


def _detail_url(project, ticket):
    return reverse('om_ticket_detail', args=[project.project_id, ticket.pk])


@login_required
def site_tickets(request, project_id):
    """
    A Residential site's tickets, newest first, with status, priority, response and the
    holder; "Raise ticket" for whoever may raise here.

    Access: user_can_view_om_site_tickets — O&M staff (the O&M head, Admin, the site's PM
    and coordinators) and the CEO. A viewer of the site outside that list (Finance, BD,
    SCM, a Site Engineer) gets 403; anyone who cannot see the site gets the site 404.
    Site Engineers read their own tickets from "My O&M tickets" (answer 4).

    One query for any number of tickets: the tickets with their holders and raisers.
    """
    project = _ticket_site(project_id)
    # Answer 3: O&M staff and the CEO; everyone else is refused — 403 if they see the site.
    if not user_can_view_om_site_tickets(request.user, project):
        if user_can_view_project(request.user, project):
            return HttpResponseForbidden('Tickets on this site are for O&M and the site team.')
        return refuse_site_view_404(request, project)
    tickets = annotate_timing(list(
        T.objects.filter(project=project)
        .select_related('assigned_to__user', 'raised_by__user')
        .order_by('-raised_at', '-pk')))
    return render(request, 'projects/om/tickets_site.html', {
        'project':     project,
        'tickets':     tickets,
        'can_raise':   user_can_raise_om_ticket(request.user, project),
        'can_targets': user_can_edit_om_targets(request.user),
    })


@login_required
def ticket_raise(request, project_id):
    """
    Raise a ticket (B3a-P2): category, priority, description, the customer's contact as
    reported, the reported date (default today) and up to 5 photos. GET shows the form;
    POST checks the photos, stores them, then raises through raise_ticket(); a refused
    raise removes the photos it stored.

    Access: user_can_raise_om_ticket — O&M staff on a Residential O&M candidate (B3a-P1).
    403 for other readers and on a site that is no longer a candidate; the site 404 for
    anyone who cannot see the ticket list or the site.
    """
    project = _ticket_site(project_id)
    # B3a-P1/P2: O&M staff on a candidate; see user_can_raise_om_ticket.
    if not user_can_raise_om_ticket(request.user, project):
        if user_can_view_om_site_tickets(request.user, project):
            return HttpResponseForbidden(NOT_A_CANDIDATE if not om_residential_candidate(project)
                                         else 'You cannot raise a ticket on this site.')
        if user_can_view_project(request.user, project):
            return HttpResponseForbidden('You cannot raise a ticket on this site.')
        return refuse_site_view_404(request, project)
    form = ResidentialTicketRaiseForm(request.POST or None,
                                      initial={'reported_on': timezone.localdate()})
    if request.method == 'POST' and form.is_valid():
        stored = []
        try:
            checked = check_ticket_photos(request.FILES.getlist('photos'), required=False)
            stored = store_ticket_photos(project, checked)
            ticket = raise_ticket(project, request.user, form.cleaned_data, stored)
        except TicketRefused as exc:
            discard_unrecorded_ticket_photos(stored)
            form.add_error(None, str(exc))
        else:
            messages.success(request, f'Ticket {ticket.pk} raised. Assign it to a Site '
                                      f'Engineer below.')
            return redirect(_detail_url(project, ticket))
    return render(request, 'projects/om/ticket_raise.html', {
        'project': project, 'form': form, 'photos_max': TICKET_PHOTOS_MAX,
        'today': timezone.localdate(),
    })


def _detail_context(request, project, ticket, *, bound=None, action_errors=None):
    """Everything the ticket page draws. `bound` carries the form of an action that was
    refused, so the person's text stays in the box with the reason above it.

    Queries beyond the ticket: the events with their people and photos (two), the site
    summary (two or three), the assign form's Site Engineers only for someone who may
    assign, and the overview link check."""
    user = request.user
    annotate_timing([ticket])
    events = list(ticket.events.select_related('actor__user', 'assignee__user',
                                               'previous_assignee__user')
                  .prefetch_related(Prefetch('photos',
                                             queryset=ResidentialTicketPhoto.objects.order_by('pk')))
                  .order_by('at', 'pk'))
    can = {
        'assign': user_can_assign_om_ticket(user, ticket),
        'start':  user_can_start_om_ticket(user, ticket),
        'update': user_can_update_om_ticket(user, ticket),
        'close':  user_can_close_om_ticket(user, ticket),
        'reopen': user_can_reopen_om_ticket(user, ticket),
        'cancel': user_can_cancel_om_ticket(user, ticket),
        'priority': user_can_change_ticket_priority(user, ticket),
    }
    initial = {'expected_status': ticket.status}
    forms = {
        'assign': ResidentialTicketAssignForm(initial=initial) if can['assign'] else None,
        'start':  ResidentialTicketStartForm(initial=initial),
        'update': ResidentialTicketUpdateForm(initial=initial),
        'close':  ResidentialTicketCloseForm(initial=initial),
        'reopen': ResidentialTicketReopenForm(initial=initial),
        'cancel': ResidentialTicketCancelForm(initial=initial),
        'priority': ResidentialTicketPriorityForm(initial=initial),
    }
    if bound is not None:
        name, form = bound
        forms[name] = form
    # OM-R-B6b: a ticket raised by a visit links back to it, for whoever may read the
    # visit (one query, visit tickets only).
    from_visit = None
    if ticket.source == T.SOURCE_VISIT:
        from_visit = (ResidentialVisit.objects.select_related('slot__line__visit_type')
                      .filter(ticket=ticket).first())
        if from_visit is not None and not user_can_read_om_visit(user, from_visit.slot, project):
            from_visit = None
    return {
        'from_visit':     from_visit,
        'project':        project,
        'ticket':         ticket,
        'events':         events,
        'can':            can,
        'forms':          forms,
        'action_errors':  action_errors or {},
        'photos_max':     TICKET_PHOTOS_MAX,
        # Only people who can see the site get the link to it; a Site Engineer working
        # from the ticket gets none (answer Q1 (c)).
        'show_site_link': user_can_view_project(user, project),
        **_site_summary(project),
    }


@login_required
def ticket_detail(request, project_id, ticket_pk):
    """
    One ticket (phone first): what was reported, its priority and response (due, attended,
    "Response late by N h"), its holder, the read-only site summary and equipment list
    (answer Q1 (c)), every event with its photos, and the actions this person may take.

    Access: user_can_read_om_ticket — O&M staff, the CEO, Admin, and the Site Engineer who
    holds or held it; a 404 for everyone else. Actions are drawn per their helpers and
    re-checked by each action URL and writer.
    """
    project, ticket = _readable_ticket(request, project_id, ticket_pk)
    return render(request, 'projects/om/ticket_detail.html',
                  _detail_context(request, project, ticket))


#: action -> (form class, permission helper, refusal, photo rule: None / 'optional' / 'required')
_ACTIONS = {
    'assign': (ResidentialTicketAssignForm, user_can_assign_om_ticket,
               'You cannot assign this ticket.', None),
    'start':  (ResidentialTicketStartForm, user_can_start_om_ticket,
               'Only the Site Engineer the ticket is assigned to can start it.', None),
    'update': (ResidentialTicketUpdateForm, user_can_update_om_ticket,
               'You cannot add an update to this ticket.', 'optional'),
    'close':  (ResidentialTicketCloseForm, user_can_close_om_ticket,
               'You cannot close this ticket.', 'required'),
    'reopen': (ResidentialTicketReopenForm, user_can_reopen_om_ticket,
               'You cannot reopen this ticket.', None),
    'cancel': (ResidentialTicketCancelForm, user_can_cancel_om_ticket,
               'You cannot cancel this ticket.', None),
    'priority': (ResidentialTicketPriorityForm, user_can_change_ticket_priority,
                 "You cannot change this ticket's priority.", None),
}

_DONE = {
    'assign': 'Ticket assigned to {assignee}.',
    'start':  'Ticket started.',
    'update': 'Update added.',
    'close':  'Ticket closed.',
    'reopen': 'Ticket reopened.',
    'cancel': 'Ticket cancelled.',
    'priority': 'Priority changed.',
}


def _run_action(request, project_id, ticket_pk, action):
    """The shared POST handler for the six ticket actions: 404 for anyone who may not read
    the ticket, 403 for a reader the action's helper refuses, then the form, the photos
    (checked, then stored), and the writer — which asks the helper again under its lock
    and refuses a ticket that moved on (expected_status). A refused action redraws the
    ticket page with the reason and the person's text kept; stored photos are removed."""
    project, ticket = _readable_ticket(request, project_id, ticket_pk)
    form_class, allowed, refusal, photo_rule = _ACTIONS[action]
    # Each action's own helper says who may take it (see its docstring); a reader the
    # helper refuses — the CEO, a past Site Engineer, another role — is refused here.
    if not allowed(request.user, ticket):
        return HttpResponseForbidden(refusal)
    form = form_class(request.POST)
    stored = []
    try:
        if not form.is_valid():
            raise TicketRefused('')
        data = form.cleaned_data
        expected = data['expected_status']
        if photo_rule is not None:
            checked = check_ticket_photos(request.FILES.getlist('photos'),
                                          required=photo_rule == 'required')
            stored = store_ticket_photos(project, checked)
        if action == 'assign':
            assign_ticket(project, request.user, ticket.pk, expected, data['assignee'])
        elif action == 'start':
            start_ticket(project, request.user, ticket.pk, expected)
        elif action == 'update':
            add_ticket_update(project, request.user, ticket.pk, expected, data['note'], stored)
        elif action == 'close':
            close_ticket(project, request.user, ticket.pk, expected, data['close_remark'],
                         stored)
        elif action == 'reopen':
            reopen_ticket(project, request.user, ticket.pk, expected, data['reason'])
        elif action == 'cancel':
            cancel_ticket(project, request.user, ticket.pk, expected, data['note'])
        elif action == 'priority':
            change_ticket_priority(project, request.user, ticket.pk, expected,
                                   data['priority'], data['note'])
    except TicketRefused as exc:
        discard_unrecorded_ticket_photos(stored)
        if str(exc):
            form.add_error(None, str(exc))
        # Re-read: the ticket may have moved on, and the page must show it as it is now.
        project, ticket = _readable_ticket(request, project_id, ticket_pk)
        return render(request, 'projects/om/ticket_detail.html',
                      _detail_context(request, project, ticket, bound=(action, form),
                                      action_errors={action: True}))
    except Exception:
        discard_unrecorded_ticket_photos(stored)
        raise
    assignee = form.cleaned_data.get('assignee')
    messages.success(request, _DONE[action].format(assignee=_name(assignee)))
    return redirect(_detail_url(project, ticket))


@login_required
@require_POST
def ticket_assign(request, project_id, ticket_pk):
    """Assign or reassign the ticket to one active Site Engineer (B3a-P6). POST only.
    Access: user_can_assign_om_ticket — O&M staff on an unfinished ticket."""
    return _run_action(request, project_id, ticket_pk, 'assign')


@login_required
@require_POST
def ticket_start(request, project_id, ticket_pk):
    """Move the ticket to In progress (answer 15). POST only. Access:
    user_can_start_om_ticket — the assigned Site Engineer, from Assigned."""
    return _run_action(request, project_id, ticket_pk, 'start')


@login_required
@require_POST
def ticket_update(request, project_id, ticket_pk):
    """Add an update: a note and up to 5 photos (answer 15). POST only. Access:
    user_can_update_om_ticket — the assigned Site Engineer or O&M staff."""
    return _run_action(request, project_id, ticket_pk, 'update')


@login_required
@require_POST
def ticket_close(request, project_id, ticket_pk):
    """Close with a remark and 1-5 photos (B3a-P8). POST only. Access:
    user_can_close_om_ticket — the assigned Site Engineer or O&M staff."""
    return _run_action(request, project_id, ticket_pk, 'close')


@login_required
@require_POST
def ticket_reopen(request, project_id, ticket_pk):
    """Reopen a Closed ticket with a reason (B3a-P9). POST only. Access:
    user_can_reopen_om_ticket — O&M staff, not the Site Engineer."""
    return _run_action(request, project_id, ticket_pk, 'reopen')


@login_required
@require_POST
def ticket_cancel(request, project_id, ticket_pk):
    """Cancel a ticket raised in error, with a note (B3a-P5). POST only. Access:
    user_can_cancel_om_ticket — its raiser, the O&M head or role Admin."""
    return _run_action(request, project_id, ticket_pk, 'cancel')


@login_required
@require_POST
def ticket_priority(request, project_id, ticket_pk):
    """Change the ticket's priority with a note (OM-R-B6b, B6b-P9, answer 15). POST only.
    Access: user_can_change_ticket_priority — O&M ticket staff (the O&M head, the site's PM
    or a coordinator, Admin) on an unfinished ticket."""
    return _run_action(request, project_id, ticket_pk, 'priority')


@login_required
def ticket_photo(request, project_id, ticket_pk, photo_pk):
    """
    One ticket photo: a redirect to a link signed now (bill_pdf_url, the QA/QC visit
    photo pattern). The page signs nothing; each <img> asks here.

    Access: whoever may read the ticket (user_can_read_om_ticket). 404 for everyone else,
    for a photo that is not this ticket's, and when no link can be signed — an image tag
    cannot follow a redirect to a page with a message.
    """
    project, ticket = _readable_ticket(request, project_id, ticket_pk)
    photo = ticket.photos.filter(pk=photo_pk).first()
    if photo is None:
        raise Http404
    url = bill_pdf_url(photo.bucket, photo.path)
    if url is None:
        raise Http404
    return redirect(url)


@login_required
def ticket_queue(request):
    """
    Every Residential ticket across sites in four tabs (B3a-P10, answer 8): Open /
    Assigned, In progress, Late (not attended and past due) and Closed (with Cancelled;
    the latest QUEUE_CLOSED_LIMIT). Rows flag "Assigned SE inactive — reassign".

    Access: user_can_view_om_ticket_queue — the O&M head and the Admin; 403 for everyone
    else (site managers and the CEO read tickets per site).

    Two queries whatever the number of tickets: the tab counts, and the active tab's rows
    with their site and holder.
    """
    # B3a-P10: the O&M head's work queue; see user_can_view_om_ticket_queue.
    if not user_can_view_om_ticket_queue(request.user):
        return HttpResponseForbidden()
    now = timezone.now()
    filters = {
        'open':        Q(status__in=(T.OPEN, T.ASSIGNED)),
        'in_progress': Q(status=T.IN_PROGRESS),
        'late':        _late_q(now),
        'closed':      Q(status__in=(T.CLOSED, T.CANCELLED)),
    }
    counts = T.objects.aggregate(**{key: Count('pk', filter=q) for key, q in filters.items()})
    active_tab = request.GET.get('tab', 'open')
    if active_tab not in filters:
        active_tab = 'open'
    rows = (T.objects.filter(filters[active_tab])
            .select_related('project', 'assigned_to__user')
            .order_by('response_due_at' if active_tab != 'closed' else '-raised_at', 'pk'))
    if active_tab == 'closed':
        rows = rows[:QUEUE_CLOSED_LIMIT]
    return render(request, 'projects/om/tickets_queue.html', {
        'tabs':         [(key, label, counts[key]) for key, label in QUEUE_TABS],
        'active_tab':   active_tab,
        'rows':         annotate_timing(list(rows), now),
        'closed_limit': QUEUE_CLOSED_LIMIT,
        'can_targets':  user_can_edit_om_targets(request.user),
    })


@login_required
def my_tickets(request):
    """
    "My O&M tickets" (B3a-P10, answer 4): the tickets this Site Engineer holds now
    (Assigned / In progress), then every other ticket they ever held — closed, cancelled,
    or reassigned away — readable from here (ticket page only, never the site).

    Access: user_can_view_my_om_tickets — an active Site Engineer; 403 for every other
    role. One query whatever the number of tickets.
    """
    # B3a-P10: the Site Engineer's own list; other roles reach tickets per site or queue.
    if not user_can_view_my_om_tickets(request.user):
        return HttpResponseForbidden()
    profile = request.user.profile
    # Every ticket this engineer holds or ever held (an assign / reassign / reopen event
    # names them as assignee); distinct() because one ticket may name them on several
    # events.
    tickets = annotate_timing(list(
        T.objects.filter(Q(assigned_to=profile) | Q(events__assignee=profile)).distinct()
        .select_related('project', 'assigned_to__user')
        .order_by('-raised_at', '-pk')))
    current = [t for t in tickets
               if t.assigned_to_id == profile.pk and t.status in T.HELD_STATUSES]
    current_pks = {t.pk for t in current}
    return render(request, 'projects/om/tickets_mine.html', {
        'current': current,
        'past':    [t for t in tickets if t.pk not in current_pks],
    })


@login_required
def ticket_targets(request):
    """
    The per-priority response targets (B3a-P3): three whole-hour values. Rows never saved
    since the seed are labelled "placeholder"; saving confirms all three. A changed target
    applies to tickets raised afterwards — every ticket keeps the target it was raised
    with.

    Access: user_can_edit_om_targets — the O&M head, role Admin and role CEO; 403 for
    everyone else.
    """
    # B3a-P3: company-wide values, edited by O&M, Admin and the CEO only.
    if not user_can_edit_om_targets(request.user):
        return HttpResponseForbidden()
    targets = list(OMPriorityTarget.objects.select_related('updated_by__user').order_by('hours'))
    form = OMPriorityTargetsForm(request.POST or None, targets=targets)
    if request.method == 'POST' and form.is_valid():
        try:
            changed = save_targets(request.user, {row.priority: form.cleaned_data[row.priority]
                                                  for row in targets})
        except TicketRefused as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, 'Response targets saved.' if changed else
                             'Response targets confirmed (no value changed).')
            return redirect('om_ticket_targets')
    return render(request, 'projects/om/ticket_targets.html', {
        'targets': targets, 'form': form,
        'rows': [(row, form[row.priority]) for row in targets],
    })
