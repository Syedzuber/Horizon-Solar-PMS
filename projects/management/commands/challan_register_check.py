"""
GR-A — print what exists today for finding, filtering and reconciling delivery challans
and goods receipts (GRNs), before the Challan & GRN register for Finance and SCM is
specified. Audit evidence only; no register is built here.

    python manage.py challan_register_check                  # safety + data + notify
    python manage.py challan_register_check --data --notify  # the production run
    python manage.py challan_register_check --access --indexes --perf   # local only

Sections:
    safety   always: database host/name, the SystemSettings email/WhatsApp switches,
             whether the ZeptoMail / Interakt keys are set (never their values)
    data     counts: challans by status / project type / site state, receipts by kind
             and ISO week, overdue, vendors and near-duplicate vendor names, PO reference
             filled and how many would match a PO/PI record, documents, damage
    notify   the grn_recorded email: channel state, active template version, named
             recipients, log rows by status in the last 30 days, the last 10 rows
    access   per role: active users, whether the DC page admits the role, how many
             challans the first active user of that role could open
    indexes  the indexes on the tables a register would read
    perf     query counts of the DC detail page and the Finance work page today, and of
             a sketch of the proposed register page (one page of 50 rows)

READ-ONLY. Everything runs inside one transaction that is rolled back at the end; on
Postgres it is also declared READ ONLY, so any write the code below might reach fails
instead of landing. Nothing is sent: no notify() call is made. --perf renders two pages
through RequestFactory (no login, so no login ActivityLog row, unlike the test Client).

Counts, usernames and vendor (company) names only: no prices, amounts, email addresses or
phone numbers are printed.
"""

import re
import time
from collections import Counter, defaultdict
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from projects.models import (
    GOODS_RECEIPT_CORRECTION, GOODS_RECEIPT_IMPORTED, GOODS_RECEIPT_KIND_CHOICES,
    GOODS_RECEIPT_RECEIPT, DCLineDamagePhoto, DCLineItem, DeliveryChallan,
    DeliveryChallanAttachment, GoodsReceipt, GoodsReceiptLine, Issue, NotificationLog,
    Project, SystemSettings, UserProfile, Vendor, VendorOrder,
)

EVENT = 'grn_recorded'
TOP_VENDORS = 30
WEEKS = 8
PAGE = 50

#: The roles section 2a of the audit asks about, in that order.
AUDIT_ROLES = ('Finance', 'SCM', 'CEO', 'Admin', 'System Admin', 'PM', 'Project Coordinator',
               'Design', 'Site Engineer', 'BD')

#: The tables a register would read, for --indexes.
REGISTER_TABLES = (DeliveryChallan, DCLineItem, GoodsReceipt, GoodsReceiptLine,
                   DeliveryChallanAttachment, DCLineDamagePhoto, Issue, Project, Vendor,
                   VendorOrder)

#: Words dropped for the looser vendor-name key (company-form noise, not identity).
_COMPANY_WORDS = re.compile(
    r'\b(pvt|private|ltd|limited|llp|co|company|corp|corporation|inc|india|the|and|m s|ms)\b')


def _strict_key(name):
    """The audit's own definition: lowercase, trimmed, punctuation and spaces removed."""
    return re.sub(r'[^a-z0-9]', '', (name or '').strip().lower())


def _loose_key(name):
    """A second, looser signal: the strict key after dropping company-form words, so
    'Waaree Energies Pvt. Ltd.' and 'Waaree Energies Limited' meet. Reported apart from
    the strict list, because it can also join two genuinely different companies."""
    text = re.sub(r'[^a-z0-9 ]', ' ', (name or '').lower())
    text = _COMPANY_WORDS.sub(' ', text)
    return re.sub(r'[^a-z0-9]', '', text)


def _ref_key(text):
    """A PO / PI reference compared loosely: case, spaces and punctuation ignored."""
    return re.sub(r'[^a-z0-9]', '', (text or '').lower())


