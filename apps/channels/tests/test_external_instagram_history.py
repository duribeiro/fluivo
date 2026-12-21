import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.utils import timezone

from apps.channels.instagram_oauth import store_credentials
from apps.channels.management.commands.sync_external_instagram_history import (
    HISTORY_CURSOR,
    HISTORY_DEFERRED,
    HISTORY_PROGRESS,
    HISTORY_SCAN_COMPLETE,
    RETRY_AFTER,
    SNAPSHOT_CURSOR,
    sync_history,
)
from apps.channels.models import ChannelConnection, ConnectionStatus
from apps.channels.providers.exceptions import APIError
from apps.common.platforms import Platform
from apps.contacts.models import Contact
from apps.messaging.models import ContactChannelIdentity, Conversation, Message, MessageDirection


@pytest.fixture
def connection(tenancy):
    conn = ChannelConnection.objects.create(workspace_id=tenancy.workspace.pk, platform=Platform.INSTAGRAM, external_id="100", display_name="Instagram", status=ConnectionStatus.ACTIVE)
    store_credentials(conn, token="synthetic-test-token", expires_at=timezone.now() + timedelta(days=30), user_id="100", external_router_managed=True)
    conn.save(update_fields=["credentials"])
    return conn


def message(mid, author, text, **extra):
    return {"id": mid, "from": {"id": author}, "created_time": "2026-01-01T10:00:00+0000", "message": text, **extra}


def page(messages, *, after="", message_after=""):
    def paging(cursor):
        return {"next": "https://irrelevant.invalid", "cursors": {"after": cursor}} if cursor else {}

    return {"data": [{"id": "thread_123", "participants": {"data": [{"id": "100", "username": "perfil"}, {"id": "200", "username": "visitante"}]}, "messages": {"data": messages, "paging": paging(message_after)}}], "paging": paging(after)}


@pytest.mark.django_db
def test_import_history_into_existing_identity_without_consent_or_duplicate_messages(connection):
    w = connection.workspace_id
    contact = Contact.objects.create(workspace_id=w)
    identity = ContactChannelIdentity.objects.create(contact=contact, channel_connection=connection, platform=connection.platform, platform_user_id="200", extra={"profile_name": "Ana"})
    template = {"data": [{"generic_template": {"title": "Acesse seu guia", "cta": [{"title": "Abrir guia", "type": "web_url"}]}}]}
    first = page([message("m2", "100", "", attachments=template)], message_after="m-cursor")
    older = {"data": [message("m1", "200", "Oi"), message("m3", "100", "")]}
    with patch("apps.channels.providers.instagram.call", side_effect=[first, older, first, older]) as provider:
        result = sync_history(connection, pages=1, full_history=True)
        connection.refresh_from_db()
        repeat = sync_history(connection, pages=1, full_history=True, restart=True)
    assert result["complete"] and result["counts"]["messages_created"] == 3
    assert repeat["complete"] and not repeat["counts"].get("messages_created")
    assert all(call.kwargs["method"] == "GET" for call in provider.call_args_list)
    assert provider.call_args_list[1].args[1] == "thread_123/messages"
    identity.refresh_from_db()
    assert identity.extra == {"profile_name": "Ana", "username": "visitante"}
    assert not identity.opt_in and identity.window_expires_at is None and not identity.last_inbound_at
    conversation = Conversation.objects.for_workspace(w).get(contact=contact, channel_connection=connection)
    messages = Message.objects.for_workspace(w).filter(conversation=conversation)
    assert messages.count() == 3
    assert messages.get(provider_message_id="m1").direction == MessageDirection.IN
    assert messages.get(provider_message_id="m2").body["blocks"][0]["text"] == "Acesse seu guia\n\n[Abrir guia]"
    assert messages.get(provider_message_id="m3").body["external_context"]["content_unavailable"]
    assert messages.get(provider_message_id="m1").created_at.isoformat() == "2026-01-01T10:00:00+00:00"


