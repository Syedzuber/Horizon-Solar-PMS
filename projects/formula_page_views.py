"""
DW-14C — the Formulas page: every BOQ formula in words, tried on a site, and a changed or
new formula with its effect on open BOQs. READ AND TRY ONLY: nothing on this page is saved.

NO WRITES, BY CONSTRUCTION. Every POST here is a "work it out" and is answered by rendering
the page: no model is saved, no version or draft made, no activity entry, no session data
and no lock (formula_versions.try_formula builds its version in memory; formula_effect and
read_sheet only read). Saving drafts and publishing come in DW-14D on the same screens.

ACCESS (C1). Design users only: role 'Design' or Design Head authority, the same gate as
the design BOQ groups (permissions.user_can_use_design_boq_groups). Inside the page a
site's figures follow the BOQ read gate (B-5a Q-B: no read widens): a plain designer sees
quantities only for sites they can already open; the Head, his deputy and Design QC open
every site.

The logic lives in formula_page.py; this module reads the request and builds the page.
"""
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import render
from django.views.decorators.http import require_GET, require_http_methods

from . import formula_page as fp
from . import formula_versions as fv
from .boq_formulas import load_rules
from .design_nav import DesignNav
from .permissions import (
    boq_readable_projects_q, user_can_use_design_boq_groups, user_is_design_head,
)

TEMPLATE = 'projects/design/formulas.html'


@login_required
@require_GET
def design_formulas(request):
    """The formula list, with no formula open. Access: design users (role Design or Design
    Head authority); everyone else is refused, as on the design BOQ groups."""
    return _page(request)


@login_required
@require_http_methods(['GET', 'POST'])
def design_formula_detail(request, code):
    """One formula: its words, Try it on a site, Try a change (POST: work it out or see the
    effect; nothing saved), where it's used, its groups and its history. Access: design
    users; site figures only for sites the user can open."""
    return _page(request, code=code)


@login_required
@require_http_methods(['GET', 'POST'])
def design_formula_add(request):
    """Add a formula: the Try a change form for an item that has none (C10). Nothing is
    saved. Access: design users; site figures only for sites the user can open."""
    return _page(request, adding=True)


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
    formulas = fp.live_formulas(descriptions, versions)
    groups = fp.read_groups()
    query = request.GET.get('q', '')
    nav = DesignNav(user)
    # C7: the "not in their group" box is for the Head himself (the flag), who owns the
    # catalogue; the check costs no query (catalogue() and read_groups() are already read).
    is_head = user_is_design_head(user)
    ctx = {
        'design_queue': nav.queue(),
        'design_nav': nav,
        'test_line': fp.TEST_LINE,
        'query': query,
        'formulas': fp.search(formulas, query),
        'formula_count': len(formulas),
        'is_head': is_head,
        'group_gaps': fp.group_gaps(groups, items) if is_head else None,
        'all_in_group': fp.ALL_IN_GROUP,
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

    # The form: as posted (every typed value kept), else the stored formula as stored.
    posted = request.method == 'POST'
    form = fp.read_form(request.POST) if posted else (
        fp.form_from_entry(stored) if stored is not None else fp.blank_form())
    choices = fp.ref_choices(items, groups, target, stored)
    for row in form.rows:
        row.known = row.ref in choices
    ctx.update(form=form, choice_sections=fp.choice_groups(choices, items),
               ref_names=choices, do=request.POST.get('do', 'work') if posted else '')

    entry = problems = None
    if posted and formula is not None and formula.locked:
        # A forged post on INC 2P, INC Tin Shade or INC Ballast (V7): refused, nothing
        # worked out.
        form.errors['form'] = fp.LOCKED_NOTE
    elif posted:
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
        if formula is not None:
            ctx['now'] = fp.figure_on(sheet, rules, target.pk, typed_ids)

    if entry is not None:
        proposal, problems = fp.check_change(entry, target=target, key=key,
                                             own_rule_key=own_rule_key)
        ctx.update(new_words=fp.formula_words(entry, descriptions), problems=problems)
        if proposal is not None and proposal.proposed is not None and not problems:
            if site:
                ctx['after'] = fp.figure_on(sheet, proposal.proposed, target.pk, typed_ids)
            if request.POST.get('do') == 'effect':
                ctx['effect'] = fp.shape_effect(fv.formula_effect(proposal), readable, items)
    return render(request, TEMPLATE, ctx)
