import { fork } from "node:child_process"
import {
  appendFileSync,
  chmodSync,
  closeSync,
  cpSync,
  existsSync,
  mkdirSync,
  openSync,
  readFileSync
} from "node:fs"
import { dirname, join, resolve } from "node:path"
import { setTimeout as sleep } from "node:timers/promises"
import { pathToFileURL } from "node:url"

const parsePositiveInt = (raw, label) => {
  if (raw === undefined || raw === "") return undefined
  const value = Number(raw)
  if (!Number.isInteger(value) || value < 1)
    throw new Error(`${label} must be a positive integer`)
  return value
}

const parseArgs = (argv) => {
  const parsed = {}
  for (let i = 0; i < argv.length; i++) {
    const flag = argv[i]
    const value = argv[i + 1]
    if (flag === "--repo" && value) {
      parsed.repo = value
      i++
    } else if (flag === "--run-dir" && value) {
      parsed.runDir = value
      i++
    } else if (flag === "--model" && value) {
      parsed.model = value
      i++
    } else if (flag === "--seed-wiki" && value) {
      parsed.seedWiki = value
      i++
    } else if (flag === "--seed-fixture" && value) {
      parsed.seedFixture = value
      i++
    } else if (flag === "--fixture-map" && value) {
      parsed.fixtureMap = value
      i++
    } else if (flag === "--context-limit" && value) {
      parsed.contextLimit = value
      i++
    } else if (flag === "--compaction-trigger" && value) {
      parsed.compactionTrigger = value
      i++
    } else if (flag === "--reasoning-effort" && value) {
      parsed.reasoningEffort = value
      i++
    } else {
      throw new Error(`Unknown Arden connector argument: ${flag}`)
    }
  }
  return parsed
}

const normalizeFixtureEntry = (data, baseDir, pathLabel) => {
  if (!data || typeof data !== "object" || Array.isArray(data))
    throw new Error(`Seed fixture must be a JSON object (${pathLabel})`)
  const contextLimit = parsePositiveInt(data.context_limit, "context_limit")
  const compactionTrigger = parsePositiveInt(data.compaction_trigger, "compaction_trigger")
  if (
    contextLimit !== undefined &&
    compactionTrigger !== undefined &&
    compactionTrigger > contextLimit
  ) {
    throw new Error("compaction_trigger must not exceed context_limit")
  }
  return {
    path: pathLabel,
    wikiDir: typeof data.wiki_dir === "string" ? resolve(baseDir, data.wiki_dir) : undefined,
    space: data.space ?? undefined,
    priorSessions: Array.isArray(data.prior_sessions) ? data.prior_sessions : undefined,
    approvalMode: typeof data.approval_mode === "string" ? data.approval_mode : undefined,
    contextLimit,
    compactionTrigger,
    reasoningEffort: typeof data.reasoning_effort === "string" ? data.reasoning_effort : undefined
  }
}

const loadSeedFixture = (fixturePath) => {
  if (fixturePath === undefined) return undefined
  const resolvedPath = resolve(fixturePath)
  if (!existsSync(resolvedPath)) throw new Error(`Seed fixture does not exist: ${resolvedPath}`)
  const data = JSON.parse(readFileSync(resolvedPath, "utf8"))
  return normalizeFixtureEntry(data, dirname(resolvedPath), resolvedPath)
}

const loadFixtureMap = (mapPath) => {
  if (mapPath === undefined) return undefined
  const resolvedPath = resolve(mapPath)
  if (!existsSync(resolvedPath)) throw new Error(`Fixture map does not exist: ${resolvedPath}`)
  const data = JSON.parse(readFileSync(resolvedPath, "utf8"))
  if (!data || typeof data !== "object" || Array.isArray(data))
    throw new Error("Fixture map must be a JSON object keyed by case_id")
  const baseDir = dirname(resolvedPath)
  const entries = {}
  for (const [caseId, value] of Object.entries(data)) {
    entries[caseId] = normalizeFixtureEntry(value, baseDir, `${resolvedPath}#${caseId}`)
  }
  return entries
}

export const resolveCaseConfig = (config, caseId) => {
  if (!config.fixtureMap) return config
  if (!caseId || !Object.prototype.hasOwnProperty.call(config.fixtureMap, caseId)) {
    throw new Error(`Fixture map has no entry for case_id: ${caseId ?? "(missing)"}`)
  }
  const entry = config.fixtureMap[caseId]
  const seedWiki = config.seedWiki ?? entry.wikiDir
  if (
    seedWiki !== undefined &&
    (!existsSync(join(seedWiki, "pages")) || !existsSync(join(seedWiki, ".wiki-history")))
  ) {
    throw new Error(`Seed wiki for ${caseId} must contain pages/ and .wiki-history/`)
  }
  const contextLimit = config.contextLimit ?? entry.contextLimit
  const compactionTrigger = config.compactionTrigger ?? entry.compactionTrigger
  if (
    contextLimit !== undefined &&
    compactionTrigger !== undefined &&
    compactionTrigger > contextLimit
  ) {
    throw new Error(`compactionTrigger must not exceed contextLimit for ${caseId}`)
  }
  return {
    ...config,
    seedWiki,
    seedFixture: config.seedFixture ?? entry,
    contextLimit,
    compactionTrigger,
    reasoningEffort: config.reasoningEffort ?? entry.reasoningEffort
  }
}

