"""VND-2 — vendors tagged and branded by BOS sub-category.

What is pinned, by ruling:
  C1/C2  the 14 names, one level under BOS; the data step twice, and its reverse;
  C3     the grouped dropdowns and the indented tick boxes;
  C4/C5  the Residential BOS dropdown: roll-up, nobody lost, each vendor once;
  C6     one label rule for the dropdown, the BOQ page and the snapshot;
  C7     the vendor list filter, and (VND-2b) the Categories column that explains it;
  Q5     a refused save keeps the typed brand rows.

PRODUCTION_VENDORS is the real vendor list of 26 Dec 2026, so "nobody who appears today may
disappear" is checked on the vendors it is about.
"""
import csv
import io
import json
import re
from importlib import import_module
from pathlib import Path
from unittest.mock import patch

from django.apps import apps as django_apps
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models import ProtectedError
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from . import tests_residential_baseline as baseline
from .models import (
    BOQ, BOQItem, BOQItemMaster, BOQRevision, Vendor, VendorBrand, VendorCategory,
)
from .views import _boq_snapshot, _build_vendors_by_category, _vendor_category_parents

DATA_STEP = import_module('projects.migrations.0182_vnd2_bos_sub_categories')
FIRST_SEED = import_module('projects.migrations.0009_vendorcategory_data')
SUBS = DATA_STEP.SUB_CATEGORIES

#: (name, active, ticks, [(brand, category)]) from production, 26 Dec 2026.
PRODUCTION_VENDORS = [
    ('horizon renewable power', False, ['Inverter', 'Other', 'Services'], []),
    ('horizon', False, ['Inverter', 'Solar Modules'], []),
    ('Sunshell Connect Private Limited', True, ['Structure'], [('Structure-HDGI', 'Structure')]),
    ('Sucon', True, ['Other'], []),
    ('ROSHI', True, ['BOS', 'Other'], [('BOS', 'BOS')]),
    ('SOLEONE', True, ['BOS'], [('BOS', 'BOS')]),
    ('Blueneba technologies private Limited', True, ['Other'], []),
    ('Aldex', True, ['Other'], []),
    ('Pal', True, ['Other'], []),
    ('Sunexus', True, ['Other'], []),
    ('KJS Concrete Pvt Ltd', True, ['Other'], [('KJS', 'Other')]),
    ('Hindustan Tiles and Cement Concrete Pavers', True, ['Other'], []),
    ('Wave Power', True, ['Other'], []),
    ('Zero Impedence', True, ['Other'], []),
    ('Surya Power', True, ['Services'], []),
]

#: The dropdowns those vendors gave BEFORE VND-2, in order: {category: [(vendor, brand)]}.
#: Measured by running the old function on the same rows.
PRODUCTION_DROPDOWNS = {
    'BOS': [('ROSHI', 'BOS'), ('SOLEONE', 'BOS')],
    'Other': [('KJS Concrete Pvt Ltd', 'KJS'), ('Aldex', ''),
              ('Blueneba technologies private Limited', ''),
              ('Hindustan Tiles and Cement Concrete Pavers', ''), ('Pal', ''), ('Sucon', ''),
              ('Sunexus', ''), ('Wave Power', ''), ('Zero Impedence', '')],
    'Services': [('Surya Power', '')],
    'Structure': [('Sunshell Connect Private Limited', 'Structure-HDGI')],
}


def seed_categories():
    """What the migrations leave, by their own functions (test_settings runs none)."""
    FIRST_SEED.seed_vendor_categories(django_apps, None)
    DATA_STEP.add_sub_categories(django_apps, None)


def make_vendor(name, ticks, brands=(), active=True):
    """`brands` are (brand, category name or None for "All categories")."""
    vendor = Vendor.objects.create(name=name, contact_person='x', phone='9', is_active=active)
    vendor.categories.set(VendorCategory.objects.filter(name__in=ticks))
    for brand, category in brands:
        VendorBrand.objects.create(
            vendor=vendor, make_brand=brand,
            category=VendorCategory.objects.get(name=category) if category else None)
    return vendor


def dropdowns():
    """{category: [(vendor, brand)]} as the BOQ page gets it now."""
    built = _build_vendors_by_category(_vendor_category_parents())
    return {category: [(row['name'], row['make_brand']) for row in rows]
            for category, rows in built.items()}


