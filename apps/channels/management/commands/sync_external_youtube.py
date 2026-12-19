"""Synchronize public comments using the connected YouTube workflow's OAuth token."""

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
from apps.channels.providers import youtube
from apps.channels.providers.exceptions import APIError
from apps.common.platforms import Platform
from apps.messaging.external_history import project_thread
from apps.queueing.locks import advisory_lock

CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")


class Command(BaseCommand):
    help = "Sincroniza comentários públicos pela credencial OAuth de uma automação existente."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("--pages", type=int, default=1)

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            payload = json.loads(sys.stdin.read(16385))
            workspace = UUID(payload["workspace_id"])
            account = payload["channel_id"]
            token = payload["token"]
            pages = options["pages"]
            if not CHANNEL_ID.fullmatch(account) or not isinstance(token, str) or not token or len(token) > 8192:
                raise ValueError("Invalid credentials")
            if not 1 <= pages <= 100:
                raise ValueError("Invalid range")
            result = self._sync(workspace, account, token, pages)
        except Exception:  # Payload contains an OAuth token; never expose exception details.
            raise CommandError(
                "Sincronização do YouTube não concluída. Confira o canal e a credencial OAuth."
            ) from None
        self.stdout.write(json.dumps(result, separators=(",", ":")))

    @staticmethod
    def _sync(workspace: UUID, account: str, token: str, pages: int) -> dict[str, Any]:
        profile = youtube.read(token, "channels", {"part": "id,snippet", "mine": "true"})
        owner = next((item for item in profile.get("items", []) if item.get("id") == account), None)
        if owner is None:
            raise ValueError("Channel mismatch")
        with transaction.atomic():
            connection, created = (
                ChannelConnection.objects.for_workspace(workspace)
                .select_for_update()
                .get_or_create(
                    platform=Platform.YOUTUBE,
                    external_id=account,
                    defaults={
                        "workspace_id": workspace,
                        "display_name": str(owner.get("snippet", {}).get("title") or account)[:200],
                    },
                )
            )
            if not created and not (connection.credentials or {}).get("external_router_managed"):
                raise ValueError("Existing native connection")
            if connection.status == ConnectionStatus.DISABLED:
                raise ValueError("Connection disabled")
            # The existing OAuth workflow owns refresh. No refresh token or
            # client secret needs to be duplicated in this deployment.
            connection.credentials = {"external_router_managed": True}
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
            params = {
                "part": "snippet,replies",
                "allThreadsRelatedToChannelId": account,
                "maxResults": 100,
                "order": "time",
                "textFormat": "plainText",
            }
            if cursor:
                params["pageToken"] = cursor
            try:
                response = youtube.read(token, "commentThreads", params)
            except APIError:
                counts["provider_error"] += 1
                break
            counts["pages"] += 1
            for thread in response.get("items", []):
                item = _thread(account, thread)
                if item:
                    with transaction.atomic(), advisory_lock(f"external-youtube:{connection.pk}"):
                        project_thread(connection, item, counts, address_pattern=CHANNEL_ID)
            cursor = response.get("nextPageToken", "")
            if not cursor or cursor in seen:
                counts["exhausted"] += 1
                break
            seen.add(cursor)
        if counts["pages"] and not counts["provider_error"]:
            ChannelConnection.objects.for_workspace(workspace).filter(pk=connection.pk).update(
                capabilities_cache={**connection.capabilities_cache, "external_sync_at": timezone.now().isoformat()}
            )
        return {"connection_id": str(connection.pk), "counts": dict(counts)}


def _thread(account: str, thread: dict[str, Any]) -> dict[str, Any] | None:
    snippet = thread.get("snippet") or {}
    root = snippet.get("topLevelComment") or {}
    root_data = root.get("snippet") or {}
    author = (root_data.get("authorChannelId") or {}).get("value", "")
    if not isinstance(author, str) or not CHANNEL_ID.fullmatch(author) or author == account:
        return None
    person = {"id": author, "name": root_data.get("authorDisplayName", "")}
    messages = []
    for comment in [root, *((thread.get("replies") or {}).get("comments") or [])]:
        info = comment.get("snippet") or {}
        sender = (info.get("authorChannelId") or {}).get("value", "")
        if sender not in (author, account):
            continue
        messages.append(
            {
                "id": comment.get("id"),
                "from": {"id": sender},
                "created_time": info.get("publishedAt"),
                "message": info.get("textOriginal") or info.get("textDisplay"),
                "context": {
                    "public_comment": True,
                    "video_id": snippet.get("videoId"),
                    "parent_id": info.get("parentId"),
                },
            }
        )
    return {"participants": {"data": [person, {"id": account}]}, "messages": {"data": messages}}
