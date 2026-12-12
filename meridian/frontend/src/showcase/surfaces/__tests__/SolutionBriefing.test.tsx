import { fireEvent, render, screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import { SolutionBriefing } from '../SolutionBriefing';
import templateText from '../../../../../meridian_agentcore/agentcore/agentcore.template.json?raw';
import { POLICIES, TOOLS, toolCounts, toolsHeading } from '../solutionBriefingContent';

function briefingSection(title: string) {
  const heading = screen.getByText(title);
  const section = within(heading.closest('details')!);
  return { heading, section };
}

function openCapabilities() {
  const { heading, section } = briefingSection('Build five capabilities');
  fireEvent.click(heading);
  const phases = section.getAllByRole('heading', { level: 3, name: /^Phase \d+ -/ });
  const names = ['Phase 1 - SQL', 'Phase 2 - MCP', 'Phase 3 - Retrieval', 'Phase 4 - Production', 'Phase 5 - Workflow'];
  expect(phases).toHaveLength(names.length);
  phases.forEach((phase, index) => {
    expect(phase).toHaveAccessibleName(names[index]);
    expect(phase).toBeVisible();
  });
  return phases;
}

describe('SolutionBriefing', () => {
  it('starts with only architecture open and reveals preparation and phases on demand', () => {
    const { container } = render(<SolutionBriefing onOpenLadder={() => {}} onOpenEvidence={() => {}} />);
    expect(container.querySelectorAll('details[open]')).toHaveLength(1);
    expect(screen.getByText('The architecture').closest('details')).toHaveAttribute('open');
    expect(screen.getByText('Package facts')).not.toBeVisible();
    expect(screen.getByText('Query vector → pgvector')).not.toBeVisible();
    const preparation = briefingSection('Prepare the data');
    fireEvent.click(preparation.heading);
    expect(preparation.section.getByRole('heading', { name: 'Prepare the data' })).toBeVisible();
    const [, , search, , workflow] = openCapabilities();
    const retrieval = within(search.closest('details')!);
    const recovery = within(workflow.closest('details')!);
    expect(retrieval.getByText('Query vector → pgvector')).not.toBeVisible();
    fireEvent.click(search);
    expect(retrieval.getByText('Query vector → pgvector')).toBeVisible();
    expect(retrieval.getByText('Query text → tsvector')).toBeVisible();
    expect(retrieval.getByText('Merge candidates by package ID')).toBeVisible();
    expect(retrieval.getByText('Illustrative query, seeded catalog example')).toBeVisible();
    expect(retrieval.getByRole('img', { name: 'Green rice terraces and palms in Bali' }))
      .toHaveAttribute('src', '/travel/catalog/BCH-003.jpg');
    expect(recovery.getByText('Save hold IDs')).not.toBeVisible();
    fireEvent.click(workflow);
    expect(recovery.getByText('Save hold IDs')).toBeVisible();
    expect(recovery.getByText('prepare_hold')).toBeVisible();
  });

  it('draws sign-in and the checked token without naming a signing scheme', () => {
    const { container } = render(<SolutionBriefing onOpenLadder={() => {}} onOpenEvidence={() => {}} />);
    const titles = Array.from(container.querySelectorAll('.mds-brief-arch-title'), node => node.textContent);
    expect(titles).toEqual(['Amazon Cognito', 'FastAPI', 'AgentCore Runtime', 'AgentCore Runtime',
      'AgentCore Gateway', 'AWS Lambda', 'Amazon Aurora']);
    const architecture = container.querySelector('.mds-brief-architecture')?.textContent ?? '';
    expect(architecture).toContain('access token');
    expect(architecture).toContain('Token checked, traveler pinned');
    expect(architecture).toContain('Cedar policy on every call');
    expect(container.querySelector('.mds-brief-arch-legend')?.textContent).toMatch(
      /^Signed-in release shown: FastAPI, both Runtimes and the Gateway each check the access token\. /);
    const steps = Array.from(container.querySelectorAll('.mds-brief-arch-mobile strong'), node => node.textContent);
    expect(steps[0]).toBe('Amazon Cognito - sign the traveler in');
    expect(steps[5]).toBe('5. Amazon Aurora - record the outcome');
    const text = container.textContent ?? '';
    expect(text).not.toMatch(/IAM|SigV4|signed MCP|shared token|workload identity/i);
    expect(screen.getByText('Check access at every hop')).toBeInTheDocument();
    expect(screen.getByText(/each check the caller before acting, and the database applies its own row-level security/))
      .toBeInTheDocument();
  });

  it('steps through every phase and keeps its evidence line and Open button', () => {
    const opened: number[] = [];
    render(<SolutionBriefing onOpenLadder={() => {}} onOpenEvidence={() => {}} onOpenPhase={phase => opened.push(phase)} />);
    const phases = openCapabilities();
    const evidence: Record<number, RegExp> = {
      1: /^Check the SQL and rows\./, 2: /^Check tool names, inputs and results\./,
      3: /^Check observed scores in Phase 3\./, 4: /^Check both the policy decision and the Aurora receipt\./,
      5: /^Check the hold record, the same booking ID and the original expiry\./,
    };
    phases.forEach((heading, offset) => {
      const phase = offset + 1;
      fireEvent.click(heading);
      const body = within(heading.closest('details')!);
      const next = body.getByRole('button', { name: 'Next step' });
      expect(next).toBeVisible();
      fireEvent.click(next);
      expect(body.getByText(/^Step 2 of \d+$/)).toBeVisible();
      expect(body.getByText(evidence[phase])).toBeVisible();
      fireEvent.click(body.getByRole('button', { name: new RegExp(`^Open Phase ${phase}: `) }));
    });
    expect(opened).toEqual([1, 2, 3, 4, 5]);
    expect(screen.getByText('Signed-in release shown: FastAPI, the Runtime and the Gateway each check the access token.'))
      .toBeInTheDocument();
  });

  it('shows where each illustrative hold request stops under Verify the boundaries', () => {
    render(<SolutionBriefing onOpenLadder={() => {}} onOpenEvidence={() => {}} />);
    const { heading, section } = briefingSection('Verify the boundaries');
    const overBudget = section.getByRole('button', { name: 'Over the saved budget' });
    expect(overBudget).not.toBeVisible();
    fireEvent.click(heading);
    expect(overBudget).toBeVisible();
    fireEvent.click(overBudget);
    expect(section.getByText('Refused by Cedar')).toBeVisible();
    for (const verb of ['Verify', 'Bind', 'Decide', 'Execute', 'Enforce']) expect(section.getByText(verb)).toBeVisible();
    expect(section.getByText(/^Meridian runs five checks before acting for a user\./)).toBeVisible();
  });

  it('reveals policy details only after opening the verification section', () => {
    render(<SolutionBriefing onOpenLadder={() => {}} onOpenEvidence={() => {}} />);
    const { heading, section } = briefingSection('Verify the boundaries');
    const contracts = section.getByText('Tool contracts & Cedar policies');
    const policies = within(contracts.closest('details')!);
    expect(contracts).not.toBeVisible();
    fireEvent.click(heading);
    expect(contracts).toBeVisible();
    expect(policies.getByText('meridian_hold_governance')).not.toBeVisible();
    fireEvent.click(contracts);
    expect(policies.getByText('meridian_hold_governance')).toBeVisible();
    expect(policies.getByText('meridian_booking_governance')).toBeVisible();
    expect(policies.getByText('MeridianHolds___create_courtesy_hold')).toBeVisible();
    expect(policies.getByText('MeridianHolds___confirm_booking')).toBeVisible();
    expect(policies.getAllByText(/context\.input\.totalCents <= context\.input\.budgetCeilingCents/)).toHaveLength(2);
    fireEvent.click(contracts);
    expect(policies.getByText('meridian_hold_governance')).not.toBeVisible();
  });

  it('preserves preparation and distinct recovery failure windows in the reference', () => {
    render(<SolutionBriefing onOpenLadder={() => {}} onOpenEvidence={() => {}} />);
    fireEvent.click(screen.getByText('Verify the boundaries'));
    fireEvent.click(screen.getByText('Implementation reference'));
    expect(screen.getByText(/seed_data.py loads Aurora/)).toBeVisible();
    fireEvent.click(screen.getByText('Recovery guarantees & evidence'));
    for (const text of ['Before the hold', 'Write committed, response lost', 'A step fails after the hold', 'After the hold step is saved']) {
      expect(screen.getByText(text)).toBeVisible();
    }
    expect(screen.getByText(/^The worker gives the hold back through the Gateway under Cedar/)).toBeVisible();
    expect(screen.getByText(/unless the caller still holds the lease for this recovery/)).toBeVisible();
    expect(screen.getByText(/separate transactions/)).toBeVisible();
  });

  it('says the Phase 5 worker searches, holds and releases through the Gateway', () => {
    render(<SolutionBriefing onOpenLadder={() => {}} onOpenEvidence={() => {}} />);
    fireEvent.click(screen.getByText('Verify the boundaries'));
    fireEvent.click(screen.getByText('Tool contracts & Cedar policies'));
    expect(screen.getByText(/searches the catalog, places its hold and gives back a failed run/)).toBeVisible();
    expect(screen.getByText(/compensate a failed run, and the Lambda checks the run.s lease and journey/)).toBeVisible();
    expect(screen.queryByText(/same governed hold tool/)).toBeNull();
  });

  it('hands off to the capability ladder and live evidence', () => {
    const onOpenLadder = vi.fn();
    const onOpenEvidence = vi.fn();
    render(<SolutionBriefing onOpenLadder={onOpenLadder} onOpenEvidence={onOpenEvidence} />);
    fireEvent.click(screen.getByRole('button', { name: /Open the capability ladder/ }));
    expect(onOpenLadder).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: /Inspect system evidence/ }));
    expect(onOpenEvidence).toHaveBeenCalledTimes(1);
  });
});

