"""PostgreSQL proof of the privileged handoff's durable prepare/arm boundary."""

import hashlib
import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import close_old_connections, connection, transaction
from django.utils import timezone

from apps.channels.models import WebhookEventLog
from apps.channels.providers.instagram import _messaging_events
from apps.channels.views_webhooks import _record_for
from apps.contacts import erasure
from apps.contacts.models import ContactErasure, ErasureSource
from apps.flows import external_campaign_handoff as handoff
from apps.flows import messaging as flow_messaging
from apps.flows.engine import runner
from apps.flows.engine.graph import Graph
from apps.flows.engine.results import Continue
from apps.flows.engine.waits import NotConsumed, attempt_resume
from apps.flows.models import (
    ExecutionStatus,
    ExternalCampaignHandoff,
    ExternalCampaignHandoffResume,
    ExternalHandoffState,
    FlowExecution,
    StartedBy,
)
from apps.flows.services import published_version, take_offline
from apps.flows.tests.support import connection_for, edge, graph, node, node_runtime, published_flow
from apps.flows.triggers.hooks import Stage, register_hook
from apps.messaging.models import ContactChannelIdentity, Message, MessageDirection, MessageSource, MessageStatus
from apps.queueing.locks import contact_lock
from apps.queueing.models import ActionStatus, ActionType, ScheduledAction
from apps.queueing.tests.support import contact_lock_is_held, make_action, temporary_handler
from apps.queueing.worker import claim_batch, process_action
from tests.support import create_tenancy

pytestmark = pytest.mark.django_db
ACCOUNT = "123456"
RECIPIENT = "987654"
SOURCE = "a" * 64


@pytest.fixture
def pilot(db, settings):
    workspace = create_tenancy("external-handoff").workspace
    channel = connection_for(workspace, platform="instagram", external_id=ACCOUNT)
    settings.EXTERNAL_HANDOFF_CONNECTION_IDS = {str(channel.pk)}
    send_config = {
        "blocks": [{"type": "text", "text": "x" * 700}],
        "buttons": [
            {
                "id": "S",
                "action": "postback",
                "label": "Já estou seguindo",
                "aliases": ["já estou seguindo", "ja estou seguindo"],
            }
        ],
    }
    flow = published_flow(
        workspace,
        graph(
            [
                node("follow", "send_message", send_config),
                node("follow_check_s", "instagram_follow"),
                node("recheck", "send_message", send_config),
                node("follow_check_recheck", "instagram_follow"),
            ],
            [
                edge("follow", "btn:S", "follow_check_s"),
                edge("follow_check_s", "cond:false", "recheck"),
                edge("recheck", "btn:S", "follow_check_recheck"),
                edge("follow_check_recheck", "cond:false", "recheck"),
            ],
        ),
    )
    version = published_version(flow)
    assert version is not None
    raw = {
        "sender": {"id": RECIPIENT},
        "recipient": {"id": ACCOUNT},
        "timestamp": int(timezone.now().timestamp() * 1000),
        "postback": {"mid": "synthetic-q-mid", "payload": "synthetic-Q"},
    }
    # The actual provider normalizer and persistence/dispatch seam create both
    # proof rows. Their caller would have verified Meta's signature beforehand.
    events = _messaging_events(channel, raw, {"id": ACCOUNT})
    _record_for(channel, events)
    proof = Message.objects.for_workspace(workspace).get(idempotency_key="in:ig:pb:synthetic-q-mid")
    payload = {
        "workspace_id": str(workspace.pk),
        "flow_id": str(flow.pk),
        "flow_version_id": str(version.pk),
        "connection_id": str(channel.pk),
        "account_id": ACCOUNT,
        "recipient_id": RECIPIENT,
        "source_job_id": SOURCE,
        "source_message_id": str(proof.pk),
        "variables": {handoff.NAME_SUFFIX: ", Ada"},
    }
    return workspace, channel, flow, proof, payload


def _receipt(pilot):
    return ExternalCampaignHandoff.objects.for_workspace(pilot[0]).get(source_job_id=SOURCE)


def _arm(pilot, execution):
    return handoff.arm({"workspace_id": str(pilot[0].pk), "source_job_id": SOURCE, "execution_id": execution})


def _claim(pilot):
    prepared = handoff.prepare(pilot[4])
    armed = _arm(pilot, prepared["execution_id"])
    found = [action for action in claim_batch() if str(action.pk) == armed["action_id"]]
    assert len(found) == 1
    return found[0]


def _fake_sender(pilot, monkeypatch, *, status=MessageStatus.SENT, ack=True):
    """Persist synthetic provider receipts; no provider I/O or fabricated app state."""
    calls = []

    def send(**kwargs):
        calls.append(kwargs)
        now = timezone.now()
        fields = (
            {
                "provider_message_id": f"synthetic-out-{len(calls)}",
                "provider_recipient_id": RECIPIENT,
                "provider_confirmed_at": now,
                "dispatched_at": now,
                "send_attempts": 1,
            }
            if ack
            else {}
        )
        return Message.objects.create(
            conversation=pilot[3].conversation,
            direction=MessageDirection.OUT,
            source=MessageSource.AUTOMATION,
            status=status,
            body=kwargs["outbound"].to_body(),
            idempotency_key=kwargs["idempotency_key"],
            **fields,
        )

    monkeypatch.setattr(flow_messaging, "send_outbound", send)
    return calls


