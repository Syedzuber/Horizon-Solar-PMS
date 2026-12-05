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

REFUSES TO RUN unless the database host is local (_demo_support.database_is_local) AND the
database name starts with "solarpms_" (the production database is neither), and while the
email or WhatsApp master switch is on (the local .env carries live keys).
"""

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
DB_NAME_PREFIX = 'solarpms_'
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
                            help='Remove the sites, their O&M rows and the seed PM.')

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
        else:
            self._seed()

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
        self.stdout.write(self.style.SUCCESS(f'Seeded 3 test sites; log in as '
                                             f'{SEED_PM_USERNAME}.'))

    def _teardown(self):
        # Lazy imports, as above.
        from projects.models import (
            ResidentialEquipment, ResidentialEquipmentChange, ResidentialEquipmentUpload,
            ResidentialHandover, SitePmAssignment,
        )
        sites = list(self._sites())
        with transaction.atomic():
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
        self.stdout.write(self.style.SUCCESS(f'Removed {len(sites)} test sites.'))
