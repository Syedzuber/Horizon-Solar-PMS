"""
PD-1 — the PMS Daily one-pager (pms_daily.py) and its command (send_pms_daily).

WHAT THIS PINS (each test fails if its rule is wrong)
    Approved figures  the kit's own 29 Nov JSON (docs/pms_daily/daily-2026-11-29.json)
                      run through sheet() prints exactly the approved PDF's figures: both
                      tenders' six tiles, the Mobilised-no-update codes, the people rows
                      and their What, the No use and no-task names (by full name), the
                      attendance rows, the two boxes
    Team              task holders, the assigned PM and anyone who recorded work on the
                      tender's sites are members (answer 2); QA/QC / coordinator rows are
                      no-task members; assigned_by alone is never a member (R2); Design
                      users are never on a tender team, only in the Design box
    Exclusion         an excluded person is named nowhere in the payload or the figures
                      (R3), yet their own update still makes a site "updated" (answer 9)
    site_breakdown    mobilised / active / active today / attendance come from it, asked at
                      23:59:59 IST of the report day; "+ crew at … (not active)"
    Boxes             DCs created, GRNs and design PM approvals are counted over all tenders
    Query budget      the same number of queries for one site and for seven
    Command           dry run writes the PNG and nothing else (no row, no upload, no send);
                      a re-run for the same day replaces the row; a paused event is
                      "skipped" with exit 0; a failed send exits non-zero; --date
                      overrides yesterday and refuses today, the future and a bad date
    Render            one PNG, 1240 px wide, never split

Run with:
    python manage.py test projects.tests_pms_daily --settings=solarpms.test_settings
"""
import io
import json
import tempfile
from datetime import date, datetime, time
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from .models import (ActivityLog, ContractorAttendance, NotificationEventSetting,
                     NotificationLog, PmsDailyReport, Program, Project, ProjectPhase,
                     SiteQaqcAssignment, SystemSettings, Task)
from .notify_admin import add_named_recipient
from .pms_daily import (PAGE_W, collect_pms_daily, default_report_day, render_pms_daily,
                        sheet)
from .site_breakdown import SiteBreakdown
from .tests_two_step_completion import _profile

KIT_JSON = Path(__file__).resolve().parent.parent / 'docs' / 'pms_daily' / 'daily-2026-11-29.json'
PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
DAY = date(2026, 11, 29)
EVENT = 'pms_daily_report'


def _ist(hour, minute=0, day=DAY):
    return timezone.make_aware(datetime.combine(day, time(hour, minute)))


def kit_payload():
    """The kit's 29 Nov JSON, as daily_query.py printed it, given what this build adds:
    a profile_id per person (the kit matches by name; one id per name across tenders, as
    the same person is on both) and the all-tenders counts (answer 10), zero that day."""
    payload = json.loads(KIT_JSON.read_text(encoding='utf-8'))
    ids = {}
    for rows in ([p for t in payload['main']['teams'].values() for p in t['people']]
                 + [a for rows in payload['assign'].values() for a in rows]):
        rows['profile_id'] = ids.setdefault(rows['name'], len(ids) + 1)
    payload['main']['all_tenders'] = {'dc_created': 0, 'grn_confirmed': 0,
                                      'design_pm_approved': 0}
    return payload


# ---------------------------------------------------------------------------
# The approved sheet
# ---------------------------------------------------------------------------

