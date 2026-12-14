"""
GR-B1 — the Goods received page (/deliveries/received/), read only.

WHAT THIS PINS
    Access     Finance, SCM, CEO, Admin, System Admin open it (B1); PM, Project
               Coordinator, Site Engineer, Design, BD get 403; a deactivated profile gets
               403 and a deactivated login is sent to sign in; anonymous goes to login;
               POST is 405; the page has no POST form
    Links      "Open receipt and photos" only for roles that may read the challan
               (ruling B2(b)): Finance, SCM, Admin yes; CEO, System Admin no. The role
               test used equals user_can_view_delivery_challan() site by site. The link
               equals Finance work's link for the same receipt (P2)
    Scope      test, deleted and Cancelled sites never appear; Draft sites do (B3)
    Tabs       OPEX is labelled RESCO and is the default; CAPEX only when it has rows;
               each tab carries its count
    Filters    q (site code, DC number, GRN number), tender, vendor, received from / to,
               "Not yet received"; all in the URL, kept by tab and page links (B5)
    Grouping   tender by name, no-Program heading named after the tab and last; site by
               code; challan newest first; GRNs oldest first (B4); counts from the whole
               filtered set, not the page (B12)
    Pills      B7 incl. "Not received · nd late" by site_breakdown's rule
    Receipts   B8 no-GRN line; B9 before → after, damaged red, documents by type,
               withdrawn counted for SCM only, imported label, on-behalf reason, damage
               added and the damage Issue (open or closed)
    Money      no rupee sign on the page, no money column in any query (B10)
    Queries    the same count for 3 and 30 challans (B13)

Run with:
    python manage.py test projects.tests_goods_received --settings=solarpms.test_settings
"""
import re
from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .models import (DCLineDamagePhoto, DCLineItem, DeliveryChallan,
                     DeliveryChallanAttachment, GoodsReceipt, GoodsReceiptLine, Issue,
                     Program, Project, UserProfile, Vendor, GOODS_RECEIPT_CORRECTION,
                     GOODS_RECEIPT_IMPORTED, GOODS_RECEIPT_RECEIPT)
from .permissions import (user_can_view_delivery_challan, user_can_view_goods_received,
                          user_can_view_project, user_has_dc_read_role)
from .tests_finance_work import _profile
from .views_finance_work import _receipt_rows
from .views_goods_received import PAGE_SIZE, goods_received_context, receipt_href
from .views_site_dashboard import _more_links

URL = '/deliveries/received/'


