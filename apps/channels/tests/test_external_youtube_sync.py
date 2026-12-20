from collections import Counter
from unittest.mock import patch

import pytest

from apps.analytics.selectors import DateRange, youtube_comment_rows
from apps.channels.events import OutboundMessage, SendStatus
from apps.channels.management.commands.sync_external_youtube import Command, _expand_replies, _threads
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
