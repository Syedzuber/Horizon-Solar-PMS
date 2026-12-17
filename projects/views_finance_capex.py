"""
FIN-D-B4b — the CAPEX page for Finance (/finance/capex/): a list of the live CAPEX sites
and nothing else (FIN-D D7). PMS holds no CAPEX money yet: CAPEX payment milestones are
not defined and CAPEX payment requests are not raised, so the page shows no money figure
apart from each site's contract value, and says why under its title (the D7 note).

READ ONLY. Writes nothing, posts nothing: the chips and each row's "Open site page" are
plain links, and the site page keeps its own gate. No search and no pages (Zuber, 15 Dec:
add both as a follow-up once CAPEX passes 25 sites).

WHO (O3): permissions.user_can_view_finance_type_pages — Finance (the Finance Head
included), CEO, Admin and System Admin with an active login and profile. The contract
value is shown only where permissions.user_can_see_contract_value allows (R12).

SCOPE (D23): permissions.dashboard_not_cancelled_sites() (not deleted, not test, not
Cancelled; a money scope that keeps Completed sites, CX-B2 answer 7),
CAPEX. "In execution" (the default chip) is every one of those not in Draft — the
dashboard CAPEX card's own count (views_finance_dashboard._site_figures), so the card and
the chip always show the same number. "All" adds the Drafts, each with a Draft pill, as on
the Residential page.

THE QUERIES: one of the page's own, fixed whatever the number of sites —
    1. sites   the live CAPEX sites, Draft included, with the PM and the PM's login
The chips, counts and rows are then worked out in Python. The contract-value check and the
header read the profile already loaded with the user, so they cost no query.
"""
from dataclasses import dataclass
from urllib.parse import urlencode

from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .decorators import _forbidden, login_required
from .permissions import (dashboard_not_cancelled_sites, user_can_see_contract_value,
                          user_can_view_finance_type_pages)
from .site_bd import display_name
# _header is the Residential page's header rule (back link and crumb), shared so the
# Finance type pages cannot drift. Not circular: views_finance_residential never imports
# this module.
from .views_finance_residential import _header
from .views_finance_work import rupees

CAPEX = 'CAPEX'
DRAFT = 'Draft'

#: D7 (Zuber, 14 Dec): the fixed note under the page title.
CAPEX_PAGE_NOTE = ('CAPEX money is not tracked in PMS yet: payment milestones are not '
                   'defined and payment requests are not raised for CAPEX.')

#: The chips, in the order drawn. The first is the default (D23).
CHIPS = (
    ('execution', 'In execution'),
    ('all', 'All'),
)
CHIP_LABELS = dict(CHIPS)
DEFAULT_CHIP = 'execution'

#: The text for an empty field (answer 4).
EMPTY = '—'
NO_PM_TEXT = 'No PM'


@dataclass
class SiteRow:
    """One listed site, as the template draws it."""
    project: object
    draft: bool               # Draft: listed under "All" only, with a Draft pill
    tone: str                 # the status pill's colour: 'mut' for Draft, else 'info'
    dc_text: str              # '180 kW' or EMPTY
    ac_text: str
    pm_text: str              # the PM's name or NO_PM_TEXT
    activated_text: str       # the IST date of activated_at, or EMPTY
    target_text: str
    contract_shown: bool      # user_can_see_contract_value for this viewer and site
    contract_text: str        # '₹1,80,00,000', or EMPTY when not set (shown only if allowed)
    href: str                 # the site page


def _kw_text(value):
    # floatformat's "-2" rule in Python: 180.00 → '180', 180.50 → '180.5'.
    if value is None:
        return EMPTY
    return f'{value.normalize():f} kW'


def _date_text(value):
    return f'{value.day} {value:%b %Y}' if value else EMPTY


def _sites():
    """Query 1. Every live CAPEX site (D23: permissions.dashboard_not_cancelled_sites(), the
    dashboard card's own scope), Draft included — the view splits them by chip — with the
    PM and the PM's login in the same query, so a row's name costs nothing more. Ordered
    by project id (answer 2)."""
    return list(dashboard_not_cancelled_sites()
                .filter(project_type=CAPEX)
                .select_related('assigned_pm__user')
                .order_by('project_id'))


def _row(user, project):
    activated = timezone.localtime(project.activated_at).date() if project.activated_at else None
    shown = user_can_see_contract_value(user, project)
    return SiteRow(
        project=project,
        draft=project.status == DRAFT,
        # Grey for Draft, as the Residential page's Draft pill; one neutral colour for
        # every other status, because no status here asks Finance to act.
        tone='mut' if project.status == DRAFT else 'info',
        dc_text=_kw_text(project.dc_capacity_kw),
        ac_text=_kw_text(project.ac_capacity_kw),
        pm_text=display_name(project.assigned_pm) if project.assigned_pm_id else NO_PM_TEXT,
        # Answer 5: activated_at is stored in UTC; the row shows the date in IST.
        activated_text=_date_text(activated),
        target_text=_date_text(project.target_commissioning_date),
        contract_shown=shown,
        contract_text=(rupees(project.contract_value) or EMPTY) if shown else '',
        href=reverse('project_overview', args=[project.project_id]),
    )


def _chip_href(key):
    url = reverse('finance_capex')
    return url if key == DEFAULT_CHIP else f'{url}?{urlencode({"chip": key})}'


@login_required
@never_cache
@require_safe
def finance_capex(request):
    """
    The CAPEX page for Finance: the D7 note, two chips ("In execution", "All") and one row
    per live CAPEX site with a link to its site page (FIN-D-B4b, D7, D23). Read only; no
    money figure but the contract value.
    Access: Finance (the Finance Head included), CEO, Admin and System Admin with an
    active login and profile (permissions.user_can_view_finance_type_pages, O3); everyone
    else gets the 403 page, anonymous users the login redirect. GET only (require_safe).
    never_cache, because Back from a site page must not show the list as it was.
    """
    # O3: Finance works from the Finance type pages; CEO, Admin and System Admin read
    # them. Every other role has no portfolio money to read (the contract values here) and
    # is refused with the same 403 every wrong-role page gives, so a probe learns nothing.
    if not user_can_view_finance_type_pages(request.user):
        return _forbidden(request)

    user = request.user
    chip = request.GET.get('chip', '')
    chip = chip if chip in CHIP_LABELS else DEFAULT_CHIP

    rows = [_row(user, p) for p in _sites()]
    counts = {'execution': sum(1 for r in rows if not r.draft), 'all': len(rows)}
    shown = rows if chip == 'all' else [r for r in rows if not r.draft]

    return render(request, 'projects/finance_capex.html', {
        'note': CAPEX_PAGE_NOTE,
        'chip': chip,
        'chips': [{'key': key, 'label': label, 'count': counts[key],
                   'href': _chip_href(key), 'active': key == chip}
                  for key, label in CHIPS],
        'rows': shown,
        'count': len(shown),
        # The Contract value column is drawn only when some listed row may show it, so a
        # viewer the gate refuses everywhere sees no empty column.
        'contract_column': any(r.contract_shown for r in shown),
        'in_execution': counts['execution'],
        'drafts': counts['all'] - counts['execution'],
        **_header(user),
    })
