"""
BOS-B0 — reading the New Delivery Challan form so that nothing typed on it is lost.

create_delivery_challan calls this module for its lines, its text limits, its vendor and
warehouse, and for what a refused form shows again. Nothing here writes to the database.

THE ROW NUMBER. "Line 3" in a message is always the third row on the page. Every posted
row counts, an empty one included, and a refused form shows the same rows in the same
order, so the number is right on the page that was sent and on the page that comes back.

The field checks are dc_edit's own, imported unchanged, so the create and edit forms
refuse the same thing in the same words. This module imports dc_edit, bos_items and models;
none of them imports it, so there is no cycle.

BOS-B2a: RESCO AND CAPEX HAVE THEIR OWN READER, the second half of this file. There SCM
picks the materials first and ticks BOS items from a list, so a row is one of three kinds.
Residential keeps the first half, unchanged.
"""
import re
from decimal import Decimal

from .bos_items import still_to_send
from .dc_edit import _CATEGORIES, _check_text, _read_line_fields, _read_qty, _resolve_choice
from .models import DCLineItem, StockLocation, Vendor
from .units import UNIT_CHOICES, UNIT_CODES, canonical_unit

# Any one of the four boxes is enough to say the row was posted.
_LINE_KEY = re.compile(r'^line_item_(?:category|description|qty|unit)_([0-9]{1,9})$')

# The form pre-fills this unit, so on its own it is not something SCM typed.
_DEFAULT_UNIT = 'Nos'

_HEADER_FIELDS = ('vendor_id', 'po_number', 'issued_from_warehouse', 'dc_number',
                  'dc_date', 'expected_delivery_date', 'notes')


def _line_suffixes(post):
    """The row numbers present in `post`, as posted, in the order the form shows them.

    Read from every key, not counted up from 0: removing a row in the browser leaves a
    gap in the numbering, and a counter stops at the gap and loses every later row. The
    form only ever appends rows with a higher number, so number order is page order.
    """
    found = {match.group(1) for match in map(_LINE_KEY.match, post) if match}
    return sorted(found, key=lambda suffix: (int(suffix), suffix))


def _is_empty(row):
    """True when nothing was typed in `row`. A unit other than the pre-filled one was
    typed, so a row holding only that is half-filled, not empty (ruling Q5)."""
    return (not any(row[name].strip() for name in ('category', 'description', 'qty'))
            and row['unit'].strip() in ('', _DEFAULT_UNIT))


def _typed_rows(post):
    """Every posted row as typed, in page order, each with its `suffix`."""
    return [{
        'suffix': suffix,
        'category': post.get(f'line_item_category_{suffix}', ''),
        'description': post.get(f'line_item_description_{suffix}', ''),
        'qty': post.get(f'line_item_qty_{suffix}', ''),
        'unit': post.get(f'line_item_unit_{suffix}', ''),
    } for suffix in _line_suffixes(post)]


def read_create_lines(post):
    """Read the form's lines. Returns (lines, errors).

    `lines` are DCLineItem field values, in page order. An empty row is ignored; any
    other row that is not complete and valid adds errors naming its number, and the
    caller must then save nothing.
    """
    lines, errors = [], []
    for number, row in enumerate(_typed_rows(post), start=1):
        if _is_empty(row):
            continue

        def key(name, suffix=row['suffix']):
            return f'line_item_{name}_{suffix}'

        lines.append(_read_line_fields(post, key, f'Line {number}', errors))
    return lines, errors


def header_text_errors(dc_number, po_number):
    """Refuse a DC or PO number longer than its column. Without this the save fails at
    the database as a server error, and everything typed is lost."""
    errors = []
    _check_text(dc_number, 'DC Number', 100, errors)
    _check_text(po_number, 'PO Number', 100, errors)
    return errors


def read_vendor_and_warehouse(post):
    """The chosen vendor and warehouse. Returns (vendor, warehouse, errors).

    Blank is allowed for both. A choice switched off since the form was opened, or an id
    that is not a number, is refused: saving the challan without it would lose the choice
    silently (ruling Q4).
    """
    errors = []
    vendor = _resolve_choice(post.get('vendor_id'), None, Vendor, 'Vendor', errors)
    warehouse = _resolve_choice(post.get('issued_from_warehouse'), None, StockLocation,
                                'Warehouse', errors)
    return vendor, warehouse, errors


