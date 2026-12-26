"""
VND-1 — "Other / TBD" as a delivery challan's vendor (rulings V1-V9, answers Q1-Q6, A2-A4).

    Database   the two checks
    Forms      the option on both forms and every project type; the name box; a refused
               form keeps the choice and the name
    Create     a vendor or Other / TBD is needed; length; a name that is in the vendor list
    Edit       an old blank challan stays editable; no way back to blank; a real vendor
               clears the flag; the vendor-list check only for a name typed in that save
    History    one sentence for vendor, flag and name; revisions from before VND-1
    Readers    every page and the GRN email, with HTML in the typed name; the register's
               filter; Finance work's search; no added query
    Commands   check_dc_edit_reverts, challan_register_check, dc_order_link_check

Also home of dc_vendor_id(), which other modules' create posts use: since VND-1 the
create form needs a vendor. This module must not import any of those modules.

Run with:
    python manage.py test projects.tests_dc_vendor_tbd --settings=solarpms.test_settings
"""
from datetime import date
from io import StringIO
from unittest import mock

from django.contrib.messages import get_messages
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape

from .dc_edit import CHOOSE_VENDOR, NOTHING_CHANGED, VENDOR_TBD
from .models import ActivityLog, DeliveryChallan, DeliveryChallanRevision, Project, Vendor
from .tests_dc_edit import DcEditBase, _vendor
from .tests_delivery_detail import PANEL_CATEGORY, DeliveryDetailFixture
from .tests_finance_work import URL as FINANCE_URL
from .tests_finance_work import FinanceWorkFixture
from .tests_goods_received import GoodsReceivedFixture
from .tests_grn_notify import GrnNotifyBase

#: Shown as typed, never as a tag, on every page and in the email.
HTML_NAME = '<b>Acme</b> & "Sons"'
IN_LIST = '{} is in the vendor list. Choose it from the list.'


def dc_vendor_id():
    """The pk, as the create form posts it, of a vendor for tests about something else."""
    return str(Vendor.objects.get_or_create(name='Test DC Vendor')[0].pk)


def make_tbd(challan, name=''):
    challan.vendor, challan.vendor_tbd, challan.vendor_tbd_name = None, True, name
    challan.save()
    return challan


class DatabaseCheckTests(DcEditBase):

    def refused(self, constraint, **values):
        with self.assertRaisesRegex(IntegrityError, constraint), transaction.atomic():
            DeliveryChallan.objects.filter(pk=self.dc.pk).update(**values)

    def test_tbd_beside_a_vendor_is_refused(self):
        self.refused('dc_vendor_tbd_has_no_vendor', vendor_tbd=True)

    def test_a_name_without_tbd_is_refused(self):
        self.refused('dc_vendor_tbd_name_needs_tbd', vendor=None, vendor_tbd_name='ABC')

    def test_what_is_allowed(self):
        for values in ({'vendor_tbd': False}, {'vendor_tbd': True},
                       {'vendor_tbd': True, 'vendor_tbd_name': 'ABC'}):
            with self.subTest(values=values):
                DeliveryChallan.objects.filter(pk=self.dc.pk).update(
                    **{'vendor': None, 'vendor_tbd_name': '', **values})


class VendorTextTests(DcEditBase):

    def test_the_four_answers_and_their_cost(self):
        fresh = DeliveryChallan.objects.select_related('vendor').get(pk=self.dc.pk)
        with self.assertNumQueries(0):
            self.assertEqual(fresh.vendor_text, 'Sunrise Traders')
            for tbd, name, text in ((True, '', 'TBD'), (True, 'ABC', 'TBD (ABC)'),
                                    (False, '', '')):
                self.assertEqual(DeliveryChallan(vendor_tbd=tbd, vendor_tbd_name=name)
                                 .vendor_text, text)


