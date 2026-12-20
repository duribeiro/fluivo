import apps.common.uuid7
import django.db.models.deletion
import django.db.models.manager
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('channels', '0008_youtube_campaign_native_owner'), ('workspaces', '0001_initial')]

    operations = [
        migrations.CreateModel(
            name='MessengerCampaign',
            fields=[
                ('id', models.UUIDField(default=apps.common.uuid7.uuid7, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('config', models.JSONField(default=dict)),
                ('enabled', models.BooleanField(default=False)),
                ('channel_connection', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='messenger_campaign', to='channels.channelconnection')),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='%(class)ss', to='workspaces.workspace')),
            ],
            options={'db_table': 'channels_messenger_campaign'},
            managers=[('all_objects', django.db.models.manager.Manager())],
        ),
        migrations.CreateModel(
            name='MessengerCampaignReceipt',
            fields=[
                ('id', models.UUIDField(default=apps.common.uuid7.uuid7, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('phase', models.CharField(max_length=16)),
                ('event_key', models.CharField(max_length=200)),
                ('fingerprint', models.CharField(max_length=64)),
                ('status', models.CharField(choices=[('reserved', 'Reserved'), ('sent', 'Sent'), ('uncertain', 'Uncertain')], default='reserved', max_length=16)),
                ('provider_id', models.CharField(blank=True, default='', max_length=1024)),
                ('recipient_id', models.CharField(blank=True, default='', max_length=30)),
                ('campaign', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='receipts', to='channels.messengercampaign')),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='%(class)ss', to='workspaces.workspace')),
            ],
            options={
                'db_table': 'channels_messenger_campaign_receipt',
                'constraints': [models.UniqueConstraint(fields=('campaign', 'phase', 'event_key'), name='messenger_campaign_unique_event_phase')],
            },
            managers=[('all_objects', django.db.models.manager.Manager())],
        ),
    ]
