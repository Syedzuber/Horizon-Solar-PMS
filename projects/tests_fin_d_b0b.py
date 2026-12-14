"""
FIN-D-B0b — Finance work's "Milestones to act on" can show M1 advances only
(?focus=milestones&kind=advance) or M2/M3 due only (?focus=milestones&kind=invoice), so the
Finance dashboard's cards 1 and 2 (FIN-D-B1) open exactly the rows they count (Zuber,
14 Dec 2026: D2, D8/D11; pre-flight answers Q1-Q4).

WHAT THIS PINS
    Lists      kind=advance lists only M1 rows, kind=invoice only M2/M3 due rows, neither
               lists both; the heading count is the cut list's
    Tiles      every tile's value and second line are the same with and without kind
    Cleaning   kind=bogus, and kind without focus=milestones (none, or another section),
               are dropped: every row shows (Q1)
    Display    the pill "Showing: … · Show all milestones" (Q2); the not-yet-due line is
               hidden under kind=advance and kept under kind=invoice; the empty messages
               (Q4); the search box carries kind, "Show everything" clears it
    Tile links each milestone tile links with its own kind and is pressed only when its own
               kind is the filter; focus=milestones with no kind presses neither; other
               tiles drop kind (Q3)
    Return     kind travels in the rows' FIN-M-RT marker, in the card's hidden rq, and a
               save from a filtered row comes back to the filtered list (no change outside
               views_finance_work.py)
    Queries    13 off / 14 on at 3 and 30 sites and 0 and 10 payments, with and without kind

Tests marked [changed] fail on the code before FIN-D-B0b; the rest pin behaviour that must
not move (tile values, query counts).

The page has no pagination; the links kind must survive are the tiles, the search form,
"Show all milestones", "Show everything" and the rows' return marker.

Run with:
    python manage.py test projects.tests_fin_d_b0b --settings=solarpms.test_settings
"""
import html as html_lib
import re
from decimal import Decimal
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.db import connection
from django.http import QueryDict
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .models import PaymentMilestone, Task
from .tests_fin_d_b0a import OFF, ON, B0aFixture
from .tests_finance_work import HANDOVER, PO_BC, URL, FinanceWorkFixture
from .views_finance_work import _clean_params, finance_work_return

M1_ONLY = URL + '?focus=milestones&kind=advance'
M2M3_ONLY = URL + '?focus=milestones&kind=invoice'
ALL_MILESTONES = URL + '?focus=milestones'
M1_TILE, M2M3_TILE = 'M1 advances to confirm', 'M2/M3 due to invoice'


class KindFixture(FinanceWorkFixture):
    """Two sites. A: a Pending M1, a due M2 (trigger Done) and a not-yet-due M3 (trigger In
    Progress). B: a Pending M1, a due M2 with no trigger task, and an invoiced M3. So the
    to-act list holds 2 advances and 2 invoices, with 1 not yet due."""

    def setUp(self):
        super().setUp()
        self.a, self.b = self.site(), self.site()
        self.a_m1 = self.milestone(self.a, 'M1')
        self.a_m2 = self.milestone(self.a, 'M2', amount=Decimal('150000'))
        self.trigger(self.a, PO_BC)
        self.a_m3 = self.milestone(self.a, 'M3')
        self.trigger(self.a, HANDOVER, status=Task.IN_PROGRESS)
        self.b_m1 = self.milestone(self.b, 'M1')
        self.b_m2 = self.milestone(self.b, 'M2')
        self.b_m3 = self.milestone(self.b, 'M3', status=PaymentMilestone.INVOICED,
                                   invoice_amount=Decimal('1000'), invoice_date=self.today)
        self.advances = {self.a_m1.pk, self.b_m1.pk}
        self.invoices = {self.a_m2.pk, self.b_m2.pk}

    def rows(self, ctx):
        return {r.milestone.pk for r in ctx['to_act']}

    def html(self, url):
        return self.get(self.finance, url).content.decode()

    def milestone_section(self, url):
        page = self.html(url)
        return page.split('id="sec-milestones"', 1)[1].split('</section>', 1)[0]


# ---------------------------------------------------------------------------
# The list follows kind; the tiles do not
# ---------------------------------------------------------------------------

