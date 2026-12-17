"""
RPT-B1 — who was active, and where, over a reporting Period. Pure reads, no view.

    report = activity_report(period)              # the period AND period.previous
    report.current.active_users.rows              # per user: actions, sites, last action
    report.current.active_sites.in_execution      # per site, split execution / design
    report.current.bulk_actions                   # each bulk batch, counted once
    row.kinds                                     # per user: (kind label, count), most first
    active_users(period).current / .previous      # one figure, both periods
    accounts_by_role()                            # active accounts per role, one query

Every public function takes a report_periods.Period and issues a FIXED number of queries
(ten) whatever the period's length or the number of sites: the rows of both periods are
fetched together and split in Python. A count is never re-derived by a second query.

DEFINITIONS (decisions D4-D11 and Zuber's pre-flight rulings 1-7, 28 Nov 2026)

    action          one of:
                      - an ActivityLog row passing site_dashboard.human_activity_q() (logins,
                        logouts, *_opened reads and the scheduler's codes are out);
                      - a contractor attendance entry, not voided, on its `date` and timed by
                        `recorded_at` (attendance writes no ActivityLog);
                      - a StatusTransition row with an actor ONLY when it is UNPAIRED: no
                        ActivityLog row by the same actor on the same site (NULL matched
                        with NULL) within PAIR_WINDOW. Nearly every ledger row has its log
                        twin written in the same request (2979 of 2980 on production), so
                        counting both would add ~56% phantom actions (RPT-B1 pre-flight 3).
                    A login alone is not an action.
    bulk action     a run by the same actor with the same code, each row within
                    activity_codes.BULK_BATCH_GAP_SECONDS of the previous, touching at least
                    BULK_MIN_SITES distinct sites. It counts as ONE action for its actor, on
                    the period its first row falls in (edge case 3: a batch crossing
                    midnight IST belongs to the day it started), and it never makes a site
                    active. Unpaired ledger rows are batched by the same rule, their code
                    being "subject_type:to_status". Batches by the same actor that start
                    within BULK_MERGE_SECONDS of each other over the same set of sites are
                    ONE bulk action showing every code (B1 answer 1): design_bulk_allocate
                    writes design_allocated and design_qc_assigned per site in one POST.
    active user     an active account AND active profile with at least one action. Shown
                    with their CURRENT role (edge case 7). Deactivated users are left out of
                    every list and total (D11); their rows still make a site active.
    signed in, no action
                    an active user with a 'user_login' row in the period and no action. Not
                    "opened the app": sessions last two weeks, so a returning user writes no
                    login row (RPT-A T2).
    active site     a live site (permissions.dashboard_live_sites(): not deleted, not test,
                    not Completed or Cancelled) with a non-bulk ActivityLog human activity row in the
                    period — the rule site_breakdown()'s "Active today" applies, over a
                    longer window, through the same human_activity_between(). Attendance
                    never makes a site active (5 Nov rule). Rows with no actor count for the
                    site, as they do there. Split by the site's status NOW (edge case 5): a
                    Draft is "in design", anything else "in execution"; neither includes
                    the other. A site whose only rows are bulk is listed apart and is not
                    active.
    open tasks, no activity
                    an active user holding at least one open task (any task type, not Done,
                    not a mirror, not N/A) on a live site, with no action in the period.
                    Open and overdue counts are AS OF NOW, never rebuilt for a past period;
                    overdue is the PM card's rule, site_dashboard.card_overdue_q().
    site label      site_code, else project_id (ruling 4); the site's name travels
                    separately and never in the label.

WHICH SITES COUNT FOR WHAT (D11 and B1 answer 2)
    test or deleted site   dropped everywhere: no action, no site, no user credit
    Cancelled site         its actions CREDIT THE USER (their action count and site list)
                           but it is never an active site, nor a bulk-only one
    every other site       counts for the user and, under the rule above, as active
Rows with no site are kept: a Design BOQ group or a material approval is a real action
with nowhere to put it (edge case 2), counted under `actions_without_site`.

ACTION KINDS (RPT-B2a, Zuber's Q2/Q3 answers, 28 Nov 2026)
    Every action a user is credited with is also counted under a KIND, in the same pass
    that counts it, so a user's kinds always add up to their actions: there is one
    counting path, not a second one that could drift. The kind is a readable label:
      - an ActivityLog row with a code: action_kind_label(code)
      - an ActivityLog row with NO code (the ~80 legacy call sites): its entity type,
        ENTITY_KIND_LABELS, read from the same fetch (no extra query)
      - an unpaired ledger row: "Task → Done"
      - attendance: ATTENDANCE_KIND
      - a bulk action: "Bulk: " and the labels of every code it merged

PER SITE (RPT-B2b, decision D2 and Zuber's rulings of 28 Nov 2026)
    The same pass that makes a site active also counts, for that site, who did it (named
    active users, "System" for rows with no actor), each action's kind, its CATEGORY
    (ACTION_CATEGORIES, from the code) and, for a task event, the task's phase. So a site's
    categories always add up to its actions, and the three type totals of "Site activities
    by type" add up to the actions of "Active projects, tenders & sites": one counting path.
    The counted rows are a site's non-bulk ActivityLog rows on a live site, Draft and
    execution alike, rows with no actor included; attendance is shown apart (ruling 4:
    attendance makes the user active, never the site).
    attendance only a live site with a non-voided attendance entry dated in the period and
                    NO ActivityLog row of any kind (bulk included) in the period.
    gone quiet      site_dashboard's rule exactly, AS OF NOW (site_roster()): QUIET_DAYS or
                    more since the latest human row, else since activation, else creation;
                    non-Draft sites only, as on the dashboard. Bulk rows count there.
    tender          the site's Program; with none, Residential, "CAPEX (standalone)", or
                    for a RESCO site "RESCO (no tender)" (none on the 28 Nov restore).
"""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from django.db.models import (Case, Count, Exists, F, IntegerField, Max, OuterRef, Q,
                              Subquery, Value, When)
from django.db.models.functions import Coalesce, NullIf
from django.utils import timezone

from .activity_codes import BULK_BATCH_GAP_SECONDS, BULK_MERGE_SECONDS, BULK_MIN_SITES
from .models import (ActivityLog, ContractorAttendance, Project, StatusTransition, Task,
                     TaskTemplate, TaskTemplatePhase, UserProfile)
from .permissions import (PROJECT_STATUS_COMPLETED, dashboard_live_sites,
                          dashboard_not_cancelled_sites)
from .site_breakdown import DRAFT_STATUS
from .site_dashboard import (QUIET_DAYS, card_overdue_q, human_activity_between,
                             human_activity_q, latest_activity_feeds, quiet_days)
from .task_health import OPEN_STATUSES
from .utils import applicable_tasks_q, human_owned_tasks_q


#: The login row signals.log_user_login() writes. Already in NON_ACTIVITY_CODES, so it is
#: never an action; read here only for "signed in, no action".
LOGIN_ACTION_CODE = 'user_login'

#: How close a StatusTransition must be to an ActivityLog row (same actor, same site) to be
#: the same action. The two are written in one request, milliseconds apart; 5 s is the
#: window the RPT-B1 pre-flight measured against (2979 of 2980 rows paired).
PAIR_WINDOW = timedelta(seconds=5)

#: Rows are fetched this far beyond the periods so a bulk batch that runs over a period's
#: edge is still seen whole: its size decides whether it is bulk at all. A real bulk POST
#: lasts about a second (30 sites in 1 s on 25 Nov); ten minutes of 2-second gaps would
#: be a 300-row batch, far longer than any seen.
BATCH_LOOKAROUND = timedelta(minutes=10)

