import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { MeteredDb } from '../src/db.ts';
import { PICKER_ALERT_SCHEMA, PickerAlerts, PICKER_ALERT_RECIPIENT, PICKER_ALERT_QUIET_MS, pickerAlertCauses } from '../src/picker-alerts.ts';

// A health exclusion (quota) that removed a requested route: narrow pools with it are degraded.
const QUOTA = [{ policy_id: 'zai-glm-5-3-flash', account_id: 'zai-central', reason: 'quota_below_minimum' }];

function fixture() {
  const sqlite = new DatabaseSync(':memory:');
  const db = new MeteredDb({ exec(query: string, ...args: unknown[]) {
    const statement = sqlite.prepare(query);
    if (statement.columns().length) {
      const rows = statement.all(...args as any[]);
      return { toArray: () => rows, rowsRead: rows.length, rowsWritten: 0 };
    }
    const result = statement.run(...args as any[]);
    return { toArray: () => [], rowsRead: 0, rowsWritten: Number(result.changes) };
  } } as any);
  const state = { storage: { transactionSync<T>(fn: () => T): T {
    sqlite.exec('BEGIN');
    try {
      const result = fn();
      sqlite.exec('COMMIT');
      return result;
    } catch (error) {
      sqlite.exec('ROLLBACK');
      throw error;
    }
  } } } as DurableObjectState;
  for (const statement of PICKER_ALERT_SCHEMA) db.run(statement);
  const reopen = () => new PickerAlerts(db, state);
  return { sqlite, db, collector: reopen(), reopen };
}

function pick(operation: string, models = ['model-a'], project = 'project-a', attempt: 0 | 1 = 0) {
  const selected = { policy_id: 'policy-0', policy_version: 1, machine_id: 'host-1', attempt,
    model: models[0], engine: 'codex', effort: 'medium' };
  const pool = models.map((model, index) => ({ policy_id: 'policy-' + index, model,
    engine: 'codex', effort: 'medium', weight: 1, share: 1 / models.length }));
  return { project_id: project, operation_id: operation, attempt, committed_at: 100,
    picker: { ...selected, pool, history: [selected], pool_degraded: new Set(models).size < 3 } };
}

test('global receipt order and cumulative occurrences survive reopening and replay', async t => {
  const f = fixture();
  t.after(() => f.sqlite.close());
  const a = pick('op-a'), b = pick('op-b', ['model-a', 'model-b'], 'project-b');
  // Producer clock order cannot reorder accepted committed picks.
  b.committed_at = 1;
  assert.equal(f.collector.record(a, 100, QUOTA).receipt_seq, 1);
  assert.equal(f.collector.record(b, 100, QUOTA).receipt_seq, 2);
  assert.equal(f.collector.record(pick('op-c'), 100, QUOTA).occurrence_watermark, 1);
  const before = f.collector.counters();
  assert.equal(f.reopen().record(a, 200).replay, true);
  assert.deepEqual(f.collector.counters(), before);
  f.collector.record(pick('op-d'), 100, QUOTA);
  assert.equal((await f.reopen().offers(100)).length, 1);
  f.collector.record(pick('healthy', ['model-a', 'model-b', 'model-c']), 100, QUOTA);
  assert.equal(f.collector.counters().consecutive_degraded, 0);
  // Same cause inside the quiet window: deduplicated, no second delivery.
  for (const id of ['quiet-a', 'quiet-b', 'quiet-c']) f.reopen().record(pick(id), 100, QUOTA);
  assert.equal(f.collector.counters().occurrence_watermark, 1);
  f.collector.record(pick('healthy-2', ['model-a', 'model-b', 'model-c']), 100, QUOTA);
  // Cause persisting past the stated window alerts again.
  for (const id of ['next-a', 'next-b', 'next-c']) f.reopen().record(pick(id), 100 + PICKER_ALERT_QUIET_MS, QUOTA);
  assert.deepEqual(f.collector.counters(), { total_picks: 12, degraded_picks: 10,
    consecutive_degraded: 3, occurrence_watermark: 2, receipt_watermark: 12 });
  assert.equal(f.sqlite.prepare('SELECT COUNT(*) AS n FROM picker_alert_deliveries').get()!.n, 2);
});

