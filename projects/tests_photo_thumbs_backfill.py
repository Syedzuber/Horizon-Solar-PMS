"""
STOR-P2b (19 Dec 2026): make_photo_thumbnails, the backfill of 320 px thumbnails for
photos stored before STOR-P2a.

WHAT IS PINNED HERE:
  * the dry run downloads, uploads and writes nothing, and counts per kind: to do (and
    how many of those are on a soft-deleted site), already done, skipped by reason;
  * --apply fills thumb_path for photos only — task files, project documents and
    checklist answers — and never touches an original or any other column;
  * a soft-deleted FILE is skipped; a live photo on a soft-deleted SITE is done (Q1);
  * a second run does nothing; --max (default 200, 0 = no limit) and --after-pk (with
    --model) are respected, and the run prints the exact command for the next batch;
  * a failing row (download, unreadable image, pixel limit, upload) is reported with its
    reason and the run continues;
  * a run stopped between the upload and the row update leaves a stored thumbnail with
    a blank row; the next run overwrites it (upsert) and fills the row;
  * a row that changed during the run (photo replaced, file deleted) is not written,
    and its now-orphan thumbnail is removed;
  * the actor must be an active Admin or System Admin;
  * one summary ActivityLog line per --apply run, none for a dry run;
  * gc.collect() after every row, and --sleep between photos.

Storage is never reached: projects.supabase_storage.get_supabase_client is patched with
a dict-backed FakeBucket that, like Supabase storage, refuses an upload over an existing
object unless it is sent with upsert.

Run with:
    python manage.py test projects.tests_photo_thumbs_backfill --settings=solarpms.test_settings
"""
import io
import warnings
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase
from PIL import Image

from .activity_codes import MONEY_ACTIVITY_CODES, NON_ACTIVITY_CODES
from .management.commands import make_photo_thumbnails as backfill
from .models import (
    ActivityLog, ChecklistItemCompletion, ProjectDocument, ProjectPhase, Task, TaskAttachment,
)
from .permissions import user_can_backfill_photo_thumbnails
from .photo_thumbs import THUMB_LONG_EDGE, thumb_path_for
from .tests_file_open import _profile, _project

COMMAND = 'make_photo_thumbnails'
CODE = 'photo_thumbnails_backfilled'


def _jpeg(size=(800, 600), colour=(200, 40, 40)):
    buffer = io.BytesIO()
    Image.new('RGB', size, colour).save(buffer, 'JPEG', quality=85)
    return buffer.getvalue()


def _png(size=(600, 800)):
    buffer = io.BytesIO()
    Image.new('RGBA', size, (0, 0, 200, 255)).save(buffer, 'PNG')
    return buffer.getvalue()


class FakeStorageError(Exception):
    pass


class FakeBucket:
    """A bucket as a dict. Records every call. An upload over an existing object is
    refused unless file_options carries upsert 'true' — Supabase answers 409 Duplicate
    there (measured in the P2b pre-flight)."""

    def __init__(self):
        self.objects = {}
        self.calls = []
        self.fail_upload = set()
        self.on_download = None

    def download(self, path):
        self.calls.append(('download', path))
        if self.on_download:
            self.on_download(path)
        if path not in self.objects:
            raise FakeStorageError('Object not found')
        return self.objects[path]

    def upload(self, path, file, file_options=None):
        options = dict(file_options or {})
        self.calls.append(('upload', path, options))
        if path in self.fail_upload:
            raise FakeStorageError('storage refused the upload')
        if path in self.objects and options.get('upsert') != 'true':
            raise FakeStorageError("{'statusCode': 409, 'error': Duplicate}")
        self.objects[path] = file

    def remove(self, paths):
        self.calls.append(('remove', list(paths)))
        for path in paths:
            self.objects.pop(path, None)

    def called(self, verb):
        return [call for call in self.calls if call[0] == verb]


