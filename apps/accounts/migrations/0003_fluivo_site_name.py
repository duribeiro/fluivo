from django.conf import settings
from django.db import migrations


def rename_site(apps, schema_editor):
    Site = apps.get_model("sites", "Site")
    Site.objects.filter(pk=getattr(settings, "SITE_ID", 1), name="BrightBean Chat").update(name="Fluivo")


def restore_site_name(apps, schema_editor):
    Site = apps.get_model("sites", "Site")
    Site.objects.filter(pk=getattr(settings, "SITE_ID", 1), name="Fluivo").update(name="BrightBean Chat")


class Migration(migrations.Migration):
    dependencies = [("accounts", "0002_site_from_app_url")]
    operations = [migrations.RunPython(rename_site, restore_site_name)]
