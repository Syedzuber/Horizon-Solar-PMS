"""
DCL-1: the Delivery Challans box on the project page (project_overview, #dc-card).

WHAT IS PINNED HERE:
  * 5 challans: no scroll box; 6 challans: the scroll box, reachable by keyboard, with
    the count line outside it so the line never scrolls away;
  * order: challans waiting for a receipt first (Expected, Partially Received), then the
    rest; inside each group latest DC date, then newest created;
  * the list is still one SELECT on the challan table, and the page costs the same
    number of queries for 1 challan as for 8.

Run with:
    python manage.py test projects.tests_dc_box_scroll --settings=solarpms.test_settings
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .models import DeliveryChallan, Project

EXPECTED = DeliveryChallan.EXPECTED
PARTIAL = DeliveryChallan.PARTIALLY_RECEIVED
RECEIVED = DeliveryChallan.RECEIVED
REJECTED = DeliveryChallan.REJECTED

SCROLL_BOX = 'class="table-responsive dc-scroll"'
FADE = 'class="dc-scroll-more"'


class DcBoxScrollTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.scm = cls._user('dcl_scm', 'SCM')
        cls.admin = cls._user('dcl_admin', 'Admin')
        cls.site = Project.objects.create(
            project_id='DCL-SITE', customer_name='DCL', customer_phone='9876543210',
            site_address='1 Sun Road', city='Delhi', project_type='Residential',
            dc_capacity_kw=Decimal('5.00'), status='Active',
            target_commissioning_date=date.today() + timedelta(days=90))

    @staticmethod
    def _user(username, role):
        user = User.objects.create_user(username=username, password='x')
        profile = user.profile          # auto-created by the post_save signal
        profile.role = role
        profile.save(update_fields=['role'])
        return user

    def _challan(self, number, status, dc_day, created_day):
        """One challan with both dates in December 2026 chosen by the test."""
        challan = DeliveryChallan.objects.create(
            project=self.site, dc_number=number, status=status,
            dc_date=date(2026, 12, dc_day))
        # created_at is auto_now_add, so only an UPDATE can set it. No race: the test
        # owns the row.
        DeliveryChallan.objects.filter(pk=challan.pk).update(
            created_at=datetime(2026, 12, created_day, 9, tzinfo=timezone.utc))
        return challan

    def _fill(self, count):
        for n in range(1, count + 1):
            self._challan(f'DCL-{n}', RECEIVED, n, n)

    def _get(self, user=None):
        client = Client(SERVER_NAME='localhost')
        client.force_login(user or self.scm)
        response = client.get(reverse('project_overview', args=[self.site.project_id]))
        self.assertEqual(response.status_code, 200)
        return response

    def _card(self, user=None):
        """The box's own HTML: the page's <style> also names the scroll classes."""
        html = self._get(user).content.decode()
        start = html.index('id="dc-card"')
        return html[start:html.index('</table>', start) + 200]

    def _assert_order(self, numbers):
        """The rows as drawn, not only the context list, are in this order."""
        card = self._card()
        places = [card.index(f'{number}\n') for number in numbers]
        self.assertEqual(places, sorted(places), numbers)

    # ── scrolling ───────────────────────────────────────────────────────────

    def test_five_rows_do_not_scroll(self):
        self._fill(5)
        card = self._card()
        self.assertIn('<div class="table-responsive">', card)
        self.assertNotIn('dc-scroll', card)
        self.assertNotIn('tabindex', card)

    def test_six_rows_scroll_and_the_keyboard_can_reach_the_box(self):
        self._fill(6)
        card = self._card()
        self.assertIn(SCROLL_BOX + ' tabindex="0" role="region"', card)
        self.assertIn(FADE, card)

    def test_another_role_gets_the_same_scroll_box(self):
        self._fill(6)
        self.assertIn(SCROLL_BOX, self._card(self.admin))

    def test_the_count_line_is_right_and_outside_the_scroll_box(self):
        self._fill(4)
        self._challan('DCL-E', EXPECTED, 1, 1)
        self._challan('DCL-P', PARTIAL, 1, 1)
        self._challan('DCL-R', REJECTED, 1, 1)
        card = self._card()
        line = ('7 challans for this site — 4 received · 1 partially received · '
                '1 expected · 1 rejected')
        self.assertLess(card.index(line), card.index(SCROLL_BOX))

    # ── order ───────────────────────────────────────────────────────────────

    def test_waiting_first_then_dc_date_then_created(self):
        # The waiting two are the oldest by both dates, so date order alone would put
        # them last. SAME-NEW is saved before SAME-OLD, so pk order cannot pass for
        # created order.
        self._challan('OLD-EXPECTED', EXPECTED, 1, 1)
        self._challan('OLD-PARTIAL', PARTIAL, 2, 2)
        self._challan('SAME-NEW', RECEIVED, 10, 12)
        self._challan('SAME-OLD', RECEIVED, 10, 11)
        self._challan('NEWER-RECEIVED', RECEIVED, 20, 14)
        self._challan('NEWER-REJECTED', REJECTED, 18, 20)
        self._assert_order(['OLD-PARTIAL', 'OLD-EXPECTED', 'NEWER-RECEIVED',
                            'NEWER-REJECTED', 'SAME-NEW', 'SAME-OLD'])

    def test_the_waiting_group_mixes_both_statuses_by_date_then_created(self):
        self._challan('W-SAME-NEW', PARTIAL, 5, 9)
        self._challan('W-SAME-OLD', EXPECTED, 5, 8)
        self._challan('W-LATEST', EXPECTED, 6, 7)
        self._assert_order(['W-LATEST', 'W-SAME-NEW', 'W-SAME-OLD'])

    # ── query cost ──────────────────────────────────────────────────────────

    def test_more_challans_cost_no_more_queries_and_the_list_is_one_select(self):
        def queries():
            with CaptureQueriesContext(connection) as ctx:
                self._get()
            return [q['sql'] for q in ctx.captured_queries]

        self._challan('DCL-0', RECEIVED, 1, 1)
        queries()      # warm per-process caches before either measurement
        one = queries()
        self._fill(7)
        eight = queries()
        self.assertEqual(len(eight), len(one))
        self.assertEqual(
            sum('FROM "projects_deliverychallan"' in sql for sql in eight), 1)