test('identity separates attempts and projects while changed immutable facts conflict', t => {
  const f = fixture();
  t.after(() => f.sqlite.close());
  f.collector.record(pick('same'));
  f.collector.record(pick('same', ['model-a'], 'project-b'));
  f.collector.record(pick('same', ['model-a'], 'project-a', 1));
  const before = f.collector.counters();
  const changed = pick('same');
  changed.committed_at++;
  assert.throws(() => f.collector.record(changed), /picker_receipt_conflict/);
  assert.throws(() => f.collector.record(pick('same', ['model-a', 'model-b'])), /picker_receipt_conflict/);
  assert.deepEqual(f.collector.counters(), before);
});

test('canonical repository project keys preserve their slash and bounded operation identity', t => {
  const f = fixture();
  t.after(() => f.sqlite.close());
  const facts = pick('start:1234', ['model-a'], 'DataTalksClub/agent-hub');
  assert.equal(f.collector.record(facts).replay, false);
  assert.equal(f.collector.record(facts).replay, true);
  const stored = f.sqlite.prepare('SELECT project_id FROM picker_receipts').get()!;
  assert.equal(stored.project_id, 'DataTalksClub/agent-hub');
  assert.throws(() => f.collector.record({ ...facts, operation_id: 'start/1234' }), /invalid_picker_receipt/);
  for (const project_id of ['x'.repeat(181), 'org/repo\n', ' org/repo']) {
    assert.throws(() => f.collector.record({ ...facts, project_id }), /invalid_picker_receipt/);
  }
  assert.equal(f.collector.counters().total_picks, 1);
});

test('transaction failure rolls back receipt, occurrence, counters, and replay state', t => {
  const f = fixture();
  t.after(() => f.sqlite.close());
  f.collector.record(pick('a'), 100, QUOTA);
  f.collector.record(pick('b'), 100, QUOTA);
  f.sqlite.exec("CREATE TRIGGER fail_alert BEFORE INSERT ON picker_alert_deliveries BEGIN SELECT RAISE(ABORT,'injected'); END");
  assert.throws(() => f.collector.record(pick('c'), 100, QUOTA), /injected/);
  assert.equal(f.collector.counters().total_picks, 2);
  assert.equal(f.collector.counters().occurrence_watermark, 0);
  f.sqlite.exec('DROP TRIGGER fail_alert');
  const recovered = f.collector.record(pick('c'), 100, QUOTA);
  assert.equal(recovered.replay, false);
  assert.equal(recovered.occurrence_watermark, 1);
});

test('facts are bounded and whitelisted and degradation counts distinct models', t => {
  const f = fixture();
  t.after(() => f.sqlite.close());
  const facts = pick('a', ['model-a', 'model-a', 'model-b']);
  (facts as any).token = 'private-marker';
  (facts.picker as any).raw_quota = 'private-marker';
  (facts.picker.pool[0] as any).secret = 'private-marker';
  f.collector.record(facts, 100, QUOTA);
  const stored = f.sqlite.prepare('SELECT facts_json FROM picker_receipts').get()!.facts_json as string;
  assert.equal(stored.includes('private-marker'), false);
  assert.equal(f.collector.counters().degraded_picks, 1);
  const oversized = pick('b');
  oversized.picker.pool[0].model = 'a'.repeat(1000);
  assert.throws(() => f.collector.record(oversized), /invalid_picker_receipt/);
  const wrongFlag = pick('c');
  wrongFlag.picker.pool_degraded = false;
  assert.throws(() => f.collector.record(wrongFlag), /invalid_picker_receipt/);
  assert.throws(() => f.collector.record({ ...pick('d'), attempt: 1 }), /invalid_picker_receipt/);
  assert.throws(() => f.collector.record({ ...pick('d'), project_id: '' }), /invalid_picker_receipt/);
  assert.equal(f.collector.counters().total_picks, 1);
});

