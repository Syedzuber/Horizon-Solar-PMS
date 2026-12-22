"""
bos_done_check — the BOS delivery tasks SCM should look at (BOS-B1, C9). READ-ONLY.

Two lists, for RESCO (stored OPEX) and CAPEX sites that are not deleted or cancelled (a
cancelled site cannot be confirmed):

  1. DONE, NOT CONFIRMED   the BOS task is Done and no SCM confirmation stands: a task Done
                           from before BOS-B1. It stays Done until the site's next challan,
                           receipt or edit; confirming first keeps it Done.
  2. READY TO CONFIRM      every BOS line has a receipt recorded, no confirmation stands and
                           the task is not Done. A site in list 1 is not repeated here.

    python manage.py bos_done_check

On Postgres the transaction is declared READ ONLY, so a write would fail rather than land;
it is rolled back either way. It prints the database host and name first, never the password.
"""
from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.utils import timezone

from projects.bos_delivery import (
    BOS_CATEGORIES, BOS_MIRROR_CODE, BOS_PROJECT_TYPES, last_received_dates,
)
from projects.models import (
    BOS_KIND_ALL, BOSDeliveryConfirmation, DCLineItem, Task,
)
from projects.permissions import PROJECT_STATUS_CANCELLED


class Command(BaseCommand):
    help = ('Report-only: sites whose BOS delivery task is Done with no SCM confirmation, and '
            'sites ready for SCM to confirm. Writes nothing.')

    def handle(self, *args, **options):
        db = connection.settings_dict
        self.stdout.write(f"DB host: {db.get('HOST') or '(local socket)'}  name: {db.get('NAME')}")
        with transaction.atomic():
            if connection.vendor == 'postgresql':
                with connection.cursor() as cursor:
                    cursor.execute('SET TRANSACTION READ ONLY')
            self._report()
            # Nothing was written; rolled back anyway so the command can never commit.
            transaction.set_rollback(True)

    def _report(self):
        confirmed = set(BOSDeliveryConfirmation.objects
                        .filter(kind=BOS_KIND_ALL, undone_at__isnull=True)
                        .values_list('project_id', flat=True))
        # The BOS task of every site that could be confirmed and is not, with its site and
        # tender joined, in site order.
        tasks = [task for task in
                 Task.objects.filter(is_mirror=True, template_task__code=BOS_MIRROR_CODE,
                                     phase__project__is_deleted=False,
                                     phase__project__project_type__in=BOS_PROJECT_TYPES)
                 .exclude(phase__project__status=PROJECT_STATUS_CANCELLED)
                 .select_related('phase__project__program')
                 .order_by('phase__project__project_id')
                 if task.phase.project_id not in confirmed]
        site_ids = [task.phase.project_id for task in tasks]
        challans, unrecorded = {}, set()
        for site_id, number, received in (
                DCLineItem.objects
                .filter(challan__project_id__in=site_ids, boq_category__in=BOS_CATEGORIES)
                .order_by('challan__dc_date', 'challan_id', 'pk')
                .values_list('challan__project_id', 'challan__dc_number', 'received_quantity')):
            challans.setdefault(site_id, {})[number] = True   # each number once, in order
            if received is None:
                unrecorded.add(site_id)
        last = last_received_dates(site_ids)

        done = [task for task in tasks if task.status == Task.DONE]
        self.stdout.write(f'\n1. DONE, NOT CONFIRMED BY SCM: {len(done)}')
        self.stdout.write('site | tender | completed | BOS challans')
        for task in done:
            when = (f'{timezone.localdate(task.completed_at):%d %b %Y}'
                    if task.completed_at else '-')
            self._row(task, when, challans)

        ready = [task for task in tasks if task.status != Task.DONE
                 and task.phase.project_id in challans
                 and task.phase.project_id not in unrecorded]
        self.stdout.write(f'\n2. ALL BOS LINES RECORDED, WAITING FOR SCM TO CONFIRM: {len(ready)}')
        self.stdout.write('site | tender | last receipt | BOS challans')
        for task in ready:
            day = last.get(task.phase.project_id)
            self._row(task, f'{day:%d %b %Y}' if day else '-', challans)

    def _row(self, task, when, challans):
        site = task.phase.project
        self.stdout.write(' | '.join([
            site.project_id, site.program.name if site.program else '-', when,
            ', '.join(challans.get(site.pk, {})) or '-']))
