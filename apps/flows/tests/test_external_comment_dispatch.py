"""Durable initial comment sends and independent public acknowledgements."""

import hashlib
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from django.db import connection, transaction
from django.utils import timezone

from apps.channels.providers import instagram
from apps.channels.providers.exceptions import APIError
from apps.channels.views_webhooks import _record_for
from apps.flows import external_comment_dispatch as dispatch
from apps.flows.external_campaign_handoff import HandoffRejectedError
from apps.flows.models import ExternalCampaignComment, ExternalCommentState, HandledComment
from apps.flows.tests.support import connection_for
from apps.messaging.models import ContactChannelIdentity, Message, MessageStatus
from tests.support import create_tenancy

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def campaign(settings, monkeypatch):
    workspace = create_tenancy("comment-pilot").workspace
    channel = connection_for(workspace, platform="instagram", external_id="123")
    settings.EXTERNAL_HANDOFF_CONNECTION_IDS = {str(channel.pk)}
    raw = {
        "field": "comments",
        "value": {"id": "345", "from": {"id": "234", "username": "synthetic.user"}, "media": {"id": "456"}, "text": "TESTE"},
    }
    events = instagram._comment_event(channel, raw, raw["value"], "123", timezone.now())
    _record_for(channel, events)
    raw_json = json.dumps(raw)
    payload = {
        "workspace_id": str(workspace.pk),
        "connection_id": str(channel.pk),
        "source_job_id": "a" * 64,
        "account_id": "123",
        "recipient_id": "234",
        "comment_id": "345",
        "post_id": "456",
        "raw_json": raw_json,
        "raw_sha256": hashlib.sha256(raw_json.encode()).hexdigest(),
        "private_text": "Quer receber o material?",
        "public_text": "Confira o Direct!",
        "refusal_public_text": "Me mande TESTE pelo Direct.",
        "button": {"title": "Quero receber", "payload": "IGC:synthetic:Q"},
    }
    monkeypatch.setattr(instagram, "access_token", lambda channel: "synthetic-token")
    send = Mock(side_effect=[{"message_id": "synthetic-mid", "recipient_id": "876"}, {"id": "567"}])
    monkeypatch.setattr(instagram, "call", send)
    return channel, payload, send


def test_exact_private_reply_then_public_reply_and_replay(campaign):
    channel, payload, send = campaign
    assert dispatch.prepare(payload) == {"private_state": "prepared", "public_state": "prepared"}
    assert not send.called
    assert instagram._pending_private_reply(channel, SimpleNamespace(platform_user_id="234")) is None
    result = dispatch.dispatch(payload)
    assert result["private_state"] == result["public_state"] == "confirmed"
    assert result["recipient_id"] == "876"  # Meta's authoritative identity.
    assert result["message_id"] == "synthetic-mid"
    assert result["public_reply_id"] == "567"
    assert result["inbox_projected"] is True
    assert send.call_args_list[0].args == (
        "synthetic-token",
        "123/messages",
        {
            "recipient": {"comment_id": "345"},
            "message": {
                "attachment": {
                    "type": "template",
                    "payload": {
                        "template_type": "button",
                        "text": payload["private_text"],
                        "buttons": [{"type": "postback", **payload["button"]}],
                    },
                },
            },
        },
    )
    assert send.call_args_list[0].kwargs == {"classify_privacy_refusal": True, "timeout": 12.0}
    assert send.call_args_list[1].args == ("synthetic-token", "345/replies", {"message": payload["public_text"]})
    assert send.call_args_list[1].kwargs == {"timeout": 12.0}
    assert dispatch.prepare(payload) == dispatch.dispatch(payload) == result
    assert send.call_count == 2
    row = HandledComment.objects.for_workspace(channel.workspace_id).get()
    assert row.private_reply_sent_at is not None and row.public_reply_sent_at is not None
    message = Message.objects.for_workspace(channel.workspace_id).get()
    assert message.status == MessageStatus.SENT and message.provider_message_id == "synthetic-mid"
    identity = ContactChannelIdentity.objects.for_workspace(channel.workspace_id).get(platform_user_id="876")
    assert identity.last_inbound_at is None and identity.window_expires_at is None
    assert identity.extra.get("username") == "synthetic.user"
    assert identity.contact.display_name == "@synthetic.user"


