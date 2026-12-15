#!/usr/bin/env python3
"""
Sync AgentCore resource IDs from the deployed AgentCore stack into meridian/.env.

Run it after every AgentCore deploy (``release_identity.py deploy`` prints it as a next step):

    cd meridian
    python scripts/sync_agentcore_env.py --write

It reads the stack's outputs (``DescribeStacks`` on ``AgentCore-meridianv2-default`` in the
Region of ``AURORA_CLUSTER_ARN``, after checking the credentials are for that account), rebuilds
``meridian_agentcore/agentcore/.cli/deployed-state.json`` from them (``stack_state.record``) and
prints, or writes, the AGENTCORE_* lines. The lines come from the stack, never from the AGENTCORE_*
values already in .env or the shell, so a deploy that replaced the Gateway moves them.
AGENTCORE_GATEWAY_URL is the Gateway of the identity mode in .env (MERIDIAN_AGENTCORE_AUTH).

Both runtimes resolve by name: AGENTCORE_RUNTIME_ARN is MeridianConcierge's and
AGENTCORE_WORKFLOW_RUNTIME_ARN is MeridianWorkflow's.

Printed values are masked (12-digit account ids show as <acct>). Only --write puts the real
values in .env.

Usage:
    python scripts/sync_agentcore_env.py          # print masked lines
    python scripts/sync_agentcore_env.py --write  # write the real values to .env
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

# Allow running from meridian/ root
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import boto3  # noqa: E402
from botocore.exceptions import BotoCoreError, ClientError  # noqa: E402
from dotenv import dotenv_values  # noqa: E402

from backend.agentcore.cli_config import RUNTIME_NAMES  # noqa: E402
from backend.security.redaction import mask_account_ids  # noqa: E402
from scripts.identity_release import settings, stack_state  # noqa: E402
from scripts.provision_service_logins import require_account  # noqa: E402

ENV_PATH = settings.MERIDIAN_DIR / ".env"
MEMORY_NAME = "meridian_session"
RUNTIME_LINES = {"runtime_arn": "AGENTCORE_RUNTIME_ARN",
                 "workflow_runtime_arn": "AGENTCORE_WORKFLOW_RUNTIME_ARN"}


def _entry(node: Any, *keys: str) -> Any:
    for key in keys:
        node = node.get(key) if isinstance(node, Mapping) else None
    return node


def env_lines(resources: Mapping[str, Any], gateway: str, region: str) -> dict[str, str]:
    """The AGENTCORE_* lines for what the stack holds; the URL is ``gateway``'s."""
    url = _entry(resources, "mcp", "gateways", gateway, "gatewayUrl")
    if isinstance(url, str) and url:
        url = url.rstrip("/")
        url = url if url.endswith("/mcp") else f"{url}/mcp"
    candidates = {
        "AGENTCORE_REGION": region,
        **{line: _entry(resources, "runtimes", RUNTIME_NAMES[field], "runtimeArn")
           for field, line in RUNTIME_LINES.items()},
        "AGENTCORE_GATEWAY_URL": url,
        "AGENTCORE_MEMORY_ID": _entry(resources, "memories", MEMORY_NAME, "memoryId"),
    }
    return {key: value for key, value in candidates.items() if isinstance(value, str) and value}


def deployed_resources(env: Mapping[str, str | None]) -> tuple[dict[str, Any], str, str]:
    """Rebuild the CLI state from the stack and return it with the mode's Gateway and Region.

    Raises:
        settings.ReleaseConfigError: When AURORA_CLUSTER_ARN or the identity mode is missing or
            malformed, or the credentials are for another account.
        stack_state.StackStateError: When the stack cannot be read.
    """
    _account, region = settings.deployment_target(env)
    gateway = settings.gateway_logical_name(settings.release_mode(env))
    session = boto3.Session(region_name=region)
    require_account(session.client("sts"), str(env["AURORA_CLUSTER_ARN"]))
    resources = stack_state.record(settings.AGENTCORE_DIR, session.client("cloudformation"))
    return resources, gateway, region


def write_env(env_path: Path, lines: dict[str, str]) -> None:
    """Update or append each KEY=value line in the env file."""
    existing = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
    for key, value in lines.items():
        line = f"{key}={value}"
        if re.search(rf"^{re.escape(key)}=", existing, re.MULTILINE):
            pattern = re.compile(rf"^{re.escape(key)}=.*$", re.MULTILINE)
            existing = pattern.sub(lambda _match, text=line: text, existing)
        else:
            existing = existing.rstrip() + f"\n{line}\n"
    env_path.write_text(existing, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="Append/update AGENTCORE_* keys in meridian/.env with the real, unmasked values",
    )
    args = parser.parse_args()

    env = {**dotenv_values(ENV_PATH), **os.environ}
    try:
        resources, gateway, region = deployed_resources(env)
    except (settings.ReleaseConfigError, stack_state.StackStateError) as exc:
        print(mask_account_ids(f"error: {exc}"), file=sys.stderr)
        return 1
    except (BotoCoreError, ClientError) as exc:
        print(f"error: AWS call failed ({type(exc).__name__}); check AWS_PROFILE and the Region",
              file=sys.stderr)
        return 1
    lines = env_lines(resources, gateway, region)

    print(mask_account_ids(f"# AgentCore stack {resources['stackName']}, Gateway {gateway}"))
    print("# Printed values are masked; --write writes the real values to .env.")
    for key, value in lines.items():
        print(mask_account_ids(f"{key}={value}"))

    if not resources["runtimes"]:
        print("\n# The AgentCore stack does not exist, so there is nothing to sync.",
              file=sys.stderr)
        print("# Deploy it first: docs/AGENTCORE_DEPLOY_RUNBOOK.md", file=sys.stderr)
        return 1

    if args.write:
        write_env(ENV_PATH, lines)
        print(f"\nWrote {len(lines)} keys to {ENV_PATH}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
