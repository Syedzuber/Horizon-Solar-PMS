"""
BOS-B0: the New Delivery Challan form never loses a line.

WHAT IS PINNED HERE:
  * rows are read whatever their numbers, in page order, and an empty row is ignored;
  * a half-filled row, an over-long text, and a vendor or warehouse that can no longer
    be chosen each refuse the whole challan, name the problem, and write nothing;
  * every refusal shows the form again with everything typed, escaped, and the no-prices
    tick cleared;
  * "Line 3" in a message is the row marked 3 on the page that comes back;
  * the corrected form creates exactly one challan, and a refusal notifies nobody.

The page's script (numbering rows as they are added and removed) needs a browser; only
its presence is checked here.

Run with:
    python manage.py test projects.tests_dc_create_lines --settings=solarpms.test_settings
"""
import re
import uuid
from datetime import date, timedelta
from decimal import Decimal
from html.parser import HTMLParser
from unittest import mock

from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from .dc_edit import CHOOSE_VENDOR
from .delivery_storage import DeliveryStorageError
from .models import (
    ActivityLog, DCLineItem, DeliveryChallan, Notification, NotificationLog,
    PhaseRuleOverride, StockLocation, Vendor,
)
from .tests_dc_create_guard import BUCKET, PDF, _profile, _project
from .tests_phase_rules import PhaseRuleFixture
from .tests_dc_vendor_tbd import dc_vendor_id


def line(i, category='BOS', description=None, qty='5', unit='Nos'):
    """The four posted fields of the row numbered `i`."""
    return {f'line_item_category_{i}': category,
            f'line_item_description_{i}': f'Item {i}' if description is None else description,
            f'line_item_qty_{i}': qty, f'line_item_unit_{i}': unit}


def empty(i):
    return line(i, '', '', '')


class FormReader(HTMLParser):
    """What a browser would show in the page's fields: {name: value}, the ticked boxes,
    and the number cell of each line. Parsing the page, not searching its text, is what
    proves a typed quote or tag did not break out of its field."""

    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.fields, self.checked, self.numbers, self.tags = {}, [], [], []
        self._select = self._textarea = None
        self._number = False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append(tag)
        if tag == 'select':
            self._select = attrs.get('name')
            self.fields[self._select] = ''
        elif tag == 'option' and self._select and 'selected' in attrs:
            self.fields[self._select] = attrs.get('value')
        elif tag == 'textarea':
            self._textarea = attrs.get('name')
            self.fields[self._textarea] = ''
        elif tag == 'input' and attrs.get('type') == 'checkbox':
            if 'checked' in attrs:
                self.checked.append(attrs.get('name'))
        elif tag == 'input':
            self.fields[attrs.get('name')] = attrs.get('value', '')
        elif tag == 'td':
            self._number = 'line-number' in attrs.get('class', '')

    def handle_endtag(self, tag):
        if tag == 'select':
            self._select = None
        elif tag == 'textarea':
            self._textarea = None
        elif tag == 'td':
            self._number = False

    def handle_data(self, data):
        if self._textarea:
            self.fields[self._textarea] += data
        elif self._number and data.strip():
            self.numbers.append(int(data))

    def lines(self):
        """[(number shown, category, description, qty, unit)], top to bottom."""
        return [(number, *(self.fields[f'line_item_{name}_{i}']
                           for name in ('category', 'description', 'qty', 'unit')))
                for i, number in enumerate(self.numbers)]