@pytest.mark.django_db
def test_checkpoint_only_advances_after_complete_page(connection):
    first = page([message("m1", "200", "Oi")], after="next-thread")
    partial = page([message("m2", "100", "Olá")], message_after="next-message")
    with patch("apps.channels.providers.instagram.call", side_effect=[first, partial, APIError("temporarily unavailable", status_code=500), {"data": []}]) as provider:
        initial = sync_history(connection, pages=2, full_history=True)
        connection.refresh_from_db()
        assert connection.capabilities_cache[HISTORY_CURSOR] == "next-thread"
        assert connection.capabilities_cache[HISTORY_PROGRESS]["threads"][0]["cursor"] == "next-message"
        assert not initial["complete"] and initial["counts"]["provider_error"] == 1
        assert initial["counts"]["messages_created"] == 2
        resumed = sync_history(connection, pages=1, full_history=True)
    assert resumed["complete"]
    assert provider.call_args_list[3].kwargs["params"]["after"] == "next-message"
    assert provider.call_args_list[3].args[1] == "thread_123/messages"
    connection.refresh_from_db()
    assert HISTORY_CURSOR not in connection.capabilities_cache
    assert HISTORY_PROGRESS not in connection.capabilities_cache
    assert connection.capabilities_cache.get("instagram_history_complete_at")


@pytest.mark.django_db
def test_recent_live_messages_are_deferred(connection):
    fresh = {**message("live", "100", "Oi"), "created_time": timezone.now().isoformat()}
    with patch("apps.channels.providers.instagram.call", return_value=page([fresh])):
        result = sync_history(connection, pages=1, full_history=False)
    assert result["counts"]["recent_deferred"] == 1
    assert not Message.objects.for_workspace(connection.workspace_id).filter(channel_connection=connection).exists()


@pytest.mark.django_db
def test_graph_terminal_empty_page_with_repeated_cursor_is_exhausted(connection):
    first = page([message("m1", "200", "Oi")], after="thread-cursor", message_after="message-cursor")
    terminal_message = {"data": [], "paging": {"next": "ignored", "cursors": {"after": "message-cursor"}}}
    terminal_thread = {"data": [], "paging": {"next": "ignored", "cursors": {"after": "thread-cursor"}}}
    with patch("apps.channels.providers.instagram.call", side_effect=[first, terminal_message, terminal_thread]):
        result = sync_history(connection, pages=2, full_history=True)
    assert result["complete"] and result["counts"]["messages_created"] == 1


@pytest.mark.django_db
def test_snapshot_resumes_across_threads_without_requesting_older_message_pages(connection):
    first = page([message("m1", "200", "Olá")], after="thread-cursor", message_after="ignored")
    terminal = {"data": [], "paging": {"next": "ignored", "cursors": {"after": "thread-cursor"}}}
    with patch("apps.channels.providers.instagram.call", side_effect=[first, terminal]) as provider:
        assert not sync_history(connection, pages=1, full_history=False, snapshot=True)["complete"]
        connection.refresh_from_db()
        assert connection.capabilities_cache[SNAPSHOT_CURSOR] == "thread-cursor"
        assert sync_history(connection, pages=1, full_history=False, snapshot=True)["complete"]
    assert all(call.args[1] == "100/conversations" for call in provider.call_args_list)
    assert provider.call_args_list[1].kwargs["params"]["after"] == "thread-cursor"


@pytest.mark.django_db
def test_rate_limit_resumes_after_last_committed_message_page(connection):
    first = page([message("m1", "200", "Olá")], message_after="a")
    older = {"data": [message("m2", "100", "Oi")], "paging": {"next": "ignored", "cursors": {"after": "b"}}}
    error = APIError("request limit", status_code=403, code="4")
    with patch("apps.channels.providers.instagram.call", side_effect=[first, older, error, {"data": [message("m3", "200", "Obrigada")]}]) as provider:
        initial = sync_history(connection, pages=1, full_history=True)
        assert initial["error"] == {"status": 403, "code": "4"}
        assert initial["counts"]["messages_created"] == 2
        connection.refresh_from_db()
        assert connection.capabilities_cache[HISTORY_PROGRESS]["threads"][0]["cursor"] == "b"
        assert connection.capabilities_cache[RETRY_AFTER]
        assert sync_history(connection, pages=1, full_history=True)["complete"]
    assert provider.call_args_list[-1].kwargs["params"]["after"] == "b"
    assert Message.objects.for_workspace(connection.workspace_id).filter(channel_connection=connection).count() == 3


