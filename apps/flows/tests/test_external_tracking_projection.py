"""Only explicitly selected, proven single-wire flow sends reach the bridge."""

from datetime import timedelta
from io import StringIO
from unittest.mock import Mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from apps.channels.models import ConnectionStatus
from apps.contacts.models import ContactStatus
from apps.flows.management.commands import project_external_tracking_ack as projector
from apps.flows.models import ExecutionStatus, FlowExecution, FlowVersion, StartedBy
from apps.flows.services import published_version
from apps.flows.tests.support import connection_for, contact_for, graph, node, published_flow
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
