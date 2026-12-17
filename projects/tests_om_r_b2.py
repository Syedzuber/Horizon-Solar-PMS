"""
OM-R-B2 — the Residential equipment register (docs/om-residential-rulings.md RR-5, RR-4; the
B2 prompt's rulings B2-P1 to B2-P10 and the 5 Dec pre-flight answers).

Built on OM-R-B1's OmFixture: project A is Residential, Active and commissioned (an O&M
candidate) with pm_a / coord_a / se_a; project B is Residential and Active but not
commissioned (no candidate) with pm_b; `sayan` is the O&M head (PM, is_om).

  T1  every database check, the partial unique (normalised serial + type among active
      items, across sites, free again after void)
  B2-P2  warranty start = override / active handover's commissioning date / none, and it
      follows a handover being recorded, withdrawn and re-recorded with no write to items
  B2-P4  edit: PM, coordinator, O&M head, Admin; refused: SE, BD, Finance, CEO, System
      Admin, another site's PM. View: every viewer of the site
  B2-P6 / P7  upload all-or-nothing with every refusal reason, add-only, the 2,000-row cap,
      the cross-site message, Excel number serials, the template
  B2-P8  edits write change rows; type and serial are not editable; void and re-add
  T3 / T5  query counts flat in the number of items; the card's count line
"""

from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook, load_workbook

from . import om_equipment as eq
from . import permissions as P
from .models import (
    Project, ResidentialEquipment, ResidentialEquipmentChange, ResidentialEquipmentUpload,
)
from .tests_om_r_b1 import OmFixture
from .tests_residential_baseline import _client_for

E = ResidentialEquipment
XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


def _xlsx(rows, header=eq.UPLOAD_COLUMNS, sheet=eq.UPLOAD_SHEET, name='serials.xlsx'):
    """An in-memory .xlsx: `header` then `rows`, each row a list of raw cell values (so a
    test can put a real number in the Serial cell, as Excel would)."""
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    if header is not None:
        ws.append(list(header))
    for row in rows:
        ws.append(list(row))
    buffer = BytesIO()
    wb.save(buffer)
    return SimpleUploadedFile(name, buffer.getvalue(), content_type=XLSX)


def _panel(serial, rating=545, years=12, perf=25):
    return ['Panel', 'Waaree', 'WSMDi-545', serial, rating, years, perf, None, None]


class EquipmentFixture(OmFixture):

    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()

    def url(self, name, project=None, *args):
        return reverse(name, args=[(project or self.project_a).project_id, *args])

    def make(self, project=None, item_type=E.PANEL, serial='S-1', **kw):
        """Insert directly (constraint tests and fixtures), as only a writer would."""
        kw.setdefault('meter_kind', E.METER_NET if item_type == E.METER else '')
        kw.setdefault('note', 'Junction box' if item_type == E.OTHER else '')
        return E.objects.create(project=project or self.project_a, item_type=item_type,
                                serial=serial, serial_normalised=E.normalise_serial(serial),
                                created_by=self.pm_a, **kw)

    def add(self, actor=None, project=None, **data):
        data = {'item_type': 'panel', 'meter_kind': '', 'serial': 'P-0001', 'make': 'Waaree',
                'model': 'WSMDi', 'rating': '545', 'warranty_years': '12',
                'performance_warranty_years': '25', 'warranty_start_override': '',
                'note': '', **data}
        return _client_for(actor or self.pm_a).post(self.url('om_equipment_add', project),
                                                    data)

    def upload(self, rows=None, actor=None, file=None, **kw):
        file = file or _xlsx(rows, **kw)
        return _client_for(actor or self.pm_a).post(self.url('om_equipment_upload'),
                                                    {'file': file})

    def register(self, actor=None, project=None, **params):
        return _client_for(actor or self.pm_a).get(self.url('om_equipment_register', project),
                                                   params)


