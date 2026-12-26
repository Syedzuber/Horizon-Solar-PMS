"""
SRCH-2: the search box and the item categories on the two receipt forms.

WHAT IS PINNED HERE:
  * the box comes with 8 lines or more, on the engineer's form and in Edit GRN, never at 7;
  * it finds a line by its name, code, catalogue category and material, and says what Save
    covers, worded for a first receipt, a later one and a challan fully recorded;
  * searching changes no box, tick or photo, and the form's own scripts never hear of it;
  * pressing Save clears the search; the first match is brought into sight only by typing;
  * each line shows its catalogue category, unless it has none or it only says "BOS";
  * lines are listed by material, then as added; and no line adds a query.

The served page's OWN search script runs in Node on SRCH-1's stand-in for a page, so those
tests are skipped without Node. What is saved with a search on was compared in real Chrome.

Run with:
    python manage.py test projects.tests_srch2_receipt_search --settings=solarpms.test_settings
"""
import json
import re
import shutil
import subprocess
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest import skipUnless

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .models import BOQItemMaster, DCLineItem, DeliveryChallan
from .tests_grn_damage import GrnDamageBase
from .tests_srch1_item_search import HARNESS as SRCH1_HARNESS, PageTree

#: (code, category, name). Eight BOS items; the last two have no category worth showing.
ITEMS = (
    ('OPX-106', 'Ring Type Lug', '6Sqmm*Cu'), ('OPX-110', 'Ring Type Lug', '35Sqmm*Cu'),
    ('OPX-121', 'Pin Type Lug', '35Sqmm*Cu'), ('OPX-062', 'AC Cable', '1.1kV*4C*4Sqmm*Cu*XLPE*Cable'),
    ('OPX-039', 'ACDB', 'ACDB Type-1 (For 12KW INV)'), ('OPX-170', 'Earthing', 'Copper Bonded Electrode'),
    ('OPX-188', 'BOS', 'Cable Tie 200 MM'), ('OPX-199', 'BOS', 'Display BOARDS'),
)

#: SRCH-1's stand-in page, as far as the page is built, then what this script needs more.
HARNESS = SRCH1_HARNESS.split('const page = build(')[0] + r"""
Object.assign(El.prototype, {
  getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; },
  insertBefore(el, before) { shape++; el.parentNode = this;
    this.kids.splice(before ? this.kids.indexOf(before) : 0, 0, el); },
  getBoundingClientRect() { return this.rect || { top: 0, bottom: 82 }; },
  scrollIntoView(how) { scrolled.push([this.attrs['data-grn-find'], how]); } });
Object.defineProperties(El.prototype, {
  firstChild: { get() { return this.kids[0] || null; } },
  className: { set(text) { this.attrs.class = text; } },
  // Flat tags only, which is all the search bar is.
  innerHTML: { set(html) { shape++; this.kids = [];
    for (const [, tag, rest] of html.matchAll(/<([a-z]+)([^>]*)>/g)) {
      const attrs = {};
      for (const [, name, value] of rest.matchAll(/([\w-]+)="([^"]*)"/g)) attrs[name] = value;
      this.kids.push(new El(tag, attrs, this)); } } } });
const scrolled = [], page = build(job.tree, null), ready = [], view = { offsetTop: 0, height: 400 };
const context = vm.createContext({
  document: { querySelectorAll: (text) => page.querySelectorAll(text),
              createElement: (tag) => new El(tag, {}, null),
              addEventListener: (type, run) => ready.push(run) },
  window: { visualViewport: view } });
job.scripts.forEach((script) => vm.runInContext(script, context));

const form = page.querySelector('form[data-grn-form]'), heard = [];
for (const type of ['input', 'change']) form.addEventListener(type, () => heard.push(type));
ready.forEach((run) => run());
const bar = form.querySelector('.grn-find'), box = bar.querySelector('input');
const lines = form.querySelectorAll('[data-grn-find]');
// An event climbs from its target to the form unless something on the way stops it.
const fire = (target, type) => {
  let stopped = false;
  const event = { target, stopPropagation() { stopped = true; } };
  for (let el = target; el && !stopped; el = el.parentNode) (el.on[type] || []).forEach((run) => run(event));
};
const type = (text) => { box.value = text; fire(box, 'input'); fire(box, 'change'); };
const shown = () => lines.filter((l) => !l.classList.contains('grn-filtered')).map((l) => l.attrs['data-grn-code'] || l.attrs['data-grn-find']);
// Every field but the search box, with all that decides whether and what it posts.
const fields = () => JSON.stringify(form.querySelectorAll('input, select, textarea').filter((f) => f !== box)
  .map((f) => [f.name, f.value, f.checked, f.disabled, f.attrs]));
const said = () => bar.querySelector('div').textContent;
const out = { box: box.attrs, first: form.querySelector('[data-grn-lines]').firstChild === bar, atRest: said() };

form.querySelectorAll('.grn-tick').slice(0, 2).forEach((tick) => { tick.checked = true; });
form.querySelectorAll('[name="' + job.typedIn + '"]')[0].value = '7';
const before = fields();
out.changedBy = [];
out.found = {};
for (const text of job.searches) {
  type(text);
  out.found[text] = [shown(), said()];
  if (fields() !== before) out.changedBy.push(text);
}
type('');
out.cleared = [shown().length, said()];
out.heard = heard.slice();

// Where the first match is, and whether typing brings it into sight.
out.scrolls = {};
const [line] = lines.filter((l) => l.attrs['data-grn-code'] === 'OPX-110');
for (const [where, top] of [['above', -300], ['behind the box', 40], ['in sight', 200], ['below', 500]]) {
  line.rect = { top, bottom: top + 50 };
  scrolled.length = 0; type('opx-110'); out.scrolls[where] = scrolled.slice();
}
line.rect = { top: -300, bottom: -250 };
scrolled.length = 0; type(''); out.scrolls['the search deleted'] = scrolled.slice();
type('opx-110');
scrolled.length = 0; fire(form.querySelector('.grn-submit'), 'click');
out.scrolls.Save = scrolled.slice();
out.afterSave = [box.value, shown().length, said(), fields() === before];
console.log(JSON.stringify(out));
"""


