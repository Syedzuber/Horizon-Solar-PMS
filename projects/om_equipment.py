"""
O&M Residential equipment register — OM-R-B2 (docs/om-residential-rulings.md RR-5, RR-4;
the B2 prompt's rulings B2-P1 to B2-P10 and the 5 Dec pre-flight answers).

What is installed at each Residential site — panels one row per serial, inverters,
net / generation meters, batteries and other items — with each item's warranty, so B3's
warranty tickets can claim against a specific item.

ANCHORED ON THE PROJECT (B2-P1). Items are added on any Residential O&M candidate
(permissions.om_residential_candidate: Active, commissioned or handed over), before or
after the handover record exists. Elsewhere — a site not yet commissioned, one that left
Active — the register is read-only (answer 4); a deleted site is a 404 like every other
site screen.

WARRANTY START IS COMPUTED (B2-P2): warranty_start() reads the item's override, else the
ACTIVE handover's commissioning date, else none. The handover is read once per page.

THE ONLY WRITERS of ResidentialEquipment, ResidentialEquipmentChange and
ResidentialEquipmentUpload: add_equipment(), edit_equipment(), void_equipment() and
import_equipment(). No ActivityLog lines (answer 11): the change rows, the void fields and
the upload record are the register's own history, and equipment edits are deliberately not
site activity.

THE EXCEL UPLOAD (B2-P6, B2-P7). The DW-7 BOQ reader (views._parse_boq_workbook) reads only
a "BOQ" sheet with Code / Quantity columns and a catalogue-sized row cap, so it cannot be
reused unchanged (pre-flight answer 1). This module has its own parser and imports, unchanged,
only views._bulk_cell_to_str (Excel cell -> text) and views.BOQ_UPLOAD_MAX_BYTES (the 5 MB
cap). The Serial cell is checked BEFORE _bulk_cell_to_str sees it, because that helper turns
a float like 1.23456789012345E+15 into plain digits and would hide the lost precision.

A separate module from views.py, as om_residential.py is: its own screens and URLs. It
imports views at the top (for _active_project and the two Excel pieces); views never imports
it. om_residential imports it for the card's count line.
"""

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import Count
from django.http import Http404, HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from .decorators import login_required
from .forms import (
    ResidentialEquipmentEditForm, ResidentialEquipmentForm, ResidentialEquipmentUploadForm,
    ResidentialEquipmentVoidForm, check_warranty_start, parse_equipment_rating,
    parse_warranty_years, residential_equipment_type_errors,
)
from .models import (
    Project, ResidentialEquipment, ResidentialEquipmentChange, ResidentialEquipmentUpload,
    ResidentialHandover,
)
from .permissions import (
    om_residential_candidate, user_can_edit_residential_equipment,
    user_can_view_residential_equipment,
)
from .site_pm import refuse_site_view_404
from .views import BOQ_UPLOAD_MAX_BYTES, _active_project, _bulk_cell_to_str

E = ResidentialEquipment

#: B2-P6: the most data rows one file may carry (blank rows are not counted).
UPLOAD_MAX_ROWS = 2000

#: B2-P7: the data sheet, read by name (ignoring case and surrounding spaces), and the
#: columns in the one order the upload accepts (edge case: another order is refused with
#: this list, rather than guessed at).
UPLOAD_SHEET = 'Equipment'
INSTRUCTIONS_SHEET = 'Instructions'
UPLOAD_COLUMNS = ('Type', 'Make', 'Model', 'Serial', 'Rating', 'Warranty years',
                  'Performance warranty years', 'Warranty start', 'Note')
SERIAL_COL = UPLOAD_COLUMNS.index('Serial')

#: The Type column's words. A meter is written with its kind, so the B2-P7 column list
#: needs no separate meter-kind column (answer 8: every meter has one).
TYPE_WORDS = {
    'panel':            (E.PANEL, ''),
    'inverter':         (E.INVERTER, ''),
    'net meter':        (E.METER, E.METER_NET),
    'generation meter': (E.METER, E.METER_GENERATION),
    'battery':          (E.BATTERY, ''),
    'other':            (E.OTHER, ''),
}
TYPE_WORDS_TEXT = 'Panel, Inverter, Net meter, Generation meter, Battery or Other'

#: The template's example rows carry serials starting with this, and the upload refuses
#: them, so a template uploaded with its examples left in adds nothing by accident.
EXAMPLE_PREFIX = 'EXAMPLE'

#: Answer 1: a number in the Serial cell is accepted only as a whole number of at most 15
#: digits — the most Excel stores exactly. Anything else lost digits on the way in.
SERIAL_MAX_DIGITS = 15
SERIAL_AS_TEXT = 'format the Serial column as Text'
_SCIENTIFIC = re.compile(r'^[+-]?\d+(\.\d+)?[eE][+-]?\d+$')

