"""
FIN-P-B3 — the EPC revenue and expenses report (/finance/epc/report/) and its Excel
download (/finance/epc/report/excel/).

Pins: every role on both URLs (the Finance Head, CEO and Admin only, F11; GET only); only
confirmed rows (F5) and each H5 case (Cancelled, test, not Residential, deleted, added by
hand); financial years (F14: March and April on either side of the line, the period
switch, All as the default and for an unknown period, FIN-P-B4 K4); Zuber's worked
example (Kapil and Ekansh: "3 kW (2 No.)", Average Margin ₹6,327 per customer, Lot margin
3.37 %, on Kapil's row, the lot's last); a loss; FIN-P-B4's size bands (K1: 3.10 with 3,
4 and 6 in 4-6 kW, 6.60 above 6 kW), a one-customer lot, a losing lot; the order (K3:
band, month, customer); the totals (H3) and profit per kW (K5) on the page and in the
Excel; the not-ready line (H4); the F6 flag (H6); the empty period (H7);
the Excel read back cell by cell against the report the page draws (no formulas at all,
B3 change to H8), its layout and a name starting with "=" kept as text (H9); opening and
downloading writing nothing (F12); the same query count at 3 and 60 customers; and the
links (H11).
"""
import datetime
import io
import zipfile
from decimal import Decimal
from unittest import mock

from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from . import epc_profit_excel
from .epc_profit import (
    LOT_BAND_LABELS, LOT_BAND_LIMITS, PERIOD_ALL, REPORT_COLUMNS, add_by_hand, confirm,
    fy_label, fy_of, leave_out, lot_band, profit_report, save_figures,
)
from .models import (
    ActivityLog, EpcProfitHistory, EpcProfitRecord, Project, ProjectPhase, ResidentialHandover,
    StatusTransition, Task, TaskTemplate, TaskTemplatePhase, TaskTemplateTask,
)
from .tests_epc_profit import _profile
from .views_epc_profit import bracket_money, bracket_percent, kw_text, money, report_month

D = Decimal
PAGE = reverse('finance_epc_report')
EXCEL = reverse('finance_epc_report_excel')
TODAY = datetime.date(2026, 12, 8)      # FY 2026-27, the session's date
_real_localdate = timezone.localdate


def _today(value=None, timezone=None):
    """timezone.localdate() pinned to TODAY when asked for today; a real conversion
    otherwise, so nothing else that converts a datetime is disturbed."""
    if value is None:
        return TODAY
    return _real_localdate(value, timezone)


def _client(profile):
    c = Client(SERVER_NAME='localhost')
    c.force_login(profile.user)
    return c


class ReportBase(TestCase):

    def setUp(self):
        patcher = mock.patch('django.utils.timezone.localdate', side_effect=_today)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fin = _profile('rp_fin', 'Finance')
        self.head = _profile('rp_head', 'Finance', head=True)
        self.ceo = _profile('rp_ceo', 'CEO')
        self.admin = _profile('rp_admin', 'Admin')
        self.refused = {
            'Finance': self.fin,
            'System Admin': _profile('rp_sysadmin', 'System Admin'),
            'PM': _profile('rp_pm', 'PM'),
            'BD': _profile('rp_bd', 'BD'),
            'SCM': _profile('rp_scm', 'SCM'),
            'Project Coordinator': _profile('rp_coord', 'Project Coordinator'),
            'Site Engineer': _profile('rp_se', 'Site Engineer'),
            'Design': _profile('rp_design', 'Design'),
            'inactive CEO': _profile('rp_ceo_off', 'CEO', active=False),
            'inactive Finance Head': _profile('rp_head_off', 'Finance', head=True,
                                              active=False),
        }
        template = TaskTemplate.objects.create(code='RES', label='Residential',
                                               project_type='Residential', version_no=1)
        phase = TaskTemplatePhase.objects.create(template=template, code='CLOSE',
                                                 label='Closure', sort_order=9)
        self.handover_tt = TaskTemplateTask.objects.create(
            phase=phase, code=ResidentialHandover.TASK_CODE, label='Customer Handover',
            sort_order=1)

    # -- builders -------------------------------------------------------------

    def make_site(self, name, *, dc='3.00', value='180000.00', project_type='Residential'):
        return Project.objects.create(
            customer_name=name, status='Active', project_type=project_type,
            customer_phone='9876543210', site_address='1 Sun Road', city='Jaipur',
            state='Rajasthan', dc_capacity_kw=D(dc), contract_value=D(value))

    def customer(self, name, *, month='2026-05', size='3', order='180000', cost='150000',
                 confirmed=True, site=True):
        """A customer with all four figures and the cost complete; confirmed by the
        Finance Head unless `confirmed` is False. `site=False` adds them by hand (F7)."""
        values = {'advance_month': month, 'sold_size_kw': size, 'order_amount': order,
                  'direct_cost': cost}
        if site:
            project = self.make_site(name, value=order)
            rec = save_figures(self.fin.user, project=project, values=values, complete=True)
        else:
            rec = add_by_hand(self.fin.user, name, values=values, complete=True)
        if confirmed:
            rec = confirm(self.head.user, rec)
        return rec

    def kapil_and_ekansh(self):
        return (self.customer('Kapil Acharya', order='180000', cost='174664'),
                self.customer('Ekansh', order='195991', cost='188674'))

    def handover(self, site):
        phase = ProjectPhase.objects.create(project=site, phase_name='Closure', phase_order=9)
        Task.objects.create(phase=phase, task_name='Customer Handover', task_order=1,
                            template_task=self.handover_tt, status=Task.DONE)

    def workbook(self, profile=None, fy=None):
        params = {'fy': fy} if fy else {}
        response = _client(profile or self.head).get(EXCEL, params)
        self.assertEqual(response.status_code, 200)
        return response, load_workbook(io.BytesIO(response.content))

    def page(self, profile=None, fy=None):
        params = {'fy': fy} if fy else {}
        response = _client(profile or self.head).get(PAGE, params)
        self.assertEqual(response.status_code, 200)
        return response


