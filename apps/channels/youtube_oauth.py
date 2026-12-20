"""Store and renew an existing, authorized YouTube OAuth connection."""

from datetime import timedelta
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.channels.models import ChannelConnection, ConnectionStatus
from apps.channels.providers import youtube
from apps.channels.providers.base import request_json
from apps.common.platforms import Platform


def renew(connection: ChannelConnection, credential: dict[str, Any]) -> dict[str, Any]:
    """Refresh directly with Google and confirm the connected channel identity."""
    required = ("client_id", "client_secret", "refresh_token")
    if any(not isinstance(credential.get(key), str) or not credential[key] for key in required):
        raise ValueError("Incomplete YouTube OAuth credential")
    result = request_json(
        "POST",
        "https://oauth2.googleapis.com/token",
        data={**{key: credential[key] for key in required}, "grant_type": "refresh_token"},
        timeout=30,
    )
    token = result.get("access_token")
    expires_in = result.get("expires_in")
    if not isinstance(token, str) or not token or not isinstance(expires_in, int) or expires_in <= 0:
        raise ValueError("Invalid OAuth refresh response")
    profile = youtube.read(token, "channels", {"part": "id", "mine": "true"})
    if not any(item.get("id") == connection.external_id for item in profile.get("items", [])):
        raise ValueError("YouTube credential does not match this connection")
    return {
        **{key: credential[key] for key in required},
        "refresh_token": result.get("refresh_token") or credential["refresh_token"],
        "access_token": token,
        "expires_at": (timezone.now() + timedelta(seconds=expires_in)).isoformat(),
    }


@transaction.atomic
def store_oauth(connection: ChannelConnection, credential: dict[str, Any]) -> None:
    connection = (
        ChannelConnection.objects.for_workspace(connection.workspace_id).select_for_update().get(pk=connection.pk)
    )
    if connection.platform != Platform.YOUTUBE or connection.status != ConnectionStatus.ACTIVE:
        raise ValueError("Invalid YouTube connection")
    connection.credentials = {**connection.credentials, "youtube_oauth": renew(connection, credential)}
    connection.save(update_fields=["credentials", "updated_at"])


@transaction.atomic
def access_token(connection: ChannelConnection) -> str:
    from datetime import datetime

    connection = (
        ChannelConnection.objects.for_workspace(connection.workspace_id).select_for_update().get(pk=connection.pk)
    )
    if connection.platform != Platform.YOUTUBE or connection.status != ConnectionStatus.ACTIVE:
        raise ValueError("Invalid YouTube connection")
    credential = connection.credentials.get("youtube_oauth") or {}
    expires = credential.get("expires_at")
    if (
        expires
        and credential.get("access_token")
        and datetime.fromisoformat(expires) > timezone.now() + timedelta(minutes=2)
    ):
        return credential["access_token"]
    refreshed = renew(connection, credential)
    connection.credentials = {**connection.credentials, "youtube_oauth": refreshed}
    connection.save(update_fields=["credentials", "updated_at"])
    return refreshed["access_token"]