class CreateTests(DcEditBase):

    def setUp(self):
        super().setUp()
        self.create_url = reverse('create_delivery_challan', args=[self.site.project_id])

    def create(self, **overrides):
        data = {'dc_number': 'NEW-1', 'dc_date': date.today().isoformat(), 'po_number': 'PO-9',
                'notes': 'Gate 2', 'line_item_category_0': 'Inverter',
                'line_item_description_0': '5 kW inverter', 'line_item_qty_0': '1',
                'line_item_unit_0': 'Nos', **overrides}
        return self.client.post(self.create_url, data)

    def saved(self):
        challan = DeliveryChallan.objects.get(dc_number='NEW-1')
        return challan.vendor, challan.vendor_tbd, challan.vendor_tbd_name

    def assert_refused_and_kept(self, response, message):
        """200, that one message, nothing saved, and everything typed still on the form."""
        self.assertEqual(response.status_code, 200)
        self.assertEqual([str(m) for m in get_messages(response.wsgi_request)], [message])
        self.assertFalse(DeliveryChallan.objects.filter(dc_number='NEW-1').exists())
        for typed in ('value="NEW-1"', 'value="PO-9"', '>Gate 2<', 'value="5 kW inverter"'):
            self.assertContains(response, typed)

    def test_tbd_with_and_without_a_name(self):
        for typed, stored in (('', ''), ('ABC Traders', 'ABC Traders'),
                              ('  ABC \r\n  Traders ', 'ABC Traders')):
            with self.subTest(typed=typed):
                self.assertEqual(self.create(vendor_id=VENDOR_TBD, vendor_tbd_name=typed)
                                 .status_code, 302)
                self.assertEqual(self.saved(), (None, True, stored))
                DeliveryChallan.objects.filter(dc_number='NEW-1').delete()

    def test_a_blank_or_missing_vendor_is_refused(self):
        for posted in ({'vendor_id': ''}, {'vendor_id': '  '}, {},
                       {'vendor_id': '', 'vendor_tbd_name': 'ABC'}):
            with self.subTest(posted=posted):
                self.assert_refused_and_kept(self.create(**posted), CHOOSE_VENDOR)

    def test_a_real_vendor_drops_a_typed_name(self):
        self.create(vendor_id=str(self.vendor.pk), vendor_tbd_name='ABC')
        self.assertEqual(self.saved(), (self.vendor, False, ''))

    def test_a_long_name_is_refused_never_cut(self):
        long = 'n' * 201
        response = self.create(vendor_id=VENDOR_TBD, vendor_tbd_name=long)
        self.assert_refused_and_kept(response,
                                     'Vendor name: at most 200 characters (201 typed).')
        self.assertContains(response, f'value="{long}"')
        self.create(vendor_id=VENDOR_TBD, vendor_tbd_name=long[1:])
        self.assertEqual(self.saved()[2], long[1:])

    def test_a_name_in_the_vendor_list_is_refused(self):
        Vendor.objects.filter(pk=self.vendor2.pk).update(name='Northwind  Solar')
        for typed, listed in (('Sunrise Traders', 'Sunrise Traders'),
                              (' sunrise   TRADERS ', 'Sunrise Traders'),
                              ('northwind solar', 'Northwind Solar')):
            with self.subTest(typed=typed):
                response = self.create(vendor_id=VENDOR_TBD, vendor_tbd_name=typed)
                self.assert_refused_and_kept(response, IN_LIST.format(listed))
                self.assertContains(response, f'value="{typed.strip()}"')
                self.assertContains(response, '<option value="tbd" selected>Other / TBD</option>',
                                    html=True)

    def test_only_an_active_vendors_whole_name_is_refused(self):
        _vendor('Retired Co', active=False)
        for typed in ('Retired Co', 'Sunrise', 'SunriseTraders'):
            with self.subTest(typed=typed):
                self.create(vendor_id=VENDOR_TBD, vendor_tbd_name=typed)
                self.assertEqual(self.saved(), (None, True, typed))
                DeliveryChallan.objects.filter(dc_number='NEW-1').delete()

    def test_the_name_box_shows_only_beside_tbd(self):
        blank = self.client.get(self.create_url, follow=True)
        self.assertContains(blank, 'id="dcVendorTbdBox" hidden>')
        refused = self.create(vendor_id=VENDOR_TBD, vendor_tbd_name='ABC', dc_number='')
        self.assertContains(refused, 'id="dcVendorTbdBox">')
        self.assertContains(refused, 'value="ABC"')

    def test_the_option_is_right_under_select_vendor_on_every_project_type(self):
        for project_type in ('Residential', 'OPEX', 'CAPEX'):
            Project.objects.filter(pk=self.site.pk).update(project_type=project_type)
            for url in (self.create_url, self.url()):
                with self.subTest(project_type=project_type, url=url):
                    html = self.client.get(url, follow=True).content.decode()
                    self.assertRegex(html, r'— Select Vendor —</option>\s*'
                                           r'<option value="tbd">Other / TBD</option>')

    def test_the_activity_line_keeps_the_challan_number(self):
        def line(**posted):
            self.create(**posted)
            return ActivityLog.objects.filter(action_code='dc_created').latest('pk').action
        self.assertEqual(line(vendor_id=VENDOR_TBD, vendor_tbd_name='ABC'),
                         'SCM created Delivery Challan NEW-1 for TBD (ABC)')
        number, name = 'D' * 100, 'n' * 200
        action = line(dc_number=number, vendor_id=VENDOR_TBD, vendor_tbd_name=name)
        self.assertTrue(action.startswith(
            f'SCM created Delivery Challan {number} for TBD (nnnnn'), action)
        self.assertEqual((len(action), action[-1]), (255, '…'))
        self.assertEqual(DeliveryChallan.objects.get(dc_number=number).vendor_tbd_name, name)


