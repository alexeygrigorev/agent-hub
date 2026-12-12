// hub2 on Node: plain-process server over the same worker source, with the
// Durable Object databases as local SQLite files (DB on the machine).
//
//   node --experimental-transform-types hub2/node/main.ts \
//     --host 127.0.0.1 --port 8787 \
//     --data-dir /var/lib/agent-hub/hub2-db \
//     --dev-vars /opt/agent-hub/.dev.vars
//
// No Cloudflare package is imported; node:sqlite, undici globals and ws are
// the only runtime pieces beyond the hub2 source itself.

import { dirname, isAbsolute, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { mkdirSync, readFileSync, lstatSync, constants, writeSync } from 'node:fs';
import { open, readFile } from 'node:fs/promises';
import { setTimeout as delay } from 'node:timers/promises';
import { createHash } from 'node:crypto';
import { registerTypeScriptResolveHook, installCompatGlobals } from './compat.ts';

// BEGIN bounded startup diagnostics (no error/config/path/object payloads).
type StartupStage = 'preimport' | 'imports_env' | 'schema_probe_begin' | 'schema_probe_end' | 'runtime' | 'listening';
const startupBegan = performance.now();
let startupStage: StartupStage = 'preimport';
function startupMarker(stage: StartupStage, objects?: number, failed = false): void {
  startupStage = stage;
  try {
    const elapsed = Math.min(9999999999, Math.max(0, Math.floor(performance.now() - startupBegan)));
    const count = Number.isSafeInteger(objects) && objects! >= 0 && objects! <= 5000 ? ` objects=${objects}` : '';
    writeSync(2, `[hub2-startup-v1] stage=${stage} elapsed_ms=${elapsed}${count}${failed ? ' code=startup_failed' : ''}\n`);
  } catch { /* Observability never changes startup outcome. */ }
}
// Monitor preserves Node's default fatal behavior; never stringify the error.
function startupFailure(): void { startupMarker(startupStage, undefined, true); }
process.on('uncaughtExceptionMonitor', startupFailure);
startupMarker('preimport');
// END bounded startup diagnostics.

registerTypeScriptResolveHook();
installCompatGlobals();

const here = dirname(fileURLToPath(import.meta.url));

function parseArgs(argv: string[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    if (!arg.startsWith('--')) continue;
    const eq = arg.indexOf('=');
    if (eq > 0) out[arg.slice(2, eq)] = arg.slice(eq + 1);
    else {
      const next = argv[index + 1];
      if (next !== undefined && !next.startsWith('--')) {
        out[arg.slice(2)] = next;
        index += 1;
      } else out[arg.slice(2)] = 'true';
    }
  }
  return out;
}

const args = parseArgs(process.argv.slice(2));
const host = args.host ?? process.env.HUB2_BIND_HOST ?? '127.0.0.1';
const port = Number(args.port ?? process.env.HUB2_BIND_PORT ?? 8787);
const dataDir = resolve(args['data-dir'] ?? '/var/lib/agent-hub/hub2-db');
const devVars = args['dev-vars'] ?? join(here, '../../.dev.vars');
const publicDir = resolve(args.public ?? join(here, '../public'));
const cliReleaseRoot = args['cli-release-root'];
const activationFile = args['activation-file'];
if (activationFile !== undefined && (!isAbsolute(activationFile) || host !== '127.0.0.1' || ![8791, 8792].includes(port))) {
  throw new Error('deployment standby requires an absolute activation file and a Hub loopback slot');
}
if (cliReleaseRoot !== undefined && !isAbsolute(cliReleaseRoot)) {
  throw new Error('--cli-release-root requires an absolute path');
}

function optionalSourceHash(path: string): string {
  const info = lstatSync(path);
  if (!info.isFile() || info.size > 16 * 1024 * 1024) throw new Error('observer_unavailable');
  return createHash('sha256').update(readFileSync(path)).digest('hex');
}
async function optionalObserverHash(path: string): Promise<string> {
  const handle = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const info = await handle.stat();
    if (!info.isFile() || info.size > 16 * 1024 * 1024) throw new Error('observer_unavailable');
    const bytes = Buffer.alloc(info.size + 1);
    const { bytesRead } = await handle.read(bytes, 0, bytes.length, 0);
    if (bytesRead !== info.size) throw new Error('observer_unavailable');
    return createHash('sha256').update(bytes.subarray(0, bytesRead)).digest('hex');
  } finally { await handle.close(); }
}
// Capture primary source identity before importing it. Later observer checks
// compare both this load-time measurement and current installed bytes.
let loadedPrimarySources: Record<string, string> | undefined;
try {
  loadedPrimarySources = Object.fromEntries([fileURLToPath(import.meta.url), join(here, '../src/worker.ts')]
    .map(path => [path, optionalSourceHash(path)]));
} catch { /* Optional source proof is unavailable; primary imports still run. */ }
// Separate optional proof: failure here must not disable the credential default.
let loadedDiagnosticSources: Record<string, string> | undefined;
try {
  loadedDiagnosticSources = Object.fromEntries(['model-picker.ts', 'routing-pool.ts']
    .map(name => { const path = join(here, '../src', name); return [path, optionalSourceHash(path)]; }));
} catch { /* Diagnostics stay UNKNOWN; primary imports and credential proof continue. */ }