@override_settings(SUPABASE_DELIVERY_BUCKET=BUCKET)
class CreateLinesBase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.scm = _profile('b0_scm', 'SCM')
        cls.site = _project('B0-SITE')
        cls.vendor = Vendor.objects.create(name='B0 Vendor')
        cls.warehouse = StockLocation.objects.create(code='B0-WH', name='B0 Store')

    def setUp(self):
        self.upload = mock.MagicMock(side_effect=AssertionError('nothing may be uploaded'))
        patcher = mock.patch('projects.views.upload_dc_document', self.upload)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = Client(SERVER_NAME='localhost')
        self.client.force_login(self.scm.user)
        self.url = reverse('create_delivery_challan', args=[self.site.project_id])
        self.header = {
            'client_uuid': str(uuid.uuid4()), 'vendor_id': str(self.vendor.pk),
            'po_number': 'PO-77', 'issued_from_warehouse': str(self.warehouse.pk),
            'dc_number': 'B0-1', 'dc_date': date.today().isoformat(),
            'expected_delivery_date': (date.today() + timedelta(days=3)).isoformat(),
            'notes': 'Call before\r\nunloading',
        }

    def post(self, *rows, **overrides):
        data = dict(self.header)
        for row in rows:
            data.update(row)
        data.update(overrides)
        return self.client.post(self.url, data)

    def texts(self, response):
        return [str(m) for m in get_messages(response.wsgi_request)]

    def saved(self):
        return list(DCLineItem.objects.order_by('pk')
                    .values_list('item_description', flat=True))

    def assert_refused(self, response, *expected):
        """Refused with exactly these messages, nothing written. Returns the page."""
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.texts(response), list(expected))
        self.assertFalse(DeliveryChallan.objects.exists())
        self.assertFalse(DCLineItem.objects.exists())
        return FormReader(response.content.decode())

    def assert_header_kept(self, page, **changed):
        for name, value in {**self.header, **changed}.items():
            with self.subTest(field=name):
                self.assertEqual(page.fields[name].replace('\r\n', '\n'),
                                 value.replace('\r\n', '\n'))


class ReadingRowsTests(CreateLinesBase):

    def test_a_gap_in_the_numbers_loses_no_line(self):
        response = self.post(line(0), line(1), line(3))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.saved(), ['Item 0', 'Item 1', 'Item 3'])

    def test_the_first_row_removed_saves_the_rest(self):
        self.assertEqual(self.post(line(1), line(2)).status_code, 302)
        self.assertEqual(self.saved(), ['Item 1', 'Item 2'])

    def test_rows_are_saved_in_number_order_not_text_order(self):
        self.assertEqual(self.post(line(10), line(9), line(2)).status_code, 302)
        self.assertEqual(self.saved(), ['Item 2', 'Item 9', 'Item 10'])

    def test_forty_lines_with_one_gap(self):
        rows = [i for i in range(41) if i != 17]
        self.assertEqual(self.post(*[line(i) for i in rows]).status_code, 302)
        self.assertEqual(self.saved(), [f'Item {i}' for i in rows])

    def test_an_empty_row_is_ignored(self):
        for unit in ('Nos', '', '  '):
            with self.subTest(unit=unit):
                DeliveryChallan.objects.all().delete()
                response = self.post(line(0), line(1, '', ' ', '', unit), line(2),
                                     client_uuid=str(uuid.uuid4()))
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.saved(), ['Item 0', 'Item 2'])

    def test_only_empty_rows_is_refused(self):
        self.assert_refused(self.post(empty(0), empty(1)),
                            'At least one line item is required.')

    def test_a_normal_save_stores_every_value(self):
        self.assertEqual(self.post(line(0, 'Inverter', '50 kW', '2.50', 'Set'),
                                   line(1, unit='')).status_code, 302)
        challan = DeliveryChallan.objects.get()
        self.assertEqual((challan.vendor, challan.issued_from_warehouse, challan.po_number,
                          challan.dc_number, str(challan.client_uuid), challan.status),
                         (self.vendor, self.warehouse, 'PO-77', 'B0-1',
                          self.header['client_uuid'], DeliveryChallan.EXPECTED))
        self.assertEqual(
            list(challan.line_items.order_by('pk').values_list(
                'boq_category', 'item_description', 'ordered_quantity', 'unit')),
            [('Inverter', '50 kW', Decimal('2.50'), 'Set'),
             ('BOS', 'Item 1', Decimal('5'), 'Nos')])


