"""BOS-B3 — the Site Engineer's receipt form asks "Is anything damaged, short or missing?"

Rulings R1-R13 and the pre-flight answers Q1-Q6. The server's rules are
views._apply_receipt_answer; the page is partials/_grn_receipt_lines.html. Every post here
names its own answer and ticks: tests_grn_damage.with_receipt_answer works them out for the
other modules, and would hide the mistakes these tests are about.

Run with:
    python manage.py test projects.tests_grn_receipt_question --settings=solarpms.test_settings
"""
import re
from datetime import date
from decimal import Decimal

from django.urls import reverse

from . import grn_damage
from .goods_receipts import NOTHING_TO_RECORD, RECEIPT_PHOTO_REQUIRED
from .grn_damage import RECEIPTS_CHANGED
from .models import (
    DCLineDamagePhoto, DCLineItem, DeliveryChallan, GoodsReceipt, GoodsReceiptLine, Issue,
)
from .tests_grn_damage import GrnDamageBase, grn_photo, jpg

ASK = 'Is anything damaged, short or missing?'
NO_ANSWER = 'Answer the question first: is anything damaged, short or missing?'
NO_TICK = ('You answered Yes. Tick each item that is damaged, short or missing, or answer No.')
CLOSING = 'The GRN was not recorded.'