#: The Project statuses dashboard_live_sites() leaves out. A Cancelled or Completed site's
#: actions still credit the person who did them (B1 answer 2; CX-B2 for Completed, so the
#: completion itself shows in the period it happened); the site is never an active site.
CANCELLED_STATUS = 'Cancelled'
COMPLETED_STATUS = PROJECT_STATUS_COMPLETED   # 'Commissioned', shown as "Completed" (A8)

STAGE_EXECUTION = 'execution'
STAGE_DESIGN = 'design'
STAGE_CANCELLED = 'cancelled'   # credits users only; never counted as an active site
STAGE_COMPLETED = 'completed'   # CX-B2: credits users only; never counted as an active site

#: The stages whose actions credit people but never make the site active.
CREDIT_ONLY_STAGES = frozenset({STAGE_CANCELLED, STAGE_COMPLETED})

SOURCE_LOG = 'log'        # a bulk batch of ActivityLog rows
SOURCE_LEDGER = 'ledger'  # a bulk batch of unpaired StatusTransition rows


# ---------------------------------------------------------------------------
# Site label (D10, ruling 4)
# ---------------------------------------------------------------------------

def site_label(project):
    """The site's short name in every report: site_code, else project_id. Residential sites
    have no site_code, so they read as their HRP-RES-… id. Never the customer's name."""
    return project.site_code or project.project_id


def site_label_expr(prefix=''):
    """site_label() as a queryset expression, for .annotate(label=site_label_expr()).
    NullIf turns a blank site_code into NULL so Coalesce falls through to project_id, the
    same as `or` does above; the two are pinned equal by tests_report_foundations."""
    return Coalesce(NullIf(F(f'{prefix}site_code'), Value('')), F(f'{prefix}project_id'))


def site_name(project):
    """The site's longer name, shown beside the label: site_name, else customer_name."""
    return project.site_name or project.customer_name or ''


def _person_name(profile):
    user = profile.user
    return user.get_full_name() or user.username


# ---------------------------------------------------------------------------
# Action kinds (RPT-B2a, Q3): the readable name of what an action was
# ---------------------------------------------------------------------------
# There is no code -> label map anywhere in the app (pre-flight 3), and ActivityLog's
# `action` text is free-form (it carries task names and DC numbers), so grouping by it
# would scatter one kind of work over dozens of rows. The label is built from the code
# instead, by the rule Zuber confirmed: drop a leading "design_", underscores to spaces,
# sentence case, short forms in capitals. design_head_qc_passed -> "Head QC passed".
# Since RPT-C1 one map does exist, CODE_KIND_LABELS, for the codes given to the formerly
# blank call sites only; it is read first and the rule covers every other code.

#: Words kept in capitals when a code is turned into words.
SHORT_FORMS = frozenset({'qc', 'qa', 'boq', 'pm', 'se', 'accb', 'acdb', 'dcdb', 'grn', 'dc',
                         'po', 'pi', 'cod'})

#: The prefix dropped from a code: most of the app's codes are design workflow codes, and
#: on a report of who did what, "Design" in front of each of them says nothing.
DROPPED_CODE_PREFIX = 'design_'

ATTENDANCE_KIND = 'Attendance recorded'
BULK_KIND_PREFIX = 'Bulk: '

#: The kind of an ActivityLog row with NO action_code, by its entity_type (Q3 (ii)). The
#: legacy call sites never got a code (migration 0043 left them blank on purpose); their
#: entity type is the stable part of what they wrote. Built from every entity type a
#: blank-code human activity row carries on the 27 Nov production restore.
ENTITY_KIND_LABELS = {
    'Task': 'Task update',                    # nearly all "Updated due date for task: …"
    'Project': 'Project update',              # activated, coordinators, fields edited
    'User': 'User account',                   # profile edits (and pre-28 Jul login rows)
    'File': 'File upload',
    'ChecklistItemCompletion': 'Checklist answered',
    'DeliveryChallan': 'Delivery challan',    # DC created, GRN confirmed
    'Notification': 'Notification setting',   # "Notification pref updated for …"
    'NotificationEventSetting': 'Notification setting',
    'Milestone': 'Milestone update',
    'Issue': 'Issue update',
    'BOQItemMaster': 'BOQ catalogue edit',
    'Comment': 'Comment',
    'System': 'System setting',               # master switches, feature gates
    'PaymentRequest': 'Payment request',
}
#: A blank-code row with no entity type either.
OTHER_KIND = 'Other'

#: Labels for the codes RPT-C1 gave the formerly blank call sites
#: (activity_codes.FORMERLY_BLANK_CODES), read BEFORE the naming rule (Zuber's C4 ruling,
#: 28 Nov 2026). Spelt out because the rule would say "Project activated" where the
#: Reports section says "site" everywhere, and "Task commented" for a comment. The keys
#: equal FORMERLY_BLANK_CODES exactly; tests_activity_codes_c1 fails if the two drift.
CODE_KIND_LABELS = {
    'project_activated': 'Site activated',
    'project_fields_edited': 'Site fields edited',
    'project_coordinators_updated': 'Coordinators updated',
    'cascade_scheduling_enabled': 'Cascade scheduling enabled',
    'project_created_from_zoho': 'Site created from Zoho',
    'boq_acknowledged': 'BOQ acknowledged',
    'boq_submitted': 'BOQ submitted',
    'boq_revision_requested': 'BOQ revision requested',
    'project_file_uploaded': 'Site file uploaded',
    'task_file_uploaded': 'Task file uploaded',
    'file_deleted': 'File deleted',
    'checklist_item_answered': 'Checklist answered',
    'task_commented': 'Comment on task',
    'task_comment_replied': 'Reply on task',
    'issue_commented': 'Comment on issue',
    'issue_comment_replied': 'Reply on issue',
    'task_comment_deleted': 'Task comment deleted',
    'issue_comment_deleted': 'Issue comment deleted',
    'issue_in_progress': 'Issue in progress',
    'issue_assigned': 'Issue assigned',
    'issue_unassigned': 'Issue unassigned',
    'dc_created': 'DC created',
    'grn_confirmed': 'GRN confirmed',
    'grn_overridden': 'GRN overridden',
    'system_setting_changed': 'System setting changed',
    'user_deactivated': 'User deactivated',
    'user_reactivated': 'User reactivated',
    'user_role_changed': 'User role changed',
    'user_profile_updated': 'User profile updated',
    'user_password_reset': 'User password reset',
    'user_created': 'User created',
    'notification_pref_changed': 'Notification preference changed',
    'notify_event_switched': 'Notification switched',
    'notify_template_activated': 'Notification template activated',
    'notify_template_draft_discarded': 'Notification draft discarded',
    'notify_template_restored': 'Notification version restored',
    'checklist_created': 'Checklist created',
    'checklist_published': 'Checklist published',
    'checklist_archived': 'Checklist archived',
    'checklist_renamed': 'Checklist renamed',
    'checklist_deleted': 'Checklist deleted',
    'checklist_item_added': 'Checklist item added',
    'checklist_item_edited': 'Checklist item edited',
    'checklist_item_deleted': 'Checklist item deleted',
    'checklist_item_moved': 'Checklist item moved',
    'checklist_linked': 'Checklist linked',
    'checklist_unlinked': 'Checklist unlinked',
    'stock_location_created': 'Warehouse created',
    'stock_location_updated': 'Warehouse updated',
    'stock_location_activated': 'Warehouse activated',
    'stock_location_deactivated': 'Warehouse deactivated',
    'boq_catalogue_item_created': 'BOQ catalogue item created',
    'boq_catalogue_item_updated': 'BOQ catalogue item updated',
    'boq_catalogue_item_activated': 'BOQ catalogue item activated',
    'boq_catalogue_item_deactivated': 'BOQ catalogue item deactivated',
    'boq_catalogue_unit_fixed': 'Catalogue unit fixed',
    'due_date_changed': 'Due date changed',
    'milestone_updated': 'Milestone updated',
}

