"""
OCF-B2a (M15) — writing a site's agreed M1-M3 amounts, shared by views.set_milestone_amounts
(the milestone card's pencil and the Done-gate pop-up) and by the Order Confirmation form's
Confirm (order_confirmation.confirm_order_confirmation).

TWO HALVES, BECAUSE THE COMMIT LIES BETWEEN THEM.
  write_amounts()   inside the caller's transaction. The caller has locked the site row with
                    no_key=True, asked who may save and checked the figures; nothing is
                    checked here.
  finish_amounts()  after that transaction has committed: the activity line, then the status
                    of each changed milestone recomputed from its confirmed receipts. Each
                    recompute takes its own milestone lock, so it must not run while the
                    caller still holds the site and all three rows.

THE RULES (OCF-B2c), shared by the amounts view and the PM side's one-milestone edit
(project_overview's update_milestone): no agreed amount of ₹0 (C1), and M1 + M2 + M3 equals
the contract value exactly once all three are set (C2). Both callers lock the site with
no_key=True first, then call lock_milestones(), and check against those rows (C6, A5). The
PM's edit writes its one row and its own log line itself. The Order Confirmation has its own
checks; the spreadsheet import has its own too and still accepts 0.
"""
import logging

from django.core.exceptions import ValidationError

from .models import PaymentMilestone, log_activity
from .money_format import format_rupees
from .number_input import parse_decimal_input
from .receipts import recompute_milestone_from_receipts

logger = logging.getLogger(__name__)

MILESTONE_NAMES = (PaymentMilestone.M1, PaymentMilestone.M2, PaymentMilestone.M3)

ZERO_REFUSED = '{} not updated. The amount must be more than ₹0.'
#: The PM side's one-milestone edit. No figure: the PM side may not see the price (C7).
ONE_BREAKS_TOTAL = ("{} not updated. M1, M2 and M3 would no longer add up to the contract "
                    "price. To move money between milestones, use 'Change all three amounts'.")
ONE_OUT_OF_DATE = ('{} not updated. Its amount was changed in PMS after you opened the page. '
                   'Check the amount and try again.')
#: The amounts view, for whoever may not see the price (Q2).
THREE_BREAK_TOTAL = ('The three amounts do not add up to the contract price. '
                     'No change was made.')
THREE_OUT_OF_DATE = ('The amounts were changed in PMS after you opened this page. Nothing was '
                     'saved. Reload the page and try again.')


def lock_milestones(project):
    """{name: row} of `project`'s milestones, locked until the caller's transaction ends.

    The caller already holds the site with no_key=True. Taken in name order, as Confirm
    takes them, so two writers of one site cannot wait on each other; a receipt holds one
    milestone and then needs the site only for its log rows, which that lighter lock lets
    in."""
    return {row.milestone_name: row for row in
            PaymentMilestone.objects.select_for_update().filter(project_id=project.pk)
            .order_by('milestone_name')}


def wrong_total(project, stored, changes):
    """The total M1 + M2 + M3 would have after `changes`, when that is not the contract
    value; otherwise None. `stored` and `changes` are {name: amount}.

    None as well when there is nothing to compare: an amount is still blank, or the site has
    no contract value. A contract value of 0 counts as none, as in Confirm: no three amounts
    above ₹0 could ever add up to it. Compared exactly, paise included."""
    amounts = [{**stored, **changes}.get(name) for name in MILESTONE_NAMES]
    if None in amounts or not project.contract_value:
        return None
    total = sum(amounts)
    return total if total != project.contract_value else None


def shown_amount(raw):
    """(was a copy sent, the amount in it) from a page's hidden copy of the amount it
    showed. An empty copy is a real one: the page showed a blank. Text that is no amount is
    not a copy a page wrote and is treated as not sent, as in the site pop-up."""
    if raw is None:
        return False, None
    try:
        return True, parse_decimal_input(raw, places=2, min_value=0, field_label='Amount')
    except ValidationError:
        return False, None