class GoodsReceivedFixture(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.finance = _profile('gr_fin', 'Finance')
        cls.scm = _profile('gr_scm', 'SCM')
        cls.ceo = _profile('gr_ceo', 'CEO')
        cls.admin = _profile('gr_admin', 'Admin')
        cls.sysadmin = _profile('gr_sysadmin', 'System Admin')
        cls.pm = _profile('gr_pm', 'PM')
        cls.coord = _profile('gr_coord', 'Project Coordinator')
        cls.se = _profile('gr_se', 'Site Engineer')
        cls.design = _profile('gr_design', 'Design')
        cls.bd = _profile('gr_bd', 'BD')
        cls.vendor = Vendor.objects.create(name='Surya Modules', contact_person='S',
                                           phone='9000000001')
        cls.other_vendor = Vendor.objects.create(name='Ample Cables', contact_person='A',
                                                 phone='9000000002')
        cls.beta = Program.objects.create(name='Beta Tender', program_type='OPEX',
                                          client_name='C', status='Active',
                                          short_tender_code='BETA')
        cls.alpha = Program.objects.create(name='Alpha Tender', program_type='OPEX',
                                           client_name='C', status='Active',
                                           short_tender_code='ALPHA')

    _seq = 0

    def setUp(self):
        self.today = timezone.localdate()

    # -- builders ----------------------------------------------------------

    def site(self, project_type='OPEX', program='alpha', code=None, city='Delhi',
             status='Active', **fields):
        GoodsReceivedFixture._seq += 1
        n = GoodsReceivedFixture._seq
        if project_type != 'OPEX':
            program = None
        program = getattr(self, program) if isinstance(program, str) else program
        return Project.objects.create(
            project_id=f'GR-{n:03d}', site_code=code if project_type == 'OPEX' else None,
            customer_name=f'Customer {n}', customer_phone='9876543210', site_address='1 Road',
            city=city, project_type=project_type, status=status, program=program,
            assigned_pm=self.pm, **fields)

    def dc(self, site, number=None, *, days_ago=0, status=DeliveryChallan.EXPECTED,
           expected_in=None, vendor='vendor', lines=(('Solar module', 10),)):
        GoodsReceivedFixture._seq += 1
        challan = DeliveryChallan.objects.create(
            project=site, vendor=getattr(self, vendor) if vendor else None,
            dc_number=number or f'DC-{GoodsReceivedFixture._seq}',
            dc_date=self.today - timedelta(days=days_ago), status=status,
            expected_delivery_date=(self.today + timedelta(days=expected_in)
                                    if expected_in is not None else None),
            created_by=self.scm)
        challan.items = [DCLineItem.objects.create(challan=challan, boq_category='BOS',
                                                   item_description=desc,
                                                   ordered_quantity=Decimal(qty), unit='Nos')
                         for desc, qty in lines]
        return challan

    def grn(self, challan, *, days_ago=0, kind=GOODS_RECEIPT_RECEIPT, lines=None, reason='',
            recorded_by='se'):
        """`lines` = [(received_after, damaged_after, received_before, damaged_before)] per
        DC line in order; default: every line received in full, no damage."""
        receipt = GoodsReceipt.objects.create(
            challan=challan, kind=kind, receipt_date=self.today - timedelta(days=days_ago),
            recorded_by=None if kind == GOODS_RECEIPT_IMPORTED else getattr(self, recorded_by),
            on_behalf_reason=reason)
        lines = lines or [(item.ordered_quantity, 0, None, None) for item in challan.items]
        for item, (received, damaged, received_before, damaged_before) in zip(challan.items,
                                                                              lines):
            GoodsReceiptLine.objects.create(
                receipt=receipt, dc_line=item, received_after=Decimal(received),
                damaged_after=damaged,
                received_before=(Decimal(received_before) if received_before is not None
                                 else None),
                damaged_before=damaged_before, item_description=item.item_description,
                unit=item.unit, ordered_quantity=item.ordered_quantity)
        return receipt

    def doc(self, receipt, document_type, withdrawn=False):
        GoodsReceivedFixture._seq += 1
        # The CHECK dc_attachment_withdrawn_after_uploaded: upload a minute before now.
        fields = {'uploaded_at': timezone.now() - timedelta(minutes=1)}
        if withdrawn:
            fields.update({'withdrawn_at': timezone.now(), 'withdrawn_by': self.scm,
                           'withdrawn_reason': 'Shows the vendor rate'})
        return DeliveryChallanAttachment.objects.create(
            challan=receipt.challan, uploaded_by=self.se, original_name='f.jpg', bucket='b',
            path=f'grn/{GoodsReceivedFixture._seq}.jpg', size=10, mime='image/jpeg',
            no_prices_confirmed=True, receipt=receipt, document_type=document_type, **fields)

    def damage_issue(self, receipt, status=Issue.OPEN, title='2 modules cracked'):
        issue = Issue.objects.create(project=receipt.challan.project,
                                     delivery_challan=receipt.challan, title=title,
                                     status=status, raised_by=self.se)
        GoodsReceivedFixture._seq += 1
        DCLineDamagePhoto.objects.create(
            line=receipt.challan.items[0], issue=issue, receipt=receipt, uploaded_by=self.se,
            original_name='d.jpg', bucket='b', path=f'dmg/{GoodsReceivedFixture._seq}.jpg',
            size=10, mime='image/jpeg')
        return issue

    # -- reading -----------------------------------------------------------

    def get(self, profile, query=''):
        client = Client()
        client.force_login(profile.user)
        return client.get(URL + query)

    def ctx(self, profile=None, query=''):
        response = self.get(profile or self.finance, query)
        self.assertEqual(response.status_code, 200)
        return response.context

    @staticmethod
    def challans(ctx):
        """Every ChallanRow on the page, by challan pk, in page order."""
        return {c.challan.pk: c for t in ctx['groups'] for s in t.sites for c in s.challans}

    def receipt_row(self, ctx, receipt):
        return next(r for c in self.challans(ctx).values() for r in c.receipts
                    if r.receipt.pk == receipt.pk)


# ---------------------------------------------------------------------------
# Access (B1)
# ---------------------------------------------------------------------------

class AccessTests(GoodsReceivedFixture):

    def test_the_five_roles_open_the_page(self):
        for profile in (self.finance, self.scm, self.ceo, self.admin, self.sysadmin):
            with self.subTest(role=profile.role):
                self.assertEqual(self.get(profile).status_code, 200)

    def test_every_other_role_is_refused(self):
        for profile in (self.pm, self.coord, self.se, self.design, self.bd):
            with self.subTest(role=profile.role):
                self.assertEqual(self.get(profile).status_code, 403)

    def test_the_helper_by_role(self):
        for role, _label in UserProfile.ROLE_CHOICES:
            with self.subTest(role=role):
                profile = _profile(f'gr_r_{role.replace(" ", "_").lower()}', role)
                self.assertEqual(user_can_view_goods_received(profile.user),
                                 role in {'Finance', 'SCM', 'CEO', 'Admin', 'System Admin'})

    def test_a_deactivated_finance_user_reads_nothing(self):
        off_profile = _profile('gr_fin_off_profile', 'Finance')
        UserProfile.objects.filter(pk=off_profile.pk).update(is_active=False)
        off_profile.refresh_from_db()
        self.assertFalse(user_can_view_goods_received(off_profile.user))
        self.assertEqual(self.get(off_profile).status_code, 403)

        off_login = _profile('gr_fin_off_login', 'Finance')
        off_login.user.is_active = False
        off_login.user.save(update_fields=['is_active'])
        self.assertFalse(user_can_view_goods_received(off_login.user))
        # A deactivated login is not a session at all: sent to sign in, never shown data.
        response = self.get(off_login)
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response['Location'])

    def test_anonymous_goes_to_login_and_post_is_refused(self):
        response = Client().get(URL)
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response['Location'])
        client = Client()
        client.force_login(self.finance.user)
        self.assertEqual(client.post(URL).status_code, 405)

    def test_url_name_and_never_cache(self):
        self.assertEqual(reverse('goods_received'), URL)
        self.assertIn('no-cache', self.get(self.finance)['Cache-Control'])

    def test_the_page_has_no_post_form(self):
        self.dc(self.site())
        html = self.get(self.scm).content.decode()
        # This page's own markup only: base.html carries the site-wide "Block task" modal
        # (a POST form) on every page, which is not this page's.
        page = html.split('id="goods-received"', 1)[1].split('No rates, amounts', 1)[0]
        self.assertNotIn('method="post"', page.lower())
        self.assertIn('method="get"', page.lower())


