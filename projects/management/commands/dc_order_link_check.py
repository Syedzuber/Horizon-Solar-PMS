"""
DCO-A — print what exists today for letting a delivery challan name the vendor order
(PO/PI record) it delivers against (Session 6). Audit evidence only; no link is built.

    python manage.py dc_order_link_check                      # every section
    python manage.py dc_order_link_check --usage              # are orders in PMS at all?
    python manage.py dc_order_link_check --usage --shape --picker --backfill

Sections:
    safety    always: database host/name, the SystemSettings email/WhatsApp switches,
              whether the ZeptoMail / Interakt keys are set (never their values)
    usage     the gate: VendorOrders per ISO week beside DeliveryChallans, by project
              type, vendor, children (lines, sites, programs, documents by type), who
              records them; PaymentRequests by status and by what they belong to; DCs
              whose vendor has an order
    shape     what the link options would meet: orders spanning several sites / tenders,
              line quantities filled or not, vendors holding two or more orders on one
              site or tender (a dispatch that could be against either)
    picker    the PROPOSED candidate query for a challan (same vendor; the order's sites
              or tenders include the challan's site or its tender; newest first), its SQL,
              and its result count for three challans
    backfill  DCs with po_number text and whether any matches a VendorOrder po_number /
              pi_number (case, spaces and punctuation ignored), same vendor or not

READ-ONLY. Everything runs inside one transaction that is rolled back at the end; on
Postgres it is also declared READ ONLY, so any write the code below might reach fails
instead of landing. Nothing is sent.

Counts, usernames, vendor (company) names, site codes and PO/PI numbers only. NO MONEY:
no order total, line amount, payment amount, paid or balance is printed — only whether a
line's amount is filled.
"""

import re
from collections import Counter, defaultdict
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.db.models import Count, Q
from django.utils import timezone

from projects.models import (
    VENDOR_ORDER_DOC_TYPE_CHOICES, DeliveryChallan, PaymentRequest, SystemSettings,
    VendorOrder, VendorOrderDocument, VendorOrderLine, VendorOrderProgram, VendorOrderSite,
)

TOP_VENDORS = 15
PICKER_SAMPLES = 3


def _ref_key(text):
    """A PO / PI reference compared loosely: case, spaces and punctuation ignored."""
    return re.sub(r'[^a-z0-9]', '', (text or '').lower())


def _week(day):
    """'2026-W47' for a date — the ISO week the per-week tables are keyed on."""
    year, week, _ = day.isocalendar()
    return f'{year}-W{week:02d}'


def candidate_orders(challan):
    """THE PROPOSED PICKER QUERY (not used by any page): the challan's vendor's orders
    whose scope includes the challan's site, or its tender either as a ticked program or
    through one of the order's sites, newest first. A challan with no vendor has none.

    distinct() because the three arms are to-many joins, so one order could otherwise
    come back once per matching site or program row."""
    if challan.vendor_id is None:
        return VendorOrder.objects.none()
    scope = Q(sites__project_id=challan.project_id)
    program_id = challan.project.program_id
    if program_id is not None:
        # Residential sites never have a program (Project._validate_program_link), so
        # this arm exists only for RESCO / CAPEX challans.
        scope |= Q(programs__program_id=program_id) | Q(sites__project__program_id=program_id)
    return (VendorOrder.objects.filter(vendor_id=challan.vendor_id).filter(scope)
            .distinct().order_by('-created_at', '-pk'))


