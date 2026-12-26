"""
BOS-B2a: on a RESCO or CAPEX site the New Delivery Challan form names each BOS item.

WHAT IS PINNED HERE:
  * a BOS line needs an item from the list, or a name typed under "Not in the list" that
    really names something; "1 LOT" is refused however it is spelt;
  * the item's name, unit and code are the server's, never the POST's;
  * retired, work, module and unknown items, and one item twice, refuse the whole challan;
  * still to send = BOQ - received good - on the way, from every challan of the site;
  * the two layouts: with a released BOQ that asks for BOS, and without one;
  * a refusal keeps every tick, quantity and typed text, and "Line 3" in its message is
    row 3 of the summary on the page that comes back;
  * one INSERT for the lines, and Residential untouched.

The page's script (search, ticking, the summary as it is typed) needs a browser.

Run with:
    python manage.py test projects.tests_dc_bos_items --settings=solarpms.test_settings
"""
import re
import uuid
from datetime import date
from decimal import Decimal

from django.contrib.messages import get_messages
from django.db import connection
from django.db.models.base import Model
from django.db.models.signals import post_save, pre_save
from django.test import Client, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .accb import accb_config_key, accb_summary
from .bos_items import (
    WORK, BosList, accb_name, accb_ref, item_totals, material_of, still_to_send,
)
from .dc_create_lines import NAME_EACH_ITEM, _names_no_item
from .models import (
    BOQ, ACCBConfig, BOQItem, BOQItemMaster, DCLineItem, DeliveryChallan, DesignAssignment,
    GoodsReceiptLine, Project,
)
from .tests_bos_delivery import BosBase
from .tests_dc_create_guard import _profile
from .units import UNIT_CODES
from .tests_dc_vendor_tbd import dc_vendor_id

#: The three configurations accb_summary() can't tell apart, as found in real BOQs.
SAME_SUMMARY = (
    {'type': 'Type-1', 'in': [{'breaker': 'MCB', 'rating': 25}] * 2,
     'out': [{'breaker': 'MCB', 'rating': 63, 'spd': True}]},
    {'type': 'Type-1', 'in': [{'breaker': 'MCCB', 'rating': 125},
                              {'breaker': 'MCCB', 'rating': 100}],
     'out': [{'breaker': 'MCCB', 'rating': 200, 'spd': True}]},
    {'type': 'Type-1', 'in': [{'breaker': 'MCB', 'rating': 63},
                              {'breaker': 'MCCB', 'rating': 125}],
     'out': [{'breaker': 'MCCB', 'rating': 200, 'spd': True}]},
)


class PureRuleTests(SimpleTestCase):

    def test_what_is_bos(self):
        for code, category, expected in (
                ('OPX-203', 'BOS', WORK), ('OPX-204', 'BOS', WORK), ('OPX-205', 'BOS', WORK),
                ('OPX-187', 'Civil', WORK), ('OPX-001', 'Module', 'Solar Modules'),
                ('ITM-001', 'Solar Modules', 'Solar Modules'), ('OPX-030', 'MMS', 'Structure'),
                ('ITM-003', 'Structure', 'Structure'), ('OPX-010', 'Inverter', 'Inverter'),
                ('OPX-059', 'DC Cable', 'BOS'), ('OPX-201', 'BOS', 'BOS'),
                ('OPX-999', 'A category added later', 'BOS'), ('OPX-998', '', 'BOS')):
            with self.subTest(code=code, category=category):
                self.assertEqual(material_of(code, category), expected)

    def test_the_figures(self):
        d = Decimal
        lines = [
            (1, None, d(500), d(500), 20),   # 480 good
            (1, None, d(300), None, 0),      # 300 on the way
            (1, None, d(100), d(40), 0),     # 40 good; the missing 60 is not on the way
            (1, None, d(10), d(0), 0),       # recorded as nothing: neither
            (None, None, d(1), d(1), 0),     # an old lot counts for nothing
            (2, 'k1', d(1), d(1), 0), (2, 'k2', d(1), None, 0),
        ]
        totals = item_totals(lines)
        self.assertEqual(totals, {(1, ''): (d(520), d(300)), (2, 'k1'): (d(1), d(0)),
                                  (2, 'k2'): (d(0), d(1))})
        self.assertEqual(still_to_send(d(1200), *totals[(1, '')]), d(380))
        self.assertEqual(still_to_send(d(600), *totals[(1, '')]), d(0))   # never below 0

    def test_a_name_that_names_nothing(self):
        for name in ('BOS', 'bos', 'B.O.S.', 'B-O-S', 'Lot', '1 LOT', '1LOT', 'BOS kit',
                     'BOS - 1 Lot', 'Lot of BOS', 'BOS items as per BOQ', 'Balance of system',
                     'L.S.', 'Complete BOS set', '1', '-'):
            with self.subTest(name=name):
                self.assertTrue(_names_no_item(name))
        for name in ('PU Foam', 'Zinc spray', 'Cable lot 2', 'Earthing kit', 'M8 bolt',
                     'केबल'):
            with self.subTest(name=name):
                self.assertFalse(_names_no_item(name))

    def test_accb_names_never_meet(self):
        keys = [accb_config_key(config) for config in SAME_SUMMARY]
        self.assertEqual(len({accb_summary(config) for config in SAME_SUMMARY}), 1)
        self.assertEqual([accb_name(key) for key in keys], [
            'ACCB Type-1 · In 2 x 25A MCB · Out 63A MCB + SPD',
            'ACCB Type-1 · In 125A MCCB, 100A MCCB · Out 200A MCCB + SPD',
            'ACCB Type-1 · In 125A MCCB, 63A MCB · Out 200A MCCB + SPD'])

    def test_accb_names_too_long_to_fit_still_differ(self):
        ratings = (630, 400, 320, 250, 225, 200, 150, 125, 100)
        base = {'type': 'Type-2', 'in': [{'breaker': 'MCCB', 'rating': r} for r in ratings],
                'out': [{'breaker': 'MCCB', 'rating': r, 'spd': spd}
                        for r in ratings for spd in (True, False)]}
        # They differ in the last feeder only, past where the text is cut.
        other = {**base, 'out': base['out'][:-1] + [{'breaker': 'MCB', 'rating': 25,
                                                     'spd': False}]}
        names = [accb_name(accb_config_key(config)) for config in (base, other)]
        self.assertEqual([len(name) for name in names], [255, 255])
        self.assertNotEqual(*names)

    def test_an_accb_key_in_an_older_format_still_names_itself(self):
        old = accb_name('Type-1|SPD|IN:MCB-63|OUT:MCB-63')
        self.assertIn('Type-1|SPD|IN:MCB-63|OUT:MCB-63', old)
        self.assertNotEqual(old, accb_name('Type-1|NOSPD|IN:MCB-63|OUT:MCB-63'))


