"""
Management command: the PMS Daily for yesterday, one PNG per page (PD-4: Delhi, then
Bhopal), emailed together and sent as one WhatsApp image each (PD-1).

    python manage.py send_pms_daily                          # the 9 AM run, for yesterday
    python manage.py send_pms_daily --date 2026-11-29        # a re-run for one day
    python manage.py send_pms_daily --dry-run [--out-dir DIR]  # the PNGs and figures only
    python manage.py send_pms_daily --to USERNAME            # one person, not the list

DEFAULT RUN. The report day is yesterday in IST (R4) unless --date names one. Collect the
figures (pms_daily.collect_pms_daily, the people on SystemSettings.report_excluded_people
left out), save them as that day's PmsDailyReport row (R8: a re-run for the same day
OVERWRITES the row, and the output says so), draw the PNGs, and send the event
pms_daily_report through notify_now() with every page attached, in page order (PD-4 P5).
Recipients are the event's Admin-named list; the code names nobody.

WHATSAPP. The approved template daily_snapshot_pm (answer 6), one message per page in page
order with the same body (PD-4 P5, SNAP-2's multi-image path): the header is the page's
PNG, uploaded to the PRIVATE design bucket at
pms-daily/<report date>/pms-daily-<report date>-<run YYYYMMDD-HHMMSS>-<page>.png (a new
object every run, never overwritten) and signed for 7 days, exactly as SNAP-2 does it (the
same upload_snapshot_image()); the body's one variable is "Sun 29 Nov 2026 (full day)". A
page that fails to upload is a 'failed' row and a non-zero exit; the others still go.
Nothing is uploaded while the event's WhatsApp is paused or the master switch is off.

--dry-run   collect and draw only: the PNGs are written (to --out-dir, else the system's
            temp folder) and their paths printed with the figures and, per named recipient,
            the WhatsApp that would go. No row written, nothing uploaded, nothing sent.
--to USER   send only to that active user, skipping the named list. The switches and the
            event's pause still apply inside the chokepoint; the row is still saved.

EXIT CODE (as send_dashboard_snapshot, R9). 0 when sent, and 0 with a "skipped" line when
nothing could go out by design (event paused, master switch off, nobody on the list).
Non-zero, with one line per failure saying why, for a real error or any failed send.
"""
import sys
import tempfile
from datetime import date
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from projects.management.commands.send_dashboard_snapshot import (upload_snapshot_image,
                                                                  whatsapp_will_send)
from projects.models import NotificationLog, PmsDailyReport, SystemSettings, UserProfile
from projects.notifications import NO_VALID_WHATSAPP_NUMBER, valid_whatsapp_number
from projects.notify import channel_is_active, merge_named_recipients, notify_now
from projects.notify_registry import WHATSAPP, get_event
from projects.pms_daily import (NO_SITES, collect_pms_daily, day_label, default_report_day,
                                headline, list_lines, render_pms_daily, sheet)
from projects.whatsapp_params import sanitise_params

EVENT = 'pms_daily_report'
COMMAND_NAME = 'send_pms_daily'


def report_object_path(report_date, moment, page):
    """The bucket path of one page of one run: the report day in the folder and the name,
    the run's IST time in the name, so a re-run never collides with an image already
    sent, and the page number, so the pages of one run never collide with each other."""
    return (f'pms-daily/{report_date}/pms-daily-{report_date}-'
            f'{timezone.localtime(moment):%Y%m%d-%H%M%S}-{page}.png')


def page_file_name(report_date, page):
    """A page's PNG as the email attaches it and the dry run writes it."""
    return f'pms-daily-{report_date}-{page}.png'


def report_values(figures):
    """The event's variables: the day two ways (email / WhatsApp) and the headline."""
    day = date.fromisoformat(figures['date'])
    return {'report_date': f'{day.day} {day:%b %Y}',
            'report_day': f'{day_label(day)} (full day)',
            'headline': headline(figures)}


