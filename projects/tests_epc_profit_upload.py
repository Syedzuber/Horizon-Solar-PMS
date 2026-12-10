"""
FIN-P-B2b — the Excel upload of EPC costs (epc_profit_upload, views_epc_profit.epc_upload_*).

Pins: every role on every URL, GET and POST; download -> fill -> upload writes the right
figures and sources, and the same file again says "No change"; every J7 skip and error,
all errors listed together, and one error among good rows writing nothing; a row changed
between download and upload, and between preview and apply; months (list text, "May
2026", a date on the 1st and on the 26th, a future month, 2019); blank never clearing;
J10; J11 (₹, commas, a formula's saved result, a formula with none); a name starting
with "=" coming back as text; confirmed rows never changed; a tampered Apply refused; a
failure on the last row writing nothing; a fixed query count for the preview and a fixed
growth per row for Apply; no ActivityLog or StatusTransition row. Plus Zuber's approval
rulings 1b (name mismatch), 1c (flags), 1d (the tick, on the server, including a block of
ten customers pasted one row down), 5 (not open for filling) and the numeric row version.
FIN-P-B4 K6: amounts with more than two decimals rounded half up to paise and shown as
rounded; a size never rounded; the writer still strict.

Every refusal test checks the database afterwards, not just the page: a message on screen
is not evidence that nothing was written (the BOQ upload precedent).
"""
import datetime
import html as html_lib
import re
import zipfile
from decimal import Decimal
from io import BytesIO
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from . import epc_profit
from . import epc_profit_upload as upload
from .epc_profit import VIA_EXCEL_UPLOAD, EpcProfitRefused, record_version, save_figures
from .models import (
    ActivityLog, EpcProfitHistory, EpcProfitRecord, Project, StatusTransition,
)
from .tests_epc_profit import _profile

D = Decimal
PAGE = reverse('finance_epc_upload')
SHEET = reverse('finance_epc_upload_sheet')
PREVIEW = reverse('finance_epc_upload_preview')
APPLY = reverse('finance_epc_upload_apply')
LIST = reverse('finance_epc')
TOKEN_RE = re.compile(r'name="preview" value="([^"]+)"')
COL = {key: i for i, key in enumerate(upload.KEYS, start=1)}


def _client(profile):
    c = Client(SERVER_NAME='localhost')
    c.force_login(profile.user)
    return c


def _xlsx(wb):
    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def _month_text(day):
    return day.strftime('%b-%y')


class UploadBase(TestCase):

    def setUp(self):
        self.fin = _profile('up_fin', 'Finance')
        self.fin2 = _profile('up_fin2', 'Finance')
        self.head = _profile('up_head', 'Finance', head=True)
        self.others = {
            'CEO': _profile('up_ceo', 'CEO'),
            'Admin': _profile('up_admin', 'Admin'),
            'System Admin': _profile('up_sysadmin', 'System Admin'),
            'PM': _profile('up_pm', 'PM'),
            'BD': _profile('up_bd', 'BD'),
            'SCM': _profile('up_scm', 'SCM'),
            'Project Coordinator': _profile('up_coord', 'Project Coordinator'),
            'Site Engineer': _profile('up_se', 'Site Engineer'),
            'Design': _profile('up_design', 'Design'),
            'inactive Finance': _profile('up_fin_off', 'Finance', active=False),
        }
        self.a = self.make_site('Kapil Acharya', dc='3.00', value='180000.00')
        self.b = self.make_site('Ekansh Jain', dc='5.00', value='300000.00')
        self.c = self.make_site('Suresh Tanwar', dc='4.00', value='240000.00')
        self._clients = {}

    # -- builders -------------------------------------------------------------

    def make_site(self, name, *, dc='5.00', value='300000.00', status='Active',
                  is_deleted=False):
        return Project.objects.create(
            customer_name=name, status=status, project_type='Residential',
            customer_phone='9876543210', site_address='1 Sun Road', city='Jaipur',
            state='Rajasthan', dc_capacity_kw=D(dc) if dc is not None else None,
            contract_value=D(value) if value is not None else None, is_deleted=is_deleted)

    def client_for(self, profile=None):
        profile = profile or self.fin
        if profile.pk not in self._clients:
            self._clients[profile.pk] = _client(profile)
        return self._clients[profile.pk]

    def save(self, site, who=None, complete=None, **values):
        return save_figures((who or self.fin2).user, project=site, values=values,
                            complete=complete)

    def download(self, profile=None):
        response = self.client_for(profile).get(SHEET)
        self.assertEqual(response.status_code, 200)
        return response.content

    def sheet(self, data):
        wb = load_workbook(BytesIO(data))
        return wb, wb[upload.SHEET_NAME]

    def row_for(self, ws, site):
        for r in range(2, ws.max_row + 1):
            if ws.cell(r, COL['code']).value == site.project_id:
                return r
        raise AssertionError(f'{site.project_id} is not in the sheet')

    def fill(self, data, changes=None, extra=()):
        """`changes` {site: {key: value}}; `extra` [{key: value}] appended as new rows."""
        wb, ws = self.sheet(data)
        for site, values in (changes or {}).items():
            r = self.row_for(ws, site)
            for key, value in values.items():
                ws.cell(r, COL[key]).value = value
        for values in extra:
            r = ws.max_row + 1
            for key, value in values.items():
                ws.cell(r, COL[key]).value = value
        return _xlsx(wb)

    def preview(self, data, name='sheet.xlsx', profile=None):
        return self.client_for(profile).post(PREVIEW, {
            'file': SimpleUploadedFile(name, data, content_type=upload.XLSX_TYPE)})

    def token(self, response):
        match = TOKEN_RE.search(response.content.decode())
        return match.group(1) if match else None

    def apply(self, token, checked=False, profile=None):
        data = {'preview': token}
        if checked:
            data['checked'] = 'on'
        return self.client_for(profile).post(APPLY, data)

    def plan(self, response):
        return response.context['plan']

    def line(self, response, site):
        return next(ln for ln in self.plan(response).lines if ln.code == site.project_id)

    def state(self):
        """Everything an upload could write: records with their figures, and history."""
        return (list(EpcProfitRecord.objects.order_by('pk').values_list(
                    'pk', 'advance_month', 'sold_size_kw', 'order_amount', 'direct_cost',
                    'direct_cost_complete', 'status', 'updated_at')),
                EpcProfitHistory.objects.count())

    def assertPreviewErrors(self, response, *texts):
        self.assertEqual(response.status_code, 200)
        errors = self.plan(response).errors
        joined = '\n'.join(errors)
        for text in texts:
            self.assertIn(text, joined)
        self.assertIsNone(self.token(response))
        self.assertNotIn('data-apply-form', response.content.decode())
        return errors


