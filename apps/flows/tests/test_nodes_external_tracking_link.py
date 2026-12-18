"""The local bridge receives only authenticated execution and identity context."""

import json
from datetime import timedelta

import pytest
from django.utils import timezone

from apps.channels.models import ConnectionStatus
from apps.contacts.models import CustomField, CustomFieldType
from apps.flows.engine import start_flow, synchronous_safe
from apps.flows.engine.nodes import external_tracking_link as tracking
from apps.flows.models import ExecutionStatus, StartedBy
from apps.flows.tests.support import connection_for, contact_for, edge, graph, node, published_flow
from apps.messaging.models import ContactChannelIdentity, Conversation, Message, MessageDirection, OptInSource

PREFIX = "https://tracking.example.test/redirect/"
URL = PREFIX + "sample-token"
ACCOUNT = "17841400000000001"
RECIPIENT = "1234567890"


@pytest.fixture
def bridge_path(settings, tmp_path):
    settings.EXTERNAL_CAMPAIGN_TRACKING_SOCKET = str(tmp_path / "bridge.sock")
    settings.EXTERNAL_TRACKED_URL_PREFIXES = [PREFIX]
    return settings.EXTERNAL_CAMPAIGN_TRACKING_SOCKET


@pytest.fixture
def instagram_connection(tenancy):
    return connection_for(tenancy.workspace, platform="instagram", external_id=ACCOUNT)


@pytest.fixture
def branching_flow(tenancy):
    nodes = [node("register", "external_tracking_link")]
    for target in ("done", "failed"):
        nodes.append(node(target, "action", {"actions": [{"verb": "add_tag", "tag": target}]}))
    return published_flow(
        tenancy.workspace,
        graph(nodes, [edge("register", "default", "done"), edge("register", "error", "failed")]),
    )


def identity_for(contact, connection, recipient=RECIPIENT, *, dm=True):
    now = timezone.now()
    identity = ContactChannelIdentity.objects.create(
        contact=contact,
        channel_connection=connection,
        platform=connection.platform,
        platform_user_id=recipient,
        opt_in=True,
        opt_in_at=now - timedelta(days=2),
        opt_in_source=OptInSource.MESSAGE_IN if dm else OptInSource.COMMENT,
        last_inbound_at=now - timedelta(days=2),
        window_expires_at=now - timedelta(days=1),
    )
    if dm:
        conversation, _ = Conversation.objects.for_workspace(contact.workspace_id).get_or_create(
            contact=contact, channel_connection=connection
        )
        Message.objects.create(conversation=conversation, direction=MessageDirection.IN)
    return identity


