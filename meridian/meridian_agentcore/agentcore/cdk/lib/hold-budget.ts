import { type AgentCoreApplication, type AgentCoreProjectSpec } from '@aws/agentcore-cdk';

const BUDGET = 'MERIDIAN_DEFAULT_BUDGET_CEILING_CENTS';
const AUTH = 'MERIDIAN_AGENTCORE_AUTH';
/** The Gateway target whose Lambda places, confirms and releases holds. */
export const HOLDS_TARGET = 'MeridianHolds';

/**
 * The CLI's Lambda compute schema has no environment field. Give the holds Lambda the identity
 * mode and fallback budget the Runtimes were rendered with. The first build stage has no holds
 * target, so there is nothing to bind.
 */
export function bindHoldBudget(
  app: Pick<AgentCoreApplication, 'toolLambdaFunctions'>,
  spec: AgentCoreProjectSpec
): void {
  const modes = spec.runtimes.map(runtime => runtime.envVars?.find(v => v.name === AUTH)?.value ?? 'iam');
  const mode = modes[0];
  if (!['iam', 'jwt'].includes(mode) || modes.some(value => value !== mode)) {
    throw new Error(`Render both Runtimes with the same ${AUTH} before deploying`);
  }
  const ceilings = spec.runtimes.map(runtime => runtime.envVars?.find(v => v.name === BUDGET)?.value);
  const ceiling = ceilings[0];
  if (
    !ceiling ||
    !/^[0-9]+$/.test(ceiling) ||
    !Number.isSafeInteger(Number(ceiling)) ||
    Number(ceiling) <= 0 ||
    ceilings.some(value => value !== ceiling)
  ) {
    throw new Error(`Render both Runtimes with the same positive ${BUDGET} before deploying`);
  }
  const holds = app.toolLambdaFunctions.get(HOLDS_TARGET);
  holds?.addEnvironment(BUDGET, ceiling);
  holds?.addEnvironment(AUTH, mode);
}