class EditTests(DcEditBase):

    def edit(self, **overrides):
        self.dc.refresh_from_db()
        # What the form renders for the vendor, as DcEditBase.form() does for the rest.
        shown = ({'vendor_id': VENDOR_TBD, 'vendor_tbd_name': self.dc.vendor_tbd_name}
                 if self.dc.vendor_tbd else {})
        return self.post(self.form(**{**shown, **overrides}))

    def assert_saved(self, response, vendor, tbd, name):
        self.assertRedirects(response, self.detail_url(), fetch_redirect_response=False)
        self.dc.refresh_from_db()
        self.assertEqual((self.dc.vendor, self.dc.vendor_tbd, self.dc.vendor_tbd_name),
                         (vendor, tbd, name))

    def last_changes(self):
        page = self.client.get(self.detail_url())
        return page.context['dc_revisions'][0].changes

    def test_an_old_blank_challan_is_corrected_without_choosing(self):
        DeliveryChallan.objects.filter(pk=self.dc.pk).update(vendor=None)
        self.assertNotContains(self.client.get(self.url()),
                               'id="dcEditVendor" class="form-select" required')
        self.assert_saved(self.edit(po_number='PO-8'), None, False, '')
        self.assertEqual(self.last_changes(), ['PO reference: PO-7 → PO-8'])

    def test_no_way_back_to_blank(self):
        self.assert_refused(self.edit(vendor_id=''), escape(CHOOSE_VENDOR))
        self.assertContains(self.client.get(self.url()),
                            'id="dcEditVendor" class="form-select" required')
        make_tbd(self.dc, 'ABC')
        self.assert_refused(self.edit(vendor_id=''), escape(CHOOSE_VENDOR))
        self.dc.refresh_from_db()
        self.assertEqual(self.dc.vendor_text, 'TBD (ABC)')

    def test_vendor_to_tbd_and_back_in_the_history(self):
        self.assert_saved(self.edit(vendor_id=VENDOR_TBD, vendor_tbd_name='ABC Traders'),
                          None, True, 'ABC Traders')
        self.assertEqual(self.last_changes(),
                         ['Vendor: Sunrise Traders → TBD (ABC Traders)'])
        # The typed name is still posted beside the real vendor; the server clears it.
        self.assert_saved(self.edit(vendor_id=str(self.vendor2.pk)), self.vendor2, False, '')
        self.assertEqual(self.last_changes(),
                         ['Vendor: TBD (ABC Traders) → Northwind Solar'])

    def test_blank_to_tbd_and_a_name_alone_are_changes(self):
        DeliveryChallan.objects.filter(pk=self.dc.pk).update(vendor=None)
        self.assert_saved(self.edit(vendor_id=VENDOR_TBD), None, True, '')
        self.assertEqual(self.last_changes(), ['Vendor: — → TBD'])
        self.assert_saved(self.edit(vendor_tbd_name='ABC'), None, True, 'ABC')
        self.assertEqual(self.last_changes(), ['Vendor: TBD → TBD (ABC)'])

    def test_nothing_changed_is_still_refused(self):
        make_tbd(self.dc, 'ABC')
        self.assert_refused(self.edit(), NOTHING_CHANGED)

    def test_a_name_that_joined_the_list_later_does_not_block_other_corrections(self):
        make_tbd(self.dc, 'ABC')
        _vendor('ABC')
        self.assert_saved(self.edit(po_number='PO-8'), None, True, 'ABC')

    def test_a_name_typed_in_this_save_is_checked(self):
        listed = _vendor('ABC')
        # Other / TBD picked now, on a challan with a vendor.
        self.assert_refused(self.edit(vendor_id=VENDOR_TBD, vendor_tbd_name='abc'),
                            IN_LIST.format('ABC'))
        # The name changed now, on a challan already TBD.
        make_tbd(self.dc, 'Someone else')
        self.assert_refused(self.edit(vendor_tbd_name=' ABC '), IN_LIST.format('ABC'))
        listed.is_active = False
        listed.save()
        self.assert_saved(self.edit(vendor_tbd_name=' ABC '), None, True, 'ABC')

    def test_a_refused_save_keeps_the_choice_the_name_and_the_rest(self):
        self.edit(vendor_id=VENDOR_TBD, vendor_tbd_name='n' * 201, po_number='PO-8')
        page = self.client.get(self.url())
        self.assertContains(page, 'Vendor name: at most 200 characters (201 typed).')
        self.assertContains(page, '<option value="tbd" selected>Other / TBD</option>', html=True)
        self.assertContains(page, 'id="dcVendorTbdBox">')
        self.assertContains(page, f'value="{"n" * 201}"')
        self.assertContains(page, 'value="PO-8"')
        self.assertFalse(DeliveryChallanRevision.objects.exists())

    def test_the_form_opens_on_what_is_saved(self):
        page = self.client.get(self.url())
        self.assertContains(page, 'id="dcVendorTbdBox" hidden>')
        make_tbd(self.dc, 'ABC')
        page = self.client.get(self.url())
        self.assertContains(page, '<option value="tbd" selected>Other / TBD</option>', html=True)
        self.assertContains(page, 'value="ABC"')

    def test_an_inactive_vendor_is_still_offered_after_a_refused_tbd(self):
        Vendor.objects.filter(pk=self.vendor.pk).update(is_active=False)
        self.edit(vendor_id=VENDOR_TBD, vendor_tbd_name='n' * 201)
        self.assertContains(self.client.get(self.url()), 'Sunrise Traders (inactive)')

    def test_a_vendor_edit_tells_nobody(self):
        with mock.patch('projects.delivery_notify.notify') as notify:
            self.assert_saved(self.edit(vendor_id=VENDOR_TBD, vendor_tbd_name='ABC'),
                              None, True, 'ABC')
            notify.assert_not_called()
            self.edit(expected_delivery_date=date.today().isoformat())
            notify.assert_called_once()

    # -- the reverts check, and revisions from before VND-1 ------------------

    def reverts(self):
        out = StringIO()
        call_command('check_dc_edit_reverts', stdout=out)
        return out.getvalue()

    def test_the_reverts_check_sees_both_fields(self):
        self.edit(vendor_id=VENDOR_TBD, vendor_tbd_name='ABC')
        self.assertIn('0 difference row(s)', self.reverts())
        DeliveryChallan.objects.filter(pk=self.dc.pk).update(vendor_tbd=False,
                                                             vendor_tbd_name='')
        report = self.reverts()
        self.assertIn('2 difference row(s)', report)
        self.assertIn('vendor_tbd_name', report)

    def test_a_revision_from_before_reads_and_checks_as_it_did(self):
        self.edit(vendor_id=str(self.vendor2.pk))
        revision = DeliveryChallanRevision.objects.get()
        for snapshot in (revision.before, revision.after):
            del snapshot['header']['vendor_tbd'], snapshot['header']['vendor_tbd_name']
        # RACE: none — a test rewriting the one row it made. update(), because save()
        # refuses to rewrite a revision.
        DeliveryChallanRevision.objects.filter(pk=revision.pk).update(
            before=revision.before, after=revision.after)
        self.assertEqual(self.last_changes(), ['Vendor: Sunrise Traders → Northwind Solar'])
        self.assertIn('0 difference row(s)', self.reverts())


