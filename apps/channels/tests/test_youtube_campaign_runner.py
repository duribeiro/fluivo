from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.channels.models import ChannelConnection, YouTubeCampaign, YouTubeCampaignReply, YouTubeReplyStatus
from apps.channels.providers.exceptions import APIError
from apps.channels.youtube_campaign_runner import delivery_state, reserve, run_campaign
from apps.common.platforms import Platform


@pytest.fixture
def campaign(tenancy):
    account = "UC" + "a" * 22
    connection = ChannelConnection.objects.create(
        workspace_id=tenancy.workspace.pk,
        platform=Platform.YOUTUBE,
        external_id=account,
        display_name="Test",
    )
    return YouTubeCampaign.objects.create(
        workspace_id=tenancy.workspace.pk,
        channel_connection=connection,
        enabled=True,
        native_owner=True,
        config={
            "canal": account,
            "desde": (timezone.now() - timedelta(days=1)).isoformat(),
            "palavras": ["guia"],
            "campanhas": [{"videoId": "video", "palavra": "guia"}],
            "resposta": "Link na bio",
        },
    )


def snapshot():
    return [
        {
            "items": [
                {
                    "snippet": {
                        "videoId": "video",
                        "canReply": True,
                        "topLevelComment": {
                            "id": "comment",
                            "snippet": {
                                "publishedAt": (timezone.now() - timedelta(minutes=1)).isoformat(),
                                "authorChannelId": {"value": "person"},
                                "textOriginal": "GUIA",
                            },
                        },
                    }
                }
            ]
        }
    ]


@pytest.mark.django_db(transaction=True)
def test_reservation_commits_before_public_reply_and_deduplicates(campaign):
    def send(token, comment, text):
        receipt = YouTubeCampaignReply.objects.for_workspace(campaign.workspace_id).get(campaign=campaign)
        assert receipt.status == YouTubeReplyStatus.RESERVED
        return {"id": "reply", "snippet": {"parentId": comment}}

    with (
        patch("apps.channels.youtube_campaign_runner.access_token", return_value="mock-token"),
        patch("apps.channels.youtube_campaign_runner.scan_pages", return_value=snapshot()),
        patch("apps.channels.youtube_campaign_runner.read_replies", return_value={"items": []}),
        patch("apps.channels.providers.youtube.reply", side_effect=send) as publish,
    ):
        assert run_campaign(campaign)["sent"] == 1
        assert run_campaign(campaign)["sent"] == 0
    assert publish.call_count == 1
    receipt = YouTubeCampaignReply.objects.for_workspace(campaign.workspace_id).get(campaign=campaign)
    assert receipt.status == YouTubeReplyStatus.SENT
    assert receipt.reply_id == "reply"


@pytest.mark.django_db(transaction=True)
def test_ambiguous_post_is_never_retried_and_receipt_is_recovered(campaign):
    with (
        patch("apps.channels.youtube_campaign_runner.access_token", return_value="mock-token"),
        patch("apps.channels.youtube_campaign_runner.scan_pages", return_value=snapshot()),
        patch("apps.channels.youtube_campaign_runner.read_replies", return_value={"items": []}) as read,
        patch("apps.channels.providers.youtube.reply", side_effect=APIError("timeout")) as publish,
    ):
        assert run_campaign(campaign)["uncertain"] == 1
        assert run_campaign(campaign)["sent"] == 0
        receipts = YouTubeCampaignReply.objects.for_workspace(campaign.workspace_id).filter(campaign=campaign)
        assert receipts.get().status == YouTubeReplyStatus.UNCERTAIN
        receipts.update(
            attempted_at=timezone.now() - timedelta(minutes=6), updated_at=timezone.now() - timedelta(minutes=6)
        )
        read.return_value = {
            "items": [
                {
                    "id": "receipt",
                    "snippet": {
                        "parentId": "comment",
                        "textOriginal": "Link na bio",
                        "authorChannelId": {"value": campaign.config["canal"]},
                    },
                }
            ]
        }
        assert run_campaign(campaign)["recovered"] == 1
        assert receipts.get().reply_id == "receipt"
    assert publish.call_count == 1


@pytest.mark.django_db
def test_prior_day_state_and_daily_limit_are_preserved(campaign):
    now = timezone.now()
    campaign.legacy_state = {"dia": now.date().isoformat(), "enviadosHoje": 99, "enviados": {"legacy": True}}
    campaign.save()
    assert reserve(campaign, {"comentarioId": "legacy", "videoId": "video", "resposta": "Text"}) is None
    assert reserve(campaign, {"comentarioId": "new", "videoId": "video", "resposta": "Text"})
    assert delivery_state(campaign, now)["enviadosHoje"] == 100
    assert reserve(campaign, {"comentarioId": "extra", "videoId": "video", "resposta": "Text"}) is None
