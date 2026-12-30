"""
Management command: yesterday's new leads from Zoho CRM, as one WhatsApp image (LEAD-1).

    python manage.py send_new_leads                          # the 9 AM run, for yesterday
    python manage.py send_new_leads --date 2026-12-29        # another day
    python manage.py send_new_leads --dry-run [--out-dir DIR]  # the PNG and counts only
    python manage.py send_new_leads --to USERNAME            # one person, not the list

DEFAULT RUN. The report day is yesterday in IST unless --date names one. Read the leads
from Zoho once (zoho_client.coql_select, read only), apply the rules and draw the image
(leads_daily), then send the event new_leads_daily through notify_now(). Recipients are the
event's Admin-named list; the code names nobody. A day with no new leads is still sent.

--date shows the leads created on that day with the status they have NOW: Zoho is asked for
the current records, and PMS keeps no copy of the earlier ones. The output says so.

NOTHING ABOUT A LEAD IS KEPT OR PRINTED (L6). The leads live in memory for the run. The
console gets counts only; the notification rows get the date and two counts.

WHATSAPP. The template daily_new_leads: the header is the PNG, uploaded to the PRIVATE
design bucket at leads-daily/<report date>/new-leads-<report date>-<run YYYYMMDD-HHMMSS>.png
(a new object every run, never overwritten) and signed for 7 days, by the same
upload_snapshot_image() as the PMS Daily. Nothing is uploaded while the event's WhatsApp is
paused or the master switch is off; the in-app line still goes to the list.

--dry-run   read Zoho and draw only: the PNG is written (to --out-dir, else the system's
            temp folder) and its path printed with the counts and, per named recipient, the
            WhatsApp that would go. Nothing uploaded, nothing sent, no row written.
--to USER   send only to that active user, skipping the named list. The switches and the
            event's pause still apply.

EXIT CODE (as send_pms_daily). 0 when sent, and 0 with a "skipped" line when nothing could
go out by design (event paused, master switch off, nobody on the list). Non-zero, with one
plain line saying why, for a real error or any failed send. When Zoho cannot be read,
nothing is sent: never an old or a partial image (L11).
"""
import sys
import tempfile
import traceback
from datetime import date
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from projects.leads_daily import (IST, START, build, check_field, coql, render_png,
                                  report_values)
from projects.management.commands.send_dashboard_snapshot import (upload_snapshot_image,
                                                                  whatsapp_will_send)
from projects.models import NotificationLog, SystemSettings, UserProfile
from projects.notifications import NO_VALID_WHATSAPP_NUMBER, valid_whatsapp_number
from projects.notify import channel_is_active, merge_named_recipients, notify_now
from projects.notify_registry import WHATSAPP, get_event
from projects.pms_daily import default_report_day
from projects.whatsapp_params import sanitise_params
from projects.zoho_client import ZohoError, coql_select

EVENT = 'new_leads_daily'


def leads_object_path(report_date, moment):
    """The bucket path of one run's image: the report day in the folder and the name, the
    run's IST time in the name, so a re-run never collides with an image already sent."""
    return (f'leads-daily/{report_date}/new-leads-{report_date}-'
            f'{timezone.localtime(moment):%Y%m%d-%H%M%S}.png')


def _where(exc):
    """'file.py line n' of the last step of `exc`: enough to find a fault, with no text
    from the exception itself."""
    frame = traceback.extract_tb(exc.__traceback__)[-1]
    return f'{Path(frame.filename).name} line {frame.lineno}'


