"""Import the connected Instagram account's available conversation history."""

import json
import re
from collections import Counter
from datetime import datetime, timedelta
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.channels.instagram_oauth import access_token
from apps.channels.models import ChannelConnection, ConnectionStatus
from apps.channels.providers import instagram
from apps.channels.providers.exceptions import APIError
from apps.common.platforms import Platform
from apps.messaging.external_history import project_thread
from apps.queueing.locks import advisory_lock


ACCOUNT_ID = re.compile(r"[0-9]{1,30}")
THREAD_ID = re.compile(r"[A-Za-z0-9_=-]{1,200}")
MESSAGE_FIELDS = "id,from,to,created_time,message,attachments"
HISTORY_CURSOR = "instagram_history_cursor"
LIVE_DELIVERY_GRACE = timedelta(minutes=15)


def _text(value):
    return value.replace("\x00", "").strip()[:16000] if isinstance(value, str) else ""


def _normalize_message(raw):
    """Keep text and the actual visible template titles/CTA labels returned by Meta."""
    text = _text(raw.get("message"))
    attachments = (raw.get("attachments") or {}).get("data") or []
    types = set()
    templates = []
    parts = [text] if text else []
    for attachment in attachments:
        if not isinstance(attachment, dict):
            continue
        types.update(k[:80] for k in attachment if isinstance(k, str) and "\x00" not in k)
        template = attachment.get("generic_template")
        if not isinstance(template, dict):
            continue
        title = _text(template.get("title"))
        if title and title != text:
            parts.append(title)
        ctas = [{"title": _text(cta.get("title")), "type": _text(cta.get("type"))} for cta in (template.get("cta") or []) if isinstance(cta, dict) and _text(cta.get("title"))]
        if ctas:
            parts.append("\n".join(f"[{cta['title']}]" for cta in ctas))
        templates.append({"title": title, "buttons": ctas})
    if not parts:
        parts.append("[Anexo]" if types else "[Conteúdo indisponível no histórico do Instagram]")
    context = {"imported_history": True}
    if types:
        context["attachment_types"] = sorted(types)
    if templates:
        context["templates"] = templates
    if not text and not templates:
        context["content_unavailable"] = True
    return {**raw, "message": "\n\n".join(parts), "context": context}


def _cursor(response):
    paging = response.get("paging") or {}
    if not paging.get("next"):
        return ""
    cursor = (paging.get("cursors") or {}).get("after")
    if not isinstance(cursor, str) or not cursor or len(cursor) > 4096 or "\x00" in cursor:
        raise ValueError("Invalid pagination cursor")
    return cursor


def _expand_messages(thread, token, counts):
    ident = thread.get("id")
    if not isinstance(ident, str) or not THREAD_ID.fullmatch(ident):
        raise ValueError("Invalid conversation id")
    result = thread.get("messages") or {}
    messages = list(result.get("data") or [])
    seen = set()
    while cursor := _cursor(result):
        if cursor in seen:
            if not result.get("data"):
                # Graph can expose the same next cursor on its final empty page.
                break
            raise ValueError("Repeated message cursor")
        seen.add(cursor)
        result = instagram.call(token, f"{ident}/messages", method="GET", params={"fields": MESSAGE_FIELDS, "after": cursor, "limit": 100}, timeout=30)
        counts["message_pages"] += 1
        messages.extend(result.get("data") or [])
    return {**thread, "messages": {"data": messages}}


def _checkpoint(connection, *, cursor, full_history, complete):
    with transaction.atomic():
        current = ChannelConnection.objects.for_workspace(connection.workspace_id).select_for_update().get(pk=connection.pk)
        cache = dict(current.capabilities_cache or {})
        cache["external_sync_at"] = timezone.now().isoformat()
        if full_history:
            if complete:
                cache.pop(HISTORY_CURSOR, None)
                cache["instagram_history_complete_at"] = timezone.now().isoformat()
            else:
                cache[HISTORY_CURSOR] = cursor
                cache.pop("instagram_history_complete_at", None)
        current.capabilities_cache = cache
        current.save(update_fields=["capabilities_cache", "updated_at"])