#: Above this many panels the table scrolls inside its own box, the BOQ box's rule
#: (site_drawings_views.BOQ_SCROLL_ROWS).
REGISTER_SCROLL_ROWS = 11

#: B2-P9: kWp difference at or above which the panel total "differs" from the site's DC
#: capacity (dc_capacity_kw has two decimals).
CAPACITY_TOLERANCE_KWP = Decimal('0.01')

STARTS_AT_HANDOVER = 'Starts at handover — not recorded yet'
NOT_A_CANDIDATE = ('Read-only: equipment can be added or changed only while this site is '
                   'Active and commissioned or handed over.')


class EquipmentRefused(Exception):
    """A writer refused. str(exc) is the message for the person."""


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------

def active_handover_for_warranty(project):
    """The site's active ResidentialHandover (only the date the warranty needs), or None.
    ONE query; callers read it once per page and pass it to warranty_start() per item."""
    return (ResidentialHandover.objects
            .filter(project=project, withdrawn_at__isnull=True)
            .only('pk', 'project_id', 'commissioning_date')
            .first())


def warranty_start(item, handover):
    """B2-P2: (date or None, source) for `item`. Source is 'override' (the item's own
    date), 'handover' (the active handover's commissioning date) or 'none'. No query:
    `handover` is active_handover_for_warranty()'s answer, read once per page."""
    if item.warranty_start_override:
        return item.warranty_start_override, 'override'
    if handover is not None:
        return handover.commissioning_date, 'handover'
    return None, 'none'


def equipment_counts(project):
    """{item_type: active count} for `project`. ONE grouped query — the Handover & AMC
    card's whole cost (T5: at most +1 on the overview)."""
    return dict(ResidentialEquipment.objects
                .filter(project=project, voided_at__isnull=True)
                .values_list('item_type')
                .annotate(n=Count('pk'))
                .order_by())


def _plural(n, word):
    return f'{n} {word}' if n == 1 else f'{n} {word}s'


def equipment_count_parts(counts):
    """The card's words (T5): panels, inverters and meters always, batteries and other
    items only when there are some; [] when nothing is recorded."""
    if not any(counts.values()):
        return []
    parts = [_plural(counts.get(E.PANEL, 0), 'panel'),
             _plural(counts.get(E.INVERTER, 0), 'inverter'),
             _plural(counts.get(E.METER, 0), 'meter')]
    if counts.get(E.BATTERY):
        parts.append(_plural(counts[E.BATTERY], 'battery').replace('batterys', 'batteries'))
    if counts.get(E.OTHER):
        parts.append(_plural(counts[E.OTHER], 'other item'))
    return parts


def _kwp(watts):
    """Watts -> kWp as a Decimal with no trailing zeros beyond two decimals."""
    return (watts / Decimal(1000)).quantize(Decimal('0.001')).normalize()


def capacity_line(panels, dc_capacity_kw):
    """B2-P9, answer 13 — warn only, never blocks. From the ACTIVE panels:

      groups   [(count, rating Wp)] by rating, largest group first
      total    their kWp (None when there are no rated panels)
      unrated  panels with no rating; while any exist the comparison is skipped
      dc       the site's dc_capacity_kw, or None when it is empty or 0 ("not set")
      state    'no_panels' | 'unrated' | 'dc_not_set' | 'matches' | 'differs'
    """
    rated = Counter(p.rating for p in panels if p.rating is not None)
    unrated = sum(1 for p in panels if p.rating is None)
    groups = sorted(rated.items(), key=lambda kv: (-kv[1], kv[0]))
    groups = [(n, rating) for rating, n in groups]
    total = _kwp(sum((n * r for n, r in groups), Decimal(0))) if groups else None
    dc = dc_capacity_kw if dc_capacity_kw else None
    if not panels:
        state = 'no_panels'
    elif unrated:
        state = 'unrated'
    elif dc is None:
        state = 'dc_not_set'
    elif abs(total - dc) >= CAPACITY_TOLERANCE_KWP:
        state = 'differs'
    else:
        state = 'matches'
    return {'groups': groups, 'total': total, 'unrated': unrated, 'dc': dc, 'state': state}


def _clash_lookup(keys):
    """{(item_type, serial_normalised): project_id} for every key already held by an
    ACTIVE item on any site (B2-P5). ONE query whatever the number of keys."""
    if not keys:
        return {}
    serials = {serial for _type, serial in keys}
    rows = (ResidentialEquipment.objects
            .filter(voided_at__isnull=True, serial_normalised__in=serials)
            .values_list('item_type', 'serial_normalised', 'project__project_id'))
    return {(t, s): pid for t, s, pid in rows if (t, s) in keys}


