"""
PD-1 — the "PMS Daily" one-pager: who used the PMS on one IST day, which sites moved, and
which crews were on site, per tender, drawn as one tall PNG per PAGE (PD-4; one image for
both tenders before it). Pure reads and pure drawing.

    payload = collect_pms_daily(day, excluded_ids)   # the kit's JSON: main / assign / mob
    figures = sheet(payload)                         # what the image prints, per tender
    pngs    = render_pms_daily(payload)              # [PNG bytes], one per page, in order

THE KIT IS THE AUTHORITY (docs/pms_daily/: kit.md, daily_query.py, build_daily.py, the
approved 29 Nov PDF). collect_pms_daily() returns daily_query.py's JSON shape and sheet()
derives the figures exactly as build_daily.py does; the departures, each a ruling of
Zuber's of 30 Nov, are:
    team        task holders + project-level assignees + ANYONE WHO RECORDED WORK on the
                tender's sites that day (answer 2; daily_query.py adds the actors of
                `trows`). Design-role users stay out of the teams (shown under Design).
    exclusion   SystemSettings.report_excluded_people, by profile, not a name list (R3,
                answer 7). An excluded person's own activity still counts for a SITE
                (answer 9): site figures are site_breakdown()'s.
    boxes       DCs created, GRNs confirmed, design PM approvals and the Design/SCM actions
                are company-wide, "all tenders" (answer 10): main['all_tenders'].
    PMS updated the attendance table's Yes/No is site_breakdown()'s Active today, the same
                set the "mobilised sites updated" tile counts (R2, answer 9), so the tile
                and the table can never disagree.
    sites       the attendance heading counts distinct sites (the kit counts entries).
    sources     the five team sources are read directly (the kit scans every model whose
                name holds "assign" and keeps only these five, VIA, at build time); fixed
                query count, same people.
    no-task     the "No task assigned" names are sorted by full name (the kit printed
                them in the database's own row order, which a restore can change)
    ids         people and assignment rows also carry `profile_id`, so two people with the
                same name are never merged (the kit matches by name).

DEFINITIONS (R2)
    day         the IST calendar day reported (R4: yesterday, or --date)
    now         23:59:59 IST of `day`, the moment site_breakdown() is asked about
    used PMS    any ActivityLog row by the person on `day`, page opens and logins included
    recorded    a row passing site_dashboard.human_activity_q() (login/logout already out)

PD-2 — THREE LINES PER TENDER (Zuber's rulings D1-D8 and answers Q1-Q7, 3 Dec 2026),
stored under payload['lists'] and drawn after the "No task assigned" line:
    Delayed tasks       site_dashboard.card_overdue_q() (the PM card's overdue rule, the
                        Site Dashboard's own count) on the tender's sites in execution
                        (Draft out, D2), asked with today = the day AFTER `day` (Q1(b)):
                        "late at the end of the report day", so the figure equals the
                        Site Dashboard when the report arrives at 9 AM. A task due on the
                        report day and not done reads 1d. Per site: the count and the
                        OLDEST delayed task's days late (D3). Task statuses are as of
                        report time, like the team and site figures.
    Deliveries done     goods receipts of kind `receipt` (the SE's confirm_grn;
                        corrections and imports out) dated `day`, on the tender's
                        MOBILISED sites (site_breakdown's set, D4). One receipt is one
                        challan. Full / partial / rejected is the challan's status NOW
                        (Q2(a)); damaged n = units newly damaged in that receipt, increases
                        only (Q4). "material received x/y" is site_breakdown's received set.
    Pending deliveries  challans on the mobilised sites in DC_TO_CONFIRM_STATUSES, as of
                        report time; overdue = expected date before `day`, site_breakdown's
                        own cut (D5). Days pending = `day` - dc_date, floored at 0, shown as
                        "DC dated DD Mon" (Q5: the challan has no dispatch field).
A row stored before PD-2 has no 'lists' and renders without the three lines (Q7).

PD-3 — MATERIAL RECEIVED BY COMPONENT (Zuber's rulings M1-M4 and answers 1-2, 3 Dec 2026),
stored as payload['lists']['tenders'][t]['material'], drawn right after "Deliveries done":
    Material received   per component (Structure, Inverter, Solar panels, BOS: the four
                        delivery mirrors), how many of the tender's MOBILISED sites have
                        received it, cumulative as of report time, out of the mobilised
                        count (M1). "Received" is models.first_component_received()'s rule
                        and no other (M2, answer 1): a line in the category with
                        received_quantity > 0 on a challan of ANY status, Rejected
                        included. Per site, so the component sets together are exactly
                        site_breakdown()'s received set (tests_pms_daily pins it).
    (+n)                sites whose FIRST receipt of the component is dated `day` (M3):
                        the earliest receipt_date among the goods-receipt lines with
                        received_after > 0 on the lines still counted. Not DCLineItem.
                        grn_date, which every later receipt overwrites.
A row stored before PD-3 has no 'material' and renders without the line.

PD-4 — IPGCL CLEAN, AND TWO PAGES (Zuber's rulings P1-P7 and answers 1-4, 29 Dec 2026):
    PAGES       the one place that names the tenders and says which page each is on (P1).
                Every tender gets every block, computed from its own sites only (P2, P3).
    page        one PNG per page: the header with "Page n of N", then its tenders. The
                SCM / Design boxes and the footer are on the last page only (P1, P4).
    empty       a tender with no site in execution keeps its heading (Total · Mobilised ·
                Active) and one line, NO_SITES, in place of its blocks (P6, answer 2):
                Total 86 means its sites are still Draft, Total 0 a misnamed program.
    pages       the layout is stored with the day's figures as payload['pages'] (answer 3),
                so a row always draws as it was sent. A row without it was stored before
                PD-4 and draws as the one image it was, with its two tenders
                (LAYOUT_BEFORE_PD4), whatever PAGES says by then (P7).
"""
import dataclasses
import io
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta

from django.db.models import BooleanField, Count, ExpressionWrapper, Min, Q
from django.utils import timezone

from .models import (DC_CATEGORY_TO_MIRROR_CODE, GOODS_RECEIPT_RECEIPT, ActivityLog,
                     ContractorAttendance, DCLineItem, DeliveryChallan, GoodsReceipt,
                     Project, SitePmAssignment, SiteQaqcAssignment, Task, UserProfile)
from .permissions import dashboard_live_sites
from .report_activity import site_label_expr
from .site_breakdown import DC_TO_CONFIRM_STATUSES, site_breakdown
from .site_dashboard import card_overdue_q, human_activity_q

# ---------------------------------------------------------------------------
# Scope and the kit's vocabulary (build_daily.py)
# ---------------------------------------------------------------------------

#: PD-4 P1: the pages in order, each (place shown, its tenders' Program.name in order).
#: The only list of tenders: to add or move one, change this and nothing else.
PAGES = (('Delhi', ('IPGCL Green', 'IPGCL Clean')),
         ('Bhopal', ('MPUVNL',)))

#: P7: what a row stored before PD-4 (no 'pages') was drawn from, as one image: (page,
#: place, Program.name). History, so it stays as it is when PAGES changes.
LAYOUT_BEFORE_PD4 = ((1, 'Delhi', 'IPGCL Green'), (1, 'Bhopal', 'MPUVNL'))

#: P6: what a tender with no site in execution prints in place of its blocks.
NO_SITES = 'No sites in execution'

DESIGN_ROLE, SCM_ROLE = 'Design', 'SCM'
ROLE_BOXES = (SCM_ROLE, DESIGN_ROLE)

#: build_daily `L`: the "What" column's names. Any other code reads as its words.
WHAT_LABELS = {
    'grn_confirmed': 'GRN', 'project_file_uploaded': 'Site file',
    'task_file_uploaded': 'Task file', 'checklist_item_answered': 'Checklist',
    'task_status_in_progress': 'Task started', 'design_pm_approved': 'Design approved',
    'due_date_changed': 'Date change', 'task_reassigned': 'Task reassigned',
    'task_assigned': 'Task assigned', 'task_submitted_for_approval': 'Sent for approval',
    'task_rejected': 'Task rejected', 'task_approved': 'Task approved',
    'task_status_done': 'Task done', 'task_self_certified': 'Self-certified',
    'dc_created': 'DC created', 'dc_edited': 'DC edited', 'issue_created': 'Issue raised',
    'issue_commented': 'Issue comment', 'task_commented': 'Task comment',
    'task_marked_not_applicable': 'Marked N/A',
    'project_coordinators_updated': 'Coordinators updated', 'pm_assigned': 'PM assigned',
}

