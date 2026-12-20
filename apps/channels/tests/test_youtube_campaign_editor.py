from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.channels.models import ChannelConnection, YouTubeCampaign
from apps.channels.youtube_campaigns import select_candidates
from apps.common.platforms import Platform
from apps.members.roles import WorkspaceRole


@pytest.fixture
def youtube_campaign(tenancy):
    account = "UC" + "b" * 22
    connection = ChannelConnection.objects.create(
        workspace_id=tenancy.workspace.pk,
        platform=Platform.YOUTUBE,
        external_id=account,
        display_name="Canal",
        credentials={"youtube_oauth": {"access_token": "private-token"}},
    )
    return YouTubeCampaign.objects.create(
        workspace_id=tenancy.workspace.pk,
        channel_connection=connection,
        enabled=True,
        native_owner=True,
        config={
            "canal": account,
            "desde": (timezone.now() - timedelta(days=1)).isoformat(),
            "resposta": "Link na bio",
            "palavras": ["GUIA"],
            "campanhas": [{"videoId": "a1234567890", "palavra": "GUIA", "titulo": "Guia", "postOrigem": "preserve"}],
        },
    )


def campaign_url(tenancy, campaign):
    return reverse(
        "channels:youtube_campaign",
        kwargs={"workspace_id": tenancy.workspace.pk, "connection_id": campaign.channel_connection_id},
    )


@pytest.mark.django_db
def test_campaign_editor_scopes_permissions_and_never_discloses_oauth(tenancy, client_for, youtube_campaign):
    url = campaign_url(tenancy, youtube_campaign)
    response = client_for(tenancy.owner).get(url)
    assert response.status_code == 200
    assert "Link na bio" in response.content.decode()
    assert "private-token" not in response.content.decode()
    assert client_for(tenancy.user_for(WorkspaceRole.EDITOR)).get(url).status_code == 403
    youtube_campaign.native_owner = False
    youtube_campaign.save()
    assert client_for(tenancy.owner).post(url, {"action": "resume"}).status_code == 404


@pytest.mark.django_db
def test_edit_preserves_original_campaign_and_new_video_never_replies_retroactively(
    tenancy, client_for, youtube_campaign
):
    url = campaign_url(tenancy, youtube_campaign)
    client = client_for(tenancy.owner)
    data = {
        "action": "save",
        "response": "Novo texto",
        "revision": youtube_campaign.updated_at.isoformat(),
        "videos-TOTAL_FORMS": "2",
        "videos-INITIAL_FORMS": "1",
        "videos-0-video": "a1234567890",
        "videos-0-title": "Guia",
        "videos-0-keyword": "GUIA",
        "videos-1-video": "https://youtu.be/b1234567890",
        "videos-1-title": "Novo",
        "videos-1-keyword": "Sono",
    }
    assert client.post(url, data).status_code == 302
    youtube_campaign.refresh_from_db()
    config = youtube_campaign.config
    assert config["resposta"] == "Novo texto"
    assert config["campanhas"][0]["postOrigem"] == "preserve"
    assert "desde" not in config["campanhas"][0]
    assert config["campanhas"][1]["desde"]
    published = (timezone.now() - timedelta(minutes=5)).isoformat()
    pages = [
        {
            "items": [
                {
                    "snippet": {
                        "videoId": "b1234567890",
                        "topLevelComment": {
                            "id": "old",
                            "snippet": {
                                "publishedAt": published,
                                "textOriginal": "Sono",
                                "authorChannelId": {"value": "viewer"},
                            },
                        },
                    }
                }
            ]
        }
    ]
    assert not select_candidates(pages, config, {}, timezone.now())
    assert client.post(url, {"action": "pause"}).status_code == 302
    youtube_campaign.refresh_from_db()
    assert not youtube_campaign.enabled
    assert client.post(url, {"action": "resume"}).status_code == 302
    youtube_campaign.refresh_from_db()
    assert youtube_campaign.enabled
