from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("flows", "0012_external_comment_recovery")]
    operations = [
        migrations.AddField(
            model_name="externalcampaigncomment",
            name="failure_detail",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
