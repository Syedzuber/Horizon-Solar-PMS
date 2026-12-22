"""
A mirror task refuses a human status write. Prompt B22.

WHY THIS FILE EXISTS
--------------------
`Task.is_mirror` marks a task whose status is DERIVED from another object — the
Design mirror follows its `DesignAssignment`, the four delivery mirrors follow accepted
delivery quantities, COD and HOTO follow the commissioning and handover records.
Nobody types into a mirror; a mirror that a human can move can disagree with its
source, and then neither number means anything. The OPEX spec calls the refusal
"the single most important line in the feature" (§2.2).

Three documents said 1.3c would build it. It did not — 1.3c owned the opening
transition, and the refusal belongs on the status path. Until this session, a
mirror was unwritable **by accident**: mirrors are seeded with `assigned_to = NULL`
and BOTH status views refuse an unassigned task before `_apply_task_status_change()`
is ever reached. Nothing in the code said mirrors were read-only. Assign COD to a PM
through `task_assign` — an entirely reasonable thing to do, to get it onto a
dashboard — and the protection evaporated silently.

THE TRAP THIS FILE IS WRITTEN AROUND
------------------------------------
A refusal test written against a mirror AS SEEDED passes without proving anything,
because the unassigned gate refuses it first and never reaches the rule under test.

**EVERY TEST BELOW ASSIGNS THE MIRROR TO A REAL USER FIRST**, and
`_assign_mirror()` asserts that the assignment actually landed, so the fixture
cannot quietly regress into testing the wrong branch. `TheTrapTests` pins the
distinction from the other direction: it shows what an UNASSIGNED mirror does on
each screen, which is visibly not what an assigned one does.

WHAT IS ASSERTED, AND WHERE
---------------------------
The refusal lives in `_apply_task_status_change()` and nowhere else (R-18), so the
contract runs through BOTH entry points as two concrete subclasses of one mixin — a
rule that stops holding on one screen fails a named test rather than becoming a
support ticket. Same shape as `tests_task_status_path.py`, for the same reason.

Every fixture here is a REALLY ACTIVATED OPEX site: the mirrors under test are the
rows `attach_opex_template()` produced, not hand-made `Task`s with the flag set. A
hand-made row would prove the `if` works and nothing about whether production
carries the flag.

Run with:
    python manage.py test projects --settings=solarpms.test_settings
"""
from decimal import Decimal
from importlib import import_module

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.test import Client, TestCase
from django.urls import reverse

from .models import (
    ActivityLog, NotificationLog, Project, StatusTransition, Task,
    TaskTemplate, TaskTemplatePhase, TaskTemplateTask, UserProfile,
    SUBJECT_TASK,
)
from .utils import (
    RESIDENTIAL_FINANCE_ASSIGNEE_EMAIL, assign_task_to,
    resolve_residential_template,
)


# The eight OPEX mirrors, transcribed from docs/OPEX_task_template_spec.md v1.5 §3 rather
# than read out of migration 0075. Two transcriptions on purpose (same argument as
# tests_opex_template.py): a test that imports the seed's own data agrees with any
# typo the seed contains.
EXPECTED_MIRROR_NAMES = {
    'Design',
    # Spec v1.4 split Material Delivery into four and removed the two SCM inspections.
    'Delivery — Solar Panels',
    'Delivery — Inverters',
    'Delivery — BOS Kit',
    'Delivery — MMS',
    'COD',
    'As-Built Drawings',
    'HOTO',
}

# A non-mirror PM task on the same OPEX site, used as the control. Entered, not
# derived — a human is supposed to move this one.
CONTROL_TASK_NAME = 'Net Metering Approval'

