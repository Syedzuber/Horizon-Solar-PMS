"""
BOS-B2a — which materials are BOS, and what a site still needs of each BOS item.

THE SINGLE PLACE that says what BOS is: material_of(). Nothing else may hold a second copy
of the rule or of WORK_CODES.

THE FIGURES (ruling I6) are computed when asked and never stored:

    received good  received minus damaged, over all recorded lines of the item, whatever
                   the challan's status
    on the way     the quantity of lines with nothing recorded yet
    still to send  BOQ quantity - received good - on the way, never below 0

A line that names no item counts for nothing in any of them; the forms name those challans
instead (BosList.unnamed_challans), until SCM links the line to its item (BOS-B2b).

item_totals(), still_to_send(), material_of() and accb_name() are pure. BosList reads the
database, one query per thing it needs and only when it is needed.

Imports models, accb and site_drawings_views (for the one definition of "released");
dc_create_lines and views import this module, and it imports neither, so there is no cycle.
"""
import hashlib
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from functools import cached_property

from .accb import ACCB_CONFIGURED_CODE
from .models import BOQItem, BOQItemMaster, DCLineItem
from .site_drawings_views import STATE_RELEASED, _design_state
from .units import UNIT_CODES, UNIT_SPELLINGS

#: material_of()'s answer for work: labour and civil lines, which no challan delivers.
WORK = 'work'

#: Work, by item code and never by category: INC work (OPX-203..205) sits in the
#: catalogue's own category "BOS". OPX-187 is the civil trench.
WORK_CODES = frozenset({'OPX-187', 'OPX-203', 'OPX-204', 'OPX-205'})

#: The site types whose BOS lines name an item. Residential keeps free text (ruling I3).
BOS_ITEM_PROJECT_TYPES = ('OPEX', 'CAPEX')

_MATERIAL_BY_CATEGORY = {
    'Module': DCLineItem.SOLAR_MODULES, 'Solar Modules': DCLineItem.SOLAR_MODULES,
    'MMS': DCLineItem.STRUCTURE, 'Structure': DCLineItem.STRUCTURE,
    'Inverter': DCLineItem.INVERTER,
}


def material_of(code, category):
    """WORK, or the DCLineItem category a catalogue item is delivered under (ruling I2).

    BOS is the default on purpose: a category added to the catalogue later is BOS until
    somebody rules otherwise.
    """
    if code in WORK_CODES:
        return WORK
    return _MATERIAL_BY_CATEGORY.get(category, DCLineItem.BOS)


def names_bos_items(project):
    """True when a BOS line on `project`'s challans must name a catalogue item."""
    return project.project_type in BOS_ITEM_PROJECT_TYPES


# ---------------------------------------------------------------------------
# Units (BOS-B2b)
# ---------------------------------------------------------------------------

#: Spellings that count as one unit when an old line is linked to an item (ruling E4, Q5),
#: lower case and without a final dot. Wider than units.UNIT_SPELLINGS on purpose: that
#: list REWRITES a stored unit, this one only compares two. No conversion, ever: a bottle
#: is not a Nos.
_SAME_UNITS = {
    **{code.lower(): code for code in UNIT_CODES},
    **{old.lower().rstrip('.'): code for old, code in UNIT_SPELLINGS.items()},
    'm': 'Meter', 'mtrs': 'Meter', 'metre': 'Meter', 'metres': 'Meter', 'meters': 'Meter',
    'pkts': 'Pkt', 'packet': 'Pkt', 'packets': 'Pkt', 'pairs': 'Pair', 'sets': 'Set',
}


def same_unit(first, second):
    """True when two unit texts are one unit, spelt the same or in a way listed above."""
    first, second = (text.strip().lower().rstrip('.') for text in (first, second))
    return _SAME_UNITS.get(first, first) == _SAME_UNITS.get(second, second)


# ---------------------------------------------------------------------------
# The figures
# ---------------------------------------------------------------------------

def item_totals(lines):
    """{(item id, ACCB key or ''): (received good, on the way)}.

    `lines` are (item id, ACCB key, ordered, received, damaged). Pure. A line without an
    item is skipped. A short line's missing part is not "on the way": something was
    recorded on it, so what is missing has to be sent again (ruling I6).
    """
    totals = {}
    for item_id, accb_key, ordered, received, damaged in lines:
        if item_id is None:
            continue
        good, on_way = totals.get((item_id, accb_key or ''), (Decimal(0), Decimal(0)))
        if received is None:
            on_way += ordered
        else:
            good += received - (damaged or 0)
        totals[(item_id, accb_key or '')] = (good, on_way)
    return totals