# ---------------------------------------------------------------------------
# Ruling B2(b) — the receipt link
# ---------------------------------------------------------------------------

class ReceiptLinkTests(GoodsReceivedFixture):

    def setUp(self):
        super().setUp()
        self.dc_ = self.dc(self.site(code='S1'))
        self.receipt = self.grn(self.dc_, days_ago=1)

    def test_link_only_for_roles_that_read_challans(self):
        href = (reverse('delivery_challan_detail',
                        args=[self.dc_.project.project_id, self.dc_.pk])
                + '#' + self.receipt.number.lower())
        for profile in (self.finance, self.scm, self.admin):
            with self.subTest(role=profile.role):
                row = self.receipt_row(self.ctx(profile), self.receipt)
                self.assertEqual(row.href, href)
                self.assertContains(self.get(profile), 'Open receipt and photos')
        for profile in (self.ceo, self.sysadmin):
            with self.subTest(role=profile.role):
                self.assertIsNone(self.receipt_row(self.ctx(profile), self.receipt).href)
                self.assertNotContains(self.get(profile), 'Open receipt and photos')

    def test_role_test_equals_the_challan_read_rule_on_every_site(self):
        # The page asks only the role half; for the five roles it admits the project half
        # is True everywhere, so the two never disagree.
        sites = [self.dc_.project, self.site(project_type='Residential'),
                 self.site(program='beta', status='Draft')]
        for profile in (self.finance, self.scm, self.ceo, self.admin, self.sysadmin):
            for site in sites:
                with self.subTest(role=profile.role, site=site.project_id):
                    self.assertTrue(user_can_view_project(profile.user, site))
                    self.assertEqual(user_has_dc_read_role(profile.user),
                                     user_can_view_delivery_challan(profile.user, site))

    def test_link_equals_finance_works_link(self):
        finance_row = next(r for r in _receipt_rows(self.today, True)
                           if r.receipt.pk == self.receipt.pk)
        self.assertEqual(receipt_href(self.dc_, self.receipt), finance_row.href)
        self.assertEqual(self.receipt_row(self.ctx(), self.receipt).href, finance_row.href)

    def test_the_link_opens_for_finance(self):
        client = Client()
        client.force_login(self.finance.user)
        href = self.receipt_row(self.ctx(), self.receipt).href
        response = client.get(href.split('#')[0])
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'id="{self.receipt.number.lower()}"')


