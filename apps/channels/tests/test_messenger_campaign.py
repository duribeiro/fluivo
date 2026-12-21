import base64
import hashlib
import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from django.urls import reverse

from apps.channels.messenger_campaign import dispatch, select_events
from apps.channels.models import ChannelConnection, ConnectionStatus, MessengerCampaign, MessengerCampaignAdmission, MessengerCampaignReceipt
from apps.channels.providers import messenger
from apps.channels.security import sign_body
from apps.common.platforms import Platform
from apps.messaging.models import Message
from apps.members.roles import WorkspaceRole


SECRET = "test-only-facebook-secret"


@pytest.fixture
def campaign(tenancy):
    connection = ChannelConnection.objects.create(workspace_id=tenancy.workspace.pk, platform=Platform.MESSENGER, external_id="123", display_name="Test", status=ConnectionStatus.ACTIVE, capabilities_cache={"external_sync_at": timezone.now().isoformat()})
    messenger.store_page_token(connection, "test-token", facebook_app_secret=SECRET, external_router_managed=True)
    connection.save(update_fields=["credentials"])
    return MessengerCampaign.objects.create(
        workspace_id=tenancy.workspace.pk, channel_connection=connection, enabled=True,
        config={"page_id": "123", "campaigns": [{"post_id": "123_456", "keyword": "guia", "title": "Guia"}], "legacy_post_id": "123_456", "tracking_prefix": "https://example.test/tracking/", "public_confirmation": "Confira o Messenger."},
    )


def event(phase="private", *, message="GUIA", parent="123_456", comment_id="456_789"):
    raw = json.dumps({"object": "page", "entry": [{"id": "123", "changes": [{"field": "feed", "value": {"item": "comment", "verb": "add", "comment_id": comment_id, "post_id": "123_456", "parent_id": parent, "message": message, "from": {"id": "999", "name": "Ana"}}}]}]}).encode()
    return {"phase": phase, "event_key": comment_id, "raw_base64": base64.b64encode(raw).decode(), "signature": "sha256=" + sign_body(SECRET, raw), "tracking_link": "https://example.test/tracking/" + "a" * 48}


@pytest.mark.django_db(transaction=True)
def test_dispatch_reserves_delivery_before_post_and_confirms_only_after_private(campaign):
    receipts = MessengerCampaignReceipt.objects.for_workspace(campaign.workspace_id)

    def graph(token, method, path, **kwargs):
        if method == "GET":
            return {"id": "456_789", "can_reply_privately": True, "created_time": (timezone.now() - timedelta(minutes=1)).isoformat()}
        if path.endswith("/messages"):
            assert receipts.get(phase="private").status == "reserved"
            assert kwargs["json"]["recipient"] == {"comment_id": "456_789"}
            return {"message_id": "message-1", "recipient_id": "999"}
        assert receipts.get(phase="private").status == "sent"
        return {"id": "456_1234"}

    with patch("apps.channels.providers.messenger.graph_call", side_effect=graph) as provider:
        assert dispatch(campaign, event("public")) == {"error": "private_delivery_unconfirmed"}
        assert dispatch(campaign, event()) == {"message_id": "message-1", "recipient_id": "999"}
        assert dispatch(campaign, event()) == {"message_id": "message-1", "recipient_id": "999"}
        assert dispatch(campaign, event("public")) == {"id": "456_1234"}
        assert dispatch(campaign, event("public")) == {"id": "456_1234"}
    assert provider.call_count == 3
    assert receipts.filter(status="sent").count() == 2
    assert Message.objects.for_workspace(campaign.workspace_id).filter(provider_message_id="message-1").count() == 1


@pytest.mark.django_db(transaction=True)
def test_uncertain_private_is_never_resent(campaign):
    eligibility = {"id": "456_789", "can_reply_privately": True, "created_time": timezone.now().isoformat()}
    with patch("apps.channels.providers.messenger.graph_call", side_effect=[eligibility, TimeoutError()]) as provider:
        assert dispatch(campaign, event()) == {"error": "delivery_unconfirmed"}
        assert dispatch(campaign, event()) == {"error": "delivery_unconfirmed"}
        assert dispatch(campaign, event("public")) == {"error": "private_delivery_unconfirmed"}
    assert provider.call_count == 2