class ApprovedSheetTests(SimpleTestCase):
    """sheet() over the kit's own 29 Nov JSON prints the approved PDF's figures."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.fig = sheet(kit_payload())
        cls.delhi, cls.bhopal = cls.fig['tenders']

    def tiles(self, t):
        return ((t['used'], t['team']), (t['worked'], t['team']),
                (t['mobilised_updated'], t['mobilised']), (t['active_with_crew'], t['active']),
                t['crew'], (len(t['mobilised_no_update']), t['mobilised']))

    def test_header_and_tender_titles(self):
        self.assertEqual(self.fig['date_label'], 'Sun 29 Nov 2026')
        self.assertEqual([(t['place'], t['program'], t['total'], t['mobilised'], t['active'])
                          for t in self.fig['tenders']],
                         [('Delhi', 'IPGCL Green', 23, 15, 12), ('Bhopal', 'MPUVNL', 98, 19, 13)])

    def test_delhi_tiles(self):
        self.assertEqual(self.tiles(self.delhi), ((6, 18), (4, 18), (3, 15), (2, 12), 19, (12, 15)))
        self.assertEqual(self.delhi['crew_not_active'], ['1918', '2422'])
        self.assertEqual(self.delhi['mobilised_no_update'],
                         ['1902', '1904', '1905', '1908', '2209', '2213', '2402', '2404',
                          '2422', '2425', '2511', '2512'])

    def test_bhopal_tiles(self):
        self.assertEqual(self.tiles(self.bhopal), ((7, 11), (6, 11), (11, 19), (6, 13), 29, (8, 19)))
        self.assertEqual(self.bhopal['crew_not_active'], [])
        self.assertEqual(self.bhopal['mobilised_no_update'],
                         ['MB0100', 'MB0118', 'MB0127', 'MB0132', 'MB0137', 'MB0175',
                          'MB0204', 'MB0225'])

    def test_delhi_people_rows(self):
        self.assertEqual(
            [(p['name'], p['role'], p['status'], p['actions'], p['what'], p['sites'])
             for p in self.delhi['people']],
            [('Awdhesh Kumar', 'SE', 'Updated', 32, ['Checklist 28', 'Task file 4'], ['1918']),
             ('Arash DeepSingh', 'SE', 'Updated', 1, ['Task file 1'], ['2216']),
             ('Mehtab Ahmed', 'PM', 'Updated', 1, ['Task reassigned 1'], ['1918']),
             ('Mushtaq Ahmad', 'SE', 'Updated', 1, ['Task file 1'], ['2503']),
             ('Naresh Kumar', 'SE', 'Updated other tender', None, ['7 on other tender'], []),
             ('Goutam Dubey', 'SE', 'Opened only', None, [], [])])

    def test_bhopal_people_rows_and_the_plus_n(self):
        rows = {p['name']: p for p in self.bhopal['people']}
        self.assertEqual(list(rows), ['Yash Pathak', 'Nirankar Mishra', 'Naresh Kumar',
                                      'Anil Kumar', 'Ajay Singh', 'Gaurav Kumar',
                                      'Anurag Dwivedi'])
        nirankar = rows['Nirankar Mishra']
        self.assertEqual((nirankar['actions'], nirankar['what'], nirankar['sites'],
                          nirankar['more_sites']),
                         (9, ['Date change 7', 'Task rejected 2'],
                          ['MB0003', 'MB0005', 'MB0006', 'MB0097'], 5))
        self.assertEqual(rows['Yash Pathak']['what'], ['Checklist 10', 'Sent for approval 1'])

    def test_no_use_and_no_task_lines_by_name(self):
        self.assertEqual([(p['name'], p['role']) for p in self.delhi['no_use']],
                         [('Abhijeet Kumar', 'SE'), ('Avishek Sharma', 'SE'),
                          ('Mahesh Kumar', 'SCM'), ('Preetam Sain', 'SE'), ('Rohit Kumar', 'SE'),
                          ('Tarundeep Singh', 'SE'), ('Usman Wani', 'SE'), ('Vijay Pratap', 'SE')])
        self.assertEqual([(p['name'], p['role'], p['how']) for p in self.delhi['no_task']],
                         [('Akhil Sharma', 'PC', 'Coordinator'),
                          ('Koushik Chandra', 'PC', 'QA/QC'),
                          ('Narendra Singh', 'PC', 'Coordinator'), ('Praveen K', 'PM', 'QA/QC')])
        self.assertEqual([p['name'] for p in self.bhopal['no_use']],
                         ['Chandan Mishra', 'Mahesh Kumar'])
        self.assertEqual([p['name'] for p in self.bhopal['no_task']], ['Deepak Sen', 'Shubham Kumar'])

    def test_design_users_are_on_no_tender_line(self):
        design = {'Praveen Kethunia', 'Sudhanshu Rawat', 'Mahwar Nayeem', 'Priyanka Pundir',
                  'Anil Gupta', 'Suvajit Kanjilal', 'Praveen Kumar'}
        for t in self.fig['tenders']:
            named = {p['name'] for key in ('people', 'no_use', 'no_task') for p in t[key]}
            self.assertFalse(named & design, t['place'])

    def test_attendance_rows(self):
        a = self.delhi['attendance']
        self.assertEqual((a['sites'], a['crew'], a['open']), (4, 19, 2))
        self.assertEqual([(r['site'], r['contractor'], r['trade'], r['crew'], r['in'], r['out'],
                           r['pms_updated']) for r in a['rows']],
                         [('2503', 'Sucon', 'Civil', 1, '20:54', None, True),
                          ('2422', 'SOLEONE', 'Civil', 4, '08:30', '18:13', False),
                          ('2216', 'Aldex', 'Structure', 9, '10:30', '17:34', True),
                          ('1918', 'Sunexus', 'Structure', 5, '11:00', None, True)])
        b = self.bhopal['attendance']
        self.assertEqual((b['sites'], b['crew'], b['open']), (6, 29, 0))
        self.assertEqual([(r['site'], r['trade'], r['pms_updated']) for r in b['rows']],
                         [('MB0216', 'Structure', True), ('MB0175', 'Civil', False),
                          ('MB0166', 'Civil', True), ('MB0157', 'Structure', True),
                          ('MB0006', 'Structure', True), ('MB0003', 'Other', True)])

    def test_boxes(self):
        scm, design = self.fig['scm'], self.fig['design']
        self.assertEqual((scm['used'], scm['people'], scm['actions'], scm['dc_created'],
                          scm['grn_confirmed']), (0, 3, 0, 0, 0))
        self.assertEqual([n['name'] for n in scm['names']],
                         ['Ishmeet Singh', 'Mahesh Kumar', 'Subhash Rolaniya'])
        self.assertEqual((design['used'], design['people'], design['actions'],
                          design['design_pm_approved']), (1, 8, 0, 0))
        self.assertEqual(design['names'][0], {'name': 'Praveen Kethunia', 'used': True})

    def test_renders_one_png_1240_wide(self):
        from PIL import Image
        png = render_pms_daily(kit_payload())
        self.assertTrue(png.startswith(PNG_SIGNATURE))
        image = Image.open(io.BytesIO(png))
        self.assertEqual(image.width, PAGE_W)
        self.assertGreater(image.height, 1754)    # 29 Nov is taller than one A4 page: one tall image


# ---------------------------------------------------------------------------
# The collector over real rows
# ---------------------------------------------------------------------------

class DailyFixture(TestCase):
    """Two tenders named as TENDERS, a few sites and every kind of person."""

    @classmethod
    def setUpTestData(cls):
        cls.delhi = Program.objects.create(name='IPGCL Green', program_type='OPEX',
                                           client_name='C', status='Active',
                                           short_tender_code='PDG')
        cls.bhopal = Program.objects.create(name='MPUVNL', program_type='OPEX',
                                            client_name='C', status='Active',
                                            short_tender_code='PDB')
        cls.pm = _profile('pd_pm', 'PM')
        cls.se = _profile('pd_se', 'Site Engineer')             # holds a task on A
        cls.recorder = _profile('pd_rec', 'Site Engineer')      # no task; recorded work on A
        cls.idle = _profile('pd_idle', 'Site Engineer')         # holds a task; never used PMS
        cls.qa = _profile('pd_qa', 'Project Coordinator')       # QA/QC engineer on A, no task
        cls.assigner = _profile('pd_assigner', 'Admin')         # only ever assigned_by
        cls.designer = _profile('pd_designer', 'Design')        # holds a task on A
        cls.scm = _profile('pd_scm', 'SCM')
        cls.gone = _profile('pd_gone', 'Site Engineer')         # excluded (R3)
        cls.admin = _profile('pd_admin', 'Admin', email='admin@example.com')
        cls.a = cls._site('PDA', cls.delhi)
        cls.b = cls._site('PDB1', cls.bhopal)
        cls.phase = ProjectPhase.objects.create(project=cls.a, phase_name='Execution',
                                                phase_order=1)
        for order, person in enumerate((cls.se, cls.idle, cls.designer, cls.gone), start=1):
            Task.objects.create(phase=cls.phase, task_order=order, task_name=f'T{order}',
                                assigned_to=person)
        SiteQaqcAssignment.objects.create(project=cls.a, engineer=cls.qa, assigned_by=cls.assigner)
        SystemSettings.get().report_excluded_people.add(cls.gone)

    _seq = 0

    @classmethod
    def _site(cls, code, program, status='Active'):
        DailyFixture._seq += 1
        return Project.objects.create(
            project_id=f'PD-{DailyFixture._seq:03d}', site_code=code,
            customer_name=f'PD {code}', customer_phone='9876543210',
            site_address='1 PD Road', city='Delhi', project_type='OPEX', status=status,
            assigned_pm=cls.pm, program=program)

    def _log(self, site, code, actor, when=None):
        row = ActivityLog.objects.create(project=site, actor=actor, action=f'did {code}',
                                         action_code=code)
        ActivityLog.objects.filter(pk=row.pk).update(timestamp=when or _ist(11))
        return row


class TeamTests(DailyFixture):

    def setUp(self):
        self._log(self.a, 'task_file_uploaded', self.se)
        self._log(self.a, 'checklist_item_answered', self.recorder)
        self._log(None, 'site_drawing_opened', self.designer)
        self._log(self.a, 'task_file_uploaded', self.gone)
        self.payload = collect_pms_daily(DAY, [self.gone.pk])
        self.fig = sheet(self.payload)
        self.delhi = self.fig['tenders'][0]

    def names(self, *keys):
        return {p['name'] for key in keys for p in self.delhi[key]}

    def test_task_holders_assigned_pm_and_recorders_are_the_team(self):
        name = lambda p: p.user.get_full_name()  # noqa: E731
        self.assertEqual(self.names('people'), {name(self.se), name(self.recorder)})
        self.assertEqual(self.names('no_use'), {name(self.idle), name(self.pm)})
        self.assertEqual([(p['name'], p['how']) for p in self.delhi['no_task']],
                         [(name(self.qa), 'QA/QC')])
        self.assertEqual((self.delhi['used'], self.delhi['worked'], self.delhi['team']), (2, 2, 5))

    def test_assigned_by_alone_is_not_a_member(self):
        name = self.assigner.user.get_full_name()
        self.assertNotIn(name, self.names('people', 'no_use', 'no_task'))
        self.assertNotIn(name, [a['name'] for a in self.payload['assign']['IPGCL Green']])

    def test_design_users_are_only_in_the_design_box(self):
        name = self.designer.user.get_full_name()
        self.assertNotIn(name, self.names('people', 'no_use', 'no_task'))
        self.assertEqual(self.fig['design']['names'], [{'name': name, 'used': True}])

    def test_the_excluded_person_is_named_nowhere(self):
        name = self.gone.user.get_full_name()
        self.assertNotIn(name, json.dumps(self.payload))
        self.assertNotIn(name, json.dumps(self.fig))

    def test_the_excluded_persons_update_still_counts_for_the_site(self):
        # Only `gone` and the others logged on A; drop the others' rows and A is still
        # "active today" in site_breakdown's own figures (answer 9).
        ActivityLog.objects.exclude(actor=self.gone).delete()
        payload = collect_pms_daily(DAY, [self.gone.pk])
        self.assertEqual(payload['mob']['IPGCL Green']['result']['active_today_ids'], [self.a.pk])

    def test_what_uses_the_kit_labels(self):
        se = next(p for p in self.delhi['people'] if p['name'] == self.se.user.get_full_name())
        self.assertEqual((se['actions'], se['what'], se['sites']), (1, ['Task file 1'], ['PDA']))


class BreakdownSourceTests(DailyFixture):
    """Every site figure is site_breakdown()'s, asked at 23:59:59 IST of the report day."""

    def fake(self, sites, now):
        self.calls.append(now)
        pks = sorted(int(pk) for pk in sites)
        a = self.a.pk if self.a.pk in pks else None
        if a is None:
            return SiteBreakdown(tuple(pks), (), (), ())
        # A: mobilised, crew on site, not active, not updated.
        return SiteBreakdown((a,), (a,), (), (), attendance_today_ids=(a,))

    def setUp(self):
        self.calls = []
        with mock.patch('projects.pms_daily.site_breakdown', side_effect=self.fake):
            self.fig = sheet(collect_pms_daily(DAY, []))

    def test_asked_at_the_end_of_the_report_day(self):
        self.assertEqual(self.calls, [timezone.make_aware(datetime(2026, 11, 29, 23, 59, 59))] * 2)

    def test_figures_and_the_not_active_crew_note(self):
        delhi = self.fig['tenders'][0]
        self.assertEqual((delhi['mobilised'], delhi['active'], delhi['mobilised_updated'],
                          delhi['active_with_crew'], delhi['crew_not_active'],
                          delhi['mobilised_no_update']),
                         (1, 0, 0, 0, ['PDA'], ['PDA']))