#: build_daily `TR`. ELECTRICAL is not in the kit (no electrical crew had been logged);
#: it gets its own word rather than the raw code.
TRADE_SHORT = {ContractorAttendance.CIVIL: 'Civil',
               ContractorAttendance.STRUCTURE_MOUNTING: 'Structure',
               ContractorAttendance.ELECTRICAL: 'Electrical',
               ContractorAttendance.OTHER: 'Other'}

#: build_daily `ab`. Roles not listed print as stored.
ROLE_SHORT = {'Site Engineer': 'SE', 'PM': 'PM', 'SCM': 'SCM', 'Design': 'DES',
              'Project Coordinator': 'PC'}

#: build_daily `VIA`: the project-level sources that put someone on a team, as the kit
#: names them (daily_query.py's "Model.field") and as the no-task line prints them.
#: assigned_by / ended_by / created_by are never read, so they never make a member (R2).
VIA = {'Project.assigned_pm': 'Site PM', 'Project.coordinators': 'Coordinator',
       'Project.assigned_design': 'Designer', 'SitePmAssignment.pm': 'PM (handover record)',
       'SiteQaqcAssignment.engineer': 'QA/QC'}

#: Codes the "all tenders" figures count (answer 10), from the day's human rows.
DC_CREATED_CODE, GRN_CONFIRMED_CODE, DESIGN_PM_APPROVED_CODE = (
    'dc_created', 'grn_confirmed', 'design_pm_approved')

#: daily_query.py summ(): at most this many kinds per person, most frequent first.
KINDS_SHOWN = 4
#: build_daily: site codes listed in a row before the rest become "+N".
SITES_SHOWN = 4

DRAFT_STATUS = 'Draft'

STATUS_LABELS = ('Updated', 'Updated other tender', 'Opened only', 'No use')
UPDATED, OTHER_TENDER, OPENED_ONLY, NO_USE = range(4)

#: PD-2 D3: the delayed-tasks line names at most this many sites, then "+N more sites".
DELAYED_SITES_SHOWN = 20

#: PD-2 Q2(a): how a receipt reads from its challan's status now. Rejected is the
#: "shortfall AND damage, or nothing usable" state (models.derive_dc_status), drawn red.
RECEIPT_STATE = {DeliveryChallan.RECEIVED: 'full',
                 DeliveryChallan.PARTIALLY_RECEIVED: 'partial',
                 DeliveryChallan.REJECTED: 'rejected'}

#: PD-2 Q3: a receipt's categories, joined with "+", in the model's own order.
CATEGORY_ORDER = [value for value, _ in DCLineItem.CATEGORY_CHOICES]

#: PD-3 M1/M2: the four components in the line's order, as the delivery mirror codes
#: (DC_CATEGORY_TO_MIRROR_CODE's values) with the words the line prints. Keyed by mirror
#: code, not by DC category, so a category added to the map later falls into its
#: component here as it does in sync_delivery_mirrors(); tests_pms_daily fails if these
#: four and the map's values ever differ.
MATERIAL_COMPONENTS = (('DELIVERY_MMS', 'Structure'), ('DELIVERY_INVERTERS', 'Inverter'),
                       ('DELIVERY_SOLAR_PANELS', 'Solar panels'), ('DELIVERY_BOS_KIT', 'BOS'))


def day_bounds(day):
    """(start, end, now) for an IST calendar day: [start, end) is the day, `now` is
    23:59:59 on it, the moment site_breakdown() is asked about (R2)."""
    start = timezone.make_aware(datetime.combine(day, time.min))
    return start, start + timedelta(days=1), timezone.make_aware(
        datetime.combine(day, time(23, 59, 59)))


def default_report_day(today=None):
    """R4: yesterday in IST."""
    return (today or timezone.localdate()) - timedelta(days=1)


def day_label(day):
    """build_daily DL: 'Sun 29 Nov 2026'."""
    return day.strftime('%a %d %b %Y')


def _name(profile):
    return profile.user.get_full_name() or profile.user.username


def _plain(value):
    """A site_breakdown() result as JSON-ready lists and dicts (daily_query.py plain()),
    so the stored payload reads back exactly as it was written."""
    if dataclasses.is_dataclass(value):
        return {f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(v) for v in value]
    return value


# ---------------------------------------------------------------------------
# Collection (T1) — daily_query.py's JSON, a fixed number of queries whatever the size
# ---------------------------------------------------------------------------

