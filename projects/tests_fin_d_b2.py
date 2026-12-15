"""
FIN-D-B2 — the Finance Head's money block on the Finance dashboard (/finance/), from the
Finance Head page's own blocks and data (Zuber, 14-15 Dec 2026: D3, D13, D14, D17;
pre-flight answers 1-10).

WHAT THIS PINS
    Order (D3)        for the Finance Head: Do now, Money in and out (period line, switch,
                      tiles, Incoming, Outgoing, 8-week chart), Projects by type, Net, Who
                      recorded what, trust checks, Everything else. Plain Finance: none of
                      the money blocks, no Alpine, no Head styles.
    No list (D13)     no "Every item" section, no form.
    Trust links (D14) on the dashboard: /finance/head/?period=<p>&check=<key>#items and
                      the "on the Finance Head page" intro (answers 2, 3); on the Finance
                      Head page: unchanged.
    Period (P6)       ?period=fy / 30d change the block's labels; bad -> month; the Do now
                      and type cards are the same whatever the period.
    Parity            each block on the dashboard is the very markup the Finance Head page
                      draws for the same period (figures, H4 / H21 / H37 wording), with no
                      payments and with payments.
    Head page         byte-for-byte: the page equals its own template with the includes
                      pasted back inline. PASSES ON THE OLD CODE TOO (no behaviour change;
                      the 48-capture before/after diff in the report is the real guard).
    No BD set (P8)    the Residential card and the trust check show one number (answer 8:
                      the same function on both sides, so this also passes on old code).
    Wording           card 1 at 0 "Nothing to confirm"; card 4 and the RESCO card's
                      "Approved, to pay" read "Nothing approved to pay" when requests exist
                      but none is approved; H21 when none exists (answer 9).
    Queries           the Head: 25 off / 28 on, fixed across 3 / 30 sites and 0 / 10
                      payments; plain Finance 14 / 15 (tests_finance_dashboard pins it too).

Run with:
    python manage.py test projects.tests_fin_d_b2 --settings=solarpms.test_settings
"""
import re
from pathlib import Path

from django.db import connection
from django.template import engines
from django.test.utils import CaptureQueriesContext

from .models import PaymentRequest
from .tests_finance_dashboard import H21, OFF, ON, URL, DashboardFixture

HEAD_URL = '/finance/head/'
TEMPLATES = Path(__file__).resolve().parent / 'templates'
INCLUDE = re.compile(r'\{% include "(projects/includes/[a-z_]+\.html)" %\}')
CSRF = [(re.compile(r'name="csrfmiddlewaretoken" value="[^"]+"'), 'name="csrfmiddlewaretoken" value="X"'),
        (re.compile(r'"X-CSRFToken": "[^"]+"'), '"X-CSRFToken": "X"')]
NOTHING_APPROVED = 'Nothing approved to pay'
DASH_INTRO = 'A count opens its items on the Finance Head page.'
HEAD_INTRO = 'A count opens its items in the list below.'

# The Head's blocks on the dashboard, top to bottom (D3, answer 5), by a mark each draws.
ORDER = ['id="h-do-now"', 'id="h-money"', 'data-period-line', 'aria-label="Period"',
         'id="kpis"', 'id="incoming"', 'id="outgoing"', 'id="weekly"', 'id="h-types"',
         'id="net"', 'id="who"', 'id="trust"', 'id="h-else"']
HEAD_ONLY = ['id="h-money"', 'data-period-line', 'aria-label="Period"', 'id="kpis"',
             'id="incoming"', 'id="outgoing"', 'id="weekly"', 'id="net"', 'id="who"',
             'id="trust"', 'alpinejs', '--fh-in', 'finance-head-trust']


def _normal(html):
    for rx, sub in CSRF:
        html = rx.sub(sub, html)
    return html


def _between(html, start, end, after=None):
    """`html` from `start` to the first `end` (inclusive) found after `after` (or after
    `start`). Fails loudly when a mark is missing."""
    i = html.index(start)
    j = html.index(end, html.index(after, i) if after else i)
    return html[i:j + len(end)]


class B2Fixture(DashboardFixture):

    def html(self, profile, url=URL):
        response = self.client_for(profile).get(url)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def no_amount_site(self):
        """A site whose M1 has no amount, so the "Amount not set" check counts > 0 and is
        drawn as a link."""
        site = self.site()
        self.milestone(site, 'M1')
        return site


# ---------------------------------------------------------------------------
# Who sees what, and in which order (D3, D13)
# ---------------------------------------------------------------------------

