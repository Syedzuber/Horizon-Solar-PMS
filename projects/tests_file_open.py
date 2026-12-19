"""
STOR-B1a (19 Dec 2026): task files, project documents and checklist photos open through
PMS — a permission check, one activity row and a 300 s signed link — and pages draw
photos through one-hour links signed in ONE storage call per render and cached.

WHAT IS PINNED HERE:
  * open view, each kind (task / project / checklist): a site viewer gets a 302 to a link
    signed for 300 s; an outsider is refused; the uploader without site access opens
    their own live file (ST4); a deleted file or a deleted site opens for Admin and System
    Admin only — the uploader and the PM are refused (ST5, Q3, Q5); an inactive profile or
    login is refused; one `file_opened` row per open and none on a refusal or a failed
    signing; a failed signing goes back to the page with a message; same-origin framing;
  * pages (task detail, project overview, My Documents, both HTMX fragments): no
    `/object/public/` link anywhere, <img> = the signed inline link, links = the open view;
  * batching: 67 photos = exactly 1 signing call; no photo = 0 calls; a second render
    inside the cache life = 0 calls; the checklist PDF never signs;
  * failure: "Couldn't load — open in PMS", page still 200, no public link;
  * paths with spaces and non-ASCII letters go to storage raw and sign correctly;
  * query counts: signing adds no database query to any of the four pages;
  * admin: the Project admin's document inline and the checklist completion admin link
    the open view; the completion's photo fields are read-only.

Storage is never reached: projects.supabase_storage.get_supabase_client is patched with
one mock that records every signing call.

Run with:
    python manage.py test projects.tests_file_open --settings=solarpms.test_settings
"""
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock
from urllib.parse import quote

from django.contrib.auth.models import User
from django.core.cache import caches
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .models import (
    ActivityLog, Checklist, ChecklistItem, ChecklistItemCompletion, ChecklistTaskLink,
    Project, ProjectDocument, ProjectPhase, Task, TaskAttachment,
)
from .supabase_storage import (
    INLINE_LINK_SECONDS, OPEN_LINK_SECONDS, SIGNED_LINK_CACHE, sign_paths,
)
from .tests_checklist_task_link import _photo, _seed_opex
from .tests_checklist_version_pin import CIVIL, _activate_opex, _task

PUBLIC = 'https://proj.supabase.co/storage/v1/object/public/Horizon-PMS/'


def _profile(username, role):
    user = User.objects.create_user(username=username, password='x')
    profile = user.profile          # auto-created by the post_save signal
    profile.role = role
    profile.is_active = True
    profile.save(update_fields=['role', 'is_active'])
    return profile


def _project(project_id, pm=None, project_type='Residential'):
    return Project.objects.create(
        project_id=project_id, customer_name=project_id, customer_phone='9876543210',
        site_address='1 Sun Road', city='Delhi', project_type=project_type,
        dc_capacity_kw=Decimal('5.00'), status='Active', assigned_pm=pm,
        target_commissioning_date=date.today() + timedelta(days=90))


def _signed(path, expires):
    """What the fake storage hands back for `path`: recognisable per path and lifetime."""
    return f'https://signed.example/{quote(path)}?token=t{expires}'


def _fake_create_signed_urls(paths, expires_in):
    return [{'path': p, 'signedURL': _signed(p, expires_in), 'error': None} for p in paths]


def _attachment(task, uploader, name, file_type=TaskAttachment.PHOTO, **extra):
    path = f'tasks/{task.pk}/{name}'
    return TaskAttachment.objects.create(
        task=task, uploaded_by=uploader, file_name=name, file_url=PUBLIC + path,
        supabase_path=path, file_type=file_type, file_size_kb=10, **extra)


def _document(project, uploader, name, file_type=ProjectDocument.DOCUMENT, **extra):
    path = f'documents/{project.project_id}/{name}'
    return ProjectDocument.objects.create(
        project=project, uploaded_by=uploader, file_name=name, file_url=PUBLIC + path,
        supabase_path=path, file_type=file_type, file_size_kb=10, **extra)