class Base(TestCase):
    """A RESCO site, a small catalogue, and one-line helpers for posting the form."""

    project_type = 'OPEX'

    @classmethod
    def setUpTestData(cls):
        cls.scm = _profile('b2a_scm', 'SCM')
        cls.site = Project.objects.create(
            project_id='B2A-1', customer_name='B2a site', project_type=cls.project_type,
            status='Active', created_by=cls.scm.user)

        def item(code, category, description, unit='Nos', order=0, **extra):
            return BOQItemMaster.objects.create(
                code=code, category=category, description=description, unit=unit,
                sort_order=order, project_type='OPEX', **extra)
        cls.module = item('OPX-001', 'Module', 'Module 550Wp', order=1)
        cls.inverter = item('OPX-020', 'Inverter', 'Inverter 50 kW', order=2)
        cls.cable = item('OPX-059', 'DC Cable', '1C x 4 Sq.mm DC cable', 'Meter', order=3)
        cls.ring = item('OPX-101', 'Ring Type Lug', '4 Sqmm*CU', order=4)
        cls.pin = item('OPX-105', 'Pin Type Lug', '4 sqmm * cu', order=5)
        cls.saddle = item('OPX-147', 'Conduit', 'SS Saddle 32MM', 'Pkt', 6, is_active=False)
        cls.work = item('OPX-203', 'BOS', 'INC work', 'KWp', 7)
        cls.accb = item('OPX-273', 'ACCB', 'ACCB (configured)', order=8)

    def setUp(self):
        self.client = Client(SERVER_NAME='localhost')
        self.client.force_login(self.scm.user)
        self.url = reverse('create_delivery_challan', args=[self.site.project_id])

    # -- building the site --------------------------------------------------
    def release(self, *lines, status='released'):
        """The site's BOQ: `lines` are (item, quantity[, description[, unit]])."""
        self.assignment = DesignAssignment.objects.create(project=self.site, status=status)
        self.boq = BOQ.objects.create(project=self.site)
        return [self.boq_line(*line) for line in lines]

    def boq_line(self, item, quantity, description=None, unit=None):
        return BOQItem.objects.create(
            boq=self.boq, serial_no=item.sort_order, category=item.category,
            description=description or item.description, item_master=item,
            uom=unit or item.unit, boq_quantity=quantity)

    def sent(self, number, item, ordered, received=None, damaged=0, key=None, **extra):
        challan, _ = DeliveryChallan.objects.get_or_create(
            project=self.site, dc_number=number, defaults={'dc_date': date(2026, 12, 1)})
        return DCLineItem.objects.create(
            challan=challan, boq_category='BOS', item_master=item,
            item_code=item.code if item else '', accb_config_key=key,
            item_description=item.description if item else 'BOS', unit='Nos',
            ordered_quantity=ordered, received_quantity=received, damaged_quantity=damaged,
            **extra)

    # -- posting ------------------------------------------------------------
    def post(self, *rows, materials=('BOS',), **header):
        data = {'client_uuid': str(uuid.uuid4()), 'dc_number': 'B2A', 'materials_shown': '1',
                'vendor_id': dc_vendor_id(),
                'dc_date': date.today().isoformat(), 'materials': list(materials), **header}
        for row in rows:
            data.update(row)
        return self.client.post(self.url, data)

    def texts(self, response):
        return [str(m) for m in get_messages(response.wsgi_request)]

    def assert_refused(self, response, *expected):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.texts(response), list(expected))
        self.assertFalse(DeliveryChallan.objects.filter(dc_number='B2A').exists())
        return response.content.decode()

    def assert_saved(self, response, *names):
        self.assertEqual(response.status_code, 302, self.texts(response))
        lines = list(DeliveryChallan.objects.get(dc_number='B2A').line_items.order_by('pk'))
        self.assertEqual([line.item_description for line in lines], list(names))
        return lines

    def page(self):
        response = self.client.get(self.url + f'?key={uuid.uuid4()}')
        self.assertEqual(response.status_code, 200)
        return response.context['bos_form'], response.content.decode()


