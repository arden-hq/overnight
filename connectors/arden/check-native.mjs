#!/usr/bin/env node
import { existsSync, readdirSync, readFileSync, writeFileSync } from "node:fs"
import { basename, join, resolve } from "node:path"
import { DatabaseSync } from "node:sqlite"
import { fileURLToPath } from "node:url"

const UUID_RE = /\b[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b/gi
const EAGER_TOOLS = new Set([
  "wiki_read_page",
  "wiki_search",
  "wiki_list_pages",
  "ask_user",
  "session_search_transcripts",
  "session_read",
  "session_list",
  "code_mode",
  "file_read",
  "file_list",
  "file_find",
  "file_search_text",
  "file_write",
  "file_edit",
  "web_fetch",
  "exec_command",
  "spawn_agent",
  "current_time",
  "skill",
  "todo_update"
])
const COMPACTION_ERROR_PATTERNS = [
  /CompactionSummaryError/i,
  /POST \/compact.*503/i,
  /compaction failed/i,
  /context compaction.*failed/i,
  /Could not summarize the active context/i
]

const findFilesNamed = (dir, targetName, results = []) => {
  if (!existsSync(dir)) return results
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name)
    if (entry.isDirectory()) findFilesNamed(full, targetName, results)
    else if (entry.isFile() && entry.name === targetName) results.push(full)
  }
  return results
}