class AllTendersBoxTests(DailyFixture):

    def test_counts_cover_every_tender_and_none(self):
        other = self._site('ELSE', None)
        self._log(other, 'dc_created', self.scm)
        self._log(self.b, 'grn_confirmed', self.se)
        self._log(self.a, 'design_pm_approved', self.pm)
        fig = sheet(collect_pms_daily(DAY, []))
        self.assertEqual((fig['scm']['dc_created'], fig['scm']['grn_confirmed'],
                          fig['design']['design_pm_approved'], fig['scm']['actions']), (1, 1, 1, 1))


class QueryBudgetTests(DailyFixture):

    def count(self):
        with CaptureQueriesContext(connection) as queries:
            collect_pms_daily(DAY, [self.gone.pk])
        return len(queries)

    def test_the_same_for_one_site_and_seven(self):
        self._log(self.a, 'task_file_uploaded', self.se)
        one = self.count()
        for n in range(6):
            site = self._site(f'PDX{n}', self.delhi if n % 2 else self.bhopal)
            phase = ProjectPhase.objects.create(project=site, phase_name='E', phase_order=1)
            Task.objects.create(phase=phase, task_order=1, task_name='T', assigned_to=self.se)
            self._log(site, 'checklist_item_answered', self.recorder)
            ContractorAttendance.objects.create(
                project=site, date=DAY, unlisted_contractor_name='Crew', trade='CIVIL',
                headcount=3, time_in=time(9), recorded_by=self.se)
        self.assertEqual(self.count(), one)
        self.assertEqual(one, 10)


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------