class OrderTests(B2Fixture):

    def test_the_head_sees_every_block_in_the_d3_order(self):
        for setting in (OFF, ON):
            with setting, self.subTest(switch=setting.options):
                html = self.html(self.head)
                positions = [html.index(mark) for mark in ORDER]
                self.assertEqual(positions, sorted(positions))
                self.assertEqual(html.count('data-tile='), 7)  # D17: the 7 tiles

    def test_plain_finance_sees_none_of_it(self):
        for setting in (OFF, ON):
            with setting, self.subTest(switch=setting.options):
                html = self.html(self.finance, URL + '?period=fy')
                for mark in HEAD_ONLY:
                    self.assertNotIn(mark, html)
                for mark in ('id="h-do-now"', 'id="h-types"', 'id="h-else"'):
                    self.assertIn(mark, html)

    def test_no_every_item_list_and_no_form(self):
        html = self.html(self.head)
        self.assertNotIn('id="items"', html)
        self.assertNotIn('fhi:start', html)
        page = html.split('id="finance-dashboard"')[1].split('id="blockTaskModal"')[0]
        self.assertNotIn('<form', page)


# ---------------------------------------------------------------------------
# Trust-check links (D14, answers 2 and 3)
# ---------------------------------------------------------------------------

class TrustLinkTests(B2Fixture):

    def links(self, html):
        return re.findall(r'href="([^"]*)" data-check-link', html)

    def test_dashboard_links_open_the_finance_head_list_at_this_period(self):
        self.no_amount_site()
        for period in ('month', 'fy'):
            with self.subTest(period=period):
                html = self.html(self.head, f'{URL}?period={period}')
                links = self.links(html)
                self.assertIn(f'/finance/head/?period={period}&amp;check=no_amount#items', links)
                for href in links:
                    self.assertTrue(href.startswith(f'/finance/head/?period={period}&amp;check='))
                self.assertIn(DASH_INTRO, html)
                self.assertNotIn(HEAD_INTRO, html)

    def test_the_finance_head_page_links_are_unchanged(self):
        self.no_amount_site()
        html = self.html(self.head, HEAD_URL + '?period=fy')
        self.assertIn('?period=fy&amp;check=no_amount#items', self.links(html))
        for href in self.links(html):
            self.assertTrue(href.startswith('?period=fy&amp;check='))
        self.assertIn(HEAD_INTRO, html)
        self.assertNotIn(DASH_INTRO, html)


# ---------------------------------------------------------------------------
# The period switch (P6)
# ---------------------------------------------------------------------------

class PeriodTests(B2Fixture):

    def get(self, query):
        response = self.client_for(self.head).get(URL + query)
        self.assertEqual(response.status_code, 200)
        return response

    def period_line(self, response):
        return re.search(r'data-period-line>([^<]*)<', response.content.decode()).group(1)

    def test_the_switch_changes_the_blocks_labels(self):
        self.populate(self.site())
        month, fy, last30 = self.get(''), self.get('?period=fy'), self.get('?period=30d')
        self.assertTrue(self.period_line(month).startswith('This month: '))
        self.assertTrue(self.period_line(fy).startswith('FY to date: '))
        self.assertTrue(self.period_line(last30).startswith('Last 30 days: '))
        self.assertIn('aria-current="true" data-period="fy"', fy.content.decode())
        self.assertNotEqual(month.context['tiles'][0]['detail'],
                            fy.context['tiles'][0]['detail'])

    def test_a_bad_period_is_month(self):
        bogus, month = self.get('?period=bogus'), self.get('')
        self.assertEqual(bogus.context['period'], 'month')
        self.assertEqual(self.period_line(bogus), self.period_line(month))

    def test_the_cards_are_the_same_whatever_the_period(self):
        self.populate(self.site())
        base = self.get('')
        for query in ('?period=fy', '?period=30d', '?period=bogus'):
            with self.subTest(query=query):
                other = self.get(query)
                self.assertEqual(other.context['cards'], base.context['cards'])
                self.assertEqual(other.context['type_cards'], base.context['type_cards'])


# ---------------------------------------------------------------------------
# Parity with the Finance Head page: same markup, same figures, same empty states
# ---------------------------------------------------------------------------

