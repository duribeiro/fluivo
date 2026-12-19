"""YouTube public-comment read adapter for externally managed reply workflows."""

from typing import Any

from apps.channels.capabilities import capabilities_for
from apps.channels.events import NormalizedEvent, SendResult, SendStatus
from apps.channels.providers.base import Adapter, request_json
from apps.channels.registry import register_adapter
from apps.common.platforms import Platform

API_ROOT = "https://www.googleapis.com/youtube/v3"


def read(token: str, path: str, params: dict[str, Any]) -> dict[str, Any]:
    """Use the Google access token owned by the connected workflow."""
    if path not in ("channels", "commentThreads", "comments"):
        raise ValueError("Unsupported YouTube read endpoint")
    return request_json(
        "GET", f"{API_ROOT}/{path}", params=params, headers={"Authorization": f"Bearer {token}"}, timeout=30
    )


class YouTubeAdapter(Adapter):
    platform = Platform.YOUTUBE
    capabilities = capabilities_for(Platform.YOUTUBE)

    def verify_webhook(self, request: Any, connection: Any) -> bool:
        return False  # Public comment discovery is performed through the API.

    def parse_events(self, request: Any, connection: Any) -> list[NormalizedEvent]:
        return []

    def send(self, connection: Any, identity: Any, outbound: Any) -> SendResult:
        # A chat reply cannot safely select a public comment from a person's
        # multiple threads. The connected workflow owns comment replies.
        return SendResult(status=SendStatus.FAILED, error="external_public_comment_workflow")


register_adapter(Platform.YOUTUBE, YouTubeAdapter)