class RefusedRowsTests(CreateLinesBase):

    CASES = (
        ('no description', {'description': ''}, ['Line 2: description is required.']),
        ('no category', {'category': ''}, ['Line 2: choose a category.']),
        ('unknown category', {'category': 'Banana'}, ['Line 2: choose a category.']),
        ('no quantity', {'qty': ''}, ['Line 2: quantity is required.']),
        ('zero', {'qty': '0'}, ['Line 2: quantity: "0" must be at least 0.01.']),
        ('negative', {'qty': '-5'}, ['Line 2: quantity: "-5" must be at least 0.01.']),
        ('not a number', {'qty': 'ten'}, ['Line 2: quantity: "ten" is not a number.']),
        ('three decimals', {'qty': '1.234'},
         ['Line 2: quantity: "1.234" has more than 2 decimal places. '
          'Enter it to 2 places — it is not rounded for you.']),
        ('only a unit typed', {'category': '', 'description': '', 'qty': '', 'unit': 'Mtr'},
         ['Line 2: description is required.', 'Line 2: choose a category.',
          'Line 2: quantity is required.']),
        ('description 256', {'description': 'd' * 256},
         ['Line 2: description: at most 255 characters (256 typed).']),
        ('unit 21', {'unit': 'u' * 21}, ['Line 2: unit: at most 20 characters (21 typed).']),
    )

    def test_each_half_filled_or_bad_row_is_refused_by_number(self):
        for name, fields, expected in self.CASES:
            with self.subTest(case=name):
                bad = line(1, **fields)
                page = self.assert_refused(self.post(line(0), bad, line(2)), *expected)
                self.assert_header_kept(page)
                self.assertEqual(page.lines(), [
                    (1, 'BOS', 'Item 0', '5', 'Nos'),
                    # A category the list does not offer cannot be shown as chosen.
                    (2, '' if fields.get('category') == 'Banana' else bad['line_item_category_1'],
                     bad['line_item_description_1'], bad['line_item_qty_1'],
                     bad['line_item_unit_1']),
                    (3, 'BOS', 'Item 2', '5', 'Nos')])

    def test_every_bad_row_is_named_at_once(self):
        self.assert_refused(self.post(line(0, qty=''), line(1), line(2, category='')),
                            'Line 1: quantity is required.', 'Line 3: choose a category.')

    def test_the_longest_texts_that_fit_are_saved(self):
        response = self.post(line(0, description='d' * 255, unit='u' * 20),
                             dc_number='n' * 100, po_number='p' * 100)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.saved(), ['d' * 255])

    def test_long_dc_and_po_numbers_are_refused_and_kept(self):
        long = {'dc_number': 'n' * 101, 'po_number': 'p' * 101}
        page = self.assert_refused(self.post(line(0), **long),
                                   'DC Number: at most 100 characters (101 typed).',
                                   'PO Number: at most 100 characters (101 typed).')
        self.assert_header_kept(page, **long)


class RowNumberTests(CreateLinesBase):
    """The number in a message is the number beside that row on the returned page."""

    def assert_message_names_the_row(self, description, *rows):
        response = self.post(*rows)
        text, = self.texts(response)
        named = int(re.match(r'Line (\d+): quantity is required\.$', text).group(1))
        page = self.assert_refused(response, text)
        self.assertEqual([n for n, _c, d, _q, _u in page.lines() if d == description], [named])
        return page

    def test_with_an_empty_row_above(self):
        page = self.assert_message_names_the_row(
            'Half', line(0), empty(1), line(2, description='Half', qty=''))
        self.assertEqual(page.numbers, [1, 2, 3])

    def test_with_a_row_removed_above(self):
        page = self.assert_message_names_the_row(
            'Half', line(0), line(3, description='Half', qty=''), line(4))
        self.assertEqual(page.numbers, [1, 2, 3])

    def test_with_both(self):
        self.assert_message_names_the_row(
            'Half', empty(1), line(2), empty(5), line(11, description='Half', qty=''))

    def test_the_new_form_has_one_blank_numbered_row(self):
        page = FormReader(self.client.get(self.url, follow=True).content.decode())
        self.assertEqual(page.lines(), [(1, '', '', '', 'Nos')])
        for name in self.header.keys() - {'client_uuid'}:
            self.assertEqual(page.fields[name], '', name)

    def test_the_script_numbers_rows_and_continues_after_the_shown_ones(self):
        response = self.post(line(0), line(4), line(7, qty=''))
        self.assertContains(response, 'var rowCount = 3;')
        self.assertContains(response, 'renumber();', count=2)