test('leases serialize pollers and fence stale receipts, retries, and acknowledgements', async t => {
  const f = fixture();
  t.after(() => f.sqlite.close());
  for (const id of ['a', 'b', 'c']) f.collector.record(pick(id), 100, QUOTA);
  const polls = await Promise.all([f.collector.offers(100), f.reopen().offers(100)]);
  assert.equal(polls[0].length + polls[1].length, 1);
  const offer = [...polls[0], ...polls[1]][0];
  assert.equal(offer.recipient, PICKER_ALERT_RECIPIENT);
  assert.equal(offer.payload.to, PICKER_ALERT_RECIPIENT);
  await assert.rejects(f.collector.settle(1, '0'.repeat(64), 'ack', 200), /lease_conflict/);
  assert.deepEqual(await f.collector.settle(1, offer.lease_token, 'nack', 200), { replay: false, delivered: false });
  assert.deepEqual(await f.collector.settle(1, offer.lease_token, 'nack', 200), { replay: true, delivered: false });
  assert.equal((await f.collector.offers(15_199)).length, 0);
  const retry = (await f.reopen().offers(15_200))[0];
  assert.equal(retry.attempt, 2);
  await assert.rejects(f.collector.settle(1, offer.lease_token, 'ack', 15_201), /lease_conflict/);
  await assert.rejects(f.collector.settle(1, retry.lease_token, 'ack', retry.lease_until), /lease_conflict/);
  const expired = (await f.reopen().offers(retry.lease_until))[0];
  await f.collector.settle(1, expired.lease_token, 'ack', expired.lease_until - 1);
  assert.deepEqual(await f.reopen().settle(1, expired.lease_token, 'ack', expired.lease_until),
    { replay: true, delivered: true });
  await assert.rejects(f.collector.settle(1, retry.lease_token, 'ack', expired.lease_until), /lease_conflict/);
  assert.equal((await f.collector.offers(expired.lease_until)).length, 0);
  assert.equal(f.collector.counters().occurrence_watermark, 1);
});

test('invalid bounds and lease inputs leave cumulative state and delivery unchanged', async t => {
  const f = fixture();
  t.after(() => f.sqlite.close());
  for (const id of ['a', 'b', 'c']) f.collector.record(pick(id), 100, QUOTA);
  const before = f.collector.counters();
  await assert.rejects(f.collector.offers(100, 11), /invalid_picker_alert_limit/);
  await assert.rejects(f.collector.offers(Number.MAX_SAFE_INTEGER), /invalid_picker_timestamp/);
  await assert.rejects(f.collector.settle(1, null as any, 'ack', 100), /invalid_picker_alert_receipt/);
  assert.throws(() => f.collector.record(pick('d'), -1), /invalid_picker_timestamp/);
  assert.deepEqual(f.collector.counters(), before);
  assert.equal((await f.collector.offers(100))[0].attempt, 1);
});

test('coverage epochs reset only the consecutive streak and preserve cumulative receipts and occurrences', t => {
  const f=fixture();t.after(()=>f.sqlite.close());
  f.collector.beginCoverage('epoch-a',100);
  for(const id of ['a','b','c','d'])f.collector.record(pick(id), 100, QUOTA);
  const before=f.collector.counters();
  f.reopen().beginCoverage('epoch-a',200);
  assert.deepEqual(f.collector.counters(),before);
  assert.deepEqual(f.collector.coverage(),{available:true,epoch:'epoch-a',since:100});
  f.reopen().beginCoverage('epoch-b',300);
  assert.deepEqual(f.collector.counters(),{...before,consecutive_degraded:0});
  assert.deepEqual(f.collector.coverage(),{available:true,epoch:'epoch-b',since:300});
  for(const id of ['e','f','g'])f.collector.record(pick(id), 300 + PICKER_ALERT_QUIET_MS, QUOTA);
  assert.equal(f.collector.counters().occurrence_watermark,2);
});

test('committed draw response, immutable input and collector effects share one transaction',t=>{
  const f=fixture();t.after(()=>f.sqlite.close());
  const facts=pick('a'),response={route:{model:'model-a'},diagnostics:{pool:['synthetic']}};
  f.sqlite.exec("CREATE TRIGGER fail_draw BEFORE INSERT ON picker_draws BEGIN SELECT RAISE(ABORT,'draw-injected'); END");
  assert.throws(()=>f.collector.commitDraw(facts,'digest-a',response,100),/draw-injected/);
  assert.equal(f.collector.counters().total_picks,0);
  assert.equal(f.collector.replayDraw('project-a','a',0,'digest-a'),undefined);
  f.sqlite.exec('DROP TRIGGER fail_draw');
  assert.deepEqual(f.collector.commitDraw(facts,'digest-a',response,100),response);
  assert.deepEqual(f.collector.replayDraw('project-a','a',0,'digest-a'),response);
  assert.throws(()=>f.collector.replayDraw('project-a','a',0,'digest-b'),/picker_draw_conflict/);
  assert.equal(f.collector.counters().total_picks,1);
});


