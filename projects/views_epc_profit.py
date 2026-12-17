"""
FIN-P-B2 — the EPC costs screen (/finance/epc/): Finance fills in each Residential
customer's advance month, sold size, order amount and direct cost; the Finance Head
confirms them, one or many at a time, and can undo with a note.

ACCESS (F11, F12): active Finance users only — the Finance Head is one
(permissions.user_can_enter_epc_profit). CEO, Admin, System Admin, PM, BD, SCM and every
other role get the 403 page, on every URL, GET and POST. Confirm and undo are the Finance
Head's (permissions.user_can_confirm_epc_profit); another Finance user who posts to them by
hand gets the 403 page too, and the writer would refuse them anyway.

THIS MODULE HOLDS NO RULES. Every write goes through projects/epc_profit.py, which checks
permission, input, the version (G9) and the month limit (G12) under the row lock, and
writes the history. What a tab holds, what is missing, profit and its warnings, the order
and the search are epc_profit's reads too. This module turns them into text and HTML.
Nothing here writes ActivityLog or StatusTransition (F12).

FLOW: every write is a POST with CSRF. A write that succeeds redirects back to the same tab
and search (no money in any URL) with a message: on the row if it is still on the tab,
else above the row that followed it, else at the top (B2 ruling 5). A write the writer
refuses re-draws the page from the POST instead (B2 ruling 6), so what was typed stays in
the open row with the reason beside it.
"""
import datetime
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.messages.storage.base import Message
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe

from . import epc_profit
from . import epc_profit_excel
from . import epc_profit_upload as upload
from .decorators import _forbidden, login_required
from .epc_profit import (
    CANCELLED_ONLY, FIGURE_LABELS, MARGIN_CHECK_ABOVE, NEW_VERSION, TAB_ALL, TAB_CONFIRMED,
    TAB_FILL, TAB_LABELS, TAB_LEFT, TAB_READY, VIA_EXCEL_UPLOAD, EpcProfitRefused,
)
from .models import EpcProfitHistory, Project
from .money_format import format_rupees
from .permissions import (
    user_can_confirm_epc_profit, user_can_enter_epc_profit, user_can_view_epc_profit,
    user_can_view_finance_head_page,
)

#: The tabs in the order the screen shows them (G2).
TABS = (TAB_FILL, TAB_READY, TAB_CONFIRMED, TAB_LEFT, TAB_ALL)

#: extra_tags marking this screen's messages: 'epc row:<key> next:<key>' for a row's
#: message, 'epc-result' for one line of a bulk confirm's result.
ROW_TAG, RESULT_TAG = 'epc', 'epc-result'

SEARCH_MAX = 100
NOTE_MAX = 2000
_KEY_RE = re.compile(r'^[pr]\d{1,10}$')

SOURCE_WORDS = {
    'pms': 'PMS figure', 'typed': 'typed', 'uploaded': 'uploaded', 'calculated': 'calculated',
}


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def money(value):
    """'₹1,89,819', '₹2,80,000.96' (paise only when there are some, B2 ruling 10), a
    true minus sign for a loss; None stays None."""
    if value is None:
        return None
    value = Decimal(value)
    if value < 0:
        return '−' + format_rupees(-value)
    return format_rupees(value)


def plain_number(value):
    """A Decimal as a form field shows it: '180000', '280000.96', '3', '6.5'."""
    if value is None:
        return ''
    text = format(Decimal(value).normalize(), 'f')
    return text


def month_text(value):
    return value.strftime('%b %Y') if value else None


def kw_text(value):
    return f'{plain_number(value)} kW' if value is not None else None


def percent(value):
    """'19.92%', '−3.71%' (two places, B2 ruling 10)."""
    text = f'{abs(value):.2f}%'
    return ('−' + text) if value < 0 else text


FIGURE_TEXT = {
    'advance_month': month_text,
    'sold_size_kw': kw_text,
    'order_amount': money,
    'direct_cost': money,
}


def _input_value(name, value):
    if value is None:
        return ''
    if name == 'advance_month':
        return value.strftime('%Y-%m')
    return plain_number(value)


def _person(profile):
    if profile is None:
        return 'someone'
    return profile.user.get_full_name() or profile.user.username


# ---------------------------------------------------------------------------
# Parameters and return addresses
# ---------------------------------------------------------------------------

def _params(data):
    """(tab, q) from a GET or POST: an unknown tab is To fill; the search is trimmed."""
    tab = data.get('tab', TAB_FILL)
    if tab not in TABS:
        tab = TAB_FILL
    q = (data.get('q') or '').strip()[:SEARCH_MAX]
    return tab, q


def page_url(tab, q='', fragment=''):
    """The screen's address for a tab and search. Never carries a figure (G1: no money in
    URLs)."""
    query = {'tab': tab}
    if q:
        query['q'] = q
    url = f'{reverse("finance_epc")}?{urlencode(query)}'
    return url + (f'#{fragment}' if fragment else '')


def _clean_key(text):
    text = (text or '').strip()
    return text if _KEY_RE.match(text) else ''


def _row_message(request, level, text, key, next_key):
    """Queue a row's message (B2 ruling 5): shown on the row `key` if it is still on the
    tab, else above `next_key` (the row that followed it when the form was drawn), else at
    the top of the page."""
    messages.add_message(request, level, text,
                         extra_tags=f'{ROW_TAG} row:{key} next:{next_key or "-"}')