class RefusedFormKeepsEverythingTests(CreateLinesBase):

    def file(self, name='dc.pdf', content=PDF):
        return SimpleUploadedFile(name, content, content_type='application/pdf')

    def assert_all_kept(self, response, files, **changed):
        self.assertEqual(response.status_code, 200)
        self.assertFalse(DeliveryChallan.objects.exists())
        page = FormReader(response.content.decode())
        self.assert_header_kept(page, **changed)
        self.assertEqual(page.lines(), [(1, 'BOS', 'Item 0', '5', 'Nos'),
                                        (2, 'Inverter', 'Fifty kW', '2.5', 'Set')])
        self.assertEqual(page.checked, [], 'the no-prices tick is never kept')
        note = 'The files you chose were not kept.'
        (self.assertContains if files else self.assertNotContains)(response, note)

    def test_every_refusal(self):
        rows = (line(0), line(2, 'Inverter', 'Fifty kW', '2.5', 'Set'))
        for name, changed in (
                ('no DC number', {'dc_number': ''}), ('no DC date', {'dc_date': ''}),
                ('DC date out of range', {'dc_date': '2019-01-01'}),
                ('expected date out of range', {'expected_delivery_date': '2019-01-01'}),
                ('PO number too long', {'po_number': 'p' * 101})):
            for files in (False, True):
                with self.subTest(refusal=name, files=files):
                    extra = ({'challan_documents': [self.file()], 'no_prices_confirmed': '1'}
                             if files else {})
                    self.assert_all_kept(self.post(*rows, **changed, **extra), files, **changed)
        with self.subTest(refusal='files without the tick'):
            self.assert_all_kept(self.post(*rows, challan_documents=[self.file()]), True)
        with self.subTest(refusal='a file that is not a PDF'):
            self.assert_all_kept(self.post(*rows, no_prices_confirmed='1',
                                           challan_documents=[self.file(content=b'no')]), True)
        with self.subTest(refusal='upload failed'):
            self.upload.side_effect = DeliveryStorageError('Upload to storage failed')
            self.assert_all_kept(self.post(*rows, no_prices_confirmed='1',
                                           challan_documents=[self.file()]), True)

    def test_a_choice_switched_off_meanwhile_is_refused_and_unselected(self):
        for field, row, label in (('vendor_id', self.vendor, 'Vendor'),
                                  ('issued_from_warehouse', self.warehouse, 'Warehouse')):
            with self.subTest(field=field):
                type(row).objects.filter(pk=row.pk).update(is_active=False)
                page = self.assert_refused(
                    self.post(line(0)),
                    f'{label}: the one chosen is not available any more. Choose another.')
                self.assert_header_kept(page, **{field: ''})
                self.assertEqual(page.lines(), [(1, 'BOS', 'Item 0', '5', 'Nos')])
                type(row).objects.filter(pk=row.pk).update(is_active=True)

    def test_an_id_that_is_not_a_number_is_refused_not_a_crash(self):
        for field, label in (('vendor_id', 'Vendor'), ('issued_from_warehouse', 'Warehouse')):
            for value in ('abc', '1.5', '999999'):
                with self.subTest(field=field, value=value):
                    page = self.assert_refused(
                        self.post(line(0), **{field: value}),
                        f'{label}: the one chosen is not available any more. Choose another.')
                    self.assert_header_kept(page, **{field: ''})

    def test_a_blank_vendor_is_refused(self):
        page = self.assert_refused(self.post(line(0), vendor_id=''), CHOOSE_VENDOR)
        self.assert_header_kept(page, vendor_id='')

    def test_a_blank_warehouse_still_saves(self):
        self.assertEqual(self.post(line(0), issued_from_warehouse='').status_code, 302)
        challan = DeliveryChallan.objects.get()
        self.assertEqual((challan.vendor, challan.issued_from_warehouse), (self.vendor, None))

    def test_typed_quotes_and_tags_come_back_as_text(self):
        nasty = '"><script>alert(1)</script>\' & </textarea>'
        plain = FormReader(self.client.get(self.url, follow=True).content.decode())
        changed = {'dc_number': nasty, 'po_number': nasty, 'notes': nasty}
        response = self.post(line(0, description=nasty, qty=nasty, unit='"><b>'), **changed)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, '<script>alert(1)')
        page = FormReader(response.content.decode())
        self.assert_header_kept(page, **changed)
        self.assertEqual(page.lines(), [(1, 'BOS', nasty, nasty, '"><b>')])
        self.assertEqual(page.tags.count('script'), plain.tags.count('script'))


