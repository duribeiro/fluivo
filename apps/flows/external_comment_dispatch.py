"""Send an externally selected Instagram comment campaign through Fluivo.

The signed, processed comment and its existing comment guard govern the
dispatch. Each provider call is reserved in its own committed transaction;
a process loss after that reservation can never cause a second send.
"""

import hashlib
import hmac
import json
from typing import Any

from django.db import connection as database
from django.db import transaction
from django.utils import timezone

from apps.channels.events import Button, OutboundMessage, TextBlock
from apps.channels.models import WebhookEventLog, WebhookEventStatus
from apps.channels.providers import instagram
from apps.channels.providers.exceptions import APIError
from apps.channels.views_webhooks import MAX_RAW_BYTES, _dedup_id
from apps.common.platforms import Platform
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
from apps.flows.models import ExternalCampaignComment, ExternalCommentState
from apps.flows.triggers import guards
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
    receipt: ExternalCampaignComment, phase: str, reply: dict[str, Any] | None, *, refused: bool = False
) -> None:
    with transaction.atomic():
        field = f"{phase}_state"
        fields = [field, "updated_at"]
        confirmed = False
        if isinstance(reply, dict) and "error" not in reply:
            if phase == "private":
                mid, recipient = reply.get("message_id"), reply.get("recipient_id")
                confirmed = (
                    isinstance(mid, str)
                    and 0 < len(mid) <= 1024
                    and mid.isascii()
                    and mid.isprintable()
                    and not any(char.isspace() for char in mid)
                    and isinstance(recipient, str)
                    and recipient.isascii()
                    and recipient.isdecimal()
                    and len(recipient) <= 30
                    and bool(recipient.lstrip("0"))
                    and recipient != receipt.comment.channel_connection.external_id
                )
                if confirmed:
                    receipt.provider_message_id = mid
                    receipt.provider_recipient_id = recipient
                    fields.extend(["provider_message_id", "provider_recipient_id"])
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
        try:
            if phase == "private":
                reply = instagram.call(token, "me/messages", _message(data), classify_privacy_refusal=True)
            else:
                text = (
                    data["refusal_public_text"]
                    if receipt.private_state == ExternalCommentState.REFUSED
                    else data["public_text"]
                )
                reply = instagram.call(token, f"{data['comment_id']}/replies", {"message": text})
        except APIError as error:
            refused = phase == "private" and error.status_code == 400 and error.category == "private_reply_refused"
            reply = None
        except Exception:  # A provider transport failure cannot prove that the reply did not happen.
            reply = None
        _finish(receipt, phase, reply, refused=refused)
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
        current.comment.contact = message.conversation.contact
        current.comment.save(update_fields=["contact", "updated_at"])
        current.inbox_projected_at = timezone.now()
        current.save(update_fields=["inbox_projected_at", "updated_at"])
