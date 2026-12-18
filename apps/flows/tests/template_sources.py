"""The shipped templates, as Python definitions the real exporter turns into JSON.

``flow-templates/*.json`` is checked byte-for-byte against
``serialize(export_document(imported_flow))`` by
:mod:`apps.flows.tests.test_portability_library`. That is a strong guarantee and
an unforgiving one: a hand-written file has to independently rediscover every
convention of :mod:`apps.flows.portability.export` — manifest entries in
first-appearance walk order, an entry keyed by its ref when something addresses
it by id and by its case-folded name otherwise, the ``detail`` a custom field
carries, ``folder`` emitted even when empty, a comment trigger's ``post_ids``
emptied rather than removed. Across a library this size that is a few hundred
hand-maintained manifest rows, each of which must agree with a machine's walk
order.

So the graph and the triggers are written here, where they are readable and
reviewable, and **the envelope is generated**. The exporter is the only thing
that gets the mechanical part right by construction, and using it means the
library cannot drift from the format the importer accepts.

Regenerate with::

    BRIGHTBEAN_REGENERATE_TEMPLATES=1 pytest apps/flows/tests/test_template_library_sources.py

which makes ``flow-templates/*.json`` a build artifact with a staleness gate, the
same arrangement ``static/flows/flow-schema.json`` has with
``export_flow_schema --check``.

**Not** a management command: this needs a database and a throwaway workspace, so
a command shipped to every self-hoster would write rows into *their* database and
files into a source tree they do not have. ``validate_flow_templates`` already
covers the contributor-facing need.
"""

from dataclasses import dataclass, field
from typing import Any

from apps.flows.models import Flow

__all__ = ["DEFINITIONS", "TemplateSource", "build", "definition_for"]


@dataclass(frozen=True)
class TriggerSource:
    """One trigger, as the template means it rather than as a row.

    ``platform`` and not a connection: SPEC §5 makes a null connection mean "all
    connections of a matching platform", and the platform is the half that
    travels. :func:`build` makes whatever connection the platform needs.
    """

    type: str
    platform: str
    config: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TemplateSource:
    """One shipped template, before the exporter has seen it."""

    filename: str
    name: str
    folder: str
    nodes: list[dict[str, Any]]
    edges: list[dict[str, Any]] = field(default_factory=list)
    triggers: list[TriggerSource] = field(default_factory=list)


def build(tenancy: Any, source: TemplateSource) -> Flow:
    """``source`` as a real draft flow with real triggers, in ``tenancy``.

    Through the services the product uses rather than ``objects.create``: a
    definition that only builds by going around the validation the app applies
    is a definition that can describe a flow the app would refuse.
    """
    from apps.flows.services import create_flow, save_draft
    from apps.flows.tests.support import connection_for, graph
    from apps.flows.triggers.services import create_trigger

    workspace = tenancy.workspace
    flow = create_flow(workspace=workspace, name=source.name, folder=source.folder)
    save_draft(flow, graph(list(source.nodes), list(source.edges)))

    connections: dict[str, Any] = {}
    for trigger in source.triggers:
        connection = connections.get(trigger.platform)
        if connection is None:
            connection = connection_for(
                workspace, platform=trigger.platform, external_id=f"{trigger.platform}-template"
            )
            connections[trigger.platform] = connection
        create_trigger(flow, trigger_type=trigger.type, config=dict(trigger.config), connection=connection)
    return flow


def definition_for(filename: str) -> TemplateSource | None:
    """The definition behind a shipped filename, or ``None`` if nothing owns it."""
    return next((source for source in DEFINITIONS if source.filename == filename), None)


# ---------------------------------------------------------------------------
# Shared fragments
# ---------------------------------------------------------------------------


def _node(node_id: str, node_type: str, config: dict[str, Any] | None = None, *, x: int = 0) -> dict[str, Any]:
    from apps.flows.tests.support import node

    return node(node_id, node_type, config, x=x)


def _edge(source: str, handle: str, target: str) -> dict[str, Any]:
    from apps.flows.tests.support import edge

    return edge(source, handle, target)


def _text(*paragraphs: str) -> dict[str, Any]:
    """A ``send_message`` config that is nothing but text blocks."""
    return {"blocks": [{"type": "text", "text": paragraph} for paragraph in paragraphs]}


def _note(node_id: str, text: str, x: int) -> dict[str, Any]:
    """The "replace these before you publish" card every template carries.

    Notes are ``annotation=True``: no routing, no entry-node effect, no
    requirement. They are the only honest way to ship a template full of
    placeholder copy — the alternative is a flow that looks finished and quietly
    points at ``example.com``.
    """
    from apps.flows.tests.support import node

    return node(node_id, "note", {"text": text}, x=x)


# ---------------------------------------------------------------------------
# The definitions
# ---------------------------------------------------------------------------

