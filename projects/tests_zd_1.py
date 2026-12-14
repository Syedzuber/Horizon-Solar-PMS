"""ZD-1 (Zuber, 12 Dec 2026): the Zoho close date is not a completion deadline.

Pins:
  - the Closed Won webhook no longer writes target_commissioning_date, and still sets
    every other field it set before (Z1);
  - clear_zoho_target_dates: dry run, refusals, what it clears and keeps, its two log
    rows per clear, the archive file, the re-run rule and the race guard (Z2, P1-P5);
  - the readers render a project with a blank date without error, the BD dashboard
    explicitly (P6, go-ahead).

The CEO list's ORDER is deliberately not pinned for blank dates: it sorts by
target_commissioning_date, and SQLite (this suite) puts NULLs first where Postgres
(production) puts them last (ZD-1 go-ahead).

    python manage.py test projects.tests_zd_1 --settings=solarpms.test_settings
"""
import csv
import io
import json
import os
import tempfile
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .management.commands import clear_zoho_target_dates as cmd
from .models import (ActivityLog, Project, ProjectFieldEditLog, SitePmAssignment,
                     StatusTransition)
from .permissions import user_is_active_admin_or_system_admin
from .views import _get_ceo_dashboard_context

NOTE = 'Zoho close date, not a deadline (ZD-1)'
FIELD = 'target_commissioning_date'
PAST = date(2026, 1, 15)   # before every test's "today", so a date here reads Delayed


def _profile(username, role, email='', active=True):
    """A user whose signal-created profile carries `role`."""
    user = User.objects.create_user(username=username, password='x',
                                    email=email or f'{username}@example.com',
                                    first_name=username.title(), last_name='Test')
    profile = user.profile
    profile.role = role
    profile.is_active = active
    profile.save()
    return profile


def _site(name, *, deal='', target=None, created=None, status='Active', **extra):
    """A Residential project; `deal` set means "created by the Zoho webhook"."""
    p = Project.objects.create(customer_name=name, project_type='Residential',
                               status=status, zoho_deal_id=deal,
                               target_commissioning_date=target, **extra)
    if created is not None:
        # created_at is auto_now_add; the Draft-window tests need a chosen creation day.
        Project.objects.filter(pk=p.pk).update(created_at=created)
        p.refresh_from_db()
    return p


def _at(day):
    """Noon IST on `day`, so the local creation day is `day` whatever the UTC offset."""
    return timezone.make_aware(datetime(day.year, day.month, day.day, 12, 0))


def _run(*args):
    out = io.StringIO()
    call_command('clear_zoho_target_dates', *args, stdout=out)
    return out.getvalue()


class _ArchiveMixin:
    def setUp(self):
        super().setUp()
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)

    def path(self, name='archive.csv'):
        return os.path.join(self._dir.name, name)

    def read_archive(self, name='archive.csv'):
        with open(self.path(name), newline='', encoding='utf-8') as fh:
            return list(csv.DictReader(fh))


# ---------------------------------------------------------------------------
# Z1: the webhook
# ---------------------------------------------------------------------------

