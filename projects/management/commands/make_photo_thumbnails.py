"""
STOR-P2b (19 Dec 2026): make the 320 px thumbnail for every stored photo that has none.

    python manage.py make_photo_thumbnails                       # dry run: counts only
    python manage.py make_photo_thumbnails --apply --actor <username>
    python manage.py make_photo_thumbnails --apply --actor <username> --model task --after-pk 1234

WHY. STOR-P2a gives every NEW photo a thumbnail at upload. Photos stored before it have
none (production 19 Dec: ~929 task-file photos and 46 project-document photos, 2.8 GB),
so their pages still draw the full-size file in a small tile. This fills them in.

WHAT IT TOUCHES. Rows that are photos (P2a's own rule: a .jpg, .jpeg or .png path, and
file_type 'Photo' where the model has one), not soft-deleted themselves, with thumb_path
blank, on TaskAttachment, ProjectDocument and ChecklistItemCompletion. Photos on a
soft-deleted SITE are included and counted on their own line (pre-flight answer Q1):
Admins still open them, and a restored site wants its thumbnails. Soft-deleted FILES
are skipped: they are Admin-only and purge_deleted_files removes them later.

PER ROW, one at a time in pk order: download the original from SUPABASE_BUCKET → make
the thumbnail with photo_thumbs.make_thumbnail (P2a, unchanged) → upload it to
photo_thumbs.thumb_path_for(original) with upsert → set thumb_path with a guarded
single-row update. The original object and every other column are never touched.

SAFE TO STOP AT ANY POINT. Ctrl-C prints the summary and the next command. A dropped
console kills the process with no summary; nothing is lost either way:
  * a row is only ever written AFTER its thumbnail is stored, and only thumb_path;
  * a thumbnail stored without its row update (stopped in between) is OVERWRITTEN by
    the next run, because the upload is sent with upsert — storage would otherwise
    refuse an existing path with 409 Duplicate (measured in the pre-flight);
  * rows with a thumb_path are skipped, so a rerun continues where the last one stopped.

FAILURES (download, unreadable image, pixel limit, upload, row update) leave the row's
thumb_path blank, print the reason and the run goes on. They stay "to do" in the dry
run. --after-pk (with --model) moves past them so one bad file cannot eat every batch.

BATCHES. --max defaults to 200 rows per run (pre-flight answer Q4), so a run on the
Railway console finishes in a few minutes; --max 0 means no limit. The run ends by
printing NEXT, the exact command for the following batch.

MEMORY. One image is held at a time, and gc.collect() runs after every row: measured in
the pre-flight, without it the process swung up to 227 MB over 54 photos; with it, it
stayed flat at 117 MB.

LOGGING. One ActivityLog line per --apply run (code 'photo_thumbnails_backfilled', in
NON_ACTIVITY_CODES, no project), not one per photo.
"""
import gc
import time
from collections import Counter
from dataclasses import dataclass, field
from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection
from django.db.models import F, Q, Value
from PIL import Image

from projects import supabase_storage
from projects.models import (
    ActivityLog, ChecklistItemCompletion, ProjectDocument, TaskAttachment, UserProfile,
)
from projects.permissions import user_can_backfill_photo_thumbnails
from projects.photo_thumbs import discard_thumbnail, make_thumbnail, thumb_path_for

#: The run's one ActivityLog line (activity_codes.NON_ACTIVITY_CODES).
THUMBS_BACKFILLED = 'photo_thumbnails_backfilled'

#: The photo allow-list's extensions (views.ALLOWED_PHOTO_EXTENSIONS), as path suffixes.
PHOTO_SUFFIXES = ('.jpg', '.jpeg', '.png')

DEFAULT_MAX = 200
DEFAULT_SLEEP = 0.2
MB = 1024 * 1024


@dataclass(frozen=True)
class Kind:
    """One model whose rows can carry a photo."""
    key: str                # the --model value
    label: str
    model: type
    path_field: str         # the original's path in SUPABASE_BUCKET
    site_lookup: str        # the row's Project, for the "on a deleted site" line
    soft_delete: bool       # has its own is_deleted
    typed: bool             # has file_type, which must be 'Photo' as well
    size_field: str = ''    # file size in KB, for the dry run's estimate; '' = not recorded


