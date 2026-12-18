"""Instagram read and reaction deliveries are activity evidence, never replies."""

import json
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from django.test import Client
from django.utils import timezone

from apps.channels.events import EventType
from apps.channels.models import ChannelConnection, WebhookEventLog, WebhookEventStatus
from apps.channels.providers.instagram import InstagramAdapter
from apps.channels.providers.meta_common import SIGNATURE_HEADER
from apps.channels.tests.instagram_support import IG_ACCOUNT_ID, IG_USER_ID, fake_graph, request_for, sign
from apps.contacts.services import create_contact
from apps.messaging import services
from apps.messaging.models import ContactChannelIdentity, Message, MessageDirection, MessageSource, MessageStatus
from tests.support import Tenancy

MID = "synthetic-message-id"
TIMESTAMP = 1755950000123
WEBHOOK_URL = "/webhooks/instagram/"


def item_for(kind: str) -> dict[str, Any]:
    item = {"sender": {"id": IG_USER_ID}, "recipient": {"id": IG_ACCOUNT_ID}, "timestamp": TIMESTAMP}
    if kind == "read":
        item["read"] = {"mid": MID}
    else:
        item["reaction"] = {"mid": MID, "action": "react", "reaction": "love", "emoji": "\u2764\ufe0f"}
    return item


