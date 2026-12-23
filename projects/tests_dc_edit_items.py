"""
BOS-B2b — the Edit Delivery Challan form on RESCO and CAPEX sites: the item list for new
BOS lines, linking old BOS lines to their item, and receipt pages opened before an edit.

What is pinned:
  * a line that names an item keeps its name, category and unit (E1); new BOS lines pass
    the New Challan form's own rules (E2, E3);
  * a link needs the same unit, never a lot, and touches only the item columns (E4-E6);
  * correcting a wrong pick moves the name with it, and never on a line SCM typed;
  * a save that only names items is silent and leaves the status and the BOS task alone;
  * a receipt page opened before any line edit is refused, by both forms;
  * Residential's form is as it was.

    python manage.py test projects.tests_dc_edit_items --settings=solarpms.test_settings
"""
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from . import grn_damage, tests_dc_bos_items
from .bos_items import BosList, accb_name, accb_ref, same_unit
from .dc_create_lines import ALREADY_ON_CHALLAN, LINKED_IS_FIXED, NAME_EACH_ITEM
from .dc_edit import CHANGED_ELSEWHERE, NOTHING_CHANGED, revision_changes
from .models import (
    ActivityLog, DCLineItem, DeliveryChallan, DeliveryChallanRevision, GoodsReceiptLine, Task,
)
from .tests_bos_delivery import BosBase
from .tests_dc_bos_items import SAME_SUMMARY, Base, item_row, plain_row, typed_row
from .tests_grn_stale_page import StalePageBase

REASON = 'Vendor sent a corrected challan copy'
RECEIPT_COLUMNS = ('received_quantity', 'damaged_quantity', 'condition', 'grn_date',
                   'grn_confirmed_by', 'grn_notes', 'grn_on_behalf', 'grn_on_behalf_reason')


class UnitTests(SimpleTestCase):

    def test_spelling_variants_are_one_unit_and_nothing_else_is(self):
        for first, second in (('Mtr', 'Meter'), ('mtr', 'Mtr'), ('m', 'Metres'), ('pkt', 'Pkt'),
                              ('Packet', 'Pkt'), ('No.', 'Nos'), ('nos.', 'Nos'),
                              ('Pairs', 'Pair'), (' set ', 'Set'), ('Drum', 'drum')):
            self.assertTrue(same_unit(first, second), (first, second))
        for first, second in (('pkt', 'Nos'), ('bottle', 'Nos'), ('Meter', 'Nos'),
                              ('Set', 'Pair'), ('km', 'Meter'), ('', 'Nos')):
            self.assertFalse(same_unit(first, second), (first, second))


