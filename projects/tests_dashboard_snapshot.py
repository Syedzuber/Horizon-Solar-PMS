"""
SNAP-1 / SNAP-1b / SNAP-1c — the daily Site Dashboard snapshot (snapshot.py,
send_dashboard_snapshot) and the two additive chokepoint arguments it needed (attachments,
named_recipients).

WHAT THIS PINS (SNAP-1b: what is drawn)
    Sections       one per tender with a site in execution, none for Residential (even
                   forced onto a tender), standalone CAPEX or no-tender RESCO; a CAPEX
                   site on a tender is in it; each section's tiles equal kpi_tiles() over
                   that tender's cards; its strip equals site_breakdown() over the same
                   sites, as the tender page calls it, under the confirmed labels; the
                   PM line names active PMs only, by site count
    Arrows         per tender by Program id for tiles and strip; a tender missing from
                   the previous payload (or a SNAP-1 payload) gets none
    Images         at most 3 sections an image (SNAP-1c S5), never split; 4 tenders ->
                   2 images, 7 -> 3; sections 840 px (668 before SNAP-3c's "Needs
                   action" box, 628 before SNAP-3b's Finance line); width 1080; no
                   qualifying tender ->
                   no image, nothing sent, exit 0, the row still saved

WHAT THIS PINS (SNAP-1c: Design, Procurement and Attendance today)
    Same figures   every new payload figure equals site_breakdown() over the tender, as
                   the tender page calls it (Q1: the opposite of TB-4's old pin)
    Same words     the Design and Procurement rows read exactly as the tender page's
                   rendered rows, Procurement's line break standing for its ' · ' (S2, Q2);
                   Attendance today's label and definition are the page's
    Colours        released / received green, pending / DCs / overdue amber, each only
                   when not 0; "of N mobilized" plain (S3, Q4)
    Arrows         every new figure by Program id; none for "of N mobilized" (Q4); none
                   against a payload from before SNAP-1c (Q4)
    Fit            five strip columns and the rows fit 1080 px with 3-digit figures and
                   arrows, nothing cut
    Dry run        prints the rows the image draws

WHAT THIS PINS (SNAP-1: what is stored)
    Same figures   the organisation row equals the rendered page's tiles for a CEO, label,
                   value and sub-line; a PM row equals that PM's own page when they
                   manage by assignment only; a PM who also coordinates sees more on the
                   page than their row (assigned PM only, P2)
    Scope          test, draft, deleted and cancelled sites in no figure; each live site
                   in exactly one PM row (or "No active PM") and one tender row
    Rows           Residential (even with a tender), tender, CAPEX (standalone), RESCO
                   (no tender); "No active PM" only when needed, last; sort order
    No money       no money key or text in the payload; kpi_tiles asked with
                   sees_payments False, while the CEO's page does show the payment tile
    Viewer         the lowest-pk active CEO; none -> SnapshotError -> non-zero exit
    Text           names cut with '…', never wrapped
    Arrows         organisation differences vs the previous payload (stored arithmetic);
                   none without one or when 0
    Command        dry run writes files and nothing else; a same-day re-run overwrites;
                   paused event -> 'skipped' row and exit 0; a sent email carries the
                   PNGs; a failed send exits non-zero; --to skips the named list
    Chokepoint     an existing event's ZeptoMail payload is byte-identical (no
                   'attachments' key); existing callers still get the named list; no call
                   site but the command passes named_recipients

Today is frozen at 9 Nov 2026 by SchedFixture (through DashFixture); `NOW` is that day,
20:00 IST, the cron's time.

Run with:
    python manage.py test projects.tests_dashboard_snapshot --settings=solarpms.test_settings
"""
import io
import json
import re
import tempfile
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.template.loader import render_to_string
from django.core.management.base import CommandError
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from . import notify as N
from . import snapshot as S
from .models import (DashboardSnapshot, Issue, Notification, NotificationEventSetting,
                     NotificationLog, PaymentRequest, Program, SystemSettings, Task, Vendor,
                     VendorOrder, VendorOrderSite)
from .notifications import _zeptomail_post, send_notification
from .notify_admin import add_named_recipient
from .notify_registry import get_event
from .models import DESIGN_RELEASED, DESIGN_SURVEY_RETURNED
from .site_breakdown import SiteBreakdown, site_breakdown
from .tests_sched2_scheduler import FROZEN_TODAY
from .tests_site_breakdown_extra import DAY, ExtraFixture
from .tests_site_dashboard import DashFixture, _fresh
from .tests_two_step_completion import _profile

EVENT = 'daily_dashboard_snapshot'
URL = '/dashboard/sites/'
NOW = timezone.make_aware(datetime(2026, 11, 9, 20, 0))   # TIME_ZONE is Asia/Kolkata
PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'


def _page_tiles(profile):
    """The rendered Site Dashboard's tiles for `profile`, as (label, value, detail)."""
    client = Client()
    client.force_login(profile.user)
    response = client.get(URL)
    assert response.status_code == 200
    return [(t['label'], t['value'], t['detail']) for t in response.context['kpis']]


def _org(payload):
    return [(t['label'], t['value'], t['detail']) for t in payload['org']['tiles']]


def _row(payload, table, name):
    return next(r for r in payload[table] if r['name'] == name)


def _row_tiles(row):
    """A row's values in the page's (label, value) form, for comparing with a page."""
    return [(label, row['values'][key]) for key, label, _ in S.FIGURES]