@pytest.mark.parametrize(
    "activity,expected",
    [(None, "confirmed"), ("read", "excluded"), ("inbound", "excluded"), ("uncertain", "ambiguous")],
)
def test_recovery_uses_only_public_comment_and_durable_result(campaign, monkeypatch, activity, expected):
    channel, payload, send = campaign
    dispatch.prepare(payload)
    initial = dispatch.dispatch(payload)
    recovery = {
        key: payload[key] for key in ("workspace_id", "connection_id", "source_job_id", "account_id", "comment_id")
    }
    recovery.update(recipient_id=initial["recipient_id"], message_id=initial["message_id"])
    row = HandledComment.objects.for_workspace(channel.workspace_id).get()
    due = row.private_reply_sent_at + timedelta(hours=24)
    monkeypatch.setattr(dispatch.timezone, "now", lambda: due - timedelta(milliseconds=1))
    with pytest.raises(HandoffRejectedError):
        dispatch.recover(recovery)
    assert send.call_count == 2
    if activity == "read":
        Message.objects.for_workspace(channel.workspace_id).update(status=MessageStatus.READ)
    if activity == "inbound":
        ContactChannelIdentity.objects.for_workspace(channel.workspace_id).update(
            last_inbound_at=due - timedelta(minutes=1)
        )
    monkeypatch.setattr(dispatch.timezone, "now", lambda: due)
    send.side_effect = None
    send.return_value = {} if activity == "uncertain" else {"id": "678"}
    with pytest.raises(HandoffRejectedError):
        dispatch.recover({**recovery, "recipient_id": "987"})
    result = dispatch.recover(recovery)
    assert result["state"] == expected
    assert dispatch.inspect_recovery(recovery) == dispatch.recover(recovery) == result
    assert send.call_count == (2 if expected == "excluded" else 3)
    if expected != "excluded":
        assert send.call_args.args == ("synthetic-token", "345/replies", {"message": dispatch.RECOVERY_TEXT})
        assert send.call_args.kwargs == {"timeout": 12.0}
    assert Message.objects.for_workspace(channel.workspace_id).count() == 1
    assert ContactChannelIdentity.objects.for_workspace(channel.workspace_id).get().window_expires_at is None


def test_recovery_process_loss_never_repeats_public_send(campaign, monkeypatch):
    channel, payload, send = campaign
    dispatch.prepare(payload)
    initial = dispatch.dispatch(payload)
    recovery = {
        key: payload[key] for key in ("workspace_id", "connection_id", "source_job_id", "account_id", "comment_id")
    }
    recovery.update(recipient_id=initial["recipient_id"], message_id=initial["message_id"])
    row = HandledComment.objects.for_workspace(channel.workspace_id).get()
    due = row.private_reply_sent_at + timedelta(hours=24)
    monkeypatch.setattr(dispatch.timezone, "now", lambda: due)
    send.side_effect = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        dispatch.recover(recovery)
    assert dispatch.inspect_recovery(recovery) == {"state": "processing"}
    assert dispatch.recover(recovery) == {"state": "processing"}
    assert send.call_count == 3


def test_plain_reply_matches_conversation_campaign(campaign):
    _, payload, send = campaign
    payload["private_text"] = "Vamos conversar?"
    payload["button"] = None
    dispatch.prepare(payload)
    assert dispatch.dispatch(payload)["public_reply_id"] == "567"
    assert send.call_args_list[0].args[-1] == {
        "recipient": {"comment_id": "345"},
        "message": {"text": "Vamos conversar?"},
    }


@pytest.mark.parametrize("key,value", [("recipient_id", "235"), ("post_id", "457"), ("comment_id", "346")])
def test_rejects_a_comment_with_different_verified_context(campaign, key, value):
    _, payload, send = campaign
    payload[key] = value
    with pytest.raises(HandoffRejectedError):
        dispatch.prepare(payload)
    assert not send.called
    assert not ExternalCampaignComment.objects.unscoped().exists()


def test_cannot_rebind_content_or_claim_the_same_comment_twice(campaign):
    _, payload, send = campaign
    dispatch.prepare(payload)
    with pytest.raises(HandoffRejectedError):
        dispatch.dispatch({**payload, "private_text": "Different"})
    with pytest.raises(HandoffRejectedError):
        dispatch.prepare({**payload, "source_job_id": "b" * 64})
    assert not send.called


def test_private_unknown_ends_without_public_reply_or_automatic_retry(campaign):
    _, payload, send = campaign
    send.side_effect = TimeoutError
    dispatch.prepare(payload)
    assert dispatch.dispatch(payload) == {"private_state": "ambiguous", "public_state": "prepared"}
    assert dispatch.dispatch(payload) == {"private_state": "ambiguous", "public_state": "prepared"}
    assert send.call_count == 1
    receipt = ExternalCampaignComment.objects.unscoped().get()
    assert receipt.failure_detail == {"private": {"kind": "timeout"}}