# ---------------------------------------------------------------------------
# T1 — database checks
# ---------------------------------------------------------------------------
class EquipmentConstraintTests(EquipmentFixture):

    def assertRefused(self, **kw):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make(**kw)

    def test_partial_unique_on_type_and_normalised_serial_across_sites(self):
        self.make(serial='AB 12')
        self.assertRefused(serial='ab12')                       # same, normalised
        self.assertRefused(project=self.project_b, serial='AB12')  # across sites
        self.make(item_type=E.INVERTER, serial='AB12')          # another type is fine

    def test_a_voided_serial_is_free_again(self):
        item = self.make(serial='AB12')
        E.objects.filter(pk=item.pk).update(voided_at=timezone.now(), voided_by=self.pm_a,
                                            void_note='wrong type')
        self.make(serial='AB12')
        self.assertEqual(E.objects.filter(serial_normalised='AB12').count(), 2)

    def test_void_is_when_who_and_why_together(self):
        self.assertRefused(voided_at=timezone.now(), voided_by=self.pm_a)  # no note
        self.assertRefused(voided_at=timezone.now(), void_note='x')        # no who
        self.assertRefused(void_note='x')                                  # not voided

    def test_meter_kind_exactly_on_meters(self):
        self.assertRefused(item_type=E.METER, meter_kind='')
        self.assertRefused(item_type=E.PANEL, meter_kind=E.METER_NET)
        self.make(item_type=E.METER, serial='M-1', meter_kind=E.METER_GENERATION)

    def test_performance_warranty_on_panels_only(self):
        self.assertRefused(item_type=E.INVERTER, performance_warranty_years=10)
        self.make(serial='P-2', performance_warranty_years=25)

    def test_other_needs_its_description(self):
        self.assertRefused(item_type=E.OTHER, note='')

    def test_rating_positive_and_not_on_meters_or_other(self):
        self.assertRefused(item_type=E.METER, rating=Decimal('5'))
        self.assertRefused(item_type=E.OTHER, rating=Decimal('5'))
        self.assertRefused(rating=Decimal('0'))
        self.make(item_type=E.BATTERY, serial='B-1', rating=Decimal('10.24'))

    def test_warranty_years_between_1_and_40(self):
        for years in (0, 41):
            self.assertRefused(warranty_years=years)
            self.assertRefused(performance_warranty_years=years)
        self.make(serial='P-3', warranty_years=40, performance_warranty_years=1)

    def test_override_not_before_2020_and_serial_required_and_type_valid(self):
        self.assertRefused(warranty_start_override=date(2019, 12, 31))
        self.assertRefused(serial='')
        self.assertRefused(item_type='kettle')

    def test_upload_and_change_rows(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            ResidentialEquipmentUpload.objects.create(project=self.project_a,
                                                      uploaded_by=self.pm_a,
                                                      filename='x.xlsx', rows_added=0)
        item = self.make()
        with self.assertRaises(IntegrityError), transaction.atomic():
            ResidentialEquipmentChange.objects.create(equipment=item, field='serial',
                                                      old_value='a', new_value='b',
                                                      changed_by=self.pm_a)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ResidentialEquipmentChange.objects.create(equipment=item, field='make',
                                                      old_value='a', new_value='a',
                                                      changed_by=self.pm_a)

    def test_normalise_serial(self):
        self.assertEqual(E.normalise_serial('  ab 12\tcd '), 'AB12CD')


# ---------------------------------------------------------------------------
# B2-P2 — warranty start
# ---------------------------------------------------------------------------
class WarrantyStartTests(EquipmentFixture):

    def start(self, item):
        return eq.warranty_start(item, eq.active_handover_for_warranty(self.project_a))

    def test_none_then_handover_then_withdrawn_then_re_recorded(self):
        item = self.make()
        own = self.make(serial='P-OWN', warranty_start_override=date(2025, 3, 1))
        self.assertEqual(self.start(item), (None, 'none'))
        self.assertContains(self.register(), 'Warranty starts at handover — not recorded yet')

        first = self.today - timedelta(days=10)
        self.record(commissioning_date=first.isoformat())
        self.assertEqual(self.start(item), (first, 'handover'))
        self.assertEqual(self.start(own), (date(2025, 3, 1), 'override'))
        self.assertContains(self.register(), "Warranty starts on the handover's commissioning date")

        self.withdraw()
        self.assertEqual(self.start(item), (None, 'none'))

        # CX-B3 (P4): the first record stored its date on the site, so a re-record takes
        # the site's date and a different typed one is ignored (one date).
        second = self.today - timedelta(days=3)
        self.record(commissioning_date=second.isoformat())
        self.assertEqual(self.start(item), (first, 'handover'))
        # No write to items at any point: B2-P2's "computed, not copied".
        item.refresh_from_db()
        self.assertIsNone(item.warranty_start_override)
        self.assertFalse(ResidentialEquipmentChange.objects.exists())

    def test_items_survive_a_withdrawn_and_re_recorded_handover(self):
        self.record()
        self.make()
        self.withdraw()
        self.record()
        self.assertEqual(E.objects.filter(project=self.project_a, voided_at=None).count(), 1)


# ---------------------------------------------------------------------------
# B2-P4 — who may view and who may edit
# ---------------------------------------------------------------------------
class EquipmentPermissionTests(EquipmentFixture):

    def test_who_may_edit(self):
        for profile in (self.pm_a, self.coord_a, self.sayan, self.admin):
            with self.subTest(user=profile.user.username):
                self.assertTrue(P.user_can_edit_residential_equipment(profile.user,
                                                                      self.project_a))
                self.assertEqual(_client_for(profile).get(self.url('om_equipment_add'))
                                 .status_code, 200)
        for profile in (self.se_a, self.bd, self.finance, self.ceo, self.scm, self.sysadmin):
            with self.subTest(user=profile.user.username):
                self.assertFalse(P.user_can_edit_residential_equipment(profile.user,
                                                                       self.project_a))
                self.assertEqual(_client_for(profile).get(self.url('om_equipment_add'))
                                 .status_code, 403)
                self.assertEqual(self.add(actor=profile).status_code, 403)
        # Another site's PM cannot see this site at all.
        self.assertEqual(_client_for(self.pm_b).get(self.url('om_equipment_add')).status_code,
                         404)
        self.assertFalse(E.objects.exists())

    def test_each_editor_adds(self):
        for n, profile in enumerate((self.pm_a, self.coord_a, self.sayan, self.admin)):
            with self.subTest(user=profile.user.username):
                self.assertEqual(self.add(actor=profile, serial=f'P-{n}').status_code, 302)
        self.assertEqual(E.objects.count(), 4)

    def test_who_may_view(self):
        self.make()
        for profile in (self.pm_a, self.se_a, self.bd, self.finance, self.ceo, self.sayan):
            with self.subTest(user=profile.user.username):
                page = self.register(actor=profile)
                self.assertEqual(page.status_code, 200)
                self.assertContains(page, 'S-1')
        self.assertNotContains(self.register(actor=self.se_a), 'id="equipment-add-btn"')
        self.assertContains(self.register(), 'id="equipment-add-btn"')
        self.assertEqual(self.register(actor=self.pm_b).status_code, 404)

    def test_not_a_candidate_is_read_only(self):
        # Project B: Residential and Active, but not commissioned.
        page = self.register(actor=self.pm_b, project=self.project_b)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'id="equipment-read-only"')
        self.assertNotContains(page, 'id="equipment-add-btn"')
        self.assertEqual(self.add(actor=self.pm_b, project=self.project_b).status_code, 403)
        self.assertEqual(self.add(actor=self.admin, project=self.project_b).status_code, 403)

    def test_leaving_active_makes_it_read_only_and_deleted_is_404(self):
        self.make()
        Project.objects.filter(pk=self.project_a.pk).update(status='On Hold')
        page = self.register()
        self.assertContains(page, 'id="equipment-read-only"')
        self.assertContains(page, 'S-1')
        self.assertEqual(self.add().status_code, 403)
        Project.objects.filter(pk=self.project_a.pk).update(is_deleted=True)
        self.assertEqual(self.register().status_code, 404)
        self.assertEqual(self.register(actor=self.admin).status_code, 404)

    def test_residential_only(self):
        opex = Project.objects.create(customer_name='Rooftop', project_type='OPEX',
                                      status='Active', assigned_pm=self.pm_a)
        for name in ('om_equipment_register', 'om_equipment_add', 'om_equipment_upload',
                     'om_equipment_template'):
            with self.subTest(url=name):
                self.assertEqual(_client_for(self.admin).get(self.url(name, opex)).status_code,
                                 404)
        self.assertFalse(P.user_can_edit_residential_equipment(self.admin.user, opex))
        self.assertFalse(P.user_can_view_residential_equipment(self.admin.user, opex))

    def test_om_flag_opens_no_execution_gate(self):
        # RR-4: the O&M head edits the register; nothing about the flag changed task gates.
        self.assertFalse(P.user_works_on_site(self.sayan.user, self.project_a))


