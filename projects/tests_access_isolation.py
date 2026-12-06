"""
Access isolation lockdown — prompt 0.2. THE NEGATIVE HALF.

WHY THIS FILE EXISTS
--------------------
`tests_residential_baseline.py` is the positive net: it asserts what every role can
CORRECTLY still do, so the lockdown fails loudly if it over-blocks. This file is its
mirror. Every test below takes an actor the product ADMITTED BEFORE 0.2 and asserts they
are now refused.

Read the two together. On their own, either one is trivially satisfiable — a gate that
refuses everybody passes this file, and a gate that refuses nobody passes that one.

THE ONE RULE, INVERTED
----------------------
No test here asserts a capability. Each one names an audit finding, states the actor who
used to get through, and pins the refusal. If a test here starts failing, somebody has
reopened a hole — not broken a feature.

WHAT "REFUSED" MEANS, AND WHY IT DIFFERS BY ENDPOINT
----------------------------------------------------
Two shapes, and the difference is deliberate rather than sloppy:

  404  — the project-scope gate (`user_can_view_project`). A project you have no
         relationship to does not exist as far as you are concerned. Used by the eighteen
         A.5 detail endpoints, confirm_grn and the PM arm of set_milestone_amounts.
         (payment_request_detail was here until O6 made it a redirect to the order page,
         whose own gate answers 403.)
  403  — the role gate (`role_required`). The object may well exist; your ROLE is wrong.
         0.2 standardised this on HttpResponseForbidden so it matches the
         permissions.py-gated views, which already answered 403.

A caller cannot use the pair as an oracle: they only ever see the FIRST gate a view
applies, and no endpoint answers 403 for one project and 404 for another.

FIXTURE
-------
Two activated Residential projects with disjoint casts, mirroring
ResidentialBaselineBase's shape for the same reason: an isolation test against a
one-project fixture passes by accident. Project A's people are the actors; project B is
what they must not reach — and vice versa.

Activation goes through the real view, so if the lockdown breaks activation this file
errors in setUp exactly as the baseline does.

Run with:
    python manage.py test projects.tests_access_isolation --settings=solarpms.test_settings
"""
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import override_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse

from .models import (
    Checklist, ChecklistItem, ChecklistItemCompletion, ChecklistTaskLink,
    DCLineItem, DeliveryChallan, Issue, PaymentRequest, Project, PunchPoint,
    OMChecklistEvent, OMChecklistPoint, OMVisitType, ResidentialEquipment,
    ResidentialHandover, ResidentialScheduleLine, ResidentialTicket, ResidentialVisitSlot, Task,
    UserProfile, Vendor, VendorOrder, VendorOrderSite,
)
from .permissions import (
    user_can_act_on_om_ticket, user_can_act_on_om_visit, user_can_approve_task, user_can_edit_project_boq,
    user_can_edit_residential_equipment, user_can_manage_project,
    user_can_mark_task_not_applicable, user_can_open_damage_photo, user_can_read_om_ticket,
    user_can_read_om_visit,
    user_can_record_residential_handover, user_can_view_design, user_can_view_project,
    user_can_view_project_boq, user_can_withdraw_residential_handover, user_works_on_site,
)
# Closeout step 3: two activated OPEX sites and the QA/QC cast, shared with the positive
# suite. The fixture class holds no test methods, so importing it here runs nothing twice.
from .tests_grn_damage import stub_delivery_storage, with_grn_photo
from .tests_qaqc_assignment import QaqcFixture
# OM-R-B3a: the ticket fixture (project A an O&M candidate, the O&M head, two Site
# Engineers with no task). It holds no test methods, so importing it runs nothing twice.
from .tests_om_r_b3a import TicketFixture
from . import om_visits
from .utils import RESIDENTIAL_FINANCE_ASSIGNEE_EMAIL, assign_task_to, assign_tasks_to
from .views import _user_can_complete_checklist_item


def _profile(username, role, email='', **flags):
    """Create a User and set its auto-created UserProfile's role.

    A post_save signal on User creates the UserProfile, so we fetch and mutate rather than
    creating a second one — same helper shape as tests_residential_baseline.py.
    """
    user = User.objects.create_user(username=username, password='pw12345', email=email)
    profile = user.profile
    profile.role = role
    profile.is_active = True
    for field, value in flags.items():
        setattr(profile, field, value)
    profile.save()
    return profile


def _client_for(profile):
    client = Client()
    client.force_login(profile.user)
    return client


def _photo(name='site.jpg'):
    return SimpleUploadedFile(name, b'\xff\xd8\xff\xe0fake-jpeg-bytes',
                              content_type='image/jpeg')


class AccessIsolationBase(TestCase):
    """Two activated Residential projects with disjoint per-site casts.

    Project A: pm_a / coord_a / se_a / design_a
    Project B: pm_b / coord_b / se_b / design_b

    Both projects get a full cast, because several tests below need an actor who holds a
    REAL role relationship somewhere — so that what the gate refuses is provably the
    project relationship and not the role.
    """

    def setUp(self):
        # Activation refuses to run without this account (utils.attach_residential_template).
        self.finance = _profile('iso_fin', 'Finance',
                                email=RESIDENTIAL_FINANCE_ASSIGNEE_EMAIL)

        self.pm_a     = _profile('iso_pm_a',     'PM')
        self.coord_a  = _profile('iso_coord_a',  'Project Coordinator')
        self.se_a     = _profile('iso_se_a',     'Site Engineer')
        self.design_a = _profile('iso_design_a', 'Design')

        self.pm_b     = _profile('iso_pm_b',     'PM')
        self.coord_b  = _profile('iso_coord_b',  'Project Coordinator')
        self.se_b     = _profile('iso_se_b',     'Site Engineer')
        self.design_b = _profile('iso_design_b', 'Design')

        self.scm      = _profile('iso_scm',   'SCM')
        self.ceo      = _profile('iso_ceo',   'CEO')
        self.admin    = _profile('iso_admin', 'Admin')
        self.sysadmin = _profile('iso_sa',    'System Admin')

        self.project_a = self._make_and_activate('Iso Alpha', self.pm_a,
                                                 self.design_a, self.se_a)
        self.project_a.coordinators.add(self.coord_a)

        self.project_b = self._make_and_activate('Iso Bravo', self.pm_b,
                                                 self.design_b, self.se_b)
        self.project_b.coordinators.add(self.coord_b)

    def _make_and_activate(self, customer_name, pm, designer, site_engineer):
        project = Project.objects.create(
            customer_name=customer_name, customer_phone='9876543210',
            site_address='1 Sun Road', city='Lucknow', project_type='Residential',
            dc_capacity_kw=Decimal('5.00'), contract_value=Decimal('300000.00'),
            status='Draft', assigned_pm=pm,
            target_commissioning_date=date.today() + timedelta(days=90),
        )
        response = _client_for(pm).post(
            reverse('project_activate', args=[project.project_id]),
            {'assigned_design_id': designer.pk},
        )
        self.assertEqual(response.status_code, 302, 'activation did not redirect')
        project.refresh_from_db()
        self.assertEqual(project.status, 'Active',
                         f'{customer_name} did not activate — is the Finance assignee present?')
        assign_tasks_to(
            Task.objects.filter(phase__project=project,
                                assigned_role=Task.SITE_ENGINEER),
            site_engineer,
        )
        return project

    # -- shared helpers ------------------------------------------------------

    def _a_task(self, project, assigned_role=Task.SITE_ENGINEER):
        return Task.objects.filter(phase__project=project,
                                   assigned_role=assigned_role).first()

    def _an_issue(self, project, raiser):
        """Raise a real issue on `project` through the real endpoint, as somebody who may."""
        _client_for(raiser).post(
            reverse('create_project_issue', args=[project.project_id]),
            {'title': f'Issue on {project.project_id}', 'severity': Issue.MEDIUM,
             'assigned_to': str(raiser.pk)},
        )
        return Issue.objects.get(title=f'Issue on {project.project_id}')

    def _a_challan(self, project):
        challan = DeliveryChallan.objects.create(
            project=project, dc_number=f'DC-{project.pk}', dc_date=date.today(),
            status=DeliveryChallan.EXPECTED, created_by=self.scm,
        )
        DCLineItem.objects.create(
            challan=challan, boq_category='Solar Modules',
            item_description='Solar Module 540Wp',
            ordered_quantity=Decimal('10.00'), unit='Nos',
        )
        return challan


