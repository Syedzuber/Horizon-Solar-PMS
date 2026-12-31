"""BD-2 — only the site's own BD may set milestone amounts (among BDs).

WHY THIS FILE EXISTS
--------------------
Before BD-2 any BD could set M1-M3 amounts on any Residential site: set_milestone_amounts
checked PMs only, and milestone_card_mode gave every BD the amount pencil. Now that every
site records its BD (FIN-M-B5-1, BD-1) and the site BD records receipts on M1-M3 (MSR-B1),
rulings BD6 / FR47 narrow amount editing among BDs to the site's own active BD.

Rulings (Zuber, 10 and 18 Dec 2026):
* K1: a BD sets or changes M1-M3 only on a site where they are the active site BD. Any
  other BD is refused server-side (nothing written, no log line) and sees the card
  read-only, amounts visible.
* K2: site with no BD: no BD may edit amounts; a BD sees "No BD set for this site — ask
  the PM to set one." The PM side and Finance keep their edits.
* K3: an inactive site BD counts as no BD; an inactive BD viewer gets no editing.
* K4: PM side, Finance, the import, receipts and the log wording are unchanged.
* K5: one helper, permissions.user_can_set_milestone_amounts, behind the server, the
  pencil and the Done-gate pop-up.
* Q2: the K1 check runs after the Residential check and before the body is read.
* Q3 (a): the Done-gate pop-up is drawn only for a viewer who may set the amounts;
  otherwise the BD's first task completes normally.
* P8: the Finance residential page's "No amount or BD" chip counts a due M2/M3 on a site
  with no BD, not only a due M1.

Tests marked GUARD pass on the code before BD-2 too: they pin what must not change.
Every other test fails on the old code. The helpers are imported inside the test bodies,
so on the old code each such test fails on its own instead of the module failing to load.

Run with:
    python manage.py test projects.tests_bd_amounts_scope --settings=solarpms.test_settings
"""
import json
from decimal import Decimal
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .models import ActivityLog, PaymentMilestone, Program, Project, ProjectPhase, Task
from .tests_contract_value import ContractValueBase, _card, _client, _profile
from .tests_fin_d_b3a import B3aFixture

K1_TEXT = "Only this site's BD can set the amounts. No change was made."
K2_TEXT = 'No BD set for this site — ask the PM to set one.'
BD_EDITOR = 'id="bdAmtInput'                 # the card's BD amount box
BD_PENCIL = 'data-bs-target="#editMilestoneBD'
MANAGER_FORM = 'name="amount" step="0.01"'   # PM/Coordinator form's amount box
GATE_MODAL = 'id="milestoneAmountModal"'     # the Done-gate pop-up
GATE_ATTR = 'data-is-milestone-gate="true"'  # _task_row.html, unchanged by BD-2
AMOUNT = '₹100000'                           # a milestone row's amount on the card
MONEY_CODE = 'milestone_amounts_set'
# A save that keeps the ₹3,00,000 contract total, so the sum check never refuses it.
SAVE = {'m1_amount': 120000, 'm2_amount': 80000, 'm3_amount': None}