function diagnosticDbImage(sqlite: DatabaseSync) {
  const names=sqlite.prepare("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").all() as any[];
  return JSON.stringify(names.map(row=>[row.name,sqlite.prepare('SELECT * FROM "'+row.name.replaceAll('"','""')+'"').all()]));
}
function diagnosticResponse(excluded:unknown=[]) {
  return {route:{policy_id:'claude-opus-medium',account_id:'SENTINEL_TOKEN_account',quota_remaining:987},
    diagnostics:{excluded,weights:'SENTINEL_TOKEN_weights',quota:'SENTINEL_TOKEN_quota'},
    prompt:'SENTINEL_TOKEN_prompt',argv:['SENTINEL_TOKEN_argv'],cwd:'SENTINEL_TOKEN_cwd',
    env:{TOKEN:'SENTINEL_TOKEN_environment'}};
}
test('draw diagnostics read newest bounded committed rows without any state or secret projection',async t=>{
  const f=fixture();t.after(()=>f.sqlite.close());
  for(let n=1;n<=12;n++){
    const facts=pick('SENTINEL_TOKEN_operation_'+n);facts.committed_at=10000+n;
    f.collector.commitDraw(facts,'d'.repeat(64),diagnosticResponse([
      {policy_id:'claude-opus-medium',account_id:'SENTINEL_TOKEN_account',reason:'goal_not_advertised'},
      {policy_id:'SENTINEL_TOKEN_policy',reason:'SENTINEL_TOKEN_reason'}]));
  }
  const before=diagnosticDbImage(f.sqlite),changes=f.sqlite.prepare('SELECT total_changes() AS n').get()!.n;
  const page=await f.collector.drawDiagnostics();assert.equal(page.items.length,10);assert.equal(page.items[0].receipt_seq,12);
  assert.equal(page.items[9].receipt_seq,3);assert.equal(page.has_more,true);assert.equal(page.absence_authority,false);
  assert.deepEqual(page.items[0].exclusions,[{policy_id:'claude-opus-medium',reason:'goal_not_advertised'},
    {policy_id:null,reason:'unknown_reason'}]);
  assert.equal(page.items[0].status,'unknown_exclusion');assert.equal(page.items[0].committed_at_ms,10012);
  assert.match(page.items[0].draw_id,/^[0-9a-f]{64}$/);assert.ok(!JSON.stringify(page).includes('SENTINEL_TOKEN'));
  const since=await f.collector.drawDiagnostics(2,10);assert.deepEqual(since.items.map(row=>row.receipt_seq),[12,11]);
  assert.equal(since.has_more,false);assert.equal(since.order,'newest_receipt_first');
  assert.equal(diagnosticDbImage(f.sqlite),before);assert.equal(f.sqlite.prepare('SELECT total_changes() AS n').get()!.n,changes);
  for(const [limit,since] of [[0,0],[26,0],[1,-1],[1,NaN],[1,Number.MAX_SAFE_INTEGER+1]])
    await assert.rejects(f.collector.drawDiagnostics(limit,since),/invalid_picker_diagnostic_query/);
});
test('draw diagnostics old malformed oversized and missing receipt rows stay explicit unknown',async t=>{
  const f=fixture();t.after(()=>f.sqlite.close());
  const insert=(op:string,response:string)=>f.db.run('INSERT INTO picker_draws VALUES(?,?,?,?,?)','project-a',op,0,'d'.repeat(64),response);
  insert('orphan',JSON.stringify(diagnosticResponse([{policy_id:'codex-luna-max',reason:'codex_reserve'}])));
  insert('malformed','{"diagnostics":{"excluded":[]},"diagnostics":{"excluded":[]}}');
  insert('oversized',JSON.stringify({prompt:'SENTINEL_TOKEN'.repeat(10000)}));
  insert('no-diagnostics',JSON.stringify({old:true}));
  insert('too-many',JSON.stringify(diagnosticResponse(Array(33).fill({policy_id:'go-muse',reason:'quota_below_minimum'}))));
  insert('malformed-entry',JSON.stringify(diagnosticResponse([null])));
  for(const [op,sequence,time] of [['nonpositive',0,1],['corrupt-time',-1,1.5]] as const){
    insert(op,JSON.stringify(diagnosticResponse([])));
    f.db.run('INSERT INTO picker_receipts(receipt_seq,project_id,operation_id,attempt,facts_json) VALUES(?,?,?,?,?)',
      sequence,'project-a',op,0,JSON.stringify({project_id:'project-a',operation_id:op,attempt:0,committed_at:time}));
  }
  const before=diagnosticDbImage(f.sqlite),result=await f.collector.drawDiagnostics(25);
  assert.equal(result.items.length,8,'LEFT JOIN retains orphaned old rows as unknown, not a fabricated empty result');
  for(const row of result.items){assert.equal(row.receipt_seq,null);if(row.committed_at_ms!==null)assert.equal(row.committed_at_ms,1);}
  const states=new Map(result.items.map(row=>[row.status,row]));
  assert.ok(states.has('unknown_receipt_metadata'));assert.equal(states.get('malformed_response')!.exclusions,null);
  assert.equal(states.get('oversized_response')!.exclusions,null);assert.equal(states.get('diagnostics_unavailable')!.exclusions,null);
  assert.equal(states.get('oversized_exclusions')!.exclusions,null);
  assert.deepEqual(states.get('unknown_exclusion')!.exclusions,[{policy_id:null,reason:'malformed_exclusion'}]);
  assert.ok(!JSON.stringify(result).includes('SENTINEL_TOKEN'));assert.equal(result.absence_authority,false);
  assert.equal(diagnosticDbImage(f.sqlite),before);
});


