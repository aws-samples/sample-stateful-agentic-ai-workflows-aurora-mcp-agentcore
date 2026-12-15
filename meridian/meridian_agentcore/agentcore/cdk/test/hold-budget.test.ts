import * as cdk from 'aws-cdk-lib';
import { type AgentCoreProjectSpec } from '@aws/agentcore-cdk';
import { Template } from 'aws-cdk-lib/assertions';
import { Code, Function as LambdaFunction, Runtime } from 'aws-cdk-lib/aws-lambda';
import { bindHoldBudget, HOLDS_TARGET } from '../lib/hold-budget';

function specification(modes: string[]): AgentCoreProjectSpec {
  return {
    name: 'meridian',
    runtimes: modes.map(mode => ({
      envVars: [
        { name: 'MERIDIAN_AGENTCORE_AUTH', value: mode },
        { name: 'MERIDIAN_DEFAULT_BUDGET_CEILING_CENTS', value: '400000' },
      ],
    })),
  } as AgentCoreProjectSpec;
}

function holdsApplication(stack: cdk.Stack) {
  const holds = new LambdaFunction(stack, 'Holds', {
    code: Code.fromInline('def handler(event, context): return event'),
    handler: 'index.handler',
    runtime: Runtime.PYTHON_3_13,
  });
  return { toolLambdaFunctions: new Map([[HOLDS_TARGET, holds]]) };
}

test.each(['iam', 'jwt'])('the synthesized holds target enforces the %s release mode', mode => {
  const stack = new cdk.Stack(new cdk.App(), 'HoldMode');
  bindHoldBudget(holdsApplication(stack), specification([mode, mode]));
  Template.fromStack(stack).hasResourceProperties('AWS::Lambda::Function', {
    Environment: {
      Variables: {
        MERIDIAN_AGENTCORE_AUTH: mode,
        MERIDIAN_DEFAULT_BUDGET_CEILING_CENTS: '400000',
      },
    },
  });
});

test.each([
  ['jwt', 'iam'],
  ['unknown', 'unknown'],
])('inconsistent or unknown Runtime modes refuse synthesis: %s / %s', (first, second) => {
  const stack = new cdk.Stack(new cdk.App(), 'BadHoldMode');
  expect(() => bindHoldBudget(holdsApplication(stack), specification([first, second]))).toThrow(
    'same MERIDIAN_AGENTCORE_AUTH'
  );
});

test('a render without the holds target still checks the Runtimes and binds nothing', () => {
  expect(() => bindHoldBudget({ toolLambdaFunctions: new Map() }, specification(['iam', 'iam']))).not.toThrow();
  expect(() => bindHoldBudget({ toolLambdaFunctions: new Map() }, specification(['iam', 'jwt']))).toThrow(
    'same MERIDIAN_AGENTCORE_AUTH'
  );
});
