"""
STOR-P2a (19 Dec 2026): new photos on task files, project documents and checklist
answers get a 320 px JPEG thumbnail at upload, and pages draw the thumbnail when there
is one. Tapping still opens the original through PMS.

WHAT IS PINNED HERE:
  * the thumbnail itself: long edge <= 320 px, turned upright from the EXIF orientation,
    no EXIF left, a transparent PNG flattened on white, an image over Pillow's pixel
    limit refused before decoding; the path rule thumbs/<original>.jpg and its
    500-character cap;
  * each upload view (task file, project document, checklist answer): a photo stores
    the original AND the thumbnail, and the row's thumb_path names it; a PDF gets none;
  * failing open (D4): a photo Pillow cannot read, a forced thumbnail error, or storage
    refusing the thumbnail -> the upload still succeeds, thumb_path is blank, one
    warning on this module's logger;
  * a row that fails to save after its thumbnail was stored -> the thumbnail is removed
    (one remove() call), the upload is reported failed (task / document) or the same
    error is raised again (checklist);
  * pages: the tile draws the thumbnail when set, the original when blank; the click
    still opens the ORIGINAL through the open view; the overview preview carries the
    original's link; ONE signing call for thumbnails and originals together, none on a
    repeat view; query counts unchanged by thumbnails; a soft-deleted file's thumbnail
    is never drawn or signed;
  * purge_deleted_files removes a purged row's thumbnail with its original, in one call.

Storage is never reached: projects.supabase_storage.get_supabase_client is patched with
one mock (StorageMockMixin) that records every upload, remove and signing call.

Run with:
    python manage.py test projects.tests_photo_thumbs --settings=solarpms.test_settings
"""
import io
import warnings
from datetime import timedelta
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import DatabaseError, connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from PIL import Image, ImageFile

from . import photo_thumbs
from .models import (
    Checklist, ChecklistItem, ChecklistItemCompletion, ChecklistTaskLink, ProjectDocument,
    ProjectPhase, Task, TaskAttachment,
)
from .photo_thumbs import THUMB_LONG_EDGE, make_thumbnail, thumb_path_for
from .supabase_storage import INLINE_LINK_SECONDS, OPEN_LINK_SECONDS
from .tests_checklist_task_link import _seed_opex
from .tests_checklist_version_pin import CIVIL, _activate_opex, _task
from .tests_file_open import StorageMockMixin, _profile, _project, _signed

RED, BLUE = (220, 30, 30), (30, 30, 220)
ORIENTATION = 0x0112   # EXIF tag
MAKE = 0x010F          # EXIF tag: camera maker, stands in for "camera details / GPS"