class QuestionBase(GrnDamageBase):
    """GrnDamageBase's challan (10 panels, 2 inverters) plus 12.50 m of a coded cable."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.cable = DCLineItem.objects.create(
            challan=cls.dc, boq_category='BOS', item_description='4Sqmm*Cu',
            item_code='OPX-101', ordered_quantity=Decimal('12.50'), unit='Meter')

    def page_fields(self):
        """What a page opened now posts before the engineer touches it."""
        data = {}
        for item in DCLineItem.objects.filter(challan=self.dc):
            recorded = item.received_quantity is not None
            data.update({
                f'received_qty_{item.pk}': str(item.received_quantity) if recorded else '',
                f'damaged_qty_{item.pk}': str(item.damaged_quantity) if recorded else '',
                f'grn_notes_{item.pk}': item.grn_notes,
                f'seen_received_{item.pk}': str(item.received_quantity) if recorded else '',
                f'seen_damaged_{item.pk}': str(item.damaged_quantity),
                f'seen_notes_{item.pk}': item.grn_notes,
                f'seen_line_{item.pk}': grn_damage.seen_line_text(item)})
        return data

    def typed(self, item, received=None, damaged=None, note=None, tick=True, away=False):
        data = {}
        for name, value in (('received_qty', received), ('damaged_qty', damaged),
                            ('grn_notes', note)):
            if value is not None:
                data[f'{name}_{item.pk}'] = value
        if tick:
            data[f'problem_{item.pk}'] = '1'
        if away:
            data[f'not_arrived_{item.pk}'] = '1'
        return data

    def send(self, answer, *lines, page=None, photo=True, **extra):
        data = {**(self.page_fields() if page is None else page)}
        for line in lines:
            data.update(line)
        if answer is not None:
            data['receipt_problem'] = answer
        if photo:
            data.update(receipt_doc_1=grn_photo(), receipt_doc_type_1='delivery_photo')
        data.update(extra)
        self.login(self.se)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse('confirm_grn', args=[self.site.project_id, self.dc.pk]), data)

    def figures(self):
        return {item.pk: (item.received_quantity, item.damaged_quantity)
                for item in DCLineItem.objects.filter(challan=self.dc)}

    def status(self):
        return DeliveryChallan.objects.get(pk=self.dc.pk).status

    def html(self, profile=None, login=True):
        if login:
            self.login(profile or self.se)
        response = self.client.get(
            reverse('delivery_challan_detail', args=[self.site.project_id, self.dc.pk]))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def tag(self, page, name):
        found = re.findall(rf'<input[^>]*name="{name}"[^>]*>', page)
        self.assertEqual(len(found), 1, name)
        return found[0]

    def assert_refused(self, response, *messages):
        """Refused with exactly `messages`, nothing written and nothing uploaded."""
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.messages_of(response)[-len(messages) - 1:], [*messages, CLOSING])
        self.assertEqual(GoodsReceipt.objects.count(), 0)
        self.assertEqual(set(self.figures().values()), {(None, 0)})
        self.assertEqual(self.status(), DeliveryChallan.EXPECTED)
        self.assertEqual(self.uploads(), [])


class NoTests(QuestionBase):

    def test_no_records_every_line_in_full(self):
        response = self.send('no')
        self.assertEqual(self.figures(), {self.panels.pk: (Decimal('10'), 0),
                                          self.inverter.pk: (Decimal('2'), 0),
                                          self.cable.pk: (Decimal('12.50'), 0)})
        self.assertEqual(self.status(), DeliveryChallan.RECEIVED)
        self.assertTrue(self.messages_of(response)[-1].startswith(
            'GRN confirmed. DC status: Received.'))
        self.refresh(self.cable)
        self.assertEqual((self.cable.condition, self.cable.grn_confirmed_by,
                          self.cable.grn_date, self.cable.grn_notes),
                         (DCLineItem.GOOD, self.se, date.today(), ''))
        self.assertFalse(Issue.objects.exists())

    def test_no_with_forty_lines(self):
        DCLineItem.objects.bulk_create([
            DCLineItem(challan=self.dc, boq_category='BOS', item_description=f'Item {n}',
                       item_code=f'OPX-{n}', ordered_quantity=Decimal(n) + Decimal('0.25'),
                       unit='Nos') for n in range(1, 38)])
        self.send('no')
        lines = DCLineItem.objects.filter(challan=self.dc)
        self.assertEqual(len(lines), 40)
        self.assertTrue(all(x.received_quantity == x.ordered_quantity for x in lines))
        self.assertEqual(GoodsReceiptLine.objects.count(), 40)
        self.assertEqual(GoodsReceipt.objects.count(), 1)
        self.assertEqual(self.status(), DeliveryChallan.RECEIVED)

    def test_no_on_a_partly_received_challan_leaves_recorded_lines_alone(self):
        self.send('yes', self.typed(self.panels, '6', '0', 'four to come'),
                  self.typed(self.cable, away=True))
        before = DCLineItem.objects.filter(pk__in=[self.panels.pk, self.inverter.pk])
        kept = list(before.order_by('pk').values())
        self.send('no')
        self.assertEqual(list(before.order_by('pk').values()), kept)
        self.assertEqual(self.figures()[self.cable.pk], (Decimal('12.50'), 0))
        self.assertEqual([x.dc_line_id for x in GoodsReceipt.objects.last().lines.all()],
                         [self.cable.pk])
        self.assertEqual(self.status(), DeliveryChallan.PARTIALLY_RECEIVED)

    def test_no_still_needs_a_photo(self):
        response = self.send('no', photo=False)
        self.assertEqual(self.messages_of(response)[-1], CLOSING)
        self.assertTrue(any('at least one photo' in m for m in self.messages_of(response)))
        self.assertEqual(GoodsReceipt.objects.count(), 0)

    def test_a_damage_photo_with_no_is_refused(self):
        response = self.send('no', **{f'damage_photos_{self.panels.pk}': jpg()})
        self.assert_refused(response, 'Solar Modules — Panel 540Wp: photos were attached, but '
                                      'no units are marked damaged. Enter the damaged '
                                      'quantity, or remove the photos.')


class YesTests(QuestionBase):

    def test_ticked_lines_keep_their_figures_and_the_rest_are_full(self):
        self.send('yes', self.typed(self.panels, '10', '2'),
                  self.typed(self.inverter, away=True),
                  damage_description='Two panels cracked across the glass',
                  **{f'damage_photos_{self.panels.pk}': jpg()}, photo=False)
        self.assertEqual(self.figures(), {self.panels.pk: (Decimal('10'), 2),
                                          self.inverter.pk: (None, 0),
                                          self.cable.pk: (Decimal('12.50'), 0)})
        self.assertEqual(self.status(), DeliveryChallan.PARTIALLY_RECEIVED)
        self.assertEqual(Issue.objects.count(), 1)
        self.assertEqual(DCLineDamagePhoto.objects.get().line, self.panels)

    def test_a_ticked_blank_line_is_named(self):
        self.assert_refused(
            self.send('yes', self.typed(self.cable)),
            '4Sqmm*Cu (OPX-101): enter the total received, or tick "Not arrived yet". '
            'Enter 0 if it never came.')

    def test_zero_means_it_did_not_come(self):
        self.send('yes', self.typed(self.inverter, '0'))
        self.assertEqual(self.figures()[self.inverter.pk], (Decimal('0'), 0))
        self.assertEqual(self.status(), DeliveryChallan.REJECTED)

    def test_not_arrived_with_a_figure_or_a_note_is_refused(self):
        for typed in ({'received': '1'}, {'received': '0'}, {'damaged': '1'},
                      {'note': 'on Monday'}):
            with self.subTest(typed=typed):
                self.assert_refused(
                    self.send('yes', self.typed(self.inverter, away=True, **typed)),
                    'Inverter 5kW: "Not arrived yet" is ticked, but a figure or note is '
                    'entered too. Clear them, or untick "Not arrived yet".')

    def test_every_line_not_arrived_records_nothing(self):
        response = self.send('yes', *(self.typed(x, away=True)
                                      for x in (self.panels, self.inverter, self.cable)),
                             photo=False)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(GoodsReceipt.objects.count(), 0)
        self.assertEqual(self.status(), DeliveryChallan.EXPECTED)

    def test_ticked_but_nothing_wrong_is_refused_unless_a_note_says_what(self):
        self.assert_refused(
            self.send('yes', self.typed(self.cable, '12.5', '0')),
            '4Sqmm*Cu (OPX-101): it is ticked, but the figures say it all arrived in good '
            'condition. Say what is wrong, or untick it.')
        self.send('yes', self.typed(self.cable, '12.5', '0', 'wrong colour'))
        self.refresh(self.cable)
        self.assertEqual((self.cable.received_quantity, self.cable.grn_notes),
                         (Decimal('12.50'), 'wrong colour'))

    def test_more_than_ordered_is_taken_from_a_ticked_line(self):
        self.send('yes', self.typed(self.panels, '11'))
        self.assertEqual(self.figures()[self.panels.pk], (Decimal('11'), 0))


class CraftedPostTests(QuestionBase):
    """R6: the server decides."""

    def test_no_answer_or_an_unknown_one(self):
        for answer in (None, '', 'maybe'):
            with self.subTest(answer=answer):
                self.assert_refused(self.send(answer), NO_ANSWER)

    def test_yes_without_a_tick(self):
        self.assert_refused(self.send('yes'), NO_TICK)

    def test_yes_with_a_tick_only_on_a_line_of_another_challan(self):
        self.assert_refused(self.send('yes', problem_999999='1'), NO_TICK)

    def test_no_with_a_tick(self):
        self.assert_refused(
            self.send('no', self.typed(self.inverter)),
            'Inverter 5kW: it is ticked as a problem, but you answered No. Answer Yes, or '
            'untick it.')

    def test_an_unticked_line_with_other_figures(self):
        refusal = ('4Sqmm*Cu (OPX-101): something is entered for it, but it is not ticked as '
                   'a problem. Answer Yes and tick it, or clear what is entered.')
        for typed in ({'received': '12.49'}, {'received': '0'}, {'received': '13'},
                      {'damaged': '1'}, {'received': '12.5', 'damaged': '1'},
                      {'note': 'torn'}, {'received': '12.50', 'note': 'torn'}, {'away': True}):
            with self.subTest(typed=typed):
                line = self.typed(self.cable, tick=False, **typed)
                self.assert_refused(self.send('no', line), refusal)
                self.assert_refused(
                    self.send('yes', self.typed(self.inverter, '1'), line), refusal)

    def test_an_unticked_line_may_say_the_full_quantity_in_any_form(self):
        for text in ('12.5', '12.50', '12.500'):
            with self.subTest(text=text):
                DCLineItem.objects.filter(challan=self.dc).update(received_quantity=None)
                DeliveryChallan.objects.filter(pk=self.dc.pk).update(status='Expected')
                self.send('no', self.typed(self.cable, text, '0', tick=False))
                self.assertEqual(self.figures()[self.cable.pk], (Decimal('12.50'), 0))

    def test_three_decimals_are_refused(self):
        response = self.send('yes', self.typed(self.cable, '12.505'))
        self.assertTrue(any('more than 2 decimal places' in m
                            for m in self.messages_of(response)))
        self.assertEqual(GoodsReceipt.objects.count(), 0)

    def test_every_mistake_is_told_at_once(self):
        messages = self.messages_of(self.send(
            'yes', self.typed(self.cable), self.typed(self.inverter, 'two'),
            self.typed(self.panels, '9', tick=False)))
        self.assertTrue(any(m.startswith('Inverter 5kW: received quantity') for m in messages))
        self.assertTrue(any(m.startswith('4Sqmm*Cu (OPX-101): enter the total') for m in messages))
        self.assertTrue(any(m.startswith('Panel 540Wp: something is entered') for m in messages))


class DamagedAboveReceivedTests(QuestionBase):
    """Q4, on both forms."""

    REFUSAL = ('4Sqmm*Cu (OPX-101): 1 damaged is more than the 0.5 received. Damaged is '
               'counted in whole units out of the total received; describe anything smaller '
               'in the note.')

    def test_the_engineer_is_refused(self):
        self.assert_refused(self.send('yes', self.typed(self.cable, '0.5', '1')), self.REFUSAL)

    def test_scm_is_refused(self):
        response = self.override({self.cable: ('0.5', '1', [])}, reason='Counted at site')
        self.assertIn(self.REFUSAL, self.messages_of(response))
        self.assertEqual(self.figures()[self.cable.pk], (None, 0))

    def test_two_of_two_and_a_half_is_fine(self):
        self.send('yes', self.typed(self.cable, '2.5', '2'), photo=False,
                  damage_description='Two metres crushed by the crate',
                  **{f'damage_photos_{self.cable.pk}': jpg()})
        self.assertEqual(self.figures()[self.cable.pk], (Decimal('2.50'), 2))


class RecordedLineTests(QuestionBase):

    def setUp(self):
        super().setUp()
        self.send('yes', self.typed(self.panels, '6'))      # the other two in full

    def test_with_every_line_recorded_there_is_no_question(self):
        page = self.html()
        self.assertNotIn(ASK, page)
        self.assertNotIn('name="receipt_problem"', page)
        self.assertIn('6 of 10 Nos so far', page)
        self.assertRegex(self.tag(page, f'received_qty_{self.panels.pk}'), 'value="6.00"')

    def test_a_short_line_is_raised_without_an_answer(self):
        self.send(None, self.typed(self.panels, '10', tick=False))
        self.assertEqual(self.figures()[self.panels.pk], (Decimal('10'), 0))
        self.assertEqual(self.status(), DeliveryChallan.RECEIVED)

    def test_a_full_line_can_be_corrected_behind_change(self):
        page = self.html()
        self.assertEqual(page.count('data-grn-full-line'), 2)
        self.assertIn('Received 12.50 Meter, good', ' '.join(page.split()))
        self.send(None, self.typed(self.cable, '12', tick=False), photo=False)
        self.assertEqual(self.figures()[self.cable.pk], (Decimal('12'), 0))

    def test_recorded_lines_save_with_either_answer(self):
        for answer in ('no', 'yes'):
            with self.subTest(answer=answer):
                DCLineItem.objects.filter(pk=self.inverter.pk).update(received_quantity=None)
                DCLineItem.objects.filter(pk=self.panels.pk).update(received_quantity=6)
                extra = [self.typed(self.inverter, '1')] if answer == 'yes' else []
                self.send(answer, self.typed(self.panels, '8', tick=False), *extra)
                self.assertEqual(self.figures()[self.panels.pk][0], Decimal('8'))


class StalePageTests(QuestionBase):

    def test_a_line_edited_after_the_page_was_opened(self):
        page = self.page_fields()
        DCLineItem.objects.filter(pk=self.cable.pk).update(ordered_quantity=Decimal('20'))
        response = self.send('no', page=page)
        self.assertIn(RECEIPTS_CHANGED, self.messages_of(response))
        self.assertEqual(self.figures()[self.cable.pk], (None, 0))

    def test_an_unticked_line_recorded_meanwhile_is_still_checked(self):
        # The unticked line's boxes are hidden but in the page, so GRN-S compares it.
        # Read from the page itself: were its box left out, "No" would save the others and
        # never say that this line had changed.
        page = self.html()
        fields = {name: self.value(self.tag(page, name))
                  for name in re.findall(
                      r'name="((?:received_qty|damaged_qty|grn_notes|seen_\w+?)_\d+)"', page)}
        fields.update({k: v for k, v in self.page_fields().items()
                       if k.startswith('seen_line_') and k in fields})
        DCLineItem.objects.filter(pk=self.panels.pk).update(received_quantity=Decimal('4'))
        response = self.send('no', page=fields)
        self.assertIn(RECEIPTS_CHANGED, self.messages_of(response))
        self.assertEqual(self.figures()[self.cable.pk], (None, 0))
        self.assertEqual(self.figures()[self.panels.pk], (Decimal('4'), 0))

    def value(self, tag):
        return re.search(r'value="([^"]*)"', tag, re.S).group(1)

    def test_a_line_added_after_the_page_was_opened_is_not_recorded_and_is_told(self):
        for count, said in ((1, ' 1 item was added to this challan and is not recorded yet.'),
                            (2, ' 2 items were added to this challan and are not recorded yet.')):
            with self.subTest(count=count):
                DCLineItem.objects.filter(challan=self.dc).update(received_quantity=None)
                page = self.page_fields()
                added = [DCLineItem.objects.create(
                    challan=self.dc, boq_category='BOS', item_description=f'New {count}-{n}',
                    ordered_quantity=Decimal('5'), unit='Nos') for n in range(count)]
                response = self.send('no', page=page)
                self.assertTrue(self.messages_of(response)[-1].endswith(said))
                self.refresh(*added)
                self.assertEqual({x.received_quantity for x in added}, {None})
                self.assertEqual(self.status(), DeliveryChallan.PARTIALLY_RECEIVED)
                DCLineItem.objects.filter(pk__in=[x.pk for x in added]).delete()

    def test_nothing_is_said_when_nothing_was_added(self):
        response = self.send('yes', self.typed(self.cable, away=True))
        self.assertNotIn('added to this challan', self.messages_of(response)[-1])


class RefusalKeepsAllTests(QuestionBase):

    def test_the_answer_ticks_figures_and_notes_come_back(self):
        self.send('yes', self.typed(self.panels, '9', '', 'one short'),
                  self.typed(self.cable, away=True), photo=False)
        page = self.html(login=False)
        self.assertIn(' checked', self.tag(page, 'receipt_problem" value="yes'))
        self.assertNotIn(' checked', self.tag(page, 'receipt_problem" value="no'))
        for name, on in ((f'problem_{self.panels.pk}', True), (f'problem_{self.cable.pk}', True),
                         (f'not_arrived_{self.cable.pk}', True),
                         (f'not_arrived_{self.panels.pk}', False),
                         (f'problem_{self.inverter.pk}', False)):
            with self.subTest(name=name):
                self.assertEqual(' checked' in self.tag(page, name), on)
        self.assertIn('value="9"', self.tag(page, f'received_qty_{self.panels.pk}'))
        self.assertIn('value="one short"', self.tag(page, f'grn_notes_{self.panels.pk}'))
        self.assertIn('value=""', self.tag(page, f'received_qty_{self.inverter.pk}'))

    def test_a_figure_its_answer_would_hide_is_shown(self):
        self.send('no', self.typed(self.cable, '3', tick=False))
        page = self.html(login=False)
        self.assertEqual(page.count('py-2 grn-show"'), 1)
        self.assertRegex(page, rf'grn-show" data-grn-new-line>\s*<input[^>]*problem_{self.cable.pk}"')

    def test_a_refused_change_to_a_full_line_is_drawn_open(self):
        self.send('yes', self.typed(self.panels, '6'))
        self.send(None, self.typed(self.cable, 'x', tick=False))
        page = self.html(login=False)
        self.assertEqual(len(re.findall(r'data-grn-full-line open>', page)), 1)
        self.assertEqual(page.count('data-grn-full-line'), 2)


class PageTests(QuestionBase):

    def test_the_question_comes_with_no_answer_chosen(self):
        page = self.html()
        self.assertEqual(page.count(ASK), 1)
        self.assertEqual(page.count('name="receipt_problem"'), 2)
        self.assertNotIn(' checked', self.tag(page, 'receipt_problem" value="no'))
        self.assertNotIn(' checked', self.tag(page, 'receipt_problem" value="yes'))
        self.assertEqual(page.count('Coming later? Choose Not arrived yet. Never came? '
                                    'Enter 0.'), 3)
        self.assertIn('Received 12.50 Meter, good', page)

    def test_scm_is_not_asked(self):
        page = self.html(self.scm)
        for text in (ASK, 'receipt_problem', 'name="problem_', 'name="not_arrived_'):
            with self.subTest(text=text):
                self.assertNotIn(text, page)

    def test_every_figure_box_is_plain_on_both_forms(self):
        for profile in (self.se, self.scm):
            page = self.html(profile)
            with self.subTest(role=profile.role):
                self.assertNotIn('type="number"', page)
                self.assertIn('inputmode="decimal"', self.tag(page, f'received_qty_{self.cable.pk}'))
                self.assertIn('inputmode="numeric"', self.tag(page, f'damaged_qty_{self.cable.pk}'))

    def test_the_code_shows_on_the_table_both_forms_and_the_receipt_history(self):
        code = '<span class="text-muted">(OPX-101)</span>'
        self.assertEqual(self.html(self.se).count(code), 2)      # the table, the form
        self.assertEqual(self.html(self.scm).count(code), 2)
        self.assertEqual(self.html(self.pm).count(code), 1)
        self.send('no')
        self.assertEqual(self.html(self.pm).count(code), 2)      # and its receipt line

    def test_no_template_comment_leaks(self):
        self.assertNotIn('BOS-B3 —', self.html())


class NoneCameTests(QuestionBase):
    """BOS-B3b — a third answer, on a later receipt only; BOS-B3c — that receipt's words."""

    LATER_ASK = 'What about the remaining items?'
    ALL = 'All came in good condition'
    SOME = 'Some came, or something is wrong'
    NONE = 'None came'
    NOT_OFFERED = ('"None came" can be chosen only when some items are already recorded and '
                   'others are still to come.')

    def first_receipt(self):
        """6 of 10 panels recorded; the inverters and the cable still to come."""
        self.send('yes', self.typed(self.panels, '6'), self.typed(self.inverter, away=True),
                  self.typed(self.cable, away=True))
        self.assertEqual(self.figures(), {self.panels.pk: (Decimal('6'), 0),
                                          self.inverter.pk: (None, 0), self.cable.pk: (None, 0)})

    def rows(self):
        return list(DCLineItem.objects.filter(challan=self.dc).order_by('pk').values())

    def assert_not_saved(self, response, *messages):
        self.assertEqual(self.messages_of(response)[-len(messages):], list(messages))
        self.assertEqual(GoodsReceipt.objects.count(), 1)

    def test_only_the_recorded_change_is_saved(self):
        self.first_receipt()
        others = [r for r in self.rows() if r['id'] != self.panels.pk]
        self.send('none', self.typed(self.panels, '10', tick=False))
        self.assertEqual(self.figures()[self.panels.pk], (Decimal('10'), 0))
        self.assertEqual([r for r in self.rows() if r['id'] != self.panels.pk], others)
        self.assertEqual([x.dc_line_id for x in GoodsReceipt.objects.last().lines.all()],
                         [self.panels.pk])
        self.assertEqual(self.status(), DeliveryChallan.PARTIALLY_RECEIVED)

    def test_nothing_changed_is_nothing_to_record(self):
        self.first_receipt()
        before = self.rows()
        self.assert_not_saved(self.send('none', photo=False), NOTHING_TO_RECORD)
        self.assertEqual(self.rows(), before)

    def test_a_raise_still_needs_a_photo_and_damage_its_own(self):
        self.first_receipt()
        before = self.rows()
        response = self.send('none', self.typed(self.panels, '10', tick=False), photo=False)
        self.assert_not_saved(response, RECEIPT_PHOTO_REQUIRED, CLOSING)
        response = self.send('none', self.typed(self.panels, '10', '1', tick=False),
                             damage_description='One panel cracked across the glass')
        self.assert_not_saved(response, 'Solar Modules — Panel 540Wp: 1 damaged — attach at '
                                        'least one photo of the damage.', CLOSING)
        self.assertEqual(self.rows(), before)

    def test_a_figure_or_a_tick_on_a_remaining_line_is_refused(self):
        self.first_receipt()
        before = self.rows()
        refusal = ('4Sqmm*Cu (OPX-101): something is entered or ticked for it, but you '
                   'answered "None came". Answer "Some came, or something is wrong", or clear '
                   'it.')
        for typed in ({'received': '3'}, {'received': '0'}, {'received': '12.50'},
                      {'damaged': '0'}, {'note': 'on Monday'}, {'tick': True}, {'away': True}):
            with self.subTest(typed=typed):
                response = self.send('none', self.typed(self.panels, '10', tick=False),
                                     self.typed(self.cable, **{'tick': False, **typed}))
                self.assert_not_saved(response, refusal, CLOSING)
                self.assertEqual(self.rows(), before)

    def test_the_answer_is_refused_where_it_is_not_offered(self):
        self.assert_refused(self.send('none'), self.NOT_OFFERED)      # a first receipt
        self.send('yes', self.typed(self.panels, '6'))                # every line recorded
        before = self.rows()
        self.assert_not_saved(self.send('none', self.typed(self.panels, '10', tick=False)),
                              self.NOT_OFFERED, CLOSING)
        self.assertEqual(self.rows(), before)

    def test_the_page_offers_it_on_a_later_receipt_only(self):
        page = self.html()
        self.assertNotIn('value="none"', page)
        self.assertIn('id="grnAsk">' + ASK, page)
        self.assertIn('for="grnAnswerNo">No</label>', page)
        self.assertIn('for="grnAnswerYes">Yes</label>', page)
        for text in (self.LATER_ASK + '</p>', self.ALL, self.SOME, self.NONE + '</label>'):
            self.assertNotIn(text, page)
        self.first_receipt()
        page = self.html()
        self.assertEqual(page.count('name="receipt_problem"'), 3)
        self.assertNotIn(' checked', self.tag(page, 'receipt_problem" value="none'))
        self.assertIn(f'id="grnAsk">{self.LATER_ASK}</p>', page)
        self.assertNotIn(ASK, page)
        labels = re.findall(r'for="grnAnswer\w+">([^<]+)</label>', page)
        self.assertEqual(labels, [self.ALL, self.SOME, self.NONE])
        self.assertIn(f'Choose “{self.SOME}”, tick the', page)
        self.assertIn('Tick each item that did not come or has a problem.', page)
        self.assertIn("submit.textContent = 'Save changes to recorded items';", page)
        self.send('no')                                               # nothing left to ask
        page = self.html()
        self.assertNotIn('name="receipt_problem"', page)
        self.assertNotIn(self.LATER_ASK, page)

    def test_a_later_receipts_refusals_quote_its_own_words(self):
        self.first_receipt()
        entered = self.typed(self.cable, '3', tick=False)
        for answer, lines, refusal in (
                (None, (), 'Answer the question first: what about the remaining items?'),
                ('yes', (), f'You answered "{self.SOME}". Tick each item that is damaged, '
                            f'short or missing, or answer "{self.ALL}".'),
                ('no', (self.typed(self.cable),),
                 f'4Sqmm*Cu (OPX-101): it is ticked as a problem, but you answered '
                 f'"{self.ALL}". Answer "{self.SOME}", or untick it.'),
                ('no', (entered,),
                 f'4Sqmm*Cu (OPX-101): something is entered for it, but it is not ticked as a '
                 f'problem. Answer "{self.SOME}" and tick it, or clear what is entered.')):
            with self.subTest(refusal=refusal):
                self.assert_not_saved(self.send(answer, *lines), refusal, CLOSING)

    def test_an_old_page_is_refused_first(self):
        self.first_receipt()
        page = self.page_fields()
        DCLineItem.objects.filter(pk=self.inverter.pk).update(received_quantity=Decimal('1'))
        response = self.send('none', self.typed(self.panels, '10', tick=False), page=page)
        self.assertIn(RECEIPTS_CHANGED, self.messages_of(response))
        self.assertEqual(self.figures()[self.panels.pk], (Decimal('6'), 0))

    def test_a_refusal_keeps_the_answer_and_the_figure(self):
        self.first_receipt()
        self.send('none', self.typed(self.panels, '10', tick=False), photo=False)
        page = self.html(login=False)
        self.assertIn(' checked', self.tag(page, 'receipt_problem" value="none'))
        self.assertIn('value="10"', self.tag(page, f'received_qty_{self.panels.pk}'))
