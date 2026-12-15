import logging
from django.shortcuts import redirect

# Top-level import is safe: projects.decorators imports only Django and permissions.py
# (whose only top-level import is Q), and middleware is loaded after the app registry.
from projects.decorators import get_user_dashboard

logger = logging.getLogger(__name__)

# Where /admin/ sends a non-Admin role. A None entry means "ask get_user_dashboard":
# that role's landing is decided there alone, so this table cannot drift from it.
ROLE_DASHBOARD = {
    'Admin':         '/dashboard/admin/',
    'PM':            '/dashboard/pm/',
    'Site Engineer': '/dashboard/site-engineer/',
    'Design':        '/dashboard/design/',
    # FIN-D-B5: was '/dashboard/finance/', the retired URL, which only 302s on to /finance/
    # (and serves the old page with the switch off). FIN-D D1: get_user_dashboard decides.
    'Finance':       None,
    'SCM':           '/dashboard/scm/',
    'CEO':           '/dashboard/ceo/',
}


class AdminAccessMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith('/admin/') and request.user.is_authenticated:
            try:
                role = request.user.profile.role
            except Exception:
                logger.warning("No UserProfile for %s in AdminAccessMiddleware", request.user.username)
                role = 'Admin'

            # Only Admin may use Django admin: it edits tables directly, outside the app's
            # own screens and their permission rules. Every other role is sent to a dashboard.
            if role != 'Admin':
                target = ROLE_DASHBOARD.get(role, '/dashboard/admin/')
                # None (Finance, FIN-D-B5): one hop straight to the landing page.
                return redirect(target if target is not None else get_user_dashboard(request.user))

        return self.get_response(request)
