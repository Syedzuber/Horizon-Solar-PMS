"""
SRCH-1: the item search of the New and Edit Challan forms understands everyday words.

WHAT IS PINNED HERE:
  * what each everyday search finds, over a fixed copy of the item list (26 Dec 2026):
    how many items, and the first four in the order of the page;
  * every active item is found by its code, its full name and each word of its name;
  * searching changes nothing that is saved: ticks, quantities, typed names, the summary;
  * "No item found" waits half a second, and its button only moves to the name box;
  * both forms carry the one shared script; Residential carries none of it.

The served pages' OWN script runs in Node on a small stand-in for the browser's page, so
these tests need Node and are skipped without it. Real browsing was checked by hand.

Run with:
    python manage.py test projects.tests_srch1_item_search --settings=solarpms.test_settings
"""
import json
import re
import shutil
import subprocess
import tempfile
import uuid
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from unittest import skipUnless

from django.test import Client, TestCase
from django.urls import reverse

from .models import (
    BOQ, BOQItem, BOQItemMaster, DCLineItem, DeliveryChallan, DesignAssignment, Project,
)
from .tests_dc_create_guard import _profile

#: [code, category, name, unit, active] of every BOS item, in list order. A fixed copy, so
#: a catalogue change never moves these figures.
ITEMS = json.loads((Path(__file__).parent / 'data' / 'srch1_bos_items_26dec.json')
                   .read_text(encoding='utf-8'))
ACTIVE = [row for row in ITEMS if row[4]]

#: (typed, how many are found, the first four codes without "OPX-").
SEARCHES = (
    ('lugs', 38, '105 106 107 108'),
    ('copper lug', 18, '105 106 107 108'),
    ('ring lug 35', 2, '110 121'),
    ('6 sqmm lug', 2, '106 102'),
    ('4 sqmm dc cable', 3, '059 060 061'),
    ('cables', 64, '059 060 061 062'),
    ('aluminium cable', 24, '090 091 092 093'),
    ('al cable', 24, '090 091 092 093'),
    ('cable ties', 3, '188 189 190'),
    ('mc4', 7, '002 003 004 005'),
    ('arrestor', 2, '175 176'),
    ('lightening arrester', 2, '175 176'),
    ('acdb 50 kw', 2, '044 054'),
    ('dcdb', 7, '002 003 004 005'),
    ('conduit 32', 9, '130 256 257 258'),
    ('walkway', 1, '201'),
    ('thimble', 38, '105 106 107 108'),
    ('ct 100/5', 1, '181'),
    ('opx-110', 1, '110'),
    ('110', 5, '044 047 054 057'),          # two 110KW, two 110A, and OPX-110 itself
    ('earthing pit', 1, '172'),
    ('gland', 0, ''),                       # no such item in the list
    # Answers of 26 Dec: mm, codes, Type-1, and the eight added meanings.
    ('6 mm cable', 2, '061 063'),
    ('35 mm lug', 3, '110 121 211'),
    ('100mm dwc pipe', 4, '263 264 265 266'),   # the pipe, and its elbow, tee and coupler
    ('lug 120', 3, '114 125 215'),          # not OPX-120, a 25 sqmm lug
    ('opx 110', 1, '110'),
    ('type 1 acdb', 14, '237 039 040 041'),
    ('4 core 16 sqmm cable', 2, '065 244'),
    ('100 amp', 3, '043 053 181'),
    ('ferrule', 1, '195'),
    ('camera', 1, '200'),
    ('bend', 7, '256 260 264 131'),
    ('energy meter', 2, '178 179'),
    ('earth rod', 2, '170 171'),
    # SRCH-1b: "x" or "*" between two sizes, "sq" after a number, and pipe = conduit.
    ('4cx16 sqmm', 2, '065 244'),
    ('4c x 16', 2, '065 244'),
    ('4c*16', 2, '065 244'),
    ('6sq cable', 2, '061 063'),
    ('6 sq lug', 2, '106 102'),
    ('cable tray 100 x 50', 1, '164'),
    ('gi strip 25x3', 1, '168'),
    ('flexible pipe 32', 1, '143'),
    ('pipe', 39, '130 256 257 258'),        # every item of the Conduit category
    ('conduit', 39, '130 256 257 258'),
)