def test_prepare_replay_arms_one_job_without_running(pilot, monkeypatch):
    never = Mock(side_effect=AssertionError("Prepare/arm must never run the graph"))
    monkeypatch.setattr(handoff, "_run", never)
    prepared = handoff.prepare(pilot[4])
    assert prepared["state"] == "prepared"
    assert handoff.prepare(pilot[4]) == prepared
    receipt = _receipt(pilot)
    execution = receipt.execution
    assert execution.status == ExecutionStatus.RUNNING
    assert execution.current_node_id == "follow"
    assert execution.channel_connection_id == pilot[1].pk
    assert execution.contact_id == pilot[3].conversation.contact_id
    assert execution.variables == {handoff.NAME_SUFFIX: ", Ada"}
    assert execution.started_by == StartedBy.stamp(StartedBy.EXTERNAL_HANDOFF, SOURCE)
    assert not execution.preview
    assert (
        not ScheduledAction.objects.for_workspace(pilot[0]).filter(type=ActionType.EXTERNAL_CAMPAIGN_HANDOFF).exists()
    )
    altered = {**pilot[4], "variables": {handoff.NAME_SUFFIX: ", Other"}}
    with pytest.raises(handoff.HandoffRejectedError):
        handoff.prepare(altered)
    with pytest.raises(handoff.HandoffRejectedError):
        handoff.prepare({**pilot[4], "source_job_id": "b" * 64})
    armed = _arm(pilot, prepared["execution_id"])
    assert armed["state"] == "armed"
    assert _arm(pilot, prepared["execution_id"]) == armed
    action = ScheduledAction.objects.for_workspace(pilot[0]).get(pk=armed["action_id"])
    assert action.max_attempts == 1 and action.attempts == 0
    assert action.contact_id == execution.contact_id
    assert action.payload == {"handoff_id": str(receipt.pk)}
    assert action.type == ActionType.EXTERNAL_CAMPAIGN_HANDOFF
    never.assert_not_called()


@pytest.mark.parametrize(
    "key",
    ("workspace_id", "flow_id", "flow_version_id", "connection_id", "source_message_id", "account_id", "recipient_id"),
)
def test_prepare_rejects_foreign_context(pilot, key):
    from uuid import uuid4

    wrong = "111" if key in ("account_id", "recipient_id") else str(uuid4())
    with pytest.raises(handoff.HandoffRejectedError):
        handoff.prepare({**pilot[4], key: wrong})
    assert not ExternalCampaignHandoff.objects.for_workspace(pilot[0]).exists()


def test_prepare_requires_dedicated_allowlist_and_bounded_suffix(pilot, settings):
    settings.EXTERNAL_HANDOFF_CONNECTION_IDS = set()
    with pytest.raises(handoff.HandoffRejectedError):
        handoff.prepare(pilot[4])
    settings.EXTERNAL_HANDOFF_CONNECTION_IDS = {str(pilot[1].pk)}
    for suffix in (", " + "a" * 41, ", 1Ada", ", -Ada", ", Ana-Maria", ", D'Ana", "<tag>", "Ada", ", Ada\n"):
        with pytest.raises(handoff.HandoffRejectedError):
            handoff.prepare({**pilot[4], "variables": {handoff.NAME_SUFFIX: suffix}})
    prepared = handoff.prepare({**pilot[4], "variables": {handoff.NAME_SUFFIX: ", Ana"}})
    assert prepared["state"] == "prepared"
    assert _receipt(pilot).execution.variables == {handoff.NAME_SUFFIX: ", Ana"}


@pytest.mark.parametrize(
    "case",
    (
        "no_log",
        "unprocessed",
        "wrong_sender",
        "read",
        "echo",
        "old",
        "future",
        "deleted",
        "optout",
        "window",
        "no_optin",
        "agent_pause",
        "mixed_message_postback",
        "empty_passive",
    ),
)
def test_prepare_requires_real_current_inbound_proof_and_consent(pilot, case):
    workspace, channel, _, proof, payload = pilot
    log = WebhookEventLog.objects.get(connection=channel)
    if case == "no_log":
        log.delete()
    elif case == "unprocessed":
        log.status = "received"
        log.save(update_fields=["status"])
    elif case == "deleted":
        Message.objects.for_workspace(workspace).filter(pk=proof.pk).update(status=MessageStatus.DELETED)
    elif case == "agent_pause":
        conversation = proof.conversation
        conversation.automation_paused_until = timezone.now() + timedelta(minutes=30)
        conversation.save(update_fields=["automation_paused_until"])
    elif case in ("optout", "window", "no_optin"):
        changes = {
            "optout": {"opted_out_at": timezone.now(), "opt_in": False},
            "window": {"window_expires_at": timezone.now() - timedelta(seconds=1)},
            "no_optin": {"opt_in": False},
        }[case]
        ContactChannelIdentity.objects.for_workspace(workspace).filter(channel_connection=channel).update(**changes)
    else:
        if case == "wrong_sender":
            log.raw["sender"]["id"] = "111"
        elif case == "read":
            log.raw["read"] = {"mid": "synthetic"}
        elif case == "empty_passive":
            log.raw["reaction"] = {}
        elif case == "mixed_message_postback":
            log.raw["message"] = {"text": "synthetic"}
        elif case == "echo":
            log.raw["message"] = {"is_echo": True, "text": "synthetic"}
        elif case == "old":
            log.raw["timestamp"] -= 86_400_000 * 2
        elif case == "future":
            log.raw["timestamp"] += 86_400_000
        log.save(update_fields=["raw"])
    with pytest.raises(handoff.HandoffRejectedError):
        handoff.prepare(payload)
    assert not FlowExecution.objects.for_workspace(workspace).exists()
    assert not ExternalCampaignHandoff.objects.for_workspace(workspace).exists()