def _clash_message(serial, item_type, other_site, project):
    label = dict(E.TYPE_CHOICES)[item_type].lower()
    where = 'on this site' if other_site == project.project_id else f'on site {other_site}'
    return f'Serial {serial} is already registered as an active {label} {where}.'


# ---------------------------------------------------------------------------
# Writers — the only writers of the three equipment tables
# ---------------------------------------------------------------------------

def _lock_site_for_edit(project, user):
    """Lock the project row and re-ask the edit permission under it, so the candidate
    state and the person's right are read at the moment of writing (the handover writer
    locks the same row, so a handover and an equipment write never interleave)."""
    locked = Project.objects.select_for_update().get(pk=project.pk)
    # B2-P4 / answer 4: who may edit and on which sites is in the helper's docstring.
    if not user_can_edit_residential_equipment(user, locked):
        if not om_residential_candidate(locked):
            raise EquipmentRefused(NOT_A_CANDIDATE)
        raise EquipmentRefused('You cannot change the equipment register on this site.')
    return locked


def add_equipment(project, user, cleaned):
    """Add one item from ResidentialEquipmentForm's cleaned_data. Returns the item.
    Raises EquipmentRefused for the permission, a non-candidate site, or a serial already
    active on any site (named)."""
    serial = cleaned['serial']
    normalised = E.normalise_serial(serial)
    with transaction.atomic():
        _lock_site_for_edit(project, user)
        clash = _clash_lookup({(cleaned['item_type'], normalised)})
        if clash:
            raise EquipmentRefused(_clash_message(serial, cleaned['item_type'],
                                                  next(iter(clash.values())), project))
        try:
            # A savepoint, so the unique constraint firing (two people adding the same
            # serial in the same instant) becomes a refusal, not a broken transaction.
            with transaction.atomic():
                return ResidentialEquipment.objects.create(
                    project=project, item_type=cleaned['item_type'],
                    meter_kind=cleaned.get('meter_kind') or '',
                    make=cleaned.get('make', ''), model=cleaned.get('model', ''),
                    serial=serial, serial_normalised=normalised,
                    rating=cleaned.get('rating'),
                    warranty_years=cleaned.get('warranty_years'),
                    performance_warranty_years=cleaned.get('performance_warranty_years'),
                    warranty_start_override=cleaned.get('warranty_start_override'),
                    note=cleaned.get('note', ''),
                    created_by=user.profile)
        except IntegrityError:
            raise EquipmentRefused(f'Serial {serial} was registered by someone else just '
                                   f'now. Reload the register to see where.')


def _as_text(value):
    """A field value as a change row stores it: '' for blank, ISO dates, two-decimal
    ratings, plain text otherwise."""
    if value is None:
        return ''
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return f'{value.quantize(Decimal("0.01"))}'
    return str(value)


def edit_equipment(project, user, item_pk, cleaned):
    """Apply ResidentialEquipmentEditForm's cleaned_data to one active item (B2-P8).
    Returns the list of fields that changed ([] when nothing did). Each changed field
    writes one ResidentialEquipmentChange in the same transaction."""
    with transaction.atomic():
        _lock_site_for_edit(project, user)
        # Locked, so two edits of one item apply one after the other and each change
        # row's old value is the value the other edit left.
        item = (ResidentialEquipment.objects.select_for_update()
                .filter(pk=item_pk, project=project).first())
        if item is None:
            raise Http404
        if item.voided_at is not None:
            raise EquipmentRefused('This item is voided and cannot be edited.')
        changed = []
        for name in ResidentialEquipmentChange.EDITABLE_FIELDS:
            old, new = getattr(item, name), cleaned.get(name)
            if name in ('make', 'model', 'note'):
                new = new or ''
            # Compared as values, not text: a stored 545.00 equals a typed 545.
            if old == new:
                continue
            ResidentialEquipmentChange.objects.create(
                equipment=item, field=name, old_value=_as_text(old),
                new_value=_as_text(new), changed_by=user.profile)
            setattr(item, name, new)
            changed.append(name)
        if changed:
            item.save(update_fields=changed)
        return changed


def void_equipment(project, user, item_pk, note):
    """Void one active item with its mandatory note (B2-P8). Its serial is free again."""
    with transaction.atomic():
        _lock_site_for_edit(project, user)
        if not ResidentialEquipment.objects.filter(pk=item_pk, project=project).exists():
            raise Http404
        # Race: the WHERE voided_at IS NULL makes the void conditional, so of two people
        # voiding the same item at once the second updates 0 rows and is told so, and the
        # first void's who / when / note are never overwritten.
        updated = (ResidentialEquipment.objects
                   .filter(pk=item_pk, project=project, voided_at__isnull=True)
                   .update(voided_at=timezone.now(), voided_by=user.profile, void_note=note))
        if not updated:
            raise EquipmentRefused('This item is already voided.')


