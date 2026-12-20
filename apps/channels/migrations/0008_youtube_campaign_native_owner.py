from django.db import migrations, models


def transfer_existing(apps, schema_editor):
    # Enabled campaigns have already passed the explicit legacy cutover.
    apps.get_model('channels', 'YouTubeCampaign').all_objects.filter(enabled=True).update(native_owner=True)


class Migration(migrations.Migration):
    dependencies = [('channels', '0007_youtube_campaign')]
    operations = [
        migrations.AddField(model_name='youtubecampaign', name='native_owner', field=models.BooleanField(default=False)),
        migrations.RunPython(transfer_existing, migrations.RunPython.noop),
    ]
