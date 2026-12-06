"""
seed_om_equipment_test_sites — OM-R-B2 walk data: three Residential TEST sites for the
equipment register, on a LOCAL database only. `--teardown` removes what it made.

    A  "O&M B2 TEST A"  Active, Plant Commissioning Done, no handover   (candidate; the walk
                        records and withdraws its handover)
    B  "O&M B2 TEST B"  Active, Plant Commissioning Done, no handover   (candidate; control)
    C  "O&M B2 TEST C"  Active, nothing Done                            (not a candidate:
                                                                         register read-only)

Every site is is_test=True (hidden from the CEO dashboard). NOTE: the O&M candidate rule
ignores is_test (SECONDARY_FINDINGS, OM-R-B2), so A and B appear in /om/residential/.

The sites are managed by a seed-made PM, "om_b2_test_pm" (no usable password), so no real
person's dashboard gains them; the walk logs in as that PM. Phases and tasks come from the
ACTIVE Residential template through utils.attach_residential_template(), as activation does;
the ledger row is written with notify=False and the payment milestones activation also adds
are not made (the register does not read them). Plant Commissioning is set Done directly —
seed data, not a person's click.

OM-R-B3a adds two Site Engineers who hold no task anywhere, "om_b3a_test_se1" and
"om_b3a_test_se2" (no usable password), for the ticket walk: assigned a ticket on site A
they must reach the ticket pages and nothing else. The normal seed makes them;
`--ticket-ses` makes only them (idempotent), for a checkout whose sites already exist.
`--teardown` also removes every ticket, event and photo on the test sites, the photos'
storage objects (after the database commit) and the two engineers.

OM-R-B6a gives A and B an active handover with an AMC, as plain rows (answer Q2 (a)):
A a complimentary AMC 1 Jan 2026 - 31 Dec 2027, B a paid AMC 1 Dec 2026 - 30 Nov 2027;
C keeps none (and is no candidate). Their two "files" are OBVIOUSLY FAKE placeholders
(bucket and path "seed-placeholder/...", nothing in storage), so the handover file links
on these test sites do not open; the Customer Handover task is set Done directly, as
seed data, like Plant Commissioning. The normal seed makes them; `--amc` makes only them
(idempotent: a site that already has an active handover is left as it is), for a
checkout whose sites already exist. `--teardown` also removes the sites' schedule lines,
visit slots and schedule events.

OM-R-B6b (answer 3): `--confirm-checklist` confirms the company-wide O&M checklist on the
LOCAL database so the visit walk can start a visit — one 'confirmed' checklist event,
written as the O&M head "sayan" (the seed PM if that login does not exist) with the note
"seed_om_equipment_test_sites" as its marker. It does nothing if the checklist is already
confirmed. Run it only after the walk has seen the "checklist not confirmed" refusal
(B6b-P3). `--teardown` also removes every visit on the test sites (photos, answer history,
notes, points, the visit), the photos' storage objects (after the database commit), and
the confirmation event ONLY if it carries the marker — a checklist someone confirmed by
hand is left confirmed.

REFUSES TO RUN unless the database host is local (_demo_support.database_is_local) AND the
database name starts with "solarpms_" (the production database is neither), and while the
email or WhatsApp master switch is on (the local .env carries live keys).
"""

from datetime import date

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import ProtectedError
from django.utils import timezone

from projects.management.commands._demo_support import (
    database_host, database_is_local, database_name, print_db_banner,
)