class CategoryTests(TestCase):
    """C1 and C2."""

    @classmethod
    def setUpTestData(cls):
        seed_categories()

    def test_the_fourteen_are_the_catalogues_own_bos_categories(self):
        path = Path(__file__).parent / 'data' / 'dw4_catalogue_order_27nov.csv'
        with open(path, encoding='utf-8-sig', newline='') as handle:
            catalogue = {row['category'] for row in csv.DictReader(handle)}
        self.assertEqual(set(SUBS), catalogue - {'Module', 'MMS', 'Inverter', 'Civil', 'BOS'})
        self.assertEqual(len(SUBS), 14)

    def test_the_fourteen_sit_under_bos_and_the_six_under_nothing(self):
        self.assertEqual(
            set(VendorCategory.objects.filter(parent__name='BOS').values_list('name', flat=True)),
            set(SUBS))
        self.assertEqual(
            set(VendorCategory.objects.filter(parent=None).values_list('name', flat=True)),
            set(FIRST_SEED.CATEGORIES))

    def test_the_data_step_twice_changes_nothing(self):
        before = list(VendorCategory.objects.order_by('pk').values_list())
        DATA_STEP.add_sub_categories(django_apps, None)
        self.assertEqual(list(VendorCategory.objects.order_by('pk').values_list()), before)

    def test_the_data_step_puts_a_hand_added_name_under_bos(self):
        VendorCategory.objects.filter(name='DC Cable').update(parent=None)
        DATA_STEP.add_sub_categories(django_apps, None)
        self.assertEqual(VendorCategory.objects.get(name='DC Cable').parent.name, 'BOS')

    def test_the_reverse_keeps_what_a_vendor_uses(self):
        ticked = make_vendor('Ticked', ['DC Cable'])
        branded = make_vendor('Branded', ['BOS'], [('Polycab', 'Conduit')])
        with patch('sys.stdout', new_callable=io.StringIO) as out:
            DATA_STEP.remove_unused_sub_categories(django_apps, None)
        self.assertIn('Conduit, DC Cable', out.getvalue())
        self.assertEqual(
            set(VendorCategory.objects.values_list('name', flat=True)),
            set(FIRST_SEED.CATEGORIES) | {'DC Cable', 'Conduit'})
        self.assertEqual([c.name for c in ticked.categories.all()], ['DC Cable'])
        self.assertEqual(branded.brands.get().category.name, 'Conduit')

    def test_one_level_only(self):
        def get(name):
            return VendorCategory.objects.get(name=name)

        VendorCategory(name='Fuse', parent=get('BOS')).full_clean()   # one level is fine
        for category, parent in ((VendorCategory(name='Solar DC Cable'), get('DC Cable')),
                                 (get('BOS'), get('Other')), (get('Other'), get('Other'))):
            category.parent = parent
            with self.subTest(category=category.name), self.assertRaises(ValidationError):
                category.full_clean()

    def test_bos_cannot_be_deleted_from_under_them(self):
        with self.assertRaises(ProtectedError):
            VendorCategory.objects.get(name='BOS').delete()


