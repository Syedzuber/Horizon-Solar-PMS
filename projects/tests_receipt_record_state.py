"""
MSR-B2 — "Record receipt" follows the milestone's receipt state (FR45, FR51–FR54).

For the site's BD and the PM side the card's button, the record page's form and the
writer's save all follow one state check (receipts.receipt_record_state):

  a receipt recorded, queried or amount_needed   no button  "₹x waiting for Finance confirmation"
                                                            (old row only: "An old receipt is
                                                            waiting for Finance to add its amount.")
  agreed amount ₹0                               no button  "Not applicable — no payment due"
  no agreed amount, money confirmed              no button  "Set the agreed amount to record more"
  confirmed ≥ agreed                             no button  "Fully received"
  0 < confirmed < agreed                         button     "₹x of ₹y received"
  old "received before receipts", none confirmed button     "Old record ₹x — record the receipt …"
  otherwise (nothing, or only rejected)          button     —

Finance always keeps the button and the save. The server refuses what the card hides,
with the line + " Nothing was saved.", before any upload and again under the milestone
lock. The record page stays open as the receipt list when the form is hidden (FR52).

Rows are made straight in the database (the writer is what is being tested, and it
refuses most of these states for the PM side). Run against the code before MSR-B2, every
test here fails except the ones marked "unchanged" in their docstring.
"""
import re
from decimal import Decimal
from unittest import mock

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from . import receipts as receipts_module
from .models import PaymentMilestone, PaymentReceipt
from .receipt_storage import StoredProof
from .receipts import (ReceiptRefused, overpayment_warnings, receipt_totals, record_receipt,
                       reject_receipt)
from .tests_receipt_form import LIVE, ReceiptFormBase, _pdf

STORED = StoredProof('delivery-bkt', 'receipt_proofs/1/race.pdf', 'proof.pdf',
                     'application/pdf', 1234)

WAITING_10K = '₹10,000 waiting for Finance confirmation'
OLD_WAITING = 'An old receipt is waiting for Finance to add its amount.'
NOT_APPLICABLE = 'Not applicable — no payment due'
SET_AMOUNT = 'Set the agreed amount to record more'
FULLY = 'Fully received'
PART = '₹1,57,500 of ₹3,15,000 received'
OLD_WITH_AMOUNT = 'Old record ₹60,000 — record the receipt so Finance can confirm it.'
OLD_NO_AMOUNT = 'Old record — record the receipt so Finance can confirm it.'
SAVED_NOTHING = ' Nothing was saved.'


def _refusal(line):
    """The refused save's text: the line, a full stop if it has none, NOTHING_SAVED."""
    return (line if line.endswith('.') else line + '.') + SAVED_NOTHING