# ---------------------------------------------------------------------------
# Add / edit / void (B2-P3, B2-P5, B2-P8)
# ---------------------------------------------------------------------------
class EquipmentWriterTests(EquipmentFixture):

    def test_add_normalises_and_refuses_a_clash_naming_the_site(self):
        self.make(project=self.project_b, serial='XY-99')
        response = self.add(serial='xy-99 ')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'already registered as an active panel on site '
                                      f'{self.project_b.project_id}')
        self.assertEqual(self.add(serial='xy 100').status_code, 302)
        item = E.objects.get(project=self.project_a)
        self.assertEqual((item.serial, item.serial_normalised), ('xy 100', 'XY100'))
        self.assertContains(self.add(serial='XY100'), 'on this site')

    def test_type_rules_in_the_form(self):
        r = self.add(item_type='other', serial='O-1', note='')
        self.assertContains(r, 'Describe the item in the note')
        r = self.add(item_type='meter', serial='M-1', meter_kind='')
        self.assertContains(r, 'net meter or a generation meter')
        r = self.add(warranty_years='41')
        self.assertContains(r, 'between 1 and 40')
        r = self.add(rating='abc')
        self.assertContains(r, 'is not a number')
        r = self.add(warranty_start_override=(self.today + timedelta(days=1)).isoformat())
        self.assertContains(r, 'Enter a warranty start between')
        self.assertFalse(E.objects.exists())
        # Hidden fields for a type are dropped, not refused: a meter posted with a rating.
        self.assertEqual(self.add(item_type='meter', serial='M-2', meter_kind='net',
                                  rating='5', performance_warranty_years='25').status_code, 302)
        meter = E.objects.get()
        self.assertEqual((meter.rating, meter.performance_warranty_years), (None, None))

    def test_edit_writes_one_change_row_per_changed_field(self):
        item = self.make(rating=Decimal('545'), warranty_years=None, make='Waaree')
        url = self.url('om_equipment_edit', None, item.pk)
        response = _client_for(self.coord_a).post(url, {
            'make': 'Waaree', 'model': '', 'rating': '545', 'warranty_years': '12',
            'performance_warranty_years': '', 'warranty_start_override': '', 'note': '',
            # Ignored: not fields on the edit form.
            'serial': 'CHANGED', 'item_type': 'inverter'})
        self.assertEqual(response.status_code, 302)
        item.refresh_from_db()
        self.assertEqual((item.serial, item.item_type, item.warranty_years),
                         ('S-1', E.PANEL, 12))
        changes = list(item.changes.all())
        self.assertEqual([(c.field, c.old_value, c.new_value, c.changed_by_id) for c in changes],
                         [('warranty_years', '', '12', self.coord_a.pk)])
        # Unchanged values (545 typed against 545.00 stored) write nothing.
        _client_for(self.pm_a).post(url, {'make': 'Waaree', 'rating': '545.00',
                                          'warranty_years': '12'})
        self.assertEqual(item.changes.count(), 1)
        self.assertContains(_client_for(self.pm_a).get(url), 'Warranty years')

    def test_void_needs_a_note_frees_the_serial_and_blocks_edits(self):
        item = self.make(serial='P-9')
        url = self.url('om_equipment_void', None, item.pk)
        self.assertContains(_client_for(self.pm_a).post(url, {'void_note': '  '}),
                            'This field is required')
        self.assertEqual(_client_for(self.pm_a).post(url, {'void_note': 'Typed wrong'})
                         .status_code, 302)
        item.refresh_from_db()
        self.assertEqual((item.voided_by, item.void_note), (self.pm_a, 'Typed wrong'))
        with self.assertRaises(eq.EquipmentRefused):
            eq.void_equipment(self.project_a, self.pm_a.user, item.pk, 'again')
        # Not editable once voided.
        _client_for(self.pm_a).post(self.url('om_equipment_edit', None, item.pk),
                                    {'make': 'New'})
        item.refresh_from_db()
        self.assertEqual(item.make, '')
        # The serial is free again.
        self.assertEqual(self.add(serial='P-9').status_code, 302)
        page = self.register()
        self.assertContains(page, 'Show voided (1)')

    def test_search_by_serial(self):
        self.make(serial='ABC-111')
        self.make(serial='XYZ-222')
        # Case and spaces are ignored (B2-P5's normalisation); part of a serial matches.
        page = self.register(q=' abc- 1').content.decode()
        self.assertIn('ABC-111', page)
        self.assertNotIn('XYZ-222', page)


