"""
STOR-B1b (19 Dec 2026): vendor-order documents (PO, PI, invoice) and approval attachments
(round files, proxy evidence, contractor-bill and Site Engineer photos) open through
PMS's open view — a permission check, one activity row and a 300 s signed link — instead
of a permanent public storage link.

WHAT IS PINNED HERE:
  * order files: an order reader (SCM, the site's PM) gets a 302 to a link signed for
    300 s in the ROW's bucket (D4); a payments-queue reader outside the order's audience
    opens a file of an order WITH a payment request (ST6) and is refused one of an order
    with none (Q1); an outsider and an inactive profile get the order page's plain 403;
    an inactive login is sent to log in;
  * approval files: every reader of the request — the bill's Site Engineer included,
    since the page lists every file to every reader — gets a 302; an outsider, Finance on
    a bill nobody asked it to pay, and an inactive profile get the approval page's 403;
  * one `file_opened` row per open, none on a refusal or a failed signing; filed under
    the order's anchor site (none for a site-less order), the bill's site, and no site
    for a material request (Q4);
  * a failed signing goes back to the order page (or the queue for a queue-only reader)
    or the approval page, with a message — never to a public link;
  * pages (order page, payments queue, material and bill approval pages): no
    `/object/public/` link, every file links the open view, NO storage call (Q5: no
    inline photos on these pages), and the query count is what it was with the old
    public links, with 1 file and with 10;
  * the link helper picks the kind from the row's model and refuses anything else (Q6).

Storage is never reached: projects.supabase_storage.get_supabase_client is patched by
StorageMockMixin (tests_file_open), which records every signing call.

Run with:
    python manage.py test projects.tests_file_open_orders --settings=solarpms.test_settings
"""
from contextlib import ExitStack, contextmanager
from unittest import mock
from urllib.parse import quote

from django.contrib.messages import get_messages
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .models import (
    ActivityLog, ApprovalAttachment, TaskAttachment, VendorOrderDocument,
)
from .supabase_storage import OPEN_LINK_SECONDS, vendor_order_document_url
from .tests_contractor_bill_screens import ScreenFixture
from .tests_file_open import StorageMockMixin, _signed
from .tests_payment_approval import _approver
from .tests_payment_queue import _make_order, _make_payment
from .tests_vendor_order_raise import RaiseFixture, _profile

ORDER_BUCKET = 'order-bucket'
APPROVAL_BUCKET = 'approval-bucket'

# The modules that call vendor_order_document_url(): the order page, the payments queue
# and the approval page.
_LINK_CALLERS = ('projects.order_views', 'projects.payment_views', 'projects.approval_views')


def _old_public_url(doc):
    """The link the pages drew before STOR-B1b, rebuilt here so a page's query count can
    be compared with what it cost then."""
    return (f'https://old.example/storage/v1/object/public/'
            f'{doc.bucket}/{quote(doc.path, safe="/")}')


@contextmanager
def _old_links():
    with ExitStack() as stack:
        for module in _LINK_CALLERS:
            stack.enter_context(mock.patch(f'{module}.vendor_order_document_url',
                                           _old_public_url))
        yield


def _open_url(kind, row):
    return reverse('file_open', args=[kind, row.pk])


class _OpenAsserts:
    """Shared checks for both fixtures (each brings StorageMockMixin)."""

    def assert_opened(self, response, path, bucket):
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], _signed(path, OPEN_LINK_SECONDS))
        self.storage.storage.from_.assert_called_with(bucket)        # D4: the row's bucket
        self.assertEqual(self.sign_calls()[-1].args, ([path], OPEN_LINK_SECONDS))

    def opened_rows(self):
        return ActivityLog.objects.filter(action_code='file_opened')

    def page(self, client, url, params=None):
        """(response, query count) of a second render: the first warms the session."""
        client.get(url, params or {})
        with CaptureQueriesContext(connection) as ctx:
            response = client.get(url, params or {})
        return response, len(ctx.captured_queries)

    def assert_page_links_the_open_view(self, response, kind, rows):
        body = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('/object/public/', body)
        for row in rows:
            self.assertIn(f'href="{_open_url(kind, row)}"', body)

    def assert_counts_unchanged(self, client, url, add_files, params=None):
        """Query count with 1 file and with 10, new links against the old public ones;
        all four equal, and no storage call on any render."""
        add_files(1)
        _, one_now = self.page(client, url, params)
        with _old_links():
            _, one_then = self.page(client, url, params)
        add_files(9)
        _, ten_now = self.page(client, url, params)
        with _old_links():
            _, ten_then = self.page(client, url, params)
        print(f'\n[STOR-B1b queries] {url}: 1 file {one_then}->{one_now}, '
              f'10 files {ten_then}->{ten_now}')
        self.assertEqual((one_now, ten_now, ten_then), (one_then, one_then, one_then))
        self.assertEqual(self.sign_calls(), [])


