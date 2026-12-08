"""
DW-14E-2 — "Check open BOQs": the Design Head brings open BOQs up to date from the
Formulas page, through DW-13's own plan and write.

Covered (T7, 14E-2 part): only the active Head can open the list or apply, by button and
forged post (designer, QC, deputy, Admin, superuser, PM, inactive, logged out are refused
and nothing is written); no versions = nothing new, posts refused; the catch-up writes
exactly the ticked BOQs, the same lines, records and activity entries as the command;
overrides, ordered lines, locked groups, PM-approval and released BOQs untouched; a 0 kept
at 0; a changed list writes nothing and shows the new one; formulas changing midway stop
it with a true report; the time limit (Addition A); a second run finds nothing; no
notification; the command's output unchanged (K5); the link after a publish; escaping;
pinned query counts.

RUNNER: manage.py test projects.tests_dw14e_catch_up --settings=solarpms.test_settings
"""
from decimal import Decimal
from unittest import mock

from django.core import mail
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from . import formula_catch_up as fc
from . import formula_versions as fv
from .management.commands import recalculate_open_boqs as cmd
from .models import (
    ActivityLog, BOQFormulaVersion, BOQItem, BOQItemGroupMember, BOQLineOverride,
    BOQRecalculation, Notification, SiteGroup, SiteGroupMembership,
    DESIGN_AWAITING_PM_APPROVAL, DESIGN_IN_DESIGN, DESIGN_RELEASED, FORMULA_SOURCE_CATCH_UP,
    FORMULA_VERSION_PUBLISHED, SITE_GROUP_LOCKED,
)
from .tests_boq_formula_apply import _profile
from .tests_recalculate_open_boqs import CatchUpBase

D = Decimal
URL = reverse('design_formula_catch_up')
LIST = reverse('design_formulas')

#: Pinned query counts on this fixture (two stale open BOQs; a change here is a decision,
#: not drift). Both grow with the open BOQs, as DW-13's plan does (one plan per BOQ); the
#: apply is the press's re-plan, then per BOQ its lock, the fingerprint check under it and
#: DW-13's write.
QUERIES = {'list': 21, 'apply': 66}

#: K5: the command's output on CommandTranscriptTests' fixture, as recalculate_open_boqs
#: printed it BEFORE DW-14E moved _boqs and _apply_one out of the class (captured from
#: 1cdb193's file). Any difference is a behaviour change.
DRY_RUN = (
    'FX-REL: design status released, not open - left alone.\n'
    'recalculate_open_boqs - DRY RUN (nothing written)\n'
    'Rules: 3 active RESCO rule(s).\n'
    'Design statuses: in_design, arka_submitted, awaiting_head_arka, arka_rejected, survey_returned, artifacts_uploaded, in_qc, awaiting_head_qc, qc_failed, pm_rejected.\n'
    'FX-OPEN (awaiting_head_qc)\n'
    '    FX-EARTH 4 -> 10 Meter\n'
    'FX-ORD (awaiting_head_qc) - SKIPPED: ordered line FX-EARTH\n'
    '    FX-EARTH 4 -> 10 Meter\n'
    'FX-OVR (awaiting_head_qc)\n'
    '    left at its override: FX-EARTH 4 Meter (the rule gives 10)\n'
    'FX-TWO (in_design)\n'
    '    FX-EARTH 6 -> 10 Meter\n'
    'Summary: 4 BOQ(s) in scope; 2 to write, 2 line(s) (0 added, 2 changed, 0 set to 0); 1 already up to date; 1 skipped; 0 not written at apply; 1 overridden line(s) left at their override.\n'
    'Checksum: db9a1155609f\n'
    'To write: python manage.py recalculate_open_boqs --apply --expect db9a1155609f --as USERNAME (with the same --site / --only / --include-pm-approval).\n'
)
APPLIED = (
    'recalculate_open_boqs - APPLY\n'
    'Rules: 3 active RESCO rule(s).\n'
    'Design statuses: in_design, arka_submitted, awaiting_head_arka, arka_rejected, survey_returned, artifacts_uploaded, in_qc, awaiting_head_qc, qc_failed, pm_rejected.\n'
    'FX-OPEN (awaiting_head_qc)\n'
    '    FX-EARTH 4 -> 10 Meter\n'
    'FX-ORD (awaiting_head_qc) - SKIPPED: ordered line FX-EARTH\n'
    '    FX-EARTH 4 -> 10 Meter\n'
    'FX-OVR (awaiting_head_qc)\n'
    '    left at its override: FX-EARTH 4 Meter (the rule gives 10)\n'
    'FX-TWO (in_design)\n'
    '    FX-EARTH 6 -> 10 Meter\n'
    'Summary: 4 BOQ(s) in scope; 2 written, 2 line(s) (0 added, 2 changed, 0 set to 0); 1 already up to date; 1 skipped; 0 not written at apply; 1 overridden line(s) left at their override.\n'
    'Checksum: db9a1155609f\n'
)