# The transition table from `_apply_task_status_change()`, transcribed. It is a local
# inside that function and cannot be imported; transcribing it is also what makes the
# "refused above the table" claim testable — if the table gains a transition and this
# copy does not, the OTHER direction (a mirror silently gaining a legal move) is still
# covered, because the mirror check does not consult the table at all.
TABLE_ALLOWS = [
    (Task.NOT_STARTED, Task.IN_PROGRESS),
    (Task.NOT_STARTED, Task.BLOCKED),
    (Task.NOT_STARTED, Task.DONE),
    (Task.IN_PROGRESS, Task.DONE),
    (Task.IN_PROGRESS, Task.BLOCKED),
    (Task.BLOCKED,     Task.IN_PROGRESS),
    (Task.BLOCKED,     Task.BLOCKED),
    (Task.DONE,        Task.BLOCKED),
]


class _ConcreteApps:
    """Stands in for the `apps` registry a RunPython function is handed.

    Copied in shape from tests_opex_activation.py, for the reason given there: the
    seed only ever calls apps.get_model(), and the concrete classes carry the save()
    overrides that make the R-7 draft guard real.
    """

    _MODELS = {
        'TaskTemplate':      TaskTemplate,
        'TaskTemplatePhase': TaskTemplatePhase,
        'TaskTemplateTask':  TaskTemplateTask,
        'Task':              Task,
    }

    def get_model(self, app_label, model_name):
        assert app_label == 'projects'
        return self._MODELS[model_name]


def _seed_opex():
    module = import_module('projects.migrations.0075_seed_opex_template_v1')
    module.seed_opex_v1(_ConcreteApps(), None)


def _profile(username, role, email=''):
    """Create a user and give their profile `role`.

    signals.py creates the profile on post_save with the model's DEFAULT role, so
    this UPDATES rather than creates — a get_or_create here returns the signal's
    profile with the wrong role and every role gate then refuses.
    """
    user = User.objects.create_user(
        username=username, password='x', email=email,
        first_name=username.title(), last_name='Test',
    )
    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.role = role
    profile.save(update_fields=['role'])
    return profile


def _client_for(profile):
    client = Client()
    client.force_login(profile.user)
    return client


