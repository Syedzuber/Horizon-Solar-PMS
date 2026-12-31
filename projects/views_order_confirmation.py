"""
OCF-B1 — the Order Confirmation page of a Residential site, phone first. OCF-B2a adds the
price, the payment terms and M1-M3, and the check page before Confirm.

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

THE MONEY (OCF-B2a). _money() is the only place this view reads any, and it returns None
for whoever user_can_see_order_confirmation_money() refuses (the PM side), so nothing of it
can reach their page.

CHECK AND CONFIRM (M11). "Check and confirm" saves the draft and redirects to ?check=1,
which draws PMS now -> after confirming from the database. That page posts action=confirm
with a fingerprint, the ticks and the reason; order_confirmation.confirm_order_confirmation()
works everything else out again under its locks. One URL for all of it.

THE CUSTOMER'S DETAILS (OCF-B2b). The same press writes them to the project. The check page
lists only the ones that will change. After a Confirm, _remarks() puts "PMS has: …" and
"Mobile changed from …" under their fields, for everyone who may open the page.
"""
from django.contrib import messages
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .decorators import login_required
from .forms_order_confirmation import (
    MoneySection, OrderConfirmationForm, check_rows, detail_rows, posted_money,
    read_only_groups,
)
from .models import OrderConfirmationVersion
from .order_confirmation import (
    FIELD, PIN_ALONE, REASON_LIMIT, CheckOutOfDate, NotReady, OrderConfirmationRefused,
    PageOutOfDate, TicksMissing, ValuesRefused, check_fingerprint, confirm_needs,
    confirm_order_confirmation, detail_plan, details_pms_has, missing_details,
    mobile_change_line, newest_version, nothing_to_confirm, order_confirmation_live, page_token,
    prefill_from_project, rate_is_unchecked, save_order_confirmation_draft, version_values,
)
from .permissions import (
    PROJECT_STATUS_CANCELLED, site_has_active_bd, user_can_confirm_order_confirmation,
    user_can_edit_order_confirmation, user_can_see_order_confirmation_money,
    user_can_view_order_confirmation, user_can_view_project,
)
from .site_bd import display_name
from .site_pm import refuse_site_view_404
from .views import _active_project

TEMPLATE = 'projects/order_confirmation/form.html'
CHECK_TEMPLATE = 'projects/order_confirmation/check.html'

SAVED = 'Draft saved.'
CONFIRMED = 'Confirmed. PMS now holds this price, these amounts and these details.'
ALREADY_CONFIRMED = 'Already confirmed. PMS holds these figures.'


# never_cache: Back must refetch the page, not show an old copy whose save is then refused
# as out of date (GRN-S). The form is autocomplete="off" for the same reason.
@login_required
@never_cache
@require_http_methods(['GET', 'HEAD', 'POST'])
def order_confirmation_form(request, project_id):
    """Read or fill in a Residential site's Order Confirmation. Access: the site's own
    active BD reads, saves the draft and confirms the price and M1-M3 (POST); the PM side,
    active Finance, CEO, Admin and System Admin read, the PM side without the money.
    Everyone else gets 404, as does everyone while the switch is off."""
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
        if request.POST.get('action') == 'confirm':
            # M3: the site's own active BD only; the writer asks again under the lock.
            if not user_can_confirm_order_confirmation(request.user, project):
                return HttpResponseForbidden()
            return _confirm(request, project)
        return _save(request, project)

    if may_edit and (version is None or version.state == OrderConfirmationVersion.DRAFT):
        # Prefilled only until the first save; after that the draft is what counts. The
        # "PMS has" lines stay beside a box for as long as it is empty.
        prefill = prefill_from_project(project)
        values = prefill.values if version is None else version_values(version)
        # "Check and confirm" was pressed and the draft is saved: the check page, or the
        # form saying what the price, terms or amounts still need.
        asked = version is not None and 'check' in request.GET
        money = _money(request, project, version, asked=asked)
        # D6: an address that ends with another PIN than the PIN box cannot be confirmed.
        problem = detail_plan(values, project).problem if asked else ''
        if asked and money.plan.ready and not problem:
            return _check_page(request, project, version, money)
        return _page(request, project, version, money=money,
                     form=OrderConfirmationForm(values=values, notes=prefill.notes, money=money,
                                                errors={'address': problem} if problem else None),
                     refused='money' if asked else '')
    return _page(request, project, version, money=_money(request, project, version))


def _money(request, project, version, **options):
    """The page's MoneySection, or None for a person who may not see money."""
    # M2: the site's own active BD and the contract-value roles. The PM side gets the page
    # without this section, and nothing on it says so.
    if not user_can_see_order_confirmation_money(request.user, project):
        return None
    return MoneySection(project, version, **options)


