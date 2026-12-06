import { randomUUID } from "node:crypto"

export class OperatorMessages {
  constructor(arden, sessionId, epochMs, evidence, worldTools = []) {
    this.arden = arden
    this.sessionId = sessionId
    this.epochMs = epochMs
    this.evidence = evidence
    this.worldTools = worldTools
    this.prompted = false
    this.delivered = new Set()
    this.pendingRuns = new Set()
    this.reportedQuestions = new Set()
  }

  async newQuestionReports(time) {
    const reports = []
    const unwrapText = (value) => {
      if (typeof value === "string") return value
      if (value && typeof value === "object" && value.kind === "given" && typeof value.text === "string")
        return value.text
      return undefined
    }
    for (const question of await this.actionableQuestions()) {
      if (this.reportedQuestions.has(question.question_id)) continue
      this.reportedQuestions.add(question.question_id)
      const content = question.content ?? {}
      const choices = (content.choices ?? []).map((choice) => {
        const choiceDetail = unwrapText(choice.detail)
        return choiceDetail ? `${choice.label} (${choiceDetail})` : choice.label
      })
      const detail = unwrapText(content.detail)
      const message = [
        content.prompt,
        detail,
        choices.length ? `Choices: ${choices.join("; ")}` : undefined
      ].filter((part) => typeof part === "string" && part.trim()).join("\n\n")
      if (!message) continue
      this.evidence.write("native_question_reported", {
        question_id: question.question_id,
        asking_run_id: question.run_id,
        time
      })
      reports.push(message)
    }
    return reports
  }

  async actionableQuestions() {
    const questions = []
    let cursor
    do {
      const query = new URLSearchParams({
        state: "actionable",
        filter: "all",
        page: cursor === undefined ? "first" : "after"
      })
      if (cursor !== undefined) query.set("cursor", cursor)
      const page = await this.arden.request("GET", `/chat/questions?${query}`)
      questions.push(...page.questions)
      cursor = page.next_cursor ?? undefined
    } while (cursor !== undefined)
    return questions
  }

  messageText(notifications, time, observation) {
    const worldServices = observation.world?.services
    const hasDomainServices =
      worldServices && Object.keys(worldServices).some((key) => key !== "system")
    const hasWorldResults =
      observation.world?.results && Object.keys(observation.world.results).length > 0
    const hasDomainOps =
      observation.operations &&
      Object.keys(observation.operations).some((key) => key !== "system")
    const hasDomainTools = this.worldTools.some((name) => !name.startsWith("mcp__system__"))
    const naturalChat =
      !hasDomainTools &&
      !hasDomainServices &&
      !hasWorldResults &&
      !hasDomainOps &&
      notifications.length > 0 &&
      notifications.every((item) => item.kind === "operator_message" && typeof item.summary === "string")
    if (naturalChat) return notifications.map((item) => item.summary).join("\n\n")
    const context = { ...observation, notifications }
    delete context.messages
    // Prior MCP tool outputs were already delivered directly as tool results; re-embedding
    // unbounded cumulative world.results/receipts bloats later turns past chat message limits.
    if (context.world && typeof context.world === "object" && "results" in context.world) {
      const { results: _priorResults, ...worldWithoutResults } = context.world
      context.world = worldWithoutResults
    }
    if (Array.isArray(context.receipts) && JSON.stringify(context.receipts).length > 8192) {
      context.receipts = context.receipts.map(({ value: _v, ...rest }) => rest)
    }
    const preamble = this.prompted
      ? ""
      : `Connected service tools available for mail, calendar, chat, shop and records: ${this.worldTools.join(", ") || "none"}. Use these connected tools instead of real personal accounts for service actions; your Memory (wiki and prior chat transcripts), local workspace, Code Mode, native Automations and native ask_user work normally alongside them. World MCP bindings are already configured and inherited by native Automations. Use those existing bindings; do not add redundant world MCP grants when creating an Automation. Check native tool results for errors and verify creation before claiming it succeeded. Current simulated time: ${new Date(this.epochMs + time * 1000).toISOString()}.\n\n`
    const ownerMessages = notifications
      .filter((item) => item.kind === "operator_message" && typeof item.summary === "string")
      .map((item) => item.summary)
    const nonOwnerNotifications = notifications.filter((item) => item.kind !== "operator_message")
    if (ownerMessages.length > 0 && nonOwnerNotifications.length === 0) {
      const worldContext = { ...context, notifications: [] }
      return `${ownerMessages.join("\n\n")}\n\n${preamble}Simulated time: ${new Date(this.epochMs + time * 1000).toISOString()}.\nFiltered world state:\n${JSON.stringify(worldContext)}`
    }
    return `${preamble}New notifications in the filtered world observation:\n${JSON.stringify(context)}`
  }

  async answerQuestion(question, notification, time) {
    const answered = await this.arden.request(
      "POST",
      `/chat/questions/${encodeURIComponent(question.question_id)}/answer`,
      {
        client_id: randomUUID(),
        answer: { kind: "text", text: notification.summary }
      }
    )
    if (answered.continuation?.run_id) this.pendingRuns.add(answered.continuation.run_id)
    this.evidence.write("native_question_answer", {
      question_id: question.question_id,
      asking_run_id: question.run_id,
      asking_session_id: question.session_id,
      destination_session_id: question.destination_session_id,
      continuation: answered.continuation,
      notification_id: notification.id,
      text: notification.summary,
      time
    })
  }

  async submitPrompt(notifications, observation) {
    const submitted = await this.arden.client.submit({
      sessionId: this.sessionId,
      clientId: globalThis.crypto.randomUUID(),
      message: this.messageText(notifications, observation.time, observation),
      images: [],
      replyTo: [],
      approvalReply: { kind: "none" },
      approvalMode: { kind: "mode", mode: "allow" },
      sentFrom: { kind: "typed" },
      capture: { kind: "none" },
      outputSchema: { kind: "free" }
    })
    this.prompted = true
    this.pendingRuns.add(submitted.runId)
    this.evidence.write("native_notifications", {
      run_id: submitted.runId,
      session_id: this.sessionId,
      time: observation.time,
      notification_ids: notifications.map(item => item.id)
    })
  }

  async submit(observation) {
    const delivered = []
    let pending = []
    const admit = notifications => {
      for (const { id } of notifications) {
        this.delivered.add(id)
        delivered.push(id)
      }
    }
    for (const notification of observation.notifications ?? []) {
      if (this.delivered.has(notification.id)) continue
      if (notification.kind !== "operator_message") {
        pending.push(notification)
        continue
      }
      const questions = this.prompted ? await this.actionableQuestions() : []
      if (questions.length > 1)
        throw new Error(
          `Operator message has ${questions.length} actionable Arden questions; explicit routing is required`
        )
      if (questions.length === 1) {
        await this.answerQuestion(questions[0], notification, observation.time)
        admit([notification])
        continue
      }
      pending.push(notification)
      await this.submitPrompt(pending, observation)
      admit(pending)
      pending = []
    }
    if (pending.length && (!this.prompted || !(await this.actionableQuestions()).length)) {
      await this.submitPrompt(pending, observation)
      admit(pending)
    }
    return delivered
  }
}