def create_form_values(post):
    """What the form shows: every value in `post` as typed, or a blank form with one
    line when `post` is empty (the GET).

    Empty rows are kept in place, because dropping one would move every later row up and
    the number in a message would name the wrong row. The no-prices tick is left out on
    purpose: it is the uploader's word about files the browser did not keep.
    """
    rows = _typed_rows(post) or [
        {'category': '', 'description': '', 'qty': '', 'unit': _DEFAULT_UNIT}]
    return {
        'form': {name: post.get(name, '').strip() for name in _HEADER_FIELDS},
        'line_rows': rows,
    }


# ---------------------------------------------------------------------------
# BOS-B2a — RESCO and CAPEX: materials first, BOS from the list
# ---------------------------------------------------------------------------
#
# A ROW'S KIND is told by its own field, never guessed from its text:
#   item   line_item_item_N    a ticked row of the BOS list (+ accb_N or rating_N)
#   typed  line_item_typed_N   an item SCM named under "Not in the list"
#   plain  line_item_category_N  a module, structure or inverter row, as on Residential
# Unticked rows are disabled in the browser, so they are not posted.
#
# THE ORDER, and so the line number, is the summary's: modules, structure, inverters, BOS
# items in catalogue order, ticked rows that are no longer in the list, typed items. The
# field numbers a page is drawn with rise in this same order, and the page's script sorts
# its summary by them, so "Line 3" is one row on both sides.

_ITEM_ROW_KEY = re.compile(
    r'^line_item_(?:category|description|qty|unit|item|accb|rating|typed)_([0-9]{1,9})$')

#: Where each part of the page numbers its rows from: far apart, so a row added to one part
#: can never reach the next, and field-number order is page order.
_PLAIN_BASE = {DCLineItem.SOLAR_MODULES: 0, DCLineItem.STRUCTURE: 100000,
               DCLineItem.INVERTER: 200000}
_ITEM_BASE, _GONE_BASE, _TYPED_BASE = 300000, 350000, 400000

#: Ruling I8: the shared list without the two units that name no quantity.
BOS_UNIT_CHOICES = tuple((code, label) for code, label in UNIT_CHOICES
                         if code not in ('Lot', 'LS'))
_BOS_UNIT_CODES = frozenset(code for code, _label in BOS_UNIT_CHOICES)

NAME_EACH_ITEM = "Name each item. '1 LOT' is not accepted."

# Words that say "a load of BOS" and not which item. A name made only of these is refused.
_LOT_WORDS = frozenset(
    'bos lot lots ls lumpsum lump sum kit kits set sets item items material materials '
    'balance of system systems complete full misc miscellaneous various other others and '
    'the for as per boq list challan no nos one all supply'.split())
_LOT_UNITS = frozenset({'lot', 'lots', 'ls', 'lumpsum'})


def _squash(text):
    """`text` without spaces or case: how a typed name is compared with the list."""
    return ''.join(text.split()).casefold()


def _names_no_item(name):
    """True for "BOS", "1 LOT", "B.O.S. kit": no word in it says which item."""
    words = re.findall(r'[^\W\d_]+', name.casefold().replace('.', ''))
    # Joined as well, for "B-O-S" and "L O T".
    return all(word in _LOT_WORDS for word in words) or ''.join(words) in _LOT_WORDS


def _is_lot_unit(unit):
    return re.sub(r'[\W_]+', '', unit.casefold()) in _LOT_UNITS


def _picked_materials(post):
    """The materials ticked at the top of the form. A POST that did not come from this form
    (no `materials_shown`) has no ticks to respect, so every row in it counts."""
    if 'materials_shown' not in post:
        return _CATEGORIES
    return frozenset(post.getlist('materials')) & _CATEGORIES


