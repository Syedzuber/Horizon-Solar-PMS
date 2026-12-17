"""
FIN-P-B5 — four project columns on the EPC report: Location, Status, Responsible BD and
Completed On, after Finance's columns on the page (after Lot margin %) and in the Excel.

Pins: each column filled, and each "Not set" / "Not recorded" / "—" case; the completed
rule (CX-B3 P5: the site's status is Completed; before CX-B3 it was an active handover
record OR the Customer Handover task Done) gives "Completed" and a "—" BD; Completed On
is the site's completion date (commissioned_at) — "Not recorded" without one, a record
or a Done task alone completes nothing, and the date is marked "(not confirmed)" only
where the active record holds the same date pre-filled (Q4); a customer added by hand;
a deleted site still read; a BD with no full name; the facts read live and never stored
(P1); the Excel read back (header order, a filled row, a confirmed date as a real date,
the closing rows blank in the four); the page's column order and its "From PMS" label;
Completion Deadline absent (left out, 12 Dec); the upload sheet's header and a B2b round
trip unchanged (P10); the query count at 1 and at 20 customers; and the page refused to a
PM, a Site Engineer, a BD and an SCM user (F11, S7).
"""
import datetime
from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from . import epc_profit_upload as upload
from .epc_profit import (
    DASH, NOT_RECORDED, NOT_SET, PROJECT_COLUMNS, REPORT_COLUMNS,
    profit_report,
)
from .models import EpcProfitHistory, EpcProfitRecord, Project, ResidentialHandover, Task
from .tests_epc_profit import _profile
from .tests_epc_profit_report import EXCEL, PAGE, ReportBase, _client
from .tests_epc_profit_upload import UploadBase

MARCH_12 = datetime.date(2026, 3, 12)
#: The Excel's columns: Finance's ten, then the four (Lot margin % is the page's alone).
FIRST_FACT_COLUMN = len(REPORT_COLUMNS) + 1
LAST_COLUMN = len(REPORT_COLUMNS) + len(PROJECT_COLUMNS)


class FactsBase(ReportBase):

    def setUp(self):
        super().setUp()
        self.bd = _profile('rp_bd_named', 'BD')         # full name "Rp_Bd_Named Test"
        self._files = 0

    def site_of(self, rec):
        return Project.objects.get(pk=rec.project_id)

    def set_site(self, rec, **fields):
        Project.objects.filter(pk=rec.project_id).update(**fields)

    def complete(self, rec, day=MARCH_12):
        """CX-B3 P5: the site marked Completed, on `day` (None: no date recorded)."""
        self.set_site(rec, status='Commissioned', commissioned_at=day)

    def record_handover(self, rec, day=MARCH_12, *, prefilled=False, withdrawn=False):
        self._files += 1
        n = self._files
        row = ResidentialHandover.objects.create(
            project_id=rec.project_id, commissioning_date=day, net_meter_date=day,
            commissioning_date_prefilled=prefilled,
            net_meter_document_name='n.pdf', net_meter_document_bucket='b',
            net_meter_document_path=f'handover/{rec.project_id}/n{n}.pdf',
            customer_rep_name='R', customer_signed_sheet_name='s.png',
            customer_signed_sheet_bucket='b',
            customer_signed_sheet_path=f'handover/{rec.project_id}/s{n}.png',
            amc_type=ResidentialHandover.AMC_NONE, recorded_by=self.admin)
        if withdrawn:
            ResidentialHandover.objects.filter(pk=row.pk).update(
                withdrawn_at=timezone.now(), withdrawn_by=self.admin,
                withdraw_reason='Wrong date')
        return row

    def facts(self, name):
        return next(ln.facts for ln in profit_report().lines if ln.name == name)

    def page_cells(self, rec):
        """{data attribute: text} of the customer's row on the page."""
        html = self.page().content.decode()
        start = html.index(f'data-line="{self.serial(rec)}"')
        row = html[start:html.index('</tr>', start)]
        out = {}
        for key in ('location', 'status', 'bd', 'completed-on'):
            at = row.index(f'data-{key}>') + len(f'data-{key}>')
            out[key] = row[at:row.index('</td>', at)]
        return out

    def serial(self, rec):
        return next(ln.serial for ln in profit_report().lines if ln.record.pk == rec.pk)

    def excel_row(self, rec):
        _response, wb = self.workbook()
        ws = wb.active
        for r in range(4, ws.max_row + 1):
            if ws.cell(r, 2).value == rec.customer_name:
                return ws, r
        raise AssertionError(f'{rec.customer_name} is not in the Excel')


