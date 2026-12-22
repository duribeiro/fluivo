from collections import Counter
from unittest.mock import patch

import pytest

from apps.analytics.selectors import DateRange, youtube_comment_rows
from apps.channels.events import OutboundMessage, SendStatus
from apps.channels.management.commands.sync_external_youtube import Command, _expand_replies, _refresh_stored, _threads
from apps.channels.providers.youtube import YouTubeAdapter
from apps.messaging.models import ContactChannelIdentity, Message


@pytest.mark.django_db
def test_public_comment_sync_is_idempotent_and_does_not_send(tenancy):
    account = "UC" + "a" * 22
    person = "UC" + "b" * 22
    profile = {"items": [{"id": account, "snippet": {"title": "Canal de teste"}}]}

    def comment(id, author, name, text, stamp):
        return {
            "id": id,
            "snippet": {
                "authorChannelId": {"value": author},
                "authorDisplayName": name,
                "textOriginal": text,
                "publishedAt": stamp,
            },
        }

    snapshot = {
        "items": [
            {
                "snippet": {
                    "videoId": "12345678901",
                    "topLevelComment": comment("comment1", person, "Maria", "GUIA", "2026-01-01T10:00:00Z"),
                },
                "replies": {"comments": [comment("reply1", account, "Canal", "Resposta", "2026-01-01T10:01:00Z")]},
            }
        ]
    }
    workspace = tenancy.workspace.pk
    with patch("apps.channels.providers.youtube.read", side_effect=[profile, snapshot, profile, snapshot]):
        first = Command._sync(workspace, account, "synthetic-token", 1)
        second = Command._sync(workspace, account, "synthetic-token", 1)
    assert first["counts"]["messages_created"] == 2
    assert not second["counts"].get("messages_created")
    identity = ContactChannelIdentity.objects.for_workspace(workspace).get(platform="youtube")
    assert identity.contact.display_name == "Maria"
    assert not identity.opt_in and identity.window_expires_at is None
    assert YouTubeAdapter().send(identity.channel_connection, identity, OutboundMessage()).status == SendStatus.FAILED
    assert Message.objects.for_workspace(workspace).filter(channel_connection=identity.channel_connection).count() == 2
    row = youtube_comment_rows(workspace, window=DateRange())[0]
    assert (row["comments"], row["replies"]) == (1, 1)


def test_full_history_reads_remaining_replies_and_projects_other_authors():
    owner = "UC" + "a" * 22
    root_author = "UC" + "b" * 22
    other_author = "UC" + "c" * 22

    def row(ident, author):
        return {
            "id": ident,
            "snippet": {
                "authorChannelId": {"value": author},
                "authorDisplayName": author,
                "textOriginal": ident,
                "publishedAt": "2026-01-01T10:00:00Z",
            },
        }

    own = row("own-reply", owner)
    other = row("other-reply", other_author)
    thread = {
        "snippet": {"videoId": "video", "topLevelComment": row("root", root_author), "totalReplyCount": 2},
        "replies": {"comments": [own]},
    }
    counts = Counter()
    with patch("apps.channels.providers.youtube.read", return_value={"items": [own, other]}) as api:
        expanded = _expand_replies(thread, "synthetic-token", counts)
    assert api.call_args.args[1] == "comments"
    assert api.call_args.args[2]["parentId"] == "root"
    assert counts["reply_pages"] == 1
    projected = _threads(owner, expanded)
    by_author = {t["participants"]["data"][0]["id"]: t["messages"]["data"] for t in projected}
    assert [m["id"] for m in by_author[root_author]] == ["root", "own-reply"]
    assert [m["id"] for m in by_author[other_author]] == ["other-reply"]


@pytest.mark.django_db
def test_stored_public_comments_refresh_without_granting_consent_or_inventing_deletion(tenancy):
    account = "UC" + "a" * 22
    person = "UC" + "b" * 22
    profile = {"items": [{"id": account, "snippet": {"title": "Canal"}}]}
    root = {"id": "comment1", "snippet": {"authorChannelId": {"value": person}, "authorDisplayName": "Maria", "textOriginal": "Antes", "publishedAt": "2026-01-01T10:00:00Z"}}
    reply = {"id": "reply1", "snippet": {"authorChannelId": {"value": account}, "textOriginal": "Resposta", "publishedAt": "2026-01-01T10:01:00Z"}}
    snapshot = {"items": [{"snippet": {"videoId": "video", "topLevelComment": root}, "replies": {"comments": [reply]}}]}
    workspace = tenancy.workspace.pk
    with patch("apps.channels.providers.youtube.read", side_effect=[profile, snapshot]):
        Command._sync(workspace, account, "synthetic-token", 1)
    identity = ContactChannelIdentity.objects.for_workspace(workspace).get(platform="youtube")
    connection = identity.channel_connection
    rows = list(Message.objects.for_workspace(workspace).filter(channel_connection=connection))
    for row in rows:
        context = row.body["external_context"]
        context.pop("provider_checked_at")
        context.pop("provider_refreshed_at")
        row.save(update_fields=["body"])
    edited = {**root, "snippet": {**root["snippet"], "authorDisplayName": "Maria Nova", "textOriginal": "Depois"}}
    counts = Counter()
    with patch("apps.channels.providers.youtube.read", return_value={"items": [edited]}) as provider:
        _refresh_stored(connection, "synthetic-token", counts)
    assert set(provider.call_args.args[2]["id"].split(",")) == {"comment1", "reply1"}
    assert counts == {"refreshed": 1, "refresh_unavailable": 1}
    refreshed = Message.objects.for_workspace(workspace).get(provider_message_id="comment1")
    assert refreshed.body["blocks"][0]["text"] == "Depois"
    assert refreshed.body["external_context"]["provider_refreshed_at"]
    unavailable = Message.objects.for_workspace(workspace).get(provider_message_id="reply1")
    assert unavailable.body["blocks"][0]["text"] == "Resposta"
    assert unavailable.body["external_context"]["provider_unavailable_at"]
    assert not unavailable.body["external_context"].get("provider_refreshed_at")
    identity.refresh_from_db()
    assert identity.extra["profile_name"] == "Maria Nova"
    assert not identity.opt_in and identity.window_expires_at is None
    with patch("apps.channels.providers.youtube.read") as provider:
        _refresh_stored(connection, "synthetic-token", Counter())
    provider.assert_not_called()
    assert Message.objects.for_workspace(workspace).count() == 2
