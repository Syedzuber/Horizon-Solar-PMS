"""
DW-15 — 150A and 225A added to the ACCB switchgear list.

WHY THIS FILE EXISTS
--------------------
The design team asked (7 Dec 2026) for 150A and 225A on every ACCB dropdown, worded as the
125A MCCB option with only the rating changed. Zuber's proposed ruling DW-R23, pinned here:

  * The fixed list goes from 11 to 13 options, the same on every I/C and O/G feeder:
    150A between 125A and 200A, 225A between 200A and 250A.
  * Nothing else moves: the other 11 texts, the description format, SPD per O/G feeder,
    the SCM grouping key, the 1-20 feeder limit and every saved ACCB.

The two options are inserted mid-list. That is safe only because nothing identifies an
option by its position (a stored feeder, a posted value and the key all name the
(breaker, rating) pair); the last test class proves a saved ACCB reads back unchanged.

The ordinary list, wording and grouping rules stay proven in tests_accb_config and
tests_dw2b_reviewer_accb; this file covers only what DW-15 adds.

RUNNER: seeds catalogue codes in setUp (ACCBBase), so it runs with migrations disabled —
`manage.py test projects --settings=solarpms.test_settings`.
"""
import json
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase
from django.urls import reverse

from .accb import ACCB_SWITCHGEAR, accb_config_key, accb_description, validate_accb_config
from .design_views import aggregate_group_boq
from .models import ACCBConfig, BOQ, BOQCorrection, BOQItem, DESIGN_IN_DESIGN
from .tests_accb_config import ACCBBase, cfg
from .tests_dw2b_reviewer_accb import ReviewerACCBBase

#: The 125A wording with only the rating changed (DW-R23), written out by hand.
TEXT_150 = ('150A, 4P, 36kA, MCCB with S/C & O/L TM Based Extended Rotary Handle + '
            'Spreader Terminals')
TEXT_225 = ('225A, 4P, 36kA, MCCB with S/C & O/L TM Based Extended Rotary Handle + '
            'Spreader Terminals')

#: The dropdown's 13 values, in order — what both the designer and QC see.
CODES_IN_ORDER = ['MCB-25', 'MCB-30', 'MCB-40', 'MCB-63', 'MCCB-100', 'MCCB-125', 'MCCB-150',
                  'MCCB-200', 'MCCB-225', 'MCCB-250', 'MCCB-320', 'MCCB-400', 'MCCB-630']

#: Both new options on both sides, entered out of rating order on purpose.
NEW_BOTH_SIDES = cfg('Type-2', [('MCCB', 150), ('MCCB', 225), ('MCCB', 125)],
                     [('MCCB', 150, True), ('MCCB', 225, False), ('MCCB', 200, True)])
#: Its exact line text: each side sorted by rating, high to low.
NEW_BOTH_SIDES_TEXT = (
    'ACCB Type-2, 4P 415V. I/C Feeder 3 Nos.: '
    '1 x 225A, 4P, 36kA, MCCB with S/C & O/L TM Based Extended Rotary Handle + Spreader '
    'Terminals; '
    '1 x 150A, 4P, 36kA, MCCB with S/C & O/L TM Based Extended Rotary Handle + Spreader '
    'Terminals; '
    '1 x 125A, 4P, 36kA, MCCB with S/C & O/L TM Based Extended Rotary Handle + Spreader '
    'Terminals. '
    'O/G Feeder 3 Nos.: '
    '1 x 225A, 4P, 36kA, MCCB with S/C & O/L TM Based Extended Rotary Handle + Spreader '
    'Terminals, without SPD; '
    '1 x 200A, 4P, 36kA, MCCB with S/C & O/L TM Based Extended Rotary Handle + Spreader '
    'Terminals, with SPD; '
    '1 x 150A, 4P, 36kA, MCCB with S/C & O/L TM Based Extended Rotary Handle + Spreader '
    'Terminals, with SPD.')
NEW_BOTH_SIDES_KEY = 'Type-2|IN:MCCB-225,MCCB-150,MCCB-125|OUT:MCCB-225,MCCB-200+SPD,MCCB-150+SPD'

#: Ratings DW-R23 does NOT add: the new ratings on the wrong breaker, and a near miss.
REFUSED_CODES = ('MCB-150', 'MCB-225', 'MCCB-160')