def _walk(value):
    """Every key and every string anywhere in `value`."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _walk(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _walk(item)
    elif isinstance(value, str):
        yield value


class SnapshotFixture(DashFixture):
    """Six live sites covering every row rule, plus sites no figure may count.

        res      Residential, self.pm, one overdue task and one open issue
        res_t    Residential WITH a tender (tender_b, set by update()), other_pm -> the
                 Residential row
        opex_a1  OPEX, tender_a, self.pm, DC 100 / AC 80, blocked task
        opex_a2  OPEX, tender_a, other_pm, DC 50.4
        capex    CAPEX, no tender, an inactive PM -> No active PM, CAPEX (standalone)
        resco    OPEX, no tender, other_pm -> RESCO (no tender)
        hidden   a test site, a deleted site and a cancelled site, each with an overdue
                 task; a draft (never in execution)
    """

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.gone_pm = _profile('snap_gone_pm', 'PM')
        cls.gone_pm.is_active = False
        cls.gone_pm.save(update_fields=['is_active'])
        cls.tender_a = Program.objects.create(name='Tender Alpha', program_type='OPEX',
                                              client_name='C', status='Active',
                                              short_tender_code='ALPHA')
        cls.tender_b = Program.objects.create(name='Tender Beta', program_type='OPEX',
                                              client_name='C', status='Active',
                                              short_tender_code='BETA')

    def setUp(self):
        late = FROZEN_TODAY - timedelta(days=2)
        self.res = self._bare(site_name='Res')
        self._plain_task(self._phase(self.res, 'Install', 1), 1, task_type=Task.INTERNAL,
                         due_date=late)
        Issue.objects.create(project=self.res, title='Leak', raised_by=self.pm)
        self.res_t = self._bare(site_name='Res with tender', pm=self.other_pm)
        # Project.save() refuses a Residential site on a Program, so Q4's first rule is
        # defensive; .update() bypasses save() to prove the rule holds if one ever exists.
        type(self.res_t).objects.filter(pk=self.res_t.pk).update(program=self.tender_b)
        self.opex_a1 = self._bare(project_type='OPEX', program=self.tender_a,
                                  dc_capacity_kw=Decimal('100'), ac_capacity_kw=Decimal('80'))
        self._plain_task(self._phase(self.opex_a1, 'Design', 1), 1, status=Task.BLOCKED)
        self.opex_a2 = self._bare(project_type='OPEX', program=self.tender_a, pm=self.other_pm,
                                  dc_capacity_kw=Decimal('50.4'))
        self.capex = self._bare(project_type='CAPEX', pm=self.gone_pm)
        self.resco = self._bare(project_type='OPEX', pm=self.other_pm)
        self.live = [self.res, self.res_t, self.opex_a1, self.opex_a2, self.capex, self.resco]
        for hidden in (dict(is_test=True), dict(is_deleted=True), dict(status='Cancelled')):
            site = self._bare(**hidden)
            self._plain_task(self._phase(site, 'Install', 1), 1, task_type=Task.INTERNAL,
                             due_date=late)
        self.draft = self._bare(status='Draft')
        # An open payment request, so the CEO's page draws its money tile.
        vendor = Vendor.objects.create(name='Snap Vendor')
        order = VendorOrder.objects.create(vendor=vendor, project_type='Residential',
                                           created_by=self.scm, total_amount=Decimal('500000'))
        VendorOrderSite.objects.create(order=order, project=self.res)
        PaymentRequest.objects.create(
            project=self.res, vendor=vendor, vendor_order=order, amount=Decimal('250000'),
            requested_by=self.scm.user, status=PaymentRequest.PENDING_APPROVAL)

    def _collect(self):
        return S.collect_snapshot(NOW)


# ---------------------------------------------------------------------------
# 1. The same figures as the page
# ---------------------------------------------------------------------------

class SameFiguresTests(SnapshotFixture):

    def test_org_figures_equal_the_rendered_page_for_a_ceo(self):
        page = _page_tiles(self.ceo)
        payload = self._collect()
        # The page's last tile is the CEO's payment tile; the snapshot never builds it.
        self.assertEqual(page[-1][0], 'Payments pending')
        self.assertEqual(_org(payload), page[:-1])
        self.assertEqual(payload['org']['tiles'][0]['value'], len(self.live))

    def test_a_pm_row_equals_that_pms_own_page(self):
        # self.pm manages res and opex_a1 by assignment and coordinates nothing.
        payload = self._collect()
        page = {label: value for label, value, _ in _page_tiles(self.pm)}
        row = _row(payload, 'pms', self.pm.user.get_full_name() or self.pm.user.username)
        self.assertEqual(_row_tiles(row), [(label, page[label]) for _, label, _ in S.FIGURES])
        self.assertEqual(row['values']['sites'], 2)

    def test_a_coordinated_site_is_on_the_pms_page_but_not_in_their_row(self):
        self.res.coordinators.add(self.other_pm)
        payload = self._collect()
        page = {label: value for label, value, _ in _page_tiles(self.other_pm)}
        row = _row(payload, 'pms', self.other_pm.user.get_full_name()
                   or self.other_pm.user.username)
        self.assertEqual(page['Sites in execution'], 4)   # 3 assigned + res coordinated
        self.assertEqual(row['values']['sites'], 3)
        # The row is still the dashboard's own figures for exactly the assigned sites.
        cards = [c for c in S.build_site_cards(_fresh(self.ceo.user), today=FROZEN_TODAY)
                 if c.id in {self.res_t.pk, self.opex_a2.pk, self.resco.pk}]
        self.assertEqual(row['values'], {f['key']: f['value'] for f in S._figures(cards)})

    def test_the_dc_number_behind_the_tile_text(self):
        payload = self._collect()
        tile = next(t for t in payload['org']['tiles'] if t['key'] == 'dc_kwp')
        self.assertEqual(tile['value'], '150')
        self.assertEqual(payload['org']['dc_kwp_number'], 150)


# ---------------------------------------------------------------------------
# 2. Scope and rows
# ---------------------------------------------------------------------------

class RowTests(SnapshotFixture):

    def test_test_deleted_cancelled_and_draft_sites_count_nowhere(self):
        payload = self._collect()
        org = {t['key']: t['value'] for t in payload['org']['tiles']}
        self.assertEqual(org['sites'], 6)
        self.assertEqual(org['overdue'], 1)       # res only; the hidden sites' are out
        for table in ('pms', 'tenders'):
            with self.subTest(table=table):
                self.assertEqual(sum(r['values']['sites'] for r in payload[table]), 6)
                self.assertEqual(sum(r['values']['overdue'] for r in payload[table]), 1)

    def test_tender_rows_follow_the_four_rules(self):
        payload = self._collect()
        sites = {r['name']: r['values']['sites'] for r in payload['tenders']}
        self.assertEqual(sites, {'ALPHA · Tender Alpha': 2, S.RESIDENTIAL_ROW: 2,
                                 S.CAPEX_ROW: 1, S.RESCO_ROW: 1})
        # Tender Beta's only site is Residential, so Beta has no row of its own.
        self.assertNotIn('BETA · Tender Beta', sites)
        self.assertEqual([r['name'] for r in payload['tenders']][-3:],
                         [S.RESIDENTIAL_ROW, S.CAPEX_ROW, S.RESCO_ROW])
        alpha = _row(payload, 'tenders', 'ALPHA · Tender Alpha')
        self.assertEqual(alpha['id'], self.tender_a.pk)

    def test_each_site_is_in_exactly_one_tender_row(self):
        cards = [c for c in S.build_site_cards(_fresh(self.ceo.user), today=FROZEN_TODAY)
                 if not c.is_draft]
        keys = [S._tender_key(c) for c in cards]
        self.assertEqual(len(keys), len(self.live))
        self.assertEqual(sum(r['values']['sites'] for r in self._collect()['tenders']),
                         len(self.live))

    def test_inactive_pms_sites_go_to_one_no_active_pm_row_drawn_last(self):
        payload = self._collect()
        names = [r['name'] for r in payload['pms']]
        self.assertEqual(names[-1], S.NO_ACTIVE_PM)
        self.assertNotIn('Snap_Gone_Pm', names)
        self.assertEqual(_row(payload, 'pms', S.NO_ACTIVE_PM)['values']['sites'], 1)

    def test_no_active_pm_row_is_absent_when_every_site_has_one(self):
        self.capex.assigned_pm = self.pm
        self.capex.save(update_fields=['assigned_pm'])
        self.assertNotIn(S.NO_ACTIVE_PM, [r['name'] for r in self._collect()['pms']])

    def test_a_coordinator_is_never_a_row(self):
        self.res.coordinators.add(self.coord)
        names = [r['name'] for r in self._collect()['pms']]
        self.assertNotIn(self.coord.user.get_full_name() or self.coord.user.username, names)

    def test_pm_rows_sort_by_overdue_then_gone_quiet(self):
        payload = self._collect()
        rows = [r for r in payload['pms'] if r['name'] != S.NO_ACTIVE_PM]
        keys = [(-r['values']['overdue'], -r['values']['quiet']) for r in rows]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(rows[0]['id'], self.pm.user_id)   # the one overdue task is res


# ---------------------------------------------------------------------------
# 3. No money, and whose view
# ---------------------------------------------------------------------------

class MoneyAndViewerTests(SnapshotFixture):

    MONEY = re.compile(r'payment|amount|₹|lakh|contract|invoice|price', re.I)

    def test_no_money_key_or_text_in_the_payload(self):
        payload = json.loads(json.dumps(self._collect()))   # as the JSONField stores it
        self.assertEqual(set(payload), {'snapshot_date', 'snapshot_date_label', 'taken_at',
                                        'taken_at_label', 'dates_as_of', 'viewer', 'org',
                                        'pms', 'tenders', 'tender_sections'})
        self.assertEqual(set(payload['org']), {'tiles', 'dc_kwp_number'})
        for tile in payload['org']['tiles']:
            self.assertEqual(set(tile), {'key', 'label', 'value', 'detail', 'tone'})
        for row in payload['pms'] + payload['tenders']:
            self.assertEqual(set(row), {'id', 'name', 'values'})
            self.assertEqual(tuple(row['values']), S.FIGURE_KEYS)
        self.assertTrue(payload['tender_sections'])
        for section in payload['tender_sections'].values():
            self.assertEqual(set(section), {'id', 'code', 'name', 'pms', 'tiles',
                                            'dc_kwp_number', 'breakdown', 'finance',
                                            'checks'})
            # SNAP-3c: three whole-number site counts the flags read, nothing else.
            self.assertEqual(tuple(section['checks']), S.CHECK_KEYS)
            self.assertTrue(all(type(v) is int for v in section['checks'].values()))
            self.assertEqual(tuple(t['key'] for t in section['tiles']), S.SECTION_KEYS)
            for tile in section['tiles']:
                self.assertEqual(set(tile), {'key', 'label', 'value', 'detail'})
            self.assertEqual(tuple(section['breakdown']), S.BREAKDOWN_KEYS)
            # SNAP-3b: the finance block is five whole-number counts and nothing else.
            # Its keys name records ('invoices', 'requests'), which the money pattern
            # would flag, so it is checked here and then left out of the walk below.
            finance = section.pop('finance')
            self.assertEqual(tuple(finance), S.FINANCE_KEYS)
            self.assertTrue(all(type(v) is int for v in finance.values()), finance)
        for text in _walk(payload):
            self.assertIsNone(self.MONEY.search(text), text)

    def test_tiles_are_always_asked_for_without_payments(self):
        with mock.patch.object(S, 'kpi_tiles', wraps=S.kpi_tiles) as spy:
            self._collect()
        self.assertTrue(spy.call_args_list)
        for call in spy.call_args_list:
            self.assertIs(call.args[2], False)

    def test_the_viewer_is_the_lowest_pk_active_ceo(self):
        later = _profile('snap_ceo2', 'CEO')
        self.assertEqual(S.snapshot_viewer().pk, self.ceo.user_id)
        self.ceo.is_active = False
        self.ceo.save(update_fields=['is_active'])
        self.assertEqual(S.snapshot_viewer().pk, later.user_id)

    def test_no_active_ceo_is_an_error(self):
        type(self.ceo).objects.filter(role='CEO').update(is_active=False)
        with self.assertRaisesRegex(S.SnapshotError, 'no active CEO'):
            S.snapshot_viewer()

    def test_labels(self):
        payload = self._collect()
        self.assertEqual(payload['snapshot_date'], '2026-11-09')
        self.assertEqual(payload['taken_at_label'], '9 Nov 2026, 8:00 PM IST')
        self.assertIn('text', payload['dates_as_of'])
        # SNAP-1b: the tenders drawn, with their sites; ALPHA is the fixture's only one.
        self.assertEqual(S.headline(payload), 'ALPHA 2 sites')


# ---------------------------------------------------------------------------
# 4. Tender sections (SNAP-1b): what each section holds, from the real data layer
# ---------------------------------------------------------------------------

class TenderSectionTests(SnapshotFixture):

    def _alpha(self, payload=None):
        payload = payload or self._collect()
        return payload['tender_sections'][str(self.tender_a.pk)]

    def _cards(self, program):
        return [c for c in S.build_site_cards(_fresh(self.ceo.user), today=FROZEN_TODAY)
                if not c.is_draft and c.program_id == program.pk]

    def test_one_section_per_tender_none_for_residential_capex_or_resco(self):
        payload = self._collect()
        # ALPHA only: BETA's one site is Residential (forced on by update()), and the
        # standalone CAPEX and no-tender RESCO sites have no tender at all.
        self.assertEqual(set(payload['tender_sections']), {str(self.tender_a.pk)})
        alpha = self._alpha(payload)
        self.assertEqual((alpha['id'], alpha['code'], alpha['name']),
                         (self.tender_a.pk, 'ALPHA', 'Tender Alpha'))
        self.assertEqual(alpha['breakdown']['in_execution'], 2)

    def test_a_capex_site_on_a_tender_is_in_that_tenders_section(self):
        gamma = Program.objects.create(name='Tender Gamma', program_type='CAPEX',
                                       client_name='C', status='Active',
                                       short_tender_code='GAMMA')
        self._bare(project_type='CAPEX', program=gamma)
        sections = self._collect()['tender_sections']
        self.assertEqual(set(sections), {str(self.tender_a.pk), str(gamma.pk)})
        self.assertEqual(sections[str(gamma.pk)]['breakdown']['in_execution'], 1)

    def test_section_tiles_equal_kpi_tiles_over_that_tenders_cards(self):
        alpha = self._alpha()
        cards = self._cards(self.tender_a)
        self.assertEqual(len(cards), 2)
        expected = [{'key': f['key'], 'label': f['label'], 'value': f['value'],
                     'detail': f['detail']} for f in S._figures(cards) if f['key'] != 'sites']
        self.assertEqual(alpha['tiles'], expected)
        tiles = {t['key']: t for t in alpha['tiles']}
        # The sub-lines are the subset's own, not the organisation's.
        self.assertEqual((tiles['blocked']['value'], tiles['blocked']['detail']),
                         (1, '1 site affected'))
        self.assertEqual((tiles['overdue']['value'], tiles['overdue']['detail']),
                         (0, 'across 0 sites'))
        self.assertEqual(tiles['dc_kwp']['value'], '150')
        self.assertEqual(alpha['dc_kwp_number'], 150)
        self.assertNotIn('sites', tiles)        # the strip carries Sites in execution

    def test_tile_colours_are_the_dashboards(self):
        # The organisation row keeps kpi_tiles()' own tone, which the page sets only on a
        # non-zero figure. Every toned tile there must carry the image's colour, and
        # Blocked and Open issues (the two once drawn plain) must be among them.
        page_tones = {t['key']: t['tone'] for t in self._collect()['org']['tiles']
                      if t['tone']}
        self.assertLessEqual({'overdue', 'blocked', 'issues'}, set(page_tones))
        for key, tone in page_tones.items():
            self.assertEqual(S.SECTION_TONES[key], tone, key)
        self.assertEqual(S.SECTION_TONES, {'behind': 'crit', 'civil': 'warn',
                                           'overdue': 'crit', 'blocked': 'crit',
                                           'issues': 'warn', 'quiet': 'warn'})

    def test_strip_equals_site_breakdown_as_the_tender_page_calls_it(self):
        self._log(self.opex_a1, 'task_status_changed', NOW - timedelta(hours=2))
        alpha = self._alpha()
        # The tender page's own call (views.program_detail), at the same moment.
        page = site_breakdown(self.tender_a.sites.all(), NOW)
        self.assertEqual(alpha['breakdown'],
                         {key: getattr(page, key) for key in S.BREAKDOWN_KEYS})
        self.assertEqual(alpha['breakdown']['active_today'], 1)
        self.assertEqual([label for _, label, _ in S.STRIP],
                         ['Sites in execution', 'Mobilized', 'Active', 'Active today',
                          'Attendance today'])
        self.assertEqual([d for _, _, d in S.STRIP],
                         [None, 'DC + design started', 'Civil In Progress/Done',
                          'any PMS update, today', 'contractor entry, IST day'])

    def test_pm_line_names_active_pms_only_by_site_count(self):
        name = lambda p: p.user.get_full_name() or p.user.username   # noqa: E731
        self._bare(project_type='OPEX', program=self.tender_a, pm=self.other_pm)
        alpha = self._alpha()
        # other_pm holds 2 of ALPHA's sites now, self.pm 1.
        self.assertEqual(alpha['pms'], [name(self.other_pm), name(self.pm)])
        self.assertEqual(S.pm_line(alpha), f'PM: {name(self.other_pm)}, {name(self.pm)}')
        # A deactivated PM is never named; with no active PM left the line says so.
        type(self.opex_a1).objects.filter(program=self.tender_a).update(
            assigned_pm=self.gone_pm)
        alpha = self._alpha()
        self.assertEqual(alpha['pms'], [])
        self.assertEqual(S.pm_line(alpha), S.NO_ACTIVE_PM)

    def test_a_tender_with_no_site_in_execution_has_no_section(self):
        type(self.opex_a1).objects.filter(program=self.tender_a).update(status='Cancelled')
        self.assertEqual(self._collect()['tender_sections'], {})
        self.assertEqual(S.render_snapshot_images(self._collect(), None), [])


# ---------------------------------------------------------------------------
# 5. Rendering and arrows (pure: no database)
# ---------------------------------------------------------------------------

LONG = 'with a name far too long to fit anywhere on the line it is drawn on at all'


def _section(pid, code, overdue=3, quiet=5, dc_number=1234, **values):
    """A synthetic tender section, in collect_snapshot()'s shape."""
    tile_values = dict(dc_kwp=f'{dc_number:,}', behind=1, civil=2, overdue=overdue,
                       blocked=0, issues=4, quiet=quiet)
    strip = dict(in_execution=10, mobilized=4, active=2, active_today=1, attendance_today=3,
                 design_not_started=1, design_in_progress=6, design_released=3, received=3,
                 pending=1, dcs_to_confirm=2, dcs_overdue=1)
    finance = dict(invoices=12, requests=34, approved=21, payment_pending=13, paid=8)
    for key, value in values.items():
        if key in S.FINANCE_KEYS:
            finance[key] = value
        else:
            (strip if key in S.BREAKDOWN_KEYS else tile_values)[key] = value
    return {'id': pid, 'code': code, 'name': f'{code} {LONG}', 'pms': [f'A PM {LONG}'],
            'tiles': [{'key': key, 'label': label, 'value': tile_values[key],
                       'detail': f'detail {LONG}'}
                      for key, label, _ in S.FIGURES if key != 'sites'],
            'dc_kwp_number': dc_number, 'breakdown': strip, 'finance': finance}


