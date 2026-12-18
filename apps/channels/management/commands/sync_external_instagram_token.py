"""Synchronize the token owned by an external campaign router, without refresh."""

import json
import re
import sys
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.channels.instagram_oauth import access_token, external_token_managed, store_credentials, token_expires_at
from apps.channels.models import ChannelConnection, ConnectionStatus
from apps.common.platforms import Platform
from apps.flows.external_campaign_handoff import unique_json_fields
from apps.flows.external_handoff_policy import is_external_handoff_connection


class Command(BaseCommand):
    help = "Sincroniza as credenciais de Instagram de uma conexão dedicada a um roteador externo."

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            raw = sys.stdin.read(8193)
            if len(raw) > 8192:
                raise ValueError("Input too large.")
            payload = json.loads(raw, object_pairs_hook=unique_json_fields)
            result = self._sync(payload)
        except Exception:  # noqa: BLE001 - the input contains a credential; never emit parser or DB details.
            raise CommandError(
                "Sincronização recusada. Confira a conexão dedicada e a validade da credencial."
            ) from None
        self.stdout.write(json.dumps({"state": result}, separators=(",", ":")))

    @staticmethod
    @transaction.atomic
    def _sync(payload: Any) -> str:
        if not isinstance(payload, dict) or set(payload) != {
            "workspace_id",
            "connection_id",
            "account_id",
            "token",
            "expires_at_ms",
        }:
            raise ValueError("Invalid credential synchronization payload.")
        workspace = UUID(payload["workspace_id"])
        connection_id = UUID(payload["connection_id"])
        token = payload["token"]
        expires_ms = payload["expires_at_ms"]
        if (
            not isinstance(token, str)
            or re.fullmatch(r"[A-Za-z0-9_-]{20,2048}", token) is None
            or type(expires_ms) is not int
            or not isinstance(payload["account_id"], str)
        ):
            raise ValueError("Invalid credential.")
        expires = datetime.fromtimestamp(expires_ms / 1000, UTC)
        now = timezone.now()
        if not now < expires <= now + timedelta(days=120):
            raise ValueError("Invalid credential expiry.")
        connection = (
            ChannelConnection.objects.for_workspace(workspace)
            .select_for_update()
            .filter(pk=connection_id, platform=Platform.INSTAGRAM, external_id=payload["account_id"])
            .first()
        )
        if (
            connection is None
            or not is_external_handoff_connection(connection)
            or connection.status not in (ConnectionStatus.ACTIVE, ConnectionStatus.NEEDS_REAUTH)
        ):
            raise ValueError("Connection unavailable.")
        current_expiry = token_expires_at(connection)
        current_token = access_token(connection)
        if current_expiry is not None and expires < current_expiry:
            raise ValueError("Credential source is stale.")
        if current_expiry == expires:
            if current_token and current_token != token:
                raise ValueError("Conflicting credential generation.")
            if current_token == token and external_token_managed(connection):
                return "unchanged"
        store_credentials(
            connection, token=token, expires_at=expires, user_id=connection.external_id, external_router_managed=True
        )
        connection.status = ConnectionStatus.ACTIVE
        connection.save(update_fields=["credentials", "status", "updated_at"])
        return "updated"