# ---------------------------------------------------------------------------
# Scope and tabs (B3)
# ---------------------------------------------------------------------------

class ScopeAndTabTests(GoodsReceivedFixture):

    def test_hidden_sites_never_appear_and_draft_does(self):
        live = self.dc(self.site(), 'DC-LIVE')
        draft = self.dc(self.site(status='Draft'), 'DC-DRAFT')
        test = self.dc(self.site(is_test=True), 'DC-TEST')
        deleted = self.dc(self.site(is_deleted=True), 'DC-DELETED')
        cancelled = self.dc(self.site(status='Cancelled'), 'DC-CANCELLED')
        for profile in (self.finance, self.ceo):
            with self.subTest(role=profile.role):
                ctx = self.ctx(profile)
                shown = set(self.challans(ctx))
                self.assertEqual(shown, {live.pk, draft.pk})
                html = self.get(profile).content.decode()
                for hidden in (test, deleted, cancelled):
                    self.assertNotIn(hidden.dc_number, html)

    def test_tabs_resco_default_and_capex_only_with_rows(self):
        self.dc(self.site())
        self.dc(self.site())
        self.dc(self.site(project_type='Residential'))
        ctx = self.ctx()
        self.assertEqual(ctx['tab'], 'OPEX')
        self.assertEqual([(t['label'], t['count']) for t in ctx['tabs']],
                         [('RESCO', 2), ('Residential', 1)])
        self.assertContains(self.get(self.finance), 'RESCO · 2')
        # ?tab=CAPEX with no CAPEX rows falls back to RESCO.
        self.assertEqual(self.ctx(query='?tab=CAPEX')['tab'], 'OPEX')

        capex_program = Program.objects.create(name='Cap', program_type='CAPEX',
                                               client_name='C', status='Active')
        capex = Project.objects.create(
            project_id='GR-CAPEX', customer_name='C', customer_phone='9876543210',
            site_address='1 Road', city='Pune', project_type='CAPEX', status='Active',
            program=capex_program)
        self.dc(capex)
        ctx = self.ctx(query='?tab=CAPEX')
        self.assertEqual(ctx['tab'], 'CAPEX')
        self.assertEqual([t['label'] for t in ctx['tabs']], ['RESCO', 'Residential', 'CAPEX'])

    def test_residential_heading_is_the_tab_name(self):
        res = self.site(project_type='Residential', city='Jhansi')
        self.dc(res)
        ctx = self.ctx(query='?tab=Residential')
        self.assertEqual([t.name for t in ctx['groups']], ['Residential'])
        self.assertEqual(ctx['groups'][0].sites[0].code, res.project_id)
        self.assertFalse(ctx['tender_tab'])
        self.assertNotContains(self.get(self.finance, '?tab=Residential'), 'id="gr-tender"')


# ---------------------------------------------------------------------------
# Grouping, order and counts (B4, B6, B12)
# ---------------------------------------------------------------------------