export const trialConfig = (env = process.env, argv = []) => {
  const args = parseArgs(argv)
  const rawRepo = args.repo ?? env.OVERNIGHT_ARDEN_REPO
  const rawRunDir = args.runDir ?? env.OVERNIGHT_ARDEN_RUN_DIR ?? env.OVERNIGHT_AGENT_DIRECTORY
  if (!rawRepo || !rawRunDir)
    throw new Error("OVERNIGHT_ARDEN_REPO and OVERNIGHT_ARDEN_RUN_DIR are required")
  const repo = resolve(rawRepo)
  const baseRunDir = resolve(rawRunDir)
  const namespace = env.OVERNIGHT_CHAT_NAMESPACE
  const chatId = env.OVERNIGHT_CHAT_ID
  if ((namespace === undefined) !== (chatId === undefined))
    throw new Error("Episode chat identity and namespace must be supplied together")
  if (namespace !== undefined && (!/^(?:[a-f0-9]{2})+$/.test(namespace) || !chatId))
    throw new Error("Invalid episode chat namespace")
  const runDir = namespace === undefined ? baseRunDir : join(baseRunDir, "chats", namespace)
  if (!existsSync(join(repo, "apps/server/dist/index.js")))
    throw new Error("Build the Arden server before this trial")
  const rawSeedFixture = args.seedFixture ?? env.OVERNIGHT_ARDEN_SEED_FIXTURE
  const seedFixture = loadSeedFixture(rawSeedFixture)
  const rawFixtureMap = args.fixtureMap ?? env.OVERNIGHT_ARDEN_FIXTURE_MAP
  const fixtureMap = loadFixtureMap(rawFixtureMap)
  const rawSeedWiki = args.seedWiki ?? env.OVERNIGHT_ARDEN_SEED_WIKI ?? seedFixture?.wikiDir
  const seedWiki = rawSeedWiki ? resolve(rawSeedWiki) : undefined
  if (
    seedWiki !== undefined &&
    (!existsSync(join(seedWiki, "pages")) || !existsSync(join(seedWiki, ".wiki-history")))
  ) {
    throw new Error("OVERNIGHT_ARDEN_SEED_WIKI must contain pages/ and .wiki-history/")
  }
  const contextLimit = parsePositiveInt(
    args.contextLimit ?? env.OVERNIGHT_ARDEN_CONTEXT_LIMIT,
    "contextLimit"
  )
  const compactionTrigger = parsePositiveInt(
    args.compactionTrigger ?? env.OVERNIGHT_ARDEN_COMPACTION_TRIGGER,
    "compactionTrigger"
  )
  if (
    contextLimit !== undefined &&
    compactionTrigger !== undefined &&
    compactionTrigger > contextLimit
  ) {
    throw new Error("compactionTrigger must not exceed contextLimit")
  }
  const reasoningEffort = args.reasoningEffort ?? env.OVERNIGHT_ARDEN_REASONING_EFFORT ?? undefined
  const databasePath = join(runDir, "arden.db")
  if (existsSync(databasePath)) throw new Error("Trial Arden database already exists")
  mkdirSync(runDir, { recursive: true, mode: 0o700 })
  chmodSync(runDir, 0o700)
  return {
    repo,
    runDir,
    databasePath,
    chatId,
    seedWiki,
    seedFixture,
    fixtureMap,
    contextLimit,
    compactionTrigger,
    reasoningEffort,
    model: args.model ?? env.OVERNIGHT_ARDEN_MODEL ?? "openai-codex/gpt-6-luna",
    epochMs: Math.floor(Date.now() / 1000) * 1000
  }
}

export class NativeEvidence {
  constructor(runDir) {
    this.fd = openSync(join(runDir, "arden-native.jsonl"), "a", 0o600)
  }
  write(kind, value = {}) {
    appendFileSync(this.fd, JSON.stringify({ kind, ...value }) + "\n")
  }
  close() {
    if (this.fd === undefined) return
    closeSync(this.fd)
    this.fd = undefined
  }
}

const OWN_PROCESS_GROUP = { detached: true }

const signalProcessGroup = (pid, signal) => {
  if (!pid) return
  try {
    process.kill(-pid, signal)
  } catch (error) {
    if (error.code !== "ESRCH") throw error
  }
}

export class ArdenProcess {
  constructor(config, evidence) {
    this.config = config
    this.evidence = evidence
    this.commandNumber = 0
    this.pending = new Map()
    this.onParentExit = () => this.killHostAndItsDescendants()
  }

  killHostAndItsDescendants() {
    signalProcessGroup(this.child?.pid, "SIGKILL")
  }