class ListTests(KindFixture):

    def test_kind_advance_lists_only_m1_rows(self):  # [changed]
        ctx = self.ctx(url=M1_ONLY)
        self.assertEqual(self.rows(ctx), self.advances)
        self.assertEqual({r.kind for r in ctx['to_act']}, {'advance'})

    def test_kind_invoice_lists_only_m2_m3_due_rows(self):  # [changed]
        ctx = self.ctx(url=M2M3_ONLY)
        self.assertEqual(self.rows(ctx), self.invoices)
        self.assertEqual({r.kind for r in ctx['to_act']}, {'invoice'})

    def test_no_kind_lists_both(self):
        for url in (URL, ALL_MILESTONES):
            with self.subTest(url=url):
                self.assertEqual(self.rows(self.ctx(url=url)), self.advances | self.invoices)

    def test_the_heading_count_is_the_cut_lists(self):  # [changed]
        section = self.milestone_section(M1_ONLY)
        self.assertRegex(section, r'id="h-milestones">[^<]*<span class="qn num">2</span>')
        self.assertEqual(section.count('data-kind="advance"'), 2)
        self.assertNotIn('data-kind="invoice"', section)

    def test_kind_and_search_cut_together(self):  # [changed]
        ctx = self.ctx(url=M1_ONLY + '&q=' + self.a.project_id)
        self.assertEqual(self.rows(ctx), {self.a_m1.pk})


class TileTests(KindFixture):

    def figures(self, url):
        return [(t['label'], t['value'], t['detail']) for t in self.ctx(url=url)['tiles']]

    def test_every_tile_reads_the_same_with_and_without_kind(self):
        bare = self.figures(URL)
        self.assertEqual(dict((label, v) for label, v, _ in bare)[M1_TILE], 2)
        self.assertEqual(dict((label, v) for label, v, _ in bare)[M2M3_TILE], 2)
        for url in (ALL_MILESTONES, M1_ONLY, M2M3_ONLY, URL + '?focus=milestones&kind=bogus'):
            with self.subTest(url=url):
                self.assertEqual(self.figures(url), bare)

    def test_every_other_section_is_unchanged(self):
        """kind only cuts to_act; the invoiced rows (the one other section that a
        focus=milestones page computes into its context) are the same."""
        invoiced = {r.milestone.pk for r in self.ctx(url=ALL_MILESTONES)['invoiced']}
        for url in (M1_ONLY, M2M3_ONLY):
            with self.subTest(url=url):
                ctx = self.ctx(url=url)
                self.assertEqual({r.milestone.pk for r in ctx['invoiced']}, invoiced)
                self.assertEqual(ctx['not_due'], 1)


# ---------------------------------------------------------------------------
# Q1: kind is kept only with focus=milestones and a known value
# ---------------------------------------------------------------------------

class CleaningTests(KindFixture):

    def test_bogus_kind_is_dropped_and_every_row_shows(self):  # [changed]
        ctx = self.ctx(url=URL + '?focus=milestones&kind=bogus')
        self.assertEqual(ctx['params']['kind'], '')
        self.assertEqual(self.rows(ctx), self.advances | self.invoices)

    def test_kind_without_the_milestones_focus_is_dropped(self):  # [changed]
        for query in ('?kind=advance', '?focus=invoiced&kind=advance',
                      '?focus=receipts&kind=invoice', '?focus=payments&kind=advance'):
            with self.subTest(query=query):
                ctx = self.ctx(url=URL + query)
                self.assertEqual(ctx['params']['kind'], '')
                self.assertEqual(self.rows(ctx), self.advances | self.invoices)

    def test_clean_params_rule(self):  # [changed]
        for query, kind in (('focus=milestones&kind=advance', 'advance'),
                            ('focus=milestones&kind=invoice', 'invoice'),
                            ('focus=milestones&kind=invoiced', ''),
                            ('focus=milestones&kind=ADVANCE', ''),
                            ('focus=bogus&kind=advance', ''),
                            ('kind=advance', '')):
            with self.subTest(query=query):
                self.assertEqual(_clean_params(QueryDict(query))['kind'], kind)

    def test_without_kind_the_query_string_is_what_it_was(self):  # [changed]: reads params['kind']
        """kind is added last and left out when empty, so every link built without it is
        unchanged (tests_finance_return pins q=…&focus=…&ptype=…)."""
        self.assertEqual(finance_work_return(
            {'return': 'finance_work', 'rq': 'q=RN2&focus=milestones&ptype=OPEX'},
            self.finance.user)['rq'], 'q=RN2&focus=milestones&ptype=OPEX')
        self.assertEqual(
            _clean_params(QueryDict('q=RN2&focus=milestones&ptype=OPEX'))['kind'], '')


# ---------------------------------------------------------------------------
# Q2 and Q4: what the section says; Q3: the tile links
# ---------------------------------------------------------------------------