@LIVE
class StateBase(ReceiptFormBase):
    """ReceiptFormBase's people; each case gets its own site so states never mix."""

    def row(self, milestone, status, amount=None, who=None):
        """One receipt row in `status`, made straight in the database with the fields the
        table's constraints ask for. amount_needed rows are migrated ones (no recorder)."""
        now = timezone.now()
        fields = dict(milestone=milestone, status=status,
                      recorded_by=(who or self.pm), source=PaymentReceipt.ENTERED)
        if status == PaymentReceipt.AMOUNT_NEEDED:
            fields.update(recorded_by=None, source=PaymentReceipt.MIGRATED)
        else:
            fields.update(amount=Decimal(amount), date_received=timezone.localdate(),
                          mode=PaymentReceipt.UPI)
        if status == PaymentReceipt.CONFIRMED:
            fields.update(confirmed_by=self.fin, confirmed_at=now)
        if status == PaymentReceipt.REJECTED:
            fields.update(rejected_by=self.fin, rejected_at=now, reject_reason='wrong')
        return PaymentReceipt.objects.create(**fields)

    def case(self, name):
        """A fresh site whose M2 is put into state `name`. Returns M2, reloaded."""
        project = self.site(amounts=(None, None, None), name=f'Case {name}')
        m2 = self.milestones(project)[1]
        R = PaymentReceipt
        setups = {
            'waiting_recorded': lambda: (self.agreed(m2, '100000'),
                                         self.row(m2, R.RECORDED, '10000')),
            'waiting_queried': lambda: (self.agreed(m2, '100000'),
                                        self.row(m2, R.QUERIED, '10000')),
            'waiting_old': lambda: (self.agreed(m2, '100000'),
                                    self.row(m2, R.AMOUNT_NEEDED)),
            'zero': lambda: self.agreed(m2, '0'),
            'set_amount': lambda: self.row(m2, R.CONFIRMED, '20000'),
            'fully': lambda: (self.agreed(m2, '100000'), self.row(m2, R.CONFIRMED, '100000')),
            'over': lambda: (self.agreed(m2, '100000'), self.row(m2, R.CONFIRMED, '60000'),
                             self.row(m2, R.CONFIRMED, '50000')),
            'part': lambda: (self.agreed(m2, '315000'), self.row(m2, R.CONFIRMED, '157500')),
            'old_with_amount': lambda: self.legacy(m2, Decimal('60000')),
            'old_no_amount': lambda: self.legacy(m2, None),
            'nothing': lambda: None,
            'rejected_only': lambda: (self.agreed(m2, '100000'),
                                      self.row(m2, R.REJECTED, '10000')),
        }
        setups[name]()
        m2.refresh_from_db()
        return m2

    def agreed(self, milestone, amount):
        PaymentMilestone.objects.filter(pk=milestone.pk).update(amount=Decimal(amount))

    def legacy(self, milestone, old_amount):
        """An old milestone marked received before receipts existed (FR37), agreed ₹60,000."""
        PaymentMilestone.objects.filter(pk=milestone.pk).update(
            amount=Decimal('60000'), status=PaymentMilestone.RECEIVED,
            received_before_receipts=True, legacy_amount_received=old_amount)

    # --- reading the pages ---------------------------------------------------------

    def card(self, who, milestone):
        response = self.client_for(who).get(self.overview(milestone.project))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def has_button(self, html, milestone):
        """The card's "Record receipt" button for `milestone` (the "+ n more" link has the
        same href but no button class)."""
        return re.search(rf'href="{re.escape(self.url(milestone))}"\s+class="btn', html) is not None

    def card_lines(self, html):
        return re.findall(r'data-record-line>([^<]*)<', html)

    def has_form(self, html):
        return 'enctype="multipart/form-data"' in html


# Each FR45 row: (case, button shown, the card's line, the record page's line).
# The card leaves out the waiting line where its own "awaiting Finance confirmation"
# line already says it (ruling 18 Dec).
ROWS = [
    ('waiting_recorded', False, None, WAITING_10K),
    ('waiting_queried', False, None, WAITING_10K),
    ('waiting_old', False, OLD_WAITING, OLD_WAITING),
    ('zero', False, NOT_APPLICABLE, NOT_APPLICABLE),
    ('set_amount', False, SET_AMOUNT, SET_AMOUNT),
    ('fully', False, FULLY, FULLY),
    ('over', False, FULLY, FULLY),
    ('part', True, PART, PART),
    ('old_with_amount', True, OLD_WITH_AMOUNT, OLD_WITH_AMOUNT),
    ('old_no_amount', True, OLD_NO_AMOUNT, OLD_NO_AMOUNT),
    ('nothing', True, None, None),
    ('rejected_only', True, None, None),
]