  async start(time) {
    const { repo, runDir, databasePath, epochMs, seedWiki } = this.config
    if (seedWiki !== undefined) {
      const targetWiki = join(runDir, "memory", "wiki")
      if (!existsSync(targetWiki)) {
        mkdirSync(join(runDir, "memory"), { recursive: true, mode: 0o700 })
        cpSync(seedWiki, targetWiki, { recursive: true })
      }
    }
    const serverLog = openSync(join(runDir, "server.log"), "a", 0o600)
    try {
      this.child = fork(join(import.meta.dirname, "arden-host.mjs"), [], {
      execArgv: ["--import", pathToFileURL(join(import.meta.dirname, "clock.mjs")).href],
      env: {
        PATH: process.env.PATH,
        HOME: process.env.HOME,
        TZ: "UTC",
        ARDEN_DIR: runDir,
        OVERNIGHT_ARDEN_REPO: repo,
        OVERNIGHT_NATIVE_TIME_MS: String(epochMs + time * 1000)
      },
      stdio: ["ignore", serverLog, serverLog, "ipc"],
      ...OWN_PROCESS_GROUP
      })
    } finally {
      closeSync(serverLog)
    }
    process.once("exit", this.onParentExit)
    // Node: a failed spawn emits error + close without exit, so close is the lifetime end.
    this.exited = new Promise((resolveExit) =>
      this.child.once("close", () => {
        this.closed = true
        resolveExit()
      })
    )
    this.child.on("message", (message) => this.receive(message))
    this.child.once("error", (error) => this.fail(error))
    this.child.once("exit", (code, signal) =>
      this.fail(new Error(`Arden host exited: ${code ?? signal}`))
    )
    await this.waitFor("ready", 20_000)
    const runtimeOptions = {
      ...(this.config.contextLimit !== undefined ? { contextLimit: this.config.contextLimit } : {}),
      ...(this.config.compactionTrigger !== undefined
        ? { compactionTrigger: this.config.compactionTrigger }
        : {})
    }
    const started = await this.send({
      op: "start",
      options: { port: 0, databasePath, sharedSkillRoots: [] },
      priorSessions: this.config.seedFixture?.priorSessions ?? [],
      runtime: {
        module: join(import.meta.dirname, "runtime.mjs"),
        export: "makeRuntime",
        args: [repo, runtimeOptions]
      }
    })
    this.base = new URL(started.url)
    const { HeadlessClient } = await import(
      pathToFileURL(join(repo, "libs/headless/dist/index.js"))
    )
    this.client = new HeadlessClient({ baseUrl: this.base })
  }

  receive(message) {
    let key = message?.id
    if (message?.op === "ready") key = "ready"
    else if (message?.overnightClockMs !== undefined)
      key = `clock:${message.overnightClockMs}`
    const pending = this.pending.get(key)
    if (!pending) return
    this.pending.delete(key)
    clearTimeout(pending.timer)
    if (message.ok === false) pending.reject(new Error(message.error))
    else pending.resolve(message)
  }

  fail(error) {
    this.failure = error
    for (const pending of this.pending.values()) {
      clearTimeout(pending.timer)
      pending.reject(error)
    }
    this.pending.clear()
  }

  check() {
    if (this.failure) throw this.failure
  }

  waitFor(key, timeoutMs) {
    this.check()
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(key)
        reject(new Error(`Arden host timed out: ${key}`))
      }, timeoutMs)
      this.pending.set(key, { resolve, reject, timer })
    })
  }

  send(message, timeoutMs = 120_000) {
    const id = `bridge-${++this.commandNumber}`
    const key =
      message.overnightClockMs === undefined ? id : `clock:${message.overnightClockMs}`
    const answer = this.waitFor(key, timeoutMs)
    this.child.send({ id, ...message }, (error) => {
      if (error) this.fail(error)
    })
    return answer
  }

  async moveClock(time) {
    const target = this.config.epochMs + time * 1000
    const answer = await this.send({ overnightClockMs: target }, 20_000)
    this.evidence.write("clock", { time, native_time_ms: answer.overnightClockMs })
  }

  async request(method, path, body) {
    this.check()
    const response = await fetch(new URL(path, this.base), {
      method,
      headers: { "content-type": "application/json" },
      signal: AbortSignal.timeout(120_000),
      ...(body === undefined ? {} : { body: JSON.stringify(body) })
    })
    const text = await response.text()
    if (!response.ok) throw new Error(`${method} ${path}: ${response.status} ${text.slice(0, 400)}`)
    return text ? JSON.parse(text) : undefined
  }

  async close() {
    process.off("exit", this.onParentExit)
    if (!this.child) return
    signalProcessGroup(this.child.pid, "SIGTERM")
    await Promise.race([this.exited, sleep(5_000, undefined, { ref: false })])
    this.killHostAndItsDescendants()
    if (!this.closed) {
      await Promise.race([this.exited, sleep(1_000, undefined, { ref: false })])
      if (!this.closed) throw new Error("Arden host did not close after SIGKILL")
    }
  }
}