def import_equipment(project, user, filename, items):
    """Write a parsed, fully valid file (B2-P6): one ResidentialEquipmentUpload and every
    item, in one transaction — all or nothing. Add-only: existing items are never read
    for update. Returns the upload row."""
    with transaction.atomic():
        _lock_site_for_edit(project, user)
        # Asked again under the lock: the parse ran before it.
        clashes = _clash_lookup({(i['item_type'], i['serial_normalised']) for i in items})
        if clashes:
            raise EquipmentRefused('Some serials in this file were registered by someone '
                                   'else just now. Upload the file again to see which.')
        upload = ResidentialEquipmentUpload.objects.create(
            project=project, uploaded_by=user.profile, filename=filename[:255],
            rows_added=len(items))
        try:
            with transaction.atomic():
                ResidentialEquipment.objects.bulk_create([
                    ResidentialEquipment(project=project, upload=upload,
                                         created_by=user.profile, **item)
                    for item in items])
        except IntegrityError:
            raise EquipmentRefused('Some serials in this file were registered by someone '
                                   'else just now. Upload the file again to see which.')
        return upload


# ---------------------------------------------------------------------------
# The Excel upload — parser and template
# ---------------------------------------------------------------------------

@dataclass
class ParsedUpload:
    """parse_equipment_workbook()'s answer: either `file_error` (the whole file is
    unreadable or not ours), or `row_errors` [(excel row, [reasons])] — any one refuses the
    whole file — or `items`, ready for import_equipment()."""
    file_error: str = ''
    row_errors: list = field(default_factory=list)
    items: list = field(default_factory=list)


def _serial_from_cell(value):
    """The Serial cell -> (text, reason). Checked RAW, before _bulk_cell_to_str (answer 1):
    a numeric cell is a whole number of at most 15 digits or it is refused, and text in
    scientific notation (1.2E+15, pasted from a number) is refused too."""
    if value is None:
        return '', 'missing serial'
    if isinstance(value, bool) or isinstance(value, (datetime, date)):
        return '', f'the serial is not text — {SERIAL_AS_TEXT}'
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not value.is_integer():
            return '', f'the serial arrived as a number with a fraction — {SERIAL_AS_TEXT}'
        digits = str(abs(int(value)))
        if len(digits) > SERIAL_MAX_DIGITS:
            return '', (f'the serial arrived as a number too long for Excel to keep '
                        f'({digits[:4]}…) — {SERIAL_AS_TEXT}')
        return digits, ''
    text = str(value).strip()
    if not text:
        return '', 'missing serial'
    if _SCIENTIFIC.match(text):
        return '', f'serial "{text}" is in scientific notation — {SERIAL_AS_TEXT}'
    if len(text) > E._meta.get_field('serial').max_length:
        return '', 'the serial is longer than 100 characters'
    return text, ''


def _date_from_cell(value):
    """The Warranty start cell -> (date or None, reason). An Excel date cell, or text
    DD-MM-YYYY (or DD/MM/YYYY)."""
    if value is None or value == '':
        return None, ''
    if isinstance(value, datetime):
        return value.date(), ''
    if isinstance(value, date):
        return value, ''
    text = _bulk_cell_to_str(value).strip()
    if not text:
        return None, ''
    for fmt in ('%d-%m-%Y', '%d/%m/%Y'):
        try:
            return datetime.strptime(text, fmt).date(), ''
        except ValueError:
            continue
    return None, f'warranty start "{text}" is not a date (use DD-MM-YYYY)'


def _sheet_name(sheetnames):
    if UPLOAD_SHEET in sheetnames:
        return UPLOAD_SHEET
    wanted = UPLOAD_SHEET.lower()
    return next((name for name in sheetnames if name.strip().lower() == wanted), None)


def _text(value, limit=None):
    """A text cell -> (text, too_long). `too_long` is False when there is no limit."""
    text = _bulk_cell_to_str(value).strip()
    return text, (limit is not None and len(text) > limit)


