"""OCF-B1 — the Order Confirmation record and the site BD's draft form.

WHY THIS FILE EXISTS
--------------------
The form holds a customer's personal details on a site page every BD can open, and later
sessions put the price and the customer's acceptance on the same record. What is pinned
(Zuber's rulings and the pre-flight answers, 30 Dec 2026):
* A1, A2, Q1, Q2. Who reads, who saves, who is told nothing; a Cancelled site stays readable.
* A3. No BD on the site.            * A4. Nothing is written to Project or its money.
* A5. Where each value came from.   * A6. Numbers are refused, never guessed.
* A7, Q6. No 12-digit number.       * A8. Gaps are listed, wrong values refused.
* A9, Q8. An out-of-date page.      * A10. One activity line, without personal details.
* A11. The switch: off means 404, no link, no query.
* OCF13. A version that is not a draft cannot be changed.
* Q3, Q4. What is prefilled.        * Q5. Answers that no longer apply are cleared, and said.

Run with:
    python manage.py test projects.tests_ocf_b1 --settings=solarpms.test_settings
The two-connection tests need Postgres and are skipped on SQLite. They run under the real
settings, on a throwaway Postgres test database:
    python manage.py test projects.tests_ocf_b1.SimultaneousTests
"""
import threading
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest import mock, skipUnless

from django.db import IntegrityError, connection, transaction
from django.db.models import ProtectedError
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from . import order_confirmation as oc
from .models import (
    ActivityLog, OrderConfirmation, OrderConfirmationVersion as Version, PaymentMilestone,
    PaymentReceipt, Project, ProjectPhase, SiteQaqcAssignment, Task, TaskTemplate,
    TaskTemplatePhase, TaskTemplateTask,
)
from .permissions import user_can_edit_order_confirmation, user_can_view_order_confirmation
from .tests_milestone_log import _client, _profile

ON_POSTGRES = connection.vendor == 'postgresql'
LIVE = override_settings(ORDER_CONFIRMATION_LIVE=True)

#: A form with every detail filled in, as the page posts it. Direct payment, site ready.
FULL = {
    'customer_name': 'Meera Shah', 'address': '12 Sun Road\nNear the park', 'pin_code': '110001',
    'city': 'Delhi', 'customer_state': 'Delhi', 'mobile': '9876543210',
    'email': 'meera@example.com', 'order_date': '2026-12-01', 'bill_name': 'R Shah',
    'property_owner': 'R Shah', 'size_kw': '5.5', 'sanctioned_load': '7',
    'sanctioned_load_unit': 'kVA', 'discom': 'tata_power', 'module_make': 'Waaree',
    'module_type': 'TOPCon bifacial', 'module_dcr': 'dcr', 'module_rating_w': '550',
    'inverter_make': 'Growatt', 'inverter_rating_kw': '5', 'phase': 'single',
    'roof_type': 'RCC', 'structure_type': 'Elevated', 'installation_type': 'on_grid',
    'om_promised': 'Two years free', 'subsidy_required': 'yes', 'design_approved': 'no',
    'bill_correction': 'none', 'payment_mode': 'direct', 'site_readiness': 'ready',
    'kyc_electricity_bill': 'yes', 'kyc_pan': 'yes', 'kyc_aadhaar': 'yes',
    'kyc_property_tax': 'no', 'kyc_cancelled_cheque': 'no', 'kyc_photo': 'yes',
}
FINANCING = {
    'payment_mode': 'financing', 'emi_status': 'pending', 'kyc_salary_slips': 'yes',
    'kyc_bank_statement': 'no', 'kyc_gst_certificate': 'no', 'kyc_itr': 'yes',
}


def _people(test):
    test.bd = _profile('ocfb1_bd', 'BD')
    test.other_bd = _profile('ocfb1_bd2', 'BD')
    test.pm = _profile('ocfb1_pm', 'PM')
    test.pc = _profile('ocfb1_pc', 'Project Coordinator')
    test.finance = _profile('ocfb1_fin', 'Finance')


def _site(test, **changes):
    values = dict(
        customer_name='Meera Shah', status='Active', project_type='Residential',
        customer_phone='9876543210', customer_email='meera@example.com', site_address='',
        city='Delhi', state='New Delhi', dc_capacity_kw=Decimal('5.50'),
        assigned_pm=test.pm, bd=test.bd, activated_at=timezone.now())
    site = Project.objects.create(**{**values, **changes})
    site.coordinators.add(test.pc)
    return site


class Form:
    """The page and its save, called as a browser calls them."""

    def url(self, site=None):
        return reverse('order_confirmation_form', args=[(site or self.site).project_id])

    def open(self, who, site=None):
        return _client(who).get(self.url(site))

    def post(self, who, values=None, *, token=None, site=None, **changes):
        site = site or self.site
        token = oc.page_token(oc.newest_version(site)) if token is None else token
        return _client(who).post(self.url(site), {
            **(FULL if values is None else values), 'page': token, **changes})

    def version(self, site=None):
        return oc.newest_version(site or self.site)

    def errors(self, response):
        return response.context['form'].errors


@LIVE
class OcfCase(Form, TestCase):

    def setUp(self):
        _people(self)
        self.site = _site(self)


# ---------------------------------------------------------------------------
# A1, A2, Q1 — who
# ---------------------------------------------------------------------------

