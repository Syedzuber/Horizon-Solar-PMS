"""
OM-R-B6a — Residential O&M maintenance plan: visit types, the visit checklist, per-site
schedule lines and their dated visit slots (docs/om-residential-rulings.md RR-1, RR-4,
RR-8; the B6a prompt's B6a-P1 to B6a-P11 as amended by the pre-flight answers of 6 Dec
2026, Q1 to Q12).

WHAT IS PINNED HERE
-------------------
    Dates   visit_dates / add_months: month-end clamp without drift, leap years, first
            due on the AMC end, an interval longer than the AMC period (one or zero)
    T1      every database constraint on the seven new tables
    P1      no record, AMC none and a withdrawn handover all refuse a line
    P5/Q4   first due default and bounds; a new line's past dates need the tick
    P7/Q4   a rule change regenerates from today and keeps past-due slots; end line
    P7/Q7   the out-of-date banner for each cause, and "Rebuild from AMC"; Q5 refill
    P8      move keeps the original and shifts nothing else; cancel needs a reason
    P2/Q11  who manages and who reads, helpers and screens
    P4/Q6   checklist: draft edit, confirm once, then retire + add only; order editable
    P3      visit types: rename, duplicate names, switch-off refused with future slots
    P9      overdue in IST across midnight
    Q1      the card line: no query without an AMC, one for readers, none for others;
            the Planned visits and site pages flat in the number of slots

Run with:
    python manage.py test projects.tests_om_r_b6a --settings=solarpms.test_settings
"""
from datetime import date, datetime, timedelta, timezone as dt_timezone
from unittest import mock

from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from . import om_schedules as OS
from . import permissions as P
from .models import (
    OMChecklistEvent, OMChecklistPoint, OMVisitType, OMVisitTypeEvent, Project,
    ResidentialHandover, ResidentialScheduleEvent, ResidentialScheduleLine, ResidentialVisitSlot,
)
from .tests_om_r_b1 import BUCKET, OmFixture
from .tests_residential_baseline import _client_for

S = ResidentialVisitSlot
L = ResidentialScheduleLine
EV = ResidentialScheduleEvent


# ---------------------------------------------------------------------------
# Dates — pure
# ---------------------------------------------------------------------------

class DateTests(SimpleTestCase):

    def test_add_months_clamps_to_month_end(self):
        self.assertEqual(OS.add_months(date(2027, 1, 31), 1), date(2027, 2, 28))
        self.assertEqual(OS.add_months(date(2028, 1, 31), 1), date(2028, 2, 29))  # leap
        self.assertEqual(OS.add_months(date(2026, 11, 15), 3), date(2027, 2, 15))  # new year
        self.assertEqual(OS.add_months(date(2026, 8, 31), 1), date(2026, 9, 30))

    def test_each_date_is_computed_from_the_first_due_so_nothing_drifts(self):
        self.assertEqual(OS.visit_dates(date(2027, 1, 31), 1, date(2027, 4, 30)),
                         [(1, date(2027, 1, 31)), (2, date(2027, 2, 28)),
                          (3, date(2027, 3, 31)), (4, date(2027, 4, 30))])

    def test_leap_day_yearly(self):
        self.assertEqual([d for _, d in OS.visit_dates(date(2028, 2, 29), 12, date(2030, 12, 31))],
                         [date(2028, 2, 29), date(2029, 2, 28), date(2030, 2, 28)])

    def test_first_due_on_the_amc_end_is_one_visit(self):
        self.assertEqual(OS.visit_dates(date(2027, 12, 31), 3, date(2027, 12, 31)),
                         [(1, date(2027, 12, 31))])

    def test_interval_longer_than_the_period(self):
        self.assertEqual(OS.visit_dates(date(2026, 1, 1), 24, date(2026, 12, 31)),
                         [(1, date(2026, 1, 1))])
        self.assertEqual(OS.visit_dates(date(2027, 1, 1), 24, date(2026, 12, 31)), [])

    def test_the_end_is_inclusive_and_the_walk_example(self):
        # Site 062's walk: complimentary AMC 1 Jan 2026 - 31 Dec 2027, cleaning every 3
        # months from the default first due (AMC start + 3 months).
        first = OS.add_months(date(2026, 1, 1), 3)
        self.assertEqual([d for _, d in OS.visit_dates(first, 3, date(2027, 12, 31))],
                         [date(2026, 4, 1), date(2026, 7, 1), date(2026, 10, 1),
                          date(2027, 1, 1), date(2027, 4, 1), date(2027, 7, 1),
                          date(2027, 10, 1)])

    def test_interval_below_one_is_refused(self):
        with self.assertRaises(ValueError):
            OS.visit_dates(date(2027, 1, 1), 0, date(2028, 1, 1))


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------

