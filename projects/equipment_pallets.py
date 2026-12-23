"""
Pallets and the equipment register on RESCO (OPEX) sites — WRN-B1 (rulings WR1 to WR5 and
the 23 Dec 2026 pre-flight answers).

Horizon services RESCO sites for 25 years, so it must know which module serials are on
which site. Modules arrive on pallets, each with a printed sheet: a pallet (HU) number,
model, item code, watts and one serial per module. A pallet is recorded here with one
ResidentialEquipment row per serial, in the register Residential sites already use.

THE ONLY WRITERS of Pallet, and of ResidentialEquipment rows on RESCO sites: add_pallet(),
void_pallet() and void_opex_item(). There is no edit and no move (WR4): a mistake is voided
and added again. Residential sites keep om_equipment.py's writers, which are untouched, and
every writer here refuses a site that is not RESCO.

NO SCREENS YET, and no supplier's serial pattern is checked here: that belongs to the
session that reads the sheets.

AUDIT TRAIL: the pallet and item rows say who, when and why. No change rows (that table
records field edits only), no upload rows and no ActivityLog lines (as OM-R-B2 answer 11).

LOCK ORDER: THE CHALLAN, THEN THE PROJECT. views.confirm_grn and override_grn lock the
challan and then write an ActivityLog row, whose foreign key needs a share of the project
row. Taking the project first here could leave each side waiting for the other. A void
touches no challan and locks the project only.

Imports om_equipment, which imports views; a view module that needs this one must not be
imported by views.
"""

from django.db import IntegrityError, transaction
from django.utils import timezone

from .grn_damage import lock_challan
from .models import DCLineItem, DeliveryChallan, Pallet, Project, ResidentialEquipment
from .om_equipment import EquipmentRefused, _clash_message
from .permissions import (
    PALLET_MANAGER_PATHS, PALLET_PATH_SCM, equipment_site_writable_opex,
    user_can_add_pallet, user_can_void_opex_equipment,
)

E = ResidentialEquipment

#: The largest values the columns hold: watts is copied to ResidentialEquipment.rating,
#: numeric(8,2), and printed_count is a smallint. Refused here in words, not by Postgres.
WATTS_MAX = 999999
PRINTED_COUNT_MAX = 32767

NOT_A_RESCO_SITE = 'Pallets are recorded on RESCO sites only.'
SITE_CLOSED = 'This site is cancelled or deleted, so its equipment register cannot be changed.'
MAY_NOT_ADD = 'You cannot add a pallet here.'
MAY_NOT_VOID = 'You cannot void equipment on this site.'
CHALLAN_NOT_THIS_SITE = 'That delivery challan belongs to another site.'
RECEIPT_FIRST = 'Record the receipt for this challan first.'
NO_MODULES_LINE = 'This challan has no Solar Modules line.'
VOID_NOTE_REQUIRED = 'Say why this is being voided.'
PALLET_VOID_PREFIX = 'Pallet voided: '


class PalletRefused(EquipmentRefused):
    """A writer here refused and wrote nothing. `errors` holds one message per reason (every
    clashing serial has its own); str(exc) is all of them, for a caller that shows one."""

    def __init__(self, *errors):
        self.errors = list(errors)
        super().__init__(' '.join(self.errors))


def _text(value):
    return (value or '').strip()


def _lock_project(project):
    """The project row, read and locked for the rest of the transaction, as the register's
    other writers do: its status and the person's right are asked of this row."""
    return Project.objects.select_for_update().get(pk=project.pk)


def _refuse_unwritable(project):
    """WR2, in words. Asked before who the person is, so a manager of a cancelled site is
    told about the site and not that they lack the right."""
    if project.project_type != 'OPEX':
        raise PalletRefused(NOT_A_RESCO_SITE)
    if not equipment_site_writable_opex(project):
        raise PalletRefused(SITE_CLOSED)


def _serial_clashes(normalised):
    """{serial_normalised: project_id} for the serials already held by an ACTIVE panel on
    any site. One query for any number of serials, on (item_type, serial_normalised) — the
    columns of the partial unique index, in its order."""
    return dict(E.objects
                .filter(voided_at__isnull=True, item_type=E.PANEL,
                        serial_normalised__in=normalised)
                .values_list('serial_normalised', 'project__project_id'))


def _number_error(value, label, most):
    # bool is an int in Python; True must not read as 1.
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= most:
        return f'{label} must be a whole number from 1 to {most}.'
    return ''


def _length_errors(values):
    """One message per text longer than its column. `values` is [(label, text, field)]."""
    errors = []
    for label, text, column in values:
        most = column.max_length
        if len(text) > most:
            errors.append(f'{label} is longer than {most} characters.')
    return errors