class GroupingTests(GoodsReceivedFixture):

    def test_order_tender_site_challan_receipt(self):
        b_site = self.site(program='alpha', code='B-2')
        a_site = self.site(program='alpha', code='A-1')
        beta_site = self.site(program='beta', code='A-0')
        loose = self.site(program=None, code='Z-9')
        old = self.dc(a_site, 'DC-OLD', days_ago=5)
        new = self.dc(a_site, 'DC-NEW', days_ago=1)
        self.dc(b_site, 'DC-B')
        self.dc(beta_site, 'DC-BETA')
        self.dc(loose, 'DC-LOOSE')
        later = self.grn(new, days_ago=0)
        earlier = self.grn(new, days_ago=1, kind=GOODS_RECEIPT_CORRECTION, recorded_by='scm')

        ctx = self.ctx()
        self.assertEqual([t.name for t in ctx['groups']],
                         ['Alpha Tender', 'Beta Tender', 'RESCO'])
        self.assertEqual([s.code for s in ctx['groups'][0].sites], ['A-1', 'B-2'])
        self.assertEqual([c.challan.pk for c in ctx['groups'][0].sites[0].challans],
                         [new.pk, old.pk])
        self.assertEqual([r.receipt.pk for r in self.challans(ctx)[new.pk].receipts],
                         [earlier.pk, later.pk])

    def test_site_line_and_place(self):
        site = self.site(code='S-1', city='Rohini')
        self.dc(site, status=DeliveryChallan.RECEIVED)
        self.dc(site)
        blank = self.site(code='S-2', city='')
        self.dc(blank)
        html = self.get(self.finance).content.decode()
        self.assertIn('<strong>S-1</strong> <span class="mute">· Rohini</span>', html)
        self.assertIn('2 challans · 1 fully received', html)
        self.assertIn('<strong>S-2</strong>\n', html)
        self.assertIn('Alpha Tender</h2>', html)

    def test_counts_come_from_the_whole_filtered_set(self):
        site = self.site(code='BIG')
        for i in range(PAGE_SIZE + 1):
            self.dc(site, f'DC-{i:03d}', days_ago=i)
        first = self.ctx()
        self.assertEqual(first['shown'], PAGE_SIZE + 1)
        self.assertEqual(len(self.challans(first)), PAGE_SIZE)
        second = self.ctx(query='?page=2')
        self.assertEqual(len(self.challans(second)), 1)
        for ctx in (first, second):
            self.assertEqual(ctx['groups'][0].total, PAGE_SIZE + 1)
            self.assertEqual(ctx['groups'][0].sites[0].total, PAGE_SIZE + 1)


# ---------------------------------------------------------------------------
# Filters (B5)
# ---------------------------------------------------------------------------