# ===========================================================================
# Order documents
# ===========================================================================

class OrderFileFixture(_OpenAsserts, StorageMockMixin, RaiseFixture):
    """RaiseFixture's people and sites: `pm` manages `project`, `pm_b` manages
    `other_project`. Plus a CEO, and a PM who holds the payment-approver flag — the one
    kind of queue reader who is not already an order reader."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.ceo = _profile('sb_ceo', 'CEO')
        cls.flag_pm = _approver('sb_flag_pm', role='PM')   # a flag left on after a role change

    def setUp(self):
        super().setUp()
        self.order = _make_order(self, 'Residential', site=self.project, po='PO-SB-1')
        self.payment = _make_payment(self, self.order)
        self.unpaid = _make_order(self, 'Residential', site=self.project, po='PO-SB-2')
        self.siteless = _make_order(self, 'CAPEX', po='PO-SB-3')
        _make_payment(self, self.siteless)
        self.doc = self.document(self.order, 'PO SB 1.pdf')
        self.unpaid_doc = self.document(self.unpaid, 'PO SB 2.pdf')
        self.siteless_doc = self.document(self.siteless, 'PO SB 3.pdf')

    def document(self, order, name, doc_type='po'):
        return VendorOrderDocument.objects.create(
            order=order, doc_type=doc_type, file_name=name, bucket=ORDER_BUCKET,
            path=f'vendor-orders/u/{name}', file_size_kb=10, uploaded_by=self.scm)

    def open(self, profile, doc):
        return self.client_for(profile).get(_open_url('order', doc))


class OrderFileOpenTests(OrderFileFixture):

    def test_scm_opens_with_a_300_second_link_in_the_rows_bucket(self):
        self.assert_opened(self.open(self.scm, self.doc), self.doc.path, ORDER_BUCKET)

    def test_the_sites_pm_opens_it(self):
        self.assert_opened(self.open(self.pm, self.doc), self.doc.path, ORDER_BUCKET)

    def test_a_queue_reader_opens_a_file_of_an_order_on_the_queue(self):
        # ST6: the flag holder reads no order (not a money role, manages no site) but
        # keeps the files the queue shows them.
        self.assert_opened(self.open(self.flag_pm, self.doc), self.doc.path, ORDER_BUCKET)

    def test_a_queue_reader_is_refused_a_file_of_an_order_never_on_the_queue(self):
        # Q1: no payment request, so the queue never listed this order's files.
        response = self.open(self.flag_pm, self.unpaid_doc)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.sign_calls(), [])

    def test_an_outsider_gets_the_order_pages_plain_403(self):
        for profile in (self.pm_b, self.se):
            with self.subTest(role=profile.user.username):
                response = self.open(profile, self.doc)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.content, b'')
        self.assertEqual(self.sign_calls(), [])
        self.assertFalse(self.opened_rows().exists())

    def test_an_inactive_profile_is_refused(self):
        self.scm.is_active = False
        self.scm.save(update_fields=['is_active'])
        self.assertEqual(self.open(self.scm, self.doc).status_code, 403)
        self.assertEqual(self.sign_calls(), [])

    def test_an_inactive_login_is_sent_to_log_in(self):
        client = self.client_for(self.scm)
        self.scm.user.is_active = False
        self.scm.user.save(update_fields=['is_active'])
        response = client.get(_open_url('order', self.doc))
        self.assertEqual((response.status_code, response['Location']), (302, '/login/'))
        self.assertEqual(self.sign_calls(), [])

    def test_a_missing_id_is_a_404(self):
        response = self.client_for(self.scm).get(reverse('file_open', args=['order', 999999]))
        self.assertEqual(response.status_code, 404)

    def test_an_unknown_kind_is_still_a_404(self):
        # tests_file_open used 'order' as its unknown kind; it is a real kind now, so the
        # unknown-kind refusal is pinned here with a kind that does not exist.
        response = self.client_for(self.admin).get(
            reverse('file_open', args=['invoice', self.doc.pk]))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.sign_calls(), [])

    def test_each_open_writes_one_row_under_the_orders_anchor_site(self):
        self.open(self.scm, self.doc)
        self.open(self.scm, self.doc)
        self.open(self.pm_b, self.doc)                    # refused: no row
        rows = list(self.opened_rows())
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual((row.project_id, row.actor_id, row.entity_type, row.entity_id,
                              row.action),
                             (self.project.pk, self.scm.pk, 'VendorOrderDocument',
                              self.doc.pk, 'Opened an order document'))
            self.assertNotIn(self.doc.file_name, row.action)

    def test_a_site_less_orders_open_is_logged_with_no_site(self):
        self.assert_opened(self.open(self.scm, self.siteless_doc), self.siteless_doc.path,
                           ORDER_BUCKET)
        row = self.opened_rows().get()
        self.assertIsNone(row.project_id)
        self.assertEqual(row.entity_id, self.siteless_doc.pk)

    def test_a_failed_signing_goes_back_to_the_order_page_and_logs_nothing(self):
        self.bucket_api.create_signed_urls.side_effect = RuntimeError('storage down')
        response = self.open(self.scm, self.doc)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'],
                         reverse('vendor_order_detail', args=[self.order.pk]))
        self.assertIn('This file cannot be opened right now',
                      ' '.join(str(m) for m in get_messages(response.wsgi_request)))
        self.assertFalse(self.opened_rows().exists())

    def test_a_queue_only_readers_failed_open_goes_back_to_the_queue(self):
        self.bucket_api.create_signed_urls.return_value = []
        self.bucket_api.create_signed_urls.side_effect = None
        response = self.open(self.flag_pm, self.doc)
        self.assertEqual((response.status_code, response['Location']),
                         (302, reverse('payment_queue')))
        self.assertFalse(self.opened_rows().exists())


class OrderPageTests(OrderFileFixture):

    def test_the_order_page_links_every_file_to_the_open_view(self):
        invoice = VendorOrderDocument.objects.create(
            order=self.order, doc_type='invoice', invoice_number='INV-1',
            invoice_amount='100.00', file_name='INV 1.pdf', bucket=ORDER_BUCKET,
            path='vendor-orders/u/INV 1.pdf', file_size_kb=10, uploaded_by=self.scm)
        response = self.client_for(self.scm).get(
            reverse('vendor_order_detail', args=[self.order.pk]))
        self.assert_page_links_the_open_view(response, 'order', [self.doc, invoice])
        self.assertEqual(self.sign_calls(), [])

    def test_the_payments_queue_links_every_file_to_the_open_view(self):
        response = self.client_for(self.finance).get(reverse('payment_queue'))
        self.assert_page_links_the_open_view(response, 'order', [self.doc])
        self.assertEqual(self.sign_calls(), [])

    def test_order_page_query_count_is_unchanged_with_1_and_10_files(self):
        VendorOrderDocument.objects.filter(order=self.order).delete()
        added = iter(range(100))
        self.assert_counts_unchanged(
            self.client_for(self.scm), reverse('vendor_order_detail', args=[self.order.pk]),
            lambda n: [self.document(self.order, f'pi {next(added)}.pdf', 'pi')
                       for _ in range(n)])

    def test_queue_query_count_is_unchanged_with_1_and_10_files(self):
        VendorOrderDocument.objects.filter(order=self.order).delete()
        added = iter(range(100))
        self.assert_counts_unchanged(
            self.client_for(self.finance), reverse('payment_queue'),
            lambda n: [self.document(self.order, f'pi {next(added)}.pdf', 'pi')
                       for _ in range(n)])


# ===========================================================================
# Approval attachments
# ===========================================================================

class ApprovalFileFixture(_OpenAsserts, StorageMockMixin, ScreenFixture):
    """BillFixture's people: SCM raises; `pm` holds the PM step and `se` the Site
    Engineer step of the bill; `pm_b` and `se_b` are on nothing. Plus a Finance user,
    who reads a bill only once a payment points at it (D-A58)."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.finance = _profile('sb_fin', 'Finance')

    def setUp(self):
        super().setUp()
        self.bill_request = self.raise_bill()
        self.material = self.raise_material()
        self.photo = self.attach(self.bill_request, 'work 1.jpg')
        self.datasheet = self.attach(self.material, 'datasheet.pdf')

    def attach(self, approval, name):
        return ApprovalAttachment.objects.create(
            request=approval, round=1, file_name=name, bucket=APPROVAL_BUCKET,
            path=f'approvals/u/{name}', file_size_kb=10, uploaded_by=self.scm)

    def open(self, profile, attachment):
        return self.client_for(profile).get(_open_url('approval', attachment))