class DropdownTests(TestCase):
    """C4 and C5."""

    @classmethod
    def setUpTestData(cls):
        seed_categories()

    def _production(self):
        for name, active, ticks, brands in PRODUCTION_VENDORS:
            make_vendor(name, ticks, brands, active)

    def test_production_dropdowns_are_exactly_as_before(self):
        self._production()
        now = dropdowns()
        self.assertEqual(now, PRODUCTION_DROPDOWNS)
        self.assertEqual({category: len(rows) for category, rows in now.items()},
                         {'Other': 9, 'BOS': 2, 'Structure': 1, 'Services': 1})

    def test_removing_the_two_bos_brands_as_scm_will(self):
        self._production()
        VendorBrand.objects.filter(vendor__name__in=['ROSHI', 'SOLEONE']).delete()
        now = dropdowns()
        self.assertEqual(now['BOS'], [('ROSHI', ''), ('SOLEONE', '')])   # '' = company name
        self.assertEqual(sorted(now['Other']),
                         sorted(PRODUCTION_DROPDOWNS['Other'] + [('ROSHI', '')]))
        for category in ('Structure', 'Services'):
            self.assertEqual(now[category], PRODUCTION_DROPDOWNS[category])

    def test_retagging_a_production_vendor_loses_it_nowhere(self):
        """Every production vendor in turn gets one DC Cable brand and tick."""
        self._production()
        dc = VendorCategory.objects.get(name='DC Cable')
        for vendor in Vendor.objects.filter(is_active=True):
            with self.subTest(vendor=vendor.name):
                brand = VendorBrand.objects.create(vendor=vendor, make_brand='Zz', category=dc)
                vendor.categories.add(dc)
                now = dropdowns()
                for category, rows in PRODUCTION_DROPDOWNS.items():
                    missing = {name for name, _ in rows} - {name for name, _ in now[category]}
                    self.assertEqual(missing, set(), category)
                self.assertIn(vendor.name, {name for name, _ in now['BOS']})
                brand.delete()
                vendor.categories.remove(dc)

    def test_ticked_only_for_a_sub_category(self):
        make_vendor('Cable Co', ['DC Cable'])
        self.assertEqual(dropdowns(), {'DC Cable': [('Cable Co', '')], 'BOS': [('Cable Co', '')]})

    def test_a_brand_under_a_sub_category_is_enough_without_any_tick_for_it(self):
        make_vendor('Brand Co', ['Other'], [('KEI', 'DC Cable')])
        self.assertEqual(dropdowns()['BOS'], [('Brand Co', 'KEI')])

    def test_ticked_for_bos_and_dc_cable_appears_once(self):
        make_vendor('Both Co', ['BOS', 'DC Cable'])
        make_vendor('Both Branded', ['BOS', 'DC Cable'], [('KEI', 'DC Cable'), ('KEI', None)])
        self.assertEqual(dropdowns()['BOS'], [('Both Branded', 'KEI'), ('Both Co', '')])

    def test_a_first_sub_category_brand_keeps_the_other_dropdowns(self):
        """Before VND-2 a vendor's first scoped brand took it out of every other category."""
        make_vendor('Wide Co', ['BOS', 'Inverter'], [('Finolex', 'DC Cable')])
        now = dropdowns()
        self.assertEqual(now['Inverter'], [('Wide Co', '')])
        self.assertEqual(now['BOS'], [('Wide Co', 'Finolex')])

    def test_ticked_for_bos_with_its_only_brand_elsewhere_still_appears(self):
        make_vendor('Inverter Co', ['BOS', 'Inverter', 'Other'], [('Sungrow', 'Inverter')])
        now = dropdowns()
        self.assertEqual(now['BOS'], [('Inverter Co', '')])
        self.assertEqual(now['Inverter'], [('Inverter Co', 'Sungrow')])
        self.assertNotIn('Other', now)   # as before VND-2: the narrow rule, not "ticked = shown"

    def test_one_brand_typed_in_two_cases_is_shown_once(self):
        make_vendor('Case Co', ['BOS'], [('Polycab', 'DC Cable'), ('POLYCAB', 'AC Cable')])
        (_, label), = dropdowns()['BOS']
        self.assertEqual(label.lower(), 'polycab')

    def test_an_inactive_vendor_is_never_offered(self):
        make_vendor('Gone Co', ['DC Cable'], [('KEI', 'DC Cable')], active=False)
        self.assertEqual(dropdowns(), {})


