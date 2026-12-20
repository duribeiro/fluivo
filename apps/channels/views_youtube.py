"""Workspace-scoped management of the migrated YouTube campaign."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from apps.channels.models import ChannelConnection, ConnectionStatus, YouTubeCampaign, YouTubeCampaignReply
from apps.channels.youtube_campaign_forms import VideoFormSet, YouTubeReplyForm, initial_videos, updated_config
from apps.common.platforms import Platform
from apps.common.shortcuts import get_scoped_object_or_404
from apps.members.decorators import require_permission


@login_required
@require_permission("manage_channels")
@require_http_methods(["GET", "POST"])
def youtube_campaign(request, workspace_id, connection_id):
    connection = get_scoped_object_or_404(
        ChannelConnection, request.workspace, pk=connection_id, platform=Platform.YOUTUBE
    )
    campaign = get_scoped_object_or_404(YouTubeCampaign, request.workspace, channel_connection=connection)
    if not campaign.native_owner:
        raise Http404
    if request.method == "POST" and request.POST.get("action") in ("pause", "resume"):
        with transaction.atomic():
            current = YouTubeCampaign.objects.for_workspace(request.workspace).select_for_update().get(pk=campaign.pk)
            enabled = request.POST["action"] == "resume"
            if enabled and connection.status != ConnectionStatus.ACTIVE:
                messages.error(request, "Reconecte o canal antes de retomar a campanha.")
            else:
                current.enabled = enabled
                current.save(update_fields=["enabled", "updated_at"])
                messages.success(request, "Campanha retomada." if enabled else "Campanha pausada.")
        return redirect("channels:youtube_campaign", workspace_id=workspace_id, connection_id=connection_id)

    bound = request.POST if request.method == "POST" else None
    form = YouTubeReplyForm(
        bound, initial={"response": campaign.config["resposta"], "revision": campaign.updated_at.isoformat()}
    )
    videos = VideoFormSet(bound, initial=initial_videos(campaign.config), prefix="videos")
    if request.method == "POST" and form.is_valid() and videos.is_valid():
        with transaction.atomic():
            current = YouTubeCampaign.objects.for_workspace(request.workspace).select_for_update().get(pk=campaign.pk)
            if form.cleaned_data["revision"] != current.updated_at.isoformat():
                form.add_error(None, "A campanha foi alterada. Recarregue antes de salvar.")
            else:
                current.config = updated_config(current.config, form.cleaned_data["response"], videos.cleaned_data)
                current.save(update_fields=["config", "updated_at"])
                messages.success(request, "Campanha atualizada.")
                return redirect("channels:youtube_campaign", workspace_id=workspace_id, connection_id=connection_id)
    receipts = (
        YouTubeCampaignReply.objects.for_workspace(request.workspace)
        .filter(campaign=campaign)
        .order_by("-created_at")[:25]
    )
    return render(
        request,
        "channels/youtube_campaign.html",
        {"connection": connection, "campaign": campaign, "form": form, "videos": videos, "receipts": receipts},
    )
