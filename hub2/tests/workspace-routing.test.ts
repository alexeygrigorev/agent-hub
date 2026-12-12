import {test} from 'node:test';
import assert from 'node:assert/strict';
import {buildRoutingPool, type RoutingSnapshot} from '../src/routing-pool.ts';
import {normalizeRepositoryOrigin, qualifiedRepositoryWorkspace, repositoryCloneUrl} from '../src/repository-identity.ts';

function fixture(): RoutingSnapshot {
  const now = Date.now();
  const candidate = (engine: string) => ({id: engine, engine, model: engine === 'codex' ? 'gpt-6.1-sol' : 'gemini-4-hydrogen-medium',
    effort: 'medium', account_id: engine, weight: 1, capabilities: [], enabled: true});
  return {observed_at: now, policy: {version: 1, candidates: [candidate('codex'), candidate('antigravity')]},
    accounts: new Map(['codex', 'antigravity'].map(id => [id, {account: {enabled: true}, credential_usable: true,
      quota: {remaining: 60, captured_at: now, valid_until: now + 900000}, hosts: []}])),
    machines: new Map([
      ['linux', {connected: true, os: 'linux', engines: ['codex', 'antigravity'], capabilities: ['headless', 'effort:codex', 'effort:antigravity', 'workspace:home']}],
      ['desktop', {connected: true, os: 'windows', engines: ['antigravity'],
        capabilities: ['headless', 'effort:codex', 'effort:antigravity', 'browser:orin-chrome', 'tool:agent-browser', 'workspace:home']}],
    ])};
}

const request = {interactive: false, workspace: 'home',
  required_capabilities: ['os:windows', 'browser:orin-chrome', 'tool:agent-browser']};

test('documented desktop needs and workspace select the same compatible engine/host pair', () => {
  const result = buildRoutingPool(fixture(), request);
  assert.ok(result.options.length > 0);
  assert.ok(result.options.every(row => row.value.machine_id === 'desktop' && row.value.engine === 'antigravity'));
  assert.ok(!result.diagnostics.advisories?.some(row => row.reason === 'capability_not_advertised'));
});

test('workspace advertisement prevents a capable host with the wrong label winning', () => {
  const snapshot = fixture();
  snapshot.machines.set('wrong-workspace', {...snapshot.machines.get('desktop')!,
    capabilities: ['headless', 'effort:codex', 'effort:antigravity', 'browser:orin-chrome', 'tool:agent-browser', 'workspace:other']});
  const result = buildRoutingPool(snapshot, {...request, workspace: 'HOME'});
  assert.ok(result.options.every(row => row.value.machine_id === 'desktop'));
});

test('missing workspace observations preserve the advisory fallback without claiming compatibility', () => {
  const snapshot = fixture();
  snapshot.machines.get('desktop')!.capabilities = ['headless', 'effort:codex', 'effort:antigravity', 'browser:orin-chrome', 'tool:agent-browser'];
  const result = buildRoutingPool(snapshot, request);
  assert.ok(result.options.length > 0);
  assert.equal(result.diagnostics.pool_degraded, true);
  assert.ok(result.diagnostics.advisories?.some(row => row.reason === 'capability_not_advertised'));
});

test('absolute paths do not require a workspace label tag', () => {
  for (const workspace of ['C:\\Users\\Alexey', 'C:/Users/Alexey']) {
    const result = buildRoutingPool(fixture(), {...request, workspace});
    assert.ok(result.options.every(row => row.value.machine_id === 'desktop'), workspace);
    assert.ok(!result.diagnostics.advisories?.some(row => row.reason === 'capability_not_advertised'), workspace);
  }
});

test('scratch workspace places on any machine without requiring a workspace label tag', () => {
  const result = buildRoutingPool(fixture(), {...request, workspace: 'scratch'});
  assert.ok(result.options.some(row => row.value.machine_id === 'desktop'));
  assert.ok(!result.diagnostics.advisories?.some(row => row.reason === 'capability_not_advertised'));
});

test('repository identity normalizes registry HTTPS and checkout SSH to one stable bounded token', async () => {
  const registry = 'https://github.com/AI-Shipping-Labs/Website.git';
  const checkout = 'git@github.com:ai-shipping-labs/website.git';
  assert.equal(normalizeRepositoryOrigin(registry), 'github.com/ai-shipping-labs/website');
  assert.equal(normalizeRepositoryOrigin(checkout), normalizeRepositoryOrigin(registry));
  assert.equal(await qualifiedRepositoryWorkspace(registry), 'repo-948832775e82e294b99d190121d47ac86ec4986811a36b2c505e3a6f802');
  assert.equal((await qualifiedRepositoryWorkspace(registry))?.length, 64);
  assert.equal(normalizeRepositoryOrigin('https://user:secret@github.com/owner/repo.git'), 'github.com/owner/repo');
  assert.equal(normalizeRepositoryOrigin('https://github.com/owner/repo?token=secret'), undefined);
});

