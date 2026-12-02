"""
RPT-B2b — reports 2 and 3 on the Reports shell: "Active projects, tenders & sites" and
"Site activities by type".

WHAT THIS PINS (each test fails if its rule is wrong)
    Access        as B2a: CEO, Admin and System Admin open both; every other role gets the
                  403 page; anonymous goes to /login/; both cards are on /reports/
    Periods       every period key renders both reports
    Tiles         the as-of-now tile (Gone quiet) never shows a comparison (D4, ruling 8)
    Tenders       Residential and CAPEX (standalone) rows are listed; a tender with no
                  active site reads 0 and 0% and sorts first among those in execution;
                  Drafts never count in execution figures
    Gone quiet    the page's rows and days equal the Site Dashboard's quiet_days (D3)
    Categories    the category rows add up to the type tiles, which equal the site actions
    Attendance    an attendance-only site is in table 4 and is not an active site
    Queries       the same count for 3 sites and 30, and for 1 day and 92 (D8)
    Parity        the tiles equal report_data_check's figures for the same day
    Edge cases    bulk-only site; Draft activity; never-active site; site-less action;
                  long lists past 25 / 30 go inside a closed <details>

Run with:
    python manage.py test projects.tests_report_pages_b2b --settings=solarpms.test_settings
"""
import re
from datetime import date, timedelta
from io import StringIO

from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from .site_dashboard import QUIET_DAYS, build_site_cards
from .tests_report_foundations import DAY, B2bFixture, ist
from .tests_report_pages import REFUSED_ROLES, REPORT_ROLES, PagesFixture

SITES_URL = '/reports/active-sites/'
TYPES_URL = '/reports/site-activity/'
DAY_PARAMS = {'period': 'date', 'date': DAY.isoformat()}
RANGE_92 = {'period': 'range', 'from': (DAY - timedelta(days=91)).isoformat(),
            'to': DAY.isoformat()}
LONG_AGO = date(2026, 10, 1)


def tiles(html):
    """{label: (value text, detail text)} from the rendered tiles, tags stripped. Values
    stay text: "Tenders with an active site" reads "x of y"."""
    found = {}
    for block in re.findall(r'<div class="tile[^"]*">(.*?)\n</div>', html, re.S):
        label = re.search(r'<div class="l">(.*?)</div>', block, re.S).group(1)
        value = re.search(r'<div class="v">(.*?)</div>', block, re.S).group(1).strip()
        lines = re.findall(r'<div class="d">(.*?)</div>', block, re.S)
        text = ' '.join(re.sub(r'<[^>]+>', ' ', line) for line in lines)
        found[label.replace('&amp;', '&')] = (value, ' '.join(text.split()))
    return found


def section(html, heading_id):
    """The HTML of one <section> by its heading id."""
    return re.search(rf'<section class="tcard" aria-labelledby="{heading_id}">(.*?)</section>',
                     html, re.S).group(1)


def cells(fragment, label):
    """The text of every <td data-l="label"> in `fragment`, tags stripped."""
    return [' '.join(re.sub(r'<[^>]+>', ' ', c).split())
            for c in re.findall(rf'<td data-l="{label}"[^>]*>(.*?)</td>', fragment, re.S)]


class B2bPages(PagesFixture, B2bFixture):

    def _get(self, url, params=None, role='CEO'):
        response = self.client_for(self.people[role]).get(url, params or DAY_PARAMS)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def _activated(self, moment=None, **fields):
        return super()._activated(moment or ist(LONG_AGO, 9), **fields)