def parse_equipment_workbook(uploaded_file, project):
    """Parse an uploaded .xlsx against B2-P6 / B2-P7 without writing anything. Every row
    is checked and every bad row is reported with all its reasons; blank rows are skipped.
    One query (the cross-site serial lookup), whatever the number of rows."""
    if (getattr(uploaded_file, 'size', 0) or 0) > BOQ_UPLOAD_MAX_BYTES:
        return ParsedUpload(file_error=(f'The file is larger than '
                                        f'{BOQ_UPLOAD_MAX_BYTES // 1024 // 1024} MB.'))
    try:
        # Lazy import: openpyxl is loaded only when a workbook is read or written (the
        # views.py BOQ-upload precedent), not a circular-import workaround.
        from openpyxl import load_workbook
        wb = load_workbook(uploaded_file, read_only=True, data_only=True)
    except Exception:
        return ParsedUpload(file_error=('Could not read that file. Upload an .xlsx saved '
                                        'from Excel — the template below works.'))
    try:
        sheet = _sheet_name(wb.sheetnames)
        if sheet is None:
            found = ', '.join(f"'{name}'" for name in wb.sheetnames)
            return ParsedUpload(file_error=(f'This file has no sheet named {UPLOAD_SHEET} '
                                            f'(found: {found}). Use the template below.'))
        all_rows = list(wb[sheet].iter_rows(values_only=True))
    finally:
        wb.close()

    expected = ', '.join(UPLOAD_COLUMNS)
    header = [_bulk_cell_to_str(c).strip().lower() for c in (all_rows[0] if all_rows else ())]
    while header and not header[-1]:
        header.pop()
    if header != [c.lower() for c in UPLOAD_COLUMNS]:
        return ParsedUpload(file_error=(f'The first row must be exactly these headings, in '
                                        f'this order: {expected}. Use the template below.'))

    # Excel numbering: the header is row 1. Taken before blank rows are dropped, so a
    # reason points at the line the person can scroll to.
    numbered = [(n, row) for n, row in enumerate(all_rows[1:], start=2)
                if any(_bulk_cell_to_str(c).strip() for c in row)]
    if not numbered:
        return ParsedUpload(file_error='The Equipment sheet has headings but no rows.')
    if len(numbered) > UPLOAD_MAX_ROWS:
        return ParsedUpload(file_error=(f'This file has {len(numbered)} rows; the limit is '
                                        f'{UPLOAD_MAX_ROWS}. Split it into smaller files.'))

    width = len(UPLOAD_COLUMNS)
    parsed, row_errors, seen = [], [], {}
    for n, raw in numbered:
        raw = tuple(raw) + (None,) * (width - len(raw))
        reasons = []
        type_word = ' '.join(_bulk_cell_to_str(raw[0]).split()).lower()
        item_type, meter_kind = TYPE_WORDS.get(type_word, (None, ''))
        if not type_word:
            reasons.append('missing type')
        elif type_word == 'meter':
            reasons.append('type "Meter" needs its kind: write Net meter or Generation meter')
        elif item_type is None:
            reasons.append(f'unknown type "{_bulk_cell_to_str(raw[0]).strip()}" '
                           f'(use {TYPE_WORDS_TEXT})')
        serial, reason = _serial_from_cell(raw[SERIAL_COL])
        if reason:
            reasons.append(reason)
        normalised = E.normalise_serial(serial)
        if normalised.startswith(EXAMPLE_PREFIX):
            reasons.append("this is the template's example row — delete it before uploading")
        make, make_long = _text(raw[1], 120)
        model, model_long = _text(raw[2], 120)
        if make_long:
            reasons.append('make is longer than 120 characters')
        if model_long:
            reasons.append('model is longer than 120 characters')
        rating, error = parse_equipment_rating(_bulk_cell_to_str(raw[4]))
        if error:
            reasons.append(error)
        years, error = parse_warranty_years(_bulk_cell_to_str(raw[5]))
        if error:
            reasons.append(error)
        perf, error = parse_warranty_years(_bulk_cell_to_str(raw[6]),
                                           'Performance warranty years')
        if error:
            reasons.append(error)
        start, error = _date_from_cell(raw[7])
        if error:
            reasons.append(error)
        elif check_warranty_start(start):
            reasons.append(check_warranty_start(start))
        note, _long = _text(raw[8])
        if item_type:
            reasons.extend(residential_equipment_type_errors(
                item_type, meter_kind=meter_kind, rating=rating,
                performance_warranty_years=perf, note=note).values())
            if normalised:
                key = (item_type, normalised)
                if key in seen:
                    reasons.append(f'duplicate of row {seen[key]} in this file')
                else:
                    seen[key] = n
        parsed.append((n, reasons, {
            'item_type': item_type, 'meter_kind': meter_kind, 'make': make, 'model': model,
            'serial': serial, 'serial_normalised': normalised, 'rating': rating,
            'warranty_years': years, 'performance_warranty_years': perf,
            'warranty_start_override': start, 'note': note,
        }))

    clashes = _clash_lookup(set(seen))
    items = []
    for n, reasons, item in parsed:
        key = (item['item_type'], item['serial_normalised'])
        # Only the row that first carries a serial is checked against the register; a
        # later copy in the same file already says "duplicate of row N".
        if key in clashes and seen.get(key) == n:
            reasons.append(_clash_message(item['serial'], item['item_type'], clashes[key],
                                          project))
        if reasons:
            row_errors.append((n, reasons))
        else:
            items.append(item)
    if row_errors:
        return ParsedUpload(row_errors=row_errors)
    return ParsedUpload(items=items)