test('draw diagnostics finite windows keep recent receipts and key-window orphan unknowns distinct',async t=>{
  const f=fixture();t.after(()=>f.sqlite.close());
  for(let n=1;n<=100;n++){
    const facts=pick('ordered-'+String(n).padStart(3,'0'));facts.committed_at=10000+n;
    f.collector.commitDraw(facts,'d'.repeat(64),diagnosticResponse([]));
  }
  const receiptOnly=pick('old-format-receipt-only');receiptOnly.committed_at=10101;
  f.collector.record(receiptOnly); // Genuine older producer format lacks a full response row.
  for(const project of ['a-before-window','z-inside-window'])f.db.run('INSERT INTO picker_draws VALUES(?,?,?,?,?)',
    project,'orphan',0,'d'.repeat(64),JSON.stringify(diagnosticResponse([])));
  const before=diagnosticDbImage(f.sqlite),changes=f.sqlite.prepare('SELECT total_changes() AS n').get()!.n;
  const recent=await f.collector.drawDiagnostics(2);
  assert.deepEqual(recent.items.map(row=>row.receipt_seq),[101,100]);
  assert.equal(recent.items[0].status,'missing_response');assert.equal(recent.items[0].exclusions,null);
  assert.equal(recent.items[0].committed_at_ms,10101);assert.equal(recent.has_more,true);
  assert.equal(recent.window_size,3);assert.equal(recent.max_candidates,6);
  assert.deepEqual(recent.windows,['newest_receipt_sequence','descending_composite_draw_key_orphans']);
  // Filtering never expands the windows or scans back to find enough matches.
  // Only the lexically-high orphan is in this bounded key window; it is NOT
  // a chronological newest-orphan claim, nor proof the older orphan is absent.
  const filtered=await f.collector.drawDiagnostics(1,100000);
  assert.equal(filtered.items.length,1);assert.equal(filtered.items[0].status,'unknown_receipt_metadata');
  assert.equal(filtered.items[0].receipt_seq,null);assert.equal(filtered.items[0].committed_at_ms,null);
  assert.equal(filtered.absence_authority,false);assert.ok(filtered.limitations.includes('orphan_key_window_not_chronological'));
  assert.ok(filtered.limitations.includes('older_rows_outside_windows_not_searched'));
  assert.equal(diagnosticDbImage(f.sqlite),before);assert.equal(f.sqlite.prepare('SELECT total_changes() AS n').get()!.n,changes);
});