class ReceiptSearchBase(GrnDamageBase):

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.items = [BOQItemMaster.objects.create(
            code=code, category=category, description=name, unit='Nos', project_type='OPEX')
            for code, category, name in ITEMS]

    def make_challan(self, bos=8, recorded=0, plain=()):
        """A challan with `bos` item lines, the first `recorded` of them received in full,
        and one line without an item for each (material, name) of `plain`."""
        dc = DeliveryChallan.objects.create(
            project=self.site, dc_number=f'S2-{bos}-{recorded}-{len(plain)}',
            dc_date=date.today(), created_by=self.scm)
        for n in range(bos):
            item = self.items[n % len(self.items)]
            DCLineItem.objects.create(
                challan=dc, boq_category='BOS', item_description=item.description,
                item_master=item, item_code=item.code, unit='Nos', ordered_quantity=Decimal(10),
                received_quantity=Decimal(10) if n < recorded else None)
        for material, name in plain:
            DCLineItem.objects.create(challan=dc, boq_category=material, item_description=name,
                                      unit='Nos', ordered_quantity=Decimal(5))
        return dc

    def page(self, dc, profile=None):
        self.login(profile or self.se)
        response = self.client.get(
            reverse('delivery_challan_detail', args=[self.site.project_id, dc.pk]))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()


class BoxAndCategoryTests(ReceiptSearchBase):

    def test_the_box_comes_with_eight_lines(self):
        for profile in (self.se, self.scm):
            for lines, scripts in ((7, 0), (8, 1)):
                with self.subTest(role=profile.role, lines=lines):
                    page = self.page(self.make_challan(lines), profile)
                    self.assertEqual(page.count('var itemSearch ='), scripts)
                    self.assertEqual(page.count("bar.className = 'grn-find'"), scripts)
                    self.assertNotIn('SRCH-2 (G1)', page)       # a template comment
                    self.assertNotIn('<input type="search"', page.split('<script>')[0])

    def test_a_reader_without_a_form_gets_no_search(self):
        page = self.page(self.make_challan(), self.pm)
        self.assertNotIn('itemSearch', page)
        self.assertNotIn('data-grn-category>', page)

    def test_every_line_shows_its_category_but_not_bos(self):
        """On each way a line is drawn: not recorded yet, recorded in full, recorded short."""
        for recorded in (0, 3):
            dc = self.make_challan(recorded=recorded, plain=[('Inverter', 'Sungrow 50')])
            if recorded:
                short = dc.line_items.filter(item_code='OPX-106')
                short.update(received_quantity=Decimal(4))   # test data only: no race here
            for profile in (self.se, self.scm):
                with self.subTest(recorded=recorded, role=profile.role):
                    shown = re.findall(r'data-grn-category>· ([^<]*)</small>', self.page(dc, profile))
                    self.assertEqual(shown, ['Ring Type Lug', 'Ring Type Lug', 'Pin Type Lug',
                                             'AC Cable', 'ACDB', 'Earthing'])

    def test_a_retired_item_keeps_its_category_and_a_deleted_one_has_none(self):
        dc = self.make_challan()
        BOQItemMaster.objects.filter(code='OPX-039').update(is_active=False)  # test data only: no race here
        self.assertIn('data-grn-category>· ACDB</small>', self.page(dc))
        self.items[4].delete()
        page = self.page(dc)
        self.assertNotIn('· ACDB</small>', page)
        self.assertIn('data-grn-code="OPX-039" data-grn-kind=" BOS"', page)

    def test_lines_are_listed_by_material_then_as_added(self):
        """The same order in the Line Items table and on the form, whatever the database
        returns first: the first line added is written again last."""
        dc = self.make_challan(plain=[('Structure', 'Purlin'), ('Inverter', 'B unit'),
                                      ('Inverter', 'A unit')])
        dc.line_items.get(item_description='B unit').save()
        dc.line_items.get(item_code='OPX-106').save()
        order = [name for _code, _category, name in ITEMS] + ['B unit', 'A unit', 'Purlin']
        for profile in (self.se, self.scm):
            with self.subTest(role=profile.role):
                self.login(profile)
                response = self.client.get(
                    reverse('delivery_challan_detail', args=[self.site.project_id, dc.pk]))
                self.assertEqual([line.item_description for line in response.context['line_items']], order)
                self.assertEqual(re.findall(r'data-grn-find="([^"]*)"', response.content.decode()), order)

    def test_no_line_adds_a_query(self):
        for profile in (self.se, self.scm):
            counts = set()
            for lines in (2, 8, 24):
                dc = self.make_challan(lines)
                self.page(dc, profile)
                with CaptureQueriesContext(connection) as queries:
                    self.page(dc, profile)
                counts.add(len(queries))
            with self.subTest(role=profile.role):
                self.assertEqual(len(counts), 1, counts)


