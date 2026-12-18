"""
FIN-D-B3b — the record-receipt form (views_receipts.receipt_record) returns to the Finance
page that opened it (Zuber, 15 Dec 2026: D21; pre-flight answers Q1-Q5).

WHAT THIS PINS
    Return      opened from Finance work (focus / kind / q) or the Residential page (chip /
                q / page), a save lands back there with the same filters, at
                #sec-to-confirm (answer Q2).
    Redraw      a form error, a duplicate / overpayment warning and a writer refusal each
                redraw the form with the marker kept, and the next valid save still returns.
    Back link   with a marker it goes to the Finance page, with the project beside it (Q5);
                without one it is exactly as before.
    Fallback    no marker, a tampered marker, or a role the Finance page refuses (BD, PM,
                Coordinator) -> the project card, as today.
    Unchanged   who may record, what is written, the warnings, the messages and the alerts
                are the same with and without a marker.
    Links       the card's "Record receipt" and "+ n more" links (Q3) carry the marker only
                when the project page was opened with one; the Residential page's
                "Record advance" / "Record payment" buttons carry its marker (Q1).
    Queries     the pre-flight table, exactly, with and without a marker.

Run with:
    python manage.py test projects.tests_fin_d_b3b --settings=solarpms.test_settings
"""
import dataclasses
import html
import re
from decimal import Decimal
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlparse

from django.contrib.messages import get_messages
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from . import views_receipts
from .models import ActivityLog, Notification, PaymentMilestone, PaymentReceipt, StatusTransition
from .receipts import ReceiptRefused, confirm_receipt, record_receipt, reject_receipt
from .tests_fin_d_b3a import B3aFixture
from .tests_finance_dashboard import ON
from .tests_receipt_form import LIVE, SAVED, ReceiptFormBase

FW_RQ_IN = 'focus=milestones&kind=advance&q=RF Site'
FW_MARKER = {'return': 'finance_work', 'rq': FW_RQ_IN}
# Finance work's own cleaning puts the filters in its fixed order (q, focus, kind).
FW_LANDING = '/finance/work/?q=RF+Site&focus=milestones&kind=advance#sec-to-confirm'
FW_BACK = '/finance/work/?q=RF+Site&focus=milestones&kind=advance'

RS_RQ_IN = 'chip=all&q=RF&page=2'
RS_MARKER = {'return': 'finance_residential', 'rq': RS_RQ_IN}
RS_LANDING = '/finance/residential/?chip=all&q=RF&page=2#sec-to-confirm'
RS_BACK = '/finance/residential/?chip=all&q=RF&page=2'


def _messages(response):
    """The messages this request queued, as (level tag, text)."""
    return [(m.level_tag, str(m)) for m in get_messages(response.wsgi_request)]


def _hrefs(page, path):
    """Every href in `page` that starts with `path`, HTML entities decoded."""
    return [html.unescape(h) for h in re.findall(r'href="([^"]*)"', page) if h.startswith(path)]


@LIVE
class B3bBase(ReceiptFormBase):

    def get_form(self, profile, milestone=None, marker=None):
        query = f'?{urlencode(marker)}' if marker else ''
        return self.client_for(profile).get(self.url(milestone or self.m1) + query)

    def save(self, profile, milestone=None, marker=None, **overrides):
        return self.client_for(profile).post(self.url(milestone or self.m1),
                                             {**self.data(**overrides), **(marker or {})})

    def card_landing(self, project=None):
        return self.overview(project) + '#payment-milestones'

    def assert_carries(self, response, marker_return):
        """The form page holds the cleaned marker in its hidden fields."""
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['marker']['return'], marker_return)
        self.assertContains(response, f'<input type="hidden" name="return" '
                                      f'value="{marker_return}">', count=1)


# ---------------------------------------------------------------------------
# Return: a save lands back on the Finance page
# ---------------------------------------------------------------------------