test('request-scoped narrowing without health exclusions is never degraded (t4308u root cause)', t => {
  const f = fixture(); t.after(() => f.sqlite.close());
  // Pinned single-model starts: the request narrowed the pool, not health.
  for (const id of ['pin-a', 'pin-b', 'pin-c', 'pin-d']) f.collector.record(pick(id), 100);
  for (const id of ['cap-a', 'cap-b', 'cap-c']) f.collector.record(pick(id), 100,
    [{ policy_id: 'claude-opus-medium', account_id: 'claude', reason: 'capability_not_advertised' }]);
  assert.deepEqual(f.collector.counters(), { total_picks: 7, degraded_picks: 0,
    consecutive_degraded: 0, occurrence_watermark: 0, receipt_watermark: 7 });
  assert.equal(f.sqlite.prepare('SELECT COUNT(*) AS n FROM picker_alert_deliveries').get()!.n, 0);
});

test('alerts are deduplicated per cause, carry the excluded accounts and re-fire on cause change', async t => {
  const f = fixture(); t.after(() => f.sqlite.close());
  const zai = QUOTA, both = [...QUOTA, { policy_id: 'codex-sol-medium', account_id: 'codex', reason: 'codex_reserve' }];
  // Simulated degraded pool: ten consecutive degraded picks with one cause = one alert.
  for (let i = 0; i < 10; i++) f.collector.record(pick('z' + i), 1000 + i, zai);
  assert.equal(f.collector.counters().occurrence_watermark, 1);
  const [first] = await f.collector.offers(2000);
  assert.equal(first.payload.subject, 'Hub picker pool degraded: zai-central=quota_below_minimum');
  assert.deepEqual((first.payload as any).alerts, [{ kind: 'pool_degraded', key: 'pool:zai-central=quota_below_minimum',
    causes: [{ account_id: 'zai-central', reason: 'quota_below_minimum', policy_ids: ['zai-glm-5-3-flash'] }],
    action: 'Wait for quota/engine recovery or add capacity; no relogin needed for zai-central=quota_below_minimum',
    repeat_after_ms: PICKER_ALERT_QUIET_MS }]);
  assert.equal((first.payload as any).quiet_period_ms, PICKER_ALERT_QUIET_MS);
  // A different cause (codex also out) alerts immediately, then it is quiet too.
  for (let i = 0; i < 6; i++) f.collector.record(pick('b' + i), 3000 + i, both);
  assert.equal(f.collector.counters().occurrence_watermark, 2);
  const [second] = await f.collector.offers(4000);
  assert.equal(second.payload.subject, 'Hub picker pool degraded: codex=codex_reserve,zai-central=quota_below_minimum');
  // Back to the first cause inside its window: still quiet.
  for (let i = 0; i < 3; i++) f.collector.record(pick('again' + i), 5000 + i, zai);
  assert.equal(f.collector.counters().occurrence_watermark, 2);
  // Past the window: the persisting cause alerts once more.
  for (let i = 0; i < 3; i++) f.collector.record(pick('late' + i), 1000 + PICKER_ALERT_QUIET_MS + i, zai);
  assert.equal(f.collector.counters().occurrence_watermark, 3);
});

test('a confirmed exhausted account is a health cause (intake 8146b538): it degrades a narrow pool and stays a named diagnostic', async t => {
  const f = fixture(); t.after(() => f.sqlite.close());
  const exhausted = [{ policy_id: 'claude-opus-medium', account_id: 'claude', reason: 'quota_exhausted' }];
  // Before the fix this pick was a silent request pin: the zero-quota row was only an advisory.
  for (let i = 0; i < 3; i++) {
    const facts = pick('x' + i); facts.committed_at = 100 + i;
    f.collector.commitDraw(facts, 'd'.repeat(64), diagnosticResponse(exhausted), 100 + i);
  }
  assert.equal(f.collector.counters().degraded_picks, 3);
  const [alert] = await f.collector.offers(1000);
  assert.equal(alert.payload.subject, 'Hub picker pool degraded: claude=quota_exhausted');
  assert.deepEqual((alert.payload as any).alerts[0].causes,
    [{ account_id: 'claude', reason: 'quota_exhausted', policy_ids: ['claude-opus-medium'] }]);
  assert.equal((alert.payload as any).alerts[0].action,
    'Wait for quota/engine recovery or add capacity; no relogin needed for claude=quota_exhausted');
  const page = await f.collector.drawDiagnostics(10);
  assert.equal(page.items[0].status, 'observed');
  assert.deepEqual(page.items[0].exclusions, [{ policy_id: 'claude-opus-medium', reason: 'quota_exhausted' }]);
});

