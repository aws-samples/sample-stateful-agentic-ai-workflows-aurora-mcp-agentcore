"""Deploy plans shaped like the stack the CDK app synthesizes, for the plan gate's tests.

The resource types, construct paths and logical ids below are the ones in the template that
``@aws/agentcore-cdk`` 1.7.0 synthesizes (``Application/GatewayMeridianAurora`` with its service
role and the catalog target, the holds Lambda's own ``Application/LambdaToolTargetMeridianHolds``
construct, the Cedar engine with its rules and the Runtimes), written the way ``cdk diff`` prints
a path: without the stack name and without a last ``Resource`` part. The ``jwt`` ids are the same
shape with the ``Jwt`` construct id; the hashes are invented. The line layout (``[+] type path
logical-id`` and indented ``[~]`` property lines) matches the live complete-stage plans in
``tests/fixtures/real_plans/``, which CLI 0.31.2 printed with the 0.x paths; no live 1.x plan of
stages 1 to 3 has been seen, so these fixtures do not prove the format there. Property lines in
these fixtures carry no value lines; the live shape is covered by the real plans.
"""

from __future__ import annotations

import re

FAKE_ACCOUNT_IDS = ("123456789012", "111122223333", "999999999999")
FAKE_RESOURCE_SUFFIX = "abcde12345"
FAKE_RESOURCE_SUFFIXES = (FAKE_RESOURCE_SUFFIX,)
FAKE_HASH_LABELS = tuple(f"fixture-{number}" for number in range(32))
STATUS = "\u2728  Number of stacks with differences: 1"
HEADER = "Stack AgentCore-meridianv2-default\nResources"
GATEWAY = "AWS::BedrockAgentCore::Gateway"
IAM_GATEWAY = ("Application/GatewayMeridianAurora", "ApplicationGatewayMeridianAurora")
JWT_GATEWAY = ("Application/GatewayMeridianAuroraJwt", "ApplicationGatewayMeridianAuroraJwt")
HOLDS_LAMBDA = ("Application/LambdaToolTargetMeridianHolds",
                "ApplicationLambdaToolTargetMeridianHolds")
ENGINE = ("Application/PolicyEngineMeridianGovernance", "ApplicationPolicyEngineMeridianGovernance")
RULES = (
    "meridian_read_tools", "meridian_hold_governance", "meridian_booking_governance",
    "meridian_release_governance",
)

CATALOG_PARTS = [("AWS::BedrockAgentCore::GatewayTarget", "Resource/TargetMeridianCatalog")]
HOLDS_TARGET_PARTS = [("AWS::BedrockAgentCore::GatewayTarget", "Resource/TargetMeridianHolds")]
HOLDS_LAMBDA_PARTS = [
    ("AWS::IAM::Role", "Role"),
    ("AWS::IAM::Policy", "Policy"),
    ("AWS::Lambda::Function", "Function"),
    ("AWS::Logs::LogGroup", "Function/LogGroup"),
]
GATEWAY_PARTS = [
    ("AWS::IAM::Role", "Resource/ServiceRole"),
    ("AWS::IAM::Policy", "Resource/ServiceRole/DefaultPolicy"),
    (GATEWAY, "Resource"),
]
ENGINE_ACCESS_PARTS = [("AWS::IAM::Policy", "PolicyEngineAccess")]

CONCIERGE = (
    "[~] AWS::BedrockAgentCore::Runtime Application/RuntimeMeridianConcierge/Runtime/Resource "
    "ApplicationRuntimeMeridianConciergeRuntimeC59BB6EB\n"
    " ├─ [~] AuthorizerConfiguration\n"
    " │   └─ [+] Added: .CustomJWTAuthorizer\n"
    " └─ [~] EnvironmentVariables\n"
    "     └─ [~] .MERIDIAN_AGENTCORE_AUTH\n")


def line(kind: str, resource_type: str, construct: tuple[str, str], part: str = "") -> str:
    """One resource line: ``[kind] type path logical-id`` with a suffix hash."""
    path, logical = construct
    joined = f"{path}/{part}" if part else path
    suffix = re.sub(r"[^A-Za-z0-9]", "", part)
    return f"[{kind}] {resource_type} {joined} {logical}{suffix}9F3A1C2B"


def construct_lines(kind: str, construct: tuple[str, str], *parts: tuple[str, str]) -> list[str]:
    """The lines of a construct's resources, in synthesis order."""
    return [line(kind, resource_type, construct, part) for resource_type, part in parts]


def engine_lines(kind: str) -> list[str]:
    """The Cedar engine and its three rules."""
    path, logical = ENGINE
    lines = [line(kind, "AWS::BedrockAgentCore::PolicyEngine", ENGINE, "Resource")]
    lines += [line(kind, "AWS::BedrockAgentCore::Policy", ENGINE, f"Policy{rule}")
              for rule in RULES]
    return lines


def plan(*blocks: str) -> str:
    """The diff's output: the stack header, the changes, then the CDK CLI's closing line."""
    return HEADER + "\n" + "\n".join(blocks) + "\n" + STATUS


def first_stage(new: tuple[str, str] = JWT_GATEWAY, old: tuple[str, str] | None = IAM_GATEWAY,
                ) -> str:
    """The plan of the first stage: the new Gateway, and the old one's constructs removed."""
    blocks = construct_lines("+", new, *GATEWAY_PARTS, *CATALOG_PARTS) + [CONCIERGE]
    if old is not None:
        blocks += construct_lines("-", old, *GATEWAY_PARTS, *ENGINE_ACCESS_PARTS, *CATALOG_PARTS,
                                  *HOLDS_TARGET_PARTS)
        blocks += construct_lines("-", HOLDS_LAMBDA, *HOLDS_LAMBDA_PARTS)
        blocks += engine_lines("-")
    return plan(*blocks)


def targets_stage(gateway: tuple[str, str] = JWT_GATEWAY) -> str:
    """The plan of the second stage: the holds Lambda, its role and the holds target."""
    return plan(*construct_lines("+", HOLDS_LAMBDA, *HOLDS_LAMBDA_PARTS),
                *construct_lines("+", gateway, *HOLDS_TARGET_PARTS), CONCIERGE)


def governance_stage(gateway: tuple[str, str] = JWT_GATEWAY) -> str:
    """The plan of the third stage: the engine, the rules and the Gateway's association."""
    update = (f"[~] {GATEWAY} {gateway[0]}/Resource {gateway[1]}Resource9F3A1C2B\n"
              " └─ [~] PolicyEngineConfiguration")
    return plan(*engine_lines("+"), *construct_lines("+", gateway, *ENGINE_ACCESS_PARTS), update)


def complete_stage() -> str:
    """The plan of the last stage: both Runtimes learn the engine id."""
    return plan(CONCIERGE)