# ---------------------------------------------------------------------------
# 1. Each column, and each blank
# ---------------------------------------------------------------------------

class ColumnTests(FactsBase):

    def test_a_site_in_progress_shows_city_status_bd_and_not_recorded(self):
        rec = self.customer('Kapil Acharya')
        self.set_site(rec, bd=self.bd)
        f = self.facts('Kapil Acharya')
        self.assertEqual((f.location, f.status, f.bd, f.completed_on_text),
                         ('Jaipur', 'Active', 'Rp_Bd_Named Test', NOT_RECORDED))
        self.assertFalse(f.completed)
        self.assertEqual(self.page_cells(rec), {
            'location': 'Jaipur', 'status': 'Active', 'bd': 'Rp_Bd_Named Test',
            'completed-on': NOT_RECORDED})

    def test_blank_city_and_no_bd_say_not_set_in_progress(self):
        rec = self.customer('Kapil Acharya')
        self.set_site(rec, city='  ')
        f = self.facts('Kapil Acharya')
        self.assertEqual((f.location, f.bd), (NOT_SET, NOT_SET))

    def test_the_city_is_shown_as_typed(self):
        # P3: no cleaning this session.
        rec = self.customer('Kapil Acharya')
        self.set_site(rec, city='Rohini, West Delhi')
        self.assertEqual(self.facts('Kapil Acharya').location, 'Rohini, West Delhi')

    def test_status_is_the_project_status_label(self):
        rec = self.customer('Kapil Acharya')
        # CX-B1 (A8): the stored value Commissioned is shown as "Completed"; the column
        # follows the project's own status label, so it changes with it.
        for status, label in (('In Progress', 'In Progress'), ('On Hold', 'On Hold'),
                              ('Draft', 'Draft'), ('Commissioned', 'Completed')):
            self.set_site(rec, status=status)
            self.assertEqual(self.facts('Kapil Acharya').status, label)

    def test_a_bd_with_no_full_name_shows_the_username(self):
        # The pattern everywhere else (site_bd, epc_profit._person): full name, else username.
        rec = self.customer('Kapil Acharya')
        bare = _profile('bare_bd', 'BD')
        bare.user.first_name = bare.user.last_name = ''
        bare.user.save(update_fields=['first_name', 'last_name'])
        self.set_site(rec, bd=bare)
        self.assertEqual(self.facts('Kapil Acharya').bd, 'bare_bd')

    def test_completion_deadline_is_not_a_column(self):
        # Left out on 12 Dec: target_commissioning_date holds Zoho's deal close date.
        self.customer('Kapil Acharya')
        self.assertNotIn('Completion Deadline', PROJECT_COLUMNS)
        self.assertNotIn('Completion Deadline', self.page().content.decode())


# ---------------------------------------------------------------------------
# 2. The completed rule and Completed On
# ---------------------------------------------------------------------------

