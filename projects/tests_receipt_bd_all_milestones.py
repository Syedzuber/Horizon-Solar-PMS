"""
MSR-B1 — the site's BD records client receipts on M1, M2 and M3 (ruling FR44, 18 Dec 2026).

FR44 supersedes FR12's "BD records M1 only": the site's own BD (Project.bd, still an
active BD) may record, answer a query on, and open the page and proof of a receipt on
every milestone. Another BD, an inactive site BD and a site with no BD set stay refused
(no "any BD" fallback, ruling Q6). The PM side and Finance are unchanged. FR55 adds the
site's BD to the Queried / Rejected fallback when the recorder has left, before the PM.
FR49 changes the Finance Head "No BD set" why-line.

The fixture is tests_receipt_form.ReceiptFormBase's site: rf_bd is its BD, rf_bd_other
another active BD, rf_pm its PM, rf_coord an active coordinator, rf_fin / rf_fin_b Finance.
"""
from unittest import mock

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from . import receipts as receipts_module
from .finance_head_checks import RECEIPT_CHECKS
from .models import PaymentReceipt, PaymentReceiptQuery, Project
from .receipt_alerts import QUERIED, RECORDER_INACTIVE
from .receipts import (ReceiptRefused, answer_receipt_query, query_receipt, record_receipt,
                       reject_receipt)
from .site_bd import display_name
from .tests_receipt_alerts import AlertBase
from .tests_receipt_finance import SIGNED, SIGNER, FinanceReceiptBase
from .tests_receipt_form import LIVE, _pdf


def _record(profile, milestone, amount='50000'):
    """A receipt recorded straight through the writer."""
    return record_receipt(profile.user, milestone, amount, timezone.localdate(),
                          PaymentReceipt.UPI).receipt


@LIVE
class SiteBdRecordsEveryMilestoneTests(FinanceReceiptBase):
    """FR44: the site's own active BD records, answers and opens on M1-M3."""

    def visible_buttons(self, who):
        html = self.client_for(who).get(self.overview()).content.decode()
        return {m.milestone_name for m in (self.m1, self.m2, self.m3) if self.button(m) in html}

    def test_card_button_on_m1_m2_m3(self):
        self.assertEqual(self.visible_buttons(self.bd), {'M1', 'M2', 'M3'})

    def test_record_page_opens_on_every_milestone(self):
        for m in (self.m1, self.m2, self.m3):
            with self.subTest(m=m.milestone_name):
                self.assertEqual(self.client_for(self.bd).get(self.url(m)).status_code, 200)

    def test_post_records_on_m2_and_m3(self):
        for m in (self.m2, self.m3):
            with self.subTest(m=m.milestone_name):
                response = self.client_for(self.bd).post(self.url(m), self.data())
                self.assertEqual(response.status_code, 302)
                saved = PaymentReceipt.objects.get(milestone=m)
                self.assertEqual((saved.recorded_by, saved.status),
                                 (self.bd, PaymentReceipt.RECORDED))

    def test_writer_accepts_on_m2_and_m3(self):
        for m in (self.m2, self.m3):
            with self.subTest(m=m.milestone_name):
                self.assertEqual(_record(self.bd, m).recorded_by, self.bd)

    def test_answers_a_query_on_an_m2_receipt_someone_else_recorded(self):
        receipt = _record(self.pm, self.m2)
        query_receipt(self.fin.user, receipt, 'Which bank?')
        result = answer_receipt_query(self.bd.user, self.fresh(receipt), 'HDFC')
        self.assertEqual(result.receipt.status, PaymentReceipt.RECORDED)
        self.assertEqual(PaymentReceiptQuery.objects.get(receipt=receipt).answered_by, self.bd)

    def test_answers_through_the_page_on_m2(self):
        receipt = _record(self.pm, self.m2)
        query_receipt(self.fin.user, receipt, 'Which bank?')
        response = self.act(self.bd, 'answer', receipt, answer='HDFC')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.fresh(receipt).status, PaymentReceipt.RECORDED)

    def test_opens_the_receipt_page_and_proof_on_m2(self):
        receipt = _record(self.pm, self.m2)
        PaymentReceipt.objects.filter(pk=receipt.pk).update(
            proof_bucket='delivery-bkt', proof_path='receipt_proofs/1/abc.pdf',
            proof_name='client.pdf')
        proof_url = self.action_url('proof_open', receipt)
        with mock.patch(SIGNER, return_value=SIGNED):
            page = self.client_for(self.bd).get(self.detail_url(receipt))
            self.assertEqual(page.status_code, 200)
            self.assertIn(f'href="{proof_url}"', page.content.decode())
            proof = self.client_for(self.bd).get(proof_url)
        self.assertEqual((proof.status_code, proof['Location']), (302, SIGNED))


