"""Privileged JSON-stdin interface for preparing and arming campaign handoffs."""

import json
import sys
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from apps.flows.external_campaign_handoff import (
    arm,
    arm_resume,
    inspect,
    prepare,
    prepare_resume,
    resolve,
    send_direct,
    unique_json_fields,
)

MAX_INPUT = 48 * 1024


class Command(BaseCommand):
    help = "Resolve, prepare or arm an external campaign flow execution using privileged JSON stdin."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "operation", choices=("resolve", "prepare", "arm", "prepare_resume", "arm_resume", "inspect", "send_direct")
        )

    def handle(self, *args: Any, **options: Any) -> None:
        raw = sys.stdin.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise CommandError("Entrada excede o limite.")
        try:
            payload = json.loads(raw, object_pairs_hook=unique_json_fields)
            operation = {
                "resolve": resolve,
                "prepare": prepare,
                "arm": arm,
                "prepare_resume": prepare_resume,
                "arm_resume": arm_resume,
                "inspect": inspect,
                "send_direct": send_direct,
            }[options["operation"]]
            result = operation(payload)
        except Exception:  # noqa: BLE001 - privileged CLI boundary must not expose input/provider or DB exception details.
            # Never print the input, raw proof, or recipient/provider diagnostics.
            raise CommandError("Handoff rejeitado. Confira a origem e o contexto.") from None
        self.stdout.write(json.dumps(result, separators=(",", ":")))