class ParityTests(B2Fixture):

    def blocks(self, html, dashboard):
        trust = _between(html, '<section class="fht-box" id="trust"', '</section>')
        if dashboard:
            # The two differences answers 2 and 3 ask for, and nothing else.
            trust = trust.replace('href="/finance/head/?', 'href="?').replace(DASH_INTRO,
                                                                               HEAD_INTRO)
        return {
            'money': _between(html, '<div class="ctrl">', '</section>', after='id="weekly"'),
            'net': _between(html, '<section id="net"', '</section>'),
            'who': _between(html, '<section class="fht-box" id="who"', '</section>'),
            'trust': trust,
        }

    def compare(self):
        for setting in (OFF, ON):
            for period in ('month', '30d', 'fy'):
                with setting, self.subTest(switch=setting.options, period=period):
                    dash = self.blocks(self.html(self.head, f'{URL}?period={period}'), True)
                    head = self.blocks(self.html(self.head, f'{HEAD_URL}?period={period}'),
                                       False)
                    self.assertEqual(dash, head)

    def test_same_blocks_with_no_payment_requests(self):
        self.populate(self.site(), payments=False)
        self.no_amount_site()
        self.compare()
        # H21 / H37 read as on the Finance Head page (the comparison above proves "as";
        # this proves they are there).
        html = self.html(self.head)
        self.assertIn(f'data-outgoing-empty>{H21}</div>', html)
        self.assertIn('Money out is not recorded in PMS yet.', html)
        self.assertIn('amount not set on', html)  # H4

    def test_same_blocks_with_payment_requests(self):
        self.populate(self.site())
        self.order_payment([self.site('OPEX')], project_type='OPEX')
        self.compare()
        self.assertNotIn('data-outgoing-empty', self.html(self.head))


# ---------------------------------------------------------------------------
# The Finance Head page: byte-for-byte (P5; passes on the old code too)
# ---------------------------------------------------------------------------

class HeadPageUnchangedTests(B2Fixture):

    def flattened(self):
        """finance_head.html with each include tag replaced by its file's text: the page as
        it was written before the blocks were moved out."""
        source = (TEMPLATES / 'projects' / 'finance_head.html').read_text(encoding='utf-8')
        return INCLUDE.sub(lambda m: (TEMPLATES / m.group(1)).read_text(encoding='utf-8'),
                           source)

    def test_the_page_equals_its_template_with_the_includes_inline(self):
        self.populate(self.site())
        self.no_amount_site()
        flat = engines['django'].from_string(self.flattened())
        for profile in (self.head, self.ceo, self.sysadmin):
            for setting in (OFF, ON):
                for query in ('', '?period=fy', '?period=month&check=no_amount'):
                    with setting, self.subTest(user=profile.role, switch=setting.options,
                                               query=query):
                        response = self.client_for(profile).get(HEAD_URL + query)
                        self.assertEqual(response.status_code, 200)
                        expected = flat.render(response.context[0].flatten(),
                                               response.wsgi_request)
                        self.assertEqual(_normal(response.content.decode()), _normal(expected))

    def test_no_include_ends_with_a_newline(self):
        # The include tag's own line supplies the newline the moved text ended with; a file
        # ending in one would add a line to the Finance Head page.
        source = (TEMPLATES / 'projects' / 'finance_head.html').read_text(encoding='utf-8')
        names = INCLUDE.findall(source)
        # fh_styles, fh_money, fh_net and fht (FIN-D-B2), and since FIN-D-B3c the fifth:
        # fhi, the shared item list ("Every item"), also drawn on /finance/residential/items/.
        self.assertEqual(len(names), 5)
        for name in names:
            with self.subTest(include=name):
                self.assertFalse((TEMPLATES / name).read_bytes().endswith(b'\n'))

    def test_markers_and_wrappers_stay_in_the_page(self):
        html = self.html(self.head, HEAD_URL)
        for mark in ('<!-- fh:start -->\n<div class="sd" id="finance-head">',
                     '</div>\n<!-- fh:end -->', '<!-- fht:start -->\n<div class="sd" id="finance-head-trust">',
                     '</div>\n<!-- fht:end -->', '<!-- fhi:start -->', '<!-- fhi:end -->'):
            self.assertIn(mark, html)
        # The required CSS order: sd_base, the page's inline rules, sd_queue.
        self.assertLess(html.index('sd_base.css'), html.index('--fh-in'))
        self.assertLess(html.index('--fh-in'), html.index('sd_queue.css'))

    def test_the_dashboard_loads_the_head_rules_in_the_same_order(self):
        html = self.html(self.head)
        self.assertLess(html.index('sd_base.css'), html.index('.sd .fd-grid'))
        self.assertLess(html.index('.sd .fd-grid'), html.index('--fh-in'))
        self.assertLess(html.index('--fh-in'), html.index('sd_queue.css'))
        self.assertIn('alpinejs@3.14.8', html)


# ---------------------------------------------------------------------------
# "No BD set" (P8, answer 8; passes on the old code too)
# ---------------------------------------------------------------------------