class AccessTests(B2bPages):

    def test_the_three_roles_open_both_reports(self):
        for role in REPORT_ROLES:
            client = self.client_for(self.people[role])
            for url in (SITES_URL, TYPES_URL):
                self.assertEqual(client.get(url).status_code, 200, (role, url))

    def test_every_other_role_gets_the_403_page(self):
        for role in REFUSED_ROLES:
            client = self.client_for(self.people[role])
            for url in (SITES_URL, TYPES_URL):
                self.assertEqual(client.get(url).status_code, 403, (role, url))

    def test_anonymous_is_sent_to_sign_in(self):
        from django.test import Client
        client = Client(SERVER_NAME='localhost')
        for url in (SITES_URL, TYPES_URL):
            self.assertRedirects(client.get(url), '/login/', fetch_redirect_response=False)

    def test_both_cards_are_on_the_reports_page(self):
        html = self._get('/reports/', {})
        for title, url in (('Active projects, tenders &amp; sites', SITES_URL),
                           ('Site activities by type', TYPES_URL)):
            self.assertIn(f'<h3>{title}</h3>', html)
            self.assertIn(f'action="{url}"', html)


class PeriodTests(B2bPages):

    def test_every_period_renders_both_reports(self):
        self._log(self._site(), self.pm, ist(DAY, 10))
        for params in ({'period': 'today'}, {'period': 'yesterday'}, {'period': 'week'},
                       {'period': 'month'}, DAY_PARAMS, RANGE_92):
            for url in (SITES_URL, TYPES_URL):
                html = self._get(url, params)
                self.assertNotIn('{%', html, (url, params))
                self.assertNotIn('{#', html, (url, params))