class EditItemsBase(Base):

    def setUp(self):
        super().setUp()
        patcher = mock.patch('projects.delivery_notify.notify')
        self.notify = patcher.start()
        self.addCleanup(patcher.stop)

    def line(self, description, unit, ordered, received=None, item=None, category='BOS', **extra):
        self.dc, _ = DeliveryChallan.objects.get_or_create(
            project=self.site, dc_number='OLD', defaults={'dc_date': '2026-12-01'})
        return DCLineItem.objects.create(
            challan=self.dc, boq_category=category, item_description=description, unit=unit,
            ordered_quantity=ordered, received_quantity=received, item_master=item,
            item_code=item.code if item else '', **extra)

    def edit_url(self):
        return reverse('delivery_challan_edit', args=[self.site.project_id, self.dc.pk])

    def edit(self, *rows, materials=('BOS',), **changes):
        """Post the edit form as it is drawn, with `rows` added. A change is named
        description_12=..., link_12=... for line 12, or as a header field; None takes a
        field off the form."""
        lines = list(self.dc.line_items.order_by('pk'))
        data = {'revision_count': str(self.dc.revisions.count()),
                'line_ids': ','.join(str(line.pk) for line in lines),
                'editable_line_ids': ','.join(
                    str(line.pk) for line in lines if line.received_quantity is None),
                'dc_number': self.dc.dc_number, 'dc_date': '2026-12-01', 'reason': REASON,
                'materials_shown': '1', 'materials': list(materials)}
        for line in lines:
            values = {}
            if line.received_quantity is None:
                values['qty'] = str(line.ordered_quantity)
            if not line.item_code:
                values.update(description=line.item_description, unit=line.unit)
                if line.received_quantity is None:
                    values['category'] = line.boq_category
            data.update({f'line_{line.pk}_{name}': value for name, value in values.items()})
        for row in rows:
            data.update(row)
        for name, value in changes.items():
            field, _, pk = name.rpartition('_')
            data[name if name.startswith('new_line_') or not pk.isdigit()
                 else f'line_{pk}_{field}'] = value
        return self.client.post(
            self.edit_url(), {name: value for name, value in data.items() if value is not None})

    def assert_edited(self, response):
        self.assertEqual(response.url, reverse(
            'delivery_challan_detail', args=[self.site.project_id, self.dc.pk]),
            self.texts(response))
        return self.dc.revisions.order_by('-revision_no').first()

    def assert_edit_refused(self, response, *expected):
        """Refused with exactly these messages, nothing written; returns the page."""
        self.assertEqual(response.url, self.edit_url())
        shown = self.client.get(self.edit_url())
        # An earlier save's own message may still be waiting; every refusal is compared.
        self.assertEqual([str(m) for m in shown.context['messages']
                          if 'The edit is in the challan history' not in str(m)], list(expected))
        return shown.content.decode()

    def item_of(self, line):
        line.refresh_from_db()
        return line.item_master_id, line.item_code, line.accb_config_key

    def still(self, item, key=None):
        """(received good, on the way) as the lists now read them."""
        return BosList(self.site).totals.get((item.pk, key or ''))


class LinkedLineTests(EditItemsBase):
    """E1: a line that names an item."""

    def test_only_the_quantity_changes(self):
        line = self.line('Red cable', 'Meter', 100, item=self.cable)
        self.assert_edited(self.edit(**{f'qty_{line.pk}': '80'}))
        line.refresh_from_db()
        self.assertEqual((line.ordered_quantity, line.item_description), (Decimal(80), 'Red cable'))
        before = DCLineItem.objects.filter(pk=line.pk).values().get()
        for name, value in (('description', '1 LOT'), ('unit', 'Lot'), ('category', 'Inverter')):
            with self.subTest(name):
                self.assert_edit_refused(self.edit(**{f'{name}_{line.pk}': value}),
                                         f'Line "Red cable": {LINKED_IS_FIXED}')
        self.assertEqual(DCLineItem.objects.filter(pk=line.pk).values().get(), before)

    def test_its_item_is_not_changed_but_removed_and_added(self):
        line = self.line('Red cable', 'Nos', 100, item=self.cable)
        self.assert_edit_refused(
            self.edit(**{f'link_{line.pk}': str(self.ring.pk)}),
            'Line "Red cable": to change its item, remove the line and add another.')
        self.assert_edited(self.edit(item_row(self.ring, '7'), **{f'remove_{line.pk}': '1'}))
        self.assertEqual(self.dc.line_items.get().item_code, 'OPX-101')

    def test_a_received_line_is_locked(self):
        line = self.line('Red cable', 'Meter', 100, 100, item=self.cable)
        self.assert_edit_refused(
            self.edit(**{f'qty_{line.pk}': '80', f'remove_{line.pk}': '1'}),
            'Line "Red cable": material has been received against it, so it cannot be removed.',
            'Line "Red cable": material has been received against it, so its ordered quantity '
            'cannot change.')

    def test_a_retired_item_keeps_its_line(self):
        line = self.line('SS Saddle 32MM', 'Pkt', 5, item=self.saddle)
        page = self.client.get(self.edit_url()).content.decode()
        self.assertIn('OPX-147 · BOS · no longer in the list', page)
        self.assert_edited(self.edit(**{f'qty_{line.pk}': '4'}))
        self.assertEqual(self.item_of(line)[1], 'OPX-147')