const [{ default: entry, ControlDO, ProjectDO, MachineDO, AccountDO, MailboxDO }, { Hub2Runtime }, { assetFetcher }, { loadEnvironment }, { startServer }] =
  await Promise.all([
    import('../production-worker.ts'),
    import('./runtime.ts'),
    import('./assets.ts'),
    import('./config.ts'),
    import('./server.ts'),
  ]);

const envVars = await loadEnvironment(devVars === 'none' ? undefined : devVars, args['dev-vars'] !== undefined);
startupMarker('imports_env');
async function initializeRuntime(): Promise<import('./runtime.ts').Hub2Runtime> {
  const classes = { CONTROL: ControlDO, PROJECTS: ProjectDO, MACHINES: MachineDO, ACCOUNTS: AccountDO, MAILBOXES: MailboxDO };
  // Optional observer code/config may be missing or broken without stopping the
  // primary server. A late bootstrap is never attached after primary ingress may
  // have begun: that incarnation stays unavailable, not retroactively complete.
  type BootstrapReason = 'not_configured' | 'source_measurement_unavailable' | 'directory_collision'
    | 'load_failed' | 'load_after_ingress_cutoff';
  function unavailableObserver(reason: BootstrapReason): import('../src/types.ts').CredentialMonitorEvidence {
    return {begin: () => null, finish: async () => {}, invalidate: () => {},
      snapshot: async (nonce: string) => ({kind: 'hub_alert_evidence_unavailable_v1', available: false,
        reason: 'coverage_unknown', nonce, unavailable_phase: 'bootstrap', unavailable_reason: reason})};
  }
  const bootstrapReasons: Record<string, BootstrapReason> = {credential_monitor: 'not_configured',
    picker_excluded: 'not_configured', picker_quota_stale: 'not_configured'};
  let alertEvidence: import('../src/types.ts').CredentialMonitorEvidence | undefined;
  let acceptingObserver = true;
  const observerLoad = (async () => {
    if (!envVars.HUB2_ALERT_EVIDENCE_DIR) return undefined;
    if (!loadedPrimarySources) { bootstrapReasons.credential_monitor = 'source_measurement_unavailable'; return undefined; }
    bootstrapReasons.credential_monitor = 'load_failed';
    const observerPath = join(here, 'alert-evidence.ts');
    const loadedArtifacts = { ...loadedPrimarySources, [observerPath]: await optionalObserverHash(observerPath) };
    const { AlertEvidence } = await import('./alert-evidence.ts');
    const observer = await AlertEvidence.load(envVars.HUB2_ALERT_EVIDENCE_DIR, { loadedArtifacts });
    if (!acceptingObserver) { void observer.close().catch(() => {}); return undefined; }
    return observer;
  })();
  // Attach a timely credential load independently of optional diagnostics.
  void observerLoad.then(value => { if (acceptingObserver) alertEvidence = value; }).catch(() => {});
  const diagnosticEvidence: Partial<Record<import('../src/types.ts').PickerDiagnosticProducer,
    import('../src/types.ts').CredentialMonitorEvidence>> = {};
  const diagnosticSettled: Record<string, boolean> = {};
  const diagnosticLoad = Promise.all(([
    ['picker_excluded', envVars.HUB2_PICKER_EXCLUDED_EVIDENCE_DIR],
    ['picker_quota_stale', envVars.HUB2_PICKER_QUOTA_STALE_EVIDENCE_DIR],
  ] as const).map(async ([producer, directory]) => {
    try {
    if (!directory) return;
    if (!loadedPrimarySources || !loadedDiagnosticSources) { bootstrapReasons[producer] = 'source_measurement_unavailable'; return; }
    bootstrapReasons[producer] = 'load_failed';
    let observer: (import('../src/types.ts').CredentialMonitorEvidence & {close(): Promise<void>}) | undefined;
    try {
      // Sharing a state directory between producers is a configuration error,
      // never permission to double-count one enrollment as another authority.
      if (directory === envVars.HUB2_ALERT_EVIDENCE_DIR
          || directory === (producer === 'picker_excluded' ? envVars.HUB2_PICKER_QUOTA_STALE_EVIDENCE_DIR : envVars.HUB2_PICKER_EXCLUDED_EVIDENCE_DIR)) { bootstrapReasons[producer] = 'directory_collision'; return; }
      const observerPath = join(here, 'alert-evidence.ts');
      const loadedArtifacts = {...loadedPrimarySources, ...loadedDiagnosticSources,
        [observerPath]: await optionalObserverHash(observerPath)};
      const {AlertEvidence} = await import('./alert-evidence.ts');
      observer = await AlertEvidence.load(directory, {producer, loadedArtifacts});
      if (!acceptingObserver) { void observer.close().catch(() => {}); return; }
      diagnosticEvidence[producer] = observer;
    } catch { /* Optional diagnostics never alter credential/primary availability. */ }
    } finally { diagnosticSettled[producer] = true; }
  }));
  let observerTimer: ReturnType<typeof setTimeout> | undefined;
  let credentialSettled = false;
  void observerLoad.finally(() => { credentialSettled = true; }).catch(() => {});
  try {
    await Promise.race([Promise.all([observerLoad.catch(() => undefined), diagnosticLoad]), new Promise<undefined>(resolve => {
      observerTimer = setTimeout(() => {
        if (!credentialSettled) bootstrapReasons.credential_monitor = 'load_after_ingress_cutoff';
        for (const producer of ['picker_excluded', 'picker_quota_stale']) {
          if (!diagnosticSettled[producer] && !diagnosticEvidence[producer as import('../src/types.ts').PickerDiagnosticProducer]
              && bootstrapReasons[producer] === 'load_failed') bootstrapReasons[producer] = 'load_after_ingress_cutoff';
        }
        resolve(undefined);
      }, 250);
    })]);
  } catch { /* No raw error/config/path reaches logs or primary responses. */ }
  finally { acceptingObserver = false; clearTimeout(observerTimer); }
  void observerLoad.then(value => { if (value !== alertEvidence) void value?.close().catch(() => {}); }).catch(() => {});
  const runtimeEnv = { ...envVars, ASSETS: assetFetcher(publicDir, cliReleaseRoot),
    CREDENTIAL_MONITOR_EVIDENCE: alertEvidence ?? unavailableObserver(bootstrapReasons.credential_monitor),
    PICKER_DIAGNOSTIC_EVIDENCE: Object.fromEntries((['picker_excluded', 'picker_quota_stale'] as const)
      .map(producer => [producer, diagnosticEvidence[producer] ?? unavailableObserver(bootstrapReasons[producer])])) };
  // Do not serve /health before existing object migrations and recovery finish.
  // This runs before Hub2Runtime starts its alarm sweep.
  mkdirSync(dataDir, { recursive: true });
  const { probeSchemaReadiness } = await import('./schema-readiness.ts');
  startupMarker('schema_probe_begin');
  const startupObjects = await probeSchemaReadiness({ classes: classes as never, env: runtimeEnv, dataDir });
  startupMarker('schema_probe_end', startupObjects);
  startupMarker('runtime');
  return new Hub2Runtime({
    classes: classes as never,
    entry,
    env: runtimeEnv,
    dataDir,
  });

}