# ---------------------------------------------------------------------------
# 1. Access: every role on every URL, GET and POST
# ---------------------------------------------------------------------------

class AccessTests(UploadBase):

    def test_finance_and_the_head_open_the_page_and_download_the_sheet(self):
        for profile in (self.fin, self.head):
            self.assertEqual(self.client_for(profile).get(PAGE).status_code, 200)
            response = self.client_for(profile).get(SHEET)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['Content-Type'], upload.XLSX_TYPE)
            self.assertIn('attachment; filename="EPC costs upload sheet ',
                          response['Content-Disposition'])

    def test_every_other_role_gets_403_on_every_url_get_and_post(self):
        data = self.download()
        for label, profile in self.others.items():
            c = _client(profile)
            with self.subTest(role=label):
                self.assertEqual(c.get(PAGE).status_code, 403)
                self.assertEqual(c.get(SHEET).status_code, 403)
                self.assertEqual(c.post(PREVIEW, {'file': SimpleUploadedFile(
                    'x.xlsx', data)}).status_code, 403)
                self.assertEqual(c.post(APPLY, {'preview': 'x'}).status_code, 403)
        self.assertEqual(EpcProfitRecord.objects.count(), 0)

    def test_anonymous_is_sent_to_login(self):
        c = Client(SERVER_NAME='localhost')
        for url in (PAGE, SHEET):
            self.assertEqual(c.get(url).status_code, 302)
        for url in (PREVIEW, APPLY):
            self.assertEqual(c.post(url).status_code, 302)

    def test_methods(self):
        c = self.client_for()
        self.assertEqual(c.post(PAGE).status_code, 405)
        self.assertEqual(c.post(SHEET).status_code, 405)
        self.assertEqual(c.get(PREVIEW).status_code, 405)
        self.assertEqual(c.get(APPLY).status_code, 405)

    def test_epc_costs_links_to_the_upload(self):
        html = self.client_for().get(LIST).content.decode()
        self.assertIn(f'href="{PAGE}" data-epc-upload', html)


# ---------------------------------------------------------------------------
# 2. The sheet (J2, J3, J4; answers 1a, 1e, 2, 9)
# ---------------------------------------------------------------------------

class SheetTests(UploadBase):

    def test_columns_rows_and_locks(self):
        self.save(self.b, direct_cost='150000', complete=True, advance_month='2026-05',
                  sold_size_kw='5', order_amount='300000')        # Ready to confirm
        self.save(self.c, direct_cost='100000')
        epc_profit.leave_out(self.fin.user, EpcProfitRecord.objects.get(project=self.c), 'n')
        epc_profit.add_by_hand(self.fin.user, 'Walk In Customer')
        wb, ws = self.sheet(self.download())
        self.assertEqual([ws.cell(1, c).value for c in range(1, 9)],
                         [heading for _key, heading in upload.COLUMNS])
        codes = [ws.cell(r, 1).value for r in range(2, ws.max_row + 1)]
        # To fill and Ready only; left-out and hand-added customers are not listed.
        self.assertEqual(sorted(codes), sorted([self.a.project_id, self.b.project_id]))
        r = self.row_for(ws, self.b)
        self.assertEqual(ws.cell(r, COL['month']).value, 'May-26')
        self.assertEqual(ws.cell(r, COL['month']).number_format, '@')
        self.assertEqual(ws.cell(r, COL['cost']).value, 150000)
        self.assertEqual(ws.cell(r, COL['all_in']).value, 'Yes')
        rec = EpcProfitRecord.objects.get(project=self.b)
        self.assertEqual(ws.cell(r, COL['version']).value, record_version(rec))
        self.assertEqual(ws.cell(r, COL['version']).data_type, 's')
        a = self.row_for(ws, self.a)
        self.assertEqual(ws.cell(a, COL['version']).value, 'new')
        self.assertEqual(ws.cell(a, COL['amount']).value, 180000)     # PMS pre-fill
        self.assertEqual(ws.cell(a, COL['size']).value, 3)
        self.assertIsNone(ws.cell(a, COL['month']).value)
        # 1a: code, name and version locked; month to All Costs In open on listed rows only.
        self.assertTrue(ws.protection.sheet)
        for key in upload.KEYS:
            self.assertEqual(ws.cell(a, COL[key]).protection.locked,
                             key not in upload.EDITABLE_KEYS, key)
        self.assertTrue(ws.cell(ws.max_row + 1, COL['cost']).protection.locked)
        ins = wb[upload.INSTRUCTIONS_SHEET]
        text = ' '.join(str(ins.cell(r, 1).value or '') for r in range(1, 20))
        self.assertIn('Do not paste a whole block', text)          # 1e
        self.assertEqual(ins.cell(2, 10).value, _month_text(timezone.localdate()))
        self.assertEqual(len(ws.data_validations.dataValidation), 2)   # month list, Yes/No

    def test_a_name_starting_with_equals_is_text_and_comes_back_as_text(self):
        odd = self.make_site('=SUM(1,2)', dc='3.00', value='180000.00')
        data = self.download()
        _wb, ws = self.sheet(data)
        r = self.row_for(ws, odd)
        self.assertEqual(ws.cell(r, COL['name']).value, '=SUM(1,2)')
        self.assertEqual(ws.cell(r, COL['name']).data_type, 's')
        response = self.preview(self.fill(data, {odd: {'cost': 150000}}))
        self.assertEqual(self.plan(response).errors, [])
        self.apply(self.token(response))
        self.assertEqual(EpcProfitRecord.objects.get(project=odd).customer_name, '=SUM(1,2)')

    def test_month_list_runs_from_april_2024_to_this_month(self):
        months = upload.month_list(datetime.date(2026, 12, 9))
        self.assertEqual(months[0], 'Dec-26')
        self.assertEqual(months[-1], 'Apr-24')
        self.assertEqual(len(months), 33)