class ReturnTests(B3bBase):

    def test_from_finance_work_save_returns_with_its_filters(self):
        self.assert_carries(self.get_form(self.fin, marker=FW_MARKER), 'finance_work')
        response = self.save(self.fin, marker=FW_MARKER)
        self.assertRedirects(response, FW_LANDING, fetch_redirect_response=False)
        self.assertEqual(PaymentReceipt.objects.count(), 1)

    def test_from_the_residential_page_save_returns_with_chip_search_and_page(self):
        self.assert_carries(self.get_form(self.fin, marker=RS_MARKER), 'finance_residential')
        response = self.save(self.fin, marker=RS_MARKER)
        self.assertRedirects(response, RS_LANDING, fetch_redirect_response=False)

    def test_on_m2_and_m3_too(self):
        for milestone, amount in ((self.m2, '60000'), (self.m3, '70000')):
            with self.subTest(milestone=milestone.milestone_name):
                response = self.save(self.fin, milestone, marker=FW_MARKER, amount=amount)
                self.assertRedirects(response, FW_LANDING, fetch_redirect_response=False)

    def test_the_landing_page_opens_for_finance(self):
        self.save(self.fin, marker=RS_MARKER)
        self.assertEqual(self.client_for(self.fin).get(RS_LANDING).status_code, 200)
        self.assertEqual(self.client_for(self.fin).get(FW_LANDING).status_code, 200)


# ---------------------------------------------------------------------------
# Redraw: every redraw keeps the marker; the next valid save still returns
# ---------------------------------------------------------------------------

class RedrawTests(B3bBase):

    def test_amount_zero_redraws_with_the_marker_then_returns(self):
        response = self.save(self.fin, marker=FW_MARKER, amount='0')
        self.assert_carries(response, 'finance_work')
        self.assertTrue(response.context['form'].errors)
        self.assertEqual(PaymentReceipt.objects.count(), 0)
        self.assertRedirects(self.save(self.fin, marker=FW_MARKER), FW_LANDING,
                             fetch_redirect_response=False)

    def test_a_future_date_redraws_with_the_marker_then_returns(self):
        tomorrow = (timezone.localdate() + timezone.timedelta(days=1)).isoformat()
        response = self.save(self.fin, marker=RS_MARKER, date_received=tomorrow)
        self.assert_carries(response, 'finance_residential')
        self.assertIn('date_received', response.context['form'].errors)
        self.assertRedirects(self.save(self.fin, marker=RS_MARKER), RS_LANDING,
                             fetch_redirect_response=False)

    def test_a_warning_redraws_with_the_marker_and_the_tick_returns(self):
        PaymentMilestone.objects.filter(pk=self.m1.pk).update(amount=Decimal('40000'))
        response = self.save(self.fin, marker=FW_MARKER)             # 50,000 > 40,000
        self.assert_carries(response, 'finance_work')
        key = response.context['warning_key']
        self.assertTrue(key)
        response = self.save(self.fin, marker=FW_MARKER, record_anyway='on', warning_key=key)
        self.assertRedirects(response, FW_LANDING, fetch_redirect_response=False)

    def test_a_writer_refusal_redraws_with_the_marker(self):
        with mock.patch.object(views_receipts, 'record_receipt',
                               side_effect=ReceiptRefused('The site changed.')):
            response = self.save(self.fin, marker=RS_MARKER)
        self.assert_carries(response, 'finance_residential')
        self.assertContains(response, 'The site changed.')
        self.assertRedirects(self.save(self.fin, marker=RS_MARKER), RS_LANDING,
                             fetch_redirect_response=False)


# ---------------------------------------------------------------------------
# The back link (answer Q5)
# ---------------------------------------------------------------------------