class WhoTests(OcfCase):

    def setUp(self):
        super().setUp()
        self.post(self.bd)
        self.before = Version.objects.values().get()

    def assert_answers(self, who, get, post):
        response = self.open(who)
        self.assertEqual(response.status_code, get, who.role)
        if get == 200 and post != 302:
            self.assertContains(response, 'Two years free')
            self.assertNotContains(response, 'id="i-')      # no box of the form
            self.assertNotContains(response, 'Save draft')
        elif get != 200:
            self.assertNotContains(response, 'Two years free', status_code=get)
        self.assertEqual(self.post(who, customer_name='Changed').status_code, post, who.role)
        if post != 302:
            self.assertEqual(Version.objects.values().get(), self.before, who.role)

    def test_the_sites_own_bd_reads_and_saves(self):
        self.assertContains(self.open(self.bd), 'Save draft')
        self.assert_answers(self.bd, 200, 302)
        self.assertEqual(self.version().customer_name, 'Changed')

    def test_readers_read_and_cannot_save(self):
        for who in (self.pm, self.pc, self.finance, _profile('r_ceo', 'CEO'),
                    _profile('r_admin', 'Admin'), _profile('r_sys', 'System Admin')):
            with self.subTest(who.role):
                self.assert_answers(who, 200, 403)

    def test_everyone_else_is_told_nothing(self):
        for who in (self.other_bd, _profile('x_scm', 'SCM'), _profile('x_se', 'Site Engineer'),
                    _profile('x_design', 'Design'), _profile('x_pm', 'PM'),
                    _profile('x_pc', 'Project Coordinator')):
            with self.subTest(who.role):
                self.assert_answers(who, 404, 404)

    def test_an_engineer_and_a_designer_who_work_on_the_site_are_told_nothing(self):
        se, designer = _profile('w_se', 'Site Engineer'), _profile('w_design', 'Design')
        phase = ProjectPhase.objects.create(project=self.site, phase_name='P', phase_order=1)
        Task.objects.create(phase=phase, task_name='T', assigned_role='Site Engineer',
                            assigned_to=se, task_order=1)
        Project.objects.filter(pk=self.site.pk).update(assigned_design=designer)
        for who in (se, designer):
            self.assertEqual(_client(who).get(
                reverse('project_overview', args=[self.site.project_id])).status_code, 200)
            self.assert_answers(who, 404, 404)

    def test_another_bd_gets_nothing_even_as_pm_or_coordinator(self):
        self.site.coordinators.add(self.other_bd)
        self.assert_answers(self.other_bd, 404, 404)
        self.site.coordinators.remove(self.other_bd)
        Project.objects.filter(pk=self.site.pk).update(assigned_pm=self.other_bd)
        self.assert_answers(self.other_bd, 404, 404)

    def test_a_pm_who_is_only_the_qaqc_engineer_is_refused(self):
        """No such seat exists on a Residential site today; the rule must not depend on it."""
        engineer = _profile('q_pm', 'PM')
        SiteQaqcAssignment.objects.create(project=self.site, engineer=engineer,
                                          assigned_by=self.pm)
        self.assertFalse(user_can_view_order_confirmation(engineer.user, self.site))
        self.assert_answers(engineer, 404, 404)

    def test_an_inactive_person_is_refused(self):
        for who in (self.bd, self.pm, self.pc, self.finance):
            with self.subTest(who.role):
                type(who).objects.filter(pk=who.pk).update(is_active=False)
                who.refresh_from_db()
                self.assertFalse(user_can_view_order_confirmation(who.user, self.site))
                self.assertFalse(user_can_edit_order_confirmation(who.user, self.site))
                self.assert_answers(who, 404, 404)

    def test_a_switched_off_login_is_refused(self):
        self.bd.user.is_active = False
        self.assertFalse(user_can_view_order_confirmation(self.bd.user, self.site))

    def test_nobody_logged_in_goes_to_the_login_page(self):
        response = Client(SERVER_NAME='localhost').get(self.url())
        self.assertRedirects(response, '/login/', fetch_redirect_response=False)

    def test_a_new_bd_takes_over_the_draft_and_the_old_one_gets_nothing(self):
        Project.objects.filter(pk=self.site.pk).update(bd=self.other_bd)
        self.assert_answers(self.bd, 404, 404)
        self.assertContains(self.open(self.other_bd), 'Two years free')
        self.assertEqual(self.post(self.other_bd, city='Agra').status_code, 302)
        version = self.version()
        self.assertEqual((version.city, version.updated_by, version.created_by),
                         ('Agra', self.other_bd, self.bd))

    def test_the_writer_asks_again_under_the_lock(self):
        """The BD changed after the view had let the request through."""
        with mock.patch('projects.views_order_confirmation.user_can_edit_order_confirmation',
                        return_value=True):
            response = self.post(self.pm, customer_name='Changed')
        self.assertRedirects(response, self.url(), fetch_redirect_response=False)
        self.assertEqual(Version.objects.values().get(), self.before)


# ---------------------------------------------------------------------------
# A1, Q2 — which sites
# ---------------------------------------------------------------------------