class BdAndPmSideTests(StateBase):

    def test_card_button_and_line_for_every_row(self):
        for name, shown, card_line, _ in ROWS:
            m2 = self.case(name)
            for who in (self.bd, self.pm, self.coord):
                with self.subTest(case=name, who=who.user.username):
                    html = self.card(who, m2)
                    self.assertEqual(self.has_button(html, m2), shown)
                    self.assertEqual(self.card_lines(html), [card_line] if card_line else [])

    def test_waiting_card_keeps_its_own_line_once(self):
        m2 = self.case('waiting_recorded')
        html = self.card(self.pm, m2)
        self.assertEqual(html.count('₹10,000 awaiting Finance confirmation'), 1)
        self.assertNotIn(WAITING_10K, html)
        self.assertFalse(self.has_button(html, m2))

    def test_record_page_get_for_every_row(self):
        for name, shown, _, page_line in ROWS:
            m2 = self.case(name)
            for who in (self.bd, self.pm):
                with self.subTest(case=name, who=who.user.username):
                    response = self.client_for(who).get(self.url(m2))
                    self.assertEqual(response.status_code, 200)
                    html = response.content.decode()
                    self.assertEqual(self.has_form(html), shown)
                    self.assertIn('id="rr-list"', html)  # the list stays (FR52)
                    if shown:
                        self.assertNotIn('data-record-reason', html)
                        if page_line:
                            self.assertIn(f'data-record-line>{page_line}<', html)
                    else:
                        self.assertIn(f'data-record-reason>{page_line}<', html)

    def test_record_page_post_for_every_row(self):
        for name, shown, _, page_line in ROWS:
            m2 = self.case(name)
            for n, who in enumerate((self.bd, self.pm)):
                with self.subTest(case=name, who=who.user.username):
                    before = PaymentReceipt.objects.filter(milestone=m2).count()
                    response = self.post(who, m2, amount=str(700 + n), reference=f'{name}{n}')
                    after = PaymentReceipt.objects.filter(milestone=m2).count()
                    if shown:
                        self.assertEqual(response.status_code, 302)
                        self.assertEqual(after, before + 1)
                        # Put the state back for the next person: Finance rejects it.
                        reject_receipt(self.fin_b.user, PaymentReceipt.objects.latest('pk'),
                                       'test round')
                    else:
                        self.assertEqual(response.status_code, 200)
                        html = response.content.decode()
                        self.assertIn(f'data-record-refusal>{_refusal(page_line)}<', html)
                        self.assertFalse(self.has_form(html))
                        self.assertEqual(after, before)

    def test_writer_refuses_every_hidden_row(self):
        for name, shown, _, page_line in ROWS:
            if shown:
                continue
            m2 = self.case(name)
            for who in (self.bd, self.pm, self.coord):
                with self.subTest(case=name, who=who.user.username):
                    with self.assertRaises(ReceiptRefused) as refused:
                        record_receipt(who.user, m2, '700', timezone.localdate(),
                                       PaymentReceipt.UPI)
                    self.assertEqual(str(refused.exception), _refusal(page_line))

    def test_after_a_rejection_with_nothing_else_waiting_the_button_is_back(self):
        m2 = self.case('nothing')
        receipt = record_receipt(self.bd.user, m2, '10000', timezone.localdate(),
                                 PaymentReceipt.UPI).receipt
        for who in (self.bd, self.pm):
            self.assertFalse(self.has_button(self.card(who, m2), m2))
        reject_receipt(self.fin.user, receipt, 'not our client')
        for who in (self.bd, self.pm):
            with self.subTest(who=who.user.username):
                html = self.card(who, m2)
                self.assertTrue(self.has_button(html, m2))
                self.assertEqual(self.card_lines(html), [])


class FinanceTests(StateBase):

    def test_finance_keeps_button_and_save_in_every_row(self):
        """Unchanged: Finance has the button, the form and the save in every row, and
        never a line (FR45: Finance keeps every way in)."""
        for name, _, _, _ in ROWS:
            m2 = self.case(name)
            with self.subTest(case=name):
                html = self.card(self.fin, m2)
                self.assertTrue(self.has_button(html, m2))
                self.assertEqual(self.card_lines(html), [])
                page = self.client_for(self.fin).get(self.url(m2)).content.decode()
                self.assertTrue(self.has_form(page))
                self.assertNotIn('data-record-line', page)
                result = record_receipt(self.fin.user, m2, '700', timezone.localdate(),
                                        PaymentReceipt.UPI)
                self.assertEqual(result.receipt.recorded_by, self.fin)

    def test_finance_page_save_while_a_receipt_waits(self):
        """Unchanged: Finance's page save goes through while another receipt waits."""
        m2 = self.case('waiting_recorded')
        response = self.post(self.fin, m2, amount='777', reference='FIN')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(PaymentReceipt.objects.filter(milestone=m2).count(), 2)

    def test_finance_double_record_still_gets_the_duplicate_warning(self):
        """Unchanged (a guard): Finance is exempt from FR45, so the duplicate warning is
        still Finance's only guard against saving one payment twice. The second identical
        save must warn (and save nothing), not be refused and not go straight through."""
        m2 = self.case('nothing')
        first = self.post(self.fin, m2, amount='5000', reference='UTR-DUP')
        self.assertEqual(first.status_code, 302)
        second = self.post(self.fin, m2, amount='5000', reference='UTR-DUP')
        self.assertEqual(second.status_code, 200)
        self.assertContains(second, 'This may already be on record.')
        self.assertContains(second, 'name="record_anyway"')
        self.assertNotContains(second, 'Nothing was saved.')
        self.assertEqual(PaymentReceipt.objects.filter(milestone=m2).count(), 1)


