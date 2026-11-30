"""DW-10 — tender and status filters on the designer's site lists.

The Design dashboard (dashboard_design) and My design sites (design_my_sites) get a tender
row, a status row and a Site ID search, filtered in the page by site_list_filter.js.

WHAT IS PINNED HERE
-------------------
  (a) Every DesignAssignment status files into exactly one of the six groups, and the
      rulings behind the table (Zuber, DW-10 pre-flight Q1-Q4) hold. A status added to
      DESIGN_ASSIGNMENT_STATUS_CHOICES without a group fails here.
  (b) The `arka_submitted` split: Arka before the verdict, Design once approved, on both
      pages, and the badge wording that goes with it (Q9).
  (c) Both pages render the bar with the right tenders, counts and row attributes; "Open"
      is every group but Done; status counts follow the chosen tender; a site with no
      tender and a Residential row do not break the page; no OPEX row means no bar.
  (d) The address pre-selects the buttons server-side; a tampered address is dropped.
  (e) Which sites each role sees is unchanged (designer, QC, Head).
  (f) Query counts: +0 on the dashboard; +1 on My design sites only when an
      Arka-submitted site is listed. The pinned numbers are the baseline measured on
      60bb150 (before DW-10) with this same fixture: dashboard 36/99 (35/95 without an
      Arka-submitted site), My design sites 21/66 (both mixes).

The script's behaviour in the browser (clicks, counts, address, narrow screens) is not
reachable from the Django test client; it was checked in headless Chrome for the DW-10
report.
"""
import re
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .design_metrics import (
    SITE_LIST_GROUP_BY_STATUS, SITE_LIST_GROUPS, SITE_LIST_OPEN, SITE_LIST_OPEN_GROUPS,
    site_list_group,
)
from .models import (
    ArkaSubmission, DesignAssignment, DesignAttempt, DueDateCommitment, Program, Project,
    ProjectPhase, Task, DESIGN_ASSIGNMENT_STATUS_CHOICES,
)
from .site_list_filter import SITE_LIST_Q_MAX

GROUP_KEYS = [key for key, _ in SITE_LIST_GROUPS]


def _profile(username, **flags):
    """A post_save signal auto-creates the UserProfile; fetch and set, never create."""
    user = User.objects.create_user(username=username, password='x', first_name=username)
    profile = user.profile
    profile.role = 'Design'
    profile.is_active = True
    for field, value in flags.items():
        setattr(profile, field, value)
    profile.save()
    return profile


def _client(profile):
    client = Client(SERVER_NAME='localhost')
    client.force_login(profile.user)
    return client


def _rows(html):
    """{site code: (tender, group)} from the rendered row attributes."""
    return {m.group(3).upper(): (m.group(1), m.group(2)) for m in re.finditer(
        r'data-site-row data-tender="([^"]*)" data-group="([^"]*)"\s+data-search="([^"]*)"',
        html)}


# ---------------------------------------------------------------------------
# (a) The status table
# ---------------------------------------------------------------------------

class StatusGroupTableTests(TestCase):

    def test_every_status_maps_to_exactly_one_group(self):
        statuses = [value for value, _ in DESIGN_ASSIGNMENT_STATUS_CHOICES]
        # A dict gives each status one value; these two checks make it EXACTLY the
        # statuses that exist, each filed under one of the six real groups.
        self.assertEqual(set(SITE_LIST_GROUP_BY_STATUS), set(statuses),
                         'every design status needs exactly one status-button group')
        for status in statuses:
            with self.subTest(status=status):
                self.assertIn(SITE_LIST_GROUP_BY_STATUS[status], GROUP_KEYS)
                self.assertIn(site_list_group(status, False), GROUP_KEYS)
                self.assertIn(site_list_group(status, True), GROUP_KEYS)

    def test_open_is_derived_not_a_group(self):
        self.assertNotIn(SITE_LIST_OPEN, GROUP_KEYS)
        self.assertEqual(SITE_LIST_OPEN_GROUPS, set(GROUP_KEYS) - {'done'})
        self.assertEqual(GROUP_KEYS,
                         ['arka', 'design', 'in_qc', 'awaiting_head', 'done', 'on_hold'])

    def test_the_rulings(self):
        self.assertEqual(SITE_LIST_GROUP_BY_STATUS, {
            'awaiting_survey': 'design', 'awaiting_allocation': 'design',      # Q2
            'allocated': 'design', 'due_date_proposed': 'design',              # Q2
            'in_design': 'design',
            'arka_submitted': 'arka', 'awaiting_head_arka': 'arka',            # Q3
            'arka_rejected': 'arka',
            'artifacts_uploaded': 'in_qc', 'in_qc': 'in_qc',
            'awaiting_head_qc': 'awaiting_head', 'pm_rejected': 'awaiting_head',  # Q4
            'qc_failed': 'design',                                             # Q3
            'awaiting_pm_approval': 'done', 'released': 'done',
            'survey_returned': 'on_hold',                                      # Q1
        })

    def test_arka_submitted_splits_on_the_verdict_only(self):
        self.assertEqual(site_list_group('arka_submitted', False), 'arka')
        self.assertEqual(site_list_group('arka_submitted', True), 'design')
        # The verdict changes nothing at any other status.
        for status in SITE_LIST_GROUP_BY_STATUS:
            if status != 'arka_submitted':
                self.assertEqual(site_list_group(status, True), site_list_group(status, False))


