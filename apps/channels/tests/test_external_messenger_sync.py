from unittest.mock import patch

import pytest

from apps.channels.management.commands.sync_external_messenger import Command
from apps.channels.models import ChannelConnection
from apps.messaging.models import ContactChannelIdentity, Conversation, Message, MessageDirection


@pytest.mark.django_db
def test_sync_preserves_provider_ids_timestamps_and_does_not_grant_consent(tenancy):
    profile = {"id": "100", "name": "Página"}
    snapshot = {
        "data": [
            {
                "participants": {"data": [{"id": "100", "name": "Página"}, {"id": "200", "name": "Maria Teste"}]},
                "messages": {
                    "data": [
                        {
                            "id": "m1",
                            "from": {"id": "200"},
                            "created_time": "2026-01-01T10:00:00+0000",
                            "message": "Oi",
                        },
                        {
                            "id": "m2",
                            "from": {"id": "100"},
                            "created_time": "2026-01-01T10:01:00+0000",
                            "message": "Olá",
                        },
                    ]
                },
            }
        ],
    }
    workspace = tenancy.workspace.pk
    with patch(
        "apps.channels.providers.messenger.graph_call", side_effect=[profile, snapshot, profile, snapshot]
    ) as api:
        first = Command._sync(workspace, "100", "synthetic-token", 1)
        second = Command._sync(workspace, "100", "synthetic-token", 1)
    assert first["counts"]["messages_created"] == 2
    assert not second["counts"].get("messages_created")
    assert all(call.args[1] == "GET" for call in api.call_args_list)
    connection = ChannelConnection.objects.for_workspace(workspace).get(external_id="100")
    identity = ContactChannelIdentity.objects.for_workspace(workspace).get(channel_connection=connection)
    assert identity.contact.display_name == "Maria Teste"
    assert not identity.opt_in and identity.window_expires_at is None
    conversation = Conversation.objects.for_workspace(workspace).get(channel_connection=connection)
    assert conversation.last_message_at.isoformat() == "2026-01-01T10:01:00+00:00"
    messages = Message.objects.for_workspace(workspace).filter(conversation=conversation).order_by("created_at")
    assert list(messages.values_list("direction", "provider_message_id")) == [
        (MessageDirection.IN, "m1"),
        (MessageDirection.OUT, "m2"),
    ]
