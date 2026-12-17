"""
RPT-B2a — the Reports section's pages: the list of reports (level 1) and one generated
report (level 2), with the first report on it, Active users.

    /reports/                          reports_home     the report cards (D2)
    /reports/<slug>/?period=…&date=…   report_detail    one report for one period (D3)

Layout follows the approved prototype docs/prototypes/rpt-prototype.html, drawn in this
app's Bootstrap shell (base.html) rather than the prototype's Tailwind.

WHERE THE FIGURES COME FROM (D8). Every number is read from report_activity — B1's
activity_report() and accounts_by_role() — and this module only SHAPES it: picks rows,
sorts, works out a percentage. No query is written here or in the templates; a figure
B1 does not return is a new helper in report_activity.py with its own test, never a
query in a view. So the page's query count is the helpers' count, fixed whatever the
period's length or the number of sites (tests_report_pages pins it).

THE REGISTRY. REPORTS maps a slug to what a report is: title, description, the "How it's
counted" definition, its template and a builder. A builder takes a report_periods.Period
and returns one plain context dict; report_detail adds the period, the parse error,
"Generated HH:MM" and "by". B2b adds reports 2 and 3 as two more entries.

READ-ONLY. Nothing in this module writes.
"""

from dataclasses import dataclass
from datetime import timedelta
from typing import Callable

from django.http import Http404
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .decorators import _forbidden, login_required
from .permissions import user_can_view_reports
from .report_activity import (CATEGORY_OTHER, REPORT_TYPES, STAGE_DESIGN, STAGE_EXECUTION,
                              SYSTEM_NAME, TYPE_LABELS, accounts_by_role,
                              action_kind_label, activity_by_type, activity_report,
                              resco_phases, site_roster, tender_of, tender_rows,
                              tenders_with_active_site)
from .site_dashboard import QUIET_DAYS
from .report_periods import (PERIOD_DATE, PERIOD_MONTH, PERIOD_RANGE, PERIOD_TODAY,
                             PERIOD_WEEK, PERIOD_YESTERDAY, REPORTS_START, parse_period)


#: The period chips, in the order every report card and report header shows them (D2).
PERIOD_CHOICES = (
    (PERIOD_TODAY, 'Today'),
    (PERIOD_YESTERDAY, 'Yesterday'),
    (PERIOD_WEEK, 'This week'),
    (PERIOD_MONTH, 'This month'),
    (PERIOD_DATE, 'On date'),
    (PERIOD_RANGE, 'Date range'),
)
PERIOD_KEY_SET = frozenset(k for k, _ in PERIOD_CHOICES)

#: Site labels shown in a "Who was active" row before "+N more"; the rest are inside a
#: <details>, so a user with 140 sites keeps a one-line row (edge case 2).
SITES_SHOWN = 6

#: Action kinds shown in the "What" column: the top three, as the spec asks.
KINDS_SHOWN = 3

#: The words in a tile that never compares (D4): open tasks are counted as of now, so a
#: "vs yesterday" beside them would compare today's count with today's count.
AS_OF_NOW = 'as of now'

NO_ACTIVITY = 'No activity in this period'

#: Tile tones. GOOD/BAD colour a comparison by whether its direction is welcome.
TONE_GOOD, TONE_BAD, TONE_FLAT = 'good', 'bad', 'flat'


# ---------------------------------------------------------------------------
# Shaping helpers (pure Python over B1's results)
# ---------------------------------------------------------------------------

def compare(current, previous, previous_label, up_is_good=True):
    """The comparison line under a tile (D4), or None when there is no previous period.

    Returns {'arrow', 'word', 'text', 'tone', 'label'}: '▲' / '▼' (with 'up' / 'down' for
    screen readers, which would otherwise read the glyph's name) and '23%', 'no change', or
    'was 0' when the previous figure is 0 (a percentage of nothing is meaningless; ruling
    on the pre-flight). `label` is B1's previous-period label ('vs 26 Nov 2026'), used as
    it is so every report compares against the same words (report_periods D3)."""
    if previous is None:
        return None
    if current == previous:
        return {'arrow': '', 'word': '', 'text': 'no change', 'tone': TONE_FLAT,
                'label': previous_label}
    up = current > previous
    tone = TONE_GOOD if up == up_is_good else TONE_BAD
    if previous == 0:
        return {'arrow': '▲', 'word': 'up', 'text': 'was 0', 'tone': tone,
                'label': previous_label}
    pct = round(abs(current - previous) / previous * 100)
    return {'arrow': '▲' if up else '▼', 'word': 'up' if up else 'down', 'text': f'{pct}%',
            'tone': tone, 'label': previous_label}


