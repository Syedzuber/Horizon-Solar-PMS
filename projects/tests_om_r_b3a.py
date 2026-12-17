"""
OM-R-B3a — Residential O&M tickets, the Site Engineer's authority from the assignment, and
"My O&M tickets" (docs/om-residential-rulings.md RR-4, RR-6; the B3a prompt as amended by
docs/om-r-b3a-preflight-answers.md).

WHAT IS PINNED HERE
-------------------
    T1     every database constraint on the four new tables
    P2     who raises (O&M head, the site's PM / coordinator, Admin) and on which sites
           (O&M candidates only, B3a-P1); the reported date (past or today, before the
           handover allowed)
    P6     assign / reassign: O&M staff only, to an active Site Engineer only; the
           previous engineer loses the ticket's authority at once
    Q15    start (the assigned SE only), update (SE or staff), close (SE or staff, remark +
           >= 1 photo, a staff close counts as attended)
    P9/Q6  reopen (staff, reason; back to the same SE, or to Open when that SE is inactive)
    P5     cancel (raiser, O&M head, Admin; note)
    P3     targets: O&M head, Admin and CEO edit; a ticket's snapshot never moves
    P4/Q8  response due / late / overdue in IST, across midnight
    T3     a stale page is refused (expected_status) and the conditional update refuses a
           row that moved under it
    Q11/12 photos: JPG/PNG, first bytes, the checked type stored, at most 5, >= 1 on close
    Q3/Q4  who reads a ticket and the site list; the SE reads only their own (and past)
    T4     the card's line (readers only, one query) and the O&M list column; the card's
           reuse of the handover permission is the ticket-staff rule (pinned equal)

The ticket-only Site Engineer's refusals on the SITE (overview, task, challan,
attendance, design, handover files, damage photos, every work gate, "my sites" lists)
live in tests_access_isolation.OmTicketGrantsNoSiteTripwireTests.

Storage is mocked at om_tickets._client / bills_bucket / bill_pdf_url.

Run with:
    python manage.py test projects.tests_om_r_b3a --settings=solarpms.test_settings
"""
from datetime import date, datetime, timedelta, timezone as dt_timezone
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from . import om_tickets as OT
from . import permissions as P
from .models import (
    OMPriorityTarget, Project, ResidentialTicket, ResidentialTicketEvent,
    ResidentialTicketPhoto, Task, UserProfile,
)
from .tests_om_r_b1 import CH, PC, OmFixture
from .tests_residential_baseline import _client_for, _profile

T = ResidentialTicket
EV = ResidentialTicketEvent
BILLS = 'bills-test'
SIGNED = 'https://storage.example/signed/ticket?token=xyz'
PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32
JPG = b'\xff\xd8\xff\xe0' + b'\x00' * 32


def _jpg(name='site.jpg', data=JPG, content_type='image/jpeg'):
    return SimpleUploadedFile(name, data, content_type=content_type)


def _png(name='after.png', data=PNG, content_type='image/png'):
    return SimpleUploadedFile(name, data, content_type=content_type)


class TicketFixture(OmFixture):
    """OmFixture (project A a candidate, B not; pm_a / coord_a / se_a on A; the O&M head
    `sayan`) plus two Site Engineers who hold no task anywhere (se_t, se_2), the three
    response targets (the migration seeds them; the test schema has no migrations) and
    mocked ticket-photo storage."""

    def setUp(self):
        super().setUp()
        self.se_t = _profile('se_ticket', 'Site Engineer')
        self.se_2 = _profile('se_two', 'Site Engineer')
        for priority, hours in (('high', 24), ('medium', 72), ('low', 168)):
            OMPriorityTarget.objects.create(priority=priority, hours=hours)
        for target, kwargs in (('projects.om_tickets._client', {}),
                               ('projects.om_tickets.bills_bucket', {'return_value': BILLS}),
                               ('projects.om_tickets.bill_pdf_url', {'return_value': SIGNED})):
            patcher = mock.patch(target, **kwargs)
            started = patcher.start()
            self.addCleanup(patcher.stop)
            if target.endswith('_client'):
                self.photo_store = started

    # -- helpers -------------------------------------------------------------------

    def url(self, name, ticket=None, project=None):
        project = project or self.project_a
        if ticket is None:
            return reverse(name, args=[project.project_id])
        return reverse(name, args=[project.project_id, ticket.pk])

    def raise_(self, actor=None, project=None, photos=(), **over):
        data = {'category': 'no_generation', 'priority': 'high',
                'description': 'Inverter shows no output since morning',
                'customer_contact_name': 'Mr Gupta', 'customer_contact_phone': '+91 98765 43210',
                'reported_on': self.today.isoformat()}
        data.update(over)
        if photos:
            data['photos'] = list(photos)
        return _client_for(actor or self.sayan).post(
            self.url('om_ticket_raise', project=project), data)

    def raised(self, actor=None, **over):
        response = self.raise_(actor, **over)
        self.assertEqual(response.status_code, 302, getattr(response, 'content', b'')[:400])
        return T.objects.order_by('-pk').first()

    def ticket_act(self, action, actor, ticket, expected=None, photos=None, **data):
        """POST a ticket action as `actor`. Not named `act`: GoldenBase.act(fn) is the
        on-commit wrapper OmFixture.record()/withdraw()/move() call, and shadowing it would
        break those helpers for every subclass of this fixture."""
        ticket.refresh_from_db()
        payload = {'expected_status': expected or ticket.status, **data}
        if photos is not None:
            payload['photos'] = list(photos)
        return _client_for(actor).post(self.url(f'om_ticket_{action}', ticket), payload)

    def assigned(self, actor=None, se=None):
        ticket = self.raised()
        response = self.ticket_act('assign', actor or self.sayan, ticket, assignee=(se or self.se_t).pk)
        self.assertEqual(response.status_code, 302)
        ticket.refresh_from_db()
        return ticket

    def closed(self, actor=None):
        ticket = self.assigned()
        response = self.ticket_act('close', actor or self.se_t, ticket, close_remark='Breaker reset',
                            photos=[_jpg()])
        self.assertEqual(response.status_code, 302)
        ticket.refresh_from_db()
        return ticket

    def orm_ticket(self, **over):
        now = timezone.now()
        fields = dict(project=self.project_a, category='damage', priority='low',
                      description='x', reported_on=self.today, raised_on=self.today,
                      raised_by=self.sayan, raised_at=now, target_hours=24,
                      response_due_at=now + timedelta(hours=24), status=T.OPEN)
        fields.update(over)
        return T.objects.create(**fields)