class NoBdTests(B2Fixture):

    def card_figure(self, html):
        return int(re.search(r'<dt>No BD set</dt><dd class="num">(\d+)</dd>', html).group(1))

    def check_count(self, html):
        return int(re.search(r'data-check="no_bd"[^>]*>\s*<span class="fht-n" data-check-count>'
                             r'(\d+)</span>', html).group(1))

    def test_card_and_check_show_one_number(self):
        self.populate(self.site(), payments=False)
        self.populate(self.site('Residential', status='Draft'), payments=False)
        with ON:
            dash = self.html(self.head)
            head_page = self.html(self.head, HEAD_URL)
            plain = self.html(self.finance)
        self.assertEqual(self.card_figure(dash), 2)
        self.assertEqual(self.card_figure(dash), self.check_count(dash))
        self.assertEqual(self.check_count(dash), self.check_count(head_page))
        self.assertEqual(self.card_figure(plain), self.check_count(head_page))
        with OFF:
            self.assertEqual(self.card_figure(self.html(self.head)), 2)


# ---------------------------------------------------------------------------
# Card wording (answer 9)
# ---------------------------------------------------------------------------

class WordingTests(B2Fixture):

    def test_card_1_at_zero_says_nothing_to_confirm(self):
        card = self.cards()['advances']
        self.assertEqual((card['count'], card['context']), (0, 'Nothing to confirm'))

    def test_card_1_above_zero_keeps_its_context(self):
        self.populate(self.site(), payments=False)
        self.assertNotEqual(self.cards()['advances']['context'], 'Nothing to confirm')

    def test_requests_but_none_approved(self):
        self.order_payment([self.site()], status=PaymentRequest.PENDING_APPROVAL)
        cards, types = self.cards(), self.type_cards()
        self.assertEqual((cards['to_pay']['count'], cards['to_pay']['context']),
                         (0, NOTHING_APPROVED))
        self.assertEqual(dict(types['resco']['figures'])['Approved, to pay'], NOTHING_APPROVED)

    def test_approved_but_none_resco(self):
        self.order_payment([self.site()])
        resco = dict(self.type_cards()['resco']['figures'])
        self.assertEqual(resco['Approved, to pay'], NOTHING_APPROVED)
        # FIN-D-B4a (D24 follow-up, Zuber 15 Dec): the same rule as "Approved, to pay".
        self.assertEqual(resco['Awaiting approval'], 'Nothing awaiting approval')
        self.assertEqual(self.cards()['to_pay']['context'], '₹1,00,000 · Residential 1')

    def test_no_requests_at_all_is_still_h21(self):
        cards, types = self.cards(), self.type_cards()
        self.assertEqual(cards['to_pay']['context'], H21)
        self.assertEqual(types['resco']['money_note'], H21)
        self.assertEqual(types['resco']['figures'], [])


# ---------------------------------------------------------------------------
# Queries: fixed for the Head, unchanged for plain Finance
# ---------------------------------------------------------------------------

class QueryCountTests(B2Fixture):

    def add_sites(self, n):
        """n sites, every third a test site, a third of the rest RESCO, each with every
        list's rows but no payment request (B1's fixture)."""
        for i in range(n):
            site = self.site('OPEX' if i % 3 == 1 else 'Residential', is_test=(i % 3 == 0))
            self.populate(site, payments=False)

    def count(self, profile):
        client = self.client_for(profile)
        client.get(URL)  # warm the session
        with CaptureQueriesContext(connection) as ctx:
            response = client.get(URL + '?period=fy')
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries)

    def measure(self, result, sites, payments):
        for on, setting in ((True, ON), (False, OFF)):
            for who, profile in (('finance', self.finance), ('head', self.head)):
                with setting:
                    result[(who, on, sites, payments)] = self.count(profile)

    def test_fixed_for_the_head_and_unchanged_for_plain_finance(self):
        result = {}
        self.add_sites(3)
        self.measure(result, 3, 0)
        self.add_sites(27)
        self.measure(result, 30, 0)
        real, test_site = self.site(), self.site(is_test=True)
        for i in range(10):
            p = self.order_payment([test_site] if i % 2 else [real, test_site],
                                   project_type=('Residential', 'OPEX')[i % 2], days_ago=i + 1)
            self.approve(p, days_ago=i + 1)
        self.measure(result, 30, 10)
        print('\nFIN-D-B2 queries: ' + ', '.join(
            f'{who} {"on" if on else "off"} {s} sites/{p} payments={n}'
            for (who, on, s, p), n in sorted(result.items())))
        expected = {('finance', False): 14, ('finance', True): 15,
                    ('head', False): 25, ('head', True): 28}
        for (who, on, s, p), n in result.items():
            with self.subTest(who=who, switch=on, sites=s, payments=p):
                self.assertEqual(n, expected[(who, on)])
