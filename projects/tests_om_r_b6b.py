"""
OM-R-B6b — Residential O&M maintenance visits: a Site Engineer per visit slot, the
checklist answered with photos, one ticket per visit, "My O&M work", and the B6a
site-status fix (the B6b prompt's B6b-P1 to B6b-P12 as amended by
docs/om-r-b6b-preflight-answers.md, answers 1-16, and the rulings of 6 Dec: unassign
from Assigned only; a visit may be started on any day).

WHAT IS PINNED HERE
-------------------
    T1      the new and widened database constraints
    P1      assign / reassign / unassign: O&M head and Admin only, to an active SE only;
            unassign from Assigned only; a stale page is refused
    P2      who acts (the assigned SE only) and who reads (plan readers, the SE, any past
            holder — answer 14); 404 for everyone else; no site grant (RR-4)
    P3      start needs the confirmed checklist, an Active site (answer 7) and the SE;
            any day, early or late
    P4      the snapshot: later retire / add / reorder leave a started visit alone
    P5/Q11  answers: Yes / No need a photo, No a remark, N/A neither; at most 3; new photos
            replace the current set, a save without photos keeps it; history kept
    P6      submit refused while a point is blank; done-late in IST days (answer 16)
    P8/Q6   one ticket for the No answers: Medium, Open, unassigned, source visit, category
            Other, reported on the visit date, the customer as contact
    Q4      the SE who raised a visit ticket cannot cancel it
    Q15     priority change: re-timed before attended, frozen after
    Q7      a visit started on an Active site may be submitted after the site left Active
    Q9/Q10  rule change / end / rebuild cancel Assigned slots (SE cleared, event names
            them) and keep In progress; switch-off blocked by future Assigned
    T0      save_line and rebuild refused on a site that is not Active; the banners
    T4      My O&M work; the card's "N assigned"; the Unassigned filter; pages flat in
            the number of slots, points and photos

The visit Site Engineer's refusals on the SITE live in
tests_access_isolation.OmVisitGrantsNoSiteTripwireTests.

Storage is mocked at om_visits._client / bills_bucket / bill_pdf_url.

Run with:
    python manage.py test projects.tests_om_r_b6b --settings=solarpms.test_settings
"""
import uuid
from datetime import date, datetime, timedelta, timezone as dt_timezone
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from . import om_schedules as OS
from . import om_tickets as OT
from . import om_visits as OV
from . import permissions as P
from .models import (
    OMChecklistPoint, OMPriorityTarget, OMVisitType, Project, ResidentialScheduleEvent, ResidentialTicket,
    ResidentialTicketEvent, ResidentialVisit, ResidentialVisitAnswer, ResidentialVisitPhoto,
    ResidentialVisitPoint, ResidentialVisitSlot,
)
from .tests_om_r_b6a import PlanFixture
from .tests_residential_baseline import _client_for, _profile

S = ResidentialVisitSlot
V = ResidentialVisit
VP = ResidentialVisitPoint
EV = ResidentialScheduleEvent
T = ResidentialTicket
TEV = ResidentialTicketEvent
BILLS = 'bills-test'
SIGNED = 'https://storage.example/signed/visit?token=xyz'
JPG = b'\xff\xd8\xff\xe0' + b'\x00' * 32


def _jpg(name='point.jpg', data=JPG, content_type='image/jpeg'):
    return SimpleUploadedFile(name, data, content_type=content_type)


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------

class VisitFixture(PlanFixture):
    """PlanFixture (project A with an AMC that began ~7 months ago; the O&M head `sayan`;
    pm_a / coord_a / se_a on A) plus two Site Engineers who hold no task anywhere (se_v,
    se_w), the response targets, a three-point checklist and a cleaning line every 3
    months (so A has overdue and future slots). Visit photo storage is mocked."""

    def setUp(self):
        super().setUp()
        self.se_v = _profile('se_visit', 'Site Engineer')
        self.se_w = _profile('se_visit_two', 'Site Engineer')
        for priority, hours in (('high', 24), ('medium', 72), ('low', 168)):
            OMPriorityTarget.objects.create(priority=priority, hours=hours)
        self.p1 = OMChecklistPoint.objects.create(text='Modules clean', order=1)
        self.p2 = OMChecklistPoint.objects.create(text='Inverter shows no fault', order=2)
        self.p3 = OMChecklistPoint.objects.create(text='Earthing intact', help_text='Look at the pit',
                                                  order=3)
        for target, kwargs in (('projects.om_visits._client', {}),
                               ('projects.om_visits.bills_bucket', {'return_value': BILLS}),
                               ('projects.om_visits.bill_pdf_url', {'return_value': SIGNED})):
            patcher = mock.patch(target, **kwargs)
            started = patcher.start()
            self.addCleanup(patcher.stop)
            if target.endswith('_client'):
                self.photo_store = started
        self.handover()
        self.cl = self.line(interval=3)
        self.slot = self.slots(self.cl, current_due__gte=self.today)[0]
        self.overdue_slot = self.slots(self.cl, current_due__lt=self.today)[0]

    # -- helpers -------------------------------------------------------------------

    def confirm(self):
        OS.confirm_checklist(self.sayan.user)

    def fresh(self, slot):
        return S.objects.get(pk=slot.pk)

    def assign(self, slot=None, se=None, actor=None):
        slot = self.fresh(slot or self.slot)
        OV.assign_slot(self.project_a, (actor or self.sayan).user, slot.pk, slot.status,
                       se or self.se_v)
        return self.fresh(slot)

    def started(self, slot=None, se=None):
        """The slot assigned to `se` and started by them, checklist confirmed."""
        if OS.checklist_confirmation() is None:
            self.confirm()
        slot = self.assign(slot, se)
        return OV.start_visit(self.project_a, (se or self.se_v).user, slot.pk)

    def stored(self, n=1):
        return [{'file_name': f'p{i}.jpg', 'bucket': BILLS,
                 'path': f'{self.project_a.project_id}/om-visit/{uuid.uuid4().hex}.jpg',
                 'content_type': 'image/jpeg', 'size_kb': 1} for i in range(n)]

    def answer(self, visit, order, answer, remark='', photos=1, se=None):
        point = visit.points.get(order=order)
        return OV.save_answer(self.project_a, (se or self.se_v).user, visit.slot_id, point.pk,
                              answer, remark, self.stored(photos))

    def answer_all(self, visit, no=(), se=None):
        for point in visit.points.order_by('order'):
            if point.order in no:
                self.answer(visit, point.order, VP.NO, f'Fault at {point.order}', se=se)
            else:
                self.answer(visit, point.order, VP.YES, se=se)

    def submit(self, visit, customer='Mr Rao', se=None):
        return OV.submit_visit(self.project_a, (se or self.se_v).user, visit.slot_id, customer, [])

    def visit_url(self, slot, name='om_visit', *extra):
        return reverse(name, args=[self.project_a.project_id, slot.pk, *extra])


