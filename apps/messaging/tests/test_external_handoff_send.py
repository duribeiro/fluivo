"""A proven external Instagram flow never re-sends an uncertain provider call."""

from datetime import timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.utils import timezone

from apps.channels.events import OutboundMessage, SendResult, SendStatus, TextBlock
from apps.channels.providers.exceptions import APIError, RateLimitError
from apps.channels.tests.fake_adapter import registered
from apps.common.platforms import Platform
from apps.flows.models import ExecutionStatus, ExternalCampaignHandoff, ExternalHandoffState, FlowExecution, StartedBy
from apps.flows.services import published_version
from apps.flows.tests.support import connection_for, contact_for, graph, node, published_flow
from apps.messaging import buckets, handlers, services
from apps.messaging.codes import Failure
from apps.messaging.models import (
    ContactChannelIdentity,
    Conversation,
    Message,
    MessageDirection,
    MessageSource,
    MessageStatus,
    OptInSource,
)
from apps.queueing.models import ActionType, ScheduledAction

pytestmark = pytest.mark.django_db
ACCOUNT = "123456"
RECIPIENT = "987654"
SOURCE = "a" * 64
OUTBOUND = OutboundMessage(blocks=(TextBlock(text="Synthetic"),), node_id="send")


@pytest.fixture
def handoff(tenancy, monkeypatch):
    workspace = tenancy.workspace
    connection = connection_for(workspace, platform=Platform.INSTAGRAM, external_id=ACCOUNT)
    contact = contact_for(workspace)
    now = timezone.now()
    identity = ContactChannelIdentity.objects.create(
        contact=contact,
        channel_connection=connection,
        platform=connection.platform,
        platform_user_id=RECIPIENT,
        opt_in=True,
        opt_in_at=now,
        opt_in_source=OptInSource.MESSAGE_IN,
        last_inbound_at=now,
        window_expires_at=now + timedelta(hours=1),
    )
    conversation = Conversation.objects.create(contact=contact, channel_connection=connection)
    proof = Message.objects.create(conversation=conversation, direction=MessageDirection.IN, status=MessageStatus.READ)
    flow = published_flow(
        workspace, graph([node("send", "send_message", {"blocks": [{"type": "text", "text": "Synthetic"}]})])
    )
    execution = FlowExecution.objects.create(
        flow=flow,
        flow_version=published_version(flow),
        contact=contact,
        channel_connection=connection,
        started_by=StartedBy.stamp(StartedBy.EXTERNAL_HANDOFF, SOURCE),
        status=ExecutionStatus.RUNNING,
    )
    ownership = ExternalCampaignHandoff.objects.create(
        execution=execution,
        source_message=proof,
        source_job_id=SOURCE,
        fingerprint="f" * 64,
        state=ExternalHandoffState.PROCESSING,
        action_id=uuid4(),
    )
    meter = Mock()
    monkeypatch.setattr(services, "_mark_plan_contact_reached", meter)
    return workspace, contact, connection, identity, conversation, execution, ownership, meter


def send(handoff, *, key=None, source=MessageSource.AUTOMATION, contact=None):
    workspace, default_contact, connection, _, _, execution, _, _ = handoff
    return services.send_outbound(
        workspace=workspace,
        contact=contact or default_contact,
        connection=connection,
        outbound=OUTBOUND,
        source=source,
        idempotency_key=key or f"exec:{execution.pk}:node:send:0",
    )


def successful_result(**fields):
    values = {
        "status": SendStatus.SENT,
        "provider_message_id": "mid:confirmed",
        "provider_recipient_id": RECIPIENT,
        "provider_confirmed_at": timezone.now(),
    }
    values.update(fields)
    return SendResult(**values)