SEED_PREFIX = 'O&M B2 TEST'
SEED_PM_USERNAME = 'om_b2_test_pm'
SEED_SE_USERNAMES = ('om_b3a_test_se1', 'om_b3a_test_se2')   # OM-R-B3a ticket walk
DB_NAME_PREFIX = 'solarpms_'
#: OM-R-B6a: (letter, AMC type, start, end, commissioning date) for the seeded handovers.
AMC_SEED = (
    ('A', 'complimentary', date(2026, 1, 1), date(2027, 12, 31), date(2025, 12, 20)),
    ('B', 'paid', date(2026, 12, 1), date(2027, 11, 30), date(2026, 11, 25)),
)
#: OM-R-B6b (answer 3): the note on the seed's checklist confirmation; teardown removes
#: only the confirmation that carries it.
CONFIRM_MARKER = 'seed_om_equipment_test_sites'
#: OM-R-B6b: the local O&M head the confirmation is written as (seed PM if missing).
CONFIRM_AS_USERNAME = 'sayan'
#: OM-R-B6a: the obviously fake file location on seeded handovers (answer Q2 (a)).
PLACEHOLDER_BUCKET = 'seed-placeholder'
SITES = (
    # (letter, PC Done, dc_capacity_kw)
    ('A', True, '16.35'),   # 30 x 545 Wp = 16.35 kWp: the walk's upload "matches"
    ('B', True, '5.00'),
    ('C', False, None),     # "DC capacity not set"
)