def item_row(item, qty='5', n=0, **extra):
    """A ticked row as the page posts it."""
    n = 300000 + n
    return {f'line_item_item_{n}': str(getattr(item, 'pk', item)), f'line_item_qty_{n}': qty,
            **{f'line_item_{name}_{n}': value for name, value in extra.items()}}


def typed_row(name, unit='Nos', qty='1', n=0):
    n = 400000 + n
    return {f'line_item_typed_{n}': name, f'line_item_unit_{n}': unit,
            f'line_item_qty_{n}': qty}


def plain_row(category, description, qty='5', unit='Nos', n=0):
    n += {'Structure': 100000, 'Inverter': 200000}.get(category, 0)
    return {f'line_item_category_{n}': category, f'line_item_description_{n}': description,
            f'line_item_qty_{n}': qty, f'line_item_unit_{n}': unit}


def rows_of(groups):
    return {group['title']: [row['code'] for row in group['rows']] for group in groups}


class ServerRuleTests(Base):

    def test_a_picked_item_is_saved_with_the_servers_own_words(self):
        line, = self.assert_saved(self.post(item_row(
            self.cable, '12.5', description='BOS', unit='LOT', category='Inverter',
            code='X-1')), '1C x 4 Sq.mm DC cable')
        self.assertEqual((line.boq_category, line.unit, line.item_code, line.item_master_id,
                          line.accb_config_key, line.ordered_quantity),
                         ('BOS', 'Meter', 'OPX-059', self.cable.pk, None, Decimal('12.5')))

    def test_the_boqs_words_come_before_the_catalogues(self):
        self.release((self.cable, 100, 'Cable as Design wrote it', 'Mtr'))
        line, = self.assert_saved(self.post(item_row(self.cable)), 'Cable as Design wrote it')
        self.assertEqual(line.unit, 'Mtr')

    def test_a_boq_text_too_long_for_a_line_gives_way_to_the_catalogues(self):
        self.release((self.cable, 100, 'x' * 256))
        self.assert_saved(self.post(item_row(self.cable)), self.cable.description)

    def test_a_bos_line_without_an_item_is_refused(self):
        page = self.assert_refused(
            self.post(plain_row('BOS', 'DC cable')),
            'Line 1: choose the BOS item from the list, or type it under "Not in the list".')
        self.assertIn('value="DC cable"', page)

    def test_one_lot_is_refused_however_it_is_spelt(self):
        for name, unit in (('BOS', 'Nos'), ('1 LOT', 'Nos'), ('BOS kit', 'Set'),
                           ('b.o.s.', 'Nos'), ('BOS - 1 lot', 'Pkt'), ('PU foam', 'Lot'),
                           ('PU foam', 'LOT'), ('PU foam', 'LS'), ('PU foam', 'l.s.')):
            for row in (typed_row(name, unit), plain_row('BOS', name, unit=unit)):
                with self.subTest(name=name, unit=unit, row=list(row)[0]):
                    self.assert_refused(self.post(row), f'Line 1: {NAME_EACH_ITEM}')

    def test_a_typed_item_is_saved_without_an_item(self):
        line, = self.assert_saved(self.post(typed_row('PU Foam 750 ml', 'Mtr', '2')),
                                  'PU Foam 750 ml')
        self.assertEqual((line.boq_category, line.item_master_id, line.item_code, line.unit),
                         ('BOS', None, '', 'Meter'))   # the old spelling of a listed unit

    def test_a_typed_name_that_is_in_the_list_is_refused(self):
        for name, codes in (('1c X 4 sq.MM dc  CABLE', 'OPX-059'), ('opx-059', 'OPX-059'),
                            ('4SQMM*cu', 'OPX-101, OPX-105')):
            with self.subTest(name=name):
                self.assert_refused(
                    self.post(typed_row(name)),
                    f'Line 1: This item is in the list: {codes}. Tick it there.')
        # A retired item can't be ticked, so its name may be typed.
        self.assert_saved(self.post(typed_row(self.saddle.description)), 'SS Saddle 32MM')

    def test_a_typed_item_needs_its_name_unit_and_quantity(self):
        self.assert_refused(self.post(typed_row('', 'Nos', '1')),
                            'Line 1: type the name of the item.')
        for unit in ('', 'bottle'):
            self.assert_refused(self.post(typed_row('PU Foam', unit)),
                                'Line 1: choose a unit from the list.')
        self.assert_refused(self.post(typed_row('PU Foam', 'Nos', '')),
                            'Line 1: quantity is required.')
        self.assert_refused(self.post(typed_row('x' * 256)),
                            'Line 1: name: at most 255 characters (256 typed).')

    def test_items_that_may_not_be_sent(self):
        for item, message in (
                (self.saddle, 'Line 1 (OPX-147): this item is no longer in the list. Untick '
                              'it and choose another.'),
                (self.work, 'Line 1 (OPX-203): this is not a BOS item. Untick it.'),
                (self.module, 'Line 1 (OPX-001): this is not a BOS item. Untick it.'),
                (self.inverter, 'Line 1 (OPX-020): this is not a BOS item. Untick it.'),
                (999999, 'Line 1: this item is not in the list. Untick it.'),
                ('abc', 'Line 1: this item is not in the list. Untick it.'),
                ('', 'Line 1: this item is not in the list. Untick it.')):
            with self.subTest(item=str(item)):
                self.assert_refused(self.post(item_row(item)), message)

    def test_a_retired_item_may_be_sent_only_where_the_released_boq_asks_for_it(self):
        self.release((self.saddle, 5))
        self.assert_saved(self.post(item_row(self.saddle)), 'SS Saddle 32MM')
        self.assertEqual(rows_of(self.page()[0]['groups'])['On the BOQ, nothing left to send'],
                         ['OPX-147'])

    def test_a_retired_item_on_a_boq_being_revised_is_refused(self):
        self.release((self.saddle, 5), status='in_design')
        self.assertIn('no longer in the list', self.texts(self.post(item_row(self.saddle)))[0])

    def test_the_same_item_twice_is_refused(self):
        page = self.assert_refused(
            self.post(item_row(self.cable, '1'), item_row(self.cable, '2', n=9)),
            'Line 2: this item is already on line 1. Put the whole quantity on one line.')
        for typed in ('value="1"', 'value="2"'):   # neither row is dropped from the page
            self.assertIn(typed, page)
        self.assert_refused(
            self.post(typed_row('PU Foam'), typed_row('pu  foam', n=1)),
            'Line 2: this item is already on line 1. Put the whole quantity on one line.')

    def test_quantities(self):
        for qty, message in (
                ('', 'quantity is required.'),
                ('1,200', 'quantity: "1,200" is not a number.'),
                ('0', 'quantity: "0" must be at least 0.01.'),
                ('1.555', 'quantity: "1.555" has more than 2 decimal places. Enter it to 2 '
                          'places — it is not rounded for you.')):
            with self.subTest(qty=qty):
                self.assert_refused(self.post(item_row(self.cable, qty)),
                                    f'Line 1 (OPX-059): {message}')

    def test_more_than_the_boq_asks_is_never_blocked(self):
        self.release((self.cable, 100))
        self.assert_saved(self.post(item_row(self.cable, '100.5')), self.cable.description)

    def test_modules_and_bos_on_one_challan(self):
        lines = self.assert_saved(
            self.post(item_row(self.ring), item_row(self.cable, n=-1),
                      plain_row('Inverter', 'Inverter A'), typed_row('PU Foam'),
                      plain_row('Solar Modules', 'Module A'),
                      plain_row('Solar Modules', 'Module B', n=1),
                      materials=('Solar Modules', 'Inverter', 'BOS')),
            'Module A', 'Module B', 'Inverter A', self.cable.description,
            self.ring.description, 'PU Foam')
        self.assertEqual([line.item_code for line in lines],
                         ['', '', '', 'OPX-059', 'OPX-101', ''])

    def test_unpicked_materials_are_not_saved_but_come_back_on_a_refusal(self):
        rows = (plain_row('Solar Modules', 'Module A'), plain_row('Structure', 'Rafter', ''),
                item_row(self.cable, '7.25'), typed_row('PU Foam'))
        response = self.post(*rows, materials=('Solar Modules',), dc_date='')
        self.assertEqual(self.texts(response), ['DC Number and DC Date are required.'])
        form = response.context['bos_form']
        self.assertFalse(form['bos_picked'])
        self.assertEqual([s['picked'] for s in form['sections']], [True, False, False])
        self.assertEqual(form['sections'][1]['rows'][0]['description'], 'Rafter')
        self.assertEqual(form['typed_rows'][0]['typed'], 'PU Foam')
        self.assertIn('value="7.25"', response.content.decode())
        self.assertEqual([row['name'] for row in form['summary']], ['Module A'])
        # The same rows again with a date: only the picked material is saved.
        self.assert_saved(self.post(*rows, materials=('Solar Modules',)), 'Module A')

    def test_nothing_picked_is_refused(self):
        self.assert_refused(self.post(item_row(self.cable), materials=()),
                            'At least one line item is required.')

    def test_a_removed_catalogue_item_leaves_the_line_readable(self):
        line, = self.assert_saved(self.post(item_row(self.cable)), self.cable.description)
        self.cable.delete()
        line.refresh_from_db()
        self.assertEqual((line.item_master_id, line.item_code, line.item_description),
                         (None, 'OPX-059', '1C x 4 Sq.mm DC cable'))


