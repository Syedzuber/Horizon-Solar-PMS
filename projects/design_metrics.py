"""
Read-only metrics for the Design Head's per-tender dashboard (Part 5).

NOTHING IN THIS MODULE WRITES. No save(), no create(), no update(), no delete() — every
function takes rows that already exist and returns numbers. If a future change needs a
write to make a metric work, the metric is wrong, not the rule.

WHY A SEPARATE MODULE FROM design_views.py
------------------------------------------
design_views.py owns the workflow: it decides who may act and what a status becomes.
This module owns arithmetic over the result. Keeping them apart means a reporting change
can never accidentally alter a transition, and the overdue rule below has exactly one
home rather than being re-derived on each surface that needs it.

QUERY SHAPE
-----------
`tender_metrics()` issues a fixed handful of queries regardless of how many sites the
tender has: the assignments, their attempts, the current approved Arkas, and the due-date
commitments — each one batched with `__in` — and then computes everything in Python. It
does NOT query per site. A 200-site tender costs the same as a 5-site one.

UNITS — READ THIS BEFORE TOUCHING THE CAPACITY PANEL
----------------------------------------------------
    Program.total_capacity      is MEGAWATTS   (models.py:204, "Total planned capacity in MW")
    ArkaSubmission.capacity_kw  is KILOWATTS
    Project.capacity_kw         is KILOWATTS

They differ by 1000 and nothing in the schema stops you comparing them directly. Every
conversion in this module goes through `_mw_to_kw()` so there is one place to be wrong,
and every figure that leaves here is named `*_kw` so a caller cannot lose track.
"""
from decimal import Decimal

from django.contrib.auth.models import User
from django.db.models import Case, Count, Exists, F, OuterRef, Q, When
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import (
    ArkaSubmission, BOQCorrection, DesignAssignment, DesignAttempt, DesignChangeRequest,
    DesignFile, DueDateCommitment, StatusTransition, UserProfile, SUBJECT_DESIGN_ASSIGNMENT,
    BOQ_CORRECTION_LINE_ADDED, BOQ_CORRECTION_QUANTITY_CHANGED, BOQ_CORRECTION_ACCB_ACTIONS,
    CHANGE_REQUEST_OPEN_VERDICTS, CHANGE_REQUEST_PM_REJECTED,
    CHANGE_REQUEST_PENDING, CHANGE_REQUEST_ORIGIN_SCM,
    DESIGN_AWAITING_SURVEY, DESIGN_AWAITING_ALLOCATION, DESIGN_ALLOCATED,
    DESIGN_DUE_DATE_PROPOSED, DESIGN_IN_DESIGN, DESIGN_ARKA_SUBMITTED,
    DESIGN_ARKA_REJECTED, DESIGN_ARTIFACTS_UPLOADED, DESIGN_IN_QC, DESIGN_QC_FAILED,
    DESIGN_RELEASED, DESIGN_SURVEY_RETURNED,
    DESIGN_AWAITING_HEAD_ARKA, DESIGN_AWAITING_HEAD_QC,
    DESIGN_AWAITING_PM_APPROVAL, DESIGN_WORK_FINISHED_STATUSES, DESIGN_PM_REJECTED,
    ARKA_APPROVED, ARKA_PENDING, ARKA_REJECTED,
    ATTEMPT_REASON_QC_FAILED, ATTEMPT_REASON_PM_CHANGE_REQUEST, ATTEMPT_REASON_PM_REJECTED,
    ERROR_GROUP_A, error_category_group,
)

KW_PER_MW = Decimal('1000')


def _mw_to_kw(value_mw):
    """The single conversion point between Program.total_capacity (MW) and every design
    capacity figure (kW). Returns None for a tender with no recorded capacity, which is
    a real and common state — see `capacity_panel()`."""
    if value_mw is None:
        return None
    return Decimal(value_mw) * KW_PER_MW


def arka_is_approved(arka):
    """True when this Arka counts as approved: Design QC approved it, and the Design Head
    did not reject it under the earlier two-step review. Pure; no query.

    THE ONE DEFINITION (W-3). Since W-1 Design QC's verdict is the Arka's only gate, so
    `head_verdict` stays 'pending' on every Arka submitted since. Before W-1 the Head could
    overturn a QC approval; such a row carries verdict='approved' AND
    head_verdict='rejected', and that layout was never approved, so it must not count.

    Every reading that asks "is this Arka approved?" (the stage split, both capacity
    figures, the dashboard chip, design_views._approved_arka) calls this rather than
    restating the two terms, so they cannot drift apart again the way the dashboard chip
    did when W-1 changed the rule.
    """
    return (arka is not None
            and arka.verdict == ARKA_APPROVED
            and arka.head_verdict != ARKA_REJECTED)


# ---------------------------------------------------------------------------
# 0. Which commitment counts — the effective / pending split (Part 8)
# ---------------------------------------------------------------------------
# Part 2 had one notion of "the" commitment: the `is_current` row. That was enough
# because a site had either no agreed date or exactly one, and a proposal in flight
# meant there was no agreed date yet.
#
# Part 8 breaks that. The date is now auto-approved AT ALLOCATION, so a site always
# has an approved date, and the designer can afterwards request an EXTENSION — a new
# row that takes over `is_current` while sitting unapproved. If the surfaces kept
# reading `is_current`, requesting an extension would make the approved date vanish
# from every screen and, worse, drop the site out of the overdue count: `is_overdue`
# returns False for an unapproved commitment, so a designer could clear their own
# overdue flag simply by asking for more time. That is the failure this split exists
# to prevent.
#
# So the two questions are answered by two different functions:
#
#   effective_commitment()  what the site is ACTUALLY committed to. The most recently
#                           approved row, whether or not it is current. Every read
#                           surface uses this — due-date display, overdue, dashboard.
#   pending_extension()     the unapproved request awaiting a verdict, if any. Used
#                           only to render "extension requested" and to drive the
#                           Head's approve/reject buttons.
#
# `is_current` keeps its original job: it marks the row the approve/reject views act
# on, and the partial unique constraint still guarantees there is at most one.

def effective_commitment(rows):
    """The approved due date in force, from an already-loaded list of commitments.

    Ordered by `approved_at` rather than `is_current` so a pending extension cannot
    displace it, and by pk as a tiebreak so two rows approved in the same transaction
    still order deterministically.
    """
    approved = [c for c in rows if c.approved_at is not None]
    if not approved:
        return None
    return max(approved, key=lambda c: (c.approved_at, c.pk))


def pending_extension(rows):
    """The extension request awaiting a verdict, or None.

    An unapproved row that is NOT current is a request that was already rejected and
    stood down; it is history, not a pending request, so `is_current` is required here.
    """
    current = next((c for c in rows if c.is_current), None)
    if current is not None and current.approved_at is None:
        return current
    return None


# ---------------------------------------------------------------------------
# 1. The overdue rule — ONE definition, used by every surface
# ---------------------------------------------------------------------------

def is_overdue(assignment, current_commitment, today=None):
    """Settled decision 3 and 4, in one place.

        overdue  =  an APPROVED due-date commitment exists
                    AND its date is strictly before today
                    AND the designer's work is not finished (released, or with the PM)

    THREE THINGS THIS DELIBERATELY DOES NOT DO:

      * It does not extend the due date for time spent blocked. A blocked site that has
        run past its date IS overdue and is counted as both — the Head sees the overdue
        number and the blocked number side by side and judges. Silently sliding the date
        would make the overdue count unauditable: nobody could reconstruct why a site
        was or was not counted on a given day.
      * It does not treat a site with no approved due date as overdue. There is no
        promise to have missed yet; that site is counted under its stage instead, and
        `stage_counts()` reports how many are in that position.
      * It does not treat a PROPOSED-but-unapproved date as a commitment. The handshake
        is two-sided (Part 2); one side proposing is not an agreement.

    PART 8. Callers must pass the EFFECTIVE commitment — `effective_commitment(rows)`,
    the most recently approved row — NOT the `is_current` one. A pending extension
    request is current but unapproved, and passing it here would return False and quietly
    remove an overdue site from the count the moment its designer asked for more time.
    The `approved_at is None` guard below is kept as a backstop for exactly that mistake.

    `current_commitment` is passed in rather than looked up so callers that already hold
    the row do not re-query per site — this function is called once per assignment in a
    loop over hundreds of them.
    """
    # PROMPT 3.1a — FINISHED, NOT MERELY RELEASED. A site awaiting PM approval has left the
    # designer: both gates have passed and the ball is with the PM. The designer's clock
    # stops when the work leaves them, so this tests the shared "work finished" set rather
    # than `== DESIGN_RELEASED`.
    if assignment.status in DESIGN_WORK_FINISHED_STATUSES:
        return False
    # A PM REJECTION IS NOT THE DESIGNER BEING LATE. The Head passed the attempt, so the
    # designer delivered, and the commitment was met or missed at that moment; the PM
    # refusing the package afterwards is not a missed date.
    #
    # NOT "the designer does not hold it" — they do not hold `in_qc` or `awaiting_head_qc`
    # either, and both ARE counted overdue. That is also why this names the status rather
    # than reading DESIGN_NOT_WITH_DESIGNER_STATUSES: that set gained the review statuses
    # with the §D13 fix, and the overdue rule must not move with it. What the date becomes
    # on send-back is §D15.
    if assignment.status == DESIGN_PM_REJECTED:
        return False
    if current_commitment is None or current_commitment.approved_at is None:
        return False
    return current_commitment.proposed_date < (today or timezone.localdate())


