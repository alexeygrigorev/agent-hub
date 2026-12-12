import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { access, mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import test from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';

test('standby binds before opening the database and serves queued requests after activation', { timeout: 15_000 }, async () => {
  const tempRoot = resolve('.local/tmp');
  await mkdir(tempRoot, { recursive: true });
  const dir = await mkdtemp(join(tempRoot, 'hub-slot-listener-'));
  const marker = join(dir, 'active-port');
  const db = join(dir, 'sqlite');
  const devVars = join(dir, '.dev.vars');
  await writeFile(marker, '8787\n');
  await writeFile(devVars, 'HUB2_RELEASE_MODE=bootstrap\n');
  const child = spawn(process.execPath, [
    '--experimental-transform-types', 'hub2/node/main.ts', '--port', '8791',
    '--activation-file', marker, '--data-dir', db, '--dev-vars', devVars,
  ], { stdio: ['ignore', 'pipe', 'pipe'] });
  const exited = once(child, 'exit');
  let diagnostics = '';
  for (const stream of [child.stdout, child.stderr]) {
    stream.on('data', chunk => { diagnostics += chunk; });
  }
  const base = 'http://127.0.0.1:8791';

  try {
    let standby;
    for (let tryNumber = 0; tryNumber < 50 && child.exitCode === null; tryNumber++) {
      const response = await fetch(base + '/healthz', { signal: AbortSignal.timeout(100) }).catch(() => undefined);
      if (response?.ok) {
        standby = await response.json();
        break;
      }
      await delay(50);
    }
    assert.deepEqual(standby, { state: 'standby', port: 8791 }, diagnostics);
    await assert.rejects(access(db), { code: 'ENOENT' });

    const publicRead = fetch(base + '/health', { signal: AbortSignal.timeout(6_000) });
    void publicRead.catch(() => {});
    const first = await Promise.race([publicRead.then(() => 'response'), delay(100, 'pending')]);
    assert.equal(first, 'pending');
    await writeFile(marker, '8791\n');
    const response = await publicRead;
    assert.equal(response.status, 200);
    assert.deepEqual(await (await fetch(base + '/healthz')).json(), { state: 'active', port: 8791 });
    await access(db);
  } finally {
    child.kill('SIGTERM');
    const force = setTimeout(() => child.kill('SIGKILL'), 2_000);
    try { await exited; } finally { clearTimeout(force); }
    await rm(dir, { recursive: true, force: true });
  }
});
