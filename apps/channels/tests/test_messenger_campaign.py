import base64
import hashlib
import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.channels.messenger_campaign import dispatch
from apps.channels.models import ChannelConnection, ConnectionStatus, MessengerCampaign, MessengerCampaignReceipt
from apps.channels.providers import messenger
from apps.channels.security import sign_body
from apps.common.platforms import Platform
from apps.messaging.models import Message


SECRET = "test-only-facebook-secret"


@pytest.fixture
def campaign(tenancy):
    connection = ChannelConnection.objects.create(workspace_id=tenancy.workspace.pk, platform=Platform.MESSENGER, external_id="123", display_name="Test", status=ConnectionStatus.ACTIVE)
    messenger.store_page_token(connection, "test-token", facebook_app_secret=SECRET)
    connection.save(update_fields=["credentials"])
    return MessengerCampaign.objects.create(
        workspace_id=tenancy.workspace.pk, channel_connection=connection, enabled=True,
        config={"page_id": "123", "campaigns": [{"post_id": "123_456", "keyword": "guia", "title": "Guia"}], "legacy_post_id": "123_456", "tracking_prefix": "https://example.test/tracking/", "public_confirmation": "Confira o Messenger."},
    )


def event(phase="private", *, message="GUIA", parent="123_456"):
    raw = json.dumps({"object": "page", "entry": [{"id": "123", "changes": [{"field": "feed", "value": {"item": "comment", "verb": "add", "comment_id": "456_789", "post_id": "123_456", "parent_id": parent, "message": message, "from": {"id": "999", "name": "Ana"}}}]}]}).encode()
    return {"phase": phase, "event_key": "456_789", "raw_base64": base64.b64encode(raw).decode(), "signature": "sha256=" + sign_body(SECRET, raw), "tracking_link": "https://example.test/tracking/" + "a" * 48}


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
    with patch("apps.channels.providers.messenger.graph_call", return_value={"message_id": "button-message", "recipient_id": "999"}) as provider:
        with pytest.raises(ValueError):
            dispatch(campaign, postback(timezone.now() - timedelta(hours=25)))
        assert dispatch(campaign, request)["message_id"] == "button-message"
        assert dispatch(campaign, request)["message_id"] == "button-message"
    provider.assert_called_once()
    assert provider.call_args.kwargs["json"]["messaging_type"] == "RESPONSE"