class WhichSiteTests(OcfCase):

    def test_open_statuses(self):
        for status in ('Active', 'In Progress', 'On Hold', 'Commissioned'):
            with self.subTest(status):
                site = _site(self, status=status)
                self.assertEqual(self.open(self.bd, site).status_code, 200)
                self.assertEqual(self.post(self.bd, site=site).status_code, 302)
                self.assertIsNotNone(self.version(site))

    def test_refused_sites_without_a_form(self):
        for label, changes in (
                ('Draft', {'status': 'Draft'}), ('Cancelled', {'status': 'Cancelled'}),
                ('deleted', {'is_deleted': True}), ('RESCO', {'project_type': 'OPEX'}),
                ('CAPEX', {'project_type': 'CAPEX'})):
            site = _site(self, **changes)
            for who in (self.bd, self.pm, self.finance):
                with self.subTest(label, who=who.role):
                    self.assertEqual(self.open(who, site).status_code, 404)
                    self.assertIn(self.post(who, site=site).status_code, (403, 404))
        self.assertFalse(OrderConfirmation.objects.exists())

    def test_a_cancelled_site_keeps_its_form_readable_and_closed(self):
        self.post(self.bd)
        before = Version.objects.values().get()
        Project.objects.filter(pk=self.site.pk).update(status='Cancelled')
        for who in (self.bd, self.pm, self.pc, self.finance):
            with self.subTest(who.role):
                page = self.open(who)
                self.assertContains(page, 'Two years free')
                self.assertContains(page, 'data-cancelled')
                self.assertNotContains(page, 'Save draft')
                self.assertEqual(self.post(who, city='Agra').status_code, 403)
        self.assertEqual(self.open(self.other_bd).status_code, 404)
        self.assertEqual(Version.objects.values().get(), before)

    def test_draft_and_deleted_sites_hide_a_form_they_hold(self):
        self.post(self.bd)
        for changes in ({'status': 'Draft'}, {'status': 'Active', 'is_deleted': True}):
            Project.objects.filter(pk=self.site.pk).update(**changes)
            for who in (self.bd, self.pm, self.finance):
                self.assertEqual(self.open(who).status_code, 404)

    def test_the_form_opens_and_saves_after_the_task_is_done(self):
        phase = ProjectPhase.objects.create(project=self.site, phase_name='P', phase_order=1)
        Task.objects.create(phase=phase, task_name='OCR', assigned_role=Task.BD, task_order=1,
                            status='Done')
        self.assertEqual(self.open(self.bd).status_code, 200)
        self.assertEqual(self.post(self.bd).status_code, 302)

    def test_no_bd(self):
        line = 'No BD is set for this site. Ask the PM to set the BD.'
        Project.objects.filter(pk=self.site.pk).update(bd=None)
        for who in (self.pm, self.finance):
            self.assertContains(self.open(who), line)
        self.assertEqual(self.open(self.bd).status_code, 404)
        self.assertEqual(self.post(self.bd).status_code, 404)

    def test_readers_are_told_when_the_form_is_not_started(self):
        page = self.open(self.pm)
        self.assertContains(page, 'has not started this form yet')
        self.assertNotContains(page, 'No BD is set')


# ---------------------------------------------------------------------------
# A11 — the switch, and the two links
# ---------------------------------------------------------------------------

def _ocr_task(site):
    """The site's Order Confirmation task and another BD-less template task, as activation
    makes them."""
    template = TaskTemplate.objects.create(project_type='Residential', version_no=99)
    template_phase = TaskTemplatePhase.objects.create(template=template, code='P', label='P',
                                                      sort_order=1)
    phase = ProjectPhase.objects.create(project=site, phase_name='P', phase_order=1)
    tasks = []
    for order, (code, role) in enumerate(((oc.OCR_TASK_CODE, Task.BD), ('SLD', 'Design'),
                                          ('DOCUMENT_PREPARATION', 'PM')), start=1):
        row = TaskTemplateTask.objects.create(phase=template_phase, code=code, label=code,
                                              sort_order=order, assigned_role=role)
        tasks.append(Task.objects.create(phase=phase, task_name=f'Renamed {order}',
                                         assigned_role=role, task_order=order,
                                         template_task=row))
    return tasks


class SwitchAndLinkTests(OcfCase):

    BUTTON, ROW = 'id="orderConfirmationBtn"', 'data-order-confirmation-link'

    def setUp(self):
        super().setUp()
        self.tasks = _ocr_task(self.site)
        self.page = reverse('project_overview', args=[self.site.project_id])

    def overview(self, who):
        client = _client(who)
        client.get(self.page)   # the first view fills per-process caches
        with CaptureQueriesContext(connection) as queries:
            response = client.get(self.page)
        self.assertEqual(response.status_code, 200)
        return response.content.decode(), len(queries)

    @override_settings(ORDER_CONFIRMATION_LIVE=False)
    def test_off_is_404_for_everyone_without_a_query_for_the_form(self):
        for who in (self.bd, self.pm, self.finance, self.other_bd):
            client = _client(who)
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(client.get(self.url()).status_code, 404)
            self.assertFalse([q for q in queries if 'orderconfirmation' in q['sql']
                              or 'projects_project"' in q['sql']])
            self.assertEqual(self.post(who, token='new').status_code, 404)
        self.assertFalse(OrderConfirmation.objects.exists())

    def test_default_is_off(self):
        from django.conf import settings
        import solarpms.settings as real
        self.assertTrue(settings.ORDER_CONFIRMATION_LIVE)      # this class turns it on
        with open(real.__file__, encoding='utf-8') as source:
            self.assertIn("config('ORDER_CONFIRMATION_LIVE', default=False, cast=bool)",
                          source.read())

    def test_links_and_query_counts_on_and_off(self):
        for who, shown in ((self.bd, 1), (self.pm, 1), (self.pc, 1), (self.finance, 1),
                           (_profile('l_ceo', 'CEO'), 1), (_profile('l_scm', 'SCM'), 0),
                           (self.other_bd, 0)):
            with self.subTest(who.role):
                on, on_count = self.overview(who)
                with override_settings(ORDER_CONFIRMATION_LIVE=False):
                    off, off_count = self.overview(who)
                self.assertEqual((on.count(self.BUTTON), on.count(self.ROW)), (shown, shown))
                self.assertEqual((off.count(self.BUTTON), off.count(self.ROW)), (0, 0))
                self.assertEqual(on_count, off_count)

    def test_a_cancelled_site_links_only_to_a_form_that_exists(self):
        with override_settings(ORDER_CONFIRMATION_LIVE=False):
            self.post(self.bd)
        Project.objects.filter(pk=self.site.pk).update(status='Cancelled')
        html, count = self.overview(self.finance)
        self.assertEqual((html.count(self.BUTTON), html.count(self.ROW)), (0, 0))
        with override_settings(ORDER_CONFIRMATION_LIVE=False):
            self.assertEqual(count, self.overview(self.finance)[1] + 1)
        OrderConfirmation.objects.create(project=self.site, created_by=self.bd)
        html, _count = self.overview(self.finance)
        self.assertEqual((html.count(self.BUTTON), html.count(self.ROW)), (1, 1))

    def redraw(self, who, task):
        """One row redrawn after a status change, as HTMX asks for it."""
        client = _client(who)
        with CaptureQueriesContext(connection) as queries:
            response = client.post(
                reverse('task_status_update', args=[self.site.project_id, task.pk]),
                {'status': 'In Progress'}, HTTP_HX_REQUEST='true')
        self.assertContains(response, f'id="task-row-{task.pk}"')
        return response.content.decode(), [
            q['sql'] for q in queries if 'FROM "projects_tasktemplatetask"' in q['sql']]

    def test_the_link_survives_a_row_redraw(self):
        html, _reads = self.redraw(self.pm, self.tasks[0])
        self.assertEqual(html.count(self.ROW), 1)

    def test_another_tasks_row_costs_no_query(self):
        html, reads = self.redraw(self.pm, self.tasks[2])
        with override_settings(ORDER_CONFIRMATION_LIVE=False):
            Task.objects.filter(pk=self.tasks[2].pk).update(status='Not Started')
            _html, reads_off = self.redraw(self.pm, self.tasks[2])
        self.assertEqual(html.count(self.ROW), 0)
        self.assertEqual(len(reads), len(reads_off))


