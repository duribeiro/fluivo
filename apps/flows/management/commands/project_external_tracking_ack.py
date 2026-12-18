"""Project existing Instagram send acknowledgements to the private tracking bridge.

An operator must name a workspace, flow and permitted send nodes. A dry run is
the default. Applying sends only receipt metadata to the deployment-owned UDS;
it does not invoke a channel adapter or change an execution. The bridge must
also have independently authorized the execution and each send node.

Example: manage.py project_external_tracking_ack --workspace <uuid> --flow
<uuid> --node-id <send-node> --execution <uuid> --apply. Omit --execution to
consider the explicitly allowed send nodes across historical published versions.
Omit --apply for a counts-only simulation. Each run takes at most one bounded
batch and stops starting new bridge requests before its one-minute budget.
Failed/invalid projections stay eligible after a five-minute cooldown while
their original confirmation remains inside the 730-day attribution window.
The projected marker lives on the message and is removed by contact erasure;
retries reuse the original message UUID, provider IDs and confirmation time.
Bridge failures may require an operator to reconcile a claim before retrying.
"""

import re
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.db import models, transaction
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import Cast, Substr
from django.utils import timezone

from apps.common.platforms import Platform
from apps.contacts.models import ContactStatus
from apps.flows.engine.graph import Graph
from apps.flows.engine.nodes.external_tracking_link import TrackingBridgeError, configured_socket_path, confirm_send
from apps.flows.models import Flow, FlowExecution, StartedBy
from apps.flows.schema.envelope import ID_PATTERN
from apps.messaging.models import ContactChannelIdentity, Message, MessageDirection, MessageSource, MessageStatus
from apps.queueing.locks import try_contact_lock

_UUID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_KEY_PATTERN = re.compile(rf"exec:({_UUID_PATTERN}):node:([A-Za-z0-9_-]{{1,64}}):0")
_EXTERNAL_ID = re.compile(r"[0-9]{1,30}")
_MID = re.compile(r"[!-~]{1,200}")
_RETENTION = timedelta(days=730)
_RETRY_COOLDOWN = timedelta(minutes=5)
_FUTURE_TOLERANCE = timedelta(seconds=60)
_MAX_BATCH = 100
_MAX_COMMAND_SECONDS = 60
_MAX_BRIDGE_SECONDS = 5
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _uuid(value: Any) -> UUID:
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError) as error:
        raise CommandError("Workspace, flow and execution must be UUIDs.") from error


def _valid_external_id(value: str) -> bool:
    return bool(_EXTERNAL_ID.fullmatch(value) and value.lstrip("0"))


def _execution_scope(workspace_id: UUID, flow_id: UUID, execution_id: UUID | None):
    executions = (
        FlowExecution.objects.for_workspace(workspace_id)
        .filter(
            flow_id=flow_id,
            flow__workspace_id=workspace_id,
            flow_version__flow_id=flow_id,
            flow_version__workspace_id=workspace_id,
            flow_version__published_at__isnull=False,
            contact__workspace_id=workspace_id,
            channel_connection__workspace_id=workspace_id,
            channel_connection__platform=Platform.INSTAGRAM,
            preview=False,
        )
        .exclude(started_by__in=[StartedBy.PREVIEW, StartedBy.BROADCAST, StartedBy.SEQUENCE])
        .exclude(started_by__startswith=f"{StartedBy.PREVIEW}:")
        .exclude(started_by__startswith=f"{StartedBy.BROADCAST}:")
        .exclude(started_by__startswith=f"{StartedBy.SEQUENCE}:")
    )
    if execution_id is not None:
        executions = executions.filter(pk=execution_id)
    return executions