class BackLinkTests(B3bBase):

    def test_with_a_marker_back_goes_to_the_finance_page_with_the_project_beside_it(self):
        for marker, back, words in ((FW_MARKER, FW_BACK, 'Back to Finance work'),
                                    (RS_MARKER, RS_BACK, 'Back to Residential sites')):
            with self.subTest(marker=marker['return']):
                page = self.get_form(self.fin, marker=marker).content.decode()
                self.assertIn(f'href="{html.escape(back)}" class="text-decoration-none '
                              f'text-muted" data-finance-back>&larr; {words}</a>', page)
                self.assertIn(f'href="{self.card_landing()}"', page)
                self.assertNotIn(f'Back to {self.project.project_id}', page)

    def test_without_a_marker_the_back_link_is_as_before(self):
        for who in (self.fin, self.pm, self.bd):
            with self.subTest(who=who.user.username):
                page = self.get_form(who).content.decode()
                self.assertIn(f'<a href="{self.card_landing()}" class="text-decoration-none '
                              f'text-muted">&larr; Back to {self.project.project_id}</a>',
                              page)
                self.assertNotIn('data-finance-back', page)
                self.assertNotIn('name="return"', page)


# ---------------------------------------------------------------------------
# Fallback: no marker, a tampered marker, a role the Finance page refuses
# ---------------------------------------------------------------------------

class FallbackTests(B3bBase):

    def test_no_marker_lands_on_the_card(self):
        self.assertRedirects(self.save(self.fin), self.card_landing(),
                             fetch_redirect_response=False)

    def test_a_tampered_marker_lands_on_the_card(self):
        for n, bad in enumerate(({'return': 'https://evil.example/', 'rq': FW_RQ_IN},
                                 {'return': '/finance/work/'},
                                 {'return': 'FINANCE_WORK', 'rq': 'q=x'},
                                 {'rq': FW_RQ_IN})):
            with self.subTest(bad=bad):
                response = self.save(self.fin, marker=bad, amount=str(1000 + n))
                self.assertRedirects(response, self.card_landing(),
                                     fetch_redirect_response=False)
                self.assertIsNone(self.get_form(self.fin, marker=bad).context.get('marker'))

    def test_junk_inside_rq_is_dropped_by_the_pages_own_rule(self):
        response = self.save(self.fin, marker={'return': 'finance_work',
                                               'rq': 'next=https://evil.example/&focus=bogus'})
        self.assertRedirects(response, '/finance/work/#sec-to-confirm',
                             fetch_redirect_response=False)

    def test_bd_pm_and_coordinator_land_on_the_card_with_any_marker(self):
        for n, who in enumerate((self.bd, self.pm, self.coord)):
            for m, marker in enumerate((None, FW_MARKER, RS_MARKER)):
                with self.subTest(who=who.user.username, marker=marker):
                    form = self.get_form(who, marker=marker)
                    self.assertEqual(form.status_code, 200)
                    self.assertIsNone(form.context.get('marker'))
                    self.assertNotIn('name="return"', form.content.decode())
                    response = self.save(who, marker=marker, amount=str(2000 + 10 * n + m))
                    self.assertRedirects(response, self.card_landing(),
                                         fetch_redirect_response=False)
                    # MSR-B2 (FR45): the receipt just saved waits for Finance, which would
                    # hide the next BD/PM-side form on M1. Another Finance user rejects it,
                    # so every round starts from "only rejected receipts" — form back.
                    reject_receipt(self.fin_b.user, PaymentReceipt.objects.latest('pk'),
                                   'test round')
                    self.assertEqual(_messages(response), [('success', SAVED)])


# ---------------------------------------------------------------------------
# Unchanged: who may record, what is written, warnings, messages, alerts
# ---------------------------------------------------------------------------

