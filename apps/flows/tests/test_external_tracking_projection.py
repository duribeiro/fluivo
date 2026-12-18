"""Only explicitly selected, proven single-wire flow sends reach the bridge."""

from datetime import timedelta
from io import StringIO
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from apps.channels.models import ConnectionStatus
from apps.contacts.models import ContactStatus
from apps.flows.management.commands import project_external_tracking_ack as projector
from apps.flows.models import (
    ExecutionStatus,
    ExternalCampaignHandoff,
    ExternalCampaignHandoffResume,
    ExternalHandoffState,
    FlowExecution,
    FlowVersion,
    StartedBy,
)
from apps.flows.services import published_version
from apps.flows.tests.support import connection_for, contact_for, edge, graph, node, published_flow
from apps.messaging.models import (
    ContactChannelIdentity,
    Conversation,
    Message,
    MessageDirection,
    MessageSource,
    MessageStatus,
)

pytestmark = pytest.mark.django_db

ACCOUNT = "17841400000000001"
RECIPIENT = "1234567890"
ACTUAL_RECIPIENT = "1234567891"


@pytest.fixture
def pilot(tenancy, settings, tmp_path, monkeypatch):
    connection = connection_for(tenancy.workspace, platform="instagram", external_id=ACCOUNT)
    flow = published_flow(
        tenancy.workspace, graph([node("deliver", "send_message", {"blocks": [{"type": "text", "text": "Synthetic"}]})])
    )
    bridge = Mock()
    settings.EXTERNAL_CAMPAIGN_TRACKING_SOCKET = str(tmp_path / "bridge.sock")
    monkeypatch.setattr(projector, "confirm_send", bridge)
    return tenancy.workspace, connection, flow, bridge


def receipt(pilot, *, contact=None, connection=None, flow=None, node_id="deliver", recipient=RECIPIENT, **fields):
    workspace, default_connection, default_flow, _ = pilot
    connection = connection or default_connection
    flow = flow or default_flow
    contact = contact or contact_for(workspace)
    ContactChannelIdentity.objects.create(
        contact=contact, channel_connection=connection, platform=connection.platform, platform_user_id=recipient
    )
    execution = FlowExecution.objects.create(
        flow=flow,
        flow_version=published_version(flow),
        contact=contact,
        channel_connection=connection,
        started_by=StartedBy.API,
        status=ExecutionStatus.COMPLETED,
    )
    conversation = Conversation.objects.create(contact=contact, channel_connection=connection)
    values = {
        "conversation": conversation,
        "direction": MessageDirection.OUT,
        "source": MessageSource.AUTOMATION,
        "status": MessageStatus.SENT,
        "idempotency_key": f"exec:{execution.pk}:node:{node_id}:0",
        "body": {"node_id": node_id, "blocks": [{"type": "text", "text": "Private body must stay here"}]},
        "provider_message_id": f"mid:{execution.pk}",
        "provider_recipient_id": ACTUAL_RECIPIENT,
        "send_attempts": 1,
    }
    values.update(fields)
    # Start as a row awaiting an ACK. Add timestamps after created_at, mirroring
    # the normal facade; no provider contact is made by this fixture.
    if values["provider_recipient_id"]:
        values["provider_confirmed_at"] = timezone.now() + timedelta(seconds=1)
    message = Message.objects.create(**values)
    message.dispatched_at = message.created_at + timedelta(milliseconds=1)
    message.save(update_fields=["dispatched_at"])
    return message, execution


def invoke(pilot, *args, apply=True, workspace=None, flow=None):
    default_workspace, _, default_flow, _ = pilot
    out = StringIO()
    command = [
        "--workspace",
        str((workspace or default_workspace).pk),
        "--flow",
        str((flow or default_flow).pk),
        "--node-id",
        "deliver",
    ]
    if apply:
        command.append("--apply")
    call_command("project_external_tracking_ack", *command, *args, stdout=out)
    return out.getvalue()