def _payload(pm_rows=3, tender_rows=2, sections=3, **org):
    values = dict(sites=10, dc_kwp='1,234', behind=1, civil=2, overdue=3, blocked=0,
                  issues=4, quiet=5)
    values.update(org)
    tiles = [{'key': key, 'label': label, 'value': values[key], 'detail': 'detail',
              'tone': ''} for key, label, _ in S.FIGURES]

    def rows(n, prefix):
        return [{'id': i, 'name': f'{prefix} {i} {LONG}', 'values': dict(values)}
                for i in range(n)]
    return {'snapshot_date': '2026-11-09', 'snapshot_date_label': '9 Nov 2026',
            'taken_at': NOW.isoformat(), 'taken_at_label': '9 Nov 2026, 8:00 PM IST',
            'dates_as_of': {'text': 'Dates as of 9 Nov, 06:31', 'stale': False},
            'viewer': 'ceo', 'org': {'tiles': tiles, 'dc_kwp_number': 1234},
            'pms': rows(pm_rows, 'PM'), 'tenders': rows(tender_rows, 'Tender'),
            'tender_sections': {str(n): _section(n, f'T{n}')
                                for n in range(1, sections + 1)}}


class RenderTests(SimpleTestCase):

    def _size(self, png):
        from PIL import Image
        self.assertTrue(png.startswith(PNG_SIGNATURE))
        return Image.open(io.BytesIO(png)).size

    def test_up_to_three_tenders_one_png_1080_wide(self):
        for count in (1, 2, 3):
            with self.subTest(tenders=count):
                images = S.render_snapshot_images(_payload(sections=count), None)
                self.assertEqual(len(images), 1)
                self.assertEqual(self._size(images[0]),
                                 (S.IMAGE_WIDTH, S.image_height(count)))
        self.assertEqual(S.image_title(1, 1), 'All tenders')

    def test_four_tenders_two_images_no_section_split(self):
        payload = _payload(sections=4)
        self.assertEqual([len(p) for p in S.section_pages(payload)], [3, 1])
        images = S.render_snapshot_images(payload, None)
        # Each image's height is whole sections only: no section is cut in two.
        self.assertEqual([self._size(png) for png in images],
                         [(S.IMAGE_WIDTH, S.image_height(3)),
                          (S.IMAGE_WIDTH, S.image_height(1))])
        self.assertEqual(S.image_title(2, 2), 'All tenders (2/2)')
        self.assertEqual([len(p) for p in S.section_pages(_payload(sections=7))], [3, 3, 1])
        self.assertEqual(len(S.render_snapshot_images(_payload(sections=11), None)), 4)

    def test_section_and_image_heights(self):
        # Q3: Design on one line, Procurement on two fixed lines -> 628 px a section;
        # SNAP-3b Q6 adds Finance as one line behind a rule -> 668; SNAP-3c adds the
        # four-line "Needs action" box under the heading -> 840 (Q7: still 3 an image).
        self.assertEqual(S.MAX_SECTIONS_PER_IMAGE, 3)
        self.assertEqual(S.SECTION_H, 840)
        self.assertEqual((S.image_height(1), S.image_height(2), S.image_height(3)),
                         (1080, 1920, 2760))

    def test_no_tender_no_image(self):
        self.assertEqual(S.render_snapshot_images(_payload(sections=0), None), [])
        self.assertEqual(S.headline(_payload(sections=0)),
                         'no tender has a site in execution')

    def test_sections_sort_by_overdue_then_gone_quiet_then_code(self):
        payload = _payload(sections=0)
        payload['tender_sections'] = {
            '1': _section(1, 'ZED', overdue=5, quiet=1),
            '2': _section(2, 'BRAVO', overdue=9, quiet=0),
            '3': _section(3, 'ALPHA', overdue=5, quiet=1, in_execution=1),
            '4': _section(4, 'CHARLIE', overdue=5, quiet=7),
        }
        self.assertEqual([s['code'] for s in S.ordered_sections(payload)],
                         ['BRAVO', 'CHARLIE', 'ALPHA', 'ZED'])
        self.assertEqual(S.headline(payload),
                         'BRAVO 10 sites · CHARLIE 10 sites · ALPHA 1 site · ZED 10 sites')

    def test_long_names_are_cut_with_an_ellipsis_never_wrapped(self):
        from PIL import Image, ImageDraw
        draw = ImageDraw.Draw(Image.new('RGB', (10, 10)))
        font = S._fonts().code
        cut = S.fit_text(draw, 'Rashtrapati Bhavan Estate Delhi Tender', font, 200)
        self.assertTrue(cut.endswith('…'))
        self.assertLessEqual(draw.textlength(cut, font=font), 200)
        self.assertEqual(S.fit_text(draw, 'Short', font, 200), 'Short')

    def test_rendering_reads_no_database(self):
        # SimpleTestCase refuses any query, so a renderer that touched the database
        # would fail every test in this class; this one says so out loud. A stale
        # "Dates as of" line and arrows on every figure are drawn too.
        payload = _payload(sections=6)
        payload['dates_as_of']['stale'] = True
        previous = _payload(sections=6)
        for section in previous['tender_sections'].values():
            section['breakdown']['active'] = 0
            section['dc_kwp_number'] = 1000
        S.render_snapshot_images(payload, previous)

    def test_section_deltas_by_program_id_for_tiles_and_strip(self):
        now = _section(7, 'ALPHA', overdue=3, quiet=5, dc_number=1300, active=2,
                       active_today=4)
        before = _payload(sections=0)
        before['tender_sections'] = {'7': _section(7, 'ALPHA', overdue=7, quiet=5,
                                                   dc_number=1234, active=0,
                                                   active_today=4)}
        deltas = S.section_deltas(now, before)
        self.assertEqual(set(deltas), set(S.SECTION_KEYS + S.BREAKDOWN_KEYS))
        self.assertEqual(deltas['overdue'], -4)
        self.assertEqual(deltas['dc_kwp'], 66)       # 1300 - 1234, the sums not the text
        self.assertEqual(deltas['active'], 2)
        self.assertIsNone(deltas['quiet'])           # no change: no arrow
        self.assertIsNone(deltas['active_today'])

    def test_a_tender_missing_from_the_previous_payload_gets_no_arrows(self):
        now = _section(7, 'ALPHA', overdue=3)
        other = _payload(sections=0)
        other['tender_sections'] = {'8': _section(8, 'ALPHA', overdue=99)}
        snap1_shape = _payload(sections=0)
        del snap1_shape['tender_sections']          # a row stored before SNAP-1b
        for previous in (None, other, snap1_shape):
            with self.subTest(previous=bool(previous)):
                self.assertEqual(set(S.section_deltas(now, previous).values()), {None})

    def test_deltas(self):
        now = _payload(sites=12, overdue=3, quiet=5)
        now['org']['dc_kwp_number'] = 1300
        before = _payload(sites=10, overdue=7, quiet=5)
        deltas = S.org_deltas(now, before)
        self.assertEqual(deltas['sites'], 2)
        self.assertEqual(deltas['overdue'], -4)
        self.assertIsNone(deltas['quiet'])          # no change: no arrow
        self.assertEqual(deltas['dc_kwp'], 66)      # 1300 - 1234
        self.assertEqual(S.delta_text(2), '▲ 2')
        self.assertEqual(S.delta_text(-4), '▼ 4')
        self.assertEqual(S.delta_text(None), '')

    def test_no_previous_payload_no_arrows(self):
        self.assertEqual(set(S.org_deltas(_payload(), None).values()), {None})


