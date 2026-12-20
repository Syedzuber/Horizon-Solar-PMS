"""
STOR-S1 (20 Dec 2026): the Django admin shows no public file link and no editable stored
file location for the five stored-file kinds — task files, project documents, checklist
photos, order documents and approval attachments — before the `Horizon-PMS` bucket stops
being Public.

WHY A READ-ONLY FIELD WAS NOT ENOUGH:
  Django 6's `display_for_field` draws a read-only URLField as a clickable <a href>. So the
  checklist completion admin, which STOR-B1a made read-only, still handed out the stored
  public `photo_url`. STOR-S1 leaves that field off the page (`exclude`); the photo opens
  only through PMS's own open view (files/checklist/<pk>/).

WHAT IS PINNED HERE:
  * pages: the checklist completion change page and list, the Project page (its document
    inline) and the approval attachment change page and list carry no `/object/public/`
    link, no stored public URL and no input for any stored-location field; the checklist
    and project pages link the open view;
  * the checklist page still SHOWS the photo's path, as plain text;
  * registry guard: TaskAttachment and VendorOrderDocument have no admin and appear in no
    inline; for every admin or inline that does serve one of the five kinds, no stored-
    location field is editable and no URLField is drawn. The guard reads
    `admin.site._registry`, so an admin or inline added in a later session is covered
    without anyone remembering this file.

Storage is never reached: the fixtures come from tests_file_open / tests_file_open_orders,
whose StorageMockMixin patches the one storage entry point.

Run with:
    python manage.py test projects.tests_admin_files --settings=solarpms.test_settings
"""
import re

from django.contrib import admin
from django.contrib.auth.models import User
from django.db import models
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse

from .models import (
    ApprovalAttachment, ChecklistItemCompletion, ProjectDocument, TaskAttachment,
    VendorOrderDocument,
)
from .tests_file_open import FileFixture
from .tests_file_open_orders import ApprovalFileFixture

PUBLIC_MARK = '/object/public/'

# Every column that says where a stored file lives, across the five kinds. None of them
# may be an input in the admin: each is written only together with the upload, and a hand
# edit points the row at another object (or none).
LOCATION_FIELDS = ('file_url', 'photo_url', 'supabase_path', 'photo_supabase_path',
                   'thumb_path', 'photo_file_name', 'bucket', 'path')

FILE_MODELS = (TaskAttachment, ProjectDocument, ChecklistItemCompletion,
               VendorOrderDocument, ApprovalAttachment)


def _superuser(username):
    user = User.objects.create_superuser(username, f'{username}@example.invalid', 'x')
    # The admin is gated on UserProfile.role == 'Admin' (see tests_admin_smoke).
    user.profile.role = 'Admin'
    user.profile.save(update_fields=['role'])
    return user


def _admin_client(user):
    client = Client(SERVER_NAME='localhost')    # ALLOWED_HOSTS has no 'testserver'
    client.force_login(user)
    return client


class _PageAsserts:

    def get_page(self, url):
        response = self.admin_client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def assert_no_location_inputs(self, html):
        # An inline prefixes its inputs ("documents-0-file_url"), so match the field name
        # at the end of the input's name.
        for field in LOCATION_FIELDS:
            with self.subTest(field=field):
                self.assertIsNone(re.search(rf'name="(?:[\w-]+-)?{field}"', html), field)

    def assert_no_public_link(self, html, *stored_urls):
        self.assertNotIn(PUBLIC_MARK, html)
        for url in stored_urls:
            self.assertNotIn(url, html)