class Command(BaseCommand):
    help = 'GR-A audit: print challan / goods-receipt register evidence (read-only).'

    def add_arguments(self, parser):
        parser.add_argument('--data', action='store_true', help='section 8 counts')
        parser.add_argument('--notify', action='store_true', help='grn_recorded email state')
        parser.add_argument('--access', action='store_true', help='who may open a challan')
        parser.add_argument('--indexes', action='store_true', help='indexes on register tables')
        parser.add_argument('--perf', action='store_true',
                            help='query counts of today\'s DC pages and the register sketch')

    def handle(self, *args, **options):
        chosen = [k for k in ('data', 'notify', 'access', 'indexes', 'perf') if options[k]]
        if not chosen:
            chosen = ['data', 'notify']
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

    # ------------------------------------------------------------------ data (section 8)

    def _data(self):
        today = timezone.localdate()
        dcs = DeliveryChallan.objects.all()

        self._h('DATA — challans')
        self.out(f'DCs total: {dcs.count()}')
        self._counts('By DC status:', dcs.values_list('status').annotate(n=Count('pk'))
                     .order_by('status'))
        self._counts('By project type:', dcs.values_list('project__project_type')
                     .annotate(n=Count('pk')).order_by('project__project_type'))
        self._counts('By project status:', dcs.values_list('project__status')
                     .annotate(n=Count('pk')).order_by('project__status'))
        self.out(f'On soft-deleted projects: {dcs.filter(project__is_deleted=True).count()}')
        self.out(f'On test projects (is_test): {dcs.filter(project__is_test=True).count()}')
        self.out(f'On Draft projects: {dcs.filter(project__status="Draft").count()}   '
                 f'on Cancelled: {dcs.filter(project__status="Cancelled").count()}')
        self.out('On live register scope (not deleted, not test, not Cancelled): '
                 f'{dcs.filter(project__is_deleted=False, project__is_test=False).exclude(project__status="Cancelled").count()}')
        self._counts('By tender (Program), top 15:',
                     dcs.values_list('project__program__name').annotate(n=Count('pk'))
                     .order_by('-n')[:15])
        self.out(f'DC lines total: {DCLineItem.objects.count()}   '
                 f'challans with no line: {dcs.filter(line_items__isnull=True).count()}')

        # DCs raised per ISO week, by created_at's IST date, to set beside receipts.
        start = today - timedelta(weeks=WEEKS)
        created = Counter()
        for moment in dcs.filter(created_at__date__gte=start).values_list('created_at', flat=True):
            created[timezone.localtime(moment).date().isocalendar()[:2]] += 1

        self._h('DATA — goods receipts')
        receipts = GoodsReceipt.objects.all()
        self.out(f'GoodsReceipts total: {receipts.count()}   lines: '
                 f'{GoodsReceiptLine.objects.count()}')
        self._counts('By kind:', receipts.values_list('kind').annotate(n=Count('pk'))
                     .order_by('kind'))
        weekly = defaultdict(Counter)
        for receipt_date, kind in receipts.filter(receipt_date__gte=start).values_list(
                'receipt_date', 'kind'):
            weekly[receipt_date.isocalendar()[:2]][kind] += 1
        self.out(f'Per ISO week (receipt_date), last {WEEKS} weeks; DCs created beside it:')
        self.out(f'  {"week":10} {"receipt":>8} {"correction":>11} {"imported":>9} {"DCs raised":>11}')
        week_start = today - timedelta(days=today.weekday())
        for back in range(WEEKS - 1, -1, -1):
            key = (week_start - timedelta(weeks=back)).isocalendar()[:2]
            k = weekly[key]
            self.out(f'  {key[0]}-W{key[1]:02d}   {k[GOODS_RECEIPT_RECEIPT]:>8} '
                     f'{k[GOODS_RECEIPT_CORRECTION]:>11} {k[GOODS_RECEIPT_IMPORTED]:>9} '
                     f'{created[key]:>11}')
        last = receipts.exclude(kind=GOODS_RECEIPT_IMPORTED).order_by('-created_at').first()
        self.out(f'Latest non-imported receipt created: '
                 f'{timezone.localtime(last.created_at):%d %b %Y %H:%M} ({last.number}, {last.kind})'
                 if last else 'Latest non-imported receipt: none')

        self._h('DATA — received vs not')
        has_receipt = Exists(GoodsReceipt.objects.filter(challan=OuterRef('pk')))
        has_live_receipt = Exists(GoodsReceipt.objects.filter(challan=OuterRef('pk'))
                                  .exclude(kind=GOODS_RECEIPT_IMPORTED))
        has_line_received = Exists(DCLineItem.objects.filter(challan=OuterRef('pk'),
                                                             received_quantity__isnull=False))
        annotated = dcs.annotate(r=has_receipt, lr=has_live_receipt, lq=has_line_received)
        self.out(f'DCs with any GoodsReceipt: {annotated.filter(r=True).count()}   none: '
                 f'{annotated.filter(r=False).count()}')
        self.out(f'DCs with a receipt that is not imported: {annotated.filter(lr=True).count()}')
        self.out(f'DCs with a line received_quantity set (the line truth): '
                 f'{annotated.filter(lq=True).count()}')
        self.out(f'  mismatch — line received but no GoodsReceipt: '
                 f'{annotated.filter(lq=True, r=False).count()}; '
                 f'GoodsReceipt but no line received: {annotated.filter(lq=False, r=True).count()}')
        past = annotated.filter(expected_delivery_date__lt=today)
        self.out(f'DCs past expected_delivery_date (before {today}): {past.count()}')
        self.out(f'  of those with NO GoodsReceipt at all: {past.filter(r=False).count()}')
        self.out(f'  of those still Expected/Partially Received (site_breakdown cut): '
                 f'{past.filter(status__in=[DeliveryChallan.EXPECTED, DeliveryChallan.PARTIALLY_RECEIVED]).count()}')
        self.out(f'  SCM "Overdue DCs" tile cut (Expected/Partial/Rejected, Active or In '
                 f'Progress, not deleted): '
                 f'{past.filter(status__in=[DeliveryChallan.EXPECTED, DeliveryChallan.PARTIALLY_RECEIVED, DeliveryChallan.REJECTED], project__is_deleted=False, project__status__in=["Active", "In Progress"]).count()}')
        self.out(f'DCs with no expected_delivery_date: '
                 f'{dcs.filter(expected_delivery_date__isnull=True).count()}')

        self._h('DATA — vendors')
        self.out('DeliveryChallan.vendor is a FOREIGN KEY to Vendor (nullable), so a DC '
                 'carries a vendor row, not a typed string.')
        self.out(f'DCs with a real vendor: {dcs.filter(vendor__isnull=False).count()}'
                 f'   Other / TBD: {dcs.filter(vendor_tbd=True).count()}'
                 f'   blank: {dcs.filter(vendor__isnull=True, vendor_tbd=False).count()}')
        top = (dcs.filter(vendor__isnull=False).values_list('vendor__pk', 'vendor__name')
               .annotate(n=Count('pk')).order_by('-n', 'vendor__name')[:TOP_VENDORS])
        self.out(f'Top {TOP_VENDORS} vendors on DCs (vendor pk, name, DCs):')
        for pk, name, n in top:
            self.out(f'  #{pk:<5} {name[:50]:50} {n}')
        self.out(f'Distinct vendors on DCs: {dcs.exclude(vendor__isnull=True).values("vendor").distinct().count()}'
                 f'   Vendor master rows: {Vendor.objects.count()} '
                 f'(active {Vendor.objects.filter(is_active=True).count()})')
        used_on_dc = set(dcs.exclude(vendor__isnull=True).values_list('vendor_id', flat=True))
        used_on_order = set(VendorOrder.objects.values_list('vendor_id', flat=True))
        for label, keyer in (('strict (lowercase, trimmed, punctuation removed)', _strict_key),
                             ('loose (also company-form words dropped)', _loose_key)):
            groups = defaultdict(list)
            for pk, name in Vendor.objects.values_list('pk', 'name'):
                groups[keyer(name)].append((pk, name))
            dupes = [g for g in groups.values() if len(g) > 1]
            self.out(f'Near-duplicate vendor groups in the master, {label}: {len(dupes)}')
            for group in sorted(dupes, key=lambda g: g[0][1].lower()):
                parts = ', '.join(
                    f'#{pk} "{name}"{" [DC]" if pk in used_on_dc else ""}'
                    f'{" [order]" if pk in used_on_order else ""}' for pk, name in group)
                self.out(f'  {parts}')

        self._h('DATA — PO reference / order link')
        self.out('No FK from DeliveryChallan or DCLineItem to VendorOrder exists; the only '
                 'link is the free-text DeliveryChallan.po_number.')
        filled = dcs.exclude(po_number='')
        self.out(f'DCs with po_number filled: {filled.count()}   empty: '
                 f'{dcs.filter(po_number="").count()}')
        # How many typed references would meet a PO/PI record if a later session matched
        # them — sizing only, nothing is linked.
        refs = defaultdict(set)
        ref_vendor = defaultdict(set)
        for pk, vendor_id, po, pi in VendorOrder.objects.values_list('pk', 'vendor_id',
                                                                    'po_number', 'pi_number'):
            for value in (po, pi):
                key = _ref_key(value)
                if key:
                    refs[key].add(pk)
                    ref_vendor[key].add(vendor_id)
        one = many = none = same_vendor = 0
        for vendor_id, po in filled.values_list('vendor_id', 'po_number'):
            hits = refs.get(_ref_key(po), set())
            if len(hits) == 1:
                one += 1
            elif hits:
                many += 1
            else:
                none += 1
            if hits and vendor_id in ref_vendor[_ref_key(po)]:
                same_vendor += 1
        self.out(f'  filled po_number matching one PO/PI record (loose compare): {one}; '
                 f'several: {many}; none: {none}; of the matches, same vendor: {same_vendor}')
        self.out(f'VendorOrders total: {VendorOrder.objects.count()}   with po_number: '
                 f'{VendorOrder.objects.exclude(po_number="").count()}   with pi_number: '
                 f'{VendorOrder.objects.exclude(pi_number="").count()}')

        self._h('DATA — documents, damage, packing-list match')
        attachments = DeliveryChallanAttachment.objects
        self.out(f'Challan-level documents (receipt NULL): '
                 f'{attachments.filter(receipt__isnull=True).count()} on '
                 f'{attachments.filter(receipt__isnull=True).values("challan").distinct().count()} DCs '
                 f'(withdrawn {attachments.filter(receipt__isnull=True, withdrawn_at__isnull=False).count()})')
        rec = receipts.annotate(
            doc=Exists(DeliveryChallanAttachment.objects.filter(receipt=OuterRef('pk'))),
            live_doc=Exists(DeliveryChallanAttachment.objects.filter(
                receipt=OuterRef('pk'), withdrawn_at__isnull=True)),
            image=Exists(DeliveryChallanAttachment.objects.filter(
                receipt=OuterRef('pk'), withdrawn_at__isnull=True, mime__startswith='image/')),
            photo=Exists(DCLineDamagePhoto.objects.filter(receipt=OuterRef('pk'))),
            # A line's damage went up in this receipt (finance_work's ruling 6 test).
            damaged=Exists(GoodsReceiptLine.objects.filter(receipt=OuterRef('pk')).filter(
                Q(damaged_before__isnull=True, damaged_after__gt=0)
                | Q(damaged_after__gt=F('damaged_before')))),
        )
        self.out(f'Receipts with at least one document (any): {rec.filter(doc=True).count()}   '
                 f'live: {rec.filter(live_doc=True).count()}')
        self._counts('  receipt documents by type:',
                     attachments.filter(receipt__isnull=False).values_list('document_type')
                     .annotate(n=Count('pk')).order_by('document_type'), indent='    ')
        self.out(f'Receipts with damage (a line\'s damaged count went up): '
                 f'{rec.filter(damaged=True).count()}   with a damage photo: '
                 f'{rec.filter(photo=True).count()}')
        self.out(f'DCs with any line damaged_quantity > 0: '
                 f'{dcs.filter(line_items__damaged_quantity__gt=0).distinct().count()}')
        self.out(f'DC-linked Issues: {Issue.objects.filter(delivery_challan__isnull=False).count()}'
                 f'   open (Open / In Progress): '
                 f'{Issue.objects.filter(delivery_challan__isnull=False, status__in=[Issue.OPEN, Issue.IN_PROGRESS]).count()}'
                 f'   with a damage photo (R4 damage Issue): '
                 f'{Issue.objects.filter(delivery_challan__isnull=False, damage_photos__isnull=False).distinct().count()}')
        self.out('Packing-list match (12 Nov ruling): NO FIELD EXISTS on GoodsReceipt, '
                 'GoodsReceiptLine or DeliveryChallanAttachment.')
        self.out(f'  nearest proxy, Finance work R14 "confirmed with photo" (SE receipt with a '
                 f'live image document or a damage photo): '
                 f'{rec.filter(kind=GOODS_RECEIPT_RECEIPT).filter(Q(image=True) | Q(photo=True)).count()}'
                 f' of {rec.filter(kind=GOODS_RECEIPT_RECEIPT).count()} SE receipts')

    # ------------------------------------------------------------------ notify (section 5)

    def _notify(self):
        # Imported here, not at the top: only this section needs the registry and the
        # notify helpers, and --data must run even if either fails to import. No cycle.
        from projects.models import (NotificationEventRecipient, NotificationEventSetting,
                                     NotificationEventSettingChange)
        from projects.notify import active_template, channel_is_active
        from projects.notify_registry import get_event

        self._h(f'NOTIFY — {EVENT}')
        event = get_event(EVENT)
        self.out(f'Registry: channels={event.channels}  default_state={event.default_state}  '
                 f'deferred={event.deferred}  named_recipients={event.named_recipients}')
        for channel in event.channels:
            setting = NotificationEventSetting.objects.filter(
                event_code=EVENT, channel=channel).select_related('changed_by__user').first()
            live = channel_is_active(event, channel)
            self.out(f'Channel {channel}: LIVE STATE = {"active" if live else "paused"}  '
                     f'(setting row: {"none, registry default applies" if setting is None else ("active" if setting.is_active else "paused") + " — changed " + timezone.localtime(setting.changed_at).strftime("%d %b %Y %H:%M") + " by " + setting.changed_by.user.username})')
            template = active_template(EVENT, channel)
            self.out(f'  active template: '
                     f'{"none — code default" if template is None else "v" + str(template.version_no) + " created " + timezone.localtime(template.created_at).strftime("%d %b %Y")}')
        changes = (NotificationEventSettingChange.objects.filter(event_code=EVENT)
                   .select_related('changed_by__user').order_by('changed_at'))
        self.out(f'State changes on record: {changes.count()}')
        for change in changes:
            self.out(f'  {timezone.localtime(change.changed_at):%d %b %Y %H:%M} {change.channel} '
                     f'{change.from_state} -> {change.to_state} by {change.changed_by.user.username}')
        settings_row = SystemSettings.objects.first()
        self.out(f'Email master switch (SystemSettings.email_enabled): '
                 f'{getattr(settings_row, "email_enabled", None)}')

        named = (NotificationEventRecipient.objects.filter(event_code=EVENT, removed_at__isnull=True)
                 .select_related('recipient__user').order_by('added_at'))
        self.out(f'Named recipients (active): {named.count()}')
        for row in named:
            p = row.recipient
            self.out(f'  {p.user.username:20} role={p.role:14} profile_active={p.is_active} '
                     f'login_active={p.user.is_active} email_notifications={p.email_notifications} '
                     f'has_email_address={bool(p.user.email)}')
        removed = NotificationEventRecipient.objects.filter(event_code=EVENT,
                                                            removed_at__isnull=False).count()
        self.out(f'Named recipients removed (history): {removed}')

        since = timezone.now() - timedelta(days=30)
        logs = NotificationLog.objects.filter(event_code=EVENT)
        self.out(f'{EVENT} log rows ever: {logs.count()}   last 30 days: '
                 f'{logs.filter(created_at__gte=since).count()}')
        self._counts('  last 30 days by channel/status:',
                     ((f'{c}/{s}', n) for c, s, n in logs.filter(created_at__gte=since)
                      .values_list('channel', 'status').annotate(n=Count('pk'))
                      .order_by('channel', 'status')), indent='    ')
        self.out('  last 10 rows (time IST, recipient, channel, status, delivery_status):')
        for row in logs.select_related('recipient__user').order_by('-created_at')[:10]:
            self.out(f'    {timezone.localtime(row.created_at):%d %b %Y %H:%M}  '
                     f'{row.recipient.user.username:20} {row.channel:8} {row.status:8} '
                     f'{row.delivery_status or "-"}')
        self.out(f'Non-imported receipts created in the last 30 days (each should fire once): '
                 f'{GoodsReceipt.objects.filter(created_at__gte=since).exclude(kind=GOODS_RECEIPT_IMPORTED).count()}')

    # ------------------------------------------------------------------ access (section 2)

    def _access(self):
        # Imported here: permissions imports models lazily itself; kept local to the one
        # section that asks it, matching _notify. No cycle either way.
        from projects.permissions import (user_can_view_delivery_challan,
                                          user_has_dc_read_role)

        self._h('ACCESS — who may open a challan (first active user per role)')
        projects = list(Project.objects.filter(delivery_challans__isnull=False,
                                               is_deleted=False).distinct())
        per_project = Counter(DeliveryChallan.objects.filter(project__is_deleted=False)
                              .values_list('project_id', flat=True))
        total = sum(per_project.values())
        self.out(f'Challans on non-deleted projects: {total} across {len(projects)} projects')
        for role in AUDIT_ROLES:
            active = UserProfile.objects.filter(role=role, is_active=True, user__is_active=True)
            user_profile = active.select_related('user').order_by('pk').first()
            if user_profile is None:
                self.out(f'  {role:20} active users=0')
                continue
            user = user_profile.user
            readable = sum(per_project[p.pk] for p in projects
                           if user_can_view_delivery_challan(user, p))
            self.out(f'  {role:20} active users={active.count():<3} sample={user.username:18} '
                     f'dc_read_role={user_has_dc_read_role(user)!s:5} '
                     f'challans it may open={readable}/{total}')

    # ------------------------------------------------------------------ indexes (section 6)

    def _indexes(self):
        self._h('INDEXES on register tables')
        with connection.cursor() as cursor:
            for model in REGISTER_TABLES:
                table = model._meta.db_table
                constraints = connection.introspection.get_constraints(cursor, table)
                self.out(table)
                for name, info in sorted(constraints.items()):
                    if not (info.get('index') or info.get('unique') or info.get('primary_key')):
                        continue
                    kind = ('pk' if info.get('primary_key') else
                            'unique' if info.get('unique') else 'index')
                    self.out(f'  {kind:6} {",".join(info["columns"] or []):45} {name}')

    # ------------------------------------------------------------------ perf (section 6)

    def _render(self, view, path, user, **kwargs):
        """Call `view` as `user` through RequestFactory and return (status, queries, ms).
        No login (so no login ActivityLog row) and a throwaway in-memory session."""
        # Imported here: test and session machinery is only wanted by --perf. No cycle.
        from django.contrib.sessions.backends.db import SessionStore
        from django.test import RequestFactory
        from django.urls import resolve

        request = RequestFactory().get(path, SERVER_NAME='localhost')
        request.user = user
        request.session = SessionStore()
        request.resolver_match = resolve(path)
        with CaptureQueriesContext(connection) as queries:
            started = time.perf_counter()
            response = view(request, **kwargs)
            if hasattr(response, 'render'):
                response.render()
            elapsed = (time.perf_counter() - started) * 1000
        return response.status_code, len(queries), elapsed

    def _perf(self):
        # Imported here: only --perf calls the views. No cycle (views import models only).
        from django.urls import reverse

        from projects.views import delivery_challan_detail
        from projects.views_finance_work import finance_work

        self._h('PERF — today\'s DC pages (RequestFactory, read-only transaction)')
        # The heaviest challan: most receipt lines, then most DC lines.
        challan = (DeliveryChallan.objects.filter(project__is_deleted=False)
                   .annotate(rl=Count('goods_receipts__lines', distinct=True),
                             dl=Count('line_items', distinct=True))
                   .order_by('-rl', '-dl').select_related('project').first())
        users = {}
        for role in ('SCM', 'Finance', 'Admin'):
            profile = (UserProfile.objects.filter(role=role, is_active=True, user__is_active=True)
                       .select_related('user').order_by('pk').first())
            if profile:
                users[role] = profile.user
        if challan is None:
            self.out('No challan to measure.')
        else:
            path = reverse('delivery_challan_detail', args=[challan.project.project_id, challan.pk])
            self.out(f'delivery_challan_detail on DC pk={challan.pk} ({challan.project.project_id}, '
                     f'{challan.dl} DC lines, {challan.rl} receipt lines)')
            for role, user in users.items():
                status, n, ms = self._render(delivery_challan_detail, path, user,
                                             project_id=challan.project.project_id,
                                             dc_id=challan.pk)
                self.out(f'  as {role:8} ({user.username}): HTTP {status}, {n} queries, {ms:.0f} ms')
        if 'Finance' in users:
            status, n, ms = self._render(finance_work, reverse('finance_work'), users['Finance'])
            self.out(f'finance_work as Finance: HTTP {status}, {n} queries, {ms:.0f} ms')

        self._h('PERF — sketch of the proposed register page (NOT a view; page 1, 50 rows)')
        today = timezone.localdate()
        live_receipt = GoodsReceipt.objects.filter(challan=OuterRef('pk'))
        base = (DeliveryChallan.objects
                .filter(project__is_deleted=False, project__is_test=False)
                .exclude(project__status='Cancelled'))
        with CaptureQueriesContext(connection) as queries:
            started = time.perf_counter()
            total = base.count()                                              # 1: pager count
            page = list(
                base.select_related('project', 'project__program', 'vendor')
                .annotate(
                    receipt_count=Subquery(live_receipt.order_by().values('challan')
                                           .annotate(n=Count('pk')).values('n')[:1]),
                    last_receipt=Subquery(live_receipt.order_by('-receipt_date', '-pk')
                                          .values('receipt_date')[:1]),
                    damaged=Exists(DCLineItem.objects.filter(challan=OuterRef('pk'),
                                                             damaged_quantity__gt=0)),
                    open_damage_issue=Exists(Issue.objects.filter(
                        delivery_challan=OuterRef('pk'),
                        status__in=[Issue.OPEN, Issue.IN_PROGRESS],
                        damage_photos__isnull=False)),
                    has_documents=Exists(DeliveryChallanAttachment.objects.filter(
                        challan=OuterRef('pk'), withdrawn_at__isnull=True)),
                    overdue=Q(expected_delivery_date__lt=today)
                    & ~Exists(live_receipt),
                )
                .order_by('-dc_date', '-pk')[:PAGE])                          # 2: the page
            ids = [c.pk for c in page]
            lines = list(DCLineItem.objects.filter(challan_id__in=ids)
                         .values_list('challan_id', 'boq_category', 'ordered_quantity',
                                      'received_quantity', 'damaged_quantity'))  # 3: lines
            grns = list(GoodsReceipt.objects.filter(challan_id__in=ids)
                        .values_list('challan_id', 'number', 'kind', 'receipt_date'))  # 4: GRNs
            elapsed = (time.perf_counter() - started) * 1000
        self.out(f'rows in scope: {total}; page rows: {len(page)}; lines: {len(lines)}; '
                 f'receipts: {len(grns)}')
        self.out(f'queries: {len(queries)}  ({elapsed:.0f} ms) — fixed whatever the row count')
        for i, q in enumerate(queries, 1):
            self.out(f'  [{i}] {q["sql"][:160]}...')
