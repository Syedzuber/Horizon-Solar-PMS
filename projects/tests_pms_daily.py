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
    Render            PNGs 1240 px wide, one per page (PD-4), a page never split further

PD-2 (rulings D1-D8, answers Q1-Q7, 3 Dec 2026)
    Delayed           equal to card_overdue_q() asked about the day AFTER the report day,
                      and to the Site Dashboard card on that day (Internal only; N/A,
                      mirrors, External, Done and Draft sites out); a task due on the
                      report day reads 1d; per-site count and oldest days; sort, the
                      20-site cap and "+N more"; a zero total draws the green chip
    Deliveries done   only kind `receipt` dated the report day on MOBILISED sites
                      (correction, import, another day, an unmobilised site out); full /
                      partial / rejected from the challan's status now; categories joined
                      with "+"; damaged n = new damage only
    Pending           DC_TO_CONFIRM_STATUSES on mobilised sites; overdue = expected date
                      before the report day, agreeing site by site with site_breakdown();
                      days from dc_date, floored at 0; longest first
    Old rows          a payload without 'lists' renders without the three lines
    Query budget      13, the same for one site and seven

PD-3 (rulings M1-M4, answers 1-2, 3 Dec 2026)
    Material          per component, mobilised sites only, out of the mobilised count; a
                      site counted once per component however many challans; a Rejected
                      challan counts with received > 0 and not with 0; zero and unconfirmed
                      lines never count; the components together are site_breakdown()'s
                      received set; the four components are the delivery mirror codes
    (+n)              only a site whose FIRST receipt of the component is the report day
                      (a top-up that day on a site that already had it is not new)
    Old rows          a PD-2 row (no 'material') renders without the line
    Query budget      14, the same for one site and seven

PD-4 (rulings P1-P7, answers 1-5, 29 Dec 2026)
    Pages             PAGES' order and split: Delhi (IPGCL Green, IPGCL Clean), Bhopal
                      (MPUVNL, the boxes, the footer); "Page n of 2" on each; the boxes
                      and the footer on page 2 only
    Per tender        a person on both Delhi tenders has each tender's own work and status;
                      IPGCL Clean's blocks count its own sites only
    Empty tender      no site in execution: heading and "No sites in execution", nothing
                      else, with its Draft total or with no such program at all
    Headline          by program name (two tenders are Delhi)
    Old rows          a payload without 'pages' draws as one image with its two tenders and
                      no page label, whatever PAGES says; a stored layout wins over PAGES
    Sending           two attachments and two WhatsApp messages in page order, same body; a
                      page that fails to upload does not stop the other
    Query budget      15 for the three tenders, the same for three sites and nine

Run with:
    python manage.py test projects.tests_pms_daily --settings=solarpms.test_settings