def collect_pms_daily(day, excluded_ids=()):
    """daily_query.py's {'main', 'assign', 'mob'} for IST day `day`, with every person in
    `excluded_ids` (UserProfile pks) left out of every list (R3). Pure read.

    Queries: 1 live sites, 1 task holders, 1 coordinators, 1 QA/QC, 1 PM handover, 1 the
    day's ActivityLog, 1 profiles, 1 attendance, 1 site_breakdown() per tender, PD-2's
    1 delayed tasks, 1 receipts, 1 pending challans, and PD-3's 1 material received: 15
    for the three tenders of PAGES, however many sites, people or rows (fewer only when a
    site list is empty, which Django answers without asking the database)."""
    excluded = set(excluded_ids)
    start, end, now = day_bounds(day)
    tender_names = [name for _, names in PAGES for name in names]

    # Every live site (not deleted, not test, not Cancelled; Drafts in), with its tender:
    # the Program's name, else its type (daily_query.py `tender`). All of them, not only
    # PAGES' tenders', because the SCM / Design rows say which tender each action was on.
    live = list(dashboard_live_sites().annotate(label=site_label_expr())
                .values('pk', 'label', 'status', 'program__name', 'project_type',
                        'assigned_pm_id', 'assigned_design_id'))
    label_of = {s['pk']: s['label'] for s in live}
    status_of = {s['pk']: s['status'] for s in live}
    tender_of = {s['pk']: s['program__name'] or s['project_type'] for s in live}
    sites_of = {t: [s['pk'] for s in live if s['program__name'] == t] for t in tender_names}
    all_tender_sites = [pk for t in tender_names for pk in sites_of[t]]

    # Task holders per site: any task, any status, on the tenders' live sites (R2).
    # distinct() so forty tasks on one site are one pair.
    holders = set(Task.objects.filter(phase__project_id__in=all_tender_sites,
                                      assigned_to__isnull=False)
                  .values_list('phase__project_id', 'assigned_to_id').distinct())
    # The project-level sources of VIA (R2). QA/QC and handover spans are read whole,
    # ended ones included, as the kit does (the footer says so).
    via_pairs = []   # (site pk, profile pk, VIA key)
    for s in live:
        if s['pk'] in all_tender_sites:
            if s['assigned_pm_id']:
                via_pairs.append((s['pk'], s['assigned_pm_id'], 'Project.assigned_pm'))
            if s['assigned_design_id']:
                via_pairs.append((s['pk'], s['assigned_design_id'], 'Project.assigned_design'))
    for model_rows, key in (
            (Project.coordinators.through.objects.filter(project_id__in=all_tender_sites)
             .values_list('project_id', 'userprofile_id'), 'Project.coordinators'),
            (SiteQaqcAssignment.objects.filter(project_id__in=all_tender_sites)
             .values_list('project_id', 'engineer_id'), 'SiteQaqcAssignment.engineer'),
            (SitePmAssignment.objects.filter(site_id__in=all_tender_sites)
             .values_list('site_id', 'pm_id'), 'SitePmAssignment.pm')):
        via_pairs += [(site, pid, key) for site, pid in model_rows]

    # Every ActivityLog row of the day in the model's order (newest first, as the kit
    # reads them), with human_activity_q() evaluated by the database as a column, so
    # "recorded work" is the dashboard's own rule and never re-derived here.
    rows = list(ActivityLog.objects.filter(timestamp__gte=start, timestamp__lt=end)
                .annotate(is_human=ExpressionWrapper(human_activity_q(),
                                                     output_field=BooleanField()))
                .values('actor_id', 'project_id', 'action_code', 'entity_type',
                        'timestamp', 'is_human'))
    acts = [r for r in rows if r['is_human']]
    used = {r['actor_id'] for r in rows if r['actor_id']}
    acts_by = defaultdict(list)
    for r in acts:
        if r['actor_id']:
            acts_by[r['actor_id']].append(r)

    # Everyone the report may name, in ONE query: team candidates of every tender (task
    # holders, VIA sources, anyone who acted) and every SCM / Design holder. Unordered:
    # every list the sheet prints is sorted in sheet(), so the database's row order never
    # shows (the no-task line by full name, Zuber's PD-1 approval).
    wanted = ({pid for _, pid in holders} | {pid for _, pid, _ in via_pairs}
              | {r['actor_id'] for r in acts if r['actor_id']})
    profiles = list((UserProfile.objects.filter(pk__in=wanted)
                     | UserProfile.objects.filter(role__in=ROLE_BOXES))
                    .filter(is_active=True, user__is_active=True)
                    .exclude(pk__in=excluded).select_related('user'))

    # Attendance on the tenders' sites in execution only (daily_query.py `exe`), in the
    # model's own order (site, then time in), which is how the approved sheet lists it.
    attendance = list(ContractorAttendance.objects
                      .filter(date=day, is_voided=False, project_id__in=[
                          pk for pk in all_tender_sites if status_of[pk] != DRAFT_STATUS])
                      .values('project_id', 'contractor__name', 'unlisted_contractor_name',
                              'trade', 'headcount', 'time_in', 'time_out'))

    def summ(my_rows):
        """daily_query.py summ(): actions, the top kinds, the sites, the last time."""
        kinds = Counter(r['action_code'] or r['entity_type'] or 'other' for r in my_rows)
        return {'actions': len(my_rows),
                'kinds': [list(k) for k in kinds.most_common(KINDS_SHOWN)],
                'sites': sorted({label_of[r['project_id']] for r in my_rows
                                 if r['project_id'] in label_of}),
                'last': (timezone.localtime(max(r['timestamp'] for r in my_rows))
                         .strftime('%H:%M') if my_rows else None)}

    # site_breakdown() per tender BEFORE the per-tender loop: PD-2's lists need every
    # tender's mobilised set first, so each list is one query over all the tenders.
    breakdowns = {t: site_breakdown(sorted(sites_of[t]), now) for t in tender_names}
    lists = _site_lists(day, {t: [pk for pk in sites_of[t] if status_of[pk] != DRAFT_STATUS]
                              for t in tender_names},
                        {t: breakdowns[t].mobilized_ids for t in tender_names}, label_of)

    main = {'date': day.isoformat(), 'teams': {}, 'attendance': {}, 'roles': {}}
    assign, mob = {}, {}
    for t in tender_names:
        sites = set(sites_of[t])
        exe = {pk for pk in sites if status_of[pk] != DRAFT_STATUS}
        trows = [r for r in acts if r['project_id'] in sites]
        # Team (answer 2): task holders, the assigned PM, and whoever recorded work here.
        members = ({pid for site, pid in holders if site in sites}
                   | {pid for site, pid, key in via_pairs
                      if site in sites and key == 'Project.assigned_pm'}
                   | {r['actor_id'] for r in trows if r['actor_id']})
        people = []
        for p in profiles:
            if p.pk not in members:
                continue
            mine = [r for r in trows if r['actor_id'] == p.pk]
            people.append({'name': _name(p), 'role': p.role, 'profile_id': p.pk,
                           'used_pms': p.pk in used, 'here': summ(mine),
                           'elsewhere': len(acts_by[p.pk]) - len(mine)})
        main['teams'][t] = {
            'sites_exec': len(exe), 'sites_draft': len(sites) - len(exe),
            'sites_updated': len({r['project_id'] for r in trows if r['project_id'] in exe}),
            'people': people,
            'dc_created': sum(1 for r in trows if r['action_code'] == DC_CREATED_CODE),
            'grn_confirmed': sum(1 for r in trows if r['action_code'] == GRN_CONFIRMED_CODE),
        }
        main['attendance'][t] = {'exec_sites': len(exe), 'entries': [
            {'site': label_of[a['project_id']],
             'contractor': a['contractor__name'] or a['unlisted_contractor_name'],
             'trade': a['trade'], 'heads': a['headcount'],
             'in': a['time_in'].strftime('%H:%M'),
             'out': a['time_out'].strftime('%H:%M') if a['time_out'] else None}
            for a in attendance if a['project_id'] in exe]}

        # daily_query.py ASSIGN: who is assigned to the tender's sites, and how.
        via = defaultdict(set)
        for site, pid, key in via_pairs:
            if site in sites:
                via[pid].add(key)
        tasked = {pid for site, pid in holders if site in sites}
        acted = {r['actor_id'] for r in acts}
        assign[t] = [{'name': _name(p), 'role': p.role, 'profile_id': p.pk,
                      'via': sorted(via[p.pk]), 'has_tasks': p.pk in tasked,
                      'used_pms': p.pk in used, 'acted': p.pk in acted}
                     for p in profiles if p.pk in via]

        breakdown = breakdowns[t]
        mob[t] = {'result': _plain(breakdown),
                  'codes': {str(pk): label_of[pk] for pk in sorted(sites)}}

    for role in ROLE_BOXES:
        main['roles'][role] = []
        for p in profiles:
            if p.role != role:
                continue
            mine = acts_by[p.pk]
            by_tender = Counter(tender_of.get(r['project_id'], 'no site') for r in mine)
            main['roles'][role].append({'name': _name(p), 'used_pms': p.pk in used,
                                        'by_tender': [list(b) for b in by_tender.most_common()],
                                        **summ(mine)})

    # Answer 10: the boxes' counts over every site, every tender, every actor.
    codes = Counter(r['action_code'] for r in acts)
    main['all_tenders'] = {'dc_created': codes[DC_CREATED_CODE],
                           'grn_confirmed': codes[GRN_CONFIRMED_CODE],
                           'design_pm_approved': codes[DESIGN_PM_APPROVED_CODE]}
    # PD-4 answer 3: the layout this day is drawn with, kept beside its figures.
    pages = [{'place': place, 'tenders': list(names)} for place, names in PAGES]
    return {'main': main, 'assign': assign, 'mob': mob, 'lists': lists, 'pages': pages}