def one_amount_refusal(project, stored, name, amount, shown_copy):
    """Why the one-milestone edit may not set `name` to `amount`, or '' when it may.

    `stored` is {name: amount} from the locked rows, `shown_copy` shown_amount()'s answer.
    The amount PMS already holds is no change, whatever it is: a site with a wrong total or
    an old ₹0 must still take a new description or date (C4)."""
    if amount == stored[name]:
        return ''
    if amount == 0:
        return ZERO_REFUSED.format(name)
    sent, shown = shown_copy
    # Someone changed it while the page was open: the typed figure was chosen against an
    # amount that no longer stands (A1).
    if sent and shown != stored[name]:
        return ONE_OUT_OF_DATE.format(name)
    if wrong_total(project, stored, {name: amount}) is not None:
        return ONE_BREAKS_TOTAL.format(name)
    return ''


def total_message(contract, total):
    """The three-amount refusal with figures, for whoever may see the price. The wording is
    the one it always had; paise are shown when there are any, or a gap of 50 paise would
    read "Difference: ₹0"."""
    def rupees(value):
        return f'₹{value:,.0f}' if value == value.to_integral_value() else f'₹{value:,.2f}'
    return (f'Milestone amounts must sum to {rupees(contract)} (contract value). '
            f'Current total: {rupees(total)}. '
            f'Difference: {rupees(abs(contract - total))}.')


def write_amounts(project, amounts):
    """Save `amounts` ({'M1': Decimal, …}) on `project`'s milestones, creating a missing
    one. Returns {name: the saved row}. Runs inside the caller's transaction."""
    saved_rows = {}   # FIN-M-B5-5a: the saved rows, for the recompute in finish_amounts()
    for name, amount in amounts.items():
        saved_rows[name], _created = PaymentMilestone.objects.update_or_create(
            project=project, milestone_name=name,
            defaults={'amount': amount},
        )
    return saved_rows


def finish_amounts(project, actor, previous, amounts, saved_rows, *, keep_going=False):
    """Log the changed amounts and bring each changed milestone's status in step with its
    receipts. Call it only after the transaction that ran write_amounts() has committed.

    `previous` is {name: amount before the save}, read under the site lock; `actor` the
    UserProfile who saved.

    Returns the names whose status could not be recomputed. With keep_going False (the
    amounts view, whose behaviour is unchanged) the first failure is raised instead and the
    milestones after it are not recomputed. Confirm passes True: its amounts are already
    saved, so every milestone is tried and the page names the ones that failed."""
    # FIN-M-L (R15): old → new for each milestone whose amount really changed (equal
    # by value: 150000 == 150000.00); a missing row reads "blank". Identical amounts
    # write no line (ruling). The prefix is kept: tests_activity_money pins it and
    # migration 0121 stamped old rows by it.
    changed = [(n, a) for n, a in amounts.items() if previous.get(n) != a]
    if changed:
        log_activity(
            project, actor,
            'Set milestone amounts: ' + ', '.join(
                f'{n} {format_rupees(previous.get(n))} → {format_rupees(a)}'
                for n, a in changed),
            entity_type='Milestone',
            # AF-1: a money line. Its code is in activity_codes.MONEY_ACTIVITY_CODES, so
            # project pages hide it from viewers outside the project's money audience;
            # migration 0121 stamped the rows written before it had one.
            action_code='milestone_amounts_set',
        )
    # FIN-M-B5-5a (H5, FR24): once the agreed amount is set the status is recomputed
    # from confirmed receipts. After the amount line so the feed reads in order; each
    # recompute locks its row in its own atomic block and re-reads the amount there.
    # A no-op while CLIENT_RECEIPTS_LIVE is off (FR38).
    failed = []
    for name, _amount in changed:
        try:
            recompute_milestone_from_receipts(saved_rows[name], actor, 'agreed amount set')
        except Exception:
            if not keep_going:
                raise
            logger.exception('OCF-B2a: the status of %s on project %s could not follow its '
                             'receipts; its amount is saved', name, project.project_id)
            failed.append(name)
    return failed
