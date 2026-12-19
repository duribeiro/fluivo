"""Branch on the Instagram follower relationship at execution time."""

import re

from django.db import transaction

from apps.channels.providers import instagram
from apps.common.platforms import Platform
from apps.flows.engine.context import NodeContext
from apps.flows.engine.nodes.base import Node
from apps.flows.engine.registry import register_node
from apps.flows.engine.results import Continue, StepResult
from apps.flows.external_handoff_policy import is_external_handoff_execution
from apps.messaging.models import ContactChannelIdentity

# Preserve the legacy worker's first-word extraction, including its 40-char
# cap and the exclusion of apostrophes, hyphens, digits and underscores.
_FIRST_NAME = re.compile(r"[^\W\d_][^\W\d_'-]{0,39}")


@register_node
class InstagramFollowNode(Node):
    type = "instagram_follow"
    # A Graph API lookup cannot run under the webhook's inline budget.
    synchronous_safe = False

    def execute(self, ctx: NodeContext) -> StepResult:
        connection = ctx.connection
        if (
            connection is None
            or connection.platform != Platform.INSTAGRAM
            or connection.workspace_id != ctx.workspace_id
        ):
            return Continue("error")

        recipients = list(
            ContactChannelIdentity.objects.for_workspace(ctx.workspace_id).filter(
                contact=ctx.contact, channel_connection=connection, platform=Platform.INSTAGRAM
            )[:2]
        )
        # A pending identity, or several identities on the same connection,
        # cannot identify the intended recipient unambiguously. Never guess.
        if len(recipients) != 1:
            return Continue("error")

        follows: bool | None
        if is_external_handoff_execution(ctx.execution):
            profile = instagram.follower_profile(connection, recipients[0])
            if profile is None:
                return Continue("error")
            follows, name = profile
            profile_name = name.replace("\0", "").strip()[:200]
            if profile_name:
                with transaction.atomic():
                    identity = ContactChannelIdentity.objects.for_workspace(ctx.workspace_id).select_for_update().get(
                        pk=recipients[0].pk
                    )
                    extra = dict(identity.extra or {})
                    if extra.get("profile_name") != profile_name:
                        identity.extra = {**extra, "profile_name": profile_name}
                        identity.save(update_fields=["extra", "updated_at"])
            first = _FIRST_NAME.match(name.strip())
            ctx.set_variable("fluivo_first_name_suffix", f", {first.group(0)}" if first else "")
        else:
            follows = instagram.follows_business(connection, recipients[0])
        if follows is None:
            return Continue("error")
        return Continue("cond:true" if follows else "cond:false")