#: The template that already shipped, written here first and on purpose. If the
#: generator reproduces this file byte for byte, the loop is correct; the
#: alternative is discovering it is not across nineteen files at once.
_COMMENT_TO_DM_LEAD_MAGNET = TemplateSource(
    filename="instagram-comment-to-dm-lead-magnet.json",
    name="Material gratuito por comentário",
    folder="Primeiros passos",
    nodes=[
        _node(
            "deliver",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Obrigada pelo comentário! Aqui está o guia que prometi."},
                    {
                        "type": "card",
                        "title": "Guia inicial",
                        "subtitle": "Tudo em um PDF.",
                        "url_button": {"label": "Abrir guia", "url": "https://example.com/guide"},
                    },
                ],
                "quick_replies": [{"id": "more", "label": "Quero receber mais"}],
            },
            x=0,
        ),
        _node(
            "ask_email",
            "data_collection",
            {
                "question": "Onde posso enviar o próximo? Responda com seu e-mail.",
                "reply_type": "email",
                "target": {"type": "system_field", "key": "email"},
                "retry": {"max": 2, "invalid_text": "Esse e-mail parece inválido. Pode tentar novamente?"},
                "timeout": {"enabled": True, "delay": 2, "unit": "days"},
            },
            x=300,
        ),
        _node("tag_lead", "action", {"actions": [{"verb": "add_tag", "tag": "Material gratuito"}]}, x=600),
        _node("thanks", "send_message", _text("Pronto! Você está na lista. Até logo!"), x=900),
    ],
    edges=[
        _edge("deliver", "qr:more", "ask_email"),
        _edge("ask_email", "default", "tag_lead"),
        _edge("tag_lead", "default", "thanks"),
    ],
    triggers=[
        TriggerSource(
            type="comment",
            platform="instagram",
            config={
                "post_scope": "all",
                "include_keywords": ["guia", "quero", "guide", "send me"],
                "top_level_only": True,
                "public_reply": {"mode": "random", "texts": ["Acabei de enviar!", "Confira seu Direct."]},
                "like_comment": True,
                "once_per_contact_per_post": True,
            },
        )
    ],
)


def _comment(*keywords: str, replies: tuple[str, ...] = (), like: bool = True) -> TriggerSource:
    """A comment trigger on every post, narrowed by keyword.

    ``post_scope: "all"`` and not ``"specific"``: a specific scope exports with
    its ``post_ids`` emptied (the ids are the exporter's own posts), so a
    template shipped that way matches nothing until somebody lists their posts.
    Narrowing to particular posts is a thing the importer does afterwards, and
    the note in each template says so.
    """
    config: dict[str, Any] = {
        "post_scope": "all",
        "include_keywords": list(keywords),
        "top_level_only": True,
        "like_comment": like,
        "once_per_contact_per_post": True,
    }
    if replies:
        config["public_reply"] = {"mode": "random", "texts": list(replies)}
    return TriggerSource(type="comment", platform="instagram", config=config)


def _keyword(*words: str, mode: str = "exact") -> TriggerSource:
    """A keyword trigger. Uppercase single tokens read as instructions in a caption."""
    return TriggerSource(
        type="keyword",
        platform="instagram",
        config={"keywords": [{"text": word, "mode": mode} for word in words]},
    )


def _card(title: str, subtitle: str, label: str, url: str) -> dict[str, Any]:
    """A standalone card block. Note the ``type`` key a gallery card must not have."""
    return {
        "type": "card",
        "title": title,
        "subtitle": subtitle,
        "url_button": {"label": label, "url": url},
    }


def _gallery_card(title: str, subtitle: str, label: str, url: str) -> dict[str, Any]:
    """One card inside a gallery.

    ``gallery_card`` has **no** ``type`` key while ``block_card`` requires one,
    and every object in this schema is closed — so copying a standalone card into
    a gallery is rejected, and the reverse loses the discriminator.

    No ``image``: that one field holds "media library id **or** URL", and
    ``refs.is_uuid`` decides which. A UUID there becomes a ``media`` requirement,
    which is not creatable on import, so the template would stop importing into an
    empty workspace. A template cannot ship artwork; the note says to add it.
    """
    return {"title": title, "subtitle": subtitle, "url_button": {"label": label, "url": url}}


_REPLACE = "Antes de publicar, substitua os links de exemplo, adapte as etiquetas e revise as mensagens."


# ---------------------------------------------------------------------------
# Comment-triggered
# ---------------------------------------------------------------------------

