"""ZD-1 (Zuber, 12 Dec 2026). Clear the target commissioning dates the Zoho webhook
copied from the deal's Closing_Date.

    python manage.py clear_zoho_target_dates --archive <new file>          # dry run
    python manage.py clear_zoho_target_dates --apply --actor <username> --archive <new file>

WHY
---
Until ZD-1 the Closed Won webhook wrote Zoho's Closing_Date into
Project.target_commissioning_date. That is the day the deal closed, not a completion
deadline, but every reader treats the field as a deadline (the "Delayed" badges and the
CEO's delayed count). The webhook no longer writes it (ruling Z1); this command clears
what it wrote before (Z2). The real deadline will be entered by the site's BD (Z3).

WHAT IS CLEARED (P1, P5)
------------------------
A project created by the webhook (zoho_deal_id not blank: the webhook is the only
writer of that field, and no form or admin fieldset offers it), deleted projects
included, whose date has no trace of a person:
  - no ProjectFieldEditLog row for the field, whoever wrote it, this command included;
  - no Django admin change that names the field.
Everything else is KEPT and listed with the reason. A value a PM or Coordinator revised
through the post-activation edit is a real revised date and stays until the BD replaces
it (ZD-1 go-ahead).

THE KNOWN GAP (ZD-1 go-ahead, option b). The Draft edit form (project_edit) changes the
date and leaves no trace, so a date a PM typed while the site was Draft looks the same as
Zoho's. Zuber accepted the gap. Every cleared value dated 0-30 days after the project
was created is printed in its own section, "could have been typed in Draft", so it can
be checked before --apply. The archive file can restore any of them.

SAFE TO RE-RUN. Each clear writes a ProjectFieldEditLog row, and any such row means
"keep". A project this command has handled is never touched again, even after the BD
later enters a date through a path that writes no log row. A second --apply clears
nothing.

LOGGING (P3, go-ahead). Each clear writes two rows: a ProjectFieldEditLog row
(old value -> blank, edited_by the actor, reason NOTE) and an ActivityLog line with
the existing code `project_fields_edited`, the same pair project_field_edit writes.

ARCHIVE (P4). --archive names a NEW file. The command will not overwrite an existing
one, so a later run can never replace an archive that holds the old values with an
empty one. A dry run writes the rows it would clear. --apply refuses to start without
--archive, and writes the file before it changes anything.
"""
import csv
import json
from collections import namedtuple

from django.conf import settings
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from projects.models import Project, ProjectFieldEditLog, UserProfile, log_activity
from projects.permissions import user_is_active_admin_or_system_admin

FIELD = ProjectFieldEditLog.TARGET_COMMISSIONING_DATE
NOTE = 'Zoho close date, not a deadline (ZD-1)'
# The existing code project_field_edit writes, by ruling (ZD-1 go-ahead, "Logging").
ACTION_CODE = 'project_fields_edited'
# A cleared value dated this many days or fewer after the project was created (and not
# before it) is one a PM could plausibly have typed as a deadline while the site was
# Draft. It is listed separately for checking (ZD-1 go-ahead, "The STOP").
DRAFT_WINDOW_DAYS = 30
# The admin's change message names a changed field by its form label (Django's
# construct_change_message), which for this field is "Target commissioning date".
ADMIN_FIELD_LABEL = 'target commissioning date'

CLEAR = 'clear'
CLEAR_DRAFT = 'clear_draft_window'
KEEP = 'keep'
BLANK = 'blank'

Row = namedtuple('Row', 'project outcome days reason')


def created_on(project):
    """The project's creation day in local time (IST), the day a person would count from."""
    return timezone.localdate(project.created_at)


def _admin_edits():
    """{project pk: [LogEntry, ...]} for Django admin changes that name the field.

    One query over Project's admin log. The change message is JSON (a list of
    {"changed": {"fields": [...]}}); an older plain-text message is matched as text, so
    no admin trace is missed because of its format.
    """
    found = {}
    ct = ContentType.objects.get_for_model(Project)
    for entry in LogEntry.objects.filter(content_type=ct, action_flag=CHANGE):
        if ADMIN_FIELD_LABEL in _admin_changed_fields(entry.change_message):
            try:
                found.setdefault(int(entry.object_id), []).append(entry)
            except (TypeError, ValueError):
                continue
    return found


def _admin_changed_fields(message):
    """The lower-cased text naming what an admin change touched."""
    try:
        parts = json.loads(message or '[]')
    except ValueError:
        return (message or '').lower()
    names = []
    for part in parts if isinstance(parts, list) else []:
        changed = part.get('changed', {}) if isinstance(part, dict) else {}
        names.extend(changed.get('fields', []))
    return ' '.join(str(n) for n in names).lower()