class RaceAndProofTests(StateBase):

    def racing_lock(self, other, milestone):
        """_lock_milestone that first lets `other` record ₹10,000 on `milestone` — a save
        landing between this save's first state check and its lock."""
        real_lock = receipts_module._lock_milestone

        def lock(pk):
            with mock.patch.object(receipts_module, '_lock_milestone', real_lock):
                record_receipt(other.user, milestone, '10000', timezone.localdate(),
                               PaymentReceipt.UPI, reference='FIRST')
            return real_lock(pk)
        return lock

    def test_second_of_two_racing_saves_is_refused_under_the_lock(self):
        m2 = self.case('nothing')
        with mock.patch.object(receipts_module, '_lock_milestone',
                               side_effect=self.racing_lock(self.bd, m2)) as lock:
            with self.assertRaises(ReceiptRefused) as refused:
                record_receipt(self.pm.user, m2, '10000', timezone.localdate(),
                               PaymentReceipt.UPI, reference='SECOND')
        # The first check passed (nothing waited yet) and the lock was taken: the refusal
        # came from the check under the lock.
        lock.assert_called_once_with(m2.pk)
        # The refusal names the FIRST save's money: the lock-time check saw it waiting.
        # (In this simulation the first save runs inside the second's transaction, so it
        # rolls back with the refusal; between two real requests it would stay.)
        self.assertEqual(str(refused.exception), _refusal(WAITING_10K))
        self.assertFalse(PaymentReceipt.objects.filter(reference='SECOND').exists())

    def test_refused_under_the_lock_discards_the_uploaded_proof(self):
        m2 = self.case('nothing')
        with mock.patch.object(receipts_module, '_lock_milestone',
                               side_effect=self.racing_lock(self.bd, m2)), \
                mock.patch.object(receipts_module, 'store_receipt_proof',
                                  return_value=STORED) as store, \
                mock.patch.object(receipts_module, 'discard_receipt_proof') as discard:
            with self.assertRaises(ReceiptRefused):
                record_receipt(self.pm.user, m2, '10000', timezone.localdate(),
                               PaymentReceipt.UPI, proof=_pdf())
        store.assert_called_once()
        discard.assert_called_once_with(STORED.bucket, STORED.path)

    def test_refused_before_the_lock_uploads_nothing(self):
        m2 = self.case('waiting_recorded')
        with mock.patch.object(receipts_module, 'store_receipt_proof') as store, \
                mock.patch.object(receipts_module, 'discard_receipt_proof') as discard:
            with self.assertRaises(ReceiptRefused):
                record_receipt(self.pm.user, m2, '700', timezone.localdate(),
                               PaymentReceipt.UPI, proof=_pdf())
            response = self.client_for(self.bd).post(
                self.url(m2), {**self.data(amount='700'), 'proof': _pdf()})
        self.assertEqual(response.status_code, 200)
        store.assert_not_called()
        discard.assert_not_called()