def _split_messages(request, keys_on_page):
    """The request's messages split into (on a row {key: [m]}, before a row {key: [m]},
    bulk-confirm results [m], top of page [m]). READING CONSUMES THEM, as base.html's own
    loop does; the page template overrides {% block messages %} so none shows twice
    (the head_sites.html precedent, design_views._split_site_messages)."""
    on_row, before, results, top = {}, {}, [], []
    for message in messages.get_messages(request):
        tags = (message.extra_tags or '').split()
        if RESULT_TAG in tags:
            results.append(message)
            continue
        if ROW_TAG in tags:
            row = next((t[4:] for t in tags if t.startswith('row:')), '')
            nxt = next((t[5:] for t in tags if t.startswith('next:')), '')
            if row in keys_on_page:
                on_row.setdefault(row, []).append(message)
                continue
            if nxt in keys_on_page:
                before.setdefault(nxt, []).append(message)
                continue
        top.append(message)
    return on_row, before, results, top


# ---------------------------------------------------------------------------
# Rows for the template
# ---------------------------------------------------------------------------

def _marks(row):
    """The small labels after a customer's name (G11, B2 rulings 2 and 3, F13; CX-B3 P5:
    "Completed", which starts costs needed, replaces "Handed over")."""
    marks = []
    if row.costs_needed:
        marks.append({'text': 'Completed · costs needed', 'tone': 'warn', 'key': 'costs'})
    if row.is_draft:
        marks.append({'text': 'Draft', 'tone': 'mut', 'key': 'draft'})
    if row.is_cancelled:
        marks.append({'text': 'Cancelled', 'tone': 'mut', 'key': 'cancelled'})
    if row.site_deleted:
        marks.append({'text': 'Site deleted', 'tone': 'crit', 'key': 'deleted'})
    if row.site_out_of_scope:
        marks.append({'text': 'No longer a live Residential site', 'tone': 'crit',
                      'key': 'out-of-scope'})
    if row.project is None:
        marks.append({'text': 'Added by hand', 'tone': 'info', 'key': 'hand'})
    if row.pms_changes:
        marks.append({'text': 'PMS changed since confirmation', 'tone': 'crit',
                      'key': 'pms-changed'})
    if row.tab == TAB_LEFT:
        marks.append({'text': 'Left out', 'tone': 'mut', 'key': 'left'})
    return marks


def _hint(row, name):
    """The line under a form field: where the shown value came from."""
    value, from_pms = row.figures[name]
    record = row.record
    if record is not None and getattr(record, name) is not None:
        prefix = epc_profit.FIGURE_PREFIX[name]
        return f'saved · {SOURCE_WORDS.get(getattr(record, prefix + "_source"), "saved")}'
    if from_pms:
        if name == 'sold_size_kw' and row.pms is not None:
            return f'from PMS (DC {plain_number(row.pms.dc_capacity_kw)} kW)'
        if name == 'order_amount':
            return 'from PMS (contract value)'
        if name == 'advance_month':
            return 'from PMS (first confirmed advance)'
        return 'from PMS'
    if name == 'advance_month' and row.project is not None:
        return 'PMS has no confirmed advance for this site'
    if name == 'sold_size_kw' and row.pms is not None and row.pms.dc_capacity_kw is not None:
        return (f'PMS has DC {plain_number(row.pms.dc_capacity_kw)} kW, not a whole size, '
                f'so nothing is pre-filled')
    if name == 'direct_cost':
        return 'Finance enters this'
    return ''


def _display(row, *, next_key, can_confirm, tickable, bound):
    """One row as the template draws it. `bound` is the refused POST for this row, if any:
    its values replace the shown ones and its reason is shown (B2 ruling 6)."""
    record = row.record
    confirmed = row.tab == TAB_CONFIRMED or (record is not None
                                             and record.status == record.CONFIRMED)
    figures = {}
    for name in epc_profit.FIGURES:
        value, from_pms = row.figures[name]
        figures[name] = {'text': FIGURE_TEXT[name](value), 'from_pms': from_pms,
                         'input': _input_value(name, value), 'hint': _hint(row, name)}
    profit = row.profit
    form = {name: figures[name]['input'] for name in epc_profit.FIGURES}
    form['customer_name'] = row.name
    form['complete'] = bool(record is not None and record.direct_cost_complete)
    sub, note, error = '', '', ''
    if bound is not None:
        data = bound['data']
        error = bound['error']
        if bound['action'] == 'save':
            for name in list(epc_profit.FIGURES) + ['customer_name']:
                form[name] = data.get(name, '')
            form['complete'] = 'complete' in data
        else:
            sub, note = bound['action'], data.get('note', '')
    changes = []
    for field_name, then, now in row.pms_changes:
        text = month_text if field_name == 'advance_month' else money
        changes.append(f'PMS {FIGURE_LABELS[field_name]} was {text(then) or "blank"} at '
                       f'confirmation, now {text(now) or "blank"}')
    return {
        'key': row.key,
        'next_key': next_key,
        'name': row.name,
        'code': row.project.project_id if row.project is not None else '',
        'city': row.project.city if row.project is not None else '',
        'marks': _marks(row),
        'costs_needed': row.costs_needed,
        'tab': row.tab,
        'figures': figures,
        'missing': ', '.join(row.missing),
        'profit': ({'amount': money(profit.amount), 'margin': percent(profit.margin),
                    'check': profit.check, 'loss': profit.amount < 0}
                   if profit is not None else None),
        'record_pk': record.pk if record is not None else '',
        'project_pk': row.project.pk if (row.project is not None and record is None) else '',
        'version': row.version,
        'confirmed': confirmed,
        'confirmed_by': _person(record.confirmed_by) if confirmed else '',
        'confirmed_at': timezone.localtime(record.confirmed_at) if confirmed else None,
        'pms_changes': changes,
        'left_out': row.tab == TAB_LEFT,
        'left_out_note': record.left_out_note if record is not None else '',
        'form': form,
        'history_href': (reverse('finance_epc_history', args=[record.pk])
                         if record is not None else ''),
        # What the row offers. The writer refuses anything else whoever asks; these only
        # keep buttons that would be refused off the page.
        'can_edit': not confirmed,
        'can_leave': not confirmed and row.tab != TAB_LEFT,
        'can_back': row.tab == TAB_LEFT,
        'can_undo': confirmed and can_confirm,
        'tickable': tickable,
        'open': bound is not None,
        'sub': sub,
        'note': note,
        'error': error,
    }