class BdAmountsBase(ContractValueBase):
    """ContractValueBase's Active Residential site (PM pm, coordinator pc, M1-M3 at
    ₹1,00,000, contract ₹3,00,000, one viewer per role) plus:
      * self.bd is the site's BD and holds the BD's first task (the Done-gate row);
      * other_bd — an active BD who is not this site's BD."""

    def setUp(self):
        super().setUp()
        self.other_bd = _profile('ba_other_bd', 'BD')
        self.set_site_bd(self.bd)
        # The Done-gate row is the first task of the first phase (project_overview.html
        # passes is_milestone_gate_candidate to it); phase_order 0 sorts before 'Install'.
        sales = ProjectPhase.objects.create(project=self.project,
                                            phase_name='Sales & Documentation',
                                            phase_order=0)
        self.ocr = Task.objects.create(phase=sales, task_order=1, assigned_role=Task.BD,
                                       task_name='OCR, Documentation & Verification',
                                       assigned_to=self.bd)

    # -- helpers ------------------------------------------------------------

    def set_site_bd(self, profile):
        """Set Project.bd directly (fixture; set_site_bd() is the app's writer) and keep
        the in-memory row in step, since the helpers read it."""
        Project.objects.filter(pk=self.project.pk).update(bd=profile)
        self.project.refresh_from_db()

    def deactivate(self, profile):
        profile.is_active = False
        profile.save(update_fields=['is_active'])

    def post(self, profile, body=None, project=None, raw=None):
        url = reverse('set_milestone_amounts', args=[(project or self.project).project_id])
        data = raw if raw is not None else json.dumps(body or SAVE)
        return _client(profile).post(url, data=data, content_type='application/json')

    def amounts(self):
        return {m.milestone_name: m.amount for m in self.project.milestones.all()}

    def money_lines(self):
        return list(ActivityLog.objects.filter(project=self.project, action_code=MONEY_CODE)
                    .values_list('action', flat=True))

    def assert_refused(self, response):
        """K1: a 403 JSON with the approved text; nothing written; no log line."""
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {'success': False, 'error': K1_TEXT})
        self.assertEqual(self.amounts(), {n: Decimal('100000.00') for n in ('M1', 'M2', 'M3')})
        self.assertEqual(self.money_lines(), [])

    def assert_read_only(self, html):
        card = _card(html)
        self.assertIn(AMOUNT, card)            # the amounts stay visible
        self.assertNotIn(BD_EDITOR, card)
        self.assertNotIn(BD_PENCIL, card)
        self.assertNotIn(MANAGER_FORM, card)

    def can_set(self, profile, project=None):
        from .permissions import user_can_set_milestone_amounts
        return user_can_set_milestone_amounts(profile.user, project or self.project)

    def mode(self, profile):
        from .permissions import milestone_card_mode
        return milestone_card_mode(profile.user, self.project)


# ---------------------------------------------------------------------------
# 1. The site's own BD (K1)
# ---------------------------------------------------------------------------

class SiteBdTests(BdAmountsBase):

    def test_site_bd_gets_the_pencil_and_the_done_gate(self):
        """GUARD: the site BD keeps everything they had."""
        html = self.page(self.bd)
        self.assertIn(BD_EDITOR, _card(html))
        self.assertIn(GATE_MODAL, html)
        self.assertNotIn(K2_TEXT, html)

    def test_site_bd_save_is_accepted_and_logged_old_to_new(self):
        """GUARD: R15 log wording unchanged."""
        response = self.post(self.bd)
        self.assertEqual(response.json(), {'success': True})
        self.assertEqual(self.amounts()['M1'], Decimal('120000.00'))
        self.assertEqual(self.money_lines(),
                         ['Set milestone amounts: M1 ₹1,00,000 → ₹1,20,000, '
                          'M2 ₹1,00,000 → ₹80,000'])

    def test_helper_admits_the_site_bd(self):
        self.assertTrue(self.can_set(self.bd))
        self.assertEqual(self.mode(self.bd), 'bd')


# ---------------------------------------------------------------------------
# 2. Another active BD on the same site (K1)
# ---------------------------------------------------------------------------

class OtherBdTests(BdAmountsBase):

    def test_card_is_read_only_with_amounts_visible(self):
        self.assertEqual(self.mode(self.other_bd), 'read')
        html = self.page(self.other_bd)
        self.assert_read_only(html)
        self.assertNotIn(K2_TEXT, html)        # the site has an active BD

    def test_hand_made_post_is_refused_with_the_k1_text(self):
        self.assert_refused(self.post(self.other_bd))

    def test_refused_before_the_body_is_read(self):
        """Q2: an unreadable body still gets the K1 answer, not 'Invalid request body.'"""
        self.assert_refused(self.post(self.other_bd, raw='not json'))

    def test_helper_refuses_another_bd(self):
        self.assertFalse(self.can_set(self.other_bd))


# ---------------------------------------------------------------------------
# 3. Site with no BD, and inactive BDs (K2, K3)
# ---------------------------------------------------------------------------

class NoBdTests(BdAmountsBase):

    def setUp(self):
        super().setUp()
        self.set_site_bd(None)

    def test_every_bd_sees_the_card_read_only_with_the_k2_line(self):
        for profile in (self.bd, self.other_bd):
            with self.subTest(bd=profile.user.username):
                self.assertEqual(self.mode(profile), 'read')
                html = self.page(profile)
                self.assert_read_only(html)
                self.assertIn(K2_TEXT, _card(html))

    def test_every_bd_post_is_refused(self):
        for profile in (self.bd, self.other_bd):
            with self.subTest(bd=profile.user.username):
                self.assert_refused(self.post(profile))

    def test_no_k2_line_for_other_roles(self):
        """GUARD: the line is for BDs only; the PM side sets the BD itself."""
        for profile in (self.pm, self.pc, self.finance, self.ceo):
            with self.subTest(role=profile.role):
                self.assertNotIn(K2_TEXT, self.page(profile))

    def test_pm_side_and_finance_still_edit(self):
        """GUARD (K2): amounts come from the PM side or Finance."""
        self.assertEqual(self.post(self.pm).json(), {'success': True})
        for profile, mode in ((self.pm, 'manager'), (self.pc, 'manager'),
                              (self.finance, 'finance')):
            with self.subTest(role=profile.role):
                self.assertEqual(self.mode(profile), mode)


