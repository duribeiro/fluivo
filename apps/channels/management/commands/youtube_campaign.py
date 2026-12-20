"""Migrate, activate and execute an existing YouTube keyword campaign."""

import json
import sys
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.channels.models import ChannelConnection, ConnectionStatus, YouTubeCampaign, YouTubeCampaignReply
from apps.channels.youtube_campaign_runner import run_campaign
from apps.channels.youtube_oauth import access_token, store_oauth
from apps.common.platforms import Platform
from apps.messaging.models import Message, MessageDirection


class Command(BaseCommand):
    help = "Gerencia a campanha de comentários públicos do YouTube."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("action", choices=("prepare", "enable", "disable", "run"))
        parser.add_argument("--workspace", required=True)
        parser.add_argument("--channel", required=True)
        parser.add_argument("--pages", type=int, default=20)

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            connection = ChannelConnection.objects.for_workspace(UUID(options["workspace"])).get(
                platform=Platform.YOUTUBE,
                external_id=options["channel"],
                status=ConnectionStatus.ACTIVE,
            )
            action = options["action"]
            if action == "prepare":
                result = self.prepare(connection, json.load(sys.stdin))
            elif action in ("enable", "disable"):
                result = self.set_enabled(connection, action == "enable")
            else:
                if not 1 <= options["pages"] <= 100:
                    raise ValueError("Invalid page limit")
                campaign = YouTubeCampaign.objects.for_workspace(connection.workspace_id).get(
                    channel_connection=connection
                )
                result = run_campaign(campaign, options["pages"])
        except Exception:
            raise CommandError("Operação de campanha YouTube não concluída.") from None
        self.stdout.write(json.dumps(result, separators=(",", ":")))

    @staticmethod
    @transaction.atomic
    def prepare(connection: ChannelConnection, payload: dict[str, Any]) -> dict[str, Any]:
        config = payload["config"]
        if config["canal"] != connection.external_id or not config.get("campanhas") or not config.get("palavras"):
            raise ValueError("Invalid campaign configuration")
        if not datetime.fromisoformat(config["desde"]).tzinfo or not 1 <= len(config["resposta"].strip()) <= 10000:
            raise ValueError("Invalid campaign reply or start")
        for entry in config["campanhas"]:
            if not entry.get("videoId") or not entry.get("palavra"):
                raise ValueError("Invalid video campaign")
        campaign, _ = (
            YouTubeCampaign.objects.for_workspace(connection.workspace_id)
            .select_for_update()
            .get_or_create(
                channel_connection=connection,
                defaults={"workspace_id": connection.workspace_id},
            )
        )
        if campaign.enabled:
            raise ValueError("Disable campaign before importing configuration")
        store_oauth(connection, payload["oauth"])
        campaign.config = config
        old = payload.get("state", {})
        campaign.legacy_state = {
            "dia": old.get("dia"),
            "enviadosHoje": max(0, int(old.get("enviadosHoje") or 0)),
            "enviados": dict(old.get("enviados") or {}),
        }
        campaign.save(update_fields=["config", "legacy_state", "updated_at"])
        return {"campaign": str(campaign.pk), "enabled": False, "videos": len(config["campanhas"])}

    @staticmethod
    @transaction.atomic
    def set_enabled(connection: ChannelConnection, enabled: bool) -> dict[str, Any]:
        campaign = (
            YouTubeCampaign.objects.for_workspace(connection.workspace_id)
            .select_for_update()
            .get(channel_connection=connection)
        )
        if enabled and not campaign.enabled:
            access_token(connection)
            # The legacy sender has now stopped. Its static data can be empty;
            # count visible public replies in the synced history conservatively.
            day = timezone.now().astimezone(UTC).date()
            day_start = datetime.combine(day, datetime.min.time(), UTC)
            native_replies = (
                YouTubeCampaignReply.objects.for_workspace(connection.workspace_id)
                .filter(
                    campaign=campaign,
                    attempted_at__gte=day_start,
                )
                .exclude(reply_id="")
                .values("reply_id")
            )
            visible = (
                Message.objects.for_workspace(connection.workspace_id)
                .filter(
                    channel_connection=connection,
                    direction=MessageDirection.OUT,
                    created_at__gte=day_start,
                    body__external_context__public_comment=True,
                )
                .exclude(provider_message_id__in=native_replies)
                .count()
            )
            old = campaign.legacy_state
            legacy_count = old.get("enviadosHoje", 0) if old.get("dia") == day.isoformat() else 0
            campaign.legacy_state = {**old, "dia": day.isoformat(), "enviadosHoje": max(visible, legacy_count)}
        campaign.enabled = enabled
        if enabled:
            campaign.native_owner = True
        campaign.save(update_fields=["enabled", "native_owner", "legacy_state", "updated_at"])
        return {"campaign": str(campaign.pk), "enabled": enabled}