def _page(request, tab, q, bound=None):
    """Draw the screen: GET, and every refused POST (with `bound`, the refused form)."""
    can_confirm = user_can_confirm_epc_profit(request.user)
    rows = [r for r in epc_profit.entry_rows() if r.matches(q)]
    counts = epc_profit.tab_counts(rows)
    shown = epc_profit.rows_in_tab(rows, tab)
    keys = [r.key for r in shown]
    on_row, before, results, top = _split_messages(request, set(keys))
    bound_key = bound['key'] if bound is not None else None
    if bound is not None and bound_key not in keys:
        # The refused row is not on this tab (it moved since): its reason goes on top.
        top.append(Message(messages.ERROR, bound['error']))
    display = []
    anchored = False
    for i, row in enumerate(shown):
        item = _display(row, next_key=keys[i + 1] if i + 1 < len(keys) else '',
                        can_confirm=can_confirm,
                        # G8: only the Finance Head ticks, and only on Ready to confirm.
                        tickable=can_confirm and tab == TAB_READY and row.tab == TAB_READY,
                        bound=bound if row.key == bound_key else None)
        item['notes'] = on_row.get(row.key, [])
        item['notes_before'] = before.get(row.key, [])
        # The redirect's #epc-msg lands on the first message placed by a row.
        item['anchor'] = bool(item['notes_before'] or item['notes'] or item['error']) \
            and not anchored
        anchored = anchored or item['anchor']
        display.append(item)
    confirmed_n = sum(1 for m in results if m.level_tag == 'success')
    return render(request, 'projects/epc_costs.html', {
        'tab': tab,
        'q': q,
        'tabs': [{'key': t, 'label': TAB_LABELS[t], 'count': counts[t],
                  'href': page_url(t, q), 'active': t == tab} for t in TABS],
        'rows': display,
        'can_confirm': can_confirm,
        'bulk': can_confirm and tab == TAB_READY and bool(display),
        'results': results,
        'results_confirmed': confirmed_n,
        'page_messages': top,
        'clear_href': page_url(tab),
        'empty_text': _empty_text(tab, q),
        # H11: the report link, only for someone the report admits. On this screen that is
        # the Finance Head alone (plain Finance gets the report's 403, F11). No query: the
        # profile is already loaded by the screen's own check.
        'can_view_report': user_can_view_epc_profit(request.user),
    })


def _empty_text(tab, q):
    if q:
        return f'No customer on this tab matches “{q}”.'
    return {
        TAB_FILL: 'Nothing to fill: every customer is ready, confirmed or left out.',
        TAB_READY: 'Nothing is ready to confirm yet.',
        TAB_CONFIRMED: 'Nothing is confirmed yet.',
        TAB_LEFT: 'No customer is left out.',
        TAB_ALL: 'No Residential customer yet.',
    }[tab]


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

@login_required
@never_cache
@require_safe
def epc_costs(request):
    """
    The EPC costs screen (G1): tabs To fill, Ready to confirm, Confirmed, Left out and All,
    with counts and a search; every live Residential site is listed whether or not
    anything was saved for it (F16). Opening it writes nothing.
    Access: active Finance users (permissions.user_can_enter_epc_profit); everyone else
    gets the 403 page. GET only; the writes are the POST views below.
    """
    # F11: the screen is Finance's; CEO and Admin read the report (B3), not this screen,
    # and every other role is refused with the same 403 every wrong-role page gives.
    if not user_can_enter_epc_profit(request.user):
        return _forbidden(request)
    tab, q = _params(request.GET)
    return _page(request, tab, q)


def _target(data):
    """(project, record, key) named by a row form: `record` (a record pk) or `project` (a
    site pk, for a site with nothing saved when the form was drawn). 404 when neither
    exists. The site is read whatever its state: the writer decides whether it may have a
    record."""
    record_pk = (data.get('record') or '').strip()
    project_pk = (data.get('project') or '').strip()
    if record_pk.isdigit():
        record = epc_profit.record_for_screen(int(record_pk))
        if record is None:
            raise Http404
        key = f'p{record.project_id}' if record.project_id else f'r{record.pk}'
        return None, record, key
    if project_pk.isdigit():
        # Any site by pk: scope is the writer's call (in_scope), checked under its lock.
        project = Project.objects.filter(pk=int(project_pk)).first()
        if project is None:
            raise Http404
        return project, None, f'p{project.pk}'
    raise Http404


def _moved(record, tab):
    """' It moved to Ready to confirm.' when the write took the row off the tab it was on."""
    if tab == TAB_ALL:
        return ''
    now = epc_profit.tab_of(record, record.project)
    if now == tab or now == CANCELLED_ONLY:
        return ''
    return f' It moved to {TAB_LABELS[now]}.'


def _list(labels):
    labels = list(labels)
    if len(labels) <= 1:
        return ''.join(labels)
    return ', '.join(labels[:-1]) + ' and ' + labels[-1]