@pytest.mark.django_db
def test_request_budget_stops_at_committed_checkpoint(connection):
    first = page([message("m1", "200", "Olá")], message_after="a")
    with patch("apps.channels.providers.instagram.call", side_effect=[first, {"data": [message("m2", "100", "Oi")]}]) as provider:
        initial = sync_history(connection, pages=10, full_history=True, request_budget=1)
        assert initial["counts"]["budget_exhausted"] == 1
        assert initial["counts"]["messages_created"] == 1
        assert provider.call_count == 1
        connection.refresh_from_db()
        assert sync_history(connection, pages=10, full_history=True, request_budget=1)["complete"]
    assert provider.call_count == 2
    assert provider.call_args_list[1].kwargs["params"]["after"] == "a"


@pytest.mark.django_db
def test_graph_server_error_retries_same_cursor_with_smaller_page_within_budget(connection):
    connection.capabilities_cache = {SNAPSHOT_CURSOR: "saved-thread"}
    connection.save(update_fields=["capabilities_cache"])
    failure = APIError("server error", status_code=500, code="1")
    first = page([message("m1", "200", "Olá")], after="next-thread")
    terminal = {"data": []}
    with patch("apps.channels.providers.instagram.call", side_effect=[failure, failure, first, terminal]) as provider:
        result = sync_history(connection, pages=2, full_history=False, snapshot=True, request_budget=4)
    params = [call.kwargs["params"] for call in provider.call_args_list]
    assert [item["limit"] for item in params] == [20, 10, 5, 5]
    assert [item["after"] for item in params] == ["saved-thread", "saved-thread", "saved-thread", "next-thread"]
    assert result["complete"] and result["counts"]["page_size_reductions"] == 2
    assert result["counts"]["provider_requests"] == 4
    assert result["counts"]["messages_created"] == 1


@pytest.mark.django_db
def test_graph_page_reduction_does_not_exceed_budget_or_advance_cursor(connection):
    connection.capabilities_cache = {SNAPSHOT_CURSOR: "saved-thread"}
    connection.save(update_fields=["capabilities_cache"])
    failure = APIError("server error", status_code=500, code="1")
    with patch("apps.channels.providers.instagram.call", side_effect=failure) as provider:
        result = sync_history(connection, pages=2, full_history=False, snapshot=True, request_budget=1)
    assert provider.call_count == 1
    assert result["counts"]["budget_exhausted"] == 1
    assert not result["complete"]
    connection.refresh_from_db()
    assert connection.capabilities_cache[SNAPSHOT_CURSOR] == "saved-thread"


@pytest.mark.django_db
def test_snapshot_preserves_unreadable_thread_and_advances_list_cursor(connection):
    failure = APIError("server error", status_code=500, code="1")
    id_only = {"data": [{"id": "blocked_thread"}], "paging": {"next": "ignored", "cursors": {"after": "next-thread"}}}
    with patch("apps.channels.providers.instagram.call", side_effect=[failure, id_only]):
        result = sync_history(connection, pages=1, full_history=False, snapshot=True, page_size=1, request_budget=2)
    assert result["counts"]["threads_deferred"] == 1 and not result["complete"]
    connection.refresh_from_db()
    assert connection.capabilities_cache[SNAPSHOT_CURSOR] == "next-thread"
    assert connection.capabilities_cache[HISTORY_DEFERRED] == {"blocked_thread": {}}
    assert not Message.objects.for_workspace(connection.workspace_id).exists()


@pytest.mark.django_db
def test_unreadable_thread_is_deferred_until_after_full_traversal(connection):
    failure = APIError("server error", status_code=500, code="1")
    id_only = {"data": [{"id": "blocked_thread"}], "paging": {"next": "ignored", "cursors": {"after": "next-thread"}}}
    terminal = page([message("m1", "200", "Olá")])
    with patch("apps.channels.providers.instagram.call", side_effect=[failure, id_only, terminal]) as provider:
        result = sync_history(connection, pages=2, full_history=True, page_size=1, request_budget=3)
    assert result["counts"]["threads_deferred"] == 1 and result["counts"]["messages_created"] == 1
    assert not result["complete"]
    assert provider.call_args_list[1].kwargs["params"]["fields"] == "id"
    connection.refresh_from_db()
    assert connection.capabilities_cache[HISTORY_DEFERRED] == {"blocked_thread": {}}
    assert connection.capabilities_cache[HISTORY_SCAN_COMPLETE]
    assert not connection.capabilities_cache.get("instagram_history_complete_at")
    with patch("apps.channels.providers.instagram.call", side_effect=failure):
        result = sync_history(connection, pages=1, full_history=True, request_budget=1)
    assert result["counts"]["deferred_remaining"] == 1 and not result["complete"]
    repaired = page([message("m2", "200", "Mensagem antiga")])["data"][0]
    repaired["id"] = "blocked_thread"
    with patch("apps.channels.providers.instagram.call", return_value=repaired) as provider:
        result = sync_history(connection, pages=1, full_history=True, request_budget=1)
    assert provider.call_args.args[1] == "blocked_thread"
    assert result["complete"] and result["counts"]["messages_created"] == 1
    connection.refresh_from_db()
    assert HISTORY_DEFERRED not in connection.capabilities_cache
    assert connection.capabilities_cache.get("instagram_history_complete_at")


