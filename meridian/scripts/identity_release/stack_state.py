"""Record the AgentCore stack's resource ids in the CLI's deployed state, read from its outputs.

AgentCore CLI 0.x wrote every deployed id into ``agentcore/.cli/deployed-state.json``. CLI 1.x
writes only the stack ARN and the credential providers there, and reads ids from the stack's
exports when it needs one; it keeps the entries it does not know when it writes the file, so 0.x
entries left there go stale. The render, the release tool, ``sync_agentcore_env.py`` and the
backend's local fallback read the 0.x entries, so this module rebuilds them from the stack's
outputs: after every ``release_identity.py deploy``, on ``release_identity.py record`` and before
``sync_agentcore_env.py`` reads them.

It looks for every name the unstaged template declares and both identity modes' Gateways, not the
names of the current render, so a state file that is behind the stack (another machine, a deploy
the release tool did not run) is repaired rather than kept at its stage. A stack that does not
exist records nothing, which reads as the first stage.

The ``@aws/agentcore-cdk`` construct names each export ``<stack>-<part>-<part>...``, where a part
has ``_`` written as ``-`` and every character outside ``[A-Za-z0-9:-]`` removed
(``exportName`` in its ``logical-ids.js``); the stack is ``AgentCore-<project>-<target>`` with
``_`` written as ``-`` (``resolveTargetStacks`` in ``target-stacks.js``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from scripts.identity_release import settings

STATE_FILE = Path("agentcore") / ".cli" / "deployed-state.json"
SPEC_TEMPLATE = Path("agentcore") / "agentcore.template.json"
TARGETS_TEMPLATE = Path("agentcore") / "aws-targets.template.json"
RECORDED_KEYS = ("runtimes", "memories", "mcp", "policyEngines", "policies", "stackName")
PLATFORM_VERSION = "V1"
RUNTIME_TYPE = "AWS::BedrockAgentCore::Runtime"
_STRIPPED = re.compile(r"[^A-Za-z0-9:-]")


class StackStateError(RuntimeError):
    """The stack or the state file cannot be read, or the stack lacks an id it must export."""


def export_name(*parts: str) -> str:
    """The export name the construct gives ``parts``, the stack name first."""
    return "-".join(_STRIPPED.sub("", part.replace("_", "-")) for part in parts)


def stack_name(project: str, target: str) -> str:
    """The stack the CLI deploys for ``target``: ``AgentCore-<project>-<target>``."""
    return f"AgentCore-{project.replace('_', '-')}-{target.replace('_', '-')}"


def _missing_stack(error: ClientError) -> bool:
    detail = error.response.get("Error", {})
    return detail.get("Code") == "ValidationError" and "does not exist" in detail.get("Message", "")


def stack_exports(cloudformation: Any, name: str) -> dict[str, str] | None:
    """The stack's outputs keyed by export name; None when the stack does not exist.

    A deleted stack is still described by its ARN, as ``DELETE_COMPLETE``, and does not exist.

    Raises:
        StackStateError: When the stack cannot be described for any other reason.
    """
    try:
        stacks = cloudformation.describe_stacks(StackName=name)["Stacks"]
    except ClientError as error:
        if _missing_stack(error):
            return None
        raise StackStateError(
            f"cannot describe the AgentCore stack {name} ({type(error).__name__}); check the "
            "Region and the credentials") from error
    except BotoCoreError as error:
        raise StackStateError(
            f"cannot describe the AgentCore stack {name} ({type(error).__name__}); check the "
            "Region and the credentials") from error
    if stacks[0].get("StackStatus") == "DELETE_COMPLETE":
        return None
    return {output["ExportName"]: output["OutputValue"]
            for output in stacks[0].get("Outputs", []) if output.get("ExportName")}


def _found(exports: Mapping[str, str], stack: str, *parts: str) -> str | None:
    return exports.get(export_name(stack, *parts))


def _runtimes(spec: Mapping[str, Any], exports: Mapping[str, str], stack: str) -> dict[str, Any]:
    recorded = {}
    for runtime in spec.get("runtimes", []):
        name = runtime["name"]
        ids = {"runtimeId": _found(exports, stack, name, "RuntimeId"),
               "runtimeArn": _found(exports, stack, name, "RuntimeArn"),
               "roleArn": _found(exports, stack, name, "RoleArn")}
        if ids["runtimeId"]:
            recorded[name] = ids
    return recorded


def _memories(spec: Mapping[str, Any], exports: Mapping[str, str], stack: str) -> dict[str, Any]:
    recorded = {}
    for memory in spec.get("memories", []):
        name = memory["name"]
        memory_id = _found(exports, stack, "Memory", name, "Id")
        if memory_id:
            recorded[name] = {"memoryId": memory_id,
                              "memoryArn": _found(exports, stack, "Memory", name, "Arn")}
    return recorded


def _gateways(spec: Mapping[str, Any], exports: Mapping[str, str], stack: str) -> dict[str, Any]:
    recorded = {}
    for gateway in spec.get("agentCoreGateways", []):
        name = gateway["name"]
        gateway_id = _found(exports, stack, "Gateway", name, "Id")
        if not gateway_id:
            continue
        targets = {}
        for target in gateway.get("targets", []):
            target_id = _found(exports, stack, "GatewayTarget", target["name"], "Id")
            if target_id:
                targets[target["name"]] = {"targetId": target_id}
        recorded[name] = {"gatewayId": gateway_id,
                          "gatewayArn": _found(exports, stack, "Gateway", name, "Arn"),
                          "gatewayUrl": _found(exports, stack, "Gateway", name, "Url"),
                          "targets": targets}
    return recorded


def _engines(spec: Mapping[str, Any], exports: Mapping[str, str],
             stack: str) -> tuple[dict[str, Any], dict[str, Any]]:
    engines, policies = {}, {}
    for engine in spec.get("policyEngines", []):
        name = engine["name"]
        engine_id = _found(exports, stack, "PolicyEngine", name, "Id")
        if not engine_id:
            continue
        engines[name] = {"policyEngineId": engine_id,
                         "policyEngineArn": _found(exports, stack, "PolicyEngine", name, "Arn")}
        for policy in engine.get("policies", []):
            policy_id = _found(exports, stack, "Policy", name, policy["name"], "Id")
            if policy_id:
                policies[f"{name}/{policy['name']}"] = {
                    "policyId": policy_id,
                    "policyArn": _found(exports, stack, "Policy", name, policy["name"], "Arn"),
                    "engineName": name}
    return engines, policies


def resources_from_exports(spec: Mapping[str, Any], exports: Mapping[str, str],
                           stack: str) -> dict[str, Any]:
    """The 0.x ``resources`` entries for what ``spec`` declares and the stack exports."""
    engines, policies = _engines(spec, exports, stack)
    return {"runtimes": _runtimes(spec, exports, stack),
            "memories": _memories(spec, exports, stack),
            "mcp": {"gateways": _gateways(spec, exports, stack)},
            "policyEngines": engines,
            "policies": policies,
            "stackName": stack}


def merged_state(state: Mapping[str, Any], target: str,
                 resources: Mapping[str, Any]) -> dict[str, Any]:
    """``state`` with the target's recorded entries replaced and every other entry kept."""
    targets = dict(state.get("targets") or {})
    entry = dict(targets.get(target) or {})
    kept = {key: value for key, value in (entry.get("resources") or {}).items()
            if key not in RECORDED_KEYS}
    entry["resources"] = {**kept, **resources}
    targets[target] = entry
    return {**state, "targets": targets}


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError) as error:
        raise StackStateError(
            f"{path.name} cannot be read ({type(error).__name__}); restore it before deploying "
            "again") from error