# ---------------------------------------------------------------------------
# 3. Round trip: the right figures and sources; the same file again is "No change"
# ---------------------------------------------------------------------------

class RoundTripTests(UploadBase):

    def test_download_fill_upload_writes_the_right_figures_and_sources(self):
        before = (ActivityLog.objects.exclude(action_code='user_login').count(),
                  StatusTransition.objects.count())
        data = self.fill(self.download(), {
            self.a: {'month': 'May-26', 'cost': 150000, 'all_in': 'Yes'},
            self.b: {'month': 'Jun 2026', 'cost': '₹ 2,40,000.50'},
        })
        response = self.preview(data)
        p = self.plan(response)
        self.assertEqual((p.to_change, p.no_change, p.skipped, p.errors), (2, 1, 0, []))
        self.assertEqual(EpcProfitRecord.objects.count(), 0)        # the preview writes nothing
        result = self.apply(self.token(response))
        self.assertRedirects(result, f'{LIST}?tab=fill', fetch_redirect_response=False)

        a = EpcProfitRecord.objects.get(project=self.a)
        self.assertEqual((a.advance_month, a.sold_size_kw, a.order_amount, a.direct_cost),
                         (datetime.date(2026, 5, 1), D('3.00'), D('180000.00'), D('150000.00')))
        self.assertTrue(a.direct_cost_complete)
        # F2: typed figures "uploaded"; size and amount equal to the pre-fill stay "PMS".
        self.assertEqual((a.advance_month_source, a.sold_size_source, a.order_amount_source,
                          a.direct_cost_source), ('uploaded', 'pms', 'pms', 'uploaded'))
        b = EpcProfitRecord.objects.get(project=self.b)
        self.assertEqual(b.direct_cost, D('240000.50'))
        self.assertFalse(b.direct_cost_complete)
        self.assertEqual(b.status, EpcProfitRecord.ENTERED)          # F4: still to confirm
        # J13: every history row the upload wrote carries the marker.
        notes = set(EpcProfitHistory.objects.values_list('note', flat=True))
        self.assertEqual(notes, {VIA_EXCEL_UPLOAD})
        history = self.client_for().get(reverse('finance_epc_history', args=[a.pk]))
        html = history.content.decode()
        self.assertIn('Set the direct cost to ₹1,50,000 (from Excel upload).', html)
        self.assertIn('Set the order amount to ₹1,80,000 (PMS figure, from Excel upload).',
                      html)
        self.assertIn('Ticked “All costs are in” (from Excel upload).', html)
        self.assertNotIn('Note: Excel upload', html)
        self.assertEqual((ActivityLog.objects.exclude(action_code='user_login').count(),
                          StatusTransition.objects.count()), before)

        # The same file again: "No change" for every row, whatever the versions say (J6).
        again = self.preview(data)
        p = self.plan(again)
        self.assertEqual((p.to_change, p.no_change, p.skipped), (0, 3, 0))
        self.assertIsNone(self.token(again))
        self.assertIn('data-nothing', again.content.decode())

    def test_an_unchanged_download_changes_nothing_and_creates_no_record(self):
        response = self.preview(self.download())
        self.assertEqual(self.plan(response).no_change, 3)
        self.assertEqual(EpcProfitRecord.objects.count(), 0)

    def test_a_flagless_preview_shows_profit_and_warnings(self):
        data = self.fill(self.download(), {self.a: {'cost': 200000},      # a loss
                                           self.b: {'cost': 100000}})     # above 25 %
        html = self.preview(data).content.decode()
        self.assertIn('A loss', html)
        self.assertIn('Margin above 25%', html)
        self.assertIn('Profit <span class="loss">−₹20,000 · −11.11%</span>', html)

    def test_blank_never_clears(self):
        self.save(self.a, direct_cost='150000', advance_month='2026-05')
        data = self.download()
        data = self.fill(data, {self.a: {'cost': None, 'month': None, 'amount': None,
                                         'size': 4}})
        response = self.preview(data)
        self.assertEqual(self.plan(response).to_change, 1)
        self.apply(self.token(response), checked=True)     # size 4 is not PMS's 3: flagged
        a = EpcProfitRecord.objects.get(project=self.a)
        self.assertEqual((a.direct_cost, a.advance_month, a.sold_size_kw),
                         (D('150000.00'), datetime.date(2026, 5, 1), D('4.00')))

    def test_j10_a_new_cost_with_blank_all_costs_in_unticks(self):
        self.save(self.a, direct_cost='150000', complete=True)
        data = self.fill(self.download(), {self.a: {'cost': 160000, 'all_in': None}})
        response = self.preview(data)
        self.assertTrue(self.line(response, self.a).untick)
        self.assertIn('will be unticked: the direct cost changed and All Costs In is blank',
                      response.content.decode())
        self.apply(self.token(response))
        self.assertFalse(EpcProfitRecord.objects.get(project=self.a).direct_cost_complete)

    def test_yes_with_a_saved_cost_and_a_blank_cell_ticks(self):
        self.save(self.a, direct_cost='150000')
        data = self.fill(self.download(), {self.a: {'cost': None, 'all_in': 'yes'}})
        response = self.preview(data)
        self.assertEqual(self.plan(response).errors, [])
        self.apply(self.token(response))
        self.assertTrue(EpcProfitRecord.objects.get(project=self.a).direct_cost_complete)

    def test_no_unticks(self):
        self.save(self.a, direct_cost='150000', complete=True)
        response = self.preview(self.fill(self.download(), {self.a: {'all_in': 'No'}}))
        self.assertIs(self.line(response, self.a).tick, False)
        self.apply(self.token(response))
        self.assertFalse(EpcProfitRecord.objects.get(project=self.a).direct_cost_complete)


