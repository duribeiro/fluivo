"""Send an externally selected Instagram comment campaign through Fluivo.

The signed, processed comment and its existing comment guard govern the
dispatch. Each provider call is reserved in its own committed transaction;
a process loss after that reservation can never cause a second send.
"""

import hashlib
import hmac
import json
import logging
import re
from datetime import timedelta
from typing import Any

import httpx
from django.db import connection as database
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.channels.events import Button, OutboundMessage, TextBlock
from apps.channels.models import WebhookEventLog, WebhookEventStatus
from apps.channels.providers import instagram
from apps.channels.providers.exceptions import APIError
from apps.channels.views_webhooks import MAX_RAW_BYTES, _dedup_id
from apps.common.platforms import Platform
from apps.contacts.models import ContactStatus
from apps.flows.external_campaign_handoff import (
    SKEW,
    WINDOW,
    HandoffRejectedError,
    _canonical,
    _connection,
    _fingerprint,
    _ig_id,
    _source,
    _uuid,
    unique_json_fields,
)
from apps.flows.models import ExternalCampaignComment, ExternalCommentRecoveryState, ExternalCommentState
from apps.flows.triggers import guards
from apps.messaging.models import ContactChannelIdentity, Message, MessageDirection, MessageStatus
from apps.messaging.services import record_confirmed_comment_reply
from apps.queueing.locks import advisory_lock

KEYS = {
    "workspace_id",
    "connection_id",
    "source_job_id",
    "account_id",
    "recipient_id",
    "comment_id",
    "post_id",
    "raw_json",
    "raw_sha256",
    "private_text",
    "public_text",
    "refusal_public_text",
    "button",
}

RECOVERY_KEYS = {
    "workspace_id",
    "connection_id",
    "source_job_id",
    "account_id",
    "recipient_id",
    "comment_id",
    "message_id",
}
RECOVERY_TEXT = "Te enviei no Direct. Se não apareceu, dá uma olhada em Solicitações."
RECOVERY_DEADLINE = timedelta(days=7)
COMMENT_SEND_TIMEOUT = 12.0  # Background dispatch, matching the existing Instagram worker.
logger = logging.getLogger(__name__)


def _failure(error: Exception | None = None) -> dict[str, Any]:
    """Keep machine-readable evidence, never the provider's raw response or message."""
    if isinstance(error, APIError):
        detail: dict[str, Any] = {"kind": "provider_error"}
        if error.status_code is not None:
            detail["http_status"] = error.status_code
        else:
            detail["kind"] = "timeout" if isinstance(error.__cause__, httpx.TimeoutException) else "transport_error"
        for key, value in (("code", error.code), ("subcode", error.subcode)):
            if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
                detail[key] = value
        if error.category == "private_reply_refused":
            detail["category"] = error.category
        return detail
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return {"kind": "timeout"}
    return {"kind": "unexpected_error" if error else "unconfirmed_response"}


