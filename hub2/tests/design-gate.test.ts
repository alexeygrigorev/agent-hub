import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import {
  DESIGN_AC_CANONICAL,
  detectUiTask,
  ensureDesignAc,
  evaluateDesignGate,
  hasDesignAc,
  isUiFilePath,
} from '../src/design-gate.ts';
import { readOnlyBrief } from '../src/merge-gate.ts';
import { ProjectDO } from '../src/project-do.ts';

function makeFixture() {
  const sql = new DatabaseSync(':memory:');
  const ctx: any = {
    storage: {
      sql: {
        exec(query: string, ...args: any[]) {
          const statement = sql.prepare(query);
          return {
            toArray: () => (statement.columns().length ? statement.all(...args) : (statement.run(...args), [])),
          };
        },
      },
      transactionSync(fn: () => unknown) {
        sql.exec('BEGIN');
        try {
          const result = fn();
          sql.exec('COMMIT');
          return result;
        } catch (error) {
          sql.exec('ROLLBACK');
          throw error;
        }
      },
      async getAlarm() { return null; },
      async setAlarm() {},
      async deleteAlarm() {},
    },
    blockConcurrencyWhile: (fn: () => unknown) => Promise.resolve(fn()),
  };
  const admin = { id: 'human:test', kind: 'operator', scopes: ['operator:admin'] };
  const env: any = {
    CONTROL: {
      idFromName: (id: string) => id,
      get: () => ({ fetch: async () => Response.json({ registered: true }) }),
    },
  };
  const project = new ProjectDO(ctx, env);
  const call = (path: string, method = 'GET', body?: unknown, actor = admin) =>
    project.fetch(
      new Request('https://project.test' + path, {
        method,
        headers: { 'Content-Type': 'application/json', 'x-hub2-actor': JSON.stringify(actor) },
        ...(body ? { body: JSON.stringify(body) } : {}),
      }),
    );
  return { sql, project, call, admin };
}

// 1x1 valid PNG (base64)
const PNG_1X1_B64 =
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=';

test('isUiFilePath matches templates, static, frontend, css, tsx and ignores backend/public-cli', () => {
  for (const p of [
    'templates/promotion.html',
    'app/static/main.css',
    'frontend/src/App.tsx',
    'src/components/Card.jsx',
    'styles/theme.scss',
    'views/dashboard.jinja2',
  ]) {
    assert.equal(isUiFilePath(p), true, `expected UI path: ${p}`);
  }
  for (const p of [
    'hub2/src/project-do.ts',
    'host/agent_hub_host/intake.py',
    'public/cli/hub.pyz',
    'docs/SPEC.md',
    'scripts/test-affected-local.sh',
  ]) {
    assert.equal(isUiFilePath(p), false, `expected non-UI path: ${p}`);
  }
});

test('detectUiTask handles flags, UI repos, paths, brief signals, and negation', () => {
  assert.equal(
    detectUiTask({ project: 'org/backend', title: 'Fix DB lock', text: 'SQLite busy timeout', acceptance_criteria: ['Tests pass'] }).ui,
    false,
  );
  assert.equal(
    detectUiTask({ project: 'org/backend', title: 'Fix DB lock', text: 'SQLite busy timeout', acceptance_criteria: ['Tests pass'], ui: true }).ui,
    true,
  );
  assert.equal(
    detectUiTask({ project: 'DataTalksClub/dakit', title: 'Update spacing token', text: 'Adjust panel gap', acceptance_criteria: ['Build green'] }).ui,
    true,
  );
  assert.equal(
    detectUiTask({ project: 'DataTalksClub/dakit', title: 'Update CI workflow', text: 'Pin node version', acceptance_criteria: ['CI green'], ui: false }).ui,
    false,
  );
  assert.equal(
    detectUiTask({
      project: 'org/dataops',
      title: 'Promotion plan',
      text: 'Update templates/promotion.html and static/app.css',
      acceptance_criteria: ['Page renders'],
    }).ui,
    true,
  );
  // Process-only / negated brief does not false-positive
  assert.equal(
    detectUiTask({
      project: 'alexeygrigorev/agent-hub',
      title: 'Design AC process',
      text: 'Process change only. Do not redesign the promotion page.',
      acceptance_criteria: ['Hub enforces gate'],
    }).ui,
    false,
  );
  // Explicit UI changed_files override even ui: false
  assert.equal(
    detectUiTask({
      project: 'org/backend',
      title: 'API tweak',
      text: 'Small tweak',
      acceptance_criteria: ['Done'],
      ui: false,
      changed_files: ['frontend/src/Modal.tsx'],
    }).ui,
    true,
  );
});

