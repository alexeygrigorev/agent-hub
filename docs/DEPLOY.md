# Agent Hub deployment

Production runs on the Hub2 Node service on the VM and is published at
`https://hub.dtcdev.click`. The current topology, rollout, backup, and rollback
instructions live in [Node VM deployment](NODE-VM-DEPLOY.md).

The Cloudflare Worker deployment is gone: the Workers were deleted on
2026-11-21 and the workers.dev URL no longer exists. There is no Wrangler
deploy path. Use `https://hub.dtcdev.click` for the CLI, MCP clients, and API
requests.

For a source change, use the current CI/CD path in the Node VM runbook: open a
PR, obtain independent review of the exact final head with green required CI,
then integrate with
`gh pr merge --auto --rebase --match-head-commit <reviewed-sha>`. A push to
`main` automatically deploys after the required gates pass; pull requests never
deploy. The deploy owner observes the serialized transaction and its live start
canary. Manual dispatch remains an operator recovery/bootstrap path only.
Verify `https://hub.dtcdev.click/health` and the live start canary after
deployment; never install from a working checkout on the VM.