def _site_lists(day, exe_of, mobilised_of, label_of):
    """PD-2's three blocks and PD-3's material block per tender (module docstring), as
    JSON-ready rows. Four queries over all the tenders together, whatever the number of
    sites. Pure read.

    `exe_of` = tender -> its sites in execution (live, not Draft); `mobilised_of` =
    tender -> site_breakdown()'s mobilized_ids for it; `label_of` = site pk -> code."""
    # Q1(b): "delayed at the end of the report day" is card_overdue_q() asked about the
    # day after it, the same `today` the Site Dashboard uses at 9 AM next morning.
    as_of = day + timedelta(days=1)
    tender_of = {pk: t for t, pks in exe_of.items() for pk in pks}
    mob_tender = {pk: t for t, pks in mobilised_of.items() for pk in pks}
    out = {'as_of': as_of.isoformat(),
           'tenders': {t: {'delayed': [], 'receipts': [], 'pending': [], 'material': []}
                       for t in exe_of}}

    # 1. Delayed tasks per site: the PM card's rule on every task of the sites in
    #    execution, grouped by site, with the oldest due date for "delayed by days" (D3).
    #    Filtered before grouping, as P1 compared it with build_site_cards() site by site.
    for pk, n, oldest in (Task.objects.filter(phase__project_id__in=list(tender_of))
                          .filter(card_overdue_q(as_of))
                          .values('phase__project_id')
                          .annotate(n=Count('pk'), oldest=Min('due_date')).order_by()
                          .values_list('phase__project_id', 'n', 'oldest')):
        out['tenders'][tender_of[pk]]['delayed'].append(
            {'site': label_of[pk], 'tasks': n, 'oldest_due': oldest.isoformat()})

    # 2. The SE's receipts dated `day` on the mobilised sites, one row per receipt LINE
    #    (a LEFT JOIN through `lines`, so a receipt with no line would still be one row
    #    with None values): the categories and the damage are summed per receipt below.
    #    The challan's status is read NOW (Q2(a)).
    receipts = {}
    for (pk, number, site, dc, status, category, dmg_before, dmg_after) in (
            GoodsReceipt.objects.filter(receipt_date=day, kind=GOODS_RECEIPT_RECEIPT,
                                        challan__project_id__in=list(mob_tender))
            .order_by('pk', 'lines__pk')
            .values_list('pk', 'number', 'challan__project_id', 'challan__dc_number',
                         'challan__status', 'lines__dc_line__boq_category',
                         'lines__damaged_before', 'lines__damaged_after')):
        row = receipts.setdefault(pk, {'tender': mob_tender[site], 'site': label_of[site],
                                       'grn': number, 'dc': dc, 'status': status,
                                       'categories': set(), 'damaged': 0})
        if category:
            row['categories'].add(category)
        if dmg_after is not None:
            # Q4: units newly damaged in THIS receipt; a lower figure (a correction
            # downwards) adds nothing rather than cancelling another line's damage.
            row['damaged'] += max(dmg_after - (dmg_before or 0), 0)
    for row in receipts.values():
        # A stored value outside CATEGORY_CHOICES sorts last rather than failing the run.
        row['categories'] = sorted(row['categories'], key=lambda c: (
            CATEGORY_ORDER.index(c) if c in CATEGORY_ORDER else len(CATEGORY_ORDER), c))
        out['tenders'][row.pop('tender')]['receipts'].append(row)

    # 3. Challans the SE still has receipts to record on, on the mobilised sites, as of
    #    report time. Overdue is site_breakdown()'s own cut, expected_delivery_date before
    #    the report day (its `today`), no expected date never overdue; site_breakdown
    #    keeps it inline, so tests_pms_daily pins this copy to its per-site counts.
    for site, dc, dc_date, expected in (
            DeliveryChallan.objects.filter(project_id__in=list(mob_tender),
                                           status__in=DC_TO_CONFIRM_STATUSES)
            .order_by('pk')
            .values_list('project_id', 'dc_number', 'dc_date', 'expected_delivery_date')):
        out['tenders'][mob_tender[site]]['pending'].append(
            {'site': label_of[site], 'dc': dc, 'dc_date': dc_date.isoformat(),
             'overdue': expected is not None and expected < day})

    # 4. PD-3: which components each mobilised site has received, as of report time, and
    #    the day each was first received. COPY OF models.first_component_received() (the
    #    phase rule R3 predicate, and site_breakdown()'s material_received column) split
    #    by category: received_quantity > 0, challan of ANY status, Rejected included
    #    (answer 1). That function asks one site at a time, so it cannot answer here in a
    #    fixed number of queries; tests_pms_daily fails if this copy and site_breakdown()'s
    #    received set ever disagree. One row per (site, category): the receipt-history
    #    LEFT JOIN only feeds Min(), and a line with no history gives None (never "+1").
    first = {}
    for site, category, first_day in (
            DCLineItem.objects.filter(challan__project_id__in=list(mob_tender),
                                      boq_category__in=list(DC_CATEGORY_TO_MIRROR_CODE),
                                      received_quantity__gt=0)
            .values('challan__project_id', 'boq_category')
            .annotate(first=Min('receipt_lines__receipt__receipt_date',
                                filter=Q(receipt_lines__received_after__gt=0)))
            .order_by()
            .values_list('challan__project_id', 'boq_category', 'first')):
        # Grouped by mirror code, so two categories of one component are one site entry
        # whose first day is the earlier of the two (M1: a site counted once).
        key = (site, DC_CATEGORY_TO_MIRROR_CODE[category])
        if key not in first or (first_day and (first[key] is None or first_day < first[key])):
            first[key] = first_day
    for (site, component), first_day in sorted(first.items()):
        out['tenders'][mob_tender[site]]['material'].append(
            {'site': label_of[site], 'component': component,
             'first': first_day.isoformat() if first_day else None})
    return out


# ---------------------------------------------------------------------------
# The figures the sheet prints (build_daily.py's team_html / role_html)
# ---------------------------------------------------------------------------

def _person_status(p):
    if p['here']['actions']:
        return UPDATED
    if p['elsewhere']:
        return OTHER_TENDER
    return OPENED_ONLY if p['used_pms'] else NO_USE


def _what(kinds):
    return [f"{WHAT_LABELS.get(k, k.replace('_', ' ').capitalize())} {c}" for k, c in kinds]


def _role_short(role):
    return ROLE_SHORT.get(role, role)


def _code_key(code):
    """Site codes shorter first, then alphabetically: mobilised_no_update's order."""
    return (len(code), code)


def _delayed(block, as_of):
    """D3: the tender's delayed total, then its sites by delayed tasks, then by the
    oldest task's days late, at most DELAYED_SITES_SHOWN of them, then "+N more"."""
    sites = sorted(({'site': r['site'], 'tasks': r['tasks'],
                     'days': (as_of - date.fromisoformat(r['oldest_due'])).days}
                    for r in block),
                   key=lambda r: (-r['tasks'], -r['days'], _code_key(r['site'])))
    rest = sites[DELAYED_SITES_SHOWN:]
    return {'total': sum(r['tasks'] for r in sites), 'sites': sites[:DELAYED_SITES_SHOWN],
            'more_sites': len(rest), 'more_tasks': sum(r['tasks'] for r in rest)}


def _deliveries(block, result):
    """D4: the day's receipts by site, then GRN number, and the running received figure."""
    rows = [{'site': r['site'], 'dc': r['dc'], 'categories': '+'.join(r['categories']),
             # A status outside the three (Expected, only if a later DC edit cleared every
             # line) prints as itself rather than being given a meaning nobody ruled on.
             'state': RECEIPT_STATE.get(r['status'], r['status'].lower()),
             'damaged': r['damaged']}
            for r in sorted(block, key=lambda r: (_code_key(r['site']), r['grn'] or ''))]
    return {'count': len(rows), 'rows': rows, 'received': len(result['received_ids']),
            'mobilised': len(result['mobilized_ids'])}


def _material(block, result, day):
    """PD-3 M1/M3: per component, the mobilised sites that have received it, out of the
    mobilised count, and how many of them first received it on `day`."""
    mobilised = len(result['mobilized_ids'])
    return [{'label': label, 'received': sum(1 for r in block if r['component'] == code),
             'mobilised': mobilised,
             'new': sum(1 for r in block
                        if r['component'] == code and r['first'] == day.isoformat())}
            for code, label in MATERIAL_COMPONENTS]


def _material_text(m):
    """'Structure 3/15 (+1)': the (+n) only when a site reached the component on `day`."""
    return f'{m["label"]} {m["received"]}/{m["mobilised"]}' + (
        f' (+{m["new"]})' if m['new'] else '')


def _pending(block, day):
    """D5 / Q5: the challans still to confirm, longest pending first."""
    rows = sorted(({'site': r['site'], 'dc': r['dc'],
                    'dc_dated': date.fromisoformat(r['dc_date']).strftime('%d %b'),
                    'days': max((day - date.fromisoformat(r['dc_date'])).days, 0),
                    'overdue': r['overdue']} for r in block),
                  key=lambda r: (-r['days'], _code_key(r['site']), r['dc']))
    return {'count': len(rows), 'overdue': sum(r['overdue'] for r in rows), 'rows': rows}


def _layout(payload):
    """[(page number, place, Program.name)] in drawing order: the stored 'pages' (PD-4),
    or, on a row stored before them, the one image with the two tenders it had (P7)."""
    if 'pages' not in payload:
        return list(LAYOUT_BEFORE_PD4)
    return [(number, page['place'], name)
            for number, page in enumerate(payload['pages'], start=1)
            for name in page['tenders']]


