# Model map

The model map says which model id each family name means right now. Family
names such as `sol`, `astra` and `fable` are ambiguous on their own: an agent
that guesses a version picks an older generation, or a model that does not
exist (there is no `gpt-6.3-sol`). Hub resolves the family name itself.

## Update the map when a new version ships

One command, run by an operator:

```
hub models set-latest sol gpt-6.3-sol
```

The change is live at once: the next start that names `sol` resolves to the new
id. No deploy is needed, except for the Claude engine (see
[Claude launches](#claude-launches)). The model policy must also have a route that launches
the new id; `hub models list` marks a family with no such route as
`(no enabled policy route)`.

A family that does not exist yet also needs its engine:

```
hub models set-latest nova gpt-7-nova --engine codex
```

Optional flags: `--status active|disabled|retired`, `--alias NAME` (repeatable,
replaces the alias list) and `--note TEXT`.

## Read the map

| Where | What it shows |
| --- | --- |
| `hub models` | Table of every family: latest model id, engine, status |
| `hub models show sol` | One family |
| `hub models resolve fable` | The id a name resolves to right now |
| Dashboard, **Models** tab | The same table in the web UI |
| `GET /api/model-map` | JSON, including the policy routes for each family |

Add `--json` to any `hub models` command for the raw response. Any signed-in
actor can read the map; only an operator can change it.

## How a start request is resolved

When a start request names a model (`hub sessions start --model fable`), the
picker looks the name up in the map, ignoring case.

- A family name or alias resolves to the family's latest model on the family's
  engine. Only policy routes that launch that model are offered. A route
  pinned to another generation of the family is never chosen.
- If no enabled route launches the latest model, the start is refused with
  `model_policy_unavailable` and a detail such as
  `sol resolves to gpt-6.2-sol (codex); no enabled policy route launches it for this request`.
  It does not fall back to an older model.
- A family whose status is not `active` is refused with `model_family_not_active`.
- The exact latest id of a family (`claude-opus-5-6`) resolves like the family
  name, so the id the map shows always starts.
- Any other exact model id is matched against the policy as before; a policy
  route pinned to that id can still be chosen by naming the id. If no route
  matches and the id belongs to a family but is not its latest model, the
  refusal names the current one:
  `gpt-6.3-sol is not the current sol model; the latest is gpt-6.2-sol`.
- A start that re-uses a family name after an operator disabled that family is
  refused too; re-enable the family or change the route before continuing it.
- Existing rules still apply after resolution: Astra stays review-only, Luna
  runs at max effort, and Neon variants other than medium stay pinned-only.

A route counts as launching a family's latest model when its model is the
latest id, or the engine's own alias for the family (`fable`, `opus`,
`sonnet` on the Claude engine). Google families (`carbon`, `neon`, `hydrogen`)
carry plain names with no version number, so any route whose model carries
that name counts.

The routing simulation shows the resolution without starting anything:

```
GET /api/fleet/routing/simulate?model=fable&n=1
```

The response carries `model_resolution` with the requested name, family and
latest model.

## Claude launches

The policy routes name Claude models by alias (`opus`, `sonnet`, `fable`). An
alias means whatever the installed Claude Code binary was built with: `opus` is
`claude-opus-5-5` in 2.1.322 and `claude-opus-5-6` in 2.1.354. The host
therefore replaces the alias with the exact id from `CLAUDE_MODEL_IDS` when it
starts the engine. The table exists twice, in
`hub2/host/agent_hub_host/native_launch.py` and
`host/agent_hub_host/model_contract.py`; a test keeps both equal to the seed.

For a new Claude generation, change the seed and both tables in one commit and
let the host release roll out. `hub models set-latest` alone does not change
what a Claude session runs.

The managed Claude Code version is separate. A new pin
(`CLAUDE_LATEST_VERSION`) reaches hosts only after an operator starts the
canary: `hub engines update --engine claude --canary <machine>`. See
[engine rollout](ENGINE-ROLLOUT.md).

## Where the map lives

- Operator changes are stored in the Control object's storage on the Hub VM,
  under the key `model_map` (the `hub2_kv` table of the Control SQLite file).
  Only families an operator has set are stored.
- Every other family comes from the seed in `hub2/src/model-map.ts`
  (`MODEL_MAP_SEED`). A stored family always wins over the seed.
- There is no schema migration; removing the key returns the map to the seed.

## Seed values (2026-12-24)

The frontier table was confirmed by Alexey on 2026-12-18. Opus and Sonnet moved
to 5.6 afterwards; both ids, and `claude-sonnet-5.6` on Copilot, were checked
with real engine runs on 2026-12-24.

| Family | Latest model | Engine | Status |
| --- | --- | --- | --- |
| astra | `gpt-6.3-astra` | codex | active |
| sol | `gpt-6.2-sol` | codex | active |
| terra | `gpt-6.1-terra` | codex | active |
| luna | `gpt-6-luna` | codex | active |
| fable | `claude-fable-5-2` | claude | active |
| sonnet | `claude-sonnet-5-6` | claude | active |
| opus | `claude-opus-5-6` | claude | active |
| haiku | `claude-haiku-5-5` | claude | disabled |
| carbon | `carbon` | antigravity | active |
| neon | `neon` | antigravity | active |
| hydrogen | `hydrogen` | antigravity | active |
| glm-flash | `glm-5.3-flash` | zcodex | disabled |
| muse | `opencode-go/muse-ember-1.1` | go | active |
| copilot-sonnet | `claude-sonnet-5.6` | copilot | active |
| pgx-flash | `pgx/glm-5.3-flash` | pgx | active |

Sonnet and Opus are generation 5.6; Haiku is 5.5 and disabled. Fable is 5.2
only. The Claude engine spells the id with dashes (`claude-sonnet-5-6`). Copilot
uses the dotted spelling (`claude-sonnet-5.6`) for its own route. Copilot does
not offer `claude-opus-5.6`.
