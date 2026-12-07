"""
export_formula_rules — the live formula rules and groups as JSON in the rules-file format,
with the loader's checksum of them (DW-14B, V12). READ-ONLY: it writes no row.

    python manage.py export_formula_rules                  # JSON to the console
    python manage.py export_formula_rules --output FILE    # JSON to FILE, the summary here

The JSON carries a top-level "checksum" beside "groups" and "rules"; load_formula_rules
reads only the last two, so its dry run of an export prints the same checksum. Keys and
Excel references come from the formula versions; with none yet, from the default rules file
(with a note), and only when the live rules match it.
"""
import json
import sys
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from projects.formula_versions import FormulaRefused, export_rules


class Command(BaseCommand):
    help = 'Write the live formula rules and groups as rules-file JSON, with its checksum.'

    def add_arguments(self, parser):
        parser.add_argument('--output', help='Write the JSON to this file.')

    def handle(self, *args, **options):
        try:
            export = export_rules()
        except FormulaRefused as exc:
            raise CommandError(exc.message)
        text = json.dumps(export.data, indent=2, ensure_ascii=False) + '\n'
        if not options['output']:
            for line in export.notes + export.warnings:
                sys.stderr.write(f'NOTE: {line}\n')
            self.stdout.write(text, ending='')
            return
        path = Path(options['output'])
        path.write_text(text, encoding='utf-8')
        for line in export.notes:
            self.stdout.write(f'NOTE: {line}')
        for line in export.warnings:
            self.stdout.write(f'WARNING: {line}')
        self.stdout.write(f"Wrote {path}: {len(export.data['groups'])} groups, "
                          f"{len(export.data['rules'])} rules.")
        self.stdout.write(f'checksum (parsed rules): {export.checksum}')