#: Ledger subjects (StatusTransition.subject_type) as they read on a report.
LEDGER_SUBJECT_LABELS = {
    'design_assignment': 'Design',
    'delivery_challan': 'DC',
    'payment_milestone': 'Milestone',
    'payment_request': 'Payment request',
    'payment_receipt': 'Receipt',
    'approval_request': 'Approval',
}


def _words(text):
    """`text` split on underscores and spaces, short forms in capitals, the rest as stored."""
    return [w.upper() if w.lower() in SHORT_FORMS else w
            for w in text.replace('_', ' ').split()]


def _sentence(words):
    """The words with the first one capitalised. A short form is already in capitals."""
    if not words:
        return ''
    first = words[0]
    return ' '.join([first[:1].upper() + first[1:]] + words[1:])


def ledger_kind_label(code):
    """'task:Done' -> 'Task → Done'; 'design_assignment:awaiting_head_qc' ->
    'Design → awaiting head QC'. The status keeps its stored case: task statuses are
    already words ('In Progress'), design ones are codes."""
    subject, _, status = code.partition(':')
    subject_text = LEDGER_SUBJECT_LABELS.get(subject) or _sentence(_words(subject))
    return f'{subject_text} → {" ".join(_words(status))}'


def entity_kind_label(entity_type):
    """The kind of a blank-code row: ENTITY_KIND_LABELS, else the entity type in words
    ('PurchaseOrder' -> 'Purchase order'), else OTHER_KIND."""
    if entity_type in ENTITY_KIND_LABELS:
        return ENTITY_KIND_LABELS[entity_type]
    if not entity_type:
        return OTHER_KIND
    # An entity type no blank-code row carried on 27 Nov: split its CamelCase so a new
    # one reads sensibly without a code change here.
    return _sentence(re.sub(r'(?<!^)(?=[A-Z])', ' ', entity_type).lower().split())


def action_kind_label(code, entity_type=''):
    """The readable kind of one action. `code` is an ActivityLog action_code, a ledger
    "subject_type:to_status" code, or blank (then `entity_type` decides)."""
    if not code:
        return entity_kind_label(entity_type)
    if code in CODE_KIND_LABELS:
        return CODE_KIND_LABELS[code]
    if ':' in code:
        return ledger_kind_label(code)
    if code.startswith(DROPPED_CODE_PREFIX) and len(code) > len(DROPPED_CODE_PREFIX):
        code = code[len(DROPPED_CODE_PREFIX):]
    return _sentence(_words(code))


def bulk_kind_label(codes):
    """'Bulk: Allocated + QC assigned' for a merged batch of design_allocated and
    design_qc_assigned. Codes in sorted order, as BulkAction.action_code joins them."""
    return BULK_KIND_PREFIX + ' + '.join(action_kind_label(c) for c in sorted(codes))


# ---------------------------------------------------------------------------
# Action categories (RPT-B2b, Zuber's ruling 3, 28 Nov 2026)
# ---------------------------------------------------------------------------

#: THE category map, in the order "Activity by category" lists it: (category, exact
#: codes, code prefixes).
#: PRECEDENCE: an exact code ALWAYS wins over any prefix. Every category's exact codes
#: are tried first (_EXACT_CATEGORY), and only a code listed in none of them is matched
#: against the prefixes, in this order. So task_status_done is "Tasks completed" and
#: due_date_changed "Due date changes", whatever prefix they share with another
#: category (tests_report_foundations.CategoryMapTests pins every exact code). A code
#: nothing matches, and a blank code, is CATEGORY_OTHER; the report lists any Other
#: code it meets. No "Approvals" row for now: the approval workflow
#: writes no ActivityLog row, and its own report is held back (ruling 3).
#: "boq_" is meant for the Design BOQ codes on a site; the catalogue's boq_catalogue_*
#: codes match it too but never carry a site, so they never reach a site figure.
#: The "task_" and "phase_" prefixes (beyond the listed codes) catch task codes the
#: 92-day restore did not show, such as task_comment_replied, instead of leaving them Other.
ACTION_CATEGORIES = (
    ('Due date changes', frozenset({'due_date_changed'}), ()),
    ('Task updates', frozenset({
        'task_assigned', 'task_status_in_progress', 'task_reassigned',
        'checklist_item_answered', 'task_file_uploaded', 'task_payment_flag_corrected',
        'phase_tasks_reordered', 'phase_rule_override', 'task_submitted_for_approval',
        'task_location_label_set', 'task_template_linked', 'task_renamed',
        'task_marked_not_applicable', 'task_duplicated_for_location', 'task_commented',
        'task_unassigned', 'phase_rule_override_explained'}), ('task_', 'phase_')),
    ('Tasks completed', frozenset({'task_status_done', 'task_approved',
                                   'task_self_certified'}), ()),
    ('Design', frozenset(), ('design_', 'boq_', 'change_request_')),
    ('Deliveries', frozenset(), ('dc_', 'grn_')),
    ('Issues', frozenset(), ('issue_',)),
    ('Site setup', frozenset({
        'opex_site_created', 'project_activated', 'project_created_from_zoho',
        'pm_assigned', 'project_coordinators_updated', 'project_fields_edited',
        # CX-B1 (pre-flight answer Q6): the four close moves of project_status.py. Their
        # labels come from the naming rule ("Project cancelled" ...): CODE_KIND_LABELS
        # must equal activity_codes.FORMERLY_BLANK_CODES, which these never were.
        'project_cancelled', 'project_cancel_undone', 'project_completed',
        'project_reopened',
        # CX-B3 (Q6): a person typing a Completed site's missing completion date. The
        # day-one code 'project_completed_day_one' is listed too so a site's history
        # files it here, though NON_ACTIVITY_CODES keeps it out of every count.
        'project_completion_date_recorded', 'project_completed_day_one'}),
        ('site_qaqc_', 'qaqc_visit_')),
    ('Documents', frozenset({'project_file_uploaded', 'file_deleted'}), ()),
    ('Finance', frozenset(), ('milestone_',)),
)
CATEGORY_OTHER = 'Other'
#: Every category in display order, Other last.
CATEGORY_ORDER = tuple(name for name, _, _ in ACTION_CATEGORIES) + (CATEGORY_OTHER,)

_EXACT_CATEGORY = {code: name for name, codes, _ in ACTION_CATEGORIES for code in codes}


def action_category(code):
    """The category of an ActivityLog action_code under ACTION_CATEGORIES."""
    if not code:
        return CATEGORY_OTHER
    if code in _EXACT_CATEGORY:
        return _EXACT_CATEGORY[code]
    for name, _, prefixes in ACTION_CATEGORIES:
        if prefixes and code.startswith(prefixes):
            return name
    return CATEGORY_OTHER


# ---------------------------------------------------------------------------
# Site types and tenders (RPT-B2b D5)
# ---------------------------------------------------------------------------

#: Project.project_type as stored, in the order the Reports show the types. RESCO is
#: stored as 'OPEX'; the page reads its label from Project.PROJECT_TYPE_CHOICES.
TYPE_RESIDENTIAL, TYPE_RESCO, TYPE_CAPEX = 'Residential', 'OPEX', 'CAPEX'
REPORT_TYPES = (TYPE_RESIDENTIAL, TYPE_RESCO, TYPE_CAPEX)
TYPE_LABELS = dict(Project.PROJECT_TYPE_CHOICES)

#: The tender rows for sites with no Program (D5).
TENDER_RESIDENTIAL = 'Residential'
TENDER_CAPEX_STANDALONE = 'CAPEX (standalone)'
TENDER_RESCO_NO_PROGRAM = 'RESCO (no tender)'