def days_overdue(current_commitment, today=None):
    """How many days past the approved date. Callers must have already established that
    the assignment IS overdue via is_overdue(); this does the subtraction only."""
    if current_commitment is None:
        return 0
    return ((today or timezone.localdate()) - current_commitment.proposed_date).days


# ---------------------------------------------------------------------------
# 2. Stage definitions
# ---------------------------------------------------------------------------
# Settled decision 2: five different bottlenecks stay five different numbers. A single
# "pending" total would hide which one is jammed, which is the only thing the Head
# actually needs to know from this row.
#
# Two of these are NOT plain status lookups and are resolved in _classify() instead:
#   'in_design'      splits by whether the site has ever had an Arka submitted
#   'arka_approved'  is status=arka_submitted whose current Arka is already approved,
#                    i.e. the designer is mid-artifacts rather than waiting on Design QC
#
# W-3: there is NO 'awaiting_head_arka' stage. The Head's separate Arka approval was
# removed in W-1, so nobody waits on him for an Arka and a tile saying so would point at
# a step that no longer exists. A legacy site still stored at that status is filed under
# 'arka_submitted' by _classify() — Design QC is who moves it on.
STAGE_ORDER = [
    ('awaiting_survey',     'Awaiting survey'),
    ('awaiting_allocation', 'Awaiting allocation'),
    ('allocated',           'Allocated, no date proposed'),
    ('due_date_proposed',   'Date proposed, awaiting approval'),
    ('in_design',           'In design, awaiting Arka'),
    ('arka_submitted',      'Arka awaiting Design QC'),
    ('arka_approved',       'Arka approved, artifacts incomplete'),
    ('artifacts_uploaded',  'Awaiting Design QC'),
    ('in_qc',               'In Design QC'),
    ('awaiting_head_qc',    'Package awaiting Design Head'),
    # KEY STAYS 'blocked', LABEL BECOMES 'Design Hold' (Part 8). The key is not cosmetic:
    # the dashboard's drill-down puts it in the query string as ?stage=blocked, so
    # renaming it would break every link and bookmark already pointing at that filter for
    # no gain — nobody sees the key.
    ('blocked',             'Design Hold'),
    # PROMPT 3.1a — both gates passed, with the PM. Immediately before 'released' and never
    # after it: tender_dashboard.html reads the release tile as `m.stages|last`.
    ('awaiting_pm_approval', 'Awaiting PM approval'),
    ('released',            'Released'),
]
STAGE_LABELS = dict(STAGE_ORDER)

# PART 9 SPLIT THE OLD `HEAD_ACTION_STAGES` IN TWO, because the two reviewers now hold
# different parts of what used to be one queue. Merging them again would put a Design QC
# backlog on the Head's attention list as though it were his to clear, which is the exact
# misattribution the second gate exists to make visible.
#
# Stages where the ball is in the DESIGN HEAD's court. W-3: no Arka stage — the Head
# rules on the Arka only as part of the package, at 'awaiting_head_qc'.
HEAD_ACTION_STAGES = ('awaiting_allocation', 'due_date_proposed', 'awaiting_head_qc')

# Stages where the ball is in DESIGN QC's court. Allocation and due dates are absent —
# those are the Head's alone and Part 9 does not move them.
QC_ACTION_STAGES = ('arka_submitted', 'artifacts_uploaded', 'in_qc')


def _classify(assignment, current_arka):
    """Which stage bucket one assignment falls in. Exactly one, always."""
    status = assignment.status
    if status == DESIGN_SURVEY_RETURNED:
        return 'blocked'
    if status == DESIGN_AWAITING_PM_APPROVAL:
        # PROMPT 3.1a — EXPLICIT, NEVER THE FALL-THROUGH. The last line of this function
        # files an unknown status under 'in_design', which for this one would report a
        # design both gates have passed as "In design, awaiting Arka".
        return 'awaiting_pm_approval'
    if status == DESIGN_PM_REJECTED:
        # EXPLICIT, NEVER THE FALL-THROUGH — which would file a package both gates passed as
        # "In design, awaiting Arka". Deliberately NOT a stage of its own: it IS a package
        # awaiting the Design Head, and review_queue_age() takes exactly ONE package stage
        # for the Head's queue, so a separate stage would drop PM-rejected packages out of
        # that panel (and add a zero tile to every tender dashboard). HEAD_ACTION_STAGES
        # follows from this for free. The Head's sites screen is where a PM-rejected package
        # is told apart from a fresh one (prompt 3.1b-2b).
        return 'awaiting_head_qc'
    if status == DESIGN_ARKA_SUBMITTED:
        # W-1: the test is QC's `verdict` again (Part 9 had made it head_verdict). The
        # Head's separate Arka approval is gone, so `arka_submitted` carrying a QC-approved
        # Arka means the Arka's gate is done and the designer owes artifacts; anything else
        # at this status means Design QC still owes a verdict. Pre-W-1 rows carry QC's
        # approval as well as the Head's, so they read the same. Same status, opposite
        # bottleneck. W-3: read through arka_is_approved(), the shared definition.
        if arka_is_approved(current_arka):
            return 'arka_approved'
        return 'arka_submitted'
    if status == DESIGN_AWAITING_HEAD_ARKA:
        # W-3 — EXPLICIT, NEVER THE `status in STAGE_LABELS` LOOKUP BELOW, which no longer
        # knows this status and would fall through to 'in_design'. A legacy site parked
        # here before W-1 is pending at Design QC: W-1's "Move on" button is on the QC
        # side, and the Head has no Arka step left to take. Its Arka is QC-approved, so it
        # deliberately does NOT go through the arka_approved split above.
        return 'arka_submitted'
    if status in (DESIGN_ARKA_REJECTED, DESIGN_QC_FAILED):
        # Both hand the site back to the designer to produce a new Arka, which is what
        # 'in design, awaiting Arka' means. Keeping them as separate tiles would split
        # one bottleneck across three columns for no operational gain.
        return 'in_design'
    if status in STAGE_LABELS:
        return status
    return 'in_design'


# ---------------------------------------------------------------------------
# DW-10 — THE STATUS BUTTONS ON THE DESIGNER'S SITE LISTS (home page, My design sites)
# ---------------------------------------------------------------------------
# Six groups, in button order. Every DesignAssignment status files into EXACTLY ONE of
# them; tests_dw10_site_list_filter iterates DESIGN_ASSIGNMENT_STATUS_CHOICES and fails on
# any status missing from SITE_LIST_GROUP_BY_STATUS, so a new status cannot quietly land
# in no group.
#
# NOT _classify()'s stages, ON PURPOSE. That function files `arka_rejected` and
# `qc_failed` together under 'in_design' (one tile for "back with the designer"), but the
# designer's buttons put an Arka rejection under Arka, where the work it asks for is
# (Zuber, DW-10). The ONE thing both must agree on is the `arka_submitted` split, and that
# goes through arka_is_approved() here exactly as it does there and in the DW-8 chip.
SITE_LIST_ARKA          = 'arka'
SITE_LIST_DESIGN        = 'design'
SITE_LIST_IN_QC         = 'in_qc'
SITE_LIST_AWAITING_HEAD = 'awaiting_head'
SITE_LIST_DONE          = 'done'
SITE_LIST_ON_HOLD       = 'on_hold'
SITE_LIST_GROUPS = [
    (SITE_LIST_ARKA,          'Arka'),
    (SITE_LIST_DESIGN,        'Design'),
    (SITE_LIST_IN_QC,         'In QC'),
    (SITE_LIST_AWAITING_HEAD, 'Awaiting Head'),
    (SITE_LIST_DONE,          'Done'),
    (SITE_LIST_ON_HOLD,       'On hold'),
]
#: "Open" is a BUTTON, not a seventh group: every group except Done (Zuber, DW-10). It is
#: derived from the six, so a site is never filed under it and the exactly-one rule holds.
SITE_LIST_OPEN = 'open'
SITE_LIST_OPEN_GROUPS = frozenset(key for key, _ in SITE_LIST_GROUPS) - {SITE_LIST_DONE}

# The rulings behind the less obvious rows (Zuber, DW-10 pre-flight, 30 Nov 2026):
#   * the four pre-design statuses are Design (Q2) - 0 on any designer's list on 30 Nov;
#   * `awaiting_head_arka` is Arka (Q3): legacy, and the DW-8 chip already reads it as
#     "Arka awaiting Design QC";
#   * `qc_failed` is Design (Q3): nothing writes it, and _classify files it there too;
#   * `pm_rejected` is Awaiting Head (Q4): it is back with the Head, as _classify and the
#     DW-8 chip both say. Logged for Praveen to confirm;
#   * `survey_returned` IS Design Hold, so it is On hold only (Q1).
# `arka_submitted` holds the UNAPPROVED reading; site_list_group() moves an approved one
# to Design, the same split as the DW-8 chip.
SITE_LIST_GROUP_BY_STATUS = {
    DESIGN_AWAITING_SURVEY:      SITE_LIST_DESIGN,
    DESIGN_AWAITING_ALLOCATION:  SITE_LIST_DESIGN,
    DESIGN_ALLOCATED:            SITE_LIST_DESIGN,
    DESIGN_DUE_DATE_PROPOSED:    SITE_LIST_DESIGN,
    DESIGN_IN_DESIGN:            SITE_LIST_DESIGN,
    DESIGN_ARKA_SUBMITTED:       SITE_LIST_ARKA,
    DESIGN_AWAITING_HEAD_ARKA:   SITE_LIST_ARKA,
    DESIGN_ARKA_REJECTED:        SITE_LIST_ARKA,
    DESIGN_ARTIFACTS_UPLOADED:   SITE_LIST_IN_QC,
    DESIGN_IN_QC:                SITE_LIST_IN_QC,
    DESIGN_AWAITING_HEAD_QC:     SITE_LIST_AWAITING_HEAD,
    DESIGN_QC_FAILED:            SITE_LIST_DESIGN,
    DESIGN_PM_REJECTED:          SITE_LIST_AWAITING_HEAD,
    DESIGN_AWAITING_PM_APPROVAL: SITE_LIST_DONE,
    DESIGN_RELEASED:             SITE_LIST_DONE,
    DESIGN_SURVEY_RETURNED:      SITE_LIST_ON_HOLD,
}


