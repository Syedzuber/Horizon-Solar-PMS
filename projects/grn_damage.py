"""
DG-B — damaged delivery at GRN: photos, the challan's damage Issue, and the draft that
keeps a refused GRN's typed values.

THE RULE (rulings R1-R11). When confirm_grn (SE) or override_grn (SCM) leaves a line with
damaged_quantity > 0, that line must end the submission with at least one LIVE photo
(already stored, or uploaded now) and at most DC_DAMAGE_PHOTO_MAX_PER_LINE. Lines whose
damage is RECORDED NOW (ruling QE: damaged > 0 and either the number changed or photos
were attached) also need the challan's damage Issue — the open one is reused with a
Comment, or a new one is raised from the submitter's description. A line whose damage is
set back to 0 leaves its photos and the Issue alone and adds a Comment (R7).

THE ORDER, which is what makes it all-or-nothing (R8). The two views call, in turn:

    check_page_figures()    GRN-S: the figures the page showed against the stored ones
    plan_damage()           reads, writes nothing, uploads nothing; every refusal is here
    upload_planned_photos() before the transaction; a partial run discards itself
    -- transaction.atomic() --
    lock_challan()          the challan row, so two GRNs cannot both raise an Issue
    reload_grn_lines()      DG-L: the lines again, as they are under the lock, and
                            GRN-S: check_page_figures() again, on those fresh rows
    recheck_damage_plan()   DG-L: plan_damage's checks again, on those fresh rows
    (the view's line saves, on the fresh rows, receipt columns only)
    record_damage()         Issue / Comment / photo rows, after a fresh Issue lookup
    (recalculate_dc_status on the locked challan, then notify_delivery_issue_raised)

and on ANY exception from the block they call discard_stored(). Nothing here changes how
_read_grn_lines parses or refuses, nor how recalculate_dc_status decides a status.

DG-L, WHY THE RELOAD. Everything before the lock reads the challan as the page-load saw
it, and the upload in between can take seconds. A DC-B3 edit (or a second GRN) that
commits in that window used to be undone: the views saved their pre-lock line copies
whole, so an edited description went back, a removed line was INSERTed again, and
recalculate_dc_status wrote the stale header back. Now the writes go to rows read under
the lock, and a GRN whose basis moved meanwhile is refused with the draft kept
(ChallanChangedMeanwhile). The damage Issue appearing or closing is NOT such a move: that
race stays record_damage()'s (ruling QK, DG-L Q2).

GRN-S, WHY THE FORM CARRIES FIGURES. DG-L sees only a change made after Save was pressed.
Both forms post every recorded line back, so a page opened before a correction put the old
figure back over it, without a word. Each line now posts the received, damaged and note it
showed when opened (seen_* fields); a line that no longer holds them refuses the whole GRN
(ReceiptsChanged). Those fields are only ever COMPARED: a receipt's "before" still comes
from the rows read under the lock.

BOS-B2b: AND WHAT THE LINE IS. A challan edit saved between opening the page and pressing
Save was accepted, because DG-L compares two reads of the same request. Each line now also
posts its category, ordered quantity, unit, item and name as shown (seen_line), checked by
the same function and refused in the same words.

This module imports models, storage, permissions and the notification senders; it is
imported by views.py and never imports it, so there is no cycle.
"""
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Exists, OuterRef

from .delivery_storage import (
    DAMAGE_PHOTO_STORAGE_OFF, DC_DAMAGE_PHOTO_MAX_PER_LINE, DeliveryStorageError,
    delivery_bucket, discard_unrecorded_damage_photo, upload_damage_photo,
    validate_damage_photo,
)
from .models import (
    Comment, DCLineDamagePhoto, DeliveryChallan, DeliveryChallanRevision, GoodsReceiptLine,
    Issue, REASON_CREATED, _qty_text, log_activity,
)
from .notifications import send_notification
from .notify import notify, resolve_recipients
from .permissions import project_managers
from .utils import record_transition

#: A damage description shorter than this says nothing a reader of the Issue can use.
DAMAGE_DESCRIPTION_MIN = 10

#: The POST field of the damage description, asked only when no damage Issue is open.
DAMAGE_DESCRIPTION_FIELD = 'damage_description'

#: An Issue in one of these statuses, on the challan, with a photo linked, is the
#: challan's damage Issue (R4). Resolved and Closed ones are history: new damage after
#: them raises a new Issue.
OPEN_DAMAGE_ISSUE_STATUSES = (Issue.OPEN, Issue.IN_PROGRESS)

GRN_DRAFT_CONFIRM = 'confirm'
GRN_DRAFT_OVERRIDE = 'override'

# Its own key, not issue_draft's: a refused GRN must never overwrite a refused Issue's
# draft, or the other way round.
_GRN_DRAFT_SESSION_KEY = 'grn_draft'

#: DG-L: the refusal when the challan moved between the page and the lock.
GRN_CHANGED_MEANWHILE = ('This challan changed while you were saving — please check and '
                         'submit again.')

#: GRN-S (S3): the refusal when a line no longer holds what the page showed.
RECEIPTS_CHANGED = ('Receipts changed after you opened this page. Please check the new '
                    'figures and save again.')