#: Searches that must find the same items as each other.
SAME_RESULT = (
    ('35 sqmm lug', '35 sq mm lug', '35 sq.mm lug', '35mm2 lug', '35 mm² lug', 'LUG, 35Sqmm'),
    ('acdb 50 kw', 'acdb 50kw', '50KW ACDB'),
    ('opx-110', 'opx 110', 'opx110', 'OPX-110', 'opx-110 lug', 'lug opx 110', 'copper opx110'),
    ('type-1', 'type 1', 'type1'),
    ('100 amp', '100amp', '100a', '100 A'),
    ('4 core cable', '4core cable', '4c cable'),
    ('rs485', 'rs 485', 'RS-485'),
    ('cable tie', 'cable ties', 'ties cable'),
    ('copper cable', 'cu cable', 'cables copper'),
    ('aluminium lug', 'aluminum lug', 'al lug', 'al thimble'),
    ('walkway', 'walk way', 'walk-way'),
    ('4c 16 sqmm', '4cx16 sqmm', '4c x 16 sqmm', '4C*16Sqmm', '4C×16 sq mm', '16sqx4c'),
    ('6 sqmm cable', '6sq cable', '6 sq cable', '6 sq. cable'),
    ('cable tray 100 x 50', 'cable tray 100x50', 'cable tray 100mm x 50mm', 'tray 100*50'),
    ('pipe', 'pipes', 'conduit', 'conduits'),
)


class PageTree(HTMLParser):
    """The page as nested [tag, attributes, children] lists, for the Node harness."""
    VOID = {'input', 'br', 'meta', 'link', 'img', 'hr'}

    def __init__(self, html):
        super().__init__()
        self.root = ['html', {}, []]
        self.open = [self.root]
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        element = [tag, {name: value or '' for name, value in attrs}, []]
        self.open[-1][2].append(element)
        if tag not in self.VOID:
            self.open.append(element)

    def handle_endtag(self, tag):
        # An unclosed <li> or <p> ends with the element around it, as in a browser.
        for depth in range(len(self.open) - 1, 0, -1):
            if self.open[depth][0] == tag:
                del self.open[depth:]
                return

    def handle_data(self, data):
        self.open[-1][2].append(data)


#: Only what the form's script uses of a page. A selector or property it does not know
#: throws, so a script that starts using more fails here instead of passing by accident.
HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const job = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
let focused = null, timers = [], shape = 0;