class AfterARefusalTests(CreateLinesBase):

    def test_the_corrected_form_creates_exactly_one_challan(self):
        page = self.assert_refused(self.post(line(0), line(2, qty='')),
                                   'Line 2: quantity is required.')
        # Send back exactly what the page shows, as the browser would, with the fix.
        corrected = {name: value for name, value in page.fields.items()
                     if name in self.header or (name or '').startswith('line_item_')}
        corrected['line_item_qty_1'] = '7'
        first = self.client.post(self.url, corrected)
        second = self.client.post(self.url, corrected)
        challan = DeliveryChallan.objects.get()
        detail = reverse('delivery_challan_detail', args=[self.site.project_id, challan.pk])
        for response in (first, second):
            self.assertRedirects(response, detail, fetch_redirect_response=False)
        self.assertEqual(list(challan.line_items.order_by('pk').values_list(
            'item_description', 'ordered_quantity')),
            [('Item 0', Decimal('5')), ('Item 2', Decimal('7'))])

    def test_a_refusal_notifies_and_logs_nothing(self):
        with mock.patch('projects.views.notify_dc_created') as notify, \
                self.captureOnCommitCallbacks(execute=True) as callbacks:
            self.post(line(0), line(1, qty=''))
            notify.assert_not_called()
            self.post(line(0), client_uuid=str(uuid.uuid4()))
            notify.assert_called_once()    # the patch is on the name the view calls
        self.assertEqual(callbacks, [])
        self.assertFalse(Notification.objects.exists())
        self.assertFalse(NotificationLog.objects.exists())
        self.assertEqual(ActivityLog.objects.filter(action_code='dc_created').count(), 1)


class DesignNotReleasedTests(PhaseRuleFixture):
    """The warning never shows the form again: the challan is made, then it warns."""

    def test_a_gap_saves_every_line_and_still_warns(self):
        client = Client(SERVER_NAME='localhost')
        client.force_login(self.scm.user)
        data = {'dc_number': 'B0-R1', 'vendor_id': dc_vendor_id(),
                'dc_date': date.today().isoformat()}
        for i in (0, 1, 3):
            # Not BOS: since BOS-B2a a RESCO site's BOS lines are picked from the list.
            data.update(line(i, 'Solar Modules'))
        with self.captureOnCommitCallbacks(execute=True):
            response = client.post(
                reverse('create_delivery_challan', args=[self.site.project_id]), data)
        self.assertEqual(response.status_code, 302)
        challan = DeliveryChallan.objects.get(dc_number='B0-R1')
        self.assertEqual(list(challan.line_items.order_by('pk').values_list(
            'item_description', flat=True)), ['Item 0', 'Item 1', 'Item 3'])
        self.assertTrue(PhaseRuleOverride.objects.filter(
            delivery_challan=challan, rule_code='R1').exists())
        self.assertTrue(any('Delivery Challan B0-R1' in str(m) and 'started early' in str(m)
                            for m in get_messages(response.wsgi_request)))