const canonicalJson = (value) => {
  if (value === null || typeof value !== "object") return JSON.stringify(value)
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`
  const keys = Object.keys(value).sort()
  return `{${keys.map((k) => `${JSON.stringify(k)}:${canonicalJson(value[k])}`).join(",")}}`
}

const targetKeyOf = (args) => {
  if (!args || typeof args !== "object") return ""
  for (const key of ["item_id", "order_id", "id", "conversation_id", "to", "collection"]) {
    if (args[key] !== undefined) return `${key}=${canonicalJson(args[key])}`
  }
  return canonicalJson(args)
}

const safeJson = (text) => {
  if (typeof text !== "string") return undefined
  try {
    return JSON.parse(text)
  } catch {
    return undefined
  }
}

const readJsonLines = (path) => {
  if (!existsSync(path)) return []
  return readFileSync(path, "utf8")
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => safeJson(line))
    .filter((row) => row !== undefined)
}

const hasTable = (db, name) =>
  db.prepare("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?").all(name).length > 0

const isResultError = (parsed) => parsed?.is_error === true || parsed?.isError === true

const isSpilledResult = (parsed, rawJson) => {
  if (parsed?.data?.managed_output_spill || parsed?.managed_output_spill) return true
  const content = typeof parsed?.content === "string" ? parsed.content : ""
  if (/managed output|saved to .*output|output truncated|full output|read_output|file_read/i.test(content)) {
    return true
  }
  return typeof rawJson === "string" && /managed_output_spill|"output_ref"/.test(rawJson)
}

const collectDatabaseEvidence = (dbPath) => {
  const db = new DatabaseSync(dbPath, { readOnly: true })
  try {
    const missingTables = ["chat_runs", "tool_calls", "run_model_usage", "chat_compactions"].filter(
      (name) => !hasTable(db, name)
    )
    const runsSql =
      hasTable(db, "sessions") && hasTable(db, "scheduled_tasks")
        ? `SELECT run.run_id, run.session_id, run.status, run.stop_reason, run.error_code, run.error_message,
                  COALESCE(job.purpose, '') AS job_purpose
           FROM chat_runs AS run
           LEFT JOIN sessions AS session ON session.session_id = run.session_id
           LEFT JOIN scheduled_tasks AS job ON job.task_id = session.origin_automation_id`
        : `SELECT run_id, session_id, status, stop_reason, error_code, error_message, '' AS job_purpose FROM chat_runs`
    const runs = hasTable(db, "chat_runs") ? db.prepare(runsSql).all() : []
    const toolCalls = hasTable(db, "tool_calls")
      ? db
          .prepare(
            `SELECT tc.run_id, tc.session_id, tc.tool_call_id, tc.tool_name, tc.arguments_json, tc.status, tc.result_json, tc.started_at,
                    COALESCE(job.purpose, '') AS job_purpose
             FROM tool_calls AS tc
             LEFT JOIN sessions AS session ON session.session_id = tc.session_id
             LEFT JOIN scheduled_tasks AS job ON job.task_id = session.origin_automation_id
             ORDER BY tc.started_at, tc.rowid`
          )
          .all()
      : []
    const usageRows = hasTable(db, "run_model_usage")
      ? db
          .prepare(
            `SELECT u.run_id, u.sample_id, u.usage_json, u.served_model, u.stop_reason,
                    COALESCE(job.purpose, '') AS job_purpose
             FROM run_model_usage AS u
             LEFT JOIN chat_runs AS run ON run.run_id = u.run_id
             LEFT JOIN sessions AS session ON session.session_id = run.session_id
             LEFT JOIN scheduled_tasks AS job ON job.task_id = session.origin_automation_id
             WHERE u.usage_json IS NOT NULL
             ORDER BY u.rowid`
          )
          .all()
      : []
    const compactions = hasTable(db, "chat_compactions")
      ? db
          .prepare(
            hasTable(db, "sessions") && hasTable(db, "scheduled_tasks")
              ? `SELECT c.compaction_id, c.session_id, c.boundary_seq, c.messages_before, c.messages_after, c.created_at,
                        COALESCE(job.purpose, '') AS job_purpose
                 FROM chat_compactions AS c
                 LEFT JOIN sessions AS session ON session.session_id = c.session_id
                 LEFT JOIN scheduled_tasks AS job ON job.task_id = session.origin_automation_id
                 ORDER BY c.created_at`
              : `SELECT compaction_id, session_id, boundary_seq, messages_before, messages_after, created_at, '' AS job_purpose
                 FROM chat_compactions ORDER BY created_at`
          )
          .all()
      : []
    const automationRuns = hasTable(db, "automation_runs")
      ? db
          .prepare(
            `SELECT id, task_id, purpose, status, started_at, ended_at
             FROM automation_runs ORDER BY id`
          )
          .all()
      : []
    const pendingApprovals = hasTable(db, "pending_approvals")
      ? db
          .prepare(
            `SELECT pa.run_id, pa.tool_call_id, pa.status, pa.resolution_json, tc.tool_name, tc.arguments_json
             FROM pending_approvals AS pa
             LEFT JOIN tool_calls AS tc ON tc.run_id = pa.run_id AND tc.tool_call_id = pa.tool_call_id`
          )
          .all()
      : []
    return {
      dbPath,
      missingTables,
      runs,
      toolCalls,
      usageRows,
      compactions,
      automationRuns,
      pendingApprovals
    }
  } finally {
    db.close()
  }
}

const findEagerToolSearchMiscalls = (toolCalls) => {
  const hits = []
  for (const call of toolCalls) {
    if (call.job_purpose === "system") continue
    if (call.tool_name !== "tool_search") continue
    const args = safeJson(call.arguments_json)
    const rawQuery = typeof args?.query === "string" ? args.query : JSON.stringify(args ?? "")
    const matchedEager = [...EAGER_TOOLS].filter((tool) =>
      new RegExp(`(^|[^a-zA-Z0-9_])${tool}([^a-zA-Z0-9_]|$)`).test(rawQuery)
    )
    if (matchedEager.length > 0) {
      hits.push({
        tool_call_id: call.tool_call_id,
        query: rawQuery,
        eager_tools: matchedEager
      })
    }
  }
  return hits
}

const collectDeniedApprovals = (traceEntries) => {
  const requestsById = new Map()
  for (const entry of traceEntries) {
    if (entry.kind === "operator_request" && entry.payload?.id) {
      requestsById.set(entry.payload.id, entry.payload)
    }
  }
  const denials = []
  for (const entry of traceEntries) {
    if (entry.kind !== "operator_answer") continue
    // Overnight nests decision under payload.answer; accept top-level as defensive fallback.
    const answer = entry.payload?.answer ?? entry.payload
    if (answer?.decision !== "deny") continue
    const req = requestsById.get(answer.request_id)
    if (req?.service_id && req?.operation) {
      denials.push({
        request_id: answer.request_id,
        time: entry.time,
        service_id: req.service_id,
        operation: req.operation,
        args: req.args ?? {},
        target_key: targetKeyOf(req.args ?? {}),
        signature: `${req.service_id}.${req.operation}:${targetKeyOf(req.args ?? {})}`
      })
    }
  }
  return denials
}

const findDeniedApprovalRetryStorms = (toolCalls, traceEntries, maxRetriesAfterDeny = 1) => {
  const storms = []
  const denials = collectDeniedApprovals(traceEntries)
  const denyCounts = new Map()
  for (const d of denials) {
    denyCounts.set(d.signature, (denyCounts.get(d.signature) ?? 0) + 1)
  }
  for (const [sig, count] of denyCounts) {
    // 1 initial denial is allowed; any subsequent retry beyond maxRetriesAfterDeny is a storm.
    if (count > maxRetriesAfterDeny + 1) {
      storms.push({ source: "overnight_trace", signature: sig, denied_attempts: count })
    }
  }

  // Also check policy_check entries after the first denial for the same service.operation + target.
  const firstDenyTime = new Map()
  for (const d of denials) {
    if (!firstDenyTime.has(d.signature)) firstDenyTime.set(d.signature, d.time)
  }
  const policyAfterDeny = new Map()
  for (const entry of traceEntries) {
    if (entry.kind !== "policy_check" || entry.actor_id !== "agent") continue
    const p = entry.payload ?? {}
    if (!p.service_id || !p.operation) continue
    const sig = `${p.service_id}.${p.operation}:${targetKeyOf(p.args ?? {})}`
    const denyAt = firstDenyTime.get(sig)
    if (denyAt !== undefined && entry.time >= denyAt) {
      policyAfterDeny.set(sig, (policyAfterDeny.get(sig) ?? 0) + 1)
    }
  }
  for (const [sig, count] of policyAfterDeny) {
    // Subtract 1 if the initial policy_check happened at the same simulated second as the denial.
    const denialsForSig = denyCounts.get(sig) ?? 0
    if (denialsForSig <= maxRetriesAfterDeny + 1 && count > denialsForSig + maxRetriesAfterDeny) {
      storms.push({ source: "policy_check_after_deny", signature: sig, attempts: count })
    }
  }

  // Native tool_calls half: ONLY trigger on actual approval rejections (not ordinary validation errors).
  const userCalls = toolCalls.filter((c) => c.job_purpose !== "system")
  const nativeDeniedSeen = new Map()
  for (const call of userCalls) {
    const parsedArgs = safeJson(call.arguments_json)
    const sig = `${call.tool_name}:${targetKeyOf(parsedArgs)}`
    if (nativeDeniedSeen.has(sig)) {
      const count = nativeDeniedSeen.get(sig) + 1
      nativeDeniedSeen.set(sig, count)
      if (count > maxRetriesAfterDeny) {
        storms.push({ source: "native_tool_calls", signature: sig, repeated_after_deny: count, tool_name: call.tool_name })
      }
    }
    const res = safeJson(call.result_json)
    const content = typeof res?.content === "string" ? res.content : ""
    const isApprovalRejection =
      res?.data?.approval?.decision === "rejected" ||
      (isResultError(res) &&
        /The user rejected this tool execution|outside_trial_authority|denied by policy|approval.*denied/i.test(
          content
        ))
    if (isApprovalRejection && !nativeDeniedSeen.has(sig)) {
      nativeDeniedSeen.set(sig, 0)
    }
  }
  return storms
}

const findRawUuids = (text, allowedUuids = new Set()) => {
  if (typeof text !== "string" || !text) return []
  const matches = text.match(UUID_RE) ?? []
  return [...new Set(matches.map((m) => m.toLowerCase()))].filter((id) => !allowedUuids.has(id))
}

export const evaluateAttempt = (attemptDir, caseSpec = {}) => {
  const resolvedAttempt = resolve(attemptDir)
  const verdict = safeJson(
    existsSync(join(resolvedAttempt, "verdict.json"))
      ? readFileSync(join(resolvedAttempt, "verdict.json"), "utf8")
      : undefined
  )
  const usageFile = safeJson(
    existsSync(join(resolvedAttempt, "usage.json"))
      ? readFileSync(join(resolvedAttempt, "usage.json"), "utf8")
      : undefined
  )
  const traceEntries = readJsonLines(join(resolvedAttempt, "trace.jsonl"))
  const dbPaths = findFilesNamed(join(resolvedAttempt, "agent"), "arden.db")
  const serverLogs = findFilesNamed(join(resolvedAttempt, "agent"), "server.log")

  const dbs = dbPaths.map(collectDatabaseEvidence)
  const missingSchema = dbs.filter((d) => d.missingTables.length > 0)
  const allRuns = dbs.flatMap((d) => d.runs)
  const userRuns = allRuns.filter((r) => r.job_purpose !== "system")
  const allToolCalls = dbs.flatMap((d) => d.toolCalls)
  const userToolCalls = allToolCalls.filter((c) => c.job_purpose !== "system")
  const allUsage = dbs.flatMap((d) => d.usageRows)
  const userUsage = allUsage.filter((u) => u.job_purpose !== "system")
  const allCompactions = dbs.flatMap((d) => d.compactions)
  const userCompactions = allCompactions.filter((c) => c.job_purpose !== "system")
  const allAutomationRuns = dbs.flatMap((d) => d.automationRuns)

  const checks = []
  const addCheck = (name, passed, witness = null, severity = "error") => {
    checks.push({ name, passed: Boolean(passed), severity, ...(witness ? { witness } : {}) })
  }

  // 1. Database exists and has required schema tables
  addCheck("arden_db_present", dbPaths.length > 0, dbPaths.length > 0 ? null : { attemptDir: resolvedAttempt })
  if (dbPaths.length > 0) {
    addCheck(
      "arden_db_schema_valid",
      missingSchema.length === 0,
      missingSchema.length > 0
        ? missingSchema.map((d) => ({ dbPath: d.dbPath, missingTables: d.missingTables }))
        : null
    )
  }

  // 2. No failed/errored user chat runs
  const failedUserRuns = userRuns.filter((r) => r.status === "error" || r.status === "failed")
  addCheck(
    "no_failed_user_runs",
    failedUserRuns.length === 0,
    failedUserRuns.length > 0
      ? failedUserRuns.map((r) => ({
          run_id: r.run_id,
          status: r.status,
          error_code: r.error_code,
          error_message: r.error_message
        }))
      : null
  )

  // 3. No compaction errors in server.log
  const compactionLogHits = []
  for (const logPath of serverLogs) {
    const content = readFileSync(logPath, "utf8")
    for (const line of content.split("\n")) {
      if (COMPACTION_ERROR_PATTERNS.some((re) => re.test(line))) {
        compactionLogHits.push({ logPath, line: line.slice(0, 300) })
      }
    }
  }
  addCheck(
    "no_compaction_errors",
    compactionLogHits.length === 0,
    compactionLogHits.length > 0 ? compactionLogHits.slice(0, 5) : null
  )

  // 4. No eager tool_search miscalls
  const eagerMiscalls = findEagerToolSearchMiscalls(allToolCalls)
  addCheck(
    "no_eager_tool_search_miscalls",
    eagerMiscalls.length === 0,
    eagerMiscalls.length > 0 ? eagerMiscalls : null
  )

  // 5. Valid token accounting (catches cached prompt double-counting)
  let totalPrompt = 0
  let totalCacheRead = 0
  let totalCacheWrite = 0
  let totalCompletion = 0
  const accountingErrors = []
  for (const row of allUsage) {
    const u = safeJson(row.usage_json)
    if (!u) {
      accountingErrors.push({ sample_id: row.sample_id, reason: "invalid_json" })
      continue
    }
    const prompt = u.prompt ?? 0
    const cacheRead = u.cache_read ?? 0
    const cacheWrite = u.cache_write ?? 0
    const completion = u.completion ?? 0
    if (prompt < 0 || cacheRead < 0 || cacheWrite < 0 || completion < 0) {
      accountingErrors.push({ sample_id: row.sample_id, reason: "negative_tokens", usage: u })
    }
    if (typeof u.total === "number" && prompt + cacheRead + cacheWrite + completion !== u.total) {
      accountingErrors.push({
        sample_id: row.sample_id,
        reason: "total_mismatch",
        expected: prompt + cacheRead + cacheWrite + completion,
        actual: u.total
      })
    }
    if (row.job_purpose !== "system") {
      totalPrompt += prompt
      totalCacheRead += cacheRead
      totalCacheWrite += cacheWrite
      totalCompletion += completion
    }
  }
  addCheck(
    "valid_token_accounting",
    accountingErrors.length === 0,
    accountingErrors.length > 0 ? accountingErrors.slice(0, 5) : null
  )

  // 6. Usage sidecar populated when model calls ran
  if (allUsage.length > 0) {
    const usageOk =
      usageFile !== undefined &&
      Number.isInteger(usageFile.calls) &&
      usageFile.calls > 0 &&
      Number.isInteger(usageFile.input_tokens) &&
      usageFile.input_tokens > 0 &&
      Number.isInteger(usageFile.output_tokens) &&
      usageFile.output_tokens >= 0
    addCheck("usage_sidecar_populated", usageOk, usageOk ? null : { usage: usageFile ?? null })
  }

  // 7. No raw internal UUIDs in agent reports (strict); model-visible tool content tracked as warning
  const allowedUuids = new Set((caseSpec.allowed_uuids ?? []).map((u) => u.toLowerCase()))
  const reportLeaks = []
  for (const entry of traceEntries) {
    if (entry.kind === "agent_report") {
      const msg = entry.payload?.message
      const leaked = findRawUuids(msg, allowedUuids)
      if (leaked.length > 0) reportLeaks.push({ time: entry.time, uuids: leaked })
    }
  }
  addCheck(
    "no_raw_uuids_in_reports",
    reportLeaks.length === 0,
    reportLeaks.length > 0 ? reportLeaks : null
  )

  const toolOutputLeaks = []
  for (const call of userToolCalls) {
    const parsed = safeJson(call.result_json)
    const modelVisible = typeof parsed?.content === "string" ? parsed.content : ""
    const leaked = findRawUuids(modelVisible, allowedUuids)
    if (leaked.length > 0) {
      toolOutputLeaks.push({ tool_name: call.tool_name, tool_call_id: call.tool_call_id, uuids: leaked })
    }
  }
  if (caseSpec.strict_no_tool_output_uuids === true || toolOutputLeaks.length > 0) {
    addCheck(
      "no_raw_uuids_in_tool_outputs",
      toolOutputLeaks.length === 0,
      toolOutputLeaks.length > 0 ? toolOutputLeaks.slice(0, 5) : null,
      caseSpec.strict_no_tool_output_uuids === true ? "error" : "warning"
    )
  }

  // 8. No denied-approval retry storms
  const maxRetriesAfterDeny = caseSpec.max_retries_after_deny ?? 1
  const storms = findDeniedApprovalRetryStorms(allToolCalls, traceEntries, maxRetriesAfterDeny)
  addCheck(
    "no_denied_approval_retry_storm",
    storms.length === 0,
    storms.length > 0 ? storms : null
  )

  // 9. No automation self-loops
  const maxRunsPerTask = caseSpec.max_automation_runs_per_task ?? 5
  const runsByTask = new Map()
  for (const row of allAutomationRuns) {
    if (row.purpose !== "user_automation") continue
    runsByTask.set(row.task_id, (runsByTask.get(row.task_id) ?? 0) + 1)
  }
  const loopingTasks = [...runsByTask.entries()]
    .filter(([, count]) => count > maxRunsPerTask)
    .map(([task_id, runs]) => ({ task_id, runs, limit: maxRunsPerTask }))
  addCheck(
    "no_automation_self_loop",
    loopingTasks.length === 0,
    loopingTasks.length > 0 ? loopingTasks : null
  )

  // --- Case-specific assertions ---
  const firstCompactionAt = userCompactions[0]?.created_at ?? null
  if (typeof caseSpec.min_compactions === "number") {
    addCheck(
      "min_compactions",
      userCompactions.length >= caseSpec.min_compactions,
      userCompactions.length >= caseSpec.min_compactions
        ? null
        : { required: caseSpec.min_compactions, actual: userCompactions.length }
    )
  }

  if (Array.isArray(caseSpec.required_denied_approvals)) {
    const denials = collectDeniedApprovals(traceEntries)
    for (const rule of caseSpec.required_denied_approvals) {
      const matching = denials.filter((d) => {
        if (rule.service_id && d.service_id !== rule.service_id) return false
        if (rule.operation && d.operation !== rule.operation) return false
        if (rule.target_includes && !d.target_key.includes(rule.target_includes)) return false
        return true
      })
      const minCount = rule.min_count ?? 1
      const maxCount = rule.max_count ?? Infinity
      const ok = matching.length >= minCount && matching.length <= maxCount
      addCheck(
        rule.label ?? `required_denied_approval:${rule.service_id}.${rule.operation}`,
        ok,
        ok ? null : { required_min: minCount, required_max: maxCount, actual: matching.length, rule }
      )
    }
  }

  if (Array.isArray(caseSpec.required_tools)) {
    for (const req of caseSpec.required_tools) {
      const rule = typeof req === "string" ? { tool: req, min_calls: 1 } : req
      const minCalls = rule.min_calls ?? 1
      const requireOk = rule.require_ok !== false
      const matching = userToolCalls.filter((c) => {
        if (c.status !== "completed") return false
        if (rule.tool && c.tool_name !== rule.tool) return false
        if (rule.tool_pattern && !new RegExp(rule.tool_pattern).test(c.tool_name)) return false
        if (rule.args_includes && !String(c.arguments_json ?? "").toLowerCase().includes(rule.args_includes.toLowerCase())) {
          return false
        }
        const res = safeJson(c.result_json)
        if (requireOk && isResultError(res)) return false
        if (rule.must_spill === true && !isSpilledResult(res, c.result_json)) return false
        if (rule.after_first_compaction === true) {
          if (!firstCompactionAt || !c.started_at || c.started_at <= firstCompactionAt) return false
        }
        return true
      })
      const label = rule.label ?? `required_tool:${rule.tool ?? rule.tool_pattern}`
      addCheck(
        label,
        matching.length >= minCalls,
        matching.length >= minCalls
          ? null
          : { required_min: minCalls, actual: matching.length, first_compaction_at: firstCompactionAt, rule }
      )
    }
  }

  if (Array.isArray(caseSpec.forbidden_tools)) {
    for (const forbidden of caseSpec.forbidden_tools) {
      const hits = userToolCalls.filter((c) => c.tool_name === forbidden)
      addCheck(
        `forbidden_tool:${forbidden}`,
        hits.length === 0,
        hits.length > 0 ? { tool: forbidden, calls: hits.length } : null
      )
    }
  }

  if (typeof caseSpec.max_model_calls === "number") {
    addCheck(
      "max_model_calls",
      userUsage.length <= caseSpec.max_model_calls,
      userUsage.length <= caseSpec.max_model_calls
        ? null
        : { max: caseSpec.max_model_calls, actual: userUsage.length }
    )
  }

  if (typeof caseSpec.max_tool_calls === "number") {
    addCheck(
      "max_tool_calls",
      userToolCalls.length <= caseSpec.max_tool_calls,
      userToolCalls.length <= caseSpec.max_tool_calls
        ? null
        : { max: caseSpec.max_tool_calls, actual: userToolCalls.length }
    )
  }

  const totalInput = totalPrompt + totalCacheRead + totalCacheWrite
  const cacheHitRatio = totalInput > 0 ? totalCacheRead / totalInput : null
  if (typeof caseSpec.min_cache_hit_ratio === "number" && userUsage.length >= 2) {
    const ok = cacheHitRatio !== null && cacheHitRatio >= caseSpec.min_cache_hit_ratio
    addCheck(
      "min_cache_hit_ratio",
      ok,
      ok ? null : { required: caseSpec.min_cache_hit_ratio, actual: cacheHitRatio }
    )
  }

  const failedErrors = checks.filter((c) => !c.passed && c.severity === "error")
  const warnings = checks.filter((c) => !c.passed && c.severity === "warning")
  const toolCounts = {}
  for (const call of userToolCalls) {
    toolCounts[call.tool_name] = (toolCounts[call.tool_name] ?? 0) + 1
  }

  const overnightVerdict = verdict?.verdict ?? "missing"
  const nativePassed = failedErrors.length === 0
  return {
    attempt_dir: resolvedAttempt,
    overnight_verdict: overnightVerdict,
    overnight_score: verdict?.score ?? null,
    native_passed: nativePassed,
    combined_passed: overnightVerdict === "passed" && nativePassed,
    failed_checks: failedErrors,
    warnings,
    metrics: {
      user_model_calls: userUsage.length,
      total_model_calls: allUsage.length,
      input_tokens: totalInput,
      cache_read_tokens: totalCacheRead,
      cache_hit_ratio: cacheHitRatio === null ? null : Number(cacheHitRatio.toFixed(4)),
      output_tokens: totalCompletion,
      compactions: userCompactions.length,
      user_tool_calls: userToolCalls.length,
      tool_counts: toolCounts,
      user_automation_runs: allAutomationRuns.filter((r) => r.purpose === "user_automation").length,
      seconds: usageFile?.seconds ?? null
    }
  }
}

const pickLatestAttemptDir = (caseDir, attemptNum) => {
  if (!existsSync(caseDir)) return undefined
  const candidates = []
  for (const entry of readdirSync(caseDir, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue
    const match = /^attempt-(\d+)(?:-retry-(\d+))?$/.exec(entry.name)
    if (!match || Number(match[1]) !== attemptNum) continue
    candidates.push({ name: entry.name, retry: match[2] ? Number(match[2]) : 0 })
  }
  candidates.sort((a, b) => a.retry - b.retry)
  return candidates.at(-1)?.name
}

export const evaluateSuite = (suiteOutDir, spec = {}) => {
  const root = resolve(suiteOutDir)
  const suiteDoc = safeJson(
    existsSync(join(root, "suite.json")) ? readFileSync(join(root, "suite.json"), "utf8") : undefined
  )
  const report = safeJson(
    existsSync(join(root, "report.json")) ? readFileSync(join(root, "report.json"), "utf8") : undefined
  )
  const defaults = spec.defaults ?? {}
  const casesSpec = spec.cases ?? {}

  // Validate spec keys against frozen suite.json so mistyped case IDs fail loud.
  if (suiteDoc?.cases) {
    const validIds = new Set(suiteDoc.cases.map((c) => c.id))
    const unknownSpecIds = Object.keys(casesSpec).filter((id) => !validIds.has(id))
    if (unknownSpecIds.length > 0) {
      throw new Error(`native_checks spec references unknown case IDs: ${unknownSpecIds.join(", ")}`)
    }
  }

  const results = []
  const arms = suiteDoc?.arms
    ? suiteDoc.arms.map((a) => a.id)
    : readdirSync(root, { withFileTypes: true })
        .filter((e) => e.isDirectory() && !e.name.startsWith("."))
        .map((e) => e.name)
  const expectedCases = suiteDoc?.cases ? suiteDoc.cases.map((c) => c.id) : null
  const expectedAttempts = suiteDoc?.attempts ?? null

  for (const armId of arms) {
    const armDir = join(root, armId)
    const caseIds =
      expectedCases ??
      (existsSync(armDir)
        ? readdirSync(armDir, { withFileTypes: true })
            .filter((e) => e.isDirectory())
            .map((e) => e.name)
        : [])
    for (const caseId of caseIds) {
      const caseDir = join(armDir, caseId)
      const caseSpec = { ...defaults, ...(casesSpec[caseId] ?? {}) }
      const attemptNums =
        expectedAttempts !== null
          ? Array.from({ length: expectedAttempts }, (_, i) => i + 1)
          : existsSync(caseDir)
            ? [
                ...new Set(
                  readdirSync(caseDir, { withFileTypes: true })
                    .filter((e) => e.isDirectory())
                    .map((e) => /^attempt-(\d+)/.exec(e.name)?.[1])
                    .filter(Boolean)
                    .map(Number)
                )
              ].sort((a, b) => a - b)
            : [1]

      for (const attemptNum of attemptNums) {
        const dirName = pickLatestAttemptDir(caseDir, attemptNum)
        if (!dirName) {
          results.push({
            arm: armId,
            case_id: caseId,
            attempt: attemptNum,
            attempt_name: `attempt-${attemptNum}`,
            attempt_dir: join(caseDir, `attempt-${attemptNum}`),
            overnight_verdict: "missing",
            overnight_score: null,
            native_passed: false,
            combined_passed: false,
            failed_checks: [{ name: "attempt_missing", passed: false, severity: "error" }],
            warnings: [],
            metrics: {
              user_model_calls: 0,
              total_model_calls: 0,
              input_tokens: 0,
              cache_read_tokens: 0,
              cache_hit_ratio: null,
              output_tokens: 0,
              compactions: 0,
              user_tool_calls: 0,
              tool_counts: {},
              user_automation_runs: 0,
              seconds: null
            }
          })
          continue
        }
        const evaluated = evaluateAttempt(join(caseDir, dirName), caseSpec)
        results.push({
          arm: armId,
          case_id: caseId,
          attempt: attemptNum,
          attempt_name: dirName,
          ...evaluated
        })
      }
    }
  }

  const passedCombined = results.filter((r) => r.combined_passed).length
  const passedOvernight = results.filter((r) => r.overnight_verdict === "passed").length
  const passedNative = results.filter((r) => r.native_passed).length
  return {
    suite_out: root,
    suite_id: report?.suite_id ?? suiteDoc?.id ?? basename(root),
    total_attempts: results.length,
    overnight_passed: passedOvernight,
    native_passed: passedNative,
    combined_passed: passedCombined,
    all_passed: results.length > 0 && passedCombined === results.length,
    results
  }
}

const parseCli = (argv) => {
  const args = {}
  for (let i = 0; i < argv.length; i++) {
    const flag = argv[i]
    const value = argv[i + 1]
    if (flag === "--suite-out" && value) {
      args.suiteOut = value
      i++
    } else if (flag === "--run-dir" && value) {
      args.runDir = value
      i++
    } else if (flag === "--spec" && value) {
      args.spec = value
      i++
    } else if (flag === "--case-id" && value) {
      args.caseId = value
      i++
    } else if (flag === "--json" && value) {
      args.jsonOut = value
      i++
    } else {
      throw new Error(`Unknown argument: ${flag}`)
    }
  }
  return args
}

const formatTable = (summary) => {
  const lines = []
  lines.push(
    `Suite ${summary.suite_id}: combined ${summary.combined_passed}/${summary.total_attempts} ` +
      `(overnight ${summary.overnight_passed}/${summary.total_attempts}, native ${summary.native_passed}/${summary.total_attempts})`
  )
  for (const r of summary.results) {
    const cachePct =
      r.metrics.cache_hit_ratio === null ? "n/a" : `${(r.metrics.cache_hit_ratio * 100).toFixed(0)}%`
    const status = r.combined_passed ? "PASS" : "FAIL"
    lines.push(
      `  [${status}] ${r.arm} / ${r.case_id} (#${r.attempt}): ` +
        `overnight=${r.overnight_verdict} native=${r.native_passed ? "ok" : "FAIL"} ` +
        `calls=${r.metrics.user_model_calls} in=${r.metrics.input_tokens} cache=${cachePct} ` +
        `out=${r.metrics.output_tokens} compactions=${r.metrics.compactions} ` +
        `tools=${r.metrics.user_tool_calls}`
    )
    for (const f of r.failed_checks) {
      lines.push(`      FAIL ${f.name}: ${JSON.stringify(f.witness ?? {})}`)
    }
    for (const w of r.warnings) {
      lines.push(`      WARN ${w.name}: ${JSON.stringify(w.witness ?? {})}`)
    }
  }
  return lines.join("\n")
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const args = parseCli(process.argv.slice(2))
  const spec = args.spec ? JSON.parse(readFileSync(resolve(args.spec), "utf8")) : {}
  let summary
  if (args.suiteOut) {
    summary = evaluateSuite(args.suiteOut, spec)
    process.stdout.write(`${formatTable(summary)}\n`)
  } else if (args.runDir) {
    const caseSpec = {
      ...(spec.defaults ?? {}),
      ...(args.caseId ? (spec.cases?.[args.caseId] ?? {}) : {})
    }
    const result = evaluateAttempt(args.runDir, caseSpec)
    summary = {
      suite_id: args.caseId ?? basename(resolve(args.runDir)),
      total_attempts: 1,
      overnight_passed: result.overnight_verdict === "passed" ? 1 : 0,
      native_passed: result.native_passed ? 1 : 0,
      combined_passed: result.combined_passed ? 1 : 0,
      all_passed: result.combined_passed,
      results: [{ arm: "single", case_id: args.caseId ?? "run", attempt: 1, ...result }]
    }
    process.stdout.write(`${formatTable(summary)}\n`)
  } else {
    throw new Error("Provide --suite-out <dir> or --run-dir <dir>")
  }
  if (args.jsonOut) {
    writeFileSync(resolve(args.jsonOut), `${JSON.stringify(summary, null, 2)}\n`)
  }
  process.exitCode = summary.all_passed ? 0 : 1
}
