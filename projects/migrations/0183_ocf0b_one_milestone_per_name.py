# OCF-0b: a site holds at most one milestone of each name (M1, M2, M3).
#
# Two steps, one transaction: remove the spare rows that carry nothing (ruling Y2, Zuber,
# 30 Dec 2026), then add the rule. If any other duplicate exists the migration stops and
# nothing is changed (Y3). No row id is written here: the conditions decide.
#
# The Procfile runs migrations before the web server starts, so a stop here keeps the new
# version from starting. Run the release check on production before pushing.

from django.db import migrations, models
from django.db.models import Count

RULE = 'one_milestone_per_name_per_site'


def _why_kept(apps, row, project):
    """Why `row`, a later row of its name, may NOT be removed; '' when Y2 allows it."""
    if not project.is_deleted:
        return 'the site is not deleted'
    if row.amount is not None:
        return 'an amount is set'
    if row.status != 'Pending':
        return f'its status is {row.status}'
    if (row.amount_received is not None or row.received_date is not None
            or row.variance_reason):
        return 'it has received data'
    if (row.invoice_number or row.invoice_date is not None
            or row.invoice_amount is not None):
        return 'it has invoice data'
    if (row.received_before_receipts or row.legacy_amount_received is not None
            or row.legacy_received_date is not None or row.legacy_marked_at is not None):
        return 'it has a legacy mark'
    if row.due_date is not None:
        # Not in Y2's list; ruled 30 Dec: somebody typed that date, so the row is not empty.
        return 'a due date is set'
    # Every foreign key to a milestone, found from the models rather than listed, so a
    # table added by an earlier migration cannot be forgotten.
    Milestone = apps.get_model('projects', 'PaymentMilestone')
    for relation in Milestone._meta.related_objects:
        model = relation.related_model
        if model._default_manager.filter(**{relation.field.name: row.pk}).exists():
            return f'a {model._meta.object_name} points at it'
    # The status ledger and the activity log name a milestone by type and number, with no
    # foreign key, so the database cannot report these two.
    if apps.get_model('projects', 'StatusTransition').objects.filter(
            subject_type='payment_milestone', subject_id=row.pk).exists():
        return 'the status history points at it'
    if apps.get_model('projects', 'ActivityLog').objects.filter(
            entity_type='Milestone', entity_id=row.pk).exists():
        return 'the activity log points at it'
    return ''


def remove_empty_spare_rows(apps, schema_editor):
    """Remove later rows of a repeated name that meet every Y2 condition; the earliest row
    stays. One row that does not qualify stops the whole migration before any removal."""
    Milestone = apps.get_model('projects', 'PaymentMilestone')
    Project = apps.get_model('projects', 'Project')
    repeated = list(Milestone.objects.order_by().values('project_id', 'milestone_name')
                    .annotate(rows=Count('pk')).filter(rows__gt=1)
                    .order_by('project_id', 'milestone_name'))
    spare, refused = [], []
    for name in repeated:
        project = Project.objects.get(pk=name['project_id'])
        rows = list(Milestone.objects.select_for_update().filter(
            project_id=project.pk, milestone_name=name['milestone_name']).order_by('pk'))
        for row in rows[1:]:
            reason = _why_kept(apps, row, project)
            if reason:
                refused.append(f'{project.project_id} {row.milestone_name}: {reason}')
            else:
                spare.append(row.pk)
    if refused:
        raise RuntimeError(
            'OCF-0b: this site has more than one milestone of the same name, and the extra '
            'row is not empty. Nothing was changed. Decide which row to keep, then run the '
            'migration again. ' + '; '.join(refused))
    # Race: the rows to go are locked above, and the rows, the delete and the new rule are one
    # transaction. If a writer adds a duplicate meanwhile, adding the rule fails and the
    # delete is undone with it.
    Milestone.objects.filter(pk__in=spare).delete()
    if schema_editor.connection.vendor == 'postgresql':
        # Run the foreign key checks of the delete now. They normally wait for the commit,
        # and Postgres refuses to alter a table that still has checks waiting. It is also
        # the database's own proof that no foreign key points at a removed row.
        schema_editor.execute('SET CONSTRAINTS ALL IMMEDIATE')
        schema_editor.execute('SET CONSTRAINTS ALL DEFERRED')


class Migration(migrations.Migration):

    dependencies = [('projects', '0182_vnd2_bos_sub_categories')]

    operations = [
        # Reversing drops the rule only; removed rows are not recreated (Y6).
        migrations.RunPython(remove_empty_spare_rows, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name='paymentmilestone',
            constraint=models.UniqueConstraint(
                fields=('project', 'milestone_name'), name=RULE),
        ),
    ]