@override_settings(ZOHO_WEBHOOK_SECRET='zd1secret')
class WebhookTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.pm = _profile('zd1_zoho_pm', 'PM', email='zd1.pm@example.com')
        _profile('zd1_zoho_admin', 'Admin')

    def _post(self, **fields):
        payload = {
            'id': 'ZD1-DEAL-1', 'Stage': 'Closed Won',
            'Account_Name': 'Sharma Residence', 'Contact_Name': 'R. Sharma',
            'Mobile': '+91 98765-43210', 'Customer_Email': 'sharma@example.com',
            'City': 'Lucknow', 'State': 'Uttar Pradesh', 'Capacity_kW': '5.5 kW',
            'Amount': 'Rs 3,25,000', 'Assign_PM': 'zd1.pm@example.com',
            'Closing_Date': '2026-06-30',
        }
        payload.update(fields)
        return Client(SERVER_NAME='localhost').post(
            reverse('zoho_webhook'), data=json.dumps(payload),
            content_type='application/json', HTTP_X_WEBHOOK_TOKEN='zd1secret')

    @mock.patch('projects.views.notify')
    @mock.patch('projects.views.send_notification')
    def test_closed_won_creates_a_project_with_no_target_date(self, _send, _notify):
        self.assertEqual(self._post().status_code, 200)
        p = Project.objects.get(zoho_deal_id='ZD1-DEAL-1')
        self.assertIsNone(p.target_commissioning_date)

    @mock.patch('projects.views.notify')
    @mock.patch('projects.views.send_notification')
    def test_every_other_field_is_still_set(self, _send, _notify):
        """Regression on the full payload: only the Closing_Date mapping went."""
        self._post()
        p = Project.objects.get(zoho_deal_id='ZD1-DEAL-1')
        self.assertEqual(p.customer_name, 'Sharma Residence')
        self.assertEqual(p.customer_contact_person, 'R. Sharma')
        self.assertEqual(p.customer_phone, '9876543210')
        self.assertEqual(p.customer_email, 'sharma@example.com')
        self.assertEqual(p.city, 'Lucknow')
        self.assertEqual(p.state, 'Uttar Pradesh')
        self.assertEqual(p.project_type, 'Residential')
        self.assertEqual(p.dc_capacity_kw, Decimal('5.5'))
        self.assertIsNone(p.ac_capacity_kw)
        self.assertEqual(p.contract_value, Decimal('325000'))
        self.assertEqual(p.status, 'Draft')
        self.assertIsNone(p.created_by_id)
        self.assertEqual(p.site_address, '')
        self.assertEqual(p.assigned_pm_id, self.pm.pk)
        self.assertTrue(SitePmAssignment.objects.filter(site=p, pm=self.pm).exists())
        self.assertTrue(StatusTransition.objects.filter(
            project=p, to_status='Draft', reason_code='zoho_webhook').exists())
        self.assertTrue(ActivityLog.objects.filter(
            project=p, action_code='project_created_from_zoho').exists())
        self.assertEqual([c.args[0] for c in _notify.call_args_list], ['project_pm_assigned'])

    @mock.patch('projects.views.notify')
    @mock.patch('projects.views.send_notification')
    def test_a_malformed_or_missing_close_date_changes_nothing(self, _send, _notify):
        self._post(id='ZD1-DEAL-2', Closing_Date='not a date')
        self._post(id='ZD1-DEAL-3', Closing_Date=None)
        for deal in ('ZD1-DEAL-2', 'ZD1-DEAL-3'):
            self.assertIsNone(Project.objects.get(zoho_deal_id=deal).target_commissioning_date)


# ---------------------------------------------------------------------------
# The actor helper
# ---------------------------------------------------------------------------

class ActorHelperTests(TestCase):

    def test_active_admin_and_system_admin_only(self):
        self.assertTrue(user_is_active_admin_or_system_admin(_profile('zd1_h_a', 'Admin').user))
        self.assertTrue(user_is_active_admin_or_system_admin(
            _profile('zd1_h_sa', 'System Admin').user))
        for role in ('CEO', 'PM', 'Project Coordinator', 'BD', 'Finance'):
            self.assertFalse(user_is_active_admin_or_system_admin(
                _profile(f'zd1_h_{role}', role).user), role)

    def test_deactivated_on_either_model_is_refused(self):
        off_profile = _profile('zd1_h_offp', 'Admin', active=False)
        self.assertFalse(user_is_active_admin_or_system_admin(off_profile.user))
        off_login = _profile('zd1_h_offl', 'Admin')
        off_login.user.is_active = False
        off_login.user.save()
        self.assertFalse(user_is_active_admin_or_system_admin(off_login.user))


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------

