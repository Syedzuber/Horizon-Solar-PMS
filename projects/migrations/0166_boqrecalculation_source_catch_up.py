# DW-13 — BOQRecalculation.source gains 'catch_up' (recalculate_open_boqs --apply brings an
# open BOQ's calculated lines up to the current rules; ruling DW-R22, Zuber C4, 2 Dec).
# Choices only, like 0154 and 0158: sqlmigrate emits no SQL, so this is additive and touches
# no row.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('projects', '0165_pms_daily'),
    ]

    operations = [
        migrations.AlterField(
            model_name='boqrecalculation',
            name='source',
            field=models.CharField(choices=[('picker', 'BOQ picker save'), ('upload', 'BOQ spreadsheet upload'), ('correction', 'Reviewer correction'), ('override_set', 'Override set'), ('override_cleared', 'Override cleared'), ('copy', 'BOQ copied from another site'), ('tin_shade_fix', 'Tin Shade / Ballast count fix'), ('catch_up', 'Brought up to the current formulas')], max_length=20),
        ),
    ]
