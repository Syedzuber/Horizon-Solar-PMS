# VND-2: the 14 BOS sub-categories, spelt exactly as in Design's RESCO catalogue.
#
# Only categories are written. No vendor's ticks or brands are touched (ruling C8): SCM
# re-tags the vendors by hand.

from django.db import migrations

PARENT = 'BOS'

SUB_CATEGORIES = [
    'AC Cable', 'DC Cable', 'Earthing Cable', 'ACDB', 'DCDB', 'ACCB', 'Conduit',
    'Cable Tray', 'Ring Type Lug', 'Pin Type Lug', 'Bimetallic Lugs', 'Earthing',
    'Solar Meter + CT', 'Data Logger+ WMS',
]


def add_sub_categories(apps, schema_editor):
    """Get or create by name, so a second run changes nothing. A row of that name that has
    no parent (kept by the reverse below, or added by hand) is put under BOS."""
    VendorCategory = apps.get_model('projects', 'VendorCategory')
    bos, _ = VendorCategory.objects.get_or_create(name=PARENT)
    for name in SUB_CATEGORIES:
        category, _ = VendorCategory.objects.get_or_create(name=name, defaults={'parent': bos})
        if category.parent_id is None:
            category.parent = bos
            category.save(update_fields=['parent'])


def remove_unused_sub_categories(apps, schema_editor):
    """Remove only the sub-categories no vendor uses, and name the ones kept.

    Deleting one in use would silently drop the vendor's tick and turn its brand into an
    "All categories" brand (the column is SET_NULL). Refusing instead would block the
    rollback, so a used one stays, as an ordinary category to the older code.
    """
    VendorCategory = apps.get_model('projects', 'VendorCategory')
    Vendor = apps.get_model('projects', 'Vendor')
    VendorBrand = apps.get_model('projects', 'VendorBrand')
    kept = []
    for category in VendorCategory.objects.filter(name__in=SUB_CATEGORIES):
        if (Vendor.objects.filter(categories=category).exists()
                or VendorBrand.objects.filter(category=category).exists()):
            kept.append(category.name)
        else:
            category.delete()
    if kept:
        print(f'\n  Kept, because a vendor uses them: {", ".join(sorted(kept))}')


class Migration(migrations.Migration):

    dependencies = [
        ('projects', '0181_vnd2_vendor_category_parent'),
    ]

    operations = [
        migrations.RunPython(add_sub_categories, reverse_code=remove_unused_sub_categories),
    ]