def sync_history(connection, *, pages, full_history, restart=False, page_size=20):
    if not ACCOUNT_ID.fullmatch(connection.external_id):
        raise ValueError("Invalid account")
    token = access_token(connection)
    if not token:
        raise ValueError("Missing provider credential")
    counts = Counter()
    cutoff = timezone.now() - LIVE_DELIVERY_GRACE
    cursor = "" if restart or not full_history else (connection.capabilities_cache or {}).get(HISTORY_CURSOR, "")
    seen = {cursor} if cursor else set()
    error = None
    for _ in range(pages):
        params = {"platform": "instagram", "fields": f"id,participants,messages.limit(50){{{MESSAGE_FIELDS}}}", "limit": page_size}
        if cursor:
            params["after"] = cursor
        try:
            response = instagram.call(token, f"{connection.external_id}/conversations", method="GET", params=params, timeout=45)
            for thread in response.get("data", []):
                # The original page is still useful if requesting older messages fails.
                expansion_error = None
                if full_history:
                    try:
                        thread = _expand_messages(thread, token, counts)
                    except (APIError, ValueError) as exc:
                        expansion_error = exc
                messages = []
                for raw in (thread.get("messages") or {}).get("data", []):
                    counts["messages_observed"] += 1
                    try:
                        occurred = datetime.fromisoformat(raw.get("created_time", ""))
                    except (ValueError, TypeError):
                        counts["messages_skipped"] += 1
                        continue
                    if timezone.is_naive(occurred):
                        counts["messages_skipped"] += 1
                        continue
                    if occurred >= cutoff:
                        # Give live dispatch and its provider receipt time to settle first.
                        counts["recent_deferred"] += 1
                        continue
                    messages.append(_normalize_message(raw))
                with transaction.atomic(), advisory_lock(f"external-instagram:{connection.pk}"):
                    project_thread(connection, {**thread, "messages": {"data": messages}}, counts, address_pattern=ACCOUNT_ID)
                if expansion_error is not None:
                    raise expansion_error
            next_cursor = _cursor(response)
            if next_cursor and next_cursor in seen:
                if response.get("data"):
                    raise ValueError("Repeated conversation cursor")
                next_cursor = ""
        except APIError as exc:
            counts["provider_error"] += 1
            error = {"status": exc.status_code, "code": exc.code}
            break
        except ValueError:
            counts["pagination_error"] += 1
            break
        counts["pages"] += 1
        cursor = next_cursor
        _checkpoint(connection, cursor=cursor, full_history=full_history, complete=not cursor)
        if not cursor:
            counts["exhausted"] += 1
            break
        seen.add(cursor)
    return {"counts": dict(counts), "complete": bool(counts["exhausted"] and full_history), "error": error}


class Command(BaseCommand):
    help = "Importa conversas existentes do Instagram sem enviar mensagens ou iniciar fluxos."

    def add_arguments(self, parser):
        parser.add_argument("--workspace", required=True, type=UUID)
        parser.add_argument("--channel", required=True, type=UUID)
        parser.add_argument("--pages", type=int, default=1)
        parser.add_argument("--page-size", type=int, default=20)
        parser.add_argument("--full-history", action="store_true")
        parser.add_argument("--restart", action="store_true")

    def handle(self, *args, **options):
        try:
            if not 1 <= options["pages"] <= 200 or not 1 <= options["page_size"] <= 25:
                raise ValueError("Invalid page range")
            connection = ChannelConnection.objects.for_workspace(options["workspace"]).get(pk=options["channel"], platform=Platform.INSTAGRAM, status=ConnectionStatus.ACTIVE)
            result = sync_history(connection, pages=options["pages"], full_history=options["full_history"], restart=options["restart"], page_size=options["page_size"])
        except Exception:
            raise CommandError("Sincronização do histórico do Instagram não concluída.") from None
        self.stdout.write(json.dumps(result, separators=(",", ":")))