# ---------------------------------------------------------------------------
# 1. Access (F11)
# ---------------------------------------------------------------------------

class AccessTests(ReportBase):

    def test_head_ceo_and_admin_open_both(self):
        self.customer('Kapil Acharya')
        for profile in (self.head, self.ceo, self.admin):
            for url in (PAGE, EXCEL):
                with self.subTest(role=profile.role, url=url):
                    self.assertEqual(_client(profile).get(url).status_code, 200)

    def test_everyone_else_gets_403_on_both(self):
        for label, profile in self.refused.items():
            for url in (PAGE, EXCEL):
                with self.subTest(who=label, url=url):
                    response = _client(profile).get(url)
                    self.assertEqual(response.status_code, 403)

    def test_anonymous_is_sent_to_log_in(self):
        for url in (PAGE, EXCEL):
            with self.subTest(url=url):
                response = Client(SERVER_NAME='localhost').get(url)
                self.assertEqual(response.status_code, 302)
                self.assertIn('login', response['Location'])

    def test_read_only_no_post(self):
        for url in (PAGE, EXCEL):
            with self.subTest(url=url):
                self.assertEqual(_client(self.head).post(url).status_code, 405)

    def test_not_under_reports(self):
        self.assertFalse(PAGE.startswith('/reports/'))
        self.assertFalse(EXCEL.startswith('/reports/'))


# ---------------------------------------------------------------------------
# 2. What is in the report (F5, H5)
# ---------------------------------------------------------------------------

class ContentTests(ReportBase):

    def names(self, report):
        return [line.name for line in report.lines]

    def test_only_confirmed_rows(self):
        self.customer('Confirmed one')
        self.customer('Entered only', confirmed=False)
        left = self.customer('Left out', confirmed=False)
        leave_out(self.fin.user, left, 'not ours')
        self.assertEqual(self.names(profit_report()), ['Confirmed one'])

    def test_cancelled_test_and_not_residential_are_counted_not_shown(self):
        self.customer('Stays')
        cases = {'Cancelled': {'status': 'Cancelled'}, 'Test': {'is_test': True},
                 'Opex': {'project_type': 'OPEX'}}
        for name, change in cases.items():
            rec = self.customer(name)
            Project.objects.filter(pk=rec.project_id).update(**change)
        report = profit_report()
        self.assertEqual(self.names(report), ['Stays'])
        self.assertEqual((report.not_shown_cancelled, report.not_shown_out_of_scope), (1, 2))
        html = self.page().content.decode()
        self.assertIn('3 confirmed customers not shown: 1 Cancelled, 2 test or not '
                      'Residential', html)

    def test_not_shown_follows_the_period(self):
        rec = self.customer('Old cancelled', month='2025-05')
        Project.objects.filter(pk=rec.project_id).update(status='Cancelled')
        self.assertEqual(profit_report('2026').not_shown, 0)
        self.assertEqual(profit_report('2025').not_shown, 1)
        self.assertEqual(profit_report().not_shown, 1)       # B4 K4: the default is All
        self.assertNotIn('data-not-shown', self.page(fy='2026').content.decode())
        self.assertIn('data-not-shown', self.page().content.decode())

    def test_deleted_project_stays_marked(self):
        rec = self.customer('Gone site')
        Project.objects.filter(pk=rec.project_id).update(is_deleted=True,
                                                         deleted_at=timezone.now())
        report = profit_report()
        self.assertEqual(self.names(report), ['Gone site'])
        self.assertTrue(report.lines[0].project_deleted)
        self.assertIn('Project deleted in PMS', self.page().content.decode())

    def test_deleted_test_site_is_still_excluded(self):
        rec = self.customer('Deleted test')
        Project.objects.filter(pk=rec.project_id).update(is_deleted=True, is_test=True,
                                                         deleted_at=timezone.now())
        report = profit_report()
        self.assertEqual((self.names(report), report.not_shown_out_of_scope), ([], 1))

    def test_hand_added_customer_is_in(self):
        self.customer('By hand', site=False)
        report = profit_report()
        self.assertEqual(self.names(report), ['By hand'])
        self.assertEqual(report.lines[0].pms_changes, ())
        self.assertFalse(report.lines[0].project_deleted)

    def test_pms_change_since_confirmation_is_flagged(self):
        rec = self.customer('Changed')
        self.customer('Unchanged')
        Project.objects.filter(pk=rec.project_id).update(contract_value=D('190000'))
        report = profit_report()
        flagged = {line.name: bool(line.pms_changes) for line in report.lines}
        self.assertEqual(flagged, {'Changed': True, 'Unchanged': False})
        html = self.page().content.decode()
        self.assertEqual(html.count('PMS changed since confirmation'), 1)
        self.assertIn('order amount ₹1,80,000 → ₹1,90,000', html)


