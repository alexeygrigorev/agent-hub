import assert from 'node:assert/strict';
import { after, test } from 'node:test';
import { mkdir, mkdtemp, rm } from 'node:fs/promises';
import { resolve } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { createFixture, restartFixture } from './node-fixture.mjs';

const root = resolve(import.meta.dirname, '../..');
await mkdir(resolve(root, '.local/tmp'), { recursive: true });
const { default: entry, ControlDO, ProjectDO, MachineDO, AccountDO, MailboxDO } =
  await import('../production-worker.ts');
const dataDir = await mkdtemp(resolve(root, '.local/tmp/oncall-alerts-'));
const spec = {
  root,
  entry,
  classes: {
    CONTROL: ControlDO,
    PROJECTS: ProjectDO,
    MACHINES: MachineDO,
    ACCOUNTS: AccountDO,
    MAILBOXES: MailboxDO,
  },
  env: {
    HUB2_RELEASE_MODE: 'bootstrap',
    HUB2_BOOTSTRAP_TOKEN: 'oncall-alerts-bootstrap-token-000000000000000000',
  },
  dataDir,
};
let fixture = await createFixture(spec);
after(async () => {
  await fixture?.dispose();
  await rm(dataDir, { recursive: true, force: true });
});

let oncallTokens: Record<string, any> | undefined;

async function json(response: Response) {
  return response.json() as Promise<Record<string, any>>;
}

test('bootstrap config, idempotent ingest, and leased queue survive a Node restart', async () => {
  const configured = await fixture.fetch('/api/oncall-alerts/config', {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${spec.env.HUB2_BOOTSTRAP_TOKEN}`,
      'Content-Type': 'application/json',
    },
    body: '{}',
  });
  assert.equal(configured.status, 201);
  const tokens = await json(configured);
  assert.equal(typeof tokens.ingest_token, 'string');
  assert.equal(typeof tokens.poll_token, 'string');
  oncallTokens = tokens;

  const duplicateConfig = await fixture.fetch('/api/oncall-alerts/config', {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${spec.env.HUB2_BOOTSTRAP_TOKEN}`,
      'Content-Type': 'application/json',
    },
    body: '{}',
  });
  assert.equal(duplicateConfig.status, 409);

  const deliveryKey = 'a'.repeat(64);
  const payload = {
    from: 'alert@example.invalid',
    to: 'dev@dtcdev.click',
    subject: '[TEST] durable oncall alert',
    message_id: '<oncall-alert-1@example.invalid>',
    text: 'Synthetic test alert',
  };
  const ingest = () => fixture.fetch('/webhooks/oncall', {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${tokens.ingest_token}`,
      'Content-Type': 'application/json',
      'X-Delivery-Id': deliveryKey,
    },
    body: JSON.stringify(payload),
  });
  const first = await ingest();
  assert.equal(first.status, 202);
  const accepted = await json(first);
  assert.equal(accepted.status, 'pending');
  assert.equal(accepted.replay, false);
  assert.deepEqual(accepted.backlog, { pending: 1, oldest_pending_ms: 0 });

  const replay = await ingest();
  assert.equal(replay.status, 202);
  const replayed = await json(replay);
  assert.equal(replayed.delivery_id, accepted.delivery_id);
  assert.equal(replayed.replay, true);

  const conflict = await fixture.fetch('/webhooks/oncall', {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${tokens.ingest_token}`,
      'Content-Type': 'application/json',
      'X-Delivery-Id': deliveryKey,
    },
    body: JSON.stringify({ ...payload, subject: 'different content' }),
  });
  assert.equal(conflict.status, 409);

  fixture = await restartFixture(fixture, spec);
  const offersResponse = await fixture.fetch('/api/oncall-alerts/offers', {
    headers: { Authorization: `Bearer ${tokens.poll_token}` },
  });
  assert.equal(offersResponse.status, 200);
  const offers = await json(offersResponse);
  assert.equal(offers.offers.length, 1);
  assert.equal(offers.offers[0].payload.subject, payload.subject);

  const offer = offers.offers[0];
  const ack = await fixture.fetch(`/api/oncall-alerts/${offer.delivery_id}/ack`, {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${tokens.poll_token}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({ lease_token: offer.lease_token }),
  });
  assert.equal(ack.status, 200);
  assert.equal((await json(ack)).saved, true);

  const replayAfterAck = await ingest();
  assert.equal(replayAfterAck.status, 202);
  const savedReplay = await json(replayAfterAck);
  assert.equal(savedReplay.status, 'saved');
  assert.equal(savedReplay.replay, true);

  const empty = await fixture.fetch('/api/oncall-alerts/offers', {
    headers: { Authorization: `Bearer ${tokens.poll_token}` },
  });
  assert.equal((await json(empty)).offers.length, 0);
});

