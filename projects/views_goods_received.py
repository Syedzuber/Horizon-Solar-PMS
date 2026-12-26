"""
GR-B1 — the Goods received page (/deliveries/received/), read only.

Every delivery challan on a not-cancelled site (dashboard_not_cancelled_sites(): no
test, deleted or Cancelled site; Drafts and Completed sites shown), one project type per tab, grouped tender → site →
challan, with each challan's goods receipts (GRNs): received and damaged quantities, the
documents attached at receipt, the damage Issue, and a link to the receipt on the challan
page. Finance reconciles vendor payments from it; SCM, CEO, Admin and System Admin read
it (permissions.user_can_view_goods_received, ruling B1).

WHAT IS NOT HERE. No clearance (Clear / Hold / Undo, GR-B2), no tiles and no Excel
(GR-B3) — the approved prototype (docs/prototypes/goods_received_prototype.html, never
served) shows those; this page carries only its structure and wording. No rate, amount,
order value or payment anywhere (ruling B10): the challan's site, Program and vendor are
loaded with .only(), so not even Project.contract_value is read from the database.

THE QUERY PLAN (ruling B13), the same for 3 challans as for 30:
    1  tab counts            one aggregate over every live site's challans
    2  tender choices        RESCO Programs with a challan on a live site
    3  vendor choices        vendors with a challan in this tab
    4  page count            the Paginator's COUNT of the filtered set
    5  the page's challans   site, Program and vendor joined (select_related + only)
    6  their DC lines        prefetch — the "On challan" line of a challan with no GRN (B8)
    7  their receipts        prefetch, the recorder's login joined
    8  receipt lines         prefetch
    9  receipt documents     prefetch — live and withdrawn, counted per type in Python
   10  damage photos         prefetch, each with its Issue joined
   11  per-site counts       one aggregate over the whole filtered set (ruling B12); the
                             tender headings are summed from it in Python
Django runs no prefetch for no rows: a page with no challan skips 6-10, and a page whose
challans have no receipt yet skips 8-10. Beyond that the count never depends on how many
challans or receipts there are (tests_goods_received pins 3 against 30).
"""
from dataclasses import dataclass, field
from datetime import date
from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.db.models import Count, Exists, F, OuterRef, Prefetch, Q, Value
from django.db.models.functions import Coalesce, NullIf
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .dc_edit import VENDOR_TBD
from .decorators import _forbidden, login_required
from .models import (DCLineDamagePhoto, DCLineItem, DeliveryChallan,
                     DeliveryChallanAttachment, GoodsReceipt, GoodsReceiptLine,
                     GOODS_RECEIPT_IMPORTED, RECEIPT_DOCUMENT_LR, RECEIPT_DOCUMENT_OTHER,
                     RECEIPT_DOCUMENT_PHOTO, RECEIPT_DOCUMENT_SIGNED_DC)
from .permissions import (dashboard_not_cancelled_sites, user_can_manage_dc_documents,
                          user_can_view_goods_received, user_has_dc_read_role)
from .site_breakdown import DC_TO_CONFIRM_STATUSES

#: The tabs, in order (ruling B3): stored project_type, label. RESCO is stored as OPEX.
#: CAPEX is drawn only when it has a challan; the first tab is the default.
TABS = (('OPEX', 'RESCO'), ('Residential', 'Residential'), ('CAPEX', 'CAPEX'))
TAB_LABELS = dict(TABS)
#: The tab whose sites belong to tenders, and so the only one with a tender filter.
TENDER_TAB = 'OPEX'
#: Challans per page (ruling B12), the payments queue's size.
PAGE_SIZE = 50
#: Longest search kept; anything longer is cut, never refused.
SEARCH_MAX = 100

#: The documents line (ruling B9): receipt document types in display order, each with
#: its singular and plural wording. The singular has no number where one is the normal
#: case ("signed DC copy"), as the approved prototype words it.
DOCUMENT_WORDS = (
    (RECEIPT_DOCUMENT_PHOTO, '1 delivery photo', '{n} delivery photos'),
    (RECEIPT_DOCUMENT_SIGNED_DC, 'signed DC copy', '{n} signed DC copies'),
    (RECEIPT_DOCUMENT_LR, 'LR or bilty', '{n} LRs or bilties'),
    (RECEIPT_DOCUMENT_OTHER, '1 other document', '{n} other documents'),
)