class MirrorReadOnlyFixture(TestCase):
    """One REALLY ACTIVATED OPEX site, and a PM who can drive both screens.

    The actor matters. The two entry points do not admit the same people — the
    overview row is role-or-PM, the detail block is assignee-only — so a test that
    runs through both needs someone who satisfies both at once. The site's own PM,
    holding the task as `assigned_to`, is exactly that person for a task of ANY role:
    `is_pm` short-circuits the overview's role match, and the detail screen asks only
    about `assigned_to`. That is also the realistic shape of the B22 scenario — a PM
    assigning a mirror to themselves to get it onto a dashboard.
    """

    @classmethod
    def setUpTestData(cls):
        resolve_residential_template()   # bootstraps RESIDENTIAL v1 on a virgin DB
        _seed_opex()

        cls.pm = _profile('b22_pm', 'PM')
        # Required data for the RESIDENTIAL path only; harmless here, and present so
        # a later test in this module can activate a house without a surprise.
        cls.finance = _profile('b22_fin', 'Finance',
                               email=RESIDENTIAL_FINANCE_ASSIGNEE_EMAIL)

    def setUp(self):
        self.site = Project.objects.create(
            customer_name='B22 Tender Site',
            customer_phone='9876543210',
            site_address='1 Mirror Road',
            city='Lucknow',
            project_type='OPEX',
            dc_capacity_kw=Decimal('100.00'),
            status='Draft',
            assigned_pm=self.pm,
        )
        response = _client_for(self.pm).post(
            reverse('opex_site_activate', args=[self.site.project_id]))
        self.assertEqual(response.status_code, 302, 'OPEX activation did not redirect')
        self.site.refresh_from_db()
        self.assertEqual(self.site.status, 'Active')

    # -- helpers -------------------------------------------------------------

    def _mirrors(self):
        return Task.objects.filter(
            phase__project=self.site, is_mirror=True).order_by('pk')

    def _assign_mirror(self, name='COD'):
        """A mirror from the real attach, ASSIGNED to the acting PM.

        The assignment is the whole point. Assigned through the chokepoint
        (utils.assign_task_to) rather than by hand, because that is the path a PM
        actually takes; `notify=False` keeps the notification counters in these
        tests measuring only what the status POST did.

        The two asserts are the guard against B22's trap: a mirror that is not a
        mirror, or a mirror that is not assigned, would make every refusal below
        pass for the wrong reason.
        """
        task = Task.objects.filter(
            phase__project=self.site, task_name=name).first()
        self.assertIsNotNone(task, f'the OPEX attach produced no task named {name!r}')
        self.assertTrue(task.is_mirror, f'{name!r} is not a mirror — fixture is wrong')
        self.assertIsNone(task.assigned_to,
                          'the attach is supposed to leave mirrors unassigned')

        assign_task_to(task, self.pm, notify=False)
        task.refresh_from_db()
        self.assertEqual(
            task.assigned_to, self.pm,
            'THE TRAP: the mirror is still unassigned, so the unassigned gate would '
            'refuse it before the mirror rule is ever reached and this test would '
            'prove nothing. See EXECUTION_MODULE_DEFERRED.md B22.'
        )
        return task

    def _control_task(self):
        """A NON-mirror task on the same project, already the PM's by the attach."""
        task = Task.objects.filter(
            phase__project=self.site, task_name=CONTROL_TASK_NAME).first()
        self.assertIsNotNone(task, 'the OPEX attach produced no control task')
        self.assertFalse(task.is_mirror, 'the control task must not be a mirror')
        self.assertEqual(task.assigned_to, self.pm,
                         'the attach pre-assigns non-mirror PM tasks to the site PM')
        return task

    def _ledger(self, task):
        return list(StatusTransition.objects.filter(
            subject_type=SUBJECT_TASK, subject_id=task.pk))

    def _task_logs(self, task):
        return list(ActivityLog.objects.filter(
            entity_type='Task', entity_id=task.pk))

    def _messages(self, response):
        return [str(m) for m in get_messages(response.wsgi_request)]