def site_list_group(status, arka_approved):
    """The status button one site falls under. Pure; no query.

    `arka_approved` is arka_is_approved() of the site's current Arka, already worked out
    by the caller (the dashboard context has it; design_my_sites fetches it in one batch).
    It changes the answer only at `arka_submitted`: approved means the Arka's gate is done
    and the designer owes CAD and BOQ, so the site is Design work, not Arka work.

    An unknown status falls back to Design rather than raising: a list page must not 500
    on a value it was never taught. The exhaustive test is what keeps that from happening.
    """
    if status == DESIGN_ARKA_SUBMITTED and arka_approved:
        return SITE_LIST_DESIGN
    return SITE_LIST_GROUP_BY_STATUS.get(status, SITE_LIST_DESIGN)


# ---------------------------------------------------------------------------
# 3. The one entry point
# ---------------------------------------------------------------------------

def tender_metrics(program, today=None):
    """Every number the Design Head's tender dashboard shows, in a fixed query budget.

    Returns a dict; see the panel builders below for each key's shape. Safe on a tender
    with no design work at all — every panel degrades to zeros and empty lists rather
    than raising, because a freshly created tender is a normal state, not an error.

    Each site carries TWO completion flags, and they answer different questions:
    `released` is `status == released` and nothing else — it is what the page may call
    released. `finished` is "the designer's work is done": released, or awaiting PM
    approval (DESIGN_WORK_FINISHED_STATUSES). Current load, `no_due_date` and the three
    attempt figures read `finished`; only the "N released" count reads `released`.
    """
    today = today or timezone.localdate()

    # ---- the four batched reads (plus one count) -------------------------------
    assignments = list(
        DesignAssignment.objects
        .filter(project__program=program, project__is_deleted=False)
        .select_related('project', 'assigned_to__user')
        .order_by('project__project_id')
    )
    assignment_ids = [a.pk for a in assignments]

    attempts = list(DesignAttempt.objects.filter(assignment_id__in=assignment_ids))
    arkas = list(
        ArkaSubmission.objects
        .filter(attempt__assignment_id__in=assignment_ids, is_current=True)
        .select_related('attempt')
    )
    commitments = list(
        DueDateCommitment.objects.filter(assignment_id__in=assignment_ids)
    )
    # PART 4.6 — the Head's triage queue. One more batched read, on the same `__in` shape
    # as the four above, so the fixed query budget is kept. Ordered oldest first here so
    # both the queue panel and the attention band inherit it without re-sorting.
    pending_crs = list(
        DesignChangeRequest.objects
        .filter(attempt__assignment_id__in=assignment_ids,
                verdict=CHANGE_REQUEST_PENDING)
        .select_related('attempt', 'requested_by__user')
        .order_by('requested_at')
    )
    total_sites = program.sites.filter(is_deleted=False).count()

    # ---- index in Python; no further queries ------------------------------------
    attempts_by_assignment = {}
    for t in attempts:
        attempts_by_assignment.setdefault(t.assignment_id, []).append(t)

    # The CURRENT attempt is the one whose number matches the assignment's pointer —
    # read from the pointer rather than max(), so this agrees with design_views.
    current_attempt_id = {}
    for a in assignments:
        for t in attempts_by_assignment.get(a.pk, []):
            if t.attempt_number == a.current_attempt_number:
                current_attempt_id[a.pk] = t.pk
                break

    # `cr.attempt` is select_related, so reading assignment_id off it costs no query.
    pending_cr_by_assignment = {}
    for cr in pending_crs:
        pending_cr_by_assignment.setdefault(cr.attempt.assignment_id, []).append(cr)

    arka_by_attempt = {k.attempt_id: k for k in arkas}
    current_arka = {a.pk: arka_by_attempt.get(current_attempt_id.get(a.pk))
                    for a in assignments}

    commitments_by_assignment = {}
    for c in commitments:
        commitments_by_assignment.setdefault(c.assignment_id, []).append(c)
    # PART 8: the APPROVED date drives every number on this page, and a pending
    # extension is carried alongside it rather than replacing it. See the
    # effective/pending note at the top of this module.
    effective_by_assignment = {}
    pending_by_assignment   = {}
    for a in assignments:
        rows = commitments_by_assignment.get(a.pk, [])
        effective_by_assignment[a.pk] = effective_commitment(rows)
        pending_by_assignment[a.pk]   = pending_extension(rows)

    # ---- per-site facts every panel reuses --------------------------------------
    sites = []
    for a in assignments:
        arka = current_arka.get(a.pk)
        commitment = effective_by_assignment.get(a.pk)
        pending    = pending_by_assignment.get(a.pk)
        # W-1: "approved" for capacity purposes means Design QC approved it — the Arka's
        # only gate since the Head's separate approval was removed (it used to require the
        # Head's too, which no new Arka will ever carry). A pre-W-1 Arka the Head rejected
        # is still not approved. W-3: the shared arka_is_approved(), which
        # design_analytics' capacity reads too, so the two figures cannot disagree.
        approved_arka = arka if arka_is_approved(arka) else None
        overdue = is_overdue(a, commitment, today)
        sites.append({
            'assignment':    a,
            'project':       a.project,
            'designer':      a.assigned_to,
            'stage':         _classify(a, arka),
            'arka':          arka,
            'approved_arka': approved_arka,
            'capacity_kw':   approved_arka.capacity_kw if approved_arka else None,
            'commitment':    commitment,
            # The extension awaiting a verdict, if any. Rendered as a chip beside the
            # due date; it deliberately does NOT feed `overdue` or `commitment`.
            'pending_extension': pending,
            'has_approved_due': bool(commitment and commitment.approved_at),
            'overdue':       overdue,
            'days_over':     days_overdue(commitment, today) if overdue else 0,
            'blocked':       a.status == DESIGN_SURVEY_RETURNED,
            'revisions':     max(len(commitments_by_assignment.get(a.pk, [])) - 1, 0),
            'attempts':      attempts_by_assignment.get(a.pk, []),
            'released':      a.status == DESIGN_RELEASED,
            # "FINISHED" IS DESIGN_WORK_FINISHED_STATUSES, and that set is the one
            # definition — no second name. Authority: EXECUTION_MODULE_DEFERRED.md §D1. A
            # site awaiting PM approval is not the designer's load and is not released;
            # it IS finished, so it stays in every attempt-figure denominator rather than
            # dropping out of one while its attempts stay in the numerator.
            'finished':      a.status in DESIGN_WORK_FINISHED_STATUSES,
            # PART 4.6 — the oldest untriaged change request on this site, or None.
            # A list is carried rather than a bool because the queue panel needs the row
            # itself and the attention band needs its age.
            'pending_crs':   pending_cr_by_assignment.get(a.pk, []),
        })

    return {
        'program':       program,
        'today':         today,
        'sites':         sites,
        'total_sites':   total_sites,
        'assigned_sites': len(assignments),
        # A tender's sites can exist without a DesignAssignment row (one is created by the
        # first survey upload). Reported rather than hidden, so the stage counts summing to
        # fewer than the site count is explained on the page instead of looking like a bug.
        'unassigned_sites': max(total_sites - len(assignments), 0),
        'stages':        stage_counts(sites),
        'workload':      designer_workload(sites, today),
        'capacity':      capacity_panel(program, sites, total_sites),
        'queue':         review_queue_age(sites, today),
        'attention':     attention_list(sites, today),
        # PART 4.6 — the Head's own triage queue, oldest first. Not passed to the Design
        # QC dashboard: deciding whether the brief may move is the Head's, not QC's.
        'change_requests': change_request_queue(sites, today),
        # PART 9 — the Design QC counterparts of the two panels above. Computed here
        # rather than in a second entry point so the QC dashboard is genuinely a SUBSET of
        # this one: same batched reads, same `sites` list, same functions with different
        # stage tuples. The Head's dashboard does not render these; the QC dashboard picks
        # these two and leaves `workload` and `capacity` behind entirely.
        'qc_queue':      qc_review_queue_age(sites, today),
        'qc_attention':  attention_list(sites, today, own_stages=QC_ACTION_STAGES,
                                        own_only=True),
        # `finished`, not `released` (§D1): a site with the PM owes no date either.
        'no_due_date':   sum(1 for s in sites if not s['has_approved_due'] and not s['finished']),
    }


# ---------------------------------------------------------------------------
# 4. Panels
# ---------------------------------------------------------------------------

def stage_counts(sites):
    """One count per stage, in workflow order, never merged (settled decision 2).

    Every assignment lands in exactly one bucket, so these sum to len(sites) — the
    dashboard asserts that on screen rather than trusting it.
    """
    counts = {key: 0 for key, _ in STAGE_ORDER}
    for s in sites:
        counts[s['stage']] += 1
    return [
        {'key': key, 'label': label, 'count': counts[key],
         'is_head': key in HEAD_ACTION_STAGES}
        for key, label in STAGE_ORDER
    ]