_FOLLOW_TO_UNLOCK = TemplateSource(
    filename="instagram-comment-follow-to-unlock.json",
    name="Siga o perfil para receber o material",
    folder="Crescimento",
    nodes=[
        _node(
            "ask",
            "send_message",
            {
                "blocks": [
                    {
                        "type": "text",
                        "text": (
                            "Oi, {{first_name}}! Preparei este material para quem segue o perfil. "
                            "Siga e toque no botão abaixo para receber."
                        ),
                    }
                ],
                "quick_replies": [
                    {"id": "followed", "label": "Já estou seguindo"},
                    {"id": "later", "label": "Talvez depois"},
                ],
            },
            x=0,
        ),
        _node("check_follow", "instagram_follow", x=300),
        _node(
            "recheck",
            "send_message",
            {
                "blocks": [
                    {
                        "type": "text",
                        "text": "Ainda não consegui confirmar que você segue o perfil. Siga e toque novamente.",
                    }
                ],
                "quick_replies": [{"id": "followed", "label": "Já estou seguindo"}],
            },
            x=600,
        ),
        _node(
            "deliver",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Pronto! Aqui está o seu material. Aproveite!"},
                    _card("Seu material", "O acesso é seu.", "Abrir material", "https://example.com/unlock"),
                ]
            },
            x=900,
        ),
        _node("tag_follower", "action", {"actions": [{"verb": "add_tag", "tag": "Seguidor confirmado"}]}, x=1200),
        _node(
            "later",
            "send_message",
            _text("Tudo bem! Quando quiser receber o material, siga o perfil e volte aqui."),
            x=300,
        ),
        _note(
            "follow_check",
            "O Fluivo consulta o estado de seguidor pela API do Instagram após a confirmação. "
            "A entrega exige a confirmação da Meta. Se a consulta falhar ou a pessoa ainda não seguir o perfil, "
            "ela recebe uma nova oportunidade de confirmar. A etiqueta permite segmentar os seguidores depois.\n\n"
            "Antes de publicar, substitua o link de exemplo, adapte a etiqueta e revise as mensagens.",
            1500,
        ),
    ],
    edges=[
        _edge("ask", "qr:followed", "check_follow"),
        _edge("check_follow", "cond:true", "deliver"),
        _edge("check_follow", "cond:false", "recheck"),
        _edge("check_follow", "error", "recheck"),
        _edge("recheck", "qr:followed", "check_follow"),
        _edge("ask", "qr:later", "later"),
        _edge("deliver", "default", "tag_follower"),
    ],
    triggers=[
        _comment(
            "quero",
            "liberar",
            "manda",
            "unlock",
            "want it",
            "send it",
            replies=("Confira seu Direct!", "Acabei de enviar."),
        )
    ],
)


_LINK_IN_DM = TemplateSource(
    filename="instagram-comment-link-in-dm.json",
    name="Link automático por comentário",
    folder="Conversão",
    nodes=[
        _node(
            "opener",
            "send_message",
            {
                "blocks": [
                    {
                        "type": "text",
                        "text": (
                            "Oi, {{first_name}}! Obrigada pelo comentário. Toque abaixo para receber o link agora."
                        ),
                    }
                ],
                "buttons": [{"id": "send", "label": "Quero o link", "action": "postback"}],
            },
            x=0,
        ),
        _node(
            "link",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Aqui está o link para a página."},
                    _card(
                        "O que você pediu",
                        "Confira os detalhes.",
                        "Abrir link",
                        "https://example.com/link",
                    ),
                ]
            },
            x=300,
        ),
        _note(
            "opening_dm",
            "A interação com a primeira mensagem abre a janela de 24 horas. "
            "O botão permite continuar a conversa. "
            "Se enviar o link direto, uma nova interação ainda será necessária para retomar.\n\n" + _REPLACE,
            600,
        ),
    ],
    edges=[_edge("opener", "btn:send", "link")],
    triggers=[_comment("link", "manda", "informações", "send", "info", replies=("Enviado!", "Confira seu Direct."))],
)


_AFFILIATE_PICKS = TemplateSource(
    filename="instagram-comment-affiliate-picks.json",
    name="Produtos de afiliados por comentário",
    folder="Conversão",
    nodes=[
        _node(
            "picks",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Aqui estão três produtos que uso. Deslize para conferir."},
                    {
                        "type": "gallery",
                        "cards": [
                            _gallery_card(
                                "Primeira indicação", "Uso no dia a dia.", "Ver produto", "https://example.com/pick-one"
                            ),
                            _gallery_card(
                                "Segunda indicação",
                                "Melhor custo-benefício.",
                                "Ver produto",
                                "https://example.com/pick-two",
                            ),
                            _gallery_card(
                                "Terceira indicação",
                                "Vale a pena para uso frequente.",
                                "Ver produto",
                                "https://example.com/pick-three",
                            ),
                        ],
                    },
                ]
            },
            x=0,
        ),
        _node("tag_shopper", "action", {"actions": [{"verb": "add_tag", "tag": "Interesse em afiliados"}]}, x=300),
        _note(
            "disclosure",
            "Identifique os links de afiliados na primeira mensagem, seguindo as regras aplicáveis.\n\n"
            "Adicione suas fotos na galeria, que comporta até dez cartões."
            "\n\n" + _REPLACE,
            600,
        ),
    ],
    edges=[_edge("picks", "default", "tag_shopper")],
    triggers=[_comment("links", "loja", "onde", "shop", "where", replies=("Enviei os links!", "Confira seu Direct."))],
)


_PRODUCT_GALLERY = TemplateSource(
    filename="instagram-comment-product-gallery.json",
    name="Catálogo de produtos no Direct",
    folder="Conversão",
    nodes=[
        _node(
            "lineup",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Confira o catálogo. Tem alguma dúvida?"},
                    {
                        "type": "gallery",
                        "cards": [
                            _gallery_card(
                                "Produto do dia a dia", "O mais vendido.", "Ver", "https://example.com/everyday"
                            ),
                            _gallery_card("Versão premium", "Mais recursos.", "Ver", "https://example.com/upgrade"),
                            _gallery_card("Kit de produtos", "Os dois por menos.", "Ver", "https://example.com/bundle"),
                        ],
                    },
                ],
                "quick_replies": [
                    {"id": "sizing", "label": "Como são os tamanhos?"},
                    {"id": "shipping", "label": "Frete e devoluções"},
                ],
            },
            x=0,
        ),
        _node(
            "sizing",
            "send_message",
            _text("Os tamanhos seguem o padrão. Se estiver entre dois, escolha o maior."),
            x=300,
        ),
        _node(
            "shipping",
            "send_message",
            _text("Frete grátis acima do valor mínimo e até 30 dias para devolução."),
            x=300,
        ),
        _note(
            "two_questions",
            "Troque as respostas rápidas pelas dúvidas mais comuns de seus clientes.\n\n" + _REPLACE,
            600,
        ),
    ],
    edges=[
        _edge("lineup", "qr:sizing", "sizing"),
        _edge("lineup", "qr:shipping", "shipping"),
    ],
    triggers=[
        _comment(
            "catálogo",
            "loja",
            "produtos",
            "lineup",
            "shop",
            "products",
            replies=("Enviei o catálogo!", "Confira seu Direct."),
        )
    ],
)