# ---------------------------------------------------------------------------
# 4. J7: skipped rows (and answer 5, the numeric row version)
# ---------------------------------------------------------------------------

class SkipTests(UploadBase):

    def test_every_skip_and_the_good_row_still_applies(self):
        d = self.make_site('Deepak Verma', dc='3.00', value='180000.00')
        e = self.make_site('Esha Rao', dc='3.00', value='180000.00')
        cancelled = self.make_site('Cancelled Customer', status='Cancelled')
        gone = self.make_site('Gone Customer')
        self.save(self.c, advance_month='2026-05', sold_size_kw='4', order_amount='240000',
                  direct_cost='200000', complete=True)            # Ready to confirm
        self.save(d, direct_cost='100000')
        self.save(e, direct_cost='100000')
        self.save(gone, direct_cost='100000')
        data = self.download()
        # After the download: c confirmed, d left out, b changed in PMS, gone deleted.
        c_rec = EpcProfitRecord.objects.get(project=self.c)
        epc_profit.confirm(self.head.user, c_rec)
        epc_profit.leave_out(self.fin.user, EpcProfitRecord.objects.get(project=d), 'n')
        self.save(self.b, advance_month='2026-04')
        Project.objects.filter(pk=gone.pk).update(is_deleted=True)   # test set-up only
        _wb, ws = self.sheet(data)
        e_version = int(ws.cell(self.row_for(ws, e), COL['version']).value)
        data = self.fill(data, {
            self.a: {'cost': 150000},
            self.b: {'cost': 150000},
            self.c: {'cost': 1},
            d: {'cost': 2},
            e: {'cost': 3, 'version': e_version},      # Excel turned it into a number
            gone: {'cost': 6},                         # listed, deleted since the download
        }, extra=[
            {'name': 'Walk In', 'cost': 4},
            {'code': cancelled.project_id, 'name': 'Cancelled Customer', 'cost': 5},
        ])
        response = self.preview(data)
        p = self.plan(response)
        self.assertEqual(p.errors, [])
        reasons = {ln.code or ln.sheet_name: (ln.status, ln.reason) for ln in p.lines}
        self.assertEqual(reasons[self.a.project_id], (upload.CHANGE, ''))
        self.assertEqual(reasons[self.b.project_id], (upload.SKIP, upload.SKIP_CHANGED))
        self.assertEqual(reasons[self.c.project_id], (upload.SKIP, upload.SKIP_CONFIRMED))
        self.assertEqual(reasons[d.project_id], (upload.SKIP, upload.SKIP_LEFT_OUT))
        self.assertEqual(reasons[e.project_id], (upload.SKIP, upload.SKIP_BAD_VERSION))
        self.assertEqual(reasons['Walk In'], (upload.SKIP, upload.SKIP_NOT_IN_PMS))
        self.assertEqual(reasons[cancelled.project_id], (upload.SKIP, upload.SKIP_NOT_OPEN))
        self.assertEqual(reasons[gone.project_id], (upload.SKIP, upload.SKIP_NOT_OPEN))
        self.assertEqual((p.to_change, p.skipped), (1, 7))
        self.apply(self.token(response))
        self.assertEqual(EpcProfitRecord.objects.get(project=self.a).direct_cost,
                         D('150000.00'))
        # Confirmed rows are never changed (F6); skipped rows keep what they had.
        c_rec.refresh_from_db()
        self.assertEqual((c_rec.direct_cost, c_rec.status),
                         (D('200000.00'), EpcProfitRecord.CONFIRMED))
        self.assertEqual(EpcProfitRecord.objects.get(project=e).direct_cost, D('100000.00'))
        self.assertEqual(EpcProfitRecord.objects.get(project=gone).direct_cost, D('100000.00'))
        self.assertFalse(EpcProfitRecord.objects.filter(project=cancelled).exists())

    def test_a_numeric_or_blank_version_still_says_no_change_when_nothing_changes(self):
        self.save(self.a, direct_cost='100000')
        data = self.download()
        _wb, ws = self.sheet(data)
        number = int(ws.cell(self.row_for(ws, self.a), COL['version']).value)
        for version in (number, None):
            with self.subTest(version=version):
                response = self.preview(self.fill(data, {self.a: {'version': version}}))
                self.assertEqual(self.line(response, self.a).status, upload.SAME)

    def test_a_blank_version_with_a_change_is_skipped(self):
        data = self.fill(self.download(), {self.a: {'cost': 1000, 'version': None}})
        line = self.line(self.preview(data), self.a)
        self.assertEqual((line.status, line.reason), (upload.SKIP, upload.SKIP_BAD_VERSION))

    def test_a_customer_renamed_on_the_screen_skips_only_its_row(self):
        # Follow-up to 1b: a rename after the download makes the row stale, so it is
        # skipped as changed in PMS; its old name does not block the whole file.
        data = self.fill(self.download(), {self.a: {'cost': 150000},
                                           self.b: {'cost': 250000},
                                           self.c: {'cost': 200000}})
        save_figures(self.fin2.user, project=self.b, values={},
                     customer_name='Ekansh Kumar Jain')          # renamed on the screen
        response = self.preview(data)
        p = self.plan(response)
        self.assertEqual(p.errors, [])
        line = self.line(response, self.b)
        self.assertEqual((line.status, line.reason), (upload.SKIP, upload.SKIP_CHANGED))
        self.assertEqual((p.to_change, p.skipped), (2, 1))
        self.assertEqual(self.apply(self.token(response)).status_code, 302)
        self.assertEqual(EpcProfitRecord.objects.get(project=self.a).direct_cost,
                         D('150000.00'))
        self.assertEqual(EpcProfitRecord.objects.get(project=self.c).direct_cost,
                         D('200000.00'))
        b = EpcProfitRecord.objects.get(project=self.b)
        self.assertEqual((b.customer_name, b.direct_cost), ('Ekansh Kumar Jain', None))

    def test_a_current_row_with_another_name_is_still_an_error(self):
        self.save(self.a, direct_cost='100000')
        data = self.fill(self.download(), {self.a: {'cost': 150000, 'name': 'Someone'}})
        self.assertPreviewErrors(self.preview(data), upload.NAME_MISMATCH)
        self.assertEqual(EpcProfitRecord.objects.get(project=self.a).direct_cost,
                         D('100000.00'))

    def test_only_skipped_rows_offer_no_apply(self):
        data = self.download()
        self.save(self.a, direct_cost='5')
        response = self.preview(self.fill(data, {self.a: {'cost': 7}}))
        self.assertEqual(self.plan(response).to_change, 0)
        self.assertIsNone(self.token(response))


