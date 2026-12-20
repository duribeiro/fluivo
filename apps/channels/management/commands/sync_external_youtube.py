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
from apps.channels.youtube_oauth import access_token
from apps.common.platforms import Platform
from apps.messaging.external_history import project_thread
from apps.queueing.locks import advisory_lock

CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")


class Command(BaseCommand):
    help = "Sincroniza comentários públicos pela credencial OAuth de uma automação existente."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("--pages", type=int, default=1)
        parser.add_argument("--full-history", action="store_true")

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            payload = json.loads(sys.stdin.read(16385))
            workspace = UUID(payload["workspace_id"])
            account = payload["channel_id"]
            token = payload.get("token")
            pages = options["pages"]
            if token is None:
                connection = ChannelConnection.objects.for_workspace(workspace).get(
                    platform=Platform.YOUTUBE, external_id=account
                )
                token = access_token(connection)
            if not CHANNEL_ID.fullmatch(account) or not isinstance(token, str) or not token or len(token) > 8192:
                raise ValueError("Invalid credentials")
            if not 1 <= pages <= 100:
                raise ValueError("Invalid range")
            result = self._sync(workspace, account, token, pages, full_history=options["full_history"])
        except Exception:  # Payload contains an OAuth token; never expose exception details.
            raise CommandError(
                "Sincronização do YouTube não concluída. Confira o canal e a credencial OAuth."
            ) from None
        self.stdout.write(json.dumps(result, separators=(",", ":")))

    @staticmethod
    def _sync(workspace: UUID, account: str, token: str, pages: int, *, full_history: bool = False) -> dict[str, Any]:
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
            connection.credentials = {**connection.credentials, "external_router_managed": True}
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
                if full_history and not counts["provider_error"]:
                    thread = _expand_replies(thread, token, counts)
                for item in _threads(account, thread):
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


def _expand_replies(thread: dict[str, Any], token: str, counts: Counter[str]) -> dict[str, Any]:
    """YouTube commentThreads includes only a subset when a thread has many replies."""
    snippet = thread.get("snippet") or {}
    root_id = (snippet.get("topLevelComment") or {}).get("id")
    inline = (thread.get("replies") or {}).get("comments") or []
    total = snippet.get("totalReplyCount")
    if not isinstance(total, int) or total <= len(inline) or not isinstance(root_id, str) or not root_id:
        return thread
    collected = {comment["id"]: comment for comment in inline if comment.get("id")}
    cursor = ""
    seen: set[str] = set()
    while True:
        params = {"part": "snippet", "parentId": root_id, "maxResults": 100, "textFormat": "plainText"}
        if cursor:
            params["pageToken"] = cursor
        try:
            response = youtube.read(token, "comments", params)
        except APIError:
            counts["provider_error"] += 1
            break
        counts["reply_pages"] += 1
        collected.update({comment["id"]: comment for comment in response.get("items", []) if comment.get("id")})
        cursor = response.get("nextPageToken", "")
        if not cursor:
            break
        if cursor in seen:
            counts["provider_error"] += 1
            break
        seen.add(cursor)
    return {**thread, "replies": {"comments": list(collected.values())}}


def _threads(account: str, thread: dict[str, Any]) -> list[dict[str, Any]]:
    """Project each participant's comments without guessing the recipient of a public reply."""
    snippet = thread.get("snippet") or {}
    root = snippet.get("topLevelComment") or {}
    root_data = root.get("snippet") or {}
    root_author = (root_data.get("authorChannelId") or {}).get("value", "")
    if not isinstance(root_author, str) or not CHANNEL_ID.fullmatch(root_author) or root_author == account:
        return []
    people: dict[str, dict[str, Any]] = {}
    messages: dict[str, list[dict[str, Any]]] = {}
    for comment in [root, *((thread.get("replies") or {}).get("comments") or [])]:
        info = comment.get("snippet") or {}
        sender = (info.get("authorChannelId") or {}).get("value", "")
        if not isinstance(sender, str) or not CHANNEL_ID.fullmatch(sender):
            continue
        # The platform groups our public replies below the root; it does not
        # identify an addressed user when a reply mentions another participant.
        recipient = root_author if sender == account else sender
        if sender != account:
            person = people.setdefault(recipient, {"id": recipient, "name": ""})
            if info.get("authorDisplayName"):
                person["name"] = info["authorDisplayName"]
        messages.setdefault(recipient, []).append(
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
    return [
        {"participants": {"data": [person, {"id": account}]}, "messages": {"data": messages[recipient]}}
        for recipient, person in people.items()
    ]
