"""Privileged JSON-stdin interface for one migrated Instagram comment reply."""

import json
import sys
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from apps.flows.external_campaign_handoff import unique_json_fields
from apps.flows.external_comment_dispatch import dispatch, inspect_recovery, prepare, recover

MAX_INPUT = 48 * 1024


class Command(BaseCommand):
    help = "Prepare or dispatch an externally selected Instagram comment campaign."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("operation", choices=("prepare", "dispatch", "recover", "inspect_recovery"))

    def handle(self, *args: Any, **options: Any) -> None:
        raw = sys.stdin.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise CommandError("Entrada excede o limite.")
        try:
            payload = json.loads(raw, object_pairs_hook=unique_json_fields)
            operation = {
                "prepare": prepare,
                "dispatch": dispatch,
                "recover": recover,
                "inspect_recovery": inspect_recovery,
            }[options["operation"]]
            result = operation(payload)
        except Exception:  # noqa: BLE001 - privileged CLI boundary must not reveal provider or customer data.
            raise CommandError("Comentário rejeitado. Confira a origem e o contexto.") from None
        self.stdout.write(json.dumps(result, separators=(",", ":")))