class El {
  constructor(tag, attrs, parent) {
    Object.assign(this, { tag, attrs, parentNode: parent, kids: [], on: {} });
    this.dataset = new Proxy({}, {
      get: (_, key) => this.attrs['data-' + key],
      set: (_, key, value) => { this.attrs['data-' + key] = String(value); return true; } });
    this.classList = {
      contains: (name) => this.classes().includes(name),
      toggle: (name, on) => { const rest = this.classes().filter((c) => c !== name);
        this.attrs.class = (on ? rest.concat(name) : rest).join(' '); } };
    this.checked = 'checked' in attrs;
  }
  classes() { return (this.attrs.class || '').split(/\s+/).filter(Boolean); }
  get id() { return this.attrs.id || ''; }
  get name() { return this.attrs.name; }
  get textContent() { return this.kids.map((k) => k instanceof El ? k.textContent : k).join(''); }
  set textContent(text) { if (this.firstElementChild) shape++; this.kids = text === '' ? [] : [text]; }
  // Undefined on anything but a field, as in a browser: refresh() relies on it for units.
  get value() {
    if (!['input', 'select', 'textarea', 'option'].includes(this.tag)) return undefined;
    if (this.tag !== 'select') return this.typed !== undefined ? this.typed : this.attrs.value || '';
    const options = this.querySelectorAll('option');
    return (options.find((o) => 'selected' in o.attrs) || options[0] || { value: '' }).value;
  }
  set value(text) { this.typed = String(text); }
  get firstElementChild() { return this.kids.find((k) => k instanceof El) || null; }
  below() {   // kept until an element comes or goes, or each search would walk the page again
    if (this.shape !== shape) {
      this.shape = shape;
      this.all = this.tag === 'template' ? []
        : this.kids.filter((k) => k instanceof El).flatMap((k) => [k, ...k.below()]);
    }
    return this.all;
  }
  querySelectorAll(text) { const wanted = selector(text); return this.below().filter(wanted); }
  querySelector(text) { return this.querySelectorAll(text)[0] || null; }
  closest(text) { const wanted = selector(text); let el = this;
    while (el && !wanted(el)) el = el.parentNode; return el; }
  appendChild(el) { shape++; el.parentNode = this; this.kids.push(el); return el; }
  addEventListener(type, run) { (this.on[type] = this.on[type] || []).push(run); }
  focus() { focused = this; }
  select() {}
}
for (const flag of ['hidden', 'disabled', 'required', 'open']) {
  Object.defineProperty(El.prototype, flag, {
    get() { return flag in this.attrs; },
    set(on) { if (on) this.attrs[flag] = ''; else delete this.attrs[flag]; } });
}
const cache = {};
function selector(text) {
  return cache[text] = cache[text] || either(text.split(',').map((one) =>
    path(one.trim().match(/(?:[^\s>\[]|\[[^\]]*\])+|>/g))));
}
const either = (tests) => (el) => tests.some((test) => test(el));
function path(steps) {
  const last = single(steps[steps.length - 1]);
  if (steps.length === 1) return last;
  const child = steps[steps.length - 2] === '>', rest = path(steps.slice(0, child ? -2 : -1));
  return (el) => {
    if (!last(el)) return false;
    let up = el.parentNode;
    if (child) return !!up && rest(up);
    while (up && !rest(up)) up = up.parentNode;
    return !!up;
  };
}
function single(text) {
  const tests = [];
  const left = text
    .replace(/:not\(\[([\w-]+)\]\)/g, (_, a) => { tests.push((el) => !(a in el.attrs)); return ''; })
    .replace(/:checked/g, () => { tests.push((el) => el.checked); return ''; })
    .replace(/\[([\w-]+)(?:="([^"]*)")?\]/g, (_, a, v) => {
      tests.push((el) => a in el.attrs && (v === undefined || el.attrs[a] === v)); return ''; })
    .replace(/#([\w-]+)/g, (_, id) => { tests.push((el) => el.id === id); return ''; })
    .replace(/\.([\w-]+)/g, (_, c) => { tests.push((el) => el.classList.contains(c)); return ''; })
    .replace(/^[a-z]+/, (tag) => { tests.push((el) => el.tag === tag); return ''; });
  if (left) throw new Error('The harness does not know the selector ' + text);
  return (el) => tests.every((test) => test(el));
}
function build([tag, attrs, kids], parent) {
  const el = new El(tag, attrs, parent);
  el.kids = kids.map((kid) => typeof kid === 'string' ? kid : build(kid, el));
  return el;
}

const page = build(job.tree, null), ready = [];
const byId = (id) => page.querySelector('#' + id);
const context = vm.createContext({
  document: { getElementById: byId, createElement: (tag) => new El(tag, {}, null),
              addEventListener: (type, run) => ready.push(run) },
  window: { addEventListener() {} },
  setTimeout: (run, wait) => { timers.push({ run, wait }); return timers[timers.length - 1]; },
  clearTimeout: (timer) => { timers = timers.filter((t) => t !== timer); },
});
job.scripts.forEach((script) => vm.runInContext(script, context));
ready.forEach((run) => run());