@pytest.mark.django_db
def test_registration_receives_only_scoped_ids_and_does_not_open_window(
    monkeypatch, tenancy, instagram_connection, branching_flow, bridge_path
):
    contact = contact_for(tenancy.workspace)
    identity = identity_for(contact, instagram_connection)
    prior_window = identity.window_expires_at
    prior_inbound = identity.last_inbound_at
    calls = []

    def register(path, payload):
        calls.append((path, payload))
        return URL

    monkeypatch.setattr(tracking, "_register_link", register)
    execution = start_flow(
        contact,
        branching_flow,
        started_by=StartedBy.API,
        connection=instagram_connection,
        variables={"FLUIVO_TRACKED_URL": "obsolete", "unrelated": "keep"},
    )
    assert execution.status == ExecutionStatus.COMPLETED
    assert execution.current_node_id == "done"
    assert execution.variables == {"fluivo_tracked_url": URL, "FLUIVO_TRACKED_URL": URL, "unrelated": "keep"}
    assert calls == [
        (
            bridge_path,
            {
                "workspace_id": str(tenancy.workspace.pk),
                "flow_id": str(branching_flow.pk),
                "flow_version_id": str(execution.flow_version_id),
                "execution_id": str(execution.pk),
                "connection_id": str(instagram_connection.pk),
                "node_id": "register",
                "account_id": ACCOUNT,
                "recipient_id": RECIPIENT,
            },
        )
    ]
    identity.refresh_from_db()
    assert identity.window_expires_at == prior_window
    assert identity.last_inbound_at == prior_inbound
    assert Message.objects.for_workspace(tenancy.workspace).count() == 1
    assert not Message.objects.for_workspace(tenancy.workspace).filter(direction=MessageDirection.OUT).exists()
    assert synchronous_safe("external_tracking_link") is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    "case",
    [
        "preview",
        "missing",
        "multiple",
        "wrong_connection",
        "disabled",
        "opted_out",
        "unconsented",
        "unsafe_id",
        "same_id",
        "no_inbound",
        "no_socket",
        "wrong_platform",
        "no_connection",
        "timeout",
        "comment_only",
        "other_account_dm",
        "shadowed_custom_field",
    ],
)
def test_failure_clears_link_and_uses_error_handle(
    monkeypatch, settings, tenancy, instagram_connection, branching_flow, bridge_path, case
):
    contact = contact_for(tenancy.workspace)
    connection = instagram_connection
    if case == "wrong_connection":
        identity_for(contact, connection_for(tenancy.workspace, platform="instagram", external_id="222222"))
    elif case == "wrong_platform":
        connection = connection_for(tenancy.workspace, platform="telegram")
        identity_for(contact, connection)
    elif case == "no_connection":
        identity_for(contact, connection)
        connection = None
    elif case != "missing":
        recipient = {"unsafe_id": "../messages", "same_id": ACCOUNT}.get(case, RECIPIENT)
        identity = identity_for(contact, connection, recipient, dm=case not in {"comment_only", "other_account_dm"})
        if case == "multiple":
            identity_for(contact, connection, "222222")
        elif case == "disabled":
            connection.status = ConnectionStatus.DISABLED
            connection.save(update_fields=["status"])
        elif case == "opted_out":
            identity.opted_out_at = timezone.now()
            identity.save(update_fields=["opted_out_at"])
        elif case == "unconsented":
            identity.opt_in = False
            identity.save(update_fields=["opt_in"])
        elif case == "no_inbound":
            identity.last_inbound_at = None
            identity.save(update_fields=["last_inbound_at"])
        elif case == "other_account_dm":
            other = connection_for(tenancy.workspace, platform="instagram", external_id="222222")
            identity_for(contact, other)
        elif case == "shadowed_custom_field":
            CustomField.objects.create(
                workspace=tenancy.workspace, name="fluivo_tracked_url", type=CustomFieldType.TEXT
            )
    if case == "no_socket":
        settings.EXTERNAL_CAMPAIGN_TRACKING_SOCKET = ""

    def reject_registration(path, payload):
        assert case == "timeout", "The bridge was contacted for an unverified recipient."
        raise TimeoutError

    monkeypatch.setattr(tracking, "_register_link", reject_registration)
    execution = start_flow(
        contact,
        branching_flow,
        started_by=StartedBy.API,
        connection=connection,
        preview=case == "preview",
        variables={"FLUIVO_TRACKED_URL": "obsolete", "fluivo_tracked_url": "old"},
    )
    assert execution.status == ExecutionStatus.COMPLETED
    assert execution.current_node_id == "failed"
    assert execution.variables == {"fluivo_tracked_url": "", "FLUIVO_TRACKED_URL": ""}
    assert not Message.objects.for_workspace(tenancy.workspace).filter(direction=MessageDirection.OUT).exists()


class FakeSocket:
    def __init__(self, response):
        self.response = response
        self.timeouts = []
        self.path = None
        self.request = b""

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def settimeout(self, timeout):
        self.timeouts.append(timeout)

    def connect(self, path):
        self.path = path

    def sendall(self, request):
        self.request = request

    def recv(self, count):
        # Exercise reassembly even when headers are split across reads.
        count = min(count, 11)
        result, self.response = self.response[:count], self.response[count:]
        return result


def wire_response(body, status=b"200 OK", additional_headers=b""):
    return (
        b"HTTP/1.1 "
        + status
        + b"\r\nContent-Type: application/json\r\nContent-Length: "
        + str(len(body)).encode("ascii")
        + b"\r\n"
        + additional_headers
        + b"\r\n"
        + body
    )


@pytest.fixture
def simulated_unix_socket(monkeypatch):
    # Some Windows Python distributions omit AF_UNIX; emulate this constant
    # along with the socket factory in these protocol tests.
    monkeypatch.setattr(tracking.socket, "AF_UNIX", 1, raising=False)