def no_retries(handoff):
    return not ScheduledAction.objects.for_workspace(handoff[0]).filter(type=ActionType.SEND_RETRY).exists()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (APIError("down", status_code=503), Failure.PROVIDER_CONFIRMATION_UNKNOWN),
        (APIError("timeout"), Failure.PROVIDER_CONFIRMATION_UNKNOWN),
        (APIError("request timeout", status_code=408), Failure.PROVIDER_CONFIRMATION_UNKNOWN),
        (APIError("redirect", status_code=302), Failure.PROVIDER_CONFIRMATION_UNKNOWN),
        (TimeoutError("lost result"), Failure.PROVIDER_CONFIRMATION_UNKNOWN),
        (RuntimeError("adapter failed"), Failure.PROVIDER_CONFIRMATION_UNKNOWN),
        (RateLimitError(retry_after=30), Failure.RATE_LIMITED),
        (APIError("rate", status_code=429), Failure.RATE_LIMITED),
        (APIError("rejected", status_code=403), Failure.PROVIDER_REJECTED),
    ],
)
def test_external_provider_error_is_terminal(handoff, error, expected):
    calls = Mock(side_effect=error)
    with registered(Platform.INSTAGRAM) as adapter:
        adapter.send = calls
        message = send(handoff)
        duplicate = send(handoff)
    assert duplicate.pk == message.pk
    assert calls.call_count == 1
    assert message.status == MessageStatus.FAILED
    assert message.error.split(":", 1)[0] == expected
    assert message.send_attempts == 1
    assert message.dispatched_at is not None
    assert not services.has_confirmed_external_send(message)
    assert no_retries(handoff)
    handoff[-1].assert_not_called()


@pytest.mark.parametrize(
    "case",
    [
        "mid",
        "recipient",
        "timestamp",
        "bad_mid",
        "wrong_account",
        "wrong_recipient",
        "naive_timestamp",
        "early_timestamp",
        "future_timestamp",
        "malformed_result",
    ],
)
def test_external_incomplete_ack_is_unknown_without_retry(handoff, case):
    def result(*_):
        changes = {
            "mid": {"provider_message_id": ""},
            "recipient": {"provider_recipient_id": ""},
            "timestamp": {"provider_confirmed_at": None},
            "bad_mid": {"provider_message_id": "m" * 201},
            "wrong_account": {"provider_recipient_id": ACCOUNT},
            "wrong_recipient": {"provider_recipient_id": "112233"},
            "naive_timestamp": {"provider_confirmed_at": timezone.now().replace(tzinfo=None)},
            "early_timestamp": {"provider_confirmed_at": timezone.now() - timedelta(hours=1)},
            "future_timestamp": {"provider_confirmed_at": timezone.now() + timedelta(minutes=2)},
        }
        return object() if case == "malformed_result" else successful_result(**changes[case])

    with registered(Platform.INSTAGRAM) as adapter:
        adapter.send = Mock(side_effect=result)
        message = send(handoff)
        adapter.send.assert_called_once()
    message.refresh_from_db()
    assert message.status == MessageStatus.FAILED
    assert message.error == Failure.PROVIDER_CONFIRMATION_UNKNOWN
    assert (message.provider_message_id, message.provider_recipient_id, message.provider_confirmed_at) == ("", "", None)
    assert no_retries(handoff)
    handoff[-1].assert_not_called()


def test_exact_receipt_is_sent_and_duplicate_mid_is_terminal(handoff):
    with registered(Platform.INSTAGRAM) as adapter:
        adapter.send = Mock(side_effect=lambda *_: successful_result())
        first = send(handoff)
        assert first.status == MessageStatus.SENT
        assert services.has_confirmed_external_send(first)
        assert adapter.send.call_args.args[-1].instagram_campaign_template is True
        second = send(handoff, key=f"exec:{handoff[5].pk}:node:another:0")
        assert adapter.send.call_count == 2
    assert second.status == MessageStatus.FAILED
    assert second.error == Failure.PROVIDER_CONFIRMATION_UNKNOWN
    assert second.provider_message_id == ""
    assert second.provider_recipient_id == ""
    assert second.provider_confirmed_at is None
    first.refresh_from_db()
    assert services.has_confirmed_external_send(first)
    handoff[-1].assert_called_once()
    assert no_retries(handoff)


