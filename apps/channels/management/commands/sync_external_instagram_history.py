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
HISTORY_PROGRESS = "instagram_history_progress"
HISTORY_DEFERRED = "instagram_history_deferred"
HISTORY_SCAN_COMPLETE = "instagram_history_scan_complete_at"
SNAPSHOT_CURSOR = "instagram_snapshot_cursor"
RETRY_AFTER = "instagram_history_retry_after"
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


def _project(connection, thread, result, counts, cutoff):
    messages = []
    for raw in result.get("data", []):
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
    project_thread(connection, {**thread, "messages": {"data": messages}}, counts, address_pattern=ACCOUNT_ID)


def _checkpoint(connection, *, updates, remove=(), mark_synced=True):
    with transaction.atomic():
        current = ChannelConnection.objects.for_workspace(connection.workspace_id).select_for_update().get(pk=connection.pk)
        cache = dict(current.capabilities_cache or {})
        if mark_synced:
            cache["external_sync_at"] = timezone.now().isoformat()
        cache.update(updates)
        for key in remove:
            cache.pop(key, None)
        current.capabilities_cache = cache
        current.save(update_fields=["capabilities_cache", "updated_at"])


def _valid_thread(thread, account):
    ident = thread.get("id")
    people = (thread.get("participants") or {}).get("data", [])
    participant_ids = [person.get("id") for person in people]
    return (
        isinstance(ident, str) and THREAD_ID.fullmatch(ident) is not None
        and len(participant_ids) == 2 and account in participant_ids
        and all(isinstance(value, str) and ACCOUNT_ID.fullmatch(value) for value in participant_ids)
        and len(set(participant_ids)) == 2
    )


class RequestBudgetExhaustedError(Exception):
    pass


def _retry_deferred(connection, deferred, read, counts, cutoff):
    """Recover isolated conversations without preventing the main traversal."""
    for ident, progress in list(deferred.items()):
        try:
            if not progress.get("participants"):
                thread = read(ident, {"fields": f"id,participants,messages.limit(50){{{MESSAGE_FIELDS}}}"}, 45)
                if thread.get("id") != ident or not _valid_thread(thread, connection.external_id):
                    counts["deferred_unavailable"] += 1
                    continue
                result = thread.get("messages") or {}
                with transaction.atomic(), advisory_lock(f"external-instagram:{connection.pk}"):
                    _project(connection, thread, result, counts, cutoff)
                    if message_cursor := _cursor(result):
                        progress = {"participants": thread["participants"], "cursor": message_cursor, "seen": []}
                        deferred[ident] = progress
                    else:
                        del deferred[ident]
                    _checkpoint(connection, updates={HISTORY_DEFERRED: deferred})
            while ident in deferred:
                message_cursor = progress["cursor"]
                result = read(f"{ident}/messages", {"fields": MESSAGE_FIELDS, "after": message_cursor, "limit": 100}, 30)
                next_cursor = _cursor(result)
                if next_cursor and next_cursor in [*progress["seen"], message_cursor]:
                    if result.get("data"):
                        raise ValueError("Repeated deferred message cursor")
                    next_cursor = ""
                with transaction.atomic(), advisory_lock(f"external-instagram:{connection.pk}"):
                    _project(connection, progress, result, counts, cutoff)
                    if next_cursor:
                        progress["seen"].append(message_cursor)
                        progress["cursor"] = next_cursor
                    else:
                        del deferred[ident]
                    _checkpoint(connection, updates={HISTORY_DEFERRED: deferred})
            counts["deferred_resolved"] += 1
        except APIError as exc:
            if exc.status_code != 500 or exc.code != "1":
                raise
            counts["deferred_unavailable"] += 1