test('qualified repository requirement rejects old hosts that forge its token through a label', () => {
  const token = 'repo-948832775e82e294b99d190121d47ac86ec4986811a36b2c505e3a6f802';
  const snapshot = fixture();
  snapshot.machines.set('qualified', {...snapshot.machines.get('linux')!,
    capabilities: ['headless', 'effort:codex', 'effort:antigravity', 'repo-identity:v1', `workspace:${token}`]});
  snapshot.machines.set('old-host', {...snapshot.machines.get('desktop')!,
    // An old host can forge the token through a same-named directory/alias,
    // but supported old configuration cannot emit the new protocol marker.
    capabilities: ['headless', 'effort:antigravity', `workspace:${token}`]});
  const qualified = buildRoutingPool(snapshot, {interactive: false, workspace: token});
  assert.ok(qualified.options.length > 0);
  assert.ok(qualified.options.every(row => row.value.machine_id === 'qualified'));
  assert.ok(qualified.options.every(row => row.value.required_capabilities.includes('repo-identity:v1')));

  snapshot.machines.delete('qualified');
  assert.throws(() => buildRoutingPool(snapshot, {interactive: false, workspace: token}),
    (err: any) => err?.code === 'repository_workspace_unavailable' && err?.status === 503);

  snapshot.machines.set('qualified-no-checkout', {...snapshot.machines.get('linux')!,
    capabilities: ['headless', 'effort:codex', 'effort:antigravity', 'repo-identity:v1']});
  assert.throws(() => buildRoutingPool(snapshot, {interactive: false, workspace: token}),
    (err: any) => err?.code === 'repository_checkout_missing' && err?.status === 400
      && err?.detail === 'no checkout under enrolled roots; pass --cwd after creating it');
});

test('repo-only start with a clone source places on a repo-clone:v1 host only when no host has the checkout', () => {
  const token = 'repo-948832775e82e294b99d190121d47ac86ec4986811a36b2c505e3a6f802';
  const clone_url = 'https://github.com/AI-Shipping-Labs/Website';
  const snapshot = fixture();
  snapshot.machines.set('cloner', {...snapshot.machines.get('linux')!,
    capabilities: ['headless', 'effort:codex', 'effort:antigravity', 'repo-identity:v1', 'repo-clone:v1']});
  snapshot.machines.set('no-clone', {...snapshot.machines.get('linux')!,
    capabilities: ['headless', 'effort:codex', 'effort:antigravity', 'repo-identity:v1']});
  // A clone-capable host without the clone source still fails closed.
  assert.throws(() => buildRoutingPool(snapshot, {interactive: false, workspace: token}),
    (err: any) => err?.code === 'repository_checkout_missing' && err?.status === 400);
  const cloned = buildRoutingPool(snapshot, {interactive: false, workspace: token, repository_clone_url: clone_url});
  assert.ok(cloned.options.length > 0);
  assert.ok(cloned.options.every(row => row.value.machine_id === 'cloner'));

  // An existing checkout anywhere wins over cloning.
  snapshot.machines.set('checkout', {...snapshot.machines.get('linux')!,
    capabilities: ['headless', 'effort:codex', 'effort:antigravity', 'repo-identity:v1', `workspace:${token}`]});
  const existing = buildRoutingPool(snapshot, {interactive: false, workspace: token, repository_clone_url: clone_url});
  assert.ok(existing.options.every(row => row.value.machine_id === 'checkout'));

  // An explicit machine is respected: it clones there, or refuses when it cannot clone.
  const pinned = buildRoutingPool(snapshot, {interactive: false, workspace: token, repository_clone_url: clone_url, machine_id: 'cloner'});
  assert.ok(pinned.options.length > 0 && pinned.options.every(row => row.value.machine_id === 'cloner'));
  assert.throws(() => buildRoutingPool(snapshot, {interactive: false, workspace: token, repository_clone_url: clone_url, machine_id: 'no-clone'}),
    (err: any) => err?.code === 'repository_checkout_missing' && err?.status === 400);
});

test('repository clone source accepts only credential-free public HTTPS GitHub origins', () => {
  assert.equal(repositoryCloneUrl('https://github.com/owner/repo'), 'https://github.com/owner/repo');
  assert.equal(repositoryCloneUrl('https://github.com/owner/repo.git'), 'https://github.com/owner/repo.git');
  for (const value of ['http://github.com/owner/repo', 'git@github.com:owner/repo.git', 'ssh://github.com/owner/repo',
    'https://user:secret@github.com/owner/repo', 'https://github.com:443/owner/repo', 'https://github.com/owner/repo?x=1',
    'https://github.com/owner/repo#x', 'https://github.com/owner/repo/extra', 'https://gitlab.com/owner/repo',
    'https://github.com/owner/..', 'https://github.com/owner/-repo', 'file:///tmp/repo', 42, undefined])
    assert.equal(repositoryCloneUrl(value), undefined, String(value));
});

test('a Linux checkout path carried over from a retry is never offered to the Windows host (invalid_workspace regression)', () => {
  const snapshot = fixture();
  snapshot.machines.delete('linux');
  const path = '/home/alexey/git/dtc-d12b-package';
  assert.throws(() => buildRoutingPool(snapshot, {interactive: false, workspace: path}),
    (err: any) => err?.code === 'workspace_host_os_mismatch' && err?.status === 409);
  assert.throws(() => buildRoutingPool(snapshot, {interactive: false, workspace: path, machine_id: 'desktop'}),
    (err: any) => err?.code === 'workspace_host_os_mismatch');
  // The retry's portable label is what a Windows host resolves for itself.
  const retried = buildRoutingPool(snapshot, {interactive: false, workspace: 'home'});
  assert.ok(retried.options.length > 0 && retried.options.every(row => row.value.machine_id === 'desktop'));
});

test('UNC workspaces are Windows paths for agent dispatch: never offered to a Linux host', () => {
  const snapshot = fixture();
  snapshot.machines.delete('desktop');
  for (const path of ['//server/share/repo', '\\\\server\\share\\repo'])
    assert.throws(() => buildRoutingPool(snapshot, {interactive: false, workspace: path}),
      (err: any) => err?.code === 'workspace_host_os_mismatch' && err?.status === 409, path);
  const both = fixture();
  for (const path of ['//server/share/repo', '\\\\server\\share\\repo']) {
    const pool = buildRoutingPool(both, {interactive: false, workspace: path});
    assert.ok(pool.options.length > 0 && pool.options.every(row => row.value.machine_id === 'desktop'), path);
  }
});