const form = byId('dcForm'), search = byId('dclSearch');
const rows = byId('dclBos').querySelectorAll('.dcl-bos');
const fire = (target, type) => (form.on[type] || []).forEach((run) => run({ target }));
const type = (text) => { search.value = text; fire(search, 'input'); };
const row = (code) => rows.find((r) => r.dataset.code === code);
const shown = () => rows.filter((r) => !r.hidden).map((r) => r.dataset.code);
// Everything a browser would post, and what the summary says.
const saved = () => JSON.stringify([
  form.querySelectorAll('input, select, textarea')
    .filter((f) => f.name && !f.disabled && (f.attrs.type !== 'checkbox' || f.checked))
    .map((f) => [f.name, f.value]),
  byId('dclLines').querySelectorAll('li').map((li) => li.textContent)]);
const out = {};

out.order = shown();
out.found = {};
for (const text of job.searches) { type(text); out.found[text] = [shown(), byId('dclFound').textContent]; }
type('');
out.after = shown();

// Every item by its code, its name and each word of its name.
const item = vm.runInContext('itemSearch', context);
out.missed = [];
for (const [code, category, name] of job.items) {
  const entry = item.entry(name, code, category);
  for (const text of [code, code.toLowerCase().replace('-', ''), code.replace('-', ' '),
                      code.slice(4), name, name.toUpperCase(), ...name.split(/\s+/)]) {
    if (text && !item.matcher(text)(entry)) out.missed.push(code + ': ' + text);
  }
}

// A challan half filled in, then searched letter by letter.
if (byId('dclBos').hidden) {
  const box = form.querySelectorAll('[name="materials"]').find((b) => b.value === 'BOS');
  box.checked = true; fire(box, 'change');
}
for (const [code, quantity] of job.ticks) {
  const tick = row(code).querySelector('.dcl-tick');
  tick.checked = true; fire(tick, 'change');
  const box = row(code).querySelector('.dcl-q'); box.value = quantity; fire(box, 'input');
}
const name = byId('dclTyped').querySelector('.dcl-text');
name.value = 'Cable gland 25'; fire(name, 'input');
const before = saved(), openBefore = byId('dclBos').querySelectorAll('.dcl-cat').map((c) => c.open);
out.before = JSON.parse(before);
out.changedBy = [];
out.hiddenTicks = 0;
for (const text of job.searches) {
  for (let n = 1; n <= text.length; n++) {
    type(text.slice(0, n));
    if (saved() !== before) out.changedBy.push(text.slice(0, n));
    out.hiddenTicks += job.ticks.some(([code]) => row(code).hidden) ? 1 : 0;
  }
}
type('');
out.unchangedAfter = saved() === before;
out.openRestored = byId('dclBos').querySelectorAll('.dcl-cat')
  .every((c, i) => c.open === (openBefore[i] || !!c.querySelector('.dcl-tick:checked')));

// Nothing found.
const message = byId('dclEmpty').firstElementChild;
type('gland');
out.empty = { atOnce: message.hidden, count: byId('dclFound').textContent,
              waits: timers.map((t) => t.wait) };
