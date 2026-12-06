import { readFileSync } from "node:fs"
import { homedir } from "node:os"
import { join } from "node:path"
import { pathToFileURL } from "node:url"

const clampModelHost = (modelHost, { contextLimit, compactionTrigger } = {}) => {
  if (contextLimit === undefined && compactionTrigger === undefined) return modelHost
  return {
    ...modelHost,
    models: modelHost.models.map((model) => {
      const hardLimit =
        contextLimit === undefined
          ? model.context.hardLimit
          : Math.min(model.context.hardLimit, contextLimit)
      const defaultTrigger =
        contextLimit === undefined
          ? model.context.compactionTrigger
          : Math.min(model.context.compactionTrigger, Math.max(1, Math.floor(hardLimit * 0.65)))
      const targetTrigger =
        compactionTrigger === undefined
          ? defaultTrigger
          : Math.min(defaultTrigger, compactionTrigger)
      return {
        ...model,
        context: {
          ...model.context,
          hardLimit,
          compactionTrigger: Math.min(hardLimit, Math.max(1, targetTrigger))
        }
      }
    })
  }
}

export const makeRuntime = async (repo, options = {}) => {
  const auth = JSON.parse(readFileSync(join(homedir(), ".codex", "auth.json"), "utf8"))
  const accessToken = auth?.tokens?.access_token
  if (typeof accessToken !== "string" || accessToken.length === 0)
    throw new Error("Codex login has no access token")
  const claims = JSON.parse(Buffer.from(accessToken.split(".")[1] ?? "", "base64url").toString())
  if (typeof claims.exp === "number" && claims.exp * 1000 < Date.now() + 10 * 60_000)
    throw new Error("Codex access token expires too soon; refresh the Codex login")
  const accountId = auth?.tokens?.account_id
  const credential = {
    accessToken,
    ...(typeof accountId === "string" ? { headers: { "chatgpt-account-id": accountId } } : {})
  }
  const module = await import(
    pathToFileURL(join(repo, "apps/server/dist/index.js"))
  )
  const runtime = await module.makeOpenAiCodexRuntime({
    credentials: { get: async () => credential },
    initialCredential: credential,
    appVersion: "overnight-eval"
  })
  if (runtime === null) throw new Error("Codex login was rejected")
  if (options.contextLimit === undefined && options.compactionTrigger === undefined) return runtime
  return {
    ...runtime,
    modelHost: clampModelHost(runtime.modelHost, options),
    refreshModelHost: async () => clampModelHost(await runtime.refreshModelHost(), options)
  }
}
