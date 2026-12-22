"""The pre-Phase-7.12 CLI command/flag inventory is a parser compatibility contract."""

from __future__ import annotations

import json
from pathlib import Path

from mip_orchestrator.cli import build_parser

INVENTORY = Path(__file__).with_name("cli_command_inventory.json")


def test_every_cli_command_from_the_recorded_inventory_still_parses() -> None:
    parser = build_parser()
    inventory = json.loads(INVENTORY.read_text())

    for entry in inventory:
        parsed = parser.parse_args(entry["argv"])
        assert parsed.command == entry.get("parsed_command", entry["argv"][0])