#: GRN-S: the same refusal for an engineer whose challan was completed meanwhile. Their
#: page has no form left, so it cannot ask them to save again.
RECEIPTS_CHANGED_RECEIVED = ('Receipts changed after you opened this page. This challan is '
                             'now fully received. If a figure is wrong, ask SCM to correct '
                             'it.')

#: GRN-S (S1): the hidden fields carrying what a line showed when the page was opened.
SEEN_RECEIVED_FIELD = 'seen_received_{}'
SEEN_DAMAGED_FIELD = 'seen_damaged_{}'
SEEN_NOTES_FIELD = 'seen_notes_{}'
#: BOS-B2b: what the line itself said, one value per text line (seen_line_text()).
SEEN_LINE_FIELD = 'seen_line_{}'

#: BOS-B3: the engineer's form asks "Is anything damaged, short or missing?" before any
#: figure. The answer, one tick per line with a problem, and that line's "Not arrived yet".
#: Here, not beside their reader in views, because the draft below keeps them too.
RECEIPT_ANSWER_FIELD = 'receipt_problem'
RECEIPT_ANSWER_NO = 'no'
RECEIPT_ANSWER_YES = 'yes'
RECEIPT_ANSWER_NONE = 'none'   # BOS-B3b: none of the remaining items came; later receipts only
PROBLEM_FIELD = 'problem_{}'
NOT_ARRIVED_FIELD = 'not_arrived_{}'

#: GRN-S: a note longer than this is cut in the refusal message; the page shows it whole.
_NOTE_IN_MESSAGE_MAX = 60

#: DG-L: what the GRN form shows about a line, and so what the person relied on. A change
#: to any of these on a posted line refuses the GRN (ruling Q1). The same columns as
#: dc_edit.LINE_EDIT_FIELDS — repeated, not imported: dc_edit imports this module, so the
#: import would be a cycle. tests_grn_damage pins that the two stay equal.
GRN_LINE_BASIS = ('boq_category', 'item_description', 'ordered_quantity', 'unit',
                  'item_master_id', 'item_code', 'accb_config_key')

#: DG-L: the columns a GRN writes, and the only ones its line saves name — the same set as
#: dc_edit.RECEIPT_FIELDS. With update_fields a save can never write another column back,
#: and a row deleted meanwhile raises instead of being INSERTed again.
GRN_RECEIPT_FIELDS = ('received_quantity', 'damaged_quantity', 'condition', 'grn_date',
                      'grn_confirmed_by', 'grn_notes', 'grn_on_behalf',
                      'grn_on_behalf_reason')


def photo_field(item):
    """The POST field carrying `item`'s damage photos (one input, `multiple`)."""
    return f'damage_photos_{item.pk}'


def _name(profile):
    return profile.user.get_full_name() or profile.user.username


def _line_label(item):
    return f'{item.boq_category} — {item.item_description}'


# ---------------------------------------------------------------------------
# The draft — a refused GRN keeps what was typed (R11)
# ---------------------------------------------------------------------------
#
# The GRN forms post and redirect, as before, so a refresh never re-posts. A refusal
# parks the raw typed strings in the session, tagged with the challan and the form, and
# delivery_challan_detail takes them out ONCE. Raw strings, not parsed values: a refused
# box is shown back as typed. Files cannot be put back into a file input, which is why
# the page says photos must be attached again.

def stash_grn_draft(request, challan, which, line_items, changed_lines=None):
    """Park what was typed for the next render of the challan page.

    GRN-S: the seen_* values go back exactly as they were posted, so a page refused for
    any other reason still carries the figures it was OPENED with. Reading them afresh
    here would let an old figure, shown back in its box, pass the check on the next save.
    Only a ReceiptsChanged refusal passes `changed_lines` (its fresh rows) and moves the
    page on to the new figures (S4). A line the form did not post was not on that page:
    it is left out, and is drawn as stored.
    """
    post = request.POST
    build = _posted_entry if changed_lines is None else _refreshed_entry
    entries = {str(item.pk): build(post, item)
               for item in (line_items if changed_lines is None else changed_lines)
               if f'received_qty_{item.pk}' in post}
    request.session[_GRN_DRAFT_SESSION_KEY] = {
        'where': f'grn:{challan.pk}:{which}',
        'lines': {pk: typed for pk, (typed, _seen) in entries.items()},
        'seen': {pk: seen for pk, (_typed, seen) in entries.items()},
        # BOS-B3 (R9): the engineer's answer and ticks. SCM's form posts none, so its
        # draft holds a blank answer and no tick.
        'answer': post.get(RECEIPT_ANSWER_FIELD, ''),
        'ticks': {pk: {'ticked': PROBLEM_FIELD.format(pk) in post,
                       'not_arrived': NOT_ARRIVED_FIELD.format(pk) in post}
                  for pk in entries},
        'description': post.get(DAMAGE_DESCRIPTION_FIELD, '').strip(),
        'on_behalf_reason': post.get('grn_on_behalf_reason', '').strip(),
    }