#: Challan status pills (ruling B7): status -> (text, tone). Expected carries its date
#: and the late pill its days, both built in _challan_pill().
STATUS_PILLS = {
    DeliveryChallan.PARTIALLY_RECEIVED: ('Partially received', 'wait'),
    DeliveryChallan.RECEIVED: ('Received', 'ok'),
    DeliveryChallan.REJECTED: ('Rejected', 'bad'),
}


# ---------------------------------------------------------------------------
# Rows handed to the template
# ---------------------------------------------------------------------------

@dataclass
class ReceiptRow:
    receipt: object
    kind_label: str
    recorder: str
    lines: list = field(default_factory=list)
    documents: str = 'No documents'
    withdrawn: int = 0          # withdrawn files, counted for SCM and Admin only (GR-11)
    damaged_added: int = 0      # damage this receipt added, Finance work's meaning (B9)
    issue: object = None        # the Issue this receipt's damage photos were raised under
    href: object = None         # the receipt on the challan page; None if it would 403

    @property
    def is_imported(self):
        return self.receipt.kind == GOODS_RECEIPT_IMPORTED


@dataclass
class ChallanRow:
    challan: object
    pill: str
    tone: str
    receipts: list = field(default_factory=list)
    on_challan: str = ''        # B8: what the challan lists, for one with no receipt


@dataclass
class SiteGroup:
    project: object
    code: str
    place: str
    total: int
    received: int
    challans: list = field(default_factory=list)


@dataclass
class TenderGroup:
    key: object                 # Program pk, or None for the tab's own heading
    name: str
    total: int
    sites: list = field(default_factory=list)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _qty(value):
    """150.00 -> '150', 2.50 -> '2.5'."""
    return f'{value.normalize():f}' if value is not None else '—'


def _site_code(project):
    # Finance work's _site_code() rule: a RESCO site's own code, else the project id
    # (Residential sites have no site_code). Copied, not imported: it is private there.
    return project.site_code or project.project_id


def _person(profile):
    if profile is None:
        return '—'
    return profile.user.get_full_name() or profile.user.username


def _int_or_blank(raw):
    raw = (raw or '').strip()
    return raw if raw.isdigit() else ''


def _date_or_blank(raw):
    """A typed YYYY-MM-DD date, or '' — a bad value is dropped, never an error, so a
    mangled shared link still opens the page."""
    try:
        return date.fromisoformat((raw or '').strip()).isoformat()
    except ValueError:
        return ''


def _query(params, **changes):
    """The URL query for `params` with `changes`, blanks left out (payment_queue's
    _query_string shape), so every link carries exactly the filters that are set."""
    merged = {**params, **changes}
    return urlencode({k: v for k, v in merged.items() if v})


def receipt_href(challan, receipt):
    """The receipt on its challan page: the DC page with the receipt number, lowercased,
    as the anchor (the page sets id="{{ receipt.number|lower }}").

    A REBUILD of the link views_finance_work._receipt_rows() draws, not an import: that one
    is inline there, and GR-B1 (ruling P2) may not edit Finance work.
    tests_goods_received pins the two equal for the same receipt.
    """
    return (reverse('delivery_challan_detail', args=[challan.project.project_id, challan.pk])
            + '#' + (receipt.number or '').lower())


def _documents_line(counts):
    parts = []
    for doc_type, one, many in DOCUMENT_WORDS:
        n = counts.get(doc_type, 0)
        if n:
            parts.append(one if n == 1 else many.format(n=n))
    return ' · '.join(parts) if parts else 'No documents'


def _challan_pill(challan, has_receipt, today):
    """Ruling B7. The late pill is site_breakdown()'s overdue rule for one challan —
    status in DC_TO_CONFIRM_STATUSES and expected date before today (IST) — asked only of
    a challan with no GoodsReceipt at all. site_breakdown has no per-challan helper (it
    counts the rule in SQL), so its constant is imported and the condition repeated here."""
    expected = challan.expected_delivery_date
    if (not has_receipt and challan.status in DC_TO_CONFIRM_STATUSES
            and expected is not None and expected < today):
        return f'Not received · {(today - expected).days}d late', 'late'
    if challan.status == DeliveryChallan.EXPECTED:
        # No expected date: "Expected" alone (pre-flight ruling on B7).
        if expected is None:
            return 'Expected', 'grey'
        return f'Expected {expected.day} {expected:%b}', 'grey'
    return STATUS_PILLS.get(challan.status, (challan.status, 'grey'))


# ---------------------------------------------------------------------------
# Filters (ruling B5) — all in the URL
# ---------------------------------------------------------------------------