test('ensureDesignAc is idempotent and does not duplicate an existing Design AC', () => {
  const first = ensureDesignAc(['Feature works'], true);
  assert.equal(first.added, true);
  assert.equal(first.criteria.length, 2);
  assert.equal(first.criteria[1], DESIGN_AC_CANONICAL);
  assert.equal(hasDesignAc(first.criteria), true);

  const second = ensureDesignAc(first.criteria, true);
  assert.equal(second.added, false);
  assert.deepEqual(second.criteria, first.criteria);

  const custom = ensureDesignAc(['Follow design-review checklist with desktop and mobile screenshots'], true);
  assert.equal(custom.added, false);
});

test('evaluateDesignGate rejects weak evidence and changes_requested, accepts strong evidence', () => {
  assert.equal(evaluateDesignGate({ ui: false, artifacts: [], events: [] }).ok, true);
  assert.equal(evaluateDesignGate({ ui: true, artifacts: [], events: [{ note: 'LGTM, done' }] }).ok, false);
  assert.equal(
    evaluateDesignGate({ ui: true, artifacts: [], events: [{ note: 'Design review: looks fine from the diff, desktop and mobile ok' }] }).ok,
    false,
  );
  assert.equal(
    evaluateDesignGate({
      ui: true,
      artifacts: [],
      events: [
        { evidence: { kind: 'design_review', verdict: 'changes_requested', review_note: 'Spacing off on 360px mobile' } },
        { evidence: { kind: 'design_review', verdict: 'approved', screenshots: ['desktop.png', 'mobile.png'] } },
      ],
    }).ok,
    false,
  );
  assert.equal(
    evaluateDesignGate({
      ui: true,
      artifacts: [],
      events: [{ evidence: { kind: 'design_review', verdict: 'approved', screenshots: ['desktop-1280.png', 'mobile-360.png'] } }],
    }).ok,
    true,
  );
  assert.equal(
    evaluateDesignGate({
      ui: true,
      artifacts: [],
      events: [{ note: 'Design review (dakit): verified desktop 1280px and mobile 360px screenshots (promo-desktop.png, promo-mobile.png), single primary action, APPROVED.' }],
    }).ok,
    true,
  );
});

test('ProjectDO integration: UI intake auto-adds Design AC, refuses close without evidence, and closes with evidence', async () => {
  const { sql, call } = makeFixture();
  try {
    // 1. Create UI intake with ui: true -> Design AC auto-added
    const created = await call('/api/intakes?project=org/dataops', 'POST', {
      key: 'ui-create-1',
      title: 'Simplify promotion form',
      text: 'Simplify the promotion form page.',
      acceptance_criteria: ['Primary CTA is clear'],
      ui: true,
    });
    assert.equal(created.status, 201, await created.clone().text());
    const data: any = await created.json();
    const id = data.intake.id;
    assert.equal(data.intake.acceptance_criteria.length, 2);
    assert.equal(data.intake.acceptance_criteria[1], DESIGN_AC_CANONICAL);
    assert.equal(data.intake.provenance.ui_task, true);

    // 2. Close without evidence -> 409 design_review_required
    const refused = await call(`/api/intakes/${id}`, 'POST', {
      key: 'ui-close-no-evidence',
      status: 'done',
      note: 'Done, looks good',
    });
    assert.equal(refused.status, 409, await refused.clone().text());
    const refusedBody: any = await refused.json();
    assert.equal(refusedBody.error, 'design_review_required');

    // 3. Append structured changes_requested -> still refused
    const cr = await call(`/api/intakes/${id}/append`, 'POST', {
      key: 'ui-cr-1',
      evidence: { kind: 'design_review', verdict: 'changes_requested', review_note: 'Mobile 360px has horizontal overflow' },
    });
    assert.equal(cr.status, 201);
    const stillRefused = await call(`/api/intakes/${id}`, 'POST', {
      key: 'ui-close-after-cr',
      status: 'done',
    });
    assert.equal(stillRefused.status, 409);

    // 4. Append structured approved design_review -> close succeeds
    const approved = await call(`/api/intakes/${id}/append`, 'POST', {
      key: 'ui-approved-1',
      evidence: {
        kind: 'design_review',
        verdict: 'approved',
        screenshots: ['promotion-desktop-1280.png', 'promotion-mobile-360.png'],
        review_note: 'Checked desktop 1280px and mobile 360px against dakit checklist; spacing and primary CTA approved.',
      },
    });
    assert.equal(approved.status, 201);
    const closed = await call(`/api/intakes/${id}`, 'POST', {
      key: 'ui-close-ok',
      status: 'done',
    });
    assert.equal(closed.status, 200, await closed.clone().text());
    assert.equal(((await closed.json()) as any).intake.status, 'archived');
  } finally {
    sql.close();
  }
});

