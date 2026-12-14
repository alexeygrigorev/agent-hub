import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  buildRoutingPool,
  isDesktopBrowserIntake,
  requiresDesktopBrowser,
  DESKTOP_BROWSER_CAPABILITIES,
  type RoutingSnapshot,
} from '../src/routing-pool.ts';

function fixture(): RoutingSnapshot {
  const now = Date.now();
  const candidate = (engine: string) => ({
    id: engine, engine,
    model: engine === 'codex' ? 'gpt-6.1-sol' : 'gemini-4-hydrogen-medium',
    effort: 'medium', account_id: engine, weight: 1, capabilities: [], enabled: true,
  });
  return {
    observed_at: now,
    policy: { version: 1, candidates: [candidate('codex'), candidate('antigravity')] },
    accounts: new Map(['codex', 'antigravity'].map(id => [id, {
      account: { enabled: true }, credential_usable: true,
      quota: { remaining: 60, captured_at: now, valid_until: now + 900000 }, hosts: [],
    }])),
    machines: new Map([
      ['hetzner-aplexer', {
        connected: true, os: 'linux', engines: ['codex', 'antigravity'],
        capabilities: ['headless', 'effort:codex', 'effort:antigravity'],
      }],
      ['DESKTOP-FP4OP26', {
        connected: true, os: 'windows', engines: ['antigravity'],
        capabilities: ['headless', 'effort:antigravity', 'browser:orin-chrome', 'tool:agent-browser'],
      }],
    ]),
  };
}

test('freelance apply title is a desktop-browser intake', () => {
  assert.equal(isDesktopBrowserIntake('Freelance apply: upwork job', 'anything', []), true);
  assert.equal(isDesktopBrowserIntake('Fix bug', 'needs Agent Browser Bridge', []), true);
  assert.equal(isDesktopBrowserIntake('Fix bug', 'needs desktop Chrome main profile', []), true);
  assert.equal(isDesktopBrowserIntake('Fix bug', 'ordinary work', []), false);
  assert.equal(requiresDesktopBrowser([...DESKTOP_BROWSER_CAPABILITIES]), true);
  assert.equal(requiresDesktopBrowser(['headless']), false);
});

test('desktop-browser request pins to the capable host, never hetzner', () => {
  const result = buildRoutingPool(fixture(), {
    interactive: false,
    required_capabilities: [...DESKTOP_BROWSER_CAPABILITIES],
  });
  assert.ok(result.options.length > 0);
  assert.ok(result.options.every(row => row.value.machine_id === 'DESKTOP-FP4OP26'));
});

test('explicit pin to an incapable host is refused with browser_bridge_unavailable', () => {
  assert.throws(
    () => buildRoutingPool(fixture(), {
      interactive: false, machine_id: 'hetzner-aplexer',
      required_capabilities: [...DESKTOP_BROWSER_CAPABILITIES],
    }),
    (err: any) => err?.code === 'browser_bridge_unavailable' && err?.status === 503,
  );
});

test('no capable host with a healthy engine blocks instead of falling back', () => {
  const snapshot = fixture();
  // DESKTOP-FP4OP26 loses its healthy engine (expired login), hetzner stays healthy.
  snapshot.machines.get('DESKTOP-FP4OP26')!.unhealthy_engines = [
    { engine: 'antigravity', reason: 'engine_auth_expired', gated: true },
  ];
  assert.throws(
    () => buildRoutingPool(snapshot, {
      interactive: false,
      required_capabilities: [...DESKTOP_BROWSER_CAPABILITIES],
    }),
    (err: any) => err?.code === 'browser_bridge_unavailable',
  );
});
