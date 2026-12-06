import { createHash } from "node:crypto"
import { join } from "node:path"
import { pathToFileURL } from "node:url"

const repo = process.env.OVERNIGHT_ARDEN_REPO
if (!repo) throw new Error("OVERNIGHT_ARDEN_REPO is required")
const { startServer } = await import(pathToFileURL(join(repo, "apps/server/dist/index.js")).href)

const seedPriorSessions = async ({ databasePath, modelHost, priorSessions }) => {
  if (!Array.isArray(priorSessions) || priorSessions.length === 0) return
  const fromRepo = (rel) => import(pathToFileURL(join(repo, rel)).href)
  const [
    { Clock, Effect, Layer, ManagedRuntime },
    { PersistenceWriteQueue },
    { sqliteStoresLayer },
    { automationRulesLayer },
    { chatRulesLayer },
    { SessionStore },
    { CHAT_WRITE_START, ChatWriteStore },
    { ROLE }
  ] = await Promise.all([
    fromRepo("node_modules/effect/dist/index.js"),
    fromRepo("apps/server/dist/persistence/write-queue.js"),
    fromRepo("apps/server/dist/persistence/sqlite/layer.js"),
    fromRepo("apps/server/dist/automations/rules.js"),
    fromRepo("apps/server/dist/chat/rules.js"),
    fromRepo("apps/server/dist/persistence/sessions/store.js"),
    fromRepo("apps/server/dist/persistence/chat/store.js"),
    fromRepo("libs/std/dist/message-vocabulary.js")
  ])
  let fixtureTime = 0
  const liveClock = Effect.runSync(Clock.Clock)
  const fixtureClock = Layer.succeed(Clock.Clock, {
    ...liveClock,
    currentTimeMillisUnsafe: () => fixtureTime,
    currentTimeMillis: Effect.sync(() => fixtureTime),
    currentTimeNanosUnsafe: () => BigInt(fixtureTime) * 1000000n,
    currentTimeNanos: Effect.sync(() => BigInt(fixtureTime) * 1000000n)
  })
  const stores = sqliteStoresLayer({
    dataDir: null,
    filename: databasePath,
    models: { kind: "ready", host: modelHost }
  }).pipe(
    Layer.provide(Layer.merge(automationRulesLayer, chatRulesLayer)),
    Layer.provide(PersistenceWriteQueue.layer),
    Layer.provideMerge(fixtureClock)
  )
  const managed = ManagedRuntime.make(stores)
  try {
    await managed.runPromise(
      Effect.gen(function* () {
        const sessions = yield* SessionStore
        const chat = yield* ChatWriteStore
        for (const source of priorSessions) {
          fixtureTime = Date.parse(source.date)
          if (!Number.isFinite(fixtureTime)) throw new Error(`Invalid prior session date: ${source.date}`)
          const session = yield* sessions.create({ name: source.title ?? `${source.id} (${source.date})` })
          const messages = source.messages.map((message, index) => ({
            message_id: `${session.sessionId}-${index}`,
            role: message.role,
            content: message.content,
            created_at: new Date(fixtureTime + index * 1000).toISOString(),
            ...(message.role === ROLE.user ? { client_id: `${session.sessionId}-${index}` } : {})
          }))
          for (let index = 0; index < messages.length; ) {
            const user = messages[index]
            if (user.role !== ROLE.user)
              throw new Error("Prior session must start each turn with a user message")
            let end = index + 1
            while (end < messages.length && messages[end].role !== ROLE.user) end += 1
            const turn = messages.slice(index + 1, end)
            if (!turn.length || turn.some((message) => message.role !== ROLE.assistant))
              throw new Error("Prior session requires user/assistant turns")
            const started = yield* chat.start({
              sessionId: session.sessionId,
              clientId: user.message_id,
              requestHash: createHash("sha256").update(JSON.stringify(user)).digest("hex"),
              assistantMessageId: turn[0].message_id,
              message: user
            })
            if (started._tag !== CHAT_WRITE_START.started)
              throw new Error("Prior session seed unexpectedly reused a Run")
            yield* chat.finish({
              runId: started.runId,
              messages: [...started.activeMessages, ...turn],
              captureMemory: false
            })
            index = end
          }
        }
      })
    )
  } finally {
    await managed.dispose()
  }
}

let runtime
let server

const documents = new Map()
const transportSecrets = new Map()
const transportSecretKey = (target) => JSON.stringify([target.secretKey, target.binding])
const nothing = async () => null
const vault = {
  readDocument: async (target) => documents.get(target.documentKey) ?? null,
  writeDocument: async (target, value) => void documents.set(target.documentKey, value),
  clearDocument: async (target) => void documents.delete(target.documentKey),
  read: nothing,
  write: async () => {},
  clear: async () => {},
  resolveClient: nothing,
  readTransportSecrets: async (target) => transportSecrets.get(transportSecretKey(target)) ?? null,
  writeTransportSecrets: async (target, secrets) => {
    transportSecrets.set(transportSecretKey(target), secrets)
  },
  clearTransportSecrets: async (target) => {
    transportSecrets.delete(transportSecretKey(target))
  }
}

const handle = async (message) => {
  switch (message.op) {
    case "start": {
      const spec = message.runtime
      runtime ??= await (await import(pathToFileURL(spec.module).href))[spec.export](...spec.args)
      if (Array.isArray(message.priorSessions) && message.priorSessions.length > 0) {
        await seedPriorSessions({
          databasePath: message.options.databasePath,
          modelHost: runtime.modelHost,
          priorSessions: message.priorSessions
        })
      }
      server = await startServer({
        ...message.options,
        credentialVault: vault,
        provider: runtime.provider,
        modelHost: runtime.modelHost,
        ...(runtime.refreshModelHost ? { refreshModelHost: runtime.refreshModelHost } : {})
      })
      return { url: server.url.href }
    }
    case "stop":
      await server?.stop()
      server = undefined
      return {}
    default:
      throw new Error(`Unknown host message ${message.op}`)
  }
}

process.on("message", (message) => {
  if (message?.op === undefined) return
  handle(message).then(
    (result) => process.send({ id: message.id, ok: true, ...result }),
    (error) => process.send({ id: message.id, ok: false, error: String(error?.stack ?? error) })
  )
})
process.send({ op: "ready" })