class BackfillFixture(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.admin = _profile('pt_admin', 'Admin')
        cls.sysadmin = _profile('pt_sysadmin', 'System Admin')
        cls.ceo = _profile('pt_ceo', 'CEO')
        cls.pm = _profile('pt_pm', 'PM')
        cls.site = _project('PT-SITE', pm=cls.pm)
        cls.gone_site = _project('PT-GONE')
        cls.gone_site.is_deleted = True
        cls.gone_site.save(update_fields=['is_deleted'])
        cls.task = cls._task(cls.site)
        cls.gone_task = cls._task(cls.gone_site)

        cls.t_photo = cls._attachment(cls.task, 'a.jpg')
        cls.t_png = cls._attachment(cls.task, 'b.PNG')
        cls.t_pdf = cls._attachment(cls.task, 'c.pdf', file_type=TaskAttachment.DOCUMENT)
        cls.t_deleted = cls._attachment(cls.task, 'd.jpg', is_deleted=True)
        cls.t_done = cls._attachment(cls.task, 'e.jpg', thumb_path='thumbs/existing.jpg')
        cls.t_gone_site = cls._attachment(cls.gone_task, 'f.jpeg')
        cls.d_photo = ProjectDocument.objects.create(
            project=cls.site, uploaded_by=cls.pm, file_name='g.jpg',
            file_url='https://x.example/g.jpg', supabase_path='project-documents/PT/g.jpg',
            file_type=ProjectDocument.PHOTO, file_size_kb=300)
        cls.d_pdf = ProjectDocument.objects.create(
            project=cls.site, uploaded_by=cls.pm, file_name='h.pdf',
            file_url='https://x.example/h.pdf', supabase_path='project-documents/PT/h.pdf',
            file_type=ProjectDocument.DOCUMENT, file_size_kb=300)
        cls.c_photo = ChecklistItemCompletion.objects.create(
            task=cls.task, is_checked=True, answer='yes', checked_by=cls.pm.user,
            photo_file_name='i.jpg', photo_supabase_path='checklist-photos/PT/i.jpg')
        cls.c_blank = ChecklistItemCompletion.objects.create(
            task=cls.task, is_checked=True, answer='yes', checked_by=cls.pm.user)

    @staticmethod
    def _task(project):
        phase = ProjectPhase.objects.create(project=project, phase_name='Install', phase_order=1)
        return Task.objects.create(phase=phase, task_name='Mount panels', task_order=1,
                                   assigned_role=Task.SITE_ENGINEER)

    @classmethod
    def _attachment(cls, task, name, file_type=TaskAttachment.PHOTO, **extra):
        path = f'task-attachments/PT/{task.pk}/{name}'
        return TaskAttachment.objects.create(
            task=task, uploaded_by=cls.pm, file_name=name,
            file_url=f'https://x.example/{name}', supabase_path=path, file_type=file_type,
            file_size_kb=1024, **extra)

    def setUp(self):
        super().setUp()
        self.bucket = FakeBucket()
        for row in (self.t_photo, self.t_pdf, self.t_deleted, self.t_done, self.t_gone_site,
                    self.d_photo, self.d_pdf):
            self.bucket.objects[row.supabase_path] = _jpeg()
        self.bucket.objects[self.t_png.supabase_path] = _png()
        self.bucket.objects[self.c_photo.photo_supabase_path] = _jpeg()
        self.originals = dict(self.bucket.objects)
        self.client_mock = mock.MagicMock()
        self.client_mock.storage.from_.return_value = self.bucket
        patcher = mock.patch('projects.supabase_storage.get_supabase_client',
                             return_value=self.client_mock)
        self.get_client = patcher.start()
        self.addCleanup(patcher.stop)

    def run_command(self, *args, apply=True, actor='pt_admin'):
        out = io.StringIO()
        argv = list(args)
        if apply:
            argv = ['--apply', '--actor', actor] + argv
        # The default --sleep stays (so NEXT lines read as in production); no real wait.
        with mock.patch.object(backfill.time, 'sleep'):
            call_command(COMMAND, *argv, stdout=out, stderr=io.StringIO())
        return out.getvalue()

    def thumb(self, row):
        row.refresh_from_db()
        return row.thumb_path

    @property
    def photos_to_do(self):
        return [self.t_photo, self.t_png, self.t_gone_site, self.d_photo, self.c_photo]


class DryRunTests(BackfillFixture):

    def test_a_dry_run_reaches_no_storage_and_writes_nothing(self):
        out = self.run_command(apply=False)
        self.get_client.assert_not_called()
        self.assertEqual(self.bucket.calls, [])
        for row in self.photos_to_do:
            self.assertEqual(self.thumb(row), '')
        self.assertFalse(ActivityLog.objects.filter(action_code=CODE).exists())
        self.assertIn('Dry run: nothing was downloaded or written.', out)

    def test_it_counts_each_kind_by_reason(self):
        out = self.run_command(apply=False)
        task_part = out.split('Task files (task):')[1].split('Project documents')[0]
        self.assertIn('to do: 3\n', task_part)                    # a.jpg, b.PNG, f.jpeg
        self.assertIn('of which on a soft-deleted site: 1\n', task_part)
        self.assertIn('already done: 1\n', task_part)
        self.assertIn('skipped, soft-deleted file: 1\n', task_part)
        self.assertIn('skipped, not a photo: 1\n', task_part)
        self.assertIn('estimated download: 3.0 MB', task_part)
        doc_part = out.split('Project documents (document):')[1].split('Checklist')[0]
        self.assertIn('to do: 1\n', doc_part)
        self.assertIn('skipped, not a photo: 1\n', doc_part)
        check_part = out.split('Checklist photos (checklist):')[1]
        self.assertIn('to do: 1\n', check_part)
        self.assertIn('skipped, no photo on the row: 1\n', check_part)
        self.assertIn('estimated download: not recorded for this kind', check_part)

    def test_the_header_names_the_database_storage_and_bucket(self):
        out = self.run_command(apply=False)
        self.assertIn(f'bucket {settings.SUPABASE_BUCKET}', out.splitlines()[0])
        self.assertTrue(out.startswith('Database '))


class ApplyTests(BackfillFixture):

    def test_apply_fills_photos_only(self):
        out = self.run_command()
        for row in self.photos_to_do:
            path = (row.photo_supabase_path if isinstance(row, ChecklistItemCompletion)
                    else row.supabase_path)
            self.assertEqual(self.thumb(row), thumb_path_for(path))
            thumb = Image.open(io.BytesIO(self.bucket.objects[thumb_path_for(path)]))
            self.assertEqual(thumb.format, 'JPEG')
            self.assertLessEqual(max(thumb.size), THUMB_LONG_EDGE)
        self.assertEqual(self.thumb(self.t_pdf), '')
        self.assertEqual(self.thumb(self.d_pdf), '')
        self.assertEqual(self.thumb(self.t_done), 'thumbs/existing.jpg')
        self.assertEqual(self.thumb(self.c_blank), '')
        self.assertIn('DONE 5, SKIPPED 0, FAILED 0', out)
        self.client_mock.storage.from_.assert_called_with(settings.SUPABASE_BUCKET)

    def test_originals_and_other_columns_are_never_touched(self):
        before = {row.pk: (row.supabase_path, row.file_url, row.file_name, row.file_size_kb)
                  for row in TaskAttachment.objects.all()}
        self.run_command()
        after = {row.pk: (row.supabase_path, row.file_url, row.file_name, row.file_size_kb)
                 for row in TaskAttachment.objects.all()}
        self.assertEqual(before, after)
        for path, data in self.originals.items():
            self.assertEqual(self.bucket.objects[path], data)
        for _, path, options in self.bucket.called('upload'):
            self.assertTrue(path.startswith('thumbs/'), path)
            self.assertEqual(options, {'content-type': 'image/jpeg', 'upsert': 'true'})
        self.assertEqual(self.bucket.called('remove'), [])

    def test_a_soft_deleted_file_is_skipped_and_a_deleted_sites_photo_is_done(self):
        self.run_command()
        downloaded = [call[1] for call in self.bucket.called('download')]
        self.assertNotIn(self.t_deleted.supabase_path, downloaded)
        self.assertEqual(self.thumb(self.t_deleted), '')
        self.assertEqual(self.thumb(self.t_gone_site), thumb_path_for(self.t_gone_site.supabase_path))

    def test_rows_go_in_pk_order_kind_by_kind(self):
        self.run_command()
        downloaded = [call[1] for call in self.bucket.called('download')]
        self.assertEqual(downloaded, [self.t_photo.supabase_path, self.t_png.supabase_path,
                                      self.t_gone_site.supabase_path, self.d_photo.supabase_path,
                                      self.c_photo.photo_supabase_path])

    def test_a_second_run_does_nothing(self):
        self.run_command()
        self.bucket.calls.clear()
        out = self.run_command()
        self.assertEqual(self.bucket.called('download'), [])
        self.assertIn('DONE 0, SKIPPED 0, FAILED 0', out)
        self.assertIn('NEXT: none.', out)

    def test_gc_collect_runs_after_every_row(self):
        with mock.patch.object(backfill.gc, 'collect') as collect:
            self.run_command()
        self.assertEqual(collect.call_count, 5)

    def test_sleep_is_spent_between_photos_only(self):
        with mock.patch.object(backfill.time, 'sleep') as sleep:
            call_command(COMMAND, '--apply', '--actor', 'pt_admin', '--model', 'task',
                         '--sleep', '0.5', stdout=io.StringIO())
        self.assertEqual(sleep.call_args_list, [mock.call(0.5)] * 2)     # 3 photos, 2 gaps


class BatchTests(BackfillFixture):

    def test_max_defaults_to_200_and_0_means_no_limit(self):
        parser = backfill.Command().create_parser('manage.py', COMMAND)
        self.assertEqual(parser.parse_args([]).max, 200)
        out = self.run_command('--max', '0')
        self.assertIn('DONE 5,', out)

    def test_max_stops_the_run_and_next_names_the_following_batch(self):
        out = self.run_command('--model', 'task', '--max', '1')
        self.assertEqual(self.thumb(self.t_photo), thumb_path_for(self.t_photo.supabase_path))
        self.assertEqual(self.thumb(self.t_png), '')
        self.assertIn(f'Last pk processed: task {self.t_photo.pk}', out)
        self.assertIn('NEXT: python manage.py make_photo_thumbnails --apply --actor pt_admin '
                      f'--max 1 --model task --after-pk {self.t_photo.pk}\n', out)

    def test_after_pk_starts_after_that_row(self):
        out = self.run_command('--model', 'task', '--after-pk', str(self.t_photo.pk))
        self.assertEqual(self.thumb(self.t_photo), '')
        self.assertEqual(self.thumb(self.t_png), thumb_path_for(self.t_png.supabase_path))
        self.assertIn('DONE 2,', out)
        # The task kind is finished; the next command moves to the next kind.
        self.assertIn('NEXT: python manage.py make_photo_thumbnails --apply --actor pt_admin '
                      '--model document\n', out)

    def test_max_across_kinds_continues_in_the_next_kind(self):
        out = self.run_command('--max', '4')
        self.assertEqual(self.thumb(self.d_photo), thumb_path_for(self.d_photo.supabase_path))
        self.assertEqual(self.thumb(self.c_photo), '')
        self.assertIn('--max 4 --model checklist\n', out)

    def test_after_pk_needs_model_and_nothing_negative(self):
        with self.assertRaisesMessage(CommandError, '--after-pk needs --model'):
            self.run_command('--after-pk', '5')
        with self.assertRaisesMessage(CommandError, 'cannot be negative'):
            self.run_command('--max', '-1')
        self.assertEqual(self.bucket.calls, [])


class FailureTests(BackfillFixture):

    def test_a_failing_row_is_reported_and_the_run_continues(self):
        del self.bucket.objects[self.t_photo.supabase_path]                    # download
        self.bucket.objects[self.t_png.supabase_path] = b'not an image at all'  # decode
        self.bucket.fail_upload.add(thumb_path_for(self.d_photo.supabase_path))  # upload
        out = self.run_command()
        for row in (self.t_photo, self.t_png, self.d_photo):
            self.assertEqual(self.thumb(row), '')
        self.assertEqual(self.thumb(self.t_gone_site), thumb_path_for(self.t_gone_site.supabase_path))
        self.assertEqual(self.thumb(self.c_photo), thumb_path_for(self.c_photo.photo_supabase_path))
        self.assertIn(f'FAILED task {self.t_photo.pk}: download: FakeStorageError', out)
        self.assertIn(f'FAILED task {self.t_png.pk}: not a readable image:', out)
        self.assertIn(f'FAILED document {self.d_photo.pk}: upload: FakeStorageError', out)
        self.assertIn('DONE 2, SKIPPED 0, FAILED 3 (download: 1, not a readable image: 1, '
                      'upload: 1)', out)

    def test_a_photo_over_the_pixel_limit_fails_with_that_reason(self):
        with mock.patch.object(Image, 'MAX_IMAGE_PIXELS', 1000), warnings.catch_warnings():
            warnings.simplefilter('ignore', Image.DecompressionBombWarning)
            out = self.run_command('--model', 'task')
        self.assertIn('FAILED 3 (over the pixel limit: 3)', out)
        self.assertEqual(self.thumb(self.t_photo), '')

    def test_a_row_update_error_leaves_the_row_blank_and_continues(self):
        real_update = backfill.Command._record
        calls = []

        def failing_first(command, kind, pk, path, thumb_path):
            calls.append(pk)
            if len(calls) == 1:
                raise backfill._RowFailed('row update', 'OperationalError: gone away')
            return real_update(command, kind, pk, path, thumb_path)

        with mock.patch.object(backfill.Command, '_record', failing_first):
            out = self.run_command('--model', 'task')
        self.assertEqual(self.thumb(self.t_photo), '')
        self.assertIn('FAILED 1 (row update: 1)', out)
        self.assertIn('DONE 2,', out)

    def test_a_too_long_path_is_skipped_without_a_download(self):
        long_row = self._attachment(self.task, 'x' * 470 + '.jpg')
        self.bucket.objects[long_row.supabase_path] = _jpeg()
        out = self.run_command('--model', 'task', apply=False)
        self.assertIn('skipped, thumbnail path would exceed 500 characters: 1', out)
        self.run_command('--model', 'task')
        self.assertNotIn(('download', long_row.supabase_path), self.bucket.calls)


class StopAndRaceTests(BackfillFixture):

    def test_a_run_stopped_after_the_upload_is_overwritten_next_run(self):
        """Ctrl-C (or a dropped console) between the upload and the row update leaves a
        stored thumbnail and a blank row. The next run's upload goes over it (upsert)."""
        with mock.patch.object(backfill.Command, '_record', side_effect=KeyboardInterrupt):
            out = self.run_command('--model', 'task')
        thumb = thumb_path_for(self.t_photo.supabase_path)
        self.assertIn(thumb, self.bucket.objects)
        self.assertEqual(self.thumb(self.t_photo), '')
        self.assertIn('STOPPED by Ctrl-C', out)
        self.assertIn('NEXT: python manage.py make_photo_thumbnails --apply --actor pt_admin '
                      '--model task\n', out)
        self.assertIn('(stopped by Ctrl-C)', ActivityLog.objects.get(action_code=CODE).action)
        # Real storage would refuse this path without upsert; the fake does too.
        with self.assertRaises(FakeStorageError):
            self.bucket.upload(path=thumb, file=b'x', file_options={'content-type': 'image/jpeg'})
        self.bucket.objects[thumb] = b'stale'
        out = self.run_command('--model', 'task')
        self.assertEqual(self.thumb(self.t_photo), thumb)
        self.assertNotEqual(self.bucket.objects[thumb], b'stale')
        self.assertIn('DONE 3, SKIPPED 0, FAILED 0', out)

    def test_a_photo_replaced_during_the_run_is_not_written(self):
        old = self.c_photo.photo_supabase_path

        def replace_photo(path):
            if path == old:   # a re-answer stores a new photo while this one is in hand
                ChecklistItemCompletion.objects.filter(pk=self.c_photo.pk).update(
                    photo_supabase_path='checklist-photos/PT/new.jpg')
        self.bucket.on_download = replace_photo
        out = self.run_command('--model', 'checklist')
        self.assertEqual(self.thumb(self.c_photo), '')
        self.assertIn(f'SKIPPED checklist {self.c_photo.pk}: changed during run', out)
        self.assertNotIn(thumb_path_for(old), self.bucket.objects)          # removed
        self.assertIn(('remove', [thumb_path_for(old)]), self.bucket.calls)

    def test_a_file_deleted_during_the_run_is_not_written(self):
        def delete_file(path):
            if path == self.t_png.supabase_path:
                TaskAttachment.objects.filter(pk=self.t_png.pk).update(is_deleted=True)
        self.bucket.on_download = delete_file
        out = self.run_command('--model', 'task')
        self.assertEqual(self.thumb(self.t_png), '')
        self.assertIn('DONE 2, SKIPPED 1 (changed during run: 1)', out)

    def test_a_row_another_run_filled_keeps_its_thumbnail(self):
        thumb = thumb_path_for(self.t_photo.supabase_path)

        def other_run(path):
            if path == self.t_photo.supabase_path:
                TaskAttachment.objects.filter(pk=self.t_photo.pk).update(thumb_path=thumb)
        self.bucket.on_download = other_run
        out = self.run_command('--model', 'task')
        self.assertIn('already done by another run: 1', out)
        self.assertIn(thumb, self.bucket.objects)
        self.assertEqual(self.bucket.called('remove'), [])


class ActorAndLogTests(BackfillFixture):

    def assert_refused(self, message, *args):
        with self.assertRaisesMessage(CommandError, message):
            call_command(COMMAND, '--apply', *args, stdout=io.StringIO())
        self.assertEqual(self.bucket.calls, [])
        self.assertEqual(self.thumb(self.t_photo), '')
        self.assertFalse(ActivityLog.objects.filter(action_code=CODE).exists())

    def test_apply_without_an_actor_is_refused(self):
        self.assert_refused('--apply needs --actor')

    def test_an_unknown_actor_is_refused(self):
        self.assert_refused('no such user', '--actor', 'nobody')

    def test_ceo_and_pm_are_refused(self):
        self.assert_refused("'pt_ceo' (CEO) may not run this", '--actor', 'pt_ceo')
        self.assert_refused("'pt_pm' (PM) may not run this", '--actor', 'pt_pm')

    def test_an_inactive_admin_is_refused(self):
        self.admin.is_active = False
        self.admin.save(update_fields=['is_active'])
        self.assert_refused("'pt_admin' (inactive)", '--actor', 'pt_admin')
        self.admin.is_active = True
        self.admin.save(update_fields=['is_active'])
        self.admin.user.is_active = False
        self.admin.user.save(update_fields=['is_active'])
        self.assert_refused("'pt_admin' (inactive)", '--actor', 'pt_admin')

    def test_a_system_admin_may_run_it(self):
        self.run_command(actor='pt_sysadmin')
        self.assertEqual(ActivityLog.objects.get(action_code=CODE).actor, self.sysadmin)

    def test_one_summary_line_per_apply_run(self):
        self.run_command(apply=False)
        self.assertFalse(ActivityLog.objects.filter(action_code=CODE).exists())
        self.run_command()
        line = ActivityLog.objects.get(action_code=CODE)
        self.assertEqual((line.actor, line.project, line.entity_type),
                         (self.admin, None, 'File'))
        self.assertIn('5 done, 0 skipped, 0 failed', line.action)
        self.run_command()                                     # a run with nothing to do
        self.assertEqual(ActivityLog.objects.filter(action_code=CODE).count(), 2)

    def test_the_code_is_non_activity_and_carries_no_money(self):
        self.assertIn(CODE, NON_ACTIVITY_CODES)
        self.assertNotIn(CODE, MONEY_ACTIVITY_CODES)
        self.assertEqual(backfill.THUMBS_BACKFILLED, CODE)


class ActorRuleTests(TestCase):

    def test_admin_and_system_admin_only_with_an_active_login_and_profile(self):
        allowed = {role: user_can_backfill_photo_thumbnails(_profile(f'pr_{i}', role).user)
                   for i, role in enumerate(['Admin', 'System Admin', 'CEO', 'PM', 'Finance'])}
        self.assertEqual(allowed, {'Admin': True, 'System Admin': True, 'CEO': False,
                                   'PM': False, 'Finance': False})
        inactive = _profile('pr_off', 'Admin')
        inactive.is_active = False
        inactive.save(update_fields=['is_active'])
        self.assertFalse(user_can_backfill_photo_thumbnails(inactive.user))
        self.assertFalse(user_can_backfill_photo_thumbnails(AnonymousUser()))


class PhotoRuleTests(SimpleTestCase):

    def test_the_photo_suffixes_are_the_upload_allow_list(self):
        from .views import ALLOWED_PHOTO_EXTENSIONS
        self.assertEqual(backfill.PHOTO_SUFFIXES,
                         tuple(f'.{ext}' for ext in ALLOWED_PHOTO_EXTENSIONS))