class UnchangedTests(B3bBase):

    def test_who_may_record_is_the_same_with_and_without_a_marker(self):
        everyone = (self.fin, self.fin_b, self.pm, self.coord, self.coord_off, self.bd,
                    self.bd_other, self.ceo, self.admin_p, self.sysadmin, self.se,
                    self.se_elsewhere)
        for who in everyone:
            for milestone in (self.m1, self.m3):
                with self.subTest(who=who.user.username, m=milestone.milestone_name):
                    plain = self.get_form(who, milestone).status_code
                    for marker in (FW_MARKER, RS_MARKER):
                        self.assertEqual(self.get_form(who, milestone, marker).status_code,
                                         plain)
                    if plain != 200:
                        # Refused either way: nothing written with a marker either.
                        before = self.counts()
                        self.assertEqual(self.save(who, milestone, FW_MARKER).status_code,
                                         self.save(who, milestone).status_code)
                        self.assertEqual(self.counts(), before)

    def written(self, project):
        """What one save wrote on `project`'s M1: the receipt's fields, its history, the
        activity and the alerts, with ids and times left out."""
        receipt = PaymentReceipt.objects.get(milestone__project=project)
        return {
            'receipt': (receipt.milestone.milestone_name, receipt.amount, receipt.date_received,
                        receipt.mode, receipt.reference, receipt.note, receipt.status,
                        receipt.recorded_by_id, receipt.proof_path),
            'history': list(StatusTransition.objects.filter(subject_id=receipt.pk).values_list(
                'subject_type', 'from_status', 'to_status', 'actor_id', 'remark')),
            'activity': list(ActivityLog.objects.filter(project=project).values_list(
                'action_code', flat=True)),
            # Notification has no site column: its link names the site. The site's code,
            # name and the receipt's id are blanked so two sites' alerts compare.
            'alerts': sorted(
                (n.recipient_id, self.blank(n.message, project, receipt),
                 self.blank(n.link, project, receipt))
                for n in Notification.objects.filter(link__contains=project.project_id)),
        }

    @staticmethod
    def blank(text, project, receipt):
        return (text.replace(project.project_id, 'SITE').replace(project.customer_name, 'NAME')
                .replace(f'/{receipt.pk}/', '/PK/'))

    def test_what_is_written_and_said_is_the_same_with_and_without_a_marker(self):
        other = self.site(name='RF Other')
        m1_other = self.milestones(other)[0]
        # The alert to the other Finance user is sent after commit (FIN-M-B5-4b).
        with self.captureOnCommitCallbacks(execute=True):
            plain = self.save(self.fin, self.m1, reference='UTR9', note='cash at office')
        with self.captureOnCommitCallbacks(execute=True):
            marked = self.save(self.fin, m1_other, FW_MARKER, reference='UTR9',
                               note='cash at office')
        self.assertEqual(_messages(plain), _messages(marked))
        self.assertEqual(_messages(plain), [('success', SAVED)])
        self.assertEqual(self.written(self.project), self.written(other))
        self.assertTrue(self.written(self.project)['alerts'])

    def test_warnings_and_their_messages_are_the_same_with_and_without_a_marker(self):
        other = self.site(name='RF Other', amounts=('40000', None, None))
        PaymentMilestone.objects.filter(pk=self.m1.pk).update(amount=Decimal('40000'))
        self.m1.refresh_from_db()
        m1_other = self.milestones(other)[0]
        shown = []
        for milestone, marker in ((self.m1, None), (m1_other, RS_MARKER)):
            first = self.save(self.fin, milestone, marker)
            shown.append((list(first.context['over']), list(first.context['duplicates'])))
            done = self.save(self.fin, milestone, marker, record_anyway='on',
                             warning_key=first.context['warning_key'])
            self.assertEqual(done.status_code, 302)
            shown.append(_messages(done))
        self.assertEqual(shown[0], shown[2])
        self.assertTrue(shown[0][0])
        self.assertEqual(shown[1], shown[3])

    def test_a_warning_that_appears_only_under_the_lock_is_still_shown(self):
        # The page saw no warning; the writer's lock found one (another save meanwhile).
        late = 'Late warning from the lock.'
        real = views_receipts.record_receipt

        def writer(*args, **kwargs):
            return dataclasses.replace(real(*args, **kwargs), warnings=(late,))

        said = []
        other = self.site(name='RF Other')
        for milestone, marker in ((self.m1, None), (self.milestones(other)[0], FW_MARKER)):
            with mock.patch.object(views_receipts, 'record_receipt', side_effect=writer):
                said.append(_messages(self.save(self.fin, milestone, marker)))
        self.assertEqual(said[0], said[1])
        self.assertEqual(said[0], [('success', SAVED), ('warning', late)])


# ---------------------------------------------------------------------------
# The milestone card's links (Q3)
# ---------------------------------------------------------------------------

