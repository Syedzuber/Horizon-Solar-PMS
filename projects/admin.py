from django import forms
from django.contrib import admin, messages
from django.contrib.admin import helpers
from django.contrib.admin.widgets import AdminDateWidget
from django.db import transaction
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.html import format_html
from django.utils import timezone
from .models import (
    Project, Milestone, ProjectDocument, ProjectPhase, Task, UserProfile,
    NotificationLog, SystemSettings,
    Checklist, ChecklistItem, ChecklistTaskLink, ChecklistItemCompletion,
    checklist_delete_refusal,
    Program,
    DesignAssignment, DueDateCommitment, DesignAttempt, ArkaSubmission,
    DesignFile, DesignChangeRequest,
    TaskTemplate, TaskTemplatePhase, TaskTemplateTask,
    ApprovalRequest, ApprovalStep, ApprovalAttachment, MaterialApprovalDetail,
    ApprovalRoundSnapshot, ApprovalOrderLink, MaterialApprovalLine,
    ContractorBillDetail, ContractorBillTask,
    SiteQaqcAssignment,
    CodRecord,
    QaqcVisit, QaqcVisitAnswer,
    NotificationTemplate, NotificationEventSetting, NotificationEventSettingChange,
    ContractorAttendance, ContractorAttendanceRevision,
    ScheduleBlock, ScheduleBlockTask, log_activity,
    BOQItemGroup, BOQItemGroupMember, BOQFormulaRule, BOQFormulaDriver, BOQFormulaVersion,
    BOQLineOverride, BOQRecalculation,
    PaymentReceipt, PaymentReceiptQuery,
)
from .forms import check_typed_date
from .attendance import VOID_NOTE_REQUIRED, AttendanceRefused, void_attendance
from .permissions import qaqc_engineer_assignment_refusal, user_can_void_attendance_any_day
from .utils import assign_task_to
from .scheduling import (
    schedule_site_safely, set_task_due_date, task_is_schedule_anchor, task_is_scheduled,
)


class MilestoneInline(admin.TabularInline):
    model = Milestone
    extra = 1
    fields = ['title', 'due_date', 'status', 'assigned_to']


def _file_open_link(kind, pk):
    """STOR-B1a: an "Open" link to PMS's own open view for a stored file — the only
    way the admin links a task file, project document or checklist photo."""
    return format_html('<a href="{}" target="_blank" rel="noopener">Open</a>',
                       reverse('file_open', args=[kind, pk]))


class DocumentInline(admin.TabularInline):
    """B11 — a READ panel. `ProjectDocument` is a pointer, not a document.

    This inline named `doc_type`, `title` and `file`; the model has never had any of
    the three. `modelform_factory` raised `FieldError` and BOTH admin project pages
    returned 500. `manage.py check` cannot see it — an unknown `fields` entry is
    assumed to be a field the form contributes — so `tests_admin_smoke` is what
    catches this class of defect now.

    The names map one-to-one onto real columns: doc_type -> file_type,
    title -> file_name, file -> file_url. What does NOT survive the correction is
    the write path. A row here is a pointer into a Supabase bucket, and the two
    columns that make it resolvable are `file_url` and `supabase_path` — the latter
    is what `purge_deleted_files` passes to `storage.remove()`. A row typed into
    this inline would name a file nobody uploaded and, with `supabase_path` empty,
    could never be purged either. The admin cannot put an object in the bucket, so
    it must not create the row that claims one is there.

    Same rule and same reason as `DesignFileAdmin` below, which freezes `bucket` and
    `path` because rewriting them orphans the file. Uploading and deleting documents
    stay where they already are: the view layer, which does both halves.
    """

    model = ProjectDocument
    extra = 0
    # STOR-B1a (Q1): the stored public file_url is no longer shown — the file opens
    # through PMS (files/project/<pk>/), which checks access and logs the open.
    fields = ['file_name', 'file_type', 'open_link']
    readonly_fields = ['file_name', 'file_type', 'open_link']
    can_delete = False

    @admin.display(description='File')
    def open_link(self, obj):
        return _file_open_link('project', obj.pk)

    def has_add_permission(self, request, obj=None):
        return False


class PhaseInline(admin.TabularInline):
    model = ProjectPhase
    extra = 0
    fields = ['phase_order', 'phase_name']
    readonly_fields = ['created_at']
    show_change_link = True


@admin.register(Program)
class ProgramAdmin(admin.ModelAdmin):
    list_display  = ['name', 'program_type', 'client_name', 'status',
                     'short_tender_code', 'planned_site_count', 'is_deleted']
    list_filter   = ['program_type', 'status', 'is_deleted']
    search_fields = ['name', 'client_name', 'short_tender_code', 'tender_reference_number']
    # created_by is read-only because it is an access input (PM-14): the creator keeps
    # the Program pages until they hand the tender over, so editing it here would hand
    # someone those pages outside the handover path. save_model() sets it on add only.
    readonly_fields = ['created_by', 'created_at', 'updated_at', 'deleted_at']
    fieldsets = (
        ('Program', {
            'fields': ('program_type', 'name', 'client_name', 'status',
                       'short_tender_code', 'total_capacity',
                       'expected_completion_date', 'planned_site_count')
        }),
        ('RESCO Tender', {
            'fields': ('tender_reference_number', 'bid_value', 'award_date',
                       'ppa_reference', 'ppa_signed_date', 'ppa_per_unit_rate',
                       'ppa_escalation_percentage', 'ppa_escalation_frequency'),
            'classes': ('collapse',),
        }),
        ('CAPEX Financing', {
            'fields': ('financing_partner_name', 'financing_assistance_type'),
            'classes': ('collapse',),
        }),
        ('Meta', {
            'fields': ('created_by', 'created_at', 'updated_at', 'is_deleted', 'deleted_at'),
            'classes': ('collapse',),
        }),
    )

    def save_model(self, request, obj, form, change):
        """Record who added the Program, as the portal's program_create does. ADD only:
        created_by is an access input (PM-14), so an edit must never move it to whoever
        happened to save the form last."""
        if not change:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)


