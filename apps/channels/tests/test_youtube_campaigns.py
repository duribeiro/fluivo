from datetime import UTC, datetime

from apps.channels.youtube_campaigns import already_answered, select_candidates

NOW = datetime(2026, 11, 22, 17, 12, tzinfo=UTC)
CONFIG = {
    "canal": "owner",
    "palavras": ["pepeto", "guia"],
    "desde": "2026-11-21T00:00:00Z",
    "resposta": "Link na bio",
    "campanhas": [{"videoId": "first", "palavra": "pepeto"}, {"videoId": "second", "palavra": "guia"}],
}


def thread(ident, text, *, video="first", author="person", published="2026-11-22T13:05:00Z", can_reply=True):
    return {
        "snippet": {
            "videoId": video,
            "canReply": can_reply,
            "topLevelComment": {
                "id": ident,
                "snippet": {"textOriginal": text, "publishedAt": published, "authorChannelId": {"value": author}},
            },
        }
    }


def test_selection_preserves_video_keyword_time_and_delivery_guards():
    answered = thread("already", "pepeto")
    answered["replies"] = {"comments": [{"snippet": {"authorChannelId": {"value": "owner"}}}]}
    pages = [
        {"items": [thread("a", "Pêpêto"), thread("a", "pepeto"), thread("b", "Quero guia", video="second")]},
        {
            "items": [
                thread("wrong", "guia"),
                thread("partial", "pepetozinho"),
                thread("unknown", "pepeto", video="other"),
                thread("owner", "pepeto", author="owner"),
                thread("disabled", "pepeto", can_reply=False),
                thread("old", "pepeto", published="2026-11-20T12:00:00Z"),
                thread("future", "pepeto", published="2026-11-23T12:00:00Z"),
                thread("sent", "pepeto"),
                answered,
                thread("c", "pepeto"),
                thread("over-limit", "pepeto"),
            ]
        },
    ]
    assert [item["comentarioId"] for item in select_candidates(pages, CONFIG, {"enviados": {"sent": True}}, NOW)] == [
        "a",
        "b",
        "c",
    ]
    assert len(select_candidates(pages, CONFIG, {"dia": "2026-11-22", "enviadosHoje": 99}, NOW)) == 1
    assert not select_candidates(pages, CONFIG, {"dia": "2026-11-22", "enviadosHoje": 100}, NOW)


def test_reply_history_is_conservative_about_pagination_and_owner_responses():
    assert already_answered({"nextPageToken": "second", "items": []}, "owner")
    assert already_answered({"items": [{"snippet": {"authorChannelId": {"value": "owner"}}}]}, "owner")
    assert not already_answered({"items": [{"snippet": {"authorChannelId": {"value": "other"}}}]}, "owner")