class FilterTests(GoodsReceivedFixture):

    def setUp(self):
        super().setUp()
        self.s1 = self.site(program='alpha', code='NRL-101')
        self.s2 = self.site(program='beta', code='BWN-202')
        self.received = self.dc(self.s1, 'HRP/26-11-008', days_ago=10)
        self.receipt = self.grn(self.received, days_ago=8)
        self.waiting = self.dc(self.s2, 'SOL/DL/1142', vendor='other_vendor', days_ago=3)

    def shown(self, query):
        return set(self.challans(self.ctx(query=query)))

    def test_search_by_site_challan_and_grn_number(self):
        self.assertEqual(self.shown('?q=nrl-1'), {self.received.pk})
        self.assertEqual(self.shown('?q=dl/11'), {self.waiting.pk})
        self.assertEqual(self.shown('?q=' + self.receipt.number.lower()), {self.received.pk})
        self.assertEqual(self.shown('?q=nothing-like-this'), set())

    def test_tender_vendor_and_dates(self):
        self.assertEqual(self.shown(f'?tender={self.beta.pk}'), {self.waiting.pk})
        self.assertEqual(self.shown(f'?vendor={self.other_vendor.pk}'), {self.waiting.pk})
        day = (self.today - timedelta(days=8)).isoformat()
        self.assertEqual(self.shown(f'?from={day}&to={day}'), {self.received.pk})
        after = (self.today - timedelta(days=7)).isoformat()
        self.assertEqual(self.shown(f'?from={after}'), set())

    def test_not_yet_received_chip(self):
        self.assertEqual(self.shown('?missing=1'), {self.waiting.pk})
        ctx = self.ctx(query='?missing=1')
        self.assertIn('Not yet received', self.get(self.finance, '?missing=1').content.decode())
        self.assertNotIn('missing', ctx['missing_url'])   # the chip toggles off

    def test_a_tender_on_another_tab_or_unknown_is_dropped(self):
        ctx = self.ctx(query=f'?tab=Residential&tender={self.beta.pk}')
        self.assertEqual(ctx['params']['tender'], '')
        ctx = self.ctx(query='?tender=99999&vendor=abc&from=31-12-2026')
        self.assertEqual((ctx['params']['tender'], ctx['params']['vendor'],
                          ctx['params']['from']), ('', '', ''))

    def test_filters_survive_in_tab_page_and_clear_links(self):
        query = f'?q=dl&vendor={self.other_vendor.pk}&tender={self.beta.pk}&missing=1'
        ctx = self.ctx(query=query)
        self.assertTrue(ctx['filtering'])
        residential = next(t for t in ctx['tabs'] if t['value'] == 'Residential')
        self.assertIn('q=dl', residential['url'])
        self.assertIn(f'vendor={self.other_vendor.pk}', residential['url'])
        self.assertIn('missing=1', residential['url'])
        self.assertNotIn('tender=', residential['url'])
        for key in ('q=dl', f'tender={self.beta.pk}', 'missing=1', 'tab=OPEX'):
            self.assertIn(key, ctx['page_query'])
        self.assertEqual(ctx['clear_url'], '?tab=OPEX')
        html = self.get(self.finance, query).content.decode()
        self.assertIn('Clear filters', html)
        self.assertIn('1 challan shown', html)
        self.assertIn(f'<option value="{self.beta.pk}" selected>', html)

    def test_pagination_links_keep_the_filters(self):
        for i in range(PAGE_SIZE + 1):
            self.dc(self.s2, f'SOL/X/{i:03d}', vendor='other_vendor')
        html = self.get(self.finance, f'?vendor={self.other_vendor.pk}').content.decode()
        link = re.search(r'href="\?([^"]+)" data-page-link>Next', html).group(1)
        self.assertIn(f'vendor={self.other_vendor.pk}', link)
        self.assertIn('page=2', link)
        self.assertEqual(len(self.challans(self.ctx(query='?' + link.replace('&amp;', '&')))), 2)
        self.assertNotIn('Clear filters', self.get(self.finance).content.decode())


# ---------------------------------------------------------------------------
# Challan pills (B7) and the no-receipt line (B8)
# ---------------------------------------------------------------------------

class PillTests(GoodsReceivedFixture):

    def test_every_pill(self):
        site = self.site()
        late = self.dc(site, expected_in=-3)
        late_partial = self.dc(site, status=DeliveryChallan.PARTIALLY_RECEIVED, expected_in=-1)
        soon = self.dc(site, expected_in=2)
        undated = self.dc(site, expected_in=None)
        partial = self.dc(site, status=DeliveryChallan.PARTIALLY_RECEIVED, expected_in=-5)
        self.grn(partial)
        received = self.dc(site, status=DeliveryChallan.RECEIVED, expected_in=-5)
        self.grn(received)
        rejected = self.dc(site, status=DeliveryChallan.REJECTED, expected_in=-5)
        due_today = self.dc(site, expected_in=0)
        rows = self.challans(self.ctx())
        when = self.today + timedelta(days=2)
        expected = {
            late: ('Not received · 3d late', 'late'),
            late_partial: ('Not received · 1d late', 'late'),
            soon: (f'Expected {when.day} {when:%b}', 'grey'),
            undated: ('Expected', 'grey'),
            partial: ('Partially received', 'wait'),
            received: ('Received', 'ok'),
            rejected: ('Rejected', 'bad'),
            due_today: (f'Expected {self.today.day} {self.today:%b}', 'grey'),
        }
        for challan, pill in expected.items():
            with self.subTest(dc=challan.dc_number):
                self.assertEqual((rows[challan.pk].pill, rows[challan.pk].tone), pill)
        self.assertContains(self.get(self.finance), 'Not received · 3d late')

    def test_no_receipt_line_lists_the_challan(self):
        self.dc(self.site(), lines=(('Solar PV module 545 Wp', 64), ('Earthing kit', '4.5')))
        self.assertContains(self.get(self.finance),
                            'Site has not confirmed receipt. On challan: Solar PV module 545 '
                            'Wp × 64 · Earthing kit × 4.5.')