class NewLineTests(EditItemsBase):
    """E2 and E3: lines added on the edit form."""

    def setUp(self):
        super().setUp()
        self.old = self.line('Module', 'Nos', 10, category='Solar Modules')

    def test_items_typed_names_and_modules_are_added(self):
        self.assert_edited(self.edit(
            item_row(self.cable, '50'), typed_row('PU Foam', 'Nos', '3'),
            plain_row('Structure', 'Rail', '4'), materials=('BOS', 'Structure')))
        self.assertEqual(
            list(self.dc.line_items.exclude(pk=self.old.pk).order_by('pk')
                 .values_list('boq_category', 'item_code', 'item_description', 'unit')),
            [('Structure', '', 'Rail', 'Nos'),
             ('BOS', 'OPX-059', '1C x 4 Sq.mm DC cable', 'Meter'),
             ('BOS', '', 'PU Foam', 'Nos')])

    def test_the_new_challans_rules_apply(self):
        self.assert_edit_refused(
            self.edit(typed_row('1 LOT', 'Nos', '1'), typed_row('1C x 4 sq.mm dc cable', 'Meter', n=1),
                      item_row(self.saddle, '1')),
            'New line 1 (OPX-147): this item is no longer in the list. Untick it and choose '
            'another.',
            f'New line 2: {NAME_EACH_ITEM}',
            'New line 3: This item is in the list: OPX-059. Tick it there.')

    def test_an_item_waiting_on_the_challan_is_not_added_again(self):
        self.line('Red cable', 'Meter', 100, item=self.cable)
        self.line('PU Foam', 'Nos', 2)
        self.assert_edit_refused(
            self.edit(item_row(self.cable, '5'), typed_row('pu  foam')),
            f'New line 1: {ALREADY_ON_CHALLAN}', f'New line 2: {ALREADY_ON_CHALLAN}')

    def test_a_received_or_removed_line_lets_it_be_added(self):
        self.line('Red cable', 'Meter', 100, 60, item=self.cable)
        gone = self.line('Lug', 'Nos', 5, item=self.ring)
        self.assert_edited(self.edit(item_row(self.cable, '40'), item_row(self.ring, '6', n=1),
                                     **{f'remove_{gone.pk}': '1'}))
        self.assertEqual(self.dc.line_items.filter(item_master=self.cable).count(), 2)

    def test_a_page_from_before_the_list_is_refused_with_its_rows_kept(self):
        response = self.edit(new_line_category_0='BOS', new_line_description_0='1 LOT',
                             new_line_qty_0='1', new_line_unit_0='Lot', materials=(),
                             materials_shown=None)
        page = self.assert_edit_refused(response, f'New line 1: {NAME_EACH_ITEM}')
        self.assertIn('value="1 LOT"', page)

    def test_a_refusal_keeps_ticks_and_typed_text(self):
        foam = self.line('Foam', 'bottle', 2, 2)
        page = self.assert_edit_refused(
            self.edit(item_row(self.cable, 'abc'), typed_row('Zinc spray', 'Nos', '7'),
                      plain_row('Structure', 'Rail 4m', '4'), materials=('BOS', 'Structure'),
                      **{f'link_{foam.pk}': str(self.ring.pk)}),
            'Line "Foam": the line is in bottle and OPX-101 is in Nos. The units must be the '
            'same, so it cannot be linked.',
            'New line 2 (OPX-059): quantity: "abc" is not a number.')
        for kept in ('value="abc"', 'value="Zinc spray"', 'value="Rail 4m"',
                     f'name="line_{foam.pk}_link" data-value="{self.ring.pk}"',
                     'name="materials" value="BOS" checked',
                     'name="materials" value="Structure" checked', REASON):
            self.assertIn(kept, page)
        self.assertNotIn('name="materials" value="Inverter" checked', page)