# ---------------------------------------------------------------------------
# 5. J7: errors block the whole upload, all listed together (and 1b)
# ---------------------------------------------------------------------------

class ErrorTests(UploadBase):

    def test_each_error_blocks_and_writes_nothing(self):
        data = self.download()
        _wb, ws = self.sheet(data)
        a_row = self.row_for(ws, self.a)
        other = self.make_site('Not Residential')
        Project.objects.filter(pk=other.pk).update(project_type='CAPEX')  # test set-up only
        cases = [
            ('unknown code', {}, [{'code': 'HRP-RES-9999-999', 'name': 'X', 'cost': 5}],
             'is not a Residential customer in PMS'),
            ('another type', {}, [{'code': other.project_id, 'name': 'Not Residential',
                                   'cost': 5}], 'is not a Residential customer in PMS'),
            ('same code twice', {}, [{'code': self.a.project_id, 'name': 'Kapil Acharya',
                                      'cost': 5}], f'is also on row {a_row}'),
            ('unreadable', {self.a: {'cost': 'abc'}}, [], 'The direct cost must be a number.'),
            ('zero', {self.a: {'cost': 0}}, [], 'must be more than zero'),
            ('negative', {self.a: {'amount': -5}}, [], 'must be more than zero'),
            ('three decimals', {self.a: {'size': 3.125}}, [], 'at most two decimal places'),
            ('bad month', {self.a: {'month': 'Maay-26'}}, [], upload.CHOOSE_MONTH),
            ('all costs in', {self.a: {'all_in': 'Maybe'}}, [],
             'All Costs In must be Yes, No or blank.'),
            ('yes without a cost', {self.a: {'all_in': 'Yes'}}, [],
             'Yes, but there is no direct cost.'),
            ('a true/false cell', {self.a: {'cost': True}}, [], 'must be a number'),
            ('1b name', {self.a: {'name': 'Ekansh Jain'}}, [], upload.NAME_MISMATCH),
        ]
        for label, changes, extra, text in cases:
            with self.subTest(label):
                before = self.state()
                # A good row next to the bad one: one error writes nothing at all.
                changes = dict(changes)
                changes.setdefault(self.b, {})['cost'] = 150000
                response = self.preview(self.fill(data, changes, extra))
                errors = self.assertPreviewErrors(response, text)
                self.assertTrue(all(e.startswith('Row ') for e in errors), errors)
                self.assertEqual(before, self.state())
        self.assertEqual(EpcProfitRecord.objects.count(), 0)

    def test_every_error_is_listed_together_in_row_order(self):
        data = self.fill(self.download(), {
            self.c: {'cost': 'abc', 'month': '26 May'},
            self.a: {'all_in': 'Maybe'},
            self.b: {'name': 'Someone Else'},
        })
        _wb, ws = self.sheet(data)
        rows = sorted(self.row_for(ws, s) for s in (self.a, self.b, self.c))
        errors = self.assertPreviewErrors(self.preview(data))
        self.assertEqual(len(errors), 4)
        numbers = [int(re.match(r'Row (\d+)', e).group(1)) for e in errors]
        self.assertEqual(numbers, sorted(numbers))
        self.assertEqual(set(numbers), set(rows))
        response = self.preview(data)
        self.assertIn('<b data-count="error">4</b> errors', response.content.decode())
        # Each row in error carries its own errors too, the file's included (the month).
        self.assertEqual(len(self.line(response, self.c).errors), 2)
        self.assertEqual(sum(len(ln.errors) for ln in self.plan(response).lines), 4)

    def test_a_missing_column(self):
        wb, ws = self.sheet(self.download())
        ws.cell(1, COL['version']).value = None
        ws.cell(1, COL['all_in']).value = 'Costs?'
        response = self.preview(_xlsx(wb))
        self.assertIn('The sheet has no column "All Costs In", "Row version"',
                      html_lib.unescape(response.content.decode()))
        self.assertNotIn('plan', response.context)


# ---------------------------------------------------------------------------
# 6. Months (J4)
# ---------------------------------------------------------------------------