def _serial_errors(serials, printed_count, shortfall_reason):
    """Every fault of the typed list itself: blank, too long, twice, too many or too few.
    `printed_count` is None when it was itself refused, and the count is then not asked."""
    if not serials:
        return ['Enter at least one serial.']
    errors, seen, most = [], set(), E._meta.get_field('serial').max_length
    for position, serial in enumerate(serials, start=1):
        normalised = E.normalise_serial(serial)
        if not normalised:
            errors.append(f'Serial {position} is blank.')
        elif len(serial) > most:
            errors.append(f'Serial {position} is longer than {most} characters.')
        elif normalised in seen:
            errors.append(f'Serial {serial} is in the list more than once.')
        seen.add(normalised)
    if printed_count is None:
        return errors
    count = len(serials)
    if count > printed_count:
        errors.append(f'{count} serials were entered, but the sheet says {printed_count}.')
    elif count < printed_count and not shortfall_reason:
        errors.append(f'{count} of {printed_count} serials were entered. Say why some are '
                      f'missing.')
    elif count == printed_count and shortfall_reason:
        # Refused, not ignored, so nothing typed is dropped silently (answer 6).
        errors.append('A reason for missing serials was given, but none are missing.')
    return errors


def _path_errors(path, challan, on_behalf_reason, backfill_note):
    """The reason each path needs, and a refusal of one it does not use (answer 5)."""
    errors = []
    if path == PALLET_PATH_SCM:
        if not on_behalf_reason:
            errors.append('Say why you are adding this pallet on behalf of the site team.')
    elif on_behalf_reason:
        errors.append('An on-behalf reason is only for SCM adding in place of the site team.')
    if challan is None:
        if not backfill_note:
            errors.append('Choose the delivery challan, or say in the note why there is none.')
    elif backfill_note:
        errors.append('A backfill note is only for a pallet with no delivery challan.')
    return errors


def _challan_errors(challan, grn):
    """What the locked challan must show before a pallet may name it, for every path."""
    errors = []
    # Answer 2: Expected means nothing is recorded as arrived. Every other status has a
    # receipt; a Rejected challan can still have left modules on site.
    if challan.status == DeliveryChallan.EXPECTED:
        errors.append(RECEIPT_FIRST)
    if not challan.line_items.filter(boq_category=DCLineItem.SOLAR_MODULES).exists():
        errors.append(NO_MODULES_LINE)
    if grn is not None and grn.challan_id != challan.pk:
        errors.append('That receipt belongs to another challan.')
    return errors


