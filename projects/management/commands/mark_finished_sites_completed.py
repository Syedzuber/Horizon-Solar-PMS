"""CX-B3 (P6, CX-A2 answer 1), written 2026-12-17. The one-time day-one command: mark the
Residential sites that were already finished before "Mark Completed" existed as Completed.

    python manage.py mark_finished_sites_completed                          # dry run
    python manage.py mark_finished_sites_completed --apply --actor <admin username>

THE RULE, COMPUTED AT RUN TIME (never a hard-coded list): Residential, not deleted, not a
test site, status Active or In Progress, and the Customer Handover task Done (applicable)
OR an active O&M handover record. HRP-RES-2026-013 is left out BY NAME: its PM marks it
Completed by hand (CX-A2 answer 1). On the 11 Dec copy the rule picks 022, 025, 028, 030,
037, 038, 039, 040, 041 and 043; the dry run names any site added to or missing from
that list (RULING_SITES), for Zuber to compare.

THE DATE (CX-A2 answer 2). A site with an active handover record gets that record's
commissioning date as its completion date; when the record's date was submitted
unchanged from the form's pre-fill (commissioning_date_prefilled, 043) the activity line
says "date not confirmed". Every other site gets no date ("Not recorded"); the handover
form asks for it later (P4). Never a task's click time.

WHAT --apply WRITES, PER SITE, IN ITS OWN TRANSACTION, through
project_status.mark_completed_day_one(): status Completed (Commissioned), commissioned_at
(or left blank), ONE ledger row from the current status (so reopen works, A3) and ONE
activity line (code project_completed_day_one, outside every activity count). NO
NOTIFICATIONS. Under the site's row lock the rule is asked again: a site that no longer
qualifies is skipped and named. One site failing leaves the others applied; the command
then ends with an error naming it.

ACTOR. --actor must pass permissions.user_can_run_day_one (an active Admin). Checked
before anything is read, and again for every site by the writer.

SAFE TO RE-RUN. A Completed site is no longer Active or In Progress, so the rule does not
pick it; the summary lists such sites as "already Completed". A second --apply writes 0.

The database URL is never printed: the command reads Django's settings like any other.
"""
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Subquery

from projects.models import Project, ResidentialHandover, Task
from projects.permissions import COMPLETABLE_STATUSES, user_can_run_day_one
from projects.project_status import (ProjectStatusRefused, completion_date_problem,
                                     mark_completed_day_one)
from projects.utils import applicable_tasks_q

#: CX-A2 answer 1: left out by name; its PM marks it Completed by hand.
EXCLUDED_BY_NAME = {'HRP-RES-2026-013': 'left out by name: its PM marks it by hand '
                                        '(CX-A2 answer 1)'}

#: CX-A2 answer 1: the sites the ruling expects on the 11 Dec copy. For comparison only;
#: the rule, not this list, decides.
RULING_SITES = tuple(f'HRP-RES-2026-{n:03d}' for n in (22, 25, 28, 30, 37, 38, 39, 40, 41, 43))

RESIDENTIAL = 'Residential'
COMPLETED = 'Commissioned'


def rule_sites(statuses=COMPLETABLE_STATUSES):
    """The Residential, not deleted, not test sites in `statuses` with Customer Handover
    Done (applicable) or an active handover record, annotated with what the command
    prints: the two reasons and the active record's commissioning date and pre-fill flag.
    ONE QUERY. The name exclusion is NOT applied here, so the dry run can say when 013
    would otherwise qualify; qualifying_sites() applies it.

    The Customer Handover task is found by template code, the stable identity
    om_residential and the EPC report use; a Not Applicable task does not count."""
    handover_done = Task.objects.filter(
        applicable_tasks_q(), phase__project=OuterRef('pk'),
        template_task__code=ResidentialHandover.TASK_CODE, status=Task.DONE)
    # At most one active record per site (a database constraint); order_by() clears the
    # default ordering, which would join only to sort.
    active = ResidentialHandover.objects.filter(project=OuterRef('pk'),
                                                withdrawn_at__isnull=True).order_by()
    return (Project.objects
            .filter(project_type=RESIDENTIAL, is_deleted=False, is_test=False,
                    status__in=statuses)
            .annotate(day_one_handover_done=Exists(handover_done),
                      day_one_has_record=Exists(active),
                      day_one_record_date=Subquery(active.values('commissioning_date')[:1]),
                      day_one_record_prefilled=Subquery(
                          active.values('commissioning_date_prefilled')[:1]))
            .filter(Q(day_one_handover_done=True) | Q(day_one_has_record=True))
            .order_by('project_id'))


