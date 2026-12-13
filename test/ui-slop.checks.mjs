/* Static anti-slop checks for the Hub web UI (intake 51759d0c).
   Runs standalone with plain node (node test/ui-slop.checks.mjs) and is
   discovered by scripts/test-browser-local.mjs like the other *.checks.mjs
   suites. Zero dependencies beyond node builtins plus the vendored dakit
   checkers. Fails with a nonzero exit / thrown error on any violation. */
import { existsSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { checkSlop } from '../public/vendor/dakit/check-slop.mjs';
import { checkBorders } from '../public/vendor/dakit/check-borders.mjs';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const pub = (name) => join(root, 'public', name);

export function runChecks() {
  const problems = [];
  // The vendor sync (dakit >= 190dfd9) must deliver check-slop.mjs; the lock
  // pins the exact vendored revision.
  if (!existsSync(pub('vendor/dakit/check-slop.mjs'))) {
    problems.push('public/vendor/dakit/check-slop.mjs is missing: re-sync dakit (>= 190dfd9)');
  }
  if (!existsSync(pub('vendor/dakit/dakit.lock.json'))) {
    problems.push('public/vendor/dakit/dakit.lock.json is missing: commit the vendor lock');
  }
  const ignore = [pub('vendor')];
  for (const v of checkSlop([join(root, 'public')], { ignore })) {
    problems.push(`slop ${v.file}:${v.line}: ${v.reason}`);
  }
  for (const v of checkBorders([join(root, 'public')], { ignore })) {
    const where = typeof v === 'string' ? v : `${v.file}:${v.line}: ${v.reason || v.message || 'border violation'}`;
    problems.push(`border ${where}`);
  }
  return problems;
}

const isMain = process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1];
if (isMain) {
  const problems = runChecks();
  if (problems.length) {
    for (const problem of problems) console.error('FAIL:', problem);
    process.exit(1);
  }
  console.log('ui-slop static checks: PASS (check-slop green, neutral 1px borders, vendor lock present)');
}