"""
import io
import json
import re
import tempfile
from datetime import date, datetime, time
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from .models import (DC_CATEGORY_TO_MIRROR_CODE, DESIGN_IN_DESIGN, GOODS_RECEIPT_CORRECTION, GOODS_RECEIPT_IMPORTED,
                     GOODS_RECEIPT_RECEIPT, ActivityLog, ContractorAttendance, DCLineItem,
                     DeliveryChallan, DesignAssignment, GoodsReceipt, GoodsReceiptLine,
                     NotificationEventSetting, NotificationLog, PmsDailyReport, Program,
                     Project, ProjectPhase, SiteQaqcAssignment, SystemSettings, Task)
from .notify_admin import add_named_recipient
from . import pms_daily
from .pms_daily import (DELAYED_SITES_SHOWN, NO_SITES, PAGE_W, collect_pms_daily, day_bounds,
                        MATERIAL_COMPONENTS, default_report_day, headline, list_lines,
                        render_pms_daily, sheet)
from .site_breakdown import SiteBreakdown, site_breakdown
from .site_dashboard import build_site_cards, card_overdue_q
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


def draw_pages(payload):
    """(PNGs, texts): render_pms_daily()'s images and, per image, every piece of text
    painted on it, in order. Measuring paints nothing, so each text is there once."""
    from PIL import ImageDraw
    texts = []
    page, text = pms_daily._render_page, ImageDraw.ImageDraw.text

    def new_page(blocks, fonts):
        texts.append([])
        return page(blocks, fonts)

    def record(draw, xy, words, *args, **kwargs):
        texts[-1].append(words)
        return text(draw, xy, words, *args, **kwargs)
    with mock.patch.object(pms_daily, '_render_page', side_effect=new_page), \
            mock.patch.object(ImageDraw.ImageDraw, 'text', autospec=True, side_effect=record):
        pngs = render_pms_daily(payload)
    return pngs, texts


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
        # A row stored before PD-4 (no 'pages'): one image, both tenders, no page label (P7).
        (png,), (texts,) = draw_pages(kit_payload())
        self.assertTrue(png.startswith(PNG_SIGNATURE))
        self.assertIn('Horizon Solar PMS · IST full day', texts)
        self.assertEqual([t for t in texts if t in ('IPGCL Green', 'IPGCL Clean', 'MPUVNL')],
                         ['IPGCL Green', 'MPUVNL'])
        self.assertTrue(any(t.startswith('Team = people') for t in texts))
        image = Image.open(io.BytesIO(png))
        self.assertEqual(image.width, PAGE_W)
        self.assertGreater(image.height, 1754)    # 29 Nov is taller than one A4 page: one tall image

    def test_a_row_stored_before_pd2_renders_without_the_three_lines(self):
        # The kit's JSON is a PD-1-shaped payload: no 'lists' (Q7: no false zeros).
        payload = kit_payload()
        self.assertNotIn('lists', payload)
        self.assertFalse(self.fig['has_lists'])
        for t in self.fig['tenders']:
            self.assertEqual((t['delayed'], t['deliveries'], t['pending'], t['material']),
                             (None, None, None, None))
            self.assertEqual(list_lines(t), [])
        drawn = []
        original = pms_daily._Flow.run

        def record(flow, text, *args, **kwargs):
            drawn.append(text)
            return original(flow, text, *args, **kwargs)
        with mock.patch.object(pms_daily._Flow, 'run', autospec=True, side_effect=record):
            png, = render_pms_daily(payload)
        self.assertTrue(png.startswith(PNG_SIGNATURE))
        self.assertFalse([t for t in drawn
                          if t.startswith(('Delayed', 'Deliveries', 'Material', 'Pending'))])


# ---------------------------------------------------------------------------
# The collector over real rows
# ---------------------------------------------------------------------------

class DailyFixture(TestCase):
    """PAGES' tenders by name (IPGCL Clean with no site yet), a few sites on the other two
    and every kind of person."""

    @classmethod
    def setUpTestData(cls):
        cls.delhi = Program.objects.create(name='IPGCL Green', program_type='OPEX',
                                           client_name='C', status='Active',
                                           short_tender_code='PDG')
        cls.clean = Program.objects.create(name='IPGCL Clean', program_type='OPEX',
                                           client_name='C', status='Active',
                                           short_tender_code='PDC')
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

    # PD-2 helpers -----------------------------------------------------------------

    _dc_seq = 0

    def _dc(self, site, status=DeliveryChallan.EXPECTED, dc_date=date(2026, 11, 1),
            expected=None):
        DailyFixture._dc_seq += 1
        return DeliveryChallan.objects.create(
            project=site, dc_number=f'DC{DailyFixture._dc_seq}', dc_date=dc_date,
            expected_delivery_date=expected, status=status, created_by=self.scm)

    def _mobilise(self, site):
        """site_breakdown's Mobilised: a challan that is not Rejected, design started."""
        DesignAssignment.objects.update_or_create(project=site,
                                                  defaults={'status': DESIGN_IN_DESIGN})
        return site

    def _receipt(self, challan, lines, kind=GOODS_RECEIPT_RECEIPT, day=DAY):
        """A goods receipt with one line per (category, damaged before, damaged after)."""
        receipt = GoodsReceipt.objects.create(
            challan=challan, kind=kind, receipt_date=day,
            recorded_by=None if kind == GOODS_RECEIPT_IMPORTED else self.se)
        for category, before, after in lines:
            line = DCLineItem.objects.create(challan=challan, boq_category=category,
                                             item_description='Item', ordered_quantity=10,
                                             received_quantity=10, damaged_quantity=after)
            GoodsReceiptLine.objects.create(
                receipt=receipt, dc_line=line, received_before=None if before is None else 5,
                received_after=10, damaged_before=before, damaged_after=after,
                item_description='Item', unit='Nos', ordered_quantity=10)
        return receipt

    def _task(self, site, due, **fields):
        phase = ProjectPhase.objects.get_or_create(project=site, phase_name='Late',
                                                   defaults={'phase_order': 9})[0]
        return Task.objects.create(phase=phase, task_order=Task.objects.count() + 1,
                                   task_name='Late task', due_date=due, **fields)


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
        self.assertEqual(self.calls, [timezone.make_aware(datetime(2026, 11, 29, 23, 59, 59))] * 3)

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

    def _pd2_rows(self, site):
        """Something for each PD-2 list on `site`, so all three queries run (an empty
        site list is answered by Django without a query)."""
        self._mobilise(site)
        self._receipt(self._dc(site, DeliveryChallan.PARTIALLY_RECEIVED), [('BOS', None, 0)])
        self._dc(site, expected=date(2026, 11, 20))
        self._task(site, date(2026, 11, 20), assigned_to=self.se)

    def test_the_same_for_three_sites_and_nine(self):
        self._log(self.a, 'task_file_uploaded', self.se)
        self._pd2_rows(self.a)
        # A site on IPGCL Clean, so its site_breakdown() runs too (none is asked nothing).
        self._pd2_rows(self._site('PDCL', self.clean))
        one = self.count()
        for n in range(6):
            site = self._site(f'PDX{n}', self.delhi if n % 2 else self.bhopal)
            phase = ProjectPhase.objects.create(project=site, phase_name='E', phase_order=1)
            Task.objects.create(phase=phase, task_order=1, task_name='T', assigned_to=self.se)
            self._log(site, 'checklist_item_answered', self.recorder)
            ContractorAttendance.objects.create(
                project=site, date=DAY, unlisted_contractor_name='Crew', trade='CIVIL',
                headcount=3, time_in=time(9), recorded_by=self.se)
            self._pd2_rows(site)
        self.assertEqual(self.count(), one)
        # PD-1's 10, plus PD-2's delayed tasks, receipts and pending challans, plus
        # PD-3's material received, plus PD-4's one site_breakdown() for the third tender.
        self.assertEqual(one, 15)
        lists = collect_pms_daily(DAY, [self.gone.pk])['lists']['tenders']
        self.assertEqual([len(lists[t]['receipts']) for t in ('IPGCL Green', 'IPGCL Clean', 'MPUVNL')],
                         [4, 1, 3])