class StorageMockMixin:
    """Patch the one storage entry point and start every test with an empty link cache
    (LocMem outlives a test's transaction, so a link cached by one test would otherwise
    save the next one its signing call)."""

    def setUp(self):
        super().setUp()
        self.storage = mock.MagicMock()
        self.bucket_api = self.storage.storage.from_.return_value
        self.bucket_api.create_signed_urls.side_effect = _fake_create_signed_urls
        patcher = mock.patch('projects.supabase_storage.get_supabase_client',
                             return_value=self.storage)
        patcher.start()
        self.addCleanup(patcher.stop)
        caches[SIGNED_LINK_CACHE].clear()
        self.addCleanup(caches[SIGNED_LINK_CACHE].clear)

    def sign_calls(self):
        return self.bucket_api.create_signed_urls.call_args_list

    def client_for(self, profile):
        client = Client(SERVER_NAME='localhost')
        client.force_login(profile.user)
        return client


class FileFixture(StorageMockMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.admin = _profile('fo_admin', 'Admin')
        cls.sysadmin = _profile('fo_sysadmin', 'System Admin')
        cls.ceo = _profile('fo_ceo', 'CEO')
        cls.pm = _profile('fo_pm', 'PM')
        cls.se = _profile('fo_se', 'Site Engineer')              # holds a task on the site
        cls.outsider = _profile('fo_out', 'Site Engineer')       # holds one elsewhere only
        cls.uploader = _profile('fo_up', 'Site Engineer')        # uploaded, then moved off
        cls.site = _project('FO-SITE', pm=cls.pm)
        cls.other = _project('FO-OTHER')
        phase = ProjectPhase.objects.create(project=cls.site, phase_name='Install',
                                            phase_order=1)
        cls.task = Task.objects.create(phase=phase, task_name='Mount panels', task_order=1,
                                       assigned_role=Task.SITE_ENGINEER, assigned_to=cls.se)
        cls.empty_task = Task.objects.create(phase=phase, task_name='Earthing', task_order=2,
                                             assigned_role=Task.SITE_ENGINEER,
                                             assigned_to=cls.se)
        other_phase = ProjectPhase.objects.create(project=cls.other, phase_name='Install',
                                                  phase_order=1)
        Task.objects.create(phase=other_phase, task_name='Mount panels', task_order=1,
                            assigned_role=Task.SITE_ENGINEER, assigned_to=cls.outsider)
        Task.objects.create(phase=other_phase, task_name='Earthing', task_order=2,
                            assigned_role=Task.SITE_ENGINEER, assigned_to=cls.uploader)
        # The uploader attached these while holding the task; it has since been
        # reassigned to cls.se, so the uploader no longer sees FO-SITE at all.
        cls.attach = _attachment(cls.task, cls.uploader, 'roof photo é 1.jpg')
        cls.pdf_attach = _attachment(cls.task, cls.uploader, 'test report.pdf',
                                     file_type=TaskAttachment.DOCUMENT)
        cls.doc = _document(cls.site, cls.uploader, 'single line diagram.pdf')
        cls.photo_doc = _document(cls.site, cls.uploader, 'site photo ü.jpg',
                                  file_type=ProjectDocument.PHOTO)
        cls.completion = ChecklistItemCompletion.objects.create(
            task=cls.task, is_checked=True, answer='yes', checked_by=cls.uploader.user,
            photo_file_name='bolt.jpg',
            photo_url=PUBLIC + 'checklist-photos/FO-SITE/bolt photo.jpg',
            photo_supabase_path='checklist-photos/FO-SITE/bolt photo.jpg')

    # -- helpers ------------------------------------------------------------------------
    def kinds(self):
        return [('task', self.attach, self.attach.supabase_path),
                ('project', self.doc, self.doc.supabase_path),
                ('checklist', self.completion, self.completion.photo_supabase_path)]

    def open(self, profile, kind, row):
        return self.client_for(profile).get(reverse('file_open', args=[kind, row.pk]))

    def opened_rows(self):
        return ActivityLog.objects.filter(action_code='file_opened')


class OpenViewTests(FileFixture):

    def test_site_viewer_is_redirected_to_a_300_second_link_for_each_kind(self):
        for kind, row, path in self.kinds():
            with self.subTest(kind=kind):
                response = self.open(self.se, kind, row)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response['Location'], _signed(path, OPEN_LINK_SECONDS))
                self.assertEqual(self.sign_calls()[-1], mock.call([path], OPEN_LINK_SECONDS))
                self.assertNotIn('Content-Disposition', response)

    def test_pm_and_portfolio_roles_open_a_live_file(self):
        for profile in (self.pm, self.ceo, self.admin):
            with self.subTest(role=profile.role):
                self.assertEqual(self.open(profile, 'task', self.attach).status_code, 302)

    def test_outsider_is_refused_for_each_kind_and_nothing_is_signed_or_logged(self):
        for kind, row, _path in self.kinds():
            with self.subTest(kind=kind):
                self.assertEqual(self.open(self.outsider, kind, row).status_code, 404)
        self.assertEqual(self.sign_calls(), [])
        self.assertFalse(self.opened_rows().exists())

    def test_uploader_without_site_access_opens_their_own_file_st4(self):
        for kind, row, path in self.kinds():
            with self.subTest(kind=kind):
                response = self.open(self.uploader, kind, row)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response['Location'], _signed(path, OPEN_LINK_SECONDS))

    def test_deleted_file_opens_for_admin_and_system_admin_only_st5(self):
        TaskAttachment.objects.filter(pk=self.attach.pk).update(is_deleted=True)
        ProjectDocument.objects.filter(pk=self.doc.pk).update(is_deleted=True)
        for kind, row in (('task', self.attach), ('project', self.doc)):
            for profile in (self.admin, self.sysadmin):
                with self.subTest(kind=kind, role=profile.role):
                    self.assertEqual(self.open(profile, kind, row).status_code, 302)
            # Q5: the uploader too — deleting it was the decision it should not be read.
            for profile in (self.uploader, self.pm, self.ceo, self.se):
                with self.subTest(kind=kind, role=profile.role, user=profile.user.username):
                    self.assertEqual(self.open(profile, kind, row).status_code, 404)

    def test_every_file_of_a_deleted_site_is_treated_as_deleted(self):
        Project.objects.filter(pk=self.site.pk).update(is_deleted=True)
        for kind, row, _path in self.kinds():
            with self.subTest(kind=kind):
                self.assertEqual(self.open(self.admin, kind, row).status_code, 302)
                self.assertEqual(self.open(self.sysadmin, kind, row).status_code, 302)
                self.assertEqual(self.open(self.uploader, kind, row).status_code, 404)
                self.assertEqual(self.open(self.pm, kind, row).status_code, 404)

    def test_inactive_profile_is_refused_even_as_uploader_or_admin(self):
        for profile in (self.uploader, self.admin):
            profile.is_active = False
            profile.save(update_fields=['is_active'])
            with self.subTest(user=profile.user.username):
                self.assertEqual(self.open(profile, 'task', self.attach).status_code, 404)
        self.assertFalse(self.opened_rows().exists())

    def test_inactive_login_never_reaches_a_signed_link(self):
        self.se.user.is_active = False
        self.se.user.save(update_fields=['is_active'])
        response = self.open(self.se, 'task', self.attach)
        # Django's backend drops an inactive login: the login page, never storage.
        self.assertNotIn('signed.example', response.get('Location', ''))
        self.assertEqual(self.sign_calls(), [])

    def test_one_activity_row_per_open_pointing_at_the_file(self):
        self.open(self.se, 'task', self.attach)
        self.open(self.se, 'task', self.attach)
        self.open(self.se, 'project', self.doc)
        self.open(self.se, 'checklist', self.completion)
        self.open(self.outsider, 'task', self.attach)          # refused: no row
        rows = list(self.opened_rows().order_by('pk').values_list(
            'entity_type', 'entity_id', 'project_id', 'actor_id', 'action'))
        self.assertEqual(rows, [
            ('TaskAttachment', self.attach.pk, self.site.pk, self.se.pk, 'Opened a task file'),
            ('TaskAttachment', self.attach.pk, self.site.pk, self.se.pk, 'Opened a task file'),
            ('ProjectDocument', self.doc.pk, self.site.pk, self.se.pk,
             'Opened a project document'),
            ('ChecklistItemCompletion', self.completion.pk, self.site.pk, self.se.pk,
             'Opened a checklist photo'),
        ])
        # No file name in the line (the timeline shows it to everyone on the site).
        self.assertFalse(self.opened_rows().filter(action__icontains='roof').exists())

    def test_failed_signing_goes_back_to_the_page_and_logs_nothing(self):
        self.bucket_api.create_signed_urls.side_effect = TimeoutError
        response = self.open(self.se, 'task', self.attach)
        self.assertRedirects(response, reverse('task_detail',
                                               args=[self.site.project_id, self.task.pk]),
                             fetch_redirect_response=False)
        response = self.open(self.uploader, 'project', self.doc)   # cannot see the site
        self.assertRedirects(response, reverse('my_documents'), fetch_redirect_response=False)
        self.assertFalse(self.opened_rows().exists())

    def test_a_per_item_error_is_a_failed_signing_too(self):
        self.bucket_api.create_signed_urls.side_effect = lambda paths, exp: [
            {'path': p, 'signedURL': None, 'error': 'Object not found'} for p in paths]
        response = self.open(self.se, 'project', self.doc)
        self.assertRedirects(response, reverse('project_overview', args=[self.site.project_id]),
                             fetch_redirect_response=False)
        self.assertFalse(self.opened_rows().exists())

    def test_unknown_kind_and_photoless_answer_are_404(self):
        self.assertEqual(self.open(self.admin, 'order', self.attach).status_code, 404)
        bare = ChecklistItemCompletion.objects.create(task=self.empty_task, is_checked=True,
                                                      answer='yes')
        self.assertEqual(self.open(self.admin, 'checklist', bare).status_code, 404)

    def test_same_origin_framing_for_the_documents_preview(self):
        response = self.open(self.se, 'project', self.doc)
        self.assertEqual(response['X-Frame-Options'], 'SAMEORIGIN')