def plan():
    """One Row per webhook-created project, in project_id order.

    Reads every project with a Zoho deal id, deleted ones included (P5, go-ahead: a
    restored project must not bring a close date back as a deadline), then the field's
    ProjectFieldEditLog rows and the admin log in one query each, so the cost does not
    grow with the number of projects.
    """
    projects = list(Project.objects.exclude(zoho_deal_id='').order_by('project_id'))
    logs = {}
    for log in (ProjectFieldEditLog.objects
                .filter(field_name=FIELD, project__in=projects)
                .select_related('edited_by__user').order_by('edited_at', 'pk')):
        logs.setdefault(log.project_id, []).append(log)
    admin = _admin_edits()

    rows = []
    for p in projects:
        value = p.target_commissioning_date
        days = (value - created_on(p)).days if value else None
        if value is None:
            rows.append(Row(p, BLANK, None, _blank_reason(logs.get(p.pk))))
        elif logs.get(p.pk):
            rows.append(Row(p, KEEP, days, _log_reason(logs[p.pk])))
        elif admin.get(p.pk):
            rows.append(Row(p, KEEP, days, _admin_reason(admin[p.pk])))
        elif 0 <= days <= DRAFT_WINDOW_DAYS:
            rows.append(Row(p, CLEAR_DRAFT, days, ''))
        else:
            rows.append(Row(p, CLEAR, days, ''))
    return rows


def _who(profile):
    return profile.user.username if profile is not None else 'unknown'


def _log_reason(logs):
    """Every logged change of the field, oldest first: who, when, old -> new."""
    parts = []
    for log in logs:
        what = 'cleared by ZD-1' if log.reason == NOTE else 'changed'
        parts.append(f"{what} {log.old_value or 'blank'} -> {log.new_value or 'blank'} "
                     f'by {_who(log.edited_by)} on {timezone.localdate(log.edited_at)}')
    return 'field-edit log: ' + '; '.join(parts)


def _admin_reason(entries):
    return 'Django admin: ' + '; '.join(
        f'changed by {e.user.username} on {timezone.localdate(e.action_time)}'
        for e in entries)


def _blank_reason(logs):
    return _log_reason(logs) if logs else 'no date'