class ApprovalFileOpenTests(ApprovalFileFixture):

    def test_every_reader_of_the_bill_opens_its_photo(self):
        # The Site Engineer reads the work, not the bill, but the page lists every file
        # to them — so they open every file too.
        for profile in (self.scm, self.pm, self.se):
            with self.subTest(role=profile.user.username):
                self.assert_opened(self.open(profile, self.photo), self.photo.path,
                                   APPROVAL_BUCKET)

    def test_an_outsider_gets_the_approval_pages_403(self):
        for profile in (self.pm_b, self.se_b, self.finance):
            with self.subTest(role=profile.user.username):
                response = self.open(profile, self.photo)
                self.assertEqual(response.status_code, 403)
                self.assertIn(b'Access denied', response.content)
        self.assertEqual(self.sign_calls(), [])
        self.assertFalse(self.opened_rows().exists())

    def test_an_inactive_profile_is_refused(self):
        self.pm.is_active = False
        self.pm.save(update_fields=['is_active'])
        self.assertEqual(self.open(self.pm, self.photo).status_code, 403)
        self.assertEqual(self.sign_calls(), [])

    def test_a_bills_file_is_logged_under_the_bills_site(self):
        self.open(self.scm, self.photo)
        row = self.opened_rows().get()
        self.assertEqual((row.project_id, row.entity_type, row.entity_id, row.action),
                         (self.site.pk, 'ApprovalAttachment', self.photo.pk,
                          'Opened an approval attachment'))

    def test_a_material_requests_file_is_logged_with_no_site(self):
        self.assert_opened(self.open(self.pm, self.datasheet), self.datasheet.path,
                           APPROVAL_BUCKET)
        row = self.opened_rows().get()
        self.assertIsNone(row.project_id)
        self.assertEqual(row.entity_id, self.datasheet.pk)

    def test_a_failed_signing_goes_back_to_the_approval_page_and_logs_nothing(self):
        self.bucket_api.create_signed_urls.side_effect = RuntimeError('storage down')
        response = self.open(self.scm, self.photo)
        self.assertEqual((response.status_code, response['Location']),
                         (302, reverse('approval_detail', args=[self.bill_request.pk])))
        self.assertFalse(self.opened_rows().exists())


