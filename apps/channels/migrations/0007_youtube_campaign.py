import apps.common.uuid7
import django.db.models.deletion
import django.db.models.manager
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('channels', '0006_alter_channelconnection_platform_and_more'),
        ('workspaces', '0001_initial'),
    ]

    operations = [
        migrations.CreateModel(
            name='YouTubeCampaign',
            fields=[
                ('id', models.UUIDField(default=apps.common.uuid7.uuid7, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('config', models.JSONField(default=dict)),
                ('legacy_state', models.JSONField(blank=True, default=dict)),
                ('enabled', models.BooleanField(default=False)),
                ('channel_connection', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='youtube_campaign', to='channels.channelconnection')),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='%(class)ss', to='workspaces.workspace')),
            ],
            options={'db_table': 'channels_youtube_campaign'},
            managers=[('all_objects', django.db.models.manager.Manager())],
        ),
        migrations.CreateModel(
            name='YouTubeCampaignReply',
            fields=[
                ('id', models.UUIDField(default=apps.common.uuid7.uuid7, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('comment_id', models.CharField(max_length=200)),
                ('video_id', models.CharField(max_length=200)),
                ('text', models.TextField()),
                ('status', models.CharField(choices=[('reserved','Reserved'),('sent','Sent'),('uncertain','Uncertain'),('already_answered','Already answered')], default='reserved', max_length=24)),
                ('reply_id', models.CharField(blank=True, default='', max_length=200)),
                ('attempted_at', models.DateTimeField(blank=True, null=True)),
                ('campaign', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='replies', to='channels.youtubecampaign')),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='%(class)ss', to='workspaces.workspace')),
            ],
            options={
                'db_table': 'channels_youtube_campaign_reply',
                'constraints': [models.UniqueConstraint(fields=('campaign','comment_id'), name='youtube_campaign_unique_comment')],
                'indexes': [models.Index(fields=['campaign','attempted_at'], name='youtube_campaign_attempt_idx')],
            },
            managers=[('all_objects', django.db.models.manager.Manager())],
        ),
    ]