class BoqPageTests(baseline.ResidentialBaselineBase):
    """C6, through the real Residential BOQ page and its saves."""

    def setUp(self):
        super().setUp()
        seed_categories()
        self.boq = BOQ.objects.create(project=self.project_a)
        master = BOQItemMaster.objects.create(
            code='ITM-901', description='DC wire', category='BOS', unit='Mtr',
            project_type='Residential', is_active=True, sort_order=901)
        self.line = BOQItem.objects.create(
            boq=self.boq, serial_no=1, category='BOS', description='DC wire', uom='Mtr',
            item_master=master, boq_quantity=10)
        self.url = reverse('boq_detail', args=[self.project_a.project_id])
        self.designer = baseline._client_for(self.design_a)

    def _pick(self, vendor):
        response = self.designer.post(self.url, {
            'action': 'save_design', f'boq_qty_{self.line.pk}': '10',
            f'make_pref_{self.line.pk}': str(vendor.pk)})
        self.assertEqual(response.status_code, 302)
        self.line.refresh_from_db()
        self.assertEqual(self.line.make_preference, vendor)

    def _everywhere(self, vendor):
        """(dropdown, page, snapshot) label of `vendor` on the BOS line."""
        response = self.designer.get(self.url)
        data = json.loads(re.search(
            r'<script id="vendors-by-category" type="application/json">(.*?)</script>',
            response.content.decode(), re.S).group(1))
        offered = [row for row in data['BOS'] if row['id'] == vendor.pk]
        self.assertEqual(len(offered), 1)
        shown = next(item for item in response.context['items'] if item.pk == self.line.pk)
        return (offered[0]['make_brand'] or offered[0]['name'], shown.make_brand_display,
                _boq_snapshot(self.boq)[0]['make_brand_label'])

    def test_one_label_in_the_dropdown_the_page_and_the_snapshot(self):
        cases = [
            ('sub-category brands joined', [('Polycab', 'DC Cable'), ('Havells', 'Conduit')],
             'Havells / Polycab'),
            ('two BOS brands joined', [('Polycab', 'BOS'), ('Havells', 'BOS')],
             'Havells / Polycab'),
            ('BOS before no category', [('Zed', None), ('Alpha', 'BOS')], 'Alpha'),
            ('no category before sub-category', [('Alpha', 'DC Cable'), ('Zed', None)], 'Zed'),
            ('BOS before sub-category', [('BOS', 'BOS'), ('Polycab', 'DC Cable')], 'BOS'),
            ('one brand twice', [('Polycab', 'DC Cable'), ('Polycab', 'AC Cable')], 'Polycab'),
            ('brand elsewhere only', [('Sungrow', 'Inverter')], 'brand elsewhere only'),
            ('no brands', [], 'no brands'),
        ]
        for name, brands, expected in cases:
            with self.subTest(name):
                vendor = make_vendor(name, ['BOS'], brands)
                self._pick(vendor)
                self.assertEqual(self._everywhere(vendor), (expected,) * 3)

    def test_scm_picks_a_dc_cable_vendor_and_the_stored_snapshot_agrees(self):
        vendor = make_vendor('Cable Co', ['DC Cable'], [('Polycab', 'DC Cable')])
        self.boq.status, self.boq.submitted_by = 'Submitted', self.design_a
        self.boq.save()
        scm = baseline._client_for(self.scm)
        response = scm.post(self.url, {
            'action': 'acknowledge_scm', f'ord_qty_{self.line.pk}': '10',
            f'make_pref_{self.line.pk}': str(vendor.pk),
            f'ord_vendor_{self.line.pk}': str(vendor.pk)})
        self.assertEqual(response.status_code, 302)
        self.boq.refresh_from_db()
        self.assertEqual(self.boq.status, 'Acknowledged')
        row = self.boq.revisions.get().snapshot[0]
        self.assertEqual((row['make_brand_label'], row['ordered_vendor__name']),
                         ('Polycab', 'Cable Co'))

    def test_an_old_snapshot_is_not_rewritten(self):
        vendor = make_vendor('Cable Co', ['BOS'], [('OldBrand', 'BOS')])
        self._pick(vendor)
        revision = BOQRevision.objects.create(
            boq=self.boq, revised_by=self.design_a, version=1, reason='Initial submission',
            snapshot=_boq_snapshot(self.boq))
        vendor.brands.all().delete()
        VendorBrand.objects.create(vendor=vendor, make_brand='NewBrand',
                                   category=VendorCategory.objects.get(name='DC Cable'))
        revision.refresh_from_db()
        self.assertEqual(revision.snapshot[0]['make_brand_label'], 'OldBrand')
        history = self.designer.get(reverse('boq_history', args=[self.project_a.project_id]))
        self.assertContains(history, 'OldBrand')
        self.assertNotContains(history, 'NewBrand')

    def test_query_counts(self):
        """No page costs more than before VND-2 (SCM 17, Design 19), and more vendors cost
        no more queries."""
        self._pick(make_vendor('Cable Co', ['DC Cable'], [('Polycab', 'DC Cable')]))

        def measure():
            counts = []
            for profile in (self.scm, self.design_a):
                client = baseline._client_for(profile)
                client.get(self.url)
                with CaptureQueriesContext(connection) as ctx:
                    self.assertEqual(client.get(self.url).status_code, 200)
                counts.append(len(ctx))
            return counts

        first = measure()
        self.assertLessEqual(first[0], 17)
        self.assertLessEqual(first[1], 19)
        for n in range(5):
            make_vendor(f'More {n}', ['BOS', 'Conduit'], [(f'B{n}', 'Conduit')])
        self.assertEqual(measure(), first)