def _posted_entry(post, item):
    """One line's draft, every value as posted: (what was typed, what the page showed)."""
    typed = {
        'received': post.get(f'received_qty_{item.pk}', '').strip(),
        'damaged': post.get(f'damaged_qty_{item.pk}', '').strip(),
        'notes': post.get(f'grn_notes_{item.pk}', '').strip(),
    }
    return typed, {
        'seen_received': post.get(SEEN_RECEIVED_FIELD.format(item.pk), ''),
        'seen_damaged': post.get(SEEN_DAMAGED_FIELD.format(item.pk), ''),
        'seen_notes': post.get(SEEN_NOTES_FIELD.format(item.pk), ''),
        'seen_line': post.get(SEEN_LINE_FIELD.format(item.pk), ''),
    }


def _refreshed_entry(post, item):
    """One line's draft after ReceiptsChanged (S4): `item` is the row as it is now.

    Decided box by box, not line by line: a person who typed only the damaged count did
    not type the old received figure beside it, and keeping that would offer the undone
    figure again. A box counts as typed when it differs from what the page showed.

    With no usable seen_* values (S5, a page open during the deploy) a typed figure
    cannot be told from an old one. A recorded line then shows what is stored; a line
    never recorded has nothing to undo, so it keeps what was posted.
    """
    entry, _old_seen = _posted_entry(post, item)
    recorded = item.received_quantity is not None
    seen = _seen_figures(post, item)
    if seen is None:
        typed = dict.fromkeys(('received', 'damaged', 'notes'), not recorded)
    else:
        received, damaged, notes = seen
        typed = {
            'received': _number(entry['received']) != received,
            'damaged': _number(entry['damaged'] or '0') != damaged,
            # The note box is one line, so the browser drops a stored line break from it
            # but not from the hidden field: compared without breaks.
            'notes': (_plain_note(entry['notes']).replace('\n', '')
                      != notes.replace('\n', '')),
        }
    stored_received = str(item.received_quantity) if recorded else ''
    if not typed['received']:
        entry['received'] = stored_received
    # A never-recorded line keeps its box as posted: the SE form shows it blank (W4).
    if not typed['damaged'] and recorded:
        entry['damaged'] = str(item.damaged_quantity)
    if not typed['notes']:
        entry['notes'] = item.grn_notes or ''
    return entry, {'seen_received': stored_received,
                   'seen_damaged': str(item.damaged_quantity),
                   'seen_notes': item.grn_notes or '',
                   'seen_line': seen_line_text(item)}


def pop_grn_draft(request, challan):
    """The draft stashed for `challan`, with `which` ('confirm' or 'override') added, or
    None. Removed from the session when returned, so only the next render shows it.
    GRN-S: each line's page figures (seen_*) are handed over with its typed values."""
    draft = request.session.get(_GRN_DRAFT_SESSION_KEY)
    if not draft:
        return None
    for which in (GRN_DRAFT_CONFIRM, GRN_DRAFT_OVERRIDE):
        if draft.get('where') == f'grn:{challan.pk}:{which}':
            del request.session[_GRN_DRAFT_SESSION_KEY]
            seen, ticks = draft.get('seen', {}), draft.get('ticks', {})
            lines = {pk: {**typed, **seen.get(pk, {}), **ticks.get(pk, {})}
                     for pk, typed in draft['lines'].items()}
            for line in lines.values():
                _mark_open(line, draft.get('answer', ''))
            return dict(draft, which=which, lines=lines)
    return None


def _mark_open(line, answer):
    """BOS-B3: say which boxes the engineer's page must draw open for a refused line.

    `changed`: a box holds something other than what the page showed, so a recorded line's
    "Change" part is opened. `shown`: an unrecorded line carries a figure or a tick that its
    answer would hide (a form sent without JavaScript, or from before BOS-B3). It was
    refused for that, and a person cannot correct what the page does not show.
    """
    figures = bool(line['received'] or line['notes'] or line['damaged'] not in ('', '0'))
    line['changed'] = (
        _number(line['received']) != _number(line.get('seen_received'))
        or _number(line['damaged'] or '0') != _number(line.get('seen_damaged') or '0')
        or _plain_note(line['notes']) != _plain_note(line.get('seen_notes')))
    ticked = line.get('ticked', False)
    line['shown'] = (not (ticked and answer == RECEIPT_ANSWER_YES)
                     and (ticked or line.get('not_arrived', False) or figures))


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def open_damage_issue(challan):
    """The challan's damage Issue (R4): Open or In Progress, on this challan, with at
    least one photo linked — live or withdrawn (ruling QG). One query. The oldest wins if
    a race or old data left two."""
    return (Issue.objects
            .filter(delivery_challan=challan, status__in=OPEN_DAMAGE_ISSUE_STATUSES)
            .filter(Exists(DCLineDamagePhoto.objects.filter(issue=OuterRef('pk'))))
            .order_by('raised_at', 'pk')
            .first())


def damage_issue_assignee(project):
    """Who a new damage Issue is assigned to: the site's PM (R5), or None.

    Read from project.assigned_pm, the site's PM of record — written only by
    site_pm.change_site_pm(). No helper returns the PM alone: project_managers() leads
    with a coordinator when there is no PM. An inactive PM counts as no PM (ruling QB):
    an Issue assigned to someone who cannot log in is an unassigned Issue that looks
    assigned.
    """
    pm = project.assigned_pm
    if pm is None or not (pm.is_active and pm.user.is_active):
        return None
    return pm