class LinkTests(EditItemsBase):
    """E4 to E7: linking an old BOS line."""

    def test_linking_a_received_line_changes_only_the_item(self):
        self.release((self.cable, 2958))
        line = self.line('1C x 4 Sqmm DC solar cable', 'Mtr', 2000, 2000, condition='Good',
                         grn_date='2026-12-02', grn_confirmed_by=self.scm, grn_notes='ok')
        before = DCLineItem.objects.filter(pk=line.pk).values().get()
        self.assertIsNone(self.still(self.cable))
        revision = self.assert_edited(self.edit(**{f'link_{line.pk}': str(self.cable.pk)}))
        after = DCLineItem.objects.filter(pk=line.pk).values().get()
        self.assertEqual(after, {**before, 'item_master_id': self.cable.pk, 'item_code': 'OPX-059'})
        self.assertEqual(self.still(self.cable), (Decimal(2000), Decimal(0)))
        self.assertEqual(revision_changes(revision),
                         ['Line "1C x 4 Sqmm DC solar cable": Item: none → OPX-059'])
        self.notify.assert_not_called()
        self.assertTrue(ActivityLog.objects.filter(action_code='dc_edited').exists())

    def test_an_unreceived_line_keeps_its_text_too(self):
        line = self.line('Red cable', 'mtr', 20)
        self.assert_edited(self.edit(**{f'link_{line.pk}': str(self.cable.pk)}))
        self.assertEqual(self.item_of(line)[1], 'OPX-059')
        self.assertEqual((line.item_description, line.unit), ('Red cable', 'mtr'))
        self.notify.assert_not_called()

    def test_a_lot_is_never_linked(self):
        for text, unit in (('BOS', 'LOT'), ('DC cable', 'Lot'), ('1 LOT', 'Nos'), ('BOS kit', 'Set')):
            with self.subTest(text=text, unit=unit):
                line = self.line(text, unit, 1, 1)
                self.assert_edit_refused(
                    self.edit(**{f'link_{line.pk}': str(self.ring.pk)}),
                    f'Line "{text}": a lot is not one item, so it cannot be linked.')
                self.assertEqual(self.item_of(line), (None, '', None))
                line.delete()

    def test_a_new_unit_typed_beside_the_link_does_not_let_it_through(self):
        line = self.line('Ferrules', 'pkt', 6, 6)
        self.assert_edit_refused(
            self.edit(**{f'link_{line.pk}': str(self.ring.pk), f'unit_{line.pk}': 'Nos'}),
            'Line "Ferrules": the line is in pkt and OPX-101 is in Nos. The units must be the '
            'same, so it cannot be linked.')

    def test_items_that_are_not_offered(self):
        line = self.line('Something', 'Nos', 6, 6)
        for value, text in ((str(self.module.pk), 'the item chosen is not in the list. Choose another.'),
                            ('9' * 15, 'the item chosen is not in the list. Choose another.'),
                            ('x', 'the item chosen is not in the list. Choose another.'),
                            (str(self.saddle.pk), 'OPX-147 is no longer in the list. Choose another.')):
            with self.subTest(value):
                self.assert_edit_refused(self.edit(**{f'link_{line.pk}': value}),
                                         f'Line "Something": {text}')

    def test_a_retired_item_on_the_released_boq_is_offered(self):
        self.release((self.saddle, 10))
        line = self.line('Saddle', 'pkt', 6, 6)
        self.assert_edited(self.edit(**{f'link_{line.pk}': str(self.saddle.pk)}))
        self.assertEqual(self.item_of(line)[1], 'OPX-147')

    def test_a_link_may_not_leave_two_waiting_lines_of_one_item(self):
        self.line('Red cable', 'Meter', 5, item=self.cable)
        line = self.line('DC wire', 'Meter', 5)
        self.assert_edit_refused(self.edit(**{f'link_{line.pk}': str(self.cable.pk)}),
                                 f'Line "DC wire": {ALREADY_ON_CHALLAN}')

    def test_old_lines_never_block_another_change(self):
        lot = self.line('BOS', 'LOT', 1, 1)
        self.line('1 LOT', 'LS', 1)
        self.assert_edited(self.edit(notes='Two trucks'))
        self.assertEqual(self.item_of(lot), (None, '', None))

    def test_a_changed_name_or_unit_passes_the_typed_rules(self):
        line = self.line('PU Foam', 'bottle', 2)
        module = self.line('Module', 'Nos', 2, category='Solar Modules')
        for changes, text in (
                ({f'description_{line.pk}': '1 LOT'}, f'Line "PU Foam": {NAME_EACH_ITEM}'),
                ({f'unit_{line.pk}': 'Lot'}, f'Line "PU Foam": {NAME_EACH_ITEM}'),
                ({f'unit_{line.pk}': 'can'}, 'Line "PU Foam": choose a unit from the list.'),
                ({f'description_{line.pk}': 'opx-059'},
                 'Line "PU Foam": This item is in the list: OPX-059. Link the line to it.'),
                ({f'category_{module.pk}': 'BOS'},
                 'Line "Module": a line cannot be changed into BOS. Remove it and add the BOS '
                 'item from the list.')):
            with self.subTest(text):
                self.assert_edit_refused(self.edit(**changes), text)
        self.assert_edited(self.edit(**{f'description_{line.pk}': 'PU Foam can',
                                        f'unit_{line.pk}': 'Nos'}))

    def test_a_text_changed_beside_a_link_is_still_told(self):
        line = self.line('Cabel', 'Meter', 5)
        self.assert_edited(self.edit(**{f'link_{line.pk}': str(self.cable.pk),
                                        f'description_{line.pk}': 'DC wire'}))
        self.notify.assert_called_once()