def add_pallet(user, project, *, hu_number, item_code, model, watts, printed_count, serials,
               make, challan=None, grn=None, on_behalf_reason='', backfill_note='',
               shortfall_reason=''):
    """Record one pallet and one 'received' panel per serial, all or nothing. Returns the
    Pallet. Raises PalletRefused, having written nothing.

    Access: user_can_add_pallet(), asked under the locks — a Site Engineer who may receive
    on the challan, SCM with a reason, the site's PM or coordinator, or Admin. The last
    two may leave the challan out, with a backfill note.

    `make` is stored on the items only. Query count is the same for any number of serials.
    """
    hu_number, item_code, model, make = map(_text, (hu_number, item_code, model, make))
    on_behalf_reason, backfill_note, shortfall_reason = map(
        _text, (on_behalf_reason, backfill_note, shortfall_reason))
    serials = [_text(serial) for serial in serials or []]
    hu_normalised = E.normalise_serial(hu_number)

    with transaction.atomic():
        # Challan first, then project: see LOCK ORDER at the top of this module.
        if challan is not None:
            challan = lock_challan(challan)
        locked = _lock_project(project)
        _refuse_unwritable(locked)
        if challan is not None:
            if challan.project_id != locked.pk:
                raise PalletRefused(CHALLAN_NOT_THIS_SITE)
            challan.project = locked  # the row just locked, so the helpers do not read it again
        # WR5: who may add, and by which rule, is in the helper's docstring. Asked here,
        # under the locks, so a right removed after the page opened refuses the save.
        path = user_can_add_pallet(user, locked, challan)
        if not path:
            raise PalletRefused(MAY_NOT_ADD)

        errors = _path_errors(path, challan, on_behalf_reason, backfill_note)
        if challan is not None:
            errors += _challan_errors(challan, grn)
        elif grn is not None:
            errors.append('A receipt needs its delivery challan.')
        if not hu_normalised:
            errors.append('Enter the pallet (HU) number.')
        if not model:
            errors.append('Enter the module model.')
        field = Pallet._meta.get_field
        errors += _length_errors([
            ('The pallet (HU) number', hu_number, field('hu_number')),
            ('The item code', item_code, field('item_code')),
            ('The model', model, field('model')),
            ('The make', make, E._meta.get_field('make'))])
        errors += filter(None, [_number_error(watts, 'Watts', WATTS_MAX)])
        count_error = _number_error(printed_count, 'The printed count', PRINTED_COUNT_MAX)
        errors += filter(None, [count_error])
        errors += _serial_errors(serials, None if count_error else printed_count,
                                 shortfall_reason)
        if errors:
            raise PalletRefused(*errors)

        # Same site, same number, still active. The project lock makes this answer final:
        # no other pallet of this site can be added until we commit.
        existing = (Pallet.objects
                    .filter(project=locked, hu_normalised=hu_normalised, voided_at__isnull=True)
                    .values_list('hu_number', flat=True).first())
        if existing is not None:
            raise PalletRefused(f'Pallet {existing} is already recorded on this site.')
        clashes = _serial_clashes([E.normalise_serial(serial) for serial in serials])
        if clashes:
            raise PalletRefused(*[
                _clash_message(serial, E.PANEL, clashes[E.normalise_serial(serial)], locked)
                for serial in serials if E.normalise_serial(serial) in clashes])

        now = timezone.now()
        try:
            # A savepoint, so the unique index firing (another site adding one of these
            # serials in the same instant, which no lock here covers) is a refusal and
            # takes the pallet back with it, not a broken transaction.
            with transaction.atomic():
                pallet = Pallet.objects.create(
                    project=locked, challan=challan, grn=grn, hu_number=hu_number,
                    hu_normalised=hu_normalised, item_code=item_code, model=model,
                    watts=watts, printed_count=printed_count,
                    shortfall_reason=shortfall_reason, on_behalf_reason=on_behalf_reason,
                    backfill_note=backfill_note, created_by=user.profile, created_at=now)
                E.objects.bulk_create([
                    E(project=locked, item_type=E.PANEL, make=make, model=model,
                      serial=serial, serial_normalised=E.normalise_serial(serial),
                      rating=watts, status=E.STATUS_RECEIVED, pallet=pallet,
                      created_by=user.profile, created_at=now)
                    for serial in serials])
        except IntegrityError:
            raise PalletRefused('Some of these serials were registered by someone else just '
                                'now. Nothing was saved; try again to see which.')
        return pallet


def _lock_for_void(user, project, note):
    """The shared start of both voids: lock the site, then ask about the site, the person
    and the note. Returns the stripped note."""
    locked = _lock_project(project)
    _refuse_unwritable(locked)
    # WR5: only the site's PM or coordinator and Admin void. Site Engineers and SCM add
    # and never take away, so a mistake of theirs is corrected by whoever runs the site.
    if not user_can_void_opex_equipment(user, locked):
        raise PalletRefused(MAY_NOT_VOID)
    note = _text(note)
    if not note:
        raise PalletRefused(VOID_NOTE_REQUIRED)
    return note


def void_pallet(user, pallet, note):
    """Void one pallet and every item on it that is still active (WR3), in one transaction.
    Its number and serials are free again. An item voided earlier keeps its own note.
    Access: user_can_void_opex_equipment(), under the lock. Raises PalletRefused."""
    with transaction.atomic():
        note = _lock_for_void(user, pallet.project, note)
        now = timezone.now()
        # Race: WHERE voided_at IS NULL makes the void conditional, so of two people
        # voiding one pallet the second updates 0 rows and is told so, and the first
        # void's who / when / note are never overwritten.
        if not (Pallet.objects.filter(pk=pallet.pk, voided_at__isnull=True)
                .update(voided_at=now, voided_by=user.profile, void_note=note)):
            raise PalletRefused('This pallet is already voided.')
        # Race: the same condition, so an item voided on its own just before keeps its
        # own void. None can join the pallet meanwhile: only add_pallet() sets the link.
        (E.objects.filter(pallet_id=pallet.pk, voided_at__isnull=True)
         .update(voided_at=now, voided_by=user.profile,
                 void_note=f'{PALLET_VOID_PREFIX}{note}'))


def void_opex_item(user, item, note):
    """Void one item on a RESCO site, with its mandatory note. Its serial is free again. The
    pallet stays active, even when this was its last active item, until it is voided
    itself. Access: user_can_void_opex_equipment(), under the lock. Raises PalletRefused."""
    with transaction.atomic():
        note = _lock_for_void(user, item.project, note)
        # Race: conditional, for the reason in void_pallet().
        if not (E.objects.filter(pk=item.pk, voided_at__isnull=True)
                .update(voided_at=timezone.now(), voided_by=user.profile, void_note=note)):
            raise PalletRefused('This item is already voided.')