#: ActivityLog.entity_type of a task event: its entity_id is the Task's pk, which is how
#: a task event finds its phase (RPT-B2b pre-flight 3).
TASK_ENTITY = 'Task'

#: The label "Who was active" gives rows with no actor (Zoho, system), as the dashboard does.
SYSTEM_NAME = 'System'


def tender_of(site):
    """(key, label) of the tender row a SiteInfo belongs to (D5): its Program, named by the
    Program's name; with no Program, one row per type."""
    if site.program_id is not None:
        return ('program', site.program_id), site.program_name
    if site.project_type == TYPE_RESIDENTIAL:
        return ('type', TYPE_RESIDENTIAL), TENDER_RESIDENTIAL
    if site.project_type == TYPE_CAPEX:
        return ('type', TYPE_CAPEX), TENDER_CAPEX_STANDALONE
    return ('type', site.project_type), TENDER_RESCO_NO_PROGRAM


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SiteInfo:
    id: int
    label: str                 # site_label()
    name: str                  # site_name()
    project_type: str          # stored value: 'OPEX' is shown as RESCO by the page
    program_id: Optional[int]
    program_label: Optional[str]
    stage: str                 # STAGE_EXECUTION / _DESIGN / _CANCELLED / _COMPLETED, from the status NOW
    program_name: Optional[str] = None   # the tender's label on a report (D5); defaulted, last, so B1's field order holds


@dataclass(frozen=True)
class BulkAction:
    actor_id: int
    actor_name: str
    action_code: str           # the ActivityLog code, or "subject_type:to_status"
    source: str                # SOURCE_LOG or SOURCE_LEDGER
    started_at: datetime
    ended_at: datetime
    site_ids: tuple

    @property
    def site_count(self):
        return len(self.site_ids)


@dataclass(frozen=True)
class UserActivity:
    profile_id: int
    name: str
    role: str
    actions: int               # bulk batch = 1
    site_ids: tuple            # sites of their non-bulk actions and attendance, by label
    bulk_only_site_count: int  # sites reached only through their bulk batches
    actions_without_site: int
    last_action_at: datetime
    # ((kind label, count), ...), most first then by label; the counts add up to `actions`.
    # Defaulted, and last, so the field order B1 shipped is unchanged.
    kinds: tuple = ()


@dataclass(frozen=True)
class RoleTotal:
    role: str
    users: int
    actions: int


@dataclass(frozen=True)
class ActiveUsers:
    rows: tuple                # UserActivity, most recently active first
    by_role: tuple             # RoleTotal, by role name
    users: int
    actions: int
    actions_without_site: int


@dataclass(frozen=True)
class SignedInNoAction:
    profile_id: int
    name: str
    role: str
    sign_ins: int
    last_signed_in_at: datetime


@dataclass(frozen=True)
class OpenTasksNoActivity:
    profile_id: int
    name: str
    role: str
    open_tasks: int            # as of now
    overdue_tasks: int         # as of now, card_overdue_q
    last_action_at: Optional[datetime]   # their latest action at any time, None if never


@dataclass(frozen=True)
class SiteActivity:
    site: SiteInfo
    actions: int
    user_names: tuple          # active users with a non-bulk row here, by name
    last_activity_at: datetime
    # RPT-B2b, counted in the same pass as `actions` (D2). Each is ((key, count), ...),
    # most first then by key. `people` names active users and SYSTEM_NAME for rows with
    # no actor; a deactivated user's rows are in `actions` but named nowhere (D11), so
    # `people` can add up to less than `actions`. `kinds` and `categories` add up to it.
    # `task_phases` keys are ProjectPhase.phase_order, for task events whose task exists.
    people: tuple = ()
    kinds: tuple = ()
    categories: tuple = ()
    task_phases: tuple = ()
    other_codes: tuple = ()    # ((code, n), ...) of rows whose category is Other; '' = blank code


@dataclass(frozen=True)
class SiteAttendance:
    """A live site's attendance in a period (RPT-B2b): shown apart, never site activity."""
    site: SiteInfo
    entries: int
    man_days: int              # headcount summed: each person in a crew is one man-day
    contractors: tuple         # vendor names, else the typed name, by name


@dataclass(frozen=True)
class RosterSite:
    """One live site AS OF NOW, with Gone quiet as the Site Dashboard computes it."""
    site: SiteInfo
    pm_name: Optional[str]
    quiet_days: int            # site_dashboard.quiet_days()
    latest: object             # site_dashboard.ActivityRow, or None when the site has none

    @property
    def gone_quiet(self):
        """The dashboard's Gone quiet: a non-Draft site QUIET_DAYS or more quiet."""
        return self.site.stage == STAGE_EXECUTION and self.quiet_days >= QUIET_DAYS


@dataclass(frozen=True)
class TenderRow:
    """One row of "By tender" (D5): sites in execution AS OF NOW against the period."""
    key: tuple
    label: str
    project_types: tuple       # stored types of its live sites, in REPORT_TYPES order
    in_execution: int          # live non-Draft sites, as of now
    drafts: int                # live Draft sites, as of now
    active: int                # of the in-execution sites, active in the period
    design_active: int         # Draft sites active in the period (never in `active`)
    gone_quiet: int            # as of now

    @property
    def active_pct(self):
        """Active % of the sites in execution; None (shown "—") when there are none."""
        return round(self.active / self.in_execution * 100) if self.in_execution else None


@dataclass(frozen=True)
class ActiveSites:
    rows: tuple                # SiteActivity, most actions first
    in_execution: int
    in_design: int
    bulk_only_site_ids: tuple  # touched only by bulk batches: NOT active, shown apart

    @property
    def total(self):
        return self.in_execution + self.in_design

    @property
    def bulk_only(self):
        return len(self.bulk_only_site_ids)


@dataclass(frozen=True)
class PeriodActivity:
    period: object             # report_periods.Period
    active_users: ActiveUsers
    signed_in_no_action: tuple
    open_tasks_no_activity: tuple
    active_sites: ActiveSites
    bulk_actions: tuple
    sites: dict                # {site id: SiteInfo} for every live site any row touched
    # RPT-B2b. SiteAttendance per live site with attendance in the period, by label, and
    # those of them with no ActivityLog row at all in the period ("attendance only").
    site_attendance: tuple = ()
    attendance_only: tuple = ()


@dataclass(frozen=True)
class ActivityReport:
    current: PeriodActivity
    previous: Optional[PeriodActivity]


@dataclass(frozen=True)
class Compared:
    """One figure for a period and its previous period (None when the period has none)."""
    current: object
    previous: object


# ---------------------------------------------------------------------------
# The fetch: ten queries for both periods
# ---------------------------------------------------------------------------

def _credited_sites():
    """The sites whose actions credit a user: every site that is not deleted and not a
    test site, in ANY status (CX-B2 P2: a report of what happened in a period keeps any
    site where it happened). Before CX-B2 this was dashboard_live_sites() plus Cancelled;
    once the live set dropped Completed sites, that union would have lost a Completed
    site's period activity, the completion itself included."""
    return Project.objects.filter(is_deleted=False, is_test=False)


def _credited_or_no_site_q(prefix=''):
    """Rows on a credited site, or on no site at all. A subquery, not a list of ids, so the
    statement does not grow with the number of sites."""
    return (Q(**{f'{prefix}project__isnull': True})
            | Q(**{f'{prefix}project__in': _credited_sites()}))


#: The Project columns _site_info() reads, for .only() alongside select_related('program').
SITE_INFO_FIELDS = ('id', 'site_code', 'project_id', 'site_name', 'customer_name',
                    'project_type', 'status', 'program__id', 'program__name',
                    'program__short_tender_code')