class AccbTests(Base):

    def configured(self, *configs, quantity=1):
        """A released BOQ with one ACCB line per configuration, as the designer's screen
        writes them."""
        self.release()
        keys = []
        for number, config in enumerate(configs, start=1):
            line = self.boq_line(self.accb, quantity, 'A text of 371 characters ' * 15)
            keys.append(accb_config_key(config))
            ACCBConfig.objects.create(
                boq=self.boq, boq_item=line, number=number, accb_type=config['type'],
                feeders={'in': config['in'], 'out': config['out']}, config_key=keys[-1])
        return keys

    def test_configurations_are_kept_apart_on_one_challan(self):
        keys = self.configured(*SAME_SUMMARY)
        rows = [row for group in self.page()[0]['groups'] for row in group['rows']]
        self.assertEqual([row['name'] for row in rows], [accb_name(key) for key in keys])
        self.assertEqual(len({row['suffix'] for row in rows}), 3)
        lines = self.assert_saved(
            self.post(*[item_row(self.accb, '1', n=i, accb=accb_ref(key))
                        for i, key in enumerate(keys[:2])]),
            accb_name(keys[0]), accb_name(keys[1]))
        self.assertEqual([line.accb_config_key for line in lines], keys[:2])
        # Each counts against its own configuration only.
        left = {row['name']: row['left'] for group in self.page()[0]['groups']
                for row in group['rows']}
        self.assertEqual(left, {accb_name(keys[0]): '0', accb_name(keys[1]): '0',
                                accb_name(keys[2]): '1'})

    def test_two_of_one_configuration_are_one_row_of_two(self):
        self.configured(SAME_SUMMARY[0], SAME_SUMMARY[0])
        group, = self.page()[0]['groups']
        self.assertEqual([row['note'] for row in group['rows']], ['2 of 2 Nos to send'])

    def test_an_accb_that_is_not_on_the_boq_is_refused(self):
        self.configured(SAME_SUMMARY[0])
        for ref in ('', 'nonsense', accb_ref(accb_config_key(SAME_SUMMARY[1]))):
            with self.subTest(ref=ref):
                self.assert_refused(
                    self.post(item_row(self.accb, '1', accb=ref, rating='63A')),
                    "Line 1: this ACCB does not match the ones on the site's BOQ. Untick it "
                    'and choose from the list.')

    def test_without_a_boq_scm_types_the_rating(self):
        for rating in ('', '  ', 'ACCB', '1 LOT'):
            with self.subTest(rating=rating):
                self.assert_refused(self.post(item_row(self.accb, '1', rating=rating)),
                                    'Line 1 (OPX-273): type the rating of the ACCB.')
        line, = self.assert_saved(self.post(item_row(self.accb, '1', rating='63A  4P')),
                                  'ACCB 63A 4P')
        self.assertEqual((line.item_code, line.accb_config_key), ('OPX-273', None))