def sheet(payload):
    """What the image prints, derived from the stored payload exactly as build_daily.py
    derives it (the departures are listed in the module docstring). Pure.

    PD-2: a payload without 'lists' (a row stored before PD-2) gives None for the three
    blocks, and the image and the dry run leave those lines out (Q7: no false zeros).
    PD-3: likewise 'material' is None on a row stored before PD-3 (no 'material' list).
    PD-4: each tender says which 'page' it is on; 'pages' is how many images there are."""
    main, assign, mob = payload['main'], payload['assign'], payload['mob']
    day = datetime.strptime(main['date'], '%Y-%m-%d').date()
    lists = payload.get('lists')
    tenders = []
    layout = _layout(payload)
    for page, place, t in layout:
        team = main['teams'][t]
        entries = main['attendance'][t]['entries']
        ppl = sorted([p for p in team['people'] if p['role'] != DESIGN_ROLE],
                     key=lambda p: (_person_status(p), -p['here']['actions'], p['name']))
        member_ids = {p['profile_id'] for p in ppl}
        # Sorted by full name (Zuber's PD-1 approval): the kit printed them in the
        # database's own row order, which a restore or VACUUM can change.
        extra = sorted((a for a in assign[t]
                        if a['role'] != DESIGN_ROLE and not a['has_tasks']
                        and a['profile_id'] not in member_ids
                        and any(v in VIA for v in a['via'])),
                       key=lambda a: a['name'])
        result, codes = mob[t]['result'], mob[t]['codes']
        mobilised, active = result['mobilized_ids'], set(result['active_ids'])
        touched, crewed = set(result['active_today_ids']), set(result['attendance_today_ids'])
        touched_codes = {codes[str(pk)] for pk in touched}
        rows = []
        for p in ppl:
            status = _person_status(p)
            if status == NO_USE:
                continue
            here = p['here']
            rows.append({
                'name': p['name'], 'role': _role_short(p['role']),
                'status': STATUS_LABELS[status],
                'actions': here['actions'] or None,
                'what': (_what(here['kinds']) if status == UPDATED else
                         [f"{p['elsewhere']} on other tender"] if status == OTHER_TENDER
                         else []),
                'sites': here['sites'][:SITES_SHOWN],
                'more_sites': max(len(here['sites']) - SITES_SHOWN, 0),
            })
        tenders.append({
            'page': page, 'place': place, 'program': t,
            # P6: 0 draws the heading and NO_SITES only.
            'in_execution': team['sites_exec'],
            'total': team['sites_exec'] + team['sites_draft'],
            'mobilised': len(mobilised), 'active': len(active),
            'team': len(ppl) + len(extra),
            'used': sum(p['used_pms'] for p in ppl) + sum(1 for a in extra if a['used_pms']),
            'worked': sum(1 for p in ppl if p['here']['actions']),
            'mobilised_updated': sum(1 for pk in mobilised if pk in touched),
            'active_with_crew': len(active & crewed),
            'crew_not_active': [codes[str(pk)] for pk in sorted(crewed - active)],
            'mobilised_no_update': sorted((codes[str(pk)] for pk in mobilised
                                           if pk not in touched),
                                          key=lambda c: (len(c), c)),
            'people': rows,
            'no_use': [{'name': p['name'], 'role': _role_short(p['role'])}
                       for p in ppl if _person_status(p) == NO_USE],
            'no_task': [{'name': a['name'], 'role': _role_short(a['role']),
                         'how': ', '.join(dict.fromkeys(VIA[v] for v in a['via'] if v in VIA))}
                        for a in extra],
            'crew': sum(a['heads'] for a in entries),
            'attendance': {
                'sites': len({a['site'] for a in entries}),
                'crew': sum(a['heads'] for a in entries),
                'open': sum(1 for a in entries if not a['out']),
                'rows': [{'site': a['site'], 'contractor': a['contractor'],
                          'trade': TRADE_SHORT.get(a['trade'], a['trade']),
                          'crew': a['heads'], 'in': a['in'], 'out': a['out'],
                          'pms_updated': a['site'] in touched_codes} for a in entries],
            },
            # PD-2: None on a row stored before PD-2 (Q7).
            'delayed': (_delayed(lists['tenders'][t]['delayed'],
                                 date.fromisoformat(lists['as_of'])) if lists else None),
            'deliveries': (_deliveries(lists['tenders'][t]['receipts'], result)
                           if lists else None),
            'pending': _pending(lists['tenders'][t]['pending'], day) if lists else None,
            # PD-3: None on a row stored before PD-3, which has 'lists' but no 'material'.
            'material': (_material(lists['tenders'][t]['material'], result, day)
                         if lists and 'material' in lists['tenders'][t] else None),
        })
    boxes = {}
    for role in ROLE_BOXES:
        people = main['roles'][role]
        boxes[role] = {
            'people': len(people), 'used': sum(r['used_pms'] for r in people),
            'actions': sum(r['actions'] for r in people),
            'names': [{'name': r['name'], 'used': r['used_pms']} for r in
                      sorted(people, key=lambda r: (not r['used_pms'], r['name']))],
        }
    boxes[SCM_ROLE].update(dc_created=main['all_tenders']['dc_created'],
                           grn_confirmed=main['all_tenders']['grn_confirmed'])
    boxes[DESIGN_ROLE].update(design_pm_approved=main['all_tenders']['design_pm_approved'])
    return {'date': main['date'], 'date_label': day_label(day), 'tenders': tenders,
            'scm': boxes[SCM_ROLE], 'design': boxes[DESIGN_ROLE], 'has_lists': bool(lists),
            'pages': max(page for page, _, _ in layout)}


def list_lines(t):
    """PD-2's three lines of one tender as plain text, for the dry run (Q6); what the
    image draws in red is marked [overdue] / [rejected] / [damaged n]. [] on a row stored
    before PD-2. PD-3's material line follows "Deliveries done" when the row has it."""
    if t['delayed'] is None:
        return []
    d, dl, p = t['delayed'], t['deliveries'], t['pending']
    delayed = ' · '.join(f'{s["site"]} ({s["tasks"]}, {s["days"]}d)' for s in d['sites'])
    if d['more_sites']:
        delayed += f' +{d["more_sites"]} more sites ({d["more_tasks"]} tasks)'
    done = ' · '.join(
        f'{r["site"]} (DC {r["dc"]}, {r["categories"]}, '
        + (f'[{r["state"]}]' if r['state'] == 'rejected' else r['state'])
        + (f', [damaged {r["damaged"]}]' if r['damaged'] else '') + ')'
        for r in dl['rows']) or 'none'
    pending = ' · '.join(
        f'{r["site"]} (DC {r["dc"]}, DC dated {r["dc_dated"]}, {r["days"]} '
        f'day{"" if r["days"] == 1 else "s"}){" [overdue]" if r["overdue"] else ""}'
        for r in p['rows']) or 'none'
    material = (['Material received · ' + ' · '.join(_material_text(m) for m in t['material'])]
                if t.get('material') is not None else [])
    return [f'Delayed tasks · {d["total"]}  {delayed}'.rstrip(),
            f'Deliveries done · {dl["count"]}  {done} · material received '
            f'{dl["received"]}/{dl["mobilised"]}',
            *material,
            f'Pending deliveries · {p["count"]}'
            + (f' ({p["overdue"]} overdue)' if p['count'] else '') + f'  {pending}']


def headline(figures):
    """One item per tender for the email and in-app text: mobilised sites updated. By
    program name, not place: two tenders are "Delhi" (PD-4 answer 1)."""
    return ' · '.join(
        f'{t["program"]} {t["mobilised_updated"]}/{t["mobilised"]} mobilised sites updated'
        if t['in_execution'] else f'{t["program"]} {NO_SITES.lower()}'
        for t in figures['tenders'])


# ---------------------------------------------------------------------------
# Rendering (T2) — Pillow, one tall image per page (PD-1 answer 5, PD-4 P4)
# ---------------------------------------------------------------------------
# 1240 px wide (A4's width at 150 dpi), each page as tall as the day needs: a page is
# never split further, never shrunk. Body text 18 px; nothing smaller than 15 px. Inter,
# committed under projects/fonts/inter with its OFL licence. Colours from the kit's
# style.css.

PAGE_W, MIN_H, MARGIN = 1240, 400, 48
CONTENT_W = PAGE_W - 2 * MARGIN
LINE_H = 30          # one wrapped text line in a table cell or a flowing line