_REEL_TO_PRODUCT = TemplateSource(
    filename="instagram-comment-reel-to-product.json",
    name="Venda por comentários em Reels",
    folder="Conversão",
    nodes=[
        _node(
            "pitch",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Este é o produto do Reel. Confira!"},
                    _card("Produto do Reel", "Disponível em estoque.", "Comprar", "https://example.com/reel-product"),
                ]
            },
            x=0,
        ),
        _node("tag_interest", "action", {"actions": [{"verb": "add_tag", "tag": "Interesse no Reel"}]}, x=300),
        _note(
            "same_field",
            "O gatilho de comentários também inclui Reels. "
            "Selecione o Reel nas configurações do gatilho "
            "depois de publicá-lo.\n\n" + _REPLACE,
            600,
        ),
    ],
    edges=[_edge("pitch", "default", "tag_interest")],
    triggers=[
        _comment("preço", "quanto", "link", "price", "how much", replies=("Acabei de enviar!", "Confira seu Direct."))
    ],
)


_RSVP = TemplateSource(
    filename="instagram-comment-rsvp.json",
    name="Confirmação de presença por comentário",
    folder="Conversão",
    nodes=[
        _node(
            "confirm",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Presença confirmada, {{first_name}}! Confira os detalhes."},
                    _card(
                        "Reserve seu lugar",
                        "Adicione ao seu calendário.",
                        "Adicionar à agenda",
                        "https://example.com/rsvp",
                    ),
                ]
            },
            x=0,
        ),
        _node("tag_rsvp", "action", {"actions": [{"verb": "add_tag", "tag": "Presença confirmada"}]}, x=300),
        _note(
            "reminders",
            "A etiqueta identifica quem confirmou presença. "
            "O lembrete precisa respeitar a janela de 24 horas "
            "desde a última mensagem do contato.\n\n" + _REPLACE,
            600,
        ),
    ],
    edges=[_edge("confirm", "default", "tag_rsvp")],
    triggers=[
        _comment(
            "vou", "participar", "presença", "join", "rsvp", replies=("Presença confirmada!", "Confira seu Direct.")
        )
    ],
)


# ---------------------------------------------------------------------------
# Default reply
# ---------------------------------------------------------------------------

_AUTORESPONDER = TemplateSource(
    filename="instagram-default-reply-autoresponder.json",
    name="Resposta automática no Direct",
    folder="Engajamento",
    nodes=[
        _node(
            "reply",
            "send_message",
            {
                "blocks": [
                    {
                        "type": "text",
                        "text": (
                            "Oi, {{first_name}}! Obrigada pela mensagem. Escolha uma opção abaixo para continuar."
                        ),
                    }
                ],
                "quick_replies": [
                    {"id": "shop", "label": "Quero comprar"},
                    {"id": "help", "label": "Tenho uma dúvida"},
                    {"id": "human", "label": "Falar com alguém"},
                ],
            },
            x=0,
        ),
        _node(
            "shop",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Confira os produtos. Se quiser uma recomendação, é só pedir."},
                    _card("Loja", "Todos os produtos.", "Ver catálogo", "https://example.com/shop"),
                ]
            },
            x=300,
        ),
        _node("help", "send_message", _text("Pode perguntar! Vou buscar uma resposta."), x=300),
        _node("human", "action", {"actions": [{"verb": "open_conversation"}]}, x=300),
        _node("handoff", "send_message", _text("Uma pessoa da equipe vai atender você. Aguarde um momento."), x=600),
        _note(
            "personalised_not_ai",
            "A saudação usa os dados do contato.\n\n"
            "A resposta padrão é acionada quando nenhum outro gatilho corresponde, até uma vez por contato por dia."
            "\n\n" + _REPLACE,
            900,
        ),
    ],
    edges=[
        _edge("reply", "qr:shop", "shop"),
        _edge("reply", "qr:help", "help"),
        _edge("reply", "qr:human", "human"),
        _edge("human", "default", "handoff"),
    ],
    triggers=[TriggerSource(type="default_reply", platform="instagram", config={})],
)


# ---------------------------------------------------------------------------
# Keyword-triggered
# ---------------------------------------------------------------------------

_LINK_DROP = TemplateSource(
    filename="instagram-keyword-link-drop.json",
    name="Link por palavra-chave no Direct",
    folder="Engajamento",
    nodes=[
        _node(
            "link",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Aqui está o link, {{first_name}}!"},
                    _card("Página solicitada", "Confira os detalhes.", "Abrir", "https://example.com/link"),
                ]
            },
            x=0,
        ),
        _note(
            "one_word",
            "Informe na legenda ou no Story a palavra-chave a enviar no Direct, por exemplo LINK.\n\n" + _REPLACE,
            300,
        ),
    ],
    triggers=[_keyword("LINK", "SITE")],
)