test('ProjectDO integration: UI detected on close via changed_files auto-adds Design AC and refuses until screenshots uploaded', async () => {
  const { sql, call } = makeFixture();
  try {
    // Created without UI signal
    const created = await call('/api/intakes?project=org/dataops', 'POST', {
      key: 'late-ui-create',
      title: 'Update promotion workflow',
      text: 'Adjust promotion settings.',
      acceptance_criteria: ['Settings saved'],
    });
    assert.equal(created.status, 201);
    const initial: any = await created.json();
    const id = initial.intake.id;
    assert.equal(initial.intake.acceptance_criteria.length, 1);

    // Close reports changed UI file -> auto-adds Design AC and refuses close
    const refused = await call(`/api/intakes/${id}`, 'POST', {
      key: 'late-ui-close-refused',
      status: 'done',
      changed_files: ['templates/promotion.html', 'static/promotion.css'],
    });
    assert.equal(refused.status, 409, await refused.clone().text());
    const errBody: any = await refused.json();
    assert.equal(errBody.error, 'design_review_required');

    // Design AC was persisted on the intake
    const shown: any = await (await call(`/api/intakes/${id}`)).json();
    assert.equal(shown.intake.acceptance_criteria.length, 2);
    assert.equal(shown.intake.acceptance_criteria[1], DESIGN_AC_CANONICAL);

    // Upload desktop + mobile PNG artifacts -> close now succeeds
    for (const name of ['desktop-1280.png', 'mobile-360.png']) {
      const up = await call(`/api/intakes/${id}/artifacts`, 'POST', {
        key: 'art-' + name,
        name,
        media_type: 'image/png',
        data_base64: PNG_1X1_B64,
        sanitized: true,
      });
      assert.equal(up.status, 201, await up.clone().text());
    }
    const closed = await call(`/api/intakes/${id}`, 'POST', {
      key: 'late-ui-close-ok',
      status: 'done',
    });
    assert.equal(closed.status, 200, await closed.clone().text());
    assert.equal(((await closed.json()) as any).intake.status, 'archived');
  } finally {
    sql.close();
  }
});

test('ProjectDO integration: non-UI intake does not get Design AC and closes normally', async () => {
  const { sql, call } = makeFixture();
  try {
    const created = await call('/api/intakes?project=org/backend', 'POST', {
      key: 'non-ui-create',
      title: 'Fix SQLite retry backoff',
      text: 'Increase busy_timeout in hub2/src/db.ts.',
      acceptance_criteria: ['Retry test passes'],
    });
    assert.equal(created.status, 201);
    const initial: any = await created.json();
    const id = initial.intake.id;
    assert.equal(initial.intake.acceptance_criteria.length, 1);

    const closed = await call(`/api/intakes/${id}`, 'POST', {
      key: 'non-ui-close',
      status: 'done',
      note: 'Merged and verified.',
    });
    assert.equal(closed.status, 200, await closed.clone().text());
    assert.equal(((await closed.json()) as any).intake.status, 'archived');
  } finally {
    sql.close();
  }
});