class LiveBase(CatchUpBase):
    """DW-13's fixture (FX-OPEN stale: FX-EARTH 4 -> 10) with the editor live: one
    published version is all versions_exist() asks. A second stale open BOQ, FX-TWO."""

    def setUp(self):
        super().setUp()
        BOQFormulaVersion.objects.create(
            key='R1', number=1, target=self.items['FX-EARTH'], definition={},
            status=FORMULA_VERSION_PUBLISHED, reason='Starting version: test',
            drafted_by=self.head, drafted_by_name='Fxhead', published_by=self.head,
            published_by_name='Fxhead', published_at=timezone.now())
        self.two = self._stale_site('FX-TWO', design=DESIGN_IN_DESIGN, earth=6)
        self.deputy = _profile('fxdep', 'PM')
        self.head.design_head_deputy = self.deputy
        self.head.save()

    def as_(self, profile):
        self.client.force_login(profile.user)

    def shown(self, who=None):
        self.as_(who or self.head)
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        return response

    def post(self, sites=None, who=None, response=None, **extra):
        """Press "Bring N BOQs up to date" with `sites` ticked (default: every row) and what
        the Head's page showed."""
        response = response or self.shown()
        rows = response.context['rows']
        data = {'fingerprint': response.context['fingerprint'],
                'shown': [r.site for r in rows],
                'site': [r.site for r in rows] if sites is None else sites}
        for r in rows:
            data[f'digest_{r.site}'] = r.digest
        data.update(extra)
        if who is not None:
            self.as_(who)
        return self.client.post(URL, data)

    def state(self):
        """DW-13's state, with the activity count leaving out the sign-in and sign-out rows
        that switching person writes (signals.log_user_login), plus the notifications."""
        lines, records, _activity, overrides = self._state()
        activity = ActivityLog.objects.exclude(
            action_code__in=('user_login', 'user_logout')).count()
        return ((lines, records, activity, overrides), Notification.objects.count())


# ═════════════════════════════════════════════════════════════════════════════
# Who may (DW-R24) and M1
# ═════════════════════════════════════════════════════════════════════════════

class PermissionTests(LiveBase):

    def refused_people(self):
        inactive = _profile('fxoldhead', 'Design', is_design_head=True)
        inactive.is_active = False
        inactive.save()
        root = _profile('fxroot', 'Admin')
        root.user.is_superuser = root.user.is_staff = True
        root.user.save()
        return {'designer': self.designer, 'qc': self.qc, 'deputy': self.deputy,
                'admin': self.admin, 'superuser': root, 'pm': self.pm, 'inactive': inactive}

    def test_the_head_sees_the_list_and_the_link(self):
        response = self.shown()
        self.assertEqual([r.site for r in response.context['rows']], ['FX-OPEN', 'FX-TWO'])
        self.assertContains(self.client.get(LIST), f'href="{URL}"')

    def test_nobody_else_opens_it_or_writes(self):
        page = self.shown()
        for name, who in self.refused_people().items():
            with self.subTest(who=name):
                self.as_(who)
                self.assertEqual(self.client.get(URL).status_code, 403)
                listing = self.client.get(LIST)
                self.assertNotContains(listing, f'href="{URL}"', status_code=listing.status_code)
                before = self.state()
                self.post(who=who, response=page)
                self.assertEqual(self.state(), before)
                with self.assertRaises(fv.FormulaRefused) as caught:
                    fc.bring_up_to_date(who.user, ticked={'FX-OPEN': page.context['rows'][0].digest},
                                        fingerprint=page.context['fingerprint'])
                self.assertEqual(caught.exception.message, fc.HEAD_ONLY)
                self.assertEqual(self.state(), before)

    def test_inactive_account_and_logged_out(self):
        page = self.shown()
        before = self.state()
        gone = _profile('fxgonehead', 'Design', is_design_head=True)
        gone.user.is_active = False
        gone.user.save()
        self.client.force_login(gone.user)
        self.assertIn('login', self.post(response=page)['Location'])
        self.client.logout()
        self.assertIn('login', self.post(response=page)['Location'])
        self.assertEqual(self.state(), before)


