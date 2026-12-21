"""Dispatch signed Facebook campaign events with durable, at-most-once receipts."""

import base64
import hashlib
import json
import logging
import re
import unicodedata
from datetime import datetime, timedelta, UTC
from urllib.parse import urlsplit

from django.db import transaction
from django.utils import timezone

from apps.channels.models import MessengerCampaign, MessengerCampaignAdmission, MessengerCampaignReceipt, ConnectionStatus
from apps.channels.events import Button, OutboundMessage, TextBlock
from apps.channels.providers import messenger
from apps.channels.security import verify_signature_header

ID = re.compile(r"[0-9]{1,30}")
COMPOSITE_ID = re.compile(r"[0-9]{1,30}_[0-9]{1,30}")
TRACKING_TOKEN = re.compile(r"[a-f0-9]{48}")
logger = logging.getLogger(__name__)


def words(text):
    text = unicodedata.normalize("NFD", text.lower())
    return re.findall(r"\w+", "".join(char for char in text if not unicodedata.category(char).startswith("M")))


def validate_config(config, page_id):
    if config.get("page_id") != page_id or not ID.fullmatch(page_id):
        raise ValueError("Invalid page")
    campaigns = config.get("campaigns", [])
    if not campaigns or len(campaigns) > 100:
        raise ValueError("Invalid campaigns")
    seen = set()
    for campaign in campaigns:
        post_id = campaign["post_id"]
        if not COMPOSITE_ID.fullmatch(post_id) or not post_id.startswith(page_id + "_") or post_id in seen:
            raise ValueError("Invalid post")
        seen.add(post_id)
        if words(campaign["keyword"]) != [campaign["keyword"]] or not campaign["title"].strip():
            raise ValueError("Invalid campaign")
    if config.get("legacy_post_id") not in seen:
        raise ValueError("Invalid legacy post")
    prefix = urlsplit(config["tracking_prefix"])
    if prefix.scheme != "https" or not prefix.hostname or prefix.username or prefix.password or prefix.query or prefix.fragment or not prefix.path.endswith("/"):
        raise ValueError("Invalid tracking prefix")
    if not 1 <= len(config["public_confirmation"]) <= 500:
        raise ValueError("Invalid confirmation")
    return config


def _signed_payload(connection, request):
    encoded = request["raw_base64"]
    if len(encoded) > 1_400_000:
        raise ValueError("Oversized event")
    raw = base64.b64decode(encoded, validate=True)
    if not verify_signature_header(secret=(connection.credentials or {}).get("facebook_app_secret", ""), raw_body=raw, header_value=request.get("signature")):
        raise ValueError("Invalid signature")
    payload = json.loads(raw)
    if payload.get("object") != "page":
        raise ValueError("Invalid object")
    return payload


def _first_name(name):
    first = name.split()[0] if name.split() else ""
    if 1 <= len(first) <= 40 and unicodedata.category(first[0])[0] in ("L", "M") and all(unicodedata.category(char)[0] in ("L", "M") or char in "'’-" for char in first):
        return first
    return ""


def _comment_events(payload, config):
    page_id = config["page_id"]
    by_post = {item["post_id"].split("_")[-1]: item for item in config["campaigns"]}
    for entry in payload.get("entry", []):
        if str(entry.get("id")) != page_id:
            continue
        for change in entry.get("changes", []):
            value = change.get("value", {})
            if change.get("field") != "feed" or value.get("item") != "comment" or value.get("verb") != "add":
                continue
            comment_id = str(value.get("comment_id", ""))
            post = str(value.get("post_id", "")).split("_")[-1]
            campaign = by_post.get(post)
            parent = str(value.get("parent_id") or post).split("_")[-1]
            author = value.get("from") or {}
            author_id = str(author.get("id") or "")
            if not COMPOSITE_ID.fullmatch(comment_id) or comment_id.split("_")[0] != post:
                continue
            message = value.get("message")
            if not campaign or parent != post or author_id == page_id or not isinstance(message, str) or campaign["keyword"] not in words(message):
                continue
            yield campaign, comment_id, _first_name(str(author.get("name") or "")), author_id or comment_id.split("_")[-1]