def still_to_send(boq_quantity, good, on_way):
    """What is left to send of one item, never below 0. Pure."""
    return max(boq_quantity - good - on_way, Decimal(0))


# ---------------------------------------------------------------------------
# ACCB names
# ---------------------------------------------------------------------------

def _short_hash(text, length):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:length]


def accb_ref(config_key):
    """The form's value for one ACCB configuration: a short hash of its key, as
    order_views.accb_amount_field uses. The key itself is up to 512 characters."""
    return _short_hash(config_key, 16)


def _feeder_words(codes):
    """'2 x 63A MCB, 25A MCB' from the key's own option codes, in the key's order."""
    words = []
    for code, count in Counter(codes).items():
        option, _, spd = code.partition('+')
        breaker, _, rating = option.partition('-')
        words.append((f'{count} x ' if count > 1 else '') + f'{rating}A {breaker}'
                     + (' + SPD' if spd else ''))
    return ', '.join(words)


def accb_name(config_key):
    """The short name of one ACCB configuration, at most 255 characters (the challan
    line's column): 'ACCB Type-1 · In 125A MCCB, 63A MCB · Out 200A MCCB + SPD'.

    TWO CONFIGURATIONS NEVER SHARE A NAME. The name says everything the key says, in the
    key's own order, so it differs wherever the key does. accb.accb_summary() counts the
    feeders and leaves out their ratings, which made three real configurations read the
    same. Where the text can't be complete, a code made from the whole key is added: when
    it is too long to fit, and for a key that is not in today's format.
    """
    parts = config_key.split('|')
    if len(parts) == 3 and parts[1].startswith('IN:') and parts[2].startswith('OUT:'):
        name = (f'ACCB {parts[0]} · In {_feeder_words(parts[1][3:].split(","))} · '
                f'Out {_feeder_words(parts[2][4:].split(","))}')
        if len(name) <= 255:
            return name
    else:
        name = f'ACCB {config_key}'
    ending = f' … (code {_short_hash(config_key, 8)})'
    return name[:255 - len(ending)] + ending


# ---------------------------------------------------------------------------
# One site's list
# ---------------------------------------------------------------------------

@dataclass
class BosEntry:
    """One row the list can hold: a catalogue item, or one ACCB configuration of it."""
    item_id: int
    code: str
    category: str
    name: str               # what a challan line saves: the BOQ's text, else the catalogue's
    unit: str
    is_active: bool
    boq_quantity: Decimal = None   # None: not on the released BOQ
    accb_key: str = None           # set on a configured ACCB only

    @property
    def ref(self):
        return accb_ref(self.accb_key) if self.accb_key else ''

    @property
    def available(self):
        """May be sent: active, or retired but on this site's released BOQ (Q1). Design
        asked for that one while it was active, and SCM must be able to send it."""
        return self.is_active or self.boq_quantity is not None

    @property
    def needs_rating(self):
        """The one ACCB row of a site whose BOQ holds no ACCB: SCM types the rating."""
        return self.code == ACCB_CONFIGURED_CODE and self.accb_key is None