# ---------------------------------------------------------------------------
# PD-2: delayed tasks, deliveries done, pending deliveries
# ---------------------------------------------------------------------------

AS_OF = date(2026, 11, 30)     # Q1(b): the day after the report day DAY


class DelayedTests(DailyFixture):

    def setUp(self):
        late = date(2026, 11, 20)
        self.counted = [self._task(self.a, late),                       # 10d
                        self._task(self.a, DAY),                        # due ON the report day: 1d
                        self._task(self.a, late, status=Task.BLOCKED),  # blocked is still late
                        self._task(self.b, date(2026, 11, 27))]         # 3d
        for fields in ({'status': Task.DONE}, {'is_not_applicable': True},
                       {'is_mirror': True}, {'task_type': Task.EXTERNAL}):
            self._task(self.a, late, **fields)
        self._task(self.a, AS_OF)                                       # not late yet
        self.draft = self._site('PDDRAFT', self.delhi, status='Draft')
        self._task(self.draft, late)                                    # Draft: not in execution (D2)
        self.payload = collect_pms_daily(DAY, [])
        self.fig = sheet(self.payload)
        self.delhi_t, _, self.bhopal_t = self.fig['tenders']

    def test_equal_to_card_overdue_q_the_day_after(self):
        self.assertEqual(self.payload['lists']['as_of'], AS_OF.isoformat())
        for site, t in ((self.a, self.delhi_t), (self.b, self.bhopal_t)):
            rule = Task.objects.filter(phase__project=site).filter(card_overdue_q(AS_OF)).count()
            self.assertEqual(t['delayed']['total'], rule)
        self.assertEqual((self.delhi_t['delayed']['total'], self.bhopal_t['delayed']['total']),
                         (3, 1))

    def test_equal_to_the_site_dashboard_when_the_report_arrives(self):
        cards = {c.id: c for c in build_site_cards(self.admin.user, today=AS_OF)}
        self.assertEqual(self.delhi_t['delayed']['total'], cards[self.a.pk].overdue)
        self.assertEqual(self.bhopal_t['delayed']['total'], cards[self.b.pk].overdue)

    def test_per_site_count_and_the_oldest_tasks_days(self):
        self.assertEqual(self.delhi_t['delayed']['sites'], [{'site': 'PDA', 'tasks': 3, 'days': 10}])
        self.assertEqual(self.bhopal_t['delayed']['sites'], [{'site': 'PDB1', 'tasks': 1, 'days': 3}])
        self.assertEqual(list_lines(self.delhi_t)[0], 'Delayed tasks · 3  PDA (3, 10d)')

    def test_a_task_due_on_the_report_day_reads_one_day(self):
        Task.objects.filter(pk__in=[t.pk for t in self.counted if t.pk != self.counted[1].pk]
                            ).update(status=Task.DONE)
        fig = sheet(collect_pms_daily(DAY, []))
        self.assertEqual(fig['tenders'][0]['delayed']['sites'], [{'site': 'PDA', 'tasks': 1, 'days': 1}])


class DelayedSortTests(SimpleTestCase):
    """Pure: sheet()'s ordering and cap over a stored block."""

    def test_sort_by_tasks_then_days_then_code_and_the_cap(self):
        block = [{'site': f'S{n:02d}', 'tasks': 1, 'oldest_due': '2026-11-25'} for n in range(23)]
        block += [{'site': 'BIG', 'tasks': 5, 'oldest_due': '2026-11-28'},
                  {'site': 'OLD', 'tasks': 5, 'oldest_due': '2026-11-01'},
                  {'site': 'S99', 'tasks': 1, 'oldest_due': '2026-10-01'}]
        d = pms_daily._delayed(block, AS_OF)
        self.assertEqual(d['total'], 5 + 5 + 24)
        self.assertEqual([s['site'] for s in d['sites'][:4]], ['OLD', 'BIG', 'S99', 'S00'])
        self.assertEqual(len(d['sites']), DELAYED_SITES_SHOWN)
        self.assertEqual((d['more_sites'], d['more_tasks']), (6, 6))
        t = {'delayed': d, 'deliveries': {'count': 0, 'rows': [], 'received': 0, 'mobilised': 0},
             'pending': {'count': 0, 'overdue': 0, 'rows': []}}
        self.assertTrue(list_lines(t)[0].endswith('S16 (1, 5d) +6 more sites (6 tasks)'))

    def test_zero_shows_a_green_zero(self):
        t = {'delayed': pms_daily._delayed([], AS_OF)}
        drawn = []
        original = pms_daily._Flow.run

        def record(flow, text, font, fill, background=None, **kwargs):
            drawn.append((text, fill, background))
            return original(flow, text, font, fill, background, **kwargs)
        from PIL import Image, ImageDraw
        with mock.patch.object(pms_daily._Flow, 'run', autospec=True, side_effect=record):
            pms_daily._delayed_line(t)(ImageDraw.Draw(Image.new('RGB', (1, 1))),
                                       pms_daily._Fonts(), 0, False)
        self.assertEqual(drawn, [('Delayed tasks · 0', pms_daily.GREEN, pms_daily.PALE_GREEN)])