class DisplayTests(KindFixture):

    def test_the_pill_and_its_show_all_link(self):  # [changed]
        for url, words in ((M1_ONLY, 'Showing: M1 advances only'),
                           (M2M3_ONLY, 'Showing: M2/M3 due to invoice only')):
            with self.subTest(url=url):
                section = self.milestone_section(url)
                self.assertIn(words, section)
                link = re.search(r'href="([^"]*)" data-all-milestones>Show all milestones<',
                                 section)
                self.assertIsNotNone(link)
                self.assertEqual(html_lib.unescape(link.group(1)), '?focus=milestones')

    def test_show_all_milestones_keeps_the_search(self):  # [changed]
        ctx = self.ctx(url=M1_ONLY + '&q=FW')
        self.assertEqual(ctx['all_milestones_href'], '?q=FW&focus=milestones')

    def test_no_pill_without_kind(self):
        for url in (URL, ALL_MILESTONES, URL + '?focus=milestones&kind=bogus'):
            with self.subTest(url=url):
                self.assertNotIn('data-kind-filter', self.html(url))

    def test_not_yet_due_line_shows_under_invoice_not_under_advance(self):  # [changed]
        self.assertNotIn('data-not-due', self.milestone_section(M1_ONLY))
        under_invoice = self.milestone_section(M2M3_ONLY)
        self.assertIn('data-not-due', under_invoice)
        self.assertIn('1 more M2/M3 not yet due', under_invoice)
        self.assertIn('data-not-due', self.milestone_section(ALL_MILESTONES))

    def test_empty_messages_name_the_filter(self):  # [changed]
        PaymentMilestone.objects.filter(
            pk__in=self.advances | self.invoices).update(status=PaymentMilestone.RECEIVED)
        self.assertIn('No M1 advance to confirm.', self.milestone_section(M1_ONLY))
        self.assertIn('No M2/M3 invoice due.', self.milestone_section(M2M3_ONLY))
        self.assertIn('No milestone to act on matches this search.',
                      self.milestone_section(M1_ONLY + '&q=nothing-like-this'))
        self.assertIn('Nothing to act on', self.milestone_section(ALL_MILESTONES))

    def test_the_search_box_carries_kind_and_show_everything_clears_it(self):  # [changed]
        page = self.html(M1_ONLY + '&q=FW')
        self.assertIn('<input type="hidden" name="kind" value="advance">', page)
        self.assertEqual(self.ctx(url=M1_ONLY + '&q=FW')['clear_href'], '?')
        self.assertNotIn('name="kind"', self.html(ALL_MILESTONES))


class TileLinkTests(KindFixture):

    def tiles(self, url):
        return {t['label']: t for t in self.ctx(url=url)['tiles']}

    def test_each_milestone_tile_links_with_its_own_kind(self):  # [changed]
        for url in (URL, ALL_MILESTONES):
            with self.subTest(url=url):
                tiles = self.tiles(url)
                self.assertEqual(tiles[M1_TILE]['href'], '?focus=milestones&kind=advance')
                self.assertEqual(tiles[M2M3_TILE]['href'], '?focus=milestones&kind=invoice')
                # Q3: focus=milestones with no kind presses neither.
                self.assertFalse(tiles[M1_TILE]['active'])
                self.assertFalse(tiles[M2M3_TILE]['active'])

    def test_only_the_matching_tile_is_pressed_and_a_second_click_shows_everything(self):  # [changed]
        tiles = self.tiles(M1_ONLY)
        self.assertTrue(tiles[M1_TILE]['active'])
        self.assertEqual(tiles[M1_TILE]['href'], '?')
        self.assertFalse(tiles[M2M3_TILE]['active'])
        self.assertEqual(tiles[M2M3_TILE]['href'], '?focus=milestones&kind=invoice')
        tiles = self.tiles(M2M3_ONLY)
        self.assertTrue(tiles[M2M3_TILE]['active'])
        self.assertEqual(tiles[M2M3_TILE]['href'], '?')
        self.assertEqual(tiles[M1_TILE]['href'], '?focus=milestones&kind=advance')
        page = self.html(M2M3_ONLY)
        self.assertEqual(page.count('aria-pressed="true"'), 1)

    def test_other_tiles_drop_kind_and_keep_the_search(self):  # [changed]
        tiles = self.tiles(M1_ONLY + '&q=FW')
        self.assertEqual(tiles['Invoiced, awaiting payment']['href'], '?q=FW&focus=invoiced')
        self.assertEqual(tiles['Receipts with damage']['href'], '?q=FW&focus=receipts')
        self.assertEqual(tiles['Payments awaiting approval']['href'], '?q=FW&focus=payments')
        self.assertEqual(tiles[M2M3_TILE]['href'], '?q=FW&focus=milestones&kind=invoice')


# ---------------------------------------------------------------------------
# FIN-M-RT: kind survives a save and return
# ---------------------------------------------------------------------------

