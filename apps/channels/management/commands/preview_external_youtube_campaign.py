"""Validate the existing YouTube reply campaign against the connected channel."""

import json
import sys
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from apps.channels.models import ChannelConnection, ConnectionStatus
from apps.channels.providers import youtube
from apps.channels.youtube_campaigns import already_answered, select_candidates
from apps.common.platforms import Platform


class Command(BaseCommand):
    help = "Confere os pedidos de campanha do YouTube sem publicar respostas."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("--pages", type=int, default=20)

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            payload = json.load(sys.stdin)
            account = payload["config"]["canal"]
            connection = ChannelConnection.objects.for_workspace(UUID(payload["workspace_id"])).get(
                platform=Platform.YOUTUBE, external_id=account, status=ConnectionStatus.ACTIVE
            )
            if not connection.credentials.get("external_router_managed"):
                raise ValueError("Unexpected connection")
            if not 1 <= options["pages"] <= 100:
                raise ValueError("Invalid page limit")
            result = self.preview(payload["token"], payload["config"], payload["state"], options["pages"])
        except Exception:
            # OAuth tokens and comment contents must stay out of command output.
            raise CommandError("Não foi possível conferir a campanha do YouTube.") from None
        self.stdout.write(json.dumps(result, separators=(",", ":")))

    @staticmethod
    def preview(token: str, config: dict[str, Any], state: dict[str, Any], max_pages: int) -> dict[str, Any]:
        account = config["canal"]
        profile = youtube.read(token, "channels", {"part": "id", "mine": "true"})
        if not any(item.get("id") == account for item in profile.get("items", [])):
            raise ValueError("Channel mismatch")
        now = datetime.now(UTC)
        since = datetime.fromisoformat(config["desde"])
        minimum = max(since, now - timedelta(days=7))
        pages = []
        cursor = ""
        seen: set[str] = set()
        for _ in range(max_pages):
            parameters = {
                "part": "snippet,replies",
                "allThreadsRelatedToChannelId": account,
                "maxResults": 100,
                "order": "time",
                "textFormat": "plainText",
            }
            if cursor:
                parameters["pageToken"] = cursor
            page = youtube.read(token, "commentThreads", parameters)
            pages.append(page)
            cursor = page.get("nextPageToken", "")
            if not cursor or any(
                datetime.fromisoformat(item["snippet"]["topLevelComment"]["snippet"]["publishedAt"]) < minimum
                for item in page.get("items", [])
            ):
                break
            if cursor in seen:
                raise ValueError("Repeated page")
            seen.add(cursor)
        else:
            raise ValueError("Incomplete campaign scan")
        candidates = select_candidates(pages, config, state, now)
        eligible = 0
        for item in candidates:
            replies = youtube.read(
                token,
                "comments",
                {"part": "snippet", "parentId": item["comentarioId"], "maxResults": 100, "textFormat": "plainText"},
            )
            if any(
                reply.get("snippet", {}).get("parentId") != item["comentarioId"] for reply in replies.get("items", [])
            ):
                raise ValueError("Reply parent mismatch")
            if not already_answered(replies, account):
                eligible += 1
        return {
            "pages": len(pages),
            "threads": sum(len(page.get("items", [])) for page in pages),
            "candidates": len(candidates),
            "eligible": eligible,
            "sent": 0,
        }