def _site_info(p):
    """The SiteInfo of a Project fetched with select_related('program'). One builder, so
    the activity fetch and site_roster() describe a site identically."""
    program = p.program
    return SiteInfo(
        id=p.pk, label=site_label(p), name=site_name(p), project_type=p.project_type,
        program_id=program.pk if program else None,
        program_label=(program.short_tender_code or program.name) if program else None,
        # Edge case 5: the status NOW decides, so a site activated between the two
        # periods is "in execution" in both. Its status on a past day is not stored.
        stage=(STAGE_CANCELLED if p.status == CANCELLED_STATUS
               else STAGE_COMPLETED if p.status == COMPLETED_STATUS
               else STAGE_DESIGN if p.status == DRAFT_STATUS else STAGE_EXECUTION),
        program_name=program.name if program else None)


def _fetch(lo, hi, lo_date, hi_date, today):
    """Every row both periods need, in ten queries. `lo`/`hi` bound the timestamps (already
    widened by BATCH_LOOKAROUND), `lo_date`/`hi_date` the attendance days."""
    # 1. Human activity rows, both periods plus the look-around. order_by() drops the
    #    model's newest-first ordering: the rows are sorted in Python for batching.
    #    entity_type rides along as a SIXTH column (RPT-B2a Q3): a blank-code row's kind is
    #    read from it, so labelling those rows costs no extra query. It is last so every
    #    r[0]..r[4] index _batches() and _merged() read is where it was.
    #    RPT-B2b adds a SEVENTH: a task event's phase_order (ruling 7), so "RESCO by phase"
    #    costs no extra query. A correlated subquery on the Task pk, inside a CASE so it is
    #    evaluated only for rows whose entity is a Task (entity_id means another model's pk
    #    on every other row). None when the task no longer exists.
    task_phase_order = (Task.objects.filter(pk=OuterRef('entity_id'))
                        .values('phase__phase_order')[:1])
    log_rows = list(ActivityLog.objects
                    .filter(human_activity_between(lo, hi))
                    .filter(_credited_or_no_site_q())
                    .annotate(task_phase_order=Case(
                        When(entity_type=TASK_ENTITY, then=Subquery(task_phase_order)),
                        default=Value(None), output_field=IntegerField()))
                    .order_by()
                    .values_list('pk', 'actor_id', 'action_code', 'timestamp', 'project_id',
                                 'entity_type', 'task_phase_order'))

    # 2. UNPAIRED ledger rows only (pre-flight ruling 3). A row is paired when the same
    #    actor wrote any ActivityLog row on the same site within PAIR_WINDOW. Two EXISTS in
    #    one statement because SQL's NULL = NULL is not true: a site-less ledger row pairs
    #    only with a site-less log row, tested with isnull instead of equality.
    window = ActivityLog.objects.filter(
        actor_id=OuterRef('actor_id'),
        timestamp__gte=OuterRef('occurred_at') - PAIR_WINDOW,
        timestamp__lte=OuterRef('occurred_at') + PAIR_WINDOW)
    ledger_rows = list(StatusTransition.objects
                       .filter(actor__isnull=False, occurred_at__gte=lo, occurred_at__lt=hi)
                       .filter(_credited_or_no_site_q())
                       .annotate(on_site=Exists(window.filter(project_id=OuterRef('project_id'))),
                                 off_site=Exists(window.filter(project__isnull=True)))
                       .filter(Q(project__isnull=False, on_site=False)
                               | Q(project__isnull=True, off_site=False))
                       .order_by()
                       .values_list('pk', 'actor_id', 'subject_type', 'to_status',
                                    'occurred_at', 'project_id'))

    # 3. Attendance entries by their IST `date` (edge case 4: a late entry counts on the
    #    day it is for, not the day it was typed), voided ones out, as summary_queryset().
    #    RPT-B2b adds the crew size and the contractor (the vendor's name through a LEFT
    #    JOIN, else the typed name) for "Sites with attendance only": same query, no new one.
    attendance_rows = list(ContractorAttendance.objects
                           .filter(is_voided=False, date__gte=lo_date, date__lte=hi_date,
                                   project__in=_credited_sites())
                           .order_by()
                           .values_list('recorded_by_id', 'project_id', 'date', 'recorded_at',
                                        'headcount', 'contractor__name',
                                        'unlisted_contractor_name'))

    # 4. Sign-ins, for "signed in, no action".
    login_rows = list(ActivityLog.objects
                      .filter(action_code=LOGIN_ACTION_CODE, actor__isnull=False,
                              timestamp__gte=lo, timestamp__lt=hi)
                      .order_by()
                      .values_list('actor_id', 'timestamp'))

    # 5. Open tasks per holder, AS OF NOW (D9): any type, not Done, human-owned, not N/A,
    #    on a site where the work is still open. Overdue inside the same grouped count, by
    #    the PM card's rule. CX-B2: dashboard_not_cancelled_sites(), not the live set, so
    #    an open task on a Completed site still counts for the person holding it (A5).
    task_rows = list(Task.objects
                     .filter(assigned_to__isnull=False, status__in=OPEN_STATUSES,
                             phase__project__in=dashboard_not_cancelled_sites())
                     .filter(human_owned_tasks_q() & applicable_tasks_q())
                     .values('assigned_to')
                     .annotate(open=Count('id'), overdue=Count('id', filter=card_overdue_q(today)))
                     .order_by()
                     .values_list('assigned_to', 'open', 'overdue'))

    # 6. Every person any row names, active on BOTH models (D11): one fetch, so a
    #    deactivated user simply has no profile here and drops out of every list.
    people = ({r[1] for r in log_rows} | {r[1] for r in ledger_rows}
              | {r[0] for r in attendance_rows} | {r[0] for r in login_rows}
              | {r[0] for r in task_rows}) - {None}
    profiles = {p.pk: p for p in UserProfile.objects
                .filter(pk__in=people, is_active=True, user__is_active=True)
                .select_related('user')}

    # 7. The credited sites any row touched (live ones and Cancelled ones), with what a row
    #    on a report shows. The rows were already limited to them, so this only labels them.
    site_ids = ({r[4] for r in log_rows} | {r[5] for r in ledger_rows}
                | {r[1] for r in attendance_rows}) - {None}
    sites = {p.pk: _site_info(p)
             for p in (_credited_sites().filter(pk__in=site_ids).select_related('program')
                       .only(*SITE_INFO_FIELDS))}

    # 8-10. Each open-task holder's latest action at any time, one grouped Max per source.
    #       All ledger rows, paired or not: a paired row's log twin is within 5 s of it.
    holders = [r[0] for r in task_rows if r[0] in profiles]
    last_ever = defaultdict(lambda: None)
    for source in (
        ActivityLog.objects.filter(actor_id__in=holders).filter(human_activity_q())
        .values('actor_id').annotate(m=Max('timestamp')).order_by().values_list('actor_id', 'm'),
        StatusTransition.objects.filter(actor_id__in=holders)
        .values('actor_id').annotate(m=Max('occurred_at')).order_by().values_list('actor_id', 'm'),
        ContractorAttendance.objects.filter(recorded_by_id__in=holders, is_voided=False)
        .values('recorded_by_id').annotate(m=Max('recorded_at')).order_by()
        .values_list('recorded_by_id', 'm'),
    ):
        for pk, moment in source:
            if last_ever[pk] is None or moment > last_ever[pk]:
                last_ever[pk] = moment

    return log_rows, ledger_rows, attendance_rows, login_rows, task_rows, profiles, sites, last_ever


# ---------------------------------------------------------------------------
# Bulk batches
# ---------------------------------------------------------------------------