def tile(label, value, comparison=None, as_of_now=False, note='', tone=''):
    """One tile's context. An as-of-now tile never carries a comparison (D4)."""
    return {'label': label, 'value': value, 'note': note, 'tone': tone,
            'as_of_now': as_of_now, 'compare': None if as_of_now else comparison}


def _local(moment):
    return timezone.localtime(moment) if moment else None


def _site_list(site_ids, sites):
    """{'shown', 'more', 'all'} for a Sites cell: the first SITES_SHOWN labels, how many
    more there are, and every label for the <details>. Ids are already in label order."""
    labels = [sites[pk].label for pk in site_ids if pk in sites]
    return {'shown': labels[:SITES_SHOWN], 'more': max(0, len(labels) - SITES_SHOWN),
            'all': labels, 'count': len(labels)}


def _bulk_action_text(action_code):
    """'design_allocated + design_qc_assigned' (BulkAction.action_code) as words:
    'Allocated + QC assigned'. The table's own column says these are bulk actions."""
    return ' + '.join(action_kind_label(code) for code in action_code.split(' + '))


# ---------------------------------------------------------------------------
# Report 1: Active users
# ---------------------------------------------------------------------------

def build_active_users(period):
    """The Active users report's context for `period`: 4 tiles and 5 tables.

    Two helper calls and nothing else: activity_report() (10 queries, both periods) and
    accounts_by_role() (1). Everything below rearranges what they returned."""
    report = activity_report(period)
    cur, prev = report.current, report.previous
    prev_label = period.previous.label if period.previous else ''
    users = cur.active_users

    tiles = [
        tile('Active users', users.users,
             compare(users.users, prev.active_users.users if prev else None, prev_label),
             tone=TONE_GOOD),
        # More people signing in without acting is not welcome, so "up" reads red.
        tile('Signed in, no action', len(cur.signed_in_no_action),
             compare(len(cur.signed_in_no_action),
                     len(prev.signed_in_no_action) if prev else None, prev_label,
                     up_is_good=False),
             note='Opened PMS, changed nothing'),
        tile('Open tasks, no activity', len(cur.open_tasks_no_activity), as_of_now=True,
             note='Holding open tasks, no action in the period', tone=TONE_BAD),
        tile('Actions', users.actions,
             compare(users.actions, prev.active_users.actions if prev else None, prev_label)),
    ]

    # By role: every role with an active account, including roles nobody in which acted
    # (Q4), idle roles first (Active % ascending, then the role name).
    accounts = accounts_by_role()
    acted = {r.role: r for r in users.by_role}
    by_role = []
    for role in set(accounts) | set(acted):
        n_accounts = accounts.get(role, 0)
        total = acted.get(role)
        n_users = total.users if total else 0
        pct = round(n_users / n_accounts * 100) if n_accounts else None
        by_role.append({'role': role, 'users': n_users,
                        'actions': total.actions if total else 0,
                        'accounts': n_accounts, 'pct': pct})
    # A role with active users but no counted account (not possible while both read the
    # D11 rule, kept safe) sorts last rather than raising on None.
    by_role.sort(key=lambda r: (r['pct'] is None, r['pct'] if r['pct'] is not None else 0,
                                r['role']))

    who = [{'name': r.name, 'role': r.role, 'actions': r.actions,
            'sites': _site_list(r.site_ids, cur.sites),
            'bulk_only_sites': r.bulk_only_site_count,
            'no_site': r.actions_without_site,
            'kinds': r.kinds[:KINDS_SHOWN]}
           for r in sorted(users.rows, key=lambda r: (-r.actions, r.name.lower()))]

    # B1 already sorts these: overdue descending, then open descending, then name.
    idle = [{'name': r.name, 'role': r.role, 'open': r.open_tasks,
             'overdue': r.overdue_tasks, 'last': _local(r.last_action_at)}
            for r in cur.open_tasks_no_activity]

    signed_in = [{'name': r.name, 'role': r.role, 'sign_ins': r.sign_ins,
                  'last': _local(r.last_signed_in_at)} for r in cur.signed_in_no_action]

    bulk = [{'name': b.actor_name, 'action': _bulk_action_text(b.action_code),
             'started': _local(b.started_at), 'sites': _site_list(b.site_ids, cur.sites)}
            for b in cur.bulk_actions]

    return {'tiles': tiles, 'by_role': by_role, 'who': who, 'idle': idle,
            'signed_in': signed_in, 'bulk': bulk,
            'actions_without_site': users.actions_without_site}


