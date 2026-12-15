import assert from "node:assert/strict"
import { test } from "node:test"
import plugin from "../agent_hub_host/pgx-compaction/index.mjs"

const baseURL = "http://pgx.invalid/v1"
const completionURL = baseURL + "/chat/completions"
const model = { providerID: "pgx", id: "glm-5.3-flash" }
const prompt = "Keep the required Markdown headings."

async function setup(t, finishes) {
  let hook
  let handle
  let stopped = false
  const calls = []
  t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(url, completionURL)
    calls.push(JSON.parse(init.body))
    const reason = finishes.shift()
    assert.ok(reason, "unexpected retry")
    return new Response(`data: {"choices":[{"finish_reason":"${reason}"}]}\n\ndata: [DONE]\n\n`, {
      headers: { "content-type": "text/event-stream" },
    })
  })
  globalThis.Bun = { serve: ({ fetch }) => {
    handle = fetch
    return { port: 4321, stop: () => { stopped = true } }
  } }
  const cleanup = await plugin.setup({
    options: { completionURL },
    session: { hook: (name, callback) => {
      assert.equal(name, "model.request")
      hook = callback
    } },
  })
  t.after(() => {
    cleanup()
    delete globalThis.Bun
  })
  return {
    calls, hook,
    async compact(payload) {
      const event = { kind: "compaction", model, baseURL }
      hook(event)
      const response = await handle(new Request(event.baseURL + "/chat/completions", {
        method: "POST",
        body: JSON.stringify(payload),
      }))
      return response.text()
    },
    verifyCleanup() {
      cleanup()
      assert.equal(stopped, true)
    },
  }
}

const request = {
  model: model.id, stream: true, max_completion_tokens: 4096,
  messages: [{ role: "user", content: "Remember the work and summarize it." }],
}

test("retries length once at the original cap, excluding thinking on the retry", async (t) => {
  const relay = await setup(t, ["length", "stop"])
  assert.match(await relay.compact(request), /"finish_reason":"stop"/)
  assert.equal(relay.calls.length, 2)
  assert.deepEqual(relay.calls[0], request)
  assert.equal(relay.calls[1].max_completion_tokens, 4096)
  assert.equal(relay.calls[1].chat_template_kwargs.enable_thinking, false)
  assert.ok(relay.calls[1].messages[0].content.includes(prompt))
  assert.ok(relay.calls[1].messages[0].content.startsWith(request.messages[0].content))
  relay.verifyCleanup()
})

test("passes through a second length finish after the single retry", async (t) => {
  const relay = await setup(t, ["length", "length"])
  assert.match(await relay.compact(request), /"finish_reason":"length"/)
  assert.equal(relay.calls.length, 2)
})

test("leaves other requests alone and passes successful compaction through", async (t) => {
  const relay = await setup(t, ["stop"])
  for (const event of [
    { kind: "primary", model, baseURL },
    { kind: "compaction", model: { ...model, providerID: "other" }, baseURL },
    { kind: "compaction", model, baseURL: "http://other.invalid/v1" },
  ]) {
    const original = event.baseURL
    relay.hook(event)
    assert.equal(event.baseURL, original)
  }
  assert.match(await relay.compact(request), /"finish_reason":"stop"/)
  assert.deepEqual(relay.calls, [request])
})