def _candidates(workspace_id: UUID, executions, nodes: tuple[str, ...], now: datetime):
    # Compare the canonical textual UUID before loading the execution. Never
    # cast an arbitrary historical message key to a UUID at the database.
    scoped_ids = executions.annotate(text_id=Cast("pk", models.TextField())).values("text_id")
    node_pattern = "|".join(re.escape(node_id) for node_id in nodes)
    key_pattern = rf"^exec:{_UUID_PATTERN}:node:({node_pattern}):0$"
    return (
        Message.objects.for_workspace(workspace_id)
        .filter(
            direction=MessageDirection.OUT,
            source=MessageSource.AUTOMATION,
            internal=False,
            status__in=(MessageStatus.SENT, MessageStatus.DELIVERED, MessageStatus.READ),
            external_tracking_projected_at__isnull=True,
            provider_confirmed_at__range=(now - _RETENTION, now + _FUTURE_TOLERANCE),
            send_attempts=1,
            dispatched_at__isnull=False,
            conversation__workspace_id=workspace_id,
            conversation__contact__workspace_id=workspace_id,
            conversation__contact__status=ContactStatus.ACTIVE,
            channel_connection__workspace_id=workspace_id,
            channel_connection__platform=Platform.INSTAGRAM,
            idempotency_key__regex=key_pattern,
        )
        .exclude(provider_message_id="")
        .exclude(provider_recipient_id="")
        .filter(
            models.Q(external_tracking_attempted_at__isnull=True)
            | models.Q(external_tracking_attempted_at__lte=now - _RETRY_COOLDOWN)
        )
        .annotate(execution_ref=Substr("idempotency_key", 6, 36), body_node_id=KeyTransform("node_id", "body"))
        .filter(execution_ref__in=models.Subquery(scoped_ids))
    )


def _payload(message: Message, executions, selected_nodes: tuple[str, ...]) -> dict[str, str | int] | None:
    match = _KEY_PATTERN.fullmatch(message.idempotency_key)
    if match is None:
        return None
    execution_id, node_id = match.groups()
    if node_id not in selected_nodes or message.body_node_id != node_id:
        return None
    execution = (
        executions.select_related("flow_version")
        .only(
            "id",
            "contact",
            "channel_connection",
            "flow",
            "created_at",
            "flow_version__published_at",
            "flow_version__graph_json",
        )
        .filter(pk=UUID(execution_id))
        .first()
    )
    connection = message.channel_connection
    if (
        execution is None
        or execution.contact_id != message.conversation.contact_id
        or execution.channel_connection_id != connection.pk
        or message.conversation.channel_connection_id != connection.pk
        or Graph(execution.flow_version.graph_json).node_type(node_id) != "send_message"
        or not _MID.fullmatch(message.provider_message_id)
        or not _valid_external_id(connection.external_id)
        or not _valid_external_id(message.provider_recipient_id)
        or message.provider_recipient_id == connection.external_id
    ):
        return None

    confirmed = message.provider_confirmed_at
    if (
        confirmed is None
        or timezone.is_naive(confirmed)
        or message.dispatched_at is None
        or not execution.flow_version.published_at <= execution.created_at <= message.created_at
        or not message.created_at <= message.dispatched_at <= confirmed
    ):
        return None

    # An observed historical send remains evidence after opt-out or a paused
    # connection. Erasure, a wrong account or an ambiguous identity do not.
    identities = list(
        ContactChannelIdentity.objects.for_workspace(message.workspace_id)
        .filter(contact_id=execution.contact_id, channel_connection_id=connection.pk, platform=Platform.INSTAGRAM)
        .values_list("platform_user_id", flat=True)[:2]
    )
    if len(identities) != 1 or not _valid_external_id(identities[0]) or identities[0] == connection.external_id:
        return None
    timestamp = (confirmed - _EPOCH) // timedelta(milliseconds=1)
    return {
        "workspace_id": str(message.workspace_id),
        "flow_id": str(execution.flow_id),
        "flow_version_id": str(execution.flow_version_id),
        "execution_id": execution_id,
        "connection_id": str(connection.pk),
        "node_id": node_id,
        "account_id": connection.external_id,
        "recipient_id": identities[0],
        "source_message_id": str(message.pk),
        "provider_message_id": message.provider_message_id,
        "provider_recipient_id": message.provider_recipient_id,
        "confirmed_at_ms": timestamp,
        "send_attempts": 1,
    }


