/**
 * tRPC-Agent JSON-RPC server for the DSH runtime.
 *
 * Replaces the official `sdk-jsonrpc-server` with the small protocol the
 * Python DSHAgent needs:
 *
 *   initialize            { cwd, provider?, model?,
 *                           reasoningEffort?, maxTokens? } -> { serverInfo }
 *   session/trpc-prompt   { sessionId, contentBlocks, cwd?, meta, jsonl?,
 *                           model?: { provider, model, reasoningEffort?, apiKey? } }
 *                                                       -> { messageId }
 *   session/trpc-cancel   { sessionId }                 -> { accepted }
 *   session/trpc-steer    { sessionId, contentBlocks }  -> { accepted }
 *   session/trpc-jsonl    { sessionId }                 -> { jsonl }
 *   shutdown                                          -> {}
 *
 * Per-turn `model` is applied through `agent.model.select()` before
 * `agent.followup()`. When `model` is omitted, the runtime default model
 * selected during `initialize` is applied instead of keeping a previous
 * session selection. If `model` also carries `apiKey`, the server keeps the
 * key in a private per-session map, strips it before `select()`, and
 * contributes the protocol-specific auth header in `llm-pi-ai/request-headers`
 * for calls whose session id and provider match the active turn. The key is
 * never written to the DSH session, metadata, or logs.
 *
 * When `jsonl` is present, the framework manages the session snapshot: an
 * empty `jsonl` means this is the first turn, so the server creates the
 * session through `ctx.agents.create()` and DSH builds the header; a
 * non-empty `jsonl` is seeded into `trpcSessionBackend` and DSH resumes
 * through `ctx.agents.resume()`. The JSONL header carries the session format
 * version; the backend validates it against `SESSION_FORMAT_VERSION`. When
 * `jsonl` is absent, the user's `SessionPersistence` provider owns the
 * session: the server uses `sessionPersistence.stat()` to decide create vs
 * resume and never touches the framework backend.
 *
 * Output is pushed as `session.assistant.delta`, `session.event`, and
 * `session.status` notifications. `session/trpc-prompt` itself only returns
 * the receipt; completion is `session.status: idle`. `session/trpc-jsonl`
 * returns the final JSONL and clears the in-memory backend record.
 *
 * `session/trpc-cancel` aborts the in-flight turn through `agent.cancel()`.
 * It only delivers the signal: DSH settles the turn on its own, appends
 * `turn/end` with an `aborted` reason, and reports `agent/status: idle`, so
 * the cancelled turn still ends with the usual idle notification and can be
 * fetched through `session/trpc-jsonl` like any other turn.
 *
 * `session/trpc-steer` queues one user message into the running turn through
 * `agent.steer()`. DSH claims it at the start of the next step and appends it
 * as a `user/message` event, so the next model request sees it. If the step in
 * flight would have ended the turn, DSH opens one more step for the queued
 * message.
 *
 * @module trpc-jsonrpc-server
 */

import { resolve } from 'node:path'
import { Context } from '@deepseek-ai/cordis'
import Schema from '@deepseek-ai/schemastery'
import { admitEncodedFile, admitEncodedImages } from '@deepseek-ai/dsh-attachment'
import { createUserMessage } from '@deepseek-ai/dsh-llm'
import { SessionId } from '@deepseek-ai/dsh-session'
import { JsonRpcLineTransport } from '@deepseek-ai/dsh-sdk-protocol'

export const name = 'trpc-jsonrpc-server'
export const inject = [
  'sdkAppStartup',
  'agents',
  'llm',
  'sessionPersistence',
  'trpcRequestContext',
]

/** provider route key -> pi-ai protocol, configured by the Python runtime. */
export const Config = Schema.object({
  providerApis: Schema.dict(Schema.string()).default({}),
})

const AUTH_HEADERS = Object.freeze({
  'openai-completions': { name: 'Authorization', prefix: 'Bearer ' },
  'openai-responses': { name: 'Authorization', prefix: 'Bearer ' },
  'anthropic-messages': { name: 'x-api-key', prefix: '' },
  'google-generative-ai': { name: 'x-goog-api-key', prefix: '' },
})

/** One active prompt turn. */
class RunSession {
  constructor(server, req) {
    this.server = server
    this.req = req
    this.agent = undefined
    this.handle = undefined
    this.started = false
    this.disposed = false
  }