@admin.register(Project)
class ProjectAdmin(admin.ModelAdmin):
    list_display    = ['project_id', 'customer_name', 'project_type', 'status',
                       'city', 'dc_capacity_kw', 'contract_value', 'assigned_pm', 'is_deleted']
    # is_test: filterable here and editable in the 'Test data' fieldset below. Admin-only by
    # design — no portal screen can flag a project as test data.
    list_filter    = ['project_type', 'status', 'city', 'state', 'is_deleted', 'is_test']
    search_fields   = ['project_id', 'customer_name', 'customer_phone', 'zoho_crm_id']
    # DO NOT REMOVE — R-10. `status` is deliberately read-only here, and an unhelpfully
    # read-only field is exactly what a future maintainer will want to delete.
    #
    # Same reason as TaskAdmin below, plus one this admin has and that one does not.
    #
    # First: every project status change must go through the view layer so
    # record_transition() writes the StatusTransition row in the same transaction (R-2).
    # ModelAdmin saves the form field straight to the column, so an admin edit would move
    # the project and leave no ledger row — and a gap in the ledger cannot be
    # reconstructed afterwards.
    #
    # Second, and worse: ACTIVATION IS A VIEW-LAYER ACTION AND THIS ADMIN IS NOT AN
    # ACTIVATION ROUTE. project_activate() is the only path that attaches the phase and
    # task template and stamps activated_at. Typing 'Active' into this form did none of
    # that — it left the project Active and empty, a state the product itself cannot
    # produce, with nothing raising. An admin who cannot set status also cannot activate
    # a project here, and that is the correct outcome, not a lost capability.
    #
    # Reading `status` is still fine: it stays in list_display and list_filter, which are
    # read paths. It must never appear in list_editable, which writes past this.
    #
    # On the ADD form Django omits readonly fields entirely, so a new project takes the
    # model default, Project.status's 'Draft' — the same value project_create gives it.
    #
    # DO NOT REMOVE `assigned_pm` either — PM-2. site_pm.change_site_pm() is its one
    # writer: it writes the SitePmAssignment history row, moves the outgoing PM's open
    # tasks (PM-4) and enforces Admin-only / not-Cancelled. A form save here would do
    # none of that. Change a PM from the portal's All Projects page instead. A project
    # added here starts with no PM, like an Admin-created OPEX site.
    readonly_fields = ['project_id', 'status', 'assigned_pm', 'created_at', 'activated_at',
                       'deleted_at']
    inlines         = [PhaseInline, MilestoneInline, DocumentInline]
    actions         = ['soft_delete_selected', 'restore_selected']

    fieldsets = (
        ('Project Info', {
            'fields': ('project_id', 'project_type', 'status', 'assigned_pm', 'created_by')
        }),
        ('Customer Details', {
            'fields': ('customer_name', 'customer_phone', 'customer_email',
                       'site_address', 'city', 'state')
        }),
        ('Technical & Financial', {
            'fields': ('dc_capacity_kw', 'ac_capacity_kw', 'contract_value')
        }),
        ('Site Identity & Location', {
            'fields': ('site_name', 'ivrs_no', 'latitude', 'longitude')
        }),
        ('Dates', {
            'fields': ('survey_date', 'target_commissioning_date', 'activated_at', 'created_at')
        }),
        ('External', {
            'fields': ('zoho_crm_id',),
            'classes': ('collapse',),
        }),
        ('Deletion', {
            'fields': ('is_deleted', 'deleted_at'),
            'classes': ('collapse',),
        }),
        # Not collapsed: a flagged project vanishes from the CEO dashboard, so the flag
        # must be visible to whoever opens the record wondering where it went.
        ('Test data', {
            'fields': ('is_test',),
        }),
        # SCHED-2. Django admin is the only editor of the flag. Not collapsed: an excluded
        # site silently gets no auto dates, so the flag must be in view of whoever opens
        # the record wondering why.
        ('Auto-scheduling', {
            'fields': ('exclude_from_auto_schedule',),
        }),
    )

    # Edits that change a site's auto-schedule: capacity picks the band, and the
    # exclusion switches the scheduler off (clearing its dates) or back on for the site.
    _SCHEDULE_INPUTS = ('dc_capacity_kw', 'exclude_from_auto_schedule')

    def save_model(self, request, obj, form, change):
        """Log the exclusion flag and reschedule the site after commit.

        - exclude_from_auto_schedule: each change gets one ActivityLog row (ruling a),
          since ticking it clears the site's system dates and takes it out of every
          future scheduler run.
        - either input on an existing site: the site is rescheduled after the admin's
          transaction commits (changeform_view wraps the save in one).
          schedule_site_safely() never raises, so a scheduler failure cannot undo or
          refuse the edit. On ADD there is nothing to schedule: a new project is not
          activated.
        """
        changed = [f for f in self._SCHEDULE_INPUTS if f in form.changed_data]
        actor = getattr(request.user, 'profile', None)  # a bare superuser may have none
        super().save_model(request, obj, form, change)
        if 'exclude_from_auto_schedule' in changed:
            log_activity(
                obj, actor,
                ('Excluded site from auto-scheduling' if obj.exclude_from_auto_schedule
                 else 'Included site in auto-scheduling again') + ' (Django admin)',
                entity_type='Project', entity_id=obj.pk,
                action_code='auto_schedule_exclusion_changed',
            )
        if change and changed:
            transaction.on_commit(lambda: schedule_site_safely(obj, actor))

    def get_queryset(self, request):
        # Show only active projects by default; admin can filter by is_deleted to see deleted ones
        qs = super().get_queryset(request)
        if not request.GET.get('is_deleted__exact'):
            return qs.filter(is_deleted=False)
        return qs

    def get_actions(self, request):
        # Remove the built-in "Delete selected" action — its cascade-warning page is misleading
        # for a soft delete; use the explicit actions below instead.
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions

    def delete_model(self, request, obj):
        # Called when admin clicks "Delete" on the change form — soft-delete instead of hard
        obj.is_deleted = True
        obj.deleted_at = timezone.now()
        obj.save(update_fields=['is_deleted', 'deleted_at'])

    @admin.action(description='Soft delete selected projects')
    def soft_delete_selected(self, request, queryset):
        updated = queryset.filter(is_deleted=False).update(
            is_deleted=True,
            deleted_at=timezone.now(),
        )
        self.message_user(request, f'{updated} project(s) soft-deleted.')

    @admin.action(description='Restore selected projects')
    def restore_selected(self, request, queryset):
        updated = queryset.filter(is_deleted=True).update(
            is_deleted=False,
            deleted_at=None,
        )
        self.message_user(request, f'{updated} project(s) restored.')


@admin.register(ProjectPhase)
class ProjectPhaseAdmin(admin.ModelAdmin):
    list_display = ['project', 'phase_order', 'phase_name', 'created_at']
    list_filter  = ['project']


class TaskAdminForm(forms.ModelForm):
    """The admin's Task form, with the typed-date range rule on due_date.

    The admin was the one screen where a due date could be typed with no year check
    (EXECUTION_MODULE_DEFERRED.md G6): forms.DateField reads '0020-09-24' as the year
    20. Same rule and same message as every view, from forms.check_typed_date().

    ON THE FORM, NOT THE MODEL, for the reason forms.py gives: a model constraint
    would refuse the save that corrects a bad row. A row that already holds a bad
    date still opens here, and saves once its date is corrected or cleared. It does
    not save with the bad date left in place, whatever else was edited.

    DUE_DATE IS A DECLARED FIELD, EXCLUDED FROM THE MODEL FIELDS (SCHED-1). A model
    field would be copied onto the instance during validation, and the admin save
    would then write it straight to the column with no source and no log row. Excluded,
    the form only carries the typed value, and TaskAdmin.save_model() writes it through
    set_task_due_date(), the single writer of Task.due_date.
    """

    # The admin's own date widget, set by hand: a declared field does not pass through
    # ModelAdmin.formfield_for_dbfield(), which is what gives model DateFields theirs.
    due_date = forms.DateField(required=False, label='Due date',
                               widget=AdminDateWidget)

    class Meta:
        model = Task
        fields = '__all__'
        exclude = ['due_date']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # model_to_dict() skipped due_date with the exclude, so seed the initial value
        # by hand: the change form shows the stored date, and changed_data compares
        # against it (TaskAdmin.save_model writes only when it differs).
        self.initial.setdefault('due_date', self.instance.due_date)

    def clean_due_date(self):
        value = self.cleaned_data.get('due_date')
        _, error = check_typed_date(value)
        if error:
            raise forms.ValidationError(error)
        return value

    def clean_assigned_to(self):
        """CL-A, the other end (closeout step 3, v2.5): the admin may not hand a Site
        Engineer task to its site's QA/QC engineer, exactly as task_assign may not. Only
        a CHANGE of assignee or of role is checked — a role change can turn a task the
        engineer already holds into a Site Engineer task (ruling Q6) — so a row that
        already holds a value (none should) still saves when another field is edited."""
        value = self.cleaned_data.get('assigned_to')
        # `assigned_role` is declared before `assigned_to` on Task, so it is cleaned
        # first; the instance's role covers a form posted without it.
        role = self.cleaned_data.get('assigned_role') or self.instance.assigned_role
        if value is None or (value.pk == self.instance.assigned_to_id
                             and role == self.instance.assigned_role):
            return value
        # `phase` is declared before `assigned_to` on Task, so it is cleaned first; the
        # instance's phase covers a form posted without it.
        phase = self.cleaned_data.get('phase') or getattr(self.instance, 'phase', None)
        if phase is not None:
            refusal = qaqc_engineer_assignment_refusal(value, phase.project, role)
            if refusal:
                raise forms.ValidationError(refusal)
        return value