# ---------------------------------------------------------------------------
# (b)-(e) The two pages
# ---------------------------------------------------------------------------

class SiteListPagesTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.head = _profile('dw10_head', is_design_head=True)
        cls.qc = _profile('dw10_qc', is_design_qc=True)
        cls.designer = _profile('dw10_des')
        cls.nobody = _profile('dw10_none')
        cls.res_only = _profile('dw10_res')
        cls.jk = Program.objects.create(name='JAKEDA', program_type='OPEX', client_name='JAKEDA',
                                        status='Active', short_tender_code='JK')
        cls.mp = Program.objects.create(name='MPUVNL', program_type='OPEX', client_name='MPUVNL',
                                        status='Active', short_tender_code='MPUVL')
        # code: (tender, status, arka verdict or None)
        cls.layout = {
            'JK0001': (cls.jk, 'in_design', None),
            'JK0002': (cls.jk, 'arka_submitted', 'pending'),
            'JK0003': (cls.jk, 'arka_submitted', 'approved'),
            'JK0004': (cls.jk, 'released', None),
            'MB0001': (cls.mp, 'in_qc', None),
            'MB0002': (cls.mp, 'awaiting_head_qc', None),
            'MB0003': (cls.mp, 'awaiting_pm_approval', None),
            'MB0004': (cls.mp, 'survey_returned', None),
            'NT0001': (None, 'arka_rejected', None),   # an OPEX site with no tender
        }
        for code, (program, status, verdict) in cls.layout.items():
            cls._site(code, program, status, verdict)
        cls.residential = Project.objects.create(
            project_id='RES001', customer_name='Res', customer_phone='9876543210',
            site_address='x', city='Delhi', project_type='Residential', status='Active',
            assigned_design=cls.designer)
        Project.objects.create(
            project_id='RES002', customer_name='Res', customer_phone='9876543210',
            site_address='x', city='Delhi', project_type='Residential', status='Active',
            assigned_design=cls.res_only)
        # The QC reviewer reaches one site through a task, as on production (P2).
        phase = ProjectPhase.objects.create(project=Project.objects.get(project_id='MB0001'),
                                            phase_name='Design', phase_order=1)
        Task.objects.create(phase=phase, task_name='Review', task_order=1,
                            assigned_role=Task.DESIGN, assigned_to=cls.qc)

    @classmethod
    def _site(cls, code, program, status, verdict):
        site = Project.objects.create(
            project_id=code, customer_name='C', customer_phone='9876543210', site_address='x',
            city='Delhi', project_type='OPEX', program=program, site_code=code,
            dc_capacity_kw=Decimal('100'), status='Draft', assigned_design=cls.designer)
        assignment = DesignAssignment.objects.create(
            project=site, status=status, assigned_to=cls.designer, current_attempt_number=1,
            survey_file_bucket='b', survey_file_path=f'{code}/s.pdf')
        attempt = DesignAttempt.objects.create(assignment=assignment, attempt_number=1)
        if verdict:
            ArkaSubmission.objects.create(
                attempt=attempt, version=1, capacity_kw=Decimal('100'),
                arka_link='https://arka.example/x', submitted_by=cls.designer,
                is_current=True, verdict=verdict)

    def _get(self, profile, name, query=''):
        return _client(profile).get(reverse(name) + query)

    # -- (b) the Arka split, on the page ------------------------------------------------

    def test_arka_submitted_rows_follow_the_verdict_on_both_pages(self):
        for name in ('dashboard_design', 'design_my_sites'):
            with self.subTest(page=name):
                rows = _rows(self._get(self.designer, name).content.decode())
                self.assertEqual(rows['JK0002'][1], 'arka')     # before the verdict
                self.assertEqual(rows['JK0003'][1], 'design')   # Arka approved

    def test_badge_wording_for_an_approved_arka(self):
        for name in ('dashboard_design', 'design_my_sites'):
            with self.subTest(page=name):
                html = self._get(self.designer, name).content.decode()
                self.assertEqual(html.count('Arka approved — CAD and BOQ outstanding</span>'),
                                 1 if name == 'design_my_sites' else 2)  # + the open card's chip
                self.assertIn('>Arka submitted</span>', html)   # the pending one
                self.assertIn('>Design Hold — survey inadequate</span>', html)

    def test_an_older_attempts_approved_arka_does_not_count(self):
        """current_arkas_by_assignment() reads the CURRENT attempt's Arka only: JK0002 moves
        to attempt 2 with a pending Arka while attempt 1 keeps an approved current one."""
        assignment = DesignAssignment.objects.get(project__project_id='JK0002')
        ArkaSubmission.objects.filter(attempt__assignment=assignment).update(verdict='approved')
        attempt2 = DesignAttempt.objects.create(assignment=assignment, attempt_number=2)
        ArkaSubmission.objects.create(
            attempt=attempt2, version=1, capacity_kw=Decimal('100'),
            arka_link='https://arka.example/x', submitted_by=self.designer,
            is_current=True, verdict='pending')
        DesignAssignment.objects.filter(pk=assignment.pk).update(current_attempt_number=2)
        for name in ('dashboard_design', 'design_my_sites'):
            with self.subTest(page=name):
                rows = _rows(self._get(self.designer, name).content.decode())
                self.assertEqual(rows['JK0002'][1], 'arka')

    # -- (c) the bar ---------------------------------------------------------------------

    def test_both_pages_render_tenders_and_counts(self):
        for name in ('dashboard_design', 'design_my_sites'):
            with self.subTest(page=name):
                response = self._get(self.designer, name)
                bar = response.context['site_filter']
                residential = name == 'dashboard_design'
                total = 10 if residential else 9
                expected_tenders = [('All', total), ('JAKEDA', 4), ('MPUVNL', 4)]
                if residential:
                    expected_tenders.append(('Residential', 1))
                self.assertEqual([(t['label'], t['count']) for t in bar['tenders']],
                                 expected_tenders)
                self.assertEqual([(s['label'], s['count']) for s in bar['statuses']], [
                    ('All', total), ('Open', 7), ('Arka', 2), ('Design', 2), ('In QC', 1),
                    ('Awaiting Head', 1), ('Done', 2), ('On hold', 1)])
                self.assertEqual((bar['shown'], bar['total']), (total, total))
                html = response.content.decode()
                self.assertIn(f'data-filter-tender="{self.jk.pk}"', html)
                self.assertIn(f'data-filter-tender="{self.mp.pk}"', html)
                # Hidden until the script runs (Q10); greyed buttons, not missing ones.
                self.assertIn('<div class="d-none mb-3" data-site-filter', html)
                self.assertIn('site_list_filter.js', html)

    def test_rows_carry_the_right_attributes(self):
        expected = {
            'JK0001': (str(self.jk.pk), 'design'), 'JK0002': (str(self.jk.pk), 'arka'),
            'JK0003': (str(self.jk.pk), 'design'), 'JK0004': (str(self.jk.pk), 'done'),
            'MB0001': (str(self.mp.pk), 'in_qc'), 'MB0002': (str(self.mp.pk), 'awaiting_head'),
            'MB0003': (str(self.mp.pk), 'done'), 'MB0004': (str(self.mp.pk), 'on_hold'),
            'NT0001': ('', 'arka'),                  # no tender: All only, page fine
        }
        self.assertEqual(_rows(self._get(self.designer, 'design_my_sites').content.decode()),
                         expected)
        home = _rows(self._get(self.designer, 'dashboard_design').content.decode())
        self.assertEqual(home, dict(expected, RES001=('residential', '')))

    def test_status_counts_follow_the_tender(self):
        bar = self._get(self.designer, 'design_my_sites',
                        f'?tender={self.mp.pk}').context['site_filter']
        self.assertEqual([(s['label'], s['count']) for s in bar['statuses']], [
            ('All', 4), ('Open', 3), ('Arka', 0), ('Design', 0), ('In QC', 1),
            ('Awaiting Head', 1), ('Done', 1), ('On hold', 1)])
        # Tender counts stay the whole list's.
        self.assertEqual([t['count'] for t in bar['tenders']], [9, 4, 4])
        self.assertIn('data-filter-status="arka"', self._get(
            self.designer, 'design_my_sites', f'?tender={self.mp.pk}').content.decode())

    def test_zero_count_status_is_greyed_not_hidden(self):
        html = self._get(self.designer, 'design_my_sites',
                         f'?tender={self.mp.pk}').content.decode()
        button = re.search(r'<button type="button" data-filter-status="arka"[^>]*>', html).group(0)
        self.assertIn(' disabled', button)

    def test_no_sites_means_no_bar_and_the_old_empty_message(self):
        html = self._get(self.nobody, 'design_my_sites').content.decode()
        self.assertNotIn('data-site-filter', html)
        self.assertIn('No sites are allocated to you yet.', html)
        html = self._get(self.nobody, 'dashboard_design').content.decode()
        self.assertNotIn('data-site-filter', html)
        self.assertIn('No active projects assigned to you right now.', html)

    def test_residential_only_list_has_no_bar(self):
        response = self._get(self.res_only, 'dashboard_design')
        self.assertIsNone(response.context['site_filter'])
        self.assertNotIn('data-site-filter', response.content.decode())
        self.assertIn('RES002', response.content.decode())

    # -- (d) the address -----------------------------------------------------------------

    def test_address_preselects_the_buttons(self):
        for name in ('dashboard_design', 'design_my_sites'):
            with self.subTest(page=name):
                response = self._get(self.designer, name,
                                     f'?tender={self.mp.pk}&status=open&q=mb000')
                bar = response.context['site_filter']
                self.assertEqual((bar['tender'], bar['status'], bar['q']),
                                 (str(self.mp.pk), 'open', 'mb000'))
                self.assertEqual(bar['shown'], 3)     # MB0001, MB0002, MB0004
                html = response.content.decode()
                self.assertIn(f'data-tender="{self.mp.pk}" data-status="open"', html)
                self.assertRegex(html, rf'data-filter-tender="{self.mp.pk}"\s+class="[^"]*btn-brand'
                                       r'[^"]*"\s+aria-pressed="true"')
                self.assertRegex(html, r'data-filter-status="open"\s+class="[^"]*btn-brand'
                                       r'[^"]*"\s+aria-pressed="true"')
                self.assertIn('value="mb000" data-filter-q', html)

    def test_tampered_address_is_dropped(self):
        bar = self._get(self.designer, 'design_my_sites',
                        '?tender=99999&status=%3Cscript%3E&q=' + 'x' * 80).context['site_filter']
        self.assertEqual((bar['tender'], bar['status']), ('', ''))
        self.assertEqual(len(bar['q']), SITE_LIST_Q_MAX)
        # A tender the user has no site in is not offered, even if it exists.
        other = Program.objects.create(name='IPGCL Green', program_type='OPEX',
                                       client_name='IPGCL', status='Active')
        bar = self._get(self.designer, 'design_my_sites',
                        f'?tender={other.pk}').context['site_filter']
        self.assertEqual(bar['tender'], '')

    # -- (e) who sees what ---------------------------------------------------------------

    def test_site_sets_are_unchanged_for_each_role(self):
        opex = set(self.layout)
        cases = [
            (self.designer, 'design_my_sites', opex),
            (self.designer, 'dashboard_design', opex | {'RES001'}),
            (self.qc, 'design_my_sites', set()),
            (self.qc, 'dashboard_design', {'MB0001'}),      # through the task only
            (self.head, 'design_my_sites', set()),
            (self.head, 'dashboard_design', set()),
        ]
        for profile, name, expected in cases:
            with self.subTest(user=profile.user.username, page=name):
                context = self._get(profile, name).context
                if name == 'design_my_sites':
                    got = {row['site'].project_id for row in context['rows']}
                else:
                    got = {row['project_id'] for row in context['project_rows']}
                self.assertEqual(got, expected)
        # The QC reviewer gets a bar over their own one-site list (Q6).
        self.assertEqual(self._get(self.qc, 'dashboard_design').context['site_filter']['total'], 1)