class MonthTests(UploadBase):

    def test_months(self):
        data = self.download()
        this = timezone.localdate().replace(day=1)
        future = (this + datetime.timedelta(days=32)).replace(day=1)
        good = [
            ('list text', 'May-26', datetime.date(2026, 5, 1)),
            ('month and year', 'May 2026', datetime.date(2026, 5, 1)),
            ('full name', 'september 2025', datetime.date(2025, 9, 1)),
            ('a date on the 1st', datetime.datetime(2026, 5, 1), datetime.date(2026, 5, 1)),
        ]
        for label, cell, month in good:
            with self.subTest(label):
                response = self.preview(self.fill(data, {self.a: {'month': cell}}))
                self.assertEqual(self.plan(response).errors, [])
                self.assertEqual(self.line(response, self.a).values['advance_month'], month)
        bad = [
            ('a date on the 26th', datetime.datetime(2026, 5, 26), upload.CHOOSE_MONTH),
            ('a number', 46143, upload.CHOOSE_MONTH),
            ('a future month', _month_text(future), 'cannot be after this month'),
            ('2019', 'Dec 2019', 'cannot be before January 2020'),
        ]
        for label, cell, text in bad:
            with self.subTest(label):
                self.assertPreviewErrors(self.preview(self.fill(data, {self.a: {'month': cell}})),
                                         text)
        self.assertEqual(EpcProfitRecord.objects.count(), 0)

    def test_the_preview_shows_the_month_in_full(self):
        data = self.fill(self.download(), {self.a: {'month': 'May-26', 'cost': 150000}})
        self.assertIn('Advance month: blank → May 2026', self.preview(data).content.decode())


# ---------------------------------------------------------------------------
# 7. Numbers (J11)
# ---------------------------------------------------------------------------

def _patch_sheet_xml(data, old, new):
    """The workbook with `old` replaced by `new` in the data sheet's XML: how a test
    gives a formula the saved result Excel would store (openpyxl cannot)."""
    source = zipfile.ZipFile(BytesIO(data))
    out = BytesIO()
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as target:
        for part in source.infolist():
            body = source.read(part.filename)
            if part.filename == 'xl/worksheets/sheet1.xml':
                text = body.decode()
                assert old in text, old
                body = text.replace(old, new).encode()
            target.writestr(part, body)
    return out.getvalue()


class NumberTests(UploadBase):

    def test_rupee_sign_commas_and_spaces(self):
        data = self.fill(self.download(), {self.a: {'cost': ' ₹ 1,95,990.60 ',
                                                    'amount': '1 80 000'}})
        response = self.preview(data)
        self.assertEqual(self.line(response, self.a).values['direct_cost'], D('195990.60'))

    def test_a_formulas_saved_result_is_read_exactly(self):
        data = self.fill(self.download(), {self.a: {'cost': '=166094*1.18'}})
        data = _patch_sheet_xml(data, '<f>166094*1.18</f><v></v>',
                                '<f>166094*1.18</f><v>195990.59999999998</v>')
        response = self.preview(data)
        self.assertEqual(self.plan(response).errors, [])
        self.assertEqual(self.line(response, self.a).values['direct_cost'], D('195990.60'))
        self.apply(self.token(response))
        self.assertEqual(EpcProfitRecord.objects.get(project=self.a).direct_cost,
                         D('195990.60'))

    def test_a_formula_with_no_saved_result_is_an_error(self):
        data = self.fill(self.download(), {self.a: {'cost': '=166094*1.18'}})
        self.assertPreviewErrors(self.preview(data), 'has a formula with no saved result')

    def test_a_typed_number_is_exact(self):
        data = self.fill(self.download(), {self.a: {'cost': 195990.6}})
        self.assertEqual(self.line(self.preview(data), self.a).values['direct_cost'],
                         D('195990.60'))

    # -- FIN-P-B4 K6: amounts with more than two decimals are rounded to paise ----------

    def test_amounts_are_rounded_half_up_to_paise_and_shown_as_rounded(self):
        # Finance's own 195990.597; an amount within ₹1 of PMS's so nothing is flagged.
        data = self.fill(self.download(), {self.a: {'cost': 195990.597,
                                                    'amount': '1,80,000.495'}})
        response = self.preview(data)
        self.assertEqual(self.plan(response).errors, [])
        line = self.line(response, self.a)
        self.assertEqual((line.values['direct_cost'], line.values['order_amount']),
                         (D('195990.60'), D('180000.50')))
        self.assertEqual(line.rounded, {'direct_cost', 'order_amount'})
        self.assertFalse(line.flagged)
        html = response.content.decode()
        self.assertIn('Direct cost: blank → ₹1,95,990.60 (rounded to paise)', html)
        self.assertIn('₹1,80,000.50 (rounded to paise)', html)
        self.apply(self.token(response))
        rec = EpcProfitRecord.objects.get(project=self.a)
        self.assertEqual((rec.direct_cost, rec.order_amount),
                         (D('195990.60'), D('180000.50')))

    def test_two_decimals_are_not_marked_rounded(self):
        data = self.fill(self.download(), {self.a: {'cost': '195990.60'}})
        response = self.preview(data)
        self.assertEqual(self.line(response, self.a).rounded, set())
        self.assertNotIn('rounded to paise', response.content.decode())

    def test_half_a_paisa_rounds_up(self):
        data = self.fill(self.download(), {self.a: {'cost': '150000.005'}})
        self.assertEqual(self.line(self.preview(data), self.a).values['direct_cost'],
                         D('150000.01'))

    def test_an_amount_that_rounds_to_zero_is_still_refused(self):
        data = self.fill(self.download(), {self.a: {'cost': '0.004'}})
        self.assertPreviewErrors(self.preview(data), 'must be more than zero')

    def test_a_size_with_three_decimals_is_still_refused(self):
        # Answer 5: money only; the capacity column is never rounded.
        data = self.fill(self.download(), {self.a: {'size': 3.125, 'cost': 150000}})
        self.assertPreviewErrors(self.preview(data), 'at most two decimal places')

    def test_the_writer_still_refuses_three_decimals(self):
        for figure in ('order_amount', 'direct_cost'):
            with self.subTest(figure):
                with self.assertRaisesMessage(EpcProfitRefused, 'two decimal places'):
                    epc_profit.clean_figure(figure, '195990.597')
        with self.assertRaisesMessage(EpcProfitRefused, 'two decimal places'):
            save_figures(self.fin.user, project=self.a,
                         values={'direct_cost': '195990.597'})
        self.assertEqual(EpcProfitRecord.objects.count(), 0)