class WrongLinkTests(EditItemsBase):
    """E6 as extended on 23 Dec: putting a wrong item right on a received line."""

    def test_a_name_from_the_list_follows_the_item(self):
        line = self.line('4 Sqmm*CU', 'Nos', 40, 30, item=self.ring, grn_notes='counted')
        receipt = DCLineItem.objects.filter(pk=line.pk).values(*RECEIPT_COLUMNS).get()
        self.line('Waiting', 'Nos', 3, item=self.accb)    # keeps the challan open
        revision = self.assert_edited(self.edit(**{f'link_{line.pk}': str(self.pin.pk)}))
        self.assertEqual(self.item_of(line), (self.pin.pk, 'OPX-105', None))
        self.assertEqual((line.item_description, line.unit, line.ordered_quantity),
                         ('4 sqmm * cu', 'Nos', Decimal(40)))
        self.assertEqual(DCLineItem.objects.filter(pk=line.pk).values(*RECEIPT_COLUMNS).get(), receipt)
        self.assertEqual(revision_changes(revision), [
            'Line "4 Sqmm*CU": description 4 Sqmm*CU → 4 sqmm * cu; Item: OPX-101 → OPX-105'])
        self.notify.assert_not_called()

    def test_a_typed_name_stays_through_every_correction(self):
        line = self.line('Copper lug', 'Nos', 40, 40)
        for item in (self.ring, self.pin):
            self.assert_edited(self.edit(**{f'link_{line.pk}': str(item.pk)}))
            self.assertEqual(self.item_of(line)[1], item.code)
            self.assertEqual(line.item_description, 'Copper lug')
        self.assertIn('<option value="none">', self.client.get(self.edit_url()).content.decode())
        revision = self.assert_edited(self.edit(**{f'link_{line.pk}': 'none'}))
        self.assertEqual(self.item_of(line), (None, '', None))
        self.assertEqual(revision_changes(revision), ['Line "Copper lug": Item: OPX-105 → none'])

    def test_a_name_from_the_list_is_never_set_back_to_not_linked(self):
        line = self.line('4 Sqmm*CU', 'Nos', 40, 40, item=self.ring)
        self.assertNotIn('<option value="none">', self.client.get(self.edit_url()).content.decode())
        self.assert_edit_refused(
            self.edit(**{f'link_{line.pk}': 'none'}),
            'Line "4 Sqmm*CU": its name came from the item list, so it cannot be set back to '
            'not linked. Choose the right item.')

    def test_the_unit_must_be_the_same(self):
        line = self.line('4 Sqmm*CU', 'Nos', 40, 40, item=self.ring)
        self.assert_edit_refused(
            self.edit(**{f'link_{line.pk}': str(self.cable.pk)}),
            'Line "4 Sqmm*CU": the line is in Nos and OPX-059 is in Meter. The units must be '
            'the same, so it cannot be linked.')

    def test_choosing_the_item_it_has_is_no_change(self):
        line = self.line('4 Sqmm*CU', 'Nos', 40, 40, item=self.ring)
        self.assert_edit_refused(self.edit(**{f'link_{line.pk}': str(self.ring.pk)}),
                                 NOTHING_CHANGED)