# ---------------------------------------------------------------------------
# Shaping shared by reports 2 and 3 (RPT-B2b)
# ---------------------------------------------------------------------------

#: Rows a long table shows before the rest go inside a <details> (spec, tables 2 and 3).
MOST_ACTIVE_SHOWN = 25
GONE_QUIET_SHOWN = 30
TOP_KINDS_SHOWN = 15

#: How a site's stage reads in a table. Cancelled and Completed sites never reach these
#: reports' rows (report_activity.CREDIT_ONLY_STAGES).
STAGE_LABELS = {STAGE_EXECUTION: 'Execution', STAGE_DESIGN: 'Design'}


def _type_label(project_type):
    """'OPEX' -> 'RESCO': the label Project.PROJECT_TYPE_CHOICES gives the stored value."""
    return TYPE_LABELS.get(project_type, project_type)


def _parts(rows, shown):
    """A long list as the parts its template draws: the first `shown` rows open, the rest
    (if any) inside one <details>. Each part carries `more` so the template wraps only the
    second; the same row markup draws both, and a closed <details> prints collapsed."""
    parts = [{'rows': rows[:shown], 'more': False}]
    if len(rows) > shown:
        parts.append({'rows': rows[shown:], 'more': True})
    return parts


def _site_cell(site):
    return {'label': site.label, 'name': site.name, 'tender': tender_of(site)[1]}


# ---------------------------------------------------------------------------
# Report 2: Active projects, tenders & sites
# ---------------------------------------------------------------------------

def build_active_sites(period):
    """The Active projects, tenders & sites report's context for `period`: 4 tiles and 3
    tables. Three helper calls: activity_report() (10 queries, both periods),
    site_roster() (2: the live sites as of now and their latest activity) and nothing
    else; tender rows are pure Python over those two."""
    report = activity_report(period)
    cur, prev = report.current, report.previous
    prev_label = period.previous.label if period.previous else ''
    roster = site_roster()

    tenders = tender_rows(cur, roster)
    with_active, with_execution = tenders_with_active_site(tenders)
    # The previous period's x counts against the SAME y: sites in execution are as of now.
    prev_with_active = tenders_with_active_site(tender_rows(prev, roster))[0] if prev else None
    quiet = sorted((r for r in roster if r.gone_quiet),
                   key=lambda r: (-r.quiet_days, r.site.label))
    sites, prev_sites = cur.active_sites, prev.active_sites if prev else None

    tiles = [
        tile('Active sites in execution', sites.in_execution,
             compare(sites.in_execution, prev_sites.in_execution if prev else None,
                     prev_label), tone=TONE_GOOD),
        tile('Active sites in design (Draft)', sites.in_design,
             compare(sites.in_design, prev_sites.in_design if prev else None, prev_label)),
        tile('Tenders with an active site', f'{with_active} of {with_execution}',
             compare(with_active, prev_with_active, prev_label),
             note='Tenders with sites in execution'),
        tile(f'Gone quiet {QUIET_DAYS}+ days', len(quiet), as_of_now=True,
             note='Sites in execution with no update', tone=TONE_BAD),
    ]

    by_tender = [{'label': t.label, 'type': ' / '.join(_type_label(x) for x in t.project_types),
                  'in_execution': t.in_execution, 'active': t.active, 'pct': t.active_pct,
                  'design_active': t.design_active, 'gone_quiet': t.gone_quiet}
                 for t in tenders]

    # B1 already sorts the active sites: most actions first, then label.
    most_active = [{'site': _site_cell(s.site), 'stage': STAGE_LABELS.get(s.site.stage, ''),
                    'actions': s.actions, 'people': s.people,
                    'last': _local(s.last_activity_at)}
                   for s in sites.rows]

    gone_quiet = [{'site': _site_cell(r.site), 'pm': r.pm_name, 'days': r.quiet_days,
                   'when': _local(r.latest.at) if r.latest else None,
                   'who': r.latest.who if r.latest else '',
                   'what': r.latest.what if r.latest else ''}
                  for r in quiet]

    return {'tiles': tiles, 'by_tender': by_tender,
            'most_active': _parts(most_active, MOST_ACTIVE_SHOWN),
            'most_active_count': len(most_active),
            'gone_quiet': _parts(gone_quiet, GONE_QUIET_SHOWN),
            'gone_quiet_count': len(gone_quiet),
            'system_name': SYSTEM_NAME, 'quiet_days': QUIET_DAYS}


