"""Author the shipped flow templates, through the real exporter.

``flow-templates/`` is read by the gallery and by the import wizard, and every
file in it carries a ``requirements`` manifest naming the tags, custom fields,
channels and members an importing workspace has to answer for. That manifest is
derived from the graph, and deriving it by hand is how you ship a template whose
wizard asks for the wrong things.

So the templates are **written as graphs here and exported by
``apps.flows.portability.export_document``** — the same code path the Download a
copy button uses. Whatever the exporter would produce for a real flow is what
lands in the directory, which makes a hand-edit of a JSON file the unusual act
rather than the normal one.

Run it with::

    .venv/bin/python scripts/make_flow_templates.py

It writes every template, overwriting what is there. The work happens inside a
transaction that is rolled back, so the database it runs against keeps nothing.

``apps/flows/tests/test_template_library.py`` validates and imports every file,
so a template that stops working is a red build rather than a download that
fails for a stranger.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.development")

import django  # noqa: E402

django.setup()

from django.db import transaction  # noqa: E402

from apps.flows.models import Flow, FlowStatus, FlowVersion, Trigger  # noqa: E402
from apps.flows.portability import export_document, serialize  # noqa: E402
from apps.organizations.models import Organization  # noqa: E402
from apps.workspaces.models import Workspace  # noqa: E402

FOLDER = "Primeiros passos"


# ---------------------------------------------------------------------------
# Small builders, so a template reads as the flow it is rather than as JSON
# ---------------------------------------------------------------------------


def text(*lines: str) -> dict[str, Any]:
    return {"type": "text", "text": "\n".join(lines)}


def send(node_id: str, *blocks: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"id": node_id, "type": "send_message", "config": {"blocks": list(blocks), **extra}}


def ask(node_id: str, question: str, *, key: str, kind: str = "system_field", reply: str = "text") -> dict[str, Any]:
    """A question whose answer is saved onto the contact."""
    return {
        "id": node_id,
        "type": "data_collection",
        "config": {
            "question": question,
            "reply_type": reply,
            "retry": {"max": 1},
            "target": {"type": kind, "key": key},
            "timeout": {"enabled": True, "delay": 1, "unit": "days"},
        },
    }


def act(node_id: str, *actions: dict[str, Any]) -> dict[str, Any]:
    return {"id": node_id, "type": "action", "config": {"actions": list(actions)}}


def wait(node_id: str, value: int, unit: str = "hours") -> dict[str, Any]:
    return {
        "id": node_id,
        "type": "smart_delay",
        "config": {"mode": "duration", "duration": {"value": value, "unit": unit}},
    }


def note(node_id: str, body: str) -> dict[str, Any]:
    return {"id": node_id, "type": "note", "config": {"text": body}}


def branch(node_id: str, *rules: dict[str, Any], match: str = "all") -> dict[str, Any]:
    return {"id": node_id, "type": "condition", "config": {"match": match, "rules": list(rules)}}


def has_field(key: str) -> dict[str, Any]:
    return {"source": "system_field", "key": key, "op": "has_value"}


def window(platform: str, op: str = "inside") -> dict[str, Any]:
    return {"source": "window", "key": platform, "op": op}


def tag(name: str) -> dict[str, Any]:
    return {"verb": "add_tag", "tag": name}


def field(name: str, value: str) -> dict[str, Any]:
    return {"verb": "set_field", "field": name, "value": value}


def close() -> dict[str, Any]:
    return {"verb": "close_conversation"}


def button(label: str, url: str, ident: str) -> dict[str, Any]:
    return {"id": ident, "label": label, "action": "url", "url": url}


def quick(ident: str, label: str) -> dict[str, Any]:
    return {"id": ident, "label": label}


def chain(*node_ids: str) -> list[tuple[str, str, str]]:
    """The common case: each step runs after the one before it."""
    return [(node_ids[i], "default", node_ids[i + 1]) for i in range(len(node_ids) - 1)]


def keyword(*words: str, mode: str = "any_word") -> dict[str, Any]:
    return {"keywords": [{"text": word, "mode": mode} for word in words]}


def comment_on_any(*words: str) -> dict[str, Any]:
    return {
        "post_scope": "all",
        "post_ids": [],
        "include_keywords": list(words),
        "exclude_keywords": [],
        "top_level_only": True,
        "public_reply": {"mode": "none", "texts": []},
        "like_comment": False,
        "once_per_contact_per_post": True,
    }


# ---------------------------------------------------------------------------
# The templates
# ---------------------------------------------------------------------------
#
# Each entry is (slug, name, platform, trigger list, nodes, edges).
#
# Written to be edited, not run as-is: every one says something specific enough
# to be obviously wrong for somebody else's business, because a template full of
# "Hello! How can I help you today?" gets published unchanged and sounds like it.
# The placeholders are real ({{first_name}}) and the URLs are example.com, which
# is the one domain that cannot accidentally belong to anybody.

TEMPLATES: list[dict[str, Any]] = [
    {
        "slug": "instagram-comment-to-discount-code",
        "name": "Comentário para receber cupom de desconto",
        "triggers": [
            ("comment", "instagram", comment_on_any("cupom", "desconto", "código", "code", "CODE", "discount"))
        ],
        "nodes": [
            send(
                "code",
                text(
                    "Aqui está! Use SAVE10 para ganhar 10% de desconto na primeira compra.",
                    "O cupom vale até o fim do mês.",
                ),
                buttons=[button("Comprar agora", "https://example.com/shop", "shop")],
            ),
            act("tag_shopper", tag("Quer desconto")),
            wait("hold", 2, "days"),
            send("nudge", text("Ainda pensando, {{first_name}}? O cupom SAVE10 vale até o fim do mês.")),
        ],
        "edges": chain("code", "tag_shopper", "hold", "nudge"),
    },
    {
        "slug": "instagram-story-reply-to-conversation",
        "name": "Iniciar conversa pela resposta ao Story",
        "triggers": [("story_reply", "instagram", {"keywords": []})],
        "nodes": [
            send(
                "hello",
                text("Que bom que você respondeu ao meu Story!"),
                quick_replies=[quick("buy", "Quero comprar"), quick("ask", "Tenho uma dúvida")],
            ),
            act("tag_story", tag("Respondeu ao Story")),
            note(
                "advice",
                "As respostas aos Stories chegam à caixa de entrada como mensagens comuns. Adicione suas próprias respostas a cada opção.",
            ),
        ],
        "edges": chain("hello", "tag_story"),
    },
    {
        "slug": "instagram-story-mention-thank-you",
        "name": "Agradecer por uma menção no Story",
        "triggers": [("story_mention", "instagram", {})],
        "nodes": [
            send("thanks", text("Obrigado pela menção, {{first_name}}! Isso ajuda muito.")),
            act("tag_fan", tag("Mencionou o perfil")),
            wait("hold", 1, "days"),
            send("offer", text("Se quiser conversar sobre uma parceria, é só responder por aqui.")),
        ],
        "edges": chain("thanks", "tag_fan", "hold", "offer"),
    },
    {
        "slug": "instagram-price-question",
        "name": "Responder perguntas de preço no Instagram",
        "triggers": [
            ("comment", "instagram", comment_on_any("preço", "valor", "quanto custa", "price", "cost", "how much"))
        ],
        "nodes": [
            send(
                "answer",
                text("Os preços começam em R$ 39 e variam conforme o tamanho.", "Veja a lista completa no site."),
                buttons=[button("Ver preços", "https://example.com/pricing", "pricing")],
            ),
            ask("ask_which", "Qual produto chamou sua atenção?", key="Produto de interesse", kind="custom_field"),
            act("tag_warm", tag("Perguntou o preço")),
            send("handover", text("Entendi! Em breve alguém da equipe vai informar o preço exato por aqui.")),
        ],
        "edges": chain("answer", "ask_which", "tag_warm", "handover") + [("ask_which", "timeout", "tag_warm")],
    },
    {
        "slug": "instagram-link-in-bio-capture",
        "name": "Abrir conversa pelo link da bio",
        "triggers": [("ref_url", "instagram", {"ref": "bio"})],
        "nodes": [
            send(
                "hello",
                text("Oi! Você chegou pelo link da minha bio.", "O que está buscando hoje?"),
                quick_replies=[quick("info", "Só pesquisando"), quick("buy", "Quero comprar")],
            ),
            act("tag_bio", tag("Veio pelo link da bio"), field("Origem do cadastro", "Bio do Instagram")),
            note("advice", "A referência deste gatilho é `bio`. Coloque o link gerado no seu perfil do Instagram."),
        ],
        "edges": chain("hello", "tag_bio"),
    },
    {
        "slug": "telegram-welcome-and-faq",
        "name": "Boas-vindas e perguntas frequentes no Telegram",
        "triggers": [
            ("welcome", "telegram", {}),
            ("keyword", "telegram", keyword("ajuda", "dúvida", "help", "faq", "support")),
        ],
        "nodes": [
            send(
                "menu",
                text("Oi, {{first_name}}! Obrigada pela mensagem. Como posso ajudar?"),
                quick_replies=[
                    quick("pricing", "Preços"),
                    quick("hours", "Horário de atendimento"),
                    quick("human", "Falar com alguém"),
                ],
                retry_unmatched={
                    "enabled": True,
                    "max": 2,
                    "text": "Não consegui entender. Escolha uma das opções acima.",
                },
            ),
            send(
                "pricing",
                text("Os planos começam em US$ 19 por mês e incluem um teste de 14 dias."),
                buttons=[button("Ver planos", "https://example.com/pricing", "plans")],
            ),
            send("hours", text("Atendemos de segunda a sexta, das 9h às 18h.")),
            act("flag", tag("Precisa de atendimento")),
            send("human", text("Alguém da equipe vai responder em breve.")),
            note("advice", "Adapte as três respostas ao seu negócio antes de publicar."),
        ],
        "edges": [
            ("menu", "qr:pricing", "pricing"),
            ("menu", "qr:hours", "hours"),
            ("menu", "qr:human", "flag"),
            ("flag", "default", "human"),
        ],
    },
    {
        "slug": "telegram-booking-enquiry",
        "name": "Receber pedidos de agendamento",
        "triggers": [("keyword", "telegram", keyword("agendar", "agendamento", "book", "booking", "appointment"))],
        "nodes": [
            send("intro", text("Vamos agendar. São três perguntas rápidas.")),
            ask("ask_name", "Em qual nome ficará o agendamento?", key="first_name"),
            ask("ask_when", "Qual dia e horário você prefere?", key="Horário preferido", kind="custom_field"),
            ask("ask_phone", "Qual é seu telefone para contato?", key="phone", reply="phone"),
            act("flag", tag("Pedido de agendamento"), field("Origem do cadastro", "Telegram")),
            send("done", text("Obrigada, {{first_name}}! Vamos confirmar o horário em breve por aqui.")),
        ],
        "edges": chain("intro", "ask_name", "ask_when", "ask_phone", "flag", "done")
        + [("ask_when", "timeout", "flag"), ("ask_phone", "timeout", "flag")],
    },
    {
        "slug": "telegram-support-triage",
        "name": "Triagem de solicitações de suporte",
        "triggers": [
            ("keyword", "telegram", keyword("problema", "não funciona", "problem", "broken", "not working", "issue"))
        ],
        "nodes": [
            send(
                "ask",
                text("Vamos resolver isso. Qual opção descreve melhor o problema?"),
                quick_replies=[
                    quick("order", "Um pedido"),
                    quick("account", "Minha conta"),
                    quick("other", "Outro assunto"),
                ],
            ),
            act("order", tag("Suporte: pedido")),
            act("account", tag("Suporte: conta")),
            act("other", tag("Suporte: outros")),
            send("wait", text("Obrigada! A equipe responsável vai atender você por aqui.")),
        ],
        "edges": [
            ("ask", "qr:order", "order"),
            ("ask", "qr:account", "account"),
            ("ask", "qr:other", "other"),
            ("order", "default", "wait"),
            ("account", "default", "wait"),
            ("other", "default", "wait"),
        ],
    },
    {
        "slug": "sms-keyword-opt-in",
        "name": "Inscrição por palavra-chave no SMS",
        "triggers": [("keyword", "sms", keyword("QUERO", "JOIN", "START", mode="exact"))],
        "nodes": [
            send(
                "confirm",
                text(
                    "Inscrição confirmada. São cerca de quatro mensagens por mês, sujeitas a tarifas. Responda STOP para cancelar."
                ),
            ),
            ask("ask_name", "Como podemos chamar você?", key="first_name"),
            act("record", tag("Inscrito por SMS"), field("Origem do cadastro", "Palavra-chave SMS")),
            send("welcome", text("Obrigada, {{first_name}}! Tudo pronto.")),
        ],
        "edges": chain("confirm", "ask_name", "record", "welcome") + [("ask_name", "timeout", "record")],
    },
    {
        "slug": "sms-appointment-reminder",
        "name": "Lembrete de agendamento",
        "triggers": [("api", "", {})],
        "nodes": [
            send(
                "remind",
                text(
                    "Lembrete: seu agendamento é amanhã às {{Horário preferido}}.",
                    "Responda R para reagendar ou C para cancelar.",
                ),
            ),
            wait("hold", 20, "hours"),
            send("day_of", text("Até hoje, {{first_name}}! Responda por aqui se algo mudar.")),
        ],
        "edges": chain("remind", "hold", "day_of"),
    },
    {
        "slug": "sms-review-request",
        "name": "Solicitar uma avaliação",
        "triggers": [("api", "", {})],
        "nodes": [
            wait("settle", 2, "days"),
            send(
                "ask",
                text("Oi, {{first_name}}! Como foi sua experiência? Uma avaliação breve nos ajuda muito."),
                buttons=[button("Deixar avaliação", "https://example.com/review", "review")],
            ),
            act("flag", tag("Avaliação solicitada")),
            wait("chase", 5, "days"),
            send("nudge", text("Se tiver um minuto, o link para avaliar continua disponível.")),
        ],
        "edges": chain("settle", "ask", "flag", "chase", "nudge"),
    },
    {
        "slug": "messenger-welcome",
        "name": "Boas-vindas no Messenger",
        "triggers": [("welcome", "messenger", {})],
        "nodes": [
            send(
                "hello",
                text("Oi, {{first_name}}! Obrigada pela mensagem.", "Como posso ajudar?"),
                quick_replies=[
                    quick("buy", "Quero fazer um pedido"),
                    quick("ask", "Tenho uma dúvida"),
                    quick("hours", "Estão abertos?"),
                ],
            ),
            send("order", text("Ótimo! Conte o que procura para eu conferir o estoque.")),
            send("question", text("Pode perguntar. O que deseja saber?")),
            send("hours", text("Abrimos de segunda a sábado, das 9h às 18h.")),
        ],
        "edges": [
            ("hello", "qr:buy", "order"),
            ("hello", "qr:ask", "question"),
            ("hello", "qr:hours", "hours"),
        ],
    },
    {
        "slug": "messenger-quote-request",
        "name": "Coletar dados para orçamento",
        "triggers": [("keyword", "messenger", keyword("orçamento", "quanto", "quote", "estimate", "how much"))],
        "nodes": [
            send("intro", text("Vamos preparar seu orçamento. Responda a três perguntas para encaminhar à equipe.")),
            ask("ask_job", "Qual serviço você precisa?", key="Descrição do serviço", kind="custom_field"),
            ask("ask_where", "Qual é sua cidade ou CEP?", key="CEP", kind="custom_field"),
            ask("ask_email", "Para qual e-mail enviamos o orçamento?", key="email", reply="email"),
            act("flag", tag("Orçamento solicitado"), field("Origem do cadastro", "Messenger")),
            send("done", text("Obrigada! Enviaremos o orçamento em até um dia útil.")),
        ],
        "edges": chain("intro", "ask_job", "ask_where", "ask_email", "flag", "done")
        + [("ask_job", "timeout", "flag"), ("ask_where", "timeout", "flag"), ("ask_email", "timeout", "flag")],
    },
    {
        "slug": "messenger-comment-to-dm",
        "name": "Responder comentário do Facebook em particular",
        "triggers": [("comment", "messenger", comment_on_any("info", "detalhes", "manda", "details", "send"))],
        "nodes": [
            send(
                "dm",
                text(
                    "Oi! Aqui estão os detalhes que você pediu no comentário.",
                    "Se precisar de algo mais, responda por aqui.",
                ),
            ),
            act("flag", tag("Veio de um comentário")),
        ],
        "edges": chain("dm", "flag"),
    },
    {
        "slug": "whatsapp-opening-hours",
        "name": "Informar horário de atendimento",
        "triggers": [("keyword", "whatsapp", keyword("horário", "aberto", "open", "hours", "opening"))],
        "nodes": [
            branch("is_open", window("whatsapp", "inside")),
            send(
                "open_now",
                text(
                    "Estamos abertos. Atendemos de segunda a sexta, das 9h às 18h.",
                    "Pode perguntar. Alguém responderá em breve.",
                ),
            ),
            send(
                "closed",
                text(
                    "Estamos fechados no momento. Atendemos de segunda a sexta, das 9h às 18h.",
                    "Deixe sua pergunta e responderemos assim que possível.",
                ),
            ),
        ],
        "edges": [("is_open", "cond:true", "open_now"), ("is_open", "cond:false", "closed")],
    },
    {
        "slug": "whatsapp-order-status",
        "name": "Consultar um pedido",
        "triggers": [("keyword", "whatsapp", keyword("pedido", "rastreamento", "order", "where is", "tracking"))],
        "nodes": [
            ask("ask_order", "Qual é o número do pedido?", key="Número do pedido", kind="custom_field"),
            act("flag", tag("Consulta de pedido")),
            send("checking", text("Obrigada! A equipe está verificando e vai responder por aqui.")),
            note(
                "advice",
                "Conecte sua loja a uma etapa de requisição externa para consultar automaticamente.",
            ),
        ],
        "edges": chain("ask_order", "flag", "checking") + [("ask_order", "timeout", "flag")],
    },
    {
        "slug": "out-of-hours-reply",
        "name": "Responder fora do horário de atendimento",
        "triggers": [("default_reply", "", {})],
        "nodes": [
            branch("shut", window("instagram", "outside")),
            send(
                "after_hours",
                text("Obrigada pela mensagem! Retornaremos a partir das 9h."),
            ),
            act("flag", tag("Fora do horário de atendimento")),
        ],
        "edges": [("shut", "cond:true", "after_hours"), ("after_hours", "default", "flag")],
    },
    {
        "slug": "collect-an-email-address",
        "name": "Solicitar endereço de e-mail",
        "triggers": [("keyword", "instagram", keyword("inscrever", "lista", "newsletter", "subscribe", "list"))],
        "nodes": [
            branch("already", has_field("email")),
            send("known", text("Você já está na lista com o e-mail {{email}}.")),
            ask("ask_email", "Qual é seu e-mail?", key="email", reply="email"),
            act("subscribe", tag("Boletim por e-mail"), field("Origem do cadastro", "Conversa")),
            send("welcome", text("Você está na lista! Enviaremos um e-mail por mês.")),
        ],
        "edges": [
            ("already", "cond:true", "known"),
            ("already", "cond:false", "ask_email"),
            ("ask_email", "default", "subscribe"),
            ("subscribe", "default", "welcome"),
        ],
    },
    {
        "slug": "waitlist-signup",
        "name": "Inscrição em lista de espera",
        "triggers": [("keyword", "instagram", keyword("lista de espera", "avisar", "waitlist", "notify", "restock"))],
        "nodes": [
            ask(
                "ask_email",
                "Vou avisar quando voltar. Qual é seu e-mail?",
                key="email",
                reply="email",
            ),
            act("join", tag("Lista de espera"), field("Origem do cadastro", "Lista de espera")),
            send("done", text("Você está na lista de espera e receberá o aviso primeiro.")),
        ],
        "edges": chain("ask_email", "join", "done"),
    },
    {
        "slug": "follow-up-an-unanswered-enquiry",
        "name": "Retomar uma conversa sem resposta",
        "triggers": [("api", "", {})],
        "nodes": [
            wait("hold", 2, "days"),
            send(
                "nudge",
                text(
                    "Oi, {{first_name}}! Conseguiu o que precisava?",
                    "Estou por aqui se ainda precisar de ajuda.",
                ),
            ),
            wait("second", 4, "days"),
            send(
                "last",
                text(
                    "Vou encerrar por aqui.",
                    "Responda quando quiser continuar.",
                ),
            ),
            act("flag", tag("Sem resposta")),
        ],
        "edges": chain("hold", "nudge", "second", "last", "flag"),
    },
    {
        "slug": "hand-over-to-a-person",
        "name": "Encaminhar para atendimento humano",
        "triggers": [
            ("keyword", "instagram", keyword("atendente", "humano", "pessoa", "human", "agent", "person", "someone"))
        ],
        "nodes": [
            send("ack", text("Claro! Vou encaminhar você para a equipe.")),
            act("flag", tag("Precisa de atendimento")),
            note(
                "advice",
                "Atribua a conversa à pessoa responsável pelo atendimento. "
                "A etapa de ação também permite enviar uma notificação.",
            ),
        ],
        "edges": chain("ack", "flag"),
    },
    {
        "slug": "feedback-after-a-purchase",
        "name": "Solicitar avaliação após a compra",
        "triggers": [("api", "", {})],
        "nodes": [
            wait("settle", 3, "days"),
            send(
                "ask",
                text("Como foi sua experiência com o pedido, {{first_name}}?"),
                quick_replies=[quick("good", "Tudo certo"), quick("bad", "Tive um problema")],
            ),
            act("happy", tag("Cliente satisfeito")),
            send(
                "review",
                text("Que bom! Uma avaliação breve nos ajuda muito."),
                buttons=[button("Deixar avaliação", "https://example.com/review", "review")],
            ),
            act("unhappy", tag("Precisa de atendimento")),
            send("fix", text("Conte o que aconteceu para podermos ajudar a resolver.")),
        ],
        "edges": [
            ("settle", "default", "ask"),
            ("ask", "qr:good", "happy"),
            ("ask", "qr:bad", "unhappy"),
            ("happy", "default", "review"),
            ("unhappy", "default", "fix"),
        ],
    },
    {
        "slug": "event-reminder",
        "name": "Lembrete de evento",
        "triggers": [("keyword", "telegram", keyword("evento", "aula", "event", "webinar", "class"))],
        "nodes": [
            send(
                "details",
                text("O próximo evento será na quinta-feira, às 19h, on-line e gratuito."),
                buttons=[button("Reservar vaga", "https://example.com/event", "seat")],
            ),
            act("register", tag("Interesse no evento")),
            wait("before", 1, "days"),
            send("remind", text("É amanhã às 19h, {{first_name}}! O link chega uma hora antes.")),
        ],
        "edges": chain("details", "register", "before", "remind"),
    },
    {
        "slug": "first-message-welcome",
        "name": "Receber novos contatos",
        "triggers": [("welcome", "telegram", {})],
        "nodes": [
            send("hello", text("Oi, {{first_name}}! Prazer em conhecer você.", "Este é nosso canal de atendimento.")),
            act("tag_new", tag("Novo contato"), field("Origem do cadastro", "Conversa")),
            wait("hold", 3, "hours"),
            send("offer", text("Se tiver alguma dúvida, pergunte. A equipe também acompanha as mensagens.")),
        ],
        "edges": chain("hello", "tag_new", "hold", "offer"),
    },
]


# ---------------------------------------------------------------------------
# Building and exporting
# ---------------------------------------------------------------------------

#: Nodes are laid out left to right in the order they are written, in two rows,
#: so an imported template opens on a canvas somebody can read rather than on a
#: pile at the origin. The builder never re-lays-out a graph, so this is the
#: layout every importer gets.
COLUMN = 300
ROW = 200
PER_ROW = 5


def positioned(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    placed = []
    for index, node in enumerate(nodes):
        placed.append({**node, "position": {"x": (index % PER_ROW) * COLUMN, "y": (index // PER_ROW) * ROW}})
    return placed


def connection_for(workspace: Workspace, platform: str) -> Any:
    """One scratch connection per platform, so triggers can be bound.

    Binding matters for what comes out the other end. ``_export_trigger`` reads
    the platform off the trigger's **connection**, so an unbound trigger exports
    ``platform: null`` — which SPEC §5 reads as "every platform this trigger type
    supports". A template exported that way carries no ``platform`` requirement,
    so the wizard never asks which account to watch and the flow lands listening
    on all of them. An SMS keyword template would answer Telegram.

    The connection itself never leaves: the exporter writes the platform name
    and drops the id, which is the portable half.
    """
    from apps.channels.models import ChannelConnection, ConnectionStatus

    existing = ChannelConnection.objects.for_workspace(workspace).filter(platform=platform).first()
    if existing is not None:
        return existing
    return ChannelConnection.objects.create(
        workspace=workspace,
        platform=platform,
        external_id=f"template-authoring-{platform}",
        display_name=f"Template authoring ({platform})",
        status=ConnectionStatus.ACTIVE,
    )


def build(workspace: Workspace, spec: dict[str, Any]) -> Flow:
    """One template as a real Flow row, so the real exporter can read it."""
    graph = {
        "schema": 1,
        "nodes": positioned(spec["nodes"]),
        "edges": [
            {
                "id": f"{source}-{handle.replace(':', '-')}-{target}",
                "source": source,
                "sourceHandle": handle,
                "target": target,
            }
            for source, handle, target in spec["edges"]
        ],
    }
    flow = Flow(workspace=workspace, name=spec["name"], folder=FOLDER, status=FlowStatus.DRAFT)
    flow.save()
    FlowVersion(workspace=workspace, flow=flow, version=1, graph_json=graph).save()
    for priority, (trigger_type, platform, config) in enumerate(spec["triggers"]):
        Trigger(
            workspace=workspace,
            flow=flow,
            type=trigger_type,
            config_json=config,
            enabled=True,
            priority=priority * 10,
            # Bound here so the export carries the platform; see connection_for.
            # A type no channel delivers (api, rule) names no platform and stays
            # unbound, which is what those types mean.
            channel_connection=connection_for(workspace, platform) if platform else None,
        ).save()
    return flow


def scratch_workspace() -> Workspace:
    organization = Organization(name="Template authoring")
    organization.save()
    workspace = Workspace(organization=organization, name="Template authoring")
    workspace.save()
    return workspace


class RollbackError(Exception):
    """Raised to undo everything this script wrote."""


def main() -> int:
    directory = ROOT / "flow-templates"
    directory.mkdir(exist_ok=True)
    written: dict[str, str] = {}
    failures: list[str] = []

    try:
        with transaction.atomic():
            workspace = scratch_workspace()
            for spec in TEMPLATES:
                try:
                    flow = build(workspace, spec)
                    document = export_document(flow)
                except Exception as error:  # noqa: BLE001 - reported, not raised
                    failures.append(f"{spec['slug']}: {type(error).__name__}: {error}")
                    continue
                # `serialize`, not json.dumps: it is the canonical form the
                # round-trip test diffs against, and its ensure_ascii=False is
                # why "£39" stays "£39" rather than becoming "\u00a339".
                written[spec["slug"]] = serialize(document)
            raise RollbackError
    except RollbackError:
        pass

    if failures:
        for line in failures:
            print(f"FAILED  {line}")
        return 1

    # Only files this script owns. apps/flows/tests/template_sources.py
    # generates the rest of the directory and gates them byte-for-byte, so a
    # blanket prune here deleted eighteen templates it had never written —
    # from the command the module docstring tells contributors to run.
    owned = {spec["slug"] for spec in TEMPLATES}
    for existing in directory.glob("*.json"):
        if existing.stem in owned and existing.stem not in written:
            existing.unlink()
            print(f"removed {existing.name}")
    for slug, body in written.items():
        (directory / f"{slug}.json").write_text(body)
    print(f"wrote {len(written)} templates to {directory.relative_to(ROOT)}/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