class DeliveriesDoneTests(DailyFixture):

    def setUp(self):
        self._mobilise(self.a)
        self._mobilise(self.b)
        partial = self._dc(self.a, DeliveryChallan.PARTIALLY_RECEIVED)
        full = self._dc(self.a, DeliveryChallan.RECEIVED)
        rejected = self._dc(self.b, DeliveryChallan.REJECTED)
        self._dc(self.b)     # keeps B mobilised: a Rejected challan alone does not
        self._receipt(partial, [('Structure', None, 2)])                       # damaged 2
        # Two categories; damage 1 -> 3 (+2) and 4 -> 0 (a decrease adds nothing).
        self._receipt(full, [('BOS', 1, 3), ('Solar Modules', 4, 0)])
        self._receipt(rejected, [('Inverter', None, 0)])
        # Not counted: an SCM correction and an import the same day, a receipt the day
        # before, and a receipt on a site that is not mobilised.
        self._receipt(partial, [('Structure', 2, 2)], kind=GOODS_RECEIPT_CORRECTION)
        self._receipt(full, [('BOS', None, 0)], kind=GOODS_RECEIPT_IMPORTED)
        self._receipt(full, [('BOS', None, 0)], day=date(2026, 11, 28))
        unmobilised = self._site('PDNOMOB', self.delhi)
        self._receipt(self._dc(unmobilised, DeliveryChallan.RECEIVED), [('BOS', None, 0)])
        self.payload = collect_pms_daily(DAY, [])
        self.delhi_t, _, self.bhopal_t = sheet(self.payload)['tenders']

    def test_only_the_days_receipts_on_mobilised_sites(self):
        d = self.delhi_t['deliveries']
        self.assertEqual(d['count'], 2)
        self.assertEqual([(r['site'], r['categories'], r['state'], r['damaged']) for r in d['rows']],
                         [('PDA', 'Structure', 'partial', 2),
                          ('PDA', 'Solar Modules+BOS', 'full', 2)])

    def test_rejected_and_the_received_figure(self):
        d = self.bhopal_t['deliveries']
        self.assertEqual([(r['site'], r['state'], r['damaged']) for r in d['rows']],
                         [('PDB1', 'rejected', 0)])
        _, _, now = day_bounds(DAY)
        for site, t in ((self.a, self.delhi_t), (self.b, self.bhopal_t)):
            b = site_breakdown([site.pk], now)
            self.assertEqual((t['deliveries']['received'], t['deliveries']['mobilised']),
                             (b.received, b.mobilized))

    def test_the_text_marks_what_the_image_draws_red(self):
        dcs = [r['dc'] for r in self.delhi_t['deliveries']['rows']]
        self.assertEqual(list_lines(self.delhi_t)[1],
                         f'Deliveries done · 2  PDA (DC {dcs[0]}, Structure, partial, [damaged 2]) · '
                         f'PDA (DC {dcs[1]}, Solar Modules+BOS, full, [damaged 2]) · '
                         'material received 1/1')
        self.assertIn('[rejected]', list_lines(self.bhopal_t)[1])