def test_exact_payload_dry_run_and_idempotent_replay(pilot):
    workspace, connection, flow, bridge = pilot
    message, execution = receipt(pilot)
    assert "elegíveis=1" in invoke(pilot, apply=False)
    bridge.assert_not_called()
    message.refresh_from_db()
    assert message.external_tracking_attempted_at is None

    assert "aceitas=1" in invoke(pilot)
    path, payload = bridge.call_args.args
    assert path.endswith("bridge.sock")
    assert payload == {
        "workspace_id": str(workspace.pk),
        "flow_id": str(flow.pk),
        "flow_version_id": str(execution.flow_version_id),
        "execution_id": str(execution.pk),
        "connection_id": str(connection.pk),
        "node_id": "deliver",
        "account_id": ACCOUNT,
        "recipient_id": RECIPIENT,
        "source_message_id": str(message.pk),
        "provider_message_id": message.provider_message_id,
        "provider_recipient_id": ACTUAL_RECIPIENT,
        "confirmed_at_ms": (message.provider_confirmed_at - projector._EPOCH) // timedelta(milliseconds=1),
        "send_attempts": 1,
    }
    message.refresh_from_db()
    assert message.external_tracking_projected_at is not None
    assert message.external_tracking_attempted_at is not None
    assert message.status == MessageStatus.SENT
    assert "selecionadas=0" in invoke(pilot)
    assert bridge.call_count == 1


def test_failed_projection_retries_after_cooldown_with_same_receipt(pilot):
    _, _, _, bridge = pilot
    message, execution = receipt(pilot)
    bridge.side_effect = TimeoutError
    with pytest.raises(CommandError, match="pendentes"):
        invoke(pilot)
    message.refresh_from_db()
    assert message.external_tracking_projected_at is None
    assert message.external_tracking_attempted_at is not None
    first_payload = bridge.call_args.args[1]
    assert "selecionadas=0" in invoke(pilot)
    bridge.side_effect = None
    message.external_tracking_attempted_at = timezone.now() - timedelta(minutes=6)
    message.save(update_fields=["external_tracking_attempted_at"])
    assert "aceitas=1" in invoke(pilot, "--execution", str(execution.pk))
    assert bridge.call_count == 2
    assert bridge.call_args.args[1] == first_payload


@pytest.mark.parametrize(
    "case",
    [
        "preview",
        "draft",
        "deleted",
        "failed",
        "internal",
        "wrong_node",
        "wrong_key",
        "retry_bucket",
        "wrong_body_node",
        "multiple_identities",
        "no_identity",
        "wrong_execution_contact",
        "wrong_connection",
        "two_attempts",
        "missing_ack",
        "bad_mid",
        "bad_actual",
        "early_ack",
        "deleted_contact",
        "expired_receipt",
    ],
)
def test_rejects_unproven_or_out_of_scope_receipts(pilot, case):
    workspace, connection, flow, bridge = pilot
    message, execution = receipt(pilot)
    message_updates = {}
    execution_updates = {}
    if case == "preview":
        execution_updates["preview"] = True
    elif case == "draft":
        draft = FlowVersion.objects.create(
            workspace=workspace, flow=flow, version=2, graph_json=execution.flow_version.graph_json
        )
        execution_updates["flow_version_id"] = draft.pk
    elif case == "deleted":
        message_updates["status"] = MessageStatus.DELETED
    elif case == "failed":
        message_updates["status"] = MessageStatus.FAILED
    elif case == "internal":
        message_updates.update(internal=True, provider_recipient_id="", provider_confirmed_at=None)
    elif case == "wrong_node":
        message_updates.update(idempotency_key=f"exec:{execution.pk}:node:other:0", body={"node_id": "other"})
    elif case == "wrong_key":
        message_updates["idempotency_key"] = f"exec:{execution.pk}:node:deliver:0:extra"
    elif case == "retry_bucket":
        message_updates["idempotency_key"] = f"exec:{execution.pk}:node:deliver:1"
    elif case == "wrong_body_node":
        message_updates["body"] = {"node_id": "other"}
    elif case == "multiple_identities":
        ContactChannelIdentity.objects.create(
            contact=execution.contact,
            channel_connection=connection,
            platform=connection.platform,
            platform_user_id="1234",
        )
    elif case == "no_identity":
        ContactChannelIdentity.objects.for_workspace(workspace).filter(contact=execution.contact).delete()
    elif case == "wrong_execution_contact":
        execution_updates["contact_id"] = contact_for(workspace).pk
    elif case == "wrong_connection":
        execution_updates["channel_connection_id"] = connection_for(
            workspace, platform="instagram", external_id="555"
        ).pk
    elif case == "two_attempts":
        message_updates["send_attempts"] = 2
    elif case == "missing_ack":
        message_updates.update(provider_recipient_id="", provider_confirmed_at=None)
    elif case == "bad_mid":
        message_updates["provider_message_id"] = "bad mid"
    elif case == "bad_actual":
        message_updates["provider_recipient_id"] = ACCOUNT
    elif case == "early_ack":
        message_updates["provider_confirmed_at"] = message.created_at - timedelta(seconds=1)
    elif case == "deleted_contact":
        execution.contact.status = ContactStatus.DELETED
        execution.contact.save(update_fields=["status"])
    elif case == "expired_receipt":
        message_updates["provider_confirmed_at"] = timezone.now() - timedelta(days=731)
    if message_updates:
        Message.objects.for_workspace(workspace).filter(pk=message.pk).update(**message_updates)
    if execution_updates:
        FlowExecution.objects.for_workspace(workspace).filter(pk=execution.pk).update(**execution_updates)
    invoke(pilot)
    bridge.assert_not_called()
    message.refresh_from_db()
    assert message.external_tracking_projected_at is None