# ---------------------------------------------------------------------------
# T1 — constraints
# ---------------------------------------------------------------------------

class ConstraintTests(VisitFixture):

    def test_slot_holder_matches_status(self):
        for status, se in ((S.ASSIGNED, None), (S.IN_PROGRESS, None), (S.DONE, None),
                           (S.PLANNED, self.se_v)):
            with self.subTest(status=status, se=bool(se)):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    S.objects.filter(pk=self.slot.pk).update(status=status, assigned_to=se)

    def test_visit_point_rules(self):
        visit = self.started()
        point = visit.points.first()
        for fields in ({'answer': 'maybe'},
                       {'answer': VP.NO, 'remark': '', 'answered_by': self.se_v,
                        'answered_at': timezone.now()},
                       {'answer': VP.YES}):          # answered without who / when
            with self.subTest(fields=fields):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    VP.objects.filter(pk=point.pk).update(**fields)
        with self.assertRaises(IntegrityError), transaction.atomic():
            VP.objects.create(visit=visit, point=point.point, text='dup', order=9)

    def test_ticket_source_and_priority_event_fields(self):
        visit = self.started()
        self.answer_all(visit, no=(1,))
        ticket = self.submit(visit).ticket
        with self.assertRaises(IntegrityError), transaction.atomic():
            T.objects.filter(pk=ticket.pk).update(source='email')
        with self.assertRaises(IntegrityError), transaction.atomic():
            TEV.objects.create(ticket=ticket, kind=TEV.PRIORITY, from_status=T.OPEN,
                               to_status=T.OPEN, actor=self.sayan, note='x')

    def test_one_visit_per_slot(self):
        visit = self.started()
        with self.assertRaises(IntegrityError), transaction.atomic():
            V.objects.create(slot=visit.slot, project=self.project_a, started_by=self.se_v,
                             started_at=timezone.now(), visit_date=self.today)


# ---------------------------------------------------------------------------
# B6b-P1 — assign, reassign, unassign
# ---------------------------------------------------------------------------