class ActiveSitesPageTests(B2bPages):

    def test_the_gone_quiet_tile_is_as_of_now_with_no_comparison(self):
        self._activated()
        found = tiles(self._get(SITES_URL))
        value, detail = found[f'Gone quiet {QUIET_DAYS}+ days']
        self.assertEqual(value, '1')
        self.assertIn('as of now', detail)
        self.assertNotIn('vs ', detail)
        self.assertIn('vs ', found['Active sites in execution'][1])

    def test_residential_and_capex_rows_are_listed(self):
        self._site(project_type='Residential', code=None)
        self._site(project_type='CAPEX')
        self._site(program=self._program('MPUVNL', 'MPUVL'))
        labels = cells(section(self._get(SITES_URL), 't-tender'), 'Tender')
        self.assertEqual(sorted(labels), ['CAPEX (standalone)', 'MPUVNL', 'Residential'])

    def test_a_tender_with_no_active_site_reads_0_and_0_pct_first(self):
        # Edge case 1.
        busy = self._site(program=self._program('Busy'))
        self._log(busy, self.pm, ist(DAY, 10))
        self._site(program=self._program('Idle'))
        self._site(program=self._program('Design only'), status='Draft')
        table = section(self._get(SITES_URL), 't-tender')
        self.assertEqual(cells(table, 'Tender'), ['Idle', 'Busy', 'Design only'])
        self.assertEqual(cells(table, 'Active %'), ['0%', '100%', '—'])

    def test_a_draft_with_activity_is_design_active_never_in_execution(self):
        # Edge case 3.
        draft = self._site(program=self._program('T'), status='Draft')
        self._log(draft, self.designer, ist(DAY, 10), code='design_qc_passed')
        html = self._get(SITES_URL)
        found = tiles(html)
        self.assertEqual(found['Active sites in execution'][0], '0')
        self.assertEqual(found['Active sites in design (Draft)'][0], '1')
        table = section(html, 't-tender')
        self.assertEqual((cells(table, 'In execution'), cells(table, 'Active'),
                          cells(table, 'Design active')), (['0'], ['0'], ['1']))
        self.assertEqual(cells(section(html, 't-most'), 'Stage'), ['Design'])

    def test_a_site_active_only_through_bulk_is_not_active(self):
        # Edge case 2.
        self._batch(self.designer, ist(DAY, 10), 12, sites=[self._site() for _ in range(12)])
        html = self._get(SITES_URL)
        self.assertEqual(tiles(html)['Active sites in execution'][0], '0')
        self.assertIn('No site had a recorded action', section(html, 't-most'))

    def test_who_was_active_names_people_and_system(self):
        site = self._site()
        self._log(site, self.pm, ist(DAY, 9))
        self._log(site, self.pm, ist(DAY, 10))
        self._log(site, None, ist(DAY, 11), code='')
        self.assertEqual(cells(section(self._get(SITES_URL), 't-most'), 'Who'),
                         ['Rpt_Pm Test (2) · System (1)'])

    def test_gone_quiet_equals_the_site_dashboard(self):
        old = self._site()
        self._log(old, self.pm, ist(LONG_AGO, 9))
        never = self._activated()                               # edge case 4
        recent = self._site()
        # Gone quiet is "as of now" (the real IST day), not as of DAY: activity on DAY itself
        # aged past QUIET_DAYS on 2 Dec 2026 and this site turned quiet (found in DW-12).
        # Yesterday, relative to the real day, keeps it recent whenever the suite runs.
        self._log(recent, self.pm, ist(timezone.localdate() - timedelta(days=1), 9))
        self._activated(status='Draft')                          # Drafts are left out
        cards = build_site_cards(self.ceo.user)
        expected = {c.code: c.quiet_days for c in cards
                    if not c.is_draft and c.quiet_days >= QUIET_DAYS}
        table = section(self._get(SITES_URL), 't-quiet')
        shown = dict(zip([c.split()[0] for c in cells(table, 'Site')],
                         [int(d) for d in cells(table, 'Days quiet')]))
        self.assertEqual(shown, expected)
        self.assertEqual(set(shown), {old.site_code, never.site_code})
        self.assertIn('No activity yet', table)

    def test_long_lists_go_inside_a_closed_details(self):
        # Edge case 6 (on screen): rows past the first 25 / 30 sit in <details> with no
        # `open`, so a print with them closed is collapsed. The printed look is manual.
        # Five minutes apart: 27 same-second rows by one person would be a bulk action.
        # Each of the 27 also gets a row yesterday (relative to the real day), so none of
        # them is in Gone quiet, which is "as of now": with DAY's row alone they aged past
        # QUIET_DAYS on 2 Dec 2026 and joined the 32 below (found in DW-12). Yesterday is
        # outside DAY, so the Most active table for DAY is unchanged.
        yesterday = timezone.localdate() - timedelta(days=1)
        for i in range(27):
            site = self._site()
            self._log(site, self.pm, ist(DAY, 8) + timedelta(minutes=5 * i))
            self._log(site, self.pm, ist(yesterday, 8) + timedelta(minutes=5 * i))
        for _ in range(32):
            self._activated()
        html = self._get(SITES_URL)
        most, quiet = section(html, 't-most'), section(html, 't-quiet')
        self.assertIn('<details class="more"><summary>Show 2 more sites</summary>', most)
        self.assertIn('<details class="more"><summary>Show 2 more sites</summary>', quiet)
        self.assertEqual(len(cells(most.split('<details')[0], 'Site')), 25)
        self.assertEqual(len(cells(quiet.split('<details')[0], 'Site')), 30)

    def test_the_tiles_equal_report_data_check(self):
        program = self._program('P')
        self._log(self._site(program=program), self.pm, ist(DAY, 10))
        self._log(self._site(status='Draft'), self.designer, ist(DAY, 11))
        self._batch(self.designer, ist(DAY, 12), 10)
        out = StringIO()
        call_command('report_data_check', '--date', DAY.isoformat(), stdout=out)
        total, execution, design = map(int, re.search(
            r'ACTIVE SITES: (\d+) = (\d+) in execution \+ (\d+) in design', out.getvalue()).groups())
        found = tiles(self._get(SITES_URL))
        self.assertEqual((found['Active sites in execution'][0],
                          found['Active sites in design (Draft)'][0]),
                         (str(execution), str(design)))
        self.assertEqual((total, execution, design), (2, 1, 1))


