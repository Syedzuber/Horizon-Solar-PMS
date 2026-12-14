"""GR-B1b — the CEO and System Admin read delivery challans, read only, as Finance does.

Ruling C1 added 'CEO' and 'System Admin' to DC_DETAIL_ROLES and READ_ONLY_DC_ROLES, so the
"Open receipt and photos" links on Goods received and Finance work open for them.

WHAT IS PINNED
--------------
  * C1: both open the challan page (200) and see its receipts, the live challan and
    receipt documents and the live damage photos; they open a receipt document, a
    challan document and a live damage photo, each open logged under their own name.
  * C1: only while both the login and the profile are active — a deactivated profile
    gets 403 on the page and 404 on a document; a deactivated login is sent to sign in.
  * C2: every write view refuses their POST and writes nothing (confirm_grn,
    override_grn, DC edit with an upload, DC create, document withdraw, damage-photo
    withdraw); the page renders no write control and no Raise Issue modal.
  * C3: withdrawn files are not listed for them and open as a 404; they hold neither
    write helper (user_can_manage_dc_documents, user_can_edit_dc).
  * C4: Goods received and Finance work draw the receipt link for them.
  * Design, BD and a PM outside the site are still refused the page.

The fixture is tests_finance_dc_access's FinanceDcBase (a base class with no tests of its
own, so importing it runs nothing twice). Storage is the same mock.

Run with:
    python manage.py test projects.tests_ceo_sysadmin_dc_read --settings=solarpms.test_settings
"""
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from .models import (
    RECEIPT_DOCUMENT_SIGNED_DC, ActivityLog, DCLineDamagePhoto, DeliveryChallan,
    DeliveryChallanAttachment, GoodsReceipt, Issue, UserProfile,
)
from .permissions import (
    user_can_edit_dc, user_can_manage_dc_documents, user_can_open_dc_document,
    user_can_view_delivery_challan, user_has_dc_read_role,
)
from .tests_finance_dc_access import LR_NAME, FinanceDcBase
from .tests_grn_damage import PDF, SIGNED, _profile
from .tests_receipt_attachments import pdf
from .views_goods_received import receipt_href


class CeoSysadminDcBase(FinanceDcBase):

    def readers(self):
        """The two roles GR-B1b admits, as (label, profile) for subTest."""
        return (('CEO', self.ceo), ('System Admin', self.sysadmin))


# ---------------------------------------------------------------------------
# C1 — the helpers
# ---------------------------------------------------------------------------

class HelperTests(CeoSysadminDcBase):

    def test_they_read_but_hold_no_write_helper(self):
        for label, profile in self.readers():
            with self.subTest(role=label):
                self.assertTrue(user_has_dc_read_role(profile.user))
                self.assertTrue(user_can_view_delivery_challan(profile.user, self.site))
                self.assertTrue(user_can_view_delivery_challan(profile.user, self.other))
                self.assertTrue(user_can_open_dc_document(profile.user, self.site))
                self.assertFalse(user_can_manage_dc_documents(profile.user, self.site))
                self.assertFalse(user_can_edit_dc(profile.user, self.site))

    def test_a_deactivated_profile_or_login_reads_nothing(self):
        for role in ('CEO', 'System Admin'):
            for flag in ('profile', 'user'):
                with self.subTest(role=role, deactivated=flag):
                    profile = _profile(f'csd_{role.replace(" ", "_").lower()}_{flag}', role)
                    target = profile if flag == 'profile' else profile.user
                    target.is_active = False
                    target.save(update_fields=['is_active'])
                    self.assertFalse(user_has_dc_read_role(profile.user))
                    self.assertFalse(user_can_view_delivery_challan(profile.user, self.site))
                    self.assertFalse(user_can_open_dc_document(profile.user, self.site))


# ---------------------------------------------------------------------------
# C1 / C2 / C3 — the page
# ---------------------------------------------------------------------------