  async start() {
    const hasJsonl = this.req.hasJsonl
    const backend = this.server.backend
    let shouldCreate

    if (hasJsonl) {
      if (backend === undefined) {
        throw new Error('session/trpc-prompt with jsonl requires trpcSessionBackend')
      }
      const hasSnapshot = this.req.jsonl.trim().length > 0
      if (hasSnapshot) {
        // Resume: replay the tRPC-side snapshot into the in-memory backend.
        backend.seed(this.req.sessionId, this.req.jsonl)
      } else if (backend.has(this.req.sessionId)) {
        // A previous create left a session behind without the tRPC side
        // persisting its snapshot. The tRPC session state is authoritative, so
        // discard the stale in-memory record and let DSH create a fresh one.
        backend.drop(this.req.sessionId)
      }
      shouldCreate = !hasSnapshot
    } else {
      // custom_persistent=True: the profile's SessionPersistence owns the
      // session. Ask it whether this session already exists.
      const persistence = this.server.ctx.sessionPersistence
      if (persistence === undefined) {
        throw new Error('session/trpc-prompt without jsonl requires a SessionPersistence provider')
      }
      const stat = await persistence.stat(SessionId(this.req.sessionId))
      shouldCreate = stat === undefined
    }

    const defaultModel = this.server.defaultModel
    const agentOptions = defaultModel === undefined ? {} : defaultModel

    if (shouldCreate) {
      // First turn: DSH builds the session header (including cwd) and the
      // persistence provider stores it through persistence.create(); Python
      // never writes the JSONL header itself.
      const cwd = this.req.cwd ?? this.server.cwd
      this.handle = await this.server.ctx.agents.create({
        sessionId: SessionId(this.req.sessionId),
        meta: { cwd },
        agentOptions,
      })
    } else {
      this.handle = await this.server.ctx.agents.resume({
        resumeSessionId: SessionId(this.req.sessionId),
        agentOptions,
      })
    }
    this.agent = this.handle.agent

    this.server.agentRuns.set(this.agent, this)
    this.server.requestContext.set({ sessionId: this.req.sessionId, meta: this.req.meta ?? {} })
    if (this.req.perTurnKey !== undefined) {
      this.server.perTurnApiKeys.set(this.req.sessionId, {
        run: this,
        ...this.req.perTurnKey,
      })
      delete this.req.perTurnKey
    }
    const selectedModel = this.req.model ?? this.server.defaultModel
    if (selectedModel !== undefined
      && !RunSession._sameModelSelection(this.agent.model.current(), selectedModel)) {
      this.agent.model.select(selectedModel)
    }

    const content = await RunSession._durablePromptContent(this.server.ctx, this.req.contentBlocks)
    const message = createUserMessage({
      content,
      source: { kind: 'user' },
    })
    this.agent.followup(message)
    this.started = true
    return { messageId: message.id }
  }

  onAssistantFrame(frame) {
    if (frame.type !== 'chunk') return
    const chunk = frame.chunk
    let delta
    if (chunk.type === 'text-delta') {
      delta = { kind: 'text', text: chunk.text }
    } else if (chunk.type === 'reasoning-delta') {
      delta = { kind: 'reasoning', text: chunk.text }
    } else {
      return
    }

    this.server.transport.notify('session.assistant.delta', {
      sessionId: this.req.sessionId,
      ...delta,
    })
  }

  async dispose() {
    if (this.disposed) return
    this.disposed = true
    if (this.agent !== undefined) this.server.agentRuns.delete(this.agent)
    this.server.requestContext.clear(this.req.sessionId)
    delete this.req.perTurnKey
    const keyEntry = this.server.perTurnApiKeys.get(this.req.sessionId)
    if (keyEntry?.run === this) this.server.perTurnApiKeys.delete(this.req.sessionId)
    if (this.handle !== undefined) await this.handle.dispose()
  }

  static _sameModelSelection(left, right) {
    if (left === undefined || right === undefined) return left === right
    return left.provider === right.provider
      && left.model === right.model
      && left.reasoningEffort === right.reasoningEffort
  }

  static _isEncodedImage(block) {
    return block !== null && typeof block === 'object'
      && block.type === 'image' && typeof block.data === 'string'
  }

  static _isEncodedFile(block) {
    return block !== null && typeof block === 'object'
      && block.type === 'file' && typeof block.data === 'string'
  }

