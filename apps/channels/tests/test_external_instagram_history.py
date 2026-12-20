from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.channels.instagram_oauth import store_credentials
from apps.channels.management.commands.sync_external_instagram_history import HISTORY_CURSOR, sync_history
from apps.channels.models import ChannelConnection, ConnectionStatus
from apps.channels.providers.exceptions import APIError
from apps.common.platforms import Platform
from apps.contacts.models import Contact
from apps.messaging.models import ContactChannelIdentity, Conversation, Message, MessageDirection


@pytest.fixture
def connection(tenancy):
    from datetime import timedelta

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
        repeat = sync_history(connection, pages=1, full_history=True)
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
    with patch("apps.channels.providers.instagram.call", side_effect=[first, partial, APIError("temporarily unavailable", status_code=500), partial, {"data": []}]) as provider:
        initial = sync_history(connection, pages=2, full_history=True)
        connection.refresh_from_db()
        assert connection.capabilities_cache[HISTORY_CURSOR] == "next-thread"
        assert not initial["complete"] and initial["counts"]["provider_error"] == 1
        assert initial["counts"]["messages_created"] == 2
        resumed = sync_history(connection, pages=1, full_history=True)
    assert resumed["complete"]
    assert provider.call_args_list[3].kwargs["params"]["after"] == "next-thread"
    connection.refresh_from_db()
    assert HISTORY_CURSOR not in connection.capabilities_cache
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