def _dropdown_codes(html):
    """The switchgear <option> values the page draws, in page order (blank one excluded)."""
    codes = []
    for chunk in html.split('<option value="')[1:]:
        value = chunk.split('"', 1)[0]
        if value.startswith(('MCB-', 'MCCB-')):
            codes.append(value)
    return codes


def _accb_data(html):
    return json.loads(html.split('id="accbData" type="application/json">', 1)[1]
                      .split('</script>', 1)[0])


# ===========================================================================
# The list: exactly 13, in order, the new two worded as 125A
# ===========================================================================

class ListTests(SimpleTestCase):

    def test_the_list_is_these_13_in_this_order(self):
        # tests_accb_config.RULING_SWITCHGEAR spells out all 13 texts; this pins the order
        # and the two new texts on their own.
        self.assertEqual([f'{b}-{r}' for b, r, _t in ACCB_SWITCHGEAR], CODES_IN_ORDER)
        texts = {(b, r): t for b, r, t in ACCB_SWITCHGEAR}
        self.assertEqual(texts[('MCCB', 150)], TEXT_150)
        self.assertEqual(texts[('MCCB', 225)], TEXT_225)
        # Only the rating differs from the 125A option.
        self.assertEqual(texts[('MCCB', 125)].replace('125A', '150A'), TEXT_150)
        self.assertEqual(texts[('MCCB', 125)].replace('125A', '225A'), TEXT_225)

    def test_the_description_is_word_for_word_sorted_high_to_low(self):
        self.assertEqual(accb_description(NEW_BOTH_SIDES), NEW_BOTH_SIDES_TEXT)
        self.assertEqual(accb_config_key(NEW_BOTH_SIDES), NEW_BOTH_SIDES_KEY)

    def test_the_new_ratings_on_the_wrong_breaker_and_160A_are_refused(self):
        for code in REFUSED_CODES:
            for side in ('in', 'out'):
                with self.subTest(code=code, side=side):
                    in_options = [code] if side == 'in' else ['MCCB-150']
                    out_options = [code] if side == 'out' else ['MCCB-225']
                    with self.assertRaises(ValidationError) as caught:
                        validate_accb_config('Type-1', in_options, out_options, ['0'])
                    label = 'I/C' if side == 'in' else 'O/G'
                    self.assertEqual(caught.exception.messages,
                                     [f'{label} feeder 1: choose the switchgear from the list.'])


# ===========================================================================
# The designer's configurator
# ===========================================================================

class DesignerTests(ACCBBase):

    def setUp(self):
        super().setUp()
        self._login(self.designer)

    def test_both_dropdowns_offer_the_13_options_in_order(self):
        response = self.client.get(reverse('opex_boq_entry',
                                           kwargs={'project_id': self.site.project_id}))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertEqual([o['code'] for o in _accb_data(html)['switchgear']], CODES_IN_ORDER)
        # One <select> template serves both sides (Alpine repeats it per feeder).
        self.assertEqual(_dropdown_codes(html), CODES_IN_ORDER)

    def test_150A_and_225A_save_on_an_ic_and_an_og_feeder(self):
        self._accb_post('add', NEW_BOTH_SIDES)
        [line] = self._accb_lines()
        self.assertEqual(line.description, NEW_BOTH_SIDES_TEXT)
        self.assertEqual(line.boq_quantity, Decimal('1'))
        self.assertEqual(line.accb_config.as_config(), NEW_BOTH_SIDES)
        self.assertEqual(line.accb_config.config_key, NEW_BOTH_SIDES_KEY)
        # And it reads back into the card by code, not as a legacy ACCB.
        response = self.client.get(reverse('opex_boq_entry',
                                           kwargs={'project_id': self.site.project_id}))
        card = _accb_data(response.content.decode())['accbs'][0]
        self.assertFalse(card['legacy'])
        self.assertEqual(card['in'], [{'option': 'MCCB-150'}, {'option': 'MCCB-225'},
                                      {'option': 'MCCB-125'}])
        self.assertEqual(card['out'], [{'option': 'MCCB-150', 'spd': True},
                                       {'option': 'MCCB-225', 'spd': False},
                                       {'option': 'MCCB-200', 'spd': True}])

    def test_refused_codes_save_nothing(self):
        for code in REFUSED_CODES:
            with self.subTest(code=code):
                data = {'action': 'add', 'accb_type': 'Type-1', 'in_option': [code],
                        'out_option': [code], 'out_spd': ['1']}
                self.client.post(reverse('opex_boq_accb',
                                         kwargs={'project_id': self.site.project_id}), data)
                self.assertFalse(ACCBConfig.objects.exists())
                self.assertFalse(BOQItem.objects.filter(boq__project=self.site).exists())