  /**
   * Turn encoded image/file blocks into durable attachment references.
   *
   * Mirrors the official SDK server's durablePromptContent(): image bytes are
   * admitted as a batch, file bytes one by one, and every other block passes
   * through unchanged.
   */
  static async _durablePromptContent(ctx, blocks) {
    const images = blocks.filter(RunSession._isEncodedImage)
    const files = blocks.filter(RunSession._isEncodedFile)
    if (images.length === 0 && files.length === 0) return blocks

    const attachments = ctx.get('attachments')
    if (attachments === undefined) {
      throw new Error('DSH prompt content requires an attachment store')
    }

    const imageRefs = images.length === 0 ? [] : await admitEncodedImages(
      attachments,
      images.map(image => ({
        data: image.data,
        mediaType: image.mimeType,
        ...(image.name === undefined ? {} : { name: image.name }),
      })),
    )

    let imageIndex = 0
    const content = []
    for (const block of blocks) {
      if (RunSession._isEncodedImage(block)) {
        content.push({ type: 'image', attachment: imageRefs[imageIndex++] })
      } else if (RunSession._isEncodedFile(block)) {
        const ref = await admitEncodedFile(attachments, {
          data: block.data,
          ...(block.name === undefined ? {} : { name: block.name }),
        })
        content.push({ type: 'file', attachment: ref })
      } else {
        content.push(block)
      }
    }
    return content
  }
}

class TrpcJsonRpcServer {
  constructor(ctx, transport, config = {}) {
    this.ctx = ctx
    this.transport = transport
    this.cwd = process.cwd()
    this.defaultModel = undefined
    this.initialized = false
    this.shuttingDown = false
    this.runs = new Map()
    this.cleanups = new Map()
    this.agentRuns = new Map()
    this.perTurnApiKeys = new Map()
    this.providerApis = { ...(config.providerApis ?? {}) }
    this.disposers = []

    this.backend = ctx.get('trpcSessionBackend')
    this.requestContext = ctx.get('trpcRequestContext')
    if (this.requestContext === undefined) {
      throw new Error('trpc-jsonrpc-server requires trpcRequestContext service')
    }

    this.disposers.push(ctx.on('session/event', (session, event) => {
      this.transport.notify('session.event', { sessionId: String(session.id), event })
    }))
    this.disposers.push(ctx.on('agent/status', ({ agent, status }) => {
      const sessionId = String(agent.session.id)
      this.transport.notify('session.status', { sessionId, status })
      if (status === 'idle') this.finish(sessionId)
    }))
    this.disposers.push(ctx.on('agent/assistant-stream', ({ agent, frame }) => {
      const run = this.agentRuns.get(agent)
      if (run !== undefined) run.onAssistantFrame(frame)
    }))
    this.disposers.push(ctx.on('llm-pi-ai/request-headers', (request, headers, next) => {
      this._applyPerTurnApiKey(request, headers)
      return next()
    }))
  }

  _prepareModel(model) {
    if (model === undefined || model === null || typeof model !== 'object') {
      return { selection: model, perTurnKey: undefined }
    }
    if (!Object.hasOwn(model, 'apiKey')) {
      return { selection: model, perTurnKey: undefined }
    }
    const { apiKey, ...selection } = model
    if (apiKey === undefined) return { selection, perTurnKey: undefined }
    if (typeof apiKey !== 'string' || apiKey.trim().length === 0) {
      throw new TypeError('session/trpc-prompt model.apiKey must be a non-empty string')
    }
    const trimmedApiKey = apiKey.trim()
    if (typeof selection.provider !== 'string' || selection.provider.length === 0) {
      throw new TypeError('session/trpc-prompt model.apiKey requires a non-empty provider')
    }
    if (!Object.hasOwn(this.providerApis, selection.provider)) {
      throw new Error(
        `per-turn api_key requires provider "${selection.provider}" to be configured in DSHConfig.model`,
      )
    }
    const api = this.providerApis[selection.provider]
    if (typeof api !== 'string' || !Object.hasOwn(AUTH_HEADERS, api)) {
      throw new Error(`unsupported provider API "${api}" for per-turn api_key`)
    }
    return {
      selection,
      perTurnKey: {
        provider: selection.provider,
        api,
        apiKey: trimmedApiKey,
      },
    }
  }

  _applyPerTurnApiKey(request, headers) {
    if (request.sessionId === undefined) return
    const entry = this.perTurnApiKeys.get(String(request.sessionId))
    if (entry === undefined || entry.provider !== request.provider) return
    const auth = AUTH_HEADERS[entry.api]
    if (auth === undefined) {
      throw new Error(`unsupported provider API "${entry.api}" for per-turn api_key`)
    }
    headers.set(auth.name, `${auth.prefix}${entry.apiKey}`)
  }

