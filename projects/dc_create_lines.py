"""
BOS-B0 — reading the New Delivery Challan form so that nothing typed on it is lost.

create_delivery_challan calls this module for its lines, its text limits, its vendor and
warehouse, and for what a refused form shows again. Nothing here writes to the database.

THE ROW NUMBER. "Line 3" in a message is always the third row on the page. Every posted
row counts, an empty one included, and a refused form shows the same rows in the same
order, so the number is right on the page that was sent and on the page that comes back.

The field checks are dc_edit's own, imported unchanged, so the create and edit forms
refuse the same thing in the same words. This module imports dc_edit and models; neither
imports it, so there is no cycle.
"""
import re

from .dc_edit import _check_text, _read_line_fields, _resolve_choice
from .models import StockLocation, Vendor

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
