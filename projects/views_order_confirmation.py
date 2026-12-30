"""
OCF-B1 — the Order Confirmation page of a Residential site, phone first.

One URL. The site's own BD gets the form and may save a draft; the PM side, Finance, CEO,
Admin and System Admin get the same page as plain text.

THE GATE, IN THIS ORDER, ON EVERY REQUEST (GET and POST alike)
  a) order_confirmation_live()        -> 404 for everyone while the switch is off (A11)
  b) _active_project                  -> 404 on a deleted or unknown site
  c) user_can_view_project            -> refuse_site_view_404 (handover redirect or 404)
  d) user_can_view_order_confirmation -> 404: another BD, SCM, Design, a Site Engineer and a
                                         QA/QC-only PM can open the site, but are not told
                                         that this page exists; nobody on a Draft, RESCO or
                                         CAPEX site
  e) a Cancelled site with no form    -> 404 (Q2: with one, it stays readable)
  f) POST by a reader                 -> 403

THE SAVE. order_confirmation.save_order_confirmation_draft() makes every decision and is the
only call that writes. A saved form redirects back to this page with one result line. A
refused one draws the page again with everything the BD typed still in its boxes: with a
message beside each wrong value, or, when the form was saved elsewhere after this page was
opened (A9), with "Saved now: …" beside each field that differs.
"""
from django.contrib import messages
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .decorators import login_required
from .forms_order_confirmation import OrderConfirmationForm, read_only_groups
from .models import OrderConfirmationVersion
from .order_confirmation import (
    FIELD, OrderConfirmationRefused, PageOutOfDate, ValuesRefused, missing_details,
    newest_version, order_confirmation_live, page_token, prefill_from_project,
    save_order_confirmation_draft, version_values,
)
from .permissions import (
    PROJECT_STATUS_CANCELLED, site_has_active_bd, user_can_edit_order_confirmation,
    user_can_view_order_confirmation, user_can_view_project,
)
from .site_bd import display_name
from .site_pm import refuse_site_view_404
from .views import _active_project

TEMPLATE = 'projects/order_confirmation/form.html'

SAVED = 'Draft saved.'


# never_cache: Back must refetch the page, not show an old copy whose save is then refused
# as out of date (GRN-S). The form is autocomplete="off" for the same reason.
@login_required
@never_cache
@require_http_methods(['GET', 'HEAD', 'POST'])
def order_confirmation_form(request, project_id):
    """Read or fill in a Residential site's Order Confirmation. Access: the site's own
    active BD reads and saves the draft (POST); the PM side, active Finance, CEO, Admin and
    System Admin read. Everyone else gets 404, as does everyone while the switch is off."""
    if not order_confirmation_live():
        raise Http404
    project = _active_project(project_id, select_related=('bd__user', 'assigned_pm'))
    # Someone who cannot see the site gets the site pages' own answer.
    if not user_can_view_project(request.user, project):
        return refuse_site_view_404(request, project)
    # A1, A2: another BD can open the site page but gets nothing here, not even a refusal
    # that says the form exists.
    if not user_can_view_order_confirmation(request.user, project):
        raise Http404
    version = newest_version(project)
    # Q2: a Cancelled site shows a form it already has and never starts one.
    if version is None and project.status == PROJECT_STATUS_CANCELLED:
        raise Http404

    # A1: the site's own active BD, on a site that is not Cancelled.
    may_edit = user_can_edit_order_confirmation(request.user, project)
    if request.method == 'POST':
        # Readers read: the PM side, Finance, CEO and the administrators never save, and
        # nobody does on a Cancelled site.
        if not may_edit:
            return HttpResponseForbidden()
        return _save(request, project)

    if may_edit and (version is None or version.state == OrderConfirmationVersion.DRAFT):
        # Prefilled only until the first save; after that the draft is what counts. The
        # "PMS has" lines stay beside a box for as long as it is empty.
        prefill = prefill_from_project(project)
        values = prefill.values if version is None else version_values(version)
        return _page(request, project, version,
                     form=OrderConfirmationForm(values=values, notes=prefill.notes))
    return _page(request, project, version)


def _save(request, project):
    """POST by the site's BD. The writer asks who may save again, under the lock."""
    form = OrderConfirmationForm(request.POST, notes=prefill_from_project(project).notes)
    try:
        result = save_order_confirmation_draft(
            request.user, project, form.raw(), request.POST.get('page', ''))
    except PageOutOfDate as refused:
        # Q8: typed values stay, and the page now carries the saved version's token, so
        # pressing Save again keeps what is typed, knowingly.
        if refused.version is not None:
            form = OrderConfirmationForm(request.POST, notes=form.notes, saved=refused.version)
        return _page(request, project, newest_version(project), form=form, refused='old_page')
    except ValuesRefused:
        return _page(request, project, newest_version(project), form=form, refused='values')
    except OrderConfirmationRefused as refused:
        # The form cannot be edited by this person any more: show the page as it is now.
        messages.error(request, str(refused))
        return redirect('order_confirmation_form', project_id=project.project_id)
    line = SAVED
    if result.cleared:
        # Q5: never drop an answer without saying so.
        labels = ', '.join(FIELD[name].label for name in result.cleared)
        line = f'{SAVED} Cleared, as no longer needed: {labels}.'
    messages.success(request, line)
    return redirect('order_confirmation_form', project_id=project.project_id)


def _page(request, project, version, *, form=None, refused=''):
    """Draw the page: the form when there is one, else the values as plain text. `refused`
    is '' or why a save was refused: 'values' or 'old_page'."""
    values = form.values if form is not None else (
        version_values(version) if version is not None else {})
    show_details = form is not None or version is not None
    return render(request, TEMPLATE, {
        'project': project,
        'version': version,
        'saved_by': display_name(version.updated_by) if version is not None else '',
        'form': form,
        'groups': form.groups() if form is not None else (
            read_only_groups(values) if version is not None else []),
        'token': page_token(version),
        'refused': refused,
        'missing': missing_details(values, form.errors if form is not None else ())
                   if show_details else [],
        # A3. Not on a Cancelled site: no BD can be set there.
        'no_bd': (project.status != PROJECT_STATUS_CANCELLED
                  and not site_has_active_bd(project)),
        'cancelled': project.status == PROJECT_STATUS_CANCELLED,
        'today': timezone.localdate(),
    })
