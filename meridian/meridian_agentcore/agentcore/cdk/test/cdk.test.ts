import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import {
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  realpathSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { DeployedStateSchema, transformAgentCoreJson } from '@aws/agentcore-cdk';
import { AgentCoreStack } from '../lib/cdk-stack';

// Stand-in values for the placeholders scripts/render_agentcore_config.py fills.
const TEST_VALUES: Record<string, string> = {
  AWS_ACCOUNT_ID: '123456789012',
  AWS_REGION: 'us-east-1',
  AURORA_CLUSTER_ARN: 'arn:aws:rds:us-east-1:123456789012:cluster:meridian',
  AURORA_SECRET_ARN: 'arn:aws:secretsmanager:us-east-1:123456789012:secret:meridian-AbC123',
  AURORA_GATEWAY_SECRET_ARN:
    'arn:aws:secretsmanager:us-east-1:123456789012:secret:meridian/aurora/gateway-login-GwY456',
  AURORA_WORKFLOW_SECRET_ARN:
    'arn:aws:secretsmanager:us-east-1:123456789012:secret:meridian/aurora/workflow-login-XyZ789',
  GATEWAY_ID: 'meridianv2-meridian-aurora-abcde12345',
  POLICY_ENGINE_ID: 'meridianv2_MeridianGovernance-abcde12345',
  MERIDIAN_AGENTCORE_AUTH: 'iam',
  MERIDIAN_DEFAULT_BUDGET_CEILING_CENTS: '400000',
};
const PROJECT_ROOT = resolve(__dirname, '../../..');
const STACK_NAME = 'AgentCore-meridianv2-default';
const TARGET = { name: 'default', account: TEST_VALUES.AWS_ACCOUNT_ID, region: TEST_VALUES.AWS_REGION };

// Each spec uses a different temporary project, with the same read-only Runtime sources.
// Keep the real packager and CDK asset staging. Reuse the zip only within this Jest suite.
// The pinned CDK exposes the synchronous packager through its internal lib directory.
function shareRuntimeArchives() {
  type Packaging = typeof import('@aws/agentcore-cdk/dist/lib/packaging');
  const packaging = jest.requireActual<Packaging>(
    join(dirname(require.resolve('@aws/agentcore-cdk')), 'lib/packaging')
  );
  const pack = packaging.packCodeZipSync;
  const archives = new Map<string, ReturnType<typeof pack>>();
  return jest.spyOn(packaging, 'packCodeZipSync').mockImplementation((config, options) => {
    if (!options?.projectRoot || !['MeridianWorkflow', 'MeridianConcierge'].includes(config.name)) {
      return pack(config, options);
    }
    const { projectRoot, srcDir, pyprojectPath, pythonPlatform, agentName } = options;
    const key = JSON.stringify([
      config.name,
      config.runtimeVersion,
      realpathSync(projectRoot),
      srcDir,
      pyprojectPath,
      pythonPlatform,
      agentName,
    ]);
    const cached = archives.get(key);
    if (cached) return cached;
    const result = pack(config, options);
    archives.set(key, result);
    return result;
  });
}

const runtimePackaging = shareRuntimeArchives();

function renderTemplate(): Record<string, any> {
  const template = readFileSync(join(PROJECT_ROOT, 'agentcore', 'agentcore.template.json'), 'utf8');
  const rendered = template.replace(/\{\{([A-Z_]+)\}\}/g, (placeholder, name: string) => {
    const value = TEST_VALUES[name];
    if (value === undefined) throw new Error(`No test value for ${placeholder}`);
    return value;
  });
  const spec = JSON.parse(rendered);
  // The default (iam) render leaves out the Cedar rule that only applies to Cognito callers.
  for (const engine of spec.policyEngines) {
    engine.policies = engine.policies.filter((p: { name: string }) => p.name !== 'meridian_traveler_binding');
  }
  return spec;
}

afterAll(() => {
  runtimePackaging.mockRestore();
});

// The AgentCore CDK library leaves each Runtime's code zip in the OS temp folder on every synth.
test('synthesis writes temporary files only to the test run folder that teardown removes', () => {
  expect(process.env.MERIDIAN_TEST_TMPDIR).toBeDefined();
  expect(tmpdir()).toBe(process.env.MERIDIAN_TEST_TMPDIR);
});

test('AgentCoreStack synthesizes the Meridian specification template', () => {
  const spec = renderTemplate();
  const template = Template.fromJSON(synthesize('iam', spec));
  expect(spec.runtimes.map((r: { name: string }) => r.name)).toEqual(['MeridianConcierge', 'MeridianWorkflow']);
  // The Runtimes run the Python the rest of the repository runs: the Lambdas, the backend image and CI.
  expect(spec.runtimes.map((r: { runtimeVersion: string }) => r.runtimeVersion)).toEqual([
    'PYTHON_3_13',
    'PYTHON_3_13',
  ]);
  const workflow = spec.runtimes[1];
  expect(workflow.lifecycleConfiguration).toEqual({ idleRuntimeSessionTimeout: 900, maxLifetime: 3600 });
  expect(workflow.additionalPolicies).toHaveLength(1);
  expect(spec.memories).toHaveLength(1);
  expect(spec.memories[0].name).toBe('meridian_session');
  expect(spec.agentCoreGateways).toHaveLength(1);
  expect(spec.agentCoreGateways[0].targets.map((t: { name: string }) => t.name)).toEqual([
    'MeridianCatalog',
    'MeridianHolds',
  ]);
  expect(spec.agentCoreGateways[0].policyEngineConfiguration).toEqual({
    policyEngineName: 'MeridianGovernance',
    mode: 'ENFORCE',
  });
  expect(spec.policyEngines).toHaveLength(1);
  expect(spec.policyEngines[0].policies.map((p: { name: string }) => p.name)).toEqual([
    'meridian_read_tools',
    'meridian_hold_governance',
    'meridian_booking_governance',
    'meridian_release_governance',
  ]);
  const resources = template.toJSON().Resources ?? {};
  const types = Object.values(resources).map(r => (r as { Type: string }).Type);
  expect(types).toContain('AWS::BedrockAgentCore::PolicyEngine');
  expect(types.filter(t => t === 'AWS::BedrockAgentCore::GatewayTarget')).toHaveLength(2);
  expect(types).toContain('AWS::Lambda::Function');
  const rendered = JSON.stringify(resources);
  const invokeGrants = JSON.stringify(
    Object.values(resources).filter(r => (r as { Type: string }).Type === 'AWS::IAM::Policy')
  );
  expect(invokeGrants).toContain('lambda:InvokeFunction');
  expect(invokeGrants).toContain('function:meridian-catalog-tools');
  expect(rendered).not.toContain('SemanticTripSearch');
  expect(rendered).not.toContain('bedrock-agentcore:CheckAuthorizePermissions');
  for (const action of ['AuthorizeAction', 'PartiallyAuthorizeActions', 'GetPolicyEngine']) {
    expect(rendered).toContain(`bedrock-agentcore:${action}`);
  }
  const holds = spec.agentCoreGateways[0].targets.find((t: { name: string }) => t.name === 'MeridianHolds');
  const secretStatement = holds.compute.iamPolicy.Statement.find((s: { Action: string[] }) =>
    s.Action.includes('secretsmanager:GetSecretValue')
  );
  expect(secretStatement.Resource).toEqual([TEST_VALUES.AURORA_GATEWAY_SECRET_ARN]);
  expect(Object.keys(resources).length).toBeGreaterThan(0);
});

type Resource = { Type: string; Properties: Record<string, any> };
type Spec = Record<string, any>;

test('IAM and JWT synthesis package each unchanged Runtime only once', () => {
  synthesize('iam', renderTemplate());
  synthesize('jwt', jwtSpec());
  const archives = readdirSync(tmpdir());
  for (const runtime of ['MeridianConcierge', 'MeridianWorkflow']) {
    expect(archives.filter(name => name.startsWith(runtime + '-') && name.endsWith('.zip'))).toHaveLength(1);
  }
});

const synthesized = new Map<string, Record<string, any>>();

// Synthesize a spec once per key. agentcore/agentcore.json is rendered per account and gitignored,
// and the construct stages each Runtime build under <project>/agentcore/.cache, so every synthesis
// uses a temporary project that links to the real application and gateway code and never writes
// into the source tree. With an environment the stack is the deployed one, named for the default
// target; without one it is environment-agnostic.
function synthesize(key: string, spec: Spec, env?: cdk.Environment): Record<string, any> {
  const cached = synthesized.get(key);
  if (cached) return cached;
  const projectRoot = mkdtempSync(join(tmpdir(), `meridian-agentcore-${key}-`));
  mkdirSync(join(projectRoot, 'agentcore'));
  writeFileSync(join(projectRoot, 'agentcore', 'agentcore.json'), JSON.stringify(spec));
  symlinkSync(join(PROJECT_ROOT, 'app'), join(projectRoot, 'app'));
  symlinkSync(join(PROJECT_ROOT, 'agentcore', 'gateway_targets'), join(projectRoot, 'agentcore', 'gateway_targets'));
  try {
    const stack = new AgentCoreStack(new cdk.App(), env ? STACK_NAME : `Stack${key}`, {
      env,
      application: transformAgentCoreJson(spec, { projectRoot, target: env ? TARGET : undefined }),
    });
    const json = Template.fromStack(stack).toJSON();
    synthesized.set(key, json);
    return json;
  } finally {
    rmSync(projectRoot, { recursive: true, force: true });
  }
}

const ofType = (template: Record<string, any>, type: string): Resource[] =>
  (Object.values(template.Resources ?? {}) as Resource[]).filter(r => r.Type === type);
const idsOfType = (template: Record<string, any>, type: string): string[] =>
  Object.entries(template.Resources ?? {})
    .filter(([, r]) => (r as Resource).Type === type)
    .map(([id]) => id);

const jwtSpec = (): Spec => JSON.parse(readFileSync(join(__dirname, 'fixtures', 'jwt-spec.json'), 'utf8'));
const HOLDS_FUNCTION = 'meridianv2-MeridianHolds';

test('every Runtime is pinned to platform version V1', () => {
  const template = synthesize('jwt', jwtSpec());

  const runtimes = ofType(template, 'AWS::BedrockAgentCore::Runtime');
  expect(runtimes).toHaveLength(2);
  expect(runtimes.map(runtime => runtime.Properties.PlatformVersion)).toEqual(['V1', 'V1']);
});

test('AgentCoreStack synthesizes the Cognito JWT specification', () => {
  const template = synthesize('jwt', jwtSpec());
  const discoveryUrl =
    'https://cognito-idp.us-east-1.amazonaws.com/us-east-1_AbCdEfGhI/.well-known/openid-configuration';

  const runtimes = ofType(template, 'AWS::BedrockAgentCore::Runtime');
  expect(runtimes).toHaveLength(2);
  for (const runtime of runtimes) {
    const authorizer = runtime.Properties.AuthorizerConfiguration.CustomJWTAuthorizer;
    expect(authorizer.DiscoveryUrl).toBe(discoveryUrl);
    expect(authorizer.AllowedClients).toEqual(['exampleclientid123']);
    expect(authorizer.AllowedAudience).toBeUndefined();
    expect(runtime.Properties.RequestHeaderConfiguration.RequestHeaderAllowlist).toEqual(['Authorization']);
    const environment = runtime.Properties.EnvironmentVariables;
    expect(environment.MERIDIAN_AGENTCORE_AUTH).toBe('jwt');
    // The CDK names the URL variable after the Gateway, so the token Gateway has its own.
    expect(Object.keys(environment)).toContain('AGENTCORE_GATEWAY_MERIDIAN_AURORA_JWT_URL');
    expect(Object.keys(environment)).not.toContain('AGENTCORE_GATEWAY_MERIDIAN_AURORA_URL');
  }

  // CloudFormation cannot change an existing Gateway's authorizer type, so the token Gateway is a
  // new resource under a new name.
  const [gateway] = ofType(template, 'AWS::BedrockAgentCore::Gateway');
  expect(ofType(template, 'AWS::BedrockAgentCore::Gateway')).toHaveLength(1);
  expect(gateway.Properties.AuthorizerType).toBe('CUSTOM_JWT');
  expect(gateway.Properties.Name).toBe('meridianv2-meridian-aurora-jwt');
  const gatewayAuthorizer = gateway.Properties.AuthorizerConfiguration.CustomJWTAuthorizer;
  expect(gatewayAuthorizer.DiscoveryUrl).toBe(discoveryUrl);
  expect(gatewayAuthorizer.AllowedClients).toEqual(['exampleclientid123']);
  expect(gatewayAuthorizer.AllowedAudience).toBeUndefined();

  // The CDK grants InvokeGateway only for an AWS_IAM Gateway; the token Gateway needs none.
  expect(JSON.stringify(template.Resources)).not.toContain('bedrock-agentcore:InvokeGateway');

  const policyNames = ofType(template, 'AWS::BedrockAgentCore::Policy').map(p => p.Properties.Name);
  expect(policyNames).toContain('meridian_traveler_binding');
  expect(policyNames).toHaveLength(5);
});

test('the IAM Gateway is granted InvokeGateway and the token Gateway replaces it under another id', () => {
  const iam = synthesize('iam', renderTemplate());
  const jwt = synthesize('jwt', jwtSpec());

  expect(JSON.stringify(iam.Resources)).toContain('bedrock-agentcore:InvokeGateway');
  for (const runtime of ofType(iam, 'AWS::BedrockAgentCore::Runtime')) {
    expect(Object.keys(runtime.Properties.EnvironmentVariables)).toContain('AGENTCORE_GATEWAY_MERIDIAN_AURORA_URL');
  }
  // A different logical id is what makes CloudFormation create the new Gateway and delete the old
  // one; the same id would be an in-place update of the authorizer type, which it refuses.
  const iamIds = idsOfType(iam, 'AWS::BedrockAgentCore::Gateway');
  const jwtIds = idsOfType(jwt, 'AWS::BedrockAgentCore::Gateway');
  expect(iamIds).toHaveLength(1);
  expect(jwtIds).toHaveLength(1);
  expect(jwtIds[0]).not.toBe(iamIds[0]);
});

// The library builds a Lambda target's function at the application level, keyed by the target
// name, so switching Gateways updates one function in place instead of creating a second one
// under the same physical name.
test('the holds Lambda keeps one logical id and physical name under either Gateway', () => {
  const iam = synthesize('iam', renderTemplate());
  const jwt = synthesize('jwt', jwtSpec());

  for (const template of [iam, jwt]) {
    expect(ofType(template, 'AWS::Lambda::Function').map(f => f.Properties.FunctionName)).toEqual([HOLDS_FUNCTION]);
  }
  expect(idsOfType(jwt, 'AWS::Lambda::Function')).toEqual(idsOfType(iam, 'AWS::Lambda::Function'));
});

test('the stack cannot hold the IAM Gateway and the token Gateway at once', () => {
  const both = renderTemplate();
  both.agentCoreGateways.push(jwtSpec().agentCoreGateways[0]);

  // Every target adds outputs under one construct id per target name, so two Gateways with the
  // same target names collide when the stack is built.
  expect(() => synthesize('both', both)).toThrow(/already a Construct|already exists/i);
});

test('the first stage synthesizes the Gateway and one target without the holds Lambda or the engine', () => {
  const spec = jwtSpec();
  const gateway = spec.agentCoreGateways[0];
  gateway.targets = gateway.targets.filter((t: { name: string }) => t.name !== 'MeridianHolds');
  delete gateway.policyEngineConfiguration;
  spec.policyEngines = [];

  const template = synthesize('stage1', spec);

  expect(ofType(template, 'AWS::BedrockAgentCore::Gateway')).toHaveLength(1);
  expect(ofType(template, 'AWS::BedrockAgentCore::GatewayTarget')).toHaveLength(1);
  expect(ofType(template, 'AWS::Lambda::Function')).toHaveLength(0);
  expect(ofType(template, 'AWS::BedrockAgentCore::PolicyEngine')).toHaveLength(0);
  expect(ofType(template, 'AWS::BedrockAgentCore::Policy')).toHaveLength(0);
});

test('the holds Lambda uses the same configured fallback budget as the workflow', () => {
  const spec = renderTemplate();
  const key = 'MERIDIAN_DEFAULT_BUDGET_CEILING_CENTS';
  for (const runtime of spec.runtimes) {
    runtime.envVars = runtime.envVars.filter((v: { name: string }) => v.name !== key);
    runtime.envVars.push({ name: key, value: '123400' });
  }
  const template = synthesize('custom-budget', spec);
  const [holds] = ofType(template, 'AWS::Lambda::Function');
  expect(holds.Properties.Environment.Variables[key]).toBe('123400');
  for (const runtime of ofType(template, 'AWS::BedrockAgentCore::Runtime')) {
    expect(runtime.Properties.EnvironmentVariables[key]).toBe('123400');
  }
});

// The Amazon Bedrock grants follow the inventory in lib/model-access.ts and the policy in
// https://docs.aws.amazon.com/bedrock/latest/userguide/global-cross-region-inference.html
const ACTIONS = ['bedrock:InvokeModel', 'bedrock:InvokeModelWithResponseStream'];
const REGION = 'us-east-1';
const ACCOUNT = '123456789012';
const ENV = { account: ACCOUNT, region: REGION };
const PSEUDO: Record<string, string> = { 'AWS::Partition': 'aws', 'AWS::Region': REGION, 'AWS::AccountId': ACCOUNT };

// CDK builds ARNs from the partition token; render them as the strings IAM evaluates.
function render(value: any): any {
  if (Array.isArray(value)) return value.map(render);
  if (value === null || typeof value !== 'object') return value;
  if ('Fn::Join' in value) return value['Fn::Join'][1].map(render).join(value['Fn::Join'][0]);
  if ('Ref' in value && value.Ref in PSEUDO) return PSEUDO[value.Ref];
  return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, render(item)]));
}