KINDS = (
    Kind('task', 'Task files', TaskAttachment, 'supabase_path', 'task__phase__project',
         soft_delete=True, typed=True, size_field='file_size_kb'),
    Kind('document', 'Project documents', ProjectDocument, 'supabase_path', 'project',
         soft_delete=True, typed=True, size_field='file_size_kb'),
    # A checklist answer has no soft delete and no file size; a blank path = no photo.
    Kind('checklist', 'Checklist photos', ChecklistItemCompletion, 'photo_supabase_path',
         'task__phase__project', soft_delete=False, typed=False),
)
KINDS_BY_KEY = {kind.key: kind for kind in KINDS}


@dataclass
class Plan:
    """What the counting pass found for one Kind."""
    kind: Kind
    skipped: Counter = field(default_factory=Counter)
    done_already: int = 0
    todo: list = field(default_factory=list)      # (pk, path) whose thumbnail path fits
    todo_on_deleted_site: int = 0
    todo_kb: int = 0


@dataclass
class Tally:
    done: int = 0
    skipped: Counter = field(default_factory=Counter)
    failed: Counter = field(default_factory=Counter)
    downloaded: int = 0                           # bytes
    last_pk: dict = field(default_factory=dict)   # kind key -> last pk with an outcome
    current: tuple = None                         # (kind key, last pk or None): where the run is
    seconds: float = 0.0


class _RowFailed(Exception):
    """One row's failure: `reason` is the summary bucket, the message the detail."""

    def __init__(self, reason, detail):
        super().__init__(detail)
        self.reason = reason


def _photo_q(kind):
    """The P2a photo rule as a filter: a photo extension on the path, and file_type
    'Photo' where the model records one (the upload views set both from the same
    extension, so they agree; locally they never disagree)."""
    q = Q()
    for suffix in PHOTO_SUFFIXES:
        q |= Q(**{f'{kind.path_field}__iendswith': suffix})
    if kind.typed:
        q &= Q(file_type='Photo')
    return q


def _plan(kind):
    """Count one Kind and list its rows to do, in pk order. Reads only."""
    plan = Plan(kind)
    # Every row of the model, deleted ones included: they are counted as skipped, which
    # is the point of the dry run's breakdown. Not a site query, so no is_deleted filter
    # on the site either (Q1: photos on a deleted site are done, and counted apart).
    rows = kind.model.objects.all()
    if kind.soft_delete:
        plan.skipped['soft-deleted file'] = rows.filter(is_deleted=True).count()
        rows = rows.filter(is_deleted=False)
    plan.skipped['no photo on the row'] = rows.filter(**{kind.path_field: ''}).count()
    plan.skipped['not a photo'] = (rows.exclude(**{kind.path_field: ''})
                                   .exclude(_photo_q(kind)).count())
    photos = rows.exclude(**{kind.path_field: ''}).filter(_photo_q(kind))
    plan.done_already = photos.exclude(thumb_path='').count()
    # The live photos still without a thumbnail: pk, path, size and whether the site is
    # soft-deleted, in pk order (the order rows are processed and --after-pk counts in).
    # A few thousand short tuples at most; no file content is read here.
    todo = photos.filter(thumb_path='').order_by('pk').values_list(
        'pk', kind.path_field,
        F(kind.size_field) if kind.size_field else Value(0),
        F(f'{kind.site_lookup}__is_deleted'))
    for pk, path, size, site_deleted in todo:
        # P2a's path rule decides: a path whose thumbnail would not fit the column gets
        # none, exactly as at upload.
        if not thumb_path_for(path):
            plan.skipped['thumbnail path would exceed 500 characters'] += 1
            continue
        plan.todo.append((pk, path))
        plan.todo_on_deleted_site += bool(site_deleted)
        plan.todo_kb += size
    return plan


def _peak_memory_mb():
    """The process's peak memory so far, in MB, or None where it cannot be read."""
    # Lazy, not for a circular import: `resource` exists only on Unix (Railway's Linux
    # container has it; a Windows dev machine does not), so importing it at module
    # level would stop the command loading on Windows.
    try:
        import resource
    except ImportError:
        return None
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024   # Linux: KB


