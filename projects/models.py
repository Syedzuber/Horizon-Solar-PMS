import logging
import re
from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models.functions import Coalesce, Floor, Length, Lower
from django.db.models.lookups import Exact, GreaterThanOrEqual
from django.contrib.auth.models import User
from django.utils import timezone

from .units import MEASURED_UNITS, UNIT_CHOICES, UNIT_CODES
# B-3: the configured-ACCB catalogue code and type list. accb.py imports no models, so
# this direction is the only one and there is no cycle.
from .accb import ACCB_CONFIGURED_CODE, ACCB_TYPES
# B-2a: the formula rules' rounding modes and the save-time check. boq_formulas imports
# models only inside its two loader functions, so this module-level import has no cycle.
from .boq_formulas import (
    DRIVER_ROLE_CHOICES, DRIVER_ROLE_SUM, ROUND_NONE, ROUND_UP, ROUNDING_CHOICES,
    SITE_FACTOR_CHOICES, WARNING_CHECK_CHOICES, validate_formula_rules,
)
# NTF-DCG 5b: NotificationEventRecipient.save() asks the registry whether an event takes
# named recipients. The registry imports nothing from this module, so there is no cycle.
from .notify_registry import NOTIFICATION_EVENTS


class Project(models.Model):
    """Central record for a solar EPC project. Created from Zoho webhook or by a PM."""

    PROJECT_TYPE_CHOICES = [
        ('Residential', 'Residential'),
        ('OPEX',        'RESCO'),
        ('CAPEX',       'CAPEX'),
    ]

    # Lifecycle: Draft → Active → In Progress → Commissioned (or On Hold / Cancelled)
    # CX-B1 (CX10, A8): 'Commissioned' is the one "finished" status and is SHOWN as
    # "Completed". Only the label changed: the stored value stays 'Commissioned', so no row
    # and no filter moves (migration 0175 is state-only). Program shares this list.
    STATUS_CHOICES = [
        ('Draft',        'Draft'),
        ('Active',       'Active'),
        ('In Progress',  'In Progress'),
        ('Commissioned', 'Completed'),
        ('On Hold',      'On Hold'),
        ('Cancelled',    'Cancelled'),
    ]

    # CX-B2 (P1): the named status sets readers use instead of spelling statuses out.
    # Every status above sits in one of them or in SITE_STATUSES_IN_NO_SET, and
    # tests_cx_b2 fails when a new status is added without being placed.
    #   LIVE_SITE_STATUSES          a site being worked on: lists, counts, tiles, urgency,
    #                               "gone quiet", breakdowns, digest site totals
    #   WORK_OPEN_SITE_STATUSES     live + Completed: where a person must still act on an
    #                               open task, which A5 allows on a Completed site (task
    #                               lists, reminders, digests, the BD home)
    #   NOT_YET_LIVE_SITE_STATUSES  Draft: not activated. RESCO sites wait here with real
    #                               work, so a reader that shows Draft today adds this set
    #                               to the one it uses (CX-B2 answer, Draft correction).
    # Cancelled is in no set: money readers keep their own rule for it (P4).
    # Readers that still spell 'Active', 'In Progress' are left as they were on purpose
    # (CX-B2 answer on On Hold); SECONDARY_FINDINGS lists them for review.
    LIVE_SITE_STATUSES = ('Active', 'In Progress', 'On Hold')
    WORK_OPEN_SITE_STATUSES = LIVE_SITE_STATUSES + ('Commissioned',)
    NOT_YET_LIVE_SITE_STATUSES = ('Draft',)
    SITE_STATUSES_IN_NO_SET = ('Cancelled',)
    # CX-B3 (P1, CX9): the statuses on which O&M works — the handover record, AMC,
    # schedules, visits, tickets and the O&M lists (permissions.om_residential_candidate).
    # Not a placing set like the four above: a subset of WORK_OPEN_SITE_STATUSES, which
    # tests_cx_b3 pins. Completed comes BEFORE the handover, so a site waiting for its
    # handover is already here.
    OM_SITE_STATUSES = ('Commissioned',)

    # Widened 20 → 30 to hold the OPEX tender-based format `{short_tender_code}-{site_code}`
    # (e.g. IPGCL26-S045) alongside the legacy auto-generated HRP-{PREFIX}-{YEAR}-{NNN}.
    # Additive/safe — nothing depends on the old width. Two formats coexist by design.
    project_id                = models.CharField(max_length=30, unique=True, editable=False, blank=True)
    # 200 mirrors Program.client_name — an OPEX site auto-copies client_name into this
    # field at creation, so the widths must match or a long client entity name would
    # overflow. (Originally 200, later narrowed to 100; this restores it.) For OPEX the
    # value is the frozen parent-tender client name; for Residential/CAPEX it is the
    # typed customer name.
    customer_name             = models.CharField(max_length=200)
    # For Residential/CAPEX this is the customer's phone; for OPEX sites (created via
    # OpexSiteForm) it is REINTERPRETED as the Site In-Charge phone. Same column, dual
    # meaning by project_type — see OpexSiteForm and opex_site_form.html.
    customer_phone            = models.CharField(max_length=10)
    # Dual meaning like customer_phone: customer email (Residential/CAPEX) vs Site
    # In-Charge email (OPEX).
    customer_email            = models.EmailField(blank=True, null=True)
    site_address              = models.TextField()
    city                      = models.CharField(max_length=50)
    state                     = models.CharField(max_length=50, default='Uttar Pradesh')
    project_type              = models.CharField(max_length=20, choices=PROJECT_TYPE_CHOICES)
    # First and only PARENT FK on Project. Nullable/forward-only: every pre-existing
    # project stays program=null (no backfill). on_delete=PROTECT so a Program can
    # never cascade-delete or orphan its child sites (see Program soft-delete rules).
    # Type-match / Residential-exclusion invariants are enforced in _validate_program_link().
    program                   = models.ForeignKey(
        'Program',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='sites',
    )
    # OPEX-under-Program only: user-entered, matches the tender's official site list.
    # NOT auto-generated. Combined with Program.short_tender_code to compose project_id.
    site_code                 = models.CharField(max_length=30, null=True, blank=True)
    # Display-only site label, distinct from site_code (which IS the project_id for OPEX).
    # Nullable and blank everywhere on existing rows — nothing derives from it.
    site_name                 = models.CharField(max_length=200, null=True, blank=True)
    # RENAMED from `capacity_kw` (migration 0084, RenameField — no value was lost). Every
    # pre-rename figure is carried forward here and is now READ AS DC. The screens label it
    # kWp, which they already did before the split.
    dc_capacity_kw            = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    # The AC half of the split. Blank on every pre-existing site — there was only ever one
    # capacity figure before, and it became the DC one. Needs backfilling by the team; no
    # migration guesses at it (see EXECUTION_MODULE_DEFERRED.md).
    ac_capacity_kw            = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    # Discom IVRS / consumer reference. DELIBERATELY UNVALIDATED: nothing in this codebase
    # referenced IVRS, a consumer number or any discom reference before this field, so there
    # was no format to follow and none was invented. No unique constraint either — whether
    # it is unique across sites is unknown. Add both only once the discom's real format is
    # confirmed, and add them together.
    ivrs_no                   = models.CharField(max_length=50, null=True, blank=True)
    # Six decimal places ≈ 0.11 m at the equator — enough to place a site, and the precision
    # the team records coordinates in. max_digits=9 leaves 3 integer digits, which covers
    # longitude's -180..180 range.
    latitude                  = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude                 = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    contract_value            = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    assigned_pm               = models.ForeignKey(
        'UserProfile',
        limit_choices_to={'role': 'PM'},
        related_name='pm_projects',
        on_delete=models.PROTECT,  # Prevent accidental deletion of a PM who owns projects
        null=True,
        blank=True,
    )
    assigned_design           = models.ForeignKey(
        'UserProfile',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,  # Losing a design user does not block the project
        related_name='design_projects',
        limit_choices_to={'role': 'Design'},
    )
    # Additive-only: Coordinators share the PM's execution authority on this project.
    # This NEVER replaces assigned_pm — see permissions.user_can_manage_project().
    # M2M to UserProfile (matching assigned_pm's type) so ownership comparisons stay
    # on one canonical pattern. Assign via .add()/.remove(), never overwrite assigned_pm.
    coordinators              = models.ManyToManyField(
        'UserProfile',
        related_name='coordinated_projects',
        blank=True,
        limit_choices_to={'role': 'Project Coordinator'},
    )
    # FIN-M-B5-1 (ruling FR7): the site's BD, who owns the M1 reminder (FR12) and, with
    # the PM side, the M2/M3 "money due, not recorded" reminders (FR48; REM not built). A
    # UserProfile like assigned_pm, because role and the soft-deactivation flag live
    # there. PROTECT because people are deactivated, never deleted, and a BD's name on
    # a site is history worth keeping. No limit_choices_to: SiteBdForm builds the
    # choices (active BDs plus the current holder), and a holder whose role later
    # changes must still load. Written only by site_bd.set_site_bd(), which logs
    # old -> new; read through permissions.user_is_site_bd().
    bd                        = models.ForeignKey(
        'UserProfile',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='bd_projects',
    )
    survey_date               = models.DateField(blank=True, null=True)
    target_commissioning_date = models.DateField(blank=True, null=True)
    status                    = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Draft')
    zoho_crm_id               = models.CharField(max_length=50, blank=True, null=True)
    zoho_deal_id              = models.CharField(max_length=100, blank=True, default='')  # Stores Zoho Record Id for duplicate webhook guard
    # Originally a Zoho-only field (contact person on the CRM deal). Now ALSO reused as
    # the Site In-Charge Name for OPEX sites created via OpexSiteForm — where the form
    # makes it required even though the model keeps blank=True (Zoho/other paths may omit
    # it). Dual meaning by project_type, same pattern as customer_phone/customer_email.
    customer_contact_person   = models.CharField(max_length=255, blank=True, default='')
    created_at                = models.DateTimeField(auto_now_add=True)
    created_by                = models.ForeignKey(
        User,
        related_name='created_projects',
        on_delete=models.PROTECT,
        null=True,
        blank=True,  # Null when created by Zoho webhook (no authenticated user)
    )
    activated_at              = models.DateTimeField(blank=True, null=True)  # Set when PM activates; used as due-date chain anchor
    commissioned_at           = models.DateField(null=True, blank=True)  # Set when project status changes to Commissioned
    cascade_scheduling        = models.BooleanField(
        default=False,
        help_text="When True, task due dates chain automatically. Cannot be reverted once enabled.",
    )
    is_deleted                = models.BooleanField(default=False)
    deleted_at                = models.DateTimeField(null=True, blank=True)
    # Seed / walkthrough / pilot data. Set by `flag_test_projects` or the Django admin, never
    # inferred from a project_id prefix in code (decision D4) — a prefix rule silently
    # misfiles the next real tender whose code happens to match. Only the CEO dashboard
    # reads it today (_ceo_context_filter, tender_sites_qs); nothing else hides these rows.
    is_test                   = models.BooleanField(
        default=False, db_index=True,
        help_text="Test or demo data. Hidden from the CEO dashboard.",
    )

    # SCHED-2 ruling a (as amended). A site the per-capacity table does not fit (UKRU001:
    # one 900 kWp site split over 11 locations) is left to its PM entirely. The scheduler
    # returns 'excluded', writes nothing, and clears the system dates it set before the
    # flag was ticked, so no stale auto date is left looking planned. Django admin only;
    # never set by a migration.
    exclude_from_auto_schedule = models.BooleanField(default=False)  # True = no auto dates on this site; existing system dates are cleared

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.project_id} - {self.customer_name}"

    def get_current_phase(self):
        """The current phase's NAME, or None. Works with prefetched data.

        A delegate since prompt B21 (R-21). The rule — first phase holding a
        not-Done HUMAN-OWNED task, mirrors excluded — lives in exactly one
        place, `utils.current_phase()`, which this and the three dashboards all
        call. Do not reimplement it here; that is the defect B21 closed.

        Returns the name rather than the phase because two templates print this
        method's result directly (`admin/projects_list.html`,
        `projects/project_list.html`) and a ProjectPhase renders as
        "HSP-0001 — Design". Callers wanting the object call the helper.
        """
        from .utils import current_phase
        phase = current_phase(self)
        return phase.phase_name if phase else None

    def _validate_program_link(self):
        """Enforce the Program-linkage invariants at save time (spec §4 edge cases).

        No-op for the vast majority of rows (program is null). When a site IS linked
        to a Program, two rules hold unconditionally, at EVERY save path (form, view,
        webhook, shell), because they live here rather than on any one form:
          • Residential projects may NEVER belong to a Program.
          • A site's project_type must equal its Program's program_type
            (no CAPEX site under an OPEX Program, or vice-versa).
        Raises ValidationError so callers surface a clear message, never an
        IntegrityError. `project_type` is validated, not `program.program_type`,
        against the reused OPEX/CAPEX vocabulary they share.
        """
        if self.program_id is None:
            return
        from django.core.exceptions import ValidationError
        if self.project_type == 'Residential':
            raise ValidationError('Residential projects cannot be linked to a Program.')
        program_type = self.program.program_type
        if self.project_type != program_type:
            raise ValidationError(
                f'Type mismatch: a {self.project_type} site cannot belong to a '
                f'{program_type} Program.'
            )

    def save(self, *args, **kwargs):
        # Program-link invariants run on every save (cheap; short-circuits when program is null)
        self._validate_program_link()
        # Generate project_id only on first save; subsequent saves skip ID generation.
        # NOTE: OPEX sites created under a Program set project_id EXPLICITLY before
        # save() (Program-scoped creation path), so they skip this generator entirely.
        if not self.project_id:
            # import inside method to avoid circular import at module level
            from django.db import transaction
            from .utils import generate_project_id
            with transaction.atomic():
                self.project_id = generate_project_id(self.project_type)
                super().save(*args, **kwargs)
        else:
            super().save(*args, **kwargs)


class Program(models.Model):
    """Parent record grouping multiple sites under one OPEX tender or one multi-site
    CAPEX contract. Each child site remains an ordinary Project (via Project.program)
    running its own independent survey→design→BOQ→execution lifecycle — this model
    only groups and reports; it owns no per-site workflow.

    Forward-only: introduced for newly awarded tenders / signed contracts. Existing
    projects are never backfilled (they stay program=null). Soft-deleted the same way
    as Project (is_deleted + deleted_at), with NO custom manager, so uniqueness checks
    that must include soft-deleted rows keep working (see the OPEX creation path)."""

    # Reuses Project's project_type vocabulary, restricted to OPEX/CAPEX — same casing,
    # same values (Residential never has a Program). This is what the type-match check
    # in Project._validate_program_link compares against directly.
    PROGRAM_TYPE_CHOICES = [
        ('OPEX',  'RESCO'),
        ('CAPEX', 'CAPEX'),
    ]
    # Match Project.STATUS_CHOICES exactly (same title-case, same semantic role).
    STATUS_CHOICES = Project.STATUS_CHOICES

    program_type             = models.CharField(max_length=20, choices=PROGRAM_TYPE_CHOICES)
    name                     = models.CharField(max_length=200)      # e.g. "IPGCL Delhi Tender"
    client_name              = models.CharField(max_length=200)      # Govt subsidiary (OPEX) or commercial client (CAPEX)
    status                   = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Draft')

    # OPEX only, required — the human-entered short code (e.g. IPGCL26) used to compose
    # each site's globally-unique project_id. Globally unique across ALL Programs
    # (incl. soft-deleted) — enforced by explicit, soft-delete-aware validation at the
    # entry form, NOT a DB unique constraint (a partial "unique when non-blank" index
    # can't be expressed cleanly and would raise a raw IntegrityError). Blank for CAPEX.
    short_tender_code        = models.CharField(max_length=20, blank=True, default='')

    # Generic — both OPEX and CAPEX. Storage/comparison targets only, no automation.
    total_capacity           = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text='Total planned capacity in MW (storage only).',
    )
    expected_completion_date = models.DateField(null=True, blank=True)
    planned_site_count       = models.PositiveIntegerField(
        null=True, blank=True,
        help_text='Target site count from the tender/contract. Informational ONLY — '
                  'never enforced as a cap. The live actual count comes from the rollup.',
    )

    # OPEX-specific (nullable; populate only when program_type == 'OPEX').
    tender_reference_number  = models.CharField(max_length=100, blank=True, default='')
    bid_value                = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    award_date               = models.DateField(null=True, blank=True)
    ppa_reference            = models.CharField(max_length=100, blank=True, default='')
    ppa_signed_date          = models.DateField(null=True, blank=True)
    ppa_per_unit_rate        = models.DecimalField(max_digits=10, decimal_places=4, null=True, blank=True)
    ppa_escalation_percentage = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    ppa_escalation_frequency = models.CharField(max_length=50, blank=True, default='')
    # ^ PPA fields are STORAGE ONLY. No escalation calculation is performed anywhere —
    #   that ownership (PMS vs external billing) is a deferred Finance decision.

    # CAPEX-specific placeholders (nullable; storage only). Full financing/loan design
    # AND logic are deferred entirely to the future CAPEX workflow spec.
    financing_partner_name    = models.CharField(max_length=200, blank=True, default='')
    financing_assistance_type = models.CharField(max_length=100, blank=True, default='')

    # SNAP-3a: whether the 8 PM snapshot (projects/snapshot.py) draws this tender. On by
    # default, so every tender is in unless an Admin switches it off on the edit form
    # (K1, K2); no other page reads it (K4).
    in_daily_snapshot        = models.BooleanField(default=True)

    created_at               = models.DateTimeField(auto_now_add=True)
    updated_at               = models.DateTimeField(auto_now=True)
    created_by               = models.ForeignKey(
        User, related_name='created_programs', on_delete=models.PROTECT, null=True, blank=True,
    )
    is_deleted               = models.BooleanField(default=False)
    deleted_at               = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        label = self.tender_reference_number if self.program_type == 'OPEX' else self.name
        return f"{label or self.name} ({self.program_type})"

    @property
    def reference_display(self):
        """Human-facing identifier: OPEX shows its tender reference number; CAPEX has
        no formal reference number and shows its name. There is no auto-generated
        program_id by design."""
        if self.program_type == 'OPEX' and self.tender_reference_number:
            return self.tender_reference_number
        return self.name


# ---------------------------------------------------------------------------
# Program rollup — COMPUTE-LIVE only (spec §4: "do not denormalize a counter that
# can silently drift"). Stage = Project.status (the one status vocabulary already on
# every site); grouped in a single query per Program, soft-deleted sites excluded.
# ---------------------------------------------------------------------------

def program_rollup_annotations():
    """Aggregate-queryset annotations for the Program LIST view (avoids N+1 across
    programs — one query annotates every program's live site counts). Yields
    `site_total` plus one `site_<status>` count per Project status. Mirror of
    get_program_rollup so list and detail never disagree."""
    from django.db.models import Count, Q
    anno = {
        'site_total': Count('sites', filter=Q(sites__is_deleted=False), distinct=True),
    }
    for status, _ in Project.STATUS_CHOICES:
        key = 'site_' + status.lower().replace(' ', '_')
        anno[key] = Count(
            'sites',
            filter=Q(sites__is_deleted=False, sites__status=status),
            distinct=True,
        )
    return anno


def get_program_rollup(program):
    """Live site-count-by-stage rollup for ONE Program (detail page — single-object,
    no N+1). Returns {'total': int, 'by_status': {status: count, ...}} covering every
    Project.status value (zero-filled). Excludes soft-deleted sites, so adding,
    removing, or soft-deleting a site is reflected immediately with no stored counter."""
    from django.db.models import Count
    by_status = {status: 0 for status, _ in Project.STATUS_CHOICES}
    total = 0
    rows = (
        program.sites.filter(is_deleted=False)
        .values('status')
        .annotate(n=Count('id'))
    )
    for row in rows:
        by_status[row['status']] = row['n']
        total += row['n']
    return {'total': total, 'by_status': by_status}


class ProjectPhase(models.Model):
    """Ordered phase within a project (e.g. Design, Procurement, Installation)."""

    project     = models.ForeignKey(Project, related_name='phases', on_delete=models.CASCADE)
    phase_name  = models.CharField(max_length=100)
    phase_order = models.PositiveIntegerField()  # Ascending; lower = earlier in the project
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['phase_order']

    def __str__(self):
        return f"{self.project.project_id} — {self.phase_name}"


class Task(models.Model):
    """A single unit of work within a phase, owned by a role and tracked to completion."""

    # Role constants — mirror UserProfile.ROLE_CHOICES where relevant
    PM                  = 'PM'
    SITE_ENGINEER       = 'Site Engineer'
    FINANCE             = 'Finance'
    SCM                 = 'SCM'
    BD                  = 'BD / Sales'
    DESIGN              = 'Design'
    # Added by 1.3a for the OPEX template's "Completion Certificates (Paperwork)",
    # which the OPEX spec owns jointly between the PM and the Coordinator. Added on
    # the TASK side of a pair that already existed on the profile side — the exact
    # OPPOSITE of the Design Head mistake documented under UserProfile.ROLE_CHOICES
    # below, which put a role on UserProfile that no Task surface admitted and so
    # cost its holder every assigned_role match. 'Project Coordinator' is already a
    # UserProfile.ROLE_CHOICES value, and _PROFILE_TO_TASK_ROLE in views.py maps only
    # BD, passing every other role through unchanged — so a Coordinator's profile.role
    # already equals this string and every role-match comparison works untouched.
    #
    # KNOWN GAP, deliberately left to 1.3b: the CEO dashboard's six dept_* counter
    # blocks (views.py) have no Coordinator block, so a task with this role is counted
    # by no department. Nothing creates such a Task before 1.3c attaches the template.
    PROJECT_COORDINATOR = 'Project Coordinator'   # 19 chars — fits max_length=20

    ROLE_CHOICES = [
        (PM,                  'PM'),
        (SITE_ENGINEER,       'Site Engineer'),
        (FINANCE,             'Finance'),
        (SCM,                 'SCM'),
        (BD,                  'BD / Sales'),
        (DESIGN,              'Design'),
        (PROJECT_COORDINATOR, 'Project Coordinator'),
    ]

    NOT_STARTED = 'Not Started'
    IN_PROGRESS = 'In Progress'
    DONE        = 'Done'
    BLOCKED     = 'Blocked'

    STATUS_CHOICES = [
        (NOT_STARTED, 'Not Started'),
        (IN_PROGRESS, 'In Progress'),
        (DONE,        'Done'),
        (BLOCKED,     'Blocked'),
    ]

    # Internal = work done by Horizon team; External = depends on a third party (DISCOM, customer)
    INTERNAL = 'Internal'
    EXTERNAL = 'External'

    TYPE_CHOICES = [
        (INTERNAL, 'Internal'),
        (EXTERNAL, 'External'),
    ]

    # Who set due_date (SCHED-1). The SCHED-2 scheduler rewrites only 'system' dates;
    # a 'manual' date belongs to the person who typed it and is never moved by the
    # system. Written only by scheduling.set_task_due_date().
    DUE_DATE_MANUAL = 'manual'
    DUE_DATE_SYSTEM = 'system'

    DUE_DATE_SOURCE_CHOICES = [
        (DUE_DATE_MANUAL, 'Manual'),
        (DUE_DATE_SYSTEM, 'System'),
    ]

    phase                = models.ForeignKey(ProjectPhase, related_name='tasks', on_delete=models.CASCADE)
    task_name            = models.CharField(max_length=200)
    task_order           = models.PositiveIntegerField()  # Ascending within phase; drives due-date chain
    assigned_role        = models.CharField(max_length=20, choices=ROLE_CHOICES, default=PM)
    assigned_to          = models.ForeignKey(
        'UserProfile',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,  # Reassign rather than block when a user is removed
        related_name='assigned_tasks',
    )
    status               = models.CharField(max_length=20, choices=STATUS_CHOICES, default=NOT_STARTED)
    task_type            = models.CharField(max_length=10, choices=TYPE_CHOICES, default=INTERNAL)
    duration_days        = models.PositiveIntegerField(default=1)  # Calendar days used in due-date chain calculation
    due_date             = models.DateField(blank=True, null=True)
    # Null while due_date is null. A date with a null source is a row written outside
    # set_task_due_date() (the demo seed, ruling D); the scheduler treats it as
    # untouchable, exactly like 'manual'. No CHECK constraint ties the two together
    # for that reason: the seed would violate it.
    due_date_source      = models.CharField(max_length=10, choices=DUE_DATE_SOURCE_CHOICES, null=True, blank=True)
    schedule_start       = models.DateField(blank=True, null=True)  # Planned start, written only by the SCHED-2 scheduler; feeds the Gantt, never shown as a commitment
    baseline_start       = models.DateField(blank=True, null=True)  # SCHED-2e pure-plan start; written only by the scheduler, migration 0141 and rebaseline_site; frozen once Civil starts
    baseline_due         = models.DateField(blank=True, null=True)  # SCHED-2e pure-plan due ("plan:" on the overview); same three writers; due_date is the moving forecast beside it
    completed_at         = models.DateTimeField(blank=True, null=True)  # Set when status transitions to Done
    blocked_since        = models.DateTimeField(blank=True, null=True)  # Set when status transitions TO 'Blocked'; cleared on un-block so re-blocks re-age from zero
    is_payment_milestone = models.BooleanField(default=False)  # When marked Done, triggers payment_notification to Finance
    # A mirror task's status is derived from another object and NO HUMAN MAY WRITE IT.
    #
    # The refusal belongs in `_apply_task_status_change()` (R-18) — this column only
    # marks which rows it applies to. A mirror is excluded from overdue and workload
    # counts, and that exclusion SHIPPED IN PROMPT 1.3b.
    #
    # STATE OF PLAY. The counter exclusions are live: an activated OPEX site carries
    # eight is_mirror=True rows, and the human-owned counters drop them (some readers
    # include them on purpose — see apply_mirror_status()'s docstring). THE HUMAN-WRITE
    # REFUSAL IS BUILT: rung 0 of `_apply_task_status_change()` (B22) refuses every
    # human status write on a mirror, assigned or not, through both status views.
    # Assigning a mirror to a person is allowed and used — production assigns delivery
    # mirrors, and the morning task report lists them.
    #
    # What it is NOT: it is not "has a source object". COD, HOTO and As-Built are
    # mirrors with no source object in existence today, and they must still be
    # unwritable. That is why this is a boolean and not a nullable source enum — under
    # `source IS NOT NULL ⇒ read-only`, those three would be NULL and therefore writable
    # by anyone. WHICH mirror a row is comes from `template_task.code` (DESIGN,
    # DELIVERY_*, COD, AS_BUILT_DRAWINGS, HOTO): every mirror writer looks its row up by
    # that code, and no separate source column is planned.
    #
    # A trap for 1.3c's refusal test, from the A-1.3 audit: BOTH status views refuse an
    # unassigned task BEFORE `_apply_task_status_change()` runs. A mirror seeded with no
    # assignee would be refused for the wrong reason and the test would pass without
    # proving the refusal exists. Every mirror in the OPEX template carries an owning
    # ROLE for this reason; whether it also carries an assignee is 1.3c's decision.
    #
    # Indexed because 1.3b filters on it in a dozen counter querysets, and the audit
    # asked for the index now rather than as a second migration over a larger table.
    # The seventh snapshot copied from TaskTemplateTask, following the six above.
    is_mirror            = models.BooleanField(default=False, db_index=True)
    # PROVENANCE ONLY — which TaskTemplateTask this task was created from. Nothing reads
    # it back to decide behaviour, and it is null for every task added by hand. There is
    # deliberately NO label_snapshot beside it: task_name above is ALREADY a copy taken
    # at bulk_create, not a lookup, so R-8 is satisfied and a second copy of the same
    # text would only be a second thing to keep in sync. SET_NULL so retiring a template
    # version can never cascade a project's tasks away.
    template_task        = models.ForeignKey(
        'TaskTemplateTask',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='tasks',
    )
    # WHERE ON THE SITE this copy of a template task is done, when one template task is
    # split into several per-location tasks ("Module Installation — Block A"). Blank on
    # every original. Written only by task_duplicate_locations_create, which copies the
    # source's template_task so the checklist still resolves by code; the label is what
    # tells the copies apart. Not null: blank means "the whole site", not "unknown".
    location_label       = models.CharField(max_length=100, blank=True, default='')

    # TWO-STEP COMPLETION, OPEX ONLY (2.1). Six columns, one for each half of a
    # two-party handshake: the person who did the work SUBMITS it, and a second
    # person APPROVES it. Only the approval half unlocks Done, and only for an
    # OPEX, non-mirror task — see the rung in `_apply_task_status_change()`.
    #
    # WHY ON TASK AND NOT A SIDE TABLE. A task is submitted at most once at a time
    # and approved at most once, ever: reject CLEARS the submission rather than
    # appending to it, so there is no history to hold. The history that does matter
    # is already kept — every submit, approve and reject writes a StatusTransition
    # and an ActivityLog row, which is where "who rejected this three times" is
    # answered. A side table would be a second, thinner copy of that ledger.
    #
    # ALL SIX ARE NULLABLE AT THE DB LEVEL, DELIBERATELY. "Remarks are required
    # once submitted" is a rule about the ACTION, not about the row: every task in
    # the database predates this feature and has neither, and the OPEX template
    # seeds 23 more per site the same way. A CHECK constraint expressing
    # `submitted_at IS NULL OR submission_remarks <> ''` would be true of every
    # existing row and would still buy nothing, because the only writer is the
    # submit view — which refuses an empty remark before it writes anything. The
    # requirement is enforced in the view, and that is the whole of it.
    #
    # RESIDENTIAL NEVER TOUCHES THESE. They stay null for the life of a residential
    # task and no residential surface reads them; the completion path there is
    # unchanged (2.1 §6).
    submitted_by         = models.ForeignKey(
        'UserProfile',
        null=True, blank=True,
        on_delete=models.SET_NULL,  # Same reasoning as assigned_to: a departure must not delete work
        related_name='submitted_tasks',
    )
    submitted_at         = models.DateTimeField(null=True, blank=True)
    # Blank until submitted; required BY THE SUBMIT VIEW at the moment of submission.
    submission_remarks   = models.TextField(blank=True, default='')
    approved_by          = models.ForeignKey(
        'UserProfile',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='approved_tasks',
    )
    approved_at          = models.DateTimeField(null=True, blank=True)
    # Carries BOTH verdicts' text: an approval note when approved_at is set, and the
    # rejection reason when it is not. One column because a task holds one open
    # verdict at a time, and the ActivityLog line beside it names which it was.
    approval_remarks     = models.TextField(blank=True, default='')
    # True when the two signatures on this task are ONE person's, because at the
    # moment of submission the project had no approver other than the submitter
    # (permissions.task_has_independent_approver). `approved_by` then equals
    # `submitted_by` and both timestamps are the same instant, which is exactly what
    # this flag exists to make greppable: without it "PM approved their own work" and
    # "nobody else could" are the same two rows and cannot be told apart afterwards.
    #
    # A COLUMN AND NOT A DERIVATION. `submitted_by == approved_by` looks like it says
    # the same thing and does not: it is also true of any row an admin repaired by
    # hand, and it would go on being true if the approver pool later gained a member.
    # This records the state of the pool AT THE TIME, which is the fact an audit of
    # self-certified completions actually needs.
    #
    # DEFAULT False AND NEVER NULL: every task predating this feature was completed
    # under a rule that had no such path, so False is the true answer for all of them
    # rather than a stand-in for "unknown".
    approval_self_certified = models.BooleanField(default=False)

    # NOT APPLICABLE — four columns BESIDE the status, never inside it.
    #
    # WHY A FLAG AND NOT A FIFTH `STATUS_CHOICES` VALUE, which is the obvious shape
    # and the wrong one. This is the same question 2.1 answered for "submitted", and
    # it is answered the same way for the same reasons — see `submitted_at` above and
    # `task_submit_for_approval()`'s docstring, which costs the alternative out.
    # A fifth status would have been absorbed as OPEN WORK by nine readers that ask
    # "not Done" rather than naming the statuses they mean (the overdue counts on four
    # dashboards, `current_phase()`, the EOD digest, `ext_pending`), rendered as the
    # literal word "Not Started" through the bare `{% else %}` ending three badge
    # chains, appeared in every status dropdown on every project type the moment it
    # was added, and had no `VALID_TRANSITIONS` key — which would have frozen the task
    # permanently, because `VALID_TRANSITIONS.get(status, set())` refuses everything
    # for an unknown from-state. `DailyReportInvariantTests` exists to fail if anyone
    # folds a state into the status vocabulary; this does not.
    #
    # THE STATUS IS UNTOUCHED AND KEEPS ITS STORED VALUE. An N/A task is still Not
    # Started or In Progress underneath, which is what makes un-marking a one-field
    # write with nothing to reconstruct. Only the presentation layer substitutes the
    # word, and only the metrics drop the row.
    #
    # N/A LEAVES BOTH HALVES OF EVERY RATIO. It is not "done" and it is not
    # "outstanding" — it is work that turned out not to be in scope, so a phase of
    # 8 Done and 2 N/A reads 100%, not 80%. That is the one rule that makes this
    # different from `is_mirror`, which stays IN the progress denominator precisely
    # because an undelivered consignment IS outstanding work (R-20's PROGRESS half).
    # The two flags are both "drop from metrics" and they drop from DIFFERENT metrics;
    # do not merge them into one predicate.
    #
    # REVERSIBLE, AND THE REASON IS APPEND-ONLY. Un-marking requires its own reason
    # and appends it to this column with a timestamp rather than overwriting, so the
    # column reads as the history of the decision rather than only its current state.
    # `not_applicable_marked_by` / `_at` name the LAST person to touch the flag in
    # either direction; the full sequence is in ActivityLog under the two dedicated
    # action codes.
    #
    # NULLABLE / BLANK AT THE DB LEVEL for the reason the six above are: every task
    # in the database predates this feature, and "a reason is required" is a rule
    # about the ACTION. `task_set_not_applicable()` is the only writer and refuses an
    # empty reason in both directions before writing anything.
    is_not_applicable          = models.BooleanField(default=False, db_index=True)
    not_applicable_reason      = models.TextField(blank=True, default='')
    not_applicable_marked_by   = models.ForeignKey(
        'UserProfile',
        null=True, blank=True,
        on_delete=models.SET_NULL,  # Same reasoning as assigned_to: a departure must not delete work
        related_name='not_applicable_tasks',
    )
    not_applicable_marked_at   = models.DateTimeField(null=True, blank=True)

    created_at           = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['task_order']

    def __str__(self):
        return self.task_name

    @property
    def is_awaiting_approval(self):
        """True while a submission is outstanding: submitted and not yet approved.

        Read by the task-detail screen to decide which of the three buttons to
        offer. It is NOT an authority check and NOT the Done gate — the gate is
        `approved_at`, asked directly in `_apply_task_status_change()`, because a
        derived property in the refusal ladder would be one more place the rule
        could be read from and therefore one more place it could drift.
        """
        return self.submitted_at is not None and self.approved_at is None

    @property
    def active_attachment_count(self):
        # Silently returns 0 if attachments relation does not exist yet (e.g. during migration)
        try:
            return self.attachments.filter(is_deleted=False).count()
        except Exception:
            return 0


class Milestone(models.Model):
    """Legacy milestone model — superseded by PaymentMilestone. Kept for schema compatibility."""

    STATUS_CHOICES = [
        ('pending',     'Pending'),
        ('in_progress', 'In Progress'),
        ('completed',   'Completed'),
        ('delayed',     'Delayed'),
    ]

    project        = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='old_milestones')  # related_name='old_milestones' avoids clash with PaymentMilestone
    title          = models.CharField(max_length=200)
    description    = models.TextField(blank=True)
    due_date       = models.DateField(null=True, blank=True)
    completed_date = models.DateField(null=True, blank=True)
    status         = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    assigned_to    = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    order          = models.IntegerField(default=0)

    class Meta:
        ordering = ['order', 'due_date']

    def __str__(self):
        return f"{self.project.project_id} — {self.title}"


class ProjectDocument(models.Model):
    """File (document or photo) attached to a project. Stored in Supabase; soft-deleted here."""

    DOCUMENT = 'Document'
    PHOTO    = 'Photo'
    FILE_TYPE_CHOICES = [(DOCUMENT, 'Document'), (PHOTO, 'Photo')]

    project      = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='documents')
    uploaded_by  = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='project_documents',
    )
    file_name    = models.CharField(max_length=255)
    file_url     = models.URLField(max_length=1000)  # Public Supabase URL for direct browser access
    supabase_path = models.CharField(max_length=500)  # Path within the Supabase bucket; used for deletion
    thumb_path   = models.CharField(max_length=500, blank=True, default='')  # STOR-P2a: 320 px JPEG thumbnail in the same bucket, drawn in tiles only; '' = none, draw the original
    file_type    = models.CharField(max_length=20, choices=FILE_TYPE_CHOICES)
    file_size_kb = models.PositiveIntegerField(default=0)
    uploaded_at  = models.DateTimeField(auto_now_add=True)
    is_deleted   = models.BooleanField(default=False)  # Soft delete — purge_deleted_files command hard-deletes after FILE_RETENTION_DAYS
    deleted_at   = models.DateTimeField(null=True, blank=True)
    deleted_by   = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='deleted_project_documents',
    )

    class Meta:
        ordering = ['-uploaded_at']

    def __str__(self):
        return f"{self.project.project_id} — {self.file_name}"


class DueDateChangeLog(models.Model):
    """Audit trail entry written every time a task's due_date changes."""

    task       = models.ForeignKey('Task', on_delete=models.CASCADE, related_name='due_date_changes')
    old_date   = models.DateField(null=True, blank=True)
    new_date   = models.DateField(null=True, blank=True)
    changed_by = models.ForeignKey('UserProfile', on_delete=models.SET_NULL, null=True)
    changed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-changed_at']

    def __str__(self):
        return f"{self.task.task_name}: {self.old_date} → {self.new_date}"


class ProjectFieldEditLog(models.Model):
    """Audit trail for post-activation edits to a project's business fields.

    One row is written per CHANGED field each time a PM/Coordinator edits a
    non-Draft (Activated+) project's capacity, contract value, or target
    commissioning date via the post-activation field-edit endpoint. No-op edits
    (new == old) are skipped by the view, so this table records real changes only.

    Values are stored as text so a single log uniformly diffs decimals and dates.
    Mirrors DueDateChangeLog: actor -> UserProfile, on_delete=SET_NULL,
    auto_now_add timestamp, newest-first ordering.
    """

    # RENAMED with the model field (migration 0084). These strings are NOT labels — the
    # view getattr()s Project by them, so 'capacity_kw' here after the rename would raise
    # AttributeError on every edit. The value moves with the field, always.
    #
    # Rows written before the rename keep field_name='capacity_kw'. That value is no longer
    # in FIELD_CHOICES, so get_field_name_display() returns it raw — harmless, because
    # nothing renders this log to any screen (it is read by the writer and by tests only).
    # No RunPython rewrites those rows: they record what the field was called when the edit
    # happened, which is what an audit trail is for.
    DC_CAPACITY_KW            = 'dc_capacity_kw'
    CONTRACT_VALUE            = 'contract_value'
    TARGET_COMMISSIONING_DATE = 'target_commissioning_date'
    # Field names deliberately match Project field names so the view can getattr()
    # old/new values by iterating these choices.
    FIELD_CHOICES = [
        (DC_CAPACITY_KW,            'DC Capacity (kWp)'),
        (CONTRACT_VALUE,            'Contract Value'),
        (TARGET_COMMISSIONING_DATE, 'Target Commissioning Date'),
    ]

    project    = models.ForeignKey('Project', on_delete=models.CASCADE, related_name='field_edit_logs')
    field_name = models.CharField(max_length=32, choices=FIELD_CHOICES)
    old_value  = models.TextField(blank=True, default='')  # text for uniform diffing across types
    new_value  = models.TextField(blank=True, default='')
    edited_by  = models.ForeignKey('UserProfile', on_delete=models.SET_NULL, null=True)
    edited_at  = models.DateTimeField(auto_now_add=True)
    reason     = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-edited_at']

    def __str__(self):
        return f"{self.project.project_id} {self.field_name}: {self.old_value} → {self.new_value}"


class UserProfile(models.Model):
    """Extends Django's User with a role and phone number. One profile per user."""

    ROLE_CHOICES = [
        ('Admin',               'Admin'),
        ('System Admin',        'System Admin'),
        ('PM',                  'PM'),
        ('Project Coordinator', 'Project Coordinator'),
        ('Site Engineer',       'Site Engineer'),
        ('Design',        'Design'),
        # 'Design Head' WAS HERE (added Part 1, migration 0048) AND WAS DELIBERATELY
        # REMOVED (Part 6.5b, migration 0053). Do not add it back without reading
        # DESIGN_HEAD_ROLE_MIGRATION_AUDIT.md first.
        #
        # It was never held by any user on either database, but it was assignable from
        # five Admin surfaces, and assigning it broke an account in ways that named no
        # cause: no @role_required decorator admits it, so the Design dashboard 302s
        # away; it matches no Task.assigned_role, so the holder cannot change a task's
        # status, its due date, or tick a checklist item; user_can_edit_project_boq()
        # refuses it, so BOQ authorship is lost; six `role='Design'` querysets stop
        # offering the user as a designer; and _SA_EDITABLE_ROLE_CHOICES omits it, so a
        # System Admin cannot even edit that user's phone number afterwards.
        #
        # DESIGN HEAD AUTHORITY REMAINS `is_design_head` (below), which is what all
        # eighteen design-module views actually gate on. The role would have added a
        # SECOND authority mechanism beside a working one, not replaced it.
        #
        # The role-string branches in permissions.user_can_view_project() and
        # user_can_view_project_boq() are deliberately LEFT IN PLACE — they are harmless,
        # and a future phase may reintroduce the role on purpose.
        ('Finance',       'Finance'),
        ('SCM',           'SCM'),
        ('CEO',           'CEO'),
        ('BD',            'BD'),
    ]

    user                    = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    role                    = models.CharField(max_length=20, choices=ROLE_CHOICES, blank=True)
    phone_number            = models.CharField(max_length=10, blank=True)
    is_active               = models.BooleanField(default=True)  # Soft deactivation — keeps history without deleting the user
    is_design_head          = models.BooleanField(default=False)  # Grants Design-task reassignment via task_assign_design_head, independent of role
    # PART 9 — the FIRST of the two design review gates. A FLAG, NOT A ROLE, for exactly
    # the reasons the 6.5a audit established for `is_design_head` above: a new
    # ROLE_CHOICES value costs its holder every Task.assigned_role match, BOQ write, the
    # System Admin edit path, and portfolio-wide task visibility. This sits on a
    # role='Design' user and costs none of that.
    #
    # HOLDING BOTH FLAGS IS ALLOWED BUT DOES NOT LET ONE PERSON CLEAR A SITE: settled
    # decision 2 refuses the second verdict on the same artifact from the same person, so
    # a dual-flag holder may record either gate's verdict and never both. Enforced in
    # design_views, not here — a flag says what you may be, not what you may do next.
    is_design_qc            = models.BooleanField(default=False)
    # Names a deputy who may act for the Design Head during absence. STORAGE ONLY in this
    # session — nothing reads this field yet; the acting-for rules are Part 4. Self-FK so
    # the deputy is itself a UserProfile; SET_NULL so deactivating the deputy's profile
    # never deletes the Design Head's own row.
    design_head_deputy      = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='deputy_for',
    )

    # EXECUTION CAPABILITY FLAGS (R-15, §4 "New capabilities in this module")
    # — BOOLEANS, NOT ROLE_CHOICES VALUES.
    #
    # READ THIS BEFORE "FIXING" IT BY ADDING A ROLE STRING. That has been tried. Part 1
    # added 'Design Head' to ROLE_CHOICES (migration 0048) and Part 6.5b took it back out
    # (migration 0053); the comment on ROLE_CHOICES above enumerates what it cost. The
    # load-bearing part is `Task.assigned_role`, which is matched against `role` as a
    # plain string — a holder of a NEW role string matches no template task and therefore
    # cannot change a task's status, move its due date, or tick a checklist item. Every
    # @role_required decorator, every `role='...'` queryset and _SA_EDITABLE_ROLE_CHOICES
    # would need widening alongside it, and missing one of them fails silently rather than
    # loudly.
    #
    # QA/QC, HSE clearance and warehouse keeping are things a person may do IN ADDITION
    # to their role, not instead of it. The site engineer who also holds the HSE clearance
    # is still a site engineer and must keep every task his role gives him. A boolean
    # beside the role says exactly that and costs none of the above.
    #
    # EACH FLAG IS READ ONLY BY THE CONSUMER THAT ARRIVED WITH IT (R-12), and one has
    # not arrived yet:
    #   is_qaqc             — read by permissions.user_can_approve_task() and
    #                         task_has_independent_approver() (2.1/2.3 two-step approval).
    #   is_warehouse_keeper — read by StockLocationForm (who may be named keeper) and the
    #                         stock-locations screen.
    #   is_hse              — NOT READ ANYWHERE YET; its consumer is the HSE clearance.
    # is_qaqc and is_warehouse_keeper are set on the Admin Panel's user edit screen
    # (AdminUserEditForm / admin_user_edit); is_hse only from the shell or Django admin.
    # On its own a capability flag grants NOTHING: it changes no role, and each reader
    # pairs it with its own further terms (project visibility, the keeper link).
    is_qaqc                 = models.BooleanField(default=False)  # May record a QA/QC verdict on a site's work, and raise a punch point against it
    is_hse                  = models.BooleanField(default=False)  # May grant a site its HSE mobilisation clearance, without which execution may not start
    is_warehouse_keeper     = models.BooleanField(default=False)  # Runs a StockLocation — receives, holds and issues the material in it; see StockLocation.keeper
    # O1 — may approve, hold or reject a vendor PaymentRequest before Finance pays it. A
    # FLAG, NOT A ROLE, for the reasons the 6.5a audit established for `is_design_head`
    # and the block above repeats: approving payments is something a person does IN
    # ADDITION to their role (a PM, the CEO, a Finance lead), and a new ROLE_CHOICES value
    # would cost its holder every Task.assigned_role match and role-gated queryset.
    #
    # CONSUMED SINCE O4, which is when its predicates arrived (R-12): permissions.py's
    # user_is_payment_approver() reads it, and the four user_can_*_payment helpers add
    # the per-request terms. Set from the Admin Panel's user edit screen ("Payment
    # approver"); the System Admin's own edit screen does not carry it, exactly as it
    # does not carry `is_qaqc` or `is_warehouse_keeper`.
    #
    # ON ITS OWN IT STILL GRANTS NOTHING, and in particular it does not let its holder
    # approve a request THEY raised — every approver predicate refuses the requester.
    is_payment_approver     = models.BooleanField(default=False)
    # FIN-H-B1 (rulings H10, H12) — marks a Finance user as a Finance Head. A FLAG, NOT A
    # ROLE, for the same 6.5a reasons as every flag above: a new ROLE_CHOICES value would
    # cost the holder every 'Finance' role gate. SEVERAL HOLDERS ARE ALLOWED. Set by the
    # Admin only (Admin Panel user edit + Django admin), never the System Admin screen.
    #
    # FINANCE ROLE ONLY, and the role is re-checked on every read: the Admin form refuses
    # the tick on a non-Finance user, but the Departments screens can change a role
    # without clearing flags, so permissions.user_is_finance_head() ignores a flag left
    # on a non-Finance profile rather than trusting it.
    #
    # SEPARATE FROM is_payment_approver: neither flag implies the other, and no code reads
    # one to decide the other.
    is_finance_head         = models.BooleanField(
        default=False,
        help_text='Finance Head: sees the Finance Head dashboard. Finance role only. '
                  'Does not grant payment approval.',
    )
    # OM-R-B1 (RR-4) — the O&M head's capability flag. A FLAG, NOT A ROLE, for the same
    # 6.5a reasons as every flag above: the holder (Sayan, a PM) keeps every PM role gate.
    # Set by the Admin only (Admin Panel user edit + Django admin), never the System Admin
    # screen. PM AND PROJECT COORDINATOR ONLY (OM_HOLDER_ROLES), re-checked on every read:
    # the Admin form refuses the tick on any other role, and permissions.user_is_om()
    # ignores a flag left on after a role change.
    #
    # ON ITS OWN IT GRANTS NOTHING (the rule above): permissions.py pairs it with a
    # view-only grant on Residential O&M candidate sites and the O&M screens. It never
    # opens an execution work gate — user_works_on_site() stays False through it (CL-G).
    is_om                   = models.BooleanField(
        default=False,
        help_text='O&M: sees handed-over and commissioned Residential sites and records '
                  'handovers. PM or Project Coordinator only.',
    )

    email_notifications     = models.BooleanField(default=True)
    whatsapp_notifications  = models.BooleanField(default=True)
    created_at              = models.DateTimeField(auto_now_add=True)
    created_by              = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_users',
    )

    def __str__(self):
        return f"{self.user.username} ({self.role})"


class VendorCategory(models.Model):
    """Lookup table for vendor categories (e.g. Solar Modules, Inverter, Structure).

    VND-2: a category may sit under another, ONE LEVEL deep. The 14 BOS sub-categories
    (DC Cable, Conduit, ...) sit under "BOS" and are spelt as in Design's RESCO catalogue.
    """

    name   = models.CharField(max_length=50, unique=True)
    parent = models.ForeignKey(
        'self', on_delete=models.PROTECT, null=True, blank=True, related_name='children',
    )  # The category this one is part of; null for a main category. PROTECT: "BOS" can't go while its 14 exist

    class Meta:
        ordering = ['name']
        verbose_name_plural = 'Vendor Categories'

    def __str__(self):
        return self.name

    def clean(self):
        """One level only: the vendor lookups roll a sub-category up exactly once, so a
        third level would be left out of its main category without any error."""
        super().clean()
        if self.parent is None:
            return
        if self.pk is not None and self.parent_id == self.pk:
            raise ValidationError({'parent': 'A category cannot be under itself.'})
        if self.parent.parent_id is not None:
            raise ValidationError({'parent': f'{self.parent.name} is itself a sub-category.'})
        if self.pk is not None and self.children.exists():
            raise ValidationError({'parent': f'{self.name} has sub-categories of its own.'})

    @classmethod
    def in_groups(cls):
        """Every category in the order the screens show them: main categories by name, each
        followed by its own sub-categories by name."""
        return cls.objects.order_by(
            Coalesce('parent__name', 'name'),
            models.F('parent').asc(nulls_first=True),
            'name',
        )


# What a vendor is to Horizon (D-A14). It filters ONE choice only — the vendor a contractor
# bill may name (D-A38); purchases, orders and material approvals offer every vendor
# whatever its kind. Every vendor that existed before contractor bills is a supplier.
VENDOR_KIND_SUPPLIER   = 'supplier'
VENDOR_KIND_CONTRACTOR = 'contractor'
VENDOR_KIND_BOTH       = 'both'

VENDOR_KIND_CHOICES = [
    (VENDOR_KIND_SUPPLIER,   'Supplier'),
    (VENDOR_KIND_CONTRACTOR, 'Contractor'),
    (VENDOR_KIND_BOTH,       'Supplier and contractor'),
]
# The kinds a contractor bill may name.
VENDOR_BILLABLE_KINDS = frozenset({VENDOR_KIND_CONTRACTOR, VENDOR_KIND_BOTH})


class Vendor(models.Model):
    """Supplier / vendor in the master list. Used as make preferences in BOQ items."""

    name           = models.CharField(max_length=200)
    contact_person = models.CharField(max_length=100)
    phone          = models.CharField(max_length=15)
    email          = models.EmailField(null=True, blank=True)
    gst_number     = models.CharField(max_length=15, null=True, blank=True)
    msme_status    = models.BooleanField(default=False)
    msme_number    = models.CharField(max_length=50, null=True, blank=True)
    address        = models.TextField(null=True, blank=True)
    categories     = models.ManyToManyField(VendorCategory, related_name='vendors')
    is_active      = models.BooleanField(default=True)  # Inactive vendors hidden from BOQ dropdowns but kept for history
    kind           = models.CharField(max_length=20, choices=VENDOR_KIND_CHOICES,
                                      default=VENDOR_KIND_SUPPLIER)  # Supplier / contractor / both — decides only whether a contractor bill may name this vendor (D-A38)
    created_by     = models.ForeignKey(
        'UserProfile',
        on_delete=models.SET_NULL,
        null=True,
    )
    created_at     = models.DateTimeField(auto_now_add=True)
    updated_at     = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_active', 'name']  # Active vendors surface first in lists
        constraints = [
            # Choices are a form's business; the database never sees them. The contractor
            # bill's vendor rule reads this column, so a value outside the three must not
            # get in by a shell or a bulk script.
            models.CheckConstraint(
                condition=models.Q(kind__in=[value for value, _ in VENDOR_KIND_CHOICES]),
                name='vendor_kind_known'),
        ]

    def __str__(self):
        return self.name


class VendorBrand(models.Model):
    """
    A brand/make label supplied by a vendor, optionally scoped to one supply category.

    A vendor can have multiple brands for different categories — e.g. a single vendor
    may supply "Waaree" solar modules and "Polycab" BOS cables. These appear as
    separate entries in the BOQ Make/Preference dropdown, filtered to the item's category.

    If category is null the brand appears in all categories the vendor supplies.
    Vendors with no VendorBrand entries fall back to displaying the company name.
    """

    vendor     = models.ForeignKey(Vendor, on_delete=models.CASCADE, related_name='brands')
    make_brand = models.CharField(max_length=200)
    # Optional — scope this brand label to one supply category.
    # Null means the brand shows across every category this vendor is assigned to.
    category   = models.ForeignKey(
        VendorCategory,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='vendor_brands',
    )

    class Meta:
        ordering = ['make_brand']

    def __str__(self):
        return f"{self.make_brand} — {self.vendor.name}"


class BOQItemMaster(models.Model):
    """
    Catalogue of BOQ line items. The single source of truth for what a standard
    BOQ line *is* — BOQItem rows reference an entry here so quantities can be
    summed across sites for grouped procurement.

    BOQItem.description stays a point-in-time snapshot: editing a catalogue row
    here never rewrites BOQ rows already created from it.

    Rows are deactivated via is_active, never deleted — BOQItem.item_master is
    SET_NULL, so a delete would silently break the aggregation join.

    PART 11 SCOPES THE CATALOGUE BY PROJECT TYPE. Residential and OPEX buy different
    things: the 37 Residential rows (ITM-001..ITM-037, Part 0.5) describe a rooftop
    house system, and the 207 OPEX rows (OPX-001..OPX-207) are the design team's tender
    catalogue. ONE TABLE, scoped by `project_type` — not two tables, because everything
    downstream of a BOQ row joins on `item_master`, and a second master table would mean
    a second join in aggregate_group_boq(), the admin catalogue screen and every future
    reader of a BOQ line.

    `category` STOPS BEING DECORATIVE HERE. On the Residential side it remains a display
    grouping. On the OPEX side it groups the picker and the saved sheet, and its ORDER
    matters — it must match the source spreadsheet, which it does because category order
    is derived from `sort_order` (first row of each category wins) rather than stored.
    """

    code        = models.CharField(max_length=32, unique=True)   # Short stable identifier, e.g. ITM-001 / OPX-001
    description = models.CharField(max_length=255)
    unit        = models.CharField(max_length=20)                # Required — quantities cannot be aggregated across sites without a consistent unit
    category    = models.CharField(max_length=64, blank=True)    # Residential: display grouping. OPEX: groups the picker and the sheet (Part 11)
    # Which kind of project this catalogue row serves. Defaults to Residential so the 37
    # pre-Part-11 rows are correctly scoped by the default alone; migration 0057 also sets
    # them explicitly rather than relying on it. Reuses Project.PROJECT_TYPE_CHOICES so the
    # vocabulary cannot drift from the value that is actually compared against it.
    project_type = models.CharField(
        max_length=20,
        choices=Project.PROJECT_TYPE_CHOICES,
        default='Residential',
        db_index=True,
    )
    is_active   = models.BooleanField(default=True)
    # OPEX-ONLY IN MEANING, and enforced as such on the form rather than here. A later
    # session pre-loads flagged items onto every new OPEX BOQ and stops the designer
    # removing them; the OPEX sheet starts empty and is picked from, so "mandatory" has
    # real work to do there. On the Residential side it would be a no-op by construction —
    # get_standard_boq_items() already pre-populates EVERY active Residential row onto
    # every new Residential BOQ, so a flagged row is already present and unremovable in
    # the only sense that path has. BOQItemMasterForm.clean() refuses the combination so
    # the 37 Residential rows do not carry a column that means nothing on their side.
    #
    # INERT AS OF THIS COMMIT. Nothing reads it but the two catalogue list templates.
    is_mandatory = models.BooleanField(default=False)
    # DW-5 (DW-R11, M2). A site's modules are one catalogue item per wattage. `is_module`
    # marks those items; the Head's catalogue form adds each one to the "all modules" formula
    # group (MODULE_GROUP_NAME), which is what the rules and the minimum-content test read.
    # Set by the Head's form and by apply_dw5_modules only; the Admin screen does not offer it.
    is_module   = models.BooleanField(default=False)                 # DW-5: a solar PV module item (OPX-001 and one item per wattage)
    module_wp   = models.PositiveIntegerField(null=True, blank=True)  # DW-5: the module's wattage in Wp; null = not recorded (OPX-001, retired)
    sort_order  = models.PositiveIntegerField(default=0)         # The item's position: every BOQ screen orders lines by it, read live (DW-4); also copied to BOQItem.serial_no when a line is made
    created_at  = models.DateTimeField(auto_now_add=True)
    updated_at  = models.DateTimeField(auto_now=True)

    class Meta:
        # DELIBERATELY UNCHANGED by Part 11. `sort_order` now repeats across types (both
        # ITM and OPX start at 1), so the unfiltered default ordering interleaves them —
        # which is fine, because every functional query filters by project_type first and
        # the one screen that does not (the admin catalogue) orders explicitly. Adding
        # project_type here would silently reorder aggregate_group_boq()'s output.
        ordering = ['sort_order', 'code']
        constraints = [
            # DW-5: a recorded wattage is a real one. Null stays allowed: OPX-001's lines
            # predate wattages and are shown as "Wattage not recorded".
            models.CheckConstraint(
                condition=models.Q(module_wp__isnull=True) | models.Q(module_wp__gt=0),
                name='boqitemmaster_module_wp_positive'),
        ]

    def __str__(self):
        return f"{self.code} — {self.description}"


def get_standard_boq_items():
    """
    Return the standard BOQ template for a Residential solar project, read from
    the BOQItemMaster catalogue (active rows, in sort_order).
    Used when auto-creating a BOQ for Design users; serial numbers must stay stable
    — serial_no comes from the catalogue's sort_order, not from row position, so
    deactivating an entry does not renumber the rest.

    Raises RuntimeError on an empty catalogue rather than falling back to a literal
    list: a silent fallback would hide a migration that never ran.

    PART 11 ADDED THE `project_type` TERM AND NOTHING ELSE. Name, signature and return
    shape are unchanged, and so is every value it returns: the 37 rows this has always
    produced are precisely the rows migration 0057 stamps 'Residential'. The filter is
    now required rather than merely correct — without it this would hand a Residential
    project the 207 OPEX tender items as well. OPEX has its own entry screen and reads
    the catalogue through get_opex_boq_catalogue().
    """
    rows = list(
        BOQItemMaster.objects
        .filter(is_active=True, project_type='Residential')
        .order_by('sort_order', 'code')
        .values('sort_order', 'category', 'description', 'unit')
    )
    if not rows:
        raise RuntimeError(
            'BOQItemMaster catalogue is empty — the standard BOQ template cannot be '
            'built. Run migrations (projects.0047) to populate it.'
        )
    return [
        {
            'serial_no':   r['sort_order'],
            'category':    r['category'],
            'description': r['description'],
            'uom':         r['unit'],
        }
        for r in rows
    ]


def get_opex_boq_catalogue():
    """The active OPEX catalogue, in spreadsheet order — what the Part 11 picker offers.

    Returns model instances, not dicts, because the picker needs the pk: a chosen row is
    recorded as BOQItem.item_master, which is the join Part 6 aggregation runs on. That is
    the whole reason the picker writes catalogue rows rather than free text.

    NO PRE-POPULATION. Unlike get_standard_boq_items(), nothing calls this to seed a BOQ.
    At 207 items a designer would scroll past ~160 irrelevant rows on every one of
    potentially 200 sites, so the sheet starts empty and they add what the site uses.

    Returns [] on an empty catalogue rather than raising, unlike its Residential
    counterpart: an empty picker renders as "nothing to add", which is a legible screen,
    whereas the Residential path would silently create a BOQ with no rows at all.

    B-3: THE CONFIGURED-ACCB ROW (OPX-273) IS LEFT OUT. A line on that code is only ever
    written by the ACCB section, together with its ACCBConfig; offering it here would let
    the picker, the spreadsheet upload or a reviewer's add_line create a bare ACCB line with
    no configuration behind it. Every one of those paths validates against this list, so
    leaving the row out here closes all three at once.
    """
    return list(
        BOQItemMaster.objects
        .filter(is_active=True, project_type='OPEX')
        .exclude(code=ACCB_CONFIGURED_CODE)
        .order_by('sort_order', 'code')
    )


def get_opex_mandatory_items():
    """The active OPEX catalogue rows the item head has flagged mandatory.

    THE ONE PLACE "WHICH ITEMS ARE MANDATORY" IS COMPUTED, and every consumer calls it:
    the picker's GET composes these into the sheet for display, its POST unions them into
    the chosen set so they survive a save that omits them, design_boq_complete() refuses a
    sheet that leaves one without a quantity, and the Part 9 review panel marks them for
    the reviewer. Four callers, one definition — two places deriving this set is precisely
    how the displayed sheet and the saved sheet would drift apart.

    THE is_active TERM IS REQUIRED, NOT COSMETIC. An inactive master's pk is not in the
    picker's `catalogue_by_id`, so an unscoped set would be re-added by the POST union and
    then dropped again by the NEXT save, whose `chosen` filter tests exactly that
    membership — the row would flicker in and out of the sheet on alternate saves, and
    nothing would report it. It would also make the BOQ permanently uncompletable, because
    the completion guard could never be satisfied by an item the picker refuses to offer.
    BOQItemMasterForm and both toggle handlers refuse the mandatory+inactive combination so
    the state cannot be reached through the UI; this term is the structural backstop for
    data that arrives some other way.

    Returns model instances, like get_opex_boq_catalogue() and for the same reason: callers
    need the pk to match BOQItem.item_master, and the code and description to name the item
    in a message.

    Returns [] when nothing is flagged, which is the state this shipped in — the whole
    feature is inert until the item head marks his first row.
    """
    return list(
        BOQItemMaster.objects
        .filter(is_active=True, project_type='OPEX', is_mandatory=True)
        .order_by('sort_order', 'code')
    )


# ---------------------------------------------------------------------------
# DW-1 (ruling DW-R5) — the minimum an OPEX BOQ must carry
# ---------------------------------------------------------------------------
#
# Since design groups (B-5) the PMS BOQ is what SCM orders from, and a module-only BOQ was
# being marked complete and released (DW-0: 30 MPUVL sites, and 1613 on production). Two
# readers use the rule below: design_boq_complete() refuses a BOQ that fails it (DW-1a),
# and the design-group screen and Excel warn about each counted site that fails it (DW-1b).
# THE RULE LIVES ONLY HERE, so it can be extended by editing BOQ_MINIMUM_CONTENT.
#
# OPEX ONLY. The groups are the B-2c OPEX formula groups, and both callers are OPEX-only
# (design_boq_complete through _opex_site, design groups through their OPEX-only picker).

#: One entry per test: (gap key, the formula groups any of whose items satisfies it, whether
#: a line on the configured-ACCB item OPX-273 also satisfies it). The groups are READ FROM
#: THE DATABASE (BOQItemGroupMember), never hard-coded item codes, so a group edited with
#: load_formula_rules moves this rule with it. Membership ignores is_active (B-2a): a line on
#: a retired inverter is still a real line and still counts.
#: DW-2b (A6): the board test's key, named so a reviewer's ACCB remove can ask for it.
BOQ_GAP_NO_BOARD = 'no_dcdb_acdb_accb'

#: DW-5 (M3): the formula group every module item belongs to. An EXPLICIT group like the
#: others (B-2a), kept in step by the Head's catalogue form (sync_module_group_membership)
#: and marked "open" in the rules file, so the loader adds its members and never removes
#: one the Head added. OPX-001 is a member: its lines still count (answer 9).
MODULE_GROUP_NAME = 'all modules'
BOQ_GAP_NO_MODULE = 'no_module'

#: DW-9B (ruling DW-R16, amended): the 33 MMS structure items (OPX-023..038, OPX-220..236),
#: a CLOSED group in the rules file that no formula rule reads. Until the DW-9B file is
#: loaded the group is missing and the test below is dropped (DW-1 Q7), like any other.
STRUCTURE_GROUP_NAME = 'all structures'
BOQ_GAP_NO_STRUCTURE = 'no_structure'

BOQ_MINIMUM_CONTENT = (
    # DW-5 (M6): first, because modules are what a BOQ is for. Replaces OPX-001's mandatory
    # flag: any module line with a quantity passes, whatever its wattage.
    (BOQ_GAP_NO_MODULE,   (MODULE_GROUP_NAME,),       False),
    ('no_inverter',       ('all inverters',),         False),
    (BOQ_GAP_NO_BOARD,    ('all DCDBs', 'all ACDBs'), True),
    # DW-9B (S1): any structure line with a quantity above 0, whichever of the 33 it is.
    (BOQ_GAP_NO_STRUCTURE, (STRUCTURE_GROUP_NAME,),   False),
)

#: DW-9B (G3): Mark complete's other refusal on a mixed-wattage site, while an INC line is
#: still calculated (boq_formulas.mixed_wattage_calculated_lines()). Not a minimum-content
#: test: it is checked at Mark complete only (Zuber, DW-9B Q2) and never on a group screen.
BOQ_GAP_MIXED_WATTAGE_INC = 'mixed_wattage_inc'

#: How each gap key is worded, on the refusal, the group screen and the Summary sheet alike
#: (Zuber, DW-1 Q5). "With a quantity" because a line with a blank or 0 quantity does not
#: count, and a designer looking at such a line would otherwise read "no inverter line" as
#: a bug. A snapshot stores the KEYS, so it is worded by these words when it is shown.
BOQ_GAP_WORDS = {
    'no_module':         'no module line with a quantity',
    'no_inverter':       'no inverter line with a quantity',
    'no_dcdb_acdb_accb': 'no DCDB, ACDB or ACCB line with a quantity',
    # DW-9B (Q1): "MMS" because the 33 items are the catalogue's MMS category.
    'no_structure':      'no structure line (MMS) with a quantity',
    # DW-9B (G3, Q2): its own sentence in the refusal, followed by the lines it names.
    'mixed_wattage_inc': 'Mixed module wattages: override each INC line with its '
                         'per-wattage figure',
}

#: The sets of missing group names already logged by this process, so the warning is
#: written once per process and not on every request (DW-1 Q7).
_MINIMUM_CONTENT_LOGGED = set()


def boq_minimum_content_rules():
    """The tests BOQ_MINIMUM_CONTENT describes, resolved to catalogue item pks. One query.

    Returns [(gap key, frozenset of item pks, accb satisfies)], in BOQ_MINIMUM_CONTENT order.

    A TEST WHOSE GROUP IS MISSING IS DROPPED, NOT ENFORCED (DW-1 Q7). On a fresh database
    with no formula rules loaded every group is absent, and enforcing would refuse every BOQ
    in the system. If even one of a test's groups is missing the WHOLE test is dropped:
    without "all ACDBs", a site carrying only an ACDB would be refused for a line it has. A
    group with no members cannot be told apart from a missing one here and is treated the
    same. Logged once per process (logger.warning) so the gap in protection is on record.
    """
    names = {name for _key, groups, _accb in BOQ_MINIMUM_CONTENT for name in groups}
    # Every member of the named groups, in one join; the group rows themselves are not needed.
    members = {}
    for name, item_id in (BOQItemGroupMember.objects.filter(group__name__in=names)
                          .values_list('group__name', 'item_id')):
        members.setdefault(name, set()).add(item_id)

    rules, missing = [], []
    for key, groups, accb_counts in BOQ_MINIMUM_CONTENT:
        absent = [name for name in groups if name not in members]
        if absent:
            missing.extend(absent)
            continue
        rules.append((key, frozenset().union(*(members[name] for name in groups)),
                      accb_counts))
    if missing and frozenset(missing) not in _MINIMUM_CONTENT_LOGGED:
        _MINIMUM_CONTENT_LOGGED.add(frozenset(missing))
        logging.getLogger(__name__).warning(
            'DW-1: BOQ formula group(s) %s not found or empty; the BOQ minimum-content '
            'test(s) that need them are skipped until the rules are loaded.',
            ', '.join(sorted(missing)))
    return rules


def minimum_content_gaps(item_ids, has_accb, rules):
    """The gap keys for one BOQ, from what is already known about its lines. No query.

    `item_ids` is the set of catalogue item pks on lines with a quantity above 0 (so blank,
    0 and lines with no catalogue item never count); `has_accb` is whether one of those
    lines is on OPX-273; `rules` is boq_minimum_content_rules(). Pure, so the design-group
    screen can run it per site over lines it has already loaded instead of a query per site.
    An empty list means the BOQ passes.
    """
    gaps = []
    for key, members, accb_counts in rules:
        if item_ids & members or (accb_counts and has_accb):
            continue
        gaps.append(key)
    return gaps


def boq_minimum_content_gaps(boq, rules=None, exclude_item=None):
    """The gap keys for one saved BOQ (or None), e.g. ['no_inverter']; [] when it passes.

    Reads the SAVED lines: what is on the page and not yet saved cannot count. Two queries
    (the rules, then the lines), one if `rules` is passed in.

    `exclude_item` (DW-2b, A6): the pk of one line to leave out, so a caller can ask "would
    the BOQ still pass without this line?" before deleting it, through this same rule.
    """
    rules = boq_minimum_content_rules() if rules is None else rules
    if not rules:
        return []
    lines = None if boq is None else boq.items.filter(boq_quantity__gt=0,
                                                      item_master__isnull=False)
    if lines is not None and exclude_item is not None:
        lines = lines.exclude(pk=exclude_item)
    rows = [] if lines is None else list(
        lines.values_list('item_master_id', 'item_master__code'))
    return minimum_content_gaps({pk for pk, _code in rows},
                                any(code == ACCB_CONFIGURED_CODE for _pk, code in rows),
                                rules)


def opex_catalogue_category_order():
    """OPEX category names in CATALOGUE order — the order of first appearance by
    sort_order, which is spreadsheet order.

    DERIVED, NOT STORED (settled decision 5). A stored per-category rank would be a second
    thing to keep in step with sort_order, and the two would eventually disagree. Used to
    group both halves of the picker and the read-only review panel, so the catalogue, the
    saved sheet and the reviewer's copy all list categories the same way.

    B-3: the configured-ACCB row is left out for the same reason get_opex_boq_catalogue()
    leaves it out — otherwise "ACCB" would show in the picker as a category with nothing
    added that the picker can never fill.
    """
    seen = []
    for category in (BOQItemMaster.objects
                     .filter(is_active=True, project_type='OPEX')
                     .exclude(code=ACCB_CONFIGURED_CODE)
                     .order_by('sort_order', 'code')
                     .values_list('category', flat=True)):
        if category not in seen:
            seen.append(category)
    return seen


def boq_line_order():
    """The ORDER BY every screen and download that lists BOQ lines uses (DW-4, answer 8).

    The catalogue's position, then its code, then the line's own serial_no, then its id:
    one order everywhere, read LIVE from the catalogue, so a Head reorder applies to BOQs
    that already exist. serial_no is the line's copy of the position taken when it was made
    (never rewritten); it only breaks ties between several lines on one item (two ACCBs on
    OPX-273, a calculated item on two lines), which keeps them together in the order they
    were added.

    NULLS LAST IS SPELLED OUT, NOT LEFT TO THE DATABASE. A line with no catalogue item goes
    last (O6). Postgres puts NULL last for ASC by default but SQLite, which the test suite
    runs on, puts it first; the explicit nulls_last makes both agree.

    Every caller already joins item_master in the same query (select_related or values on
    item_master__*), so ordering on it adds a JOIN term, not a query.
    """
    return (models.F('item_master__sort_order').asc(nulls_last=True),
            models.F('item_master__code').asc(nulls_last=True),
            'serial_no', 'pk')


def boq_line_sort_key(row):
    """boq_line_order() in Python, for a list built in memory.

    Takes a BOQItem (its item_master must already be loaded) OR a BOQItemMaster: the
    download and the picker compose the mandatory items a sheet does not carry yet in
    among its lines, and they must land in their place, not after the saved lines.
    """
    if isinstance(row, BOQItemMaster):
        return (0, row.sort_order, row.code, 0, 0)
    master = row.item_master
    if master is None:
        return (1, 0, '', row.serial_no, row.pk)
    return (0, master.sort_order, master.code, row.serial_no, row.pk)


def split_opex_boq_rows(boq, catalogue_ids):
    """Split a BOQ's rows into (catalogue rows, off-catalogue rows).

    `catalogue_ids` is the set of ACTIVE OPEX master pks. A row whose master was
    deactivated after it was added counts as off-catalogue — it is still a real quantity on
    a real sheet, so it renders and can be removed, it just cannot be re-added.

    OFF-CATALOGUE ROWS ARE NOT AN ERROR CONDITION. OPEX sites created before Part 11 were
    seeded from the Residential template by the shared boq_detail, and an ad-hoc row has no
    `item_master` at all. Both are real data; both are shown wherever the sheet is shown.

    Lives here rather than in views.py because BOTH the entry screen and the Part 9 review
    screen need it, and design_views must not import views.

    B-3: CONFIGURED ACCB LINES ARE IN NEITHER LIST. This is the guard that keeps the picker
    save, the spreadsheet upload and the reviewer's correction screen off them. The picker's
    two delete loops and its by_master index, and the upload's by_master index, iterate only
    what this returns, so a line with an ACCBConfig cannot be deleted, recreated or
    re-quantified by either of them. Screens that show ACCB lines ask accb_rows() for them
    explicitly; only the designer's ACCB section and (DW-2b) the reviewer's ACCB pop-up
    change them, both through views._accb_apply().

    DW-4: BOTH LISTS ARE IN CATALOGUE POSITION ORDER (boq_line_order()), so the picker, the
    download, the correction screen and the review panel, which all read this, list a
    sheet the way the catalogue does.
    """
    on, off = [], []
    if boq is None:
        return on, off
    # LEFT JOIN on the reverse one-to-one: lines with no ACCBConfig row only. The
    # item_master join the select_related already makes is what the order reads.
    for item in (boq.items.filter(accb_config__isnull=True)
                 .select_related('item_master').order_by(*boq_line_order())):
        (on if item.item_master_id in catalogue_ids else off).append(item)
    return on, off


def accb_rows(boq):
    """This BOQ's configured ACCB lines, ACCB 1 first, each with its `accb_config` loaded.

    The other half of split_opex_boq_rows()'s B-3 exclusion: every screen that shows a
    sheet reads its ACCBs from here, so an ACCB line is never in the general row lists and
    never missing from the screen either. [] for a site with no BOQ yet.
    """
    if boq is None:
        return []
    # select_related follows the reverse one-to-one, so the template reads the number and
    # configuration without a query per line.
    return list(boq.items.filter(accb_config__isnull=False)
                .select_related('accb_config', 'item_master')
                .order_by('accb_config__number'))


def group_boq_rows_by_category(rows, category_order):
    """Group BOQ rows by category in CATALOGUE order — [(category, [rows]), ...].

    Categories the sheet does not use do not appear. A category the sheet uses but the
    catalogue no longer lists is appended at the end rather than dropped: the row exists,
    so it has to be somewhere.
    """
    buckets = {}
    for row in rows:
        buckets.setdefault(row.category, []).append(row)
    ordered = [(c, buckets.pop(c)) for c in category_order if c in buckets]
    ordered.extend(sorted(buckets.items()))
    return ordered


class BOQ(models.Model):
    """Bill of Quantities for a project. One BOQ per project (OneToOne)."""

    # Workflow: Draft → Submitted (by Design) → Acknowledged (by SCM) or Revision Requested (by PM)
    STATUS_CHOICES = [
        ('Draft',              'Draft'),
        ('Submitted',          'Submitted'),
        ('Acknowledged',       'Acknowledged'),
        ('Revision Requested', 'Revision Requested'),
    ]

    project      = models.OneToOneField(Project, on_delete=models.CASCADE, related_name='boq')
    submitted_by = models.ForeignKey(
        'UserProfile',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='submitted_boqs',
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    status       = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Draft')
    version      = models.IntegerField(default=1)  # Increments on each resubmission after revision
    next_accb_number = models.PositiveIntegerField(default=1)  # B-3a.1: number the next configured ACCB on this BOQ takes; only ever rises, so a removed "ACCB 3" is never reused
    notes        = models.TextField(null=True, blank=True)

    def __str__(self):
        return f"BOQ — {self.project.project_id} (v{self.version})"


class BOQItem(models.Model):
    """A single line item in a BOQ — one row in the bill of quantities table."""

    CATEGORY_CHOICES = [
        ('Solar Modules', 'Solar Modules'),
        ('Structure',     'Structure'),
        ('Inverter',      'Inverter'),
        ('BOS',           'BOS'),
        ('Other',         'Other'),
    ]

    UOM_CHOICES = [
        ('Nos',  'Nos'),
        ('LOT',  'LOT'),
        ('Mtr',  'Mtr'),
        ('Pkt',  'Pkt'),
        ('LS',   'LS'),
        ('Sets', 'Sets'),
        ('Kg',   'Kg'),
    ]

    boq              = models.ForeignKey(BOQ, on_delete=models.CASCADE, related_name='items')
    serial_no        = models.IntegerField()
    category         = models.CharField(max_length=20, choices=CATEGORY_CHOICES)
    description      = models.TextField()   # Point-in-time snapshot — never rewritten when item_master is later edited
    item_master      = models.ForeignKey(
        'BOQItemMaster',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='boq_items',   # The join used to sum quantities across sites; null for ad-hoc / legacy rows
    )
    make_preference  = models.ForeignKey(
        Vendor,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='preferred_items',  # Vendor preferred by Design for this item
    )
    uom              = models.CharField(max_length=10, choices=UOM_CHOICES)
    boq_quantity     = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)   # Quantity estimated by Design
    ordered_quantity = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)   # Actual quantity ordered by SCM
    ordered_vendor   = models.ForeignKey(
        Vendor,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ordered_items',  # Vendor actually selected by SCM when placing PO
    )
    is_standard_item = models.BooleanField(default=True)  # False for ad-hoc rows added by Design; only non-standard items can be deleted

    class Meta:
        ordering = ['serial_no']

    def __str__(self):
        return f"{self.boq.project.project_id} — Item {self.serial_no}: {self.description[:50]}"


class BOQRevision(models.Model):
    """Immutable snapshot of a BOQ at each workflow transition (submit, acknowledge, revision)."""

    boq        = models.ForeignKey(BOQ, on_delete=models.CASCADE, related_name='revisions')
    revised_by = models.ForeignKey('UserProfile', on_delete=models.SET_NULL, null=True)
    revised_at = models.DateTimeField(auto_now_add=True)
    version    = models.IntegerField()
    reason     = models.TextField()
    snapshot   = models.JSONField()  # Full item list serialised at transition time; Decimal fields coerced to float

    class Meta:
        ordering = ['-version']

    def __str__(self):
        return f"BOQ {self.boq.project.project_id} — v{self.version} by {self.revised_by}"


class ACCBConfig(models.Model):
    """B-3 — the configuration behind ONE configured ACCB line on an OPEX site's BOQ.

    ONE ACCB, ONE BOQ LINE, QUANTITY ALWAYS 1 (prototype answer 4). Two identical ACCBs on a
    site are two lines of Qty 1, each with its own row here. The line carries the generated
    description (accb.accb_description) and links to the OPX-273 catalogue row; this row
    carries what the description was generated from, so it can be edited, duplicated and
    grouped.

    WRITTEN ONLY BY views._accb_apply(), which the designer's opex_boq_accb and (DW-2b) the
    reviewer's boq_correct both call, each after accb.validate_accb_config. The JSON column
    cannot be checked by the database, so that single writer is the guarantee that it only
    holds accepted values.

    DELETED WITH ITS LINE (CASCADE on boq_item). Removing an ACCB deletes the line and this
    goes with it. split_opex_boq_rows() leaves lines that have one of these out of the
    picker, upload and correction screens, which is what stops those paths from deleting or
    re-quantifying a configured line.

    `boq` IS DENORMALISED from boq_item.boq so "ACCB 2" can be UNIQUE per BOQ in the
    database. The writer sets both from the same BOQ in the same create.
    """

    ACCB_TYPE_CHOICES = [(value, value) for value in ACCB_TYPES]

    boq        = models.ForeignKey(BOQ, on_delete=models.CASCADE, related_name='accb_configs')  # Same BOQ as boq_item.boq — here so (boq, number) can be a database UNIQUE
    boq_item   = models.OneToOneField(BOQItem, on_delete=models.CASCADE, related_name='accb_config')  # The one BOQ line this ACCB is; deleting the line deletes this row
    number     = models.PositiveSmallIntegerField()  # "ACCB 2": given at creation as max+1 on this BOQ, never renumbered (B-3 Q5) — people and the activity log refer to it
    accb_type  = models.CharField(max_length=10, choices=ACCB_TYPE_CHOICES)  # Type-1 / Type-2 — a label the designer picks (ruling 28, F7)
    has_spd    = models.BooleanField(default=False)  # B-3c: DERIVED — True when any O/G feeder has SPD (accb.accb_has_spd); SPD itself is per O/G feeder in `feeders`. Kept so no migration was needed; nothing reads it for meaning
    feeders    = models.JSONField()  # {"in": [{"breaker": "MCB", "rating": 63}, ...], "out": [{"breaker": "MCCB", "rating": 200, "spd": true}, ...]} in the designer's order; each pair one of accb.ACCB_SWITCHGEAR (B-3c)
    config_key = models.CharField(max_length=512, db_index=True)  # accb.accb_config_key(): feeder-order-independent identity the SCM aggregate groups on
    created_by = models.ForeignKey('UserProfile', null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name='+')
    updated_by = models.ForeignKey('UserProfile', null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['number']
        constraints = [
            # Two concurrent adds both computing max+1 would otherwise share a number; the
            # writer locks the BOQ row, and this is the backstop if anything ever does not.
            models.UniqueConstraint(fields=['boq', 'number'],
                                    name='accbconfig_number_unique_per_boq'),
            models.CheckConstraint(condition=models.Q(number__gte=1),
                                   name='accbconfig_number_from_one'),
            models.CheckConstraint(condition=models.Q(accb_type__in=list(ACCB_TYPES)),
                                   name='accbconfig_type_known'),
        ]

    def as_config(self):
        """The configuration dict accb.py's functions take (see that module's docstring).

        B-3c: SPD is read from each O/G feeder, never from has_spd. The feeders are returned
        as stored, so a configuration saved before the fixed switchgear list comes back as
        it was; accb.stored_accb_config() is what tells whether it is still valid.
        """
        return {'type': self.accb_type,
                'in': list(self.feeders.get('in', [])),
                'out': list(self.feeders.get('out', []))}

    def __str__(self):
        return f"ACCB {self.number} — BOQ {self.boq_id}"


#: What a single reviewer correction did. Removing a catalogue line is still NOT a reviewer
#: capability and has no value here. DW-2b (DW-R3, answer 6) adds the three ACCB actions:
#: a reviewer edits, adds (a duplicate is an add) or removes a configured ACCB, each one
#: correction counted against the designer like the other two.
BOQ_CORRECTION_LINE_ADDED       = 'line_added'
BOQ_CORRECTION_QUANTITY_CHANGED = 'quantity_changed'
BOQ_CORRECTION_ACCB_EDIT        = 'accb_edit'
BOQ_CORRECTION_ACCB_ADD         = 'accb_add'
BOQ_CORRECTION_ACCB_REMOVE      = 'accb_remove'

BOQ_CORRECTION_ACTIONS = [
    (BOQ_CORRECTION_LINE_ADDED,       'Line added'),
    (BOQ_CORRECTION_QUANTITY_CHANGED, 'Quantity changed'),
    (BOQ_CORRECTION_ACCB_EDIT,        'ACCB edited'),
    (BOQ_CORRECTION_ACCB_ADD,         'ACCB added'),
    (BOQ_CORRECTION_ACCB_REMOVE,      'ACCB removed'),
]

#: DW-2b — the ACCB actions, for the readers that word or count them apart.
BOQ_CORRECTION_ACCB_ACTIONS = (BOQ_CORRECTION_ACCB_EDIT, BOQ_CORRECTION_ACCB_ADD,
                               BOQ_CORRECTION_ACCB_REMOVE)


class BOQCorrection(models.Model):
    """One reviewer correction to one BOQ row — who, when, which row, and what changed.

    APPEND-ONLY, AND PER-ROW. BOQRevision is the existing BOQ audit and it is neither: it
    stores a WHOLE-SHEET JSON snapshot, written only at a workflow transition (submit,
    resubmit, SCM acknowledge), so "the QC reviewer raised OPX-042 from 12 to 18 on
    Tuesday" is not a question it can answer — the change would have to be found by
    diffing two snapshots that only exist if a transition happened to bracket it, and the
    row that names the actor names the person who SUBMITTED, not the person who corrected.
    This is the per-row record that does not exist anywhere else. It does not replace
    BOQRevision and nothing here is written at a transition.

    A HISTORY, NOT A FIELD ON THE ROW. More than one reviewer can correct the same BOQ, and
    the same row twice; a `corrected_by` / `corrected_at` pair on BOQItem would keep only
    the last one and silently lose the rest.

    DW-2b — ACCB ROWS. A reviewer's ACCB edit, add or remove is one row each, with the ACCB
    number, the line text before and after, and the reviewer's reason. `item_code` is the
    OPX-273 code and `item_description` the line's text after the change (before it, on a
    remove). A remove deletes the line, so `item` goes NULL and the text fields carry it.

    IT SAYS NOTHING ABOUT WHETHER THE BOQ IS DONE, and that is the load-bearing constraint
    on this table rather than an observation about it. This BOQ already has THREE
    unreconciled "finished" signals — `BOQ.status`, `DesignAttempt.boq_submitted_at` and
    the SiteGroup procurement lock (DESIGN_MODULE_DEFERRED J8) — and a fourth would be
    worse than the three. So there is no status field here, no `is_applied`, no
    `superseded_by` and no flag any gate could ever read. Every field below is a fact about
    an edit that already happened. NO BOQ OR DESIGN STATUS BRANCHES ON THIS TABLE. It is
    written by the correction view (boq_correct) and read by:
      * the correction screen itself and boq_history (the Admin/CEO trail);
      * the change-request citation code in design_views — the Head's `corrected` verdict
        cites the uncited rows made since the raise and refuses with none, which is the
        one read that decides anything, and it decides a change-request verdict only —
        and the change-request pages that show the cited rows;
      * the site drawings view (latest correction after release, DR-3);
      * the Head/deputy reviewer-corrections panel on the tender dashboard (BC-2,
        design_metrics §5).
    If a future part finds itself wanting to gate a BOQ or design status on a row here,
    that is the signal to reconcile the three, not to add a fourth.

    NOT DESIGNER REWORK, BY PRIOR DECISION. Rework accounting runs on DesignReview error
    categories through `category_counts_as_designer_rework()`, and rework loops are
    DesignAttempt rows. This model has a foreign key to neither, on purpose — a reviewer
    fixing a number in place is the alternative to failing the attempt, and counting it as
    rework would charge the designer for the loop that was avoided.

    THE ROW'S IDENTITY IS DENORMALISED BESIDE THE FK. `item` is SET_NULL because a
    correction is an audit fact that must outlive the row it touched — the designer's own
    picker can still remove a line on a later attempt — and a null FK with nothing beside
    it would leave a record that cannot say what was corrected. `item_code` and
    `item_description` are point-in-time copies, the same convention BOQItem.description
    already uses against BOQItemMaster.
    """

    boq = models.ForeignKey(
        BOQ, on_delete=models.CASCADE, related_name='corrections',
    )
    item = models.ForeignKey(
        BOQItem, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='corrections',
    )
    #: Point-in-time identity of the row, so the record survives the row.
    item_code        = models.CharField(max_length=30, blank=True, default='')
    item_description = models.TextField(blank=True, default='')

    action = models.CharField(max_length=20, choices=BOQ_CORRECTION_ACTIONS)

    #: Both null on a line_added row that was created without a quantity; `quantity_before`
    #: is always null for line_added, because there was no row to have a quantity.
    quantity_before = models.DecimalField(max_digits=10, decimal_places=2,
                                          null=True, blank=True)
    quantity_after  = models.DecimalField(max_digits=10, decimal_places=2,
                                          null=True, blank=True)

    corrected_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='boq_corrections',
    )
    corrected_at = models.DateTimeField(auto_now_add=True)

    #: The site's DesignAssignment.assigned_to when the correction was written (BC-4), so
    #: the reviewer-corrections panel keeps crediting it to the designer who did the work
    #: if the site is reassigned later. Stamped by boq_correct in the same create() call;
    #: NULL on rows written before BC-4 (no backfill), which the panel credits to the
    #: current assigned_to. SET_NULL like corrected_by: profiles are deactivated, not
    #: deleted, and a delete must not be blocked by an audit row.
    designer_at_correction = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='boq_corrections_as_designer',
    )

    # DW-2b — the ACCB actions only; blank / NULL on line_added and quantity_changed rows.
    accb_number        = models.PositiveSmallIntegerField(null=True, blank=True)  # "ACCB 2" — numbers are never reused (B-3a.1), so this names one ACCB for good
    description_before = models.TextField(blank=True, default='')  # The ACCB line's text before the change; blank on an add
    description_after  = models.TextField(blank=True, default='')  # The ACCB line's text after the change; blank on a remove
    reason             = models.TextField(blank=True, default='')  # The reviewer's stated reason; required for ACCB actions (A4), not asked on the other two

    class Meta:
        ordering = ['-corrected_at', '-pk']

    @property
    def is_accb(self):
        """True for the three DW-2b ACCB actions."""
        return self.action in BOQ_CORRECTION_ACCB_ACTIONS

    def accb_text(self):
        """The plain words every reader shows for an ACCB correction (DW-2b, A7), e.g.
        "ACCB 2 edited: <before> → <after>". '' for any other action, whose readers keep
        their own quantity wording. One definition, so every screen says the same thing."""
        if self.action == BOQ_CORRECTION_ACCB_EDIT:
            return (f'ACCB {self.accb_number} edited: {self.description_before} → '
                    f'{self.description_after}')
        if self.action == BOQ_CORRECTION_ACCB_ADD:
            return f'ACCB {self.accb_number} added: {self.description_after}'
        if self.action == BOQ_CORRECTION_ACCB_REMOVE:
            return f'ACCB {self.accb_number} removed: {self.description_before}'
        return ''

    def __str__(self):
        who = self.corrected_by or 'unknown'
        return (f"BOQ correction — {self.boq.project.project_id} "
                f"{self.item_code or '(ad-hoc)'} {self.action} by {who}")


# ---------------------------------------------------------------------------
# B-2a — BOQ formula rules, stored as rows (the engine is projects/boq_formulas.py)
#
# A rule says how one catalogue item's quantity follows from other lines on the same BOQ:
#     round((sum of weight x driver quantity) x multiplier / divisor + constant)
# with the G3 floor and an optional gate group. Rows and fields only: no expression text,
# nothing parsed, never eval().
#
# NOTHING READS THESE YET, and on the day they ship there are no rows. B-2b hooks the BOQ
# write paths; B-2c loads Praveen's rules after the B-1 catalogue import. The admin
# registration is read-only, so rows arrive through a command or a data migration.
#
# EVERY SAVE IS CHECKED AS A WHOLE. save() on a rule, a driver or a group member runs
# full_clean(), writes the row, then re-reads the stored rules (validate_formula_rules) in
# the same transaction: a loop, or a rule that mixes project types, raises ValidationError
# and the row is rolled back. bulk_create() and QuerySet.update() bypass save() and so
# bypass the check; a loader must save rows one at a time.
# ---------------------------------------------------------------------------


class BOQItemGroup(models.Model):
    """A named, EXPLICIT list of catalogue items a rule can sum ("all inverters").

    A LIST, NOT A CATALOGUE CATEGORY (B-2a P2). Two of Praveen's five groups (earthing
    electrodes, lightning arresters) are not categories at all, category is free text an
    admin can edit, and B-1 will rename categories; a renamed category would silently change
    a formula. Membership ignores is_active: a retired item still on a BOQ still counts.
    """

    name       = models.CharField(max_length=64, unique=True)  # Stable identifier the loader refers to, e.g. "all inverters"
    label      = models.CharField(max_length=64)  # Plural noun the explanation uses, e.g. "inverters"
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def save(self, *args, **kwargs):
        # Rows come from commands, not forms, so the field checks run here.
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class BOQItemGroupMember(models.Model):
    """One catalogue item in a BOQItemGroup.

    AN EXPLICIT ROW rather than a plain ManyToManyField, because .add() on a plain one
    writes the link without calling any save(), and adding an item to a group can close a
    rule loop (a computed item joining a group its own rule reads).
    """

    group = models.ForeignKey(BOQItemGroup, on_delete=models.CASCADE, related_name='members')
    item  = models.ForeignKey('BOQItemMaster', on_delete=models.PROTECT,
                              related_name='formula_group_memberships')  # PROTECT: catalogue rows are retired, never deleted; a delete must not silently shrink a group

    class Meta:
        ordering = ['group', 'item__code']
        constraints = [
            models.UniqueConstraint(fields=['group', 'item'],
                                    name='boqitemgroupmember_unique_item_per_group'),
        ]

    def save(self, *args, **kwargs):
        # Written, then the stored rules re-checked in the same transaction; a refusal
        # rolls this row back (see the section comment above).
        with transaction.atomic():
            self.full_clean()
            super().save(*args, **kwargs)
            validate_formula_rules()

    def __str__(self):
        return f"{self.group} — {self.item.code}"


class BOQFormulaRule(models.Model):
    """How one catalogue item's quantity is computed from other lines on the same BOQ.

    ONE ACTIVE RULE PER ITEM (database UNIQUE where is_active). A rule is retired by
    clearing is_active and a replacement added, so the old definition stays on record.

    TARGETS ARE NEVER THE CONFIGURED-ACCB ROW: a line on that code is written only by the
    ACCB section, Qty 1 by definition.
    """

    target     = models.ForeignKey('BOQItemMaster', on_delete=models.PROTECT,
                                   related_name='formula_rules')  # The item whose quantity this rule computes
    summary    = models.CharField(max_length=200)  # Praveen's words, e.g. "5 m per lightning arrester"; the explanation starts with it
    multiplier = models.DecimalField(max_digits=12, decimal_places=6, default=1)  # Exact decimal, never float: 0.1, 0.4, 0.64
    divisor    = models.DecimalField(max_digits=12, decimal_places=6, default=1)  # "÷ 1.5 ÷ 100" is stored as 150; above 0 (CHECK)
    constant   = models.DecimalField(max_digits=12, decimal_places=4, default=0)  # Added after dividing: R20's "+ 4", or the whole value of a driverless constant
    rounding   = models.CharField(max_length=8, choices=ROUNDING_CHOICES, default=ROUND_UP)  # 'up' = whole number; 'none' = exact to 0.01 (kWp)
    floor_one_when_driven = models.BooleanField(default=False)  # G3: at least 1, only when the driver sum is above 0
    requires_group = models.ForeignKey(BOQItemGroup, null=True, blank=True,
                                       on_delete=models.PROTECT,
                                       related_name='gated_rules')  # Gives 0 (constant included) unless the site has one of these; empty = always applies
    # DW-6 (ruling DW-R12, INC 2P). Each defaults to what every earlier rule is, so the 0163
    # migration leaves every stored rule's result unchanged. See boq_formulas.
    site_factor   = models.CharField(max_length=16, blank=True, default='',
                                     choices=SITE_FACTOR_CHOICES)  # DW-6: 'module_wp' multiplies by the site's module wattage (site_module_wp); '' = none
    clamp_at_zero = models.BooleanField(default=False)  # DW-6: a result below 0 is written as 0 with a warning, instead of refusing the save
    warning_check = models.CharField(max_length=32, blank=True, default='',
                                     choices=WARNING_CHECK_CHOICES)  # DW-6: a named check that raises a warning ('inc_2p_structures'); '' = none
    is_active  = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['target__code', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['target'], condition=models.Q(is_active=True),
                name='boqformularule_one_active_per_target',
                violation_error_message='This item already has an active formula rule.'),
            models.CheckConstraint(
                condition=models.Q(divisor__gt=0), name='boqformularule_divisor_positive',
                violation_error_message='The divisor must be above 0.'),
            models.CheckConstraint(
                condition=models.Q(rounding__in=[ROUND_UP, ROUND_NONE]),
                name='boqformularule_rounding_known'),
            # DW-6: an unknown factor would make the engine refuse every save on the site
            # type; the database refuses it first. warning_check needs no CHECK: an unknown
            # name simply raises nothing.
            models.CheckConstraint(
                condition=models.Q(site_factor__in=[value for value, _ in SITE_FACTOR_CHOICES]),
                name='boqformularule_site_factor_known'),
        ]

    def clean(self):
        if self.target_id and self.target.code == ACCB_CONFIGURED_CODE:
            raise ValidationError({'target': 'A configured ACCB line is always Qty 1 and '
                                             'is written only by the ACCB section; it '
                                             'cannot be computed by a formula.'})

    def save(self, *args, **kwargs):
        # Written, then the stored rules re-checked in the same transaction (activating a
        # rule or changing its target can close a loop); a refusal rolls this row back.
        with transaction.atomic():
            self.full_clean()
            super().save(*args, **kwargs)
            validate_formula_rules()

    def __str__(self):
        return f"Rule for {self.target.code}{'' if self.is_active else ' (retired)'}"


class BOQFormulaDriver(models.Model):
    """One term of a rule's sum: an item OR a group (exactly one), times a weight."""

    rule   = models.ForeignKey(BOQFormulaRule, on_delete=models.CASCADE, related_name='drivers')
    item   = models.ForeignKey('BOQItemMaster', null=True, blank=True, on_delete=models.PROTECT,
                               related_name='formula_driver_uses')  # Set for a one-item driver; retired items still count
    group  = models.ForeignKey(BOQItemGroup, null=True, blank=True, on_delete=models.PROTECT,
                               related_name='drivers')  # Set for a group driver ("all inverters")
    weight = models.DecimalField(max_digits=12, decimal_places=6, default=1)  # This term's factor inside the sum
    label  = models.CharField(max_length=64, blank=True)  # Short name in the explanation; blank = the item code or the group's label
    role   = models.CharField(max_length=8, default=DRIVER_ROLE_SUM,
                              choices=DRIVER_ROLE_CHOICES)  # DW-6: 'sum' is summed into the rule; 'check' is a cross-check line, weighted by the modules one structure holds, never summed

    class Meta:
        ordering = ['rule', 'pk']
        constraints = [
            # DW-6: a role the engine does not know would silently drop out of the sum.
            models.CheckConstraint(
                condition=models.Q(role__in=[value for value, _ in DRIVER_ROLE_CHOICES]),
                name='boqformuladriver_role_known'),
            models.CheckConstraint(
                condition=(models.Q(item__isnull=False, group__isnull=True)
                           | models.Q(item__isnull=True, group__isnull=False)),
                name='boqformuladriver_item_xor_group',
                violation_error_message='A driver is exactly one of an item or a group.'),
            # B-2b (0153): an item or a group is named at most once per rule. Partial,
            # because the other column is NULL on every row and a plain UNIQUE would say
            # nothing about it anyway; the condition states the intent.
            models.UniqueConstraint(
                fields=['rule', 'item'], condition=models.Q(item__isnull=False),
                name='boqformuladriver_unique_item_per_rule',
                violation_error_message='This rule already has a driver on that item.'),
            models.UniqueConstraint(
                fields=['rule', 'group'], condition=models.Q(group__isnull=False),
                name='boqformuladriver_unique_group_per_rule',
                violation_error_message='This rule already has a driver on that group.'),
        ]

    def clean(self):
        # Caught here with a plain message; the whole-graph check would also refuse it,
        # as a loop of one.
        if self.item_id and self.rule_id and self.item_id == self.rule.target_id:
            raise ValidationError({'item': "A rule's target cannot be its own driver."})

    def save(self, *args, **kwargs):
        # Written, then the stored rules re-checked in the same transaction; a refusal
        # rolls this row back.
        with transaction.atomic():
            self.full_clean()
            super().save(*args, **kwargs)
            validate_formula_rules()

    def __str__(self):
        what = self.item.code if self.item_id else self.group.name
        return f"{self.rule} ← {self.weight} × {what}"


# ---------------------------------------------------------------------------
# B-2b — the formula engine on BOQ saves: the designer's override, and the record of each
# recalculated quantity. Written by boq_formulas.apply_formulas() and views.opex_boq_override.
# ---------------------------------------------------------------------------

#: BOQRecalculation.source — which write caused the recalculation.
FORMULA_SOURCE_PICKER           = 'picker'
FORMULA_SOURCE_UPLOAD           = 'upload'
FORMULA_SOURCE_CORRECTION       = 'correction'
FORMULA_SOURCE_OVERRIDE_SET     = 'override_set'
FORMULA_SOURCE_OVERRIDE_CLEARED = 'override_cleared'
FORMULA_SOURCE_COPY             = 'copy'  # B-4: a BOQ filled from another site's (views.opex_boq_copy)
FORMULA_SOURCE_TIN_SHADE        = 'tin_shade_fix'  # B-2c: fix_tin_shade_ballast --apply-counts wrote a Tin Shade / Ballast count
FORMULA_SOURCE_CATCH_UP         = 'catch_up'  # DW-13: recalculate_open_boqs --apply brought an open BOQ up to the current rules
FORMULA_SOURCE_CHOICES = [
    (FORMULA_SOURCE_PICKER,           'BOQ picker save'),
    (FORMULA_SOURCE_UPLOAD,           'BOQ spreadsheet upload'),
    (FORMULA_SOURCE_CORRECTION,       'Reviewer correction'),
    (FORMULA_SOURCE_OVERRIDE_SET,     'Override set'),
    (FORMULA_SOURCE_OVERRIDE_CLEARED, 'Override cleared'),
    (FORMULA_SOURCE_COPY,             'BOQ copied from another site'),
    (FORMULA_SOURCE_TIN_SHADE,        'Tin Shade / Ballast count fix'),
    (FORMULA_SOURCE_CATCH_UP,         'Brought up to the current formulas'),
]

#: BOQLineOverride.set_as — in which capacity the person set the override (B-2e, Zuber Q1).
#: Stamped when the override is saved, because it cannot be worked out afterwards: QC and
#: the Head may both correct a BOQ in every review status, and a person's flags can change.
OVERRIDE_SET_AS_DESIGNER = 'designer'
OVERRIDE_SET_AS_QC       = 'qc'
OVERRIDE_SET_AS_HEAD     = 'head'
OVERRIDE_SET_AS_CHOICES = [
    (OVERRIDE_SET_AS_DESIGNER, 'the designer'),
    (OVERRIDE_SET_AS_QC,       'QC'),
    (OVERRIDE_SET_AS_HEAD,     'the Head'),
]


class BOQLineOverride(models.Model):
    """A hand-set quantity on a COMPUTED BOQ line, with the reason.

    B-2e: set by the site's designer (picker) or by QC or the Head (the correction screen),
    through one helper (views._boq_line_override). Either side may replace or clear the
    other's; `set_by` and `set_as` always name the latest. A reviewer's override is not a
    BOQCorrection and does not count against the designer (Z2).

    A ONE-TO-ONE BESIDE THE LINE, NOT A FIELD ON IT (B-2b, agreed): BOQItem gains nothing.
    The quantity itself stays on BOQItem.boq_quantity, the one number every reader already
    uses; this row is the fact that it was set by hand, why, by whom and when.

    WHILE THIS ROW EXISTS THE LINE DOES NOT RECALCULATE, and later rules read its quantity
    (pre-flight P4). Clearing it (deleting the row) recalculates the line in the same
    request. A line is "computed" because an active rule targets its catalogue item; an
    override on a line whose rule is later retired is inert and harmless.

    GOES WITH ITS LINE (CASCADE). The picker keeps computed lines out of its delete loop,
    so in practice the line goes only when the engine removes it (D1), which it never does
    to an overridden line.
    """

    line   = models.OneToOneField(BOQItem, on_delete=models.CASCADE,
                                  related_name='formula_override')
    note   = models.TextField()  # Required: why the calculated figure is wrong for this site
    set_by = models.ForeignKey('UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
                               related_name='boq_line_overrides')  # SET_NULL: profiles are deactivated, not deleted
    set_at = models.DateTimeField(auto_now=True)  # Moves when the override is changed, not only when first set
    set_as = models.CharField(max_length=10, choices=OVERRIDE_SET_AS_CHOICES,
                              default=OVERRIDE_SET_AS_DESIGNER)  # B-2e: capacity at save time; rows before 0157 were all designers'

    class Meta:
        constraints = [
            # The view strips the note before saving, so whitespace never reaches here; the
            # database refuses the empty string as the backstop.
            models.CheckConstraint(condition=~models.Q(note=''),
                                   name='boqlineoverride_note_not_blank',
                                   violation_error_message='An override needs a note.'),
        ]

    def clean(self):
        if not (self.note or '').strip():
            raise ValidationError({'note': 'An override needs a note.'})

    def __str__(self):
        return f"Override on BOQ line {self.line_id}"


class BOQRecalculation(models.Model):
    """One computed BOQ quantity that changed because the formula engine recalculated it.

    ITS OWN TABLE, NOT A BOQCorrection ACTION (Z2). BOQCorrection has six readers, one of
    which decides a change request (the Head's `corrected` verdict accepts any uncited
    correction since the raise) and another counts edits against the designer (BC-2). A
    recalculation is neither a reviewer's edit nor the designer's: it follows from one. A
    reviewer correction that moves a driver still writes exactly one BOQCorrection, and the
    lines that follow from it are recorded here, linked to it by `driving_correction`.

    WRITTEN ONLY WHEN A COMPUTED QUANTITY ACTUALLY CHANGES (including a line added or
    removed), on every hooked path. Append-only by convention, like BOQCorrection.

    THE LINE'S IDENTITY IS COPIED BESIDE THE FK (code, description, unit), as on
    VendorOrderLine and BOQCorrection, so the record survives the line: D1 removes lines.
    """

    boq  = models.ForeignKey(BOQ, on_delete=models.CASCADE, related_name='recalculations')
    line = models.ForeignKey(BOQItem, null=True, blank=True, on_delete=models.SET_NULL,
                             related_name='recalculations')  # NULL once the line is removed (D1)

    #: Point-in-time identity of the line, so the record survives it.
    item_code        = models.CharField(max_length=32, blank=True, default='')
    item_description = models.TextField(blank=True, default='')
    item_unit        = models.CharField(max_length=20, blank=True, default='')

    rule = models.ForeignKey(BOQFormulaRule, on_delete=models.PROTECT,
                             related_name='recalculations')  # PROTECT: rules are retired, never deleted

    quantity_before = models.DecimalField(max_digits=10, decimal_places=2,
                                          null=True, blank=True)  # NULL = no line, or a blank quantity
    quantity_after  = models.DecimalField(max_digits=10, decimal_places=2,
                                          null=True, blank=True)  # NULL = the line was removed (D1)

    source      = models.CharField(max_length=20, choices=FORMULA_SOURCE_CHOICES)
    explanation = models.TextField(blank=True, default='')  # evaluate()'s plain words at the time
    actor       = models.ForeignKey('UserProfile', null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name='boq_recalculations')
    # The reviewer correction that moved a driver, when one did. related_name='+' so
    # BOQCorrection gains no accessor and none of its readers can reach these rows (Z2).
    driving_correction = models.ForeignKey(BOQCorrection, null=True, blank=True,
                                           on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return (f"Recalculated {self.item_code or '(item)'}: "
                f"{self.quantity_before} → {self.quantity_after} ({self.source})")


# ---------------------------------------------------------------------------
# DW-14B — formula versions (groundwork for the formula editor; no screen yet)
#
# A VERSION IS A JSON COPY OF ONE RULE, in the rules file's own entry format (target, unit,
# summary, drivers, multiplier, divisor, constant, rounding, floor, active, and DW-6's
# optional keys). Drafts may be incomplete. THE LIVE TABLES (BOQFormulaRule and its drivers)
# ARE WRITTEN ONLY BY THE PUBLISH SERVICE (formula_versions.publish_version), exactly as the
# loader's replace writes them; load_rules() and evaluate() never read this table.
#
# ONCE ANY ROW EXISTS HERE THE DATABASE IS IN CHARGE: load_formula_rules --apply,
# apply_dw5_modules and seed_formula_demo refuse (formula_versions_exist()).
#
# A SWITCH-OFF IS A VERSION TOO: its definition says "active": false (as in the rules file),
# publishing it retires the live rule row and creates none, and its `rule` stays empty.
# Switching back on is a version with "active": true; its publish reactivates the identical
# retired row (as the loader's reactivate does), so the rule's history stays on one row.
#
# A PUBLISHED VERSION IS NEVER CHANGED OR DELETED, by the model or by its QuerySet, as the
# B-5b snapshots (SnapshotImmutableError). Drafts stay editable for the DW-14D screen.
# ---------------------------------------------------------------------------

FORMULA_VERSION_DRAFT     = 'draft'
FORMULA_VERSION_SUBMITTED = 'submitted'
FORMULA_VERSION_PUBLISHED = 'published'
FORMULA_VERSION_RETURNED  = 'returned'
FORMULA_VERSION_STATUS_CHOICES = [
    (FORMULA_VERSION_DRAFT,     'Draft'),
    (FORMULA_VERSION_SUBMITTED, 'Submitted to the Design Head'),
    (FORMULA_VERSION_PUBLISHED, 'Published'),
    (FORMULA_VERSION_RETURNED,  'Returned to the drafter'),
]


class FormulaVersionImmutableError(Exception):
    """Raised on any attempt to change or delete a PUBLISHED BOQFormulaVersion (V2)."""


class BOQFormulaVersionQuerySet(models.QuerySet):
    """Refuses bulk writes that would change or delete a published version (V2).

    THE ONE UPDATE ALWAYS ALLOWED sets drafted_by, published_by and/or returned_by (DW-14D)
    to None: Django's delete collector applies SET_NULL through QuerySet.update() when a
    profile is deleted, and the *_name columns keep who it was. returned_by is in the set
    because a returned change may be resubmitted and published, and keeps who returned it."""

    def _touches_published(self):
        return self.filter(status=FORMULA_VERSION_PUBLISHED).exists()

    def update(self, **kwargs):
        if kwargs and set(kwargs) <= {'drafted_by', 'published_by', 'returned_by'} \
                and all(value is None for value in kwargs.values()):
            return super().update(**kwargs)
        if self._touches_published():
            raise FormulaVersionImmutableError('A published formula version is never changed.')
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        if self.filter(pk__in=[o.pk for o in objs],
                       status=FORMULA_VERSION_PUBLISHED).exists():
            raise FormulaVersionImmutableError('A published formula version is never changed.')
        return super().bulk_update(objs, fields, batch_size=batch_size)

    def delete(self):
        if self._touches_published():
            raise FormulaVersionImmutableError('A published formula version is never deleted.')
        return super().delete()


class BOQFormulaVersion(models.Model):
    """One numbered version of one formula rule: R11 v1, v2 ... (DW-14B, V2)."""

    key    = models.CharField(max_length=16)  # R11, INC2P, R26: fixed to one target for ever; never reused (V3)
    number = models.PositiveIntegerField()  # 1, 2, ... within the key
    target = models.ForeignKey('BOQItemMaster', on_delete=models.PROTECT,
                               related_name='formula_versions')  # The item the rule computes; PROTECT: catalogue rows are retired, never deleted
    definition = models.JSONField()  # The rule as one rules-file entry; may be incomplete while a draft
    status = models.CharField(max_length=12, choices=FORMULA_VERSION_STATUS_CHOICES,
                              default=FORMULA_VERSION_DRAFT)
    based_on = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT,
                                 related_name='+')  # The version whose definition was copied (go back: the older one); empty for a new rule and for v1
    replaces = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT,
                                 related_name='+')  # Addition A: the key's LIVE version when this draft was made; empty for a new rule. Publish refuses once it is no longer live
    reason = models.TextField(blank=True, default='')  # Why; required to publish (CHECK)
    drafted_by = models.ForeignKey('UserProfile', null=True, blank=True,
                                   on_delete=models.SET_NULL,
                                   related_name='formula_versions_drafted')  # SET_NULL: profiles are deactivated, not deleted
    drafted_by_name = models.CharField(max_length=150)  # Display name at the time; survives drafted_by going NULL
    published_by = models.ForeignKey('UserProfile', null=True, blank=True,
                                     on_delete=models.SET_NULL,
                                     related_name='formula_versions_published')  # SET_NULL, as drafted_by
    published_by_name = models.CharField(max_length=150, blank=True, default='')
    created_at   = models.DateTimeField(auto_now_add=True)
    updated_at   = models.DateTimeField(auto_now=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    returned_at  = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    rule = models.ForeignKey('BOQFormulaRule', null=True, blank=True, on_delete=models.PROTECT,
                             related_name='versions')  # The live row active after publish; empty for a switch-off and for drafts
    preview = models.JSONField(null=True, blank=True)  # The confirmed preview's figures (counts, ten biggest), as published
    preview_fingerprint = models.CharField(max_length=64, blank=True, default='')  # Live-rules fingerprint the preview was made against
    # DW-14D: the Design Head's return. Kept after the change is resubmitted (and published),
    # so the history of a change shows what was asked for.
    return_note = models.TextField(blank=True, default='')  # What the Head asked the drafter to change; required to return
    returned_by = models.ForeignKey('UserProfile', null=True, blank=True,
                                    on_delete=models.SET_NULL,
                                    related_name='formula_versions_returned')  # SET_NULL, as drafted_by
    returned_by_name = models.CharField(max_length=150, blank=True, default='')  # Display name at the time; survives returned_by going NULL

    objects = BOQFormulaVersionQuerySet.as_manager()

    class Meta:
        ordering = ['key', 'number']
        constraints = [
            models.UniqueConstraint(fields=['key', 'number'],
                                    name='boqformulaversion_unique_number_per_key'),
            models.CheckConstraint(
                condition=models.Q(status__in=[v for v, _ in FORMULA_VERSION_STATUS_CHOICES]),
                name='boqformulaversion_status_known'),
            # A published version always says why, who and when; the service checks first,
            # the database is the backstop.
            models.CheckConstraint(
                condition=(~models.Q(status=FORMULA_VERSION_PUBLISHED)
                           | (~models.Q(reason='') & models.Q(published_at__isnull=False)
                              & ~models.Q(published_by_name=''))),
                name='boqformulaversion_published_complete'),
            # DW-14D (L2): one open change (draft, submitted or returned) per item. The draft
            # services check first and say who has it open; this is the backstop for two
            # people saving at the same moment (the second INSERT fails, nothing written).
            models.UniqueConstraint(
                fields=['target'],
                condition=models.Q(status__in=[FORMULA_VERSION_DRAFT, FORMULA_VERSION_SUBMITTED,
                                               FORMULA_VERSION_RETURNED]),
                name='boqformulaversion_one_open_per_target'),
        ]
        indexes = [
            # The latest published version per target: the export and the loader's notice.
            models.Index(fields=['target', 'status', '-number'],
                         name='boqformulaversion_target_idx'),
        ]

    def save(self, *args, **kwargs):
        # RACE: two saves of one draft race only on the draft (last wins); a published row
        # is re-read here, so a stale in-memory copy cannot overwrite it.
        if not self._state.adding:
            stored = (BOQFormulaVersion.objects.filter(pk=self.pk)
                      .values_list('status', flat=True).first())
            if stored == FORMULA_VERSION_PUBLISHED:
                raise FormulaVersionImmutableError(
                    'A published formula version is never changed.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        stored = (BOQFormulaVersion.objects.filter(pk=self.pk)
                  .values_list('status', flat=True).first())
        if stored == FORMULA_VERSION_PUBLISHED:
            raise FormulaVersionImmutableError('A published formula version is never deleted.')
        return super().delete(*args, **kwargs)

    def __str__(self):
        return f"{self.key} v{self.number} ({self.status})"


class Notification(models.Model):
    """In-app notification for a UserProfile. Marked read when they visit the notifications page."""

    recipient  = models.ForeignKey(
        'UserProfile',
        on_delete=models.CASCADE,
        related_name='notifications',
    )
    message    = models.TextField()
    link       = models.CharField(max_length=200, blank=True)  # Relative URL to the relevant object
    is_read    = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Notification → {self.recipient} — {self.message[:60]}"


class PaymentMilestone(models.Model):
    """M1/M2/M3 payment checkpoint for a project. Managed by Finance."""

    PENDING  = 'Pending'
    INVOICED = 'Invoiced'
    RECEIVED = 'Received'
    STATUS_CHOICES = [
        (PENDING,  'Pending'),
        (INVOICED, 'Invoiced'),
        (RECEIVED, 'Received'),
    ]
    M1 = 'M1'; M2 = 'M2'; M3 = 'M3'
    NAME_CHOICES = [(M1, 'M1'), (M2, 'M2'), (M3, 'M3')]

    project              = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='milestones')
    milestone_name       = models.CharField(max_length=10, choices=NAME_CHOICES)
    milestone_description = models.CharField(max_length=100, default='')
    amount               = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)  # Expected invoice amount
    amount_received      = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)  # Actual amount received (may differ)
    variance_reason      = models.CharField(max_length=255, blank=True, default='')  # Explanation when amount_received ≠ amount
    due_date             = models.DateField(null=True, blank=True)
    invoice_date         = models.DateField(null=True, blank=True)   # Set when Finance marks Invoiced
    # FIN-M-B3 (R7): M2/M3 only; blank on M1 and on rows invoiced before B3. Unique across live
    # projects, compared trimmed and case-insensitive, checked in the view (no DB index).
    invoice_number       = models.CharField(max_length=50, blank=True, default='')
    # FIN-M-B3: what Finance invoiced. Its own column so BD's agreed `amount` stays as set
    # and a difference between the two stays visible. Null until invoiced.
    invoice_amount       = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    received_date        = models.DateField(null=True, blank=True)   # Set when Finance marks Received
    status               = models.CharField(max_length=20, choices=STATUS_CHOICES, default=PENDING)
    created_by           = models.ForeignKey(UserProfile, null=True, blank=True, on_delete=models.SET_NULL)

    # FIN-M-B5-5a (FR37 option b): a milestone that was Received before client receipts
    # existed. Set only by mark_legacy_received_milestones, never cleared. Such a milestone
    # stays Received; its money is the legacy figures below until a confirmed receipt exists.
    received_before_receipts = models.BooleanField(default=False)
    legacy_amount_received = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)  # amount_received as it stood when marked; may be blank
    legacy_received_date   = models.DateField(null=True, blank=True)        # received_date as it stood when marked (the old save day)
    legacy_marked_at       = models.DateTimeField(null=True, blank=True)    # when the command marked it

    class Meta:
        ordering = ['milestone_name']
        constraints = [
            # OCF-0b (Y1): a site holds one M1, one M2 and one M3. The safety net, not the
            # normal path: activation, milestone_create and set_milestone_amounts lock the
            # site and look first, so none of them should ever reach it.
            models.UniqueConstraint(
                fields=['project', 'milestone_name'],
                name='one_milestone_per_name_per_site',
            ),
        ]

    def __str__(self):
        return f"{self.project.project_id} — {self.milestone_name}"


class PaymentReceipt(models.Model):
    """ONE RECORD PER CLIENT PAYMENT RECEIVED AGAINST A MILESTONE (FIN-M-B5-2, FR1-FR3).

    The site's BD (M1-M3, FR44) or the PM side records a receipt; another Finance user confirms it against
    the bank (FR2, FR11). Only confirmed money counts; recorded-but-unconfirmed is shown
    apart. projects/receipts.py is the ONLY code that creates or changes a row — no save()
    override, no signal — and every status move writes one StatusTransition
    (subject_type 'payment_receipt') and one ActivityLog line there.

    NOTHING IS EDITED AFTER IT IS WRITTEN (D3). The figures are fixed at recording; a wrong
    one is rejected by Finance and a corrected receipt is a NEW row (FR19). The one
    exception is a legacy "amount needed" row, whose figures Finance types once from the
    bank statement (D2) — that is filling a blank, not changing a figure.

    THE MILESTONE FOLLOWS ITS CONFIRMED RECEIPTS (FIN-M-B5-5a, FR10/FR24). Confirming or
    undoing a confirmation calls receipts.recompute_milestone_from_receipts(), which moves
    the milestone's status, amount_received and received_date — only while
    CLIENT_RECEIPTS_LIVE is on (FR38). The receipt row itself still never writes the
    milestone; recompute is the one place that does it from receipts.

    The proof file is NOT a FileField: private files live in the Supabase delivery bucket
    and the row records bucket and path (the TenderDocument precedent), written only from
    receipt_storage.store_receipt_proof()'s return.
    """

    RECORDED      = 'recorded'
    QUERIED       = 'queried'
    CONFIRMED     = 'confirmed'
    REJECTED      = 'rejected'
    # FR16: an old receipt with no amount, created only by FIN-M-B5-7's migration command.
    # The one status in which amount, date and mode may be blank (database rule below).
    AMOUNT_NEEDED = 'amount_needed'
    STATUS_CHOICES = [
        (RECORDED,      'Recorded'),
        (QUERIED,       'Queried'),
        (CONFIRMED,     'Confirmed'),
        (REJECTED,      'Rejected'),
        (AMOUNT_NEEDED, 'Amount needed'),
    ]

    CASH          = 'cash'
    UPI           = 'upi'
    BANK_TRANSFER = 'bank_transfer'
    CHEQUE        = 'cheque'
    OTHER         = 'other'
    MODE_CHOICES = [
        (CASH,          'Cash'),
        (UPI,           'UPI'),
        (BANK_TRANSFER, 'NEFT/RTGS/IMPS'),
        (CHEQUE,        'Cheque'),
        (OTHER,         'Other'),
    ]

    ENTERED  = 'entered'
    MIGRATED = 'migrated'
    SOURCE_CHOICES = [(ENTERED, 'Entered'), (MIGRATED, 'Migrated')]

    milestone = models.ForeignKey(
        PaymentMilestone, on_delete=models.PROTECT, related_name='receipts',
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, db_index=True)
    # Same precision as PaymentMilestone.amount, so totals compare without rounding.
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)  # blank only while amount_needed
    date_received = models.DateField(null=True, blank=True)  # the typed day the money arrived (FR13); blank only while amount_needed
    mode = models.CharField(max_length=20, choices=MODE_CHOICES, blank=True, default='')  # '' only while amount_needed
    reference = models.CharField(max_length=100, blank=True, default='')  # UTR / cheque number; optional for every mode (D9)
    note = models.TextField(blank=True, default='')  # required when mode is Other (D9), checked by the writer

    # Proof file (FR17), optional. Bucket and path, never a URL; '' when no proof.
    proof_bucket       = models.CharField(max_length=100, blank=True, default='')  # bucket at upload time; links are signed here, never in today's setting
    proof_path         = models.CharField(max_length=500, blank=True, default='')  # receipt_proofs/<project pk>/<uuid>.<ext>; unique when set (constraint below)
    proof_name         = models.CharField(max_length=255, blank=True, default='')  # as uploaded; never used in the path and never written to a log line
    proof_content_type = models.CharField(max_length=100, blank=True, default='')
    proof_size         = models.PositiveIntegerField(null=True, blank=True)  # bytes

    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default=ENTERED)  # 'migrated' only from FIN-M-B5-7's command (FR16)

    # Empty only on a migrated row whose original recorder cannot be recovered (Q8); the
    # database rule payment_receipt_recorder_unless_migrated enforces it.
    recorded_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='payment_receipts_recorded',
    )
    # default=, not auto_now_add=: FIN-M-B5-7 must be able to carry an old receipt's
    # original time, and auto_now_add cannot be set explicitly (the StatusTransition
    # occurred_at precedent).
    recorded_at = models.DateTimeField(default=timezone.now)

    # D2: the Finance user who typed a legacy row's figures. FR11 — they may not confirm it.
    completed_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='payment_receipts_completed',
    )
    completed_at = models.DateTimeField(null=True, blank=True)

    # Empty on a confirmed MIGRATED row: shown as "migrated — entered by Finance before
    # 17 Nov", never as a person (FR16).
    confirmed_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='payment_receipts_confirmed',
    )
    confirmed_at = models.DateTimeField(null=True, blank=True)
    overpayment_note = models.TextField(blank=True, default='')  # FR20: why Finance confirmed beyond the agreed amount

    rejected_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='payment_receipts_rejected',
    )
    rejected_at = models.DateTimeField(null=True, blank=True)
    reject_reason = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-recorded_at']
        constraints = [
            # A receipt of zero or less is not money received.
            models.CheckConstraint(
                condition=models.Q(amount__isnull=True) | models.Q(amount__gt=0),
                name='payment_receipt_amount_positive',
            ),
            # FR3: no receipt without amount, date and mode — except a legacy row that is
            # waiting for Finance to type them (D1).
            models.CheckConstraint(
                condition=(models.Q(status='amount_needed')
                           | (models.Q(amount__isnull=False)
                              & models.Q(date_received__isnull=False)
                              & ~models.Q(mode=''))),
                name='payment_receipt_figures_unless_amount_needed',
            ),
            # A confirmation is stamped; its confirmer is a person unless the row was
            # migrated (FR16).
            models.CheckConstraint(
                condition=(~models.Q(status='confirmed')
                           | (models.Q(confirmed_at__isnull=False)
                              & (models.Q(confirmed_by__isnull=False)
                                 | models.Q(source='migrated')))),
                name='payment_receipt_confirmed_stamped',
            ),
            # FR19: a rejection says why, and who.
            models.CheckConstraint(
                condition=(~models.Q(status='rejected')
                           | (models.Q(rejected_at__isnull=False)
                              & models.Q(rejected_by__isnull=False)
                              & ~models.Q(reject_reason=''))),
                name='payment_receipt_rejected_has_reason',
            ),
            # Q8: every entered receipt names its recorder.
            models.CheckConstraint(
                condition=models.Q(recorded_by__isnull=False) | models.Q(source='migrated'),
                name='payment_receipt_recorder_unless_migrated',
            ),
            # Partial: a plain unique on a blank-allowed column would refuse the second
            # receipt that has no proof.
            models.UniqueConstraint(
                fields=['proof_path'], condition=~models.Q(proof_path=''),
                name='payment_receipt_proof_path_unique',
            ),
        ]

    def __str__(self):
        return f"Receipt {self.pk} ({self.status}) on milestone {self.milestone_id}"


class PaymentReceiptQuery(models.Model):
    """FINANCE ASKS, THE RECORDER ANSWERS (FR19) — PaymentRequestHold's shape.

    One row per query, never edited after it is written: `reason` and `raised_by` at
    creation; `answer`, `answered_by` and `answered_at` once, together. A receipt may be
    queried more than once; each query is a new row, so the whole exchange stays readable.

    A REJECTION LEAVES AN OPEN QUERY OPEN (ruling Q5, the hold precedent): it was
    overruled, not answered, and marking it answered would put words in the recorder's
    mouth. So "open" means answered_at IS NULL *and* the receipt is still `queried` —
    receipts.open_receipt_queries() is the one reader, and any later counter must use it.

    Not a StatusTransition subject: the receipt's own move (recorded -> queried -> recorded)
    is recorded against the receipt, and recording the query too would count one event twice.
    """

    receipt = models.ForeignKey(
        PaymentReceipt, on_delete=models.PROTECT, related_name='queries',
    )
    reason = models.TextField()  # required (constraint below): a query with no reason gives the recorder nothing to answer
    raised_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='payment_receipt_queries_raised',
    )
    raised_at = models.DateTimeField(default=timezone.now)

    answer = models.TextField(blank=True, default='')  # text only (D3): never changes the figures
    answered_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='payment_receipt_queries_answered',
    )
    answered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-raised_at']
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(reason=''),
                name='payment_receipt_query_needs_reason',
            ),
            # An answer is a whole event or none of it: all three set, or all three blank.
            models.CheckConstraint(
                condition=((models.Q(answer='') & models.Q(answered_by__isnull=True)
                            & models.Q(answered_at__isnull=True))
                           | (~models.Q(answer='') & models.Q(answered_by__isnull=False)
                              & models.Q(answered_at__isnull=False))),
                name='payment_receipt_answer_needs_answerer',
            ),
            # At most one unanswered query per receipt (the hold's partial index shape).
            models.UniqueConstraint(
                fields=['receipt'], condition=models.Q(answered_at__isnull=True),
                name='uniq_open_query_per_payment_receipt',
            ),
        ]

    def __str__(self):
        state = 'answered' if self.answered_at else 'unanswered'
        return f"Query ({state}) on receipt {self.receipt_id}"


def _epc_figure_recorded_q(value, prefix):
    """FIN-P-B1 answer 5: a figure and its provenance are set together or not at all.
    Set means value, source, who and role are all filled; blank means all four empty."""
    return ((models.Q(**{f'{value}__isnull': True}) & models.Q(**{f'{prefix}_source': ''})
             & models.Q(**{f'{prefix}_entered_by__isnull': True})
             & models.Q(**{f'{prefix}_entered_role': ''}))
            | (models.Q(**{f'{value}__isnull': False}) & ~models.Q(**{f'{prefix}_source': ''})
               & models.Q(**{f'{prefix}_entered_by__isnull': False})
               & ~models.Q(**{f'{prefix}_entered_role': ''})))


class EpcProfitRecord(models.Model):
    """ONE FINANCE RECORD PER RESIDENTIAL CUSTOMER FOR THE EPC PROFIT REPORT (FIN-P-B1).

    Finance's own copy of four figures, every one including GST (F3): advance month, sold
    size, order amount and direct cost. PMS figures only PRE-FILL it (F1); nothing here is
    read back into a project, milestone, receipt, order, payment or bill, and nothing here
    changes when they change. A confirmed row is locked and is itself the snapshot (F6);
    the PMS order amount and advance month at confirmation are kept beside it so a later
    PMS difference can be flagged.

    projects/epc_profit.py is the ONLY writer — no save() override, no signal — and it
    writes one EpcProfitHistory row per change. Nothing goes to ActivityLog or
    StatusTransition (F12): project timelines show those to PMs and Site Engineers, and
    these figures are Finance's.

    A row exists only after the first save for a customer (F16); the entry screen lists
    in-scope projects live. A hand-added customer has no project and may be linked later
    (F7).
    """

    ENTERED   = 'entered'
    CONFIRMED = 'confirmed'
    STATUS_CHOICES = [(ENTERED, 'Entered'), (CONFIRMED, 'Confirmed')]

    # Where a figure came from (F2, answer 4). The writer turns typed/uploaded into `pms`
    # when month, size or amount equals the live pre-fill; direct cost is never `pms`.
    # `calculated` (direct cost only) exists for the purchases-based figure (F18) and is
    # refused by the writer until that session.
    SOURCE_PMS        = 'pms'
    SOURCE_TYPED      = 'typed'
    SOURCE_UPLOADED   = 'uploaded'
    SOURCE_CALCULATED = 'calculated'
    SOURCE_CHOICES = [
        (SOURCE_PMS,        'PMS pre-fill'),
        (SOURCE_TYPED,      'Typed'),
        (SOURCE_UPLOADED,   'Uploaded'),
        (SOURCE_CALCULATED, 'Calculated'),
    ]

    # PROTECT (answer 8): a hard delete of a site with a Finance record is refused, never
    # cascaded or turned silently into a hand-added customer. A soft delete leaves the
    # link as it is. OneToOne makes "at most one record per project" a database rule (F7);
    # NULL (hand-added) may repeat.
    project = models.OneToOneField(
        Project, on_delete=models.PROTECT, null=True, blank=True,
        related_name='epc_profit_record',
    )
    customer_name = models.CharField(max_length=200)  # Finance's display name; first set from Project.customer_name, then Finance-only

    advance_month = models.DateField(null=True, blank=True)  # always the 1st of the month (constraint); the month the advance arrived
    advance_month_source = models.CharField(max_length=10, choices=SOURCE_CHOICES, blank=True, default='')
    advance_month_entered_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    advance_month_entered_role = models.CharField(max_length=20, blank=True, default='')  # role at entry, kept though roles change

    sold_size_kw = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)  # Project.dc_capacity_kw's precision
    sold_size_source = models.CharField(max_length=10, choices=SOURCE_CHOICES, blank=True, default='')
    sold_size_entered_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    sold_size_entered_role = models.CharField(max_length=20, blank=True, default='')

    order_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)  # Project.contract_value's precision; incl. GST
    order_amount_source = models.CharField(max_length=10, choices=SOURCE_CHOICES, blank=True, default='')
    order_amount_entered_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    order_amount_entered_role = models.CharField(max_length=20, blank=True, default='')

    direct_cost = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)  # one total per customer (F18); incl. GST
    direct_cost_complete = models.BooleanField(default=False)  # Finance says the total is final; confirm needs it (F5)
    direct_cost_source = models.CharField(max_length=10, choices=SOURCE_CHOICES, blank=True, default='')
    direct_cost_entered_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    direct_cost_entered_role = models.CharField(max_length=20, blank=True, default='')

    left_out = models.BooleanField(default=False)  # F8: kept out of the report; reversible
    left_out_note = models.TextField(blank=True, default='')  # why; required while left out, cleared on bring-back (history keeps it)

    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=ENTERED)
    confirmed_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    confirmed_at = models.DateTimeField(null=True, blank=True)
    # What PMS held when the row was confirmed (F6), so a later PMS change can be flagged.
    # Blank on a hand-added customer or when PMS held nothing. Cleared by undo; the undo's
    # history row keeps them (answer 9).
    pms_order_amount_at_confirm = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    pms_advance_month_at_confirm = models.DateField(null=True, blank=True)

    # default=, not auto_now(_add): the writer stamps these itself, the receipts precedent.
    created_by = models.ForeignKey('UserProfile', on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)
    updated_by = models.ForeignKey('UserProfile', on_delete=models.PROTECT, related_name='+')
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['customer_name', 'pk']
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(customer_name=''),
                name='epc_profit_name_required',
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=['entered', 'confirmed']),
                name='epc_profit_status_valid',
            ),
            # A month is stored as its 1st, so two entries of May compare equal.
            models.CheckConstraint(
                condition=models.Q(advance_month__isnull=True) | models.Q(advance_month__day=1),
                name='epc_profit_month_is_first',
            ),
            models.CheckConstraint(
                condition=models.Q(sold_size_kw__isnull=True) | models.Q(sold_size_kw__gt=0),
                name='epc_profit_size_positive',
            ),
            models.CheckConstraint(
                condition=models.Q(order_amount__isnull=True) | models.Q(order_amount__gt=0),
                name='epc_profit_order_amount_positive',
            ),
            models.CheckConstraint(
                condition=models.Q(direct_cost__isnull=True) | models.Q(direct_cost__gt=0),
                name='epc_profit_direct_cost_positive',
            ),
            models.CheckConstraint(
                condition=models.Q(direct_cost_complete=False) | models.Q(direct_cost__isnull=False),
                name='epc_profit_complete_needs_cost',
            ),
            # Which sources each figure may carry (answer 4): direct cost is never a PMS
            # pre-fill, and only direct cost can be calculated.
            models.CheckConstraint(
                condition=models.Q(advance_month_source__in=['', 'pms', 'typed', 'uploaded']),
                name='epc_profit_month_source_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(sold_size_source__in=['', 'pms', 'typed', 'uploaded']),
                name='epc_profit_size_source_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(order_amount_source__in=['', 'pms', 'typed', 'uploaded']),
                name='epc_profit_order_amount_source_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(direct_cost_source__in=['', 'typed', 'uploaded', 'calculated']),
                name='epc_profit_direct_cost_source_valid',
            ),
            models.CheckConstraint(
                condition=_epc_figure_recorded_q('advance_month', 'advance_month'),
                name='epc_profit_month_provenance',
            ),
            models.CheckConstraint(
                condition=_epc_figure_recorded_q('sold_size_kw', 'sold_size'),
                name='epc_profit_size_provenance',
            ),
            models.CheckConstraint(
                condition=_epc_figure_recorded_q('order_amount', 'order_amount'),
                name='epc_profit_order_amount_provenance',
            ),
            models.CheckConstraint(
                condition=_epc_figure_recorded_q('direct_cost', 'direct_cost'),
                name='epc_profit_direct_cost_provenance',
            ),
            # F8: leaving a customer out says why.
            models.CheckConstraint(
                condition=models.Q(left_out=False) | ~models.Q(left_out_note=''),
                name='epc_profit_left_out_needs_note',
            ),
            # F5/F6: a confirmed row is complete, stamped and in the report; an entered row
            # carries no confirmation stamp or PMS snapshot (undo clears them, answer 9).
            models.CheckConstraint(
                condition=((models.Q(status='confirmed')
                            & models.Q(advance_month__isnull=False)
                            & models.Q(sold_size_kw__isnull=False)
                            & models.Q(order_amount__isnull=False)
                            & models.Q(direct_cost__isnull=False)
                            & models.Q(direct_cost_complete=True)
                            & models.Q(confirmed_by__isnull=False)
                            & models.Q(confirmed_at__isnull=False)
                            & models.Q(left_out=False))
                           | (models.Q(status='entered')
                              & models.Q(confirmed_by__isnull=True)
                              & models.Q(confirmed_at__isnull=True)
                              & models.Q(pms_order_amount_at_confirm__isnull=True)
                              & models.Q(pms_advance_month_at_confirm__isnull=True))),
                name='epc_profit_confirmed_complete',
            ),
        ]

    def __str__(self):
        # No money here: the Django admin's delete-confirmation page prints this when a
        # protected project is deleted.
        return f"EPC profit record {self.pk}: {self.customer_name}"


class EpcProfitHistory(models.Model):
    """ONE ROW PER CHANGE TO AN EpcProfitRecord (FIN-P-B1, F12). Append-only.

    Written only by projects/epc_profit.py, which never edits or deletes a row (a test
    pins that). Kept apart from ActivityLog and StatusTransition because the project
    timeline shows those to PMs and Site Engineers. Values are stored as text, as the
    record held them, so the row stays readable whatever the field's type.
    """

    CREATED       = 'created'
    ADDED_BY_HAND = 'added_by_hand'
    SET           = 'set'
    CLEARED       = 'cleared'
    CONFIRMED     = 'confirmed'
    UNDONE        = 'undone'
    LEFT_OUT      = 'left_out'
    BROUGHT_BACK  = 'brought_back'
    LINKED        = 'linked'
    ACTION_CHOICES = [
        (CREATED,       'Created'),
        (ADDED_BY_HAND, 'Added by hand'),
        (SET,           'Set'),
        (CLEARED,       'Cleared'),
        (CONFIRMED,     'Confirmed'),
        (UNDONE,        'Confirmation undone'),
        (LEFT_OUT,      'Left out'),
        (BROUGHT_BACK,  'Brought back'),
        (LINKED,        'Linked to a project'),
    ]

    record = models.ForeignKey(EpcProfitRecord, on_delete=models.PROTECT, related_name='history')
    at = models.DateTimeField(default=timezone.now)
    by = models.ForeignKey('UserProfile', on_delete=models.PROTECT, related_name='+')
    by_role = models.CharField(max_length=20, blank=True, default='')  # role at the time, kept though roles change
    action = models.CharField(max_length=20, choices=ACTION_CHOICES)
    field = models.CharField(max_length=40, blank=True, default='')  # record field name for set/cleared; '' otherwise
    old_value = models.TextField(blank=True, default='')
    new_value = models.TextField(blank=True, default='')
    source = models.CharField(max_length=10, blank=True, default='')  # the figure's source after a set ('' for other actions)
    note = models.TextField(blank=True, default='')  # required for undo, leave out and bring back (checked by the writer)

    class Meta:
        ordering = ['at', 'pk']

    def __str__(self):
        return f"EPC profit history {self.pk} ({self.action}) on record {self.record_id}"


class TaskAttachment(models.Model):
    """File (document or photo) attached to a specific task. Stored in Supabase; soft-deleted here."""

    DOCUMENT = 'Document'
    PHOTO    = 'Photo'
    FILE_TYPE_CHOICES = [(DOCUMENT, 'Document'), (PHOTO, 'Photo')]

    task         = models.ForeignKey(Task, on_delete=models.CASCADE, related_name='attachments')
    uploaded_by  = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='task_attachments',
    )
    file_name    = models.CharField(max_length=255)
    file_url     = models.URLField(max_length=1000)   # Public Supabase URL for direct browser access
    supabase_path = models.CharField(max_length=500)  # Path within the Supabase bucket; used for deletion
    thumb_path   = models.CharField(max_length=500, blank=True, default='')  # STOR-P2a: 320 px JPEG thumbnail in the same bucket, drawn in tiles only; '' = none, draw the original
    file_type    = models.CharField(max_length=20, choices=FILE_TYPE_CHOICES)
    file_size_kb = models.PositiveIntegerField(default=0)
    uploaded_at  = models.DateTimeField(auto_now_add=True)
    is_deleted   = models.BooleanField(default=False)  # Soft delete — purge_deleted_files command hard-deletes after FILE_RETENTION_DAYS
    deleted_at   = models.DateTimeField(null=True, blank=True)
    deleted_by   = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='deleted_task_attachments',
    )

    class Meta:
        ordering = ['-uploaded_at']

    def __str__(self):
        return f"Task {self.task_id} — {self.file_name}"


class Issue(models.Model):
    """A blocker or problem raised against a project or a specific task."""

    LOW      = 'Low'
    MEDIUM   = 'Medium'
    HIGH     = 'High'
    CRITICAL = 'Critical'
    SEVERITY_CHOICES = [
        (LOW,      'Low'),
        (MEDIUM,   'Medium'),
        (HIGH,     'High'),
        (CRITICAL, 'Critical'),
    ]

    # Workflow: Open → In Progress → Resolved (by anyone) → Closed (by PM only)
    # PM can also reopen a Resolved issue back to Open
    OPEN        = 'Open'
    IN_PROGRESS = 'In Progress'
    RESOLVED    = 'Resolved'
    CLOSED      = 'Closed'
    STATUS_CHOICES = [
        (OPEN,        'Open'),
        (IN_PROGRESS, 'In Progress'),
        (RESOLVED,    'Resolved'),
        (CLOSED,      'Closed'),
    ]

    project         = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='issues')
    task            = models.ForeignKey(Task, on_delete=models.SET_NULL, null=True, blank=True, related_name='issues')  # Null for project-level issues not tied to a task
    delivery_challan = models.ForeignKey(  # Null unless the issue was raised directly against a specific delivery
        'DeliveryChallan', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='issues',
    )
    title           = models.CharField(max_length=200)
    description     = models.TextField(blank=True, default='')
    severity        = models.CharField(max_length=20, choices=SEVERITY_CHOICES, default=MEDIUM)
    status          = models.CharField(max_length=20, choices=STATUS_CHOICES, default=OPEN)
    raised_by       = models.ForeignKey(
        'UserProfile', on_delete=models.SET_NULL, null=True, blank=True, related_name='raised_issues',
    )
    assigned_to     = models.ForeignKey(
        'UserProfile', on_delete=models.SET_NULL, null=True, blank=True, related_name='assigned_issues',
    )
    raised_at       = models.DateTimeField(auto_now_add=True)
    due_date        = models.DateField(null=True, blank=True)
    resolved_at     = models.DateTimeField(null=True, blank=True)  # Set when status transitions to Resolved
    closed_at       = models.DateTimeField(null=True, blank=True)  # Set when PM closes the issue
    resolution_note = models.TextField(blank=True, default='')    # Required text when resolving

    class Meta:
        ordering = ['-raised_at']

    def __str__(self):
        return f"{self.project.project_id} — {self.title}"


class ActivityLog(models.Model):
    """Append-only audit log. Written by log_activity(); never edited after creation."""

    project     = models.ForeignKey(
        Project, on_delete=models.CASCADE, null=True, blank=True, related_name='activity_logs',
    )
    actor       = models.ForeignKey(
        'UserProfile', on_delete=models.SET_NULL, null=True, blank=True, related_name='activity_logs',
    )
    action      = models.CharField(max_length=255)   # Human-readable description of what happened
    # Stable machine-readable event key for querying (e.g. 'task_assigned', 'issue_resolved').
    # Blank on existing rows and on the ~80 call sites not yet retrofitted — populated only where
    # this feature logs, or where the EOD digest queries. Never string-match `action`; filter this.
    action_code = models.CharField(max_length=50, blank=True, db_index=True, default='')
    entity_type = models.CharField(max_length=50, blank=True, default='')   # e.g. 'Task', 'Issue', 'BOQ', 'File'
    entity_id   = models.PositiveIntegerField(null=True, blank=True)         # PK of the affected object
    timestamp   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-timestamp']
        indexes = [
            # RPT-B1 (D12): every report and "Active today" filters this table on a
            # timestamp range; without it each one is a sequential scan (RPT-A T12).
            models.Index(fields=['timestamp'], name='actlog_timestamp_idx'),
        ]

    def __str__(self):
        return f"{self.timestamp:%Y-%m-%d %H:%M} — {self.action}"


class Comment(models.Model):
    """Threaded comment on a task or issue. One level deep: comment → reply only."""

    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name='comments'
    )
    task = models.ForeignKey(
        Task, on_delete=models.CASCADE,
        null=True, blank=True, related_name='comments'
    )
    issue = models.ForeignKey(
        Issue, on_delete=models.CASCADE,
        null=True, blank=True, related_name='comments'
    )
    parent = models.ForeignKey(
        'self', on_delete=models.CASCADE,
        null=True, blank=True, related_name='replies'  # Non-null only for replies; replies cannot themselves have replies
    )
    author = models.ForeignKey(
        UserProfile, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='comments'
    )
    body       = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    is_deleted = models.BooleanField(default=False)  # Soft delete — body should be replaced with placeholder in templates
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"Comment by {self.author} at {self.created_at:%Y-%m-%d %H:%M}"


class DeliveryChallan(models.Model):
    """Delivery Challan raised by SCM for incoming materials."""

    # Status reflects aggregate receipt state across all line items
    EXPECTED           = 'Expected'
    PARTIALLY_RECEIVED = 'Partially Received'
    RECEIVED           = 'Received'
    REJECTED           = 'Rejected'
    STATUS_CHOICES = [
        (EXPECTED,           'Expected'),
        (PARTIALLY_RECEIVED, 'Partially Received'),
        (RECEIVED,           'Received'),
        (REJECTED,           'Rejected'),
    ]

    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name='delivery_challans'
    )
    vendor = models.ForeignKey(
        Vendor, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='delivery_challans'
    )
    # VND-1: "Other / TBD" on the challan forms. SCM saved the challan before the vendor
    # was known, or the vendor is not in the list. Never a Vendor row called "TBD": every
    # active vendor is offered on the order and payment forms too. No vendor AND no flag
    # still means nobody filled it in (challans from before the form asked).
    # db_default as well as default: code from before the migration names neither column,
    # so its INSERT must still succeed while a deploy or a rollback is under way.
    vendor_tbd      = models.BooleanField(default=False, db_default=False)  # SCM picked Other / TBD; vendor is then empty (checked below)
    vendor_tbd_name = models.CharField(max_length=200, blank=True, default='', db_default='')  # What SCM typed beside Other / TBD, if anything; '' otherwise
    po_number = models.CharField(max_length=100, blank=True, default='')
    # po_number is a free-text reference to external PO (Excel/Zoho Inventory)
    # PO creation inside SolarPMS is Phase 2 scope — do NOT add PO model today

    # WHICH WAREHOUSE THIS MATERIAL LEFT. 'Warehouse' is the label every user sees; the
    # model is `StockLocation` because it is the same physical place stock is received
    # into and held at, not a second concept (see its section note).
    #
    # PROTECT, NOT CASCADE OR SET_NULL. Deleting a location must never take delivery
    # records with it, and must not quietly erase which building the material came from
    # either — a refused delete is a state an admin can see and resolve, and retirement
    # already has a spelling here: `is_active=False`, which leaves history readable.
    #
    # NULLABLE because every challan that already exists predates this column and has no
    # honest value for it. Optional on submit for the pilot; making it required is a
    # question for the session that has a warehouse entry screen to point people at.
    issued_from_warehouse = models.ForeignKey(
        'StockLocation', null=True, blank=True, on_delete=models.PROTECT,
        related_name='delivery_challans',
    )

    dc_number = models.CharField(max_length=100)
    # dc_number: challan number printed on vendor's delivery document

    dc_date                = models.DateField()
    expected_delivery_date = models.DateField(null=True, blank=True)
    status = models.CharField(
        max_length=30, choices=STATUS_CHOICES, default=EXPECTED
    )
    notes      = models.TextField(blank=True, default='')
    created_by = models.ForeignKey(
        UserProfile, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='created_challans'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    # DC-K: the create form's ?key= (submission_guard), the R-14 idempotency key as on
    # VendorOrder. Read only by create_delivery_challan. null (not '') so the unique
    # index admits every keyless row: challans from before DC-K, seeds, keyless POSTs.
    client_uuid = models.UUIDField(null=True, unique=True, editable=False)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            # A challan has a real vendor or is TBD, never both, or a screen and the
            # register's filter could disagree about which it is.
            models.CheckConstraint(
                condition=models.Q(vendor_tbd=False) | models.Q(vendor__isnull=True),
                name='dc_vendor_tbd_has_no_vendor'),
            # A name left behind after a real vendor was chosen would be a second answer.
            models.CheckConstraint(
                condition=models.Q(vendor_tbd_name='') | models.Q(vendor_tbd=True),
                name='dc_vendor_tbd_name_needs_tbd'),
        ]

    def __str__(self):
        return f"DC-{self.dc_number} ({self.project.project_id})"

    @property
    def vendor_text(self):
        """The vendor as every screen, email and history line prints it (VND-1, V6): the
        vendor's name, "TBD", "TBD (typed name)", or '' when nobody filled it in, so each
        place keeps its own words for that. Plain text: whoever builds HTML escapes it.
        Reads no more than challan.vendor did, so a list still needs select_related."""
        if self.vendor_id is not None:
            return self.vendor.name
        if not self.vendor_tbd:
            return ''
        return f'TBD ({self.vendor_tbd_name})' if self.vendor_tbd_name else 'TBD'


class DCLineItem(models.Model):
    """Individual material line item within a Delivery Challan."""

    # BOQ categories — must match BOQItem category choices exactly
    SOLAR_MODULES = 'Solar Modules'
    STRUCTURE     = 'Structure'
    INVERTER      = 'Inverter'
    BOS           = 'BOS'
    CATEGORY_CHOICES = [
        (SOLAR_MODULES, 'Solar Modules'),
        (STRUCTURE,     'Structure'),
        (INVERTER,      'Inverter'),
        (BOS,           'BOS'),
    ]

    # Condition of received items — Damaged auto-triggers partial status
    GOOD    = 'Good'
    DAMAGED = 'Damaged'
    PARTIAL = 'Partial'
    CONDITION_CHOICES = [
        (GOOD,    'Good'),
        (DAMAGED, 'Damaged'),
        (PARTIAL, 'Partial'),
    ]

    challan          = models.ForeignKey(
        DeliveryChallan, on_delete=models.CASCADE, related_name='line_items'
    )
    boq_category     = models.CharField(max_length=50, choices=CATEGORY_CHOICES)
    item_description = models.CharField(max_length=255)
    ordered_quantity = models.DecimalField(max_digits=10, decimal_places=2)
    unit             = models.CharField(max_length=20, default='Nos')

    # BOS-B2a: which catalogue item this line is, copying VendorOrderLine. Set on a BOS line
    # of a RESCO or CAPEX challan by the server, never from posted text; empty on every
    # other line, on lines from before BOS-B2a, and on an item SCM typed because it is not
    # in the list. Never a link to a BOQItem: the BOQ picker, clear and ACCB remove delete
    # and recreate those rows in normal design work.
    item_master = models.ForeignKey(
        'BOQItemMaster', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='dc_lines',
    )
    # db_default as well as default: code from before the migration names neither column,
    # so its INSERT must still succeed while a deploy or a rollback is under way.
    item_code       = models.CharField(max_length=32, blank=True, default='', db_default='')  # Saved copy of item_master.code, so the line still names its item if the catalogue row goes
    accb_config_key = models.CharField(max_length=512, null=True, blank=True)  # OPX-273 only: ACCBConfig.config_key, which keeps two ACCB configurations apart
    # received_quantity and condition filled by SE during GRN confirmation
    received_quantity = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    condition = models.CharField(
        max_length=20, choices=CONDITION_CHOICES,
        null=True, blank=True
    )
    damaged_quantity = models.PositiveIntegerField(default=0)  # How many of received_quantity arrived damaged — precise complement to received_quantity
    grn_date         = models.DateField(null=True, blank=True)
    grn_confirmed_by = models.ForeignKey(
        UserProfile, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='confirmed_line_items'
    )
    grn_notes = models.TextField(blank=True, default='')

    # ── On-behalf receipt ───────────────────────────────────────────────────
    #
    # THE PAIR MOVES TOGETHER, following PunchPoint's waiver columns: a flag, and the
    # stated reason that makes the flag readable. A receipt recorded by somebody other
    # than the person who took delivery is acceptable, and it must say so.
    #
    # WHAT THIS FIXES. `override_grn` used to write the quantities and leave
    # `grn_confirmed_by` alone. On a line an engineer had already confirmed that is
    # right — the original submitter is preserved, and a test pins it. On a line NOBODY
    # had confirmed it left the column NULL, so the receipt rendered as recorded by
    # nobody on both surfaces that display it. `grn_confirmed_by` now names whoever
    # actually recorded it, and this flag is what keeps that honest: the column means
    # "who recorded this receipt", not "who took delivery", and on an on-behalf row
    # those are different people.
    #
    # DELIBERATELY ACTOR-NEUTRAL. Not `grn_by_scm`, not an `is_scm_override`. SCM is
    # the only role that can reach the override endpoint TODAY; warehouse keepers
    # (`UserProfile.is_warehouse_keeper`) are expected to receive alongside the site
    # engineer once they have a screen, and when that lands these two columns take it
    # without a rename or a migration. No column, helper or user-facing string in this
    # mechanism names a role.
    #
    # NOT SET ON A CORRECTION. A line that already has a confirmer keeps it and keeps
    # this flag as it stands — re-typing a quantity does not change who received the
    # material. A row that was recorded on behalf therefore stays marked through every
    # later correction, which is the truth about how that receipt was captured.
    grn_on_behalf        = models.BooleanField(default=False)
    # Required whenever the flag is set — CHECK constraint below, and refused at the
    # view before anything is written (see override_grn).
    grn_on_behalf_reason = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['boq_category']
        constraints = [
            # Same shape and the same reasoning as
            # `checklist_completion_no_requires_remarks`: the flag records that
            # something out of the ordinary happened, and a flag with no reason
            # records that it happened without saying why — the exact failure the
            # pair exists to prevent. Tests only the empty string; the field is NOT
            # NULL with default='', so there is no null case, and the view strips
            # whitespace before it ever reaches here.
            models.CheckConstraint(
                condition=~models.Q(grn_on_behalf=True, grn_on_behalf_reason=''),
                name='grn_on_behalf_requires_reason',
            ),
        ]

    def __str__(self):
        return f"{self.challan.dc_number} — {self.boq_category}: {self.item_description[:40]}"


#: NTF-DCG 4b (ruling A2): what a document attached at receipt is. Required on a receipt
#: document, never set on a challan-level one (the CHECK below holds both).
RECEIPT_DOCUMENT_SIGNED_DC = 'signed_dc'
RECEIPT_DOCUMENT_LR        = 'lr'
RECEIPT_DOCUMENT_PHOTO     = 'delivery_photo'
RECEIPT_DOCUMENT_OTHER     = 'other'
RECEIPT_DOCUMENT_TYPE_CHOICES = [
    (RECEIPT_DOCUMENT_SIGNED_DC, 'Signed DC copy'),
    (RECEIPT_DOCUMENT_LR,        'LR or bilty'),
    (RECEIPT_DOCUMENT_PHOTO,     'Delivery photo'),
    (RECEIPT_DOCUMENT_OTHER,     'Other'),
]


class DeliveryChallanAttachment(models.Model):
    """The vendor's own challan document, attached by SCM when the challan is created
    (DC-B2). Optional; up to ten per challan.

    NTF-DCG 4b: the same row also holds a document attached AT RECEIPT — a signed DC copy,
    LR/bilty or delivery photo — by the site engineer's confirm_grn or SCM's override_grn.
    Such a row has `receipt` set (the GoodsReceipt that submission wrote) and a
    `document_type`. Everything else — private bucket, no-prices tick, signed link per
    open, withdraw with reason — is DC-B2's, unchanged. The two kinds never mix on screen:
    the Challan Documents card and DC-B3's cap of 10 read `receipt IS NULL` only; receipt
    documents are listed under their receipt.

    SITE ENGINEERS READ THESE, so a document may never show a price. Every row records
    the uploader's confirmation that it does not (no_prices_confirmed, held true by a DB
    CHECK), and a file that slipped through anyway is WITHDRAWN by SCM or Admin, never
    deleted: the row and the stored object both stay, so what was shown and to whom can
    still be answered. A withdrawn file is invisible to everyone outside that audience.

    Append-only like CodRecord: no edit, no delete, no admin registration. Withdrawal is
    a guarded queryset update in views.delivery_challan_attachment_withdraw().

    PROTECT on the challan: a challan carrying a document cannot be deleted, which also
    makes the teardown commands and a project hard-delete refuse it (SECONDARY_FINDINGS).
    """
    challan = models.ForeignKey(
        DeliveryChallan, on_delete=models.PROTECT, related_name='attachments',
    )
    uploaded_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='dc_attachments_uploaded',
    )
    uploaded_at = models.DateTimeField(default=timezone.now)
    original_name = models.CharField(max_length=255)   # as uploaded; never used in the path
    bucket = models.CharField(max_length=100)          # SUPABASE_DELIVERY_BUCKET at write time
    path = models.CharField(max_length=500, unique=True)  # within `bucket`; uuid filename
    size = models.PositiveIntegerField()               # bytes
    mime = models.CharField(max_length=100)            # canonical type stored on the object, not the browser's claim
    no_prices_confirmed = models.BooleanField()        # the uploader's tick; CHECK holds it true

    withdrawn_at = models.DateTimeField(null=True, blank=True)  # NULL = live
    withdrawn_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='dc_attachments_withdrawn',
    )
    withdrawn_reason = models.TextField(blank=True, default='')  # mandatory once withdrawn

    # NTF-DCG 4b (ruling A1): the receipt this document was attached at; NULL on every
    # challan-level document. Set once, at create, inside the GRN's transaction — always a
    # receipt of this same challan (goods_receipts.link_receipt_documents; a CHECK cannot
    # compare two tables). PROTECT, as GoodsReceipt is append-only anyway.
    receipt = models.ForeignKey(
        'GoodsReceipt', on_delete=models.PROTECT, null=True, blank=True,
        related_name='documents',
    )
    document_type = models.CharField(  # A2: receipt documents only; '' on challan-level ones
        max_length=20, choices=RECEIPT_DOCUMENT_TYPE_CHOICES, blank=True, default='')

    class Meta:
        ordering = ['challan', 'uploaded_at', 'pk']
        constraints = [
            # A document is stored only with the no-prices confirmation; the view
            # refuses the whole create without it, and this is the backstop.
            models.CheckConstraint(
                condition=models.Q(no_prices_confirmed=True),
                name='dc_attachment_no_prices_confirmed'),
            # NTF-DCG 4b: a receipt document always says what it is; a challan-level one
            # never carries a type. Every row before 4b is challan-level with '', so the
            # constraint holds on existing data.
            models.CheckConstraint(
                condition=((models.Q(receipt__isnull=True) & models.Q(document_type=''))
                           | (models.Q(receipt__isnull=False)
                              & models.Q(document_type__in=[
                                  value for value, _ in RECEIPT_DOCUMENT_TYPE_CHOICES]))),
                name='dc_attachment_receipt_document_type'),
            # Withdrawal is when, who and why together, or none of them.
            models.CheckConstraint(
                condition=((models.Q(withdrawn_at__isnull=True)
                            & models.Q(withdrawn_by__isnull=True)
                            & models.Q(withdrawn_reason=''))
                           | (models.Q(withdrawn_at__isnull=False)
                              & models.Q(withdrawn_by__isnull=False)
                              & ~models.Q(withdrawn_reason=''))),
                name='dc_attachment_withdraw_fields'),
            models.CheckConstraint(
                condition=(models.Q(withdrawn_at__isnull=True)
                           | models.Q(withdrawn_at__gte=models.F('uploaded_at'))),
                name='dc_attachment_withdrawn_after_uploaded'),
        ]

    def __str__(self):
        return f"{self.challan.dc_number} — {self.original_name}"

    @property
    def is_live(self):
        return self.withdrawn_at is None

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'DeliveryChallanAttachment is append-only — a document is withdrawn '
                'through delivery_challan_attachment_withdraw(), never edited.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            'DeliveryChallanAttachment is append-only — a withdrawn document stays.')


class DCLineDamagePhoto(models.Model):
    """A photo of damaged material on one challan line, taken at GRN (DG-B).

    Written by confirm_grn and override_grn through grn_damage.record_damage(), never
    anywhere else: a GRN that leaves a line with damaged_quantity > 0 must leave that line
    with at least one LIVE photo (ruling R2), at most DC_DAMAGE_PHOTO_MAX_PER_LINE.

    ON THE LINE, NOT ON THE ISSUE (R3). The photo is evidence about what arrived, which
    stays true whatever happens to the Issue. `issue` is the damage Issue the photo was
    recorded under; an Open or In Progress Issue on the challan that has at least one
    photo linked IS the challan's damage Issue (R4) — Issue has no field for it.

    Append-only like DeliveryChallanAttachment: no edit, no delete, no admin
    registration. A photo is WITHDRAWN by SCM or Admin (views.dc_damage_photo_withdraw,
    a guarded queryset update), and the stored object is kept.

    PROTECT on the line: a line with damage evidence cannot be deleted, so a project
    hard-delete is refused, as DC-B2's attachments already make it. PROTECT on the
    issue too: no app path deletes an Issue on its own, and a shell delete must not
    silently unhook the evidence from the Issue it was raised under.
    """
    line = models.ForeignKey(
        DCLineItem, on_delete=models.PROTECT, related_name='damage_photos',
    )
    issue = models.ForeignKey(  # the damage Issue it was recorded under; set once, at create
        Issue, on_delete=models.PROTECT, null=True, blank=True, related_name='damage_photos',
    )
    # NTF-DCG 4a (ruling P5): the numbered receipt this photo was taken at, set once at
    # create by record_damage(). NULL on every photo stored before receipts existed, and
    # never back-filled: which pre-4a GRN a photo belonged to is not recorded anywhere.
    receipt = models.ForeignKey(
        'GoodsReceipt', on_delete=models.PROTECT, null=True, blank=True,
        related_name='damage_photos',
    )
    uploaded_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='dc_damage_photos_uploaded',
    )
    uploaded_at = models.DateTimeField(default=timezone.now)
    original_name = models.CharField(max_length=255)   # as uploaded; never used in the path
    bucket = models.CharField(max_length=100)          # SUPABASE_DELIVERY_BUCKET at write time
    path = models.CharField(max_length=500, unique=True)  # within `bucket`; uuid filename
    size = models.PositiveIntegerField()               # bytes
    mime = models.CharField(max_length=100)            # canonical type stored on the object

    withdrawn_at = models.DateTimeField(null=True, blank=True)  # NULL = live
    withdrawn_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='dc_damage_photos_withdrawn',
    )
    withdrawn_reason = models.TextField(blank=True, default='')  # mandatory once withdrawn

    class Meta:
        # Not ['line', ...]: ordering by a relation follows DCLineItem's own ordering
        # (boq_category), which interleaves two lines of one category. Readers that group
        # by line order by line_id explicitly.
        ordering = ['uploaded_at', 'pk']
        constraints = [
            # Photos only: the validator refuses anything else before upload, and this
            # is the backstop (ruling QA, in place of DC-B2's no-prices CHECK).
            models.CheckConstraint(
                condition=models.Q(mime__in=['image/jpeg', 'image/png']),
                name='dc_damage_photo_mime_image'),
            # Withdrawal is when, who and why together, or none of them.
            models.CheckConstraint(
                condition=((models.Q(withdrawn_at__isnull=True)
                            & models.Q(withdrawn_by__isnull=True)
                            & models.Q(withdrawn_reason=''))
                           | (models.Q(withdrawn_at__isnull=False)
                              & models.Q(withdrawn_by__isnull=False)
                              & ~models.Q(withdrawn_reason=''))),
                name='dc_damage_photo_withdraw_fields'),
            models.CheckConstraint(
                condition=(models.Q(withdrawn_at__isnull=True)
                           | models.Q(withdrawn_at__gte=models.F('uploaded_at'))),
                name='dc_damage_photo_withdrawn_after_uploaded'),
        ]

    def __str__(self):
        return f"{self.line} — {self.original_name}"

    @property
    def is_live(self):
        return self.withdrawn_at is None

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'DCLineDamagePhoto is append-only — a photo is withdrawn through '
                'dc_damage_photo_withdraw(), never edited.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            'DCLineDamagePhoto is append-only — a withdrawn photo stays.')


class DeliveryChallanRevision(models.Model):
    """One correction of a delivery challan after creation, by SCM or Admin (DC-B3).
    APPEND-ONLY.

    Written by dc_edit.save_challan_edit() and nothing else, in the same transaction as
    the edit it records, with the challan row locked. `before` and `after` are what the
    challan said either side of the edit — header and lines, display names beside ids,
    quantities as strings — so a later rename of a vendor or warehouse does not change
    what a past edit shows. Schema: dc_edit.challan_snapshot(), "schema": 1.

    A receipt is never rewritten here: lines with a GRN keep their category, quantity
    and every receipt field (dc_edit.has_receipt()). The DC status is recalculated after
    every edit, never edited.

    PROTECT on the challan, as DeliveryChallanAttachment: an edited challan cannot be
    deleted, so the teardown commands and a project hard-delete refuse it
    (SECONDARY_FINDINGS). save() on an existing row and delete() both raise; a queryset
    update()/delete() bypasses both, as for every append-only model here.
    """
    challan = models.ForeignKey(
        DeliveryChallan, on_delete=models.PROTECT, related_name='revisions',
    )
    # 1 for the first edit. The edit form posts the count it was opened with; the unique
    # pair below is the backstop if two edits ever got past the lock with one count.
    revision_no = models.PositiveIntegerField()
    revised_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='dc_revisions',
    )
    revised_at = models.DateTimeField(default=timezone.now)
    reason = models.TextField()      # at least dc_edit.DC_EDIT_REASON_MIN characters, refused before any write
    before = models.JSONField()      # challan_snapshot() under the lock, before the edit
    after = models.JSONField()       # the same after it, plus documents_added (ids only)

    class Meta:
        ordering = ['challan', 'revision_no']
        constraints = [
            models.UniqueConstraint(fields=['challan', 'revision_no'],
                                    name='uniq_dc_revision_no'),
            # An edit with no stated reason records that the challan changed without
            # saying why, which is what the reason exists to prevent.
            models.CheckConstraint(condition=~models.Q(reason=''),
                                   name='dc_revision_reason_required'),
        ]

    def __str__(self):
        return f"{self.challan.dc_number} — edit {self.revision_no}"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'DeliveryChallanRevision is append-only — a past edit of a challan '
                'is never rewritten.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            "DeliveryChallanRevision is append-only — a challan's edit history stays.")


# ---------------------------------------------------------------------------
# Goods receipts — the numbered journal of GRN submissions (NTF-DCG 4a)
# ---------------------------------------------------------------------------
#
# THE DC LINE STAYS THE SOURCE OF TRUTH. DCLineItem's receipt columns are what every
# screen, recalculate_dc_status and the delivery mirrors read, exactly as before. A
# GoodsReceipt is a journal entry written beside them, in the same locked transaction,
# so Finance can cite "GRN-000123" for what one submission recorded. Nothing reads a
# receipt to decide anything.
#
# WHAT A RECEIPT LINE HOLDS. The received box on the GRN form is the line's running
# total, overwritten on each submission (pre-flight P1), so a line stores the values
# BEFORE and AFTER the submission and the delta is derived (ruling P1). Storing only the
# posted value would read "150 arrived" when 50 did.

GOODS_RECEIPT_RECEIPT    = 'receipt'      # a site engineer's confirm_grn
GOODS_RECEIPT_CORRECTION = 'correction'   # override_grn, first-time on-behalf entries included (G5)
GOODS_RECEIPT_IMPORTED   = 'imported'     # backfill_goods_receipts, state before 4a (G7)
GOODS_RECEIPT_KIND_CHOICES = [
    (GOODS_RECEIPT_RECEIPT,    'Receipt'),
    # Names the role although DCLineItem.grn_on_behalf is deliberately actor-neutral:
    # the label is ruling G5's wording, and override_grn is SCM-only today. Change the
    # label, not the stored value, when a second role can correct a GRN.
    (GOODS_RECEIPT_CORRECTION, 'Correction (by SCM)'),
    (GOODS_RECEIPT_IMPORTED,   'Imported'),
]
GOODS_RECEIPT_NUMBER_FORMAT = 'GRN-{:06d}'


class GoodsReceipt(models.Model):
    """One successful GRN submission: a site engineer's confirm, an SCM override, or one
    group of pre-4a receipt data imported by backfill_goods_receipts. APPEND-ONLY.

    Written by goods_receipts.write_goods_receipt() inside confirm_grn / override_grn's
    locked transaction, after the line saves, so a refused or rolled-back GRN leaves no
    receipt. save() on an existing row and delete() raise; there is no admin
    registration. A queryset update()/delete() bypasses both, as for every append-only
    model here.

    PROTECT on the challan, as DeliveryChallanRevision: a received challan cannot be
    deleted, so the teardown commands and a project hard-delete refuse it.
    """
    challan = models.ForeignKey(
        DeliveryChallan, on_delete=models.PROTECT, related_name='goods_receipts',
    )
    # "GRN-000123", from the pk (ruling P6). NULL only between the INSERT and the
    # numbering UPDATE inside save()'s own transaction, so no committed row lacks one.
    # Gaps are accepted: a rolled-back GRN still uses up a pk.
    number = models.CharField(max_length=20, unique=True, null=True, editable=False)
    kind = models.CharField(max_length=20, choices=GOODS_RECEIPT_KIND_CHOICES)
    # Who submitted it. NULL only on an imported receipt whose lines named no confirmer
    # (CHECK below). PROTECT, as DCLineDamagePhoto.uploaded_by: a person with receipts
    # on record is deactivated, never deleted.
    recorded_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='goods_receipts_recorded',
    )
    on_behalf_reason = models.TextField(blank=True, default='')  # the override's on-behalf reason when a line took the first-time branch; blank otherwise
    receipt_date = models.DateField()       # the date the view wrote to the lines' grn_date
    notes = models.TextField(blank=True, default='')   # blank today: the forms post no whole-submission note; line notes are on the lines
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['challan', 'pk']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kind__in=[value for value, _ in GOODS_RECEIPT_KIND_CHOICES]),
                name='goods_receipt_kind_valid'),
            # A live submission always has a submitter; only history imported from rows
            # that named nobody may lack one.
            models.CheckConstraint(
                condition=(models.Q(recorded_by__isnull=False)
                           | models.Q(kind=GOODS_RECEIPT_IMPORTED)),
                name='goods_receipt_recorded_by_unless_imported'),
        ]

    def __str__(self):
        return f'{self.number} — DC {self.challan.dc_number}'

    @property
    def is_imported(self):
        return self.kind == GOODS_RECEIPT_IMPORTED

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'GoodsReceipt is append-only — a receipt is never rewritten; a later '
                'correction is a new receipt.')
        # The number comes from the pk, which only the INSERT knows. Both writes in one
        # transaction, so the row is never visible unnumbered. RACE: none between two
        # workers — each INSERT draws its own pk from the sequence, so two numbers can
        # never collide; the unique index is the backstop.
        using = kwargs.get('using')
        with transaction.atomic(using=using):
            super().save(*args, **kwargs)
            self.number = GOODS_RECEIPT_NUMBER_FORMAT.format(self.pk)
            super().save(update_fields=['number'], using=using)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation('GoodsReceipt is append-only — a receipt stays.')


def _qty_text(value):
    """150.00 -> '150', 2.50 -> '2.5'. Display only."""
    if value is None:
        return '—'
    return f'{value.normalize():f}' if hasattr(value, 'normalize') else str(value)


def _change_text(before, after, imported):
    """'100 → 150 (+50)' (ruling P1). An imported line knows no before: just the value."""
    if imported:
        return _qty_text(after)
    delta = after - (before or 0)
    sign = '+' if delta > 0 else ('−' if delta < 0 else '±')
    return f'{_qty_text(before)} → {_qty_text(after)} ({sign}{_qty_text(abs(delta))})'


class GoodsReceiptLine(models.Model):
    """One DC line as one GoodsReceipt recorded it. APPEND-ONLY, like its receipt.

    Written only for lines the submission recorded or changed (G3, pre-flight P3), never
    for lines posted unchanged. The DC line's description, unit and ordered quantity are
    snapshotted so the receipt still reads as it was if the line is later corrected.
    """
    receipt = models.ForeignKey(GoodsReceipt, on_delete=models.PROTECT, related_name='lines')
    dc_line = models.ForeignKey(
        DCLineItem, on_delete=models.PROTECT, related_name='receipt_lines',
    )
    # Before values: NULL when nothing was recorded on the line before this submission,
    # and on every imported line (what came before receipts began is not known).
    received_before = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    received_after  = models.DecimalField(max_digits=10, decimal_places=2)
    damaged_before  = models.PositiveIntegerField(null=True, blank=True)
    damaged_after   = models.PositiveIntegerField()
    condition = models.CharField(max_length=20, choices=DCLineItem.CONDITION_CHOICES,
                                 blank=True, default='')   # the line's condition after this submission
    grn_notes = models.TextField(blank=True, default='')   # the line's GRN note after this submission
    item_description = models.CharField(max_length=255)    # snapshot of the DC line at this moment
    unit             = models.CharField(max_length=20)     # snapshot
    ordered_quantity = models.DecimalField(max_digits=10, decimal_places=2)  # snapshot
    item_code        = models.CharField(max_length=32, blank=True, default='', db_default='')  # snapshot; '' on a line that names no catalogue item. db_default: see DCLineItem.item_code

    class Meta:
        ordering = ['receipt', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['receipt', 'dc_line'],
                                    name='uniq_goods_receipt_line'),
        ]

    def __str__(self):
        return f'{self.receipt.number} — {self.item_description[:40]}'

    @property
    def received_change(self):
        return _change_text(self.received_before, self.received_after,
                            self.receipt.is_imported)

    @property
    def damaged_change(self):
        return _change_text(self.damaged_before, self.damaged_after,
                            self.receipt.is_imported)

    @property
    def has_damage(self):
        """Damage was recorded on this line, now or before this submission."""
        return bool(self.damaged_after or self.damaged_before)

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'GoodsReceiptLine is append-only — a receipt line is never rewritten.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation('GoodsReceiptLine is append-only — a receipt line stays.')


# ---------------------------------------------------------------------------
# The delivery-mirror join
# ---------------------------------------------------------------------------
#
# THE SINGLE PLACE A DC CATEGORY IS TIED TO AN OPEX MIRROR TASK. Read by
# design_views.sync_delivery_mirrors() and by nothing else; it lives HERE, beside
# DCLineItem, because it is a statement about that model's `boq_category` column and
# because design_views already imports from this module (the reverse import would be a
# cycle).
#
# WHY `Structure` MAPS TO MMS. They are the same physical item under two vocabularies:
# `DCLineItem.CATEGORY_CHOICES` is Residential's, where the mounting steelwork is called
# "Structure"; the OPEX template calls the same steelwork "MMS" (module mounting
# structure). Nothing is being reinterpreted here — the two names denote one thing, and
# this row is where that fact is written down rather than assumed.
#
# THIS DICT IS THE EXTENSION POINT, and it is a dict rather than a chain of `if`s for
# exactly that reason. When T4 widens the DC form from these four Residential categories
# to the sixteen OPEX ones, the new categories are ADDED here — several may point at the
# same mirror code, which the derivation already handles because it groups by mirror
# code, not by category. Nothing else needs to change, and no call site needs revisiting.
#
# The four codes are `TaskTemplateTask.code` values on the OPEX template's
# PROCUREMENT_DELIVERY phase, all `is_mirror=True`. `code` and not `label`: rewording a
# template label must not silently detach the mapping (the same reasoning
# DESIGN_MIRROR_CODE gives for itself).
DC_CATEGORY_TO_MIRROR_CODE = {
    DCLineItem.SOLAR_MODULES: 'DELIVERY_SOLAR_PANELS',
    DCLineItem.INVERTER:      'DELIVERY_INVERTERS',
    DCLineItem.BOS:           'DELIVERY_BOS_KIT',
    DCLineItem.STRUCTURE:     'DELIVERY_MMS',
}


#: BOSDeliveryConfirmation.kind: "the whole BOS kit is delivered". The only kind today; a
#: later session adds "one BOS item is closed" as a second one beside it.
BOS_KIND_ALL = 'all_bos'


class BOSDeliveryConfirmation(models.Model):
    """SCM's statement that all BOS has been delivered to a RESCO or CAPEX site (BOS-B1).

    BOS arrives in many parts, so received challans cannot show the kit is complete. The
    site's BOS delivery task is Done only while one of these stands: bos_delivery.bos_state().

    ONE STANDING ROW PER SITE, HISTORY KEPT (C3). Undoing stamps undone_at / _by / reason on
    the row; a later confirmation is a new row. WRITTEN BY bos_delivery.confirm_bos_delivery()
    and undo_bos_delivery() only: save() on an existing row and delete() both raise, and the
    undo is that module's single filter().update(). The CodRecord pattern.
    """

    # PROTECT throughout: an accountability record. Projects soft-delete, so the project
    # FK never fires in normal operation.
    project = models.ForeignKey(
        Project, on_delete=models.PROTECT, related_name='bos_delivery_confirmations')
    # Named in every read and in the unique rule from the start, so a second kind can be
    # added with its own columns and its own rule without changing what stands here. No
    # CHECK on its values, for the same reason: widening one would not be additive.
    kind = models.CharField(max_length=20, default=BOS_KIND_ALL)
    note = models.TextField()  # SCM's mandatory note; stored stripped, never blank
    # The lines that were short or damaged when SCM confirmed, with the figures SCM saw:
    # [{"line": DCLineItem pk, "received": "3.00", "damaged": 0}]. A line stays accepted
    # only while it is no worse than this (ruling Q2). [] = every line was received in full.
    accepted_lines = models.JSONField(default=list, blank=True)
    confirmed_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='bos_deliveries_confirmed')
    confirmed_at = models.DateTimeField(default=timezone.now)

    undone_at = models.DateTimeField(null=True, blank=True)  # NULL = standing
    undone_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='bos_deliveries_undone')
    undo_reason = models.TextField(blank=True, default='')  # mandatory once undone

    class Meta:
        ordering = ['-confirmed_at', '-pk']
        constraints = [
            # One STANDING row per site. Backstop for two people confirming at once: the
            # writer locks the BOS task, so this fires only if that lock is bypassed.
            models.UniqueConstraint(
                fields=['project'],
                condition=models.Q(undone_at__isnull=True, kind='all_bos'),
                name='uniq_bos_confirmation_standing'),
            # An undo is when, who and why together, or none of them.
            models.CheckConstraint(
                condition=((models.Q(undone_at__isnull=True)
                            & models.Q(undone_by__isnull=True)
                            & models.Q(undo_reason=''))
                           | (models.Q(undone_at__isnull=False)
                              & models.Q(undone_by__isnull=False)
                              & ~models.Q(undo_reason=''))),
                name='bos_confirmation_undo_fields'),
            models.CheckConstraint(
                condition=(models.Q(undone_at__isnull=True)
                           | models.Q(undone_at__gte=models.F('confirmed_at'))),
                name='bos_confirmation_undone_after'),
            models.CheckConstraint(
                condition=~models.Q(note=''),
                name='bos_confirmation_note_required'),
        ]

    def __str__(self):
        return f"{self.project_id} — all BOS delivered, {self.confirmed_at:%d %b %Y}"

    def accepted_by_line(self):
        """`accepted_lines` as {DCLineItem pk: (received, damaged)}."""
        return {entry['line']: (Decimal(entry['received']), entry['damaged'])
                for entry in self.accepted_lines}

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'BOSDeliveryConfirmation is append-only — a confirmation is undone through '
                'bos_delivery.undo_bos_delivery(), never edited.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            'BOSDeliveryConfirmation is append-only — an undone confirmation stays.')


def first_component_received(project):
    """True once any material in the DC_CATEGORY_TO_MIRROR_CODE categories has
    physically reached `project` — phase rule R3 (phase_rules.py) asks this before an
    installation task starts.

    ANY CHALLAN STATUS, REJECTED INCLUDED (ruling Q2, 20 Oct 2026). `Rejected` is
    repurposed by recalculate_dc_status() to mean "shortfall AND damage", so a challan
    that delivered 10 of 40 modules with one damaged reads Rejected while ten modules
    sit on site. The question here is whether anything arrived, not whether the
    consignment was acceptable. Damaged units count for the same reason:
    `damaged_quantity` is a part of `received_quantity`, never in addition to it.

    One DC = one consignment, so a single line with received_quantity > 0 is enough.
    Lives here, beside the map, so a category added to the map widens this too.
    """
    return DCLineItem.objects.filter(
        challan__project=project,
        boq_category__in=list(DC_CATEGORY_TO_MIRROR_CODE),
        received_quantity__gt=0,
    ).exists()


def _dc_item_severity(received_qty, ordered_qty, damaged_qty):
    """
    Compute per-line-item severity for the DC status rollup.
    Returns 'green', 'amber', or 'red'.
    - green:  full quantity received, no damage
    - amber:  shortfall only OR full quantity with some damage (equal severity — confirmed by product owner)
    - red:    shortfall AND damage present, or nothing usable received at all
    """
    if received_qty is None:
        return None  # Not yet confirmed — excluded from rollup
    if received_qty == 0:
        return 'red'   # Nothing arrived
    if received_qty < ordered_qty and damaged_qty > 0:
        return 'red'   # Two stacked problems
    if received_qty >= ordered_qty and damaged_qty == 0:
        return 'green'
    return 'amber'  # Shortfall only, or full qty with some damage


def derive_dc_status(line_items):
    """The DeliveryChallan status these line items give. Pure: reads only the received,
    ordered and damaged quantities of the rows passed in, writes nothing, runs no query
    of its own (pass a list, or a queryset the caller is happy to evaluate).

    THE RULE ITSELF, kept apart from recalculate_dc_status() so the read-only report
    dc_status_check asks exactly the question the GRN views do, not a restatement of it.

    Severity per line (via _dc_item_severity): green / amber / red; a blank line has
    none. The challan takes the WORST case across the recorded lines:
      none recorded            → Expected
      any red                  → Rejected  (repurposed: severe delivery failure —
                                 shortfall AND damage, or nothing received; a recorded
                                 0 is red. Blank lines do not soften it.)
      all green, none blank    → Received
      otherwise                → Partially Received (amber, or green with lines blank)

    NTF-DCG 4c (ruling (a), 4 Nov 2026): Received means every line has a recorded
    received quantity — a recorded 0 counts as recorded, a blank does not. Before this,
    blank lines were simply left out of the rollup, so a challan with 2 of 7 lines
    confirmed in full read Received; and a Received challan hides the SE's GRN form, so
    the other 5 could never be recorded.
    """
    items     = list(line_items)
    confirmed = [item for item in items if item.received_quantity is not None]

    if not confirmed:
        # No items have GRN data yet
        return DeliveryChallan.EXPECTED

    worst = 'green'
    for item in confirmed:
        sev = _dc_item_severity(item.received_quantity, item.ordered_quantity, item.damaged_quantity)
        if sev == 'red':
            # Can't get worse; short-circuit. Rejected whatever is still blank (S4).
            return DeliveryChallan.REJECTED
        elif sev == 'amber':
            worst = 'amber'

    # A blank line is material not yet accounted for, so an all-green challan with one
    # stays open (Partially Received) and the SE's GRN form stays on the page.
    if worst == 'green' and len(confirmed) == len(items):
        return DeliveryChallan.RECEIVED
    return DeliveryChallan.PARTIALLY_RECEIVED


def recalculate_dc_status(challan, actor=None, reason_code='', remark=''):
    """
    Recalculate and save DeliveryChallan.status from its line items. The rule is
    derive_dc_status() (above): worst severity across recorded lines, and Received only
    when no line is left blank (NTF-DCG 4c).
    Must be called ONCE after all line items are saved — never inside the save loop.

    `actor`/`reason_code`/`remark` feed the state ledger (prompt 0.3, R-2). They are
    optional so no existing caller breaks, and instrumenting HERE rather than at the
    call sites is deliberate: this is the only place DeliveryChallan.status is
    recomputed, so every one of its four outcomes is covered by one row of code
    instead of one per GRN endpoint. A row is written only when the status actually
    CHANGES — an idempotent recalculation is not a transition, and recording it as
    one would put dwell times of zero all through the delivery history.
    """
    from .utils import record_transition
    # Imported INSIDE the function, like record_transition above and for the same
    # reason: design_views imports this module at import time, so a module-level import
    # here would be a cycle. utils.attach_opex_template() reaches sync_design_mirror()
    # exactly this way.
    from .design_views import sync_delivery_mirrors

    previous = challan.status
    challan.status = derive_dc_status(challan.line_items.all())

    # The save() still happens unconditionally, exactly as before — only the ledger
    # row is conditional on the status having moved.
    with transaction.atomic():
        challan.save()
        if challan.status != previous:
            record_transition(
                challan, to_status=challan.status, from_status=previous,
                actor=actor, reason_code=reason_code, remark=remark,
            )
        # ── THE OPEX DELIVERY MIRRORS. One added call; nothing above it changed. ────
        #
        # HERE RATHER THAN AT THE TWO GRN ENDPOINTS, and that is the whole reason this
        # is one call site instead of two. This function is the ONE place
        # DeliveryChallan.status is recomputed and the only thing confirm_grn() and
        # override_grn() both funnel through after writing line items, so a hook here
        # covers both — and covers a third GRN endpoint the day anyone writes one,
        # which two copies at the views would not.
        #
        # DELIBERATELY OUTSIDE THE `if` ABOVE. The ledger row is conditional on the
        # CHALLAN's status having moved; a mirror bucket is not. Confirming a second
        # category short on a challan already sitting at Partially Received moves that
        # bucket from Not Started to In Progress while the challan's own status does
        # not move at all — under the guard, that bucket would never update. The two
        # subjects change on different events and only one of them is the challan.
        #
        # PER PROJECT, NOT PER CHALLAN. sync_delivery_mirrors() re-reads every line on
        # every challan the site has; it is not incrementally applying this one.
        #
        # INSIDE the atomic block and UNGUARDED, matching the Design mirror's
        # attachment point exactly: a mirror that cannot be written rolls the GRN back
        # with it rather than leaving a site whose buckets silently disagree with its
        # material. Do not add a try/except. Returns without writing, and without
        # raising, for every Residential challan.
        # ───────────────────────────────────────────────────────────────────────────
        sync_delivery_mirrors(challan.project)


def get_material_status(project):
    """
    Returns per-category delivery status for a project.
    Aggregates across all DeliveryChallans for the project.
    Used by project overview panel (single-project page — no N+1 risk here).
    Do NOT call this inside a loop over multiple projects; use the annotated
    view-level queryset instead (see Bug 3 note in Day 9 spec).
    """
    # import inside function to avoid circular import at module level
    from django.db.models import Sum
    # Imported inside the function to avoid a circular import: bos_delivery imports this
    # module.
    from .bos_delivery import bos_material_status

    categories = ['Solar Modules', 'Structure', 'Inverter', 'BOS']
    status = {}
    # BOS-B1 (C10): on a RESCO or CAPEX site BOS reads what its task says, 'Received',
    # 'In Progress' or 'Pending'. None (Residential) keeps the sums below.
    bos_status = bos_material_status(project)

    for category in categories:
        if category == 'BOS' and bos_status is not None:
            status[category] = bos_status
            continue
        items = DCLineItem.objects.filter(
            challan__project=project,
            boq_category=category
        )
        if not items.exists():
            status[category] = 'Pending'
            continue

        total_ordered = items.aggregate(s=Sum('ordered_quantity'))['s'] or 0

        # SUM of confirmed items only — SQL SUM ignores NULLs, but filter makes intent explicit
        total_received = items.filter(
            received_quantity__isnull=False
        ).aggregate(s=Sum('received_quantity'))['s'] or 0

        # Use damaged_quantity (precise numeric field) rather than condition string for damage detection
        has_damage = items.filter(damaged_quantity__gt=0).exists()

        if total_received == 0:
            status[category] = 'Pending'
        elif total_received >= total_ordered and not has_damage:
            status[category] = 'Received'
        else:
            status[category] = 'Partial'

    # Returns dict: {'Solar Modules': 'Received', 'Structure': 'Partial',
    #                'Inverter': 'Pending', 'BOS': 'Pending'}
    return status


def get_project_material_summary(project):
    """
    Returns single summary string for PM dashboard badge.
    Derived from get_material_status() aggregate.
    For PM dashboard (multi-project loop), use the view-level annotated queryset
    instead of calling this per project — it causes N+1.
    Badge colours: Pending=secondary, Partial=warning, Received=success.
    """
    status = get_material_status(project)
    values = list(status.values())

    if all(v == 'Pending' for v in values):
        return 'Pending'
    elif all(v == 'Received' for v in values):
        return 'Received'
    else:
        return 'Partial'


def log_activity(project, actor, action, entity_type='', entity_id=None, action_code=''):
    """
    Write one ActivityLog entry. Silently swallows exceptions so a failed log
    never aborts the primary operation that called it.

    action_code is an optional stable machine-readable event key. Most existing
    call sites leave it blank; supply it only where a consumer (e.g. the EOD
    digest) needs to filter on the event type instead of string-matching `action`.

    SAFE INSIDE ANY TRANSACTION. Swallowing the exception was never enough on its own:
    a failed save() has already flagged the caller's atomic block for rollback
    (Model.save_base -> transaction.mark_for_rollback_on_error), so the block's exit
    silently rolled back the caller's real work while the view reported success, and
    on Postgres every query before that exit failed with "current transaction is
    aborted". The INSERT now runs in its own savepoint: the exception leaves that inner
    block, which rolls back to it and clears the flag, and only the log row is lost.
    Proved against a database-refused INSERT in tests_log_activity_safety. Outside any
    transaction the inner block is simply the INSERT's own transaction.

    Every string is cut to its column's max_length first, because on Postgres an
    over-long value is a refused INSERT, not a truncation, and an over-long `action`
    (a long task or site name in an f-string) is the likeliest way to cause one.
    """
    try:
        # import inside function to avoid circular import at module level
        from projects.models import ActivityLog
        values = {'action': action, 'entity_type': entity_type, 'action_code': action_code}
        for name, value in values.items():
            limit = ActivityLog._meta.get_field(name).max_length
            if isinstance(value, str) and len(value) > limit:
                # The sentence gets a visible ellipsis so a reader knows it was cut;
                # the two keys are cut plain (they are fixed short constants, so this
                # only ever fires on a caller's bug).
                values[name] = value[:limit - 1] + '…' if name == 'action' else value[:limit]
        with transaction.atomic():
            ActivityLog.objects.create(
                project=project,
                actor=actor,
                entity_id=entity_id,
                **values,
            )
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"ActivityLog failed: {e}")


# ---------------------------------------------------------------------------
# The state ledger — StatusTransition (prompt 0.3; rules R-2, R-3, R-4, R-9)
#
# THIS IS NOT A SECOND ActivityLog, and the two must never be merged (R-3).
# ActivityLog is the human-readable feed: an actor, a sentence, an entity
# reference. It answers "what has been happening on this project". It has no
# from-status, no to-status, no reason and no actor role, so it cannot answer
# "how long did this sit in Blocked" or "who moved it, and why" — which is the
# whole point of this table.
#
# Written ONLY by utils.record_transition(), inside the same transaction as the
# status change it records. Nothing else writes here.
# ---------------------------------------------------------------------------

# Subject vocabulary. Flat strings, matching ActivityLog.entity_type's pattern
# rather than a GenericForeignKey: the value must mean the same thing on every
# deployment forever, and a django_content_type row id does not (it is renumbered
# by a fresh database). A string also still reads correctly after its subject has
# been hard-deleted, where a GFK dereference raises.
SUBJECT_PROJECT           = 'project'
SUBJECT_TASK              = 'task'
SUBJECT_BOQ               = 'boq'
SUBJECT_DELIVERY_CHALLAN  = 'delivery_challan'
SUBJECT_ISSUE             = 'issue'
SUBJECT_PAYMENT_MILESTONE = 'payment_milestone'
# The seventh, added by Session D. 0.3 left DesignAssignment out on purpose — §13 called
# it "a session of its own" — because instrumenting it meant editing design_views.py,
# which had eighteen status writes across sixteen functions at the time. Session C
# consolidated those into apply_design_status(), which is why one call site is now enough.
SUBJECT_DESIGN_ASSIGNMENT = 'design_assignment'
# The eighth, added by O1 so the approval lifecycle is ledgered from its first write. The
# subject exists and is registered; NOTHING WRITES IT YET — the call sites land with the
# approval views (O4) and the confirm rewrite (O5). Until then §13 lists PaymentRequest
# as instrumented-pending, and a missing row still means "not instrumented".
SUBJECT_PAYMENT_REQUEST   = 'payment_request'
# The ninth, added by Approvals S1 (migration 0103). approvals.py is its only writer, and
# every request status move writes one row there. ApprovalStep is NOT a subject: a step's
# timestamps live on its own row and are never cleared, so its history needs no ledger.
SUBJECT_APPROVAL_REQUEST  = 'approval_request'
# The tenth, added by FIN-M-B5-2 (migration 0159). receipts.py is its only writer; every
# PaymentReceipt status move writes one row there. PaymentReceiptQuery is NOT a subject,
# for the reason PaymentRequestHold is not: its move is recorded against the receipt.
SUBJECT_PAYMENT_RECEIPT   = 'payment_receipt'

SUBJECT_TYPE_CHOICES = [
    (SUBJECT_PROJECT,           'Project'),
    (SUBJECT_TASK,              'Task'),
    (SUBJECT_BOQ,               'BOQ'),
    (SUBJECT_DELIVERY_CHALLAN,  'Delivery Challan'),
    (SUBJECT_ISSUE,             'Issue'),
    (SUBJECT_PAYMENT_MILESTONE, 'Payment Milestone'),
    (SUBJECT_DESIGN_ASSIGNMENT, 'Design Assignment'),
    (SUBJECT_PAYMENT_REQUEST,   'Payment Request'),
    (SUBJECT_APPROVAL_REQUEST,  'Approval Request'),
    (SUBJECT_PAYMENT_RECEIPT,   'Payment Receipt'),
]

# Reason vocabulary — module-level constants per R-10, NOT a lookup table and
# deliberately NOT a `choices=` list on the field. subject_type gets choices
# because it is structural (a seventh subject type means new instrumentation and
# a code change anyway); a seventh REASON must not cost an AlterField migration.
REASON_CREATED            = 'created'             # first state; there is no from-status
REASON_BLOCKED            = 'blocked'             # task blocked, blocking Issue raised alongside
REASON_UNBLOCKED          = 'unblocked'
REASON_MILESTONE_SYNC     = 'milestone_sync'      # task<->milestone auto-sync, not a direct act
REASON_RECEIPTS           = 'receipts_followed'   # FIN-M-B5-5a: milestone status moved by its confirmed receipts
REASON_GRN_CONFIRMED     = 'grn_confirmed'
REASON_GRN_OVERRIDDEN     = 'grn_overridden'
REASON_DC_EDITED          = 'dc_edited'           # DC-B3: only when an edit's recalculation corrects a stale stored status
REASON_REVISION_REQUESTED = 'revision_requested'
REASON_RESUBMITTED        = 'resubmitted'
REASON_ZOHO_WEBHOOK       = 'zoho_webhook'
# Added by prompt 1.3c for OPEX activation, which is the first status change in this
# codebase to name its own reason. Costs no migration, exactly as the note above
# promised: reason_code carries no choices=. NOT retrofitted onto the Residential
# activation's record_transition() call, which still writes reason_code='' — that path
# is pinned byte-for-byte by 92 characterisation tests and a new value in a column it
# has never written is a behaviour change, however small.
REASON_EXECUTION_STARTED  = 'execution_started'  # Draft -> Active, template attached
# Session E. A MIRROR Task's status, DERIVED from the object that owns the work rather
# than typed by anyone — today only the OPEX Design mirror, following
# DesignAssignment.status. It is its own reason and not one of the eight above because
# none of those is true of it: nobody blocked or unblocked anything, no GRN was
# confirmed, and REASON_MILESTONE_SYNC is the task<->PaymentMilestone sync, a different
# derivation with a different source. A ledger reader filtering on this one gets exactly
# the rows no human could have written, which is the question worth asking of a mirror.
# Costs no migration for the reason stated above: reason_code carries no choices=.
REASON_MIRROR_DERIVED     = 'mirror_derived'
# Prompt 3.1b-1. The PM's verdict on a design package before release — the first design
# transitions to name their own reason (every other design row writes ''). Two values,
# never one with a flag: a ledger reader must be able to count rejections alone. Neither
# is a change request, and neither may ever be reused for one — a PM rejection is "the PM
# never accepted this"; a change request is "accepted, then changed". No migration, for
# the reason stated above: reason_code carries no choices=.
REASON_DESIGN_PM_APPROVED = 'pm_approved'         # awaiting_pm_approval -> released
REASON_DESIGN_PM_REJECTED = 'pm_rejected'         # awaiting_pm_approval -> pm_rejected
# Prompt 3.1b-2b. The Design Head OVERRULES a PM rejection and returns the package to the PM
# unchanged. Its own value, never REASON_DESIGN_PM_APPROVED or a reused one: a ledger reader
# must be able to count the Head disagreeing with the PM. The send-back to the designer has
# no reason of its own here — it opens an attempt, and _open_next_attempt() writes that row.
# No migration, for the reason stated above: reason_code carries no choices=.
REASON_DESIGN_HEAD_RETURNED_TO_PM = 'head_returned_to_pm'   # pm_rejected -> awaiting_pm_approval
# Prompt 3.1b-2c. The Design Head's QC pass is a HANDOVER to the site's PM, not a release,
# and this row is the only place that distinction is recorded: the pass once wrote '' on its
# way to `released`. Its own value, never REASON_DESIGN_HEAD_RETURNED_TO_PM — both land on
# awaiting_pm_approval, and a ledger reader must be able to tell a first handover from the
# Head overruling a rejection. No migration, for the reason stated above.
REASON_DESIGN_HEAD_PASSED = 'head_passed'          # awaiting_head_qc -> awaiting_pm_approval
# OM-R-B1 (RR-2, B1-P3). A Residential site's Customer Handover task follows its
# ResidentialHandover record: recording one moves the task to Done, withdrawing it moves the
# task back to In Progress. Two values, never one with a flag, so a ledger reader can count
# withdrawals alone. Neither is a person moving the task: the human status path refuses
# Customer Handover to and from Done. No migration, for the reason stated above:
# reason_code carries no choices=.
REASON_HANDOVER_RECORDED  = 'handover_recorded'   # -> Done, the record was written
REASON_HANDOVER_WITHDRAWN = 'handover_withdrawn'  # Done -> In Progress, the record was withdrawn
# CX-B1 (A7). The four project moves projects/project_status.py writes, one value each so a
# ledger reader can count cancellations, undos, completions and reopenings apart. The
# person's reason (or the completion remark) goes in the row's remark. No migration, for
# the reason stated above: reason_code carries no choices=.
REASON_PROJECT_CANCELLED     = 'project_cancelled'      # Active / In Progress / On Hold -> Cancelled
REASON_PROJECT_CANCEL_UNDONE = 'project_cancel_undone'  # Cancelled -> the status it was cancelled from
REASON_PROJECT_COMPLETED     = 'project_completed'      # Active / In Progress -> Commissioned
REASON_PROJECT_REOPENED      = 'project_reopened'       # Commissioned -> the status it was completed from

# Written into actor_role_code when no human performed the change. The Zoho
# webhook creates projects with created_by=None and no request user at all;
# actor_role_code is required, so "nobody" needs a spelling of its own.
ACTOR_ROLE_SYSTEM = 'system'

# Subject types whose transitions MUST carry a remark (R-9).
#
# EMPTY TODAY, ON PURPOSE. R-9 wants remarks mandatory, but that cannot be a
# database constraint in this session: prompt 0.3 retrofits six existing paths
# that do not collect a remark today and never have, so a NOT NULL column would
# 500 every task status change on the first deploy. Enforcement therefore lives
# in record_transition(), driven by this set. SUBJECT_TASK IS STILL PENDING, AND
# TWO-STEP COMPLETION DID NOT UNBLOCK IT. Prompt 2.1 shipped the collection of
# remarks for OPEX only; the residential path still moves tasks with no remark at
# all, as do OPEX blocks, unblocks and the milestone sync. Adding SUBJECT_TASK now
# would 500 every one of those. It goes in when the RESIDENTIAL path collects a
# remark too — not when any path does.
REMARK_REQUIRED_SUBJECT_TYPES = frozenset()


class AppendOnlyViolation(Exception):
    """Raised when something tries to mutate or delete an append-only ledger row."""


class StatusTransition(models.Model):
    """One recorded state change: subject, from, to, who, their role then, why, when.

    Append-only (R-4). A correction is a NEW row; nothing is ever updated or
    deleted. save() refuses to touch an existing row and delete() refuses
    outright.

    THE ENFORCEMENT HERE IS APPLICATION-LEVEL, AND THAT IS A DELIBERATE HALF
    MEASURE, NOT AN OVERSIGHT. QuerySet.update() and QuerySet.delete() operate in
    SQL and bypass both overrides entirely. The stronger form is a database-level
    `REVOKE UPDATE, DELETE ON projects_statustransition` for the application role;
    that belongs to a deployment task, not to a model definition, and is left for
    one. What is here is testable and honest about its own limits.

    Not registered in Django admin — the admin's change form is an UPDATE.
    """

    subject_type = models.CharField(
        max_length=30, choices=SUBJECT_TYPE_CHOICES, db_index=True,
    )
    # Not a FK: the subject is polymorphic across six unrelated models.
    subject_id   = models.PositiveIntegerField()

    # Denormalised so "this project's whole history" is one indexed query instead
    # of a six-way union. SET_NULL rather than CASCADE: a hard-deleted Project
    # must not erase the ledger that explains what happened to it.
    project      = models.ForeignKey(
        'Project', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='status_transitions',
    )

    from_status  = models.CharField(max_length=50, blank=True, default='')  # blank = creation
    to_status    = models.CharField(max_length=50)

    actor        = models.ForeignKey(
        'UserProfile', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='status_transitions',
    )
    # COPIED AT WRITE TIME, NEVER JOINED. When someone changes role next year,
    # last year's history must still say what they were when they acted.
    # ACTOR_ROLE_SYSTEM where no human was involved.
    actor_role_code = models.CharField(max_length=30)

    reason_code  = models.CharField(max_length=40, blank=True, default='')

    # Blank is allowed AT THE DATABASE LEVEL and must stay that way: the 0.3
    # retrofit instruments six paths that collect no remark today. R-9 is enforced
    # by record_transition() against REMARK_REQUIRED_SUBJECT_TYPES instead. Do not
    # "fix" this by making it NOT NULL (which breaks every retrofitted path) or by
    # deleting the enforcement set (which discards R-9).
    remark       = models.TextField(blank=True, default='')

    # R-14 idempotency key. A site engineer will write these from the field in
    # phase 2 and a queued offline submission must replay safely. null (not '')
    # so the unique index admits unlimited keyless rows — NULLs are distinct,
    # empty strings are not. Costs nothing now; cannot be retrofitted once real
    # rows exist.
    client_uuid  = models.CharField(max_length=64, null=True, blank=True, unique=True)

    # default=, NOT auto_now_add= (which is what ActivityLog.timestamp uses).
    # auto_now_add cannot be set explicitly, so a replayed offline submission
    # could not carry the time it actually happened at, and a backfill would be
    # impossible.
    occurred_at  = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ['-occurred_at']
        indexes = [
            # One subject's own history — the dwell-time query.
            models.Index(fields=['subject_type', 'subject_id', 'occurred_at'],
                         name='sttrans_subject_idx'),
            # One project's whole timeline, across all six subject types.
            models.Index(fields=['project', 'occurred_at'],
                         name='sttrans_project_idx'),
        ]

    def __str__(self):
        origin = self.from_status or '(new)'
        return f"{self.subject_type}#{self.subject_id}: {origin} -> {self.to_status}"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'StatusTransition is append-only (R-4) — a correction is a new row, '
                'never an edit to an existing one.'
            )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            'StatusTransition is append-only (R-4) — rows are never deleted.'
        )


class NotificationLog(models.Model):
    """Audit trail of every notification attempt — sent, failed, or skipped by preference/switch."""

    CHANNEL_CHOICES = [
        ('in_app',   'In App'),
        ('whatsapp', 'WhatsApp'),
        ('email',    'Email'),
    ]
    STATUS_CHOICES = [
        ('sent',    'Sent'),
        ('failed',  'Failed'),
        ('skipped', 'Skipped'),
        # NTF-DCG S2: a deferred send handed to the background pool and not yet finished.
        # Only notify_deferred writes it; send_notification() moves it to one of the three
        # above. A row left here is stranded (list_stuck_notifications).
        ('pending', 'Pending'),
    ]

    recipient       = models.ForeignKey(
        'UserProfile', on_delete=models.CASCADE, related_name='notification_logs',
    )
    channel         = models.CharField(max_length=10, choices=CHANNEL_CHOICES)
    status          = models.CharField(max_length=10, choices=STATUS_CHOICES)
    message         = models.TextField()
    template_name   = models.CharField(max_length=100, blank=True)
    related_project = models.ForeignKey(
        'Project', null=True, blank=True, on_delete=models.SET_NULL,
    )
    actor           = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='notifications_triggered',
    )
    error_detail         = models.TextField(blank=True)
    delivery_status      = models.CharField(
        max_length=30,
        blank=True,
        default='',
        choices=[
            ('message_api_sent',      'Sent by Interakt'),
            ('message_api_delivered', 'Delivered to Phone'),
            ('message_api_read',      'Read'),
            ('message_api_failed',    'Failed at Delivery'),
        ]
    )
    interakt_message_id  = models.CharField(max_length=100, blank=True, default='')
    created_at           = models.DateTimeField(auto_now_add=True)
    # T1 (notification templates). Both are written only for sends made through
    # notify.notify(); every other send leaves them at '' and NULL. template_name keeps
    # its old meaning (Interakt template name or a free label) and is not touched.
    event_code           = models.CharField(max_length=100, blank=True, default='')  # notify_registry event code; '' for sends made outside notify()
    template_version     = models.ForeignKey(
        'NotificationTemplate', null=True, blank=True, on_delete=models.PROTECT,
        related_name='notification_logs',
    )  # The ACTIVE version the email was rendered from; NULL = the code default or not an email
    finished_at          = models.DateTimeField(null=True, blank=True)  # When a deferred ('pending') row reached sent/failed/skipped; NULL on every row written synchronously, whose created_at is already its outcome time

    class Meta:
        ordering = ['-created_at']
        indexes = [
            # T2: the notification-template screens read one event's rows, newest first,
            # and its seven-day counts.
            models.Index(fields=['event_code', 'created_at'], name='notiflog_event_created_idx'),
        ]

    def __str__(self):
        return f"{self.channel}/{self.status} → {self.recipient} at {self.created_at:%Y-%m-%d %H:%M}"


class DesignSettings(models.Model):
    """DW-5 (answer 11, DW-R14): the design team's global settings, set by the Design Head.
    One row (pk 1, a CHECK). Read through DesignSettings.current().

    NOT SystemSettings: that screen is the Admin's, and the default module wattage is the
    Head's call. Today it holds one value; it is a model of its own so the next design-wide
    setting does not have to be squeezed into an Admin screen.

    A CHANGE APPLIES FROM THE NEXT USE (no sweep): the picker's Modules pop-up preselects it
    on a new row; nothing already saved is touched.
    """

    default_module_wp = models.PositiveIntegerField(default=640)  # The wattage the Modules pop-up preselects on a new row (Wp); the form offers only wattages an active module item has
    updated_by = models.ForeignKey('UserProfile', null=True, blank=True,
                                   on_delete=models.SET_NULL,
                                   related_name='+')  # Who last saved the form; null for a system write (apply_dw5_modules)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = 'design settings'
        constraints = [
            models.CheckConstraint(condition=models.Q(pk=1), name='designsettings_single_row'),
            models.CheckConstraint(condition=models.Q(default_module_wp__gt=0),
                                   name='designsettings_default_module_wp_positive'),
        ]

    @classmethod
    def current(cls):
        """The stored row, or an UNSAVED one holding the defaults. One query.

        Unlike SystemSettings.get() this never writes: the picker's GET reads it, and a page
        load must not create rows. apply_dw5_modules creates the row; until then the model
        default (640) is what everyone sees.
        """
        return cls.objects.filter(pk=1).first() or cls(pk=1)

    def __str__(self):
        return f'Design settings (default module {self.default_module_wp} Wp)'


class SystemSettings(models.Model):
    """Single-row global settings. Use SystemSettings.get() — never instantiate directly."""

    whatsapp_enabled              = models.BooleanField(default=False)
    email_enabled                 = models.BooleanField(default=False)
    in_app_notifications_enabled  = models.BooleanField(default=True)
    maintenance_mode              = models.BooleanField(default=False)
    cascade_scheduling_enabled    = models.BooleanField(
        default=False,
        help_text="When True, PMs can enable cascading date scheduling per project.",
    )
    gantt_client_buffer_days      = models.PositiveIntegerField(
        default=3,
        help_text="Calendar days added to each phase end in the Client Gantt view, cascading downstream.",
    )
    gantt_external_min_display_days = models.PositiveIntegerField(
        default=3,
        help_text="Minimum visual bar width (days) for external/third-party Gantt tasks so they don't render too thin.",
    )
    # SCHED-2. False = calendar days (the Day-3 lock). Changed ONLY from the Admin portal's
    # settings screen, which recalculates every site's system dates in the same action;
    # read-only in Django admin, where a flip would leave existing dates on the old rule.
    schedule_skip_sundays         = models.BooleanField(
        default=False,
        help_text="When True, the RESCO auto-schedule counts working days and skips Sundays.",
    )
    # SCHED-R. The record of the last successful daily run. Written ONLY at the end of
    # `schedule_sites --all --apply` (the Railway cron, 06:30 IST); a dry run, a site or
    # tender run, an after-commit trigger and the Admin working-day switch never write it,
    # so the Site Dashboard's "Dates as of" means "the daily refresh ran then".
    schedule_last_run_at          = models.DateTimeField(null=True, blank=True)  # null = never run since SCHED-R
    schedule_last_run_sites       = models.PositiveIntegerField(null=True, blank=True)  # sites that run checked, incl. not eligible
    # PD-1 (ruling R3): people never named on a report — not in a team, a people table, a
    # No use line or a Procurement/Design box. Edited by Admin on the Django admin page of
    # this row; migration 0165 seeds it. Their activity still counts for a SITE (a site
    # they updated is "updated", Zuber's answer 9), because site figures are site_breakdown's.
    report_excluded_people        = models.ManyToManyField(
        'UserProfile', blank=True, related_name='+',
        help_text='People left out of every report by name (PMS Daily).',
    )

    class Meta:
        verbose_name        = 'System Settings'
        verbose_name_plural = 'System Settings'

    def __str__(self):
        return 'System Settings'

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class DashboardSnapshot(models.Model):
    """One day's Site Dashboard figures, as the daily snapshot image printed them (SNAP-1).

    Written only by the send_dashboard_snapshot command, one row per IST date: a second
    run on the same date overwrites that date's row (the command says so in its output),
    so tomorrow's image always compares against the last figures sent today. Read back
    only for the "change vs yesterday" arrows. The payload holds counts and capacities
    only, never a money figure (tests_dashboard_snapshot pins its keys).
    """

    snapshot_date      = models.DateField(unique=True)  # IST date of collection; the day-on-day key
    taken_at           = models.DateTimeField()  # the moment the figures were collected (the image's time label)
    payload            = models.JSONField()  # {'org': {...}, 'pms': [...], 'tenders': [...]} from snapshot.collect_snapshot
    created_by_command = models.CharField(max_length=100)  # the management command that wrote the row

    class Meta:
        ordering = ['-snapshot_date']

    def __str__(self):
        return f'Dashboard snapshot {self.snapshot_date}'


class PmsDailyReport(models.Model):
    """One report day's PMS Daily figures, as the morning image printed them (PD-1, R8).

    Written only by the send_pms_daily command, one row per REPORT day (the IST day the
    figures are about, normally yesterday): a re-run for the same day overwrites that row,
    never duplicates it. Kept so a later version can show change against the day before;
    nothing reads it yet. The payload holds counts, names and site codes, never money.
    """

    report_date        = models.DateField(unique=True)  # the IST day reported on (yesterday at 9 AM); the day-on-day key
    taken_at           = models.DateTimeField()  # when the figures were collected (the run, not the report day)
    payload            = models.JSONField()  # pms_daily.collect_pms_daily()'s dict, as drawn
    created_by_command = models.CharField(max_length=100)  # the management command that wrote the row

    class Meta:
        ordering = ['-report_date']

    def __str__(self):
        return f'PMS Daily {self.report_date}'


class PaymentRequest(models.Model):
    """A vendor payment request raised by SCM, confirmed by Finance, visible to PM. No edit/cancel by design.

    O1 EXTENDS THIS MODEL, IT DOES NOT REPLACE IT (execution-model.md D-2). A payment is
    still a PaymentRequest; what changes is what it is raised AGAINST (a VendorOrder, via
    `vendor_order`) and that it now has room for an approval step before Finance pays.

    SINCE 5a (D-A56) A PAYMENT BELONGS TO EXACTLY ONE OF TWO THINGS: a PO/PI record
    (`vendor_order`) or an approved contractor bill (`contractor_bill`). The CHECK
    `payment_request_order_xor_bill` holds it. Readers that need a payment's project type
    use payments.payment_type_q() / payment_project_type(), which read whichever is set.

    "No edit/cancel by design" still holds for the request's CONTENT — vendor, amount,
    order. The status moving through approval is not an edit; it is the lifecycle.
    """

    # O1: the approval lifecycle. The old 'pending' value is gone — every row that held it
    # was renamed to 'approved' by migration 0092, because "pending" meant "with Finance,
    # awaiting payment", which is exactly what APPROVED means now.
    #
    # O4 PUT PENDING_APPROVAL IN FRONT OF FINANCE. Every raise path now creates
    # PENDING_APPROVAL, and the four order_views actions move a request from there:
    # approve -> APPROVED, hold -> ON_HOLD (from pending OR from approved), reject ->
    # REJECTED (only from ON_HOLD, so SCM has had the chance to answer), and SCM's answer
    # to a hold -> back to PENDING_APPROVAL. CONFIRMED is still Finance's, and is O5's.
    #
    # CONFIRMED keeps its name and its stored value; only its label changes, to "Paid",
    # because that is what it has always meant.
    PENDING_APPROVAL = 'pending_approval'
    APPROVED         = 'approved'
    ON_HOLD          = 'on_hold'
    REJECTED         = 'rejected'
    CONFIRMED        = 'confirmed'
    STATUS_CHOICES = [
        (PENDING_APPROVAL, 'Awaiting approval'),
        (APPROVED,         'Approved — awaiting payment'),
        (ON_HOLD,          'On hold'),
        (REJECTED,         'Rejected'),
        (CONFIRMED,        'Paid'),
    ]

    # A DISPLAY ANCHOR, NOT SCOPE (O2d). It exists so a payment can be listed under some
    # site on the screens that are organised by site. It is set to the order's lowest
    # project_id when the order has sites, and is NULL when the order has none — a
    # central purchase sized against several tenders belongs to no one site.
    #
    # MONEY AND SCOPE COME FROM WHAT THE PAYMENT BELONGS TO — `vendor_order` or, since 5a,
    # `contractor_bill` — never from this column. For an order: its lines are what was
    # bought, its sites the requirement it was sized against, its programs the tenders.
    # For a bill: the bill's one site (D-A10) and the amount billed. No reader may treat
    # this column as the payment's scope, and a reader that needs the payment's scope
    # reads `scope_label` or the order / bill itself. Nullable since O2d (migration 0095);
    # every row written before then carries a site.
    project  = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name='payment_requests',
        null=True, blank=True,
    )
    vendor   = models.ForeignKey(
        Vendor, on_delete=models.SET_NULL, null=True,
        related_name='payment_requests',
    )

    # The order this payment is made against. NOT NULL from O2 (migration 0093), which
    # retired the stand-alone project-page raise, until 5a (migration 0109): a payment on
    # a contractor bill has no order. Exactly one of this and `contractor_bill` is set —
    # see payment_request_order_xor_bill.
    # PROTECT: an order that has had money paid against it cannot disappear from under
    # the payment.
    vendor_order = models.ForeignKey(
        'VendorOrder', on_delete=models.PROTECT,
        related_name='payments', null=True, blank=True,
    )

    # The approved contractor bill this payment pays (5a, D-A56). Null on every PO/PI
    # payment. PROTECT, as for the order: a bill with money against it stays.
    contractor_bill = models.ForeignKey(
        'ContractorBillDetail', on_delete=models.PROTECT,
        related_name='payments', null=True, blank=True,
    )

    # O6 DROPPED FIVE LEGACY COLUMNS HERE (migration 0101): boq_item, invoice_number and
    # the three invoice_document_* fields. What was bought is VendorOrderLine; invoices
    # are VendorOrderDocument(doc_type='invoice'), with their own number and amount. The
    # migration refused rather than discarded, so no value was lost with them.

    amount = models.DecimalField(max_digits=12, decimal_places=2)

    # 'note' is optional free-text context — NOT a Delivery Challan link.
    # Zuber explicitly decided against a DC FK (19-June session) to keep
    # the model simple; payment requests may not always map 1:1 to a DC.
    note = models.TextField(blank=True)

    requested_by   = models.ForeignKey(
        'auth.User', on_delete=models.PROTECT,
        related_name='raised_payment_requests',
    )
    requested_date = models.DateTimeField(auto_now_add=True)
    # PENDING_APPROVAL since O4: a raised payment now waits for an approver before it
    # reaches Finance. Every raise path states the status explicitly, so this default is
    # the safety net for a row created anywhere else (a shell, a fixture, a seed) —
    # defaulting to APPROVED would let such a row skip the gate silently.
    status         = models.CharField(max_length=20, choices=STATUS_CHOICES,
                                      default=PENDING_APPROVAL)

    # The approval decision (O4). Set when an approver APPROVES; null until then, null
    # forever on a row raised before O4, and CLEARED again when SCM answers a hold taken
    # on an approved request — an approval that has been reopened is not an approval.
    approved_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='approved_payment_requests',
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    # HOW MUCH OF THE REQUEST WAS APPROVED (O4b). An approver may approve less than was
    # asked for, with a reason; `amount` stays what SCM requested and is never rewritten.
    # Written with approved_by, and NOT cleared when SCM answers a hold (O4c): it is the
    # CEILING for any re-approval, which may lower it and never raise it. Two CHECKs
    # below: it lies in (0, amount], and an approved or paid request always carries it.
    # Read it through `effective_amount`.
    approved_amount = models.DecimalField(max_digits=14, decimal_places=2,
                                          null=True, blank=True)
    # WHY A REQUEST WAS REJECTED, AND NOTHING ELSE (O4). O1 wrote this field for both
    # refusals and CHECK-constrained it for both; O4 narrowed the constraint to
    # `rejected` alone, because a HOLD's reason now lives on PaymentRequestHold. That is
    # not a relaxation: a hold without a reason is refused by
    # `payment_hold_needs_reason` on the row that actually carries it, and that row also
    # carries who held it, when, and SCM's answer — none of which fits in one text
    # column, and the second hold of a request would have overwritten the first.
    decision_reason = models.TextField(blank=True, default='')

    # Set on confirm — null until Finance confirms
    # No DB constraint on payment_reference: the O5 confirm view enforces it, and rows
    # confirmed before O5 legitimately carry none.
    payment_date      = models.DateField(null=True, blank=True)
    payment_reference = models.CharField(max_length=100, blank=True)  # UTR / cheque no., set on confirm
    confirmed_by      = models.ForeignKey(
        'auth.User', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='confirmed_payment_requests',
    )

    # R-14 idempotency key for a queued or double-submitted raise. null (not '') so the
    # unique index admits unlimited keyless rows.
    client_uuid = models.UUIDField(null=True, blank=True, unique=True)

    class Meta:
        ordering = ['-requested_date']
        constraints = [
            # Expressed as the VALID case: either the status is not a rejection, or a
            # reason was given.
            #
            # NARROWED BY O4 (migration 0096) FROM ['rejected', 'on_hold'] TO
            # ['rejected']. Read this before widening it back. A hold's reason moved to
            # PaymentRequestHold, which constrains it there — so `on_hold` in this list
            # would demand the SAME text twice, in two places that could then disagree,
            # and would still say nothing about WHICH of several holds it belonged to.
            # The rule "a refusal must say why" did not weaken; it moved to the row that
            # can hold the whole exchange.
            models.CheckConstraint(
                condition=(~models.Q(status='rejected')
                           | ~models.Q(decision_reason='')),
                name='payment_request_refusal_needs_reason',
            ),
            # O4b: an approval is of some of the request, never more than it and never
            # nothing. NULL until approved.
            models.CheckConstraint(
                condition=(models.Q(approved_amount__isnull=True)
                           | (models.Q(approved_amount__gt=0)
                              & models.Q(approved_amount__lte=models.F('amount')))),
                name='payment_request_approved_amount_within_requested',
            ),
            # O4b: a request that is approved or paid says how much. Added by 0100, after
            # 0099 filled every such row with its requested amount.
            models.CheckConstraint(
                condition=(~models.Q(status__in=['approved', 'confirmed'])
                           | models.Q(approved_amount__isnull=False)),
                name='payment_request_approval_has_amount',
            ),
            # 5a (D-A56): a payment belongs to a PO/PI record OR a contractor bill —
            # never both, never neither. Every row before 0109 has an order and no bill.
            models.CheckConstraint(
                condition=((models.Q(vendor_order__isnull=False)
                            & models.Q(contractor_bill__isnull=True))
                           | (models.Q(vendor_order__isnull=True)
                              & models.Q(contractor_bill__isnull=False))),
                name='payment_request_order_xor_bill',
            ),
        ]

    @property
    def effective_amount(self):
        """The money this request stands for (O4b): approved_amount when set, else amount.

        A request never approved counts at its requested amount; approved and paid ones
        at the approved amount. A REQUEST ONCE APPROVED NEVER COUNTS ABOVE ITS APPROVED
        AMOUNT AGAIN (O4c): held, answered and back awaiting approval, it still counts at
        the approved amount, which is also the most a re-approval may be for.
        Every rule about money committed or paid reads this, never `amount`:
        committed_total(), VendorOrder.paid, _order_money(), the queue's sums.
        """
        return self.approved_amount if self.approved_amount is not None else self.amount

    @property
    def is_partially_approved(self):
        """True when an approval for less than was requested still stands — the screens
        then show both figures. False on a REJECTED row, whose approval (if it had one
        before a hold) no longer stands and counts nothing."""
        return (self.approved_amount is not None and self.approved_amount < self.amount
                and self.status != self.REJECTED)

    @property
    def scope_label(self):
        """What this payment is FOR, in one phrase — never `project`, which is only the
        display anchor (see the note on that field). Delegates to the order, so the
        payment and its order can never describe their scope differently.

        Four forms: the site's project_id for a single-site order; "N sites" for several;
        the tender names for a site-less order sized against programs; "Order #<pk>"
        when the order names neither.

        A contractor bill's payment (5a) names the bill's one site. The id test comes
        first and costs no query, so a PO/PI payment reads exactly as before.
        """
        if self.contractor_bill_id is not None:
            return self.contractor_bill.project.project_id
        return self.vendor_order.scope_label

    @property
    def open_hold(self):
        """The hold nobody has answered yet, or None (O4).

        At most one can exist — `uniq_open_hold_per_payment_request` is a partial unique
        index on `responded_at IS NULL` — so `.first()` is the whole answer and not a
        pick from several. Reads `self.holds.all()` rather than filtering, so a prefetch
        of the holds makes it free; a page that lists payments should prefetch them.
        """
        return next((h for h in self.holds.all() if h.responded_at is None), None)

    def __str__(self):
        # `project` is nullable since O2d and __str__ must not raise on a site-less
        # payment. Reads the FK id, not scope_label: __str__ is called from places that
        # hold no prefetch, and scope_label walks two relations.
        if self.project_id:
            anchor = self.project.project_id
        elif self.vendor_order_id:
            anchor = f'order #{self.vendor_order_id}'
        else:
            anchor = f'bill #{self.contractor_bill_id}'   # 5a: a bill payment has no order
        return f"PR-{self.pk} {anchor} — {self.vendor} ₹{self.amount}"


class PaymentRequestHold(models.Model):
    """ONE HOLD, ONE RESPONSE (O4).

    An approver holds a payment request and says why; SCM answers that hold once. A
    request may be held MORE THAN ONCE — each hold is a NEW ROW, never an edit of the
    last one — so the whole back-and-forth is readable in order, and a second hold can
    never erase the first hold's reason or the answer SCM gave to it.

    NOTHING IS EDITED AFTER IT IS WRITTEN. `reason` and `held_by` are fixed at creation;
    `response`, `responded_by` and `responded_at` are written once, together, by the
    answer. There is no path that rewrites either half, and a correction is a further
    hold, the same rule the order module applies to itself (see the VendorOrder section
    note: a mistake is corrected by recording what happened next to it).

    WHY A ROW AND NOT TWO COLUMNS ON `PaymentRequest`. `decision_reason` is one text
    field: a second hold would overwrite the first, and the answer would have nowhere to
    go at all. The precedent is `DueDateCommitment` — a two-sided exchange that is
    never edited in place, with a partial unique index keeping exactly one of them live.
    """

    payment_request = models.ForeignKey(
        PaymentRequest, on_delete=models.PROTECT, related_name='holds',
    )

    # NOT NULL and non-empty (the CHECK below). A hold with no reason gives SCM nothing
    # to answer, which is the whole purpose of holding rather than rejecting.
    reason   = models.TextField()
    held_by  = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='payment_holds_taken',
    )
    held_at  = models.DateTimeField(auto_now_add=True)

    # SCM's answer. Blank until answered; the three move together — see the CHECK.
    response     = models.TextField(blank=True, default='')
    responded_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='payment_holds_answered',
    )
    responded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-held_at']
        constraints = [
            # A hold always says why.
            models.CheckConstraint(
                condition=~models.Q(reason=''),
                name='payment_hold_needs_reason',
            ),
            # An answer is a whole event or none of it: text implies both stamps.
            # Expressed as the VALID case, matching payment_request_refusal_needs_reason.
            #
            # KNOWN INTERACTION WITH SET_NULL, and it is the wanted one. `responded_by`
            # is SET_NULL, so DELETING the answering profile would try to null a column
            # this constraint requires, and the delete fails rather than half-erasing an
            # answer. Profiles are deactivated, never deleted, so no product path reaches
            # it; the FK stays SET_NULL rather than PROTECT because `held_by` is already
            # PROTECT and the two halves are not equally load-bearing.
            models.CheckConstraint(
                condition=(models.Q(response='')
                           | (models.Q(responded_by__isnull=False)
                              & models.Q(responded_at__isnull=False))),
                name='payment_hold_response_needs_responder',
            ),
            # AT MOST ONE OPEN HOLD per request. Partial (condition=) so any number of
            # answered holds may sit beside the live one — the same shape as
            # uniq_current_due_date_per_assignment.
            models.UniqueConstraint(
                fields=['payment_request'],
                condition=models.Q(responded_at__isnull=True),
                name='uniq_open_hold_per_payment_request',
            ),
        ]

    def __str__(self):
        state = 'answered' if self.responded_at else 'open'
        return f"Hold ({state}) on PR-{self.payment_request_id}"


# ---------------------------------------------------------------------------
# O1 — vendor orders
#
# A VendorOrder RECORDS a purchase order that was issued OUTSIDE PMS. PMS never
# generates, numbers or approves a PO: SCM places the order with the vendor the way it
# always has, and then records here what was ordered, for which sites, and at what
# amount. `po_number` is whatever the vendor or SCM's own system called it.
#
# SCOPE IS A SET OF SITES, NOT A GROUP. An order names its sites directly through
# VendorOrderSite. A procurement SiteGroup is a PICKER — the raise view may offer "every
# site in this locked group" — and `via_site_group` remembers that it was used, for
# display only. Nothing reads membership through the group, so a group that later loses
# a site (it cannot once locked, but may while draft) never changes an order.
#
# THE SITES ARE THE REQUIREMENT AN ORDER WAS SIZED AGAINST — NOT A DESTINATION AND NOT AN
# ALLOCATION (O2d, 23 Sep 2026). Material may be held centrally and issued later. An
# order may have ZERO sites and name only its tenders (VendorOrderProgram); Residential is
# the one shape that always carries exactly one site, and there it is also the
# destination. This module holds no stock and allocates nothing.
#
# NO EDIT, NO DELETE, NO SOFT DELETE, on the order and on its sites, lines and
# documents. A mistake is corrected by recording what actually happened next to it, not
# by rewriting the record. VendorOrderProgram is the ONE exception, and a deliberate one:
# it records which tenders the order was sized against, which is an intention rather than
# a fact about money, and the raiser may add to it and remove from it — see its docstring.
# The immutability rule above is about the other four.
#
# Every FK INTO an order is PROTECT, so an order with any line, site, program, document
# or payment cannot be deleted by the ORM either. There is no delete() override, and the
# only save() override (VendorOrderDocument's) merely trims a value: the absence of any
# write path other than creation is the enforcement, and a future edit view is the thing
# to refuse in review.
#
# PAID, BALANCE AND INVOICED ARE PROPERTIES, NEVER COLUMNS — sums over the children,
# computed at read time, the same reason aggregate_group_boq() stores nothing: a stored
# roll-up is how the figure and its parts drift apart.
#
# THE ORDER TOTAL IS THE ONE EXCEPTION, AND IT IS NOT A ROLL-UP (O3r). total_amount is
# the figure printed on the PO, typed in by SCM, and `total` returns it. The lines are the
# requirement the order was sized against — a read-only snapshot whose amounts are
# optional — so their sum is not the order's value and nothing may treat it as such. The
# Residential raise still prices every line and stores their sum here, so on that path the
# two agree by construction.
# ---------------------------------------------------------------------------

VENDOR_ORDER_DOC_PO      = 'po'
VENDOR_ORDER_DOC_PI      = 'pi'
VENDOR_ORDER_DOC_INVOICE = 'invoice'
VENDOR_ORDER_DOC_OTHER   = 'other'

VENDOR_ORDER_DOC_TYPE_CHOICES = [
    (VENDOR_ORDER_DOC_PO,      'Purchase order'),
    (VENDOR_ORDER_DOC_PI,      'Proforma invoice'),
    (VENDOR_ORDER_DOC_INVOICE, 'Invoice'),
    (VENDOR_ORDER_DOC_OTHER,   'Other'),
]


def committed_total(payments):
    """THE ONE RULE for how much of an order's total is spoken for: the sum of every
    payment whose status is not REJECTED. Awaiting approval, approved, on hold and paid
    all count — each is money someone asked for and nobody refused.

    Written for all five statuses before any of them was reachable, so that O4's approval
    flow changed which status a payment is in and never this rule — every payment is now
    created PENDING_APPROVAL and this function did not move. ON_HOLD counts on purpose: a
    held payment may yet be released, and freeing its amount would let a second request
    spend the same money.

    Takes an iterable of PaymentRequest rather than a queryset so prefetched rows cost no
    query. VendorOrder.committed_amount and every order view call this; nothing else
    re-derives it.

    Each payment counts at its effective_amount (O4b): a request approved for less than
    it asked frees the difference for another request.
    """
    from decimal import Decimal
    return sum((p.effective_amount for p in payments
                if p.status != PaymentRequest.REJECTED),
               Decimal('0'))


def effective_amount_sum():
    """Sum(effective_amount) as a database aggregate, for the readers that sum in SQL
    rather than over rows they hold — the same rule as PaymentRequest.effective_amount."""
    from django.db.models import Sum
    from django.db.models.functions import Coalesce
    return Sum(Coalesce('approved_amount', 'amount',
                        output_field=models.DecimalField(max_digits=14, decimal_places=2)))


class VendorOrder(models.Model):
    """A RECORD of one purchase order issued to one vendor outside PMS.

    PMS never generates, numbers or approves a PO — see the section note above. This row
    says an order exists; its lines say what was ordered, its sites and programs say
    whose requirement it was sized against, its documents hold the PO / PI / invoice
    files, and `payments` (PaymentRequest) are the money paid against it.

    No edit, no delete, no soft delete.
    """

    # PROTECT: Vendor has no hard-delete path (only is_active), and an order must never
    # lose the party it was placed with.
    vendor = models.ForeignKey(
        Vendor, on_delete=models.PROTECT, related_name='vendor_orders',
    )

    # Set once, at creation. Every site on an order shares it — enforced in the raise
    # views, not here, because the sites are rows written after this one. It exists so
    # an order is Residential or RESCO without joining through its sites.
    project_type = models.CharField(max_length=20, choices=Project.PROJECT_TYPE_CHOICES)

    # The vendor's / SCM's own numbers, as printed on their documents. Blank when not yet
    # known; PMS assigns none of its own.
    po_number = models.CharField(max_length=100, blank=True, default='')
    pi_number = models.CharField(max_length=100, blank=True, default='')

    # A HISTORICAL FACT ABOUT THE MOMENT OF RAISING, NOT DERIVED STATE. True if, when this
    # order was recorded, any of its sites' BOQ quantities were still unfrozen (the site
    # was in no locked procurement group). A later lock does not make it False and must
    # not: the question it answers is "was this order placed against moving numbers".
    #
    # MEANINGFUL FOR GROUP-SCOPED ORDERS ONLY. Residential has no procurement groups, so
    # nothing is ever frozen or unfrozen and a Residential order always stores False —
    # read it there as "not applicable", never as "quantities were frozen". O3's group
    # ordering is the first writer that can set it True.
    raised_with_unfrozen_quantities = models.BooleanField(default=False)

    note = models.TextField(blank=True, default='')

    # THE ORDER'S VALUE, AS PRINTED ON THE PO (O3r). Entered, never summed — see the
    # section note. Every money rule reads it through `total`: committed_total() is
    # measured against it, available_to_request is it minus that, balance is it minus
    # paid. The Residential raise writes the sum of its priced lines; the group raise
    # writes what SCM typed from the PO. Migration 0097 filled existing rows from their
    # lines.
    total_amount = models.DecimalField(max_digits=14, decimal_places=2)

    created_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='created_vendor_orders',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    # R-14 idempotency key — see PaymentRequest.client_uuid.
    client_uuid = models.UUIDField(null=True, blank=True, unique=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.CheckConstraint(condition=models.Q(total_amount__gt=0),
                                   name='vendor_order_total_amount_positive'),
        ]

    def __str__(self):
        ref = self.po_number or f'#{self.pk}'
        return f"Order {ref} — {self.vendor}"

    # ── Totals. `total` is the stored PO figure; the rest are computed and NEVER
    # stored — see the section note. Each computed one is one aggregate query; a caller
    # rendering many orders should annotate its queryset instead of reading these in a
    # loop.

    @property
    def total(self):
        """The order total from the PO — total_amount. NOT the sum of the lines (O3r):
        a line's amount is optional, and the lines describe the requirement, not the
        price."""
        return self.total_amount

    @property
    def paid(self):
        """Sum of payments Finance has CONFIRMED (paid), each at its effective_amount —
        what was approved, which is what was paid (O4b). Every other status — awaiting
        approval, approved, on hold, rejected — is money not yet paid and counts nothing.
        """
        from decimal import Decimal
        return (self.payments.filter(status=PaymentRequest.CONFIRMED)
                .aggregate(s=effective_amount_sum())['s'] or Decimal('0'))

    @property
    def balance(self):
        """total − paid. Negative if more was paid than ordered; not clamped, because
        an overpayment is a fact someone needs to see."""
        return self.total - self.paid

    @property
    def committed_amount(self):
        """Sum of payments that hold part of the order total — see committed_total().

        Reads `self.payments.all()`, so a caller that prefetched payments pays no query.
        """
        return committed_total(self.payments.all())

    @property
    def available_to_request(self):
        """total − committed_amount: the most a new payment request may be for."""
        return self.total - self.committed_amount

    @property
    def invoiced(self):
        """Sum of invoice_amount over the order's invoice documents."""
        from django.db.models import Sum
        from decimal import Decimal
        return (self.documents.filter(doc_type=VENDOR_ORDER_DOC_INVOICE)
                .aggregate(s=Sum('invoice_amount'))['s'] or Decimal('0'))

    @property
    def scope_label(self):
        """What this order was sized against, in one phrase — the one definition, which
        PaymentRequest.scope_label delegates to so an order and its payments can never
        describe their scope differently.

        Four forms, in order: the site's project_id for a single-site order; "N sites"
        for several; the tender names for a site-less order sized against programs;
        "Order #<pk>" when the order names neither.

        Reads `self.sites.all()` and `self.programs.all()`, so a caller that prefetched
        them pays no query; one that did not pays two.
        """
        sites = list(self.sites.all())
        if len(sites) == 1:
            return sites[0].project.project_id
        if sites:
            return f'{len(sites)} sites'
        names = [link.program.name for link in self.programs.all()]
        if names:
            return ', '.join(names)
        return f'Order #{self.pk}'


class VendorOrderSite(models.Model):
    """One site whose REQUIREMENT this order was sized against. No edit, no delete.

    NOT A DESTINATION AND NOT AN ALLOCATION. Naming a site here says the quantities on
    this order were worked out from that site's needs — nothing more. The material may be
    delivered to a central store and issued to sites later, in whatever split the work
    turns out to need, and none of that is recorded here. AN ORDER MAY HAVE ZERO SITES:
    a stock purchase sized against a tender as a whole names its programs
    (VendorOrderProgram) and no site at all.

    RESIDENTIAL IS THE ONE CASE WHERE IT IS ALSO THE DESTINATION. A Residential order
    carries exactly one site, enforced in vendor_order_create, and that site is both the
    requirement it was sized against and where the material goes.

    THIS MODULE HOLDS NO STOCK AND PERFORMS NO ALLOCATION. There is no goods-received
    balance here, no issue-to-site, no reservation; `StockLocation` exists but the
    warehouse process that would use it is not operational. Nothing may read these rows
    as "this much material is owed to this site" — see execution-model.md §12 (23 Sep).
    """

    order = models.ForeignKey(
        VendorOrder, on_delete=models.PROTECT, related_name='sites',
    )
    project = models.ForeignKey(
        Project, on_delete=models.PROTECT, related_name='vendor_order_sites',
    )
    # DISPLAY ONLY — "this site came onto the order by picking group X". Null for
    # Residential, which has no groups, and for a RESCO site picked individually.
    # SET_NULL because the order's scope is the site rows, never the group; nothing may
    # read membership through this FK.
    via_site_group = models.ForeignKey(
        'SiteGroup', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='vendor_order_sites',
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['order', 'project'],
                                    name='uniq_vendor_order_site'),
        ]

    def __str__(self):
        return f"{self.order} — {self.project.project_id}"


class VendorOrderProgram(models.Model):
    """One tender this order was sized against. Unlike every other child of an
    order, these rows may be edited and removed — see below.

    DERIVED AT RAISE TIME, THEN OWNED BY THE RAISER. The raise view fills these in from
    the programs of the sites that were chosen, so the common case needs no input. They
    are then EDITABLE and REMOVABLE by the raiser, because a central purchase is often
    sized against a tender whose sites are not all known yet, and against more than one.
    That makes this the only mutable child of an order, and it is mutable on purpose: it
    records an intention, not a fact about money.

    NOT A COST ALLOCATION. No share of the order's total attaches to a program here, and
    nothing may derive one. The order's money is its lines and its payments, whole.
    """

    order = models.ForeignKey(
        VendorOrder, on_delete=models.PROTECT, related_name='programs',
    )
    program = models.ForeignKey(
        'Program', on_delete=models.PROTECT, related_name='vendor_order_programs',
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['order', 'program'],
                                    name='uniq_vendor_order_program'),
        ]

    def __str__(self):
        return f"{self.order} — {self.program.name}"


class VendorOrderLine(models.Model):
    """One item of the requirement an order was sized against. No edit, no delete.

    A READ-ONLY SNAPSHOT, AMOUNTS OPTIONAL (O3r). The group raise writes one line per
    catalogue item in the consolidated requirement of the sites it names, with the
    quantity worked out server-side and an amount only where SCM chose to give one. The
    Residential raise still writes a priced line for every item it orders. Either way the
    order's value is VendorOrder.total_amount, never the sum of these — so both columns
    are nullable, and each is still positive when present.

    THE DISPLAYED IDENTITY IS A SNAPSHOT, and the FKs beside it may go null. Both FKs are
    SET_NULL — a catalogue row can be deactivated and a BOQ row can be deleted by the
    OPEX picker — so `item_code`, `item_description`, `item_unit` and `item_category` are
    copied at creation and are what every screen shows, "so the record survives the row"
    exactly as BOQCorrection does.
    """

    order = models.ForeignKey(
        VendorOrder, on_delete=models.PROTECT, related_name='lines',
    )
    item_master = models.ForeignKey(
        'BOQItemMaster', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='vendor_order_lines',
    )
    # Single-site Residential lines only. A consolidated RESCO line spans several sites'
    # BOQ rows and so names none of them; it joins on item_master instead.
    boq_item = models.ForeignKey(
        BOQItem, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='vendor_order_lines',
    )

    #: Point-in-time identity of the line — the displayed values.
    item_code        = models.CharField(max_length=32, blank=True, default='')
    item_description = models.TextField()
    item_unit        = models.CharField(max_length=20, blank=True, default='')
    item_category    = models.CharField(max_length=64, blank=True, default='')

    quantity = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    amount   = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)

    # B-3b — set only on a configured-ACCB line from the group raise or Add PO / PI, null on
    # every catalogue line. Every ACCB is item_master OPX-273, so this is what keeps two
    # configurations apart for B-5 consolidation and receipts. No index: nothing filters on
    # it yet (B-5 adds one if it does).
    accb_config_key = models.CharField(max_length=512, null=True, blank=True)  # ACCBConfig.config_key copied at raise; same length

    class Meta:
        ordering = ['pk']
        constraints = [
            # NULL spelled out rather than left to SQL's three-valued logic, so the
            # constraint says the same thing in Python validation as in the database.
            models.CheckConstraint(condition=models.Q(quantity__isnull=True)
                                   | models.Q(quantity__gt=0),
                                   name='vendor_order_line_quantity_positive'),
            models.CheckConstraint(condition=models.Q(amount__isnull=True)
                                   | models.Q(amount__gt=0),
                                   name='vendor_order_line_amount_positive'),
        ]

    def __str__(self):
        return f"{self.order} — {self.item_code or '(ad-hoc)'} × {self.quantity}"


class VendorOrderDocument(models.Model):
    """A file attached to an order — the PO, the PI, an invoice, or anything else.

    APPEND-ONLY: no edit, no delete, no soft delete. A wrong upload is superseded by a
    correct one beside it. Shape follows ProjectDocument, minus its soft-delete fields.

    AN INVOICE HERE IS A FILE, NOT AN INVOICE MODEL (D-2). doc_type='invoice' carries the
    vendor's invoice number and amount so `VendorOrder.invoiced` can be summed, and that
    is all. Money paid is PaymentRequest, and stays PaymentRequest.

    NO URL IS STORED. `bucket` + `path` are the fact; supabase_storage.
    vendor_order_document_url() builds the URL, which is the single place to switch to
    signed URLs later.
    """

    order = models.ForeignKey(
        VendorOrder, on_delete=models.PROTECT, related_name='documents',
    )
    doc_type = models.CharField(max_length=10, choices=VENDOR_ORDER_DOC_TYPE_CHOICES)

    # Required for doc_type='invoice' — the CHECK below. Blank / null on every other type.
    invoice_number = models.CharField(max_length=100, blank=True, default='')
    invoice_amount = models.DecimalField(max_digits=14, decimal_places=2,
                                         null=True, blank=True)

    file_name    = models.CharField(max_length=255)   # Original filename, as uploaded
    bucket       = models.CharField(max_length=100)
    path         = models.CharField(max_length=500)   # Path within `bucket`
    file_type    = models.CharField(max_length=100, blank=True, default='')  # MIME type as uploaded
    file_size_kb = models.PositiveIntegerField(default=0)

    uploaded_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='vendor_order_documents',
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-uploaded_at']
        constraints = [
            # Expressed as the VALID case: not an invoice, or an invoice with a number and
            # a positive amount. An invoice that cannot be summed is not an invoice.
            models.CheckConstraint(
                condition=(~models.Q(doc_type=VENDOR_ORDER_DOC_INVOICE)
                           | (~models.Q(invoice_number='')
                              & models.Q(invoice_amount__isnull=False)
                              & models.Q(invoice_amount__gt=0))),
                name='vendor_order_invoice_needs_number_and_amount',
            ),
            # One invoice number per order: a second upload of the same invoice would be
            # summed twice into VendorOrder.invoiced. The BACKSTOP only — the views refuse
            # a duplicate before any upload, and more strictly (trimmed AND
            # case-insensitive); this index compares the stored text exactly. save()
            # trims, so the two agree on whitespace.
            models.UniqueConstraint(
                fields=['order', 'invoice_number'],
                condition=models.Q(doc_type=VENDOR_ORDER_DOC_INVOICE),
                name='uniq_invoice_number_per_order',
            ),
        ]

    def __str__(self):
        return f"{self.order} — {self.get_doc_type_display()}: {self.file_name}"

    def save(self, *args, **kwargs):
        """Store invoice_number trimmed, case as entered, so the unique index and the
        views' duplicate check agree on what "the same number" is. Normalisation only —
        this is not an edit path (see the section note). bulk_create skips save(); its
        only callers pass numbers already trimmed by order_views._validate_document_slots.
        """
        self.invoice_number = (self.invoice_number or '').strip()
        super().save(*args, **kwargs)


class DesignSubmission(models.Model):
    """Design document or drawing submitted by a Design user for a project."""

    PENDING  = 'Pending'
    APPROVED = 'Approved'
    REJECTED = 'Rejected'
    STATUS_CHOICES = [
        (PENDING,  'Pending'),
        (APPROVED, 'Approved'),
        (REJECTED, 'Rejected'),
    ]

    project      = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='design_submissions')
    submitted_by = models.ForeignKey(
        'UserProfile', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='design_submissions',
    )
    title        = models.CharField(max_length=200)
    description  = models.TextField(blank=True, default='')

    # Supabase storage — same three-field pattern as ProjectDocument / TaskAttachment
    file_name     = models.CharField(max_length=255, blank=True, default='')
    file_url      = models.URLField(max_length=1000, blank=True, default='')
    supabase_path = models.CharField(max_length=500, blank=True, default='')

    status       = models.CharField(max_length=20, choices=STATUS_CHOICES, default=PENDING)
    submitted_at = models.DateTimeField(auto_now_add=True)

    reviewed_by  = models.ForeignKey(
        'UserProfile', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='reviewed_design_submissions',
    )
    reviewed_at  = models.DateTimeField(null=True, blank=True)
    review_notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-submitted_at']

    def __str__(self):
        return f"{self.project.project_id} — {self.title}"


class TaskDurationTemplate(models.Model):
    """
    SUPERSEDED BY TaskTemplateTask.duration_days — NO LONGER READ BY ANYTHING.

    Was: admin-editable default duration_days for each task in the residential project
    template. Since prompt 0.4 the durations that activation actually uses live on
    TaskTemplateTask, and migration 0067 read this table once to seed them. Nothing
    reads it now.

    The table is deliberately NOT dropped — that is a separate decision with its own
    migration — and the two screens that used to edit it (admin_task_durations,
    subadmin_task_durations) are read-only and now render the active TaskTemplate
    instead. Do not repoint anything back at this model: a saved edit here would have
    no effect anywhere, which is worse than the screen not existing.

    Note also that its unique_together is ('project_type', 'task_name') — phase_name is
    stored and displayed but never matched on, so two identically-named tasks in
    different phases could not carry different durations. TaskTemplateTask has no such
    limit: its uniqueness is per-phase.
    """

    PROJECT_TYPE_CHOICES = [
        ('residential', 'Residential'),
    ]

    project_type  = models.CharField(max_length=50, choices=PROJECT_TYPE_CHOICES, default='residential')
    phase_name    = models.CharField(max_length=100)
    task_name     = models.CharField(max_length=200)
    task_type     = models.CharField(max_length=20)   # 'Internal' or 'External'
    duration_days = models.PositiveIntegerField(default=1)
    updated_by    = models.ForeignKey(
        User,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='duration_template_edits',
    )
    updated_at    = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('project_type', 'task_name')
        ordering        = ['project_type', 'phase_name', 'task_name']

    def __str__(self):
        return f"{self.project_type} | {self.phase_name} | {self.task_name} ({self.duration_days}d)"


# ---------------------------------------------------------------------------
# Versioned task templates (R-7)
#
# The phase/task list a project is built from at activation. Before prompt 0.4 this
# lived in Python source as build_residential_phases(); it is data now, so a template
# can be changed without a deploy and last month's version is still on record.
# ---------------------------------------------------------------------------


class TemplateVersionLocked(Exception):
    """Raised when something tries to change the content of a non-draft template version."""


def _require_draft_template(template, what):
    """Guard for R-7: template content is editable only while the version is a draft.

    Archived is frozen as hard as active — an archived version is the record of what
    a project built last month was built from, and rewriting it would make that record
    a lie.

    SHARED BY BOTH VERSIONED FAMILIES — TaskTemplate (0.4) and Checklist (0.5). It reads
    `template.DRAFT` off the version rather than naming one class, so the two families
    cannot drift into two different answers to the same question. Any third versioned
    template must expose DRAFT/ACTIVE/ARCHIVED, `status` and `version_no` and reuse this.
    """
    if template is None:          # unsaved parent; the parent's own save() will fail first
        return
    if template.status != template.DRAFT:
        raise TemplateVersionLocked(
            f"Cannot modify {what}: {template} is '{template.status}', not a draft. "
            f"Editing an active template means creating version {template.version_no + 1} "
            f"as a draft, changing that, and calling activate() (R-7)."
        )


class TaskTemplate(models.Model):
    """One numbered version of a project task template — the phase/task list a project
    is built from at activation.

    R-7: a version's content is editable ONLY while it is `draft`. Editing an active
    template means creating version+1 as a draft, changing that, then calling
    activate(), which archives version N in the same transaction. Rows in an active or
    archived version are never modified in place.

    Versioned by an integer on the row, matching the BOQ.version / DesignFile.version
    precedent already in this codebase rather than introducing a separate version model.

    A PROJECT DOES NOT HOLD A REFERENCE TO THE VERSION IT WAS BUILT FROM, and does not
    need one. Task.task_name, assigned_role, task_type and duration_days are plain
    COPIES taken at bulk_create, so an in-flight project is structurally immune to its
    template being upgraded — that is the answer to B-10. Task.template_task records
    which template row a task came from for provenance only; nothing reads it back to
    decide behaviour.

    ENFORCEMENT LIMIT, stated rather than implied: the R-7 guards below are save()/
    delete() overrides on the child models. QuerySet.update(), QuerySet.delete() and
    the FK cascade from deleting a TaskTemplate all operate in SQL and bypass them
    entirely — the same honest half-measure as StatusTransition's append-only overrides.
    """

    DRAFT    = 'draft'
    ACTIVE   = 'active'
    ARCHIVED = 'archived'

    STATUS_CHOICES = [
        (DRAFT,    'Draft'),
        (ACTIVE,   'Active'),
        (ARCHIVED, 'Archived'),
    ]

    code           = models.CharField(max_length=50)   # Cross-version identity: v1 and v2 of one template share it
    label          = models.CharField(max_length=100)
    # Project.project_type vocabulary ('Residential'), NOT TaskDurationTemplate's
    # lowercase 'residential' — this value is compared directly to project.project_type.
    project_type   = models.CharField(max_length=20, choices=Project.PROJECT_TYPE_CHOICES)
    version_no     = models.PositiveIntegerField(default=1)
    status         = models.CharField(max_length=10, choices=STATUS_CHOICES, default=DRAFT)
    effective_from = models.DateField(null=True, blank=True)   # Stamped by activate()
    created_by     = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='task_templates_created',
    )
    created_at     = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['code', '-version_no']
        indexes = [
            # Activation's hot path is filter(project_type=..., status='active').
            models.Index(fields=['project_type', 'status'], name='tasktmpl_type_status_idx'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['code', 'version_no'],
                name='uniq_task_template_code_version',
            ),
            # At most ONE active version per template code. Partial (condition=) so any
            # number of draft and archived versions may coexist beside it — the history
            # is kept, the exclusivity is not weakened by keeping it. Same shape as
            # uniq_active_site_group_membership_per_type (renamed from
            # uniq_active_site_group_membership by 1.1a).
            models.UniqueConstraint(
                fields=['code'],
                condition=models.Q(status='active'),   # literal: a nested Meta cannot see the outer class body's ACTIVE
                name='uniq_active_task_template_per_code',
            ),
        ]

    def __str__(self):
        return f"{self.code} v{self.version_no} ({self.status})"

    @property
    def is_editable(self):
        """Content may be changed only while the version is a draft (R-7)."""
        return self.status == self.DRAFT

    def activate(self):
        """Make this draft the active version, archiving the current active one.

        Both writes happen in ONE transaction, so there is no instant at which a
        template code has two active versions or none. The partial unique constraint
        would reject the former regardless; doing it explicitly states the intent
        rather than leaning on an IntegrityError to express it.
        """
        if self.status != self.DRAFT:
            raise TemplateVersionLocked(
                f"Only a draft version can be activated; {self} is '{self.status}'."
            )
        with transaction.atomic():
            # filter().update() rather than load-and-save: the archive and the
            # activation must not interleave with a concurrent activate() of a third
            # version, and the partial unique constraint is what adjudicates a race.
            TaskTemplate.objects.filter(
                code=self.code, status=self.ACTIVE,
            ).exclude(pk=self.pk).update(status=self.ARCHIVED)

            self.status = self.ACTIVE
            if self.effective_from is None:
                self.effective_from = timezone.now().date()
            self.save(update_fields=['status', 'effective_from'])
        return self


class TaskTemplatePhase(models.Model):
    """One phase of a template version. Becomes a ProjectPhase at activation."""

    template   = models.ForeignKey(TaskTemplate, related_name='phases', on_delete=models.CASCADE)
    code       = models.CharField(max_length=50)    # Stable across versions; label may be reworded
    label      = models.CharField(max_length=100)   # Copied verbatim into ProjectPhase.phase_name
    sort_order = models.PositiveIntegerField()      # Becomes ProjectPhase.phase_order

    class Meta:
        ordering = ['sort_order']
        constraints = [
            models.UniqueConstraint(
                fields=['template', 'code'],
                name='uniq_task_template_phase_code',
            ),
            # sort_order is deliberately NOT unique: reordering two phases in a draft
            # would otherwise need a temporary-value dance for no gain, and a duplicate
            # sort_order degrades to a stable tie-break, not to corruption.
        ]

    def __str__(self):
        return f"{self.template.code} v{self.template.version_no} / {self.label}"

    def save(self, *args, **kwargs):
        # R-7: content of an active or archived version is immutable.
        _require_draft_template(self.template, f"phase '{self.label}'")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        # R-7: content of an active or archived version is immutable.
        _require_draft_template(self.template, f"phase '{self.label}'")
        return super().delete(*args, **kwargs)


class TaskTemplateTask(models.Model):
    """One task of a template phase. Becomes a Task at activation.

    assigned_role and task_type use Task.ROLE_CHOICES and Task.TYPE_CHOICES — the same
    constants, not a parallel vocabulary.
    """

    phase                = models.ForeignKey(TaskTemplatePhase, related_name='tasks', on_delete=models.CASCADE)
    code                 = models.CharField(max_length=100)   # Stable across versions; label may be reworded
    label                = models.CharField(max_length=200)   # Copied verbatim into Task.task_name
    sort_order           = models.PositiveIntegerField()      # Becomes Task.task_order
    assigned_role        = models.CharField(max_length=20, choices=Task.ROLE_CHOICES, default=Task.PM)
    task_type            = models.CharField(max_length=10, choices=Task.TYPE_CHOICES, default=Task.INTERNAL)
    duration_days        = models.PositiveIntegerField(default=1)
    is_payment_milestone = models.BooleanField(default=False)
    # A mirror task's status is derived from another object and NO HUMAN MAY WRITE IT.
    #
    # Authored here on the template row and COPIED onto every Task built from it, the
    # same way the six fields above are copied — see Task.is_mirror, which carries the
    # full rationale. The refusal itself lives in `_apply_task_status_change()` (R-18)
    # and is ADDED BY PROMPT 1.3c; the counter exclusion is ADDED BY PROMPT 1.3b. As of
    # this migration NOTHING READS THIS FIELD.
    #
    # NOT indexed here, unlike on Task: this table holds 74 rows across both templates
    # and is only ever read whole, at activation.
    is_mirror            = models.BooleanField(default=False)

    class Meta:
        ordering = ['sort_order']
        constraints = [
            models.UniqueConstraint(
                fields=['phase', 'code'],
                name='uniq_task_template_task_code',
            ),
        ]

    def __str__(self):
        return self.label

    def save(self, *args, **kwargs):
        # R-7: content of an active or archived version is immutable.
        _require_draft_template(self.phase.template, f"task '{self.label}'")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        # R-7: content of an active or archived version is immutable.
        _require_draft_template(self.phase.template, f"task '{self.label}'")
        return super().delete(*args, **kwargs)


# ---------------------------------------------------------------------------
# SCHED-2 — the duration table the RESCO auto-schedule reads.
#
# A block is a run of template tasks that share one planned start and one due date;
# its length depends on the site's DC capacity band. The scheduler
# (scheduling.schedule_site) walks a template's active blocks in `sequence` order.
#
# DATA, NOT CODE, ON PURPOSE (spec Layer 2): when the PMs give numbers for a task in no
# block today (RMS, the generation meter, Net Meter Installation), it is a row added
# here, not a release. Deliberately NOT under R-7's draft-only rule: these rows are a
# planning table read at schedule time, never copied onto a project, so editing one
# changes future runs and nothing already built from the template.
# ---------------------------------------------------------------------------

def _half_day_multiple(field):
    """CHECK condition: `field` is a whole number of half days.

    x + x = FLOOR(x + x) rather than x * 2: a DecimalField times an integer literal is
    a mixed-type expression Django refuses without an output_field, while a decimal plus
    itself stays a decimal. FLOOR works on SQLite (the test database) and Postgres alike,
    as in material_line_count_unit_whole.
    """
    doubled = models.F(field) + models.F(field)
    return models.Q(**{f'{field}__gte': 0}) & models.Q(Exact(doubled, Floor(doubled)))


# The three per-band length columns, read by the CHECKs below, clean() and the scheduler.
SCHEDULE_DURATION_FIELDS = ('days_le_50', 'days_51_100', 'days_101_plus')


class ScheduleBlock(models.Model):
    """One step of a template's auto-schedule, with its length per capacity band.

    Lengths are days in steps of 0.5; the scheduler converts them to integer half-day
    units and never uses floats (spec Layer 5). A block whose tasks are all Not
    Applicable on a site takes zero days there.
    """

    template      = models.ForeignKey(
        TaskTemplate,
        on_delete=models.CASCADE,  # The blocks are the template's own configuration, like its phases: they go with it
        related_name='schedule_blocks',
    )
    sequence      = models.PositiveIntegerField()  # Order the blocks run in on a site; unique per template
    name          = models.CharField(max_length=100)
    days_le_50    = models.DecimalField(max_digits=4, decimal_places=1)  # Days for DC kWp <= 50
    days_51_100   = models.DecimalField(max_digits=4, decimal_places=1)  # Days for 50 < DC kWp <= 100
    days_101_plus = models.DecimalField(max_digits=4, decimal_places=1)  # Days for DC kWp > 100
    is_active     = models.BooleanField(default=True)  # Inactive = skipped by the scheduler; its tasks count as in no block

    class Meta:
        ordering = ['template', 'sequence']
        constraints = [
            models.UniqueConstraint(fields=['template', 'sequence'],
                                    name='uniq_schedule_block_sequence'),
            *[models.CheckConstraint(condition=_half_day_multiple(f),
                                     name=f'schedule_block_{f}_half_days')
              for f in SCHEDULE_DURATION_FIELDS],
        ]

    def __str__(self):
        return f'{self.sequence}. {self.name}'

    def clean(self):
        """Same rule as the CHECK constraints, said in words on the admin form."""
        errors = {}
        for field in SCHEDULE_DURATION_FIELDS:
            value = getattr(self, field)
            if value is None:
                continue
            if value < 0 or (value * 2) != (value * 2).to_integral_value():
                errors[field] = 'Use a whole or half number of days (0, 0.5, 1, 1.5, ...).'
        if errors:
            raise ValidationError(errors)


class ScheduleBlockTask(models.Model):
    """Puts one template task in one block. A task is in at most one block anywhere,
    which the one-to-one enforces: two blocks would give it two due dates."""

    block         = models.ForeignKey(ScheduleBlock, on_delete=models.CASCADE, related_name='block_tasks')
    template_task = models.OneToOneField(
        TaskTemplateTask,
        on_delete=models.RESTRICT,  # A scheduled template task cannot be deleted on its own; deleting the whole template (which cascades to this link via its block) still works
        related_name='schedule_block_task',
    )

    class Meta:
        ordering = ['block', 'template_task__sort_order']

    def __str__(self):
        return f'{self.block} — {self.template_task.code}'

    def clean(self):
        """The task must come from the block's own template: a block of the OPEX
        template holding a CAPEX task would schedule nothing and say nothing."""
        if (self.block_id and self.template_task_id
                and self.template_task.phase.template_id != self.block.template_id):
            raise ValidationError({
                'template_task': 'This task belongs to a different template from the block.'})



# ---------------------------------------------------------------------------
# Task dependencies (B-08) — Finish-to-Start, authored on the template,
# materialised onto the instance.
#
# Two models, deliberately, and TaskDependency's docstring says why. Read it
# before changing either.
#
# NOTHING HERE BLOCKS ANYTHING. B-08 was answered by the product owner on
# 30 Aug 2026: a dependent task may be started before its predecessor is Done,
# by ANYONE, with a mandatory reason and a warning. There is no hard block, no
# role gate and no approval step, and none is to be added. The predicate that
# reports an early start lives in projects/task_dependencies.py and is called
# incomplete_predecessors(); it reports, it never refuses.
# ---------------------------------------------------------------------------


class DependencyCycle(Exception):
    """Raised when an edge would close a loop in a task dependency graph.

    A specific exception rather than a generic ValidationError, because whoever hits
    this needs to be told WHICH edge closed the loop and by what existing path — a
    cycle makes every task in it permanently 'waiting on a predecessor', and the loop
    is invisible until somebody tries to work. The message carries the closing edge
    and the chain the new edge would join up.

    A plain Exception, matching TemplateVersionLocked and AppendOnlyViolation — this
    codebase's two other structural-refusal exceptions — rather than a ValidationError
    subclass. There is no form and no admin over these models today; when one is
    written, it catches this by name.
    """


def _reject_dependency_cycle(edge_rows, predecessor, successor, exclude_pk=None):
    """Refuse `predecessor -> successor` if `successor` can already reach `predecessor`.

    `edge_rows` is an iterable of (predecessor_id, successor_id) pairs, ALREADY NARROWED
    to the one scope the new edge lives in — one template version, or one project. The
    caller owns that narrowing because the two models scope differently; this function
    issues no query of its own.

    A straightforward breadth-first walk forward from `successor` over the existing
    edges. A template is tens of tasks, so the graph is small and fits in memory, and a
    cleverer algorithm would buy nothing but a harder thing to read. If the walk reaches
    `predecessor`, the proposed edge closes a loop and the path found is the proof.
    """
    if predecessor.pk is None or successor.pk is None:
        return                      # unsaved endpoints; the FK write will fail first

    forward = {}
    for pred_id, succ_id in edge_rows:
        if exclude_pk is not None and (pred_id, succ_id) == (predecessor.pk, successor.pk):
            continue                # re-saving this very edge is not a new cycle
        forward.setdefault(pred_id, []).append(succ_id)

    # BFS from successor, remembering how each node was reached, so the message can
    # print the actual chain rather than merely assert that one exists.
    came_from = {successor.pk: None}
    queue     = [successor.pk]
    while queue:
        node = queue.pop(0)
        if node == predecessor.pk:
            chain = []
            while node is not None:
                chain.append(node)
                node = came_from[node]
            chain.reverse()         # successor ... -> predecessor
            raise DependencyCycle(
                f"'{predecessor}' -> '{successor}' would close a dependency loop: "
                f"'{successor}' already reaches '{predecessor}' through "
                f"{len(chain) - 1} edge(s) (ids {' -> '.join(str(n) for n in chain)}). "
                f"A cycle makes every task in it permanently waiting on a predecessor."
            )
        for nxt in forward.get(node, ()):
            if nxt not in came_from:
                came_from[nxt] = node
                queue.append(nxt)


class TaskTemplateTaskDependency(models.Model):
    """Within one template version, `successor` may not start until `predecessor` is Done.

    FINISH-TO-START ONLY, AND NO LAG — both are narrowings decided on 30 Aug 2026, not
    omissions (docs/execution-model.md §12). There is deliberately no `dependency_type`
    column: nothing in the business has asked for start-to-start or finish-to-finish,
    and a type column holding one value forever is worse than no column. Add either
    when a real task list needs it.

    R-7, AND IT SITS INSIDE TaskTemplate's VERSIONING SCHEME RATHER THAN BESIDE IT. An
    edge is content of a template version, so it is editable only while that version is
    a draft, enforced through the shared _require_draft_template() that
    TaskTemplatePhase, TaskTemplateTask and ChecklistItem already raise from. Adding an
    edge to a live version would retroactively make in-flight work wait on something it
    was never told about — the same class of harm as adding a question to a live
    checklist, which is why 0.5's guard blocks adds as well as edits.

    BOTH SIDES MUST BELONG TO THE SAME TEMPLATE VERSION. That cannot be a
    CheckConstraint: the two versions are reached through two FK hops and a constraint's
    fields must be local columns — the same wall audit F-1 hit on D-1. It is therefore
    clean() plus a guard in save(), and the honest limit of that is stated once for both
    models on TaskDependency below.
    """

    predecessor = models.ForeignKey(
        'TaskTemplateTask', on_delete=models.CASCADE, related_name='dependents',
    )
    successor   = models.ForeignKey(
        'TaskTemplateTask', on_delete=models.CASCADE, related_name='dependencies',
    )
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name        = 'task template task dependency'
        verbose_name_plural = 'task template task dependencies'
        constraints = [
            # The same edge twice is meaningless.
            models.UniqueConstraint(
                fields=['predecessor', 'successor'],
                name='uniq_task_template_task_dependency',
            ),
            # A task may not depend on itself. BOTH columns are local, so unlike the
            # same-version rule this one IS expressible as a database CHECK — and is
            # written as one for the reason 1.2a wrote execution_groups_are_never_locked
            # as one: a rule the database enforces stops being a rule the code has to
            # remember. The save() guard beside it exists only to raise a readable
            # message instead of an IntegrityError.
            models.CheckConstraint(
                condition=~models.Q(predecessor=models.F('successor')),
                name='task_template_task_dependency_not_self',
            ),
        ]

    def __str__(self):
        return f"{self.predecessor} -> {self.successor}"

    def clean(self):
        # A task may not depend on itself.
        if self.predecessor_id is not None and self.predecessor_id == self.successor_id:
            raise ValidationError(
                f"A template task cannot depend on itself ('{self.predecessor}')."
            )

        if self.predecessor_id is None or self.successor_id is None:
            return

        # Both sides must belong to the same template version. An edge spanning two
        # versions would mean a project waiting on a row from a version it was never
        # built from.
        pred_template = self.predecessor.phase.template_id
        succ_template = self.successor.phase.template_id
        if pred_template != succ_template:
            raise ValidationError(
                f"A dependency must join two tasks of the SAME template version: "
                f"'{self.predecessor}' belongs to {self.predecessor.phase.template} and "
                f"'{self.successor}' belongs to {self.successor.phase.template}."
            )

        # Cycle check, scoped to this template version's own edges.
        _reject_dependency_cycle(
            TaskTemplateTaskDependency.objects
            .filter(predecessor__phase__template_id=pred_template)
            .values_list('predecessor_id', 'successor_id'),
            self.predecessor, self.successor, exclude_pk=self.pk,
        )

    def save(self, *args, **kwargs):
        # R-7: content of an active or archived version is immutable. Checked FIRST, so
        # a change to a live version is refused for being live rather than for whatever
        # else might also be wrong with it.
        if self.predecessor_id is not None:
            _require_draft_template(self.predecessor.phase.template, f"dependency '{self}'")
        if self.successor_id is not None:
            _require_draft_template(self.successor.phase.template, f"dependency '{self}'")
        self.clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        # R-7: removing an edge is a content change like any other.
        if self.predecessor_id is not None:
            _require_draft_template(self.predecessor.phase.template, f"dependency '{self}'")
        return super().delete(*args, **kwargs)


class TaskDependency(models.Model):
    """On ONE project, `successor` may not start until `predecessor` is Done.

    WHY THIS EXISTS RATHER THAN RESOLVING THROUGH THE TEMPLATE AT READ TIME: a template
    version could later be superseded, and an in-flight project's dependencies must not
    change underneath it. This is the same reasoning that made Task.task_name a snapshot
    and closed B-10.

    Rows are COPIES, taken from TaskTemplateTaskDependency at activation by
    materialise_task_dependencies() in projects/task_dependencies.py, exactly as
    Task.task_name is a copy taken at bulk_create. There is deliberately NO FK back to
    the template edge: the copy is the whole point, and a provenance FK here would be
    the first thing a later session resolved behaviour through.

    ON_DELETE IS CASCADE ON BOTH SIDES, CHOSEN RATHER THAN INHERITED. An edge is a
    statement about two tasks; when either task ceases to exist, the statement has no
    subject left. SET_NULL would leave half-edges that incomplete_predecessors() must
    filter out at every single read — a permanent tax to preserve a row that says
    nothing. PROTECT would make deleting a task fail for a reason the user cannot see
    and cannot fix from the screen they are on. Tasks are already CASCADEd away by their
    phase and their project, so CASCADE is also what the surrounding schema does.

    ENFORCEMENT LIMIT, STATED FOR BOTH MODELS RATHER THAN IMPLIED. Same-project (and,
    on the template side, same-version), no-self-reference and no-cycles are clean()/
    save() guards. QuerySet.update(), bulk_create() and QuerySet.delete() operate in SQL
    and bypass them entirely — the identical honest half-measure that StatusTransition
    (R-4), TaskTemplate (R-7) and SiteGroupMembership (D-1) each document about
    themselves. The ONE exception is no-self-reference, which is a database CHECK on
    both models and holds against all three. materialise_task_dependencies() therefore
    writes edges one save() at a time and does not use bulk_create; see its docstring.
    """

    predecessor = models.ForeignKey(
        'Task', on_delete=models.CASCADE, related_name='dependents',
    )
    successor   = models.ForeignKey(
        'Task', on_delete=models.CASCADE, related_name='dependencies',
    )
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name        = 'task dependency'
        verbose_name_plural = 'task dependencies'
        constraints = [
            models.UniqueConstraint(
                fields=['predecessor', 'successor'],
                name='uniq_task_dependency',
            ),
            models.CheckConstraint(
                condition=~models.Q(predecessor=models.F('successor')),
                name='task_dependency_not_self',
            ),
        ]

    def __str__(self):
        return f"{self.predecessor} -> {self.successor}"

    def clean(self):
        if self.predecessor_id is not None and self.predecessor_id == self.successor_id:
            raise ValidationError(
                f"A task cannot depend on itself ('{self.predecessor}')."
            )

        if self.predecessor_id is None or self.successor_id is None:
            return

        # Both sides must belong to the same project. Task has no project FK — it is
        # reached through its phase (feedback_task_project_path), which is exactly why
        # this cannot be a CheckConstraint either.
        pred_project = self.predecessor.phase.project_id
        succ_project = self.successor.phase.project_id
        if pred_project != succ_project:
            raise ValidationError(
                f"A dependency must join two tasks of the SAME project: "
                f"'{self.predecessor}' belongs to {self.predecessor.phase.project} and "
                f"'{self.successor}' belongs to {self.successor.phase.project}."
            )

        _reject_dependency_cycle(
            TaskDependency.objects
            .filter(predecessor__phase__project_id=pred_project)
            .values_list('predecessor_id', 'successor_id'),
            self.predecessor, self.successor, exclude_pk=self.pk,
        )

    def save(self, *args, **kwargs):
        self.clean()
        return super().save(*args, **kwargs)


def derive_checklist_code(name, checklist_model, exclude_pk=None):
    """Derive a stable, unique family code for a Checklist from its human name.

    TaskTemplate.code is always supplied explicitly because templates are seeded by
    migrations. Checklists are created through a screen where the admin types only a
    name, so the code is derived here rather than made the admin's problem.

    VERSION 2 AND LATER MUST PASS THE FAMILY'S CODE EXPLICITLY. Deriving it again from
    the same name would find v1's code already taken and hand back a disambiguated one,
    which would make v2 a separate family rather than the next version of this one.
    """
    base = re.sub(r'[^A-Z0-9]+', '-', (name or '').upper()).strip('-')[:50]
    if not base:
        base = 'CHECKLIST'

    qs = checklist_model.objects.all()
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    taken = set(qs.values_list('code', flat=True))

    if base not in taken:
        return base
    n = 2
    while True:
        suffix    = f'-{n}'
        candidate = f'{base[:50 - len(suffix)]}{suffix}'
        if candidate not in taken:
            return candidate
        n += 1


class ChecklistHasAnswers(Exception):
    """Raised when checklist_delete_refusal() refuses a delete: a version or item that holds
    answers (G42), or a version that is not a draft (G42b). The name predates G42b."""


def checklist_answer_counts(target):
    """(answers, tasks) recorded against a Checklist version or one ChecklistItem.

    G42 — THE ONE PREDICATE EVERY DELETE PATH ASKS: the portal views, the Django admin
    (single, inline and bulk) and the model delete() guards. Anything non-zero means the
    row may not be deleted.

    Why deleting is refused rather than tolerated: ChecklistItemCompletion.item is
    SET_NULL, so a deleted version's answers survive with item=NULL and their R-8
    snapshot — but a null-item answer pins nothing (closeout 1a) and _checklist_context()
    reads item__in=items, so the task falls back to the active version and its answers
    vanish from the page. Archiving is the way to retire a version; it keeps the pin.

    ANY completion row counts, not only is_checked=True ones: an unanswered row still
    names the item it belongs to, and nulling it is the same orphaning.
    """
    if isinstance(target, Checklist):
        rows = ChecklistItemCompletion.objects.filter(item__checklist=target)
    else:
        rows = ChecklistItemCompletion.objects.filter(item=target)
    agg = rows.aggregate(answers=models.Count('pk'), tasks=models.Count('task', distinct=True))
    return agg['answers'], agg['tasks']


def checklist_delete_refusal(target):
    """The refusal message for deleting `target`, or None when it may be deleted.

    THE SINGLE REFUSAL POINT for every checklist delete path — the portal views, the
    Django admin (single, inline, bulk) and the model delete() guards all ask this and
    nothing else, so they cannot disagree. Two rules:

      G42b — only a DRAFT version may be deleted. An active version is live and an
             archived one is the record of what was asked; retiring is archiving.
             (An item's status rule is R-7's, enforced by _require_draft_template.)
      G42  — a version or item that holds any answer may never be deleted, draft or not.

    The answer count is always named when there is one, so a refused admin knows what
    the version is holding."""
    answers, tasks = checklist_answer_counts(target)
    held = (f"{answers} answer{'s' if answers != 1 else ''} on "
            f"{tasks} task{'s' if tasks != 1 else ''}")
    if isinstance(target, Checklist):
        label = f'"{target.name}" v{target.version_no}'
        if target.status != Checklist.DRAFT:
            holding = f' It holds {held}.' if answers else ''
            retire = (' Retire it by archiving instead.' if target.status == Checklist.ACTIVE
                      else ' It is already retired; archived versions are kept as the record.')
            return (f'{label} is {target.get_status_display().lower()} and cannot be '
                    f'deleted: only a draft can be.{holding}{retire}')
        if answers:
            return (f'{label} cannot be deleted: it holds {held}, and deleting it would '
                    f'hide them from those tasks.')
        return None
    if answers:
        return (f'Checklist item "{target.label[:40]}" cannot be deleted: it holds {held}, '
                f'and deleting it would hide them from those tasks.')
    return None


class Checklist(models.Model):
    """
    One numbered version of a reusable checklist, authored in portal-admin and surfaced
    on a task by linking it to one or more (task_name, project_type) pairs via
    ChecklistTaskLink. Its line items live in ChecklistItem; per-task completion state
    lives in ChecklistItemCompletion.

    R-7 — VERSIONED AND IMMUTABLE ONCE ACTIVE, exactly as TaskTemplate is. Editing an
    active checklist means creating version+1 as a draft, changing that, then calling
    activate(), which archives version N in the same transaction. `code` is the identity
    that survives across versions: when v2 rewords a label, `code` is what says it is
    still the same checklist. The shape, the constraint style and the immutability
    enforcement are deliberately identical to TaskTemplate's — two versioned template
    families in one codebase must not carry two different designs.

    `is_active` USED TO BE A COLUMN AND IS NOW A PROPERTY over `status` (migration 0070).
    Two stored columns answering "is this live" is exactly the drift this model existed
    to demonstrate; there is one answer now, and the property is a compatibility shim
    over it, not a second source of truth.

    ENFORCEMENT LIMIT, stated rather than implied: the R-7 guards are save()/delete()
    overrides on ChecklistItem. QuerySet.update(), QuerySet.delete() and the FK cascade
    from deleting a Checklist all operate in SQL and bypass them entirely — the same
    honest half-measure as TaskTemplate's and StatusTransition's.

    G42/G42b: only a draft that holds no answers can be deleted (delete() below). Same
    limit — QuerySet.delete() bypasses it, which is why ChecklistAdmin.delete_queryset()
    asks checklist_delete_refusal() itself rather than trusting this override.
    """

    DRAFT    = 'draft'
    ACTIVE   = 'active'
    ARCHIVED = 'archived'

    STATUS_CHOICES = [
        (DRAFT,    'Draft'),
        (ACTIVE,   'Active'),
        (ARCHIVED, 'Archived'),
    ]

    code           = models.CharField(max_length=50)   # Cross-version identity: v1 and v2 of one checklist share it
    name           = models.CharField(max_length=200)
    version_no     = models.PositiveIntegerField(default=1)
    status         = models.CharField(max_length=10, choices=STATUS_CHOICES, default=DRAFT)
    effective_from = models.DateField(null=True, blank=True)   # Stamped by activate()
    # PER-CHECKLIST, NEVER A GLOBAL SWITCH. Until now every checklist item on every task
    # demanded a photograph, because the first checklist built happened to be one where a
    # photograph was the evidence. Most are not: a commissioning sheet asking "insulation
    # resistance recorded?" is answered by a reading written in remarks, and forcing a
    # snapshot of a multimeter to record it was friction that produced junk photographs,
    # not evidence. Default True so every checklist that exists today — and every one
    # authored without thinking about it — keeps the stricter rule it already had.
    #
    # It is deliberately a property of the CHECKLIST and not of the item or the site: the
    # person who authors the questions is the person who knows whether answering them
    # means photographing something, and one answer per checklist is a decision they can
    # actually make. A per-item flag would be a decision nobody makes and everybody
    # inherits from whatever the previous line said.
    requires_photo = models.BooleanField(
        default=True,
        help_text='When on, an item on this checklist cannot be answered without a photo.',
    )
    created_by     = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='created_checklists',
    )
    created_at     = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name', '-version_no']
        constraints = [
            models.UniqueConstraint(
                fields=['code', 'version_no'],
                name='uniq_checklist_code_version',
            ),
            # At most ONE active version per checklist code. Partial (condition=) so any
            # number of draft and archived versions may coexist beside it — the history
            # is kept, the exclusivity is not weakened by keeping it. Same shape as
            # uniq_active_task_template_per_code.
            models.UniqueConstraint(
                fields=['code'],
                condition=models.Q(status='active'),   # literal: a nested Meta cannot see the outer class body's ACTIVE
                name='uniq_active_checklist_per_code',
            ),
        ]

    def __str__(self):
        return f"{self.name} v{self.version_no} ({self.status})"

    @property
    def is_active(self):
        """DEPRECATED SHIM over `status`, kept so existing callers keep reading one truth.

        There is no is_active column any more. Reads answer "is this the live version",
        which is what the column meant; writes map True → active and False → archived,
        because an inactive checklist was one that had been offered and withdrawn, not
        one that had never been published.
        """
        return self.status == self.ACTIVE

    @is_active.setter
    def is_active(self, value):
        self.status = self.ACTIVE if value else self.ARCHIVED

    @property
    def is_editable(self):
        """Content may be changed only while the version is a draft (R-7)."""
        return self.status == self.DRAFT

    @property
    def sections(self):
        """The section headings this checklist's items carry, in item order, de-duplicated.

        PRESENTATION ONLY — see ChecklistItem.section. An item with no section contributes
        '', which is the ungrouped bucket and is rendered without a heading. Read straight
        off the items so there is no second stored list of sections to fall out of step
        with the items that name them.
        """
        seen, out = set(), []
        for section in self.items.values_list('section', flat=True):
            if section not in seen:
                seen.add(section)
                out.append(section)
        return out

    def save(self, *args, **kwargs):
        # A checklist created through the admin screen carries only a name; derive the
        # family code from it. Never overwrites a code that was supplied — which is how
        # version 2 of a family stays in the family.
        if not self.code:
            self.code = derive_checklist_code(self.name, Checklist, exclude_pk=self.pk)
            update_fields = kwargs.get('update_fields')
            if update_fields is not None and 'code' not in update_fields:
                kwargs['update_fields'] = list(update_fields) + ['code']
        return super().save(*args, **kwargs)

    def activate(self):
        """Make this draft the active version, archiving the current active one.

        Both writes happen in ONE transaction, so there is no instant at which a
        checklist code has two active versions or none. Byte-for-byte the same body as
        TaskTemplate.activate() by intent, not by accident.
        """
        if self.status != self.DRAFT:
            raise TemplateVersionLocked(
                f"Only a draft version can be activated; {self} is '{self.status}'."
            )
        with transaction.atomic():
            # filter().update() rather than load-and-save: the archive and the
            # activation must not interleave with a concurrent activate() of a third
            # version, and the partial unique constraint is what adjudicates a race.
            Checklist.objects.filter(
                code=self.code, status=self.ACTIVE,
            ).exclude(pk=self.pk).update(status=self.ARCHIVED)

            self.status = self.ACTIVE
            if self.effective_from is None:
                self.effective_from = timezone.now().date()
            self.save(update_fields=['status', 'effective_from'])
        return self

    def delete(self, *args, **kwargs):
        # G42b: only a draft may be deleted — an active version is live, an archived one
        # is the record of what was asked, and retiring either is archiving. G42: not
        # even a draft, if it holds answers, because answered tasks are pinned to it
        # (closeout 1a) and deleting it would null their items and hide the answers.
        # Both rules come from checklist_delete_refusal(). The items' own delete() is
        # never reached here (the cascade runs in SQL), so this checks the whole version.
        #
        # Check-then-delete is not atomic, but since G42b the window is nearly closed: a
        # draft is never served to a task, so the completion view cannot answer it
        # mid-delete. Anything else that slips in still meets Django's DEFERRABLE
        # INITIALLY DEFERRED Postgres FK, so one commit fails rather than orphaning it.
        refusal = checklist_delete_refusal(self)
        if refusal:
            raise ChecklistHasAnswers(refusal)
        return super().delete(*args, **kwargs)


class ChecklistItem(models.Model):
    """
    One line item belonging to a Checklist. `order` is ascending within the checklist and
    is swapped by the admin up/down actions (no drag library). Deleting the parent
    Checklist cascades to its items — but an item's completions are NO LONGER destroyed
    with it: ChecklistItemCompletion.item is SET_NULL and the answered text lives on the
    completion as a snapshot. Since G42 neither an item nor a version that holds any
    completion can be deleted at all, so in practice nothing is nulled.

    R-7: content is editable only while the parent checklist is a draft. That covers
    adding a line as well as rewording or removing one — adding a question to a live
    checklist retroactively makes every site that already completed it incomplete.
    """

    checklist = models.ForeignKey(Checklist, on_delete=models.CASCADE, related_name='items')
    label     = models.TextField()
    order     = models.PositiveIntegerField(default=0)  # Ascending within checklist; swapped by move up/down
    # PURELY PRESENTATIONAL, AND EXPLICITLY NOT PART OF R-8's SNAPSHOT.
    #
    # A real commissioning checklist is forty lines under six headings — "Earthing",
    # "AC side", "DC side" — and reading it as one undifferentiated list of forty is the
    # thing the paper version never asked anyone to do. This is that heading, and nothing
    # more: it groups rows on screen, and blank means the item is ungrouped.
    #
    # R-8 snapshots the LABEL, because the label is the question that was answered and a
    # recorded "Yes" must keep pointing at the wording it answered. A section heading is
    # not part of any question. Nothing reads it to decide what a completion means, no
    # completion stores a copy of it, and renaming one therefore RE-GROUPS HISTORY: a
    # completion recorded under "AC side" will display under "AC/DC" the moment a new
    # draft version renames the heading. That is stated rather than defended — regrouping
    # a display is not rewriting an answer, which is the only thing R-8 exists to stop.
    #
    # It is content of a checklist version all the same, so ChecklistItem.save()'s R-7
    # draft guard covers it exactly as it covers the label: a live checklist's headings
    # are as frozen as its questions, and changing them means a new version.
    section   = models.CharField(max_length=120, blank=True, default='')

    class Meta:
        ordering = ['order', 'pk']  # pk tiebreak keeps ordering stable when two items share an order

    def __str__(self):
        return f"Checklist {self.checklist_id} — {self.label[:40]}"

    def save(self, *args, **kwargs):
        # R-7: content of an active or archived checklist is immutable.
        _require_draft_template(self.checklist, f"checklist item '{self.label[:40]}'")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        # R-7: content of an active or archived checklist is immutable.
        _require_draft_template(self.checklist, f"checklist item '{self.label[:40]}'")
        # G42: even on a draft, an item that holds answers is refused — nulling their
        # item hides them from their tasks. Drafts are never served to a task, so this
        # only bites on rows written behind the completion view's back.
        refusal = checklist_delete_refusal(self)
        if refusal:
            raise ChecklistHasAnswers(refusal)
        return super().delete(*args, **kwargs)


class ChecklistTaskLink(models.Model):
    """
    Assigns a Checklist to a task — not to a concrete Task row, so every task instance
    that came from the same template task shows the checklist. Deleting the Checklist
    cascades away its links.

    KEYED BY TEMPLATE TASK SINCE 2.4, NOT BY NAME. `template_task` is the key; task_name
    and project_type are kept beside it and stay populated, but they are no longer what a
    lookup matches on. The string key was wrong in two directions at once:

      - Rewording a template task's label silently detached its checklist. The label is
        content and moves with a template version (R-7); the checklist assignment is not
        content and must not move with it.
      - The picker that authored these strings offered Residential names only, so no OPEX
        link could be created at all — the string match had nothing to match against.

    WHY THE FK POINTS AT A CONCRETE ROW BUT LOOKUPS GO THROUGH `code`. A new template
    version writes FRESH TaskTemplateTask rows with fresh pks, so a pk is stable only
    within one version; `code` is what one task is called across all of them. The FK
    records WHICH ROW AUTHORED THE LINK (provenance, and the thing the admin picks), and
    every read joins on template_task__code — see `_checklist_for_task()`. A link
    authored against v1 therefore keeps resolving after v2 goes live, which a bare pk
    match would not.

    UNIQUENESS, TWO CONSTRAINTS AND NEITHER IS REDUNDANT. unique_together
    (task_name, project_type) is kept exactly as it was, because the string columns are
    still populated and still describe one assignment per task. The partial constraint on
    template_task states the same rule on the new key, and is partial because the column
    is nullable: rows that could not be resolved to a template task (see the 2.4 backfill)
    must be allowed to coexist rather than collapse into one. Cross-version duplicates
    — two links whose different labels share one `code` — are refused at the
    admin-view layer, which is the only layer that can name the other checklist.
    """

    checklist     = models.ForeignKey(Checklist, on_delete=models.CASCADE, related_name='task_links')
    # THE KEY. Nullable because the backfill cannot invent a template task for a link
    # whose name predates the current template, and SET_NULL because retiring a template
    # version must never cascade a checklist assignment away — same reasoning, and the
    # same on_delete, as Task.template_task.
    template_task = models.ForeignKey(
        'TaskTemplateTask',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='checklist_links',
    )
    # Kept and kept in sync, no longer the source of truth. Populated from template_task
    # by save() below whenever one is set, so anything still reading these strings —
    # the admin list, the fallback in `_checklist_for_task()` — reads the same answer
    # the FK gives.
    task_name     = models.CharField(max_length=200)
    project_type  = models.CharField(max_length=20, choices=Project.PROJECT_TYPE_CHOICES)

    class Meta:
        unique_together = ('task_name', 'project_type')
        ordering        = ['project_type', 'task_name']
        constraints = [
            models.UniqueConstraint(
                fields=['template_task'],
                condition=models.Q(template_task__isnull=False),
                name='uniq_checklist_task_link_template_task',
            ),
        ]

    def save(self, *args, **kwargs):
        # The strings are a PROJECTION of the FK, not a parallel record. Deriving them
        # here rather than at each call site means the portal-admin screen, the Django
        # admin and any future writer all produce the same pair, and a link can never
        # name one task through its FK and a different one through its columns.
        #
        # Only ever writes when a template_task is set: a link with none (the backfill's
        # unmatched rows) keeps the strings it was created with, because they are then
        # the only record of what it points at.
        if self.template_task_id is not None:
            tt = self.template_task
            self.task_name    = tt.label
            self.project_type = tt.phase.template.project_type
            if 'update_fields' in kwargs and kwargs['update_fields'] is not None:
                kwargs['update_fields'] = set(kwargs['update_fields']) | {
                    'task_name', 'project_type'}
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.task_name} [{self.project_type}] → checklist {self.checklist_id}"


class ChecklistItemCompletion(models.Model):
    """
    Per-task completion state for one ChecklistItem. Keyed by (item, task) so the same
    checklist item, shown on two different tasks, is completed independently. Reuses the
    same three-field Supabase convention as the rest of the app.

    THE PHOTO RULE IS NOW THE CHECKLIST'S TO SET, NOT THIS MODEL'S TO ASSUME. It used to
    read: a completion requires BOTH a tick and a photo, is_checked only ever set True
    together with the three photo_* fields. That held while every checklist wanted a
    photograph. It is now `Checklist.requires_photo`: on a checklist that requires one,
    the old sentence is still exactly true and the pinned tests still assert it; on one
    that does not, a completion may carry no photo at all. The enforcement lives in the
    completion view, which is the only writer — the same honest half-measure as R-7's.

    IS_CHECKED MEANS "ANSWERED", AND HAS ALWAYS MEANT THAT. It was named for a checkbox
    when Yes was the only possible answer, so ticking it and answering Yes were the same
    keystroke. `answer` splits the two apart: is_checked=True now says a response was
    recorded, and `answer` says which of the three it was. Every row that existed before
    this split was a tick, a tick meant Yes, and migration 0081 writes exactly that —
    no existing completion changes meaning and none is dropped. Everything that counts
    completions (the badge, the "already answered" idempotent return, the R-8 read path)
    goes on reading is_checked and is unaffected by which answer was given.

    R-8 — IT STORES THE TEXT IT WAS ANSWERING. `item_text_snapshot` is written from the
    item's label at the instant the item is checked, and every read path renders the
    snapshot rather than item.label. Without it, rewording a checklist line silently
    rewrote history: forty sites completed in March displayed April's wording, and a
    "Yes" recorded against the old question appeared to answer the new one.

    THE FK IS SET_NULL, NOT CASCADE. Deleting a checklist item must never delete the
    record of answering it — the tick, the photo, who checked it and when. The FK is
    kept for provenance; the snapshot is the record. A completion whose item is null is
    an answer to a question that no longer exists, and it is still evidence.
    """

    YES = 'yes'
    NO  = 'no'
    NA  = 'na'

    ANSWER_CHOICES = [
        (YES, 'Yes'),
        (NO,  'No'),
        (NA,  'Not Applicable'),
    ]

    item       = models.ForeignKey(
        ChecklistItem, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='completions',
    )
    task       = models.ForeignKey(Task, on_delete=models.CASCADE, related_name='checklist_completions')
    is_checked = models.BooleanField(default=False)

    # WHICH of the three answers was recorded. Blank ('') on a row that has not been
    # answered yet — a get_or_create that has not reached its save, or a row created
    # directly in a test — which is why this is a blank-able CharField and not a
    # three-valued enum with no null state. is_checked stays the "was it answered at all"
    # flag; this is the answer itself.
    #
    # NO IS NOT A FAILURE TO ANSWER. The old model could only record agreement: an
    # engineer standing in front of a thing that was not right had no way to say so
    # except by leaving the line blank, which is indistinguishable from not having
    # reached it. That silence is what this field ends.
    answer  = models.CharField(max_length=3, choices=ANSWER_CHOICES, blank=True, default='')

    # Free text beside the answer. MANDATORY WHEN THE ANSWER IS NO, and the constraint
    # below is what says so — a "No" with no reason recorded is the same dead end as the
    # blank line it replaced, one step further along. Optional for Yes and Not
    # Applicable, where it carries readings, serial numbers and caveats.
    remarks = models.TextField(blank=True, default='')

    # WITNESS CAPTURE, AND WHAT IT IS NOT.
    #
    # Commissioning is witnessed: the client's representative, the DISCOM inspector, the
    # EPC's own QA stand at the panel while the line is answered. checked_by/checked_at
    # record ONE authenticated person — the logged-in completer — and there is exactly
    # one of them, so until now the other people in the room left no trace at all.
    #
    # This field is where their names go, and it is AN ASSERTION BY THE COMPLETER, NOT A
    # SIGNATURE. Nobody named here logged in, typed anything, or was asked to confirm any
    # of it; the completer typed their names, and the system has verified nothing beyond
    # who was logged in. It is worth recording — a name to ask "were you there?" is
    # better than no name — and it is worth never mistaking for the countersigned
    # document a real witnessed test certificate is. The completion template says this in
    # those words, to the person typing the names, because a comment here is read by the
    # wrong audience: the risk is not that a developer misreads the column, it is that
    # somebody downstream treats its contents as a signature it never was.
    witness_names = models.TextField(
        blank=True, default='',
        help_text='Names asserted by the completer. Not verified signatures.',
    )

    # The item's label as it stood when this item was checked (R-8). Blank only on a row
    # that has never been checked, and on pre-0069 rows the backfill could not reach.
    item_text_snapshot = models.TextField(blank=True, default='')

    # Supabase storage — same three-field convention as PaymentRequest / TaskAttachment.
    # One photo per completion; blank until the item is checked.
    photo_file_name     = models.CharField(max_length=255, blank=True, default='')   # Original filename
    photo_url           = models.URLField(max_length=1000, blank=True, default='')   # Public Supabase URL for browser access
    photo_supabase_path = models.CharField(max_length=500, blank=True, default='')   # Supabase path for purge commands
    thumb_path          = models.CharField(max_length=500, blank=True, default='')   # STOR-P2a: 320 px JPEG thumbnail of the photo, drawn in the row only; '' = none, draw the original

    checked_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='checked_checklist_items',
    )
    checked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['pk']
        constraints = [
            # Was unique_together ('item', 'task'). Now PARTIAL, because `item` is
            # nullable: both Postgres and SQLite treat NULLs as distinct in a unique
            # index, so the plain form would silently degrade to "orphans are
            # unconstrained". That degraded behaviour is the one we want — two orphaned
            # completions on one task were two genuinely different items and both must
            # survive — but leaning on per-backend NULL semantics to express a business
            # rule is the implicit-rule class this module has been removing. Live rows
            # keep exactly the old guarantee: one completion per (item, task).
            models.UniqueConstraint(
                fields=['item', 'task'],
                condition=models.Q(item__isnull=False),
                name='uniq_checklist_completion_item_task',
            ),
            # A "No" MUST carry its reason, and the database is what says so rather than
            # the view alone. Every other rule on this model that mattered — one live
            # completion per (item, task) — is a constraint, and the reason is the same
            # one: the view is one writer today, and a shell, a data migration or a
            # future second screen is a writer nobody remembers to teach. Stated as
            # "not (answer=no and remarks blank)" so it says nothing at all about Yes,
            # Not Applicable, or the unanswered '' state, all three of which are free to
            # carry a remark or not.
            models.CheckConstraint(
                condition=~models.Q(answer='no', remarks=''),   # literal: Meta cannot see the class body's NO
                name='checklist_completion_no_requires_remarks',
            ),
        ]

    def __str__(self):
        state = self.get_answer_display() if self.answer else (
            'checked' if self.is_checked else 'pending')
        return f"Task {self.task_id} / item {self.item_id} — {state}"


# ===========================================================================
# OPEX Design Module — Part 1: data model only
#
# Scope note (deliberate): these models RECORD state. They contain no transition
# logic — no save() override advances a status, no signal fires, no state machine
# is enforced here. The rules that move an assignment through the statuses below
# arrive in Part 2 onward. A model that silently changes its own status is much
# harder to debug than one that does not.
#
# OPEX ONLY. Residential design work continues to run on its six design Task rows
# with PM-owned approval, entirely untouched by anything in this section. The two
# approval models genuinely differ and are deliberately not unified.
#
# Three fields carry "required when <condition>" rules. Two of them depend only on
# values in their OWN row and are enforced as DB CheckConstraints below:
#   • DesignAttempt.qc_remarks       — required when qc_verdict = 'failed'
#   • ArkaSubmission.rejection_reason — required when verdict  = 'rejected'
# The third, DueDateCommitment.change_reason ("required when this is not the first
# commitment"), depends on SIBLING ROWS — a CHECK constraint cannot see them — so it
# stays a view-layer rule and is deliberately NOT constrained here.
#
# Both constraints test for the empty string only. The fields are NOT NULL with
# default='', so there is no null case to cover, but a whitespace-only value would
# still pass; rejecting that belongs with the form validation in a later part.
# ===========================================================================

# DesignAssignment.status values. Module-level so views, forms and tests in later
# parts import one list instead of copying string literals.
DESIGN_AWAITING_SURVEY     = 'awaiting_survey'
DESIGN_SURVEY_RETURNED     = 'survey_returned'
DESIGN_AWAITING_ALLOCATION = 'awaiting_allocation'
DESIGN_ALLOCATED           = 'allocated'
DESIGN_DUE_DATE_PROPOSED   = 'due_date_proposed'
DESIGN_IN_DESIGN           = 'in_design'
DESIGN_ARKA_SUBMITTED      = 'arka_submitted'
DESIGN_ARKA_REJECTED       = 'arka_rejected'
DESIGN_ARTIFACTS_UPLOADED  = 'artifacts_uploaded'
DESIGN_IN_QC               = 'in_qc'
DESIGN_QC_FAILED           = 'qc_failed'
DESIGN_RELEASED            = 'released'

# PART 9 — the two waiting rooms between the gates. Design QC has passed the artifact
# and the Design Head has not yet ruled on it. They are separate statuses rather than a
# flag on the existing ones because the BOTTLENECK IS DIFFERENT: `arka_submitted` means
# the QC reviewer owes a verdict, `awaiting_head_arka` means the Head does, and a
# dashboard that cannot tell them apart cannot say who is holding the tender up.
#
# W-1 (21 Nov 2026): `awaiting_head_arka` IS A LEGACY VALUE NOTHING WRITES. The Head's
# separate Arka approval was removed (ruling 1); QC's approval moves the site on. It stays
# in the choices, with no migration, so pre-W-1 ledger rows and any site still parked here
# stay readable. Design QC moves such a site on (design_arka_approve's legacy branch).
DESIGN_AWAITING_HEAD_ARKA  = 'awaiting_head_arka'
DESIGN_AWAITING_HEAD_QC    = 'awaiting_head_qc'

# PROMPT 3.1a — THE PM APPROVAL WAITING ROOM. Both review
# gates have passed and the design has left the designer; it waits on the site's PM.
# It went into the choices, with every list that reads the ladder taught to handle it,
# BEFORE any code path wrote it. Since prompt 3.1b-2c design_head_qc_pass() and
# design_head_return_to_pm() write it, and tests_design_pm_gate_live (a) pins that writer
# set by parse.
DESIGN_AWAITING_PM_APPROVAL = 'awaiting_pm_approval'

# THE PM REJECTED THE PACKAGE. Both review gates passed,
# the PM refused it, and it is back with the Design Head, who decides whether it returns to
# the PM or to the designer. A status of its own rather than `awaiting_head_qc`, because the
# current attempt already carries head_verdict='passed' and design_head_qc_fail() would
# overwrite that verdict — destroying the record the second gate exists to keep. The
# transitions out of it are prompt 3.1b-2b's; design_pm_reject() writes it since 3.1b-2c,
# and tests_design_pm_gate_live (a) pins that writer set by parse.
#
# THE SPELLING IS SHARED BY THREE COLUMNS — this status, DesignAttempt.opened_reason
# (ATTEMPT_REASON_PM_REJECTED) and StatusTransition.reason_code (REASON_DESIGN_PM_REJECTED).
# They are different facts about one event. Search by CONSTANT NAME, never by the literal.
DESIGN_PM_REJECTED = 'pm_rejected'

# Order below is the LINEAR workflow order, corrected in Part 2. The Design Head
# receives the survey when a tender starts, uploads it, and only then allocates the
# site — so allocation follows survey upload rather than preceding it:
#
#   awaiting_survey -> awaiting_allocation -> allocated -> due_date_proposed -> in_design
#
# `survey_returned` is NOT part of that line any more. It is repurposed as an
# off-sequence DESIGN HOLD FLAG: the assigned designer puts the site on hold over an
# inadequate survey, which stops their clock and surfaces to the Head. It is listed
# last for that reason. (A designer cannot "return" a survey to the Head who both
# supplied it and approves the work — there is no independent party to return it to.)
#
# PART 8 NAMING. The user-facing name is "Design Hold"; it was "Blocked" until Part 8.
# The STORED VALUE is `survey_returned` and always has been — there has never been a
# stored string `blocked` to rename, so the Part 8 rename is label-only and carries no
# risk to existing rows. The model fields (`survey_returned_at`, `survey_returned_by`,
# `survey_return_reason`) keep their names deliberately: renaming them is a schema
# change with no user-visible benefit. The mismatch is recorded in
# DESIGN_MODULE_DEFERRED.md so the next reader is not surprised by it.
#
# Values are UNCHANGED — this is ordering and labelling only, so the migration is an
# AlterField on choices with no data operation.
DESIGN_ASSIGNMENT_STATUS_CHOICES = [
    (DESIGN_AWAITING_SURVEY,     'Awaiting survey'),
    (DESIGN_AWAITING_ALLOCATION, 'Awaiting allocation'),
    (DESIGN_ALLOCATED,           'Allocated'),
    (DESIGN_DUE_DATE_PROPOSED,   'Due date proposed'),
    (DESIGN_IN_DESIGN,           'In design'),
    (DESIGN_ARKA_SUBMITTED,      'Arka submitted'),
    (DESIGN_AWAITING_HEAD_ARKA,  'Arka — awaiting Design Head'),
    (DESIGN_ARKA_REJECTED,       'Arka rejected'),
    (DESIGN_ARTIFACTS_UPLOADED,  'Artifacts uploaded'),
    (DESIGN_IN_QC,               'In QC'),
    (DESIGN_AWAITING_HEAD_QC,    'QC passed — awaiting Design Head'),
    (DESIGN_QC_FAILED,           'QC failed'),
    # BEFORE `awaiting_pm_approval`, not after it, although
    # it follows it in time: `awaiting_pm_approval` must stay immediately before `released`
    # (3.1a's ordering test pins that).
    (DESIGN_PM_REJECTED,         'PM rejected — awaiting Design Head'),
    # PROMPT 3.1a — immediately before `released`.
    (DESIGN_AWAITING_PM_APPROVAL, 'Awaiting PM approval'),
    (DESIGN_RELEASED,            'Released'),
    (DESIGN_SURVEY_RETURNED,     'Design Hold — survey inadequate'),
]


# ---------------------------------------------------------------------------
# "PENDING AT" — WHO IS HOLDING THIS SITE UP, DERIVED AND NEVER STORED.
#
# A display-only answer for the Design Head's site list. It is computed at render time
# from rows that screen has already fetched; nothing here is persisted, no column backs
# it, and no writer maintains it. If the answer is ever wanted in a query, the right move
# is a new annotation on the ledger, not a denormalised column fed from this.
#
# IT LIVES HERE, BESIDE DESIGN_ASSIGNMENT_STATUS_CHOICES, ON PURPOSE. The dict below must
# cover every member of that list, and a status added ten lines above this comment with no
# entry here is a row the screen cannot describe. Keeping the two adjacent means the
# omission is visible in the same screenful; tests_design_pending_at.py iterates the
# choices list and fails on any status that has no mapping, so the omission is also loud.
#
# ALWAYS ADDRESS THESE BY CONSTANT, NEVER BY LITERAL. The labels are the only strings in
# this block that are safe to read as text — they are what the badge shows.
# ---------------------------------------------------------------------------

PENDING_AT_SURVEY         = 'Survey'
PENDING_AT_DESIGN_HEAD    = 'Design Head'
PENDING_AT_DESIGNER       = 'Designer'
PENDING_AT_QC             = 'QC'
# NULL qc_assigned_to IS THE OPEN POOL, NOT AN UNASSIGNED SITE — see the field's own
# comment on DesignAssignment. The two are genuinely different states of the world: one
# person owes this verdict, or any is_design_qc holder may pick it up. A single "QC" label
# for both would tell the Head a site is somebody's when it is nobody's in particular,
# which is exactly the question this column exists to answer.
PENDING_AT_QC_POOL        = 'QC (pool)'
PENDING_AT_PM             = 'PM'
PENDING_AT_ON_HOLD        = 'On hold'
PENDING_AT_SCM            = 'With SCM'
# A PENDING CHANGE REQUEST OUTRANKS THE STATUS, AND THAT IS THE POINT. Part 4.6 made a
# raised request inert — no attempt, no status change — so the assignment still reads
# `in_qc` or `released` or anything else while both review gates are suspended underneath
# it and the Head owes a triage verdict. Without this label the column would name a
# reviewer who is, in fact, blocked.
PENDING_AT_CHANGE_REQUEST = 'Design Head (change request)'
# SESSION B2b — the same reasoning for an SCM request still WITH THE PM (`with_pm`). SCM
# raises only on a released site and the raise writes no status, so without this the
# column read "With SCM" while the site's PM owed the forward-or-reject.
PENDING_AT_CHANGE_REQUEST_WITH_PM = 'PM (change request)'

#: Statuses where a Design QC reviewer owes the verdict. `arka_submitted` is NOT a member
#: and cannot be: it is the one status whose bottleneck depends on a row rather than on
#: itself — see design_pending_at().
DESIGN_QC_STAGE_STATUSES = frozenset({DESIGN_ARTIFACTS_UPLOADED, DESIGN_IN_QC})

#: Every status in DESIGN_ASSIGNMENT_STATUS_CHOICES, mapped to the party that owes the
#: next move. Members of DESIGN_QC_STAGE_STATUSES hold the ASSIGNED label; the pool
#: variant is substituted by design_pending_at(), which is the only place that knows
#: whether a reviewer was named.
DESIGN_PENDING_AT = {
    # The Design Head owns the survey, but "Survey" is the honest answer rather than his
    # name: a site can sit here because the client has not sent one, which is not a
    # queue he can clear by acting.
    DESIGN_AWAITING_SURVEY:      PENDING_AT_SURVEY,
    DESIGN_AWAITING_ALLOCATION:  PENDING_AT_DESIGN_HEAD,
    DESIGN_ALLOCATED:            PENDING_AT_DESIGNER,
    DESIGN_DUE_DATE_PROPOSED:    PENDING_AT_DESIGN_HEAD,
    DESIGN_IN_DESIGN:            PENDING_AT_DESIGNER,
    # Resolved by design_pending_at() against the current Arka's QC verdict (W-1; it was
    # the head_verdict until the Head's separate Arka approval was removed). This entry
    # is the UNAPPROVED reading — Design QC still owes a verdict — and is what the
    # function falls back to when no Arka row was supplied.
    DESIGN_ARKA_SUBMITTED:       PENDING_AT_QC,
    DESIGN_AWAITING_HEAD_ARKA:   PENDING_AT_QC,     # W-3: legacy; Design QC moves it on (W-1)
    DESIGN_ARKA_REJECTED:        PENDING_AT_DESIGNER,
    DESIGN_ARTIFACTS_UPLOADED:   PENDING_AT_QC,
    DESIGN_IN_QC:                PENDING_AT_QC,
    DESIGN_AWAITING_HEAD_QC:     PENDING_AT_DESIGN_HEAD,
    # NO COMMITTED ROW CAN CARRY THIS. Session C dropped the write — design_qc_fail()
    # opens attempt N+1 in the same atomic block, so `qc_failed` was overwritten before
    # anything could observe it. It is mapped anyway because it is still a legal member of
    # DESIGN_ASSIGNMENT_STATUS_CHOICES, and a mapping that covers the list is worth more
    # than one that covers only the reachable part of it. The designer is the right answer
    # if a row ever does carry it: a failed package goes back to be redone.
    DESIGN_QC_FAILED:            PENDING_AT_DESIGNER,
    # The Head decides whether a PM-rejected package returns to the PM or to the designer.
    DESIGN_PM_REJECTED:          PENDING_AT_DESIGN_HEAD,
    DESIGN_AWAITING_PM_APPROVAL: PENDING_AT_PM,
    DESIGN_RELEASED:             PENDING_AT_SCM,
    DESIGN_SURVEY_RETURNED:      PENDING_AT_ON_HOLD,
}


def design_pending_at(assignment, current_arka=None, change_request_pending=False,
                      change_request_with_pm=False):
    """The party that owes the next move on `assignment`, as a short label for display.

    PURE. It reads only what it is handed and issues no query of its own — it is called
    once per row on a list screen, so a single lazy attribute here would be an N+1 by
    construction. Everything it needs must be prefetched by the caller:

        assignment.qc_assigned_to   select_related on the view's queryset
        current_arka                the current attempt's is_current ArkaSubmission,
                                    or None — see design_head_sites() for the nested
                                    Prefetch that batches it
        change_request_pending      whether that attempt carries a DesignChangeRequest
                                    with verdict='pending'
        change_request_with_pm      whether it carries one with verdict='with_pm'
                                    (session B2b). Checked straight after the pending
                                    rule, with the same precedence over the status; the
                                    partial unique constraint means the two never
                                    coexist on one attempt.

    `assignment` may be None. A site with no DesignAssignment row is awaiting its survey,
    which is what the site list's own fallback badge already says.

    THREE RULES, IN THIS ORDER, AND THE ORDER IS THE MEANING:

    1. A PENDING CHANGE REQUEST WINS AGAINST EVERY STATUS, INCLUDING `released`. Part 4.6
       made a raised request inert: it writes no status and opens no attempt, so the
       assignment carries on reading whatever it read before while both gates are
       suspended and the Design Head owes a triage verdict. Any status-first answer here
       would name a reviewer who cannot act.

    2. `arka_submitted` MEANS TWO OPPOSITE THINGS and is settled by the Arka's QC
       verdict, not by the status (W-1; it was the head_verdict until the Head's separate
       Arka approval was removed). The classification already exists — this delegates
       to design_metrics._classify() rather than restating it, so the site list and the
       tender dashboard cannot drift apart on the same site. A QC-approved Arka at this
       status means the Arka's gate is done and the designer owes CAD and BOQ; anything
       else means Design QC still owes the Arka verdict.

       Imported inside the function because design_metrics imports this module; at module
       scope it would be a cycle. Same pattern as record_transition above.

    3. WHERE DESIGN QC OWES THE VERDICT, WHO owes it depends on qc_assigned_to, and null
       is the open pool rather than a gap — see PENDING_AT_QC_POOL.

    Everything else is the dict lookup, which covers the whole choices list.
    """
    if assignment is None:
        return PENDING_AT_SURVEY

    if change_request_pending:
        return PENDING_AT_CHANGE_REQUEST
    if change_request_with_pm:
        return PENDING_AT_CHANGE_REQUEST_WITH_PM

    status = assignment.status

    qc_stage = status in DESIGN_QC_STAGE_STATUSES
    if status == DESIGN_ARKA_SUBMITTED:
        from .design_metrics import _classify
        if _classify(assignment, current_arka) == 'arka_approved':
            return PENDING_AT_DESIGNER
        qc_stage = True

    if qc_stage:
        return (PENDING_AT_QC if assignment.qc_assigned_to_id
                else PENDING_AT_QC_POOL)

    return DESIGN_PENDING_AT.get(status, PENDING_AT_DESIGN_HEAD)


# "The designer's work on this attempt is done" — the Head has passed it, whether or not
# it has been released yet.
#
# WHY A SET AND NOT `== DESIGN_RELEASED`. Five guards — design_due_date_propose,
# design_due_date_change, design_mark_blocked, and the can_request_extension and
# can_mark_blocked flags — were equality tests against `released`, which is right only
# while `released` is the sole status after the last review. With the PM gate in front of
# it, an equality test lets a designer put a Head-passed design on Design Hold, and the
# Head's replacement survey then clears it through _status_after_unblock() straight back
# to `in_design` with no attempt and no change request. That is the reopen route closed in
# PHASE_2_PREFLIGHT_AUDIT §6.1, returning by a second door. Test membership instead. Since
# the D13 prompt those five read the two sets below, not this one. Both are DERIVED from it
# (each is this set plus more), so a status added here reaches all five guards; read
# directly, this set answers the metrics' question — which sites count as finished.
DESIGN_WORK_FINISHED_STATUSES = frozenset({DESIGN_AWAITING_PM_APPROVAL, DESIGN_RELEASED})

# "HAS THE DESIGNER'S DUE-DATE CLOCK STOPPED?" — the statuses where the answer is YES.
#
# Read by the DATE controls: design_due_date_propose, design_due_date_change, and the two
# screen flags that show them (my_sites' can_request_extension, head_sites' clock_stopped).
#
# THE DATE CONTROLS CLOSE EXACTLY WHERE THE CLOCK STOPS, which is why this set is narrower
# than the one below. design_metrics.is_overdue() keeps counting `artifacts_uploaded`,
# `in_qc` and `awaiting_head_qc` against the agreed date, so a package under review is still
# on the clock. Closing the date controls there would leave a site going overdue against a
# date nobody could move until a reviewer acted. tests_design_hold_refusal pins the half of
# this that can be pinned: every member here is excluded from is_overdue().
#
# Split out of DESIGN_NOT_WITH_DESIGNER_STATUSES by the D13 prompt, 13 Sep 2026, with the
# membership that set had then — the finished set plus `pm_rejected` (R-5: two questions,
# two names, even where the members once agreed).
DESIGN_CLOCK_STOPPED_STATUSES = frozenset(DESIGN_WORK_FINISHED_STATUSES | {DESIGN_PM_REJECTED})

# "DOES THE DESIGNER HOLD THIS SITE?" — the statuses where the answer is NO.
#
# Read by the HOLD controls: design_mark_blocked, can_mark_blocked, and my_sites'
# not_with_designer flag. A DIFFERENT QUESTION FROM DESIGN_WORK_FINISHED_STATUSES (R-5), which
# answers a METRICS question — which sites count in a denominator.
#
# The clock-stopped set above, plus the three review statuses: `artifacts_uploaded`, `in_qc`,
# `awaiting_head_qc`. The package is handed in and under review; the designer is not
# designing it, so there is no design work for a Design Hold to pause.
#
# THE REVIEW STATUSES WERE ADDED BY THE D13 PROMPT, 13 Sep 2026 (EXECUTION_MODULE_DEFERRED.md
# §D13). A hold placed at any of them was cleared by _status_after_unblock() back to
# `in_design` on the SAME attempt — no new attempt, no change request, the package out of the
# QC queue with its BOQ still design-locked. The hold is now refused there, and the refusal
# names the route that does the job honestly: the reviewer fails the package with
# "Survey data inadequate or incorrect", which opens attempt N+1 counted as an input problem.
#
# `arka_submitted` AND `awaiting_head_arka` ARE DELIBERATELY NOT MEMBERS. The same clear reaches
# them and orphans a pending Arka verdict (§D18), but the designer IS still working there — the
# card offers Upload CAD and Enter BOQ — so a hold is a real workflow and a refusal is the
# wrong instrument. Their fix belongs on the clear side. D13 closes three of those five doors.
DESIGN_NOT_WITH_DESIGNER_STATUSES = frozenset(DESIGN_CLOCK_STOPPED_STATUSES | {
    DESIGN_ARTIFACTS_UPLOADED, DESIGN_IN_QC, DESIGN_AWAITING_HEAD_QC,
})

# B-5a (Zuber Q1, 23 Nov 2026) — a site's BOQ COUNTS in a design BOQ group's totals from
# the moment the designer hands the package in until it is released. BOQ.status cannot
# decide this (it is 'Draft' on every OPEX BOQ), so the design status does.
#
# Every other status is "Not counted yet", and that is what makes a failed-back BOQ drop
# out by itself: a QC fail, a Head fail and an accepted change request all reopen the
# site through _open_next_attempt() at `in_design` or `arka_submitted`, and a PM
# rejection parks it at `pm_rejected` (kept out deliberately, Zuber Q-C). Read through
# design_boq_group_views.design_boq_counts(), never by a second copy of this set.
DESIGN_BOQ_COUNTED_STATUSES = frozenset({
    DESIGN_ARTIFACTS_UPLOADED, DESIGN_IN_QC, DESIGN_AWAITING_HEAD_QC,
    DESIGN_AWAITING_PM_APPROVAL, DESIGN_RELEASED,
})

# DesignAttempt.opened_reason. The two rework loops are counted SEPARATELY and
# deliberately not collapsed into one field: a QC failure is the design failing
# review, a PM change request is the requirement changing underneath it. Rework
# rates for the two mean different things and must stay distinguishable.
ATTEMPT_REASON_INITIAL           = 'initial'
ATTEMPT_REASON_QC_FAILED         = 'qc_failed'
ATTEMPT_REASON_PM_CHANGE_REQUEST = 'pm_change_request'
# The third loop, live since prompt 3.1b-2c, 13 Sep 2026: the Design Head sends a PM-rejected
# package back to the designer. Whose fault it was is the Head's classification, stored on
# the attempt that was rejected (pm_rejection_category) — the same one-row-earlier rule the
# QC-failure loop follows. NOT a change request: a rejection is "the PM never accepted this",
# a change request is "accepted, then changed".
ATTEMPT_REASON_PM_REJECTED       = 'pm_rejected'

DESIGN_ATTEMPT_REASON_CHOICES = [
    (ATTEMPT_REASON_INITIAL,           'Initial'),
    (ATTEMPT_REASON_QC_FAILED,         'QC failed'),
    # Label only (session B1, 25 Sep 2026): SCM raises change requests too, so the label
    # no longer names the PM. The stored value stays `pm_change_request`.
    (ATTEMPT_REASON_PM_CHANGE_REQUEST, 'Change request'),
    (ATTEMPT_REASON_PM_REJECTED,       'PM rejected'),
]

QC_PENDING = 'pending'
QC_PASSED  = 'passed'
QC_FAILED  = 'failed'

QC_VERDICT_CHOICES = [
    (QC_PENDING, 'Pending'),
    (QC_PASSED,  'Passed'),
    (QC_FAILED,  'Failed'),
]

ARKA_PENDING  = 'pending'
ARKA_APPROVED = 'approved'
ARKA_REJECTED = 'rejected'

ARKA_VERDICT_CHOICES = [
    (ARKA_PENDING,  'Pending'),
    (ARKA_APPROVED, 'Approved'),
    (ARKA_REJECTED, 'Rejected'),
]

# W-5 — who made a REVIEWER REVISION of an Arka version or a design file. Blank on every
# row the designer made, which is every row before W-5. The labels are what the screens
# print in "Revised by <name> (QC)" — the role a reviewer acted in, not a job title.
REVIEWER_ROLE_QC   = 'qc'
REVIEWER_ROLE_HEAD = 'head'

REVIEWER_ROLE_CHOICES = [
    (REVIEWER_ROLE_QC,   'QC'),
    (REVIEWER_ROLE_HEAD, 'Head'),
]


def _revision_person(profile):
    """A UserProfile's display name for the W-5 revision labels, or a placeholder when the
    link was cleared (SET_NULL on a departed user)."""
    if profile is None:
        return 'someone no longer on the system'
    return profile.user.get_full_name() or profile.user.username

# ===========================================================================
# PART 9 — DESIGN ERROR CATEGORIES
# ===========================================================================
# ONE category per rejection or failure, at BOTH gates, and it is MANDATORY. Multi-select
# was considered and rejected: a rejection tagged with four categories cannot be counted
# under any of them, so a multi-select field produces a report nobody can act on. Free
# text stays available ALONGSIDE the category, not instead of it — the category is what
# is countable, the text is what is readable.
#
# THE GROUP IS THE POINT, not the category. Three groups, and the split decides whether a
# rework loop is charged to the designer:
#
#   A  Designer execution   the design was wrong          -> COUNTS as designer rework
#   B  Input problem        the survey was wrong          -> does NOT count
#   C  Brief change         the requirement moved         -> does NOT count
#
# Charging a designer for rework caused by a bad survey or a changed brief is the exact
# unfairness the Part 5 comment about `pm_change_request` already warns against; this
# extends the same principle to failures that arrive through the QC gate rather than
# through a PM change request.
#
# Group membership lives HERE and is read through error_category_group(). Do not hardcode
# a group's members anywhere else — a category added to the wrong tuple in a second copy
# would silently move rework between the designer's column and the input-quality column,
# and nothing would fail.

# ── Group A — designer execution ──────────────────────────────────────────
ERR_LAYOUT               = 'layout_error'
ERR_SHADING              = 'shading'
ERR_CAPACITY             = 'capacity_error'
ERR_STRUCTURAL_CONSTRAINT = 'structural_constraint'
ERR_ACCESS_SETBACK       = 'access_setback'
ERR_STRUCTURAL_DESIGN    = 'structural_design'
ERR_ELECTRICAL_DESIGN    = 'electrical_design'
ERR_EARTHING_LIGHTNING   = 'earthing_lightning'
ERR_DRAWING_INCOMPLETE   = 'drawing_incomplete'
ERR_STANDARDS            = 'standards'
ERR_BOQ_QUANTITY         = 'boq_quantity'
ERR_BOQ_SPECIFICATION    = 'boq_specification'

# ── Group B — input problem ───────────────────────────────────────────────
ERR_SURVEY_INADEQUATE    = 'survey_inadequate'
ERR_SITE_DIFFERS         = 'site_differs'

# ── Group C — brief change ────────────────────────────────────────────────
ERR_REQUIREMENT_CHANGED  = 'requirement_changed'
ERR_SCOPE_REVISED        = 'scope_revised'

ERROR_GROUP_A = 'A'
ERROR_GROUP_B = 'B'
ERROR_GROUP_C = 'C'

#: category -> group. THE SINGLE SOURCE OF GROUP MEMBERSHIP.
_ERROR_CATEGORY_GROUPS = {
    ERR_LAYOUT:                ERROR_GROUP_A,
    ERR_SHADING:               ERROR_GROUP_A,
    ERR_CAPACITY:              ERROR_GROUP_A,
    ERR_STRUCTURAL_CONSTRAINT: ERROR_GROUP_A,
    ERR_ACCESS_SETBACK:        ERROR_GROUP_A,
    ERR_STRUCTURAL_DESIGN:     ERROR_GROUP_A,
    ERR_ELECTRICAL_DESIGN:     ERROR_GROUP_A,
    ERR_EARTHING_LIGHTNING:    ERROR_GROUP_A,
    ERR_DRAWING_INCOMPLETE:    ERROR_GROUP_A,
    ERR_STANDARDS:             ERROR_GROUP_A,
    ERR_BOQ_QUANTITY:          ERROR_GROUP_A,
    ERR_BOQ_SPECIFICATION:     ERROR_GROUP_A,
    ERR_SURVEY_INADEQUATE:     ERROR_GROUP_B,
    ERR_SITE_DIFFERS:          ERROR_GROUP_B,
    ERR_REQUIREMENT_CHANGED:   ERROR_GROUP_C,
    ERR_SCOPE_REVISED:         ERROR_GROUP_C,
}

# Rendered as one <select> at both gates. Grouped so the reviewer sees WHICH KIND of
# problem they are recording — the optgroup label is the accountability split, and a
# reviewer who can see it is far likelier to pick the honest category.
DESIGN_ERROR_CATEGORY_CHOICES = [
    ('Designer execution', [
        (ERR_LAYOUT,                'Layout error: module placement, row spacing, orientation'),
        (ERR_SHADING,               'Shading or obstruction not accounted for'),
        (ERR_CAPACITY,              'Capacity error: designed capacity wrong for available area'),
        (ERR_STRUCTURAL_CONSTRAINT, 'Roof or structural constraint violated'),
        (ERR_ACCESS_SETBACK,        'Access, walkway, or setback non-compliance'),
        (ERR_STRUCTURAL_DESIGN,     'Structural design error: foundation, mounting, wind load'),
        (ERR_ELECTRICAL_DESIGN,     'Electrical design error: string sizing, inverter matching, cable sizing'),
        (ERR_EARTHING_LIGHTNING,    'Earthing or lightning protection error'),
        (ERR_DRAWING_INCOMPLETE,    'Drawing incomplete: missing views, dimensions, annotations'),
        (ERR_STANDARDS,             'Standards non-compliance: MNRE, IS, DISCOM norms'),
        (ERR_BOQ_QUANTITY,          'BOQ quantity error'),
        (ERR_BOQ_SPECIFICATION,     'BOQ item or specification error'),
    ]),
    ('Input problem — not designer rework', [
        (ERR_SURVEY_INADEQUATE,     'Survey data inadequate or incorrect'),
        (ERR_SITE_DIFFERS,          'Site conditions differ from survey'),
    ]),
    ('Brief change — not designer rework', [
        (ERR_REQUIREMENT_CHANGED,   'Client or PM requirement changed'),
        (ERR_SCOPE_REVISED,         'Scope or capacity revised after design started'),
    ]),
]

#: Flat {value: label}, for rendering a stored category outside a form.
DESIGN_ERROR_CATEGORY_LABELS = {
    value: label
    for _group_label, entries in DESIGN_ERROR_CATEGORY_CHOICES
    for value, label in entries
}

#: Every valid category value. Used by the views to validate a posted category.
DESIGN_ERROR_CATEGORIES = tuple(DESIGN_ERROR_CATEGORY_LABELS)


def error_category_group(category):
    """Return 'A', 'B' or 'C' for an error category, or None if it has none.

    THE ONLY PLACE GROUP MEMBERSHIP IS DECIDED. Every consumer — the rework multiplier,
    the dashboards, any future quality report — asks this function rather than testing
    membership of its own tuple. Adding a category therefore means one edit, in
    _ERROR_CATEGORY_GROUPS above, and every consumer is correct immediately.

    Returns None for '' (the blank default on every non-rejected row) and for any value
    not in the map, so callers can treat "no category recorded" and "unrecognised
    category" identically — neither is a designer error, and neither should silently be
    counted as one.
    """
    if not category:
        return None
    return _ERROR_CATEGORY_GROUPS.get(category)


def category_counts_as_designer_rework(category):
    """True only for Group A. The one predicate the rework multiplier is built on.

    Group B (bad input) and Group C (moved brief) are NOT the designer's error, so an
    attempt opened by one of them is excluded from the designer's multiplier and counted
    under input quality instead — settled decision 8.
    """
    return error_category_group(category) == ERROR_GROUP_A


# ===========================================================================
# WHAT A FAILURE ACTUALLY SENDS BACK (Part 9.1)
# ===========================================================================
# Part 4 reset EVERYTHING on a failed attempt: the designer resubmitted the Arka,
# re-uploaded the CAD and re-marked the BOQ, and both gates re-approved an Arka nobody
# had disputed. That was the only safe answer while the system had no idea WHAT had
# failed — a BOQ typo and a wrong roof layout were indistinguishable.
#
# Part 9 records the cause, so "redo everything" stopped being the only option. A failure
# now names the three artifacts independently, and whatever is not named CARRIES FORWARD
# into the next attempt with its approvals intact.
#
# THE REVIEWER DECIDES, NOT THIS TABLE. The map below only pre-ticks the boxes on the
# fail form; the reviewer can tick or untick any of them before submitting, and the view
# stores what they actually chose. That is deliberate: the reviewer is the only person who
# knows whether a `layout_error` is fixable in CAD alone or needs the whole layout redone,
# and no fixed mapping can answer that. Treat these as sensible starting points, never as
# a rule.

REDO_ARKA = 'arka'
REDO_CAD  = 'cad'
REDO_BOQ  = 'boq'

DESIGN_REDO_CHOICES = (REDO_ARKA, REDO_CAD, REDO_BOQ)

#: Which boxes start ticked, per error category. See the note above — DEFAULTS ONLY.
DEFAULT_REDO_BY_CATEGORY = {
    # BOQ-scoped: the layout and the drawings were fine.
    ERR_BOQ_QUANTITY:          frozenset({REDO_BOQ}),
    ERR_BOQ_SPECIFICATION:     frozenset({REDO_BOQ}),

    # Drawing-scoped: the design is right, its expression on the sheet is not.
    ERR_DRAWING_INCOMPLETE:    frozenset({REDO_CAD}),

    # Engineering inside an accepted layout — the Arka stands, the detail does not.
    ERR_STRUCTURAL_DESIGN:     frozenset({REDO_CAD, REDO_BOQ}),
    ERR_ELECTRICAL_DESIGN:     frozenset({REDO_CAD, REDO_BOQ}),
    ERR_EARTHING_LIGHTNING:    frozenset({REDO_CAD, REDO_BOQ}),
    ERR_STANDARDS:             frozenset({REDO_CAD, REDO_BOQ}),

    # The LAYOUT itself is wrong, so the Arka goes first and everything follows it.
    ERR_LAYOUT:                frozenset(DESIGN_REDO_CHOICES),
    ERR_SHADING:               frozenset(DESIGN_REDO_CHOICES),
    ERR_CAPACITY:              frozenset(DESIGN_REDO_CHOICES),
    ERR_STRUCTURAL_CONSTRAINT: frozenset(DESIGN_REDO_CHOICES),
    ERR_ACCESS_SETBACK:        frozenset(DESIGN_REDO_CHOICES),

    # Group B and C — the inputs or the brief moved, so nothing that was drawn against
    # them can be assumed to still hold.
    ERR_SURVEY_INADEQUATE:     frozenset(DESIGN_REDO_CHOICES),
    ERR_SITE_DIFFERS:          frozenset(DESIGN_REDO_CHOICES),
    ERR_REQUIREMENT_CHANGED:   frozenset(DESIGN_REDO_CHOICES),
    ERR_SCOPE_REVISED:         frozenset(DESIGN_REDO_CHOICES),
}


def default_redo_for_category(category):
    """Which artifacts a failure of `category` suggests redoing, as a sorted list.

    Falls back to ALL THREE for an unrecognised or blank category, which is the safe
    direction: a reviewer who sees too much ticked unticks a box, whereas one who sees too
    little may not notice something is missing until QC fails again.
    """
    return sorted(DEFAULT_REDO_BY_CATEGORY.get(category, frozenset(DESIGN_REDO_CHOICES)))

DESIGN_FILE_CAD_ZIP   = 'cad_zip'
DESIGN_FILE_BOQ_EXCEL = 'boq_excel'
DESIGN_FILE_BOQ_PDF   = 'boq_pdf'

# LEGACY, Part 8. CAD used to be uploaded as two separate files. It is now ONE zip
# holding both, so nothing new is ever written with these two kinds. They stay in the
# choices — and MUST stay — because rows already carry them: removing a value that
# exists in the table makes get_kind_display() fall back to the raw string and makes
# those rows fail full_clean(). They are not migrated and not deleted; the designer
# can no longer create them, and the QC screen still lists and downloads them.
DESIGN_FILE_CAD_PDF   = 'cad_pdf'
DESIGN_FILE_CAD_DWG   = 'cad_dwg'

DESIGN_FILE_KIND_CHOICES = [
    (DESIGN_FILE_CAD_ZIP,   'CAD (zip)'),
    (DESIGN_FILE_BOQ_EXCEL, 'BOQ (Excel)'),
    (DESIGN_FILE_BOQ_PDF,   'BOQ (PDF)'),
    (DESIGN_FILE_CAD_PDF,   'CAD (PDF) — legacy'),
    (DESIGN_FILE_CAD_DWG,   'CAD (DWG) — legacy'),
]

#: Kinds that are no longer offered for upload but must remain readable.
DESIGN_FILE_LEGACY_KINDS = (DESIGN_FILE_CAD_PDF, DESIGN_FILE_CAD_DWG)

#: Every kind that counts as a CAD artifact, current or legacy. Read paths (listing,
#: download, history) use this; the progression rule deliberately does NOT — see
#: design_views._maybe_advance_to_artifacts_uploaded.
DESIGN_FILE_CAD_KINDS = (DESIGN_FILE_CAD_ZIP,) + DESIGN_FILE_LEGACY_KINDS


class DesignAssignment(models.Model):
    """One per OPEX site — the container for all design work on that site.

    OneToOne to Project rather than a new site entity: Program is the tender parent,
    Project is the site, and this hangs off the existing site row.

    SURVEY IS A FILE ONLY (settled decision 6): bucket + path, no structured fields.
    Structured survey data arrives when the survey module is built. The designer can
    return a survey as inadequate (survey_returned_*), which stops their clock — the
    clock arithmetic itself belongs to a later part.

    FILES STORE BUCKET AND PATH, NOT URLS (settled decision 8). Nothing here builds a
    URL; the signed-URL helper is Part 2. This deliberately differs from the older
    ProjectDocument / DesignSubmission three-field convention, which stores a
    long-lived public file_url.
    """

    project = models.OneToOneField(
        Project, on_delete=models.CASCADE, related_name='design_assignment',
    )

    # ── Survey (file only) ──────────────────────────────────────────────────
    survey_file_bucket = models.CharField(max_length=100, blank=True, default='')
    survey_file_path   = models.CharField(max_length=500, blank=True, default='')
    survey_uploaded_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='uploaded_design_surveys',
    )
    survey_uploaded_at = models.DateTimeField(null=True, blank=True)
    # Designer returns an inadequate survey; reason is free text.
    survey_returned_at   = models.DateTimeField(null=True, blank=True)
    survey_returned_by   = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='returned_design_surveys',
    )
    survey_return_reason = models.TextField(blank=True, default='')

    # ── Survey (folder link — parallel to the file above) ───────────────────
    # An EXTERNAL link to the site's survey folder, not a storage location, so it is a
    # URL by nature and is not subject to settled decision 8 (which governs stored
    # FILES). Same reasoning as ArkaSubmission.arka_link.
    #
    # blank=True, default='' rather than null=True: one falsy state, so the predicate
    # below stays a plain truthiness test matching survey_file_path's.
    survey_folder_url    = models.URLField(max_length=1000, blank=True, default='')
    survey_link_added_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='linked_design_surveys',
    )
    survey_link_added_at = models.DateTimeField(null=True, blank=True)

    @property
    def has_survey_file(self):
        """True when a survey FILE is stored for this site.

        This answers 'is there a file' — it drives the download link, the
        Upload/Replace button label, the replace-lock and the download 404 guard.
        It is NOT the allocation gate. See survey_ready.
        """
        return bool(self.survey_file_path)

    @property
    def has_survey_link(self):
        """True when a survey folder LINK is recorded for this site."""
        return bool(self.survey_folder_url)

    @property
    def survey_ready(self):
        """True when this site's survey precondition for ALLOCATION is satisfied.

        This is the single allocation gate. EITHER route satisfies it — an uploaded
        survey file or a recorded survey folder link — and the two may coexist on the
        same site. There is no mutual exclusion and no ordering between them.

        Keeping this separate from has_survey_file is what lets the two questions
        diverge: 'is there a file' still drives the download link, the Upload/Replace
        button label, the replace-lock and the 404 guard, none of which a link may
        satisfy.

        This property does NOT carry the Design Hold or reallocation-stage rules.
        Those remain separate checks at their existing call sites; do not fold them
        in here.
        """
        return self.has_survey_file or self.has_survey_link

    # ── Allocation ──────────────────────────────────────────────────────────
    assigned_to = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='design_assignments',
    )
    assigned_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='made_design_assignments',
    )
    assigned_at = models.DateTimeField(null=True, blank=True)

    # ── Gate-1 QC allocation (Session B) ────────────────────────────────────
    # Which Design QC reviewer owns the FIRST gate on this site. Mirrors the designer
    # triple above field for field, because it answers the same shape of question about
    # a different job.
    #
    # NULL MEANS OPEN POOL, AND IT IS THE DELIBERATE DEFAULT — not a missing value and
    # not a row waiting to be backfilled. With the field null, gate 1 behaves exactly as
    # it did before this existed: any is_design_qc holder who is not this site's designer
    # may record the verdict. Setting it narrows that to one person. The whole point of
    # the null branch is that no existing row needed touching and no site could be
    # stranded by the deploy, so nothing here should ever be made non-null or given a
    # CHECK — see permissions.user_can_qc_gate_design(), which is where the null is read.
    #
    # It does NOT relax the two rules that already bar people from gate 1. The site's own
    # designer is still refused even if named here (assignment-time validation refuses it
    # too, in design_views._resolve_qc_reviewer), and settled decision 2 still bars
    # whoever recorded the other gate's verdict on the artifact.
    qc_assigned_to = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='qc_design_assignments',
    )
    qc_assigned_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='made_qc_design_assignments',
    )
    qc_assigned_at = models.DateTimeField(null=True, blank=True)

    # 0 until the first attempt is opened; mirrors the highest DesignAttempt.attempt_number.
    # Maintained by the transition logic in a later part, NOT by this model.
    current_attempt_number = models.PositiveIntegerField(default=0)

    status = models.CharField(
        max_length=30, choices=DESIGN_ASSIGNMENT_STATUS_CHOICES,
        default=DESIGN_AWAITING_SURVEY,
    )

    # ── Release ─────────────────────────────────────────────────────────────
    released_at = models.DateTimeField(null=True, blank=True)
    released_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='released_design_assignments',
    )

    # ── PM approval (prompt 3.1a) ───────────────────────────────────────────
    # design_pm_approve() is the only product writer of both fields, in the same write as
    # `released`. Read-only in
    # the admin for the reason DesignAssignmentAdmin gives: an approval stamp typed into a
    # form is an approval nobody made.
    pm_approved_at = models.DateTimeField(null=True, blank=True)
    pm_approved_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='pm_approved_design_assignments',
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Design — {self.project.project_id} ({self.status})"


class DueDateCommitment(models.Model):
    """A two-sided due-date handshake (settled decision 5): the designer proposes,
    the Design Head approves.

    Approved dates are NEVER edited in place. A change creates a NEW commitment row
    carrying its own change_reason, and the previous row is flipped to
    is_current=False. The number of revisions is therefore derivable by counting rows
    (count - 1), with no stored revision counter that can drift.

    A row whose approved_by / approved_at are still null is a proposal awaiting approval.
    """

    assignment = models.ForeignKey(
        DesignAssignment, on_delete=models.CASCADE, related_name='due_date_commitments',
    )
    proposed_date = models.DateField()
    proposed_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='proposed_due_dates',
    )
    proposed_at = models.DateTimeField(auto_now_add=True)

    approved_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='approved_due_dates',
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    # Required when this is NOT the first commitment for the assignment — see the
    # conditional-requirement note at the top of this section.
    change_reason = models.TextField(blank=True, default='')

    is_current = models.BooleanField(default=True)

    class Meta:
        ordering = ['-proposed_at']
        constraints = [
            # Exactly one live commitment per assignment. Partial (condition=) so any
            # number of superseded rows may coexist with is_current=False.
            models.UniqueConstraint(
                fields=['assignment'],
                condition=models.Q(is_current=True),
                name='uniq_current_due_date_per_assignment',
            ),
        ]

    def __str__(self):
        state = 'approved' if self.approved_at else 'proposed'
        return f"Due {self.proposed_date} ({state}) — assignment {self.assignment_id}"


class DesignAttempt(models.Model):
    """One pass at designing the site. A failed QC or a PM change request closes the
    current attempt and opens a new one, with opened_reason recording WHICH of the two
    loops caused it (settled decision 3).

    qc_started_at opens the PM change request window — before QC starts there is
    nothing settled to raise a change against.

    PART 9 — WHICH FIELD IS WHICH GATE. READ THIS BEFORE TOUCHING EITHER.

        qc_verdict / qc_remarks / qc_reviewed_by / qc_reviewed_at
            THE DESIGN QC GATE — the FIRST reviewer. These fields are unchanged in name
            and in type; only their meaning is narrowed, from "the review" to "the first
            review". Renaming them was rejected: it is a schema churn with no user-visible
            benefit that would also invalidate the migration-0049 CHECK constraint, which
            continues to guard exactly the right thing (a QC failure must carry remarks).

        head_verdict / head_remarks / head_reviewed_by / head_reviewed_at
            THE DESIGN HEAD GATE — the SECOND reviewer, added by Part 9.

    THE GATES ARE SERIAL, NOT PARALLEL. `head_verdict` cannot leave 'pending' while
    `qc_verdict` is still 'pending'; the Head reviews what QC has already passed, or he
    reviews nothing. A QC FAILURE ENDS THE ATTEMPT — the Head never sees it — so a row
    with qc_verdict='failed' keeps head_verdict='pending' forever, exactly as a row closed
    by a PM change request keeps qc_verdict='pending' forever. In both cases 'pending'
    means NOT JUDGED, never "judged and undecided".

    head_started_at is stamped when the package reaches the Head's queue (QC passed), and
    is the Head-side counterpart of qc_started_at. It does NOT open a second change
    request window; qc_started_at remains the only thing that does.
    """

    assignment = models.ForeignKey(
        DesignAssignment, on_delete=models.CASCADE, related_name='attempts',
    )
    attempt_number = models.PositiveIntegerField()
    opened_reason = models.CharField(
        max_length=20, choices=DESIGN_ATTEMPT_REASON_CHOICES,
        default=ATTEMPT_REASON_INITIAL,
    )
    opened_at = models.DateTimeField(auto_now_add=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    # ── GATE 1: Design QC ───────────────────────────────────────────────────
    qc_verdict = models.CharField(
        max_length=10, choices=QC_VERDICT_CHOICES, default=QC_PENDING,
    )
    # Required when qc_verdict is 'failed' — see the conditional-requirement note above.
    qc_remarks = models.TextField(blank=True, default='')
    qc_reviewed_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='qc_reviewed_attempts',
    )
    qc_reviewed_at = models.DateTimeField(null=True, blank=True)
    # Opens the PM change request window.
    qc_started_at = models.DateTimeField(null=True, blank=True)
    # Required when qc_verdict is 'failed' (Part 9). Enforced in the view rather than by a
    # CHECK constraint — see the note on head_failure_category below.
    qc_failure_category = models.CharField(
        max_length=30, choices=DESIGN_ERROR_CATEGORY_CHOICES, blank=True, default='',
    )

    # ── GATE 2: Design Head ─────────────────────────────────────────────────
    head_verdict = models.CharField(
        max_length=10, choices=QC_VERDICT_CHOICES, default=QC_PENDING,
    )
    # Required when head_verdict is 'failed' — CHECK constraint below, mirroring 0049.
    head_remarks = models.TextField(blank=True, default='')
    head_reviewed_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='head_reviewed_attempts',
    )
    head_reviewed_at = models.DateTimeField(null=True, blank=True)
    # Stamped when Design QC passes and the package enters the Head's queue. The Head-side
    # counterpart of qc_started_at; it opens NO change request window of its own.
    head_started_at = models.DateTimeField(null=True, blank=True)
    # CATEGORY IS NOT CHECK-CONSTRAINED, deliberately, and this is the one asymmetry with
    # the remarks fields. A CHECK can only read its own row's columns, which is enough for
    # "failed implies remarks non-empty" — but a category must ALSO be one of a known set,
    # and encoding sixteen literals into a database constraint means a migration every
    # time the list changes. The list will change; the requirement will not. So the view
    # enforces both halves (present AND valid) and the column stays a plain CharField.
    head_failure_category = models.CharField(
        max_length=30, choices=DESIGN_ERROR_CATEGORY_CHOICES, blank=True, default='',
    )

    # ── Overturn signal (Part 9, settled decision 6) ─────────────────────────
    # STORED AT WRITE TIME, not derived. Set True when the Head's outcome differs from
    # Design QC's on this attempt — QC passed and the Head failed, or QC failed and the
    # Head passed (unreachable today, since a QC failure closes the attempt, but the
    # field does not assume that).
    #
    # WHY STORED RATHER THAN A PROPERTY: the requirement is that it be COUNTABLE per QC
    # reviewer and per tender. A Python property cannot be aggregated in a queryset, so
    # every consumer would have to reconstruct the pair comparison in its own Q object —
    # which is the same "hardcoded in a second place" failure the category group helper
    # exists to prevent. One boolean column answers it in one term:
    #
    #   DesignAttempt.objects.filter(head_overturned_qc=True).values('qc_reviewed_by')
    #   ...filter(assignment__project__program=tender, head_overturned_qc=True).count()
    head_overturned_qc = models.BooleanField(default=False)

    # ── The Design Head's classification of a PM rejection ──────────────────
    # WRITTEN ONLY BY design_head_send_back(), on the send-back-to-designer
    # path. Written on the attempt the PM rejected, which already carries head_verdict=
    # 'passed' and keeps it: that is why these are separate columns and not
    # head_failure_category / head_remarks. design_analytics._failure_rows() reads the head
    # field without looking at the verdict, so a PM-caught error stored there would be
    # reported as one the Head caught.
    #
    # The category decides whose rework the next attempt is, exactly as a QC-failure
    # category does (classify_attempt_causes): Group A charges the designer, B and C do not.
    # The PM's own remark is on the StatusTransition row; these are the Head's words to the
    # designer. Same choices and width as head_failure_category.
    pm_rejection_category = models.CharField(
        max_length=30, choices=DESIGN_ERROR_CATEGORY_CHOICES, blank=True, default='',
    )
    # Required when a category is recorded — CHECK constraint below.
    pm_rejection_remarks = models.TextField(blank=True, default='')

    # ── BOQ ─────────────────────────────────────────────────────────────────
    # The design workflow RECORDS that a BOQ was submitted; it does not duplicate BOQ
    # data (settled decision 7). The BOQ / BOQItem / BOQItemMaster models are used
    # as-is and are not touched by this module.
    boq_submitted_at = models.DateTimeField(null=True, blank=True)
    boq_submitted_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='boq_submitted_attempts',
    )
    # A note the DESIGNER writes for the reviewer, captured at the moment the BOQ is
    # marked complete and read-only from then on — the design lock closes the entry
    # screen and this closes with it.
    #
    # FOR THE BOQ, THE ATTEMPT IS THE VERSION. There is no per-submission BOQ row the
    # way there is for an Arka or a CAD, so one remark per attempt is the whole history:
    # a rework loop opens a new attempt and the designer writes a fresh one. It is
    # deliberately NOT carried forward by _carry_forward_artifacts() — what carries
    # there is the completion stamp, and a note written about an already-judged
    # submission does not describe the new attempt.
    #
    # DELIBERATELY UNCONSTRAINED, unlike its two neighbours above. `qc_remarks` and
    # `head_remarks` are reviewer-written and conditionally REQUIRED, and each carries a
    # matching CHECK in Meta. This one is written by the submitter and is required in no
    # state, so there is no condition to key a constraint off. Named `boq_remarks`
    # rather than `remarks` precisely so it does not read as a third reviewer field.
    boq_remarks = models.TextField(blank=True, default='')

    # ── What the failing reviewer sent back (Part 9.1) ───────────────────────
    # The artifacts the reviewer ticked on the fail form, as a sorted JSON list of
    # DESIGN_REDO_CHOICES values. Recorded on the attempt that FAILED, and it describes
    # what the NEXT attempt must redo; anything absent was carried forward.
    #
    # STORED RATHER THAN RE-DERIVED FROM THE CATEGORY, because the reviewer can override
    # the category's suggestion and their choice is the fact that matters. Re-deriving it
    # from DEFAULT_REDO_BY_CATEGORY later would silently rewrite history the first time
    # somebody edited that map.
    #
    # Empty list on every attempt that was not failed, and on every pre-Part-9.1 row —
    # which reads as "no scoped rework was recorded", not "nothing had to be redone".
    redo_required = models.JSONField(default=list, blank=True)

    class Meta:
        ordering        = ['assignment', 'attempt_number']
        unique_together = ('assignment', 'attempt_number')
        constraints = [
            # A failed QC must say why. Expressed as the VALID case: either the verdict
            # is not 'failed', or remarks are non-empty. Self-contained (reads only this
            # row's own columns), which is what makes it expressible as a CHECK.
            models.CheckConstraint(
                condition=~models.Q(qc_verdict=QC_FAILED) | ~models.Q(qc_remarks=''),
                name='qc_remarks_required_when_qc_failed',
            ),
            # PART 9 — the same rule at the Head gate. Identical shape to the one above,
            # deliberately: a failure with no remarks is not a review at either gate.
            models.CheckConstraint(
                condition=~models.Q(head_verdict=QC_FAILED) | ~models.Q(head_remarks=''),
                name='head_remarks_required_when_head_failed',
            ),
            # The same rule for the Head's classification of a PM rejection: a category
            # with no words is not a send-back the designer can act on. AN IMPLICATION,
            # "a category requires remarks", in the shape of the constraint above — there
            # the trigger is `head_verdict=failed`, here it is "a category is set", whose
            # negation is `pm_rejection_category=''`. Every row with no category passes on
            # the first term, which is every row that exists (R-1 pre-flight: 0 of 10).
            # The first draft wrote ~Q(category='') here, which rejects BOTH-BLANK rows and
            # would have failed the migration on every existing attempt.
            models.CheckConstraint(
                condition=models.Q(pm_rejection_category='') | ~models.Q(pm_rejection_remarks=''),
                name='pm_rejection_remarks_required_with_category',
            ),
        ]

    def __str__(self):
        return f"Attempt {self.attempt_number} — assignment {self.assignment_id} ({self.qc_verdict})"


class ArkaSubmission(models.Model):
    """One Arka design submitted for approval, versioned within an attempt.

    A rejected submission is superseded by a new version in the SAME attempt (a
    rejected Arka is not itself a rework loop); is_current points at the live version.

    PART 9 — WHICH FIELD IS WHICH GATE. READ THIS BEFORE TOUCHING EITHER.

        verdict / rejection_reason / reviewed_by / reviewed_at
            THE DESIGN QC GATE — the FIRST reviewer. Unchanged in name and type; the
            meaning narrows from "the review" to "the first review". Not renamed, for the
            same reason as on DesignAttempt: the migration-0049 CHECK constraint
            `rejection_reason_required_when_rejected` already guards exactly this field
            and continues to be correct.

        head_verdict / head_rejection_reason / head_reviewed_by / head_reviewed_at
            THE DESIGN HEAD GATE — the SECOND reviewer, added by Part 9.

    THE GATES ARE SERIAL. `head_verdict` cannot leave 'pending' while `verdict` is
    'pending'. A QC REJECTION ENDS THE VERSION — the Head never sees it — so a row with
    verdict='rejected' keeps head_verdict='pending' forever. 'pending' means NOT JUDGED.

    NEITHER VERDICT GATES AN ARTIFACT ANY MORE. This used to read "CAD and BOQ upload now
    gate on head_verdict='approved', not verdict='approved'", and named
    `design_views._require_approved_arka` as the enforcement point. That function no
    longer exists: it was RENAMED to `_require_current_arka()` and its four verdict
    branches deleted, so what it now enforces is that an Arka EXISTS — not that anyone has
    approved it. The BOQ calls neither, having no derivation from a layout to go stale.

    W-1 (21 Nov 2026): THE HEAD NO LONGER RULES ON THE ARKA SEPARATELY. QC's
    verdict='approved' is now what lets the attempt reach `artifacts_uploaded`
    (`design_views._approved_arka()`), and the Head rules on the Arka at the package gate,
    on DesignAttempt. So head_verdict stays 'pending' on every Arka submitted since W-1;
    the head_* columns keep the pre-W-1 history and are written by nothing.

    THE CONSEQUENCE, RECORDED HERE BECAUSE THIS IS THE MODEL IT FALLS ON: a DesignFile may
    now point at a version this row later supersedes. `derived_from_arka` is what makes
    that visible, and it is the only thing that does — nothing stands an artifact down
    when the Arka it names is rejected within the same attempt.
    """

    attempt = models.ForeignKey(
        DesignAttempt, on_delete=models.CASCADE, related_name='arka_submissions',
    )
    version     = models.PositiveIntegerField()
    capacity_kw = models.DecimalField(max_digits=10, decimal_places=2)
    # URLField(max_length=1000) matches the existing file_url / photo_url convention.
    # This is an external Arka link, not a storage location, so it is a URL by nature
    # and is not subject to settled decision 8 (which governs stored FILES).
    arka_link   = models.URLField(max_length=1000)

    submitted_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='arka_submissions',
    )
    submitted_at = models.DateTimeField(auto_now_add=True)

    # A note the DESIGNER writes when submitting, for whoever reviews it — context
    # a reviewer would otherwise have to ask for. Always optional.
    #
    # DELIBERATELY UNCONSTRAINED, unlike every other free-text field on this model.
    # `rejection_reason` and `head_rejection_reason` each carry a CHECK because they
    # are conditionally REQUIRED — a reviewer who rejects must say why. This one is
    # written by the submitter, is required in no state, and has no state to key a
    # constraint off. The absence of a CHECK here is the decision, not an oversight.
    remarks = models.TextField(blank=True, default='')

    # ── GATE 1: Design QC ───────────────────────────────────────────────────
    verdict = models.CharField(
        max_length=10, choices=ARKA_VERDICT_CHOICES, default=ARKA_PENDING,
    )
    # Required when verdict is 'rejected' — see the conditional-requirement note above.
    rejection_reason = models.TextField(blank=True, default='')
    reviewed_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='reviewed_arka_submissions',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    # Required when verdict is 'rejected' (Part 9). View-enforced, not CHECK-constrained —
    # see the note on DesignAttempt.head_failure_category.
    qc_failure_category = models.CharField(
        max_length=30, choices=DESIGN_ERROR_CATEGORY_CHOICES, blank=True, default='',
    )

    # ── GATE 2: Design Head ─────────────────────────────────────────────────
    head_verdict = models.CharField(
        max_length=10, choices=ARKA_VERDICT_CHOICES, default=ARKA_PENDING,
    )
    # Required when head_verdict is 'rejected' — CHECK constraint below, mirroring 0049.
    head_rejection_reason = models.TextField(blank=True, default='')
    head_reviewed_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='head_reviewed_arka_submissions',
    )
    head_reviewed_at = models.DateTimeField(null=True, blank=True)
    head_failure_category = models.CharField(
        max_length=30, choices=DESIGN_ERROR_CATEGORY_CHOICES, blank=True, default='',
    )

    # ── Overturn signal (Part 9, settled decision 6) ─────────────────────────
    # Stored at write time; see the long note on DesignAttempt.head_overturned_qc for why
    # this is a column rather than a property. True when the Head's outcome differs from
    # Design QC's on this Arka version — QC approved and the Head rejected, or the reverse.
    head_overturned_qc = models.BooleanField(default=False)

    # ── Carried forward (Part 9.1) ──────────────────────────────────────────
    # Set when this row was COPIED onto a new attempt because the failure that opened that
    # attempt did not name the Arka as needing rework. Points at the row it was copied
    # from, on the previous attempt.
    #
    # THE COPY CARRIES THE VERDICTS, AND THIS FIELD IS WHY THAT IS HONEST. Without it the
    # new attempt would show an Arka approved at both gates with no way to tell that
    # nobody reviewed it during THIS attempt — the audit trail would silently claim two
    # verdicts that were never recorded. Every surface that renders a verdict checks this
    # and says "carried forward from attempt N" instead.
    #
    # SET_NULL rather than PROTECT: a carried copy must never be able to block the
    # deletion of the attempt it came from.
    carried_forward_from = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='carried_forward_to',
    )

    is_current = models.BooleanField(default=True)

    # ── Reviewer revision (W-5) ─────────────────────────────────────────────
    # Set when Design QC or the Design Head put this version in during package review
    # instead of the designer (design_views.design_arka_revise). `submitted_by` is then the
    # REVIEWER, and these three say in what capacity, why, and whose design it was.
    #
    # THE QC APPROVAL IS COPIED FROM THE VERSION THIS ONE REPLACED (ruling, 22 Nov 2026,
    # option A) — `verdict`, `reviewed_by` and `reviewed_at` name the person who approved
    # the layout the reviewer then changed, exactly as a carried-forward copy keeps its
    # verdicts. `reviewer_role` is what keeps that honest: every screen that shows the
    # approval of a revised version says "QC approval by Y kept; revised by X" instead
    # (revision_approval_text below). Nobody is recorded as approving a layout they did not
    # see, and the Head's final-approval check (_own_arka_qc_conflict) still sees the person
    # who really gave the QC verdict.
    #
    # COUNTING (W-6): a revision is `reviewer_role != ''` AND `carried_forward_from IS NULL`.
    # A carried-forward copy keeps all three fields so its label stays true, so it must be
    # left out of any count or the same revision is counted once per attempt it rides.
    reviewer_role = models.CharField(  # '' = the designer's own version
        max_length=4, choices=REVIEWER_ROLE_CHOICES, blank=True, default='')
    revision_reason = models.TextField(blank=True, default='')  # required when reviewer_role is set (CHECK)
    # The designer the revision is charged against, frozen at revision time as
    # BOQCorrection.designer_at_correction is (BC-4), so a later reallocation does not move
    # it. SET_NULL: a departed designer must not block deleting anything.
    designer_at_revision = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='arka_revisions_as_designer',
    )

    class Meta:
        ordering        = ['attempt', 'version']
        unique_together = ('attempt', 'version')
        constraints = [
            # Exactly one live Arka version per attempt; superseded rows coexist freely.
            models.UniqueConstraint(
                fields=['attempt'],
                condition=models.Q(is_current=True),
                name='uniq_current_arka_per_attempt',
            ),
            # A rejected Arka must say why. Same shape as the QC constraint above:
            # expressed as the valid case, and self-contained to this row.
            models.CheckConstraint(
                condition=~models.Q(verdict=ARKA_REJECTED) | ~models.Q(rejection_reason=''),
                name='rejection_reason_required_when_rejected',
            ),
            # PART 9 — the same rule at the Head gate.
            models.CheckConstraint(
                condition=(~models.Q(head_verdict=ARKA_REJECTED)
                           | ~models.Q(head_rejection_reason='')),
                name='head_rejection_reason_required_when_head_rejected',
            ),
            # W-5 — a reviewer revision must say why. Same valid-case shape as the two
            # rules above; every pre-W-5 row has reviewer_role='' and so passes.
            models.CheckConstraint(
                condition=models.Q(reviewer_role='') | ~models.Q(revision_reason=''),
                name='arka_revision_reason_required',
            ),
        ]

    def __str__(self):
        return f"Arka v{self.version} — attempt {self.attempt_id} ({self.verdict})"

    @property
    def reviser_label(self):
        """'<name> (QC)' / '<name> (Head)' for a reviewer revision, '' for a designer's
        version. The one spelling of the reviser every W-5 line uses."""
        if not self.reviewer_role:
            return ''
        return f'{_revision_person(self.submitted_by)} ({self.get_reviewer_role_display()})'

    @property
    def revision_approval_text(self):
        """How the QC approval of a REVISED version is shown everywhere (ruling Q1, 22 Nov):
        'QC approval by <Y> kept; revised by <X> (<role>): <reason>'. '' for a designer's
        version, which keeps its plain "approved by" wording.

        One property so the chip, the review screens and the activity entry cannot word it
        differently — and so no screen can show only "approved by Y" on a version Y never
        saw.

        DW-2a (answer 2): A REVISION MADE AT ARKA REVIEW, BEFORE ANY VERDICT, keeps nothing —
        it carries the pending verdict and QC rules on the revised version itself. Three
        cases, told apart without a new field:
          * verdict pending                      -> 'Revised by X (role) before the QC
                                                     verdict: reason'
          * verdict given AFTER this version was
            submitted (reviewed_at >= submitted_at) -> 'Approved (or Rejected) by Design QC
                                                     (Y) after the revision; revised by ...'
          * otherwise (the approval was copied from the version it replaced, so it is older
            than this row)                       -> the W-5 'kept' wording above.
        Known limit: a carried-forward copy gets a fresh submitted_at, so a copy of a version
        approved after its revision reads as 'kept' on the next attempt — where the approval
        was indeed carried.
        """
        if not self.reviewer_role:
            return ''
        if self.verdict == ARKA_PENDING:
            return f'Revised by {self.reviser_label} before the QC verdict: {self.revision_reason}'
        if (self.reviewed_at is not None and self.submitted_at is not None
                and self.reviewed_at >= self.submitted_at):
            ruled = 'Rejected' if self.verdict == ARKA_REJECTED else 'Approved'
            return (f'{ruled} by Design QC ({_revision_person(self.reviewed_by)}) after the '
                    f'revision; revised by {self.reviser_label}: {self.revision_reason}')
        return (f'QC approval by {_revision_person(self.reviewed_by)} kept; revised by '
                f'{self.reviser_label}: {self.revision_reason}')


class DesignFile(models.Model):
    """A CAD or BOQ artifact uploaded against an attempt, versioned per kind.

    ARTIFACT PAIRING (settled decision 4): derived_from_arka is NOT NULL. Every CAD
    and BOQ artifact records which Arka version it was drawn against, so QC can never
    review a CAD produced from a superseded layout. PROTECT on that FK, so an Arka
    version that artifacts derive from cannot be deleted out from under them.

    BUCKET AND PATH, NOT URLS (settled decision 8). No URL is stored or constructed
    here; the signed-URL helper is Part 2.
    """

    attempt = models.ForeignKey(
        DesignAttempt, on_delete=models.CASCADE, related_name='design_files',
    )
    kind    = models.CharField(max_length=20, choices=DESIGN_FILE_KIND_CHOICES)
    version = models.PositiveIntegerField()

    bucket = models.CharField(max_length=100)
    path   = models.CharField(max_length=500)
    original_filename = models.CharField(max_length=255, blank=True, default='')
    size_bytes        = models.PositiveBigIntegerField(null=True, blank=True)
    content_type      = models.CharField(max_length=100, blank=True, default='')

    # ARCHIVE LISTING (Part 8). A zip hides what is inside it: without this the QC
    # reviewer downloads the file and only then finds out a sheet is missing. Read
    # from the zip CENTRAL DIRECTORY at upload — the archive is never extracted to
    # disk — and rendered on the artifacts panel so the contents are visible without
    # downloading anything.
    #
    #   [{"name": "01-layout.pdf", "size": 482113}, ...]
    #
    # `size` is the UNCOMPRESSED size of that entry. Empty list for every non-archive
    # kind and for every pre-existing cad_pdf/cad_dwg row, which reads correctly as
    # "this is not an archive" rather than "this archive is empty" — nothing else in
    # the codebase asks an empty listing to mean anything more than that.
    archive_listing = models.JSONField(default=list, blank=True)

    derived_from_arka = models.ForeignKey(
        ArkaSubmission, on_delete=models.PROTECT, related_name='derived_files',
    )

    uploaded_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='uploaded_design_files',
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)

    # A note the DESIGNER writes when uploading, for whoever reviews it. Always
    # optional. Per VERSION, not per attempt: re-uploading a kind creates a new row
    # with its own remark, and the superseded row keeps the remark it was uploaded
    # under — the two are never conflated.
    #
    # DELIBERATELY UNCONSTRAINED — see the matching note on ArkaSubmission.remarks.
    # The reviewer-written `*_reason` / `*_remarks` fields on this model's neighbours
    # are conditionally required and carry CHECKs; this one is required in no state.
    remarks = models.TextField(blank=True, default='')

    is_current = models.BooleanField(default=True)
    # Points at the DesignFile that replaced this one. SET_NULL so deleting the
    # replacement never cascades away the row it superseded.
    superseded_by = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='supersedes',
    )

    # ── Carried forward (Part 9.1) ──────────────────────────────────────────
    # Set when this row was COPIED onto a new attempt because the failure that opened that
    # attempt did not name CAD as needing rework. Points at the row it was copied from.
    #
    # THE COPY SHARES THE STORED OBJECT. `bucket` and `path` are copied verbatim, so the
    # designer does not re-upload a file that was never in question and no second copy of
    # a 25 MB archive is written. Both rows address the same object, which is safe because
    # nothing in this module ever deletes one.
    carried_forward_from = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='carried_forward_to',
    )

    # ── Reviewer revision (W-5) ─────────────────────────────────────────────
    # The same three fields as ArkaSubmission, with the same meaning: set when Design QC
    # or the Design Head uploaded this version during package review, and then
    # `uploaded_by` is the REVIEWER. Written by nothing until W-5b (the CAD revision);
    # added now so one migration carries both models and carry-forward copies them from
    # the start. W-6 counts `reviewer_role != ''` AND `carried_forward_from IS NULL`.
    reviewer_role = models.CharField(  # '' = the designer's own upload
        max_length=4, choices=REVIEWER_ROLE_CHOICES, blank=True, default='')
    revision_reason = models.TextField(blank=True, default='')  # required when reviewer_role is set (CHECK)
    designer_at_revision = models.ForeignKey(  # frozen at revision time, as BC-4
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='design_file_revisions_as_designer',
    )

    class Meta:
        ordering        = ['attempt', 'kind', 'version']
        unique_together = ('attempt', 'kind', 'version')
        constraints = [
            # W-5 — a reviewer revision must say why; every pre-W-5 row passes.
            models.CheckConstraint(
                condition=models.Q(reviewer_role='') | ~models.Q(revision_reason=''),
                name='design_file_revision_reason_required',
            ),
        ]

    def __str__(self):
        return f"{self.kind} v{self.version} — attempt {self.attempt_id}"

    @property
    def reviser_label(self):
        """'<name> (QC)' / '<name> (Head)' for a reviewer's CAD (W-5b), '' for a designer's
        upload. Mirrors ArkaSubmission.reviser_label; on a file the reviser is
        `uploaded_by`, which design_cad_revise sets to the reviewer."""
        if not self.reviewer_role:
            return ''
        return f'{_revision_person(self.uploaded_by)} ({self.get_reviewer_role_display()})'


# DR-1 — what happened to one `.pdf` entry of a CAD zip when its PDFs were extracted.
# Only `extracted` has a storage object; every other value records why there is none, so
# the entry is not attempted again. A storage outage is NOT one of these: it writes no row
# at all, so the next run retries it (see design_storage.extract_cad_pdfs).
CAD_PDF_EXTRACTED = 'extracted'
CAD_PDF_NOT_A_PDF = 'not_a_pdf'   # named .pdf, but the bytes do not start with %PDF-
CAD_PDF_ENCRYPTED = 'encrypted'   # the ZIP entry is password-protected; never opened
CAD_PDF_TOO_LARGE = 'too_large'   # over the 25 MB per-file design limit
CAD_PDF_FAILED    = 'failed'      # the entry itself is unreadable (corrupt, CRC error)

CAD_PDF_OUTCOME_CHOICES = [
    (CAD_PDF_EXTRACTED, 'Extracted'),
    (CAD_PDF_NOT_A_PDF, 'Not a PDF'),
    (CAD_PDF_ENCRYPTED, 'Encrypted'),
    (CAD_PDF_TOO_LARGE, 'Too large'),
    (CAD_PDF_FAILED,    'Failed'),
]


class DesignFilePdf(models.Model):
    """One `.pdf` entry of a CAD zip, extracted into its own private storage object (DR-1).

    A zip hides its drawings: the archive listing names them, but opening one means
    downloading the whole archive. Each PDF is extracted once, at upload or by the
    `extract_cad_pdfs` command, so a later screen can sign a link to one drawing.

    ATTACHED TO THE ORIGINAL ZIP, NEVER TO A CARRIED COPY. A carried-forward DesignFile
    shares its original's stored object (_carry_forward_artifacts copies bucket and path
    verbatim), so the PDFs belong to that object, not to the row. `design_file` is always
    the end of the `carried_forward_from` chain, and every reader resolves a row through
    design_storage.cad_pdf_source() first — otherwise each carry would extract and upload
    the same PDFs again.

    THE ZIP'S EXTRACTION STATE IS DERIVED, NOT STORED. Nothing is added to DesignFile:
    "none found" is an archive_listing with no `.pdf` entry, "done" is a row here for every
    `.pdf` entry it lists, and anything else is still to do.

    CASCADE, not PROTECT: teardown_opex_test_data deletes DesignFile rows and must keep
    working. The storage objects those rows name are not deleted with them — recorded in
    docs/DESIGN_MODULE_DEFERRED.md.
    """

    design_file = models.ForeignKey(
        DesignFile, on_delete=models.CASCADE, related_name='extracted_pdfs',
    )
    entry_name   = models.CharField(max_length=1000)  # Full path inside the zip, verbatim — the idempotency key
    display_name = models.CharField(max_length=1000)  # Basename of entry_name, verbatim (may hold a non-breaking space)
    bucket       = models.CharField(max_length=100, blank=True, default='')  # Set only when outcome is extracted
    path         = models.CharField(max_length=500, blank=True, default='')  # Set only when outcome is extracted
    size_bytes   = models.PositiveBigIntegerField(null=True, blank=True)  # Uncompressed size declared in the zip
    outcome      = models.CharField(max_length=20, choices=CAD_PDF_OUTCOME_CHOICES)
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['design_file', 'entry_name']
        constraints = [
            # One row per entry per zip: what makes extraction safe to run twice.
            models.UniqueConstraint(
                fields=['design_file', 'entry_name'],
                name='uniq_design_file_pdf_entry',
            ),
            # A storage object exists exactly when the outcome says it was extracted, so
            # a reader can never sign a link for a row that has nothing behind it.
            models.CheckConstraint(
                condition=(
                    (models.Q(outcome=CAD_PDF_EXTRACTED)
                     & ~models.Q(bucket='') & ~models.Q(path=''))
                    | (~models.Q(outcome=CAD_PDF_EXTRACTED)
                       & models.Q(bucket='') & models.Q(path=''))
                ),
                name='design_file_pdf_object_iff_extracted',
            ),
        ]

    def __str__(self):
        return f"{self.display_name} ({self.outcome}) — design file {self.design_file_id}"


# PART 4.6 — A CHANGE REQUEST IS TRIAGED, NOT OBEYED.
#
# Part 4 let a raised request open a new attempt immediately. That gave any assigned PM
# the power to push rework into the design queue at will, while the Design Head — who
# owns that queue, its due dates and its workload — had no say in work being added to it.
# Every other route into the queue already goes past him; this was the one that did not.
#
# So `verdict` is the whole amendment. A raised request is `pending` and does NOTHING:
# no attempt, no status change. Only the Head (or his named deputy) moves it on.
#
#   pending    raised, untriaged. SUSPENDS a review at both gates and blocks a group lock.
#   accepted   the Head agreed. THIS is what opens attempt N+1, and `resulting_attempt`
#              points at it — the same field Part 4 used, now set one step later.
#   rejected   the current version stands, and `rejection_reason` says why. Nothing
#              reopens; the suspended review resumes on the SAME attempt. There is
#              deliberately no appeal path — the PM may simply raise a new request.
#
# `resulting_attempt` IS NO LONGER A PROXY FOR "RESOLVED". It was, under Part 4, because
# it was set in the same transaction as the row. A rejected request resolves with it still
# null, so every guard that used to read `resulting_attempt__isnull=True` now reads
# `verdict='pending'`. The old rows are unambiguous — anything with `resulting_attempt`
# set was accepted, and migration 0058 says so.

CHANGE_REQUEST_PENDING  = 'pending'
CHANGE_REQUEST_ACCEPTED = 'accepted'
CHANGE_REQUEST_REJECTED = 'rejected'

# SESSION B1 (25 Sep 2026) — SCHEMA ONLY. An SCM-raised request goes to the site's PM
# before the Head (D-1..D-4), and the Head gains a third outcome (D-7). These four values
# are NEW VERDICTS, not a separate stage field (D-9), and NOTHING WRITES THEM until B2:
#
#   with_pm      raised by SCM, waiting for the PM to forward or reject it. Counts as open
#                for the one-open-request rule below, exactly like `pending`.
#   pm_rejected  the PM refused it; it never reached the Head. SCM-origin only.
#   withdrawn    SCM took it back while it was with the PM. SCM-origin only.
#   corrected    the Head fixed the BOQ in place (boq_correct) instead of opening an
#                attempt. Either origin. Evidenced by `boq_corrections`, not claimed.
#
# A forwarded request becomes `pending` — the same value a PM-raised one starts at — so
# "the PM decided" is `pm_decided_at`, never the verdict.
CHANGE_REQUEST_WITH_PM     = 'with_pm'
CHANGE_REQUEST_PM_REJECTED = 'pm_rejected'
CHANGE_REQUEST_WITHDRAWN   = 'withdrawn'
CHANGE_REQUEST_CORRECTED   = 'corrected'

CHANGE_REQUEST_VERDICT_CHOICES = [
    (CHANGE_REQUEST_PENDING,     'Pending'),
    (CHANGE_REQUEST_ACCEPTED,    'Accepted'),
    (CHANGE_REQUEST_REJECTED,    'Rejected'),
    (CHANGE_REQUEST_WITH_PM,     'With the PM'),
    (CHANGE_REQUEST_PM_REJECTED, 'Rejected by the PM'),
    (CHANGE_REQUEST_WITHDRAWN,   'Withdrawn'),
    (CHANGE_REQUEST_CORRECTED,   'Corrected in the BOQ'),
]

# Who raised it. Set at creation from the SAME predicate the raise view's activity line
# uses (`user_can_manage_project`), so the column and the log can never disagree.
CHANGE_REQUEST_ORIGIN_PM  = 'pm'
CHANGE_REQUEST_ORIGIN_SCM = 'scm'

CHANGE_REQUEST_ORIGIN_CHOICES = [
    (CHANGE_REQUEST_ORIGIN_PM,  'PM'),
    (CHANGE_REQUEST_ORIGIN_SCM, 'SCM'),
]

# The verdicts only an SCM-raised request can reach — the PM stage does not exist for a
# request the PM raised himself (D-6).
CHANGE_REQUEST_SCM_ONLY_VERDICTS = [
    CHANGE_REQUEST_WITH_PM, CHANGE_REQUEST_PM_REJECTED, CHANGE_REQUEST_WITHDRAWN,
]
# The verdicts that are still OPEN — one per attempt, at most.
CHANGE_REQUEST_OPEN_VERDICTS = [CHANGE_REQUEST_WITH_PM, CHANGE_REQUEST_PENDING]


class DesignChangeRequest(models.Model):
    """A PM asking for a change after QC has started on an attempt.

    This is the second of the two rework loops (settled decision 3). resulting_attempt
    links to the attempt this request opened, so a change request and the rework it
    caused stay associated; it is null until the Design Head ACCEPTS the request and that
    attempt exists — see the Part 4.6 note above.
    """

    attempt = models.ForeignKey(
        DesignAttempt, on_delete=models.CASCADE, related_name='change_requests',
    )
    # The site's assigned PM. PROTECT keeps the requester on the record.
    requested_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='design_change_requests',
    )
    reason       = models.TextField()
    requested_at = models.DateTimeField(auto_now_add=True)

    resulting_attempt = models.ForeignKey(
        DesignAttempt, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='caused_by_change_request',
    )

    # ── Part 4.6 — the Design Head's triage ──────────────────────────────────
    verdict = models.CharField(
        max_length=20, choices=CHANGE_REQUEST_VERDICT_CHOICES,
        default=CHANGE_REQUEST_PENDING,
    )
    # NO DEFAULT, on purpose. A CharField without one stores '' rather than raising, so
    # `cr_origin_valid` below is what refuses a row that forgot to say who raised it.
    origin = models.CharField(max_length=3, choices=CHANGE_REQUEST_ORIGIN_CHOICES)
    # SET_NULL, not PROTECT: the verdict is a fact about the request and must survive
    # the triager's profile being removed. Left null on rows migrated from Part 4, where
    # nobody triaged anything.
    decided_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='triaged_design_change_requests',
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    # Required on rejection, by the CHECK constraint below. A rejection that does not
    # justify why the current version stands is a rubber stamp, and the whole point of
    # putting a person in front of this queue is that it is not one.
    rejection_reason = models.TextField(blank=True, default='')

    # ── Session B1 — the PM stage, withdrawal and in-place correction ────────
    # PROTECT on all three people, unlike decided_by: each names someone whose decision
    # this row records, and a CHECK below requires two of them. SET_NULL would either
    # null a recorded decision silently or collide with that CHECK at delete time.
    pm_decided_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.PROTECT,
        related_name='pm_triaged_design_change_requests',
    )
    pm_decided_at = models.DateTimeField(null=True, blank=True)
    pm_note       = models.TextField(blank=True, default='')

    withdrawn_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.PROTECT,
        related_name='withdrawn_design_change_requests',
    )
    withdrawn_at    = models.DateTimeField(null=True, blank=True)
    withdrawal_note = models.TextField(blank=True, default='')

    corrected_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.PROTECT,
        related_name='corrected_design_change_requests',
    )
    corrected_at    = models.DateTimeField(null=True, blank=True)
    correction_note = models.TextField(blank=True, default='')
    # The EVIDENCE for `corrected`: the BOQCorrection rows the Head made for this request.
    # An M2M here rather than an FK on BOQCorrection, so neither that model nor
    # boq_correct changes. related_name='+' — BOQCorrection gains no accessor either.
    # A CHECK cannot count join rows, so "corrected needs at least one" is B2's view's
    # job, inside its transaction (EXECUTION_MODULE_DEFERRED §D49).
    boq_corrections = models.ManyToManyField(
        'BOQCorrection', blank=True, related_name='+',
    )

    class Meta:
        ordering = ['-requested_at']
        constraints = [
            # Same shape as migration 0049's Arka and QC constraints: expressed as the
            # VALID case, self-contained to this row, so it holds against admin edits,
            # imports and a future view that forgets the check.
            models.CheckConstraint(
                condition=(~models.Q(verdict=CHANGE_REQUEST_REJECTED)
                           | ~models.Q(rejection_reason='')),
                name='cr_rejection_reason_required_when_rejected',
            ),
            # At most one OPEN request per attempt. Partial (condition=) so any
            # number of decided rows may coexist with it — a PM whose request was
            # rejected may raise another, and the history of both is kept. Enforced
            # here rather than only in the view because two pending requests would give
            # the Head two verdicts to record against one suspension. Session B1 widened
            # it to `with_pm` too, KEEPING THE NAME — tests_design_part46 test_02 asserts it.
            models.UniqueConstraint(
                fields=['attempt'],
                condition=models.Q(verdict__in=CHANGE_REQUEST_OPEN_VERDICTS),
                name='uniq_pending_change_request_per_attempt',
            ),
            # ── Session B1 ──────────────────────────────────────────────────
            # Refuses the '' a CharField with no default stores when origin is forgotten.
            models.CheckConstraint(
                condition=models.Q(origin__in=[CHANGE_REQUEST_ORIGIN_PM,
                                               CHANGE_REQUEST_ORIGIN_SCM]),
                name='cr_origin_valid',
            ),
            # On pm_decided_at, NOT on verdict: a forwarded request is `pending`, which a
            # PM-raised one also is, so the verdict cannot say whether the PM decided.
            models.CheckConstraint(
                condition=(models.Q(pm_decided_at__isnull=True)
                           | ~models.Q(pm_note='')),
                name='cr_pm_note_required_when_pm_decided',
            ),
            models.CheckConstraint(
                condition=(~models.Q(verdict=CHANGE_REQUEST_WITHDRAWN)
                           | (models.Q(withdrawn_by__isnull=False)
                              & models.Q(withdrawn_at__isnull=False)
                              & ~models.Q(withdrawal_note=''))),
                name='cr_withdrawal_fields_required_when_withdrawn',
            ),
            models.CheckConstraint(
                condition=(~models.Q(verdict=CHANGE_REQUEST_CORRECTED)
                           | (models.Q(corrected_by__isnull=False)
                              & models.Q(corrected_at__isnull=False)
                              & ~models.Q(correction_note=''))),
                name='cr_correction_fields_required_when_corrected',
            ),
            # D-6: the PM-raised path has no PM stage. `corrected` is NOT listed — a
            # PM-raised request may end corrected too.
            models.CheckConstraint(
                condition=(~models.Q(origin=CHANGE_REQUEST_ORIGIN_PM)
                           | ~models.Q(verdict__in=CHANGE_REQUEST_SCM_ONLY_VERDICTS)),
                name='cr_pm_origin_excludes_scm_stages',
            ),
        ]

    def __str__(self):
        return f"Change request — attempt {self.attempt_id}"


# ---------------------------------------------------------------------------
# Part 6 — site groups (grouped procurement)
#
# PROCUREMENT NEVER HAPPENS FOR A WHOLE TENDER. It happens for a manually formed
# batch of released sites, and SCM forms it — they know order economics and lead
# times, Design does not. A group is therefore a plain container with a two-state
# lifecycle, not a stage of the design workflow.
#
# THE PER-SITE BOQ IS NOT REPLACED. Aggregation is a read — `BOQItem.boq_quantity`
# summed over `item_master` across the member sites. Nothing here copies, snapshots
# or supersedes a BOQ row, because per-site profitability and expense tracking
# (out of scope for this version) need the per-site figures to stay intact.
#
# NO SIGNALS. Both lifecycle transitions — locking a group, and soft-removing a
# membership — live in the view layer next to the permission check that authorises them.
#
# THIS PART ORIGINALLY HAD NO save() OVERRIDES EITHER, AND PROMPT 1.1a REVERSED THAT
# DELIBERATELY. `group_type` is denormalised onto SiteGroupMembership so a partial
# UniqueConstraint can be written over it (audit F-1: a constraint's fields must be
# local columns), and a denormalised copy has nowhere else to be set — a view that
# forgot it would silently write the wrong exclusivity key. The two save() guards below
# are therefore about a column's integrity, not about a lifecycle transition; the rule
# above still holds for everything else on these two models.
# ---------------------------------------------------------------------------

SITE_GROUP_DRAFT  = 'draft'
SITE_GROUP_LOCKED = 'locked'

SITE_GROUP_STATUS_CHOICES = [
    (SITE_GROUP_DRAFT,  'Draft'),
    (SITE_GROUP_LOCKED, 'Locked'),
]

# D-1: a SiteGroup serves two purposes. SCM's procurement batch (everything built
# before 1.1a) and the PM's execution batch are different groupings of the same sites,
# and a project may hold one live membership of each at the same time.
GROUP_TYPE_PROCUREMENT = 'procurement'
GROUP_TYPE_EXECUTION   = 'execution'

GROUP_TYPE_CHOICES = [
    (GROUP_TYPE_PROCUREMENT, 'Procurement'),
    (GROUP_TYPE_EXECUTION,   'Execution'),
]


class SiteGroupTypeImmutable(Exception):
    """Raised when something tries to change `group_type` on a row that already exists."""


def _require_unchanged_group_type(instance, what):
    """Guard: `group_type` is set once, at insert, and never again.

    Same shape as `_require_draft_template()` — a module-level function called from
    save(), raising a named exception rather than returning a boolean, so the caller
    that ignores it cannot ignore it quietly.

    Two rows enforce one rule between them, so neither may drift:

      * A SiteGroup that changed type would leave every membership it owns holding a
        stale copy, and the partial unique constraint would then be enforcing the old
        answer.
      * A membership that changed type would move a site between exclusivity keys
        without the constraint ever seeing the transition.

    A group does not become a different kind of thing, and a site does not change what
    kind of thing it belongs to. Both are re-created, not edited.
    """
    if instance.pk is None:                     # insert; nothing to compare against
        return
    previous = type(instance).objects.filter(pk=instance.pk).values_list(
        'group_type', flat=True).first()
    if previous is None:                        # row vanished under us; let save() decide
        return
    if previous != instance.group_type:
        raise SiteGroupTypeImmutable(
            f"Cannot change group_type on {what}: it is '{previous}' and may not become "
            f"'{instance.group_type}'. group_type is fixed at creation — the partial "
            f"unique constraint is written over it, so changing it would move a site "
            f"between exclusivity keys without the database ever seeing the transition."
        )


class SiteGroup(models.Model):
    """A batch of released sites under one tender, procured together.

    TWO STATES ONLY. `draft` gains and loses sites freely; `locked` is a deliberate
    SCM action that freezes the member sites' BOQ quantities so the aggregate the
    purchase order is raised against cannot move underneath it.

    UNLOCKING IS NOT BUILT AND THAT IS DELIBERATE. A locked group is final. Once a
    quantity has been committed to a vendor, the correction is a variance against the
    order, not an edit to the BOQ it was raised from — and variance handling is a
    separate feature. Recorded as a known gap rather than half-built here.
    """

    program = models.ForeignKey(
        Program, on_delete=models.CASCADE, related_name='site_groups',
    )
    name   = models.CharField(max_length=120)
    status = models.CharField(
        max_length=10, choices=SITE_GROUP_STATUS_CHOICES, default=SITE_GROUP_DRAFT,
    )

    # D-1. Defaults to procurement because every group that existed before 1.1a is an
    # SCM procurement batch — `site_group_create` was the only writer.
    #
    # DELIBERATELY NOT db_index=True, contrary to the audit's draft. Two values over a
    # table this size is an index the planner would never choose over the existing
    # program_id one, and it is one more object to carry through every future migration.
    # Do not add it back reflexively; add it when a query plan asks for it.
    group_type = models.CharField(
        max_length=12, choices=GROUP_TYPE_CHOICES, default=GROUP_TYPE_PROCUREMENT,
    )

    created_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='created_site_groups',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    locked_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='locked_site_groups',
    )
    locked_at = models.DateTimeField(null=True, blank=True)

    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-created_at']
        constraints = [
            # A LOCK IS A PROCUREMENT ACT, AND NOW THE DATABASE SAYS SO. Locking freezes
            # the member sites' BOQ quantities because a purchase order is about to be
            # raised against their aggregate; an execution batch has no order behind it,
            # so a locked one would freeze a BOQ for no reason anyone could name.
            #
            # THIS RETIRES A PIECE OF PROSE (EXECUTION_MODULE_DEFERRED §B7). `boq_detail`
            # reads a site's memberships WITHOUT asking what type they are, and is correct
            # today only because no execution group can be `locked` — a rule that until now
            # was upheld by six filter terms spread across the views and by nothing else.
            # A CHECK makes it a guarantee instead of a coincidence, so B7's remaining fix
            # is cosmetic rather than load-bearing.
            #
            # Expressible as a CHECK because both columns are local to this row, which is
            # the same reason F-1 forced `group_type` onto the membership.
            models.CheckConstraint(
                condition=~models.Q(group_type=GROUP_TYPE_EXECUTION,
                                    status=SITE_GROUP_LOCKED),
                name='execution_groups_are_never_locked',
            ),
        ]

    def save(self, *args, **kwargs):
        # A group does not change type. Without this, every denormalised copy on the
        # memberships below drifts the moment someone edits a group.
        #
        # LIMIT, STATED HONESTLY (§13, R-17): QuerySet.update() and bulk_create() do not
        # call save() and therefore do not reach this guard. That is the same half-measure
        # the codebase already documents elsewhere, and it is not a reason to skip it —
        # every production write goes through objects.create() or an instance save().
        _require_unchanged_group_type(self, f"group '{self.name}'")
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} — {self.program.name} ({self.status})"


class SiteGroupMembership(models.Model):
    """One site's place in one group.

    REMOVAL IS SOFT. The row stays with `removed_at` / `removed_by` / `removal_reason`
    set, so "which sites were in this group, and why did one leave" stays answerable
    afterwards. A hard delete would erase exactly the fact SCM needs when the aggregate
    they were working from changes under them — most importantly when a PM change
    request pulls a site out (settled decision 6).

    The partial unique constraint is the real enforcement of "a site belongs to at most
    one group OF EACH TYPE at a time" (settled decision 2, widened by D-1). The view
    checks it too, for a decent error message, but the database is what makes it true —
    a view check alone loses to a concurrent add.

    `group_type` HERE IS A COPY, NOT A FACT. It is taken from `group.group_type` at
    insert and exists for exactly one reason: a UniqueConstraint's `fields` must be
    local columns, so `(project, group_type)` cannot be expressed by joining to
    SiteGroup (audit F-1). `StatusTransition.actor_role_code` is the precedent —
    "COPIED AT WRITE TIME, NEVER JOINED". Read the type off `self.group` when you want
    to know what kind of group this is; this column answers the database, not you.
    """

    group = models.ForeignKey(
        SiteGroup, on_delete=models.CASCADE, related_name='memberships',
    )
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name='group_memberships',
    )

    # NEVER SET BY A CALLER. save() overwrites whatever is passed here with the group's
    # own value on insert — see the docstring above and the guard below. The default
    # exists so the 1.1a migration can add the column to existing rows without a NULL
    # window; it is not a fallback anyone should be relying on.
    group_type = models.CharField(
        max_length=12, choices=GROUP_TYPE_CHOICES, default=GROUP_TYPE_PROCUREMENT,
    )

    added_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='added_group_memberships',
    )
    added_at = models.DateTimeField(auto_now_add=True)

    removed_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='removed_group_memberships',
    )
    removed_at     = models.DateTimeField(null=True, blank=True)
    removal_reason = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['added_at']
        constraints = [
            # At most ONE live membership per project PER TYPE, across every group in
            # the system — so one procurement batch and one execution batch may hold the
            # same site, and a second of either may not (D-1).
            #
            # Partial (condition=) so any number of removed rows may coexist with it —
            # the history is kept, the exclusivity is not weakened by keeping it.
            #
            # RENAMED, NOT REUSED. This name reaches SCM: `_add_sites()` catches the
            # IntegrityError it raises and turns it into the refusal message, and the
            # name should say what the rule now is rather than what it used to be.
            models.UniqueConstraint(
                fields=['project', 'group_type'],
                condition=models.Q(removed_at__isnull=True),
                name='uniq_active_site_group_membership_per_type',
            ),
        ]

    def save(self, *args, **kwargs):
        # On insert the copy is taken from the group, OVERWRITING whatever a caller
        # passed — this column is not a caller's to set (see the docstring). On update
        # it may not move at all.
        #
        # LIMIT, STATED HONESTLY (§13, R-17): QuerySet.update() and bulk_create() bypass
        # save() and therefore bypass both halves of this. `_add_sites()` — the only
        # production writer — uses objects.create() per row, deliberately and for its own
        # reasons, so it is covered. Anything that reaches for bulk_create() here must
        # set group_type itself.
        if self.pk is None:
            self.group_type = self.group.group_type
        else:
            _require_unchanged_group_type(self, f"membership {self.pk}")
        return super().save(*args, **kwargs)

    def __str__(self):
        state = 'removed' if self.removed_at else 'active'
        return f"{self.project.project_id} in {self.group_id} ({state})"


# ---------------------------------------------------------------------------
# B-5a — design BOQ groups (rulings 33-35, 23 Nov 2026)
#
# Design users group sites to read one accumulated BOQ across them, the way SCM does for
# procurement. DELIBERATELY NOT A THIRD SiteGroup TYPE: a SiteGroup belongs to one tender
# (required `program`), carries SCM's lock, and SCM's screens list `program.site_groups`
# without filtering by type. A design group spans tenders, has no lock, and SCM never
# reads it — so it has tables of its own and shares nothing with SCM's.
#
# NOTHING IS STORED BUT MEMBERSHIP. The totals are computed at read time by
# design_boq_group_views (through design_views.aggregate_group_boq), for the same reason
# SCM's aggregate is: a stored roll-up drifts from the per-site BOQs underneath it.
# ---------------------------------------------------------------------------

class DesignBOQGroup(models.Model):
    """A named set of sites whose BOQs a design user reads as one consolidated total."""

    name = models.CharField(max_length=120)   # Unique ignoring case (constraint below)
    created_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='created_design_boq_groups',   # SET_NULL: a departed user does not take the group with them
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']
        constraints = [
            # "Jhansi Lot 2" and "jhansi lot 2" are one name to the people reading the
            # list. The view pre-checks for a readable message; this is what makes it
            # true under two concurrent creates or renames.
            models.UniqueConstraint(Lower('name'), name='uniq_design_boq_group_name_ci'),
        ]

    def __str__(self):
        return self.name


class DesignBOQGroupMembership(models.Model):
    """One site's place in one design BOQ group.

    REMOVAL DELETES THE ROW (Zuber Q-D). The activity log keeps who added and removed
    which site; there is no soft-removed state, so the unique constraint below can be a
    plain one.
    """

    group = models.ForeignKey(
        DesignBOQGroup, on_delete=models.CASCADE, related_name='memberships',
    )
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name='design_boq_group_memberships',
    )
    added_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='added_design_boq_group_memberships',
    )
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['added_at']
        constraints = [
            # Ruling 35: a site is in ONE design group, across every group in the system.
            # The add view pre-checks for a per-site message; this is the real enforcement
            # and loses to nothing, including two designers adding the same site at once.
            models.UniqueConstraint(fields=['project'], name='uniq_design_boq_group_site'),
        ]

    def __str__(self):
        return f"{self.project.project_id} in design group {self.group_id}"


# ---------------------------------------------------------------------------
# B-5b — design BOQ group snapshots (Zuber Q3, Q4, Q7 and the B-5b answers, 24 Nov 2026)
#
# A snapshot is a dated, IMMUTABLE copy of a group's consolidated BOQ: every counted line,
# ACCB row, line with no catalogue item, warning fact and member site status, as plain
# data in `data`. It is built by design_boq_group_views.group_boq_data(), the same function
# the live screen renders through, so a snapshot taken now reads exactly like the live view.
# No dependency on BOQRevision (Q3). No prices: the stored keys are a fixed list.
# ---------------------------------------------------------------------------

class SnapshotImmutableError(Exception):
    """Raised on any attempt to change or delete a DesignBOQGroupSnapshot (Zuber Q4/S2)."""


class DesignBOQGroupSnapshotQuerySet(models.QuerySet):
    """Refuses the bulk writes that would bypass the model's save() and delete() (S2).

    THE ONE UPDATE ALLOWED is `taken_by=None`, and only because Django's delete collector
    applies the SET_NULL on `taken_by` through QuerySet.update() (django/db/models/
    deletion.py, Collector.delete) when the user who took a snapshot is deleted (Zuber A4).
    `taken_by_name` keeps who it was, so the record survives that one change.
    """

    def update(self, **kwargs):
        if kwargs == {'taken_by': None}:
            return super().update(**kwargs)
        raise SnapshotImmutableError('Design BOQ group snapshots are never changed.')

    def bulk_update(self, objs, fields, batch_size=None):
        raise SnapshotImmutableError('Design BOQ group snapshots are never changed.')

    def delete(self):
        raise SnapshotImmutableError('Design BOQ group snapshots are never deleted.')


class DesignBOQGroupSnapshot(models.Model):
    """One frozen copy of a design BOQ group's consolidated BOQ. Never edited or deleted."""

    group = models.ForeignKey(
        DesignBOQGroup, on_delete=models.PROTECT, related_name='snapshots',
    )  # PROTECT: a group with snapshots can't be deleted (Zuber Q4/S7), by Django and the FK
    taken_by = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='design_boq_group_snapshots',
    )  # SET_NULL (Zuber A4): a departed user does not take the record with them
    taken_by_name = models.CharField(max_length=150)  # Display name at the time; survives taken_by going NULL
    taken_at = models.DateTimeField(auto_now_add=True)
    note = models.CharField(max_length=200, blank=True)  # Optional, typed by the taker (Zuber A5)
    data = models.JSONField()  # group_boq_data() output: fixed keys, quantities as canonical strings
    fingerprint = models.CharField(max_length=64)  # sha256 of snapshot_fingerprint(data), kept for the record
    site_ids = models.JSONField()  # Every stored site's pk: the S4 access check reads this without loading `data`
    sites_counted = models.PositiveIntegerField()  # For the list, without loading `data`
    sites_not_counted = models.PositiveIntegerField()  # For the list, without loading `data`

    objects = DesignBOQGroupSnapshotQuerySet.as_manager()

    class Meta:
        ordering = ['-taken_at', '-pk']
        indexes = [
            # The group screen reads a group's snapshots newest first, every time it opens.
            models.Index(fields=['group', '-taken_at'], name='design_boq_snap_group_taken'),
        ]

    def save(self, *args, **kwargs):
        # Insert only (S2). Any save of an existing row is an edit, and snapshots are never edited.
        if not self._state.adding:
            raise SnapshotImmutableError('Design BOQ group snapshots are never changed.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise SnapshotImmutableError('Design BOQ group snapshots are never deleted.')

    def __str__(self):
        return f"Snapshot {self.pk} of design group {self.group_id}"


# ---------------------------------------------------------------------------
# Part 10 — the Design Head's quality analytics selection
#
# THE ONLY THING THIS SESSION WRITES. Every number on the analytics screen is
# arithmetic over rows some other part created; this table holds one person's choice
# of which of those numbers they want on screen, and nothing else.
#
# A SEPARATE TABLE RATHER THAN A COLUMN ON UserProfile, deliberately. UserProfile is
# carried by every user of the product — PMs, SCM, Finance, Site Engineers — and a
# design-module reporting preference on that row would be a column nine roles out of ten
# never read. Keeping it here also means the design module's only piece of stored state
# outside the workflow can be dropped in one migration if the screen is ever withdrawn.
#
# CORE METRICS ARE NEVER STORED HERE. They are always on, so writing them into `metrics`
# would create a row that CAN be edited to switch one off — through the admin, a data
# import, or a later view that forgets the rule. What is not stored cannot be unset. See
# design_analytics.CORE_METRICS and selected_metric_keys().
# ---------------------------------------------------------------------------


class DesignAnalyticsPreference(models.Model):
    """Which OPTIONAL quality metrics one Design Head has switched on.

    One row per profile, created lazily on the first configuration POST — a Head who has
    never touched the selector has no row, which is indistinguishable from a row holding
    the default (core metrics only) and costs nothing to store.

    `metrics` is a list of metric keys from design_analytics.METRIC_CATALOGUE. It is
    VALIDATED ON BOTH SIDES: the view refuses to store a key that is not an optional
    metric, and the reader drops any key it does not recognise. Either alone would be
    enough today; both together mean that renaming a metric in a later part degrades to
    "that one comes back off", not to a 500 on somebody's dashboard.
    """

    profile = models.OneToOneField(
        UserProfile, on_delete=models.CASCADE,
        related_name='design_analytics_preference',
    )
    #: Optional metric keys only. Core keys are never written here — see the note above.
    metrics    = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Design analytics selection — {self.profile.user.username}"


# ---------------------------------------------------------------------------
# Execution 1.2a — physical stock locations (B-14)
#
# HORIZON RUNS THREE WAREHOUSES TODAY. THE COUNT IS NOT STRUCTURAL, AND THAT IS THE
# WHOLE POINT OF THIS TABLE. Three is what the business happens to have this year, not
# a fact about the system: warehouses are ROWS, added through a screen when 4.1 builds
# one. They are not a choices list, not a settings constant, and not seeded by a
# migration — every one of those spellings would make a fourth warehouse a code change
# and a deploy instead of a form submission.
#
# NOTHING IS SEEDED HERE FOR THE SAME REASON. The three that exist in the world are the
# product owner's data to enter, and hardcoding them into a migration is precisely what
# "the count must not be structural" forbids.
#
# AUTHORITY FOLLOWS THE WAREHOUSE, NOT THE TENDER (B-14's answer). A keeper acts on
# whatever is inside their building — receiving it, holding it, issuing it — regardless
# of which tender or programme paid for it. This is not a convenience; it matches how
# SCM already works, where material lands at one shared drop point and cost is attributed
# AT ISSUE rather than at receipt. A keeper who could only touch their own tender's
# material would be unable to sign for the lorry that brought all of it.
# ---------------------------------------------------------------------------


class StockLocation(models.Model):
    """One physical place material is received into, held at, and issued from.

    A warehouse, a store, or a site container — anywhere stock physically rests. Rows,
    not constants: see the section note above for why the number of them must never be
    written into the code.

    NO `is_deleted`, DELIBERATELY. `is_active` is enough for a warehouse — one that
    closes stops receiving, but its history has to stay readable — and this codebase has
    NO custom managers, so every soft-deleted model is one more thing that every future
    queryset has to remember to filter out by hand. `Project.is_deleted` already costs
    exactly that (see the soft-delete note on `project_delete`). One flag, one meaning.
    """

    name    = models.CharField(max_length=120)
    #: Short human identifier used on documents and in pickers — 'HYD-1', 'MUM-CENTRAL'.
    code    = models.CharField(max_length=20, unique=True)
    address = models.TextField(blank=True, default='')
    city    = models.CharField(max_length=100, blank=True, default='')
    state   = models.CharField(max_length=100, blank=True, default='')

    # A BOOLEAN, NOT A `warehouse_type` CHOICE FIELD, and that is the whole decision.
    # The Delhi location serves as BOTH the central store and its own regional one, so a
    # single-choice field could not represent it: whichever of 'central'/'regional' was
    # picked would be a lie about half of what the building does. A flag says "this one is
    # also central" and leaves every location regional by default, which is the only
    # spelling that describes Delhi correctly.
    is_central = models.BooleanField(default=False)

    # THE KEEPER'S AUTHORITY FOLLOWS THIS WAREHOUSE, NOT A TENDER. Whoever is named here
    # acts on everything inside this location — whatever programme, tender or project it
    # was bought for — and on nothing inside any other location. That is B-14's answer,
    # and it is the thing a later session will otherwise guess at.
    #
    # ONE KEEPER PER WAREHOUSE is the rule, which is why this is a single FK and not a
    # M2M. It is deliberately NOT unique: nothing says one person cannot cover two
    # buildings, and on a three-warehouse operation with someone on leave, they will.
    #
    # SET_NULL so retiring a person's profile leaves the warehouse standing with nobody
    # in charge of it — a state an admin can see and fix. CASCADE here would delete a
    # building because its keeper left.
    keeper  = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='keeper_of',
    )

    is_active  = models.BooleanField(default=True)  # A closed warehouse stops receiving; its history stays readable
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['code']

    def __str__(self):
        return f"{self.code} — {self.name}"


# ---------------------------------------------------------------------------
# Punch points (2.3a)
#
# A punch point is a NAMED DEFECT against a specific task's work: the thing a
# rejection was actually about, kept as a row of its own instead of a sentence
# that the next rejection overwrites.
# ---------------------------------------------------------------------------


class PunchPoint(models.Model):
    """A defect raised against one task's submitted work, durable across rejections.

    WHY THIS IS NOT AN `Issue`, AND WHY THAT IS THE WHOLE POINT (Option D). `Issue`
    is the project's general blocker register: it is read by the issue dashboards,
    the per-project counts, the task-detail Issues panel and the CEO report, and its
    status vocabulary (Open / In Progress / Resolved / Closed) is written to by an
    assignment-and-resolution workflow those screens assume. A punch point is a
    different object with a different life: it is raised by a rejection (and, from
    closeout step 7, by a QA/QC spot-check "No" - CL-B), it is never assigned to
    anyone, and it leaves Open in exactly two ways - the task's approval closes it
    (CL-1) or a PM waives it - neither of which has an analogue in the issue
    workflow. Putting punch points into `Issue` would
    have meant every one of those existing readers deciding, at every call site,
    whether the row in front of it was a blocker or a punch point - which is a
    discriminator on a shared table, i.e. the option this model was chosen over. A
    separate model costs those readers ZERO reads: none of them names this table, so
    none of them can see these rows, and no issue count, panel or dashboard moves
    when a punch point is raised. That claim is asserted by
    tests_punch_point.PunchPointIsolationTests, not just by this paragraph.

    WHY THE REASON LIVES HERE AND NOT IN `Task.approval_remarks`. `task_reject`
    writes the rejection reason to `approval_remarks`, which is a SINGLE COLUMN on
    the task: the second rejection overwrites the first, so the record of what was
    wrong the first time is gone by the time anyone asks whether it was fixed.
    `approval_remarks` is still written - other code and the approval panel read it
    as "the most recent word on this task" - but the durable account of each defect
    is a row here. Three rejections mean three rows, in order, each with its own
    reason. That is why `task` is a plain FK with no uniqueness on it.

    WHY THE STATUS ENUM IS ITS OWN, AND WHY NOBODY CLOSES A POINT BY DECLARING IT
    FIXED. A point raised by a REJECTION is closed by the work being re-submitted and
    approved, which is a fact about the TASK: `punch_points.close_punch_points_on_approval()`
    writes it from the two approval paths (CL-1; migration 0111 also wrote it once,
    retroactively). A point raised by a QA/QC VISIT is never closed by approval
    (PP-1): someone marks it Rectified with a remark and a photo, and a SECOND person
    - the site's QA/QC engineer - re-verifies it with a photo of their own
    (PP-3/PP-4, `punch_points.reverify_accept()`). Rectified is a claim, not a
    closure: it still counts as open everywhere (`OUTSTANDING`). The only other way
    out is a WAIVER - accept the defect and let the site proceed with it - which
    B-12 puts in the PM's hands.

    FOUR VALUES, TWO SHARED WITH `Issue` BY SPELLING ONLY. `Open` and `Closed` are
    also `Issue.status` values; `Rectified` and `Waived` are not. The tables are
    separate and no code path reads both, so the shared spelling cannot route a row
    into the wrong branch
    (tests_punch_point.test_punch_point_states_are_four_and_share_only_spelling_with_issue).
    """

    OPEN      = 'Open'
    RECTIFIED = 'Rectified'
    WAIVED    = 'Waived'
    CLOSED    = 'Closed'
    STATUS_CHOICES = [
        (OPEN,      'Open'),
        (RECTIFIED, 'Rectified'),
        (WAIVED,    'Waived'),
        (CLOSED,    'Closed'),
    ]
    # Still outstanding: blocks COD (CL-2), HOTO, and - for a visit-raised point - the
    # task's approval (PP-2). Rectified is here because it is not yet re-verified.
    OUTSTANDING = (OPEN, RECTIFIED)

    # HOW a Closed point was closed. Stored, not derived from the task, because the
    # task's approval columns describe its CURRENT approval and the ledger must keep
    # saying how THIS point was closed even if those columns are later changed.
    CLOSED_ON_APPROVAL       = 'approval'
    CLOSED_ON_SELF_CERTIFIED = 'self_certified'
    CLOSED_RETROACTIVELY     = 'retroactive'
    CLOSED_ON_REVERIFICATION = 're_verified'
    CLOSURE_METHOD_CHOICES = [
        (CLOSED_ON_APPROVAL,       'Closed on approval'),
        (CLOSED_ON_SELF_CERTIFIED, 'Closed on self-certified approval'),
        (CLOSED_RETROACTIVELY,     'Closed retroactively (CL-1)'),
        (CLOSED_ON_REVERIFICATION, 'Closed on re-verification'),
    ]

    # CASCADE, not SET_NULL: a punch point is a statement ABOUT one task's work and
    # is meaningless detached from it. Tasks are not deleted in normal operation
    # (projects soft-delete), so this fires only when the row it describes is really
    # gone.
    task        = models.ForeignKey(
        Task, on_delete=models.CASCADE, related_name='punch_points',
    )
    # Required, and required at the view too: a punch point whose reason is blank
    # records that something was wrong without saying what, which is the exact
    # failure this model exists to stop.
    reason      = models.TextField()
    raised_by   = models.ForeignKey(
        'UserProfile', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='raised_punch_points',
    )
    created_at  = models.DateTimeField(auto_now_add=True)
    status      = models.CharField(max_length=10, choices=STATUS_CHOICES, default=OPEN)

    # The three waiver columns move together and are all null on an open point.
    waived_by   = models.ForeignKey(
        'UserProfile', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='waived_punch_points',
    )
    waived_at   = models.DateTimeField(null=True, blank=True)
    waiver_reason = models.TextField(blank=True, default='')

    # The three closure columns (CL-1) are set together, only with status=Closed -
    # the CHECK below holds that. closed_by is the approver; it stays nullable
    # because a retroactive closure (migration 0111) may find no approver recorded.
    closed_by   = models.ForeignKey(
        'UserProfile', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='closed_punch_points',
    )
    closed_at   = models.DateTimeField(null=True, blank=True)  # the approval instant, not the wall clock of the write
    closure_method = models.CharField(
        max_length=20, choices=CLOSURE_METHOD_CHOICES, blank=True, default='',
    )

    class Meta:
        # Oldest first: a task's punch points read as the history they are, in the
        # order the defects were found.
        ordering = ['created_at', 'pk']
        constraints = [
            # A Closed point always says when and how it was closed, and a point
            # that is not Closed carries no closure columns at all. Without this a
            # waiver racing an approval could leave a row reading Waived with a
            # closer on it - two answers to "why is this no longer open". closed_by
            # is only required to be NULL off Closed: see the field comment.
            models.CheckConstraint(
                condition=(
                    models.Q(status='Closed', closed_at__isnull=False)
                    & ~models.Q(closure_method='')
                ) | (
                    ~models.Q(status='Closed')
                    & models.Q(closed_at__isnull=True, closed_by__isnull=True,
                               closure_method='')
                ),
                name='punchpoint_closure_columns_match_status',
            ),
        ]

    def __str__(self):
        return f"{self.task.task_name} — {self.get_status_display()}: {self.reason[:60]}"

    @property
    def is_open(self):
        return self.status == self.OPEN

    @property
    def is_outstanding(self):
        """Open or Rectified: still counts against COD, HOTO and (visit-raised) approval."""
        return self.status in self.OUTSTANDING


class PunchPointEvent(models.Model):
    """One round of a visit-raised punch point's rectify / re-verify loop (closeout
    step 7b, PP-3 / PP-4). Append-only history: every round is kept, in order.

    THREE ACTIONS, EACH WITH ITS OWN EVIDENCE RULE (the CHECKs below):
        rectified          - the assignee, PM or a coordinator says it is fixed:
                             remark and photo required.
        reverify_accepted  - the re-verifier agrees: photo required (remark optional).
                             The point becomes Closed, method `re_verified`.
        reverify_rejected  - the re-verifier disagrees: reason required (photo
                             optional). The point goes back to Open.

    WRITTEN ONLY BY punch_points.rectify_punch_point(), reverify_accept() and
    reverify_reject(), each under a row lock on the point. A waiver is not a round
    and writes no row here: it is recorded on the PunchPoint itself, as before.

    Only visit-raised points have rows (PP-5: rejection-raised points close on
    resubmit + approval and never enter this loop).
    """

    RECTIFIED         = 'rectified'
    REVERIFY_ACCEPTED = 'reverify_accepted'
    REVERIFY_REJECTED = 'reverify_rejected'
    ACTION_CHOICES = [
        (RECTIFIED,         'Marked rectified'),
        (REVERIFY_ACCEPTED, 'Re-verified: accepted'),
        (REVERIFY_REJECTED, 'Re-verified: rejected'),
    ]

    # PROTECT: this is an accountability record. Only visit-raised points have rows,
    # and their task is already PROTECTed through QaqcVisitAnswer.task, so this never
    # blocks a deletion that could otherwise happen.
    punch_point = models.ForeignKey(
        PunchPoint, on_delete=models.PROTECT, related_name='events',
    )
    action = models.CharField(max_length=20, choices=ACTION_CHOICES)
    actor = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='punch_point_events',
    )
    acted_at = models.DateTimeField(default=timezone.now)  # server time of the round
    remark = models.TextField(blank=True, default='')  # required on rectified / rejected (CHECKs)
    # The photo, stored like QaqcVisitAnswer's: private bills bucket, signed at the click.
    photo_file_name = models.CharField(max_length=255, blank=True, default='')  # original filename
    photo_bucket = models.CharField(max_length=100, blank=True, default='')     # bucket at write time
    photo_path = models.CharField(max_length=500, blank=True, default='')       # path within the bucket
    photo_size_kb = models.PositiveIntegerField(default=0)
    photo_taken_at = models.DateTimeField(null=True, blank=True)  # browser-read EXIF time, as on visits

    class Meta:
        ordering = ['acted_at', 'pk']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(action__in=['rectified', 'reverify_accepted',
                                               'reverify_rejected']),
                name='punchpointevent_action_valid'),
            # The three photo columns are one fact: all set or all blank.
            models.CheckConstraint(
                condition=(models.Q(photo_file_name='', photo_bucket='', photo_path='')
                           | (~models.Q(photo_file_name='') & ~models.Q(photo_bucket='')
                              & ~models.Q(photo_path=''))),
                name='punchpointevent_photo_columns_together'),
            # PP-3: a rectification says what was done and shows it.
            models.CheckConstraint(
                condition=~models.Q(action='rectified')
                          | (~models.Q(remark='') & ~models.Q(photo_path='')),
                name='punchpointevent_rectified_remark_and_photo'),
            # PP-4: an acceptance is evidenced by the verifier's own photo.
            models.CheckConstraint(
                condition=~models.Q(action='reverify_accepted') | ~models.Q(photo_path=''),
                name='punchpointevent_accepted_photo'),
            # PP-4: a rejection says why, so the next rectification knows what to fix.
            models.CheckConstraint(
                condition=~models.Q(action='reverify_rejected') | ~models.Q(remark=''),
                name='punchpointevent_rejected_reason'),
        ]

    def __str__(self):
        return f"{self.get_action_display()} — punch point {self.punch_point_id}"

    @property
    def has_photo(self):
        return bool(self.photo_path)

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'PunchPointEvent is append-only — a recorded round is history; the next '
                'round is a new row.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            'PunchPointEvent is append-only — the rectify / re-verify history is kept.')


class SiteQaqcAssignment(models.Model):
    """The Site Engineer named as one OPEX site's QA/QC engineer, for a dated span
    (closeout step 3, CL-9).

    THE ASSIGNMENT IS THE AUTHORITY (CL-D). permissions.user_is_site_qaqc() reads the
    site's active row and grants that engineer view of the site and the right to
    approve or reject its submitted tasks — nothing else. `UserProfile.is_qaqc` is a
    separate, legacy flag and is not consulted to create or read a row here.

    ONE ACTIVE ROW PER SITE, HISTORY KEPT. Assigning a new engineer ends the current
    row (end_reason `replaced`) and inserts a new one; ending without a successor
    stamps `ended`. Rows are never deleted or re-pointed, so "who was QA/QC on this
    site in March" stays answerable — Final Acceptance (step 8) names the engineer as
    signatory and the dossier (step 9) will read the history.

    WRITTEN BY qaqc_views.assign_site_qaqc() and end_site_qaqc() only. Ending is that
    module's single filter().update(); save() on an existing row and delete() both
    raise. The rules that depend on other rows — OPEX site, an active Site Engineer,
    no task held on the site (CL-A) — are the writer's; the database holds the three
    below.
    """

    END_REPLACED = 'replaced'
    END_ENDED    = 'ended'
    END_REASON_CHOICES = [
        (END_REPLACED, 'Replaced by another engineer'),
        (END_ENDED,    'Ended'),
    ]

    # PROTECT throughout: this is an accountability record. Projects soft-delete, so
    # the project FK never fires in normal operation; a UserProfile named here cannot
    # be hard-deleted without first deciding what happens to the record.
    project = models.ForeignKey(
        Project, on_delete=models.PROTECT, related_name='qaqc_assignments',
    )
    engineer = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='qaqc_site_assignments',
    )
    assigned_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='qaqc_assignments_made',
    )
    assigned_at = models.DateTimeField(default=timezone.now)  # the "from" of the span

    ended_at = models.DateTimeField(null=True, blank=True)  # the "to"; NULL = the active row
    ended_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='qaqc_assignments_ended',
    )
    end_reason = models.CharField(  # replaced (a successor was assigned) or ended (none was)
        max_length=10, choices=END_REASON_CHOICES, blank=True, default='',
    )

    class Meta:
        ordering = ['project', '-assigned_at', '-pk']
        constraints = [
            # One ACTIVE assignment per site. Ended rows are history and unlimited.
            # Backstop for two managers assigning at once: the writer also locks the
            # project row, so this fires only if that lock is ever bypassed.
            models.UniqueConstraint(
                fields=['project'],
                condition=models.Q(ended_at__isnull=True),
                name='uniq_site_qaqc_active'),
            # Ending is when, who and why together, or none of them.
            models.CheckConstraint(
                condition=((models.Q(ended_at__isnull=True)
                            & models.Q(ended_by__isnull=True)
                            & models.Q(end_reason=''))
                           | (models.Q(ended_at__isnull=False)
                              & models.Q(ended_by__isnull=False)
                              & ~models.Q(end_reason=''))),
                name='site_qaqc_end_fields'),
            # A span cannot end before it began.
            models.CheckConstraint(
                condition=(models.Q(ended_at__isnull=True)
                           | models.Q(ended_at__gte=models.F('assigned_at'))),
                name='site_qaqc_ends_after_start'),
        ]

    def __str__(self):
        return f"{self.project.project_id} — QA/QC {self.engineer}"

    @property
    def is_active(self):
        return self.ended_at is None

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'SiteQaqcAssignment is append-only — an assignment is ended through '
                'qaqc_views.end_site_qaqc(), never edited.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            'SiteQaqcAssignment is append-only — an ended assignment stays in history.')


class SitePmAssignment(models.Model):
    """One site's PM for a dated span (rulings PM-2, PM-3).

    HISTORY, NOT AUTHORITY. `Project.assigned_pm` stays the column every access and
    authority check reads (permissions.py); this table only records who held it and
    when. Two readers use a CLOSED row: PM-11 (site_pm.pm_handover_notice, the message
    an outgoing PM sees instead of a 404) and PM-14
    (permissions.user_can_access_program, which ends a Program creator's fallback once
    they have handed the tender over). A closed row may REMOVE access; it never grants
    it. No reader may derive who is PM NOW from this table — `assigned_pm` and the open
    row are written together by one function and must never disagree.

    WRITTEN BY site_pm.change_site_pm() ONLY, which closes the open row and opens the
    next in the same transaction as the `assigned_pm` write. Closing is that function's
    single filter().update(); save() on an existing row and delete() both raise.

    BACKFILLED ROWS (`is_backfilled=True`, migration 0116) carry `valid_from` =
    the site's `created_at`, which is NOT when that PM took over — the PM may have
    been changed any number of times before this table existed, and nothing recorded
    it (HRP-RES-2026-013 is the known case). A backfilled `valid_from` must NEVER be
    shown as "PM since"; it is a lower bound at best.
    """

    # PROTECT throughout, as on SiteQaqcAssignment: an accountability record. Projects
    # soft-delete, so the site FK never fires in normal operation; a UserProfile named
    # here cannot be hard-deleted without first deciding what happens to the record.
    site = models.ForeignKey(
        Project, on_delete=models.PROTECT, related_name='pm_assignments',
    )
    pm = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='pm_site_assignments',
    )
    valid_from = models.DateTimeField(default=timezone.now)  # start of the span; approximate when is_backfilled
    valid_to = models.DateTimeField(null=True, blank=True)  # end of the span; NULL = the PM now
    assigned_by = models.ForeignKey(  # NULL for the Zoho webhook (no human) and for backfilled rows
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='pm_assignments_made',
    )
    reason = models.TextField(blank=True, default='')  # required by the writer on a change, blank on a first assignment
    is_backfilled = models.BooleanField(default=False)  # written by migration 0116, not by a real assignment

    class Meta:
        ordering = ['site', '-valid_from', '-pk']
        constraints = [
            # One open row per site — the database's half of "one PM at a time".
            # Backstop for two Admins changing the PM at once: the writer also locks the
            # project row, so this fires only if that lock is ever bypassed.
            models.UniqueConstraint(
                fields=['site'],
                condition=models.Q(valid_to__isnull=True),
                name='uniq_site_pm_open'),
            # A span cannot end before it began.
            models.CheckConstraint(
                condition=(models.Q(valid_to__isnull=True)
                           | models.Q(valid_to__gte=models.F('valid_from'))),
                name='site_pm_ends_after_start'),
        ]

    def __str__(self):
        return f"{self.site.project_id} — PM {self.pm}"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'SitePmAssignment is append-only — a span is closed through '
                'site_pm.change_site_pm(), never edited.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            'SitePmAssignment is append-only — a closed span stays in history.')


class CodRecord(models.Model):
    """One OPEX site's COD (commercial operation date) as recorded by its PM or a
    coordinator, with the evidence for it (closeout step 4, CL-3).

    THE RECORD DRIVES THE COD MIRROR. An active row reads Done on the site's COD task
    (template code 'COD'); no active row reads Not Started. design_views.sync_cod_mirror()
    derives that from the stored rows and writes it through the single mirror writer —
    nothing else moves the COD task.

    ONE ACTIVE ROW PER SITE, HISTORY KEPT. Withdrawing stamps withdrawn_at / _by / reason
    on the row; a new COD can then be recorded as a new row. Rows are never deleted or
    edited, so "what COD did we tell the client in March, and why was it withdrawn"
    stays answerable for the dossier (step 9).

    WRITTEN BY cod_views.record_cod() and withdraw_cod() only. Withdrawing is that
    module's single filter().update(); save() on an existing row and delete() both
    raise. The rules that depend on other rows — OPEX site, activated (a COD mirror
    exists), no open punch point on the site (CL-2), a manager acting — are the
    writer's; the database holds the constraints below.

    THE PDF IS IN A PRIVATE BUCKET (D-A40, the contractor-bill precedent) and no URL is
    stored: cod_views.cod_record_pdf signs a short-lived link at the moment of the click.
    """

    EVIDENCE_DISCOM_LETTER        = 'discom_letter'
    EVIDENCE_NET_METER            = 'net_meter_installation'
    EVIDENCE_COMMISSIONING_REPORT = 'commissioning_report'
    # CL-3: exactly one of these three. "Commissioning report" is HRPPL's own report.
    EVIDENCE_TYPE_CHOICES = [
        (EVIDENCE_DISCOM_LETTER,        'DISCOM letter'),
        (EVIDENCE_NET_METER,            'Net-meter installation'),
        (EVIDENCE_COMMISSIONING_REPORT, 'Commissioning report'),
    ]

    # PROTECT throughout: an accountability record, the SiteQaqcAssignment reasoning.
    # Projects soft-delete, so the project FK never fires in normal operation.
    project = models.ForeignKey(
        Project, on_delete=models.PROTECT, related_name='cod_records',
    )
    cod_date = models.DateField()  # the COD itself; never after the day it was recorded (writer rule)
    evidence_type = models.CharField(max_length=30, choices=EVIDENCE_TYPE_CHOICES)
    pdf_file_name = models.CharField(max_length=255)   # Original filename, as uploaded
    pdf_bucket    = models.CharField(max_length=100)   # The private SUPABASE_BILLS_BUCKET at write time
    pdf_path      = models.CharField(max_length=500)   # Path within `pdf_bucket`
    pdf_size_kb   = models.PositiveIntegerField(default=0)
    note = models.TextField()  # the PM's mandatory note (CL-3); stored stripped, never blank
    recorded_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='cod_records_made',
    )
    recorded_at = models.DateTimeField(default=timezone.now)

    withdrawn_at = models.DateTimeField(null=True, blank=True)  # NULL = the active row
    withdrawn_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='cod_records_withdrawn',
    )
    withdraw_reason = models.TextField(blank=True, default='')  # mandatory once withdrawn

    class Meta:
        ordering = ['project', '-recorded_at', '-pk']
        constraints = [
            # One ACTIVE record per site. Withdrawn rows are history and unlimited.
            # Backstop for two managers recording at once: the writer also locks the
            # project row, so this fires only if that lock is ever bypassed.
            models.UniqueConstraint(
                fields=['project'],
                condition=models.Q(withdrawn_at__isnull=True),
                name='uniq_cod_record_active'),
            # Withdrawal is when, who and why together, or none of them.
            models.CheckConstraint(
                condition=((models.Q(withdrawn_at__isnull=True)
                            & models.Q(withdrawn_by__isnull=True)
                            & models.Q(withdraw_reason=''))
                           | (models.Q(withdrawn_at__isnull=False)
                              & models.Q(withdrawn_by__isnull=False)
                              & ~models.Q(withdraw_reason=''))),
                name='cod_record_withdraw_fields'),
            # A record cannot be withdrawn before it was made.
            models.CheckConstraint(
                condition=(models.Q(withdrawn_at__isnull=True)
                           | models.Q(withdrawn_at__gte=models.F('recorded_at'))),
                name='cod_record_withdrawn_after_recorded'),
            # CL-3: the note is mandatory. The writer strips it first, so whitespace
            # alone arrives here as '' and is refused.
            models.CheckConstraint(
                condition=~models.Q(note=''),
                name='cod_record_note_required'),
            models.CheckConstraint(
                condition=models.Q(evidence_type__in=[
                    'discom_letter', 'net_meter_installation', 'commissioning_report']),
                name='cod_record_evidence_type_valid'),
            models.CheckConstraint(
                condition=(~models.Q(pdf_file_name='') & ~models.Q(pdf_bucket='')
                           & ~models.Q(pdf_path='')),
                name='cod_record_pdf_required'),
            # "Not in the future" is NOT here: a CHECK against the current date is
            # non-deterministic (SQLite refuses it outright), so the writer holds it.
        ]

    def __str__(self):
        return f"{self.project.project_id} — COD {self.cod_date}"

    @property
    def is_active(self):
        return self.withdrawn_at is None

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'CodRecord is append-only — a COD is withdrawn through '
                'cod_views.withdraw_cod(), never edited.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            'CodRecord is append-only — a withdrawn COD stays in history.')


class ResidentialHandover(models.Model):
    """One Residential site's handover to its customer (OM-R-B1, rulings RR-2 and RR-3):
    the typed commissioning and net-meter dates, the net-meter document, the customer's
    sign-off and the AMC type. O&M equipment, tickets, AMC dues and visits hang off it in
    later batches.

    THE RECORD DRIVES THE CUSTOMER HANDOVER TASK (RR-2). Recording an active row moves the
    site's Customer Handover task (template code CUSTOMER_HANDOVER) to Done; withdrawing it
    moves the task back to In Progress. The human status path refuses that task to and from
    Done for everyone, Admin included, so the task and the record cannot disagree.

    ONE ACTIVE ROW PER SITE, HISTORY KEPT — the CodRecord pattern. Withdrawing stamps
    withdrawn_at / _by / reason; a new handover can then be recorded as a new row. Rows are
    never edited or deleted.

    WRITTEN BY om_residential.record_handover() and withdraw_handover() only; withdrawing is
    that module's single filter().update(). No save() override (OM-R-B1 prompt T2): the
    append-only rule is the writers', and the constraints below are the database's part.
    The rules that depend on other rows — Residential, Active, no open punch point, the
    task not Not Applicable, who is acting — are the writer's, re-checked under its lock.

    BOTH FILES ARE PRIVATE, in the delivery bucket under handover/<project pk>/ (go-ahead
    answer 8). No URL is stored: om_residential.handover_file opens a link signed at the
    click. The bucket is stored per file so a later bucket rename never redirects it.
    """

    # The task the record drives (RR-2): found by its template code, the stable identity;
    # the name is only the views.py rung's zero-query pre-filter. The name is reserved
    # (permissions.reserved_task_names: INVOICE_DUE_TRIGGERS), so no task can be renamed
    # to it or added under it, and the Customer Handover task cannot be renamed away.
    TASK_CODE = 'CUSTOMER_HANDOVER'
    TASK_NAME = 'Customer Handover'

    AMC_NONE          = 'none'
    AMC_PAID          = 'paid'
    AMC_COMPLIMENTARY = 'complimentary'
    AMC_TYPE_CHOICES = [
        (AMC_NONE,          'No AMC'),
        (AMC_PAID,          'Paid AMC'),
        (AMC_COMPLIMENTARY, 'Complimentary AMC'),
    ]

    # PROTECT throughout: an accountability record, the CodRecord reasoning. Projects
    # soft-delete, so the project FK never fires in normal operation.
    project = models.ForeignKey(
        Project, on_delete=models.PROTECT, related_name='residential_handovers',
    )
    commissioning_date = models.DateField()  # typed by the recorder; never in the future (writer rule)
    net_meter_date     = models.DateField()  # the DISCOM net-meter installation date; never in the future
    # True when the date was submitted unchanged from the RR-3 pre-fill — the day someone
    # clicked the task Done, not a confirmed date. Decided on the server at submit time by
    # comparing with the pre-fill it computes itself; no hidden field is trusted.
    commissioning_date_prefilled = models.BooleanField(default=False)
    net_meter_date_prefilled     = models.BooleanField(default=False)

    net_meter_document_name   = models.CharField(max_length=255)  # original filename, as uploaded
    net_meter_document_bucket = models.CharField(max_length=100)  # SUPABASE_DELIVERY_BUCKET at write time
    net_meter_document_path   = models.CharField(max_length=500)  # handover/<project pk>/<uuid>.<ext>

    customer_rep_name = models.CharField(max_length=200)  # who signed for the customer; stored stripped
    customer_signed_sheet_name   = models.CharField(max_length=255)  # original filename, as uploaded
    customer_signed_sheet_bucket = models.CharField(max_length=100)  # SUPABASE_DELIVERY_BUCKET at write time
    customer_signed_sheet_path   = models.CharField(max_length=500)  # handover/<project pk>/<uuid>.<ext>

    amc_type  = models.CharField(max_length=20, choices=AMC_TYPE_CHOICES)
    amc_start = models.DateField(null=True, blank=True)  # set exactly when amc_type is not 'none'
    amc_end   = models.DateField(null=True, blank=True)  # after amc_start; set exactly when amc_type is not 'none'

    note = models.TextField(blank=True, default='')  # optional; stored stripped
    recorded_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='residential_handovers_made',
    )
    recorded_at = models.DateTimeField(default=timezone.now)

    withdrawn_at = models.DateTimeField(null=True, blank=True)  # NULL = the active row
    withdrawn_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='residential_handovers_withdrawn',
    )
    withdraw_reason = models.TextField(blank=True, default='')  # mandatory once withdrawn

    class Meta:
        ordering = ['project', '-recorded_at', '-pk']
        constraints = [
            # One ACTIVE record per site; withdrawn rows are history and unlimited.
            # Backstop for two people recording at once: the writer also locks the
            # project row, so this fires only if that lock is ever bypassed.
            models.UniqueConstraint(
                fields=['project'],
                condition=models.Q(withdrawn_at__isnull=True),
                name='uniq_residential_handover_active'),
            # Withdrawal is when, who and why together, or none of them.
            models.CheckConstraint(
                condition=((models.Q(withdrawn_at__isnull=True)
                            & models.Q(withdrawn_by__isnull=True)
                            & models.Q(withdraw_reason=''))
                           | (models.Q(withdrawn_at__isnull=False)
                              & models.Q(withdrawn_by__isnull=False)
                              & ~models.Q(withdraw_reason=''))),
                name='residential_handover_withdraw_fields'),
            models.CheckConstraint(
                condition=(models.Q(withdrawn_at__isnull=True)
                           | models.Q(withdrawn_at__gte=models.F('recorded_at'))),
                name='residential_handover_withdrawn_after_recorded'),
            # RR-2: no AMC means no dates; a paid or complimentary AMC has both, and the
            # end is after the start.
            models.CheckConstraint(
                condition=((models.Q(amc_type='none')
                            & models.Q(amc_start__isnull=True)
                            & models.Q(amc_end__isnull=True))
                           | (models.Q(amc_type__in=['paid', 'complimentary'])
                              & models.Q(amc_start__isnull=False)
                              & models.Q(amc_end__isnull=False)
                              & models.Q(amc_end__gt=models.F('amc_start')))),
                name='residential_handover_amc_dates'),
            # RR-2: both files and the customer's representative are mandatory (B1-P5).
            models.CheckConstraint(
                condition=(~models.Q(net_meter_document_name='')
                           & ~models.Q(net_meter_document_bucket='')
                           & ~models.Q(net_meter_document_path='')
                           & ~models.Q(customer_signed_sheet_name='')
                           & ~models.Q(customer_signed_sheet_bucket='')
                           & ~models.Q(customer_signed_sheet_path='')),
                name='residential_handover_files_required'),
            models.CheckConstraint(
                condition=~models.Q(customer_rep_name=''),
                name='residential_handover_customer_rep_required'),
            # "Not in the future" is NOT here, as on CodRecord: a CHECK against the
            # current date is non-deterministic, so the writer holds it.
        ]

    def __str__(self):
        return f"{self.project.project_id} — handover {self.commissioning_date}"

    @property
    def is_active(self):
        return self.withdrawn_at is None

    @property
    def has_amc(self):
        return self.amc_type != self.AMC_NONE


class ResidentialEquipmentUpload(models.Model):
    """One accepted Excel upload to a Residential site's equipment register (OM-R-B2,
    B2-P6): who, when, the file's name and how many items it added. The file itself is
    parsed in memory and never stored.

    A REFUSED FILE LEAVES NO ROW. The upload is all-or-nothing in one transaction, so a
    row here always means `rows_added` items exist with upload pointing at it.

    WRITTEN BY om_equipment.import_equipment() only; append-only, no save() override.
    """
    # PROTECT throughout: an accountability record. Projects soft-delete.
    project = models.ForeignKey(
        Project, on_delete=models.PROTECT, related_name='residential_equipment_uploads')
    uploaded_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT,
        related_name='residential_equipment_uploads_made')
    uploaded_at = models.DateTimeField(default=timezone.now)
    filename = models.CharField(max_length=255)  # as uploaded, for the person reading the register
    rows_added = models.PositiveIntegerField()  # items created by this file; never 0 (refused files write nothing)

    class Meta:
        ordering = ['project', '-uploaded_at', '-pk']
        constraints = [
            models.CheckConstraint(condition=models.Q(rows_added__gte=1),
                                   name='residential_equipment_upload_rows_added'),
            models.CheckConstraint(condition=~models.Q(filename=''),
                                   name='residential_equipment_upload_filename'),
        ]

    def __str__(self):
        return f"{self.project.project_id} — {self.filename} ({self.rows_added})"


class Pallet(models.Model):
    """One supplier pallet of modules delivered to a RESCO (OPEX) site (WRN-B1, WR3): the
    printed sheet's facts, and through ResidentialEquipment.pallet one register row per
    serial on it.

    HU NUMBER. The supplier's pallet number. Unique among a site's ACTIVE pallets only,
    never globally (WR3): a voided pallet's number is free again, and the same number may
    appear on another site. `hu_normalised` uses the serials' rule (normalise_serial), so
    "HU 123" and "hu123" are one pallet.

    THREE REASONS, EACH WITH ONE USE. `on_behalf_reason` when SCM adds in place of the
    site team; `backfill_note` when a manager or Admin adds with no challan;
    `shortfall_reason` when fewer serials were entered than the sheet prints. The writer
    refuses a reason given where it is not used, so nothing typed is dropped silently.

    AUDIT TRAIL: this row and its items (who, when, why). There are no change rows for an
    add or a void: ResidentialEquipmentChange records field edits only.

    CORRECTIONS (WR4). Never edited, moved or deleted: voided with a note, which voids its
    active items in the same transaction, and added again.

    WRITTEN BY equipment_pallets' writers only (add_pallet, void_pallet). No save()
    override. The sheet photo columns are empty until WRN-B3 writes them.
    """
    # PROTECT throughout: an accountability record; projects soft-delete.
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name='pallets')
    challan = models.ForeignKey(
        DeliveryChallan, on_delete=models.PROTECT, null=True, blank=True,
        related_name='pallets')  # NULL only on a manager's or Admin's backfill (CHECK below)
    grn = models.ForeignKey(
        GoodsReceipt, on_delete=models.PROTECT, null=True, blank=True,
        related_name='pallets')  # optional; always a receipt of `challan` (writer rule)
    hu_number = models.CharField(max_length=100)      # as typed, trimmed; for display
    hu_normalised = models.CharField(max_length=100)  # normalise_serial(hu_number); the uniqueness key
    item_code = models.CharField(max_length=64, blank=True, default='')  # the supplier's code on the sheet, not our catalogue's
    model = models.CharField(max_length=120)
    watts = models.PositiveIntegerField()               # Wp of one module; copied to each item's rating
    printed_count = models.PositiveSmallIntegerField()  # modules the sheet says are on the pallet, not how many were entered
    shortfall_reason = models.TextField(blank=True, default='')  # set exactly when fewer serials than printed_count were entered
    on_behalf_reason = models.TextField(blank=True, default='')  # SCM's reason for adding in place of the site team
    backfill_note = models.TextField(blank=True, default='')     # why there is no challan

    # WR3a: the sheet's photo belongs to the pallet, never to the receipt documents.
    # Private: no URL is stored, a link is signed at the click.
    sheet_photo_name = models.CharField(max_length=255, blank=True, default='')    # as uploaded; never used in the path
    sheet_photo_bucket = models.CharField(max_length=100, blank=True, default='')  # SUPABASE_DELIVERY_BUCKET at write time
    sheet_photo_path = models.CharField(max_length=500, blank=True, default='')    # <project_id>/pallet-sheet/<uuid>.<ext>
    sheet_photo_mime = models.CharField(max_length=100, blank=True, default='')    # the checked type, not the browser's claim
    sheet_photo_size = models.PositiveIntegerField(null=True, blank=True)          # bytes
    sheet_photo_uploaded_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='pallet_sheet_photos_uploaded')
    sheet_photo_uploaded_at = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='pallets_added')
    created_at = models.DateTimeField(default=timezone.now)
    voided_at = models.DateTimeField(null=True, blank=True)  # NULL = active
    voided_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='pallets_voided')
    void_note = models.TextField(blank=True, default='')  # mandatory once voided

    class Meta:
        ordering = ['project', 'created_at', 'pk']
        constraints = [
            # WR3: per site, among active pallets. The writer pre-checks to name the
            # pallet; this is the backstop.
            models.UniqueConstraint(
                fields=['project', 'hu_normalised'],
                condition=models.Q(voided_at__isnull=True),
                name='uniq_pallet_active_hu_per_site'),
            models.CheckConstraint(
                condition=~models.Q(hu_number='') & ~models.Q(hu_normalised=''),
                name='pallet_hu_required'),
            models.CheckConstraint(condition=models.Q(printed_count__gte=1),
                                   name='pallet_printed_count'),
            models.CheckConstraint(condition=models.Q(watts__gt=0), name='pallet_watts'),
            models.CheckConstraint(
                condition=models.Q(grn__isnull=True) | models.Q(challan__isnull=False),
                name='pallet_grn_needs_challan'),
            # A pallet that names no delivery says why.
            models.CheckConstraint(
                condition=models.Q(challan__isnull=False) | ~models.Q(backfill_note=''),
                name='pallet_challan_or_backfill_note'),
            # Void is when, who and why together, or none of them.
            models.CheckConstraint(
                condition=((models.Q(voided_at__isnull=True)
                            & models.Q(voided_by__isnull=True)
                            & models.Q(void_note=''))
                           | (models.Q(voided_at__isnull=False)
                              & models.Q(voided_by__isnull=False)
                              & ~models.Q(void_note=''))),
                name='pallet_void_fields'),
            # The photo is all of its columns, or none of them.
            models.CheckConstraint(
                condition=((models.Q(sheet_photo_name='', sheet_photo_bucket='',
                                     sheet_photo_path='', sheet_photo_mime='')
                            & models.Q(sheet_photo_size__isnull=True)
                            & models.Q(sheet_photo_uploaded_by__isnull=True)
                            & models.Q(sheet_photo_uploaded_at__isnull=True))
                           | (~models.Q(sheet_photo_name='')
                              & ~models.Q(sheet_photo_bucket='')
                              & ~models.Q(sheet_photo_path='')
                              & ~models.Q(sheet_photo_mime='')
                              & models.Q(sheet_photo_size__isnull=False)
                              & models.Q(sheet_photo_uploaded_by__isnull=False)
                              & models.Q(sheet_photo_uploaded_at__isnull=False))),
                name='pallet_sheet_photo_fields'),
        ]

    def __str__(self):
        return f"{self.project.project_id} — pallet {self.hu_number}"

    @property
    def is_active(self):
        return self.voided_at is None


class ResidentialEquipment(models.Model):
    """One installed item at a Residential site — a panel, inverter, meter, battery or
    other item, by serial (OM-R-B2; rulings RR-5, B2-P1 to B2-P8). B3's warranty tickets
    claim against a row here.

    ANCHORED ON THE PROJECT, NOT THE HANDOVER (B2-P1). The register is filled before or
    after the handover is recorded, and a withdrawn and re-recorded handover leaves every
    row untouched.

    WARRANTY START IS COMPUTED, NOT COPIED (B2-P2). Only `warranty_start_override` is
    stored. The effective start is the override if set, else the site's ACTIVE
    ResidentialHandover.commissioning_date, else none — om_equipment.warranty_start().
    Recording, withdrawing or re-recording a handover therefore changes every item's start
    at once with no write here.

    SERIALS (B2-P5). `serial` keeps what was typed (trimmed); `serial_normalised` is the
    writer's normalise_serial() of it (upper-case, every space removed) and is what the
    partial unique below compares: among ACTIVE items of the same type, across all sites.
    A voided item's serial is free again.

    CORRECTIONS (B2-P8). Make, model, rating, the two warranty periods, the override and
    the note are edited in place, each changed field writing a ResidentialEquipmentChange.
    Type, meter kind and serial are not editable: the item is voided (note required) and
    added again. Never hard-deleted.

    ONE REGISTER FOR EVERY SITE TYPE (WRN-B1, WR1). The class keeps its name, but a RESCO
    (OPEX) site's modules are here too, each with the `pallet` it came on and a `status`.
    Residential rows leave both NULL and no Residential screen reads them.

    WRITTEN BY om_equipment's writers on Residential sites (add_equipment,
    import_equipment, edit_equipment, void_equipment) and equipment_pallets' writers on
    RESCO sites (add_pallet, void_pallet, void_opex_item). No save() override; the constraints below are the
    database's part, and the cross-row rules (the site may take items, who is acting) are
    the writers'.
    """

    PANEL    = 'panel'
    INVERTER = 'inverter'
    METER    = 'meter'
    BATTERY  = 'battery'
    OTHER    = 'other'
    TYPE_CHOICES = [
        (PANEL,    'Panel'),
        (INVERTER, 'Inverter'),
        (METER,    'Meter'),
        (BATTERY,  'Battery'),
        (OTHER,    'Other'),
    ]
    METER_NET        = 'net'
    METER_GENERATION = 'generation'
    METER_KIND_CHOICES = [
        (METER_NET,        'Net meter'),
        (METER_GENERATION, 'Generation meter'),
    ]
    STATUS_RECEIVED  = 'received'
    STATUS_INSTALLED = 'installed'
    STATUS_CHOICES = [
        (STATUS_RECEIVED,  'Received'),
        (STATUS_INSTALLED, 'Installed'),
    ]
    #: B2-P3: the types that carry a rating, and its unit. Meters and "other" carry none.
    RATING_UNITS = {PANEL: 'Wp', INVERTER: 'kW', BATTERY: 'kWh'}
    #: Answer 9: both warranty periods are whole years in this range.
    WARRANTY_YEARS_MIN = 1
    WARRANTY_YEARS_MAX = 40

    # PROTECT throughout: an accountability record; projects soft-delete.
    project = models.ForeignKey(
        Project, on_delete=models.PROTECT, related_name='residential_equipment')
    item_type = models.CharField(max_length=20, choices=TYPE_CHOICES)
    meter_kind = models.CharField(max_length=20, choices=METER_KIND_CHOICES, blank=True,
                                  default='')  # set exactly when item_type is meter (answer 8)
    make = models.CharField(max_length=120, blank=True, default='')
    model = models.CharField(max_length=120, blank=True, default='')
    serial = models.CharField(max_length=100)  # as typed, trimmed; required for every type (answer 6)
    serial_normalised = models.CharField(max_length=100)  # normalise_serial(serial); the uniqueness key
    rating = models.DecimalField(max_digits=8, decimal_places=2, null=True,
                                 blank=True)  # panel Wp, inverter kW, battery kWh (RATING_UNITS); blank for meter/other
    warranty_years = models.PositiveSmallIntegerField(null=True, blank=True)  # NULL shows "Warranty period not entered"
    performance_warranty_years = models.PositiveSmallIntegerField(
        null=True, blank=True)  # panels only
    warranty_start_override = models.DateField(
        null=True, blank=True)  # NULL = start at the active handover's commissioning date (B2-P2)
    note = models.TextField(blank=True, default='')  # required for "other", where it is the description (answer 7)
    created_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='residential_equipment_added')
    created_at = models.DateTimeField(default=timezone.now)
    upload = models.ForeignKey(
        ResidentialEquipmentUpload, on_delete=models.PROTECT, null=True, blank=True,
        related_name='items')  # NULL = added one at a time
    pallet = models.ForeignKey(
        Pallet, on_delete=models.PROTECT, null=True, blank=True,
        related_name='items')  # the pallet it was delivered on (WRN-B1); NULL on every Residential row
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, null=True,
        blank=True)  # NULL = not tracked (every Residential row, WR3b); pallet adds set 'received'
    voided_at = models.DateTimeField(null=True, blank=True)  # NULL = active
    voided_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='residential_equipment_voided')
    void_note = models.TextField(blank=True, default='')  # mandatory once voided

    class Meta:
        ordering = ['project', 'item_type', 'serial_normalised', 'pk']
        constraints = [
            # B2-P5: one ACTIVE item per (type, normalised serial) across ALL sites. The
            # writers pre-check to name the other site; this is the backstop for two
            # people adding the same serial at once.
            models.UniqueConstraint(
                fields=['item_type', 'serial_normalised'],
                condition=models.Q(voided_at__isnull=True),
                name='uniq_residential_equipment_active_serial'),
            models.CheckConstraint(
                condition=models.Q(item_type__in=['panel', 'inverter', 'meter', 'battery',
                                                  'other']),
                name='residential_equipment_type_valid'),
            models.CheckConstraint(
                condition=~models.Q(serial='') & ~models.Q(serial_normalised=''),
                name='residential_equipment_serial_required'),
            # WR3b: NULL is "not tracked", never ''.
            models.CheckConstraint(
                condition=(models.Q(status__isnull=True)
                           | models.Q(status__in=['received', 'installed'])),
                name='residential_equipment_status_valid'),
            # Void is when, who and why together, or none of them (B2-P8).
            models.CheckConstraint(
                condition=((models.Q(voided_at__isnull=True)
                            & models.Q(voided_by__isnull=True)
                            & models.Q(void_note=''))
                           | (models.Q(voided_at__isnull=False)
                              & models.Q(voided_by__isnull=False)
                              & ~models.Q(void_note=''))),
                name='residential_equipment_void_fields'),
            # Answer 8: a meter names its kind; nothing else has one.
            models.CheckConstraint(
                condition=((models.Q(item_type='meter')
                            & models.Q(meter_kind__in=['net', 'generation']))
                           | (~models.Q(item_type='meter') & models.Q(meter_kind=''))),
                name='residential_equipment_meter_kind'),
            # B2-P3: a performance warranty is a panel's.
            models.CheckConstraint(
                condition=(models.Q(performance_warranty_years__isnull=True)
                           | models.Q(item_type='panel')),
                name='residential_equipment_performance_panels_only'),
            # Answer 7: "other" says what it is in the note.
            models.CheckConstraint(
                condition=~models.Q(item_type='other') | ~models.Q(note=''),
                name='residential_equipment_other_described'),
            # B2-P3: meters and "other" carry no rating; a rating is positive.
            models.CheckConstraint(
                condition=(models.Q(rating__isnull=True)
                           | (models.Q(item_type__in=['panel', 'inverter', 'battery'])
                              & models.Q(rating__gt=0))),
                name='residential_equipment_rating'),
            # Answer 9: whole years 1..40 when entered.
            models.CheckConstraint(
                condition=(models.Q(warranty_years__isnull=True)
                           | models.Q(warranty_years__gte=1, warranty_years__lte=40)),
                name='residential_equipment_warranty_years'),
            models.CheckConstraint(
                condition=(models.Q(performance_warranty_years__isnull=True)
                           | models.Q(performance_warranty_years__gte=1,
                                      performance_warranty_years__lte=40)),
                name='residential_equipment_performance_years'),
            # "Not in the future" for the override is the writers' (a CHECK against the
            # current date is non-deterministic); the 2020 floor is fixed, so it is here.
            models.CheckConstraint(
                condition=(models.Q(warranty_start_override__isnull=True)
                           | models.Q(warranty_start_override__gte=date(2020, 1, 1))),
                name='residential_equipment_override_floor'),
        ]

    def __str__(self):
        return f"{self.project.project_id} — {self.item_type} {self.serial}"

    @staticmethod
    def normalise_serial(text):
        """B2-P5: trimmed, upper-case, every whitespace character removed — so 'ab 12',
        ' AB12 ' and 'Ab\\t12' are one serial."""
        return ''.join((text or '').split()).upper()

    @property
    def is_active(self):
        return self.voided_at is None

    @property
    def type_label(self):
        """'Net meter' / 'Generation meter' for a meter, else the type's label."""
        if self.item_type == self.METER:
            return self.get_meter_kind_display()
        return self.get_item_type_display()

    @property
    def rating_unit(self):
        return self.RATING_UNITS.get(self.item_type, '')


class ResidentialEquipmentChange(models.Model):
    """One field of a ResidentialEquipment row edited in place (B2-P8): which field, the
    old and new value as text, who and when. Void is not a change row (answer 12): it
    lives on the item itself.

    WRITTEN BY om_equipment.edit_equipment() only, one row per field that changed, in the
    same transaction as the edit; append-only.
    """
    #: The fields an edit may change (B2-P8). Type, meter kind and serial are not here:
    #: those are corrected by voiding and adding again.
    EDITABLE_FIELDS = ('make', 'model', 'rating', 'warranty_years',
                       'performance_warranty_years', 'warranty_start_override', 'note')

    equipment = models.ForeignKey(ResidentialEquipment, on_delete=models.PROTECT,
                                  related_name='changes')
    field = models.CharField(max_length=40)  # one of EDITABLE_FIELDS
    old_value = models.TextField(blank=True, default='')  # '' = was blank; dates ISO, numbers as stored
    new_value = models.TextField(blank=True, default='')
    changed_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT,
        related_name='residential_equipment_changes_made')
    changed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['equipment', '-changed_at', '-pk']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(field__in=['make', 'model', 'rating', 'warranty_years',
                                              'performance_warranty_years',
                                              'warranty_start_override', 'note']),
                name='residential_equipment_change_field'),
            # A row records a change; an unchanged value is not one.
            models.CheckConstraint(
                condition=~models.Q(old_value=models.F('new_value')),
                name='residential_equipment_change_differs'),
        ]

    #: The words the register shows for each field.
    FIELD_LABELS = {'make': 'Make', 'model': 'Model', 'rating': 'Rating',
                    'warranty_years': 'Warranty years',
                    'performance_warranty_years': 'Performance warranty years',
                    'warranty_start_override': 'Warranty start', 'note': 'Note'}

    def __str__(self):
        return f"{self.equipment_id} {self.field}: {self.old_value!r} -> {self.new_value!r}"

    @property
    def field_label(self):
        return self.FIELD_LABELS.get(self.field, self.field)


# ---------------------------------------------------------------------------
# OM-R-B3a — Residential O&M tickets (RR-4, RR-6; docs/om-r-b3a-preflight-answers.md)
# ---------------------------------------------------------------------------

#: The three priorities, shared by OMPriorityTarget and ResidentialTicket (B3a-P3).
OM_PRIORITY_HIGH   = 'high'
OM_PRIORITY_MEDIUM = 'medium'
OM_PRIORITY_LOW    = 'low'
OM_PRIORITY_CHOICES = [
    (OM_PRIORITY_HIGH,   'High'),
    (OM_PRIORITY_MEDIUM, 'Medium'),
    (OM_PRIORITY_LOW,    'Low'),
]


class OMPriorityTarget(models.Model):
    """The response-time target for one ticket priority (B3a-P3): how many hours after a
    ticket is raised it must be attended. One row per priority, seeded by migration 0169
    with the placeholder values High 24, Medium 72, Low 168 (7 days).

    EDITED ON ONE SCREEN (om_tickets.ticket_targets) by the O&M head, role Admin and role
    CEO (permissions.user_can_edit_om_targets). A seeded row has updated_by NULL, which the
    screen shows as "placeholder" until someone saves a value.

    A TICKET SNAPSHOTS ITS TARGET when raised (ResidentialTicket.target_hours and
    response_due_at), so editing a row here never rewrites any ticket's history.

    WRITTEN BY the seed migration and om_tickets.save_targets() only.
    """
    priority = models.CharField(max_length=10, choices=OM_PRIORITY_CHOICES, unique=True)
    hours = models.PositiveIntegerField()  # response target in hours; > 0
    updated_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_priority_targets_set')  # NULL = the seeded placeholder, never edited
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['hours', 'pk']
        constraints = [
            models.CheckConstraint(condition=models.Q(hours__gt=0),
                                   name='om_priority_target_hours_positive'),
            models.CheckConstraint(
                condition=models.Q(priority__in=['high', 'medium', 'low']),
                name='om_priority_target_priority_valid'),
        ]

    def __str__(self):
        return f"{self.get_priority_display()}: {self.hours} h"

    @property
    def is_placeholder(self):
        return self.updated_by_id is None


class ResidentialTicket(models.Model):
    """One customer complaint on a Residential site after handover (OM-R-B3a, RR-6): what
    is wrong, how urgent, who is attending it, and how it was closed.

    STATES (B3a-P5). Open (unassigned) -> Assigned -> In progress -> Closed; Closed can be
    reopened, back to Assigned with the same Site Engineer, or to Open when that person is
    no longer an active Site Engineer (answer 6). Open, Assigned or In progress can be
    Cancelled (raised in error, with a note). Nothing is hard-deleted.

    RESPONSE (B3a-P4, answers 7-9). `target_hours` is the priority's OMPriorityTarget at
    the moment of raising, and `response_due_at` = raised_at + target_hours, both
    snapshots. `attended_at` is set ONCE: the first start, or a close before any start; a
    reopen keeps it. Resolution is measured from raised_at to the latest closed_at.

    AUTHORITY COMES FROM THE ASSIGNMENT (RR-4, answer Q1 (c)). An assigned Site Engineer
    acts on this ticket through the ticket pages only; the assignment opens no view of the
    site and no work gate (permissions.user_can_act_on_om_ticket).

    WRITTEN BY om_tickets' writers only (raise, assign, start, add update, close, reopen,
    cancel), each locking this row and writing a ResidentialTicketEvent in the same
    transaction. No save() override, no signals; the constraints below are the database's
    part, and the cross-row rules (the site is a candidate, who is acting) are the
    writers'.
    """

    OPEN        = 'open'
    ASSIGNED    = 'assigned'
    IN_PROGRESS = 'in_progress'
    CLOSED      = 'closed'
    CANCELLED   = 'cancelled'
    STATUS_CHOICES = [
        (OPEN,        'Open'),
        (ASSIGNED,    'Assigned'),
        (IN_PROGRESS, 'In progress'),
        (CLOSED,      'Closed'),
        (CANCELLED,   'Cancelled'),
    ]
    #: Not yet finished: may be assigned, cancelled; counted as "open" on the card.
    LIVE_STATUSES = (OPEN, ASSIGNED, IN_PROGRESS)
    #: Held by a Site Engineer: assigned_to is required in these.
    HELD_STATUSES = (ASSIGNED, IN_PROGRESS)

    CATEGORY_NO_GENERATION  = 'no_generation'
    CATEGORY_LOW_GENERATION = 'low_generation'
    CATEGORY_DAMAGE         = 'damage'
    CATEGORY_NET_METER      = 'net_meter_billing'
    CATEGORY_OTHER          = 'other'
    CATEGORY_CHOICES = [
        (CATEGORY_NO_GENERATION,  'No generation'),
        (CATEGORY_LOW_GENERATION, 'Low generation'),
        (CATEGORY_DAMAGE,         'Damage'),
        (CATEGORY_NET_METER,      'Net meter or billing'),
        (CATEGORY_OTHER,          'Other'),
    ]

    # OM-R-B6b (answer 5): where the ticket came from. 'visit' tickets are raised by
    # om_tickets.raise_ticket_from_visit() when a maintenance visit has "No" answers; the
    # ResidentialVisit that raised one points at it (ResidentialVisit.ticket).
    SOURCE_MANUAL = 'manual'
    SOURCE_VISIT  = 'visit'
    SOURCE_CHOICES = [
        (SOURCE_MANUAL, 'Raised by staff'),
        (SOURCE_VISIT,  'From visit'),
    ]

    # PROTECT throughout: an accountability record; projects soft-delete.
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name='om_tickets')
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES,
                              default=SOURCE_MANUAL)  # 'visit' = raised by a visit's No answers (B6b-P8)
    category = models.CharField(max_length=30, choices=CATEGORY_CHOICES)
    priority = models.CharField(max_length=10, choices=OM_PRIORITY_CHOICES)
    description = models.TextField()  # required; stored stripped
    customer_contact_name = models.CharField(max_length=200, blank=True,
                                             default='')  # as reported; optional
    customer_contact_phone = models.CharField(max_length=20, blank=True,
                                              default='')  # as reported; optional
    reported_on = models.DateField()  # the day the customer reported it; may precede the handover
    raised_on = models.DateField()  # IST date of raised_at, set by the writer (answer 10)
    raised_by = models.ForeignKey('UserProfile', on_delete=models.PROTECT,
                                  related_name='om_tickets_raised')
    raised_at = models.DateTimeField(default=timezone.now)
    target_hours = models.PositiveIntegerField()  # OMPriorityTarget.hours when raised (snapshot)
    response_due_at = models.DateTimeField()  # raised_at + target_hours (snapshot, answer 9)

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=OPEN)
    assigned_to = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_tickets_assigned')  # the Site Engineer holding it; kept on close/cancel as history
    attended_at = models.DateTimeField(null=True, blank=True)  # first start or close; never reset (answer 7)
    attended_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_tickets_attended')

    closed_at = models.DateTimeField(null=True, blank=True)  # the LATEST close; cleared on reopen
    closed_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_tickets_closed')
    close_remark = models.TextField(blank=True, default='')  # required while Closed

    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_tickets_cancelled')
    cancel_note = models.TextField(blank=True, default='')  # required while Cancelled

    class Meta:
        ordering = ['-raised_at', '-pk']
        indexes = [
            # The assigned Site Engineer's "My O&M tickets" and the per-ticket authority.
            models.Index(fields=['assigned_to', 'status'], name='om_ticket_assignee_status'),
            # The card's and the O&M list's per-site counts.
            models.Index(fields=['project', 'status'], name='om_ticket_project_status'),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=['open', 'assigned', 'in_progress', 'closed',
                                               'cancelled']),
                name='om_ticket_status_valid'),
            models.CheckConstraint(
                condition=models.Q(category__in=['no_generation', 'low_generation', 'damage',
                                                 'net_meter_billing', 'other']),
                name='om_ticket_category_valid'),
            models.CheckConstraint(
                condition=models.Q(priority__in=['high', 'medium', 'low']),
                name='om_ticket_priority_valid'),
            models.CheckConstraint(condition=models.Q(source__in=['manual', 'visit']),
                                   name='om_ticket_source_valid'),
            models.CheckConstraint(condition=~models.Q(description=''),
                                   name='om_ticket_description_required'),
            models.CheckConstraint(condition=models.Q(target_hours__gt=0),
                                   name='om_ticket_target_hours_positive'),
            models.CheckConstraint(
                condition=models.Q(response_due_at__gt=models.F('raised_at')),
                name='om_ticket_due_after_raised'),
            # Answer 10: a plain date comparison; the writer sets raised_on to the IST day.
            models.CheckConstraint(
                condition=models.Q(reported_on__lte=models.F('raised_on')),
                name='om_ticket_reported_not_after_raised'),
            # B3a-P5: Open means unassigned; Assigned and In progress name the holder.
            models.CheckConstraint(
                condition=(~models.Q(status='open') | models.Q(assigned_to__isnull=True)),
                name='om_ticket_open_unassigned'),
            models.CheckConstraint(
                condition=(~models.Q(status__in=['assigned', 'in_progress'])
                           | models.Q(assigned_to__isnull=False)),
                name='om_ticket_held_has_assignee'),
            # Attended is when and who together; never before the raise (B3a-P4).
            models.CheckConstraint(
                condition=((models.Q(attended_at__isnull=True)
                            & models.Q(attended_by__isnull=True))
                           | (models.Q(attended_at__isnull=False)
                              & models.Q(attended_by__isnull=False)
                              & models.Q(attended_at__gte=models.F('raised_at')))),
                name='om_ticket_attended_fields'),
            # Started or closed means attended (a close before any start counts, answer 15).
            models.CheckConstraint(
                condition=(~models.Q(status__in=['in_progress', 'closed'])
                           | models.Q(attended_at__isnull=False)),
                name='om_ticket_worked_is_attended'),
            # Closed is when, who and the remark together, and only while Closed (a reopen
            # clears them; the event rows keep every close).
            models.CheckConstraint(
                condition=((models.Q(status='closed')
                            & models.Q(closed_at__isnull=False)
                            & models.Q(closed_by__isnull=False)
                            & ~models.Q(close_remark='')
                            & models.Q(closed_at__gte=models.F('raised_at')))
                           | (~models.Q(status='closed')
                              & models.Q(closed_at__isnull=True)
                              & models.Q(closed_by__isnull=True)
                              & models.Q(close_remark=''))),
                name='om_ticket_close_fields'),
            # Cancelled is when, who and the note together, and only while Cancelled.
            models.CheckConstraint(
                condition=((models.Q(status='cancelled')
                            & models.Q(cancelled_at__isnull=False)
                            & models.Q(cancelled_by__isnull=False)
                            & ~models.Q(cancel_note='')
                            & models.Q(cancelled_at__gte=models.F('raised_at')))
                           | (~models.Q(status='cancelled')
                              & models.Q(cancelled_at__isnull=True)
                              & models.Q(cancelled_by__isnull=True)
                              & models.Q(cancel_note=''))),
                name='om_ticket_cancel_fields'),
        ]

    def __str__(self):
        return f"{self.project.project_id} — ticket {self.pk} ({self.status})"

    @property
    def is_live(self):
        return self.status in self.LIVE_STATUSES


class ResidentialTicketEvent(models.Model):
    """One thing that happened to a ResidentialTicket (B3a-P5): its raise, every
    assignment, start, update, close, reopen and cancel — from, to, who, when, the note,
    and for (re)assignments the Site Engineer given it and the one it was taken from.

    `assignee` on assign / reassign events is also what makes a ticket readable to every
    Site Engineer who ever held it (answer 3: "assigned or any previous SE").

    OM-R-B6b (B6b-P9, answer 15): a 'priority' event records a staff priority change with
    the old and new priority and response due time. `due_kept` is True when the ticket was
    already attended: its response was measured, so target and due stayed as they were.

    WRITTEN BY om_tickets' writers only, in the same transaction as the ticket change;
    append-only.
    """
    RAISE    = 'raise'
    ASSIGN   = 'assign'
    REASSIGN = 'reassign'
    START    = 'start'
    UPDATE   = 'update'
    CLOSE    = 'close'
    REOPEN   = 'reopen'
    CANCEL   = 'cancel'
    PRIORITY = 'priority'
    KIND_CHOICES = [
        (RAISE,    'Raised'),
        (ASSIGN,   'Assigned'),
        (REASSIGN, 'Reassigned'),
        (START,    'Started'),
        (UPDATE,   'Update'),
        (CLOSE,    'Closed'),
        (REOPEN,   'Reopened'),
        (CANCEL,   'Cancelled'),
        (PRIORITY, 'Priority changed'),
    ]

    ticket = models.ForeignKey(ResidentialTicket, on_delete=models.PROTECT,
                               related_name='events')
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    from_status = models.CharField(max_length=20, blank=True, default='')  # '' on the raise event
    to_status = models.CharField(max_length=20)  # equals from_status on an update
    actor = models.ForeignKey('UserProfile', on_delete=models.PROTECT,
                              related_name='om_ticket_events_made')
    at = models.DateTimeField(default=timezone.now)
    note = models.TextField(blank=True, default='')  # required for update / close / reopen / cancel
    assignee = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_ticket_events_assigned')  # the SE given the ticket (assign / reassign / reopen to them)
    previous_assignee = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_ticket_events_unassigned')  # the SE it was taken from (reassign / reopen)
    old_priority = models.CharField(max_length=10, blank=True, default='')  # 'priority' events only
    new_priority = models.CharField(max_length=10, blank=True, default='')  # 'priority' events only
    old_due_at = models.DateTimeField(null=True, blank=True)  # response_due_at before a priority change
    new_due_at = models.DateTimeField(null=True, blank=True)  # after it; equals old_due_at when due_kept
    due_kept = models.BooleanField(default=False)  # True = already attended, target and due frozen (answer 15)

    class Meta:
        ordering = ['ticket', 'at', 'pk']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kind__in=['raise', 'assign', 'reassign', 'start', 'update',
                                             'close', 'reopen', 'cancel', 'priority']),
                name='om_ticket_event_kind_valid'),
            models.CheckConstraint(
                condition=(~models.Q(kind__in=['update', 'close', 'reopen', 'cancel',
                                               'priority'])
                           | ~models.Q(note='')),
                name='om_ticket_event_note_required'),
            # B6b-P9: a priority change names both priorities and both due times.
            models.CheckConstraint(
                condition=(~models.Q(kind='priority')
                           | (models.Q(old_priority__in=['high', 'medium', 'low'])
                              & models.Q(new_priority__in=['high', 'medium', 'low'])
                              & models.Q(old_due_at__isnull=False)
                              & models.Q(new_due_at__isnull=False))),
                name='om_ticket_event_priority_fields'),
            models.CheckConstraint(
                condition=(~models.Q(kind__in=['assign', 'reassign'])
                           | models.Q(assignee__isnull=False)),
                name='om_ticket_event_assignee_required'),
            models.CheckConstraint(
                condition=(~models.Q(kind='reassign')
                           | models.Q(previous_assignee__isnull=False)),
                name='om_ticket_event_reassign_from'),
        ]

    def __str__(self):
        return f"ticket {self.ticket_id} {self.kind} {self.from_status}->{self.to_status}"


class ResidentialTicketPhoto(models.Model):
    """One photo attached to a ticket event — the raise, an update or the close (B3a-P8,
    answers 11-12: JPG/PNG, first bytes checked, at most 5 per action, at least one on
    close). Private: the bills bucket under <site>/om-ticket/<uuid>.<ext>, opened through
    om_tickets.ticket_photo, which signs a link at the click. No URL is stored.

    WRITTEN BY om_tickets' writers only, in the same transaction as the event.
    """
    ticket = models.ForeignKey(ResidentialTicket, on_delete=models.PROTECT,
                               related_name='photos')
    event = models.ForeignKey(ResidentialTicketEvent, on_delete=models.PROTECT,
                              related_name='photos')
    file_name = models.CharField(max_length=255)  # original filename, as uploaded
    bucket = models.CharField(max_length=100)  # the bills bucket at write time
    path = models.CharField(max_length=500)  # <project_id>/om-ticket/<uuid4>.<ext>
    content_type = models.CharField(max_length=20)  # the CHECKED type: image/jpeg or image/png
    size_kb = models.PositiveIntegerField()
    uploaded_by = models.ForeignKey('UserProfile', on_delete=models.PROTECT,
                                    related_name='om_ticket_photos_uploaded')
    uploaded_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['event', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['bucket', 'path'],
                                    name='uniq_om_ticket_photo_object'),
            models.CheckConstraint(
                condition=models.Q(content_type__in=['image/jpeg', 'image/png']),
                name='om_ticket_photo_type'),
            models.CheckConstraint(
                condition=(~models.Q(bucket='') & ~models.Q(path='') & ~models.Q(file_name='')),
                name='om_ticket_photo_location'),
        ]

    def __str__(self):
        return f"ticket {self.ticket_id} photo {self.file_name}"


# ---------------------------------------------------------------------------
# O&M Residential maintenance plan — OM-R-B6a (rulings RR-1, RR-4, RR-8; the B6a prompt's
# B6a-P1 to B6a-P11 as amended by the pre-flight answers of 6 Dec 2026). Visit types and
# the checklist are company-wide; schedule lines, slots and their events belong to one
# site. Doing a visit (assignment, answers, photos, tickets) is OM-R-B6b.
# ---------------------------------------------------------------------------

class OMVisitType(models.Model):
    """A kind of maintenance visit (B6a-P3): "Panel cleaning", "Preventive inspection".
    Seeded by migration 0170; renamed, added and switched on/off on one screen by the O&M
    head and role Admin (permissions.user_can_manage_om_schedules).

    NEVER DELETED: schedule lines PROTECT it. Switching a type off is refused while any
    Planned slot of it is due today or later (om_schedules.set_visit_type_active); an
    inactive type takes no new schedule line.

    WRITTEN BY the seed migration and om_schedules' visit type writers only, each writing
    an OMVisitTypeEvent in the same transaction.
    """
    name = models.CharField(max_length=100)  # stored stripped; unique ignoring case
    order = models.PositiveIntegerField(default=0)  # list position; new types go last
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_visit_types_made')  # NULL = seeded by migration 0170
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['order', 'pk']
        constraints = [
            models.UniqueConstraint(Lower('name'), name='uniq_om_visit_type_name_ci'),
            models.CheckConstraint(condition=~models.Q(name=''),
                                   name='om_visit_type_name_not_blank'),
        ]

    def __str__(self):
        return self.name


class OMVisitTypeEvent(models.Model):
    """One change to an OMVisitType: added, renamed (old name kept), switched off or on.
    WRITTEN BY om_schedules' visit type writers only, in the same transaction; append-only.
    The seeded types have no 'added' row (created_by NULL says where they came from)."""
    ADDED       = 'added'
    RENAMED     = 'renamed'
    DEACTIVATED = 'deactivated'
    REACTIVATED = 'reactivated'
    KIND_CHOICES = [
        (ADDED,       'Added'),
        (RENAMED,     'Renamed'),
        (DEACTIVATED, 'Switched off'),
        (REACTIVATED, 'Switched on'),
    ]
    visit_type = models.ForeignKey(OMVisitType, on_delete=models.PROTECT, related_name='events')
    kind = models.CharField(max_length=12, choices=KIND_CHOICES)
    old_name = models.CharField(max_length=100, blank=True, default='')  # the name before a rename
    actor = models.ForeignKey('UserProfile', on_delete=models.PROTECT,
                              related_name='om_visit_type_events_made')
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['visit_type', 'at', 'pk']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kind__in=['added', 'renamed', 'deactivated', 'reactivated']),
                name='om_visit_type_event_kind_valid'),
            models.CheckConstraint(condition=~models.Q(kind='renamed') | ~models.Q(old_name=''),
                                   name='om_visit_type_event_rename_old_name'),
        ]

    def __str__(self):
        return f"visit type {self.visit_type_id} {self.kind}"


class OMChecklistPoint(models.Model):
    """One point of the maintenance visit checklist (B6a-P4): the one list every visit
    uses, answered Yes / No / NA in OM-R-B6b, which snapshots the text on each answer.

    DRAFT, THEN FIXED WORDING (answer Q6). Until the O&M head confirms the list once (an
    OMChecklistEvent of kind 'confirmed'), text and help text are edited in place. After
    that a wording change is retire + add: a point's text never changes again, so an
    answer can always be read against the words it was given. Order stays editable.

    Seeded by migration 0170 with Claude's 15-point draft for Sayan to correct. Retired
    points are kept (retired_at / retired_by), never deleted.

    WRITTEN BY the seed migration and om_schedules' checklist writers only, each writing an
    OMChecklistEvent in the same transaction.
    """
    text = models.CharField(max_length=300)  # stored stripped; fixed once the list is confirmed
    help_text = models.CharField(max_length=300, blank=True, default='')  # optional hint for the SE
    order = models.PositiveIntegerField(default=0)  # list position; editable at any time
    created_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_checklist_points_made')  # NULL = seeded by migration 0170
    created_at = models.DateTimeField(default=timezone.now)
    retired_at = models.DateTimeField(null=True, blank=True)  # NULL = in use
    retired_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_checklist_points_retired')

    class Meta:
        ordering = ['order', 'pk']
        constraints = [
            models.CheckConstraint(condition=~models.Q(text=''),
                                   name='om_checklist_point_text_not_blank'),
            # Retiring is when and who together, or neither.
            models.CheckConstraint(
                condition=((models.Q(retired_at__isnull=True) & models.Q(retired_by__isnull=True))
                           | (models.Q(retired_at__isnull=False)
                              & models.Q(retired_by__isnull=False))),
                name='om_checklist_point_retire_fields'),
        ]

    def __str__(self):
        return self.text


class OMChecklistEvent(models.Model):
    """One change to the checklist (B6a-P4): a point added, edited in draft (old wording
    kept), retired or moved, and the single confirmation of the whole list.

    'confirmed' happens ONCE (partial unique below) and is what ends the draft: every
    reader asks om_schedules.checklist_confirmation() for it. WRITTEN BY om_schedules'
    checklist writers only, in the same transaction as the change; append-only.
    """
    ADDED     = 'added'
    EDITED    = 'edited'
    RETIRED   = 'retired'
    MOVED     = 'moved'
    CONFIRMED = 'confirmed'
    KIND_CHOICES = [
        (ADDED,     'Point added'),
        (EDITED,    'Point edited (draft)'),
        (RETIRED,   'Point retired'),
        (MOVED,     'Point moved'),
        (CONFIRMED, 'Checklist confirmed'),
    ]
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    point = models.ForeignKey(OMChecklistPoint, on_delete=models.PROTECT, null=True,
                              blank=True, related_name='events')  # NULL only on 'confirmed'
    old_text = models.CharField(max_length=300, blank=True, default='')  # wording before a draft edit
    note = models.TextField(blank=True, default='')  # optional reason (retire)
    actor = models.ForeignKey('UserProfile', on_delete=models.PROTECT,
                              related_name='om_checklist_events_made')
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['at', 'pk']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kind__in=['added', 'edited', 'retired', 'moved', 'confirmed']),
                name='om_checklist_event_kind_valid'),
            models.CheckConstraint(
                condition=((models.Q(kind='confirmed') & models.Q(point__isnull=True))
                           | (~models.Q(kind='confirmed') & models.Q(point__isnull=False))),
                name='om_checklist_event_point'),
            # The list is confirmed once; later changes are logged as point events.
            models.UniqueConstraint(fields=['kind'], condition=models.Q(kind='confirmed'),
                                    name='uniq_om_checklist_confirmed_once'),
        ]

    def __str__(self):
        return f"checklist {self.kind} {self.point_id or ''}"


class ResidentialScheduleLine(models.Model):
    """One kind of maintenance visit planned for one AMC site (B6a-P5, RR-8): the visit
    type, how often (whole months, 1 to 24) and the first due date. Its dated
    ResidentialVisitSlots are generated from that rule by om_schedules.visit_dates().

    ONLY FOR AMC SITES (B6a-P1, RR-1): a line is saved only while the site has an active
    handover with a paid or complimentary AMC, and its first due falls inside the AMC
    period. Both are the writer's cross-table rules, re-checked under the project lock.

    `rule_version` counts the rule's changes (answer Q5). Changing the interval or first
    due raises it by one and the new rule's slots carry the new number, so a past-due slot
    of the old rule and the new rule's slot with the same sequence never collide.

    ONE ACTIVE LINE PER (site, visit type). Lines are ENDED (when, who, note), never
    deleted; an ended line keeps its history and its past-due Planned slots (answer Q10).

    WRITTEN BY om_schedules.save_line() and end_line() only, under the project row lock,
    each writing a ResidentialScheduleEvent in the same transaction. No save() override.
    """
    INTERVAL_MIN = 1
    INTERVAL_MAX = 24

    project = models.ForeignKey(Project, on_delete=models.PROTECT,
                                related_name='om_schedule_lines')
    visit_type = models.ForeignKey(OMVisitType, on_delete=models.PROTECT,
                                   related_name='schedule_lines')
    interval_months = models.PositiveSmallIntegerField()  # whole months between visits, 1-24
    first_due = models.DateField()  # the rule's anchor: slot k is first_due + (k-1) x interval
    rule_version = models.PositiveIntegerField(default=1)  # +1 on each interval / first-due change
    created_by = models.ForeignKey('UserProfile', on_delete=models.PROTECT,
                                   related_name='om_schedule_lines_made')
    created_at = models.DateTimeField(default=timezone.now)
    updated_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_schedule_lines_changed')  # the last rule change; NULL until one
    updated_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)  # NULL = the active line
    ended_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_schedule_lines_ended')
    end_note = models.TextField(blank=True, default='')  # mandatory once ended

    class Meta:
        ordering = ['project', 'visit_type__order', 'pk']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(interval_months__gte=1) & models.Q(interval_months__lte=24),
                name='om_schedule_line_interval_range'),
            models.CheckConstraint(condition=models.Q(rule_version__gte=1),
                                   name='om_schedule_line_rule_version_positive'),
            # Ending is when, who and why together, or none of them.
            models.CheckConstraint(
                condition=((models.Q(ended_at__isnull=True) & models.Q(ended_by__isnull=True)
                            & models.Q(end_note=''))
                           | (models.Q(ended_at__isnull=False) & models.Q(ended_by__isnull=False)
                              & ~models.Q(end_note=''))),
                name='om_schedule_line_end_fields'),
            # Backstop for two people adding the same type at once; the writer also locks
            # the project row, so this fires only if that lock is ever bypassed.
            models.UniqueConstraint(fields=['project', 'visit_type'],
                                    condition=models.Q(ended_at__isnull=True),
                                    name='uniq_om_schedule_line_active_type'),
        ]

    def __str__(self):
        return f"{self.project_id} {self.visit_type_id} every {self.interval_months} mo"


class ResidentialVisitSlot(models.Model):
    """One dated maintenance visit due on an AMC site (B6a-P6, RR-8): generated from its
    schedule line's rule, with the ORIGINAL due date (never changes) and the CURRENT due
    date (moved by a person with a reason, B6a-P8).

    STATUS (OM-R-B6b, B6b-P1): Planned (no Site Engineer) -> Assigned (one SE, not yet
    started) -> In progress (the SE started the ResidentialVisit) -> Done (submitted), or
    Cancelled from Planned or Assigned. `assigned_to` names the SE while Assigned, In
    progress and Done (kept on Done as history) and is empty otherwise; the schedule events
    keep every SE who ever held the slot. Overdue (B6a-P9, B6b answer 10) is not a status:
    Planned, Assigned or In progress with current_due before today's IST date.

    Cancelled carries WHY as `cancel_kind`: 'user' (a person cancelled it, note required),
    'schedule_changed' (the line's rule changed), 'schedule_ended' (the line was ended) or
    'amc_changed' ("Rebuild from AMC" found it outside the AMC). Only 'amc_changed' slots
    are refilled by a later rebuild (answer Q5).

    WRITTEN BY om_schedules' writers (save_line, end_line, rebuild_from_amc, move_slot,
    cancel_slot) and om_visits' writers (assign, unassign, start, submit), under the
    project row lock, each writing a ResidentialScheduleEvent in the same transaction.
    """
    PLANNED     = 'planned'
    ASSIGNED    = 'assigned'
    IN_PROGRESS = 'in_progress'
    DONE        = 'done'
    CANCELLED   = 'cancelled'
    STATUS_CHOICES = [
        (PLANNED,     'Planned'),
        (ASSIGNED,    'Assigned'),
        (IN_PROGRESS, 'In progress'),
        (DONE,        'Done'),
        (CANCELLED,   'Cancelled'),
    ]
    #: Still to be done: counted as overdue when past due (B6b answer 10).
    OPEN_STATUSES = (PLANNED, ASSIGNED, IN_PROGRESS)
    #: Held by a Site Engineer who may act on the visit (B6b-P2).
    HELD_STATUSES = (ASSIGNED, IN_PROGRESS)
    #: May be moved or cancelled, by a person or a plan change (B6b-P1, answer 10).
    MOVABLE_STATUSES = (PLANNED, ASSIGNED)

    CANCEL_USER             = 'user'
    CANCEL_SCHEDULE_CHANGED = 'schedule_changed'
    CANCEL_SCHEDULE_ENDED   = 'schedule_ended'
    CANCEL_AMC_CHANGED      = 'amc_changed'
    CANCEL_KIND_CHOICES = [
        (CANCEL_USER,             'Cancelled'),
        (CANCEL_SCHEDULE_CHANGED, 'Schedule changed'),
        (CANCEL_SCHEDULE_ENDED,   'Schedule ended'),
        (CANCEL_AMC_CHANGED,      'Outside the AMC'),
    ]

    line = models.ForeignKey(ResidentialScheduleLine, on_delete=models.PROTECT,
                             related_name='slots')
    rule_version = models.PositiveIntegerField()  # the line's rule_version that generated it
    sequence = models.PositiveIntegerField()  # k in first_due + (k-1) x interval; from 1
    original_due = models.DateField()  # the rule's date; never changes
    current_due = models.DateField()  # equals original_due until moved (B6a-P8)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=PLANNED)
    cancel_kind = models.CharField(max_length=20, choices=CANCEL_KIND_CHOICES, blank=True,
                                   default='')  # '' unless Cancelled
    cancel_note = models.TextField(blank=True, default='')  # required when cancel_kind is 'user'
    cancelled_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_visit_slots_cancelled')  # who pressed (also for the system kinds)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    assigned_to = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_visit_slots_assigned')  # the SE while Assigned / In progress / Done; else empty
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['line', 'current_due', 'pk']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=['planned', 'assigned', 'in_progress', 'done',
                                               'cancelled']),
                name='om_visit_slot_status_valid'),
            models.CheckConstraint(condition=models.Q(sequence__gte=1),
                                   name='om_visit_slot_sequence_positive'),
            # Cancelled means why, who and when; every other status means none of them.
            models.CheckConstraint(
                condition=((~models.Q(status='cancelled') & models.Q(cancel_kind='')
                            & models.Q(cancel_note='') & models.Q(cancelled_by__isnull=True)
                            & models.Q(cancelled_at__isnull=True))
                           | (models.Q(status='cancelled')
                              & models.Q(cancel_kind__in=['user', 'schedule_changed',
                                                          'schedule_ended', 'amc_changed'])
                              & models.Q(cancelled_by__isnull=False)
                              & models.Q(cancelled_at__isnull=False))),
                name='om_visit_slot_cancel_fields'),
            models.CheckConstraint(
                condition=~models.Q(cancel_kind='user') | ~models.Q(cancel_note=''),
                name='om_visit_slot_user_cancel_note'),
            # One live slot per rule date (answer Q5); cancelled slots are history and do
            # not block a regenerated one.
            models.UniqueConstraint(fields=['line', 'rule_version', 'sequence'],
                                    condition=~models.Q(status='cancelled'),
                                    name='uniq_om_visit_slot_live_sequence'),
            # B6b-P1 (answer 9): an SE exactly while Assigned, In progress or Done.
            models.CheckConstraint(
                condition=((models.Q(status__in=['assigned', 'in_progress', 'done'])
                            & models.Q(assigned_to__isnull=False))
                           | (models.Q(status__in=['planned', 'cancelled'])
                              & models.Q(assigned_to__isnull=True))),
                name='om_visit_slot_assignee'),
        ]
        indexes = [
            # The Planned visits page and the card read Planned slots by due date.
            models.Index(fields=['status', 'current_due'], name='om_visit_slot_status_due_idx'),
            # "My O&M work" and the per-slot authority (B6b-P2, P11).
            models.Index(fields=['assigned_to', 'status'], name='om_visit_slot_assignee_idx'),
        ]

    def __str__(self):
        return f"line {self.line_id} v{self.rule_version} #{self.sequence} {self.current_due}"

    @property
    def is_moved(self):
        return self.current_due != self.original_due


class ResidentialScheduleEvent(models.Model):
    """One change to a site's maintenance plan: a line added, its rule changed, ended or
    rebuilt from the AMC (with how many slots were cancelled and made), a slot moved (old
    and new date) or cancelled — who, when and why. The plan's history (answer Q9: no
    ActivityLog lines). OM-R-B6b adds the slot's Site Engineer events: assigned,
    reassigned, unassigned, visit started and visit done; `assignee` on an assign /
    reassign event is what lets every SE who ever held the slot read its visit (answer 14),
    and `previous_assignee` names the SE a reassign, unassign or cancel took it from.

    WRITTEN BY om_schedules' and om_visits' writers only, in the same transaction as the
    change; append-only.
    """
    LINE_ADDED      = 'line_added'
    LINE_CHANGED    = 'line_changed'
    LINE_ENDED      = 'line_ended'
    REBUILT         = 'rebuilt'
    SLOT_MOVED      = 'slot_moved'
    SLOT_CANCELLED  = 'slot_cancelled'
    SLOT_ASSIGNED   = 'slot_assigned'
    SLOT_REASSIGNED = 'slot_reassigned'
    SLOT_UNASSIGNED = 'slot_unassigned'
    VISIT_STARTED   = 'visit_started'
    VISIT_DONE      = 'visit_done'
    KIND_CHOICES = [
        (LINE_ADDED,      'Schedule added'),
        (LINE_CHANGED,    'Schedule changed'),
        (LINE_ENDED,      'Schedule ended'),
        (REBUILT,         'Rebuilt from AMC'),
        (SLOT_MOVED,      'Visit moved'),
        (SLOT_CANCELLED,  'Visit cancelled'),
        (SLOT_ASSIGNED,   'Visit assigned'),
        (SLOT_REASSIGNED, 'Visit reassigned'),
        (SLOT_UNASSIGNED, 'Visit unassigned'),
        (VISIT_STARTED,   'Visit started'),
        (VISIT_DONE,      'Visit done'),
    ]
    #: The kinds that concern one slot (the slot column is set exactly on these).
    SLOT_KINDS = (SLOT_MOVED, SLOT_CANCELLED, SLOT_ASSIGNED, SLOT_REASSIGNED, SLOT_UNASSIGNED,
                  VISIT_STARTED, VISIT_DONE)

    line = models.ForeignKey(ResidentialScheduleLine, on_delete=models.PROTECT,
                             related_name='events')
    slot = models.ForeignKey(ResidentialVisitSlot, on_delete=models.PROTECT, null=True,
                             blank=True, related_name='events')  # set exactly on SLOT_KINDS
    assignee = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_schedule_events_assigned')  # the SE given the slot (assigned / reassigned)
    previous_assignee = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_schedule_events_unassigned')  # the SE it was taken from (reassign / unassign / cancel)
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    old_interval = models.PositiveSmallIntegerField(null=True, blank=True)  # line_changed
    new_interval = models.PositiveSmallIntegerField(null=True, blank=True)  # line_added / line_changed
    old_first_due = models.DateField(null=True, blank=True)  # line_changed
    new_first_due = models.DateField(null=True, blank=True)  # line_added / line_changed
    old_date = models.DateField(null=True, blank=True)  # slot_moved: current due before
    new_date = models.DateField(null=True, blank=True)  # slot_moved: current due after
    slots_created = models.PositiveIntegerField(default=0)
    slots_cancelled = models.PositiveIntegerField(default=0)
    reason = models.TextField(blank=True, default='')  # required on line_ended / slot_moved / slot_cancelled
    actor = models.ForeignKey('UserProfile', on_delete=models.PROTECT,
                              related_name='om_schedule_events_made')
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['line', 'at', 'pk']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kind__in=['line_added', 'line_changed', 'line_ended',
                                             'rebuilt', 'slot_moved', 'slot_cancelled',
                                             'slot_assigned', 'slot_reassigned',
                                             'slot_unassigned', 'visit_started',
                                             'visit_done']),
                name='om_schedule_event_kind_valid'),
            models.CheckConstraint(
                condition=((models.Q(kind__in=['slot_moved', 'slot_cancelled', 'slot_assigned',
                                               'slot_reassigned', 'slot_unassigned',
                                               'visit_started', 'visit_done'])
                            & models.Q(slot__isnull=False))
                           | (~models.Q(kind__in=['slot_moved', 'slot_cancelled',
                                                  'slot_assigned', 'slot_reassigned',
                                                  'slot_unassigned', 'visit_started',
                                                  'visit_done'])
                              & models.Q(slot__isnull=True))),
                name='om_schedule_event_slot'),
            # B6b-P1: an assignment names who got the slot; a reassign or unassign names
            # who lost it.
            models.CheckConstraint(
                condition=(~models.Q(kind__in=['slot_assigned', 'slot_reassigned'])
                           | models.Q(assignee__isnull=False)),
                name='om_schedule_event_assignee_required'),
            models.CheckConstraint(
                condition=(~models.Q(kind__in=['slot_reassigned', 'slot_unassigned'])
                           | models.Q(previous_assignee__isnull=False)),
                name='om_schedule_event_previous_required'),
            models.CheckConstraint(
                condition=(~models.Q(kind__in=['line_ended', 'slot_moved', 'slot_cancelled'])
                           | ~models.Q(reason='')),
                name='om_schedule_event_reason_required'),
            models.CheckConstraint(
                condition=(~models.Q(kind='slot_moved')
                           | (models.Q(old_date__isnull=False) & models.Q(new_date__isnull=False))),
                name='om_schedule_event_move_dates'),
        ]

    def __str__(self):
        return f"line {self.line_id} {self.kind}"


# ---------------------------------------------------------------------------
# O&M Residential maintenance visits — OM-R-B6b (RR-4, RR-8; B6b-P1 to B6b-P12 as amended
# by the pre-flight answers of 6 Dec 2026). A Site Engineer assigned to a visit slot
# starts the visit, answers every snapshotted checklist point (photo on Yes / No, remark
# on No) and submits; any No raises one ticket. Written by om_visits' writers only.
# ---------------------------------------------------------------------------

class ResidentialVisit(models.Model):
    """One maintenance visit carried out against one ResidentialVisitSlot (B6b-P4 to P7).

    MADE WHEN THE ASSIGNED SE STARTS IT: the active checklist points are snapshotted into
    ResidentialVisitPoint rows then, so a point retired or added later never changes a
    started visit (B6b-P4). `visit_date` is the IST day of the start; there is no limit of
    one visit per site per day.

    SUBMITTED ONCE (B6b-P7): every snapshotted point answered, the slot Done, and — when
    any answer is No — one ticket raised (`ticket`, B6b-P8). There is no reopen in v1:
    corrections are staff notes (ResidentialVisitNote). `done_late_days` is the IST submit
    day minus the slot's current due date when positive, else 0 (answer 16).

    The Site Engineer's authority comes from the slot's assignment and grants no view of
    the site (RR-4, permissions.user_can_act_on_om_visit). WRITTEN BY om_visits' writers
    only (start, submit), each in the transaction that also moves the slot.
    """
    IN_PROGRESS = 'in_progress'
    SUBMITTED   = 'submitted'
    STATUS_CHOICES = [
        (IN_PROGRESS, 'In progress'),
        (SUBMITTED,   'Submitted'),
    ]

    # PROTECT throughout: an accountability record; projects soft-delete.
    slot = models.OneToOneField(ResidentialVisitSlot, on_delete=models.PROTECT,
                                related_name='visit')
    project = models.ForeignKey(Project, on_delete=models.PROTECT,
                                related_name='om_visits')  # = slot.line.project, set by the start writer
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=IN_PROGRESS)
    started_by = models.ForeignKey('UserProfile', on_delete=models.PROTECT,
                                   related_name='om_visits_started')
    started_at = models.DateTimeField(default=timezone.now)
    visit_date = models.DateField()  # IST day of started_at (B6b-P4)
    submitted_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_visits_submitted')
    submitted_at = models.DateTimeField(null=True, blank=True)
    customer_name = models.CharField(max_length=200, blank=True, default='')  # optional, on submit (B6b-P6)
    done_late_days = models.PositiveIntegerField(default=0)  # submit day - slot's current due, when > 0
    ticket = models.OneToOneField(
        'ResidentialTicket', on_delete=models.PROTECT, null=True, blank=True,
        related_name='from_visit')  # the one ticket its No answers raised (B6b-P8)

    class Meta:
        ordering = ['-started_at', '-pk']
        constraints = [
            models.CheckConstraint(condition=models.Q(status__in=['in_progress', 'submitted']),
                                   name='om_visit_status_valid'),
            # Submitted is who and when together, never before the start; in progress has
            # neither, and no ticket or lateness yet.
            models.CheckConstraint(
                condition=((models.Q(status='in_progress') & models.Q(submitted_at__isnull=True)
                            & models.Q(submitted_by__isnull=True) & models.Q(ticket__isnull=True)
                            & models.Q(done_late_days=0))
                           | (models.Q(status='submitted') & models.Q(submitted_at__isnull=False)
                              & models.Q(submitted_by__isnull=False)
                              & models.Q(submitted_at__gte=models.F('started_at')))),
                name='om_visit_submit_fields'),
        ]

    def __str__(self):
        return f"visit {self.pk} slot {self.slot_id} ({self.status})"


class ResidentialVisitPoint(models.Model):
    """One checklist point as snapshotted into a visit at its start (B6b-P4), and the
    visit's current answer to it (B6b-P5): Yes / No / N/A, the remark (required on No),
    who answered last and when. Blank answer = not answered yet; a visit is submitted only
    when none is blank (the writer's cross-row rule). Every save is also kept in
    ResidentialVisitAnswer, so a changed answer keeps its earlier versions.

    WRITTEN BY om_visits.start_visit() (the snapshot) and save_answer() only.
    """
    YES = 'yes'
    NO  = 'no'
    NA  = 'na'
    ANSWER_CHOICES = [
        (YES, 'Yes'),
        (NO,  'No'),
        (NA,  'N/A'),
    ]

    visit = models.ForeignKey(ResidentialVisit, on_delete=models.PROTECT, related_name='points')
    point = models.ForeignKey(OMChecklistPoint, on_delete=models.PROTECT,
                              related_name='visit_points')
    text = models.CharField(max_length=300)  # the point's text at the start (snapshot)
    help_text = models.CharField(max_length=300, blank=True, default='')  # its hint at the start (snapshot)
    order = models.PositiveIntegerField()  # its list position at the start (snapshot)
    answer = models.CharField(max_length=3, choices=ANSWER_CHOICES, blank=True,
                              default='')  # '' = not answered yet
    remark = models.TextField(blank=True, default='')  # required on No
    answered_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='om_visit_points_answered')  # the latest answer's SE (reassign keeps answers)
    answered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['visit', 'order', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['visit', 'point'], name='uniq_om_visit_point'),
            models.CheckConstraint(condition=models.Q(answer__in=['', 'yes', 'no', 'na']),
                                   name='om_visit_point_answer_valid'),
            models.CheckConstraint(condition=~models.Q(answer='no') | ~models.Q(remark=''),
                                   name='om_visit_point_remark_on_no'),
            models.CheckConstraint(condition=~models.Q(text=''),
                                   name='om_visit_point_text_required'),
            # Answered is the answer, who and when together.
            models.CheckConstraint(
                condition=((models.Q(answer='') & models.Q(answered_by__isnull=True)
                            & models.Q(answered_at__isnull=True))
                           | (~models.Q(answer='') & models.Q(answered_by__isnull=False)
                              & models.Q(answered_at__isnull=False))),
                name='om_visit_point_answered_fields'),
        ]

    def __str__(self):
        return f"visit {self.visit_id} point {self.point_id}: {self.answer or '-'}"


class ResidentialVisitAnswer(models.Model):
    """One save of an answer to a visit point (B6b-P5): the answer, remark, who and when.
    The point row holds the latest; these rows keep every version. Photos added by a save
    point at it (ResidentialVisitPhoto.answer). WRITTEN BY om_visits.save_answer() only;
    append-only."""
    visit_point = models.ForeignKey(ResidentialVisitPoint, on_delete=models.PROTECT,
                                    related_name='history')
    answer = models.CharField(max_length=3, choices=ResidentialVisitPoint.ANSWER_CHOICES)
    remark = models.TextField(blank=True, default='')
    answered_by = models.ForeignKey('UserProfile', on_delete=models.PROTECT,
                                    related_name='om_visit_answers_made')
    answered_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['visit_point', 'answered_at', 'pk']
        constraints = [
            models.CheckConstraint(condition=models.Q(answer__in=['yes', 'no', 'na']),
                                   name='om_visit_answer_valid'),
            models.CheckConstraint(condition=~models.Q(answer='no') | ~models.Q(remark=''),
                                   name='om_visit_answer_remark_on_no'),
        ]

    def __str__(self):
        return f"visit point {self.visit_point_id} {self.answer}"


class ResidentialVisitPhoto(models.Model):
    """A photo on a visit: one of a point's photos (at most 3 current, B6b-P5), or the
    customer's signature (no point, B6b-P6). Private: the bills bucket under
    <site>/om-visit/<uuid>.<ext>, stored as the CHECKED type, opened by om_visits'
    visit_photo, which signs a link at the click. No URL is stored.

    A save with new photos REPLACES the point's current set (answer 11): the earlier ones
    get `replaced_at` and stay as history with the answer they came with.

    WRITTEN BY om_visits' writers only (save_answer, submit_visit).
    """
    visit = models.ForeignKey(ResidentialVisit, on_delete=models.PROTECT, related_name='photos')
    visit_point = models.ForeignKey(
        ResidentialVisitPoint, on_delete=models.PROTECT, null=True, blank=True,
        related_name='photos')  # NULL = the customer's signature
    answer = models.ForeignKey(
        ResidentialVisitAnswer, on_delete=models.PROTECT, null=True, blank=True,
        related_name='photos')  # the save that added it; NULL on the signature
    file_name = models.CharField(max_length=255)  # original filename, as uploaded
    bucket = models.CharField(max_length=100)  # the bills bucket at write time
    path = models.CharField(max_length=500)  # <project_id>/om-visit/<uuid4>.<ext>
    content_type = models.CharField(max_length=20)  # the CHECKED type: image/jpeg or image/png
    size_kb = models.PositiveIntegerField()
    uploaded_by = models.ForeignKey('UserProfile', on_delete=models.PROTECT,
                                    related_name='om_visit_photos_uploaded')
    uploaded_at = models.DateTimeField(default=timezone.now)
    replaced_at = models.DateTimeField(null=True, blank=True)  # NULL = current; set when a later save replaced it

    class Meta:
        ordering = ['visit', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['bucket', 'path'], name='uniq_om_visit_photo_object'),
            models.CheckConstraint(
                condition=models.Q(content_type__in=['image/jpeg', 'image/png']),
                name='om_visit_photo_type'),
            models.CheckConstraint(
                condition=(~models.Q(bucket='') & ~models.Q(path='') & ~models.Q(file_name='')),
                name='om_visit_photo_location'),
            # A point's photo comes with the save that added it; the signature with none.
            models.CheckConstraint(
                condition=((models.Q(visit_point__isnull=True) & models.Q(answer__isnull=True))
                           | (models.Q(visit_point__isnull=False)
                              & models.Q(answer__isnull=False))),
                name='om_visit_photo_point_answer'),
        ]

    def __str__(self):
        return f"visit {self.visit_id} photo {self.file_name}"


class ResidentialVisitNote(models.Model):
    """A staff note on a submitted visit (B6b-P7): the way to correct or add to a visit,
    since a submitted visit is never reopened in v1. The O&M head and role Admin
    (permissions.user_can_note_om_visit). WRITTEN BY om_visits.add_visit_note() only;
    append-only."""
    visit = models.ForeignKey(ResidentialVisit, on_delete=models.PROTECT, related_name='notes')
    note = models.TextField()
    actor = models.ForeignKey('UserProfile', on_delete=models.PROTECT,
                              related_name='om_visit_notes_made')
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['visit', 'at', 'pk']
        constraints = [
            models.CheckConstraint(condition=~models.Q(note=''), name='om_visit_note_required'),
        ]

    def __str__(self):
        return f"visit {self.visit_id} note {self.pk}"


class QaqcVisit(models.Model):
    """One QA/QC spot-check visit to an OPEX site by its assigned QA/QC engineer
    (closeout step 7, CL-5, CL-B, CL-C; decisions V-1 to V-10).

    A VISIT IS THE SECOND RECORD OF A CHECK (CL-5). The site engineer answers the
    checklist while doing the work (ChecklistItemCompletion); the QA/QC engineer comes
    later and answers chosen points again, here. Neither ever writes the other's table,
    so the dossier (step 9) can put the two answers side by side.

    THREE STATES. `open` while the engineer works through points; `submitted` once they
    submit (every "No" then raises a punch point, V-5); `lapsed` when the site's QA/QC
    assignment is replaced or ended while the visit is open (go-ahead Q2). A lapsed
    visit keeps its answers and photos, raises nothing, counts toward nothing, and never
    satisfies site_has_submitted_qaqc_visit().

    ONE VISIT PER SITE PER DAY (V-1), AND ONE OPEN VISIT PER SITE (Q3) — both partial
    unique constraints below. `visit_date` is the IST day the visit was started; an open
    visit may be continued and submitted on a later day and keeps that date.

    WRITTEN BY qaqc_views only: start_qaqc_visit() inserts; submit_qaqc_visit() and the
    lapse in assign_site_qaqc() / end_site_qaqc() move the status with filter().update().
    save() on an existing row and delete() both raise.
    """

    OPEN      = 'open'
    SUBMITTED = 'submitted'
    LAPSED    = 'lapsed'
    STATUS_CHOICES = [
        (OPEN,      'Open'),
        (SUBMITTED, 'Submitted'),
        (LAPSED,    'Lapsed'),
    ]

    LAPSE_REPLACED = 'replaced'
    LAPSE_ENDED    = 'ended'
    LAPSE_REASON_CHOICES = [
        (LAPSE_REPLACED, 'QA/QC engineer replaced'),
        (LAPSE_ENDED,    'QA/QC engineer ended'),
    ]

    # PROTECT throughout: an accountability record, the SiteQaqcAssignment reasoning.
    project = models.ForeignKey(
        Project, on_delete=models.PROTECT, related_name='qaqc_visits',
    )
    engineer = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='qaqc_visits',
    )
    assignment = models.ForeignKey(  # the assignment span that authorised this visit
        SiteQaqcAssignment, on_delete=models.PROTECT, related_name='visits',
    )
    visit_date = models.DateField()  # IST day the visit was started (V-1); kept if submitted later
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=OPEN)
    started_at = models.DateTimeField(default=timezone.now)
    submitted_at = models.DateTimeField(null=True, blank=True)  # set only with status=submitted
    lapsed_at = models.DateTimeField(null=True, blank=True)     # set only with status=lapsed
    lapse_reason = models.CharField(  # why the visit lapsed; blank unless lapsed
        max_length=10, choices=LAPSE_REASON_CHOICES, blank=True, default='',
    )

    class Meta:
        ordering = ['project', '-visit_date', '-pk']
        constraints = [
            # V-1: at most one visit per site per day. A lapsed visit is excluded, so the
            # engineer who replaces a mid-visit engineer can start one the same day (Q2).
            models.UniqueConstraint(
                fields=['project', 'visit_date'],
                condition=~models.Q(status='lapsed'),
                name='uniq_qaqc_visit_site_day'),
            # Q3: at most one open visit per site, so a forgotten visit must be submitted
            # before another starts. Backstop for start_qaqc_visit()'s project lock.
            models.UniqueConstraint(
                fields=['project'],
                condition=models.Q(status='open'),
                name='uniq_qaqc_visit_open_per_site'),
            models.CheckConstraint(
                condition=models.Q(status__in=['open', 'submitted', 'lapsed']),
                name='qaqc_visit_status_valid'),
            # The state columns move with the status, all or nothing.
            models.CheckConstraint(
                condition=(
                    (models.Q(status='open') & models.Q(submitted_at__isnull=True)
                     & models.Q(lapsed_at__isnull=True) & models.Q(lapse_reason=''))
                    | (models.Q(status='submitted') & models.Q(submitted_at__isnull=False)
                       & models.Q(lapsed_at__isnull=True) & models.Q(lapse_reason=''))
                    | (models.Q(status='lapsed') & models.Q(submitted_at__isnull=True)
                       & models.Q(lapsed_at__isnull=False) & ~models.Q(lapse_reason=''))),
                name='qaqc_visit_state_columns'),
        ]

    def __str__(self):
        return f"{self.project.project_id} — QA/QC visit {self.visit_date} ({self.status})"

    @property
    def is_open(self):
        return self.status == self.OPEN

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'QaqcVisit is append-only — its status moves through qaqc_views '
                '(submit, lapse), never by editing the row.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            'QaqcVisit is append-only — a visit stays in history, lapsed or submitted.')


class QaqcVisitAnswer(models.Model):
    """The QA/QC engineer's answer to one checklist point on one visit (V-3, V-4).

    A POINT IS (task, checklist item): the item comes from the version that task
    resolves to (closeout 1a pinning, via qaqc_views.site_checklist_points() and, on
    write, views._checklist_for_task()). One answer per point per visit.

    NEVER ChecklistItemCompletion (V-4). That table holds one answer per (item, task) —
    the site engineer's — and a second, independent answer cannot live beside it there.

    Yes / No / NA, a remark required on No, a photo required on every answer, and the
    item's text snapshotted when answered (R-8's reasoning). Editable while the visit is
    open — an edit keeps the existing photo unless a new one is uploaded (Q9) — and
    immutable once the visit is not open: save() refuses, delete() always refuses.

    THE PHOTO IS PRIVATE (go-ahead Q4): bills bucket, no URL stored; qaqc_views signs a
    link at the click. `punch_point` is set by submit_qaqc_visit() on a "No" (V-5).
    """

    YES = 'yes'
    NO  = 'no'
    NA  = 'na'
    ANSWER_CHOICES = [
        (YES, 'Yes'),
        (NO,  'No'),
        (NA,  'Not Applicable'),
    ]

    # PROTECT throughout. Tasks are never deleted (projects soft-delete) and an active
    # or archived checklist item cannot be deleted (R-7); drafts are never served, so
    # no visit can answer one.
    visit = models.ForeignKey(QaqcVisit, on_delete=models.PROTECT, related_name='answers')
    task = models.ForeignKey(Task, on_delete=models.PROTECT, related_name='qaqc_answers')
    item = models.ForeignKey(ChecklistItem, on_delete=models.PROTECT, related_name='qaqc_answers')
    answer = models.CharField(max_length=3, choices=ANSWER_CHOICES)
    remark = models.TextField(blank=True, default='')  # required on No (CHECK below)
    item_text_snapshot = models.TextField()  # the item's label when answered (R-8)
    photo_file_name = models.CharField(max_length=255)  # original filename, as uploaded
    photo_bucket = models.CharField(max_length=100)     # the private bills bucket at write time
    photo_path = models.CharField(max_length=500)       # path within `photo_bucket`
    photo_size_kb = models.PositiveIntegerField(default=0)
    # EXIF DateTimeOriginal read in the browser (go-ahead Q5), shown beside the photo as
    # evidence only. NULL when the image carried none. answered_at is the authority.
    photo_taken_at = models.DateTimeField(null=True, blank=True)
    answered_at = models.DateTimeField(default=timezone.now)  # server time of the latest write
    punch_point = models.OneToOneField(  # the point this "No" raised at submit (V-5)
        PunchPoint, on_delete=models.PROTECT, null=True, blank=True,
        related_name='qaqc_answer',
    )

    class Meta:
        ordering = ['visit', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['visit', 'task', 'item'], name='uniq_qaqc_answer_point'),
            models.CheckConstraint(
                condition=models.Q(answer__in=['yes', 'no', 'na']),
                name='qaqc_answer_valid'),
            # V-3: a "No" says why. The writer strips the remark first.
            models.CheckConstraint(
                condition=~models.Q(answer='no') | ~models.Q(remark=''),
                name='qaqc_answer_remark_on_no'),
            # V-3: a photo on every answer, Yes and NA included.
            models.CheckConstraint(
                condition=(~models.Q(photo_file_name='') & ~models.Q(photo_bucket='')
                           & ~models.Q(photo_path='')),
                name='qaqc_answer_photo_required'),
            models.CheckConstraint(
                condition=~models.Q(item_text_snapshot=''),
                name='qaqc_answer_snapshot_required'),
            # Only a "No" raises a punch point.
            models.CheckConstraint(
                condition=models.Q(punch_point__isnull=True) | models.Q(answer='no'),
                name='qaqc_answer_punch_point_only_on_no'),
        ]

    def __str__(self):
        return f"Visit {self.visit_id} — {self.get_answer_display()}: {self.item_text_snapshot[:40]}"

    def save(self, *args, **kwargs):
        # V-3: answers are editable only while their visit is open. Read from the
        # database, not from self.visit, so a stale in-memory visit cannot let an edit
        # through after another request submitted it.
        if not QaqcVisit.objects.filter(pk=self.visit_id, status=QaqcVisit.OPEN).exists():
            raise AppendOnlyViolation(
                'A QA/QC visit answer can be changed only while its visit is open.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            'QaqcVisitAnswer is never deleted — an answer is edited while the visit is '
            'open and kept once it is submitted.')


# ---------------------------------------------------------------------------
# Approvals S1 — the shared approval primitive (26 Sep 2026, D-A1)
#
# ONE mechanism for three flows: a material approval before an order, a material
# approval before dispatch, and a contractor bill. Not a bespoke model per flow and not
# a generic workflow engine. SCM raises an ApprovalRequest; each party asked to decide
# gets an ApprovalStep; a "change this" answer closes the round and SCM resubmits as
# round N+1. Earlier rounds are never overwritten — the named anti-pattern is task
# approval, which clears submitted_at on reject and loses the history.
#
# approvals.py IS THE ONLY WRITER of ApprovalRequest.status and ApprovalStep.verdict.
# Every other field on a step is written there too, by filter().update(); nothing here
# overrides save(), because the writer is a function and not a model method (the
# payments.py precedent).
#
# THE STEP ROW IS THE ACCOUNTABILITY RECORD. Turnaround is decided_at − activated_at
# per step; the aging list is pending steps with activated_at set, oldest first, grouped
# by assignee. Nothing is soft-deleted: an accountability record is withdrawn or
# superseded, never removed.
# ---------------------------------------------------------------------------

APPROVAL_KIND_MATERIAL_PRE_ORDER    = 'material_pre_order'
APPROVAL_KIND_MATERIAL_PRE_DISPATCH = 'material_pre_dispatch'
# The constant exists from S1 so the step sequencing (SE first, then PM) is built and
# tested once. Its detail model, ContractorBillDetail, arrived in 4a-1 (bottom of file).
APPROVAL_KIND_CONTRACTOR_BILL       = 'contractor_bill'

APPROVAL_KIND_CHOICES = [
    (APPROVAL_KIND_MATERIAL_PRE_ORDER,    'Material — before order'),
    (APPROVAL_KIND_MATERIAL_PRE_DISPATCH, 'Material — before dispatch'),
    (APPROVAL_KIND_CONTRACTOR_BILL,       'Contractor bill'),
]
APPROVAL_MATERIAL_KINDS = frozenset({
    APPROVAL_KIND_MATERIAL_PRE_ORDER, APPROVAL_KIND_MATERIAL_PRE_DISPATCH,
})

APPROVAL_OPEN              = 'open'
APPROVAL_CHANGES_REQUESTED = 'changes_requested'
APPROVAL_APPROVED          = 'approved'
APPROVAL_REJECTED          = 'rejected'
APPROVAL_WITHDRAWN         = 'withdrawn'

APPROVAL_STATUS_CHOICES = [
    (APPROVAL_OPEN,              'Open'),
    (APPROVAL_CHANGES_REQUESTED, 'Changes requested'),
    (APPROVAL_APPROVED,          'Approved'),
    (APPROVAL_REJECTED,          'Rejected'),
    (APPROVAL_WITHDRAWN,         'Withdrawn'),
]
# closed_at is set exactly when a request is in one of these. Terminal means terminal:
# nothing resubmits a rejected or withdrawn request; SCM raises a fresh one.
APPROVAL_TERMINAL_STATUSES = frozenset({
    APPROVAL_APPROVED, APPROVAL_REJECTED, APPROVAL_WITHDRAWN,
})

# "design" is Design Head AUTHORITY — the Head or his deputy — never the assigned
# designer (D-A9).
APPROVAL_PARTY_PM            = 'pm'
APPROVAL_PARTY_DESIGN        = 'design'
APPROVAL_PARTY_SITE_ENGINEER = 'site_engineer'

APPROVAL_PARTY_CHOICES = [
    (APPROVAL_PARTY_PM,            'PM'),
    (APPROVAL_PARTY_DESIGN,        'Design Head'),
    (APPROVAL_PARTY_SITE_ENGINEER, 'Site Engineer'),
]

APPROVAL_STEP_PENDING           = 'pending'
APPROVAL_STEP_APPROVED          = 'approved'
APPROVAL_STEP_CHANGES_REQUESTED = 'changes_requested'
APPROVAL_STEP_REJECTED          = 'rejected'
# Not a decision. The step stopped being asked: its round closed on someone else's
# non-approval (fail-fast), the request was withdrawn, or SCM reassigned it.
APPROVAL_STEP_SUPERSEDED        = 'superseded'

APPROVAL_STEP_VERDICT_CHOICES = [
    (APPROVAL_STEP_PENDING,           'Pending'),
    (APPROVAL_STEP_APPROVED,          'Approved'),
    (APPROVAL_STEP_CHANGES_REQUESTED, 'Changes requested'),
    (APPROVAL_STEP_REJECTED,          'Rejected'),
    (APPROVAL_STEP_SUPERSEDED,        'Superseded'),
]
# The three verdicts a person gives. A non-approval must say why.
APPROVAL_STEP_DECISIONS = frozenset({
    APPROVAL_STEP_APPROVED, APPROVAL_STEP_CHANGES_REQUESTED, APPROVAL_STEP_REJECTED,
})
APPROVAL_STEP_NOTE_REQUIRED = frozenset({
    APPROVAL_STEP_CHANGES_REQUESTED, APPROVAL_STEP_REJECTED,
})

# How a decision made outside PMS reached SCM, who records it on the decider's behalf.
APPROVAL_PROXY_WHATSAPP  = 'whatsapp'
APPROVAL_PROXY_PHONE     = 'phone'
APPROVAL_PROXY_EMAIL     = 'email'
APPROVAL_PROXY_IN_PERSON = 'in_person'

APPROVAL_PROXY_CHANNEL_CHOICES = [
    (APPROVAL_PROXY_WHATSAPP,  'WhatsApp'),
    (APPROVAL_PROXY_PHONE,     'Phone'),
    (APPROVAL_PROXY_EMAIL,     'Email'),
    (APPROVAL_PROXY_IN_PERSON, 'In person'),
]


class ApprovalRequest(models.Model):
    """One thing SCM asked to have approved, across every round of asking.

    `status` is the request's position now; the rounds' decisions are the steps. Both
    are written by approvals.py only, and every status move writes a StatusTransition
    row (subject type `approval_request`).

    SCOPE IS FOR RECORD ONLY (D-A2). `programs`, `projects` and `site_groups` say what
    the request was about; nothing derives authority, visibility or money from them.
    Plain M2Ms rather than VendorOrder's through-models: no scope row carries anything
    but the link. A reader filters `projects__is_deleted=False` on display.
    """

    kind   = models.CharField(max_length=30, choices=APPROVAL_KIND_CHOICES)
    status = models.CharField(max_length=20, choices=APPROVAL_STATUS_CHOICES,
                              default=APPROVAL_OPEN)

    title       = models.CharField(max_length=200)
    description = models.TextField()

    # PROTECT: Vendor has no hard-delete path, and a request must not lose the party it
    # was about. Required for pre-dispatch and the contractor bill (CHECK below).
    vendor = models.ForeignKey(
        Vendor, on_delete=models.PROTECT, null=True, blank=True,
        related_name='approval_requests',
    )

    # SCM ticks it; a Design Head step is then asked in parallel with the PM (D-A7).
    design_signoff_required = models.BooleanField(default=False)

    current_round = models.PositiveSmallIntegerField(default=1)

    raised_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='raised_approval_requests',
    )
    raised_at = models.DateTimeField(auto_now_add=True)
    # Set when the request reaches APPROVAL_TERMINAL_STATUSES, and only then (CHECK).
    closed_at = models.DateTimeField(null=True, blank=True)

    withdrawal_note = models.TextField(blank=True, default='')

    programs    = models.ManyToManyField('Program', blank=True,
                                         related_name='approval_requests')
    projects    = models.ManyToManyField(Project, blank=True,
                                         related_name='approval_requests')
    site_groups = models.ManyToManyField('SiteGroup', blank=True,
                                         related_name='approval_requests')

    # R-14 idempotency key — the VendorOrder.client_uuid declaration, exactly.
    client_uuid = models.UUIDField(null=True, blank=True, unique=True)

    class Meta:
        ordering = ['-raised_at']
        constraints = [
            models.CheckConstraint(
                condition=(~models.Q(status=APPROVAL_WITHDRAWN)
                           | ~models.Q(withdrawal_note='')),
                name='approval_request_withdrawal_note_required'),
            models.CheckConstraint(
                condition=(~models.Q(kind=APPROVAL_KIND_CONTRACTOR_BILL)
                           | models.Q(design_signoff_required=False)),
                name='approval_request_no_design_signoff_on_bill'),
            # Same-row, so the database can hold it as well as create_approval_request().
            models.CheckConstraint(
                condition=(~models.Q(kind__in=[APPROVAL_KIND_MATERIAL_PRE_DISPATCH,
                                               APPROVAL_KIND_CONTRACTOR_BILL])
                           | models.Q(vendor__isnull=False)),
                name='approval_request_vendor_required_for_kind'),
            models.CheckConstraint(
                condition=((models.Q(status__in=sorted(APPROVAL_TERMINAL_STATUSES))
                            & models.Q(closed_at__isnull=False))
                           | (~models.Q(status__in=sorted(APPROVAL_TERMINAL_STATUSES))
                              & models.Q(closed_at__isnull=True))),
                name='approval_request_closed_at_iff_terminal'),
        ]

    def __str__(self):
        return f"Approval #{self.pk} — {self.title}"


class ApprovalStep(models.Model):
    """One party asked to decide one round of one request. THE ACCOUNTABILITY CORE.

    A round's steps are created together. `sequence` orders them: every material step
    is 1 (parallel); a contractor bill's Site Engineer is 1 and its PM is 2. A step's
    `activated_at` stays null until every step of a lower sequence in its round is
    approved, so a PM is never charged for the Site Engineer's time.

    `assignee` is who was asked, and who the aging list names. `decided_by` is who
    decided — a deputy Design Head decides the Head's step. `recorded_by` is who typed
    it into PMS: the decider, or SCM recording a WhatsApp answer on their behalf, in
    which case `is_proxy` is set and the channel and evidence are mandatory.

    A reassignment supersedes this row and creates a new one for the same party in the
    same round, which is why the uniqueness below excludes superseded rows. `note` on a
    superseded row is the reason SCM gave for reassigning it (blank when a round closed
    under it); `superseded_by` is who caused it.
    """

    request  = models.ForeignKey(ApprovalRequest, on_delete=models.PROTECT,
                                 related_name='steps')
    round    = models.PositiveSmallIntegerField()
    party    = models.CharField(max_length=20, choices=APPROVAL_PARTY_CHOICES)
    sequence = models.PositiveSmallIntegerField()

    assignee = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='assigned_approval_steps',
    )
    activated_at = models.DateTimeField(null=True, blank=True)

    verdict = models.CharField(max_length=20, choices=APPROVAL_STEP_VERDICT_CHOICES,
                               default=APPROVAL_STEP_PENDING)
    note    = models.TextField(blank=True, default='')

    decided_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='decided_approval_steps',
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    recorded_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='recorded_approval_steps',
    )

    is_proxy       = models.BooleanField(default=False)
    proxy_channel  = models.CharField(max_length=20, blank=True, default='',
                                      choices=APPROVAL_PROXY_CHANNEL_CHOICES)
    proxy_evidence = models.TextField(blank=True, default='')

    superseded_at = models.DateTimeField(null=True, blank=True)
    superseded_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='superseded_approval_steps',
    )

    # S1.1 carry-forward (D-A20). On resubmit SCM may keep a party's APPROVAL from the
    # round that asked for changes: this row is then created approved, `decided_by` is
    # the original decider, `recorded_by` the SCM user who kept it, and `carried_from`
    # the previous round's step. It is not a fresh decision — turnaround and aging
    # figures exclude it (approvals.exclude_carried_steps).
    carried_from = models.ForeignKey(
        'self', on_delete=models.PROTECT, null=True, blank=True,
        related_name='carried_into',
    )
    carry_reason = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['request', 'round', 'sequence', 'pk']
        constraints = [
            # 1. A non-approval says why.
            models.CheckConstraint(
                condition=(~models.Q(verdict__in=sorted(APPROVAL_STEP_NOTE_REQUIRED))
                           | ~models.Q(note='')),
                name='approval_step_note_required'),
            # 2. A decided step names who, when and who typed it; an undecided one none.
            models.CheckConstraint(
                condition=((models.Q(verdict__in=sorted(APPROVAL_STEP_DECISIONS))
                            & models.Q(decided_by__isnull=False)
                            & models.Q(decided_at__isnull=False)
                            & models.Q(recorded_by__isnull=False))
                           | (models.Q(verdict__in=[APPROVAL_STEP_PENDING,
                                                    APPROVAL_STEP_SUPERSEDED])
                              & models.Q(decided_by__isnull=True)
                              & models.Q(decided_at__isnull=True)
                              & models.Q(recorded_by__isnull=True))),
                name='approval_step_decision_fields'),
            # 3. superseded_at if and only if superseded.
            models.CheckConstraint(
                condition=((models.Q(verdict=APPROVAL_STEP_SUPERSEDED)
                            & models.Q(superseded_at__isnull=False))
                           | (~models.Q(verdict=APPROVAL_STEP_SUPERSEDED)
                              & models.Q(superseded_at__isnull=True))),
                name='approval_step_superseded_at_iff_superseded'),
            # 4. A proxy record carries its channel and its evidence.
            models.CheckConstraint(
                condition=(models.Q(is_proxy=False)
                           | (~models.Q(proxy_channel='') & ~models.Q(proxy_evidence=''))),
                name='approval_step_proxy_evidence'),
            # 5. Not a proxy and not carried -> the decider typed it. On a pending row
            # both columns are NULL, NULL = NULL is NULL, and a CHECK passes on NULL;
            # CHECK 2 is what holds both columns null there. A carried step is typed by
            # the SCM user who kept it, and names the original decider (S1.1).
            models.CheckConstraint(
                condition=(models.Q(is_proxy=True)
                           | models.Q(carried_from__isnull=False)
                           | models.Q(recorded_by=models.F('decided_by'))),
                name='approval_step_self_recorded_unless_proxy'),
            # 6. One live step per party per round. Superseded rows are excluded so a
            # reassignment can add the replacement in the same round.
            models.UniqueConstraint(
                fields=['request', 'round', 'party'],
                condition=~models.Q(verdict=APPROVAL_STEP_SUPERSEDED),
                name='uniq_approval_step_live_party'),
            # 7. Who superseded it, if and only if it was superseded.
            models.CheckConstraint(
                condition=((models.Q(verdict=APPROVAL_STEP_SUPERSEDED)
                            & models.Q(superseded_by__isnull=False))
                           | (~models.Q(verdict=APPROVAL_STEP_SUPERSEDED)
                              & models.Q(superseded_by__isnull=True))),
                name='approval_step_superseded_by_iff_superseded'),
            # 8. A carried step says why it was kept; only a carried step has a reason.
            models.CheckConstraint(
                condition=((models.Q(carried_from__isnull=True) & models.Q(carry_reason=''))
                           | (models.Q(carried_from__isnull=False)
                              & ~models.Q(carry_reason=''))),
                name='approval_step_carry_reason_iff_carried'),
            # 9. Only an approval is ever carried.
            models.CheckConstraint(
                condition=(models.Q(carried_from__isnull=True)
                           | models.Q(verdict=APPROVAL_STEP_APPROVED)),
                name='approval_step_carried_is_approved'),
            # 10. CHECK 5's two exemptions never meet on one row: a carried step is not a
            # proxy record (the original's proxy details stay on `carried_from`).
            models.CheckConstraint(
                condition=(models.Q(carried_from__isnull=True)
                           | models.Q(is_proxy=False)),
                name='approval_step_carried_not_proxy'),
        ]

    def __str__(self):
        return f"{self.request} — R{self.round} {self.party}: {self.verdict}"


class ApprovalAttachment(models.Model):
    """A file attached to one round of a request. APPEND-ONLY.

    A new round adds files; it never removes the previous round's, so an approver can
    always see what the earlier answer was given against. The storage fields mirror
    VendorOrderDocument's (bucket + path, signed URL built at request time).
    """

    request = models.ForeignKey(ApprovalRequest, on_delete=models.PROTECT,
                                related_name='attachments')
    round   = models.PositiveSmallIntegerField()
    label   = models.CharField(max_length=200, blank=True, default='')

    file_name    = models.CharField(max_length=255)   # Original filename, as uploaded
    bucket       = models.CharField(max_length=100)
    path         = models.CharField(max_length=500)   # Path within `bucket`
    file_type    = models.CharField(max_length=100, blank=True, default='')
    file_size_kb = models.PositiveIntegerField(default=0)

    uploaded_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='approval_attachments',
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)

    # S1.1 (D-A21): evidence for a PROXY decision, linked to the step it evidences.
    # Null for an ordinary round file. Written only by apply_approval_decision(), which
    # refuses it on a step that is not a proxy record.
    step = models.ForeignKey(
        ApprovalStep, on_delete=models.PROTECT, null=True, blank=True,
        related_name='evidence_files',
    )

    class Meta:
        ordering = ['round', 'uploaded_at', 'pk']

    def __str__(self):
        return f"{self.request} — R{self.round}: {self.file_name}"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'ApprovalAttachment is append-only — a new round adds files, it never '
                'edits an earlier one.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            "ApprovalAttachment is append-only — an earlier round's files stay.")


class MaterialApprovalDetail(models.Model):
    """What a material request proposes. 1:1 with a request of a material kind.

    WHAT IS PROPOSED IS ITS LINES (D-A28): MaterialApprovalLine, one row per material, each
    with its own make, specification, quantity and unit. A request raised or resubmitted
    since has at least one (approvals.py refuses none).

    `vendor_order` is required for pre-dispatch — the order whose goods are about to
    ship. `pre_order_request` optionally links a pre-dispatch request to the pre-order
    approval behind that order; older orders have none (D-A13). Both are enforced by
    create_approval_request(), because each depends on the request's kind.

    The BOQ-item picks (`boq_items`) are retired (D-A43): nothing ever filled them.
    """

    request = models.OneToOneField(ApprovalRequest, on_delete=models.PROTECT,
                                   related_name='material_detail')

    # LEGACY: one make, specification and free-text quantity for the whole request, as
    # requests were raised before material lines. Kept so those requests still read as
    # raised; no view and no chokepoint path writes them any more.
    proposed_make = models.CharField(max_length=200, blank=True, default='')  # Legacy — per line now
    specification = models.TextField(blank=True, default='')                  # Legacy — per line now
    quantity_note = models.TextField(blank=True, default='')                  # Legacy — lines hold quantities now

    vendor_order = models.ForeignKey(
        'VendorOrder', on_delete=models.PROTECT, null=True, blank=True,
        related_name='material_approvals',
    )
    pre_order_request = models.ForeignKey(
        ApprovalRequest, on_delete=models.PROTECT, null=True, blank=True,
        related_name='pre_dispatch_details',
    )

    def __str__(self):
        return f"{self.request} — {self.proposed_make or 'material'}"


class MaterialApprovalLine(models.Model):
    """One material a request proposes: what it is, its make and specification, and how
    much (D-A28). Written only by approvals.py — create_approval_request() writes a
    request's first lines, resubmit_approval_request() replaces them (lines may be added,
    edited or removed on a resubmit, D-A18).

    NOT APPEND-ONLY, unlike the rest of the approval records: a removed line is deleted.
    What each round was asked about lives in that round's ApprovalRoundSnapshot (D-A19),
    which every writer of lines also writes, in the same transaction.

    THE UNIT DECIDES THE QUANTITY (D-A30): a count unit takes a whole number, a measured
    unit up to two decimal places (projects/units.py). The chokepoint refuses anything
    else, never rounding, and three CHECKs hold it in the database as well.
    """

    detail = models.ForeignKey(MaterialApprovalDetail, on_delete=models.CASCADE,
                               related_name='lines')
    position = models.PositiveSmallIntegerField()  # 1, 2, 3… in the order SCM entered them; renumbered on each resubmit
    description = models.CharField(max_length=300)
    make = models.CharField(max_length=200, blank=True, default='')
    specification = models.TextField(blank=True, default='')
    quantity = models.DecimalField(max_digits=12, decimal_places=2)
    unit = models.CharField(max_length=20, choices=UNIT_CHOICES)  # A code from projects/units.py UNITS

    class Meta:
        ordering = ['detail', 'position']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gt=0),
                name='material_line_quantity_positive'),
            # Choices are a form's business; the database never sees them. A CHECK is
            # what keeps this column from drifting the way BOQItem.uom did.
            models.CheckConstraint(
                condition=models.Q(unit__in=UNIT_CODES),
                name='material_line_unit_known'),
            # A count unit holds a whole number. FLOOR, not TRUNC: they agree for every
            # value the quantity CHECK allows (all > 0), and Django's Floor() works on
            # SQLite (the test database) as well as Postgres.
            models.CheckConstraint(
                condition=(models.Q(unit__in=MEASURED_UNITS)
                           | models.Q(quantity=Floor(models.F('quantity')))),
                name='material_line_count_unit_whole'),
            models.UniqueConstraint(fields=['detail', 'position'],
                                    name='uniq_material_line_position'),
        ]

    def __str__(self):
        return f"{self.detail.request} — line {self.position}: {self.description}"


class ApprovalRoundSnapshot(models.Model):
    """What one round's approvers were asked about, frozen (D-A19). APPEND-ONLY.

    A resubmit may revise the request's own fields (D-A18), so the live row says what
    the request is NOW; this row says what it was when round N was put to its approvers.
    Written by create_approval_request() (round 1) and resubmit_approval_request() (the
    new round) in the same transaction, after the revision is applied. There is no
    update path: save() on an existing row and delete() both raise.

    `snapshot` stores display names beside ids (vendor, scope, material lines,
    assignees), so a later rename does not change what a past round shows. Schema:
    approvals._round_snapshot_payload(), "schema": 2 since material lines; rows written
    before them are schema 1 and stay as written. Requests raised before S1.1 have no
    snapshot; readers use approvals.round_snapshot(), which returns None for them.
    """

    request = models.ForeignKey(ApprovalRequest, on_delete=models.PROTECT,
                                related_name='round_snapshots')
    round   = models.PositiveSmallIntegerField()
    snapshot = models.JSONField()

    created_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='approval_round_snapshots',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['request', 'round']
        constraints = [
            models.UniqueConstraint(fields=['request', 'round'],
                                    name='uniq_approval_round_snapshot'),
        ]

    def __str__(self):
        return f"{self.request} — R{self.round} snapshot"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'ApprovalRoundSnapshot is append-only — a round records what its '
                'approvers were asked about, and that never changes.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            "ApprovalRoundSnapshot is append-only — a past round's record stays.")


class ApprovalOrderLink(models.Model):
    """An approved pre-order approval covering one PO/PI record (Approvals 3b).

    OPTIONAL, AND MANY-TO-MANY. One approval may cover several records and one record may
    be covered by several approvals; nothing warns about, blocks or counts a record with
    no link. A pre-dispatch request's `pre_order_request` (3a) is a separate relationship
    and creates no row here.

    Written by approvals.link_order_to_approval() and unlink_order_from_approval() only.
    The rules that depend on other rows — the approval is a pre-order approval, it is
    APPROVED, and the record's vendor is the approval's when the approval names one —
    are theirs; the database holds the two below.

    APPEND-ONLY APART FROM ONE UPDATE. A link is never deleted: removing it stamps
    removed_by, removed_at and removal_note, once, through
    unlink_order_from_approval()'s filter().update() — the only update path. save() on
    an existing row and delete() both raise. A removed link stays in History, and the
    same record can be linked again: the uniqueness below counts active links only.
    """

    approval = models.ForeignKey(ApprovalRequest, on_delete=models.PROTECT,
                                 related_name='order_links')
    vendor_order = models.ForeignKey('VendorOrder', on_delete=models.PROTECT,
                                     related_name='approval_links')

    linked_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='approval_order_links_made',
    )
    linked_at = models.DateTimeField(auto_now_add=True)

    removed_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='approval_order_links_removed',
    )
    removed_at   = models.DateTimeField(null=True, blank=True)
    removal_note = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['approval', 'linked_at', 'pk']
        constraints = [
            # One ACTIVE link per approval and record; removed links are history.
            models.UniqueConstraint(
                fields=['approval', 'vendor_order'],
                condition=models.Q(removed_at__isnull=True),
                name='uniq_approval_order_link_active'),
            # Removal is who, when and why together, or none of them.
            models.CheckConstraint(
                condition=((models.Q(removed_by__isnull=True)
                            & models.Q(removed_at__isnull=True)
                            & models.Q(removal_note=''))
                           | (models.Q(removed_by__isnull=False)
                              & models.Q(removed_at__isnull=False)
                              & ~models.Q(removal_note=''))),
                name='approval_order_link_removal_fields'),
        ]

    def __str__(self):
        return f"{self.approval} — PO/PI record #{self.vendor_order_id}"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'ApprovalOrderLink is append-only — a link is removed through '
                'approvals.unlink_order_from_approval(), never edited.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            'ApprovalOrderLink is append-only — a removed link stays in history.')


# ---------------------------------------------------------------------------
# Contractor bills 4a-1 (29 Sep 2026, D-A10, D-A31 .. D-A42)
#
# A contractor bill is an ApprovalRequest of kind contractor_bill: the Site Engineer
# confirms the work, then the PM signs off (D-A11, already sequenced by approvals._plan).
# What the bill IS — its site, amount, the contractor's own number and date, the PDF
# and the tasks it covers — lives here, 1:1 with the request, the way a material
# request's proposal lives on MaterialApprovalDetail.
#
# NOTHING HERE SAYS THE AMOUNT WAS CHECKED (B-16). There is no rate contract; the amount
# is what the contractor billed, recorded as billed.
# ---------------------------------------------------------------------------

class ContractorBillDetail(models.Model):
    """What one contractor bill claims. 1:1 with a contractor_bill ApprovalRequest.

    Written by approvals.create_approval_request() only; the rules that depend on other
    rows (the vendor is a contractor, the tasks are on `project`, the PDF is in the
    private bills bucket) are its refusals. The database holds the same-row rules below.

    ONE PROJECT PER BILL (D-A10, D-A31). The project is here, not on the request: the
    request's `projects` scope M2M is record-only (D-A2) and is set to this one project
    by the chokepoint so scope readers see the bill. A bill's ledger rows carry this
    project through utils._SUBJECT_PROJECT_RESOLVERS (D-A32).

    THE PDF IS IN A PRIVATE BUCKET (D-A40) and no URL is stored: bill_storage.bill_pdf_url()
    signs a short-lived link per page render. Each round's snapshot (schema 3) records
    the file too, so when 4b lets a resubmit replace these fields, an earlier round's PDF
    stays reachable from that round's snapshot. Stored bill PDFs are never deleted.
    """

    request = models.OneToOneField(ApprovalRequest, on_delete=models.PROTECT,
                                   related_name='bill_detail')
    # PROTECT: projects soft-delete; a bill must never lose the site it was raised against.
    project = models.ForeignKey(Project, on_delete=models.PROTECT,
                                related_name='contractor_bills')

    amount      = models.DecimalField(max_digits=12, decimal_places=2)  # As billed by the contractor, in rupees — not checked against any rate (B-16)
    bill_number = models.CharField(max_length=100)   # The contractor's own bill number, as printed on their bill (D-A41)
    bill_date   = models.DateField()                 # The date printed on the contractor's bill, not when SCM raised it

    pdf_file_name = models.CharField(max_length=255)   # Original filename, as uploaded
    pdf_bucket    = models.CharField(max_length=100)   # Always the private SUPABASE_BILLS_BUCKET at write time
    pdf_path      = models.CharField(max_length=500)   # Path within `pdf_bucket`
    pdf_size_kb   = models.PositiveIntegerField(default=0)

    tasks = models.ManyToManyField('Task', through='ContractorBillTask', blank=True,
                                   related_name='contractor_bills')

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(amount__gt=0),
                                   name='contractor_bill_amount_positive'),
            models.CheckConstraint(condition=~models.Q(bill_number=''),
                                   name='contractor_bill_number_required'),
            # D-A39: a bill is raised with its PDF, never without.
            models.CheckConstraint(
                condition=(~models.Q(pdf_file_name='') & ~models.Q(pdf_bucket='')
                           & ~models.Q(pdf_path='')),
                name='contractor_bill_pdf_required'),
        ]

    def __str__(self):
        return f"{self.request} — bill {self.bill_number}"


class ContractorBillTask(models.Model):
    """One task a contractor bill covers (D-A10). A task may be on several bills (D-A34):
    that is a warning (bill_rules.other_bill_warnings), never a block, so the only
    uniqueness is one row per task per bill.

    "The task is on the bill's project" crosses tables (task -> phase -> project), so the
    database cannot hold it; create_approval_request() refuses it. PROTECT at both ends,
    unlike a plain M2M whose auto-created rows CASCADE away without a word (the S1
    finding on approval scope): a bill must not silently stop naming a task.
    """

    detail = models.ForeignKey(ContractorBillDetail, on_delete=models.PROTECT,
                               related_name='task_links')
    task   = models.ForeignKey('Task', on_delete=models.PROTECT, related_name='bill_links')

    class Meta:
        ordering = ['detail', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['detail', 'task'],
                                    name='uniq_contractor_bill_task'),
        ]

    def __str__(self):
        return f"{self.detail} — {self.task}"


class PhaseRuleOverride(models.Model):
    """One phase rule bypassed by one out-of-sequence start (phase_rules.py, OPEX
    template v1 only). The start itself always proceeds — B-08: nothing here refuses.

    THE ROW EXISTS SO THE START IS EXPLAINED. It is written in the same transaction as
    the start (a task leaving Not Started, or a delivery challan being created for R1),
    with the reason EMPTY: the person who started the work is not asked for one. The
    site's PM side (user_can_manage_project) writes the reason later, from the project
    overview, or inline at the start when they are the one starting it. This is the
    20 Oct 2026 amendment of B-08 for phase rules (docs/execution-model.md §12).

    WRITTEN ONLY BY phase_rules.record_phase_rule_overrides(); EXPLAINED ONLY BY
    phase_rules.explain_phase_rule_override(), which writes reason, explained_by and
    explained_at together, once, by a conditional update. save() refuses to touch an
    existing row and delete() refuses always, so after that one update the row is
    append-only.
    """

    project = models.ForeignKey(
        Project, on_delete=models.PROTECT, related_name='phase_rule_overrides',
    )
    # Exactly one of task / delivery_challan is set (CHECK below): R1 is about the
    # challan's creation, every other rule about a task's start.
    task = models.ForeignKey(
        'Task', on_delete=models.PROTECT, null=True, blank=True,
        related_name='phase_rule_overrides',
    )
    delivery_challan = models.ForeignKey(
        DeliveryChallan, on_delete=models.PROTECT, null=True, blank=True,
        related_name='phase_rule_overrides',
    )
    rule_code = models.CharField(max_length=2)   # R1..R6, phase_rules.RULES
    rule_set = models.CharField(max_length=40)   # the template rules were read from, e.g. 'OPEX v1'
    rule_text = models.CharField(max_length=200)  # the wording shown at the start, kept as shown
    started_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='phase_rule_overrides_started',
    )
    started_at = models.DateTimeField(default=timezone.now)
    # The three explanation columns are one fact: all NULL (awaiting the PM's reason)
    # or all set. NULL rather than '' so "not yet explained" is not a blank string.
    reason = models.TextField(null=True, blank=True)
    explained_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='phase_rule_overrides_explained',
    )
    explained_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-started_at', '-pk']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(rule_code__in=['R1', 'R2', 'R3', 'R4', 'R5', 'R6']),
                name='phaseruleoverride_rule_code_valid'),
            # R1 hangs off the challan; every other rule off a task. Never both.
            models.CheckConstraint(
                condition=(models.Q(rule_code='R1', task__isnull=True,
                                    delivery_challan__isnull=False)
                           | (~models.Q(rule_code='R1') & models.Q(
                               task__isnull=False, delivery_challan__isnull=True))),
                name='phaseruleoverride_one_subject'),
            # Explained all at once or not at all, and never with a blank reason.
            models.CheckConstraint(
                condition=(models.Q(reason__isnull=True, explained_by__isnull=True,
                                    explained_at__isnull=True)
                           | (models.Q(reason__isnull=False, explained_by__isnull=False,
                                       explained_at__isnull=False)
                              & ~models.Q(reason=''))),
                name='phaseruleoverride_explanation_together'),
            # A task leaves Not Started once, and a challan is created once, so each
            # rule is bypassed at most once per subject.
            models.UniqueConstraint(
                fields=['task', 'rule_code'], condition=models.Q(task__isnull=False),
                name='uniq_phaseruleoverride_task_rule'),
            models.UniqueConstraint(
                fields=['delivery_challan', 'rule_code'],
                condition=models.Q(delivery_challan__isnull=False),
                name='uniq_phaseruleoverride_challan_rule'),
        ]

    def __str__(self):
        return f"{self.rule_code} — {self.rule_text} ({self.project_id})"

    @property
    def is_awaiting_reason(self):
        return self.explained_at is None

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'PhaseRuleOverride is append-only — the reason is written once, by '
                'phase_rules.explain_phase_rule_override().')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            'PhaseRuleOverride is append-only — an out-of-sequence start stays recorded.')


# ---------------------------------------------------------------------------
# Notification templates (T1, spec v0.1, rulings T-1 to T-22)
#
# The events themselves are code (notify_registry.NOTIFICATION_EVENTS); these rows
# hold what Admin may change about them: the wording of an email, and whether an
# event's channel is switched on. notify.notify() reads both; notify_admin.py is
# their only writer.
# ---------------------------------------------------------------------------

NOTIFY_CHANNEL_EMAIL    = 'email'
NOTIFY_CHANNEL_WHATSAPP = 'whatsapp'
NOTIFY_CHANNEL_CHOICES = [
    (NOTIFY_CHANNEL_EMAIL,    'Email'),
    (NOTIFY_CHANNEL_WHATSAPP, 'WhatsApp'),
]

NOTIFY_STATE_ACTIVE = 'active'
NOTIFY_STATE_PAUSED = 'paused'
NOTIFY_STATE_CHOICES = [
    (NOTIFY_STATE_ACTIVE, 'Active'),
    (NOTIFY_STATE_PAUSED, 'Paused'),
]


class NotificationTemplate(models.Model):
    """One numbered version of the wording of one event on one channel.

    R-7, THE THIRD VERSIONED TEMPLATE FAMILY after TaskTemplate and Checklist, and built
    the same way: content is editable only while the version is a draft, activate()
    archives the previous active version in the same transaction, and an archived
    version is never rewritten. A NotificationLog row points at the version it was
    rendered from (PROTECT), so "what did that email say" stays answerable.

    THE CONTENT LIVES ON THIS ROW, not on child rows as it does for the other two
    families, so the guard is in save(): it loads the stored row and asks the shared
    _require_draft_template() only when a content field changed. A status-only save —
    activate(), and the archive inside it — passes.

    No row for an event and channel means notify() renders the registry's code default.

    ENFORCEMENT LIMIT, as for the other two families: QuerySet.update() bypasses save().
    activate()'s archive update writes `status` only.

    T2: AT MOST ONE OPEN DRAFT per event and channel (uniq_draft_notification_template).
    A draft is left by activating it or discarding it. DISCARDED is a fourth status the
    other two families do not have: a draft that was test-sent cannot be deleted, because
    the test's NotificationLog row points at it (PROTECT), so notify_admin.discard_draft()
    marks it discarded instead and it stays as the record of what was test-sent. It is
    frozen like an archived version and never served. delete() refuses anything but a
    draft.
    """

    DRAFT     = 'draft'
    ACTIVE    = 'active'
    ARCHIVED  = 'archived'
    DISCARDED = 'discarded'
    STATUS_CHOICES = [
        (DRAFT,     'Draft'),
        (ACTIVE,    'Active'),
        (ARCHIVED,  'Archived'),
        (DISCARDED, 'Discarded'),
    ]

    WA_PENDING   = 'pending'
    WA_SUBMITTED = 'submitted'
    WA_APPROVED  = 'approved'
    WA_REJECTED  = 'rejected'
    WA_APPROVAL_CHOICES = [
        (WA_PENDING,   'Pending'),
        (WA_SUBMITTED, 'Submitted'),
        (WA_APPROVED,  'Approved'),
        (WA_REJECTED,  'Rejected'),
    ]

    # What save() treats as content: every field a rendered message, or the record of
    # which message this is, is read from. `status` and the WhatsApp approval state are
    # deliberately absent — they are where the version stands, not what it says.
    # wa_approval_status IS THE ONE DELIBERATE EXCEPTION to "frozen outside draft": Meta
    # reviews a WhatsApp template in Interakt after it has been submitted, so its approval
    # state changes on a version whose wording is already fixed (T2, A4). The stamps
    # (updated_*, activated_at) are absent too; they record the version's history.
    CONTENT_FIELDS = ('event_code', 'channel', 'version_no', 'subject', 'body',
                      'button_label', 'wa_template_name', 'wa_language', 'wa_slots',
                      'change_note')

    event_code   = models.CharField(max_length=100)  # notify_registry event code; not an FK because events are code
    channel      = models.CharField(max_length=10, choices=NOTIFY_CHANNEL_CHOICES)
    version_no   = models.PositiveIntegerField()
    status       = models.CharField(max_length=10, choices=STATUS_CHOICES, default=DRAFT)
    subject      = models.CharField(max_length=255, blank=True)
    body         = models.TextField(blank=True)
    button_label = models.CharField(max_length=60, blank=True)  # Text of the one button the layout draws when the send has a link

    # WhatsApp only (reserved: no event declares the channel yet).
    wa_template_name   = models.CharField(max_length=100, blank=True)  # Interakt/Meta template name the version is registered under
    wa_language        = models.CharField(max_length=10, blank=True)   # Meta language code, e.g. 'en'
    wa_approval_status = models.CharField(max_length=10, choices=WA_APPROVAL_CHOICES, blank=True)
    wa_slots           = models.JSONField(default=list, blank=True)  # Ordered variable names, header slot first, as Interakt counts them

    created_by  = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='notification_templates_created',
    )
    created_at  = models.DateTimeField(auto_now_add=True)
    change_note = models.TextField()  # Why this version exists; required (CHECK below)
    # T2. Set by notify_admin.update_draft() on every save of a draft's wording. A test
    # send counts towards activation only if it was sent after the later of created_at
    # and updated_at, so wording changed after its test cannot go live untested (P3).
    updated_by  = models.ForeignKey(
        'UserProfile', null=True, blank=True, on_delete=models.PROTECT,
        related_name='notification_templates_updated',
    )
    updated_at   = models.DateTimeField(null=True, blank=True)  # Last save of the draft's wording; NULL = never edited since created
    activated_at = models.DateTimeField(null=True, blank=True)  # Stamped by activate(); switching the event on needs a test sent after it (A7)

    class Meta:
        ordering = ['event_code', 'channel', '-version_no']
        constraints = [
            models.UniqueConstraint(
                fields=['event_code', 'channel', 'version_no'],
                name='uniq_notification_template_version',
            ),
            # At most ONE open draft per event and channel (T2, A1). Discarded drafts are
            # not 'draft', so they never block a new one.
            models.UniqueConstraint(
                fields=['event_code', 'channel'],
                condition=models.Q(status='draft'),   # literal: a nested Meta cannot see DRAFT
                name='uniq_draft_notification_template',
            ),
            # At most ONE active version per event and channel; any number of draft and
            # archived versions beside it. Same shape as uniq_active_checklist_per_code.
            models.UniqueConstraint(
                fields=['event_code', 'channel'],
                condition=models.Q(status='active'),   # literal: a nested Meta cannot see ACTIVE
                name='uniq_active_notification_template',
            ),
            models.CheckConstraint(
                condition=~models.Q(change_note=''),
                name='notification_template_change_note_required',
            ),
        ]

    def __str__(self):
        return f"{self.event_code}/{self.channel} v{self.version_no} ({self.status})"

    @property
    def is_editable(self):
        """Content may be changed only while the version is a draft (R-7)."""
        return self.status == self.DRAFT

    def save(self, *args, **kwargs):
        if self.pk is not None:
            stored = NotificationTemplate.objects.filter(pk=self.pk).first()
            if stored is not None and any(
                    getattr(stored, f) != getattr(self, f) for f in self.CONTENT_FIELDS):
                # The STORED status decides, not the in-memory one: setting status back
                # to draft on an archived object must not unlock its content.
                _require_draft_template(stored, 'notification template content')
        return super().save(*args, **kwargs)

    def activate(self):
        """Make this draft the active version, archiving the current active one.

        Both writes happen in ONE transaction, so there is no instant at which an event
        and channel have two active versions or none. The same body as
        Checklist.activate() by intent. notify_admin.activate() validates first; this
        method does not, so it is not to be called directly by a screen.
        """
        if self.status != self.DRAFT:
            raise TemplateVersionLocked(
                f"Only a draft version can be activated; {self} is '{self.status}'."
            )
        with transaction.atomic():
            # filter().update() rather than load-and-save: the archive and the
            # activation must not interleave with a concurrent activate() of a third
            # version, and the partial unique constraint is what adjudicates a race.
            NotificationTemplate.objects.filter(
                event_code=self.event_code, channel=self.channel, status=self.ACTIVE,
            ).exclude(pk=self.pk).update(status=self.ARCHIVED)

            self.status = self.ACTIVE
            self.activated_at = timezone.now()
            self.save(update_fields=['status', 'activated_at'])
        return self

    def delete(self, *args, **kwargs):
        # Only a draft may be deleted: an active version is live, and an archived or
        # discarded one is the record of what was sent or test-sent. A draft that was
        # test-sent still fails, on the log row's PROTECT, which is why
        # notify_admin.discard_draft() falls back to marking it discarded.
        if self.status != self.DRAFT:
            raise TemplateVersionLocked(
                f"Only a draft version can be deleted; {self} is '{self.status}'."
            )
        return super().delete(*args, **kwargs)


class NotificationEventSetting(models.Model):
    """Whether one event's channel is switched on: the current state only.

    No row means the registry's default_state for the event. Written only by
    notify_admin.set_state(), which writes a NotificationEventSettingChange beside it
    in the same transaction; the history is that table, not this one.
    """

    event_code = models.CharField(max_length=100)  # notify_registry event code
    channel    = models.CharField(max_length=10, choices=NOTIFY_CHANNEL_CHOICES)
    is_active  = models.BooleanField()
    changed_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='notification_settings_changed',
    )
    changed_at = models.DateTimeField(auto_now=True)
    reason     = models.TextField()  # The reason given for the latest change; the full trail is in NotificationEventSettingChange

    class Meta:
        ordering = ['event_code', 'channel']
        constraints = [
            models.UniqueConstraint(fields=['event_code', 'channel'],
                                    name='uniq_notification_event_setting'),
        ]

    def __str__(self):
        state = NOTIFY_STATE_ACTIVE if self.is_active else NOTIFY_STATE_PAUSED
        return f"{self.event_code}/{self.channel}: {state}"


class NotificationEventSettingChange(models.Model):
    """One switch of an event's channel on or off, with its reason. APPEND-ONLY.

    save() on an existing row and delete() both raise, as ApprovalRoundSnapshot's do.
    Written only by notify_admin.set_state().
    """

    event_code = models.CharField(max_length=100)  # notify_registry event code
    channel    = models.CharField(max_length=10, choices=NOTIFY_CHANNEL_CHOICES)
    from_state = models.CharField(max_length=10, choices=NOTIFY_STATE_CHOICES)  # Effective state before: the setting row, or the registry default when there was none
    to_state   = models.CharField(max_length=10, choices=NOTIFY_STATE_CHOICES)
    changed_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='notification_setting_changes',
    )
    changed_at = models.DateTimeField(auto_now_add=True)
    reason     = models.TextField()

    class Meta:
        ordering = ['-changed_at', '-pk']
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(reason=''),
                name='notification_setting_change_reason_required',
            ),
        ]

    def __str__(self):
        return f"{self.event_code}/{self.channel}: {self.from_state} -> {self.to_state}"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'NotificationEventSettingChange is append-only — a switch made stays '
                'recorded; a correction is another change.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            'NotificationEventSettingChange is append-only — rows are never deleted.')


class NamedRecipientsNotAllowed(Exception):
    """Raised when a NotificationEventRecipient is added for an event whose registry entry
    does not opt in to named recipients (NTF-DCG 5b, ruling N2)."""


class NotificationEventRecipient(models.Model):
    """One person Admin named to receive an event, on top of the people the event's own
    code resolves (NTF-DCG 5b, ruling N1). notify.notify_now() merges the ACTIVE rows of an
    opted-in event into every send.

    A RECORD TRAIL, NOT A SETTING. Rows are never deleted: removing someone sets the
    removed_* fields once, and that row then never changes again. Re-adding the same person
    later is a NEW row, so the history shows every period they were on the list, who put
    them there and why. save() enforces it: on an existing row the only change allowed is
    the one removal, and any save on a removed row raises.

    Active = removed_at IS NULL; the partial unique constraint allows one active row per
    (event_code, recipient), however many removed ones exist. Written only by notify_admin
    (add_named_recipient / remove_named_recipient).
    """

    event_code    = models.CharField(max_length=100)  # notify_registry event code; the event must declare named_recipients=True (checked on add)
    recipient     = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='named_notification_events',
    )
    added_by      = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='named_recipients_added',
    )
    added_at      = models.DateTimeField(auto_now_add=True)
    add_reason    = models.TextField()  # Why Admin named this person; mandatory (CHECK)
    removed_by    = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='named_recipients_removed',
    )
    removed_at    = models.DateTimeField(null=True, blank=True)  # NULL = active; set once, on removal
    remove_reason = models.TextField(blank=True, default='')  # Set together with removed_by/removed_at (CHECK)

    # The fields fixed at add; save() refuses a change to any of them.
    _ADD_FIELDS = ('event_code', 'recipient_id', 'added_by_id', 'added_at', 'add_reason')

    class Meta:
        ordering = ['event_code', 'added_at', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['event_code', 'recipient'],
                condition=models.Q(removed_at__isnull=True),
                name='notification_event_recipient_one_active',
            ),
            models.CheckConstraint(
                condition=~models.Q(add_reason=''),
                name='notification_event_recipient_add_reason_required',
            ),
            # Removal is all three fields or none of them.
            models.CheckConstraint(
                condition=(
                    models.Q(removed_by__isnull=True, removed_at__isnull=True,
                             remove_reason='')
                    | (models.Q(removed_by__isnull=False, removed_at__isnull=False)
                       & ~models.Q(remove_reason=''))
                ),
                name='notification_event_recipient_removal_all_or_none',
            ),
        ]

    def __str__(self):
        state = 'removed' if self.removed_at else 'active'
        return f"{self.event_code}: {self.recipient_id} ({state})"

    @property
    def is_active(self):
        return self.removed_at is None

    def save(self, *args, **kwargs):
        if self.pk is None:
            # N2: the model is the backstop; notify_admin refuses first with a message.
            event = NOTIFICATION_EVENTS.get(self.event_code)
            if event is None or not event.named_recipients:
                raise NamedRecipientsNotAllowed(
                    f'{self.event_code!r} does not take named recipients.')
            if self.removed_at is not None:
                raise AppendOnlyViolation(
                    'A named recipient is added active; removal is a later save.')
            return super().save(*args, **kwargs)
        stored = type(self).objects.filter(pk=self.pk).first()
        if stored is None:
            raise AppendOnlyViolation('NotificationEventRecipient rows are never re-created.')
        if stored.removed_at is not None:
            raise AppendOnlyViolation(
                'A removed named recipient stays removed; re-adding is a new row.')
        if any(getattr(self, f) != getattr(stored, f) for f in self._ADD_FIELDS):
            raise AppendOnlyViolation(
                'A named recipient row changes only once, when it is removed.')
        if self.removed_at is None:
            raise AppendOnlyViolation(
                'The only change to an active named recipient is its removal.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            'NotificationEventRecipient rows are never deleted; removal sets removed_*.')


# ---------------------------------------------------------------------------
# Contractor attendance — ATT-B1 (ATTENDANCE_AUDIT.md, rulings 1-11)
# ---------------------------------------------------------------------------

class ContractorAttendance(models.Model):
    """One contractor crew on one site for one trade on one IST day: a headcount, a time
    in, an optional time out and a group photo (ATT-B1). A contractor-billing input
    (ruling 1): one person per entry is one man-day; hours are shown, never counted.

    Written by projects/attendance.py and nothing else, each write in one transaction with
    its ContractorAttendanceRevision row: the same-day flow (create_attendance(),
    update_attendance(), set_time_out(), void_attendance() — ATT-B1), the past-day flow
    (correct_attendance(), create_late_attendance(), a corrector's void — ATT-B2) and SCM
    mapping (map_attendance(), remap_attendance(), map_attendance_group() — ATT-B3).
    `date` is timezone.localdate() for a same-day entry and a day 1-7 back for a late one,
    set by the writer, never edited afterwards (ruling 10).

    THE CONTRACTOR is a Vendor of kind contractor or both (the bill's rule), or — the
    "Contractor not listed" path — no Vendor and a typed name, normalised by the writer
    (stripped, inner whitespace collapsed) so the unique index below can compare it
    case-blind. Such an entry is not billable until SCM or Admin maps it to a Vendor
    (ATT-B3): the typed name then moves to `original_unlisted_name` and
    `unlisted_contractor_name` is blanked, so "exactly one source" still holds.

    VOIDED, NEVER DELETED (ruling 11): a voided entry stays on record with its note, stops
    counting, and stops holding its contractor/trade/day slot — both unique indexes are
    partial on is_voided=False.

    THE PHOTO IS PRIVATE: the bills bucket, as QA/QC visit photos; no URL stored, a link is
    signed at the click. A replaced photo is never deleted — its path stays in the
    revision's `before` snapshot.

    THE PHOTO IS OPTIONAL (ATT-B5): an entry may carry none — the three photo columns are
    then all blank, and the page shows a "No photo" chip so billing can tell such entries
    apart (the Summary's "of which without photo" line). One can be added later by a
    same-day edit or a correction; an uploaded photo can be replaced, never removed.
    """

    CIVIL              = 'CIVIL'
    STRUCTURE_MOUNTING = 'STRUCTURE_MOUNTING'
    ELECTRICAL         = 'ELECTRICAL'
    OTHER              = 'OTHER'
    TRADE_CHOICES = [
        (CIVIL,              'Civil'),
        (STRUCTURE_MOUNTING, 'Structure/Mounting'),
        (ELECTRICAL,         'Electrical'),
        (OTHER,              'Other'),
    ]
    HEADCOUNT_MIN = 1
    HEADCOUNT_MAX = 500

    project = models.ForeignKey(Project, on_delete=models.PROTECT,
                                related_name='contractor_attendance')
    date = models.DateField()  # IST day of the entry, set by the writer from timezone.localdate()
    contractor = models.ForeignKey(  # NULL only on the "Contractor not listed" path
        Vendor, on_delete=models.PROTECT, null=True, blank=True,
        related_name='attendance_entries',
    )
    unlisted_contractor_name = models.CharField(max_length=120, blank=True, default='')  # typed name when the contractor is not listed; '' otherwise
    original_unlisted_name = models.CharField(max_length=120, blank=True, default='')  # ATT-B3: the typed name an SCM mapping replaced; '' if never mapped
    trade = models.CharField(max_length=20, choices=TRADE_CHOICES)
    trade_remark = models.CharField(max_length=120, blank=True, default='')  # required for Other, '' for every other trade
    headcount = models.PositiveSmallIntegerField()  # people in the crew; each one is one man-day
    time_in = models.TimeField()
    time_out = models.TimeField(null=True, blank=True)  # NULL = still open; same day, after time_in (no night shifts)
    photo_file_name = models.CharField(max_length=255, blank=True, default='')  # original filename, as uploaded; '' = no photo (ATT-B5)
    photo_bucket = models.CharField(max_length=100, blank=True, default='')     # the private bills bucket at write time; '' = no photo
    photo_path = models.CharField(max_length=500, blank=True, default='')       # path within `photo_bucket`; '' = no photo
    photo_size_kb = models.PositiveIntegerField(default=0)
    # EXIF DateTimeOriginal read in the browser, shown beside the photo as evidence only.
    # NULL when the image carried none, or there is no photo. recorded_at / updated_at are
    # the authority.
    photo_taken_at = models.DateTimeField(null=True, blank=True)
    recorded_by = models.ForeignKey('UserProfile', on_delete=models.PROTECT,
                                    related_name='attendance_recorded')
    recorded_at = models.DateTimeField(default=timezone.now)  # server time of the create
    updated_at = models.DateTimeField(default=timezone.now)   # server time of the latest write, set by the writer
    is_voided = models.BooleanField(default=False)
    void_note = models.TextField(blank=True, default='')  # why it was voided; set only by void_attendance()
    voided_by = models.ForeignKey('UserProfile', on_delete=models.PROTECT, null=True,
                                  blank=True, related_name='attendance_voided')
    voided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['project', 'date', 'is_voided', 'time_in', 'pk']
        constraints = [
            # Exactly one way of naming the contractor: the Vendor, or a typed name.
            models.CheckConstraint(
                condition=(
                    (models.Q(contractor__isnull=False) & models.Q(unlisted_contractor_name=''))
                    | (models.Q(contractor__isnull=True) & ~models.Q(unlisted_contractor_name=''))
                ),
                name='attendance_one_contractor_source'),
            models.CheckConstraint(
                condition=models.Q(headcount__gte=1) & models.Q(headcount__lte=500),
                name='attendance_headcount_range'),
            # No night shifts (ruling 4): a time out is later than the time in, same day.
            models.CheckConstraint(
                condition=models.Q(time_out__isnull=True) | models.Q(time_out__gt=models.F('time_in')),
                name='attendance_time_out_after_in'),
            models.CheckConstraint(
                condition=models.Q(trade__in=['CIVIL', 'STRUCTURE_MOUNTING', 'ELECTRICAL', 'OTHER']),
                name='attendance_trade_known'),
            # Other says what the trade is (ruling 3).
            models.CheckConstraint(
                condition=~models.Q(trade='OTHER') | ~models.Q(trade_remark=''),
                name='attendance_other_trade_remark'),
            # The photo is optional (ATT-B5), but its three columns are one fact: all set
            # or all blank, as on PunchPointEvent.
            models.CheckConstraint(
                condition=(models.Q(photo_file_name='', photo_bucket='', photo_path='')
                           | (~models.Q(photo_file_name='') & ~models.Q(photo_bucket='')
                              & ~models.Q(photo_path=''))),
                name='attendance_photo_all_or_none'),
            # A void always says why (ruling 6).
            models.CheckConstraint(
                condition=models.Q(is_voided=False) | ~models.Q(void_note=''),
                name='attendance_void_note_required'),
            # Who and when travel with the flag, both ways.
            models.CheckConstraint(
                condition=(
                    (models.Q(is_voided=False) & models.Q(voided_by__isnull=True)
                     & models.Q(voided_at__isnull=True))
                    | (models.Q(is_voided=True) & models.Q(voided_by__isnull=False)
                       & models.Q(voided_at__isnull=False))
                ),
                name='attendance_void_fields_together'),
            # One live entry per site + contractor + trade + day (ruling 2). Partial, so a
            # voided entry frees its slot (ruling 11).
            models.UniqueConstraint(
                fields=['project', 'date', 'contractor', 'trade'],
                condition=models.Q(is_voided=False, contractor__isnull=False),
                name='uniq_attendance_contractor_trade_day'),
            # The same for a not-listed name, compared case-blind. The writer has already
            # stripped it and collapsed inner whitespace, so " raju  civil" meets
            # "Raju Civil" here.
            models.UniqueConstraint(
                models.F('project'), models.F('date'), Lower('unlisted_contractor_name'),
                models.F('trade'),
                condition=models.Q(is_voided=False, contractor__isnull=True),
                name='uniq_attendance_unlisted_trade_day'),
        ]

    def __str__(self):
        return f"{self.project_id} {self.date} — {self.contractor_label} ({self.get_trade_display()})"

    @property
    def contractor_label(self):
        """The name to show: the Vendor's (even when it has since been deactivated), or
        the typed name."""
        return self.contractor.name if self.contractor_id else self.unlisted_contractor_name

    @property
    def trade_label(self):
        """The trade as shown: Other carries its remark."""
        if self.trade == self.OTHER:
            return f"Other — {self.trade_remark}"
        return self.get_trade_display()


class ContractorAttendanceRevision(models.Model):
    """One write to a ContractorAttendance entry (ATT-B1). APPEND-ONLY.

    Written by projects/attendance.py and nothing else, in the same transaction as the
    write it records, with the entry row locked. `before` and `after` are
    attendance.attendance_snapshot() either side of it ("schema": 1 up to ATT-B2, 2 from
    ATT-B3, which adds original_unlisted_name — read old rows with .get()), photo path
    included, so a replaced photo stays findable. `before` is NULL for CREATED only.

    CONFIRMED (ATT-B3) records a past-day correction that changed nothing: the entry is
    not saved, `before` equals `after`, and the note says what was checked. MAPPED records
    an SCM mapping of a not-listed name, or a change of that mapping.

    PROTECT on the entry: an entry with history cannot be deleted. save() on an existing
    row and delete() both raise; a queryset update()/delete() bypasses both, as for
    every append-only model here.
    """

    CREATED  = 'CREATED'
    EDITED   = 'EDITED'
    TIME_OUT = 'TIME_OUT'
    VOIDED   = 'VOIDED'
    MAPPED    = 'MAPPED'
    CONFIRMED = 'CONFIRMED'
    ACTION_CHOICES = [
        (CREATED,   'Created'),
        (EDITED,    'Edited'),
        (TIME_OUT,  'Time out marked'),
        (VOIDED,    'Voided'),
        (MAPPED,    'Mapped'),
        (CONFIRMED, 'Confirmed'),
    ]

    attendance = models.ForeignKey(ContractorAttendance, on_delete=models.PROTECT,
                                   related_name='revisions')
    action = models.CharField(max_length=10, choices=ACTION_CHOICES)
    before = models.JSONField(null=True, blank=True)  # snapshot before the write; NULL for CREATED
    after = models.JSONField()                        # snapshot after the write
    note = models.TextField(blank=True, default='')   # why: required on VOIDED and CONFIRMED; set on a B2 correction, late CREATED and a re-mapping; '' otherwise
    changed_by = models.ForeignKey('UserProfile', on_delete=models.PROTECT,
                                   related_name='attendance_revisions')
    changed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['attendance', 'changed_at', 'pk']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(action__in=['CREATED', 'EDITED', 'TIME_OUT', 'VOIDED',
                                               'MAPPED', 'CONFIRMED']),
                name='attendance_revision_action_known'),
            # Only a create has nothing before it.
            models.CheckConstraint(
                condition=(models.Q(action='CREATED', before__isnull=True)
                           | (~models.Q(action='CREATED') & models.Q(before__isnull=False))),
                name='attendance_revision_before_unless_created'),
            models.CheckConstraint(
                condition=~models.Q(action='VOIDED') | ~models.Q(note=''),
                name='attendance_revision_void_note'),
            # A confirmation is only its reason (ATT-B3 ruling 10): nothing changed, so
            # without the note the row would say nothing.
            models.CheckConstraint(
                condition=~models.Q(action='CONFIRMED') | ~models.Q(note=''),
                name='attendance_revision_confirmed_note'),
        ]

    def __str__(self):
        return f"{self.attendance_id} — {self.action} by {self.changed_by_id}"

    # The deliberate exception to the no-save()-override rule (ATT-B1 ruling E): the house append-only guard, it only refuses.
    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AppendOnlyViolation(
                'ContractorAttendanceRevision is append-only — a past write to an '
                'attendance entry is never rewritten.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyViolation(
            "ContractorAttendanceRevision is append-only — an entry's history stays.")


# ---------------------------------------------------------------------------
# TD-B1 — Tender-wide documents (rulings R1-R9, TD_A_AUDIT.md)
# ---------------------------------------------------------------------------

#: Who may read a tender document, chosen at upload (R9). Management only is the default.
TENDER_DOC_SITE_TEAM  = 'site_team'
TENDER_DOC_MANAGEMENT = 'management'
TENDER_DOC_VISIBILITY_CHOICES = [
    (TENDER_DOC_SITE_TEAM,  'Site team'),
    (TENDER_DOC_MANAGEMENT, 'Management only'),
]

#: What a tender document is (P3, accepted as proposed).
TENDER_DOC_CATEGORY_CHOICES = [
    ('technical_spec',   'Technical specification'),
    ('approved_makes',   'Approved make list'),
    ('drawing_standard', 'Drawing or SLD standard'),
    ('hse',              'HSE and safety'),
    ('client_letter',    'Client letter or circular'),
    ('tender_loa',       'Tender or LOA'),
    ('other',            'Other'),
]

#: The shortest void reason the database accepts (the DC withdraw uses the same 10).
TENDER_DOC_VOID_REASON_MIN = 10


class TenderDocument(models.Model):
    """A file uploaded once at tender (Program) level and shown on every OPEX site under
    that tender (TD-B1).

    WHO READS IT is the `visibility` class, chosen at upload: Management only (the
    default) or Site team, which Site Engineers read. A Site team row always carries the
    uploader's no-prices confirmation, who and when, held by a CHECK (R9) — the
    DeliveryChallanAttachment precedent, since both are files a Site Engineer opens.

    STORAGE (R6): the private delivery bucket, path `program/<program_id>/<uuid4>.<ext>`.
    The bucket and path are stored, never a URL; tender_documents.signed_tender_document_url()
    mints a 300-second link per click, in the bucket recorded on the row (TD-B1a), so a
    later change to SUPABASE_DELIVERY_BUCKET never redirects an existing document.

    NOTHING IS DELETED. A replacement is a new row, and the old row points at it through
    `superseded_by` (R7, one link deep, the DesignFile shape). A wrong file is voided with
    a reason: when, who and why together, or none of them. The views (B2) write both;
    this model has no save() override and no signal (locked rule).

    READ GATES live in permissions.py: tender_docs_enabled_for_site(),
    user_can_view_tender_document(), user_can_view_tender_document_history().
    """

    # PROTECT: a Program soft-deletes, and a document must never take its tender with it.
    # db_index=False because the named (program, voided_at) index in Meta leads with this
    # column and already serves every lookup by program; Django's automatic FK index
    # would duplicate it (TD-B1a).
    program = models.ForeignKey(
        Program, on_delete=models.PROTECT, related_name='tender_documents',
        db_index=False,
    )
    title = models.CharField(max_length=200)
    category = models.CharField(max_length=20, choices=TENDER_DOC_CATEGORY_CHOICES)
    visibility = models.CharField(
        max_length=12, choices=TENDER_DOC_VISIBILITY_CHOICES,
        default=TENDER_DOC_MANAGEMENT,
    )

    storage_bucket = models.CharField(max_length=100)             # the bucket the file was uploaded to, recorded at write time; links are signed here, never in today's configured bucket (TD-B1a)
    storage_path = models.CharField(max_length=500, unique=True)  # within storage_bucket; uuid filename, never a URL (R6)
    original_filename = models.CharField(max_length=255)          # as uploaded; never used in the path
    content_type = models.CharField(max_length=100)               # canonical type from validate_dc_document, not the browser's claim
    size_bytes = models.PositiveIntegerField()                    # bytes; at most 20 MB (validate_dc_document, R3)

    uploaded_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='tender_documents_uploaded',
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)

    # R9: the uploader's confirmation that the file shows no price. Required (CHECK) for a
    # Site team row; may also be recorded on a Management only row.
    no_prices_confirmed_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='tender_documents_no_prices_confirmed',
    )
    no_prices_confirmed_at = models.DateTimeField(null=True, blank=True)

    # R7: the row that replaced this one. PROTECT, not SET_NULL (TD-B1 brief): a
    # replacement can never be deleted out from under the row it superseded, so the chain
    # cannot lose a link. db_index=False because Meta declares the (superseded_by) index by
    # name, and the FK's own index would duplicate it.
    superseded_by = models.ForeignKey(
        'self', on_delete=models.PROTECT, null=True, blank=True,
        related_name='supersedes', db_index=False,
    )
    superseded_at = models.DateTimeField(null=True, blank=True)

    voided_by = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, null=True, blank=True,
        related_name='tender_documents_voided',
    )
    voided_at = models.DateTimeField(null=True, blank=True)  # NULL = not voided
    void_reason = models.TextField(blank=True, default='')  # mandatory once voided, >= TENDER_DOC_VOID_REASON_MIN chars

    class Meta:
        ordering = ['program', '-uploaded_at', '-pk']
        indexes = [
            # The site card's read: one Program's unvoided documents.
            models.Index(fields=['program', 'voided_at'], name='tender_doc_program_voided'),
            # "Is this row superseded", and the reverse walk to its predecessor.
            models.Index(fields=['superseded_by'], name='tender_doc_superseded_by'),
        ]
        constraints = [
            # R9: a Site team document is readable by Site Engineers, so it is stored only
            # with the no-prices confirmation, who and when.
            models.CheckConstraint(
                condition=(~models.Q(visibility=TENDER_DOC_SITE_TEAM)
                           | (models.Q(no_prices_confirmed_by__isnull=False)
                              & models.Q(no_prices_confirmed_at__isnull=False))),
                name='tender_doc_site_team_no_prices'),
            # The confirmation is one fact: who and when together, or neither.
            models.CheckConstraint(
                condition=(models.Q(no_prices_confirmed_by__isnull=True,
                                    no_prices_confirmed_at__isnull=True)
                           | models.Q(no_prices_confirmed_by__isnull=False,
                                      no_prices_confirmed_at__isnull=False)),
                name='tender_doc_no_prices_together'),
            # R7: superseded by whom and when, together or neither.
            models.CheckConstraint(
                condition=(models.Q(superseded_by__isnull=True, superseded_at__isnull=True)
                           | models.Q(superseded_by__isnull=False,
                                      superseded_at__isnull=False)),
                name='tender_doc_superseded_together'),
            # A row cannot replace itself. A NULL superseded_by makes the comparison NULL,
            # which a CHECK passes, so a live row is unaffected.
            models.CheckConstraint(
                condition=~models.Q(superseded_by=models.F('pk')),
                name='tender_doc_not_self_superseded'),
            # Void: when, who and a reason of at least TENDER_DOC_VOID_REASON_MIN
            # characters, or none of them. The database counts characters as stored, so
            # the view must strip the reason before writing it.
            models.CheckConstraint(
                condition=((models.Q(voided_at__isnull=True)
                            & models.Q(voided_by__isnull=True)
                            & models.Q(void_reason=''))
                           | (models.Q(voided_at__isnull=False)
                              & models.Q(voided_by__isnull=False)
                              & models.Q(GreaterThanOrEqual(Length('void_reason'),
                                                            TENDER_DOC_VOID_REASON_MIN)))),
                name='tender_doc_void_fields'),
        ]

    def __str__(self):
        return f"{self.program} — {self.title}"


class TenderDocumentOpen(models.Model):
    """One open of a tender document: who, when, and the site card it was opened from (R5).

    The feature's dedicated access log. Opens are never written to ActivityLog: the site
    timeline is read by everyone on the site, and a Management only document's open must
    not appear there. Written by tender_documents.log_tender_document_open(), one row per
    signed link minted.
    """

    # db_index=False because the named (document, opened_at) index in Meta leads with this
    # column; Django's automatic FK index would duplicate it (TD-B1a).
    document = models.ForeignKey(
        TenderDocument, on_delete=models.PROTECT, related_name='opens', db_index=False,
    )
    user = models.ForeignKey(
        'UserProfile', on_delete=models.PROTECT, related_name='tender_document_opens',
    )
    # The site whose card the link was clicked on; null for an open from anywhere else (B3
    # decides whether one exists). PROTECT, as projects soft-delete.
    project = models.ForeignKey(
        Project, on_delete=models.PROTECT, null=True, blank=True,
        related_name='tender_document_opens',
    )
    opened_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-opened_at', '-pk']
        indexes = [
            # "Who opened this document, latest first."
            models.Index(fields=['document', 'opened_at'], name='tender_doc_open_doc_time'),
        ]

    def __str__(self):
        return f"{self.document_id} opened by {self.user_id} at {self.opened_at}"


# ---------------------------------------------------------------------------
# OCF-B1 — the Order Confirmation: what the customer ordered, typed by the site's BD
# ---------------------------------------------------------------------------

#: The states a customer's address may name (28 states, 8 union territories). Stored as
#: the name itself. Project.state is free text and holds many spellings;
#: order_confirmation.STATE_SPELLINGS maps them onto this list.
INDIAN_STATES = (
    'Andhra Pradesh', 'Arunachal Pradesh', 'Assam', 'Bihar', 'Chhattisgarh', 'Goa',
    'Gujarat', 'Haryana', 'Himachal Pradesh', 'Jharkhand', 'Karnataka', 'Kerala',
    'Madhya Pradesh', 'Maharashtra', 'Manipur', 'Meghalaya', 'Mizoram', 'Nagaland',
    'Odisha', 'Punjab', 'Rajasthan', 'Sikkim', 'Tamil Nadu', 'Telangana', 'Tripura',
    'Uttar Pradesh', 'Uttarakhand', 'West Bengal',
    'Andaman and Nicobar Islands', 'Chandigarh',
    'Dadra and Nagar Haveli and Daman and Diu', 'Delhi', 'Jammu and Kashmir', 'Ladakh',
    'Lakshadweep', 'Puducherry',
)


class OrderConfirmation(models.Model):
    """The Order Confirmation of one Residential site (ruling OCF12): one per project, with
    versions. The BD's typing, a later paper reader and the customer's acceptance all act on
    this one record.

    projects/order_confirmation.py is the ONLY writer: no save() override, no signal, and not
    registered in Django admin, where an edit would skip its checks. A row exists only after
    the BD's first save; opening the page creates nothing.
    """

    # PROTECT: PMS soft-deletes projects, and a hard delete of a site that holds an order
    # confirmation is refused, never cascaded. OneToOne makes "one per project" a database rule.
    project = models.OneToOneField(
        Project, on_delete=models.PROTECT, related_name='order_confirmation')
    created_by = models.ForeignKey('UserProfile', on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)  # stamped by the writer, as on receipts

    def __str__(self):
        return f'Order Confirmation of {self.project_id}'


class OrderConfirmationVersion(models.Model):
    """One version of an Order Confirmation: the values, where each came from, and its state.

    FROZEN ONCE SENT (ruling OCF13): only a draft may change, and the writer refuses any
    other state. OCF-B1 creates drafts only.

    A DRAFT MAY HAVE GAPS (A8): every value is optional here. What is still missing is
    listed on the page by order_confirmation.missing_details(), never refused.

    KYC IS YES/NO ONLY (A7): no column here holds an Aadhaar number, and the writer refuses a
    12-digit number typed into a text box.

    TYPED COLUMNS, NOT JSON, so the database keeps types and precision, and the later PDF,
    comparison and money sessions can query them. Only `sources` is JSON: it is one short
    label per field, checked by the writer.
    """

    DRAFT      = 'draft'
    SENT       = 'sent'
    ACCEPTED   = 'accepted'
    SUPERSEDED = 'superseded'
    STATE_CHOICES = [
        (DRAFT, 'Draft'), (SENT, 'Sent'), (ACCEPTED, 'Accepted'), (SUPERSEDED, 'Superseded'),
    ]

    # Where a value came from (A5). OCF-B1 writes `project` and `typed`; the other three are
    # reserved for the Zoho proposal, the Zoho deal and the paper reader.
    SOURCE_PROJECT  = 'project'
    SOURCE_TYPED    = 'typed'
    SOURCE_PROPOSAL = 'proposal'
    SOURCE_DEAL     = 'deal'
    SOURCE_READ     = 'read'
    SOURCES = (SOURCE_PROJECT, SOURCE_TYPED, SOURCE_PROPOSAL, SOURCE_DEAL, SOURCE_READ)

    # Field choices. Stored values are short words; labels are what the page prints.
    CUSTOMER_STATE_CHOICES = [(name, name) for name in INDIAN_STATES]
    LOAD_UNIT_KW, LOAD_UNIT_KVA = 'kW', 'kVA'
    LOAD_UNIT_CHOICES = [(LOAD_UNIT_KW, 'kW'), (LOAD_UNIT_KVA, 'kVA')]
    DISCOM_OTHER = 'other'
    DISCOM_CHOICES = [
        ('bses_rajdhani', 'BSES Rajdhani'), ('bses_yamuna', 'BSES Yamuna'),
        ('tata_power', 'Tata Power'), ('pvvnl', 'PVVNL'), (DISCOM_OTHER, 'Other'),
    ]
    MODULE_DCR_CHOICES = [('dcr', 'DCR'), ('non_dcr', 'Non-DCR')]
    PHASE_CHOICES = [('single', 'Single'), ('three', 'Three')]
    INSTALLATION_TYPE_CHOICES = [
        ('on_grid', 'On-grid'), ('off_grid', 'Off-grid'), ('hybrid', 'Hybrid')]
    BILL_CORRECTION_CHOICES = [
        ('none', 'None'), ('name', 'Name change'), ('phase', 'Phase change'),
        ('load', 'Load change'),
    ]
    PAYMENT_FINANCING = 'financing'
    PAYMENT_MODE_CHOICES = [('direct', 'Direct'), (PAYMENT_FINANCING, 'Financing')]
    EMI_STATUS_CHOICES = [
        ('pending', 'Pending'), ('accepted', 'Accepted'), ('rejected', 'Rejected')]
    SITE_UNDER_DEVELOPMENT = 'under_development'
    SITE_READINESS_CHOICES = [
        ('ready', 'Ready'), (SITE_UNDER_DEVELOPMENT, 'Under development')]

    order_confirmation = models.ForeignKey(
        OrderConfirmation, on_delete=models.PROTECT, related_name='versions')
    number = models.PositiveSmallIntegerField()  # 1, 2, 3 … within one order confirmation
    state = models.CharField(max_length=10, choices=STATE_CHOICES, default=DRAFT)
    save_count = models.PositiveIntegerField(default=1)  # +1 on every save; a page opened before another save is out of date (A9)
    sources = models.JSONField(default=dict, blank=True)  # {field name: one of SOURCES}; a blank field has no entry

    # default=, not auto_now(_add): the writer stamps these itself, the receipts precedent.
    created_by = models.ForeignKey('UserProfile', on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)
    updated_by = models.ForeignKey('UserProfile', on_delete=models.PROTECT, related_name='+')
    updated_at = models.DateTimeField(default=timezone.now)

    # -- Customer --
    customer_name = models.CharField(max_length=200, blank=True, default='')  # Project.customer_name's length
    address = models.TextField(blank=True, default='')
    pin_code = models.CharField(max_length=6, blank=True, default='')
    city = models.CharField(max_length=50, blank=True, default='')  # Project.city's length
    customer_state = models.CharField(max_length=50, choices=CUSTOMER_STATE_CHOICES, blank=True, default='')  # "State" on the page; `state` above is the version's own
    mobile = models.CharField(max_length=10, blank=True, default='')  # ten digits only; +91, a leading 0, spaces and dashes are removed
    email = models.EmailField(blank=True, default='')  # the one optional detail (A8)
    order_date = models.DateField(null=True, blank=True)
    bill_name = models.CharField(max_length=200, blank=True, default='')  # name on the electricity bill
    property_owner = models.CharField(max_length=200, blank=True, default='')  # the owner's name

    # -- Project --
    size_kw = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)  # Project.dc_capacity_kw's precision, which it will be written to
    sanctioned_load = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    sanctioned_load_unit = models.CharField(max_length=3, choices=LOAD_UNIT_CHOICES, blank=True, default='')  # blank while there is no load
    discom = models.CharField(max_length=20, choices=DISCOM_CHOICES, blank=True, default='')
    discom_other = models.CharField(max_length=100, blank=True, default='')  # only with discom 'other'
    module_make = models.CharField(max_length=100, blank=True, default='')
    module_type = models.CharField(max_length=100, blank=True, default='')
    module_dcr = models.CharField(max_length=10, choices=MODULE_DCR_CHOICES, blank=True, default='')
    module_rating_w = models.PositiveIntegerField(null=True, blank=True)  # watts per module, a whole number
    inverter_make = models.CharField(max_length=100, blank=True, default='')
    inverter_rating_kw = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    phase = models.CharField(max_length=10, choices=PHASE_CHOICES, blank=True, default='')
    roof_type = models.CharField(max_length=100, blank=True, default='')
    structure_type = models.CharField(max_length=100, blank=True, default='')
    installation_type = models.CharField(max_length=10, choices=INSTALLATION_TYPE_CHOICES, blank=True, default='')
    om_promised = models.CharField(max_length=200, blank=True, default='')  # O&M promised to the customer, in words
    subsidy_required = models.BooleanField(null=True, blank=True)  # None = not answered, never "No"
    design_approved = models.BooleanField(null=True, blank=True)  # None = not answered
    bill_correction = models.CharField(max_length=10, choices=BILL_CORRECTION_CHOICES, blank=True, default='')

    # -- Payment details (no amounts) --
    payment_mode = models.CharField(max_length=10, choices=PAYMENT_MODE_CHOICES, blank=True, default='')
    emi_status = models.CharField(max_length=10, choices=EMI_STATUS_CHOICES, blank=True, default='')  # only with Financing

    # -- Site --
    site_readiness = models.CharField(max_length=20, choices=SITE_READINESS_CHOICES, blank=True, default='')
    ready_expected_date = models.DateField(null=True, blank=True)  # only while under development

    # -- KYC: is the paper in hand? None = not answered. Never a number (A7). --
    kyc_electricity_bill = models.BooleanField(null=True, blank=True)
    kyc_pan = models.BooleanField(null=True, blank=True)
    kyc_aadhaar = models.BooleanField(null=True, blank=True)
    kyc_property_tax = models.BooleanField(null=True, blank=True)
    kyc_cancelled_cheque = models.BooleanField(null=True, blank=True)
    kyc_photo = models.BooleanField(null=True, blank=True)
    # The next four only with Financing.
    kyc_salary_slips = models.BooleanField(null=True, blank=True)
    kyc_bank_statement = models.BooleanField(null=True, blank=True)
    kyc_gst_certificate = models.BooleanField(null=True, blank=True)
    kyc_itr = models.BooleanField(null=True, blank=True)

    # -- Price and payment terms (OCF-B2a). What the BD typed; PaymentMilestone.amount and
    # Project.contract_value stay the true figures, and only Confirm writes those (M4, M12). --
    project_cost = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)  # GST included (M1); Project.contract_value's precision
    payment_term_1_pct = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    payment_term_2_pct = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    payment_term_3_pct = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    # Blank = worked out from the price and terms, or already agreed on the milestone.
    m1_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    m2_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    m3_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)  # typed only when M3 is locked with no agreed amount; otherwise M3 is the balance
    money_save = models.PositiveIntegerField(default=0)  # save_count of the last save that changed one of the seven above

    # -- The last Confirm (M12): who, when, which save, and the figures it wrote. The figures
    # are kept so that a later change made elsewhere in PMS can be told from a later draft. --
    confirmed_by = models.ForeignKey('UserProfile', on_delete=models.PROTECT, related_name='+', null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    confirmed_save = models.PositiveIntegerField(null=True, blank=True)  # the save_count that was confirmed; money_save above it = changed since
    confirmed_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    confirmed_m1_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    confirmed_m2_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    confirmed_m3_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    price_change_reason = models.CharField(max_length=300, blank=True, default='')  # why the last Confirm replaced another contract value (M8); never in the activity feed

    class Meta:
        ordering = ['order_confirmation', 'number']
        constraints = [
            models.UniqueConstraint(
                fields=['order_confirmation', 'number'], name='ocf_version_number_unique'),
            # One draft at a time: two drafts would each look like the current one.
            models.UniqueConstraint(
                fields=['order_confirmation'], condition=models.Q(state='draft'),
                name='ocf_one_draft'),
            models.CheckConstraint(
                condition=models.Q(state__in=['draft', 'sent', 'accepted', 'superseded']),
                name='ocf_version_state_valid'),
            models.CheckConstraint(
                condition=models.Q(size_kw__isnull=True) | models.Q(size_kw__gt=0),
                name='ocf_size_positive'),
            models.CheckConstraint(
                condition=models.Q(sanctioned_load__isnull=True) | models.Q(sanctioned_load__gt=0),
                name='ocf_load_positive'),
            models.CheckConstraint(
                condition=models.Q(module_rating_w__isnull=True) | models.Q(module_rating_w__gt=0),
                name='ocf_module_rating_positive'),
            models.CheckConstraint(
                condition=(models.Q(inverter_rating_kw__isnull=True)
                           | models.Q(inverter_rating_kw__gt=0)),
                name='ocf_inverter_rating_positive'),
            models.CheckConstraint(
                condition=models.Q(project_cost__isnull=True) | models.Q(project_cost__gt=0),
                name='ocf_price_positive'),
            # No milestone may be 0, so neither may a typed amount or a term. Blank is allowed.
            models.CheckConstraint(
                condition=((models.Q(m1_amount__isnull=True) | models.Q(m1_amount__gt=0))
                           & (models.Q(m2_amount__isnull=True) | models.Q(m2_amount__gt=0))
                           & (models.Q(m3_amount__isnull=True) | models.Q(m3_amount__gt=0))),
                name='ocf_amounts_positive'),
            models.CheckConstraint(
                condition=((models.Q(payment_term_1_pct__isnull=True) | models.Q(payment_term_1_pct__gt=0))
                           & (models.Q(payment_term_2_pct__isnull=True) | models.Q(payment_term_2_pct__gt=0))
                           & (models.Q(payment_term_3_pct__isnull=True) | models.Q(payment_term_3_pct__gt=0))),
                name='ocf_terms_positive'),
            # A draft may leave a term blank; three filled ones add up to exactly 100 (M5).
            models.CheckConstraint(
                condition=(models.Q(payment_term_1_pct__isnull=True)
                           | models.Q(payment_term_2_pct__isnull=True)
                           | models.Q(payment_term_3_pct__isnull=True)
                           | models.Q(payment_term_3_pct=(100 - models.F('payment_term_1_pct')
                                                          - models.F('payment_term_2_pct')))),
                name='ocf_terms_add_up'),
            models.CheckConstraint(
                # isnull=False beside gt=0: a check passes when its answer is unknown, so
                # gt=0 alone would let a blank through.
                condition=(models.Q(confirmed_by__isnull=True, confirmed_at__isnull=True,
                                    confirmed_save__isnull=True, confirmed_price__isnull=True,
                                    confirmed_m1_amount__isnull=True,
                                    confirmed_m2_amount__isnull=True,
                                    confirmed_m3_amount__isnull=True)
                           | models.Q(confirmed_by__isnull=False, confirmed_at__isnull=False,
                                      confirmed_save__isnull=False, confirmed_price__isnull=False,
                                      confirmed_m1_amount__isnull=False, confirmed_m1_amount__gt=0,
                                      confirmed_m2_amount__isnull=False, confirmed_m2_amount__gt=0,
                                      confirmed_m3_amount__isnull=False, confirmed_m3_amount__gt=0)),
                name='ocf_confirmed_complete'),
        ]

    def __str__(self):
        return f'Version {self.number} ({self.state}) of order confirmation {self.order_confirmation_id}'