def test_provider_rejection_is_recorded_without_sensitive_message(campaign):
    _, payload, send = campaign
    send.side_effect = APIError("secret-bearing-provider-response", status_code=400, code="100", subcode="2534015")
    dispatch.prepare(payload)
    assert dispatch.dispatch(payload) == {"private_state": "ambiguous", "public_state": "prepared"}
    receipt = ExternalCampaignComment.objects.unscoped().get()
    assert receipt.failure_detail == {"private": {"kind": "provider_error", "http_status": 400, "code": "100", "subcode": "2534015"}}
    assert dispatch.dispatch(payload)["private_state"] == "ambiguous"
    assert send.call_count == 1


def test_partial_ack_keeps_provider_message_id_without_inventing_recipient(campaign):
    _, payload, send = campaign
    send.side_effect = [{"message_id": "provider-message"}]
    dispatch.prepare(payload)
    assert dispatch.dispatch(payload) == {"private_state": "ambiguous", "public_state": "prepared"}
    receipt = ExternalCampaignComment.objects.unscoped().get()
    assert receipt.provider_message_id == "provider-message"
    assert receipt.provider_recipient_id == ""
    assert receipt.failure_detail == {"private": {"kind": "unconfirmed_response"}}
    assert not Message.objects.for_workspace(receipt.workspace_id).exists()
    assert send.call_count == 1


def test_explicit_privacy_refusal_sends_only_the_configured_fallback(campaign):
    _, payload, send = campaign
    send.side_effect = [
        APIError("Rejected", status_code=400, category="private_reply_refused"),
        {"id": "567"},
    ]
    dispatch.prepare(payload)
    assert dispatch.dispatch(payload) == {
        "private_state": "refused",
        "public_state": "confirmed",
        "public_reply_id": "567",
    }
    assert send.call_args_list[1].args[-1] == {"message": payload["refusal_public_text"]}
    dispatch.dispatch(payload)
    assert send.call_count == 2


def test_crash_after_provider_reservation_cannot_replay(campaign, monkeypatch):
    _, payload, send = campaign
    dispatch.prepare(payload)

    class ProcessLost(BaseException):
        pass

    def lost(*args, **kwargs):
        assert not connection.in_atomic_block
        assert ExternalCampaignComment.objects.unscoped().get().private_state == ExternalCommentState.PROCESSING
        raise ProcessLost

    send.side_effect = lost
    with pytest.raises(ProcessLost):
        dispatch.dispatch(payload)
    assert dispatch.dispatch(payload) == {"private_state": "processing", "public_state": "prepared"}
    assert send.call_count == 1


def test_public_unknown_keeps_private_ack_and_never_repeats_either(campaign):
    _, payload, send = campaign
    send.side_effect = [{"message_id": "synthetic-mid", "recipient_id": "876"}, TimeoutError()]
    dispatch.prepare(payload)
    result = dispatch.dispatch(payload)
    assert result["private_state"] == "confirmed"
    assert result["public_state"] == "ambiguous"
    assert result["message_id"] == "synthetic-mid"
    assert dispatch.dispatch(payload) == result
    assert send.call_count == 2


def test_outer_transaction_cannot_issue_provider_calls(campaign):
    _, payload, send = campaign
    dispatch.prepare(payload)
    with transaction.atomic(), pytest.raises(HandoffRejectedError):
        dispatch.dispatch(payload)
    assert not send.called


@pytest.mark.parametrize(
    "status,error,category",
    [
        (400, {"message": "This account doesn't accept message requests"}, "private_reply_refused"),
        (400, {"error_user_msg": "Não aceita solicitações de mensagem"}, "private_reply_refused"),
        (400, {"message": "Invalid access token"}, ""),
        (500, {"message": "This account doesn't accept message requests"}, ""),
    ],
)
def test_private_reply_error_classifier(status, error, category):
    response = httpx.Response(status, json={"error": error})
    assert instagram._private_reply_error(response) == category


def test_graph_error_carries_meta_subcode_but_not_raw_message(monkeypatch):
    response = httpx.Response(400, json={"error": {"code": 100, "error_subcode": 2534015, "message": "confidential provider detail"}})
    with httpx.Client(transport=httpx.MockTransport(lambda request: response)) as client:
        monkeypatch.setattr(instagram, "_client", lambda: client)
        with pytest.raises(APIError) as exc:
            instagram.call("synthetic-token", "123/messages", {}, timeout=12.0)
    assert exc.value.code == "100"
    assert exc.value.subcode == "2534015"
    assert "confidential" not in str(exc.value)


def test_transport_timeout_is_distinguished_from_http_rejection(monkeypatch):
    def timeout(request):
        raise httpx.ReadTimeout("private response details", request=request)

    with httpx.Client(transport=httpx.MockTransport(timeout)) as client:
        monkeypatch.setattr(instagram, "_client", lambda: client)
        with pytest.raises(APIError) as exc:
            instagram.call("synthetic-token", "123/messages", {}, timeout=12.0)
    assert dispatch._failure(exc.value) == {"kind": "timeout"}
