"""Read the deployment's aggregate social funnel report for its own workspace."""

import json
from pathlib import Path
from typing import Any

from django.conf import settings
from django.utils.dateparse import parse_datetime

PERIODS = (
    ("hoje", "Hoje"),
    ("ultimos_7_dias", "7 dias"),
    ("ultimos_30_dias", "30 dias"),
    ("ultimos_90_dias", "90 dias"),
    ("total_disponivel", "Todo o histórico"),
)
DEFAULT_PERIOD = "ultimos_30_dias"
MAX_REPORT_BYTES = 1024 * 1024
STAGES = ("pedidos", "envio_aceito", "interacao", "link_enviado", "pagina_vinculada", "checkout", "compra")
OBSERVATIONS = ("leituras_observadas", "recusas_explicitas_observadas")


def _counts(value: Any, fields: tuple[str, ...]) -> dict[str, int | None]:
    data = value if isinstance(value, dict) else {}
    return {key: data[key] if type(data.get(key)) is int and data[key] >= 0 else None for key in fields}


def _date(value: Any) -> Any:
    try:
        return parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _window(document: Any, period: str) -> dict[str, Any]:
    funnel = document["metricas"]["funil_dm"]
    window = funnel["janelas"][period]
    if not isinstance(window["campanhas"], list):
        raise ValueError("Invalid campaign report.")
    rows = []
    for item in window["campanhas"]:
        if not isinstance(item, dict) or item.get("canal") not in ("Instagram", "Facebook"):
            continue
        name = item.get("nome")
        if not isinstance(name, str) or not name.strip():
            continue
        rows.append(
            {
                "name": name[:300],
                "channel": item["canal"],
                "stages": _counts(item.get("etapas"), STAGES),
                "observations": _counts(item.get("medicao_direct"), OBSERVATIONS),
                "cohort_linked": item.get("coorte_vinculada") is True,
            }
        )
    return {
        "updated_at": _date(funnel.get("atualizado_em")),
        "start": _date(window.get("inicio_inclusivo")),
        "end": _date(window.get("fim_exclusivo")),
        "rows": rows,
    }


def instagram_funnel(workspace_id: Any, period: str) -> dict[str, Any] | None:
    """Return only selected aggregate fields or an explicit unavailable state."""
    path = settings.EXTERNAL_CAMPAIGN_REPORT_PATH
    if (
        not path
        or not settings.EXTERNAL_CAMPAIGN_REPORT_WORKSPACE_ID
        or str(workspace_id) != settings.EXTERNAL_CAMPAIGN_REPORT_WORKSPACE_ID
    ):
        return None
    if period not in dict(PERIODS):
        period = DEFAULT_PERIOD
    context: dict[str, Any] = {"period": period, "periods": PERIODS, "available": False}
    try:
        if not Path(path).is_absolute():
            raise ValueError("Invalid external report path.")
        with Path(path).open("rb") as source:
            raw = source.read(MAX_REPORT_BYTES + 1)
        if len(raw) > MAX_REPORT_BYTES:
            raise ValueError("External report exceeds maximum size.")
        context.update(_window(json.loads(raw), period))
    except (OSError, TypeError, KeyError, ValueError, UnicodeError):
        return context
    context["available"] = True
    return context