timers.splice(0).forEach((t) => t.run());
out.empty.later = message.hidden;
focused = null;
fire(byId('dclToTyped'), 'click');
out.empty.focus = focused && focused.name;
out.empty.savedAfter = saved() === before;
type('lug');
out.empty.gone = message.hidden && !timers.length;
console.log(JSON.stringify(out));
"""


class SearchBase(TestCase):
    """The fixed item list, and one site of each kind."""

    @classmethod
    def setUpTestData(cls):
        cls.scm = _profile('srch1_scm', 'SCM')
        BOQItemMaster.objects.bulk_create([
            BOQItemMaster(code=code, category=category, description=name, unit=unit,
                          is_active=active, project_type='OPEX', sort_order=order)
            for order, (code, category, name, unit, active) in enumerate(ITEMS)])
        cls.site = cls.make_site('SRCH-1', 'OPEX')

    @classmethod
    def make_site(cls, project_id, project_type):
        return Project.objects.create(
            project_id=project_id, customer_name=project_id, project_type=project_type,
            status='Active', created_by=cls.scm.user)

    def setUp(self):
        self.client = Client(SERVER_NAME='localhost')
        self.client.force_login(self.scm.user)

    def create_page(self, site):
        return self.html(reverse('create_delivery_challan', args=[site.project_id])
                         + f'?key={uuid.uuid4()}')

    def edit_page(self, site):
        challan = DeliveryChallan.objects.create(project=site, dc_number='SRCH/1',
                                                 dc_date=date(2026, 12, 1))
        DCLineItem.objects.create(
            challan=challan, boq_category=DCLineItem.SOLAR_MODULES, item_description='Module',
            unit='Nos', ordered_quantity=1)
        return self.html(reverse('delivery_challan_edit', args=[site.project_id, challan.pk]))

    def html(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def run_page(self, html, searches=(), ticks=(('OPX-110', '40'), ('OPX-188', '2.5'))):
        """What the harness saw while it used `html`."""
        scripts = [script for script in re.findall(r'<script>(.*?)</script>', html, re.S)
                   if 'var itemSearch' in script or "getElementById('dclSearch')" in script]
        self.assertEqual(len(scripts), 2)
        job = {'tree': PageTree(html).root, 'scripts': scripts, 'searches': list(searches),
               'items': [row[:3] for row in ACTIVE], 'ticks': ticks}
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, 'job.json').write_text(json.dumps(job), encoding='utf-8')
            Path(folder, 'harness.js').write_text(HARNESS, encoding='utf-8')
            run = subprocess.run(
                ['node', str(Path(folder, 'harness.js')), str(Path(folder, 'job.json'))],
                capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)


@skipUnless(shutil.which('node'), 'Node is not installed')
class WhatIsFoundTests(SearchBase):

    def test_everyday_searches(self):
        seen = self.run_page(self.create_page(self.site), [text for text, *_ in SEARCHES])
        self.assertEqual(len(seen['order']), len(ACTIVE))
        self.assertEqual(seen['after'], seen['order'])   # an empty box shows the list again
        for text, count, first in SEARCHES:
            with self.subTest(typed=text):
                codes, said = seen['found'][text]
                self.assertEqual((len(codes), ' '.join(code[4:] for code in codes[:4])),
                                 (count, first))
                self.assertEqual(said, f'{count} item{"" if count == 1 else "s"} found')

    def test_other_ways_to_write_the_same_thing(self):
        seen = self.run_page(self.create_page(self.site),
                             [text for group in SAME_RESULT for text in group])
        for first, *others in SAME_RESULT:
            self.assertTrue(seen['found'][first][0], first)
            for text in others:
                with self.subTest(typed=text, same_as=first):
                    self.assertEqual(seen['found'][text][0], seen['found'][first][0])

    def test_what_must_not_match(self):
        seen = self.run_page(self.create_page(self.site), [
            '6', 'al', 'cu', '32 sqmm', '32 sq', 'type 2 acdb', 'core', 'pkt', 'copper lug 120', 'conduit 25'])
        found = {text: codes for text, (codes, _said) in seen['found'].items()}
        # A whole number only: not 16Sqmm (OPX-108), and no code with a 6 in it.
        self.assertIn('OPX-106', found['6'])
        for code in ('OPX-108', 'OPX-116', 'OPX-168'):
            self.assertNotIn(code, found['6'])
        # "al" and "cu" as whole words: not installation (the trays), not "Cut Washer".
        self.assertFalse({'OPX-163', 'OPX-061'} & set(found['al']))
        self.assertNotIn('OPX-177', found['cu'])
        self.assertEqual(found['32 sqmm'], [])           # the 32 MM pipes are not sqmm
        self.assertEqual(found['32 sq'], [])
        self.assertNotIn('OPX-044', found['type 2 acdb'])
        self.assertEqual(found['core'], [])              # counts only next to a number
        self.assertEqual(found['pkt'], [])               # units are not searched
        self.assertEqual(found['copper lug 120'], ['OPX-114'])
        self.assertNotIn('OPX-125', found['conduit 25'])

    def test_every_item_by_its_code_name_and_words(self):
        self.assertEqual(len(ACTIVE), 211)
        self.assertEqual(self.run_page(self.create_page(self.site))['missed'], [])

    def test_a_row_on_the_boq_is_found_too(self):
        # Such a row shows what is still needed instead of its unit.
        site = self.make_site('SRCH-2', 'OPEX')
        lug = BOQItemMaster.objects.get(code='OPX-110')
        DesignAssignment.objects.create(project=site, status='released')
        BOQItem.objects.create(
            boq=BOQ.objects.create(project=site), serial_no=1, category=lug.category,
            description=lug.description, item_master=lug, uom=lug.unit, boq_quantity=10)
        seen = self.run_page(self.create_page(site), ['ring lug 35'])
        self.assertEqual(seen['order'][0], 'OPX-110')    # drawn first, in its own group
        self.assertEqual(seen['found']['ring lug 35'][0], ['OPX-110', 'OPX-121'])


@skipUnless(shutil.which('node'), 'Node is not installed')
class SearchingChangesNothingTests(SearchBase):

    def check(self, html):
        seen = self.run_page(html, [text for text, *_ in SEARCHES])
        fields, summary = seen['before']
        self.assertEqual([value for name, value in fields if name.startswith('line_item_qty_')
                          and value], ['40', '2.5'])
        self.assertIn('Cable gland 25', [value for _name, value in fields])
        self.assertEqual(len(summary), 3)
        self.assertIn('OPX-110 35Sqmm*Cu · 40 Nos', summary)
        # The ticked rows really were hidden on the way, and stayed on the challan.
        self.assertGreater(seen['hiddenTicks'], 100)
        self.assertEqual(seen['changedBy'], [])
        self.assertTrue(seen['unchangedAfter'])
        self.assertTrue(seen['openRestored'])
        self.assertEqual(seen['empty'], {
            'atOnce': True, 'count': '0 items found', 'waits': [500], 'later': False,
            'focus': seen['empty']['focus'], 'savedAfter': True, 'gone': True})
        self.assertRegex(seen['empty']['focus'], r'^line_item_typed_\d+$')

    def test_on_the_new_challan_form(self):
        self.check(self.create_page(self.site))

    def test_on_the_edit_challan_form(self):
        self.check(self.edit_page(self.site))


class OneScriptTests(SearchBase):

    def test_both_forms_carry_it_once_and_the_same(self):
        capex = self.make_site('SRCH-3', 'CAPEX')
        pages = [self.create_page(self.site), self.edit_page(self.site), self.create_page(capex)]
        found = [re.findall(r'<script>\s*var itemSearch.*?</script>', page, re.S) for page in pages]
        self.assertEqual([len(scripts) for scripts in found], [1, 1, 1])
        self.assertEqual(len({scripts[0] for scripts in found}), 1)
        for page in pages:
            self.assertIn('placeholder="Try: ring lug 35, cable 16, OPX-059"', page)
            self.assertIn("No item found. Try fewer words, or type it under 'Not in the list' "
                          "below.", page)
            self.assertNotIn('SRCH-1: how a typed search', page)   # the comment stays unserved

    def test_residential_carries_none_of_it(self):
        site = self.make_site('SRCH-R', 'Residential')
        for page in (self.create_page(site), self.edit_page(site)):
            for text in ('itemSearch', 'dclSearch', 'dclEmpty', 'No item found'):
                self.assertNotIn(text, page)
