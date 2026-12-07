// Run: node --experimental-transform-types hub2/tests/run-project-intake.mjs
import {registerHooks} from 'node:module';import {existsSync} from 'node:fs';import {fileURLToPath} from 'node:url';
registerHooks({resolve(s,c,n){if(s.startsWith('.')&&c.parentURL&&!s.endsWith('.ts')){const u=new URL(s+'.ts',c.parentURL);if(existsSync(fileURLToPath(u)))return n(u.href,c);}return n(s,c);}});
await import('./project-intake.test.ts');
await import('./session-start-cwd.test.ts');
await import('./start-picker-evidence.test.ts');
await import('./session-link.test.ts');
await import('./task-completion.test.ts');
await import('./urgent-deadline-recovery.test.ts');
await import('./merge-gate-direct-main.test.ts');
await import('./intake-retry.test.ts');
await import('./task-completion-cli.test.ts');
await import('./intake-relations.test.ts');
await import('./worker-parent-intake.test.ts');
await import('./worker-evidence-read.test.ts');
await import('./orchestrator-token.test.ts');
await import('./intake-stats-promote.test.ts');
await import('./disk-backpressure.test.ts');
await import('./design-gate.test.ts');
