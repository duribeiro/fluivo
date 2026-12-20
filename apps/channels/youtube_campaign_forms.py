"""Editor for the public-comment rules on an already connected YouTube channel."""

import re
from urllib.parse import parse_qs, urlparse

from django import forms
from django.forms import BaseFormSet, formset_factory
from django.utils import timezone

from apps.channels.youtube_campaigns import _normalized


class YouTubeReplyForm(forms.Form):
    response = forms.CharField(
        label="Resposta pública",
        max_length=10000,
        widget=forms.Textarea(attrs={"rows": 4, "class": "form-input-styled"}),
    )
    revision = forms.CharField(widget=forms.HiddenInput)


class YouTubeVideoForm(forms.Form):
    title = forms.CharField(
        label="Nome", max_length=200, required=False, widget=forms.TextInput(attrs={"class": "form-input-styled"})
    )
    video = forms.CharField(
        label="Vídeo ou ID",
        max_length=400,
        widget=forms.TextInput(attrs={"class": "form-input-styled", "placeholder": "https://youtu.be/…"}),
    )
    keyword = forms.CharField(
        label="Palavra-chave", max_length=80, widget=forms.TextInput(attrs={"class": "form-input-styled"})
    )

    def clean_video(self):
        value = self.cleaned_data["video"].strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
            return value
        parsed = urlparse(value)
        if parsed.scheme in ("https", "http"):
            if parsed.hostname == "youtu.be":
                value = parsed.path.strip("/")
            elif parsed.hostname in ("youtube.com", "www.youtube.com", "m.youtube.com"):
                if parsed.path == "/watch":
                    value = parse_qs(parsed.query).get("v", [""])[0]
                elif parsed.path.startswith(("/shorts/", "/live/")):
                    value = parsed.path.split("/")[2]
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
            raise forms.ValidationError("Informe um vídeo válido do YouTube.")
        return value

    def clean_keyword(self):
        value = self.cleaned_data["keyword"].strip()
        if not re.fullmatch(r"[a-z]+", _normalized(value)):
            raise forms.ValidationError("Informe uma única palavra, sem espaços ou sinais.")
        return value


class YouTubeVideoFormSet(BaseFormSet):
    deletion_widget = forms.CheckboxInput(attrs={"class": "bb-checkbox"})

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        ids = []
        for form in self.forms:
            row = form.cleaned_data
            if row and not row.get("DELETE"):
                ids.append(row["video"])
        if not ids:
            raise forms.ValidationError("Adicione pelo menos um vídeo.")
        if len(ids) != len(set(ids)):
            raise forms.ValidationError("Cada vídeo pode ter apenas uma palavra-chave nesta campanha.")


VideoFormSet = formset_factory(
    YouTubeVideoForm, formset=YouTubeVideoFormSet, extra=1, can_delete=True, max_num=100, validate_max=True
)


def initial_videos(config):
    return [
        {"title": row.get("titulo", ""), "video": row["videoId"], "keyword": row["palavra"]}
        for row in config.get("campanhas", [])
    ]


def updated_config(config, response, rows):
    """Retain historical rules; newly added or changed triggers start now."""
    previous = {row["videoId"]: row for row in config.get("campanhas", [])}
    now = timezone.now().isoformat()
    videos = []
    for row in rows:
        if not row or row.get("DELETE"):
            continue
        original = previous.get(row["video"], {})
        entry = {**original, "videoId": row["video"], "palavra": row["keyword"], "titulo": row["title"]}
        if not original or _normalized(original["palavra"]) != _normalized(row["keyword"]):
            entry["desde"] = now
        videos.append(entry)
    return {**config, "campanhas": videos, "palavras": [row["palavra"] for row in videos], "resposta": response}
