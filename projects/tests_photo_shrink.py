"""
STOR-P1 (19 Dec 2026): photos picked for task files, project documents and checklist
items are shrunk in the browser before upload by `_qaqc_photo_script.html`, through a new
`data-shrink-photo` attribute. The server is unchanged (P1-D4).

WHAT IS PINNED HERE:
  * the three inputs carry `data-shrink-photo` and no other input in any template does;
    every marked input accepts photos, so no PDF-only input is marked; the QA/QC, punch,
    attendance and GRN inputs keep `data-qaqc-photo` only; the dead project_detail.html
    is not marked (pre-flight answer Q5);
  * the rendered task page (with and without a checklist) and project overview carry the
    attribute and include the script exactly once; Finance, who has no upload on the
    overview, gets neither;
  * the script keeps its QA/QC values and listener, and its new path has the ruled values
    (2,000 px, 0.82, 600 KB skip, 20 s limit) and listens in the capture phase;
  * both auto-sending pages wait on `photoShrinkReady` before they check and send;
  * the server accepts what the script produces — a small JPEG keeping its .jpg/.jpeg
    name, a PNG turned name.jpg, a transparent PNG kept as PNG — through each of the three
    upload views, and records the size it was actually given; a PDF is unchanged.

What the JavaScript DOES in a browser (sizes, orientation, failure, the 20 s limit, the
listener order) is proven in the browser, not here.

Storage is never reached: projects.supabase_storage.get_supabase_client is patched.

Run with:
    python manage.py test projects.tests_photo_shrink --settings=solarpms.test_settings
"""
import io
import re
from pathlib import Path

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from PIL import Image

from .models import (
    Checklist, ChecklistItem, ChecklistItemCompletion, ChecklistTaskLink, ProjectDocument,
    ProjectPhase, Task, TaskAttachment,
)
from .tests_checklist_task_link import _seed_opex
from .tests_checklist_version_pin import CIVIL, _activate_opex, _task
from .tests_file_open import StorageMockMixin, _profile, _project

TEMPLATES = Path(settings.BASE_DIR) / 'projects' / 'templates' / 'projects'
SCRIPT = TEMPLATES / 'partials' / '_qaqc_photo_script.html'
# A token that appears once in the script and nowhere else: counts the includes.
SCRIPT_MARKER = "matches('input[data-shrink-photo]')"


def _image_bytes(fmt, size=(1500, 2000), mode='RGB'):
    """A real image of the kind the script sends: long edge at most 2,000 px."""
    image = Image.new(mode, size, (200, 120, 40, 128) if mode == 'RGBA' else (200, 120, 40))
    buffer = io.BytesIO()
    image.save(buffer, format=fmt, **({'quality': 82} if fmt == 'JPEG' else {}))
    return buffer.getvalue()


def _upload(name, data, content_type):
    return SimpleUploadedFile(name, data, content_type=content_type)


def _input_tags(html, marker='data-shrink-photo'):
    return re.findall(rf'<input\b[^>]*{marker}[^>]*>', html, re.S)