class PendingDeliveriesTests(DailyFixture):

    def setUp(self):
        self._mobilise(self.a)
        self.late = self._dc(self.a, dc_date=date(2026, 11, 1), expected=date(2026, 11, 28))
        self.today = self._dc(self.a, DeliveryChallan.PARTIALLY_RECEIVED,
                              dc_date=date(2026, 11, 20), expected=DAY)   # due today: not overdue
        self.no_date = self._dc(self.a, dc_date=date(2026, 11, 25))       # no expected date
        self.future = self._dc(self.a, dc_date=date(2026, 12, 1))         # dated after the day: 0
        self._dc(self.a, DeliveryChallan.RECEIVED)                         # closed
        self._dc(self.a, DeliveryChallan.REJECTED)                         # closed
        unmobilised = self._site('PDNOMOB', self.delhi)
        self._dc(unmobilised, expected=date(2026, 11, 1))                  # not mobilised
        self.delhi_t = sheet(collect_pms_daily(DAY, []))['tenders'][0]

    def test_to_confirm_statuses_on_mobilised_sites_longest_first(self):
        p = self.delhi_t['pending']
        self.assertEqual((p['count'], p['overdue']), (4, 1))
        self.assertEqual([(r['dc'], r['dc_dated'], r['days'], r['overdue']) for r in p['rows']],
                         [(self.late.dc_number, '01 Nov', 28, True),
                          (self.today.dc_number, '20 Nov', 9, False),
                          (self.no_date.dc_number, '25 Nov', 4, False),
                          (self.future.dc_number, '01 Dec', 0, False)])
        # [3]: PD-3's material line sits between Deliveries done and Pending (M1).
        self.assertTrue(list_lines(self.delhi_t)[3].startswith(
            f'Pending deliveries · 4 (1 overdue)  PDA (DC {self.late.dc_number}, DC dated 01 Nov, '
            '28 days) [overdue] · '))

    def test_agrees_with_site_breakdown_site_by_site(self):
        _, _, now = day_bounds(DAY)
        b = site_breakdown([self.a.pk], now)
        p = self.delhi_t['pending']
        self.assertEqual(dict(b.dcs_to_confirm_by_site), {self.a.pk: p['count']})
        self.assertEqual(dict(b.dcs_overdue_by_site), {self.a.pk: p['overdue']})


# ---------------------------------------------------------------------------
# PD-3: material received by component
# ---------------------------------------------------------------------------

class MaterialReceivedTests(DailyFixture):

    def _line(self, challan, category, received, on=DAY):
        """A DC line with `received` on it now and, when something arrived, one SE
        receipt dated `on` recording it; received=None is a line not yet confirmed."""
        line = DCLineItem.objects.create(challan=challan, boq_category=category,
                                         item_description='Item', ordered_quantity=10,
                                         received_quantity=received)
        if received is not None and on is not None:
            receipt = GoodsReceipt.objects.create(challan=challan, kind=GOODS_RECEIPT_RECEIPT,
                                                  receipt_date=on, recorded_by=self.se)
            GoodsReceiptLine.objects.create(
                receipt=receipt, dc_line=line, received_before=None, received_after=received,
                damaged_before=None, damaged_after=0, item_description='Item', unit='Nos',
                ordered_quantity=10)
        return line

    def setUp(self):
        self.c = self._site('PDC', self.delhi)
        self.d = self._site('PDD', self.delhi)
        for site in (self.a, self.b, self.c, self.d):
            self._mobilise(site)
        # A: Structure on two challans, first received 20 Nov, topped up on the report
        # day: counted once, and not new (M3: a first receipt, not any receipt).
        self._line(self._dc(self.a, DeliveryChallan.RECEIVED), 'Structure', 10,
                   on=date(2026, 11, 20))
        self._line(self._dc(self.a, DeliveryChallan.PARTIALLY_RECEIVED), 'Structure', 4)
        # C: Structure first received ON the report day (+1); Inverter on a REJECTED
        # challan with 3 received, which counts (answer 1).
        self._line(self._dc(self.c, DeliveryChallan.RECEIVED), 'Structure', 10)
        self._line(self._dc(self.c, DeliveryChallan.REJECTED), 'Inverter', 3,
                   on=date(2026, 11, 25))
        # D: a Rejected challan with 0 received, a zero line and an unconfirmed line:
        # none counts.
        self._line(self._dc(self.d, DeliveryChallan.REJECTED), 'Inverter', 0)
        expected = self._dc(self.d)
        self._line(expected, 'Solar Modules', 0)
        self._line(expected, 'BOS', None)
        # Not mobilised (no design started): its material is in no count.
        self._line(self._dc(self._site('PDNOMOB', self.delhi), DeliveryChallan.RECEIVED),
                   'Solar Modules', 10)
        # B (Bhopal): BOS received the day before; Solar Modules received with no receipt
        # history at all (counted, never new).
        self._line(self._dc(self.b, DeliveryChallan.RECEIVED), 'BOS', 10, on=date(2026, 11, 28))
        self._line(self._dc(self.b, DeliveryChallan.RECEIVED), 'Solar Modules', 4, on=None)
        self.payload = collect_pms_daily(DAY, [])
        self.delhi_t, _, self.bhopal_t = sheet(self.payload)['tenders']

    def figures(self, t):
        return [(m['label'], m['received'], m['mobilised'], m['new']) for m in t['material']]

    def test_per_component_on_mobilised_sites_only(self):
        self.assertEqual(self.figures(self.delhi_t),
                         [('Structure', 2, 3, 1), ('Inverter', 1, 3, 0),
                          ('Solar panels', 0, 3, 0), ('BOS', 0, 3, 0)])
        self.assertEqual(self.figures(self.bhopal_t),
                         [('Structure', 0, 1, 0), ('Inverter', 0, 1, 0),
                          ('Solar panels', 1, 1, 0), ('BOS', 1, 1, 0)])

    def test_a_site_is_counted_once_per_component(self):
        rows = self.payload['lists']['tenders']['IPGCL Green']['material']
        self.assertEqual(sorted((r['site'], r['component'], r['first']) for r in rows),
                         [('PDA', 'DELIVERY_MMS', '2026-11-20'),
                          ('PDC', 'DELIVERY_INVERTERS', '2026-11-25'),
                          ('PDC', 'DELIVERY_MMS', DAY.isoformat())])

    def test_rejected_counts_with_received_and_not_with_zero(self):
        inverter = {r['site'] for r in self.payload['lists']['tenders']['IPGCL Green']['material']
                    if r['component'] == 'DELIVERY_INVERTERS'}
        self.assertEqual(inverter, {'PDC'})     # C (Rejected, 3) in; D (Rejected, 0) out

    def test_the_components_together_are_site_breakdowns_received_set(self):
        # The copy of first_component_received() agrees with site_breakdown()'s own copy.
        _, _, now = day_bounds(DAY)
        for t, sites in (('IPGCL Green', [self.a, self.c, self.d]), ('MPUVNL', [self.b])):
            b = site_breakdown([s.pk for s in sites], now)
            got = {r['site'] for r in self.payload['lists']['tenders'][t]['material']}
            self.assertEqual(got, {s.site_code for s in sites if s.pk in b.received_ids})
            self.assertEqual(len(got), b.received)

    def test_the_four_components_are_the_delivery_mirrors(self):
        self.assertEqual({code for code, _ in MATERIAL_COMPONENTS},
                         set(DC_CATEGORY_TO_MIRROR_CODE.values()))

    def test_the_line_follows_deliveries_done(self):
        lines = list_lines(self.delhi_t)
        self.assertTrue(lines[1].startswith('Deliveries done'))
        self.assertEqual(lines[2], 'Material received · Structure 2/3 (+1) · Inverter 1/3 · '
                                   'Solar panels 0/3 · BOS 0/3')
        self.assertTrue(lines[3].startswith('Pending deliveries'))
        self.assertEqual(list_lines(self.bhopal_t)[2], 'Material received · Structure 0/1 · '
                                                       'Inverter 0/1 · Solar panels 1/1 · BOS 1/1')

    def test_the_image_draws_the_line_and_the_plus_n_in_green(self):
        drawn = []
        original = pms_daily._Flow.run

        def record(flow, text, font, fill, background=None, **kwargs):
            drawn.append((text, fill))
            return original(flow, text, font, fill, background, **kwargs)
        with mock.patch.object(pms_daily._Flow, 'run', autospec=True, side_effect=record):
            pngs = render_pms_daily(self.payload)
        self.assertEqual([p[:8] for p in pngs], [PNG_SIGNATURE] * 2)
        texts = [text for text, _ in drawn]
        self.assertIn('Material received', texts)
        self.assertIn(('(+1) ·', pms_daily.GREEN), drawn)
        self.assertIn('BOS 1/1', texts)     # Bhopal's last item, no separator after it

    def test_a_row_stored_before_pd3_renders_without_the_line(self):
        for block in self.payload['lists']['tenders'].values():
            del block['material']
        fig = sheet(self.payload)
        for t in fig['tenders']:
            self.assertIsNone(t['material'])
            self.assertEqual([line.split(' ·')[0] for line in list_lines(t)],
                             ['Delayed tasks', 'Deliveries done', 'Pending deliveries'])
        drawn = []
        original = pms_daily._Flow.run

        def record(flow, text, *args, **kwargs):
            drawn.append(text)
            return original(flow, text, *args, **kwargs)
        with mock.patch.object(pms_daily._Flow, 'run', autospec=True, side_effect=record):
            render_pms_daily(self.payload)
        self.assertNotIn('Material received', drawn)
        self.assertIn('Deliveries done · 0', drawn)