# ---------------------------------------------------------------------------
# (f) Query counts
# ---------------------------------------------------------------------------

class SiteListQueryPinTests(TestCase):
    """The same fixture as the DW-10 baseline measurement on 60bb150: a status cycle, three
    tenders, a current Arka on every site (approved on odd positions), an agreed date."""

    WITH_ARKA = ['in_design', 'arka_submitted', 'arka_rejected', 'artifacts_uploaded', 'in_qc',
                 'awaiting_head_qc', 'awaiting_pm_approval', 'released', 'survey_returned',
                 'arka_submitted']
    WITHOUT_ARKA = ['in_design', 'arka_rejected', 'artifacts_uploaded', 'in_qc',
                    'awaiting_head_qc', 'awaiting_pm_approval', 'released', 'survey_returned']

    def setUp(self):
        self.head = _profile('q_head', is_design_head=True)
        self.programs = [Program.objects.create(name=n, program_type='OPEX', client_name=n,
                                                status='Active', short_tender_code=n[:4])
                         for n in ('JAKEDA', 'MPUVNL', 'IPGCL Clean')]
        self.seq = 0

    def _build(self, designer, count, mix):
        for i in range(count):
            self.seq += 1
            code = f'Q{self.seq:04d}'
            site = Project(project_id=code, customer_name='C', customer_phone='9876543210',
                           site_address='x', city='Delhi', project_type='OPEX',
                           program=self.programs[i % 3], site_code=code,
                           dc_capacity_kw=Decimal('100'), status='Draft',
                           assigned_design=designer)
            site.save()
            assignment = DesignAssignment.objects.create(
                project=site, status=mix[i % len(mix)], assigned_to=designer,
                survey_file_bucket='b', survey_file_path=f'{code}/s.pdf',
                current_attempt_number=1)
            attempt = DesignAttempt.objects.create(assignment=assignment, attempt_number=1)
            ArkaSubmission.objects.create(
                attempt=attempt, version=1, capacity_kw=Decimal('100'),
                arka_link='https://arka.example/x', submitted_by=designer, is_current=True,
                verdict='approved' if i % 2 else 'pending')
            DueDateCommitment.objects.create(
                assignment=assignment, proposed_date=timezone.localdate() + timedelta(days=7),
                proposed_by=self.head, approved_by=self.head, approved_at=timezone.now(),
                is_current=True)

    def _count(self, designer, name):
        client = _client(designer)
        client.get(reverse(name))  # warm, as the baseline was measured
        with CaptureQueriesContext(connection) as ctx:
            response = client.get(reverse(name))
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries)

    def test_query_pins(self):
        # (mix, sites) -> (dashboard, my sites). Baseline on 60bb150 in comments.
        expected = {
            ('with', 5):     (36, 22),   # baseline 36, 21: +0, +1 (the Arka batch)
            ('with', 20):    (99, 67),   # baseline 99, 66: +0, +1
            ('without', 5):  (35, 21),   # baseline 35, 21: +0, +0
            ('without', 20): (95, 66),   # baseline 95, 66: +0, +0
        }
        for (mix, count), (home, mine) in expected.items():
            with self.subTest(mix=mix, sites=count):
                designer = _profile(f'q_{mix}_{count}')
                self._build(designer, count,
                            self.WITH_ARKA if mix == 'with' else self.WITHOUT_ARKA)
                self.assertEqual(self._count(designer, 'dashboard_design'), home)
                self.assertEqual(self._count(designer, 'design_my_sites'), mine)