# ---------------------------------------------------------------------------
# PART 9 — WHAT CAUSED AN ATTEMPT TO EXIST
# ---------------------------------------------------------------------------
# THE CAUSE OF ATTEMPT N+1 IS RECORDED ON ATTEMPT N, and that is the one thing to
# understand before reading the rework numbers.
#
# `opened_reason` says WHICH LOOP opened an attempt (a QC failure, or a change
# request). It does not say whose fault the loop was — that lives in the failure category
# on the attempt that FAILED, one row earlier. So classifying attempt N+1 means reading
# attempt N's category and asking error_category_group() which group it falls in.
#
# This costs NO extra query. `tender_metrics()` already loads every attempt for the tender
# in one batched read, and the walk below is over that list.

CAUSE_PM_CHANGE   = 'pm'      # the brief moved
CAUSE_UNCATEGORISED = 'legacy'  # a pre-Part-9 QC failure, which carries no category


def classify_attempt_causes(attempts):
    """Map {attempt_number: cause} over one assignment's attempts.

    Cause is one of:
        None                  the initial attempt — not rework at all
        'A' / 'B' / 'C'       opened by a failure in that error group
        CAUSE_PM_CHANGE       opened by an accepted change request (either kind)
        CAUSE_UNCATEGORISED   opened by a QC failure that recorded no category

    CAUSE_UNCATEGORISED IS REPORTED, NOT DISCARDED. Every attempt opened by a QC failure
    before Part 9 has no category, because the field did not exist. Silently dropping
    those would quietly shrink every historical designer's rework multiplier the day this
    ships, which is the most misleading thing this module could do. They are counted into
    the designer's figure — before Part 9 a QC failure had no other meaning, since a bad
    survey went through the Design Hold path and a moved brief through a change request —
    and the count is surfaced separately so the mixture is visible rather than implied.

    The category is read from the Head's field first, then Design QC's. Exactly one of the
    two is ever populated on a given attempt: if Design QC failed it the Head never saw
    it, and if the Head failed it Design QC had already passed it.

    A PM-REJECTION LOOP (the ATTEMPT_REASON_PM_REJECTED reason) is
    one more branch of the same shape — one attempt back, no walk. It reads ONLY
    `pm_rejection_category`, the Head's classification of the PM's rejection, and never the
    two fields above: the rejected attempt carries head_verdict='passed', and its gate
    fields describe gates it passed. Group A charges the designer; B and C are input.
    """
    ordered   = sorted(attempts, key=lambda t: t.attempt_number)
    by_number = {t.attempt_number: t for t in ordered}
    causes    = {}
    for t in ordered:
        if t.opened_reason == ATTEMPT_REASON_PM_CHANGE_REQUEST:
            causes[t.attempt_number] = CAUSE_PM_CHANGE
        elif t.opened_reason == ATTEMPT_REASON_QC_FAILED:
            previous = by_number.get(t.attempt_number - 1)
            category = ''
            if previous is not None:
                category = (previous.head_failure_category
                            or previous.qc_failure_category)
            causes[t.attempt_number] = (error_category_group(category)
                                        or CAUSE_UNCATEGORISED)
        elif t.opened_reason == ATTEMPT_REASON_PM_REJECTED:
            # Without this branch the attempt falls to the `else` below and is counted as
            # an INITIAL attempt — neither rework nor anybody's.
            #
            # A BLANK CATEGORY READS AS UNCATEGORISED, AND UNCATEGORISED CHARGES THE
            # DESIGNER (attempt_cause_split's `designer` bucket). Charging a designer because
            # the Head did not classify is the opposite of what B-06 fixed, so the
            # send-back-to-designer path in prompt 3.1b-2b MUST require the category; the
            # CHECK constraint only ties remarks to a category, it cannot demand one.
            previous = by_number.get(t.attempt_number - 1)
            category = previous.pm_rejection_category if previous is not None else ''
            causes[t.attempt_number] = (error_category_group(category)
                                        or CAUSE_UNCATEGORISED)
        else:
            causes[t.attempt_number] = None
    return causes


def attempt_cause_split(attempts):
    """One site's attempts, bucketed by what opened them. THE ONLY BUCKETING.

    Every attempt lands in exactly one bucket:

        initial        the first attempt — not rework; it is the work
        group_a        opened by a Group A failure — the design was wrong
        uncategorised  opened by a QC failure that recorded no category (pre-Part-9)
        input          opened by a Group B or C failure — bad survey, or moved brief
        pm_change      opened by an accepted change request (either kind)

    `designer` = group_a + uncategorised. UNCATEGORISED COUNTS AGAINST THE DESIGNER, for
    two reasons decided with the product owner on the B-06 prompt: an uncategorised QC
    failure is a loop that DID happen, and leaving it out would make the figure look better
    by forgetting; and classify_attempt_causes() settled it deliberately in Part 9, which a
    prompt scoped to a different question has no remit to reverse.

    The tender dashboard's Split chip is these buckets summed over EVERY site. The attempt
    figures are the same buckets restricted to finished sites — see rework_contribution().
    """
    causes = classify_attempt_causes(attempts)
    split = {'initial': 0, 'group_a': 0, 'uncategorised': 0, 'input': 0, 'pm_change': 0}
    for t in attempts:
        cause = causes.get(t.attempt_number)
        if cause is None:
            split['initial'] += 1
        elif cause == ERROR_GROUP_A:
            split['group_a'] += 1
        elif cause == CAUSE_UNCATEGORISED:
            split['uncategorised'] += 1
        elif cause == CAUSE_PM_CHANGE:
            split['pm_change'] += 1
        else:
            # ERROR_GROUP_B or ERROR_GROUP_C — classify_attempt_causes() returns nothing
            # else for a QC-failure attempt.
            split['input'] += 1
    split['designer'] = split['group_a'] + split['uncategorised']
    return split


def rework_contribution(site, split=None):
    """What one site adds to the three attempt figures — rework, input and PM change.

    THE ONE IMPLEMENTATION of their numerators and of their shared denominator. It is
    imported by designer_workload() (the tender dashboard's Rework and Input columns) and
    by design_analytics.m_rework_multiplier() (the quality-analytics rework panel). The
    B-06 prompt chose one metric under one definition (Stop 1, Option A), and computing it
    twice would let the two screens drift apart again.

    WHAT COUNTS
      * rework numerator = the `designer` bucket only. The initial attempt is not rework
        (B-06, B1b), and an attempt opened by a change request is not the designer's
        (B-06, answered by the product owner; DESIGN_APPROVAL_AUDIT.md finding 3). An
        accepted BOQ change request (SCM's) opens the same `pm_change_request` attempt as
        a design change request (the PM's), so the same exclusion covers both.
      * input numerator = the Group B / C bucket; PM-change numerator = its own bucket.
        THREE FIGURES, NEVER SUMMED — they point at coaching, survey quality and customer
        discipline respectively.

    ONLY A FINISHED SITE CONTRIBUTES, to the top AND the bottom (B-06, B1c). The top used
    to count attempts on every site and the bottom only released ones, so a designer's
    in-flight work inflated their multiplier — the pilot's demo.design read 1.2 on five
    clean releases for exactly that reason. Numerator and denominator now span the same
    sites. "Finished" is the caller's `site['finished']` flag, which is
    DESIGN_WORK_FINISHED_STATUSES (§D1).

    `dropped` counts the attempts in none of the three: every attempt on an unfinished
    site, plus the initial attempt on a finished one. Returned so that
    designer + input + pm_change + dropped == len(attempts) can be checked.

    `split` may be passed by a caller that already holds attempt_cause_split() for the site.
    """
    if split is None:
        split = attempt_cause_split(site['attempts'])
    if not site['finished']:
        return {'finished': 0, 'designer': 0, 'uncategorised': 0, 'input': 0,
                'pm_change': 0, 'dropped': len(site['attempts'])}
    return {'finished': 1, 'designer': split['designer'],
            'uncategorised': split['uncategorised'], 'input': split['input'],
            'pm_change': split['pm_change'], 'dropped': split['initial']}