# ---------------------------------------------------------------------------
# T4 — the Excel upload (B2-P6, B2-P7)
# ---------------------------------------------------------------------------
class EquipmentUploadTests(EquipmentFixture):

    def test_thirty_panels_an_inverter_and_a_meter(self):
        rows = [_panel(f'WS{n:05d}') for n in range(30)]
        rows += [['Inverter', 'Growatt', 'MIN 5000', 'INV-1', 5, 10, None, None, None],
                 ['Net meter', 'Secure', 'Apex', 'NM-1', None, None, None, '01-12-2026', None]]
        response = self.upload(rows)
        self.assertEqual(response.status_code, 302)
        upload = ResidentialEquipmentUpload.objects.get()
        self.assertEqual((upload.rows_added, upload.filename, upload.uploaded_by),
                         (32, 'serials.xlsx', self.pm_a))
        self.assertEqual(upload.items.count(), 32)
        meter = E.objects.get(item_type=E.METER)
        self.assertEqual((meter.meter_kind, meter.warranty_start_override),
                         (E.METER_NET, date(2026, 12, 1)))
        done = _client_for(self.pm_a).get(response['Location'])
        self.assertContains(done, '32 items added from serials.xlsx')

    def test_every_bad_row_is_listed_and_nothing_is_added(self):
        self.make(project=self.project_b, serial='TAKEN-1')
        rows = [
            _panel('GOOD-1'),                                               # row 2
            ['Panel', None, None, None, 545, 12, None, None, None],         # 3 missing serial
            ['Kettle', None, None, 'K-1', None, None, None, None, None],    # 4 unknown type
            _panel('DUP-1'),                                                # 5
            _panel(' dup -1'),                                              # 6 duplicate of 5
            _panel('TAKEN-1'),                                              # 7 on site B
            _panel('BAD-N', rating='abc'),                                  # 8 bad number
            _panel(1.23456789012345e17),                                    # 9 Excel number
            _panel('1.2E+15'),                                              # 10 scientific text
            ['Meter', None, None, 'M-1', None, None, None, None, None],     # 11 no kind
        ]
        response = self.upload(rows)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(E.objects.filter(project=self.project_a).exists())
        self.assertFalse(ResidentialEquipmentUpload.objects.exists())
        errors = dict(response.context['row_errors'])
        self.assertEqual(sorted(errors), [3, 4, 6, 7, 8, 9, 10, 11])
        self.assertIn('missing serial', errors[3])
        self.assertTrue(errors[4][0].startswith('unknown type "Kettle"'))
        self.assertIn('duplicate of row 5 in this file', errors[6])
        self.assertIn(f'on site {self.project_b.project_id}', errors[7][0])
        self.assertIn('is not a number', errors[8][0])
        self.assertIn('format the Serial column as Text', errors[9][0])
        self.assertIn('format the Serial column as Text', errors[10][0])
        self.assertIn('Net meter or Generation meter', errors[11][0])
        self.assertContains(response, 'Row 7:')

    def test_number_serials_of_fifteen_digits_or_fewer_are_kept(self):
        self.assertEqual(self.upload([_panel(123456789012345), _panel(42.0)]).status_code, 302)
        self.assertEqual(sorted(E.objects.values_list('serial', flat=True)),
                         ['123456789012345', '42'])

    def test_add_only(self):
        existing = self.make(serial='KEEP-1', make='Original')
        response = self.upload([['Panel', 'Changed', None, 'KEEP-1', 545, 12, 25, None, None]])
        self.assertEqual(response.status_code, 200)
        self.assertIn('on this site', response.context['row_errors'][0][1][0])
        existing.refresh_from_db()
        self.assertEqual(existing.make, 'Original')
        self.assertEqual(E.objects.count(), 1)

    def test_file_level_refusals(self):
        self.assertContains(self.upload([_panel('A')], header=('Serial', 'Type')),
                            'must be exactly these headings, in this order: Type, Make')
        self.assertIn("no sheet named Equipment (found: 'Sheet1')",
                      self.upload([_panel('A')], sheet='Sheet1').context['file_error'])
        self.assertContains(self.upload([]), 'headings but no rows')
        rows = [_panel(f'C{n}') for n in range(eq.UPLOAD_MAX_ROWS + 1)]
        self.assertContains(self.upload(rows), f'the limit is {eq.UPLOAD_MAX_ROWS}')
        not_xlsx = SimpleUploadedFile('serials.csv', b'Type,Serial', content_type='text/csv')
        self.assertContains(self.upload(file=not_xlsx), 'Upload an Excel .xlsx file')
        self.assertFalse(E.objects.exists())

    def test_the_cap_itself_is_accepted_and_blank_rows_skipped(self):
        rows = [_panel(f'C{n}') for n in range(eq.UPLOAD_MAX_ROWS)]
        rows.insert(10, [None] * 9)
        result = eq.parse_equipment_workbook(_xlsx(rows), self.project_a)
        self.assertEqual((result.file_error, result.row_errors, len(result.items)),
                         ('', [], eq.UPLOAD_MAX_ROWS))

    def test_refused_for_non_editors(self):
        for profile in (self.se_a, self.bd, self.finance):
            with self.subTest(user=profile.user.username):
                self.assertEqual(self.upload([_panel('A')], actor=profile).status_code, 403)
        self.assertFalse(E.objects.exists())

    def test_template(self):
        response = _client_for(self.pm_a).get(self.url('om_equipment_template'))
        self.assertEqual(response['Content-Type'], XLSX)
        wb = load_workbook(BytesIO(response.content))
        self.assertEqual(wb.sheetnames, [eq.UPLOAD_SHEET, eq.INSTRUCTIONS_SHEET])
        ws = wb[eq.UPLOAD_SHEET]
        self.assertEqual([c.value for c in ws[1]], list(eq.UPLOAD_COLUMNS))
        self.assertEqual([ws.cell(row=r, column=1).value for r in range(2, 7)],
                         ['Panel', 'Inverter', 'Net meter', 'Battery', 'Other'])
        for r in (2, eq.UPLOAD_MAX_ROWS + 1):
            self.assertEqual(ws.cell(row=r, column=eq.SERIAL_COL + 1).number_format, '@')
        self.assertIn('WHY THE SERIAL COLUMN IS FORMATTED AS TEXT',
                      [row[0] for row in wb[eq.INSTRUCTIONS_SHEET].iter_rows(values_only=True)])
        # Uploaded as downloaded, the example rows refuse the file.
        result = self.upload(file=SimpleUploadedFile('t.xlsx', response.content,
                                                     content_type=XLSX))
        self.assertEqual(len(result.context['row_errors']), 5)
        self.assertContains(result, "the template&#x27;s example row")
        self.assertEqual(_client_for(self.se_a).get(self.url('om_equipment_template'))
                         .status_code, 403)