# ---------------------------------------------------------------------------
# The save
# ---------------------------------------------------------------------------

class SaveTests(OcfCase):

    def test_opening_the_page_creates_nothing(self):
        self.open(self.bd)
        self.assertFalse(OrderConfirmation.objects.exists())

    def test_every_value_is_saved_as_typed(self):
        self.post(self.bd, {**FULL, **FINANCING, 'discom': 'other', 'discom_other': 'UPPCL',
                            'site_readiness': 'under_development',
                            'ready_expected_date': '2027-02-10'})
        version = self.version()
        self.assertEqual(oc.version_values(version), {
            'customer_name': 'Meera Shah', 'address': '12 Sun Road\nNear the park',
            'pin_code': '110001', 'city': 'Delhi', 'customer_state': 'Delhi',
            'mobile': '9876543210', 'email': 'meera@example.com',
            'order_date': date(2026, 12, 1), 'bill_name': 'R Shah',
            'property_owner': 'R Shah', 'size_kw': Decimal('5.50'),
            'sanctioned_load': Decimal('7.00'), 'sanctioned_load_unit': 'kVA',
            'discom': 'other', 'discom_other': 'UPPCL', 'module_make': 'Waaree',
            'module_type': 'TOPCon bifacial', 'module_dcr': 'dcr', 'module_rating_w': 550,
            'inverter_make': 'Growatt', 'inverter_rating_kw': Decimal('5.00'),
            'phase': 'single', 'roof_type': 'RCC', 'structure_type': 'Elevated',
            'installation_type': 'on_grid', 'om_promised': 'Two years free',
            'subsidy_required': True, 'design_approved': False, 'bill_correction': 'none',
            'payment_mode': 'financing', 'emi_status': 'pending',
            'site_readiness': 'under_development', 'ready_expected_date': date(2027, 2, 10),
            'kyc_electricity_bill': True, 'kyc_pan': True, 'kyc_aadhaar': True,
            'kyc_property_tax': False, 'kyc_cancelled_cheque': False, 'kyc_photo': True,
            'kyc_salary_slips': True, 'kyc_bank_statement': False,
            'kyc_gst_certificate': False, 'kyc_itr': True})
        self.assertEqual((version.state, version.number, version.save_count), ('draft', 1, 1))
        for column in ('project_cost', 'payment_term_1_pct', 'payment_term_2_pct',
                       'payment_term_3_pct'):
            self.assertIsNone(getattr(version, column))
        # And the page shows them again: posting it back unchanged changes nothing.
        page = self.open(self.bd).context['form']
        again = {row['name']: row['text'] for _title, rows in page.groups() for row in rows}
        self.assertEqual(oc.clean_values(again).values, oc.version_values(version))

    def test_first_save_makes_one_record_and_the_second_makes_none(self):
        self.assertRedirects(self.post(self.bd), self.url())
        self.assertEqual((OrderConfirmation.objects.count(), Version.objects.count()), (1, 1))
        self.assertRedirects(self.post(self.bd, city='Agra'), self.url())
        self.assertEqual((OrderConfirmation.objects.count(), Version.objects.count()), (1, 1))
        version = self.version()
        self.assertEqual((version.city, version.save_count), ('Agra', 2))

    def test_a_save_that_changes_nothing_does_not_age_other_pages(self):
        self.post(self.bd)
        before = Version.objects.values().get()
        self.assertContains(self.client_follow(self.bd), 'Draft saved.')
        self.assertEqual(Version.objects.values().get(), before)

    def client_follow(self, who, **changes):
        return _client(who).post(self.url(), {
            **FULL, 'page': oc.page_token(self.version()), **changes}, follow=True)

    def test_an_empty_form_saves_with_everything_missing(self):
        self.assertEqual(self.post(self.bd, {}).status_code, 302)
        version = self.version()
        for field in oc.FIELDS:
            self.assertTrue(oc.is_blank(getattr(version, field.name)), field.name)
        self.assertEqual(version.sources, {})

    def test_missing_details_are_counted_without_email(self):
        page = self.client_follow(self.bd, email='', bill_name='', roof_type='', kyc_pan='')
        self.assertContains(page, '3 details still missing')
        self.assertEqual([f.name for f in page.context['missing']],
                         ['bill_name', 'roof_type', 'kyc_pan'])
        self.assertNotContains(self.client_follow(self.bd), 'still missing')

    def test_a_blank_yes_or_no_stays_blank(self):
        self.post(self.bd, subsidy_required='', kyc_pan='')
        version = self.version()
        self.assertIsNone(version.subsidy_required)
        self.assertIsNone(version.kyc_pan)
        self.assertIs(version.design_approved, False)
        page = self.open(self.bd)
        self.assertNotContains(page, 'id="i-kyc_pan-no" value="no" autocomplete="off" checked')
        self.assertContains(page, 'id="i-design_approved-no" value="no" autocomplete="off" checked')
        self.assertContains(self.open(self.pm), 'Not filled')

    def test_nothing_else_is_written(self):
        milestone = PaymentMilestone.objects.create(
            project=self.site, milestone_name='M1', amount=Decimal('1000'))
        PaymentReceipt.objects.create(
            milestone=milestone, amount=Decimal('500'), date_received=date(2026, 12, 1),
            mode=PaymentReceipt.MODE_CHOICES[0][0], status=PaymentReceipt.RECORDED,
            recorded_by=self.bd)

        def rows():
            return [list(model.objects.order_by('pk').values())
                    for model in (Project, PaymentMilestone, PaymentReceipt)]

        before = rows()
        self.post(self.bd, customer_name='Someone Else', mobile='9000000001', size_kw='9',
                  customer_state='Goa')
        self.assertEqual(self.version().customer_name, 'Someone Else')
        self.assertEqual(rows(), before)

    def test_one_activity_line_without_personal_details(self):
        before = ActivityLog.objects.filter(project=self.site).count()
        self.post(self.bd)
        self.post(self.bd, city='Agra')
        self.post(self.bd, mobile='bad')
        lines = ActivityLog.objects.filter(project=self.site).order_by('pk')[before:]
        self.assertEqual([(line.action, line.action_code, line.actor) for line in lines],
                         [('Order Confirmation form started', 'order_confirmation_started',
                           self.bd)])

    def test_a_frozen_version_is_refused(self):
        for state in ('sent', 'accepted', 'superseded'):
            with self.subTest(state):
                self.post(self.bd)
                Version.objects.update(state=state)
                before = Version.objects.values().get()
                page = self.client_follow(self.bd, city='Agra')
                self.assertContains(page, 'has been sent to the customer')
                self.assertNotContains(page, 'Save draft')
                self.assertEqual(Version.objects.values().get(), before)
                Version.objects.update(state='draft')