class ReaderTests(DcEditBase):
    """The challan page, its history and the project page, HTML in the name."""

    def assert_shown_as_text(self, response, text=f'TBD ({HTML_NAME})'):
        self.assertContains(response, escape(text))
        self.assertNotContains(response, '<b>Acme</b>')

    def test_challan_page_and_history(self):
        self.post(self.form(vendor_id=VENDOR_TBD, vendor_tbd_name=HTML_NAME))
        page = self.client.get(self.detail_url())
        self.assert_shown_as_text(page)
        self.assertContains(page, escape(f'Vendor: Sunrise Traders → TBD ({HTML_NAME})'))
        self.assertContains(self.client.get(self.url()), f'value="{escape(HTML_NAME)}"')

    def test_project_page(self):
        make_tbd(self.dc, HTML_NAME)
        self.assert_shown_as_text(
            self.client.get(reverse('project_overview', args=[self.site.project_id])))

    def test_a_blank_challan_reads_as_before(self):
        DeliveryChallan.objects.filter(pk=self.dc.pk).update(vendor=None)
        for url in (self.detail_url(), reverse('project_overview', args=[self.site.project_id])):
            self.assertNotContains(self.client.get(url), 'TBD (')
        self.assertContains(self.client.get(self.detail_url()),
                            '<span class="text-muted">—</span>')

    def queries(self, url):
        self.client.get(url)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(url, follow=True).status_code, 200)
        return len(ctx)

    def test_no_page_costs_more_for_a_tbd_challan(self):
        urls = (self.detail_url(), self.url(),
                reverse('project_overview', args=[self.site.project_id]))
        with_vendor = [self.queries(url) for url in urls]
        make_tbd(self.dc, 'ABC')
        for url, before in zip(urls, with_vendor):
            with self.subTest(url=url):
                self.assertLessEqual(self.queries(url), before)

    def test_commands(self):
        # The picker samples a site type's newest challans, so the two to read come last.
        for number, tbd in (('TBD-1', True), ('BLANK-1', False)):
            DeliveryChallan.objects.create(
                project=self.site, dc_number=number, dc_date=date.today(), vendor_tbd=tbd,
                vendor_tbd_name='ABC' if tbd else '')
        out = StringIO()
        call_command('challan_register_check', stdout=out)
        self.assertIn('DCs with a real vendor: 1   Other / TBD: 1   blank: 1', out.getvalue())
        out = StringIO()
        call_command('dc_order_link_check', stdout=out)
        self.assertIn('vendor TBD (ABC): 0 candidate(s)', out.getvalue())
        self.assertIn('vendor (none): 0 candidate(s)', out.getvalue())