class AccbLinkTests(EditItemsBase):

    # Through the module: importing the class here would run its tests a second time.
    configured = tests_dc_bos_items.AccbTests.configured

    def ref(self, key):
        return f'{self.accb.pk}.{accb_ref(key)}'

    def test_two_configurations_are_kept_apart(self):
        first, second = self.configured(*SAME_SUMMARY[1:])
        one, two = self.line('ACCB for roof A', 'Nos', 1, 1), self.line('ACCB for roof B', 'Nos', 1, 1)
        revision = self.assert_edited(self.edit(**{f'link_{one.pk}': self.ref(first),
                                                   f'link_{two.pk}': self.ref(second)}))
        self.assertEqual((self.item_of(one)[2], self.item_of(two)[2]), (first, second))
        self.assertEqual((self.still(self.accb, first), self.still(self.accb, second)),
                         ((1, 0), (1, 0)))
        self.assertEqual(revision_changes(revision)[0],
                         f'Line "ACCB for roof A": Item: none → OPX-273 ({accb_name(first)})')

    def test_a_typed_rating_is_linked_once_the_boq_names_the_accbs(self):
        line = self.line('ACCB 125A', 'Nos', 1, item=self.accb)
        key, _ = self.configured(*SAME_SUMMARY[1:])
        self.assertEqual(BosList(self.site).unnamed_challans, ['OLD'])
        self.assertIn(f'name="line_{line.pk}_link" data-value="" data-choice="accb"',
                      self.client.get(self.edit_url()).content.decode())
        self.assert_edit_refused(
            self.edit(**{f'link_{line.pk}': str(self.ring.pk)}),
            'Line "ACCB 125A": choose one of the ACCBs on the site\'s BOQ, or remove the line '
            'and add another.')
        self.assert_edited(self.edit(**{f'link_{line.pk}': self.ref(key)}))
        self.assertEqual(self.item_of(line)[2], key)
        self.assertEqual(line.item_description, 'ACCB 125A')
        self.assertEqual(BosList(self.site).unnamed_challans, [])

    def test_a_wrong_configuration_from_the_list_takes_the_right_name(self):
        first, second = self.configured(*SAME_SUMMARY[1:])
        line = self.line(accb_name(first), 'Nos', 1, 1, item=self.accb, accb_config_key=first)
        self.assert_edited(self.edit(**{f'link_{line.pk}': self.ref(second)}))
        self.assertEqual(self.item_of(line)[2], second)
        self.assertEqual(line.item_description, accb_name(second))

    def test_another_rating_is_another_accb(self):
        self.line('ACCB 125A', 'Nos', 1, item=self.accb)
        self.assert_edit_refused(self.edit(item_row(self.accb, '1', rating='125A')),
                                 f'New line 1: {ALREADY_ON_CHALLAN}')
        self.assert_edited(self.edit(item_row(self.accb, '1', rating='200A')))


