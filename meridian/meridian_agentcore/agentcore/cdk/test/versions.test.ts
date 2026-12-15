import { readFileSync } from 'node:fs';
import { join } from 'node:path';

type Manifest = {
  dependencies: Record<string, string>;
  devDependencies: Record<string, string>;
  overrides?: Record<string, string>;
};

const manifest: Manifest = JSON.parse(readFileSync(join(__dirname, '..', 'package.json'), 'utf8'));
const lock = JSON.parse(readFileSync(join(__dirname, '..', 'package-lock.json'), 'utf8'));
const STABLE = /^\d+\.\d+\.\d+$/;

const pins = (): [string, string][] => [
  ...Object.entries(manifest.dependencies),
  ...Object.entries(manifest.devDependencies),
  ...Object.entries(manifest.overrides ?? {}),
];

test('every dependency is pinned to one exact stable version', () => {
  expect(pins().filter(([, spec]) => !STABLE.test(spec))).toEqual([]);
});

test('the lockfile installs exactly the pinned versions', () => {
  for (const [name, spec] of [...Object.entries(manifest.dependencies), ...Object.entries(manifest.devDependencies)]) {
    expect([name, lock.packages[`node_modules/${name}`]?.version]).toEqual([name, spec]);
  }
});

// The CLI vends this library with its own CDK app; the app here must name the same release the
// pinned CLI does (scripts/identity_release/settings.py), so `agentcore deploy` warns about nothing.
test('the AgentCore CDK library is the release the pinned AgentCore CLI vends', () => {
  const settings = readFileSync(
    join(__dirname, '..', '..', '..', '..', 'scripts', 'identity_release', 'settings.py'),
    'utf8'
  );
  const cli = /^AGENTCORE_CLI_VERSION = "([^"]+)"$/m.exec(settings)?.[1];
  expect(manifest.dependencies['@aws/agentcore-cdk']).toBe(cli);
});