# ---------------------------------------------------------------------------
# 3. Periods (F14)
# ---------------------------------------------------------------------------

class PeriodTests(ReportBase):

    def test_financial_year_of_a_month(self):
        self.assertEqual(fy_of(datetime.date(2027, 3, 1)), 2026)
        self.assertEqual(fy_of(datetime.date(2027, 4, 1)), 2027)
        self.assertEqual(fy_of(datetime.date(2026, 1, 1)), 2025)
        self.assertEqual(fy_label(2026), 'FY 2026-27')
        self.assertEqual(fy_label(2099), 'FY 2099-00')

    def test_march_and_april_fall_in_their_years(self):
        self.customer('March', month='2026-03')
        self.customer('April', month='2026-04')
        self.assertEqual([ln.name for ln in profit_report('2025').lines], ['March'])
        self.assertEqual([ln.name for ln in profit_report('2026').lines], ['April'])
        self.assertEqual(sorted(ln.name for ln in profit_report(PERIOD_ALL).lines),
                         ['April', 'March'])

    def test_switch_lists_current_then_earlier_years_then_all(self):
        self.assertEqual(profit_report().periods,
                         (('2026', 'FY 2026-27'), (PERIOD_ALL, 'All years')))
        self.customer('Early', month='2024-02')          # FY 2023-24
        self.assertEqual([v for v, _ in profit_report().periods],
                         ['2026', '2025', '2024', '2023', PERIOD_ALL])

    def test_default_and_unknown_fall_back_to_all(self):
        # B4 K4 / answer 1: no period, or one the switch does not offer, is All.
        self.customer('Old', month='2025-05')
        self.customer('New', month='2026-05')
        for value in (None, '', 'banana', '1999', '2030', '2026-27', '../'):
            with self.subTest(value=value):
                report = profit_report(value)
                self.assertEqual((report.period, report.period_label),
                                 (PERIOD_ALL, 'All years'))
                self.assertEqual([ln.name for ln in report.lines], ['Old', 'New'])
        for params in ({}, {'fy': 'banana'}):
            with self.subTest(params=params):
                response = _client(self.head).get(PAGE, params)
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                self.assertIn('aria-current="true" data-period="all"', html)
                self.assertIn('aria-current="false" data-period="2026"', html)
                self.assertIn(f'href="{EXCEL}?fy=all" data-excel', html)

    def test_switch_order_is_unchanged_with_all_selected(self):
        # Answer 2: current year, earlier years, then All; All is the one selected.
        self.customer('Old', month='2025-05')
        report = profit_report()
        self.assertEqual([v for v, _ in report.periods], ['2026', '2025', PERIOD_ALL])
        html = self.page().content.decode()
        self.assertLess(html.index('data-period="2026"'), html.index('data-period="all"'))

    def test_a_financial_year_still_filters(self):
        self.customer('Old', month='2025-05')
        self.customer('New', month='2026-05')
        self.assertEqual([ln.name for ln in profit_report('2025').lines], ['Old'])
        html = self.page(fy='2026').content.decode()
        self.assertIn('aria-current="true" data-period="2026"', html)
        self.assertIn('New', html)
        self.assertNotIn('>Old<', html)
        _response, wb = self.workbook(fy='2025')
        self.assertEqual(wb.active.cell(epc_profit_excel.FIRST_LINE_ROW, 2).value, 'Old')
        self.assertEqual(wb.active.cell(epc_profit_excel.FIRST_LINE_ROW + 1, 2).value,
                         'Total')

    def test_lots_and_totals_follow_the_period(self):
        self.customer('This year A', order='100000', cost='90000')
        self.customer('Last year', month='2025-06', order='100000', cost='50000')
        this_year = profit_report('2026')
        self.assertEqual((this_year.lines[-1].lot_count, this_year.totals.customers), (1, 1))
        everything = profit_report(PERIOD_ALL)
        self.assertEqual(everything.lines[-1].lot_count, 2)
        self.assertEqual(everything.lines[-1].lot_average, D('30000'))
        self.assertEqual(everything.lines[-1].lot_margin, D('30.00'))
        self.assertEqual(everything.totals.order_amount, D('200000'))


