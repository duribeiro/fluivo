"""Register an external campaign link over a deployment-owned Unix socket.

The bridge receives verified execution context, not an author's URL, secret
or arbitrary payload. The fixed HTTP request is local, never a network fetch.
The returned URL is only a value for later nodes and must qualify for the
existing external tracking-prefix exemption before it can leave this node.
"""

import json
import os
import re
import socket
import time
from typing import Any

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist

from apps.analytics.tracking import MAX_TARGET_CHARS, _preserve_external_tracking_url
from apps.channels.models import ConnectionStatus
from apps.common.platforms import Platform
from apps.common.validators import is_renderable_url
from apps.contacts.models import ContactStatus, CustomField
from apps.flows.engine.context import NodeContext
from apps.flows.engine.nodes.base import Node
from apps.flows.engine.registry import register_node
from apps.flows.engine.results import Continue, StepResult
from apps.flows.schema.envelope import ID_PATTERN
from apps.flows.schema.nodes import DEFAULT_EXTERNAL_TRACKING_OUTPUT, EXTERNAL_TRACKING_OUTPUT_PATTERN
from apps.messaging.models import ContactChannelIdentity, Message, MessageDirection

_DEADLINE_SECONDS = 5.0
_MAX_REQUEST_BYTES = 2048
_MAX_HEADER_BYTES = 8192
_MAX_RESPONSE_BYTES = 4096
_EXTERNAL_ID = re.compile(r"[0-9]{1,30}\Z")


class TrackingBridgeError(ValueError):
    """The local bridge could not produce an approved tracking URL."""


@register_node
class ExternalTrackingLinkNode(Node):
    type = "external_tracking_link"
    synchronous_safe = False

    def execute(self, ctx: NodeContext) -> StepResult:
        output = ctx.config.get("output_variable", DEFAULT_EXTERNAL_TRACKING_OUTPUT)
        if not isinstance(output, str) or not re.fullmatch(EXTERNAL_TRACKING_OUTPUT_PATTERN, output):
            # A malformed draft must not fall through with a previous link.
            _write_output(ctx, DEFAULT_EXTERNAL_TRACKING_OUTPUT, "")
            return Continue("error")

        _write_output(ctx, output, "")
        socket_path = configured_socket_path()
        if socket_path is None:
            return Continue("error")

        try:
            payload = _verified_payload(ctx)
        except ObjectDoesNotExist:
            return Continue("error")
        if payload is None:
            return Continue("error")

        # Rendering resolves contact fields before variables. Refuse a shadowed
        # output rather than reporting success while a later message uses an
        # unrelated contact field in place of the registered link.
        name = output.casefold()
        render_context = ctx.render_context
        if (
            name in render_context.system
            or name in render_context.custom_fields
            or CustomField.objects.for_workspace(ctx.workspace_id).filter(name__iexact=output).exists()
        ):
            return Continue("error")

        try:
            url = _register_link(socket_path, payload)
        except (OSError, TrackingBridgeError):
            return Continue("error")

        _write_output(ctx, output, url)
        return Continue("default")


def _write_output(ctx: NodeContext, variable: str, value: str) -> None:
    # The renderer case-folds its variable namespace. Update any old spelling
    # of this key as well, so it cannot shadow a newly cleared or set value.
    for key in tuple(ctx.variables):
        if key != variable and key.casefold() == variable.casefold():
            ctx.set_variable(key, value)
    ctx.set_variable(variable, value)


def configured_socket_path() -> str | None:
    """Both bridge operations use the one deployment-owned absolute path."""
    path = settings.EXTERNAL_CAMPAIGN_TRACKING_SOCKET
    if not isinstance(path, str) or not os.path.isabs(path) or "\x00" in path:
        return None
    return path


def _verified_payload(ctx: NodeContext) -> dict[str, str] | None:
    execution = ctx.execution
    if execution.preview or not re.fullmatch(ID_PATTERN, ctx.node_id):
        return None
    workspace_id = ctx.workspace_id
    version = execution.flow_version
    connection = ctx.connection
    if (
        version.published_at is None
        or version.workspace_id != workspace_id
        or version.flow_id != execution.flow_id
        or execution.flow.workspace_id != workspace_id
        or ctx.contact.workspace_id != workspace_id
        or ctx.contact.status != ContactStatus.ACTIVE
        or connection is None
        or connection.workspace_id != workspace_id
        or connection.platform != Platform.INSTAGRAM
        or connection.status != ConnectionStatus.ACTIVE
        or not _EXTERNAL_ID.fullmatch(connection.external_id)
    ):
        return None

    identities = list(
        ContactChannelIdentity.objects.for_workspace(workspace_id).filter(
            contact=ctx.contact, channel_connection=connection, platform=Platform.INSTAGRAM
        )[:2]
    )
    if len(identities) != 1:
        return None
    identity = identities[0]
    recipient_id = identity.platform_user_id
    if (
        not identity.opt_in
        or identity.opt_in_at is None
        or not identity.opt_in_source
        or identity.last_inbound_at is None
        or identity.opted_out_at is not None
        or not _EXTERNAL_ID.fullmatch(recipient_id)
        or recipient_id == connection.external_id
    ):
        return None

    # A claimed public comment also updates consent and last_inbound_at.
    # Confirm this contact has actually interacted privately on this account.
    if (
        not Message.objects.for_workspace(workspace_id)
        .filter(
            channel_connection=connection,
            conversation__contact_id=ctx.contact.pk,
            direction=MessageDirection.IN,
            internal=False,
        )
        .exists()
    ):
        return None

    return {
        "workspace_id": str(workspace_id),
        "flow_id": str(execution.flow_id),
        "flow_version_id": str(version.pk),
        "execution_id": str(execution.pk),
        "connection_id": str(connection.pk),
        "node_id": ctx.node_id,
        "account_id": connection.external_id,
        "recipient_id": recipient_id,
    }


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TrackingBridgeError("Tracking bridge deadline exceeded.")
    return remaining