class TaskPageTests(DeliveryDetailFixture):

    def test_the_delivery_panel(self):
        challan = self._challan('T-1', date(2026, 9, 1),
                                [(PANEL_CATEGORY, 'Module', 'Nos', '10', None, 0)])
        self.assertNotContains(self._page(), 'TBD')
        make_tbd(challan, HTML_NAME)
        page = self._page()
        self.assertContains(page, escape(f'TBD ({HTML_NAME})'))
        self.assertNotContains(page, '<b>Acme</b>')


class RegisterTests(GoodsReceivedFixture):

    def setUp(self):
        super().setUp()
        self.delhi = self.site(code='VT-1')
        self.known = self.dc(self.delhi, 'VT/KNOWN')
        self.blank = self.dc(self.delhi, 'VT/BLANK', vendor=None)

    def tbd(self, number, name=''):
        return make_tbd(self.dc(self.delhi, number, vendor=None), name)

    def test_the_option_always_shows_and_finds_only_tbd(self):
        html = self.get(self.scm).content.decode()
        self.assertRegex(html, r'All vendors</option>\s*<option value="tbd">Other / TBD</option>')
        self.assertIn('No vendor', html)
        empty = self.ctx(self.scm, '?vendor=tbd')
        self.assertEqual((self.challans(empty), empty['filtering'], empty['shown']), ({}, True, 0))
        first, second = self.tbd('VT/1'), self.tbd('VT/2', HTML_NAME)
        response = self.get(self.scm, '?vendor=tbd')
        self.assertEqual(set(self.challans(response.context)), {first.pk, second.pk})
        self.assertContains(response, '<option value="tbd" selected>Other / TBD</option>', html=True)
        self.assertContains(response, escape(f'TBD ({HTML_NAME})'))
        self.assertNotContains(response, '<b>Acme</b>')
        self.assertIn('vendor=tbd', response.context['missing_url'])
        # A real vendor's filter and the search box are as they were (Q6).
        self.assertEqual(set(self.challans(self.ctx(query=f'?vendor={self.vendor.pk}'))),
                         {self.known.pk})
        self.assertEqual(self.challans(self.ctx(query='?q=acme')), {})

    def count(self, query=''):
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get('/deliveries/received/' + query)
        self.assertEqual(response.status_code, 200)
        return len(ctx)

    def test_one_and_five_tbd_challans_cost_what_none_did(self):
        self.client.force_login(self.scm.user)
        self.count()
        none = self.count()
        self.tbd('VT/0', 'Name 0')
        one, one_filtered = self.count(), self.count('?vendor=tbd')
        for i in range(1, 5):
            self.tbd(f'VT/{i}', f'Name {i}')
        five, five_filtered = self.count(), self.count('?vendor=tbd')
        print(f'\nVND-1 register queries: no TBD={none}, one={one}, five={five}; '
              f'filtered one={one_filtered}, five={five_filtered}')
        self.assertEqual((one, five), (none, none))
        self.assertEqual(one_filtered, five_filtered)