  async initialize(params = {}) {
    if (this.initialized) throw new Error('trpc-jsonrpc-server is already initialized')
    if (this.shuttingDown) throw new Error('trpc-jsonrpc-server is shutting down')

    const cwd = resolve(typeof params.cwd === 'string' ? params.cwd : process.cwd())
    let model = TrpcJsonRpcServer._normalizeModel(params)
    if (model === undefined) {
      model = this._profileDefaultModel()
    }
    if (model === undefined) {
      throw new Error(
        'DSH initialize requires a model: configure DSHConfig.model or agent-default-model in the DSH profile',
      )
    }
    await this.ctx.llm.resolveCallConfig(model)

    this.cwd = cwd
    this.defaultModel = model
    this.initialized = true
    return { serverInfo: { name: 'deepseek-harness-sdk-runtime', version: '0.0.1' } }
  }

  _profileDefaultModel() {
    const defaults = this.ctx.get('agentDefaultModel')
    const selection = defaults?.currentSelection()
    if (selection === undefined || !selection.provider || !selection.model) {
      return undefined
    }
    return {
      provider: selection.provider,
      model: selection.model,
      ...(selection.reasoningEffort === undefined
        ? {}
        : { reasoningEffort: selection.reasoningEffort }),
    }
  }

  static _normalizeModel(params) {
    const hasProvider = params?.provider !== undefined
    const hasModel = params?.model !== undefined
    if (!hasProvider && !hasModel) return undefined
    if (typeof params.provider !== 'string' || params.provider.length === 0) {
      throw new TypeError('initialize provider must be a non-empty string')
    }
    if (typeof params.model !== 'string' || params.model.length === 0) {
      throw new TypeError('initialize model must be a non-empty string')
    }
    return {
      provider: params.provider,
      model: params.model,
      ...(params.reasoningEffort === undefined ? {} : { reasoningEffort: params.reasoningEffort }),
      ...(params.maxTokens === undefined ? {} : { maxTokens: params.maxTokens }),
    }
  }

  async prompt(params = {}) {
    if (!this.initialized) throw new Error('trpc-jsonrpc-server is not initialized')
    if (this.shuttingDown) throw new Error('trpc-jsonrpc-server is shutting down')
    if (typeof params.sessionId !== 'string' || params.sessionId.length === 0) {
      throw new TypeError('session/trpc-prompt requires a non-empty sessionId')
    }
    if (!Array.isArray(params.contentBlocks)) {
      throw new TypeError('session/trpc-prompt requires contentBlocks')
    }
    const hasJsonl = params.jsonl !== undefined
    if (hasJsonl && typeof params.jsonl !== 'string') {
      throw new TypeError('session/trpc-prompt jsonl must be a string')
    }

    const preparedModel = this._prepareModel(params.model)
    return this.startRun({
      sessionId: params.sessionId,
      contentBlocks: params.contentBlocks,
      hasJsonl,
      jsonl: hasJsonl ? params.jsonl : undefined,
      cwd: typeof params.cwd === 'string' && params.cwd.length > 0 ? params.cwd : undefined,
      meta: params.meta && typeof params.meta === 'object' ? params.meta : {},
      model: preparedModel.selection,
      perTurnKey: preparedModel.perTurnKey,
    })
  }

  async startRun(req) {
    const sessionId = req.sessionId
    if (this.runs.has(sessionId)) throw new Error(`session busy: ${sessionId}`)

    const pendingCleanup = this.cleanups.get(sessionId)
    if (pendingCleanup !== undefined) {
      await pendingCleanup
    }
    if (this.runs.has(sessionId)) throw new Error(`session busy: ${sessionId}`)

    const run = new RunSession(this, req)
    this.runs.set(sessionId, run)
    try {
      return await run.start()
    } catch (error) {
      this.runs.delete(sessionId)
      await run.dispose().catch(() => {})
      throw error
    }
  }

  cancel(params = {}) {
    const sessionId = params.sessionId
    if (typeof sessionId !== 'string' || sessionId.length === 0) {
      throw new TypeError('session/trpc-cancel requires a non-empty sessionId')
    }
    const run = this.runs.get(sessionId)
    if (run === undefined || !run.started) {
      // The turn already settled (or has not started yet): nothing to abort.
      return { accepted: false }
    }
    // `agent.cancel()` clears the inbox and aborts the running phase, so the
    // turn stops at the next abort check and DSH appends `turn/end` with an
    // `aborted` reason. It returns synchronously; settlement is observed
    // through `agent/status: idle`. `keepInbox` is deliberately not used: a
    // retained message would wake the agent into another turn after the abort.
    run.agent.cancel({ kind: 'user' })
    return { accepted: true }
  }

