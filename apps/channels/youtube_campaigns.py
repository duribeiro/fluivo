"""Select public YouTube campaign replies using the existing campaign rules.

The caller supplies the channel, video-specific keywords, reply and previous
delivery state. A candidate is a comment ID, never a contact ID.
"""

import re
import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Any


def _normalized(text: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFD", text.lower()) if not "\u0300" <= char <= "\u036f")


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        return None
    return result if result.tzinfo else None


def select_candidates(
    pages: list[dict[str, Any]], config: dict[str, Any], state: dict[str, Any], now: datetime
) -> list[dict[str, str]]:
    since = _timestamp(config["desde"])
    if since is None or now.tzinfo is None:
        raise ValueError("Invalid campaign time window")
    minimum = max(since, now - timedelta(days=7))
    keywords = {_normalized(word) for word in config["palavras"]}
    campaigns = config.get("campanhas")
    by_video = {campaign["videoId"]: _normalized(campaign["palavra"]) for campaign in campaigns or []}
    starts_by_video = {campaign["videoId"]: _timestamp(campaign.get("desde")) for campaign in campaigns or []}
    day = now.astimezone(UTC).date().isoformat()
    sent_today = int(state.get("enviadosHoje", 0)) if state.get("dia") == day else 0
    limit = max(0, min(3, 100 - sent_today))
    candidates: list[dict[str, str]] = []
    seen: set[str] = set(state.get("enviados", {}))
    for page in pages:
        for thread in page.get("items", []):
            if len(candidates) >= limit:
                return candidates
            detail = thread.get("snippet") or {}
            comment = detail.get("topLevelComment") or {}
            snippet = comment.get("snippet") or {}
            comment_id = comment.get("id")
            video_id = detail.get("videoId")
            if not comment_id or comment_id in seen or not video_id or detail.get("canReply") is False:
                continue
            if (snippet.get("authorChannelId") or {}).get("value") == config["canal"]:
                continue
            if campaigns is not None and video_id not in by_video:
                continue
            published = _timestamp(snippet.get("publishedAt"))
            if published is None or published < minimum or published > now:
                continue
            video_start = starts_by_video.get(video_id)
            if video_start is not None and published < video_start:
                continue
            words = re.findall(r"[a-z]+", _normalized(snippet.get("textOriginal") or snippet.get("textDisplay") or ""))
            allowed = {by_video[video_id]} if campaigns is not None else keywords
            if not allowed.intersection(words):
                continue
            if already_answered({"items": (thread.get("replies") or {}).get("comments", [])}, config["canal"]):
                continue
            seen.add(comment_id)
            candidates.append({"comentarioId": comment_id, "videoId": video_id, "resposta": config["resposta"]})
    return candidates


def already_answered(replies: dict[str, Any], channel: str) -> bool:
    """Preserve the existing conservative decision when reply history is incomplete."""
    return bool(replies.get("nextPageToken")) or any(
        (reply.get("snippet", {}).get("authorChannelId") or {}).get("value") == channel
        for reply in replies.get("items", [])
    )