class ListTests(Base):

    def test_with_a_released_boq(self):
        self.release((self.cable, 1200), (self.ring, 10), (self.module, 40))
        self.sent('A', self.cable, 1000, 1000, 20)      # 980 good
        self.sent('B', self.cable, 120)                 # on the way
        self.sent('B', None, 1, 1)                      # an old lot
        self.sent('A', self.ring, 12, 12)
        form, page = self.page()
        self.assertEqual(rows_of(form['groups']), {
            'Still to send': ['OPX-059'], 'On the BOQ, nothing left to send': ['OPX-101']})
        self.assertEqual(rows_of(form['categories']),
                         {'Pin Type Lug': ['OPX-105'], 'ACCB': ['OPX-273']})
        row = form['groups'][0]['rows'][0]
        self.assertEqual((row['note'], row['qty'], row['left'], row['ticked']),
                         ('100 of 1,200 Meter to send · 120 on the way', '100', '100', False))
        self.assertEqual(form['groups'][1]['rows'][0]['qty'], '')
        self.assertIn('Earlier BOS lines that are not linked to the item list are not counted here. Check '
                      'challan(s) B before sending.', page)

    def test_without_a_boq(self):
        self.sent('004', self.cable, 500, 480, 0)
        self.sent('004', None, 1, 1)
        self.sent('007', None, 1)
        self.sent('007', None, 1)
        form, page = self.page()
        self.assertFalse(form['has_boq'])
        self.assertEqual(rows_of(form['groups']), {'Already sent to this site': ['OPX-059']})
        row = form['groups'][0]['rows'][0]
        self.assertEqual((row['note'], row['qty'], row['left']),
                         ('480 Meter received so far', '', None))
        self.assertIn('Check challan(s) 004, 007 before sending.', page)

    def test_a_site_with_nothing_yet_opens_with_every_category_closed(self):
        form, page = self.page()
        self.assertEqual(form['groups'], [])
        self.assertEqual([c['open'] for c in form['categories']], [False] * 4)
        self.assertNotIn('<details class="dcl-cat" open', page)
        self.assertNotIn('id="dclUnnamed"', page)
        self.assertLess(page.index('Search, or open a category'), page.index('<details'))
        self.assertLess(page.index('id="dclBos"'), page.index('id="dclSearch"'))
        for text in ('OPX-203', 'OPX-001', 'OPX-147', 'Other BOS items'):
            self.assertNotIn(text, page)

    def test_when_there_is_no_boq_to_compare_with(self):
        for label, lines, status in (('modules only', [(self.module, 40)], 'released'),
                                     ('no quantity', [(self.cable, None)], 'released'),
                                     ('being revised', [(self.cable, 10)], 'in_design'),
                                     ('waiting for the PM', [(self.cable, 10)],
                                      'awaiting_pm_approval')):
            with self.subTest(label):
                self.release(*lines, status=status)
                self.assertFalse(self.page()[0]['has_boq'])
                self.boq.delete()
                self.assignment.delete()

    def test_another_sites_deliveries_do_not_count(self):
        other = Project.objects.create(project_id='B2A-2', customer_name='Other',
                                       project_type='OPEX', status='Active',
                                       created_by=self.scm.user)
        line = self.sent('Z', self.cable, 5, 5)
        self.sent('Z', None, 1)
        DeliveryChallan.objects.filter(pk=line.challan_id).update(project=other)
        form, page = self.page()
        self.assertEqual(form['groups'], [])
        self.assertNotIn('id="dclUnnamed"', page)

    def test_the_unit_list_offers_no_lot(self):
        codes = [code for code, _label in self.page()[0]['units']]
        self.assertEqual(codes, [code for code in UNIT_CODES if code not in ('Lot', 'LS')])

    def test_quantity_boxes_are_plain_text_with_the_decimal_keypad(self):
        page = self.page()[1]
        boxes = re.findall(r'<input[^>]*name="line_item_qty_[^>]*>', page)
        self.assertGreater(len(boxes), 5)
        for box in boxes:
            self.assertIn('type="text"', box)
            self.assertIn('inputmode="decimal"', box)
        self.assertNotIn('type="number"', page)