class Command(BaseCommand):
    help = 'OM-R-B2: three Residential test sites for the equipment register (local only).'

    def add_arguments(self, parser):
        parser.add_argument('--teardown', action='store_true',
                            help='Remove the sites, their O&M rows, the seed PM and SEs.')
        parser.add_argument('--amc', action='store_true',
                            help='OM-R-B6a: only give sites A and B their AMC handovers '
                                 '(idempotent).')
        parser.add_argument('--ticket-ses', action='store_true',
                            help='OM-R-B3a: only make the two test Site Engineers '
                                 '(idempotent).')
        parser.add_argument('--confirm-checklist', action='store_true',
                            help='OM-R-B6b: only confirm the O&M checklist locally, marked '
                                 'for teardown (idempotent).')

    def _refuse_unless_safe(self):
        reasons = []
        if not database_is_local():
            reasons.append(f'database host {database_host()!r} is not local')
        if not str(database_name()).startswith(DB_NAME_PREFIX):
            reasons.append(f'database name {database_name()!r} does not start with '
                           f'{DB_NAME_PREFIX!r}')
        # Lazy import: models are loaded only after the database checks above have run,
        # so a refused run touches nothing; not a circular-import workaround.
        from projects.models import SystemSettings
        if not reasons:
            switches = SystemSettings.get()
            if switches.email_enabled or switches.whatsapp_enabled:
                reasons.append('the email or WhatsApp master switch is on — turn both off '
                               'first (the local .env has live keys)')
        if reasons:
            raise CommandError('REFUSING TO RUN: ' + '; '.join(reasons) + '.')

    def handle(self, *args, **options):
        print_db_banner(self)
        self._refuse_unless_safe()
        if options['teardown']:
            self._teardown()
        elif options['ticket_ses']:
            with transaction.atomic():
                self._seed_ticket_ses()
        elif options['amc']:
            with transaction.atomic():
                self._seed_amc()
        elif options['confirm_checklist']:
            with transaction.atomic():
                self._confirm_checklist()
        else:
            self._seed()

    def _seed_ticket_ses(self):
        """OM-R-B3a: the two test Site Engineers, made or re-activated. They hold no task,
        so a ticket assigned to one is their ONLY link to a site (answer Q1 (c))."""
        for n, username in enumerate(SEED_SE_USERNAMES, start=1):
            user, _ = User.objects.get_or_create(
                username=username,
                defaults={'first_name': 'O&M B3a', 'last_name': f'Test SE {n}',
                          'email': f'{username.replace("_", "-")}@example.invalid'})
            user.set_unusable_password()
            user.is_active = True  # an earlier teardown may have switched it off
            user.save()
            se = user.profile  # made by the post_save signal on User
            se.role, se.is_active = 'Site Engineer', True
            se.save()
            self.stdout.write(f'  Site Engineer {username} (profile {se.pk})')

    def _seed_amc(self):
        """OM-R-B6a: an active handover with an AMC on sites A and B (answer Q2 (a)) —
        plain rows with placeholder files, recorded by the seed PM, and their Customer
        Handover task set Done. A site that already has an active handover keeps it."""
        # Lazy import, as above.
        from projects.models import ResidentialHandover, Task
        sites = {p.customer_name.rsplit(' ', 1)[-1]: p for p in self._sites()}
        pm = User.objects.get(username=SEED_PM_USERNAME).profile
        for letter, amc_type, start, end, commissioned in AMC_SEED:
            project = sites.get(letter)
            if project is None:
                raise CommandError(f'Test site {letter} does not exist; run the seed first.')
            if ResidentialHandover.objects.filter(project=project,
                                                  withdrawn_at__isnull=True).exists():
                self.stdout.write(f'  {project.project_id} already has an active handover; '
                                  f'left as it is')
                continue
            folder = f'{PLACEHOLDER_BUCKET}/handover/{project.pk}'
            ResidentialHandover.objects.create(
                project=project, commissioning_date=commissioned, net_meter_date=commissioned,
                net_meter_document_name='seed-placeholder-net-meter.pdf',
                net_meter_document_bucket=PLACEHOLDER_BUCKET,
                net_meter_document_path=f'{folder}/net-meter.pdf',
                customer_rep_name='Seed customer',
                customer_signed_sheet_name='seed-placeholder-signed-sheet.pdf',
                customer_signed_sheet_bucket=PLACEHOLDER_BUCKET,
                customer_signed_sheet_path=f'{folder}/signed-sheet.pdf',
                amc_type=amc_type, amc_start=start, amc_end=end,
                note='OM-R-B6a seed: placeholder files, not a real handover.', recorded_by=pm)
            # Race: none — seed data on a test site only the seed PM manages, written in
            # this command's transaction.
            Task.objects.filter(phase__project=project,
                                template_task__code=ResidentialHandover.TASK_CODE).update(
                status=Task.DONE, completed_at=timezone.now())
            self.stdout.write(f'  {project.project_id}  {amc_type} AMC {start} to {end}')

    def _confirm_checklist(self):
        """OM-R-B6b (answer 3): the checklist's single confirmation, as seed data on the
        local database — the product's confirm writer is a screen action for the O&M head,
        so the seed writes the row itself, marked with CONFIRM_MARKER so the teardown can
        tell it from a real confirmation. Left alone if the checklist is already confirmed
        (the confirmation is one row, company-wide: a partial unique constraint)."""
        # Lazy import, as above.
        from projects.models import OMChecklistEvent, OMChecklistPoint
        existing = OMChecklistEvent.objects.filter(kind=OMChecklistEvent.CONFIRMED).first()
        if existing is not None:
            self.stdout.write(f'  checklist already confirmed (event {existing.pk}, note '
                              f'{existing.note!r}); left as it is')
            return
        if not OMChecklistPoint.objects.filter(retired_at__isnull=True).exists():
            raise CommandError('The checklist has no live point; seed the checklist first.')
        actor = (User.objects.filter(username=CONFIRM_AS_USERNAME).first()
                 or User.objects.get(username=SEED_PM_USERNAME)).profile
        event = OMChecklistEvent.objects.create(kind=OMChecklistEvent.CONFIRMED, actor=actor,
                                                note=CONFIRM_MARKER)
        self.stdout.write(f'  checklist confirmed (event {event.pk}) as {actor.user.username}')

    def _sites(self):
        # Lazy import, as above.
        from projects.models import Project
        return Project.objects.filter(is_test=True, customer_name__startswith=SEED_PREFIX,
                                      assigned_pm__user__username=SEED_PM_USERNAME)

    def _seed(self):
        # Lazy imports, as above.
        from decimal import Decimal
        from projects.models import Project, Task
        from projects.site_pm import change_site_pm
        from projects.utils import attach_residential_template, record_transition

        if self._sites().exists():
            raise CommandError('The OM-R-B2 test sites already exist. Run with --teardown '
                               'first to make them again.')
        with transaction.atomic():
            user, _ = User.objects.get_or_create(
                username=SEED_PM_USERNAME,
                defaults={'first_name': 'O&M B2', 'last_name': 'Test PM',
                          'email': 'om-b2-test-pm@example.invalid'})
            user.set_unusable_password()
            user.is_active = True  # an earlier teardown may have switched it off
            user.save()
            pm = user.profile  # made by the post_save signal on User
            pm.role, pm.is_active = 'PM', True
            pm.save()
            for letter, commissioned, dc in SITES:
                project = Project.objects.create(
                    customer_name=f'{SEED_PREFIX} {letter}', customer_phone='9000000000',
                    site_address='Test address', city='Lucknow', state='Uttar Pradesh',
                    project_type='Residential', status='Draft', is_test=True,
                    dc_capacity_kw=Decimal(dc) if dc else None, cascade_scheduling=False)
                # The PM through the one writer of assigned_pm (PM-2), so the seat's
                # history row is made as for any site; before the template, which
                # pre-assigns the PM's tasks to whoever holds the seat.
                change_site_pm(project, pm, pm, expected_outgoing_pm=None,
                               first_assignment_only=True)
                project.status = 'Active'
                project.activated_at = timezone.now()
                project.save(update_fields=['status', 'activated_at'])
                record_transition(project, to_status='Active', from_status='Draft',
                                  actor=pm, notify=False)
                attach_residential_template(project)
                if commissioned:
                    # Race: none. The site was created in this transaction and no one else
                    # can reach its tasks until it commits.
                    Task.objects.filter(
                        phase__project=project, template_task__code='PLANT_COMMISSIONING',
                    ).update(status=Task.DONE, completed_at=timezone.now())
                self.stdout.write(f'  {project.project_id}  {project.customer_name}  '
                                  f'PC Done={commissioned}  DC={dc or "not set"}')
            self._seed_ticket_ses()
            self._seed_amc()
        self.stdout.write(self.style.SUCCESS(f'Seeded 3 test sites; log in as '
                                             f'{SEED_PM_USERNAME}.'))

    def _teardown(self):
        # Lazy imports, as above.
        from projects.models import (
            ResidentialEquipment, ResidentialEquipmentChange, ResidentialEquipmentUpload,
            ResidentialHandover, ResidentialScheduleEvent, ResidentialScheduleLine,
            ResidentialTicket, ResidentialTicketEvent, ResidentialTicketPhoto,
            ResidentialVisitSlot, SitePmAssignment,
            OMChecklistEvent, ResidentialVisit, ResidentialVisitAnswer, ResidentialVisitNote,
            ResidentialVisitPhoto, ResidentialVisitPoint,
        )
        from projects.om_tickets import discard_unrecorded_ticket_photos
        from projects.om_visits import discard_unrecorded_visit_photos
        sites = list(self._sites())
        # OM-R-B3a: the walk's ticket photos, read before their rows go so the storage
        # objects can be removed once the deletion has committed (never before: a rolled
        # back teardown must not leave rows pointing at removed files).
        photos = list(ResidentialTicketPhoto.objects.filter(ticket__project__in=sites)
                      .values('bucket', 'path'))
        # OM-R-B6b: the walk's visit photos, read for the same reason.
        visit_photos = list(ResidentialVisitPhoto.objects.filter(visit__project__in=sites)
                            .values('bucket', 'path'))
        with transaction.atomic():
            # OM-R-B6b: every visit foreign key is PROTECT, and a visit points at the
            # ticket it raised, so the visits go before the tickets: photos (they name
            # their answer), answer history, notes, points, then the visits.
            ResidentialVisitPhoto.objects.filter(visit__project__in=sites).delete()
            ResidentialVisitAnswer.objects.filter(
                visit_point__visit__project__in=sites).delete()
            ResidentialVisitNote.objects.filter(visit__project__in=sites).delete()
            ResidentialVisitPoint.objects.filter(visit__project__in=sites).delete()
            ResidentialVisit.objects.filter(project__in=sites).delete()
            # Every ticket foreign key is PROTECT: photos, then events, then tickets.
            ResidentialTicketPhoto.objects.filter(ticket__project__in=sites).delete()
            ResidentialTicketEvent.objects.filter(ticket__project__in=sites).delete()
            ResidentialTicket.objects.filter(project__in=sites).delete()
            # OM-R-B6a: the plan's foreign keys are PROTECT too: events, slots, lines.
            ResidentialScheduleEvent.objects.filter(line__project__in=sites).delete()
            ResidentialVisitSlot.objects.filter(line__project__in=sites).delete()
            ResidentialScheduleLine.objects.filter(project__in=sites).delete()
            # OM-R-B6b (answer 3): only the seed's own confirmation goes; a checklist
            # confirmed by a person keeps its confirmation.
            gone, _ = OMChecklistEvent.objects.filter(kind=OMChecklistEvent.CONFIRMED,
                                                      note=CONFIRM_MARKER).delete()
            self.stdout.write(f'  removed {gone} seed checklist confirmation(s)')
            # The seat history change_site_pm() wrote at seed time PROTECTs the site; it is
            # the seed's own row on a test site, removed with the site.
            SitePmAssignment.objects.filter(site__in=sites).delete()
            ResidentialEquipmentChange.objects.filter(equipment__project__in=sites).delete()
            ResidentialEquipment.objects.filter(project__in=sites).delete()
            ResidentialEquipmentUpload.objects.filter(project__in=sites).delete()
            ResidentialHandover.objects.filter(project__in=sites).delete()
            for project in sites:
                label = f'{project.project_id} {project.customer_name}'
                try:
                    with transaction.atomic():
                        project.delete()
                    self.stdout.write(f'  deleted {label}')
                except ProtectedError as exc:
                    # Something outside the register points at the site (a row the walk
                    # made elsewhere). Soft-delete instead, the product's own way.
                    project.is_deleted = True
                    project.save(update_fields=['is_deleted'])
                    self.stdout.write(f'  soft-deleted {label} ({len(exc.protected_objects)} '
                                      f'protected rows)')
            seed_pm = User.objects.filter(username=SEED_PM_USERNAME).first()
            if seed_pm is not None:
                try:
                    with transaction.atomic():
                        seed_pm.delete()
                except ProtectedError:
                    # Kept rows (the ledger, a soft-deleted site) still name the seed PM:
                    # the login is switched off instead. Race: none — a seed-only user
                    # with no usable password; nothing else writes this row.
                    User.objects.filter(pk=seed_pm.pk).update(is_active=False)
                    self.stdout.write(f'  kept {SEED_PM_USERNAME} (inactive): rows still '
                                      f'name it')
            for se_user in User.objects.filter(username__in=SEED_SE_USERNAMES):
                try:
                    with transaction.atomic():
                        se_user.delete()
                    self.stdout.write(f'  deleted {se_user.username}')
                except ProtectedError:
                    # A ticket on a real site (outside the seed) still names the engineer:
                    # the login is switched off instead. Race: none — a seed-only user
                    # with no usable password; nothing else writes this row.
                    User.objects.filter(pk=se_user.pk).update(is_active=False)
                    self.stdout.write(f'  kept {se_user.username} (inactive): rows still '
                                      f'name it')
        # After the commit: the rows are gone, so the product's guarded remover (bills
        # bucket, om-ticket folders, unrecorded paths only) accepts each object.
        removed = discard_unrecorded_ticket_photos(photos)
        self.stdout.write(f'  removed {removed} of {len(photos)} ticket photo objects')
        removed = discard_unrecorded_visit_photos(visit_photos)
        self.stdout.write(f'  removed {removed} of {len(visit_photos)} visit photo objects')
        self.stdout.write(self.style.SUCCESS(f'Removed {len(sites)} test sites.'))
