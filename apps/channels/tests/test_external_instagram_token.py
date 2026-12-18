"""An external router owns refresh; the app stores only its scoped credential."""

import io
import json
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from apps.channels.instagram_oauth import (
    access_token,
    external_token_managed,
    refresh_expiring_tokens,
    token_expires_at,
)
from apps.channels.models import ChannelConnection, ConnectionStatus

pytestmark = pytest.mark.django_db


def test_sync_requires_dedicated_scope_and_does_not_print_credential(
    instagram_connection: ChannelConnection, settings: Any, caplog: Any
) -> None:
    payload = {
        "workspace_id": str(instagram_connection.workspace_id),
        "connection_id": str(instagram_connection.pk),
        "account_id": instagram_connection.external_id,
        "token": "synthetic_token_for_authorized_router_0123456789",
        "expires_at_ms": int((timezone.now() + timedelta(days=60)).timestamp() * 1000),
    }

    def invoke(data):
        output = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(data))):
            call_command("sync_external_instagram_token", stdout=output)
        return output.getvalue()

    with pytest.raises(CommandError):
        invoke(payload)
    settings.EXTERNAL_HANDOFF_CONNECTION_IDS = frozenset({str(instagram_connection.pk)})
    assert json.loads(invoke(payload)) == {"state": "updated"}
    assert json.loads(invoke(payload)) == {"state": "unchanged"}
    instagram_connection.refresh_from_db()
    assert access_token(instagram_connection) == payload["token"]
    assert token_expires_at(instagram_connection) is not None
    assert external_token_managed(instagram_connection)
    assert payload["token"] not in caplog.text
    with pytest.raises(CommandError):
        invoke({**payload, "account_id": "unrelated"})
    with pytest.raises(CommandError):
        invoke({**payload, "expires_at_ms": payload["expires_at_ms"] - 5000})
    with pytest.raises(CommandError):
        invoke({**payload, "token": "different_synthetic_router_token_9876543210"})
    settings.EXTERNAL_HANDOFF_CONNECTION_IDS = frozenset()
    with patch("apps.channels.instagram_oauth._refresh_one") as native_refresh:
        assert refresh_expiring_tokens(margin=timedelta(days=100)) == 0
        native_refresh.assert_not_called()
    settings.EXTERNAL_HANDOFF_CONNECTION_IDS = frozenset({str(instagram_connection.pk)})
    instagram_connection.status = ConnectionStatus.DISABLED
    instagram_connection.save(update_fields=["status", "updated_at"])
    with pytest.raises(CommandError):
        invoke(payload)