@login_required
@require_POST
def epc_costs_save(request):
    """
    Save one row's form (G5, G6): customer name, month, size, order amount, direct cost and
    "All costs are in". The first save for a site creates its record (F16); pre-filled
    values are saved too, keeping "PMS" as their source; a field emptied of a saved figure
    clears it (B2 ruling 8). Refused when the row changed since the form was drawn (G9).
    Access: active Finance users (user_can_enter_epc_profit); everyone else gets the 403
    page. The writer checks again under the row lock.
    """
    # F11 / F17: Finance enters every figure; BD's order-amount path is not this screen.
    if not user_can_enter_epc_profit(request.user):
        return _forbidden(request)
    tab, q = _params(request.POST)
    project, record, key = _target(request.POST)
    next_key = _clean_key(request.POST.get('next'))
    # What the record holds now decides which emptied fields are clears (ruling 8); if it
    # changed since the form was drawn, the version check refuses the save anyway.
    held = record if record is not None else epc_profit.record_for_site(project.pk)
    values, clear = epc_profit.form_figures(held, request.POST)
    version = request.POST.get('version', '')
    try:
        saved = epc_profit.save_figures(
            request.user, project=project, record=record, values=values, clear=clear,
            # B2 ruling 9: the tick is taken as submitted; the browser unticks it when the
            # cost is edited, so a new cost is complete only if ticked again.
            complete='complete' in request.POST,
            customer_name=request.POST.get('customer_name', ''),
            expected_version=version)
    except EpcProfitRefused as exc:
        return _page(request, tab, q, bound={'key': key, 'action': 'save',
                                             'data': request.POST, 'error': str(exc)})
    if epc_profit.record_version(saved) == version:
        _row_message(request, messages.INFO, f'Nothing changed for {saved.customer_name}.',
                     key, next_key)
    else:
        text = f'Saved {saved.customer_name}.'
        if clear:
            text += f' Cleared the {_list(FIGURE_LABELS[n] for n in clear)}.'
        _row_message(request, messages.SUCCESS, text + _moved(saved, tab), key, next_key)
    return redirect(page_url(tab, q, 'epc-msg'))


@login_required
@require_POST
def epc_costs_confirm(request):
    """
    Confirm the ticked rows of Ready to confirm together (G8). Each row carries the version
    it was drawn with (G9); each is confirmed or refused on its own, and the result lists
    every row with the reason for each refusal.
    Access: the Finance Head only (user_can_confirm_epc_profit); other Finance users and
    everyone else get the 403 page.
    """
    # F11: only Finance reaches this screen at all.
    if not user_can_enter_epc_profit(request.user):
        return _forbidden(request)
    # F4: confirming is the Finance Head's alone; a hand-made POST from another Finance
    # user is refused here, and by the writer again.
    if not user_can_confirm_epc_profit(request.user):
        return _forbidden(request)
    tab, q = _params(request.POST)
    pks = []
    for text in request.POST.getlist('rows'):
        if text.isdigit() and int(text) not in pks:
            pks.append(int(text))
    if not pks:
        messages.warning(request, 'Tick at least one customer to confirm.')
        return redirect(page_url(tab, q))
    for pk in pks:
        record = epc_profit.record_for_screen(pk)
        if record is None:
            messages.error(request, 'A ticked customer no longer exists.', extra_tags=RESULT_TAG)
            continue
        label = record.customer_name + (f' ({record.project.project_id})'
                                        if record.project_id else '')
        try:
            epc_profit.confirm(request.user, record,
                               expected_version=request.POST.get(f'v{pk}', ''))
        except EpcProfitRefused as exc:
            messages.error(request, f'{label}: {exc}', extra_tags=RESULT_TAG)
        else:
            messages.success(request, label, extra_tags=RESULT_TAG)
    return redirect(page_url(tab, q, 'epc-result'))


def _note_action(request, action, write, done_text):
    """The shared body of undo, leave out and bring back: one row, a note, the version."""
    tab, q = _params(request.POST)
    project, record, key = _target(request.POST)
    next_key = _clean_key(request.POST.get('next'))
    note = (request.POST.get('note') or '')[:NOTE_MAX]
    version = request.POST.get('version', '')
    try:
        saved = write(project, record, note, version)
    except EpcProfitRefused as exc:
        return _page(request, tab, q, bound={'key': key, 'action': action,
                                             'data': request.POST, 'error': str(exc)})
    _row_message(request, messages.SUCCESS, done_text(saved) + _moved(saved, tab),
                 key, next_key)
    return redirect(page_url(tab, q, 'epc-msg'))


@login_required
@require_POST
def epc_costs_undo(request):
    """
    Undo a confirmation, with a note (F6); the row returns to Ready to confirm or To fill.
    Refused when the row changed since the form was drawn (G9).
    Access: the Finance Head only (user_can_confirm_epc_profit); other Finance users and
    everyone else get the 403 page.
    """
    # F11: only Finance reaches this screen at all.
    if not user_can_enter_epc_profit(request.user):
        return _forbidden(request)
    # F6 / follow-up 1: undo unlocks figures, so it is the confirmer's — the Finance Head.
    if not user_can_confirm_epc_profit(request.user):
        return _forbidden(request)

    def write(project, record, note, version):
        if record is None:
            raise EpcProfitRefused('This row is not confirmed.')
        return epc_profit.undo_confirm(request.user, record, note, expected_version=version)

    return _note_action(request, 'undo', write,
                        lambda r: f'Confirmation undone for {r.customer_name}.')


@login_required
@require_POST
def epc_costs_leave_out(request):
    """
    Leave a customer out of the report, with a note (F8); a site with nothing saved gets
    its record in the same step (B2 ruling 1). Refused when the row changed since the form
    was drawn (G9).
    Access: active Finance users (user_can_enter_epc_profit); everyone else gets the 403
    page.
    """
    # F8 / F11: what the report includes is Finance's call.
    if not user_can_enter_epc_profit(request.user):
        return _forbidden(request)

    def write(project, record, note, version):
        if record is not None:
            return epc_profit.leave_out(request.user, record, note, expected_version=version)
        return epc_profit.leave_out_site(request.user, project, note, expected_version=version)

    return _note_action(request, 'leave', write,
                        lambda r: f'Left {r.customer_name} out of the report.')