# ---------------------------------------------------------------------------
# 6. The command
# ---------------------------------------------------------------------------

@override_settings(ZEPTOMAIL_API_KEY='test-key', ZEPTOMAIL_FROM_EMAIL='from@example.com')
# ---------------------------------------------------------------------------
# 6. SNAP-1c: Design, Procurement and Attendance today
# ---------------------------------------------------------------------------

def _page_rows(breakdown):
    """The tender page's TB-3 pieces as text, rendered from the include itself:
    (attendance label, attendance definition, Design row, Procurement row), tags removed,
    each row without its bold "Design" / "Procurement" key."""
    html = render_to_string('projects/_site_breakdown_strip.html',
                            {'breakdown': breakdown, 'show_extra': True})
    attendance = re.search(r'data-tb3-attendance>\s*<div class="fig"><div class="v">\d+</div>'
                           r'<div class="l">([^<]*)</div><div class="d">([^<]*)</div>', html)

    def row(name):
        inner = re.search(rf'data-tb3-{name.lower()}><span class="k">{name}</span> (.*?)</div>',
                          html).group(1)
        return re.sub(r'<[^>]+>', '', inner)
    return attendance.group(1), attendance.group(2), row('Design'), row('Procurement')


def _from(breakdown):
    """A section holding `breakdown`'s figures, as collect_snapshot() stores them."""
    return {'breakdown': {key: getattr(breakdown, key) for key in S.BREAKDOWN_KEYS}}