def designer_workload(sites, today=None):
    """One row per designer holding at least one assignment on this tender.

    SITES AND kW SIT SIDE BY SIDE ON PURPOSE. Sites are not equal units of work;
    allocating by count alone hands one designer six ground mounts and another six
    rooftops and calls them balanced. Both are CURRENT LOAD: sites whose design work is
    not finished. A site awaiting PM approval has left the designer and is not load.

    THREE ATTEMPT FIGURES, NEVER ADDED TOGETHER (B-06):

        rework                designer-caused attempts (Group A, plus uncategorised
                              pre-Part-9 QC failures) ÷ finished sites. The initial
                              attempt is not rework, so a clean record reads 0.0, and one
                              extra loop across five finished sites reads 0.2. This is the
                              designer's number, and the only one that should drive
                              coaching.
        input_quality         attempts opened by a Group B or C failure ÷ finished sites —
                              a bad survey or a moved brief. NOT the designer's error
                              (settled decision 8).
        pm_change_multiplier  attempts opened by an accepted change request ÷ finished
                              sites. Not the designer's error either (B-06; audit
                              finding 3).

    All three come from rework_contribution(), the implementation this function shares with
    design_analytics.m_rework_multiplier(). Only finished sites count, at the top and the
    bottom alike. Each is None (rendered '—') when the designer has no finished site —
    "no data", not "no rework".

    The Split chip counts (`designer_error_attempts`, `input_problem_attempts`,
    `pm_change_request`, `uncategorised_attempts`) are the same buckets over EVERY site,
    finished or not, and are unchanged by B-06. `released` is the strict released count,
    for the "N released" line; it is not a denominator.
    """
    by_designer = {}
    for s in sites:
        designer = s['designer']
        if designer is None:
            continue
        row = by_designer.setdefault(designer.pk, {
            'designer': designer, 'sites': 0, 'capacity_kw': Decimal('0'),
            'sites_no_capacity': 0,
            'overdue': 0, 'blocked': 0, 'released': 0,
            'attempts': 0, 'qc_failed': 0, 'pm_change_request': 0,
            # Part 9 — the three-way split of what those attempts were caused BY. These
            # feed the Split chip and span every site.
            'designer_error_attempts': 0,
            'input_problem_attempts':  0,
            'uncategorised_attempts':  0,
            # B-06 — the attempt figures' numerators and shared denominator, finished
            # sites only. Filled from rework_contribution().
            'finished': 0,
            'rework_attempts': 0, 'input_attempts': 0, 'pm_change_attempts': 0,
        })
        if s['released']:
            row['released'] += 1
        if not s['finished']:
            # "Sites" and "kW" describe CURRENT LOAD, so finished work is excluded from
            # both — a designer is not still carrying a site they have finished, and a
            # site waiting on the PM is waiting on someone else (§D1).
            row['sites'] += 1
            if s['capacity_kw'] is not None:
                row['capacity_kw'] += s['capacity_kw']
            else:
                # Counted so the template can say WHY the kW figure is low. A designer
                # holding two sites that have no approved Arka yet legitimately shows
                # 0.00 kW, which reads as "no load" unless the reason is on screen.
                row['sites_no_capacity'] += 1
        if s['overdue']:
            row['overdue'] += 1
        if s['blocked']:
            row['blocked'] += 1
        # The Split chip — every attempt on every site, finished or not. Unchanged by B-06.
        row['attempts'] += len(s['attempts'])
        for t in s['attempts']:
            if t.opened_reason == ATTEMPT_REASON_QC_FAILED:
                row['qc_failed'] += 1
            elif t.opened_reason == ATTEMPT_REASON_PM_CHANGE_REQUEST:
                row['pm_change_request'] += 1
        split = attempt_cause_split(s['attempts'])
        row['designer_error_attempts'] += split['group_a']
        row['input_problem_attempts']  += split['input']
        row['uncategorised_attempts']  += split['uncategorised']

        # The attempt figures — the same buckets, finished sites only (B-06 B1c).
        contribution = rework_contribution(s, split)
        row['finished']           += contribution['finished']
        row['rework_attempts']    += contribution['designer']
        row['input_attempts']     += contribution['input']
        row['pm_change_attempts'] += contribution['pm_change']

    rows = []
    for row in by_designer.values():
        finished = row['finished']
        # THREE INDEPENDENT QUOTIENTS over one denominator. Each numerator is its own
        # bucket, and none is derived from another by subtraction. Subtracting was how
        # PM-change attempts used to stay in `rework` (B-06; audit finding 3).
        row['rework'] = (round(row['rework_attempts'] / finished, 1)
                         if finished else None)
        row['input_quality'] = (round(row['input_attempts'] / finished, 1)
                                if finished else None)
        row['pm_change_multiplier'] = (round(row['pm_change_attempts'] / finished, 1)
                                       if finished else None)
        rows.append(row)
    # Default order is kW descending — the load that matters, not the row count.
    rows.sort(key=lambda r: (r['capacity_kw'], r['sites']), reverse=True)
    return rows


def capacity_panel(program, sites, total_sites):
    """Designed versus tendered, with the projection labelled as an extrapolation.

    ONLY THE CURRENT APPROVED ARKA COUNTS (settled decision 6). A site whose Arka is
    pending or rejected contributes nothing and is excluded from the average, because a
    number the Head has not approved is not a designed capacity yet.

    `tendered_kw` is None when the tender has no recorded capacity — which is the case
    for real tenders in this database today. The panel must then show designed capacity
    alone and say so; it must NOT invent a target or fall back to planned_site_count
    arithmetic.
    """
    contributing = [s for s in sites if s['capacity_kw'] is not None]
    designed_kw = sum((s['capacity_kw'] for s in contributing), Decimal('0'))
    n = len(contributing)
    average_kw = (designed_kw / n) if n else None

    tendered_kw = _mw_to_kw(program.total_capacity)

    # Extrapolation: average designed capacity × every site in the tender. Honest only
    # if it is labelled as a projection, which the template does.
    projected_kw = (average_kw * total_sites) if (average_kw is not None and total_sites) else None
    shortfall_kw = ((tendered_kw - projected_kw)
                    if (tendered_kw is not None and projected_kw is not None) else None)

    return {
        'tendered_recorded': tendered_kw is not None,
        'tendered_kw':   tendered_kw,
        'designed_kw':   designed_kw,
        'average_kw':    average_kw,
        'projected_kw':  projected_kw,
        'shortfall_kw':  shortfall_kw,
        'shortfall_is_deficit': bool(shortfall_kw is not None and shortfall_kw > 0),
        'contributing':  n,
        'total_sites':   total_sites,
        # Shown next to the projection so its weight is visible: 2 of 200 sites is a very
        # different claim from 150 of 200, and the number alone does not say which.
        'coverage_pct':  round(100 * n / total_sites, 1) if total_sites else 0,
    }


def _queue_age(sites, arka_stage, package_stage, today=None):
    """How long ONE reviewer's queue has been waiting. Shared by both gates.

    PART 9 MADE THIS PARAMETRIC RATHER THAN COPYING IT. The arithmetic is identical for
    Design QC and the Design Head; only which two stages count as "mine" differs. Two
    copies would drift the moment one of them gained a special case, and the whole reason
    the Part 9 dashboard is a subset of the Part 5 one is that they share this code.

    Ages are measured from the moment the item entered THIS queue. For an Arka that is its
    own `submitted_at`; for a package it is `updated_at` on the assignment, which is when
    it last changed status — deliberately not `qc_started_at`, because an item waiting for
    a review has not started it yet.

    `arka_stage=None` (W-3) means this queue has no Arka half: the Arka counts come back
    0 / None. The Design Head's queue passes it, because he no longer rules on an Arka on
    its own.
    """
    today = today or timezone.localdate()

    pending_arka = ([s for s in sites if s['stage'] == arka_stage and s['arka']]
                    if arka_stage is not None else [])
    awaiting_pkg = [s for s in sites if s['stage'] == package_stage]

    def _age_days(dt):
        return (today - timezone.localtime(dt).date()).days if dt else 0

    oldest_arka = min(pending_arka, key=lambda s: s['arka'].submitted_at, default=None)
    oldest_pkg  = min(awaiting_pkg, key=lambda s: s['assignment'].updated_at, default=None)

    return {
        'arka_count':      len(pending_arka),
        'arka_oldest_days': _age_days(oldest_arka['arka'].submitted_at) if oldest_arka else None,
        'arka_oldest_site': oldest_arka['project'] if oldest_arka else None,
        'qc_count':        len(awaiting_pkg),
        'qc_oldest_days':  _age_days(oldest_pkg['assignment'].updated_at) if oldest_pkg else None,
        'qc_oldest_site':  oldest_pkg['project'] if oldest_pkg else None,
    }


def review_queue_age(sites, today=None):
    """The DESIGN HEAD's own queue: Arkas and packages Design QC has passed up to him.

    PART 9 REPOINTED THIS. In Part 5 the Head was the single approver and this counted
    `arka_submitted` / `artifacts_uploaded`. Those are now Design QC's queue; the Head's
    is what QC has passed. Keeping the old stages here would have shown him a backlog he
    cannot clear and hidden the one he can.

    W-3: PACKAGES ONLY. The Head's separate Arka approval was removed in W-1, so there is
    no Arka waiting on him; the old 'awaiting_head_arka' half would have counted legacy
    sites he has no button for. Those are Design QC's now (qc_review_queue_age).
    """
    return _queue_age(sites, None, 'awaiting_head_qc', today)


def qc_review_queue_age(sites, today=None):
    """DESIGN QC's own queue: Arkas awaiting a first verdict, packages awaiting review.

    The gate-1 counterpart of review_queue_age(), and the same function underneath.
    """
    return _queue_age(sites, 'arka_submitted', 'artifacts_uploaded', today)


def change_request_noun(origin, capital=False):
    """What ONE change request is called, by who raised it (session B3b, D-18): SCM raises
    a request about the bill of quantities, a PM or coordinator one about the design. Text
    about a list, or about either kind, says "change request" and does not call this.
    `capital` is for the start of a sentence — str.capitalize() would write "Boq".
    design_views imports it, so the screens and the messages share one spelling."""
    if origin == CHANGE_REQUEST_ORIGIN_SCM:
        return 'BOQ change request'
    return 'Design change request' if capital else 'design change request'


def _head_clock_start(change):
    """SESSION B2b (D-11) — when a pending change request reached the Design Head: the PM's
    forward (`pm_decided_at`) for an SCM request that went through the PM, else the raise
    (`requested_at`) for a PM-raised request or a Q5 fallback, which went straight to him.
    The Head's counter measures time WITH THE HEAD, so the days an SCM request spent with
    the PM are not charged to him. A pending request's pm_decided_at is only ever written
    by the forward, so it is null exactly when the request never had a PM stage."""
    return change.pm_decided_at or change.requested_at