#: The template's example rows (B2-P7), one per type. Their serials start EXAMPLE_PREFIX,
#: which the upload refuses, so they must be deleted before a file is accepted.
TEMPLATE_EXAMPLES = (
    ('Panel', 'Waaree', 'WSMDi-545', 'EXAMPLE-PANEL-0001', 545, 12, 25, '', ''),
    ('Inverter', 'Growatt', 'MIN 5000TL-X', 'EXAMPLE-INV-0001', 5, 10, '', '', ''),
    ('Net meter', 'Secure', 'Apex 150', 'EXAMPLE-NM-0001', '', '', '', '05-12-2026', ''),
    ('Battery', 'Luminous', 'LPTT12', 'EXAMPLE-BAT-0001', 10.24, 5, '', '', ''),
    ('Other', 'Polycab', '', 'EXAMPLE-OTH-0001', '', 2, '', '', 'AC distribution box'),
)

TEMPLATE_INSTRUCTIONS = (
    'How to fill the Equipment sheet',
    '',
    '1. One row per item. Panels: one row per panel serial.',
    f'2. Type: one of {TYPE_WORDS_TEXT}.',
    '3. Serial is required on every row. Spaces and capital letters do not matter: '
    '"ab 12" and "AB12" are the same serial.',
    '4. Rating: panel in Wp, inverter in kW, battery in kWh. Leave it blank for meters '
    'and Other.',
    '5. Warranty years and Performance warranty years: whole years from 1 to 40. A '
    'performance warranty is for panels only. Leave blank if not known.',
    '6. Warranty start: only if the item\'s warranty did not start on the commissioning '
    'date. Write it as DD-MM-YYYY, between 01-01-2020 and today. Blank means it starts '
    'on the commissioning date in the handover record.',
    '7. Note: required for Other, where it says what the item is.',
    '8. Delete the example rows (their serials start with EXAMPLE) before uploading.',
    f'9. At most {UPLOAD_MAX_ROWS} rows per file. Blank rows are skipped. Keep the '
    'headings and their order as they are.',
    '',
    'WHY THE SERIAL COLUMN IS FORMATTED AS TEXT',
    'Excel turns a long number such as 123456789012345678 into 1.23457E+17 and keeps only '
    '15 digits, so the serial is silently changed. The Serial column of this template is '
    'already Text, which keeps every digit. If you paste serials from elsewhere, paste '
    'them as values only (Paste Special > Values) so the Text format stays. A serial that '
    'arrives as a long number or in E+ form is refused, row by row.',
    '',
    'The whole file is refused if any row has a problem; every problem row is listed. '
    'Nothing already on the register is changed by an upload: it only adds items.',
)