def read_params(data, tab_values):
    """The page's filters from the GET query, cleaned. An unknown tab falls back to the
    first shown tab (RESCO); tender and vendor are checked against their choices later."""
    tab = data.get('tab', '')
    if tab not in tab_values:
        tab = tab_values[0]
    return {
        'tab': tab,
        'q': (data.get('q', '') or '').strip()[:SEARCH_MAX],
        'tender': _int_or_blank(data.get('tender')) if tab == TENDER_TAB else '',
        # VND-1: a vendor's id, or "Other / TBD".
        'vendor': (VENDOR_TBD if data.get('vendor') == VENDOR_TBD
                   else _int_or_blank(data.get('vendor'))),
        'from': _date_or_blank(data.get('from')),
        'to': _date_or_blank(data.get('to')),
        'missing': '1' if data.get('missing') == '1' else '',
    }


def filtered_challans(base, params):
    """`base` (the tab's challans on live sites) cut by every filter, in the database."""
    qs = base
    if params['tender']:
        qs = qs.filter(project__program_id=int(params['tender']))
    if params['vendor'] == VENDOR_TBD:
        qs = qs.filter(vendor_tbd=True)
    elif params['vendor']:
        qs = qs.filter(vendor_id=int(params['vendor']))
    if params['from'] or params['to']:
        # A challan with at least one receipt dated in the range (B5).
        in_range = GoodsReceipt.objects.filter(challan=OuterRef('pk'))
        if params['from']:
            in_range = in_range.filter(receipt_date__gte=params['from'])
        if params['to']:
            in_range = in_range.filter(receipt_date__lte=params['to'])
        qs = qs.filter(Exists(in_range))
    if params['missing']:
        # "Not yet received": no GoodsReceipt of any kind on the challan.
        qs = qs.filter(~Exists(GoodsReceipt.objects.filter(challan=OuterRef('pk'))))
    q = params['q']
    if q:
        # Site code (a Residential site's code is its project id), challan number or a
        # receipt number on the challan; case-insensitive contains.
        qs = qs.filter(Q(project__site_code__icontains=q)
                       | Q(project__project_id__icontains=q)
                       | Q(dc_number__icontains=q)
                       | Exists(GoodsReceipt.objects.filter(challan=OuterRef('pk'),
                                                            number__icontains=q)))
    return qs


# ---------------------------------------------------------------------------
# The page's data
# ---------------------------------------------------------------------------

def _page_queryset(ordered):
    """The page's challans with everything the template reads, in a fixed number of
    queries (B13). .only() keeps every money column out of the SELECT (B10): Project
    carries contract_value, and nothing here may read it."""
    documents = (DeliveryChallanAttachment.objects
                 .only('pk', 'receipt_id', 'document_type', 'withdrawn_at'))
    photos = (DCLineDamagePhoto.objects.select_related('issue')
              .only('pk', 'receipt_id', 'issue__id', 'issue__title', 'issue__status',
                    'issue__raised_at')
              .order_by('pk'))
    receipts = (GoodsReceipt.objects.select_related('recorded_by__user')
                .order_by('receipt_date', 'pk')   # B4: oldest first, then number
                .prefetch_related(
                    Prefetch('lines', queryset=GoodsReceiptLine.objects.order_by('pk'),
                             to_attr='line_rows'),
                    Prefetch('documents', queryset=documents, to_attr='document_rows'),
                    Prefetch('damage_photos', queryset=photos, to_attr='photo_rows')))
    return (ordered.select_related('project__program', 'vendor')
            .only('dc_number', 'dc_date', 'expected_delivery_date', 'status',
                  'project__project_id', 'project__site_code', 'project__city',
                  'project__project_type', 'project__program__name', 'vendor__name',
                  # vendor_text reads both; left out, each TBD row would cost a query.
                  'vendor_tbd', 'vendor_tbd_name')
            .prefetch_related(
                Prefetch('line_items', queryset=DCLineItem.objects.only(
                    'pk', 'challan_id', 'item_description', 'ordered_quantity', 'unit')
                    .order_by('pk'), to_attr='dc_lines'),
                Prefetch('goods_receipts', queryset=receipts, to_attr='receipt_rows')))