def _postback_events(payload, config):
    page_id = config["page_id"]
    post_id = config["legacy_post_id"]
    expected = "GUIA_SONO:" + post_id
    campaign = next(item for item in config["campaigns"] if item["post_id"] == post_id)
    for entry in payload.get("entry", []):
        if str(entry.get("id")) != page_id:
            continue
        for event in entry.get("messaging", []):
            postback = event.get("postback") or {}
            sender = str((event.get("sender") or {}).get("id", ""))
            recipient = str((event.get("recipient") or {}).get("id", ""))
            if not ID.fullmatch(sender) or sender == page_id or recipient != page_id or postback.get("payload") != expected:
                continue
            timestamp = event.get("timestamp")
            if not isinstance(timestamp, (int, float)):
                continue
            event_hash = hashlib.sha256(json.dumps([page_id, sender, expected, timestamp, postback.get("mid")], separators=(",", ":")).encode()).hexdigest()
            occurred = datetime.fromtimestamp(timestamp / 1000 if timestamp >= 10**12 else timestamp, UTC)
            if timezone.now() - timedelta(hours=24) <= occurred <= timezone.now():
                yield campaign, sender, event_hash, occurred


def signed_event(connection, config, request):
    payload = _signed_payload(connection, request)
    event_key = request["event_key"]
    if request["phase"] in {"private", "public"}:
        for campaign, comment_id, name, _ in _comment_events(payload, config):
            if comment_id == event_key:
                return campaign, comment_id, name
    elif request["phase"] == "postback":
        for campaign, sender, event_hash, _ in _postback_events(payload, config):
            if event_hash == event_key:
                return campaign, sender, ""
    raise ValueError("No eligible signed event")


@transaction.atomic
def select_events(campaign, request):
    payload = _signed_payload(campaign.channel_connection, request)
    locked = MessengerCampaign.objects.for_workspace(campaign.workspace_id).select_for_update().get(pk=campaign.pk)
    config = locked.config
    page_id = config["page_id"]
    legacy = next(item for item in config["campaigns"] if item["post_id"] == config["legacy_post_id"])
    result = {"legacy": {**legacy, "page_id": page_id}, "comments": [], "postbacks": []}
    if campaign.channel_connection.status != ConnectionStatus.ACTIVE:
        return result
    admissions = MessengerCampaignAdmission.objects.for_workspace(campaign.workspace_id)
    now = timezone.now()
    seen = set()
    for selected, comment_id, name, tracking_recipient in _comment_events(payload, config):
        if comment_id in seen:
            continue
        seen.add(comment_id)
        expires = now + timedelta(days=7) if locked.enabled else now
        admission, _ = admissions.get_or_create(campaign=locked, kind="comment", event_key=comment_id, defaults={"workspace_id": campaign.workspace_id, "config": config, "expires_at": expires})
        if locked.enabled and admission.expires_at > now and admission.config == config:
            result["comments"].append({"comment_id": comment_id, "key": f"{page_id}:{comment_id}", "first_name": name, "tracking_recipient": tracking_recipient, "campaign": {**selected, "page_id": page_id}})
    recipients = set()
    for _, sender, event_hash, occurred in _postback_events(payload, config):
        if sender in recipients:
            continue
        recipients.add(sender)
        expires = occurred + timedelta(hours=24) if locked.enabled else now
        admission, _ = admissions.get_or_create(campaign=locked, kind="postback", event_key=event_hash, defaults={"workspace_id": campaign.workspace_id, "config": config, "expires_at": expires})
        if locked.enabled and admission.expires_at > now and admission.config == config:
            result["postbacks"].append({"key": f"{page_id}:guia:{config['legacy_post_id']}:{sender}:{event_hash}"})
    return result


def delivery_body(config, campaign, phase, recipient, name, tracking_link):
    if phase == "public":
        return {"message": config["public_confirmation"]}
    prefix = config["tracking_prefix"]
    if not isinstance(tracking_link, str) or not tracking_link.startswith(prefix) or not TRACKING_TOKEN.fullmatch(tracking_link[len(prefix):]):
        raise ValueError("Invalid tracked link")
    buttons = [
        {"type": "web_url", "title": "Abrir meu guia", "url": tracking_link},
        {"type": "web_url", "title": "Seguir a página", "url": "https://www.facebook.com/" + config["page_id"] + "/"},
    ]
    if phase == "private":
        first_name = _first_name(name)
        greeting = "Oi, " + first_name if first_name else "Oi"
        text = f"{greeting}!\n\nAqui está o link de acesso ao {campaign['title']} 💛\n\nToque em “Abrir meu guia” para acessar a página do material. E, se quiser acompanhar os próximos conteúdos, o link da página está logo abaixo."
        envelope = {"recipient": {"comment_id": recipient}}
    else:
        text = f"Aqui está o seu {campaign['title']} 💛\n\nAbra o guia e, se quiser acompanhar os próximos conteúdos, siga a página no botão abaixo."
        envelope = {"recipient": {"id": recipient}, "messaging_type": "RESPONSE"}
    envelope["message"] = {"attachment": {"type": "template", "payload": {"template_type": "button", "text": text, "buttons": buttons}}}
    return envelope


