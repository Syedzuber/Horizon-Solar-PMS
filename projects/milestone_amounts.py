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

The PM's one-milestone edit (project_overview's update_milestone) and the spreadsheet import
write one row each with their own log line and do not come here.
"""
import logging

from .models import PaymentMilestone, log_activity
from .money_format import format_rupees
from .receipts import recompute_milestone_from_receipts

logger = logging.getLogger(__name__)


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
