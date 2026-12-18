"""The Instagram follower node checks this recipient in this account only."""

from datetime import timedelta

import httpx
import pytest
from django.utils import timezone

from apps.channels import instagram_oauth
from apps.channels.events import EventPayload, EventType, NormalizedEvent
from apps.channels.models import ConnectionStatus
from apps.channels.providers import instagram
from apps.channels.tests.instagram_support import ACCESS_TOKEN, IG_ACCOUNT_ID, IG_USER_ID
from apps.flows.engine import start_flow, synchronous_safe
from apps.flows.models import ExecutionStatus, StartedBy
from apps.flows.tests.support import connection_for, contact_for, edge, graph, node, published_flow
from apps.messaging.ingest import apply_opt_out, persist_events
from apps.messaging.models import ContactChannelIdentity, Message, MessageDirection


@pytest.fixture
def instagram_connection(tenancy):
    connection = connection_for(tenancy.workspace, platform="instagram", external_id=IG_ACCOUNT_ID)
    instagram_oauth.store_credentials(
        connection, token=ACCESS_TOKEN, expires_at=timezone.now() + timedelta(days=59), user_id=IG_ACCOUNT_ID
    )
    connection.save()
    return connection


@pytest.fixture
def branching_flow(tenancy):
    branches = {"cond:true": "yes", "cond:false": "no", "error": "unknown"}
    nodes = [node("follow", "instagram_follow")]
    for target in branches.values():
        nodes.append(node(target, "action", {"actions": [{"verb": "add_tag", "tag": target}]}))
    edges = [edge("follow", handle, target) for handle, target in branches.items()]
    return published_flow(tenancy.workspace, graph(nodes, edges))


def identity_for(contact, connection, recipient_id=IG_USER_ID, *, event_type=EventType.MESSAGE):
    identity = ContactChannelIdentity.objects.create(
        contact=contact,
        channel_connection=connection,
        platform=connection.platform,
        platform_user_id=recipient_id,
    )
    if event_type is not None:
        payload = EventPayload(
            text="Synthetic consent evidence",
            button_id="continue" if event_type == EventType.POSTBACK else "",
            extra={"private_reply_claimed": True} if event_type == EventType.COMMENT else {},
        )
        persist_events(
            connection,
            [
                NormalizedEvent(
                    type=event_type,
                    connection=connection,
                    platform_user_id=recipient_id,
                    provider_event_id=f"synthetic-consent-{event_type}-{recipient_id}",
                    timestamp=timezone.now(),
                    payload=payload,
                )
            ],
        )
        identity.refresh_from_db()
    return identity


def test_the_lookup_is_not_inline_safe():
    assert synchronous_safe("instagram_follow") is False


@pytest.mark.django_db
def test_claimed_comment_followed_by_message_enables_profile_check(
    monkeypatch, tenancy, instagram_connection, branching_flow
):
    contact = contact_for(tenancy.workspace)
    identity = identity_for(contact, instagram_connection, event_type=EventType.COMMENT)
    assert identity.opt_in_source == "comment"
    assert not Message.objects.for_workspace(tenancy.workspace).exists()

    persist_events(
        instagram_connection,
        [
            NormalizedEvent(
                type=EventType.POSTBACK,
                connection=instagram_connection,
                platform_user_id=identity.platform_user_id,
                provider_event_id="synthetic-followup-click",
                timestamp=timezone.now(),
                payload=EventPayload(button_id="continue"),
            )
        ],
    )
    identity.refresh_from_db()
    assert identity.opt_in_source == "comment"

    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"is_user_follow_business": True})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(instagram, "_client", lambda: client)
        execution = start_flow(contact, branching_flow, started_by=StartedBy.API, connection=instagram_connection)

    assert execution.current_node_id == "yes"
    assert len(calls) == 1
    assert Message.objects.for_workspace(tenancy.workspace).count() == 1
    assert not Message.objects.for_workspace(tenancy.workspace).filter(direction=MessageDirection.OUT).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("event_type", [EventType.MESSAGE, EventType.POSTBACK, EventType.STORY_REPLY])