# ---------------------------------------------------------------------------
# PD-4: IPGCL Clean, and two pages
# ---------------------------------------------------------------------------

PROGRAMS = ('IPGCL Green', 'IPGCL Clean', 'MPUVNL')


class PagesTests(DailyFixture):

    def setUp(self):
        # IPGCL Clean: one site in execution, mobilised, with a delayed task, a receipt
        # and a crew; the recorder worked on it and on IPGCL Green, the task holder `se`
        # holds a task on both and worked on Green only.
        self.c = self._mobilise(self._site('PDCL', self.clean))
        self._task(self.c, date(2026, 11, 20), assigned_to=self.se)
        self._receipt(self._dc(self.c, DeliveryChallan.RECEIVED), [('Structure', None, 0)])
        ContractorAttendance.objects.create(
            project=self.c, date=DAY, unlisted_contractor_name='Crew', trade='CIVIL',
            headcount=4, time_in=time(9), recorded_by=self.se)
        self._log(self.a, 'task_file_uploaded', self.se)
        self._log(self.a, 'task_file_uploaded', self.recorder)
        for _ in range(2):
            self._log(self.c, 'checklist_item_answered', self.recorder)
        self.payload = collect_pms_daily(DAY, [self.gone.pk])
        self.fig = sheet(self.payload)

    def test_the_constants_order_and_page_split(self):
        self.assertEqual([(t['page'], t['place'], t['program']) for t in self.fig['tenders']],
                         [(1, 'Delhi', 'IPGCL Green'), (1, 'Delhi', 'IPGCL Clean'),
                          (2, 'Bhopal', 'MPUVNL')])
        pngs, (one, two) = draw_pages(self.payload)
        self.assertEqual([p[:8] for p in pngs], [PNG_SIGNATURE] * 2)
        self.assertEqual([t for t in one if t in PROGRAMS + ('Delhi · ', 'Bhopal · ')],
                         ['Delhi · ', 'IPGCL Green', 'Delhi · ', 'IPGCL Clean'])
        self.assertEqual([t for t in two if t in PROGRAMS + ('Delhi · ', 'Bhopal · ')],
                         ['Bhopal · ', 'MPUVNL'])

    def test_each_page_is_1240_wide(self):
        from PIL import Image
        for png in render_pms_daily(self.payload):
            self.assertEqual(Image.open(io.BytesIO(png)).width, PAGE_W)

    def test_date_and_page_label_on_each_page(self):
        _, pages = draw_pages(self.payload)
        for number, texts in enumerate(pages, start=1):
            self.assertIn('PMS Daily · Sun 29 Nov 2026', texts)
            self.assertIn(f'Horizon Solar PMS · IST full day · Page {number} of 2', texts)

    def test_the_boxes_and_the_footer_are_on_page_two_only(self):
        _, (one, two) = draw_pages(self.payload)
        for start in ('Procurement (SCM) · all tenders', 'Design · all tenders',
                      'Team = people with tasks'):
            self.assertFalse([t for t in one if t.startswith(start)], start)
            self.assertEqual(len([t for t in two if t.startswith(start)]), 1, start)

    def test_a_person_on_both_delhi_tenders_has_each_tenders_own_status(self):
        rows = [{p['name']: (p['status'], p['actions'], p['what'], p['sites'])
                 for p in t['people']} for t in self.fig['tenders'][:2]]
        recorder, se = (p.user.get_full_name() for p in (self.recorder, self.se))
        self.assertEqual(rows[0][recorder], ('Updated', 1, ['Task file 1'], ['PDA']))
        self.assertEqual(rows[1][recorder], ('Updated', 2, ['Checklist 2'], ['PDCL']))
        self.assertEqual(rows[0][se], ('Updated', 1, ['Task file 1'], ['PDA']))
        self.assertEqual(rows[1][se],
                         ('Updated other tender', None, ['1 on other tender'], []))

    def test_every_block_is_from_the_tenders_own_sites(self):
        green, clean, _ = self.fig['tenders']
        self.assertEqual((clean['total'], clean['mobilised'], clean['mobilised_updated'],
                          clean['crew']), (1, 1, 1, 4))
        self.assertEqual(clean['delayed']['sites'], [{'site': 'PDCL', 'tasks': 1, 'days': 10}])
        self.assertEqual([r['site'] for r in clean['deliveries']['rows']], ['PDCL'])
        self.assertEqual([r['site'] for r in clean['attendance']['rows']], ['PDCL'])
        self.assertEqual([m['received'] for m in clean['material']], [1, 0, 0, 0])
        self.assertEqual((green['mobilised'], green['crew'], green['delayed']['total'],
                          green['deliveries']['count']), (0, 0, 0, 0))

    def test_the_headline_names_programs(self):
        self.assertEqual(headline(self.fig),
                         'IPGCL Green 0/0 mobilised sites updated · IPGCL Clean 1/1 mobilised '
                         'sites updated · MPUVNL 0/0 mobilised sites updated')

    def test_a_stored_layout_wins_over_the_constant(self):
        stored = json.loads(json.dumps(self.payload))
        with mock.patch.object(pms_daily, 'PAGES', (('Bhopal', ('MPUVNL',)),)):
            self.assertEqual(sheet(stored), self.fig)

    def test_a_row_stored_before_pd4_is_one_image_with_its_two_tenders(self):
        old = json.loads(json.dumps(self.payload))
        del old['pages']
        for block in (old['main']['teams'], old['main']['attendance'], old['assign'],
                      old['mob'], old['lists']['tenders']):
            del block['IPGCL Clean']
        pngs, texts = draw_pages(old)
        self.assertEqual(len(pngs), 1)
        self.assertEqual([t for t in texts[0] if t in PROGRAMS], ['IPGCL Green', 'MPUVNL'])
        self.assertIn('Horizon Solar PMS · IST full day', texts[0])      # no page label
        self.assertTrue([t for t in texts[0] if t.startswith('Team = people')])