def test_explicit_postback_is_derived_from_receipt_and_not_message_body(handoff):
    owner = handoff[6]
    owner.continuation_payload = "GUIA_SEGUI"
    owner.save(update_fields=["continuation_payload"])
    with registered(Platform.INSTAGRAM) as adapter:
        adapter.send = Mock(side_effect=lambda *_: successful_result())
        message = send(handoff)
        assert message.status == MessageStatus.SENT
        assert adapter.send.call_args.args[-1].instagram_campaign_postback_payload == "GUIA_SEGUI"
    assert "instagram_campaign_postback_payload" not in message.body


def test_external_bucket_deferral_is_terminal_before_provider_call(handoff, monkeypatch):
    monkeypatch.setattr(buckets, "try_acquire", lambda *_: buckets.Deferred(wait_seconds=30))
    with registered(Platform.INSTAGRAM) as adapter:
        adapter.send = Mock(side_effect=AssertionError("provider should not be reached"))
        message = send(handoff)
        adapter.send.assert_not_called()
    message.refresh_from_db()
    assert (message.status, message.error, message.send_attempts, message.dispatched_at) == (
        MessageStatus.FAILED,
        Failure.RATE_DEFERRED,
        0,
        None,
    )
    assert no_retries(handoff)
    handoff[-1].assert_not_called()


def test_external_ambiguous_identity_never_reaches_adapter(handoff):
    workspace, contact, connection, _, _, _, _, _ = handoff
    ContactChannelIdentity.objects.create(
        contact=contact,
        channel_connection=connection,
        platform=connection.platform,
        platform_user_id="223344",
        opt_in=True,
        opt_in_at=timezone.now(),
        opt_in_source=OptInSource.MESSAGE_IN,
        last_inbound_at=timezone.now(),
        window_expires_at=timezone.now() + timedelta(hours=1),
    )
    with registered(Platform.INSTAGRAM) as adapter:
        adapter.send = Mock(side_effect=AssertionError("ambiguous recipient must not be sent"))
        message = send(handoff)
        adapter.send.assert_not_called()
    assert message.status == MessageStatus.FAILED
    assert message.error == "no_identity"
    assert message.send_attempts == 0
    assert no_retries(handoff)
    handoff[-1].assert_not_called()


@pytest.mark.parametrize("invalid", ["0", ACCOUNT, "not-a-number", "9" * 31])
def test_external_invalid_identity_never_reaches_adapter(handoff, invalid):
    identity = handoff[3]
    identity.platform_user_id = invalid
    identity.save(update_fields=["platform_user_id"])
    with registered(Platform.INSTAGRAM) as adapter:
        adapter.send = Mock(side_effect=AssertionError("invalid recipient must not be sent"))
        message = send(handoff)
        adapter.send.assert_not_called()
    assert message.status == MessageStatus.FAILED
    assert message.error == "no_identity"
    assert message.send_attempts == 0
    assert no_retries(handoff)


def test_ordinary_instagram_send_preserves_provider_reported_recipient(handoff):
    with registered(Platform.INSTAGRAM) as adapter:
        adapter.send = Mock(side_effect=lambda *_: successful_result(provider_recipient_id="112233"))
        message = send(handoff, key="ordinary-send")
    assert message.status == MessageStatus.SENT
    assert message.provider_recipient_id == "112233"
    assert no_retries(handoff)
    handoff[-1].assert_called_once()