class Command(BaseCommand):
    help = "Projeta confirmações de envio existentes em um fluxo autorizado no rastreamento local."

    def add_arguments(self, parser):
        parser.add_argument("--workspace", required=True, help="UUID do espaço de trabalho autorizado.")
        parser.add_argument("--flow", required=True, help="UUID do fluxo autorizado.")
        parser.add_argument(
            "--node-id",
            dest="node_ids",
            action="append",
            required=True,
            help="ID de uma etapa de envio autorizada (repetível).",
        )
        parser.add_argument("--execution", help="UUID da execução, para restringir o lote a uma única execução.")
        parser.add_argument("--limit", type=int, default=20, help="Limite de mensagens por lote (1–100, padrão 20).")
        parser.add_argument("--apply", action="store_true", help="Executar a projeção; sem esta opção, apenas simular.")

    def handle(self, *args: Any, **options: Any) -> None:
        workspace_id = _uuid(options["workspace"])
        flow_id = _uuid(options["flow"])
        execution_id = _uuid(options["execution"]) if options["execution"] is not None else None
        nodes = tuple(dict.fromkeys(options["node_ids"]))
        if not nodes or len(nodes) > _MAX_BATCH or any(not re.fullmatch(ID_PATTERN, node) for node in nodes):
            raise CommandError("Specify valid send-node IDs, up to 100.")
        if not 1 <= options["limit"] <= _MAX_BATCH:
            raise CommandError("Batch limit must be between 1 and 100.")
        if not Flow.objects.for_workspace(workspace_id).filter(pk=flow_id).exists():
            raise CommandError("Flow not found in the specified workspace.")
        executions = _execution_scope(workspace_id, flow_id, execution_id)
        if execution_id is not None and not executions.exists():
            raise CommandError("Execution not found in the specified published flow scope.")

        socket_path = configured_socket_path()
        if options["apply"] and socket_path is None:
            raise CommandError("External tracking socket is not configured.")

        deadline = time.monotonic() + _MAX_COMMAND_SECONDS
        candidates = _candidates(workspace_id, executions, nodes, timezone.now())
        ids = list(
            candidates.order_by(
                models.F("external_tracking_attempted_at").asc(nulls_first=True), "provider_confirmed_at", "pk"
            ).values_list("pk", "conversation__contact_id")[: options["limit"]]
        )
        counts = Counter()
        for message_id, contact_id in ids:
            if time.monotonic() + _MAX_BRIDGE_SECONDS >= deadline:
                counts["remaining"] = len(ids) - sum(counts.values())
                break
            counts[
                self._project(workspace_id, executions, nodes, message_id, contact_id, socket_path, options["apply"])
            ] += 1
        self.stdout.write(
            f"Modo {'aplicar' if options['apply'] else 'simulação'}; selecionadas={len(ids)} "
            f"aceitas={counts['accepted']} elegíveis={counts['eligible']} recusadas={counts['invalid']} "
            f"falhas={counts['failed']} adiadas={counts['busy'] + counts['remaining']}"
        )
        if counts["failed"]:
            raise CommandError(
                "Algumas confirmações permanecem pendentes; novas tentativas serão permitidas após cinco minutos."
            )

    @staticmethod
    def _project(workspace_id, executions, nodes, message_id, contact_id, socket_path, apply):
        with transaction.atomic(), try_contact_lock(contact_id) as acquired:
            if not acquired:
                return "busy"
            # Re-evaluate freshly under the same contact lock as erasure and the
            # engine. A concurrent status change/deletion cannot pass the row lock.
            message = (
                _candidates(workspace_id, executions, nodes, timezone.now())
                .filter(pk=message_id, conversation__contact_id=contact_id)
                .select_related("channel_connection", "conversation")
                .only(
                    "id",
                    "workspace",
                    "idempotency_key",
                    "created_at",
                    "dispatched_at",
                    "provider_confirmed_at",
                    "provider_message_id",
                    "provider_recipient_id",
                    "conversation__contact_id",
                    "conversation__channel_connection_id",
                    "channel_connection__external_id",
                )
                .select_for_update(of=("self",), skip_locked=True)
                .first()
            )
            if message is None:
                return "busy"
            payload = _payload(message, executions, nodes)
            if not apply:
                return "eligible" if payload else "invalid"
            # An attempt acts only as a cooldown, not proof of acceptance. A
            # crash rolls back this transaction; the bridge deduplicates retries.
            rows = Message.objects.for_workspace(workspace_id).filter(pk=message_id)
            rows.update(external_tracking_attempted_at=timezone.now())
            if payload is None:
                return "invalid"
            try:
                confirm_send(socket_path, payload)
            except (OSError, TrackingBridgeError):
                return "failed"
            rows.update(external_tracking_projected_at=timezone.now())
            return "accepted"