def test_scope_and_historical_opt_out(pilot, other_tenancy):
    workspace, connection, flow, bridge = pilot
    message, execution = receipt(pilot, status=MessageStatus.READ)
    identity = ContactChannelIdentity.objects.for_workspace(workspace).get(contact=execution.contact)
    identity.opted_out_at = timezone.now()
    identity.save(update_fields=["opted_out_at"])
    connection.status = ConnectionStatus.DISABLED
    connection.save(update_fields=["status"])
    execution.flow_version.published = False
    execution.flow_version.save(update_fields=["published"])
    with pytest.raises(CommandError, match="Flow not found"):
        invoke(pilot, workspace=other_tenancy.workspace)
    bridge.assert_not_called()
    assert "aceitas=1" in invoke(pilot)
    assert bridge.call_count == 1
    message.refresh_from_db()
    assert message.status == MessageStatus.READ


def test_batch_limit_execution_filter_and_flow_isolation(pilot):
    workspace, _, flow, bridge = pilot
    first, first_execution = receipt(pilot, recipient="100001")
    second, second_execution = receipt(pilot, recipient="100002")
    other_flow = published_flow(
        workspace, graph([node("deliver", "send_message", {"blocks": [{"type": "text", "text": "Synthetic"}]})])
    )
    unrelated, _ = receipt(pilot, recipient="100003", flow=other_flow)

    assert "aceitas=1" in invoke(pilot, "--execution", str(second_execution.pk), "--limit", "1")
    assert bridge.call_args.args[1]["execution_id"] == str(second_execution.pk)
    assert "aceitas=1" in invoke(pilot, "--limit", "1")
    assert bridge.call_args.args[1]["execution_id"] == str(first_execution.pk)
    assert "selecionadas=0" in invoke(pilot)
    assert bridge.call_count == 2
    first.refresh_from_db()
    second.refresh_from_db()
    unrelated.refresh_from_db()
    assert first.external_tracking_projected_at is not None
    assert second.external_tracking_projected_at is not None
    assert unrelated.external_tracking_projected_at is None


def test_missing_configuration_and_required_scope_fail_safe(pilot, settings):
    _, _, _, bridge = pilot
    message, _ = receipt(pilot)
    settings.EXTERNAL_CAMPAIGN_TRACKING_SOCKET = ""
    with pytest.raises(CommandError, match="not configured"):
        invoke(pilot)
    assert "elegíveis=1" in invoke(pilot, apply=False)
    bridge.assert_not_called()
    message.refresh_from_db()
    assert message.external_tracking_attempted_at is None