# ---------------------------------------------------------------------------
# Findings 6 and 7 — the eighteen unscoped detail endpoints
# ---------------------------------------------------------------------------

class UnscopedDetailEndpointTests(AccessIsolationBase):
    """The A.5 endpoints carried `role == 'PM' and not user_can_manage_project(...)`,
    which is a scope check for PMs and a no-op for the other nine roles. Project
    Coordinator, Site Engineer and Design therefore reached every project in the
    portfolio. That is audit finding 6 (reads) and finding 7 (uploads)."""

    def test_an_unrelated_coordinator_cannot_open_project_overview(self):
        response = _client_for(self.coord_a).get(
            reverse('project_overview', args=[self.project_b.project_id]))
        self.assertEqual(response.status_code, 404)

    def test_an_unrelated_coordinator_cannot_open_task_detail(self):
        task = self._a_task(self.project_b)
        response = _client_for(self.coord_a).get(
            reverse('task_detail', args=[self.project_b.project_id, task.pk]))
        self.assertEqual(response.status_code, 404)

    def test_an_unrelated_coordinator_cannot_open_project_timeline(self):
        response = _client_for(self.coord_a).get(
            reverse('project_timeline', args=[self.project_b.project_id]))
        self.assertEqual(response.status_code, 404)

    def test_the_projects_own_coordinator_still_reaches_all_three(self):
        """The other half of the pair. Without this, a 404-everywhere regression would
        look like three passing isolation tests."""
        client = _client_for(self.coord_a)
        task = self._a_task(self.project_a)
        for url in (
            reverse('project_overview', args=[self.project_a.project_id]),
            reverse('task_detail', args=[self.project_a.project_id, task.pk]),
            reverse('project_timeline', args=[self.project_a.project_id]),
        ):
            with self.subTest(url=url):
                self.assertEqual(client.get(url).status_code, 200)

    def test_an_unrelated_design_user_cannot_upload_a_project_document(self):
        """Finding 7. A write, and one that puts a file on somebody else's project."""
        response = _client_for(self.design_a).post(
            reverse('upload_project_document', args=[self.project_b.project_id]),
            {'document_type': 'Site Photo', 'file': _photo()},
        )
        self.assertEqual(response.status_code, 404)

    def test_an_unrelated_site_engineer_cannot_upload_a_task_attachment(self):
        task = self._a_task(self.project_b)
        response = _client_for(self.se_a).post(
            reverse('upload_task_attachment',
                    args=[self.project_b.project_id, task.pk]),
            {'file': _photo()},
        )
        self.assertEqual(response.status_code, 404)

    def test_an_unrelated_site_engineer_cannot_change_a_task_status(self):
        """Finding 3. The role-matcher is portfolio-blind on its own: se_a holds the Site
        Engineer role, and every project has Site Engineer tasks, so before 0.2 the role
        comparison alone let them drive any of them."""
        task = self._a_task(self.project_b)
        before = task.status
        response = _client_for(self.se_a).post(
            reverse('task_status_update', args=[self.project_b.project_id, task.pk]),
            {'status': Task.IN_PROGRESS},
        )
        self.assertEqual(response.status_code, 404)
        task.refresh_from_db()
        self.assertEqual(task.status, before)

    def test_an_unrelated_site_engineer_cannot_set_a_task_due_date(self):
        task = self._a_task(self.project_b)
        response = _client_for(self.se_a).post(
            reverse('task_set_due_date', args=[self.project_b.project_id, task.pk]),
            {'due_date': date.today().isoformat()},
        )
        self.assertEqual(response.status_code, 404)
        task.refresh_from_db()
        self.assertIsNone(task.due_date)

    def test_an_unrelated_coordinator_cannot_comment_on_a_task(self):
        task = self._a_task(self.project_b)
        response = _client_for(self.coord_a).post(
            reverse('create_task_comment', args=[self.project_b.project_id, task.pk]),
            {'content': 'I should not be able to write this.'},
        )
        self.assertEqual(response.status_code, 404)


# ---------------------------------------------------------------------------
# Finding 2 — the eight Issue endpoints
# ---------------------------------------------------------------------------