class Command(BaseCommand):
    help = 'DCO-A audit: print DC → vendor order link evidence (read-only).'

    def add_arguments(self, parser):
        parser.add_argument('--usage', action='store_true', help='are orders recorded in PMS')
        parser.add_argument('--shape', action='store_true', help='what each link option meets')
        parser.add_argument('--picker', action='store_true', help='proposed candidate query')
        parser.add_argument('--backfill', action='store_true', help='po_number text matches')

    def handle(self, *args, **options):
        chosen = [k for k in ('usage', 'shape', 'picker', 'backfill') if options[k]]
        if not chosen:
            chosen = ['usage', 'shape', 'picker', 'backfill']
        self.out = self.stdout.write
        # One transaction for the whole run, rolled back at the end whatever happens. On
        # Postgres it is READ ONLY as well, so a write anywhere below raises instead of
        # landing; SQLite has no such statement and relies on the rollback alone.
        with transaction.atomic():
            if connection.vendor == 'postgresql':
                with connection.cursor() as cursor:
                    cursor.execute('SET TRANSACTION READ ONLY')
            try:
                self._safety()
                for section in chosen:
                    getattr(self, f'_{section}')()
            finally:
                transaction.set_rollback(True)

    # ------------------------------------------------------------------ helpers

    def _h(self, title):
        self.out('')
        self.out('=' * 78)
        self.out(title)
        self.out('=' * 78)

    def _counts(self, label, pairs, indent='  '):
        self.out(label)
        rows = list(pairs)
        if not rows:
            self.out(f'{indent}(none)')
        for key, n in rows:
            self.out(f'{indent}{str(key):40} {n}')

    # ------------------------------------------------------------------ safety

    def _safety(self):
        self._h('SAFETY')
        db = settings.DATABASES['default']
        self.out(f'DB vendor: {connection.vendor}   host: {db.get("HOST") or "(local socket)"}'
                 f'   name: {db.get("NAME")}')
        row = SystemSettings.objects.first()
        if row is None:
            self.out('SystemSettings: no row')
        else:
            self.out(f'SystemSettings.email_enabled    = {row.email_enabled}')
            self.out(f'SystemSettings.whatsapp_enabled = {row.whatsapp_enabled}')
        self.out(f'ZEPTOMAIL_API_KEY set: {bool(getattr(settings, "ZEPTOMAIL_API_KEY", ""))}')
        self.out(f'INTERAKT_API_KEY set:  {bool(getattr(settings, "INTERAKT_API_KEY", ""))}')
        self.out('This command sends nothing and writes nothing (read-only transaction, '
                 'rolled back).')

    # ------------------------------------------------------------------ usage (section 1)

    def _usage(self):
        orders = VendorOrder.objects.all()
        dcs = DeliveryChallan.objects.all()

        self._h('USAGE — are vendor orders recorded in PMS?')
        total = orders.count()
        self.out(f'VendorOrders total: {total}')
        first_order = orders.order_by('created_at').values_list('created_at', flat=True).first()
        last_order = orders.order_by('-created_at').values_list('created_at', flat=True).first()
        self.out(f'First recorded: {timezone.localtime(first_order):%d %b %Y %H:%M} IST   '
                 f'latest: {timezone.localtime(last_order):%d %b %Y %H:%M} IST'
                 if first_order else 'First recorded: never')
        self._counts('By project_type:', orders.values_list('project_type')
                     .annotate(n=Count('pk')).order_by('project_type'))
        self._counts(f'By vendor (top {TOP_VENDORS}):',
                     orders.values_list('vendor__name').annotate(n=Count('pk'))
                     .order_by('-n', 'vendor__name')[:TOP_VENDORS])
        self.out(f'Orders with >=1 line:    {orders.filter(lines__isnull=False).distinct().count()}')
        self.out(f'Orders with >=1 site:    {orders.filter(sites__isnull=False).distinct().count()}')
        self.out(f'Orders with >=1 program: {orders.filter(programs__isnull=False).distinct().count()}')
        for value, label in VENDOR_ORDER_DOC_TYPE_CHOICES:
            self.out(f'Orders with >=1 {label:17} document: '
                     f'{orders.filter(documents__doc_type=value).distinct().count()}')
        self.out(f'Orders with a po_number: {orders.exclude(po_number="").count()}   '
                 f'with a pi_number: {orders.exclude(pi_number="").count()}')
        self._counts('Orders by created_by (username):',
                     orders.values_list('created_by__user__username').annotate(n=Count('pk'))
                     .order_by('-n'))

        payments = PaymentRequest.objects.all()
        self.out('')
        self.out(f'PaymentRequests total: {payments.count()}   on an order: '
                 f'{payments.filter(vendor_order__isnull=False).count()}   on a contractor '
                 f'bill: {payments.filter(contractor_bill__isnull=False).count()}')
        self._counts('  by status (order payments):',
                     payments.filter(vendor_order__isnull=False).values_list('status')
                     .annotate(n=Count('pk')).order_by('status'), indent='    ')
        self._counts('  by status (bill payments):',
                     payments.filter(contractor_bill__isnull=False).values_list('status')
                     .annotate(n=Count('pk')).order_by('status'), indent='    ')
        self._counts('  order payments by requested_by (username):',
                     payments.filter(vendor_order__isnull=False)
                     .values_list('requested_by__username').annotate(n=Count('pk'))
                     .order_by('-n'), indent='    ')

        # Orders and challans per ISO week, from the earlier of the two first dates, so
        # the two series read side by side.
        first_dc = dcs.order_by('created_at').values_list('created_at', flat=True).first()
        starts = [m for m in (first_order, first_dc) if m is not None]
        self.out('')
        if starts:
            start = timezone.localtime(min(starts)).date()
            per_order = Counter(_week(timezone.localtime(m).date())
                                for m in orders.values_list('created_at', flat=True))
            per_dc = Counter(_week(timezone.localtime(m).date())
                             for m in dcs.values_list('created_at', flat=True))
            self.out('Per ISO week (created_at, IST): orders recorded vs challans raised')
            self.out(f'  {"week":10} {"orders":>7} {"DCs":>5}')
            day = start - timedelta(days=start.weekday())
            today = timezone.localdate()
            while day <= today:
                key = _week(day)
                self.out(f'  {key:10} {per_order[key]:>7} {per_dc[key]:>5}')
                day += timedelta(weeks=1)

        vendors_with_orders = set(orders.values_list('vendor_id', flat=True))
        self.out('')
        self.out(f'DCs total: {dcs.count()}   whose vendor has >=1 VendorOrder: '
                 f'{dcs.filter(vendor_id__in=vendors_with_orders).count()}')
        covered = sum(1 for c in dcs.select_related('project') if candidate_orders(c).exists())
        self.out(f'DCs with >=1 candidate under the proposed picker (vendor + site/tender): '
                 f'{covered}')

    # ------------------------------------------------------------------ shape (section 3)

    def _shape(self):
        self._h('SHAPE — what each link option would meet')
        orders = VendorOrder.objects.annotate(
            n_sites=Count('sites', distinct=True), n_programs=Count('programs', distinct=True))
        site_bands = Counter(min(n, 2) for n in orders.values_list('n_sites', flat=True))
        program_bands = Counter(min(n, 2) for n in orders.values_list('n_programs', flat=True))
        self.out(f'Orders by site count:    0: {site_bands[0]}   1: {site_bands[1]}   '
                 f'2+: {site_bands[2]}')
        self.out(f'Orders by ticked tender: 0: {program_bands[0]}   1: {program_bands[1]}   '
                 f'2+: {program_bands[2]}')
        # Tenders an order touches either way: ticked, or through a site's program.
        tenders = defaultdict(set)
        for order_id, program_id in VendorOrderProgram.objects.values_list('order_id',
                                                                          'program_id'):
            tenders[order_id].add(program_id)
        for order_id, program_id in VendorOrderSite.objects.filter(
                project__program__isnull=False).values_list('order_id', 'project__program_id'):
            tenders[order_id].add(program_id)
        self.out(f'Orders touching 2+ tenders (ticked or via sites): '
                 f'{sum(1 for s in tenders.values() if len(s) > 1)}')

        lines = VendorOrderLine.objects
        self.out(f'VendorOrderLines total: {lines.count()}')
        self.out(f'  quantity set: {lines.filter(quantity__isnull=False).count()}   '
                 f'null: {lines.filter(quantity__isnull=True).count()}')
        self.out(f'  amount set (count only): {lines.filter(amount__isnull=False).count()}   '
                 f'null: {lines.filter(amount__isnull=True).count()}')
        self.out(f'  item_master set: {lines.filter(item_master__isnull=False).count()}   '
                 f'boq_item set: {lines.filter(boq_item__isnull=False).count()}')
        self._counts('  lines with quantity set / total, by order project_type:',
                     ((t, f'{q}/{n}') for t, n, q in lines.values_list('order__project_type')
                      .annotate(n=Count('pk'), q=Count('pk', filter=Q(quantity__isnull=False)))
                      .order_by('order__project_type')), indent='    ')
        self._counts('  item_category on order lines vs DC line categories (top 12):',
                     lines.values_list('item_category').annotate(n=Count('pk'))
                     .order_by('-n')[:12], indent='    ')

        # A dispatch that could be against two orders: one vendor holding 2+ orders whose
        # scope includes the same site (or the same tender).
        per_site = Counter(VendorOrderSite.objects.values_list('order__vendor_id', 'project_id'))
        self.out(f'(vendor, site) pairs with 2+ orders: '
                 f'{sum(1 for n in per_site.values() if n > 1)}')
        vendor_of = dict(VendorOrder.objects.values_list('pk', 'vendor_id'))
        per_tender = Counter((vendor_of[order_id], program_id)
                             for order_id, s in tenders.items() for program_id in s)
        self.out(f'(vendor, tender) pairs with 2+ orders: '
                 f'{sum(1 for n in per_tender.values() if n > 1)}')
        ambiguous = sum(1 for c in DeliveryChallan.objects.select_related('project')
                        if candidate_orders(c).count() > 1)
        self.out(f'DCs the proposed picker would offer 2+ candidates for: {ambiguous}')
        same_day = Counter(DeliveryChallan.objects.values_list('vendor_id', 'project_id',
                                                               'dc_date'))
        self.out(f'(vendor, site, dc_date) with 2+ challans (one dispatch split, or two '
                 f'deliveries): {sum(1 for n in same_day.values() if n > 1)}')

    # ------------------------------------------------------------------ picker (section 4)

    def _picker(self):
        self._h('PICKER — proposed candidate query (not used by any page)')
        # Three samples that exercise both arms when the data allows: a RESCO challan
        # (program arm), a Residential one (site arm only), then the newest other.
        dcs = DeliveryChallan.objects.select_related('project', 'project__program', 'vendor')
        samples = []
        for flt in (Q(project__project_type='OPEX'), Q(project__project_type='Residential'),
                    Q()):
            row = dcs.filter(flt).exclude(pk__in=[s.pk for s in samples]).order_by('-pk').first()
            if row is not None:
                samples.append(row)
        if not samples:
            self.out('No challan to sample.')
            return
        # A challan with no vendor has no candidates, so there is no SQL to print for it, and
        # asking raises EmptyResultSet. VND-1 made that common: Other / TBD has no vendor.
        shown = next((s for s in samples if s.vendor_id is not None), None)
        if shown is not None:
            self.out(f'SQL for DC pk={shown.pk}:')
            self.out(f'  {candidate_orders(shown).query}')
        for challan in samples[:PICKER_SAMPLES]:
            candidates = list(candidate_orders(challan)[:10])
            vendor_only = (VendorOrder.objects.filter(vendor_id=challan.vendor_id).count()
                           if challan.vendor_id else 0)
            tender = challan.project.program.name if challan.project.program else '(none)'
            self.out(f'DC pk={challan.pk} {challan.dc_number!r} on {challan.project.project_id} '
                     f'({challan.project.project_type}, tender {tender}), vendor '
                     f'{challan.vendor_text or "(none)"}: '
                     f'{len(candidates)} candidate(s); the vendor holds {vendor_only} order(s) '
                     f'in all')
            for order in candidates:
                self.out(f'    order #{order.pk} PO {order.po_number or "—"} PI '
                         f'{order.pi_number or "—"} recorded '
                         f'{timezone.localtime(order.created_at):%d %b %Y}')

    # ------------------------------------------------------------------ backfill (section 7)

    def _backfill(self):
        self._h('BACKFILL — po_number text against PO/PI records')
        dcs = DeliveryChallan.objects.select_related('project', 'vendor')
        filled = dcs.exclude(po_number='')
        self.out(f'DCs with po_number filled: {filled.count()} of {dcs.count()}')
        refs = defaultdict(list)
        for order in VendorOrder.objects.select_related('vendor'):
            for field in ('po_number', 'pi_number'):
                key = _ref_key(getattr(order, field))
                if key:
                    refs[key].append((order, field))
        same = other = none = 0
        for challan in filled:
            hits = refs.get(_ref_key(challan.po_number), [])
            same_vendor = [(o, f) for o, f in hits if o.vendor_id == challan.vendor_id]
            if same_vendor:
                same += 1
            elif hits:
                other += 1
            else:
                none += 1
            for order, field in hits:
                self.out(f'  DC pk={challan.pk} {challan.dc_number!r} '
                         f'({challan.project.project_id}) po_number={challan.po_number!r} '
                         f'-> order #{order.pk} {field}={getattr(order, field)!r} '
                         f'{"same vendor" if order.vendor_id == challan.vendor_id else "OTHER vendor"}')
        self.out(f'Matches, same vendor: {same}   other vendor only: {other}   no match: {none}')
        self.out(f'Order documents of type PO/PI with no po_number/pi_number on the order: '
                 f'{VendorOrderDocument.objects.filter(doc_type__in=["po", "pi"], order__po_number="", order__pi_number="").values("order").distinct().count()}')