# ---------------------------------------------------------------------------
# A5 — sources
# ---------------------------------------------------------------------------

class SourceTests(OcfCase):

    def test_prefilled_values_are_from_the_project_until_changed(self):
        self.post(self.bd, city='Agra', email='')
        sources = self.version().sources
        self.assertEqual({name for name, source in sources.items() if source == 'project'},
                         {'customer_name', 'mobile', 'customer_state', 'size_kw'})
        self.assertEqual(sources['city'], 'typed')
        self.assertEqual(sources['address'], 'typed')
        self.assertNotIn('email', sources)

    def test_only_changed_fields_change_source(self):
        self.post(self.bd)
        Version.objects.update(sources={**self.version().sources, 'roof_type': 'read'})
        before = self.version().sources
        self.post(self.bd, customer_name='Meera S Shah', phase='')
        after = self.version().sources
        self.assertEqual(before['customer_name'], 'project')
        self.assertEqual({name: (before.get(name), after.get(name))
                          for name in {*before, *after} if before.get(name) != after.get(name)},
                         {'customer_name': ('project', 'typed'), 'phase': ('typed', None)})
        self.assertEqual(after['roof_type'], 'read')

    def test_a_value_typed_back_stays_typed(self):
        self.post(self.bd)
        self.post(self.bd, city='Agra')
        self.post(self.bd)
        self.assertEqual(self.version().sources['city'], 'typed')

    def test_only_known_sources_are_written(self):
        self.post(self.bd, {**FULL, **FINANCING})
        self.assertLessEqual(set(self.version().sources.values()), set(Version.SOURCES))


# ---------------------------------------------------------------------------
# A6, A7, A8, Q6 and the mobile rule
# ---------------------------------------------------------------------------