class CardLinkTests(B3bBase):

    def overview_page(self, who, marker=None):
        query = f'?{urlencode(marker)}' if marker else ''
        response = self.client_for(who).get(self.overview() + query)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def record_links(self, page):
        return _hrefs(page, f'/projects/{self.project.project_id}/milestone/')

    def test_record_receipt_carries_the_marker_only_when_the_page_had_one(self):
        cleaned_fw = 'q=RF+Site&focus=milestones&kind=advance'
        for marker, expected in ((FW_MARKER, {'return': ['finance_work'], 'rq': [cleaned_fw]}),
                                 (RS_MARKER, {'return': ['finance_residential'],
                                              'rq': [RS_RQ_IN]})):
            with self.subTest(marker=marker['return']):
                links = self.record_links(self.overview_page(self.fin, marker))
                self.assertEqual(len(links), 3)                       # M1, M2, M3
                for link in links:
                    self.assertEqual(parse_qs(urlparse(link).query), expected)
                    # The link opens the form with that marker, which a save follows.
                    self.assert_carries(self.client_for(self.fin).get(link),
                                        marker['return'])
        self.assertEqual(self.record_links(self.overview_page(self.fin)),
                         [self.url(m) for m in (self.m1, self.m2, self.m3)])

    def test_the_followed_link_saves_back_to_finance_work(self):
        link = self.record_links(self.overview_page(self.fin, FW_MARKER))[0]
        form = self.client_for(self.fin).get(link)
        marker = form.context['marker']
        response = self.save(self.fin, marker=marker)
        self.assertRedirects(response, FW_LANDING, fetch_redirect_response=False)

    def test_no_marker_on_the_links_for_pm_bd_and_coordinator(self):
        for who in (self.pm, self.bd, self.coord):
            with self.subTest(who=who.user.username):
                for link in self.record_links(self.overview_page(who, FW_MARKER)):
                    self.assertNotIn('?', link)

    def confirmed_six(self):
        """Six confirmed receipts on M2, recorded by the PM straight through the writer.

        MSR-B2 (FR45): held under the state rule rather than around it — M2's agreed
        amount is the six together (₹6,015), so each PM record comes while the milestone
        is part received (button shown) and the last confirmation makes it fully received:
        the PM's button is then hidden, yet "+ 1 more" must still reach the list."""
        PaymentMilestone.objects.filter(pk=self.m2.pk).update(amount=Decimal('6015'))
        self.m2.refresh_from_db()
        for n in range(6):
            receipt = record_receipt(self.pm.user, self.m2, str(1000 + n),
                                     timezone.localdate(), PaymentReceipt.UPI,
                                     reference=f'C{n}').receipt
            confirm_receipt(self.fin.user, receipt)

    def test_more_link_carries_the_marker_only_when_the_page_had_one(self):
        self.confirmed_six()
        more = re.compile(r'<a href="([^"]*)">\+ 1 more</a>')
        with_marker = more.findall(self.overview_page(self.fin, RS_MARKER))
        self.assertEqual(len(with_marker), 1)
        self.assertEqual(parse_qs(urlparse(html.unescape(with_marker[0])).query),
                         {'return': ['finance_residential'], 'rq': [RS_RQ_IN]})
        self.assertEqual(more.findall(self.overview_page(self.fin)), [self.url(self.m2)])
        pm_page = self.overview_page(self.pm, RS_MARKER)
        self.assertEqual(more.findall(pm_page), [self.url(self.m2)])
        # MSR-B2: M2 is fully received, so the PM has no button there — only the list link.
        self.assertIn('data-record-line>Fully received<', pm_page)
        button = rf'href="{re.escape(self.url(self.m2))}"\s+class="btn'
        self.assertIsNone(re.search(button, pm_page))


# ---------------------------------------------------------------------------
# The Residential page's record buttons (Q1)
# ---------------------------------------------------------------------------