# ---------------------------------------------------------------------------
# T3 / T5 — query counts and the card
# ---------------------------------------------------------------------------
class EquipmentPageTests(EquipmentFixture):

    def count(self, url, actor=None):
        client = _client_for(actor or self.pm_a)
        client.get(url)  # warm per-session caches
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(client.get(url).status_code, 200)
        return len(ctx.captured_queries)

    def add_panels(self, start, n):
        E.objects.bulk_create([
            E(project=self.project_a, item_type=E.PANEL, serial=f'Q{i}',
              serial_normalised=f'Q{i}', rating=Decimal('545'), created_by=self.pm_a)
            for i in range(start, start + n)])

    def test_register_query_count_is_flat_in_the_number_of_panels(self):
        self.record()
        self.make(item_type=E.INVERTER, serial='INV')
        void = self.make(serial='GONE')
        E.objects.filter(pk=void.pk).update(voided_at=timezone.now(), voided_by=self.pm_a,
                                            void_note='x')
        self.add_panels(0, 5)
        url = self.url('om_equipment_register')
        actors = (self.pm_a, self.se_a)  # an editor and a read-only viewer
        five = {a.role: self.count(url, a) for a in actors}
        self.add_panels(5, 195)
        two_hundred = {a.role: self.count(url, a) for a in actors}
        print(f'\nOM-R-B2 register queries: 5 panels {five}, 200 panels {two_hundred}')
        self.assertEqual(five, two_hundred)

    def test_panels_scroll_above_eleven_rows(self):
        self.add_panels(0, 11)
        self.assertNotContains(self.register(), 'id="equipment-panels-scroll"')
        self.add_panels(11, 1)
        self.assertContains(self.register(), 'id="equipment-panels-scroll"')

    def test_capacity_line(self):
        # Fixture DC capacity is the baseline's; set it to match 10 x 500 Wp = 5 kWp.
        Project.objects.filter(pk=self.project_a.pk).update(dc_capacity_kw=Decimal('5.00'))
        E.objects.bulk_create([E(project=self.project_a, item_type=E.PANEL, serial=f'R{i}',
                                 serial_normalised=f'R{i}', rating=Decimal('500'),
                                 created_by=self.pm_a) for i in range(10)])
        self.assertContains(self.register(), '10 × 500 Wp')
        self.assertContains(self.register(), "matches the site's DC capacity of 5 kWp")
        Project.objects.filter(pk=self.project_a.pk).update(dc_capacity_kw=Decimal('5.50'))
        self.assertContains(self.register(), '>differs<')
        for dc in (Decimal('0'), None):
            Project.objects.filter(pk=self.project_a.pk).update(dc_capacity_kw=dc)
            self.assertContains(self.register(), 'DC capacity not set')
        self.make(serial='NO-RATING')
        self.assertContains(self.register(), '1 panel has no rating')

    def test_capacity_line_groups_mixed_ratings(self):
        panels = [E(item_type=E.PANEL, rating=Decimal('545')) for _ in range(20)]
        panels += [E(item_type=E.PANEL, rating=Decimal('550')) for _ in range(10)]
        line = eq.capacity_line(panels, Decimal('16.40'))
        self.assertEqual(line['groups'], [(20, Decimal('545')), (10, Decimal('550'))])
        self.assertEqual((line['total'], line['state']), (Decimal('16.4'), 'matches'))

    def test_card_line_and_overview_query_count_flat(self):
        overview = reverse('project_overview', args=[self.project_a.project_id])
        page = _client_for(self.pm_a).get(overview)
        self.assertContains(page, 'No equipment recorded yet')
        self.assertContains(page, self.url('om_equipment_register'))
        self.make(serial='P-1')
        self.make(item_type=E.METER, serial='M-1')
        page = _client_for(self.se_a).get(overview)
        self.assertContains(page, 'Equipment: 1 panel, 0 inverters, 1 meter')
        few = self.count(overview)
        self.add_panels(0, 50)
        self.assertEqual(self.count(overview), few)