const publicOrigin = envVars.AUTH_CALLBACK_URL ? new URL(envVars.AUTH_CALLBACK_URL).origin : undefined;
// Standby imports and binds before the edge switches. All normal traffic waits
// at the listener until systemd has stopped the previous database owner. The
// passive process opens neither SQLite nor the observer's evidence files.
let activate: (() => void) | undefined;
const runtime = activationFile === undefined
  ? await initializeRuntime()
  : new Promise<void>(resolve => { activate = resolve; }).then(initializeRuntime);
const listening = await startServer(runtime, { host, port, publicOrigin, standby: activationFile !== undefined });
if (activationFile !== undefined) {
  void (async () => {
    while ((await readFile(activationFile, 'utf8')).trim() !== String(port)) await delay(50);
    activate?.();
    await runtime;
  })().catch(() => {
    startupFailure();
    process.exit(1);
  });
}
startupMarker('listening');
process.removeListener('uncaughtExceptionMonitor', startupFailure);
console.log(
  `[hub2-node] listening http://${host}:${listening.port} release=${envVars.HUB2_RELEASE_MODE ?? 'unconfigured'} data=${dataDir}`,
);

let closing = false;
async function shutdown(signal: string): Promise<void> {
  if (closing) return;
  closing = true;
  console.log(`[hub2-node] ${signal} received, closing`);
  await listening.close();
  process.exit(0);
}
process.on('SIGTERM', () => void shutdown('SIGTERM'));
process.on('SIGINT', () => void shutdown('SIGINT'));