GREEN, INK, MUTED, FAINT = '#1a7a4a', '#1f2933', '#5b6770', '#8a959c'
RULE, ROW_RULE = '#cfd8d4', '#eef1f0'
PALE_GREEN, PALE_GREEN_2, GREEN_2 = '#e3f3ea', '#eef6f1', '#3f8a62'
RED, PALE_RED, DARK_RED, RED_TAG = '#c0392b', '#fbe5e2', '#b03a2e', '#f6d5d1'
AMBER, PALE_AMBER = '#9a6500', '#fdf1dc'
GREY_CHIP, GREY_INK, CHIP_GREY = '#e9ecee', '#3d4852', '#f3f4f4'

FOOTER_TEXT = (
    'Team = people with tasks on this tender, those assigned to its sites and anyone who '
    'recorded work on them that day, Design users excluded (shown under Design) · Total = '
    'live sites (test and Cancelled excluded) · Used PMS = any trace in PMS that day, incl. '
    'opening a page · Mobilised = DC created and design started (PMS rule) · Team and site '
    'status as of report time · No use = no trace in PMS that day, not even opening a page '
    '· Updated = recorded work on this tender · Opened only = used PMS, recorded nothing. '
    'Procurement/Design cover all tenders; names: grey = no use, amber = used PMS. QA/QC '
    'and PM handover records may include ended assignments. Source: PMS activity log and '
    'attendance register; test sites excluded.')
#: PD-2 Q1, Zuber's wording.
FOOTER_PD2 = ('Delayed = Site Dashboard overdue rule at the end of the day; pending '
              'deliveries overdue = expected date passed.')


class _Fonts:
    def __init__(self):
        # Lazy import: Pillow is needed only when rendering (as snapshot._fonts()).
        from pathlib import Path

        from PIL import ImageFont
        folder = Path(__file__).resolve().parent / 'fonts' / 'inter'

        def font(weight, size):
            return ImageFont.truetype(str(folder / f'Inter-{weight}.ttf'), size)
        self.title, self.title_side = font('Bold', 36), font('Regular', 18)
        self.place, self.program, self.pill = font('Bold', 28), font('Regular', 20), font('SemiBold', 18)
        self.tile_value, self.tile_of = font('Bold', 38), font('Regular', 20)
        self.tile_label, self.tile_note = font('Regular', 17), font('SemiBold', 16)
        self.head, self.body, self.body_b = font('SemiBold', 15), font('Regular', 18), font('SemiBold', 18)
        self.small, self.chip, self.tag = font('Regular', 16), font('Bold', 15), font('Regular', 15)
        self.box_title, self.box_value, self.box_label = font('Bold', 22), font('Bold', 32), font('Regular', 16)
        self.footer = font('Regular', 15)


class _Flow:
    """Runs laid out left to right inside [x, x + width], wrapping onto new lines of
    `line_h`. Measures without drawing when `paint` is False, so every block and table
    row knows its height before anything is painted. A run that is wider than a whole
    line on its own is cut with '…' — the only way text is ever shortened."""

    def __init__(self, draw, x, y, width, line_h=LINE_H, paint=True):
        self.draw, self.x0, self.x, self.y = draw, x, x, y
        self.width, self.line_h, self.paint = width, line_h, paint

    def run(self, text, font, fill, background=None, keep=False, pad=6):
        pieces = [text] if keep else text.split(' ')
        for i, piece in enumerate(pieces):
            word = piece if keep or i == len(pieces) - 1 else piece + ' '
            extra = 2 * pad if background else 0
            if self.x + self.draw.textlength(word, font=font) + extra > self.x0 + self.width \
                    and self.x > self.x0:
                self.x, self.y = self.x0, self.y + self.line_h
            while word and self.draw.textlength(word, font=font) + extra > self.width:
                word = word[:-2] + '…'     # a single run wider than the line itself
            w = self.draw.textlength(word, font=font) + extra
            if self.paint:
                if background:
                    self.draw.rounded_rectangle([self.x, self.y + 3, self.x + w,
                                                 self.y + self.line_h - 3], 5, fill=background)
                self.draw.text((self.x + (pad if background else 0), self.y + self.line_h / 2),
                               word, font=font, fill=fill, anchor='lm')
            self.x += w
        return self

    def gap(self, px):
        self.x += px
        return self

    @property
    def bottom(self):
        return self.y + self.line_h


def _flowed(draw, x, y, width, build, paint, line_h=LINE_H):
    """Lay `build(flow)` out at (x, y); returns its bottom. Measures, then paints."""
    flow = _Flow(draw, x, y, width, line_h, paint=paint)
    build(flow)
    return flow.bottom


def _wrap(draw, text, font, width):
    lines, line = [], ''
    for word in text.split(' '):
        trial = f'{line} {word}'.strip()
        if line and draw.textlength(trial, font=font) > width:
            lines.append(line)
            line = word
        else:
            line = trial
    return lines + ([line] if line else [])


# Each block is block(draw, fonts, y, paint) -> bottom y; called once to measure (paint
# False, which draws nothing) and once to paint, so the page is exactly as tall as needed.

def _header(fig, page):
    # P4: the page label only when there is more than one, so an old row reads as it did.
    label = f' · Page {page} of {fig["pages"]}' if fig['pages'] > 1 else ''

    def block(draw, f, y, paint):
        if paint:
            draw.text((MARGIN, y), f'PMS Daily · {fig["date_label"]}', font=f.title, fill=INK)
            side = 'Horizon Solar PMS · IST full day' + label
            draw.text((PAGE_W - MARGIN, y + 30), side, font=f.title_side, fill=MUTED,
                      anchor='rs')
            draw.rectangle([MARGIN, y + 52, PAGE_W - MARGIN, y + 56], fill=GREEN)
        return y + 70
    return block


def _tender_heading(t):
    def block(draw, f, y, paint):
        if paint:
            # P1: "Delhi · IPGCL Green".
            place = f'{t["place"]} · '
            draw.text((MARGIN, y + 20), place, font=f.place, fill=INK, anchor='lm')
            x = MARGIN + draw.textlength(place, font=f.place)
            draw.text((x, y + 22), t['program'], font=f.program, fill=MUTED, anchor='lm')
            x += draw.textlength(t['program'], font=f.program) + 18
            pill = (f'Total {t["total"]} · Mobilised {t["mobilised"]} · '
                    f'Active (civil started) {t["active"]}')
            w = draw.textlength(pill, font=f.pill) + 22
            draw.rounded_rectangle([x, y + 4, x + w, y + 38], 6, fill=PALE_GREEN)
            draw.text((x + 11, y + 21), pill, font=f.pill, fill=GREEN, anchor='lm')
        return y + 48
    return block


def _tiles(t):
    note = (f'+ crew at {", ".join(t["crew_not_active"])} (not active)'
            if t['crew_not_active'] else None)
    tiles = [(t['used'], t['team'], 'team members used PMS', None, False),
             (t['worked'], t['team'], 'members recorded work', None, False),
             (t['mobilised_updated'], t['mobilised'], 'mobilised sites updated', None, False),
             (t['active_with_crew'], t['active'], 'active sites with crew', note, False),
             (t['crew'], None, 'crew on site', None, False),
             (len(t['mobilised_no_update']), t['mobilised'], 'mobilised sites, no update',
              None, True)]
    gap = 8
    w = (CONTENT_W - 5 * gap) / 6

    def block(draw, f, y, paint):
        inner = w - 24
        height = 0
        for value, of, label, extra, red in tiles:
            h = 60 + 22 * len(_wrap(draw, label, f.tile_label, inner))
            if extra:
                h += 21 * len(_wrap(draw, extra, f.tile_note, inner))
            height = max(height, h + 10)
        if paint:
            for i, (value, of, label, extra, red) in enumerate(tiles):
                x = MARGIN + i * (w + gap)
                draw.rounded_rectangle([x, y, x + w, y + height], 7,
                                       fill=RED if red else 'white',
                                       outline=None if red else '#d9e0dd', width=2)
                ink = 'white' if red else INK
                draw.text((x + 12, y + 46), str(value), font=f.tile_value, fill=ink, anchor='ls')
                if of is not None:
                    vx = x + 12 + draw.textlength(str(value), font=f.tile_value)
                    draw.text((vx + 3, y + 46), f'/{of}', font=f.tile_of,
                              fill=RED_TAG if red else FAINT, anchor='ls')
                ly = y + 58
                for line in _wrap(draw, label, f.tile_label, inner):
                    draw.text((x + 12, ly), line, font=f.tile_label, fill='white' if red else MUTED)
                    ly += 22
                if extra:
                    for line in _wrap(draw, extra, f.tile_note, inner):
                        draw.text((x + 12, ly), line, font=f.tile_note, fill=RED)
                        ly += 21
        return y + height + 10
    return block