class MirrorReadOnlyContract:
    """Every assertion here runs through BOTH entry points.

    Anything asserted in this mixin is a property of `_apply_task_status_change()`
    and therefore of the system, not of one screen. R-18: the rule is in the helper,
    so it cannot hold on the overview row and not on the task-detail block.
    """

    ENTRY = None  # set by the concrete subclasses below

    def _post(self, task, data):
        return _client_for(self.pm).post(
            reverse(self.ENTRY, args=[self.site.project_id, task.pk]), data)

    # -- 1. the refusal ------------------------------------------------------

    def test_an_assigned_mirror_is_refused_a_status_change(self):
        task = self._assign_mirror()
        self._post(task, {'status': Task.DONE})
        task.refresh_from_db()
        self.assertEqual(
            task.status, Task.NOT_STARTED,
            'an assigned mirror was moved — the read-only rule did not fire')
        self.assertIsNone(task.completed_at)

    # -- 2. the refusal is the MIRROR rule, not the unassigned gate ----------

    def test_the_refusal_names_the_mirror_rule_and_not_the_assignment(self):
        """THE TEST THAT WOULD HAVE CAUGHT B22.

        Before this session the same POST was also refused — by the unassigned gate,
        one layer up, for an unrelated reason. The status field alone cannot tell the
        two apart. The MESSAGE can, and it is the helper's own, so it is identical on
        both screens by construction.
        """
        task = self._assign_mirror()
        response = self._post(task, {'status': Task.DONE})
        text = ' '.join(self._messages(response))

        self.assertIn('mirror task', text,
                      'the refusal did not name the mirror rule')
        self.assertIn('derived from', text,
                      'the refusal must say WHY, or the user asks for permission')
        self.assertNotIn('unassigned', text.lower(),
                         'refused by the assignment gate, not by the mirror rule — '
                         'this test is proving nothing (B22)')
        self.assertNotIn('permission', text.lower(),
                         'a permission refusal invites a request for permission; '
                         'no permission exists that makes a mirror writable')

    # -- 3. and 4. a refused move is not an event ----------------------------

    def test_a_refused_mirror_move_writes_no_status_transition(self):
        task = self._assign_mirror()
        before = len(self._ledger(task))
        self._post(task, {'status': Task.DONE})
        self.assertEqual(len(self._ledger(task)), before,
                         'a refused move wrote a ledger row — a refusal is not an event')

    def test_a_refused_mirror_move_writes_no_activity_log(self):
        task = self._assign_mirror()
        before = len(self._task_logs(task))
        self._post(task, {'status': Task.DONE})
        self.assertEqual(len(self._task_logs(task)), before,
                         'a refused move wrote an ActivityLog row')

    def test_a_refused_mirror_move_sends_no_notification(self):
        task = self._assign_mirror()
        before = NotificationLog.objects.count()
        self._post(task, {'status': Task.DONE})
        self.assertEqual(NotificationLog.objects.count(), before,
                         'a refused move sent a notification')

    def test_a_refused_mirror_move_does_not_write_the_inline_due_date(self):
        """Rung 0 is above the inline due_date write, and this is why it must be.

        `_apply_task_status_change()` saves a POSTed due_date BEFORE the In-Progress
        guard below it can refuse anything. A mirror check placed after the table
        would still let this POST write a column on a read-only row.
        """
        task = self._assign_mirror()
        self.assertIsNone(task.due_date, 'fixture assumption: mirror has no due date')
        self._post(task, {'status': Task.IN_PROGRESS, 'due_date': '2026-12-31'})
        task.refresh_from_db()
        self.assertIsNone(task.due_date,
                          'a refused mirror move wrote due_date — the check is too low '
                          'in the ladder')
        self.assertEqual(task.status, Task.NOT_STARTED)

    # -- 5. the refusal is scoped to the FLAG --------------------------------

    def test_a_non_mirror_task_on_the_same_project_still_moves(self):
        """Same project, same user, same screen — only the flag differs.

        Without this, "mirrors are refused" and "this OPEX site is frozen" look
        identical from the outside.

        THE CONTROL MOVE IS NOT-STARTED -> IN PROGRESS, AND WAS DONE UNTIL 2.1.
        Two-step completion added a SECOND rung below the mirror one: an OPEX
        non-mirror task now needs an approval before it may reach Done
        (`_apply_task_status_change()` rung 1, tests_two_step_completion.py). So
        Done stopped being a move that distinguishes a mirror from a non-mirror on
        an OPEX site — both are refused, for different reasons — and a control
        that cannot tell the two apart is not a control.

        WHAT THIS TEST IS FOR IS UNCHANGED and so is its strength: the claim is
        "the mirror refusal is scoped to the FLAG, not to the project", and any
        move the non-mirror task is allowed to make proves it. In Progress is that
        move, it is one the mirror is equally refused (asserted directly by
        `test_every_transition_the_table_allows_is_refused_on_a_mirror`, which
        includes this pair), and it is untouched by 2.1.
        """
        task = self._control_task()
        self._post(task, {'status': Task.IN_PROGRESS, 'due_date': '2026-12-31'})
        task.refresh_from_db()
        self.assertEqual(task.status, Task.IN_PROGRESS,
                         'the refusal leaked onto a non-mirror task')

    def test_a_non_mirror_task_still_writes_its_ledger_row(self):
        """Same control move, and the same 2.1 note as above applies."""
        task = self._control_task()
        self._post(task, {'status': Task.IN_PROGRESS, 'due_date': '2026-12-31'})
        rows = self._ledger(task)
        self.assertEqual(len(rows), 1,
                         'the ordinary path stopped writing its ledger row')
        self.assertEqual(rows[0].to_status, Task.IN_PROGRESS)

    # -- 6. above the table, not inside it -----------------------------------

    def test_every_transition_the_table_allows_is_refused_on_a_mirror(self):
        """The check sits ABOVE the transition table, so the table is irrelevant.

        Each pair below is a move `_apply_task_status_change()` would otherwise
        apply. If the refusal had been written into the table — as one more entry, or
        as a per-transition guard — some subset of these would still go through.
        """
        task = self._assign_mirror()
        for from_status, to_status in TABLE_ALLOWS:
            with self.subTest(entry=self.ENTRY, frm=from_status, to=to_status):
                Task.objects.filter(pk=task.pk).update(status=from_status)
                task.refresh_from_db()
                self._post(task, {
                    'status': to_status,
                    # Supplied so that, on a non-mirror, the Blocked branch would
                    # have proceeded rather than asking for a reason.
                    'block_issue_title': 'would have blocked it',
                })
                task.refresh_from_db()
                self.assertEqual(
                    task.status, from_status,
                    f'a mirror moved {from_status} -> {to_status}')
                self.assertEqual(
                    self._ledger(task), [],
                    f'a refused {from_status} -> {to_status} wrote a ledger row')


