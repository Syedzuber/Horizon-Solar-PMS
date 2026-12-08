"""
DW-14C/DW-14D — the Formulas page: every BOQ formula in words, tried on a site, a changed or
new formula with its effect on open BOQs and, once the editor is live (DW-14D), saved as a
draft, submitted to the Design Head and published by him.

TWO MODES (L1). With no formula versions (production between the push and go-live) the page
is DW-14C's, read and try only: no save, submit or publish button, and a forged post of one
is refused with "Formula changes open when the editor goes live." Once
start_formula_versions has run, the write buttons appear for those L3 allows.

WRITES ONLY THROUGH formula_versions' services, which check who may act (allowed_actions)
under a row lock; the views decide which buttons to show from the same function, so a
forged post meets the same answer as a hidden button. Every successful write redirects
(post/redirect/get); a refused one re-renders with everything typed kept (Addition C). "Work
it out" and "See the effect" still write nothing.

ACCESS (C1). Design users only: role 'Design' or Design Head authority, the same gate as
the design BOQ groups (permissions.user_can_use_design_boq_groups). Inside the page a
site's figures follow the BOQ read gate (B-5a Q-B: no read widens): a plain designer sees
quantities only for sites they can already open; the Head, his deputy and Design QC open
every site. Publishing is the Design Head's alone (DW-R24).

The logic lives in formula_page.py and formula_versions.py; this module reads the request
and builds the pages.
"""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import format_html
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from . import formula_catch_up as fc
from . import formula_groups as fg
from . import formula_page as fp
from . import formula_versions as fv
from .boq_formulas import load_rules
from .design_nav import DesignNav
from .models import BOQFormulaVersion, BOQItemGroup, BOQItemMaster, FORMULA_VERSION_PUBLISHED
from .permissions import (
    boq_readable_projects_q, user_can_use_design_boq_groups, user_is_design_head,
)

TEMPLATE = 'projects/design/formulas.html'
CHANGE_TEMPLATE = 'projects/design/formula_change.html'
GROUP_TEMPLATE = 'projects/design/formula_group.html'      # DW-14E-1
CATCH_UP_TEMPLATE = 'projects/design/formula_catch_up.html'  # DW-14E-2
#: The session key holding the last catch-up's Result for the page after the redirect.
CATCH_UP_RESULT = 'formula_catch_up_result'
#: K1: the link's words after a publish or a group change, and on the Formulas page.
CHECK_OPEN_BOQS = 'Check open BOQs'

#: The write actions the formula form posts (DW-14D); 'work' and 'effect' write nothing.
WRITES = ('save', 'submit', 'publish')


@login_required
@require_GET
def design_formulas(request):
    """The formula list, with no formula open; with versions, the All / Waiting / Drafts /
    Switched off filters. Access: design users (role Design or Design Head authority);
    everyone else is refused, as on the design BOQ groups."""
    return _page(request)


@login_required
@require_http_methods(['GET', 'POST'])
def design_formula_detail(request, code):
    """One formula: its words, Try it on a site, Try a change (work it out, see the effect
    and, once the editor is live, save, submit or publish), where it's used, its groups and
    its history. Access: design users; site figures only for sites the user can open;
    saving and submitting by L3, publishing by the Design Head only."""
    return _page(request, code=code)


@login_required
@require_http_methods(['GET', 'POST'])
def design_formula_add(request):
    """Add a formula: the Try a change form for an item that has none (C10), saved as a new
    formula's draft once the editor is live. Access: design users; site figures only for
    sites the user can open; publishing by the Design Head only."""
    return _page(request, adding=True)


def _gap_rows(gaps, groups, user):
    """G6: the gap box's rows with an "Add to group" link to the group page's effect, for
    the Design Head only (DW-R24) and never for "all modules", which follows the
    catalogue's Module tick (Q6). No query."""
    if gaps is None:
        return None
    can_change = fv.is_publisher(user)
    rows = []
    for code, description, category, name in gaps:
        url = ''
        if can_change and name != fg.MODULE_GROUP_NAME:
            url = (reverse('design_formula_group', kwargs={'pk': groups[name].pk})
                   + f'?add={code}')
        rows.append((code, description, category, name, url))
    return rows


