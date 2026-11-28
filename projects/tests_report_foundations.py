"""
RPT-B1 — the Reports foundations: periods, the bounded activity builder, active users
and sites with bulk actions collapsed, the site label, and the two report gates.

WHAT THIS PINS (each test fails if its rule is wrong)
    Periods        IST day edges; the week starts Monday; previous period = the same length
                   before (week Mon..Wed, month clamped); range 92 days ok, 93 refused;
                   From > To, a future day, a missing day refused in plain words;
                   an unknown period is today
    Parity         human_activity_between() selects exactly what site_breakdown()'s old
                   inline filter selected, at every edge
    Users          a login is not an action; attendance is (its site is not made active);
                   scheduler and *_opened rows are not; a ledger row twinned with a log row
                   counts once; deactivated users are out; site-less actions are counted
    Bulk           >=10 sites within 2 s each = one action, its sites not active; fast single
                   submissions (the 27 Nov pattern) are not bulk; batches are counted apart
                   and on the day they started; two codes over the same sites in the same
                   second are one bulk action
    Sites          Draft vs in execution; test and deleted out everywhere; Cancelled
                   credits the user but is never an active site; site_code else project_id
    Open tasks     open, human-owned, applicable tasks of people with no action
    Gates          CEO / Admin / System Admin only, active user and profile
    Query budget   the same count for 1 day and 92, for 3 sites and 30

Run with:
    python manage.py test projects.tests_report_foundations --settings=solarpms.test_settings
"""
from datetime import date, datetime, time, timedelta

from django.contrib.auth.models import AnonymousUser, User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from .models import (ActivityLog, ContractorAttendance, Project, ProjectPhase,
                     StatusTransition, Task, UserProfile)
from .permissions import (PAYMENT_REPORT_ROLES, REPORTS_ROLES, user_can_view_payment_reports,
                          user_can_view_reports)
from .report_activity import (STAGE_CANCELLED, STAGE_DESIGN, STAGE_EXECUTION, activity_report,
                              active_sites,
                              active_users, bulk_actions, open_tasks_no_activity,
                              signed_in_no_action, site_label, site_label_expr)
from .report_periods import (ERROR_FROM_AFTER_TO, ERROR_FUTURE, ERROR_PICK_DATE,
                             ERROR_TOO_LONG, MAX_RANGE_DAYS, PERIOD_DATE, PERIOD_RANGE,
                             PERIOD_TODAY, build_period, parse_period)
from .site_dashboard import human_activity_between, human_activity_q
from .tests_site_breakdown import NOW, BreakdownFixture, _ist as _breakdown_ist
from .tests_two_step_completion import _profile

SAT = date(2026, 11, 28)     # a Saturday; 23 Nov 2026 is the Monday of its week
DAY = date(2026, 11, 25)     # the fixture's report day (a Wednesday)


def ist(d, hour, minute=0, second=0, micro=0):
    """`hour:minute` IST on date `d`, as an aware datetime."""
    return timezone.make_aware(datetime.combine(d, time(hour, minute, second, micro)))


def day_period(d):
    return build_period(PERIOD_DATE, d, d, SAT)


# ---------------------------------------------------------------------------
# 1. Periods
# ---------------------------------------------------------------------------

class PeriodTests(TestCase):

    def _parse(self, **params):
        return parse_period(params, today=SAT)

    def test_today_is_the_default_with_its_ist_midnights(self):
        p, error = self._parse()
        self.assertIsNone(error)
        self.assertEqual((p.key, p.start_date, p.end_date, p.days), (PERIOD_TODAY, SAT, SAT, 1))
        self.assertEqual(p.start_dt, ist(SAT, 0))
        self.assertEqual(p.end_dt, ist(SAT + timedelta(days=1), 0))
        self.assertEqual(p.label, 'Today, 28 Nov 2026')
        self.assertEqual((p.previous.start_date, p.previous.end_date),
                         (date(2026, 11, 27), date(2026, 11, 27)))

    def test_an_unknown_period_is_today_without_an_error(self):
        p, error = self._parse(period='fortnight')
        self.assertIsNone(error)
        self.assertEqual(p.key, PERIOD_TODAY)

    def test_rows_at_2359_and_0001_ist_land_on_their_own_day(self):
        p = day_period(DAY)
        self.assertTrue(p.start_dt <= ist(DAY, 23, 59, 59, 999999) < p.end_dt)
        self.assertFalse(p.start_dt <= ist(DAY + timedelta(days=1), 0, 1) < p.end_dt)
        self.assertFalse(p.start_dt <= ist(DAY - timedelta(days=1), 23, 59) < p.end_dt)
        self.assertTrue(p.start_dt <= ist(DAY, 0, 1) < p.end_dt)

    def test_yesterday_compares_with_the_day_before(self):
        p, _ = self._parse(period='yesterday')
        self.assertEqual((p.start_date, p.previous.start_date),
                         (date(2026, 11, 27), date(2026, 11, 26)))
        self.assertEqual(p.label, 'Yesterday, 27 Nov 2026')

    def test_this_week_starts_monday(self):
        p, _ = self._parse(period='week')
        self.assertEqual((p.start_date, p.end_date, p.days), (date(2026, 11, 23), SAT, 6))
        self.assertEqual(p.label, 'This week, 23 Nov – 28 Nov 2026')

    def test_on_a_monday_this_week_is_one_day(self):
        p, _ = parse_period({'period': 'week'}, today=date(2026, 11, 23))
        self.assertEqual((p.start_date, p.end_date, p.days),
                         (date(2026, 11, 23), date(2026, 11, 23), 1))
        self.assertEqual((p.previous.start_date, p.previous.end_date),
                         (date(2026, 11, 16), date(2026, 11, 16)))

    def test_this_week_on_a_wednesday_compares_with_the_previous_mon_to_wed(self):
        p, _ = parse_period({'period': 'week'}, today=DAY)
        self.assertEqual((p.start_date, p.end_date), (date(2026, 11, 23), DAY))
        self.assertEqual((p.previous.start_date, p.previous.end_date),
                         (date(2026, 11, 16), date(2026, 11, 18)))

    def test_this_month_compares_with_the_same_days_last_month(self):
        p, _ = self._parse(period='month')
        self.assertEqual((p.start_date, p.end_date), (date(2026, 11, 1), SAT))
        self.assertEqual((p.previous.start_date, p.previous.end_date),
                         (date(2026, 10, 1), date(2026, 10, 28)))
        self.assertEqual(p.label, 'This month, 1 Nov – 28 Nov 2026')

    def test_the_month_comparison_clamps_to_the_shorter_month(self):
        p, _ = parse_period({'period': 'month'}, today=date(2027, 3, 31))
        self.assertEqual((p.previous.start_date, p.previous.end_date),
                         (date(2027, 2, 1), date(2027, 2, 28)))
        leap, _ = parse_period({'period': 'month'}, today=date(2028, 3, 31))
        self.assertEqual(leap.previous.end_date, date(2028, 2, 29))

    def test_a_chosen_date(self):
        p, error = self._parse(period='date', date='2026-11-25')
        self.assertIsNone(error)
        self.assertEqual((p.start_date, p.label, p.previous.label),
                         (DAY, '25 Nov 2026', 'vs 24 Nov 2026'))

    def test_a_missing_or_unreadable_date_asks_for_one(self):
        for value in ('', 'next week', '2026-13-45'):
            with self.subTest(value=value):
                p, error = self._parse(period='date', date=value)
                self.assertEqual((error, p.key), (ERROR_PICK_DATE, PERIOD_TODAY))
        _, error = self._parse(period='range', **{'from': '2026-11-01'})
        self.assertEqual(error, ERROR_PICK_DATE)

    def test_a_future_date_is_refused(self):
        _, error = self._parse(period='date', date='2026-11-29')
        self.assertEqual(error, ERROR_FUTURE)
        _, error = self._parse(period='range', **{'from': '2026-11-20', 'to': '2026-11-29'})
        self.assertEqual(error, ERROR_FUTURE)

    def test_from_after_to_is_refused(self):
        p, error = self._parse(period='range', **{'from': '2026-11-25', 'to': '2026-11-16'})
        self.assertEqual((error, p.key), (ERROR_FROM_AFTER_TO, PERIOD_TODAY))

    def test_a_range_of_92_days_is_accepted_and_93_refused(self):
        start = SAT - timedelta(days=MAX_RANGE_DAYS - 1)
        p, error = self._parse(period='range', **{'from': start.isoformat(), 'to': SAT.isoformat()})
        self.assertIsNone(error)
        self.assertEqual((p.key, p.days), (PERIOD_RANGE, 92))
        _, error = self._parse(period='range', **{'from': (start - timedelta(days=1)).isoformat(),
                                                  'to': SAT.isoformat()})
        self.assertEqual(error, ERROR_TOO_LONG)
        self.assertEqual(ERROR_TOO_LONG, 'Date range can be at most 92 days')

    def test_a_range_compares_with_the_same_number_of_days_before(self):
        p, _ = self._parse(period='range', **{'from': '2026-11-16', 'to': '2026-11-25'})
        self.assertEqual(p.label, '16 Nov – 25 Nov 2026 (10 days)')
        self.assertEqual((p.previous.start_date, p.previous.end_date),
                         (date(2026, 11, 6), date(2026, 11, 15)))
        self.assertEqual(p.previous.label, 'vs previous 10 days, 6 Nov – 15 Nov 2026')

    def test_a_range_ending_today_says_so(self):
        # Edge case 6: today's partial day is included, and the label says "to today".
        p, _ = self._parse(period='range', **{'from': '2026-11-16', 'to': SAT.isoformat()})
        self.assertEqual(p.label, '16 Nov – 28 Nov 2026 (13 days, to today)')
        self.assertEqual(p.end_dt, ist(SAT + timedelta(days=1), 0))