class ListLinkTests(StateBase):

    def test_more_link_still_reaches_the_list_when_the_button_is_hidden(self):
        m2 = self.case('nothing')
        self.agreed(m2, '60000')
        for n in range(6):
            self.row(m2, PaymentReceipt.CONFIRMED, '10000')
        for who in (self.bd, self.pm):
            with self.subTest(who=who.user.username):
                html = self.card(who, m2)
                self.assertFalse(self.has_button(html, m2))
                self.assertIn(f'<a href="{self.url(m2)}">+ 1 more</a>', html)
                page = self.client_for(who).get(self.url(m2))
                self.assertEqual(page.status_code, 200)
                self.assertEqual(len(page.context['rows']), 6)
                self.assertContains(page, f'data-record-reason>{FULLY}<')

    def test_receipts_on_mx_link_still_reaches_the_list(self):
        """Unchanged: the receipt page's "Receipts on M2" link keeps the role check, so it
        stays while the receipt waits and the button is hidden."""
        m2 = self.case('nothing')
        receipt = self.row(m2, PaymentReceipt.RECORDED, '10000', who=self.pm)
        detail = self.client_for(self.pm).get(
            reverse('receipt_detail', args=[m2.project.project_id, receipt.pk]))
        self.assertContains(detail, f'<a href="{self.url(m2)}" class="text-decoration-none '
                                    f'text-muted">Receipts on M2</a>', html=False)
        self.assertEqual(self.client_for(self.pm).get(self.url(m2)).status_code, 200)

    @override_settings(CLIENT_RECEIPTS_LIVE=False)
    def test_switch_off_no_button_no_line_and_404(self):
        """Unchanged: with the switch off there is no button, no line, and no page."""
        m2 = self.case('fully')
        for who in (self.bd, self.pm, self.fin):
            with self.subTest(who=who.user.username):
                html = self.card(who, m2)
                self.assertFalse(self.has_button(html, m2))
                self.assertEqual(self.card_lines(html), [])
                self.assertEqual(self.client_for(who).get(self.url(m2)).status_code, 404)


class QueryTests(StateBase):

    def count(self, fn):
        with CaptureQueriesContext(connection) as ctx:
            response = fn()
        return response, len(ctx.captured_queries)

    def test_project_page_count_does_not_depend_on_the_state(self):
        """Unchanged (a guard): the state comes from money the card already loads, so the
        count is the same whatever the row (nothing, waiting, fully received)."""
        for who in (self.bd, self.pm, self.fin):
            with self.subTest(who=who.user.username):
                counts = set()
                for name in ('nothing', 'waiting_recorded', 'fully'):
                    m2 = self.case(name)
                    client = self.client_for(who)
                    client.get(self.overview(m2.project))
                    counts.add(self.count(lambda: client.get(self.overview(m2.project)))[1])
                self.assertEqual(len(counts), 1, counts)

    def test_refused_post_costs_what_the_page_costs(self):
        """A refused POST is the same page drawn with the refusal: its count is the GET's."""
        m2 = self.case('waiting_recorded')
        client = self.client_for(self.pm)
        client.get(self.url(m2))
        _, get_count = self.count(lambda: client.get(self.url(m2)))
        response, post_count = self.count(lambda: client.post(self.url(m2),
                                                              self.data(amount='700')))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(post_count, get_count)


class OverpaymentTotalsTests(StateBase):

    def test_same_answer_with_and_without_the_passed_in_total(self):
        R = PaymentReceipt
        cases = [
            ('no agreed amount', None, [(R.RECORDED, '50000')], '10000'),
            ('under', '100000', [(R.CONFIRMED, '40000'), (R.RECORDED, '20000')], '10000'),
            ('exactly equal', '100000', [(R.CONFIRMED, '60000'), (R.QUERIED, '30000')],
             '10000'),
            ('over', '100000', [(R.CONFIRMED, '60000'), (R.RECORDED, '30000')], '50000'),
            ('rejected and old rows count nowhere', '100000',
             [(R.REJECTED, '90000'), (R.AMOUNT_NEEDED, None), (R.CONFIRMED, '60000')],
             '50000'),
        ]
        for label, agreed, rows, adding in cases:
            with self.subTest(label):
                m2 = self.case('nothing')
                if agreed is not None:
                    self.agreed(m2, agreed)
                for status, amount in rows:
                    self.row(m2, status, amount)
                m2.refresh_from_db()
                totals = receipt_totals([m2])[m2.pk]
                read_here = overpayment_warnings(m2, Decimal(adding))
                passed_in = overpayment_warnings(
                    m2, Decimal(adding), live_total=totals.confirmed + totals.unconfirmed)
                self.assertEqual(read_here, passed_in)
                self.assertEqual(bool(read_here), label == 'over' or label.startswith('rej'))

    def test_live_total_and_exclude_pk_together_are_refused(self):
        m2 = self.case('part')
        with self.assertRaises(ValueError):
            overpayment_warnings(m2, Decimal('1'), exclude_pk=1, live_total=Decimal('0'))