class Command(BaseCommand):
    help = ("ZD-1: clear the target commissioning dates the Zoho webhook copied from the "
            "deal's close date. Dry run unless --apply.")

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Write the changes. Without it nothing is changed.')
        parser.add_argument('--actor', metavar='USERNAME',
                            help='The active Admin or System Admin the log rows name. '
                                 'Required with --apply.')
        parser.add_argument('--archive', metavar='FILE',
                            help='A NEW CSV file for the old values (site code, project id, '
                                 'pk, old value). Required with --apply.')

    def handle(self, *args, **options):
        apply, archive = options['apply'], options['archive']
        db = settings.DATABASES['default']
        self.stdout.write(f"Database: {db.get('HOST') or '(local)'} / {db.get('NAME')}")
        self.stdout.write('MODE: APPLY' if apply else 'MODE: DRY RUN (nothing will be changed)')

        # Every refusal comes before the plan is read and before any file or row is
        # written, so a refused run leaves nothing behind.
        if apply and not archive:
            raise CommandError('--apply requires --archive <new file>. Nothing was written.')
        if apply and not options['actor']:
            raise CommandError('--apply requires --actor <username>. Nothing was written.')
        actor = self._actor(options['actor']) if options['actor'] else None

        rows = plan()
        to_clear = [r for r in rows if r.outcome in (CLEAR, CLEAR_DRAFT)]
        if archive:
            self._write_archive(archive, to_clear)

        cleared = self._apply(to_clear, actor) if apply else []
        self._print(rows, apply, cleared)

    # -- the write ------------------------------------------------------------

    def _apply(self, to_clear, actor):
        """Clear each planned value and write its two log rows; returns the rows cleared.

        One transaction for the whole run: every planned clear lands with its log rows,
        or none does. log_activity() runs in its own savepoint, so a failed ActivityLog
        insert loses only that line, never the clear or its ProjectFieldEditLog row.
        """
        done = []
        with transaction.atomic():
            for row in to_clear:
                p, old = row.project, row.project.target_commissioning_date
                # Race: a person may change the date between the plan and this write.
                # The UPDATE matches only while the date is still the planned value and
                # the field still has no ProjectFieldEditLog row, so a value someone just
                # typed or revised is left alone (0 rows) instead of being cleared.
                n = (Project.objects
                     .filter(pk=p.pk, target_commissioning_date=old)
                     .exclude(field_edit_logs__field_name=FIELD)
                     .update(target_commissioning_date=None))
                if n == 0:
                    self.stdout.write(self.style.WARNING(
                        f'{p.project_id}: changed since the plan was read; left alone.'))
                    continue
                ProjectFieldEditLog.objects.create(
                    project=p, field_name=FIELD, old_value=old.isoformat(), new_value='',
                    edited_by=actor, reason=NOTE)
                log_activity(p, actor, f'Edited project fields: {FIELD}. {NOTE}',
                             entity_type='Project', entity_id=p.pk, action_code=ACTION_CODE)
                done.append(row)
        return done

    # -- the archive ----------------------------------------------------------

    def _write_archive(self, path, to_clear):
        """Write the values about to be cleared to a NEW file (mode 'x').

        Exclusive create, not overwrite: a second run, which clears nothing, must never
        replace the archive that holds the old values with an empty one.
        """
        try:
            with open(path, 'x', newline='', encoding='utf-8') as fh:
                out = csv.writer(fh)
                out.writerow(['site_code', 'project_id', 'pk', 'old_value'])
                for row in to_clear:
                    p = row.project
                    out.writerow([p.site_code or p.project_id, p.project_id, p.pk,
                                  p.target_commissioning_date.isoformat()])
        except FileExistsError:
            raise CommandError(f'--archive {path!r} already exists; give a new file. '
                               f'Nothing was written.')
        except OSError as exc:
            raise CommandError(f'--archive {path!r} could not be written ({exc}). '
                               f'Nothing was written.')
        self.stdout.write(f'Archive: {path} ({len(to_clear)} rows)')

    # -- output ---------------------------------------------------------------

    def _print(self, rows, apply, cleared):
        verb = 'CLEARED' if apply else 'WOULD CLEAR'
        by = {}
        for row in rows:
            by.setdefault(row.outcome, []).append(row)

        self._section(f'{verb}: dated before the project was created, or more than '
                      f'{DRAFT_WINDOW_DAYS} days after', by.get(CLEAR, []))
        self._section(f'{verb}: could have been typed in Draft (dated 0-{DRAFT_WINDOW_DAYS} '
                      f'days after the project was created). Check these before --apply',
                      by.get(CLEAR_DRAFT, []))
        self._section('KEEP: a person changed the date', by.get(KEEP, []), reasons=True)
        self._section('BLANK: nothing to clear', by.get(BLANK, []), reasons=True)

        planned = len(by.get(CLEAR, [])) + len(by.get(CLEAR_DRAFT, []))
        self.stdout.write('')
        self.stdout.write(
            f'{verb} {len(cleared) if apply else planned} '
            f'({len(by.get(CLEAR_DRAFT, []))} in the Draft window), '
            f'KEEP {len(by.get(KEEP, []))}, BLANK {len(by.get(BLANK, []))}, '
            f'CHECKED {len(rows)} webhook-created projects')
        if apply and len(cleared) != planned:
            self.stdout.write(self.style.WARNING(
                f'WARNING: {planned} planned, {len(cleared)} cleared; the rest changed '
                f'during the run and were left alone (see above).'))

    def _section(self, title, rows, reasons=False):
        self.stdout.write('')
        self.stdout.write(f'== {title} ({len(rows)})')
        for row in rows:
            p = row.project
            value = p.target_commissioning_date
            line = (f'  {p.site_code or p.project_id} | {p.project_type} | {p.status}'
                    f"{' | DELETED' if p.is_deleted else ''} | created {created_on(p)} | "
                    f"target {value.isoformat() if value else 'blank'}")
            if row.days is not None:
                line += f' | {row.days:+d} days'
            if reasons:
                line += f' | {row.reason}'
            self.stdout.write(line)

    # -- actor ----------------------------------------------------------------

    def _actor(self, username):
        """The UserProfile the log rows name, checked before anything is read or written.

        Only an active Admin or System Admin (ZD-1 go-ahead): a data correction across
        the portfolio is an administrator's act. The CEO and every other role are
        refused, and so is anyone deactivated, because an audit row must never name
        someone who has left.
        """
        user = User.objects.filter(username=username).first()
        if user is None:
            raise CommandError(f'--actor {username!r}: no such user. Nothing was written.')
        try:
            profile = user.profile
        except UserProfile.DoesNotExist:
            raise CommandError(f'--actor {username!r} has no UserProfile. Nothing was written.')
        if not (user.is_active and profile.is_active):
            raise CommandError(f'--actor {username!r} is inactive. Nothing was written.')
        # Admin and System Admin only; see user_is_active_admin_or_system_admin().
        if not user_is_active_admin_or_system_admin(user):
            raise CommandError(f'--actor {username!r} ({profile.role or "no role"}) may not '
                               f'run this: an active Admin or System Admin only. '
                               f'Nothing was written.')
        return profile