class AssignTests(VisitFixture):

    def test_assign_then_reassign_with_events(self):
        slot = self.assign()
        self.assertEqual((slot.status, slot.assigned_to_id), (S.ASSIGNED, self.se_v.pk))
        slot = self.assign(se=self.se_w)
        self.assertEqual((slot.status, slot.assigned_to_id), (S.ASSIGNED, self.se_w.pk))
        events = list(EV.objects.filter(slot=slot).order_by('pk')
                      .values_list('kind', 'assignee_id', 'previous_assignee_id', 'actor_id'))
        self.assertEqual(events, [(EV.SLOT_ASSIGNED, self.se_v.pk, None, self.sayan.pk),
                                  (EV.SLOT_REASSIGNED, self.se_w.pk, self.se_v.pk, self.sayan.pk)])
        self.assertFalse(P.user_can_act_on_om_visit(self.se_v.user, slot))
        self.assertTrue(P.user_can_act_on_om_visit(self.se_w.user, slot))
        with self.assertRaisesMessage(OV.VisitRefused, 'already with'):
            self.assign(se=self.se_w)

    def test_only_managers_assign_and_only_to_an_active_se(self):
        for actor in (self.pm_a, self.coord_a, self.ceo, self.se_a, self.finance):
            with self.subTest(actor=actor.user.username):
                self.assertFalse(P.user_can_assign_om_visit(actor.user))
                with self.assertRaisesMessage(OV.VisitRefused, OV.NOT_ALLOWED):
                    self.assign(actor=actor)
        self.assign(actor=self.admin)
        for se in (self.pm_a, self.finance):
            with self.subTest(assignee=se.user.username):
                with self.assertRaisesMessage(OV.VisitRefused, 'active Site Engineer'):
                    self.assign(se=se)
        self.se_w.is_active = False
        self.se_w.save()
        with self.assertRaisesMessage(OV.VisitRefused, 'active Site Engineer'):
            self.assign(se=self.se_w)

    def test_unassign_from_assigned_only(self):
        slot = self.assign()
        OV.unassign_slot(self.project_a, self.sayan.user, slot.pk, S.ASSIGNED)
        slot = self.fresh(slot)
        self.assertEqual((slot.status, slot.assigned_to_id), (S.PLANNED, None))
        event = EV.objects.filter(slot=slot).latest('pk')
        self.assertEqual((event.kind, event.previous_assignee_id), (EV.SLOT_UNASSIGNED, self.se_v.pk))
        visit = self.started(slot)
        with self.assertRaisesMessage(OV.VisitRefused, 'can be reassigned'):
            OV.unassign_slot(self.project_a, self.sayan.user, visit.slot_id, S.IN_PROGRESS)

    def test_stale_page_is_refused(self):
        slot = self.assign()
        with self.assertRaisesMessage(OV.VisitRefused, 'someone changed it'):
            OV.assign_slot(self.project_a, self.sayan.user, slot.pk, S.PLANNED, self.se_w)
        self.assertEqual(self.fresh(slot).assigned_to_id, self.se_v.pk)

    def test_done_and_cancelled_cannot_be_assigned(self):
        OS.cancel_slot(self.project_a, self.sayan.user, self.slot.pk, 'House sold')
        with self.assertRaisesMessage(OV.VisitRefused, 'cannot be assigned'):
            OV.assign_slot(self.project_a, self.sayan.user, self.slot.pk, S.CANCELLED, self.se_v)

    def test_reassign_in_progress_keeps_answers_and_moves_authority(self):
        visit = self.started()
        self.answer(visit, 1, VP.YES)
        slot = self.assign(visit.slot, se=self.se_w)
        self.assertEqual(slot.status, S.IN_PROGRESS)
        point = visit.points.get(order=1)
        self.assertEqual((point.answer, point.answered_by_id), (VP.YES, self.se_v.pk))
        with self.assertRaisesMessage(OV.VisitRefused, OV.ONLY_ASSIGNEE):
            self.answer(visit, 2, VP.YES, se=self.se_v)
        self.answer(visit, 2, VP.YES, se=self.se_w)
        self.assertEqual(visit.points.get(order=2).answered_by_id, self.se_w.pk)

    def test_screens(self):
        url = self.visit_url(self.slot, 'om_slot_assign')
        data = {'expected_status': S.PLANNED, 'assignee': self.se_v.pk, 'back': 'planned',
                'tab': 'upcoming', 'unassigned': 'on'}
        for profile, status in ((self.pm_a, 403), (self.ceo, 403), (self.coord_a, 403)):
            with self.subTest(user=profile.user.username):
                self.assertEqual(_client_for(profile).post(url, data).status_code, status)
        for profile in (self.finance, self.se_w, self.bd):
            with self.subTest(user=profile.user.username):
                status = _client_for(profile).post(url, data).status_code
                self.assertEqual(status, 403 if P.user_can_view_project(profile.user,
                                                                         self.project_a) else 404)
        self.assertEqual(self.fresh(self.slot).status, S.PLANNED)
        response = _client_for(self.sayan).post(url, data)
        self.assertRedirects(response, reverse('om_planned_visits')
                             + f'?tab=upcoming&unassigned=1#slot-{self.slot.pk}',
                             fetch_redirect_response=False)
        self.assertEqual(self.fresh(self.slot).assigned_to_id, self.se_v.pk)
        # The back link cannot be steered off-site: an unknown `back` is refused.
        response = _client_for(self.sayan).post(
            self.visit_url(self.slot, 'om_slot_unassign'),
            {'expected_status': S.ASSIGNED, 'back': 'https://evil.example'})
        self.assertTrue(response['Location'].startswith('/'))
        self.assertEqual(self.fresh(self.slot).status, S.ASSIGNED)

    def test_a_slot_of_another_site_is_404(self):
        self.handover(project=self.project_b)
        other = self.slots(self.line(project=self.project_b,
                                     first_due=self.today + timedelta(days=5)))[0]
        response = _client_for(self.sayan).post(self.visit_url(other, 'om_slot_assign'),
                                                {'expected_status': S.PLANNED,
                                                 'assignee': self.se_v.pk})
        self.assertEqual(response.status_code, 404)


# ---------------------------------------------------------------------------
# B6b-P2 — who reads and acts
# ---------------------------------------------------------------------------

class ReadTests(VisitFixture):

    def test_readers_and_404_for_everyone_else(self):
        slot = self.assign()
        url = self.visit_url(slot)
        for profile in (self.sayan, self.admin, self.ceo, self.pm_a, self.coord_a, self.se_v):
            with self.subTest(user=profile.user.username):
                self.assertEqual(_client_for(profile).get(url).status_code, 200)
        for profile in (self.se_w, self.se_a, self.finance, self.bd, self.scm, self.design_a,
                        self.sysadmin, self.pm_b):
            with self.subTest(user=profile.user.username):
                self.assertEqual(_client_for(profile).get(url).status_code, 404)

    def test_a_past_holder_keeps_reading_not_acting(self):
        slot = self.assign()
        self.assign(slot, se=self.se_w)
        self.assertEqual(_client_for(self.se_v).get(self.visit_url(slot)).status_code, 200)
        self.assertFalse(P.user_can_act_on_om_visit(self.se_v.user, self.fresh(slot)))
        self.assertEqual(_client_for(self.se_v).post(self.visit_url(slot, 'om_visit_start'))
                         .status_code, 403)

    def test_readers_cannot_act(self):
        self.confirm()
        slot = self.assign()
        for profile in (self.sayan, self.pm_a, self.ceo):
            with self.subTest(user=profile.user.username):
                self.assertEqual(_client_for(profile).post(self.visit_url(slot, 'om_visit_start'))
                                 .status_code, 403)
        self.assertEqual(self.fresh(slot).status, S.ASSIGNED)

    def test_no_site_visibility_moves(self):
        """A visit assignment grants nothing on the site (RR-4)."""
        people = (self.se_v, self.se_w, self.finance, self.pm_a, self.sayan, self.ceo)
        before = {p.pk: P.user_can_view_project(p.user, self.project_a) for p in people}
        visit = self.started()
        self.answer_all(visit, no=(2,))
        self.submit(visit)
        after = {p.pk: P.user_can_view_project(p.user, self.project_a) for p in people}
        self.assertEqual(before, after)
        self.assertFalse(after[self.se_v.pk])
        self.assertIn(_client_for(self.se_v).get(
            reverse('project_overview', args=[self.project_a.project_id])).status_code, (403, 404))

    def test_visit_page_draws_no_site_link_for_the_se(self):
        slot = self.assign()
        page = _client_for(self.se_v).get(self.visit_url(slot))
        self.assertFalse(page.context['show_site_link'])
        self.assertNotContains(page, reverse('project_overview', args=[self.project_a.project_id]))
        self.assertContains(page, 'id="visit-site"')