test('ProjectDO integration: cancelled UI intake archives cleanly without screenshots', async () => {
  const { sql, call } = makeFixture();
  try {
    const created = await call('/api/intakes?project=org/dataops', 'POST', {
      key: 'cancel-ui-create',
      title: 'Redesign old widget',
      text: 'Redesign widget template.',
      acceptance_criteria: ['Widget updated'],
      ui: true,
    });
    assert.equal(created.status, 201);
    const id = ((await created.json()) as any).intake.id;

    const cancelled = await call(`/api/intakes/${id}`, 'POST', {
      key: 'cancel-ui-archive',
      status: 'cancelled',
      reason: 'Dropped by requester',
    });
    assert.equal(cancelled.status, 200, await cancelled.clone().text());
    assert.equal(((await cancelled.json()) as any).intake.status, 'archived');
  } finally {
    sql.close();
  }
});

test('readOnlyBrief treats negated delivery and research/report-only phrasing as read-only', () => {
  for (const [title, text, criteria] of [
    ['Site speed audit', 'Research only, do NOT implement, do NOT open PRs.', ['Deliver report']],
    ['Analyze /events/past', "Investigate slow queries. Don't implement anything yet.", ['Report findings']],
    ['CDN check', 'Not implementing changes — report only on CloudFront /static.', ['Summarize metrics']],
    ['Page speed research', 'Research only: inspect landing page and Tailwind CDN.', ['Write plan']],
    ['DB study', 'Report only: check EXPLAIN output.', ['Attach findings']],
  ] as const) {
    assert.equal(readOnlyBrief(title, text, [...criteria]), true, `expected read-only: ${text}`);
  }
  for (const [title, text, criteria] of [
    ['Cache fix', 'Do not implement X; implement Y and open a PR.', ['Tests pass']],
    ['Speed fix', 'Implement caching on /events/past.', ['Latency < 100ms']],
    ['Canary deploy', 'Roll out the canary deployment to 5% of traffic.', ['Error budget holds']],
  ] as const) {
    assert.equal(readOnlyBrief(title, text, [...criteria]), false, `expected code task: ${text}`);
  }
});

// G-CODETASK: canary, throwaway and diagnostic/probe briefs never deliver code,
// so they default to non-code tasks instead of blocking at the merge gate.
test('readOnlyBrief treats canary/throwaway/diagnostic briefs as non-code', () => {
  for (const [title, text, criteria] of [
    ['hub-canary-full-7c748976b23e', 'Print the canary marker and wait.', ['Marker observed']],
    ['hub-canary-shell-abc123', 'Shell launch probe.', ['Exit 0']],
    ['Placement canary', 'Run a start canary to verify hub placement.', ['Session starts']],
    ['Burst probe', 'Throwaway dry-run probe of the queue.', ['Starts and exits']],
    ['Redirect diagnostic', 'Diagnostic only: report the redirect chain, no code.', ['Attach findings']],
  ] as const) {
    assert.equal(readOnlyBrief(title, text, [...criteria]), true, `expected non-code task: ${title} ${text}`);
  }
});

test('detectUiTask ignores brief_ui_signal and ui_repo for research-only or code_task=false', () => {
  assert.equal(
    detectUiTask({
      project: 'org/website',
      title: 'Site speed research (B)',
      text: 'Analyze landing page, templates/index.html, and frontend CSS. Research only, do NOT implement, do NOT open PRs.',
      acceptance_criteria: ['Report written'],
    }).ui,
    false,
  );
  assert.equal(
    detectUiTask({
      project: 'DataTalksClub/dakit',
      title: 'Audit dakit bundle',
      text: 'Check landing page CSS size.',
      acceptance_criteria: ['Report written'],
      code_task: false,
    }).ui,
    false,
  );
});