def change_request_queue(sites, today=None):
    """PART 4.6 — every change request awaiting the Design Head, oldest first: a design
    change request a PM raised, or a BOQ change request once the site's PM forwarded it.

    OLDEST FIRST AND NOT CAPPED. This is not a "top ten worst" panel like the attention
    list; it is a queue the Head must empty. Every row in it is a suspended review and a
    designer who cannot be given a verdict, so hiding the eleventh would hide exactly the
    one that has been waiting longest to be noticed.

    `age_days` is from `requested_at`, which is when the suspension started — not from
    `assignment.updated_at`, which moves on any save and would understate the wait.

    SESSION B2b (D-11): `age_days`, and the order, are from _head_clock_start() — when the
    request reached the Head. That is `requested_at` for a PM-raised request, as before,
    and the PM's forward for an SCM one. `with_head_since` carries the same instant for the
    timestamp under the badge, so the two agree.
    """
    today = today or timezone.localdate()
    rows = []
    for s in sites:
        for cr in s['pending_crs']:
            since = _head_clock_start(cr)
            rows.append({
                'change_request': cr,
                'project':        s['project'],
                'designer':       s['designer'],
                'requested_by':   cr.requested_by,
                'reason':         cr.reason,
                'attempt_number': cr.attempt.attempt_number,
                'requested_at':   cr.requested_at,
                'with_head_since': since,
                'age_days':       (today - timezone.localtime(since).date()).days,
                'stage':          STAGE_LABELS.get(s['stage'], s['stage']),
            })
    rows.sort(key=lambda r: r['with_head_since'])
    return rows


# SESSION B3a (sign-off 4) — the review queue shows at most this many; the rest are counted
# and named on the page, never dropped silently. Each tender's dashboard lists all of its own.
HEAD_CHANGE_REQUEST_LIST_LIMIT = 25


def head_change_request_list(today=None, limit=HEAD_CHANGE_REQUEST_LIST_LIMIT):
    """SESSION B3a (D-15) — every change request waiting for the Design Head, across every
    tender, for the design review queue. Returns (rows, more): the oldest `limit` by time
    WITH THE HEAD, and how many more are waiting beyond them.

    THE SAME ROWS AS change_request_queue(), ACROSS TENDERS. Verdict `pending`, the same
    set every tender dashboard's queue reads; `_head_clock_start()` orders and ages them,
    so a request raised long ago and forwarded today sorts as new, exactly as it does on
    the tender dashboard.

    UNSCOPED BY TENDER, because Head authority is: design_qc_queue()'s _qc_scope() gives
    him Q() and design_tender_dashboard() admits any OPEX tender (D-16). The only filter
    is the soft delete. The caller shows this to Head authority and nobody else.

    ONE QUERY, whatever the count. Everything a row names is select_related, and the sort
    and the cap are applied in Python so the clock has one definition. A pending request is
    at most one per attempt (uniq_pending_change_request_per_attempt), so the whole set is
    bounded by the sites in flight.
    """
    today = today or timezone.localdate()
    pending = (DesignChangeRequest.objects
               .filter(verdict=CHANGE_REQUEST_PENDING,
                       attempt__assignment__project__is_deleted=False)
               .select_related('attempt__assignment__project__program',
                               'requested_by__user', 'pm_decided_by__user'))
    rows = []
    for cr in pending:
        since = _head_clock_start(cr)
        rows.append({
            'change_request': cr,
            'project':        cr.attempt.assignment.project,
            'program':        cr.attempt.assignment.project.program,
            'requested_by':   cr.requested_by,
            'forwarded_by':   cr.pm_decided_by if cr.pm_decided_at is not None else None,
            'attempt_number': cr.attempt.attempt_number,
            'with_head_since': since,
            'age_days':       (today - timezone.localtime(since).date()).days,
        })
    rows.sort(key=lambda r: (r['with_head_since'], r['change_request'].pk))
    return rows[:limit], max(len(rows) - limit, 0)


# Severity bands for the attention list. Lower sorts first.
#
# PART 4.6 INSERTED A BAND at position 1 rather than appending one. An untriaged change
# request is second only to a missed date: it has stopped a review, and unlike a Design
# Hold the person who can clear it is the person reading this list. The relative order of
# every pre-existing band is unchanged.
_SEV_OVERDUE  = 0
_SEV_CHANGE   = 1
_SEV_BLOCKED  = 2
_SEV_REVISED  = 3
_SEV_HEAD     = 4

ATTENTION_LIMIT = 10


def attention_list(sites, today=None, limit=ATTENTION_LIMIT,
                   own_stages=HEAD_ACTION_STAGES, own_only=False):
    """At most ten rows, worst first. A work queue, not a report (settled decision 8).

    Ordering is by severity band, then by the magnitude that makes a row urgent within
    its band — days overdue, then days blocked, then revision count, then queue age. A
    site can qualify on several grounds; it appears ONCE, under its worst.

    PART 9 PARAMETRISED THE LAST BAND rather than forking the function.

      `own_stages`  which stages count as "waiting on you". Defaults to the Head's, so
                    every Part 5 caller is unchanged; the Design QC dashboard passes
                    QC_ACTION_STAGES.
      `own_only`    when True, ONLY that last band is produced — no overdue, no Design
                    Hold, no due-date revisions. Design QC's dashboard sets this: those
                    three bands are about how the tender is being RUN, which is the Head's
                    remit, and putting them on a reviewer's screen would hand them a list
                    of things they have no authority to fix.
    """
    today = today or timezone.localdate()
    rows = []
    seen = set()

    def _add(site, severity, magnitude, reason, marker):
        if site['assignment'].pk in seen:
            return
        seen.add(site['assignment'].pk)
        rows.append({
            'project': site['project'], 'designer': site['designer'],
            'severity': severity, 'magnitude': magnitude,
            'reason': reason, 'marker': marker,
            'stage': STAGE_LABELS.get(site['stage'], site['stage']),
            # PART 9: the KEY as well as the label, because the two artifacts live on two
            # different screens. An Arka-stage row has to link to design_head_review; the
            # package screen would tell the reviewer there is nothing to review yet, which
            # is true of the package and useless to somebody holding an Arka verdict.
            'stage_key': site['stage'],
        })

    if not own_only:
        for s in sorted((x for x in sites if x['overdue']),
                        key=lambda x: x['days_over'], reverse=True):
            attempt_no = s['assignment'].current_attempt_number or 1
            _add(s, _SEV_OVERDUE, s['days_over'],
                 f'{s["days_over"]} day(s) past the agreed date, on attempt {attempt_no}',
                 'danger')

        # PART 4.6 — an untriaged change request. Nothing else on any screen makes one
        # visible, and while it sits there a review is suspended and a designer is
        # waiting on a verdict nobody may record. Excluded from the `own_only` list on
        # purpose: triage is the Head's, and Design QC cannot clear this row.
        # SESSION B2b (D-11): days with the Head — _head_clock_start(), as the queue.
        for s in sorted((x for x in sites if x['pending_crs']),
                        key=lambda x: _head_clock_start(x['pending_crs'][0])):
            cr = s['pending_crs'][0]
            days = (today - timezone.localtime(_head_clock_start(cr)).date()).days
            _add(s, _SEV_CHANGE, days,
                 f'{change_request_noun(cr.origin, capital=True)} awaiting your '
                 f'decision — {days} day(s), '
                 f'attempt {cr.attempt.attempt_number}', 'danger')

        for s in sites:
            if not s['blocked']:
                continue
            started = s['assignment'].survey_returned_at
            days = (today - timezone.localtime(started).date()).days if started else 0
            reason = (s['assignment'].survey_return_reason or '').strip() or 'no reason recorded'
            _add(s, _SEV_BLOCKED, days, f'Design Hold {days} day(s) — {reason}', 'warning')

        # PROMPT 3.1a — the same "finished" test is_overdue() applies, and for the same
        # reason: a site awaiting PM approval has left the designer, so its revision count
        # is history rather than a live problem. The old `not x['released']` would have
        # listed it.
        #
        # A PM-rejected package is excluded on is_overdue()'s reasoning: the Head passed it,
        # so the designer delivered and the revisions are history. Named, not read through
        # DESIGN_NOT_WITH_DESIGNER_STATUSES, for the same reason as there (§D13).
        for s in sorted((x for x in sites if x['revisions'] >= 3
                         and x['assignment'].status not in DESIGN_WORK_FINISHED_STATUSES
                         and x['assignment'].status != DESIGN_PM_REJECTED),
                        key=lambda x: x['revisions'], reverse=True):
            _add(s, _SEV_REVISED, s['revisions'],
                 f'Due date revised {s["revisions"]} times', 'warning')

    # Longest-waiting items in the VIEWER's own queue, so their backlog is on the same
    # list as the designers' — a reviewer is a bottleneck like any other.
    #
    # An Arka's wait is dated from ITS OWN submitted_at, not from assignment.updated_at,
    # so this agrees with the queue-age panel. They diverge in practice: updated_at moves
    # on any assignment save, while submitted_at is when the item actually entered the
    # queue, and two panels reporting different ages for the same item is worse than
    # either number being slightly off.
    head_waiting = [s for s in sites if s['stage'] in own_stages]

    def _waiting_since(site):
        # An Arka waiting for a verdict dates from the submission itself. W-3: a legacy
        # `awaiting_head_arka` site is classified 'arka_submitted' too, so its clock still
        # runs from when the designer submitted, not from when it was parked.
        if site['stage'] == 'arka_submitted' and site['arka'] is not None:
            return site['arka'].submitted_at
        return site['assignment'].updated_at

    for s in sorted(head_waiting, key=_waiting_since):
        days = (today - timezone.localtime(_waiting_since(s)).date()).days
        _add(s, _SEV_HEAD, days,
             f'Waiting on you — {STAGE_LABELS.get(s["stage"], s["stage"]).lower()}, '
             f'{days} day(s)', 'secondary')

    rows.sort(key=lambda r: (r['severity'], -r['magnitude']))
    return rows[:limit]


