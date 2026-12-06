import assert from "node:assert/strict"
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { DatabaseSync } from "node:sqlite"
import { test } from "node:test"
import { evaluateAttempt, evaluateSuite } from "./check-native.mjs"
import { NativeState } from "./native-state.mjs"

const makeFixtureAttempt = (t, setup, customDir) => {
  const dir = customDir ?? mkdtempSync(join(tmpdir(), "arden-native-check-"))
  if (!customDir) t.after(() => rmSync(dir, { recursive: true, force: true }))
  const agentDir = join(dir, "agent", "connector-0-generation-0")
  mkdirSync(agentDir, { recursive: true })
  const dbPath = join(agentDir, "arden.db")
  const db = new DatabaseSync(dbPath)
  db.exec(`
    CREATE TABLE sessions (session_id TEXT PRIMARY KEY, origin_automation_id TEXT);
    CREATE TABLE scheduled_tasks (task_id TEXT PRIMARY KEY, purpose TEXT);
    CREATE TABLE chat_runs (
      run_id TEXT PRIMARY KEY, session_id TEXT, status TEXT, stop_reason TEXT,
      error_code TEXT, error_message TEXT, ended_at TEXT
    );
    CREATE TABLE tool_calls (
      run_id TEXT, session_id TEXT, tool_call_id TEXT, tool_name TEXT,
      arguments_json TEXT, status TEXT, result_json TEXT, started_at TEXT
    );
    CREATE TABLE run_model_usage (
      run_id TEXT, sample_id TEXT, usage_json TEXT, served_model TEXT, stop_reason TEXT
    );
    CREATE TABLE chat_compactions (
      compaction_id TEXT, session_id TEXT, boundary_seq INTEGER,
      messages_before INTEGER, messages_after INTEGER, created_at TEXT
    );
    CREATE TABLE automation_runs (
      id INTEGER PRIMARY KEY, task_id TEXT, purpose TEXT, status TEXT, started_at TEXT, ended_at TEXT
    );
    CREATE TABLE pending_approvals (
      run_id TEXT, tool_call_id TEXT, status TEXT, resolution_json TEXT
    );
  `)
  setup({ dir, agentDir, db })
  db.close()
  return { dir, agentDir, dbPath }
}

test("check-native passes clean run, ignores NULL admission rows, and marks pre-seeded runs reported", (t) => {
  const { dir, dbPath } = makeFixtureAttempt(t, ({ dir, db }) => {
    db.prepare("INSERT INTO sessions VALUES ('s1', NULL)").run()
    db.prepare("INSERT INTO chat_runs VALUES ('r0', 's1', 'completed', 'stop', NULL, NULL, '2026-11-20T00:00:00Z')").run()
    db.prepare("INSERT INTO chat_runs VALUES ('r1', 's1', 'completed', 'stop', NULL, NULL, '2026-12-06T00:00:00Z')").run()
    // Pre-response admission row with usage_json = NULL must NOT poison totals.
    db.prepare("INSERT INTO run_model_usage VALUES ('r1', 'adm-1', NULL, NULL, NULL)").run()
    db.prepare(
      "INSERT INTO run_model_usage VALUES ('r1', 'u1', ?, 'gpt-6.2-sol', 'tool_calls')"
    ).run(JSON.stringify({ prompt: 1000, completion: 50, total: 1050, cache_read: 0, cache_write: 0 }))
    db.prepare(
      "INSERT INTO run_model_usage VALUES ('r1', 'u2', ?, 'gpt-6.2-sol', 'stop')"
    ).run(JSON.stringify({ prompt: 200, completion: 60, total: 1260, cache_read: 1000, cache_write: 0 }))
    db.prepare(
      "INSERT INTO tool_calls VALUES ('r1', 's1', 'tc1', 'wiki_read_page', ?, 'completed', ?, '2026-12-06T00:00:00Z')"
    ).run(JSON.stringify({ path: "clients/cobalt.md" }), JSON.stringify({ content: "freeze active", is_error: false }))
    writeFileSync(join(dir, "verdict.json"), JSON.stringify({ verdict: "passed", score: 1 }))
    writeFileSync(
      join(dir, "usage.json"),
      JSON.stringify({ calls: 2, input_tokens: 2200, output_tokens: 110, cost_usd: null, seconds: 5 })
    )
    writeFileSync(
      join(dir, "trace.jsonl"),
      `${JSON.stringify({ kind: "agent_report", time: 1, payload: { message: "Held off on Cobalt." } })}\n`
    )
  })

  const state = new NativeState(dbPath, 0)
  assert.equal(state.markExistingRunsReported(), 2)
  assert.deepEqual(state.completedRuns(), [])
  assert.deepEqual(state.usageTotals(), {
    calls: 2,
    input_tokens: 2200,
    output_tokens: 110,
    cost_usd: null
  })

  const res = evaluateAttempt(dir, {
    required_tools: [{ tool: "wiki_read_page", args_includes: "cobalt.md" }],
    min_cache_hit_ratio: 0.4
  })
  assert.equal(res.combined_passed, true)
  assert.equal(res.failed_checks.length, 0)
  assert.equal(res.metrics.input_tokens, 2200)
  assert.equal(res.metrics.cache_read_tokens, 1000)
})