def _url_of(target, formula_known):
    """The page for an item's formula: its own page, or Add a formula for an item whose
    only version is an open change (a new formula)."""
    if formula_known:
        return reverse('design_formula_detail', kwargs={'code': target.code})
    return reverse('design_formula_add') + f'?item={target.code}'


def _page(request, code=None, adding=False):
    user = request.user
    # Design users only (C1): role Design or Design Head authority. SCM, PMs, Finance, an
    # Admin without Head authority and site engineers are refused: formulas are the design
    # department's working, and every site figure here is a BOQ figure.
    if not user_can_use_design_boq_groups(user):
        return HttpResponseForbidden(fp.NOT_A_DESIGN_USER)

    # The BOQ read gate, built once (it may cost the deputy lookup). An empty Q() is the
    # portfolio readers' answer: the Head, his deputy and Design QC open every site.
    readable_q = boq_readable_projects_q(user)
    every_site = not readable_q
    items = fp.catalogue()
    descriptions = {c: m.description for c, m in items.items()}
    versions = fp.has_versions()
    groups = fp.read_groups()
    # DW-14D: every version in one read (keys, live versions, open changes), only once the
    # editor is live, so the try-only page keeps DW-14C's query count.
    state = fp.version_state() if versions else None
    formulas = fp.live_formulas(descriptions, versions, set(groups), state)
    fresh = fp.new_changes(state, formulas)
    query = request.GET.get('q', '')
    show = request.GET.get('show', 'all')
    if show not in dict(fp.FILTERS):
        show = 'all'
    nav = DesignNav(user)
    # C7: the "not in their group" box is for the Head himself (the flag), who owns the
    # catalogue; the check costs no query (catalogue() and read_groups() are already read).
    is_head = user_is_design_head(user)
    gaps = fp.group_gaps(groups, items) if is_head else None
    for f in formulas:
        f.status = fp.status_line(f.change)
        f.kinds = fp.filter_kind(f.change, f.switched_off)
    fresh_rows = [{'change': v, 'status': fp.status_line(v), 'kinds': fp.filter_kind(v),
                   'url': _url_of(v.target, False)} for v in fresh]
    counts = {'all': len(formulas) + len(fresh_rows)}
    for kind, _label in fp.FILTERS[1:]:
        counts[kind] = (sum(1 for f in formulas if kind in f.kinds)
                        + sum(1 for r in fresh_rows if kind in r['kinds']))
    shown = fp.search(formulas, query)
    shown_fresh = [r for r in fresh_rows if not query.strip() or query.strip().lower() in (
        r['change'].target.code + ' ' + r['change'].target.description).lower()]
    if show != 'all':
        shown = [f for f in shown if show in f.kinds]
        shown_fresh = [r for r in shown_fresh if show in r['kinds']]
    ctx = {
        'design_queue': nav.queue(),
        'design_nav': nav,
        'test_line': fp.TEST_LINE_LIVE if versions else fp.TEST_LINE,
        'live': versions,
        'query': query,
        'show': show,
        'filters': [(k, label, counts[k]) for k, label in fp.FILTERS] if versions else [],
        'formulas': shown,
        'fresh_rows': shown_fresh,
        'formula_count': len(formulas),
        'is_head': is_head,
        'group_gaps': gaps,
        'group_gap_rows': _gap_rows(gaps, groups, user) if versions else None,
        'all_in_group': fp.ALL_IN_GROUP,
        # DW-14E (Q5): every group's page, read-only for design users, once live (M1).
        'group_list': list(groups.values()) if versions else [],
        # K1 (DW-14E-2): the catch-up link, for the Design Head himself (DW-R24), once live.
        'catch_up_url': (reverse('design_formula_catch_up')
                         if versions and fv.is_publisher(user) else ''),
        'check_open_boqs': CHECK_OPEN_BOQS,
        'adding': adding,
        'open': bool(code) or adding,
    }
    if code is None and not adding:
        return render(request, TEMPLATE, ctx)

    formula = item = None
    if code is not None:
        formula = next((f for f in formulas if f.target.code == code), None)
        if formula is None:
            raise Http404('No formula for this item.')
        target, stored, key, own_rule_key = (formula.target, formula.entry,
                                             formula.check_key, formula.own_rule_key)
    else:
        candidates = fp.add_candidates(items, formulas)
        ctx.update(candidates=candidates, no_more_to_add=fp.NO_MORE_TO_ADD)
        picked = (request.POST.get('item') if request.method == 'POST'
                  else request.GET.get('item', '')) or ''
        if not picked:
            return render(request, TEMPLATE, ctx)
        item = items.get(picked.strip())
        refusal = fp.target_refusal(item, formulas)
        if refusal:
            ctx.update(item_error=refusal, picked=picked)
            return render(request, TEMPLATE, ctx)
        target, stored = item, None
        key, own_rule_key = fp.new_formula_keys(item)
    ctx.update(formula=formula, target=target, item=item)

    # DW-14D: the item's open change and what this user may do (L2, L3). Nothing here
    # without versions (L1): the page is DW-14C's.
    change = state.open.get(target.code) if state is not None else None
    allowed = fv.allowed_actions(user, change) if change is not None else set()
    own_change = change if fv.EDIT in allowed else None
    locked = formula is not None and formula.locked
    can_start = versions and fv.can_draft(user) and change is None and not locked
    can_save = can_start or own_change is not None
    can_publish = can_save and fv.is_publisher(user)
    ctx.update(change=change, change_status=fp.status_line(change), own_change=own_change,
               can_start=can_start, can_save=can_save, can_publish=can_publish,
               open_elsewhere=(fv.OPEN_ELSEWHERE.format(name=change.drafted_by_name)
                               if change is not None and own_change is None else ''))

    rules = load_rules(fv.PROJECT_TYPE)
    readable = fp.readable_sites(readable_q, every_site)
    sites = fp.open_sites(readable)
    ctx.update(sites=sites, usage=fp.where_used(rules, target.pk),
               history=(fp.history(key, descriptions, set(groups)) if versions else None),
               no_history=fp.NO_HISTORY, locked_note=fp.LOCKED_NOTE)
    if formula is not None:
        ctx['formula_groups'] = [groups[d['group']] for d in stored['drivers']
                                 if 'group' in d and d['group'] in groups]

    # Try it on a site (C4): only a site in the user's own list; anything else, a site that
    # doesn't exist included, gets the same words, so the field can't probe for sites.
    site_code = ((request.POST if request.method == 'POST' else request.GET)
                 .get('site', '') or '').strip()
    by_code = {s[1]: s for s in sites}
    site = by_code.get(site_code)
    if site_code and site is None:
        ctx['site_error'] = fp.PICK_SITE
    sheet = fp.site_sheet(site[0]) if site else None
    ctx.update(site=site, site_code=site_code)

    # The form: as posted (every typed value kept), else the user's own open change as
    # saved (DW-14D), else the stored formula as stored.
    posted = request.method == 'POST'
    do = request.POST.get('do', 'work') if posted else ''
    if posted:
        form = fp.read_form(request.POST)
        reason = request.POST.get('reason', '')
    elif own_change is not None:
        form = fp.form_from_definition(own_change.definition)
        reason = own_change.reason
    else:
        form = fp.form_from_entry(stored) if stored is not None else fp.blank_form()
        reason = ''
    choices = fp.ref_choices(items, groups, target, stored)
    for row in form.rows:
        row.known = row.ref in choices
    ctx.update(form=form, choice_sections=fp.choice_groups(choices, items),
               ref_names=choices, do=do, reason=reason)

    entry = problems = None
    if posted and locked:
        # A forged post on INC 2P, INC Tin Shade or INC Ballast (V7): refused, nothing
        # worked out or saved.
        form.errors['form'] = fp.LOCKED_NOTE
    elif posted or own_change is not None:
        # An own draft opens as if posted, so its errors show beside their fields.
        entry = fp.build_entry(form, target=target, key=key, stored_entry=stored,
                               choices=choices, items=items, groups=groups)

    # "Use other quantities" (C4): typed figures for this formula's items, on the chosen
    # site only, used instead of the BOQ's for both the current and the changed formula.
    inputs_entry = entry or stored
    use_own = posted and request.POST.get('use_own') == '1'
    typed, typed_errors = ({}, {})
    if site and inputs_entry is not None:
        if use_own:
            typed, typed_errors = fp.typed_values(
                request.POST, fp.input_codes(inputs_entry, groups), items)
        singles, sets = fp.quantity_inputs(inputs_entry, sheet, items, groups, typed)
        ctx.update(quantity_singles=singles, quantity_sets=sets)
    typed_ids = {items[c].pk: v for c, v in typed.items() if c in items}
    ctx.update(use_own=use_own, typed_errors=typed_errors)

    if site:
        ctx['line'] = fp.line_on(sheet, target.pk)
        if formula is not None and not formula.switched_off:
            ctx['now'] = fp.figure_on(sheet, rules, target.pk, typed_ids)

    proposal = None
    if entry is not None:
        proposal, problems = fp.check_change(entry, target=target, key=key,
                                             own_rule_key=own_rule_key)
        ctx.update(new_words=fp.formula_words(entry, descriptions), problems=problems)
        if proposal is not None and proposal.proposed is not None and not problems:
            if site:
                ctx['after'] = fp.figure_on(sheet, proposal.proposed, target.pk, typed_ids)

    if posted and do in WRITES and not locked:
        done = _write(request, do, target=target, formula=formula, form=form, entry=entry,
                      problems=problems, reason=reason, own_change=own_change, items=items,
                      ctx=ctx)
        if done is not None:
            return done

    # The effect: on "See the effect", and again after a refused submit or publish so the
    # person sees what they would send (with a fresh fingerprint to send it with).
    if (proposal is not None and proposal.proposed is not None and not problems
            and posted and do in ('effect', 'submit', 'publish')):
        preview = fv.formula_effect(proposal)
        ctx['effect'] = fp.shape_effect(preview, readable, items)
        if can_save:
            # L4: Submit (or Publish) is offered only after the effect, and posts back the
            # formula it was shown for; the Head's Publish also posts the live rules it
            # was worked out against and the typed count (L5). The fingerprint costs four
            # queries, so only the Head's effect pays for it.
            ctx.update(seen=fp.seen_digest(entry), typed_count=len(preview.typed),
                       fingerprint=fv.live_fingerprint() if can_publish else '')
    return render(request, TEMPLATE, ctx)