class ResidentialButtonTests(B3aFixture):

    def test_record_advance_and_record_payment_carry_the_pages_marker(self):
        site = self.site(bd=self.bd)
        m1 = self.m1_due(site)
        m3 = self.invoiced(site)
        rq = f'chip=all&q={site.project_id}'
        with ON:
            m1_card, _, m3_card = self.row(site, query=f'?{rq}').cards
            qs = urlencode({'return': 'finance_residential', 'rq': rq})
            self.assertEqual(
                [(m1_card.button, m1_card.href), (m3_card.button, m3_card.href)],
                [('Record advance', reverse('receipt_record', args=[site.project_id, m1.pk])
                  + f'?{qs}'),
                 ('Record payment', reverse('receipt_record', args=[site.project_id, m3.pk])
                  + f'?{qs}')])
            client = self.client_for(self.finance)
            form = client.get(m1_card.href)
            self.assertEqual(form.context['marker'],
                             {'return': 'finance_residential', 'rq': rq})
            response = client.post(m1_card.href.split('?')[0], {
                'amount': '25000', 'date_received': self.today.isoformat(),
                'mode': PaymentReceipt.UPI, **form.context['marker']})
            self.assertRedirects(response, f'/finance/residential/?{rq}#sec-to-confirm',
                                 fetch_redirect_response=False)
            # FR11: back on the page, the recorder waits; another Finance user confirms.
            self.assertEqual(self.card(site, 'M1').note, 'Waiting for another Finance user')
            self.assertEqual(self.card(site, 'M1', self.head).button, 'Confirm receipt')


# ---------------------------------------------------------------------------
# Queries: the pre-flight table, exactly
# ---------------------------------------------------------------------------

class QueryCountTests(B3bBase):

    def n(self, fn):
        with CaptureQueriesContext(connection) as ctx:
            response = fn()
        return response.status_code, len(ctx.captured_queries)

    def reject_waiting(self):
        """MSR-B2 (FR45): a saved receipt waits for Finance, which hides the next
        BD/PM-side form on M1. Another Finance user rejects what waits, between the
        measured requests, so every row below measures the same page with the form."""
        for receipt in PaymentReceipt.objects.filter(status=PaymentReceipt.RECORDED):
            reject_receipt(self.fin_b.user, receipt, 'test round')

    def test_the_pre_flight_table(self):
        fw = '?return=finance_work&rq=focus%3Dmilestones%26kind%3Dadvance'
        rs = '?return=finance_residential&rq=chip%3Dall%26page%3D2'
        got, seq = {}, 0
        for who, name in ((self.fin, 'Finance'), (self.pm, 'PM'), (self.bd, 'BD')):
            c = self.client_for(who)
            url = self.url(self.m1)
            got[name, 'GET plain'] = self.n(lambda: c.get(url))
            got[name, 'GET fw marker'] = self.n(lambda: c.get(url + fw))
            got[name, 'GET res marker'] = self.n(lambda: c.get(url + rs))
            got[name, 'POST error'] = self.n(lambda: c.post(url, self.data(amount='0')))
            got[name, 'POST error +marker'] = self.n(lambda: c.post(
                url, {**self.data(amount='0'), 'return': 'finance_work',
                      'rq': 'focus=milestones'}))
            seq += 1
            got[name, 'POST save'] = self.n(lambda: c.post(
                url, self.data(amount=f'1{seq}', reference=f'R{seq}')))
            self.reject_waiting()
            seq += 1
            got[name, 'POST save +marker'] = self.n(lambda: c.post(
                url, {**self.data(amount=f'2{seq}', reference=f'S{seq}'),
                      'return': 'finance_residential', 'rq': 'chip=all'}))
            self.reject_waiting()
        reads = {'Finance': 11, 'PM': 9, 'BD': 11}
        expected = {}
        for name, read in reads.items():
            for what in ('GET plain', 'GET fw marker', 'GET res marker', 'POST error',
                         'POST error +marker'):
                expected[name, what] = (200, read)
            # MSR-B2 (FR45): 19 -> 21. M1 has no agreed amount here, so before FR45 neither
            # the page nor the writer read a sum; now the page reads the totals once for
            # the state check (shared with the warning and the writer's pre-upload check)
            # and the writer reads them again under the milestone lock (the race check).
            expected[name, 'POST save'] = expected[name, 'POST save +marker'] = (302, 21)
        self.assertEqual(got, expected)