class MarkedInputsSourceTests(TestCase):
    """Which inputs carry the attribute, read from every template's source."""

    def marked(self):
        found = {}
        for path in TEMPLATES.rglob('*.html'):
            tags = _input_tags(path.read_text(encoding='utf-8'))
            if tags:
                found[path.relative_to(TEMPLATES).as_posix()] = tags
        return found

    def test_exactly_the_three_inputs_are_marked(self):
        found = self.marked()
        self.assertEqual(sorted(found), ['partials/_checklist.html', 'project_overview.html',
                                         'task_detail.html'])
        self.assertEqual({k: len(v) for k, v in found.items()},
                         {'partials/_checklist.html': 1, 'project_overview.html': 1,
                          'task_detail.html': 1})
        self.assertIn('id="attachFileInput"', found['task_detail.html'][0])
        self.assertIn('id="docFileInput"', found['project_overview.html'][0])
        self.assertIn('name="photo"', found['partials/_checklist.html'][0])

    def test_every_marked_input_is_a_file_input_that_accepts_photos(self):
        for relative, tags in self.marked().items():
            for tag in tags:
                with self.subTest(template=relative):
                    self.assertIn('type="file"', tag)
                    self.assertIn('.jpg', tag)
                    self.assertIn('.png', tag)

    def test_qaqc_inputs_keep_their_own_attribute_only(self):
        for relative in ('partials/_qaqc_point.html', 'partials/_punch_points.html',
                         'attendance/attendance_form.html', 'delivery_challan_detail.html'):
            with self.subTest(template=relative):
                source = (TEMPLATES / relative).read_text(encoding='utf-8')
                self.assertTrue(_input_tags(source, 'data-qaqc-photo'))
                self.assertFalse(_input_tags(source))

    def test_dead_project_detail_and_quick_attach_are_not_marked(self):
        source = (TEMPLATES / 'project_detail.html').read_text(encoding='utf-8')
        self.assertNotIn('data-shrink-photo', source)
        overview = (TEMPLATES / 'project_overview.html').read_text(encoding='utf-8')
        quick = re.search(r'<input[^>]*id="quickAttachInput"[^>]*>', overview).group(0)
        self.assertNotIn('data-shrink-photo', quick)


class ScriptSourceTests(TestCase):
    """The script keeps its QA/QC path and carries the ruled values for the new one."""

    source = SCRIPT.read_text(encoding='utf-8')

    def test_qaqc_path_is_unchanged(self):
        self.assertIn('var MAX_EDGE = 1600, QUALITY = 0.8;', self.source)
        self.assertIn("if (!input.matches || !input.matches('input[data-qaqc-photo]')) return;",
                      self.source)
        self.assertIn("resolve(new File([blob], base + '.jpg', {type: 'image/jpeg'}));",
                      self.source)
        self.assertIn('return Promise.all(files.map(function (file) {', self.source)

    def test_new_path_has_the_ruled_values(self):
        self.assertIn('var SHRINK_EDGE = 2000, SHRINK_QUALITY = 0.82, '
                      'SHRINK_SKIP_BYTES = 600 * 1024;', self.source)
        self.assertIn('var SHRINK_WAIT_MS = 20000;', self.source)

    def test_new_path_listens_in_the_capture_phase_and_sets_the_promise(self):
        listener = self.source[self.source.index(SCRIPT_MARKER):]
        self.assertIn('input.photoShrinkReady = ready;', listener)
        self.assertRegex(listener, r'\}, true\);\s*\}\)\(\);\s*</script>')
        self.assertEqual(self.source.count(SCRIPT_MARKER), 1)


class PageHandlerSourceTests(TestCase):
    """Both pages that send on pick wait on photoShrinkReady before checking and sending."""

    def test_task_page_waits_then_checks_and_sends(self):
        source = (TEMPLATES / 'task_detail.html').read_text(encoding='utf-8')
        self.assertIn('var ready = fileInput.photoShrinkReady;', source)
        self.assertIn('if (!ready) { checkAndSend(); return; }', source)
        self.assertIn('Promise.resolve(ready).then(go, go);', source)
        self.assertIn("'Preparing photos…'", source)

    def test_overview_waits_then_checks_and_sends(self):
        source = (TEMPLATES / 'project_overview.html').read_text(encoding='utf-8')
        self.assertIn('var ready = docInput.photoShrinkReady;', source)
        self.assertIn('if (!ready) { checkAndSendDocs(); return; }', source)
        self.assertIn('Promise.resolve(ready).then(go, go);', source)
        self.assertIn('Preparing photos…', source)


