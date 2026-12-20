"""Project verified provider history into native contacts and messages without routing."""

import re
from collections import Counter
from datetime import datetime
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.channels.models import ChannelConnection
from apps.contacts.models import Contact, ContactStatus
from apps.messaging.models import (
    ContactChannelIdentity,
    Conversation,
    Message,
    MessageDirection,
    MessageSource,
    MessageStatus,
)


@transaction.atomic
def project_thread(
    connection: ChannelConnection, item: dict[str, Any], counts: Counter[str], *, address_pattern: re.Pattern[str]
) -> None:
    people = [p for p in (item.get("participants") or {}).get("data", []) if p.get("id") != connection.external_id]
    if len(people) != 1:
        return
    person = people[0]
    address = person.get("id", "")
    if not isinstance(address, str) or not address_pattern.fullmatch(address):
        return
    workspace = connection.workspace_id
    identities = (
        ContactChannelIdentity.objects.for_workspace(workspace)
        .select_for_update()
        .filter(
            channel_connection=connection,
            platform_user_id=address,
        )
        .select_related("contact")
    )
    identity = identities.first()
    if identity is None:
        try:
            with transaction.atomic():
                contact = Contact.objects.create(workspace_id=workspace)
                identity = ContactChannelIdentity.objects.create(
                    contact=contact,
                    channel_connection=connection,
                    platform_user_id=address,
                    platform=connection.platform,
                )
        except IntegrityError:
            # A live webhook may have acquired this identity while history was read.
            identity = identities.get()
        else:
            counts["contacts_created"] += 1
    if identity.contact.status != ContactStatus.ACTIVE or identity.opted_out_at:
        return
    extra = dict(identity.extra or {})
    for field, key in (("name", "profile_name"), ("username", "username")):
        value = person.get(field)
        if isinstance(value, str) and value.strip() and not extra.get(key):
            extra[key] = value.replace("\x00", "").strip()[:200]
    if extra != identity.extra:
        identity.extra = extra
        identity.save(update_fields=["extra", "updated_at"])
    conversation, _ = Conversation.objects.for_workspace(workspace).get_or_create(
        contact=identity.contact,
        channel_connection=connection,
        defaults={"workspace_id": workspace},
    )
    latest = conversation.last_message_at
    for raw in (item.get("messages") or {}).get("data", []):
        mid = raw.get("id", "")
        author = (raw.get("from") or {}).get("id")
        text = raw.get("message")
        try:
            occurred = datetime.fromisoformat(raw.get("created_time", ""))
        except (ValueError, TypeError):
            counts["messages_skipped"] += 1
            continue
        if (
            not isinstance(mid, str)
            or not mid
            or len(mid) > 200
            or author not in (address, connection.external_id)
            or not isinstance(text, str)
            or not text.strip()
            or timezone.is_naive(occurred)
            or occurred > timezone.now()
        ):
            counts["messages_skipped"] += 1
            continue
        direction = MessageDirection.IN if author == address else MessageDirection.OUT
        message, created = Message.objects.for_workspace(workspace).get_or_create(
            channel_connection=connection,
            provider_message_id=mid,
            defaults={
                "conversation": conversation,
                "direction": direction,
                "workspace_id": workspace,
                "source": "" if direction == MessageDirection.IN else MessageSource.API,
                "body": {
                    "blocks": [{"type": "text", "text": text.replace("\x00", "")[:16000]}],
                    **({"external_context": raw["context"]} if isinstance(raw.get("context"), dict) else {}),
                },
                "status": MessageStatus.DELIVERED if direction == MessageDirection.IN else MessageStatus.SENT,
                "idempotency_key": f"external-{connection.platform}:{mid}",
            },
        )
        if message.conversation_id != conversation.pk:
            counts["message_conflicts"] += 1
            continue
        if created:
            Message.objects.for_workspace(workspace).filter(pk=message.pk).update(created_at=occurred)
            counts["messages_created"] += 1
        latest = max(latest, occurred) if latest else occurred
    if latest:
        Conversation.objects.for_workspace(workspace).filter(pk=conversation.pk).filter(
            Q(last_message_at__isnull=True) | Q(last_message_at__lt=latest)
        ).update(last_message_at=latest, updated_at=timezone.now())
        Contact.objects.for_workspace(workspace).filter(pk=identity.contact_id).filter(
            Q(last_interaction_at__isnull=True) | Q(last_interaction_at__lt=latest)
        ).update(last_interaction_at=latest, updated_at=timezone.now())
    counts["conversations"] += 1