test('ProjectDO integration: research-only intake mentioning pages and do-not-implement skips Design AC and closes without design/merge evidence', async () => {
  const { sql, call } = makeFixture();
  try {
    const created = await call('/api/intakes?project=org/website', 'POST', {
      key: 'research-only-create',
      title: 'Audit landing page and Tailwind Play CDN',
      text: 'Inspect landing page, templates/index.html, and frontend CSS. Research only, do NOT implement, do NOT open PRs.',
      acceptance_criteria: ['Report saved to ~/tmp/agent-reports/site-speed/research-B.md'],
    });
    assert.equal(created.status, 201, await created.clone().text());
    const data: any = await created.json();
    const id = data.intake.id;
    assert.equal(data.intake.provenance.code_task, false);
    assert.notEqual(data.intake.provenance.ui_task, true);
    assert.equal(data.intake.acceptance_criteria.length, 1);

    const closed = await call(`/api/intakes/${id}`, 'POST', {
      key: 'research-only-close',
      status: 'done',
      note: 'Research report completed; no UI or code changed.',
    });
    assert.equal(closed.status, 200, await closed.clone().text());
    assert.equal(((await closed.json()) as any).intake.status, 'archived');
  } finally {
    sql.close();
  }
});

test('ProjectDO integration: updating code_task=false does not promote heuristic ui_task to ui_flag/ui_explicit, and --no-ui clears it', async () => {
  const { sql, call } = makeFixture();
  try {
    // 1. Created without research-only wording -> heuristic brief_ui_signal fires
    const created = await call('/api/intakes?project=org/website', 'POST', {
      key: 'heuristic-ui-create',
      title: 'Analyze landing page speed',
      text: 'Inspect landing page and frontend CSS.',
      acceptance_criteria: ['Report written'],
    });
    assert.equal(created.status, 201, await created.clone().text());
    const initial: any = await created.json();
    const id = initial.intake.id;
    assert.equal(initial.intake.provenance.ui_task, true);
    assert.deepEqual(initial.intake.provenance.ui_reasons, ['brief_ui_signal']);
    assert.equal(initial.intake.provenance.ui_explicit, undefined);

    // 2. Reclassify with code_task: false -> must clear ui_task and NOT invent ui_flag / ui_explicit
    const updated = await call(`/api/intakes/${id}`, 'PATCH', {
      key: 'reclassify-non-code',
      code_task: false,
      note: 'Research-only intake',
    });
    assert.equal(updated.status, 200, await updated.clone().text());
    const updatedBody: any = await updated.json();
    assert.equal(updatedBody.intake.provenance.code_task, false);
    assert.equal(updatedBody.intake.provenance.ui_task, false);
    assert.equal(updatedBody.intake.provenance.ui_explicit, undefined);
    assert.equal(updatedBody.intake.provenance.ui_reasons, undefined);

    // 3. Close without design-review or merge evidence -> succeeds
    const closed = await call(`/api/intakes/${id}`, 'POST', {
      key: 'reclassified-close',
      status: 'done',
      note: 'Research done.',
    });
    assert.equal(closed.status, 200, await closed.clone().text());
    assert.equal(((await closed.json()) as any).intake.status, 'archived');

    // 4. Separate intake: operator clears heuristic ui_task explicitly with ui: false
    const created2 = await call('/api/intakes?project=org/website', 'POST', {
      key: 'heuristic-ui-create-2',
      title: 'Check dashboard page',
      text: 'Check dashboard page latency.',
      acceptance_criteria: ['Done'],
    });
    assert.equal(created2.status, 201);
    const id2 = ((await created2.json()) as any).intake.id;
    const cleared = await call(`/api/intakes/${id2}`, 'PATCH', {
      key: 'clear-ui-explicit',
      ui: false,
    });
    assert.equal(cleared.status, 200, await cleared.clone().text());
    const clearedBody: any = await cleared.json();
    assert.equal(clearedBody.intake.provenance.ui_explicit, false);
    assert.equal(clearedBody.intake.provenance.ui_task, false);
    const closed2 = await call(`/api/intakes/${id2}`, 'POST', {
      key: 'cleared-close',
      status: 'done',
      note: 'Closed after --no-ui.',
    });
    assert.equal(closed2.status, 200, await closed2.clone().text());
  } finally {
    sql.close();
  }
});