def _photo_counts(challan):
    """{line_id: (live photos, all photos)} for the challan's lines. One query."""
    counts = {}
    rows = (DCLineDamagePhoto.objects.filter(line__challan=challan)
            .values_list('line_id', 'withdrawn_at'))
    for line_id, withdrawn_at in rows:
        live, total = counts.get(line_id, (0, 0))
        counts[line_id] = (live + (withdrawn_at is None), total + 1)
    return counts


# ---------------------------------------------------------------------------
# The plan — every refusal, before any upload
# ---------------------------------------------------------------------------

@dataclass
class DamageLine:
    """A line whose damage is recorded in this submission (ruling QE)."""
    item: object
    damaged: int
    files: list


@dataclass
class DamagePlan:
    recorded: list = field(default_factory=list)   # DamageLine
    cleared: list = field(default_factory=list)    # DCLineItem set to 0 that has photos
    description: str = ''
    # The damage Issue the page-time lookup found. record_damage() looks again under the
    # challan lock; a difference between the two is the race ruling QK settles.
    expected_issue_pk: int = None
    # DG-L: {line_id: (live, all)} photo counts the plan was decided on, so
    # recheck_damage_plan() can see one move. None when the plan asked nothing about damage.
    photo_counts: dict = None

    @property
    def files(self):
        return [f for line in self.recorded for f in line.files]


def plan_damage(request, challan, line_items, grn_lines):
    """Decide what this GRN records about damage. Returns (plan, errors).

    Writes nothing and uploads nothing, so a refusal here leaves no trace. `grn_lines` is
    _read_grn_lines()'s output, already free of quantity errors; `line_items` is the same
    evaluated queryset, so iterating it again costs no query. The stored
    damaged_quantity on each item is still the value BEFORE this submission: neither
    view writes a line until after this returns.

    File checks come last (R8): a submission with a missing photo is refused for that,
    not for a file it would have refused anyway.
    """
    read = {item.pk: damaged for item, _received, damaged, _condition, _notes in grn_lines}
    files_by_line = {item.pk: request.FILES.getlist(photo_field(item)) for item in line_items}

    plan, counts, errors = _check_lines(challan, line_items, read, files_by_line)
    if counts is None:
        return plan, []
    plan.photo_counts = counts

    issue = open_damage_issue(challan) if (plan.recorded or plan.cleared) else None
    plan.expected_issue_pk = issue.pk if issue else None
    plan.description = request.POST.get(DAMAGE_DESCRIPTION_FIELD, '').strip()
    if plan.recorded and issue is None and len(plan.description) < DAMAGE_DESCRIPTION_MIN:
        errors.append(f'Describe the damage (at least {DAMAGE_DESCRIPTION_MIN} characters). '
                      f'It becomes the description of the damage issue raised for this '
                      f'challan.')
    if errors:
        return None, errors

    if plan.files and not delivery_bucket():
        return None, [DAMAGE_PHOTO_STORAGE_OFF]
    for upload in plan.files:
        try:
            validate_damage_photo(upload)
        except DeliveryStorageError as exc:
            errors.append(str(exc))
    if errors:
        return None, errors
    return plan, []


def _check_lines(challan, line_items, read, files_by_line):
    """plan_damage()'s per-line checks (QF, R2, which lines record or clear damage),
    asked of `line_items` as they are. Returns (plan, photo counts, errors); the counts
    are None when nothing about damage was asked.

    Shared with recheck_damage_plan(), which asks them again of the rows read under the
    lock (DG-L). The description, the Issue lookup and the files themselves are not
    here: those are asked once, by plan_damage().
    """
    # A GRN with no damage, no prior damage and no photo is the GRN of before DG-B: no
    # photo query, no Issue lookup, nothing else asked.
    if not (any(read.values()) or any(files_by_line.values())
            or any(item.damaged_quantity for item in line_items)):
        return DamagePlan(), None, []

    counts = _photo_counts(challan)
    errors, plan = [], DamagePlan()
    for item in line_items:
        files = files_by_line.get(item.pk, [])
        label = _line_label(item)
        if item.pk not in read:
            # QF: a skipped line (blank received box) records nothing, so its photos
            # would be stored against nothing. Refused rather than dropped silently.
            if files:
                errors.append(f'{label}: photos were attached, but no received quantity '
                              f'was entered. Enter the quantity, or remove the photos.')
            continue
        damaged = read[item.pk]
        live, total = counts.get(item.pk, (0, 0))
        if damaged == 0:
            if files:
                errors.append(f'{label}: photos were attached, but no units are marked '
                              f'damaged. Enter the damaged quantity, or remove the photos.')
            elif item.damaged_quantity > 0 and total:
                plan.cleared.append(item)
            continue
        # R2, the end-state rule: what the line will hold once this submission is saved.
        if live + len(files) == 0:
            errors.append(f'{label}: {damaged} damaged — attach at least one photo of the '
                          f'damage.')
        elif live + len(files) > DC_DAMAGE_PHOTO_MAX_PER_LINE:
            errors.append(f'{label}: at most {DC_DAMAGE_PHOTO_MAX_PER_LINE} photos per line '
                          f'— {live} already on record and {len(files)} attached.')
        if files or damaged != item.damaged_quantity:
            plan.recorded.append(DamageLine(item=item, damaged=damaged, files=files))
    return plan, counts, errors