class ChecklistAndDocumentAdminTests(_PageAsserts, FileFixture):

    def setUp(self):
        super().setUp()
        self.admin_client = _admin_client(_superuser('s1_root'))
        self.completion.thumb_path = 'checklist-photos/FO-SITE/bolt photo_thumb.jpg'
        self.completion.save(update_fields=['thumb_path'])

    def test_checklist_completion_page_has_no_public_link_and_no_location_inputs(self):
        html = self.get_page(reverse('admin:projects_checklistitemcompletion_change',
                                     args=[self.completion.pk]))
        self.assert_no_public_link(html, self.completion.photo_url)
        self.assert_no_location_inputs(html)
        self.assertIn(reverse('file_open', args=['checklist', self.completion.pk]), html)

    def test_checklist_completion_page_still_shows_the_path_and_thumbnail_as_text(self):
        html = self.get_page(reverse('admin:projects_checklistitemcompletion_change',
                                     args=[self.completion.pk]))
        self.assertIn(self.completion.photo_supabase_path, html)
        self.assertIn(self.completion.thumb_path, html)
        self.assertIn(self.completion.photo_file_name, html)

    def test_checklist_completion_list_has_no_public_link(self):
        html = self.get_page(reverse('admin:projects_checklistitemcompletion_changelist'))
        self.assert_no_public_link(html, self.completion.photo_url)

    def test_project_page_document_inline_has_no_public_link_and_no_location_inputs(self):
        self.doc.thumb_path = 'documents/FO-SITE/single line diagram_thumb.jpg'
        self.doc.save(update_fields=['thumb_path'])
        html = self.get_page(reverse('admin:projects_project_change', args=[self.site.pk]))
        self.assert_no_public_link(html, self.doc.file_url, self.photo_doc.file_url)
        self.assert_no_location_inputs(html)
        self.assertIn(reverse('file_open', args=['project', self.doc.pk]), html)


class ApprovalAttachmentAdminTests(_PageAsserts, ApprovalFileFixture):

    def setUp(self):
        super().setUp()
        self.admin_client = _admin_client(_superuser('s1_root_approval'))

    def test_change_page_has_no_public_link_and_no_location_inputs(self):
        html = self.get_page(reverse('admin:projects_approvalattachment_change',
                                     args=[self.photo.pk]))
        self.assert_no_public_link(html)
        self.assert_no_location_inputs(html)
        # bucket and path stay visible, as plain read-only text.
        self.assertIn(self.photo.path, html)

    def test_list_has_no_public_link(self):
        html = self.get_page(reverse('admin:projects_approvalattachment_changelist'))
        self.assert_no_public_link(html)


class FileKindRegistryGuardTests(TestCase):
    """Reads the live registry, never a copied list of admins."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = _superuser('s1_registry')

    def _request(self):
        request = RequestFactory().get('/')
        request.user = self.superuser
        return request

    def _serving(self, model):
        """(label, admin-or-inline instance) for every admin and inline that renders
        `model` — a registered ModelAdmin for it, and any inline on any registered admin."""
        found = []
        for parent_model, model_admin in admin.site._registry.items():
            if parent_model is model:
                found.append((type(model_admin).__name__, model_admin))
            for inline_class in model_admin.inlines:
                if inline_class.model is model:
                    found.append((f'{type(model_admin).__name__}>{inline_class.__name__}',
                                  inline_class(parent_model, admin.site)))
        return found

    def test_task_attachments_and_order_documents_have_no_admin_and_no_inline(self):
        for model in (TaskAttachment, VendorOrderDocument):
            with self.subTest(model=model.__name__):
                self.assertEqual(self._serving(model), [])

    def test_no_admin_for_a_file_kind_edits_a_location_or_draws_a_url_field(self):
        request = self._request()
        for model in FILE_MODELS:
            url_fields = {f.name for f in model._meta.fields
                          if isinstance(f, (models.URLField, models.FileField))}
            for label, model_admin in self._serving(model):
                with self.subTest(admin=label):
                    shown = set(model_admin.get_fields(request))
                    editable = shown - set(model_admin.get_readonly_fields(request))
                    self.assertEqual(editable & set(LOCATION_FIELDS), set())
                    # Read-only is not enough for a URL: Django draws it as a link.
                    self.assertEqual(shown & url_fields, set())
                    list_display = set(getattr(model_admin, 'list_display', ()) or ())
                    self.assertEqual(list_display & url_fields, set())