def declared_names(template: Mapping[str, Any]) -> dict[str, Any]:
    """The names to look for: the template's, with its Gateway as each identity mode's Gateway."""
    targets = [target for gateway in template.get("agentCoreGateways", [])
               for target in gateway.get("targets", [])]
    gateways = [{"name": name, "targets": targets}
                for name in sorted(set(settings.GATEWAY_LOGICAL_NAMES.values()))]
    return {**template, "agentCoreGateways": gateways}


def _stack_reference(state: Mapping[str, Any], target: str, name: str) -> str:
    """The stack ARN the CLI saved for ``target``, else the stack name it derives."""
    entry = (state.get("targets") or {}).get(target) or {}
    arn = entry.get("stackArn") if isinstance(entry, Mapping) else None
    return arn if isinstance(arn, str) and arn.startswith("arn:") else name


def record(project_dir: Path, cloudformation: Any) -> dict[str, Any]:
    """Rebuild the 0.x entries in the CLI's deployed state from the stack's outputs.

    Reads the names from the unstaged ``agentcore.template.json`` and the target from
    ``aws-targets.template.json`` under ``project_dir`` (``meridian_agentcore``), describes the
    stack and writes the state file back with every other entry kept.

    Returns:
        The recorded ``resources`` entries.

    Raises:
        StackStateError: When a file or the stack cannot be read, or a stack that exists exports
            no Runtime id.
    """
    template = _read(project_dir / SPEC_TEMPLATE)
    targets = _read(project_dir / TARGETS_TEMPLATE)
    if not isinstance(template, Mapping) or not template.get("name") or not isinstance(
            targets, list) or not targets:
        raise StackStateError(f"{SPEC_TEMPLATE} or {TARGETS_TEMPLATE} is missing or empty under "
                              f"{project_dir}")
    target = targets[0]["name"]
    stack = stack_name(template["name"], target)
    path = project_dir / STATE_FILE
    state = _read(path)
    state = state if isinstance(state, Mapping) else {}
    reference = _stack_reference(state, target, stack)
    exports = stack_exports(cloudformation, reference)
    if exports is None and reference != stack:
        # The saved ARN's stack was deleted; another with the same name may have been deployed.
        exports = stack_exports(cloudformation, stack)
    resources = resources_from_exports(declared_names(template), exports or {}, stack)
    if exports is not None and not resources["runtimes"]:
        raise StackStateError(f"the stack {stack} exports no Runtime id: it is not a stack the "
                              "AgentCore CLI 1.x deployed")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(merged_state(state, target, resources), indent=2) + "\n",
                    encoding="utf-8")
    return resources