class ShrinkFixture(StorageMockMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.pm = _profile('ps_pm', 'PM')
        cls.finance = _profile('ps_fin', 'Finance')
        cls.site = _project('PS-SITE', pm=cls.pm)
        phase = ProjectPhase.objects.create(project=cls.site, phase_name='Install',
                                            phase_order=1)
        cls.task = Task.objects.create(phase=phase, task_name='Mount panels', task_order=1,
                                       assigned_role=Task.SITE_ENGINEER)

    def page(self, profile, name, *args):
        response = self.client_for(profile).get(reverse(name, args=args))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()


class RenderedPageTests(ShrinkFixture):

    def test_task_page_marks_the_attachment_input_and_includes_the_script_once(self):
        html = self.page(self.pm, 'task_detail', self.site.project_id, self.task.pk)
        tags = _input_tags(html)
        self.assertEqual(len(tags), 1)
        self.assertIn('id="attachFileInput"', tags[0])
        self.assertEqual(html.count(SCRIPT_MARKER), 1,
                         'included on a task with no punch points too')

    def test_overview_marks_the_document_input_and_includes_the_script_once(self):
        html = self.page(self.pm, 'project_overview', self.site.project_id)
        tags = _input_tags(html)
        self.assertEqual(len(tags), 1)
        self.assertIn('id="docFileInput"', tags[0])
        self.assertEqual(html.count(SCRIPT_MARKER), 1)

    def test_finance_overview_has_no_upload_and_no_script(self):
        html = self.page(self.finance, 'project_overview', self.site.project_id)
        self.assertNotIn('id="docFileInput"', html)
        self.assertEqual(html.count(SCRIPT_MARKER), 0)


class ServerAcceptsShrunkFilesTests(ShrinkFixture):
    """The two multi-file views take what the script sends, unchanged (P1-D4)."""

    def uploaded_bytes(self):
        # STOR-P2a (Zuber, 19 Dec): the ORIGINALS only. A photo's 320 px thumbnail is a
        # second upload under thumbs/, pinned in tests_photo_thumbs.py; this file pins
        # that each original is stored exactly as sent.
        return [c.kwargs['file'] for c in self.bucket_api.upload.call_args_list
                if not c.kwargs['path'].startswith('thumbs/')]

    def post_task(self, *files):
        url = reverse('upload_task_attachment', args=[self.site.project_id, self.task.pk])
        return self.client_for(self.pm).post(url, {'files': list(files)},
                                             HTTP_HX_REQUEST='true')

    def post_document(self, *files):
        url = reverse('upload_project_document', args=[self.site.project_id])
        return self.client_for(self.pm).post(url, {'files': list(files)},
                                             HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def shrunk_set(self):
        jpeg = _image_bytes('JPEG')
        transparent = _image_bytes('PNG', size=(400, 300), mode='RGBA')
        return [
            ('IMG_0001.jpg', jpeg, 'image/jpeg', 'Photo'),       # a JPEG keeps its name (Q4)
            ('IMG_0002.jpeg', jpeg, 'image/jpeg', 'Photo'),
            ('screenshot.jpg', jpeg, 'image/jpeg', 'Photo'),     # an opaque PNG, now .jpg
            ('logo.png', transparent, 'image/png', 'Photo'),     # transparent PNG kept (Q3)
            ('test report.pdf', b'%PDF-1.4\n' + b'0' * 4096, 'application/pdf', 'Document'),
        ]

    def assert_rows(self, rows, sent):
        self.assertEqual(len(rows), len(sent))
        for row, (name, data, _ctype, file_type) in zip(rows, sent):
            with self.subTest(name=name):
                self.assertEqual(row.file_name, name)
                self.assertEqual(row.file_type, file_type)
                self.assertEqual(row.file_size_kb, max(1, len(data) // 1024))
                self.assertTrue(row.supabase_path.endswith('_' + name))
        self.assertEqual(self.uploaded_bytes(), [data for _n, data, _c, _t in sent])

    def test_task_attachment_view_stores_each_file_as_sent(self):
        sent = self.shrunk_set()
        response = self.post_task(*[_upload(n, d, c) for n, d, c, _t in sent])
        self.assertEqual(response.status_code, 200)
        rows = list(TaskAttachment.objects.filter(task=self.task).order_by('pk'))
        self.assert_rows(rows, sent)

    def test_project_document_view_stores_each_file_as_sent(self):
        sent = self.shrunk_set()
        response = self.post_document(*[_upload(n, d, c) for n, d, c, _t in sent])
        self.assertEqual(response.json()['ok'], True)
        self.assertIn('5 file(s) uploaded', response.json()['message'])
        rows = list(ProjectDocument.objects.filter(project=self.site).order_by('pk'))
        self.assert_rows(rows, sent)

    def test_server_checks_are_unchanged_for_a_mislabelled_file(self):
        """A PNG relabelled .jpg without being re-encoded is still refused by the MIME
        check — the script never sends one: it renames only what it re-encodes."""
        response = self.post_document(_upload('x.jpg', _image_bytes('PNG'), 'image/png'))
        self.assertFalse(response.json()['ok'])
        self.assertIn('MIME type does not match extension', response.json()['message'])


class ChecklistPhotoAcceptedTests(StorageMockMixin, TestCase):
    """The checklist answer view takes a shrunk photo, unchanged (P1-D4)."""

    @classmethod
    def setUpTestData(cls):
        _seed_opex()
        cls.pm = _profile('ps_cl_pm', 'PM')
        cls.site = _activate_opex(cls.pm, 'PS Checklist Site')
        cls.task = _task(cls.site, CIVIL)
        cls.checklist = Checklist.objects.create(code='PS-CIVIL', name='Civil Work',
                                                 version_no=1, requires_photo=True)
        cls.item = ChecklistItem.objects.create(checklist=cls.checklist,
                                                label='Pedestals level', order=1)
        cls.checklist.activate()
        ChecklistTaskLink.objects.create(checklist=cls.checklist,
                                         template_task=cls.task.template_task)

    def test_task_page_marks_the_checklist_photo_and_includes_the_script_once(self):
        html = self.client_for(self.pm).get(
            reverse('task_detail', args=[self.site.project_id, self.task.pk])).content.decode()
        names = sorted(re.search(r'(id|name)="([^"]+)"', tag).group(2)
                       for tag in _input_tags(html))
        self.assertEqual(names, ['attachFileInput', 'photo'])
        photo = [t for t in _input_tags(html) if 'name="photo"' in t][0]
        self.assertIn('capture="environment"', photo)
        self.assertEqual(html.count(SCRIPT_MARKER), 1)

    def test_checklist_view_stores_the_shrunk_photo_as_sent(self):
        data = _image_bytes('JPEG')
        url = reverse('checklist_item_complete',
                      args=[self.site.project_id, self.task.pk, self.item.pk])
        response = self.client_for(self.pm).post(
            url, {'answer': 'yes', 'photo': _upload('IMG_0003.jpg', data, 'image/jpeg')},
            HTTP_HX_REQUEST='true')
        self.assertEqual(response.status_code, 200)
        completion = ChecklistItemCompletion.objects.get(item=self.item, task=self.task)
        self.assertTrue(completion.is_checked)
        self.assertEqual(completion.photo_file_name, 'IMG_0003.jpg')
        self.assertTrue(completion.photo_supabase_path.endswith('_IMG_0003.jpg'))
        # STOR-P2a (Zuber, 19 Dec): the original's upload, picked by its path — the last
        # upload is now the thumbnail's (pinned in tests_photo_thumbs.py).
        upload = next(c for c in self.storage.storage.from_.return_value.upload.call_args_list
                      if c.kwargs['path'] == completion.photo_supabase_path)
        self.assertEqual(upload.kwargs['file'], data)
        self.assertEqual(upload.kwargs['file_options'], {'content-type': 'image/jpeg'})