class BosList:
    """The BOS items of one RESCO or CAPEX site. Every read happens once, on first use:

      _catalogue      1 query   every RESCO item, retired ones too, so that a refusal can
                                say what is wrong with an item
      _boq_lines      1-2       the design's state (none on CAPEX), then the BOQ if released
      _challan_lines  1         the site's challan lines that are BOS or name an item

    Checking a posted form needs the first two only; showing one needs all three.
    """

    def __init__(self, project):
        self.project = project

    @cached_property
    def _catalogue(self):
        # The RESCO catalogue serves CAPEX too (ruling I5): there is no CAPEX catalogue.
        return list(BOQItemMaster.objects.filter(project_type='OPEX')
                    .order_by('sort_order', 'code')
                    .values_list('pk', 'code', 'category', 'description', 'unit', 'is_active'))

    @cached_property
    def _boq_lines(self):
        """The released BOQ's lines as (item id, description, unit, quantity, ACCB key), or
        [] when there is no released BOQ: never released, under revision, or CAPEX.

        `released` with a change request still open IS released: the design stands until
        the request is accepted. A line with no quantity, or 0 (a removed calculated line),
        asks for nothing, so it is not on the list's BOQ.
        """
        state, _assignment = _design_state(self.project)
        if state != STATE_RELEASED:
            return []
        return list(BOQItem.objects
                    .filter(boq__project=self.project, item_master__isnull=False,
                            boq_quantity__gt=0)
                    .order_by('serial_no', 'pk')
                    .values_list('item_master_id', 'description', 'uom', 'boq_quantity',
                                 'accb_config__config_key'))

    @cached_property
    def _challan_lines(self):
        # Lines that name an item, whatever category the edit form gave them since, and
        # the BOS lines that name none. Any challan status counts (ruling I6).
        return [row for row in
                DCLineItem.objects.filter(challan__project=self.project)
                .order_by('challan_id', 'pk')
                .values_list('item_master_id', 'accb_config_key', 'ordered_quantity',
                             'received_quantity', 'damaged_quantity', 'boq_category',
                             'challan__dc_number')
                if row[0] is not None or row[5] == DCLineItem.BOS]

    @cached_property
    def totals(self):
        return item_totals(row[:5] for row in self._challan_lines)

    @cached_property
    def unnamed_challans(self):
        """DC numbers of the site's challans with a BOS line the figures leave out, oldest
        first, each once: one that names no item, or an ACCB sent with a typed rating on a
        site whose BOQ now names the configurations (BOS-B2b, Q6). Read from the lines
        already loaded."""
        configured = {entry.item_id for entry in self.entries if entry.accb_key}
        return list(dict.fromkeys(
            row[6] for row in self._challan_lines
            if row[0] is None or (row[0] in configured and not row[1])))

    @cached_property
    def entries(self):
        """Every BOS row the list knows, in catalogue order, retired ones included.

        THIS ORDER NUMBERS THE CHALLAN'S LINES (dc_create_lines), on the server and in the
        page's summary alike. It does not depend on what was sent, so a receipt recorded
        between two attempts can't make "Line 3" mean another row.
        """
        on_boq = {}
        for item_id, name, unit, quantity, accb_key in self._boq_lines:
            line = on_boq.setdefault((item_id, accb_key or ''), [name, unit, Decimal(0)])
            line[2] += quantity
        accb_keys = {}
        for item_id, accb_key in on_boq:
            if accb_key:
                accb_keys.setdefault(item_id, []).append(accb_key)

        entries = []
        for pk, code, category, description, unit, is_active in self._catalogue:
            if material_of(code, category) != DCLineItem.BOS:
                continue
            for accb_key in accb_keys.get(pk, ['']):
                boq_name, boq_unit, quantity = on_boq.get((pk, accb_key), ('', '', None))
                boq_name = boq_name.strip()
                if accb_key:
                    name = accb_name(accb_key)
                else:
                    # The BOQ's own words where they fit the challan line's 255 characters.
                    name = boq_name if 0 < len(boq_name) <= 255 else description
                entries.append(BosEntry(
                    item_id=pk, code=code, category=category, name=name,
                    unit=boq_unit or unit, is_active=is_active, boq_quantity=quantity,
                    accb_key=accb_key or None))
        return entries

    @cached_property
    def by_ref(self):
        """{(item id, ACCB ref): entry}: how a posted row finds its entry."""
        return {(entry.item_id, entry.ref): entry for entry in self.entries}

    @cached_property
    def other_materials(self):
        """Ids of catalogue items that are not BOS, for the refusal's wording."""
        return {pk: code for pk, code, category, *_ in self._catalogue
                if material_of(code, category) != DCLineItem.BOS}

    @property
    def has_boq(self):
        """True when the released BOQ asks for at least one BOS item. A module-only BOQ
        reads as no BOQ: it has nothing to compare a BOS delivery with."""
        return any(entry.boq_quantity is not None for entry in self.entries)

    def figures(self, entry):
        """(received good, on the way) of `entry` on this site, or None if never sent."""
        if entry.needs_rating:
            # One row stands for every ACCB, so it shows what was sent of all of them.
            sent = [value for (item_id, _key), value in self.totals.items()
                    if item_id == entry.item_id]
            return tuple(map(sum, zip(*sent))) if sent else None
        return self.totals.get((entry.item_id, entry.accb_key or ''))