class Command(BaseCommand):
    help = "Send yesterday's new leads from Zoho CRM as a WhatsApp image (LEAD-1)."

    def add_arguments(self, parser):
        parser.add_argument('--date', dest='report_date',
                            help='Report on this IST day (YYYY-MM-DD) instead of yesterday. '
                                 'The leads are shown with their current status.')
        parser.add_argument('--dry-run', action='store_true',
                            help='Read Zoho and draw only; write the PNG. No upload, no send.')
        parser.add_argument('--out-dir', help='Folder for the dry run\'s PNG (default: temp).')
        parser.add_argument('--to', dest='to_username',
                            help='Send only to this user, not the named list.')

    def handle(self, *args, report_date, dry_run, out_dir, to_username, **options):
        # The Windows console cannot print every character in its default code page; an
        # output line must never crash the run. Railway's Linux stdout is UTF-8 already.
        if hasattr(sys.stdout, 'reconfigure'):
            sys.stdout.reconfigure(errors='replace')
        if dry_run and to_username:
            raise CommandError('--dry-run sends nothing; leave out --to.')
        if out_dir and not dry_run:
            raise CommandError('--out-dir is for --dry-run only.')
        day = self._day(report_date)
        try:
            self._run(day, bool(report_date), dry_run, out_dir, to_username)
        except CommandError:
            raise
        except ZohoError as exc:
            # A fixed reason, written by zoho_client: safe for the cron log.
            raise CommandError(f'New Leads failed, nothing sent: {exc}.') from None
        except Exception as exc:
            # Unlike send_pms_daily, the exception's own text is left out: raised while
            # reading a lead, it could quote that lead (L6). Type and place find the fault.
            raise CommandError(f'New Leads failed: {type(exc).__name__} at '
                               f'{_where(exc)}.') from None

    def _day(self, text):
        if not text:
            return default_report_day()
        try:
            day = date.fromisoformat(text)
        except ValueError:
            raise CommandError(f'--date: {text!r} is not a YYYY-MM-DD date.') from None
        if day >= timezone.localdate():
            # Today is not over, so its counts would be partial; a future day has none.
            raise CommandError(f'--date: {day} is not a finished day (today is '
                               f'{timezone.localdate()}).')
        if day < START:
            raise CommandError(f'--date: the report starts at {START}.')
        return day

    # ------------------------------------------------------------------

    def _run(self, day, chosen_day, dry_run, out_dir, to_username):
        # Everything that can refuse the run comes before Zoho is asked.
        recipient = self._recipient(to_username) if to_username else None
        try:
            field = check_field(settings.ZOHO_LEAD_NEXT_ACTION_FIELD)
        except ValueError as exc:
            raise CommandError(f'{exc}.') from None
        rows = coql_select(coql(day, field))
        # Taken after the read: "overdue" is judged at the moment the status is from.
        now = timezone.now()
        report = build(rows, day, now.astimezone(IST), field)
        image = render_png(report)
        self.stdout.write(f'New Leads for {day} (read from Zoho '
                          f'{timezone.localtime(now):%d %b %Y %H:%M} IST): '
                          f'{len(rows)} lead(s) read, image {len(image):,} bytes.')
        if chosen_day:
            self.stdout.write('Status and next action are as they are now, not as they were '
                              'on that day.')
        self._print_counts(report)
        if dry_run:
            folder = Path(out_dir or tempfile.gettempdir())
            folder.mkdir(parents=True, exist_ok=True)
            path = (folder / f'new-leads-{day}.png').resolve()
            path.write_bytes(image)
            self.stdout.write(f'Wrote {path}')
            self._print_whatsapp(report, now)
            self.stdout.write('Dry run: nothing uploaded, nothing sent.')
            return
        self._send(report, image, recipient, now)

    def _recipient(self, username):
        profile = (UserProfile.objects.select_related('user')
                   .filter(user__username=username).first())
        if profile is None:
            raise CommandError(f'--to: there is no user {username!r}.')
        # notify_now() drops a deactivated person silently; say so instead of "sent 0".
        if not (profile.is_active and profile.user.is_active):
            raise CommandError(f'--to: {username!r} is deactivated.')
        return profile

    def _send(self, report, image, recipient, now):
        # The rows this send writes are the ones after this pk; read back below for the
        # outcome, because notify_now() never raises once the event code is known.
        before = NotificationLog.objects.order_by('-pk').values_list('pk', flat=True).first() or 0
        extra = {'named_recipients': False} if recipient else {}
        # Upload only when the WhatsApp can go out; otherwise pass no image and the leg
        # writes its 'skipped' rows (paused, or master switch off), as send_pms_daily.
        if whatsapp_will_send(get_event(EVENT)):
            uploaded = upload_snapshot_image(leads_object_path(report['day'], now), image)
            extra['whatsapp_images'] = [uploaded]
            self.stdout.write(f'Upload failed for {uploaded["path"]}: {uploaded["error"]}'
                              if uploaded['error'] else
                              f'Uploaded {uploaded["path"]} (link valid 7 days).')
        # notify_now(), not notify(): the event is command_only (notify() refuses it) and
        # sends on this thread, so the rows read below are the outcome. No link: PMS has no
        # page for leads.
        notify_now(EVENT, recipients=[recipient] if recipient else [],
                   values=report_values(report), log_label=EVENT, **extra)
        self._report(before)

    def _report(self, before):
        # The WhatsApp rows this run wrote, in the order written.
        rows = list(NotificationLog.objects.filter(pk__gt=before, event_code=EVENT,
                                                   channel=WHATSAPP)
                    .order_by('pk')
                    .values_list('status', 'error_detail', 'recipient__user__username'))
        for status, detail, username in rows:
            self.stdout.write(f'  {status:8} {username}{": " + detail if detail else ""}')
        failed = [r for r in rows if r[0] == 'failed']
        if failed:
            # One line per failure, so the cron log says which send failed and why.
            raise CommandError(f'{len(failed)} of {len(rows)} send(s) failed.\n' + '\n'.join(
                f'whatsapp to {username} failed: {detail or "no detail"}'
                for _, detail, username in failed))
        sent = sum(1 for r in rows if r[0] == 'sent')
        if not rows:
            self.stdout.write('skipped: nobody to send to (the named list is empty).')
        elif sent:
            self.stdout.write(f'Sent {sent} WhatsApp message(s).')
        else:
            reasons = sorted({detail or status for status, detail, _ in rows})
            self.stdout.write(f'WhatsApp skipped: {"; ".join(reasons)}.')

    # ------------------------------------------------------------------

    def _print_counts(self, report):
        """The image's counts, to compare with Zoho. No name, number or remark (L6)."""
        for label, counts in (('That day', report['y']), (report['label'], report['p'])):
            self.stdout.write(f'  {label}: ' + ', '.join(
                f'{word} {n}' for word, n in zip(('new', 'follow-up', 'deals', 'lost', 'junk'),
                                                 counts)))
        self.stdout.write(f'  Sources, {report["label"]}: '
                          + (', '.join(f'{k} {n}' for k, n in report['src']) or 'none'))
        self.stdout.write(f'  Needing attention: {report["attention"]}; not counted: '
                          f'{report["tests"]} test, {report["reps"]} repeat')

    def _print_whatsapp(self, report, now):
        """Per named recipient, the WhatsApp a real run would send. Reads the list and the
        switches only; uploads nothing, signs nothing."""
        event = get_event(EVENT)
        spec = event.whatsapp
        # The body exactly as a real send would clean it; the header slot is left empty
        # because no link is signed in a dry run.
        body = sanitise_params(['', *spec.params(report_values(report))],
                               body_fixed_chars=spec.body_fixed_chars, media_header=True)[1:]
        text = spec.body_text
        for n, value in enumerate(body, start=1):
            text = text.replace(f'{{{{{n}}}}}', value)
        self.stdout.write(f'WhatsApp: channel {"active" if channel_is_active(event, WHATSAPP) else "paused"}, '
                          f'master switch {"ON" if SystemSettings.get().whatsapp_enabled else "OFF"}; '
                          f'template {spec.template} ({spec.language})')
        self.stdout.write(f'  text: {text!r}')
        people, inactive = merge_named_recipients(event, [])
        if not people and not inactive:
            self.stdout.write('  nobody on the named list')
        for profile in inactive:
            self.stdout.write(f'  {profile.user.username}: inactive, nothing sent')
        for profile in people:
            ok = valid_whatsapp_number(profile.phone_number) is not None
            self.stdout.write(f'  {profile.user.username}: ' + (
                f'header: signed URL for {leads_object_path(report["day"], now)}' if ok
                else f'{NO_VALID_WHATSAPP_NUMBER} (would fail)'))