def _oriented_jpeg(size=(1200, 600)):
    """A landscape JPEG, red on the left and blue on the right, whose EXIF says
    "rotate 90 degrees clockwise to display" (orientation 6) — what a phone held
    upright writes. Displayed, it is portrait with RED ON TOP."""
    image = Image.new('RGB', size, RED)
    image.paste(BLUE, (size[0] // 2, 0, size[0], size[1]))
    exif = image.getexif()
    exif[ORIENTATION] = 6
    exif[MAKE] = 'TestCam'
    buffer = io.BytesIO()
    image.save(buffer, 'JPEG', quality=90, exif=exif)
    return buffer.getvalue()


def _transparent_png(size=(800, 400)):
    image = Image.new('RGBA', size, (0, 0, 0, 0))            # fully transparent black
    image.paste((200, 0, 0, 255), (300, 100, 500, 300))      # an opaque red square
    buffer = io.BytesIO()
    image.save(buffer, 'PNG')
    return buffer.getvalue()


def _jpeg_upload(name='IMG_0001.jpg'):
    return SimpleUploadedFile(name, _oriented_jpeg(), content_type='image/jpeg')


def _pdf_upload(name='report.pdf'):
    return SimpleUploadedFile(name, b'%PDF-1.4\n' + b'0' * 2048,
                              content_type='application/pdf')


def _is(pixel, colour):
    """JPEG shifts colours a little; "is this pixel that colour" with a tolerance."""
    return all(abs(a - b) <= 40 for a, b in zip(pixel, colour))


# ---------------------------------------------------------------------------
# 1 — the thumbnail itself
# ---------------------------------------------------------------------------

class ThumbnailImageTests(SimpleTestCase):

    def test_long_edge_is_320_and_the_photo_is_upright(self):
        thumb = Image.open(io.BytesIO(make_thumbnail(_oriented_jpeg())))
        self.assertEqual(thumb.format, 'JPEG')
        self.assertEqual(thumb.size, (160, THUMB_LONG_EDGE))          # portrait now
        self.assertTrue(_is(thumb.getpixel((80, 20)), RED), thumb.getpixel((80, 20)))
        self.assertTrue(_is(thumb.getpixel((80, 300)), BLUE), thumb.getpixel((80, 300)))

    def test_no_exif_is_left(self):
        thumb = Image.open(io.BytesIO(make_thumbnail(_oriented_jpeg())))
        self.assertEqual(dict(thumb.getexif()), {})
        self.assertNotIn('exif', thumb.info)

    def test_a_small_photo_is_not_enlarged(self):
        buffer = io.BytesIO()
        Image.new('RGB', (200, 100), RED).save(buffer, 'JPEG')
        thumb = Image.open(io.BytesIO(make_thumbnail(buffer.getvalue())))
        self.assertEqual(thumb.size, (200, 100))

    def test_a_transparent_png_is_flattened_on_white(self):
        thumb = Image.open(io.BytesIO(make_thumbnail(_transparent_png())))
        self.assertEqual((thumb.format, thumb.mode, thumb.size), ('JPEG', 'RGB', (320, 160)))
        self.assertTrue(_is(thumb.getpixel((5, 5)), (255, 255, 255)))   # was transparent
        self.assertTrue(_is(thumb.getpixel((160, 80)), (200, 0, 0)))    # the red square

    def test_an_image_over_the_pixel_limit_is_refused_before_decoding(self):
        """Between the limit and twice it Pillow only warns and would decode; the module
        refuses there itself. (Over twice it, Image.open raises on its own.)"""
        data = _oriented_jpeg()                                      # 1200x600 = 720,000 px
        with mock.patch.object(Image, 'MAX_IMAGE_PIXELS', 500_000), \
                mock.patch.object(ImageFile.ImageFile, 'load') as load, \
                warnings.catch_warnings():
            warnings.simplefilter('ignore', Image.DecompressionBombWarning)
            with self.assertRaisesMessage(ValueError, 'over the pixel limit'):
                make_thumbnail(data)
        load.assert_not_called()

    def test_a_file_that_is_not_an_image_raises(self):
        with self.assertRaises(Exception):
            make_thumbnail(b'\xff\xd8\xff\xe0fake-jpeg-bytes')

    def test_path_rule(self):
        self.assertEqual(thumb_path_for('task-attachments/P1/7/uuid_IMG 1.jpg'),
                         'thumbs/task-attachments/P1/7/uuid_IMG 1.jpg.jpg')
        self.assertEqual(thumb_path_for('project-documents/P1/uuid_logo.png'),
                         'thumbs/project-documents/P1/uuid_logo.png.jpg')
        self.assertEqual(thumb_path_for(''), '')
        fits = 'x' * (500 - len('thumbs/') - len('.jpg'))
        self.assertEqual(len(thumb_path_for(fits)), 500)
        self.assertEqual(thumb_path_for(fits + 'y'), '')               # 501: no thumbnail


# ---------------------------------------------------------------------------
# 2 — the three upload views
# ---------------------------------------------------------------------------

class UploadFixture(StorageMockMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.pm = _profile('pt_pm', 'PM')
        cls.se = _profile('pt_se', 'Site Engineer')
        cls.admin = _profile('pt_admin', 'Admin')
        cls.site = _project('PT-SITE', pm=cls.pm)
        cls.phase = ProjectPhase.objects.create(project=cls.site, phase_name='Install',
                                                phase_order=1)
        cls.task = Task.objects.create(phase=cls.phase, task_name='Mount panels',
                                       task_order=1, assigned_role=Task.SITE_ENGINEER,
                                       assigned_to=cls.se)

    def uploads(self):
        """[(path, bytes, content-type)] in the order storage received them."""
        return [(c.kwargs['path'], c.kwargs['file'], c.kwargs['file_options']['content-type'])
                for c in self.bucket_api.upload.call_args_list]

    def post_task(self, *files):
        return self.client_for(self.pm).post(
            reverse('upload_task_attachment', args=[self.site.project_id, self.task.pk]),
            {'files': list(files)}, HTTP_HX_REQUEST='true')

    def post_document(self, *files):
        return self.client_for(self.pm).post(
            reverse('upload_project_document', args=[self.site.project_id]),
            {'files': list(files)}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def assert_original_and_thumbnail(self, row_path, row_thumb, sent):
        """Storage got the original (unchanged) then the thumbnail at thumbs/<path>.jpg,
        and the thumbnail is small, upright and EXIF-free."""
        self.assertEqual(row_thumb, f'thumbs/{row_path}.jpg')
        (original_path, original, _ctype), (thumb_path, thumb, thumb_ctype) = self.uploads()
        self.assertEqual((original_path, original), (row_path, sent))
        self.assertEqual((thumb_path, thumb_ctype), (row_thumb, 'image/jpeg'))
        image = Image.open(io.BytesIO(thumb))
        self.assertEqual(max(image.size), THUMB_LONG_EDGE)
        self.assertEqual(image.size, (160, 320))                   # upright (portrait)
        self.assertTrue(_is(image.getpixel((80, 20)), RED))
        self.assertEqual(dict(image.getexif()), {})


class TaskAndDocumentUploadTests(UploadFixture):

    def test_task_photo_stores_original_and_thumbnail(self):
        sent = _oriented_jpeg()
        response = self.post_task(SimpleUploadedFile('IMG_0001.jpg', sent, 'image/jpeg'))
        self.assertEqual(response.status_code, 200)
        row = TaskAttachment.objects.get(task=self.task)
        self.assert_original_and_thumbnail(row.supabase_path, row.thumb_path, sent)

    def test_project_photo_stores_original_and_thumbnail(self):
        sent = _oriented_jpeg()
        response = self.post_document(SimpleUploadedFile('IMG_0002.jpg', sent, 'image/jpeg'))
        self.assertTrue(response.json()['ok'])
        row = ProjectDocument.objects.get(project=self.site)
        self.assert_original_and_thumbnail(row.supabase_path, row.thumb_path, sent)

    def test_a_pdf_gets_no_thumbnail(self):
        self.post_task(_pdf_upload())
        self.post_document(_pdf_upload())
        for row in (TaskAttachment.objects.get(), ProjectDocument.objects.get()):
            with self.subTest(model=type(row).__name__):
                self.assertEqual(row.thumb_path, '')
        self.assertEqual(len(self.uploads()), 2)                    # the two PDFs only
        self.assertFalse(any(p.startswith('thumbs/') for p, _d, _c in self.uploads()))

    def test_a_png_photo_gets_a_jpeg_thumbnail(self):
        self.post_task(SimpleUploadedFile('logo.png', _transparent_png(), 'image/png'))
        row = TaskAttachment.objects.get()
        self.assertTrue(row.thumb_path.endswith('_logo.png.jpg'))
        self.assertEqual(Image.open(io.BytesIO(self.uploads()[1][1])).format, 'JPEG')


class FailsOpenTests(UploadFixture):
    """D4: the upload never fails because of its thumbnail."""

    def assert_saved_without_thumbnail(self, caught):
        row = TaskAttachment.objects.get(task=self.task)
        self.assertEqual(row.thumb_path, '')
        self.assertEqual(row.file_type, TaskAttachment.PHOTO)
        self.assertEqual(len(caught.records), 1)
        self.assertIn(row.supabase_path, caught.output[0])

    def test_a_photo_pillow_cannot_read(self):
        bogus = SimpleUploadedFile('IMG_9.jpg', b'\xff\xd8\xff\xe0fake-jpeg-bytes',
                                   content_type='image/jpeg')
        with self.assertLogs('projects.photo_thumbs', 'WARNING') as caught:
            response = self.post_task(bogus)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '1 file(s) uploaded successfully.')
        self.assert_saved_without_thumbnail(caught)
        self.assertEqual(len(self.uploads()), 1)                    # the original only

    def test_a_forced_thumbnail_error(self):
        with mock.patch('projects.photo_thumbs.make_thumbnail', side_effect=MemoryError), \
                self.assertLogs('projects.photo_thumbs', 'WARNING') as caught:
            response = self.post_task(_jpeg_upload())
        self.assertContains(response, '1 file(s) uploaded successfully.')
        self.assert_saved_without_thumbnail(caught)
        self.assertIn('MemoryError', caught.output[0])

    def test_storage_refusing_the_thumbnail(self):
        def upload(path, file, file_options):
            if path.startswith('thumbs/'):
                raise RuntimeError('storage said no')
        self.bucket_api.upload.side_effect = upload
        with self.assertLogs('projects.photo_thumbs', 'WARNING') as caught:
            response = self.post_task(_jpeg_upload())
        self.assertContains(response, '1 file(s) uploaded successfully.')
        self.assert_saved_without_thumbnail(caught)

    def test_a_path_too_long_for_the_column_gets_no_thumbnail(self):
        with mock.patch.object(photo_thumbs, 'MAX_PATH_LENGTH', 20), \
                self.assertLogs('projects.photo_thumbs', 'WARNING') as caught:
            self.post_task(_jpeg_upload())
        self.assert_saved_without_thumbnail(caught)
        self.assertIn('exceed 20 characters', caught.output[0])


class RowSaveFailureTests(UploadFixture):
    """Q3: a row that is never written leaves no thumbnail behind."""

    def test_task_attachment(self):
        with mock.patch.object(TaskAttachment.objects, 'create',
                               side_effect=DatabaseError('disk full')):
            response = self.post_task(_jpeg_upload())
        self.assertContains(response, 'upload error')
        self.assertFalse(TaskAttachment.objects.exists())
        thumb_path = self.uploads()[1][0]
        self.assertTrue(thumb_path.startswith('thumbs/'))
        self.bucket_api.remove.assert_called_once_with([thumb_path])

    def test_project_document(self):
        with mock.patch.object(ProjectDocument.objects, 'create',
                               side_effect=DatabaseError('disk full')):
            response = self.post_document(_jpeg_upload())
        self.assertFalse(response.json()['ok'])
        self.assertIn('upload error', response.json()['message'])
        self.bucket_api.remove.assert_called_once_with([self.uploads()[1][0]])

    def test_a_failed_removal_is_logged_and_the_upload_still_reports(self):
        self.bucket_api.remove.side_effect = RuntimeError('storage down')
        with mock.patch.object(TaskAttachment.objects, 'create',
                               side_effect=DatabaseError('disk full')), \
                self.assertLogs('projects.photo_thumbs', 'WARNING') as caught:
            response = self.post_task(_jpeg_upload())
        self.assertContains(response, 'upload error')
        self.assertIn('Orphan thumbnail', caught.output[0])

    def test_a_pdf_failure_removes_nothing(self):
        with mock.patch.object(TaskAttachment.objects, 'create',
                               side_effect=DatabaseError('disk full')):
            self.post_task(_pdf_upload())
        self.bucket_api.remove.assert_not_called()


class ChecklistFixture(StorageMockMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        _seed_opex()
        cls.pm = _profile('pt_cl_pm', 'PM')
        cls.site = _activate_opex(cls.pm, 'PT Checklist Site')
        cls.task = _task(cls.site, CIVIL)
        cls.checklist = Checklist.objects.create(code='PT-CIVIL', name='Civil Work',
                                                 version_no=1, requires_photo=True)
        cls.item = ChecklistItem.objects.create(checklist=cls.checklist,
                                                label='Pedestals level', order=1)
        cls.item2 = ChecklistItem.objects.create(checklist=cls.checklist,
                                                 label='Bolts torqued', order=2)
        cls.checklist.activate()
        ChecklistTaskLink.objects.create(checklist=cls.checklist,
                                         template_task=cls.task.template_task)

    def answer(self, item, photo):
        return self.client_for(self.pm).post(
            reverse('checklist_item_complete',
                    args=[self.site.project_id, self.task.pk, item.pk]),
            {'answer': 'yes', 'photo': photo}, HTTP_HX_REQUEST='true')


class ChecklistUploadTests(ChecklistFixture):

    def uploads(self):
        return UploadFixture.uploads(self)

    def test_checklist_photo_stores_original_and_thumbnail(self):
        sent = _oriented_jpeg()
        response = self.answer(self.item, SimpleUploadedFile('IMG_3.jpg', sent, 'image/jpeg'))
        self.assertEqual(response.status_code, 200)
        row = ChecklistItemCompletion.objects.get(item=self.item, task=self.task)
        self.assertTrue(row.is_checked)
        UploadFixture.assert_original_and_thumbnail(self, row.photo_supabase_path,
                                                    row.thumb_path, sent)

    def test_checklist_thumbnail_failure_still_records_the_answer(self):
        with mock.patch('projects.photo_thumbs.make_thumbnail', side_effect=OSError), \
                self.assertLogs('projects.photo_thumbs', 'WARNING'):
            self.answer(self.item, _jpeg_upload())
        row = ChecklistItemCompletion.objects.get(item=self.item, task=self.task)
        self.assertTrue(row.is_checked)
        self.assertTrue(row.photo_supabase_path)
        self.assertEqual(row.thumb_path, '')

    def test_checklist_save_failure_removes_the_thumbnail_and_raises_the_same_error(self):
        boom = DatabaseError('disk full')
        with mock.patch.object(ChecklistItemCompletion, 'save', side_effect=boom):
            with self.assertRaises(DatabaseError) as raised:
                self.answer(self.item, _jpeg_upload())
        self.assertIs(raised.exception, boom)
        thumb_path = self.uploads()[1][0]
        self.assertTrue(thumb_path.startswith('thumbs/checklist-photos/'))
        self.bucket_api.remove.assert_called_once_with([thumb_path])


# ---------------------------------------------------------------------------
# 3 — pages draw the thumbnail; the click opens the original
# ---------------------------------------------------------------------------

def _attachment(task, uploader, name, thumb=True, **extra):
    path = f'task-attachments/{task.phase.project.project_id}/{task.pk}/uuid_{name}'
    return TaskAttachment.objects.create(
        task=task, uploaded_by=uploader, file_name=name, file_url='', supabase_path=path,
        thumb_path=f'thumbs/{path}.jpg' if thumb else '',
        file_type=TaskAttachment.PHOTO, file_size_kb=300, **extra)


def _document(project, uploader, name, thumb=True, file_type=ProjectDocument.PHOTO):
    path = f'project-documents/{project.project_id}/uuid_{name}'
    return ProjectDocument.objects.create(
        project=project, uploaded_by=uploader, file_name=name, file_url='',
        supabase_path=path,
        thumb_path=f'thumbs/{path}.jpg' if thumb and file_type == ProjectDocument.PHOTO else '',
        file_type=file_type, file_size_kb=300)


def _unescape(html):
    """previewFile()'s arguments go through |escapejs."""
    for code, char in (('\\u002D', '-'), ('\\u002F', '/'), ('\\u003D', '='),
                       ('\\u0026', '&'), ('\\u003F', '?')):
        html = html.replace(code, char)
    return html


class TaskPageTests(UploadFixture):

    def page(self, profile=None, task=None):
        response = self.client_for(profile or self.se).get(
            reverse('task_detail', args=[self.site.project_id, (task or self.task).pk]))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_tile_draws_the_thumbnail_when_set_and_the_original_when_blank(self):
        with_thumb = _attachment(self.task, self.se, 'a.jpg')
        without = _attachment(self.task, self.se, 'b.jpg', thumb=False)
        html = self.page()
        self.assertIn(f'src="{_signed(with_thumb.thumb_path, INLINE_LINK_SECONDS)}"', html)
        self.assertNotIn(_signed(with_thumb.supabase_path, INLINE_LINK_SECONDS), html)
        self.assertIn(f'src="{_signed(without.supabase_path, INLINE_LINK_SECONDS)}"', html)
        for row in (with_thumb, without):
            self.assertIn(f'href="{reverse("file_open", args=["task", row.pk])}"', html)

    def test_the_click_opens_the_original_never_the_thumbnail(self):
        row = _attachment(self.task, self.se, 'a.jpg')
        response = self.client_for(self.se).get(reverse('file_open', args=['task', row.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], _signed(row.supabase_path, OPEN_LINK_SECONDS))

    def test_one_signing_call_for_mixed_rows_and_none_on_a_repeat_view(self):
        rows = [_attachment(self.task, self.se, f't{n}.jpg') for n in range(3)]
        rows += [_attachment(self.task, self.se, f'o{n}.jpg', thumb=False) for n in range(2)]
        TaskAttachment.objects.create(
            task=self.task, uploaded_by=self.se, file_name='r.pdf', file_url='',
            supabase_path='task-attachments/r.pdf', file_type=TaskAttachment.DOCUMENT)
        self.page()
        self.assertEqual(len(self.sign_calls()), 1)
        paths, expires = self.sign_calls()[0].args
        self.assertEqual(expires, INLINE_LINK_SECONDS)
        self.assertCountEqual(paths, [r.thumb_path or r.supabase_path for r in rows])
        self.page()
        self.assertEqual(len(self.sign_calls()), 1)

    def test_thumbnails_add_no_query(self):
        plain = Task.objects.create(phase=self.phase, task_name='Earthing', task_order=2,
                                    assigned_role=Task.SITE_ENGINEER, assigned_to=self.se)
        for n in range(4):
            _attachment(self.task, self.se, f't{n}.jpg')
            _attachment(plain, self.se, f'p{n}.jpg', thumb=False)
        client = self.client_for(self.se)
        counts = []
        for task in (self.task, plain):
            url = reverse('task_detail', args=[self.site.project_id, task.pk])
            client.get(url)                                          # warm
            with CaptureQueriesContext(connection) as queries:
                client.get(url)
            counts.append(len(queries))
        self.assertEqual(counts[0], counts[1])

    def test_attachment_fragment_draws_the_thumbnail(self):
        row = _attachment(self.task, self.se, 'a.jpg')
        response = self.post_task(_pdf_upload())                     # returns the fragment
        self.assertContains(response, f'src="{_signed(row.thumb_path, INLINE_LINK_SECONDS)}"')

    def test_a_soft_deleted_files_thumbnail_is_never_drawn_or_signed(self):
        live = _attachment(self.task, self.se, 'live.jpg')
        gone = _attachment(self.task, self.se, 'gone.jpg', is_deleted=True,
                           deleted_at=timezone.now(), deleted_by=self.se)
        for profile in (self.se, self.pm, self.admin):
            with self.subTest(role=profile.role):
                html = self.page(profile)
                self.assertNotIn(gone.thumb_path.split('/')[-1], html)
                self.assertIn(_signed(live.thumb_path, INLINE_LINK_SECONDS), html)
        signed = [p for call in self.sign_calls() for p in call.args[0]]
        self.assertNotIn(gone.thumb_path, signed)
        self.assertNotIn(gone.supabase_path, signed)


class OverviewPageTests(UploadFixture):

    def page(self):
        response = self.client_for(self.pm).get(
            reverse('project_overview', args=[self.site.project_id]))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_tile_is_the_thumbnail_and_the_preview_is_the_original(self):
        doc = _document(self.site, self.pm, 'roof.jpg')
        html = self.page()
        self.assertIn(f'src="{_signed(doc.thumb_path, INLINE_LINK_SECONDS)}"', html)
        original = _signed(doc.supabase_path, INLINE_LINK_SECONDS)
        # The original is never an <img> on load: only previewFile()'s first argument.
        self.assertNotIn(f'src="{original}"', html)
        self.assertIn(f"previewFile('{original}','roof.jpg','Photo',"
                      f"'{reverse('file_open', args=['project', doc.pk])}')",
                      _unescape(html))

    def test_a_photo_without_thumbnail_previews_and_tiles_the_original(self):
        doc = _document(self.site, self.pm, 'old.jpg', thumb=False)
        html = self.page()
        original = _signed(doc.supabase_path, INLINE_LINK_SECONDS)
        self.assertIn(f'src="{original}"', html)
        self.assertIn(f"previewFile('{original}','old.jpg'", _unescape(html))
        self.assertEqual(self.sign_calls()[0].args[0], [doc.supabase_path])   # once

    def test_six_photos_with_thumbnails_sign_twelve_paths_in_one_call(self):
        docs = [_document(self.site, self.pm, f'p{n}.jpg') for n in range(6)]
        _document(self.site, self.pm, 'sld.pdf', file_type=ProjectDocument.DOCUMENT)
        self.page()
        self.assertEqual(len(self.sign_calls()), 1)
        self.assertCountEqual(self.sign_calls()[0].args[0],
                              [d.thumb_path for d in docs] + [d.supabase_path for d in docs])
        self.page()
        self.assertEqual(len(self.sign_calls()), 1)

    def test_preview_couldnt_load_when_the_original_fails_to_sign(self):
        doc = _document(self.site, self.pm, 'roof.jpg')
        self.bucket_api.create_signed_urls.side_effect = lambda paths, exp: [
            {'path': p, 'signedURL': _signed(p, exp), 'error': None}
            for p in paths if p.startswith('thumbs/')]
        html = self.page()
        self.assertIn(f'src="{_signed(doc.thumb_path, INLINE_LINK_SECONDS)}"', html)
        self.assertIn("previewFile('','roof.jpg','Photo'", _unescape(html))


class ChecklistPageTests(ChecklistFixture):

    def test_checklist_row_draws_the_thumbnail_and_links_the_original(self):
        path = f'checklist-photos/{self.site.project_id}/{self.task.pk}/{self.item.pk}/u_a.jpg'
        with_thumb = ChecklistItemCompletion.objects.create(
            item=self.item, task=self.task, is_checked=True, answer='yes',
            checked_by=self.pm.user, photo_file_name='a.jpg', photo_supabase_path=path,
            thumb_path=f'thumbs/{path}.jpg')
        old_path = f'checklist-photos/{self.site.project_id}/{self.task.pk}/{self.item2.pk}/u_b.jpg'
        without = ChecklistItemCompletion.objects.create(
            item=self.item2, task=self.task, is_checked=True, answer='yes',
            checked_by=self.pm.user, photo_file_name='b.jpg', photo_supabase_path=old_path)
        html = self.client_for(self.pm).get(
            reverse('task_detail', args=[self.site.project_id, self.task.pk])).content.decode()
        self.assertIn(f'src="{_signed(with_thumb.thumb_path, INLINE_LINK_SECONDS)}"', html)
        self.assertIn(f'src="{_signed(without.photo_supabase_path, INLINE_LINK_SECONDS)}"', html)
        self.assertNotIn(_signed(with_thumb.photo_supabase_path, INLINE_LINK_SECONDS), html)
        self.assertIn(f'href="{reverse("file_open", args=["checklist", with_thumb.pk])}"', html)
        self.assertEqual(len(self.sign_calls()), 1)
        open_response = self.client_for(self.pm).get(
            reverse('file_open', args=['checklist', with_thumb.pk]))
        self.assertEqual(open_response['Location'], _signed(path, OPEN_LINK_SECONDS))


# ---------------------------------------------------------------------------
# 4 — purge
# ---------------------------------------------------------------------------

class PurgeTests(UploadFixture):

    def test_purge_removes_the_thumbnail_with_its_original_in_one_call(self):
        old = timezone.now() - timedelta(days=400)
        attach = _attachment(self.task, self.se, 'a.jpg', is_deleted=True, deleted_at=old)
        plain = _attachment(self.task, self.se, 'b.jpg', thumb=False, is_deleted=True,
                            deleted_at=old)
        doc = _document(self.site, self.pm, 'c.jpg')
        ProjectDocument.objects.filter(pk=doc.pk).update(is_deleted=True, deleted_at=old)
        call_command('purge_deleted_files', stdout=io.StringIO(), stderr=io.StringIO())
        self.assertCountEqual(
            [c.args[0] for c in self.bucket_api.remove.call_args_list],
            [[attach.supabase_path, attach.thumb_path], [plain.supabase_path],
             [doc.supabase_path, doc.thumb_path]])
        self.assertFalse(TaskAttachment.objects.exists())
        self.assertFalse(ProjectDocument.objects.exists())