class VendorScreenTests(TestCase):
    """C3, C7 and Q5: Add Vendor, Edit Vendor and the vendor list."""

    @classmethod
    def setUpTestData(cls):
        seed_categories()
        cls.scm = baseline._profile('vnd2_scm', 'SCM')
        cls.pk = dict(VendorCategory.objects.values_list('name', 'pk'))

    def setUp(self):
        self.client = baseline._client_for(self.scm)

    def _post(self, **changes):
        return {'name': 'Cable Co', 'contact_person': 'A', 'phone': '98',
                'categories': [self.pk['DC Cable']],
                'make_brand': ['Polycab', 'Havells'],
                'brand_category': [self.pk['DC Cable'], self.pk['Conduit']], **changes}

    def _selects(self, html):
        return re.findall(r'<select name="brand_category".*?</select>', html, re.S)

    def _listed(self, category, **extra):
        response = self.client.get(reverse('vendor_list'),
                                   {'category': self.pk[category], **extra})
        return [vendor.name for vendor in response.context['vendors']]

    def test_the_dropdowns_group_the_fourteen_after_bos_general(self):
        html = self.client.get(reverse('vendor_add')).content.decode()
        selects = self._selects(html)
        self.assertEqual(len(selects), 2)   # the empty row and the "+ Add Brand" template
        for select in selects:
            group = re.search(r'<optgroup label="BOS">(.*?)</optgroup>', select, re.S).group(1)
            names = re.findall(r'<option[^>]*>(.*?)</option>', group)
            self.assertEqual(names[0], 'BOS (general)')
            self.assertEqual(sorted(names[1:]), sorted(SUBS))
            self.assertEqual(select.count('<option'), 1 + 20)   # "All categories" + each once

    def test_the_tick_boxes_indent_the_fourteen_under_bos(self):
        html = self.client.get(reverse('vendor_add')).content.decode()
        boxes = re.findall(
            r'<div class="form-check( ms-4)?">\s*<input class="form-check-input" type="checkbox"'
            r'\s+name="categories".*?<label[^>]*>\s*(.*?)\s*</label>', html, re.S)
        self.assertEqual(boxes[0], ('', 'BOS'))
        self.assertEqual([name for indent, name in boxes if indent], [n for _, n in boxes[1:15]])
        self.assertEqual({name for indent, name in boxes if indent}, set(SUBS))
        self.assertEqual(len(boxes), 20)

    def test_add_then_edit_a_vendor_ticked_only_for_dc_cable(self):
        self.assertRedirects(self.client.post(reverse('vendor_add'), self._post()),
                             reverse('vendor_list'))
        vendor = Vendor.objects.get()
        self.assertEqual([c.name for c in vendor.categories.all()], ['DC Cable'])
        self.assertEqual(set(vendor.brands.values_list('make_brand', 'category__name')),
                         {('Polycab', 'DC Cable'), ('Havells', 'Conduit')})
        html = self.client.get(reverse('vendor_edit', args=[vendor.pk])).content.decode()
        selected = [re.findall(r'<option[^>]*\bselected>(.*?)</option>', select)
                    for select in self._selects(html)]
        self.assertEqual(selected, [['Conduit'], ['DC Cable'], []])

    def test_a_refused_add_keeps_the_typed_brand_rows(self):
        response = self.client.post(reverse('vendor_add'), self._post(contact_person=''))
        self.assertEqual(Vendor.objects.count(), 0)
        html = response.content.decode()
        self.assertIn('value="Polycab"', html)
        self.assertIn('value="Havells"', html)
        self.assertEqual([re.findall(r'<option[^>]*\bselected>(.*?)</option>', select)
                          for select in self._selects(html)], [['DC Cable'], ['Conduit'], []])

    def test_a_refused_edit_shows_the_typed_rows_not_the_saved_ones(self):
        vendor = make_vendor('Cable Co', ['BOS'], [('SavedBrand', 'BOS')])
        response = self.client.post(reverse('vendor_edit', args=[vendor.pk]),
                                    self._post(contact_person=''))
        self.assertContains(response, 'value="Polycab"')
        self.assertNotContains(response, 'SavedBrand')
        self.assertEqual(vendor.brands.get().make_brand, 'SavedBrand')   # nothing was saved

    def test_a_refused_save_with_no_brands_still_offers_an_empty_row(self):
        response = self.client.post(reverse('vendor_add'), self._post(
            contact_person='', make_brand=[''], brand_category=['']))
        self.assertEqual(len(self._selects(response.content.decode())), 2)

    def test_the_list_filter(self):
        make_vendor('A ticked both', ['BOS', 'DC Cable'], [('P', 'DC Cable'), ('Q', 'Conduit')])
        make_vendor('B ticked dc', ['DC Cable'])
        make_vendor('C brand only', ['Other'], [('R', 'DC Cable')])
        make_vendor('D bos only', ['BOS'])
        make_vendor('E other', ['Other'])
        make_vendor('F inactive', ['DC Cable'], active=False)
        self.assertEqual(self._listed('BOS'), ['A ticked both', 'B ticked dc', 'C brand only',
                                               'D bos only', 'F inactive'])
        self.assertEqual(self._listed('BOS', active='1'),
                         ['A ticked both', 'B ticked dc', 'C brand only', 'D bos only'])
        self.assertEqual(self._listed('DC Cable', active='1'),
                         ['A ticked both', 'B ticked dc', 'C brand only'])
        self.assertEqual(self._listed('Conduit'), ['A ticked both'])
        self.assertEqual(self._listed('Other'), ['C brand only', 'E other'])

    def test_the_list_filter_is_grouped_and_remembers_the_choice(self):
        html = self.client.get(reverse('vendor_list'),
                               {'category': self.pk['DC Cable']}).content.decode()
        self.assertIn('<optgroup label="BOS">', html)
        self.assertIn('BOS (all)', html)
        self.assertRegex(html, r'selected>DC Cable</option>')

    def _category_badges(self):
        """{vendor: ([ticked badges], [lighter "(brand)" badges])} as the list draws them."""
        html = self.client.get(reverse('vendor_list')).content.decode()
        shown = {}
        for row in re.findall(r'<tr>\s*<td class="fw-semibold">.*?</tr>', html, re.S):
            cells = re.findall(r'<td[^>]*>(.*?)</td>', row, re.S)
            badges = re.findall(r'<span class="badge ([^"]*)">(.*?)</span>', cells[2])
            shown[cells[0]] = ([text for style, text in badges if 'bg-light' in style],
                               [text for style, text in badges if 'text-muted' in style])
        return shown

    def test_the_list_shows_a_brand_category_that_is_not_ticked(self):
        make_vendor('A not ticked', ['Other'], [('KEI', 'DC Cable')])
        make_vendor('B ticked', ['DC Cable'], [('KEI', 'DC Cable')])
        make_vendor('C two brands', ['BOS'], [('KEI', 'DC Cable'), ('Polycab', 'DC Cable'),
                                              ('Havells', 'Conduit')])
        make_vendor('D no category', ['Other'], [('Zed', None)])
        make_vendor('E no brands', ['BOS', 'Other'])
        self.assertEqual(self._category_badges(), {
            'A not ticked': (['Other'], ['DC Cable (brand)']),
            'B ticked': (['DC Cable'], []),
            'C two brands': (['BOS'], ['Conduit (brand)', 'DC Cable (brand)']),
            'D no category': (['Other'], []),
            'E no brands': (['BOS', 'Other'], []),
        })

    def test_the_list_costs_the_same_for_1_and_15_vendors(self):
        def measure():
            self.client.get(reverse('vendor_list'))
            with CaptureQueriesContext(connection) as ctx:
                response = self.client.get(reverse('vendor_list'))
            return len(response.context['vendors']), len(ctx)

        make_vendor('Vendor 1', ['Other'], [('KEI', 'DC Cable')])
        self.assertEqual(measure(), (1, 8))
        for n in range(2, 16):
            make_vendor(f'Vendor {n}', ['Other'], [('KEI', 'DC Cable'), ('Zed', 'Conduit')])
        self.assertEqual(measure(), (15, 8))

    def test_query_counts_are_as_before(self):
        vendor = make_vendor('Cable Co', ['DC Cable'], [('P', 'DC Cable'), ('Q', 'Conduit')])
        # VND-2b allows the list one more than before: the brands behind its Categories column.
        for url, limit in ((reverse('vendor_list'), 8),
                           (reverse('vendor_list') + f"?category={self.pk['BOS']}", 8),
                           (reverse('vendor_add'), 6),
                           (reverse('vendor_edit', args=[vendor.pk]), 9)):
            self.client.get(url)
            with self.subTest(url), CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.client.get(url).status_code, 200)
            self.assertLessEqual(len(ctx), limit, url)