class EmptyTenderTests(DailyFixture):
    """P6: a tender with no site in execution is one line under its heading."""

    def clean_texts(self):
        payload = collect_pms_daily(DAY, [])
        _, (one, _) = draw_pages(payload)
        return payload, one[one.index('IPGCL Clean') + 1:]

    def test_draft_sites_only_keeps_the_total(self):
        site = self._site('PDDR', self.clean, status='Draft')
        self._log(site, 'task_file_uploaded', self.se)      # work on a Draft is not drawn
        payload, texts = self.clean_texts()
        self.assertEqual(texts, ['Total 1 · Mobilised 0 · Active (civil started) 0', NO_SITES])
        self.assertIn('IPGCL Clean no sites in execution', headline(sheet(payload)))

    def test_a_misnamed_program_shows_a_zero_total(self):
        Program.objects.filter(pk=self.clean.pk).update(name='IPGCL Cleen')
        self._site('PDMIS', self.clean)
        _, texts = self.clean_texts()
        self.assertEqual(texts, ['Total 0 · Mobilised 0 · Active (civil started) 0', NO_SITES])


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

    def test_dry_run_writes_the_two_pngs_and_nothing_else(self):
        self.name_admin()
        with mock.patch('projects.management.commands.send_pms_daily.upload_snapshot_image') as up, \
                mock.patch('projects.management.commands.send_pms_daily.notify_now') as send:
            out = self.call('--date', '2026-11-29', '--dry-run', '--out-dir', self.dir)
        up.assert_not_called()
        send.assert_not_called()
        self.assertFalse(PmsDailyReport.objects.exists())
        self.assertFalse(NotificationLog.objects.exists())
        self.assertEqual(sorted(p.name for p in Path(self.dir).iterdir()),
                         ['pms-daily-2026-11-29-1.png', 'pms-daily-2026-11-29-2.png'])
        for page in (1, 2):
            png = Path(self.dir) / f'pms-daily-2026-11-29-{page}.png'
            self.assertTrue(png.read_bytes().startswith(PNG_SIGNATURE))
            self.assertIn(str(png.resolve()), out)
        self.assertLess(out.index('--- Page 1 of 2 ---'), out.index('--- Page 2 of 2 ---'))
        self.assertIn(f'Delhi · IPGCL Clean: Total 0 · Mobilised 0 · Active (civil started) 0\n'
                      f'  {NO_SITES}\n', out)
        self.assertIn('2 message(s) per recipient', out)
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

    def test_a_sent_email_carries_both_pngs_in_page_order(self):
        self.name_admin()
        self.switch_on()
        with mock.patch('projects.notifications._zeptomail_post', return_value=(True, '')) as post:
            out = self.call('--date', '2026-11-29')
        self.assertIn('Sent 1 email(s).', out)
        sent = json.dumps(post.call_args, default=str)
        self.assertEqual(re.findall(r'pms-daily-2026-11-29-\d\.png', sent),
                         ['pms-daily-2026-11-29-1.png', 'pms-daily-2026-11-29-2.png'])

    def whatsapp_run(self, failed_page=None):
        """A run with WhatsApp on and storage and Interakt faked: (output or the error's
        text, the payloads posted to Interakt, the uploaded (path, content) pairs)."""
        self.name_admin()
        type(self.admin).objects.filter(pk=self.admin.pk).update(phone_number='9876500001')
        NotificationEventSetting.objects.create(event_code=EVENT, channel='whatsapp',
                                                is_active=True, changed_by=self.admin,
                                                reason='switched on for the test')
        SystemSettings.objects.filter(pk=1).update(whatsapp_enabled=True)
        uploads, posts = [], []

        def upload(path, content):
            uploads.append((path, content))
            if path.endswith(f'-{failed_page}.png'):
                return {'path': path, 'url': None, 'error': 'HTTP 500'}
            return {'path': path, 'url': f'https://files.example/{path}', 'error': ''}

        def post(url, headers=None, json=None, timeout=None):
            posts.append(json)
            return mock.Mock(status_code=200, ok=True, text='{"result": true}',
                             json=lambda: {'result': True, 'id': 'm1'})
        with override_settings(INTERAKT_API_KEY='test-key'), \
                mock.patch('projects.management.commands.send_pms_daily.upload_snapshot_image',
                           side_effect=upload), \
                mock.patch('projects.notifications.requests.post', side_effect=post):
            try:
                out = self.call('--date', '2026-11-29')
            except CommandError as exc:
                out = str(exc)
        return out, posts, uploads

    def test_whatsapp_sends_one_message_per_page_in_order_with_the_same_text(self):
        out, posts, uploads = self.whatsapp_run()
        self.assertIn('Sent 2 WhatsApp message(s).', out)
        stem = 'pms-daily/2026-11-29/pms-daily-2026-11-29-20261130-090000'
        self.assertEqual([path for path, _ in uploads], [f'{stem}-1.png', f'{stem}-2.png'])
        self.assertNotEqual(uploads[0][1], uploads[1][1])
        self.assertEqual([p['template']['headerValues'] for p in posts],
                         [[f'https://files.example/{stem}-1.png'],
                          [f'https://files.example/{stem}-2.png']])
        self.assertEqual([p['template']['bodyValues'] for p in posts],
                         [['Sun 29 Nov 2026 (full day)']] * 2)

    def test_a_page_that_fails_to_upload_does_not_stop_the_other(self):
        out, posts, _ = self.whatsapp_run(failed_page=1)
        self.assertIn('1 of 3 send(s) failed', out)      # the third row: email, paused
        self.assertIn('image not uploaded: HTTP 500', out)
        self.assertEqual(len(posts), 1)
        self.assertTrue(posts[0]['template']['headerValues'][0].endswith('-2.png'))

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
