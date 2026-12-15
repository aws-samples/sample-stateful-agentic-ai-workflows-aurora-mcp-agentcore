"""sync_agentcore_env writes the stack's ids, both runtime ARNs, never .env's own old values."""

import pytest

from scripts import sync_agentcore_env as sync

CONCIERGE = "arn:aws:bedrock-agentcore:us-east-1:1:runtime/cc"
WORKFLOW = "arn:aws:bedrock-agentcore:us-east-1:1:runtime/wf"
JWT_GATEWAY = "meridian-aurora-jwt"
NEW_URL = "https://gw-new.gateway.bedrock-agentcore.us-east-1.amazonaws.com/mcp"
OLD_URL = "https://gw-old.gateway.bedrock-agentcore.us-east-1.amazonaws.com/mcp"


def resources(**gateways):
    return {"stackName": "AgentCore-meridianv2-default",
            "runtimes": {"MeridianConcierge": {"runtimeArn": CONCIERGE},
                         "MeridianWorkflow": {"runtimeArn": WORKFLOW}},
            "memories": {"meridian_session": {"memoryId": "mem-1"}},
            "mcp": {"gateways": {name: {"gatewayUrl": url} for name, url in gateways.items()}}}


def test_the_lines_are_the_stack_ids_and_the_mode_gateway_url():
    found = resources(**{JWT_GATEWAY: NEW_URL, "meridian-aurora": OLD_URL})
    assert sync.env_lines(found, JWT_GATEWAY, "us-east-1") == {
        "AGENTCORE_REGION": "us-east-1", "AGENTCORE_RUNTIME_ARN": CONCIERGE,
        "AGENTCORE_WORKFLOW_RUNTIME_ARN": WORKFLOW, "AGENTCORE_GATEWAY_URL": NEW_URL,
        "AGENTCORE_MEMORY_ID": "mem-1"}


def test_a_gateway_url_gets_the_mcp_path_and_absent_values_are_not_lines():
    found = {"runtimes": {"MeridianConcierge": {"runtimeArn": CONCIERGE}},
             "mcp": {"gateways": {JWT_GATEWAY: {"gatewayUrl": NEW_URL.removesuffix("/mcp") + "/"}}}}
    assert sync.env_lines(found, JWT_GATEWAY, "us-east-1") == {
        "AGENTCORE_REGION": "us-east-1", "AGENTCORE_RUNTIME_ARN": CONCIERGE,
        "AGENTCORE_GATEWAY_URL": NEW_URL}


def test_writing_the_workflow_arn_keeps_the_concierge_arn(tmp_path):
    env = tmp_path / ".env"
    env.write_text(f"OTHER=1\nAGENTCORE_RUNTIME_ARN={CONCIERGE}\n")
    sync.write_env(env, {"AGENTCORE_WORKFLOW_RUNTIME_ARN": WORKFLOW})
    assert env.read_text() == (
        f"OTHER=1\nAGENTCORE_RUNTIME_ARN={CONCIERGE}\nAGENTCORE_WORKFLOW_RUNTIME_ARN={WORKFLOW}\n")
    sync.write_env(env, {"AGENTCORE_RUNTIME_ARN": "arn:new"})
    assert "AGENTCORE_RUNTIME_ARN=arn:new\n" in env.read_text()
    assert f"AGENTCORE_WORKFLOW_RUNTIME_ARN={WORKFLOW}\n" in env.read_text()


def run_main(monkeypatch, argv, found, gateway=JWT_GATEWAY, env_path=None):
    monkeypatch.setattr(sync, "deployed_resources", lambda env: (found, gateway, "us-east-1"))
    if env_path is not None:
        monkeypatch.setattr(sync, "ENV_PATH", env_path)
    monkeypatch.setattr(sync.sys, "argv", ["sync_agentcore_env.py", *argv])
    return sync.main()