def _ack(receipt):
    if receipt.status != "sent":
        return {"error": "delivery_unconfirmed"}
    if receipt.phase == "public":
        return {"id": receipt.provider_id}
    return {"message_id": receipt.provider_id, "recipient_id": receipt.recipient_id}


def dispatch(campaign, request):
    connection = campaign.channel_connection
    if connection.status != ConnectionStatus.ACTIVE:
        return {"error": "campaign_disabled"}
    phase = request["phase"]
    key = request["event_key"]
    kind = "postback" if phase == "postback" else "comment"
    admission = MessengerCampaignAdmission.objects.for_workspace(campaign.workspace_id).filter(campaign=campaign, kind=kind, event_key=key).first()
    if campaign.native_selection and admission is None:
        return {"error": "event_not_admitted"}
    if not campaign.native_selection and not campaign.enabled:
        return {"error": "campaign_disabled"}
    config = admission.config if admission else campaign.config
    selected, recipient, name = signed_event(connection, config, request)
    body = delivery_body(config, selected, phase, recipient, name, request.get("tracking_link"))
    fingerprint = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    receipts = MessengerCampaignReceipt.objects.for_workspace(campaign.workspace_id)
    previous = receipts.filter(campaign=campaign, phase=phase, event_key=key).first()
    if previous:
        return _ack(previous) if previous.fingerprint == fingerprint else {"error": "event_conflict"}
    if admission and admission.expires_at <= timezone.now():
        return {"error": "event_expired"}
    token = messenger.page_token(connection)
    if phase == "private":
        eligibility = messenger.graph_call(token, "GET", recipient, params={"fields": "id,created_time,can_reply_privately"}, timeout=20)
        created = datetime.fromisoformat(eligibility["created_time"].replace("Z", "+00:00"))
        if eligibility.get("can_reply_privately") is not True or str(eligibility.get("id")) != recipient or not timezone.now() - timedelta(days=7) <= created <= timezone.now():
            return {"error": "ineligible_comment"}
    with transaction.atomic():
        locked = MessengerCampaign.objects.for_workspace(campaign.workspace_id).select_for_update().get(pk=campaign.pk)
        if locked.native_selection and admission is None:
            return {"error": "event_not_admitted"}
        if not locked.native_selection and (not locked.enabled or locked.config != config):
            return {"error": "campaign_changed"}
        previous = receipts.filter(campaign=locked, phase=phase, event_key=key).first()
        if previous:
            return _ack(previous) if previous.fingerprint == fingerprint else {"error": "event_conflict"}
        if phase == "public" and not receipts.filter(campaign=locked, phase="private", event_key=key, status="sent").exists():
            return {"error": "private_delivery_unconfirmed"}
        receipt = receipts.create(campaign=locked, phase=phase, event_key=key, fingerprint=fingerprint, workspace_id=campaign.workspace_id)
    path = f"{recipient}/comments" if phase == "public" else f"{config['page_id']}/messages"
    try:
        result = messenger.graph_call(token, "POST", path, json=body, timeout=20)
        provider_id = str(result.get("id" if phase == "public" else "message_id") or "")
        recipient_id = str(result.get("recipient_id") or "")
        if not provider_id or len(provider_id) > 1024 or len(recipient_id) > 30:
            raise ValueError("Unconfirmed provider response")
        receipt.provider_id = provider_id
        receipt.recipient_id = recipient_id
        receipt.status = "sent"
    except Exception:
        receipt.status = "uncertain"
    receipt.save(update_fields=["status", "provider_id", "recipient_id", "updated_at"])
    if receipt.status == "sent" and phase != "public" and len(receipt.provider_id) <= 200 and ID.fullmatch(receipt.recipient_id):
        _project_delivery(connection, receipt, body)
    return _ack(receipt)


def _project_delivery(connection, receipt, body):
    from apps.messaging.models import Message
    from apps.messaging.services import record_confirmed_comment_reply

    template = body["message"]["attachment"]["payload"]
    outbound = OutboundMessage(
        blocks=(TextBlock(template["text"]),),
        buttons=tuple(Button(str(index), button["title"], button["url"]) for index, button in enumerate(template["buttons"])),
    )
    try:
        with transaction.atomic():
            if not Message.objects.for_workspace(connection.workspace_id).filter(provider_message_id=receipt.provider_id).exists():
                record_confirmed_comment_reply(channel=connection, recipient=receipt.recipient_id, source=str(receipt.pk), outbound=outbound, message_id=receipt.provider_id, confirmed_at=timezone.now())
    except Exception:
        logger.warning("Could not project confirmed Messenger campaign receipt %s", receipt.pk)