# ---------------------------------------------------------------------------
# 2. Builder parity with site_breakdown()'s old inline filter
# ---------------------------------------------------------------------------

class BuilderParityTests(BreakdownFixture):

    def test_the_builder_selects_what_the_old_inline_filter_selected(self):
        site = self._resco()
        day_start = _breakdown_ist(9, 0, 0)
        rows = [
            self._log(site, 'task_status_changed', day_start),                       # midnight
            self._log(site, '', _breakdown_ist(8, 23, 59, 59)),                      # yesterday
            self._log(site, '', NOW),                                                # == now
            self._log(site, '', NOW + timedelta(microseconds=1)),                    # after now
            self._log(site, 'due_dates_scheduled', NOW - timedelta(hours=1), actor=self.pm),
            self._log(site, 'project_overview_opened', NOW - timedelta(hours=1)),
            self._log(site, 'payment_request_raised', NOW - timedelta(hours=2)),     # money
            self._log(site, '', NOW - timedelta(hours=3)),                           # blank code
        ]
        # The filter site_breakdown() held before RPT-B1, written out by hand.
        old = set(ActivityLog.objects.filter(project_id=site.pk, timestamp__gte=day_start,
                                             timestamp__lte=NOW)
                  .filter(human_activity_q()).values_list('pk', flat=True))
        new = set(ActivityLog.objects.filter(project_id=site.pk)
                  .filter(human_activity_between(day_start, NOW, end_inclusive=True))
                  .values_list('pk', flat=True))
        self.assertEqual(new, old)
        self.assertEqual(new, {rows[0].pk, rows[2].pk, rows[6].pk, rows[7].pk})

    def test_the_exclusive_form_leaves_out_a_row_at_the_end(self):
        site = self._resco()
        at_end = self._log(site, '', NOW)
        inside = self._log(site, '', NOW - timedelta(seconds=1))
        got = set(ActivityLog.objects.filter(project_id=site.pk)
                  .filter(human_activity_between(NOW - timedelta(hours=1), NOW))
                  .values_list('pk', flat=True))
        self.assertEqual(got, {inside.pk})
        self.assertNotIn(at_end.pk, got)

    def test_site_breakdown_active_today_reads_through_the_builder(self):
        site = self._resco()
        self._log(site, '', NOW)
        self.assertEqual(self._b(site).active_today_ids, (site.pk,))


# ---------------------------------------------------------------------------
# Fixture for the activity tests
# ---------------------------------------------------------------------------