def _payload(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() != KEYS:
        raise HandoffRejectedError("Campos do comentário inválidos.")
    data = dict(value)
    for key in ("workspace_id", "connection_id"):
        data[key] = _uuid(value[key])
    for key in ("account_id", "recipient_id", "comment_id", "post_id"):
        data[key] = _ig_id(value[key])
    for key in ("source_job_id", "raw_sha256"):
        data[key] = _source(value[key])
    if data["account_id"] == data["recipient_id"]:
        raise HandoffRejectedError("Comentário do próprio perfil.")
    for key, limit in (("private_text", 640), ("public_text", 2200), ("refusal_public_text", 2200)):
        text = value[key]
        if not isinstance(text, str) or not text.strip() or len(text) > limit or "\0" in text:
            raise HandoffRejectedError("Texto de resposta inválido.")
    button = value["button"]
    if button is not None and (
        not isinstance(button, dict)
        or button.keys() != {"title", "payload"}
        or not isinstance(button["title"], str)
        or not button["title"].strip()
        or len(button["title"]) > instagram.MAX_LABEL_CHARS
        or not isinstance(button["payload"], str)
        or not button["payload"].isascii()
        or not button["payload"].isprintable()
        or not button["payload"].strip()
        or len(button["payload"]) > 1000
    ):
        raise HandoffRejectedError("Botão inicial inválido.")
    raw = value["raw_json"]
    if not isinstance(raw, str):
        raise HandoffRejectedError("Origem inválida.")
    encoded = raw.encode("utf-8")
    if len(encoded) > MAX_RAW_BYTES or not hmac.compare_digest(hashlib.sha256(encoded).hexdigest(), data["raw_sha256"]):
        raise HandoffRejectedError("Comprovação do comentário inválida.")
    data["raw"] = json.loads(raw, object_pairs_hook=unique_json_fields)
    return data


def _verified_comment(data: dict[str, Any]) -> tuple[Any, WebhookEventLog]:
    channel = _connection(data["workspace_id"], data["connection_id"])
    if channel.external_id != data["account_id"]:
        raise HandoffRejectedError("Conta incompatível com o comentário.")
    log = WebhookEventLog.objects.filter(
        connection=channel,
        platform=Platform.INSTAGRAM,
        provider_event_id=_dedup_id(f"ig:c:{data['comment_id']}"),
        status=WebhookEventStatus.PROCESSED,
        processed_at__isnull=False,
    ).first()
    now = timezone.now()
    if (
        log is None
        or not now - WINDOW < log.received_at <= now + SKEW
        or _canonical(log.raw) != _canonical(data["raw"])
    ):
        raise HandoffRejectedError("Comentário processado não corresponde à origem.")
    raw = data["raw"]
    value = raw.get("value") if isinstance(raw, dict) else None
    if (
        not isinstance(value, dict)
        or raw.get("field") != "comments"
        or value.get("id") != data["comment_id"]
        or value.get("parent_id")
        or not isinstance(value.get("from"), dict)
        or value["from"].get("id") != data["recipient_id"]
        or not isinstance(value.get("media"), dict)
        or value["media"].get("id") != data["post_id"]
    ):
        raise HandoffRejectedError("Comentário incompatível com a campanha.")
    return channel, log


def _receipt(data: dict[str, Any]) -> ExternalCampaignComment | None:
    receipt = (
        ExternalCampaignComment.objects.for_workspace(data["workspace_id"])
        .filter(source_job_id=data["source_job_id"])
        .select_related("comment")
        .first()
    )
    if receipt is not None and receipt.fingerprint != _fingerprint(data):
        raise HandoffRejectedError("Origem já vinculada a outro comentário ou conteúdo.")
    return receipt


def _result(receipt: ExternalCampaignComment) -> dict[str, Any]:
    result = {
        "private_state": str(receipt.private_state),
        "public_state": str(receipt.public_state),
    }
    if receipt.private_state == ExternalCommentState.CONFIRMED:
        result.update(
            message_id=receipt.provider_message_id,
            recipient_id=receipt.provider_recipient_id,
            confirmed_at=receipt.comment.private_reply_sent_at.isoformat(),
            inbox_projected=receipt.inbox_projected_at is not None,
        )
    if receipt.public_state == ExternalCommentState.CONFIRMED:
        result["public_reply_id"] = receipt.provider_public_reply_id
    return result


def prepare(payload: Any) -> dict[str, Any]:
    """Bind one verified comment and immutable reply intent without provider I/O."""
    data = _payload(payload)
    channel, log = _verified_comment(data)
    with transaction.atomic(), advisory_lock(f"external-comment:{channel.pk}:{data['comment_id']}"):
        previous = _receipt(data)
        if previous is not None:
            return _result(previous)
        row = guards.record_comment(
            connection=channel,
            trigger=None,
            comment_id=data["comment_id"],
            post_id=data["post_id"],
            commenter_ref=data["recipient_id"],
            commented_at=log.received_at,
            once_per_contact_per_post=False,
        )
        if row is None:
            raise HandoffRejectedError("Comentário já reservado.")
        receipt = ExternalCampaignComment.objects.create(
            comment=row,
            source_job_id=data["source_job_id"],
            fingerprint=_fingerprint(data),
        )
        return _result(receipt)


def _message(data: dict[str, Any]) -> dict[str, Any]:
    body = {"text": data["private_text"]}
    if data["button"] is not None:
        body = {
            "attachment": {
                "type": "template",
                "payload": {
                    "template_type": "button",
                    "text": data["private_text"],
                    "buttons": [{"type": "postback", **data["button"]}],
                },
            }
        }
    return {"recipient": {"comment_id": data["comment_id"]}, "message": body}


def _reserve(data: dict[str, Any], phase: str) -> ExternalCampaignComment | None:
    with transaction.atomic(), advisory_lock(f"external-comment:{data['connection_id']}:{data['comment_id']}"):
        receipt = _receipt(data)
        if receipt is None:
            raise HandoffRejectedError("Comentário não preparado.")
        field = f"{phase}_state"
        if getattr(receipt, field) != ExternalCommentState.PREPARED:
            return None
        if phase == "public" and receipt.private_state not in (
            ExternalCommentState.CONFIRMED,
            ExternalCommentState.REFUSED,
        ):
            return None
        setattr(receipt, field, ExternalCommentState.PROCESSING)
        receipt.save(update_fields=[field, "updated_at"])
        return receipt


def _finish(
    receipt: ExternalCampaignComment, phase: str, reply: dict[str, Any] | None, *, refused: bool = False,
    failure: dict[str, Any] | None = None,
) -> None:
    with transaction.atomic():
        field = f"{phase}_state"
        fields = [field, "updated_at"]
        confirmed = False
        if isinstance(reply, dict) and "error" not in reply:
            if phase == "private":
                mid, recipient = reply.get("message_id"), reply.get("recipient_id")
                valid_mid = (
                    isinstance(mid, str)
                    and 0 < len(mid) <= 1024
                    and mid.isascii()
                    and mid.isprintable()
                    and not any(char.isspace() for char in mid)
                )
                valid_recipient = (
                    isinstance(recipient, str)
                    and recipient.isascii()
                    and recipient.isdecimal()
                    and len(recipient) <= 30
                    and bool(recipient.lstrip("0"))
                    and recipient != receipt.comment.channel_connection.external_id
                )
                if valid_mid:
                    receipt.provider_message_id = mid
                    fields.append("provider_message_id")
                if valid_recipient:
                    receipt.provider_recipient_id = recipient
                    fields.append("provider_recipient_id")
                confirmed = valid_mid and valid_recipient
                if confirmed:
                    guards.mark_private_reply_sent(receipt.comment)
            else:
                reply_id = reply.get("id")
                confirmed = (
                    isinstance(reply_id, str) and reply_id.isascii() and reply_id.isdecimal() and len(reply_id) <= 30
                )
                if confirmed:
                    receipt.provider_public_reply_id = reply_id
                    fields.append("provider_public_reply_id")
                    receipt.comment.public_reply_sent_at = timezone.now()
                    receipt.comment.save(update_fields=["public_reply_sent_at", "updated_at"])
        state = ExternalCommentState.CONFIRMED if confirmed else ExternalCommentState.AMBIGUOUS
        if phase == "private" and refused:
            state = ExternalCommentState.REFUSED
        if not confirmed:
            detail = failure or _failure()
            receipt.failure_detail = {**receipt.failure_detail, phase: detail}
            fields.append("failure_detail")
            logger.warning("Instagram comment receipt %s phase=%s state=%s failure=%s", receipt.pk, phase, state, detail)
        setattr(receipt, field, state)
        receipt.save(update_fields=fields)


def dispatch(payload: Any) -> dict[str, Any]:
    """Execute each reserved provider call at most once, with private reply first."""
    if database.in_atomic_block:
        raise HandoffRejectedError("O disparo exige uma transação própria.")
    data = _payload(payload)
    channel, _ = _verified_comment(data)
    token = instagram.access_token(channel)
    for phase in ("private", "public"):
        receipt = _reserve(data, phase)
        if receipt is None:
            continue
        refused = False
        failure = None
        try:
            if phase == "private":
                reply = instagram.call(token, f"{channel.external_id}/messages", _message(data), timeout=COMMENT_SEND_TIMEOUT, classify_privacy_refusal=True)
            else:
                text = (
                    data["refusal_public_text"]
                    if receipt.private_state == ExternalCommentState.REFUSED
                    else data["public_text"]
                )
                reply = instagram.call(token, f"{data['comment_id']}/replies", {"message": text}, timeout=COMMENT_SEND_TIMEOUT)
        except APIError as error:
            refused = phase == "private" and error.status_code == 400 and error.category == "private_reply_refused"
            failure = _failure(error)
            reply = None
        except Exception as error:  # A provider transport failure cannot prove that the reply did not happen.
            failure = _failure(error)
            reply = None
        _finish(receipt, phase, reply, refused=refused, failure=failure)
    receipt = _receipt(data)
    if receipt is None:
        raise HandoffRejectedError("Recibo do comentário indisponível.")
    if receipt.private_state == ExternalCommentState.CONFIRMED and receipt.inbox_projected_at is None:
        _project_inbox(receipt, data)
        receipt.refresh_from_db()
    return _result(receipt)


def _project_inbox(receipt: ExternalCampaignComment, data: dict[str, Any]) -> None:
    """Project after the provider receipt commits, so inbox failure cannot resend."""
    with transaction.atomic():
        current = (
            ExternalCampaignComment.objects.for_workspace(receipt.workspace_id).select_for_update().get(pk=receipt.pk)
        )
        if current.inbox_projected_at is not None:
            return
        button = data["button"]
        outbound = OutboundMessage(
            blocks=(TextBlock(data["private_text"]),),
            buttons=(Button(id=button["payload"], label=button["title"]),) if button is not None else (),
        )
        message = record_confirmed_comment_reply(
            channel=current.comment.channel_connection,
            recipient=current.provider_recipient_id,
            source=current.source_job_id,
            outbound=outbound,
            message_id=current.provider_message_id,
            confirmed_at=current.comment.private_reply_sent_at,
        )
        # Only the verified signed comment supplies the public handle. Keep
        # any richer, previously recorded profile fields on this identity.
        username = data["raw"]["value"]["from"].get("username")
        if isinstance(username, str) and re.fullmatch(r"[A-Za-z0-9_.]{1,30}", username):
            identity = ContactChannelIdentity.objects.for_workspace(current.workspace_id).select_for_update().get(
                channel_connection=current.comment.channel_connection,
                platform_user_id=current.provider_recipient_id,
            )
            extra = dict(identity.extra or {})
            if extra.get("username") != username:
                identity.extra = {**extra, "username": username}
                identity.save(update_fields=["extra", "updated_at"])
        current.comment.contact = message.conversation.contact
        current.comment.save(update_fields=["contact", "updated_at"])
        current.inbox_projected_at = timezone.now()
        current.save(update_fields=["inbox_projected_at", "updated_at"])


def _recovery_context(payload: Any) -> tuple[Any, ExternalCampaignComment]:
    if not isinstance(payload, dict) or payload.keys() != RECOVERY_KEYS:
        raise HandoffRejectedError("Campos da recuperação inválidos.")
    workspace = _uuid(payload["workspace_id"])
    channel = _connection(workspace, _uuid(payload["connection_id"]))
    source = _source(payload["source_job_id"])
    account, recipient, comment_id = (_ig_id(payload[key]) for key in ("account_id", "recipient_id", "comment_id"))
    mid = payload["message_id"]
    if (
        channel.external_id != account
        or account == recipient
        or not isinstance(mid, str)
        or not re.fullmatch(r"[!-~]{1,200}", mid)
    ):
        raise HandoffRejectedError("Recuperação incompatível com a conta.")
    receipt = (
        ExternalCampaignComment.objects.for_workspace(workspace)
        .filter(
            source_job_id=source,
            comment__channel_connection=channel,
            comment__comment_id=comment_id,
            provider_message_id=mid,
            provider_recipient_id=recipient,
            private_state=ExternalCommentState.CONFIRMED,
            inbox_projected_at__isnull=False,
            comment__private_reply_sent_at__isnull=False,
        )
        .select_related("comment", "comment__contact")
        .first()
    )
    if receipt is None:
        raise HandoffRejectedError("Confirmação inicial indisponível.")
    return channel, receipt


def _recovery_result(receipt: ExternalCampaignComment) -> dict[str, Any]:
    result = {"state": str(receipt.recovery_state)}
    if receipt.recovery_state == ExternalCommentRecoveryState.CONFIRMED:
        result.update(
            reply_id=receipt.provider_recovery_reply_id, confirmed_at=receipt.recovery_confirmed_at.isoformat()
        )
    return result


def inspect_recovery(payload: Any) -> dict[str, Any]:
    """Read the durable result without ever contacting Meta."""
    _, receipt = _recovery_context(payload)
    return _recovery_result(receipt)


def _silent_for_recovery(channel: Any, receipt: ExternalCampaignComment, now: Any) -> bool:
    comment = receipt.comment
    if comment.contact is None or comment.contact.status != ContactStatus.ACTIVE:
        return False
    if not now - RECOVERY_DEADLINE <= comment.private_reply_sent_at <= now - WINDOW:
        return False
    message = (
        Message.objects.for_workspace(receipt.workspace_id)
        .filter(
            idempotency_key=f"external-comment:{receipt.source_job_id}",
            channel_connection=channel,
            conversation__contact=comment.contact,
            direction=MessageDirection.OUT,
            provider_message_id=receipt.provider_message_id,
            provider_recipient_id=receipt.provider_recipient_id,
            provider_confirmed_at=comment.private_reply_sent_at,
            status__in=(MessageStatus.SENT, MessageStatus.DELIVERED),
        )
        .select_related("conversation")
        .first()
    )
    if message is None or (
        message.conversation.automation_paused_until and message.conversation.automation_paused_until > now
    ):
        return False
    identities = list(
        ContactChannelIdentity.objects.for_workspace(receipt.workspace_id).filter(
            contact=comment.contact,
            channel_connection=channel,
        )[:2]
    )
    if len(identities) != 1 or identities[0].platform_user_id != receipt.provider_recipient_id:
        return False
    identity = identities[0]
    if identity.opted_out_at or (identity.last_inbound_at and identity.last_inbound_at >= comment.commented_at):
        return False
    return (
        not WebhookEventLog.objects.filter(
            connection=channel,
            received_at__gte=comment.commented_at,
            status=WebhookEventStatus.PROCESSED,
            raw__sender__id=receipt.provider_recipient_id,
        )
        .filter(Q(raw__has_key="read") | Q(raw__has_key="reaction"))
        .exists()
    )


def recover(payload: Any) -> dict[str, Any]:
    """At most one public reminder after an acknowledged, unread private reply."""
    if database.in_atomic_block:
        raise HandoffRejectedError("A recuperação exige uma transação própria.")
    channel, receipt = _recovery_context(payload)
    if receipt.recovery_state != ExternalCommentRecoveryState.PREPARED:
        return _recovery_result(receipt)
    if timezone.now() < receipt.comment.private_reply_sent_at + WINDOW:
        raise HandoffRejectedError("A recuperação ainda não venceu.")
    token = instagram.access_token(channel)
    with transaction.atomic(), advisory_lock(f"external-comment:{channel.pk}:{receipt.comment.comment_id}"):
        channel, receipt = _recovery_context(payload)
        if receipt.recovery_state != ExternalCommentRecoveryState.PREPARED:
            return _recovery_result(receipt)
        if not _silent_for_recovery(channel, receipt, timezone.now()):
            receipt.recovery_state = ExternalCommentRecoveryState.EXCLUDED
            receipt.save(update_fields=["recovery_state", "updated_at"])
            return _recovery_result(receipt)
        receipt.recovery_state = ExternalCommentRecoveryState.PROCESSING
        receipt.save(update_fields=["recovery_state", "updated_at"])
    reply = None
    failure = None
    try:
        reply = instagram.call(token, f"{receipt.comment.comment_id}/replies", {"message": RECOVERY_TEXT}, timeout=COMMENT_SEND_TIMEOUT)
    except Exception as error:  # A timeout or exception cannot prove the public reminder was not posted.
        failure = _failure(error)
        reply = None
    reply_id = reply.get("id") if isinstance(reply, dict) and "error" not in reply else None
    if (
        isinstance(reply_id, str)
        and re.fullmatch(r"[0-9]{1,30}", reply_id)
        and reply_id.lstrip("0")
        and reply_id != receipt.provider_public_reply_id
    ):
        receipt.recovery_state = ExternalCommentRecoveryState.CONFIRMED
        receipt.provider_recovery_reply_id = reply_id
        receipt.recovery_confirmed_at = timezone.now()
    else:
        receipt.recovery_state = ExternalCommentRecoveryState.AMBIGUOUS
        detail = failure or _failure()
        receipt.failure_detail = {**receipt.failure_detail, "recovery": detail}
        logger.warning("Instagram comment receipt %s phase=recovery state=ambiguous failure=%s", receipt.pk, detail)
    receipt.save(update_fields=["recovery_state", "provider_recovery_reply_id", "recovery_confirmed_at", "failure_detail", "updated_at"])
    return _recovery_result(receipt)