def build_template_workbook():
    """The B2-P7 template: the Equipment sheet (headings, one example row per type, the
    Serial and Warranty start columns formatted as Text for every row the upload accepts)
    and the Instructions sheet."""
    # Lazy import: openpyxl is loaded only when a workbook is written (as above).
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = UPLOAD_SHEET
    ws.append(list(UPLOAD_COLUMNS))
    for cell in ws[1]:
        cell.font = Font(bold=True)
    text_cols = (SERIAL_COL + 1, UPLOAD_COLUMNS.index('Warranty start') + 1)
    for row in TEMPLATE_EXAMPLES:
        ws.append([value if value != '' else None for value in row])
    # Text format on every row a file may carry, so a typed long serial keeps its digits.
    for col in text_cols:
        for r in range(2, UPLOAD_MAX_ROWS + 2):
            ws.cell(row=r, column=col).number_format = '@'
    for i, width in enumerate((16, 14, 16, 26, 9, 15, 26, 15, 30), start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = 'A2'

    info = wb.create_sheet(INSTRUCTIONS_SHEET)
    for line in TEMPLATE_INSTRUCTIONS:
        info.append([line])
    info.column_dimensions['A'].width = 120
    for r in (1, 14):
        info.cell(row=r, column=1).font = Font(bold=True)
    return wb


# ---------------------------------------------------------------------------
# Screens
# ---------------------------------------------------------------------------

def _equipment_site(request, project_id):
    """(project, refusal response or None) for an equipment screen. A deleted site is a
    404 (_active_project, answer 4); a non-Residential one is a 404, where the register
    does not exist; anyone who cannot see the site gets the 0.2 refusal."""
    project = _active_project(project_id)
    if project.project_type != 'Residential':
        raise Http404
    # B2-P4: whoever can see the site may read its register; see the helper.
    if not user_can_view_residential_equipment(request.user, project):
        return project, refuse_site_view_404(request, project)
    return project, None


def _register_url(project):
    return reverse('om_equipment_register', args=[project.project_id])


@login_required
def equipment_register(request, project_id):
    """
    A Residential site's equipment register (T3), phone first: counts by type, the panel
    capacity line (B2-P9), where warranties start (B2-P2), inverters / meters / batteries /
    other as a short list, the panels in a collapsed table that scrolls in its own box
    above REGISTER_SCROLL_ROWS, a serial search (?q=, server-side, no script), and the
    voided items behind "Show voided (n)".

    Access: every viewer of the site (user_can_view_residential_equipment) — Site
    Engineers, BD and Finance read only. Add / edit / void / upload are drawn for
    user_can_edit_residential_equipment and re-checked by each screen and writer.

    QUERY BUDGET, FLAT IN THE NUMBER OF ITEMS: the site, the view permission, the active
    handover (once), every item in one query (voided ones split off in Python, their
    voider joined), and the edit permission.
    """
    project, refusal = _equipment_site(request, project_id)
    if refusal is not None:
        return refusal
    handover = active_handover_for_warranty(project)
    # Every item of the site, active and voided, in one query; the voider is joined for
    # the voided list so no per-row query is spent.
    items = list(ResidentialEquipment.objects.filter(project=project)
                 .select_related('voided_by__user')
                 .order_by('item_type', 'serial_normalised', 'pk'))
    active = [i for i in items if i.voided_at is None]
    voided = [i for i in items if i.voided_at is not None]
    for item in active:
        item.warranty_start_date, item.warranty_source = warranty_start(item, handover)

    query = E.normalise_serial(request.GET.get('q', ''))
    shown = [i for i in active if query in i.serial_normalised] if query else active
    panels = [i for i in shown if i.item_type == E.PANEL]
    others = [i for i in shown if i.item_type != E.PANEL]
    can_edit = user_can_edit_residential_equipment(request.user, project)
    counts = Counter(i.item_type for i in active)
    return render(request, 'projects/om/equipment_register.html', {
        'project':         project,
        'handover':        handover,
        'counts':          [(label, counts.get(key, 0)) for key, label in E.TYPE_CHOICES],
        'active_total':    len(active),
        'capacity':        capacity_line([i for i in active if i.item_type == E.PANEL],
                                         project.dc_capacity_kw),
        'own_start_count': sum(1 for i in active if i.warranty_start_override),
        'panels':          panels,
        'panels_scroll':   len(panels) > REGISTER_SCROLL_ROWS,
        'others':          others,
        'voided':          voided,
        'query':           request.GET.get('q', '').strip(),
        'can_edit':        can_edit,
        # Answer 4: on a site that is not (or no longer) an O&M candidate the page says why
        # nothing can be changed. At most two more queries, the same for any item count.
        'read_only_reason': (NOT_A_CANDIDATE
                             if not can_edit and not om_residential_candidate(project)
                             else ''),
        'starts_at_handover': STARTS_AT_HANDOVER,
    })


def _edit_or_refuse(request, project):
    """None when `request.user` may edit `project`'s register; otherwise the 403."""
    # B2-P4 / answer 4: the helper's docstring lists who may edit, and where.
    if not user_can_edit_residential_equipment(request.user, project):
        return HttpResponseForbidden(NOT_A_CANDIDATE if not om_residential_candidate(project)
                                     else 'You cannot change the equipment register.')
    return None


@login_required
def equipment_add(request, project_id):
    """Add one item (T3, B2-P3). GET shows the form; POST adds it through add_equipment().
    Access: user_can_edit_residential_equipment (the site's PM or coordinator, the O&M head,
    the Admin, on an O&M candidate); 403 for other viewers, 404 for non-viewers."""
    project, refusal = _equipment_site(request, project_id)
    if refusal is not None:
        return refusal
    forbidden = _edit_or_refuse(request, project)
    if forbidden is not None:
        return forbidden
    form = ResidentialEquipmentForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        try:
            item = add_equipment(project, request.user, form.cleaned_data)
        except EquipmentRefused as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, f'{item.type_label} {item.serial} added.')
            return redirect(_register_url(project))
    return render(request, 'projects/om/equipment_form.html', {
        'project': project, 'form': form, 'item': None,
        'type_choices': E.TYPE_CHOICES, 'meter_kinds': E.METER_KIND_CHOICES,
        'rating_units': E.RATING_UNITS,
        'alpine_state': {'type': form['item_type'].value() or E.PANEL},
        'today': timezone.localdate(),
    })


def _site_item(project, item_pk):
    return get_object_or_404(ResidentialEquipment.objects.select_related('voided_by__user'),
                             pk=item_pk, project=project)