class PageTests(CeoSysadminDcBase):

    def test_they_open_the_page_and_see_receipts_documents_and_live_photos(self):
        for label, profile in self.readers():
            with self.subTest(role=label):
                response = self.page_for(profile)
                self.assertEqual(response.status_code, 200)
                page = response.content.decode()
                self.assertIn('id="dc-receipts"', page)
                self.assertIn(self.receipt.number, page)
                for document in (self.signed_copy, self.challan_live):
                    self.assertIn(document.original_name, page)
                    self.assertIn(self.url('delivery_challan_attachment_open', document.pk),
                                  page)
                self.assertIn('live.jpg', page)
                self.assertIn(self.url('dc_damage_photo_open', self.live_photo.pk), page)

    def test_withdrawn_files_are_not_listed_for_them(self):
        for label, profile in self.readers():
            with self.subTest(role=label):
                page = self.page_for(profile).content.decode()
                for document in (self.lr, self.challan_gone):
                    self.assertNotIn(document.original_name, page)
                    self.assertNotIn(self.url('delivery_challan_attachment_open',
                                              document.pk), page)
                self.assertNotIn('gone.jpg', page)
                self.assertNotIn(self.url('dc_damage_photo_open', self.gone_photo.pk), page)
        # SCM still sees all three: the hiding is the role's, not the fixture's.
        scm_page = self.page_for(self.scm).content.decode()
        for name in (LR_NAME, 'priced-dc.pdf', 'gone.jpg'):
            self.assertIn(name, scm_page)

    def test_they_are_shown_no_write_control(self):
        write_urls = [
            self.url('confirm_grn'), self.url('override_grn'),
            self.url('delivery_challan_edit'), self.url('create_delivery_issue'),
            self.url('delivery_challan_attachment_withdraw', self.signed_copy.pk),
            self.url('delivery_challan_attachment_withdraw', self.challan_live.pk),
            self.url('dc_damage_photo_withdraw', self.live_photo.pk),
        ]
        # Markup, not words: the page's CSS comments name "the SCM Edit GRN modal".
        markers = ('>Edit DC<', '#editGrnModal', 'id="editGrnModal"', '#raiseDcIssueModal',
                   'id="raiseDcIssueModal"', '>Withdraw<', 'name="withdrawn_reason"',
                   'type="file"', 'name="received_qty_', 'name="receipt_doc_1"',
                   'name="damage_photos_')
        for label, profile in self.readers():
            page = self.page_for(profile).content.decode()
            for needle in write_urls + list(markers):
                with self.subTest(role=label, needle=needle):
                    self.assertNotIn(needle, page)

    def test_a_deactivated_profile_gets_403_and_a_document_404(self):
        for label, profile in self.readers():
            with self.subTest(role=label):
                UserProfile.objects.filter(pk=profile.pk).update(is_active=False)
                self.assertEqual(self.page_for(profile).status_code, 403)
                self.assertEqual(self.open_document(profile, self.signed_copy).status_code,
                                 404)
        self.assertFalse(ActivityLog.objects.filter(action_code='dc_document_opened').exists())

    def test_a_deactivated_login_is_sent_to_sign_in(self):
        for label, profile in self.readers():
            with self.subTest(role=label):
                user = profile.user
                user.is_active = False
                user.save(update_fields=['is_active'])
                response = self.page_for(profile)
                self.assertEqual(response.status_code, 302)
                self.assertIn('login', response['Location'])

    def test_design_bd_and_a_pm_outside_the_site_are_still_refused(self):
        for profile in (self.design, self.bd):
            with self.subTest(role=profile.role):
                self.assertEqual(self.page_for(profile).status_code, 403)
        # A PM passes the role half and fails the site half: the site pages' 404.
        outsider = _profile('csd_pm_outside', 'PM')
        self.assertEqual(self.page_for(outsider).status_code, 404)


# ---------------------------------------------------------------------------
# C1 / C3 — opening files, each open logged
# ---------------------------------------------------------------------------

class OpensFilesTests(CeoSysadminDcBase):

    def assert_open_logged(self, profile, code, entity_type, pk):
        row = ActivityLog.objects.get(action_code=code, actor=profile)
        self.assertEqual((row.project, row.entity_type, row.entity_id),
                         (self.site, entity_type, pk))

    def test_they_open_a_receipt_document_and_the_open_is_logged(self):
        for label, profile in self.readers():
            with self.subTest(role=label):
                response = self.open_document(profile, self.signed_copy)
                self.assertRedirects(response, SIGNED, fetch_redirect_response=False)
                self.assert_open_logged(profile, 'dc_document_opened',
                                        'DeliveryChallanAttachment', self.signed_copy.pk)

    def test_they_open_a_challan_document_and_the_open_is_logged(self):
        for label, profile in self.readers():
            with self.subTest(role=label):
                response = self.open_document(profile, self.challan_live)
                self.assertRedirects(response, SIGNED, fetch_redirect_response=False)
                self.assert_open_logged(profile, 'dc_document_opened',
                                        'DeliveryChallanAttachment', self.challan_live.pk)

    def test_they_open_a_live_damage_photo_and_the_open_is_logged(self):
        for label, profile in self.readers():
            with self.subTest(role=label):
                response = self.open_photo(profile, self.live_photo)
                self.assertRedirects(response, SIGNED, fetch_redirect_response=False)
                self.assert_open_logged(profile, 'dc_damage_photo_opened',
                                        'DCLineDamagePhoto', self.live_photo.pk)

    def test_withdrawn_files_are_a_404_and_log_nothing(self):
        for label, profile in self.readers():
            for document in (self.lr, self.challan_gone):
                with self.subTest(role=label, document=document.original_name):
                    self.assertEqual(self.open_document(profile, document).status_code, 404)
            with self.subTest(role=label, photo='gone.jpg'):
                self.assertEqual(self.open_photo(profile, self.gone_photo).status_code, 404)
        self.assertFalse(ActivityLog.objects.filter(
            action_code__in=('dc_document_opened', 'dc_damage_photo_opened')).exists())
        self.bucket_api.create_signed_url.assert_not_called()


