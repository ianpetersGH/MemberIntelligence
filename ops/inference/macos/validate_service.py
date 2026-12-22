#!/usr/bin/env python3
"""Validate the narrow native macOS llama-server launchd definition."""

from __future__ import annotations

import argparse
import ipaddress
import plistlib
import re
import sys
from pathlib import Path
from typing import Any

LABEL = "org.memberintelligence.llama-server"
SERVICE_USER = "_mipinference"
PLACEHOLDERS = frozenset(
    {
        "@LLAMA_SERVER_PATH@",
        "@MODEL_FILE_PATH@",
        "@PRIVATE_BIND_ADDRESS@",
        "@PORT@",
        "@TLS_CERTIFICATE_PATH@",
        "@TLS_PRIVATE_KEY_PATH@",
        "@API_TOKEN_FILE_PATH@",
    }
)
PAIR_FLAGS = (
    "--model",
    "--host",
    "--port",
    "--ssl-cert-file",
    "--ssl-key-file",
    "--api-key-file",
)
FIXED_FLAGS = ("--no-webui", "--no-slots", "--no-cache-prompt", "--offline", "--log-disable")
FORBIDDEN_FLAGS = frozenset(
    {
        "--alias",
        "--api-key",
        "--hf-repo",
        "--metrics",
        "--model-alias",
        "--model-url",
        "--models-dir",
        "--rpc",
        "--slots",
        "--webui",
    }
)
_PLACEHOLDER_PATTERN = re.compile(r"@[A-Z][A-Z0-9_]*@")
_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for key, child in value.items() for text in [*_strings(key), *_strings(child)]]
    if isinstance(value, list):
        return [text for child in value for text in _strings(child)]
    return []


def _argument_values(arguments: list[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for flag in PAIR_FLAGS:
        indexes = [index for index, value in enumerate(arguments) if value == flag]
        if len(indexes) != 1:
            continue
        index = indexes[0]
        if index + 1 < len(arguments):
            values[flag] = arguments[index + 1]
    return values


def _validate_private_address(value: str) -> str | None:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return "--host must be one literal private interface address"
    if not any(address in network for network in _PRIVATE_NETWORKS):
        return "--host must be an RFC1918 or unique-local private address"
    return None


def validate(path: Path, *, rendered: bool) -> list[str]:
    errors: list[str] = []
    try:
        document = plistlib.loads(path.read_bytes())
    except (OSError, plistlib.InvalidFileException) as error:
        return [f"invalid plist: {type(error).__name__}"]
    if not isinstance(document, dict):
        return ["plist root must be a dictionary"]

    expected_scalars = {
        "Label": LABEL,
        "UserName": SERVICE_USER,
        "WorkingDirectory": "/var/empty",
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "ProcessType": "Background",
        "Umask": 0o077,
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": "/dev/null",
    }
    for key, expected in expected_scalars.items():
        if document.get(key) != expected:
            errors.append(f"{key} must equal {expected!r}")
    if "EnvironmentVariables" in document:
        errors.append("EnvironmentVariables is forbidden; credentials must come from files")

    raw_arguments = document.get("ProgramArguments")
    if not isinstance(raw_arguments, list) or not all(
        isinstance(argument, str) for argument in raw_arguments
    ):
        errors.append("ProgramArguments must be an array of strings")
        arguments: list[str] = []
    else:
        arguments = raw_arguments
    if len(arguments) != 18:
        errors.append("ProgramArguments must contain only the one-model service arguments")
    if arguments:
        if arguments[0].startswith("-"):
            errors.append("ProgramArguments[0] must be the llama-server executable path")
        errors.extend(
            f"{flag} must occur exactly once" for flag in PAIR_FLAGS if arguments.count(flag) != 1
        )
        errors.extend(
            f"{flag} must occur exactly once" for flag in FIXED_FLAGS if arguments.count(flag) != 1
        )
        forbidden = sorted(FORBIDDEN_FLAGS.intersection(arguments))
        if forbidden:
            errors.append(f"forbidden arguments: {', '.join(forbidden)}")

    values = _argument_values(arguments)
    if rendered:
        leftovers = sorted(
            {
                match.group(0)
                for text in _strings(document)
                for match in _PLACEHOLDER_PATTERN.finditer(text)
            }
        )
        if leftovers:
            errors.append(f"unresolved placeholders: {', '.join(leftovers)}")
        path_values = [
            arguments[0] if arguments else "",
            *(values.get(flag, "") for flag in PAIR_FLAGS if flag not in {"--host", "--port"}),
        ]
        errors.extend(
            f"service file paths must be absolute: {value}"
            for value in path_values
            if value and not value.startswith("/")
        )
        host_error = _validate_private_address(values.get("--host", ""))
        if host_error:
            errors.append(host_error)
        port = values.get("--port", "")
        if not port.isdecimal() or not 1024 <= int(port) <= 65535:
            errors.append("--port must be an unprivileged TCP port")
    else:
        found = {text for text in _strings(document) if text in PLACEHOLDERS}
        if found != PLACEHOLDERS:
            missing = ", ".join(sorted(PLACEHOLDERS - found))
            errors.append(f"template placeholders are incomplete: {missing}")
        expected_values = {
            "--model": "@MODEL_FILE_PATH@",
            "--host": "@PRIVATE_BIND_ADDRESS@",
            "--port": "@PORT@",
            "--ssl-cert-file": "@TLS_CERTIFICATE_PATH@",
            "--ssl-key-file": "@TLS_PRIVATE_KEY_PATH@",
            "--api-key-file": "@API_TOKEN_FILE_PATH@",
        }
        if arguments and arguments[0] != "@LLAMA_SERVER_PATH@":
            errors.append("template executable placeholder is misplaced")
        errors.extend(
            f"template value for {flag} must be {expected}"
            for flag, expected in expected_values.items()
            if values.get(flag) != expected
        )

    joined = "\n".join(_strings(document))
    errors.extend(
        f"embedded sensitive material marker is forbidden: {marker}"
        for marker in ("-----BEGIN", "Authorization: Bearer", "PRIVATE KEY")
        if marker in joined
    )
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plist", type=Path)
    parser.add_argument(
        "--rendered",
        action="store_true",
        help="also require resolved absolute paths and a literal private bind address",
    )
    args = parser.parse_args(argv)
    errors = validate(args.plist, rendered=args.rendered)
    if errors:
        for error in errors:
            print(f"service validation failed: {error}", file=sys.stderr)
        return 1
    print(f"service validation passed: {args.plist}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