# ---------------------------------------------------------------------------
# T1 — constraints
# ---------------------------------------------------------------------------

class TicketConstraintTests(TicketFixture):

    def refused(self, **over):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.orm_ticket(**over)

    def test_a_valid_open_ticket_saves(self):
        self.assertEqual(self.orm_ticket().status, T.OPEN)

    def test_open_is_unassigned_and_held_names_the_holder(self):
        self.refused(status=T.OPEN, assigned_to=self.se_t)
        self.refused(status=T.ASSIGNED, assigned_to=None)
        now = timezone.now()
        self.refused(status=T.IN_PROGRESS, assigned_to=None, attended_at=now,
                     attended_by=self.se_t)

    def test_started_or_closed_means_attended(self):
        self.refused(status=T.IN_PROGRESS, assigned_to=self.se_t)

    def test_attended_fields_together_and_not_before_raise(self):
        now = timezone.now()
        self.refused(attended_at=now + timedelta(minutes=1))
        self.refused(status=T.ASSIGNED, assigned_to=self.se_t, attended_at=now - timedelta(hours=1),
                     attended_by=self.se_t, raised_at=now)

    def test_close_fields_exactly_while_closed(self):
        now = timezone.now()
        base = dict(status=T.CLOSED, assigned_to=self.se_t, attended_at=now,
                    attended_by=self.se_t, raised_at=now)
        self.refused(**base, closed_at=now, closed_by=self.se_t, close_remark='')
        self.refused(**base, closed_at=None, closed_by=self.se_t, close_remark='done')
        self.refused(status=T.OPEN, close_remark='left over')

    def test_cancel_fields_exactly_while_cancelled(self):
        now = timezone.now()
        self.refused(status=T.CANCELLED, cancelled_at=now, cancelled_by=self.sayan,
                     cancel_note='', raised_at=now)
        self.refused(status=T.OPEN, cancel_note='left over')

    def test_reported_not_after_raised_on(self):
        self.refused(reported_on=self.today + timedelta(days=1))

    def test_target_and_due(self):
        now = timezone.now()
        self.refused(target_hours=0)
        self.refused(raised_at=now, response_due_at=now)

    def test_description_category_priority_status(self):
        self.refused(description='')
        self.refused(category='bogus')
        self.refused(priority='urgent')
        self.refused(status='reopened')

    def test_event_rules(self):
        ticket = self.orm_ticket()
        for kind, extra in (('close', {}), ('reopen', {}), ('cancel', {}), ('update', {}),
                            ('assign', {'note': 'n'}), ('reassign', {'note': 'n', 'assignee': self.se_t}),
                            ('bogus', {'note': 'n'})):
            with self.subTest(kind=kind):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        EV.objects.create(ticket=ticket, kind=kind, from_status='open',
                                          to_status='open', actor=self.sayan, **extra)

    def test_photo_rules(self):
        ticket = self.orm_ticket()
        event = EV.objects.create(ticket=ticket, kind='raise', to_status='open', actor=self.sayan)
        row = dict(ticket=ticket, event=event, file_name='a.png', bucket=BILLS, path='P/om-ticket/a.png',
                   content_type='image/png', size_kb=1, uploaded_by=self.sayan)
        ResidentialTicketPhoto.objects.create(**row)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ResidentialTicketPhoto.objects.create(**row)   # same object twice
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ResidentialTicketPhoto.objects.create(**{**row, 'path': 'P/om-ticket/b.gif',
                                                         'content_type': 'image/gif'})

    def test_target_rows(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                OMPriorityTarget.objects.create(priority='high', hours=5)   # unique
        OMPriorityTarget.objects.all().delete()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                OMPriorityTarget.objects.create(priority='high', hours=0)


# ---------------------------------------------------------------------------
# Raise (B3a-P1, B3a-P2)
# ---------------------------------------------------------------------------

class RaiseTests(TicketFixture):

    def test_staff_raise_with_snapshot_and_event(self):
        for actor in (self.sayan, self.pm_a, self.coord_a, self.admin):
            with self.subTest(actor=actor.role):
                ticket = self.raised(actor)
                self.assertEqual((ticket.status, ticket.target_hours, ticket.raised_by),
                                 (T.OPEN, 24, actor))
                self.assertEqual(ticket.response_due_at - ticket.raised_at, timedelta(hours=24))
                self.assertEqual(ticket.raised_on, timezone.localdate(ticket.raised_at))
                self.assertEqual(list(ticket.events.values_list('kind', 'to_status')),
                                 [('raise', 'open')])

    def test_others_cannot_raise(self):
        # CEO and Finance / BD see the site: 403. A Site Engineer who cannot see it: 404.
        for actor, code in ((self.ceo, 403), (self.finance, 403), (self.bd, 403),
                            (self.se_t, 404), (self.scm, 403)):
            with self.subTest(actor=actor.role):
                self.assertEqual(self.raise_(actor).status_code, code)
        self.assertFalse(T.objects.exists())

    def test_not_on_a_site_that_is_not_a_candidate(self):
        for actor in (self.sayan, self.pm_b, self.admin):
            with self.subTest(actor=actor.role):
                response = self.raise_(actor, project=self.project_b)
                self.assertEqual(response.status_code, 403)
        self.assertFalse(T.objects.exists())

    def test_not_on_other_project_types(self):
        self.project_b.project_type = 'OPEX'
        self.project_b.save(update_fields=['project_type'])
        self.assertEqual(self.raise_(self.admin, project=self.project_b).status_code, 404)

    def test_reported_date_rules(self):
        response = self.raise_(reported_on=(self.today + timedelta(days=1)).isoformat())
        self.assertContains(response, 'cannot be in the future')
        # Before the handover (none recorded) and long before today is allowed (edge case).
        ticket = self.raised(reported_on=date(2025, 1, 10).isoformat())
        self.assertEqual(ticket.reported_on, date(2025, 1, 10))

    def test_description_required_and_phone_checked(self):
        self.assertContains(self.raise_(description='   '), 'Describe the complaint')
        self.assertContains(self.raise_(customer_contact_phone='call me'), 'digits')
        self.assertFalse(T.objects.exists())

    def test_raise_with_photos_stores_the_checked_type(self):
        ticket = self.raised(photos=[_png('a.png', content_type='application/octet-stream'),
                                     _jpg('b.jpg')])
        rows = list(ticket.photos.order_by('pk').values_list('content_type', 'bucket'))
        self.assertEqual(rows, [('image/png', BILLS), ('image/jpeg', BILLS)])
        upload = self.photo_store.return_value.storage.from_.return_value.upload
        self.assertEqual([c.kwargs['file_options']['content-type'] for c in upload.call_args_list],
                         ['image/png', 'image/jpeg'])
        self.assertTrue(all('/om-ticket/' in c.kwargs['path'] for c in upload.call_args_list))

    def test_writer_refuses_when_the_site_stops_being_a_candidate(self):
        # CX-B3: the site stops being an O&M site when it leaves Completed.
        Project.objects.filter(pk=self.project_a.pk).update(status='Active')
        with self.assertRaisesMessage(OT.TicketRefused, OT.NOT_A_CANDIDATE):
            OT.raise_ticket(self.project_a, self.sayan.user,
                            {'category': 'damage', 'priority': 'low', 'description': 'x',
                             'reported_on': self.today}, [])


# ---------------------------------------------------------------------------
# Assign / reassign (B3a-P6) and the Site Engineer's authority (RR-4)
# ---------------------------------------------------------------------------

class AssignTests(TicketFixture):

    def test_staff_assign(self):
        for actor in (self.sayan, self.pm_a, self.coord_a, self.admin):
            with self.subTest(actor=actor.role):
                ticket = self.assigned(actor)
                self.assertEqual((ticket.status, ticket.assigned_to), (T.ASSIGNED, self.se_t))
                event = ticket.events.get(kind='assign')
                self.assertEqual((event.assignee, event.previous_assignee, event.actor),
                                 (self.se_t, None, actor))

    def test_others_cannot_assign(self):
        ticket = self.raised()
        for actor, code in ((self.ceo, 403), (self.finance, 404), (self.bd, 404),
                            (self.se_t, 404), (self.pm_b, 404)):
            with self.subTest(actor=actor.role):
                self.assertEqual(self.ticket_act('assign', actor, ticket, assignee=self.se_t.pk)
                                 .status_code, code)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, T.OPEN)

    def test_only_an_active_site_engineer(self):
        ticket = self.raised()
        for profile in (self.pm_a, self.finance):   # not Site Engineers
            response = self.ticket_act('assign', self.sayan, ticket, assignee=profile.pk)
            self.assertEqual(response.status_code, 200)   # redrawn with the choice refused
        UserProfile.objects.filter(pk=self.se_2.pk).update(is_active=False)
        self.assertEqual(self.ticket_act('assign', self.sayan, ticket, assignee=self.se_2.pk)
                         .status_code, 200)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, T.OPEN)
        # The writer asks again, whatever the form let through.
        with self.assertRaisesMessage(OT.TicketRefused, 'active Site Engineer'):
            OT.assign_ticket(self.project_a, self.sayan.user, ticket.pk, T.OPEN, self.se_2)

    def test_reassign_moves_authority_at_once(self):
        ticket = self.assigned()
        self.assertEqual(self.ticket_act('start', self.se_t, ticket).status_code, 302)
        ticket.refresh_from_db()
        attended = ticket.attended_at
        self.assertEqual(self.ticket_act('assign', self.sayan, ticket, assignee=self.se_2.pk)
                         .status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual((ticket.status, ticket.assigned_to, ticket.attended_at),
                         (T.ASSIGNED, self.se_2, attended))   # first response kept
        event = ticket.events.get(kind='reassign')
        self.assertEqual((event.assignee, event.previous_assignee), (self.se_2, self.se_t))
        # The previous engineer: no authority, still reads (answer 3), 403 on every action.
        self.assertFalse(P.user_can_act_on_om_ticket(self.se_t.user, ticket))
        self.assertTrue(P.user_can_read_om_ticket(self.se_t.user, ticket))
        for action, data in (('start', {}), ('update', {'note': 'n'}),
                             ('close', {'close_remark': 'r'})):
            with self.subTest(action=action):
                self.assertEqual(self.ticket_act(action, self.se_t, ticket, **data).status_code, 403)
        self.assertEqual(self.ticket_act('start', self.se_2, ticket).status_code, 302)

    def test_cannot_assign_a_finished_ticket(self):
        ticket = self.closed()
        self.assertEqual(self.ticket_act('assign', self.sayan, ticket, assignee=self.se_2.pk)
                         .status_code, 403)


# ---------------------------------------------------------------------------
# Start / update / close (answer 15, B3a-P8)
# ---------------------------------------------------------------------------

class WorkTests(TicketFixture):

    def test_only_the_assigned_engineer_starts(self):
        ticket = self.assigned()
        for actor, code in ((self.sayan, 403), (self.pm_a, 403), (self.admin, 403),
                            (self.se_2, 404)):
            with self.subTest(actor=actor.role):
                self.assertEqual(self.ticket_act('start', actor, ticket).status_code, code)
        self.assertEqual(self.ticket_act('start', self.se_t, ticket).status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual((ticket.status, ticket.attended_by), (T.IN_PROGRESS, self.se_t))

    def test_update_by_engineer_and_staff(self):
        ticket = self.assigned()
        for actor in (self.se_t, self.sayan, self.pm_a, self.coord_a, self.admin):
            with self.subTest(actor=actor.role):
                self.assertEqual(self.ticket_act('update', actor, ticket, note=f'by {actor.role}',
                                          photos=[_jpg()]).status_code, 302)
        for actor, code in ((self.ceo, 403), (self.se_2, 404), (self.finance, 404)):
            with self.subTest(actor=actor.role):
                self.assertEqual(self.ticket_act('update', actor, ticket, note='x').status_code, code)
        self.assertEqual(ticket.events.filter(kind='update').count(), 5)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, T.ASSIGNED)   # an update moves nothing

    def test_update_needs_a_note(self):
        ticket = self.assigned()
        self.assertContains(self.ticket_act('update', self.se_t, ticket, note='  '), 'Write the update')

    def test_engineer_close_needs_remark_and_photo(self):
        ticket = self.assigned()
        self.ticket_act('start', self.se_t, ticket)
        response = self.ticket_act('close', self.se_t, ticket, close_remark='Reset done', photos=[])
        self.assertContains(response, 'at least one photo')
        response = self.ticket_act('close', self.se_t, ticket, close_remark='', photos=[_jpg()])
        self.assertContains(response, 'Say what was done')
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, T.IN_PROGRESS)
        self.assertEqual(self.ticket_act('close', self.se_t, ticket, close_remark='Reset done',
                                  photos=[_jpg(), _png()]).status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual((ticket.status, ticket.closed_by, ticket.close_remark),
                         (T.CLOSED, self.se_t, 'Reset done'))
        close = ticket.events.get(kind='close')
        self.assertEqual(close.photos.count(), 2)
        # Closed: the engineer's authority is gone; they still read it.
        self.assertFalse(P.user_can_act_on_om_ticket(self.se_t.user, ticket))
        self.assertEqual(self.ticket_act('update', self.se_t, ticket, note='late').status_code, 403)
        self.assertEqual(_client_for(self.se_t).get(self.url('om_ticket_detail', ticket))
                         .status_code, 200)

    def test_staff_close_counts_as_attended(self):
        ticket = self.assigned()
        self.assertEqual(self.ticket_act('close', self.pm_a, ticket, close_remark='Fixed by phone',
                                  photos=[_jpg()]).status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual((ticket.attended_by, ticket.attended_at), (self.pm_a, ticket.closed_at))

    def test_an_open_ticket_is_not_closed(self):
        ticket = self.raised()
        self.assertEqual(self.ticket_act('close', self.sayan, ticket, close_remark='x',
                                  photos=[_jpg()]).status_code, 403)

    def test_ceo_reads_but_does_nothing(self):
        ticket = self.assigned()
        self.assertEqual(_client_for(self.ceo).get(self.url('om_ticket_detail', ticket))
                         .status_code, 200)
        for action, data in (('close', {'close_remark': 'r'}), ('cancel', {'note': 'n'}),
                             ('assign', {'assignee': self.se_2.pk})):
            with self.subTest(action=action):
                self.assertEqual(self.ticket_act(action, self.ceo, ticket, photos=[_jpg()], **data)
                                 .status_code, 403)


# ---------------------------------------------------------------------------
# Photos (answers 11, 12)
# ---------------------------------------------------------------------------

class PhotoTests(TicketFixture):

    def close_with(self, photos):
        ticket = self.assigned()
        response = self.ticket_act('close', self.se_t, ticket, close_remark='Done', photos=photos)
        ticket.refresh_from_db()
        return response, ticket

    def test_wrong_type_refused(self):
        response, ticket = self.close_with([SimpleUploadedFile('a.gif', b'GIF89a',
                                                               content_type='image/gif')])
        self.assertContains(response, 'Photo rejected')
        self.assertEqual(ticket.status, T.ASSIGNED)

    def test_first_bytes_checked(self):
        response, ticket = self.close_with([_png('fake.png', data=JPG)])
        self.assertContains(response, 'contents are not a .png file')
        self.assertEqual(ticket.status, T.ASSIGNED)
        self.photo_store.return_value.storage.from_.return_value.upload.assert_not_called()

    def test_size_refused(self):
        with mock.patch('projects.views.MAX_FILE_SIZE_BYTES', 10):
            response, ticket = self.close_with([_jpg()])
        self.assertContains(response, '20 MB')
        self.assertEqual(ticket.status, T.ASSIGNED)

    def test_at_most_five(self):
        response, ticket = self.close_with([_jpg(f'{i}.jpg') for i in range(6)])
        self.assertContains(response, 'At most 5 photos')
        self.assertEqual(ticket.status, T.ASSIGNED)

    def test_refused_action_removes_what_it_stored(self):
        ticket = self.assigned()
        # The photos are checked and stored, then the writer refuses a stale page.
        response = self.ticket_act('update', self.se_t, ticket, expected=T.IN_PROGRESS, note='x',
                            photos=[_jpg()])
        self.assertContains(response, 'someone changed it')
        remove = self.photo_store.return_value.storage.from_.return_value.remove
        self.assertEqual(remove.call_count, 1)
        self.assertIn('/om-ticket/', remove.call_args.args[0][0])
        self.assertFalse(ResidentialTicketPhoto.objects.exists())

    def test_photo_link_is_signed_per_click_for_readers_only(self):
        ticket = self.raised(photos=[_jpg()])
        photo = ticket.photos.get()
        url = reverse('om_ticket_photo', args=[self.project_a.project_id, ticket.pk, photo.pk])
        response = _client_for(self.sayan).get(url)
        self.assertEqual((response.status_code, response['Location']), (302, SIGNED))
        for actor in (self.finance, self.bd, self.se_2):
            with self.subTest(actor=actor.role):
                self.assertEqual(_client_for(actor).get(url).status_code, 404)

    def test_discard_refuses_recorded_and_foreign_objects(self):
        ticket = self.raised(photos=[_jpg()])
        photo = ticket.photos.get()
        remove = self.photo_store.return_value.storage.from_.return_value.remove
        remove.reset_mock()
        self.assertEqual(OT.discard_unrecorded_ticket_photos([
            {'bucket': BILLS, 'path': photo.path},                      # recorded
            {'bucket': BILLS, 'path': 'X/bill-pdf/a.pdf'},              # not a ticket photo
            {'bucket': 'other', 'path': 'X/om-ticket/a.png'},           # another bucket
        ]), 0)
        remove.assert_not_called()


# ---------------------------------------------------------------------------
# Reopen (B3a-P9, answer 6) and cancel (B3a-P5)
# ---------------------------------------------------------------------------

class ReopenCancelTests(TicketFixture):

    def test_reopen_back_to_the_same_engineer(self):
        ticket = self.closed()
        attended = ticket.attended_at
        self.assertEqual(self.ticket_act('reopen', self.se_t, ticket, reason='x').status_code, 403)
        self.assertEqual(self.ticket_act('reopen', self.ceo, ticket, reason='x').status_code, 403)
        self.assertContains(self.ticket_act('reopen', self.sayan, ticket, reason=' '), 'Say why')
        self.assertEqual(self.ticket_act('reopen', self.coord_a, ticket, reason='Still no output')
                         .status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual((ticket.status, ticket.assigned_to, ticket.closed_at,
                          ticket.close_remark, ticket.attended_at),
                         (T.ASSIGNED, self.se_t, None, '', attended))
        event = ticket.events.get(kind='reopen')
        self.assertEqual((event.note, event.assignee, event.previous_assignee),
                         ('Still no output', self.se_t, self.se_t))
        self.assertTrue(P.user_can_act_on_om_ticket(self.se_t.user, ticket))

    def test_reopen_to_open_when_the_engineer_is_inactive(self):
        ticket = self.closed()
        UserProfile.objects.filter(pk=self.se_t.pk).update(is_active=False)
        self.assertEqual(self.ticket_act('reopen', self.sayan, ticket, reason='Again').status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual((ticket.status, ticket.assigned_to), (T.OPEN, None))
        event = ticket.events.get(kind='reopen')
        self.assertEqual((event.assignee, event.previous_assignee), (None, self.se_t))

    def test_reopen_to_open_when_the_engineer_changed_role(self):
        ticket = self.closed()
        UserProfile.objects.filter(pk=self.se_t.pk).update(role='PM')
        self.ticket_act('reopen', self.sayan, ticket, reason='Again')
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, T.OPEN)

    def test_cancel_by_raiser_om_head_or_admin(self):
        ticket = self.raised(self.pm_a)
        for actor in (self.coord_a, self.ceo, self.se_t):
            with self.subTest(actor=actor.role):
                self.assertIn(self.ticket_act('cancel', actor, ticket, note='x').status_code, (403, 404))
        self.assertEqual(self.ticket_act('cancel', self.pm_a, ticket, note='Duplicate of #1')
                         .status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual((ticket.status, ticket.cancelled_by, ticket.cancel_note),
                         (T.CANCELLED, self.pm_a, 'Duplicate of #1'))
        for actor in (self.sayan, self.admin):
            with self.subTest(actor=actor.role):
                other = self.assigned()
                self.assertEqual(self.ticket_act('cancel', actor, other, note='Raised in error')
                                 .status_code, 302)
                other.refresh_from_db()
                self.assertEqual(other.status, T.CANCELLED)
                self.assertFalse(P.user_can_act_on_om_ticket(self.se_t.user, other))

    def test_cancel_needs_a_note_and_a_closed_ticket_cannot_be_cancelled(self):
        ticket = self.raised()
        self.assertContains(self.ticket_act('cancel', self.sayan, ticket, note=''), 'Say why')
        closed = self.closed()
        self.assertEqual(self.ticket_act('cancel', self.sayan, closed, note='x').status_code, 403)


# ---------------------------------------------------------------------------
# Targets (B3a-P3) and response timing in IST (B3a-P4, answer 8)
# ---------------------------------------------------------------------------

class TargetTests(TicketFixture):

    def post_targets(self, actor, **hours):
        data = {'high': 24, 'medium': 72, 'low': 168}
        data.update(hours)
        return _client_for(actor).post(reverse('om_ticket_targets'), data)

    def test_who_edits(self):
        for actor in (self.sayan, self.admin, self.ceo):
            with self.subTest(actor=actor.role):
                self.assertEqual(_client_for(actor).get(reverse('om_ticket_targets'))
                                 .status_code, 200)
        for actor in (self.pm_a, self.coord_a, self.se_t, self.bd, self.finance, self.sysadmin):
            with self.subTest(actor=actor.role):
                self.assertEqual(self.post_targets(actor, high=1).status_code, 403)
        self.assertEqual(OMPriorityTarget.objects.get(priority='high').hours, 24)

    def test_placeholder_until_saved_and_snapshot_kept(self):
        page = _client_for(self.sayan).get(reverse('om_ticket_targets')).content.decode()
        self.assertEqual(page.count('data-placeholder'), 3)
        ticket = self.raised(priority='high')
        due = ticket.response_due_at
        self.assertEqual(self.post_targets(self.ceo, high=12).status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual((ticket.target_hours, ticket.response_due_at), (24, due))
        newer = self.raised(priority='high')
        self.assertEqual(newer.target_hours, 12)
        page = _client_for(self.sayan).get(reverse('om_ticket_targets')).content.decode()
        self.assertNotIn('data-placeholder', page)

    def test_bounds(self):
        self.assertEqual(self.post_targets(self.sayan, low=0).status_code, 200)
        self.assertEqual(OMPriorityTarget.objects.get(priority='low').hours, 168)


class TimingTests(TicketFixture):

    def at(self, when):
        return mock.patch('django.utils.timezone.now', return_value=when)

    def test_raised_on_is_the_ist_day(self):
        # 20:00 UTC on 1 Dec is 01:30 IST on 2 Dec.
        with self.at(datetime(2026, 12, 1, 20, 0, tzinfo=dt_timezone.utc)):
            ticket = OT.raise_ticket(self.project_a, self.sayan.user,
                                     {'category': 'damage', 'priority': 'high', 'description': 'x',
                                      'reported_on': date(2026, 12, 2)}, [])
        self.assertEqual(ticket.raised_on, date(2026, 12, 2))

    def test_late_across_midnight_ist(self):
        # Raised 22:30 IST 1 Dec (17:00 UTC); High = 24 h, so due 22:30 IST 2 Dec.
        raised = datetime(2026, 12, 1, 17, 0, tzinfo=dt_timezone.utc)
        with self.at(raised):
            ticket = OT.raise_ticket(self.project_a, self.sayan.user,
                                     {'category': 'damage', 'priority': 'high', 'description': 'x',
                                      'reported_on': date(2026, 12, 1)}, [])
            OT.assign_ticket(self.project_a, self.sayan.user, ticket.pk, T.OPEN, self.se_t)
        # Not yet attended at 00:30 IST 3 Dec: 2 h overdue, in the Late tab.
        later = datetime(2026, 12, 2, 19, 0, tzinfo=dt_timezone.utc)
        ticket.refresh_from_db()
        OT.annotate_timing([ticket], later)
        self.assertEqual((ticket.response_overdue_h, ticket.response_late_h), (2, None))
        self.assertEqual(OT.ticket_counts(self.project_a, later), {'open': 1, 'late': 1})
        # Started at 01:10 IST 3 Dec: 2 h 40 min late, shown as 3 h; no longer in Late.
        with self.at(datetime(2026, 12, 2, 19, 40, tzinfo=dt_timezone.utc)):
            OT.start_ticket(self.project_a, self.se_t.user, ticket.pk, T.ASSIGNED)
        ticket.refresh_from_db()
        OT.annotate_timing([ticket], later)
        self.assertEqual((ticket.response_overdue_h, ticket.response_late_h), (None, 3))
        self.assertEqual(OT.ticket_counts(self.project_a, later)['late'], 0)

    def test_on_time_has_no_badge(self):
        ticket = self.assigned()
        self.ticket_act('start', self.se_t, ticket)
        ticket.refresh_from_db()
        OT.annotate_timing([ticket])
        self.assertIsNone(ticket.response_late_h)


# ---------------------------------------------------------------------------
# T3 — two people acting at once
# ---------------------------------------------------------------------------

class ConcurrencyTests(TicketFixture):

    def test_stale_page_is_refused_after_a_reassign(self):
        ticket = self.assigned()
        self.ticket_act('start', self.se_t, ticket)       # In progress
        # Sayan's page still shows Assigned; he reassigns from it.
        response = self.ticket_act('assign', self.sayan, ticket, expected=T.ASSIGNED,
                            assignee=self.se_2.pk)
        self.assertContains(response, 'someone changed it')
        ticket.refresh_from_db()
        self.assertEqual((ticket.status, ticket.assigned_to), (T.IN_PROGRESS, self.se_t))

    def test_close_after_reassign_is_refused(self):
        ticket = self.assigned()
        self.ticket_act('assign', self.sayan, ticket, assignee=self.se_2.pk)
        response = self.ticket_act('close', self.se_t, ticket, expected=T.ASSIGNED,
                            close_remark='done', photos=[_jpg()])
        self.assertEqual(response.status_code, 403)
        ticket.refresh_from_db()
        self.assertEqual((ticket.status, ticket.assigned_to), (T.ASSIGNED, self.se_2))

    def test_conditional_update_refuses_a_row_that_moved(self):
        ticket = self.assigned()
        stale = T.objects.get(pk=ticket.pk)
        T.objects.filter(pk=ticket.pk).update(assigned_to=self.se_2)   # someone else, meanwhile
        with self.assertRaises(OT.TicketRefused):
            OT._conditional_update(stale, T.ASSIGNED, status=T.IN_PROGRESS)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, T.ASSIGNED)

    def test_second_close_is_refused(self):
        ticket = self.assigned()
        first = self.ticket_act('close', self.se_t, ticket, close_remark='one', photos=[_jpg()])
        second = self.ticket_act('close', self.pm_a, ticket, expected=T.ASSIGNED, close_remark='two',
                          photos=[_jpg()])
        self.assertEqual((first.status_code, second.status_code), (302, 403))
        ticket.refresh_from_db()
        self.assertEqual(ticket.close_remark, 'one')
        self.assertEqual(ticket.events.filter(kind='close').count(), 1)


# ---------------------------------------------------------------------------
# Readers, lists, card (answers 3, 4; B3a-P10; T4)
# ---------------------------------------------------------------------------

class ReaderTests(TicketFixture):

    def test_who_reads_a_ticket(self):
        ticket = self.assigned()
        for actor in (self.sayan, self.pm_a, self.coord_a, self.admin, self.ceo, self.se_t):
            with self.subTest(actor=actor.role):
                self.assertEqual(_client_for(actor).get(self.url('om_ticket_detail', ticket))
                                 .status_code, 200)
        for actor in (self.finance, self.bd, self.scm, self.se_2, self.se_a, self.pm_b,
                      self.sysadmin, self.design_a):
            with self.subTest(actor=actor.role):
                self.assertEqual(_client_for(actor).get(self.url('om_ticket_detail', ticket))
                                 .status_code, 404)

    def test_site_list_readers(self):
        self.raised()
        for actor in (self.sayan, self.pm_a, self.coord_a, self.admin, self.ceo):
            with self.subTest(actor=actor.role):
                self.assertEqual(_client_for(actor).get(self.url('om_site_tickets'))
                                 .status_code, 200)
        for actor, code in ((self.finance, 403), (self.bd, 403), (self.scm, 403),
                            (self.se_a, 403), (self.se_t, 404)):
            with self.subTest(actor=actor.role):
                self.assertEqual(_client_for(actor).get(self.url('om_site_tickets'))
                                 .status_code, code)

    def test_ticket_page_shows_the_read_only_site_summary(self):
        ticket = self.assigned()
        html = _client_for(self.se_t).get(self.url('om_ticket_detail', ticket)).content.decode()
        self.assertIn('id="ticket-site"', html)
        self.assertIn(self.project_a.site_address, html)
        self.assertIn('id="ticket-start-form"', html)
        # No way into the site from the engineer's ticket page.
        self.assertNotIn(reverse('project_overview', args=[self.project_a.project_id]), html)
        self.assertNotIn('om_handover_file', html)
        staff = _client_for(self.sayan).get(self.url('om_ticket_detail', ticket)).content.decode()
        self.assertIn(reverse('project_overview', args=[self.project_a.project_id]), staff)
        self.assertNotIn('id="ticket-start-form"', staff)

    def test_my_tickets(self):
        mine = self.assigned()
        moved = self.assigned()
        self.ticket_act('assign', self.sayan, moved, assignee=self.se_2.pk)
        response = _client_for(self.se_t).get(reverse('om_my_tickets'))
        self.assertEqual([t.pk for t in response.context['current']], [mine.pk])
        self.assertEqual([t.pk for t in response.context['past']], [moved.pk])
        other = _client_for(self.se_2).get(reverse('om_my_tickets'))
        self.assertEqual([t.pk for t in other.context['current']], [moved.pk])
        for actor in (self.sayan, self.pm_a, self.ceo):
            with self.subTest(actor=actor.role):
                self.assertEqual(_client_for(actor).get(reverse('om_my_tickets')).status_code, 403)

    def test_se_dashboard_links_my_tickets(self):
        html = _client_for(self.se_t).get(reverse('dashboard_site_engineer')).content.decode()
        self.assertIn(reverse('om_my_tickets'), html)

    def test_queue_tabs_and_access(self):
        open_t = self.raised()
        late = self.assigned()
        # Move raised_at back too: om_ticket_due_after_raised forbids a due time before it.
        T.objects.filter(pk=late.pk).update(raised_at=timezone.now() - timedelta(hours=30),
                                            response_due_at=timezone.now() - timedelta(hours=1))
        progress = self.assigned()
        self.ticket_act('start', self.se_t, progress)
        self.closed()
        response = _client_for(self.sayan).get(reverse('om_ticket_queue'))
        self.assertEqual({k: n for k, _, n in response.context['tabs']},
                         {'open': 2, 'in_progress': 1, 'late': 1, 'closed': 1})
        late_rows = _client_for(self.admin).get(reverse('om_ticket_queue') + '?tab=late')
        self.assertEqual([t.pk for t in late_rows.context['rows']], [late.pk])
        self.assertNotIn(open_t.pk, [t.pk for t in late_rows.context['rows']])
        for actor in (self.pm_a, self.ceo, self.se_t, self.finance):
            with self.subTest(actor=actor.role):
                self.assertEqual(_client_for(actor).get(reverse('om_ticket_queue'))
                                 .status_code, 403)

    def test_inactive_engineer_flagged(self):
        ticket = self.assigned()
        UserProfile.objects.filter(pk=self.se_t.pk).update(is_active=False)
        html = _client_for(self.sayan).get(reverse('om_ticket_queue')).content.decode()
        self.assertIn('Assigned SE inactive — reassign', html)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, T.ASSIGNED)   # stays assigned (edge case)
        fresh = UserProfile.objects.select_related('user').get(pk=self.se_t.pk).user
        self.assertFalse(P.user_can_act_on_om_ticket(fresh, ticket))
        # An inactive profile fails the read gate first, so the action answers 404, not 403.
        self.assertEqual(self.ticket_act('start', self.se_t, ticket).status_code, 404)

    def test_ticket_stays_actionable_when_the_site_stops_being_a_candidate(self):
        ticket = self.assigned()
        # CX-B3: the site stops being an O&M site when it leaves Completed.
        Project.objects.filter(pk=self.project_a.pk).update(status='Active')
        self.assertFalse(P.om_residential_candidate(Project.objects.get(pk=self.project_a.pk)))
        self.assertEqual(self.raise_().status_code, 403)
        self.assertEqual(self.ticket_act('close', self.se_t, ticket, close_remark='Done',
                                  photos=[_jpg()]).status_code, 302)
        self.assertEqual(self.ticket_act('reopen', self.sayan, ticket, reason='Again').status_code, 302)


class CardAndListTests(TicketFixture):

    def card(self, actor):
        return _client_for(actor).get(
            reverse('project_overview', args=[self.project_a.project_id])).content.decode()

    def test_card_line_for_readers_only(self):
        self.raised()
        late = self.assigned()
        T.objects.filter(pk=late.pk).update(raised_at=timezone.now() - timedelta(hours=30),
                                            response_due_at=timezone.now() - timedelta(hours=2))
        for actor in (self.sayan, self.pm_a, self.coord_a, self.admin, self.ceo):
            with self.subTest(actor=actor.role):
                html = self.card(actor)
                self.assertIn('id="handover-card-tickets"', html)
                self.assertIn('Tickets: 2 open', html)
                self.assertIn('1 late', html)
        for actor in (self.finance, self.bd, self.scm, self.se_a):
            with self.subTest(actor=actor.role):
                self.assertNotIn('id="handover-card-tickets"', self.card(actor))

    def test_card_ticket_line_costs_one_query_for_a_reader(self):
        url = reverse('project_overview', args=[self.project_a.project_id])
        client = _client_for(self.coord_a)
        client.get(url)
        with CaptureQueriesContext(connection) as before:
            client.get(url)
        for _ in range(3):
            self.raised()
        with CaptureQueriesContext(connection) as after:
            client.get(url)
        self.assertEqual(len(after), len(before))   # flat in the number of tickets
        with mock.patch('projects.om_residential.ticket_card_context',
                        return_value={'ticket_line': None}):
            with CaptureQueriesContext(connection) as without:
                client.get(url)
        self.assertEqual(len(after) - len(without), 1)

    def test_card_reuses_the_handover_permission_for_the_same_people(self):
        """om_residential passes user_can_record_residential_handover's answer on as
        user_is_om_ticket_staff (ticket_card_context(is_staff=...)); on a site the viewer
        can see they must agree for everyone."""
        people = [self.finance, self.pm_a, self.coord_a, self.se_a, self.design_a, self.pm_b,
                  self.scm, self.bd, self.ceo, self.admin, self.sysadmin, self.sayan,
                  self.se_t]
        for profile in people:
            if not P.user_can_view_project(profile.user, self.project_a):
                continue
            with self.subTest(person=profile.user.username):
                self.assertEqual(P.user_can_record_residential_handover(profile.user, self.project_a),
                                 P.user_is_om_ticket_staff(profile.user, self.project_a))

    def test_om_list_column(self):
        self.raised()
        self.assigned()
        self.closed()
        response = _client_for(self.sayan).get(reverse('om_residential_list') + '?tab=candidates')
        rows = {site.pk: site.open_tickets for site in response.context['rows']}
        self.assertEqual(rows.get(self.project_a.pk), 2)   # the closed one is not counted
        self.assertIn('Open tickets', response.content.decode())
        self.assertIn(reverse('om_ticket_queue'), response.content.decode())

    def test_om_list_column_is_one_query(self):
        client = _client_for(self.sayan)
        url = reverse('om_residential_list')
        client.get(url)
        with CaptureQueriesContext(connection) as ctx:
            client.get(url)
        with mock.patch('projects.om_residential.open_ticket_counts', return_value={}):
            with CaptureQueriesContext(connection) as without:
                client.get(url)
        self.assertEqual(len(ctx) - len(without), 1)


# ---------------------------------------------------------------------------
# Helper shape: nobody else's visibility moves, and no role sees more than before
# ---------------------------------------------------------------------------

class VisibilityUnchangedTests(TicketFixture):

    def test_view_and_work_answers_are_identical_with_tickets(self):
        people = [self.finance, self.pm_a, self.coord_a, self.se_a, self.design_a, self.pm_b,
                  self.scm, self.bd, self.ceo, self.admin, self.sysadmin, self.sayan,
                  self.se_t, self.se_2]
        sites = (self.project_a, self.project_b)

        def answers():
            return {(p.pk, s.pk): (P.user_can_view_project(p.user, s),
                                   P.user_works_on_site(p.user, s),
                                   P.user_can_manage_project(p.user, s))
                    for p in people for s in sites}

        before = answers()
        self.assigned()                    # se_t holds an Assigned ticket
        started = self.assigned(se=self.se_2)
        self.ticket_act('start', self.se_2, started)
        self.assertEqual(answers(), before)