# ---------------------------------------------------------------------------
# C2 — every write view refuses them
# ---------------------------------------------------------------------------

class WritesRefusedTests(CeoSysadminDcBase):

    def snapshot(self):
        """Everything a write on this challan could change, in comparable form."""
        self.panels.refresh_from_db()
        self.dc.refresh_from_db()
        return {
            'receipts': list(GoodsReceipt.objects.values_list('pk', flat=True)),
            'line': (self.panels.received_quantity, self.panels.damaged_quantity,
                     self.panels.grn_confirmed_by_id, self.panels.grn_notes),
            'challan': (self.dc.dc_number, self.dc.status, self.dc.notes),
            'challans': DeliveryChallan.objects.count(),
            'attachments': list(DeliveryChallanAttachment.objects
                                .values_list('pk', 'withdrawn_at')),
            'photos': list(DCLineDamagePhoto.objects.values_list('pk', 'withdrawn_at')),
            'revisions': self.dc.revisions.count(),
            'issues': Issue.objects.count(),
        }

    def cases(self):
        """Each write view with a POST that would write if the gate let it through."""
        def upload(name):
            return SimpleUploadedFile(name, PDF, content_type='application/pdf')
        return {
            'confirm_grn': (self.url('confirm_grn'),
                            self.payload({self.inverter: ('2', '0', [])},
                                         [(RECEIPT_DOCUMENT_SIGNED_DC, pdf('c1.pdf'))])),
            'override_grn': (self.url('override_grn'),
                             self.payload({self.inverter: ('2', '0', [])},
                                          reason='A reader should never get here')),
            'delivery_challan_edit (with a document upload)': (
                self.url('delivery_challan_edit'),
                {'dc_number': 'CEO-EDIT', 'reason': 'A reader should never get here',
                 'challan_documents': upload('e.pdf'), 'no_prices_confirmed': '1'}),
            'create_delivery_challan (with a document upload)': (
                reverse('create_delivery_challan', args=[self.site.project_id]),
                {'dc_number': 'CEO-NEW', 'dc_date': '2026-12-14',
                 'challan_documents': upload('n.pdf'), 'no_prices_confirmed': '1'}),
            'delivery_challan_attachment_withdraw (receipt document)': (
                self.url('delivery_challan_attachment_withdraw', self.signed_copy.pk),
                {'withdrawn_reason': 'A reader should never get here'}),
            'delivery_challan_attachment_withdraw (challan document)': (
                self.url('delivery_challan_attachment_withdraw', self.challan_live.pk),
                {'withdrawn_reason': 'A reader should never get here'}),
            'dc_damage_photo_withdraw': (
                self.url('dc_damage_photo_withdraw', self.live_photo.pk),
                {'withdrawn_reason': 'A reader should never get here'}),
        }

    def test_every_write_view_refuses_them_and_writes_nothing(self):
        before = self.snapshot()
        for label, profile in self.readers():
            for name, (url, data) in self.cases().items():
                with self.subTest(role=label, view=name):
                    self.login(profile)
                    with self.captureOnCommitCallbacks(execute=True):
                        response = self.client.post(url, data)
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(self.snapshot(), before, 'nothing written')
            # The site's feed, not the actor's: force_login itself logs a user_login row.
            self.assertFalse(ActivityLog.objects.filter(project=self.site,
                                                        actor=profile).exists())
        self.assertEqual(self.uploads(), [], 'nothing uploaded')

    def test_they_cannot_open_the_dc_edit_form(self):
        for label, profile in self.readers():
            with self.subTest(role=label):
                self.login(profile)
                self.assertEqual(self.client.get(self.url('delivery_challan_edit')).status_code,
                                 403)


# ---------------------------------------------------------------------------
# C4 — the receipt links on Goods received and Finance work
# ---------------------------------------------------------------------------

class ReceiptLinkTests(CeoSysadminDcBase):

    def test_goods_received_and_finance_work_draw_the_link(self):
        href = receipt_href(self.dc, self.receipt)
        pages = {
            'goods_received': reverse('goods_received') + f'?tab={self.site.project_type}',
            'finance_work': reverse('finance_work'),
        }
        for label, profile in self.readers():
            self.login(profile)
            for name, url in pages.items():
                with self.subTest(role=label, page=name):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 200)
                    self.assertContains(response, f'href="{href}"')
                    self.assertContains(response, 'Open receipt and photos')