def test_prepare_and_arm_reject_ambiguous_contact_identity(pilot):
    workspace, channel, _, proof, payload = pilot
    contact = proof.conversation.contact
    duplicate = ContactChannelIdentity.objects.create(
        contact=contact, channel_connection=channel, platform_user_id="111111"
    )
    with pytest.raises(handoff.HandoffRejectedError):
        handoff.prepare(payload)
    duplicate.delete()
    prepared = handoff.prepare(payload)
    ContactChannelIdentity.objects.create(contact=contact, channel_connection=channel, platform_user_id="111111")
    with pytest.raises(handoff.HandoffRejectedError):
        _arm(pilot, prepared["execution_id"])
    assert _receipt(pilot).state == ExternalHandoffState.PREPARED


def test_rollback_allowlist_does_not_release_terminal_owner_to_native_routing(pilot, settings):
    workspace, channel, _, proof, payload = pilot
    prepared = handoff.prepare(payload)
    _arm(pilot, prepared["execution_id"])
    owner = _receipt(pilot)
    ExternalCampaignHandoff.objects.for_workspace(workspace).filter(pk=owner.pk).update(
        state=ExternalHandoffState.COMPLETED
    )
    FlowExecution.objects.for_workspace(workspace).filter(pk=owner.execution_id).update(status=ExecutionStatus.FAILED)
    settings.EXTERNAL_HANDOFF_CONNECTION_IDS = set()
    observed = []
    for stage in Stage:
        register_hook(
            lambda context, stage=stage: observed.append((context.event.platform_user_id, str(stage))),
            stage=stage,
            name=f"rollback-owner-{stage}",
            priority=1,
        )
    _s_event(pilot, "rollback-owned", text="synthetic")
    raw = {
        "sender": {"id": "555555"},
        "recipient": {"id": ACCOUNT},
        "timestamp": int(timezone.now().timestamp() * 1000),
        "message": {"mid": "rollback-unowned", "text": "synthetic"},
    }
    _record_for(channel, _messaging_events(channel, raw, {"id": ACCOUNT}))
    assert [stage for recipient, stage in observed if recipient == RECIPIENT] == ["hard_optout", "post_persist"]
    assert [stage for recipient, stage in observed if recipient == "555555"] == [
        "hard_optout",
        "post_persist",
        "resume",
        "trigger",
        "default_reply",
    ]
    normal_flow = published_flow(
        workspace, graph([node("native", "action", {"actions": [{"verb": "add_tag", "tag": "native"}]})])
    )
    contact = proof.conversation.contact
    with pytest.raises(runner.FlowNotRunnableError):
        runner.start_flow(contact, normal_flow, started_by="manual", connection=channel)
    other = connection_for(workspace, platform="telegram", external_id="ordinary-other")
    result = runner.start_flow(contact, normal_flow, started_by="manual", connection=other)
    assert result.status == ExecutionStatus.COMPLETED


def test_native_start_on_other_connection_cannot_supersede_live_external_owner(pilot):
    handoff.prepare(pilot[4])
    owner = _receipt(pilot)
    other_connection = connection_for(pilot[0], platform="telegram", external_id="ordinary-other-live")
    other_flow = published_flow(
        pilot[0], graph([node("native", "action", {"actions": [{"verb": "add_tag", "tag": "native"}]})])
    )
    with pytest.raises(runner.FlowNotRunnableError):
        runner.start_flow(owner.execution.contact, other_flow, started_by="manual", connection=other_connection)
    owner.execution.refresh_from_db()
    assert owner.execution.status == ExecutionStatus.RUNNING


def test_existing_live_execution_is_never_superseded(pilot):
    workspace, channel, _, proof, payload = pilot
    other = published_flow(
        workspace, graph([node("other", "action", {"actions": [{"verb": "add_tag", "tag": "other"}]})])
    )
    execution = FlowExecution.objects.create(
        flow=other,
        flow_version=published_version(other),
        channel_connection=channel,
        contact=proof.conversation.contact,
        status=ExecutionStatus.WAITING_REPLY,
        current_node_id="other",
    )
    with pytest.raises(handoff.HandoffRejectedError):
        handoff.prepare(payload)
    execution.refresh_from_db()
    assert execution.status == ExecutionStatus.WAITING_REPLY


