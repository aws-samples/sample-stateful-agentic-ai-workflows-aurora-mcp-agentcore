"""stack_state rebuilds the CLI 0.x ids in the CLI's deployed state from the stack's outputs."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
from pathlib import Path

import botocore.session
import pytest
from botocore.exceptions import ClientError, NoCredentialsError, ParamValidationError
from botocore.stub import Stubber

from scripts import release_identity
from scripts import render_agentcore_config as render_config
from scripts.identity_release import settings, stack_state, stages
from tests import release_support as rs
from tests.aws_recorders import Recorder, client_error

STACK = "AgentCore-meridianv2-default"
STACK_ARN = f"arn:aws:cloudformation:{rs.REGION}:{rs.ACCOUNT}:stack/{STACK}/abc-123"
JWT_GATEWAY = settings.GATEWAY_LOGICAL_NAMES[settings.JWT]
IAM_GATEWAY = settings.GATEWAY_LOGICAL_NAMES[settings.IAM]
FIXTURES = settings.AGENTCORE_DIR / "agentcore" / "cdk" / "test" / "fixtures"
RECORDED_FIXTURE = FIXTURES / "recorded-state.json"
POLICIES = ("meridian_read_tools", "meridian_hold_governance", "meridian_booking_governance",
            "meridian_release_governance", "meridian_traveler_binding")
MISSING = client_error("ValidationError", f"Stack with id {STACK} does not exist", "DescribeStacks")


def exports_for(gateway: str = JWT_GATEWAY, *, holds: bool = True,
                engine: bool = True) -> dict[str, str]:
    """The exports of a deployed stack, built the way the construct names them."""
    found: dict[str, str] = {}

    def put(*parts: str, value: str) -> None:
        found[stack_state.export_name(STACK, *parts)] = value

    for runtime in ("MeridianConcierge", "MeridianWorkflow"):
        put(runtime, "RuntimeId", value=f"{runtime}-id")
        put(runtime, "RuntimeArn", value=f"arn:aws:bedrock-agentcore:{rs.REGION}:{rs.ACCOUNT}:"
                                         f"runtime/{runtime}-id")
        put(runtime, "RoleArn", value=f"arn:aws:iam::{rs.ACCOUNT}:role/{runtime}")
    put("Memory", "meridian_session", "Id", value="memory-id")
    put("Memory", "meridian_session", "Arn", value="memory-arn")
    put("Gateway", gateway, "Id", value=f"{gateway}-id")
    put("Gateway", gateway, "Arn", value=f"{gateway}-arn")
    put("Gateway", gateway, "Url", value=f"https://{gateway}-id.gateway.example/mcp")
    put("GatewayTarget", "MeridianCatalog", "Id", value="catalog-id")
    if holds:
        put("GatewayTarget", "MeridianHolds", "Id", value="holds-id")
    if engine:
        put("PolicyEngine", "MeridianGovernance", "Id", value="engine-id")
        put("PolicyEngine", "MeridianGovernance", "Arn", value="engine-arn")
        for policy in POLICIES:
            put("Policy", "MeridianGovernance", policy, "Id", value=f"{policy}-id")
            put("Policy", "MeridianGovernance", policy, "Arn", value=f"{policy}-arn")
    return found


def cloudformation(exports: dict[str, str] | None = None, failure: Exception | None = None):
    outputs = [{"OutputKey": f"Output{index}", "OutputValue": value, "ExportName": name}
               for index, (name, value) in enumerate((exports or {}).items())]
    outputs.append({"OutputKey": "NotExported", "OutputValue": "ignored"})
    return Recorder(answers={"describe_stacks": {"Stacks": [{"StackName": STACK,
                                                             "Outputs": outputs}]}},
                    failures={"describe_stacks": failure} if failure else None)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A meridian_agentcore folder with the real templates and no render or state."""
    (tmp_path / "agentcore").mkdir()
    for name in (stack_state.SPEC_TEMPLATE, stack_state.TARGETS_TEMPLATE):
        shutil.copy(settings.AGENTCORE_DIR / name, tmp_path / name)
    return tmp_path


def write_state(project: Path, state: dict) -> Path:
    path = project / stack_state.STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")
    return path


