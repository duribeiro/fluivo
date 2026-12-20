"""Execute published keyword replies with durable per-comment reservations."""

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.channels.models import YouTubeCampaign, YouTubeCampaignReply, YouTubeReplyStatus
from apps.channels.providers import youtube
from apps.channels.youtube_campaigns import already_answered, select_candidates
from apps.channels.youtube_oauth import access_token


def scan_pages(token: str, config: dict[str, Any], now: datetime, max_pages: int) -> list[dict[str, Any]]:
    minimum = max(datetime.fromisoformat(config["desde"]), now - timedelta(days=7))
    pages = []
    cursors = set()
    cursor = ""
    for _ in range(max_pages):
        params = {
            "part": "snippet,replies",
            "allThreadsRelatedToChannelId": config["canal"],
            "maxResults": 100,
            "order": "time",
            "textFormat": "plainText",
        }
        if cursor:
            params["pageToken"] = cursor
        page = youtube.read(token, "commentThreads", params)
        pages.append(page)
        cursor = page.get("nextPageToken", "")
        if not cursor or any(
            datetime.fromisoformat(item["snippet"]["topLevelComment"]["snippet"]["publishedAt"]) < minimum
            for item in page.get("items", [])
        ):
            return pages
        if cursor in cursors:
            raise ValueError("Repeated page")
        cursors.add(cursor)
    raise ValueError("Incomplete campaign scan")


def read_replies(token: str, comment_id: str) -> dict[str, Any]:
    result = youtube.read(
        token, "comments", {"part": "snippet", "parentId": comment_id, "maxResults": 100, "textFormat": "plainText"}
    )
    if any(item.get("snippet", {}).get("parentId") != comment_id for item in result.get("items", [])):
        raise ValueError("Reply parent mismatch")
    return result


def delivery_state(campaign: YouTubeCampaign, now: datetime) -> dict[str, Any]:
    day = now.astimezone(UTC).date().isoformat()
    day_start = datetime.combine(now.astimezone(UTC).date(), datetime.min.time(), UTC)
    replies = YouTubeCampaignReply.objects.for_workspace(campaign.workspace_id).filter(campaign=campaign)
    legacy = campaign.legacy_state
    sent = dict(legacy.get("enviados", {}))
    sent.update(dict.fromkeys(replies.values_list("comment_id", flat=True), True))
    previous = int(legacy.get("enviadosHoje", 0)) if legacy.get("dia") == day else 0
    attempts = replies.filter(attempted_at__gte=day_start, attempted_at__lt=day_start + timedelta(days=1)).count()
    return {"dia": day, "enviadosHoje": previous + attempts, "enviados": sent}


@transaction.atomic
def reserve(campaign: YouTubeCampaign, candidate: dict[str, str]) -> YouTubeCampaignReply | None:
    current = YouTubeCampaign.objects.for_workspace(campaign.workspace_id).select_for_update().get(pk=campaign.pk)
    if not current.enabled or not current.native_owner or current.config != campaign.config:
        return None
    now = timezone.now()
    state = delivery_state(current, now)
    if state["enviadosHoje"] >= 100 or candidate["comentarioId"] in state["enviados"]:
        return None
    return YouTubeCampaignReply.objects.create(
        workspace_id=current.workspace_id,
        campaign=current,
        comment_id=candidate["comentarioId"],
        video_id=candidate["videoId"],
        text=candidate["resposta"],
        attempted_at=now,
    )


def owner_reply(responses: dict[str, Any], account: str) -> dict[str, Any] | None:
    return next(
        (
            item
            for item in responses.get("items", [])
            if item.get("id") and (item.get("snippet", {}).get("authorChannelId") or {}).get("value") == account
        ),
        None,
    )


def reconcile(campaign: YouTubeCampaign, token: str) -> int:
    """An ambiguous POST is never retried automatically; recover its receipt when visible."""
    pending = (
        YouTubeCampaignReply.objects.for_workspace(campaign.workspace_id)
        .filter(
            campaign=campaign,
            status__in=(YouTubeReplyStatus.RESERVED, YouTubeReplyStatus.UNCERTAIN),
            attempted_at__lt=timezone.now() - timedelta(minutes=2),
            updated_at__lt=timezone.now() - timedelta(minutes=5),
            attempted_at__gte=timezone.now() - timedelta(days=7),
        )
        .order_by("attempted_at")[:3]
    )
    recovered = 0
    for receipt in pending:
        existing = owner_reply(read_replies(token, receipt.comment_id), campaign.config["canal"])
        if existing:
            text = existing["snippet"].get("textOriginal")
            status = YouTubeReplyStatus.SENT if text == receipt.text else YouTubeReplyStatus.ALREADY_ANSWERED
            recovered += (
                YouTubeCampaignReply.objects.for_workspace(campaign.workspace_id)
                .filter(
                    pk=receipt.pk,
                    status__in=(YouTubeReplyStatus.RESERVED, YouTubeReplyStatus.UNCERTAIN),
                )
                .update(status=status, reply_id=existing["id"], updated_at=timezone.now())
            )
        else:
            YouTubeCampaignReply.objects.for_workspace(campaign.workspace_id).filter(
                pk=receipt.pk,
                status__in=(YouTubeReplyStatus.RESERVED, YouTubeReplyStatus.UNCERTAIN),
            ).update(status=YouTubeReplyStatus.UNCERTAIN, updated_at=timezone.now())
    return recovered


def run_campaign(campaign: YouTubeCampaign, max_pages: int = 20) -> dict[str, int]:
    if not campaign.enabled or not campaign.native_owner:
        return {"disabled": 1, "sent": 0}
    token = access_token(campaign.channel_connection)
    now = timezone.now()
    counts = Counter(sent=0, uncertain=0, recovered=reconcile(campaign, token))
    pages = scan_pages(token, campaign.config, now, max_pages)
    counts["threads"] = sum(len(page.get("items", [])) for page in pages)
    candidates = select_candidates(pages, campaign.config, delivery_state(campaign, now), now)
    counts["candidates"] = len(candidates)
    for candidate in candidates:
        comment_id = candidate["comentarioId"]
        responses = read_replies(token, comment_id)
        if already_answered(responses, campaign.config["canal"]):
            existing = owner_reply(responses, campaign.config["canal"])
            if existing:
                YouTubeCampaignReply.objects.for_workspace(campaign.workspace_id).get_or_create(
                    campaign=campaign,
                    comment_id=comment_id,
                    defaults={
                        "workspace_id": campaign.workspace_id,
                        "video_id": candidate["videoId"],
                        "text": candidate["resposta"],
                        "status": YouTubeReplyStatus.ALREADY_ANSWERED,
                        "reply_id": existing["id"],
                    },
                )
            counts["skipped"] += 1
            continue
        receipt = reserve(campaign, candidate)
        if receipt is None:
            continue
        try:
            result = youtube.reply(token, comment_id, receipt.text)
            snippet = result.get("snippet") or {}
            if not isinstance(result.get("id"), str) or not result["id"] or snippet.get("parentId") != comment_id:
                raise ValueError("Missing reply receipt")
        except Exception:
            receipt.status = YouTubeReplyStatus.UNCERTAIN
            counts["uncertain"] += 1
        else:
            receipt.status = YouTubeReplyStatus.SENT
            receipt.reply_id = result["id"]
            counts["sent"] += 1
        receipt.save(update_fields=["status", "reply_id", "updated_at"])
        if receipt.status == YouTubeReplyStatus.UNCERTAIN:
            break
    return dict(counts)