def delivery(item: dict[str, Any], *, wrapper: bool = False) -> dict[str, Any]:
    entry: dict[str, Any] = {"id": IG_ACCOUNT_ID, "time": TIMESTAMP // 1000}
    if wrapper:
        field = "messaging_seen" if "read" in item else "message_reactions"
        entry["changes"] = [{"field": field, "value": item}]
    else:
        entry["messaging"] = [item]
    return {"object": "instagram", "entry": [entry]}


@pytest.fixture
def real_pipeline() -> Iterator[None]:
    from apps.flows.triggers.pipeline import register_routing
    from apps.messaging.ingest import register_processors

    register_processors()
    register_routing()
    yield


def post(client: Client, payload: dict[str, Any]) -> Any:
    body = json.dumps(payload).encode()
    return client.post(WEBHOOK_URL, data=body, content_type="application/json", headers={SIGNATURE_HEADER: sign(body)})


@pytest.mark.django_db
class TestReceiptParsing:
    @pytest.mark.parametrize("kind", ["read", "reaction"])
    def test_wrappers_have_the_same_event_id(self, instagram_connection: ChannelConnection, kind: str) -> None:
        item = item_for(kind)
        adapter = InstagramAdapter()
        (direct,) = adapter.parse_events(request_for(delivery(item)), instagram_connection)
        (wrapped,) = adapter.parse_events(request_for(delivery(item, wrapper=True)), instagram_connection)

        assert direct.provider_event_id == wrapped.provider_event_id
        assert direct.platform_user_id == wrapped.platform_user_id == IG_USER_ID
        assert direct.timestamp == wrapped.timestamp
        assert direct.raw == wrapped.raw == item
        assert direct.payload == wrapped.payload
        assert direct.payload.extra["provider_message_id"] == MID
        if kind == "read":
            assert direct.type == EventType.DELIVERY_STATUS
            assert direct.payload.extra["status"] == "read"
        else:
            assert direct.type == EventType.MESSAGE_REACTION
            assert direct.payload.extra["action"] == "react"
            assert direct.payload.extra["reaction"] == "love"
            assert direct.payload.extra["emoji"] == "\u2764\ufe0f"

    def test_distinct_reaction_actions_and_times_have_distinct_ids(
        self, instagram_connection: ChannelConnection
    ) -> None:
        adapter = InstagramAdapter()
        reacted = item_for("reaction")
        removed = item_for("reaction")
        removed["reaction"] = {"mid": MID, "action": "unreact"}
        again = item_for("reaction")
        again["timestamp"] += 1
        event_ids = {
            adapter.parse_events(request_for(delivery(item)), instagram_connection)[0].provider_event_id
            for item in (reacted, removed, again)
        }
        assert len(event_ids) == 3

    def test_repeated_reads_of_the_same_message_have_one_id(self, instagram_connection: ChannelConnection) -> None:
        adapter = InstagramAdapter()
        first = item_for("read")
        later = item_for("read")
        later["timestamp"] += 1
        one = adapter.parse_events(request_for(delivery(first)), instagram_connection)[0]
        two = adapter.parse_events(request_for(delivery(later, wrapper=True)), instagram_connection)[0]
        assert one.provider_event_id == two.provider_event_id

    @pytest.mark.parametrize("kind", ["read", "reaction"])
    @pytest.mark.parametrize(
        "invalid", ["self", "self_flag", "echo", "wrong_recipient", "no_mid", "no_time", "bad_time", "non_object"]
    )
    def test_unusable_events_are_ignored(
        self, instagram_connection: ChannelConnection, kind: str, invalid: str
    ) -> None:
        item = item_for(kind)
        if invalid == "self":
            item["sender"]["id"] = IG_ACCOUNT_ID
        elif invalid == "self_flag":
            item["is_self"] = True
        elif invalid == "echo":
            item["message"] = {"is_echo": True}
        elif invalid == "wrong_recipient":
            item["recipient"]["id"] = "another-account"
        elif invalid == "no_mid":
            item[kind]["mid"] = None
        elif invalid == "no_time":
            del item["timestamp"]
        elif invalid == "bad_time":
            item["timestamp"] = 10**100
        else:
            item[kind] = ["not an object"]
        adapter = InstagramAdapter()
        assert adapter.parse_events(request_for(delivery(item)), instagram_connection) == []
        assert adapter.parse_events(request_for(delivery(item, wrapper=True)), instagram_connection) == []


@pytest.mark.django_db
@pytest.mark.usefixtures("instagram_app", "real_pipeline")
class TestReceiptPersistence:
    def test_unknown_contact_activity_is_logged_once_without_opening_an_identity(
        self, client: Client, tenancy: Tenancy, instagram_connection: ChannelConnection
    ) -> None:
        with fake_graph() as graph:
            for kind in ("read", "reaction"):
                item = item_for(kind)
                assert post(client, delivery(item)).status_code == 200
                assert post(client, delivery(item, wrapper=True)).status_code == 200
            assert graph.calls == []

        rows = WebhookEventLog.objects.filter(connection=instagram_connection)
        assert rows.count() == 2
        assert set(rows.values_list("status", flat=True)) == {WebhookEventStatus.PROCESSED}
        assert not ContactChannelIdentity.objects.for_workspace(tenancy.workspace).exists()
        assert not Message.objects.for_workspace(tenancy.workspace).exists()

    def test_read_advances_outbound_status_without_extending_expired_window(
        self, client: Client, tenancy: Tenancy, instagram_connection: ChannelConnection
    ) -> None:
        contact = create_contact(workspace=tenancy.workspace, first_name="Ada")
        services.upsert_contact_identity(
            contact,
            instagram_connection.platform,
            IG_USER_ID,
            source="manual",
            opt_in=True,
            connection=instagram_connection,
        )
        identity = ContactChannelIdentity.objects.for_workspace(tenancy.workspace).get()
        identity.window_expires_at = timezone.now() - timedelta(hours=1)
        identity.last_inbound_at = timezone.now() - timedelta(hours=25)
        identity.save(update_fields=["window_expires_at", "last_inbound_at", "updated_at"])
        expiration, last_inbound = identity.window_expires_at, identity.last_inbound_at
        conversation = services.open_conversation(
            workspace=tenancy.workspace, contact=contact, connection=instagram_connection
        )
        sent = Message.objects.create(
            conversation=conversation,
            direction=MessageDirection.OUT,
            source=MessageSource.AGENT,
            status=MessageStatus.SENT,
            provider_message_id=MID,
            body={"blocks": [{"type": "text", "text": "Synthetic example"}]},
        )

        with fake_graph() as graph:
            assert post(client, delivery(item_for("read"), wrapper=True)).status_code == 200
            assert post(client, delivery(item_for("reaction"))).status_code == 200
            assert graph.calls == []

        sent.refresh_from_db()
        identity.refresh_from_db()
        assert sent.status == MessageStatus.READ
        assert identity.window_expires_at == expiration
        assert identity.last_inbound_at == last_inbound
        assert Message.objects.for_workspace(tenancy.workspace).count() == 1


def test_passive_events_are_not_routable() -> None:
    from apps.flows.triggers.pipeline import ROUTABLE_EVENTS

    assert EventType.DELIVERY_STATUS not in ROUTABLE_EVENTS
    assert EventType.MESSAGE_REACTION not in ROUTABLE_EVENTS