# ===========================================================================
# QC's pop-up on the correction screen
# ===========================================================================

class ReviewerTests(ReviewerACCBBase):

    def test_the_pop_up_offers_the_same_13_options(self):
        self._login(self.qc)
        html = self.client.get(self.url).content.decode()
        self.assertEqual([o['code'] for o in _accb_data(html)['switchgear']], CODES_IN_ORDER)
        self.assertEqual(_dropdown_codes(html), CODES_IN_ORDER)

    def test_qc_saves_150A_and_225A_on_an_ic_and_an_og_feeder(self):
        # Edit: ACCB 1 (EX_TYPE2) becomes the new setup. Add: a second one the same.
        self._post(self.qc, 'save', NEW_BOTH_SIDES, accb=self.accb)
        self._post(self.qc, 'add', NEW_BOTH_SIDES)
        accbs = list(ACCBConfig.objects.select_related('boq_item').order_by('number'))
        self.assertEqual([a.number for a in accbs], [1, 2])
        for accb in accbs:
            with self.subTest(number=accb.number):
                self.assertEqual(accb.boq_item.description, NEW_BOTH_SIDES_TEXT)
                self.assertEqual(accb.as_config(), NEW_BOTH_SIDES)
                self.assertEqual(accb.config_key, NEW_BOTH_SIDES_KEY)
        self.assertEqual(BOQCorrection.objects.count(), 2)

    def test_refused_codes_save_nothing(self):
        before = (self.accb.config_key, BOQItem.objects.get(pk=self.accb.boq_item_id).description)
        for code in REFUSED_CODES:
            with self.subTest(code=code):
                data = {'accb_type': 'Type-1', 'in_option': [code], 'out_option': [code],
                        'out_spd': ['1']}
                self._post(self.qc, 'add', extra=data)
                self._post(self.qc, 'save', accb=self.accb, extra=data)
        self.assertEqual(ACCBConfig.objects.count(), 1)
        self.accb.refresh_from_db()
        self.assertEqual((self.accb.config_key,
                          BOQItem.objects.get(pk=self.accb.boq_item_id).description), before)
        self.assertFalse(BOQCorrection.objects.exists())


# ===========================================================================
# SCM grouping
# ===========================================================================

class SCMGroupingTests(ACCBBase):

    def setUp(self):
        super().setUp()
        self.site_b, _ = self._opex_site('AC-B', status=DESIGN_IN_DESIGN)
        self.ids = [self.site.pk, self.site_b.pk]

    def test_the_same_225A_setup_on_two_sites_is_one_row_of_2(self):
        setup = cfg('Type-1', [('MCCB', 225)], [('MCCB', 225, True)])
        self._seed_accb(setup, site=self.site)
        self._seed_accb(setup, site=self.site_b)
        rows = aggregate_group_boq(self.ids)['accb_lines']
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['config_key'], rows[0]['total_quantity'], rows[0]['site_count']),
                         ('Type-1|IN:MCCB-225|OUT:MCCB-225+SPD', Decimal('2'), 2))

    def test_225A_and_250A_are_two_rows(self):
        self._seed_accb(cfg('Type-1', [('MCCB', 225)], [('MCCB', 225, True)]), site=self.site)
        self._seed_accb(cfg('Type-1', [('MCCB', 250)], [('MCCB', 250, True)]), site=self.site_b)
        rows = {row['config_key']: row['total_quantity']
                for row in aggregate_group_boq(self.ids)['accb_lines']}
        self.assertEqual(rows, {'Type-1|IN:MCCB-225|OUT:MCCB-225+SPD': Decimal('1'),
                                'Type-1|IN:MCCB-250|OUT:MCCB-250+SPD': Decimal('1')})


# ===========================================================================
# An ACCB saved before DW-15 reads back exactly as it was
# ===========================================================================