def _batches(rows):
    """Split `rows` — (pk, actor_id, code, moment, site_id, ...) — into bulk batches.
    Only the first five columns are read; ActivityLog rows carry entity_type sixth.

    Returns [(actor_id, code, [row, ...]), ...]. Rows are grouped by (actor, code) and
    walked in time order; a gap above BULK_BATCH_GAP_SECONDS ends a run, and a run touching
    BULK_MIN_SITES or more distinct sites is a batch. Rows with no actor are never bulk:
    "one person" is the rule, and a system row has none.
    """
    groups = defaultdict(list)
    for row in rows:
        if row[1] is not None:
            groups[(row[1], row[2])].append(row)
    found = []
    for (actor, code), group in groups.items():
        group.sort(key=lambda r: (r[3], r[0]))
        run = [group[0]]
        for prev, cur in zip(group, group[1:]):
            if (cur[3] - prev[3]).total_seconds() <= BULK_BATCH_GAP_SECONDS:
                run.append(cur)
                continue
            found.append((actor, code, run))
            run = [cur]
        found.append((actor, code, run))
    return [(actor, code, run) for actor, code, run in found
            if len({r[4] for r in run} - {None}) >= BULK_MIN_SITES]


def _merged(log_batches, ledger_batches):
    """One bulk ACTION per screen use (B1 answer 1): batches by the same actor over the
    same set of sites starting within BULK_MERGE_SECONDS of each other are merged.
    design_bulk_allocate writes design_allocated AND design_qc_assigned for every site in
    the same POST; without this one use of the screen would read as two bulk actions.

    Returns [{'actor', 'codes', 'sources', 'members', 'first', 'last', 'site_ids'}], where
    `members` are the (source, pk) of every row in the merged batches. A merge never
    crosses sites: two screens used in the same second over different sites stay two.
    """
    batches = []
    for source, found in ((SOURCE_LOG, log_batches), (SOURCE_LEDGER, ledger_batches)):
        for actor, code, run in found:
            batches.append({'actor': actor, 'codes': [code], 'sources': [source],
                            'members': [(source, r[0]) for r in run], 'first': run[0][3],
                            'last': run[-1][3],
                            'site_ids': frozenset({r[4] for r in run} - {None})})
    # Same actor and same sites side by side, then by start, so a merge only ever compares
    # a batch with the group just before it.
    batches.sort(key=lambda b: (b['actor'], sorted(b['site_ids']), b['first']))
    merged = []
    for batch in batches:
        group = merged[-1] if merged else None
        if (group is not None and group['actor'] == batch['actor']
                and group['site_ids'] == batch['site_ids']
                and (batch['first'] - group['first']).total_seconds() < BULK_MERGE_SECONDS):
            for code in batch['codes']:
                if code not in group['codes']:
                    group['codes'].append(code)
            for source in batch['sources']:
                if source not in group['sources']:
                    group['sources'].append(source)
            group['members'].extend(batch['members'])
            group['last'] = max(group['last'], batch['last'])
            continue
        merged.append(batch)
    return merged


# ---------------------------------------------------------------------------
# One period from the fetched rows
# ---------------------------------------------------------------------------

def _period_activity(period, log_rows, ledger_rows, merged_batches,
                     attendance_rows, login_rows, task_rows, profiles, sites, last_ever):
    start, end = period.start_dt, period.end_dt

    def inside(moment):
        return start <= moment < end

    # Per actor: action count, sites, site-less actions, latest moment, and the count per
    # kind. The kind is counted HERE, beside the action itself (Q2: one counting path), so
    # a user's kinds can never disagree with their action count.
    actions = defaultdict(int)
    user_sites = defaultdict(set)
    no_site = defaultdict(int)
    latest = {}
    kinds = defaultdict(Counter)

    def act(actor, site_id, moment, kind):
        if actor is None:
            return
        actions[actor] += 1
        kinds[actor][kind] += 1
        if site_id is None:
            no_site[actor] += 1
        else:
            user_sites[actor].add(site_id)
        if actor not in latest or moment > latest[actor]:
            latest[actor] = moment

    bulk_pks = set()
    bulk = []
    bulk_sites_by_actor = defaultdict(set)
    # Every site a batch started in this period touched, whoever ran it: a deactivated
    # user's batch is in no list, but its sites are still not made active by it.
    batch_sites = set()
    for batch in merged_batches:
        bulk_pks.update(batch['members'])
        actor, first = batch['actor'], batch['first']
        # Edge case 3: a batch belongs to the period its FIRST row is in, wherever the
        # rest fall, so a batch over midnight is one action on the day it started.
        if not inside(first):
            continue
        run_sites = tuple(sorted(batch['site_ids'],
                                 key=lambda pk: (sites[pk].label if pk in sites else '', pk)))
        batch_sites.update(run_sites)
        if actor in profiles:
            bulk.append(BulkAction(actor_id=actor, actor_name=_person_name(profiles[actor]),
                                   action_code=' + '.join(sorted(batch['codes'])),
                                   source=' + '.join(sorted(batch['sources'])),
                                   started_at=first, ended_at=batch['last'],
                                   site_ids=run_sites))
            actions[actor] += 1
            kinds[actor][bulk_kind_label(batch['codes'])] += 1
            bulk_sites_by_actor[actor].update(run_sites)
            if actor not in latest or first > latest[actor]:
                latest[actor] = first

    # Non-bulk activity rows: actions for their actor, and activity for their site.
    site_actions = defaultdict(int)
    site_people = defaultdict(set)
    site_latest = {}
    # RPT-B2b: per site, counted beside site_actions (D2: one counting path).
    site_named = defaultdict(Counter)       # person name (or SYSTEM_NAME) -> rows
    site_kinds = defaultdict(Counter)
    site_categories = defaultdict(Counter)
    site_phases = defaultdict(Counter)      # task event phase_order -> rows
    site_other = defaultdict(Counter)       # codes landing in CATEGORY_OTHER -> rows
    # Every site with ANY ActivityLog row in the period, bulk included: what "attendance
    # only" must not have (pre-flight 5, approved).
    logged_sites = set()
    for pk, actor, code, moment, site_id, entity_type, phase_order in log_rows:
        if not inside(moment):
            continue
        if site_id is not None:
            logged_sites.add(site_id)
        if (SOURCE_LOG, pk) in bulk_pks:
            continue
        kind = action_kind_label(code, entity_type)
        act(actor if actor in profiles else None, site_id, moment, kind)
        # A Cancelled or Completed site credits the user (act() above) but is never an
        # active site.
        if site_id is not None and sites[site_id].stage not in CREDIT_ONLY_STAGES:
            site_actions[site_id] += 1
            if actor in profiles:
                site_people[site_id].add(actor)
                site_named[site_id][_person_name(profiles[actor])] += 1
            elif actor is None:
                site_named[site_id][SYSTEM_NAME] += 1
            site_kinds[site_id][kind] += 1
            category = action_category(code)
            site_categories[site_id][category] += 1
            if category == CATEGORY_OTHER:
                site_other[site_id][code] += 1
            if entity_type == TASK_ENTITY and phase_order is not None:
                site_phases[site_id][phase_order] += 1
            if site_id not in site_latest or moment > site_latest[site_id]:
                site_latest[site_id] = moment

    # Unpaired ledger rows: actions only. They never make a site active, because D6's
    # active site is the ActivityLog rule site_breakdown() applies.
    for pk, actor, code, moment, site_id in ledger_rows:
        if (SOURCE_LEDGER, pk) in bulk_pks or not inside(moment):
            continue
        act(actor if actor in profiles else None, site_id, moment, ledger_kind_label(code))

    # Attendance: an action for whoever recorded it, on its date, timed by recorded_at.
    # For the SITE it is counted apart (ruling 4), whoever recorded it: a crew was there
    # even if the recorder's account has since been closed. Cancelled and Completed sites
    # are left out.
    site_entries = defaultdict(int)
    site_man_days = defaultdict(int)
    site_contractors = defaultdict(set)
    for actor, site_id, day, recorded_at, headcount, vendor, typed in attendance_rows:
        if not period.start_date <= day <= period.end_date:
            continue
        if actor in profiles:
            act(actor, site_id, recorded_at, ATTENDANCE_KIND)
        if sites[site_id].stage not in CREDIT_ONLY_STAGES:
            site_entries[site_id] += 1
            site_man_days[site_id] += headcount
            if vendor or typed:
                site_contractors[site_id].add(vendor or typed)

    def by_label(ids):
        return tuple(sorted(ids, key=lambda pk: (sites[pk].label if pk in sites else '', pk)))

    rows = []
    for actor, n in actions.items():
        profile = profiles[actor]
        mine = user_sites[actor]
        rows.append(UserActivity(
            profile_id=actor, name=_person_name(profile), role=profile.role or '—', actions=n,
            site_ids=by_label(mine),
            bulk_only_site_count=len(bulk_sites_by_actor[actor] - mine),
            actions_without_site=no_site[actor], last_action_at=latest[actor],
            kinds=tuple(sorted(kinds[actor].items(), key=lambda kv: (-kv[1], kv[0])))))
    rows.sort(key=lambda r: (-r.last_action_at.timestamp(), r.name.lower()))
    roles = defaultdict(lambda: [0, 0])
    for r in rows:
        roles[r.role][0] += 1
        roles[r.role][1] += r.actions
    active_users = ActiveUsers(
        rows=tuple(rows),
        by_role=tuple(RoleTotal(role, u, a) for role, (u, a) in sorted(roles.items())),
        users=len(rows), actions=sum(r.actions for r in rows),
        actions_without_site=sum(r.actions_without_site for r in rows))

    sign_ins = defaultdict(list)
    for actor, moment in login_rows:
        if inside(moment) and actor in profiles and actor not in actions:
            sign_ins[actor].append(moment)
    signed_in = sorted(
        (SignedInNoAction(profile_id=a, name=_person_name(profiles[a]),
                          role=profiles[a].role or '—', sign_ins=len(ms),
                          last_signed_in_at=max(ms)) for a, ms in sign_ins.items()),
        key=lambda r: (r.name.lower(), r.profile_id))

    idle = sorted(
        (OpenTasksNoActivity(profile_id=holder, name=_person_name(profiles[holder]),
                             role=profiles[holder].role or '—', open_tasks=n_open,
                             overdue_tasks=n_overdue, last_action_at=last_ever[holder])
         for holder, n_open, n_overdue in task_rows
         if holder in profiles and holder not in actions),
        key=lambda r: (-r.overdue_tasks, -r.open_tasks, r.name.lower()))

    site_rows = sorted(
        (SiteActivity(site=sites[pk], actions=n,
                      user_names=tuple(sorted(_person_name(profiles[a]) for a in site_people[pk])),
                      last_activity_at=site_latest[pk],
                      people=_most_first(site_named[pk]), kinds=_most_first(site_kinds[pk]),
                      categories=_most_first(site_categories[pk]),
                      task_phases=_most_first(site_phases[pk]),
                      other_codes=_most_first(site_other[pk]))
         for pk, n in site_actions.items() if pk in sites),
        key=lambda r: (-r.actions, r.site.label))
    attendance = tuple(
        SiteAttendance(site=sites[pk], entries=n, man_days=site_man_days[pk],
                       contractors=tuple(sorted(site_contractors[pk], key=str.lower)))
        for pk, n in sorted(site_entries.items(), key=lambda kv: (sites[kv[0]].label, kv[0])))
    active_sites = ActiveSites(
        rows=tuple(site_rows),
        in_execution=sum(1 for r in site_rows if r.site.stage == STAGE_EXECUTION),
        in_design=sum(1 for r in site_rows if r.site.stage == STAGE_DESIGN),
        bulk_only_site_ids=by_label(
            {pk for pk in batch_sites - set(site_actions)
             if pk in sites and sites[pk].stage not in CREDIT_ONLY_STAGES}))

    bulk.sort(key=lambda b: (b.started_at, b.actor_name))
    return PeriodActivity(period=period, active_users=active_users,
                          signed_in_no_action=tuple(signed_in),
                          open_tasks_no_activity=tuple(idle), active_sites=active_sites,
                          bulk_actions=tuple(bulk), sites=sites,
                          site_attendance=attendance,
                          attendance_only=tuple(a for a in attendance
                                                if a.site.id not in logged_sites))