@admin.register(Task)
class TaskAdmin(admin.ModelAdmin):
    # The year check on due_date; see the form.
    form = TaskAdminForm
    list_display = ['task_name', 'phase', 'assigned_role', 'status', 'due_date', 'completed_at']
    list_filter  = ['assigned_role', 'status']
    search_fields = ['task_name']
    # DO NOT REMOVE — R-10. `status` and `is_mirror` are deliberately read-only here, and
    # an unhelpfully read-only field is exactly what a future maintainer will want to
    # delete. Two rules, one mechanism:
    #
    # `status` (R-2). Every task status change must go through the view layer so
    # record_transition() writes the StatusTransition row in the same transaction.
    # ModelAdmin saves the form field straight to the column, so an admin edit would move
    # the task and leave no ledger row — and a gap in the ledger cannot be reconstructed
    # afterwards.
    #
    # `is_mirror` (B26). A Task's mirror flag is not an editable property: it is a
    # SNAPSHOT that _attach_task_template() copies from TaskTemplateTask.is_mirror at
    # activation. Setting it by hand creates a row in a state no derivation produces —
    # the hooks that write a mirror's status will never write it, and the sync paths do
    # not exclude it. Ticked on a Residential *100% Payment Confirmation* task, the M3
    # payment sync writes past a read-only row via filter().update(), outside R-18 by
    # B16's decision; ticked on any Residential task it mints a mirror on a project the
    # architecture never contemplated one for. B22 proved no Finance sync can reach a
    # mirror, for three independent reasons — this is what keeps that proof true by
    # configuration rather than by the coincidence that nobody had ticked the box.
    #
    # Reading either field is still fine: `status` stays in list_display and list_filter,
    # which are read paths. Neither must ever appear in list_editable, which writes past
    # this.
    #
    # On the ADD form Django omits readonly fields entirely, so a new task takes the model
    # defaults — Task.NOT_STARTED ('Not Started') and is_mirror=False, the same values
    # each would have had.
    #
    # `due_date_source` and `schedule_start` (SCHED-1). The source records who set the
    # date and is written only by set_task_due_date(); typing it here would let a person
    # mark their own date `system`, and the SCHED-2 scheduler would then overwrite it.
    # An admin date edit marks it manual through save_model() below. `schedule_start`
    # is written only by the scheduler (spec Layer 2).
    #
    # `baseline_start` and `baseline_due` (SCHED-2e). The plan a site's slip is measured
    # against; its only writers are the scheduler, migration 0141 and rebaseline_site
    # (spec "Baseline"). Editable here, anyone with admin access could quietly move the
    # plan and erase the slip, so a re-plan goes through the command and its logged note.
    readonly_fields = ['status', 'is_mirror', 'due_date_source', 'schedule_start',
                       'baseline_start', 'baseline_due']

    def get_fields(self, request, obj=None):
        """Put due_date (and its source) back where the model declares it.

        TaskAdminForm declares due_date as a form-only field, which Django appends after
        the model fields; without this the date would jump to the bottom of the form.
        """
        fields = [f for f in super().get_fields(request, obj)
                  if f not in ('due_date', 'due_date_source')]
        at = fields.index('duration_days') + 1 if 'duration_days' in fields else len(fields)
        fields[at:at] = ['due_date', 'due_date_source']
        return fields

    def has_delete_permission(self, request, obj=None):
        """A Task is never deleted from the admin. There is no soft delete to fall
        back on, and a hard delete destroys more than the row.

        Unlike Project above, Task has NO `is_deleted` column, so `delete_model()`
        has nothing to set and there is no reversible form of this action to offer
        instead. What a delete actually does:

        * CASCADES six children away — TaskAttachment, Comment, DueDateChangeLog,
          ChecklistItemCompletion, PunchPoint, and TaskDependency on BOTH its
          `predecessor` and `successor` FKs. Nothing pointing at Task is PROTECT,
          so none of this raises; the delete simply succeeds and takes them.
        * ORPHANS the append-only ledger, permanently. StatusTransition reaches a
          Task through `subject_type`/`subject_id`, not a FK, so its rows are not
          cascaded — they are left pointing at a subject_id that no longer
          resolves. They cannot be cleaned up afterwards either: `delete()` raises
          AppendOnlyViolation by R-4. The mess is unrecoverable in both directions.
          ActivityLog reaches a Task the same soft way and orphans the same way.
        * STRANDS Supabase objects. TaskAttachment carries `supabase_path`, and
          `purge_deleted_files` only ever walks rows with `is_deleted=True`. A
          cascade removes the row outright without ever setting that flag, so the
          path is lost and the stored object can never be reached again.

        This also closes the back door around `readonly_fields` above: `status` is
        frozen there so no admin edit can move a task without record_transition()
        writing the ledger row, and deleting the task walks straight past that
        guarantee by removing the row the ledger describes.

        Deleting a Task is a data-repair operation, not an administrative one. It
        belongs to a command that can account for all of the above.
        """
        return False

    def get_actions(self, request):
        # Remove the built-in "Delete selected" action — has_delete_permission()
        # above already hides it, but that is a consequence of Django's wiring
        # rather than a statement, and the bulk path is the one that would take
        # hundreds of rows at once. Popped explicitly, matching ProjectAdmin.
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions

    def save_model(self, request, obj, form, change):
        """Route Task.assigned_to through the assignment chokepoint.

        The admin change form writes every field at once, so this saves the row
        with assigned_to at its previous value and lets assign_task_to() apply
        the new one. Net DB state is identical; the point is that the admin
        stops being the one path that skips the chokepoint — so the reminders
        session's assigned_at stamping will fire here too.

        ModelAdmin.save_model is not a model save() override. The architecture
        ban covers Model.save() and signals, which fire implicitly on every
        write; this is an explicit, admin-only interception of one field.

        notify is False: the admin sends nothing today and must keep doing so.

        DUE DATE (SCHED-1), the same kind of interception for Task.due_date: an edited
        date is written through set_task_due_date(), the single writer, so it is marked
        manual and logs one 'due_date_changed' row. Only when the date changed; an edit
        that leaves it alone keeps its source. TaskAdminForm keeps due_date off the
        instance (see its docstring), so obj.due_date still holds the stored value here
        and the function sees the true old date. On ADD the row is saved undated first,
        because the log row needs its pk, then dated; ModelAdmin.changeform_view runs
        the whole save in one transaction, so a failure setting the date leaves no
        undated task behind.
        """
        assignee_changed = 'assigned_to' in form.changed_data
        date_changed = 'due_date' in form.changed_data
        if assignee_changed:
            new_assignee = obj.assigned_to
            # On add there is no previous value; on change, form.initial holds the pk.
            obj.assigned_to_id = form.initial.get('assigned_to') if change else None
        if date_changed:
            typed = form.cleaned_data.get('due_date')
            # A bare superuser may have no UserProfile; the row then logs with no
            # actor rather than failing the save.
            actor = getattr(request.user, 'profile', None)
            if change:
                set_task_due_date(obj, typed, Task.DUE_DATE_MANUAL, actor,
                                  note='Set in Django admin')

        super().save_model(request, obj, form, change)

        if date_changed and not change:
            set_task_due_date(obj, typed, Task.DUE_DATE_MANUAL, actor,
                              note='Set in Django admin')
            obj.save(update_fields=['due_date', 'due_date_source'])
        if assignee_changed:
            # actor (BD-1): names the admin user on the BD auto-fill's log line when this
            # gives a site's OCR task to a BD; notify stays False. A bare superuser with
            # no profile logs with no actor rather than failing the save.
            assign_task_to(obj, new_assignee, notify=False,
                           actor=getattr(request.user, 'profile', None))
        # SCHED-2 triggers, one reschedule for either:
        # - is_not_applicable is editable here (task_set_not_applicable's guards do not
        #   apply; see SECONDARY_FINDINGS), and either direction can change the site's
        #   schedule, as on the portal;
        # - a changed due date on the Civil task, the site's schedule anchor (set, moved
        #   or cleared), as on the edit screen.
        # After the admin's transaction commits; schedule_site_safely() never raises, so
        # a scheduler failure cannot undo the save.
        na_changed = change and 'is_not_applicable' in form.changed_data
        if ((na_changed and task_is_scheduled(obj))
                or (date_changed and task_is_schedule_anchor(obj))):
            project = obj.phase.project
            sched_actor = getattr(request.user, 'profile', None)  # a bare superuser may have none
            transaction.on_commit(lambda: schedule_site_safely(project, sched_actor))