def _write(request, do, *, target, formula, form, entry, problems, reason, own_change,
           items, ctx):
    """Save, submit or publish from the form (DW-14D). Returns the redirect after a write,
    or None with ctx['action_error'] set: the page then re-renders with everything typed.
    WHO MAY is the service's decision (allowed_actions under a lock); nothing is checked
    only here."""
    user = request.user
    try:
        if do == 'save':
            definition = entry if entry is not None else fp.draft_definition(
                form, target=target, items=items)
            fv.save_change(user, target=target, definition=definition, reason=reason,
                           version=own_change)
            messages.success(request, fp.DRAFT_SAVED)
            return redirect(_url_of(target, formula is not None))
        # Submit and publish: a formula with errors is refused here, before the service,
        # so its errors stay beside their fields; the service refuses it again (HAS_ERRORS).
        if not fv.versions_exist():
            raise fv.FormulaRefused(fv.NOT_LIVE)
        if entry is None or problems:
            raise fv.FormulaRefused(fv.HAS_ERRORS)
        if request.POST.get('seen', '') != fp.seen_digest(entry):
            raise fv.FormulaRefused(fv.SEE_EFFECT_AGAIN)
        if do == 'submit':
            version = fv.save_and_submit(user, target=target, definition=entry, reason=reason,
                                         version=own_change)
            messages.success(request, fp.SUBMITTED_DONE)
            return redirect('design_formula_change', pk=version.pk)
        published, preview = fv.save_and_publish(
            user, target=target, definition=entry, reason=reason,
            fingerprint=request.POST.get('fingerprint', ''),
            confirmed_typed=_confirmed(request.POST), version=own_change)
        messages.success(request, _published_message(published, preview))
        return redirect('design_formula_detail', code=target.code)
    except fv.FormulaRefused as exc:
        ctx['action_error'] = exc.message
        return None