class CompletedTests(FactsBase):
    """CX-B3 P5: Completed is the site's status; Completed On its commissioned_at."""

    def test_a_completed_site_shows_completed_with_its_date(self):
        rec = self.customer('Kapil Acharya')
        self.complete(rec)
        f = self.facts('Kapil Acharya')
        self.assertTrue(f.completed)
        self.assertEqual((f.status, f.bd, f.completed_on, f.completed_on_text),
                         ('Completed', DASH, MARCH_12, '12 Mar 2026'))
        ws, r = self.excel_row(rec)
        cell = ws.cell(r, LAST_COLUMN)
        self.assertEqual(cell.value, datetime.datetime(2026, 3, 12))   # P9: a real date
        self.assertEqual(cell.number_format, 'd mmm yyyy')

    def test_a_completed_site_with_no_date_is_not_recorded(self):
        rec = self.customer('Kapil Acharya')
        self.complete(rec, day=None)
        f = self.facts('Kapil Acharya')
        self.assertTrue(f.completed)
        self.assertEqual((f.status, f.completed_on, f.completed_on_text),
                         ('Completed', None, NOT_RECORDED))
        ws, r = self.excel_row(rec)
        self.assertEqual(ws.cell(r, LAST_COLUMN).value, NOT_RECORDED)

    def test_a_completed_site_keeps_its_bd_name(self):
        rec = self.customer('Kapil Acharya')
        self.set_site(rec, bd=self.bd)
        self.complete(rec)
        self.assertEqual(self.facts('Kapil Acharya').bd, 'Rp_Bd_Named Test')

    def test_a_prefilled_record_date_is_marked_not_confirmed_and_is_text_in_the_excel(self):
        # Q4: the day-one command copied 043's pre-filled record date to the site.
        rec = self.customer('Kapil Acharya')
        self.complete(rec)
        self.record_handover(rec, prefilled=True)
        f = self.facts('Kapil Acharya')
        self.assertEqual(f.completed_on_text, '12 Mar 2026 (not confirmed)')
        self.assertTrue(f.completed_on_prefilled)
        self.assertEqual(self.page_cells(rec)['completed-on'], '12 Mar 2026 (not confirmed)')
        ws, r = self.excel_row(rec)
        cell = ws.cell(r, LAST_COLUMN)
        self.assertEqual(cell.value, '12 Mar 2026 (not confirmed)')
        self.assertEqual(cell.data_type, 's')

    def test_the_mark_needs_the_same_date_on_an_active_record(self):
        rec = self.customer('Kapil Acharya')
        self.complete(rec)
        self.record_handover(rec, datetime.date(2026, 2, 1), prefilled=True)
        self.assertEqual(self.facts('Kapil Acharya').completed_on_text, '12 Mar 2026')
        ResidentialHandover.objects.all().delete()
        self.record_handover(rec, prefilled=True, withdrawn=True)
        self.assertEqual(self.facts('Kapil Acharya').completed_on_text, '12 Mar 2026')

    def test_a_record_alone_does_not_complete_the_site(self):
        rec = self.customer('Kapil Acharya')
        self.record_handover(rec)
        f = self.facts('Kapil Acharya')
        self.assertFalse(f.completed)
        self.assertEqual((f.status, f.bd, f.completed_on_text), ('Active', NOT_SET, NOT_RECORDED))

    def test_completed_on_is_the_sites_date_not_the_records(self):
        rec = self.customer('Kapil Acharya')
        self.complete(rec)
        self.record_handover(rec, datetime.date(2026, 2, 1))
        self.assertEqual(self.facts('Kapil Acharya').completed_on, MARCH_12)

    def test_a_done_handover_task_alone_does_not_complete_the_site(self):
        # Never a task's completed_at (P7), and since CX-B3 never the task's status either.
        rec = self.customer('Kapil Acharya')
        self.handover(self.site_of(rec))
        Task.objects.filter(phase__project_id=rec.project_id).update(
            completed_at=timezone.now())
        f = self.facts('Kapil Acharya')
        self.assertFalse(f.completed)
        self.assertEqual((f.status, f.bd, f.completed_on, f.completed_on_text),
                         ('Active', NOT_SET, None, NOT_RECORDED))


# ---------------------------------------------------------------------------
# 3. No site, a deleted site, read live
# ---------------------------------------------------------------------------