def platform_findings(cloudformation: Any, resources: Mapping[str, Any]) -> list[str]:
    """Each Runtime whose deployed template does not set ``PlatformVersion`` to ``V1``.

    ``GetAgentRuntime`` cannot answer: the pinned botocore's model has no ``platformVersion``, so
    the client drops the field even when the service sends it. The stack's deployed template holds
    the setting CloudFormation applied, and the runbook reads it there too. boto3 decodes a JSON
    template into a dict; a body it leaves as text cannot be read, which is a finding, as is a
    recorded Runtime with no Runtime resource in the template, so neither passes unread.

    Raises:
        ClientError, BotoCoreError: When the template cannot be read; the caller reports it.
    """
    names = sorted(resources.get("runtimes") or {})
    if not names:
        return []
    stack = resources["stackName"]
    template = cloudformation.get_template(StackName=stack)["TemplateBody"]
    if not isinstance(template, Mapping):
        return [f"the deployed template of {stack} is not JSON, so the Runtimes' platform version "
                "cannot be read from it"]
    declared = {logical: (resource.get("Properties") or {}).get("PlatformVersion")
                for logical, resource in (template.get("Resources") or {}).items()
                if resource.get("Type") == RUNTIME_TYPE}
    found = [f"the deployed template of {stack} has no Runtime resource for {name}, so its "
             "platform version cannot be read"
             for name in names if not any(name in logical for logical in declared)]
    found += [f"the Runtime {logical} has platform version {version!r} in the deployed template, "
              f"not {PLATFORM_VERSION}; every Runtime stays on {PLATFORM_VERSION} until V2 passes "
              "a test event"
              for logical, version in sorted(declared.items()) if version != PLATFORM_VERSION]
    return found
