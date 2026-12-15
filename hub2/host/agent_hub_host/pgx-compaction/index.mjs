const MODEL = "glm-5.3-flash"
const MAX_STREAM_BYTES = 4 * 1024 * 1024
const RETRY_TIMEOUT_MS = 240_000
const KEEPALIVE_MS = 10_000
const KEEPALIVE = new TextEncoder().encode(": PGX compaction pending\n\n")
const BRIEF_SUMMARY = "\n\nKeep the required Markdown headings. Use at most 500 words total. " +
  "Prioritize the user’s constraints, completed work, exact evidence, and the next pending action."

// Inspect a clone so the native OpenCode parser still receives the original
// response on success, provider errors, and responses we cannot classify.
async function reachedOutputLimit(response) {
  const reader = response.clone().body?.getReader()
  if (!reader) return false
  const decoder = new TextDecoder()
  let bytes = 0
  let pending = ""
  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) return false
      bytes += value.byteLength
      if (bytes > MAX_STREAM_BYTES) return false
      const lines = (pending + decoder.decode(value, { stream: true })).split("\n")
      pending = lines.pop()
      for (const line of lines) {
        if (!line.startsWith("data:")) continue
        const data = line.slice(5).trim()
        if (!data || data === "[DONE]") continue
        const finish = JSON.parse(data).choices?.[0]?.finish_reason
        if (finish) return finish === "length"
      }
    }
  } catch {
    return false
  } finally {
    // The other branch of the tee is consumed by OpenCode. Awaiting
    // cancellation here would wait for that consumer before returning to it.
    void reader.cancel().catch(() => {})
  }
}

function isCompletionStream(response) {
  return response.ok && response.headers.get("content-type")?.startsWith("text/event-stream")
}

async function retryOnOutputLimit(response, send, body, signal) {
  if (!await reachedOutputLimit(response)) return response
  const prompt = body.messages?.at(-1)
  if (prompt?.role !== "user" || typeof prompt.content !== "string") return response

  prompt.content += BRIEF_SUMMARY
  body.chat_template_kwargs = { ...body.chat_template_kwargs, enable_thinking: false }
  try {
    // Keep the original token limit and transcript. A second length finish
    // goes back to OpenCode, which records its native compaction failure.
    const retry = await send(body, AbortSignal.any([signal, AbortSignal.timeout(RETRY_TIMEOUT_MS)]))
    if (isCompletionStream(retry)) {
      void response.body.cancel().catch(() => {})
      return retry
    }
    void retry.body?.cancel().catch(() => {})
  } catch {
    // The original response carries the native typed failure.
  }
  return response
}

function relayCompletion(response, send, body, abort, signal) {
  // Return headers and keep the client stream alive during the first attempt.
  // Only release summary deltas after we know which attempt OpenCode will use.
  let keepalive
  let reader
  const stream = new ReadableStream({
    start(controller) {
      keepalive = setInterval(() => controller.enqueue(KEEPALIVE), KEEPALIVE_MS)
      void (async () => {
        try {
          const chosen = await retryOnOutputLimit(response, send, body, signal)
          signal.throwIfAborted()
          clearInterval(keepalive)
          reader = chosen.body.getReader()
          while (true) {
            const { done, value } = await reader.read()
            if (done) break
            controller.enqueue(value)
          }
          controller.close()
        } catch (error) {
          if (!abort.signal.aborted) controller.error(error)
        } finally {
          clearInterval(keepalive)
          reader?.releaseLock()
        }
      })()
    },
    cancel(reason) {
      clearInterval(keepalive)
      abort.abort(reason)
      return reader?.cancel(reason)
    },
  })
  return new Response(stream, { headers: { "content-type": "text/event-stream" } })
}

export default {
  id: "agent-hub.pgx-compaction",
  async setup({ options, session }) {
    let server
    const path = "/" + crypto.randomUUID()
    await session.hook("model.request", (event) => {
      if (event.kind !== "compaction" || event.model.providerID !== "pgx" || event.model.id !== MODEL ||
          !event.baseURL || event.baseURL.replace(/\/$/, "") + "/chat/completions" !== options.completionURL) return

      // The pinned OpenCode version uses a native transport for this provider.
      // Its HTTP hooks rewrap the transport even for normal completion calls.
      server ??= Bun.serve({
        hostname: "127.0.0.1",
        port: 0,
        idleTimeout: 0,
        maxRequestBodySize: 16 * 1024 * 1024,
        async fetch(request) {
          if (request.method !== "POST" || new URL(request.url).pathname !== path + "/chat/completions") {
            return new Response(null, { status: 404 })
          }
          const body = await request.json()
          if (body.model !== MODEL || body.stream !== true) return new Response(null, { status: 400 })
          const headers = new Headers(request.headers)
          headers.delete("host")
          headers.delete("content-length")
          const abort = new AbortController()
          const signal = AbortSignal.any([request.signal, abort.signal])
          const send = (payload, signal) => fetch(options.completionURL, {
            method: "POST",
            headers,
            body: JSON.stringify(payload),
            redirect: "error",
            signal,
          })
          const response = await send(body, signal)
          return isCompletionStream(response) ? relayCompletion(response, send, body, abort, signal) : response
        }
      })
      event.baseURL = `http://127.0.0.1:${server.port}${path}`
    }, { providerID: "pgx" })
    return () => { server?.stop(true) }
  },
}