_YOUTUBE = TemplateSource(
    filename="instagram-keyword-youtube-subscribe.json",
    name="Encaminhar para o YouTube",
    folder="Crescimento",
    nodes=[
        _node(
            "send",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "A versão completa está no YouTube. Confira!"},
                    _card(
                        "Assista à versão completa",
                        "Vídeo novo toda semana.",
                        "Assistir",
                        "https://example.com/youtube",
                    ),
                ]
            },
            x=0,
        ),
        _node("tag_viewer", "action", {"actions": [{"verb": "add_tag", "tag": "Público do YouTube"}]}, x=300),
        _note(
            "own_url",
            "Use a URL do seu próprio canal.\n\n" + _REPLACE,
            600,
        ),
    ],
    edges=[_edge("send", "default", "tag_viewer")],
    triggers=[_keyword("VÍDEO", "VIDEO", "ASSISTIR", "WATCH", "YT")],
)


_WHERE_IS_THIS_FROM = TemplateSource(
    filename="instagram-keyword-where-is-this-from.json",
    name="Responder de onde veio o produto",
    folder="Engajamento",
    nodes=[
        _node(
            "answer",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Boa escolha! Aqui está o produto."},
                    _card(
                        "O produto que você viu",
                        "Mesma cor, mesmo tamanho.",
                        "Ver produto",
                        "https://example.com/that-one",
                    ),
                ]
            },
            x=0,
        ),
        _node("tag_question", "action", {"actions": [{"verb": "add_tag", "tag": "Dúvida sobre produto"}]}, x=300),
        _note(
            "not_live_comments",
            "Durante uma live, peça que enviem a palavra-chave pelo Direct. A regra corresponde a palavras inteiras, como ‘onde’ ou ‘link’.\n\n"
            + _REPLACE,
            600,
        ),
    ],
    edges=[_edge("answer", "default", "tag_question")],
    triggers=[_keyword("onde", "link", "where", mode="any_word")],
)


_COURSE_EARLY_ACCESS = TemplateSource(
    filename="instagram-keyword-course-early-access.json",
    name="Acesso antecipado ao lançamento",
    folder="Conversão",
    nodes=[
        _node(
            "pitch",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Abre na quinta-feira, e quem está nesta lista entra primeiro."},
                    _card(
                        "Acesso antecipado", "Entre antes de todos.", "Ver detalhes", "https://example.com/early-access"
                    ),
                ],
                "quick_replies": [{"id": "notify", "label": "Entrar na lista"}],
            },
            x=0,
        ),
        _node("tag_waitlist", "action", {"actions": [{"verb": "add_tag", "tag": "Lista de espera"}]}, x=300),
        _node(
            "confirm",
            "send_message",
            _text("Você está na lista! Aviso quando as inscrições abrirem."),
            x=600,
        ),
        _note(
            "launch_day",
            "A etiqueta identifica a lista de espera. No lançamento, envie avisos apenas aos contatos elegíveis dentro da janela de mensagens.\n\n"
            + _REPLACE,
            900,
        ),
    ],
    edges=[
        _edge("pitch", "qr:notify", "tag_waitlist"),
        _edge("tag_waitlist", "default", "confirm"),
    ],
    triggers=[_keyword("ACESSO", "CURSO", "EARLY", "ACCESS", "COURSE")],
)


_EMAIL_CAPTURE = TemplateSource(
    filename="instagram-keyword-email-capture.json",
    name="Captação de e-mails",
    folder="Crescimento",
    nodes=[
        _node(
            "offer",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Posso enviar por e-mail. Para qual endereço?"},
                    {"type": "text", "text": "Um e-mail por semana. Você pode cancelar quando quiser."},
                ],
                "quick_replies": [
                    {"id": "yes", "label": "Pode enviar"},
                    {"id": "no", "label": "Agora não"},
                ],
            },
            x=0,
        ),
        _node(
            "ask_email",
            "data_collection",
            {
                "question": "Perfeito! Qual é o seu e-mail?",
                "reply_type": "email",
                "target": {"type": "system_field", "key": "email"},
                "retry": {"max": 2, "invalid_text": "Esse e-mail parece inválido. Pode tentar novamente?"},
                "timeout": {"enabled": True, "delay": 6, "unit": "hours"},
            },
            x=300,
        ),
        _node("tag_subscriber", "action", {"actions": [{"verb": "add_tag", "tag": "Lista de e-mails"}]}, x=600),
        _node(
            "deliver",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Pronto! Seu material está aqui."},
                    _card("Seu material", "Acesse também por aqui.", "Abrir", "https://example.com/download"),
                ]
            },
            x=900,
        ),
        _node("declined", "send_message", _text("Tudo bem! O material fica disponível quando quiser."), x=300),
        _note(
            "consent",
            "Mantenha a informação sobre frequência e cancelamento. A etapa registra o e-mail e o consentimento; o envio é configurado na sua ferramenta de e-mail.\n\n"
            + _REPLACE,
            1200,
        ),
    ],
    edges=[
        _edge("offer", "qr:yes", "ask_email"),
        _edge("offer", "qr:no", "declined"),
        _edge("ask_email", "default", "tag_subscriber"),
        _edge("tag_subscriber", "default", "deliver"),
    ],
    triggers=[_keyword("GUIA", "MATERIAL", "GUIDE", "FREEBIE", "EBOOK")],
)