def sync_history(connection, *, pages, full_history, restart=False, page_size=20, snapshot=False, request_budget=20):
    if not ACCOUNT_ID.fullmatch(connection.external_id):
        raise ValueError("Invalid account")
    token = access_token(connection)
    if not token:
        raise ValueError("Missing provider credential")
    counts = Counter()
    effective_limits = {}

    def read(path, params, timeout):
        endpoint = path.rsplit("/", 1)[-1]
        limit = params.get("limit")
        if limit is not None:
            limit = min(limit, effective_limits.get(endpoint, limit))
        while True:
            if counts["provider_requests"] >= request_budget:
                raise RequestBudgetExhaustedError
            counts["provider_requests"] += 1
            try:
                return instagram.call(token, path, method="GET", params={**params, "limit": limit} if limit is not None else params, timeout=timeout)
            except APIError as exc:
                if exc.status_code != 500 or exc.code != "1" or limit in (None, 1):
                    raise
                # Graph can reject a large page even when the same cursor works
                # with a smaller limit. Keep the cursor and spend the same budget.
                limit = max(1, limit // 2)
                effective_limits[endpoint] = limit
                counts["page_size_reductions"] += 1

    cutoff = timezone.now() - LIVE_DELIVERY_GRACE
    cache = connection.capabilities_cache or {}
    deferred = dict(cache.get(HISTORY_DEFERRED) or {})
    durable = full_history or snapshot
    cursor_key = HISTORY_CURSOR if full_history else SNAPSHOT_CURSOR
    completed_key = "instagram_history_complete_at" if full_history else "instagram_snapshot_complete_at"
    if durable and cache.get(completed_key) and not restart:
        return {"counts": {}, "complete": True, "error": None}
    cursor = "" if restart or not durable else cache.get(cursor_key, "")
    progress = cache.get(HISTORY_PROGRESS) if full_history and not restart else None
    if restart and durable:
        _checkpoint(connection, updates={}, remove=(cursor_key, completed_key, *((HISTORY_PROGRESS, HISTORY_SCAN_COMPLETE) if full_history else ())))
    if full_history and cache.get(HISTORY_SCAN_COMPLETE) and not restart:
        error = None
        try:
            _retry_deferred(connection, deferred, read, counts, cutoff)
        except APIError as exc:
            error = {"status": exc.status_code, "code": exc.code}
            counts["provider_error"] += 1
            if exc.code in {"4", "17", "32", "613"} or exc.status_code == 429:
                wait = max(3600, getattr(exc, "retry_after", None) or 0)
                _checkpoint(connection, updates={RETRY_AFTER: (timezone.now() + timedelta(seconds=wait)).isoformat()}, mark_synced=False)
        except RequestBudgetExhaustedError:
            counts["budget_exhausted"] += 1
        except ValueError:
            counts["pagination_error"] += 1
        counts["deferred_remaining"] = len(deferred)
        if not deferred:
            _checkpoint(connection, updates={completed_key: timezone.now().isoformat()}, remove=(HISTORY_DEFERRED,))
        return {"counts": dict(counts), "complete": not deferred, "error": error}
    seen = {cursor} if cursor else set()
    error = None
    for _ in range(pages):
        params = {"platform": "instagram", "fields": f"id,participants,messages.limit(50){{{MESSAGE_FIELDS}}}", "limit": page_size}
        if cursor:
            params["after"] = cursor
        try:
            if progress is None:
                endpoint = f"{connection.external_id}/conversations"
                unreadable = None
                try:
                    response = read(endpoint, params, 45)
                except APIError as exc:
                    if not durable or exc.status_code != 500 or exc.code != "1":
                        raise
                    response = read(endpoint, {**params, "fields": "id", "limit": 1}, 45)
                    items = response.get("data") or []
                    if len(items) != 1 or not isinstance(items[0].get("id"), str) or not THREAD_ID.fullmatch(items[0]["id"]):
                        raise exc
                    unreadable = items[0]["id"]
                    # Do not keep shrinking successful conversation queries
                    # because one thread's expanded fields are unavailable.
                    effective_limits.pop("conversations", None)
                next_cursor = _cursor(response)
                if next_cursor and next_cursor in seen:
                    if response.get("data"):
                        raise ValueError("Repeated conversation cursor")
                    next_cursor = ""
                progress = {"next_cursor": next_cursor, "threads": []}
                with transaction.atomic(), advisory_lock(f"external-instagram:{connection.pk}"):
                    if unreadable:
                        deferred.setdefault(unreadable, {})
                        counts["threads_deferred"] += 1
                    for thread in [] if unreadable else response.get("data", []):
                        if not _valid_thread(thread, connection.external_id):
                            counts["threads_skipped"] += 1
                            continue
                        result = thread.get("messages") or {}
                        _project(connection, thread, result, counts, cutoff)
                        if full_history and (message_cursor := _cursor(result)):
                            progress["threads"].append({"id": thread["id"], "participants": thread["participants"], "cursor": message_cursor, "seen": []})
                        elif full_history:
                            deferred.pop(thread["id"], None)
                    if full_history:
                        _checkpoint(connection, updates={cursor_key: cursor, HISTORY_PROGRESS: progress, HISTORY_DEFERRED: deferred})
            while progress["threads"]:
                thread = progress["threads"][0]
                message_cursor = thread["cursor"]
                try:
                    result = read(f"{thread['id']}/messages", {"fields": MESSAGE_FIELDS, "after": message_cursor, "limit": 100}, 30)
                except APIError as exc:
                    if exc.status_code != 500 or exc.code != "1":
                        raise
                    # Keep the exact older-message cursor and continue the
                    # remaining conversations before retrying this thread.
                    with transaction.atomic(), advisory_lock(f"external-instagram:{connection.pk}"):
                        deferred[thread["id"]] = thread
                        progress["threads"].pop(0)
                        _checkpoint(connection, updates={cursor_key: cursor, HISTORY_PROGRESS: progress, HISTORY_DEFERRED: deferred})
                    effective_limits.pop("messages", None)
                    counts["threads_deferred"] += 1
                    continue
                counts["message_pages"] += 1
                next_message_cursor = _cursor(result)
                if next_message_cursor and next_message_cursor in (thread["seen"] + [message_cursor]):
                    if result.get("data"):
                        raise ValueError("Repeated message cursor")
                    next_message_cursor = ""
                with transaction.atomic(), advisory_lock(f"external-instagram:{connection.pk}"):
                    _project(connection, thread, result, counts, cutoff)
                    if next_message_cursor:
                        thread["seen"].append(message_cursor)
                        thread["cursor"] = next_message_cursor
                    else:
                        progress["threads"].pop(0)
                        deferred.pop(thread["id"], None)
                    _checkpoint(connection, updates={cursor_key: cursor, HISTORY_PROGRESS: progress, HISTORY_DEFERRED: deferred})
            next_cursor = progress["next_cursor"]
        except APIError as exc:
            counts["provider_error"] += 1
            error = {"status": exc.status_code, "code": exc.code}
            if exc.code in {"4", "17", "32", "613"} or exc.status_code == 429:
                wait = max(3600, getattr(exc, "retry_after", None) or 0)
                _checkpoint(connection, updates={RETRY_AFTER: (timezone.now() + timedelta(seconds=wait)).isoformat()}, mark_synced=False)
            break
        except RequestBudgetExhaustedError:
            counts["budget_exhausted"] += 1
            break
        except ValueError:
            counts["pagination_error"] += 1
            break
        counts["pages"] += 1
        cursor = next_cursor
        progress = None
        updates = {cursor_key: cursor} if durable and cursor else {}
        if durable and deferred:
            updates[HISTORY_DEFERRED] = deferred
        remove = [HISTORY_PROGRESS] if full_history else []
        if durable and not cursor:
            if full_history:
                updates[HISTORY_SCAN_COMPLETE] = timezone.now().isoformat()
            if not full_history or not deferred:
                updates[completed_key] = timezone.now().isoformat()
            if full_history and not deferred:
                remove.append(HISTORY_DEFERRED)
            remove.append(cursor_key)
        _checkpoint(connection, updates=updates, remove=remove)
        if not cursor:
            counts["exhausted"] += 1
            break
        seen.add(cursor)
    if full_history and deferred:
        counts["deferred_remaining"] = len(deferred)
    return {"counts": dict(counts), "complete": bool(counts["exhausted"] and durable and (not full_history or not deferred)), "error": error}


class Command(BaseCommand):
    help = "Importa conversas existentes do Instagram sem enviar mensagens ou iniciar fluxos."

    def add_arguments(self, parser):
        parser.add_argument("--workspace", required=True, type=UUID)
        parser.add_argument("--channel", required=True, type=UUID)
        parser.add_argument("--pages", type=int, default=1)
        parser.add_argument("--page-size", type=int, default=20)
        parser.add_argument("--requests", type=int, default=20)
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--full-history", action="store_true")
        mode.add_argument("--all-threads", action="store_true")
        mode.add_argument("--auto", action="store_true")
        parser.add_argument("--restart", action="store_true")

    def handle(self, *args, **options):
        try:
            if not 1 <= options["pages"] <= 200 or not 1 <= options["page_size"] <= 25 or not 1 <= options["requests"] <= 100:
                raise ValueError("Invalid page range")
            connection = ChannelConnection.objects.for_workspace(options["workspace"]).get(pk=options["channel"], platform=Platform.INSTAGRAM, status=ConnectionStatus.ACTIVE)
            cache = connection.capabilities_cache or {}
            retry_after = cache.get(RETRY_AFTER)
            if retry_after and datetime.fromisoformat(retry_after) > timezone.now():
                result = {"counts": {}, "complete": False, "deferred_until": retry_after}
            else:
                snapshot = options["all_threads"] or (options["auto"] and not cache.get("instagram_snapshot_complete_at"))
                full_history = options["full_history"] or (options["auto"] and not snapshot and not cache.get("instagram_history_complete_at"))
                pages = 1 if options["auto"] and not snapshot and not full_history else options["pages"]
                result = sync_history(connection, pages=pages, full_history=full_history, restart=options["restart"], page_size=options["page_size"], snapshot=snapshot, request_budget=options["requests"])
        except Exception:
            raise CommandError("Sincronização do histórico do Instagram não concluída.") from None
        self.stdout.write(json.dumps(result, separators=(",", ":")))