# ---------------------------------------------------------------------------
# Receipts (B9)
# ---------------------------------------------------------------------------

class ReceiptBlockTests(GoodsReceivedFixture):

    def setUp(self):
        super().setUp()
        self.challan = self.dc(self.site(), lines=(('Module', 120), ('Inverter', 1)))

    def block(self, profile, receipt):
        html = self.get(profile).content.decode()
        return re.search(r'<article class="gr-grn" data-receipt="%s">.*?</article>'
                         % receipt.number, html, re.S).group(0)

    def test_before_after_and_damaged_in_red(self):
        receipt = self.grn(self.challan, lines=[(118, 2, 100, 0), (1, 0, 1, 0)])
        block = self.block(self.finance, receipt)
        self.assertIn('<span class="mute sm">100 → </span>', block)
        self.assertIn('<td class="text-end dmg" data-damaged>2</td>', block)
        self.assertIn('<td class="text-end" data-damaged>0</td>', block)
        # The second line's before equals its after: no arrow.
        self.assertEqual(block.count('→'), 1)

    def test_damage_added_line_and_issue_open_or_closed(self):
        first = self.grn(self.challan, days_ago=2, lines=[(120, 2, None, None), (1, 0, None, None)])
        issue = self.damage_issue(first)
        second = self.grn(self.challan, days_ago=1, lines=[(120, 3, 120, 2), (1, 0, 1, 0)])
        ctx = self.ctx()
        self.assertEqual(self.receipt_row(ctx, first).damaged_added, 2)
        self.assertEqual(self.receipt_row(ctx, first).issue, issue)
        self.assertEqual(self.receipt_row(ctx, second).damaged_added, 1)
        self.assertIsNone(self.receipt_row(ctx, second).issue)
        block = self.block(self.finance, first)
        self.assertIn('2 damaged · <a class="dmg" href="%s" data-issue>Issue: 2 modules cracked'
                      ' · Open</a>' % reverse('issue_detail', args=[issue.pk]), block)
        Issue.objects.filter(pk=issue.pk).update(status=Issue.CLOSED)
        self.assertIn('Issue: 2 modules cracked · Closed', self.block(self.finance, first))
        # Every reader may open the Issue it links (issue_detail asks project visibility).
        client = Client()
        client.force_login(self.ceo.user)
        self.assertEqual(client.get(reverse('issue_detail', args=[issue.pk])).status_code, 200)

    def test_documents_by_type_and_withdrawn_for_scm_only(self):
        receipt = self.grn(self.challan)
        for _ in range(3):
            self.doc(receipt, 'delivery_photo')
        self.doc(receipt, 'signed_dc')
        self.doc(receipt, 'lr', withdrawn=True)
        self.assertIn('3 delivery photos · signed DC copy</span>',
                      self.block(self.finance, receipt))
        self.assertNotIn('withdrawn', self.block(self.finance, receipt))
        self.assertNotIn('withdrawn', self.block(self.ceo, receipt))
        for profile in (self.scm, self.admin):
            with self.subTest(role=profile.role):
                self.assertIn('3 delivery photos · signed DC copy · 1 withdrawn file</span>',
                              self.block(profile, receipt))

    def test_no_documents(self):
        receipt = self.grn(self.challan)
        self.assertIn('No documents</span>', self.block(self.finance, receipt))

    def test_kinds_reason_and_imported(self):
        imported = self.grn(self.challan, days_ago=3, kind=GOODS_RECEIPT_IMPORTED)
        correction = self.grn(self.challan, days_ago=1, kind=GOODS_RECEIPT_CORRECTION,
                              recorded_by='scm', reason='Site count was 440 m')
        block = self.block(self.finance, imported)
        self.assertIn('data-kind>Imported</span>', block)
        self.assertIn('recorded by —', block)
        self.assertIn('Before receipt records began', block)
        block = self.block(self.finance, correction)
        self.assertIn('data-kind>Correction (by SCM)</span>', block)
        self.assertIn('Reason: Site count was 440 m', block)
        self.assertIn('recorded by Gr_Scm', block)
        self.assertNotIn('Before receipt records began', block)
        when = self.today - timedelta(days=1)
        self.assertIn(f'Received {when.day} {when:%b} · recorded by', block)