class ExtraFiguresTests(ExtraFixture):
    """The new payload figures against site_breakdown and the rendered tender page, on
    real sites with something in every figure."""

    def setUp(self):
        super().setUp()
        # Mobilized with material on site, one challan overdue and one not yet due,
        # attendance today; mobilized with nothing received; released with no challan;
        # survey returned (not started).
        got = self._mobilized(self._resco())
        self._line(self._challan(got, expected=DAY - timedelta(days=1)), Decimal('1'))
        self._challan(got, expected=DAY + timedelta(days=3))
        self._attendance(got, day=DAY)
        self._mobilized(self._resco())
        self._design(self._resco(), DESIGN_RELEASED)
        self._design(self._resco(), DESIGN_SURVEY_RETURNED)

    def test_new_payload_figures_equal_site_breakdown_as_the_tender_page_calls_it(self):
        section = S.collect_snapshot(NOW)['tender_sections'][str(self.program.pk)]
        page = site_breakdown(self.program.sites.all(), NOW)
        self.assertEqual(section['breakdown'],
                         {key: getattr(page, key) for key in S.BREAKDOWN_KEYS})
        # Something in every figure, so equality is not 0 == 0.
        self.assertEqual({key: section['breakdown'][key] for key in S.BREAKDOWN_KEYS[4:]},
                         {'attendance_today': 1, 'design_not_started': 1,
                          'design_in_progress': 2, 'design_released': 1, 'received': 1,
                          # _mobilized() gives each site an open challan of its own.
                          'pending': 1, 'dcs_to_confirm': 4, 'dcs_overdue': 1})

    def test_rows_read_exactly_as_the_rendered_tender_page(self):
        page = site_breakdown(self.program.sites.all(), NOW)
        label, definition, design, procurement = _page_rows(page)
        self.assertEqual(S.STRIP[-1], ('attendance_today', label, definition))
        lines = S.breakdown_lines(_from(page))
        self.assertEqual([name for name, _ in lines], ['Design', 'Procurement', ''])
        self.assertEqual(S.line_text(lines[0][1]), design)
        self.assertEqual(S.line_text(lines[1][1]) + S.PROCUREMENT_BREAK
                         + S.line_text(lines[2][1]), procurement)
        self.assertEqual(procurement, '1 received of 2 mobilized · 1 pending · '
                                      '4 DCs to confirm, 1 overdue')


class _Recorder:
    """Stands in for ImageDraw.Draw: records each text drawn with its colour and measures
    with a real one, so a test can read what _lines() drew."""

    def __init__(self):
        from PIL import Image, ImageDraw
        self.real = ImageDraw.Draw(Image.new('RGB', (10, 10)))
        self.texts = []

    def text(self, xy, text, font=None, fill=None):
        self.texts.append((text, fill, xy[0]))

    def textlength(self, text, font=None):
        return self.real.textlength(text, font=font)

    def line(self, *args, **kwargs):
        pass

    def rounded_rectangle(self, *args, **kwargs):
        pass