# ---------------------------------------------------------------------------
# 4. Figures, lots and order (F10, H2, H3)
# ---------------------------------------------------------------------------

class FigureTests(ReportBase):

    def test_kapil_and_ekansh(self):
        self.kapil_and_ekansh()
        # K3: same band and month, so by customer name: Ekansh first; K2: the lot's
        # figures go on the lot's LAST row, Kapil's, as in Finance's sheet.
        ekansh, kapil = profit_report().lines
        self.assertEqual((kapil.name, kapil.profit.amount, kapil.profit.margin),
                         ('Kapil Acharya', D('5336'), D('2.96')))
        self.assertEqual((ekansh.name, ekansh.profit.amount, ekansh.profit.margin),
                         ('Ekansh', D('7317'), D('3.73')))
        # Average Margin = (5,336 + 7,317) ÷ 2 = 6,326.50, whole rupees half up (answer 3).
        self.assertEqual((kapil.lot_label, kapil.lot_count, kapil.lot_average,
                          kapil.lot_margin), ('3 kW (2 No.)', 2, D('6327'), D('3.37')))
        self.assertEqual((ekansh.lot_label, ekansh.lot_count, ekansh.lot_average,
                          ekansh.lot_margin), (None, None, None, None))
        html = self.page().content.decode()
        for text in ('Kapil Acharya', 'May-26', '3 kW', '₹1,80,000', '₹1,74,664', '₹5,336',
                     '2.96%', 'Ekansh', '₹1,95,991', '₹1,88,674', '₹7,317', '3.73%'):
            self.assertIn(text, html)
        kapil_row = html.split('data-line="2"', 1)[1].split('</tr>', 1)[0]
        self.assertIn('<td class="r" data-lot>3 kW (2 No.)</td>', kapil_row)
        self.assertIn('<td class="r" data-lot-average>₹6,327</td>', kapil_row)
        self.assertIn('<td class="r" data-lot-margin>3.37%</td>', kapil_row)
        ekansh_row = html.split('data-line="1"', 1)[1].split('</tr>', 1)[0]
        self.assertIn('<td class="r" data-lot></td>', ekansh_row)
        self.assertIn('<th scope="col" class="r">Lot margin %</th>', html)

    def test_a_loss_shows_in_brackets_and_red(self):
        self.customer('Losing', order='175000', cost='181500')
        line = profit_report().lines[0]
        self.assertEqual((line.profit.amount, line.profit.margin), (D('-6500'), D('-3.71')))
        self.assertTrue(line.is_loss)
        html = self.page().content.decode()
        self.assertIn('<td class="r loss" data-profit>(₹6,500)</td>', html)
        self.assertIn('<td class="r loss" data-margin>(3.71%)</td>', html)

    def test_band_edges(self):
        # K1: below 4; 4 to 6 with both ends in; above 6.
        for size, band in (('0.50', 0), ('3', 0), ('3.10', 0), ('3.99', 0), ('4', 1),
                           ('5.50', 1), ('6', 1), ('6.01', 2), ('6.60', 2), ('39.68', 2)):
            with self.subTest(size=size):
                self.assertEqual(lot_band(D(size)), band)
        self.assertEqual(LOT_BAND_LIMITS, (D('4'), D('6')))
        self.assertEqual(LOT_BAND_LABELS, ('3 kW', '4-6 kW', '>6 kW'))

    def test_three_bands_in_the_report(self):
        self.customer('Three point one', size='3.10', order='190000', cost='170000')
        self.customer('Exactly four', size='4', order='240000', cost='220000')
        self.customer('Exactly six', size='6', order='360000', cost='330000')
        self.customer('Six point six', size='6.60', order='400000', cost='350000')
        self.customer('Three', size='3', order='180000', cost='160000')
        lines = profit_report().lines
        self.assertEqual([(ln.name, ln.band) for ln in lines], [
            ('Three', 0), ('Three point one', 0), ('Exactly four', 1), ('Exactly six', 1),
            ('Six point six', 2)])
        self.assertEqual([ln.lot_label for ln in lines],
                         [None, '3 kW (2 No.)', None, '4-6 kW (2 No.)', '>6 kW (1 No.)'])
        # 3 kW: (20,000 + 20,000) ÷ 2; 4-6 kW: (20,000 + 30,000) ÷ 2; >6 kW: 50,000.
        self.assertEqual([ln.lot_average for ln in lines],
                         [None, D('20000'), None, D('25000'), D('50000')])
        self.assertEqual([ln.lot_margin for ln in lines],
                         [None, D('10.81'), None, D('8.33'), D('12.50')])
        self.assertEqual([ln.band_first for ln in lines], [True, False, True, False, True])
        html = self.page().content.decode()
        self.assertEqual(html.count('<tr class="lot"'), 2)    # a rule above bands 2 and 3

    def test_order_is_band_then_month_then_customer(self):
        # K3: inside a band, sizes are not an order key: 3.10 in April before 3 in May.
        self.customer('Five', size='5', order='300000', cost='240000')
        self.customer('Three point one', size='3.10', month='2026-04', order='190000',
                      cost='170000')
        self.customer('Three A', order='180000', cost='160000')
        self.customer('Three B', month='2026-06', order='180000', cost='170000')
        lines = profit_report().lines
        self.assertEqual([ln.name for ln in lines],
                         ['Three point one', 'Three A', 'Three B', 'Five'])
        self.assertEqual([ln.serial for ln in lines], [1, 2, 3, 4])
        self.assertEqual([ln.lot_count for ln in lines], [None, None, 3, 1])

    def test_average_margin_is_rupees_per_customer(self):
        # K2: not a percentage. (10,000 + 20,000 + 20,000) ÷ 3 = 16,666.67 -> ₹16,667.
        self.customer('A', order='180000', cost='170000')
        self.customer('B', order='180000', cost='160000')
        self.customer('C', size='3.10', order='190000', cost='170000')
        last = profit_report().lines[-1]
        self.assertEqual((last.lot_average, last.lot_margin), (D('16667'), D('9.09')))
        html = self.page().content.decode()
        self.assertIn('data-lot-average>₹16,667</td>', html)
        self.assertIn('data-lot-margin>9.09%</td>', html)

    def test_a_one_customer_lot(self):
        self.customer('Only one', size='10', order='540000', cost='450000')
        (line,) = profit_report().lines
        self.assertEqual((line.lot_label, line.lot_count, line.lot_average, line.lot_margin),
                         ('>6 kW (1 No.)', 1, D('90000'), D('16.67')))
        self.assertTrue(line.band_first)

    def test_a_losing_lot_averages_to_a_loss(self):
        self.customer('Loss A', size='5', order='255000', cost='282061')
        self.customer('Gain B', size='5', order='300000', cost='294320')
        last = profit_report().lines[-1]
        # (−27,061 + 5,680) ÷ 2 = −10,690.50 -> −10,691 (half up, away from zero).
        self.assertEqual(last.lot_average, D('-10691'))
        html = self.page().content.decode()
        self.assertIn('<td class="r loss" data-lot-average>(₹10,691)</td>', html)

    def test_order_within_a_lot_is_month_then_customer(self):
        self.customer('zed', month='2026-05')
        self.customer('Amit', month='2026-05')
        self.customer('Old', month='2026-04')
        self.assertEqual([ln.name for ln in profit_report().lines], ['Old', 'Amit', 'zed'])

    def test_totals(self):
        self.kapil_and_ekansh()
        self.customer('Losing', size='5', order='175000', cost='181500')
        t = profit_report().totals
        self.assertEqual((t.customers, t.capacity, t.order_amount, t.direct_cost),
                         (3, D('11'), D('550991'), D('544838')))
        self.assertEqual((t.profit.amount, t.profit.margin), (D('6153'), D('1.12')))
        # K5: 6,153 ÷ 11 kW = 559.36 -> ₹559 (answer 3: whole rupees).
        self.assertEqual(t.profit_per_kw, D('559'))
        html = self.page().content.decode()
        self.assertIn('data-tile="profit"><span class="v">₹6,153</span>', html)
        self.assertIn('data-tile="margin"><span class="v">1.12%</span>', html)
        self.assertIn('data-tile="per_kw"><span class="v">₹559</span><span class="l">Profit '
                      'per kW</span>', html)

    def test_a_loss_per_kw_is_in_brackets(self):
        self.customer('Losing', order='175000', cost='181500')
        self.assertEqual(profit_report().totals.profit_per_kw, D('-2167'))  # −6,500 ÷ 3
        self.assertIn('data-tile="per_kw"><span class="v loss">(₹2,167)</span>',
                      self.page().content.decode())

    def test_not_ready_line(self):
        self.customer('Confirmed')
        self.customer('Ready', confirmed=False)
        left = self.customer('Left', confirmed=False)
        leave_out(self.fin.user, left, 'n')
        # CX-B3 P5: costs needed starts at Completed; Customer Handover Done alone no more.
        handed = self.make_site('Handed over')
        Project.objects.filter(pk=handed.pk).update(status='Commissioned')
        self.handover(self.make_site('Nothing yet'))
        report = profit_report()
        self.assertEqual((report.to_fill, report.to_fill_costs_needed, report.waiting,
                          report.left_out), (2, 1, 1, 1))
        self.assertIn('2 to fill (1 completed, costs needed) · 1 waiting for the Finance '
                      'Head · 1 left out', self.page().content.decode())

    def test_no_confirmed_customers(self):
        self.customer('Ready', confirmed=False)
        html = self.page().content.decode()
        self.assertIn('No confirmed customers in this period', html)
        self.assertNotIn('id="epc-lines"', html)
        self.assertNotIn('id="totals"', html)
        self.assertNotIn('data-excel', html)
        self.assertIn('0 to fill (0 completed, costs needed) · 1 waiting', html)
        _response, wb = self.workbook()
        values = [c.value for row in wb.active.iter_rows() for c in row if c.value]
        self.assertIn(epc_profit_excel.NO_LINES_TEXT, values)
        self.assertNotIn('Total', values)