class NoVersionsTests(CatchUpBase):

    def test_nothing_new_and_posts_refused(self):
        self.client.force_login(self.head.user)
        self.assertEqual(self.client.get(URL).status_code, 404)
        self.assertNotContains(self.client.get(LIST), f'href="{URL}"')
        before = self._state()
        response = self.client.post(URL, {'site': ['FX-OPEN'], 'digest_FX-OPEN': 'x',
                                          'fingerprint': fv.live_fingerprint()}, follow=True)
        self.assertContains(response, fv.NOT_LIVE)
        self.assertEqual(self._state(), before)


# ═════════════════════════════════════════════════════════════════════════════
# The write: exactly the ticked BOQs, as the command writes them
# ═════════════════════════════════════════════════════════════════════════════

class ApplyTests(LiveBase):

    def test_the_list_shows_old_to_new_and_writes_only_the_ticked(self):
        page = self.shown()
        self.assertContains(page, 'FX-EARTH 4 → 10')
        self.assertContains(page, 'FX-EARTH 6 → 10')
        self.assertContains(page, 'Bring 2 BOQs up to date')
        response = self.post(['FX-TWO'], response=page)
        self.assertRedirects(response, URL, fetch_redirect_response=False)
        self.assertEqual(self._qty('FX-EARTH', self.two), D('10'))
        self.assertEqual(self._qty('FX-EARTH', self.open_site), D('4'))   # unticked
        result = self.client.get(URL)
        self.assertContains(result, '1 BOQ brought up to date.')
        self.assertEqual([r.site for r in result.context['rows']], ['FX-OPEN'])
        record = BOQRecalculation.objects.get()
        self.assertEqual((record.item_code, record.quantity_before, record.quantity_after,
                          record.source, record.actor),
                         ('FX-EARTH', D('6'), D('10'), FORMULA_SOURCE_CATCH_UP, self.head))
        entry = ActivityLog.objects.get(action_code=cmd.ACTION_CODE)
        self.assertEqual((entry.project, entry.actor, entry.action),
                         (self.two, self.head, 'Calculated lines brought up to date: '
                                               'FX-EARTH 6 → 10'))

    def test_the_same_lines_records_and_entries_as_the_command(self):
        BOQItem.objects.filter(boq__project=self.two, item_master__code='FX-INV1') \
            .update(boq_quantity=D('25'))                 # a chain too: FX-LOG, FX-RS485

        def written():
            return (sorted(BOQItem.objects.filter(boq__project=self.two)
                           .values_list('item_master__code', 'boq_quantity')),
                    sorted(BOQRecalculation.objects.values_list(
                        'boq__project__project_id', 'item_code', 'quantity_before',
                        'quantity_after', 'source', 'actor')),
                    sorted(ActivityLog.objects.filter(action_code=cmd.ACTION_CODE)
                           .values_list('project__project_id', 'actor', 'action',
                                        'entity_type')))

        class Undo(Exception):
            pass

        try:
            with transaction.atomic():
                self.post(['FX-TWO'])
                by_page = written()
                raise Undo
        except Undo:
            pass
        self.assertEqual(self._qty('FX-EARTH', self.two), D('6'))       # rolled back
        digest = self._checksum('--site', 'FX-TWO')
        self._run('--site', 'FX-TWO', '--apply', '--expect', digest, '--as', 'fxhead')
        self.assertEqual(written(), by_page)
        self.assertEqual(len(by_page[1]), 3)

    def test_left_alone_overrides_ordered_locked_pm_released(self):
        override = self._lines('FX-EARTH', self.open_site)[0]
        BOQLineOverride.objects.create(line=override, note='Measured', set_by=self.designer)
        BOQItem.objects.filter(boq__project=self.two, item_master__code='FX-EARTH') \
            .update(ordered_quantity=D('6'))
        locked = self._stale_site('FX-LOCK')
        group = SiteGroup.objects.create(
            program=self.program, name='Batch 1', status=SITE_GROUP_LOCKED,
            created_by=self.pm, locked_by=self.pm, locked_at=timezone.now())
        SiteGroupMembership.objects.create(group=group, project=locked, added_by=self.pm)
        at_pm = self._stale_site('FX-PM', design=DESIGN_AWAITING_PM_APPROVAL)
        released = self._stale_site('FX-REL', design=DESIGN_RELEASED)
        page = self.shown()
        self.assertEqual(page.context['rows'], [])
        self.assertEqual(sorted((r.site, r.skip) for r in page.context['skipped']),
                         [('FX-LOCK', 'locked procurement group'),
                          ('FX-TWO', 'ordered line FX-EARTH')])
        self.assertContains(page, 'Left alone: ordered line FX-EARTH')
        self.assertContains(page, fc.NOTHING_TO_DO)
        self.assertNotContains(page, 'FX-PM')
        self.assertNotContains(page, 'FX-REL')
        before = self.state()
        response = self.post(['FX-TWO', 'FX-LOCK'], response=page,
                             **{'digest_FX-TWO': 'x', 'digest_FX-LOCK': 'x'})
        self.assertContains(response, fc.LIST_CHANGED)
        self.assertEqual(self.state(), before)
        for site in (at_pm, released, locked):
            self.assertEqual(self._qty('FX-EARTH', site), D('4'))
        self.assertEqual(self._qty('FX-EARTH', self.open_site), D('4'))
        self.assertEqual(BOQLineOverride.objects.get().note, 'Measured')

    def test_a_zero_is_kept_at_zero(self):
        BOQItem.objects.filter(boq__project=self.open_site, item_master__code='FX-LA1') \
            .update(boq_quantity=D('0'))
        self.post(['FX-OPEN'])
        self.assertEqual([line.boq_quantity for line in self._lines('FX-EARTH', self.open_site)],
                         [D('0')])

    def test_a_second_run_finds_nothing_and_the_command_agrees(self):
        self.post()
        page = self.client.get(URL)
        self.assertContains(page, '2 BOQs brought up to date.')
        page = self.client.get(URL)
        self.assertEqual(page.context['rows'], [])
        self.assertContains(page, fc.NOTHING_TO_DO)
        self.assertIn('Nothing to bring up to date.', self._run())

    def test_no_notification_is_sent(self):
        with mock.patch('projects.notifications.send_notification') as send, \
                mock.patch('requests.post') as post:
            self.post()
        send.assert_not_called()
        post.assert_not_called()
        self.assertFalse(Notification.objects.exists())
        self.assertEqual(mail.outbox, [])