@pytest.mark.parametrize("case", ["unknown", "existing_mid", "reopened_claim", "precall"])
def test_old_retry_action_never_reopens_external_provider_call(handoff, monkeypatch, case):
    _, _, _, _, conversation, execution, _, _ = handoff
    message = Message.objects.create(
        conversation=conversation,
        direction=MessageDirection.OUT,
        source=MessageSource.AUTOMATION,
        idempotency_key=f"exec:{execution.pk}:node:send:0",
        body=OUTBOUND.to_body(),
        status=MessageStatus.QUEUED,
        dispatched_at=None if case in ("reopened_claim", "precall") else timezone.now(),
        send_attempts=0 if case == "precall" else 1,
        provider_message_id="mid:unproven" if case == "existing_mid" else "",
    )
    action = handlers.schedule_send_retry(message)
    with registered(Platform.INSTAGRAM) as adapter:
        adapter.send = Mock(side_effect=AssertionError("retry must not reach provider"))
        handlers.handle_send_retry(action.payload, action)
        adapter.send.assert_not_called()
    message.refresh_from_db()
    assert message.status == MessageStatus.FAILED
    assert message.error == (Failure.RATE_DEFERRED if case == "precall" else Failure.PROVIDER_CONFIRMATION_UNKNOWN)
    assert message.send_attempts == (0 if case == "precall" else 1)
    assert message.provider_message_id == ""
    handoff[-1].assert_not_called()


@pytest.mark.parametrize("case", ["completed", "ambiguous", "invented_bucket", "prepared"])
def test_external_dispatch_requires_the_processing_episode(handoff, case):
    _, _, _, _, _, execution, ownership, _ = handoff
    key = f"exec:{execution.pk}:node:send:0"
    if case == "invented_bucket":
        key = f"exec:{execution.pk}:node:send:123"
    else:
        ownership.state = case
        if case == "prepared":
            ownership.action_id = None
        ownership.save(update_fields=["state", "action_id"])
    with registered(Platform.INSTAGRAM) as adapter:
        adapter.send = Mock(side_effect=AssertionError("nonprocessing episode cannot send"))
        message = send(handoff, key=key)
        adapter.send.assert_not_called()
    assert message.status == MessageStatus.FAILED
    assert message.error == Failure.PROVIDER_CONFIRMATION_UNKNOWN
    assert message.send_attempts == 0
    assert no_retries(handoff)


@pytest.mark.parametrize("case", ["no_relation", "wrong_marker", "wrong_contact", "malformed_key", "nonautomation"])
def test_other_instagram_sends_keep_existing_retry_policy(handoff, case):
    workspace, contact, connection, _, _, execution, _, _ = handoff
    key = f"exec:{execution.pk}:node:send:0"
    args = {"key": key}
    if case == "no_relation":
        unproved = FlowExecution.objects.create(
            flow=execution.flow,
            flow_version=execution.flow_version,
            contact=contact,
            channel_connection=connection,
            started_by=execution.started_by,
            status=ExecutionStatus.COMPLETED,
        )
        args["key"] = f"exec:{unproved.pk}:node:send:0"
    elif case == "wrong_marker":
        execution.started_by = StartedBy.API
        execution.save(update_fields=["started_by"])
    elif case == "wrong_contact":
        other = contact_for(workspace)
        ContactChannelIdentity.objects.create(
            contact=other,
            channel_connection=connection,
            platform=connection.platform,
            platform_user_id="87654",
            opt_in=True,
            opt_in_at=timezone.now(),
            opt_in_source=OptInSource.MESSAGE_IN,
            last_inbound_at=timezone.now(),
            window_expires_at=timezone.now() + timedelta(hours=1),
        )
        args["contact"] = other
    elif case == "malformed_key":
        args["key"] += ":extra"
    elif case == "nonautomation":
        args["source"] = MessageSource.API
    with registered(Platform.INSTAGRAM) as adapter:
        adapter.send = Mock(side_effect=APIError("down", status_code=503))
        message = send(handoff, **args)
        assert adapter.send.call_args.args[-1].instagram_campaign_template is False
    assert message.status == MessageStatus.QUEUED
    assert not no_retries(handoff)