@LIVE
class StillRefusedTests(FinanceReceiptBase):
    """Another BD, an inactive site BD, and any BD on a site with no BD set: refused on
    M1-M3 (FR44 is the site's BD only; ruling Q6, no "any BD" fallback)."""

    def assert_refused_everywhere(self, who, project=None):
        project = project or self.project
        milestones = self.milestones(project)
        with mock.patch.object(receipts_module, 'store_receipt_proof') as store:
            for m in milestones:
                with self.subTest(who=who.user.username, m=m.milestone_name):
                    client = self.client_for(who)
                    self.assertEqual(client.get(self.url(m)).status_code, 403)
                    data = self.data()
                    data['proof'] = _pdf()
                    self.assertEqual(client.post(self.url(m), data).status_code, 403)
                    with self.assertRaises(ReceiptRefused):
                        _record(who, m)
        store.assert_not_called()
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_another_active_bd_refused_on_m1_m3(self):
        self.assert_refused_everywhere(self.bd_other)

    def test_another_bd_cannot_open_or_answer_an_m2_receipt(self):
        receipt = _record(self.pm, self.m2)
        query_receipt(self.fin.user, receipt, 'Which bank?')
        self.assertEqual(self.client_for(self.bd_other).get(self.detail_url(receipt))
                         .status_code, 403)
        self.assertEqual(self.act(self.bd_other, 'answer', receipt, answer='x').status_code,
                         403)
        self.assertEqual(self.fresh(receipt).status, PaymentReceipt.QUERIED)

    def test_inactive_site_bd_refused_on_m1_m3(self):
        self.bd.is_active = False
        self.bd.save(update_fields=['is_active'])
        for m in (self.m1, self.m2, self.m3):
            with self.subTest(m=m.milestone_name):
                with self.assertRaises(ReceiptRefused):
                    _record(self.bd, m)
        self.assertEqual(PaymentReceipt.objects.count(), 0)

    def test_no_bd_set_refuses_every_bd_on_m1_m3(self):
        Project.objects.filter(pk=self.project.pk).update(bd=None)
        for who in (self.bd, self.bd_other):
            self.assert_refused_everywhere(who)


@LIVE
class OthersUnchangedTests(FinanceReceiptBase):
    """Guards, not new behaviour: the PM side and Finance still record on M1-M3, and the
    switch off still hides the button and 404s the page for the site's BD."""

    def test_pm_side_and_finance_record_on_m1_m3(self):
        for who in (self.pm, self.coord, self.fin):
            for m in (self.m1, self.m2, self.m3):
                with self.subTest(who=who.user.username, m=m.milestone_name):
                    receipt = _record(who, m)
                    self.assertEqual(receipt.recorded_by, who)
                    # MSR-B2 (FR45): a receipt waiting for Finance refuses the next PM-side
                    # record on that milestone, so another Finance user rejects it: each
                    # person records on a milestone with only rejected receipts (button on).
                    reject_receipt(self.fin_b.user, receipt, 'test round')

    @override_settings(CLIENT_RECEIPTS_LIVE=False)
    def test_switch_off_no_button_and_404_for_the_site_bd(self):
        client = self.client_for(self.bd)
        html = client.get(self.overview()).content.decode()
        for m in (self.m1, self.m2, self.m3):
            with self.subTest(m=m.milestone_name):
                self.assertNotIn(self.button(m), html)
                self.assertEqual(client.get(self.url(m)).status_code, 404)


class Fr55FallbackTests(AlertBase):
    """FR55: a Queried alert whose recorder has left goes to the site's active BD, then
    the assigned PM, then the active coordinators; nobody -> one log line."""

    def test_recorder_inactive_goes_to_the_site_bd(self):
        receipt = _record(self.coord, self.m2)
        self.deactivate(self.coord)
        self.sent(query_receipt, self.fin.user, receipt, 'Which bank?')
        self.assertEqual(self.recipients(QUERIED), ['rf_bd'])
        self.assertTrue(self.in_app(QUERIED)['rf_bd'].message.endswith(
            RECORDER_INACTIVE.format(name=display_name(self.coord))))

    def test_no_active_site_bd_goes_to_the_assigned_pm(self):
        receipt = _record(self.coord, self.m2)
        self.deactivate(self.coord)
        self.deactivate(self.bd)
        self.sent(query_receipt, self.fin.user, receipt, 'Which bank?')
        self.assertEqual(self.recipients(QUERIED), ['rf_pm'])

    def test_nobody_found_is_logged(self):
        receipt = _record(self.coord, self.m2)
        for p in (self.coord, self.bd, self.pm):
            self.deactivate(p)
        before = self.rows()
        with self.assertLogs('projects.receipt_alerts', level='WARNING') as logs:
            self.sent(query_receipt, self.fin.user, receipt, 'Q')
        self.assertEqual(len(logs.records), 1)
        self.assertIn('found no recipient', logs.output[0])
        self.assertEqual(self.rows(), before)


class FinanceHeadWhyLineTests(SimpleTestCase):
    """FR49: the "No BD set" check's why-line covers every milestone."""

    def test_no_bd_why_line(self):
        why = dict((key, text) for key, _label, text in RECEIPT_CHECKS)['no_bd']
        self.assertEqual(why, "The BD can't record client payments on these sites; only "
                              "the PM side or Finance can.")