_SMS_LIST = TemplateSource(
    filename="instagram-keyword-sms-list.json",
    name="Captação de contatos por SMS",
    folder="Crescimento",
    nodes=[
        _node(
            "offer",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "As novidades chegam primeiro por SMS. Quer receber?"},
                    {"type": "text", "text": "Algumas mensagens por mês. Responda STOP para cancelar."},
                ],
                "quick_replies": [
                    {"id": "join", "label": "Quero receber SMS"},
                    {"id": "skip", "label": "Não, obrigada"},
                ],
            },
            x=0,
        ),
        _node(
            "ask_phone",
            "data_collection",
            {
                "question": "Qual é seu telefone, com o código do país?",
                "reply_type": "phone",
                "target": {"type": "system_field", "key": "phone"},
                "retry": {"max": 2, "invalid_text": "Telefone inválido. Informe também o código do país."},
                "timeout": {"enabled": True, "delay": 6, "unit": "hours"},
            },
            x=300,
        ),
        _node("tag_sms", "action", {"actions": [{"verb": "add_tag", "tag": "Inscrito por SMS"}]}, x=600),
        _node("confirm", "send_message", _text("Você está na lista! O primeiro SMS chega na próxima novidade."), x=900),
        _node("skip", "send_message", _text("Tudo bem! As novidades também saem por aqui."), x=300),
        _note(
            "consent_and_stop",
            "Mantenha a frequência e a instrução STOP. O número e o consentimento são registrados; configure os envios por SMS para a etiqueta.\n\n"
            + _REPLACE,
            1200,
        ),
    ],
    edges=[
        _edge("offer", "qr:join", "ask_phone"),
        _edge("offer", "qr:skip", "skip"),
        _edge("ask_phone", "default", "tag_sms"),
        _edge("tag_sms", "default", "confirm"),
    ],
    triggers=[_keyword("NOVIDADES", "SMS", "TEXTME", "DROPS")],
)


_DM_TO_SMS = TemplateSource(
    filename="instagram-keyword-dm-to-sms.json",
    name="Continuar a conversa por SMS",
    folder="Crescimento",
    nodes=[
        _node(
            "offer",
            "send_message",
            {
                "blocks": [
                    {
                        "type": "text",
                        "text": (
                            "O Instagram limita as respostas a 24 horas após sua última mensagem. "
                            "Quer continuar por SMS?"
                        ),
                    }
                ],
                "quick_replies": [
                    {"id": "yes", "label": "Sim, por SMS"},
                    {"id": "no", "label": "Continuar aqui"},
                ],
            },
            x=0,
        ),
        _node(
            "ask_phone",
            "data_collection",
            {
                "question": "Qual telefone devo usar? Inclua o código do país.",
                "reply_type": "phone",
                "target": {"type": "system_field", "key": "phone"},
                "retry": {"max": 2, "invalid_text": "Telefone inválido. Informe também o código do país."},
                "timeout": {"enabled": True, "delay": 6, "unit": "hours"},
            },
            x=300,
        ),
        _node(
            "first_text",
            "send_sms",
            {"text": "Sou eu, do Instagram. Responda aqui para continuar. Envie STOP para cancelar."},
            x=600,
        ),
        _node("tag_moved", "action", {"actions": [{"verb": "add_tag", "tag": "Migrou para SMS"}]}, x=900),
        _node(
            "sms_failed",
            "send_message",
            _text("O SMS não foi enviado. Vamos continuar por aqui."),
            x=900,
        ),
        _node("stay", "send_message", _text("Vamos continuar aqui. O que você deseja saber?"), x=300),
        _note(
            "two_channels",
            "Conecte Instagram e SMS antes de publicar. Se faltar conexão ou telefone ou o envio falhar, a conversa continua no Direct.\n\n"
            + _REPLACE,
            1200,
        ),
    ],
    edges=[
        _edge("offer", "qr:yes", "ask_phone"),
        _edge("offer", "qr:no", "stay"),
        _edge("ask_phone", "default", "first_text"),
        _edge("first_text", "default", "tag_moved"),
        _edge("first_text", "error", "sms_failed"),
    ],
    triggers=[_keyword("MENSAGEM", "TEXT", "SMS")],
)