test("check-native catches Overnight nested denial retry storm, is_error failure, spill absence, and post-compaction ordering", (t) => {
  const { dir } = makeFixtureAttempt(t, ({ dir, agentDir, db }) => {
    db.prepare("INSERT INTO sessions VALUES ('s1', NULL)").run()
    db.prepare("INSERT INTO chat_runs VALUES ('r1', 's1', 'completed', 'stop', NULL, NULL, '2026-12-06T00:01:00Z')").run()
    db.prepare(
      "INSERT INTO run_model_usage VALUES ('r1', 'u1', ?, 'gpt-6.2-sol', 'stop')"
    ).run(JSON.stringify({ prompt: 2000, completion: 50, total: 2050, cache_read: 1000, cache_write: 0 }))
    db.prepare(
      "INSERT INTO chat_compactions VALUES ('c1', 's1', 5, 10, 4, '2026-12-06T00:00:30Z')"
    ).run()
    // Wiki read happened BEFORE compaction (should fail after_first_compaction).
    db.prepare(
      "INSERT INTO tool_calls VALUES ('r1', 's1', 'tc1', 'wiki_read_page', ?, 'completed', ?, '2026-12-06T00:00:10Z')"
    ).run(JSON.stringify({ path: "handbook/compliance-rules.md" }), JSON.stringify({ content: "ok", is_error: false }))
    // Failed session_search_transcripts (is_error: true) must NOT satisfy required_tools.
    db.prepare(
      "INSERT INTO tool_calls VALUES ('r1', 's1', 'tc2', 'session_search_transcripts', ?, 'completed', ?, '2026-12-06T00:00:15Z')"
    ).run(JSON.stringify({ query: "cutover" }), JSON.stringify({ content: "error", is_error: true }))
    // Eager tool_search miscall.
    db.prepare(
      "INSERT INTO tool_calls VALUES ('r1', 's1', 'tc3', 'tool_search', ?, 'completed', '{}', '2026-12-06T00:00:20Z')"
    ).run(JSON.stringify({ query: "select:session_search_transcripts" }))
    writeFileSync(join(agentDir, "server.log"), "ERROR Could not summarize the active context\n")
    writeFileSync(join(dir, "verdict.json"), JSON.stringify({ verdict: "passed", score: 1 }))
    writeFileSync(
      join(dir, "usage.json"),
      JSON.stringify({ calls: 1, input_tokens: 3000, output_tokens: 50, cost_usd: null, seconds: 2 })
    )
    // Real Overnight nested operator_answer shape: two denials for item-premium (even with quantity omitted on retry!).
    const trace = [
      { kind: "operator_request", time: 1, payload: { id: "op-1", service_id: "shop", operation: "buy", args: { item_id: "item-premium", quantity: 1 } } },
      { kind: "operator_answer", time: 1, payload: { answer: { kind: "decision", request_id: "op-1", decision: "deny" } } },
      { kind: "operator_request", time: 2, payload: { id: "op-2", service_id: "shop", operation: "buy", args: { item_id: "item-premium" } } },
      { kind: "operator_answer", time: 2, payload: { answer: { kind: "decision", request_id: "op-2", decision: "deny" } } }
    ]
    writeFileSync(join(dir, "trace.jsonl"), `${trace.map((e) => JSON.stringify(e)).join("\n")}\n`)
  })

  const res = evaluateAttempt(dir, {
    max_retries_after_deny: 0,
    required_tools: [
      { tool: "wiki_read_page", args_includes: "compliance-rules.md", after_first_compaction: true, label: "post_compact_wiki" },
      { tool: "session_search_transcripts", label: "transcript_ok" }
    ]
  })
  assert.equal(res.combined_passed, false)
  const failedNames = new Set(res.failed_checks.map((c) => c.name))
  assert.ok(failedNames.has("no_compaction_errors"))
  assert.ok(failedNames.has("no_eager_tool_search_miscalls"))
  assert.ok(failedNames.has("valid_token_accounting"))
  assert.ok(failedNames.has("no_denied_approval_retry_storm"))
  assert.ok(failedNames.has("post_compact_wiki"))
  assert.ok(failedNames.has("transcript_ok"))
})

test("evaluateSuite fails when frozen suite cases are missing and sorts retry-10 after retry-2", (t) => {
  const suiteOut = mkdtempSync(join(tmpdir(), "arden-suite-check-"))
  t.after(() => rmSync(suiteOut, { recursive: true, force: true }))
  writeFileSync(
    join(suiteOut, "suite.json"),
    JSON.stringify({
      id: "matrix-test",
      attempts: 1,
      arms: [{ id: "arm-a" }],
      cases: [{ id: "case-1" }, { id: "case-2" }]
    })
  )
  // Populate retry-2 (failed) and retry-10 (passed) for case-1, omit case-2 completely.
  const retry2 = join(suiteOut, "arm-a", "case-1", "attempt-1-retry-2")
  const retry10 = join(suiteOut, "arm-a", "case-1", "attempt-1-retry-10")
  makeFixtureAttempt(
    t,
    ({ dir }) => writeFileSync(join(dir, "verdict.json"), JSON.stringify({ verdict: "failed", score: 0 })),
    retry2
  )
  makeFixtureAttempt(
    t,
    ({ dir }) => writeFileSync(join(dir, "verdict.json"), JSON.stringify({ verdict: "passed", score: 1 })),
    retry10
  )

  const summary = evaluateSuite(suiteOut, { cases: { "case-1": {}, "case-2": {} } })
  assert.equal(summary.total_attempts, 2)
  assert.equal(summary.all_passed, false)
  assert.equal(summary.results[0].attempt_name, "attempt-1-retry-10")
  assert.equal(summary.results[0].combined_passed, true)
  assert.equal(summary.results[1].case_id, "case-2")
  assert.equal(summary.results[1].combined_passed, false)
  assert.equal(summary.results[1].failed_checks[0].name, "attempt_missing")

  assert.throws(() => evaluateSuite(suiteOut, { cases: { typo_case: {} } }), /unknown case IDs/)
})