const isBedrock = (s: Record<string, any>) => [s.Action].flat().some((action: string) => action.startsWith('bedrock:'));

// Every statement on one Runtime's execution role, found through the Runtime resource itself.
function runtimeStatements(template: Record<string, any>, runtime: string): Record<string, any>[] {
  const [resource] = ofType(template, 'AWS::BedrockAgentCore::Runtime').filter(r =>
    r.Properties.AgentRuntimeName.endsWith(`_${runtime}`)
  );
  const role = resource.Properties.RoleArn['Fn::GetAtt'][0];
  return ofType(template, 'AWS::IAM::Policy')
    .filter(policy => JSON.stringify(policy.Properties.Roles).includes(`"${role}"`))
    .flatMap(policy => policy.Properties.PolicyDocument.Statement)
    .map(render);
}

function globalProfileStatements(model: string): Record<string, any>[] {
  const profile = `arn:aws:bedrock:${REGION}:${ACCOUNT}:inference-profile/global.${model}`;
  const viaProfile = { 'bedrock:InferenceProfileArn': profile };
  const allow = (Resource: string, StringEquals: Record<string, string>) => ({
    Action: ACTIONS,
    Effect: 'Allow',
    Resource,
    Condition: { StringEquals },
  });
  return [
    allow(profile, { 'aws:RequestedRegion': REGION }),
    allow(`arn:aws:bedrock:${REGION}::foundation-model/${model}`, { 'aws:RequestedRegion': REGION, ...viaProfile }),
    allow(`arn:aws:bedrock:::foundation-model/${model}`, { 'aws:RequestedRegion': 'unspecified', ...viaProfile }),
  ];
}