# ---------------------------------------------------------------------------
# Navigation (B14)
# ---------------------------------------------------------------------------

class NavigationTests(GoodsReceivedFixture):

    def more_groups(self, profile):
        client = Client()
        client.force_login(profile.user)
        response = client.get(reverse('site_dashboard'))
        self.assertEqual(response.status_code, 200)
        return {g['label']: g['links'] for g in response.context['more_groups']}

    def test_more_row_link_for_the_audience_only(self):
        for profile in (self.finance, self.scm, self.ceo, self.admin, self.sysadmin):
            with self.subTest(role=profile.role):
                links = self.more_groups(profile).get('Deliveries')
                self.assertEqual([(l['label'], l['href']) for l in links],
                                 [('Goods received', URL)])
                self.assertNotIn('Goods received',
                                 [l['label'] for l in self.more_groups(profile)['Finance']]
                                 if 'Finance' in self.more_groups(profile) else [])
        for profile in (self.pm, self.coord):
            with self.subTest(role=profile.role):
                self.assertNotIn('Deliveries', self.more_groups(profile))
        # A deactivated profile is not shown the link (the helper asks the active flags);
        # asked of _more_links directly, whatever the dashboard does with such a user.
        off = _profile('gr_scm_off', 'SCM')
        UserProfile.objects.filter(pk=off.pk).update(is_active=False)
        off.refresh_from_db()
        self.assertNotIn('Deliveries', [g['label'] for g in _more_links(off.user, off)])

    def test_finance_work_links_here(self):
        for profile in (self.finance, self.ceo, self.admin, self.sysadmin):
            with self.subTest(role=profile.role):
                client = Client()
                client.force_login(profile.user)
                html = client.get(reverse('finance_work')).content.decode()
                self.assertIn(f'<a href="{URL}" data-goods-received-link>See all goods '
                              'received</a>', html)
                # Everyone Finance work admits also opens this page.
                self.assertEqual(client.get(URL).status_code, 200)


# ---------------------------------------------------------------------------
# Money (B10) and queries (B13)
# ---------------------------------------------------------------------------

MONEY_WORDS = ('amount', 'price', 'rate', 'contract_value', 'order_value', 'cost')


class MoneyAndQueryTests(GoodsReceivedFixture):

    def build(self, n):
        site = self.site(code=f'Q-{n}')
        for i in range(n):
            challan = self.dc(site, f'Q{n}-{i}')
            receipt = self.grn(challan, lines=[(10, 1, None, None)])
            self.doc(receipt, 'delivery_photo')
            self.damage_issue(receipt)

    def count(self):
        client = Client()
        client.force_login(self.scm.user)
        client.get(URL)   # warm the session
        with CaptureQueriesContext(connection) as ctx:
            response = client.get(URL)
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries)

    def test_same_query_count_for_3_and_30_challans(self):
        self.build(3)
        three = self.count()
        self.build(27)
        thirty = self.count()
        print(f'\nGR-B1 queries: 3 challans={three}, 30 challans={thirty}')
        self.assertEqual(thirty, three)

    def test_no_money_column_is_read_and_no_amount_is_shown(self):
        self.build(2)
        with CaptureQueriesContext(connection) as ctx:
            goods_received_context(self.scm.user, {}, self.today)
        columns = {c.lower() for q in ctx.captured_queries
                   for c in re.findall(r'"(\w+)"', q['sql'])}
        self.assertTrue(columns, 'the queries quote their columns')
        for column in columns:
            with self.subTest(column=column):
                self.assertFalse(any(word in column for word in MONEY_WORDS), column)
        html = self.get(self.finance).content.decode().split('id="goods-received"', 1)[1]
        self.assertNotIn('₹', html)
        self.assertNotIn('Rs.', html)
        self.assertIn('No rates, amounts or order values appear on this page.', html)