@admin.register(Milestone)
class MilestoneAdmin(admin.ModelAdmin):
    list_display = ['project', 'title', 'status', 'due_date', 'assigned_to']
    list_filter  = ['status']


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display  = ['user', 'role', 'phone_number', 'is_active', 'is_design_head', 'is_design_qc', 'is_finance_head', 'whatsapp_notifications', 'email_notifications', 'created_by']
    list_filter   = ['role', 'is_active', 'is_design_head', 'is_design_qc', 'is_finance_head']
    search_fields = ['user__username', 'user__first_name', 'user__last_name']


@admin.register(NotificationLog)
class NotificationLogAdmin(admin.ModelAdmin):
    list_display  = ['created_at', 'recipient', 'channel', 'status', 'template_name', 'related_project', 'actor']
    list_filter   = ['channel', 'status']
    search_fields = ['recipient__user__username', 'template_name', 'message']
    readonly_fields = ['recipient', 'channel', 'status', 'message', 'template_name',
                       'related_project', 'actor', 'error_detail', 'created_at']
    ordering      = ['-created_at']

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class _ChecklistItemInlineFormSet(forms.models.BaseInlineFormSet):
    """G42: refuses deleting an answered item as a form error, not a 500.

    has_delete_permission() on an inline is asked about the PARENT checklist, never the
    row, so it cannot spare one answered item on a draft. ChecklistItem.delete() would
    raise ChecklistHasAnswers when the formset reached it; this stops it one step
    earlier, with the message on the form."""

    def clean(self):
        super().clean()
        for form in self.forms:
            if form.instance.pk and self._should_delete_form(form):
                refusal = checklist_delete_refusal(form.instance)
                if refusal:
                    raise forms.ValidationError(refusal)


class ChecklistItemInline(admin.TabularInline):
    """Items are CONTENT of a checklist version (R-7) — editable only while it is a
    draft. Same rule, and the same reason, as TaskTemplatePhase/TaskTemplateTask: the
    model's save() already raises, and these hooks stop the admin offering the form at
    all so a user gets "you may not change this" rather than a 500 on save.

    There is no standalone ChecklistItemAdmin; this inline is the only Django admin
    surface that deletes an item."""

    model = ChecklistItem
    formset = _ChecklistItemInlineFormSet
    extra = 1
    fields = ['order', 'label']

    def _is_draft(self, obj):
        return obj is None or obj.is_editable

    def has_add_permission(self, request, obj=None):
        if not self._is_draft(obj):
            return False
        return super().has_add_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        if not self._is_draft(obj):
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if not self._is_draft(obj):
            return False
        return super().has_delete_permission(request, obj)


class ChecklistTaskLinkInline(admin.TabularInline):
    # NOT version content. The link records which checklist FAMILY is assigned to a task;
    # status records which version of it is live. Locking it to drafts would make a task's
    # assignment un-editable the moment its checklist went live, and v1 and v2 cannot both
    # hold a link to the same task — the uniqueness rules forbid it.
    #
    # 2.4: template_task IS THE FIELD TO FILL IN. task_name and project_type are shown
    # read-only beside it because they are now derived — ChecklistTaskLink.save() writes
    # them from the FK, so an editable copy here would only be a box whose value is
    # overwritten on save. A row saved with no template_task keeps whatever strings it
    # already had, which is what the backfill's unresolvable rows need.
    model = ChecklistTaskLink
    extra = 1
    fields      = ['template_task', 'task_name', 'project_type']
    readonly_fields = ['task_name', 'project_type']
    autocomplete_fields = ['template_task']


@admin.register(Checklist)
class ChecklistAdmin(admin.ModelAdmin):
    list_display  = ['name', 'code', 'version_no', 'status', 'effective_from',
                     'created_by', 'created_at']
    list_filter   = ['status', 'code']
    search_fields = ['name', 'code']
    # status is set by activate(), which archives the outgoing version in the same
    # transaction. Editing it here would activate a version without archiving its
    # predecessor and hit the partial unique constraint as an IntegrityError.
    readonly_fields = ['status', 'created_at']
    inlines       = [ChecklistItemInline, ChecklistTaskLinkInline]

    def has_change_permission(self, request, obj=None):
        # The version's OWN row (its name, effective_from) is editable while draft.
        if obj is not None and not obj.is_editable:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        # G42/G42b: nobody may delete a version that is not a draft (retiring is
        # archiving) or that holds answers (deleting nulls their item and hides them from
        # their tasks). checklist_delete_refusal() decides both. A deletable draft keeps
        # Django's ordinary permission check. With obj=None (the changelist, the action
        # menu) there is no row to ask about yet; the bulk action asks per row through
        # get_deleted_objects() below.
        if obj is not None and checklist_delete_refusal(obj):
            return False
        return super().has_delete_permission(request, obj)

    def get_deleted_objects(self, objs, request):
        # G42: the bulk "delete selected" confirmation page calls has_delete_permission()
        # per row through this, and on a refusal shows only "your account doesn't have
        # permission to delete: checklist" — true but unhelpful. Messages queued here
        # render on that same page and say why each version is refused.
        # The confirm POST is then a PermissionDenied for the whole batch, so nothing in
        # it is deleted; the admin unticks the refused versions and runs it again.
        for obj in objs:
            refusal = checklist_delete_refusal(obj)
            if refusal:
                self.message_user(request, refusal, messages.ERROR)
        return super().get_deleted_objects(objs, request)

    def delete_queryset(self, request, queryset):
        # G42 BACKSTOP. QuerySet.delete() runs in SQL and never calls Checklist.delete(),
        # so whatever reaches this — today only the bulk action, which the permission
        # check above already stops — still deletes only what checklist_delete_refusal()
        # allows. Kept rather than trusting that one caller, because the model guard
        # cannot cover it.
        refused = []
        for c in queryset:
            refusal = checklist_delete_refusal(c)
            if refusal:
                refused.append(c.pk)
                self.message_user(request, refusal, messages.ERROR)
        queryset.exclude(pk__in=refused).delete()


@admin.register(ChecklistTaskLink)
class ChecklistTaskLinkAdmin(admin.ModelAdmin):
    # `template_task_code` rather than the row itself: the code is what a lookup matches
    # on across template versions, so it is the column that answers "which task is this
    # checklist on". task_name/project_type stay visible and stay read-only — derived
    # from the FK by save(), never typed.
    list_display  = ['task_name', 'project_type', 'template_task_code', 'checklist']
    list_filter   = ['project_type']
    search_fields = ['task_name', 'template_task__code', 'template_task__label']
    readonly_fields     = ['task_name', 'project_type']
    autocomplete_fields = ['template_task']

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            'template_task__phase__template', 'checklist')

    @admin.display(description='Template task', ordering='template_task__code')
    def template_task_code(self, obj):
        # An em dash, not a blank: a link with no template task is the pre-2.4 shape
        # still matching by name, and that is worth seeing in the list.
        return obj.template_task.code if obj.template_task_id else '— (name only)'