class OverviewRowPathTests(MirrorReadOnlyContract, MirrorReadOnlyFixture):
    """The contract, driven through the project-overview row control."""

    ENTRY = 'task_status_update'


class TaskDetailPathTests(MirrorReadOnlyContract, MirrorReadOnlyFixture):
    """The contract, driven through the task-detail status block."""

    ENTRY = 'task_detail_status_update'


# ---------------------------------------------------------------------------
# 7. All eight mirrors, on the site the pipeline built
# ---------------------------------------------------------------------------

class EveryMirrorOnARealSiteTests(MirrorReadOnlyFixture):
    """Not one hand-made row with the flag set — all eight, from the real attach.

    A test that builds `Task(is_mirror=True)` itself proves the `if` works and
    nothing about whether production rows carry the flag. That distinction is not
    academic here: until 1.3c added `is_mirror` as the seventh snapshot in
    `_attach_task_template()`, NO row in production could carry it and every
    mirror-aware queryset in the codebase was correct and firing on nothing (B19).
    """

    def test_the_attach_produced_exactly_the_eight_expected_mirrors(self):
        names = set(self._mirrors().values_list('task_name', flat=True))
        self.assertEqual(names, EXPECTED_MIRROR_NAMES)
        self.assertEqual(self._mirrors().count(), 8)

    def test_all_eight_mirrors_are_refused_through_both_entry_points(self):
        for mirror in self._mirrors():
            assign_task_to(mirror, self.pm, notify=False)
            mirror.refresh_from_db()
            self.assertEqual(mirror.assigned_to, self.pm,
                             f'{mirror.task_name}: not assigned, so a refusal below '
                             f'would come from the unassigned gate (B22)')

        for entry in ('task_status_update', 'task_detail_status_update'):
            for mirror in self._mirrors():
                with self.subTest(entry=entry, task=mirror.task_name):
                    response = _client_for(self.pm).post(
                        reverse(entry, args=[self.site.project_id, mirror.pk]),
                        {'status': Task.DONE},
                    )
                    mirror.refresh_from_db()
                    self.assertEqual(
                        mirror.status, Task.NOT_STARTED,
                        f'{mirror.task_name} was moved through {entry}')
                    self.assertIn(
                        'mirror task', ' '.join(self._messages(response)),
                        f'{mirror.task_name}: refused for the wrong reason')
                    self.assertEqual(self._ledger(mirror), [])

    def test_the_fifteen_entered_tasks_are_not_caught_by_the_flag(self):
        """The other side of the same claim: 23 tasks, 8 mirrors, 15 writable rows."""
        entered = Task.objects.filter(phase__project=self.site, is_mirror=False)
        self.assertEqual(entered.count(), 15)
        self.assertEqual(Task.objects.filter(phase__project=self.site).count(), 23)