class PlanFixture(OmFixture):
    """OmFixture (project A a candidate; pm_a / coord_a / se_a on A; pm_b on B; the O&M
    head `sayan`) plus the two visit types (the test schema has no migrations, so 0170's
    seed is not there) and helpers for handovers with an AMC, lines and slots."""

    def setUp(self):
        super().setUp()
        self.cleaning = OMVisitType.objects.create(name='Panel cleaning', order=1)
        self.inspection = OMVisitType.objects.create(name='Preventive inspection', order=2)
        self._paths = 0
        # A complimentary AMC that started ~7 months ago and runs two years.
        self.amc_start = OS.add_months(self.today, -7).replace(day=1)
        self.amc_end = OS.add_months(self.amc_start, 24) - timedelta(days=1)

    def handover(self, project=None, amc_type='complimentary', start='default', end='default'):
        project = project or self.project_a
        if amc_type == 'none':
            start = end = None
        else:
            start = self.amc_start if start == 'default' else start
            end = self.amc_end if end == 'default' else end
        self._paths += 1
        # CX-B3 (P3): a handover exists only on a Completed site, so the ORM shortcut
        # completes the site as the screens would require (project B is Active).
        Project.objects.filter(pk=project.pk).update(status='Commissioned')
        project.status = 'Commissioned'
        return ResidentialHandover.objects.create(
            project=project, commissioning_date=self.amc_start - timedelta(days=10),
            net_meter_date=self.amc_start - timedelta(days=5),
            net_meter_document_name='n.pdf', net_meter_document_bucket=BUCKET,
            net_meter_document_path=f'handover/{project.pk}/n{self._paths}.pdf',
            customer_rep_name='R', customer_signed_sheet_name='s.png',
            customer_signed_sheet_bucket=BUCKET,
            customer_signed_sheet_path=f'handover/{project.pk}/s{self._paths}.png',
            amc_type=amc_type, amc_start=start, amc_end=end, recorded_by=self.pm_a)

    def withdraw_orm(self, project=None):
        ResidentialHandover.objects.filter(project=project or self.project_a,
                                           withdrawn_at__isnull=True).update(
            withdrawn_at=timezone.now(), withdrawn_by=self.pm_a, withdraw_reason='test')

    def line(self, visit_type=None, interval=3, first_due=None, actor=None, project=None,
             accept=True):
        line, _, _ = OS.save_line(project or self.project_a, (actor or self.sayan).user,
                                  visit_type_pk=(visit_type or self.cleaning).pk,
                                  interval_months=interval, first_due=first_due,
                                  accept_overdue=accept)
        return line

    def slots(self, line, **filters):
        return list(S.objects.filter(line=line, **filters).order_by('current_due', 'pk'))

    def schedule_url(self, name='om_site_schedule', *args, project=None):
        return reverse(name, args=[(project or self.project_a).project_id, *args])


# ---------------------------------------------------------------------------
# T1 — constraints
# ---------------------------------------------------------------------------