def _item_rows(post, bos_list):
    """Every posted row that holds anything, in line order, as dicts of the typed strings:
    kind, suffix, material, entry (an item row's BosEntry or None), number (None on a row
    whose material is not picked: it is not saved, and only comes back on a refusal).
    """
    picked = _picked_materials(post)
    position = {id(entry): i for i, entry in enumerate(bos_list.entries)}
    suffixes = {match.group(1) for match in map(_ITEM_ROW_KEY.match, post) if match}
    rows, listed = [], set()
    for suffix in sorted(suffixes, key=lambda suffix: (int(suffix), suffix)):
        row = {name: post.get(f'line_item_{name}_{suffix}', '')
               for name in ('category', 'description', 'qty', 'unit', 'item', 'accb',
                            'rating', 'typed')}
        row.update(suffix=suffix, entry=None)
        if f'line_item_item_{suffix}' in post:
            row['kind'], row['material'] = 'item', DCLineItem.BOS
            # Not int(): "\u0663" and "1_2" are integers to Python and never ours.
            if re.fullmatch(r'[0-9]{1,15}', row['item']):
                row['entry'] = bos_list.by_ref.get((int(row['item']), row['accb']))
            entry = row['entry']
            row['listed'] = (entry is not None and entry.available
                             and id(entry) not in listed)
            if row['listed']:
                listed.add(id(entry))
            # Retired since, unknown, or a second row of one item: shown after the list.
            order = (3, position[id(entry)] if row['listed'] else len(position))
        elif f'line_item_typed_{suffix}' in post:
            if not any(row[name].strip() for name in ('typed', 'qty', 'unit')):
                continue
            row['kind'], row['material'] = 'typed', DCLineItem.BOS
            order = (4, 0)
        else:
            if _is_empty(row):
                continue
            row['kind'], row['material'] = 'plain', row['category'].strip()
            # A BOS row, or one with no category, only comes from a page opened before
            # BOS-B2a. Shown again under "Not in the list", so it is numbered there.
            order = (list(_PLAIN_BASE).index(row['material'])
                     if row['material'] in _PLAIN_BASE else 4, 0)
        row['order'] = order + (int(suffix), suffix)
        rows.append(row)
    rows.sort(key=lambda row: row['order'])
    number = 0
    for row in rows:
        row['number'] = None
        if row['material'] in picked or row['material'] not in _CATEGORIES:
            number += 1
            row['number'] = number
    return rows


def _read_item_row(row, bos_list, errors):
    """One ticked row. Everything but the quantity (and an unconfigured ACCB's rating) is
    the server's own: the entry's name, unit and code, whatever the POST says."""
    entry, label = row['entry'], f'Line {row["number"]}'
    if entry is None:
        item_id = int(row['item']) if re.fullmatch(r'[0-9]{1,15}', row['item']) else None
        if item_id in bos_list.other_materials:
            errors.append(f'{label} ({bos_list.other_materials[item_id]}): this is not a BOS '
                          f'item. Untick it.')
        elif any(item_id == known for known, _ref in bos_list.by_ref):
            errors.append(f"{label}: this ACCB does not match the ones on the site's BOQ. "
                          f'Untick it and choose from the list.')
        else:
            errors.append(f'{label}: this item is not in the list. Untick it.')
        return None
    label = f'{label} ({entry.code})'
    if not entry.available:
        errors.append(f'{label}: this item is no longer in the list. Untick it and choose '
                      f'another.')
        return None
    name = entry.name
    if entry.needs_rating:
        rating = ' '.join(row['rating'].split())
        letters = re.search(r'[^\W\d_]', rating)
        # A rating has a figure in it; "1 LOT" has one too, and is not a rating.
        if not re.search(r'\d', rating) or (letters and _names_no_item(rating)):
            errors.append(f'{label}: type the rating of the ACCB.')
        name = rating if rating.casefold().startswith('accb') else f'ACCB {rating}'
        _check_text(name, f'{label}: rating', 255, errors)
    return {'boq_category': DCLineItem.BOS, 'item_description': name, 'unit': entry.unit,
            'ordered_quantity': _read_qty(row['qty'], label, errors),
            'item_master_id': entry.item_id, 'item_code': entry.code,
            'accb_config_key': entry.accb_key}