class InactiveBdTests(BdAmountsBase):

    def test_inactive_site_bd_counts_as_no_bd(self):
        """K3: other BDs see the K2 line and are refused, as on a site with no BD."""
        self.deactivate(self.bd)
        self.assertEqual(self.mode(self.other_bd), 'read')
        html = self.page(self.other_bd)
        self.assert_read_only(html)
        self.assertIn(K2_TEXT, _card(html))
        self.assert_refused(self.post(self.other_bd))

    def test_inactive_bd_viewer_gets_no_editing(self):
        """K3: the site BD whose own profile is switched off (login still on)."""
        self.deactivate(self.bd)
        self.bd.refresh_from_db()
        self.assertFalse(self.can_set(self.bd))
        self.assertEqual(self.mode(self.bd), 'read')
        response = self.post(self.bd)
        self.assertNotEqual(response.status_code, 200)
        self.assertEqual(self.amounts()['M1'], Decimal('100000.00'))
        self.assertEqual(self.money_lines(), [])


# ---------------------------------------------------------------------------
# 4. The Done-gate pop-up (Q3 option a)
# ---------------------------------------------------------------------------

class DoneGateTests(BdAmountsBase):

    def done(self, profile):
        return _client(profile).post(
            reverse('task_status_update', args=[self.project.project_id, self.ocr.pk]),
            {'status': Task.DONE})

    def test_holder_who_is_not_the_site_bd_gets_no_pop_up(self):
        self.set_site_bd(self.other_bd)
        html = self.page(self.bd)
        self.assertIn(GATE_ATTR, html)        # the row is unchanged (_task_row.html)
        self.assertNotIn(GATE_MODAL, html)    # ... but without the modal it does nothing

    def test_holder_on_a_site_with_no_bd_gets_no_pop_up(self):
        self.set_site_bd(None)
        html = self.page(self.bd)
        self.assertNotIn(GATE_MODAL, html)
        self.assertIn(K2_TEXT, _card(html))

    def test_holder_who_is_not_the_site_bd_completes_the_task_without_amounts(self):
        """GUARD: the server never asked for amounts on Done; the task completes and the
        amounts stay as they were."""
        self.set_site_bd(None)
        self.done(self.bd)
        self.ocr.refresh_from_db()
        self.assertEqual(self.ocr.status, Task.DONE)
        self.assertEqual(self.amounts()['M1'], Decimal('100000.00'))

    def test_pop_up_stays_for_the_site_bd(self):
        """GUARD."""
        self.assertIn(GATE_MODAL, self.page(self.bd))

    def test_pop_up_never_drawn_for_the_pm_side_or_finance(self):
        """GUARD: the modal is for the BD task role only, as before."""
        for profile in (self.pm, self.finance):
            with self.subTest(role=profile.role):
                self.assertNotIn(GATE_MODAL, self.page(profile))


# ---------------------------------------------------------------------------
# 5. PM side, Finance and the decorator: unchanged (K4, Q5)
# ---------------------------------------------------------------------------