class ExtraRenderTests(SimpleTestCase):

    def _sb(self, **counts):
        """A SiteBreakdown with these counts (ids made up to the length)."""
        ids = lambda n, base: tuple(range(base, base + n))   # noqa: E731
        fields = {f'{key}_ids': ids(counts.get(key, 0), 100 * n)
                  for n, key in enumerate(('in_execution', 'mobilized', 'active',
                                           'active_today', 'design_not_started',
                                           'design_in_progress', 'design_released',
                                           'received', 'pending', 'attendance_today'))}
        return SiteBreakdown(dcs_to_confirm=counts.get('dcs_to_confirm', 0),
                             dcs_overdue=counts.get('dcs_overdue', 0), **fields)

    def test_wording_equals_the_include_for_none_one_and_many_challans(self):
        # "DC" / "DCs" follows the page's pluralize at 0, 1 and 2.
        for dcs in (0, 1, 2):
            with self.subTest(dcs=dcs):
                b = self._sb(in_execution=5, mobilized=3, received=2, pending=1,
                             design_in_progress=4, design_released=1,
                             dcs_to_confirm=dcs, dcs_overdue=min(dcs, 1))
                _, _, design, procurement = _page_rows(b)
                lines = S.breakdown_lines(_from(b))
                self.assertEqual(S.line_text(lines[0][1]), design)
                self.assertEqual(S.line_text(lines[1][1]) + S.PROCUREMENT_BREAK
                                 + S.line_text(lines[2][1]), procurement)

    def test_colours_green_and_amber_only_when_not_zero(self):
        warn, good = S.TONE_COLOURS['warn'], S.BRAND
        self.assertEqual(S.LINE_TONES, {'design_released': 'good', 'received': 'good',
                                        'pending': 'warn', 'dcs_to_confirm': 'warn',
                                        'dcs_overdue': 'warn'})
        for key, colour in (('design_released', good), ('received', good),
                            ('pending', warn), ('dcs_to_confirm', warn),
                            ('dcs_overdue', warn)):
            with self.subTest(key=key):
                self.assertEqual(S.line_colour(key, 2), colour)
                self.assertEqual(S.line_colour(key, 0), S.INK)
        for key in ('design_not_started', 'design_in_progress'):
            self.assertEqual(S.line_colour(key, 7), S.INK)

    def test_drawn_rows_use_those_colours_and_mobilized_is_plain(self):
        section = _section(1, 'T1', received=3, pending=0, dcs_to_confirm=2, dcs_overdue=0,
                           design_released=1, mobilized=7, design_not_started=4,
                           design_in_progress=6)
        draw = _Recorder()
        S._lines(draw, S._fonts(), section, {}, 0)
        drawn = {text: fill for text, fill, _ in draw.texts}
        self.assertEqual(drawn['3'], S.BRAND)                    # received, not 0
        self.assertEqual(drawn['0'], S.INK)                      # pending / overdue at 0
        self.assertEqual(drawn['2'], S.TONE_COLOURS['warn'])     # DCs to confirm
        self.assertEqual(drawn['1'], S.BRAND)                    # released
        self.assertEqual(drawn[' received of 7 mobilized'], S.MUTED)
        self.assertEqual([t for t, _, _ in draw.texts if t in ('Design', 'Procurement')],
                         ['Design', 'Procurement'])

    def test_new_figure_arrows_by_program_id_none_for_of_mobilized(self):
        now = _section(7, 'ALPHA', received=5, mobilized=9, attendance_today=4,
                       dcs_overdue=0, design_released=3)
        before = _payload(sections=0)
        before['tender_sections'] = {'7': _section(7, 'ALPHA', received=2, mobilized=6,
                                                   attendance_today=1, dcs_overdue=3,
                                                   design_released=3)}
        deltas = S.section_deltas(now, before)
        self.assertEqual((deltas['received'], deltas['attendance_today'],
                          deltas['dcs_overdue'], deltas['mobilized']), (3, 3, -3, 3))
        self.assertIsNone(deltas['design_released'])
        lines = S.breakdown_lines(now, deltas)
        self.assertEqual(S.line_text(lines[1][1]),
                         '5 ▲ 3 received of 9 mobilized · 1 pending')
        self.assertEqual(S.line_text(lines[2][1]), '2 DCs to confirm, 0 ▼ 3 overdue')
        # Another tender's figures never give arrows.
        other = _payload(sections=0)
        other['tender_sections'] = {'8': before['tender_sections']['7']}
        self.assertTrue(all(v is None for v in S.section_deltas(now, other).values()))

    def test_a_payload_from_before_snap1c_gives_the_new_figures_no_arrow(self):
        now = _section(7, 'ALPHA', received=5, active=4)
        old = _section(7, 'ALPHA', active=1)
        old['breakdown'] = {key: old['breakdown'][key]
                            for key in ('in_execution', 'mobilized', 'active', 'active_today')}
        before = _payload(sections=0)
        before['tender_sections'] = {'7': old}
        deltas = S.section_deltas(now, before)
        self.assertEqual(deltas['active'], 3)                    # the old strip still has
        for key in ('attendance_today',) + S.LINE_KEYS:
            self.assertIsNone(deltas[key], key)
        S.render_snapshot_images({**_payload(sections=0), 'tender_sections': {'7': now}},
                                 before)

    def test_three_digit_figures_and_arrows_fit_uncut(self):
        from PIL import Image, ImageDraw
        draw = ImageDraw.Draw(Image.new('RGB', (10, 10)))
        fonts = S._fonts()
        big = {key: 888 for key in S.BREAKDOWN_KEYS}
        section = _section(1, 'T1', **big)
        deltas = {key: 888 for key in S.BREAKDOWN_KEYS}
        # The rows: every line inside the box, right of the label column.
        room = (S.IMAGE_WIDTH - S.MARGIN - 20) - (S.MARGIN + 20 + S.LINE_LABEL_W)
        fonts_of = {'num': fonts.line_num, 'arrow': fonts.delta, 'text': fonts.line_text}
        for label, runs in S.breakdown_lines(section, deltas):
            width = sum(draw.textlength(t, font=fonts_of[kind]) for t, kind, _ in runs)
            self.assertLessEqual(width, room, label)
            self.assertLessEqual(draw.textlength(label, font=fonts.line_label),
                                 S.LINE_LABEL_W - 8)
        # The strip: each column holds its label, definition, figure and arrow, and the
        # five columns end inside the strip's box.
        for key, label, definition in S.STRIP:
            width = S.STRIP_COL_W[key]
            figure = (draw.textlength('888', font=fonts.strip_value) + 8
                      + draw.textlength(S.delta_text(888), font=fonts.delta))
            self.assertLessEqual(figure, width - 8, key)
            self.assertLessEqual(draw.textlength(label, font=fonts.strip_label), width - 8, key)
            if definition:
                self.assertEqual(S.fit_text(draw, definition, fonts.strip_def, width - 8),
                                 definition)
        end = (S.MARGIN + 20 + sum(S.STRIP_COL_W.values())
               + S.STRIP_ARROW_W * (len(S.STRIP_CHAIN) - 1)
               + S.STRIP_DIVIDER_W * (len(S.STRIP) - len(S.STRIP_CHAIN)))
        self.assertLessEqual(end, S.IMAGE_WIDTH - S.MARGIN)
        S.render_snapshot_images({**_payload(sections=0), 'tender_sections': {'1': section}},
                                 None)