@login_required
@require_POST
def epc_costs_bring_back(request):
    """
    Bring a left-out customer back into the report, with a note (F8). Refused when the row
    changed since the form was drawn (G9).
    Access: active Finance users (user_can_enter_epc_profit); everyone else gets the 403
    page.
    """
    # F8 / F11: the reverse of leaving out, the same people.
    if not user_can_enter_epc_profit(request.user):
        return _forbidden(request)

    def write(project, record, note, version):
        if record is None:
            raise EpcProfitRefused('This customer is not left out.')
        return epc_profit.bring_back(request.user, record, note, expected_version=version)

    return _note_action(request, 'back', write,
                        lambda r: f'Brought {r.customer_name} back into the report.')


# ---------------------------------------------------------------------------
# History (G10)
# ---------------------------------------------------------------------------

def _value(field_name, text):
    """A history value (stored as text) in plain words."""
    if text == '':
        return 'blank'
    try:
        if field_name == 'advance_month':
            return datetime.date.fromisoformat(text).strftime('%b %Y')
        if field_name == 'sold_size_kw':
            return kw_text(Decimal(text))
        if field_name in ('order_amount', 'direct_cost'):
            return money(Decimal(text))
    except (ValueError, InvalidOperation):
        pass
    return text


_SNAPSHOT_RE = re.compile(r'PMS order amount (\S+); PMS advance month (\S+)')
_CONFIRMER_RE = re.compile(r'^confirmed by (.*) \((.*)\) at (\S+);')


def _snapshot(text):
    """'PMS order amount 180000.00; PMS advance month 2026-05-01' in plain words."""
    match = _SNAPSHOT_RE.search(text or '')
    if not match:
        return ''
    amount, month = match.groups()
    amount = 'blank' if amount == 'none' else _value('order_amount', amount)
    month = 'blank' if month == 'none' else _value('advance_month', month)
    return f'PMS then held order amount {amount} and advance month {month}.'


#: FIN-P-B2b J13: the history actions a save writes, the only ones that carry the upload's
#: marker in their note (never a person's note).
_SAVE_ACTIONS = (EpcProfitHistory.CREATED, EpcProfitHistory.SET, EpcProfitHistory.CLEARED)


def from_upload(h):
    """True when the Excel upload wrote this history row (J13, answer 6)."""
    return h.action in _SAVE_ACTIONS and h.note == VIA_EXCEL_UPLOAD


def history_line(h):
    """One EpcProfitHistory row as a sentence (G10); an upload's rows say "from Excel
    upload" (J13)."""
    label = FIGURE_LABELS.get(h.field, h.field.replace('_', ' '))
    via = from_upload(h)
    upload_tail = ' (from Excel upload)' if via else ''
    if h.action == EpcProfitHistory.CREATED:
        return f'Started the record for {h.new_value}{upload_tail}.'
    if h.action == EpcProfitHistory.ADDED_BY_HAND:
        return f'Added {h.new_value} by hand.'
    if h.action == EpcProfitHistory.SET:
        if h.field == 'direct_cost_complete':
            return ((f'Ticked “All costs are in”{upload_tail}.' if h.new_value == 'yes'
                     else f'Unticked “All costs are in”{upload_tail}.'))
        if h.field == 'customer_name':
            return f'Renamed the customer from “{h.old_value}” to “{h.new_value}”.'
        source = SOURCE_WORDS.get(h.source)
        if via:
            # "uploaded" and "from Excel upload" say the same thing; a figure equal to the
            # PMS pre-fill keeps saying it is the PMS figure (F2).
            tail = (' (from Excel upload)' if h.source == 'uploaded'
                    else f' ({source}, from Excel upload)' if source else upload_tail)
        else:
            tail = f' ({source})' if source else ''
        if h.old_value == '':
            return f'Set the {label} to {_value(h.field, h.new_value)}{tail}.'
        return (f'Changed the {label} from {_value(h.field, h.old_value)} to '
                f'{_value(h.field, h.new_value)}{tail}.')
    if h.action == EpcProfitHistory.CLEARED:
        return f'Cleared the {label} (it was {_value(h.field, h.old_value)}){upload_tail}.'
    if h.action == EpcProfitHistory.CONFIRMED:
        return ' '.join(filter(None, ['Confirmed the figures.', _snapshot(h.new_value)]))
    if h.action == EpcProfitHistory.UNDONE:
        match = _CONFIRMER_RE.match(h.old_value or '')
        if match:
            who, _role, at = match.groups()
            try:
                when = timezone.localtime(datetime.datetime.fromisoformat(at))
                at = f'{when.day} {when:%b %Y, %H:%M}'
            except ValueError:
                pass
            return f'Undid the confirmation {who} made on {at}.'
        return 'Undid the confirmation.'
    if h.action == EpcProfitHistory.LEFT_OUT:
        return 'Left out of the report.'
    if h.action == EpcProfitHistory.BROUGHT_BACK:
        if h.old_value:
            return f'Brought back into the report (it had been left out because: {h.old_value}).'
        return 'Brought back into the report.'
    if h.action == EpcProfitHistory.LINKED:
        return f'Linked to site {h.new_value}.'
    return h.get_action_display()


@login_required
@never_cache
@require_safe
def epc_costs_history(request, pk):
    """
    One customer's history on its own page, newest first, in plain words (G10).
    Access: active Finance users (user_can_enter_epc_profit); everyone else gets the 403
    page. GET only.
    """
    # F11: the history shows costs and who entered them; Finance only, as the screen.
    if not user_can_enter_epc_profit(request.user):
        return _forbidden(request)
    record = epc_profit.record_for_screen(pk)
    if record is None:
        raise Http404
    tab, q = _params(request.GET)
    # J13: the upload's marker is shown in the sentence, not as a person's note.
    lines = [{'at': timezone.localtime(h.at), 'who': _person(h.by), 'role': h.by_role,
              'text': history_line(h), 'note': '' if from_upload(h) else h.note}
             for h in epc_profit.history_for(record)]
    return render(request, 'projects/epc_costs_history.html', {
        'record': record,
        'code': record.project.project_id if record.project_id else '',
        'lines': lines,
        'back_href': page_url(tab, q),
    })