# ---------------------------------------------------------------------------
# 8. The file itself (J12)
# ---------------------------------------------------------------------------

class FileTests(UploadBase):

    def assertRefused(self, response, text):
        self.assertEqual(response.status_code, 200)
        self.assertIn(text, html_lib.unescape(response.content.decode()))
        self.assertIn('data-file-error', response.content.decode())
        self.assertEqual(EpcProfitRecord.objects.count(), 0)

    def test_not_xlsx(self):
        self.assertRefused(self.preview(self.download(), name='sheet.csv'),
                           'is not an .xlsx file')

    def test_too_large(self):
        self.assertRefused(self.preview(b'0' * (upload.MAX_BYTES + 1)), 'The limit is 2 MB')

    def test_not_a_spreadsheet(self):
        self.assertRefused(self.preview(b'hello, this is not a zip'), 'Could not read')

    def test_a_zip_bomb_is_refused_before_it_is_unpacked(self):
        out = BytesIO()
        with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
            z.writestr('xl/big.xml', b'0' * (upload.MAX_UNPACKED + 1))
        self.assertLess(len(out.getvalue()), upload.MAX_BYTES)
        self.assertRefused(self.preview(out.getvalue()), 'unpacks to far more')

    def test_no_data_sheet(self):
        wb, ws = self.sheet(self.download())
        ws.title = 'Mine'
        self.assertRefused(self.preview(_xlsx(wb)), 'no sheet named "EPC costs"')

    def test_more_than_500_rows(self):
        wb, ws = self.sheet(self.download())
        for r in range(10, 10 + upload.MAX_ROWS + 1):
            ws.cell(r, COL['name']).value = 'x'
        self.assertRefused(self.preview(_xlsx(wb)), 'more than 500 customer rows')

    def test_no_file(self):
        response = self.client_for().post(PREVIEW, {})
        self.assertIn('Choose the filled sheet', response.content.decode())


# ---------------------------------------------------------------------------
# 9. Approval rulings 1c and 1d: flags and the tick (on the server)
# ---------------------------------------------------------------------------

class FlagTests(UploadBase):

    def test_flags_and_their_order(self):
        no_pms = self.make_site('No Contract', dc=None, value=None)
        data = self.fill(self.download(), {
            self.a: {'cost': 100000, 'amount': '180001'},             # ₹1 off: not flagged
            self.b: {'cost': 100000, 'amount': 300001.01},            # more than ₹1 off
            self.c: {'cost': 100000, 'size': 5},                      # size differs
            no_pms: {'cost': 100000, 'amount': 250000, 'size': 3},    # PMS has no figure
        })
        response = self.preview(data)
        p = self.plan(response)
        flagged = {ln.code for ln in p.lines if ln.flagged}
        self.assertEqual(flagged, {self.b.project_id, self.c.project_id})
        self.assertEqual(p.flagged, 2)
        # 1c: flagged rows come first.
        self.assertEqual({ln.code for ln in p.lines[:2]}, flagged)
        html = response.content.decode()
        self.assertIn(upload.FLAG_TEXT, html)
        self.assertIn('I have checked the 2 customers marked above.', html)

    def test_apply_needs_the_tick_and_the_server_checks_it(self):
        data = self.fill(self.download(), {self.b: {'cost': 100000, 'amount': 250000}})
        token = self.token(self.preview(data))
        before = self.state()
        refused = self.apply(token)                     # a hand-made POST without the tick
        self.assertEqual(refused.status_code, 200)
        self.assertIn('Nothing was saved. Tick the box', refused.content.decode())
        self.assertEqual(before, self.state())
        done = self.apply(token, checked=True)
        self.assertEqual(done.status_code, 302)
        self.assertEqual(EpcProfitRecord.objects.get(project=self.b).order_amount,
                         D('250000.00'))

    def test_a_block_of_ten_pasted_one_row_down_does_not_apply_without_the_tick(self):
        sites = [self.make_site(f'Customer {i:02d}', dc=f'{3 + i}.00',
                                value=f'{100000 + i * 20000}.00') for i in range(11)]
        wb, ws = self.sheet(self.download())
        rows = [self.row_for(ws, s) for s in sites]
        self.assertEqual(rows, list(range(rows[0], rows[0] + 11)))   # one block, in order
        # Finance's block: month to direct cost for the first ten customers…
        block = []
        for i, r in enumerate(rows[:10]):
            block.append(('May-26', 3 + i, 100000 + i * 20000, 80000 + i * 15000))
        # …pasted one row down.
        for r in rows:
            for key in ('month', 'size', 'amount', 'cost'):
                ws.cell(r, COL[key]).value = None
        for offset, values in enumerate(block):
            for key, value in zip(('month', 'size', 'amount', 'cost'), values):
                ws.cell(rows[offset] + 1, COL[key]).value = value
        response = self.preview(_xlsx(wb))
        p = self.plan(response)
        self.assertEqual(p.errors, [])
        self.assertEqual(p.to_change, 10)
        self.assertEqual(p.flagged, 10)
        before = self.state()
        refused = self.apply(self.token(response))
        self.assertIn('Tick the box', refused.content.decode())
        self.assertEqual(before, self.state())
        self.assertEqual(EpcProfitRecord.objects.count(), 0)


# ---------------------------------------------------------------------------
# 10. Changes between download, preview and apply; tampering; all or nothing
# ---------------------------------------------------------------------------