@admin.register(ChecklistItemCompletion)
class ChecklistItemCompletionAdmin(admin.ModelAdmin):
    # R-8 read path: the column shows the text that was ANSWERED, not the item's current
    # label. 'item' used to sit here and rendered ChecklistItem.__str__ — which reworded
    # itself under the reader, and renders as None once the item has been deleted.
    list_display  = ['answered_text', 'task', 'is_checked', 'checked_by', 'checked_at']
    list_filter   = ['is_checked']
    # STOR-B1a (Q1): the photo's name, path and thumbnail are written only by the answer
    # view, together with the upload; editable here, a hand edit would point the row (or
    # its tile) at another object, or none. Read-only, plus an Open link through PMS.
    # STOR-S1 added thumb_path (written by STOR-P2a) and photo_file_name (pre-flight Q2).
    readonly_fields = ['item', 'item_text_snapshot', 'task', 'checked_by', 'checked_at',
                       'created_at', 'photo_file_name', 'photo_supabase_path', 'thumb_path',
                       'photo_open_link']
    # STOR-S1 (Q3): photo_url is left off the page entirely, not merely read-only. Django
    # 6's display_for_field draws a read-only URLField as a clickable <a href>, so as a
    # read-only field it still handed out the stored public link — dead once the bucket
    # stops being Public, and an open door until then. The Open link above is the only
    # way to the photo; photo_supabase_path still names the object, as plain text.
    exclude = ['photo_url']

    def has_delete_permission(self, request, obj=None):
        # G42b: nobody deletes an answer here, Admin or superuser. An answer is the
        # inspection record of a site — the tick, photo, checker and time — not data to
        # tidy. A Django admin delete that would cascade to completions (a phase, a
        # project) was already refused on its confirm page by TaskAdmin's own False,
        # since completions only exist under tasks; this adds no new refusal there.
        return False

    def get_actions(self, request):
        # G42b: the bulk "delete selected" action is removed. has_delete_permission()
        # above already hides it, but that is Django's wiring rather than a statement —
        # popped explicitly, matching TaskAdmin and ProjectAdmin.
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions

    @admin.display(description='Photo')
    def photo_open_link(self, obj):
        if not obj.photo_supabase_path:
            return '—'
        return _file_open_link('checklist', obj.pk)

    @admin.display(description='Answered text')
    def answered_text(self, obj):
        # Falls back to the live label only for a row that was never checked and so
        # never took a snapshot.
        return obj.item_text_snapshot or (obj.item.label if obj.item_id else '—')


@admin.register(SystemSettings)
class SystemSettingsAdmin(admin.ModelAdmin):
    list_display = ['whatsapp_enabled', 'email_enabled']
    # SCHED-2. The working-day switch is changed only on the Admin portal's settings
    # screen, which recalculates every site's system dates in the same action. Flipped
    # here it would save and recalculate nothing, leaving every existing system date on
    # the old rule until something happened to reschedule each site.
    # SCHED-R: the last daily run's stamp is written only by `schedule_sites --all --apply`;
    # editable here, a hand-set time would make the Site Dashboard claim a refresh that
    # never ran.
    readonly_fields = ['schedule_skip_sundays', 'schedule_last_run_at', 'schedule_last_run_sites']

    def has_add_permission(self, request):
        # Only allow one row via get_or_create; block direct admin creation
        return not SystemSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


# ---------------------------------------------------------------------------
# OPEX Design Module — Part 1
#
# Registered for shell-and-admin VERIFICATION only; these are not user-facing
# screens. Audit-trail models (attempts, Arka versions, files, change requests)
# are append-only records of what happened, so their historical fields are
# read-only here — the admin must not be a side door that rewrites design
# history.
#
# CORRECTED 05 Sep 2026 (Session C, audit A-2.2 §1.4). This comment used to end
# "Nothing below performs a status transition", which was false of the very next
# class: DesignAssignmentAdmin left `status`, `released_at` and `released_by`
# editable, so a superuser could move a site from awaiting_survey to released in
# one form submit. It was a true statement about design_views.py presented as a
# statement about the product — the same mistake B10 found in ProjectAdmin. It is
# now true, because those three fields are read-only.
# ---------------------------------------------------------------------------

@admin.register(DesignAssignment)
class DesignAssignmentAdmin(admin.ModelAdmin):
    list_display  = ['project', 'status', 'assigned_to', 'current_attempt_number',
                     'released_at', 'updated_at']
    list_filter   = ['status']
    search_fields = ['project__project_id', 'project__customer_name',
                     'assigned_to__user__username']
    raw_id_fields = ['project']
    # DO NOT REMOVE `status`, `released_at` or `released_by` — Session C. An
    # unhelpfully read-only field is exactly what a future maintainer will want to
    # delete, so the reason is written down here.
    #
    # CLOSED, NOT INSTRUMENTED, matching how B10 closed ProjectAdmin. Every status
    # write in the product now goes through design_views.apply_design_status(),
    # which logs the transition and carries the mirror-derivation hook. A
    # ModelAdmin saves the form field straight to the column, so an admin edit
    # would move the site with no ActivityLog row and, once Session D lands, no
    # mirror update.
    #
    # The design-specific reason is stronger than the general one, and it is why
    # routing the admin through apply_design_status() would not have been enough
    # either. Release is the end of a chain: `design_head_qc_pass()` closes the
    # attempt, then `design_pm_approve()` stamps the release (prompt 3.1b-2c).
    # Neither view is reachable from the admin (admin.py imports no design view),
    # which is why these fields are read-only here. A form that set
    # status='released' correctly would still leave a released site with an open
    # DesignAttempt and a downstream
    # ProcurementBatch query that disagrees with every screen. THE ADMIN IS NOT A
    # RELEASE ROUTE, and an admin who cannot set these three cannot pretend to be
    # one — that is the correct outcome, not a lost capability.
    #
    # Reading them is still fine: `status` stays in list_display and list_filter and
    # `released_at` in list_display, which are read paths. None of the three may
    # ever appear in list_editable, which writes past this.
    #
    # PROMPT 3.1a ADDS `pm_approved_at` AND `pm_approved_by` UNDER THE SAME RULE, AND
    # THEY MAY NOT BE REMOVED EITHER. An approval stamp typed into a form is an approval
    # nobody made. It would also give them a second writer. The product has one,
    # design_pm_approve(), in the same write as `released`; tests_design_pm_gate_live (a)
    # pins `released`'s writer set by parse, and an admin form edit has no line of code
    # for that parse to find. Same mechanism as B9, B10 and B26 — closed, not
    # instrumented.
    #
    # BC-3 (I2) — `assigned_to` IS READ-ONLY TOO, on the add form as well as the change
    # form (a static list, not get_readonly_fields keyed on obj). _allocate_one() is its
    # one writer, and it sets Project.assigned_design in the same step. A form save here
    # moved assigned_to alone, which splits the BOQ author (user_can_edit_project_boq
    # reads assigned_design) from the excluded designer (user_can_correct_boq reads
    # assigned_to). Reallocate through the Design Head's allocation instead (design_allocate
    # or design_bulk_allocate, both via _allocate_one). On the add form
    # Django omits the field, so an admin-created row starts unallocated.
    readonly_fields = ['status', 'released_at', 'released_by',
                       'pm_approved_at', 'pm_approved_by',
                       'current_attempt_number', 'survey_link_added_at',
                       'assigned_to',
                       'created_at', 'updated_at']


