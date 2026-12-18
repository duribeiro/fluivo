"""Privileged two-phase start of a flow after an independently routed inbound.

The caller owns campaign selection and the private tracking claim. Preparation
never invokes the runner. Arming arranges exactly one queue action after the
operator has provisioned that claim; it does not create or verify the private
claim itself. No public view or ordinary flow API exposes these operations.

Processing is intentionally committed *before* the runner's transaction. The
runner may call an external provider, so a crash after that boundary cannot be
retried merely because its DB writes rolled back. Processing/ambiguous receipts
require review, and completion means the runner returned, not that Meta sent
or delivered a message. There is no automatic resume or override operation.
"""

import hashlib
import hmac
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from apps.channels.events import Button, EventType, NormalizedEvent, OutboundMessage, TextBlock
from apps.channels.models import ChannelConnection, ConnectionStatus, WebhookEventLog, WebhookEventStatus
from apps.channels.providers.instagram import _messaging_events
from apps.channels.providers.meta_common import is_echo
from apps.channels.views_webhooks import MAX_RAW_BYTES, _dedup_id
from apps.common.platforms import Platform
from apps.contacts.models import ContactStatus
from apps.flows import messaging as flow_messaging
from apps.flows.engine.graph import Graph
from apps.flows.engine.runner import _run, advance
from apps.flows.engine.waits import WAIT_BUTTONS, _match_choice
from apps.flows.external_handoff_policy import is_external_handoff_connection, is_external_handoff_execution
from apps.flows.models import (
    LIVE_STATUSES,
    ExecutionStatus,
    ExternalCampaignHandoff,
    ExternalCampaignHandoffResume,
    ExternalHandoffState,
    Flow,
    FlowExecution,
    FlowStatus,
    FlowVersion,
    StartedBy,
)
from apps.flows.schema.nodes import DEFAULT_EXTERNAL_TRACKING_OUTPUT
from apps.flows.services import locked_status
from apps.messaging.ingest import inbound_idempotency_key
from apps.messaging.models import (
    ContactChannelIdentity,
    Message,
    MessageDirection,
    MessageSource,
    MessageStatus,
    OptInSource,
)
from apps.messaging.services import has_confirmed_external_send, send_outbound
from apps.queueing.locks import advisory_lock, contact_lock
from apps.queueing.models import ActionStatus, ActionType, ScheduledAction
from apps.queueing.registry import register_handler, schedule


class HandoffRejectedError(ValueError):
    """A handoff cannot proceed. Messages are safe to show to the operator."""


SOURCE = re.compile(r"[a-f0-9]{64}")
IG_ID = re.compile(r"[0-9]{1,30}")
NAME_SUFFIX = "fluivo_first_name_suffix"
SUFFIX = re.compile(r", [^\W\d_][^\W\d_'-]{0,39}")
CONTINUATION_PAYLOAD = re.compile(r"(?:GUIA_SEGUI|IGC:[a-f0-9]{16}:S)")
UUID_KEYS = ("workspace_id", "flow_id", "flow_version_id", "connection_id", "source_message_id")
PREPARE_KEYS = {*UUID_KEYS, "source_job_id", "account_id", "recipient_id"}
ARM_KEYS = {"workspace_id", "source_job_id", "execution_id"}
RESUME_KEYS = ARM_KEYS | {"source_message_id"}
RESOLVE_KEYS = {"workspace_id", "connection_id", "account_id", "recipient_id", "raw_json", "raw_sha256"}
WINDOW = timedelta(hours=24)
SKEW = timedelta(minutes=5)


def _uuid(value: Any) -> str:
    try:
        parsed = UUID(value) if isinstance(value, str) else None
    except ValueError:
        parsed = None
    if parsed is None or str(parsed) != value:
        raise HandoffRejectedError("Identificador inválido.")
    return str(parsed)


def _source(value: Any) -> str:
    if not isinstance(value, str) or SOURCE.fullmatch(value) is None:
        raise HandoffRejectedError("Identificador de origem inválido.")
    return value


def _ig_id(value: Any) -> str:
    if not isinstance(value, str) or IG_ID.fullmatch(value) is None:
        raise HandoffRejectedError("Identificador do Instagram inválido.")
    return value


def unique_json_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise HandoffRejectedError("Campos duplicados.")
        result[key] = value
    return result


def _prepare_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or not PREPARE_KEYS <= payload.keys() <= PREPARE_KEYS | {
        "variables",
        "continuation_payload",
    }:
        raise HandoffRejectedError("Campos de preparação inválidos.")
    data: dict[str, Any] = {key: _uuid(payload[key]) for key in UUID_KEYS}
    data.update(
        source_job_id=_source(payload["source_job_id"]),
        account_id=_ig_id(payload["account_id"]),
        recipient_id=_ig_id(payload["recipient_id"]),
    )
    if data["account_id"] == data["recipient_id"]:
        raise HandoffRejectedError("Conta e destinatário devem ser distintos.")
    variables = payload.get("variables", {})
    if not isinstance(variables, dict) or variables.keys() - {NAME_SUFFIX}:
        raise HandoffRejectedError("Variáveis de preparação inválidas.")
    suffix = variables.get(NAME_SUFFIX, "")
    if not isinstance(suffix, str) or (suffix and SUFFIX.fullmatch(suffix) is None):
        raise HandoffRejectedError("Saudação inválida.")
    data["variables"] = {NAME_SUFFIX: suffix}
    if "continuation_payload" in payload:
        continuation = payload["continuation_payload"]
        if not isinstance(continuation, str) or CONTINUATION_PAYLOAD.fullmatch(continuation) is None:
            raise HandoffRejectedError("Identificador de continuação inválido.")
        data["continuation_payload"] = continuation
    return data