test('an undrained oncall backlog raises one loud alert instead of piling up silently', async (t) => {
  assert.ok(oncallTokens, 'config test runs first');
  const logged: string[] = [];
  const original = console.error;
  t.mock.method(console, 'error', (...args: unknown[]) => {
    logged.push(args.map(String).join(' '));
    if (!String(args[0]).includes('ONCALL_BACKLOG')) original(...args);
  });
  let last: Record<string, any> = {};
  for (let index = 0; index < 52; index++) {
    const response = await fixture.fetch('/webhooks/oncall', {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${oncallTokens.ingest_token}`,
        'Content-Type': 'application/json',
        'X-Delivery-Id': `backlog-${index}`,
      },
      body: JSON.stringify({ subject: `backlog ${index}` }),
    });
    assert.equal(response.status, 202);
    last = await json(response);
  }
  assert.equal(last.backlog.pending, 52);
  const alerts = logged.filter(line => line.includes('ONCALL_BACKLOG alert=dev@dtcdev.click'));
  assert.equal(alerts.length, 1, logged.join(' | '));
  assert.match(alerts[0], /"pending":50/);
  assert.match(alerts[0], /"limit":5000/);
});

test('oncall ingest and offers refuse missing bearer credentials', async () => {
  assert.equal((await fixture.fetch('/webhooks/oncall', {
    method: 'POST',
    headers: { 'X-Delivery-Id': 'unauthorized' },
    body: '{}',
  })).status, 401);
  assert.equal((await fixture.fetch('/api/oncall-alerts/offers')).status, 401);
});

test('one stalled delivery raises an age alert without another ingest', async (t) => {
  const singleDir = await mkdtemp(resolve(root, '.local/tmp/oncall-age-'));
  const single = await createFixture({ ...spec, dataDir: singleDir });
  const realNow = Date.now.bind(Date);
  const errors = t.mock.method(console, 'error');
  try {
    const tokens = await json(await single.fetch('/api/oncall-alerts/config', {
      method: 'POST',
      headers: { Authorization: `Bearer ${spec.env.HUB2_BOOTSTRAP_TOKEN}` },
      body: '{}',
    }));
    const response = await single.fetch('/webhooks/oncall', {
      method: 'POST',
      headers: { Authorization: `Bearer ${tokens.ingest_token}`, 'X-Delivery-Id': 'one-stalled-delivery' },
      body: '{}',
    });
    assert.equal(response.status, 202);
    t.mock.method(Date, 'now', () => realNow() + 16 * 60_000);
    const alerted = () => errors.mock.calls.some(({ arguments: args }) =>
      String(args[0]).includes('ONCALL_BACKLOG') && String(args[1]).includes('"pending":1,'));
    // Polls until the alarm fires; the bound (60 s) only catches a real hang on a loaded runner.
    for (let attempt = 0; attempt < 600 && !alerted(); attempt++) await delay(100);
    assert.ok(alerted(), 'the alarm should report a single stalled delivery');
  } finally {
    await single.dispose();
    await rm(singleDir, { recursive: true, force: true });
  }
});

test('drain health reports backlog age and a stale poller heartbeat without mail content', async () => {
  const healthDir = await mkdtemp(resolve(root, '.local/tmp/oncall-health-'));
  const single = await createFixture({ ...spec, dataDir: healthDir });
  const realNow = Date.now.bind(Date);
  try {
    const tokens = await json(await single.fetch('/api/oncall-alerts/config', {
      method: 'POST',
      headers: { Authorization: `Bearer ${spec.env.HUB2_BOOTSTRAP_TOKEN}` },
      body: '{}',
    }));
    const health = async (token: string) => single.fetch('/api/oncall-alerts/health', {
      headers: { Authorization: `Bearer ${token}` },
    });
    const anonymous = await single.fetch('/api/oncall-alerts/health');
    assert.equal(anonymous.status, 401, await anonymous.clone().text());
    assert.equal((await health('x'.repeat(40))).status, 401);

    const never = await json(await health(tokens.ingest_token));
    assert.deepEqual(never.problems, ['poller_stale']);
    assert.equal(never.last_poll_at, null);
    assert.equal(never.pending, 0);
    assert.equal(never.oldest_unprocessed_age_sec, null);
    assert.equal(never.inbox_unprocessed_count, null);
    assert.equal(never.watchdog_consecutive_failures, null);
    assert.equal(never.host_report_age_ms, null);

    // Host report POST requires poll_token and strictly non-negative integers.
    assert.equal((await single.fetch('/api/oncall-alerts/health', {
      method: 'POST',
      headers: { Authorization: `Bearer ${tokens.ingest_token}` },
      body: JSON.stringify({ inbox_unprocessed_count: 0, oldest_unprocessed_age_sec: 0, watchdog_consecutive_failures: 0 }),
    })).status, 401);
    assert.equal((await single.fetch('/api/oncall-alerts/health', {
      method: 'POST',
      headers: { Authorization: `Bearer ${tokens.poll_token}` },
      body: JSON.stringify({ inbox_unprocessed_count: -1, oldest_unprocessed_age_sec: 0, watchdog_consecutive_failures: 0 }),
    })).status, 400);

    assert.equal((await single.fetch('/api/oncall-alerts/offers', {
      headers: { Authorization: `Bearer ${tokens.poll_token}` },
    })).status, 200);
    const fresh = await json(await health(tokens.poll_token));
    assert.equal(fresh.healthy, true);
    assert.deepEqual(fresh.problems, []);
    assert.equal(fresh.host_report_age_ms, null);

    assert.equal((await single.fetch('/api/oncall-alerts/health', {
      method: 'POST',
      headers: { Authorization: `Bearer ${tokens.poll_token}` },
      body: JSON.stringify({
        inbox_unprocessed_count: 0,
        oldest_unprocessed_age_sec: 0,
        watchdog_consecutive_failures: 0,
        extra_ignored: 'never stored',
      }),
    })).status, 200);
    const withEmptyHost = await json(await health(tokens.ingest_token));
    assert.equal(withEmptyHost.healthy, true);
    assert.equal(withEmptyHost.inbox_unprocessed_count, 0);
    assert.equal(withEmptyHost.oldest_unprocessed_age_sec, 0);
    assert.equal(withEmptyHost.watchdog_consecutive_failures, 0);
    assert.ok(typeof withEmptyHost.host_report_age_ms === 'number' && withEmptyHost.host_report_age_ms >= 0);

    assert.equal((await single.fetch('/api/oncall-alerts/health', {
      method: 'POST',
      headers: { Authorization: `Bearer ${tokens.poll_token}` },
      body: JSON.stringify({
        inbox_unprocessed_count: 2,
        oldest_unprocessed_age_sec: 1900,
        watchdog_consecutive_failures: 3,
      }),
    })).status, 200);
    const degradedHost = await json(await health(tokens.poll_token));
    assert.equal(degradedHost.healthy, false);
    assert.deepEqual(degradedHost.problems, ['oldest_unprocessed_over_30m', 'watchdog_failing']);
    assert.equal(degradedHost.inbox_unprocessed_count, 2);
    assert.equal(degradedHost.oldest_unprocessed_age_sec, 1900);
    assert.equal(degradedHost.watchdog_consecutive_failures, 3);

    assert.equal((await single.fetch('/webhooks/oncall', {
      method: 'POST',
      headers: { Authorization: `Bearer ${tokens.ingest_token}`, 'X-Delivery-Id': 'health-canary' },
      body: JSON.stringify({ subject: 'secret subject', text: 'secret body' }),
    })).status, 202);
    const later = realNow() + 11 * 60_000;
    Date.now = () => later;
    const response = await health(tokens.ingest_token);
    const raw = await response.text();
    assert.ok(!raw.includes('secret'));
    assert.ok(!raw.includes('never stored'));
    const stale = JSON.parse(raw);
    assert.equal(stale.healthy, false);
    assert.deepEqual(stale.problems, [
      'backlog_stale',
      'poller_stale',
      'oldest_unprocessed_over_30m',
      'watchdog_failing',
      'host_report_stale',
    ]);
    assert.equal(stale.pending, 1);
    assert.ok(stale.oldest_pending_ms >= 10 * 60_000);
    assert.ok(stale.poll_age_ms >= 10 * 60_000);
    assert.ok(stale.host_report_age_ms >= 10 * 60_000);
  } finally {
    Date.now = realNow;
    await single.dispose();
    await rm(healthDir, { recursive: true, force: true });
  }
});

test('oncall ingest accepts large 60 KB dev-mailbox payloads with duplicated text/text_body and rejects bodies over 512 KiB', async () => {
  const largeDir = await mkdtemp(resolve(root, '.local/tmp/oncall-large-'));
  const single = await createFixture({ ...spec, dataDir: largeDir });
  try {
    const tokens = await json(await single.fetch('/api/oncall-alerts/config', {
      method: 'POST',
      headers: { Authorization: `Bearer ${spec.env.HUB2_BOOTSTRAP_TOKEN}` },
      body: '{}',
    }));

    // Regression for dev-mailbox:06c41b878a351c1c73f4a6a8877b4a748ea2930db77fe84d81692465ed62cfb8
    // (37 KB digest -> 76.8 KB JSON) and full 60,000-char Dapier BODY_LIMIT emails
    // (~125+ KB JSON, exceeding both the former 64 KiB ingest cap and 96 KiB default forward cap).
    const digestLine = '- contabo-ci-2 retired-cmp-unmatched@file: 2026-12-20 12:15:00 UTC to 2026-12-20 12:16:00 UTC (60s, ~15 responses)\r\n';
    const fullText = ('Short Traefik 502/503/504 windows from VictoriaMetrics:\r\n' + digestLine.repeat(600)).slice(0, 60_000);
    assert.equal(fullText.length, 60_000);
    const devPayload = {
      from: 'DTC Alerts <alerts@dtcdev.click>',
      to: 'dev@dtcdev.click',
      subject: '[contabo-deadman] daily short 503 digest',
      snippet: fullText.replace(/\s+/g, ' ').slice(0, 200),
      date: '2026-12-21T07:05:07+00:00',
      message_id: '<010001a2976b14e5-afa90453-4706-4d65-a19b-0be73682063a-000000@email.amazonses.com>',
      'message-id': '<010001a2976b14e5-afa90453-4706-4d65-a19b-0be73682063a-000000@email.amazonses.com>',
      text: fullText,
      text_body: fullText,
      attachments: [],
    };
    const serialized = JSON.stringify(devPayload);
    assert.ok(Buffer.byteLength(serialized, 'utf8') > 98_304, 'payload must exceed former 64 KiB and 96 KiB limits');

    const deliveryKey = '3d3620cd4a69859ab50209e527e31e701e1a77ac46346073989202401ad91ccc';
    const accepted = await single.fetch('/webhooks/oncall', {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${tokens.ingest_token}`,
        'Content-Type': 'application/json',
        'X-Delivery-Id': deliveryKey,
      },
      body: serialized,
    });
    assert.equal(accepted.status, 202);
    const acceptedBody = await json(accepted);
    assert.equal(acceptedBody.status, 'pending');

    const offers = await json(await single.fetch('/api/oncall-alerts/offers', {
      headers: { Authorization: `Bearer ${tokens.poll_token}` },
    }));
    assert.equal(offers.offers.length, 1);
    assert.equal(offers.offers[0].payload.text.length, 60_000);
    assert.equal(offers.offers[0].payload.text_body, fullText);

    const ack = await single.fetch(`/api/oncall-alerts/${offers.offers[0].delivery_id}/ack`, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${tokens.poll_token}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({ lease_token: offers.offers[0].lease_token }),
    });
    assert.equal(ack.status, 200);

    // Unauthenticated oversized bodies are refused at the edge with 401 before buffering.
    const oversizedBody = JSON.stringify({ text: 'x'.repeat(530_000) });
    const unauthOversized = await single.fetch('/webhooks/oncall', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Delivery-Id': 'unauth-oversized' },
      body: oversizedBody,
    });
    assert.equal(unauthOversized.status, 401);

    // Authenticated bodies exceeding ONCALL_INGEST_BODY_LIMIT (512 KiB) fail with 413 body_too_large.
    const tooLarge = await single.fetch('/webhooks/oncall', {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${tokens.ingest_token}`,
        'Content-Type': 'application/json',
        'X-Delivery-Id': 'oversized-delivery',
      },
      body: oversizedBody,
    });
    assert.equal(tooLarge.status, 413);
    assert.equal((await json(tooLarge)).error, 'body_too_large');
  } finally {
    await single.dispose();
    await rm(largeDir, { recursive: true, force: true });
  }
});