def _most_first(counter):
    """((key, count), ...) most first, then by key: the order every per-site count uses."""
    return tuple(sorted(counter.items(), key=lambda kv: (-kv[1], kv[0])))


# ---------------------------------------------------------------------------
# Public
# ---------------------------------------------------------------------------

def activity_report(period):
    """Everything above for `period` and `period.previous`, in ten queries."""
    windows = [period] + ([period.previous] if period.previous is not None else [])
    lo = min(p.start_dt for p in windows) - BATCH_LOOKAROUND
    hi = max(p.end_dt for p in windows) + BATCH_LOOKAROUND
    (log_rows, ledger_rows, attendance_rows, login_rows, task_rows, profiles, sites,
     last_ever) = _fetch(lo, hi, min(p.start_date for p in windows),
                         max(p.end_date for p in windows), timezone.localdate())

    log_batches = _batches(log_rows)
    # Ledger rows reshaped to the same (pk, actor, code, moment, site) form, the code
    # being what the row changed: a subject moving to a status.
    ledger = [(pk, actor, f'{subject}:{to_status}', moment, site)
              for pk, actor, subject, to_status, moment, site in ledger_rows]
    merged_batches = _merged(log_batches, _batches(ledger))

    def build(p):
        return _period_activity(p, log_rows, ledger, merged_batches,
                                attendance_rows, login_rows, task_rows, profiles, sites,
                                last_ever)

    return ActivityReport(current=build(period),
                          previous=build(period.previous) if period.previous else None)


def _compared(period, attr):
    report = activity_report(period)
    return Compared(current=getattr(report.current, attr),
                    previous=getattr(report.previous, attr) if report.previous else None)


def bulk_actions(period):
    """Compared(current, previous) tuples of BulkAction."""
    return _compared(period, 'bulk_actions')


def active_users(period):
    """Compared(current, previous) ActiveUsers."""
    return _compared(period, 'active_users')


def signed_in_no_action(period):
    """Compared(current, previous) tuples of SignedInNoAction."""
    return _compared(period, 'signed_in_no_action')


def open_tasks_no_activity(period):
    """Compared(current, previous) tuples of OpenTasksNoActivity (task counts as of now)."""
    return _compared(period, 'open_tasks_no_activity')


def active_sites(period):
    """Compared(current, previous) ActiveSites."""
    return _compared(period, 'active_sites')


#: How a profile with no role is shown, the same placeholder the activity rows use, so a
#: role-less account and a role-less active user land in the same "By role" row.
NO_ROLE = '—'


def accounts_by_role():
    """{role: active accounts} for every role that has one, in ONE query (RPT-B2a).

    Active is the D11 rule every report list uses: the profile AND the login are active
    (permissions._active_profiles() and _fetch()'s query 6 filter the same way). As of
    now: an account's past state is not stored. The "By role" table divides a period's
    active users by this, so the two must count the same people.
    """
    # Grouped in the database: one row per role, however many accounts there are.
    # order_by() drops UserProfile's default ordering, which would otherwise split groups.
    counts = defaultdict(int)
    for role, n in (UserProfile.objects.filter(is_active=True, user__is_active=True)
                    .values('role').annotate(n=Count('id')).order_by()
                    .values_list('role', 'n')):
        # Blank and NULL both read as NO_ROLE; summed, not overwritten, in case both occur.
        counts[role or NO_ROLE] += n
    return dict(counts)


