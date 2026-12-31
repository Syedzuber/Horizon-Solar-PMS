"""
Central authorization helpers for project-scoped access.

There are TWO project-scoped questions, and they have two different answers:

    user_can_view_project(user, project)    — may this user SEE this project?
    user_can_manage_project(user, project)  — may this user ACT on this project?

`user_can_manage_project()` is the SINGLE canonical place PM-level management
authority is decided. Do NOT compare `Project.assigned_pm` (or, in a future
change, coordinators) or role strings directly anywhere else in the codebase —
call this function instead. Keeping one comparison path prevents new code from
copying whichever nearby pattern happens to be wrong for its context.

`user_can_view_project()` is the corresponding single home for VISIBILITY, and it
is the ONE function in the codebase that is allowed to branch on role strings for
a project-scoped decision. It exists because visibility genuinely is role-shaped:
several roles are portfolio-wide by remit and are not scoped to individual
projects anywhere in the product. Read the "do not compare role strings" rule
above as: do not compare them AT A CALL SITE — route the comparison through here
instead, so there is still exactly one place to change.
"""

# The ONLY import in this module, and deliberately so. `Q` is the ORM query API, not a
# model — importing it keeps the "no model imports" property that has kept this module
# free of circular imports across every phase (every relationship below is still reached
# by reverse relation). It is needed by manageable_projects_q(), which gives list views
# the same canonical ownership rule the per-object helpers already have.
from django.db.models import Q

# Roles whose remit is the whole portfolio by definition — they are never scoped to
# individual projects at any surface in the product, and their dashboards already
# query every active project with no per-user term (dashboard_finance, dashboard_scm,
# dashboard_ceo, admin_project_list). Membership here means "sees everything".
# Sales & BD is deliberately NOT in this set — see user_can_view_project().
PORTFOLIO_VIEW_ROLES = frozenset({'CEO', 'Finance', 'SCM', 'Admin'})


def user_can_manage_project(user, project):
    """
    Return True if `user` has PM-level management authority on `project`.

    Authority is the UNCONDITIONAL OR of two additive sources:
        assigned PM  OR  a Project Coordinator on this project.

    This is the one canonical comparison path — every PM-ownership check routes
    through here, so adding coordinator support here gives every call site correct
    behaviour with no further edits.

    INVARIANT (additive-only): the assigned-PM check is evaluated FIRST and never
    gated on whether coordinators exist. Assigning a coordinator can only ever add
    a manager — it can never remove the PM's authority. Do not restructure this as
    "if coordinators: check coordinators else check PM" — that would silently lock
    the PM out. The OR is unconditional and lives here, not at any call site.

    `Project.assigned_pm` and `coordinators` are both to `UserProfile`, so we
    compare against `user.profile`. `getattr` guards a user with no profile
    (e.g. a superuser created via `createsuperuser`). A null `assigned_pm`
    compares False, matching the old `is not None` guards.
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    if project.assigned_pm == profile:          # PM authority — always checked, never gated
        return True
    return project.coordinators.filter(pk=profile.pk).exists()  # additive coordinator authority


def manageable_projects_q(profile, prefix=''):
    """Return the Q() selecting the projects `profile` manages — the QUERYSET form of
    user_can_manage_project().

    `prefix` is the ORM path from the model being filtered to Project, including its
    trailing '__'. Filtering Project itself takes the default ''; filtering Task takes
    'phase__project__'.

    WHY THIS EXISTS. user_can_manage_project() answers the question for ONE project in
    hand, and a list view cannot use it without loading the whole portfolio and filtering
    in Python. So the rule was being hand-written as `Q(assigned_pm=...) |
    Q(coordinators=...)` at each list surface instead — exactly the duplication the
    module docstring's "do not compare assigned_pm anywhere else" rule exists to prevent.
    This gives the list surfaces the canonical path the object surfaces already have.

    INVARIANT: this must select precisely the projects user_can_manage_project() returns
    True for — assigned PM OR coordinator, unconditionally OR'd, additive-only. If one of
    the pair changes, change the other in the same edit. They are two encodings of one
    rule, and the same additive-only warning applies here: do not restructure this as
    "coordinators if any, else PM".

    CALLERS MUST .distinct(). The coordinators leg traverses an M2M, so the join can
    duplicate rows.
    """
    return (Q(**{f'{prefix}assigned_pm': profile})
            | Q(**{f'{prefix}coordinators': profile}))


def managed_project_ids_by_profile():
    """Return {profile pk: set of project pks} for every ACTIVE profile that manages at
    least one project — the BULK form of manageable_projects_q(), in two queries
    whatever the number of users. A profile that manages nothing is absent.

    ACTIVE means UserProfile.is_active AND User.is_active, the same pair every
    notification recipient query uses. An inactive coordinator is therefore never here,
    which is what project_managers() means by "active coordinator"; an inactive PM is
    not here either, because they are not anybody's recipient.

    WHY THIS EXISTS. manageable_projects_q() takes one profile, so resolving every
    manager's projects through it costs one query per manager. A daily report that
    covers the whole company (task_report.py) must not grow with the user count.

    No project filter is applied: like manageable_projects_q(), this is ownership only.
    A caller narrows by project state (deleted, activated, status, is_test) itself.

    INVARIANT: for every active profile, the set here equals the pks of
    Project.objects.filter(manageable_projects_q(profile)). It reads the same two
    relations (assigned_pm, coordinators) as that Q; if one changes, change the other in
    the same edit. tests_morning_task_report.ManagedProjectIdsTests pins the two equal.
    """
    # Imported at call time, not at the top: this module keeps its single `Q` import so
    # it never imports models (see the note at the top), which is what keeps it free of
    # circular imports. Same precedent as reserved_task_names().
    from .models import Project

    managed = {}
    # The assigned-PM leg: one row per project with an active PM.
    for profile_pk, project_pk in (
        Project.objects
        .filter(assigned_pm__is_active=True, assigned_pm__user__is_active=True)
        .values_list('assigned_pm_id', 'pk')
    ):
        managed.setdefault(profile_pk, set()).add(project_pk)
    # The coordinator leg, read from the M2M's join table so it is one query and one
    # row per (coordinator, project) pair, with no fan-out to de-duplicate.
    for profile_pk, project_pk in (
        Project.coordinators.through.objects
        .filter(userprofile__is_active=True, userprofile__user__is_active=True)
        .values_list('userprofile_id', 'project_id')
    ):
        managed.setdefault(profile_pk, set()).add(project_pk)
    return managed


def user_can_view_project(user, project):
    """
    Return True if `user` may SEE `project`. This is visibility only — it confers no
    authority to change anything. For that, call user_can_manage_project().

    Two shapes of answer, because visibility genuinely is role-shaped:

      PORTFOLIO-WIDE (True for every project)
        CEO / Finance / SCM / Admin  — portfolio-wide by remit (PORTFOLIO_VIEW_ROLES)
        System Admin                 — its own branch, see below
        Design Head                  — portfolio-wide by remit (see the flag note below)
        Sales & BD                   — its own branch, see below

      ASSIGNMENT-BASED (True only where the user has a relationship)
        PM                  — assigned PM (or coordinator) on this project
        Project Coordinator — coordinator (or assigned PM) on this project
        Site Engineer       — holds a task on this project
        Design              — is assigned_design, or holds a task on this project

      THE SITE'S QA/QC ENGINEER (closeout step 3, CL-9 / CL-D; any role in
      QAQC_ENGINEER_ROLES since closeout spec v2.4) sees the site from the assignment,
      asked after the role branches so it adds to them and never replaces one.

      THE O&M HEAD (OM-R-B1, RR-4: UserProfile.is_om on a PM or Project Coordinator)
      sees Residential O&M sites (om_residential_candidate: Completed, CX-B3) the same way.

    THE VIEW-ONLY GRANTS (QA/QC, and since OM-R-B1 O&M) ARE THE ROUTES THAT ARE VIEW AND
    NOTHING ELSE. Every other route
    here is also a working relationship with the site, and the role-match gates (task
    status, due dates, checklist answers, GRN) were written on that assumption. The
    QA/QC engineer may see the site and sign off its work, and since CL-A v2.5 may hold
    and work its non-Site-Engineer tasks — those tasks only, never the site's work. So
    those gates also ask user_works_on_site(), which is this function minus that one
    grant (and False for the engineer whatever they hold), or user_works_on_task() where
    the gate is about one task. See user_works_on_site() for why that split keeps
    every existing user exactly where they were.

    Every assignment-based branch is a strict SUPERSET of user_can_manage_project():
    anyone who can manage a project can necessarily see it. That is why each branch
    starts from `can_manage` rather than re-deriving ownership — the assigned-PM and
    coordinator comparison stays in exactly one place, and a user who ends up as
    `assigned_pm` despite not holding the PM role (reachable via the Zoho webhook,
    which matches on email with no role filter) can still see their own project.

    The Site Engineer and Design branches mirror those roles' dashboard querysets
    exactly — `phases__tasks__assigned_to` for SE, and `assigned_design` OR the same
    task relation for Design — so this function agrees with what each dashboard
    already shows them, rather than inventing a second, narrower scoping rule.

    Roles with no branch of their own (today: a blank role) fall through to management
    authority alone: visible only where the user is assigned PM or coordinator. This is
    the conservative default — a role is portfolio-wide only by being listed explicitly,
    never by omission.

    Returns False rather than raising for a null `project` or a user with no
    UserProfile (e.g. a superuser created via `createsuperuser`), matching
    user_can_manage_project()'s guard style.
    """
    return _project_visibility(user, project, view_grants=True)


def user_works_on_site(user, project):
    """
    Return True if `user` has a WORKING relationship with `project`: every route
    user_can_view_project() admits except the view-only grants — the site's QA/QC
    assignment and, since OM-R-B1, the O&M head's grant on candidate sites (CL-G).

    Concretely: PM-level authority, holding a task on the project, or a role whose
    remit reaches the project's tasks without holding one (the portfolio roles, the
    Design Head, BD, and Design via `assigned_design`).

    WHY "VIEW MINUS QA/QC" AND NOT "MANAGES OR HOLDS A TASK". The narrower rule is right
    for a Site Engineer and wrong for everyone else: Residential SCM tasks are created
    unassigned (ACCESS_ISOLATION_AUDIT.md D.2) and SCM moves them by role match alone,
    as Finance, BD and the Design Head do on tasks they do not hold. Requiring a held
    task would lock all of them out of work they do today. Subtracting the one new grant
    instead is identical to today BY CONSTRUCTION: before closeout step 3 this function
    and user_can_view_project() were the same function, and every gate that now asks
    this one sat behind that one already. For a Site Engineer it reduces to exactly
    "manages the project or holds a task on it" — an SE could only ever see a site by
    holding a task (tests_qaqc_assignment.WorksOnSiteEquivalenceTests pins both).

    THE SITE'S QA/QC ENGINEER NEVER WORKS ON THE SITE (CL-A v2.5), whatever tasks they
    hold there: their working rights are per task, through user_works_on_task(). See the
    Site Engineer branch of _project_visibility() for where that is enforced.

    READ BY the role-match gates and nothing else: confirm_grn and the GRN-form flag,
    the `user_task_role` flag that draws the row controls, and — through
    user_works_on_task() — task_status_update, task_set_due_date and
    _user_can_complete_checklist_item. Each requires it IN ADDITION to its own role match; it never admits anyone
    the role match refuses.
    """
    return _project_visibility(user, project, view_grants=False)


def user_works_on_task(user, task, project):
    """
    Return True if `user` has a working relationship with `task` on `project`:
    user_works_on_site(), or being the task's assignee.

    CL-A v2.5: the site's QA/QC engineer may hold its tasks of any role but Site
    Engineer, and works ONLY those. The assignee term admits them to their own task and
    to nothing else on the site; user_works_on_site() stays False for them. For everyone
    else the assignee term adds nothing: each gate that asks this has already asked
    user_can_view_project(), and the only viewers who do not work on a site are its QA/QC
    engineer and the O&M head on a candidate site (OM-R-B1), whose assignee term admits
    them to a task they hold there and nothing else.

    Read by the per-task role-match gates — task_status_update, task_set_due_date and
    _user_can_complete_checklist_item — each IN ADDITION to its own role match.
    The assignee comparison is a column read, so it adds no query.
    """
    profile = getattr(user, 'profile', None)
    if (profile is not None and task.assigned_to_id is not None
            and task.assigned_to_id == profile.pk):
        return True
    return user_works_on_site(user, project)


def _project_visibility(user, project, view_grants):
    """The body of user_can_view_project() and user_works_on_site(): one copy of the
    role branches, with the view-only grants (QA/QC and O&M) switched by `view_grants`.
    Kept as one function so the two answers cannot drift apart branch by branch."""
    if project is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False

    role = profile.role

    # Management authority always implies visibility. Computed once here and reused by
    # every assignment-based branch below, so ownership is never re-derived locally.
    can_manage = user_can_manage_project(user, project)
    if can_manage:
        return True

    # Design Head is currently the boolean UserProfile.is_design_head, not a role
    # string; Phase 2 promotes it to a role. Accept BOTH forms so that promotion needs
    # no second edit here. Checked independently of `role` because the flag is
    # deliberately role-independent (see UserProfile.is_design_head).
    if getattr(profile, 'is_design_head', False) or role == 'Design Head':
        return True

    if role in PORTFOLIO_VIEW_ROLES:
        return True

    # System Admin — unrestricted, exactly as Admin is. `docs/execution-model.md` §2 D-4:
    # "Admin and System Admin are unrestricted."
    #
    # THIS BRANCH IS LOAD-BEARING AND MUST STAY ABOVE THE FALL-THROUGH. Before the 0.2
    # lockdown this function had no System Admin branch and returned False for them on
    # every project they did not personally manage — they reached projects only because
    # the endpoints' PM-only guard (`role == 'PM' and not user_can_manage_project(...)`)
    # never named them. The lockdown removes that guard, so without this line System
    # Admin loses the entire product in the same edit.
    #
    # Kept as its own branch rather than added to PORTFOLIO_VIEW_ROLES on purpose, for the
    # same reason the BD branch below is separate. That set is documented as roles whose
    # DASHBOARDS already query every active project with no per-user term (dashboard_ceo,
    # dashboard_finance, dashboard_scm, admin_project_list). System Admin is not one of
    # those — it is unrestricted because D-4 says the administrative roles are, which is a
    # different reason for the same answer. Same outcome, isolated branch, and the set's
    # own comment stays true.
    #
    # DELIBERATELY DOES NOT WIDEN BOQ. user_can_view_project_boq() does not call this
    # function; it branches on its own BOQ_PORTFOLIO_READ_ROLES frozenset, which does not
    # list System Admin. That separation is exactly what the frozenset exists for (see its
    # comment), so this grants project visibility and no BOQ read.
    if role == 'System Admin':
        return True

    # Sales & BD — portfolio-wide PAGE read, unchanged by BD-1 (ruling BD2, 9 Dec 2026):
    # a BD may still open any project page, tender sites included.
    #
    # What BD-1 changed is the BD HOME LIST only (ruling BD1, 9 Dec 2026): dashboard_bd
    # no longer renders the whole portfolio but sites_visible_on_bd_dashboard() — the
    # Residential sites where the user is the site BD or holds a task. Page access and
    # the home list are separate questions with separate answers; do not derive this
    # branch from that helper.
    #
    # Kept as its own branch rather than folded into PORTFOLIO_VIEW_ROLES on purpose.
    # CEO/Finance/SCM/Admin are portfolio-wide because their roles are portfolio-wide
    # by definition, and their dashboards list the whole portfolio. BD's dashboard no
    # longer does, so if BD's page scope is ever narrowed too, the branch to change is
    # already isolated and this comment says why it is separate.
    if role == 'BD':
        return True

    if role == 'Site Engineer':
        # Mirrors dashboard_site_engineer's scoping: any task on this project assigned
        # to this user. Reverse relations only — keeps this module import-free.
        if project.phases.filter(tasks__assigned_to=profile).exists():
            # CL-A v2.5: the site's QA/QC engineer works only the tasks they hold, never
            # the site, so for user_works_on_site() holding a task here is not a working
            # relationship. Only this branch can turn a held task into site-wide work: the
            # PM and Coordinator branches are management only, and Design is not a QA/QC
            # role. Reachable by an engineer given a task through the Django admin (no role
            # rule, G88) or changed to Site Engineer while holding one. View is unaffected
            # (`view_grants` True). One query, paid only by a task-holding SE asking a work
            # gate; site_qaqc_engineer_id() answers a non-OPEX site with none.
            if view_grants or site_qaqc_engineer_id(project) != profile.pk:
                return True

    if role == 'Design':
        # Mirrors dashboard_design's union: the assigned_design FK, OR a task on this
        # project assigned to this user (a designer given work by the Design lead).
        if project.assigned_design_id == profile.pk:
            return True
        return project.phases.filter(tasks__assigned_to=profile).exists()

    # THE VIEW-ONLY GRANTS (OM-R-B1 generalised the one QA/QC grant into this branch).
    # Each admits a person to SEE a site from something other than a working relationship,
    # and user_works_on_site() passes False here, so no work gate ever opens on any of them
    # (CL-G). Asked after the role branches, so a Site Engineer holding a task and a manager
    # pay no extra query.
    if view_grants:
        # The site's QA/QC engineer sees it without holding a task or managing it (CL-D:
        # authority from the assignment), whichever of QAQC_ENGINEER_ROLES they hold
        # (CL-I). user_is_site_qaqc() answers any other role without a query.
        if user_is_site_qaqc(user, project):
            return True
        # The O&M head (is_om, RR-4) sees Residential O&M sites — Completed (CX-B3), with
        # or without a handover on record — and no other site. Everyone without the flag
        # pays a column read here and nothing more; the O&M site check asks no query.
        if user_has_om_view_grant(user, project):
            return True

    # Every other role here (PM and Project Coordinator off their own sites, a blank role,
    # any future unlisted role): management authority only — False, since can_manage was
    # asked first.
    return can_manage


# Roles with portfolio-wide BOQ READ. Deliberately NOT PORTFOLIO_VIEW_ROLES: that set
# contains Finance, which has no BOQ surface anywhere in the product, and BD is separately
# portfolio-wide for visibility but likewise has no BOQ access. BOQ read is its own set so
# that widening project VISIBILITY never silently widens BOQ access as a side effect.
# Design Head is handled as its own branch below, not listed here, because it is currently
# a boolean flag rather than a role string (see user_can_view_project_boq).
BOQ_PORTFOLIO_READ_ROLES = frozenset({'SCM', 'Admin', 'CEO'})


def _user_holds_task_on_project(profile, project):
    """
    Return True if `profile` is assigned any task on `project`.

    Used by the BOQ READ gate only. The BOQ WRITE gate is W-narrow and deliberately does
    NOT call this — holding a task lets a designer read a BOQ, not author it. Do not
    "restore symmetry" by adding it back to user_can_edit_project_boq(); see the WRITE
    RULE note there. The relation traversal mirrors the one already used by
    user_can_view_project()'s Design branch — reverse relations only, keeping this
    module import-free.
    """
    return project.phases.filter(tasks__assigned_to=profile).exists()


def user_can_view_project_boq(user, project):
    """
    Return True if `user` may READ `project`'s BOQ. Read only — confers no authority to
    change it. For that, call user_can_edit_project_boq().

    Access is the OR of five additive sources:

        PM / coordinator     — user_can_manage_project(), the one canonical path
        SCM / Admin / CEO    — portfolio-wide by remit (BOQ_PORTFOLIO_READ_ROLES)
        Design Head          — portfolio-wide read, no write (see below)
        Design Head's deputy — portfolio-wide read, no write (Part 6.5b, closes G4)
        Design QC            — portfolio-wide read, no write (Part 9, closes G4 again)
        Design               — assigned_design on this project, OR holds a task on it

    The Design branch is the SAME union as user_can_view_project()'s Design branch
    (permissions.py:143-148): a designer sees the BOQ of a project they own via
    `assigned_design`, or one they were given task work on by the Design lead. It is
    expressed here through _user_holds_task_on_project() rather than duplicated inline, so
    the two helpers in this pair cannot drift apart from each other.

    Design Head accepts BOTH `is_design_head` and the role string 'Design Head'. The
    string branch is kept even though Part 6.5b removed 'Design Head' from ROLE_CHOICES
    (see the note there) — it is harmless, and a future phase may reintroduce the role
    deliberately. Design Head gets portfolio-wide READ and no write — it is deliberately
    absent from user_can_edit_project_boq().

    THE DEPUTY BRANCH CLOSES FINDING G4, and it is the reason this function was modified
    at all after three parts of being off-limits. A named deputy could open a QC screen
    (user_can_view_design admits them) and, from Part 6, a procurement group screen whose
    aggregated BOQ they could read — then got a 403 from the per-site BOQ link on that
    very page. A QC reviewer who cannot see the BOQ is reviewing half a package, and an
    aggregate you may read over sites you may not is worse than either.

    It had to go HERE and could not be an AND at the caller, the way the Part 6 group
    lock was: the lock only ever NARROWS, and a caller can narrow a True. Admitting a
    deputy WIDENS, and no caller can widen a gate that has already returned False.

    Deputy resolution is user_is_design_head_deputy() — the Part 4 helper, not a second
    copy of the `deputy_for` query. Its rule (the naming profile must still be a Head)
    therefore applies here too: clear a Head's flag and their deputy loses BOQ read in
    the same instant they lose everything else.

    PART 9 ADDS DESIGN QC, AND IT IS G4 ALL OVER AGAIN. The QC gate reviews the BOQ — two
    of the sixteen error categories are `boq_quantity` and `boq_specification`, so a
    reviewer who cannot open the BOQ cannot record the failure the system asks them for.
    Reported from live use: Design QC reached the QC screen, and the "View BOQ" button on
    that very screen returned 403.

    It has to go HERE for the same reason the deputy branch did: this WIDENS, and no
    caller can widen a gate that has already returned False. A Design QC reviewer is a
    plain `role='Design'` user who is by construction NOT the site's `assigned_design` —
    the assigned designer is the one person forbidden from reviewing it — so the Design
    branch below refuses them every time.

    Kept as its own branch rather than folded into the deputy line above, so "is the
    Head", "acts for the Head" and "is the other gate" stay tellable apart here exactly as
    they do in the Part 9 helpers.

    READ ONLY, DELIBERATELY. user_can_edit_project_boq() is NOT modified and admits
    neither a deputy nor Design QC. A reviewer reads a BOQ; they do not author one.
    W-narrow stands.

    Returns False rather than raising for a null `project` or a user with no UserProfile,
    matching user_can_manage_project()'s guard style.
    """
    if project is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False

    # Management authority always implies BOQ read. Routed through the canonical path —
    # assigned_pm / coordinators are never re-compared here.
    if user_can_manage_project(user, project):
        return True

    if profile.role in BOQ_PORTFOLIO_READ_ROLES:
        return True

    if getattr(profile, 'is_design_head', False) or profile.role == 'Design Head':
        return True

    # Part 6.5b — the Head's named deputy, on the same terms as the Head: read, never
    # write. Kept as its own branch rather than folded into the line above so that "is
    # the Head" and "may act for the Head" stay tellable apart here, exactly as
    # user_is_design_head() and user_has_design_head_authority() keep them apart.
    if user_is_design_head_deputy(user):
        return True

    # Part 9 — the FIRST review gate, on the same terms again: read, never write. Two of
    # the error categories a QC reviewer must choose between are about the BOQ, so this
    # is the difference between reviewing a package and guessing at one.
    if user_is_design_qc(user):
        return True

    # Session B.1 — the reviewer NAMED on this site, flag or no flag. Same reason as the
    # branch above and scoped one site narrower: two of the sixteen error categories are
    # about the BOQ, so an assigned reviewer who cannot open it cannot record the failure
    # the system asks them for. The Design branch below refuses them by construction — a
    # reviewer is never the site's own `assigned_design` — so without this the person the
    # Head just handed the site to is the one person who cannot read its BOQ.
    if user_is_assigned_qc_reviewer(user, project):
        return True

    if profile.role == 'Design':
        if project.assigned_design_id == profile.pk:
            return True
        return _user_holds_task_on_project(profile, project)

    return False


def boq_readable_projects_q(user, prefix=''):
    """The QUERYSET form of user_can_view_project_boq(): a Q() selecting the projects whose
    BOQ `user` may read. B-5a (Zuber Q-B, 23 Nov 2026).

    WHY THIS EXISTS. A design BOQ group screen must know, for every site in the group,
    whether the user can open it, and the per-object predicate costs several queries per
    site for a plain designer. This answers the same question for a whole queryset in one.

    INVARIANT: this must select precisely the projects user_can_view_project_boq() returns
    True for, branch for branch. tests_design_boq_groups pins the two equal for every user
    and site in its fixture; if one changes, change the other in the same edit.

    `prefix` is the ORM path to Project, with its trailing '__' (as manageable_projects_q).
    CALLERS MUST .distinct(): the coordinators and task legs traverse to-many relations.
    Returns Q() — every project — for the portfolio-wide readers.
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return Q(**{f'{prefix}pk__in': []})
    # Portfolio-wide readers, in the same order as the predicate: SCM/Admin/CEO by remit,
    # the Design Head (flag or legacy role string), his deputy, and Design QC.
    if (profile.role in BOQ_PORTFOLIO_READ_ROLES
            or getattr(profile, 'is_design_head', False) or profile.role == 'Design Head'
            or user_is_design_head_deputy(user)
            or user_is_design_qc(user)):
        return Q()
    # Per-site readers: the PM or a coordinator (the canonical manage Q), and the gate-1
    # reviewer named on the site's design assignment — any role, as in the predicate.
    q = (manageable_projects_q(profile, prefix)
         | Q(**{f'{prefix}design_assignment__qc_assigned_to': profile}))
    # The Design branch: the site's designer, or a designer holding a task on it.
    if profile.role == 'Design':
        q |= (Q(**{f'{prefix}assigned_design': profile})
              | Q(**{f'{prefix}phases__tasks__assigned_to': profile}))
    return q


def boq_readable_project_ids(user, projects, readable_q=None):
    """The pks among `projects` (a Project queryset) whose BOQ `user` may read — the
    batched user_can_view_project_boq(). One query whatever the number of sites.

    `readable_q` is boq_readable_projects_q(user), precomputed by a caller that asks more
    than once in a request (building it can cost the deputy lookup). Compared with `is
    None`, not truthiness: an empty Q() — every project — is falsy.
    """
    if readable_q is None:
        readable_q = boq_readable_projects_q(user)
    return set(projects.filter(readable_q).values_list('pk', flat=True).distinct())


def user_can_edit_project_boq(user, project):
    """
    Return True if `user` may WRITE `project`'s BOQ — quantities, make preference, ad-hoc
    rows, submission, and the auto-create-and-seed that boq_detail performs on GET.

    BOQ authorship belongs to the Design role and to nobody else:

        Design AND (assigned_design on this project OR holds a task on it)

    Everyone else is excluded ON PURPOSE, and each for its own reason:

      * PM / coordinator — they do not author BOQs. Their lever is boq_request_revision(),
        which is gated separately on user_can_manage_project().
      * SCM — SCM writes `ordered_quantity` and acknowledges, but that path stays role-gated
        (SCM is portfolio-wide by remit) and does not route through here. Adding a project
        relationship requirement to SCM would break acknowledgement system-wide.
      * Design Head — portfolio-wide READ only. The flag confers no approval or authorship
        authority anywhere in the product today; granting write here would invent some.
      * Admin / CEO — portfolio-wide read, but authoring a BOQ is a design act, not an
        administrative one. They already reach every BOQ read surface.

    WRITE RULE: this is W-narrow — `assigned_design` on THIS project, and nothing else.
    Selected by the Part 0.6 precondition, which measures what share of active projects
    have a null `assigned_design`: above 20% the FK alone would be too thin a relationship
    to gate writes on, because designers would legitimately be working projects never
    stamped with an assigned_design. Measured on live Railway data: 25 active projects,
    3 with a null assigned_design = 12%, below the threshold — so the FK is well-enough
    populated to carry the write gate on its own.

    This is NARROWER than user_can_view_project_boq()'s Design branch, deliberately: a
    designer holding a task on a project can READ its BOQ but not author it. Only the
    stamped assigned_design writes.

    To widen back to W-broad if assigned_design coverage degrades past 20%, restore the
    `_user_holds_task_on_project(profile, project)` fallback as the last line — nothing
    else in this module or in views.py needs to change either way.
    """
    if project is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False

    if profile.role != 'Design':
        return False

    return project.assigned_design_id == profile.pk   # W-narrow — no task-holding fallback


def user_can_manage_program(user, program):
    """Return True if `user` has PM-level management authority over `program`.

    A Program has no assigned_pm / coordinators of its own — its authority is DERIVED
    from its child sites: a user manages the Program if they manage ANY non-deleted
    child site, decided through the one canonical `user_can_manage_project()` path
    (never by re-comparing assigned_pm / coordinators / role strings here). This keeps
    Program access on the exact same comparison rule as project access.

    NOTE (deliberate): this returns False for a Program with no sites the user manages
    (e.g. a brand-new empty Program). Admin / CEO reach Program views through the
    view-layer role gate, not this helper — same split as user_can_manage_project,
    which only decides PM-level authority. The `getattr` guard mirrors the project
    helper (a superuser without a profile is not a manager)."""
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    for site in program.sites.filter(is_deleted=False):
        if user_can_manage_project(user, site):
            return True
    return False


# Roles that reach every Program view by remit. role_required already limits which roles
# reach a Program view at all; this set says which of those are never scoped to a tender.
PROGRAM_PORTFOLIO_ROLES = frozenset({'Admin', 'CEO'})


def program_ids_handed_over_by(profile):
    """Return the set of Program ids in which `profile` once held a site's PM seat and
    gave it up — a CLOSED SitePmAssignment row on any site of that Program.

    Soft-deleted sites count (ruling PM-14 (a)): a creator whose last site was handed
    over and later deleted has still handed the tender over. One query. List callers
    compute this once and pass it to user_can_access_program(); see program_list."""
    if profile is None:
        return set()
    return set(profile.pm_site_assignments
               .filter(valid_to__isnull=False, site__program__isnull=False)
               .values_list('site__program_id', flat=True))


def user_can_access_program(user, program, *, handed_over_program_ids=None):
    """Return True if `user` may open `program`'s pages — detail, edit, site create, bulk
    upload and its template — and see it in program_list.

    Admin / CEO reach every Program. Anyone who manages a live child site reaches it,
    through user_can_manage_program() (never by re-comparing assigned_pm here).

    The creator also reaches it, because a brand-new Program has no site to derive
    authority from — EXCEPT, under ruling PM-14, a creator who has handed the tender
    over: they hold a closed SitePmAssignment row on a site in it AND manage none of
    its live sites. Without that exception an outgoing PM kept every Program page after
    a full handover, and opex_site_create would make them a new site's PM, restoring
    full authority. A creator who never held a seat here (sites assigned to others from
    the start), or who still manages one site, keeps the fallback exactly as before.

    The manage check runs first, so a creator reassigned back onto a site is allowed
    whatever their history says. The history can only take the creator fallback away;
    it never grants access on its own.

    `handed_over_program_ids` is program_ids_handed_over_by(profile), precomputed by a
    list caller; when omitted, one query runs, and only for a creator who does not
    manage the Program."""
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    if profile.role in PROGRAM_PORTFOLIO_ROLES:
        return True
    if user_can_manage_program(user, program):
        return True
    if program.created_by_id != user.id:
        return False
    if handed_over_program_ids is not None:
        return program.pk not in handed_over_program_ids
    return not (profile.pm_site_assignments
                .filter(valid_to__isnull=False, site__program=program)
                .exists())


# ---------------------------------------------------------------------------
# OPEX design module (Parts 2-4)
#
# Same rule as the rest of this file: no view compares a role string or an ownership
# field inline. Every design-workflow authority question is answered here.
#
# DESIGN HEAD AUTHORITY IS THE `is_design_head` BOOLEAN, AND THAT IS NOW PERMANENT.
#
# This comment previously said "56 existing @role_required decorators still match
# 'Design' literally". THAT NUMBER WAS WRONG. Counted mechanically over every
# non-migration module in `projects/`: 61 @role_required uses exist, and exactly ONE
# lists 'Design' — dashboard_design at views.py:893. 56 was the total decorator count
# when the comment was written, not the exposure.
#
# The correction did not change the conclusion; it changed the reason. Part 6.5a audited
# the whole surface and Part 6.5b acted on it: 'Design Head' was REMOVED from
# UserProfile.ROLE_CHOICES (migration 0053) rather than migrated to. Every one of the
# eighteen views below gates on user_is_design_head(), which reads the boolean and has
# no role-string branch, so the role would have added a SECOND authority mechanism
# beside a working one rather than replacing it — while costing its holder BOQ write,
# every Task.assigned_role match, and the ability to be edited by a System Admin.
#
# Full reasoning, measurements and the open decision points: see
# DESIGN_HEAD_ROLE_MIGRATION_AUDIT.md in the repo root.
#
# The role string is still accepted by user_can_view_project() and
# user_can_view_project_boq() above — deliberately left in place, harmless, and ready
# if a future phase reintroduces the role on purpose. It is NOT consulted anywhere in
# this section, and the flag is the single source of truth here.
#
# PART 4 ADDS THE DEPUTY. `design_head_deputy` on the Head's UserProfile names one
# person who may act for him. Every Part 2 and Part 3 view that asked
# `user_is_design_head()` now asks `user_has_design_head_authority()` instead, so the
# deputy is admitted everywhere the Head is admitted, in one edit rather than thirteen.
# ---------------------------------------------------------------------------

def user_is_design_head(user):
    """Return True if `user` IS the Design Head — the flag itself, deputy excluded.

    Deliberately kept narrow and separate from user_has_design_head_authority(). This
    is the predicate for "is this person the Head", which is a different question from
    "may this person act with the Head's authority"; conflating them would make the
    deputy indistinguishable from the Head in any future audit, log line or screen that
    needs to tell them apart.

    Views should call user_has_design_head_authority(), not this. Reads
    UserProfile.is_design_head only, and returns False rather than raising for a user
    with no profile, matching the guard style of the helpers above."""
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return bool(profile.is_design_head)


def user_is_design_head_deputy(user):
    """Return True if `user` is the named deputy of somebody who is a Design Head.

    THE PRESENCE OF THE FK IS THE WHOLE RULE (settled decision 6). There is no absence
    schedule, no date range and no on/off switch — if the Head has named you, you may
    act, and when he clears the field you may not. Anything richer is a scheduling
    feature nobody asked for.

    `is_design_head=True` is re-checked on the NAMING profile, not assumed: a deputy is
    only a deputy of an actual Head, so clearing someone's Head flag silently revokes
    the authority of anyone they had deputised. Reverse relation `deputy_for` comes from
    the self-FK's related_name (models.py — UserProfile.design_head_deputy).
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return profile.deputy_for.filter(is_design_head=True).exists()


def user_has_design_head_authority(user):
    """Return True if `user` may act with Design Head authority — the Head OR his
    named deputy.

    THIS IS THE FUNCTION VIEWS SHOULD CALL. It is the single gate for survey upload,
    allocation, due-date approval and rejection, Arka approve and reject, and QC start
    and verdict — everywhere Parts 2 and 3 used `is_design_head` directly.

    It deliberately does NOT confer portfolio-wide project or BOQ visibility. The Head
    gets that from his own branches in user_can_view_project() and
    user_can_view_project_boq(), which are out of scope for this part and are not
    touched; a deputy sees design surfaces through user_can_view_design() below and
    otherwise keeps whatever visibility their own role gives them. Widening a deputy's
    read access across the whole portfolio would be a much larger decision than
    "somebody is covering QC this week".

    NOT SUFFICIENT FOR QC ON ITS OWN — see user_can_qc_design(), which additionally
    refuses the assigned designer.
    """
    return user_is_design_head(user) or user_is_design_head_deputy(user)


def user_can_qc_design(user, assignment):
    """Return True if `user` may start or decide QC on `assignment`.

    Two conditions, and BOTH are required:

        Design Head authority (Head or named deputy)
        AND NOT the designer this site is allocated to

    THE SECOND CONDITION IS THE POINT. Nobody QCs their own package — not a designer,
    not a deputy who happens to be the allocated designer, and not the Head himself if
    he has taken a site on personally (settled decision 1). QC is a second pair of eyes
    or it is nothing, and a self-review that passes is indistinguishable in the data
    from one that was never done.

    Expressed here rather than inline in the QC views so the two of them (start and
    verdict) cannot drift apart, and so the rule is greppable. Note this is a NARROWING
    of user_has_design_head_authority(), never a widening — it can only ever refuse
    somebody that function would have admitted.
    """
    if assignment is None:
        return False
    if not user_has_design_head_authority(user):
        return False
    return not user_is_assigned_designer(user, assignment)


# ---------------------------------------------------------------------------
# OPEX design module — the SECOND gate (Part 9)
#
# TWO GATES, TWO PREDICATES, ONE SHARED EXCLUSION.
#
#   user_can_qc_gate_design()    gate 1 — Design QC.   not the designer, AND THEN
#                                                        unassigned site -> is_design_qc
#                                                        assigned site   -> be the assignee
#   user_can_head_gate_design()  gate 2 — Design Head. Head authority AND not the designer
#
# Both carry the SAME self-review exclusion, because settled decision 3 is absolute: the
# assigned designer records no verdict on their own site at either gate, whatever flags
# they hold. Gate 2 is a narrowing of a flag by that exclusion and nothing else.
#
# GATE 1 IS NO LONGER A NARROWING OF A FLAG (Session B.1). It has two ways in, and the flag
# governs only the unassigned one. A named reviewer needs no flag; the flag is what lets
# somebody take unclaimed work instead. Both routes still pass through the exclusion.
#
# WHAT THESE DELIBERATELY DO NOT ANSWER: whether this particular actor has already
# recorded the OTHER gate's verdict on THIS artifact (settled decision 2). That is a
# question about a row, not about a user, and it needs the ArkaSubmission or DesignAttempt
# in hand — so it lives in design_views._other_gate_actor_conflict(), applied by all four
# verdict endpoints. Splitting it that way keeps this module free of model imports, which
# is the property that has kept it stable across nine parts.
#
# THE DEPUTY IS GATE 2 ONLY (settled decision 9). A Design Head's deputy acts for the
# Head; there is no deputy for Design QC, so user_can_qc_gate_design() never consults
# deputy status — a deputy reaches gate 1 only by holding `is_design_qc` themselves, and
# then reaches it as a QC holder rather than as a deputy.
#
# SESSION B GAVE GATE 1 A PER-SITE TERM. user_can_qc_gate_design() now also reads
# DesignAssignment.qc_assigned_to — the one place either predicate looks at a field on the
# row rather than at the user. Null there means open pool, which is the Part 9 behaviour
# unchanged, so this widened nothing and can only ever refuse somebody Part 9 admitted.
# Gate 2 is untouched by it.
# ---------------------------------------------------------------------------

def user_is_design_qc(user):
    """Return True if `user` holds the Design QC flag — the flag itself, nothing more.

    The gate-1 counterpart of user_is_design_head(), and kept just as narrow. "Holds the
    flag" and "may record a QC verdict on this site" are different questions; the second
    one is user_can_qc_gate_design() and additionally refuses the assigned designer.

    Reads UserProfile.is_design_qc only, and returns False rather than raising for a user
    with no profile, matching every other helper in this module.
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return bool(profile.is_design_qc)


def user_can_qc_gate_design(user, assignment):
    """Return True if `user` may record the DESIGN QC (first-gate) verdict on `assignment`.

        NOT the designer this site is allocated to, AND THEN:
            qc_assigned_to is null  ->  the is_design_qc flag (the open pool)
            qc_assigned_to is set   ->  BE that person (flag or no flag)

    TWO WAYS IN, AND THE FLAG GOVERNS ONLY ONE OF THEM (Session B.1). Assignment does not
    narrow the pool, it OVERRIDES it: a site the Head has named somebody to is that
    person's to review, and `is_design_qc` has nothing to say about it. A site nobody has
    named is the pool's, and there the flag is the whole rule — exactly as in Part 9.

    So `is_design_qc` is not deprecated by assignment and must not be removed. It answers
    "who may pick work up unbidden", which is a different question from "who was handed
    this site", and only the first has anything to do with a flag on a person.

    A designer WITHOUT the flag therefore reviews only what they were explicitly given.
    They are not in the pool, cannot see it, and gain nothing portfolio-wide — see
    user_can_view_qc_queue() and user_is_assigned_qc_reviewer() for the read side.

    The Design Head does NOT satisfy the open-pool branch by virtue of being the Head — the
    two flags are independent, and a Head who has not been given `is_design_qc` reviews at
    gate 2 only. That is the whole point of a second gate: two people, not one person twice.
    He can, however, be ASSIGNED here like anyone else, which is worth knowing: doing so
    bars him from gate 2 on that site by settled decision 2, and with one Head and no named
    deputy that leaves the site with nobody to clear gate 2.

    ORDER MATTERS AND IS NOT COSMETIC. The designer exclusion is tested BEFORE either
    branch, so naming a site's own designer as its QC reviewer cannot let them through
    here: assignment can only ever take authority away from the pool, never hand it to
    somebody the self-review rule refuses. Assignment-time validation refuses that pairing
    as well (design_views._resolve_qc_reviewer), but this ordering is what makes the
    refusal true even for a row written some other way.

    Settled decision 2 is NOT restated here. Whether this actor already recorded the OTHER
    gate's verdict on this artifact is a question about a row, not about a user, and stays
    in design_views._other_gate_actor_conflict() — applied by every verdict endpoint on top
    of this. Neither assignment nor the flag exempts anyone from it.
    """
    if assignment is None:
        return False
    if user_is_assigned_designer(user, assignment):
        return False
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    if assignment.qc_assigned_to_id is None:
        return user_is_design_qc(user)
    return assignment.qc_assigned_to_id == profile.pk


def user_can_head_gate_design(user, assignment):
    """Return True if `user` may record the DESIGN HEAD (second-gate) verdict.

    This is the Part 4 rule under its Part 9 name, and it delegates to
    user_can_qc_design() rather than restating it — the rule has not changed, only what we
    call the gate it guards. Kept as a named function anyway so that gate 1 and gate 2 read
    symmetrically at every call site, instead of one of them reaching for a helper whose
    name still says "qc" and means "head".
    """
    return user_can_qc_design(user, assignment)


def user_can_correct_boq(user, project):
    """Return True if `user` may CORRECT `project`'s BOQ as a reviewer — change a quantity
    on a row that is already there, or add a catalogue line the designer missed.

    THIS IS A THIRD BOQ WRITE AUTHORITY AND IT IS DELIBERATELY NOT A WIDENING OF THE
    SECOND. `user_can_edit_project_boq()` answers "is this person the author of this BOQ",
    is W-narrow, and is NOT MODIFIED — a reviewer is still not an author and still cannot
    submit, seed, upload or delete. This answers a different question: "may this person
    correct what the author handed them", which is a reviewer's act and nobody else's.

        Correction authority == VERDICT authority at either design gate.

    If you may fail this attempt for `boq_quantity`, you may fix the quantity. Expressed by
    delegating to the two gate predicates rather than re-deriving "is this the QC reviewer"
    from `qc_assigned_to` here — that rule has two branches (a named reviewer, or the open
    `is_design_qc` pool on an unnamed site) and a second copy of it would drift. A site
    with `qc_assigned_to` null is the deliberate default, so a re-derived narrow rule would
    leave correction dead on most sites.

    THE ASSIGNED DESIGNER IS FALSE, STRUCTURALLY RATHER THAN BY A LINE HERE. Both gate
    predicates already refuse `assignment.assigned_to` (settled decision 3), so the
    exclusion this needs is the exclusion they already carry. Restating it would be a
    fourth copy of the self-review rule.

    OPEX ONLY, STRUCTURALLY. A DesignAssignment only ever exists on an OPEX site, so this
    returns False on every Residential project at the first guard — the same property that
    makes `project_boq_is_design_locked()` safe to AND into the shared write gate. A
    Residential BOQ has no reviewer to correct it and nothing here changes that.

    BC-1: AUTHORITY AND A WINDOW, AND BOTH ARE REQUIRED. Verdict authority says WHO may
    correct; the window says WHEN. The window is the review itself — the BOQ stamped and
    the package with Design QC or the Head — plus one exception for the Head while a change
    request waits on him. It was authority alone until BC-1, which left correction open
    from the survey to the procurement lock, alongside the designer's picker before
    submission and alongside the change request after release.

    DW-2a: THE WINDOW IS NOW WHOSE TURN IT IS. This is design_reviewer_turn() for the
    `boq_correct` action, the one rule the Arka and CAD revisions and the calculated-line
    overrides read too: QC while the package is handed in or with QC, the Head also once
    QC has passed it. Both questions are answered there so that the two "Correct BOQ"
    links and the save in boq_correct() read one predicate and cannot disagree.

    THE DESIGN LOCK IS STILL NOT LOOSENED. Inside the window the BOQ is design-locked by
    construction (the window requires the same stamp), and the lock is still ANDed against
    `user_can_edit_project_boq()` at every author path exactly as before (boq_detail,
    opex_boq_entry, opex_boq_upload are unchanged). The designer stays locked out of their
    own BOQ once they submit it; only this separate path is exempt.

    NOT INDEPENDENT OF THE PROCUREMENT LOCK, which is a different thing and is ANDed at the
    caller the way Part 6 requires. `project_boq_is_group_locked()` is final — the
    quantities have been committed to a purchase and the answer is a variance against the
    order, not an edit. Correction must not become a way around it, and the correction view
    refuses on it before it looks at anything else.

    CONFERS NO DELETE. Removing a line is not in this authority and is not built anywhere
    for a reviewer: `delete_item` and the picker's reconciliation both take
    `user_can_edit_project_boq()`, which this does not touch, and both refuse a reviewer
    today for the same reason they always did.
    """
    return design_reviewer_turn(user, project, REVIEWER_ACTION_BOQ_CORRECT).allowed


def user_has_boq_correction_authority(user, project):
    """Return True if `user` holds verdict authority at either design gate on `project` —
    the WHO half of user_can_correct_boq(), with no window applied.

    Views do not gate on this. boq_correct() asks it only AFTER user_can_correct_boq() has
    refused, to choose between a bare 403 (not a reviewer) and a message naming the closed
    window (a reviewer, at the wrong moment).
    """
    if project is None:
        return False
    assignment = getattr(project, 'design_assignment', None)
    if assignment is None:
        return False
    return (user_can_qc_gate_design(user, assignment)
            or user_can_head_gate_design(user, assignment))


# ---------------------------------------------------------------------------
# DW-2a — WHOSE TURN IT IS: one rule for the four reviewer actions
#
# QC kept changing sites after passing them, because the Arka revision, the CAD revision,
# BOQ correction and the calculated-line override each read their own status window. They
# now read ONE table (DESIGN_REVIEWER_TURN_WINDOWS) through ONE function
# (design_reviewer_turn), and so do the screens that show or hide those buttons.
#
#   QC    may act during its own turn: the Arka at Arka review while its verdict is still
#         pending, and the package (CAD, BOQ, overrides) while it is handed in or with QC.
#   Head  may also act once QC has passed the package (awaiting_head_qc).
#
# WHO stays exactly as before (Zuber, DW-R2): the QC gate or the Head gate, never the site's
# designer, and a person holding both counts as the Head (W-5 Q6). This section changes
# WHEN only. It still imports no models: statuses and verdicts are literals, pinned against
# their models.py constants by tests_design_reviewer_turn.
#
# BC-1 kept: the correction window's reason codes below keep their meaning, and the Head's
# change-request exception (D-7) stays — for BOQ correction only.
# ---------------------------------------------------------------------------

#: The reviewer actions. DW-2b added the ACCB edit as a fifth: one key here and one row in
#: the table below.
REVIEWER_ACTION_ARKA_REVISE  = 'arka_revise'
REVIEWER_ACTION_CAD_REVISE   = 'cad_revise'
REVIEWER_ACTION_BOQ_CORRECT  = 'boq_correct'
REVIEWER_ACTION_BOQ_OVERRIDE = 'boq_override'
#: DW-2b (DW-R3, answer 6) — QC or the Head edits, adds (or duplicates) or removes a
#: configured ACCB from the correction screen. One key for all three: they share one turn.
REVIEWER_ACTION_ACCB_EDIT    = 'accb_edit'

#: The capacity a reviewer acts in. Same values as models.REVIEWER_ROLE_QC / _HEAD and
#: OVERRIDE_SET_AS_QC / _HEAD, so a caller can stamp them directly.
REVIEWER_TURN_QC   = 'qc'
REVIEWER_TURN_HEAD = 'head'

#: THE TABLE (DW-R2, answers 1-4, 26 Nov 2026): action -> role -> the statuses in which
#: that role may take that action. Every reviewer write path and every screen flag reads it
#: through design_reviewer_turn(); nothing else may hold a status list for these actions.
#:   * Arka at `arka_submitted` only while the Arka verdict is pending (answer 1, checked
#:     in design_reviewer_turn): after QC approves it, `arka_submitted` is the designer's
#:     turn (CAD and BOQ outstanding), for the Head as well (answer 7).
#:   * CAD not at `artifacts_uploaded` (W-5b ruling 5): the designer may still upload there
#:     (W-4), so a reviewer CAD could be superseded unseen. BOQ correction and overrides keep
#:     it: a submitted BOQ is locked to the designer, so there is no overlap.
#:   * the legacy `awaiting_head_arka` is in no cell (answer 6): QC already approved those.
DESIGN_REVIEWER_TURN_WINDOWS = {
    REVIEWER_ACTION_ARKA_REVISE: {
        REVIEWER_TURN_QC:   frozenset({'arka_submitted', 'in_qc'}),
        REVIEWER_TURN_HEAD: frozenset({'arka_submitted', 'in_qc', 'awaiting_head_qc'}),
    },
    REVIEWER_ACTION_CAD_REVISE: {
        REVIEWER_TURN_QC:   frozenset({'in_qc'}),
        REVIEWER_TURN_HEAD: frozenset({'in_qc', 'awaiting_head_qc'}),
    },
    REVIEWER_ACTION_BOQ_CORRECT: {
        REVIEWER_TURN_QC:   frozenset({'artifacts_uploaded', 'in_qc'}),
        REVIEWER_TURN_HEAD: frozenset({'artifacts_uploaded', 'in_qc', 'awaiting_head_qc'}),
    },
    REVIEWER_ACTION_BOQ_OVERRIDE: {
        REVIEWER_TURN_QC:   frozenset({'artifacts_uploaded', 'in_qc'}),
        REVIEWER_TURN_HEAD: frozenset({'artifacts_uploaded', 'in_qc', 'awaiting_head_qc'}),
    },
    # DW-2b: BOQ correction's cells. Evaluated by _boq_turn, whose change-request exception
    # is keyed on boq_correct alone, so an ACCB edit is never open under a change request
    # (answer 3), for the Head either.
    REVIEWER_ACTION_ACCB_EDIT: {
        REVIEWER_TURN_QC:   frozenset({'artifacts_uploaded', 'in_qc'}),
        REVIEWER_TURN_HEAD: frozenset({'artifacts_uploaded', 'in_qc', 'awaiting_head_qc'}),
    },
}

#: Both gates have passed. From here a BOQ change is a change request (R2).
BOQ_CORRECTION_PAST_REVIEW_STATUSES = frozenset({'awaiting_pm_approval', 'released'})

#: DesignChangeRequest verdicts. Open = still undecided, with the PM or with the Head
#: (models.CHANGE_REQUEST_OPEN_VERDICTS); only `pending` is with the Head.
BOQ_CORRECTION_CR_PENDING = 'pending'
BOQ_CORRECTION_CR_OPEN_VERDICTS = ('pending', 'with_pm')

#: ArkaSubmission.verdict while Design QC has not ruled (models.ARKA_PENDING).
REVIEWER_TURN_ARKA_PENDING = 'pending'

#: Why a turn is closed — DesignReviewerTurn.reason. The first four are BC-1's codes,
#: unchanged in meaning; each view turns a code into its own message.
BOQ_CORRECTION_CLOSED_PAST_REVIEW    = 'past_review'
BOQ_CORRECTION_CLOSED_NOT_SUBMITTED  = 'not_submitted'
BOQ_CORRECTION_CLOSED_NOT_IN_REVIEW  = 'not_in_review'
BOQ_CORRECTION_CLOSED_CHANGE_REQUEST = 'change_request'
REVIEWER_TURN_NOT_REVIEWER   = 'not_reviewer'    # no QC or Head authority on this site
REVIEWER_TURN_QC_PASSED      = 'qc_passed'       # QC at awaiting_head_qc: the Head's turn
REVIEWER_TURN_ARKA_DECIDED   = 'arka_decided'    # arka_submitted after the Arka verdict
REVIEWER_TURN_BEFORE_QC      = 'before_qc'       # a revision at artifacts_uploaded
REVIEWER_TURN_ATTEMPT_CLOSED = 'attempt_closed'  # backstop, as _design_uploads_open()
REVIEWER_TURN_NO_ARKA        = 'no_arka'         # arka_submitted with no Arka (backstop)
REVIEWER_TURN_GROUP_LOCKED   = 'group_locked'    # revisions; correction refuses in its view

#: The two refusals DW-2a adds, worded once so every path and screen says the same thing
#: (B-2b.1 A4: a refusal says why).
REVIEWER_TURN_QC_PASSED_MESSAGE = ('QC has passed this site. Only the Design Head can change '
                                   'it now.')
REVIEWER_TURN_ARKA_DECIDED_MESSAGE = ('The Arka is approved. The designer is preparing the '
                                      'CAD and BOQ; you can review them once they are '
                                      'handed in.')
#: The one-line note a screen shows in place of the buttons QC no longer has (P7).
REVIEWER_TURN_QC_PASSED_NOTE = 'Passed by QC: only the Design Head can make changes now.'

_TURN_UNSET = object()


class DesignReviewerTurn:
    """The answer design_reviewer_turn() gives: `allowed`, `reason` ('' when allowed) and,
    on demand, `role` ('head', 'qc' or None).

    ROLE IS WORKED OUT LAZILY, AND THAT IS ABOUT QUERIES, NOT MEANING. Head authority costs a
    query for anyone who is not the Head himself (the deputy lookup). The window is answered
    QC-first, so a QC reviewer inside QC's own cells never pays it on a screen; a write path
    that stamps the role reads `role` and pays it then, as _reviewer_role() always did. The
    answer is the same either way: the Head's cells contain all of QC's, and a person with
    both authorities is 'head' (W-5 Q6) whenever `role` is read.
    """

    __slots__ = ('allowed', 'reason', '_user', '_assignment', '_qc', '_head')

    def __init__(self, user, assignment, qc):
        self.allowed = False
        self.reason = ''
        self._user = user
        self._assignment = assignment
        self._qc = qc
        self._head = None

    def is_head(self):
        """Head gate authority on this site (Head or deputy, never its designer). Cached."""
        if self._head is None:
            self._head = (self._assignment is not None
                          and user_can_head_gate_design(self._user, self._assignment))
        return self._head

    @property
    def role(self):
        if self.is_head():
            return REVIEWER_TURN_HEAD
        return REVIEWER_TURN_QC if self._qc else None

    def _close(self, reason=''):
        self.allowed = not reason
        self.reason = reason
        return self


class _TurnFacts:
    """The rows a turn reads, each read at most once however many actions are asked — so a
    screen offering several buttons pays for one evaluation, not one per button. A caller
    that already holds the current attempt or Arka passes it in."""

    def __init__(self, project, assignment, attempt, arka):
        self.project = project
        self.assignment = assignment
        self._attempt = attempt
        self._arka = arka
        self._open_verdicts = _TURN_UNSET
        self._group_locked = _TURN_UNSET

    @property
    def attempt(self):
        if self._attempt is _TURN_UNSET:
            a = self.assignment
            self._attempt = (a.attempts.filter(attempt_number=a.current_attempt_number).first()
                             if a.current_attempt_number else None)
        return self._attempt

    @property
    def open_verdicts(self):
        if self._open_verdicts is _TURN_UNSET:
            attempt = self.attempt
            # Fetches only this attempt's undecided requests — at most one exists, by the
            # partial unique constraint on open verdicts.
            self._open_verdicts = set() if attempt is None else set(
                attempt.change_requests.filter(verdict__in=BOQ_CORRECTION_CR_OPEN_VERDICTS)
                .values_list('verdict', flat=True))
        return self._open_verdicts

    @property
    def arka(self):
        if self._arka is _TURN_UNSET:
            attempt = self.attempt
            self._arka = (None if attempt is None
                          else attempt.arka_submissions.filter(is_current=True).first())
        return self._arka

    @property
    def group_locked(self):
        if self._group_locked is _TURN_UNSET:
            self._group_locked = project_boq_is_group_locked(self.project)
        return self._group_locked


def _in_own_cell(turn, status, cells):
    """Whether this reviewer's role may act at `status`. QC's cells first, so a QC reviewer
    inside them costs no Head lookup (see DesignReviewerTurn)."""
    if turn._qc and status in cells[REVIEWER_TURN_QC]:
        return True
    return status in cells[REVIEWER_TURN_HEAD] and turn.is_head()


def _boq_turn(turn, facts, action, status, cells):
    """BOQ correction and the calculated-line override: BC-1's window, by role.

        (1) status in the role's cells AND the BOQ stamped on the CURRENT attempt AND no open
            change request (pending or with_pm) on it
        (2) correction only: Head authority AND a `pending` request on the current attempt,
            at any status, `released` included — BC-1's exception for the Head's
            `corrected` verdict (D-7), unchanged (answer 3). `with_pm` does not open it: the
            Head cannot decide a request the PM has not forwarded.

    The override and the ACCB edit have no (2) (B-2e Q3; answer 1, 26 Nov; DW-2b answer 3):
    under a change request the Head
    corrects what a calculated line is worked out from, which is the evidence a `corrected`
    verdict needs; an override writes no BOQCorrection. The procurement group lock is not
    read here: boq_correct() refuses on it before any save, for both.

    Order is BC-1's, so its codes keep their meaning: past review, not submitted, not in
    review, then (DW-2a) not this role's turn, then an open change request.
    """
    if (action == REVIEWER_ACTION_BOQ_CORRECT
            and BOQ_CORRECTION_CR_PENDING in facts.open_verdicts and turn.is_head()):
        return turn._close()
    if status in BOQ_CORRECTION_PAST_REVIEW_STATUSES:
        return turn._close(BOQ_CORRECTION_CLOSED_PAST_REVIEW)
    attempt = facts.attempt
    if attempt is None or attempt.boq_submitted_at is None:
        return turn._close(BOQ_CORRECTION_CLOSED_NOT_SUBMITTED)
    if status not in cells[REVIEWER_TURN_QC] | cells[REVIEWER_TURN_HEAD]:
        return turn._close(BOQ_CORRECTION_CLOSED_NOT_IN_REVIEW)
    if not _in_own_cell(turn, status, cells):
        return turn._close(REVIEWER_TURN_QC_PASSED)
    if facts.open_verdicts:
        return turn._close(BOQ_CORRECTION_CLOSED_CHANGE_REQUEST)
    return turn._close()


def _revision_turn(turn, facts, action, status, cells):
    """The Arka and CAD revisions (W-5a/W-5b), by role.

    The terms W-5 put in design_views._revision_window_refusal(), moved here unchanged
    except for the turn: past review, outside the cells (`artifacts_uploaded` says why: the
    designer may still upload there), not this role's turn, a closed attempt (a backstop),
    then the Arka state, the BOQ stamp, an open change request (BC-1's Head exception is NOT
    extended to revisions: after release a drawing changes through the designer) and the
    procurement group lock (a backstop: locked groups hold released sites only).

    THE ARKA AT ARKA REVIEW (DW-R2, answer 1). At `arka_submitted` the Arka may be revised
    only while its QC verdict is pending — QC's turn there covers the verdict and nothing
    after it. No BOQ stamp is required there: the package has not been handed in. Elsewhere
    the BOQ stamp is required, as BC-1's window always required it.

    Cheapest terms first: a screen whose reviewer is outside the turn pays no query here.
    """
    if status in BOQ_CORRECTION_PAST_REVIEW_STATUSES:
        return turn._close(BOQ_CORRECTION_CLOSED_PAST_REVIEW)
    if status not in cells[REVIEWER_TURN_QC] | cells[REVIEWER_TURN_HEAD]:
        return turn._close(REVIEWER_TURN_BEFORE_QC if status == 'artifacts_uploaded'
                           else BOQ_CORRECTION_CLOSED_NOT_IN_REVIEW)
    if not _in_own_cell(turn, status, cells):
        return turn._close(REVIEWER_TURN_QC_PASSED)
    attempt = facts.attempt
    if attempt is None or attempt.closed_at is not None:
        return turn._close(REVIEWER_TURN_ATTEMPT_CLOSED)
    if status == 'arka_submitted':
        arka = facts.arka
        if arka is None:
            return turn._close(REVIEWER_TURN_NO_ARKA)
        if arka.verdict != REVIEWER_TURN_ARKA_PENDING:
            return turn._close(REVIEWER_TURN_ARKA_DECIDED)
    elif attempt.boq_submitted_at is None:
        return turn._close(BOQ_CORRECTION_CLOSED_NOT_SUBMITTED)
    if facts.open_verdicts:
        return turn._close(BOQ_CORRECTION_CLOSED_CHANGE_REQUEST)
    if facts.group_locked:
        return turn._close(REVIEWER_TURN_GROUP_LOCKED)
    return turn._close()


_TURN_EVALUATORS = {
    REVIEWER_ACTION_ARKA_REVISE:  _revision_turn,
    REVIEWER_ACTION_CAD_REVISE:   _revision_turn,
    REVIEWER_ACTION_BOQ_CORRECT:  _boq_turn,
    REVIEWER_ACTION_BOQ_OVERRIDE: _boq_turn,
    REVIEWER_ACTION_ACCB_EDIT:    _boq_turn,
}


def design_reviewer_turns(user, project, actions, *, attempt=_TURN_UNSET, arka=_TURN_UNSET):
    """{action: DesignReviewerTurn} for each of `actions` on `project` — whether it is
    `user`'s turn to take it now, and if not, why. THE ONE PLACE THE RULE IS EVALUATED.

    `attempt` / `arka`: the current attempt and its current Arka, when the caller already
    holds them (a review screen does), so they are not read again. `project.design_assignment`
    must be the row the caller acts on: the revision views seat their LOCKED row there.

    Queries: whatever of the current attempt, its open change requests, the current Arka and
    the group lock the asked actions need, each at most once; plus the Head lookup only when
    QC's cells say no or a caller reads `role`. None for a user with no authority beyond the
    gate predicates' own.
    """
    assignment = getattr(project, 'design_assignment', None) if project is not None else None
    turns = {}
    if assignment is None:
        for action in actions:
            turns[action] = DesignReviewerTurn(user, None, False)._close(
                BOQ_CORRECTION_CLOSED_NOT_IN_REVIEW)
        return turns
    qc = user_can_qc_gate_design(user, assignment)
    facts = _TurnFacts(project, assignment, attempt, arka)
    shared = DesignReviewerTurn(user, assignment, qc)
    for action in actions:
        cells = DESIGN_REVIEWER_TURN_WINDOWS[action]
        turn = DesignReviewerTurn(user, assignment, qc)
        # One Head lookup for all the actions asked, whichever evaluates it first.
        turn._head = shared._head
        if not qc and not turn.is_head():
            turns[action] = turn._close(REVIEWER_TURN_NOT_REVIEWER)
        else:
            turns[action] = _TURN_EVALUATORS[action](turn, facts, action,
                                                     assignment.status, cells)
        shared._head = turn._head
    return turns


def design_reviewer_turn(user, project, action, **known):
    """The DesignReviewerTurn for one action. See design_reviewer_turns()."""
    return design_reviewer_turns(user, project, (action,), **known)[action]


def boq_correction_closed_reason(user, project):
    """None if `user` may correct `project`'s BOQ now, otherwise the reason code — BC-1's
    name for the WHEN of BOQ correction, kept for its callers and its tests. The rule
    itself is design_reviewer_turn()'s `boq_correct` row (DW-2a).

    One difference from BC-1, by construction: a user with no reviewer authority gets
    REVIEWER_TURN_NOT_REVIEWER rather than a window reason. Every caller asks authority first
    (boq_correct() uses this only to word a reviewer's refusal).
    """
    turn = design_reviewer_turn(user, project, REVIEWER_ACTION_BOQ_CORRECT)
    return None if turn.allowed else turn.reason


def qc_pool_outsider_message(user, assignment):
    """The plain refusal for a Design QC flag holder on a site whose QC review was given to
    someone else (answer 9, 26 Nov 2026), or '' when that is not who `user` is.

    WHO IS UNCHANGED: such a person has no authority here (user_can_qc_gate_design: a named
    reviewer takes the site out of the pool) and is still refused. This only replaces the
    bare 403 they got with a sentence naming whose review it is. Everyone else outside the
    reviewers (the designer, a PM, an outsider) keeps the 403.
    """
    if assignment is None or not user_is_design_qc(user):
        return ''
    if user_is_assigned_designer(user, assignment):
        return ''
    profile = getattr(user, 'profile', None)
    if assignment.qc_assigned_to_id is None or assignment.qc_assigned_to_id == profile.pk:
        return ''
    reviewer = assignment.qc_assigned_to.user
    name = reviewer.get_full_name() or reviewer.username
    return (f'QC for this site is assigned to {name}. Only they or the Design Head can '
            f'change it.')


def user_can_view_design_qc_dashboard(user):
    """Return True if `user` may open the Design QC dashboard (Part 9 §6).

    Design QC OR Design Head authority. The Head is admitted because the QC dashboard is a
    strict SUBSET of his own — refusing him a narrower view of data he already sees in
    full would be an access rule with nothing behind it.

    Read only. It confers no authority to record any verdict; both gates are decided
    per site by the two predicates above.

    DELIBERATELY NOT WIDENED BY SESSION B.1. This guards the per-TENDER QC dashboard as
    well as the queue, and that screen carries stage counts and workload for every site in
    a tender — data an assigned reviewer has no claim on just because one site was handed
    to them. The queue has its own, narrower gate: user_can_view_qc_queue().
    """
    return user_is_design_qc(user) or user_has_design_head_authority(user)


def user_is_assigned_qc_reviewer(user, project):
    """Return True if `user` is the gate-1 reviewer NAMED on `project`'s design assignment.

    THE PER-SITE READ KEY FOR SESSION B.1, and the reason that session is more than a
    widened dropdown. Assignment made a designer without `is_design_qc` able to RECORD a
    gate-1 verdict; without this they could not OPEN the site to form one — the package
    listing rendered and every artifact link behind it returned 403. That is not a review,
    and it is the exact failure Part 9 hit with Design QC and fixed the same way.

    SCOPED TO ONE SITE, ALWAYS. It answers "were you handed THIS site", never "are you a
    reviewer", so it can only ever admit somebody to the row they were named on. Every
    caller adds it as one more OR beside the existing branches; none replaces a flag test
    with it.

    Reaches the assignment by reverse relation rather than importing DesignAssignment,
    keeping this module model-import-free exactly as user_is_design_head_deputy() does.
    """
    if project is None:
        return False
    assignment = getattr(project, 'design_assignment', None)
    if assignment is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return assignment.qc_assigned_to_id == profile.pk


def user_can_view_qc_queue(user):
    """Return True if `user` may open the gate-1 review QUEUE (Session B.1).

    Wider than user_can_view_design_qc_dashboard() by exactly one case: a designer with no
    QC flag who has been assigned at least one site. Without this they could be handed work
    and have no screen on which to find it — and since nothing in this module notifies
    anyone, a screen they cannot open is work they will never do.

    ADMITTING THEM TO THE SCREEN IS NOT SHOWING THEM THE POOL. design_qc_queue() filters
    its rows through design_views._qc_scope(), which gives a non-flag reviewer their own
    assignments and nothing else. This decides whether the door opens; that decides what is
    behind it, and the two must be read together.

    `qc_design_assignments` is the reverse of DesignAssignment.qc_assigned_to, so this
    needs no model import — same pattern as user_is_design_head_deputy().
    """
    if user_can_view_design_qc_dashboard(user):
        return True
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return profile.qc_design_assignments.exists()


# D-b (Zuber, 16 Sep 2026, session 3.1c-i): SCM may raise a design change request as well
# as the PM and the site's coordinators. This answers WHO; WHEN is a separate question —
# design_change_window_open() below, and design_views.change_request_window_open(),
# which gives the two audiences different windows.
def user_can_request_design_change(user, project):
    """Return True if `user` may raise a design change request against `project` at all.

    The OR of two sources, and nothing else:

        user_can_manage_project()             the assigned PM or a Project Coordinator on
                                              the site (settled decision 5) — the one
                                              canonical PM-authority path, not re-derived
        user_may_raise_design_change_as_scm() any SCM user (D-b)

    AUTHORITY, NOT THE WINDOW. Passing this does not mean a request may be raised now: the
    PM and SCM windows differ (Q1 of 3.1c-i), and every entry point asks
    design_views.change_request_window_open() for that. This decides the 403.
    """
    if project is None:
        return False
    return (user_can_manage_project(user, project)
            or user_may_raise_design_change_as_scm(user))


def can_approve_design_release(user, project):
    """Who may approve or reject a design package before release.

    Routed straight through user_can_manage_project(): the site's assigned PM or any of
    its Project Coordinators, by identity, and nobody else. THE SAME PREDICATE AS THE
    CHANGE-REQUEST PATH (user_can_request_design_change above), on purpose — a PM's
    authority over a design means one thing and not two. If it ever needs to differ, that
    is a product decision to take in the open, not a drift between two helpers.

    Its queryset form, for the PM's queue, is manageable_projects_q(); the invariant on
    that function keeps the two in step.

    NO DEPUTY. design_head_qc_pass() admits the Design Head's named deputy, and this
    deliberately does not. The Head's deputy exists so that REVIEW capacity is not one
    person; this gate is the CUSTOMER SIDE accepting the package, and a Design deputy
    accepting on the PM's behalf would be Design approving its own work — the one thing a
    second gate exists to prevent. Cover for an absent PM is a Project Coordinator on the
    site, which this already honours, not a design flag.
    """
    if project is None:
        return False
    return user_can_manage_project(user, project)


def user_is_assigned_designer(user, assignment):
    """Return True if `user` is the designer this assignment is allocated to.

    Deliberately strict: it is an identity check against `assignment.assigned_to` and
    nothing else. The Design Head does NOT satisfy it — proposing a due date is the
    designer's act, and the Head approving his own proposal would collapse the
    two-sided handshake into one side."""
    if assignment is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return assignment.assigned_to_id == profile.pk


def user_can_view_design(user, project):
    """Return True if `user` may SEE the design workflow (including a signed survey or
    CAD link) for `project`.

    Routed through the existing user_can_view_project() so design visibility can never
    drift from project visibility — deliberately NOT re-derived here.

    PART 4 ADDS THE DEPUTY as a second, additive branch. It is needed, not cosmetic: a
    deputy is typically a plain Design user, and user_can_view_project()'s Design branch
    only admits them where they are `assigned_design` or hold a task. Without this a
    deputy could pass QC on a site whose CAD file they were not allowed to open — which
    is not a review, it is a rubber stamp. The Head already reaches every site through
    his own branch in user_can_view_project(); this widens the same design surfaces to
    whoever he has named, and nothing else. user_can_view_project() itself is untouched.

    PART 9 ADDS DESIGN QC on exactly the same grounds, and for exactly the same reason the
    deputy branch exists. A Design QC reviewer is a plain `role='Design'` user who is NOT
    the site's `assigned_design` — by construction, since the assigned designer is the one
    person forbidden from reviewing it. So user_can_view_project()'s Design branch refuses
    them, and without this branch they could open the QC screen and then get "You do not
    have access to this site" from the CAD download link ON THAT SCREEN. Reported from
    live use: gate 1 could see the package listing and open none of it.

    SESSION B.1 ADDS THE ASSIGNED REVIEWER, and it is the Part 9 paragraph above word for
    word with the flag taken out. A designer named as gate-1 reviewer is, by the same
    construction, NOT the site's `assigned_design` — so user_can_view_project() refuses
    them — and they hold no flag, so the branch above refuses them too. This is the branch
    that lets them open the survey and the CAD they are being asked to judge. Per site,
    never portfolio-wide: the whole difference between this and the line above it is that
    this one takes `project`.
    """
    return (user_can_view_project(user, project)
            or user_has_design_head_authority(user)
            or user_is_design_qc(user)
            or user_is_assigned_qc_reviewer(user, project))


def user_can_view_site_drawings(user, project):
    """Return True if `user` may SEE the site drawings card on `project` and open its
    released drawing PDFs (DR-2, DR-4).

    READ-ONLY, AND NEVER A WORK GATE (CL-G). It confers no authority to change anything,
    and no work path may ask it: a QA/QC engineer passes it on their site and still works
    only the tasks they hold (user_works_on_task()).

    Exactly user_can_view_project() AND the site is OPEX. Everyone who can see an OPEX
    site may read what is being built there — the site engineer above all, who is why the
    card exists. Residential and CAPEX have no design module behind them, so no one sees
    the card there. user_can_view_design() is deliberately NOT used: its deputy and QC
    branches are review authority over design work, not a reason to read a site page.
    user_can_view_project_boq() is not widened either (DR-4): the card shows its own
    allowlisted BOQ columns, so the BOQ screen keeps its own gate.
    """
    return user_can_view_project(user, project) and project.project_type == 'OPEX'


# ---------------------------------------------------------------------------
# OPEX site groups (Part 6)
#
# Group formation is SCM's, not Design's and not the PM's (settled decision 3): SCM
# knows order economics and lead times, and grouping is a commercial decision made off
# the system and executed here. So the WRITE gate is the SCM role alone.
#
# READ is wider than write on purpose. Admin reaches every screen in the product, and
# the Design Head has to be able to see which of his released sites have been picked up
# for procurement and which are still sitting in the pool — but he must not be able to
# form, change or lock a group, because he does not own the order.
# ---------------------------------------------------------------------------

def user_can_manage_site_groups(user):
    """Return True if `user` may CREATE a group, add or remove sites, or lock it.

    SCM and nobody else (settled decision 3). Admin is deliberately absent: Part 6's
    §1 and §3 name `role='SCM'` for every write, and only §5 (the view) adds Admin. A
    group is a commitment to a supplier, so the person who signs it is the person who
    forms it.
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return profile.role == 'SCM'


def user_can_view_site_groups(user):
    """Return True if `user` may SEE groups, their members and the aggregated BOQ.

    Read only — confers no authority to change anything. For that, call
    user_can_manage_site_groups(). SCM + Admin (Part 6 §5), plus Design Head authority
    so the Head can see what happened to the sites he released. Head authority is the
    Part 4 helper, so the deputy is admitted alongside him and the 'Design Head' role
    string is not consulted here either.
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    if user_can_manage_site_groups(user):
        return True
    if profile.role == 'Admin':
        return True
    return user_has_design_head_authority(user)


def user_can_use_design_boq_groups(user):
    """Return True if `user` may use design BOQ groups at all (B-5a, ruling 33, Zuber Q-A).

    Design users: role 'Design' — designers, and Design QC, who are role 'Design' with a
    flag — plus Design Head authority, so a deputy is admitted whatever their role.
    SCM, PMs and everyone else are refused: SCM has its own procurement groups, and a
    design group is the design department's working total.

    NECESSARY, NOT SUFFICIENT. Which sites the user may pick, and which groups they may
    open, is still the BOQ read gate per site (boq_readable_projects_q) — this widens no
    read (Zuber Q-B).
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return profile.role == 'Design' or user_has_design_head_authority(user)


def project_boq_is_group_locked(project):
    """Return True if `project` sits in a LOCKED site group, i.e. its BOQ quantities are
    frozen.

    THIS IS THE WHOLE GROUP-LOCK ENFORCEMENT MECHANISM, and it is deliberately a
    SEPARATE predicate rather than a new term inside user_can_edit_project_boq().

    The two answer different questions. `user_can_edit_project_boq()` asks "is this
    person the site's designer" — an authority question about a user. This asks "has
    this site's BOQ been committed to a purchase" — a state question about a site, with
    no user in it at all. Folding the second into the first would mean a Part 0.6 helper
    silently returning False for the right person, and the caller would have no way to
    tell "you are not the designer" from "the BOQ is locked" in order to say so.

    Callers AND the two together: see views.py boq_detail / boq_submit. Every BOQ WRITE
    path takes this term; the SCM branch does NOT, because it writes `ordered_quantity`
    and locking the group is precisely the signal for SCM to start ordering.

    Reverse relation only (`Project.group_memberships` from SiteGroupMembership), keeping
    this module import-free like the rest of it. A removed membership does not count —
    a site that has left a group is free again, which is what makes settled decision 6
    (a change request pulls the site out of a draft group — at the Design Head's acceptance
    since session 3.1c-i) work at all.

    PROCUREMENT ONLY (prompt 1.1b, D-1). A BOQ freeze is a procurement act: it means a
    purchase order has gone out against these quantities, which is why there is no
    unlock. An execution group is the PM's delivery batch and has its own re-plannable
    lifecycle — it must NEVER freeze a BOQ, and this is the predicate that would let it.

    NOTHING BREAKS TODAY WITHOUT THIS FILTER, AND THAT IS THE WHOLE REASON TO ADD IT.
    `group__status='locked'` already restricts the match to a status only procurement
    groups use, so the unnarrowed query is correct — by coincidence, and only until an
    execution lifecycle reuses that word or shares this column. The narrowing makes the
    guarantee structural rather than a fact about which strings happen to be in use.

    `group_type` IS SPELLED ON THE MEMBERSHIP, NOT `group__group_type`. The two cannot
    disagree (SiteGroupMembership.save() copies one from the other and refuses any later
    change), and the local column is the one the partial unique constraint is written
    over — so this filter states the same condition the exclusivity guarantee does, and
    adds no join. `'procurement'` is a literal here rather than GROUP_TYPE_PROCUREMENT
    for the same reason `'locked'` on the line below is: this module imports no models,
    deliberately, and that is not being changed for one constant.
    """
    if project is None:
        return False
    return project.group_memberships.filter(
        removed_at__isnull=True, group__status='locked',
        group_type='procurement',
    ).exists()


# D-b (Zuber, 16 Sep 2026, session 3.1c-i). A DISTINCT HELPER, although today it answers
# exactly what user_can_manage_site_groups() answers. The precedent is
# BOQ_PORTFOLIO_READ_ROLES, which is its own set rather than PORTFOLIO_VIEW_ROLES "so that
# widening project VISIBILITY never silently widens BOQ access as a side effect". Same
# here: forming a procurement group and asking Design to change a released site are two
# rights that happen to belong to the same people. It delegates rather than comparing the
# role string a second time; the day the two must differ, THIS body changes and
# user_can_manage_site_groups() does not.
def user_may_raise_design_change_as_scm(user):
    """Return True if `user` may raise a design change request in SCM's capacity.

    Any SCM user, on any site (D-b) — not scoped to a site, because SCM's remit over
    released sites is portfolio-wide. Confers no triage authority; the Design Head decides.
    """
    return user_can_manage_site_groups(user)


# SESSION B2a (Zuber, 25 Sep 2026, D-2 and Q5). WHO TRIAGES AN SCM-RAISED REQUEST, and
# WHETHER ANYBODY CAN. Both answers come from scm_change_request_triagers(), so the raise
# view's "does this site have somebody to forward it" and the forward view's "may this user
# forward it" read one list and cannot disagree.
#
# A NARROWING OF user_can_manage_project(), not a restatement of it: that predicate admits
# a coordinator whatever their is_active, and D-2 says "active coordinators". Everything
# else about PM authority (the raise, `origin`, the change-request form's 403) still goes
# through user_can_manage_project() and is unchanged.
#
# SESSION B2b (A7, signed off 25 Sep 2026). B2a read project_managers(), which counts the
# assigned PM UNCONDITIONALLY and a coordinator on the profile flag alone. An inactive PM
# therefore counted as a forwarder, so Q5 never fired for that site and an SCM request sat
# at `with_pm` where nobody could act on it. The list is now its own helper, with BOTH
# activity flags on BOTH people, and four readers share it: the two predicates below, the
# PM queue's with-PM section, and the with-PM raise notification. project_managers() is
# unchanged; every other notification still reads it.
def scm_change_request_triagers(project):
    """The UserProfiles who may forward or reject an SCM-raised change request on `project`:
    the assigned PM and every coordinator, each ONLY when both the UserProfile and the
    auth.User are active. PM first, deduplicated. One query for the coordinators, plus the
    PM's profile and user if they are not already cached."""
    if project is None:
        return []
    triagers, seen = [], set()
    pm = project.assigned_pm
    if pm is not None and pm.is_active and pm.user.is_active:
        triagers.append(pm)
        seen.add(pm.pk)
    for coord in (project.coordinators.filter(is_active=True, user__is_active=True)
                  .select_related('user').order_by('pk')):
        if coord.pk not in seen:
            seen.add(coord.pk)
            triagers.append(coord)
    return triagers


def user_can_triage_scm_change_request(user, project):
    """Return True if `user` may forward or reject an SCM-raised change request on
    `project`: the site's active assigned PM or one of its active coordinators (D-2, A7)."""
    profile = getattr(user, 'profile', None)
    if profile is None or project is None:
        return False
    return any(person.pk == profile.pk for person in scm_change_request_triagers(project))


def scm_change_request_has_triager(project):
    """Return True if SOMEBODY may triage an SCM-raised request on `project`.

    False means no active PM and no active coordinator: a request routed to the PM would
    sit at `with_pm` with nobody able to forward it, so the raise view sends it straight to
    the Design Head instead and says so (Q5). The same list as
    user_can_triage_scm_change_request(), by construction."""
    if project is None:
        return False
    return bool(scm_change_request_triagers(project))


# D-a (Zuber, 16 Sep 2026, session 3.1c-i). ONE window for a RELEASED design, the same for
# the PM, the site's coordinators and SCM: released, and not committed to a purchase. It
# replaces "released AND in a draft group" — a released site in no group is now as
# change-requestable as one in a draft group.
def design_change_window_open(assignment):
    """Return True if a design change request may be raised against a RELEASED design.

    `status == 'released'` AND the site holds no live membership of a LOCKED procurement
    group. The second half is project_boq_is_group_locked(), reused rather than restated,
    so "the BOQ is committed" means the same thing to the BOQ write paths and to this.

    NOT THE WHOLE ANSWER FOR A PM. The PM and coordinators also keep the pre-release
    window (QC started, not yet released), which needs the current attempt and the design
    module's status tuple; design_views.change_request_window_open() combines the two per
    user. SCM gets this window only.

    'released' is a literal for the reason 'locked' and 'procurement' are literals above:
    this module imports no models.
    """
    if assignment is None:
        return False
    return (assignment.status == 'released'
            and not project_boq_is_group_locked(assignment.project))


def project_boq_is_design_locked(project):
    """Return True if `project`'s BOQ is frozen by the DESIGN review loop — the designer
    has handed it to review and has not been sent back.

    PART 11. THE SECOND OF TWO LOCKS, AND THE REVERSIBLE ONE. It is a third separate
    predicate for exactly the reason project_boq_is_group_locked() is a second: the Part
    0.6 helpers answer "is this person the designer", and this answers "has this site's
    BOQ been submitted for review" — a state question about a site with no user in it.
    Folding it into user_can_edit_project_boq() would make a load-bearing Residential
    helper return False for the right person, and the caller could no longer tell "you are
    not the designer" from "the BOQ is with QC" in order to say which.

    THE CONDITION IS ONE FIELD: the CURRENT attempt's `boq_submitted_at`. That single test
    produces every row of the Part 11 lock progression, because the Part 9 rework loop
    already maintains that stamp exactly as the progression describes:

        designer saving drafts        stamp null      -> editable
        marks BOQ complete            stamp set       -> frozen
        Design QC rejects             new attempt     -> reopens (see below)
        Design QC approves            same attempt    -> stays frozen
        Design Head rejects           new attempt     -> reopens
        Design Head approves          same attempt    -> DESIGN LOCK
        PM change request             new attempt     -> reopens

    READ THAT TABLE AS A LIST OF EVENTS, NOT AS AN ORDER. It once doubled as a narrative —
    complete the BOQ, then the reviewers rule on it — and that reading is no longer
    available: the BOQ is not gated on the Arka, so a designer may stamp it before the
    Arka is submitted, before either gate has ruled, or long after. The rows above say
    what each EVENT does to the stamp; none of them says which happens first.

    Three consequences worth naming, because a reader who assumed the old order would get
    each of them wrong:

      * "DESIGN LOCK" on the Head-approval row is the stamp SURVIVING that event on the
        same attempt, not the approval conferring a lock. A BOQ stamped before any Arka
        existed is frozen from the moment of the stamp, with no verdict anywhere in sight.
      * The rows are not exhaustive of the Arka's life. An Arka REJECTED and replaced
        within one attempt opens no attempt, so it appears nowhere above and does nothing
        to the stamp — a BOQ completed against Arka v1 stays frozen and stays stamped
        under Arka v2. That is a real gap, surfaced by the "completed under Arka vN, not
        the current version" badge on the reviewer screens and closed by nothing.
      * The lock is state, not authority, and it always was — which is why the reviewer's
        correction path (user_can_correct_boq) sits outside it rather than loosening it.

    The PREDICATE below is unaffected by all of this and is deliberately not touched: one
    field, read live. Only the story around it needed correcting.

    REOPENING IS TOTAL, NOT QUANTITY-ONLY. Nothing here is per-row: when the stamp clears,
    the whole entry screen comes back with its picker, so the designer can add an item that
    was never on the sheet. That is the point — 14 of the 16 error categories map to a redo
    set containing REDO_BOQ, and the two BOQ-specific ones (`boq_quantity`,
    `boq_specification`) are precisely the failures that may need a NEW line rather than a
    corrected number. Restoring only the quantity fields would leave the designer unable to
    fix the thing they were failed for.

    A REJECTION THAT WAS NOT ABOUT THE BOQ LEAVES IT FROZEN, and that is deliberate rather
    than a gap. Part 9.1 scopes rework: `_carry_forward_artifacts()` carries the completion
    stamp to the new attempt when REDO_BOQ is not in the reviewer's redo set. Only
    `drawing_incomplete` does that, and a designer redoing a drawing has not been asked to
    touch the bill. Reopening it anyway would overrule the reviewer's own scoping.

    Reverse relations only, keeping this module import-free like the rest of it.

    ALWAYS FALSE FOR RESIDENTIAL, structurally: a DesignAssignment only ever exists on an
    OPEX site (design_views._opex_site 404s everything else), so a Residential project has
    no `design_assignment` and returns at the first guard. That is what makes it safe to
    AND this term into the shared boq_detail write gate.
    """
    if project is None:
        return False
    assignment = getattr(project, 'design_assignment', None)
    if assignment is None or not assignment.current_attempt_number:
        return False
    return assignment.attempts.filter(
        attempt_number=assignment.current_attempt_number,
        boq_submitted_at__isnull=False,
    ).exists()


# Roles who may read the per-user status report — every individual's task workload and
# whether they logged in. Deliberately NOT PORTFOLIO_VIEW_ROLES: that set contains
# Finance and SCM, whose portfolio-wide remit is over PROJECTS, not over their
# colleagues. This report is about people, and seeing every project is not a reason to
# see every person's login and workload.
#
# Kept as its own frozenset for exactly the reason BOQ_PORTFOLIO_READ_ROLES is
# (permissions.py:156-159): so that widening one visibility can never silently widen
# another as a side effect. Adding a role to PORTFOLIO_VIEW_ROLES must not hand out
# per-person surveillance by accident.
USER_STATUS_REPORT_ROLES = frozenset({'CEO', 'Admin', 'System Admin'})


def can_view_user_status_report(user):
    """Who may see per-user task and login counts for every user.

    True for CEO, Admin and System Admin only (USER_STATUS_REPORT_ROLES). This is not a
    project-scoped question — there is no project argument — so it takes the user alone.

    The `getattr` guard mirrors every other helper in this module: a superuser created
    via `createsuperuser` may have no UserProfile, and a user with no profile holds no
    role and therefore no access.
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return profile.role in USER_STATUS_REPORT_ROLES


# Who may open a list that itemises a CEO dashboard figure: today the overdue-task list
# behind the Tasks card's "Overdue" number. The dashboard's own audience, because every
# row is a task that number already counted for them: CEO, plus Admin and System Admin
# (execution-model §2 D-4, the administrative roles are unrestricted).
#
# Its own frozenset, like USER_STATUS_REPORT_ROLES above: Finance and SCM read the
# portfolio (PORTFOLIO_VIEW_ROLES) but not the CEO dashboard, and widening that set must
# not open this list.
#
# dashboard_ceo and dashboard_ceo_tender_sites still name the same three roles in their
# own decorators; they predate this set and were not changed when it was added.
CEO_DASHBOARD_ROLES = frozenset({'CEO', 'Admin', 'System Admin'})


def user_can_view_ceo_dashboard_lists(user):
    """True for CEO, Admin and System Admin (CEO_DASHBOARD_ROLES); False for everyone
    else and for a user with no UserProfile. Not project-scoped: the lists are
    portfolio-wide, as the dashboard they itemise is."""
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return profile.role in CEO_DASHBOARD_ROLES


# Who may CHANGE a site's PM — replace one PM with another (rulings PM-7, narrowed by
# Q3 to Admin only). Not System Admin: subadmin_projects stays first-assignment only, so
# System Admin can fill an empty seat but never take one from a PM. Not the PM, a
# coordinator, Finance or SCM: a change moves the outgoing PM's open tasks (PM-4) and
# drops their access to the site, which is an organisational decision, not a project one.
#
# A FIRST assignment is not gated here: a PM creating a project and the Zoho webhook (no
# user at all) both fill an empty seat, and their own views decide who may do that.
# site_pm.change_site_pm() asks this only when the site already has a PM.
SITE_PM_CHANGE_ROLES = frozenset({'Admin'})


def can_change_site_pm(user):
    """True for Admin (SITE_PM_CHANGE_ROLES); False for everyone else and for a user
    with no UserProfile. Not project-scoped: Admin may change the PM on any site the
    chokepoint's own status rule (PM-1) allows."""
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return profile.role in SITE_PM_CHANGE_ROLES


# Who may read the reviewer-correction trail on a BOQ's history page — who changed which
# quantity on somebody else's bill, and when.
#
# ITS OWN FROZENSET, for exactly the reason USER_STATUS_REPORT_ROLES is its own and not
# PORTFOLIO_VIEW_ROLES: so widening one visibility can never silently widen another.
# BOQ_PORTFOLIO_READ_ROLES admits SCM, whose portfolio-wide remit is over the QUANTITIES
# they will order — not over which of two reviewers overruled the other on the way there.
#
# NOT THE PM AND NOT THE DESIGNER, deliberately, and the designer's exclusion is the
# load-bearing one: this trail is an audit record and NOT designer rework accounting (prior
# decision). Putting it on the designer's own screen is how it starts being read as a tally
# against them.
BOQ_CORRECTION_AUDIT_ROLES = frozenset({'CEO', 'Admin', 'System Admin'})


def can_view_boq_corrections(user):
    """Who may see the reviewer-correction trail on a BOQ.

    Takes the user alone, not a project: it is a question about a role's remit, and the
    per-BOQ read gate (user_can_view_project_boq) is ANDed at the caller — this can only
    narrow who reaches the trail, never widen who reaches the BOQ.
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return profile.role in BOQ_CORRECTION_AUDIT_ROLES


# Who may create, edit and deactivate warehouses (StockLocation rows) and name their
# keeper.
#
# ITS OWN FROZENSET, NOT PORTFOLIO_VIEW_ROLES, for the reason the two above are their
# own: so widening one authority can never silently widen another. PORTFOLIO_VIEW_ROLES
# is a READ remit over projects and holds CEO and Finance, neither of whom runs the
# stores; this set is a WRITE remit over reference data every challan points at, and
# holds System Admin, who that set does not. The overlap (SCM, Admin) is coincidence,
# not derivation.
#
# MAINTAINING A WAREHOUSE IS NOT KEEPING ONE. Nothing here reads `keeper` or
# `is_warehouse_keeper`, and naming someone keeper on this screen grants them nothing
# they did not already have.
STOCK_LOCATION_ADMIN_ROLES = frozenset({'Admin', 'System Admin', 'SCM'})


def user_can_manage_stock_locations(user):
    """Who may maintain the warehouse list: add, edit, deactivate, reactivate.

    Takes the user alone — warehouses serve every site, so there is no project to scope
    to. Same `getattr` guard as every helper in this module: no profile, no role, no
    access.
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return profile.role in STOCK_LOCATION_ADMIN_ROLES


# Who may open the vendor master list. Extracted verbatim from vendor_list's former
# inline check, `profile.role not in ('SCM', 'Admin')`: the same two roles, no more.
# System Admin is NOT here, unlike STOCK_LOCATION_ADMIN_ROLES; the two are separate
# sets so that one cannot widen the other.
VENDOR_LIST_ROLES = frozenset({'SCM', 'Admin'})


def user_can_view_vendor_list(user):
    """Who may open vendor_list. Also drives the Vendors entry in the navbar's
    Masters menu, so the link and the view cannot disagree.

    vendor_add, vendor_edit and vendor_toggle_status still carry their own inline copy
    of the same role pair; they were out of scope for this change.
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return profile.role in VENDOR_LIST_ROLES


def project_managers(project):
    """
    Return the list of UserProfiles with PM-level authority on `project`:
    the assigned PM plus every active Project Coordinator, deduplicated, PM first.

    Use this everywhere a notification currently targets `project.assigned_pm`, so
    coordinators receive the same operational notifications as the PM. Returns an
    empty list if there is no PM and no coordinators.
    """
    managers = []
    seen = set()
    pm = project.assigned_pm
    if pm is not None:
        managers.append(pm)
        seen.add(pm.pk)
    for coord in project.coordinators.filter(is_active=True):
        if coord.pk not in seen:
            seen.add(coord.pk)
            managers.append(coord)
    return managers


def site_assigned_pm(project):
    """
    Return the site's assigned PM alone, or None when there is none or they are
    deactivated (profile or login).

    NOT project_managers(): the attendance alert (ATT-B4 ruling 4) is for the PM only, so
    coordinators are left out on purpose. The caller select_related()s
    'assigned_pm__user' so a list of sites costs no query per site.
    """
    pm = project.assigned_pm
    if pm is None or not (pm.is_active and pm.user.is_active):
        return None
    return pm


# ---------------------------------------------------------------------------
# Site QA/QC engineer — closeout step 3 (CL-9, CL-A, CL-D)
#
# One active SiteQaqcAssignment per OPEX site names the person who signs off that
# site's work. The assignment, not the `is_qaqc` flag, is the authority (CL-D).
#
# ONE READING OF THE ROW, ONE AUTHORITY HELPER. site_qaqc_engineer_id() is the only
# code that reads "the site's active assignment"; user_is_site_qaqc() is the only code
# that turns it into authority. Its readers are user_can_view_project() (view),
# user_can_approve_task() (approve / reject) and task_has_independent_approver() (the
# approver pool). qaqc_engineer_projects_q() is the queryset form of the same rule, for
# list views (G95), pinned to user_is_site_qaqc() case for case. The CL-A refusals in the task-assignment paths go through
# qaqc_engineer_assignment_refusal(), which reads site_qaqc_engineer_id() directly,
# because they ask about a person being GIVEN work, not about the person asking.
# ---------------------------------------------------------------------------

# The roles a site's QA/QC engineer may hold (CL-9, amended in closeout spec v2.4). THE
# ONE PLACE this role rule is written: eligibility, the stale flag, the authority helper,
# the view grant and the "effective engineer" reads all use this set, so a role is never
# eligible to be named but refused as soon as it acts. A change of role WITHIN the set
# keeps an assignment live; a change out of it makes the row stale (CL-J).
QAQC_ENGINEER_ROLES = frozenset({'Site Engineer', 'PM', 'Project Coordinator'})

# Task.SITE_ENGINEER's value: the one task role a site's QA/QC engineer may never hold
# there (CL-A v2.5). Written as the literal because this module imports no models (see
# the note at the top); tests_qaqc_assignment pins it equal to Task.SITE_ENGINEER.
SITE_ENGINEER_TASK_ROLE = 'Site Engineer'


def site_qaqc_engineer_id(project):
    """Return the UserProfile pk of `project`'s active QA/QC engineer, or None.

    OPEX only: any other project type answers None WITHOUT a query, so Residential
    and CAPEX pages pay nothing for this feature. The writer refuses non-OPEX sites,
    so a row can never exist for one; the short-circuit is about cost, not safety.

    "Active" is `ended_at IS NULL`, the same condition the partial unique constraint
    `uniq_site_qaqc_active` enforces, so there is at most one row to read.
    """
    if project is None or project.project_type != 'OPEX':
        return None
    return (project.qaqc_assignments
            .filter(ended_at__isnull=True)
            .values_list('engineer_id', flat=True)
            .first())


def user_is_site_qaqc(user, project):
    """Return True if `user` is `project`'s assigned QA/QC engineer and may act as one.

    Three terms, all required:
        - an active SiteQaqcAssignment on `project` naming this user;
        - the user STILL holds a role in QAQC_ENGINEER_ROLES (CL-9, CL-J);
        - the user's profile is active.

    THE SAME GRANT WHATEVER THAT ROLE IS (CL-I). A PM or Project Coordinator named on a
    site they do not manage gets exactly what a Site Engineer gets there; their own
    role's content stays behind user_can_manage_project().

    WHY ROLE AND ACTIVE ARE RE-CHECKED HERE. The assignment row is not ended when the
    person's role changes or their profile is deactivated (the row is history, and
    the PM decides who replaces them). Checking here means access stops at that moment
    with no write anywhere, and the site card flags the stale row for the PM. Fail
    closed: a stale assignment grants nothing.

    `User.is_active` is not checked: every caller but task_has_independent_approver()
    reaches this through `request.user`, which Django has already refused if inactive,
    and that one filters both flags on its candidates itself.

    One query (via site_qaqc_engineer_id) for an active profile in QAQC_ENGINEER_ROLES on
    an OPEX site; none otherwise.
    """
    profile = getattr(user, 'profile', None)
    if profile is None or project is None:
        return False
    if profile.role not in QAQC_ENGINEER_ROLES or not profile.is_active:
        return False
    return site_qaqc_engineer_id(project) == profile.pk


def qaqc_engineer_projects_q(profile, prefix=''):
    """Return the Q() selecting the projects where `profile` is the QA/QC engineer and may
    act as one: the QUERYSET form of user_is_site_qaqc(), as manageable_projects_q() is of
    user_can_manage_project().

    `prefix` is the ORM path from the model being filtered to Project, including its
    trailing '__': '' for Project, 'phase__project__' for Task.

    WHY THIS EXISTS (G95). A PM or coordinator who is a site's QA/QC engineer may hold its
    tasks (CL-A v2.5), and their dashboard and drill-down must list those tasks without
    loading every project to ask user_is_site_qaqc() one at a time.

    INVARIANT: for every profile and project, a project matches here exactly when
    user_is_site_qaqc() is True for it: an active assignment naming the profile, an OPEX
    project, a role in QAQC_ENGINEER_ROLES and an active profile.
    tests_g95_held_tasks.QaqcEngineerProjectsQTests pins the two case for case. If one
    changes, change the other in the same edit.

    THE ASSIGNMENT IS A SUBQUERY, NOT A JOIN, so the Q is safe inside an OR. A join on
    `qaqc_assignments` returns one row per assignment, ended ones included, so a task on a
    site with two historical rows would count twice beside a managed-project leg.

    The role and active terms are decided in Python, as user_is_site_qaqc() decides them:
    an ineligible profile gets a Q that matches nothing.
    """
    if profile is None or profile.role not in QAQC_ENGINEER_ROLES or not profile.is_active:
        return Q(**{f'{prefix}pk__in': []})
    return Q(**{
        f'{prefix}project_type': 'OPEX',
        f'{prefix}pk__in': (profile.qaqc_site_assignments
                            .filter(ended_at__isnull=True)
                            .values('project_id')),
    })


def qaqc_engineer_assignment_refusal(assignee_profile, project, task_role):
    """Return the refusal message if `assignee_profile` may not be given a task of
    `task_role` on `project` because they are its QA/QC engineer, else None (CL-A, the
    other end).

    CL-A v2.5: the QA/QC engineer may hold the site's tasks of any role EXCEPT Site
    Engineer. Keyed on the task's ROLE, never on whether a checklist resolves: the
    checklist link is not stored on the task and can be added later (the 26 Oct audit),
    while checklists exist only on Site Engineer tasks today. The assign screen refuses an
    engineer who already holds a Site Engineer task; this refuses the reverse — handing
    one to the engineer after they were assigned. Refused, not warned: the PM ends or
    replaces the QA/QC assignment first.

    Asked by every path where a PERSON picks the assignee: task_assign (and its HTMX
    modal), TaskAddForm.clean(), duplicate-for-locations and TaskAdminForm. NOT by
    utils.assign_task_to() / assign_tasks_to(): that chokepoint is check-free by
    design, the activation bulk paths it serves assign only the site's own PM (whom CL-A
    keeps from ever being its QA/QC engineer) and Finance (not in QAQC_ENGINEER_ROLES),
    and a raise inside activation's atomic block would surface as a 500 rather than a
    message.

    Any role: the row is read as stored, so an engineer whose role has since changed
    is still refused while the row is active — the PM sees the card's stale flag and
    ends it first. None, with no query, for an unassigned task (`assignee_profile`
    None), for any task role but Site Engineer, and for any non-OPEX project.
    """
    if assignee_profile is None or task_role != SITE_ENGINEER_TASK_ROLE:
        return None
    if site_qaqc_engineer_id(project) != assignee_profile.pk:
        return None
    name = assignee_profile.user.get_full_name() or assignee_profile.user.username
    return (f"{name} is this site's QA/QC engineer, so cannot hold its Site Engineer "
            f"tasks. End or replace that assignment first.")


def qaqc_engineer_holds_task(project, task):
    """True if `task` is held by `project`'s active QA/QC engineer (CL-A v2.5).

    The one test behind "makes no approval or rejection decision on a task they hold"
    and "is not in the approver pool for a task they hold". The row is read as stored
    (site_qaqc_engineer_id), any role, like the assignment refusal: a stale engineer
    still holding the task is still the person who did the work. No query for an
    unassigned task or a non-OPEX site; one otherwise.
    """
    if task is None or task.assigned_to_id is None:
        return False
    return site_qaqc_engineer_id(project) == task.assigned_to_id


def qaqc_engineer_on_site_engineer_task(user, task, project):
    """True if `task` is a Site Engineer task and `user` is `project`'s QA/QC engineer
    (CL-L, ruling F1): they may not change its status, answer its checklist or submit it
    for approval, whatever seat they hold.

    WHY THIS EXISTS. Since v2.6 a coordinator may be the site's engineer, and every
    manager gate admits a coordinator to every task on the site before any role match.
    Without this the person checking the Site Engineer work on a visit could have
    recorded it. Asked BEFORE the manager arm by each gate, the pattern of
    user_can_rectify_punch_point(). Due date and assignment are planning, not doing the
    work, and stay open to them.

    Keyed on the task's role, as CL-A v2.5 is. The row is read as stored, any role, like
    qaqc_engineer_assignment_refusal(): a refusal fails closed, so a stale engineer
    keeps the bar until the PM ends the row. No query for any other task role or a user
    with no profile; one (none off OPEX) for a Site Engineer task.

    The answer is qaqc_engineer_refused_task_role() compared with the task's role, so a
    page that already holds the engineer id draws its rows from the same rule (G103).
    """
    if task is None or task.assigned_role != SITE_ENGINEER_TASK_ROLE:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return (qaqc_engineer_refused_task_role(profile, site_qaqc_engineer_id(project))
            == task.assigned_role)


def qaqc_engineer_refused_task_role(profile, engineer_id):
    """The task role whose work `profile` is refused as the site's QA/QC engineer
    (CL-L, F1): SITE_ENGINEER_TASK_ROLE when `profile` is the engineer named by
    `engineer_id` (site_qaqc_engineer_id(), or the same active row read another way),
    else None. No query: the caller has the engineer id.

    THE PURE HALF OF qaqc_engineer_on_site_engineer_task(), which asks it. It exists so
    project_overview (from the engineer id it has already read) and the HTMX row redraws
    (views._task_row_context, one read) can hide the row controls that predicate
    refuses (G103) without a query per row: the row compares its task's role with this.
    tests_qaqc_coordinator_engineer.RowControlTests pins the page and the redraws against
    the predicate.
    """
    if profile is None or engineer_id is None or engineer_id != profile.pk:
        return None
    return SITE_ENGINEER_TASK_ROLE


def qaqc_engineer_manager_refusal(profile, project, seat):
    """Return the refusal message if `profile` may not take `seat` on `project` because
    they are its QA/QC engineer, else None (CL-H).

    ONLY THE PM SEAT IS ASKED NOW (CL-L, v2.6): a coordinator may be the site's
    engineer, in either order, so assign_coordinators() no longer calls this. `seat`
    stays a parameter because it is the word in the message.

    CL-A keeps the site's PM from being named its QA/QC engineer; this is the other end
    — the engineer being made its PM afterwards. Asked by change_site_pm() (and so by
    hand_over_sites()) under the project row lock that qaqc_views.assign_site_qaqc()
    also takes, so neither order can slip past the other.

    Reads the row as stored, any role, like qaqc_engineer_assignment_refusal(): a stale
    row is still refused until the PM ends it. None, with no query, for a non-OPEX site.
    """
    if profile is None or site_qaqc_engineer_id(project) != profile.pk:
        return None
    name = profile.user.get_full_name() or profile.user.username
    return (f"{name} is this site's QA/QC engineer, so cannot be its {seat}. "
            f"End the QA/QC assignment first.")


# ---------------------------------------------------------------------------
# Two-step task completion (2.1) — OPEX and CAPEX (uses_two_step_completion)
#
# TWO AUTHORITIES, TWO PREDICATES, AND THEY MUST NOT COLLAPSE INTO ONE. The whole
# point of a two-step completion is that the hand that does the work is not the
# hand that signs it off, so "may submit" and "may approve" are separate questions
# with deliberately different answers. A single `user_can_act_on_approval()` would
# make the PM's dual membership invisible and would make widening one side silently
# widen the other.
#
# THE PM IS IN BOTH SETS, BUT NOT FOR THE SAME TASK. A PM may submit a task and a
# PM may approve one; the same PM may not do both to the same task, nor give a
# verdict on a task assigned to them that somebody else submitted (G85). Those
# refusals are NOT here — they live in `task_approve` and `task_reject`, because
# each is a fact about one task's current submission (which changes as the task is
# rejected and resubmitted by different people) rather than about who holds
# authority on the project. See the
# note at the check itself for why keeping the two apart matters: this predicate
# is also what the screen asks to decide whether to offer a verdict at all, and it
# is shared with REJECT, where withdrawing your own submission is legitimate.
#
# SCOPE IS NOT DECIDED BY THE AUTHORITY HELPERS. They answer "does this person hold
# the authority", not "does this project use two-step" — that is a property of the
# RULE, answered by uses_two_step_completion() alone and asked by the rung in
# `_apply_task_status_change()` and the view gates before either is called. Mixing
# it in would give two places to read the scope from.
# ---------------------------------------------------------------------------

def uses_two_step_completion(project):
    """Return True if tasks on `project` finish by submit -> approve (2.1), not by a
    direct Done: OPEX and CAPEX (CAPEX-2). Residential keeps one-step completion.

    THE SINGLE AUTHORITY FOR THE SCOPE. Every two-step condition (the Done rung, the
    approval endpoints' eligibility, the row and panel flags, the open-points badge)
    reads this and none tests project_type itself, so widening or narrowing the rule
    is one edit here. Before CAPEX-2 each of those sites wrote `== 'OPEX'` inline.

    Says nothing about WHO may submit or approve (the helpers below) and nothing
    about mirrors, which every caller still refuses on its own terms. The per-site
    QA/QC engineer stays OPEX-only (site_qaqc_engineer_id): on CAPEX the approver
    pool is the PM, the coordinators and legacy is_qaqc holders.
    """
    return project is not None and project.project_type in ('OPEX', 'CAPEX')


def user_can_submit_task_for_approval(user, task, project):
    """
    Return True if `user` may submit `task` on `project` for approval.

    The assigned engineer OR PM-level authority on the project. `task.assigned_to`
    and not the ROLE, because submitting is a claim about work this specific person
    did — a second site engineer holding the same role did not do it and has nothing
    to attest to. That is the same user-level rule `task_detail_status_update`
    already applies to the status control on the very same screen.

    PM authority comes through user_can_manage_project(), so a Project Coordinator
    is admitted alongside the assigned PM exactly as everywhere else in this module.

    Except the site's QA/QC engineer on a Site Engineer task (CL-L, F1), refused first.
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    # Only the people who did or own the work may offer it; the site's checker may not
    # offer Site Engineer work for approval, even from a coordinator seat (CL-L).
    if qaqc_engineer_on_site_engineer_task(user, task, project):
        return False
    if task.assigned_to is not None and task.assigned_to == profile:
        return True
    return user_can_manage_project(user, project)


def user_can_approve_task(user, project):
    """
    Return True if `user` may approve or reject a submitted task on `project`.

    Three arms, in this order of precedence:

        1. PM-level authority on the project (user_can_manage_project)
        2. the site's assigned QA/QC engineer (user_is_site_qaqc) — closeout step 3
        3. the QA/QC capability flag plus visibility of the project (legacy, below)

    ARM 2 IS WHERE QA/QC AUTHORITY NOW COMES FROM (CL-D). The assignment names one
    engineer for one site, so it is scoped by construction: no visibility term is
    needed or wanted, because the assignment is itself what grants the visibility.

    ARM 3 IS LEFT EXACTLY AS IT WAS (Q-0). UserProfile.is_qaqc is a PORTFOLIO-WIDE
    boolean; read on its own it would let one holder sign off work on every site in
    the company, so it is ANDed with user_can_view_project() to scope it to sites the
    person already reaches. Q-0 found nobody holds it in production and that it cannot
    work under CL-A (a Site Engineer sees a site only by holding a task there); it
    stays untouched until a later decision retires or repurposes it, and the
    walkthrough seed and two-step test fixtures still rely on it.

    Precedence matters only for reading: the arms are OR'd, so the order changes no
    answer. Arm 2 sits before arm 3 so the assigned engineer pays one query, not the
    task-holding query user_can_view_project() would ask first.

    No `task` argument: approval authority is a property of the project and the
    person, identical for every task on it. The per-task questions — is this thing
    actually submitted, and is the person asking the one who submitted it or the one
    it is assigned to (G85) — are state, not permission, and are asked by
    `task_approve` and `task_reject`.
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    # Only the site's managers, its assigned QA/QC engineer, or a legacy is_qaqc holder
    # who can see the site may sign off work; everyone else, the engineer who did the
    # work included, is refused so a completion always carries a second signature.
    if user_can_manage_project(user, project):
        return True
    if user_is_site_qaqc(user, project):
        return True
    return bool(profile.is_qaqc) and user_can_view_project(user, project)


def task_has_independent_approver(project, submitter_profile, *, engineer_holds_task=False,
                                  assignee_id=None):
    """
    Return True if at least one ACTIVE user OTHER THAN `submitter_profile` and the task's
    assignee passes `user_can_approve_task()` for `project`.

    `assignee_id`: the UserProfile pk the task is assigned to, or None (G85, rule R-c).
    The assignee is left out of the pool because task_approve and task_reject refuse them
    a verdict on a task somebody else submitted; counting them would queue that
    submission for a signature that can never come. So a coordinator submitting a
    PM-held task on a site with no other approver self-certifies, and a PM submitting a
    coordinator-held one likewise, instead of deadlocking. When the assignee IS the
    submitter, dropping them changes nothing, which is why a sole approver submitting
    their own task still self-certifies.

    `engineer_holds_task`: the task being submitted is held by the site's QA/QC engineer
    (qaqc_engineer_holds_task()). That engineer is then left out of the pool (CL-A v2.5):
    task_approve and task_reject refuse them on a task they hold, so counting them would
    queue a PM's submission for a signature that can never come. With them out, a PM
    submitting such a task on a site with no coordinator self-certifies (ruling Q3).
    `assignee_id` covers this case too (the engineer is then the assignee), and the views
    pass that instead; the keyword stays because tests_qaqc_engineer_tasks asks it by
    name (G85 build, B3: the engineer path is kept separate).

    This is the question `task_approve`'s self-approval guard creates and never
    answers: that guard refuses the submitter, and on a project whose only approver
    IS the submitter it therefore refuses everybody. Verified on production 20 Sep
    2026 — nought `is_qaqc` holders company-wide and nought OPEX projects with a
    coordinator, so every OPEX project's approver pool was exactly its assigned PM
    and every PM submission deadlocked. Answering it here lets
    `task_submit_for_approval` complete such a task as self-certified instead.

    THE TRIGGER IS THE EMPTY POOL, NOT A ROLE. Nothing in this function looks at who
    the submitter is or what they do — a PM submitting their own task, a PM
    submitting on an engineer's behalf and an engineer on a site whose PM has been
    deactivated all reach the same answer by the same route. A "skip the step when
    the assignee is the PM" rule was considered and rejected: it would have been a
    second, role-shaped copy of the authority model, true today only because the
    pool happens to be one person.

    IT CANNOT DRIFT FROM `user_can_approve_task()`, BY CONSTRUCTION. The set built
    below is a CANDIDATE set, not an answer: it exists only to bound the number of
    users this has to ask about, and every candidate is then put through
    `user_can_approve_task()` itself. Widening or narrowing that predicate changes
    this function's result with no edit here. What the candidate set must stay is a
    SUPERSET of everyone the predicate admits, and it is exactly that by reading the
    predicate's own three arms: `user_can_manage_project()` admits the assigned PM and
    this project's coordinators, the second arm admits the site's assigned QA/QC
    engineer (closeout step 3), and the third admits `is_qaqc` holders. Should a
    fourth ever be added to `user_can_approve_task()`, it must be added to the
    candidate set here too — that is the one coupling, and it is stated rather than
    hidden.

    THE QA/QC ENGINEER COUNTS (closeout step 3). Before the assignment existed this
    pool read only `is_qaqc` holders, so a site WITH an assigned engineer still looked
    approver-less and a PM submitting there self-certified. Counting the engineer here
    is what makes that PM's submission wait for the engineer's signature instead.

    ACTIVE ON BOTH MODELS. `UserProfile.is_active` is the portal's soft
    deactivation and `User.is_active` is Django's login gate; a person switched off
    by either cannot sign anything, so counting them would hand the site an approver
    who can never arrive. This is the only term NOT delegated to the predicate,
    which has no opinion on deactivation because every other caller reaches it
    through `request.user` and Django has already refused an inactive login.

    NO MODEL IMPORT, deliberately — see the note at the top of this module. The
    `UserProfile` class is reached through `project.coordinators.model`, the target
    of the relation, so this module stays free of the circular imports that the
    no-model-imports rule exists to prevent.
    """
    candidates = _approver_candidates(project, submitter_profile, engineer_holds_task,
                                      assignee_id)
    if candidates is None:
        return False
    for candidate in candidates:
        if user_can_approve_task(candidate.user, project):
            return True
    return False


def _approver_candidates(project, submitter_profile, engineer_holds_task, assignee_id):
    """The CANDIDATE set behind task_has_independent_approver() and
    _independent_approver_pks(): active profiles that might pass user_can_approve_task(),
    minus the submitter and the assignee. None (no query beyond the reads below) when
    nobody is left. One copy, so the early-exit answer and the full set read the same
    people; the docstring above says what each term is for."""
    if project is None:
        return None

    user_profile_model = project.coordinators.model

    candidate_pks = set()
    # Read from the FK id, not `project.assigned_pm`, so an unset PM costs no query.
    if project.assigned_pm_id is not None:
        candidate_pks.add(project.assigned_pm_id)
    candidate_pks.update(project.coordinators.values_list('pk', flat=True))
    # The site's assigned QA/QC engineer (arm 2). Read through the same row reader
    # user_is_site_qaqc() uses; the predicate below still decides whether they count
    # (an engineer whose role has since changed is a candidate and is refused there).
    # For a task the engineer holds they are out of its pool (CL-A v2.5): dropped below,
    # after every source that could add them, because since CL-L the coordinators read
    # above can (F2).
    qaqc_engineer_id = site_qaqc_engineer_id(project)
    if qaqc_engineer_id is not None and not engineer_holds_task:
        candidate_pks.add(qaqc_engineer_id)
    candidate_pks.update(
        user_profile_model.objects.filter(is_qaqc=True).values_list('pk', flat=True)
    )

    # The whole point of the function: the submitter is not their own second
    # signature. Dropped from the CANDIDATES rather than tested inside the loop, so
    # a project whose only approver is the submitter does not even reach the
    # predicate.
    if submitter_profile is not None:
        candidate_pks.discard(submitter_profile.pk)
    if engineer_holds_task and qaqc_engineer_id is not None:
        candidate_pks.discard(qaqc_engineer_id)
    # Nor is the assignee a second signature on their own task (G85): the verdict
    # endpoints refuse them, so they are dropped here by the same token.
    if assignee_id is not None:
        candidate_pks.discard(assignee_id)

    if not candidate_pks:
        return None

    return (
        user_profile_model.objects
        .filter(pk__in=candidate_pks, is_active=True, user__is_active=True)
        .select_related('user')
    )


def _independent_approver_pks(project, submitter_profile):
    """Every active profile other than `submitter_profile` that passes
    user_can_approve_task() on `project`, as a set of pks: task_has_independent_approver()
    without its early exit, so one read answers it for any assignee by set difference
    (user_may_self_certify_by_assignee). Same candidates, same predicate."""
    candidates = _approver_candidates(project, submitter_profile, False, None)
    if candidates is None:
        return set()
    return {c.pk for c in candidates if user_can_approve_task(c.user, project)}


def user_may_self_certify(user, project, *, engineer_holds_task=False, assignee_id=None):
    """
    Return True if `user` submitting a task on `project` would COMPLETE it under
    their own name rather than queue it for someone else's signature.

    TWO TERMS, AND BOTH ARE NECESSARY:

        user_can_approve_task(user, project)              — they hold the signature
        not task_has_independent_approver(project, ...)   — nobody else does

    THE FIRST TERM IS THE ONE THIS FUNCTION EXISTS FOR. Self-certification collapses
    two signatures into one; it can only do that for somebody who was entitled to
    give the second one. Without this term an empty pool promoted WHOEVER happened
    to be submitting — on a site whose PM had been deactivated, a site engineer
    self-certified their own work, which is not one person doing two jobs but a
    person doing a job that was never theirs. That case now takes the ordinary path
    and waits at "Awaiting approval" for a manager who must be reassigned; see the
    departed-PM entry in the deferred log.

    SO AN EMPTY POOL NO LONGER IMPLIES SELF-CERTIFICATION, and the two helpers stay
    separate for that reason. `task_has_independent_approver()` answers a question
    about the PROJECT ("is there a second signature available"), which the deferred
    work on departed PMs will want on its own to warn about sites that have no
    active approver at all. This answers a question about a PERSON on that project,
    and only this one may relabel a button or complete a task.

    ONE FUNCTION, THREE CALLERS, DELIBERATELY. `task_submit_for_approval` decides
    with it, and `_task_approval_context()` and `_phase_list_two_step()` label the
    button with it. A button that offered to complete a task the endpoint would
    merely queue — or the reverse — is the one failure this feature cannot have,
    because it would take a completion under someone's name while the control they
    pressed said it was asking for review. Reassembling the two terms at each site
    is exactly how that drift starts, so they are assembled once, here.

    `assignee_id` and `engineer_holds_task` are passed straight to
    task_has_independent_approver(): the task's assignee is not in its pool (G85), and
    nor is the site's QA/QC engineer on a task they hold (CL-A v2.5). The views pass the
    assignee, which covers the engineer too; the answer is therefore per assignee, and
    the per-page builder asks once per distinct assignee among its rows.

    THE SITE'S QA/QC ENGINEER NEVER SELF-CERTIFIES (CL-A v2.5, ruling Q4). They make no
    approval decision on a task they hold, so their own work waits for another
    signature. Since CL-L they may also be a coordinator and so submit tasks they do not
    hold (never a Site Engineer task, F1); those wait too, kept by ruling F3 even where
    nobody else can sign (EXECUTION_MODULE_DEFERRED.md G101).
    """
    profile = getattr(user, 'profile', None)
    if profile is None or not _holds_self_certifying_signature(user, project):
        return False
    return not task_has_independent_approver(project, profile,
                                             engineer_holds_task=engineer_holds_task,
                                             assignee_id=assignee_id)


def _holds_self_certifying_signature(user, project):
    """The person half of user_may_self_certify(), shared with its per-page form so the
    two cannot assemble it differently."""
    # Cheap term first, and it is also the one that refuses most callers: every site
    # engineer on a healthy project fails here without the pool ever being built.
    if not user_can_approve_task(user, project):
        return False
    # Only an approver who is not the site's QA/QC engineer may sign their own
    # submission off; the engineer's own work always goes to a second person (Q4).
    return not user_is_site_qaqc(user, project)


def user_may_self_certify_by_assignee(user, project, assignee_ids):
    """user_may_self_certify() for several assignees at once: {assignee pk: answer}.

    THE PER-PAGE FORM (G85). The answer depends on the task's assignee, and a phase list
    has several. Asking user_may_self_certify() once per assignee rebuilds the pool each
    time, so a page grew by a pool read for every new assignee on it. Here the person
    half is asked once and the pool is read once, in full (_independent_approver_pks),
    and each assignee's answer is whether anybody is left once they are taken out: the
    same candidates and the same predicate, without the early exit. None as an assignee
    (an unassigned task) takes nobody out.

    The pool is read even for an empty `assignee_ids`, as the per-page call before G85
    always was: the page's cost stays the same whether or not a row offers the button,
    rather than stepping up when the first task goes In Progress.
    """
    assignee_ids = list(assignee_ids)
    profile = getattr(user, 'profile', None)
    if profile is None or not _holds_self_certifying_signature(user, project):
        return dict.fromkeys(assignee_ids, False)
    pool = _independent_approver_pks(project, profile)
    return {assignee_id: not (pool - {assignee_id}) for assignee_id in assignee_ids}


def user_can_waive_punch_point(user, project):
    """
    Return True if `user` may waive a punch point on `project` — accept a recorded
    defect and let the site proceed with it.

    PM-LEVEL AUTHORITY ONLY. This is deliberately NARROWER than
    `user_can_approve_task()` above, and the difference is the entire point of
    B-12: the QA/QC holder is the person who RAISES the defect (a rejection creates
    the punch point), so letting the same capability wave it away would make the
    record self-cancelling — the one signature that is supposed to cost something
    would be available to the person who wrote the finding. A user holding
    `is_qaqc` and nothing else is refused here even though the same user may reject
    the very task the punch point hangs off.

    B-12 also settles what is NOT here: no severity threshold above which a waiver
    needs more authority, and no second signature. One PM, one reason, recorded.
    When a threshold arrives it belongs in this function and nowhere else.

    Routed through `user_can_manage_project()` like every other PM-ownership check
    in this module, so the assigned PM and a Project Coordinator on the project are
    both admitted — coordinator authority is additive PM authority everywhere else
    in the portal and inventing a second, narrower notion of "PM" here would be the
    only place it means something different.

    EXCEPT THE SITE'S QA/QC ENGINEER (CL-L, v2.6). Since a coordinator may be the site's
    engineer, the manager arm alone would hand the checker the waiver of their own
    findings — the self-cancelling record B-12 refuses. Asked first, so the coordinator
    seat cannot readmit them. The row is read as stored (site_qaqc_engineer_id), any
    role: a refusal fails closed. One query on an OPEX site, none elsewhere.
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    # Only the site's PM-level managers may waive; its QA/QC engineer recorded the
    # finding and may not switch it off, even from a coordinator seat (CL-L).
    if site_qaqc_engineer_id(project) == profile.pk:
        return False
    return user_can_manage_project(user, project)


# ---------------------------------------------------------------------------
# Punch point rectify / re-verify — closeout step 7b (PP-3, PP-4)
#
# Who may act, as a property of the person, the task and the site. What the point
# itself must be (visit-raised, Open / Rectified) and who recorded its latest round
# (go-ahead Q5) are facts about ONE point's current state, so they live with the
# writers in punch_points.py and are re-checked there under the row lock — the same
# split task_approve makes for "nobody approves their own submission".
# ---------------------------------------------------------------------------

def user_can_rectify_punch_point(user, task, project):
    """
    Return True if `user` may mark a QA/QC punch point on `task` Rectified (PP-3).

    The task's assignee, or PM-level authority on the project (the PM and its
    coordinators, through user_can_manage_project).

    THE SITE'S QA/QC ENGINEER IS REFUSED FIRST, whatever else they hold (go-ahead).
    They raised the point and they re-verify it; letting the same person also declare
    it fixed would make the second check a signature on their own claim. Asked before
    the manager arm so a coordinator seat cannot readmit them.
    """
    profile = getattr(user, 'profile', None)
    if profile is None or not profile.is_active:
        return False
    # Only the people who own the work or the site may claim the defect is fixed; the
    # checker (the site's QA/QC engineer) is never one of them, even as a coordinator.
    if user_is_site_qaqc(user, project):
        return False
    if task.assigned_to_id is not None and task.assigned_to_id == profile.pk:
        return True
    return user_can_manage_project(user, project)


def site_has_effective_qaqc(project):
    """Return True if `project` has a QA/QC engineer who can act as one right now.

    "Effective" is the three terms user_is_site_qaqc() asks of the requesting user, asked
    here of the assigned engineer instead: an active assignment row, the engineer's role
    still in QAQC_ENGINEER_ROLES, and their profile active. A stale row (role changed,
    deactivated) grants nothing there, so it must not block the PM fallback here either
    (go-ahead Q4) — otherwise a point on a site whose engineer left could never be
    re-verified.

    OPEX only: no query for any other project type, as with site_qaqc_engineer_id().

    TWIN OF punch_points.effective_qaqc_engineer(), which names the engineer this only
    detects, for the "who acts next" line (closeout 7c). Edit both or neither;
    tests_punch_rectify EffectiveEngineerTwinTests pins them equal.
    """
    if project is None or project.project_type != 'OPEX':
        return False
    return project.qaqc_assignments.filter(
        ended_at__isnull=True,
        engineer__role__in=QAQC_ENGINEER_ROLES,
        engineer__is_active=True,
    ).exists()


def user_can_reverify_punch_point(user, project):
    """
    Return True if `user` may re-verify (accept or reject) a Rectified QA/QC punch point
    on `project` (PP-4).

    The site's effective QA/QC engineer. When there is none — no assignment, or the
    assigned engineer is stale (site_has_effective_qaqc) — the PM or a coordinator.

    NOT the legacy `is_qaqc` flag (go-ahead): re-verification is the independent second
    check of one site, and only the site assignment names who does it (CL-D).

    Whether this person recorded the round being re-verified is the writer's question
    (punch_points.reverify_refusal), not this one's.
    """
    profile = getattr(user, 'profile', None)
    if profile is None or not profile.is_active:
        return False
    # The assigned engineer is the checker whenever one can act; managers re-verify only
    # in their absence, so the PM cannot overrule a working engineer's verdict here.
    if site_has_effective_qaqc(project):
        return user_is_site_qaqc(user, project)
    return user_can_manage_project(user, project)


def user_can_record_cod(user, project):
    """
    Return True if `user` may record or withdraw `project`'s COD (closeout step 4,
    cod_views). Who may OPEN the evidence PDF is a different question — every viewer of
    the site (user_can_view_project, go-ahead Q10).

    PM-LEVEL AUTHORITY ONLY: the site's PM and its active coordinators, through
    `user_can_manage_project()` like every other PM-ownership check here. COD is the
    PM's declaration to the client that the plant is commercially operating, with the
    PM's own note (CL-3); the Site Engineer who commissioned it, the site's QA/QC
    engineer, SCM, Design, Finance and the CEO see the record and cannot make one.

    The site-type and site-state rules (OPEX only, activated, no open punch point) are
    not here: they are the writer's, re-checked under its lock, because they depend on
    rows that can change between the screen and the POST.
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return user_can_manage_project(user, project)


# ---------------------------------------------------------------------------
# O&M Residential (OM-R-B1, rulings RR-2 to RR-4)
# ---------------------------------------------------------------------------

#: The roles that may hold UserProfile.is_om (go-ahead answer 7). The O&M head is a PM
#: (Sayan, pk 73); a coordinator may run O&M too. The Admin form refuses the flag on any
#: other role, and user_is_om() ignores a flag left on after a role change.
OM_HOLDER_ROLES = frozenset({'PM', 'Project Coordinator'})

#: Who may open the O&M Residential list besides the flag holders: the Admin, who sets
#: the flag and may record a handover on any site (B1-P1).
OM_LIST_EXTRA_ROLES = frozenset({'Admin'})


def user_is_om(user):
    """Return True if `user` is the O&M head (RR-4): an active login and profile, a role
    in OM_HOLDER_ROLES, and UserProfile.is_om.

    Blocked: anyone without the flag, an inactive user, and a flag left on a profile
    whose role has since moved outside OM_HOLDER_ROLES (the Departments screens change
    roles without clearing flags, the user_is_finance_head() reasoning). No query beyond
    the profile already on `user`; the flag is read first, so a non-holder pays nothing.
    """
    profile = getattr(user, 'profile', None)
    if profile is None or not getattr(profile, 'is_om', False):
        return False
    profile = _user_and_profile_active(user)
    return profile is not None and profile.role in OM_HOLDER_ROLES


def _om_site_statuses():
    """Project.OM_SITE_STATUSES, read at call time.

    Imported inside the function to avoid a circular import at module level: this module
    imports no models (see the note on its only top-level import), the same reason
    dashboard_live_sites() imports Project at call time."""
    from .models import Project
    return Project.OM_SITE_STATUSES


def om_residential_candidate(project):
    """Return True if `project` is a Residential O&M site (CX-B3 answer 1): Residential,
    not deleted, not a test site, and a status in Project.OM_SITE_STATUSES (Completed).
    The per-site form of om_residential_candidates_q(); the two are one rule and a test
    pins them equal — change both in the same edit.

    THE NAME IS OLDER THAN THE RULE. It reads "O&M site", not "waiting for a handover":
    it decides the O&M head's view grant, equipment editing and raising tickets, which
    must keep working once the handover is recorded. "No active handover record" belongs
    to the O&M list's tabs only (om_residential.om_residential_list).

    Before CX-B3 it was Active plus Plant Commissioning / Customer Handover Done or an
    active record. A site that is Active, In Progress, On Hold, Draft or Cancelled is not
    an O&M site: O&M starts when the PM marks the site Completed (CX9). No query.
    """
    if (project is None or project.project_type != 'Residential' or project.is_deleted
            or project.is_test):
        return False
    return project.status in _om_site_statuses()


def om_residential_candidates_q(prefix=''):
    """The Q() selecting every Residential O&M site — the queryset form of
    om_residential_candidate(), for the O&M list. Columns of the project row only, so
    no join and no .distinct() needed. `prefix` as in manageable_projects_q().
    """
    p = prefix
    return Q(**{f'{p}project_type': 'Residential', f'{p}is_deleted': False,
                f'{p}is_test': False, f'{p}status__in': _om_site_statuses()})


def user_has_om_view_grant(user, project):
    """Return True if `user` holds the O&M view-only grant on `project` (RR-4, T3): the
    O&M head (user_is_om) on a Residential O&M candidate. Read by _project_visibility()'s
    view-only branch and nothing else, so it widens SEEING only: user_works_on_site()
    never asks it, and no work gate (task status, due dates, checklist answers, GRN,
    attendance) opens on it (CL-G). Money, receipts and N/A stay management-gated.

    Blocked: everyone without the flag (no query), and a holder on any other site —
    non-Residential, deleted, a test site, or a Residential site not Completed (CX-B3).
    """
    return user_is_om(user) and om_residential_candidate(project)


def user_can_view_om_residential(user):
    """Return True if `user` may open the O&M Residential list (T5): the O&M head
    (user_is_om) or an active Admin (OM_LIST_EXTRA_ROLES — who sets the flag and may
    record a handover anywhere, B1-P1). Everyone else is blocked: the list is the O&M
    head's work queue, and site managers reach their own sites' handover card from the
    project page."""
    if user_is_om(user):
        return True
    profile = _user_and_profile_active(user)
    return profile is not None and profile.role in OM_LIST_EXTRA_ROLES


def user_can_record_residential_handover(user, project):
    """Return True if `user` may record `project`'s Residential handover (B1-P1).

    Allowed, with an active login and profile: the site's PM or a coordinator
    (user_can_manage_project), the O&M head (user_is_om) on a site they can see through
    the O&M grant or otherwise, and the Admin. Blocked: Site Engineers, BD, Finance, the
    CEO, SCM and Design — the handover is the PM's declaration to the customer and the
    O&M head's starting record; field staff act on O&M work only once it is assigned to
    them (RR-4, later batches).

    The site rules (Residential, Completed — CX-B3 P3, no active record, no open punch
    point, the task not Not Applicable) are the writer's, re-checked under its lock.
    """
    profile = _user_and_profile_active(user)
    if profile is None or project is None:
        return False
    if profile.role == 'Admin':
        return True
    if user_is_om(user) and user_can_view_project(user, project):
        return True
    return user_can_manage_project(user, project)


def user_can_withdraw_residential_handover(user, project):
    """Return True if `user` may withdraw `project`'s active Residential handover (B1-P3):
    the same people as recording, for the same reasons — withdrawing unsays the record,
    and whoever may make it may take it back. A separate name so the two can diverge
    without a call site changing."""
    return user_can_record_residential_handover(user, project)


def user_can_view_residential_equipment(user, project):
    """Return True if `user` may open `project`'s equipment register (OM-R-B2, B2-P4):
    a Residential site the user can see through user_can_view_project. Viewing adds no
    new route: whoever sees the site sees what is installed there, a Site Engineer with a
    task there included (answer 5: read-only). Blocked: anyone who cannot see the site,
    and every non-Residential site, where the register does not exist."""
    if project is None or project.project_type != 'Residential':
        return False
    return user_can_view_project(user, project)


def user_can_edit_residential_equipment(user, project):
    """Return True if `user` may add, edit, void or upload items on `project`'s equipment
    register (OM-R-B2, B2-P4, B2-P1, answer 4).

    Allowed, with an active login and profile: the Admin (role 'Admin' only — no System
    Admin, answer P4), the O&M head (user_is_om) on a site they can see, and the site's PM
    or a coordinator (user_can_manage_project) — the people who may record the handover,
    since the register is what was handed over. Blocked: Site Engineers (RR-4: no rights
    here; they view only), BD, Finance, the CEO, SCM, Design, and every manager of another
    site.

    THE SITE MUST BE AN O&M SITE (om_residential_candidate: Residential, not deleted, not
    test, Completed — CX-B3). Anywhere else the register is read-only (answer 4): a site
    not yet Completed has nothing to register, and one that has been reopened, cancelled
    or deleted keeps its items as they were. The person is asked
    first, so a viewer who may never edit pays no candidate query.
    """
    profile = _user_and_profile_active(user)
    if profile is None or project is None or project.project_type != 'Residential':
        return False
    allowed = (profile.role == 'Admin'
               or (user_is_om(user) and user_can_view_project(user, project))
               or user_can_manage_project(user, project))
    return allowed and om_residential_candidate(project)


# ---------------------------------------------------------------------------
# Equipment register on RESCO (OPEX) sites — WRN-B1, WR2 and WR5
#
# Read by equipment_pallets.py. No Residential path calls any of these, and none of them
# reads or widens om_residential_candidate() or the O&M head's view grant.
# ---------------------------------------------------------------------------

#: user_can_add_pallet()'s answers: which rule admitted the person, so the writer can ask
#: for the reason or note that rule needs. '' (falsy) is a refusal.
PALLET_PATH_ADMIN = 'admin'
PALLET_PATH_MANAGER = 'manager'
PALLET_PATH_SITE_ENGINEER = 'site_engineer'
PALLET_PATH_SCM = 'scm'
#: The paths that may add with no challan (a backfill, with a note) and may void.
PALLET_MANAGER_PATHS = frozenset({PALLET_PATH_ADMIN, PALLET_PATH_MANAGER})


def equipment_site_writable_opex(project):
    """Return True if `project`'s equipment register may be written as a RESCO site (WR2):
    OPEX, not deleted, and any status but Cancelled. Test sites are allowed. Draft,
    On Hold and Completed count: modules arrive before, during and after the build. The
    site half only; who may write is asked separately. No query."""
    return (project is not None and project.project_type == 'OPEX'
            and not project.is_deleted and project.status != PROJECT_STATUS_CANCELLED)


def user_can_receive_on_challan(user, challan):
    """Return True if `user` is a Site Engineer who may record receipts on `challan`:
    active login and profile, role Site Engineer, sees the site and works on it.

    THE SAME PEOPLE AS views.confirm_grn, whose gate is written inside that view: the role,
    user_can_view_project and user_works_on_site. A test drives both and fails if they
    drift. Two deliberate differences:
      - not asked here: "the challan is not Received". A pallet's serials are entered
        after its material arrives, when the challan is usually fully received (answer 1).
      - asked only here: UserProfile.is_active. confirm_grn does not ask it.

    Blocked: every other role, a Site Engineer with no task on the site, and the site's
    QA/QC engineer, who inspects and does not receive (user_works_on_site).
    """
    profile = _user_and_profile_active(user)
    if profile is None or challan is None or profile.role != 'Site Engineer':
        return False
    return (user_can_view_project(user, challan.project)
            and user_works_on_site(user, challan.project))


def user_can_add_pallet(user, project, challan):
    """Return the PALLET_PATH_* by which `user` may add a pallet to `project`, delivered on
    `challan` (None = no challan), or '' when they may not (WR5).

    Allowed, with an active login and profile, on a writable RESCO site:
      admin          role 'Admin' only (not System Admin)
      manager        the site's PM or a coordinator (user_can_manage_project)
      site_engineer  whoever may receive on the challan (user_can_receive_on_challan)
      scm            role SCM, on behalf of the site team; the writer demands a reason
    The widest right is answered first, so a manager is never asked for SCM's reason.

    Blocked: BD, Finance, the CEO, Design, System Admin and other sites' managers, who do
    not handle deliveries; the O&M head beyond any site they manage (WR5); and, with no
    challan, the Site Engineer and SCM, whose right comes from the delivery.
    """
    profile = _user_and_profile_active(user)
    if profile is None or not equipment_site_writable_opex(project):
        return ''
    # A challan of another site never opens this one, whoever asks.
    if challan is not None and challan.project_id != project.pk:
        return ''
    if profile.role == 'Admin':
        return PALLET_PATH_ADMIN
    if user_can_manage_project(user, project):
        return PALLET_PATH_MANAGER
    if challan is None:
        return ''
    if user_can_receive_on_challan(user, challan):
        return PALLET_PATH_SITE_ENGINEER
    # The visibility term matches views.override_grn, SCM's on-behalf receipt.
    if profile.role == 'SCM' and user_can_view_project(user, project):
        return PALLET_PATH_SCM
    return ''


def user_can_void_opex_equipment(user, project):
    """Return True if `user` may void a pallet or an item on `project` (WR5): the site's PM
    or a coordinator, or role 'Admin', with an active login and profile, on a writable
    RESCO site. Blocked: Site Engineers and SCM, who only add; everyone else; and every
    Residential site, which has its own rule (user_can_edit_residential_equipment)."""
    profile = _user_and_profile_active(user)
    if profile is None or not equipment_site_writable_opex(project):
        return False
    return profile.role == 'Admin' or user_can_manage_project(user, project)


def user_can_view_opex_equipment(user, project):
    """Return True if `user` may read `project`'s register as a RESCO site: whoever can see
    the site (user_can_view_project), a Cancelled one included, since its record stays
    readable. Blocked: anyone who cannot see the site, and every other site type."""
    if project is None or project.project_type != 'OPEX':
        return False
    return user_can_view_project(user, project)


# ---------------------------------------------------------------------------
# O&M Residential tickets (OM-R-B3a, RR-4, RR-6, docs/om-r-b3a-preflight-answers.md)
#
# THE ASSIGNMENT GRANTS NO SITE VIEW (answer Q1 (c)). A Site Engineer holding a ticket
# acts on THAT TICKET through the ticket pages, which ask the helpers below and nothing
# else; _project_visibility() is untouched, so user_can_view_project() and
# user_works_on_site() answer exactly as before for everyone, and no execution gate can
# open from a ticket (CL-G). The ticket page carries its own read-only site summary.
#
# Ticket statuses are spelled as literals (ResidentialTicket.OPEN etc.) because this
# module imports no models (see the note at the top).
# ---------------------------------------------------------------------------

#: The one role a ticket is assigned to (RR-4, B3a-P6).
OM_TICKET_ASSIGNEE_ROLE = 'Site Engineer'
#: Not finished: may be assigned or cancelled (ResidentialTicket.LIVE_STATUSES).
OM_TICKET_LIVE_STATUSES = ('open', 'assigned', 'in_progress')
#: Held by a Site Engineer (ResidentialTicket.HELD_STATUSES).
OM_TICKET_HELD_STATUSES = ('assigned', 'in_progress')
#: Read every ticket of a site without managing it: the Admin and the CEO (answer 3).
OM_TICKET_READER_ROLES = frozenset({'Admin', 'CEO'})
#: Edit the response targets besides the O&M head (B3a-P3).
OM_TARGET_EDITOR_ROLES = frozenset({'Admin', 'CEO'})
#: ResidentialTicket.SOURCE_VISIT: raised by a maintenance visit's No answers (OM-R-B6b).
OM_TICKET_SOURCE_VISIT = 'visit'


def user_is_om_ticket_staff(user, project):
    """Return True if `user` runs O&M tickets on `project`: the O&M head (user_is_om, on
    any site — answer 5, no site-view term), role Admin (not System Admin, B3a-P2), or the
    site's PM or a coordinator (user_can_manage_project), with an active login and profile.

    These are the people who assign, add updates, close and reopen (B3a-P6/P8/P9) and who
    raise (B3a-P2, plus the candidate rule). Blocked: Site Engineers (they act only on a
    ticket assigned to them), BD, Finance, SCM, Design, the CEO (reads only) and every
    manager of another site.

    OM-R-B3a's card reuses user_can_record_residential_handover()'s answer for this, which
    is the same people on a site the viewer can see; tests_om_r_b3a pins the two equal.
    """
    profile = _user_and_profile_active(user)
    if profile is None or project is None:
        return False
    if profile.role == 'Admin' or user_is_om(user):
        return True
    return user_can_manage_project(user, project)


def user_can_raise_om_ticket(user, project):
    """Return True if `user` may raise a ticket on `project` (B3a-P1, B3a-P2): O&M ticket
    staff (user_is_om_ticket_staff) on a Residential O&M site (om_residential_candidate:
    Completed, not deleted, not test — CX-B3). Blocked: Site Engineers, BD, Finance, SCM
    and the CEO in v1, and every site that is not Completed, deleted, a test site or not
    Residential. The person is asked first, so a refused viewer
    pays no candidate query."""
    if project is None or project.project_type != 'Residential':
        return False
    return user_is_om_ticket_staff(user, project) and om_residential_candidate(project)


def om_ticket_holder_ok(profile):
    """Return True if `profile` may hold a ticket (B3a-P6): an active profile and login,
    role Site Engineer. Read by the assign writer (who may be given a ticket), by reopen
    (whether the ticket goes back to its Site Engineer or to Open, answer 6) and by the
    lists' "Assigned SE inactive — reassign" flag. No query when `profile.user` is loaded
    (callers select_related it)."""
    return (profile is not None and profile.is_active and profile.user.is_active
            and profile.role == OM_TICKET_ASSIGNEE_ROLE)


def om_ticket_assignees_q():
    """The Q() over UserProfile selecting everyone om_ticket_holder_ok() admits — the
    assign form's choices. The two are one rule; change both in the same edit."""
    return Q(role=OM_TICKET_ASSIGNEE_ROLE, is_active=True, user__is_active=True)


def user_can_view_om_site_tickets(user, project, *, is_staff=None):
    """Return True if `user` may open `project`'s ticket list (answer 3): O&M ticket staff
    and the CEO and Admin by role. Blocked: Finance, BD, SCM, Design — the tickets carry
    the customer's contact details — and Site Engineers, who read only their own tickets
    from "My O&M tickets" (answer 4).

    `is_staff` is the caller's already-computed user_is_om_ticket_staff() answer, when it
    has one (the Handover & AMC card does), so the coordinator lookup is not paid twice."""
    if project is None or project.project_type != 'Residential':
        return False
    profile = _user_and_profile_active(user)
    if profile is None:
        return False
    if profile.role in OM_TICKET_READER_ROLES:
        return True
    if is_staff is not None:
        return is_staff
    return user_is_om_ticket_staff(user, project)


def user_can_read_om_ticket(user, ticket):
    """Return True if `user` may open `ticket`'s page and photos (answer 3): whoever may
    read the site's ticket list, the Site Engineer it is assigned to, and any Site
    Engineer who held it before (an assign / reassign event names them) — the ticket page
    only, never the site. Blocked: Finance, BD, SCM, Design and every other Site Engineer.
    The past-holder check is one query, paid only by someone no other term admitted."""
    profile = _user_and_profile_active(user)
    if profile is None or ticket is None:
        return False
    if ticket.assigned_to_id == profile.pk:
        return True
    if user_can_view_om_site_tickets(user, ticket.project):
        return True
    return ticket.events.filter(assignee=profile).exists()


def user_can_assign_om_ticket(user, ticket):
    """Return True if `user` may assign or reassign `ticket` to a Site Engineer (B3a-P6):
    O&M ticket staff, while the ticket is not Closed or Cancelled. Blocked: the assigned
    Site Engineer and everyone else."""
    return (ticket is not None and ticket.status in OM_TICKET_LIVE_STATUSES
            and user_is_om_ticket_staff(user, ticket.project))


def user_can_act_on_om_ticket(user, ticket):
    """Return True if `user` is the Site Engineer `ticket` is assigned to and may act on it
    now (B3a-P7 as replaced by answer Q1 (c)): an active login and profile, role Site
    Engineer, the ticket's assignee, and the ticket Assigned or In progress. This is the
    whole of an SE's authority from the assignment — start, add an update, close — on this
    ticket only; it opens nothing on the site. Ends at once on close, cancel, reassignment,
    deactivation or a role change."""
    profile = _user_and_profile_active(user)
    return (profile is not None and ticket is not None
            and om_ticket_holder_ok(profile)
            and ticket.assigned_to_id == profile.pk
            and ticket.status in OM_TICKET_HELD_STATUSES)


def user_can_start_om_ticket(user, ticket):
    """Return True if `user` may move `ticket` to In progress (answer 15): the assigned
    Site Engineer only (user_can_act_on_om_ticket), from Assigned. Staff do not start a
    ticket for the engineer; a staff close counts as attended instead."""
    return (ticket is not None and ticket.status == 'assigned'
            and user_can_act_on_om_ticket(user, ticket))


def user_can_update_om_ticket(user, ticket):
    """Return True if `user` may add an update (note, optional photos) to `ticket` (answer
    15): the assigned Site Engineer, or O&M ticket staff, while it is Assigned or In
    progress."""
    if user_can_act_on_om_ticket(user, ticket):
        return True
    return (ticket is not None and ticket.status in OM_TICKET_HELD_STATUSES
            and user_is_om_ticket_staff(user, ticket.project))


def user_can_close_om_ticket(user, ticket):
    """Return True if `user` may close `ticket` with a remark and photos (B3a-P8): the
    assigned Site Engineer or O&M ticket staff, while it is Assigned or In progress (the
    B3a-P5 path: an Open ticket is assigned or cancelled, not closed). Same people as an
    update; a separate name so the two can diverge without a call site changing."""
    return user_can_update_om_ticket(user, ticket)


def user_can_reopen_om_ticket(user, ticket):
    """Return True if `user` may reopen a Closed `ticket` with a reason (B3a-P9): O&M
    ticket staff. Blocked: the Site Engineer who closed it, and everyone else."""
    return (ticket is not None and ticket.status == 'closed'
            and user_is_om_ticket_staff(user, ticket.project))


def user_can_cancel_om_ticket(user, ticket):
    """Return True if `user` may cancel `ticket` as raised in error (B3a-P5): its raiser,
    the O&M head or role Admin, with an active login and profile, while it is not Closed or
    Cancelled. Blocked: the site's PM and coordinators unless they raised it, the assigned
    Site Engineer and everyone else — a cancel removes the ticket from the response
    figures, so it stays with the raiser and O&M.

    OM-R-B6b (answer 4): the raiser term does NOT apply to a ticket raised from a visit
    (source 'visit'). Its raiser is the Site Engineer who submitted the visit, and raising
    it gives them no ticket right (B6b-P8); the O&M head and Admin cancel it as any other."""
    profile = _user_and_profile_active(user)
    if profile is None or ticket is None or ticket.status not in OM_TICKET_LIVE_STATUSES:
        return False
    raiser = ticket.raised_by_id == profile.pk and ticket.source != OM_TICKET_SOURCE_VISIT
    return raiser or profile.role == 'Admin' or user_is_om(user)


def user_can_view_om_ticket_queue(user):
    """Return True if `user` may open the all-sites ticket queue (B3a-P10): the O&M head
    and the Admin — the O&M Residential list's audience (user_can_view_om_residential).
    Blocked: everyone else; site managers and the CEO read tickets per site."""
    return user_can_view_om_residential(user)


def user_can_view_my_om_tickets(user):
    """Return True if `user` may open "My O&M tickets" (B3a-P10): an active Site Engineer.
    Blocked: every other role, who reach tickets per site or through the queue."""
    return om_ticket_holder_ok(_user_and_profile_active(user))


def user_can_edit_om_targets(user):
    """Return True if `user` may edit the per-priority response targets (B3a-P3): the O&M
    head, role Admin and role CEO, with an active login and profile. Blocked: everyone
    else, PMs and coordinators included — the targets are company-wide."""
    if user_is_om(user):
        return True
    profile = _user_and_profile_active(user)
    return profile is not None and profile.role in OM_TARGET_EDITOR_ROLES


# ---------------------------------------------------------------------------
# O&M Residential maintenance plan (OM-R-B6a, RR-1, RR-4, RR-8; B6a-P2, answer Q11)
#
# Planning only: none of these helpers is asked by _project_visibility() or by any work
# gate, so the plan widens no one's view of a site and opens no execution gate (RR-4).
# Doing a visit (OM-R-B6b) gets its own helpers.
# ---------------------------------------------------------------------------

#: Manage the plan besides the O&M head (B6a-P2): role Admin, not System Admin.
OM_PLAN_MANAGER_ROLES = frozenset({'Admin'})
#: Read every site's plan without managing it (B6a-P2): the Admin and the CEO.
OM_PLAN_READER_ROLES = frozenset({'Admin', 'CEO'})


def user_can_manage_om_schedules(user):
    """Return True if `user` may add, change, end and rebuild schedule lines and move or
    cancel visit slots on any Residential site, and manage the visit types (B6a-P2): the
    O&M head (user_is_om) and role Admin, with an active login and profile.

    No site-view term (answer Q11, the B3a answer 5 reasoning): the O&M head plans every
    AMC site. Blocked: the site's PM and coordinators and the CEO (they read the plan),
    Site Engineers, Finance, BD, SCM, Design and System Admin — the plan is O&M's.
    """
    if user_is_om(user):
        return True
    profile = _user_and_profile_active(user)
    return profile is not None and profile.role in OM_PLAN_MANAGER_ROLES


def user_can_view_om_schedule(user, project, *, is_staff=None):
    """Return True if `user` may read `project`'s maintenance plan — the site schedule page
    and the card's maintenance line (B6a-P2): the managers (the O&M head, role Admin), the
    CEO by role, and the site's PM or a coordinator (user_can_manage_project), on a
    Residential site. The same people as user_can_view_om_site_tickets; a separate name so
    the two can diverge without a call site changing.

    Blocked: Site Engineers (until B6b assigns them a visit, and then on the visit only),
    Finance, BD, SCM, Design, System Admin, and every manager of another site.

    `is_staff` is the caller's already-computed user_is_om_ticket_staff() answer, when it
    has one (the Handover & AMC card does), so the coordinator lookup is not paid twice.
    """
    if project is None or project.project_type != 'Residential':
        return False
    profile = _user_and_profile_active(user)
    if profile is None:
        return False
    if profile.role in OM_PLAN_READER_ROLES or user_is_om(user):
        return True
    if is_staff is not None:
        return is_staff
    return user_can_manage_project(user, project)


def user_can_manage_om_checklist(user):
    """Return True if `user` may add, edit (while draft), retire, reorder and confirm the
    maintenance visit checklist (B6a-P4): the O&M head and role Admin, with an active login
    and profile. Blocked: everyone else — the list is company-wide and O&M's. The same
    people as user_can_manage_om_schedules; a separate name so the two can diverge."""
    return user_can_manage_om_schedules(user)


# ---------------------------------------------------------------------------
# O&M Residential maintenance visits (OM-R-B6b, RR-4, RR-8; B6b-P1, P2, P7, P9)
#
# THE ASSIGNMENT GRANTS NO SITE VIEW, exactly as for tickets (answer Q1 (c) of B3a): a
# Site Engineer holding a visit slot works through the visit page alone, which asks the
# helpers below and carries its own read-only site summary. _project_visibility() is
# untouched; tests_access_isolation.OmVisitGrantsNoSiteTripwireTests pins it.
#
# Slot statuses are spelled as literals (ResidentialVisitSlot.PLANNED etc.) because this
# module imports no models.
# ---------------------------------------------------------------------------

#: Not done or cancelled: may be assigned or reassigned (ResidentialVisitSlot.OPEN_STATUSES).
OM_SLOT_OPEN_STATUSES = ('planned', 'assigned', 'in_progress')
#: Held by a Site Engineer who may act (ResidentialVisitSlot.HELD_STATUSES).
OM_SLOT_HELD_STATUSES = ('assigned', 'in_progress')


def user_can_assign_om_visit(user, slot=None):
    """Return True if `user` may assign, reassign or unassign the Site Engineer of a visit
    slot (B6b-P1): the O&M head (user_is_om) and role Admin — the plan's managers
    (user_can_manage_om_schedules) — and, given `slot`, only while it is Planned, Assigned
    or In progress. Blocked: the site's PM and coordinators and the CEO (they read the
    plan), Site Engineers and everyone else — who does which visit is O&M's call. Which
    move is allowed from which status (unassign from Assigned only) is the writer's."""
    if not user_can_manage_om_schedules(user):
        return False
    return slot is None or slot.status in OM_SLOT_OPEN_STATUSES


def user_can_act_on_om_visit(user, slot):
    """Return True if `user` is the Site Engineer `slot` is assigned to and may act on its
    visit now (B6b-P2): an active login and profile, role Site Engineer
    (om_ticket_holder_ok), the slot's assignee, and the slot Assigned or In progress. This
    is the whole of an SE's authority from the assignment — start, answer, add photos,
    submit — on this visit only; it opens nothing on the site. It ends at once on submit,
    reassignment, unassignment, cancellation, deactivation or a role change. Whether the
    site is Active and the checklist confirmed is the start writer's rule."""
    profile = _user_and_profile_active(user)
    return (profile is not None and slot is not None
            and om_ticket_holder_ok(profile)
            and slot.assigned_to_id == profile.pk
            and slot.status in OM_SLOT_HELD_STATUSES)


def user_can_read_om_visit(user, slot, project):
    """Return True if `user` may open `slot`'s visit page and photos (B6b-P2, answer 14):
    the plan's readers on `project` (user_can_view_om_schedule: the O&M head, Admin, the
    CEO, the site's PM and coordinators), the Site Engineer the slot is assigned to (kept
    on Done), and any Site Engineer who ever held it (an assigned / reassigned schedule
    event names them) — the visit page only, never the site. Blocked: Finance, BD, SCM,
    Design, System Admin and every other Site Engineer. The past-holder check is one
    query, paid only by someone no other term admitted."""
    profile = _user_and_profile_active(user)
    if profile is None or slot is None:
        return False
    if slot.assigned_to_id == profile.pk:
        return True
    if user_can_view_om_schedule(user, project):
        return True
    return slot.events.filter(assignee=profile).exists()


def user_can_note_om_visit(user, visit):
    """Return True if `user` may add a staff note to `visit` (B6b-P7): the O&M head and
    role Admin (user_can_manage_om_schedules), on a submitted visit — notes are how a
    submitted visit is corrected, since it is never reopened in v1. Blocked: the Site
    Engineer, the site's PM and coordinators, the CEO and everyone else."""
    return (visit is not None and visit.status == 'submitted'
            and user_can_manage_om_schedules(user))


def user_can_change_ticket_priority(user, ticket):
    """Return True if `user` may change `ticket`'s priority with a note (B6b-P9): O&M
    ticket staff (user_is_om_ticket_staff: the O&M head, the site's PM or a coordinator,
    role Admin) while the ticket is not Closed or Cancelled. Needed because a visit's
    ticket is raised Medium for O&M to adjust. Blocked: the Site Engineer (also the one
    who raised a visit ticket), the CEO (reads only) and everyone else."""
    return (ticket is not None and ticket.status in OM_TICKET_LIVE_STATUSES
            and user_is_om_ticket_staff(user, ticket.project))


def user_can_conduct_qaqc_visit(user, project):
    """
    Return True if `user` may start, answer and submit QA/QC visits on `project`
    (closeout step 7, V-1). Who may READ a visit is a different question, answered in
    qaqc_views: every viewer of the site sees submitted visits; open and lapsed ones
    only the engineer and user_can_manage_project holders (V-7).

    THE SITE'S ASSIGNED QA/QC ENGINEER ONLY, on an OPEX site: user_is_site_qaqc(), which
    re-checks the assignment, the role (QAQC_ENGINEER_ROLES) and the active profile. A
    visit is the independent second check of the site's work (CL-5), so the people whose
    work or site it is — the PM, coordinators, the site engineers holding its tasks — are
    refused, as are another site's QA/QC engineer and an engineer whose assignment has
    ended. The legacy `is_qaqc` flag grants nothing here (CL-D).

    The visit-state rules (open, this engineer's own visit, one per day) are not here:
    they are the writers', re-checked under their locks.
    """
    # OPEX only: user_is_site_qaqc() already answers False elsewhere (no assignment can
    # exist), but the visit rule is stated here rather than inherited by accident.
    if project is None or project.project_type != 'OPEX' or project.is_deleted:
        return False
    return user_is_site_qaqc(user, project)


def user_can_mark_task_not_applicable(user, task, project):
    """Return True if `user` may mark `task` Not Applicable on `project`, or undo it.

    Authority: the project's PM. Refuses mirrors.

    THE ASSIGNED PM ONLY — NARROWER THAN `user_can_manage_project()`, AND THE ONE
    PLACE IN THIS MODULE THAT NARROWS IT. Every other PM-ownership check routes
    through that function and therefore admits a Project Coordinator too, because
    coordinator authority is additive PM authority everywhere in the portal; the
    docstring of `user_can_waive_punch_point()` above argues exactly that and is
    still right about a waiver. This is different in kind. A waiver accepts a defect
    on work that HAPPENED; marking a task Not Applicable says the work is not in
    scope and removes it from every progress ratio and every open-work count on the
    site — it edits what the plan WAS. That is the project owner's call, and on a
    site with a coordinator there is exactly one of those.

    ROUTED THROUGH `user_can_manage_project()` ANYWAY, and the order matters. It is
    the canonical comparison path — it holds the profile guard, the null-`assigned_pm`
    behaviour and the additive-OR invariant, and re-deriving any of that here would be
    a second definition of "PM" to keep in step. So the rule is stated as
    "manages the project AND is its assigned PM": the first clause keeps this call
    site inheriting anything that predicate learns later, the second is the narrowing
    this function exists for. Do NOT rewrite it as a bare `project.assigned_pm ==
    profile` — that is what the first clause is there to stop.

    MIRRORS ARE REFUSED, matching rung 0 of `_apply_task_status_change()` and
    `_approval_preconditions()`. A mirror's state is derived from the object it
    follows, so "not applicable" is not a thing a person can assert about one: the
    next `sync_design_mirror()` / `sync_delivery_mirrors()` run recomputes the row
    from its source and would sail straight past the flag, leaving a task that reads
    N/A on screen and is still counted as live by the derivation that owns it. The
    refusal is here rather than only in the view because it is a fact about the ROW,
    the same way rung 0 is.

    WHAT IS DELIBERATELY NOT HERE. No project-type gate — this applies to Residential,
    OPEX and CAPEX alike (a scope change is not an OPEX idea). No approval step:
    production carries nought `is_qaqc` holders and nought OPEX coordinators, so a
    second signature would resolve to the PM signing their own decision, which is the
    deadlock `task_has_independent_approver()` was written to escape. One PM, one
    reason, recorded — and reversible, which is the real safeguard.
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    if task.is_mirror:
        return False
    if not user_can_manage_project(user, project):
        return False
    return project.assigned_pm == profile


def checklist_answers_open(task):
    """Return True while checklist items on `task` may still be answered.

    Open unless the task is Done or a submission is outstanding. A task rejected back
    to the engineer is open again: reject clears `submitted_at`, so it stops awaiting
    approval without anything here naming the rejection.

    A FACT ABOUT THE TASK, NOT THE USER — which is why it takes no `user`. Who may
    answer is `_user_can_complete_checklist_item()`'s question; that helper calls this
    one, so the completion view and the template flag both inherit the closure from
    the single place they already share.

    WHY ANSWERS CLOSE AT SUBMISSION AND NOT ONLY AT DONE. A witnessed QMS checklist is
    part of what the approver signs off on. An answer added after the task was handed
    over for approval was added after the approver started reading it, and one added
    after Done was added to a record that is already closed. The checklist seed links
    at template level, so tasks completed before any checklist existed show one too;
    without this gate they carry forty blank, answerable items.

    "AWAITING APPROVAL" IS `Task.is_awaiting_approval`, never re-derived here from
    `submitted_at` / `approved_at`: that property is the one reading of the 2.1 fields,
    and a second copy of it is a second place the rule could drift.

    `approved_at` IS DELIBERATELY NOT CONSULTED. A task reopened after approval (Done →
    Blocked → In Progress) keeps its stale approval, and is OPEN here: reopening is a
    deliberate act and the redone work should be checkable.

    `task.DONE` rather than `Task.DONE`, read off the instance, so this module keeps
    its no-model-imports property (see the import note at the top).
    """
    return task.status != task.DONE and not task.is_awaiting_approval


# The roles task_add's @role_required admits. "Duplicate for locations" is task_add's
# gate by rule (the same people, on the same projects), so the pair is restated here
# only because a decorator cannot be asked a question. If task_add's decorator changes,
# this set changes in the same edit.
TASK_ADD_ROLES = frozenset({'PM', 'Project Coordinator'})


def _project_allows_location_duplication(user, project):
    """The PROJECT half of can_duplicate_task_for_locations(): may `user` add tasks to
    `project` at all, and is `project` in scope for per-location copies.

        task_add's gate     role in TASK_ADD_ROLES, and user_can_manage_project()
        live                status == 'Active' and not soft-deleted
        not Residential     v1 scope: a Residential site is one rooftop, and its task
                            order drives the Gantt and the due-date cascade

    Split out so a page of rows can ask it once per project — see the `project_cache`
    argument below. It holds no rule of its own beyond these lines."""
    if project is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None or profile.role not in TASK_ADD_ROLES:
        return False
    if project.is_deleted or project.status != 'Active':
        return False
    if project.project_type == 'Residential':
        return False
    return user_can_manage_project(user, project)


def _task_is_location_duplication_source(task):
    """The TASK half: only an ORIGINAL built from a template may be copied.

        template_task set   the copies share it, which is how their checklist resolves
        location_label ''   a copy is never itself copied
        not a mirror        a mirror's status is derived and nobody's to split
        not a milestone     a payment milestone is one event, not one per location

    Row fields only, no query."""
    return (task.template_task_id is not None
            and task.location_label == ''
            and not task.is_mirror
            and not task.is_payment_milestone)


def can_duplicate_task_for_locations(user, task, project_cache=None):
    """Return True if `user` may create per-location copies of `task`.

    The AND of the two halves above. The views ask it without a cache, so a POST always
    reads the project as it is now; the row filter passes `project_cache`, a dict it
    keeps for one request, so a 40-row page runs the project half once per project and
    not 40 times. The cache is keyed on the phase's project_id, which needs no query.
    """
    if task is None or not _task_is_location_duplication_source(task):
        return False
    if project_cache is None:
        return _project_allows_location_duplication(user, task.phase.project)
    key = task.phase.project_id
    if key not in project_cache:
        project_cache[key] = _project_allows_location_duplication(user, task.phase.project)
    return project_cache[key]


def reserved_task_names():
    """Casefolded task names that code finds by name, so no rename may leave or take one.

        RESIDENTIAL_FINANCE_CONFIRMATION_TASK_NAMES   the payment-milestone sync matches
                                                      these by name, on any project type
        INVOICE_TASK_NAMES                            the Finance back-assignment matches
                                                      these by name at activation, and
                                                      the invoice recording (FIN-M-B3)
                                                      matches two of them
        INVOICE_DUE_TRIGGERS (values)                 the "Invoice due" alert and the
                                                      Finance work page's "due" (FIN-M-B4,
                                                      B8a) match these by name

    DERIVED FROM THE LOOKUP TABLES THEMSELVES, NEVER A COPIED LIST (FIN-M-RN). A name
    added to any of the three is reserved with no edit here. The views' maps
    (_FINANCE_TASK_TO_MILESTONE, _INVOICE_TASK_TO_MILESTONE,
    _INVOICE_DUE_TRIGGER_TO_MILESTONE) cannot be read from here, because views imports
    this module; all but the first are built from these utils tables, and
    tests_rename_protection asserts every key of all three is reserved, so a name added
    only in views trips a test instead of going silently renamable.

    Deliberately NOT reserved: the Gantt client labels (gantt_constants), whose lookup
    falls back to the task's own name, so a rename costs a friendly label and breaks
    nothing (Zuber's ruling, FIN-M-RN).

    IMPORTED HERE, NOT AT THE TOP OF THE MODULE. This module keeps its single `Q`
    import (see the note at the top); utils imports the models, so a module-level
    import would end that property and invite the circular imports it has avoided.
    The tables are plain strings, so a call-time import costs nothing but the lookup,
    and reading them at call time is also what lets a test extend one and see it
    reserved."""
    from .utils import (
        INVOICE_DUE_TRIGGERS, INVOICE_TASK_NAMES, RESIDENTIAL_FINANCE_CONFIRMATION_TASK_NAMES,
    )
    names = (tuple(INVOICE_TASK_NAMES)
             + tuple(RESIDENTIAL_FINANCE_CONFIRMATION_TASK_NAMES)
             + tuple(INVOICE_DUE_TRIGGERS.values()))
    return frozenset(name.casefold() for name in names)


def _project_allows_task_rename(user, project):
    """The PROJECT half of can_rename_task(): task_add's gate on a live project.

        task_add's gate     role in TASK_ADD_ROLES, and user_can_manage_project()
        live                status == 'Active' and not soft-deleted

    Any project type, Residential included: a rename moves no row, so neither the Gantt
    order nor the due-date cascade is touched."""
    if project is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None or profile.role not in TASK_ADD_ROLES:
        return False
    if project.is_deleted or project.status != 'Active':
        return False
    return user_can_manage_project(user, project)


def _task_is_renamable(task):
    """The TASK half: open work whose name nothing looks up.

        not Done, not awaiting approval   the name is part of what was completed or
                                          handed to the approver
        not a mirror                      its row is derived and nobody's to edit
        not a payment milestone           one event the finance side is watching
        not Not Applicable                the PM ruled it out of scope; its name is the
                                          record of what was ruled out (FIN-M-RN). The
                                          PM un-marks it first, and it then renames as
                                          any other task, unless its name is reserved
        name not reserved                 see reserved_task_names()

    Row fields only, no query. The checklist name fallback is the view's refusal, not
    this one's: it needs a lookup per row, and the row filter must stay query-free.

    Who is blocked by this half, and how: everyone, whatever their role. The row hides
    the Rename button and both rename views 404 (FIN-M-RN ruling, option A: the same
    treatment as a reserved name), so no refusal message is ever shown for these rules."""
    return (task.status != task.DONE
            and not task.is_awaiting_approval
            and not task.is_mirror
            and not task.is_payment_milestone
            and not task.is_not_applicable
            and task.task_name.casefold() not in reserved_task_names())


def can_rename_task(user, task, project_cache=None):
    """Return True if `user` may rename `task` (or, on a location copy, its location).

    Same shape as can_duplicate_task_for_locations(): the views ask without a cache so
    a POST reads the project as it is now; the row filter passes a per-request dict so a
    page of rows runs the project half once per project."""
    if task is None or not _task_is_renamable(task):
        return False
    if project_cache is None:
        return _project_allows_task_rename(user, task.phase.project)
    key = task.phase.project_id
    if key not in project_cache:
        project_cache[key] = _project_allows_task_rename(user, task.phase.project)
    return project_cache[key]


REORDERABLE_PROJECT_TYPES = frozenset({'OPEX', 'CAPEX'})


def _project_allows_phase_reorder(user, project):
    """The whole of can_reorder_phase(): the rule lives on the project, not the phase.

        task_add's gate     role in TASK_ADD_ROLES, and user_can_manage_project()
        live                status == 'Active' and not soft-deleted
        OPEX or CAPEX       a Residential site's task order drives the Gantt, the
                            due-date cascade and the CEO card's positional lookups

    STATED HERE, NOT BORROWED from the location-duplication half it currently matches:
    the two features are scoped separately and may diverge.

    The milestone gate (views._gate_task_pk) still picks by position on every type. It
    is inert on OPEX because no OPEX task can be BD; see EXECUTION_MODULE_DEFERRED.md."""
    if project is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None or profile.role not in TASK_ADD_ROLES:
        return False
    if project.is_deleted or project.status != 'Active':
        return False
    if project.project_type not in REORDERABLE_PROJECT_TYPES:
        return False
    return user_can_manage_project(user, project)


def can_reorder_phase(user, phase, project_cache=None):
    """Return True if `user` may drag `phase`'s tasks into a new order.

    The view asks without a cache so a POST reads the project as it is now; the row
    filter passes a per-request dict keyed on project_id, so a page of rows runs the
    rule once per project."""
    if phase is None:
        return False
    if project_cache is None:
        return _project_allows_phase_reorder(user, phase.project)
    key = phase.project_id
    if key not in project_cache:
        project_cache[key] = _project_allows_phase_reorder(user, phase.project)
    return project_cache[key]


# ---------------------------------------------------------------------------
# O2 — vendor orders
# ---------------------------------------------------------------------------

VENDOR_ORDER_RAISE_ROLES = frozenset({'SCM'})

# AF-1 — the roles that see money on EVERY project they can see: a project page's
# vendor-orders card and money lines in its activity feed, and (AF-2) the order pages.
# Finance and SCM are here because D-4's assignment-based scoping for them does not
# exist yet — there is no ProgramAssignment, and neither role holds tasks on most sites —
# so they are portfolio-wide exactly as user_can_view_project() already makes them. When
# D-4 lands, this set narrows with it. Its own set rather than PORTFOLIO_VIEW_ROLES so
# that widening project VISIBILITY never silently widens access to vendor prices (the
# BOQ_PORTFOLIO_READ_ROLES precedent).
MONEY_PORTFOLIO_ROLES = frozenset({'CEO', 'Admin', 'System Admin', 'Finance', 'SCM'})

# Portfolio-wide readers of any order. AN ALIAS, NOT A SECOND SET (AF-2): who reads every
# order is deliberately identical to who sees money on every project (AF-1), so a project
# page and the order pages it links to can never disagree about the portfolio roles. The
# name stays because the order predicates, the payments queue note and
# PURCHASES_WORKSPACE_VIEW_ROLES read it.
VENDOR_ORDER_PORTFOLIO_ROLES = MONEY_PORTFOLIO_ROLES


#: The roles that may READ a delivery challan page, before its project-scope check
#: (user_has_dc_read_role). A READ list only: no write gate reads it — confirm_grn,
#: override_grn, delivery_challan_edit and both withdraw views each keep their own role
#: test, and tests_finance_dc_access pins that none of them names this tuple.
#: NTF-DCG 5a (ruling N5 / Q1): Finance added, read-only, so the GRN email's link opens
#: for them and they can reconcile vendor payments against the receipt documents. Their
#: extra active-user condition is READ_ONLY_DC_ROLES below. tests_dc_attachments pins the
#: page's role refusal to this tuple role by role, so the two cannot drift apart.
#: GR-B1b (14 Dec 2026, ruling C1): CEO and System Admin added, read-only, so the
#: "Open receipt and photos" links on Goods received and Finance work open for them.
#: Design and BD are still not here: the page is the receiving desk, not a report.
DC_DETAIL_ROLES = ('SCM', 'PM', 'Project Coordinator', 'Site Engineer', 'Admin', 'Finance',
                   'CEO', 'System Admin')

#: Roles in DC_DETAIL_ROLES that READ the challan page and act on nothing on it
#: (NTF-DCG 5a: Finance; GR-B1b: CEO and System Admin). They are admitted only while both
#: the login (User.is_active) and the profile (UserProfile.is_active, the soft
#: deactivation) are active: no middleware refuses a deactivated profile whose login
#: still works, and a role added for reading money-adjacent documents must not outlive
#: the person's employment. Being here grants no write: every write gate on the challan
#: names its own roles (ruling C2), and none of them names a role in this tuple.
READ_ONLY_DC_ROLES = ('Finance', 'CEO', 'System Admin')

#: Who sees a challan's WITHDRAWN documents and may withdraw one (DC-B2, ruling Q1).
DC_DOCUMENT_ADMIN_ROLES = ('SCM', 'Admin')


def user_has_dc_read_role(user):
    """Return True if `user`'s role may read a delivery challan page — the ROLE half of
    user_can_view_delivery_challan(), with no project term (NTF-DCG 5a).

    A role in DC_DETAIL_ROLES; for a READ_ONLY_DC_ROLES role (Finance, CEO, System Admin),
    only while both the login and the profile are active. Every other role is admitted as
    it was before 5a, active flags unasked, so no existing reader changes.

    Kept separate from the project term only so delivery_challan_detail can answer the
    two questions in their historical order — a wrong role is a 403, a site you cannot
    see is the site pages' 404 or PM-11 handover redirect. Costs no query.
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    if profile.role not in DC_DETAIL_ROLES:
        return False
    if profile.role in READ_ONLY_DC_ROLES:
        # The read-only roles (Finance, CEO, System Admin) read only while employed: a
        # deactivated profile keeps its login (nothing refuses it at sign-in), so the
        # flag must be asked here.
        return bool(user.is_active and profile.is_active)
    return True


def user_can_view_delivery_challan(user, project):
    """Return True if `user` may READ `project`'s delivery challans: the detail page, its
    receipts (GRNs), and its live challan and receipt documents (NTF-DCG 5a, ruling F1).

    The audience is user_has_dc_read_role() AND user_can_view_project(): SCM, PM, Project
    Coordinator, Site Engineer and Admin as before, plus active Finance (NTF-DCG 5a), CEO
    and System Admin (GR-B1b) users. All three are portfolio-wide in
    user_can_view_project(), so they read every project's challans.

    READ ONLY. This answers nothing about acting on a challan: confirm_grn (Site
    Engineer), override_grn (SCM), delivery_challan_edit and both withdraw views (SCM and
    Admin) keep their own gates, and must never be widened by calling this. Design and BD
    are still not in the audience.
    """
    if project is None:
        return False
    if not user_has_dc_read_role(user):
        return False
    return user_can_view_project(user, project)


def user_can_confirm_bos_delivery(user, project):
    """Return True if `user` may confirm, or undo, "all BOS delivered" on `project`
    (BOS-B1, C2 and C3).

    An active SCM user who can see the site, and nobody else: SCM alone knows what was
    ordered and what is still to come. The PM, the Site Engineer and Admin read the card
    and get no button. The site-type and cancelled-site rules are the writer's
    (bos_delivery), because they are refusals with their own words, not a question of who.
    """
    profile = getattr(user, 'profile', None)
    if profile is None or profile.role != 'SCM':
        return False
    if not (user.is_active and profile.is_active):
        return False
    return user_can_view_project(user, project)


def user_can_open_dc_document(user, project):
    """Return True if `user` may open `project`'s LIVE challan documents (DC-B2) — a
    challan-level document or one attached at a receipt (NTF-DCG 4b).

    Exactly the delivery challan read audience, user_can_view_delivery_challan(): anyone
    who can read the challan page can read the vendor's document behind it — which is why
    every document is uploaded with the confirmation that it shows no prices, and why a
    Site Engineer, Finance (NTF-DCG 5a), the CEO and System Admin (GR-B1b) are in this
    audience. Design and BD cannot open the detail page and are not given a second door
    to its documents here. A WITHDRAWN document is a separate question
    (user_can_manage_dc_documents), asked by the open view.
    """
    return user_can_view_delivery_challan(user, project)


def user_can_manage_dc_documents(user, project):
    """Return True if `user` may see and open `project`'s WITHDRAWN challan documents and
    withdraw a live one (DC-B2, ruling Q1).

    SCM and Admin only — the roles that raise and correct challans. A withdrawn document
    is one that may show prices, so everyone else (PM, Coordinator, Site Engineer) is
    blocked from it entirely, and is not shown that it exists.

    Visibility of the project itself is NOT asked, as in user_can_see_project_money():
    every caller (delivery_challan_detail, the open view through
    user_can_open_dc_document, the withdraw view) has already refused anyone who cannot
    see the site, and asking again cost the detail page a second query per load.
    """
    profile = getattr(user, 'profile', None)
    if profile is None or project is None:
        return False
    return profile.role in DC_DOCUMENT_ADMIN_ROLES


def user_can_edit_dc(user, project):
    """Return True if `user` may correct `project`'s delivery challans after creation —
    the header, lines without a receipt, and new documents (DC-B3, ruling E1).

    SCM and Admin, the roles that raise challans and correct GRNs. A PM, Coordinator or
    Site Engineer reads the challan but never rewrites what was dispatched; Finance, the
    CEO and System Admin read it only (READ_ONLY_DC_ROLES, GR-B1b ruling C2).

    The audience is these roles PLUS user_can_view_project(), and visibility is NOT
    asked here, as in user_can_manage_dc_documents(): both callers
    (delivery_challan_edit, delivery_challan_detail) refuse anyone who cannot see the
    site first, and asking again cost the detail page a second query per load
    (user_can_manage_project inside it). A new caller must ask view first.
    """
    profile = getattr(user, 'profile', None)
    if profile is None or project is None:
        return False
    return profile.role in DC_DOCUMENT_ADMIN_ROLES


def user_can_open_damage_photo(user, project, photo):
    """Return True if `user` may open `photo`, a GRN damage photo on `project` (DG-B).

    A LIVE photo: anyone who can view the project (ruling QH). A damage photo shows the
    material, never a price, so it needs no narrower audience than the Issue it is
    listed on — the issue page admits every project viewer, and the DC page lists the
    same photos to its own audience. NOT user_can_open_dc_document(): that one is the DC
    page's role list, which would refuse Design or BD a link the issue page shows (since
    GR-B1b it admits Finance, the CEO and System Admin, but not those two).

    A WITHDRAWN photo: SCM and Admin only (user_can_manage_dc_documents), the roles that
    withdraw one; everyone else is blocked from it and is not told it exists.
    """
    if project is None or photo is None:
        return False
    if not user_can_view_project(user, project):
        return False
    if photo.withdrawn_at is None:
        return True
    return user_can_manage_dc_documents(user, project)


# GR-B1 (ruling B1, 14 Dec 2026) — who may open the Goods received page
# (/deliveries/received/): every delivery challan on every live site with its receipts.
# Finance reconciles vendor payments from it; SCM raises the challans; CEO, Admin and
# System Admin read it. Every one of the five is portfolio-wide in user_can_view_project()
# (PORTFOLIO_VIEW_ROLES, or System Admin's own branch), so a page that lists the whole
# portfolio shows them nothing they could not already open site by site. Its own set, not
# DASHBOARD_PORTFOLIO_ROLES aliased: that set is the Site Dashboard's, and a change to who
# sees the dashboard must not silently change who reads every challan.
# NOT the challan page's audience by definition: the page draws its receipt links only
# for user_has_dc_read_role() (GR-B1 ruling B2(b)). Since GR-B1b every role here is in
# DC_DETAIL_ROLES too, so all five see the links; a role added here alone would not.
GOODS_RECEIVED_ROLES = frozenset({'Finance', 'SCM', 'CEO', 'Admin', 'System Admin'})


def user_can_view_goods_received(user):
    """Return True if `user` may open the Goods received page (GR-B1, ruling B1).

    Allowed: an authenticated user whose login (User.is_active) and profile
    (UserProfile.is_active) are both active, with a role in GOODS_RECEIVED_ROLES —
    Finance, SCM, CEO, Admin, System Admin.
    Blocked: PM and Project Coordinator (they read their own sites' challans on the site
    pages; this page is the whole portfolio), Site Engineer, Design, BD, anyone with no
    profile, and anyone deactivated on either model — a deactivated profile keeps a
    working login (nothing refuses it at sign-in), so the flag is asked here, as for
    Finance on the challan page (user_has_dc_read_role).
    Not project-scoped, so it costs no query.
    """
    profile = _user_and_profile_active(user)
    return profile is not None and profile.role in GOODS_RECEIVED_ROLES


def user_can_see_project_money(user, project):
    """Return True if `user` may see money on `project`'s own pages (AF-1).

    THE ONE MONEY AUDIENCE for a project page: a role in MONEY_PORTFOLIO_ROLES, or anyone
    with management authority on the project (user_can_manage_project() — the assigned PM
    and the coordinators, whatever their role string). Read by project_overview's
    vendor-orders card and its Recent activity card, and by project_timeline: whoever
    fails it sees no row whose code is in activity_codes.MONEY_ACTIVITY_CODES. One
    predicate for the card and the feeds, so what a page shows in a table and what it
    shows in a sentence cannot disagree.

    Everyone else who can see the site — a site engineer holding a task (D-A53: never a
    contractor bill's amount), the site's QA/QC engineer, Design, BD — is blocked: they
    work on the site, not on its purchasing, and a PM who sees a site only as its QA/QC
    engineer gets no more than a site engineer does (CL-I), because QA/QC grants view and
    never management.

    Visibility of the project itself is NOT asked: every caller has already refused anyone
    who cannot see the site. The role term is checked first, so a portfolio role costs no
    query; anyone else costs user_can_manage_project()'s coordinator lookup unless they
    are the assigned PM.

    THE ORDER PAGES' RULE TOO, SINCE AF-2: _user_reads_orders_on() asks this of each site
    on an order, so user_can_view_vendor_order(), user_can_view_project_vendor_orders()
    and user_can_view_program_vendor_orders() admit exactly this audience (DESIGN_MODULE_
    DEFERRED T8, closed).
    """
    profile = getattr(user, 'profile', None)
    if profile is None or project is None:
        return False
    if profile.role in MONEY_PORTFOLIO_ROLES:
        return True
    return user_can_manage_project(user, project)


# FIN-M-B2 (ruling R12) — the roles that see a project's CONTRACT VALUE (the client's
# price, Project.contract_value). Its own set, not MONEY_PORTFOLIO_ROLES: that set holds
# SCM, and user_can_see_project_money() adds the site's PM, and R12 names both as roles
# that must not see the client's price outside the places listed in the helper below.
# Admin and System Admin are here by Zuber's FIN-M-B2 ruling: the administrative roles are
# unrestricted (execution-model §2 D-4), and Admin already reads the figure on the Admin
# projects list and the CEO dashboard.
CONTRACT_VALUE_ROLES = frozenset({'CEO', 'Finance', 'Admin', 'System Admin'})


def user_can_see_contract_value(user, project):
    """Return True if `user` may see `project`'s contract value (FIN-M-B2, ruling R12).

    R12: "Contract value: CEO + Finance everywhere. The PM keeps it on the create/edit
    form they enter it on; BD keeps it in the amount-check error message. Not SCM, not
    the site PM elsewhere." Admin and System Admin were added by ruling (see
    CONTRACT_VALUE_ROLES). Allowed: a role in CONTRACT_VALUE_ROLES. Blocked: everyone
    else, including the site's own PM and coordinators — R12 deliberately gives them the
    figure only where they type it in, so management authority is NOT asked here, unlike
    user_can_see_project_money().

    The two places R12 keeps for PM and BD do not call this helper and must not start to:
    they are the PM's own form and BD's refusal message, which are narrower rules of their
    own.

    The role is checked first; then a missing or soft-deleted project is refused. No
    project-type term (ruling): where the figure is shown keeps its own gate, e.g. the
    project page's milestone card is Residential-only in its template. Costs no query —
    the profile is the one already cached on the user, and is_deleted is a column on the
    loaded project.
    """
    profile = getattr(user, 'profile', None)
    if profile is None or profile.role not in CONTRACT_VALUE_ROLES:
        return False
    if project is None or project.is_deleted:
        return False
    return True


# FIN-M-C — the roles that see the project page's payment milestone card READ-ONLY. None of
# them can save from it: project_overview's update_milestone takes managers and Finance,
# set_milestone_amounts takes the site's own BD and the site's PM side, Coordinators included
# since OCF-B2c (user_can_set_milestone_amounts, BD-2). A role here who also manages the site
# gets the manager form instead (milestone_card_mode() asks management first).
MILESTONE_CARD_READ_ROLES = frozenset({'CEO', 'Admin', 'System Admin'})


def milestone_card_mode(user, project, can_manage=None):
    """Return how `user` sees the payment milestone card on `project`'s page (FIN-M-C).

        None       — no card;
        'finance'  — card, with Finance's form (description + amount received);
        'manager'  — card, with the PM/Coordinator form (description, amount, due date);
        'bd'       — card, with BD's amount editor (posts to set_milestone_amounts);
        'read'     — card, no edit pencil.

    Who and why, in the order asked:
      * Finance — records what was received; project_overview's update_milestone gives the
        Finance role its own branch by ROLE, so a Finance user who also manages the site
        still gets the Finance form here, matching what the server would save.
      * The site's managers (user_can_manage_project(): assigned PM and coordinators,
        whatever their role string) — R15: they may edit milestone amounts, and
        update_milestone accepts them.
      * BD — R6: the BD sets the M1-M3 amounts. Since BD-2 (BD6/FR47) only the site's own
        active BD gets 'bd' (user_can_set_milestone_amounts, the rule set_milestone_amounts
        asks); any other BD gets 'read' — the card and its amounts, no pencil (K1-K3).
        Asked after management so a BD manager gets the manager form, as the template's
        if/elif did before.
      * CEO, Admin, System Admin (MILESTONE_CARD_READ_ROLES) — read only.
    Blocked: everyone else — SCM, Site Engineer, Design, and any PM or Coordinator who sees
    the site without managing it. CL-I: a PM who sees a site only as its QA/QC engineer gets
    no more than a Site Engineer, and a Site Engineer gets no card.

    `can_manage` is user_can_manage_project(user, project) when the caller already has it
    (project_overview does), so this costs no query; left None, it is asked here, which
    costs the coordinator lookup for anyone but the assigned PM.

    No project-type term: the card is Residential-only in its template (R2), and the view
    combines the two for the column widths. A missing or soft-deleted project is refused.
    """
    profile = getattr(user, 'profile', None)
    if profile is None or project is None or project.is_deleted:
        return None
    role = profile.role
    if role == 'Finance':
        return 'finance'
    if can_manage is None:
        can_manage = user_can_manage_project(user, project)
    if can_manage:
        return 'manager'
    if role == SITE_BD_ROLE:
        # BD6/FR47 (10/18 Dec): only the site's own active BD gets the amount editor, by
        # the same helper set_milestone_amounts asks (can_manage is False here, so it adds
        # no query). Every other BD — another site's BD, a BD on a site with no active BD,
        # an inactive BD — keeps seeing the amounts read-only, as before (K1-K3).
        if user_can_set_milestone_amounts(user, project, can_manage=False):
            return 'bd'
        return 'read'
    if role in MILESTONE_CARD_READ_ROLES:
        return 'read'
    return None


# FIN-M-B3 (R7, ruling "Who" = (a)) — the roles that record an invoice on a payment
# milestone, whether from the card or by completing an M2/M3 "Send Invoice" task.
MILESTONE_INVOICE_ROLES = frozenset({'Finance'})


def user_can_invoice_milestone(user, project):
    """Return True if `user` may record or correct an invoice on `project`'s milestones.

    Allowed: Finance only (ruling (a)). Finance raises the invoice, so Finance records its
    number, date and amount. Blocked: everyone else, including the site's PM and
    Coordinators who may otherwise complete a "Send Invoice" task — while the milestone is
    Pending, completing that task IS recording the invoice, so _apply_task_status_change()
    refuses them with this predicate. Once the milestone is Invoiced or Received the task
    needs no invoice and their old rights apply.

    A missing or soft-deleted project is refused. No project-type term: the invoice writer
    refuses a non-Residential project and M1 with their own messages, and the card is
    Residential-only. Costs no query.
    """
    profile = getattr(user, 'profile', None)
    if profile is None or profile.role not in MILESTONE_INVOICE_ROLES:
        return False
    if project is None or project.is_deleted:
        return False
    return True


def user_can_raise_vendor_order(user, project):
    """Return True if `user` may record a new vendor order for `project`.

    SCM only, on a live Residential project. RESIDENTIAL-ONLY IS DELIBERATE: an OPEX
    order spans a procurement group's sites and arrives with group ordering in O3; this
    single-site path must not become the back door for it.
    """
    if project is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None or profile.role not in VENDOR_ORDER_RAISE_ROLES:
        return False
    if project.is_deleted:
        return False
    return project.project_type == 'Residential'


def user_can_view_vendor_order(user, order):
    """Return True if `user` may read `order` — its lines, prices, documents, payments.

    TWO INDEPENDENT ADMISSIONS, AND THE SITE CLAUSE IS THE SECOND ONE (restated in O2d):

      1. a portfolio role (VENDOR_ORDER_PORTFOLIO_ROLES) — CEO, Admin, System Admin,
         Finance, SCM — reads EVERY order, whatever sites it names and whether it names
         any. See the note on MONEY_PORTFOLIO_ROLES for why Finance and SCM are in it;
      2. ANYONE ELSE reads an order if they MANAGE ANY site on it (AF-2 —
         user_can_see_project_money(), the assigned PM or a coordinator): a PM whose site
         shares a consolidated order is entitled to the WHOLE order the material for
         their site was bought on, other sites' lines and payments included.

    Seeing a site is no longer enough (AF-2). A site engineer holding a task, the site's
    QA/QC engineer, Design (assigned or holding a task), the Design Head and BD all see
    the site and are refused: they work on the site, not on its purchasing — the same
    line AF-1 drew on the project page, so the page and the order it links to agree.

    Since O2d an order may have NO sites — a central purchase sized against a tender.
    Clause 2 then admits nobody, which is correct: there is no site through which a PM
    could be entitled to it. Clause 1 is unaffected, so the order stays readable by the
    five portfolio roles. That is what "additive, not required" means here — the walk over
    sites can only ever ADD readers, and an empty walk subtracts none.

    Reads `order.sites.all()`, so a caller that prefetched sites with their projects
    (vendor_order_detail does) pays no query for the walk.
    """
    if order is None:
        return False
    return _user_reads_orders_on(user, (site.project for site in order.sites.all()))


def _user_reads_orders_on(user, projects):
    """The single reader rule behind the three order predicates: a portfolio role, OR
    anyone who sees money on ANY of `projects` (user_can_see_project_money(), AF-2). The
    two are independent — an empty `projects` leaves the portfolio arm untouched, which
    is what lets a site-less order (O2d) still be read by CEO, Admin, System Admin,
    Finance and SCM.

    `projects` may be a generator; it is walked lazily and only when the role alone does
    not decide. Past the role arm, user_can_see_project_money() is user_can_manage_project():
    free for the assigned PM, one coordinator lookup per site for anyone else, stopping
    at the first site that admits."""
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    if profile.role in VENDOR_ORDER_PORTFOLIO_ROLES:
        return True   # clause 1 — decided without looking at any site
    # Clause 2 (AF-2): seeing a site is not enough — only the money audience reads its
    # orders. Visibility is not asked here: a manager of a site can always see it.
    return any(user_can_see_project_money(user, project) for project in projects)


def user_can_view_project_vendor_orders(user, project):
    """Return True if `user` may read the list of orders placed for `project`.

    The same reader rule as user_can_view_vendor_order(), applied to this one site — so,
    since AF-2, the money audience of this site — AND user_can_view_project(): the list
    is a project page, so it never admits someone who cannot see the project. Today the
    second term adds nothing (every portfolio order role is also portfolio-wide on
    projects, and a manager sees what they manage); it is there so a future narrowing of
    either rule narrows this page with it.
    """
    if project is None:
        return False
    return user_can_view_project(user, project) and _user_reads_orders_on(user, (project,))


def user_can_request_order_payment(user, order):
    """Return True if `user` may raise a further payment request against `order`.

    SCM only (VENDOR_ORDER_RAISE_ROLES — the role that records the order asks for its
    money), and only while every site on the order is live: a payment against a deleted
    site is money for work that is no longer happening. An order with NO sites (O2d) has
    no deleted site and so passes this term — a central purchase is not held up by site
    state it never had. Whether any balance is left is NOT asked here — that is the
    view's check, made under a row lock.

    Reads `order.sites.all()`, so a prefetch with projects makes it free.
    """
    if order is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None or profile.role not in VENDOR_ORDER_RAISE_ROLES:
        return False
    return not any(site.project.is_deleted for site in order.sites.all())


def user_can_append_order_documents(user, order):
    """Return True if `user` may attach further documents to `order`.

    SCM only, and at ANY time — including after every payment is confirmed, because the
    final invoice routinely arrives after the money has gone. Appending only ever adds
    VendorOrderDocument rows, so there is nothing to protect by closing it.
    """
    if order is None:
        return False
    profile = getattr(user, 'profile', None)
    return profile is not None and profile.role in VENDOR_ORDER_RAISE_ROLES


# ---------------------------------------------------------------------------
# O3 — the group raise, and a tender's orders
# ---------------------------------------------------------------------------

def user_can_raise_group_order(user):
    """Return True if `user` may open the group raise page and record an order from it.

    SCM only — the same role that raises the single-site Residential order, for the same
    reason: the person who commits the company to a supplier is the person who records
    the commitment.

    TAKES NO SCOPE, AND THAT IS THE POINT. An order may be sized against sites drawn from
    SEVERAL groups and SEVERAL tenders (O2d: the sites are the requirement basis, not a
    destination), so there is no single project, group or tender this predicate could be
    asked about. Scope is validated PER SITE inside vendor_order_create_group() — every
    posted site is resolved, checked against user_can_view_project() and checked for
    soft-deletion there. This answers only "may this person raise a group order at all".
    """
    profile = getattr(user, 'profile', None)
    return profile is not None and profile.role in VENDOR_ORDER_RAISE_ROLES


def user_can_view_program_vendor_orders(user, program):
    """Return True if `user` may read the list of orders raised against `program`.

    THE EXISTING ORDER-READER RULE, ASKED OF A TENDER — _user_reads_orders_on(), the same
    function behind user_can_view_vendor_order() and user_can_view_project_vendor_orders().
    A portfolio role reads every tender's orders; anyone else reads the list if they
    MANAGE ANY site in the tender (AF-2 — seeing one is not enough), which is the
    tender-shaped form of "a PM whose site shares a consolidated order is entitled to
    that order".

    An EMPTY tender admits only the portfolio roles, exactly as a site-less order does.

    Walks the tender's live sites lazily — the role arm decides first and costs no query.
    """
    if program is None:
        return False
    return _user_reads_orders_on(
        user, program.sites.filter(is_deleted=False).iterator())


# ---------------------------------------------------------------------------
# O8a — the purchases & payments workspace
# ---------------------------------------------------------------------------

# Who reads the workspace: the order portfolio readers, exactly. The workspace lists
# every PO / PI record in the company, which is what VENDOR_ORDER_PORTFOLIO_ROLES already
# admits one order at a time — so the set is that set, and narrows with it under D-4.
PURCHASES_WORKSPACE_VIEW_ROLES = VENDOR_ORDER_PORTFOLIO_ROLES


def user_can_use_purchases_workspace(user):
    """Return True if `user` may ACT in the purchases workspace — add a PO / PI record and
    raise a payment request from it.

    SCM only (VENDOR_ORDER_RAISE_ROLES), the role that records orders and asks for their
    money on every other page. What each submission names is still checked per site and
    per order inside the views, exactly as the group raise and Request payment check it.
    """
    profile = getattr(user, 'profile', None)
    return profile is not None and profile.role in VENDOR_ORDER_RAISE_ROLES


def user_can_view_purchases_workspace(user):
    """Return True if `user` may READ the purchases workspace list.

    SCM, CEO, Admin, System Admin and Finance (PURCHASES_WORKSPACE_VIEW_ROLES). Read-only
    for all but SCM: the two actions are user_can_use_purchases_workspace()'s.
    """
    profile = getattr(user, 'profile', None)
    return profile is not None and profile.role in PURCHASES_WORKSPACE_VIEW_ROLES


# ---------------------------------------------------------------------------
# O4 — the payment approval gate
#
# FIVE PREDICATES, ONE FLAG, AND THE SAME-PERSON RULE. `is_payment_approver` says what a
# person MAY BE; each of the four approver predicates says what they may do to THIS
# request, and all four refuse the person who raised it. That split is the Design QC
# shape exactly — user_is_design_qc() reads the flag and nothing else, and
# user_can_qc_gate_design() adds the row-level terms — and it is followed here rather
# than inventing a third pattern.
#
# WHY THE SAME PERSON MAY NOT APPROVE THEIR OWN REQUEST. The design module's settled
# decision 2 (design_views._other_gate_actor_conflict) refuses one person BOTH verdicts
# on the same artifact, because two clicks by one person is not a second gate. A payment
# is the same argument at its sharpest: SCM raising and approving their own request is
# not an approval step, it is a rename of the raise. The refusal is PER REQUEST, not per
# user — an SCM lead holding the flag approves everybody else's requests as normal, and
# is refused only their own.
#
# WHY THE FIFTH PREDICATE IS ROLE-BASED, NOT FLAG-BASED. Answering a hold is not an
# approval act: it is the requester's side of the conversation, and the role that raises
# payments is the role that answers for them (VENDOR_ORDER_RAISE_ROLES).
# ---------------------------------------------------------------------------

#: The only roles that may HOLD the payment-approver flag (O6). AdminUserEditForm refuses
#: the flag for any other role, so a flag holder is always someone the portfolio-wide
#: queue and every order are readable to — which is what closed §O5-4 at its source.
PAYMENT_APPROVER_ROLES = frozenset({'Finance', 'CEO'})


def user_is_payment_approver(user):
    """Return True if `user` holds the payment-approver flag — the flag itself, nothing
    more.

    Assigned by the Admin to Finance or CEO users — since O6 the only roles the Admin
    Panel lets hold it (PAYMENT_APPROVER_ROLES); THE ROLE ITSELF GRANTS NOTHING, and
    neither does the flag on its own. "Holds the flag" and "may approve THIS request" are different questions, and
    the second one is user_can_approve_payment() below.

    Reads UserProfile.is_payment_approver only, and returns False rather than raising for
    a user with no profile, matching every other helper in this module.
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return bool(profile.is_payment_approver)


# ---------------------------------------------------------------------------
# FIN-H-B1 — the Finance Head flag (rulings H10, H12)
#
# A FLAG ON A FINANCE USER, NOT A ROLE, and several people may hold it. It is read here
# and nowhere else, and it is DELIBERATELY UNRELATED to is_payment_approver above:
# neither predicate reads the other's flag, so being Finance Head never admits anyone to
# approve a payment, and approving payments never opens the Finance Head page.
#
# ACTIVE ON BOTH MODELS, unlike user_is_design_head() and user_is_payment_approver(),
# which read the flag alone. The page these gate lists portfolio money, and a
# deactivated profile keeps its login (nothing refuses it at sign-in), so both
# User.is_active and UserProfile.is_active are asked — the pattern at
# user_has_dc_read_role()'s Finance branch.
# ---------------------------------------------------------------------------

#: The only roles that may HOLD the Finance Head flag (H10). AdminUserEditForm refuses
#: the tick for any other role, and user_is_finance_head() re-checks it on every read,
#: because the Departments screens can change a role without clearing the flag.
FINANCE_HEAD_HOLDER_ROLES = frozenset({'Finance'})

#: The roles that open the Finance Head page by role alone (H12) — they read every
#: other money screen already. Plain Finance is NOT here: a Finance user gets in only by
#: holding the flag (user_is_finance_head), which is the point of the flag.
FINANCE_HEAD_PAGE_ROLES = frozenset({'CEO', 'Admin', 'System Admin'})

# FIN-M-B5-8 (K7, ruling H65 / FIN-H-B5-1, 17 Nov): MONEY_RECORDER_ROLES and the Finance
# Head page's "Recorded outside Finance" check were withdrawn — BD and the PM side record
# client money as their job (FR1, FR8), so flagging them flagged people doing their job.


def _user_and_profile_active(user):
    """Return the profile of an authenticated user whose login AND profile are active,
    else None. Shared by the two Finance Head predicates so both apply the same rule."""
    if not getattr(user, 'is_authenticated', False):
        return None
    profile = getattr(user, 'profile', None)
    if profile is None:
        return None
    if not (user.is_active and profile.is_active):
        return None
    return profile


def user_is_finance_head(user):
    """Return True if `user` is a Finance Head (FIN-H-B1, rulings H10 and H12).

    Allowed: an authenticated user whose login and profile are both active, whose role
    is in FINANCE_HEAD_HOLDER_ROLES ('Finance'), and who holds UserProfile.is_finance_head.
    Blocked: anyone else. A flag left on after the user's role changed away from Finance
    is IGNORED, not trusted — only the Admin form checks the role when the flag is set,
    and the Departments screens change roles without touching flags.

    Does not read or imply is_payment_approver. Reads the profile already on `user`; no
    query beyond that one-to-one load.
    """
    profile = _user_and_profile_active(user)
    if profile is None:
        return False
    return profile.role in FINANCE_HEAD_HOLDER_ROLES and bool(profile.is_finance_head)


def user_can_view_finance_head_page(user):
    """Return True if `user` may open the Finance Head page (FIN-H-B1, ruling H12).

    Allowed: a Finance Head (user_is_finance_head), or an active CEO, Admin or System
    Admin (FINANCE_HEAD_PAGE_ROLES), who read every money screen already. Blocked: plain
    Finance users without the flag — the page is the Head's, and the Finance work page
    is theirs — and every other role (PM, SCM, Coordinator, BD, Design, Site Engineer),
    which do not read portfolio money (AF-1). Inactive users of any role are blocked.
    The payment-approver flag does not admit. No query beyond the profile load.
    """
    profile = _user_and_profile_active(user)
    if profile is None:
        return False
    return profile.role in FINANCE_HEAD_PAGE_ROLES or user_is_finance_head(user)


# ---------------------------------------------------------------------------
# RPT-B1 — the Reports section (decision D1, 28 Nov 2026)
#
# Reports are about PEOPLE as well as sites (who acted, who signed in and did nothing,
# who holds open tasks), so the audience is the CEO Daily Report's, not the portfolio
# roles': Finance and SCM read every project but not their colleagues' activity, the
# reason USER_STATUS_REPORT_ROLES gives for leaving them out.
#
# TWO SETS, NOT ONE, though they hold the same roles today. The Payments report shows
# portfolio money; keeping its set apart means it can be narrowed (the RPT-A question
# was whether System Admin should see it) without touching who sees the rest.
#
# ACTIVE ON BOTH MODELS, as the Finance Head page is (_user_and_profile_active): a
# deactivated profile keeps its login, and these pages list every person's activity.
# ---------------------------------------------------------------------------

#: Roles that open the Reports section.
REPORTS_ROLES = frozenset({'CEO', 'Admin', 'System Admin'})

#: Roles that see the Payments report inside it. The same three today (D1), held apart.
PAYMENT_REPORT_ROLES = frozenset({'CEO', 'Admin', 'System Admin'})


def user_can_view_reports(user):
    """Return True if `user` may open the Reports section (RPT-B1, D1).

    Allowed: an authenticated user whose login and profile are both active, with role CEO,
    Admin or System Admin (REPORTS_ROLES). Blocked: every other role — the reports list
    each colleague's activity, which no other role reads (see the section note) — and any
    inactive user, profile-less account or anonymous user. No query beyond the profile.
    """
    profile = _user_and_profile_active(user)
    if profile is None:
        return False
    return profile.role in REPORTS_ROLES


def user_can_view_payment_reports(user):
    """Return True if `user` may see the Payments report (RPT-B1, D1).

    Allowed: an active user and profile with role CEO, Admin or System Admin
    (PAYMENT_REPORT_ROLES). Blocked: every other role, which does not read portfolio money
    (AF-1), and any inactive user. Separate from user_can_view_reports() so the money
    report can be tightened on its own; it is not implied by it.
    """
    profile = _user_and_profile_active(user)
    if profile is None:
        return False
    return profile.role in PAYMENT_REPORT_ROLES


def _payment_approver_other_than_requester(user, payment_request):
    """The two terms every approver predicate shares: the flag, and not being the person
    who raised this request.

    `requested_by` is an auth.User (not a UserProfile — see the note on that field), so
    the comparison is against `user` itself and not against `user.profile`.
    """
    if payment_request is None:
        return False
    if not user_is_payment_approver(user):
        return False
    return payment_request.requested_by_id != user.pk


def user_can_approve_payment(user, payment_request):
    """Return True if `user` may APPROVE `payment_request`, sending it to Finance.

    The flag, a status of PENDING_APPROVAL or ON_HOLD, and not the requester.

    ON_HOLD IS INCLUDED ON PURPOSE: a hold is a question, and an approver who is
    satisfied — by SCM's answer or by anything else — releases it from where it stands
    rather than having to wait for a response first.

    The same-person term cites the QC/Head precedent recorded above: one person holding
    the flag and having raised the request would otherwise clear it with two clicks of
    their own, which is not a gate.
    """
    if not _payment_approver_other_than_requester(user, payment_request):
        return False
    return payment_request.status in (payment_request.PENDING_APPROVAL,
                                      payment_request.ON_HOLD)


def user_can_hold_payment(user, payment_request):
    """Return True if `user` may HOLD `payment_request`, with a reason, for SCM to answer.

    The flag, a status of PENDING_APPROVAL or APPROVED, and not the requester.

    APPROVED IS INCLUDED ON PURPOSE: money is not paid at approval, it is paid at
    confirmation, so an approver who learns something after approving must be able to
    stop the request before Finance acts on it. A CONFIRMED (paid) request is past
    holding, and a REJECTED one is final.
    """
    if not _payment_approver_other_than_requester(user, payment_request):
        return False
    return payment_request.status in (payment_request.PENDING_APPROVAL,
                                      payment_request.APPROVED)


def user_can_reject_payment(user, payment_request):
    """Return True if `user` may REJECT `payment_request`, finally, with a reason.

    The flag, a status of ON_HOLD, and not the requester.

    REJECT IS REACHABLE ONLY FROM HOLD, DELIBERATELY. A rejection is final — nothing
    reopens it, and committed_total() stops counting the money — so SCM must have had
    the chance to answer before it happens. An approver who wants to refuse a pending
    request holds it first and says why; that is one extra click and it is the whole
    protection.
    """
    if not _payment_approver_other_than_requester(user, payment_request):
        return False
    return payment_request.status == payment_request.ON_HOLD


def user_can_respond_to_hold(user, payment_request):
    """Return True if `user` may write the answer to `payment_request`'s open hold.

    SCM (VENDOR_ORDER_RAISE_ROLES — the role that raises payments answers for them), a
    status of ON_HOLD, and an UNANSWERED hold to answer. The third term is not implied by
    the second: a request may be held again after an answer, and the open-hold test is
    what says which row the answer belongs to.

    NOT NARROWED TO THE REQUESTER. Procurement answers as a department — the person who
    raised a payment may be on leave when it is held, and a hold nobody may answer is a
    hold that stalls the order.

    Costs one query unless `holds` is prefetched (open_hold walks the related manager).
    """
    if payment_request is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None or profile.role not in VENDOR_ORDER_RAISE_ROLES:
        return False
    if payment_request.status != payment_request.ON_HOLD:
        return False
    return payment_request.open_hold is not None


# ---------------------------------------------------------------------------
# O5 — the Finance payments queue and mark-paid
# ---------------------------------------------------------------------------

# The roles that read the payments queue whatever flags they hold. PORTFOLIO-WIDE, per
# D-4: Finance pays every site's vendors and there is nothing yet to scope it on, and the
# three administrative roles read everything already. SCM is deliberately NOT here — it
# raises payments and answers holds from the order page, and a screen of every vendor's
# money across the company is not its remit.
PAYMENT_QUEUE_ROLES = frozenset({'Finance', 'CEO', 'Admin', 'System Admin'})

# The one role that marks a payment paid. A role, not a flag: paying is Finance's job
# description, where approving is a trust someone is given (is_payment_approver).
PAYMENT_MARK_PAID_ROLES = frozenset({'Finance'})


def user_can_view_payment_queue(user):
    """Return True if `user` may open the payments queue (O5).

    Finance, CEO, Admin or System Admin by role, OR anyone holding the payment-approver
    flag — an approver who is none of those four still needs the one screen that lists
    what is waiting for them. PORTFOLIO-WIDE, per D-4: the queue carries no site or
    tender scope, for the reason MONEY_PORTFOLIO_ROLES gives (AF-1).
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return profile.role in PAYMENT_QUEUE_ROLES or user_is_payment_approver(user)


# FIN-M-B8 — who may open the Finance work page (/finance/work/). Finance works from it;
# CEO, Admin and System Admin read it (Zuber's ruling, pre-flight 2). Exactly the four
# PAYMENT_QUEUE_ROLES by role, so every viewer may also open the queue the page links
# into, and every viewer is in CONTRACT_VALUE_ROLES and MILESTONE_CARD_READ_ROLES or is
# Finance, so nothing the page shows is money they could not already read elsewhere.
# Its own set, not an alias: a later change to who reads the queue must not silently
# change who sees milestones and receipts here.
FINANCE_WORK_ROLES = frozenset({'Finance', 'CEO', 'Admin', 'System Admin'})


def user_can_view_finance_work(user):
    """Return True if `user` may open the Finance work page (FIN-M-B8).

    Allowed: Finance, CEO, Admin and System Admin (FINANCE_WORK_ROLES). The page itself
    writes nothing; Finance's actions are links to the existing screens, which keep their
    own gates (milestone_invoice and the Finance receipt form: Finance only; the payments
    queue: user_can_view_payment_queue). Blocked: everyone else — SCM, PM, Project
    Coordinator, BD, Site Engineer and Design have no Finance work, and the page lists
    client milestone amounts and vendor payments across every site, which is portfolio
    money (AF-1) they do not read. A payment-approver flag alone does not admit: the
    queue already lists what such an approver must act on.
    Not project-scoped, so it costs no query.
    """
    profile = getattr(user, 'profile', None)
    # No profile: no role, so no Finance work; blocked like every other helper here.
    if profile is None:
        return False
    return profile.role in FINANCE_WORK_ROLES


# FIN-D-B1 — who may open the Finance dashboard (/finance/), the landing page of every
# Finance user, the Finance Head included (FIN-D D1, O3). Its own set, not
# FINANCE_WORK_ROLES: CEO, Admin and System Admin read Finance work but keep the Site
# Dashboard as their landing and are not Finance's dashboard audience.
FINANCE_DASHBOARD_ROLES = frozenset({'Finance'})


def user_can_view_finance_dashboard(user):
    """Return True if `user` may open the Finance dashboard (FIN-D-B1).

    Allowed: an authenticated user whose login (User.is_active) and profile
    (UserProfile.is_active) are both active, with role 'Finance' — the Finance Head
    included, whose flag sits on a Finance profile (O3: active Finance users only).
    Blocked: CEO, Admin and System Admin (they read Finance work and the Finance Head page
    but land on the Site Dashboard), every other role, anyone without a profile, and
    anyone deactivated on either model — a deactivated profile keeps a working login, so
    the flag is asked here. get_user_dashboard asks this too, so Finance is never sent to
    a landing that refuses them (FIN-D answer 7). Not project-scoped, so it costs no query.
    """
    profile = _user_and_profile_active(user)
    return profile is not None and profile.role in FINANCE_DASHBOARD_ROLES


# FIN-D-B3a — who may open the Finance project-type pages: the Residential page
# (/finance/residential/) now, the RESCO and CAPEX pages of FIN-D-B4 later (O3). Finance
# works from them; CEO, Admin and System Admin read them, as they read Finance work and the
# Finance Head page. Its own set, not FINANCE_WORK_ROLES, so the type pages can be narrowed
# or widened without moving who reads Finance work.
FINANCE_TYPE_PAGE_ROLES = frozenset({'Finance', 'CEO', 'Admin', 'System Admin'})


def user_can_view_finance_type_pages(user):
    """Return True if `user` may open a Finance project-type page (FIN-D-B3a, O3).

    Allowed: an authenticated user whose login (User.is_active) and profile
    (UserProfile.is_active) are both active, with role Finance (the Finance Head
    included), CEO, Admin or System Admin (FINANCE_TYPE_PAGE_ROLES). The page lists client
    milestone money and contract values across every Residential site, which is portfolio
    money (AF-1). Blocked: PM, Project Coordinator, SCM, BD, Site Engineer and Design, who
    do not read portfolio money; anyone without a profile; anyone deactivated on either
    model (a deactivated profile keeps a working login, so the flag is asked here). The
    page's buttons open existing forms, which keep their own gates. Not project-scoped, so
    it costs no query.
    """
    profile = _user_and_profile_active(user)
    return profile is not None and profile.role in FINANCE_TYPE_PAGE_ROLES


def user_can_mark_paid(user, payment_request):
    """Return True if `user` may record `payment_request` as PAID.

    Finance, a status of APPROVED, and NEITHER the person who approved it NOR the person
    who raised it.

    THE APPROVER AND THE PAYER ARE DIFFERENT PEOPLE ON ONE REQUEST — the QC/Head
    precedent (design_views._other_gate_actor_conflict), applied to the last step: one
    person approving and then paying is one decision with two clicks. Per request, not
    per user — a Finance user who holds the flag pays everybody else's approvals as
    normal. With five Finance users this never deadlocks: somebody who did not approve
    it is always there to pay it.

    `approved_by` is a UserProfile and `requested_by` an auth.User (see the notes on
    those fields), so the two comparisons are made against different objects. A request
    approved before O4 has no `approved_by`, and that term then refuses nobody.
    """
    if payment_request is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None or profile.role not in PAYMENT_MARK_PAID_ROLES:
        return False
    if payment_request.status != payment_request.APPROVED:
        return False
    if payment_request.approved_by_id is not None and payment_request.approved_by_id == profile.pk:
        return False
    return payment_request.requested_by_id != user.pk


# ---------------------------------------------------------------------------
# Approvals S1 — who may raise, decide, record, withdraw and reassign
#
# AUTHORITY AND STATE ONLY. These say whether a person holds the right to act on a step
# in the state it is in now. The SAME-PERSON rules — the raiser never decides, one
# person never decides for two parties on one request — are NOT here: they live in one
# helper in approvals.py (approvals._same_person_refusal), which the chokepoint applies
# after these, so there is exactly one copy of them.
#
# Party and status values are spelled as literals ('pm', 'design', 'pending', 'open'),
# as `'procurement'` is in project_boq_is_group_locked(): this module imports no models,
# deliberately. They are the values of the APPROVAL_* constants in models.py.
# ---------------------------------------------------------------------------

# Who raises, and who records a decision on someone else's behalf (D-A4, D-A5). SCM is
# the data-entry proxy for vendors and contractors, so both rights are SCM's. Its own set
# rather than VENDOR_ORDER_RAISE_ROLES, so widening who may raise an order never silently
# widens who may ask for an approval.
APPROVAL_RAISE_ROLES = frozenset({'SCM'})

# Who may be NAMED as the approving party, by party. The design party is not a role: it
# is the is_design_head flag (see profile_can_be_approval_assignee below).
APPROVAL_ASSIGNEE_ROLES = {
    'pm':            frozenset({'PM'}),
    'site_engineer': frozenset({'Site Engineer'}),
}


def _approval_step_is_live(step):
    """A step anyone may act on now: pending, its turn has come, its request is open,
    and it belongs to the request's current round."""
    request = step.request
    return (step.verdict == 'pending'
            and step.activated_at is not None
            and request.status == 'open'
            and step.round == request.current_round)


def profile_can_be_approval_assignee(profile, party):
    """Return True if `profile` may be NAMED as the approver for `party`.

    PM: an active PM-role profile (D-A8 — SCM chooses from the PMs). Site Engineer: an
    active Site Engineer. Design: an active profile holding is_design_head — the Head,
    not a deputy, because the aging list attributes the step to the person named, and
    that is the Head (a deputy may still DECIDE it; see user_can_decide_approval_step).

    Takes a profile, not a user, because the person named is not the person asking.
    """
    if profile is None or not profile.is_active:
        return False
    if party == 'design':
        return bool(profile.is_design_head)
    roles = APPROVAL_ASSIGNEE_ROLES.get(party)
    return roles is not None and profile.role in roles


def user_can_raise_approval_request(user):
    """Return True if `user` may raise an approval request. SCM, by role."""
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return profile.role in APPROVAL_RAISE_ROLES


def user_can_decide_approval_step(user, step):
    """Return True if `user` holds the authority to decide `step` now.

    A design step: anyone with Design Head authority — the Head or his named deputy
    (D-A9); `decided_by` records which. A PM or Site Engineer step: its assignee, and
    nobody else — a PM who has left is replaced by reassigning the step, never by a
    colleague deciding it under the absent PM's name.

    The step must be live (_approval_step_is_live). The same-person rules are the
    chokepoint's, not this function's — see the section note.
    """
    if step is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    if not _approval_step_is_live(step):
        return False
    if step.party == 'design':
        return user_has_design_head_authority(user)
    return step.assignee_id == profile.pk


def user_can_record_proxy_decision(user, step):
    """Return True if `user` may record a decision on `step` on the decider's behalf.

    SCM only (D-A5), on a live step. A step already decided in PMS is not live, so a
    proxy record arriving after the real decision is refused here. Whether the person
    named as decider may decide the step is asked separately, of them, by the chokepoint.
    """
    if step is None:
        return False
    if not user_can_raise_approval_request(user):
        return False
    return _approval_step_is_live(step)


def user_can_withdraw_approval_request(user, request):
    """Return True if `user` may withdraw `request`.

    Any SCM user (the B2a precedent: SCM withdraws, not only the raiser), while the
    request is open or waiting for SCM's changes. Terminal states stay terminal.
    """
    if request is None:
        return False
    if not user_can_raise_approval_request(user):
        return False
    return request.status in ('open', 'changes_requested')


def user_can_reassign_approval_step(user, step):
    """Return True if `user` may hand `step` to a different assignee.

    SCM, on a pending step of an open request's current round. A step whose turn has
    not come (a contractor bill's PM while the Site Engineer is still deciding) may be
    reassigned too: the PM can leave before the bill reaches them.
    """
    if step is None:
        return False
    if not user_can_raise_approval_request(user):
        return False
    request = step.request
    return (step.verdict == 'pending'
            and request.status == 'open'
            and step.round == request.current_round)


# ---------------------------------------------------------------------------
# Approvals S2a — who may SEE a request, open the list, and answer a step
#
# The S1 predicates above say who may ACT on a step in the state it is in NOW. These say
# who may READ a request, and who is the RIGHT PERSON to answer a step whatever its state.
# The screens need both, for the payment_mark_paid split: who is asking is a fact about
# the caller, and a caller with no business on a request gets a 403; what changed while
# the page was open (the step closed, the request was withdrawn) is the chokepoint's
# ApprovalRefused, which a view shows as a message.
#
# Like the S1 section, spelled with literals and reached through relations; no models.
# ---------------------------------------------------------------------------

# Read EVERY request, whoever is named on it (Approvals spec v2, D-A15). SCM raises and
# records them all; CEO, Admin and System Admin read the portfolio. Finance is NOT here,
# unlike VENDOR_ORDER_PORTFOLIO_ROLES: its own set, so widening who reads every order
# never silently widens who reads every approval.
APPROVAL_PORTFOLIO_ROLES = frozenset({'SCM', 'CEO', 'Admin', 'System Admin'})

# Who may open the approvals list and sees its nav entry. PMs, for the steps they are
# named on. Design Head authority is added by user_can_view_approval_list(), because it
# is a flag and a deputy relation, not a role.
APPROVAL_LIST_ROLES = APPROVAL_PORTFOLIO_ROLES | frozenset({'PM'})


def user_can_view_approval_list(user):
    """Return True if `user` may open the approvals list — and so see the nav entry.

    SCM, PM, CEO, Admin and System Admin by role, and anyone with Design Head authority
    (the Head or a named deputy). What the list then SHOWS is narrower for everyone
    outside APPROVAL_PORTFOLIO_ROLES: approval_request_visibility_q(), the queryset form
    of user_can_view_approval_request().
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    if profile.role in APPROVAL_LIST_ROLES:
        return True
    return user_has_design_head_authority(user)


def user_can_view_approval_request(user, request):
    """Return True if `user` may read `request` — its details, attachments and every
    round's steps, decided or not.

    Admitted:
      * APPROVAL_PORTFOLIO_ROLES — SCM, CEO, Admin, System Admin — every request;
      * its raiser;
      * anyone who is, or was, the ASSIGNEE of any step in any round, a superseded one
        included: a PM whose step was reassigned away can still read what they were
        asked (D-A15);
      * anyone who DECIDED any step — a deputy who decided the Head's step;
      * anyone with Design Head authority, on a request that has a design step (D-A16);
      * Finance, on a contractor bill it has been asked to pay
        (user_can_view_forwarded_bill, D-A58, 5b) — one EXISTS query, Finance only.

    SCOPE GRANTS NOTHING (D-A2): a PM who can see a site named in the scope, but who is
    named on no step, is not admitted. Reads `request.steps.all()`, so a caller that
    prefetched the steps pays no query for the walk.
    """
    if request is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    if profile.role in APPROVAL_PORTFOLIO_ROLES:
        return True
    if request.raised_by_id == profile.pk:
        return True
    steps = list(request.steps.all())
    if any(step.assignee_id == profile.pk or step.decided_by_id == profile.pk
           for step in steps):
        return True
    if (any(step.party == 'design' for step in steps)
            and user_has_design_head_authority(user)):
        return True
    # Payments 5b (D-A58): Finance reads a contractor bill it has been asked to pay.
    return user_can_view_forwarded_bill(user, request)


def approval_request_visibility_q(user):
    """The queryset form of user_can_view_approval_request(): a Q over ApprovalRequest.

    Q() — everything — for APPROVAL_PORTFOLIO_ROLES; Q(pk__in=[]) — nothing — for a user
    with no profile. Joins `steps`, so the caller adds .distinct(). Keep the two in step:
    the list must never show a request its detail page would refuse, nor hide one it
    would admit.
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return Q(pk__in=[])
    if profile.role in APPROVAL_PORTFOLIO_ROLES:
        return Q()
    q = (Q(raised_by=profile)
         | Q(steps__assignee=profile)
         | Q(steps__decided_by=profile))
    if user_has_design_head_authority(user):
        q |= Q(steps__party='design')
    # user_can_view_forwarded_bill() as a Q (5b, ruling Q6). Finance cannot open the list
    # (user_can_view_approval_list), so this shows nothing today; it keeps the two rules
    # in step, as the note above asks.
    if profile.role in BILL_PAYER_ROLES:
        q |= Q(kind='contractor_bill', bill_detail__payments__isnull=False)
    return q


# ---------------------------------------------------------------------------
# Payments 5b — a contractor bill forwarded to Finance
#
# An approved bill is paid through PaymentRequest rows that point at it (5a, D-A56). SCM
# forwards it ("Request payment from Finance"); Finance approves, holds, rejects and pays
# those rows exactly as it does PO/PI payments. Finance was never a reader of approvals
# (APPROVAL_PORTFOLIO_ROLES leaves it out), so it needs one admission to open the bill it
# is paying — and only that bill.
# ---------------------------------------------------------------------------

# Who reads a bill because it is being paid (D-A58). Finance only: CEO, Admin and System
# Admin already read every request (APPROVAL_PORTFOLIO_ROLES). Its own set, so widening
# who pays never silently widens who reads approvals.
BILL_PAYER_ROLES = frozenset({'Finance'})


def user_can_view_forwarded_bill(user, request):
    """Return True if `user` may read `request` because they are asked to pay it (D-A58).

    Finance, on a CONTRACTOR BILL that at least one PaymentRequest points to — of any
    status, a rejected one included: Finance saw the bill when it acted, and a rejection
    does not unsee it. The full bill: amount, PDF, the Site Engineer's photos
    (approval_views.sees_bill asks this too).

    NEVER a bill nobody has forwarded, never a material approval, and never the approvals
    list or aging page — those keep their own role sets, which leave Finance out.

    One EXISTS query, and only for a Finance user on a contractor bill: every other role,
    and every material request, is answered without one. Reached through the request's
    own class, so this module still imports no model.
    """
    if request is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None or profile.role not in BILL_PAYER_ROLES:
        return False
    if request.kind != 'contractor_bill':
        return False
    return (type(request).objects
            .filter(pk=request.pk, bill_detail__payments__isnull=False).exists())


def user_can_request_bill_payment(user, request):
    """Return True if `user` may forward `request` to Finance for payment ("Request
    payment from Finance").

    SCM (VENDOR_ORDER_RAISE_ROLES — the role that raises every payment request), on an
    APPROVED contractor bill. Approval is final: nothing moves a request out of
    `approved`, so this term cannot go stale while the form is open.

    NOT REFUSED ON A DELETED SITE (ruling Q3), unlike user_can_request_order_payment():
    the work on a bill was confirmed and approved, and the contractor is still owed. The
    screens say the site has been deleted instead.

    Whether any of the bill is left to request is NOT asked here — that is the writer's
    check, made under a lock on the bill row (payments.create_bill_payment).
    """
    if request is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None or profile.role not in VENDOR_ORDER_RAISE_ROLES:
        return False
    return request.kind == 'contractor_bill' and request.status == 'approved'


def user_may_answer_approval_step(user, step):
    """Return True if `user` is the person who answers `step`, WHATEVER STATE IT IS IN.

    user_can_decide_approval_step() without the liveness term: a design step is answered
    by anyone with Design Head authority, any other step by its assignee. A view asks this
    to tell "not yours" (403) from "no longer open" — the latter is left to the
    chokepoint, whose refusal is a message, so a decision posted from a page that went
    stale is refused cleanly rather than denied.
    """
    if step is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    if step.party == 'design':
        return user_has_design_head_authority(user)
    return step.assignee_id == profile.pk


def user_can_resubmit_approval_request(user, request):
    """Return True if `user` may resubmit `request` now: SCM, while the request waits for
    SCM's changes. The same two terms resubmit_approval_request() refuses on; a screen
    asks this to decide whether to draw the Resubmit door."""
    if request is None:
        return False
    if not user_can_raise_approval_request(user):
        return False
    return request.status == 'changes_requested'


# Approvals 2c — who reads the aging list: every approver's waiting steps, turnaround
# and proxy share (D-A16). The same people as APPROVAL_PORTFOLIO_ROLES today, but its own
# set, so widening who reads every request never silently widens who reads everyone's
# figures.
APPROVAL_AGING_ROLES = frozenset({'SCM', 'CEO', 'Admin', 'System Admin'})


def user_can_view_approval_aging(user):
    """Return True if `user` may open the approval aging list. SCM, CEO, Admin and System
    Admin, by role. PMs and the Design Head see their own waiting steps on their
    dashboards, not each other's figures."""
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    return profile.role in APPROVAL_AGING_ROLES


# Approvals 3b — which PO/PI records an approved pre-order approval covers. Linking is
# optional: nothing warns about, blocks or counts a record without a link.


def user_can_link_approval_order(user, request):
    """Return True if `user` may link a PO/PI record to `request`, or remove a link.

    Any SCM user (D-A22), on an APPROVED material pre-order request. The vendor rule —
    the record's vendor must be the request's when the request names one — is about the
    record, not the caller, and is the chokepoint's (approvals.link_order_to_approval).
    """
    if request is None:
        return False
    if not user_can_raise_approval_request(user):
        return False
    return request.kind == 'material_pre_order' and request.status == 'approved'


# ---------------------------------------------------------------------------
# T1 — notification recipients. Who a role-addressed notification goes to: the people
# who hold the role or flag today and can still log in. Both active checks, because
# UserProfile.is_active is this app's soft deactivation and User.is_active is Django's;
# either one off means the person no longer works here. notify() drops inactive people
# again, so a call site that builds its list another way is still safe. No existing
# send uses these yet; call sites move onto them one at a time in later sessions.
# ---------------------------------------------------------------------------


def _active_profiles():
    """UserProfiles whose profile and login are both active."""
    # Imported at call time, not at the top: this module keeps its single `Q` import so
    # it never imports models (see the note at the top), which is what keeps it free of
    # circular imports. Same precedent as managed_project_ids_by_profile().
    from .models import UserProfile
    return UserProfile.objects.filter(is_active=True, user__is_active=True)


def active_design_heads():
    """Active holders of the Design Head flag, whatever their role (a flag, not a role:
    see UserProfile.is_design_head)."""
    return _active_profiles().filter(is_design_head=True)


def active_design_qc():
    """Active holders of the Design QC flag, whatever their role."""
    return _active_profiles().filter(is_design_qc=True)


def active_scm_users():
    """Active users with the SCM role."""
    return _active_profiles().filter(role='SCM')


def active_finance_users():
    """Active users with the Finance role."""
    return _active_profiles().filter(role='Finance')


def active_ceos():
    """Active users with the CEO role."""
    return _active_profiles().filter(role='CEO')


def active_admins():
    """Active users with the Admin role. System Admin is deliberately left out (ruling
    T-1, confirmed at the T1 go-ahead)."""
    return _active_profiles().filter(role='Admin')


# ---------------------------------------------------------------------------
# Contractor attendance — ATT-B1
# ---------------------------------------------------------------------------

#: The roles that log attendance on a site they work on (ATT-B1 ruling A). Managers
#: (PM / coordinators) log through user_can_manage_project() whatever their role.
ATTENDANCE_LOGGER_ROLES = frozenset({'Site Engineer'})

#: The roles that open any attendance photo (ATT-B1 ruling D). System Admin is
#: deliberately excluded.
ATTENDANCE_PHOTO_ROLES = frozenset({'SCM', 'Admin', 'CEO'})

#: The Project.status values attendance may be written in — the site is live. A copy of
#: the pair (COD_RECORDABLE_STATUSES, scheduling.ELIGIBLE_STATUSES; CX-B2 left these
#: write gates spelled out, see SECONDARY_FINDINGS):
#: there is no single "site is live" rule to call (SECONDARY_FINDINGS, ATT-B1).
ATTENDANCE_SITE_STATUSES = ('Active', 'In Progress')


def _attendance_site_open(project):
    """True when `project` is a live, not soft-deleted site attendance may be written on."""
    return (project is not None and not project.is_deleted
            and project.status in ATTENDANCE_SITE_STATUSES)


def user_can_log_attendance(user, project):
    """Return True if `user` may log a new contractor attendance entry on `project` today
    (ATT-B1 rulings 6, A).

    The site must be live (ATTENDANCE_SITE_STATUSES, not soft-deleted). Then: a Site
    Engineer who WORKS on the site (user_works_on_site — holding a task; never the site's
    QA/QC engineer, whose grant is view only), or anyone with management authority
    (user_can_manage_project — the PM and coordinators). Everyone else is refused,
    portfolio roles included: user_works_on_site() is True for CEO, Finance, SCM, Admin,
    BD and the Design Head on every site, which is why the role term is here and not left
    to that helper alone. Visibility is implied by both branches, so it is not asked.
    """
    if not _attendance_site_open(project):
        return False
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    # Role first: it costs no query, and only a Site Engineer pays user_works_on_site's.
    if profile.role in ATTENDANCE_LOGGER_ROLES and user_works_on_site(user, project):
        return True
    return user_can_manage_project(user, project)


def user_is_todays_attendance_recorder(user, project):
    """Return True if `user` recorded at least one non-voided attendance entry on
    `project` today (ATT-B1 ruling F).

    The one reason someone who can no longer see the site may still open its attendance
    page: a Site Engineer whose tasks were moved off it during the day keeps their own
    entries for the rest of that day. The page then shows them those entries and nothing
    else, and they may act only on them (user_can_change_attendance_today). It never
    admits anyone to the project overview. One query, asked only after
    user_can_view_project() has said no.
    """
    # Imported here, not at module top, so this module keeps its single top-level import
    # (see the head of the file); django.utils.timezone imports nothing from this app.
    from django.utils import timezone
    profile = getattr(user, 'profile', None)
    if profile is None or not _attendance_site_open(project):
        return False
    # Reverse relation only, as everywhere in this module: no model import.
    return project.contractor_attendance.filter(
        date=timezone.localdate(), recorded_by=profile, is_voided=False).exists()


def user_can_change_attendance_today(user, entry):
    """Return True if `user` may edit, mark time out on, or void `entry` now (ATT-B1
    rulings 6, F).

    Only on the entry's own IST day (timezone.localdate(), never date.today()), only
    while it is not voided, and only on a live site. Then: anyone who could log a new
    entry on the site (user_can_log_attendance), or the entry's own recorder even if
    their tasks were moved off the site today — their own entry, nobody else's. Nobody
    changes a past day in B1; B2 adds the PM / coordinator / Admin correction.

    The attendance writers ask this again under the row lock, so a view that skipped it,
    or a POST replayed after midnight, is still refused.
    """
    # Imported here, not at module top, so this module keeps its single top-level import
    # (see the head of the file); django.utils.timezone imports nothing from this app.
    from django.utils import timezone
    if entry is None or entry.is_voided:
        return False
    if entry.date != timezone.localdate():
        return False
    if not _attendance_site_open(entry.project):
        return False
    if user_can_log_attendance(user, entry.project):
        return True
    profile = getattr(user, 'profile', None)
    return profile is not None and entry.recorded_by_id == profile.pk


def user_can_view_attendance_photo(user, entry):
    """Return True if `user` may open `entry`'s group photo (ATT-B1 ruling 8, D).

    The recorder, the site's PM and coordinators (user_can_manage_project), and SCM,
    Admin and CEO (ATTENDANCE_PHOTO_ROLES). Everyone else who can see the entry — another
    Site Engineer on the site, Finance, BD, Design, the QA/QC engineer — sees it without
    the photo (ruling 8 names the photo audience; it is narrower than the entry's).

    Whether the user may see the entry at all is NOT asked here: the attendance page and
    the photo view refuse anyone who cannot open the page first. Role and recorder terms
    first, so only a remaining user pays the coordinator lookup.
    """
    profile = getattr(user, 'profile', None)
    if profile is None or entry is None:
        return False
    if entry.recorded_by_id == profile.pk:
        return True
    if profile.role in ATTENDANCE_PHOTO_ROLES:
        return True
    return user_can_manage_project(user, entry.project)


# ---------------------------------------------------------------------------
# Contractor attendance after the day — ATT-B2
# ---------------------------------------------------------------------------

#: The roles that correct past-day attendance and add late entries on any site, beside
#: the site's own PM and coordinators (ATT-B2 ruling 1). Admin only: SCM, Finance and the
#: CEO read attendance but do not rewrite it, and System Admin is left out as for photos.
ATTENDANCE_CORRECTOR_ROLES = frozenset({'Admin'})


def user_is_attendance_corrector(user, project):
    """Return True if `user` may correct `project`'s past attendance and add late entries
    to it (ATT-B2 rulings 1, 4): the site's PM or a coordinator (user_can_manage_project),
    or a role in ATTENDANCE_CORRECTOR_ROLES. Site Engineers never touch a past day; every
    other role reads it only.

    Any project status counts, only a soft-deleted site is refused (Zuber's ruling 4 at
    the ATT-B2 go-ahead): a crew's day still has to be put right for billing after the
    site has moved on to Completed or On Hold.

    The site-level half of user_can_correct_attendance(). The attendance page asks it
    once and pairs it with attendance_entry_correctable() per card, so a month of history
    does not pay a coordinator lookup per entry.
    """
    if project is None or project.is_deleted:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    # Role first: it costs no query, and only a remaining user pays the coordinator lookup.
    if profile.role in ATTENDANCE_CORRECTOR_ROLES:
        return True
    return user_can_manage_project(user, project)


def attendance_entry_correctable(entry):
    """True when `entry` is in a state a correction may touch: not voided (ruling 3, no
    un-void) and dated before today's IST date (timezone.localdate(), never
    date.today()). A today entry is changed through the same-day flow instead. Entry state
    only — who may correct is user_is_attendance_corrector()."""
    # Imported here, not at module top, so this module keeps its single top-level import
    # (see the head of the file); django.utils.timezone imports nothing from this app.
    from django.utils import timezone
    return entry is not None and not entry.is_voided and entry.date < timezone.localdate()


def user_can_correct_attendance(user, entry):
    """Return True if `user` may correct or void `entry` after its day (ATT-B2 rulings
    1-3): the entry is from before today and not voided, and `user` is a corrector on its
    site — PM, coordinator or Admin. A coordinator taken off the site loses it at once
    (edge case 4). The B2 writers ask this again under the entry's row lock."""
    return (attendance_entry_correctable(entry)
            and user_is_attendance_corrector(user, entry.project))


#: The roles that void an attendance entry on ANY day, today's included, on any site not
#: soft-deleted (ATT-V, DEL-A §10). Admin only; System Admin is left out as for
#: correctors. Kept apart from ATTENDANCE_CORRECTOR_ROLES on purpose: a role added there
#: must not also gain today's voids, and this set grants no same-day edit or time out.
ATTENDANCE_ANY_DAY_VOIDER_ROLES = frozenset({'Admin'})


def user_can_void_attendance_any_day(user, entry):
    """Return True if `user` may void `entry` whatever its date, today's included (ATT-V
    rulings Q1-Q3): the entry is not voided (no un-void), its site is not soft-deleted
    (any other status, as for a correction), and `user` holds a role in
    ATTENDANCE_ANY_DAY_VOIDER_ROLES. Role only, never the superuser flag.

    Asked by attendance.void_attendance() only, beside user_can_change_attendance_today()
    and user_can_correct_attendance(), so it widens the void and nothing else: an Admin
    still cannot edit or time out today's entry. The writer asks it under the row lock.
    """
    if entry is None or entry.is_voided:
        return False
    if entry.project is None or entry.project.is_deleted:
        return False
    profile = getattr(user, 'profile', None)
    return profile is not None and profile.role in ATTENDANCE_ANY_DAY_VOIDER_ROLES


def user_can_add_late_attendance(user, project):
    """Return True if `user` may add an entry for a missed day on `project` (ATT-B2 ruling
    4): the same correctors, on any not soft-deleted site. The 1-7 day window is the
    writer's rule (attendance.late_entry_window), not a permission."""
    return user_is_attendance_corrector(user, project)


def user_can_view_attendance_history(user, project):
    """Return True if `user` may see the Summary and History sections of `project`'s
    attendance page (ATT-B2 rulings 10, 11, 13): anyone who can see the site. A Site
    Engineer admitted only as today's recorder (ruling F) is not a viewer of the site, so
    they get False here and see today only."""
    return user_can_view_project(user, project)


def attendance_photo_entry_ids(user, project, entries):
    """Return the pks of `entries` (all on `project`) whose photo `user` may open — the
    BULK form of user_can_view_attendance_photo(), for the History section.

    WHY THIS EXISTS. The per-entry helper asks user_can_manage_project() for every card a
    coordinator or a non-recording viewer looks at, which is one coordinator query per card;
    90 days of history would run to hundreds. Here the manage question is asked once.

    INVARIANT: an entry is in the result exactly when user_can_view_attendance_photo()
    returns True for it — the recorder, ATTENDANCE_PHOTO_ROLES, or the site's managers.
    If one changes, change the other in the same edit (tests_attendance_b2 pins the two
    equal).
    """
    profile = getattr(user, 'profile', None)
    if profile is None:
        return set()
    if profile.role in ATTENDANCE_PHOTO_ROLES:
        return {entry.pk for entry in entries}
    manages = user_can_manage_project(user, project)
    return {entry.pk for entry in entries if manages or entry.recorded_by_id == profile.pk}


# ---------------------------------------------------------------------------
# Contractor attendance mapping — ATT-B3
# ---------------------------------------------------------------------------

#: The roles that map a "Contractor not listed" entry to a Vendor, and change a mapping
#: (ATT-B3 ruling 1). SCM owns the vendor master; Admin backs it up. The PM, Site
#: Engineers, Finance and the CEO never map — the PM corrects through ATT-B2 instead.
ATTENDANCE_MAPPER_ROLES = frozenset({'SCM', 'Admin'})


def user_can_map_attendance(user):
    """Return True if `user` may map not-listed attendance entries, and change a mapping,
    on any site (ATT-B3 rulings 1, 3): a role in ATTENDANCE_MAPPER_ROLES. Role only — not
    limited by entry date, project assignment or site status. Both mapper roles are
    portfolio-wide viewers, so a mapper sees every site anyway; the entry's own state is
    attendance_entry_mappable() / attendance_entry_remappable()."""
    profile = getattr(user, 'profile', None)
    return profile is not None and profile.role in ATTENDANCE_MAPPER_ROLES


def attendance_entry_mappable(entry):
    """True when `entry` is waiting for SCM mapping (ATT-B3 ruling 2): not voided, no
    contractor (the "Contractor not listed" path), and its site not soft-deleted. Entry
    state only — who may map is user_can_map_attendance()."""
    return (entry is not None and not entry.is_voided and entry.contractor_id is None
            and not entry.project.is_deleted)


def attendance_entry_remappable(entry):
    """True when `entry`'s mapping may be changed (ATT-B3 ruling 3, Zuber's ruling C): not
    voided, mapped (a contractor is set) and logged as a typed name to begin with
    (original_unlisted_name). An entry logged with a listed contractor from the start is
    corrected by the PM (ATT-B2), never re-mapped; one a correction put back to "not
    listed" is mapped again, not re-mapped. Entry state only."""
    return (entry is not None and not entry.is_voided and entry.contractor_id is not None
            and entry.original_unlisted_name != '' and not entry.project.is_deleted)


# ---------------------------------------------------------------------------
# Vendor attendance, all sites — ATT-B6
# ---------------------------------------------------------------------------

def user_can_view_vendor_attendance(user):
    """Return True if `user` may open "Vendor attendance", every site's contractor
    attendance for one day (ATT-B6 ruling 1): a role in ATTENDANCE_MAPPER_ROLES (SCM,
    Admin). The same set as the "Contractors to map" queue, on purpose: this page is where
    the unmapped crews it links to are found, and both roles already see every site
    (PORTFOLIO_VIEW_ROLES). Finance and the CEO get the billing page later, not this one;
    the PM and Site Engineers read their own sites' attendance pages. Role only."""
    profile = getattr(user, 'profile', None)
    return profile is not None and profile.role in ATTENDANCE_MAPPER_ROLES


# ---------------------------------------------------------------------------
# Tender-wide documents — TD-B1 (rulings R1-R9, TD_A_AUDIT.md)
#
# Every role and status decision for the feature lives here, in the named sets below
# (TD-B1 P2e option (a)): tender_documents.py, the views and the templates ask these
# helpers and never compare a role or status string themselves.
# ---------------------------------------------------------------------------

#: R1: the role that manages tender documents on every tender, beside the managers of a
#: site in that tender (user_can_manage_program).
TENDER_DOC_ADMIN_ROLES = frozenset({'Admin'})

#: R4: the portfolio roles in the Management only audience, beside whoever manages the
#: site (user_can_manage_project). System Admin is left out by omission, by ruling. This
#: is NOT MONEY_PORTFOLIO_ROLES, which includes System Admin; that set is not reused.
TENDER_DOC_MANAGEMENT_ROLES = frozenset({'SCM', 'Finance', 'CEO', 'Admin'})

#: R8: site statuses on which the tender documents card is hidden. Test sites still show
#: it (Project.is_test is not asked).
TENDER_DOC_HIDDEN_STATUSES = frozenset({'Cancelled'})


def tender_docs_enabled_for_site(project):
    """Return True if tender documents apply to `project` at all (R2, R8): an OPEX site,
    under a Program, not soft-deleted, and not in TENDER_DOC_HIDDEN_STATUSES.

    R2 is enforced by project_type, not by "has a Program": a CAPEX site can sit under a
    CAPEX Program (the model allows it, TD-A K2), and that site must not get the card.
    The Program test is still needed, because a legacy OPEX site could in principle have
    none. Residential never has a Program (_validate_program_link). Test-flagged sites
    are deliberately NOT excluded (R8). No query: every term is a column on the row.
    """
    if project is None:
        return False
    # OPEX only (R2): Residential and CAPEX sites are refused even when CAPEX has a Program.
    return (project.project_type == 'OPEX'
            and project.program_id is not None
            and not project.is_deleted
            and project.status not in TENDER_DOC_HIDDEN_STATUSES)


def user_can_manage_tender_documents(user, program):
    """Return True if `user` may upload, supersede or void `program`'s tender documents
    (R1): a role in TENDER_DOC_ADMIN_ROLES, or anyone who manages a live site in this
    tender — user_can_manage_program(), which is user_can_manage_project() over the
    Program's sites, so a PM or a coordinator of any one site qualifies and the right
    follows the seat through a handover (TD-A K12).

    Only an OPEX Program that is not soft-deleted takes tender documents (R2): a CAPEX
    Program is refused even for Admin, since none of its sites could ever show the card.
    user_can_manage_program() returns False for a creator who manages no site, so the
    Program-page creator fallback (user_can_access_program) never grants this.
    """
    if program is None or program.is_deleted or program.program_type != 'OPEX':
        return False
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    # Admin manages every tender's documents; everyone else only a tender in which they
    # manage a site. A PM of another tender, SCM, Finance, CEO and System Admin are refused.
    if profile.role in TENDER_DOC_ADMIN_ROLES:
        return True
    return user_can_manage_program(user, program)


def user_is_tender_doc_management(user, project):
    """Return True if `user` is in the Management only audience for `project` (R4):
    whoever manages the site (user_can_manage_project — its assigned PM and its
    coordinators, whatever their role string), or a role in TENDER_DOC_MANAGEMENT_ROLES
    (SCM, Finance, CEO, Admin).

    System Admin is NOT in it (ruling R4). Neither are a Site Engineer, Design, Design
    Head, BD, nor a PM or coordinator who sees the site only as its QA/QC engineer: they
    read Site team documents only. A deliberate twin of user_can_see_project_money(),
    not a reuse of it, because that one admits System Admin.
    """
    if project is None:
        return False
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    # Portfolio management roles first, at no query cost. System Admin falls through to
    # the manager test and is refused unless they manage the site.
    if profile.role in TENDER_DOC_MANAGEMENT_ROLES:
        return True
    return user_can_manage_project(user, project)


def user_can_view_tender_document(user, document, project):
    """Return True if `user` may see and open `document` on `project`'s tender documents
    card (R2, R4, R7, R8, R9).

    All of: tender documents apply to the site; the document belongs to the site's own
    Program (a link from another tender's card is refused); the document is neither
    voided nor superseded (only the latest of a chain is shown, R7); the user can see the
    OPEX site's drawings (user_can_view_site_drawings — every viewer of the site); and
    the document is Site team, or the user is in the Management only audience.

    Voided and superseded rows are read only through
    user_can_view_tender_document_history(), by management.
    """
    if document is None or not tender_docs_enabled_for_site(project):
        return False
    # A document of another tender is never shown on this site's card.
    if document.program_id != project.program_id:
        return False
    if document.voided_at is not None or document.superseded_by_id is not None:
        return False
    if not user_can_view_site_drawings(user, project):
        return False
    # Import inside the function to avoid a circular import at module level: this module
    # imports no models (see the note on its only top-level import), the same reason
    # managed_project_ids_by_profile() imports Project at call time.
    from .models import TENDER_DOC_SITE_TEAM
    # Site team documents are for everyone on the site; anything else is Management only.
    if document.visibility == TENDER_DOC_SITE_TEAM:
        return True
    return user_is_tender_doc_management(user, project)


def user_can_view_tender_document_history(user, project):
    """Return True if `user` may see `project`'s superseded and voided tender documents
    (R7): the Management only audience on a site where tender documents apply. The Site
    team never sees history — only the latest live version of a Site team document.

    Site visibility is not asked separately: every member of the management audience can
    already see the site (TENDER_DOC_MANAGEMENT_ROLES are all PORTFOLIO_VIEW_ROLES, and a
    manager of the site sees it through user_can_view_project's first branch).
    """
    # Management only, and only where the card exists at all.
    return (tender_docs_enabled_for_site(project)
            and user_is_tender_doc_management(user, project))


def user_can_manage_tender_documents_on_site(user, project):
    """Return exactly user_can_manage_tender_documents(user, project.program), asked from
    one site, in a bounded number of queries (TD-B3 ruling A).

    WHY A SECOND FORM. user_can_manage_tender_documents() goes through
    user_can_manage_program(), which loads every live site of the tender and asks
    user_can_manage_project() of each — about two queries per site. On a tender of a few
    hundred sites that is hundreds of queries on every overview load and every manage
    page request. Ruling A: every place the tender documents feature asks "may this user
    manage the tender's documents?" from a site (the overview card's Manage link, the
    manage page gate, the history arm of user_can_open_tender_document) asks this
    instead. user_can_manage_tender_documents() and user_can_manage_program() are left
    unchanged; the Program pages still use the latter (SECONDARY_FINDINGS, TD-B3).

    Same answer, in this order:
      1) no Program, or a soft-deleted or non-OPEX Program: False (R2) — the Program row
         (one query unless the caller select_related it);
      2) no profile: False; a role in TENDER_DOC_ADMIN_ROLES: True (R1);
      3) a manager of THIS live site: True — user_can_manage_project(), free when the
         caller select_related assigned_pm and the user is the site's PM, else the
         coordinators query;
      4) otherwise one exists() over the tender's live sites through
         manageable_projects_q(), the documented queryset form of
         user_can_manage_project(), so it selects exactly the sites the per-site loop in
         user_can_manage_program() would have found.
    At most 3 queries when project.assigned_pm is loaded (every caller in this feature
    loads it); agreement with user_can_manage_tender_documents() is pinned for every
    user and site in tests_tender_documents_b3.
    """
    if project is None or project.program_id is None:
        return False
    program = project.program
    # R2: only a live OPEX Program takes tender documents, even for Admin.
    if program.is_deleted or program.program_type != 'OPEX':
        return False
    profile = getattr(user, 'profile', None)
    if profile is None:
        return False
    # R1: Admin manages every tender's documents. Everyone else must manage a live site
    # in this tender; SCM, Finance, CEO and System Admin are refused unless they do.
    if profile.role in TENDER_DOC_ADMIN_ROLES:
        return True
    # This site first: its PM or a coordinator manages the tender without a site scan.
    # A soft-deleted site does not count, as in user_can_manage_program().
    if not project.is_deleted and user_can_manage_project(user, project):
        return True
    # Any other live site of the tender, in one query. distinct() is not needed for
    # exists(), though the coordinators leg of the Q traverses an M2M.
    return (program.sites.filter(is_deleted=False)
            .filter(manageable_projects_q(profile)).exists())


def user_can_open_tender_document(user, document, project):
    """Return True if `user` may open `document`'s file from `project`'s pages (TD-B3
    ruling B3-d) — the open view's last gate.

    A CURRENT document (neither voided nor superseded) opens for exactly the people who
    see it on the card: user_can_view_tender_document().

    A HISTORY row (superseded or voided, R7) opens only where tender documents apply to
    the site, the row belongs to the site's own Program, and the user either sees this
    site's history (user_can_view_tender_document_history: the Management only audience)
    or manages the tender's documents (user_can_manage_tender_documents_on_site, the
    bounded form of user_can_manage_tender_documents — ruling A). The second leg
    is what lets a manager of site A open a history row from site B's manage page in the
    same tender (the B2 site-A/site-B finding). A Site Engineer is in neither, so an SE
    can never open a history row, Site team or not.

    Site visibility is the caller's first check (the open view runs user_can_view_project
    before this); it is asked again for current documents only because
    user_can_view_tender_document() includes it.
    """
    if document is None:
        return False
    # Current document: the card's own rule, so a link can never open what the card hides.
    if document.voided_at is None and document.superseded_by_id is None:
        return user_can_view_tender_document(user, document, project)
    # History row: never on a site without tender documents, never another tender's row,
    # and only for management of this site or a manager of the tender (B3-d).
    if not tender_docs_enabled_for_site(project):
        return False
    if document.program_id != project.program_id:
        return False
    return (user_can_view_tender_document_history(user, project)
            or user_can_manage_tender_documents_on_site(user, project))


def visible_tender_documents(user, project, *, site_view_checked=False):
    """Return the queryset of `project`'s CURRENT tender documents that `user` may see on
    the site card (TD-B3 ruling B3-e): none, Site team only, or all.

    It answers user_can_view_tender_document() for a whole list at once, and must agree
    with it for every document (pinned by tests_tender_documents_b3): the base checks —
    tender documents apply to the site, the user can see the OPEX site, the user is or is
    not in the Management only audience — are asked ONCE here, not per document. The
    per-document terms of that helper (same Program, not voided, not superseded,
    visibility) become the queryset filter.

    `site_view_checked=True` is for a caller that has itself just asked
    user_can_view_project(user, project) and refused on False — project_overview, whose
    gate is the first half of user_can_view_site_drawings(); the second half (OPEX) is
    inside tender_docs_enabled_for_site(). It skips re-asking that gate, whose queries
    would repeat the page's own (the DR-2 site_drawings_context precedent). Every other
    caller leaves it False.

    The queryset is unordered beyond the model's own ordering (newest first) and carries
    no select_related; the caller adds what it prints.
    """
    # Import inside the function to avoid a circular import at module level: this module
    # imports no models (see the note on its only top-level import), the same reason
    # user_can_view_tender_document() imports TENDER_DOC_SITE_TEAM at call time.
    from .models import TENDER_DOC_SITE_TEAM, TenderDocument
    # Base check 1: no card on Residential, CAPEX, Cancelled or deleted sites (R2, R8).
    if not tender_docs_enabled_for_site(project):
        return TenderDocument.objects.none()
    # Base check 2: only someone who can see the OPEX site reads anything on it.
    if not site_view_checked and not user_can_view_site_drawings(user, project):
        return TenderDocument.objects.none()
    # This site's tender, current versions only (R7) — the same two column terms as
    # forms_tender_documents.active_tender_documents().
    documents = TenderDocument.objects.filter(
        program_id=project.program_id, voided_at__isnull=True, superseded_by__isnull=True)
    # Base check 3, asked once: the Management only audience sees everything; everyone
    # else on the site sees Site team documents only (R4, R9).
    if user_is_tender_doc_management(user, project):
        return documents
    return documents.filter(visibility=TENDER_DOC_SITE_TEAM)


# ---------------------------------------------------------------------------
# DASH-B1 — the common Site Dashboard: whose sites, and who sees the payment figure
# ---------------------------------------------------------------------------

# Roles that see EVERY live site on the common dashboard (DASH-B1 decision D1). The same
# five roles that already see every project through user_can_view_project(): CEO,
# Finance, SCM and Admin via PORTFOLIO_VIEW_ROLES, System Admin via its own branch (D-4).
# Its own set, not PORTFOLIO_VIEW_ROLES widened, for the reason MONEY_PORTFOLIO_ROLES
# gives: that set's comment documents the dashboards that query everything, and adding
# System Admin to it would also widen every other reader of it.
DASHBOARD_PORTFOLIO_ROLES = frozenset({'CEO', 'Finance', 'SCM', 'Admin', 'System Admin'})

# Roles that see only the sites they manage. Ownership itself is never compared here: it
# comes from manageable_projects_q(), the queryset form of user_can_manage_project().
DASHBOARD_MANAGER_ROLES = frozenset({'PM', 'Project Coordinator'})


def dashboard_live_sites():
    """Return every Project the Site Dashboard's Live list can ever count, for no one in
    particular: rule D9, not soft-deleted, not a test site, and (CX-B2 P2) a live status
    or Draft — Project.LIVE_SITE_STATUSES + NOT_YET_LIVE_SITE_STATUSES. Completed and
    Cancelled sites are not live: they have their own tabs. Drafts are included.

    THE ONE PLACE D9 is written. sites_visible_on_dashboard() narrows this by role, and
    site_breakdown.site_breakdown() (TB-1) reads it for a tender's sites with no viewer, so
    the tender page's "Sites in execution" and the dashboard tile cannot disagree. Pure
    queryset, no role test: who may see a figure built on it is the caller's question.
    A caller that must keep Completed sites (money pages, task holders) reads
    dashboard_not_cancelled_sites() instead.
    """
    # Import inside the function to avoid a circular import at module level: this module
    # imports no models (see the note on its only top-level import), the same reason
    # sites_visible_on_dashboard() imports Project at call time.
    from .models import Project

    return Project.objects.filter(
        is_deleted=False, is_test=False,
        status__in=Project.LIVE_SITE_STATUSES + Project.NOT_YET_LIVE_SITE_STATUSES)


def dashboard_not_cancelled_sites():
    """Return every not soft-deleted, non-test Project except a Cancelled one: the work-open
    and not-yet-live statuses (Project.WORK_OPEN_SITE_STATUSES + NOT_YET_LIVE_SITE_STATUSES).
    This is the scope dashboard_live_sites() had before CX-B2.

    For the readers that keep a Completed site (CX-B2 answer 7): the Finance dashboard's
    type cards and the CAPEX and RESCO pages (a money scope, so the Residential card still
    equals the Finance Head's booked-sites count), the goods-received register and the
    Activity report's open tasks per person (work-open: tasks and deliveries can still
    move on a Completed site, A5). Pure queryset, no role test.
    """
    # Import inside the function to avoid a circular import at module level: this module
    # imports no models (see the note on its only top-level import).
    from .models import Project

    return Project.objects.filter(
        is_deleted=False, is_test=False,
        status__in=Project.WORK_OPEN_SITE_STATUSES + Project.NOT_YET_LIVE_SITE_STATUSES)


def sites_visible_on_dashboard(user, statuses=None):
    """Return the Project queryset the common Site Dashboard shows `user` (DASH-B1).

    `statuses` (CX-B2 P3): None for the Live tab, dashboard_live_sites(); a tuple of
    statuses for a closed tab (Completed or Cancelled), applied to the same not deleted,
    non-test base. Who sees which site does not change between tabs: the role rule below
    runs first, then the tab's status filter.

    THE ONE PLACE the dashboard's site scope is decided; the data layer
    (site_dashboard.build_site_cards) starts from this and filters nothing by role itself.

        PM, Project Coordinator   the sites user_can_manage_project() is True for
        CEO, Finance, SCM, Admin,  every site
        System Admin, Design Head
        anyone else               none (Site Engineer, Design, BD, no profile)

    THEN D9, applied here once for every role through dashboard_live_sites(): test sites
    (is_test), soft-deleted sites, and Completed and Cancelled sites (CX-B2) never appear
    on the Live tab. Drafts DO appear, at the bottom of every sort.

    A QA/QC ENGINEER'S SITES ARE NOT ADDED. A PM who is the QA/QC engineer on a site
    someone else manages does not see that site here (ruling 4, 9 Nov); QA/QC grants
    visibility of the site's own pages, not a seat on the portfolio dashboard.

    Returned as `pk__in` a subquery rather than the ownership Q with .distinct(): the
    coordinators leg is an M2M, so filtering on it directly can duplicate rows, and a
    .distinct() queryset breaks the grouped annotations the data layer adds on top. The
    subquery keeps one row per project whatever the caller does next.
    """
    # Import inside the function to avoid a circular import at module level: this module
    # imports no models (see the note on its only top-level import), the same reason
    # managed_project_ids_by_profile() imports Project at call time.
    from .models import Project

    profile = getattr(user, 'profile', None)
    # A user with no UserProfile (a createsuperuser account) has no role and manages
    # nothing, so it sees no sites, the same answer every helper above gives it.
    if profile is None:
        return Project.objects.none()

    if statuses is None:
        live = dashboard_live_sites()
    else:
        live = Project.objects.filter(is_deleted=False, is_test=False, status__in=statuses)

    # Portfolio roles and the Design Head see every live site: their remit is the whole
    # portfolio, exactly as user_can_view_project() already answers for them. Design Head
    # is the UserProfile.is_design_head flag (deputy excluded), read the way
    # _project_visibility() reads it, so the two cannot disagree about who the Head is.
    if profile.role in DASHBOARD_PORTFOLIO_ROLES or getattr(profile, 'is_design_head', False):
        return live

    # PM and Project Coordinator see only the sites they manage: assigned PM or
    # coordinator, through manageable_projects_q() so the ownership rule stays the one
    # user_can_manage_project() applies. Everyone else is blocked below: a Site Engineer
    # works from their own task dashboard (D1), and Design and BD have dashboards of their
    # own that this one does not replace.
    if profile.role in DASHBOARD_MANAGER_ROLES:
        managed = Project.objects.filter(manageable_projects_q(profile)).values('pk')
        return live.filter(pk__in=managed)

    return Project.objects.none()


def user_can_view_site_dashboard(user):
    """True when `user` may open the Site Dashboard page (DASH-B2 decision E3): PM,
    Project Coordinator, CEO, Finance, SCM, Admin, System Admin and the Design Head.

    Exactly the people sites_visible_on_dashboard() answers with a real scope, read from
    the same two role sets and the same is_design_head flag, so the page never opens for
    someone it would always show empty. The nav link (base.html, through the
    context_processors.site_dashboard_nav processor) and the view both call this helper,
    so they cannot disagree.
    Everyone else gets the 403 every wrong-role dashboard gives (role_required's
    _forbidden): a Site Engineer works from their own task dashboard (D1); Design and BD
    have dashboards of their own that this one does not replace. Not project-scoped, so
    it costs no query.
    """
    profile = getattr(user, 'profile', None)
    # No profile: no role, so no dashboard; blocked like every other helper here.
    if profile is None:
        return False
    # Portfolio roles and the Design Head see every live site; PM and coordinator see the
    # sites they manage. Anyone else has no scope on this dashboard, so is refused.
    return (profile.role in DASHBOARD_PORTFOLIO_ROLES
            or profile.role in DASHBOARD_MANAGER_ROLES
            or bool(getattr(profile, 'is_design_head', False)))


def user_sees_payment_totals(user):
    """True when `user` may see the per-site open payment-request figure on the common
    dashboard (DASH-B1 decision D8): CEO, Finance, SCM, Admin and System Admin.

    The figure is INDICATIVE — PaymentRequest.project is only the lowest site on an order —
    so it is a portfolio reader's number. A PM or coordinator does not get it even on the
    sites they manage (D8): they read their sites' real payments on the project page,
    where user_can_see_project_money() admits them. This is NOT a money-visibility rule;
    the activity feed's money rows still follow user_can_see_project_money() (ruling 3).

    Reads MONEY_PORTFOLIO_ROLES, the AF-1 portfolio money audience, rather than a new set:
    D8's five roles are exactly that set, so who sees money everywhere and who sees this
    figure cannot drift apart. Not project-scoped, so it costs no query.
    """
    profile = getattr(user, 'profile', None)
    # No profile: no role, so no portfolio money audience; blocked like every other
    # money check in this module.
    if profile is None:
        return False
    # Only the portfolio money roles; PMs, coordinators, Design Head and everyone else are
    # blocked because the per-site figure is an approximation meant for portfolio readers.
    return profile.role in MONEY_PORTFOLIO_ROLES


def user_sees_money_activity_on_dashboard(user):
    """True when `user` sees EVERY money row in the common dashboard's activity feeds
    (DASH-B1 ruling 3): CEO, Finance, SCM, Admin and System Admin.

    The dashboard-wide half of user_can_see_project_money(): that predicate answers True
    for a MONEY_PORTFOLIO_ROLES role before it asks about the project, and this helper is
    exactly that role term, so the feed and the project page's Recent activity card admit
    the same people. site_dashboard._money_rows_q() reads it once per card build.

    FALSE DOES NOT MEAN "NO MONEY ROWS". A PM or coordinator gets False here but still sees
    money rows on the sites they manage: _money_rows_q() adds that leg through
    manageable_projects_q(), the queryset form of user_can_manage_project(), which is the
    other half of user_can_see_project_money().

    The Design Head gets False and, managing no site, sees no money row anywhere, although
    the dashboard shows them every site (sites_visible_on_dashboard). Their remit is the
    design pipeline, not purchasing; seeing a site is not seeing its money, the same answer
    user_can_see_project_money() gives them on the project page. Not project-scoped, so it
    costs no query.
    """
    profile = getattr(user, 'profile', None)
    # No profile: no role and no managed site, so no money audience; blocked like every
    # other money check in this module.
    if profile is None:
        return False
    # Only the portfolio money roles see money rows on every site. PM and coordinator are
    # left to the managed-site leg in _money_rows_q(); Design Head, Site Engineer, Design
    # and BD are blocked because they work on sites, not on their purchasing (AF-1).
    return profile.role in MONEY_PORTFOLIO_ROLES


# ---------------------------------------------------------------------------
# FIN-M-B5-1 — a site's BD (Project.bd, ruling FR7). The site BD owns the M1 reminder
# and, with the PM side, the M2/M3 reminders (FR48). Later FIN-M-B5 sessions ask
# user_is_site_bd() and nothing else. The role string lives here and nowhere else
# (site_bd.py and the backfill command import SITE_BD_ROLE).
# "Active" is the pair every recipient query uses: UserProfile.is_active (this app's
# soft deactivation) AND User.is_active (Django's login gate) — either one off means the
# person no longer works here.
# ---------------------------------------------------------------------------

#: UserProfile.role of a BD user. The Task side spells it 'BD / Sales' (Task.BD); this is
#: the profile side, which is what Project.bd points at.
SITE_BD_ROLE = 'BD'

#: UserProfile.role of a PM. Read only by the BD backfill, to say WHY an OCR task's
#: holder was not made the site's BD ("held by a PM" vs another role).
SITE_PM_ROLE = 'PM'

#: Who may set, change or clear ANY site's BD (FIN-M-B5-1 ruling 5): the portfolio
#: administrators. Not BD (a BD would be choosing who owns their own reminders). Since
#: BD-1b (ruling BD8) the PM side may also set the BD, but only on sites they manage —
#: that per-site rule is user_can_set_site_bd_on(), not this set; this set stays the
#: company-wide rule, which the backfill's --actor and the milestone import still use.
SITE_BD_SET_ROLES = frozenset({'CEO', 'Admin', 'System Admin'})


def active_bd_profiles():
    """BD profiles whose profile AND login are active — the people who may be made a
    site's BD. A queryset, so callers compose it (form choices, the "No BD set" query)
    without a second round trip."""
    return _active_profiles().filter(role=SITE_BD_ROLE)


def profile_is_active_bd(profile):
    """True when `profile` is a BD whose profile and login are both active. The per-row
    form of active_bd_profiles(), for the backfill command, which already holds the
    assignee with its user (select_related) and must not query per site."""
    if profile is None:
        return False
    return (profile.role == SITE_BD_ROLE and profile.is_active
            and profile.user.is_active)


def user_is_site_bd(user, project):
    """True only when `user` is `project`'s BD (Project.bd) and is still an active BD.

    Who passes: the one person set as the site's BD, while their role is BD and their
    profile and login are both active. Who is blocked, and why:
      * another BD — BD ownership is per site (FR12), not portfolio-wide;
      * the site's BD once deactivated or moved to another role — a stale holder must
        not keep owning the site's client money; the site then shows on "No BD set";
      * a PM, anyone else, anonymous — not the site's BD.
    Costs no query: compares ids on the already-loaded profile.
    """
    if project is None or project.bd_id is None:
        return False
    profile = _user_and_profile_active(user)
    if profile is None or profile.role != SITE_BD_ROLE:
        return False
    return project.bd_id == profile.pk


def site_has_active_bd(project):
    """True when `project` has a BD who is still an active BD (role BD, profile and login
    active) — the opposite of being on the "No BD set" list (site_bd.sites_without_bd).

    Reads `project.bd` and its user. project_overview loads both with select_related
    ('bd__user'), so there it costs no query; elsewhere it costs one."""
    if project is None or project.bd_id is None:
        return False
    return profile_is_active_bd(project.bd)


#: The roles that can reach set_milestone_amounts at all; which SITES is
#: user_can_set_milestone_amounts() below. Coordinators since OCF-B2c (Q1): they may already
#: edit each amount on its own, and once all three are set only the three together can change.
MILESTONE_AMOUNT_ROLES = frozenset({SITE_BD_ROLE, SITE_PM_ROLE, 'Project Coordinator'})


def user_can_set_milestone_amounts(user, project, can_manage=None):
    """Return True if `user` may set the M1-M3 agreed amounts on `project` (BD6/FR47,
    rulings K1-K5; OCF-B2c Q1). The one rule behind set_milestone_amounts, the milestone
    card's BD pencil, the Done-gate pop-up and the "Change all three amounts" button, so the
    page and the server never disagree.

    Allowed:
      * the site's own BD while still an active BD (user_is_site_bd) — K1, R6: the BD sets
        M1-M3 from the final proposal, on their own site;
      * the site's assigned PM and its ACTIVE coordinators (user_can_manage_project()) — K4:
        the PM side keeps every amount edit it has.
    Blocked, and why:
      * a coordinator whose profile or login is inactive — user_can_manage_project() has no
        active check of its own;
      * a PM or coordinator of another site;
      * a manager whose role is none of MILESTONE_AMOUNT_ROLES (a coordinator moved to
        another role): the view refuses that role, so the button must too;
      * any other BD — BD ownership is per site (FR12), so a BD may not rewrite the
        commercial terms of another BD's client (K1);
      * every BD on a site with no BD, or whose BD is no longer an active BD — amounts then
        come from the PM side or Finance (K2, K3);
      * a BD whose own profile or login is inactive (K3; user_is_site_bd checks the viewer);
      * anyone else.

    set_milestone_amounts asks MILESTONE_AMOUNT_ROLES first and then this, on the site as
    locked. Finance is not asked here: it records receipts and sets no agreed amount.

    The site BD is asked first because it costs no query (ids on loaded rows). `can_manage`
    is user_can_manage_project(user, project) when the caller already has it
    (project_overview, milestone_card_mode); left None it is asked here, which costs the
    coordinator lookup for anyone but the assigned PM.
    """
    # BD6/FR47 (10/18 Dec): the site BD, then the PM side; nobody else.
    if project is None or project.is_deleted:
        return False
    if user_is_site_bd(user, project):
        return True
    profile = getattr(user, 'profile', None)
    if profile is None or profile.role not in MILESTONE_AMOUNT_ROLES:
        return False
    if can_manage is None:
        can_manage = user_can_manage_project(user, project)
    if not can_manage:
        return False
    # The assigned PM as always; anyone managing as a coordinator must be active (Q1).
    return (project.assigned_pm_id == profile.pk
            or _user_and_profile_active(user) is not None)


def milestone_card_shows_no_bd_line(user, project, mode):
    """True when the milestone card should tell a BD "No BD set for this site — ask the PM
    to set one." (BD6/FR47, ruling K2).

    Shown to: a BD viewer (role BD) whose card is read-only (`mode` is
    milestone_card_mode()'s answer, 'read') on a site with no active BD — so the BD knows
    why they cannot set the amounts and who can fix it. Not shown to a BD who manages the
    site (they get the manager form), on a site whose BD is active (the amounts are that
    BD's), or to any other role (the PM side sets the BD itself; CEO/Admin see the BD line
    in the header). Costs no query on project_overview (see site_has_active_bd)."""
    profile = getattr(user, 'profile', None)
    if mode != 'read' or profile is None or profile.role != SITE_BD_ROLE:
        return False
    return not site_has_active_bd(project)


def user_can_set_site_bd(user):
    """True when `user` may set, change or clear a site's BD (FIN-M-B5-1 ruling 5).

    Allowed: CEO, Admin and System Admin, with an active profile and login — the
    administrators who already see every site. Blocked: everyone else, BD included (see
    SITE_BD_SET_ROLES), and anyone deactivated, whose login might still work. Not
    project-scoped: the Residential-only rule belongs to the view, which refuses a tender
    site whatever the role. The COMPANY-WIDE rule only: the overview's pencil and the
    set-BD view ask user_can_set_site_bd_on(), which also admits the PM side on sites
    they manage (BD-1b, BD8); the backfill's --actor asks this one, so it stays
    administrators only.
    """
    profile = _user_and_profile_active(user)
    return profile is not None and profile.role in SITE_BD_SET_ROLES


def user_can_set_site_bd_on(user, project, can_manage=None):
    """True when `user` may set, change or clear `project`'s BD from the overview's pencil
    (BD-1b, ruling BD8, 10 Dec 2026).

    Allowed, with an active profile AND login:
      * CEO, Admin and System Admin on any site (user_can_set_site_bd, the company-wide
        rule the backfill's --actor still uses);
      * the PM side on a site they manage — the assigned PM and the site's Coordinators
        (user_can_manage_project) — with the same powers: set, change, clear. Most sites
        never got a BD while only the administrators could choose one, and the PM side
        knows who sold the site.
    Blocked, and why:
      * a PM or Coordinator of ANOTHER site — BD choice is per site, like management;
      * a PM who sees the site only as its QA/QC engineer (CL-I) — that grant is view and
        inspection, not management, so user_can_manage_project answers False;
      * a deactivated profile or login — user_can_manage_project has no active check of
        its own (logged in SECONDARY_FINDINGS, BD-1b), so the check is made here first;
      * BD, SE, Finance, SCM, Design and everyone else.
    Not scope: the Residential / live / non-test rule is site_bd.bd_scope_projects()'s,
    asked by the view (404) and again by set_site_bd() under the row lock.

    `can_manage` is the caller's own user_can_manage_project(user, project) answer, when
    it already has one: the overview computes it once (is_assigned_pm), and asking again
    would cost a Coordinator-leg query for every viewer who is not the assigned PM. None
    means work it out here. Either way the answer is the same.
    """
    # Active profile and login first: an inactive Coordinator must not pass through the
    # management arm below, which does not look at either flag.
    if _user_and_profile_active(user) is None or project is None:
        return False
    # Company-wide setters: no project question to ask, and no query.
    if user_can_set_site_bd(user):
        return True
    # The PM side, on sites they manage only (BD8).
    if can_manage is None:
        can_manage = user_can_manage_project(user, project)
    return bool(can_manage)


def sites_visible_on_bd_dashboard(user):
    """The sites on `user`'s BD home (dashboard_bd): list and tiles (BD-1, ruling BD1,
    9 Dec 2026).

    Who sees what: a BD sees the non-deleted Residential sites in
    Project.WORK_OPEN_SITE_STATUSES (CX-B2 P4: a Completed site still owes money and
    still has open tasks, so it stays on the BD home; a Cancelled one leaves) where they are the site's BD (Project.bd) OR hold any task — any status, Not
    Applicable included, because holding the row is the working relationship. Two BDs
    on one site both see it. Test sites stay listed, as before BD-1 (ruling Q4).

    Who is blocked, and why: tender (OPEX/RESCO) and CAPEX sites never appear, whatever
    the BD holds there — no BD has ever worked on one, and before BD-1 they were 120 of
    the 164 rows a BD scrolled past (BD1). Anyone without a profile gets nothing.
    dashboard_bd is reachable by the BD role only (@role_required), so this helper is
    never asked to widen anyone else's view.

    A DASHBOARD LIST ONLY (BD2): who may open a project page is still
    user_can_view_project(), whose BD branch stays portfolio-wide. A BD can open a
    tender site's URL exactly as before; it is just not on their home.

    One query: an Exists subquery for the held task, not a join, so a BD holding forty
    tasks on one site still gets one row and no .distinct() is needed. The caller adds
    prefetches, annotations and ordering.
    """
    # Imported at call time, not at the top: this module keeps its single `Q` import so
    # it never imports models, which is what keeps it free of circular imports. Same
    # precedent as _active_profiles().
    from django.db.models import Exists, OuterRef
    from .models import Project, Task

    profile = getattr(user, 'profile', None)
    if profile is None:
        return Project.objects.none()
    # The held-task leg: any Task on the outer site assigned to this profile.
    holds_task = Task.objects.filter(phase__project=OuterRef('pk'), assigned_to=profile)
    return (Project.objects
            .filter(is_deleted=False, status__in=Project.WORK_OPEN_SITE_STATUSES,
                    project_type='Residential')
            .filter(Q(bd=profile) | Q(Exists(holds_task))))


# FIN-M-AB (ruling FR23): who the milestone amount import may name as --actor. Finance
# fills the sheet (Santosh or Payal); CEO, Admin and System Admin are the administrators
# who may set site data by hand (SITE_BD_SET_ROLES). BD is left out on purpose: BD checks
# the imported figures afterwards and must not be the one who loaded them.
MILESTONE_AMOUNT_IMPORT_ROLES = frozenset({'Finance'}) | SITE_BD_SET_ROLES


def user_can_import_milestone_amounts(user):
    """True when `user` may be named as --actor of import_milestone_amounts (FIN-M-AB).

    Allowed: Finance, CEO, Admin and System Admin (MILESTONE_AMOUNT_IMPORT_ROLES), with an
    active profile AND login, so the log never names someone who has left. Blocked: every
    other role — BD (who checks the figures after the import), PM, SCM and the rest — and
    anyone deactivated. Not project-scoped: the command's scope rules decide which sites
    it may write.
    """
    profile = _user_and_profile_active(user)
    return profile is not None and profile.role in MILESTONE_AMOUNT_IMPORT_ROLES


# ---------------------------------------------------------------------------
# FIN-M-B5-2 — client payment receipts (PaymentReceipt). Who may record, query, answer,
# confirm, reject, undo a confirmation, or complete a legacy amount, and who may open a
# receipt's page (FIN-M-B5-4a). projects/receipts.py asks these before every write and
# AGAIN under the row lock; the B5-3/B5-4a screens ask them to decide what to draw.
#
# EVERY HELPER refuses anonymous users and anyone whose profile or login is inactive
# (_user_and_profile_active), so a person who has left can never move client money.
# ---------------------------------------------------------------------------

#: The role that checks receipts against the bank (FR2) and may record on any milestone
#: (FR11).
RECEIPT_FINANCE_ROLES = frozenset({'Finance'})

#: Administrators who never record a receipt (D6), even if some site lists them as its PM
#: or a coordinator: they do not take client money.
RECEIPT_NON_RECORDER_ROLES = frozenset({'CEO', 'Admin', 'System Admin'})

#: The milestones the site's BD may record on (FR44, 18 Dec — supersedes FR12's "M1
#: only"): M1, M2 and M3. Kept as an explicit list rather than "any milestone" so a
#: milestone added later is not opened to the BD without a ruling. Spelt as strings
#: because this module imports no models; a test pins it equal to PaymentMilestone's
#: names.
RECEIPT_BD_MILESTONES = frozenset({'M1', 'M2', 'M3'})

#: R2: receipts exist on Residential sites only.
RECEIPT_PROJECT_TYPE = 'Residential'

#: D6: no receipt is recorded on a Cancelled site. Draft and On Hold sites are allowed —
#: M1 is taken at Draft (R5), and money can arrive while a site is on hold.
RECEIPT_CLOSED_SITE_STATUSES = frozenset({'Cancelled'})


def receipt_site_open_for_recording(project):
    """True when a receipt may be RECORDED on `project` (D6): not soft-deleted (R3),
    Residential (R2), and not Cancelled. Test sites are allowed — other pages already
    leave them out of totals. No query: reads loaded fields only."""
    return (not project.is_deleted
            and project.project_type == RECEIPT_PROJECT_TYPE
            and project.status not in RECEIPT_CLOSED_SITE_STATUSES)


def _receipt_finance_profile(user):
    """The active Finance profile of `user`, or None."""
    profile = _user_and_profile_active(user)
    if profile is None or profile.role not in RECEIPT_FINANCE_ROLES:
        return None
    return profile


def _receipt_statuses():
    """The PaymentReceipt class, read for its status constants."""
    # import inside function to avoid circular import at module level: this module stays
    # model-free (see the note at the top), the same precedent as _active_profiles().
    from .models import PaymentReceipt
    return PaymentReceipt


def _receipt_project_live(receipt):
    """R3: nothing is done to a receipt on a soft-deleted site. The site is reached
    through the receipt's milestone."""
    return not receipt.milestone.project.is_deleted


def _is_receipt_recorder(profile, receipt):
    """Q9: the person who recorded the receipt, or — on a legacy row — the Finance user
    who typed its figures (completed_by), counts as its recorder."""
    return profile.pk in (receipt.recorded_by_id, receipt.completed_by_id)


def user_can_record_receipt(user, milestone, can_manage=None):
    """True when `user` may record a receipt on `milestone` (D6, FR1, FR8, FR11, FR44).

    `can_manage` is user_can_manage_project(user, milestone.project) when the caller
    already has it (project_overview does, for the card's "Record receipt" button — B5-3),
    so asking about three milestones costs no query. Left None, it is asked here, which
    costs the coordinator lookup for anyone but the assigned PM. The writers in
    receipts.py never pass it: they ask afresh, and again under the row lock.

    Allowed, on a live, non-Cancelled Residential site (Draft and test sites included):
      * an active Finance user, on any milestone (FR11);
      * the site's BD (Project.bd, still an active BD), on M1, M2 and M3 (FR44, 18 Dec —
        the client's first contact hears of every payment first);
      * the PM side — the assigned PM or a coordinator of the site — on any milestone (FR8).
    Blocked, and why:
      * CEO, Admin, System Admin — they do not take client money (D6);
      * another BD — BD ownership is per site: only the site's own BD records there;
      * an inactive coordinator, PM or BD, and anyone deactivated — a person who has left
        must not record money (the active-profile check);
      * everyone on a deleted, Cancelled or non-Residential site.
    No "any active BD" fallback for a site with no BD set (ruling Q6): FR12 says the
    site's BD.
    """
    profile = _user_and_profile_active(user)
    if profile is None:
        return False
    project = milestone.project
    # D6/R2/R3: the site decides first, whatever the role.
    if not receipt_site_open_for_recording(project):
        return False
    # D6: administrators never record, even where a site lists them.
    if profile.role in RECEIPT_NON_RECORDER_ROLES:
        return False
    # FR11: Finance records on any milestone.
    if profile.role in RECEIPT_FINANCE_ROLES:
        return True
    # FR44 (18 Dec): site BD records M1–M3. Only the site's own active BD
    # (user_is_site_bd, no query); another BD falls through to the PM-side check and is
    # refused there, as there is no "any BD" fallback (ruling Q6).
    if milestone.milestone_name in RECEIPT_BD_MILESTONES and user_is_site_bd(user, project):
        return True
    # FR8: the assigned PM or a coordinator. The actor-is-active check above is what makes
    # this "assigned PM + ACTIVE coordinators" (project_managers()' rule) without building
    # the list: an inactive coordinator never reaches this line.
    if can_manage is None:
        can_manage = user_can_manage_project(user, project)
    return bool(can_manage)


def user_can_query_receipt(user, receipt):
    """True when `user` may query `receipt` (D8, FR19).

    Allowed: an active Finance user, while the receipt is `recorded`. Blocked: anyone
    else; the receipt's recorder or legacy completer, even as Finance (FR11, Q9 — a query
    is part of the check, and nobody checks their own record); any other status (a
    queried receipt already has its open query); a receipt on a deleted site.
    """
    profile = _receipt_finance_profile(user)
    if profile is None:
        return False
    if receipt.status != _receipt_statuses().RECORDED:
        return False
    if _is_receipt_recorder(profile, receipt):
        return False
    return _receipt_project_live(receipt)


def user_can_answer_receipt_query(user, receipt, open_query=None, can_record=None):
    """True when `user` may answer `receipt`'s open query (D7, Q9).

    `can_record` is user_can_record_receipt(user, receipt.milestone) when the caller
    already knows it (FIN-M-B5-4a: the record page's list, whose every viewer passed that
    gate to see the page), so a list of queried receipts costs no coordinator lookup per
    row. Left None, it is asked here. The writer never passes it.

    Allowed, while the receipt is `queried`: its recorder (or legacy completer), or anyone
    who may record on its milestone NOW — which covers a recorder who has since left.
    Blocked: the person who raised the open query (applied when `open_query` is passed;
    the writer always passes it) — a Finance user may record on any milestone, so without
    this they could answer their own query; anyone deactivated; a deleted site.
    A CANCELLED site does not stop the recorder answering (ruling Q2): only new recordings
    are refused there, so on such a site the second route (may record now) is closed and
    only the recorder or completer answers.
    """
    profile = _user_and_profile_active(user)
    if profile is None:
        return False
    if receipt.status != _receipt_statuses().QUERIED:
        return False
    if not _receipt_project_live(receipt):
        return False
    # The asker does not answer their own question.
    if open_query is not None and open_query.raised_by_id == profile.pk:
        return False
    if _is_receipt_recorder(profile, receipt):
        return True
    if can_record is None:
        can_record = user_can_record_receipt(user, receipt.milestone)
    return bool(can_record)


def user_can_confirm_receipt(user, receipt):
    """True when `user` may confirm `receipt` against the bank (D4, D8, FR2, FR11).

    Allowed: an active Finance user, while the receipt is `recorded`. Blocked: the
    receipt's recorder and its legacy completer, even as Finance — nobody confirms their
    own record (FR11, D2); a `queried` receipt, which must be answered first so the trail
    shows the answer (D4); a confirmed, rejected or amount-needed receipt; a deleted site.
    """
    profile = _receipt_finance_profile(user)
    if profile is None:
        return False
    if receipt.status != _receipt_statuses().RECORDED:
        return False
    if _is_receipt_recorder(profile, receipt):
        return False
    return _receipt_project_live(receipt)


def user_can_reject_receipt(user, receipt):
    """True when `user` may reject `receipt` (D8, FR19).

    Allowed: any active Finance user — the recorder included, since rejecting a wrong
    unconfirmed record is how it is withdrawn (D5) — while the receipt is `recorded` or
    `queried`. Blocked: anyone else; a confirmed receipt (FR35: a confirmation is first
    undone by user_can_unconfirm_receipt, which puts it back to `recorded`) and a
    rejected one (final); an amount-needed row (it is completed, not rejected); a deleted
    site. The reason is required by the writer.
    """
    profile = _receipt_finance_profile(user)
    if profile is None:
        return False
    statuses = _receipt_statuses()
    if receipt.status not in (statuses.RECORDED, statuses.QUERIED):
        return False
    return _receipt_project_live(receipt)


def user_can_unconfirm_receipt(user, receipt):
    """True when `user` may undo `receipt`'s confirmation (FIN-M-B5-4a, ruling FR35).

    Allowed: any active Finance user — the original confirmer and the recorder included,
    because undoing confirms nothing; FR11 is applied again when it is re-confirmed —
    while the receipt is `confirmed`, on a live site, Cancelled included (ruling 7, as
    confirm and reject under FR28). Blocked: anyone else; any other status (a rejected
    receipt stays final); a deleted site. The note is required by the writer.
    """
    profile = _receipt_finance_profile(user)
    if profile is None:
        return False
    if receipt.status != _receipt_statuses().CONFIRMED:
        return False
    return _receipt_project_live(receipt)


def user_is_receipt_finance(user):
    """True when `user` is an active Finance user — the people who check receipts against
    the bank (FR2). The Finance work page asks this to decide whether to draw its two
    client-receipt sections and their tile (FIN-M-B5-4a, ruling 4): CEO, Admin and System
    Admin read that page but never open a receipt, so they do not see them. No query."""
    return _receipt_finance_profile(user) is not None


def user_can_view_receipt(user, receipt, can_manage=None):
    """True when `user` may open `receipt`'s page and its proof (FIN-M-B5-4a, F5).

    Allowed, on a site that is not deleted:
      * any active Finance user — they check every receipt (FR2);
      * the receipt's recorder, or a legacy row's completer (Q9), whatever has changed
        since — they answer its queries, even on a site Cancelled later (FR28);
      * anyone who may record on that milestone NOW (user_can_record_receipt): the PM
        side and the site's BD, each on M1-M3 (FR44) — the people who answer for it
        when the recorder has left.
    Blocked, and why:
      * CEO, Admin and System Admin — they do not open a receipt's PAGE or its proof
        (F5). This governs the receipt page only: the Finance Head page's own history
        lines (amount, date received, person, event) show to everyone who may open that
        page (FIN-M-B5-8 ruling Q5; H3, H5, H12), and only its LINK to this page asks
        this helper;
      * everyone else who can see the site (another BD, SE, SCM …);
      * anyone deactivated.
    `can_manage` is passed through to user_can_record_receipt (see there). Finance and
    the administrators are decided by role alone, so a Finance work list of any length
    costs no query; the recorder branch compares loaded ids.
    """
    profile = _user_and_profile_active(user)
    if profile is None:
        return False
    if not _receipt_project_live(receipt):
        return False
    # FR2: Finance opens every receipt.
    if profile.role in RECEIPT_FINANCE_ROLES:
        return True
    # F5: administrators read totals, not receipts.
    if profile.role in RECEIPT_NON_RECORDER_ROLES:
        return False
    # Q9: the recorder (or legacy completer) always reaches their own record.
    if _is_receipt_recorder(profile, receipt):
        return True
    # FR28: whoever may record on the milestone now answers for it.
    return user_can_record_receipt(user, receipt.milestone, can_manage=can_manage)


def user_can_complete_receipt_amount(user, receipt):
    """True when `user` may type a legacy receipt's figures from the bank statement (D2).

    Allowed: an active Finance user, while the receipt is `amount_needed`. Blocked: anyone
    else; any other status; a deleted site. Whoever completes it is stored and may not
    confirm it (FR11).
    """
    profile = _receipt_finance_profile(user)
    if profile is None:
        return False
    if receipt.status != _receipt_statuses().AMOUNT_NEEDED:
        return False
    return _receipt_project_live(receipt)


# ---------------------------------------------------------------------------
# FIN-P-B1 — the EPC profit report's Finance record (EpcProfitRecord). Who may read the
# report, enter figures, enter a site's order amount, and confirm a row (F4, F11, F17,
# F19). projects/epc_profit.py asks these before every write and AGAIN under the row lock.
#
# EVERY HELPER refuses anonymous users and anyone whose profile or login is inactive
# (_user_and_profile_active): a person who has left must not read or move profit figures.
# ---------------------------------------------------------------------------

#: Who reads the profit report besides the Finance Head (F11). System Admin is left out on
#: purpose: it administers accounts, not money, and the report shows cost and profit.
EPC_PROFIT_VIEW_ROLES = frozenset({'CEO', 'Admin'})

#: Who enters every figure, adds customers by hand, leaves out, brings back and links
#: (F11, F17). The Finance Head is a Finance user and so is included.
EPC_PROFIT_ENTRY_ROLES = frozenset({'Finance'})


def user_can_view_epc_profit(user):
    """True when `user` may read the EPC profit report (F11).

    Allowed: the Finance Head (user_is_finance_head), and an active CEO or Admin
    (EPC_PROFIT_VIEW_ROLES). Blocked: plain Finance users — they enter figures but the
    report is the Head's — BD (who sees only their own order amounts, F19), System Admin,
    SCM, PM and every other role, and anyone inactive. No query beyond the profile load.
    """
    profile = _user_and_profile_active(user)
    if profile is None:
        return False
    return profile.role in EPC_PROFIT_VIEW_ROLES or user_is_finance_head(user)


def user_can_enter_epc_profit(user):
    """True when `user` may enter any figure on any record (F11, F17).

    Allowed: an active Finance user, the Finance Head included. Blocked: everyone else —
    BD may enter only the order amount of their own sites (user_can_enter_epc_order_amount);
    CEO and Admin read the report but do not enter; anyone inactive. Not record-scoped:
    the writer refuses a confirmed row whoever asks.
    """
    profile = _user_and_profile_active(user)
    return profile is not None and profile.role in EPC_PROFIT_ENTRY_ROLES


def user_can_confirm_epc_profit(user):
    """True when `user` may confirm a row or undo a confirmation (F4, F6).

    Allowed: the Finance Head only, including on rows he entered himself (F4). Blocked:
    other Finance users, CEO, Admin and everyone else; anyone inactive; a Head flag left
    on a non-Finance role (user_is_finance_head ignores it).
    """
    return user_is_finance_head(user)


def user_can_enter_epc_order_amount(user, project):
    """True when `user` may set the order amount on `project`'s record (F17, F19).

    Allowed: an active Finance user on any record, including a hand-added customer
    (project None); and the site's own BD (user_is_site_bd) on that site. Blocked: a BD
    on another BD's site or on a hand-added customer — BD ownership is per site; a site's
    BD once deactivated or moved to another role; every other role; anyone inactive.
    This says nothing about clearing: only Finance clears a figure (the writer checks).
    """
    if user_can_enter_epc_profit(user):
        return True
    return user_is_site_bd(user, project)


# ZD-1 (Zuber, 12 Dec 2026): who may be named as --actor of clear_zoho_target_dates.
# Admin and System Admin, the two administrator roles. No other helper says exactly
# this: active_admins() leaves System Admin out (ruling T-1) and returns recipients, and
# SITE_BD_SET_ROLES admits the CEO, whom this ruling excludes.
ADMIN_DATA_CORRECTION_ROLES = frozenset({'Admin', 'System Admin'})


def user_is_active_admin_or_system_admin(user):
    """True when `user` is an Admin or System Admin whose login and profile are both
    active (ZD-1 ruling on the command's actor).

    Allowed: role Admin or System Admin, with User.is_active and UserProfile.is_active.
    Blocked: the CEO (ZD-1: a data correction is an administrator's act, not the CEO's),
    every other role, anyone without a profile, and anyone deactivated on either model,
    because an audit row must never name someone who has left.
    """
    profile = _user_and_profile_active(user)
    return profile is not None and profile.role in ADMIN_DATA_CORRECTION_ROLES


# ---------------------------------------------------------------------------
# CX-B1 — closing a Residential site: cancel, undo a cancellation, Mark Completed, reopen
#
# Who may act (rulings CX1, CX5, CX7 and the CX-B1 pre-flight answers, 16 Dec 2026):
#     cancel          the site's BD and the PM side (not the CEO, not the Admin: CX1)
#     undo / reopen   the PM side, the CEO and the Admin (CX5; reopen as undo)
#     Mark Completed  the PM side, the CEO and the Admin (CX7)
# "PM side" is the assigned PM, while active and still a PM (F1), and the site's active
# coordinators. "Admin" is role Admin alone; System Admin is not included (Q1).
# Each helper also carries the site rule (Residential, not deleted, the starting status,
# A2 and A9), so a template asks one question. projects/project_status.py, the only
# writer of these four statuses, asks the same helper again under the project's row lock.
# ---------------------------------------------------------------------------

#: The two closed statuses. Commissioned is shown as "Completed" (CX10, A8): the stored
#: value never changed, only its label.
PROJECT_STATUS_CANCELLED = 'Cancelled'
PROJECT_STATUS_COMPLETED = 'Commissioned'

#: A2: the statuses a site may be cancelled from, and marked Completed from. Never Draft:
#: an unstarted site is deleted by the Admin, as before.
CANCELLABLE_STATUSES = ('Active', 'In Progress', 'On Hold')
COMPLETABLE_STATUSES = ('Active', 'In Progress')

#: A9: the only project type the four actions exist on. A tender site is closed by its
#: own workflow (HOTO), which is not built here.
CLOSE_ACTION_PROJECT_TYPE = 'Residential'


def _is_active_admin(user):
    """True for an active Admin (CX-B1 Q1): role Admin with an active login and profile.
    System Admin is deliberately left out, as in active_admins() (ruling T-1)."""
    profile = _user_and_profile_active(user)
    return profile is not None and profile.role == 'Admin'


def user_can_run_day_one(user):
    """True when `user` may apply the CX-B3 day-one command (mark_finished_sites_completed,
    P6): an active Admin, role Admin alone (CX-B1 Q1). Blocked: System Admin, the CEO, PMs
    and everyone else — the command marks many sites Completed at once with no PM
    involved, a release step the Admin runs; and any deactivated login or profile, so a
    left Admin's username cannot be borrowed. Asked by the command before anything and
    by project_status.mark_completed_day_one() for every site."""
    return _is_active_admin(user)


def _is_active_ceo(user):
    """True for an active CEO: role CEO with an active login and profile."""
    profile = _user_and_profile_active(user)
    return profile is not None and profile.role == 'CEO'


def _is_active_pm_side(user, project, can_manage=None):
    """True when `user` is on `project`'s PM side, as the four close actions read it.

    Allowed: the assigned PM while their login and profile are active and their role is
    still PM (F1: project_managers() and user_can_manage_project() do not check either,
    so a PM who left or changed role would otherwise keep the power), and the site's
    coordinators while active. Blocked: everyone else, including a PM of another site.

    `can_manage` is the caller's user_can_manage_project() answer when it has one (the
    overview computes it once). For a user who is not the assigned PM it can only have
    come from the coordinator leg, so it is used as that leg's answer and costs no query.
    """
    profile = _user_and_profile_active(user)
    if profile is None or project is None:
        return False
    is_assigned_pm = project.assigned_pm_id == profile.pk
    if is_assigned_pm and profile.role == 'PM':
        return True
    if not is_assigned_pm and can_manage is not None:
        return bool(can_manage)
    # An assigned PM whose role changed may still sit on the site as a coordinator.
    return project.coordinators.filter(pk=profile.pk).exists()


def _closable_site(project):
    """True for a Residential site that is not deleted (A9). No query."""
    return (project is not None and not project.is_deleted
            and project.project_type == CLOSE_ACTION_PROJECT_TYPE)


def user_can_cancel_project(user, project, can_manage=None):
    """True when `user` may cancel `project` now (CX1, A2, A9).

    Allowed: the site's BD (user_is_site_bd: still an active BD) and the PM side
    (_is_active_pm_side), on a Residential site that is Active, In Progress or On Hold.
    On a site with no BD, the PM side only. Blocked, and why: the CEO and the Admin (CX1
    names the site's BD or PM: the people who sold and run the site decide), another
    site's BD or PM, anyone deactivated, every other role, and any other status or type.
    The active O&M handover refusal is the writer's, asked under the lock (Q7).
    """
    if not _closable_site(project) or project.status not in CANCELLABLE_STATUSES:
        return False
    return user_is_site_bd(user, project) or _is_active_pm_side(user, project, can_manage)


def _ceo_admin_or_pm_side(user, project, can_manage):
    """The CX5 / CX7 people: an active CEO, an active Admin, or the PM side."""
    return (_is_active_ceo(user) or _is_active_admin(user)
            or _is_active_pm_side(user, project, can_manage))


def user_can_undo_cancel(user, project, can_manage=None):
    """True when `user` may undo `project`'s cancellation (CX5): the CEO, the Admin or
    the PM side, on a Cancelled Residential site. Blocked: the site's BD (CX5 does not
    name them: a cancellation is undone by the people who run the company or the site),
    Finance, SE and everyone else, and anyone deactivated."""
    if not _closable_site(project) or project.status != PROJECT_STATUS_CANCELLED:
        return False
    return _ceo_admin_or_pm_side(user, project, can_manage)


def user_can_complete_project(user, project, can_manage=None):
    """True when `user` may mark `project` Completed (CX7): the CEO, the Admin or the PM
    side, on a Residential site that is Active or In Progress. Blocked: the site's BD,
    Finance, SE and everyone else (completion is the execution side's declaration), and
    anyone deactivated."""
    if not _closable_site(project) or project.status not in COMPLETABLE_STATUSES:
        return False
    return _ceo_admin_or_pm_side(user, project, can_manage)


def user_can_reopen_project(user, project, can_manage=None):
    """True when `user` may reopen a Completed `project` (pre-flight Q3: the same people
    as undo and Mark Completed): the CEO, the Admin or the PM side, on a Residential site
    whose stored status is Commissioned. Blocked as for user_can_complete_project. The
    active O&M handover refusal is the writer's, asked under the lock (A3)."""
    if not _closable_site(project) or project.status != PROJECT_STATUS_COMPLETED:
        return False
    return _ceo_admin_or_pm_side(user, project, can_manage)


def active_finance_heads():
    """Active Finance Heads (CX-B1 A6, Q4): the flag AND a role in
    FINANCE_HEAD_HOLDER_ROLES, as user_is_finance_head() reads it, so a flag left on
    after a role change is ignored."""
    return _active_profiles().filter(role__in=FINANCE_HEAD_HOLDER_ROLES, is_finance_head=True)


def active_om_heads():
    """Active O&M heads (CX-B1 A6, Q4): the flag AND a role in OM_HOLDER_ROLES, as
    user_is_om() reads it, so a flag left on after a role change is ignored."""
    return _active_profiles().filter(role__in=OM_HOLDER_ROLES, is_om=True)


def active_pm_side_profiles(project):
    """The PM side as recipients (CX-B1 A6, F1): the assigned PM only while their login
    and profile are active and their role is PM, then the coordinators whose login and
    profile are active. A list, PM first; user loaded with each, because notify() reads
    user.is_active. NOT project_managers(), which keeps an inactive PM."""
    people = []
    pm = project.assigned_pm
    if pm is not None and pm.is_active and pm.user.is_active and pm.role == 'PM':
        people.append(pm)
    seen = {p.pk for p in people}
    # What it fetches: the site's coordinators whose profile and login are both active,
    # with their users, in one query. A PM also listed as a coordinator is kept once.
    for coord in (project.coordinators.filter(is_active=True, user__is_active=True)
                  .select_related('user')):
        if coord.pk not in seen:
            seen.add(coord.pk)
            people.append(coord)
    return people


# ---------------------------------------------------------------------------
# CX-B1 (A5) — task writes on a closed site
#
# ONE GATE for every task write path. A live site (any status but Cancelled and
# Commissioned) is unchanged. A Cancelled site refuses every task write, except the
# Finance flows that must keep working after a cancellation (refunds and receipts, CX2):
# a move caused by a milestone (from_milestone), and a Finance-role task moved by an
# active Finance user. receipts.follow_confirmation_task() never comes here: it is
# exempt by construction (its own writer, apply_confirmation_task_status). A Completed
# site keeps its closing paperwork open (status moves, approvals, N/A, due dates,
# checklists, attachments, issues, comments) but takes no new tasks, renames or
# assignments; the handover's own move (from_handover) is a status move and so allowed.
# ---------------------------------------------------------------------------

TASK_WRITE_STATUS = 'status'
TASK_WRITE_APPROVAL = 'approval'            # submit, approve, reject
TASK_WRITE_NOT_APPLICABLE = 'not_applicable'
TASK_WRITE_ASSIGN = 'assign'
TASK_WRITE_DUE_DATE = 'due_date'
TASK_WRITE_CHECKLIST = 'checklist'
TASK_WRITE_ATTACHMENT = 'attachment'        # upload and delete
TASK_WRITE_ISSUE = 'issue'                  # raising an issue on a task (Q9)
TASK_WRITE_COMMENT = 'comment'              # a comment or reply on a task (Q9)
TASK_WRITE_ADD = 'add'
TASK_WRITE_RENAME = 'rename'
TASK_WRITE_KINDS = frozenset({
    TASK_WRITE_STATUS, TASK_WRITE_APPROVAL, TASK_WRITE_NOT_APPLICABLE, TASK_WRITE_ASSIGN,
    TASK_WRITE_DUE_DATE, TASK_WRITE_CHECKLIST, TASK_WRITE_ATTACHMENT, TASK_WRITE_ISSUE,
    TASK_WRITE_COMMENT, TASK_WRITE_ADD, TASK_WRITE_RENAME,
})
#: A5: what a Completed site refuses. Everything else stays open for closing paperwork.
COMPLETED_SITE_REFUSED_KINDS = frozenset({TASK_WRITE_ADD, TASK_WRITE_RENAME, TASK_WRITE_ASSIGN})
#: Task.assigned_role of a Finance task. Written as the literal: this module imports no
#: models (see the note at the top).
FINANCE_TASK_ROLE = 'Finance'


def site_task_write_allowed(project, kind, *, user=None, task=None, from_milestone=False,
                            from_handover=False):
    """True when a task write of `kind` may happen on `project` (CX-B1 A5).

    Reads the project's status only, so it answers the same whatever the type. Asks no
    query: `user`'s profile and `task` are already loaded by every caller.

      * live site (not Cancelled, not Commissioned): always True.
      * Cancelled: False, except `from_milestone` (Finance invoicing and receiving after
        a cancellation, CX2) and a status move of a Finance-role `task` by an active
        Finance `user`. `from_handover` is not an exception: no handover is recorded on
        a cancelled site.
      * Commissioned (shown as Completed): False only for adding, renaming and assigning;
        `from_handover` is a status move and so allowed.

    Raises ValueError for an unknown `kind`: a programming error, never a person's.
    """
    if kind not in TASK_WRITE_KINDS:
        raise ValueError(f'site_task_write_allowed(): unknown kind {kind!r}')
    status = getattr(project, 'status', None)
    if status == PROJECT_STATUS_CANCELLED:
        if from_milestone:
            return True
        if kind == TASK_WRITE_STATUS and task is not None \
                and task.assigned_role == FINANCE_TASK_ROLE:
            profile = _user_and_profile_active(user)
            return profile is not None and profile.role == FINANCE_TASK_ROLE
        return False
    if status == PROJECT_STATUS_COMPLETED:
        return kind not in COMPLETED_SITE_REFUSED_KINDS
    return True


# ---------------------------------------------------------------------------
# STOR-B1a (19 Dec 2026): who may open a stored task file, project document or
# checklist photo through files/<kind>/<pk>/.
# ---------------------------------------------------------------------------

#: ST5 (19 Dec), Q3: the roles that may open a DELETED file, or any file of a deleted
#: site. Admin and System Admin, which are unrestricted everywhere else; CEO is not.
DELETED_FILE_READER_ROLES = frozenset({'Admin', 'System Admin'})


def _user_can_open_stored_file(user, project, *, deleted, uploaded_by_self):
    """The one rule behind the three file helpers below.

    Allowed, with an active login AND an active profile:
      * a deleted file, or any file of a soft-deleted site — DELETED_FILE_READER_ROLES
        only. ST5 overrides ST4 (Q5): the uploader of a deleted file is refused too,
        because deleting it is the decision that it should no longer be read.
      * a live file — its uploader, always (ST4: even after the task was reassigned or
        the person lost the site, so My Documents keeps working); or anyone who can see
        the site (user_can_view_project), which is who sees the page the file is on.
    Everyone else is refused: a file is no wider than the page that lists it.

    Queries: none beyond user_can_view_project(), and that is asked only when the
    person is not the uploader of a live file.
    """
    profile = _user_and_profile_active(user)
    if profile is None:
        return False
    if deleted or project is None or project.is_deleted:
        return profile.role in DELETED_FILE_READER_ROLES
    if uploaded_by_self(profile):
        return True
    return user_can_view_project(user, project)


def user_can_open_task_file(user, attachment):
    """May `user` open TaskAttachment `attachment`? Rule: _user_can_open_stored_file().
    The caller loads attachment.task.phase.project (select_related), so this asks no
    query for the project."""
    # ST4/ST5 (19 Dec): uploaded_by is a UserProfile, compared by id (no query).
    return _user_can_open_stored_file(
        user, attachment.task.phase.project, deleted=attachment.is_deleted,
        uploaded_by_self=lambda profile: attachment.uploaded_by_id == profile.pk)


def user_can_open_project_document(user, doc):
    """May `user` open ProjectDocument `doc`? Rule: _user_can_open_stored_file().
    The caller loads doc.project (select_related)."""
    # ST4/ST5 (19 Dec): uploaded_by is a UserProfile, compared by id (no query).
    return _user_can_open_stored_file(
        user, doc.project, deleted=doc.is_deleted,
        uploaded_by_self=lambda profile: doc.uploaded_by_id == profile.pk)


def user_can_open_checklist_photo(user, completion):
    """May `user` open the photo on ChecklistItemCompletion `completion`? Rule:
    _user_can_open_stored_file(). The caller loads completion.task.phase.project.

    A completion has no soft delete of its own, so only a deleted site makes it a
    deleted file. Its uploader is `checked_by` (a User, not a profile): the answer view
    writes the photo and checked_by in the same save, every time, so whoever answered
    last is whoever attached the photo now on the row."""
    # ST4/ST5 (19 Dec): checked_by is an auth User, compared by id (no query).
    return _user_can_open_stored_file(
        user, completion.task.phase.project, deleted=False,
        uploaded_by_self=lambda profile: completion.checked_by_id == profile.user_id)


#: STOR-P2b (19 Dec 2026): the roles that may be the --actor of make_photo_thumbnails.
#: The same two roles as DELETED_FILE_READER_ROLES, kept as a separate set because the
#: question is different: who may run a bucket-wide data step, not who may read a file.
PHOTO_THUMB_BACKFILL_ROLES = frozenset({'Admin', 'System Admin'})


def user_can_backfill_photo_thumbnails(user):
    """May `user` be the actor of make_photo_thumbnails --apply? (STOR-P2b.)

    Allowed: Admin and System Admin, with an active login AND an active profile. The
    command reads and writes stored files of every site, deleted sites included (pre-
    flight answer Q1), which only these two roles may open (ST5). Blocked: everyone
    else, CEO included — the CEO does not open a deleted site's files either — and
    anyone deactivated, so the run's log line never names someone who has left.
    """
    profile = _user_and_profile_active(user)
    return profile is not None and profile.role in PHOTO_THUMB_BACKFILL_ROLES


# ---------------------------------------------------------------------------
# STOR-B1b (19 Dec 2026): who may open a vendor-order document or an approval
# attachment through files/<kind>/<pk>/. Neither model has a deleted or withdrawn
# state (both are append-only), so there is no ST5 branch here.
# ---------------------------------------------------------------------------

def user_can_open_order_document(user, doc):
    """May `user` open VendorOrderDocument `doc` — a PO, PI, invoice or other file?

    Allowed, with an active login AND an active profile:
      * anyone who may read its order (user_can_view_vendor_order) — the order page's own
        gate, so whoever sees the file listed there can open it;
      * anyone who may open the payments queue (user_can_view_payment_queue), but only
        when the order has at least one payment request: those are exactly the orders
        whose files the queue lists. ST6 as refined in the B1b pre-flight (Q1): an
        approver keeps the files the queue shows them, never any order's.
    Everyone else is refused: a file is no wider than the pages that list it.

    Queries: none for an order reader when the caller prefetched order.sites with their
    projects (the open view does); one EXISTS on the order's payments, and only for a
    queue reader the order rule refused.
    """
    # Inactive login or profile: refused (Q2), the same rule as the B1a files — no page
    # checks it today, but opening a stored file is where B1a drew the line.
    if _user_and_profile_active(user) is None:
        return False
    order = doc.order
    # The order page's audience: the five money roles, or a manager of a site on it.
    if user_can_view_vendor_order(user, order):
        return True
    # The queue's audience, for the orders the queue lists. Asked second so the EXISTS
    # runs only for someone the order rule refused (a payment approver outside the money
    # roles — the flag is read without its role); everyone else is blocked here.
    return user_can_view_payment_queue(user) and order.payments.exists()


def user_can_open_approval_attachment(user, attachment):
    """May `user` open ApprovalAttachment `attachment` — a round's file, a proxy's
    evidence, or a contractor bill's or Site Engineer's photo?

    Allowed, with an active login AND an active profile: anyone who may read its request
    (user_can_view_approval_request) — the approval page's own gate. That page lists
    every attachment of every round to every reader, the reader who is only the bill's
    Site Engineer included, so the file is exactly as wide as the page. A withdrawn,
    rejected or superseded round keeps its files, as the page does.

    Queries: none when the caller prefetched request.steps (the open view does); one
    EXISTS for a Finance user on a contractor bill (user_can_view_forwarded_bill).
    """
    # Inactive login or profile: refused (Q2), as for every stored file.
    if _user_and_profile_active(user) is None:
        return False
    # The approval page's audience; anyone it refuses is blocked from its files too.
    return user_can_view_approval_request(user, attachment.request)


# ---------------------------------------------------------------------------
# OCF-B1 (30 Dec 2026) — the Order Confirmation form: who may read it, who may type in it.
# There is no price on the form. projects/order_confirmation.py asks the edit rule AGAIN
# under the site's row lock.
# ---------------------------------------------------------------------------

#: A1: the form exists on Residential sites only.
ORDER_CONFIRMATION_PROJECT_TYPE = 'Residential'

#: Who reads every site's form besides the site's own BD and PM side (A2).
ORDER_CONFIRMATION_READ_ROLES = frozenset({'Finance', 'CEO', 'Admin', 'System Admin'})


def order_confirmation_site_editable(project):
    """True on a Residential site that is activated, not Cancelled and not deleted (A1):
    Active, In Progress, On Hold, and Completed, so an older customer's form can still be
    entered. No query: reads loaded fields."""
    return (project is not None and not project.is_deleted
            and project.project_type == ORDER_CONFIRMATION_PROJECT_TYPE
            and project.status in project.WORK_OPEN_SITE_STATUSES)


def user_can_edit_order_confirmation(user, project):
    """True when `user` may save `project`'s Order Confirmation draft (A1).

    Allowed: the site's own active BD (user_is_site_bd), on a site that takes the form
    (order_confirmation_site_editable). Blocked, and why: every other BD, and a BD who was
    replaced, because the form belongs to the person who sold this site; the PM side,
    Finance, CEO and Admin, who read it; everyone on a Draft, Cancelled, deleted, RESCO or
    CAPEX site. No query.
    """
    return order_confirmation_site_editable(project) and user_is_site_bd(user, project)


def user_can_view_order_confirmation(user, project, can_manage=None):
    """True when `user` may read `project`'s Order Confirmation (A1, A2, and the OCF-B1
    answers Q1 and Q2).

    Allowed, on an activated Residential site that is not deleted:
      * the site's own active BD;
      * the PM side (user_can_manage_project: assigned PM and Coordinators);
      * active Finance, CEO, Admin and System Admin.
    Blocked, and why:
      * any other BD, even as this site's PM or Coordinator (Q1): each BD's customers are
        their own, and every BD can open every site page;
      * a PM who sees the site only as its QA/QC engineer, SCM, Site Engineers and Design:
        the form holds the customer's personal details and they do not need them;
      * anyone whose profile or login is inactive.
    A CANCELLED SITE IS STILL READABLE (Q2: Finance may need the form for a refund), but
    only when a form exists. That second half needs a query, so the caller asks it:
    order_confirmation.form_is_open_to().

    `can_manage` is the caller's user_can_manage_project() answer when it has one
    (project_overview, the task row), so asking costs no query there.
    """
    if not (order_confirmation_site_editable(project)
            or (project is not None and not project.is_deleted
                and project.project_type == ORDER_CONFIRMATION_PROJECT_TYPE
                and project.status == PROJECT_STATUS_CANCELLED)):
        return False
    if user_is_site_bd(user, project):
        return True
    profile = _user_and_profile_active(user)
    # Q1: a BD who is not this site's BD is refused before the PM-side arm is asked.
    if profile is None or profile.role == SITE_BD_ROLE:
        return False
    if profile.role in ORDER_CONFIRMATION_READ_ROLES:
        return True
    if can_manage is None:
        can_manage = user_can_manage_project(user, project)
    return bool(can_manage)


# OCF-B2a (30 Dec 2026) — the price, the payment terms and M1-M3 on that form.

def user_can_see_order_confirmation_money(user, project):
    """True when `user` may see the price, terms and amounts on `project`'s Order
    Confirmation (M2). THE ONE PLACE THIS IS DECIDED: change it here and the page follows.
    The caller has already asked user_can_view_order_confirmation().

    Allowed: the site's own active BD (user_is_site_bd), who types them, and whoever
    user_can_see_contract_value allows (R12: CEO, Finance, Admin, System Admin).
    Blocked: the PM side (assigned PM and Coordinators), who read the rest of the form. The
    page leaves the section out without saying so. No query.
    """
    return user_is_site_bd(user, project) or user_can_see_contract_value(user, project)


def user_can_confirm_order_confirmation(user, project):
    """True when `user` may press Confirm, which writes the price and M1-M3 to the project
    (M3).

    Allowed: the site's own active BD, on a site that takes the form; the same people who
    may save the draft (user_can_edit_order_confirmation). Blocked: everyone else, the PM
    side, Finance and the CEO included: the BD agreed the price with the customer. Its own
    name because it is another right, which may be ruled apart later. No query.
    """
    return user_can_edit_order_confirmation(user, project)
