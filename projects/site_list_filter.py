"""
DW-10 — the tender / status / Site ID filter bar on the designer's site lists.

Used by the Design dashboard (views.dashboard_design) and My design sites
(design_views.design_my_sites), and drawn by projects/design/_site_list_filter.html with
projects/static/projects/js/site_list_filter.js. The QC queue and the Head's lists are
NOT wired to it yet (DW-10, F8); the Head's sites list has its own DA-1 filter.

WHAT THE SERVER DOES AND WHAT THE BROWSER DOES
----------------------------------------------
The filtering itself happens in the browser, on rows already in the page: no extra query,
and which sites a user sees is decided by the view's queryset exactly as before. The server
only (1) tags each row with its tender key, status group and search text, and (2) reads the
address (?tender=&status=&q=) back, validates it, and renders the bar with that choice and
its counts already marked (Q10), so a refresh, Back or a shared link opens on the same
choice. The bar stays hidden until the script starts, so with JavaScript off the page shows
every site and no dead buttons.

THE MATCH RULE IS IN TWO PLACES, deliberately: site_list_filter_context() below (for the
counts the server renders) and the script (for every click after that). Both are three
lines; tests_dw10_site_list_filter pins the server side and the rows' attributes the script
reads. Change one, change the other.

NO QUERY. Every function here reads rows and Project instances the view already loaded
(Project.program comes with the view's select_related).
"""
from .design_metrics import SITE_LIST_GROUPS, SITE_LIST_OPEN, SITE_LIST_OPEN_GROUPS

#: The Site ID search is trimmed and capped, as on the Head's sites list (HEAD_SITES_Q_MAX).
SITE_LIST_Q_MAX = 50

#: The one tender button that is not a programme: Residential rows on the home page (Q5).
SITE_LIST_RESIDENTIAL = 'residential'
SITE_LIST_RESIDENTIAL_LABEL = 'Residential'


def site_list_tender(project):
    """(key, label) of the tender button this site falls under, or ('', '') for none.

    OPEX: its programme, keyed by pk and labelled by name (Q7: the name keeps IPGCL Clean
    and IPGCL Green apart, which the client name does not). Residential: the one
    "Residential" button (Q5). Anything else (a CAPEX project, an OPEX site with no
    programme) has no tender button and shows under "All" only; the page does not break.
    """
    if project.project_type == 'OPEX':
        program = project.program
        if program is None:
            return '', ''
        return str(program.pk), program.name
    if project.project_type == 'Residential':
        return SITE_LIST_RESIDENTIAL, SITE_LIST_RESIDENTIAL_LABEL
    return '', ''


def tag_site_list_row(row, project, group):
    """Add the three keys the row's data attributes carry. `group` is a SITE_LIST_* key
    from design_metrics.site_list_group(), or '' for a row with no design status (a
    Residential project), which then shows under status "All" only (Q5)."""
    row['filter_tender'], row['filter_tender_label'] = site_list_tender(project)
    row['filter_group'] = group
    row['filter_search'] = project.project_id.lower()
    row['filter_opex'] = project.project_type == 'OPEX'
    return row


def _matches_status(group, status):
    """The status half of the match rule (see the module note: the script repeats it)."""
    if not status:
        return True
    if status == SITE_LIST_OPEN:
        return group in SITE_LIST_OPEN_GROUPS
    return group == status


def site_list_filter_context(rows, params):
    """The bar's context for `rows` (tagged by tag_site_list_row()), or None for no bar.

    None when no row is an OPEX site (Q5): a list of Residential projects alone, or no
    rows at all, keeps the page exactly as it was, empty message included.

    `params` is request.GET. An unknown tender or status is dropped, never echoed back, so
    a tampered address opens on "All". Counts: the tender buttons count the whole list;
    the status buttons count within the chosen tender (F3); neither follows the search,
    which only narrows "Showing N of M".
    """
    if not any(row['filter_opex'] for row in rows):
        return None

    tender_labels = {}
    for row in rows:
        if row['filter_tender']:
            tender_labels[row['filter_tender']] = row['filter_tender_label']

    tender = (params.get('tender') or '').strip()
    if tender not in tender_labels:
        tender = ''
    status = (params.get('status') or '').strip()
    status_keys = {SITE_LIST_OPEN} | {key for key, _ in SITE_LIST_GROUPS}
    if status not in status_keys:
        status = ''
    q = (params.get('q') or '').strip()[:SITE_LIST_Q_MAX]
    needle = q.lower()

    in_tender = [row for row in rows if not tender or row['filter_tender'] == tender]

    # Programmes by name, Residential last: it is not a tender, just the rest of the list.
    ordered = sorted(tender_labels.items(),
                     key=lambda kv: (kv[0] == SITE_LIST_RESIDENTIAL, kv[1].lower()))
    tenders = [{'key': '', 'label': 'All', 'count': len(rows), 'active': tender == ''}]
    for key, label in ordered:
        tenders.append({'key': key, 'label': label, 'active': key == tender,
                        'count': sum(1 for row in rows if row['filter_tender'] == key)})

    statuses = []
    for key, label in [('', 'All'), (SITE_LIST_OPEN, 'Open')] + list(SITE_LIST_GROUPS):
        statuses.append({'key': key, 'label': label, 'active': key == status,
                         'count': sum(1 for row in in_tender
                                      if _matches_status(row['filter_group'], key))})

    shown = sum(1 for row in in_tender
                if _matches_status(row['filter_group'], status)
                and (not needle or needle in row['filter_search']))
    return {
        'tender': tender, 'status': status, 'q': q, 'q_max': SITE_LIST_Q_MAX,
        'tenders': tenders, 'statuses': statuses,
        'shown': shown, 'total': len(rows),
        # Space-separated for the script's data attribute: the groups "Open" covers.
        'open_groups': ' '.join(key for key, _ in SITE_LIST_GROUPS
                                if key in SITE_LIST_OPEN_GROUPS),
    }