def _receipt_row(user, challan, receipt, dc_readable):
    row = ReceiptRow(receipt=receipt, kind_label=receipt.get_kind_display(),
                     recorder=_person(receipt.recorded_by))
    for line in receipt.line_rows:
        before = line.received_before
        row.lines.append({
            'item': line.item_description,
            'unit': line.unit,
            'ordered': _qty(line.ordered_quantity),
            'received': _qty(line.received_after),
            # B9: "before → after" only when a before exists and differs.
            'before': _qty(before) if before is not None and before != line.received_after
                      else None,
            'short': line.received_after < line.ordered_quantity,
            # B9 ruling: the line's total damaged after this receipt.
            'damaged': line.damaged_after,
        })
        # B9 ruling: the "{n} damaged" line is the damage this receipt ADDED. An imported
        # line has no before, so all of its damage counts as added.
        row.damaged_added += max(line.damaged_after - (line.damaged_before or 0), 0)

    # GR-11: withdrawn files are counted only for SCM and Admin, the roles that see and
    # withdraw them (user_can_manage_dc_documents — role only, no query; the page's own
    # gate already admitted only portfolio-wide viewers). Everyone else is told nothing,
    # not even that one exists. Live documents are counted by type for everyone.
    counts = {}
    for document in receipt.document_rows:
        if document.withdrawn_at is None:
            counts[document.document_type] = counts.get(document.document_type, 0) + 1
        else:
            row.withdrawn += 1
    if not user_can_manage_dc_documents(user, challan.project):
        row.withdrawn = 0
    row.documents = _documents_line(counts)

    # B9 ruling: the Issue this receipt's damage photos were recorded under — open or
    # closed (not R4's open-only rule). The oldest if old data left two. A withdrawn photo
    # still names its Issue (ruling QG). Every viewer here may open it: issue_detail's
    # gate is user_can_view_project(), which every GOODS_RECEIVED_ROLES role passes for
    # every site (portfolio-wide), so no per-row check is needed.
    issues = [p.issue for p in receipt.photo_rows if p.issue is not None]
    if issues:
        row.issue = min(issues, key=lambda i: (i.raised_at, i.pk))

    # Ruling B2(b): the link only where it would open. user_has_dc_read_role() is the role
    # half of user_can_view_delivery_challan(); its project half (user_can_view_project)
    # is True for every site for every role this page admits, so the two answer the same
    # here — without the per-row query the project half would cost (coordinator lookup).
    # tests_goods_received pins the equality site by site.
    if dc_readable:
        row.href = receipt_href(challan, receipt)
    return row


def _challan_row(user, challan, today, dc_readable):
    receipts = challan.receipt_rows
    pill, tone = _challan_pill(challan, bool(receipts), today)
    row = ChallanRow(challan=challan, pill=pill, tone=tone)
    row.receipts = [_receipt_row(user, challan, r, dc_readable) for r in receipts]
    if not receipts:
        listed = ' · '.join(f'{line.item_description} × {_qty(line.ordered_quantity)}'
                            for line in challan.dc_lines)
        row.on_challan = listed or 'no lines'
    return row


def _group(rows, tab_label, site_counts, tender_counts):
    """Ruling B4 on one page's challans (already in order): tender → site → challan.
    Counts come from the whole filtered set (B12), not from this page."""
    tenders = []
    for row in rows:
        project = row.challan.project
        program = project.program
        key = program.pk if program is not None else None
        if not tenders or tenders[-1].key != key:
            tenders.append(TenderGroup(key=key, name=program.name if program else tab_label,
                                       total=tender_counts.get(key, 0)))
        sites = tenders[-1].sites
        if not sites or sites[-1].project.pk != project.pk:
            total, received = site_counts.get(project.pk, (0, 0))
            sites.append(SiteGroup(project=project, code=_site_code(project),
                                   place=project.city or '', total=total, received=received))
        sites[-1].challans.append(row)
    return tenders