class ActivityFixture(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.pm = _profile('rpt_pm', 'PM')
        cls.designer = _profile('rpt_designer', 'Design')
        cls.se = _profile('rpt_se', 'Site Engineer')
        cls.ceo = _profile('rpt_ceo', 'CEO')

    _seq = 0

    def _site(self, status='Active', project_type='OPEX', code='auto', **fields):
        ActivityFixture._seq += 1
        n = ActivityFixture._seq
        if code == 'auto':
            code = f'S{n:04d}'
        return Project.objects.create(
            project_id=f'RPT-{n:04d}', site_code=code, customer_name=f'Customer {n}',
            customer_phone='9876543210', site_address='1 Report Road', city='Bhopal',
            project_type=project_type, status=status,
            activated_at=None if status == 'Draft' else timezone.now(),
            assigned_pm=self.pm, **fields)

    def _log(self, site, actor, when, code='task_status_changed'):
        row = ActivityLog.objects.create(project=site, actor=actor, action=f'did {code}',
                                         action_code=code)
        ActivityLog.objects.filter(pk=row.pk).update(timestamp=when)
        return row

    def _st(self, site, actor, when, subject='task', to_status='Done'):
        return StatusTransition.objects.create(
            subject_type=subject, subject_id=1, project=site, from_status='In Progress',
            to_status=to_status, actor=actor, actor_role_code='PM', occurred_at=when)

    def _attend(self, site, recorder, day, recorded_at, trade='CIVIL', voided=False):
        row = ContractorAttendance.objects.create(
            project=site, date=day, trade=trade, headcount=5, time_in='09:00',
            recorded_by=recorder, unlisted_contractor_name='Crew')
        update = {'recorded_at': recorded_at}
        if voided:
            update.update(is_voided=True, void_note='wrong', voided_by=recorder,
                          voided_at=recorded_at)
        ContractorAttendance.objects.filter(pk=row.pk).update(**update)
        return row

    def _task(self, site, person, **fields):
        phase, _ = ProjectPhase.objects.get_or_create(project=site, phase_order=1,
                                                      defaults={'phase_name': 'Installation'})
        fields.setdefault('task_name', 'Work')
        fields.setdefault('task_order', Task.objects.filter(phase=phase).count() + 1)
        return Task.objects.create(phase=phase, assigned_to=person, **fields)

    def _batch(self, actor, start, n_sites, code='design_allocated', gap_s=0.5, sites=None):
        sites = sites or [self._site(status='Draft') for _ in range(n_sites)]
        for i, site in enumerate(sites):
            self._log(site, actor, start + timedelta(seconds=gap_s * i), code=code)
        return sites

    def _report(self, d=DAY):
        return activity_report(day_period(d)).current

    @staticmethod
    def _user(report, profile):
        return next((r for r in report.active_users.rows if r.profile_id == profile.pk), None)

    @staticmethod
    def _site_ids(report):
        return {r.site.id for r in report.active_sites.rows}


# ---------------------------------------------------------------------------
# 3. Active users
# ---------------------------------------------------------------------------

class ActiveUserTests(ActivityFixture):

    def test_a_login_alone_is_not_activity_but_is_signed_in_no_action(self):
        login = ActivityLog.objects.create(project=None, actor=self.pm, action='User logged in',
                                           action_code='user_login')
        ActivityLog.objects.filter(pk=login.pk).update(timestamp=ist(DAY, 9))
        report = self._report()
        self.assertIsNone(self._user(report, self.pm))
        self.assertEqual([r.profile_id for r in report.signed_in_no_action], [self.pm.pk])
        self.assertEqual(report.signed_in_no_action[0].last_signed_in_at, ist(DAY, 9))

    def test_a_signed_in_user_who_also_acted_is_not_signed_in_no_action(self):
        site = self._site()
        login = ActivityLog.objects.create(project=None, actor=self.pm, action='in',
                                           action_code='user_login')
        ActivityLog.objects.filter(pk=login.pk).update(timestamp=ist(DAY, 9))
        self._log(site, self.pm, ist(DAY, 10))
        report = self._report()
        self.assertEqual(report.signed_in_no_action, ())
        self.assertEqual(self._user(report, self.pm).actions, 1)

    def test_attendance_alone_makes_the_user_active_but_not_the_site(self):
        site = self._site()
        self._attend(site, self.se, DAY, ist(DAY, 10))
        report = self._report()
        row = self._user(report, self.se)
        self.assertEqual((row.actions, row.site_ids), (1, (site.pk,)))
        self.assertEqual(self._site_ids(report), set())
        self.assertEqual(report.active_sites.total, 0)

    def test_voided_attendance_is_not_an_action(self):
        self._attend(self._site(), self.se, DAY, ist(DAY, 10), voided=True)
        self.assertIsNone(self._user(self._report(), self.se))

    def test_a_late_attendance_entry_counts_on_its_date(self):
        # Edge case 4: typed on the 28th for the 25th.
        site = self._site()
        self._attend(site, self.se, DAY, ist(SAT, 11))
        self.assertEqual(self._user(self._report(DAY), self.se).actions, 1)
        self.assertEqual(self._user(self._report(DAY), self.se).last_action_at, ist(SAT, 11))
        self.assertIsNone(self._user(self._report(SAT), self.se))

    def test_scheduler_and_opened_rows_are_not_activity(self):
        site = self._site()
        self._log(site, self.pm, ist(DAY, 9), code='due_dates_scheduled')
        self._log(site, self.pm, ist(DAY, 9), code='project_overview_opened')
        self._log(site, self.pm, ist(DAY, 9), code='user_logout')
        report = self._report()
        self.assertIsNone(self._user(report, self.pm))
        self.assertEqual(report.active_sites.total, 0)

    def test_a_ledger_row_twinned_with_a_log_row_counts_once(self):
        site = self._site()
        self._log(site, self.pm, ist(DAY, 10))
        self._st(site, self.pm, ist(DAY, 10) + timedelta(seconds=3))
        self.assertEqual(self._user(self._report(), self.pm).actions, 1)

    def test_an_unpaired_ledger_row_adds_an_action_but_not_an_active_site(self):
        site = self._site()
        self._log(site, self.pm, ist(DAY, 10))
        self._st(site, self.pm, ist(DAY, 10) + timedelta(seconds=30))   # beyond 5 s
        other = self._site()
        self._st(other, self.pm, ist(DAY, 11))
        report = self._report()
        row = self._user(report, self.pm)
        self.assertEqual(row.actions, 3)
        self.assertEqual(set(row.site_ids), {site.pk, other.pk})
        self.assertEqual(self._site_ids(report), {site.pk})

    def test_a_site_less_ledger_row_pairs_with_a_site_less_log_row(self):
        self._log(None, self.designer, ist(DAY, 10), code='design_boq_group_created')
        self._st(None, self.designer, ist(DAY, 10) + timedelta(seconds=1))
        row = self._user(self._report(), self.designer)
        self.assertEqual((row.actions, row.actions_without_site, row.site_ids), (1, 1, ()))

    def test_an_action_with_no_site_makes_an_active_user_with_no_site(self):
        # Edge case 2: the Design BOQ group rows carry project=NULL.
        self._log(None, self.designer, ist(DAY, 10), code='design_boq_group_created')
        report = self._report()
        row = self._user(report, self.designer)
        self.assertEqual((row.actions, row.actions_without_site, row.site_ids), (1, 1, ()))
        self.assertEqual(report.active_users.actions_without_site, 1)
        self.assertEqual(report.active_sites.total, 0)

    def test_a_deactivated_user_is_left_out_but_their_site_is_active(self):
        gone = _profile('rpt_gone', 'PM')
        User.objects.filter(pk=gone.user_id).update(is_active=False)
        hidden = _profile('rpt_hidden', 'PM')
        UserProfile.objects.filter(pk=hidden.pk).update(is_active=False)
        site = self._site()
        self._log(site, gone, ist(DAY, 10))
        self._log(site, hidden, ist(DAY, 11))
        report = self._report()
        self.assertEqual(report.active_users.users, 0)
        self.assertEqual(self._site_ids(report), {site.pk})
        self.assertEqual(report.active_sites.rows[0].user_names, ())

    def test_a_user_is_shown_with_their_current_role(self):
        # Edge case 7.
        self._log(self._site(), self.se, ist(DAY, 10))
        UserProfile.objects.filter(pk=self.se.pk).update(role='Project Coordinator')
        self.assertEqual(self._user(self._report(), self.se).role, 'Project Coordinator')

    def test_totals_by_role(self):
        site = self._site()
        self._log(site, self.pm, ist(DAY, 10))
        self._log(site, self.pm, ist(DAY, 11))
        self._log(site, self.designer, ist(DAY, 12))
        users = self._report().active_users
        self.assertEqual([(r.role, r.users, r.actions) for r in users.by_role],
                         [('Design', 1, 1), ('PM', 1, 2)])
        self.assertEqual((users.users, users.actions), (2, 3))
        self.assertEqual([r.profile_id for r in users.rows], [self.designer.pk, self.pm.pk])

    def test_rows_at_2359_and_0001_ist_count_on_their_own_day(self):
        late, early = self._site(), self._site()
        self._log(late, self.pm, ist(DAY, 23, 59, 59))
        self._log(early, self.pm, ist(DAY + timedelta(days=1), 0, 1))
        self.assertEqual(self._site_ids(self._report(DAY)), {late.pk})
        self.assertEqual(self._site_ids(self._report(DAY + timedelta(days=1))), {early.pk})

    def test_a_day_with_no_activity_is_zeros_and_still_has_a_previous_period(self):
        # Edge case 1.
        self._log(self._site(), self.pm, ist(DAY - timedelta(days=1), 10))
        report = activity_report(day_period(DAY))
        self.assertEqual((report.current.active_users.users, report.current.active_sites.total,
                          len(report.current.bulk_actions)), (0, 0, 0))
        self.assertEqual(report.previous.active_users.users, 1)
        self.assertEqual(report.previous.active_sites.total, 1)


# ---------------------------------------------------------------------------
# 4. Bulk actions
# ---------------------------------------------------------------------------

class BulkActionTests(ActivityFixture):

    def test_a_15_site_batch_is_one_action_and_leaves_its_sites_inactive(self):
        sites = self._batch(self.designer, ist(DAY, 12, 52, 41), 15)
        report = self._report()
        row = self._user(report, self.designer)
        self.assertEqual((row.actions, row.site_ids, row.bulk_only_site_count), (1, (), 15))
        self.assertEqual(report.active_sites.total, 0)
        self.assertEqual(set(report.active_sites.bulk_only_site_ids), {s.pk for s in sites})
        [batch] = report.bulk_actions
        self.assertEqual((batch.actor_id, batch.action_code, batch.site_count),
                         (self.designer.pk, 'design_allocated', 15))
        self.assertEqual(batch.started_at, ist(DAY, 12, 52, 41))

    def test_a_batch_site_with_a_normal_row_is_active(self):
        sites = self._batch(self.designer, ist(DAY, 12), 12)
        self._log(sites[3], self.pm, ist(DAY, 15))
        report = self._report()
        self.assertEqual(self._site_ids(report), {sites[3].pk})
        self.assertEqual(report.active_sites.bulk_only, 11)

    def test_a_3_site_quick_sequence_is_not_bulk(self):
        sites = self._batch(self.designer, ist(DAY, 12), 3)
        report = self._report()
        self.assertEqual(report.bulk_actions, ())
        self.assertEqual(self._user(report, self.designer).actions, 3)
        self.assertEqual(self._site_ids(report), {s.pk for s in sites})

    def test_fast_single_submissions_4_s_apart_are_not_bulk(self):
        # The 27 Nov 2026 pattern: 144 separate submissions 4-8 s apart are real work.
        sites = self._batch(self.designer, ist(DAY, 14), 12, code='design_survey_link_added',
                            gap_s=4)
        report = self._report()
        self.assertEqual(report.bulk_actions, ())
        self.assertEqual(self._user(report, self.designer).actions, 12)
        self.assertEqual(self._site_ids(report), {s.pk for s in sites})

    def test_two_batches_ten_minutes_apart_are_two_actions(self):
        self._batch(self.designer, ist(DAY, 10), 10)
        self._batch(self.designer, ist(DAY, 10, 10), 10)
        report = self._report()
        self.assertEqual(len(report.bulk_actions), 2)
        self.assertEqual(self._user(report, self.designer).actions, 2)

    def test_two_codes_over_the_same_sites_in_the_same_second_are_one_bulk_action(self):
        # B1 answer 1: design_bulk_allocate writes both codes per site in one POST.
        sites = self._batch(self.designer, ist(DAY, 12, 52, 41), 10, code='design_allocated',
                            gap_s=0.1)
        self._batch(self.designer, ist(DAY, 12, 52, 41, 50000), 10, code='design_qc_assigned',
                    gap_s=0.1, sites=sites)
        report = self._report()
        [batch] = report.bulk_actions
        self.assertEqual(batch.action_code, 'design_allocated + design_qc_assigned')
        self.assertEqual((batch.site_count, batch.source), (10, 'log'))
        self.assertEqual(self._user(report, self.designer).actions, 1)
        self.assertEqual(report.active_sites.bulk_only, 10)

    def test_the_same_sites_a_minute_apart_are_two_bulk_actions(self):
        sites = self._batch(self.designer, ist(DAY, 10), 10, code='design_allocated')
        self._batch(self.designer, ist(DAY, 10, 1), 10, code='design_qc_assigned', sites=sites)
        report = self._report()
        self.assertEqual(len(report.bulk_actions), 2)
        self.assertEqual(self._user(report, self.designer).actions, 2)

    def test_different_sites_in_the_same_second_are_two_bulk_actions(self):
        self._batch(self.designer, ist(DAY, 10), 10, code='design_allocated')
        self._batch(self.designer, ist(DAY, 10), 10, code='design_qc_assigned')
        report = self._report()
        self.assertEqual(sorted(b.action_code for b in report.bulk_actions),
                         ['design_allocated', 'design_qc_assigned'])
        self.assertEqual(self._user(report, self.designer).actions, 2)

    def test_a_batch_over_midnight_counts_on_the_day_it_started(self):
        # Edge case 3: 10 rows from 23:59:57 IST, 1 s apart, over midnight.
        sites = self._batch(self.designer, ist(DAY, 23, 59, 57), 10, gap_s=1)
        today, tomorrow = self._report(DAY), self._report(DAY + timedelta(days=1))
        self.assertEqual(len(today.bulk_actions), 1)
        self.assertEqual(today.bulk_actions[0].site_count, 10)
        self.assertEqual(self._user(today, self.designer).actions, 1)
        self.assertEqual(tomorrow.bulk_actions, ())
        self.assertIsNone(self._user(tomorrow, self.designer))
        self.assertEqual(self._site_ids(tomorrow), set())
        self.assertEqual(tomorrow.active_sites.bulk_only, 0)
        self.assertEqual(len(sites), 10)

    def test_unpaired_ledger_rows_are_batched_by_the_same_rule(self):
        for i, site in enumerate(self._site() for _ in range(10)):
            self._st(site, self.pm, ist(DAY, 9) + timedelta(seconds=i * 0.2))
        report = self._report()
        [batch] = report.bulk_actions
        self.assertEqual((batch.source, batch.action_code, batch.site_count),
                         ('ledger', 'task:Done', 10))
        self.assertEqual(self._user(report, self.pm).actions, 1)

    def test_the_wrappers_return_the_same_figures_as_the_report(self):
        self._batch(self.designer, ist(DAY, 12), 10)
        period = day_period(DAY)
        self.assertEqual(len(bulk_actions(period).current), 1)
        self.assertEqual(active_users(period).current.users, 1)
        self.assertEqual(active_sites(period).current.bulk_only, 10)
        self.assertEqual(signed_in_no_action(period).previous, ())
        self.assertEqual(open_tasks_no_activity(period).current, ())


# ---------------------------------------------------------------------------
# 5. Active sites and the site label
# ---------------------------------------------------------------------------

class ActiveSiteTests(ActivityFixture):

    def test_draft_sites_are_in_design_and_the_rest_in_execution(self):
        live, on_hold, draft = self._site(), self._site(status='On Hold'), self._site(status='Draft')
        for site in (live, on_hold, draft):
            self._log(site, self.pm, ist(DAY, 10))
        sites = self._report().active_sites
        self.assertEqual((sites.in_execution, sites.in_design, sites.total), (2, 1, 3))
        stages = {r.site.id: r.site.stage for r in sites.rows}
        self.assertEqual(stages, {live.pk: STAGE_EXECUTION, on_hold.pk: STAGE_EXECUTION,
                                  draft.pk: STAGE_DESIGN})

    def test_test_and_deleted_sites_never_count(self):
        hidden = [self._site(is_test=True), self._site(is_deleted=True)]
        for site in hidden:
            self._log(site, self.pm, ist(DAY, 10))
            self._attend(site, self.se, DAY, ist(DAY, 10))
        self._batch(self.designer, ist(DAY, 12), 10,
                    sites=[self._site(is_test=True) for _ in range(10)])
        report = self._report()
        self.assertEqual(report.active_sites.total, 0)
        self.assertEqual(report.active_sites.bulk_only, 0)
        self.assertEqual(report.active_users.users, 0)
        self.assertEqual(report.bulk_actions, ())

    def test_a_cancelled_site_credits_the_user_but_is_never_an_active_site(self):
        # B1 answer 2.
        cancelled = self._site(status='Cancelled')
        self._log(cancelled, self.pm, ist(DAY, 10))
        self._attend(cancelled, self.se, DAY, ist(DAY, 11))
        report = self._report()
        pm, se = self._user(report, self.pm), self._user(report, self.se)
        self.assertEqual((pm.actions, pm.site_ids), (1, (cancelled.pk,)))
        self.assertEqual((se.actions, se.site_ids), (1, (cancelled.pk,)))
        self.assertEqual(report.sites[cancelled.pk].stage, STAGE_CANCELLED)
        self.assertEqual((report.active_sites.total, report.active_sites.in_execution,
                          report.active_sites.in_design), (0, 0, 0))

    def test_a_bulk_batch_over_cancelled_sites_is_one_action_and_no_bulk_only_site(self):
        self._batch(self.designer, ist(DAY, 12), 10,
                    sites=[self._site(status='Cancelled') for _ in range(10)])
        report = self._report()
        self.assertEqual(len(report.bulk_actions), 1)
        self.assertEqual(self._user(report, self.designer).actions, 1)
        self.assertEqual(report.active_sites.bulk_only, 0)

    def test_the_site_row_names_its_users_and_last_activity(self):
        site = self._site()
        self._log(site, self.pm, ist(DAY, 10))
        self._log(site, self.designer, ist(DAY, 14))
        self._log(site, None, ist(DAY, 15), code='')
        [row] = self._report().active_sites.rows
        self.assertEqual(row.actions, 3)
        self.assertEqual(row.user_names, ('Rpt_Designer Test', 'Rpt_Pm Test'))
        self.assertEqual(row.last_activity_at, ist(DAY, 15))

    def test_a_site_is_classified_by_its_status_now(self):
        # Edge case 5: a Draft activated after the period reads "in execution" for it too.
        site = self._site(status='Draft')
        self._log(site, self.pm, ist(DAY, 10))
        Project.objects.filter(pk=site.pk).update(status='Active')
        self.assertEqual(self._report().active_sites.rows[0].site.stage, STAGE_EXECUTION)

    def test_the_label_is_site_code_else_project_id(self):
        coded = self._site(code='MB0303', site_name='Police Bhawan')
        bare = self._site(project_type='Residential', code=None)
        blank = self._site(code='')
        self.assertEqual(site_label(coded), 'MB0303')
        self.assertEqual(site_label(bare), bare.project_id)
        self.assertEqual(site_label(blank), blank.project_id)
        annotated = dict(Project.objects.filter(pk__in=[coded.pk, bare.pk, blank.pk])
                         .annotate(label=site_label_expr()).values_list('pk', 'label'))
        self.assertEqual(annotated, {coded.pk: 'MB0303', bare.pk: bare.project_id,
                                     blank.pk: blank.project_id})
        self._log(coded, self.pm, ist(DAY, 10))
        [row] = self._report().active_sites.rows
        self.assertEqual((row.site.label, row.site.name), ('MB0303', 'Police Bhawan'))

    def test_the_name_falls_back_to_the_customer(self):
        site = self._site(code=None)
        self._log(site, self.pm, ist(DAY, 10))
        [row] = self._report().active_sites.rows
        self.assertEqual((row.site.label, row.site.name), (site.project_id, site.customer_name))


# ---------------------------------------------------------------------------
# 6. Open tasks, no activity
# ---------------------------------------------------------------------------

class OpenTasksNoActivityTests(ActivityFixture):

    def test_an_idle_holder_of_open_tasks_is_listed_with_counts_as_of_now(self):
        site = self._site()
        today = timezone.localdate()
        self._task(site, self.se, due_date=today - timedelta(days=3))           # overdue
        self._task(site, self.se, status=Task.IN_PROGRESS)                       # open
        self._task(site, self.se, task_type=Task.EXTERNAL,
                   due_date=today - timedelta(days=3))                           # open, not card-overdue
        [row] = self._report().open_tasks_no_activity
        self.assertEqual((row.profile_id, row.open_tasks, row.overdue_tasks), (self.se.pk, 3, 1))
        self.assertIsNone(row.last_action_at)

    def test_a_holder_who_acted_is_not_listed(self):
        site = self._site()
        self._task(site, self.se)
        self._log(site, self.se, ist(DAY, 10))
        self.assertEqual(self._report().open_tasks_no_activity, ())

    def test_done_na_and_mirror_tasks_are_not_open(self):
        site = self._site()
        self._task(site, self.se, status=Task.DONE)
        self._task(site, self.se, is_not_applicable=True)
        self._task(site, self.se, is_mirror=True)
        self.assertEqual(self._report().open_tasks_no_activity, ())

    def test_tasks_on_a_test_site_are_not_counted(self):
        self._task(self._site(is_test=True), self.se)
        self.assertEqual(self._report().open_tasks_no_activity, ())

    def test_last_action_is_the_latest_at_any_time(self):
        site = self._site()
        self._task(site, self.se)
        self._log(site, self.se, ist(DAY - timedelta(days=10), 9))
        self._attend(site, self.se, DAY - timedelta(days=4), ist(DAY - timedelta(days=4), 9))
        [row] = self._report().open_tasks_no_activity
        self.assertEqual(row.last_action_at, ist(DAY - timedelta(days=4), 9))


# ---------------------------------------------------------------------------
# 7. Gates
# ---------------------------------------------------------------------------

class ReportGateTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.roles = {role: _profile(f'gate_{i}', role) for i, (role, _) in
                     enumerate(UserProfile.ROLE_CHOICES)}

    def _user(self, role):
        return User.objects.get(pk=self.roles[role].user_id)

    def test_ceo_admin_and_system_admin_only(self):
        self.assertEqual(REPORTS_ROLES, {'CEO', 'Admin', 'System Admin'})
        self.assertEqual(PAYMENT_REPORT_ROLES, {'CEO', 'Admin', 'System Admin'})
        for role in self.roles:
            with self.subTest(role=role):
                allowed = role in {'CEO', 'Admin', 'System Admin'}
                self.assertEqual(user_can_view_reports(self._user(role)), allowed)
                self.assertEqual(user_can_view_payment_reports(self._user(role)), allowed)

    def test_an_inactive_user_is_refused(self):
        User.objects.filter(pk=self.roles['CEO'].user_id).update(is_active=False)
        user = self._user('CEO')
        self.assertFalse(user_can_view_reports(user))
        self.assertFalse(user_can_view_payment_reports(user))

    def test_an_inactive_profile_is_refused(self):
        UserProfile.objects.filter(pk=self.roles['Admin'].pk).update(is_active=False)
        user = self._user('Admin')
        self.assertFalse(user_can_view_reports(user))
        self.assertFalse(user_can_view_payment_reports(user))

    def test_anonymous_and_profile_less_users_are_refused(self):
        self.assertFalse(user_can_view_reports(AnonymousUser()))
        self.assertFalse(user_can_view_payment_reports(AnonymousUser()))
        bare = User.objects.create_user(username='gate_bare', password='x')
        UserProfile.objects.filter(user=bare).delete()
        bare = User.objects.get(pk=bare.pk)
        self.assertFalse(user_can_view_reports(bare))
        self.assertFalse(user_can_view_payment_reports(bare))


# ---------------------------------------------------------------------------
# 8. Query budget
# ---------------------------------------------------------------------------

class QueryBudgetTests(ActivityFixture):

    def _count(self, period):
        with CaptureQueriesContext(connection) as ctx:
            activity_report(period)
        return len(ctx.captured_queries)

    def _spread(self, n_sites, days):
        sites = [self._site() for _ in range(n_sites)]
        for i, site in enumerate(sites):
            moment = ist(DAY - timedelta(days=i % days), 10)
            self._log(site, self.pm, moment)
            self._st(site, self.pm, moment + timedelta(minutes=1))
            self._attend(site, self.se, moment.date(), moment)
            self._task(site, self.se)
        login = ActivityLog.objects.create(project=None, actor=self.ceo, action='in',
                                           action_code='user_login')
        ActivityLog.objects.filter(pk=login.pk).update(timestamp=ist(DAY, 8))

    def test_the_same_number_of_queries_for_1_day_and_92_days(self):
        self._spread(30, 92)
        one = self._count(day_period(DAY))
        many = self._count(build_period(PERIOD_RANGE, DAY - timedelta(days=91), DAY, SAT))
        self.assertEqual(one, many)
        self.assertEqual(one, 10)

    def test_the_same_number_of_queries_for_3_sites_and_30_sites(self):
        self._spread(3, 1)
        small = self._count(day_period(DAY))
        self._spread(27, 1)
        self.assertEqual(self._count(day_period(DAY)), small)


# ---------------------------------------------------------------------------
# RPT-B2a — action kinds and accounts by role (helpers the Active users report reads)
# ---------------------------------------------------------------------------
# Imported here rather than at the top so this session appends tests and edits none of
# B1's lines (Zuber's condition: the existing tests unchanged). Not a circular import.
from .report_activity import (ATTENDANCE_KIND, NO_ROLE, OTHER_KIND,  # noqa: E402
                              accounts_by_role, action_kind_label, bulk_kind_label,
                              entity_kind_label, ledger_kind_label)


class KindLabelTests(TestCase):
    """The label rule Zuber confirmed: drop design_, sentence case, short forms capital."""

    def test_codes_read_as_words(self):
        self.assertEqual(action_kind_label('design_head_qc_passed'), 'Head QC passed')
        self.assertEqual(action_kind_label('design_survey_link_added'), 'Survey link added')
        self.assertEqual(action_kind_label('boq_accb_added'), 'BOQ ACCB added')
        self.assertEqual(action_kind_label('task_reassigned'), 'Task reassigned')
        self.assertEqual(action_kind_label('design_pm_approved'), 'PM approved')

    def test_a_bare_prefix_is_not_emptied(self):
        self.assertEqual(action_kind_label('design_'), 'Design')

    def test_ledger_codes_read_as_subject_and_status(self):
        self.assertEqual(ledger_kind_label('task:Done'), 'Task → Done')
        self.assertEqual(ledger_kind_label('task:In Progress'), 'Task → In Progress')
        self.assertEqual(ledger_kind_label('design_assignment:awaiting_head_qc'),
                         'Design → awaiting head QC')
        self.assertEqual(action_kind_label('delivery_challan:Received'), 'DC → Received')

    def test_a_blank_code_is_labelled_by_its_entity_type(self):
        self.assertEqual(action_kind_label('', 'Project'), 'Project update')
        self.assertEqual(action_kind_label('', 'File'), 'File upload')
        self.assertEqual(action_kind_label('', 'DeliveryChallan'), 'Delivery challan')
        self.assertEqual(entity_kind_label('PurchaseOrder'), 'Purchase order')
        self.assertEqual(entity_kind_label(''), OTHER_KIND)

    def test_a_bulk_action_names_every_code(self):
        self.assertEqual(bulk_kind_label(['design_qc_assigned', 'design_allocated']),
                         'Bulk: Allocated + QC assigned')


class ActionKindTests(ActivityFixture):

    def _blank(self, site, actor, when, entity_type):
        row = ActivityLog.objects.create(project=site, actor=actor, action='Updated something',
                                         action_code='', entity_type=entity_type)
        ActivityLog.objects.filter(pk=row.pk).update(timestamp=when)

    def test_every_source_of_an_action_is_counted_under_its_kind(self):
        site = self._site()
        for minute in range(3):
            self._log(site, self.pm, ist(DAY, 10, minute), code='design_head_qc_passed')
        self._log(site, self.pm, ist(DAY, 11), code='task_reassigned')
        self._blank(site, self.pm, ist(DAY, 12), 'Project')
        self._st(site, self.pm, ist(DAY, 13))                       # unpaired ledger row
        self._attend(site, self.pm, DAY, ist(DAY, 14))
        self._batch(self.pm, ist(DAY, 15), 10, code='design_allocated', gap_s=0.1)
        row = self._user(self._report(), self.pm)
        self.assertEqual(row.kinds, (('Head QC passed', 3), (ATTENDANCE_KIND, 1),
                                     ('Bulk: Allocated', 1), ('Project update', 1),
                                     ('Task reassigned', 1), ('Task → Done', 1)))
        self.assertEqual(row.actions, 8)

    def test_each_users_kinds_add_up_to_their_actions(self):
        # A mixed day for three people, including a row on the previous day, a paired
        # ledger row (not an action), voided attendance (not one) and a bulk batch (one).
        a, b = self._site(), self._site(status='Draft')
        self._log(a, self.pm, ist(DAY, 9))
        self._st(a, self.pm, ist(DAY, 9, 0, 2))                      # paired: not counted
        self._log(b, self.pm, ist(DAY - timedelta(days=1), 9))       # previous day
        self._blank(None, self.designer, ist(DAY, 10), 'File')
        self._log(None, self.designer, ist(DAY, 10, 5), code='design_boq_submitted')
        self._batch(self.designer, ist(DAY, 16), 12, gap_s=0.2)
        self._attend(a, self.se, DAY, ist(DAY, 11))
        self._attend(b, self.se, DAY, ist(DAY, 12), voided=True)
        report = self._report()
        self.assertEqual(len(report.active_users.rows), 3)
        for row in report.active_users.rows:
            self.assertEqual(sum(n for _, n in row.kinds), row.actions, row.name)
        self.assertEqual(sum(sum(n for _, n in r.kinds) for r in report.active_users.rows),
                         report.active_users.actions)

    def test_kinds_are_most_first_then_by_label(self):
        site = self._site()
        self._log(site, self.pm, ist(DAY, 9), code='task_reassigned')
        self._log(site, self.pm, ist(DAY, 10), code='design_allocated')
        self._log(site, self.pm, ist(DAY, 11), code='design_qc_passed')
        self._log(site, self.pm, ist(DAY, 12), code='design_qc_passed')
        row = self._user(self._report(), self.pm)
        self.assertEqual([k for k, _ in row.kinds], ['QC passed', 'Allocated', 'Task reassigned'])

    def test_the_previous_period_has_its_own_kinds(self):
        site = self._site()
        self._log(site, self.pm, ist(DAY, 9), code='task_reassigned')
        self._log(site, self.pm, ist(DAY - timedelta(days=1), 9), code='design_qc_passed')
        report = activity_report(day_period(DAY))
        self.assertEqual(self._user(report.current, self.pm).kinds, (('Task reassigned', 1),))
        self.assertEqual(self._user(report.previous, self.pm).kinds, (('QC passed', 1),))

    def test_kinds_cost_no_query_for_1_day_or_92_days(self):
        # The kinds ride on B1's ten queries (entity_type is a column of query 1). An open
        # task holder is needed for all ten to run: with none, the three "last action
        # ever" queries filter on an empty id list and Django skips them.
        site = self._site()
        self._task(site, self.se)
        for i in range(40):
            self._blank(site, self.pm, ist(DAY - timedelta(days=i % 92), 10), 'Project')
        for period in (day_period(DAY),
                       build_period(PERIOD_RANGE, DAY - timedelta(days=91), DAY, SAT)):
            with CaptureQueriesContext(connection) as ctx:
                report = activity_report(period)
            self.assertEqual(len(ctx.captured_queries), 10)
            self.assertTrue(self._user(report.current, self.pm).kinds)


class AccountsByRoleTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        for i in range(3):
            _profile(f'acc_pm{i}', 'PM')
        _profile('acc_se', 'Site Engineer')
        off = _profile('acc_off', 'PM')                       # profile deactivated
        UserProfile.objects.filter(pk=off.pk).update(is_active=False)
        gone = _profile('acc_gone', 'Site Engineer')          # login deactivated
        User.objects.filter(pk=gone.user_id).update(is_active=False)
        blank = _profile('acc_blank', 'PM')
        UserProfile.objects.filter(pk=blank.pk).update(role='')

    def test_active_accounts_per_role_on_both_models(self):
        counts = accounts_by_role()
        self.assertEqual(counts['PM'], 3)
        self.assertEqual(counts['Site Engineer'], 1)
        self.assertEqual(counts[NO_ROLE], 1)

    def test_counts_match_the_active_profile_filter(self):
        self.assertEqual(sum(accounts_by_role().values()),
                         UserProfile.objects.filter(is_active=True,
                                                    user__is_active=True).count())

    def test_one_query_however_many_accounts(self):
        with CaptureQueriesContext(connection) as small:
            accounts_by_role()
        for i in range(20):
            _profile(f'acc_more{i}', 'Design')
        with CaptureQueriesContext(connection) as big:
            accounts_by_role()
        self.assertEqual(len(small.captured_queries), 1)
        self.assertEqual(len(big.captured_queries), 1)


# Appended like the block above, so B1's import lines stay untouched. Not a circular import.
from .report_periods import ERROR_TOO_EARLY, REPORTS_START  # noqa: E402


class ReportsStartTests(TestCase):
    """RPT-B2a: no report may start before 28 Jul 2026, the day coded sign-ins began."""

    def _parse(self, **params):
        return parse_period(params, today=SAT)

    def test_on_date_before_the_start_is_refused_and_falls_back_to_today(self):
        self.assertEqual(REPORTS_START, date(2026, 7, 28))
        p, error = self._parse(period='date', date='2026-07-27')
        self.assertEqual((error, p.key, p.start_date), (ERROR_TOO_EARLY, PERIOD_TODAY, SAT))
        self.assertEqual(ERROR_TOO_EARLY, 'Reports start on 28 Jul 2026')

    def test_the_start_day_itself_is_accepted(self):
        p, error = self._parse(period='date', date='2026-07-28')
        self.assertEqual((error, p.start_date), (None, date(2026, 7, 28)))

    def test_a_range_from_before_the_start_is_refused(self):
        _, error = self._parse(period='range', **{'from': '2026-07-27', 'to': '2026-08-10'})
        self.assertEqual(error, ERROR_TOO_EARLY)
        p, error = self._parse(period='range', **{'from': '2026-07-28', 'to': '2026-08-10'})
        self.assertEqual((error, p.days), (None, 14))

    def test_a_to_before_the_start_with_a_later_from_is_from_after_to(self):
        _, error = self._parse(period='range', **{'from': '2026-08-01', 'to': '2026-07-20'})
        self.assertEqual(error, ERROR_FROM_AFTER_TO)


# ---------------------------------------------------------------------------
# RPT-B2b — per-site counts, categories, Gone quiet, tenders, attendance only, phases
# ---------------------------------------------------------------------------
# Appended like the blocks above, so earlier sessions' lines stay untouched. Not circular.
from .activity_codes import MONEY_ACTIVITY_CODES  # noqa: E402
from .models import Program, TaskTemplate, TaskTemplatePhase  # noqa: E402
from .permissions import (DASHBOARD_PORTFOLIO_ROLES, MONEY_PORTFOLIO_ROLES,  # noqa: E402
                          REPORTS_ROLES as _REPORTS_ROLES)
from .report_activity import (ACTION_CATEGORIES, CATEGORY_ORDER, CATEGORY_OTHER,  # noqa: E402
                              OTHER_PHASE, SYSTEM_NAME, TENDER_CAPEX_STANDALONE,
                              TENDER_RESIDENTIAL, action_category, activity_by_type,
                              resco_phases, site_roster, tender_rows,
                              tenders_with_active_site)
from .site_dashboard import QUIET_DAYS, build_site_cards, quiet_days  # noqa: E402

#: Every action_code seen ON A LIVE SITE in the 92 days to 28 Nov 2026 on the production
#: restore (RPT-B2b ruling 3: each must have a category other than Other). Site-less
#: codes are left out on purpose: a row with no site never reaches a site figure, so its
#: category is never shown (12 such codes, all user, program or notification settings).
RESTORE_SITE_CODES_92_DAYS = (
    'boq_accb_added', 'boq_cleared', 'boq_copied', 'boq_formula_override_set',
    'checklist_item_answered', 'dc_created', 'dc_edited', 'design_allocated',
    'design_allocation_reverted', 'design_arka_head_approved', 'design_arka_qc_approved',
    'design_arka_qc_rejected', 'design_arka_reviewer_revised', 'design_arka_submitted',
    'design_artifact_uploaded', 'design_artifacts_uploaded',
    'design_attempt_opened_qc_failed', 'design_blocked', 'design_boq_submitted',
    'design_bulk_assigned', 'design_cad_reviewer_revised', 'design_head_qc_passed',
    'design_pm_approved', 'design_qc_assigned', 'design_qc_failed', 'design_qc_passed',
    'design_qc_reassigned', 'design_qc_started', 'design_qc_unassigned',
    'design_reallocated', 'design_survey_link_added', 'design_survey_link_updated',
    'due_date_changed', 'file_deleted', 'grn_confirmed', 'issue_assigned',
    'issue_commented', 'issue_created', 'issue_unassigned', 'milestone_amount_received',
    'milestone_updated', 'opex_site_created', 'phase_rule_override',
    'phase_rule_override_explained', 'phase_tasks_reordered', 'pm_assigned',
    'project_activated', 'project_coordinators_updated', 'project_created_from_zoho',
    'project_fields_edited', 'project_file_uploaded', 'qaqc_visit_started',
    'site_qaqc_assigned', 'site_qaqc_ended', 'task_approved', 'task_assigned',
    'task_commented', 'task_duplicated_for_location', 'task_file_uploaded',
    'task_location_label_set', 'task_marked_not_applicable', 'task_payment_flag_corrected',
    'task_reassigned', 'task_renamed', 'task_self_certified', 'task_status_done',
    'task_status_in_progress', 'task_submitted_for_approval', 'task_template_linked',
    'task_unassigned',
)


class CategoryMapTests(TestCase):

    def test_every_code_seen_on_a_site_in_92_days_has_a_category(self):
        unplaced = [c for c in RESTORE_SITE_CODES_92_DAYS if action_category(c) == CATEGORY_OTHER]
        self.assertEqual(unplaced, [])
        self.assertEqual(len(RESTORE_SITE_CODES_92_DAYS), 70)

    def test_the_rulings_categories(self):
        expected = {
            'due_date_changed': 'Due date changes', 'task_assigned': 'Task updates',
            'checklist_item_answered': 'Task updates', 'phase_rule_override': 'Task updates',
            'task_status_done': 'Tasks completed', 'task_approved': 'Tasks completed',
            'task_self_certified': 'Tasks completed', 'design_qc_passed': 'Design',
            'boq_cleared': 'Design', 'change_request_raised': 'Design',
            'dc_created': 'Deliveries', 'grn_confirmed': 'Deliveries',
            'issue_created': 'Issues', 'opex_site_created': 'Site setup',
            'pm_assigned': 'Site setup', 'site_qaqc_assigned': 'Site setup',
            'qaqc_visit_started': 'Site setup', 'project_fields_edited': 'Site setup',
            'project_file_uploaded': 'Documents', 'file_deleted': 'Documents',
            'milestone_updated': 'Finance', 'milestone_amount_received': 'Finance',
        }
        self.assertEqual({c: action_category(c) for c in expected}, expected)

    def test_an_exact_code_wins_over_a_prefix(self):
        # task_status_done starts with task_ but is a completion; due_date_changed has no prefix.
        self.assertEqual(action_category('task_status_done'), 'Tasks completed')
        self.assertEqual(action_category('task_comment_replied'), 'Task updates')

    def test_every_explicitly_mapped_code_lands_in_its_own_category(self):
        # Precedence (Zuber, 28 Nov 2026): an exact mapping always wins over a prefix.
        # Every listed code, including each task_ / phase_ one listed outside "Task
        # updates", must land in the category that lists it.
        for name, codes, _ in ACTION_CATEGORIES:
            for code in codes:
                self.assertEqual(action_category(code), name, code)
        for code in ('task_status_done', 'task_approved', 'task_self_certified'):
            self.assertEqual(action_category(code), 'Tasks completed', code)
            self.assertTrue(code.startswith('task_'))
        # And the prefixes do catch what no category lists.
        self.assertEqual(action_category('phase_something_new'), 'Task updates')

    def test_blank_and_unknown_codes_are_other(self):
        self.assertEqual(action_category(''), CATEGORY_OTHER)
        self.assertEqual(action_category('user_profile_updated'), CATEGORY_OTHER)

    def test_no_code_is_in_two_categories_and_there_is_no_approvals_row(self):
        listed = [code for _, codes, _ in ACTION_CATEGORIES for code in codes]
        self.assertEqual(len(listed), len(set(listed)))
        self.assertEqual(CATEGORY_ORDER, (
            'Due date changes', 'Task updates', 'Tasks completed', 'Design', 'Deliveries',
            'Issues', 'Site setup', 'Documents', 'Finance', 'Other'))


class B2bFixture(ActivityFixture):
    """ActivityFixture plus a coded event, a task in a phase, a program, and a site
    activated on a chosen day (_site() stamps activated_at itself)."""

    def _activated(self, moment, **fields):
        site = self._site(**fields)
        Project.objects.filter(pk=site.pk).update(activated_at=moment)
        site.refresh_from_db()
        return site

    def _event(self, site, actor, when, code, entity_type='', entity_id=None):
        row = ActivityLog.objects.create(project=site, actor=actor, action=f'did {code}',
                                         action_code=code, entity_type=entity_type,
                                         entity_id=entity_id)
        ActivityLog.objects.filter(pk=row.pk).update(timestamp=when)
        return row

    def _phase_task(self, site, order, name='Installation'):
        phase, _ = ProjectPhase.objects.get_or_create(project=site, phase_order=order,
                                                      defaults={'phase_name': name})
        return Task.objects.create(phase=phase, task_name=f'Work {order}', task_order=1)

    _programs = 0

    def _program(self, name, code=''):
        B2bFixture._programs += 1
        return Program.objects.create(name=name, program_type='OPEX', client_name='Client',
                                      status='Active',
                                      short_tender_code=code or f'P{B2bFixture._programs}')


class PerSiteCountTests(B2bFixture):

    def test_who_was_active_names_people_and_system_with_counts(self):
        site = self._site()
        self._log(site, self.pm, ist(DAY, 9))
        self._log(site, self.pm, ist(DAY, 10))
        self._log(site, self.designer, ist(DAY, 11))
        self._log(site, None, ist(DAY, 12), code='')
        [row] = self._report().active_sites.rows
        self.assertEqual(row.people, (('Rpt_Pm Test', 2), ('Rpt_Designer Test', 1),
                                      (SYSTEM_NAME, 1)))
        self.assertEqual(sum(n for _, n in row.people), row.actions)

    def test_a_deactivated_users_rows_count_for_the_site_but_are_named_nowhere(self):
        site = self._site()
        self._log(site, self.pm, ist(DAY, 9))
        UserProfile.objects.filter(pk=self.pm.pk).update(is_active=False)
        [row] = self._report().active_sites.rows
        self.assertEqual((row.actions, row.people), (1, ()))

    def test_kinds_and_categories_add_up_to_the_sites_actions(self):
        site = self._site()
        for i, code in enumerate(('due_date_changed', 'due_date_changed', 'task_status_done',
                                  'design_qc_passed', 'dc_created', '', 'mystery_code')):
            self._log(site, self.pm, ist(DAY, 9, i), code=code)
        [row] = self._report().active_sites.rows
        self.assertEqual(sum(n for _, n in row.kinds), row.actions)
        self.assertEqual(sum(n for _, n in row.categories), row.actions)
        self.assertEqual(dict(row.categories), {'Due date changes': 2, 'Tasks completed': 1,
                                                'Design': 1, 'Deliveries': 1, 'Other': 2})
        self.assertEqual(dict(row.other_codes), {'': 1, 'mystery_code': 1})

    def test_a_task_event_carries_its_phase_order(self):
        site = self._site()
        task = self._phase_task(site, 3)
        gone = self._phase_task(site, 4)
        gone_pk = gone.pk
        gone.delete()
        self._event(site, self.pm, ist(DAY, 9), 'task_assigned', 'Task', task.pk)
        self._event(site, self.pm, ist(DAY, 10), 'task_assigned', 'Task', gone_pk)
        # Another model's pk that happens to equal the task's: never read as the task.
        self._event(site, self.pm, ist(DAY, 11), 'issue_created', 'Issue', task.pk)
        [row] = self._report().active_sites.rows
        self.assertEqual(row.task_phases, ((3, 1),))
        self.assertEqual(row.actions, 3)

    def test_bulk_rows_are_in_no_site_count(self):
        self._batch(self.designer, ist(DAY, 10), 12)
        report = self._report()
        self.assertEqual(report.active_sites.rows, ())
        self.assertEqual(report.active_sites.bulk_only, 12)
        self.assertEqual(sum(activity_by_type(report, ()).totals.values()), 0)

    def test_still_ten_queries_with_task_events_for_3_or_30_sites(self):
        def spread(n):
            for _ in range(n):
                site = self._site()
                task = self._phase_task(site, 2)
                self._event(site, self.pm, ist(DAY, 10), 'task_assigned', 'Task', task.pk)
                self._attend(site, self.se, DAY, ist(DAY, 9))
                self._task(site, self.se)   # queries 8-10 run only for task holders

        def count():
            with CaptureQueriesContext(connection) as ctx:
                activity_report(day_period(DAY))
            return len(ctx.captured_queries)
        spread(3)
        self.assertEqual(count(), 10)
        spread(27)
        self.assertEqual(count(), 10)


class AttendanceOnlyTests(B2bFixture):

    def test_attendance_alone_is_attendance_only_and_never_an_active_site(self):
        site = self._site()
        self._attend(site, self.se, DAY, ist(DAY, 9))
        report = self._report()
        self.assertEqual(self._site_ids(report), set())
        [only] = report.attendance_only
        self.assertEqual((only.site.id, only.entries, only.man_days, only.contractors),
                         (site.pk, 1, 5, ('Crew',)))

    def test_attendance_with_an_action_is_not_attendance_only(self):
        site = self._site()
        self._attend(site, self.se, DAY, ist(DAY, 9))
        self._log(site, self.pm, ist(DAY, 10))
        report = self._report()
        self.assertEqual(report.attendance_only, ())
        self.assertEqual(len(report.site_attendance), 1)

    def test_attendance_with_only_a_bulk_row_is_not_attendance_only(self):
        sites = self._batch(self.designer, ist(DAY, 10), 10,
                            sites=[self._site() for _ in range(10)])
        self._attend(sites[0], self.se, DAY, ist(DAY, 9))
        self.assertEqual(self._report().attendance_only, ())

    def test_man_days_and_contractors_add_up(self):
        site = self._site()
        self._attend(site, self.se, DAY, ist(DAY, 9))
        second = self._attend(site, self.se, DAY, ist(DAY, 10), trade='ELECTRICAL')
        ContractorAttendance.objects.filter(pk=second.pk).update(
            unlisted_contractor_name='Alpha Electric', headcount=3)
        [only] = self._report().attendance_only
        self.assertEqual((only.entries, only.man_days, only.contractors),
                         (2, 8, ('Alpha Electric', 'Crew')))

    def test_a_deactivated_recorder_still_counts_for_the_site(self):
        site = self._site()
        self._attend(site, self.se, DAY, ist(DAY, 9))
        UserProfile.objects.filter(pk=self.se.pk).update(is_active=False)
        self.assertEqual(len(self._report().attendance_only), 1)

    def test_voided_entries_and_cancelled_sites_are_left_out(self):
        self._attend(self._site(), self.se, DAY, ist(DAY, 9), voided=True)
        self._attend(self._site(status='Cancelled'), self.se, DAY, ist(DAY, 9))
        report = self._report()
        self.assertEqual((report.site_attendance, report.attendance_only), ((), ()))


class GoneQuietTests(B2bFixture):

    def _cards(self, today):
        return {c.id: c for c in build_site_cards(self.ceo.user, today=today)}

    def test_the_quiet_days_rule(self):
        today = date(2026, 11, 28)
        self.assertEqual(quiet_days(ist(date(2026, 11, 20), 23, 59), None, None, today), 8)
        self.assertEqual(quiet_days(None, ist(date(2026, 11, 1), 1), ist(date(2026, 10, 1), 1),
                                    today), 27)
        self.assertEqual(quiet_days(None, None, ist(date(2026, 10, 29), 1), today), 30)

    def test_every_reports_reader_sees_every_site_and_money_row_on_the_dashboard(self):
        # site_roster() passes Q() for money rows and reads dashboard_live_sites(): exact
        # only while these hold.
        self.assertLessEqual(_REPORTS_ROLES, MONEY_PORTFOLIO_ROLES)
        self.assertLessEqual(_REPORTS_ROLES, DASHBOARD_PORTFOLIO_ROLES)

    def test_the_roster_equals_the_site_dashboard_for_every_site(self):
        today = SAT
        recent = self._site()
        self._log(recent, self.pm, ist(SAT, 9))
        old = self._site()
        self._log(old, self.pm, ist(date(2026, 11, 2), 9))
        never = self._activated(ist(date(2026, 11, 10), 9))   # edge case 4
        draft = self._site(status='Draft')
        Project.objects.filter(pk=draft.pk).update(created_at=ist(date(2026, 10, 1), 9))
        zoho = self._site()
        self._log(zoho, None, ist(date(2026, 11, 26), 9), code='')
        money = self._site()
        self._log(money, self.pm, ist(date(2026, 11, 27), 9), code=sorted(MONEY_ACTIVITY_CODES)[0])
        bulk = self._batch(self.designer, ist(date(2026, 11, 27), 10), 10,
                           sites=[self._activated(ist(date(2026, 10, 1), 9))
                                  for _ in range(10)])
        cards = self._cards(today)
        roster = {r.site.id: r for r in site_roster(today)}
        self.assertEqual(set(roster), set(cards))
        for pk, card in cards.items():
            r = roster[pk]
            self.assertEqual(r.quiet_days, card.quiet_days, pk)
            self.assertEqual(r.latest.at if r.latest else None,
                             card.latest.at if card.latest else None, pk)
            self.assertEqual(r.gone_quiet, not card.is_draft and card.quiet_days >= QUIET_DAYS)
        self.assertEqual(roster[never.pk].quiet_days, 18)
        self.assertIsNone(roster[never.pk].latest)
        self.assertTrue(roster[old.pk].gone_quiet)
        self.assertFalse(roster[recent.pk].gone_quiet)
        # A Draft can be long quiet but is never "gone quiet" (the dashboard leaves it out).
        self.assertGreaterEqual(roster[draft.pk].quiet_days, QUIET_DAYS)
        self.assertFalse(roster[draft.pk].gone_quiet)
        # Bulk rows count for Gone quiet (the dashboard's rule), so a bulk-only site is
        # neither an active site nor gone quiet (edge case 2).
        self.assertFalse(any(roster[s.pk].gone_quiet for s in bulk))
        self.assertEqual(roster[money.pk].quiet_days, 1)
        self.assertEqual(roster[zoho.pk].latest.who, SYSTEM_NAME)

    def test_test_deleted_and_cancelled_sites_are_not_in_the_roster(self):
        kept = self._site()
        self._site(is_test=True)
        self._site(is_deleted=True)
        self._site(status='Cancelled')
        self.assertEqual([r.site.id for r in site_roster(SAT)], [kept.pk])

    def test_the_roster_costs_two_queries_for_3_or_30_sites(self):
        def count():
            with CaptureQueriesContext(connection) as ctx:
                site_roster(SAT)
            return len(ctx.captured_queries)
        for _ in range(3):
            self._log(self._site(), self.pm, ist(DAY, 9))
        self.assertEqual(count(), 2)
        for _ in range(27):
            self._log(self._site(), self.pm, ist(DAY, 9))
        self.assertEqual(count(), 2)

    def test_the_roster_names_the_pm(self):
        self._site()
        [r] = site_roster(SAT)
        self.assertEqual(r.pm_name, 'Rpt_Pm Test')


class TenderRowTests(B2bFixture):

    def _rows(self, d=DAY):
        return {r.label: r for r in tender_rows(self._report(d), site_roster(SAT))}

    def test_one_row_per_program_by_name_plus_residential_and_standalone_capex(self):
        program = self._program('IPGCL Green', 'IPGCLG')
        self._site(program=program)
        self._site(program=program, status='Draft')
        self._site(project_type='Residential', code=None)
        self._site(project_type='CAPEX')
        rows = self._rows()
        self.assertEqual(set(rows), {'IPGCL Green', TENDER_RESIDENTIAL, TENDER_CAPEX_STANDALONE})
        self.assertEqual((rows['IPGCL Green'].in_execution, rows['IPGCL Green'].drafts), (1, 1))
        self.assertEqual(rows[TENDER_RESIDENTIAL].project_types, ('Residential',))

    def test_a_tender_with_no_active_site_reads_0_and_0_pct_and_sorts_first(self):
        idle = self._program('Idle tender')
        busy = self._program('Busy tender')
        self._site(program=idle)
        site = self._site(program=busy)
        self._log(site, self.pm, ist(DAY, 9))
        rows = tender_rows(self._report(), site_roster(SAT))
        self.assertEqual([r.label for r in rows], ['Idle tender', 'Busy tender'])
        self.assertEqual((rows[0].active, rows[0].active_pct), (0, 0))
        self.assertEqual(rows[1].active_pct, 100)

    def test_a_tender_with_only_drafts_reads_a_dash_and_sorts_last(self):
        design = self._program('AAA design only')
        draft = self._site(program=design, status='Draft')
        self._log(draft, self.designer, ist(DAY, 9))
        self._site(program=self._program('ZZZ idle'))
        rows = tender_rows(self._report(), site_roster(SAT))
        self.assertEqual([r.label for r in rows], ['ZZZ idle', 'AAA design only'])
        self.assertIsNone(rows[1].active_pct)
        # Edge case 3: an active Draft is "design active", never in execution figures.
        self.assertEqual((rows[1].in_execution, rows[1].active, rows[1].design_active),
                         (0, 0, 1))

    def test_x_of_y_counts_tenders_with_a_site_in_execution(self):
        a, b = self._program('A'), self._program('B')
        self._log(self._site(program=a), self.pm, ist(DAY, 9))
        self._site(program=b)
        self._log(self._site(program=self._program('C'), status='Draft'), self.pm, ist(DAY, 9))
        self._log(self._site(project_type='Residential', code=None), self.pm, ist(DAY, 10))
        rows = tender_rows(self._report(), site_roster(SAT))
        self.assertEqual(tenders_with_active_site(rows), (2, 3))

    def test_gone_quiet_per_tender_is_the_rosters(self):
        program = self._program('Quiet tender')
        self._activated(ist(date(2026, 11, 1), 9), program=program)
        self._site(program=program, status='Draft')
        [row] = tender_rows(self._report(), site_roster(SAT))
        self.assertEqual(row.gone_quiet, 1)


class RescoPhaseTests(B2bFixture):

    def _template(self, status=TaskTemplate.ACTIVE, project_type='OPEX', labels=('Design', 'Installation')):
        template = TaskTemplate.objects.create(code=f'T-{project_type}-{status}', label='T',
                                               project_type=project_type)
        for i, label in enumerate(labels, 1):
            TaskTemplatePhase.objects.create(template=template, code=f'p{i}', label=label,
                                             sort_order=i)
        # Phases may only be added while a version is a draft (R-7); then it goes live.
        TaskTemplate.objects.filter(pk=template.pk).update(status=status)
        return template

    def test_the_active_resco_template_in_order(self):
        self._template()
        self._template(status=TaskTemplate.DRAFT, labels=('Nope',))
        self._template(project_type='CAPEX', labels=('Capex',))
        self.assertEqual(resco_phases(), ((1, 'Design'), (2, 'Installation')))

    def test_task_events_by_phase_resco_only_with_a_stray_phase_last(self):
        self._template()
        resco = self._site()
        for order in (1, 2, 2, 9):
            task = self._phase_task(resco, order)
            self._event(resco, self.pm, ist(DAY, 9, order), 'task_assigned', 'Task', task.pk)
        other = self._site()
        self._event(other, self.pm, ist(DAY, 11), 'task_assigned', 'Task',
                    self._phase_task(other, 1).pk)
        capex = self._site(project_type='CAPEX')
        self._event(capex, self.pm, ist(DAY, 12), 'task_assigned', 'Task',
                    self._phase_task(capex, 1).pk)
        phases = activity_by_type(self._report(), resco_phases()).phases
        self.assertEqual(phases, (('Design', 2, 2), ('Installation', 1, 2), (OTHER_PHASE, 1, 1)))


class ActivityByTypeTests(B2bFixture):

    def test_categories_add_up_to_type_totals_and_totals_to_site_actions(self):
        for project_type, codes in (('Residential', ('task_status_done', 'due_date_changed')),
                                    ('OPEX', ('design_qc_passed', 'dc_created', 'x_unmapped')),
                                    ('CAPEX', ('pm_assigned',))):
            site = self._site(project_type=project_type)
            for i, code in enumerate(codes):
                self._log(site, self.pm, ist(DAY, 9, i), code=code)
        self._site(status='Draft')
        report = self._report()
        result = activity_by_type(report, ())
        self.assertEqual(result.totals, {'Residential': 2, 'OPEX': 3, 'CAPEX': 1})
        self.assertEqual(sum(result.totals.values()),
                         sum(s.actions for s in report.active_sites.rows))
        for t in result.totals:
            self.assertEqual(sum(cells[t] for _, cells in result.categories), result.totals[t])
        self.assertEqual(result.other_codes, (('x_unmapped', 1),))
        self.assertEqual(result.top_kinds[0][2], 1)

    def test_a_draft_sites_actions_count_for_its_type(self):
        self._log(self._site(status='Draft'), self.designer, ist(DAY, 9), code='design_qc_passed')
        self.assertEqual(activity_by_type(self._report(), ()).totals['OPEX'], 1)

    def test_attendance_is_counted_apart_by_type(self):
        self._attend(self._site(), self.se, DAY, ist(DAY, 9))
        result = activity_by_type(self._report(), ())
        self.assertEqual(result.attendance_entries, {'Residential': 0, 'OPEX': 1, 'CAPEX': 0})
        self.assertEqual(sum(result.totals.values()), 0)

    def test_an_action_with_no_site_is_in_no_site_figure(self):
        # Edge case 5: it is in Active users, not in either site report.
        self._log(None, self.pm, ist(DAY, 9), code='design_boq_item_created')
        report = self._report()
        self.assertEqual(self._user(report, self.pm).actions_without_site, 1)
        self.assertEqual(sum(activity_by_type(report, ()).totals.values()), 0)
        self.assertEqual(tender_rows(report, site_roster(SAT)), ())
