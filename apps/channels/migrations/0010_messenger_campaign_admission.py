import apps.common.uuid7
import django.db.models.deletion
import django.db.models.manager
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('channels', '0009_messenger_campaign'), ('workspaces', '0001_initial')]

    operations = [
        migrations.AddField(
            model_name='messengercampaign',
            name='native_selection',
            field=models.BooleanField(default=False),
        ),
        migrations.CreateModel(
            name='MessengerCampaignAdmission',
            fields=[
                ('id', models.UUIDField(default=apps.common.uuid7.uuid7, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('kind', models.CharField(choices=[('comment', 'Comment'), ('postback', 'Postback')], max_length=16)),
                ('event_key', models.CharField(max_length=200)),
                ('config', models.JSONField(default=dict)),
                ('expires_at', models.DateTimeField()),
                ('campaign', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='admissions', to='channels.messengercampaign')),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='%(class)ss', to='workspaces.workspace')),
            ],
            options={
                'db_table': 'channels_messenger_campaign_admission',
                'constraints': [models.UniqueConstraint(fields=('campaign', 'kind', 'event_key'), name='messenger_campaign_unique_admission')],
            },
            managers=[('all_objects', django.db.models.manager.Manager())],
        ),
    ]