class Command(BaseCommand):
    help = 'Send the PMS Daily image for yesterday (PD-1).'

    def add_arguments(self, parser):
        parser.add_argument('--date', dest='report_date',
                            help='Report on this IST day (YYYY-MM-DD) instead of yesterday.')
        parser.add_argument('--dry-run', action='store_true',
                            help='Collect and draw only; write the PNGs. No row, no upload, no send.')
        parser.add_argument('--out-dir', help='Folder for the dry run\'s PNGs (default: temp).')
        parser.add_argument('--to', dest='to_username',
                            help='Send only to this user, not the named list.')

    def handle(self, *args, report_date, dry_run, out_dir, to_username, **options):
        # The Windows console cannot print '·' in its default code page; a figure line
        # must never crash the run. Railway's Linux stdout is UTF-8 already.
        if hasattr(sys.stdout, 'reconfigure'):
            sys.stdout.reconfigure(errors='replace')
        if dry_run and to_username:
            raise CommandError('--dry-run sends nothing; leave out --to.')
        if out_dir and not dry_run:
            raise CommandError('--out-dir is for --dry-run only.')
        day = self._day(report_date)
        try:
            self._run(day, dry_run, out_dir, to_username)
        except CommandError:
            raise
        except Exception as exc:
            # Anything else is a real error: one line for the cron log, non-zero exit.
            raise CommandError(f'PMS Daily failed: {type(exc).__name__}: {exc}') from exc

    def _day(self, text):
        if not text:
            return default_report_day()
        try:
            day = date.fromisoformat(text)
        except ValueError:
            raise CommandError(f'--date: {text!r} is not a YYYY-MM-DD date.') from None
        if day >= timezone.localdate():
            # Today is not over, so its figures would be partial; a future day has none.
            raise CommandError(f'--date: {day} is not a finished day (today is '
                               f'{timezone.localdate()}).')
        return day

    # ------------------------------------------------------------------

    def _run(self, day, dry_run, out_dir, to_username):
        recipient = self._recipient(to_username) if to_username else None
        now = timezone.now()
        excluded = list(SystemSettings.get().report_excluded_people.values_list('pk', flat=True))
        payload = collect_pms_daily(day, excluded)
        figures = sheet(payload)
        images = render_pms_daily(payload)
        self.stdout.write(f'PMS Daily for {figures["date_label"]} (collected '
                          f'{timezone.localtime(now):%d %b %Y %H:%M} IST); '
                          f'{len(excluded)} person(s) excluded; {len(images)} image(s), '
                          f'{sum(len(content) for content in images):,} bytes.')
        if dry_run:
            folder = Path(out_dir or tempfile.gettempdir())
            folder.mkdir(parents=True, exist_ok=True)
            for page, content in enumerate(images, start=1):
                path = (folder / page_file_name(figures['date'], page)).resolve()
                path.write_bytes(content)
                self.stdout.write(f'Wrote {path}')
            self._print_figures(figures)
            self._print_whatsapp(figures, now)
            self.stdout.write('Dry run: nothing uploaded, no row written, nothing sent.')
            return
        self._save(payload, now)
        self._send(figures, images, recipient, now)

    def _recipient(self, username):
        profile = (UserProfile.objects.select_related('user')
                   .filter(user__username=username).first())
        if profile is None:
            raise CommandError(f'--to: there is no user {username!r}.')
        # notify() drops a deactivated person silently; say so instead of "sent 0".
        if not (profile.is_active and profile.user.is_active):
            raise CommandError(f'--to: {username!r} is deactivated.')
        return profile

    def _save(self, payload, now):
        """The report day's row, created or overwritten (one row per report day, R8)."""
        with transaction.atomic():
            # RACE: two runs for the same day (a manual --date re-run while the cron runs)
            # would both try to create the row; update_or_create's select_for_update plus
            # the unique report_date make the second one update instead of failing or
            # duplicating. The last writer's figures win, which is the intended result.
            row, created = PmsDailyReport.objects.update_or_create(
                report_date=payload['main']['date'],
                defaults={'taken_at': now, 'payload': payload,
                          'created_by_command': COMMAND_NAME})
        self.stdout.write(f'{"Saved" if created else "Overwrote"} the PMS Daily row for '
                          f'{row.report_date} (#{row.pk}).')

    def _send(self, figures, images, recipient, now):
        attachments = [{'name': page_file_name(figures['date'], page),
                        'mime_type': 'image/png', 'content': content}
                       for page, content in enumerate(images, start=1)]
        # The rows this send writes are the ones after this pk; read back below for the
        # outcome, because notify_now() never raises once the event code is known.
        before = NotificationLog.objects.order_by('-pk').values_list('pk', flat=True).first() or 0
        extra = {'named_recipients': False} if recipient else {}
        # Upload only when the WhatsApp can go out; otherwise pass no images and the leg
        # writes its 'skipped' rows (paused, or master switch off) — SNAP-2's rule.
        if whatsapp_will_send(get_event(EVENT)):
            extra['whatsapp_images'] = self._upload(figures, images, now)
        # notify_now(), not notify(): the event is command_only (notify() refuses it) and
        # sends on this thread, so the rows read below are the outcome.
        notify_now(EVENT, recipients=[recipient] if recipient else [],
                   values=report_values(figures), link=reverse('reports_home'),
                   log_label=EVENT, attachments=attachments, **extra)
        self._report(before)

    def _upload(self, figures, images, now):
        """Each page to the private bucket with a signed link, in page order, which is the
        order notify sends them in. A failed upload stays in the list with its reason, so
        every recipient gets a 'failed' row for that page and the run exits non-zero; the
        email and the other pages are not held back (SNAP-2's rule)."""
        uploaded = []
        for page, content in enumerate(images, start=1):
            image = upload_snapshot_image(report_object_path(figures['date'], now, page),
                                          content)
            uploaded.append(image)
            if image['error']:
                self.stdout.write(f'Upload failed for {image["path"]}: {image["error"]}')
            else:
                self.stdout.write(f'Uploaded {image["path"]} (link valid 7 days).')
        return uploaded

    def _report(self, before):
        # The rows this run wrote on the two external channels, in the order written.
        rows = list(NotificationLog.objects.filter(pk__gt=before, event_code=EVENT,
                                                   channel__in=('email', WHATSAPP))
                    .order_by('pk')
                    .values_list('channel', 'status', 'error_detail',
                                 'recipient__user__username'))
        for channel, status, detail, username in rows:
            self.stdout.write(f'  {channel:8} {status:8} {username}'
                              f'{": " + detail if detail else ""}')
        failed = [r for r in rows if r[1] == 'failed']
        if failed:
            # One line per failure, so the cron log says which send failed and why.
            lines = [f'{channel} to {username} failed: {detail or "no detail"}'
                     for channel, _, detail, username in failed]
            raise CommandError(f'{len(failed)} of {len(rows)} send(s) failed.\n'
                               + '\n'.join(lines))
        if not rows:
            self.stdout.write('skipped: nobody to send to (the named list is empty).')
            return
        for channel, noun, title in (('email', 'email(s)', 'Email'),
                                     (WHATSAPP, 'WhatsApp message(s)', 'WhatsApp')):
            mine = [r for r in rows if r[0] == channel]
            sent = sum(1 for r in mine if r[1] == 'sent')
            if sent:
                self.stdout.write(f'Sent {sent} {noun}.')
            elif mine:
                reasons = sorted({detail or status for _, status, detail, _ in mine})
                self.stdout.write(f'{title} skipped: {"; ".join(reasons)}.')

    def _print_whatsapp(self, figures, now):
        """Per named recipient, the WhatsApps a real run would send, one per page. Reads
        the list and the switches only; uploads nothing, signs nothing."""
        event = get_event(EVENT)
        spec = event.whatsapp
        # The body exactly as a real send would clean it; the header slot is left empty
        # because no link is signed in a dry run.
        body = sanitise_params(['', *spec.params(report_values(figures))],
                               body_fixed_chars=spec.body_fixed_chars, media_header=True)[1:]
        self.stdout.write('')
        self.stdout.write(f'WhatsApp: channel {"active" if channel_is_active(event, WHATSAPP) else "paused"}, '
                          f'master switch {"ON" if SystemSettings.get().whatsapp_enabled else "OFF"}; '
                          f'template {spec.template} ({spec.language}), '
                          f'{figures["pages"]} message(s) per recipient; email channel '
                          f'{"active" if channel_is_active(event, "email") else "paused"}')
        self.stdout.write(f'  text: {spec.body_text.replace("{{1}}", body[0])!r}')
        people, inactive = merge_named_recipients(event, [])
        if not people and not inactive:
            self.stdout.write('  nobody on the named list')
        for profile in inactive:
            self.stdout.write(f'  {profile.user.username}: inactive, nothing sent')
        for profile in people:
            name = profile.user.username
            if valid_whatsapp_number(profile.phone_number) is None:
                self.stdout.write(f'  {name}: {NO_VALID_WHATSAPP_NUMBER} (would fail)')
                continue
            for page in range(1, figures['pages'] + 1):
                self.stdout.write(f'  {name}: header: signed URL for '
                                  f'{report_object_path(figures["date"], now, page)}')

    def _print_figures(self, figures):
        """What the images print, as text, per page and tender, then the two boxes (on
        the last page, as drawn)."""
        page = None
        for t in figures['tenders']:
            if t['page'] != page:
                page = t['page']
                self.stdout.write('')
                self.stdout.write(f'--- Page {page} of {figures["pages"]} ---')
            self.stdout.write('')
            self.stdout.write(f'{t["place"]} · {t["program"]}: Total {t["total"]} · Mobilised '
                              f'{t["mobilised"]} · Active (civil started) {t["active"]}')
            if not t['in_execution']:
                self.stdout.write(f'  {NO_SITES}')     # PD-4 P6: nothing else is drawn
                continue
            note = (f' + crew at {", ".join(t["crew_not_active"])} (not active)'
                    if t['crew_not_active'] else '')
            self.stdout.write(
                f'  used PMS {t["used"]}/{t["team"]} | recorded work {t["worked"]}/{t["team"]}'
                f' | mobilised updated {t["mobilised_updated"]}/{t["mobilised"]}'
                f' | active with crew {t["active_with_crew"]}/{t["active"]}{note}'
                f' | crew {t["crew"]} | mobilised, no update '
                f'{len(t["mobilised_no_update"])}/{t["mobilised"]}')
            self.stdout.write(f'  Mobilised, no update: {", ".join(t["mobilised_no_update"])}')
            for p in t['people']:
                more = f' +{p["more_sites"]}' if p['more_sites'] else ''
                self.stdout.write(f'  {p["name"]:18} {p["role"]:4} {p["status"]:21} '
                                  f'{p["actions"] or "":>3}  {" · ".join(p["what"]):42} '
                                  f'{", ".join(p["sites"])}{more}')
            self.stdout.write('  No use: ' + ' · '.join(f'{p["name"]} {p["role"]}'
                                                       for p in t['no_use']))
            self.stdout.write('  No task: ' + ' · '.join(f'{p["name"]} {p["role"]}, {p["how"]}'
                                                        for p in t['no_task']))
            # PD-2 (Q6) and PD-3 (M4): the lines, in the image's order (material received
            # after Deliveries done); none on a payload stored before them.
            for line in list_lines(t):
                self.stdout.write(f'  {line}')
            a = t['attendance']
            self.stdout.write(f'  Vendor attendance · {a["sites"]} sites · {a["crew"]} crew · '
                              f'{a["open"]} open (no time-out)')
            for r in a['rows']:
                self.stdout.write(f'    {r["site"]:7} {r["contractor"][:38]:38} {r["trade"]:10} '
                                  f'{r["crew"]:>3} {r["in"]}–{r["out"] or "open":5} '
                                  f'{"Yes" if r["pms_updated"] else "No"}')
        scm, design = figures['scm'], figures['design']
        self.stdout.write('')
        self.stdout.write(f'Procurement (SCM) · all tenders: used {scm["used"]}/{scm["people"]}, '
                          f'actions {scm["actions"]}, DCs created {scm["dc_created"]}, '
                          f'GRNs {scm["grn_confirmed"]} | '
                          + ', '.join(n['name'] for n in scm['names']))
        self.stdout.write(f'Design · all tenders: used {design["used"]}/{design["people"]}, '
                          f'actions {design["actions"]}, PM-approved '
                          f'{design["design_pm_approved"]} | '
                          + ', '.join(n['name'] + (' (used)' if n['used'] else '')
                                      for n in design['names']))