class IssueEndpointIsolationTests(AccessIsolationBase):
    """The Issue endpoints resolve their project through `issue.project` rather than from
    the URL, so they needed the same fix in a different shape. Before 0.2 any
    authenticated non-PM reached every one of them on every issue in the portfolio."""

    def test_an_unrelated_site_engineer_cannot_open_issue_detail(self):
        issue = self._an_issue(self.project_b, self.pm_b)
        response = _client_for(self.se_a).get(
            reverse('issue_detail', args=[issue.pk]))
        self.assertEqual(response.status_code, 404)

    def test_an_unrelated_site_engineer_cannot_resolve_an_issue(self):
        """resolve_issue is the one endpoint where a wrong gate LEAVES THE SYSTEM — it
        sends WhatsApp and email to the project managers, the assignee and the raiser. The
        scope check sits immediately after `project = issue.project` and before the status
        transition, so a refused caller triggers no notification at all."""
        issue = self._an_issue(self.project_b, self.pm_b)
        _client_for(self.pm_b).post(reverse('update_issue_status', args=[issue.pk]))
        issue.refresh_from_db()
        self.assertEqual(issue.status, Issue.IN_PROGRESS)

        response = _client_for(self.se_a).post(
            reverse('resolve_issue', args=[issue.pk]),
            {'resolution_note': 'not mine to resolve'},
        )
        self.assertEqual(response.status_code, 404)
        issue.refresh_from_db()
        self.assertEqual(issue.status, Issue.IN_PROGRESS)
        self.assertIsNone(issue.resolved_at)

    def test_an_unrelated_design_user_cannot_advance_an_issue_status(self):
        issue = self._an_issue(self.project_b, self.pm_b)
        response = _client_for(self.design_a).post(
            reverse('update_issue_status', args=[issue.pk]))
        self.assertEqual(response.status_code, 404)
        issue.refresh_from_db()
        self.assertEqual(issue.status, Issue.OPEN)

    def test_an_unrelated_coordinator_cannot_assign_an_issue(self):
        issue = self._an_issue(self.project_b, self.pm_b)
        response = _client_for(self.coord_a).post(
            reverse('assign_issue', args=[issue.pk]),
            {'assigned_to': str(self.se_b.pk)},
        )
        self.assertEqual(response.status_code, 404)

    def test_an_unrelated_coordinator_cannot_comment_on_an_issue(self):
        issue = self._an_issue(self.project_b, self.pm_b)
        response = _client_for(self.coord_a).post(
            reverse('create_issue_comment', args=[issue.pk]),
            {'content': 'not my project'},
        )
        self.assertEqual(response.status_code, 404)

    def test_an_unrelated_site_engineer_cannot_raise_an_issue_on_a_project(self):
        response = _client_for(self.se_a).post(
            reverse('create_project_issue', args=[self.project_b.project_id]),
            {'title': 'Should never exist', 'severity': Issue.LOW,
             'assigned_to': str(self.se_b.pk)},
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(Issue.objects.filter(title='Should never exist').exists())


class IssueAssigneeNarrowingTests(AccessIsolationBase):
    """`issue_detail` rendered EVERY active UserProfile in the company into the assignee
    dropdown, and `assign_issue` accepted any pk that came back. Both now resolve through
    _issue_assignable_profiles(project)."""

    def test_assign_issue_refuses_a_profile_with_no_relationship_to_the_project(self):
        """se_b is a real, active Site Engineer — they are refused for the project
        relationship they lack, not for being a bad pk."""
        issue = self._an_issue(self.project_a, self.pm_a)
        self.assertTrue(UserProfile.objects.filter(pk=self.se_b.pk, is_active=True).exists())

        response = _client_for(self.pm_a).post(
            reverse('assign_issue', args=[issue.pk]),
            {'assigned_to': str(self.se_b.pk)},
        )
        self.assertEqual(response.status_code, 302)   # redirect back with an error message
        issue.refresh_from_db()
        self.assertNotEqual(issue.assigned_to_id, self.se_b.pk)

    def test_assign_issue_still_accepts_a_profile_related_to_the_project(self):
        """The positive half — se_a holds tasks on project A, so they remain assignable."""
        issue = self._an_issue(self.project_a, self.pm_a)
        response = _client_for(self.pm_a).post(
            reverse('assign_issue', args=[issue.pk]),
            {'assigned_to': str(self.se_a.pk)},
        )
        self.assertEqual(response.status_code, 302)
        issue.refresh_from_db()
        self.assertEqual(issue.assigned_to_id, self.se_a.pk)

    def test_the_assignee_dropdown_no_longer_lists_the_whole_company(self):
        issue = self._an_issue(self.project_a, self.pm_a)
        response = _client_for(self.pm_a).get(reverse('issue_detail', args=[issue.pk]))
        self.assertEqual(response.status_code, 200)
        listed = {p.pk for p in response.context['all_profiles']}

        self.assertIn(self.pm_a.pk, listed)        # assigned PM
        self.assertIn(self.coord_a.pk, listed)     # coordinator
        self.assertIn(self.se_a.pk, listed)        # holds tasks on this project
        self.assertIn(self.design_a.pk, listed)    # assigned_design on this project

        for stranger in (self.pm_b, self.coord_b, self.se_b, self.design_b, self.ceo):
            with self.subTest(stranger=stranger.user.username):
                self.assertNotIn(stranger.pk, listed)


# ---------------------------------------------------------------------------
# Findings 1 and 5 — role gates that lacked a scope gate
# ---------------------------------------------------------------------------

class RoleGateScopingTests(AccessIsolationBase):

    def test_an_unrelated_site_engineer_cannot_confirm_a_grn(self):
        """AUDIT FINDING 1 — the reason a site engineer could not be given a login.
        `@role_required(['Site Engineer'])` had no project term, so any SE could sign off
        receipt of materials at any site in the portfolio."""
        challan = self._a_challan(self.project_b)
        line = challan.line_items.first()

        response = _client_for(self.se_a).post(
            reverse('confirm_grn', args=[self.project_b.project_id, challan.pk]),
            {f'received_qty_{line.pk}': '10', f'damaged_qty_{line.pk}': '0'},
        )
        self.assertEqual(response.status_code, 404)
        challan.refresh_from_db()
        self.assertEqual(challan.status, DeliveryChallan.EXPECTED)
        line.refresh_from_db()
        self.assertIsNone(line.received_quantity)

    def test_the_projects_own_site_engineer_can_still_confirm_a_grn(self):
        """The relationship the lockdown had to preserve — pinned in the baseline too, and
        repeated here so this file cannot pass by refusing every site engineer."""
        challan = self._a_challan(self.project_b)
        line = challan.line_items.first()
        stub_delivery_storage(self)   # GRN-P: the delivery photo goes to a mock bucket

        response = _client_for(self.se_b).post(
            reverse('confirm_grn', args=[self.project_b.project_id, challan.pk]),
            with_grn_photo({f'received_qty_{line.pk}': '10', f'damaged_qty_{line.pk}': '0'}),
        )
        self.assertEqual(response.status_code, 302)
        line.refresh_from_db()
        self.assertEqual(line.received_quantity, Decimal('10.00'))

    def test_a_pm_cannot_set_milestone_amounts_on_another_pms_project(self):
        """AUDIT FINDING 5. `@role_required(['BD','PM'])` with no ownership term — a write
        straight onto the commercial terms of somebody else's contract."""
        response = _client_for(self.pm_a).post(
            reverse('set_milestone_amounts', args=[self.project_b.project_id]),
            data='{"m1_amount": "1", "m2_amount": "1", "m3_amount": "1"}',
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 404)

    def test_a_pm_can_still_set_milestone_amounts_on_their_own_project(self):
        response = _client_for(self.pm_a).post(
            reverse('set_milestone_amounts', args=[self.project_a.project_id]),
            data='{"m1_amount": "100000", "m2_amount": "100000", "m3_amount": "100000"}',
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])

    def _site_payment(self):
        """A payment on an order sized against project_b — the shape every raise writes."""
        vendor = Vendor.objects.create(name='Acme Supplies')
        order = VendorOrder.objects.create(
            vendor=vendor, project_type='Residential', created_by=self.scm,
            total_amount=Decimal('50000.00'))
        VendorOrderSite.objects.create(order=order, project=self.project_b)
        return PaymentRequest.objects.create(
            project=self.project_b, vendor=vendor, amount=Decimal('50000.00'),
            requested_by=self.pm_b.user, vendor_order=order)

    def test_a_pm_cannot_read_another_pms_payment_request(self):
        """The vendor invoice number, the amount and the document URL were all readable by
        any PM in the company. O6: the old URL is a redirect to the order page, and THAT
        page is the gate — user_can_view_vendor_order() refuses a PM with no site on it."""
        pr = self._site_payment()
        response = _client_for(self.pm_a).get(
            reverse('payment_request_detail', args=[self.project_b.project_id, pr.pk]),
            follow=True)
        self.assertEqual(response.status_code, 403)

    def test_the_owning_pm_can_still_read_their_own_payment_request(self):
        pr = self._site_payment()
        response = _client_for(self.pm_b).get(
            reverse('payment_request_detail', args=[self.project_b.project_id, pr.pk]),
            follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.redirect_chain[-1][0],
                         reverse('vendor_order_detail', args=[pr.vendor_order_id])
                         + f'#payment-{pr.pk}')