def _episode_message(conversation, execution, node_id, bucket):
    message = Message.objects.create(
        conversation=conversation,
        direction=MessageDirection.OUT,
        source=MessageSource.AUTOMATION,
        status=MessageStatus.SENT,
        idempotency_key=f"exec:{execution.pk}:node:{node_id}:{bucket}",
        body={"node_id": node_id},
        provider_message_id=f"mid:{node_id}:{bucket}",
        provider_recipient_id=RECIPIENT,
        provider_confirmed_at=timezone.now(),
        send_attempts=1,
    )
    message.dispatched_at = message.created_at
    message.provider_confirmed_at = timezone.now()
    message.save(update_fields=["dispatched_at", "provider_confirmed_at"])
    return message


@pytest.fixture
def s_episodes(pilot):
    workspace, connection, _, bridge = pilot
    s_button = {"id": "S", "label": "Já estou seguindo", "action": "postback"}
    s_config = {"blocks": [{"type": "text", "text": "Synthetic"}], "buttons": [s_button]}
    delivery = {
        "blocks": [{"type": "text", "text": "Synthetic"}],
        "buttons": [{"id": "open", "label": "Abrir", "action": "url", "url": "https://example.test/material"}],
    }
    flow = published_flow(
        workspace,
        graph(
            [
                node("follow", "send_message", s_config),
                node("check", "instagram_follow"),
                node("recheck", "send_message", s_config),
                node("deliver", "send_message", delivery),
            ],
            [
                edge("follow", "btn:S", "check"),
                edge("recheck", "btn:S", "check"),
                edge("check", "cond:true", "deliver"),
                edge("check", "cond:false", "recheck"),
                edge("check", "error", "recheck"),
            ],
        ),
        name="S episodes",
    )
    contact = contact_for(workspace)
    ContactChannelIdentity.objects.create(
        contact=contact, channel_connection=connection, platform=connection.platform, platform_user_id=RECIPIENT
    )
    conversation = Conversation.objects.create(contact=contact, channel_connection=connection)
    original = Message.objects.create(
        conversation=conversation, direction=MessageDirection.IN, status=MessageStatus.READ
    )
    execution = FlowExecution.objects.create(
        flow=flow,
        flow_version=published_version(flow),
        contact=contact,
        channel_connection=connection,
        started_by=StartedBy.stamp(StartedBy.EXTERNAL_HANDOFF, "a" * 64),
        status=ExecutionStatus.COMPLETED,
    )
    owner = ExternalCampaignHandoff.objects.create(
        execution=execution,
        source_message=original,
        source_job_id="a" * 64,
        fingerprint="f" * 64,
        state=ExternalHandoffState.PROCESSING,
        action_id=uuid4(),
    )
    first = _episode_message(conversation, execution, "follow", 0)
    first.status = MessageStatus.READ
    first.save(update_fields=["status"])
    owner.state = ExternalHandoffState.COMPLETED
    owner.save(update_fields=["state", "updated_at"])
    episodes = []
    for sequence, wait_node, send_node, source in [(1, "follow", "recheck", "b"), (2, "recheck", "deliver", "c")]:
        proof = Message.objects.create(
            conversation=conversation, direction=MessageDirection.IN, status=MessageStatus.READ
        )
        resume = ExternalCampaignHandoffResume.objects.create(
            handoff=owner,
            source_message=proof,
            source_job_id=source * 64,
            fingerprint="f" * 64,
            sequence=sequence,
            wait_token=f"{sequence:032x}",
            wait_node_id=wait_node,
            handle="btn:S",
            state=ExternalHandoffState.PROCESSING,
            action_id=uuid4(),
        )
        outbound = _episode_message(conversation, execution, send_node, sequence)
        resume.state = ExternalHandoffState.COMPLETED
        resume.save(update_fields=["state", "updated_at"])
        episodes.append((resume, outbound))
    return (workspace, connection, flow, bridge), execution, first, episodes