# ---------------------------------------------------------------------------
# B6b-P3 / P4 — start and the snapshot
# ---------------------------------------------------------------------------

class StartTests(VisitFixture):

    def test_refused_while_the_checklist_is_a_draft(self):
        slot = self.assign()
        with self.assertRaisesMessage(OV.VisitRefused, OV.CHECKLIST_DRAFT):
            OV.start_visit(self.project_a, self.se_v.user, slot.pk)
        page = _client_for(self.se_v).get(self.visit_url(slot))
        self.assertContains(page, 'id="visit-start-blocked"')
        self.assertContains(page, 'Checklist not confirmed by O&amp;M yet')
        response = _client_for(self.se_v).post(self.visit_url(slot, 'om_visit_start'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.fresh(slot).status, S.ASSIGNED)
        self.assertFalse(V.objects.exists())

    def test_refused_on_a_site_that_is_not_active(self):
        self.confirm()
        slot = self.assign()
        Project.objects.filter(pk=self.project_a.pk).update(status='On Hold')
        with self.assertRaisesMessage(OV.VisitRefused, 'Site is On Hold'):
            OV.start_visit(self.project_a, self.se_v.user, slot.pk)
        self.assertContains(_client_for(self.se_v).get(self.visit_url(slot)),
                            'id="visit-start-blocked"')

    def test_only_the_assignee_and_only_once(self):
        self.confirm()
        slot = self.assign()
        with self.assertRaisesMessage(OV.VisitRefused, OV.ONLY_ASSIGNEE):
            OV.start_visit(self.project_a, self.se_w.user, slot.pk)
        OV.start_visit(self.project_a, self.se_v.user, slot.pk)
        with self.assertRaises(OV.VisitRefused):
            OV.start_visit(self.project_a, self.se_v.user, slot.pk)

    def test_any_day_early_or_late(self):
        for slot in (self.slots(self.cl, current_due__gte=self.today)[-1], self.overdue_slot):
            with self.subTest(due=slot.current_due):
                visit = self.started(slot)
                self.assertEqual(visit.visit_date, self.today)

    def test_snapshot_is_ordered_and_frozen(self):
        self.confirm()
        OS.retire_point(self.sayan.user, self.p2.pk, 'merged')
        visit = self.started()
        self.assertEqual(list(visit.points.order_by('order').values_list('order', 'text', 'help_text')),
                         [(1, 'Modules clean', ''), (2, 'Earthing intact', 'Look at the pit')])
        slot = self.fresh(visit.slot)
        self.assertEqual(slot.status, S.IN_PROGRESS)
        self.assertTrue(EV.objects.filter(slot=slot, kind=EV.VISIT_STARTED, actor=self.se_v).exists())
        OS.add_point(self.sayan.user, 'Cables tied')
        OS.retire_point(self.sayan.user, self.p1.pk, 'reworded')
        OS.move_point(self.sayan.user, self.p3.pk, 'up')
        self.assertEqual(list(visit.points.order_by('order').values_list('text', flat=True)),
                         ['Modules clean', 'Earthing intact'])


# ---------------------------------------------------------------------------
# B6b-P5 / answer 11 — answers and photos
# ---------------------------------------------------------------------------

class AnswerTests(VisitFixture):

    def setUp(self):
        super().setUp()
        self.visit = self.started()

    def test_answer_rules(self):
        with self.assertRaisesMessage(OV.VisitRefused, 'needs one'):
            self.answer(self.visit, 1, VP.YES, photos=0)
        with self.assertRaisesMessage(OV.VisitRefused, 'needs one'):
            self.answer(self.visit, 1, VP.NO, 'Dusty', photos=0)
        with self.assertRaisesMessage(OV.VisitRefused, 'remark is required'):
            self.answer(self.visit, 1, VP.NO, '  ')
        with self.assertRaisesMessage(OV.VisitRefused, 'At most 3'):
            self.answer(self.visit, 1, VP.YES, photos=4)
        self.answer(self.visit, 3, VP.NA, photos=0)
        self.answer(self.visit, 1, VP.NO, 'Dusty')
        point = self.visit.points.get(order=1)
        self.assertEqual((point.answer, point.remark, point.answered_by_id),
                         (VP.NO, 'Dusty', self.se_v.pk))

    def test_new_photos_replace_and_a_save_without_photos_keeps_them(self):
        self.answer(self.visit, 1, VP.YES, photos=2)
        point = self.visit.points.get(order=1)
        first = set(point.photos.values_list('pk', flat=True))
        self.answer(self.visit, 1, VP.NO, 'Cracked', photos=0)    # keeps the two
        self.assertEqual(set(point.photos.filter(replaced_at__isnull=True)
                             .values_list('pk', flat=True)), first)
        self.answer(self.visit, 1, VP.YES, photos=1)                # replaces them
        current = point.photos.filter(replaced_at__isnull=True)
        self.assertEqual(current.count(), 1)
        self.assertEqual(point.photos.filter(pk__in=first, replaced_at__isnull=False).count(), 2)
        self.assertEqual(list(ResidentialVisitAnswer.objects.filter(visit_point=point)
                              .order_by('pk').values_list('answer', flat=True)),
                         [VP.YES, VP.NO, VP.YES])
        # Each photo is tied to the save it came with.
        self.assertEqual(current.get().answer.answer, VP.YES)

    def test_screen_save_stores_the_checked_type_and_redirects_to_the_point(self):
        point = self.visit.points.get(order=1)
        url = self.visit_url(self.visit.slot, 'om_visit_answer', point.pk)
        response = _client_for(self.se_v).post(url, {'answer': 'yes', 'remark': '',
                                                     'photos': [_jpg(), _jpg('b.jpg')]})
        self.assertRedirects(response, self.visit_url(self.visit.slot) + f'#point-{point.pk}',
                             fetch_redirect_response=False)
        photos = list(ResidentialVisitPhoto.objects.filter(visit_point=point))
        self.assertEqual(len(photos), 2)
        self.assertTrue(all(p.content_type == 'image/jpeg' and p.bucket == BILLS
                            and f'/{OV.VISIT_PHOTO_KIND}/' in p.path for p in photos))
        upload = self.photo_store.return_value.storage.from_.return_value.upload
        self.assertEqual(upload.call_count, 2)

    def test_screen_refusal_keeps_the_remark_and_stores_nothing(self):
        point = self.visit.points.get(order=1)
        url = self.visit_url(self.visit.slot, 'om_visit_answer', point.pk)
        response = _client_for(self.se_v).post(url, {'answer': 'no', 'remark': 'Bird droppings'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-point-error')
        self.assertContains(response, 'Bird droppings')
        response = _client_for(self.se_v).post(
            url, {'answer': 'yes', 'photos': [_jpg('fake.jpg', data=b'GIF89a not a jpeg')]})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(ResidentialVisitPhoto.objects.exists())
        self.photo_store.return_value.storage.from_.return_value.upload.assert_not_called()
        self.assertEqual(self.visit.points.get(order=1).answer, '')

    def test_photo_link_for_readers_only(self):
        self.answer(self.visit, 1, VP.YES)
        photo = ResidentialVisitPhoto.objects.get()
        url = self.visit_url(self.visit.slot, 'om_visit_photo', photo.pk)
        for profile in (self.se_v, self.sayan, self.pm_a):
            with self.subTest(user=profile.user.username):
                response = _client_for(profile).get(url)
                self.assertEqual((response.status_code, response['Location']), (302, SIGNED))
        for profile in (self.se_w, self.finance):
            with self.subTest(user=profile.user.username):
                self.assertEqual(_client_for(profile).get(url).status_code, 404)


# ---------------------------------------------------------------------------
# B6b-P6 / P7 / P8 — submit and the ticket
# ---------------------------------------------------------------------------

class SubmitTests(VisitFixture):

    def test_refused_while_a_point_is_blank(self):
        visit = self.started()
        self.answer(visit, 1, VP.YES)
        with self.assertRaisesMessage(OV.VisitRefused, '2 not answered yet (points 2, 3)'):
            self.submit(visit)
        response = _client_for(self.se_v).post(self.visit_url(visit.slot, 'om_visit_submit'),
                                               {'customer_name': 'Mr Rao'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="visit-submit-error"')
        self.assertContains(response, 'value="Mr Rao"')
        self.assertEqual(self.fresh(visit.slot).status, S.IN_PROGRESS)

    def test_all_yes_is_done_without_a_ticket(self):
        visit = self.started()
        self.answer_all(visit)
        visit = self.submit(visit)
        slot = self.fresh(visit.slot)
        self.assertEqual((visit.status, slot.status, slot.assigned_to_id, visit.done_late_days,
                          visit.ticket_id, visit.customer_name),
                         (V.SUBMITTED, S.DONE, self.se_v.pk, 0, None, 'Mr Rao'))
        self.assertFalse(T.objects.exists())
        self.assertTrue(EV.objects.filter(slot=slot, kind=EV.VISIT_DONE).exists())
        # Authority ends at submit; reading stays.
        self.assertFalse(P.user_can_act_on_om_visit(self.se_v.user, slot))
        self.assertTrue(P.user_can_read_om_visit(self.se_v.user, slot, self.project_a))
        with self.assertRaisesMessage(OV.VisitRefused, OV.ONLY_ASSIGNEE):
            self.submit(visit)

    def test_done_late_on_an_overdue_slot(self):
        visit = self.started(self.overdue_slot)
        self.answer_all(visit)
        visit = self.submit(visit)
        self.assertEqual(visit.done_late_days, (self.today - self.overdue_slot.current_due).days)
        page = _client_for(self.sayan).get(self.schedule_url())
        self.assertContains(page, f'data-done-late="{visit.done_late_days}"')

    def test_no_answers_raise_one_medium_ticket(self):
        visit = self.started()
        self.answer(visit, 1, VP.NO, 'Heavy dust on row 2')
        self.answer(visit, 2, VP.YES)
        self.answer(visit, 3, VP.NO, 'Pit cover broken')
        visit = self.submit(visit, customer='Mrs Iyer')
        ticket = visit.ticket
        self.assertEqual(T.objects.count(), 1)
        self.assertEqual((ticket.source, ticket.category, ticket.priority, ticket.status,
                          ticket.assigned_to_id, ticket.raised_by_id, ticket.reported_on,
                          ticket.customer_contact_name, ticket.customer_contact_phone,
                          ticket.target_hours),
                         (T.SOURCE_VISIT, T.CATEGORY_OTHER, 'medium', T.OPEN, None, self.se_v.pk,
                          visit.visit_date, 'Mrs Iyer', '', 72))
        self.assertIn('Raised from the Panel cleaning visit due', ticket.description)
        self.assertIn('1. Modules clean — Heavy dust on row 2', ticket.description)
        self.assertIn('2. Earthing intact — Pit cover broken', ticket.description)
        self.assertIn(f'Visit: {self.visit_url(visit.slot)}', ticket.description)
        self.assertNotIn('Inverter', ticket.description)
        self.assertEqual(list(TEV.objects.filter(ticket=ticket).values_list('kind', flat=True)),
                         [TEV.RAISE])
        page = _client_for(self.sayan).get(self.visit_url(visit.slot))
        self.assertContains(page, 'id="visit-ticket"')
        self.assertContains(page, f'#{ticket.pk}')

    def test_no_medium_target_rolls_everything_back(self):
        visit = self.started()
        self.answer_all(visit, no=(1,))
        OMPriorityTarget.objects.filter(priority='medium').delete()
        with self.assertRaisesMessage(OV.VisitRefused, 'Medium priority has no response target'):
            self.submit(visit)
        visit.refresh_from_db()
        self.assertEqual((visit.status, self.fresh(visit.slot).status), (V.IN_PROGRESS, S.IN_PROGRESS))
        self.assertFalse(T.objects.exists())

    def test_submit_after_the_site_left_active(self):
        visit = self.started()
        self.answer_all(visit, no=(2,))
        Project.objects.filter(pk=self.project_a.pk).update(status='On Hold')
        visit = self.submit(visit)
        self.assertIsNotNone(visit.ticket_id)
        self.assertEqual(self.fresh(visit.slot).status, S.DONE)

    def test_staff_note_on_a_submitted_visit(self):
        visit = self.started()
        self.answer_all(visit)
        with self.assertRaises(OV.VisitRefused):
            OV.add_visit_note(self.project_a, self.sayan.user, visit.slot_id, 'early')
        self.submit(visit)
        for profile in (self.pm_a, self.se_v, self.ceo):
            with self.subTest(user=profile.user.username):
                with self.assertRaises(OV.VisitRefused):
                    OV.add_visit_note(self.project_a, profile.user, visit.slot_id, 'x')
        response = _client_for(self.sayan).post(self.visit_url(visit.slot, 'om_visit_note'),
                                                {'note': 'Photo 2 is of the neighbour roof'})
        self.assertEqual(response.status_code, 302)
        self.assertContains(_client_for(self.se_v).get(self.visit_url(visit.slot)),
                            'Photo 2 is of the neighbour roof')


class DoneLateMidnightTests(VisitFixture):
    """IST midnight for done-late (answer 16), one visit per run on its own slot."""

    def _run(self, when, sequence):
        day = date(2026, 12, 6)
        slot = S.objects.create(line=self.cl, rule_version=sequence, sequence=1,
                                original_due=day, current_due=day)
        with mock.patch('django.utils.timezone.now', return_value=when):
            visit = self.started(slot)
            self.answer_all(visit)
            return self.submit(visit).done_late_days

    def test_before_and_after_midnight(self):
        self.assertEqual(self._run(datetime(2026, 12, 6, 18, 29, tzinfo=dt_timezone.utc), 50), 0)
        self.assertEqual(self._run(datetime(2026, 12, 6, 18, 31, tzinfo=dt_timezone.utc), 51), 1)


# ---------------------------------------------------------------------------
# Answers 4 and 15 — the visit ticket afterwards
# ---------------------------------------------------------------------------

class VisitTicketTests(VisitFixture):

    def setUp(self):
        super().setUp()
        visit = self.started()
        self.answer_all(visit, no=(1,))
        self.visit = self.submit(visit)
        self.ticket = self.visit.ticket

    def change(self, priority, actor=None, note='Customer has no power'):
        self.ticket.refresh_from_db()
        return OT.change_ticket_priority(self.project_a, (actor or self.sayan).user,
                                         self.ticket.pk, self.ticket.status, priority, note)

    def test_the_raiser_se_cannot_cancel_a_visit_ticket(self):
        self.assertFalse(P.user_can_cancel_om_ticket(self.se_v.user, self.ticket))
        self.assertTrue(P.user_can_cancel_om_ticket(self.sayan.user, self.ticket))
        # A manual ticket's raiser keeps the right.
        manual = T.objects.create(
            project=self.project_a, category=T.CATEGORY_OTHER, priority='low', description='x',
            customer_contact_name='C', reported_on=self.today, raised_on=self.today,
            raised_by=self.pm_a, raised_at=timezone.now(), target_hours=168,
            response_due_at=timezone.now() + timedelta(hours=168), status=T.OPEN)
        self.assertTrue(P.user_can_cancel_om_ticket(self.pm_a.user, manual))

    def test_priority_change_before_attended_retimes_the_response(self):
        ticket = self.change('high')
        self.assertEqual((ticket.priority, ticket.target_hours, ticket.response_due_at),
                         ('high', 24, ticket.raised_at + timedelta(hours=24)))
        event = TEV.objects.get(ticket=ticket, kind=TEV.PRIORITY)
        self.assertEqual((event.old_priority, event.new_priority, event.due_kept,
                          event.old_due_at, event.new_due_at, event.note),
                         ('medium', 'high', False, ticket.raised_at + timedelta(hours=72),
                          ticket.raised_at + timedelta(hours=24), 'Customer has no power'))
        with self.assertRaisesMessage(OT.TicketRefused, 'already High'):
            self.change('high')

    def test_priority_change_after_attended_keeps_the_due(self):
        OT.assign_ticket(self.project_a, self.sayan.user, self.ticket.pk, T.OPEN, self.se_w)
        OT.start_ticket(self.project_a, self.se_w.user, self.ticket.pk, T.ASSIGNED)
        self.ticket.refresh_from_db()
        due, hours = self.ticket.response_due_at, self.ticket.target_hours
        ticket = self.change('low')
        self.assertEqual((ticket.priority, ticket.target_hours, ticket.response_due_at),
                         ('low', hours, due))
        self.assertTrue(TEV.objects.get(ticket=ticket, kind=TEV.PRIORITY).due_kept)
        page = _client_for(self.sayan).get(reverse('om_ticket_detail',
                                                   args=[self.project_a.project_id, ticket.pk]))
        self.assertContains(page, 'response already measured')

    def test_who_changes_priority(self):
        for profile in (self.se_v, self.ceo, self.finance):
            with self.subTest(user=profile.user.username):
                self.assertFalse(P.user_can_change_ticket_priority(profile.user, self.ticket))
                with self.assertRaises(OT.TicketRefused):
                    self.change('high', actor=profile)
        for profile in (self.sayan, self.admin, self.pm_a, self.coord_a):
            with self.subTest(user=profile.user.username):
                self.assertTrue(P.user_can_change_ticket_priority(profile.user, self.ticket))
        OT.cancel_ticket(self.project_a, self.sayan.user, self.ticket.pk, T.OPEN, 'Duplicate')
        self.ticket.refresh_from_db()
        self.assertFalse(P.user_can_change_ticket_priority(self.sayan.user, self.ticket))

    def test_screen_and_from_visit_link(self):
        url = reverse('om_ticket_priority', args=[self.project_a.project_id, self.ticket.pk])
        data = {'expected_status': T.OPEN, 'priority': 'high', 'note': 'x'}
        # The SE who raised it cannot read the ticket at all (404, nothing revealed); the
        # CEO reads it but may not change it (403).
        self.assertEqual(_client_for(self.se_v).post(url, data).status_code, 404)
        self.assertEqual(_client_for(self.ceo).post(url, data).status_code, 403)
        response = _client_for(self.sayan).post(url, {'expected_status': T.OPEN,
                                                      'priority': 'high', 'note': 'No power'})
        self.assertEqual(response.status_code, 302)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.priority, 'high')
        page = _client_for(self.sayan).get(reverse('om_ticket_detail',
                                                   args=[self.project_a.project_id, self.ticket.pk]))
        self.assertContains(page, 'data-ticket-from-visit')
        self.assertContains(page, 'id="ticket-from-visit"')
        self.assertContains(page, self.visit_url(self.visit.slot))
        self.assertContains(page, 'data-priority-change')
        queue = _client_for(self.sayan).get(reverse('om_site_tickets',
                                                    args=[self.project_a.project_id]))
        self.assertContains(queue, 'data-ticket-from-visit')


# ---------------------------------------------------------------------------
# Answers 9 / 10 and T0 — the plan around assigned and started visits
# ---------------------------------------------------------------------------

class PlanInteractionTests(VisitFixture):

    def setUp(self):
        super().setUp()
        future = self.slots(self.cl, current_due__gte=self.today)
        self.assigned_slot = self.assign(future[0])
        self.started_visit = self.started(future[1])

    def test_end_line_cancels_assigned_and_keeps_in_progress(self):
        OS.end_line(self.project_a, self.sayan.user, self.cl.pk, 'Customer moved')
        slot = self.fresh(self.assigned_slot)
        self.assertEqual((slot.status, slot.assigned_to_id), (S.CANCELLED, None))
        event = EV.objects.get(slot=slot, kind=EV.SLOT_CANCELLED)
        self.assertEqual(event.previous_assignee_id, self.se_v.pk)
        self.assertIn('the visit was assigned', event.reason)
        self.assertEqual(self.fresh(self.started_visit.slot).status, S.IN_PROGRESS)
        self.assertFalse(P.user_can_act_on_om_visit(self.se_v.user, slot))

    def test_rule_change_and_rebuild_treat_assigned_as_planned(self):
        OS.save_line(self.project_a, self.sayan.user, line_pk=self.cl.pk, interval_months=2,
                     first_due=self.cl.first_due, accept_overdue=True)
        self.assertEqual(self.fresh(self.assigned_slot).status, S.CANCELLED)
        self.assertEqual(self.fresh(self.started_visit.slot).status, S.IN_PROGRESS)
        fresh = S.objects.filter(line=self.cl, status=S.PLANNED,
                                 current_due__gte=self.today).order_by('current_due').first()
        self.assign(fresh)
        self.withdraw_orm()
        OS.rebuild_from_amc(self.project_a, self.sayan.user)
        self.assertEqual(self.fresh(fresh).status, S.CANCELLED)
        self.assertEqual(self.fresh(self.started_visit.slot).status, S.IN_PROGRESS)

    def test_cancel_and_move(self):
        new = self.assigned_slot.current_due + timedelta(days=3)
        OS.move_slot(self.project_a, self.sayan.user, self.assigned_slot.pk, new, 'Rain')
        slot = self.fresh(self.assigned_slot)
        self.assertEqual((slot.current_due, slot.assigned_to_id), (new, self.se_v.pk))
        with self.assertRaises(OS.PlanRefused):
            OS.move_slot(self.project_a, self.sayan.user, self.started_visit.slot_id, new, 'x')
        with self.assertRaises(OS.PlanRefused):
            OS.cancel_slot(self.project_a, self.sayan.user, self.started_visit.slot_id, 'x')
        OS.cancel_slot(self.project_a, self.sayan.user, slot.pk, 'House sold')
        slot = self.fresh(slot)
        self.assertEqual((slot.status, slot.assigned_to_id), (S.CANCELLED, None))
        self.assertEqual(EV.objects.get(slot=slot, kind=EV.SLOT_CANCELLED).previous_assignee_id,
                         self.se_v.pk)

    def test_switch_off_blocked_by_future_assigned_or_in_progress(self):
        S.objects.filter(line=self.cl, status=S.PLANNED).update(
            status=S.CANCELLED, cancel_kind=S.CANCEL_USER, cancel_note='x',
            cancelled_by=self.sayan, cancelled_at=timezone.now())
        with self.assertRaisesMessage(OS.PlanRefused, 'due from today'):
            OS.set_visit_type_active(self.sayan.user, self.cleaning.pk, False)

    def test_overdue_counts_open_statuses_and_card_shows_assigned(self):
        self.assign(self.overdue_slot, se=self.se_w)
        overdue = S.objects.filter(line=self.cl, status__in=S.OPEN_STATUSES,
                                   current_due__lt=self.today).count()
        page = _client_for(self.pm_a).get(reverse('project_overview',
                                                  args=[self.project_a.project_id]))
        self.assertContains(page, f'{overdue} overdue')
        self.assertContains(page, '3 assigned')
        planned = _client_for(self.sayan).get(reverse('om_planned_visits') + '?tab=overdue')
        self.assertEqual(planned.context['tabs'][0][2], overdue)

    def test_not_active_site(self):
        Project.objects.filter(pk=self.project_a.pk).update(status='On Hold')
        with self.assertRaisesMessage(OS.PlanRefused, 'Site is On Hold'):
            self.line(self.inspection)
        with self.assertRaisesMessage(OS.PlanRefused, 'Site is On Hold'):
            OS.rebuild_from_amc(self.project_a, self.sayan.user)
        future_open = S.objects.filter(line=self.cl, status__in=S.MOVABLE_STATUSES,
                                       current_due__gte=self.today).count()
        page = _client_for(self.sayan).get(self.schedule_url())
        self.assertContains(page, 'id="schedule-site-not-active"')
        self.assertContains(page, f'{future_open} planned or assigned visit')
        self.assertNotContains(page, 'id="schedule-add"')
        self.assertNotContains(page, 'data-line-forms')
        card = _client_for(self.pm_a).get(reverse('project_overview',
                                                  args=[self.project_a.project_id]))
        self.assertContains(card, 'id="handover-card-schedule-not-active"')
        # Move and cancel stay open so O&M can clear the plan.
        OS.cancel_slot(self.project_a, self.sayan.user, self.assigned_slot.pk, 'On hold')
        # Assigning is allowed whatever the site's status (B6b-P10).
        self.assign(self.slots(self.cl, status=S.PLANNED, current_due__gte=self.today)[0])


# ---------------------------------------------------------------------------
# T4 — My O&M work, Planned visits, query counts
# ---------------------------------------------------------------------------

class ScreenTests(VisitFixture):

    def test_my_work(self):
        held = self.assign()
        visit = self.started(self.overdue_slot)
        self.answer_all(visit)
        self.submit(visit)
        for name in ('om_my_work', 'om_my_tickets'):
            with self.subTest(url=name):
                page = _client_for(self.se_v).get(reverse(name))
                self.assertEqual(page.status_code, 200)
                self.assertEqual([s.pk for s in page.context['visits_now']], [held.pk])
                self.assertEqual([s.pk for s in page.context['visits_done']], [visit.slot_id])
                self.assertContains(page, 'id="my-visits-current"')
                self.assertContains(page, 'id="my-visits-done"')
                self.assertNotContains(page, reverse('project_overview',
                                                     args=[self.project_a.project_id]))
        for profile in (self.pm_a, self.sayan, self.finance):
            with self.subTest(user=profile.user.username):
                self.assertEqual(_client_for(profile).get(reverse('om_my_work')).status_code, 403)
        Project.objects.filter(pk=self.project_a.pk).update(is_deleted=True)
        page = _client_for(self.se_v).get(reverse('om_my_work'))
        self.assertEqual((page.context['visits_now'], page.context['visits_done']), ([], []))

    def test_se_dashboard_link_is_renamed(self):
        page = _client_for(self.se_v).get(reverse('dashboard_site_engineer'))
        self.assertContains(page, 'My O&amp;M work')
        self.assertNotContains(page, 'My O&amp;M tickets')

    def test_planned_visits_shows_the_se_and_filters_unassigned(self):
        held = self.assign()
        page = _client_for(self.sayan).get(reverse('om_planned_visits') + '?tab=upcoming')
        rows = [s.pk for s in page.context['rows']]
        self.assertIn(held.pk, rows)
        self.assertContains(page, 'data-assign')
        self.assertContains(page, self.visit_url(held))
        page = _client_for(self.sayan).get(reverse('om_planned_visits') + '?tab=upcoming&unassigned=1')
        self.assertNotIn(held.pk, [s.pk for s in page.context['rows']])
        self.assertTrue(all(s.status == S.PLANNED for s in page.context['rows']))
        self.assertContains(page, 'id="visits-filter-all"')

    def _count(self, client, url):
        client.get(url)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(client.get(url).status_code, 200)
        return len(ctx)

    def test_pages_are_flat_in_slots_points_and_photos(self):
        # A third type keeps the add form drawn on the site page throughout (as B6a).
        OMVisitType.objects.create(name='Earthing check', order=3)
        self.confirm()
        sayan = _client_for(self.sayan)
        se = _client_for(self.se_v)
        future = self.slots(self.cl, current_due__gte=self.today)
        small = OV.start_visit(self.project_a, self.se_v.user, self.assign(future[0]).pk)
        self.answer_all(small, no=(1,))
        urls = [(sayan, reverse('om_planned_visits') + '?tab=upcoming'),
                (sayan, self.schedule_url()),
                (sayan, reverse('project_overview', args=[self.project_a.project_id])),
                (se, reverse('om_my_work'))]
        before = [self._count(c, u) for c, u in urls]
        visit_before = self._count(se, self.visit_url(small.slot))
        # More: points, photos, held and done slots, another site's plan.
        for n in range(4):
            OS.add_point(self.sayan.user, f'Extra point {n}')
        big = OV.start_visit(self.project_a, self.se_v.user, self.assign(future[1]).pk)
        for point in big.points.order_by('order'):
            OV.save_answer(self.project_a, self.se_v.user, big.slot_id, point.pk, VP.YES, '',
                           self.stored(3))
        self.assign(future[2], se=self.se_w)
        done = self.started(self.overdue_slot)
        self.answer_all(done)
        self.submit(done)
        self.line(self.inspection, interval=1)
        self.handover(project=self.project_b)
        self.line(project=self.project_b, interval=1)
        after = [self._count(c, u) for c, u in urls]
        self.assertEqual(before, after)
        self.assertEqual(visit_before, self._count(se, self.visit_url(big.slot)))
        print(f'\nOM-R-B6b queries: planned visits {after[0]}, site schedule {after[1]}, '
              f'site overview {after[2]}, my work {after[3]}, visit page {visit_before}')