class RefusalTests(Base):

    def test_forty_items_come_back_whole_and_save_after_one_correction(self):
        items = BOQItemMaster.objects.bulk_create(
            [BOQItemMaster(code=f'OPX-{500 + i}', category='Conduit', unit='Nos',
                           description=f'Pipe {i}', sort_order=50 + i, project_type='OPEX')
             for i in range(40)])
        rows = [item_row(item, f'{i + 1}.25', n=i) for i, item in enumerate(items)]
        rows += [plain_row('Solar Modules', '"><b>Module'), typed_row('PU <i>Foam', 'Pkt', '3')]
        rows[9] = item_row(items[9], '1,200', n=9)
        response = self.post(*rows, materials=('Solar Modules', 'BOS'))
        page = self.assert_refused(
            response, 'Line 11 (OPX-509): quantity: "1,200" is not a number.')
        form = response.context['bos_form']
        self.assertEqual(form['summary'][10],
                         {'number': 11, 'name': 'OPX-509 Pipe 9', 'qty': '1,200 Nos'})
        self.assertEqual(len(form['summary']), 42)
        conduit = next(c for c in form['categories'] if c['title'] == 'Conduit')
        self.assertTrue(conduit['open'])
        self.assertEqual([(r['ticked'], r['qty']) for r in conduit['rows']],
                         [(True, '1,200' if i == 9 else f'{i + 1}.25') for i in range(40)])
        self.assertNotIn('<b>Module', page)
        self.assertNotIn('<i>Foam', page)

        # What the browser posts from that page, with the one figure corrected.
        again = {}
        for row in conduit['rows']:
            again.update({f'line_item_item_{row["suffix"]}': row['item_id'],
                          f'line_item_qty_{row["suffix"]}': row['qty'].replace(',', '')})
        saved = self.post(again, rows[40], rows[41], materials=('Solar Modules', 'BOS'),
                          client_uuid=response.context['client_uuid'])
        lines = self.assert_saved(saved, '"><b>Module', *[f'Pipe {i}' for i in range(40)],
                                  'PU <i>Foam')
        self.assertEqual(lines[10].ordered_quantity, Decimal('1200'))
        self.assertEqual(DeliveryChallan.objects.count(), 1)

    def test_every_messages_number_is_the_summarys(self):
        # Posted out of order, with a retired item and an unknown one among good ones.
        response = self.post(
            typed_row('BOS'), item_row(999999, '4', n=1), item_row(self.saddle, '3', n=2),
            item_row(self.ring, '', n=3), item_row(self.cable, 'x', n=4),
            plain_row('Structure', '', '9'), materials=('Structure', 'BOS'))
        summary = {row['number']: row['name'] for row in response.context['bos_form']['summary']}
        self.assertEqual(summary, {
            1: 'no name yet', 2: 'OPX-059 1C x 4 Sq.mm DC cable', 3: 'OPX-101 4 Sqmm*CU',
            4: 'Item not in the list', 5: 'OPX-147 SS Saddle 32MM', 6: 'BOS'})
        self.assertEqual(self.texts(response), [
            'Line 1: description is required.',
            'Line 2 (OPX-059): quantity: "x" is not a number.',
            'Line 3 (OPX-101): quantity is required.',
            'Line 4: this item is not in the list. Untick it.',
            'Line 5 (OPX-147): this item is no longer in the list. Untick it and choose another.',
            f'Line 6: {NAME_EACH_ITEM}'])
        # The page numbers by field number, so the fields must rise in the same order.
        form = response.context['bos_form']
        drawn = ([(r['suffix'], 'no name yet') for r in form['sections'][1]['rows']]
                 + [(r['suffix'], f"{r['code']} {r['name']}") for c in form['categories']
                    for r in c['rows'] if r['ticked']]
                 + [(r['suffix'], f"{r['code']} {r['name']}".strip()) for r in form['gone']]
                 + [(r['suffix'], r['typed']) for r in form['typed_rows']])
        self.assertEqual([name for _suffix, name in sorted(drawn)], list(summary.values()))

    def test_a_double_submit_makes_one_challan(self):
        key = str(uuid.uuid4())
        for _ in range(2):
            self.assertEqual(self.post(item_row(self.cable), client_uuid=key).status_code, 302)
        self.assertEqual(DCLineItem.objects.count(), 1)