@admin.register(DueDateCommitment)
class DueDateCommitmentAdmin(admin.ModelAdmin):
    list_display  = ['assignment', 'proposed_date', 'proposed_by', 'approved_by',
                     'approved_at', 'is_current']
    list_filter   = ['is_current']
    search_fields = ['assignment__project__project_id']
    raw_id_fields = ['assignment']
    readonly_fields = ['proposed_at']


@admin.register(DesignAttempt)
class DesignAttemptAdmin(admin.ModelAdmin):
    list_display  = ['assignment', 'attempt_number', 'opened_reason', 'qc_verdict', 'head_verdict',
                     'qc_started_at', 'qc_reviewed_at', 'closed_at']
    list_filter   = ['opened_reason', 'qc_verdict', 'head_verdict', 'head_overturned_qc']
    search_fields = ['assignment__project__project_id']
    raw_id_fields = ['assignment']
    readonly_fields = ['opened_at']


@admin.register(ArkaSubmission)
class ArkaSubmissionAdmin(admin.ModelAdmin):
    list_display  = ['attempt', 'version', 'capacity_kw', 'verdict', 'head_verdict',
                     'submitted_by', 'reviewed_by', 'head_reviewed_by', 'is_current']
    list_filter   = ['verdict', 'head_verdict', 'head_overturned_qc', 'is_current']
    search_fields = ['attempt__assignment__project__project_id']
    raw_id_fields = ['attempt']
    readonly_fields = ['submitted_at']


@admin.register(DesignFile)
class DesignFileAdmin(admin.ModelAdmin):
    list_display  = ['attempt', 'kind', 'version', 'derived_from_arka',
                     'uploaded_by', 'uploaded_at', 'is_current']
    list_filter   = ['kind', 'is_current']
    search_fields = ['attempt__assignment__project__project_id', 'original_filename', 'path']
    raw_id_fields = ['attempt', 'derived_from_arka', 'superseded_by']
    # bucket/path identify a stored object; rewriting them here would orphan the file.
    readonly_fields = ['bucket', 'path', 'original_filename', 'size_bytes',
                       'content_type', 'uploaded_at']


@admin.register(DesignChangeRequest)
class DesignChangeRequestAdmin(admin.ModelAdmin):
    # Part 4.6 — `verdict` leads, because `resulting_attempt` is no longer a proxy for
    # "resolved": a rejected request is settled with that column still empty.
    list_display  = ['attempt', 'requested_by', 'requested_at', 'verdict',
                     'decided_by', 'decided_at', 'resulting_attempt']
    list_filter   = ['verdict']
    search_fields = ['attempt__assignment__project__project_id', 'reason',
                     'rejection_reason']
    raw_id_fields = ['attempt', 'resulting_attempt', 'decided_by']
    readonly_fields = ['requested_at']

    # Session B1: the PM-stage, withdrawal and correction fields are written by B2's views
    # only, never typed here. `origin` has no model default and `cr_origin_valid` refuses
    # '', so the add form must offer it; once the row exists, who raised it is history.
    B1_READONLY = ['pm_decided_by', 'pm_decided_at', 'pm_note',
                   'withdrawn_by', 'withdrawn_at', 'withdrawal_note',
                   'corrected_by', 'corrected_at', 'correction_note', 'boq_corrections']

    def get_readonly_fields(self, request, obj=None):
        fields = list(self.readonly_fields) + self.B1_READONLY
        if obj is not None:
            fields.append('origin')
        return fields


# ---------------------------------------------------------------------------
# Versioned task templates (R-7)
#
# The only authoring surface for a template until a real UI exists (phase 1 at the
# earliest). Everything here refuses to edit a version that is not a draft, so the
# admin cannot walk into the TemplateVersionLocked guard on the models and turn it
# into a 500. Editing an active template means adding version+1 as a draft, changing
# that, and activating it.
# ---------------------------------------------------------------------------


class _DraftOnlyContentAdmin(admin.ModelAdmin):
    """Shared authority rules for template CONTENT (phases and tasks).

    Content of an active or archived version is immutable (R-7). The model's save()
    already raises; these two hooks stop the admin from offering the form at all, so a
    user gets "you may not change this" rather than a server error on save.
    """

    def _template_of(self, obj):
        raise NotImplementedError

    def has_change_permission(self, request, obj=None):
        if obj is not None and not self._template_of(obj).is_editable:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and not self._template_of(obj).is_editable:
            return False
        return super().has_delete_permission(request, obj)


@admin.register(TaskTemplate)
class TaskTemplateAdmin(admin.ModelAdmin):
    list_display  = ['code', 'version_no', 'label', 'project_type', 'status',
                     'effective_from', 'created_by', 'created_at']
    list_filter   = ['code', 'project_type', 'status']
    search_fields = ['code', 'label']
    # status is set by activate(), which archives the outgoing version in the same
    # transaction. Editing it here would activate a version without archiving its
    # predecessor and hit the partial unique constraint as an IntegrityError.
    readonly_fields = ['status', 'created_at']

    def has_change_permission(self, request, obj=None):
        # The version's OWN row (its label, effective_from) is editable while draft.
        if obj is not None and not obj.is_editable:
            return False
        return super().has_change_permission(request, obj)


@admin.register(TaskTemplatePhase)
class TaskTemplatePhaseAdmin(_DraftOnlyContentAdmin):
    list_display  = ['template', 'sort_order', 'code', 'label']
    list_filter   = ['template']
    search_fields = ['code', 'label']
    raw_id_fields = ['template']

    def _template_of(self, obj):
        return obj.template


@admin.register(TaskTemplateTask)
class TaskTemplateTaskAdmin(_DraftOnlyContentAdmin):
    list_display  = ['phase', 'sort_order', 'label', 'assigned_role', 'task_type',
                     'duration_days', 'is_payment_milestone']
    list_filter   = ['phase__template', 'assigned_role', 'task_type', 'is_payment_milestone']
    search_fields = ['code', 'label']
    raw_id_fields = ['phase']

    def _template_of(self, obj):
        return obj.phase.template


# ---------------------------------------------------------------------------
# SCHED-2 — the auto-schedule duration table. Admin may view and edit (the prompt's
# ruling): adding numbers for a task later is a row here, not a release. A change
# applies from the next scheduler run on each site (a trigger, `schedule_sites`, or
# the working-day switch); saving here does not reschedule anything by itself.
# ---------------------------------------------------------------------------

def _template_task_choice_label(template_task):
    """`OPEX v1 · INSTALLATION · CIVIL_WORK_AND_MMS_INSTALLATION`: labels repeat across
    templates (CAPEX v1 copies OPEX's), so the picker names the template and the code."""
    template = template_task.phase.template
    return f'{template.code} v{template.version_no} · {template_task.phase.code} · {template_task.code}'


class _TemplateTaskPickerMixin:
    """Shows template tasks by template, phase and code in the block admins' pickers."""

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        field = super().formfield_for_foreignkey(db_field, request, **kwargs)
        if db_field.name == 'template_task':
            # select_related: the label reads the phase and template of every option.
            field.queryset = field.queryset.select_related('phase__template').order_by(
                'phase__template__code', 'phase__template__version_no',
                'phase__sort_order', 'sort_order')
            field.label_from_instance = _template_task_choice_label
        return field


class ScheduleBlockTaskInline(_TemplateTaskPickerMixin, admin.TabularInline):
    model = ScheduleBlockTask
    extra = 0


@admin.register(ScheduleBlock)
class ScheduleBlockAdmin(admin.ModelAdmin):
    list_display  = ['template', 'sequence', 'name', 'days_le_50', 'days_51_100',
                     'days_101_plus', 'is_active']
    list_filter   = ['template', 'is_active']
    ordering      = ['template', 'sequence']
    inlines       = [ScheduleBlockTaskInline]