def test_a_replaced_gateway_moves_the_url_already_in_env(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text(f"AGENTCORE_GATEWAY_URL={OLD_URL}\n")
    monkeypatch.setenv("AGENTCORE_GATEWAY_URL", OLD_URL)
    assert run_main(monkeypatch, ["--write"], resources(**{JWT_GATEWAY: NEW_URL}),
                    env_path=env) == 0
    assert f"AGENTCORE_GATEWAY_URL={NEW_URL}\n" in env.read_text()
    assert OLD_URL not in env.read_text()


def test_no_stack_writes_nothing_and_exits_1(monkeypatch, tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_text("OTHER=1\n")
    empty = {"stackName": "AgentCore-meridianv2-default", "runtimes": {}, "memories": {},
             "mcp": {"gateways": {}}, "policyEngines": {}, "policies": {}}
    assert run_main(monkeypatch, ["--write"], empty, env_path=env) == 1
    assert env.read_text() == "OTHER=1\n"
    assert "does not exist" in capsys.readouterr().err


def test_a_stack_that_cannot_be_read_exits_1_with_the_reason(monkeypatch, capsys):
    def refuse(env):
        raise sync.stack_state.StackStateError("cannot describe the AgentCore stack X")
    monkeypatch.setattr(sync, "deployed_resources", refuse)
    monkeypatch.setattr(sync.sys, "argv", ["sync_agentcore_env.py"])
    assert sync.main() == 1
    assert "cannot describe the AgentCore stack" in capsys.readouterr().err


ACCOUNT = "123456789012"


def test_printed_lines_hide_the_account_id(monkeypatch, capsys):
    arn = f"arn:aws:bedrock-agentcore:us-east-1:{ACCOUNT}:runtime/cc"
    found = resources(**{JWT_GATEWAY: f"https://{ACCOUNT}.example/mcp"})
    found["runtimes"]["MeridianConcierge"]["runtimeArn"] = arn
    assert run_main(monkeypatch, [], found) == 0
    out = capsys.readouterr().out
    assert ACCOUNT not in out
    assert "Printed values are masked; --write writes the real values" in out
    assert "AGENTCORE_RUNTIME_ARN=arn:aws:bedrock-agentcore:us-east-1:<acct>:runtime/cc" in out


def test_the_gateway_token_option_is_gone(monkeypatch):
    monkeypatch.setattr(sync.sys, "argv", ["sync_agentcore_env.py", "--fetch-gateway-token"])
    with pytest.raises(SystemExit) as exit_info:
        sync.main()
    assert exit_info.value.code == 2


@pytest.mark.parametrize("stale", ["# AGENTCORE_REGION=us-west-2\n", "X_AGENTCORE_REGION=old\n"])
def test_a_commented_or_suffixed_key_gets_the_real_line_appended(tmp_path, stale):
    env = tmp_path / ".env"
    env.write_text(stale)
    sync.write_env(env, {"AGENTCORE_REGION": "us-east-1"})
    assert env.read_text() == f"{stale}AGENTCORE_REGION=us-east-1\n"


def test_an_active_line_is_replaced_in_place(tmp_path):
    env = tmp_path / ".env"
    env.write_text("A=1\nAGENTCORE_REGION=old\nB=2\n")
    sync.write_env(env, {"AGENTCORE_REGION": "us-east-1"})
    assert env.read_text() == "A=1\nAGENTCORE_REGION=us-east-1\nB=2\n"


def test_a_backslash_in_a_value_survives_a_replace(tmp_path):
    env = tmp_path / ".env"
    env.write_text("AGENTCORE_RUNTIME_NAME=old\n")
    sync.write_env(env, {"AGENTCORE_RUNTIME_NAME": r"a\1b\n"})
    assert env.read_text() == "AGENTCORE_RUNTIME_NAME=a\\1b\\n\n"


def test_the_usage_text_says_printed_values_are_masked():
    assert "Printed values are masked" in sync.__doc__
    assert "--write" in sync.__doc__