# ═════════════════════════════════════════════════════════════════════════════
# What he read is what is written (K3) and midway (K4)
# ═════════════════════════════════════════════════════════════════════════════

class ChangedTests(LiveBase):

    def test_a_changed_row_writes_nothing_and_shows_the_new_list(self):
        page = self.shown()
        BOQItem.objects.filter(boq__project=self.two, item_master__code='FX-EARTH') \
            .update(boq_quantity=D('7'))                  # a save since the page opened
        before = self.state()
        response = self.post(['FX-OPEN', 'FX-TWO'], response=page)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['error'], fc.LIST_CHANGED)
        self.assertEqual(self.state(), before)
        self.assertContains(response, 'FX-EARTH 7 → 10')

    def test_an_unticked_row_changing_does_not_block_the_ticked(self):
        page = self.shown()
        BOQItem.objects.filter(boq__project=self.two, item_master__code='FX-EARTH') \
            .update(boq_quantity=D('7'))
        self.post(['FX-OPEN'], response=page)
        self.assertEqual(self._qty('FX-EARTH', self.open_site), D('10'))

    def test_a_stale_fingerprint_writes_nothing(self):
        page = self.shown()
        BOQItemGroupMember.objects.filter(item__code='FX-LA2').delete()
        before = self.state()
        response = self.post(response=page)
        self.assertEqual(response.context['error'], fc.LIST_CHANGED)
        self.assertEqual(self.state(), before)

    def test_unticked_are_kept_unticked_after_a_refusal(self):
        page = self.shown()
        third = self._stale_site('FX-THREE')
        response = self.post(['FX-TWO'], response=page, **{'digest_FX-TWO': 'stale'})
        ticked = {r.site: r.ticked for r in response.context['rows']}
        self.assertEqual(ticked, {'FX-OPEN': False, 'FX-TWO': True, 'FX-THREE': True})
        self.assertEqual(third.project_id, 'FX-THREE')

    def test_formulas_changing_midway_stop_it_with_a_true_report(self):
        page = self.shown()
        real = fv.live_fingerprint
        calls = {'n': 0}

        def moving():
            calls['n'] += 1
            # The re-plan at the press (1) and the first BOQ's check (2) see the old rules;
            # by the second BOQ's check (3) a publish has landed.
            return real() if calls['n'] <= 2 else 'moved'

        with mock.patch.object(fv, 'live_fingerprint', side_effect=moving):
            self.post(response=page)
        self.assertEqual(self._qty('FX-EARTH', self.open_site), D('10'))
        self.assertEqual(self._qty('FX-EARTH', self.two), D('6'))
        result = self.client.get(URL)
        self.assertContains(result, '1 BOQ brought up to date.')
        self.assertContains(result, fc.STOPPED.format(n=1, m=1))

    def test_the_time_limit(self):
        third = self._stale_site('FX-THREE')
        page = self.shown()
        ticks = iter([0, 5, 16, 30])          # start, before BOQ 2, before BOQ 3

        # In site order: FX-OPEN, FX-THREE, then FX-TWO, which the limit leaves.
        with mock.patch.object(fc, '_clock', side_effect=lambda: next(ticks)):
            self.post(response=page)
        self.assertEqual(self._qty('FX-EARTH', self.open_site), D('10'))
        self.assertEqual(self._qty('FX-EARTH', third), D('10'))
        self.assertEqual(self._qty('FX-EARTH', self.two), D('6'))
        result = self.client.get(URL)
        self.assertContains(result, '2 done, 1 left. Press again to continue.')
        self.assertEqual({r.site: r.ticked for r in result.context['rows']},
                         {'FX-TWO': True})
        self.post(response=result)
        self.assertEqual(self._qty('FX-EARTH', self.two), D('10'))

    def test_the_time_limit_keeps_what_he_unticked_unticked(self):
        third = self._stale_site('FX-THREE')
        fourth = self._stale_site('FX-FOUR')
        page = self.shown()
        ticks = iter([0, 16])
        with mock.patch.object(fc, '_clock', side_effect=lambda: next(ticks)):
            self.post(['FX-FOUR', 'FX-THREE', 'FX-TWO'], response=page)
        result = self.client.get(URL)
        self.assertContains(result, '1 done, 2 left.')
        self.assertEqual({r.site: r.ticked for r in result.context['rows']},
                         {'FX-OPEN': False, 'FX-THREE': True, 'FX-TWO': True})
        self.assertEqual(self._qty('FX-EARTH', fourth), D('10'))
        self.assertEqual(self._qty('FX-EARTH', third), D('4'))

    def test_nothing_ticked(self):
        response = self.post([])
        self.assertEqual(response.context['error'], fc.TICK_ONE)

    def test_a_status_move_is_reported_in_words(self):
        self.assertEqual(fc.plain_why('its design status moved to awaiting_pm_approval'),
                         'its design status moved to ' + fc.status_label(
                             DESIGN_AWAITING_PM_APPROVAL))