def test_fixed_local_http_transport(monkeypatch, bridge_path, simulated_unix_socket):
    fake = FakeSocket(wire_response(json.dumps({"url": URL}).encode()))

    def socket_factory(family, kind):
        assert family == tracking.socket.AF_UNIX
        assert kind == tracking.socket.SOCK_STREAM
        return fake

    monkeypatch.setattr(tracking.socket, "socket", socket_factory)
    payload = {"account_id": ACCOUNT, "recipient_id": RECIPIENT}
    assert tracking._register_link(bridge_path, payload) == URL
    assert fake.path == bridge_path
    head, body = fake.request.split(b"\r\n\r\n", 1)
    assert head.startswith(b"POST /register HTTP/1.1\r\nHost: localhost\r\n")
    assert b"Content-Length: " + str(len(body)).encode() in head
    assert json.loads(body) == payload
    assert all(0 < timeout <= 5 for timeout in fake.timeouts)


def test_confirmation_uses_fixed_operation_and_exact_ack(monkeypatch, bridge_path, simulated_unix_socket):
    fake = FakeSocket(wire_response(b'{"accepted":true}'))
    monkeypatch.setattr(tracking.socket, "socket", lambda *_: fake)
    payload = {"source_message_id": "synthetic", "send_attempts": 1, "confirmed_at_ms": 12345}
    tracking.confirm_send(bridge_path, payload)
    head, body = fake.request.split(b"\r\n\r\n", 1)
    assert head.startswith(b"POST /confirm HTTP/1.1\r\nHost: localhost\r\n")
    assert json.loads(body) == payload
    assert fake.path == bridge_path
    assert all(0 < timeout <= 5 for timeout in fake.timeouts)


@pytest.mark.parametrize(
    "response",
    [
        wire_response(b'{"accepted":false}'),
        wire_response(b'{"accepted":1}'),
        wire_response(b'{"accepted":true,"extra":null}'),
        wire_response(b'{"accepted":true,"accepted":false}'),
        wire_response(b'{"accepted":true}', b"403 Forbidden"),
        wire_response(b'{"accepted":true}', b"302 Found"),
    ],
)
def test_confirmation_rejects_nonaffirmative_or_ambiguous_response(
    monkeypatch, bridge_path, simulated_unix_socket, response
):
    fake = FakeSocket(response)
    monkeypatch.setattr(tracking.socket, "socket", lambda *_: fake)
    with pytest.raises(tracking.TrackingBridgeError):
        tracking.confirm_send(bridge_path, {"source_message_id": "synthetic"})


@pytest.mark.parametrize(
    "response",
    [
        wire_response(b'{"url":"https://evil.example.test/redirect/token"}'),
        wire_response(b'{"url":"http://tracking.example.test/redirect/token"}'),
        wire_response(b'{"url":"https://tracking.example.test/redirect/../token"}'),
        wire_response(b'{"url":"https://tracking.example.test/redirect/%2e%2e/token"}'),
        wire_response(b'{"url":"https://tracking.example.test/redirect/token","url":"https://evil.test"}'),
        wire_response(b'{"url":true}'),
        wire_response(b'{"url":"https://tracking.example.test/redirect/token","extra":null}'),
        wire_response(b'{"url":"https://tracking.example.test/redirect/token"}', b"302 Found"),
        wire_response(b"{}", additional_headers=b"Transfer-Encoding: chunked\r\n"),
        wire_response(b"{}", additional_headers=b"Content-Length: 2\r\n"),
        wire_response(b"{}")[:-1],
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 4097\r\n\r\n",
        b"A" * 8197,
    ],
)
def test_invalid_transport_responses_fail_closed(monkeypatch, bridge_path, response, simulated_unix_socket):
    fake = FakeSocket(response)
    monkeypatch.setattr(tracking.socket, "socket", lambda *_: fake)
    with pytest.raises(tracking.TrackingBridgeError):
        tracking._register_link(bridge_path, {"account_id": ACCOUNT})


def test_whole_request_uses_one_absolute_timeout(monkeypatch, bridge_path, simulated_unix_socket):
    fake = FakeSocket(wire_response(json.dumps({"url": URL}).encode()))
    clock = iter(range(20))
    monkeypatch.setattr(tracking.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(tracking.socket, "socket", lambda *_: fake)
    with pytest.raises(tracking.TrackingBridgeError, match="deadline"):
        tracking._register_link(bridge_path, {"account_id": ACCOUNT})
    assert fake.timeouts == [4, 3, 2, 1]