# ---------------------------------------------------------------------------
# 5. The Excel (H8, H9)
# ---------------------------------------------------------------------------

class ExcelTests(ReportBase):

    def fill(self):
        self.kapil_and_ekansh()
        self.customer('Losing', size='5', order='175000.50', cost='181500')
        self.customer('=SUM(A1:A9)', size='5', order='100000', cost='90000', site=False)
        self.customer('+91 Plus', size='5', order='100000', cost='90000', site=False)

    def test_every_cell_equals_the_report_the_page_draws(self):
        self.fill()
        report = profit_report()
        response, wb = self.workbook()
        ws = wb.active
        html = self.page().content.decode()
        self.assertEqual(len(report.lines), 5)
        for i, line in enumerate(report.lines):
            row = epc_profit_excel.FIRST_LINE_ROW + i
            cells = [ws.cell(row=row, column=c).value for c in range(1, 11)]
            with self.subTest(customer=line.name):
                self.assertEqual(cells[0], line.serial)
                self.assertEqual(cells[1], line.name)
                self.assertEqual(cells[2].date(), line.month)
                for got, want in ((cells[3], line.size), (cells[4], line.order_amount),
                                  (cells[5], line.direct_cost), (cells[6], line.profit.amount)):
                    self.assertEqual(D(str(got)), want)
                self.assertEqual(D(str(cells[7])), line.profit.margin / 100)
                # The page draws the same figures.
                row_html = html.split(f'data-line="{line.serial}"', 1)[1].split('</tr>', 1)[0]
                for text in (report_month(line.month), kw_text(line.size),
                             money(line.order_amount), money(line.direct_cost),
                             bracket_money(line.profit.amount),
                             bracket_percent(line.profit.margin)):
                    self.assertIn(text, row_html)
                # K1 / K2: Lot of (text) and Average Margin (rupees) on the lot's last row.
                if line.lot_label is None:
                    self.assertEqual((cells[8], cells[9]), (None, None))
                else:
                    self.assertEqual(cells[8], line.lot_label)
                    self.assertEqual(D(str(cells[9])), line.lot_average)
                    for text in (line.lot_label, bracket_money(line.lot_average),
                                 bracket_percent(line.lot_margin)):
                        self.assertIn(text, row_html)
        self.assertEqual(sum(1 for ln in report.lines if ln.lot_label), 2)
        total = epc_profit_excel.FIRST_LINE_ROW + len(report.lines)
        t = report.totals
        cells = [ws.cell(row=total, column=c).value for c in range(1, 11)]
        self.assertEqual(cells[1], 'Total')
        self.assertEqual([D(str(v)) for v in cells[3:7]],
                         [t.capacity, t.order_amount, t.direct_cost, t.profit.amount])
        self.assertEqual(D(str(cells[7])), t.profit.margin / 100)
        self.assertEqual((cells[0], cells[2], cells[8], cells[9]), (None, None, None, None))
        self.assertIn(money(t.order_amount), html)
        # K5: Finance's closing line, the figure under Profit/(Loss), whole rupees.
        cells = [ws.cell(row=total + 1, column=c).value for c in range(1, 11)]
        self.assertEqual(cells[1], epc_profit_excel.PER_KW_TEXT)
        self.assertEqual(cells[1], 'Avg gross margin per kW')
        self.assertEqual(D(str(cells[6])), t.profit_per_kw)
        self.assertEqual([c for i, c in enumerate(cells) if i not in (1, 6)], [None] * 8)
        self.assertIn(f'data-tile="per_kw"><span class="v">{bracket_money(t.profit_per_kw)}',
                      html)

    def test_kapil_and_ekansh_in_the_file(self):
        self.kapil_and_ekansh()
        _response, wb = self.workbook()
        ws = wb.active
        first, second = epc_profit_excel.FIRST_LINE_ROW, epc_profit_excel.FIRST_LINE_ROW + 1
        self.assertEqual([ws.cell(first, c).value for c in (1, 2, 4, 5, 6, 7, 9, 10)],
                         [1, 'Ekansh', 3, 195991, 188674, 7317, None, None])
        self.assertEqual(D(str(ws.cell(first, 8).value)), D('0.0373'))
        # K2: the lot's figures on Kapil's row, the lot's last; Average Margin in rupees.
        self.assertEqual([ws.cell(second, c).value for c in (1, 2, 4, 5, 6, 7, 9, 10)],
                         [2, 'Kapil Acharya', 3, 180000, 174664, 5336, '3 kW (2 No.)', 6327])
        self.assertEqual(D(str(ws.cell(second, 8).value)), D('0.0296'))
        self.assertEqual(ws.cell(second, 10).number_format, '#,##0;(#,##0)')
        self.assertEqual(ws.cell(first, 3).value.date(), datetime.date(2026, 5, 1))
        # K5: (5,336 + 7,317) ÷ 6 kW = 2,108.83 -> 2,109.
        per_kw = epc_profit_excel.FIRST_LINE_ROW + 3
        self.assertEqual((ws.cell(per_kw, 2).value, ws.cell(per_kw, 7).value),
                         ('Avg gross margin per kW', 2109))
        self.assertEqual(ws.cell(per_kw, 7).number_format, '#,##0;(#,##0)')

    def test_no_formula_anywhere(self):
        self.fill()
        response, wb = self.workbook()
        for row in wb.active.iter_rows():
            for cell in row:
                self.assertNotEqual(cell.data_type, 'f', cell.coordinate)
        with zipfile.ZipFile(io.BytesIO(response.content)) as z:
            sheets = [n for n in z.namelist() if n.startswith('xl/worksheets/')
                      and n.endswith('.xml')]
            self.assertEqual(len(sheets), 1)
            xml = z.read(sheets[0]).decode()
        self.assertNotIn('<f>', xml)
        self.assertNotIn('<f ', xml)

    def test_headers_layout_and_types(self):
        self.fill()
        response, wb = self.workbook()
        self.assertEqual(len(wb.worksheets), 1)
        ws = wb.active
        self.assertEqual(ws.cell(epc_profit_excel.TITLE_ROW, 1).value,
                         'EPC Project wise Revenue and Expenses · All years')
        self.assertEqual(tuple(ws.cell(epc_profit_excel.HEADER_ROW, c).value
                               for c in range(1, 11)), REPORT_COLUMNS)
        self.assertEqual(REPORT_COLUMNS, (
            'S. No.', 'Customer Name', 'Month', 'Capacity', 'Order Amount Including GST',
            'Direct Cost', 'Profit/(Loss)', 'Profit %age', 'Lot of', 'Average Margin'))
        row = epc_profit_excel.FIRST_LINE_ROW
        self.assertIsInstance(ws.cell(row, 3).value, datetime.datetime)
        self.assertEqual(ws.cell(row, 3).number_format, 'mmm-yy')
        self.assertEqual(ws.cell(row, 2).data_type, 's')
        for column in (1, 4, 5, 6, 7, 8):
            self.assertEqual(ws.cell(row, column).data_type, 'n', column)
        self.assertEqual(ws.cell(row, 5).number_format, '#,##0;(#,##0)')
        self.assertEqual(ws.cell(row, 8).number_format, '0.00%;(0.00%)')
        # K1 / K2: on a lot's last row (Kapil, the 3 kW lot's second), Lot of is text and
        # Average Margin a whole-rupee amount.
        self.assertEqual(ws.cell(row + 1, 2).value, 'Kapil Acharya')
        self.assertEqual(ws.cell(row + 1, 9).data_type, 's')
        self.assertEqual(ws.cell(row + 1, 10).data_type, 'n')
        self.assertEqual(ws.cell(row + 1, 10).number_format, '#,##0;(#,##0)')
        losing = next(r for r in range(row, row + 5) if ws.cell(r, 2).value == 'Losing')
        self.assertEqual(ws.cell(losing, 5).number_format, '#,##0.00;(#,##0.00)')  # paise
        self.assertEqual(ws.cell(losing, 6).number_format, '#,##0;(#,##0)')
        self.assertEqual(ws.cell(losing, 7).number_format, '#,##0.00;(#,##0.00)')
        self.assertLess(ws.cell(losing, 7).value, 0)
        # Five lines, the total row, the per-kW line, a blank row, then the notes.
        notes = [ws.cell(r, 1).value for r in range(row + 8, ws.max_row + 1)]
        self.assertEqual(notes, [
            'Period: all years.',
            'All amounts include GST. Profit is GST-inclusive.',
            'Confirmed customers only. Capacity is the sold size in kW.',
            'Made on 8 Dec 2026 from Horizon PMS.'])
        self.assertEqual(ws.page_setup.orientation, 'landscape')
        self.assertEqual((ws.page_setup.fitToWidth, ws.page_setup.fitToHeight), (1, 0))
        self.assertTrue(ws.sheet_properties.pageSetUpPr.fitToPage)

    def test_names_starting_with_formula_characters_stay_text(self):
        self.fill()
        _response, wb = self.workbook()
        ws = wb.active
        names = {ws.cell(r, 2).value: ws.cell(r, 2).data_type
                 for r in range(epc_profit_excel.FIRST_LINE_ROW, ws.max_row + 1)
                 if ws.cell(r, 2).value}
        self.assertEqual(names['=SUM(A1:A9)'], 's')
        self.assertEqual(names['+91 Plus'], 's')

    def test_file_name_and_period(self):
        self.customer('Old', month='2025-05')
        # B4 K4: no period is All.
        for fy in (None, PERIOD_ALL):
            with self.subTest(fy=fy):
                response, wb = self.workbook(fy=fy)
                self.assertEqual(response['Content-Type'], epc_profit_excel.XLSX_TYPE)
                self.assertEqual(response['Content-Disposition'], 'attachment; filename="EPC '
                                 'Project wise Revenue and Expenses All.xlsx"')
                self.assertEqual(wb.active.cell(epc_profit_excel.FIRST_LINE_ROW, 2).value,
                                 'Old')
                self.assertIn('Period: all years.', [c.value for c in wb.active['A']])
        response, wb = self.workbook(fy='2026')
        self.assertEqual(response['Content-Disposition'], 'attachment; filename="EPC Project '
                         'wise Revenue and Expenses FY 2026-27.xlsx"')
        self.assertEqual(wb.active.cell(epc_profit_excel.FIRST_LINE_ROW, 2).value,
                         epc_profit_excel.NO_LINES_TEXT)
        response, wb = self.workbook(fy='2025')
        self.assertIn('FY 2025-26.xlsx', response['Content-Disposition'])

    def test_page_links_the_download_for_its_period(self):
        self.customer('Old', month='2025-05')
        html = self.page(fy='2025').content.decode()
        self.assertIn(f'href="{EXCEL}?fy=2025" data-excel', html)