class FinanceWorkTests(FinanceWorkFixture):

    def setUp(self):
        super().setUp()
        self.known = self.receipt(self.site(), days_ago=0)
        self.unknown = self.receipt(self.site(), days_ago=1)
        make_tbd(self.unknown.challan, HTML_NAME)

    def test_row_and_search(self):
        page = self.get(self.finance)
        self.assertContains(page, escape(f'TBD ({HTML_NAME})'))
        self.assertNotContains(page, '<b>Acme</b>')
        for query, found in (('acme', self.unknown), ('tbd', self.unknown),
                             ('surya', self.known)):
            with self.subTest(query=query):
                rows = self.ctx(url=f'{FINANCE_URL}?q={query}')['receipts']
                self.assertEqual([row.receipt.pk for row in rows], [found.pk])


class EmailTests(GrnNotifyBase):

    def sent(self, name):
        make_tbd(self.dc, name)
        self.email_on()
        self.confirm_docs({self.panels: ('10', '0', [])})
        return self.one_email()

    def test_html_in_the_typed_name_is_text(self):
        email = self.sent(HTML_NAME)
        self.assertIn(f'Vendor: TBD ({HTML_NAME})', email['message'])
        html = email['html_message']
        self.assertIn(f'TBD ({escape(HTML_NAME)})', html)
        self.assertNotIn('<b>Acme</b>', html)

    def test_no_name(self):
        self.assertRegex(self.sent('')['message'], r'Vendor: TBD\n')