class PageTests(FileFixture):

    def page(self, profile, url_name, *args):
        response = self.client_for(profile).get(reverse(url_name, args=args))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def assert_no_public_link(self, html):
        self.assertNotIn('/object/public/', html)

    def test_task_page_draws_signed_photos_and_links_the_open_view(self):
        html = self.page(self.se, 'task_detail', self.site.project_id, self.task.pk)
        self.assert_no_public_link(html)
        self.assertIn(f'src="{_signed(self.attach.supabase_path, INLINE_LINK_SECONDS)}"', html)
        for row in (self.attach, self.pdf_attach):
            self.assertIn(f'href="{reverse("file_open", args=["task", row.pk])}"', html)
        # One call for the page: the photo attachment and nothing else (the PDF is a link).
        self.assertEqual(self.sign_calls(), [mock.call([self.attach.supabase_path],
                                                       INLINE_LINK_SECONDS)])

    def test_project_page_documents_tab(self):
        html = self.page(self.pm, 'project_overview', self.site.project_id)
        self.assert_no_public_link(html)
        inline = _signed(self.photo_doc.supabase_path, INLINE_LINK_SECONDS)
        self.assertIn(f'src="{inline}"', html)
        doc_open = reverse('file_open', args=['project', self.doc.pk])
        photo_open = reverse('file_open', args=['project', self.photo_doc.pk])
        # previewFile: the PDF previews through the open view; the photo through its
        # inline link; both carry the open view as the fallback.
        self.assertIn(f"previewFile('{doc_open}','single line diagram.pdf','Document',"
                      f"'{doc_open}')", html.replace('\\u002D', '-').replace('\\u002F', '/'))
        self.assertIn(photo_open, html.replace('\\u002F', '/'))
        self.assertEqual(self.sign_calls(), [mock.call([self.photo_doc.supabase_path],
                                                       INLINE_LINK_SECONDS)])

    def test_my_documents_links_the_open_view_and_signs_nothing(self):
        html = self.page(self.uploader, 'my_documents')
        self.assert_no_public_link(html)
        for kind, row in (('task', self.attach), ('task', self.pdf_attach),
                          ('project', self.doc), ('project', self.photo_doc)):
            self.assertIn(f'href="{reverse("file_open", args=[kind, row.pk])}"', html)
        self.assertEqual(self.sign_calls(), [])

    def test_attachment_fragment_signs_its_own_photos(self):
        second = _attachment(self.task, self.se, 'second.jpg')
        url = reverse('delete_task_attachment',
                      args=[self.site.project_id, self.task.pk, self.pdf_attach.pk])
        # Admin: the delete view allows the uploader or Admin, and the uploader has left.
        response = self.client_for(self.admin).post(url, HTTP_HX_REQUEST='true')
        html = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assert_no_public_link(html)
        for row in (self.attach, second):
            self.assertIn(f'src="{_signed(row.supabase_path, INLINE_LINK_SECONDS)}"', html)
            self.assertIn(reverse('file_open', args=['task', row.pk]), html)
        self.assertEqual(len(self.sign_calls()), 1)
        self.assertCountEqual(self.sign_calls()[0].args[0],
                              [self.attach.supabase_path, second.supabase_path])

    def test_signing_failure_shows_couldnt_load_and_never_the_public_link(self):
        self.bucket_api.create_signed_urls.side_effect = TimeoutError
        html = self.page(self.se, 'task_detail', self.site.project_id, self.task.pk)
        self.assert_no_public_link(html)
        self.assertIn("Couldn't load — <a href=\""
                      f"{reverse('file_open', args=['task', self.attach.pk])}\"", html)
        html = self.page(self.pm, 'project_overview', self.site.project_id)
        self.assert_no_public_link(html)
        self.assertIn("Couldn't load — <a href=\""
                      f"{reverse('file_open', args=['project', self.photo_doc.pk])}\"", html)

    def test_failures_are_not_cached(self):
        self.bucket_api.create_signed_urls.side_effect = TimeoutError
        self.page(self.se, 'task_detail', self.site.project_id, self.task.pk)
        self.bucket_api.create_signed_urls.side_effect = _fake_create_signed_urls
        html = self.page(self.se, 'task_detail', self.site.project_id, self.task.pk)
        self.assertIn(_signed(self.attach.supabase_path, INLINE_LINK_SECONDS), html)
        self.assertEqual(len(self.sign_calls()), 2)