@pytest.mark.django_db(transaction=True)
def test_prepare_and_arm_concurrent_replays_create_one_receipt_and_one_action(pilot):
    barrier = Barrier(2)

    def run_prepare():
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            return handoff.prepare(pilot[4])
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run_prepare) for _ in range(2)]
        results = [item.result(timeout=15) for item in futures]
    assert results[0] == results[1]
    execution = results[0]["execution_id"]
    barrier = Barrier(2)

    def run_arm():
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            return _arm(pilot, execution)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run_arm) for _ in range(2)]
        results = [item.result(timeout=15) for item in futures]
    assert results[0] == results[1]
    assert ExternalCampaignHandoff.objects.for_workspace(pilot[0]).count() == 1
    assert (
        ScheduledAction.objects.for_workspace(pilot[0]).filter(type=ActionType.EXTERNAL_CAMPAIGN_HANDOFF).count() == 1
    )


@pytest.mark.django_db(transaction=True)
def test_runner_sees_processing_committed_on_another_connection_and_executes_once(pilot, monkeypatch):
    calls = _fake_sender(pilot, monkeypatch)
    action = _claim(pilot)
    observed = []

    def read_other_connection():
        close_old_connections()
        try:
            return _receipt(pilot).state
        finally:
            close_old_connections()

    def inspect_and_run(execution, graph_value):
        assert connection.in_atomic_block
        assert contact_lock_is_held(execution.contact_id)
        with ThreadPoolExecutor(max_workers=1) as pool:
            observed.append(pool.submit(read_other_connection).result(timeout=5))
        return runner._run(execution, graph_value)

    monkeypatch.setattr(handoff, "_run", inspect_and_run)
    assert process_action(action) == ActionStatus.DONE
    assert observed == [ExternalHandoffState.PROCESSING]
    assert _receipt(pilot).state == ExternalHandoffState.COMPLETED
    assert _receipt(pilot).execution.status == ExecutionStatus.WAITING_REPLY
    assert len(calls) == 1 and len(calls[0]["outbound"].blocks[0].text) == 640
    assert process_action(action) == ActionStatus.DONE
    assert observed == [ExternalHandoffState.PROCESSING]


@pytest.mark.django_db(transaction=True)
def test_crash_between_provider_and_commit_never_replays(pilot, monkeypatch):
    action = _claim(pilot)
    effects = []

    class Crash(BaseException):
        pass

    def unknown(execution, graph_value):
        effects.append(str(execution.pk))
        raise Crash

    monkeypatch.setattr(handoff, "_run", unknown)
    with pytest.raises(Crash):
        process_action(action)
    assert _receipt(pilot).state == ExternalHandoffState.PROCESSING
    assert process_action(action) == ActionStatus.FAILED
    assert _receipt(pilot).state == ExternalHandoffState.AMBIGUOUS
    assert len(effects) == 1
    assert process_action(action) == ActionStatus.FAILED
    assert len(effects) == 1
    assert _arm(pilot, str(_receipt(pilot).execution_id))["state"] == "ambiguous"


@pytest.mark.django_db(transaction=True)
def test_runner_exception_and_attempt_budget_are_fail_closed(pilot, monkeypatch, caplog):
    action = _claim(pilot)
    unknown = Mock(side_effect=RuntimeError("synthetic-private-provider-payload"))
    monkeypatch.setattr(handoff, "_run", unknown)
    assert process_action(action) == ActionStatus.FAILED
    assert _receipt(pilot).state == ExternalHandoffState.AMBIGUOUS
    assert unknown.call_count == 1
    action.refresh_from_db()
    assert "synthetic-private-provider-payload" not in action.last_error
    assert "synthetic-private-provider-payload" not in caplog.text


@pytest.mark.django_db(transaction=True)
def test_budget_mutation_and_outer_transaction_do_not_send(pilot, monkeypatch):
    action = _claim(pilot)
    never = Mock(side_effect=AssertionError("must not invoke runner"))
    monkeypatch.setattr(handoff, "_run", never)
    with transaction.atomic(), pytest.raises(handoff.HandoffRejectedError):
        handoff.handle_external_campaign_handoff(action.payload, action)
    assert _receipt(pilot).state == ExternalHandoffState.ARMED
    ScheduledAction.objects.for_workspace(pilot[0]).filter(pk=action.pk).update(max_attempts=2)
    assert process_action(action) == ActionStatus.FAILED
    assert _receipt(pilot).state == ExternalHandoffState.AMBIGUOUS
    never.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_arm_and_handler_revalidate_state_and_window(pilot, monkeypatch):
    prepared = handoff.prepare(pilot[4])
    contact = pilot[3].conversation.contact
    ContactChannelIdentity.objects.for_workspace(pilot[0]).filter(contact=contact).update(opted_out_at=timezone.now())
    with pytest.raises(handoff.HandoffRejectedError):
        _arm(pilot, prepared["execution_id"])
    ContactChannelIdentity.objects.for_workspace(pilot[0]).filter(contact=contact).update(opted_out_at=None)
    action = _claim(pilot)
    take_offline(pilot[2])
    never = Mock(side_effect=AssertionError("offline flow must not run"))
    monkeypatch.setattr(handoff, "_run", never)
    assert process_action(action) == ActionStatus.FAILED
    assert _receipt(pilot).state == ExternalHandoffState.AMBIGUOUS
    never.assert_not_called()