_FAQ_HUB = TemplateSource(
    filename="instagram-keyword-faq-hub.json",
    name="Respostas para dúvidas frequentes",
    folder="Engajamento",
    nodes=[
        _node(
            "hub",
            "send_message",
            {
                "blocks": [{"type": "text", "text": "Oi, {{first_name}}! Veja as dúvidas mais frequentes."}],
                "quick_replies": [
                    {"id": "pricing", "label": "Qual é o preço?"},
                    {"id": "shipping", "label": "Frete"},
                    {"id": "returns", "label": "Devoluções"},
                    {"id": "human", "label": "Outra dúvida"},
                ],
            },
            x=0,
        ),
        _node(
            "pricing",
            "send_message",
            {
                "blocks": [
                    {
                        "type": "text",
                        "text": "Os planos começam em US$ 19 por mês, e o anual custa o equivalente a dez mensalidades.",
                    },
                    _card("Preços", "Compare as opções.", "Comparar planos", "https://example.com/pricing"),
                ]
            },
            x=300,
        ),
        _node(
            "shipping",
            "send_message",
            _text("Enviamos os pedidos em até dois dias úteis. Você recebe o link de rastreamento após o envio."),
            x=300,
        ),
        _node(
            "returns",
            "send_message",
            _text("Você tem 30 dias para devolver. Fale por aqui para receber a etiqueta de devolução."),
            x=300,
        ),
        _node("human", "action", {"actions": [{"verb": "open_conversation"}]}, x=300),
        _node("handoff", "send_message", _text("Uma pessoa da equipe vai atender você em breve."), x=600),
        _note(
            "one_trigger",
            "Configure as palavras-chave que o público realmente usa e adapte as quatro respostas rápidas às dúvidas mais comuns.\n\n"
            + _REPLACE,
            900,
        ),
    ],
    edges=[
        _edge("hub", "qr:pricing", "pricing"),
        _edge("hub", "qr:shipping", "shipping"),
        _edge("hub", "qr:returns", "returns"),
        _edge("hub", "qr:human", "human"),
        _edge("human", "default", "handoff"),
    ],
    triggers=[_keyword("DÚVIDA", "AJUDA", "FAQ", "HELP", "QUESTION", "SUPPORT")],
)


_QUALIFY_QUIZ = TemplateSource(
    filename="instagram-keyword-qualify-quiz.json",
    name="Qualificação com questionário",
    folder="Engajamento",
    nodes=[
        _node(
            "intro",
            "send_message",
            {
                "blocks": [{"type": "text", "text": "Responda a duas perguntas para receber uma indicação."}],
                "quick_replies": [{"id": "start", "label": "Começar"}],
            },
            x=0,
        ),
        _node(
            "stage",
            "send_message",
            {
                "blocks": [{"type": "text", "text": "Em que fase você está?"}],
                "quick_replies": [
                    {"id": "starting", "label": "Começando"},
                    {"id": "growing", "label": "Crescendo"},
                    {"id": "established", "label": "Consolidado"},
                ],
            },
            x=300,
        ),
        _node("tag_starting", "action", {"actions": [{"verb": "add_tag", "tag": "Quiz: começando"}]}, x=600),
        _node("tag_growing", "action", {"actions": [{"verb": "add_tag", "tag": "Quiz: crescendo"}]}, x=600),
        _node("tag_established", "action", {"actions": [{"verb": "add_tag", "tag": "Quiz: consolidado"}]}, x=600),
        _node(
            "offer_starting",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Comece por aqui para alcançar os primeiros resultados."},
                    _card("Plano inicial", "Para quem está começando.", "Ver detalhes", "https://example.com/starter"),
                ]
            },
            x=900,
        ),
        _node(
            "offer_growing",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Você já passou do básico. Esta opção acompanha seu crescimento."},
                    _card(
                        "Plano de crescimento", "Para a próxima etapa.", "Ver detalhes", "https://example.com/growth"
                    ),
                ]
            },
            x=900,
        ),
        _node(
            "offer_established",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Nesta fase, vale conversar diretamente com a equipe."},
                    _card("Fale com a equipe", "Conte o que precisa.", "Agendar conversa", "https://example.com/call"),
                ]
            },
            x=900,
        ),
        _node(
            "ask_email",
            "data_collection",
            {
                "question": "Quer receber os detalhes por e-mail? Informe seu endereço.",
                "reply_type": "email",
                "target": {"type": "system_field", "key": "email"},
                "retry": {"max": 2, "invalid_text": "Esse e-mail parece inválido. Pode tentar novamente?"},
                "timeout": {"enabled": True, "delay": 6, "unit": "hours"},
            },
            x=1200,
        ),
        _node(
            "has_email",
            "condition",
            {"match": "all", "rules": [{"source": "system_field", "key": "email", "op": "has_value"}]},
            x=1500,
        ),
        _node("thanks", "send_message", _text("Pronto! Obrigada por responder."), x=1800),
        _node("no_email", "send_message", _text("Tudo bem! As opções continuam disponíveis."), x=1800),
        _note(
            "tags_are_the_point",
            "As etiquetas segmentam os contatos por fase. A condição final verifica se o e-mail foi informado.\n\n"
            + _REPLACE,
            2100,
        ),
    ],
    edges=[
        _edge("intro", "qr:start", "stage"),
        _edge("stage", "qr:starting", "tag_starting"),
        _edge("stage", "qr:growing", "tag_growing"),
        _edge("stage", "qr:established", "tag_established"),
        _edge("tag_starting", "default", "offer_starting"),
        _edge("tag_growing", "default", "offer_growing"),
        _edge("tag_established", "default", "offer_established"),
        _edge("offer_starting", "default", "ask_email"),
        _edge("offer_growing", "default", "ask_email"),
        _edge("offer_established", "default", "ask_email"),
        _edge("ask_email", "default", "has_email"),
        _edge("ask_email", "timeout", "no_email"),
        _edge("has_email", "cond:true", "thanks"),
        _edge("has_email", "cond:false", "no_email"),
    ],
    triggers=[_keyword("QUIZ", "AJUDA", "HELPME")],
)