def test_completed_s_episodes_project_distinct_real_outbound_receipts(s_episodes):
    scope, execution, first, episodes = s_episodes
    bridge = scope[3]
    assert "aceitas=3" in invoke(scope, "--node-id", "follow", "--node-id", "recheck", "--execution", str(execution.pk))
    sent_messages = [first, *(outbound for _, outbound in episodes)]
    payloads = [call.args[1] for call in bridge.call_args_list]
    assert [payload["source_message_id"] for payload in payloads] == [str(message.pk) for message in sent_messages]
    assert [payload["node_id"] for payload in payloads] == ["follow", "recheck", "deliver"]
    assert [payload["provider_message_id"] for payload in payloads] == [
        message.provider_message_id for message in sent_messages
    ]
    assert all(
        payload["source_message_id"] != str(resume.source_message_id) for payload in payloads for resume, _ in episodes
    )
    assert "selecionadas=0" in invoke(scope, "--node-id", "follow", "--node-id", "recheck")
    assert bridge.call_count == 3


@pytest.mark.parametrize(
    "case",
    [
        "invented_bucket",
        "unfinished",
        "wrong_source_contact",
        "same_source_as_initial",
        "wrong_wait",
        "wrong_node",
        "missing_prompt_ack",
        "wrong_actual_recipient",
        "late_message",
    ],
)
def test_s_projection_refuses_missing_or_inconsistent_episode_proof(s_episodes, case):
    scope, execution, _, episodes = s_episodes
    workspace, connection, _, bridge = scope
    resume, delivery = episodes[-1]
    if case == "invented_bucket":
        delivery.idempotency_key = f"exec:{execution.pk}:node:deliver:3"
        delivery.save(update_fields=["idempotency_key"])
    elif case == "unfinished":
        resume.state = ExternalHandoffState.PROCESSING
        resume.save(update_fields=["state", "updated_at"])
    elif case == "wrong_source_contact":
        unrelated = Message.objects.create(
            conversation=Conversation.objects.create(contact=contact_for(workspace), channel_connection=connection),
            direction=MessageDirection.IN,
            status=MessageStatus.READ,
        )
        ExternalCampaignHandoffResume.objects.for_workspace(workspace).filter(pk=resume.pk).update(
            source_message=unrelated
        )
    elif case == "same_source_as_initial":
        ExternalCampaignHandoffResume.objects.for_workspace(workspace).filter(pk=resume.pk).update(
            source_message_id=resume.handoff.source_message_id
        )
    elif case == "wrong_wait":
        resume.handle = "btn:other"
        resume.save(update_fields=["handle"])
    elif case == "wrong_node":
        # follow is the initial prompt, not reachable after the resumed S.
        delivery.idempotency_key = f"exec:{execution.pk}:node:follow:2"
        delivery.body = {"node_id": "follow"}
        delivery.save(update_fields=["idempotency_key", "body"])
        # Original bucket-0 prompt is unrelated to this negative case.
        Message.objects.for_workspace(workspace).filter(idempotency_key=f"exec:{execution.pk}:node:follow:0").update(
            external_tracking_projected_at=timezone.now()
        )
    elif case == "missing_prompt_ack":
        previous = episodes[0][1]
        previous.status = MessageStatus.FAILED
        previous.save(update_fields=["status"])
    elif case == "wrong_actual_recipient":
        delivery.provider_recipient_id = ACTUAL_RECIPIENT
        delivery.save(update_fields=["provider_recipient_id"])
    elif case == "late_message":
        delivery.provider_confirmed_at = resume.updated_at + timedelta(seconds=1)
        delivery.save(update_fields=["provider_confirmed_at"])
    invoke(scope, *(("--node-id", "follow") if case == "wrong_node" else ()))
    bridge.assert_not_called()
    delivery.refresh_from_db()
    assert delivery.external_tracking_projected_at is None