def _receive(client: socket.socket, maximum: int, deadline: float) -> bytes:
    client.settimeout(_remaining(deadline))
    data = client.recv(maximum)
    if not data:
        raise TrackingBridgeError("Tracking bridge response was incomplete.")
    return data


def _read_response(client: socket.socket, deadline: float) -> bytes:
    """Read a bounded, fixed-length HTTP response under one absolute deadline."""
    buffer = bytearray()
    while b"\r\n\r\n" not in buffer:
        allowance = _MAX_HEADER_BYTES + 4 - len(buffer)
        if allowance <= 0:
            raise TrackingBridgeError("Tracking bridge headers too large.")
        buffer.extend(_receive(client, min(allowance, 4096), deadline))

    header, body = bytes(buffer).split(b"\r\n\r\n", 1)
    status_line, *lines = header.split(b"\r\n")
    status = status_line.split(b" ", 2)
    if len(status) < 2 or status[0] not in {b"HTTP/1.0", b"HTTP/1.1"} or status[1] != b"200":
        raise TrackingBridgeError("Tracking bridge rejected the request.")

    headers: dict[bytes, bytes] = {}
    for line in lines:
        name, separator, value = line.partition(b":")
        key = name.lower()
        if not separator or not name or name != name.strip() or key in headers:
            raise TrackingBridgeError("Invalid tracking bridge headers.")
        headers[key] = value.strip()
    mime = headers.get(b"content-type", b"").split(b";", 1)[0].lower().strip()
    length_text = headers.get(b"content-length", b"")
    if (
        mime != b"application/json"
        or b"transfer-encoding" in headers
        or headers.get(b"content-encoding", b"identity").lower() != b"identity"
        or not length_text.isdigit()
        or len(length_text) > 4
    ):
        raise TrackingBridgeError("Unsupported tracking bridge response format.")
    length = int(length_text)
    if not 0 < length <= _MAX_RESPONSE_BYTES or len(body) > length:
        raise TrackingBridgeError("Invalid tracking bridge response length.")
    while len(body) < length:
        body += _receive(client, length - len(body), deadline)
    return body


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise TrackingBridgeError("Duplicate tracking bridge response field.")
        result[key] = value
    return result


def _response_object(body: bytes) -> dict[str, Any]:
    try:
        response = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise TrackingBridgeError("Invalid tracking bridge JSON.") from error
    if not isinstance(response, dict):
        raise TrackingBridgeError("Invalid tracking bridge response document.")
    return response


def _approved_url(body: bytes) -> str:
    response = _response_object(body)
    if set(response) != {"url"}:
        raise TrackingBridgeError("Invalid tracking bridge response document.")
    url = response["url"]
    # _preserve_external_tracking_url is the shared prefix exemption used by
    # outbound instrumentation. Follow its call-site preconditions so the same
    # URL will pass the same checks at the later send boundary. No HTTP fetch.
    if (
        not isinstance(url, str)
        or len(url) > MAX_TARGET_CHARS
        or url != url.strip()
        or not url.startswith("https://")
        or not is_renderable_url(url)
        or not _preserve_external_tracking_url(url)
    ):
        raise TrackingBridgeError("Unapproved tracking link.")
    return url


def _register_link(socket_path: str, payload: dict[str, str]) -> str:
    return _approved_url(_post_bridge(socket_path, payload, confirmation=False))


def confirm_send(socket_path: str, payload: dict[str, str | int]) -> None:
    """Confirm an already accepted message. Only an exact true ACK succeeds."""
    response = _response_object(_post_bridge(socket_path, payload, confirmation=True))
    if set(response) != {"accepted"} or response["accepted"] is not True:
        raise TrackingBridgeError("Tracking bridge did not accept the confirmation.")


def _post_bridge(socket_path: str, payload: dict[str, Any], *, confirmation: bool) -> bytes:
    """One bounded POST to a fixed operation, with no redirect or retry."""
    request_body = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    if len(request_body) > _MAX_REQUEST_BYTES or not hasattr(socket, "AF_UNIX"):
        raise TrackingBridgeError("Tracking bridge request unavailable.")
    path = b"/confirm" if confirmation else b"/register"
    headers = (
        b"POST " + path + b" HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nConnection: close\r\n"
        b"Content-Length: " + str(len(request_body)).encode("ascii") + b"\r\n\r\n"
    )
    deadline = time.monotonic() + _DEADLINE_SECONDS
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(_remaining(deadline))
        client.connect(socket_path)
        client.settimeout(_remaining(deadline))
        client.sendall(headers + request_body)
        return _read_response(client, deadline)
