# AgentCore CDK Project

This CDK project is managed by the AgentCore CLI. It deploys your agent infrastructure into AWS using the `@aws/agentcore-cdk` L3 constructs.

## Structure

- `bin/cdk.ts`: Entry point. Reads project configuration from `agentcore/` and creates a stack per deployment target.
- `lib/cdk-stack.ts`: Defines `AgentCoreStack`, which wraps the `AgentCoreApplication` L3 construct.
- `test/cdk.test.ts`: Unit tests for stack synthesis.

## Useful commands

- `npm run build` compile TypeScript to JavaScript
- `npm run test` run unit tests
- `npx cdk synth` emit the synthesized CloudFormation template
- `npx cdk deploy` deploy this stack to your default AWS account/region
- `npx cdk diff` compare deployed stack with current state

## Usage

You typically don't need to interact with this directory directly. The AgentCore CLI (the pinned
copy in `meridian/tools/agentcore-cli`) handles synthesis:

```bash
agentcore build     # synthesizes the stack (no AWS calls)
agentcore status    # checks deployment status
```

Deploy with `python scripts/release_identity.py deploy` from `meridian/`
([runbook](../../../docs/AGENTCORE_DEPLOY_RUNBOOK.md)), never with `agentcore deploy` or `cdk deploy`
directly: CLI 1.x does not write the resource IDs the next render reads, and the release tool does.
