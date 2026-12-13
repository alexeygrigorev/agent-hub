# Merge gate: an intake is done only when it is merged and deployed

Intake 2e00e01f (Alexey, 2026-10-31: "a task is closed only if it is merged").
Cause: intake b974e406 was built on 28 Oct (commit 317e1d34) but never merged
or deployed. Review never ran (`engine_auth_expired`), the full suite stopped
halfway and nothing tracked the unmerged branch.

## Evidence (Hub never runs git)

Hub stores one row per intake in `intake_merge_state`: tracked worktree
(machine, path, branch, head), the commits that must be on main
(`{sha, in_main}`), the Deploy result and timestamps. It is fed by

- every worktree recorded for the intake (starts tracking, `state=tracking`),
- every host worktree status result (head, unmerged count),
- `hub intake merge-check <intake> [--repo DIR] [--sha SHA] [--dry-run]`, which
  runs `git fetch origin <default>` in a private clone of the project repo (`--repo DIR` overrides and also checks that checkout's HEAD; the caller's cwd is never used), resolving the default branch (`main`, `master` or a custom name) from `git remote HEAD` with `main`/`master` probes as fallback, takes the latest report SHA as the current head checkpoint, retains every explicit `commit` event SHA, and adds DONE-note hex tokens verified with `git cat-file -e` (uuids and intake/session ids are ignored), ancestry (`merge-base --is-ancestor`) for the
  DONE-note commits plus HEAD, and `gh run list --workflow deploy.yml --branch <default>` for the
  exact commits (a later green Deploy that contains the commit counts; `[skip ci]`
  commits are `skipped`; `gh` failure is `unknown`, never green). It posts
  `POST /api/intake/tasks/ID/merge-evidence` (CLI/REST only: it runs git and gh locally, and the MCP
  tool surface is at its compact-schema budget).

Deploy states: `success`, `skipped`, `not_required` are green; `failure`,
`pending`, `missing`, `unknown` block.

## AC1 close gate

Closing (`hub intake close`, `update --status done`, MCP `intake_update`, the
web Close button: all hit the same service transition) returns 409
`merge_gate` for an intake with tracked code unless every commit is in
origin/main and the deploy is green. The body names the problems and the
unmerged commits:

```json
{"error":"merge_gate","state":"tracking","problems":["commits not in origin/main: 317e1d34c1aa","deploy not green: unverified (run hub intake merge-check)"],"unmerged_commits":["317e1d34..."]}
```

Operator override is `--force --reason TEXT` (recorded as `close_gate_override`
with `gate: merge`); `--outcome closed_unverified` is unchanged. Intakes that
never recorded a worktree or evidence (research, ops, docs-only) close as before.

## AC2/AC3 watcher and requeue

`MergeGate.due()` reads `(state, due_at)` through an index, 8 rows per scheduled
tick, no table scans. A tracked intake is due 60 minutes after its last activity
(worktree record, status, evidence, intake update, live session). When due:

1. a live session on the intake's worktree defers it (activity);
2. stale merge state asks the host for one `status` refresh, then fails closed
   15 minutes later;
3. not merged and deployed => state `unmerged`, a `UNMERGED:` note on the intake
   and a finish-merge session (same canonical admission as `assign`, `cwd` =
   the worktree, pinned to its host) whose brief says: rebase, run the full
   suite, independent review of the exact version. Review starts use canonical
   Hub routing; after an auth/credential failure the session retries once with
   a distinct provider engine and records a blocker event if that also fails.
   Repeated failed finish-merge attempts create a prerequisite intake and alert
   through the watcher. The session commits and pushes its feature branch, opens
   a PR, lets CI run the full suite, fixes failures from CI logs, then runs
   `gh pr merge --auto --rebase`. It watches CI/Deploy and runs
   `hub intake merge-check` before DONE. It never pushes to main or approves
   deploy gates;
4. after 3 requeues the intake becomes `blocked`: Hub files a prerequisite
   through the prerequisite API (`POST /api/intake/tasks/ID/blocker`, intake
   8edc8f7c; before that lands it appends a `blocker` event), raises an
   `intake_unmerged` alert, and returns to `tracking` once the prerequisite is
   no longer open.

States: `tracking`, `unmerged`, `requeued`, `blocked`, `merged`, `closed`.

## AC5 branch PR and CI flow

Sessions run only targeted unit tests for changed files locally, commit and push
their feature branch, and open a PR. CI runs the full suite; sessions fix
failures from CI logs, then use `gh pr merge --auto --rebase` after required
checks pass. They watch CI and Deploy to green, never push to main, and never
approve deploy gates. The watchdog restart brief, finish-merge brief, and
orchestrator brief must say so.

## AC6 visibility