# ---------------------------------------------------------------------------
# Storage — before the transaction, discarded on any failure after it
# ---------------------------------------------------------------------------

def upload_planned_photos(plan, project):
    """Upload every planned photo. Returns [(DamageLine, stored dict)]. Raises
    DeliveryStorageError after discarding whatever this run already stored."""
    stored = []
    try:
        for line in plan.recorded:
            for upload in line.files:
                stored.append((line, upload_damage_photo(upload, project)))
    except DeliveryStorageError:
        discard_stored(stored)
        raise
    return stored


def discard_stored(stored):
    """Remove uploads no photo row records — after a rolled-back GRN. Never raises."""
    for _line, upload in stored:
        discard_unrecorded_damage_photo(upload)


# ---------------------------------------------------------------------------
# The writes — inside the views' transaction
# ---------------------------------------------------------------------------

class DamageIssueClosed(Exception):
    """The open damage Issue the page relied on was resolved or closed before this GRN
    took the lock, and no description was given to raise a new one (ruling QK). A
    refusal, raised inside the transaction so the line saves roll back with it."""


@dataclass
class DamageOutcome:
    issue: object
    created: bool


def lock_challan(challan):
    """Lock the challan row for the rest of the transaction.

    RACE: two GRNs on one challan at once (SE and SCM, or a double tap). Both can find no
    damage Issue and both would raise one. With the row locked, the second waits here
    until the first commits, then record_damage() looks again and finds the first one's
    Issue. A no-op on SQLite, which the test suite runs on; proved on Postgres by hand.
    """
    return DeliveryChallan.objects.select_for_update().get(pk=challan.pk)


class ChallanChangedMeanwhile(Exception):
    """DG-L: the challan moved between the page's reads and the lock — a posted line was
    removed or edited, or what the damage plan was decided on is no longer so. A refusal,
    raised inside the transaction so nothing written so far survives; the views discard
    the uploads and keep the draft, exactly as for DamageIssueClosed."""


class ReceiptsChanged(ChallanChangedMeanwhile):
    """GRN-S: a line no longer holds what the page showed, or the page did not say what it
    showed (S5). `errors` is one message per entry; `lines` the challan's rows as they are
    now, from which stash_grn_draft() moves the page on to the new figures."""

    def __init__(self, errors, lines):
        super().__init__(errors[0])
        self.errors = errors
        self.lines = lines


def _number(text):
    """The Decimal in `text`, None when blank, or `text` itself when it is not a number,
    which equals no stored figure. 4, 4.0 and 4.00 compare equal; blank is not 0."""
    text = (text or '').strip()
    if not text:
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        return text
    return value if value.is_finite() else text


def _plain_note(text):
    """A note as compared: browsers post a line break as CRLF whatever was stored, so
    without this every multi-line note would read as changed. The ends are stripped
    because the views strip a note before saving it."""
    return (text or '').replace('\r\n', '\n').replace('\r', '\n').strip()


def _seen_figures(post, item):
    """(received, damaged, note) as the page showed them for `item`, or None when a field
    is missing or unreadable. Received None means the line had never been recorded."""
    received, damaged, notes = (post.get(name.format(item.pk)) for name in (
        SEEN_RECEIVED_FIELD, SEEN_DAMAGED_FIELD, SEEN_NOTES_FIELD))
    if received is None or damaged is None or notes is None:
        return None
    received, damaged = _number(received), _number(damaged)
    if isinstance(received, str) or not isinstance(damaged, Decimal):
        return None
    return received, damaged, _plain_note(notes)


def seen_line_text(item):
    """What a GRN form shows a line to BE, as its hidden seen_line field carries it. The
    template writes the same six values in this order; the name is last because it is the
    only free text of any length. The item is its code: item_master can be emptied by a
    catalogue delete without the line becoming another item."""
    return '\n'.join((item.boq_category, str(item.ordered_quantity), item.unit,
                      item.item_code, item.accb_config_key or '', item.item_description))


def _line_parts(text):
    """seen_line_text() taken apart for comparing, or None when it is not one."""
    parts = text.replace('\r\n', '\n').replace('\r', '\n').split('\n', 5)
    if len(parts) != 6:
        return None
    parts[1] = _number(parts[1])
    return tuple(part.strip() if isinstance(part, str) else part for part in parts)