def _save(request, project):
    """POST by the site's BD. The writer asks who may save again, under the lock."""
    form = OrderConfirmationForm(request.POST, notes=prefill_from_project(project).notes)
    checking = request.POST.get('action') == 'check'

    def drawn_again(refused, saved=None):
        """The page with everything typed still in its boxes."""
        version = newest_version(project)
        money = _money(request, project, version, data=request.POST, saved=saved)
        again = OrderConfirmationForm(request.POST, notes=form.notes, saved=saved, money=money)
        return _page(request, project, version, form=again, refused=refused, money=money)

    try:
        result = save_order_confirmation_draft(
            request.user, project, form.raw(), request.POST.get('page', ''),
            money=posted_money(request.POST))
    except PageOutOfDate as refused:
        # Q8: typed values stay, and the page now carries the saved version's token, so
        # pressing Save again keeps what is typed, knowingly.
        return drawn_again('old_page', saved=refused.version)
    except ValuesRefused:
        return drawn_again('values')
    except OrderConfirmationRefused as refused:
        # The form cannot be edited by this person any more: show the page as it is now.
        messages.error(request, str(refused))
        return redirect('order_confirmation_form', project_id=project.project_id)
    line = SAVED
    if result.cleared:
        # Q5: never drop an answer without saying so.
        labels = ', '.join(FIELD[name].label for name in result.cleared)
        line = f'{SAVED} Cleared, as no longer needed: {labels}.'
    if checking:
        # The check page says the rest; only a dropped answer is worth a line here.
        if result.cleared:
            messages.info(request, line)
        return _to_check(project)
    messages.success(request, line)
    return redirect('order_confirmation_form', project_id=project.project_id)


def _to_check(project):
    return redirect(reverse('order_confirmation_form', args=[project.project_id]) + '?check=1')


def _confirm(request, project):
    """The check page's press by the site's BD. Every figure and every tick that is needed is
    worked out by the writer; the browser sends only the fingerprint, ticks and reason."""
    try:
        result = confirm_order_confirmation(
            request.user, project, request.POST.get('fingerprint', ''),
            ticks=[name for name in request.POST if name.startswith('ok_')],
            reason=request.POST.get('reason', ''))
    except TicksMissing as refused:
        version = newest_version(project)
        money = _money(request, project, version)
        if version is None or money is None or not money.plan.ready:
            return _to_check(project)    # changed in this very moment: start again
        return _check_page(request, project, version, money, errors=refused.errors)
    except (CheckOutOfDate, NotReady) as refused:
        # The check page again, made from what is true now, with no tick kept: the person
        # has not seen these figures yet.
        messages.error(request, str(refused))
        return _to_check(project)
    except OrderConfirmationRefused as refused:
        messages.error(request, str(refused))
        return redirect('order_confirmation_form', project_id=project.project_id)
    messages.success(request, ALREADY_CONFIRMED if result.already else CONFIRMED)
    if result.failed:
        messages.warning(request, f'The status of {", ".join(result.failed)} could not be '
                                  f'updated from its payments. Tell Admin. Everything you '
                                  f'confirmed is saved.')
    return redirect('order_confirmation_form', project_id=project.project_id)


def _check_page(request, project, version, money, errors=None):
    """PMS now -> after confirming, from the saved draft (M11). `errors` is {input name:
    message} after a press with a tick or the reason missing; what was given stays."""
    errors = errors or {}
    details = detail_plan(version_values(version), project)
    needs = [{'name': need.name, 'text': need.text, 'reason': need.reason,
              'detail': need.detail, 'ticked': need.name in request.POST,
              'error': errors.get(need.name, '')}
             for need in confirm_needs(project, version, money.plan)]
    return render(request, CHECK_TEMPLATE, {
        'project': project,
        'rows': check_rows(project, money.plan),
        'details': detail_rows(details, needs),
        'pin_alone': PIN_ALONE if details.pin_alone else '',
        'terms': money.terms_words(),
        'differs': money.plan.differs,
        'needs': needs,
        'reason': request.POST.get('reason', ''),
        'reason_error': errors.get('reason', ''),
        'reason_limit': REASON_LIMIT,
        'refused': bool(errors),
        'rate_unchecked': rate_is_unchecked(project, version),
        'done': nothing_to_confirm(project, version, money.now, money.plan),
        'fingerprint': check_fingerprint(project, version, money.now),
    })


def _remarks(project, version, values):
    """{field: [line, …]} under the fields once a Confirm has written the details (D7, D10).
    One query, and none before the first Confirm. For every reader alike, the PM side
    included: it says nothing about money."""
    if version is None or version.confirmed_save is None:
        return {}
    remarks = {name: [f'PMS has: {words}']
               for name, words in details_pms_has(version, values, project).items()}
    line = mobile_change_line(project)
    if line:
        remarks.setdefault('mobile', []).append(line)
    return remarks


def _page(request, project, version, *, form=None, refused='', money=None):
    """Draw the page: the form when there is one, else the values as plain text. `refused`
    is '' or why the page came back: 'values', 'old_page' or 'money' (not ready to
    confirm). `money` is None for a person who may not see money."""
    values = form.values if form is not None else (
        version_values(version) if version is not None else {})
    show_details = form is not None or version is not None
    remarks = _remarks(project, version, values)
    return render(request, TEMPLATE, {
        'project': project,
        'version': version,
        'saved_by': display_name(version.updated_by) if version is not None else '',
        'form': form,
        'money': money,
        'confirmed_by': (display_name(version.confirmed_by) if money is not None
                         and version is not None and version.confirmed_by_id else ''),
        'groups': form.groups(remarks) if form is not None else (
            read_only_groups(values, remarks) if version is not None else []),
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