def _confirmed(post):
    """The typed count the Head confirmed: the count he was shown, only if he ticked the
    box; 0 otherwise."""
    if post.get('typed_ok') != '1':
        return 0
    try:
        return max(int(post.get('typed_count', '0')), 0)
    except ValueError:
        return 0


def _published_message(version, preview):
    """L9. DW-14E (S1, Zuber 8 Dec): no "(N open BOQs)" count; the effect's count was
    rule against rule and overstated after a quick back-and-forth. K1: then the link to the
    catch-up. Only the Design Head publishes, so only he ever sees this message."""
    return _with_check_link(fv.PUBLISHED_DONE.format(number=version.number))


def _with_check_link(text):
    """K1: `text` and a "Check open BOQs" link, as one safe message. format_html escapes
    `text` (it carries a group name and an item code), so the link is the only markup."""
    return format_html('{} <a href="{}">{}</a>', text, reverse('design_formula_catch_up'),
                       CHECK_OPEN_BOQS)


# ---------------------------------------------------------------------------
# DW-14D — one change: review, submit, take back, return, discard, publish
# ---------------------------------------------------------------------------

@login_required
@require_http_methods(['GET', 'POST'])
def design_formula_change(request, pk):
    """One formula change: the old and new formula in words, who drafted it and why, and a
    fresh effect on open BOQs; with the buttons L3 allows this user: Submit, Take back,
    Discard, Return and (the Design Head only) Publish. Opening it writes nothing (L5).
    Access: design users; site figures only for sites the user can open."""
    user = request.user
    # Design users only, as the Formulas page (C1): a change is the design department's
    # working, and its effect is BOQ figures.
    if not user_can_use_design_boq_groups(user):
        return HttpResponseForbidden(fp.NOT_A_DESIGN_USER)
    version = (BOQFormulaVersion.objects.select_related('target').defer('preview')
               .filter(pk=pk).first())
    if version is None:
        messages.info(request, fv.DISCARDED)
        return redirect('design_formulas')
    if version.status == FORMULA_VERSION_PUBLISHED:
        # L6: a button pressed on a page opened before the publish (a second tab) is told
        # why nothing happened; a plain visit just lands on the formula.
        if request.method == 'POST':
            messages.info(request, fv.ALREADY_PUBLISHED.format(number=version.number))
        return redirect('design_formula_detail', code=version.target.code)

    error = ''
    posted = {}
    if request.method == 'POST':
        do = request.POST.get('do', '')
        posted = {k: request.POST.get(k, '') for k in ('reason', 'note', 'discard_reason')}
        try:
            return _change_action(request, version, do)
        except fv.FormulaRefused as exc:
            error = exc.message
            version = (BOQFormulaVersion.objects.select_related('target').defer('preview')
                       .filter(pk=pk).first())
            if version is None:
                messages.info(request, error)
                return redirect('design_formulas')
            if version.status == FORMULA_VERSION_PUBLISHED:
                messages.info(request, error)
                return redirect('design_formula_detail', code=version.target.code)
    return _change_page(request, version, error=error, posted=posted)