def goods_received_context(user, data, today):
    """Everything the page renders, for `user` and the GET query `data`. Split from the
    view so tests can count its queries and read its rows without the base template's
    context processors."""
    # Every challan on a site that is not test, deleted or Cancelled (B3); Draft in.
    # CX-B2 answer 7: work-open, so a Completed site's deliveries stay on the register
    # (goods can still arrive and be received there, A5).
    live = DeliveryChallan.objects.filter(project__in=dashboard_not_cancelled_sites())

    # Q1 — every tab's count in one statement; CAPEX is drawn only when it has rows.
    counts = live.aggregate(**{value: Count('pk', filter=Q(project__project_type=value))
                               for value, _ in TABS})
    shown_tabs = [(value, label) for value, label in TABS
                  if value != 'CAPEX' or counts['CAPEX']]
    params = read_params(data, [value for value, _ in shown_tabs])
    tab = params['tab']
    base = live.filter(project__project_type=tab)

    # Q2, Q3 — the filter choices. An id in the URL that is not a choice is dropped, so a
    # stale shared link shows the whole tab rather than an unexplained empty page.
    tenders = list(live.filter(project__project_type=TENDER_TAB,
                               project__program__isnull=False)
                   .values_list('project__program_id', 'project__program__name')
                   .distinct().order_by('project__program__name', 'project__program_id'))
    vendors = list(base.filter(vendor__isnull=False)
                   .values_list('vendor_id', 'vendor__name')
                   .distinct().order_by('vendor__name', 'vendor_id'))
    if params['tender'] and int(params['tender']) not in {pk for pk, _ in tenders}:
        params['tender'] = ''
    # Other / TBD is always a choice, so that SCM can see when none are left.
    if (params['vendor'] not in ('', VENDOR_TBD)
            and int(params['vendor']) not in {pk for pk, _ in vendors}):
        params['vendor'] = ''

    filtered = filtered_challans(base, params)
    # B4 order: tender by name (the tab's own heading — no Program — last; the Program pk
    # keeps two same-named tenders apart), site by code, challan newest first.
    ordered = filtered.order_by(
        F('project__program__name').asc(nulls_last=True), 'project__program_id',
        Coalesce(NullIf('project__site_code', Value('')), 'project__project_id'),
        'project_id', '-dc_date', '-pk')

    # Q4, Q5-Q10 — the page and everything on it.
    page = Paginator(_page_queryset(ordered), PAGE_SIZE).get_page(data.get('page'))
    dc_readable = user_has_dc_read_role(user)
    rows = [_challan_row(user, challan, today, dc_readable) for challan in page.object_list]

    # Q11 — per-site counts over the whole filtered set (B12); tender totals summed from
    # it. order_by() clears DeliveryChallan's default ordering so it stays out of GROUP BY.
    site_counts, tender_counts = {}, {}
    for entry in (filtered.order_by().values('project_id', 'project__program_id')
                  .annotate(n=Count('pk'),
                            full=Count('pk', filter=Q(status=DeliveryChallan.RECEIVED)))):
        site_counts[entry['project_id']] = (entry['n'], entry['full'])
        key = entry['project__program_id']
        tender_counts[key] = tender_counts.get(key, 0) + entry['n']

    filtering = any(params[k] for k in ('q', 'tender', 'vendor', 'from', 'to', 'missing'))
    return {
        'params': params,
        'tab': tab,
        'tab_label': TAB_LABELS[tab],
        'tabs': [{'value': value, 'label': label, 'count': counts[value],
                  'active': value == tab,
                  # Switching tab keeps the search, vendor, dates and chip; drops the
                  # tender (RESCO only) and the page.
                  'url': '?' + _query(params, tab=value, tender='')}
                 for value, label in shown_tabs],
        'tender_tab': tab == TENDER_TAB,
        'tender_choices': tenders,
        'vendor_choices': vendors,
        'vendor_tbd_value': VENDOR_TBD,
        'groups': _group(rows, TAB_LABELS[tab], site_counts, tender_counts),
        'page': page,
        'shown': page.paginator.count,
        'filtering': filtering,
        'clear_url': '?' + _query({'tab': tab}),
        'missing_url': '?' + _query(params, missing='' if params['missing'] else '1'),
        'page_query': _query(params),
    }


@login_required
@never_cache
@require_safe
def goods_received(request):
    """
    The Goods received page (GR-B1): every delivery challan on a live site, one project
    type per tab, grouped tender → site → challan, with each GRN's quantities, documents,
    damage Issue and a link to the receipt. Read only: no form posts anywhere.
    Access: Finance, SCM, CEO, Admin and System Admin with an active login and profile
    (permissions.user_can_view_goods_received); everyone else gets the 403 page.
    GET only (require_safe). never_cache, so Back after opening a receipt never shows a
    page from before a receipt was recorded.
    """
    # Finance, SCM, CEO, Admin and System Admin read the whole portfolio's challans;
    # PM, Project Coordinator, Site Engineer, Design and BD are refused with the same 403
    # every wrong-role page gives, as is anyone deactivated (ruling B1).
    if not user_can_view_goods_received(request.user):
        return _forbidden(request)
    context = goods_received_context(request.user, request.GET, timezone.localdate())
    return render(request, 'projects/goods_received.html', context)