  async steer(params = {}) {
    const sessionId = params.sessionId
    if (typeof sessionId !== 'string' || sessionId.length === 0) {
      throw new TypeError('session/trpc-steer requires a non-empty sessionId')
    }
    if (!Array.isArray(params.contentBlocks)) {
      throw new TypeError('session/trpc-steer requires contentBlocks')
    }
    const run = this.runs.get(sessionId)
    if (run === undefined || !run.started) {
      // The turn already settled (or has not started yet): nothing to steer.
      return { accepted: false }
    }
    const content = await RunSession._durablePromptContent(this.ctx, params.contentBlocks)
    if (this.runs.get(sessionId) !== run || run.disposed) {
      // The turn settled while the steering payload was being prepared.
      return { accepted: false }
    }
    // `agent.steer()` splices the message into the next-step inbox and
    // returns synchronously; DSH claims it when the next step starts.
    run.agent.steer(createUserMessage({ content, source: { kind: 'user' } }))
    return { accepted: true }
  }

  finish(sessionId) {
    const run = this.runs.get(sessionId)
    if (run === undefined || !run.started) {
      return
    }
    this.runs.delete(sessionId)
    const cleanup = run.dispose().finally(() => {
      if (this.cleanups.get(sessionId) === cleanup) this.cleanups.delete(sessionId)
    })
    this.cleanups.set(sessionId, cleanup)
    void cleanup.catch(() => {})
  }

  async getJsonl(params = {}) {
    if (this.backend === undefined) {
      throw new Error('session/trpc-jsonl requires trpcSessionBackend')
    }
    const sessionId = params.sessionId
    if (typeof sessionId !== 'string' || sessionId.length === 0) {
      throw new TypeError('session/trpc-jsonl requires a non-empty sessionId')
    }
    if (this.runs.has(sessionId)) {
      throw new Error(`session busy: ${sessionId}`)
    }

    const cleanup = this.cleanups.get(sessionId)
    if (cleanup !== undefined) {
      await cleanup
    }

    await this.backend.closeSession(sessionId)
    const snapshot = this.backend.snapshot(sessionId)
    if (snapshot === undefined) throw new Error(`unknown session: ${sessionId}`)
    this.backend.drop(sessionId)
    return { jsonl: snapshot.jsonl }
  }

  async handleRequest(method, params = {}) {
    switch (method) {
      case 'initialize': return this.initialize(params)
      case 'session/trpc-prompt': return this.prompt(params)
      case 'session/trpc-cancel': return this.cancel(params)
      case 'session/trpc-steer': return this.steer(params)
      case 'session/trpc-jsonl': return this.getJsonl(params)
      case 'shutdown': return this.shutdown()
      default: throw new Error(`unknown tRPC DSH runtime method: ${method}`)
    }
  }

  async shutdown() {
    this.shuttingDown = true
    while (this.disposers.length > 0) {
      try {
        this.disposers.pop()?.()
      } catch {
        // Teardown continues; listener errors are already best-effort.
      }
    }
    const runs = [...this.runs.values()]
    this.runs.clear()
    await Promise.allSettled(runs.map(run => run.dispose()))
    await Promise.allSettled([...this.cleanups.values()])
    this.cleanups.clear()
    this.perTurnApiKeys.clear()
    return {}
  }
}

export function apply(ctx, config = {}) {
  const rootFiber = ctx[Context.root].fiber
  const transport = new JsonRpcLineTransport(process.stdin, process.stdout)
  const server = new TrpcJsonRpcServer(ctx, transport, config)

  let exitTask
  const disposeAndExit = () => {
    exitTask ??= (async () => {
      await Promise.allSettled([Promise.resolve().then(() => transport.flush())])
      await Promise.allSettled([Promise.resolve().then(() => rootFiber.dispose())])
      process.exit(0)
    })()
    return exitTask
  }

  transport.onRequest(async (method, params) => {
    if (method === 'initialize') await ctx.get('loader')?.await()
    const result = await server.handleRequest(method, params)
    if (method === 'shutdown') setImmediate(() => { void disposeAndExit() })
    return result
  })

  ctx.effect(() => {
    transport.start()
    return async () => {
      await server.shutdown()
      transport.close()
    }
  }, 'trpc-jsonrpc.serve')
}