def test_erasure_cascades_receipt_and_purges_armed_action(pilot):
    prepared = handoff.prepare(pilot[4])
    armed = _arm(pilot, prepared["execution_id"])
    contact = pilot[3].conversation.contact
    record = ContactErasure.objects.create(workspace=pilot[0], contact_id=contact.pk, source=ErasureSource.UI)
    erasure.run(record, contact=contact)
    assert not ExternalCampaignHandoff.objects.for_workspace(pilot[0]).exists()
    assert not FlowExecution.objects.for_workspace(pilot[0]).exists()
    assert not ScheduledAction.objects.for_workspace(pilot[0]).filter(pk=armed["action_id"]).exists()


def test_default_queue_handler_stays_atomic_and_contact_locked(pilot):
    contact = pilot[3].conversation.contact
    observed = []

    def ordinary(payload, action):
        observed.append((connection.in_atomic_block, contact_lock_is_held(contact.pk)))

    action = make_action(pilot[0], type="handoff-normal-probe", contact_id=contact.pk)
    with temporary_handler("handoff-normal-probe", ordinary):
        assert process_action(action) == ActionStatus.DONE
    assert observed == [(True, True)]


def test_command_uses_stdin_and_returns_only_receipt(pilot, monkeypatch):
    output = io.StringIO()
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(pilot[4])))
    call_command("external_campaign_handoff", "prepare", stdout=output)
    receipt = json.loads(output.getvalue())
    assert set(receipt) == {"execution_id", "state"}
    assert receipt["state"] == "prepared"
    malformed = json.dumps({**pilot[4], "private": "synthetic-secret"})
    monkeypatch.setattr("sys.stdin", io.StringIO(malformed))
    with pytest.raises(CommandError, match="Handoff rejeitado") as error:
        call_command("external_campaign_handoff", "prepare", stdout=io.StringIO())
    assert "synthetic-secret" not in str(error.value)


def test_resolve_requires_exact_processed_raw_and_never_dispatches(pilot, monkeypatch):
    workspace, channel, _, proof, _ = pilot
    log = WebhookEventLog.objects.get(connection=channel)
    identity = ContactChannelIdentity.objects.for_workspace(workspace).get(channel_connection=channel)
    raw = json.dumps(log.raw, separators=(",", ":"), ensure_ascii=False)
    payload = {
        "workspace_id": str(workspace.pk),
        "connection_id": str(channel.pk),
        "account_id": ACCOUNT,
        "recipient_id": RECIPIENT,
        "raw_json": raw,
        "raw_sha256": hashlib.sha256(raw.encode()).hexdigest(),
    }
    assert handoff.resolve(payload) == {"source_message_id": str(proof.pk)}
    output = io.StringIO()
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    call_command("external_campaign_handoff", "resolve", stdout=output)
    assert json.loads(output.getvalue()) == {"source_message_id": str(proof.pk)}
    changed = dict(log.raw)
    changed["postback"] = {**changed["postback"], "payload": "changed"}
    changed_json = json.dumps(changed)
    for bad in (
        {**payload, "raw_sha256": "f" * 64},
        {**payload, "recipient_id": "111"},
        {**payload, "raw_json": changed_json, "raw_sha256": hashlib.sha256(changed_json.encode()).hexdigest()},
    ):
        with pytest.raises(handoff.HandoffRejectedError):
            handoff.resolve(bad)
    log.status = "failed"
    log.save(update_fields=["status"])
    with pytest.raises(handoff.HandoffRejectedError):
        handoff.resolve(payload)
    actual = ContactChannelIdentity.objects.for_workspace(workspace).get(pk=identity.pk)
    assert actual.last_inbound_at == identity.last_inbound_at
    assert actual.window_expires_at == identity.window_expires_at
    assert Message.objects.for_workspace(workspace).count() == 1