@pytest.mark.parametrize(
    "body,status,branch",
    [
        ({"is_user_follow_business": True}, 200, "yes"),
        ({"is_user_follow_business": False}, 200, "no"),
        ({"is_user_follow_business": "true"}, 200, "unknown"),
        ({"is_user_follow_business": 1}, 200, "unknown"),
        ({}, 200, "unknown"),
        ({"is_user_follow_business": True, "id": "999"}, 200, "unknown"),
        ({"is_user_follow_business": True, "error": {}}, 200, "unknown"),
        ({"error": {"code": 190}}, 403, "unknown"),
        ({"error": {"code": 10}}, 400, "unknown"),
        ({"error": {"code": 4}}, 429, "unknown"),
        (None, 200, "unknown"),
        (None, 0, "unknown"),
    ],
)
def test_graph_result_routes_without_sending_or_extending_window(
    monkeypatch, tenancy, instagram_connection, branching_flow, body, status, branch, event_type
):
    contact = contact_for(tenancy.workspace)
    identity = identity_for(contact, instagram_connection, event_type=event_type)
    identity.window_expires_at = timezone.now() - timedelta(hours=1)
    identity.last_inbound_at = timezone.now() - timedelta(hours=25)
    identity.save(update_fields=["window_expires_at", "last_inbound_at"])
    identity.refresh_from_db()
    window_before = identity.window_expires_at
    inbound_before = identity.last_inbound_at
    before = Message.objects.for_workspace(tenancy.workspace).count()
    assert before == 1
    calls = []

    def respond(request):
        calls.append(request)
        if status == 0:
            raise httpx.ReadTimeout("simulated transport timeout", request=request)
        return httpx.Response(status, json=body)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(instagram, "_client", lambda: client)
        execution = start_flow(contact, branching_flow, started_by=StartedBy.API, connection=instagram_connection)

    assert execution.status == ExecutionStatus.COMPLETED
    assert execution.current_node_id == branch
    assert len(calls) == 1
    request = calls[0]
    assert request.method == "GET"
    assert request.url.host == "graph.instagram.com"
    assert request.url.path == f"/{instagram.API_VERSION}/{IG_USER_ID}"
    assert dict(request.url.params) == {"fields": "is_user_follow_business"}
    assert request.headers["Authorization"] == f"Bearer {ACCESS_TOKEN}"
    identity.refresh_from_db()
    assert identity.window_expires_at == window_before
    assert identity.last_inbound_at == inbound_before
    assert Message.objects.for_workspace(tenancy.workspace).count() == before
    assert not Message.objects.for_workspace(tenancy.workspace).filter(direction=MessageDirection.OUT).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "no_connection",
        "wrong_account",
        "multiple",
        "wrong_channel",
        "disabled",
        "no_token",
        "unsafe_id",
        "no_inbound",
        "timestamp_only",
        "comment_only",
        "referral_only",
        "mention_only",
        "opt_out",
    ],
)
def test_unusable_recipient_or_account_never_calls_graph(
    monkeypatch, tenancy, instagram_connection, branching_flow, case
):
    contact = contact_for(tenancy.workspace)
    connection = instagram_connection
    if case == "no_connection":
        identity_for(contact, connection)
        connection = None
    elif case == "wrong_account":
        other = connection_for(tenancy.workspace, platform="instagram", external_id="17841400000000002")
        identity_for(contact, other)
    elif case == "multiple":
        identity_for(contact, connection)
        identity_for(contact, connection, "123456789")
    elif case == "wrong_channel":
        connection = connection_for(tenancy.workspace, platform="telegram")
        identity_for(contact, connection)
    elif case == "disabled":
        identity_for(contact, connection)
        connection.status = ConnectionStatus.DISABLED
        connection.save(update_fields=["status"])
    elif case == "no_token":
        identity_for(contact, connection)
        instagram_oauth.store_credentials(connection, token="", expires_at=timezone.now())
        connection.save()
    elif case == "unsafe_id":
        identity_for(contact, connection, "me/messages?access_token=x")
    elif case == "no_inbound":
        identity_for(contact, connection, event_type=None)
    elif case == "timestamp_only":
        identity = identity_for(contact, connection, event_type=None)
        identity.last_inbound_at = timezone.now()
        identity.save(update_fields=["last_inbound_at"])
    elif case == "comment_only":
        identity = identity_for(contact, connection, event_type=EventType.COMMENT)
        assert identity.last_inbound_at is not None
        assert identity.opt_in is True
    elif case == "referral_only":
        identity = identity_for(contact, connection, event_type=EventType.REFERRAL)
        assert identity.last_inbound_at is not None
    elif case == "mention_only":
        identity = identity_for(contact, connection, event_type=EventType.STORY_MENTION)
        assert identity.last_inbound_at is not None
    elif case == "opt_out":
        identity = identity_for(contact, connection)
        apply_opt_out(identity)

    before = Message.objects.for_workspace(tenancy.workspace).count()

    def reject_request(request):
        pytest.fail(f"Graph called for unusable identity: {request.url.path}")

    with httpx.Client(transport=httpx.MockTransport(reject_request)) as client:
        monkeypatch.setattr(instagram, "_client", lambda: client)
        execution = start_flow(contact, branching_flow, started_by=StartedBy.API, connection=connection)

    assert execution.status == ExecutionStatus.COMPLETED
    assert execution.current_node_id == "unknown"
    assert Message.objects.for_workspace(tenancy.workspace).count() == before
    assert not Message.objects.for_workspace(tenancy.workspace).filter(direction=MessageDirection.OUT).exists()
