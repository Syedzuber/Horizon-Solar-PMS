from .decorators import get_user_dashboard
from .forms import TYPED_DATE_FLOOR, typed_date_ceiling
from .models import Notification
from .permissions import (
    user_can_manage_stock_locations, user_can_view_om_residential, user_can_view_payment_queue,
    user_can_view_purchases_workspace, user_can_view_reports, user_can_view_site_dashboard,
    user_can_view_vendor_list,
)


def notifications(request):
    if not request.user.is_authenticated:
        return {'unread_notification_count': 0}
    try:
        count = Notification.objects.filter(
            recipient=request.user.profile,
            is_read=False,
        ).count()
    except Exception:
        count = 0
    return {'unread_notification_count': count}


def home_url(request):
    """
    Every authenticated user's own dashboard URL, for the Home control in the
    nav. Exists because templates had no way to ask "where does this user
    belong?" and were hardcoding /dashboard/admin/, which is the wrong
    destination for every role except Admin.

    get_user_dashboard() is the single resolution authority — do not read
    ROLE_DASHBOARD here or branch on a role string. Anonymous requests get None
    so the login page renders without a profile lookup.
    """
    if not request.user.is_authenticated:
        return {'home_url': None}
    return {'home_url': get_user_dashboard(request.user)}


def stock_location_nav(request):
    """Whether to show the Warehouses nav entry, in all three shells.

    The answer comes from permissions.user_can_manage_stock_locations() (R-13) so the
    link and the view can never disagree about who is let in. Visibility only — every
    warehouse view calls the helper itself.
    """
    if not request.user.is_authenticated:
        return {'can_manage_stock_locations': False}
    return {'can_manage_stock_locations': user_can_manage_stock_locations(request.user)}


def vendor_nav(request):
    """Whether to show the Vendors entry in the navbar's Masters menu.

    The answer comes from permissions.user_can_view_vendor_list() (R-13), the same
    helper vendor_list calls, so the link and the view cannot disagree. Visibility only.
    """
    if not request.user.is_authenticated:
        return {'can_view_vendor_list': False}
    return {'can_view_vendor_list': user_can_view_vendor_list(request.user)}


def payment_queue_nav(request):
    """Whether to show the Payments nav entry (O5).

    The answer comes from permissions.user_can_view_payment_queue() (R-13), the same
    helper payment_queue calls, so the link and the view cannot disagree. Visibility only.
    """
    if not request.user.is_authenticated:
        return {'can_view_payment_queue': False}
    return {'can_view_payment_queue': user_can_view_payment_queue(request.user)}


def reports_nav(request):
    """Whether to show the Reports nav entry (RPT-B2a, D6).

    The answer comes from permissions.user_can_view_reports() (R-13), the same helper
    reports_home and report_detail call, so the link and the pages cannot disagree: CEO,
    Admin and System Admin with an active login and profile. Visibility only. No query:
    the helper reads the profile the request already holds.
    """
    if not request.user.is_authenticated:
        return {'can_view_reports': False}
    return {'can_view_reports': user_can_view_reports(request.user)}


def om_nav(request):
    """Whether to show the O&M nav entry (OM-R-B1, T5).

    The answer comes from permissions.user_can_view_om_residential(), the same helper
    om_residential.om_residential_list calls, so the link and the page cannot disagree:
    the O&M head (is_om on a PM or Project Coordinator) and the Admin. Visibility only.
    No query: the helper reads the profile the request already holds.
    """
    if not request.user.is_authenticated:
        return {'can_view_om_residential': False}
    return {'can_view_om_residential': user_can_view_om_residential(request.user)}


def purchases_nav(request):
    """Whether to show the Purchases & payments nav entry (O8a).

    The answer comes from permissions.user_can_view_purchases_workspace() (R-13), the
    same helper purchases_workspace calls, so the link and the view cannot disagree.
    """
    if not request.user.is_authenticated:
        return {'can_view_purchases_workspace': False}
    return {'can_view_purchases_workspace': user_can_view_purchases_workspace(request.user)}


def site_dashboard_nav(request):
    """Whether to show the Site Dashboard nav entry (DASH-B2 E10).

    The answer comes from permissions.user_can_view_site_dashboard(), the same helper
    views_site_dashboard.site_dashboard calls, so the link and the view cannot disagree.
    Visibility only. No query: the helper reads the profile the request already holds.

    TODO: unused by every template since DASH-B4 (R5) removed the nav entry: the Home link
    (home_url, via decorators.get_user_dashboard) now opens the Site Dashboard for the same
    users. Kept because unregistering it means editing settings.TEMPLATES, outside DASH-B4's
    scope; remove it and its settings line in the old-dashboard deletion commit.
    """
    if not request.user.is_authenticated:
        return {'can_view_site_dashboard': False}
    return {'can_view_site_dashboard': user_can_view_site_dashboard(request.user)}


#: Who is SHOWN the Aging button on the approvals list (D-A61). Not who may open the page:
#: that is permissions.APPROVAL_AGING_ROLES, which also holds SCM. SCM still opens the
#: page by its URL; only the button is withheld. Its own set, so neither changes the other.
AGING_LINK_ROLES = frozenset({'CEO', 'Admin', 'System Admin'})


def approvals_nav(request):
    """Whether to show the Approvals nav entry (Approvals S2a), and the Aging button on
    the approvals list (D-A61).

    can_view_approvals comes from permissions.user_can_view_approval_list(), the same
    helper approval_list calls, so the link and the view cannot disagree. Imported here
    rather than in the block above so this session adds one function and edits nothing
    else.

    show_aging_link is visibility only and grants nothing: approval_aging checks
    user_can_view_approval_aging itself, and list.html draws the button only when that
    AND this are true, so the button can never lead to a 403.
    """
    # Lazy import: kept inside the function as S2a wrote it, not for a circular import —
    # the module-level block above already imports from .permissions.
    from .permissions import user_can_view_approval_list
    if not request.user.is_authenticated:
        return {'can_view_approvals': False, 'show_aging_link': False}
    # Shown to CEO, Admin and System Admin, by role. SCM is left out on purpose (D-A61);
    # every other role cannot open the page at all, so has no button to hide.
    profile = getattr(request.user, 'profile', None)
    return {
        'can_view_approvals': user_can_view_approval_list(request.user),
        'show_aging_link': profile is not None and profile.role in AGING_LINK_ROLES,
    }


def typed_date_bounds(request):
    """min/max for every <input type="date"> that stores a typed date.

    The server-side rule is forms.check_typed_date(); these two values let the picker
    say the same thing before the POST. The ceiling moves with the calendar, so it is
    computed per request, not hard-coded in a template.
    """
    return {
        'typed_date_min': TYPED_DATE_FLOOR.isoformat(),
        'typed_date_max': typed_date_ceiling().isoformat(),
    }