class BatchTests(FileFixture):

    def render_task(self, task):
        response = self.client_for(self.se).get(
            reverse('task_detail', args=[self.site.project_id, task.pk]))
        self.assertEqual(response.status_code, 200)
        return response

    def test_67_photos_are_signed_in_exactly_one_call(self):
        busy = Task.objects.create(phase=self.task.phase, task_name='Busy', task_order=3,
                                   assigned_role=Task.SITE_ENGINEER, assigned_to=self.se)
        rows = [_attachment(busy, self.se, f'photo {n:02d}.jpg') for n in range(67)]
        html = self.render_task(busy).content.decode()
        self.assertEqual(len(self.sign_calls()), 1)
        paths, expires = self.sign_calls()[0].args
        self.assertEqual(sorted(paths), sorted(r.supabase_path for r in rows))
        self.assertEqual(expires, INLINE_LINK_SECONDS)
        self.assertEqual(html.count('src="https://signed.example/'), 67)

    def test_a_page_with_no_photo_makes_no_call(self):
        self.render_task(self.empty_task)
        self.assertEqual(self.sign_calls(), [])

    def test_a_second_render_inside_the_cache_life_makes_no_call(self):
        first = self.render_task(self.task).content.decode()
        second = self.render_task(self.task).content.decode()
        self.assertEqual(len(self.sign_calls()), 1)
        link = _signed(self.attach.supabase_path, INLINE_LINK_SECONDS)
        self.assertIn(link, first)
        self.assertIn(link, second)

    def test_empty_list_makes_no_call(self):
        self.assertEqual(sign_paths([], 60), {})
        self.assertEqual(sign_paths(['', ''], 60), {})
        self.assertEqual(self.sign_calls(), [])

    def test_paths_with_spaces_and_non_ascii_go_to_storage_raw(self):
        paths = ['tasks/1/roof photo é 1.jpg', 'documents/X/site photo ü.jpg',
                 'checklist-photos/X/1/2/uuid_ತೆರಿಗೆ.jpg']
        links = sign_paths(paths, 60)
        self.assertEqual(self.sign_calls(), [mock.call(paths, 60)])   # exactly as stored
        self.assertEqual(links, {p: _signed(p, 60) for p in paths})

    def test_links_are_matched_by_path_not_position(self):
        self.bucket_api.create_signed_urls.side_effect = lambda paths, exp: list(reversed(
            _fake_create_signed_urls(paths, exp)))
        links = sign_paths(['a.jpg', 'b.jpg'], 60)
        self.assertEqual(links, {'a.jpg': _signed('a.jpg', 60), 'b.jpg': _signed('b.jpg', 60)})

    def test_signing_adds_no_database_query_to_the_four_pages(self):
        pages = [
            (self.se, reverse('task_detail', args=[self.site.project_id, self.task.pk])),
            (self.pm, reverse('project_overview', args=[self.site.project_id])),
            (self.uploader, reverse('my_documents')),
        ]
        for profile, url in pages:
            client = self.client_for(profile)
            client.get(url)   # warm the session, profile and anything cached per process
            with mock.patch('projects.views.inline_links', return_value={}):
                with CaptureQueriesContext(connection) as without_signing:
                    client.get(url)
            caches[SIGNED_LINK_CACHE].clear()
            with CaptureQueriesContext(connection) as with_signing:
                client.get(url)
            with self.subTest(url=url):
                self.assertEqual(len(with_signing), len(without_signing))
        # The fragment that the HTMX upload and delete return, called directly.
        caches[SIGNED_LINK_CACHE].clear()
        from projects import views
        request = mock.Mock(user=self.se.user)
        with mock.patch('projects.views.inline_links', return_value={}), \
                mock.patch('projects.views.render') as render, \
                CaptureQueriesContext(connection) as without_signing:
            views._render_attachments_hx(request, self.site, self.task)
        with mock.patch('projects.views.render'), \
                CaptureQueriesContext(connection) as with_signing:
            views._render_attachments_hx(request, self.site, self.task)
        self.assertEqual(len(with_signing), len(without_signing))
        self.assertTrue(render.called)


