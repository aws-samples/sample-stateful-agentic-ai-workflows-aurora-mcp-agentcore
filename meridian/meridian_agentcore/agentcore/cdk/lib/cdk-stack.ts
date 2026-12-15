import { AgentCoreApplication, type AgentCoreApplicationProps } from '@aws/agentcore-cdk';
import { Stack, type StackProps } from 'aws-cdk-lib';
import { Construct } from 'constructs';
import { bindHoldBudget } from './hold-budget';
import { grantModelAccess } from './model-access';
import { correctPolicyPermissions } from './policy-compatibility';

export interface AgentCoreStackProps extends StackProps {
  /** Props for the AgentCore application, produced by transformAgentCoreJson from agentcore/agentcore.json. */
  application: AgentCoreApplicationProps;
}

/**
 * The stack the AgentCore CLI deploys. The AgentCoreApplication construct creates everything
 * agentcore/agentcore.json declares; Meridian then corrects three things it cannot express there:
 * the obsolete policy-engine IAM action, the holds Lambda's environment and each Runtime's
 * Amazon Bedrock grants.
 */
export class AgentCoreStack extends Stack {
  public readonly application: AgentCoreApplication;

  constructor(scope: Construct, id: string, props: AgentCoreStackProps) {
    super(scope, id, props);
    this.application = new AgentCoreApplication(this, 'Application', props.application);
    const { spec } = props.application;
    correctPolicyPermissions(this);
    bindHoldBudget(this.application, spec);
    grantModelAccess(this.application, spec);
  }
}
