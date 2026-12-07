"""
start_formula_versions — create v1 of every formula rule, so the database takes charge of
the formulas (DW-14B, V10).

    python manage.py start_formula_versions                       # dry run (the default)
    python manage.py start_formula_versions --apply --as USERNAME

v1 OF EVERY RULE IN THE DEFAULT RULES FILE (the DW-16 file), each with its key and Excel
reference, published, credited to --as, its `rule` the live row it describes. One activity
entry (boq_formula_versions_started, a NON_ACTIVITY code).

REFUSED UNLESS THE LIVE RULES MATCH THE FILE EXACTLY: every rule the same (or off where the
file says off), every group the same, open ones included, and no active rule the file does
not name. The dry run lists any difference and writes nothing.

A SECOND RUN DOES NOTHING: once any version exists it says so and stops.

AFTER --apply THE RULES FILE IS NO LONGER IN CHARGE: load_formula_rules --apply,
apply_dw5_modules and seed_formula_demo refuse (formula_checks). On production this runs at
DW-14D's go-live, not before.
"""
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError

from projects.formula_versions import FormulaRefused, plan_start, start_versions
from projects.management.commands.load_formula_rules import DEFAULT_FILE

from ._demo_support import print_db_banner


class Command(BaseCommand):
    help = ('Create v1 of every formula rule from the default rules file (DW-14B). Dry run '
            'unless --apply; --apply needs --as USERNAME.')

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Write. Without it nothing is written.')
        parser.add_argument('--as', dest='as_user', metavar='USERNAME',
                            help='The user the starting versions are credited to.')

    def handle(self, *args, **options):
        print_db_banner(self)
        apply = options['apply']
        if apply and not options['as_user']:
            raise CommandError('--apply needs --as USERNAME: the user the starting versions '
                               'are credited to.')
        profile = self._profile(options['as_user']) if options['as_user'] else None
        plan = plan_start(DEFAULT_FILE)
        self.stdout.write(f"start_formula_versions - {'APPLY' if apply else 'DRY RUN (nothing written; use --apply --as USERNAME)'}")
        self.stdout.write(f'file: {DEFAULT_FILE.name}   checksum (parsed rules): {plan.checksum}')
        if plan.existing:
            self.stdout.write(f'{plan.existing} formula version(s) already exist: nothing to '
                              f'do. The database is in charge of the formula rules.')
            return
        for problem in plan.problems:
            self.stdout.write(f'  REFUSED: {problem}')
        if plan.problems:
            raise CommandError(f'Refused: the live rules are not the rules file '
                               f'({len(plan.problems)} difference(s) above). Nothing was '
                               f'written.')
        for entry, rule in plan.entries:
            state = f'rule #{rule.pk}' if rule is not None else 'off'
            self.stdout.write(f"  v1  {entry['key']:5} {entry['target']}  ({state})")
        if not apply:
            self.stdout.write(f'Would create: {len(plan.entries)} starting version(s).')
            return
        try:
            _plan, created = start_versions(DEFAULT_FILE, profile=profile)
        except FormulaRefused as exc:
            raise CommandError(exc.message + ' Nothing was written.')
        self.stdout.write(f'Created: {created} starting version(s). The database is now in '
                          f'charge of the formula rules.')

    def _profile(self, username):
        user = User.objects.filter(username=username).select_related('profile').first()
        if user is None or not user.is_active:
            raise CommandError(f'--as {username}: no active user with that username.')
        profile = getattr(user, 'profile', None)
        if profile is None:
            raise CommandError(f'--as {username}: that user has no profile to credit.')
        return profile