# ---------------------------------------------------------------------------
# RPT-B2b — the live sites as of now, tenders, and activity by type
# ---------------------------------------------------------------------------

def site_roster(today=None):
    """Every live site AS OF NOW (permissions.dashboard_live_sites(): not deleted, not
    test, not Completed or Cancelled; Drafts included), by label, each with its PM and its Gone quiet
    figure computed exactly as the Site Dashboard computes it (D3). Two queries, whatever
    the number of sites: the sites, and site_dashboard.latest_activity_feeds(limit=1).

    The dashboard filters its feed by the viewer's money rule (_money_rows_q). Q() here is
    that rule's answer for every Reports reader: REPORTS_ROLES is a subset of both
    MONEY_PORTFOLIO_ROLES (every money row) and DASHBOARD_PORTFOLIO_ROLES (every live
    site), which tests_report_foundations pins, so a report's Gone quiet always equals
    the dashboard's for the person reading it. Gone quiet is never rebuilt for a past
    period (ruling 8): `today` is the real IST day unless a test passes one."""
    today = today or timezone.localdate()
    live = dashboard_live_sites()
    # Q(): every human row, as the dashboard shows a portfolio money role (see above).
    feeds = latest_activity_feeds(live.values('pk'), Q(), limit=1)
    roster = []
    for p in (live.select_related('program', 'assigned_pm__user')
              .only(*SITE_INFO_FIELDS, 'activated_at', 'created_at', 'assigned_pm__id',
                    'assigned_pm__user__first_name', 'assigned_pm__user__last_name',
                    'assigned_pm__user__username')):
        feed = feeds.get(p.pk)
        latest = feed[0] if feed else None
        roster.append(RosterSite(
            site=_site_info(p),
            pm_name=_person_name(p.assigned_pm) if p.assigned_pm_id else None,
            quiet_days=quiet_days(latest.at if latest else None, p.activated_at,
                                  p.created_at, today),
            latest=latest))
    roster.sort(key=lambda r: (r.site.label, r.site.id))
    return tuple(roster)


def tender_rows(activity, roster):
    """The "By tender" rows (D5) for one PeriodActivity: one per tender_of() group of the
    live sites in `roster`. Sites in execution, Drafts and Gone quiet are AS OF NOW; Active
    and Design active are the period's active sites, split by stage, never mixed (ruling
    6). Pure Python over the two results.

    Order (ruling 4): tenders with sites in execution by Active % ascending (idle first),
    then by label; tenders with none (in design, not idle) LAST, by label."""
    groups = {}

    def group(site):
        key, label = tender_of(site)
        return groups.setdefault(key, {'label': label, 'types': set(), 'exec': 0,
                                       'drafts': 0, 'active': 0, 'design': 0, 'quiet': 0})

    for r in roster:
        g = group(r.site)
        g['types'].add(r.site.project_type)
        if r.site.stage == STAGE_EXECUTION:
            g['exec'] += 1
        else:
            g['drafts'] += 1
        g['quiet'] += r.gone_quiet
    for s in activity.active_sites.rows:
        g = group(s.site)
        if s.site.stage == STAGE_EXECUTION:
            g['active'] += 1
        elif s.site.stage == STAGE_DESIGN:
            g['design'] += 1
    rows = [TenderRow(key=key, label=g['label'] or '',
                      project_types=tuple(t for t in REPORT_TYPES if t in g['types'])
                      + tuple(sorted(g['types'] - set(REPORT_TYPES))),
                      in_execution=g['exec'], drafts=g['drafts'], active=g['active'],
                      design_active=g['design'], gone_quiet=g['quiet'])
            for key, g in groups.items()]
    rows.sort(key=lambda r: (r.in_execution == 0,
                             r.active_pct if r.active_pct is not None else 0,
                             r.label.lower(), r.key))
    return tuple(rows)


def tenders_with_active_site(rows):
    """(x, y) for the "Tenders with an active site" tile (ruling 4): y = tenders with at
    least one site in execution (Residential and CAPEX rows included), x = those of them
    with an execution site active in the period."""
    counted = [r for r in rows if r.in_execution]
    return sum(1 for r in counted if r.active), len(counted)


#: The row for a RESCO task event whose phase_order the template does not have: last.
OTHER_PHASE = 'Other phase'


def resco_phases():
    """((sort_order, label), ...) of the ACTIVE RESCO task template, in template order:
    the rows of "RESCO by phase" (ruling 7). One query. TaskTemplatePhase.sort_order is
    what becomes ProjectPhase.phase_order on a site, so a task event's phase_order finds
    its label here. The lowest-pk active template, should two ever be active at once."""
    active = (TaskTemplate.objects.filter(project_type=TYPE_RESCO, status=TaskTemplate.ACTIVE)
              .order_by('pk').values('pk')[:1])
    return tuple(TaskTemplatePhase.objects.filter(template_id=Subquery(active))
                 .order_by('sort_order').values_list('sort_order', 'label'))


@dataclass(frozen=True)
class ActivityByType:
    """'Site activities by type' for one PeriodActivity. Every figure is summed from the
    per-site counts of active_sites.rows, so `totals` equals that period's site actions
    and each type's categories add up to its total (D2)."""
    totals: dict               # {stored type: actions}, every REPORT_TYPES key present
    categories: tuple          # ((category, {type: n}), ...) in CATEGORY_ORDER
    top_kinds: tuple           # ((kind, stored type, n), ...), most first
    attendance_entries: dict   # {stored type: entries}, shown apart, never in `totals`
    phases: tuple              # ((label, sites with activity, task events), ...) RESCO only
    other_codes: tuple = ()    # ((code, n), ...) behind the Other row, listed on the page (ruling 3)


def activity_by_type(activity, phases):
    """ActivityByType for `activity` (a PeriodActivity) and `phases` (resco_phases()).
    Pure Python: every count was made in activity_report's single pass."""
    totals = dict.fromkeys(REPORT_TYPES, 0)
    by_category = {name: dict.fromkeys(REPORT_TYPES, 0) for name in CATEGORY_ORDER}
    kinds = Counter()
    other = Counter()
    phase_sites, phase_events = Counter(), Counter()
    for row in activity.active_sites.rows:
        site_type = row.site.project_type
        other.update(dict(row.other_codes))
        totals[site_type] = totals.get(site_type, 0) + row.actions
        for name, n in row.categories:
            by_category[name][site_type] = by_category[name].get(site_type, 0) + n
        for kind, n in row.kinds:
            kinds[(kind, site_type)] += n
        if site_type == TYPE_RESCO:
            for order, n in row.task_phases:
                phase_sites[order] += 1
                phase_events[order] += n
    entries = dict.fromkeys(REPORT_TYPES, 0)
    for a in activity.site_attendance:
        entries[a.site.project_type] = entries.get(a.site.project_type, 0) + a.entries
    known = {order for order, _ in phases}
    phase_rows = [(label, phase_sites[order], phase_events[order]) for order, label in phases]
    # A phase_order the template does not have (a site whose phases were changed by
    # hand): one row, last, so its events are not lost from the table.
    stray = [o for o in phase_events if o not in known]
    if stray:
        phase_rows.append((OTHER_PHASE, sum(phase_sites[o] for o in stray),
                           sum(phase_events[o] for o in stray)))
    return ActivityByType(
        totals=totals,
        categories=tuple(by_category.items()),
        top_kinds=tuple((kind, t, n) for (kind, t), n in
                        sorted(kinds.items(), key=lambda kv: (-kv[1], kv[0]))),
        attendance_entries=entries,
        phases=tuple(phase_rows),
        other_codes=_most_first(other))