const inRegion = (...models: string[]) => ({
  Action: 'bedrock:InvokeModel',
  Effect: 'Allow',
  Resource: models.map(m => `arn:aws:bedrock:${REGION}::foundation-model/${m}`),
});

function setEnv(spec: Spec, runtime: string, name: string, value: string): void {
  const target = spec.runtimes.find((r: { name: string }) => r.name === runtime);
  target.envVars = target.envVars.filter((v: { name: string }) => v.name !== name).concat({ name, value });
}

test('the Concierge Runtime reaches the global Sonnet 5.5 model only through its inference profile', () => {
  const template = synthesize('model-access', renderTemplate(), ENV);
  const bedrock = runtimeStatements(template, 'MeridianConcierge').filter(isBedrock);
  expect(bedrock).toEqual(globalProfileStatements('anthropic.claude-sonnet-5-5'));
});

test('the Workflow Runtime may invoke only the embedding and rerank models its retrieval calls', () => {
  const template = synthesize('model-access', renderTemplate(), ENV);
  const bedrock = runtimeStatements(template, 'MeridianWorkflow').filter(isBedrock);
  expect(bedrock).toEqual([inRegion('cohere.embed-v4:0', 'cohere.rerank-v3-5:0')]);
});

test('no Bedrock grant on either Runtime execution role ends in a wildcard', () => {
  for (const key of ['model-access', 'model-access-agnostic']) {
    const template = synthesize(key, renderTemplate(), key === 'model-access' ? ENV : undefined);
    for (const runtime of ['MeridianConcierge', 'MeridianWorkflow']) {
      const statements = runtimeStatements(template, runtime);
      const wildcards = statements
        .flatMap(s => [s.Resource].flat())
        .map(r => JSON.stringify(r))
        .filter(r => /:bedrock:.*\*"$/.test(r));
      expect({ runtime, wildcards }).toEqual({ runtime, wildcards: [] });
      expect(JSON.stringify(statements)).not.toContain('bedrock:CountTokens');
    }
  }
});

test('each Runtime is granted the models its own environment names', () => {
  const spec = renderTemplate();
  setEnv(spec, 'MeridianConcierge', 'BEDROCK_MODEL_ID', 'global.anthropic.claude-test-1');
  setEnv(spec, 'MeridianWorkflow', 'BEDROCK_MODEL_ID', 'global.anthropic.claude-test-2');
  setEnv(spec, 'MeridianWorkflow', 'EMBEDDING_MODEL', 'cohere.embed-test:0');
  setEnv(spec, 'MeridianWorkflow', 'RERANK_MODEL', 'cohere.rerank-test:0');
  const template = synthesize('model-per-runtime', spec, ENV);

  expect(runtimeStatements(template, 'MeridianConcierge').filter(isBedrock)).toEqual(
    globalProfileStatements('anthropic.claude-test-1')
  );
  expect(runtimeStatements(template, 'MeridianWorkflow').filter(isBedrock)).toEqual([
    ...globalProfileStatements('anthropic.claude-test-2'),
    inRegion('cohere.embed-test:0', 'cohere.rerank-test:0'),
  ]);
});

test('a render without a Concierge model id is refused', () => {
  const spec = renderTemplate();
  for (const runtime of spec.runtimes) {
    runtime.envVars = runtime.envVars.filter((v: { name: string }) => v.name !== 'BEDROCK_MODEL_ID');
  }
  expect(() => synthesize('no-model', spec)).toThrow(/MeridianConcierge.*BEDROCK_MODEL_ID/);
});

test('a Concierge model that is not a global inference profile is refused', () => {
  const spec = renderTemplate();
  setEnv(spec, 'MeridianConcierge', 'BEDROCK_MODEL_ID', 'us.openai.gpt-6-sol');
  expect(() => synthesize('geo-model', spec)).toThrow(/BEDROCK_MODEL_ID.*global\./);
});

test('the sample deploys no online evaluation and keeps every Runtime on platform version V1', () => {
  // AgentCore Evaluations is the production step (backend/agents/README.md, Measuring tool choice);
  // the sample measures tool choice offline, so it creates no evaluation config and no role for one.
  const template = synthesize('no-online-eval', renderTemplate(), ENV);

  expect(ofType(template, 'AWS::BedrockAgentCore::OnlineEvaluationConfig')).toHaveLength(0);
  const runtimes = ofType(template, 'AWS::BedrockAgentCore::Runtime');
  expect(runtimes.map(runtime => runtime.Properties.PlatformVersion)).toEqual(['V1', 'V1']);
});

// "migratedFrom": "v1" keeps the physical names CLI 0.x created. A new name on a Runtime, the memory,
// the engine, a policy or the holds Lambda would make CloudFormation replace a named resource,
// which it cannot do in place.
test('every named resource keeps the physical name the deployed stack has', () => {
  const template = synthesize('names', jwtSpec(), ENV);
  const names = (type: string, field: string) => ofType(template, type).map(r => r.Properties[field]);

  expect(names('AWS::BedrockAgentCore::Runtime', 'AgentRuntimeName')).toEqual([
    'meridianv2_MeridianConcierge',
    'meridianv2_MeridianWorkflow',
  ]);
  expect(names('AWS::BedrockAgentCore::Memory', 'Name')).toEqual(['meridianv2_meridian_session']);
  expect(names('AWS::BedrockAgentCore::Gateway', 'Name')).toEqual(['meridianv2-meridian-aurora-jwt']);
  expect(names('AWS::BedrockAgentCore::GatewayTarget', 'Name')).toEqual(['MeridianCatalog', 'MeridianHolds']);
  expect(names('AWS::BedrockAgentCore::PolicyEngine', 'Name')).toEqual(['meridianv2_MeridianGovernance']);
  expect(names('AWS::BedrockAgentCore::Policy', 'Name').sort()).toEqual([
    'meridian_booking_governance',
    'meridian_hold_governance',
    'meridian_read_tools',
    'meridian_release_governance',
    'meridian_traveler_binding',
  ]);
  expect(names('AWS::Lambda::Function', 'FunctionName')).toEqual([HOLDS_FUNCTION]);
});

// scripts/identity_release/stack_state.py rebuilds the CLI 0.x ids in the CLI's deployed state from
// these exports, because CLI 1.x keeps only the stack ARN there. tests/test_release_stack_state.py
// checks that it looks up exactly the names in the same fixture.
test('the deployed stack exports every id the release tool records', () => {
  const template = synthesize('names', jwtSpec(), ENV);
  const exported = Object.values(template.Outputs ?? {}).map(o => (o as { Export: { Name: string } }).Export.Name);
  const recorded: string[] = JSON.parse(readFileSync(join(__dirname, 'fixtures', 'stack-exports.json'), 'utf8'));
  expect(recorded.length).toBeGreaterThan(0);
  expect(exported).toEqual(expect.arrayContaining(recorded.map(name => `${STACK_NAME}-${name}`)));
});

// tests/test_release_stack_state.py writes this fixture: the state the release tool records for a
// complete stack. Every agentcore build validates the CLI's state file with this schema before it
// synthesizes, so a field the release tool leaves out would fail the next stage's plan.
test('the state the release tool records passes the schema every synth applies', () => {
  const recorded: unknown = JSON.parse(readFileSync(join(__dirname, 'fixtures', 'recorded-state.json'), 'utf8'));
  expect(DeployedStateSchema.safeParse(recorded).error?.issues ?? []).toEqual([]);
});

test('the Concierge Runtime keeps the session lifecycle the deployed Runtime has', () => {
  const template = synthesize('names', jwtSpec(), ENV);
  const lifecycles = ofType(template, 'AWS::BedrockAgentCore::Runtime').map(r => r.Properties.LifecycleConfiguration);
  expect(lifecycles).toEqual([
    { IdleRuntimeSessionTimeout: 900, MaxLifetime: 28800 },
    { IdleRuntimeSessionTimeout: 900, MaxLifetime: 3600 },
  ]);
});