# ---------------------------------------------------------------------------
# FIN-P-B3 — the EPC revenue and expenses report and its Excel download
# ---------------------------------------------------------------------------
#
# Every figure comes from epc_profit.profit_report(); this part only turns them into
# text. The Excel (epc_profit_excel) reads the same result, so the two cannot disagree.

def bracket_money(value):
    """'₹5,336'; a loss in brackets, '(₹6,500)' (H6: never by colour alone)."""
    value = Decimal(value)
    return f'({format_rupees(-value)})' if value < 0 else format_rupees(value)


def bracket_percent(value):
    """'2.96%'; a loss in brackets, '(3.71%)' (H6)."""
    return f'({abs(value):.2f}%)' if value < 0 else f'{value:.2f}%'


def report_month(value):
    """'May-26', as Finance's sheet shows it (B3 answer 9)."""
    return value.strftime('%b-%y')


def _plural(n, one, many):
    return f'{n} {one if n == 1 else many}'


def readiness_line(report):
    """H4, word for word: who is not in the report yet, as of now, for every year."""
    # CX-B3 P5: "completed" replaces H4's "handed over", the one word that changed.
    return (f'{report.to_fill} to fill ({report.to_fill_costs_needed} completed, costs '
            f'needed) · {report.waiting} waiting for the Finance Head · '
            f'{report.left_out} left out')


def not_shown_line(report):
    """H5: confirmed customers of this period left out of the report, and why; '' if none."""
    if not report.not_shown:
        return ''
    parts = []
    if report.not_shown_cancelled:
        parts.append(f'{report.not_shown_cancelled} Cancelled')
    if report.not_shown_out_of_scope:
        parts.append(f'{report.not_shown_out_of_scope} test or not Residential')
    return (f'{_plural(report.not_shown, "confirmed customer", "confirmed customers")} '
            f'not shown: {", ".join(parts)}')


def _change_text(changes):
    """H6's detail: 'order amount ₹1,80,000 → ₹1,90,000'."""
    out = []
    for field_name, then, now in changes:
        fmt = FIGURE_TEXT[field_name]
        out.append(f'{FIGURE_LABELS[field_name]} {fmt(then) or "none"} → {fmt(now) or "none"}')
    return '; '.join(out)


def _report_line(line):
    return {
        'serial': line.serial,
        'name': line.name,
        'month': report_month(line.month),
        'size': kw_text(line.size),
        'order_amount': money(line.order_amount),
        'direct_cost': money(line.direct_cost),
        'profit': bracket_money(line.profit.amount),
        'margin': bracket_percent(line.profit.margin),
        'loss': line.is_loss,
        # FIN-P-B4 K1 / K2: the lot's figures, on its last line only ('' elsewhere).
        'lot_label': line.lot_label or '',
        'lot_average': (bracket_money(line.lot_average)
                        if line.lot_average is not None else ''),
        'lot_margin': bracket_percent(line.lot_margin) if line.lot_margin is not None else '',
        'lot_loss': line.lot_average is not None and line.lot_average < 0,
        'lot_first': line.band_first,
        'pms_changed': bool(line.pms_changes),
        'pms_change_text': _change_text(line.pms_changes),
        'project_deleted': line.project_deleted,
        # FIN-P-B5: the project columns, as epc_profit words them (the Excel writes the
        # same words); a confirmed completion date in the report's 12 Mar 2026.
        'location': line.facts.location,
        'status': line.facts.status,
        'bd': line.facts.bd,
        'completed_on': line.facts.completed_on_text,
    }


def _report_tiles(report):
    """H3: customers, order amount, direct cost, profit and margin, over the lines; and
    FIN-P-B4 K5's profit per kW (whole rupees)."""
    t = report.totals
    return [
        {'key': 'customers', 'label': 'Customers', 'value': str(t.customers), 'loss': False},
        {'key': 'order', 'label': 'Order amount', 'value': money(t.order_amount), 'loss': False},
        {'key': 'cost', 'label': 'Direct cost', 'value': money(t.direct_cost), 'loss': False},
        {'key': 'profit', 'label': 'Profit', 'value': bracket_money(t.profit.amount),
         'loss': t.profit.amount < 0},
        {'key': 'margin', 'label': 'Margin', 'value': bracket_percent(t.profit.margin),
         'loss': t.profit.margin < 0},
        {'key': 'per_kw', 'label': 'Profit per kW', 'value': bracket_money(t.profit_per_kw),
         'loss': t.profit_per_kw < 0},
    ]


#: FIN-P-B4 K2: the page shows Finance's ten columns and, beside Average Margin, the lot's
#: margin per cent; the Excel leaves Lot margin % out. FIN-P-B5 P2 (agreed 12 Dec): the
#: project columns come after Lot margin % on the page (after Average Margin in the
#: Excel), under a "From PMS" label.
REPORT_PAGE_COLUMNS = epc_profit.REPORT_COLUMNS + ('Lot margin %',)
REPORT_PAGE_PROJECT_COLUMNS = epc_profit.PROJECT_COLUMNS


def _report_headers():
    """The page's column headings with their cell class: the two fixed columns (S. No.,
    Customer), Month, the figures right-aligned, then the project columns left-aligned
    (FIN-P-B5), the first of them carrying the rule that sets them apart."""
    out = []
    for i, label in enumerate(REPORT_PAGE_COLUMNS):
        out.append({'label': label, 'cls': ('sno', 'cust', '')[i] if i < 3 else 'r'})
    for i, label in enumerate(REPORT_PAGE_PROJECT_COLUMNS):
        out.append({'label': label, 'cls': 'pms first' if i == 0 else 'pms'})
    return out


