"""Configure and safely dispatch an externally routed Messenger campaign."""

import json
import sys

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.channels import messenger_campaign
from apps.channels.models import ChannelConnection, MessengerCampaign
from apps.channels.providers import messenger
from apps.common.platforms import Platform


class Command(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument("action", choices=["prepare", "enable", "disable", "dispatch", "select", "selection-enable", "selection-disable", "status"])
        parser.add_argument("--workspace", required=True)
        parser.add_argument("--channel", required=True)

    def handle(self, *args, **options):
        try:
            result = self._run(options)
        except Exception:
            raise CommandError("Não foi possível executar a operação da campanha do Messenger.") from None
        self.stdout.write(json.dumps(result, separators=(",", ":")))

    def _run(self, options):
        workspace = options["workspace"]
        action = options["action"]
        channels = ChannelConnection.objects.for_workspace(workspace)
        campaigns = MessengerCampaign.objects.for_workspace(workspace)
        if action in {"dispatch", "select"}:
            payload = json.loads(sys.stdin.read(1_500_001))
            campaign = campaigns.select_related("channel_connection").get(channel_connection_id=options["channel"])
            if action == "select":
                return messenger_campaign.select_events(campaign, payload)
            return messenger_campaign.dispatch(campaign, payload)
        with transaction.atomic():
            channel = channels.select_for_update().get(pk=options["channel"], platform=Platform.MESSENGER)
            if action == "prepare":
                payload = json.loads(sys.stdin.read(65_537))
                config = messenger_campaign.validate_config(payload["config"], channel.external_id)
                secret = payload["app_secret"]
                if not isinstance(secret, str) or not 16 <= len(secret) <= 256:
                    raise ValueError("Invalid app secret")
                campaign, _ = campaigns.get_or_create(channel_connection=channel, defaults={"workspace_id": channel.workspace_id})
                if campaign.enabled:
                    raise ValueError("Disable before changing a live campaign")
                credentials = dict(channel.credentials or {})
                credentials.pop(messenger.TOKEN_KEY, None)
                credentials["facebook_app_secret"] = secret
                messenger.store_page_token(channel, messenger.page_token(channel), **credentials)
                channel.save(update_fields=["credentials", "updated_at"])
                campaign.config = config
                campaign.save(update_fields=["config", "updated_at"])
            else:
                campaign = campaigns.select_for_update().get(channel_connection=channel)
                if action in {"enable", "disable"}:
                    campaign.enabled = action == "enable"
                    campaign.save(update_fields=["enabled", "updated_at"])
                if action in {"selection-enable", "selection-disable"}:
                    campaign.native_selection = action == "selection-enable"
                    campaign.save(update_fields=["native_selection", "updated_at"])
            return {"enabled": campaign.enabled, "native_selection": campaign.native_selection, "campaigns": len(campaign.config.get("campaigns", []))}