def _line_change_message(item, seen, editor, actor):
    """'BOS — DC cable: ordered 10 → 12, item none → OPX-059, changed by Asha Rao (challan
    edit).' `seen` is the page's _line_parts(); `editor` who made the challan's last edit."""
    now = _line_parts(seen_line_text(item))
    parts = []
    for i, label in ((0, 'category'), (5, 'name'), (1, 'ordered'), (2, 'unit')):
        if seen[i] != now[i]:
            old, new = (_qty_text(value[i]) if i == 1 and isinstance(value[i], Decimal)
                        else value[i] or 'blank' for value in (seen, now))
            parts.append(f'{label} {old} → {new}')
    if seen[3] != now[3]:
        parts.append(f"item {seen[3] or 'none'} → {now[3] or 'none'}")
    elif seen[4] != now[4]:
        parts.append(f'ACCB configuration of {now[3]} changed')
    who = ''
    if editor is not None:
        who = f', changed by {"you" if editor.pk == actor.pk else _name(editor)} (challan edit)'
    return f'{_line_label(item)}: {", ".join(parts)}{who}.'


def _last_editor(items):
    """{line pk: who made the challan's newest edit}, for the lines that edit left as they
    are now. A line it left otherwise (an admin edit since) is not in the answer: naming
    the editor would blame the wrong person. One query, on a refusal only."""
    last = (DeliveryChallanRevision.objects.filter(challan_id=items[0].challan_id)
            .select_related('revised_by__user').order_by('-revision_no').first())
    after = {line['id']: line for line in last.after['lines']} if last else {}
    return {item.pk: last.revised_by for item in items if item.pk in after and (
        after[item.pk]['item_description'], after[item.pk]['unit'],
        after[item.pk].get('item_code', item.item_code)) == (
        item.item_description, item.unit, item.item_code)}


def _last_changes(items):
    """{line pk: its newest GoodsReceiptLine}. Every write of these figures leaves one,
    so the newest says who made the line what it is now. One query, asked only when a
    GRN is being refused."""
    newest = {}
    rows = (GoodsReceiptLine.objects.filter(dc_line__in=[item.pk for item in items])
            .select_related('receipt__recorded_by__user').order_by('-receipt_id'))
    for row in rows:
        newest.setdefault(row.dc_line_id, row)
    return newest


def _changed_message(item, seen, last, actor):
    """'Inverter — Inverter 5kW: received 6 → 4, changed by Asha Rao (GRN-000052).'"""
    def quoted(note):
        short = (note if len(note) <= _NOTE_IN_MESSAGE_MAX
                 else note[:_NOTE_IN_MESSAGE_MAX].rstrip() + '…')
        return f'“{short}”' if note else 'blank'

    received, damaged, notes = seen
    parts = []
    if received != item.received_quantity:
        old, new = ('blank' if value is None else _qty_text(value)
                    for value in (received, item.received_quantity))
        parts.append(f'received {old} → {new}')
    if damaged != item.damaged_quantity:
        parts.append(f'damaged {_qty_text(damaged)} → {item.damaged_quantity}')
    if notes != _plain_note(item.grn_notes):
        parts.append(f'note {quoted(notes)} → {quoted(_plain_note(item.grn_notes))}')
    who = ''
    # Named only when that receipt left the line holding what it holds now; anything
    # else (an admin edit) would blame the wrong person.
    if (last is not None and last.receipt.recorded_by_id
            and last.received_after == item.received_quantity
            and last.damaged_after == item.damaged_quantity
            and _plain_note(last.grn_notes) == _plain_note(item.grn_notes)):
        name = ('you' if last.receipt.recorded_by_id == actor.pk
                else _name(last.receipt.recorded_by))
        who = f', changed by {name} ({last.receipt.number})'
    return f'{_line_label(item)}: {", ".join(parts)}{who}.'


def check_page_figures(post, lines, actor, *, form_closed=False):
    """GRN-S (S2, S5): raise ReceiptsChanged unless every line the form posted still holds
    the received, damaged and note the page showed, and (BOS-B2b E9) still is the line it
    showed. Writes nothing.

    Both views ask it twice. FIRST, before any other refusal or upload, so an old page is
    told so rather than asked for a photo. Again under the lock, from reload_grn_lines(),
    for a change committed while this GRN was uploading. A line the form did not post was
    added after the page was opened: the GRN does not write it, so it is not asked about.
    `form_closed` is confirm_grn's, True on a Received challan: it picks the wording only.
    """
    lines = list(lines)
    missing, changed, edited = False, [], []
    for item in lines:
        if f'received_qty_{item.pk}' not in post:
            continue
        shown = _line_parts(post.get(SEEN_LINE_FIELD.format(item.pk), ''))
        if shown is None:
            # Not asked on a completed challan: the engineer's form saves nothing there,
            # and the view's own refusal is the one that applies.
            missing = missing or not form_closed
        elif shown != _line_parts(seen_line_text(item)):
            edited.append((item, shown))
        seen = _seen_figures(post, item)
        if seen is None:
            missing = True
        elif seen != (item.received_quantity, item.damaged_quantity,
                      _plain_note(item.grn_notes)):
            changed.append((item, seen))
    if not missing and not changed and not edited:
        return
    last = _last_changes([item for item, _seen in changed]) if changed else {}
    editors = _last_editor([item for item, _shown in edited]) if edited else {}
    raise ReceiptsChanged(
        [RECEIPTS_CHANGED_RECEIVED if form_closed else RECEIPTS_CHANGED] + [
            _line_change_message(item, shown, editors.get(item.pk), actor)
            for item, shown in edited] + [
            _changed_message(item, seen, last.get(item.pk), actor) for item, seen in changed],
        lines)