def _read_typed_row(row, bos_list, errors):
    """One item named under "Not in the list" (rulings I8 and Q3)."""
    label = f'Line {row["number"]}'
    name, unit = row['typed'].strip(), row['unit'].strip()
    if not name:
        errors.append(f'{label}: type the name of the item.')
    elif _names_no_item(name) or _is_lot_unit(unit):
        errors.append(f'{label}: {NAME_EACH_ITEM}')
    else:
        _check_text(name, f'{label}: name', 255, errors)
        typed = _squash(name)
        codes = list(dict.fromkeys(
            entry.code for entry in bos_list.entries
            if entry.available and typed in (_squash(entry.name), _squash(entry.code))))
        if codes:
            errors.append(f'{label}: This item is in the list: {", ".join(codes)}. '
                          f'Tick it there.')
    if not _is_lot_unit(unit):
        unit = canonical_unit(unit)
        if unit not in _BOS_UNIT_CODES:
            errors.append(f'{label}: choose a unit from the list.')
    return {'boq_category': DCLineItem.BOS, 'item_description': name, 'unit': unit,
            'ordered_quantity': _read_qty(row['qty'], label, errors)}


def _read_plain_row(post, row, errors):
    """A module, structure or inverter row, read as on Residential. A BOS row without an
    item is refused here: only the list or "Not in the list" may add one (ruling Q3)."""
    label = f'Line {row["number"]}'
    if row['material'] == DCLineItem.BOS:
        if _names_no_item(row['description']) or _is_lot_unit(row['unit']):
            errors.append(f'{label}: {NAME_EACH_ITEM}')
        else:
            errors.append(f'{label}: choose the BOS item from the list, or type it under '
                          f'"Not in the list".')
        return None
    return _read_line_fields(
        post, lambda name: f'line_item_{name}_{row["suffix"]}', label, errors)


def read_item_lines(post, bos_list):
    """Read a RESCO or CAPEX form. Returns (lines, errors), as read_create_lines() does:
    any error means the caller must save nothing. Rows of a material that is not picked are
    left out without a word: un-picking it said so (ruling I4)."""
    lines, errors, seen = [], [], {}
    for row in _item_rows(post, bos_list):
        if row['number'] is None:
            continue
        if row['kind'] == 'item':
            lines.append(_read_item_row(row, bos_list, errors))
            same = row['entry'] and id(row['entry'])
        elif row['kind'] == 'typed':
            lines.append(_read_typed_row(row, bos_list, errors))
            same = _squash(row['typed'])
        else:
            lines.append(_read_plain_row(post, row, errors))
            same = None
        # The same item twice would be two figures for one thing (ruling I7).
        if same and same in seen:
            errors.append(f'Line {row["number"]}: this item is already on line {seen[same]}. '
                          f'Put the whole quantity on one line.')
        elif same:
            seen[same] = row['number']
    return lines, errors


# ---------------------------------------------------------------------------
# BOS-B2a — what that form shows
# ---------------------------------------------------------------------------

def _plain(value):
    """A quantity as a person types it: 100, 12.5. Never 1E+2, never a comma."""
    text = f'{value:f}'
    return text.rstrip('0').rstrip('.') if '.' in text else text


def _shown(value):
    """The same for reading: 1,200 or 12.5."""
    whole, dot, part = _plain(value).partition('.')
    return f'{int(whole):,}{dot}{part}'


def _entry_row(entry, position, bos_list, posted):
    """One row of the BOS list. `posted` is what came back for it on a refusal, or None."""
    figures = bos_list.figures(entry)
    good, on_way = figures or (Decimal(0), Decimal(0))
    left = None
    if entry.boq_quantity is not None:
        left = still_to_send(entry.boq_quantity, good, on_way)
        note = f'{_shown(left)} of {_shown(entry.boq_quantity)} {entry.unit} to send'
    elif figures is not None:
        note = f'{_shown(good)} {entry.unit} received so far'
    else:
        note = ''
    if on_way:
        note += f' · {_shown(on_way)} on the way'
    return {
        'suffix': _ITEM_BASE + position, 'item_id': entry.item_id, 'accb': entry.ref,
        'code': entry.code, 'category': entry.category, 'name': entry.name,
        'unit': entry.unit, 'note': note, 'sent': figures is not None,
        'left': None if left is None else _plain(left),
        'needs_rating': entry.needs_rating, 'rating': posted['rating'] if posted else '',
        'ticked': posted is not None,
        # Ruling I5: only what is still to send is filled in.
        'qty': posted['qty'] if posted else (_plain(left) if left else ''),
    }