class RaceAndTamperTests(UploadBase):

    def test_a_row_changed_between_preview_and_apply_writes_nothing(self):
        data = self.fill(self.download(), {self.a: {'cost': 150000},
                                           self.b: {'cost': 250000}})
        token = self.token(self.preview(data))
        self.save(self.a, direct_cost='99999')              # someone else, after the preview
        before = self.state()
        response = self.apply(token)
        self.assertEqual(response.status_code, 200)
        self.assertIn('PMS changed since the preview', response.content.decode())
        self.assertEqual(before, self.state())
        self.assertFalse(EpcProfitRecord.objects.filter(project=self.b).exists())
        # The fresh preview shows why, and can be applied as it now stands.
        self.assertEqual(self.line(response, self.a).reason, upload.SKIP_CHANGED)
        self.assertEqual(self.apply(self.token(response)).status_code, 302)
        self.assertEqual(EpcProfitRecord.objects.get(project=self.b).direct_cost,
                         D('250000.00'))
        self.assertEqual(EpcProfitRecord.objects.get(project=self.a).direct_cost,
                         D('99999.00'))

    def test_a_tampered_apply_is_refused(self):
        data = self.fill(self.download(), {self.a: {'cost': 150000}})
        token = self.token(self.preview(data))
        flipped = token[:-1] + ('A' if token[-1] != 'A' else 'B')
        for label, profile, value in (('changed', self.fin, flipped),
                                      ('hand-made', self.fin, 'eyJ1Ijo1fQ:abc'),
                                      ('missing', self.fin, ''),
                                      ("another user's", self.fin2, token)):
            with self.subTest(label):
                response = self.apply(value, profile=profile)
                self.assertIn('This preview cannot be used. Upload the file again.',
                              response.content.decode())
                self.assertEqual(EpcProfitRecord.objects.count(), 0)

    def test_a_failure_on_the_last_row_writes_nothing(self):
        data = self.fill(self.download(), {self.a: {'cost': 150000},
                                           self.b: {'cost': 250000},
                                           self.c: {'cost': 200000}})
        token = self.token(self.preview(data))
        real = epc_profit.save_figures
        calls = []

        def last_one_fails(*args, **kwargs):
            calls.append(kwargs['project'].pk)
            if len(calls) == 3:
                raise EpcProfitRefused('Refused on the last row.')
            return real(*args, **kwargs)

        before = self.state()
        with mock.patch.object(epc_profit, 'save_figures', side_effect=last_one_fails):
            response = self.apply(token)
        self.assertEqual(len(calls), 3)
        self.assertIn('Nothing was saved: Refused on the last row.', response.content.decode())
        self.assertEqual(before, self.state())
        self.assertEqual(EpcProfitRecord.objects.count(), 0)


# ---------------------------------------------------------------------------
# 11. Query counts
# ---------------------------------------------------------------------------

class QueryCountTests(UploadBase):

    def preview_queries(self, data):
        c = self.client_for()
        c.get(PAGE)          # session and profile already warm
        with CaptureQueriesContext(connection) as ctx:
            response = self.preview(data)
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries)

    def test_the_preview_takes_the_same_queries_at_3_and_40_customers(self):
        small = self.preview_queries(self.fill(self.download(), {self.a: {'cost': 1000}}))
        for i in range(37):
            self.make_site(f'More {i:02d}')
        large = self.preview_queries(self.fill(self.download(), {self.a: {'cost': 1000}}))
        self.assertEqual(small, large)
        print(f'\nEPC upload preview queries, 3 / 40 customers: {small} / {large}')

    def test_apply_grows_by_a_fixed_number_per_changed_row(self):
        sites = [self.a, self.b, self.c]
        for s in sites:
            self.save(s, direct_cost='100000')
        counts = []
        for n in (1, 2, 3):
            data = self.fill(self.download(),
                             {s: {'cost': 100000 + n * 1000} for s in sites[:n]})
            token = self.token(self.preview(data))
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.apply(token).status_code, 302)
            counts.append(len(ctx.captured_queries))
        per_row = counts[1] - counts[0]
        self.assertEqual(counts[2] - counts[1], per_row)
        # Savepoint, row lock, site, receipt total, update, one history row, release.
        self.assertEqual(per_row, 7)
        print(f'\nEPC upload apply queries, 1 / 2 / 3 changed rows: {counts}')


# ---------------------------------------------------------------------------
# 12. What the writer gained (answers 6 and 7)
# ---------------------------------------------------------------------------

class WriterAdditionTests(UploadBase):

    def test_clean_figure_is_the_writers_check(self):
        self.assertEqual(epc_profit.clean_figure('direct_cost', '1,000.5'), D('1000.50'))
        self.assertEqual(epc_profit.clean_figure('advance_month', '2026-05'),
                         datetime.date(2026, 5, 1))
        with self.assertRaisesMessage(EpcProfitRefused, 'must be more than zero'):
            epc_profit.clean_figure('order_amount', '0')
        with self.assertRaisesMessage(EpcProfitRefused, 'Unknown figure'):
            epc_profit.clean_figure('profit', '5')

    def test_the_marker_goes_on_every_row_of_the_save_and_only_known_markers(self):
        save_figures(self.fin.user, project=self.a, values={'direct_cost': '5'},
                     complete=True, via=VIA_EXCEL_UPLOAD)
        save_figures(self.fin.user, project=self.b, values={'direct_cost': '5'})
        self.assertEqual(set(EpcProfitHistory.objects.filter(record__project=self.a)
                             .values_list('note', flat=True)), {VIA_EXCEL_UPLOAD})
        self.assertEqual(set(EpcProfitHistory.objects.filter(record__project=self.b)
                             .values_list('note', flat=True)), {''})
        with self.assertRaisesMessage(EpcProfitRefused, 'Unknown save marker'):
            save_figures(self.fin.user, project=self.c, values={'direct_cost': '5'},
                         via='Someone')