class ValueTests(OcfCase):

    def refused(self, name, value):
        page = self.post(self.bd, **{name: value})
        self.assertEqual(page.status_code, 200, (name, value))
        self.assertEqual(list(self.errors(page)), [name], (name, value))
        self.assertContains(page, 'Not saved. 1 detail needs correcting.')
        self.assertFalse(OrderConfirmation.objects.exists())
        return page

    def test_numbers_are_refused_never_guessed(self):
        bad = ('3.2 kW', '2x5', '3-5', '1,000', '5,5', '1e3', '1_000', '५', '0', '0.00', '-3',
               'NaN', 'Infinity', '.', '3.2.1', '5 5', '100000000')
        for name in ('size_kw', 'sanctioned_load', 'module_rating_w', 'inverter_rating_kw'):
            for value in bad:
                with self.subTest(name, value=value):
                    page = self.refused(name, value)
                    row = {r['name']: r for _t, rows in page.context['groups'] for r in rows}
                    self.assertEqual(row[name]['text'], value)
        self.refused('size_kw', '5.555')
        self.refused('module_rating_w', '550.5')

    def test_good_numbers(self):
        for typed, saved in (('5', '5.00'), ('5.50', '5.50'), (' 5.5 ', '5.50'), ('.5', '0.50')):
            self.post(self.bd, size_kw=typed)
            self.assertEqual(self.version().size_kw, Decimal(saved))

    def test_the_messages_are_plain(self):
        self.assertContains(self.refused('size_kw', '3.2 kW'),
                            'Size (kW): &quot;3.2 kW&quot; is not a number. Type the number only.')
        self.assertContains(self.refused('size_kw', '0'), 'Size (kW) must be more than 0.')

    def test_mobile_is_tidied_and_nothing_else(self):
        for typed in ('9876543210', '+91 98765 43210', '+919876543210', '+91-98765-43210',
                      '09876543210', '0 98765-43210', '98765 43210'):
            with self.subTest(typed):
                self.assertEqual(oc.clean_values({'mobile': typed}).values['mobile'],
                                 '9876543210')
        for typed in ('5876543210', '987654321', '98765432101', '919876543210', '+1 9876543210',
                      '9876543210 / 11', '98765x3210', '+91 09876543210', '९८७६५४३२१०'):
            with self.subTest(typed):
                self.assertEqual(oc.clean_values({'mobile': typed}).errors,
                                 {'mobile': oc.MOBILE_MESSAGE})

    def test_pin_email_state_choices_and_dates(self):
        for name, value in (('pin_code', '11001'), ('pin_code', '110 001'),
                            ('pin_code', '011001'), ('email', 'meera@'),
                            ('customer_state', 'Dilli'), ('phase', 'two'),
                            ('kyc_pan', 'maybe'), ('order_date', '2026-02-30'),
                            ('order_date', '0026-12-01'), ('om_promised', 'x' * 201),
                            ('customer_name', 'a\x00b')):
            with self.subTest(name, value=value):
                self.refused(name, value)

    def test_order_date_is_judged_on_the_indian_day(self):
        """30 Dec 19:00 UTC is already 31 Dec in India."""
        moment = datetime(2026, 12, 30, 19, 0, tzinfo=UTC)
        with mock.patch('django.utils.timezone.now', return_value=moment):
            self.assertEqual(oc.clean_values({'order_date': '2026-12-31'}).errors, {})
            self.assertEqual(oc.clean_values({'order_date': '2027-01-01'}).errors,
                             {'order_date': oc.FUTURE_ORDER_DATE})
        self.assertEqual(oc.clean_values(
            {'order_date': timezone.localdate() + timedelta(days=1)}).errors,
            {'order_date': oc.FUTURE_ORDER_DATE})

    def test_a_twelve_digit_number_is_refused_and_never_repeated(self):
        numbers = ('234123412346', '2341 2341 2346', '2341-2341-2346', '2341 - 2341 - 2346',
                   '2341–2341–2346')
        boxes = [f.name for f in oc.FIELDS if f.kind in ('text', 'textarea')]
        self.assertEqual(len(boxes), 12)
        for name in boxes + ['size_kw', 'module_rating_w']:
            for number in numbers:
                with self.subTest(name, number=number):
                    typed = number if name in ('size_kw', 'module_rating_w') else f'No {number}.'
                    errors = oc.clean_values({**FULL, 'discom': 'other', name: typed}).errors
                    self.assertEqual(errors[name], oc.AADHAAR_MESSAGE)
        self.assertEqual(oc.AADHAAR_MESSAGE, 'Remove the 12-digit number. Aadhaar numbers are '
                                             'not stored here.')

    def test_other_long_numbers_are_fine_in_text(self):
        for text in ('Call 9876543210', 'Meter 1234567890123', 'Plot 1234, Sector 5678'):
            self.assertEqual(oc.clean_values({'address': text}).errors, {}, text)

    def test_one_wrong_value_saves_nothing_and_keeps_everything_typed(self):
        page = self.refused('size_kw', '2x5')
        form = page.context['form']
        for name, value in FULL.items():
            self.assertEqual(form.text(name), '2x5' if name == 'size_kw' else value, name)
        self.assertContains(page, 'data-unsaved="1"')
        self.assertContains(page, 'href="#f-size_kw"')


# ---------------------------------------------------------------------------
# Q5 — answers that no longer apply
# ---------------------------------------------------------------------------

class ClearedTests(OcfCase):

    def save(self, **changes):
        page = _client(self.bd).post(self.url(), {
            **FULL, 'page': oc.page_token(self.version()), **changes}, follow=True)
        return [str(message) for message in page.context['messages']]

    def test_switching_away_clears_and_says_what(self):
        self.save(**FINANCING, discom='other', discom_other='UPPCL',
                  site_readiness='under_development', ready_expected_date='2027-02-10')
        # The hidden boxes are still posted, as the page does.
        lines = self.save(**{**FINANCING, 'payment_mode': 'direct', 'discom_other': 'UPPCL',
                             'ready_expected_date': '2027-02-10'})
        self.assertEqual(lines, [
            'Draft saved. Cleared, as no longer needed: Name of the Discom, EMI status, '
            'Expected date, Salary slips, Bank statement, GST certificate, ITR.'])
        version = self.version()
        self.assertEqual((version.discom_other, version.emi_status,
                          version.ready_expected_date, version.kyc_itr), ('', '', None, None))
        for name in ('discom_other', 'emi_status', 'ready_expected_date', 'kyc_itr'):
            self.assertNotIn(name, version.sources)

    def test_a_saved_answer_that_is_not_posted_is_still_named(self):
        self.save(**FINANCING)
        self.assertEqual(self.save(), ['Draft saved. Cleared, as no longer needed: EMI status, '
                                       'Salary slips, Bank statement, GST certificate, ITR.'])

    def test_nothing_is_said_when_nothing_was_cleared(self):
        self.assertEqual(self.save(), ['Draft saved.'])
        self.assertEqual(self.save(emi_status='', kyc_itr=''), ['Draft saved.'])

    def test_a_wrong_value_in_a_hidden_box_does_not_block_the_save(self):
        self.assertEqual(self.save(discom_other='2341 2341 2346'),
                         ['Draft saved. Cleared, as no longer needed: Name of the Discom.'])

    def test_the_unit_goes_with_the_load(self):
        self.save(sanctioned_load='', sanctioned_load_unit='kVA')
        self.assertEqual(self.version().sanctioned_load_unit, '')
        self.assertNotContains(self.open(self.pm), 'Load unit')
        self.save(sanctioned_load='7', sanctioned_load_unit='')
        self.assertEqual(self.version().sanctioned_load_unit, 'kW')

    def test_financing_details_count_as_missing_only_with_financing(self):
        names = {'emi_status', 'kyc_salary_slips', 'kyc_bank_statement', 'kyc_gst_certificate',
                 'kyc_itr'}
        for mode, expected in (('direct', set()), ('financing', names)):
            values = oc.clean_values({**FULL, 'payment_mode': mode}).values
            self.assertEqual({f.name for f in oc.missing_details(values)}, expected)