class HistoryAndPageTests(EditItemsBase):

    def test_a_revision_from_before_reads_as_it_did(self):
        line = self.line('Cable', 'Mtr', 5)
        old = {'id': line.pk, 'boq_category': 'BOS', 'item_description': 'Cable',
               'ordered_quantity': '4.00', 'unit': 'Mtr', 'has_receipt': False}
        revision = DeliveryChallanRevision(
            before={'header': {}, 'lines': [old]},
            after={'header': {}, 'lines': [{**old, 'ordered_quantity': '5.00'}]})
        self.assertEqual(revision_changes(revision), ['Line "Cable": ordered 4.00 → 5.00'])

    def test_the_reverts_check_does_not_blame_what_old_history_never_recorded(self):
        line = self.line('Cable', 'Meter', 5, item=self.cable)
        self.assert_edited(self.edit(**{f'qty_{line.pk}': '6'}))
        def report():
            out = StringIO()
            call_command('check_dc_edit_reverts', stdout=out)
            return out.getvalue()
        self.assertIn('0 difference row(s)', report())
        DCLineItem.objects.filter(pk=line.pk).update(item_code='OPX-101')
        self.assertIn(f'line {line.pk} item_code', report())
        # The same revision as it was written before BOS-B2b.
        revision = self.dc.revisions.get()
        for snapshot in (revision.before, revision.after):
            for row in snapshot['lines']:
                for name in ('item_master_id', 'item_code', 'accb_config_key'):
                    del row[name]
        # A shell's way round the append-only model, for this test only.
        DeliveryChallanRevision.objects.all()._raw_delete(using='default')
        DeliveryChallanRevision.objects.bulk_create([DeliveryChallanRevision(
            challan=self.dc, revision_no=1, revised_by=self.scm, reason=REASON,
            before=revision.before, after=revision.after)])
        self.assertIn('0 difference row(s)', report())

    def test_number_boxes_are_plain_typing(self):
        self.line('Module', 'Nos', 10, category='Solar Modules')
        page = self.client.get(self.edit_url()).content.decode()
        self.assertNotIn('type="number"', page)
        self.assertIn('inputmode="decimal"', page)

    def test_a_second_open_edit_page_is_refused_after_a_link(self):
        line = self.line('Cable', 'Meter', 5)
        self.assert_edited(self.edit(**{f'link_{line.pk}': str(self.cable.pk)}))
        self.assert_edit_refused(self.edit(revision_count='0', notes='x'), CHANGED_ELSEWHERE)

    def test_the_page_costs_the_same_however_many_lines(self):
        def cost():
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.client.get(self.edit_url()).status_code, 200)
            return len(queries)
        self.line('Lug', 'Nos', 1, 1, item=self.ring)
        self.line('Cable', 'Meter', 5)
        self.client.get(self.edit_url())
        one = cost()
        for n in range(20):
            self.line(f'Cable {n}', 'Meter', 5, 5, item=self.cable if n % 2 else None)
        self.assertEqual(cost(), one)


class CapexTests(LinkTests):
    project_type = 'CAPEX'

    # CAPEX has no released BOQ, so nothing there asks for a retired item.
    test_a_retired_item_on_the_released_boq_is_offered = None

    def test_linking_a_received_line_changes_only_the_item(self):
        line = self.line('Cable', 'Mtr', 20, 20)
        self.assert_edited(self.edit(**{f'link_{line.pk}': str(self.cable.pk)}))
        self.assertEqual(self.still(self.cable), (Decimal(20), Decimal(0)))


class ResidentialTests(EditItemsBase):
    project_type = 'Residential'

    def test_the_form_is_free_text_and_a_posted_link_is_not_read(self):
        line = self.line('BOS', 'LOT', 1)
        page = self.client.get(self.edit_url()).content.decode()
        self.assertIn('id="dcEditForm"', page)
        for absent in ('dcl-', 'linkOptions', '_link"', 'materials_shown'):
            self.assertNotIn(absent, page)
        self.assert_edited(self.edit(
            new_line_category_0='BOS', new_line_description_0='1 LOT', new_line_qty_0='1',
            new_line_unit_0='Lot', **{f'link_{line.pk}': str(self.cable.pk)}))
        self.assertEqual(self.item_of(line), (None, '', None))
        self.assertEqual(self.dc.line_items.count(), 2)


class BosTaskTests(BosBase):
    """Q2: naming items leaves a BOS task finished before BOS-B1 alone."""

    def edit(self, dc, **changes):
        lines = list(dc.line_items.order_by('pk'))
        data = {'revision_count': str(dc.revisions.count()),
                'line_ids': ','.join(str(line.pk) for line in lines), 'editable_line_ids': '',
                'dc_number': dc.dc_number, 'dc_date': '2026-12-01', 'reason': REASON}
        for line in lines:
            if not line.item_code:
                data.update({f'line_{line.pk}_description': line.item_description,
                             f'line_{line.pk}_unit': line.unit})
        response = self.client_for(self.scm).post(
            reverse('delivery_challan_edit', args=[self.site.project_id, dc.pk]),
            {**data, **changes})
        self.assertEqual(response.url, reverse(
            'delivery_challan_detail', args=[self.site.project_id, dc.pk]))

    def test_a_link_leaves_it_done_and_any_other_edit_does_not(self):
        item = self.lugs()
        dc = self.challan('DC-1', ('Copper lug', 'Nos', '5'))
        self.receive(dc, '5')
        line = dc.line_items.get()
        Task.objects.filter(pk=self.task().pk).update(status=Task.DONE)
        receipts = list(GoodsReceiptLine.objects.values())
        self.edit(dc, **{f'line_{line.pk}_link': str(item.pk)})
        self.assertEqual(self.task().status, Task.DONE)
        self.assertEqual(list(GoodsReceiptLine.objects.values()), receipts)
        self.edit(dc, notes='Second truck')
        self.assertEqual(self.task().status, Task.IN_PROGRESS)