@admin.register(ScheduleBlockTask)
class ScheduleBlockTaskAdmin(_TemplateTaskPickerMixin, admin.ModelAdmin):
    list_display  = ['block', 'template_task']
    list_filter   = ['block__template']
    list_select_related = ['block', 'template_task']


# ---------------------------------------------------------------------------
# Approvals S1 — READ-ONLY, every field, no add, no change, no delete
#
# The approval audit found design verdicts and reasons editable in this admin; these
# four must not repeat it. approvals.py is the only writer of a request's status and a
# step's verdict, and a ModelAdmin form writes straight to the row with no ledger row and
# no same-person check. So every field is read-only — listed explicitly, because
# get_form() still builds a form from anything not in readonly_fields even when
# has_change_permission() says no, and tests_status_transition's registry guard asks
# get_form() whether `status` is editable.
# ---------------------------------------------------------------------------


class _ApprovalRecordAdmin(admin.ModelAdmin):
    """View-only. Every concrete and many-to-many field is read-only."""

    def get_readonly_fields(self, request, obj=None):
        meta = self.model._meta
        return [f.name for f in meta.fields] + [f.name for f in meta.many_to_many]

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ApprovalRequest)
class ApprovalRequestAdmin(_ApprovalRecordAdmin):
    list_display  = ['pk', 'kind', 'status', 'title', 'current_round', 'raised_by',
                     'raised_at', 'closed_at']
    list_filter   = ['kind', 'status']
    search_fields = ['title']


@admin.register(ApprovalStep)
class ApprovalStepAdmin(_ApprovalRecordAdmin):
    list_display  = ['request', 'round', 'party', 'sequence', 'assignee', 'verdict',
                     'activated_at', 'decided_by', 'decided_at', 'is_proxy']
    list_filter   = ['party', 'verdict', 'is_proxy']


@admin.register(ApprovalAttachment)
class ApprovalAttachmentAdmin(_ApprovalRecordAdmin):
    list_display  = ['request', 'round', 'label', 'file_name', 'uploaded_by', 'uploaded_at']


class MaterialApprovalLineInline(admin.TabularInline):
    """A material request's lines, read-only. approvals.py is their only writer: a line
    changed here would skip the unit rules' refusal and would not reach any round
    snapshot, so no add, change or delete — the same lockdown as _ApprovalRecordAdmin."""
    model = MaterialApprovalLine
    extra = 0
    fields = readonly_fields = ['position', 'description', 'make', 'specification',
                                'quantity', 'unit']

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(MaterialApprovalDetail)
class MaterialApprovalDetailAdmin(_ApprovalRecordAdmin):
    # proposed_make is legacy (requests raised before material lines); the lines are
    # the inline below.
    list_display  = ['request', 'proposed_make', 'vendor_order', 'pre_order_request']
    inlines       = [MaterialApprovalLineInline]


@admin.register(ApprovalRoundSnapshot)
class ApprovalRoundSnapshotAdmin(_ApprovalRecordAdmin):
    list_display  = ['request', 'round', 'created_by', 'created_at']


# Approvals 3b. Read-only like the approval records above: approvals.link_order_to_approval() and
# unlink_order_from_approval() are its only writers.
@admin.register(ApprovalOrderLink)
class ApprovalOrderLinkAdmin(_ApprovalRecordAdmin):
    list_display  = ['approval', 'vendor_order', 'linked_by', 'linked_at', 'removed_by',
                     'removed_at']


class ContractorBillTaskInline(admin.TabularInline):
    """The tasks a contractor bill covers, read-only. approvals.create_approval_request()
    is their only writer: a task added here would skip the same-site and mirror refusals
    and would not reach the round snapshot, so no add, change or delete."""
    model = ContractorBillTask
    extra = 0
    fields = readonly_fields = ['task']

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# Contractor bills 4a-1. Read-only like every approval record: the chokepoint is the only
# writer. The PDF shows as its bucket and path only — the admin mints no signed link.
@admin.register(ContractorBillDetail)
class ContractorBillDetailAdmin(_ApprovalRecordAdmin):
    list_display  = ['request', 'project', 'bill_number', 'bill_date', 'amount']
    search_fields = ['bill_number']
    inlines       = [ContractorBillTaskInline]


# Closeout step 3. Read-only like the approval records: qaqc_views.assign_site_qaqc() and
# end_site_qaqc() are the only writers. A row added or edited here would skip CL-A (no
# task held on the site) and the one-active-per-site lock, and ending one here would cut
# an engineer's access without telling them.
@admin.register(SiteQaqcAssignment)
class SiteQaqcAssignmentAdmin(_ApprovalRecordAdmin):
    list_display  = ['project', 'engineer', 'assigned_by', 'assigned_at', 'ended_at',
                     'ended_by', 'end_reason']
    list_filter   = ['end_reason']
    search_fields = ['project__project_id', 'engineer__user__username']


# Closeout step 4. Read-only like the approval records: cod_views.record_cod() and
# withdraw_cod() are the only writers. A row added or withdrawn here would skip CL-2 (open
# punch points) and the project lock, and would leave the COD mirror disagreeing with its
# source. The PDF shows as its bucket and path only — the admin mints no signed link.
@admin.register(CodRecord)
class CodRecordAdmin(_ApprovalRecordAdmin):
    list_display  = ['project', 'cod_date', 'evidence_type', 'recorded_by', 'recorded_at',
                     'withdrawn_at', 'withdrawn_by']
    list_filter   = ['evidence_type']
    search_fields = ['project__project_id']


# Closeout step 7. Read-only like the approval records: qaqc_views' start, answer and
# submit writers (and the lapse in the assignment writers) are the only writers. A visit
# submitted here would raise no punch points for its "No" answers, and an answer edited
# here would rewrite a finding after the engineer signed it off. Photos show as bucket
# and path only — the admin mints no signed link.
@admin.register(QaqcVisit)
class QaqcVisitAdmin(_ApprovalRecordAdmin):
    list_display  = ['project', 'visit_date', 'engineer', 'status', 'started_at',
                     'submitted_at', 'lapsed_at']
    list_filter   = ['status']
    search_fields = ['project__project_id', 'engineer__user__username']


@admin.register(QaqcVisitAnswer)
class QaqcVisitAnswerAdmin(_ApprovalRecordAdmin):
    list_display  = ['visit', 'task', 'answer', 'item_text_snapshot', 'answered_at',
                     'punch_point']
    list_filter   = ['answer']
    search_fields = ['visit__project__project_id', 'item_text_snapshot']


# T1 — notification templates and switches. Read-only: notify_admin.py is the only
# writer of all three (the T2 screens call it), so an admin edit here would skip the
# draft-only rule, the validation before activation and the history row a switch needs.
@admin.register(NotificationTemplate)
class NotificationTemplateAdmin(_ApprovalRecordAdmin):
    list_display  = ['event_code', 'channel', 'version_no', 'status', 'created_by',
                     'created_at']
    list_filter   = ['channel', 'status']
    search_fields = ['event_code', 'subject', 'change_note']


@admin.register(NotificationEventSetting)
class NotificationEventSettingAdmin(_ApprovalRecordAdmin):
    list_display  = ['event_code', 'channel', 'is_active', 'changed_by', 'changed_at']
    list_filter   = ['channel', 'is_active']


@admin.register(NotificationEventSettingChange)
class NotificationEventSettingChangeAdmin(_ApprovalRecordAdmin):
    list_display  = ['event_code', 'channel', 'from_state', 'to_state', 'changed_by',
                     'changed_at']
    list_filter   = ['channel', 'to_state']
    search_fields = ['event_code', 'reason']