class SiteTests(FactsBase):

    def test_a_customer_added_by_hand_shows_dashes(self):
        rec = self.customer('Walk In', site=False)
        f = self.facts('Walk In')
        self.assertEqual((f.location, f.status, f.bd, f.completed_on_text),
                         (DASH, DASH, DASH, DASH))
        ws, r = self.excel_row(rec)
        self.assertEqual([ws.cell(r, c).value for c in range(FIRST_FACT_COLUMN, LAST_COLUMN + 1)],
                         [DASH] * 4)

    def test_a_deleted_sites_facts_are_still_read(self):
        rec = self.customer('Kapil Acharya')
        self.complete(rec)
        self.set_site(rec, is_deleted=True, city='Agra', bd=self.bd)
        line = next(ln for ln in profit_report().lines if ln.name == 'Kapil Acharya')
        self.assertTrue(line.project_deleted)
        self.assertEqual((line.facts.location, line.facts.status, line.facts.bd,
                          line.facts.completed_on),
                         ('Agra', 'Completed', 'Rp_Bd_Named Test', MARCH_12))

    def test_facts_are_read_live_and_never_stored(self):
        # P1: a change on the site shows at once; the record, its history and the F6
        # comparison do not move.
        rec = self.customer('Kapil Acharya')
        before = (list(EpcProfitRecord.objects.values_list('pk', 'updated_at')),
                  EpcProfitHistory.objects.count())
        self.assertEqual(self.facts('Kapil Acharya').location, 'Jaipur')
        self.set_site(rec, city='Udaipur', bd=self.bd)
        line = next(ln for ln in profit_report().lines if ln.name == 'Kapil Acharya')
        self.assertEqual((line.facts.location, line.facts.bd), ('Udaipur', 'Rp_Bd_Named Test'))
        self.assertEqual(line.pms_changes, ())
        self.page()
        self.workbook()
        self.assertEqual((list(EpcProfitRecord.objects.values_list('pk', 'updated_at')),
                          EpcProfitHistory.objects.count()), before)


# ---------------------------------------------------------------------------
# 4. The Excel and the page layout
# ---------------------------------------------------------------------------

class LayoutTests(FactsBase):

    def test_excel_headers_a_filled_row_and_blank_closing_rows(self):
        kapil, ekansh = self.kapil_and_ekansh()
        self.set_site(kapil, bd=self.bd, city='Jodhpur')
        self.complete(ekansh)
        _response, wb = self.workbook()
        ws = wb.active
        self.assertEqual(tuple(ws.cell(3, c).value for c in range(1, LAST_COLUMN + 1)),
                         REPORT_COLUMNS + ('Location', 'Status', 'Responsible BD',
                                           'Completed On'))
        self.assertIsNone(ws.cell(3, LAST_COLUMN + 1).value)
        _ws, r = self.excel_row(kapil)
        self.assertEqual([ws.cell(r, c).value for c in range(FIRST_FACT_COLUMN, LAST_COLUMN + 1)],
                         ['Jodhpur', 'Active', 'Rp_Bd_Named Test', NOT_RECORDED])
        self.assertTrue(all(ws.cell(r, c).data_type == 's'
                            for c in range(FIRST_FACT_COLUMN, LAST_COLUMN + 1)))
        _ws, r = self.excel_row(ekansh)
        self.assertEqual(ws.cell(r, FIRST_FACT_COLUMN + 1).value, 'Completed')
        total = next(r for r in range(4, ws.max_row + 1) if ws.cell(r, 2).value == 'Total')
        for row in (total, total + 1):          # Total, then "Avg gross margin per kW"
            self.assertEqual([ws.cell(row, c).value
                              for c in range(FIRST_FACT_COLUMN, LAST_COLUMN + 1)], [None] * 4)
        self.assertEqual(ws.cell(total + 1, 2).value, 'Avg gross margin per kW')

    def test_page_columns_come_after_lot_margin_under_from_pms(self):
        self.customer('Kapil Acharya')
        html = self.page().content.decode()
        self.assertIn('data-from-pms>From PMS</th>', html)
        positions = [html.index(f'>{label}</th>') for label in
                     ('Average Margin', 'Lot margin %', 'Location', 'Status',
                      'Responsible BD', 'Completed On')]
        self.assertEqual(positions, sorted(positions))