class SiteActivityPageTests(B2bPages):

    def _spread(self):
        for project_type, codes in (('Residential', ('task_status_done', 'due_date_changed')),
                                    ('OPEX', ('design_qc_passed', 'dc_created', 'issue_created')),
                                    ('CAPEX', ('pm_assigned',))):
            site = self._site(project_type=project_type,
                              code=None if project_type == 'Residential' else 'auto')
            for i, code in enumerate(codes):
                self._log(site, self.pm, ist(DAY, 9, i), code=code)

    def test_categories_add_up_to_the_type_tiles(self):
        self._spread()
        html = self._get(TYPES_URL)
        found = tiles(html)
        table = section(html, 't-cat')
        rows = re.findall(r'<tr( class="[^"]*")?>(.*?)</tr>', table.split('<tbody>')[1], re.S)
        totals = {'Residential': 0, 'RESCO': 0, 'CAPEX': 0}
        for css, row in rows:
            if css:
                continue          # the All actions row and the attendance row
            for label in totals:
                totals[label] += int(cells(row, label)[0])
        for label, n in totals.items():
            self.assertEqual(found[f'{label} actions'][0], str(n))
        self.assertEqual(totals, {'Residential': 2, 'RESCO': 3, 'CAPEX': 1})
        # And the type totals are report 2's site actions.
        actions = sum(int(a) for a in cells(section(self._get(SITES_URL), 't-most'), 'Actions'))
        self.assertEqual(actions, sum(totals.values()))

    def test_an_attendance_only_site_is_in_table_4_and_not_active(self):
        quiet = self._site(code='ATT1')
        self._attend(quiet, self.se, DAY, ist(DAY, 9))
        busy = self._site(code='BUSY')
        self._attend(busy, self.se, DAY, ist(DAY, 9))
        self._log(busy, self.pm, ist(DAY, 10))
        html = self._get(TYPES_URL)
        table = section(html, 't-att')
        self.assertEqual([c.split()[0] for c in cells(table, 'Site')], ['ATT1'])
        self.assertEqual(cells(table, 'Man-days'), ['5'])
        self.assertEqual(tiles(html)['Sites with attendance only'][0], '1')
        self.assertIn('Attendance entries (not counted above)', html)
        sites_html = self._get(SITES_URL)
        self.assertEqual([c.split()[0] for c in cells(section(sites_html, 't-most'), 'Site')],
                         ['BUSY'])

    def test_an_action_with_no_site_is_in_no_site_figure(self):
        # Edge case 5.
        self._log(None, self.pm, ist(DAY, 9), code='design_boq_item_created')
        found = tiles(self._get(TYPES_URL))
        self.assertEqual([found[f'{t} actions'][0] for t in ('Residential', 'RESCO', 'CAPEX')],
                         ['0', '0', '0'])

    def test_the_other_row_lists_its_codes(self):
        self._log(self._site(), self.pm, ist(DAY, 9), code='mystery_code')
        self.assertIn('mystery_code 1', section(self._get(TYPES_URL), 't-cat'))


class QueryBudgetTests(B2bPages):

    def _count(self, url, params):
        client = self.client_for(self.people['CEO'])
        client.get(url, params)            # warm the session so both counts are alike
        with CaptureQueriesContext(connection) as ctx:
            response = client.get(url, params)
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries)

    def _spread(self, n_sites, days):
        for i in range(n_sites):
            site = self._site(program=self._program(f'Tender {i % 3}') if i % 2 else None)
            # Minutes apart, so the rows are single actions, not one bulk batch.
            moment = ist(DAY - timedelta(days=i % days), 8) + timedelta(minutes=5 * i)
            self._log(site, self.pm, moment)
            task = self._phase_task(site, 1 + i % 4)
            self._event(site, self.designer, moment + timedelta(minutes=2), 'task_assigned',
                        'Task', task.pk)
            self._attend(site, self.se, moment.date(), moment)
            self._task(site, self.se)
            self._activated()

    def test_the_same_for_3_sites_and_30_sites(self):
        for url in (SITES_URL, TYPES_URL):
            self._spread(3, 1)
            small = self._count(url, DAY_PARAMS)
            self._spread(27, 1)
            self.assertEqual(self._count(url, DAY_PARAMS), small, url)

    def test_the_same_for_1_day_and_92_days(self):
        self._spread(30, 92)
        for url in (SITES_URL, TYPES_URL):
            self.assertEqual(self._count(url, DAY_PARAMS), self._count(url, RANGE_92), url)