def read_state(project: Path) -> dict:
    return json.loads((project / stack_state.STATE_FILE).read_text(encoding="utf-8"))


def stage_of(project: Path, gateway: str = JWT_GATEWAY) -> str:
    return stages.stage_for(stages.deployed_ids(read_state(project), "default", gateway))


class EveryName(dict):
    """Exports that hold every name, recording the names asked for."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[str] = []

    def get(self, key, default=None):  # noqa: ARG002 - the dict signature
        self.asked.append(key)
        return f"value-of-{key}"


def test_the_names_looked_up_are_the_names_the_stack_exports():
    spec = json.loads((FIXTURES / "jwt-spec.json").read_text(encoding="utf-8"))
    exports = EveryName()
    stack_state.resources_from_exports(spec, exports, STACK)
    names = json.loads((FIXTURES / "stack-exports.json").read_text(encoding="utf-8"))
    assert sorted(exports.asked) == sorted(f"{STACK}-{name}" for name in names)


def test_the_cdk_fixture_is_the_state_record_writes_for_a_complete_stack(project):
    """cdk.test.ts checks this file against the CDK's deployed-state schema.

    Every ``agentcore build`` validates the state file with that schema before it synthesizes, so
    a field record leaves out would fail the next stage's plan. Regenerate with
    ``MERIDIAN_UPDATE_FIXTURES=1`` and this test's name in ``-k``.
    """
    write_state(project, {"targets": {"default": {"stackArn": STACK_ARN}}})
    stack_state.record(project, cloudformation(exports_for()))
    state = read_state(project)

    if os.environ.get("MERIDIAN_UPDATE_FIXTURES") == "1":
        RECORDED_FIXTURE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    assert json.loads(RECORDED_FIXTURE.read_text(encoding="utf-8")) == state


def test_names_and_the_stack_follow_the_construct_and_the_cli():
    assert stack_state.export_name(STACK, "Policy", "Governance", "read_tools.v2", "Id") == (
        f"{STACK}-Policy-Governance-read-toolsv2-Id")
    assert stack_state.stack_name("meridianv2", "default") == STACK
    assert stack_state.stack_name("my_project", "my_target") == "AgentCore-my-project-my-target"


def test_both_identity_modes_gateways_are_looked_for_with_the_template_targets():
    template = json.loads((settings.AGENTCORE_DIR / stack_state.SPEC_TEMPLATE).read_text())
    gateways = stack_state.declared_names(template)["agentCoreGateways"]
    assert [gateway["name"] for gateway in gateways] == sorted([IAM_GATEWAY, JWT_GATEWAY])
    for gateway in gateways:
        assert [target["name"] for target in gateway["targets"]] == [
            "MeridianCatalog", settings.HOLDS_TARGET]


def test_a_complete_stack_records_the_0x_entries(project):
    resources = stack_state.record(project, cloudformation(exports_for()))
    assert resources["runtimes"]["MeridianConcierge"] == {
        "runtimeId": "MeridianConcierge-id",
        "runtimeArn": f"arn:aws:bedrock-agentcore:{rs.REGION}:{rs.ACCOUNT}:"
                      "runtime/MeridianConcierge-id",
        "roleArn": f"arn:aws:iam::{rs.ACCOUNT}:role/MeridianConcierge"}
    assert resources["memories"] == {"meridian_session": {"memoryId": "memory-id",
                                                          "memoryArn": "memory-arn"}}
    assert resources["mcp"] == {"gateways": {JWT_GATEWAY: {
        "gatewayId": f"{JWT_GATEWAY}-id", "gatewayArn": f"{JWT_GATEWAY}-arn",
        "gatewayUrl": f"https://{JWT_GATEWAY}-id.gateway.example/mcp",
        "targets": {"MeridianCatalog": {"targetId": "catalog-id"},
                    "MeridianHolds": {"targetId": "holds-id"}}}}}
    assert resources["policyEngines"] == {"MeridianGovernance": {
        "policyEngineId": "engine-id", "policyEngineArn": "engine-arn"}}
    assert sorted(resources["policies"]) == sorted(f"MeridianGovernance/{p}" for p in POLICIES)
    assert resources["stackName"] == STACK
    assert read_state(project)["targets"]["default"]["resources"] == resources
    assert stage_of(project) == stages.COMPLETE


def test_a_state_behind_the_stack_is_repaired_whatever_the_render_holds(project):
    render = json.loads((settings.AGENTCORE_DIR / stack_state.SPEC_TEMPLATE).read_text())
    render["agentCoreGateways"][0]["targets"] = render["agentCoreGateways"][0]["targets"][:1]
    render["policyEngines"] = []
    (project / "agentcore" / "agentcore.json").write_text(json.dumps(render))
    write_state(project, {"targets": {"default": {"resources": {"mcp": {"gateways": {
        JWT_GATEWAY: {"gatewayId": "gw-id", "targets": {}}}}}}}})
    assert stage_of(project) == stages.TARGETS

    stack_state.record(project, cloudformation(exports_for()))

    assert stage_of(project) == stages.COMPLETE
    ids = render_config.deployed_ids(project / stack_state.STATE_FILE, "default", JWT_GATEWAY)
    assert (ids.gateway_id, ids.holds_target_id, ids.policy_engine_id) == (
        f"{JWT_GATEWAY}-id", "holds-id", "engine-id")


def test_a_partly_built_stack_reads_as_its_stage(project):
    stack_state.record(project, cloudformation(exports_for(holds=False, engine=False)))
    assert stage_of(project) == stages.TARGETS
    stack_state.record(project, cloudformation(exports_for(engine=False)))
    assert stage_of(project) == stages.GOVERNANCE


def test_the_iam_gateway_is_recorded_under_its_own_name(project):
    stack_state.record(project, cloudformation(exports_for(IAM_GATEWAY)))
    assert list(read_state(project)["targets"]["default"]["resources"]["mcp"]["gateways"]) == [
        IAM_GATEWAY]
    assert stage_of(project, IAM_GATEWAY) == stages.COMPLETE
    assert stage_of(project, JWT_GATEWAY) == stages.GATEWAY


def test_what_cli_1x_wrote_is_kept_and_its_stack_arn_is_described(project):
    credentials = {"meridian-oauth": {"credentialProviderArn": "provider-arn"}}
    write_state(project, {"version": 1, "targets": {"default": {
        "stackArn": STACK_ARN, "resources": {"credentials": credentials}}}})
    client = cloudformation(exports_for())

    stack_state.record(project, client)

    assert client.args("describe_stacks") == [{"StackName": STACK_ARN}]
    state = read_state(project)
    assert state["version"] == 1
    assert state["targets"]["default"]["stackArn"] == STACK_ARN
    assert state["targets"]["default"]["resources"]["credentials"] == credentials
    assert stage_of(project) == stages.COMPLETE


def test_without_a_saved_arn_the_stack_is_described_by_the_name_the_cli_derives(project):
    client = cloudformation(exports_for())
    stack_state.record(project, client)
    assert client.args("describe_stacks") == [{"StackName": STACK}]


def test_a_missing_stack_clears_stale_ids_and_reads_as_the_first_stage(project):
    write_state(project, {"targets": {"default": {"resources": {
        "mcp": {"gateways": {JWT_GATEWAY: {"gatewayId": "old-gw", "targets": {
            "MeridianHolds": {"targetId": "old-holds"}}}}},
        "policyEngines": {"MeridianGovernance": {"policyEngineId": "old-engine"}},
        "credentials": {"kept": {}}}}}})

    resources = stack_state.record(project, cloudformation(failure=MISSING))

    assert resources["runtimes"] == {} and resources["mcp"] == {"gateways": {}}
    assert read_state(project)["targets"]["default"]["resources"]["credentials"] == {"kept": {}}
    assert stage_of(project) == stages.GATEWAY


def deleted_then(answer: dict | None):
    """CloudFormation that still describes the deleted stack by ARN, and ``answer`` by name."""
    def describe(StackName):  # noqa: N803 - the API's parameter name
        if StackName == STACK_ARN:
            return {"Stacks": [{"StackName": STACK, "StackStatus": "DELETE_COMPLETE"}]}
        if answer is None:
            raise MISSING
        return answer
    return Recorder(answers={"describe_stacks": describe})


def test_a_deleted_stack_still_described_by_its_arn_clears_the_stale_ids(project):
    write_state(project, {"targets": {"default": {"stackArn": STACK_ARN, "resources": {
        "mcp": {"gateways": {JWT_GATEWAY: {"gatewayId": "old-gw"}}}}}}})
    assert stack_state.record(project, deleted_then(None))["runtimes"] == {}
    assert stage_of(project) == stages.GATEWAY


def test_a_stack_built_again_after_a_delete_is_found_by_its_name(project):
    write_state(project, {"targets": {"default": {"stackArn": STACK_ARN}}})
    built_again = cloudformation(exports_for()).answers["describe_stacks"]
    stack_state.record(project, deleted_then(built_again))
    assert stage_of(project) == stages.COMPLETE


@pytest.mark.parametrize("failure", [
    client_error("AccessDenied", "not authorized", "DescribeStacks"),
    client_error("ValidationError", "1 validation error detected", "DescribeStacks"),
    NoCredentialsError(),
])
def test_a_stack_that_cannot_be_read_is_refused_and_the_state_untouched(project, failure):
    path = write_state(project, {"targets": {"default": {"resources": {"stackName": STACK}}}})
    before = path.read_text()
    with pytest.raises(stack_state.StackStateError, match="cannot describe the AgentCore stack"):
        stack_state.record(project, cloudformation(failure=failure))
    assert path.read_text() == before


def test_a_stack_that_exports_no_runtime_is_refused_and_the_state_untouched(project):
    path = write_state(project, {"targets": {"default": {"resources": {"stackName": STACK}}}})
    before = path.read_text()
    with pytest.raises(stack_state.StackStateError, match="exports no Runtime id"):
        stack_state.record(project, cloudformation({}))
    assert path.read_text() == before


def test_an_unreadable_state_file_is_refused(project):
    write_state(project, {})
    (project / stack_state.STATE_FILE).write_text("{not json")
    with pytest.raises(stack_state.StackStateError, match="deployed-state.json cannot be read"):
        stack_state.record(project, cloudformation(exports_for()))


def test_missing_templates_are_refused(tmp_path):
    with pytest.raises(stack_state.StackStateError, match="missing or empty"):
        stack_state.record(tmp_path, cloudformation(exports_for()))


RUNTIME_TYPE = "AWS::BedrockAgentCore::Runtime"
RUNTIMES = {"MeridianConcierge": {"runtimeId": "c"}, "MeridianWorkflow": {"runtimeId": "w"}}


def deployed(*runtimes: tuple[str, str | None]) -> dict:
    """A deployed template with a Runtime resource per (logical id, PlatformVersion) pair."""
    resources = {"ApplicationMemoryMeridianSessionMemoryBAA26222":
                 {"Type": "AWS::BedrockAgentCore::Memory", "Properties": {}}}
    for logical, version in runtimes:
        properties = {"AgentRuntimeName": logical} | (
            {"PlatformVersion": version} if version else {})
        resources[logical] = {"Type": RUNTIME_TYPE, "Properties": properties}
    return {"Resources": resources}


CONCIERGE = "ApplicationRuntimeMeridianConciergeRuntime32E95B2E"
WORKFLOW = "ApplicationRuntimeMeridianWorkflowRuntime8DE7C60A"


@contextlib.contextmanager
def stubbed_template(body: str):
    """A real CloudFormation client that answers GetTemplate with ``body``, checked by the model.

    The pinned botocore checks the stubbed answer against GetTemplate's output shape and decodes a
    JSON body the way it decodes the service's, so the check reads only what a real call returns.
    """
    client = botocore.session.get_session().create_client(
        "cloudformation", region_name=rs.REGION, aws_access_key_id="testing",
        aws_secret_access_key="testing")
    with Stubber(client) as stubber:
        stubber.add_response("get_template", {"TemplateBody": body}, {"StackName": STACK})
        yield client
        stubber.assert_no_pending_responses()


def findings(body: str, runtimes: dict = RUNTIMES) -> list[str]:
    with stubbed_template(body) as client:
        return stack_state.platform_findings(client, {"runtimes": runtimes, "stackName": STACK})


def test_every_runtime_on_v1_in_the_deployed_template_has_no_platform_finding():
    assert findings(json.dumps(deployed((CONCIERGE, "V1"), (WORKFLOW, "V1")))) == []


@pytest.mark.parametrize("version", ["V2", None])
def test_a_runtime_off_v1_in_the_deployed_template_is_a_finding(version):
    found = findings(json.dumps(deployed((CONCIERGE, "V1"), (WORKFLOW, version))))
    assert found == [f"the Runtime {WORKFLOW} has platform version {version!r} in the deployed "
                     "template, not V1; every Runtime stays on V1 until V2 passes a test event"]


def test_a_recorded_runtime_with_no_resource_in_the_deployed_template_is_a_finding():
    found = findings(json.dumps(deployed((CONCIERGE, "V1"))))
    assert found == [f"the deployed template of {STACK} has no Runtime resource for "
                     "MeridianWorkflow, so its platform version cannot be read"]


def test_a_template_that_is_not_json_is_a_finding_not_a_pass():
    found = findings("Resources: {}\n")
    assert found == [f"the deployed template of {STACK} is not JSON, so the Runtimes' platform "
                     "version cannot be read from it"]


def test_no_recorded_runtime_reads_nothing():
    client = Recorder()
    assert stack_state.platform_findings(client, {"runtimes": {}, "stackName": STACK}) == []
    assert client.calls == []


def test_an_unreadable_template_is_raised_for_the_caller_to_report():
    client = Recorder(failures={"get_template": client_error("AccessDenied", "no", "GetTemplate")})
    with pytest.raises(ClientError):
        stack_state.platform_findings(client, {"runtimes": RUNTIMES, "stackName": STACK})


def test_the_pinned_get_agent_runtime_cannot_answer_with_a_platform_version():
    client = botocore.session.get_session().create_client(
        "bedrock-agentcore-control", region_name=rs.REGION, aws_access_key_id="testing",
        aws_secret_access_key="testing")
    with Stubber(client) as stubber, pytest.raises(ParamValidationError, match="platformVersion"):
        stubber.add_response("get_agent_runtime", {"platformVersion": "V1"},
                             {"agentRuntimeId": "c"})


class Session:
    def __init__(self, account: str, client: Recorder) -> None:
        self.sts = Recorder(answers={"get_caller_identity": {"Account": account}})
        self.cloudformation = client

    def client(self, name: str) -> Recorder:
        return {"sts": self.sts, "cloudformation": self.cloudformation}[name]


def record_command(project: Path, account: str, client: Recorder) -> int:
    session = Session(account, client)
    deps = release_identity.Dependencies(
        env={"AURORA_CLUSTER_ARN": f"arn:aws:rds:{rs.REGION}:{rs.ACCOUNT}:cluster:meridian",
             "MERIDIAN_AGENTCORE_AUTH": "jwt"},
        session=lambda region: session, agentcore_dir=project)
    return release_identity.main(["record"], deps)


def test_the_record_command_says_the_stage_the_render_will_build(project, capsys):
    assert record_command(project, rs.ACCOUNT, cloudformation(exports_for(engine=False))) == 0
    out = capsys.readouterr().out
    assert f"The render will build stage {stages.GOVERNANCE} of the {JWT_GATEWAY} Gateway." in out
    assert rs.ACCOUNT not in out


def test_the_record_command_refuses_credentials_for_another_account(project, capsys):
    client = cloudformation(exports_for())
    assert record_command(project, "999999999999", client) == release_identity.EXIT_COULD_NOT_RUN
    assert "credentials are for account" in capsys.readouterr().err
    assert client.calls == []
    assert not (project / stack_state.STATE_FILE).exists()


def test_the_record_command_exits_2_on_a_stack_it_cannot_read(project, capsys):
    client = cloudformation(failure=client_error("AccessDenied", "no", "DescribeStacks"))
    assert record_command(project, rs.ACCOUNT, client) == release_identity.EXIT_COULD_NOT_RUN
    assert "cannot describe the AgentCore stack" in capsys.readouterr().err