# ═════════════════════════════════════════════════════════════════════════════
# K5: the command's output is unchanged
# ═════════════════════════════════════════════════════════════════════════════

class CommandTranscriptTests(CatchUpBase):

    def test_dry_run_and_apply_print_what_they_printed(self):
        self._stale_site('FX-TWO', design=DESIGN_IN_DESIGN, earth=6)
        override = self._stale_site('FX-OVR')
        BOQLineOverride.objects.create(line=self._lines('FX-EARTH', override)[0],
                                       note='Measured', set_by=self.designer)
        ordered = self._stale_site('FX-ORD')
        BOQItem.objects.filter(boq__project=ordered, item_master__code='FX-EARTH') \
            .update(ordered_quantity=D('4'))
        self._stale_site('FX-REL', design=DESIGN_RELEASED)
        dry = self._run('--site', 'FX-OPEN', 'FX-TWO', 'FX-OVR', 'FX-ORD', 'FX-REL')
        applied = self._apply()
        self.assertEqual((dry, applied), (DRY_RUN, APPLIED))


# ═════════════════════════════════════════════════════════════════════════════
# Escaping and query counts
# ═════════════════════════════════════════════════════════════════════════════

class EscapingTests(LiveBase):

    def test_user_text_is_escaped(self):
        user = self.designer.user
        user.first_name = '<b>Bad</b>'
        user.save()
        page = self.shown()
        self.assertContains(page, '&lt;b&gt;Bad&lt;/b&gt;')
        self.assertNotContains(page, '<b>Bad</b>')

    def test_the_message_link_escapes_its_text(self):
        from .formula_page_views import _with_check_link
        self.assertEqual(str(_with_check_link('<i>x</i> “g”')),
                         f'&lt;i&gt;x&lt;/i&gt; “g” <a href="{URL}">Check open BOQs</a>')


class QueryTests(LiveBase):

    def count(self, call):
        with CaptureQueriesContext(connection) as ctx:
            response = call()
        return response, len(ctx.captured_queries)

    def test_pinned(self):
        got = {}
        page = self.shown()                                 # warms the session
        page, got['list'] = self.count(lambda: self.client.get(URL))
        _r, got['apply'] = self.count(lambda: self.post(response=page))
        self.assertEqual(got, QUERIES)