# ---------------------------------------------------------------------------
# Findings 8 and 9 — the two missing dashboard gates
# ---------------------------------------------------------------------------

# DASH-B4: this class exercises a retired dashboard page itself, so the redirect to the
# Site Dashboard is switched off for it. Remove it with the old views (deletion commit).
@override_settings(RETIRED_DASHBOARDS_REDIRECT=False)
class DashboardGateTests(AccessIsolationBase):

    def test_a_site_engineer_is_refused_the_ceo_dashboard(self):
        """AUDIT FINDING 8. The docstring said "Access: CEO role only"; the view carried
        @login_required alone, so every authenticated user read the whole portfolio's
        financial position."""
        response = _client_for(self.se_a).get(reverse('dashboard_ceo'))
        self.assertEqual(response.status_code, 403)

    def test_the_ceo_and_the_admin_roles_still_reach_the_ceo_dashboard(self):
        """Admin and System Admin are unrestricted per execution-model §2 D-4."""
        for profile in (self.ceo, self.admin, self.sysadmin):
            with self.subTest(role=profile.role):
                response = _client_for(profile).get(reverse('dashboard_ceo'))
                self.assertEqual(response.status_code, 200)

    def test_the_task_drill_down_denies_a_role_with_no_branch(self):
        """AUDIT FINDING 9. Six roles reached every active project by falling off the end
        of the if/elif chain. Every role now has an explicit branch and the final `else`
        denies, so a blank role — and any role added to ROLE_CHOICES later — sees nothing
        until somebody chooses what it should see."""
        blank = _profile('iso_blank', '')
        for project in (self.project_a, self.project_b):
            Task.objects.filter(phase__project=project).update(due_date=date.today())

        response = _client_for(blank).get(reverse('tasks_due_today'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_count'], 0)
        self.assertEqual(response.context['groups'], [])

    def test_the_task_drill_down_is_still_scoped_for_a_coordinator(self):
        for project in (self.project_a, self.project_b):
            Task.objects.filter(phase__project=project).update(due_date=date.today())

        response = _client_for(self.coord_a).get(reverse('tasks_due_today'))
        self.assertEqual(response.status_code, 200)
        ids = {g['project'].project_id for g in response.context['groups']}
        self.assertEqual(ids, {self.project_a.project_id})

    def test_the_task_drill_down_is_still_portfolio_wide_for_scm(self):
        """Finding 9 is only PARTIALLY closed, and this pins which part. SCM, Finance, BD,
        CEO and the admin roles keep portfolio-wide task visibility by the 25 Aug decision
        — what changed is that they now have it by an explicit branch instead of by
        falling through. If SCM is ever narrowed, this test is the one to revisit."""
        for project in (self.project_a, self.project_b):
            Task.objects.filter(phase__project=project).update(due_date=date.today())

        response = _client_for(self.scm).get(reverse('tasks_due_today'))
        self.assertEqual(response.status_code, 200)
        ids = {g['project'].project_id for g in response.context['groups']}
        self.assertEqual(ids, {self.project_a.project_id, self.project_b.project_id})


# ---------------------------------------------------------------------------
# Finding 15 — the role_required fail-open
# ---------------------------------------------------------------------------

class ProfilelessUserTests(AccessIsolationBase):
    """`role_required` treated a user with no UserProfile as 'Admin', so a superuser
    created by `createsuperuser` passed all 33 @role_required(['Admin']) screens — while
    every permissions.py helper refused the same user."""

    def _profileless_superuser(self):
        user = User.objects.create_superuser(
            username='iso_root', email='root@example.com', password='pw12345')
        UserProfile.objects.filter(user=user).delete()
        user.refresh_from_db()
        return user

    def test_a_profileless_user_is_refused_an_admin_screen(self):
        user = self._profileless_superuser()
        client = Client()
        client.force_login(user)
        response = client.get(reverse('admin_master_switches'))
        self.assertEqual(response.status_code, 403)

    def test_a_profileless_user_is_refused_every_admin_panel_screen(self):
        user = self._profileless_superuser()
        client = Client()
        client.force_login(user)
        for name in ('admin_master_switches', 'admin_user_management',
                     'admin_notification_prefs', 'admin_departments'):
            with self.subTest(screen=name):
                self.assertEqual(client.get(reverse(name)).status_code, 403)

    def test_a_real_admin_still_reaches_the_admin_panel(self):
        """The other half — the fail-open closure must not cost a genuine Admin anything."""
        response = _client_for(self.admin).get(reverse('admin_master_switches'))
        self.assertEqual(response.status_code, 200)

    def test_the_login_page_does_not_loop_for_a_profileless_user(self):
        """get_user_dashboard() now answers NO_PROFILE_URL ('/login/') for a profile-less
        user instead of claiming the admin dashboard is their home. login_view carries a
        same-target guard so that cannot become a redirect loop."""
        user = self._profileless_superuser()
        client = Client()
        client.force_login(user)
        response = client.get('/login/')
        self.assertEqual(response.status_code, 200)


class DenialResponseShapeTests(AccessIsolationBase):
    """0.2 standardised authorisation denial on HttpResponseForbidden.

    Before this, `role_required` redirected with a flash message while every
    permissions.py-gated view returned 403 — two denial semantics, which let a probe tell
    "wrong role" from "not yours" and use the difference as an oracle.
    """

    def test_a_wrong_role_gets_403_rather_than_a_redirect(self):
        response = _client_for(self.se_a).get(reverse('admin_master_switches'))
        self.assertEqual(response.status_code, 403)

    def test_an_unauthenticated_user_is_still_redirected_to_login(self):
        """Authentication and authorisation stay distinguishable, deliberately: a caller
        who has not logged in is sent to log in, not given a 403 they cannot act on."""
        response = Client().get(reverse('admin_master_switches'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response['Location'])


# ---------------------------------------------------------------------------
# Task 1 — System Admin
# ---------------------------------------------------------------------------

class SystemAdminUnrestrictedTests(AccessIsolationBase):
    """The one part of 0.2 that WIDENS rather than narrows, and it had to.

    user_can_view_project() had no System Admin branch, so it returned False for them on
    every project they did not personally manage. They reached the product only because
    the PM-only guard did not name them — remove that guard without adding this branch and
    System Admin loses everything. execution-model §2 D-4: Admin and System Admin are
    unrestricted.
    """

    def test_system_admin_reaches_a_project_they_have_no_relationship_to(self):
        response = _client_for(self.sysadmin).get(
            reverse('project_overview', args=[self.project_a.project_id]))
        self.assertEqual(response.status_code, 200)

    def test_system_admin_reaches_an_unrelated_projects_task_and_timeline(self):
        client = _client_for(self.sysadmin)
        task = self._a_task(self.project_b)
        for url in (
            reverse('task_detail', args=[self.project_b.project_id, task.pk]),
            reverse('project_timeline', args=[self.project_b.project_id]),
        ):
            with self.subTest(url=url):
                self.assertEqual(client.get(url).status_code, 200)

    def test_the_system_admin_widening_did_not_reach_the_boq(self):
        """THE STOP CONDITION FOR TASK 1, pinned as a test. user_can_view_project_boq()
        keeps its own BOQ_PORTFOLIO_READ_ROLES frozenset, which does not list System Admin,
        and does not defer to user_can_view_project(). Widening project visibility must
        never widen BOQ access as a side effect."""
        response = _client_for(self.sysadmin).get(
            reverse('boq_detail', args=[self.project_a.project_id]))
        self.assertEqual(response.status_code, 403)


# ---------------------------------------------------------------------------
# Closeout step 3 — the site QA/QC engineer's grant, and its edges
# ---------------------------------------------------------------------------

class WorksOnSiteMatchesViewTests(AccessIsolationBase):
    """THE Q-A PROOF ON THIS FILE'S OWN FIXTURE. The role-match gates now also ask
    user_works_on_site(); that adds no refusal for anyone this suite already pins only
    if, with no QA/QC assignment anywhere, it answers exactly as user_can_view_project()
    does — for every actor here and both projects. Every other test in this file runs
    unchanged against the new gates; this one says why they can."""

    def test_every_actor_on_both_projects(self):
        actors = [self.finance, self.pm_a, self.coord_a, self.se_a, self.design_a,
                  self.pm_b, self.coord_b, self.se_b, self.design_b, self.scm, self.ceo,
                  self.admin, self.sysadmin]
        for actor in actors:
            for project in (self.project_a, self.project_b):
                with self.subTest(actor=actor.user.username, project=project.project_id):
                    self.assertEqual(user_works_on_site(actor.user, project),
                                     user_can_view_project(actor.user, project))


class QaqcAssignmentIsolationTests(QaqcFixture):
    """The negative half of closeout step 3 (tests_qaqc_assignment holds the positive).

    The assignment grants the engineer VIEW and APPROVE/REJECT on ONE site. Pinned here:
    nothing on any other site (test 2), nothing the moment the assignment ends or is
    replaced (test 3), and — the tripwire — a refusal on every endpoint that does the
    site's work rather than checking it, on the very site they are assigned to.
    """

    def setUp(self):
        super().setUp()
        self._assign(self.site_a, self.qaqc)
        self.client_q = _client_for(self.qaqc)
        self.task = self._se_task(self.site_a)

    def _url(self, name, site=None, *extra):
        return reverse(name, args=[(site or self.site_a).project_id, *extra])

    # -- test 2: another site ------------------------------------------------

    def _refused_everywhere_on(self, site, task):
        for url, method in (
            (self._url('project_overview', site), 'get'),
            (self._url('task_detail', site, task.pk), 'get'),
            (self._url('task_approve', site, task.pk), 'post'),
            (self._url('task_reject', site, task.pk), 'post'),
        ):
            with self.subTest(url=url):
                response = getattr(self.client_q, method)(url, {'approval_remarks': 'x'})
                self.assertEqual(response.status_code, 404)

    def test_an_unassigned_site_is_invisible(self):
        self._refused_everywhere_on(self.site_b, self._se_task(self.site_b))

    def test_the_approval_predicate_is_scoped_to_the_assigned_site(self):
        self.assertTrue(user_can_approve_task(self.qaqc.user, self.site_a))
        self.assertFalse(user_can_approve_task(self.qaqc.user, self.site_b))
        self.assertFalse(user_can_view_project(self.qaqc.user, self.site_b))

    # -- test 3: ended / replaced -------------------------------------------

    def test_access_is_gone_the_moment_the_assignment_ends(self):
        self._end(self.site_a)
        self._refused_everywhere_on(self.site_a, self.task)

    def test_access_is_gone_the_moment_the_engineer_is_replaced(self):
        self._assign(self.site_a, self.spare)
        self._refused_everywhere_on(self.site_a, self.task)

    # -- the tripwire: the assigned site, every do-the-work endpoint ----------

    def test_cannot_change_task_status_from_either_screen(self):
        for name in ('task_status_update', 'task_detail_status_update'):
            with self.subTest(endpoint=name):
                response = self.client_q.post(
                    self._url(name, None, self.task.pk),
                    {'status': Task.IN_PROGRESS,
                     'due_date': (date.today() + timedelta(days=7)).isoformat()})
                self.assertEqual(response.status_code, 403)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, Task.NOT_STARTED)

    def test_cannot_edit_a_due_date(self):
        response = self.client_q.post(
            self._url('task_set_due_date', None, self.task.pk),
            {'due_date': (date.today() + timedelta(days=9)).isoformat()})
        self.assertEqual(response.status_code, 403)
        self.task.refresh_from_db()
        self.assertIsNone(self.task.due_date)

    def test_cannot_answer_a_checklist(self):
        checklist = Checklist.objects.create(name='Earthing', code='qq-earthing', version_no=1)
        item = ChecklistItem.objects.create(checklist=checklist, label='Pit depth OK', order=1)
        checklist.activate()
        ChecklistTaskLink.objects.create(checklist=checklist, task_name=self.task.task_name,
                                         project_type='OPEX')
        response = self.client_q.post(
            self._url('checklist_item_complete', None, self.task.pk, item.pk),
            {'answer': 'yes', 'photo': _photo()})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(ChecklistItemCompletion.objects.filter(item=item).exists())
        page = self.client_q.get(self._url('task_detail', None, self.task.pk))
        self.assertFalse(page.context['can_complete_items'])

    def test_cannot_confirm_a_grn_and_is_not_shown_the_form(self):
        challan = DeliveryChallan.objects.create(
            project=self.site_a, dc_number='DC-QQ-1', dc_date=date.today(),
            status=DeliveryChallan.EXPECTED, created_by=self.scm)
        response = self.client_q.post(self._url('confirm_grn', None, challan.pk), {})
        self.assertEqual(response.status_code, 403)
        page = self.client_q.get(self._url('delivery_challan_detail', None, challan.pk))
        self.assertEqual(page.status_code, 200)
        self.assertFalse(page.context['can_confirm_grn'])
        self.assertNotContains(page, 'closeout step 3')   # template comment did not leak
        worker_page = _client_for(self.worker).get(
            self._url('delivery_challan_detail', None, challan.pk))
        self.assertTrue(worker_page.context['can_confirm_grn'])

    def test_cannot_assign_a_task(self):
        url = self._url('task_assign', None, self.task.pk)
        self.assertEqual(self.client_q.get(url).status_code, 403)
        self.assertEqual(self.client_q.post(url, {'assigned_to': self.spare.pk}).status_code,
                         403)
        self.task.refresh_from_db()
        self.assertEqual(self.task.assigned_to, self.worker)

    def test_cannot_waive_a_punch_point(self):
        point = PunchPoint.objects.create(task=self.task, reason='Gap in conduit',
                                          raised_by=self.qaqc)
        response = self.client_q.post(self._url('punch_point_waive', None, point.pk),
                                      {'waiver_reason': 'Accept'})
        self.assertEqual(response.status_code, 403)
        point.refresh_from_db()
        self.assertEqual(point.status, PunchPoint.OPEN)

    def test_cannot_mark_a_task_not_applicable(self):
        response = self.client_q.post(
            self._url('task_set_not_applicable', None, self.task.pk),
            {'not_applicable': '1', 'reason': 'Out of scope'})
        self.assertEqual(response.status_code, 403)
        self.task.refresh_from_db()
        self.assertFalse(self.task.is_not_applicable)

    def test_cannot_touch_the_boq(self):
        self.assertFalse(user_can_edit_project_boq(self.qaqc.user, self.site_a))
        self.assertFalse(user_can_view_project_boq(self.qaqc.user, self.site_a))
        self.assertEqual(self.client_q.post(self._url('opex_boq_entry'), {}).status_code, 403)

    def test_cannot_submit_a_task_for_approval(self):
        response = self.client_q.post(
            self._url('task_submit_for_approval', None, self.task.pk),
            {'submission_remarks': 'x'})
        self.assertEqual(response.status_code, 403)


# ---------------------------------------------------------------------------
# CL-G tripwire — a view-only grant never opens a work gate, whatever the role
# ---------------------------------------------------------------------------

class ViewOnlyGrantNeverOpensWorkTripwireTests(QaqcFixture):
    """CL-G, hardened for closeout spec v2.4 (CL-9 amended, CL-I).

    A view-only grant lets a person SEE a site; it never lets them do its work. For every
    role in QAQC_ENGINEER_ROLES, a QA/QC assignment alone must leave user_works_on_site()
    False and keep task status, due date, checklist answering and GRN shut on the site —
    on a task of the engineer's OWN role, so the role match is satisfied and the refusal
    can only come from the missing working relationship.

    ANY FUTURE VIEW-ONLY GRANT (an HSE or O&M viewer, say) MUST BE ADDED TO `_grants()`
    and pass this test too. If a role is added to QAQC_ENGINEER_ROLES, add its row there:
    test_every_engineer_role_is_covered fails until you do.
    """

    #: The OPEX v1 template task whose assigned_role matches each engineer role.
    OWN_ROLE_TASK = {
        'Site Engineer':       None,   # the worker's task, from QaqcFixture._se_task
        'PM':                  'Net Metering Approval',
        'Project Coordinator': 'Completion Certificates (Paperwork)',
    }

    def setUp(self):
        super().setUp()
        # A coordinator of site_b, and pm_b (site_b's PM): each manages a site, just
        # not site_a, where they are tried as its QA/QC engineer (CL-A v2.4).
        self.coord_b = _profile('qq_coord_b', 'Project Coordinator')
        self.site_b.coordinators.add(self.coord_b)
        # Every own-role task is held by someone on site_a, so no gate refuses earlier on
        # "unassigned" and each refusal below is the working-relationship term's. Activation
        # leaves the coordinator's task unassigned; site_a's own coordinator takes it.
        assign_tasks_to(Task.objects.filter(
            phase__project=self.site_a, assigned_to__isnull=True,
            task_name=self.OWN_ROLE_TASK['Project Coordinator']), self.coord_a)

    def _grants(self):
        """(label, profile, task on site_a of that profile's own role) per grant."""
        rows = []
        for profile in (self.qaqc, self.pm_b, self.coord_b):
            name = self.OWN_ROLE_TASK[profile.role]
            task = (self._se_task(self.site_a) if name is None
                    else Task.objects.get(phase__project=self.site_a, task_name=name))
            self.assertIsNotNone(task.assigned_to_id, f'fixture: {task.task_name} unassigned')
            rows.append((f'QA/QC engineer ({profile.role})', profile, task))
        return rows

    def _grant(self, profile):
        response = self._assign(self.site_a, profile)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(user_can_view_project(profile.user, self.site_a),
                        'fixture: the grant did not grant view')

    def test_every_engineer_role_is_covered(self):
        from .permissions import QAQC_ENGINEER_ROLES
        self.assertEqual(set(self.OWN_ROLE_TASK), set(QAQC_ENGINEER_ROLES))
        self.assertEqual({p.role for _, p, _ in self._grants()}, set(QAQC_ENGINEER_ROLES))

    def test_the_grant_never_makes_works_on_site_true(self):
        for label, profile, _task in self._grants():
            with self.subTest(grant=label):
                self._grant(profile)
                self.assertFalse(user_works_on_site(profile.user, self.site_a))

    def test_task_status_stays_shut(self):
        for label, profile, task in self._grants():
            with self.subTest(grant=label):
                self._grant(profile)
                before = task.status
                response = _client_for(profile).post(
                    reverse('task_status_update', args=[self.site_a.project_id, task.pk]),
                    {'status': Task.IN_PROGRESS,
                     'due_date': (date.today() + timedelta(days=7)).isoformat()})
                self.assertEqual(response.status_code, 403)
                task.refresh_from_db()
                self.assertEqual(task.status, before)

    def test_due_date_stays_shut(self):
        for label, profile, task in self._grants():
            with self.subTest(grant=label):
                self._grant(profile)
                before = task.due_date
                response = _client_for(profile).post(
                    reverse('task_set_due_date', args=[self.site_a.project_id, task.pk]),
                    {'due_date': (date.today() + timedelta(days=9)).isoformat()})
                self.assertEqual(response.status_code, 403)
                task.refresh_from_db()
                self.assertEqual(task.due_date, before)

    def test_checklist_answering_stays_shut(self):
        for n, (label, profile, task) in enumerate(self._grants()):
            with self.subTest(grant=label):
                self._grant(profile)
                checklist = Checklist.objects.create(
                    name=f'Tripwire {n}', code=f'qq-tripwire-{n}', version_no=1)
                item = ChecklistItem.objects.create(checklist=checklist, label='Done right',
                                                    order=1)
                checklist.activate()
                ChecklistTaskLink.objects.create(checklist=checklist, task_name=task.task_name,
                                                 project_type='OPEX')
                response = _client_for(profile).post(
                    reverse('checklist_item_complete',
                            args=[self.site_a.project_id, task.pk, item.pk]),
                    {'answer': 'yes', 'photo': _photo()})
                self.assertEqual(response.status_code, 403)
                self.assertFalse(ChecklistItemCompletion.objects.filter(item=item).exists())
                page = _client_for(profile).get(
                    reverse('task_detail', args=[self.site_a.project_id, task.pk]))
                self.assertFalse(page.context['can_complete_items'])

    # -- CL-A v2.5: the engineer may hold tasks, and works only those ----------------

    #: A task each engineer role may be handed on site_a, other than OWN_ROLE_TASK's.
    #: A Site Engineer engineer may hold no Site Engineer task, so they are given a PM
    #: task the way only the Django admin could (no role rule there, G88).
    HELD_TASK = {
        'Site Engineer':       'Post-Installation Approvals',
        'PM':                  'CEIG Approval',
        'Project Coordinator': None,   # the template has one; a second is added below
    }

    def _hold(self, profile):
        """Hand `profile` a task on site_a (through the chokepoint, as the admin and the
        assign views do) and return it."""
        name = self.HELD_TASK[profile.role]
        if name is None:
            other = Task.objects.get(phase__project=self.site_a,
                                     task_name=self.OWN_ROLE_TASK['Project Coordinator'])
            held = Task.objects.create(phase=other.phase, task_name='Handover paperwork',
                                       task_order=999, assigned_role=other.assigned_role)
        else:
            held = Task.objects.get(phase__project=self.site_a, task_name=name)
        assign_task_to(held, profile)
        return held

    def test_holding_a_task_never_makes_works_on_site_true(self):
        """Ruling Q2: user_works_on_site stays False for the site's QA/QC engineer, any
        role, whatever tasks they hold — including a Site Engineer engineer, for whom a
        held task is otherwise exactly the site's working relationship."""
        for label, profile, _task in self._grants():
            with self.subTest(grant=label):
                self._grant(profile)
                self._hold(profile)
                self.assertFalse(user_works_on_site(profile.user, self.site_a))
                self.assertTrue(user_can_view_project(profile.user, self.site_a))

    def test_holding_a_task_never_opens_the_sites_other_tasks(self):
        """Every OTHER task of the engineer's own role stays shut — status, due date and
        checklist answering — after they are handed a task on the site."""
        for n, (label, profile, task) in enumerate(self._grants()):
            with self.subTest(grant=label):
                self._grant(profile)
                held = self._hold(profile)
                self.assertNotEqual(held.pk, task.pk)
                before = (task.status, task.due_date)
                status = _client_for(profile).post(
                    reverse('task_status_update', args=[self.site_a.project_id, task.pk]),
                    {'status': Task.IN_PROGRESS})
                self.assertEqual(status.status_code, 403)
                due = _client_for(profile).post(
                    reverse('task_set_due_date', args=[self.site_a.project_id, task.pk]),
                    {'due_date': (date.today() + timedelta(days=9)).isoformat()})
                self.assertEqual(due.status_code, 403)
                task.refresh_from_db()
                self.assertEqual((task.status, task.due_date), before)
                checklist = Checklist.objects.create(
                    name=f'Held tripwire {n}', code=f'qq-held-tripwire-{n}', version_no=1)
                item = ChecklistItem.objects.create(checklist=checklist, label='Done right',
                                                    order=1)
                checklist.activate()
                ChecklistTaskLink.objects.create(checklist=checklist, task_name=task.task_name,
                                                 project_type='OPEX')
                answer = _client_for(profile).post(
                    reverse('checklist_item_complete',
                            args=[self.site_a.project_id, task.pk, item.pk]),
                    {'answer': 'yes', 'photo': _photo()})
                self.assertEqual(answer.status_code, 403)
                self.assertFalse(ChecklistItemCompletion.objects.filter(item=item).exists())

    def test_grn_stays_shut(self):
        for n, (label, profile, _task) in enumerate(self._grants()):
            with self.subTest(grant=label):
                self._grant(profile)
                challan = DeliveryChallan.objects.create(
                    project=self.site_a, dc_number=f'DC-TRIP-{n}', dc_date=date.today(),
                    status=DeliveryChallan.EXPECTED, created_by=self.scm)
                response = _client_for(profile).post(
                    reverse('confirm_grn', args=[self.site_a.project_id, challan.pk]), {})
                self.assertEqual(response.status_code, 403)
                challan.refresh_from_db()
                self.assertEqual(challan.status, DeliveryChallan.EXPECTED)
                page = _client_for(profile).get(
                    reverse('delivery_challan_detail', args=[self.site_a.project_id, challan.pk]))
                self.assertEqual(page.status_code, 200)
                self.assertFalse(page.context['can_confirm_grn'])


# ---------------------------------------------------------------------------
# OM-R-B3a — a ticket assignment grants nothing on the site (answer Q1 (c))
# ---------------------------------------------------------------------------

class OmTicketGrantsNoSiteTripwireTests(TicketFixture):
    """OM-R-B3a, answer Q1 (c): assigning a Residential O&M ticket to a Site Engineer
    adds NO grant to _project_visibility / view_grants. The engineer works the ticket
    through the ticket pages alone (user_can_read_om_ticket / user_can_act_on_om_ticket);
    the SITE stays exactly as closed to them as to a Site Engineer with no ticket.

    Every test compares `se_t` (holding a started ticket on project A, and no task
    anywhere) with `se_2`, an identical Site Engineer with no ticket: the two must get
    the SAME answer from every page, helper and work gate, and that answer must be a
    refusal. A difference means the ticket reopened something — fix the gate, not this
    test. The positive half (the ticket pages themselves) lives in tests_om_r_b3a.
    """

    def setUp(self):
        super().setUp()
        # A handover record on project A, so its file link is a real URL to refuse.
        response = self.record()
        self.assertEqual(response.status_code, 302)
        self.handover = self.active()
        self.se_task = Task.objects.filter(phase__project=self.project_a,
                                           assigned_role=Task.SITE_ENGINEER).first()
        self.assertIsNotNone(self.se_task.assigned_to_id, 'fixture: SE task unassigned')
        self.challan = DeliveryChallan.objects.create(
            project=self.project_a, dc_number='DC-OM-TRIP', dc_date=date.today(),
            status=DeliveryChallan.EXPECTED, created_by=self.scm)
        checklist = Checklist.objects.create(name='O&M tripwire', code='om-tripwire',
                                             version_no=1)
        self.item = ChecklistItem.objects.create(checklist=checklist, label='Done right',
                                                 order=1)
        checklist.activate()

    def _hold_ticket(self):
        """se_t is assigned a ticket on project A and starts it — the most authority a
        ticket ever gives. Asserts the ticket side works, or the refusals below would
        prove nothing."""
        ticket = self.assigned()
        self.assertEqual(self.ticket_act('start', self.se_t, ticket).status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, ResidentialTicket.IN_PROGRESS)
        self.assertTrue(user_can_read_om_ticket(self.se_t.user, ticket))
        self.assertTrue(user_can_act_on_om_ticket(self.se_t.user, ticket))
        self.assertFalse(Task.objects.filter(assigned_to=self.se_t).exists())
        return ticket

    def _pages(self):
        p = self.project_a.project_id
        return {
            'overview': reverse('project_overview', args=[p]),
            'task_detail': reverse('task_detail', args=[p, self.se_task.pk]),
            'timeline': reverse('project_timeline', args=[p]),
            'attendance': reverse('attendance_today', args=[p]),
            'challan': reverse('delivery_challan_detail', args=[p, self.challan.pk]),
            'handover_file': reverse('om_handover_file',
                                     args=[p, self.handover.pk, 'net-meter']),
            'equipment': reverse('om_equipment_register', args=[p]),
            'design_workspace': reverse('design_site_workspace', args=[p]),
            'design_survey': reverse('design_survey_download', args=[p]),
        }

    def _work_posts(self):
        p, t = self.project_a.project_id, self.se_task.pk
        future = (date.today() + timedelta(days=9)).isoformat()
        return {
            'task_status': (reverse('task_status_update', args=[p, t]),
                            {'status': Task.IN_PROGRESS, 'due_date': future}),
            'due_date': (reverse('task_set_due_date', args=[p, t]), {'due_date': future}),
            'checklist_answer': (reverse('checklist_item_complete', args=[p, t, self.item.pk]),
                                 {'answer': 'yes', 'photo': _photo()}),
            'confirm_grn': (reverse('confirm_grn', args=[p, self.challan.pk]), {}),
            'handover_record': (reverse('om_handover_record', args=[p]), self.form_data()),
            'handover_withdraw': (reverse('om_handover_withdraw', args=[p, self.handover.pk]),
                                  {'reason': 'Tripwire'}),
            'equipment_add': (reverse('om_equipment_add', args=[p]),
                              {'item_type': 'panel', 'serial': 'TRIP-1', 'make': 'X',
                               'model': 'Y', 'rating': '545', 'warranty_years': '12',
                               'performance_warranty_years': '25'}),
            'submit_for_approval': (reverse('task_submit_for_approval', args=[p, t]), {}),
            'approve': (reverse('task_approve', args=[p, t]), {}),
            'not_applicable': (reverse('task_set_not_applicable', args=[p, t]),
                               {'not_applicable': '1', 'reason': 'Tripwire'}),
        }

    def _state(self):
        """Everything the work gates above could change on project A."""
        self.se_task.refresh_from_db()
        self.challan.refresh_from_db()
        return (self.se_task.status, self.se_task.due_date, self.se_task.is_not_applicable,
                self.challan.status,
                ChecklistItemCompletion.objects.filter(item=self.item).count(),
                ResidentialHandover.objects.filter(project=self.project_a).count(),
                ResidentialHandover.objects.filter(withdrawn_at__isnull=False).count(),
                ResidentialEquipment.objects.filter(project=self.project_a).count())

    def test_view_and_work_answers_unchanged_for_everyone(self):
        people = [self.finance, self.pm_a, self.coord_a, self.se_a, self.design_a, self.pm_b,
                  self.scm, self.bd, self.ceo, self.admin, self.sysadmin, self.sayan,
                  self.se_t, self.se_2]

        def answers():
            return {(p.pk, s.pk): (user_can_view_project(p.user, s),
                                   user_works_on_site(p.user, s),
                                   user_can_manage_project(p.user, s),
                                   user_can_view_design(p.user, s))
                    for p in people for s in (self.project_a, self.project_b)}

        before = answers()
        self._hold_ticket()
        self.assertEqual(answers(), before)

    def test_site_pages_are_404_exactly_as_without_a_ticket(self):
        self._hold_ticket()
        holder, twin = _client_for(self.se_t), _client_for(self.se_2)
        for name, url in self._pages().items():
            with self.subTest(page=name):
                code = holder.get(url).status_code
                self.assertEqual(code, twin.get(url).status_code)
                self.assertEqual(code, 404)

    def test_helpers_refuse_the_ticket_holder(self):
        self._hold_ticket()
        stub_photo = type('Photo', (), {'withdrawn_at': None})()
        for profile in (self.se_t, self.se_2):
            user = profile.user
            with self.subTest(person=user.username):
                self.assertFalse(user_can_view_project(user, self.project_a))
                self.assertFalse(user_works_on_site(user, self.project_a))
                self.assertFalse(user_can_view_design(user, self.project_a))
                self.assertFalse(user_can_open_damage_photo(user, self.project_a, stub_photo))
                self.assertFalse(user_can_record_residential_handover(user, self.project_a))
                self.assertFalse(user_can_withdraw_residential_handover(user, self.project_a))
                self.assertFalse(user_can_edit_residential_equipment(user, self.project_a))
                self.assertFalse(user_can_approve_task(user, self.project_a))
                self.assertFalse(user_can_mark_task_not_applicable(user, self.se_task,
                                                                   self.project_a))
                self.assertFalse(_user_can_complete_checklist_item(user, self.se_task,
                                                                   self.project_a))

    def test_every_work_gate_refuses_exactly_as_without_a_ticket(self):
        self._hold_ticket()
        before = self._state()
        for name, (url, data) in self._work_posts().items():
            with self.subTest(gate=name):
                code = _client_for(self.se_t).post(url, data).status_code
                twin = _client_for(self.se_2).post(url, self._work_posts()[name][1]).status_code
                self.assertEqual(code, twin)
                self.assertIn(code, (403, 404))
        self.assertEqual(self._state(), before)

    def test_the_site_is_on_none_of_the_engineers_lists(self):
        self._hold_ticket()
        client = _client_for(self.se_t)
        for name in ('dashboard_site_engineer', 'tasks_due_today', 'tasks_due_soon',
                     'tasks_overdue'):
            with self.subTest(page=name):
                html = client.get(reverse(name)).content.decode()
                self.assertNotIn(self.project_a.project_id, html)


# ---------------------------------------------------------------------------
# OM-R-B6b — a visit assignment grants nothing on the site (RR-4, B6b-P2)
# ---------------------------------------------------------------------------

class OmVisitGrantsNoSiteTripwireTests(OmTicketGrantsNoSiteTripwireTests):
    """OM-R-B6b, B6b-P2: assigning a maintenance visit slot to a Site Engineer adds NO
    grant to _project_visibility / view_grants, exactly like a ticket. Every check of the
    ticket tripwire above runs again with `se_t` holding a STARTED visit on project A
    instead of a ticket (and still no task anywhere), compared with the twin `se_2`. The
    visit page itself (the positive half) lives in tests_om_r_b6b.

    `_hold_ticket` keeps the parent's name so every inherited test calls this version."""

    def _hold_ticket(self):
        """se_t is assigned a visit on project A and starts it — the most authority a
        visit gives before submit. The plan rows are written directly (the fixture's
        handover has no AMC, and the plan writers are pinned in tests_om_r_b6a); the
        assignment goes through the writer and the start through the screen, as in use.
        Asserts the visit side works, or the refusals would prove nothing."""
        visit_type = OMVisitType.objects.create(name='Panel cleaning', order=1)
        line = ResidentialScheduleLine.objects.create(
            project=self.project_a, visit_type=visit_type, interval_months=3,
            first_due=date.today(), created_by=self.sayan)
        slot = ResidentialVisitSlot.objects.create(line=line, rule_version=1, sequence=1,
                                                   original_due=date.today(),
                                                   current_due=date.today())
        OMChecklistPoint.objects.create(text='Modules clean', order=1)
        OMChecklistEvent.objects.create(kind=OMChecklistEvent.CONFIRMED, actor=self.sayan)
        om_visits.assign_slot(self.project_a, self.sayan.user, slot.pk,
                              ResidentialVisitSlot.PLANNED, self.se_t)
        response = _client_for(self.se_t).post(
            reverse('om_visit_start', args=[self.project_a.project_id, slot.pk]))
        self.assertEqual(response.status_code, 302)
        slot.refresh_from_db()
        self.assertEqual(slot.status, ResidentialVisitSlot.IN_PROGRESS)
        self.assertTrue(user_can_read_om_visit(self.se_t.user, slot, self.project_a))
        self.assertTrue(user_can_act_on_om_visit(self.se_t.user, slot))
        self.assertEqual(_client_for(self.se_t).get(
            reverse('om_visit', args=[self.project_a.project_id, slot.pk])).status_code, 200)
        self.assertFalse(Task.objects.filter(assigned_to=self.se_t).exists())
        return slot