# ---------------------------------------------------------------------------
# The trap, pinned from the other direction
# ---------------------------------------------------------------------------

class TheTrapTests(MirrorReadOnlyFixture):
    """What an UNASSIGNED mirror does, so the two refusals are visibly different.

    This class exists to make the contract above meaningful. The mirrors ship
    unassigned, and each screen answers an unassigned task in its own way (B13) —
    neither of which is the mirror message. If a later change makes these two
    refusals indistinguishable, the contract's message assertions stop proving which
    rule fired, and these tests are where that shows up.
    """

    def _unassigned_mirror(self):
        task = Task.objects.filter(
            phase__project=self.site, task_name='COD').first()
        self.assertTrue(task.is_mirror)
        self.assertIsNone(task.assigned_to,
                          'the attach must leave mirrors unassigned')
        return task

    def test_the_overview_screen_refuses_an_unassigned_mirror_for_the_other_reason(self):
        task = self._unassigned_mirror()
        response = _client_for(self.pm).post(
            reverse('task_status_update', args=[self.site.project_id, task.pk]),
            {'status': Task.DONE},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('unassigned', response.content.decode().lower())
        self.assertNotIn('mirror', response.content.decode().lower(),
                         'the unassigned gate fires FIRST — that is exactly why a '
                         'refusal test must assign the mirror before posting')
        task.refresh_from_db()
        self.assertEqual(task.status, Task.NOT_STARTED)

    def test_the_detail_screen_refuses_an_unassigned_mirror_for_the_other_reason(self):
        task = self._unassigned_mirror()
        response = _client_for(self.pm).post(
            reverse('task_detail_status_update',
                    args=[self.site.project_id, task.pk]),
            {'status': Task.DONE},
        )
        self.assertEqual(response.status_code, 403)
        task.refresh_from_db()
        self.assertEqual(task.status, Task.NOT_STARTED)

    def test_assigning_a_mirror_is_permitted(self):
        """Intended, and pinned as such (closeout 1b ruling).

        `task_assign` filters candidates by role and never looks at `is_mirror`, and
        that is wanted: production assigns delivery mirrors to people, and the morning
        task report (task_report.report_tasks_q) lists assigned mirrors to their
        holders. The assignee still cannot set the status — rung 0 refuses that, and
        task detail offers no select on a mirror — so assignment gives a mirror an
        owner to watch it, never a way to move it. If a later change makes the
        assignment chokepoint refuse a mirror, this test fails, and that change breaks
        the morning report's delivery rows.
        """
        task = self._assign_mirror('HOTO')
        self.assertEqual(task.assigned_to, self.pm)


# ---------------------------------------------------------------------------
# Closeout 1b — what task detail SHOWS for a mirror (presentation, not the refusal)
# ---------------------------------------------------------------------------

# Transcribed from the closeout 1b prompt rather than imported from mirror_tags, for the
# reason EXPECTED_MIRROR_NAMES gives: a test reading the module's own dict agrees with
# any typo in it.
_CANNOT_SET = ' Its status cannot be set here.'
EXPECTED_SOURCE_TEXT = {
    'DESIGN':                'Updates from the design workspace.' + _CANNOT_SET,
    'DELIVERY_SOLAR_PANELS': 'Updates from delivery challans and GRN.' + _CANNOT_SET,
    'DELIVERY_INVERTERS':    'Updates from delivery challans and GRN.' + _CANNOT_SET,
    # BOS-B1 (Q5): the BOS task also waits for SCM's confirmation.
    'DELIVERY_BOS_KIT':      ('Updates from delivery challans, GRN and the confirmation by SCM.'
                              + _CANNOT_SET),
    'DELIVERY_MMS':          'Updates from delivery challans and GRN.' + _CANNOT_SET,
    'COD':               'Updates from the COD record.' + _CANNOT_SET,   # closeout step 4
    'AS_BUILT_DRAWINGS': 'Will update from the As-Built record (not built yet).' + _CANNOT_SET,
    'HOTO':              'Will update from Final Acceptance (not built yet).' + _CANNOT_SET,
}


class MirrorTaskDetailPresentationTests(MirrorReadOnlyFixture):
    """Task detail offers a mirror's assignee no status select and shows the Derived
    chip naming the mirror's source. Rung 0 (the classes above) is the guarantee; these
    pin what the page offers, which until 1b was a select that could only be refused."""

    def _detail(self, task, profile=None):
        return _client_for(profile or self.pm).get(
            reverse('task_detail', args=[self.site.project_id, task.pk]))

    def _status_form_url(self, task):
        return reverse('task_detail_status_update', args=[self.site.project_id, task.pk])

    def test_an_assigned_mirrors_assignee_gets_no_select_and_the_sourced_chip(self):
        for name, code in (('Delivery — Solar Panels', 'DELIVERY_SOLAR_PANELS'),
                           ('COD', 'COD'), ('Design', 'DESIGN')):
            with self.subTest(mirror=name):
                task = self._assign_mirror(name)
                self.assertEqual(task.assigned_to, self.pm)   # the assignee is viewing
                content = self._detail(task).content.decode()
                self.assertNotIn(self._status_form_url(task), content,
                                 f'{name}: the assignee is still offered a status form')
                self.assertIn('> Derived', content)
                self.assertIn(f'title="{EXPECTED_SOURCE_TEXT[code]}"', content)

    def test_the_htmx_rerender_after_a_refused_post_offers_no_select_either(self):
        """The status block is re-rendered by _render_task_status_hx after a POST; it
        must not bring the select back."""
        task = self._assign_mirror('Delivery — MMS')
        response = _client_for(self.pm).post(
            self._status_form_url(task), {'status': Task.DONE}, HTTP_HX_REQUEST='true')
        content = response.content.decode()
        self.assertNotIn('<select name="status"', content)
        self.assertIn(EXPECTED_SOURCE_TEXT['DELIVERY_MMS'], content)

    def test_a_non_mirror_task_detail_is_unchanged_for_its_assignee(self):
        task = self._control_task()
        content = self._detail(task).content.decode()
        self.assertIn(self._status_form_url(task), content)
        self.assertIn('<select name="status"', content)
        self.assertNotIn('> Derived', content)

    def test_the_overview_row_chip_reads_the_same_mapping(self):
        content = _client_for(self.pm).get(
            reverse('project_overview', args=[self.site.project_id])).content.decode()
        for code in ('DESIGN', 'DELIVERY_BOS_KIT', 'HOTO'):
            with self.subTest(code=code):
                self.assertIn(f'title="{EXPECTED_SOURCE_TEXT[code]}"', content)

    def test_each_of_the_eight_mirror_codes_resolves_to_its_intended_text(self):
        from .templatetags.mirror_tags import mirror_source_text
        site_codes = set(self._mirrors().values_list('template_task__code', flat=True))
        self.assertEqual(site_codes, set(EXPECTED_SOURCE_TEXT),
                         'the attach produced mirror codes this mapping does not cover')
        for code, text in EXPECTED_SOURCE_TEXT.items():
            with self.subTest(code=code):
                self.assertEqual(mirror_source_text(code), text)

    def test_an_unknown_code_gets_the_generic_text(self):
        from .templatetags.mirror_tags import mirror_source_text
        generic = ('Derived from the workspace that owns this work — its status updates '
                   'itself.' + _CANNOT_SET)
        self.assertEqual(mirror_source_text('SOMETHING_NEW'), generic)
        self.assertEqual(mirror_source_text(None), generic)