test('expired credential is one actionable alert with the relogin path even on a wide pool', async t => {
  const f = fixture(); t.after(() => f.sqlite.close());
  const expired = [{ policy_id: 'codex-sol-medium', account_id: 'codex', reason: 'credential_expired' },
    { policy_id: 'codex-luna-max', account_id: 'codex', reason: 'credential_expired' }];
  const wide = ['model-a', 'model-b', 'model-c'];
  for (let i = 0; i < 20; i++) f.collector.record(pick('w' + i, wide), 100 + i, expired);
  assert.equal(f.collector.counters().degraded_picks, 0);
  assert.equal(f.collector.counters().occurrence_watermark, 1);
  const offers = await f.collector.offers(500);
  assert.equal(offers.length, 1);
  const alert = (offers[0].payload as any).alerts[0];
  assert.equal(offers[0].payload.subject, 'Hub credential needs relogin: codex=credential_expired');
  assert.equal(alert.kind, 'credential');
  assert.deepEqual(alert.causes, [{ account_id: 'codex', reason: 'credential_expired', policy_ids: ['codex-luna-max', 'codex-sol-medium'] }]);
  assert.match(alert.action, /hub engines add --provider codex --label codex --auth-file/);
  assert.match(alert.action, /hub engines list/);
});

test('cause projection keeps only health reasons and bounded public identifiers', () => {
  assert.deepEqual(pickerAlertCauses([
    { policy_id: 'go-muse', account_id: 'shared-go', reason: 'engine_unhealthy', token: 'secret' },
    { policy_id: 'x', account_id: 'bad account\n', reason: 'credential_expired' },
    { policy_id: 'y', account_id: 'claude', reason: 'deep_prefers_strong_model' },
    'garbage', null,
  ]), [
    { account_id: 'shared-go', reason: 'engine_unhealthy', policy_ids: ['go-muse'] },
    { account_id: 'unknown', reason: 'credential_expired', policy_ids: ['x'] },
  ]);
  assert.deepEqual(pickerAlertCauses(undefined), []);
});

test('pinned narrow picks neither count nor reset a health streak; wide pools reset it', t => {
  const f = fixture(); t.after(() => f.sqlite.close());
  f.collector.record(pick('d1'), 100, QUOTA);
  f.collector.record(pick('pinned'), 100);
  f.collector.record(pick('d2'), 100, QUOTA);
  assert.equal(f.collector.counters().consecutive_degraded, 2);
  f.collector.record(pick('d3'), 100, QUOTA);
  assert.equal(f.collector.counters().occurrence_watermark, 1);
  f.collector.record(pick('wide', ['model-a', 'model-b', 'model-c']), 100);
  assert.equal(f.collector.counters().consecutive_degraded, 0);
});

test('credential causes from advisories alert and every action stays deliverable', async t => {
  const f = fixture(); t.after(() => f.sqlite.close());
  // Every candidate failed: the picker kept them and moved the exclusion to advisories.
  f.collector.record(pick('all-expired'), 100, [],
    [{ policy_id: 'claude-opus-medium', account_id: 'claude', reason: 'engine_auth_expired' }]);
  const [offer] = await f.collector.offers(200);
  assert.equal((offer.payload as any).alerts[0].kind, 'credential');
  assert.match((offer.payload as any).alerts[0].action, /login on the host expired/);
  const many = ['codex-sol-medium:codex', 'claude-opus-medium:claude', 'zai-glm-5-3-flash:zai-central',
    'antigravity-hydrogen-medium:gemini', 'go-muse:shared-go'].flatMap((pair, i) => {
    const [policy_id, account_id] = pair.split(':');
    return [{ policy_id, account_id, reason: 'credential_expired' },
      ...Array.from({ length: 4 }, (_, j) => ({ policy_id, account_id: account_id + '-' + i + j, reason: 'quota_below_minimum' }))];
  });
  for (const id of ['m1', 'm2', 'm3']) f.collector.record(pick(id), 300, many);
  const offers = await f.collector.offers(400);
  for (const alert of offers.flatMap(o => (o.payload as any).alerts)) assert(alert.action.length <= 480, alert.action);
  assert((offers[0].payload.subject as string).length <= 240);
});