@pytest.mark.parametrize("buttons,confirmed", [(True, True), (False, True), (True, False)])
def test_external_keyword_response_uses_original_payload_and_one_provider_attempt(
    pilot, monkeypatch, buttons, confirmed
):
    workspace, channel, _, proof, _ = pilot
    raw = json.dumps(WebhookEventLog.objects.get(connection=channel).raw)
    response_buttons = (
        [
            {"title": "Guia do sono", "payload": f"IGR:{'b' * 16}:{SOURCE}"},
            {"title": "Falar sobre a rotina", "payload": f"IGR:{'c' * 16}:{SOURCE}"},
        ]
        if buttons
        else []
    )
    payload = {
        "workspace_id": str(workspace.pk),
        "connection_id": str(channel.pk),
        "account_id": ACCOUNT,
        "recipient_id": RECIPIENT,
        "source_job_id": SOURCE,
        "raw_json": raw,
        "raw_sha256": hashlib.sha256(raw.encode()).hexdigest(),
        "text": "Qual dessas opções você estava buscando?",
        "buttons": response_buttons,
    }
    calls = []

    def provider(_token, endpoint, body):
        calls.append((endpoint, body))
        return (
            {"recipient_id": RECIPIENT, "message_id": "synthetic-menu-mid"}
            if confirmed
            else {"message_id": "incomplete"}
        )

    monkeypatch.setattr("apps.channels.providers.instagram.access_token", lambda _: "synthetic")
    monkeypatch.setattr("apps.channels.providers.instagram.call", provider)
    result = handoff.send_direct(payload)
    assert result["state"] == ("confirmed" if confirmed else "held")
    assert handoff.send_direct(payload) == result
    assert len(calls) == 1
    endpoint, body = calls[0]
    assert endpoint == "me/messages" and body["recipient"] == {"id": RECIPIENT}
    if buttons:
        assert body["message"]["attachment"]["payload"]["buttons"] == [
            {"type": "postback", **item} for item in response_buttons
        ]
    else:
        assert body["message"] == {"text": payload["text"]}
    stored = Message.objects.for_workspace(workspace).get(idempotency_key=f"external-direct:{proof.pk}:{RECIPIENT}")
    assert stored.send_attempts == 1
    with pytest.raises(handoff.HandoffRejectedError):
        handoff.send_direct({**payload, "text": "Outra mensagem"})
    assert len(calls) == 1
    assert not ExternalCampaignHandoff.objects.for_workspace(workspace).exists()
    assert (
        not ScheduledAction.objects.for_workspace(workspace).filter(type=ActionType.EXTERNAL_CAMPAIGN_HANDOFF).exists()
    )


@pytest.mark.parametrize(
    ("status", "ack"), ((MessageStatus.QUEUED, False), (MessageStatus.FAILED, False), (MessageStatus.SENT, False))
)
def test_external_send_without_confirmed_sent_ack_fails_terminal(pilot, monkeypatch, status, ack):
    prepared = handoff.prepare(pilot[4])
    _arm(pilot, prepared["execution_id"])
    ExternalCampaignHandoff.objects.for_workspace(pilot[0]).filter(source_job_id=SOURCE).update(
        state=ExternalHandoffState.PROCESSING
    )
    execution = _receipt(pilot).execution
    calls = _fake_sender(pilot, monkeypatch, status=status, ack=ack)
    with transaction.atomic(), contact_lock(execution.contact_id):
        result = runner._run(execution, Graph(execution.flow_version.graph_json))
    assert result.status == ExecutionStatus.FAILED
    assert result.current_node_id == "follow"
    assert not result.wait_config
    assert len(calls) == 1


def test_external_execution_without_processing_receipt_cannot_run(pilot, monkeypatch):
    handoff.prepare(pilot[4])
    execution = _receipt(pilot).execution
    calls = _fake_sender(pilot, monkeypatch)
    with transaction.atomic(), contact_lock(execution.contact_id):
        result = runner._run(execution, Graph(execution.flow_version.graph_json))
    assert result.status == ExecutionStatus.FAILED
    assert not calls
    assert _receipt(pilot).state == ExternalHandoffState.PREPARED


@pytest.mark.django_db(transaction=True)
def test_unconfirmed_send_commits_failed_message_and_ambiguous_receipt(pilot, monkeypatch):
    calls = _fake_sender(pilot, monkeypatch, status=MessageStatus.FAILED, ack=False)
    action = _claim(pilot)
    assert process_action(action) == ActionStatus.DONE
    receipt = _receipt(pilot)
    assert receipt.state == ExternalHandoffState.AMBIGUOUS
    assert receipt.execution.status == ExecutionStatus.FAILED
    message = Message.objects.for_workspace(pilot[0]).get(direction=MessageDirection.OUT)
    assert message.status == MessageStatus.FAILED
    assert process_action(action) == ActionStatus.FAILED
    assert len(calls) == 1


def test_handoff_graph_requires_tracking_path_and_blocks_initial_or_other_node():
    text = {"blocks": [{"type": "text", "text": "synthetic"}]}
    url_message = node(
        "delivery",
        "send_message",
        {**text, "buttons": [{"id": "open", "action": "url", "url": "{{fluivo_tracked_url}}", "label": "Open"}]},
    )
    tracker = node("register", "external_tracking_link", {"output_variable": "fluivo_tracked_url"})
    handoff._validate_graph(graph([tracker, url_message], [edge("register", "default", "delivery")]))
    invalid = [
        graph([url_message]),
        graph([tracker, url_message], [edge("register", "error", "delivery")]),
        graph([node("q", "send_message", {**text, "buttons": [{"id": "Q", "action": "postback", "label": "Q"}]})]),
        graph([node("other", "action", {"actions": [{"verb": "add_tag", "tag": "other"}]})]),
    ]
    for document in invalid:
        with pytest.raises(handoff.HandoffRejectedError):
            handoff._validate_graph(document)


def _s_event(pilot, mid, *, node_id="follow", text=None, timestamp=None, quick_reply=None, story=False, payload=None):
    workspace, channel, _, _, _ = pilot
    raw = {
        "sender": {"id": RECIPIENT},
        "recipient": {"id": ACCOUNT},
        "timestamp": timestamp if timestamp is not None else int(timezone.now().timestamp() * 1000),
    }
    if text is None:
        raw["postback"] = {"mid": mid, "payload": payload or f"{node_id}:S"}
    else:
        raw["message"] = {"mid": mid, "text": text}
        if quick_reply is not None:
            raw["message"]["quick_reply"] = {"payload": quick_reply}
        if story:
            raw["message"]["reply_to"] = {"story": {"id": "222222"}}
    events = _messaging_events(channel, raw, {"id": ACCOUNT})
    assert len(events) == 1
    _record_for(channel, events)
    proof = Message.objects.for_workspace(workspace).get(idempotency_key=f"in:{events[0].provider_event_id}")
    return proof, events[0]