# ---------------------------------------------------------------------------
# 5. Reviewer BOQ corrections per designer (BC-2)
#
# A COUNT OVER BOQCorrection, BESIDE THE REWORK RATE AND NEVER INSIDE IT. A reviewer fixing a
# quantity in place is the alternative to failing the attempt (BOQCorrection's docstring), so
# none of this touches attempt_cause_split() or rework_contribution(), and nothing here is a
# DesignAttempt. It is the designer's own slips caught at package review, as its own figure.
#
# A per-designer count for the Head and deputy on the tender dashboard, which already shows
# them every designer's rework. Nothing branches on it.
#
# EACH CORRECTION IS CREDITED TO THE DESIGNER AT CORRECTION TIME (BC-4).
# BOQCorrection.designer_at_correction is stamped by boq_correct from the site's
# assigned_to, so a later reassignment leaves the credit where it was. A NULL stamp (a row
# from before BC-4, or a site with no designer then) falls back to the CURRENT
# assigned_to, which is what BC-2 credited every row to. A counted correction with neither
# is not dropped: its site is counted in `unassigned_sites` for the footnote.
#
# TODO(BC-4): "reached review" (the denominator) is still credited to the CURRENT
# assigned_to, so after a reassignment the old designer keeps the site's corrections but
# loses the site from "reached review", and the new designer gains it with no
# corrections. Nothing records who worked the attempt that reached review: the
# nearest fields are DesignAttempt.boq_submitted_by, which is carried forward to the next
# attempt, and ArkaSubmission.submitted_by, which is per Arka version. Deferred because
# _allocate_one() reallocates only inside REALLOCATABLE_STATUSES and BC-3 made the admin
# assigned_to read-only, so the case is narrow: a rework site back in `in_design`, which
# can still be reallocated (DESIGN_MODULE_DEFERRED.md W1).
#
# REVIEWER ARKA/CAD REVISIONS (W-6, ruling 10) ARE A THIRD FIGURE ON THE SAME ROWS: new Arka
# or CAD versions Design QC or the Head put in during review (W-5). Like the corrections,
# they are shown beside rework and never added to it. A revision opens no attempt, so it
# cannot reach rework_contribution() anyway. Rulings (Zuber, 22 Nov 2026):
#   * counted   rows with reviewer_role set AND carried_forward_from NULL. A carried copy
#               keeps the reviewer fields so its label stays true, so counting it would
#               count one revision once per attempt it rides. Every row counts, so two
#               revisions on one site are two, as Quantity edits counts every edit.
#   * credited  to designer_at_revision ONLY — no fallback to the current designer (Q2).
#               Every revision is stamped when it is written, so a NULL means the designer
#               was deleted or the site had none then, and the current designer did not do
#               that work (answer 36). Those sites are their own footnote, so the
#               corrections' `unassigned_sites` is unchanged.
#   * scope     the same sites and the same reached-review gate as the corrections. Since
#               DW-2a an Arka may also be revised at Arka review, before its QC verdict
#               (`arka_submitted` is not a reached-review status): such a revision is
#               counted once the site reaches package review, and not before — nor ever, if
#               the site never gets there (Zuber, answer 3, 26 Nov 2026). Every other
#               revision opens only from in_qc, so the gate drops none of those.
#   * counts only — no revisions rate, so REVIEWED_MIN_FOR_RATE has nothing to hide (Q1).
#   * NO CHANGE-REQUEST EXCLUSION (Q5): design_views._revision_window_refusal() refuses
#     while a change request is open on the attempt, and a change request cites BOQ
#     corrections only, never a revision. No drill-down list either.
# ---------------------------------------------------------------------------

#: Fewest reached-review sites a designer needs before the panel shows a rate. Below this
#: the rate column shows a dash and only the counts are shown: 1 of 2 reads as 50% and
#: says nothing about the designer.
REVIEWED_MIN_FOR_RATE = 5

#: Statuses a site can only hold after its package went to review. One of three signals —
#: see _reached_review() — because the ledger alone undercounts: design StatusTransition
#: rows start on 16 Sep 2026 (0079), and four sites in the 2 Nov restore (MB0014, MB0141,
#: MB0164, MB0191) reached review before that with no ledger row at all.
PACKAGE_REVIEW_REACHED_STATUSES = (
    DESIGN_ARTIFACTS_UPLOADED, DESIGN_IN_QC, DESIGN_QC_FAILED, DESIGN_AWAITING_HEAD_QC,
    DESIGN_AWAITING_PM_APPROVAL, DESIGN_PM_REJECTED, DESIGN_RELEASED,
)


def _change_request_closed_at():
    """When a change request stopped being open, as one expression across verdicts.

    `pm_decided_at` closes ONLY a pm_rejected request: a forwarded one carries the same
    stamp and is still `pending`. The resulting attempt's opened_at is the fallback for
    Part 4 rows migrated as accepted with no decided_at. A closed request with none of
    these yields NULL, and NULL > x is not true, so a request whose close time is unknown
    excludes nothing by time — only its cited rows, through the M2M.
    """
    return Case(
        When(verdict=CHANGE_REQUEST_PM_REJECTED, then=F('pm_decided_at')),
        default=Coalesce('decided_at', 'corrected_at', 'withdrawn_at',
                         'resulting_attempt__opened_at'),
    )


def reviewer_corrections():
    """BOQCorrection rows that count against the designer: corrections made in review.

    BOTH B-06 EXCLUSIONS, IN SQL, so the panel stays at one query:

      cited       any row a change request's `boq_corrections` links — the evidence of a
                  `corrected` verdict. The same through-table read that
                  design_views._uncited_corrections_since() excludes on.
      while open  any row made while a change request on this site was open (with_pm or
                  pending), cited or not: requested_at <= corrected_at and the request was
                  still open at corrected_at. This is the BC-1 Head exception
                  (DESIGN_MODULE_DEFERRED V3). with_pm is included although BC-1 closes the
                  screen then, because a row made in that window before BC-1 is still not
                  the designer's.

    Site-level rather than attempt-level, and the two agree: BOQCorrection has no attempt,
    an open request keeps its attempt current, and accepting it opens the next attempt at
    decided_at, which is also when this window closes.

    A correction made in review BEFORE a later request was raised still counts — that
    request's window starts at its own requested_at.
    """
    cited = DesignChangeRequest.boq_corrections.through.objects.values('boqcorrection_id')
    # Correlated on boq_id: the request reaches the BOQ through Project's reverse
    # one-to-one, so the outer reference stays a plain column of BOQCorrection.
    open_then = (DesignChangeRequest.objects
                 .filter(attempt__assignment__project__boq=OuterRef('boq_id'),
                         requested_at__lte=OuterRef('corrected_at'))
                 .annotate(closed_at=_change_request_closed_at())
                 .filter(Q(verdict__in=CHANGE_REQUEST_OPEN_VERDICTS)
                         | Q(closed_at__gt=OuterRef('corrected_at'))))
    return BOQCorrection.objects.exclude(pk__in=cited).filter(~Exists(open_then))


#: DesignAssignment -> its site's BOQ corrections, and the designer each was stamped with.
_CORRECTIONS = 'project__boq__corrections'
_STAMPED     = f'{_CORRECTIONS}__designer_at_correction'


def _correction_count(counted, action):
    """Count of the joined corrections that are in `counted` (reviewer_corrections()) and
    of one action — or, given a tuple, of any of those actions (DW-2b: the three ACCB
    actions are one figure). A filtered aggregate, so the uncounted rows still join (and
    still form their own stamped-designer groups, with 0 here) but add nothing."""
    lookup = 'in' if isinstance(action, tuple) else 'exact'
    return Count(_CORRECTIONS, filter=Q(**{f'{_CORRECTIONS}__in': counted,
                                           f'{_CORRECTIONS}__action__{lookup}': action}))


def _stamped_designer(fact):
    """The designer a correction group was stamped with, built from the panel query's own
    columns. Only for a designer who holds no site on this tender now, so `sites` has no
    profile for them; fetching one would be a second query. Unsaved and display-only:
    the panel and template read .pk and .user's names, nothing else."""
    return UserProfile(pk=fact['stamped_id'], user=User(
        username=fact['stamped_username'], first_name=fact['stamped_first_name'],
        last_name=fact['stamped_last_name']))


def _reached_review(status, in_ledger, qc_started):
    """Whether a site's package has been to review — the denominator's test.

    Any of three, because no single source covers every site:
      in_ledger   a StatusTransition into artifacts_uploaded — the record since 16 Sep 2026;
      qc_started  an attempt with qc_started_at — Design QC opened it, ledger or not;
      status      the site is at or past artifacts_uploaded now.
    NOT boq_submitted_at: a stamped BOQ can sit unreviewed in the Arka review (BC-1 rulings
    A and B). Missed: a pre-ledger site put on Design Hold from artifacts_uploaded before
    QC started, which no surviving field records.
    """
    return in_ledger or qc_started or status in PACKAGE_REVIEW_REACHED_STATUSES


def _reviewer_revision_facts(model, assignment_ids):
    """Reviewer revisions of one model (ArkaSubmission or DesignFile) on these
    assignments, counted per (assignment, designer at revision). ONE query.

    Only original revisions: reviewer_role set and carried_forward_from NULL (see the W-6
    note above). The stamped designer's names come along in the same columns
    _stamped_designer() reads, so a designer who holds no site here costs no extra query.
    """
    return list(
        model.objects
        .filter(attempt__assignment_id__in=assignment_ids,
                carried_forward_from__isnull=True)
        .exclude(reviewer_role='')
        .values(assignment_pk=F('attempt__assignment_id'),
                stamped_id=F('designer_at_revision_id'),
                stamped_username=F('designer_at_revision__user__username'),
                stamped_first_name=F('designer_at_revision__user__first_name'),
                stamped_last_name=F('designer_at_revision__user__last_name'))
        .annotate(revisions=Count('pk'))
        .order_by())