class ChecklistPhotoTests(StorageMockMixin, TestCase):
    """The checklist's photo cell, on the full page and in its HTMX re-render, and the
    checklist PDF, which shares the checklist context but never signs."""

    @classmethod
    def setUpTestData(cls):
        _seed_opex()
        cls.pm = _profile('fo_cl_pm', 'PM')
        cls.site = _activate_opex(cls.pm, 'FO Checklist Site')
        cls.task = _task(cls.site, CIVIL)
        cls.checklist = Checklist.objects.create(code='FO-CIVIL', name='Civil Work',
                                                 version_no=1, requires_photo=True)
        cls.items = [ChecklistItem.objects.create(checklist=cls.checklist, label=label,
                                                  order=n)
                     for n, label in enumerate(['Pedestals level', 'Bolts torqued'], start=1)]
        cls.checklist.activate()
        ChecklistTaskLink.objects.create(checklist=cls.checklist,
                                         template_task=cls.task.template_task)
        path = 'checklist-photos/x/pedestal photo ಅ.jpg'
        cls.completion = ChecklistItemCompletion.objects.create(
            item=cls.items[0], task=cls.task, is_checked=True, answer='yes',
            checked_by=cls.pm.user, item_text_snapshot='Pedestals level',
            photo_file_name='pedestal.jpg', photo_url=PUBLIC + path, photo_supabase_path=path)

    def test_task_page_draws_the_checklist_photo_signed(self):
        html = self.client_for(self.pm).get(
            reverse('task_detail', args=[self.site.project_id, self.task.pk])).content.decode()
        self.assertNotIn('/object/public/', html)
        path = self.completion.photo_supabase_path
        self.assertIn(f'src="{_signed(path, INLINE_LINK_SECONDS)}"', html)
        self.assertIn(f'href="{reverse("file_open", args=["checklist", self.completion.pk])}"',
                      html)
        self.assertEqual(self.sign_calls(), [mock.call([path], INLINE_LINK_SECONDS)])

    def test_htmx_answer_re_render_signs_its_own_photos(self):
        url = reverse('checklist_item_complete',
                      args=[self.site.project_id, self.task.pk, self.items[1].pk])
        response = self.client_for(self.pm).post(url, {'answer': 'yes', 'photo': _photo()},
                                                 HTTP_HX_REQUEST='true')
        html = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('/object/public/', html)
        new = ChecklistItemCompletion.objects.get(item=self.items[1], task=self.task)
        self.assertTrue(new.photo_supabase_path)
        for completion in (self.completion, new):
            self.assertIn(_signed(completion.photo_supabase_path, INLINE_LINK_SECONDS), html)
        self.assertEqual(len(self.sign_calls()), 1)

    def test_checklist_pdf_download_never_signs(self):
        response = self.client_for(self.pm).get(
            reverse('task_checklist_pdf', args=[self.site.project_id, self.task.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.sign_calls(), [])


class AdminTests(FileFixture):

    def setUp(self):
        super().setUp()
        self.superuser = User.objects.create_superuser('fo_root', 'root@example.invalid', 'x')
        # The admin is gated on UserProfile.role == 'Admin' (see tests_admin_smoke).
        self.superuser.profile.role = 'Admin'
        self.superuser.profile.save(update_fields=['role'])
        self.admin_client = Client(SERVER_NAME='localhost')
        self.admin_client.force_login(self.superuser)

    def test_project_admin_documents_inline_links_the_open_view(self):
        html = self.admin_client.get(reverse('admin:projects_project_change',
                                             args=[self.site.pk])).content.decode()
        self.assertIn(reverse('file_open', args=['project', self.doc.pk]), html)
        self.assertNotIn(self.doc.file_url, html)

    def test_checklist_completion_photo_fields_are_read_only_with_an_open_link(self):
        url = reverse('admin:projects_checklistitemcompletion_change',
                      args=[self.completion.pk])
        html = self.admin_client.get(url).content.decode()
        self.assertIn(reverse('file_open', args=['checklist', self.completion.pk]), html)
        self.assertNotIn('name="photo_url"', html)
        self.assertNotIn('name="photo_supabase_path"', html)