@pytest.mark.django_db
def test_deferred_thread_resumes_older_messages_after_budget_exhaustion(connection):
    connection.capabilities_cache = {HISTORY_DEFERRED: {"thread_123": {}}, HISTORY_SCAN_COMPLETE: timezone.now().isoformat()}
    connection.save(update_fields=["capabilities_cache"])
    thread = page([message("m1", "200", "Olá")], message_after="old-message")["data"][0]
    with patch("apps.channels.providers.instagram.call", return_value=thread):
        result = sync_history(connection, pages=1, full_history=True, request_budget=1)
    assert result["counts"]["budget_exhausted"] == 1 and not result["complete"]
    connection.refresh_from_db()
    assert connection.capabilities_cache[HISTORY_DEFERRED]["thread_123"]["cursor"] == "old-message"
    with patch("apps.channels.providers.instagram.call", return_value={"data": [message("m2", "100", "Resposta antiga")]}) as provider:
        result = sync_history(connection, pages=1, full_history=True, request_budget=1)
    assert result["complete"] and result["counts"]["messages_created"] == 1
    assert provider.call_args.kwargs["params"]["after"] == "old-message"
    assert Message.objects.for_workspace(connection.workspace_id).count() == 2


@pytest.mark.django_db
def test_full_traversal_resolves_thread_previously_deferred_by_snapshot(connection):
    connection.capabilities_cache = {HISTORY_DEFERRED: {"thread_123": {}}}
    connection.save(update_fields=["capabilities_cache"])
    first = page([message("m1", "200", "Olá")], message_after="old-message")
    older = {"data": [message("m2", "100", "Resposta antiga")]}
    with patch("apps.channels.providers.instagram.call", side_effect=[first, older]):
        result = sync_history(connection, pages=1, full_history=True, request_budget=2)
    assert result["complete"] and result["counts"]["messages_created"] == 2
    connection.refresh_from_db()
    assert HISTORY_DEFERRED not in connection.capabilities_cache


@pytest.mark.django_db
def test_full_traversal_defers_unreadable_older_message_page_and_keeps_cursor(connection):
    first = page([message("m1", "200", "Olá")], after="next-thread", message_after="old-message")
    failure = APIError("server error", status_code=500, code="1")
    with patch("apps.channels.providers.instagram.call", side_effect=[first, *([failure] * 7), {"data": []}]):
        result = sync_history(connection, pages=2, full_history=True, request_budget=9)
    assert result["counts"]["threads_deferred"] == 1 and not result["complete"]
    assert result["counts"]["provider_requests"] == 9
    connection.refresh_from_db()
    assert connection.capabilities_cache[HISTORY_DEFERRED]["thread_123"]["cursor"] == "old-message"
    with patch("apps.channels.providers.instagram.call", return_value={"data": [message("m2", "100", "Resposta antiga")]}) as provider:
        result = sync_history(connection, pages=1, full_history=True, request_budget=1)
    assert result["complete"] and result["counts"]["messages_created"] == 1
    assert provider.call_args.kwargs["params"]["after"] == "old-message"


@pytest.mark.django_db
def test_timer_does_not_call_meta_during_cooldown(connection):
    until = (timezone.now() + timedelta(hours=1)).isoformat()
    connection.capabilities_cache = {RETRY_AFTER: until}
    connection.save(update_fields=["capabilities_cache"])
    output = StringIO()
    with patch("apps.channels.providers.instagram.call") as provider:
        call_command("sync_external_instagram_history", "--workspace", str(connection.workspace_id), "--channel", str(connection.pk), "--auto", stdout=output)
    provider.assert_not_called()
    assert json.loads(output.getvalue())["deferred_until"] == until