class UnchangedTests(BdAmountsBase):

    def test_pm_save_accepted_on_a_site_with_another_bd(self):
        """GUARD."""
        self.set_site_bd(self.other_bd)
        self.assertEqual(self.post(self.pm).json(), {'success': True})
        self.assertEqual(self.amounts()['M1'], Decimal('120000.00'))

    def test_pm_outside_the_site_still_gets_a_404(self):
        """GUARD: the refused PM keeps the 404, asked before the Residential check."""
        stranger = _profile('ba_stranger_pm', 'PM')
        self.assertEqual(self.post(stranger).status_code, 404)

    def test_coordinator_saves_on_their_own_site_only(self):
        """OCF-B2c Q1: the site's Coordinator saves; another site's gets the 404 a PM
        outside the site gets."""
        stranger = _profile('ba_stranger_pc', 'Project Coordinator')
        self.assertEqual(self.post(stranger).status_code, 404)
        self.assertEqual(self.amounts()['M1'], Decimal('100000.00'))
        self.assertEqual(self.post(self.pc).json(), {'success': True})
        self.assertEqual(self.amounts()['M1'], Decimal('120000.00'))

    def test_bd_who_manages_the_site_keeps_editing(self):
        """GUARD (Q5): management is asked first; the helper admits them too."""
        self.set_site_bd(None)
        Project.objects.filter(pk=self.project.pk).update(assigned_pm=self.other_bd)
        self.project.refresh_from_db()
        self.assertEqual(self.mode(self.other_bd), 'manager')
        self.assertEqual(self.post(self.other_bd).json(), {'success': True})

    def test_finance_keeps_its_form(self):
        """GUARD."""
        self.set_site_bd(None)
        self.assertEqual(self.mode(self.finance), 'finance')

    def test_opex_site_answers_the_residential_rule_first(self):
        """GUARD (Q2): an OPEX site never has a BD, so a BD hears the accurate reason."""
        program = Program.objects.create(name='Test-BA', program_type='OPEX',
                                         client_name='BAClient', status='Active',
                                         short_tender_code='BA1')
        opex = Project.objects.create(
            project_id='BA1-A', customer_name='BAClient', customer_phone='9876543210',
            site_address='1 Sun Rd', city='Delhi', project_type='OPEX', program=program,
            site_code='BA1-A', dc_capacity_kw=Decimal('100.00'), status='Active',
            assigned_pm=self.pm)
        response = self.post(self.other_bd, project=opex)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Residential sites only', response.json()['error'])
        self.assertFalse(PaymentMilestone.objects.filter(project=opex).exists())


# ---------------------------------------------------------------------------
# 6. Query counts (P7): the page costs what it cost before
# ---------------------------------------------------------------------------

class QueryCountTests(BdAmountsBase):
    """GUARD. The project page with BD-2's two helpers replaced by stubs that return the
    same answer and do no work costs exactly as much as with the real helpers, for every
    viewer the pre-flight measured. `create=True` lets the same test run on the old
    code, where the names do not exist yet."""

    def _count(self, profile, stubs=None):
        client = _client(profile)
        url = reverse('project_overview', args=[self.project.project_id])
        client.get(url)   # warm the session
        if stubs is None:
            with CaptureQueriesContext(connection) as ctx:
                client.get(url)
        else:
            can_set, no_bd_line = stubs
            with patch('projects.views.user_can_set_milestone_amounts',
                       lambda *a, **k: can_set, create=True), \
                    patch('projects.views.milestone_card_shows_no_bd_line',
                          lambda *a, **k: no_bd_line, create=True), \
                    CaptureQueriesContext(connection) as ctx:
                client.get(url)
        return len(ctx.captured_queries)

    def _answers(self, profile):
        try:
            from .permissions import (milestone_card_mode,
                                      milestone_card_shows_no_bd_line,
                                      user_can_set_milestone_amounts)
        except ImportError:   # the old code: nothing to stub
            return (False, False)
        mode = milestone_card_mode(profile.user, self.project)
        return (user_can_set_milestone_amounts(profile.user, self.project),
                milestone_card_shows_no_bd_line(profile.user, self.project, mode))

    def test_query_count_per_viewer_unchanged(self):
        cases = [('site BD', self.bd, self.bd), ('other BD', self.other_bd, self.bd),
                 ('BD on no-BD site', self.other_bd, None), ('PM', self.pm, self.bd),
                 ('Finance', self.finance, self.bd)]
        for label, profile, site_bd in cases:
            with self.subTest(viewer=label):
                self.set_site_bd(site_bd)
                stubs = self._answers(profile)
                self.assertEqual(self._count(profile), self._count(profile, stubs))


# ---------------------------------------------------------------------------
# 7. Finance residential page: "No amount or BD" counts a due M2/M3 (P8)
# ---------------------------------------------------------------------------

class NoBdChipTests(B3aFixture):

    def test_due_m2_on_a_site_with_no_bd_is_in_the_chip(self):
        no_bd = self.site()                    # M2 due with an amount, no BD
        self.m2_due(no_bd)
        with_bd = self.site(bd=self.bd)        # the same with a BD: not in the chip
        self.m2_due(with_bd)
        rows = self.rows(query='?chip=no_amount')
        self.assertIn(no_bd.project_id, rows)
        self.assertNotIn(with_bd.project_id, rows)