class CommandTests(SnapshotFixture):

    def setUp(self):
        super().setUp()
        self.zuber = _profile('snap_zuber', 'Admin')
        self.zuber.user.email = 'zuber@example.com'
        self.zuber.user.save(update_fields=['email'])
        add_named_recipient(EVENT, self.zuber, self.admin, 'Daily snapshot to Zuber first')
        self.dir = tempfile.mkdtemp()

    def _call(self, *args):
        out = io.StringIO()
        with mock.patch('django.utils.timezone.now', return_value=NOW):
            call_command('send_dashboard_snapshot', *args, stdout=out)
        return out.getvalue()

    def _switch_on(self, master=True):
        NotificationEventSetting.objects.create(event_code=EVENT, channel='email',
                                                is_active=True, changed_by=self.admin,
                                                reason='switched on for the test')
        SystemSettings.objects.update_or_create(pk=1, defaults={'email_enabled': master})

    def _email_rows(self):
        return list(NotificationLog.objects.filter(event_code=EVENT, channel='email')
                    .values_list('recipient__user__username', 'status', 'error_detail'))

    def test_dry_run_writes_files_and_nothing_else(self):
        with mock.patch('projects.notifications._zeptomail_post') as post:
            out = self._call('--dry-run', '--out-dir', self.dir)
        files = sorted(Path(self.dir).glob('*.png'))
        self.assertEqual(len(files), 1)     # one tender (ALPHA): one image
        self.assertTrue(files[0].read_bytes().startswith(PNG_SIGNATURE))
        self.assertIn('Dry run: no row written, nothing sent.', out)
        # Per tender: heading, strip, tiles with sub-lines.
        self.assertIn('ALPHA · Tender Alpha', out)
        self.assertIn('Sites in execution 2 › Mobilized 0 › Active 0 | Active today 0'
                      ' | Attendance today 0', out)
        # SNAP-1c: the Design and Procurement rows, as the image draws them.
        self.assertIn('  Design       0 not started · 0 in progress · 0 released + BOQ\n', out)
        self.assertIn('  Procurement  0 received of 0 mobilized · 0 pending\n', out)
        self.assertIn('               0 DCs to confirm, 0 overdue\n', out)
        self.assertIn('Blocked tasks', out)
        self.assertIn('1 site affected', out)
        self.assertFalse(DashboardSnapshot.objects.exists())
        self.assertFalse(NotificationLog.objects.filter(event_code=EVENT).exists())
        self.assertFalse(Notification.objects.exists())
        post.assert_not_called()

    def test_dry_run_needs_an_out_dir(self):
        with self.assertRaisesRegex(CommandError, '--out-dir'):
            self._call('--dry-run')

    def test_paused_event_saves_the_row_logs_skipped_and_exits_zero(self):
        out = self._call()
        self.assertEqual(DashboardSnapshot.objects.count(), 1)
        row = DashboardSnapshot.objects.get()
        self.assertEqual((str(row.snapshot_date), row.created_by_command),
                         ('2026-11-09', 'send_dashboard_snapshot'))
        self.assertEqual(self._email_rows(), [('snap_zuber', 'skipped', 'event paused')])
        self.assertIn('skipped: event paused.', out)
        # In-app is never paused: one line, linking to the Site Dashboard.
        notice = Notification.objects.get(recipient=self.zuber)
        self.assertEqual(notice.link, URL)
        self.assertNotIn('\n', notice.message)

    def test_same_day_re_run_overwrites(self):
        self._call()
        out = self._call()
        self.assertEqual(DashboardSnapshot.objects.count(), 1)
        self.assertIn('Overwrote the snapshot row for 2026-11-09', out)

    def test_previous_day_row_is_compared(self):
        DashboardSnapshot.objects.create(snapshot_date=FROZEN_TODAY - timedelta(days=1),
                                         taken_at=NOW - timedelta(days=1),
                                         payload=_payload(), created_by_command='test')
        with mock.patch('projects.management.commands.send_dashboard_snapshot.'
                        'render_snapshot_images', wraps=S.render_snapshot_images) as render:
            out = self._call()
        self.assertIn('previous snapshot: 2026-11-08', out)
        self.assertEqual(render.call_args.args[1]['org']['dc_kwp_number'], 1234)

    def test_previous_day_arrows_are_per_tender_by_program_id(self):
        before = S.collect_snapshot(NOW)
        alpha = before['tender_sections'][str(self.tender_a.pk)]
        next(t for t in alpha['tiles'] if t['key'] == 'blocked')['value'] = 4
        alpha['breakdown']['in_execution'] = 5
        alpha['breakdown']['dcs_overdue'] = 2
        DashboardSnapshot.objects.create(snapshot_date=FROZEN_TODAY - timedelta(days=1),
                                         taken_at=NOW - timedelta(days=1),
                                         payload=before, created_by_command='test')
        out = self._call('--dry-run', '--out-dir', self.dir)
        self.assertIn('Sites in execution 2 (▼ 3) › Mobilized 0', out)
        self.assertIn('0 DCs to confirm, 0 ▼ 2 overdue', out)       # SNAP-1c row arrow
        self.assertRegex(out, r'Blocked tasks\s+1\s+▼ 3')
        self.assertRegex(out, r'Overdue tasks\s+0\s{3,}across')   # unchanged: no arrow

    def test_no_qualifying_tender_saves_the_row_sends_nothing_exit_zero(self):
        type(self.opex_a1).objects.filter(program=self.tender_a).update(program=None)
        self._switch_on()
        with mock.patch('projects.notifications._zeptomail_post') as post:
            out = self._call()
        self.assertIn(S.NO_TENDER_SKIP, out)
        self.assertEqual(DashboardSnapshot.objects.count(), 1)
        self.assertEqual(DashboardSnapshot.objects.get().payload['tender_sections'], {})
        self.assertFalse(NotificationLog.objects.filter(event_code=EVENT).exists())
        self.assertFalse(Notification.objects.exists())
        post.assert_not_called()
        # A dry run says the same and writes no file.
        out = self._call('--dry-run', '--out-dir', self.dir)
        self.assertIn(S.NO_TENDER_SKIP, out)
        self.assertEqual(list(Path(self.dir).glob('*.png')), [])

    def test_sent_email_carries_the_pngs(self):
        self._switch_on()
        with mock.patch('projects.notifications._zeptomail_post',
                        return_value=(True, '')) as post:
            out = self._call()
        self.assertIn('Sent 1 email(s).', out)
        args, kwargs = post.call_args
        self.assertEqual(args[0], 'zuber@example.com')
        self.assertEqual(args[2], 'Site Dashboard – daily snapshot, 9 Nov 2026')
        files = kwargs['attachments']
        self.assertEqual([f['name'] for f in files], ['site-dashboard-2026-11-09-1.png'])
        self.assertIn('The Site Dashboard figures for each tender as at 9 Nov 2026, '
                      '8:00 PM IST are attached (1 image): ALPHA 2 sites.', args[3])
        for item in files:
            self.assertEqual(item['mime_type'], 'image/png')
            self.assertTrue(item['content'].startswith(PNG_SIGNATURE))
        self.assertEqual(self._email_rows(), [('snap_zuber', 'sent', '')])

    def test_master_switch_off_is_skipped_exit_zero(self):
        self._switch_on(master=False)
        out = self._call()
        self.assertIn('skipped: Master switch off.', out)

    def test_failed_send_exits_non_zero(self):
        self._switch_on()
        with mock.patch('projects.notifications._zeptomail_post',
                        return_value=(False, 'HTTP 500: boom')):
            with self.assertRaisesRegex(CommandError, 'failed: HTTP 500: boom'):
                self._call()

    def test_to_sends_to_that_user_only_not_the_named_list(self):
        self._switch_on()
        self.ceo.user.email = 'ceo@example.com'
        self.ceo.user.save(update_fields=['email'])
        with mock.patch('projects.notifications._zeptomail_post', return_value=(True, '')):
            self._call('--to', self.ceo.user.username)
        self.assertEqual(self._email_rows(), [(self.ceo.user.username, 'sent', '')])
        self.assertFalse(Notification.objects.filter(recipient=self.zuber).exists())

    def test_to_a_deactivated_or_unknown_user_is_refused(self):
        with self.assertRaisesRegex(CommandError, 'deactivated'):
            self._call('--to', self.gone_pm.user.username)
        with self.assertRaisesRegex(CommandError, 'no user'):
            self._call('--to', 'nobody_here')

    def test_no_active_ceo_exits_non_zero(self):
        type(self.ceo).objects.filter(role='CEO').update(is_active=False)
        with self.assertRaisesRegex(CommandError, 'snapshot not taken: no active CEO'):
            self._call()
        self.assertFalse(DashboardSnapshot.objects.exists())

    def test_an_empty_named_list_is_skipped(self):
        from .notify_admin import remove_named_recipient
        from .models import NotificationEventRecipient
        row = NotificationEventRecipient.objects.get(event_code=EVENT)
        remove_named_recipient(row, self.admin, 'No longer wanted for the test')
        out = self._call()
        self.assertIn('skipped: nobody to send to', out)