`hub intake merge-state [id]` / `GET /api/intake/merge-state` /
`GET /api/intake/tasks/ID/merge-state` (and `merge_state` on every intake view, so MCP `intake_show` carries it); the Intake
overview card shows `Unmerged: N` with the list; the intake page shows the merge
chip and the close refusal; `GET /api/intake/forgotten` carries `unmerged`
counts; the daily intake digest lists unmerged intakes.

## AC7 backfill

`python3 scripts/backfill-unmerged-2e00e01f.py [--root DIR] [--apply]` scans
`*-wt-*` worktrees under the shared git directory derived from this checkout
(or the explicit `--root`), resolves each to an open intake, records merge
evidence and reports every unmerged one (dry run by default). It refreshes
`origin/main` once per repository and bounds Git commands; timeouts, fetch
failures, denied intake lookups, and refused apply operations appear as
`inspection_failed`, `fetch_failed`, `lookup_failed`, or `apply_failed` rows
rather than being silently counted as merged or as no-intake work. The Hub
watcher requeues recorded unmerged work.

## Hub2 merge gate (intake 52f5e130, 13 Nov 2026)

Hub2 validates and journals merge evidence; GitHub is read by the CLI, never by
the Worker. The installed `hub` CLI speaks the Hub2 shape:

- `hub intake merge-check <id> [--pr URL|N] [--dry-run]` reads the PR, the
  exact-head check runs and statuses, the repository's resolved default branch
  (from GitHub repo metadata, then live `main`/`master` probes, then the PR base
  as a last resort) and the compare API through `gh`
  (no local checkout), records `{kind:"merge_gate",...,default_branch,...}` on the intake and
  prints the resulting merge state. The gate requires the PR base to equal the
  resolved default (`main`/`master` for legacy evidence without it). Without `--pr` it uses the newest PR of the
  intake project cited in the intake journal, else a PR of a branch the host
  pushed for the intake. A merged PR whose exact head has no check run or status
  at all is recorded as `checks_state:"none"` (the repository runs no CI) and
  does not block; red or pending checks always do.
- `hub intake merge-state <id>` (`GET /api/intakes/ID/merge-state`, compat
  `/api/intake/tasks/ID/merge-state`) shows the gate, its problems and the
  verification state. Operators and the intake's own worker credential may read it.
- `hub intake reevaluate <id> [--reason TEXT]` (operator) starts an independent
  verifier for a failed intake. The verifier records merge evidence and a
  verdict; a pass with a satisfied gate ends `accepted`, a fail or a gate
  problem sends the work back to the worker with the named gaps.

### Superseded runs (intake bd66a140)