def qualifying_sites():
    """The day-one sites (P6): rule_sites() without the sites left out by name."""
    return rule_sites().exclude(project_id__in=EXCLUDED_BY_NAME)


def reason_text(site):
    """Why `site` qualifies, as the dry run prints it."""
    parts = []
    if site.day_one_handover_done:
        parts.append('Customer Handover Done')
    if site.day_one_has_record:
        parts.append('active handover record')
    return ' + '.join(parts)


def plan_date(site):
    """(completion date or None, note for the activity line) for `site` (CX-A2 answer 2):
    the active record's commissioning date where one exists, else blank."""
    day = site.day_one_record_date
    if day is None:
        return None, 'No completion date recorded.'
    note = f'Completion date {day:%d %b %Y}, copied from the handover record'
    if site.day_one_record_prefilled:
        return day, f'{note} (date not confirmed).'
    return day, f'{note}.'


def date_text(site):
    day, _ = plan_date(site)
    if day is None:
        return 'blank'
    return f'{day:%d %b %Y}' + (' (not confirmed)' if site.day_one_record_prefilled else '')


class Command(BaseCommand):
    help = ('CX-B3: mark the Residential sites already finished as Completed, once. Dry run '
            'unless --apply --actor <admin username>.')

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Write. Without it nothing is written.')
        parser.add_argument('--actor', help='Username of the active Admin running it.')

    def handle(self, *args, **options):
        apply = options['apply']
        actor = None
        if apply:
            # P6: an active Admin only; see permissions.user_can_run_day_one.
            username = options.get('actor')
            if not username:
                raise CommandError('--apply needs --actor <username of an active Admin>.')
            actor = User.objects.filter(username=username).select_related('profile').first()
            if actor is None or not user_can_run_day_one(actor):
                raise CommandError(f'{username!r} is not an active Admin. Nothing written.')

        sites = list(qualifying_sites())
        out = self.stdout
        out.write(f'{"APPLY" if apply else "DRY RUN"}: {len(sites)} site(s) qualify.')
        for site in sites:
            problem = (completion_date_problem(site, site.day_one_record_date)
                       if site.day_one_record_date is not None else None)
            line = (f'  {site.project_id}  {site.customer_name}  [{site.status}]  '
                    f'{reason_text(site)}  date: {date_text(site)}')
            if problem:
                line += f'  !! date refused: {problem}'
            out.write(line)

        excluded = [s for s in rule_sites() if s.project_id in EXCLUDED_BY_NAME]
        for site in excluded:
            out.write(f'  {site.project_id}  would qualify, {EXCLUDED_BY_NAME[site.project_id]}')
        already = list(rule_sites(statuses=(COMPLETED,)))
        if already:
            out.write('Already Completed (skipped): '
                      + ', '.join(s.project_id for s in already))

        # A ruling site already Completed (a second run) is accounted for, not missing.
        picked = {s.project_id for s in sites}
        done = {s.project_id for s in already}
        added = sorted(picked - set(RULING_SITES))
        missing = sorted(set(RULING_SITES) - picked - done)
        out.write(f'Compared with the ruling\'s {len(RULING_SITES)}: '
                  f'added {", ".join(added) or "none"}; missing {", ".join(missing) or "none"}'
                  + (f'; already Completed {len(done & set(RULING_SITES))}.' if done else '.'))

        if not apply:
            out.write('Dry run: nothing written. Add --apply --actor <username> to write.')
            return

        applied, skipped, failed = [], [], []
        for planned in sites:
            try:
                # One transaction per site: a failure undoes that site alone.
                with transaction.atomic():
                    # The rule asked again under the site's row lock, so a site a PM moved
                    # since the list was read is skipped rather than overwritten. The
                    # writer re-locks the same row inside this transaction (no wait).
                    Project.objects.select_for_update().filter(pk=planned.pk).first()
                    site = qualifying_sites().filter(pk=planned.pk).first()
                    if site is None:
                        skipped.append(planned.project_id)
                        continue
                    day, note = plan_date(site)
                    mark_completed_day_one(site, actor, day, note)
                applied.append(planned.project_id)
            except ProjectStatusRefused as exc:
                failed.append(f'{planned.project_id}: {exc}')
            except Exception as exc:   # one site's failure must not stop the others (P6)
                failed.append(f'{planned.project_id}: {type(exc).__name__}: {exc}')

        out.write(f'Applied: {len(applied)}' + (f' ({", ".join(applied)})' if applied else ''))
        if skipped:
            out.write('Skipped, no longer qualifying: ' + ', '.join(skipped))
        if failed:
            for line in failed:
                out.write(f'NOT APPLIED {line}')
            raise CommandError(f'{len(failed)} site(s) not applied; the others were.')