def _canonical(data: dict[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _fingerprint(data: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(data).encode()).hexdigest()


def _result(handoff: ExternalCampaignHandoff) -> dict[str, str]:
    result = {"execution_id": str(handoff.execution_id), "state": str(handoff.state)}
    if handoff.action_id is not None:
        result["action_id"] = str(handoff.action_id)
    return result


def _resume_result(receipt: ExternalCampaignHandoffResume) -> dict[str, str]:
    result = {
        "execution_id": str(receipt.handoff.execution_id),
        "resume_id": str(receipt.pk),
        "state": str(receipt.state),
    }
    if receipt.action_id is not None:
        result["action_id"] = str(receipt.action_id)
    return result


def _message(workspace: str, message_id: str) -> Message:
    proof = (
        Message.objects.for_workspace(workspace)
        .select_related("conversation", "conversation__contact")
        .filter(pk=message_id)
        .first()
    )
    if proof is None:
        raise HandoffRejectedError("Comprovação de entrada indisponível.")
    return proof


def _connection(workspace: Any, connection_id: Any) -> ChannelConnection:
    connection = (
        ChannelConnection.objects.for_workspace(workspace)
        .filter(
            pk=connection_id,
            platform=Platform.INSTAGRAM,
            status=ConnectionStatus.ACTIVE,
        )
        .first()
    )
    if connection is None or not is_external_handoff_connection(connection):
        raise HandoffRejectedError("Conexão indisponível.")
    return connection


def _proof_event(proof: Message, connection: ChannelConnection, now: datetime) -> tuple[str, NormalizedEvent]:
    """Cross-check the persisted inbound row against its processed provider event."""
    if (
        proof.channel_connection_id != connection.pk
        or proof.conversation.channel_connection_id != connection.pk
        or proof.direction != MessageDirection.IN
        or proof.internal
        or proof.status != MessageStatus.DELIVERED
        or not proof.idempotency_key.startswith("in:")
        or not now - WINDOW < proof.created_at <= now
    ):
        raise HandoffRejectedError("Comprovação de entrada inválida.")
    provider_event_id = proof.idempotency_key.removeprefix("in:")
    log = WebhookEventLog.objects.filter(
        connection=connection,
        platform=Platform.INSTAGRAM,
        provider_event_id=provider_event_id,
        status=WebhookEventStatus.PROCESSED,
        received_at__gt=now - WINDOW,
        processed_at__isnull=False,
    ).first()
    if log is None or not isinstance(log.raw, dict):
        raise HandoffRejectedError("Evento do provedor indisponível.")
    raw = log.raw
    sender, recipient = raw.get("sender"), raw.get("recipient")
    if (
        not isinstance(sender, dict)
        or not isinstance(recipient, dict)
        or recipient.get("id") != connection.external_id
        or is_echo(raw)
        or raw.get("is_self")
        or raw.get("is_echo")
        or "read" in raw
        or "reaction" in raw
        or ("message" in raw) == ("postback" in raw)
    ):
        raise HandoffRejectedError("Evento do provedor inválido.")
    sender_id = _ig_id(sender.get("id"))
    if sender_id == connection.external_id:
        raise HandoffRejectedError("Evento do provedor inválido.")
    message, postback = raw.get("message"), raw.get("postback")
    reply_to = message.get("reply_to") if isinstance(message, dict) else None
    text_message = (
        isinstance(message, dict)
        and bool(message.get("text"))
        and "quick_reply" not in message
        and not (isinstance(reply_to, dict) and "story" in reply_to)
        and not message.get("is_deleted")
        and not message.get("is_self")
        and not message.get("is_self_reply")
    )
    has_postback = isinstance(postback, dict) and isinstance(postback.get("payload"), str) and bool(postback["payload"])
    if not text_message and not has_postback:
        raise HandoffRejectedError("Evento do provedor não é uma interação de entrada.")
    events = _messaging_events(connection, raw, {"id": connection.external_id})
    if (
        len(events) != 1
        or events[0].type not in (EventType.MESSAGE, EventType.POSTBACK)
        or events[0].platform_user_id != sender_id
        or inbound_idempotency_key(events[0]) != proof.idempotency_key
    ):
        raise HandoffRejectedError("Comprovação do evento de entrada inválida.")
    timestamp = raw.get("timestamp")
    if type(timestamp) is not int:
        raise HandoffRejectedError("Horário do evento do provedor inválido.")
    try:
        happened = datetime.fromtimestamp(timestamp / 1000, UTC)
    except (ValueError, OSError, OverflowError):
        raise HandoffRejectedError("Horário do evento do provedor inválido.") from None
    if not now - WINDOW < happened <= now + SKEW:
        raise HandoffRejectedError("Comprovação de entrada fora da janela.")
    return sender_id, events[0]


def _proof_recipient(proof: Message, connection: ChannelConnection, now: datetime) -> str:
    return _proof_event(proof, connection, now)[0]


def _identity(workspace: Any, connection: ChannelConnection, proof: Message, recipient: str, now: datetime) -> None:
    paused_until = proof.conversation.automation_paused_until
    if paused_until is not None and paused_until > now:
        raise HandoffRejectedError("Atendimento humano em andamento.")
    identities = list(
        ContactChannelIdentity.objects.for_workspace(workspace)
        .filter(
            channel_connection=connection,
            platform=Platform.INSTAGRAM,
            contact_id=proof.conversation.contact_id,
        )
        .select_related("contact")[:2]
    )
    if len(identities) != 1:
        raise HandoffRejectedError("Identidade do destinatário indisponível ou ambígua.")
    identity = identities[0]
    if (
        identity.platform_user_id != recipient
        or identity.contact.status != ContactStatus.ACTIVE
        or not identity.opt_in
        or identity.opted_out_at is not None
        or identity.opt_in_at is None
        or identity.opt_in_at > now
        or identity.opt_in_source not in OptInSource.values
        or identity.last_inbound_at is None
        or not now - WINDOW < identity.last_inbound_at <= now
        or identity.window_expires_at is None
        or identity.window_expires_at <= now
    ):
        raise HandoffRejectedError("Destinatário sem autorização ou janela válida.")


def resolve(payload: Any) -> dict[str, str]:
    """Read the exact already-processed webhook item and return its inbound row UUID.

    The hash binds the dispatcher's originally serialized JSON string. It is
    not a signature; the already verified, processed webhook log is the proof.
    This never dispatches the item, creates an identity or updates its window.
    """
    if not isinstance(payload, dict) or payload.keys() != RESOLVE_KEYS:
        raise HandoffRejectedError("Campos de localização inválidos.")
    workspace = _uuid(payload["workspace_id"])
    connection = _connection(workspace, _uuid(payload["connection_id"]))
    account = _ig_id(payload["account_id"])
    recipient = _ig_id(payload["recipient_id"])
    raw_json, raw_sha256 = payload["raw_json"], payload["raw_sha256"]
    if (
        account != connection.external_id
        or account == recipient
        or not isinstance(raw_json, str)
        or not isinstance(raw_sha256, str)
        or SOURCE.fullmatch(raw_sha256) is None
    ):
        raise HandoffRejectedError("Contexto de localização inválido.")
    encoded = raw_json.encode("utf-8")
    if len(encoded) > MAX_RAW_BYTES or not hmac.compare_digest(hashlib.sha256(encoded).hexdigest(), raw_sha256):
        raise HandoffRejectedError("Comprovação do conteúdo inválida.")
    raw = json.loads(raw_json, object_pairs_hook=unique_json_fields)
    if not isinstance(raw, dict):
        raise HandoffRejectedError("Evento de origem inválido.")
    sender, receiver = raw.get("sender"), raw.get("recipient")
    if (
        not isinstance(sender, dict)
        or not isinstance(receiver, dict)
        or sender.get("id") != recipient
        or receiver.get("id") != account
        or type(raw.get("timestamp")) is not int
    ):
        raise HandoffRejectedError("Evento de origem incompatível.")
    events = _messaging_events(connection, raw, {"id": account})
    if len(events) != 1 or events[0].type not in (EventType.MESSAGE, EventType.POSTBACK):
        raise HandoffRejectedError("Evento de origem não é uma interação de entrada.")
    event = events[0]
    if event.platform_user_id != recipient:
        raise HandoffRejectedError("Destinatário da origem incompatível.")
    log = WebhookEventLog.objects.filter(
        connection=connection,
        platform=Platform.INSTAGRAM,
        provider_event_id=_dedup_id(event.provider_event_id),
        status=WebhookEventStatus.PROCESSED,
        processed_at__isnull=False,
    ).first()
    # Exact equality intentionally rejects redaction, NUL scrubbing, truncation
    # and a provider ID replay carrying a different payload.
    if log is None or _canonical(log.raw) != _canonical(raw):
        raise HandoffRejectedError("Evento processado não corresponde à origem.")
    proofs = list(
        Message.objects.for_workspace(workspace)
        .filter(
            channel_connection=connection,
            idempotency_key=inbound_idempotency_key(event),
            direction=MessageDirection.IN,
            internal=False,
        )
        .select_related("conversation")[:2]
    )
    if len(proofs) != 1 or _proof_recipient(proofs[0], connection, timezone.now()) != recipient:
        raise HandoffRejectedError("Comprovação de entrada não corresponde à origem.")
    _identity(workspace, connection, proofs[0], recipient, timezone.now())
    return {"source_message_id": str(proofs[0].pk)}


def send_direct(payload: Any) -> dict[str, Any]:
    """Send one keyword reply using the native inbox, policy and idempotent provider transport."""
    if not isinstance(payload, dict) or payload.keys() != RESOLVE_KEYS | {"source_job_id", "text", "buttons"}:
        raise HandoffRejectedError("Campos da resposta inválidos.")
    source_job = _source(payload["source_job_id"])
    text, raw_buttons = payload["text"], payload["buttons"]
    if not isinstance(raw_buttons, list) or len(raw_buttons) > 3 or not isinstance(text, str):
        raise HandoffRejectedError("Resposta inválida.")
    if not text.strip() or "\0" in text or len(text.encode("utf-8")) > (640 if raw_buttons else 1000):
        raise HandoffRejectedError("Texto da resposta inválido.")
    buttons = []
    for item in raw_buttons:
        if (
            not isinstance(item, dict)
            or item.keys() != {"title", "payload"}
            or not isinstance(item["title"], str)
            or not item["title"].strip()
            or len(item["title"]) > 20
            or not isinstance(item["payload"], str)
            or re.fullmatch(rf"IGR:[a-f0-9]{{16}}:{source_job}", item["payload"]) is None
        ):
            raise HandoffRejectedError("Opção inválida.")
        buttons.append(Button(id=item["payload"], label=item["title"]))
    if len({button.id for button in buttons}) != len(buttons):
        raise HandoffRejectedError("Opção duplicada.")
    workspace = _uuid(payload["workspace_id"])
    connection = _connection(workspace, _uuid(payload["connection_id"]))
    source = resolve({key: payload[key] for key in RESOLVE_KEYS})
    proof = _message(workspace, source["source_message_id"])
    outbound = OutboundMessage(blocks=(TextBlock(text=text),), buttons=tuple(buttons))
    key = f"external-direct:{proof.pk}:{payload['recipient_id']}"
    previous = (
        Message.objects.for_workspace(workspace).filter(conversation=proof.conversation, idempotency_key=key).first()
    )
    if previous is not None and previous.body != outbound.to_body():
        raise HandoffRejectedError("A origem já possui outra resposta.")
    message = send_outbound(
        workspace=connection.workspace,
        contact=proof.conversation.contact,
        connection=connection,
        outbound=outbound,
        source=MessageSource.AUTOMATION,
        idempotency_key=key,
        blocking=True,
    )
    if has_confirmed_external_send(message, connection):
        return {
            "state": "confirmed",
            "message_id": message.provider_message_id,
            "recipient_id": message.provider_recipient_id,
            "confirmed_at": message.provider_confirmed_at.isoformat(),
        }
    return {"state": "pending" if message.status == MessageStatus.QUEUED else "held"}


def _flow_graph(workspace: Any, flow_id: Any, version_id: Any) -> tuple[FlowVersion, Graph, str]:
    flow = Flow.objects.for_workspace(workspace).filter(pk=flow_id).first()
    if flow is None or locked_status(flow, lock="share") != FlowStatus.ACTIVE:
        raise HandoffRejectedError("Fluxo indisponível.")
    version = FlowVersion.objects.for_workspace(workspace).filter(pk=version_id, flow=flow, published=True).first()
    if version is None:
        raise HandoffRejectedError("Versão publicada indisponível.")
    _validate_graph(version.graph_json)
    graph = Graph(version.graph_json)
    entry = graph.entry_node_id()
    if entry is None:
        raise HandoffRejectedError("Fluxo sem entrada única.")
    return version, graph, entry


def _validate_graph(document: Any) -> None:
    """The pilot is material delivery after Q, not the entire native flow DSL."""
    if (
        not isinstance(document, dict)
        or not isinstance(document.get("nodes"), list)
        or not isinstance(document.get("edges"), list)
    ):
        raise HandoffRejectedError("Grafo de handoff inválido.")
    edges = document["edges"]
    nodes = {
        node["id"]: node for node in document["nodes"] if isinstance(node, dict) and isinstance(node.get("id"), str)
    }
    for node in document["nodes"]:
        if not isinstance(node, dict) or node.get("type") not in (
            "instagram_follow",
            "external_tracking_link",
            "note",
            "send_message",
        ):
            raise HandoffRejectedError("Nó não permitido no piloto de handoff.")
        if node["type"] in ("instagram_follow", "external_tracking_link") and any(
            isinstance(edge, dict) and edge.get("source") == node["id"] and edge.get("sourceHandle") == "error"
            for edge in edges
        ):
            raise HandoffRejectedError("Saída de erro do handoff deve terminar sem envio.")
        if node["type"] != "send_message":
            continue
        config = node.get("config")
        if not isinstance(config, dict):
            raise HandoffRejectedError("Mensagem de handoff inválida.")
        blocks, buttons = config.get("blocks"), config.get("buttons")
        if (
            not isinstance(blocks, list)
            or len(blocks) != 1
            or not isinstance(blocks[0], dict)
            or blocks[0].get("type") != "text"
            or not isinstance(buttons, list)
            or len(buttons) != 1
            or not isinstance(buttons[0], dict)
            or config.get("quick_replies")
            or config.get("retry_unmatched")
            or config.get("followup")
            or config.get("whatsapp_template")
        ):
            raise HandoffRejectedError("Mensagem de handoff deve conter texto e um botão.")
        button = buttons[0]
        if not (
            button.get("action") == "postback"
            and button.get("id") == "S"
            and node["id"] in ("follow", "recheck")
            or button.get("action") == "url"
            and button.get("url") == "{{fluivo_tracked_url}}"
            and node["id"] == "delivery"
        ):
            raise HandoffRejectedError("Botão não permitido no piloto de handoff.")
        if button.get("action") == "url":
            incoming = [edge for edge in edges if isinstance(edge, dict) and edge.get("target") == node["id"]]
            if len(incoming) != 1 or incoming[0].get("sourceHandle") != "default":
                raise HandoffRejectedError("Entrega exige uma saída de rastreamento confirmada.")
            tracking = nodes.get(incoming[0].get("source"), {})
            if (
                tracking.get("type") != "external_tracking_link"
                or tracking.get("config", {}).get("output_variable", DEFAULT_EXTERNAL_TRACKING_OUTPUT)
                != DEFAULT_EXTERNAL_TRACKING_OUTPUT
            ):
                raise HandoffRejectedError("Entrega exige uma saída de rastreamento confirmada.")


def _live_conflicts(
    workspace: Any, contact_id: Any, flow_id: Any, continuation_payload: str, *, exclude: Any = None
) -> bool:
    """Distinct legacy campaign postbacks can own independent flows for one contact."""
    active = FlowExecution.objects.for_workspace(workspace).filter(
        contact_id=contact_id,
        status__in=LIVE_STATUSES,
    )
    if exclude is not None:
        active = active.exclude(pk=exclude)
    if not continuation_payload:
        return active.exists()
    for execution in active.select_related("external_handoff"):
        if execution.flow_id == flow_id or not is_external_handoff_execution(execution):
            return True
        previous = execution.external_handoff.continuation_payload
        if not previous or previous == continuation_payload:
            return True
    return False


def prepare(payload: Any) -> dict[str, str]:
    data = _prepare_payload(payload)
    fingerprint = _fingerprint(data)
    workspace, source = data["workspace_id"], data["source_job_id"]
    receipts = ExternalCampaignHandoff.objects.for_workspace(workspace)
    with transaction.atomic(), advisory_lock(f"external-handoff:{workspace}:{source}"):
        configured_connection = _connection(workspace, data["connection_id"])
        if configured_connection.external_id != data["account_id"]:
            raise HandoffRejectedError("Conta incompatível com a conexão.")
        previous = receipts.filter(source_job_id=source).first()
        if previous is not None:
            if previous.fingerprint != fingerprint:
                raise HandoffRejectedError("Origem já vinculada a outro contexto.")
            return _result(previous)
        if ExternalCampaignHandoffResume.objects.for_workspace(workspace).filter(source_job_id=source).exists():
            raise HandoffRejectedError("Origem já vinculada a uma retomada.")
        proof = _message(workspace, data["source_message_id"])
        contact_id = proof.conversation.contact_id
        with contact_lock(contact_id):
            now = timezone.now()
            proof = _message(workspace, data["source_message_id"])
            if proof.conversation.contact_id != contact_id:
                raise HandoffRejectedError("Entrada mudou de contato.")
            connection = _connection(workspace, data["connection_id"])
            if (
                connection.external_id != data["account_id"]
                or _proof_recipient(proof, connection, now) != data["recipient_id"]
            ):
                raise HandoffRejectedError("Conta ou destinatário incompatível com a entrada.")
            _identity(workspace, connection, proof, data["recipient_id"], now)
            version, _, entry = _flow_graph(workspace, data["flow_id"], data["flow_version_id"])
            if receipts.filter(source_message=proof).exists():
                raise HandoffRejectedError("Entrada já vinculada a outro contexto.")
            if ExternalCampaignHandoffResume.objects.for_workspace(workspace).filter(source_message=proof).exists():
                raise HandoffRejectedError("Entrada já vinculada a uma retomada.")
            if _live_conflicts(
                workspace, proof.conversation.contact_id, version.flow_id, data.get("continuation_payload", "")
            ):
                raise HandoffRejectedError("Contato já possui execução ativa.")
            execution = FlowExecution.objects.create(
                flow=version.flow,
                flow_version=version,
                contact=proof.conversation.contact,
                channel_connection=connection,
                status=ExecutionStatus.RUNNING,
                current_node_id=entry,
                variables=data["variables"],
                started_by=StartedBy.stamp(StartedBy.EXTERNAL_HANDOFF, source),
                preview=False,
            )
            handoff = ExternalCampaignHandoff.objects.create(
                source_job_id=source,
                fingerprint=fingerprint,
                execution=execution,
                source_message=proof,
                continuation_payload=data.get("continuation_payload", ""),
            )
            return _result(handoff)


def _ready_graph(handoff: ExternalCampaignHandoff) -> tuple[FlowExecution, Graph]:
    """Revalidate the original execution, proof and live window before any run."""
    workspace = handoff.workspace_id
    execution = FlowExecution.objects.for_workspace(workspace).filter(pk=handoff.execution_id).first()
    if (
        execution is None
        or execution.preview
        or execution.status != ExecutionStatus.RUNNING
        or execution.blocks_since_pause
        or execution.wait_config
        or execution.started_by != StartedBy.stamp(StartedBy.EXTERNAL_HANDOFF, handoff.source_job_id)
    ):
        raise HandoffRejectedError("Execução preparada indisponível.")
    proof = _message(str(workspace), str(handoff.source_message_id))
    connection = _connection(workspace, execution.channel_connection_id)
    if proof.conversation.contact_id != execution.contact_id:
        raise HandoffRejectedError("Entrada incompatível com execução.")
    now = timezone.now()
    recipient = _proof_recipient(proof, connection, now)
    _identity(workspace, connection, proof, recipient, now)
    data = _prepare_payload(
        {
            "workspace_id": str(workspace),
            "flow_id": str(execution.flow_id),
            "flow_version_id": str(execution.flow_version_id),
            "connection_id": str(connection.pk),
            "account_id": connection.external_id,
            "recipient_id": recipient,
            "source_message_id": str(proof.pk),
            "source_job_id": handoff.source_job_id,
            "variables": execution.variables,
            **({"continuation_payload": handoff.continuation_payload} if handoff.continuation_payload else {}),
        }
    )
    if _fingerprint(data) != handoff.fingerprint:
        raise HandoffRejectedError("Contexto preparado foi alterado.")
    _, graph, entry = _flow_graph(workspace, execution.flow_id, execution.flow_version_id)
    if execution.current_node_id != entry or _live_conflicts(
        workspace, execution.contact_id, execution.flow_id, handoff.continuation_payload, exclude=execution.pk
    ):
        raise HandoffRejectedError("Execução preparada deixou de possuir a entrada.")
    return execution, graph


def arm(payload: Any) -> dict[str, str]:
    if not isinstance(payload, dict) or payload.keys() != ARM_KEYS:
        raise HandoffRejectedError("Campos de autorização inválidos.")
    workspace, source, execution_id = (
        _uuid(payload["workspace_id"]),
        _source(payload["source_job_id"]),
        _uuid(payload["execution_id"]),
    )
    receipts = ExternalCampaignHandoff.objects.for_workspace(workspace)
    previous = receipts.filter(source_job_id=source, execution_id=UUID(execution_id)).first()
    if previous is None:
        raise HandoffRejectedError("Origem e execução não correspondem.")
    contact_id = previous.execution.contact_id
    with transaction.atomic(), contact_lock(contact_id):
        handoff = receipts.select_for_update().filter(pk=previous.pk).first()
        if handoff is None or handoff.execution.contact_id != contact_id:
            raise HandoffRejectedError("Execução preparada indisponível.")
        if handoff.state != ExternalHandoffState.PREPARED:
            return _result(handoff)
        execution, _ = _ready_graph(handoff)
        action = schedule(
            ActionType.EXTERNAL_CAMPAIGN_HANDOFF,
            timezone.now(),
            {"handoff_id": str(handoff.pk)},
            workspace=handoff.workspace,
            contact=execution.contact_id,
            idempotency_key=f"external-handoff:{handoff.pk}",
            max_attempts=1,
        )
        if (
            action.workspace_id != handoff.workspace_id
            or action.contact_id != execution.contact_id
            or action.type != ActionType.EXTERNAL_CAMPAIGN_HANDOFF
            or action.payload != {"handoff_id": str(handoff.pk)}
            or action.max_attempts != 1
            or action.attempts != 0
            or action.status != ActionStatus.PENDING
        ):
            raise HandoffRejectedError("Ação existente incompatível com o handoff.")
        handoff.action_id = action.pk
        handoff.state = ExternalHandoffState.ARMED
        handoff.save(update_fields=["action_id", "state", "updated_at"])
        return _result(handoff)


def inspect(payload: Any) -> dict[str, str]:
    """Read the exact owned execution so the external router can reconcile a later reply."""
    if not isinstance(payload, dict) or payload.keys() != ARM_KEYS:
        raise HandoffRejectedError("Campos de consulta inválidos.")
    workspace = _uuid(payload["workspace_id"])
    source = _source(payload["source_job_id"])
    execution_id = _uuid(payload["execution_id"])
    handoff = (
        ExternalCampaignHandoff.objects.for_workspace(workspace)
        .filter(source_job_id=source, execution_id=execution_id)
        .select_related("execution")
        .first()
    )
    if handoff is None or not is_external_handoff_execution(handoff.execution):
        raise HandoffRejectedError("Origem e execução não correspondem.")
    return {
        **_result(handoff),
        "execution_status": str(handoff.execution.status),
        "current_node_id": handoff.execution.current_node_id,
    }


def _resume_payload(payload: Any) -> dict[str, str]:
    if not isinstance(payload, dict) or payload.keys() != RESUME_KEYS:
        raise HandoffRejectedError("Campos de retomada inválidos.")
    return {
        "workspace_id": _uuid(payload["workspace_id"]),
        "source_job_id": _source(payload["source_job_id"]),
        "execution_id": _uuid(payload["execution_id"]),
        "source_message_id": _uuid(payload["source_message_id"]),
    }


def _expected_s(
    execution: FlowExecution, graph: Graph, event: NormalizedEvent, *, continuation_payload: str = ""
) -> tuple[str, str, str]:
    config = execution.wait_config
    if (
        not isinstance(config, dict)
        or config.get("type") != WAIT_BUTTONS
        or config.get("node_id") != execution.current_node_id
    ):
        raise HandoffRejectedError("Execução não aguarda confirmação S.")
    node_id = execution.current_node_id
    if node_id not in ("follow", "recheck"):
        raise HandoffRejectedError("Nó de confirmação S não permitido.")
    token = config.get("token")
    handles, labels, aliases = (config.get(key) for key in ("handles", "labels", "aliases"))
    if (
        not isinstance(token, str)
        or re.fullmatch(r"[a-f0-9]{32}", token) is None
        or not isinstance(handles, dict)
        or handles.get("S") != "btn:S"
        or graph.node_type(node_id) != "send_message"
        or graph.target(node_id, "btn:S") is None
    ):
        raise HandoffRejectedError("A espera S não corresponde ao grafo atual.")
    button = graph.config(node_id).get("buttons")
    if (
        not isinstance(button, list)
        or len(button) != 1
        or button[0].get("id") != "S"
        or button[0].get("action") != "postback"
    ):
        raise HandoffRejectedError("A espera S não corresponde ao botão atual.")
    # Legacy accepts only these exact case-folded strings after stripping its
    # explicit quote set. The generic editor matcher is broader by design.
    text = event.payload.text.strip().strip("“”\"'").strip().casefold()
    legacy_s = text in ("já estou seguindo", "ja estou seguindo")
    # Some imported campaigns use an explicit one-word reply instead of the
    # label. Accept it only when the precise published S button declares it.
    if text == "segui" and isinstance(button[0].get("aliases"), list):
        legacy_s = any(isinstance(alias, str) and alias.strip().casefold() == text for alias in button[0]["aliases"])
    if event.type == EventType.POSTBACK:
        expected_payload = continuation_payload or f"{node_id}:S"
        if (
            event.payload.button_id != expected_payload.split(":", 1)[-1]
            or event.payload.extra.get("payload") != expected_payload
            or (event.payload.text and not legacy_s)
            or not isinstance(event.raw, dict)
            or not isinstance(event.raw.get("postback"), dict)
            or "message" in event.raw
        ):
            raise HandoffRejectedError("Botão recebido não pertence à espera S atual.")
    elif event.type == EventType.MESSAGE:
        raw = event.raw
        message = raw.get("message") if isinstance(raw, dict) else None
        if (
            not legacy_s
            or not isinstance(message, dict)
            or "quick_reply" in message
            or not isinstance(raw, dict)
            or "postback" in raw
            or _match_choice(
                event.payload,
                handles,
                labels if isinstance(labels, dict) else {},
                aliases if isinstance(aliases, dict) else {},
            )
            != "btn:S"
        ):
            raise HandoffRejectedError("Texto recebido não confirma a espera S atual.")
    else:
        raise HandoffRejectedError("Evento recebido não confirma a espera S atual.")
    return token, node_id, "btn:S"


def _resume_context(
    owner: ExternalCampaignHandoff, proof: Message, *, current: ExternalCampaignHandoffResume | None = None
) -> tuple[FlowExecution, Graph, tuple[str, str, str], int]:
    workspace = owner.workspace_id
    execution = FlowExecution.objects.for_workspace(workspace).filter(pk=owner.execution_id).first()
    if (
        owner.state != ExternalHandoffState.COMPLETED
        or execution is None
        or not is_external_handoff_execution(execution)
        or execution.status != ExecutionStatus.WAITING_REPLY
        or execution.contact_id != proof.conversation.contact_id
        or proof.pk == owner.source_message_id
    ):
        raise HandoffRejectedError("Titularidade ativa em espera S indisponível.")
    connection = _connection(workspace, execution.channel_connection_id)
    now = timezone.now()
    recipient, event = _proof_event(proof, connection, now)
    _identity(workspace, connection, proof, recipient, now)
    _, graph, _ = _flow_graph(workspace, execution.flow_id, execution.flow_version_id)
    wait = _expected_s(execution, graph, event, continuation_payload=owner.continuation_payload)
    prior = ExternalCampaignHandoffResume.objects.for_workspace(workspace).filter(handoff=owner)
    if current is not None:
        prior = prior.exclude(pk=current.pk)
    latest = prior.order_by("-sequence").first()
    if prior.exclude(state=ExternalHandoffState.COMPLETED).exists():
        raise HandoffRejectedError("Retomada anterior exige revisão.")
    previous_bucket = latest.sequence if latest is not None else 0
    expected_key = flow_messaging.message_idempotency_key(execution, wait[1], previous_bucket)
    prompt = (
        Message.objects.for_workspace(workspace)
        .filter(
            channel_connection=connection,
            conversation__contact_id=execution.contact_id,
            idempotency_key=expected_key,
            direction=MessageDirection.OUT,
            internal=False,
            provider_recipient_id=recipient,
        )
        .first()
    )
    if (
        prompt is None
        or not flow_messaging.has_confirmed_external_send(prompt, connection)
        or prompt.provider_confirmed_at is None
    ):
        raise HandoffRejectedError("Confirmação do envio do botão S indisponível.")
    # Meta's timestamps are integer milliseconds. Floor only the sub-millisecond
    # precision of the server ACK; do not allow a seconds-old S to meet a new wait.
    ack = prompt.provider_confirmed_at
    ack_ms = ack.replace(microsecond=(ack.microsecond // 1000) * 1000)
    if event.timestamp < ack_ms or proof.created_at < ack:
        raise HandoffRejectedError("Confirmação S anterior ao botão atual.")
    sequence = previous_bucket + 1
    if current is not None and (
        current.sequence != sequence or (current.wait_token, current.wait_node_id, current.handle) != wait
    ):
        raise HandoffRejectedError("Espera S preparada não está mais ativa.")
    return execution, graph, wait, sequence


def prepare_resume(payload: Any) -> dict[str, str]:
    data = _resume_payload(payload)
    workspace, source = data["workspace_id"], data["source_job_id"]
    fingerprint = _fingerprint(data)
    receipts = ExternalCampaignHandoffResume.objects.for_workspace(workspace)
    owners = ExternalCampaignHandoff.objects.for_workspace(workspace)
    with transaction.atomic(), advisory_lock(f"external-handoff:{workspace}:{source}"):
        previous = receipts.filter(source_job_id=source).first()
        if previous is not None:
            if previous.fingerprint != fingerprint:
                raise HandoffRejectedError("Origem já vinculada a outro contexto.")
            return _resume_result(previous)
        if owners.filter(source_job_id=source).exists():
            raise HandoffRejectedError("Origem já vinculada a uma preparação inicial.")
        owner = owners.filter(execution_id=UUID(data["execution_id"])).first()
        if owner is None:
            raise HandoffRejectedError("Titularidade do handoff indisponível.")
        contact_id = owner.execution.contact_id
        with contact_lock(contact_id):
            owner = owners.select_for_update().filter(pk=owner.pk).first()
            if owner is None or owner.execution.contact_id != contact_id:
                raise HandoffRejectedError("Titularidade do handoff indisponível.")
            proof = _message(workspace, data["source_message_id"])
            if owners.filter(source_message=proof).exists() or receipts.filter(source_message=proof).exists():
                raise HandoffRejectedError("Entrada já vinculada a outro contexto.")
            _, _, wait, sequence = _resume_context(owner, proof)
            if receipts.filter(handoff=owner, wait_token=wait[0]).exists():
                raise HandoffRejectedError("Espera S já vinculada a outra retomada.")
            receipt = ExternalCampaignHandoffResume.objects.create(
                handoff=owner,
                source_job_id=source,
                source_message=proof,
                fingerprint=fingerprint,
                sequence=sequence,
                wait_token=wait[0],
                wait_node_id=wait[1],
                handle=wait[2],
            )
            return _resume_result(receipt)


def _resume_receipt_context(
    receipt: ExternalCampaignHandoffResume,
) -> tuple[FlowExecution, Graph, tuple[str, str, str], int]:
    data = _resume_payload(
        {
            "workspace_id": str(receipt.workspace_id),
            "source_job_id": receipt.source_job_id,
            "execution_id": str(receipt.handoff.execution_id),
            "source_message_id": str(receipt.source_message_id),
        }
    )
    if _fingerprint(data) != receipt.fingerprint:
        raise HandoffRejectedError("Contexto de retomada foi alterado.")
    proof = _message(str(receipt.workspace_id), str(receipt.source_message_id))
    return _resume_context(receipt.handoff, proof, current=receipt)


def arm_resume(payload: Any) -> dict[str, str]:
    if not isinstance(payload, dict) or payload.keys() != ARM_KEYS:
        raise HandoffRejectedError("Campos de autorização de retomada inválidos.")
    workspace, source, execution_id = (
        _uuid(payload["workspace_id"]),
        _source(payload["source_job_id"]),
        _uuid(payload["execution_id"]),
    )
    receipts = ExternalCampaignHandoffResume.objects.for_workspace(workspace)
    previous = receipts.filter(source_job_id=source, handoff__execution_id=UUID(execution_id)).first()
    if previous is None:
        raise HandoffRejectedError("Origem e execução não correspondem.")
    contact_id = previous.handoff.execution.contact_id
    with transaction.atomic(), contact_lock(contact_id):
        receipt = receipts.select_for_update().filter(pk=previous.pk).first()
        if receipt is None or receipt.handoff.execution.contact_id != contact_id:
            raise HandoffRejectedError("Retomada preparada indisponível.")
        if receipt.state != ExternalHandoffState.PREPARED:
            return _resume_result(receipt)
        execution, _, _, _ = _resume_receipt_context(receipt)
        action = schedule(
            ActionType.EXTERNAL_CAMPAIGN_RESUME,
            timezone.now(),
            {"resume_id": str(receipt.pk)},
            workspace=receipt.workspace,
            contact=execution.contact_id,
            idempotency_key=f"external-handoff-resume:{receipt.pk}",
            max_attempts=1,
        )
        if (
            action.workspace_id != receipt.workspace_id
            or action.contact_id != execution.contact_id
            or action.type != ActionType.EXTERNAL_CAMPAIGN_RESUME
            or action.payload != {"resume_id": str(receipt.pk)}
            or action.max_attempts != 1
            or action.attempts != 0
            or action.status != ActionStatus.PENDING
        ):
            raise HandoffRejectedError("Ação existente incompatível com a retomada.")
        receipt.action_id = action.pk
        receipt.state = ExternalHandoffState.ARMED
        receipt.save(update_fields=["action_id", "state", "updated_at"])
        return _resume_result(receipt)


def _set_state(handoff: ExternalCampaignHandoff | ExternalCampaignHandoffResume, state: ExternalHandoffState) -> None:
    type(handoff).objects.for_workspace(handoff.workspace_id).filter(pk=handoff.pk).update(
        state=state,
        updated_at=timezone.now(),
    )


def _locked_receipt(action: ScheduledAction, handoff_id: str) -> ExternalCampaignHandoff | None:
    if action.workspace_id is None or action.contact_id is None:
        return None
    handoff = (
        ExternalCampaignHandoff.objects.for_workspace(action.workspace_id)
        .select_for_update()
        .filter(
            pk=handoff_id,
            action_id=action.pk,
            execution__contact_id=action.contact_id,
        )
        .first()
    )
    return handoff


def _locked_resume(action: ScheduledAction, receipt_id: str) -> ExternalCampaignHandoffResume | None:
    if action.workspace_id is None or action.contact_id is None:
        return None
    return (
        ExternalCampaignHandoffResume.objects.for_workspace(action.workspace_id)
        .select_for_update()
        .filter(
            pk=receipt_id,
            action_id=action.pk,
            handoff__execution__contact_id=action.contact_id,
        )
        .first()
    )


def _first_attempt(action: ScheduledAction, action_type: ActionType) -> bool:
    return (
        ScheduledAction.objects.for_workspace(action.workspace_id)
        .select_for_update()
        .filter(
            pk=action.pk,
            type=action_type,
            contact_id=action.contact_id,
            attempts=1,
            max_attempts=1,
            status=ActionStatus.RUNNING,
            payload=action.payload,
        )
        .exists()
    )


def _process_owned_action[Receipt: (ExternalCampaignHandoff, ExternalCampaignHandoffResume)](
    payload: dict[str, Any],
    action: ScheduledAction,
    *,
    key: str,
    action_type: ActionType,
    locked_receipt: Callable[[ScheduledAction, str], Receipt | None],
    run_receipt: Callable[[Receipt], FlowExecution],
) -> None:
    if transaction.get_connection().in_atomic_block:
        raise HandoffRejectedError("O handoff exige commits independentes.")
    if (
        not action.workspace_id
        or not action.contact_id
        or not isinstance(payload, dict)
        or payload.keys() != {key}
        or action.type != action_type
    ):
        raise HandoffRejectedError("Ação de handoff inválida.")
    handoff_id = _uuid(payload[key])
    # A crash after this commit leaves processing, never armed. A second worker
    # cannot cross the same boundary even if the queue row is replayed.
    retry = False
    with transaction.atomic(durable=True), contact_lock(action.contact_id):
        handoff = locked_receipt(action, handoff_id)
        if handoff is None or handoff.state == ExternalHandoffState.COMPLETED:
            return
        if handoff.state == ExternalHandoffState.AMBIGUOUS:
            raise HandoffRejectedError("Handoff requer revisão antes de nova execução.")
        if handoff.state == ExternalHandoffState.PROCESSING or not _first_attempt(action, action_type):
            _set_state(handoff, ExternalHandoffState.AMBIGUOUS)
            retry = True
        elif handoff.state == ExternalHandoffState.ARMED:
            _set_state(handoff, ExternalHandoffState.PROCESSING)
        else:
            raise HandoffRejectedError("Ação de handoff ainda não autorizada.")
    if retry:
        raise HandoffRejectedError("Handoff requer revisão antes de nova execução.")
    try:
        with transaction.atomic(durable=True), contact_lock(action.contact_id):
            handoff = locked_receipt(action, handoff_id)
            if handoff is None or handoff.state != ExternalHandoffState.PROCESSING:
                return
            if not _first_attempt(action, action_type):
                raise HandoffRejectedError("Ação de handoff perdeu sua concessão.")
            execution = run_receipt(handoff)
            # The runner returned normally, but a strict send without a complete
            # ACK is an operational ambiguity. Commit its Message/FAILED state
            # together with the receipt; raising would erase that evidence.
            state = (
                ExternalHandoffState.AMBIGUOUS
                if execution.status == ExecutionStatus.FAILED and execution.last_error == "external_send_unconfirmed"
                else ExternalHandoffState.COMPLETED
            )
            _set_state(handoff, state)
    except Exception:  # noqa: BLE001 - unknown external outcome must be persisted without exposing provider errors.
        with transaction.atomic(durable=True), contact_lock(action.contact_id):
            receipt = locked_receipt(action, handoff_id)
            if receipt is not None and receipt.state == ExternalHandoffState.PROCESSING:
                _set_state(receipt, ExternalHandoffState.AMBIGUOUS)
        raise HandoffRejectedError("Handoff requer revisão antes de nova execução.") from None


def _run_initial(receipt: ExternalCampaignHandoff) -> FlowExecution:
    execution, graph = _ready_graph(receipt)
    return _run(execution, graph)


def _run_resume(receipt: ExternalCampaignHandoffResume) -> FlowExecution:
    execution, graph, wait, _ = _resume_receipt_context(receipt)
    return advance(execution, graph, wait[2])


@register_handler(ActionType.EXTERNAL_CAMPAIGN_HANDOFF, manages_transactions=True)
def handle_external_campaign_handoff(payload: dict[str, Any], action: ScheduledAction) -> None:
    _process_owned_action(
        payload,
        action,
        key="handoff_id",
        action_type=ActionType.EXTERNAL_CAMPAIGN_HANDOFF,
        locked_receipt=_locked_receipt,
        run_receipt=_run_initial,
    )


@register_handler(ActionType.EXTERNAL_CAMPAIGN_RESUME, manages_transactions=True)
def handle_external_campaign_resume(payload: dict[str, Any], action: ScheduledAction) -> None:
    _process_owned_action(
        payload,
        action,
        key="resume_id",
        action_type=ActionType.EXTERNAL_CAMPAIGN_RESUME,
        locked_receipt=_locked_resume,
        run_receipt=_run_resume,
    )