def _line(build, band=None):
    """A flowing line of runs across the page; `band` paints a full-width background."""
    pad = 7 if band else 0

    def block(draw, f, y, paint):
        bottom = _flowed(draw, MARGIN + 2 * pad, y + pad, CONTENT_W - 4 * pad,
                         lambda flow: build(flow, f), False) + pad
        if paint:
            if band:
                draw.rounded_rectangle([MARGIN, y, PAGE_W - MARGIN, bottom], 5, fill=band)
            _flowed(draw, MARGIN + 2 * pad, y + pad, CONTENT_W - 4 * pad,
                    lambda flow: build(flow, f), True)
        return bottom + 6
    return block


def _no_sites_line():
    def build(flow, f):
        flow.run(NO_SITES, f.body, MUTED, keep=True)
    return _line(build)


def _no_update_line(t):
    def build(flow, f):
        flow.run(f'Mobilised, no update · {len(t["mobilised_no_update"])}', f.chip,
                 DARK_RED, PALE_RED, keep=True).gap(10)
        codes = t['mobilised_no_update'] or ['none']
        for i, code in enumerate(codes):
            flow.run(code + (',' if i < len(codes) - 1 else ''), f.body, INK, keep=True).gap(7)
    return _line(build)


def _no_use_band(t):
    def build(flow, f):
        flow.run(f'No use · {len(t["no_use"])}', f.chip, RED, 'white', keep=True).gap(10)
        for i, p in enumerate(t['no_use']):
            if i:
                flow.run(' · ', f.body, 'white', keep=True)
            flow.run(p['name'], f.body, 'white', keep=True).gap(5)
            flow.run(p['role'], f.tag, RED_TAG, keep=True)
    return _line(build, band=RED)


def _no_task_line(t):
    def build(flow, f):
        flow.run(f'No task assigned to following users · {len(t["no_task"])}', f.chip,
                 GREY_INK, GREY_CHIP, keep=True).gap(10)
        for i, p in enumerate(t['no_task']):
            if i:
                flow.run(' · ', f.body, MUTED, keep=True)
            flow.run(p['name'], f.body, INK, keep=True).gap(5)
            flow.run(f'{p["role"]}, {p["how"]}', f.tag, FAINT, keep=True)
    return _line(build)


def _sep_run(flow, f, text, fill, last, font=None):
    """One item kept whole, with ' ·' after it unless it is the last (the items style)."""
    flow.run(text + ('' if last else ' ·'), font or f.body, fill, keep=True).gap(7)


def _delayed_line(t):
    """PD-2 D3: red label with the total (green at 0), then `site (tasks, Nd)`."""
    d = t['delayed']

    def build(flow, f):
        fill, background = (DARK_RED, PALE_RED) if d['total'] else (GREEN, PALE_GREEN)
        flow.run(f'Delayed tasks · {d["total"]}', f.chip, fill, background, keep=True).gap(10)
        for i, s in enumerate(d['sites']):
            _sep_run(flow, f, f'{s["site"]} ({s["tasks"]}, {s["days"]}d)', INK,
                     i == len(d['sites']) - 1 and not d['more_sites'])
        if d['more_sites']:
            flow.run(f'+{d["more_sites"]} more sites ({d["more_tasks"]} tasks)', f.body,
                     FAINT, keep=True)
    return _line(build)


def _deliveries_line(t):
    """PD-2 D4: `site (DC no., categories, full/partial)`, "rejected" and "damaged n" in
    red, then the running "material received x/y"."""
    d = t['deliveries']

    def build(flow, f):
        flow.run(f'Deliveries done · {d["count"]}', f.chip, GREY_INK, GREY_CHIP,
                 keep=True).gap(10)
        if not d['rows']:
            flow.run('none ·', f.body, MUTED, keep=True).gap(7)
        for r in d['rows']:
            flow.run(f'{r["site"]} (DC {r["dc"]}, {r["categories"]},', f.body, INK,
                     keep=True).gap(5)
            flow.run(r['state'], f.body_b if r['state'] == 'rejected' else f.body,
                     RED if r['state'] == 'rejected' else INK, keep=True)
            if r['damaged']:
                flow.run(',', f.body, INK, keep=True).gap(5)
                flow.run(f'damaged {r["damaged"]}', f.body_b, RED, keep=True)
            flow.run(') ·', f.body, INK, keep=True).gap(7)
        flow.run(f'material received {d["received"]}/{d["mobilised"]}', f.body, MUTED,
                 keep=True)
    return _line(build)


def _material_line(t):
    """PD-3 M1/M3: `Structure 3/15 · Inverter 2/15 …`, a (+n) in bold green after a
    component some site first received on the report day."""
    def build(flow, f):
        flow.run('Material received', f.chip, GREY_INK, GREY_CHIP, keep=True).gap(10)
        for i, m in enumerate(t['material']):
            last = i == len(t['material']) - 1
            if not m['new']:
                _sep_run(flow, f, f'{m["label"]} {m["received"]}/{m["mobilised"]}', INK, last)
                continue
            flow.run(f'{m["label"]} {m["received"]}/{m["mobilised"]}', f.body, INK,
                     keep=True).gap(5)
            _sep_run(flow, f, f'(+{m["new"]})', GREEN, last, font=f.body_b)
    return _line(build)


def _pending_line(t):
    """PD-2 D5 / Q5: `site (DC no., DC dated DD Mon, n days)`, overdue ones in red."""
    p = t['pending']

    def build(flow, f):
        label = f'Pending deliveries · {p["count"]}'
        if p['count']:
            label += f' ({p["overdue"]} overdue)'
        flow.run(label, f.chip, GREY_INK, GREY_CHIP, keep=True).gap(10)
        if not p['rows']:
            flow.run('none', f.body, MUTED, keep=True)
        for i, r in enumerate(p['rows']):
            days = f'{r["days"]} day' + ('' if r['days'] == 1 else 's')
            _sep_run(flow, f, f'{r["site"]} (DC {r["dc"]}, DC dated {r["dc_dated"]}, {days})',
                     RED if r['overdue'] else INK, i == len(p['rows']) - 1,
                     font=f.body_b if r['overdue'] else None)
    return _line(build)


def _table(columns, rows):
    """A table whose cells WRAP inside their column: a row is as tall as its tallest cell,
    so no text is ever drawn past its column. `columns` = [(title, x, width, align)];
    each row is a list of cell builders, cell(flow, fonts), one per column."""
    def block(draw, f, y, paint):
        if paint:
            for title, x, width, align in columns:
                tx = MARGIN + x + (width if align == 'right' else 0)
                draw.text((tx, y + 10), title, font=f.head, fill=MUTED,
                          anchor='rm' if align == 'right' else 'lm')
            draw.line([MARGIN, y + 22, PAGE_W - MARGIN, y + 22], fill=RULE, width=2)
        y += 26
        for cells in rows:
            height = 0
            for (title, x, width, align), cell in zip(columns, cells):
                height = max(height, _flowed(draw, MARGIN + x, y, width,
                                             lambda flow: cell(flow, f), False) - y)
            if paint:
                for (title, x, width, align), cell in zip(columns, cells):
                    if align == 'right':
                        # Right-aligned cells are single numbers: measure, then place.
                        probe = _Flow(draw, 0, 0, width, paint=False)
                        cell(probe, f)
                        _flowed(draw, MARGIN + x + width - probe.x, y, width,
                                lambda flow: cell(flow, f), True)
                    else:
                        _flowed(draw, MARGIN + x, y, width, lambda flow: cell(flow, f), True)
                draw.line([MARGIN, y + height + 1, PAGE_W - MARGIN, y + height + 1],
                          fill=ROW_RULE, width=1)
            y += height + 2
        return y + 8
    return block