# ---------------------------------------------------------------------------
# Report 3: Site activities by type
# ---------------------------------------------------------------------------

def build_site_activity(period):
    """The Site activities by type report's context for `period`: 4 tiles and 4 tables.
    Two helper calls: activity_report() (10 queries, both periods) and resco_phases()
    (1); activity_by_type() is pure Python over them."""
    report = activity_report(period)
    cur, prev = report.current, report.previous
    prev_label = period.previous.label if period.previous else ''
    phases = resco_phases()
    now = activity_by_type(cur, phases)
    before = activity_by_type(prev, phases) if prev else None

    tiles = [tile(f'{_type_label(t)} actions', now.totals[t],
                  compare(now.totals[t], before.totals[t] if before else None, prev_label))
             for t in REPORT_TYPES]
    # A crew on site with nothing recorded is work going unlogged: more of it is not
    # welcome, so "up" reads red.
    tiles.append(tile('Sites with attendance only', len(cur.attendance_only),
                      compare(len(cur.attendance_only),
                              len(prev.attendance_only) if prev else None, prev_label,
                              up_is_good=False),
                      note='Crew logged, nothing else recorded'))

    types = [{'key': t, 'label': _type_label(t)} for t in REPORT_TYPES]

    def row(counts):
        # (type label, n) per column, so each stacked mobile cell names its own column.
        return {'cells': [(_type_label(t), counts[t]) for t in REPORT_TYPES],
                'total': sum(counts[t] for t in REPORT_TYPES)}

    categories = [dict(row(cells), name=name, other=name == CATEGORY_OTHER)
                  for name, cells in now.categories]
    totals = row(now.totals)
    attendance = row(now.attendance_entries)

    phase_rows = [{'name': label, 'sites': n_sites, 'events': n_events}
                  for label, n_sites, n_events in now.phases]
    kinds = [{'kind': kind, 'type': _type_label(t), 'count': n}
             for kind, t, n in now.top_kinds[:TOP_KINDS_SHOWN]]
    attendance_only = [{'site': _site_cell(a.site), 'contractors': a.contractors,
                        'man_days': a.man_days}
                       for a in sorted(cur.attendance_only,
                                       key=lambda a: (-a.man_days, a.site.label))]

    return {'tiles': tiles, 'types': types, 'categories': categories, 'totals': totals,
            'attendance': attendance, 'phases': phase_rows, 'kinds': kinds,
            'attendance_only': attendance_only,
            # ((code, n), ...) behind the Other row (ruling 3); a blank code reads '(blank)'.
            'other_codes': [(code or '(blank)', n) for code, n in now.other_codes]}


@dataclass(frozen=True)
class ReportSpec:
    slug: str
    title: str
    description: str              # the card's one line
    definition: str               # "How it's counted", on the card and under the title
    template: str
    builder: Callable             # Period -> context dict
    icon: str = 'file-earmark-text'   # Bootstrap Icons name, without the "bi-" prefix