def _change_action(request, version, do):
    """One button on the change page; every check is the service's. Raises FormulaRefused
    (nothing written) or returns the redirect after the write."""
    user = request.user
    post = request.POST
    here = redirect('design_formula_change', pk=version.pk)
    if do == 'submit':
        fv.submit_change(user, version, reason=post.get('reason', ''))
        messages.success(request, fp.SUBMITTED_DONE)
        return here
    if do == 'take_back':
        fv.take_back(user, version)
        messages.success(request, fp.TAKEN_BACK_DONE)
        return here
    if do == 'return':
        fv.return_change(user, version, note=post.get('note', ''))
        messages.success(request, fp.RETURNED_DONE)
        return here
    if do == 'discard':
        live = fv.live_version_of(version.target)
        fv.discard_change(user, version, reason=post.get('discard_reason', ''))
        messages.success(request, fp.DISCARDED_DONE)
        return redirect(_url_of(version.target, live is not None))
    if do == 'publish':
        # DW-R24: only the Design Head publishes. Checked here before anything is worked
        # out, again in publish_reviewed() and again in publish_version(): the deputy, an
        # Admin and a superuser without the flag are refused at each.
        if not fv.is_publisher(user):
            raise fv.FormulaRefused(fv.HEAD_ONLY)
        published, preview = fv.publish_reviewed(
            user, version, reason=post.get('reason', ''),
            fingerprint=post.get('fingerprint', ''), updated=post.get('updated', ''),
            confirmed_typed=_confirmed(post))
        messages.success(request, _published_message(published, preview))
        return redirect('design_formula_detail', code=version.target.code)
    raise fv.FormulaRefused(fv.NOT_ALLOWED)