# ---------------------------------------------------------------------------
# 5. Queries and access
# ---------------------------------------------------------------------------

class QueryAndAccessTests(FactsBase):

    def counts(self):
        client = _client(self.head)
        out = []
        for url in (PAGE, EXCEL):
            client.get(url)                     # warm the session
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(client.get(url).status_code, 200)
            out.append(len(ctx))
        return out

    def test_query_count_is_flat_at_1_and_20_customers(self):
        first = self.customer('Customer 0')
        self.set_site(first, bd=self.bd)
        self.complete(first)
        self.record_handover(first)
        one = self.counts()
        for i in range(1, 20):
            rec = self.customer(f'Customer {i}', size=str(3 + i % 5))
            if i % 3 == 0:
                self.set_site(rec, bd=self.bd)
            if i % 4 == 0:
                self.complete(rec)
                self.record_handover(rec, prefilled=i % 8 == 0)
            if i % 5 == 0:
                self.handover(self.site_of(rec))
        self.assertEqual(len(profit_report().lines), 20)
        twenty = self.counts()
        print(f'\nFIN-P-B5 EPC report queries (page, excel), 1 / 20 customers: {one} / {twenty}')
        self.assertEqual(one, [9, 7])           # B3/B4's 8 and 6, plus one (accepted 12 Dec)
        self.assertEqual(twenty, one)
        with self.assertNumQueries(4):
            profit_report()

    def test_no_line_with_a_site_skips_the_extra_query(self):
        # A site not yet confirmed keeps entry_rows() at its three queries; the only line
        # is hand-added, so the project columns need no read.
        self.customer('Not Confirmed', confirmed=False)
        self.customer('Walk In', site=False)
        self.assertEqual([ln.name for ln in profit_report().lines], ['Walk In'])
        with self.assertNumQueries(3):
            profit_report()

    def test_pm_site_engineer_bd_and_scm_are_still_refused(self):
        rec = self.customer('Kapil Acharya')
        self.set_site(rec, bd=self.refused['BD'])
        for role in ('PM', 'Site Engineer', 'BD', 'SCM'):
            client = _client(self.refused[role])
            for url in (PAGE, EXCEL):
                response = client.get(url)
                self.assertEqual(response.status_code, 403, (role, url))
                self.assertNotIn('Kapil Acharya', response.content.decode(errors='ignore'))


# ---------------------------------------------------------------------------
# 6. The upload sheet does not change (P10)
# ---------------------------------------------------------------------------

class UploadSheetUnchangedTests(UploadBase):

    def test_sheet_header_is_unchanged(self):
        _wb, ws = self.sheet(self.download())
        self.assertEqual([ws.cell(1, c).value for c in range(1, ws.max_column + 1)],
                         ['PMS Project Code', 'Customer Name', 'Month', 'Capacity (kW)',
                          'Order Amount Including GST', 'Direct Cost', 'All Costs In',
                          'Row version'])

    def test_round_trip_still_works_on_a_site_with_project_facts(self):
        bd = _profile('up_bd_named', 'BD')
        Project.objects.filter(pk=self.a.pk).update(bd=bd, city='Rohini, West Delhi')
        response = self.preview(self.fill(self.download(), {
            self.a: {'month': 'May-26', 'cost': 150000, 'all_in': 'Yes'}}))
        self.assertEqual(self.plan(response).errors, [])
        self.apply(self.token(response))
        rec = EpcProfitRecord.objects.get(project=self.a)
        self.assertEqual((rec.advance_month, rec.direct_cost, rec.direct_cost_complete),
                         (datetime.date(2026, 5, 1), Decimal('150000.00'), True))