# ---------------------------------------------------------------------------
# Story-reply triggered
# ---------------------------------------------------------------------------

_COLLAB_REQUESTS = TemplateSource(
    filename="instagram-story-collab-requests.json",
    name="Pedidos de parceria pelos Stories",
    folder="Crescimento",
    nodes=[
        _node(
            "intro",
            "send_message",
            {
                "blocks": [{"type": "text", "text": "Obrigada por responder! Escolha uma opção para continuar."}],
                "quick_replies": [
                    {"id": "brand", "label": "Sou uma marca"},
                    {"id": "creator", "label": "Sou criador(a)"},
                ],
            },
            x=0,
        ),
        _node(
            "ask_details",
            "data_collection",
            {
                "question": "Conte o nome da marca e o que tem em mente. Uma frase basta.",
                "reply_type": "text",
                "target": {"type": "custom_field", "key": "Resumo da parceria"},
                "retry": {"max": 1, "invalid_text": "Não consegui entender. Pode tentar novamente?"},
                "timeout": {"enabled": True, "delay": 12, "unit": "hours"},
            },
            x=300,
        ),
        _node("tag_collab", "action", {"actions": [{"verb": "add_tag", "tag": "Pedido de parceria"}]}, x=600),
        _node(
            "wrap",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Recebi! Analiso as propostas às sextas-feiras e retorno por aqui."},
                    _card(
                        "Valores e público",
                        "Confira todos os detalhes.",
                        "Ver mídia kit",
                        "https://example.com/media-kit",
                    ),
                ]
            },
            x=900,
        ),
        _node(
            "creator_reply",
            "send_message",
            _text("Adoro parcerias com criadores. Conte sua ideia e respondo por aqui."),
            x=300,
        ),
        _note(
            "one_field",
            "O pedido fica salvo no campo do contato. Mantenha o Story ativo para que as respostas possam acionar o fluxo.\n\n"
            + _REPLACE,
            1200,
        ),
    ],
    edges=[
        _edge("intro", "qr:brand", "ask_details"),
        _edge("intro", "qr:creator", "creator_reply"),
        _edge("ask_details", "default", "tag_collab"),
        _edge("tag_collab", "default", "wrap"),
    ],
    triggers=[
        TriggerSource(
            type="story_reply",
            platform="instagram",
            config={
                "keywords": [
                    {"text": "parceria", "mode": "any_word"},
                    {"text": "collab", "mode": "any_word"},
                    {"text": "partner", "mode": "any_word"},
                    {"text": "work together", "mode": "contains"},
                ]
            },
        )
    ],
)


_LIMITED_TIME_OFFER = TemplateSource(
    filename="instagram-story-limited-time-offer.json",
    name="Oferta por tempo limitado nos Stories",
    folder="Conversão",
    nodes=[
        _node(
            "offer",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Aqui está o código do Story. Válido somente hoje."},
                    _card("Seu código", "Use na finalização da compra.", "Usar agora", "https://example.com/offer"),
                ]
            },
            x=0,
        ),
        _node("tag_offer", "action", {"actions": [{"verb": "add_tag", "tag": "Oferta do Story"}]}, x=300),
        _node("wait", "smart_delay", {"mode": "duration", "duration": {"value": 20, "unit": "hours"}}, x=600),
        _node(
            "nudge",
            "send_message",
            {
                "blocks": [
                    {"type": "text", "text": "Última chance, {{first_name}}! O código vence hoje à noite."},
                    _card("Seu código ainda vale", "Até meia-noite.", "Usar agora", "https://example.com/offer"),
                ]
            },
            x=900,
        ),
        _note(
            "twenty_hours",
            "O lembrete após 20 horas respeita a janela de 24 horas do Instagram. Ajuste a validade da oferta antes de publicar.\n\n"
            + _REPLACE,
            1200,
        ),
    ],
    edges=[
        _edge("offer", "default", "tag_offer"),
        _edge("tag_offer", "default", "wait"),
        _edge("wait", "default", "nudge"),
    ],
    triggers=[
        TriggerSource(
            type="story_reply",
            platform="instagram",
            config={
                "keywords": [
                    {"text": "oferta", "mode": "any_word"},
                    {"text": "cupom", "mode": "any_word"},
                    {"text": "offer", "mode": "any_word"},
                    {"text": "code", "mode": "any_word"},
                    {"text": "deal", "mode": "any_word"},
                ]
            },
        )
    ],
)


DEFINITIONS: tuple[TemplateSource, ...] = (
    _AFFILIATE_PICKS,
    _FOLLOW_TO_UNLOCK,
    _LINK_IN_DM,
    _PRODUCT_GALLERY,
    _REEL_TO_PRODUCT,
    _RSVP,
    _COMMENT_TO_DM_LEAD_MAGNET,
    _AUTORESPONDER,
    _COURSE_EARLY_ACCESS,
    _DM_TO_SMS,
    _EMAIL_CAPTURE,
    _FAQ_HUB,
    _LINK_DROP,
    _QUALIFY_QUIZ,
    _SMS_LIST,
    _WHERE_IS_THIS_FROM,
    _YOUTUBE,
    _COLLAB_REQUESTS,
    _LIMITED_TIME_OFFER,
)