class CapexTests(Base):
    project_type = 'CAPEX'

    def test_capex_uses_the_resco_list_and_the_same_rules(self):
        form, _page = self.page()
        self.assertFalse(form['has_boq'])
        self.assertEqual(len(form['categories']), 4)
        self.assert_refused(self.post(typed_row('BOS', 'Lot')), f'Line 1: {NAME_EACH_ITEM}')
        line, = self.assert_saved(self.post(item_row(self.cable)), self.cable.description)
        self.assertEqual(line.item_code, 'OPX-059')


class ResidentialTests(Base):
    project_type = 'Residential'

    def test_the_form_and_its_free_text_are_as_before(self):
        response = self.client.get(self.url + f'?key={uuid.uuid4()}')
        page = response.content.decode()
        self.assertNotIn('bos_form', response.context)
        for text in ('dcl-', 'materials_shown', 'What is on this challan'):
            self.assertNotIn(text, page)
        self.assertRegex(page, r'type="number" name="line_item_qty_0"')
        # Rows in form order, the repeated one twice, exactly as typed, and no item.
        rows = [plain_row('BOS', 'BOS', '1', 'LOT', n=0), plain_row('BOS', 'Z', '12.5', 'Mtr', n=1),
                plain_row('Solar Modules', 'A', '3', '', n=2), plain_row('BOS', 'BOS', '1', 'LOT', n=3)]
        lines = self.assert_saved(self.post(*rows), 'BOS', 'Z', 'A', 'BOS')
        self.assertEqual(
            [(line.boq_category, str(line.ordered_quantity), line.unit, line.item_master_id,
              line.item_code, line.accb_config_key) for line in lines],
            [('BOS', '1.00', 'LOT', None, '', None), ('BOS', '12.50', 'Mtr', None, '', None),
             ('Solar Modules', '3.00', 'Nos', None, '', None),
             ('BOS', '1.00', 'LOT', None, '', None)])

    def test_an_item_posted_to_a_residential_site_is_not_read(self):
        self.assert_refused(self.post(item_row(self.cable)),
                            'Line 1: description is required.', 'Line 1: choose a category.')