def _change_page(request, version, *, error='', posted=None):
    """The review (L5): reads only. The effect is worked out afresh on every opening, so
    what the Head publishes is what this page showed (its fingerprint, the change's saved
    time and the typed count go back with Publish)."""
    user = request.user
    readable_q = boq_readable_projects_q(user)
    readable = fp.readable_sites(readable_q, not readable_q)
    items = fp.catalogue()
    descriptions = {c: m.description for c, m in items.items()}
    group_names = set(fp.read_groups())
    live = fv.live_version_of(version.target)
    preview = fv.preview_version(version)
    problems = [fp.plain_problem(p, version.key) for p in preview.problems]

    def words(definition):
        try:
            entry = fv.parse_definition(definition, group_names)
        except fv.FormulaRefused:
            return ''
        return fp.formula_words(entry, descriptions) if entry['active'] else fp.SWITCHED_OFF

    allowed = fv.allowed_actions(user, version)
    nav = DesignNav(user)
    posted = posted or {}
    ctx = {
        'design_queue': nav.queue(),
        'design_nav': nav,
        'version': version,
        'target': version.target,
        'status': fp.status_line(version),
        'old_words': words(live.definition) if live is not None else '',
        'old_number': live.number if live is not None else None,
        'new_words': words(version.definition),
        'problems': problems,
        'effect': (fp.shape_effect(preview, readable, items)
                   if not preview.problems else None),
        'allowed': allowed,
        'formula_url': _url_of(version.target, live is not None),
        'discard_reason_needed': (fv.DISCARD in allowed
                                  and fv.discard_needs_reason(user, version)),
        'publish_needs_reason': (fv.PUBLISH in allowed and fv.is_own(user, version)
                                 and version.status != fv.FORMULA_VERSION_SUBMITTED),
        'fingerprint': preview.fingerprint,
        'updated': version.updated_at.isoformat(),
        'typed_count': len(preview.typed),
        'error': error,
        'reason': posted.get('reason', version.reason),
        'note': posted.get('note', ''),
        'discard_reason': posted.get('discard_reason', ''),
    }
    return render(request, CHANGE_TEMPLATE, ctx)


# ---------------------------------------------------------------------------
# DW-14E-1 — one formula group: read by design users, changed by the Design Head
# ---------------------------------------------------------------------------