# ---------------------------------------------------------------------------
# 6. Writes nothing (F12); fixed query count
# ---------------------------------------------------------------------------

class NoWriteAndQueryTests(ReportBase):

    def test_opening_and_downloading_write_nothing(self):
        self.kapil_and_ekansh()
        client = _client(self.head)                    # the login's own row comes first
        before = (list(EpcProfitRecord.objects.values_list('pk', 'updated_at')),
                  EpcProfitHistory.objects.count(),
                  ActivityLog.objects.count(), StatusTransition.objects.count())
        for url in (PAGE, EXCEL):
            for fy in ('', '2025', PERIOD_ALL):
                self.assertEqual(client.get(url, {'fy': fy}).status_code, 200)
        after = (list(EpcProfitRecord.objects.values_list('pk', 'updated_at')),
                 EpcProfitHistory.objects.count(),
                 ActivityLog.objects.count(), StatusTransition.objects.count())
        self.assertEqual(before, after)

    def test_report_is_four_queries(self):
        # FIN-P-B5 (pin moved 3 -> 4, accepted 12 Dec): entry_rows()' three, plus one read
        # of the report's sites for the project columns.
        self.kapil_and_ekansh()
        with self.assertNumQueries(4):
            profit_report()

    def test_same_query_count_at_3_and_60_customers(self):
        def counts():
            client = _client(self.head)
            out = []
            for url in (PAGE, EXCEL):
                with CaptureQueriesContext(connection) as ctx:
                    self.assertEqual(client.get(url).status_code, 200)
                out.append(len(ctx))
            return out

        for i in range(3):
            self.customer(f'Small {i}', size=str(3 + i))
        small = counts()
        for i in range(57):
            self.customer(f'Bulk {i}', size=str(3 + i % 4), month='2026-0' + str(4 + i % 5),
                          cost=str(150000 + i * 1000), site=i % 6 != 0)
        large = counts()
        self.assertEqual(len(profit_report().lines), 60)
        print(f'\nEPC report queries (page, excel), 3 / 60 customers: {small} / {large}')
        self.assertEqual(small, large)