def reload_grn_lines(locked, grn_lines, post, actor, *, form_closed=False):
    """The challan's lines as they are now, and `grn_lines` with each item swapped for its
    fresh row. Call right after lock_challan(), with the row it returned. One query.

    Raises ChallanChangedMeanwhile when a posted line no longer exists (saving the stale
    copy would INSERT it again) or differs in a GRN_LINE_BASIS column (the receipt would
    be recorded against an item the person never saw). Lines added meanwhile, and lines
    the GRN skipped, are not its business: it writes neither.

    GRN-S: then asks check_page_figures() of the fresh rows, skipped lines included, and
    lets its ReceiptsChanged through. After the check above, so an edited line is refused
    in its own words.
    """
    fresh_lines = list(locked.line_items.all())
    by_pk = {line.pk: line for line in fresh_lines}
    rebound = []
    for item, received_qty, damaged_qty, condition, grn_notes in grn_lines:
        fresh = by_pk.get(item.pk)
        if fresh is None or any(getattr(fresh, name) != getattr(item, name)
                                for name in GRN_LINE_BASIS):
            raise ChallanChangedMeanwhile(GRN_CHANGED_MEANWHILE)
        rebound.append((fresh, received_qty, damaged_qty, condition, grn_notes))
    check_page_figures(post, fresh_lines, actor, form_closed=form_closed)
    return fresh_lines, rebound


def recheck_damage_plan(plan, locked, fresh_lines, fresh_grn_lines):
    """Ask plan_damage()'s per-line checks again, of the rows read under the lock, and
    point the plan at those rows. Raises ChallanChangedMeanwhile when the answer differs:
    a check now fails, a different set of lines records or clears damage, or a posted
    line's live photo count moved. At most one query (the photo counts).

    WHY, when the plan already passed: it was decided on the stored damaged_quantity and
    photo counts of the page-time copies. A second GRN in the window can change both, and
    a plan built on the old values would record a Comment, or skip one, for damage that is
    no longer what it said. Same answer means same plan, so the plan's files, description
    and expected Issue all still hold. The Issue itself is NOT asked again here:
    record_damage() does that, and decides that race (ruling QK, DG-L Q2).
    """
    read = {item.pk: damaged for item, _received, damaged, _condition, _notes in fresh_grn_lines}
    files_by_line = {line.item.pk: line.files for line in plan.recorded}
    fresh, counts, errors = _check_lines(locked, fresh_lines, read, files_by_line)
    if errors:
        raise ChallanChangedMeanwhile(GRN_CHANGED_MEANWHILE)
    # Sets, not lists: DCLineItem orders by category only, so two reads may tie apart.
    if ({line.item.pk for line in fresh.recorded} != {line.item.pk for line in plan.recorded}
            or {item.pk for item in fresh.cleared} != {item.pk for item in plan.cleared}):
        raise ChallanChangedMeanwhile(GRN_CHANGED_MEANWHILE)
    if plan.photo_counts is not None and counts is not None:
        for pk in read:
            if counts.get(pk, (0, 0))[0] != plan.photo_counts.get(pk, (0, 0))[0]:
                raise ChallanChangedMeanwhile(GRN_CHANGED_MEANWHILE)

    # The stored tuples upload_planned_photos() returned hold these same DamageLine
    # objects, so record_damage()'s photo rows and Comment lines see the fresh rows too.
    by_pk = {line.pk: line for line in fresh_lines}
    for line in plan.recorded:
        line.item = by_pk[line.item.pk]
    plan.cleared = [by_pk[item.pk] for item in plan.cleared]
    return plan