def reviewer_correction_panel(sites):
    """One row per designer with a site that reached package review, or a counted
    correction or reviewer revision credited to them, in THREE queries (one for the
    corrections, plus W-6's one per revision model).

    `sites` is tender_metrics()['sites'], already in memory; the current designer and
    status come from there. The query adds, per assignment, the two review signals the
    rows do not carry, and the counted corrections grouped by the designer each was
    stamped with. No query at all for a tender with no assignments.

    Per designer:
      reviewed         sites that reached package review — the denominator, credited to
                       the CURRENT designer (see the TODO(BC-4) above).
      sites_corrected  sites with at least one counted correction credited to this
                       designer. Several edits on one BOQ are one site.
      rate             sites_corrected / reviewed, as a whole percent; None when reviewed
                       is 0 (a designer credited only with corrections on sites since
                       reassigned). `rate_shown` is False below REVIEWED_MIN_FOR_RATE and
                       the template shows a dash: kept as a number rather than None so
                       the threshold is a display rule only.
      quantity_edits   counted quantity_changed rows; lines_added likewise for line_added.
      accb_changes     DW-2b: counted ACCB edits, adds and removes, each one (Q4). They count
                       toward sites_corrected and the rate like the other two.
      arka_revisions   W-6: reviewer Arka revisions credited to this designer (stamp only).
      cad_revisions    the same for CAD. `revisions` = their sum. Counts only, no rate.

    `unassigned_sites` counts reached-review sites with a counted correction credited to
    nobody (no stamp and no current designer) — a footnote, never a row.
    `unassigned_revision_sites` is its W-6 twin for revisions with no designer stamped.

    A correction on a site that never reached review is not counted: BC-1 makes such a row
    impossible, and counting one made before BC-1 could push the rate past 100%.
    """
    assignment_ids = [s['assignment'].pk for s in sites]
    if not assignment_ids:
        return {'rows': [], 'total_edits': 0, 'unassigned_sites': 0,
                'total_revisions': 0, 'unassigned_revision_sites': 0,
                'rate_min': REVIEWED_MIN_FOR_RATE,
                'reviewed_projects': {}, 'corrected_projects': {}}

    # Every assignment on the tender LEFT JOINed to its site's corrections and grouped by
    # (assignment, stamped designer): one result row per assignment with no corrections,
    # one per stamped designer otherwise (NULL is one group). Each row carries the
    # assignment's two review signals and that group's counted corrections by action, plus
    # the stamped designer's names for _stamped_designer(). One statement however many
    # sites or designers; BOQ is one-to-one with Project, so the join fans out only by
    # correction and the counts are not multiplied.
    counted = reviewer_corrections().values('pk')
    facts = list(
        DesignAssignment.objects.filter(pk__in=assignment_ids)
        .values('pk',
                stamped_id=F(f'{_STAMPED}_id'),
                stamped_username=F(f'{_STAMPED}__user__username'),
                stamped_first_name=F(f'{_STAMPED}__user__first_name'),
                stamped_last_name=F(f'{_STAMPED}__user__last_name'))
        .annotate(
            in_ledger=Exists(StatusTransition.objects.filter(
                subject_type=SUBJECT_DESIGN_ASSIGNMENT, subject_id=OuterRef('pk'),
                to_status=DESIGN_ARTIFACTS_UPLOADED)),
            qc_started=Exists(DesignAttempt.objects.filter(
                assignment_id=OuterRef('pk'), qc_started_at__isnull=False)),
            quantity_edits=_correction_count(counted, BOQ_CORRECTION_QUANTITY_CHANGED),
            lines_added=_correction_count(counted, BOQ_CORRECTION_LINE_ADDED),
            # DW-2b: one more aggregate in the same statement, so the panel's query count
            # does not move.
            accb_changes=_correction_count(counted, BOQ_CORRECTION_ACCB_ACTIONS),
        )
        .order_by())
    # W-6 — reviewer revisions, one query per model. Separate statements, not more
    # aggregates on the one above: joining revisions there too would multiply its
    # correction rows and change every correction count.
    revision_facts = (('arka_revisions', _reviewer_revision_facts(ArkaSubmission,
                                                                  assignment_ids)),
                      ('cad_revisions', _reviewer_revision_facts(DesignFile,
                                                                 assignment_ids)))

    site_by_assignment = {s['assignment'].pk: s for s in sites}
    reached = {fact['pk'] for fact in facts
               if _reached_review(site_by_assignment[fact['pk']]['assignment'].status,
                                  fact['in_ledger'], fact['qc_started'])}
    # The profiles already in hand, so a stamp naming a designer who still holds a site
    # here reuses that object rather than a built one.
    known = {s['designer'].pk: s['designer'] for s in sites if s['designer'] is not None}

    by_designer = {}

    def _row(designer):
        return by_designer.setdefault(designer.pk, {
            'designer': designer, 'reviewed': 0, 'quantity_edits': 0, 'lines_added': 0,
            'accb_changes': 0,
            'arka_revisions': 0, 'cad_revisions': 0,
            'projects': [], 'corrected': {},
        })

    # The denominator, by current designer, exactly as BC-2.
    for s in sites:
        if s['designer'] is not None and s['assignment'].pk in reached:
            row = _row(s['designer'])
            row['reviewed'] += 1
            row['projects'].append(s['project'])

    # The numerator, by stamped designer, falling back to the current one.
    unassigned = set()
    for fact in facts:
        if fact['pk'] not in reached or not (fact['quantity_edits'] or fact['lines_added']
                                             or fact['accb_changes']):
            continue
        site = site_by_assignment[fact['pk']]
        if fact['stamped_id'] is not None:
            designer = known.get(fact['stamped_id']) or _stamped_designer(fact)
        else:
            designer = site['designer']
        if designer is None:
            unassigned.add(fact['pk'])
            continue
        row = _row(designer)
        # Keyed by project: a site can reach here twice for one designer, as a NULL-stamp
        # group and a group stamped with that same (current) designer.
        row['corrected'][site['project'].pk] = site['project']
        row['quantity_edits'] += fact['quantity_edits']
        row['lines_added']    += fact['lines_added']
        row['accb_changes']   += fact['accb_changes']

    # W-6 — the revisions, by stamped designer ONLY (no fallback, ruling Q2). Same gate
    # as the corrections; a designer credited with revisions alone still gets a row
    # (Reached review 0, rate dash), as BC-4 does for corrections (Q3).
    unassigned_revisions = set()
    for key, revision_rows in revision_facts:
        for fact in revision_rows:
            if fact['assignment_pk'] not in reached:
                continue
            if fact['stamped_id'] is None:
                unassigned_revisions.add(fact['assignment_pk'])
                continue
            designer = known.get(fact['stamped_id']) or _stamped_designer(fact)
            _row(designer)[key] += fact['revisions']

    rows = sorted(by_designer.values(),
                  key=lambda r: (r['designer'].user.get_full_name()
                                 or r['designer'].user.username).lower())
    for row in rows:
        row['sites_corrected'] = len(row['corrected'])
        row['rate'] = (round(100 * row['sites_corrected'] / row['reviewed'])
                       if row['reviewed'] else None)
        row['rate_shown'] = row['reviewed'] >= REVIEWED_MIN_FOR_RATE
        row['revisions'] = row['arka_revisions'] + row['cad_revisions']
    return {
        'rows': rows,
        'total_edits': sum(r['quantity_edits'] + r['lines_added'] + r['accb_changes']
                           for r in rows),
        'unassigned_sites': len(unassigned),
        'total_revisions': sum(r['revisions'] for r in rows),
        'unassigned_revision_sites': len(unassigned_revisions),
        'rate_min': REVIEWED_MIN_FOR_RATE,
        # designer pk -> that designer's reviewed sites. Every row's designer is a key,
        # with an empty list for one credited only with corrections: the dashboard view
        # opens the drill-down only for a pk found here.
        'reviewed_projects': {r['designer'].pk: r['projects'] for r in rows},
        # designer pk -> the sites with corrections credited to them, for the drill-down.
        'corrected_projects': {r['designer'].pk: list(r['corrected'].values())
                               for r in rows},
    }


def reviewer_correction_drill(panel, designer_pk):
    """The counted correction rows behind one designer's figures, per site. ONE query.

    Only on request (?corrections=<pk>), so the dashboard's own render stays at one. Reads
    the same reviewer_corrections() the counts read, over the sites the panel credited to
    this designer, credited the same way (stamp, else current assigned_to), so the rows
    listed always add up to the row's figures. Returns
    [{'project': p, 'corrections': [...]}] for sites with at least one row, by site code.
    """
    projects = panel['corrected_projects'].get(designer_pk, [])
    by_project = {p.pk: {'project': p, 'corrections': []} for p in projects}
    # Every counted row on those sites credited to this designer, oldest first; the
    # corrector's user is joined for the "by" column.
    for correction in (reviewer_corrections()
                       .filter(boq__project_id__in=list(by_project))
                       .annotate(credited_id=Coalesce(
                           'designer_at_correction_id',
                           'boq__project__design_assignment__assigned_to_id'))
                       .filter(credited_id=designer_pk)
                       .select_related('boq', 'corrected_by__user')
                       .order_by('corrected_at', 'pk')):
        by_project[correction.boq.project_id]['corrections'].append(correction)
    return sorted((g for g in by_project.values() if g['corrections']),
                  key=lambda g: g['project'].project_id)