# ---------------------------------------------------------------------------
# A9, Q8 — an out-of-date page
# ---------------------------------------------------------------------------

class OldPageTests(OcfCase):

    def test_a_first_save_from_a_second_window(self):
        self.post(self.bd)
        page = self.post(self.bd, token='new', city='Agra', size_kw='6', email='')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, '3 details differ from what is saved.')
        self.assertEqual([f.name for f in page.context['form'].differing],
                         ['city', 'email', 'size_kw'])
        for name in ('city', 'email', 'size_kw'):
            self.assertContains(page, f'href="#f-{name}"')
        self.assertContains(page, 'Saved now: 5.5')
        self.assertContains(page, 'Saved now: meera@example.com')
        self.assertContains(page, 'value="Agra"')
        self.assertContains(page, 'data-unsaved="1"')
        self.assertEqual((self.version().city, self.version().save_count), ('Delhi', 1))

    def test_pressing_save_again_keeps_what_was_typed(self):
        self.post(self.bd)
        token = oc.page_token(self.version())
        self.post(self.bd, city='Agra')
        page = self.post(self.bd, token=token, city='Pune')
        self.assertContains(page, '1 detail differs from what is saved.')
        self.assertContains(page, 'Saved now: Agra')
        self.assertEqual(self.version().city, 'Agra')
        self.assertEqual(
            self.post(self.bd, token=page.context['token'], city='Pune').status_code, 302)
        self.assertEqual(self.version().city, 'Pune')

    def test_said_before_any_wrong_value(self):
        self.post(self.bd)
        page = self.post(self.bd, token='new', size_kw='2x5')
        self.assertContains(page, 'data-old-page')
        self.assertNotContains(page, 'data-wrong-values')
        self.assertContains(page, 'value="2x5"')
        page = self.post(self.bd, token=page.context['token'], size_kw='2x5')
        self.assertContains(page, 'data-wrong-values')

    def test_a_saved_blank_says_blank(self):
        self.post(self.bd, roof_type='')
        self.assertContains(self.post(self.bd, token='new'), 'Saved now: blank')

    def test_the_same_values_from_an_old_page_are_still_refused(self):
        self.post(self.bd)
        self.assertContains(self.post(self.bd, token='new'),
                            'Nothing on your page differs from what is saved.')

    def test_a_post_without_the_page_token_saves_nothing(self):
        page = self.post(self.bd, token='')
        self.assertContains(page, 'data-old-page')
        self.assertFalse(OrderConfirmation.objects.exists())


# ---------------------------------------------------------------------------
# Q3, Q4 — the prefill
# ---------------------------------------------------------------------------

class PrefillTests(OcfCase):

    def test_what_a_new_form_starts_with(self):
        page = self.open(self.bd)
        self.assertEqual(page.context['form'].values, {
            'customer_name': 'Meera Shah', 'mobile': '9876543210',
            'email': 'meera@example.com', 'city': 'Delhi', 'customer_state': 'Delhi',
            'size_kw': Decimal('5.50')})
        self.assertNotContains(page, 'data-pms-note')
        self.assertNotContains(page, 'data-unsaved')

    def test_states(self):
        for stored, state in (
                ('Delhi', 'Delhi'), ('delhi', 'Delhi'), ('New Delhi', 'Delhi'),
                ('Uttar pradesh', 'Uttar Pradesh'), ('Uttar pradesh (UP)', 'Uttar Pradesh'),
                ('Rajasthan', 'Rajasthan'), ('Rajsthan', 'Rajasthan'), ('MP', 'Madhya Pradesh'),
                ('M.P.', 'Madhya Pradesh'), ('Madhya Pradesh', 'Madhya Pradesh'),
                ('Haryana', 'Haryana'), ('Orissa', 'Odisha'),
                ('Uttar Pradesh', None), ('Somewhere', None)):
            with self.subTest(stored):
                prefill = oc.prefill_from_project(Project(state=stored))
                self.assertEqual(prefill.values.get('customer_state'), state)
                self.assertEqual(prefill.notes.get('customer_state'),
                                 None if state else f'PMS has: {stored}')
        for name in oc.STATE_SPELLINGS.values():
            self.assertIn((name, name), Version.CUSTOMER_STATE_CHOICES)

    def test_a_stored_value_that_breaks_a_rule_is_shown_not_filled_in(self):
        site = _site(self, customer_phone='12345', dc_capacity_kw=Decimal('0'),
                     state='Uttar Pradesh')
        page = self.open(self.bd, site)
        for text in ('PMS has: 12345', 'PMS has: 0', 'PMS has: Uttar Pradesh'):
            self.assertContains(page, text)
        for name in ('mobile', 'size_kw', 'customer_state'):
            self.assertNotIn(name, page.context['form'].values)
        self.assertEqual(self.post(self.bd, {}, site=site).status_code, 302)
        # Still beside the box while it is empty, and gone once it is filled.
        self.assertContains(self.open(self.bd, site), 'PMS has: Uttar Pradesh')
        self.post(self.bd, site=site)
        self.assertNotContains(self.open(self.bd, site), 'PMS has')

    def test_a_stored_twelve_digit_number_is_not_shown(self):
        site = _site(self, site_address='Aadhaar 2341 2341 2346')
        page = self.open(self.bd, site)
        self.assertContains(page, oc.AADHAAR_NOTE)
        self.assertNotIn('address', page.context['form'].values)

    def test_the_draft_is_not_prefilled_again(self):
        self.post(self.bd, city='')
        self.assertNotIn('value="Delhi" autocomplete',
                         self.open(self.bd).content.decode())