class CommandTests(_ArchiveMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.admin = _profile('zd1_admin', 'Admin')
        cls.pm = _profile('zd1_pm', 'PM')
        today = timezone.localdate()
        # Zoho values: one dated long before creation, one inside the Draft window.
        cls.zoho_old = _site('Zoho old', deal='D1', target=today - timedelta(days=200),
                             created=_at(today - timedelta(days=60)))
        cls.zoho_draft = _site('Zoho draft window', deal='D2',
                               target=today - timedelta(days=50),
                               created=_at(today - timedelta(days=60)))
        # Deleted webhook project: cleared too (go-ahead).
        cls.zoho_deleted = _site('Zoho deleted', deal='D3', target=PAST, is_deleted=True)
        # Revised by a person through project_field_edit (set up in the test that needs
        # the view); here a direct log row stands in for it.
        cls.revised = _site('Revised', deal='D4', target=date(2026, 10, 10))
        ProjectFieldEditLog.objects.create(project=cls.revised, field_name=FIELD,
                                           old_value='2026-06-30', new_value='2026-10-10',
                                           edited_by=cls.pm)
        # Not from the webhook: never in scope.
        cls.manual = _site('Manual', target=PAST)
        # Webhook project with no date: stays blank.
        cls.blank = _site('Zoho blank', deal='D5')

    def _apply(self, archive='archive.csv', actor='zd1_admin'):
        return _run('--apply', '--actor', actor, '--archive', self.path(archive))

    def _dates(self):
        return {p.customer_name: p.target_commissioning_date
                for p in Project.objects.order_by('pk')}

    # -- dry run ----------------------------------------------------------------

    def test_dry_run_changes_nothing_and_lists_clear_and_keep(self):
        before = self._dates()
        logs = (ProjectFieldEditLog.objects.count(), ActivityLog.objects.count())
        out = _run('--archive', self.path())
        self.assertEqual(self._dates(), before)
        self.assertEqual((ProjectFieldEditLog.objects.count(), ActivityLog.objects.count()), logs)
        self.assertIn('MODE: DRY RUN', out)

        clear, draft, keep, blank = self._sections(out)
        self.assertEqual(clear, {self.zoho_old.project_id, self.zoho_deleted.project_id})
        self.assertEqual(draft, {self.zoho_draft.project_id})
        self.assertEqual(keep, {self.revised.project_id})
        self.assertEqual(blank, {self.blank.project_id})
        self.assertNotIn(self.manual.project_id, out)
        self.assertIn('WOULD CLEAR 3 (1 in the Draft window), KEEP 1, BLANK 1, CHECKED 5', out)
        self.assertIn('changed 2026-06-30 -> 2026-10-10 by zd1_pm', out)

    def test_dry_run_without_archive_writes_no_file(self):
        out = _run()
        self.assertNotIn('Archive:', out)
        self.assertEqual(os.listdir(self._dir.name), [])

    @staticmethod
    def _sections(out):
        """{project ids} under each of the four headings, in order."""
        found, current = [], None
        for line in out.splitlines():
            if line.startswith('== '):
                current = set()
                found.append(current)
            elif current is not None and line.startswith('  '):
                current.add(line.split('|')[0].strip())
        return found

    def test_the_draft_window_is_0_to_30_days_after_creation(self):
        created = date(2026, 3, 1)
        on_day = _site('Day 0', deal='W0', target=created, created=_at(created))
        day_30 = _site('Day 30', deal='W30', target=created + timedelta(days=30),
                       created=_at(created))
        day_31 = _site('Day 31', deal='W31', target=created + timedelta(days=31),
                       created=_at(created))
        before = _site('Day -1', deal='Wm1', target=created - timedelta(days=1),
                       created=_at(created))
        rows = {r.project.pk: r.outcome for r in cmd.plan()}
        self.assertEqual(rows[on_day.pk], cmd.CLEAR_DRAFT)
        self.assertEqual(rows[day_30.pk], cmd.CLEAR_DRAFT)
        self.assertEqual(rows[day_31.pk], cmd.CLEAR)
        self.assertEqual(rows[before.pk], cmd.CLEAR)

    # -- refusals -------------------------------------------------------------

    def _assert_refused(self, args, message):
        before = self._dates()
        with self.assertRaisesMessage(CommandError, message):
            _run(*args)
        self.assertEqual(self._dates(), before)
        self.assertFalse(ProjectFieldEditLog.objects.filter(reason=NOTE).exists())

    def test_apply_without_archive_is_refused(self):
        self._assert_refused(['--apply', '--actor', 'zd1_admin'], '--apply requires --archive')

    def test_apply_without_actor_is_refused(self):
        self._assert_refused(['--apply', '--archive', self.path()], '--apply requires --actor')
        self.assertFalse(os.path.exists(self.path()))

    def test_unknown_actor_is_refused(self):
        self._assert_refused(['--apply', '--actor', 'nobody', '--archive', self.path()],
                             'no such user')
        self.assertFalse(os.path.exists(self.path()))

    def test_inactive_actor_is_refused(self):
        _profile('zd1_gone', 'Admin', active=False)
        self._assert_refused(['--apply', '--actor', 'zd1_gone', '--archive', self.path()],
                             'is inactive')
        off_login = _profile('zd1_gone_login', 'Admin')
        off_login.user.is_active = False
        off_login.user.save()
        self._assert_refused(['--apply', '--actor', 'zd1_gone_login', '--archive',
                              self.path('b.csv')], 'is inactive')

    def test_ceo_and_other_roles_are_refused_as_actor(self):
        for role in ('CEO', 'PM', 'BD'):
            _profile(f'zd1_{role}', role)
            self._assert_refused(['--apply', '--actor', f'zd1_{role}', '--archive',
                                  self.path(f'{role}.csv')], 'an active Admin or System Admin only')

    def test_system_admin_may_apply(self):
        _profile('zd1_sysadmin', 'System Admin')
        self._apply(actor='zd1_sysadmin')
        self.zoho_old.refresh_from_db()
        self.assertIsNone(self.zoho_old.target_commissioning_date)

    def test_an_existing_archive_file_is_never_overwritten(self):
        with open(self.path(), 'w', encoding='utf-8') as fh:
            fh.write('keep me\n')
        self._assert_refused(['--apply', '--actor', 'zd1_admin', '--archive', self.path()],
                             'already exists')
        with open(self.path(), encoding='utf-8') as fh:
            self.assertEqual(fh.read(), 'keep me\n')

    # -- what --apply does ----------------------------------------------------

    def test_apply_clears_zoho_values_and_keeps_the_rest(self):
        out = self._apply()
        dates = self._dates()
        self.assertIsNone(dates['Zoho old'])
        self.assertIsNone(dates['Zoho draft window'])
        self.assertIsNone(dates['Zoho deleted'])
        self.assertEqual(dates['Revised'], date(2026, 10, 10))
        self.assertEqual(dates['Manual'], PAST)
        self.assertIsNone(dates['Zoho blank'])
        self.assertIn('CLEARED 3 (1 in the Draft window)', out)

    def test_each_clear_writes_one_field_log_row_and_one_activity_line(self):
        old = self.zoho_old.target_commissioning_date
        self._apply()
        for p in (self.zoho_old, self.zoho_draft, self.zoho_deleted):
            rows = ProjectFieldEditLog.objects.filter(project=p, field_name=FIELD)
            self.assertEqual(rows.count(), 1, p.customer_name)
            row = rows.get()
            self.assertEqual((row.new_value, row.edited_by_id, row.reason),
                             ('', self.admin.pk, NOTE))
            acts = ActivityLog.objects.filter(project=p, action_code='project_fields_edited')
            self.assertEqual(acts.count(), 1, p.customer_name)
            act = acts.get()
            self.assertEqual(act.actor_id, self.admin.pk)
            self.assertIn(NOTE, act.action)
            self.assertEqual((act.entity_type, act.entity_id), ('Project', p.pk))
        self.assertEqual(ProjectFieldEditLog.objects.get(project=self.zoho_old).old_value,
                         old.isoformat())
        # Nothing on the kept, manual or blank projects.
        for p in (self.revised, self.manual, self.blank):
            self.assertFalse(ProjectFieldEditLog.objects.filter(project=p, reason=NOTE).exists())
            self.assertFalse(ActivityLog.objects.filter(
                project=p, action_code='project_fields_edited').exists())

    def test_a_second_apply_writes_nothing(self):
        self._apply()
        logs = (ProjectFieldEditLog.objects.count(), ActivityLog.objects.count())
        out = self._apply(archive='second.csv')
        self.assertEqual((ProjectFieldEditLog.objects.count(), ActivityLog.objects.count()), logs)
        self.assertIn('CLEARED 0 (0 in the Draft window)', out)
        self.assertEqual(self.read_archive('second.csv'), [])
        # The first archive is untouched by the second run.
        self.assertEqual(len(self.read_archive()), 3)

    def test_a_handled_project_is_never_touched_again(self):
        """Re-run rule: a date entered after the clear, even with no log row, stays."""
        self._apply()
        Project.objects.filter(pk=self.zoho_old.pk).update(target_commissioning_date=date(2027, 3, 1))
        self._apply(archive='second.csv')
        self.zoho_old.refresh_from_db()
        self.assertEqual(self.zoho_old.target_commissioning_date, date(2027, 3, 1))
        self.assertIn('cleared by ZD-1', _run())

    def test_the_archive_has_one_row_per_cleared_project_with_its_old_value(self):
        expected = {p.project_id: p.target_commissioning_date.isoformat()
                    for p in (self.zoho_old, self.zoho_draft, self.zoho_deleted)}
        self._apply()
        rows = self.read_archive()
        self.assertEqual({r['project_id']: r['old_value'] for r in rows}, expected)
        self.assertEqual(len(rows), 3)
        self.assertEqual(set(rows[0]), {'site_code', 'project_id', 'pk', 'old_value'})

    def test_the_dry_run_archive_matches_what_apply_clears(self):
        _run('--archive', self.path('dry.csv'))
        self._apply()
        self.assertEqual(self.read_archive('dry.csv'), self.read_archive())

    def test_a_django_admin_edit_of_the_field_is_kept(self):
        LogEntry.objects.create(
            user=self.admin.user, content_type=ContentType.objects.get_for_model(Project),
            object_id=str(self.zoho_old.pk), object_repr='x', action_flag=CHANGE,
            change_message=json.dumps([{'changed': {'fields': ['Target commissioning date']}}]))
        self._apply()
        self.zoho_old.refresh_from_db()
        self.assertIsNotNone(self.zoho_old.target_commissioning_date)

    def test_a_value_changed_after_the_plan_is_left_alone(self):
        """Race guard: the UPDATE matches only the planned value."""
        rows = [r for r in cmd.plan() if r.project.pk == self.zoho_old.pk]
        Project.objects.filter(pk=self.zoho_old.pk).update(target_commissioning_date=date(2027, 1, 1))
        command = cmd.Command(stdout=io.StringIO())
        self.assertEqual(command._apply(rows, self.admin), [])
        self.zoho_old.refresh_from_db()
        self.assertEqual(self.zoho_old.target_commissioning_date, date(2027, 1, 1))
        self.assertFalse(ProjectFieldEditLog.objects.filter(project=self.zoho_old).exists())


class FieldEditViewKeepTests(_ArchiveMixin, TestCase):
    """A value a PM changed through project_field_edit, the real path, is kept."""

    @classmethod
    def setUpTestData(cls):
        cls.admin = _profile('zd1_fe_admin', 'Admin')
        cls.pm = _profile('zd1_fe_pm', 'PM')
        cls.site = _site('Edited by PM', deal='FE1', target=date(2026, 6, 30),
                         assigned_pm=cls.pm)

    def test_kept_after_a_project_field_edit(self):
        c = Client(SERVER_NAME='localhost')
        c.force_login(self.pm.user)
        c.post(reverse('project_field_edit', args=[self.site.project_id]),
               {'target_commissioning_date': '2026-10-10'})
        self.site.refresh_from_db()
        self.assertEqual(self.site.target_commissioning_date, date(2026, 10, 10))
        self.assertTrue(ProjectFieldEditLog.objects.filter(project=self.site, field_name=FIELD).exists())

        _run('--apply', '--actor', 'zd1_fe_admin', '--archive', self.path())
        self.site.refresh_from_db()
        self.assertEqual(self.site.target_commissioning_date, date(2026, 10, 10))
        self.assertEqual(self.read_archive(), [])


# ---------------------------------------------------------------------------
# P6: readers with a blank date
# ---------------------------------------------------------------------------

class BlankDateReaderTests(TestCase):
    """Each reader renders a blank-date Residential site without error and never calls
    it Delayed. A past-dated twin proves each check can see Delayed at all."""

    @classmethod
    def setUpTestData(cls):
        cls.admin = _profile('zd1_r_admin', 'Admin')
        cls.ceo = _profile('zd1_r_ceo', 'CEO')
        cls.pm = _profile('zd1_r_pm', 'PM')
        cls.bd = _profile('zd1_r_bd', 'BD')
        cls.blank = _site('Blank site', deal='R1', assigned_pm=cls.pm, bd=cls.bd)
        cls.late = _site('Late site', deal='R2', target=PAST, assigned_pm=cls.pm, bd=cls.bd)

    def _get(self, profile, url):
        c = Client(SERVER_NAME='localhost')
        c.force_login(profile.user)
        response = c.get(url)
        self.assertEqual(response.status_code, 200, url)
        return response

    def test_ceo_dashboard(self):
        # The bare URL is retired to the site dashboard (DASH-B4); the Residential view
        # is the page that still shows the CEO's delayed count.
        response = self._get(self.ceo, reverse('dashboard_ceo') + '?context=residential')
        self.assertEqual(response.context['proj_delayed'], 1)
        ctx = _get_ceo_dashboard_context()
        badges = {c['project'].pk: (c['badge'], c['is_delayed']) for c in ctx['project_cards']}
        self.assertEqual(badges[self.blank.pk], ('on_time', False))
        self.assertEqual(badges[self.late.pk], ('delayed', True))
        self.assertEqual(ctx['proj_delayed'], 1)

    # The PM dashboard is retired behind a switch (DASH-B4); its own tests turn the
    # redirect off the same way, so the page still exercised is the one that reads the date.
    @override_settings(RETIRED_DASHBOARDS_REDIRECT=False)
    def test_pm_dashboard(self):
        rows = {r['project'].pk: r for r in
                self._get(self.pm, reverse('dashboard_pm')).context['projects_with_progress']}
        self.assertEqual((rows[self.blank.pk]['is_delayed'], rows[self.blank.pk]['delay_days']),
                         (False, None))
        self.assertTrue(rows[self.late.pk]['is_delayed'])

    def test_bd_dashboard(self):
        response = self._get(self.bd, reverse('dashboard_bd'))
        rows = {r['project'].pk: r for r in response.context['project_rows']}
        self.assertEqual((rows[self.blank.pk]['is_delayed'], rows[self.blank.pk]['delay_days']),
                         (False, None))
        self.assertTrue(rows[self.late.pk]['is_delayed'])
        # One "Delayed" badge on the page: the late site's, never the blank one's.
        self.assertEqual(response.content.decode().count('Delayed '), 1)

    def test_site_dashboard_card(self):
        response = self._get(self.ceo, reverse('site_dashboard'))
        self.assertIn(self.blank.project_id, response.content.decode())

    def test_admin_all_projects_list(self):
        content = self._get(self.admin, reverse('admin_project_list')).content.decode()
        self.assertIn(self.blank.project_id, content)

    def test_project_overview(self):
        content = self._get(self.pm, reverse('project_overview',
                                             args=[self.blank.project_id])).content.decode()
        self.assertIn(self.blank.project_id, content)