class Command(BaseCommand):
    help = ('Make the 320 px thumbnail for stored task-file, project-document and checklist '
            'photos that have none. Dry run unless --apply.')

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Make and store the thumbnails. Without it, counts only.')
        parser.add_argument('--actor',
                            help='Username of the Admin or System Admin the log line names. '
                                 'Required with --apply.')
        parser.add_argument('--model', choices=[kind.key for kind in KINDS],
                            help='Only this kind of row (default: all three, in this order).')
        parser.add_argument('--after-pk', type=int, default=0,
                            help='Only rows with a larger pk. Needs --model.')
        parser.add_argument('--max', type=int, default=DEFAULT_MAX,
                            help=f'Rows to process in this run (default {DEFAULT_MAX}; '
                                 f'0 = no limit).')
        parser.add_argument('--sleep', type=float, default=DEFAULT_SLEEP,
                            help=f'Seconds to wait between photos (default {DEFAULT_SLEEP}), '
                                 f'to spare the web workers on the same container.')

    def handle(self, *args, **options):
        apply, after_pk = options['apply'], options['after_pk']
        if options['max'] < 0 or options['sleep'] < 0 or after_pk < 0:
            raise CommandError('--max, --sleep and --after-pk cannot be negative.')
        # Each model numbers its rows separately, so a pk alone does not say where a run
        # stopped; --model names which numbering it is.
        if after_pk and not options['model']:
            raise CommandError('--after-pk needs --model: each kind of row has its own pks.')
        if apply and not options['actor']:
            raise CommandError('--apply needs --actor <username>. Nothing was done.')
        # Checked before anything is counted, downloaded or written.
        actor = self._actor(options['actor']) if options['actor'] else None

        self._safety_header()
        scope = [KINDS_BY_KEY[options['model']]] if options['model'] else list(KINDS)
        plans = [_plan(kind) for kind in scope]
        for plan in plans:
            self._print_plan(plan, after_pk)
        if not apply:
            self.stdout.write('\nDry run: nothing was downloaded or written. Add '
                              '--apply --actor <username> to make them.')
            return

        tally, stopped_by = self._run(plans, options)
        self._print_summary(tally, stopped_by)
        self._log(actor, tally, stopped_by)
        self._print_next(plans, tally, stopped_by, options)

    # -- actor ----------------------------------------------------------------

    def _actor(self, username):
        """The UserProfile the log line names: it must exist, be active on both models
        and pass user_can_backfill_photo_thumbnails (Admin or System Admin)."""
        user = User.objects.filter(username=username).first()
        if user is None:
            raise CommandError(f'--actor {username!r}: no such user. Nothing was done.')
        try:
            profile = user.profile
        except UserProfile.DoesNotExist:
            raise CommandError(f'--actor {username!r} has no profile. Nothing was done.')
        # Admin / System Admin with an active login and profile only: the run reads every
        # site's stored files, deleted sites included, which only they may open (ST5).
        # Everyone else — CEO included — and anyone deactivated is refused here.
        if not user_can_backfill_photo_thumbnails(user):
            state = ('inactive' if not (user.is_active and profile.is_active)
                     else profile.role or 'no role')
            raise CommandError(f'--actor {username!r} ({state}) may not run this: an active '
                               f'Admin or System Admin only. Nothing was done.')
        return profile

    # -- output ---------------------------------------------------------------

    def _safety_header(self):
        """Where this run reads and writes, before any number — so a console pointed at
        the wrong environment is seen before --apply does anything."""
        db = connection.settings_dict
        storage = urlparse(settings.SUPABASE_URL or '').netloc or '(not set)'
        self.stdout.write(f"Database {db['NAME']} on {db['HOST'] or 'local socket'} | "
                          f"storage {storage} | bucket {settings.SUPABASE_BUCKET}")

    def _print_plan(self, plan, after_pk):
        kind = plan.kind
        self.stdout.write(f'\n{kind.label} ({kind.key}):')
        self.stdout.write(f'  to do: {len(plan.todo)}')
        self.stdout.write(f'    of which on a soft-deleted site: {plan.todo_on_deleted_site}')
        if after_pk:
            later = sum(1 for pk, _ in plan.todo if pk > after_pk)
            self.stdout.write(f'    of which after pk {after_pk}: {later}')
        self.stdout.write(f'  already done: {plan.done_already}')
        for reason, count in plan.skipped.items():
            self.stdout.write(f'  skipped, {reason}: {count}')
        size = (f'{plan.todo_kb / 1024:.1f} MB' if plan.kind.size_field
                else 'not recorded for this kind')
        self.stdout.write(f'  estimated download: {size}')

    def _print_summary(self, tally, stopped_by):
        def by_reason(counter):
            return (' (' + ', '.join(f'{r}: {n}' for r, n in counter.items()) + ')'
                    if counter else '')
        self.stdout.write('')
        if stopped_by == 'interrupt':
            self.stdout.write('STOPPED by Ctrl-C. Every row above is final; the row in '
                              'progress, if it was not written, is done again next run.')
        self.stdout.write(
            f'DONE {tally.done}, SKIPPED {sum(tally.skipped.values())}'
            f'{by_reason(tally.skipped)}, FAILED {sum(tally.failed.values())}'
            f'{by_reason(tally.failed)}, {tally.downloaded / MB:.1f} MB downloaded, '
            f'{tally.seconds:.1f} seconds')
        last = ', '.join(f'{key} {pk}' for key, pk in tally.last_pk.items()) or 'none'
        self.stdout.write(f'Last pk processed: {last}')
        peak = _peak_memory_mb()
        self.stdout.write(f'Peak memory: {peak:.0f} MB' if peak is not None
                          else 'Peak memory: not readable on this system')

    def _print_next(self, plans, tally, stopped_by, options):
        """The exact command for the next batch, or that there is none. Only rows AFTER
        this run's position count: failed rows behind it are not offered again (they
        are listed above and stay "to do" in the dry run)."""
        base = f"python manage.py make_photo_thumbnails --apply --actor {options['actor']}"
        if options['max'] != DEFAULT_MAX:
            base += f" --max {options['max']}"
        if options['sleep'] != DEFAULT_SLEEP:
            base += f" --sleep {options['sleep']:g}"
        kind_keys = [kind.key for kind in KINDS]
        position = tally.current
        if position is None and stopped_by and plans:
            # Stopped before the first row began: the next batch is this one again.
            position = (plans[0].kind.key, None)
        if position is not None and stopped_by:
            key, last_pk = position
            plan = next(p for p in plans if p.kind.key == key)
            start = last_pk if last_pk is not None else options['after_pk']
            if any(pk > start for pk, _ in plan.todo):
                pk_part = f' --after-pk {start}' if start else ''
                self.stdout.write(f'NEXT: {base} --model {key}{pk_part}')
                return
            later_from = kind_keys.index(key) + 1
        else:
            # The run reached the end of its scope: offer the next kind after it.
            later_from = (kind_keys.index(options['model']) + 1 if options['model']
                          else len(kind_keys))
        for kind in KINDS[later_from:]:
            if _plan(kind).todo:
                self.stdout.write(f'NEXT: {base} --model {kind.key}')
                return
        self.stdout.write('NEXT: none. Run the dry run to confirm 0 to do; any row it still '
                          'lists failed above.')

    # -- the run --------------------------------------------------------------

    def _run(self, plans, options):
        """Process the planned rows. Returns (tally, stopped_by) where stopped_by is
        'max', 'interrupt' or None (the scope ran out)."""
        # One client for the whole run; the bucket API is the only part the rows use, the
        # client itself is what P2a's discard_thumbnail() takes.
        self._client = supabase_storage.get_supabase_client()
        bucket = self._client.storage.from_(settings.SUPABASE_BUCKET)
        tally = Tally()
        budget = options['max'] or None           # 0 = no limit
        started = time.monotonic()
        stopped_by = None
        first = True
        try:
            for plan in plans:
                rows = [(pk, path) for pk, path in plan.todo if pk > options['after_pk']]
                tally.current = (plan.kind.key, None)
                for pk, path in rows:
                    if budget is not None and budget <= 0:
                        stopped_by = 'max'
                        break
                    if not first and options['sleep']:
                        time.sleep(options['sleep'])
                    first = False
                    self._one(bucket, plan.kind, pk, path, tally)
                    tally.last_pk[plan.kind.key] = pk
                    tally.current = (plan.kind.key, pk)
                    if budget is not None:
                        budget -= 1
                if stopped_by:
                    break
                # The kind's rows are all handled; only the --max that is left matters now.
                if budget is not None and budget <= 0 and plan is not plans[-1]:
                    stopped_by = 'max'
                    break
        except KeyboardInterrupt:
            stopped_by = 'interrupt'
        tally.seconds = time.monotonic() - started
        return tally, stopped_by

    def _one(self, bucket, kind, pk, path, tally):
        """Thumbnail one row. Prints one line; never raises (but for Ctrl-C)."""
        thumb_path = thumb_path_for(path)
        started = time.monotonic()
        try:
            size = self._make_and_store(bucket, path, thumb_path, tally)
            outcome = self._record(kind, pk, path, thumb_path)
        except _RowFailed as failure:
            tally.failed[failure.reason] += 1
            self.stdout.write(f'  FAILED {kind.key} {pk}: {failure.reason}: {failure} '
                              f'({path})')
            return
        finally:
            # One image at a time: free this row's bytes and Pillow buffers before the
            # next download (measured: without this the process swung up to 227 MB).
            gc.collect()
        if outcome == 'done':
            tally.done += 1
            self.stdout.write(f'  done {kind.key} {pk}  {size / MB:.1f} MB  '
                              f'{time.monotonic() - started:.2f} s')
        else:
            tally.skipped[outcome] += 1
            self.stdout.write(f'  SKIPPED {kind.key} {pk}: {outcome} ({path})')
            if outcome == 'changed during run':
                # The thumbnail just stored belongs to no row now; removed best-effort
                # (P2a's discard_thumbnail never raises). Only for a real change: a row
                # another run filled in already uses this very path, so it is kept.
                discard_thumbnail(self._client, settings.SUPABASE_BUCKET, thumb_path)

    def _make_and_store(self, bucket, path, thumb_path, tally):
        """Download the original, make the thumbnail, store it with upsert. Returns the
        original's size in bytes. Raises _RowFailed with the step that failed."""
        try:
            data = bucket.download(path)
        except Exception as exc:   # any storage error: this row fails, the run goes on
            raise _RowFailed('download', f'{type(exc).__name__}: {exc}')
        tally.downloaded += len(data)
        try:
            thumb = make_thumbnail(data)
        except Exception as exc:   # any decode failure: no thumbnail for this row
            # make_thumbnail raises ValueError('... over the pixel limit') before decoding a
            # photo over Pillow's limit; Pillow itself raises DecompressionBombError over
            # twice it. Both are "too big", told apart from a file that is not an image.
            too_big = (isinstance(exc, Image.DecompressionBombError)
                       or 'over the pixel limit' in str(exc))
            raise _RowFailed('over the pixel limit' if too_big else 'not a readable image',
                             f'{type(exc).__name__}: {exc}')
        size = len(data)
        del data
        try:
            # upsert: a thumbnail stored by a run that stopped before its row update is
            # overwritten, not refused with 409 Duplicate. A fresh dict each call:
            # storage3 pops 'upsert' out of the one it is given.
            bucket.upload(path=thumb_path, file=thumb,
                          file_options={'content-type': 'image/jpeg', 'upsert': 'true'})
        except Exception as exc:   # any storage error: this row fails, the run goes on
            raise _RowFailed('upload', f'{type(exc).__name__}: {exc}')
        return size

    def _record(self, kind, pk, path, thumb_path):
        """Set the row's thumb_path. Returns 'done', or why the row was not written."""
        guard = {'pk': pk, kind.path_field: path, 'thumb_path': ''}
        if kind.soft_delete:
            guard['is_deleted'] = False
        try:
            # Race: the row is written only if it is still the row that was planned —
            # same original path (a checklist re-answer replaces the photo), still no
            # thumbnail (an upload view or another run may have set one), still not
            # deleted. The filter and the update are one UPDATE statement, so nothing
            # can change the row between the check and the write; a row that no longer
            # matches updates 0 rows and is reported, never overwritten. Only thumb_path
            # is written: the original's path, URL and every other column stay as they are.
            updated = kind.model.objects.filter(**guard).update(thumb_path=thumb_path)
        except DatabaseError as exc:
            # The thumbnail is stored; the next run overwrites it (upsert) and retries.
            raise _RowFailed('row update', f'{type(exc).__name__}: {exc}')
        if updated:
            return 'done'
        # Read back once to tell "someone else did it" from "the row changed".
        current = kind.model.objects.filter(pk=pk).values_list('thumb_path', flat=True).first()
        return 'already done by another run' if current == thumb_path else 'changed during run'

    # -- log ------------------------------------------------------------------

    def _log(self, actor, tally, stopped_by):
        """The run's one ActivityLog line. No project: the run spans sites."""
        note = ' (stopped by Ctrl-C)' if stopped_by == 'interrupt' else ''
        try:
            # Written directly, not through log_activity(), which swallows a failure: the
            # person at the console should see that the run's record is missing.
            ActivityLog.objects.create(
                project=None, actor=actor, action_code=THUMBS_BACKFILLED, entity_type='File',
                action=(f'Photo thumbnails made for stored photos: {tally.done} done, '
                        f'{sum(tally.skipped.values())} skipped, '
                        f'{sum(tally.failed.values())} failed{note} '
                        f'(make_photo_thumbnails)')[:255])
        except DatabaseError as exc:
            self.stderr.write(f'WARNING: the thumbnails above are stored, but the ActivityLog '
                              f'line was not written: {type(exc).__name__}: {exc}')