#: ACCBs as the 11-option list saved them: configuration, the line text and key that were
#: stored, written out by hand. The middle one sits on both sides of each insertion point.
BEFORE_DW15 = [
    (cfg('Type-2', [('MCCB', 100), ('MCB', 63)], [('MCCB', 200, True)]),
     'ACCB Type-2, 4P 415V. I/C Feeder 2 Nos.: 1 x 100A, 4P, 36kA, MCCB with S/C & O/L TM '
     'Based Extended Rotary Handle + Spreader Terminals; 1 x 63A, 4P, MCB. O/G Feeder 1 No.: '
     '1 x 200A, 4P, 36kA, MCCB with S/C & O/L TM Based Extended Rotary Handle + Spreader '
     'Terminals, with SPD.',
     'Type-2|IN:MCCB-100,MCB-63|OUT:MCCB-200+SPD'),
    (cfg('Type-1', [('MCCB', 125), ('MCCB', 250)], [('MCCB', 200, False), ('MCCB', 250, True)]),
     'ACCB Type-1, 4P 415V. I/C Feeder 2 Nos.: 1 x 250A, 4P, 36kA, MCCB with S/C & O/L TM '
     'Based Extended Rotary Handle + Spreader Terminals; 1 x 125A, 4P, 36kA, MCCB with S/C & '
     'O/L TM Based Extended Rotary Handle + Spreader Terminals. O/G Feeder 2 Nos.: 1 x 250A, '
     '4P, 36kA, MCCB with S/C & O/L TM Based Extended Rotary Handle + Spreader Terminals, '
     'with SPD; 1 x 200A, 4P, 36kA, MCCB with S/C & O/L TM Based Extended Rotary Handle + '
     'Spreader Terminals, without SPD.',
     'Type-1|IN:MCCB-250,MCCB-125|OUT:MCCB-250+SPD,MCCB-200'),
    (cfg('Type-1', [('MCB', 40), ('MCB', 25), ('MCB', 40)],
         [('MCCB', 125, True), ('MCCB', 125, False)]),
     'ACCB Type-1, 4P 415V. I/C Feeder 3 Nos.: 2 x 40A, 4P, MCB; 1 x 25A, 4P, MCB. O/G Feeder '
     '2 Nos.: 1 x 125A, 4P, 36kA, MCCB with S/C & O/L TM Based Extended Rotary Handle + '
     'Spreader Terminals, with SPD; 1 x 125A, 4P, 36kA, MCCB with S/C & O/L TM Based Extended '
     'Rotary Handle + Spreader Terminals, without SPD.',
     'Type-1|IN:MCB-40,MCB-40,MCB-25|OUT:MCCB-125+SPD,MCCB-125'),
]


class SavedBeforeTests(ACCBBase):

    def _seed_stored(self, config, text, key):
        """A row written straight to the database, as the 11-option list stored it — not
        through today's helper, so nothing of DW-15 touches what was saved."""
        boq = self._boq()
        line = BOQItem.objects.create(
            boq=boq, item_master=self.accb_master, serial_no=273, category='ACCB',
            description=text, uom='Nos', boq_quantity=Decimal('1'), is_standard_item=True)
        number = boq.next_accb_number
        BOQ.objects.filter(pk=boq.pk).update(next_accb_number=number + 1)
        return ACCBConfig.objects.create(
            boq=boq, boq_item=line, number=number, accb_type=config['type'],
            has_spd=any(f['spd'] for f in config['out']),
            feeders={'in': config['in'], 'out': config['out']}, config_key=key)

    def test_a_saved_accb_gives_the_same_description_and_key(self):
        for config, text, key in BEFORE_DW15:
            with self.subTest(key=key):
                accb = self._seed_stored(config, text, key)
                stored = accb.as_config()
                self.assertEqual(accb_description(stored), text)
                self.assertEqual(accb_config_key(stored), key)

    def test_a_saved_accb_opens_with_its_switchgear_unchanged(self):
        for config, text, key in BEFORE_DW15:
            self._seed_stored(config, text, key)
        self._login(self.designer)
        response = self.client.get(reverse('opex_boq_entry',
                                           kwargs={'project_id': self.site.project_id}))
        cards = _accb_data(response.content.decode())['accbs']
        self.assertEqual(len(cards), len(BEFORE_DW15))
        for card, (config, text, _key) in zip(cards, BEFORE_DW15):
            with self.subTest(number=card['number']):
                self.assertFalse(card['legacy'])
                self.assertEqual(card['description'], text)
                self.assertEqual([f['option'] for f in card['in']],
                                 [f'{f["breaker"]}-{f["rating"]}' for f in config['in']])
                self.assertEqual([(f['option'], f['spd']) for f in card['out']],
                                 [(f'{f["breaker"]}-{f["rating"]}', f['spd'])
                                  for f in config['out']])
