"""Starter featured packages — placeholder prices for the platform to edit."""
from decimal import Decimal

from django.db import migrations

PACKAGES = [
    ("1 week", 7, Decimal("5000")),
    ("1 month", 30, Decimal("15000")),
    ("3 months", 90, Decimal("40000")),
]


def seed(apps, schema_editor):
    Package = apps.get_model("platform_admin", "FeaturedPackage")
    if Package.objects.exists():
        return
    for name, days, price in PACKAGES:
        Package.objects.create(name=name, days=days, price=price)


class Migration(migrations.Migration):
    dependencies = [("platform_admin", "0036_featured_placement")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