def report_query(period):
    """'?fy=2026' / '?fy=all': the only parameter either report URL takes. No money."""
    return f'?{urlencode({"fy": period})}'


@login_required
@never_cache
@require_safe
def epc_report_page(request):
    """
    The EPC revenue and expenses report (FIN-P-B3): confirmed Residential customers in
    Finance's Excel layout, grouped into size-band lots (FIN-P-B4), for all years (the
    default) or one financial year (?fy=), with totals above and who is not ready yet
    below. Opening it writes
    nothing. Access: the Finance Head, CEO and Admin (permissions.user_can_view_epc_profit,
    F11); everyone else gets the 403 page. GET only.
    """
    # F11: the report is the Finance Head's, and the CEO's and Admin's to read. Plain
    # Finance enter the figures but do not read the report; System Admin administers
    # accounts, not money; every other role sees no cost or profit. All get the same 403
    # every wrong-role page gives, so a probe learns nothing.
    if not user_can_view_epc_profit(request.user):
        return _forbidden(request)
    report = epc_profit.profit_report(request.GET.get('fy'))
    return render(request, 'projects/epc_report.html', {
        'report': report,
        'columns': _report_headers(),
        'finance_column_count': len(REPORT_PAGE_COLUMNS),
        'project_column_count': len(REPORT_PAGE_PROJECT_COLUMNS),
        'periods': [{'value': v, 'label': label, 'active': v == report.period,
                     'href': report_query(v)} for v, label in report.periods],
        'lines': [_report_line(line) for line in report.lines],
        'tiles': _report_tiles(report) if report.lines else [],
        'readiness': readiness_line(report),
        'not_shown': not_shown_line(report),
        'excel_href': reverse('finance_epc_report_excel') + report_query(report.period),
        # Links out, each only for someone its page admits (no link leads to a 403): the
        # Finance Head page for all three readers; EPC costs for the Finance Head only,
        # since CEO and Admin read figures but do not enter them. No query: the profile is
        # already loaded by the check above.
        'can_open_finance_head': user_can_view_finance_head_page(request.user),
        'can_open_epc_costs': user_can_enter_epc_profit(request.user),
    })


@login_required
@never_cache
@require_safe
def epc_report_excel(request):
    """
    Download the EPC revenue and expenses report as an Excel file (FIN-P-B3 H8), for the
    same ?fy= period as the page: the same figures, written as plain values, never
    formulas. Writes nothing. Access: the Finance Head, CEO and Admin
    (permissions.user_can_view_epc_profit, F11); everyone else gets the 403 page. GET only.
    """
    # F11: the same readers as the page, for the same reason; the file carries every
    # cost and profit the page shows, so it is never looser than the page.
    if not user_can_view_epc_profit(request.user):
        return _forbidden(request)
    report = epc_profit.profit_report(request.GET.get('fy'))
    response = HttpResponse(epc_profit_excel.workbook_bytes(report),
                            content_type=epc_profit_excel.XLSX_TYPE)
    # The name is built from fixed words and a year only, never from user text, so it
    # cannot break the header.
    response['Content-Disposition'] = (
        f'attachment; filename="{epc_profit_excel.file_name(report)}"')
    return response


# ---------------------------------------------------------------------------
# FIN-P-B2b — the Excel upload (/finance/epc/upload/)
# ---------------------------------------------------------------------------
#
# Every rule is in epc_profit_upload (reading, planning, applying) and every write goes
# through epc_profit.save_figures; this part only draws the page. The preview and Apply
# both call upload.plan(), so they cannot disagree (J9). The file is never stored (J12):
# Apply gets the preview's items back from a signed hidden field.

UPLOAD_TEMPLATE = 'projects/epc_upload.html'

_STATUS_PILL = {
    upload.CHANGE: ('To change', 'ok'),
    upload.SAME: ('No change', 'mut'),
    upload.SKIP: ('Skipped', 'warn'),
    upload.ERROR: ('Error', 'crit'),
}


def _figure_words(figure, value):
    return FIGURE_TEXT[figure](value) or 'blank'


def _upload_line(line):
    """One planned row as the preview draws it (J8): old → new, profit and B2's warnings,
    and 1c's flag. Formatting only; the plan decided everything."""
    # FIN-P-B4 K6: an amount the plan rounded to paise says so on its own change line.
    changes = [f'{FIGURE_LABELS[f][:1].upper()}{FIGURE_LABELS[f][1:]}: '
               f'{_figure_words(f, old)} → {_figure_words(f, new)}'
               + (f' ({upload.ROUNDED_TEXT})' if f in line.rounded else '')
               for f, old, new in line.changes]
    if line.tick is True:
        changes.append('“All costs are in” will be ticked.')
    elif line.tick is False:
        changes.append('“All costs are in” will be unticked.')
    if line.untick:
        # J10, said out loud: the writer unticks it because the cost changed.
        changes.append('“All costs are in” will be unticked: the direct cost changed and '
                       'All Costs In is blank.')
    profit = line.profit
    warning = ''
    if profit is not None and profit.check:
        warning = ('A loss' if profit.amount < 0
                   else f'Margin above {MARGIN_CHECK_ABOVE:.0f}%')
    pms = []
    if line.flagged and line.row is not None and line.row.prefill is not None:
        prefill = line.row.prefill
        if prefill.order_amount is not None:
            pms.append(f'order amount {money(prefill.order_amount)}')
        if prefill.sold_size_kw is not None:
            pms.append(f'size {kw_text(prefill.sold_size_kw)}')
    label, tone = _STATUS_PILL[line.status]
    return {
        'n': line.n,
        'name': line.name,
        'code': line.code,
        'status': line.status,
        'pill': label,
        'tone': tone,
        'reason': line.reason,
        'errors': line.errors,
        'changes': changes,
        'profit': ({'amount': money(profit.amount), 'margin': percent(profit.margin),
                    'loss': profit.amount < 0} if profit is not None else None),
        'warning': warning,
        'flagged': line.flagged,
        'pms': ', '.join(pms),
    }