@login_required
@require_http_methods(['GET', 'POST'])
def design_formula_group(request, pk):
    """One formula group: its members and the formulas that read it. Design users read it;
    the Design Head alone adds or removes a member, after seeing the effect on open BOQs
    and Mark complete (G1-G3). Nothing here until formula versions exist (M1)."""
    user = request.user
    # Design users only, as the Formulas page (C1): groups are what the formulas sum.
    if not user_can_use_design_boq_groups(user):
        return HttpResponseForbidden(fp.NOT_A_DESIGN_USER)
    # M1: before go-live the page does not exist, and a forged post is refused.
    if not fv.versions_exist():
        if request.method == 'POST':
            messages.error(request, fv.NOT_LIVE)
            return redirect('design_formulas')
        raise Http404('Formula groups open when the editor goes live.')
    group = get_object_or_404(BOQItemGroup, pk=pk)
    head = fv.is_publisher(user)

    if request.method == 'POST':
        # Who may is change_member()'s decision (DW-R24), so a forged post from anyone
        # else meets the same refusal; nothing is checked only here.
        adding = request.POST.get('action') == 'add'
        code = (request.POST.get('item', '') or '').strip()
        reason = request.POST.get('reason', '')
        item = BOQItemMaster.objects.filter(code=code, project_type=fv.PROJECT_TYPE).first()
        try:
            if item is None:
                raise fg.GroupRefused(fp.PICK_ITEM)
            fg.change_member(user, group=group, item=item, adding=adding, reason=reason,
                             fingerprint=request.POST.get('fingerprint', ''))
        except fg.GroupRefused as exc:
            if not head or item is None:
                messages.error(request, exc.message)
                return redirect('design_formula_group', pk=group.pk)
            # Refused: the effect again, worked out afresh (a new fingerprint), with the
            # sentence and the reason as typed.
            return _group_page(request, group, head, item=item, adding=adding,
                               error=exc.message, reason=reason)
        done = fg.ADDED_DONE if adding else fg.REMOVED_DONE
        messages.success(request, _group_message(done.format(code=item.code,
                                                             group=group.name)))
        return redirect('design_formula_group', pk=group.pk)

    add = (request.GET.get('add', '') or '').strip()
    remove = (request.GET.get('remove', '') or '').strip()
    item = None
    if add or remove:
        # The effect is the Head's screen: it leads only to his change (G1).
        if not head:
            return HttpResponseForbidden(fg.HEAD_ONLY)
        item = BOQItemMaster.objects.filter(code=add or remove,
                                            project_type=fv.PROJECT_TYPE).first()
        if item is None:
            messages.error(request, fp.PICK_ITEM)
            return redirect('design_formula_group', pk=group.pk)
    return _group_page(request, group, head, item=item, adding=bool(add))


def _group_message(text):
    """The message after a group change, with K1's link (only the Head changes a group)."""
    return _with_check_link(text)


def _group_page(request, group, head, *, item=None, adding=False, error='', reason=''):
    """The group page; with `item`, the effect of adding or removing it (reads only)."""
    user = request.user
    members = fg.members_of(group)
    modules = group.name == fg.MODULE_GROUP_NAME
    nav = DesignNav(user)
    ctx = {
        'design_queue': nav.queue(),
        'design_nav': nav,
        'group': group,
        'members': members,
        'readers': fg.readers_of(group),
        'no_formula': fg.NO_FORMULA,
        'head': head,
        'modules': modules,
        'modules_read_only': fg.MODULES_READ_ONLY,
        'candidates': fg.add_candidates(group, members) if head and not modules else [],
        'error': error,
    }
    if item is not None:
        effect = fg.group_effect(group, item, adding=adding)
        readable_q = boq_readable_projects_q(user)
        ctx.update(
            item=item, adding=adding, reason=reason, fingerprint=effect.fingerprint,
            problems=effect.problems, rows=effect.rows, gaps_gained=effect.gaps_gained,
            gaps_lost=effect.gaps_lost, no_boq_changes=fg.NO_BOQ_CHANGES,
            effect=(fp.shape_effect(effect.preview, fp.readable_sites(readable_q,
                                                                      not readable_q),
                                    fp.catalogue())
                    if not effect.problems else None))
    return render(request, GROUP_TEMPLATE, ctx)


# ---------------------------------------------------------------------------
# DW-14E-2 — "Check open BOQs": bring open BOQs up to date (the Design Head only)
# ---------------------------------------------------------------------------