@skipUnless(shutil.which('node'), 'Node is not installed')
class SearchScriptTests(ReceiptSearchBase):

    SEARCHES = ('ring lug', 'ring lug 35', 'lug', 'opx-062', 'inverter', 'module', 'zzz', 'cable')

    def run_script(self, dc, profile):
        """What the harness saw while it used the page's own search script."""
        html = self.page(dc, profile)
        scripts = [script for script in re.findall(r'<script>(.*?)</script>', html, re.S)
                   if 'var itemSearch' in script or "'grn-find'" in script]
        self.assertEqual(len(scripts), 2)
        job = {'tree': PageTree(html).root, 'scripts': scripts, 'searches': self.SEARCHES,
               'typedIn': f'received_qty_{dc.line_items.order_by("pk").first().pk}'}
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, 'job.json').write_text(json.dumps(job), encoding='utf-8')
            Path(folder, 'harness.js').write_text(HARNESS, encoding='utf-8')
            run = subprocess.run(
                ['node', str(Path(folder, 'harness.js')), str(Path(folder, 'job.json'))],
                capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def both_forms(self, **challan):
        """What the harness saw on the engineer's form and in Edit GRN: [(role, seen)]."""
        dc = self.make_challan(**challan)
        return [(profile.role, self.run_script(dc, profile)) for profile in (self.se, self.scm)]

    PLAIN = [('Inverter', 'Sungrow 50'), ('Solar Modules', 'Waaree 540')]

    def test_what_is_found_on_both_forms(self):
        for role, seen in self.both_forms(plain=self.PLAIN):
            with self.subTest(role=role):
                found = {text: lines for text, (lines, _said) in seen['found'].items()}
                self.assertEqual(found, {
                    'ring lug': ['OPX-106', 'OPX-110'],
                    'ring lug 35': ['OPX-110'],
                    'lug': ['OPX-106', 'OPX-110', 'OPX-121'],
                    'opx-062': ['OPX-062'],
                    'inverter': ['Sungrow 50'],         # by its material alone
                    'module': ['Waaree 540'],
                    'zzz': [],
                    'cable': ['OPX-062', 'OPX-188']})
                self.assertEqual(seen['cleared'], [10, ''])
                self.assertEqual(seen['atRest'], '')

    def test_what_it_says_save_covers(self):
        for recorded, engineer in ((0, 'Your answer covers all 8.'),
                                   (3, 'Your answer covers all 5 not recorded yet.'),
                                   (7, 'Your answer covers the 1 not recorded yet.'),
                                   (8, 'Saving covers all 8.')):
            dc = self.make_challan(recorded=recorded)
            for profile, covers in ((self.se, engineer), (self.scm, 'Saving covers all 8.')):
                with self.subTest(recorded=recorded, role=profile.role):
                    found = self.run_script(dc, profile)['found']
                    self.assertEqual(found['ring lug'][1], f'Showing 2 of 8 items. {covers}')
                    self.assertEqual(found['zzz'][1], f'No item on this challan matches. {covers}')

    def test_searching_changes_no_field_and_the_form_hears_nothing(self):
        """G3, A1, A2: every box, tick and hidden figure is as it was, and neither the
        damage nor the photo script is told that anything changed."""
        for role, seen in self.both_forms(recorded=2, plain=self.PLAIN):
            with self.subTest(role=role):
                self.assertEqual(seen['changedBy'], [])
                self.assertEqual(seen['heard'], [])
                self.assertNotIn('name', seen['box'])
                self.assertEqual((seen['box']['form'], seen['box']['autocomplete']), ('', 'off'))
                self.assertTrue(seen['first'], 'the box is above every line')

    def test_save_clears_the_search(self):
        for role, seen in self.both_forms():
            with self.subTest(role=role):
                self.assertEqual(seen['afterSave'], ['', 8, '', True])

    def test_the_first_match_is_brought_into_sight_only_by_typing(self):
        jump = [['35Sqmm*Cu', {'block': 'start', 'behavior': 'instant'}]]
        for role, seen in self.both_forms():
            with self.subTest(role=role):
                self.assertEqual(seen['scrolls'], {
                    'above': jump, 'behind the box': jump, 'in sight': [], 'below': jump,
                    'the search deleted': [], 'Save': []})