def _upload_page(request, *, file_error='', notice='', read=None, the_plan=None,
                 tick_error=False):
    """Draw the upload page: the three steps, and the preview when there is a plan."""
    context = {
        'stage': 'upload',
        'file_error': file_error,
        'notice': notice,
        'max_mb': upload.MAX_BYTES // 1024 // 1024,
        'max_rows': upload.MAX_ROWS,
        'flag_text': upload.FLAG_TEXT,
    }
    if the_plan is not None:
        lines = [_upload_line(line) for line in the_plan.lines]
        context.update({
            'stage': 'preview',
            'plan': the_plan,
            'errors': the_plan.errors,
            'lines': [ln for ln in lines if ln['status'] != upload.SAME],
            'same_lines': [ln for ln in lines if ln['status'] == upload.SAME],
            'token': (upload.sign_preview(request.user, read, the_plan)
                      if the_plan.can_apply else ''),
            'tick_error': tick_error,
        })
    return render(request, UPLOAD_TEMPLATE, context)


@login_required
@never_cache
@require_safe
def epc_upload_page(request):
    """
    The Excel upload page (FIN-P-B2b J1): download the sheet, upload it, check the preview
    and apply it. Opening it writes nothing.
    Access: active Finance users (permissions.user_can_enter_epc_profit); everyone else
    gets the 403 page. GET only; the preview and Apply are the POST views below.
    """
    # F11 / F4: uploading counts as entering, which is Finance's; the Finance Head is one
    # of them. Every other role gets the same 403 the EPC costs screen gives.
    if not user_can_enter_epc_profit(request.user):
        return _forbidden(request)
    return _upload_page(request)


@login_required
@never_cache
@require_safe
def epc_upload_sheet(request):
    """
    Download the sheet to fill (J2, J3): every customer in To fill and Ready to confirm,
    in the screen's order, with saved figures or the PMS pre-fill. Writes nothing.
    Access: active Finance users (user_can_enter_epc_profit); everyone else gets the 403
    page. GET only.
    """
    # F11: the sheet carries costs and order amounts; Finance only, as the screen.
    if not user_can_enter_epc_profit(request.user):
        return _forbidden(request)
    response = HttpResponse(upload.sheet_bytes(), content_type=upload.XLSX_TYPE)
    # Fixed words and a date only, never user text, so the header cannot break.
    response['Content-Disposition'] = f'attachment; filename="{upload.file_name()}"'
    return response


@login_required
@never_cache
@require_POST
def epc_upload_preview(request):
    """
    Read an uploaded sheet and show what it would change (J7, J8). Writes nothing and
    stores nothing: the file is read in memory and dropped (J12).
    Access: active Finance users (user_can_enter_epc_profit); everyone else gets the 403
    page. POST only, with CSRF.
    """
    # F11 / F4: the preview shows costs and leads to a write; Finance only.
    if not user_can_enter_epc_profit(request.user):
        return _forbidden(request)
    uploaded = request.FILES.get('file')
    if uploaded is None:
        return _upload_page(request, file_error='Choose the filled sheet to upload.')
    try:
        read = upload.read_sheet(uploaded)
    except upload.SheetRefused as exc:
        return _upload_page(request, file_error=str(exc))
    return _upload_page(request, read=read, the_plan=upload.plan(read))


@login_required
@never_cache
@require_POST
def epc_upload_apply(request):
    """
    Apply the previewed sheet (J9): the plan is worked out again; if it differs from the
    preview nothing is written and a fresh preview is shown; otherwise every change is
    saved in one transaction, all or nothing, with source "uploaded". Flagged rows need
    the tick (1d), checked here. Afterwards the EPC costs screen, where the Finance Head
    confirms (F4).
    Access: active Finance users (user_can_enter_epc_profit); everyone else gets the 403
    page. The writer checks again for every row. POST only, with CSRF.
    """
    # F11 / F4: uploading counts as entering, which is Finance's.
    if not user_can_enter_epc_profit(request.user):
        return _forbidden(request)
    try:
        read, fingerprint = upload.unsign_preview(request.user, request.POST.get('preview'))
    except upload.PreviewRefused as exc:
        return _upload_page(request, file_error=str(exc))
    try:
        done = upload.apply_upload(request.user, read, fingerprint,
                                   checked=request.POST.get('checked') == 'on')
    except upload.PlanChanged as exc:
        return _upload_page(request, read=read, the_plan=exc.plan, notice=(
            'Nothing was saved: PMS changed since the preview. Check this fresh preview '
            'and apply again.'))
    except upload.TickNeeded as exc:
        return _upload_page(request, read=read, the_plan=exc.plan, tick_error=True,
                            notice='Nothing was saved. ' + str(exc))
    except EpcProfitRefused as exc:
        # The writer refused a row under its lock: the whole upload rolled back. A fresh
        # plan shows why (usually a row changed between this plan and its save).
        return _upload_page(request, read=read, the_plan=upload.plan(read), notice=(
            f'Nothing was saved: {exc} Check this fresh preview and apply again.'))
    messages.success(request, (
        f'Excel upload applied: {_plural(done.to_change, "customer", "customers")} changed, '
        f'{done.no_change} with no change, {done.skipped} skipped. The Finance Head still '
        f'confirms them here.'))
    return redirect(page_url(TAB_FILL))