def _resume_payload(pilot, proof, source):
    return {
        "workspace_id": str(pilot[0].pk),
        "execution_id": str(_receipt(pilot).execution_id),
        "source_message_id": str(proof.pk),
        "source_job_id": source,
    }


def test_segui_requires_the_explicit_published_button_alias(pilot):
    _, event = _s_event(pilot, "legacy-segui", text="SEGUI")
    doc = published_version(pilot[2]).graph_json
    execution = SimpleNamespace(
        current_node_id="follow",
        wait_config={
            "type": handoff.WAIT_BUTTONS,
            "node_id": "follow",
            "token": "a" * 32,
            "handles": {"S": "btn:S"},
            "labels": {},
            "aliases": {"segui": "S"},
        },
    )
    with pytest.raises(handoff.HandoffRejectedError):
        handoff._expected_s(execution, Graph(doc), event)
    follow = next(node for node in doc["nodes"] if node["id"] == "follow")
    follow["config"]["buttons"][0]["aliases"].append("SEGUI")
    assert handoff._expected_s(execution, Graph(doc), event)[2] == "btn:S"


@pytest.mark.parametrize("provider_payload", ["GUIA_SEGUI", "IGC:" + "a" * 16 + ":S"])
def test_exact_legacy_continuation_requires_immutable_owner_payload(pilot, provider_payload):
    request = {**pilot[4], "continuation_payload": provider_payload}
    result = handoff.prepare(request)
    assert handoff.prepare(request) == result
    assert _receipt(pilot).continuation_payload == provider_payload
    status = handoff.inspect(
        {
            "workspace_id": str(pilot[0].pk),
            "source_job_id": SOURCE,
            "execution_id": result["execution_id"],
        }
    )
    assert status["state"] == "prepared" and status["execution_status"] == ExecutionStatus.RUNNING
    with pytest.raises(handoff.HandoffRejectedError):
        handoff.prepare(pilot[4])
    _, event = _s_event(pilot, "legacy-continuation", payload=provider_payload)
    graph = Graph(published_version(pilot[2]).graph_json)
    execution = SimpleNamespace(
        current_node_id="follow",
        wait_config={
            "type": handoff.WAIT_BUTTONS,
            "node_id": "follow",
            "token": "a" * 32,
            "handles": {"S": "btn:S"},
            "labels": {},
            "aliases": {},
        },
    )
    with pytest.raises(handoff.HandoffRejectedError):
        handoff._expected_s(execution, graph, event)
    assert handoff._expected_s(execution, graph, event, continuation_payload=provider_payload)[2] == "btn:S"


def test_distinct_legacy_campaigns_can_own_separate_live_flows_for_one_contact(pilot):
    other = published_flow(pilot[0], published_version(pilot[2]).graph_json, name="Guia alternativo")
    third = published_flow(pilot[0], published_version(pilot[2]).graph_json, name="Terceiro guia")
    first = handoff.prepare({**pilot[4], "continuation_payload": "IGC:" + "a" * 16 + ":S"})
    second_proof, _ = _s_event(pilot, "fresh-guia", payload="GUIA_QUERO")
    second_request = {
        **pilot[4],
        "flow_id": str(other.pk),
        "flow_version_id": str(published_version(other).pk),
        "source_job_id": "b" * 64,
        "source_message_id": str(second_proof.pk),
        "continuation_payload": "GUIA_SEGUI",
    }
    second = handoff.prepare(second_request)
    assert first["execution_id"] != second["execution_id"]
    assert (
        handoff.arm(
            {
                "workspace_id": str(pilot[0].pk),
                "source_job_id": SOURCE,
                "execution_id": first["execution_id"],
            }
        )["state"]
        == "armed"
    )
    assert (
        handoff.arm(
            {
                "workspace_id": str(pilot[0].pk),
                "source_job_id": "b" * 64,
                "execution_id": second["execution_id"],
            }
        )["state"]
        == "armed"
    )
    third_proof, _ = _s_event(pilot, "another-q", payload="GUIA_QUERO")
    with pytest.raises(handoff.HandoffRejectedError):
        handoff.prepare(
            {
                **second_request,
                "flow_id": str(third.pk),
                "flow_version_id": str(published_version(third).pk),
                "source_job_id": "c" * 64,
                "source_message_id": str(third_proof.pk),
            }
        )


def _arm_resume(pilot, payload):
    return handoff.arm_resume({key: payload[key] for key in ("workspace_id", "execution_id", "source_job_id")})


def _claim_resume(pilot, payload):
    prepared = handoff.prepare_resume(payload)
    armed = _arm_resume(pilot, payload)
    assert _arm_resume(pilot, payload) == armed
    assert prepared["resume_id"] == armed["resume_id"]
    found = [action for action in claim_batch() if str(action.pk) == armed["action_id"]]
    assert len(found) == 1
    return found[0]