class OldReceiptPageTests(StalePageBase):
    """E9: a receipt page opened before a line edit, on both forms."""

    def edit_line(self, line, **values):
        """A line edit as it leaves the database, with its revision."""
        from .dc_edit import challan_snapshot, lines_for_edit
        before = challan_snapshot(self.dc, lines_for_edit(self.dc))
        DCLineItem.objects.filter(pk=line.pk).update(**values)
        DeliveryChallanRevision.objects.create(
            challan=self.dc, revision_no=self.dc.revisions.count() + 1, revised_by=self.admin,
            reason=REASON, before=before,
            after=challan_snapshot(self.dc, lines_for_edit(self.dc)))

    def test_each_line_change_is_refused_and_named(self):
        name = self.admin.user.get_full_name() or self.admin.user.username
        for profile, closing in ((self.se, 'The GRN was not recorded.'),
                                 (self.scm, 'The GRN was not changed.')):
            for values, text in (
                    ({'item_code': 'OPX-059'}, 'item none → OPX-059'),
                    ({'accb_config_key': 'A|IN:|OUT:'}, 'ACCB configuration of OPX-059 changed'),
                    ({'ordered_quantity': 12}, 'ordered 10 → 12'),
                    ({'unit': 'Set'}, 'unit Nos → Set'),
                    ({'item_description': 'Panel'}, 'name Panel 540Wp → Panel')):
                with self.subTest(profile.role, text=text):
                    page = self.open(profile)
                    page[self.field('received_qty', self.panels)] = '9'
                    page[self.field('received_qty', self.inverter)] = '1'
                    self.edit_line(self.panels, **values)
                    before = self.state()
                    self.panels.refresh_from_db()
                    self.assert_changed(
                        self.save(profile, page, photo=True),
                        f'Solar Modules — {self.panels.item_description}: {text}, changed by '
                        f'{name} (challan edit).', closing=closing)
                    self.assertEqual(self.state(), before)
                    # Typed figures come back, on the changed line and on the other one.
                    shown = self.open(profile)
                    self.assertEqual((shown[self.field('received_qty', self.panels)],
                                      shown[self.field('received_qty', self.inverter)]), ('9', '1'))
            DCLineItem.objects.filter(pk=self.panels.pk).update(
                item_code='', accb_config_key=None, ordered_quantity=10, unit='Nos',
                item_description='Panel 540Wp')

    def test_the_page_that_comes_back_saves(self):
        page = self.open(self.se)
        page[self.field('received_qty', self.panels)] = '9'
        self.edit_line(self.panels, item_code='OPX-059')
        self.save(self.se, page, photo=True)
        response = self.save(self.se, self.open(self.se), photo=True)
        self.assertTrue(self.messages_of(response)[-1].startswith('GRN confirmed.'))

    def test_a_page_without_the_line_figures_is_refused(self):
        page = self.open(self.se)
        page[self.field('received_qty', self.panels)] = '9'
        del page[self.field('seen_line', self.panels)]
        self.assert_changed(self.save(self.se, page, photo=True))

    def test_the_template_and_the_helper_write_the_same_text(self):
        DCLineItem.objects.filter(pk=self.panels.pk).update(
            item_description='1.1kV "A" <b> & é', item_code='OPX-273', accb_config_key='T|IN:a|OUT:b')
        self.panels.refresh_from_db()
        self.assertEqual(self.open(self.se)[self.field('seen_line', self.panels)].replace('\r\n', '\n'),
                         grn_damage.seen_line_text(self.panels))