@pytest.mark.django_db
def test_unsigned_nested_or_nonmatching_event_never_reaches_provider(campaign):
    invalid_signature = {**event(), "signature": "sha256=bad"}
    with patch("apps.channels.providers.messenger.graph_call") as provider:
        for request in [invalid_signature, event(message="guiando"), event(parent="456_777"), {**event(), "tracking_link": "https://other.test/tracking/test-token"}]:
            with pytest.raises(ValueError):
                dispatch(campaign, request)
    provider.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_legacy_button_requires_fresh_signed_postback(campaign):
    def postback(occurred):
        stamp = int(occurred.timestamp() * 1000)
        payload = "GUIA_SONO:123_456"
        key = hashlib.sha256(json.dumps(["123", "999", payload, stamp, "mid"], separators=(",", ":")).encode()).hexdigest()
        raw = json.dumps({"object": "page", "entry": [{"id": "123", "messaging": [{"sender": {"id": "999"}, "recipient": {"id": "123"}, "timestamp": stamp, "postback": {"payload": payload, "mid": "mid"}}]}]}).encode()
        return {"phase": "postback", "event_key": key, "raw_base64": base64.b64encode(raw).decode(), "signature": "sha256=" + sign_body(SECRET, raw), "tracking_link": "https://example.test/tracking/" + "a" * 48}

    request = postback(timezone.now() - timedelta(minutes=1))
    assert select_events(campaign, postback(timezone.now() - timedelta(hours=25)))["postbacks"] == []
    assert select_events(campaign, request)["postbacks"] == [{"key": "123:guia:123_456:999:" + request["event_key"]}]
    with patch("apps.channels.providers.messenger.graph_call", return_value={"message_id": "button-message", "recipient_id": "999"}) as provider:
        with pytest.raises(ValueError):
            dispatch(campaign, postback(timezone.now() - timedelta(hours=25)))
        assert dispatch(campaign, request)["message_id"] == "button-message"
        assert dispatch(campaign, request)["message_id"] == "button-message"
    provider.assert_called_once()
    assert provider.call_args.kwargs["json"]["messaging_type"] == "RESPONSE"


@pytest.mark.django_db
def test_campaign_and_receipt_are_visible_in_channel_details(tenancy, client_for, campaign):
    MessengerCampaignReceipt.objects.create(workspace_id=campaign.workspace_id, campaign=campaign, phase="private", event_key="456_789", fingerprint="a" * 64, status="sent", provider_id="message-1")
    url = reverse("channels:detail", kwargs={"workspace_id": tenancy.workspace.pk, "connection_id": campaign.channel_connection_id})
    response = client_for(tenancy.owner).get(url)
    assert response.status_code == 200
    body = response.content.decode()
    for text in ("API oficial da Meta", "Campanhas", "Ativas", "Guia", "guia", "Mensagem privada", "Enviado"):
        assert text in body
    assert SECRET not in body and "test-token" not in body
    assert client_for(tenancy.user_for(WorkspaceRole.EDITOR)).get(url).status_code == 403


@pytest.mark.django_db(transaction=True)
def test_native_selection_is_authenticated_and_preserves_admitted_delivery_when_paused(campaign):
    campaign.native_selection = True
    campaign.save(update_fields=["native_selection"])
    with patch("apps.channels.providers.messenger.graph_call") as provider:
        assert dispatch(campaign, event()) == {"error": "event_not_admitted"}
        with pytest.raises(ValueError):
            select_events(campaign, {**event(), "signature": "sha256=bad"})
        assert select_events(campaign, event(message="guiando"))["comments"] == []
        selected = select_events(campaign, event())
        assert selected["legacy"]["post_id"] == "123_456"
        assert selected["comments"][0]["key"] == "123:456_789"
        assert selected["comments"][0]["first_name"] == "Ana"
        assert selected["comments"][0]["tracking_recipient"] == "999"
        assert select_events(campaign, event()) == selected
    provider.assert_not_called()
    admissions = MessengerCampaignAdmission.objects.for_workspace(campaign.workspace_id)
    assert admissions.count() == 1
    campaign.enabled = False
    campaign.save(update_fields=["enabled"])
    assert select_events(campaign, event())["comments"] == []
    assert admissions.count() == 1
    eligibility = {"id": "456_789", "can_reply_privately": True, "created_time": timezone.now().isoformat()}
    with patch("apps.channels.providers.messenger.graph_call", side_effect=[eligibility, {"message_id": "private", "recipient_id": "999"}, {"id": "456_1234"}]) as provider:
        assert dispatch(campaign, event()) == {"message_id": "private", "recipient_id": "999"}
        assert dispatch(campaign, event("public")) == {"id": "456_1234"}
    assert provider.call_count == 3
    paused_event = event(comment_id="456_790")
    assert select_events(campaign, paused_event)["comments"] == []
    campaign.enabled = True
    campaign.save(update_fields=["enabled"])
    assert select_events(campaign, paused_event)["comments"] == []
    assert dispatch(campaign, paused_event) == {"error": "event_expired"}


@pytest.mark.django_db
def test_only_native_selection_owner_can_pause_from_channel_details(tenancy, client_for, campaign):
    url = reverse("channels:messenger_campaign_status", kwargs={"workspace_id": tenancy.workspace.pk, "connection_id": campaign.channel_connection_id})
    owner = client_for(tenancy.owner)
    assert owner.post(url, {"action": "pause"}).status_code == 404
    campaign.native_selection = True
    campaign.save(update_fields=["native_selection"])
    assert client_for(tenancy.user_for(WorkspaceRole.EDITOR)).post(url, {"action": "pause"}).status_code == 403
    assert owner.post(url, {"action": "pause"}).status_code == 302
    campaign.refresh_from_db()
    assert not campaign.enabled
    assert owner.post(url, {"action": "resume"}).status_code == 302
    campaign.refresh_from_db()
    assert campaign.enabled