@mock.patch('projects.views.notify')
class ReturnTests(KindFixture):

    def row_href(self, url, milestone):
        row = next(r for r in self.ctx(url=url)['to_act'] if r.milestone.pk == milestone.pk)
        return row.href

    def rq(self, href):
        return parse_qs(urlsplit(href).query)['rq'][0]

    def test_rows_carry_kind_in_the_marker(self, notify):  # [changed]
        self.assertEqual(self.rq(self.row_href(M1_ONLY, self.a_m1)),
                         'focus=milestones&kind=advance')
        self.assertEqual(self.rq(self.row_href(M2M3_ONLY, self.a_m2)),
                         'focus=milestones&kind=invoice')
        self.assertNotIn('kind', self.rq(self.row_href(ALL_MILESTONES, self.a_m1)))

    def test_the_marker_reader_keeps_kind_only_with_the_milestones_focus(self, notify):  # [changed]
        user = self.finance.user
        self.assertEqual(finance_work_return(
            {'return': 'finance_work', 'rq': 'focus=milestones&kind=advance'}, user)['rq'],
            'focus=milestones&kind=advance')
        for rq in ('focus=invoiced&kind=advance', 'kind=invoice',
                   'focus=milestones&kind=bogus'):
            with self.subTest(rq=rq):
                self.assertNotIn('kind', finance_work_return(
                    {'return': 'finance_work', 'rq': rq}, user)['rq'])

    def test_the_card_forms_carry_kind_in_the_hidden_rq(self, notify):  # [changed]
        page = self.get(self.finance, self.row_href(M1_ONLY, self.a_m1)).content.decode()
        self.assertIn('name="rq" value="focus=milestones&amp;kind=advance"', page)

    def test_a_save_from_an_m1_row_returns_to_the_m1_list(self, notify):  # [changed]
        """Open the M1 row's card from ?focus=milestones&kind=advance and save the Finance
        pencil without changing anything: back to the same filtered list."""
        page = self.get(self.finance, self.row_href(M1_ONLY, self.a_m1)).content.decode()
        rq = html_lib.unescape(re.search(r'name="rq" value="([^"]*)"', page).group(1))
        client = Client()
        client.force_login(self.finance.user)
        response = client.post(
            reverse('project_overview', args=[self.a.project_id]),
            {'action': 'update_milestone', 'milestone_pk': self.a_m1.pk,
             'milestone_description': self.a_m1.milestone_description or '',
             'return': 'finance_work', 'rq': rq})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], reverse('finance_work') + '?' + rq)
        self.assertEqual(response['Location'], M1_ONLY)
        # And the list it lands on is the M1 list.
        self.assertEqual(self.rows(self.ctx(url=response['Location'])), self.advances)

    def test_an_invoice_from_an_m2_row_returns_to_the_m2_m3_list(self, notify):  # [changed]
        href = self.row_href(M2M3_ONLY, self.a_m2)
        client = Client()
        client.force_login(self.finance.user)
        response = client.post(
            reverse('milestone_invoice', args=[self.a.project_id, self.a_m2.pk]),
            {'invoice_number': 'B0B-INV-1', 'invoice_date': self.today.isoformat(),
             'invoice_amount': '150000', 'return': 'finance_work', 'rq': self.rq(href)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], M2M3_ONLY)


# ---------------------------------------------------------------------------
# Queries: kind costs nothing
# ---------------------------------------------------------------------------

class QueryCountTests(B0aFixture):

    def add_sites(self, n):
        """n sites, every third a test site, each with every section's rows but no payment
        request (tests_fin_d_b0a's fixture)."""
        for i in range(n):
            self.populate(self.site(is_test=(i % 3 == 0)), payments=False)

    def count(self, url):
        client = Client()
        client.force_login(self.finance.user)
        client.get(url)  # warm the session
        with CaptureQueriesContext(connection) as ctx:
            response = client.get(url)
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries)

    def measure(self, result, sites, payments):
        for on, setting in ((True, ON), (False, OFF)):
            with setting:
                for label, url in (('none', URL), ('advance', M1_ONLY),
                                   ('invoice', M2M3_ONLY)):
                    result[(on, sites, payments, label)] = self.count(url)

    def test_13_off_14_on_at_3_and_30_sites_0_and_10_payments_with_and_without_kind(self):
        result = {}
        self.add_sites(3)
        self.measure(result, 3, 0)
        self.add_sites(27)
        self.measure(result, 30, 0)
        test_site, real = self.site(is_test=True), self.site()
        for i in range(10):
            self.order_payment([test_site] if i % 2 else [real, test_site], days_ago=i + 1)
        self.measure(result, 30, 10)
        print('\nFIN-D-B0b queries: ' + ', '.join(
            f'{"on" if on else "off"} {n} sites/{p} payments/kind={k}={q}'
            for (on, n, p, k), q in sorted(result.items())))
        self.assertEqual({q for (on, *_), q in result.items() if not on}, {13})
        self.assertEqual({q for (on, *_), q in result.items() if on}, {14})