def _bos_groups(rows, has_boq):
    """(open groups, the other items by category). Ruling I5's order."""
    if has_boq:
        groups = [
            ('Still to send', [r for r in rows if r['left'] not in (None, '0')]),
            ('On the BOQ, nothing left to send', [r for r in rows if r['left'] == '0'])]
        rest = [r for r in rows if r['left'] is None]
    else:
        groups = [('Already sent to this site', [r for r in rows if r['sent']])]
        rest = [r for r in rows if not r['sent']]
    by_category = {}
    for row in rest:
        by_category.setdefault(row['category'], []).append(row)
    return ([{'title': title, 'rows': found} for title, found in groups if found],
            [{'title': title, 'rows': found, 'open': any(r['ticked'] for r in found)}
             for title, found in by_category.items()])


def _summary(posted_rows):
    """The numbered list above Save, as the refusal's messages number it. The page's
    script redraws it from the form at once and after every change; this copy is what the
    page shows until then."""
    summary = []
    for row in posted_rows:
        if row['number'] is None:
            continue
        entry = row['entry']
        if row['kind'] == 'item':
            name = f'{entry.code} {entry.name}' if entry else 'Item not in the list'
            unit = entry.unit if entry else ''
        else:
            name, unit = row['typed'] or row['description'], row['unit']
        qty = row['qty'].strip()
        summary.append({'number': row['number'], 'name': name.strip() or 'no name yet',
                        'qty': f'{qty} {unit}'.strip() if qty else 'no quantity yet'})
    return summary


def item_form_values(post, bos_list):
    """What the RESCO/CAPEX form shows: every value in `post` as typed, or a blank form when
    `post` is empty (the GET). The counterpart of create_form_values()."""
    posted_rows = _item_rows(post, bos_list)
    ticked, gone, typed = {}, [], []
    plain = {value: [] for value in _PLAIN_BASE}
    for row in posted_rows:
        if row['kind'] == 'item':
            entry = row['entry']
            if row['listed']:
                ticked[id(entry)] = row
            else:
                # Retired since, unknown, or a second row of one item: still on the page,
                # ticked, so that nothing SCM entered disappears without them.
                gone.append({**row, 'suffix': _GONE_BASE + len(gone),
                             'code': entry.code if entry else '',
                             'name': entry.name if entry else 'Item not in the list',
                             'shown_unit': entry.unit if entry else ''})
        elif row['kind'] == 'plain' and row['material'] in plain:
            plain[row['material']].append(row)
        else:
            text = row['typed'] or row['description']
            unit = canonical_unit(row['unit']) or row['unit'].strip()
            typed.append({**row, 'typed': text, 'unit': unit,
                          'odd_unit': unit not in _BOS_UNIT_CODES and bool(unit)})

    entry_rows = [_entry_row(entry, i, bos_list, ticked.get(id(entry)))
                  for i, entry in enumerate(bos_list.entries) if entry.available]
    groups, categories = _bos_groups(entry_rows, bos_list.has_boq)

    picked = _picked_materials(post) if post else frozenset()
    if post and 'materials_shown' not in post:
        picked = frozenset(row['material'] if row['material'] in _CATEGORIES
                           else DCLineItem.BOS for row in posted_rows)
    sections = []
    for value, base in _PLAIN_BASE.items():
        rows = plain[value] or [{'description': '', 'qty': '', 'unit': _DEFAULT_UNIT}]
        sections.append({
            'value': value, 'label': dict(DCLineItem.CATEGORY_CHOICES)[value], 'base': base,
            'picked': value in picked, 'next': base + len(rows),
            'rows': [{**row, 'suffix': base + i} for i, row in enumerate(rows)]})
    typed = typed or [{'typed': '', 'qty': '', 'unit': '', 'odd_unit': False}]
    return {
        'form': {name: post.get(name, '').strip() for name in _HEADER_FIELDS},
        'bos_form': {
            'sections': sections,
            'bos_picked': DCLineItem.BOS in picked,
            'has_boq': bos_list.has_boq,
            'nothing_sent': not any(row['sent'] for row in entry_rows),
            'unnamed_challans': bos_list.unnamed_challans,
            'gone': gone, 'groups': groups, 'categories': categories,
            'typed_rows': [{**row, 'suffix': _TYPED_BASE + i} for i, row in enumerate(typed)],
            'typed_next': _TYPED_BASE + len(typed),
            'units': BOS_UNIT_CHOICES,
            'summary': _summary(posted_rows),
        },
    }
