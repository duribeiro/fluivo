"""Deployment-owned allowlist and persistent external handoff ownership."""

import re
from typing import Any

from django.conf import settings
from django.db.models import F

from apps.common.platforms import Platform
from apps.flows.models import (
    ExternalCampaignHandoff,
    ExternalCampaignHandoffResume,
    ExternalHandoffState,
    FlowExecution,
    StartedBy,
)


def is_external_handoff_connection(connection: Any) -> bool:
    return (
        getattr(connection, "platform", None) == Platform.INSTAGRAM
        and str(connection.pk) in settings.EXTERNAL_HANDOFF_CONNECTION_IDS
    )


def has_external_handoff_marker(execution: FlowExecution) -> bool:
    kind, _, source = str(execution.started_by or "").partition(":")
    return kind == StartedBy.EXTERNAL_HANDOFF and re.fullmatch(r"[a-f0-9]{64}", source) is not None


def has_external_handoff_owner(contact: Any, connection: Any | None = None) -> bool:
    """A terminal receipt still owns its recipient on that Instagram connection."""
    if contact is None or (connection is not None and getattr(connection, "platform", None) != Platform.INSTAGRAM):
        return False
    receipts = ExternalCampaignHandoff.objects.for_workspace(contact.workspace_id).filter(
        execution__contact_id=contact.pk,
        execution__workspace_id=contact.workspace_id,
        execution__channel_connection__platform=Platform.INSTAGRAM,
        execution__preview=False,
        source_message__workspace_id=contact.workspace_id,
        source_message__conversation__contact_id=contact.pk,
        source_message__channel_connection_id=F("execution__channel_connection_id"),
        source_message__direction="in",
        source_message__internal=False,
    )
    if connection is not None:
        receipts = receipts.filter(execution__channel_connection_id=connection.pk)
    return any(
        started_by == StartedBy.stamp(StartedBy.EXTERNAL_HANDOFF, source)
        for source, started_by in receipts.values_list("source_job_id", "execution__started_by")
    )


def is_external_handoff_execution(execution: FlowExecution) -> bool:
    if not has_external_handoff_marker(execution) or execution.preview:
        return False
    source = execution.started_by.partition(":")[2]
    # Strict send semantics persist even if an operator removes the connection
    # from the allowlist. The marker alone is not authority: require the receipt.
    return (
        ExternalCampaignHandoff.objects.for_workspace(execution.workspace_id)
        .filter(
            execution_id=execution.pk,
            source_job_id=source,
            source_message__workspace_id=execution.workspace_id,
            source_message__conversation__contact_id=execution.contact_id,
            source_message__channel_connection_id=execution.channel_connection_id,
            source_message__direction="in",
            source_message__internal=False,
        )
        .exists()
    )


def external_handoff_attempt(execution: FlowExecution) -> int | None:
    """A new authenticated S episode has a distinct outbound idempotency bucket."""
    source = execution.started_by.partition(":")[2]
    state = (
        ExternalCampaignHandoff.objects.for_workspace(execution.workspace_id)
        .filter(
            execution_id=execution.pk,
            source_job_id=source,
        )
        .values_list("state", flat=True)
        .first()
    )
    sequences = list(
        ExternalCampaignHandoffResume.objects.for_workspace(execution.workspace_id)
        .filter(
            handoff__execution_id=execution.pk,
            state=ExternalHandoffState.PROCESSING,
        )
        .values_list("sequence", flat=True)[:2]
    )
    if state == ExternalHandoffState.PROCESSING and not sequences:
        return 0
    if state == ExternalHandoffState.COMPLETED and len(sequences) == 1:
        return sequences[0]
    return None