def record_damage(plan, challan, project, profile, stored, *, receipt=None):
    """Write the damage Issue or its Comment and the photo rows. Call inside the
    transaction, after lock_challan() and the line saves. Returns a DamageOutcome, or
    None when there was nothing to record or nowhere to record it.

    `receipt` (NTF-DCG 4a, ruling P5) is the GoodsReceipt the GRN view wrote just
    before this call; every photo row stored now carries it, so a receipt can list the
    photos taken with it. Optional so a caller without one still works; both GRN views
    pass it."""
    if not plan.recorded and not plan.cleared:
        return None
    issue, created, comment_lines = open_damage_issue(challan), False, []
    name = _name(profile)

    if plan.recorded:
        if issue is None:
            if len(plan.description) < DAMAGE_DESCRIPTION_MIN:
                raise DamageIssueClosed(
                    'The damage issue on this challan was resolved or closed while you '
                    'were working. Describe the damage to raise a new one.')
            title = f'Damaged delivery — DC {challan.dc_number}'
            # R5, and QJ: the same Issue, ledger row and activity line create_delivery_issue
            # writes for a delivery issue.
            issue = Issue.objects.create(
                project=project, delivery_challan=challan, task=None, title=title,
                description=plan.description, severity=Issue.HIGH, status=Issue.OPEN,
                raised_by=profile, assigned_to=damage_issue_assignee(project),
            )
            record_transition(issue, to_status=Issue.OPEN, actor=profile,
                              reason_code=REASON_CREATED, remark=title)
            log_activity(project, profile,
                         f'Raised delivery issue: {title} ({Issue.HIGH}) on DC '
                         f'{challan.dc_number}',
                         entity_type='Issue', entity_id=issue.pk, action_code='issue_created')
            created = True
        else:
            # QK: the page found no open Issue and asked for a description, and one was
            # raised meanwhile. The description is kept, in the Comment, not dropped.
            if plan.expected_issue_pk is None and plan.description:
                comment_lines.append(plan.description)
            comment_lines += [
                f'{name} recorded damage on {_line_label(line.item)}: {line.damaged} damaged'
                for line in plan.recorded
            ]
        for line, upload in stored:
            DCLineDamagePhoto.objects.create(line=line.item, issue=issue, receipt=receipt,
                                             uploaded_by=profile, **upload)

    # R7: damage set back to 0 on a line that has photos. The photos and the Issue are
    # left exactly as they are; the Comment is the record that it changed.
    if plan.cleared and issue is not None:
        comment_lines += [f'damage on {_line_label(item)} set to 0 by {name}'
                          for item in plan.cleared]

    if comment_lines:
        # QL: one Comment per submission, one line per line. Comment creation sends no
        # notification anywhere in the app (no signal; create_issue_comment only logs),
        # so nothing is sent here either; the activity line is create_issue_comment's.
        Comment.objects.create(project=project, task=None, issue=issue, parent=None,
                               author=profile, body='\n'.join(comment_lines))
        log_activity(project, profile, f'Commented on issue: {issue.title}',
                     entity_type='Comment', entity_id=issue.pk, action_code='issue_commented')

    return DamageOutcome(issue=issue, created=created) if issue is not None else None


def damage_message(outcome):
    """The sentence the GRN's success message ends with, or ''."""
    if outcome is None:
        return ''
    if not outcome.created:
        return ' The damage was added to the open damage issue for this challan.'
    message = f' Damage issue raised: "{outcome.issue.title}".'
    if outcome.issue.assigned_to_id is None:
        message += ' It is unassigned: this site has no active PM.'
    return message


# ---------------------------------------------------------------------------
# Notifications — a delivery issue raised
# ---------------------------------------------------------------------------

def notify_delivery_issue_raised(issue, actor):
    """The notices for a newly raised delivery issue. Shared by create_delivery_issue
    and the GRN damage path.

    MOVED VERBATIM from create_delivery_issue (pre-flight 6): the assignee gets the
    issue_raised event (in-app + email, after commit) and the WhatsApp leg (after
    commit); every other manager an immediate in-app nudge, which is a database row and
    so rolls back with the caller's transaction.

    NTF-DCG 5c (E7, N6). The GRN path no longer also tells every active SCM user: the
    `also_tell` argument it passed (DG-B ruling R6) and damage_issue_scm_recipients()
    are gone, because SCM now see the damage in the goods-receipt email (grn_notify).
    Both paths therefore send exactly what create_delivery_issue always sent.
    """
    project, title, profile = issue.project, issue.title, actor
    assigned_to = issue.assigned_to
    raiser_name = profile.user.get_full_name() or profile.user.username
    _ic_link = f'/issues/{issue.pk}/'
    values = {'customer_name': project.customer_name,
              'project_id': project.project_id,
              'issue_title': title, 'raised_by_name': raiser_name}
    if assigned_to and assigned_to != profile:
        # In-app and email through notify() (T3a): wording from the issue_raised event or
        # Admin's active version, sent after commit, raiser and deactivated people dropped.
        # log_label keeps the template_name these rows always carried.
        notify(
            'issue_raised', recipients=[assigned_to], actor=profile,
            related_project=project, link=_ic_link, log_label='issue_created',
            values=values,
        )
        # WhatsApp is still sent here, template and params unchanged, until the WhatsApp
        # phase. resolve_recipients() gives it exactly notify()'s recipients (ruling Q3)
        # and on_commit gives it notify()'s timing, so a rolled-back issue sends nothing.
        _ic_whatsapp = resolve_recipients([assigned_to], profile)

        def _send_issue_whatsapp():
            for _wa in _ic_whatsapp:
                send_notification(
                    recipient=_wa,
                    message=(f'A new issue has been raised on project '
                             f'{project.customer_name}: "{title}". Please login to '
                             f'review and coordinate resolution.'),
                    channels=['whatsapp'],
                    link=_ic_link,
                    template='issue_created',
                    template_params=[project.customer_name,
                                     _wa.user.get_full_name() or _wa.user.username,
                                     project.customer_name, raiser_name],
                    related_project=project,
                    actor=profile,
                )
        transaction.on_commit(_send_issue_whatsapp, robust=True)

    # Notify every project manager (PM + coordinators), skipping the raiser and the
    # assignee (who are notified through other paths). project_managers() dedupes.
    for _mgr in project_managers(project):
        if _mgr != profile and _mgr != assigned_to:
            send_notification(
                recipient=_mgr,
                message=f'Issue "{title}" raised on {project.project_id} — {project.customer_name}.',
                channels=['in_app'],
                link=f'/issues/{issue.pk}/',
                related_project=project,
                actor=profile,
            )