class CostTests(Base):

    def queries(self, act):
        with CaptureQueriesContext(connection) as captured:
            response = act()
        return len(captured), response

    def test_one_item_and_seventy_cost_the_same(self):
        items = BOQItemMaster.objects.bulk_create(
            [BOQItemMaster(code=f'OPX-{500 + i}', category='Conduit', unit='Nos',
                           description=f'Pipe {i}', sort_order=50 + i, project_type='OPEX')
             for i in range(70)])
        self.release(*[(item, 10) for item in items])
        self.sent('OLD', items[0], 2)

        def save(count, number):
            return self.queries(lambda: self.post(
                *[item_row(item, n=i) for i, item in enumerate(items[:count])],
                dc_number=number))
        save(1, 'WARM')   # the first save also writes what a site's first challan writes
        one, response = save(1, 'ONE')
        self.assertEqual(response.status_code, 302)
        seventy, response = save(70, 'SEVENTY')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(DeliveryChallan.objects.get(dc_number='SEVENTY').line_items.count(), 70)
        self.assertEqual(seventy, one)

        url = self.url + f'?key={uuid.uuid4()}'
        before, _ = self.queries(lambda: self.client.get(url))
        DeliveryChallan.objects.exclude(dc_number='OLD').delete()
        after, _ = self.queries(lambda: self.client.get(url))
        self.assertEqual(before, after)
        self.assertLessEqual(after, 12)

    def test_checking_a_form_never_reads_the_sites_deliveries(self):
        bos_list = BosList(self.site)
        with self.assertNumQueries(2):   # the catalogue, and whether a design is released
            self.assertFalse(bos_list.has_boq)
        with self.assertNumQueries(1):
            self.assertEqual((bos_list.totals, bos_list.unnamed_challans), ({}, []))

    def test_one_insert_skips_nothing(self):
        """bulk_create calls neither save() nor the save signals, so there must be none."""
        self.assertIs(DCLineItem.save, Model.save)
        self.assertIs(DCLineItem.full_clean, Model.full_clean)
        for signal in (pre_save, post_save):
            self.assertFalse(signal.has_listeners(DCLineItem))


class ReceiptAndEditTests(BosBase):

    def test_a_receipt_keeps_the_item_code_and_an_edit_keeps_the_link(self):
        item = self.lugs()
        client = self.client_for(self.scm)
        client.post(reverse('create_delivery_challan', args=[self.site.project_id]),
                    {'dc_number': 'DC-R', 'vendor_id': dc_vendor_id(), 'dc_date': '2026-12-20',
                     **item_row(item, '3'), **typed_row('PU Foam', 'Nos', '3')})
        challan = DeliveryChallan.objects.get(dc_number='DC-R')
        linked, typed = challan.line_items.order_by('pk')
        data = {'revision_count': '0', 'line_ids': f'{linked.pk},{typed.pk}',
                'editable_line_ids': f'{linked.pk},{typed.pk}', 'dc_number': 'DC-R',
                'vendor_id': dc_vendor_id(),
                'dc_date': '2026-12-20', 'reason': 'Quantity was wrong'}
        for line in (linked, typed):
            data.update({f'line_{line.pk}_description': line.item_description,
                         f'line_{line.pk}_unit': 'Nos', f'line_{line.pk}_category': 'BOS',
                         f'line_{line.pk}_qty': '4'})
        response = client.post(reverse('delivery_challan_edit',
                                       args=[self.site.project_id, challan.pk]), data)
        self.assertEqual(response.status_code, 302)
        linked.refresh_from_db()
        self.assertEqual((linked.ordered_quantity, linked.item_master_id, linked.item_code),
                         (Decimal('4'), item.pk, 'T-LUG'))
        self.receive(challan, received='4', client=client)
        self.assertEqual(
            list(GoodsReceiptLine.objects.order_by('pk').values_list('item_code', flat=True)),
            ['T-LUG', ''])