def _text(text, font='body', fill=INK, keep=False):
    def cell(flow, f):
        if text not in (None, ''):
            flow.run(str(text), getattr(f, font), fill, keep=keep)
    return cell


def _chip(text, fill, background):
    def cell(flow, f):
        flow.run(text, f.chip, fill, background, keep=True)
    return cell


def _items(items, font='body', fill=INK, sep=' · ', more=None):
    """Items kept whole and separated by `sep`, wrapping only between items."""
    def cell(flow, f):
        for i, item in enumerate(items):
            flow.run(item + (sep.rstrip() if i < len(items) - 1 else ''), getattr(f, font),
                     fill, keep=True).gap(7)
        if more:
            flow.run(f'+{more}', getattr(f, font), FAINT, keep=True)
    return cell


PEOPLE_COLUMNS = [('Person', 0, 220, 'left'), ('Role', 228, 52, 'left'),
                  ('Status', 288, 232, 'left'), ('Actions', 526, 70, 'right'),
                  ('What', 612, 300, 'left'), ('Sites', 924, 220, 'left')]

STATUS_CHIPS = {'Updated': (GREEN, PALE_GREEN), 'Updated other tender': (GREEN_2, PALE_GREEN_2),
                'Opened only': (AMBER, PALE_AMBER)}


def _people(t):
    rows = []
    for p in t['people']:
        fill, background = STATUS_CHIPS[p['status']]
        rows.append([
            _text(p['name']), _text(p['role']), _chip(p['status'], fill, background),
            _text(p['actions'], keep=True),
            _items(p['what'], fill=INK if p['status'] == 'Updated' else MUTED),
            _items(p['sites'], font='small', fill=MUTED, sep=', ', more=p['more_sites'])])
    return _table(PEOPLE_COLUMNS, rows)


ATTENDANCE_COLUMNS = [('Site', 0, 110, 'left'), ('Contractor', 118, 440, 'left'),
                      ('Trade', 566, 150, 'left'), ('Crew', 722, 60, 'right'),
                      ('In–Out', 800, 190, 'left'), ('PMS updated', 1000, 144, 'left')]


def _in_out(row):
    def cell(flow, f):
        flow.run(f'{row["in"]}–', f.body, INK, keep=True)
        if row['out']:
            flow.run(row['out'], f.body, INK, keep=True)
        else:
            flow.run('open', f.body_b, AMBER, keep=True)
    return cell


def _attendance(t):
    a = t['attendance']

    def heading(draw, f, y, paint):
        if paint:
            text = f'Vendor attendance · {a["sites"]} sites · {a["crew"]} crew · '
            draw.text((MARGIN, y + 14), text, font=f.body_b, fill=GREEN, anchor='lm')
            draw.text((MARGIN + draw.textlength(text, font=f.body_b), y + 14),
                      f'{a["open"]} open (no time-out)', font=f.body_b,
                      fill=RED, anchor='lm')
        return y + 32

    rows = [[_text(r['site'], 'body_b', keep=True), _text(r['contractor']), _text(r['trade']),
             _text(r['crew'], keep=True), _in_out(r),
             _chip('Yes', GREEN, PALE_GREEN) if r['pms_updated'] else _chip('No', DARK_RED, PALE_RED)]
            for r in a['rows']]

    def block(draw, f, y, paint):
        y = heading(draw, f, y, paint)
        if not rows:
            if paint:
                draw.text((MARGIN, y + 14), 'No attendance recorded.', font=f.body,
                          fill=MUTED, anchor='lm')
            return y + 36
        return _table(ATTENDANCE_COLUMNS, rows)(draw, f, y, paint)
    return block


def _boxes(fig):
    scm, design = fig['scm'], fig['design']
    gap = 18
    w = (CONTENT_W - gap) / 2
    contents = (
        ('Procurement (SCM) · all tenders', scm, [
            (f'{scm["used"]}/{scm["people"]}', 'used PMS', True),
            (str(scm['actions']), 'actions', False),
            (str(scm['dc_created']), 'DCs created', False),
            (str(scm['grn_confirmed']), 'GRNs (by SEs)', False)]),
        ('Design · all tenders', design, [
            (f'{design["used"]}/{design["people"]}', 'used PMS', True),
            (str(design['actions']), 'actions', False),
            (str(design['design_pm_approved']), 'designs PM-approved', False)]))

    def names(box):
        def build(flow, f):
            for n in box['names']:
                fill, background = (AMBER, PALE_AMBER) if n['used'] else (FAINT, CHIP_GREY)
                flow.run(n['name'], f.small, fill, background, keep=True).gap(6)
        return build

    def block(draw, f, y, paint):
        bottoms = [_flowed(draw, 0, y + 112, w - 32, lambda flow: names(box)(flow, f), False)
                   for _, box, _ in contents]
        bottom = max(bottoms) + 14
        if paint:
            for i, (title, box, figures) in enumerate(contents):
                x = MARGIN + i * (w + gap)
                draw.rounded_rectangle([x, y, x + w, bottom], 7, outline='#d9e0dd', width=2)
                draw.text((x + 16, y + 12), title, font=f.box_title, fill=INK)
                fx = x + 16
                for value, label, red in figures:
                    draw.text((fx, y + 48), value, font=f.box_value, fill=RED if red else INK)
                    draw.text((fx, y + 88), label, font=f.box_label, fill=MUTED)
                    fx += max(draw.textlength(label, font=f.box_label),
                              draw.textlength(value, font=f.box_value)) + 26
                _flowed(draw, x + 16, y + 112, w - 32, lambda flow: names(box)(flow, f), True)
        return bottom + 12
    return block


def _footer(fig):
    # PD-2 Q1: Zuber's wording, only on a report that carries the PD-2 lines.
    text = FOOTER_TEXT + (' ' + FOOTER_PD2 if fig['has_lists'] else '')

    def block(draw, f, y, paint):
        lines = _wrap(draw, text, f.footer, CONTENT_W)
        if paint:
            for i, line in enumerate(lines):
                draw.text((MARGIN, y + i * 21), line, font=f.footer, fill=FAINT)
        return y + 21 * len(lines) + 4
    return block


def _blocks(fig, page):
    """The blocks of one page (P1): header, that page's tenders, and on the last page the
    company-wide boxes and the footer."""
    blocks = [_header(fig, page)]
    for t in fig['tenders']:
        if t['page'] != page:
            continue
        blocks.append(_tender_heading(t))
        if not t['in_execution']:
            blocks.append(_no_sites_line())
            continue
        blocks += [_tiles(t), _no_update_line(t), _people(t), _no_use_band(t),
                   _no_task_line(t)]
        # PD-2 D7: after the no-task line, before Vendor attendance; absent on old rows.
        if t['delayed'] is not None:
            blocks += [_delayed_line(t), _deliveries_line(t)]
            # PD-3 M1: right after "Deliveries done"; absent on a row stored before PD-3.
            if t['material'] is not None:
                blocks.append(_material_line(t))
            blocks.append(_pending_line(t))
        blocks.append(_attendance(t))
    return blocks + ([_boxes(fig), _footer(fig)] if page == fig['pages'] else [])


def render_pms_daily(payload):
    """The sheet as a list of PNGs, one per page in order, each 1240 px wide and as tall
    as the day needs (P4). One image for a row stored before PD-4 (P7)."""
    fig = sheet(payload)
    fonts = _Fonts()
    return [_render_page(_blocks(fig, page), fonts) for page in range(1, fig['pages'] + 1)]


def _render_page(blocks, fonts):
    """One page's blocks as PNG bytes: measured first, then painted."""
    # Lazy import: Pillow is needed only when rendering (see _Fonts).
    from PIL import Image, ImageDraw
    measure = ImageDraw.Draw(Image.new('RGB', (1, 1)))
    y = MARGIN
    for block in blocks:
        y = block(measure, fonts, y, False)
    image = Image.new('RGB', (PAGE_W, max(MIN_H, int(y + MARGIN))), 'white')
    draw = ImageDraw.Draw(image)
    y = MARGIN
    for block in blocks:
        y = block(draw, fonts, y, True)
    out = io.BytesIO()
    image.save(out, format='PNG', optimize=True)
    return out.getvalue()