# ---------------------------------------------------------------------------
# 7. Links (H11)
# ---------------------------------------------------------------------------

class LinkTests(ReportBase):

    def more_row_finance(self, profile):
        response = _client(profile).get(reverse('site_dashboard'))
        self.assertEqual(response.status_code, 200)
        groups = {g['label']: g['links'] for g in response.context['more_groups']}
        return {link['label']: link['href'] for link in groups.get('Finance', [])}

    def test_more_row(self):
        for profile in (self.head, self.ceo, self.admin):
            with self.subTest(role=profile.role, head=profile.is_finance_head):
                self.assertEqual(self.more_row_finance(profile).get('EPC report'), PAGE)
        for label in ('Finance', 'System Admin', 'PM', 'SCM'):
            with self.subTest(who=label):
                self.assertNotIn('EPC report', self.more_row_finance(self.refused[label]))

    def test_finance_head_page(self):
        link = f'href="{PAGE}" data-epc-report'
        for profile, shown in ((self.head, True), (self.ceo, True), (self.admin, True),
                               (self.refused['System Admin'], False)):
            with self.subTest(role=profile.role):
                response = _client(profile).get(reverse('finance_head'))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(link in response.content.decode(), shown)

    def test_epc_costs_page(self):
        link = f'href="{PAGE}" data-epc-report'
        for profile, shown in ((self.head, True), (self.fin, False)):
            with self.subTest(head=profile.is_finance_head):
                response = _client(profile).get(reverse('finance_epc'))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(link in response.content.decode(), shown)

    def test_report_links_out_only_where_the_viewer_may_go(self):
        self.customer('Kapil Acharya')
        costs, head_page = (f'href="{reverse("finance_epc")}" data-epc-costs',
                            f'href="{reverse("finance_head")}" data-finance-head')
        for profile, costs_shown in ((self.head, True), (self.ceo, False), (self.admin, False)):
            with self.subTest(role=profile.role):
                html = self.page(profile).content.decode()
                self.assertEqual(costs in html, costs_shown)
                self.assertIn(head_page, html)