@login_required
def equipment_edit(request, project_id, item_pk):
    """Edit one active item in place (B2-P8): make, model, rating, the warranty fields and
    the note; type and serial are shown, not editable. Each changed field writes a change
    row; the page lists the item's changes. Access as equipment_add; a voided item is shown
    read-only."""
    project, refusal = _equipment_site(request, project_id)
    if refusal is not None:
        return refusal
    forbidden = _edit_or_refuse(request, project)
    if forbidden is not None:
        return forbidden
    item = _site_item(project, item_pk)
    initial = {name: getattr(item, name) for name in ResidentialEquipmentChange.EDITABLE_FIELDS}
    if initial['rating'] is not None:
        initial['rating'] = f'{initial["rating"].normalize():f}'
    form = ResidentialEquipmentEditForm(request.POST or None, initial=initial,
                                        item_type=item.item_type)
    if request.method == 'POST' and item.voided_at is None and form.is_valid():
        try:
            changed = edit_equipment(project, request.user, item.pk, form.cleaned_data)
        except EquipmentRefused as exc:
            form.add_error(None, str(exc))
        else:
            if changed:
                messages.success(request, f'{item.type_label} {item.serial} updated.')
            else:
                messages.info(request, 'Nothing was changed.')
            return redirect(_register_url(project))
    return render(request, 'projects/om/equipment_form.html', {
        'project': project, 'form': form, 'item': item,
        'changes': list(item.changes.select_related('changed_by__user')),
        'type_choices': E.TYPE_CHOICES, 'meter_kinds': E.METER_KIND_CHOICES,
        'rating_units': E.RATING_UNITS,
        'alpine_state': {'type': item.item_type},
        'today': timezone.localdate(),
    })


@login_required
def equipment_void(request, project_id, item_pk):
    """Void one item with a mandatory note (B2-P8). GET asks for the note; POST voids it
    through void_equipment(). Access as equipment_add."""
    project, refusal = _equipment_site(request, project_id)
    if refusal is not None:
        return refusal
    forbidden = _edit_or_refuse(request, project)
    if forbidden is not None:
        return forbidden
    item = _site_item(project, item_pk)
    form = ResidentialEquipmentVoidForm(request.POST or None)
    if request.method == 'POST' and item.voided_at is None and form.is_valid():
        try:
            void_equipment(project, request.user, item.pk, form.cleaned_data['void_note'])
        except EquipmentRefused as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, f'{item.type_label} {item.serial} voided. Its serial '
                                      f'can be added again.')
            return redirect(_register_url(project))
    return render(request, 'projects/om/equipment_void.html',
                  {'project': project, 'form': form, 'item': item})


@login_required
def equipment_upload(request, project_id):
    """The Excel serial upload (T4, B2-P6). GET shows the form and the template link, or —
    with ?done=<upload pk> after a successful POST — "N items added". POST parses the file
    in memory (parse_equipment_workbook) and either lists every refused row with its
    reasons, adding nothing, or adds every row through import_equipment() in one
    transaction. The file is never stored. Access as equipment_add."""
    project, refusal = _equipment_site(request, project_id)
    if refusal is not None:
        return refusal
    forbidden = _edit_or_refuse(request, project)
    if forbidden is not None:
        return forbidden
    context = {'project': project, 'max_rows': UPLOAD_MAX_ROWS,
               'max_mb': BOQ_UPLOAD_MAX_BYTES // 1024 // 1024, 'columns': UPLOAD_COLUMNS}
    done = request.GET.get('done', '')
    if request.method != 'POST':
        if done.isdigit():
            context['done'] = (ResidentialEquipmentUpload.objects
                               .filter(pk=int(done), project=project).first())
        context['form'] = ResidentialEquipmentUploadForm()
        return render(request, 'projects/om/equipment_upload.html', context)

    form = ResidentialEquipmentUploadForm(request.POST, request.FILES)
    context['form'] = form
    if not form.is_valid():
        return render(request, 'projects/om/equipment_upload.html', context)
    upload = form.cleaned_data['file']
    result = parse_equipment_workbook(upload, project)
    if result.file_error or result.row_errors:
        context.update({'file_error': result.file_error, 'row_errors': result.row_errors,
                        'filename': upload.name})
        return render(request, 'projects/om/equipment_upload.html', context)
    try:
        record = import_equipment(project, request.user, upload.name, result.items)
    except EquipmentRefused as exc:
        context.update({'file_error': str(exc), 'filename': upload.name})
        return render(request, 'projects/om/equipment_upload.html', context)
    return redirect(f"{reverse('om_equipment_upload', args=[project.project_id])}"
                    f"?done={record.pk}")


@login_required
def equipment_template(request, project_id):
    """Download the B2-P7 template workbook. Access as equipment_add: the template is the
    upload's other half, offered to those who may upload."""
    project, refusal = _equipment_site(request, project_id)
    if refusal is not None:
        return refusal
    forbidden = _edit_or_refuse(request, project)
    if forbidden is not None:
        return forbidden
    buffer = BytesIO()
    build_template_workbook().save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = 'attachment; filename="equipment-register-template.xlsx"'
    return response