REPORTS = {spec.slug: spec for spec in (
    ReportSpec(
        slug='active-users',
        title='Active users',
        description='Who used PMS in the period, by role, and who has open tasks but did '
                    'nothing.',
        definition='Active = at least one recorded action (an update, upload, approval or '
                   'attendance entry). A sign-in with no action is shown separately. A bulk '
                   'action, one submission across many sites, counts as one action.',
        template='projects/reports/report_active_users.html',
        builder=build_active_users,
        icon='people'),
    ReportSpec(
        slug='active-sites',
        title='Active projects, tenders & sites',
        description='Which tenders and sites had work recorded in the period, the busiest '
                    'sites, and the sites that have gone quiet.',
        definition="Active = any recorded action on the site in the period. Attendance and "
                   "page opens don't count. Gone quiet uses the Site Dashboard's 7-day rule.",
        template='projects/reports/report_active_sites.html',
        builder=build_active_sites,
        icon='geo-alt'),
    ReportSpec(
        slug='site-activity',
        title='Site activities by type',
        description='What kind of work was recorded on Residential, RESCO and CAPEX sites, '
                    'by category, and on RESCO sites by phase.',
        definition="Types: RESCO is stored as OPEX. Categories come from each action's code; "
                   "uncoded actions fall under Other.",
        template='projects/reports/report_site_activity.html',
        builder=build_site_activity,
        icon='bar-chart'),
)}


# ---------------------------------------------------------------------------
# The period form's values
# ---------------------------------------------------------------------------

def _form_values(params, period, today):
    """What the period chips and date inputs show: the values the person sent, so a bad
    range can be corrected in place, else the period being shown. Plain strings for the
    template; never parsed here (parse_period is the one reader)."""
    sent = (params.get('period') or '').strip().lower()
    key = sent if sent in PERIOD_KEY_SET else period.key
    week_ago = today - timedelta(days=6)
    return {
        'period': key,
        'date': (params.get('date') or '').strip()
        or (period.start_date if period.key == PERIOD_DATE else today).isoformat(),
        'from': (params.get('from') or '').strip()
        or (period.start_date if period.key == PERIOD_RANGE else week_ago).isoformat(),
        'to': (params.get('to') or '').strip()
        or (period.end_date if period.key == PERIOD_RANGE else today).isoformat(),
        'max': today.isoformat(),
        # The browser refuses a day before REPORTS_START; parse_period refuses it too.
        'min': REPORTS_START.isoformat(),
    }


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

@login_required
@never_cache
@require_safe
def reports_home(request):
    """The list of reports, each with its period chips and a Generate button (D2).
    Access: CEO, Admin and System Admin with an active login and profile. GET only."""
    # Reports list every colleague's activity, which no other role reads (RPT-B1 D1):
    # permissions.user_can_view_reports admits only those three roles, and only while
    # both the login and the profile are active. Everyone else gets the same 403 page
    # the Daily Report's role gate returns, so a probe learns nothing from the answer.
    if not user_can_view_reports(request.user):
        return _forbidden(request)
    today = timezone.localdate()
    # No period is parsed here: every card starts on Today (the prototype's default).
    form = {'period': PERIOD_TODAY, 'date': today.isoformat(),
            'from': (today - timedelta(days=6)).isoformat(), 'to': today.isoformat(),
            'max': today.isoformat(), 'min': REPORTS_START.isoformat()}
    return render(request, 'projects/reports/reports_home.html', {
        'reports': list(REPORTS.values()),
        'form': form,
        'period_choices': PERIOD_CHOICES,
    })


@login_required
@never_cache
@require_safe
def report_detail(request, slug):
    """One report for one period: header, period chips, tiles, then tables (D3).
    Access: CEO, Admin and System Admin with an active login and profile. GET only."""
    # The same gate and refusal as reports_home. Checked BEFORE the slug is looked up, so
    # someone refused cannot tell a real report's address from a made-up one.
    if not user_can_view_reports(request.user):
        return _forbidden(request)
    spec = REPORTS.get(slug)
    if spec is None:
        raise Http404('No such report')

    today = timezone.localdate()
    # parse_period never raises: a bad period comes back as TODAY plus a sentence, shown
    # in red above today's figures (B1 open question 5).
    period, error = parse_period(request.GET, today)
    context = spec.builder(period)
    user = request.user
    context.update({
        'report': spec,
        'period': period,
        'period_error': error,
        'generated_at': timezone.localtime(timezone.now()),
        'generated_by': user.get_full_name() or user.username,
        'form': _form_values(request.GET, period, today),
        'period_choices': PERIOD_CHOICES,
    })
    return render(request, spec.template, context)