GitHub keeps the check run of every workflow run on a commit, so a workflow
dispatched again on the same head (the retried Website Content Sync) left its
older attempt red for good. Both Hub2 collectors (`hub intake merge-check` in
the CLI zipapp and the host wheel's `intake merge-check`) read the Actions runs
of the exact SHA and leave out the executions that a later one demonstrably
replaces. A workflow check is (producer app id, workflow id,
head branch, check name): the workflow and branch are those of the run
that owns the check run's check suite, never a guess from the check name or
URL. The trigger event never identifies the check: a later-completed execution
on the same head SHA supersedes an older one whatever event (push,
workflow_dispatch, ...) produced either of them. An execution is left out only
when it has completed and a completed execution of the same check from another
run began strictly after that and ran the same thing: GitHub's job records of
both (the run's jobs listing, every attempt) show the same job name, runner
labels and step names, plus the same run title within one trigger event (a
`run-name` showing dispatch inputs keeps those dispatches apart; across events
the title names the trigger itself, so it is not compared). Run
ids are no execution order: a run re-run after a newer run is the latest
execution and counts, whatever its state, and so does a newer failed or
cancelled one; a newer pending one blocks next to the older result until it
completes. Everything GitHub does not demonstrate that exactly is still counted
in full: a pending execution, executions that overlap each other or have no
usable timestamps, other branches and workflows, other producers, a check suite
with no matching run on that SHA, an unreadable run listing, an unreadable,
missing or incomplete job record or one without any step (a job that failed
before its first step, or one skipped by its `if:`), and a check name that occurs more than once in
one workflow run (distinct jobs of it). Legacy commit
statuses are separate producers and are never superseded; GitHub already
returns only the latest status per context. The evidence records how many
older executions were left out as `checks_superseded`. The four `checks_*`
counts hold the current executions only, and the gate reads only those.

GitHub does not record the inputs of a `workflow_dispatch`, so they are never
assumed equal. Two dispatches whose single job is displayed as `Verify`, one
that picked Linux and failed and a later one that picked Windows and passed,
ran on other runners: both count and the gate stays red. An input that changes
neither the run title, the runner nor the step names leaves the two job records
identical, and the later execution replaces the older one. A workflow that must
keep such dispatches apart names them, for example with a `run-name` that shows
the inputs. An execution counts from the start of its check run, or from the
creation of its run while it has not started, and that creation time does not
move when the run is re-run: a queued re-run of an older run therefore counts
next to the newer result until it starts.

An independent verification pass for code work whose merge gate holds now ends
the intake `accepted` without a manual review step. A verifier that exits
without a usable verdict is retried once and then escalated with the exact
cause (malformed verdict, wrong record kind, or its last note).

### Direct-to-main (no PR): the default

Direct-to-main is the default: push straight to origin/main with a
fast-forward push (no PR) unless the intake explicitly requests a PR. Every
commit must carry a `Hub-Task: <intake-id>` trailer (bare intake UUIDs and
`Closes hub:<intake-id>` are also recognized), so commit-based reconciliation
can tie the landed commit to its intake.

`hub intake merge-check <id> --sha <full sha> [--dry-run]` with no `--pr` records
`merge_path:"direct_main"` evidence. The CLI reads, through `gh` for that exact
SHA: the commit (including its message, so Hub can match the `Hub-Task`
trailer for cross-repo work), its check runs and statuses, the resolved default branch
(its GitHub `protected` flag is recorded as `main_protected`, for information
only) and the compare ancestry of the SHA in that branch. No PR is invented.
`--repo owner/name` records evidence for cross-repo direct work that landed
outside the intake's project; otherwise the intake's project is used. Hub
passes it when the checks are green on that exact SHA (zero, red or pending
checks never count) and the SHA
is an ancestor of the default branch. Branch protection is not a condition
(ff6ba8d3, t4013u): protection rules can still admit the pushing identity, and a SHA
that already reached the default branch proves the push was permitted. A failed or
unknown observation still fails closed. A foreign-repository SHA must be cited in
the intake (a note, a DONE record, or its own commit-message trailer); a
same-repo direct push needs no citation. PR evidence and its rules are
unchanged; `--pr` always wins, and is required only when the intake explicitly
requests a PR (`direct-to-main evidence is not allowed` now means exactly that).

Post-finish auto-close: when fresh merge evidence satisfies the gate on an
intake whose verifier already passed every criterion and was held back only by
the gate (`merge_gate_only`), Hub accepts the intake at once without another
verifier round and without an operator `done`. The prescribed verifier failure
(a `fail` verdict whose every gap is a merge-gate problem: the criteria held,
only the gate blocked) records `merge_gate_only` too, since the verifier brief
orders a fail verdict whenever the gate fails. If such a stale failure lands
after the gate already turned green, Hub accepts at once instead of waiting for
another evidence POST. Bare `hub intake merge-check <id>` (no `--sha`, no
`--pr`) discovers the trigger itself: after re-observing recorded direct SHAs
and the intake's PR, it collects the newest journal-cited commit SHA (notes,
DONE records, completion proofs) that has landed in the default branch, and
when no cited SHA has landed, the newest default-branch commit whose message
itself cites the intake ID (`Hub-Task:`, `Closes hub:` or bare UUID), so the
routine re-check every verifier runs records the evidence even when the worker
forgot `--sha` and even when the journal never names the SHA. SHA citations
still win; collection still gates on default-branch ancestry plus green
exact-SHA checks.

Commit-landing trigger (no CLI, no operator): a finished intake whose commit
lands or turns green after the last CLI observation no longer waits for a
re-check. The project alarm runs a landed-commit sweep over `failed` intakes
whose verifier already passed every criterion and was held back only by the
gate: it re-reads recorded direct SHAs (CI may be green now) and otherwise
discovers the newest default-branch commit citing the intake ID, then journals
a passing direct-to-main observation as Hub and lets post-finish auto-accept
close the intake at once. The sweep only ever journals passing observations;
red, pending or unreadable states only refresh a `landed_sweep` throttle marker
in the intake's final evidence (one sweep per intake per 30 minutes, at most
three intakes per alarm). It never touches terminal intakes, uses the public
GitHub API (an optional `HUB2_GITHUB_TOKEN` upgrades the commit search; without
it the sweep scans recent default-branch commits), and fails closed on rate
limits: the gate still needs default-branch ancestry plus green exact-SHA
checks, aggregated with the same supersede rules as the CLI collector. The intake's own worker session
may also close its own intake (accepted with verified completion, or archive a
non-code intake with a note); retirement evidence never reopens `archived` or
`accepted` intakes. Canary and diagnostic probes default to
non-code intakes (a "deployment canary" names the deployment it watches, so
that deploy word never counts as code delivery), so they never get stuck at the
merge gate; an operator can reclassify with `hub intake update <id> --code-task`.
An explicit open-a-PR order ("Open a PR for the fix", "Create a PR with ...")
requests the PR path and denies the direct-to-main default. A foreign SHA is
cited only by a trailer on the exact commit carrying it: a `Hub-Task` trailer
on one recorded commit never satisfies the citation for a different SHA.