class ConstraintTests(PlanFixture):

    def bare_line(self, **over):
        values = dict(project=self.project_a, visit_type=self.cleaning, interval_months=3,
                      first_due=self.today, created_by=self.sayan)
        values.update(over)
        with transaction.atomic():
            return L.objects.create(**values)

    def bare_slot(self, line, **over):
        values = dict(line=line, rule_version=1, sequence=1, original_due=self.today,
                      current_due=self.today)
        values.update(over)
        with transaction.atomic():
            return S.objects.create(**values)

    def test_interval_is_one_to_twenty_four(self):
        for bad in (0, 25):
            with self.subTest(interval=bad), self.assertRaises(IntegrityError):
                self.bare_line(interval_months=bad)
        self.bare_line(interval_months=24)

    def test_one_active_line_per_site_and_type_and_ended_needs_who_and_why(self):
        first = self.bare_line()
        with self.assertRaises(IntegrityError):
            self.bare_line()
        with self.assertRaises(IntegrityError), transaction.atomic():
            L.objects.filter(pk=first.pk).update(ended_at=timezone.now(), ended_by=self.sayan)
        L.objects.filter(pk=first.pk).update(ended_at=timezone.now(), ended_by=self.sayan,
                                             end_note='stop')
        self.bare_line()   # an ended line leaves room for a new one

    def test_slot_cancel_fields(self):
        line = self.bare_line()
        with self.assertRaises(IntegrityError):
            self.bare_slot(line, status='cancelled')                       # no kind / who
        with self.assertRaises(IntegrityError):
            self.bare_slot(line, status='cancelled', cancel_kind='user',
                           cancelled_by=self.sayan, cancelled_at=timezone.now())  # no note
        with self.assertRaises(IntegrityError):
            self.bare_slot(line, cancel_kind='user', cancel_note='x')       # planned with a kind
        with self.assertRaises(IntegrityError):
            self.bare_slot(line, status='done')
        with self.assertRaises(IntegrityError):
            self.bare_slot(line, sequence=0)

    def test_one_live_slot_per_rule_date_cancelled_ones_do_not_block(self):
        line = self.bare_line()
        self.bare_slot(line, status='cancelled', cancel_kind='amc_changed',
                       cancelled_by=self.sayan, cancelled_at=timezone.now())
        self.bare_slot(line)
        with self.assertRaises(IntegrityError):
            self.bare_slot(line)
        self.bare_slot(line, rule_version=2)   # another rule version is another date

    def test_dates_are_required(self):
        line = self.bare_line()
        with self.assertRaises(IntegrityError):
            self.bare_slot(line, current_due=None)

    def test_event_rules(self):
        line = self.bare_line()
        slot = self.bare_slot(line)
        for kind, over in (('line_ended', {}), ('slot_cancelled', {'slot': slot}),
                           ('slot_moved', {'slot': slot, 'reason': 'x'}),
                           ('slot_moved', {'reason': 'x', 'old_date': self.today,
                                           'new_date': self.today}),
                           ('rebuilt', {'slot': slot}), ('nonsense', {})):
            with self.subTest(kind=kind, over=sorted(over)), self.assertRaises(IntegrityError):
                with transaction.atomic():
                    EV.objects.create(line=line, kind=kind, actor=self.sayan, **over)

    def test_checklist_and_type_rules(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            OMChecklistPoint.objects.create(text='')
        with self.assertRaises(IntegrityError), transaction.atomic():
            OMChecklistPoint.objects.create(text='x', retired_at=timezone.now())
        point = OMChecklistPoint.objects.create(text='x')
        with self.assertRaises(IntegrityError), transaction.atomic():
            OMChecklistEvent.objects.create(kind='added', actor=self.sayan)   # no point
        OMChecklistEvent.objects.create(kind='confirmed', actor=self.sayan)
        with self.assertRaises(IntegrityError), transaction.atomic():
            OMChecklistEvent.objects.create(kind='confirmed', actor=self.admin)
        with self.assertRaises(IntegrityError), transaction.atomic():
            OMChecklistEvent.objects.create(kind='confirmed', point=point, actor=self.admin)
        with self.assertRaises(IntegrityError), transaction.atomic():
            OMVisitType.objects.create(name='PANEL CLEANING')
        with self.assertRaises(IntegrityError), transaction.atomic():
            OMVisitTypeEvent.objects.create(visit_type=self.cleaning, kind='renamed',
                                            actor=self.sayan)


# ---------------------------------------------------------------------------
# B6a-P1, P5, P6, Q4 — saving a line
# ---------------------------------------------------------------------------

class SaveLineTests(PlanFixture):

    def test_refused_without_a_record_with_amc_none_and_after_withdrawal(self):
        cases = [('no record', lambda: None),
                 ('amc none', lambda: self.handover(amc_type='none')),
                 ('withdrawn', lambda: (self.handover(), self.withdraw_orm()))]
        for label, make in cases:
            with self.subTest(case=label):
                ResidentialHandover.objects.filter(project=self.project_a).delete()
                make()
                with self.assertRaisesMessage(OS.PlanRefused, OS.NO_AMC):
                    self.line()
        self.assertFalse(L.objects.exists())

    def test_the_page_says_no_amc_and_draws_no_add_form(self):
        self.handover(amc_type='none')
        response = _client_for(self.sayan).get(self.schedule_url())
        self.assertContains(response, 'No AMC — no maintenance schedule')
        self.assertNotContains(response, 'id="schedule-add"')

    def test_a_refused_add_on_a_no_amc_site_shows_why(self):
        response = _client_for(self.sayan).post(
            self.schedule_url('om_schedule_line_add'),
            {'visit_type': self.cleaning.pk, 'interval_months': 3, 'accept_overdue': 'on'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="schedule-add-error"')
        self.assertContains(response, OS.NO_AMC)
        self.assertFalse(L.objects.exists())

    def test_paid_and_complimentary_both_carry_a_plan(self):
        self.handover(amc_type='paid')
        self.assertIsNotNone(self.line())

    def test_default_first_due_is_amc_start_plus_interval(self):
        self.handover()
        line = self.line(interval=3)
        self.assertEqual(line.first_due, OS.add_months(self.amc_start, 3))
        self.assertEqual([s.original_due for s in self.slots(line)],
                         [d for _, d in OS.visit_dates(line.first_due, 3, self.amc_end)])
        slot = self.slots(line)[0]
        self.assertEqual((slot.sequence, slot.rule_version, slot.status), (1, 1, S.PLANNED))
        self.assertEqual(slot.original_due, slot.current_due)
        event = EV.objects.get(line=line)
        self.assertEqual((event.kind, event.new_interval, event.slots_created),
                         (EV.LINE_ADDED, 3, len(self.slots(line))))

    def test_first_due_must_be_inside_the_amc(self):
        self.handover()
        for bad in (self.amc_start - timedelta(days=1), self.amc_end + timedelta(days=1)):
            with self.subTest(first_due=bad), self.assertRaises(OS.PlanRefused):
                self.line(first_due=bad)
        self.line(first_due=self.amc_end)   # on the AMC end: one visit
        self.assertEqual(S.objects.count(), 1)

    def test_amc_shorter_than_the_interval_is_refused_with_its_reason(self):
        self.handover(start=self.today, end=self.today + timedelta(days=60))
        with self.assertRaisesMessage(OS.PlanRefused, 'no visit would fall inside'):
            self.line(interval=3)

    def test_past_dates_need_the_tick(self):
        self.handover()
        with self.assertRaises(OS.OverdueConfirmNeeded) as caught:
            self.line(interval=1, accept=False)
        expected = sum(1 for _, d in OS.visit_dates(OS.add_months(self.amc_start, 1), 1,
                                                     self.amc_end) if d < self.today)
        self.assertEqual(caught.exception.count, expected)
        self.assertFalse(L.objects.exists())
        self.line(interval=1, accept=True)
        self.assertEqual(S.objects.filter(current_due__lt=self.today).count(), expected)

    def test_future_only_needs_no_tick(self):
        self.handover()
        self.line(first_due=self.today + timedelta(days=3), accept=False)

    def test_the_screen_asks_for_the_tick_then_creates(self):
        self.handover()
        client = _client_for(self.sayan)
        data = {'visit_type': self.cleaning.pk, 'interval_months': 3, 'first_due': ''}
        response = client.post(self.schedule_url('om_schedule_line_add'), data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'before today will be created as overdue')
        self.assertContains(response, 'id="schedule-add-overdue"')
        self.assertFalse(L.objects.exists())
        response = client.post(self.schedule_url('om_schedule_line_add'),
                               {**data, 'accept_overdue': 'on'})
        self.assertRedirects(response, self.schedule_url(), fetch_redirect_response=False)
        self.assertEqual(L.objects.count(), 1)

    def test_one_active_line_per_type_and_inactive_types_refused(self):
        self.handover()
        self.line()
        with self.assertRaisesMessage(OS.PlanRefused, 'already has a Panel cleaning'):
            self.line()
        OMVisitType.objects.filter(pk=self.inspection.pk).update(is_active=False)
        with self.assertRaisesMessage(OS.PlanRefused, 'active visit type'):
            self.line(visit_type=self.inspection)

    def test_two_types_on_the_same_day_both_stand(self):
        self.handover()
        day = self.today + timedelta(days=10)
        self.line(self.cleaning, first_due=day)
        self.line(self.inspection, first_due=day, interval=6)
        self.assertEqual(S.objects.filter(current_due=day).count(), 2)


# ---------------------------------------------------------------------------
# B6a-P7 / Q4 / Q10 — rule change and end
# ---------------------------------------------------------------------------

class ChangeAndEndTests(PlanFixture):

    def setUp(self):
        super().setUp()
        self.handover()
        self.cl = self.line(interval=3)

    def test_rule_change_regenerates_from_today_and_keeps_past_due(self):
        past = self.slots(self.cl, current_due__lt=self.today)
        future = self.slots(self.cl, current_due__gte=self.today)
        self.assertTrue(past and future)
        line, created, cancelled = OS.save_line(self.project_a, self.sayan.user,
                                                line_pk=self.cl.pk, interval_months=2,
                                                first_due=self.cl.first_due)
        self.assertEqual(line.rule_version, 2)
        self.assertEqual(cancelled, len(future))
        for slot in past:
            slot.refresh_from_db()
            self.assertEqual(slot.status, S.PLANNED)          # past-due kept
        for slot in future:
            slot.refresh_from_db()
            self.assertEqual((slot.status, slot.cancel_kind),
                             (S.CANCELLED, S.CANCEL_SCHEDULE_CHANGED))
        new = self.slots(self.cl, rule_version=2)
        expected = [d for _, d in OS.visit_dates(self.cl.first_due, 2, self.amc_end)
                    if d >= self.today]
        self.assertEqual([s.original_due for s in new], expected)
        self.assertEqual(created, len(expected))
        self.assertTrue(all(s.current_due >= self.today for s in new))
        event = EV.objects.filter(line=self.cl, kind=EV.LINE_CHANGED).get()
        self.assertEqual((event.old_interval, event.new_interval, event.slots_cancelled),
                         (3, 2, len(future)))

    def test_unchanged_rule_changes_nothing(self):
        before = S.objects.count()
        self.assertEqual(OS.save_line(self.project_a, self.sayan.user, line_pk=self.cl.pk,
                                      interval_months=3, first_due=self.cl.first_due)[1:],
                         (0, 0))
        self.assertEqual(S.objects.count(), before)
        self.assertFalse(EV.objects.filter(kind=EV.LINE_CHANGED).exists())

    def test_end_line_cancels_from_today_and_past_due_stay_overdue(self):
        past = len(self.slots(self.cl, current_due__lt=self.today))
        future = len(self.slots(self.cl, current_due__gte=self.today))
        with self.assertRaises(OS.PlanRefused):
            OS.end_line(self.project_a, self.sayan.user, self.cl.pk, '   ')
        self.assertEqual(OS.end_line(self.project_a, self.sayan.user, self.cl.pk,
                                     'Customer stopped AMC visits'), future)
        self.cl.refresh_from_db()
        self.assertIsNotNone(self.cl.ended_at)
        self.assertEqual(len(self.slots(self.cl, status=S.PLANNED)), past)
        self.assertEqual(len(self.slots(self.cl, cancel_kind=S.CANCEL_SCHEDULE_ENDED)), future)
        with self.assertRaises(OS.PlanRefused):
            OS.save_line(self.project_a, self.sayan.user, line_pk=self.cl.pk,
                         interval_months=1, first_due=self.cl.first_due)
        # A new line of the same type may start again.
        self.line(first_due=self.today + timedelta(days=1))
        # The card still counts the ended line's overdue visits (answer Q10).
        context = OS.schedule_card_context(self.project_a, self.sayan.user,
                                           ResidentialHandover.objects.get(
                                               withdrawn_at__isnull=True))
        self.assertEqual(context['schedule_line']['overdue'], past)
        self.assertEqual(context['schedule_line']['lines'], 1)

    def test_screen_change_and_end(self):
        client = _client_for(self.sayan)
        prefix = f'line{self.cl.pk}'
        response = client.post(self.schedule_url('om_schedule_line_edit', self.cl.pk),
                               {f'{prefix}-interval_months': 2,
                                f'{prefix}-first_due': self.cl.first_due.isoformat()})
        self.assertEqual(response.status_code, 302)
        self.cl.refresh_from_db()
        self.assertEqual(self.cl.interval_months, 2)
        response = client.post(self.schedule_url('om_schedule_line_end', self.cl.pk),
                               {f'end{self.cl.pk}-note': ''})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Say why the schedule is being ended.')
        response = client.post(self.schedule_url('om_schedule_line_end', self.cl.pk),
                               {f'end{self.cl.pk}-note': 'stop'})
        self.assertEqual(response.status_code, 302)


# ---------------------------------------------------------------------------
# B6a-P7 / Q5 / Q7 — out of date with the AMC, and rebuild
# ---------------------------------------------------------------------------

class OutOfDateTests(PlanFixture):

    def setUp(self):
        super().setUp()
        self.record = self.handover()
        self.cl = self.line(interval=3)

    def causes(self):
        response = _client_for(self.sayan).get(self.schedule_url())
        return response, response.context['out_of_date']

    def rebuild(self):
        return OS.rebuild_from_amc(self.project_a, self.sayan.user)

    def test_in_date_plan_has_no_banner_and_rebuild_changes_nothing(self):
        response, causes = self.causes()
        self.assertEqual(causes, [])
        self.assertNotContains(response, 'id="plan-out-of-date"')
        self.assertEqual(self.rebuild(), (0, 0))
        self.assertFalse(EV.objects.filter(kind=EV.REBUILT).exists())

    def test_cause_a_withdrawn_handover(self):
        past = len(self.slots(self.cl, current_due__lt=self.today))
        future = len(self.slots(self.cl, current_due__gte=self.today))
        self.withdraw_orm()
        response, causes = self.causes()
        self.assertContains(response, 'Plan out of date with the AMC — review')
        self.assertIn('no active paid or complimentary AMC', causes[0])
        self.assertEqual(self.rebuild(), (0, future))
        self.assertEqual(len(self.slots(self.cl, cancel_kind=S.CANCEL_AMC_CHANGED)), future)
        self.assertEqual(len(self.slots(self.cl, status=S.PLANNED)), past)   # past untouched
        self.assertEqual(self.causes()[1], [])

    def test_cause_a_amc_set_to_none(self):
        self.withdraw_orm()
        self.handover(amc_type='none')
        self.assertIn('no active paid or complimentary AMC', self.causes()[1][0])

    def test_cause_b_amc_shortened(self):
        self.withdraw_orm()
        new_end = self.today + timedelta(days=100)
        self.handover(end=new_end)
        causes = self.causes()[1]
        self.assertIn('outside the AMC period', causes[0])
        after = len(self.slots(self.cl, current_due__gt=new_end))
        self.assertEqual(self.rebuild(), (0, after))
        self.assertFalse(S.objects.filter(status=S.PLANNED, current_due__gt=new_end).exists())

    def test_cause_c_amc_extended_continues_the_rhythm(self):
        old_last = self.slots(self.cl)[-1].original_due
        self.withdraw_orm()
        new_end = OS.add_months(self.amc_end, 12)
        self.handover(end=new_end)
        causes = self.causes()[1]
        self.assertTrue(any('not planned yet' in c for c in causes))
        created, cancelled = self.rebuild()
        self.assertEqual(cancelled, 0)
        added = [s.original_due for s in self.slots(self.cl) if s.original_due > old_last]
        self.assertEqual(len(added), created)
        self.assertEqual(added, [d for _, d in OS.visit_dates(self.cl.first_due, 3, new_end)
                                 if d > old_last])
        self.assertEqual(self.causes()[1], [])
        event = EV.objects.get(kind=EV.REBUILT)
        self.assertEqual((event.slots_created, event.slots_cancelled), (created, 0))

    def test_rebuild_refills_amc_changed_but_never_a_person_cancel(self):
        future = self.slots(self.cl, current_due__gte=self.today)
        OS.cancel_slot(self.project_a, self.sayan.user, future[-1].pk, 'Customer away')
        self.withdraw_orm()
        self.rebuild()                       # everything from today cancelled amc_changed
        self.handover()                      # the same AMC again
        created, _ = self.rebuild()
        self.assertEqual(created, len(future) - 1)
        live = {(s.rule_version, s.sequence) for s in self.slots(self.cl, status=S.PLANNED)}
        self.assertNotIn((future[-1].rule_version, future[-1].sequence), live)

    def test_rebuild_is_for_managers_only(self):
        self.withdraw_orm()
        with self.assertRaises(OS.PlanRefused):
            OS.rebuild_from_amc(self.project_a, self.pm_a.user)
        self.assertEqual(_client_for(self.pm_a).post(self.schedule_url('om_schedule_rebuild'))
                         .status_code, 403)
        self.assertEqual(_client_for(self.sayan).post(self.schedule_url('om_schedule_rebuild'))
                         .status_code, 302)

    def test_reader_sees_the_banner_without_the_button(self):
        self.withdraw_orm()
        response = _client_for(self.pm_a).get(self.schedule_url())
        self.assertContains(response, 'id="plan-out-of-date"')
        self.assertNotContains(response, 'id="schedule-rebuild-btn"')


# ---------------------------------------------------------------------------
# B6a-P8 — move and cancel one slot
# ---------------------------------------------------------------------------

class MoveCancelTests(PlanFixture):

    def setUp(self):
        super().setUp()
        self.handover()
        self.cl = self.line(interval=3)
        self.future = self.slots(self.cl, current_due__gte=self.today)
        self.target = self.future[0]

    def test_move_keeps_original_and_shifts_nothing_else(self):
        others = {s.pk: s.current_due for s in self.slots(self.cl) if s.pk != self.target.pk}
        new = self.target.current_due + timedelta(days=9)
        OS.move_slot(self.project_a, self.sayan.user, self.target.pk, new, 'Customer travelling')
        self.target.refresh_from_db()
        self.assertEqual(self.target.current_due, new)
        self.assertNotEqual(self.target.original_due, new)
        self.assertEqual({s.pk: s.current_due for s in self.slots(self.cl)
                          if s.pk != self.target.pk}, others)
        event = EV.objects.get(kind=EV.SLOT_MOVED)
        self.assertEqual((event.slot_id, event.new_date, event.actor_id, event.reason),
                         (self.target.pk, new, self.sayan.pk, 'Customer travelling'))

    def test_move_bounds_and_reason(self):
        for when, reason, message in (
                (self.today + timedelta(days=1), '', 'Say why'),
                (self.today - timedelta(days=1), 'x', 'before today'),
                (self.amc_end + timedelta(days=1), 'x', 'past the AMC end'),
                (self.target.current_due, 'x', 'already due')):
            with self.subTest(when=when, reason=reason):
                with self.assertRaisesMessage(OS.PlanRefused, message):
                    OS.move_slot(self.project_a, self.sayan.user, self.target.pk, when, reason)

    def test_move_allowed_without_an_amc_from_today(self):
        self.withdraw_orm()
        far = self.amc_end + timedelta(days=30)
        OS.move_slot(self.project_a, self.sayan.user, self.target.pk, far, 'Q8')
        self.target.refresh_from_db()
        self.assertEqual(self.target.current_due, far)

    def test_cancel_needs_a_reason_and_a_cancelled_slot_stays_put(self):
        with self.assertRaises(OS.PlanRefused):
            OS.cancel_slot(self.project_a, self.sayan.user, self.target.pk, ' ')
        OS.cancel_slot(self.project_a, self.sayan.user, self.target.pk, 'House sold')
        self.target.refresh_from_db()
        self.assertEqual((self.target.status, self.target.cancel_kind, self.target.cancel_note),
                         (S.CANCELLED, S.CANCEL_USER, 'House sold'))
        with self.assertRaises(OS.PlanRefused):
            OS.move_slot(self.project_a, self.sayan.user, self.target.pk,
                         self.today + timedelta(days=2), 'x')
        with self.assertRaises(OS.PlanRefused):
            OS.cancel_slot(self.project_a, self.sayan.user, self.target.pk, 'again')

    def test_screen_move_refusal_keeps_the_typed_reason(self):
        client = _client_for(self.sayan)
        response = client.post(self.schedule_url('om_slot_move', self.target.pk),
                               {'new_date': (self.today - timedelta(days=3)).isoformat(),
                                'reason': 'Rain forecast'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-slot-error')
        self.assertContains(response, 'value="Rain forecast"')
        response = client.post(self.schedule_url('om_slot_move', self.target.pk),
                               {'new_date': (self.today + timedelta(days=3)).isoformat(),
                                'reason': 'Rain forecast'})
        self.assertEqual(response.status_code, 302)
        response = client.get(self.schedule_url())
        self.assertContains(response, f'(originally {self.target.original_due:%d %b %Y})')

    def test_a_slot_of_another_site_is_404(self):
        self.handover(project=self.project_b)
        other = self.line(project=self.project_b, first_due=self.today + timedelta(days=5))
        slot = self.slots(other)[0]
        response = _client_for(self.sayan).post(self.schedule_url('om_slot_cancel', slot.pk),
                                                {'note': 'x'})
        self.assertEqual(response.status_code, 404)


# ---------------------------------------------------------------------------
# B6a-P2 / Q11 — who
# ---------------------------------------------------------------------------

class PermissionTests(PlanFixture):

    def setUp(self):
        super().setUp()
        self.handover()

    def test_managers(self):
        allowed = {self.sayan, self.admin}
        for profile in (self.sayan, self.admin, self.pm_a, self.coord_a, self.se_a, self.ceo,
                        self.finance, self.bd, self.scm, self.sysadmin, self.design_a,
                        self.pm_b):
            with self.subTest(role=profile.role, user=profile.user.username):
                self.assertEqual(P.user_can_manage_om_schedules(profile.user), profile in allowed)
                self.assertEqual(P.user_can_manage_om_checklist(profile.user), profile in allowed)

    def test_readers(self):
        allowed = {self.sayan, self.admin, self.ceo, self.pm_a, self.coord_a}
        for profile in (self.sayan, self.admin, self.pm_a, self.coord_a, self.se_a, self.ceo,
                        self.finance, self.bd, self.scm, self.sysadmin, self.design_a,
                        self.pm_b):
            with self.subTest(role=profile.role, user=profile.user.username):
                self.assertEqual(P.user_can_view_om_schedule(profile.user, self.project_a),
                                 profile in allowed)

    def test_reader_rule_equals_the_ticket_list_rule(self):
        for profile in (self.sayan, self.admin, self.pm_a, self.coord_a, self.se_a, self.ceo,
                        self.finance, self.bd, self.scm, self.sysadmin, self.design_a,
                        self.pm_b):
            with self.subTest(user=profile.user.username):
                self.assertEqual(P.user_can_view_om_schedule(profile.user, self.project_a),
                                 P.user_can_view_om_site_tickets(profile.user, self.project_a))

    def test_is_om_flag_off_a_holder_role_grants_nothing(self):
        self.sayan.role = 'Finance'
        self.sayan.save()
        self.assertFalse(P.user_can_manage_om_schedules(self.sayan.user))

    def test_screens(self):
        url = self.schedule_url()
        expected = {self.sayan: 200, self.admin: 200, self.ceo: 200, self.pm_a: 200,
                    self.coord_a: 200, self.pm_b: 404}
        for profile, status in expected.items():
            with self.subTest(user=profile.user.username):
                self.assertEqual(_client_for(profile).get(url).status_code, status)
        for profile in (self.finance, self.se_a, self.bd, self.scm, self.design_a):
            with self.subTest(user=profile.user.username):
                status = _client_for(profile).get(url).status_code
                self.assertIn(status, (403, 404))
                self.assertEqual(status, 403 if P.user_can_view_project(profile.user,
                                                                         self.project_a) else 404)
        # Forms for managers only.
        self.assertContains(_client_for(self.sayan).get(url), 'id="schedule-add"')
        self.assertNotContains(_client_for(self.pm_a).get(url), 'id="schedule-add"')
        for name in ('om_planned_visits', 'om_visit_types', 'om_checklist'):
            for profile, status in ((self.sayan, 200), (self.admin, 200), (self.ceo, 403),
                                    (self.pm_a, 403), (self.se_a, 403), (self.finance, 403)):
                with self.subTest(page=name, user=profile.user.username):
                    self.assertEqual(_client_for(profile).get(reverse(name)).status_code, status)

    def test_actions_refuse_readers_and_writers_ask_again(self):
        data = {'visit_type': self.cleaning.pk, 'interval_months': 3, 'accept_overdue': 'on'}
        for profile, status in ((self.pm_a, 403), (self.ceo, 403), (self.coord_a, 403),
                                (self.pm_b, 404)):
            with self.subTest(user=profile.user.username):
                self.assertEqual(_client_for(profile).post(
                    self.schedule_url('om_schedule_line_add'), data).status_code, status)
        self.assertFalse(L.objects.exists())
        with self.assertRaisesMessage(OS.PlanRefused, OS.NOT_ALLOWED):
            self.line(actor=self.pm_a)

    def test_soft_deleted_site_is_404_and_leaves_the_queue_slots_untouched(self):
        line = self.line()
        count = S.objects.filter(line=line).count()
        Project.objects.filter(pk=self.project_a.pk).update(is_deleted=True)
        self.assertEqual(_client_for(self.sayan).get(self.schedule_url()).status_code, 404)
        response = _client_for(self.sayan).get(reverse('om_planned_visits') + '?tab=upcoming')
        self.assertEqual(response.context['rows'], [])
        self.assertEqual(S.objects.filter(line=line).count(), count)

    def test_no_site_visibility_moves(self):
        """The plan helpers are not asked by _project_visibility: a site's viewers are the
        same with a plan as without (RR-4)."""
        people = (self.finance, self.pm_a, self.coord_a, self.se_a, self.design_a, self.pm_b,
                  self.scm, self.bd, self.ceo, self.admin, self.sysadmin, self.sayan)
        before = {p.pk: (P.user_can_view_project(p.user, self.project_a),
                         P.user_can_view_project(p.user, self.project_b)) for p in people}
        self.line()
        after = {p.pk: (P.user_can_view_project(p.user, self.project_a),
                        P.user_can_view_project(p.user, self.project_b)) for p in people}
        self.assertEqual(before, after)


# ---------------------------------------------------------------------------
# B6a-P4 / Q6 — checklist
# ---------------------------------------------------------------------------

class ChecklistTests(PlanFixture):

    def setUp(self):
        super().setUp()
        self.p1 = OMChecklistPoint.objects.create(text='Modules clean', order=1)
        self.p2 = OMChecklistPoint.objects.create(text='Inverter OK', order=2)

    def test_draft_edit_then_confirm_then_retire_and_add_only(self):
        self.assertTrue(OS.edit_point(self.sayan.user, self.p1.pk, 'Module surfaces clean'))
        self.assertFalse(OS.edit_point(self.sayan.user, self.p1.pk, 'Module surfaces clean'))
        edited = OMChecklistEvent.objects.get(kind='edited')
        self.assertEqual(edited.old_text, 'Modules clean')
        page = _client_for(self.sayan).get(reverse('om_checklist'))
        self.assertContains(page, 'id="checklist-draft"')
        OS.confirm_checklist(self.admin.user)
        with self.assertRaisesMessage(OS.PlanRefused, 'already confirmed'):
            OS.confirm_checklist(self.sayan.user)
        with self.assertRaisesMessage(OS.PlanRefused, 'retire this point'):
            OS.edit_point(self.sayan.user, self.p1.pk, 'Changed')
        self.p1.refresh_from_db()
        self.assertEqual(self.p1.text, 'Module surfaces clean')
        OS.retire_point(self.sayan.user, self.p1.pk, 'reworded')
        new = OS.add_point(self.sayan.user, 'Module surfaces clean and dry', 'look closely')
        self.assertEqual(new.order, 3)
        self.p1.refresh_from_db()
        self.assertIsNotNone(self.p1.retired_at)
        self.assertEqual(list(OMChecklistEvent.objects.order_by('pk').values_list('kind', flat=True)),
                         ['edited', 'confirmed', 'retired', 'added'])
        page = _client_for(self.sayan).get(reverse('om_checklist'))
        self.assertContains(page, 'id="checklist-confirmed"')
        self.assertNotContains(page, 'Save wording')

    def test_order_stays_editable_after_confirmation(self):
        OS.confirm_checklist(self.sayan.user)
        self.assertTrue(OS.move_point(self.sayan.user, self.p2.pk, 'up'))
        self.assertFalse(OS.move_point(self.sayan.user, self.p2.pk, 'up'))   # already first
        self.assertEqual(list(OMChecklistPoint.objects.order_by('order', 'pk')
                              .values_list('pk', flat=True)), [self.p2.pk, self.p1.pk])

    def test_screens_and_refusals(self):
        client = _client_for(self.sayan)
        response = client.post(reverse('om_checklist'), {'text': '  ', 'help_text': ''})
        self.assertContains(response, 'Write the checklist point.')
        response = client.post(reverse('om_checklist_edit', args=[self.p1.pk]),
                               {f'p{self.p1.pk}-text': 'Clean modules',
                                f'p{self.p1.pk}-help_text': ''})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(client.post(reverse('om_checklist_confirm')).status_code, 302)
        self.assertTrue(OMChecklistEvent.objects.filter(kind='confirmed',
                                                        actor=self.sayan).exists())
        self.assertEqual(_client_for(self.pm_a).post(reverse('om_checklist_confirm'))
                         .status_code, 403)
        with self.assertRaises(OS.PlanRefused):
            OS.add_point(self.pm_a.user, 'x')

    def test_confirm_needs_a_point(self):
        OMChecklistPoint.objects.update(retired_at=timezone.now(), retired_by=self.sayan)
        with self.assertRaisesMessage(OS.PlanRefused, 'at least one point'):
            OS.confirm_checklist(self.sayan.user)


# ---------------------------------------------------------------------------
# B6a-P3 — visit types
# ---------------------------------------------------------------------------

class VisitTypeTests(PlanFixture):

    def test_add_rename_and_duplicates(self):
        washing = OS.add_visit_type(self.sayan.user, '  Inverter   service ')
        self.assertEqual((washing.name, washing.order), ('Inverter service', 3))
        with self.assertRaisesMessage(OS.PlanRefused, 'already a visit type'):
            OS.add_visit_type(self.admin.user, 'panel CLEANING')
        with self.assertRaisesMessage(OS.PlanRefused, 'already a visit type'):
            OS.rename_visit_type(self.sayan.user, washing.pk, 'Preventive Inspection')
        self.assertTrue(OS.rename_visit_type(self.sayan.user, self.cleaning.pk, 'Module cleaning'))
        self.assertEqual(OMVisitTypeEvent.objects.get(kind='renamed').old_name, 'Panel cleaning')
        with self.assertRaises(OS.PlanRefused):
            OS.add_visit_type(self.ceo.user, 'x')

    def test_switch_off_refused_with_future_slots(self):
        self.handover()
        line = self.line(interval=3)
        with self.assertRaisesMessage(OS.PlanRefused, 'due from today'):
            OS.set_visit_type_active(self.sayan.user, self.cleaning.pk, False)
        OS.end_line(self.project_a, self.sayan.user, line.pk, 'done')
        # Past-due Planned slots of the ended line do not block switching off.
        self.assertTrue(OS.set_visit_type_active(self.sayan.user, self.cleaning.pk, False))
        self.assertFalse(OS.set_visit_type_active(self.sayan.user, self.cleaning.pk, False))
        with self.assertRaisesMessage(OS.PlanRefused, 'active visit type'):
            self.line()
        page = _client_for(self.sayan).get(self.schedule_url())
        self.assertNotIn(self.cleaning, list(page.context['add_form'].fields['visit_type'].queryset))
        self.assertTrue(OS.set_visit_type_active(self.sayan.user, self.cleaning.pk, True))
        self.assertEqual(list(OMVisitTypeEvent.objects.values_list('kind', flat=True)
                              .order_by('pk')), ['deactivated', 'reactivated'])

    def test_rule_change_refused_on_a_switched_off_type(self):
        self.handover()
        line = self.line(first_due=self.amc_end)   # one visit, on the AMC end
        S.objects.filter(line=line).update(status=S.CANCELLED, cancel_kind=S.CANCEL_USER,
                                           cancel_note='x', cancelled_by=self.sayan,
                                           cancelled_at=timezone.now())
        OS.set_visit_type_active(self.sayan.user, self.cleaning.pk, False)
        with self.assertRaisesMessage(OS.PlanRefused, 'switched off'):
            OS.save_line(self.project_a, self.sayan.user, line_pk=line.pk, interval_months=1,
                         first_due=self.amc_start)

    def test_screen(self):
        client = _client_for(self.admin)
        self.assertEqual(client.post(reverse('om_visit_types'), {'name': 'Earthing test'})
                         .status_code, 302)
        response = client.get(reverse('om_visit_types'))
        self.assertContains(response, 'Earthing test')
        self.assertEqual(_client_for(self.pm_a).post(
            reverse('om_visit_type_active', args=[self.cleaning.pk]), {'active': '0'})
            .status_code, 403)


# ---------------------------------------------------------------------------
# B6a-P9 — overdue in IST, and the Planned visits page
# ---------------------------------------------------------------------------

class OverdueAndQueueTests(PlanFixture):

    def test_overdue_turns_at_ist_midnight(self):
        day = date(2026, 12, 6)
        self.handover(start=date(2026, 1, 1), end=date(2027, 12, 31))
        line = L.objects.create(project=self.project_a, visit_type=self.cleaning,
                                interval_months=12, first_due=day, created_by=self.sayan)
        S.objects.create(line=line, rule_version=1, sequence=1, original_due=day,
                         current_due=day)
        active = ResidentialHandover.objects.get(withdrawn_at__isnull=True)
        before = datetime(2026, 12, 6, 18, 29, tzinfo=dt_timezone.utc)   # 23:59 IST 6 Dec
        after = datetime(2026, 12, 6, 18, 31, tzinfo=dt_timezone.utc)    # 00:01 IST 7 Dec
        with mock.patch('django.utils.timezone.now', return_value=before):
            line_ctx = OS.schedule_card_context(self.project_a, self.sayan.user, active)
            self.assertEqual(line_ctx['schedule_line']['overdue'], 0)
            self.assertEqual(line_ctx['schedule_line']['next_due'], day)
            page = _client_for(self.sayan).get(reverse('om_planned_visits'))
            self.assertEqual(page.context['tabs'][0][2], 0)
        with mock.patch('django.utils.timezone.now', return_value=after):
            line_ctx = OS.schedule_card_context(self.project_a, self.sayan.user, active)
            self.assertEqual(line_ctx['schedule_line']['overdue'], 1)
            page = _client_for(self.sayan).get(reverse('om_planned_visits'))
            self.assertEqual(page.context['tabs'][0][2], 1)
            self.assertContains(page, 'Overdue by 1 day<')

    def test_tabs(self):
        self.handover()
        self.line(interval=1)
        page = _client_for(self.sayan).get(reverse('om_planned_visits') + '?tab=upcoming')
        counts = {key: n for key, _, n in page.context['tabs']}
        planned = S.objects.filter(status=S.PLANNED)
        self.assertEqual(counts['overdue'], planned.filter(current_due__lt=self.today).count())
        self.assertEqual(counts['upcoming'], planned.filter(current_due__gte=self.today).count())
        this_end, next_start, next_end = OS._month_bounds(self.today)
        self.assertEqual(counts['this_month'], planned.filter(
            current_due__gte=self.today, current_due__lte=this_end).count())
        self.assertEqual(counts['next_month'], planned.filter(
            current_due__gte=next_start, current_due__lte=next_end).count())
        self.assertEqual(len(page.context['rows']), counts['upcoming'])
        self.assertContains(page, self.project_a.project_id)


# ---------------------------------------------------------------------------
# Answer Q1 / T4 — the card line and query counts
# ---------------------------------------------------------------------------

class CardAndQueryTests(PlanFixture):

    def card(self, profile):
        return _client_for(profile).get(reverse('project_overview',
                                                args=[self.project_a.project_id]))

    def test_no_amc_line_for_every_viewer(self):
        self.handover(amc_type='none')
        for profile in (self.pm_a, self.sayan, self.finance):
            with self.subTest(user=profile.user.username):
                response = self.card(profile)
                if response.status_code == 200:
                    self.assertContains(response, 'No AMC — no maintenance schedule')
                    self.assertNotContains(response, 'id="handover-card-schedule-link"')

    def test_amc_line_for_readers_only(self):
        self.handover()
        self.line(interval=3)
        overdue = S.objects.filter(current_due__lt=self.today).count()
        for profile in (self.pm_a, self.coord_a, self.sayan, self.admin, self.ceo):
            with self.subTest(user=profile.user.username):
                response = self.card(profile)
                self.assertContains(response, 'id="handover-card-schedule-link"')
                self.assertContains(response, f'{overdue} overdue')
                self.assertContains(response, 'Maintenance: 1 line')
        for profile in (self.finance, self.se_a, self.bd):
            response = self.card(profile)
            if response.status_code == 200:
                with self.subTest(user=profile.user.username):
                    self.assertNotContains(response, 'id="handover-card-schedule"')

    def _count(self, client, url):
        client.get(url)
        with CaptureQueriesContext(connection) as ctx:
            client.get(url)
        return len(ctx)

    def test_card_costs_one_query_for_a_reader_and_none_for_others(self):
        self.handover()
        self.line(interval=3)
        url = reverse('project_overview', args=[self.project_a.project_id])
        for profile, cost in ((self.coord_a, 1), (self.pm_a, 1), (self.finance, 0)):
            client = _client_for(profile)
            if client.get(url).status_code != 200:
                continue
            with self.subTest(user=profile.user.username):
                with_line = self._count(client, url)
                with mock.patch('projects.om_residential.schedule_card_context',
                                return_value={'schedule_no_amc': False, 'schedule_line': None}):
                    without = self._count(client, url)
                self.assertEqual(with_line - without, cost)

    def test_card_without_an_amc_costs_nothing(self):
        self.handover(amc_type='none')
        url = reverse('project_overview', args=[self.project_a.project_id])
        client = _client_for(self.pm_a)
        with_line = self._count(client, url)
        with mock.patch('projects.om_residential.schedule_card_context',
                        return_value={'schedule_no_amc': True, 'schedule_line': None}):
            without = self._count(client, url)
        self.assertEqual(with_line, without)

    def test_pages_are_flat_in_the_number_of_slots(self):
        # A third type keeps the add form drawn on the site page throughout.
        OMVisitType.objects.create(name='Earthing check', order=3)
        self.handover()
        self.line(self.cleaning, interval=6)
        client = _client_for(self.sayan)
        urls = [reverse('om_planned_visits') + '?tab=upcoming',
                reverse('om_planned_visits') + '?tab=overdue',
                self.schedule_url(),
                reverse('project_overview', args=[self.project_a.project_id])]
        before = [self._count(client, url) for url in urls]
        self.line(self.inspection, interval=1)   # many more slots
        self.handover(project=self.project_b)
        self.line(project=self.project_b, interval=1)
        after = [self._count(client, url) for url in urls]
        self.assertEqual(before, after)