@login_required
@require_http_methods(['GET', 'POST'])
def design_formula_catch_up(request):
    """The open BOQs a formula or group change has left out of date, each line old -> new,
    every row ticked (K2); "Bring N BOQs up to date" writes the ticked ones through DW-13's
    own plan and write (K3, K4), and the page after the redirect says what was done.
    Access: the Design Head alone (DW-R24), once formula versions exist (M1)."""
    user = request.user
    # Design users only, as the Formulas page (C1); the Head is one, so anyone else stops
    # here first.
    if not user_can_use_design_boq_groups(user):
        return HttpResponseForbidden(fp.NOT_A_DESIGN_USER)
    # M1: before go-live the page does not exist, and a forged post is refused.
    if not fv.versions_exist():
        if request.method == 'POST':
            messages.error(request, fv.NOT_LIVE)
            return redirect('design_formulas')
        raise Http404('Check open BOQs opens when the editor goes live.')
    # DW-R24: the Design Head himself (the flag, an active account and profile). The
    # deputy, Design QC, designers and an Admin or superuser without the flag are refused:
    # the page leads only to writing BOQ lines across the portfolio in his name. The write
    # checks again (bring_up_to_date), so the service refuses even without this view.
    if not fv.is_publisher(user):
        return HttpResponseForbidden(fc.HEAD_ONLY)

    if request.method == 'POST':
        sites = request.POST.getlist('site')
        ticked = {site: request.POST.get(f'digest_{site}', '') for site in sites}
        try:
            result = fc.bring_up_to_date(user, ticked=ticked,
                                         fingerprint=request.POST.get('fingerprint', ''))
        except fc.CatchUpRefused as exc:
            # Refused, nothing written: the list worked out afresh, with what he ticked
            # still ticked and what he unticked still unticked; a row new since he looked
            # comes ticked (K2's default).
            shown = set(request.POST.getlist('shown'))
            return _catch_up_page(request, error=exc.message,
                                  ticked=lambda site: site in ticked or site not in shown)
        request.session[CATCH_UP_RESULT] = result.as_dict()
        return redirect('design_formula_catch_up')

    # The page after a press: what was done, read once. After the time limit only the
    # BOQs not reached stay ticked, so "Press again" continues the same choice.
    result = request.session.pop(CATCH_UP_RESULT, None)
    ticked = None
    if result and result['timed_out']:
        left = set(result['left'])
        ticked = lambda site: site in left            # noqa: E731
    return _catch_up_page(request, result_lines=fc.result_lines(result) if result else [],
                          ticked=ticked)


def _catch_up_page(request, *, error='', result_lines=(), ticked=None):
    """The list (reads only). `ticked(site)` says which rows start ticked; all by default."""
    listing = fc.open_list()
    if ticked is not None:
        for row in listing.rows:
            row.ticked = ticked(row.site)
    nav = DesignNav(request.user)
    return render(request, CATCH_UP_TEMPLATE, {
        'design_queue': nav.queue(),
        'design_nav': nav,
        'rows': listing.rows,
        'skipped': listing.skipped,
        'current': listing.current,
        'fingerprint': listing.fingerprint,
        'error': error,
        'result_lines': result_lines,
        'nothing_to_do': fc.NOTHING_TO_DO,
        'ticked_count': sum(1 for r in listing.rows if r.ticked),
    })


# ---------------------------------------------------------------------------
# DW-14D — start a change without the form: switch off, switch on, go back
# ---------------------------------------------------------------------------

@login_required
@require_POST
def design_formula_start(request, code):
    """Start a change on one formula that copies a formula as it is: switch it off, switch
    it back on, or go back to an older version (L8). Makes a draft and opens it. Access:
    design users, when nobody has a change open on the item (L2); never the locked three."""
    user = request.user
    # Design users only, as the Formulas page (C1); who may start a change is the service's
    # decision too (can_draft), so a forged post meets the same refusal.
    if not user_can_use_design_boq_groups(user):
        return HttpResponseForbidden(fp.NOT_A_DESIGN_USER)
    target = BOQItemMaster.objects.filter(code=code, project_type=fv.PROJECT_TYPE).first()
    if target is None:
        raise Http404('No such item.')
    kind = request.POST.get('kind', '')
    try:
        if kind == 'off':
            version = fv.start_switch(user, target, active=False)
        elif kind == 'on':
            version = fv.start_switch(user, target, active=True)
        elif kind == 'back':
            try:
                number = int(request.POST.get('number', ''))
            except ValueError:
                raise fv.FormulaRefused(fv.NOT_ALLOWED)
            version = fv.start_go_back(user, target, number)
        else:
            raise fv.FormulaRefused(fv.NOT_ALLOWED)
    except fv.FormulaRefused as exc:
        messages.error(request, exc.message)
        return redirect('design_formula_detail', code=code)
    messages.success(request, fp.DRAFT_SAVED)
    return redirect('design_formula_change', pk=version.pk)