# ATT-B1 contractor attendance — view-only. projects/attendance.py is the only writer of
# both models (each write with its revision row, same-day rule under a row lock); an admin
# form would write past both, so add, change and delete are all refused here. The one
# write offered is ATT-V's bulk void, which goes through that writer (DEL-A §10: void,
# never delete).
@admin.register(ContractorAttendance)
class ContractorAttendanceAdmin(_ApprovalRecordAdmin):
    list_display  = ['pk', 'project', 'date', 'contractor', 'unlisted_contractor_name',
                     'trade', 'headcount', 'time_in', 'time_out', 'recorded_by', 'is_voided']
    list_filter   = ['trade', 'is_voided']
    search_fields = ['project__project_id', 'unlisted_contractor_name', 'contractor__name']
    # No allowed_permissions on the action: Django would then ask has_change_permission(),
    # which _ApprovalRecordAdmin refuses. Who may void is the writer's question instead.
    actions       = ['void_selected']

    @admin.action(description='Void selected attendance')
    def void_selected(self, request, queryset):
        """Void the selected entries with one note (ATT-V). The first POST shows
        void_selected_confirmation.html: the entries, the ones skipped as already voided,
        a required note, Confirm / Cancel. The confirming POST (post=yes) calls
        attendance.void_attendance() once per live entry.

        Access: a role in ATTENDANCE_ANY_DAY_VOIDER_ROLES (Admin), through
        user_can_void_attendance_any_day(). The writer asks it again per entry under the
        row lock, so a row voided or its site soft-deleted between the two POSTs is
        refused, not overwritten. A user the helper refuses for every live entry is turned
        back before the page. Add, change and delete stay refused (_ApprovalRecordAdmin).
        """
        entries = list(queryset.select_related('project', 'contractor')
                       .order_by('project__project_id', 'date', 'pk'))
        live = [e for e in entries if not e.is_voided]
        skipped = [e for e in entries if e.is_voided]
        # Refused before the page, not after a typed note: role only, via the helper —
        # no role string is compared outside permissions.py.
        if live and not any(user_can_void_attendance_any_day(request.user, e) for e in live):
            self.message_user(request, 'You cannot void attendance entries.', messages.ERROR)
            return None
        note = (request.POST.get('void_note') or '').strip()
        if request.POST.get('post') == 'yes' and live and note:
            return self._void_entries(request, live, skipped, note)
        context = {
            **self.admin_site.each_context(request),
            'title': 'Void selected attendance',
            'opts': self.model._meta,
            'entries': live,
            'skipped': skipped,
            'all_entries': entries,
            'note': note,
            'note_error': VOID_NOTE_REQUIRED if request.POST.get('post') == 'yes' else '',
            'action_checkbox_name': helpers.ACTION_CHECKBOX_NAME,
        }
        return TemplateResponse(
            request, 'admin/projects/contractorattendance/void_selected_confirmation.html',
            context)

    def _void_entries(self, request, live, skipped, note):
        """One void_attendance() call per entry, each its own transaction and row lock
        (the writer's), so one refusal never rolls back the others. Reports what was
        voided, refused with the writer's own message, and skipped."""
        voided, refused = 0, []
        for entry in live:
            try:
                void_attendance(entry, note, request.user)
            except AttendanceRefused as exc:
                refused.append(f'#{entry.pk} {entry.project.project_id} {entry.date} '
                               f'{entry.contractor_label} — {exc}')
            else:
                voided += 1
        self.message_user(request, f"Voided {voided} with note: '{note}'.",
                          messages.SUCCESS if voided else messages.WARNING)
        if refused:
            self.message_user(request, f'Refused {len(refused)}: ' + '; '.join(refused),
                              messages.ERROR)
        if skipped:
            self.message_user(request, f'Skipped {len(skipped)} already voided.',
                              messages.INFO)
        return None


@admin.register(ContractorAttendanceRevision)
class ContractorAttendanceRevisionAdmin(_ApprovalRecordAdmin):
    list_display  = ['pk', 'attendance', 'action', 'changed_by', 'changed_at']
    list_filter   = ['action']


# ---------------------------------------------------------------------------
# B-2a — BOQ formula rules. VIEW-ONLY: rules are loaded by a command or a data migration
# (B-2c), where every row goes through save()'s whole-graph check. An editable admin
# form would be a second, unreviewed way to change how quantities are computed.
# ---------------------------------------------------------------------------

class _ReadOnlyInline(admin.TabularInline):
    """View-only inline: no add, change or delete, every field shown read-only."""
    extra = 0

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields]

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class BOQItemGroupMemberInline(_ReadOnlyInline):
    model = BOQItemGroupMember


class BOQFormulaDriverInline(_ReadOnlyInline):
    model = BOQFormulaDriver
    fk_name = 'rule'


@admin.register(BOQItemGroup)
class BOQItemGroupAdmin(_ApprovalRecordAdmin):
    list_display = ['name', 'label', 'updated_at']
    inlines      = [BOQItemGroupMemberInline]


@admin.register(BOQFormulaVersion)
class BOQFormulaVersionAdmin(_ApprovalRecordAdmin):
    """DW-14B: view-only, as the rules are. Versions are written by the publish service and
    start_formula_versions only; a published one is never changed or deleted."""
    list_display = ['key', 'number', 'target', 'status', 'drafted_by_name',
                    'published_by_name', 'published_at']
    list_filter  = ['status']
    list_select_related = ['target']


@admin.register(BOQFormulaRule)
class BOQFormulaRuleAdmin(_ApprovalRecordAdmin):
    list_display = ['target', 'summary', 'multiplier', 'divisor', 'constant', 'rounding',
                    'floor_one_when_driven', 'requires_group', 'is_active']
    list_filter  = ['is_active', 'rounding']
    # Joined so the changelist does not query once per row for the target's code.
    list_select_related = ['target', 'requires_group']
    inlines      = [BOQFormulaDriverInline]


# B-2b — the designer's overrides and the record of each recalculated quantity. View-only:
# rows are written by apply_formulas() and opex_boq_override, never by hand here.
@admin.register(BOQLineOverride)
class BOQLineOverrideAdmin(_ApprovalRecordAdmin):
    list_display = ['line', 'note', 'set_by', 'set_at']
    # Joined so the changelist does not query once per row for the line and the person.
    list_select_related = ['line__boq__project', 'set_by__user']


@admin.register(BOQRecalculation)
class BOQRecalculationAdmin(_ApprovalRecordAdmin):
    list_display = ['created_at', 'boq', 'item_code', 'quantity_before', 'quantity_after',
                    'source', 'actor']
    list_filter  = ['source']
    search_fields = ['item_code', 'boq__project__project_id']
    # Joined so the changelist does not query once per row for the BOQ and the person.
    list_select_related = ['boq__project', 'actor__user']


# FIN-M-B5-2 (D12) — client payment receipts and their queries. View-only: no add, change
# or delete, so nothing bypasses projects/receipts.py, the only writer. `status` is among
# the read-only fields, as tests_status_transition requires of every ledger subject.
@admin.register(PaymentReceipt)
class PaymentReceiptAdmin(_ApprovalRecordAdmin):
    list_display = ['pk', 'milestone', 'status', 'amount', 'date_received', 'mode',
                    'source', 'recorded_by', 'recorded_at', 'confirmed_by']
    list_filter  = ['status', 'mode', 'source']
    search_fields = ['milestone__project__project_id', 'reference']
    # Joined so the changelist does not query once per row for the site and the people.
    list_select_related = ['milestone__project', 'recorded_by__user', 'confirmed_by__user']


@admin.register(PaymentReceiptQuery)
class PaymentReceiptQueryAdmin(_ApprovalRecordAdmin):
    list_display = ['pk', 'receipt', 'raised_by', 'raised_at', 'answered_by', 'answered_at']
    # Joined so the changelist does not query once per row for the receipt and the people.
    list_select_related = ['receipt', 'raised_by__user', 'answered_by__user']