class ApprovalPageTests(ApprovalFileFixture):

    def test_both_approval_pages_link_every_file_to_the_open_view(self):
        for approval, files in ((self.bill_request, [self.photo]), (self.material, [self.datasheet])):
            with self.subTest(kind=approval.kind):
                response = self.client_for(self.scm).get(
                    reverse('approval_detail', args=[approval.pk]))
                self.assert_page_links_the_open_view(response, 'approval', files)
        self.assertEqual(self.sign_calls(), [])

    def test_material_page_query_count_is_unchanged_with_1_and_10_files(self):
        approval = self.raise_material(title='Second make')
        added = iter(range(100))
        self.assert_counts_unchanged(
            self.client_for(self.scm), reverse('approval_detail', args=[approval.pk]),
            lambda n: [self.attach(approval, f'sheet {next(added)}.pdf') for _ in range(n)])

    def test_bill_page_query_count_is_unchanged_with_1_and_10_photos(self):
        approval = self.raise_bill(bill=self.bill_for_second_site())
        added = iter(range(100))
        self.assert_counts_unchanged(
            self.client_for(self.scm), reverse('approval_detail', args=[approval.pk]),
            lambda n: [self.attach(approval, f'work {next(added)}.jpg') for _ in range(n)])

    def bill_for_second_site(self):
        # A second bill on the same task would be refused as a duplicate; a new bill
        # number on the same site is enough for a page of its own.
        return self.bill(bill_number='CB-8')


# ===========================================================================
# The link helper
# ===========================================================================

class LinkHelperTests(TestCase):

    def test_the_kind_comes_from_the_rows_model(self):
        self.assertEqual(vendor_order_document_url(VendorOrderDocument(pk=3)),
                         '/files/order/3/')
        self.assertEqual(vendor_order_document_url(ApprovalAttachment(pk=3)),
                         '/files/approval/3/')

    def test_any_other_row_is_refused(self):
        for other in (TaskAttachment(pk=3), object(), None):
            with self.subTest(other=type(other).__name__):
                with self.assertRaises(TypeError):
                    vendor_order_document_url(other)