# ---------------------------------------------------------------------------
# 7. The chokepoint stays as it was for every existing caller
# ---------------------------------------------------------------------------

@override_settings(ZEPTOMAIL_API_KEY='k', ZEPTOMAIL_FROM_EMAIL='from@example.com',
                   NOTIFY_REPLY_TO='reply@example.com')
class ChokepointTests(TestCase):

    def _post(self, **kwargs):
        response = mock.Mock(status_code=200, text='')
        with mock.patch('projects.notifications.requests.post',
                        return_value=response) as post:
            ok, _ = _zeptomail_post('to@example.com', 'To', 'Subject', 'Text', '<p>Html</p>',
                                    **kwargs)
        self.assertTrue(ok)
        return post.call_args.kwargs['json']

    def test_payload_without_attachments_is_byte_identical_to_before(self):
        # The exact payload _zeptomail_post built before SNAP-1, key order included
        # (requests serialises the dict in that order).
        before = {
            'from': {'address': 'from@example.com', 'name': 'Horizon Solar'},
            'to': [{'email_address': {'address': 'to@example.com', 'name': 'To'}}],
            'subject': 'Subject',
            'textbody': 'Text',
            'reply_to': [{'address': 'reply@example.com', 'name': 'Horizon Solar PMS'}],
            'htmlbody': '<p>Html</p>',
        }
        self.assertEqual(json.dumps(self._post()), json.dumps(before))
        self.assertNotIn('attachments', self._post(attachments=None))
        self.assertNotIn('attachments', self._post(attachments=[]))

    def test_attachments_are_base64_in_zeptomails_shape(self):
        payload = self._post(attachments=[{'name': 'a.png', 'mime_type': 'image/png',
                                           'content': b'\x89PNG'}])
        self.assertEqual(payload['attachments'],
                         [{'name': 'a.png', 'mime_type': 'image/png', 'content': 'iVBORw=='}])

    def test_an_existing_send_calls_the_provider_exactly_as_before(self):
        person = _profile('snap_cp', 'SCM')
        person.user.email = 'cp@example.com'
        person.user.save(update_fields=['email'])
        SystemSettings.objects.update_or_create(pk=1, defaults={'email_enabled': True})
        with mock.patch('projects.notifications._zeptomail_post',
                        return_value=(True, '')) as post:
            send_notification(person, 'Body', channels=['email'], subject='S',
                              html_message='<p>B</p>')
        self.assertEqual(post.call_args.args,
                         ('cp@example.com', person.user.get_full_name(), 'S', 'Body',
                          '<p>B</p>'))
        self.assertEqual(post.call_args.kwargs, {})

    def test_existing_callers_still_get_the_named_list(self):
        # grn_recorded is the event that opted in before SNAP-1; its caller passes no
        # named_recipients argument, so the Admin-named person is still told.
        admin = _profile('snap_cp_admin', 'Admin')
        named = _profile('snap_cp_named', 'Finance')
        add_named_recipient('grn_recorded', named, admin, 'Finance reconciles receipts')
        values = {k: v for k, v in get_event('grn_recorded').samples().items()
                  if k not in ('link', 'recipient_name')}
        with self.captureOnCommitCallbacks(execute=True):
            N.notify('grn_recorded', recipients=[], values=values)
        self.assertTrue(Notification.objects.filter(recipient=named).exists())

    def test_named_recipients_false_skips_the_list_for_that_send_only(self):
        # SNAP-2: notify() now refuses the snapshot event (command_only), so the notify()
        # keyword is shown on grn_recorded, the other named-list event; the snapshot's
        # own --to path is CommandTests.test_to_sends_to_that_user_only_not_the_named_list.
        code = 'grn_recorded'
        admin = _profile('snap_cp_admin2', 'Admin')
        named = _profile('snap_cp_named2', 'Finance')
        other = _profile('snap_cp_other', 'SCM')
        add_named_recipient(code, named, admin, 'Finance reconciles receipts')
        values = {k: v for k, v in get_event(code).samples().items()
                  if k not in ('link', 'recipient_name')}
        with self.captureOnCommitCallbacks(execute=True):
            N.notify(code, recipients=[other], values=values, named_recipients=False)
        self.assertFalse(Notification.objects.filter(recipient=named).exists())
        self.assertTrue(Notification.objects.filter(recipient=other).exists())
        with self.captureOnCommitCallbacks(execute=True):
            N.notify(code, recipients=[], values=values)
        self.assertTrue(Notification.objects.filter(recipient=named).exists())

    def test_only_the_snapshot_command_passes_the_new_arguments(self):
        root = Path(__file__).resolve().parent
        callers = set()
        for path in root.rglob('*.py'):
            if path.name.startswith('tests') or 'migrations' in path.parts:
                continue
            text = path.read_text(encoding='utf-8')
            if re.search(r"named_recipients['\"]?\s*[:=]\s*False", text) \
                    or re.search(r'\battachments=attachments\b', text):
                callers.add(path.relative_to(root).as_posix())
        # notify.py and notifications.py hand the arguments on; the command is the only
        # place that starts them.
        self.assertEqual(callers, {'notify.py', 'notifications.py',
                                   'management/commands/send_dashboard_snapshot.py', 'management/commands/send_pms_daily.py',
                                   'management/commands/send_new_leads.py'})

    def test_the_event_is_registered_paused_not_deferred_named(self):
        event = get_event(EVENT)
        # SNAP-2: WhatsApp added; command_only is what lets it stay not deferred.
        self.assertEqual((event.channels, event.default_state, event.deferred,
                          event.named_recipients, event.command_only),
                         (('email', 'whatsapp'), 'paused', False, True, True))
