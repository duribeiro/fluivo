"""Project a verified Page's existing Messenger conversations without routing sends."""

import json
import re
import sys
from collections import Counter
from typing import Any
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.channels.models import ChannelConnection, ConnectionStatus
from apps.channels.providers import messenger
from apps.channels.providers.exceptions import APIError
from apps.common.platforms import Platform
from apps.messaging.external_history import project_thread
from apps.queueing.locks import advisory_lock

PAGE_ID = re.compile(r"[0-9]{1,30}")


class Command(BaseCommand):
    help = "Sincroniza a Página e o histórico de Messenger de uma automação externa sem disparar mensagens."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("--pages", type=int, default=1)

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            payload = json.loads(sys.stdin.read(16385))
            page_id = payload["page_id"]
            token = payload.get("token", "")
            workspace = UUID(payload["workspace_id"])
            if not PAGE_ID.fullmatch(page_id) or not isinstance(token, str) or len(token) > 8192:
                raise ValueError("Invalid credentials")
            if not token:
                connection = ChannelConnection.objects.for_workspace(workspace).get(
                    platform=Platform.MESSENGER,
                    external_id=page_id,
                    status=ConnectionStatus.ACTIVE,
                )
                if not (connection.credentials or {}).get("external_router_managed"):
                    raise ValueError("Existing native connection")
                token = messenger.page_token(connection)
            pages = options["pages"]
            if not 1 <= pages <= 200:
                raise ValueError("Invalid range")
            result = self._sync(workspace, page_id, token, pages)
        except Exception:  # Never print a payload containing a provider credential.
            raise CommandError(
                "Sincronização do Messenger não concluída. Confira a Página, a credencial e os limites do provedor."
            ) from None
        self.stdout.write(json.dumps(result, separators=(",", ":")))

    @staticmethod
    def _sync(workspace: UUID, page_id: str, token: str, pages: int) -> dict[str, Any]:
        profile = messenger.graph_call(token, "GET", "me", params={"fields": "id,name"}, timeout=20)
        if str(profile.get("id")) != page_id:
            raise ValueError("Page mismatch")
        with transaction.atomic():
            connection, created = (
                ChannelConnection.objects.for_workspace(workspace)
                .select_for_update()
                .get_or_create(
                    platform=Platform.MESSENGER,
                    external_id=page_id,
                    defaults={
                        "workspace_id": workspace,
                        "display_name": str(profile.get("name") or page_id)[:200],
                        "status": ConnectionStatus.ACTIVE,
                    },
                )
            )
            if not created and not (connection.credentials or {}).get("external_router_managed"):
                raise ValueError("Existing native connection")
            if connection.status == ConnectionStatus.DISABLED:
                raise ValueError("Connection disabled")
            messenger.store_page_token(connection, token, external_router_managed=True)
            connection.status = ConnectionStatus.ACTIVE
            if created:
                connection.rotate_webhook_secret()
            connection.save(
                update_fields=["credentials", "status", "webhook_secret", "webhook_secret_digest", "updated_at"]
            )

        counts: Counter[str] = Counter()
        cursor = ""
        seen: set[str] = set()
        for _ in range(pages):
            params: dict[str, Any] = {
                "platform": "messenger",
                "fields": "id,participants,messages.limit(20){id,from,to,created_time,message}",
                "limit": 25,
            }
            if cursor:
                params["after"] = cursor
            try:
                response = messenger.graph_call(token, "GET", f"{page_id}/conversations", params=params, timeout=30)
            except APIError:
                counts["provider_error"] += 1
                break
            counts["pages"] += 1
            for item in response.get("data", []):
                with transaction.atomic(), advisory_lock(f"external-messenger:{connection.pk}"):
                    project_thread(connection, item, counts, address_pattern=PAGE_ID)
            paging = response.get("paging") or {}
            cursor = (paging.get("cursors") or {}).get("after", "")
            if not paging.get("next") or not cursor or cursor in seen:
                counts["exhausted"] += 1
                break
            seen.add(cursor)
        if counts["pages"] and not counts["provider_error"]:
            ChannelConnection.objects.for_workspace(workspace).filter(pk=connection.pk).update(
                capabilities_cache={**connection.capabilities_cache, "external_sync_at": timezone.now().isoformat()}
            )
        return {"connection_id": str(connection.pk), "counts": dict(counts)}