# ---------------------------------------------------------------------------
# The tables
# ---------------------------------------------------------------------------

class TableTests(OcfCase):

    def test_database_rules(self):
        self.post(self.bd)
        record, version = OrderConfirmation.objects.get(), self.version()
        people = {'created_by': self.bd, 'updated_by': self.bd}
        for label, make in (
                ('one record per site', lambda: OrderConfirmation.objects.create(
                    project=self.site, created_by=self.bd)),
                ('one draft', lambda: Version.objects.create(
                    order_confirmation=record, number=2, **people)),
                ('one of each number', lambda: Version.objects.create(
                    order_confirmation=record, number=1, state='sent', **people)),
                ('a known state', lambda: Version.objects.filter(pk=version.pk).update(
                    state='lost')),
                ('size above 0', lambda: Version.objects.filter(pk=version.pk).update(
                    size_kw=0))):
            with self.subTest(label), self.assertRaises(IntegrityError), transaction.atomic():
                make()
        Version.objects.create(order_confirmation=record, number=2, state='superseded', **people)

    def test_a_site_with_a_form_cannot_be_deleted_from_the_database(self):
        self.post(self.bd)
        self.site.coordinators.clear()
        with self.assertRaises(ProtectedError):
            self.site.delete()


class ShapeTests(SimpleTestCase):

    def test_precision_matches_the_project_columns(self):
        for ours, theirs in (('size_kw', 'dc_capacity_kw'), ('project_cost', 'contract_value')):
            mine, project = Version._meta.get_field(ours), Project._meta.get_field(theirs)
            self.assertEqual((mine.max_digits, mine.decimal_places),
                             (project.max_digits, project.decimal_places))

    def test_every_column_is_on_the_form_or_accounted_for(self):
        own = {'id', 'order_confirmation', 'number', 'state', 'save_count', 'sources',
               'created_by', 'created_at', 'updated_by', 'updated_at'}
        later = {'project_cost', 'payment_term_1_pct', 'payment_term_2_pct',
                 'payment_term_3_pct',
                 # OCF-B2a: the money section and the last Confirm.
                 'm1_amount', 'm2_amount', 'm3_amount', 'money_save', 'confirmed_by',
                 'confirmed_at', 'confirmed_save', 'confirmed_price', 'confirmed_m1_amount',
                 'confirmed_m2_amount', 'confirmed_m3_amount', 'price_change_reason'}
        self.assertEqual({f.name for f in Version._meta.concrete_fields},
                         own | later | set(oc.FIELD))


# ---------------------------------------------------------------------------
# A7 of the answers — two real connections
# ---------------------------------------------------------------------------

@skipUnless(ON_POSTGRES, 'needs two connections and row locks')
@LIVE
class SimultaneousTests(Form, TransactionTestCase):

    def setUp(self):
        _people(self)
        self.site = _site(self)

    def at_once(self, *jobs):
        """Run the jobs together, each in its own thread and so on its own connection."""
        start, results = threading.Barrier(len(jobs)), [None] * len(jobs)

        def run(index, job):
            try:
                start.wait(10)
                results[index] = job()
            except Exception as exc:      # surfaced by the caller's assertions
                results[index] = repr(exc)
            finally:
                connection.close()        # this thread's own connection

        threads = [threading.Thread(target=run, args=item) for item in enumerate(jobs)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        print(f'\n[two connections] {self._testMethodName}: {results}')
        return results

    def saver(self, city):
        client = _client(self.bd)

        def save():
            response = client.post(self.url(), {**FULL, 'page': 'new', 'city': city})
            return response.status_code, b'data-old-page' in response.content
        return save

    def test_two_first_saves_make_one_record(self):
        for round_no in range(5):     # the overlap is a race, so it is run several times
            with self.subTest(round=round_no):
                results = self.at_once(self.saver('Agra'), self.saver('Pune'))
                self.assertCountEqual(results, [(302, False), (200, True)])
                self.assertEqual((OrderConfirmation.objects.count(), Version.objects.count()),
                                 (1, 1))
                winner = 'Agra' if results[0][0] == 302 else 'Pune'
                self.assertEqual((self.version().city, self.version().save_count), (winner, 1))
                self.assertEqual(ActivityLog.objects.filter(
                    action_code='order_confirmation_started').count(), 1)
                Version.objects.all().delete()
                OrderConfirmation.objects.all().delete()
                ActivityLog.objects.all().delete()

    def test_a_log_line_on_the_site_does_not_wait_for_a_save(self):
        """The reason for no_key=True: an insert that points at the project goes through
        while a save holds the site. With the plain lock it waits and times out."""
        saving, logged = threading.Event(), threading.Event()
        real = oc.prefill_from_project

        def pause(project):
            if threading.current_thread() is not threading.main_thread() \
                    and connection.in_atomic_block:
                saving.set()
                logged.wait(8)
            return real(project)

        def log():
            saving.wait(8)
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '2s'")
            ActivityLog.objects.create(project=self.site, actor=self.pm, action='meanwhile')
            logged.set()
            return 'logged'

        with mock.patch.object(oc, 'prefill_from_project', pause):
            results = self.at_once(self.saver('Agra'), log)
        self.assertEqual(results, [(302, False), 'logged'])