NOW = timezone.make_aware(datetime(2026, 11, 30, 9, 0))


class CommandTests(DailyFixture):

    def setUp(self):
        self._log(self.a, 'task_file_uploaded', self.se)
        self.dir = tempfile.mkdtemp()

    def call(self, *args):
        out = io.StringIO()
        with mock.patch('django.utils.timezone.now', return_value=NOW):
            call_command('send_pms_daily', *args, stdout=out)
        return out.getvalue()

    def name_admin(self):
        add_named_recipient(EVENT, self.admin, self.admin, 'PMS Daily to Admin first')

    def switch_on(self):
        NotificationEventSetting.objects.create(event_code=EVENT, channel='email',
                                                is_active=True, changed_by=self.admin,
                                                reason='switched on for the test')
        SystemSettings.objects.filter(pk=1).update(email_enabled=True)

    def test_default_day_is_yesterday_in_ist(self):
        self.assertEqual(default_report_day(date(2026, 11, 30)), DAY)
        self.name_admin()
        self.call()
        self.assertEqual(list(PmsDailyReport.objects.values_list('report_date', flat=True)), [DAY])

    def test_dry_run_writes_the_png_and_nothing_else(self):
        self.name_admin()
        with mock.patch('projects.management.commands.send_pms_daily.upload_snapshot_image') as up, \
                mock.patch('projects.management.commands.send_pms_daily.notify_now') as send:
            out = self.call('--date', '2026-11-29', '--dry-run', '--out-dir', self.dir)
        up.assert_not_called()
        send.assert_not_called()
        self.assertFalse(PmsDailyReport.objects.exists())
        self.assertFalse(NotificationLog.objects.exists())
        png = Path(self.dir) / 'pms-daily-2026-11-29.png'
        self.assertTrue(png.read_bytes().startswith(PNG_SIGNATURE))
        self.assertIn(str(png.resolve()), out)
        self.assertIn("'Daily site status as of Sun 29 Nov 2026 (full day). Figures are from "
                      "Horizon PMS.\\n- Thanks'", out)
        self.assertIn('Dry run: nothing uploaded, no row written, nothing sent.', out)

    def test_a_paused_event_is_skipped_with_exit_zero(self):
        self.name_admin()
        with mock.patch('projects.notifications._zeptomail_post') as post:
            out = self.call('--date', '2026-11-29')
        post.assert_not_called()
        self.assertIn('Email skipped', out)
        self.assertTrue(PmsDailyReport.objects.filter(report_date=DAY).exists())

    def test_an_empty_named_list_is_skipped(self):
        out = self.call('--date', '2026-11-29')
        self.assertIn('skipped: nobody to send to', out)

    def test_a_rerun_for_the_same_day_replaces_the_row(self):
        self.name_admin()
        self.call('--date', '2026-11-29')
        self._log(self.a, 'checklist_item_answered', self.recorder)
        out = self.call('--date', '2026-11-29')
        self.assertIn('Overwrote the PMS Daily row for 2026-11-29', out)
        self.assertEqual(PmsDailyReport.objects.count(), 1)
        people = PmsDailyReport.objects.get().payload['main']['teams']['IPGCL Green']['people']
        self.assertIn(self.recorder.user.get_full_name(), [p['name'] for p in people])

    def test_a_sent_email_carries_the_png(self):
        self.name_admin()
        self.switch_on()
        with mock.patch('projects.notifications._zeptomail_post', return_value=(True, '')) as post:
            out = self.call('--date', '2026-11-29')
        self.assertIn('Sent 1 email(s).', out)
        self.assertIn('pms-daily-2026-11-29.png', json.dumps(post.call_args, default=str))

    def test_a_failed_send_exits_non_zero(self):
        self.name_admin()
        self.switch_on()
        with mock.patch('projects.notifications._zeptomail_post',
                        return_value=(False, 'HTTP 500: boom')):
            with self.assertRaisesRegex(CommandError, 'failed: HTTP 500: boom'):
                self.call('--date', '2026-11-29')

    def test_date_is_checked(self):
        for bad, message in (('2026-11-30', 'not a finished day'),
                             ('2026-12-05', 'not a finished day'),
                             ('29-11-2026', 'not a YYYY-MM-DD date')):
            with self.subTest(bad=bad), self.assertRaisesRegex(CommandError, message):
                self.call('--date', bad)
        with self.assertRaisesRegex(CommandError, 'sends nothing'):
            self.call('--dry-run', '--to', 'pd_admin')
