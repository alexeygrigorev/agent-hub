import { bodyObject, error, hasScope } from './http';
import type { Actor, Hub2Env, JsonRecord } from './types';

const CONTROL = 'https://control.hub2.internal';

/** POST /api/sessions/register (intake 36f9e4b5): register an already-running
 * aplexer session under an intake. Operator-only; the project resolves the
 * intake and the machine verifies the native session from its own inventory. */
export async function registerSession(request: Request, env: Hub2Env, actor: Actor): Promise<Response> {
  if (actor.kind !== 'operator' || !hasScope(actor, 'operator:admin')) return error('forbidden', 403);
  const body = await bodyObject(request, 4096);
  const text = (field: string): string | undefined => typeof body[field] === 'string' && (body[field] as string).trim() ? (body[field] as string).trim() : undefined;
  const key = request.headers.get('idempotency-key') || text('key');
  if (!key || !/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(key)) return error('idempotency_key_required', 400);
  const machine = text('machine') ?? text('host'), selector = text('session'), intake = text('intake_task_id');
  if (!machine || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(machine)) return error('invalid_machine', 400, 'name the host with --host');
  if (!selector || selector.length > 600 || selector.includes('\0')) return error('invalid_session_selector', 400, 'name the aplexer session (id, tag, or <workspace>:<tag>)');
  if (!intake || !/^[A-Za-z0-9][A-Za-z0-9._:-]{5,127}$/.test(intake)) return error('invalid_intake_task_id', 400);
  const headers = { 'Content-Type': 'application/json', 'x-hub2-actor': JSON.stringify(actor) };
  const control = env.CONTROL.get(env.CONTROL.idFromName('global'));
  const routed = await control.fetch(new Request(`${CONTROL}/api/routes/intake/${encodeURIComponent(intake)}`, { headers }));
  if (!routed.ok) {
    const code = ((await routed.json().catch(() => ({}))) as JsonRecord).error;
    return error(typeof code === 'string' ? code : 'intake_not_found', routed.status === 403 ? 403 : routed.status === 400 ? 400 : 404);
  }
  const { route } = await routed.json() as { route: { id: string; owner: string } };
  const project = env.PROJECTS.get(env.PROJECTS.idFromName(route.owner));
  const response = await project.fetch(new Request('https://project.hub2.internal/_internal/register-session', {
    method: 'POST', headers, body: JSON.stringify({ key, machine_id: machine, selector, intake_task_id: route.id }),
  }));
  return response.status >= 500 && response.status !== 503 ? error('registration_failed', 502) : new Response(response.body, response);
}