@pytest.mark.django_db(transaction=True)
def test_external_s_ownership_recheck_cycles_use_distinct_confirmed_prompt_buckets(pilot, monkeypatch):
    calls = _fake_sender(pilot, monkeypatch)
    assert process_action(_claim(pilot)) == ActionStatus.DONE
    owner = _receipt(pilot)
    initial_wait = owner.execution.wait_config["token"]
    assert owner.execution.current_node_id == "follow"
    # A confirmed prompt may have received a subsequent read receipt.
    Message.objects.for_workspace(pilot[0]).filter(direction=MessageDirection.OUT).update(status=MessageStatus.READ)
    proof, event = _s_event(pilot, "synthetic-s-one")
    assert isinstance(attempt_resume(owner.execution, event), NotConsumed)
    assert (
        runner.resume_execution(owner.execution, handle="btn:S", token=initial_wait).wait_config["token"]
        == initial_wait
    )
    with pytest.raises(runner.FlowNotRunnableError):
        runner.start_flow(owner.execution.contact, pilot[2], started_by="trigger", connection=pilot[1])
    data = _resume_payload(pilot, proof, "b" * 64)
    prepared = handoff.prepare_resume(data)
    assert handoff.prepare_resume(data) == prepared
    assert len(calls) == 1
    another, _ = _s_event(pilot, "different-source-same-wait")
    with pytest.raises(handoff.HandoffRejectedError):
        handoff.prepare_resume(_resume_payload(pilot, another, "c" * 64))
    with node_runtime("instagram_follow", lambda ctx: Continue("cond:false")):
        action = _claim_resume(pilot, data)
        assert action.max_attempts == 1
        assert process_action(action) == ActionStatus.DONE
        assert process_action(action) == ActionStatus.DONE
    owner.execution.refresh_from_db()
    assert owner.execution.current_node_id == "recheck"
    assert owner.execution.wait_config["token"] != initial_wait
    assert len(calls) == 2
    assert calls[0]["idempotency_key"].endswith(":follow:0")
    assert calls[1]["idempotency_key"].endswith(":recheck:1")
    prompt = Message.objects.for_workspace(pilot[0]).get(idempotency_key=calls[1]["idempotency_key"])
    old_ms = int(prompt.provider_confirmed_at.timestamp() * 1000) - 1000
    stale, _ = _s_event(pilot, "stale-s", node_id="recheck", timestamp=old_ms)
    wrong, _ = _s_event(pilot, "wrong-node-s", node_id="follow")
    mixed, _ = _s_event(pilot, "contradictory", text="Já estou seguindo", quick_reply="follow:Q")
    story, _ = _s_event(pilot, "story-s", text="Já estou seguindo", story=True)
    for index, rejected in enumerate((stale, wrong, mixed, story), start=4):
        with pytest.raises(handoff.HandoffRejectedError):
            handoff.prepare_resume(_resume_payload(pilot, rejected, str(index) * 64))
    second, _ = _s_event(pilot, "synthetic-s-two", text=" “JÁ ESTOU SEGUINDO” ")
    second_data = _resume_payload(pilot, second, "d" * 64)
    with node_runtime("instagram_follow", lambda ctx: Continue("cond:false")):
        assert process_action(_claim_resume(pilot, second_data)) == ActionStatus.DONE
    owner.execution.refresh_from_db()
    assert owner.execution.current_node_id == "recheck"
    assert len(calls) == 3
    assert calls[2]["idempotency_key"].endswith(":recheck:2")
    receipts = ExternalCampaignHandoffResume.objects.for_workspace(pilot[0]).order_by("sequence")
    assert list(receipts.values_list("sequence", "state")) == [(1, "completed"), (2, "completed")]
    assert handoff.prepare_resume(second_data)["state"] == "completed"


@pytest.mark.django_db(transaction=True)
def test_external_resume_processing_crash_is_durable_and_never_advanced_again(pilot, monkeypatch):
    _fake_sender(pilot, monkeypatch)
    assert process_action(_claim(pilot)) == ActionStatus.DONE
    proof, _ = _s_event(pilot, "crash-s")
    payload = _resume_payload(pilot, proof, "b" * 64)
    action = _claim_resume(pilot, payload)
    effects = []

    class Crash(BaseException):
        pass

    def unknown(execution, graph_value, handle):
        effects.append(handle)
        raise Crash

    monkeypatch.setattr(handoff, "advance", unknown)
    with pytest.raises(Crash):
        process_action(action)
    receipt = ExternalCampaignHandoffResume.objects.for_workspace(pilot[0]).get(source_job_id="b" * 64)
    assert receipt.state == ExternalHandoffState.PROCESSING
    assert process_action(action) == ActionStatus.FAILED
    receipt.refresh_from_db()
    assert receipt.state == ExternalHandoffState.AMBIGUOUS
    assert effects == ["btn:S"]
    another, _ = _s_event(pilot, "s-after-unknown")
    with pytest.raises(handoff.HandoffRejectedError):
        handoff.prepare_resume(_resume_payload(pilot, another, "c" * 64))