describe('SolutionBriefing against the deployed Cedar template', () => {
  const squash = (text: string) => text.replace(/\s+/g, ' ').replace(/\(\s+/g, '(').replace(/\[\s+/g, '[')
    .replace(/\s+\]/g, ']').replace(/\s+\)/g, ')').trim();
  const generic = (text: string) => text
    .replace('{{AWS_REGION}}', '<region>').replace('{{AWS_ACCOUNT_ID}}', '<account-id>')
    .replace('{{GATEWAY_ID}}', '<gateway-id>');
  const template = JSON.parse(templateText);
  const deployed = template.policyEngines[0].policies as { name: string; statement: string }[];
  const gatewayTargets = (template.agentCoreGateways[0].targets as { name: string }[]).map(target => target.name);

  it('shows every deployed Cedar statement, read rule and traveler binding included', () => {
    const shown = new Map(POLICIES.map(([name, , statement]) => [name, squash(statement)]));
    expect([...shown.keys()].sort()).toEqual(deployed.map(policy => policy.name).sort());
    for (const policy of deployed) {
      expect(shown.get(policy.name), policy.name).toBe(squash(generic(policy.statement)));
    }
  });

  it('lists the tools the Gateway serves, the two writes named here, and none that were retired', () => {
    const listed = TOOLS.map(([name]) => name).sort();
    const read = deployed.find(policy => policy.name === 'meridian_read_tools')!.statement;
    const readActions = [...read.matchAll(/Action::"([^"]+)"/g)].map(match => match[1]);
    const writes = ['MeridianHolds___create_courtesy_hold', 'MeridianHolds___confirm_booking',
      'MeridianHolds___release_hold'];
    expect(listed).toEqual([...readActions, ...writes].sort());
  });

  it('groups the listed tools under exactly the targets the template defines', () => {
    const prefixes = new Set(TOOLS.map(([name]) => name.split('___')[0]));
    expect([...prefixes].sort()).toEqual([...gatewayTargets].sort());
  });

  it('counts the tools and targets in the heading from the same data the list renders', () => {
    const { container } = render(<SolutionBriefing onOpenLadder={() => {}} onOpenEvidence={() => {}} />);
    const heading = [...container.querySelectorAll('h3')].find(node => /MCP tools/.test(node.textContent ?? ''));
    expect(heading?.textContent).toBe(toolsHeading());
    expect(heading?.textContent).toBe('Eleven MCP tools, two Lambda targets');
    expect(container.querySelectorAll('.mds-brief-tools > div')).toHaveLength(toolCounts().tools);
    expect(toolCounts()).toEqual({ tools: TOOLS.length, targets: gatewayTargets.length });
  });
});
