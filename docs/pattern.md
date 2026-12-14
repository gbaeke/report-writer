# Pattern: the durable background agent

An AI agent does a long piece of work in the background for a user: writing a report, researching a question,
processing a batch of documents, preparing a proposal. The user starts it and leaves. The work must survive crashes and
deploys, may pause for days to ask the user something, and must stay visible: anyone with access can open it at any
time and see what the agent is doing, has done, and why it stopped. The UI is never attached to the running
execution.

This document describes the pattern in general terms: requirements, the architecture, the decisions behind it (with
why and what they cost), do's and don'ts, and the failure modes to check. The report writer in this repository is a
working reference implementation; the last section maps the pattern onto it, including where it still falls short.
"How others do it" compares the pattern with durable execution engines and agent platforms (as of December 2026).

## When to use it

Use it when **all** of these hold:

- A run takes longer than a request should (minutes to hours of model and tool calls), or waits for a person.
- Losing a run halfway is expensive: in money (model calls), in time, or in trust.
- Users need to follow progress, come back later, or answer questions, from any browser or device.
- More than one worker process runs the agents, and any of them can die at any moment.

Don't use it for a chat that answers in seconds (stream the reply in the request), or for a one-shot batch job that
can simply be run again from the start. For runs of a few minutes without questions, a cheaper alternative is
*session-level* resume: persist the conversation, and after a crash re-prompt the agent to continue from it (how most
background coding agents work). You lose the step-level guarantees (R2), not the work already saved.

## Requirements

| # | Requirement |
|---|---|
| R1 | **A run outlives the request, the browser and the user's session.** Closing the tab changes nothing. |
| R2 | **A crash costs one step, not the run.** If a worker dies mid-run, another worker continues with the step that was cut off. Finished steps are not redone. |
| R3 | **Waiting is free and durable.** A run that waits for a person holds no worker, survives restarts and deploys, and resumes on any worker when the answer arrives, after minutes or days. |
| R4 | **Progress is visible without being attached to the run.** The UI reads what the agent recorded: its plan, a timeline of steps (and which worker took each one), partial outputs, questions, errors. It never streams from a worker. |
| R5 | **Every run ends.** It can't hang, loop, retry or wait for an answer forever, or spend without limit. When it stops, it says why, in words a user understands. |
| R6 | **Cancel works**, including for a run that is queued, waiting or in the middle of a step. |
| R7 | **Capacity is bounded and fair.** A burst of starts doesn't become a burst of model calls; one user can't take all the capacity. |
| R8 | **Access is enforced in the API**, per run owner. The UI only hides buttons. |
| R9 | **Finished work can be continued** (revised, extended) in the same conversation, so the agent keeps its context. |
| R10 | **"Completed" means complete.** When the agent stops, the app checks what it left undone. |

## Architecture

```
 browser ──► API ──── start / answer / cancel ─────────────►  work distribution
   ▲          │  ◄─── status (background sweep, not per user) ──  (durable scheduler,
   │ polls    │                                                   or a queue in the DB)
   │          ▼                                                        │ hands out steps
   └──── app database ◄── progress events, outputs ── workers ◄────────┘
          │  (the projection the UI reads)            (the agent; stateless)
          │                                               │
          └── agent state: checkpoints, files ◄───────────┘
              (the conversation, the plan, working files)
```

There are three kinds of state. Each has exactly one owner:

| State | Owner | Lives in | Needed for |
|---|---|---|---|
| **Agent state**: conversation, plan, working files | the agent framework's checkpointer and store | your database | resuming a run, and continuing it later (R2, R3, R9) |
| **Work state**: which step is next, which worker has it, retries, waiting | the work distribution | the scheduler (or a jobs table) | only while a run is in flight |
| **The app's view**: status, timeline, outputs, problems, owner | the app | your database | the UI and the API (R4, R8, R10) |

The workers are stateless: everything a worker knows comes from these three places, so any worker can take any step.

## Architecture decisions

The examples follow one imaginary application: a **proposal writer**. A sales rep uploads a customer's tender
document (the RFP); the agent reads it, researches, asks the rep questions, writes the proposal in sections, and
mails a draft to the customer once the rep approves.

### AD-1: The agent's state lives in your database, never in the scheduler's messages

- **Decision.** Give the agent framework a database checkpointer (e.g. LangGraph's `PostgresSaver`). The scheduler
  passes only ids and small control data.
- **Why.** Agent state grows with every step. Carried in scheduler messages it hits message-size limits, slows every
  step, and some integrations lose part of it when a run moves to another worker. In your database it is queryable,
  backed up, and outlives the scheduler.
- **Consequences.** The scheduler becomes replaceable and its history disposable (AD-13). You own the checkpoint
  tables: their growth, their cleanup, their migrations when the framework upgrades.
- **The cost, honestly.** Every step writes a checkpoint, and the projection (AD-7) writes again: measure writes and
  bytes per run before you size the database. Long threads grow; add a retention job for finished runs. Checkpoints
  hold the whole conversation, so encrypt them if it is sensitive (LangGraph's `EncryptedSerializer`). Keep secrets
  out of tool arguments and results: those are recorded in the scheduler's history too.
- **Others.** Most engines keep the conversation in their own history instead (Temporal's LangGraph plugin, Inngest,
  Vercel Workflow, Cloudflare, Microsoft Agent Framework) and publish hard caps with "prune your history" advice:
  that suits short runs, not conversations that are revised weeks later. DBOS's LangGraph example, LangSmith's Agent
  Server and Google ADK's long-running sessions keep it in a database, like this pattern.
- **Example.** By step 30 of a proposal run the conversation is 300 KB, with excerpts of the RFP. Carried in
  scheduler messages, every step would ship it back and forth, and a big tender would hit the 4 MB gRPC limit. With a
  checkpointer, the scheduler's message for step 31 is little more than `{"thread_id": "7f3a…"}`; the worker loads the
  conversation from the checkpoint table. Three weeks later the rep asks for a revision: the scheduler forgot the run
  long ago, and the conversation is still there.

### AD-2: Use a durable scheduler for the work, or a queue in your database, deliberately

- **Options.**
  - A managed durable execution service (Azure Durable Task Scheduler, Temporal, …). Leases, crash detection,
    retries, durable timers and waits, a dashboard, and scale come proven and managed.
  - A queue in your own database: a jobs row per run with a lease (`FOR UPDATE SKIP LOCKED`, a lease deadline, a
    heartbeat), plus the framework's own resume-from-checkpoint. One fewer service; one source of truth for status.
- **Decide by.** Operations (do you want to run and trust your own leasing?), scale, the need for a dashboard, and the
  maturity of the integration between your agent framework and the scheduler. The integration is often the weak part,
  more than the scheduler itself.
- **Consequences.** With a scheduler, status lives in two places and must be reconciled (AD-7). With your own queue,
  you must get fencing right: a worker that stalls past its lease and wakes up after another one took over must not
  keep writing (a lease token checked before every step and write).
- **Either way.** Because of AD-1, you can switch later without losing runs.
- **Example of fencing, with your own queue.** A worker claims a job and gets lease token 7. It stalls in a
  90-second pause; its lease expires, and a second worker claims the job with token 8. When the first worker wakes up,
  its next write (`UPDATE … WHERE run_id = :id AND token = 7`) changes no row, and it drops the job instead of
  writing a second, conflicting section.

### AD-3: Every model call and every tool call is its own durable step

- **Decision.** The unit of recovery is one model call or one tool call (in LangGraph terms, a node; parallel tool
  calls separately), not "the run" or "the agent loop".
- **Why.** A crash then costs one call (R2). The timeline can show each step and the worker that did it.
- **Consequences.** More scheduler traffic and checkpoint writes. Keep step inputs and outputs small (AD-11).
- **Verify it; don't assume it.** Integrations differ in what they make a step: some isolate tool calls but not plain
  graph nodes, and a framework's checkpoint unit may be a whole super-step. Run one agent and check the scheduler's
  history: each model call and each tool call must be its own activity. Know the checkpointer's durability mode
  (LangGraph's default `async` may lose the last checkpoint in a crash; `sync` writes before the next step) or what
  the integration does instead.
- **Example.** Step 12 is a model call that asks for two tools: `search("competitor pricing")` (step 13) and
  `read_file("/sources/rfp.md", offset=200)` (step 14); step 15 is the next model call. The worker running step 14
  dies. Another worker reruns step 14 only: the model's answer from step 12 and the search result from step 13 are
  kept. Had the whole agent loop been one step, the crash would redo all 14, pay for every model call again, and
  perhaps produce a different proposal.

### AD-4: Steps run at least once, so every tool is safe to run twice

- **Decision.** Design each tool to be idempotent: writes are upserts keyed by something stable (run id + section
  number, run id + chart name). A tool with an outside effect (mail, message, payment, ticket) deduplicates
  **atomically at the effect**: the provider's idempotency key, or a unique constraint (an outbox row) written in the
  same transaction as the effect's record. A separate "did I already do this?" check before the effect is not enough:
  two attempts can both pass it.
- **Keys come from durable ids**: run id + tool call id (or the integration's own call id), never a value generated
  inside the step, which changes when the step runs again.
- **A lost acknowledgement is "unknown", not "failed".** Ask the provider whether the effect happened before
  retrying it.
- **Why.** After a crash the cut-off step runs again, and a timed-out attempt may still be running when its retry
  starts. No engine or framework offers exactly-once tools; all say so explicitly.
- **Consequences.** Timeline events may appear twice; key them by step and attempt (AD-7) and show a re-run as
  "retried" rather than an unexplained duplicate. Effects that can't be undone (a sent mail) deserve an approval
  question first (AD-6).
- **Examples.**
  - `write_section(run, 3, text)` is an `INSERT … ON CONFLICT (run_id, number) DO UPDATE`: run twice, there is still
    one section 3.
  - `mail_draft_to_customer` passes the provider the idempotency key `7f3a…:call_abc123` (run id + tool call id). The
    worker dies after the provider accepted the mail but before the step was recorded; the rerun sends the same key,
    and the provider doesn't send it again.
  - Wrong: `if not already_mailed(run): send(); mark_mailed(run)`. An attempt that timed out but is still running
    and its retry both see "not mailed": the customer gets two mails.
  - Wrong: a key made with `uuid4()` inside the tool. Each attempt makes a new one, so nothing is deduplicated.

### AD-5: No sub-agents hidden inside a tool call

- **Decision.** Don't run a sub-agent inside one tool call (e.g. a "task" tool that runs a whole agent). Either do the
  work in the main agent's own steps, or make the sub-agent a durable run of its own, with its own steps and state.
- **Why.** Everything inside one tool call is one step: a crash restarts the whole sub-agent from scratch, and nothing
  of its progress is visible.
- **The durable sub-agent, when you need one.** A child run with its own id (parent run id + tool call id, so starting
  it twice finds the same child), its own steps, bounds and timeline, and its usage added to the parent's budget. The
  parent's tool starts or finds the child and then waits for it durably (as for a question, AD-6); the child's result
  resumes the parent. This is what engines offer as child workflows or invoked functions; with a framework whose
  sub-agents keep no state of their own in the checkpoint, the ban is the only safe rule.
- **Example.** A `research_competitors` tool runs a sub-agent that does 25 searches and 10 model calls, taking 20
  minutes. A crash at search 24 starts all 25 again, and meanwhile the timeline shows one line: "research
  competitors…". As a durable child run (`7f3a…:call_x`), each search is its own step with its own timeline line; a
  crash costs one search, and the parent resumes with the child's summary.

### AD-6: Questions to the user are durable interrupts

- **Decision.** The agent asks through an interrupt (LangGraph `interrupt()`), which ends the step and parks the run.
  The API saves the answer in the app database first, then resumes the run (and retries delivery if that fails).
- **Why.** No worker waits (R3). The answer is never lost between the click and the resume.
- **Every question has a deadline and an outcome for "no answer".** Store the deadline with the question; remind the
  user (mail, chat) before it; when it passes, either resume with a stated default ("no answer: assumed X") or stop
  the run with that reason. Without this a waiting run never ends (R5). Decide the deadline and the default per kind
  of question; approvals of irreversible effects should never default to "yes".
- **Check who answers.** A run id or question id is an identifier, not an authorization: the API checks that the
  answering user may act on this run, as for any other action (R8).
- **Consequences.** The asking tool runs again from the top on resume: nothing before the interrupt may have side
  effects. Something must fire the deadline: the app's background sweep, or a durable timer raced against the
  answer.
- **Examples.**
  - "Which price list applies: 2026 or 2027?" Deadline three working days, a reminder mail after one. No answer:
    resume with "assumed the 2026 price list", and flag that in the proposal.
  - "May I mail the draft to the customer?" No answer: never "yes". The run stops with "The approval to send the
    draft expired"; the draft is kept.
  - Wrong: an `ask_user` tool that mails the rep "you have a question" and then calls `interrupt()`. The tool runs
    again from the top when the answer arrives, so the rep gets the mail twice. Let the API send the notification
    when it saves the question.

### AD-7: The UI reads a projection, not the execution

- **Decision.** Workers write progress straight into the app's tables as they go: events (with the worker's name),
  the plan, partial outputs. The API copies the run's *status* from the work distribution in one background sweep for
  all runs (not per open browser), and on opening a run. The UI polls the API, which only reads the database.
- **Why.** Anyone can follow any run from anywhere, at any time, with no connection to a worker (R4). A worker crash
  or a deploy doesn't break the page. The list of runs costs one query, however many runs are in flight.
- **Consequences.** The status in the app lags a few seconds. Reconciliation needs care: lock the run's row, and
  discard a poll result that another change overtook (an answer, a cancel, a newer round), so a stale reply can't
  reopen a cancelled run or show an answered question again. The scheduler is the truth for status; the app is the
  truth for everything else.
- **Details that pay off.** Key events by step and attempt, so a re-run reads as "retried" (AD-4). Serve a snapshot
  first, then only what is new since the client's last event. Use one status vocabulary with terminal states that
  never change, close to the protocols' (MCP tasks, A2A): queued, working, input required, completed (with or without
  problems), failed, cancelled.
- **Token streaming, if you ever want it**, is an addition, not a replacement: an append-only log per run with
  offsets (and a sequence number per producer, so a re-run step can't duplicate output) that a client resumes from.
  The projection stays the path that must always work.
- **Others.** Most platforms stream from the execution instead (Inngest Realtime, Trigger.dev streams, Vercel
  workflow streams, Cloudflare state sync, Temporal Workflow Streams). Their own caveats favour the projection for
  runs people leave and come back to: Microsoft calls streamed chunks provisional, Cloudflare's progress "may repeat
  on retry", LangSmith's resumable streams expire after 120 s, and the MCP tasks spec says not to rely on
  notifications and to keep polling.
- **Examples.**
  - At 22:00 the rep opens the run on a phone. The API reads only the database: the plan, the timeline ("step 14:
    read the RFP, pages 4–6, worker-2", "step 14: retried on worker-1"), and the three sections written so far. No
    worker is involved; a deploy in progress changes nothing on the page.
  - Thirty browser tabs are open on twelve running runs. One sweep every few seconds asks the scheduler about the
    twelve runs, instead of thirty tabs each asking about everything.
  - The overtaken result: the sweep reads "waiting for input" at 10:00:01; the rep answers at 10:00:02; the sweep
    writes its result at 10:00:03. Without the check, the question reappears on the page. With the row lock and the
    check, the sweep sees the answer is newer than its reading and discards it.

### AD-8: Admission control in the app, before the scheduler

- **Decision.** A new run is saved as "queued" in the app database and handed to the scheduler only while there is
  room: a total limit and a per-user limit, oldest first, resumed runs (answers) before new ones. A run waiting for an
  answer takes no slot. One process admits at a time (an advisory lock).
- **Why.** The bottleneck is almost always the model quota, not the scheduler. Unbounded starts mean everyone gets
  rate-limited and runs fail (R7).
- **Consequences.** Recover a run that was marked "handed over" but never reached the scheduler (the API died in
  between): resubmit it under the same id after a grace period, only if no worker ever worked on it.
- **Concurrency, not request rate.** One agent run fans out into many model calls, so limit concurrent runs, not
  requests per minute. The stronger form estimates a run's tokens, reserves them, and settles against actual usage.
- **Example.** Limits: 10 runs in total, 3 per user. On Monday at 9:00 the sales team starts 25 proposals: 10 run,
  15 are queued. One rep started 8 of them: 3 run, and the other 5 wait behind the other reps' runs. When a run asks
  a question, its slot goes to the next queued run; when the answer comes, that run goes before any new one.

### AD-9: Every run is bounded, and every stop has a reason

Bound each way a run can fail to end (R5), and turn each into a message for the user.

**One owner per kind of retry.** Retries hide in several layers: the model client's HTTP retries, the framework's
retry policies, the integration's tool retries, the scheduler's step retries. Each layer that retries multiplies the
others (3 layers × 3 attempts = 27 calls into a model that is already rate-limiting). Decide which layer retries what,
switch the rest off, and write the worst case down: transport errors and 429s in the model client, everything else in
the scheduler's step attempts.

| Bound | Catches | Note |
|---|---|---|
| Model call timeout and retries with backoff (honour `Retry-After`) | rate limits, short outages | Show "the model is busy" while it happens: slower, not failed. |
| Tool call timeout | a tool that hangs | Abandon the call and tell the agent, so the run can carry on. A thread can't be killed: the abandoned call's late writes must be harmless (AD-4). |
| Attempts per step, **including crashes** | a step that fails every time; a step that crashes every worker | Schedulers usually count failures, not crashes: a crash just re-delivers the step. Count starts yourself (increment before the step, clear after it); starts that never ended mean the worker died. Otherwise one bad input crash-loops every worker and stalls all runs. |
| Steps per round | an agent that loops without finishing | Measure your real runs first; set the limit at a few times the largest. |
| Tokens (or cost) per run, across rounds | an agent that stays within its steps but reads or writes far too much | A step limit bounds iterations, not spend; `max_tokens` bounds one call, not the loop. Count usage from the model's responses; stopping is not retryable. |
| Deadline per question | a question nobody answers | See AD-6. |
| Wall-clock watchdog per round | anything else: a stuck instance, a scheduler problem | Time spent waiting for the user doesn't count. |
| Stall warning | no progress for a while | A warning on the page, before any bound fires. |

Store the reason on the run. "The run failed" is never enough: surface the innermost error, not the scheduler's
wrapper around it.

**Examples.**

- *Retries that multiply.* The model client retries 10 times, and the scheduler gives each step 3 attempts: one model
  call can become 33 requests while the model is down. Keep the client's retries for 429s and transport errors, and
  let a step attempt cover the rest; the worst case is then written down, not discovered.
- *A step that crashes every worker.* A malformed PDF makes the parser crash the process. Worker 1 dies, the
  scheduler hands the step to worker 2, which dies too, and so on: the scheduler counts no failures, because nothing
  failed. With start counting, the fourth start is refused, and the run stops with "Needs attention: reading
  rfp.pdf crashed the worker 3 times". The other runs keep their workers.
- *A step limit.* The largest real proposal took 110 steps; the limit is 300. A run that keeps rewriting the same
  section stops at 300 with "Stopped: this round took 300 steps without finishing. The agent may be looping."
- *A token budget.* An agent rereads the whole RFP every few steps: 50 steps, well inside the step limit, but 4
  million tokens. A budget of 1 million stops it with "Stopped: this run used its budget of 1,000,000 tokens".
- *A message, not an error code.* "The run failed" tells the rep nothing; "The model is unreachable (connection
  refused) after 3 attempts" tells them to try again later.

**Not every stop is a failure.** A run stopped by a poison step or an outage that outlasted its retries can often
continue once the cause is fixed. Give it a state of its own ("needs attention" rather than "failed") and an operator
action **retry from the last checkpoint**, which resets the attempt count and resumes the conversation where it was
(cheap here, because the state is yours, AD-1). Some engines pause a run after its retries instead of failing it, or
rerun it from the failed step, for the same reason.

**A deploy is not a crash.** On shutdown, let a worker finish its current step (or hand it back) before it exits, and
don't count a step that was drained as a crashed attempt: otherwise rolling deploys use up the attempts of long runs.
For example, three deploys on one afternoon each stop the worker running a long proposal's step 40: if each counts as
a crash, the third deploy stops the run, although nothing was wrong with it.

### AD-10: Check "stopped" before every step

- **Decision.** Before each model and tool call, the worker checks whether the run was cancelled or failed, and
  refuses the step if so.
- **Why.** Cancel and the watchdog take effect late: a terminate only lands when the scheduler gets to it, and until
  then a cut-off step can be handed out again. Without the check it spends a model call and writes to a stopped run.
- **Record the intent at once.** A cancel is terminal from the user's point of view the moment it is accepted: a
  cancelled run stays cancelled even if a step that was already running completes.
- **Example.** The rep cancels at 10:00 while step 20, a model call, is running. The app marks the run cancelled at
  once and asks the scheduler to terminate it. Step 20 finishes at 10:00:20, and the scheduler hands out step 21
  before the terminate lands. The worker checks, sees "cancelled", and refuses the step: no model call is paid for,
  nothing is written, and the page showed "cancelled" all along.

### AD-11: Large material stays out of state and messages

- **Decision.** Documents and long intermediate results go to a file space per run in the database (read-only
  sources, a scratch folder for notes). The agent reads them in parts (offset and limit). Tool arguments and results
  stay small.
- **Why.** Anything in tool arguments or results passes through the scheduler and the checkpoints on every step.
- **Consequences.** The agent needs file tools; a run's files must be scoped to it (namespaces) and deleted with it.
- **Storage size is not context size.** Files keep the stored state small, but the conversation still grows toward the
  model's context window with every round. Decide how it is compacted or summarised, at the latest when a new round
  starts.
- **Example.** The 200-page RFP is converted to Markdown on upload and stored as `/sources/rfp.md` in the run's file
  space. The agent calls `read_file("/sources/rfp.md", offset=400, limit=200)` and gets 10 KB back; it writes what
  it learned to `/notes/requirements.md`. Wrong: a `get_rfp()` tool that returns the whole document, sending 1 MB
  through the scheduler and into every checkpoint after it.

### AD-12: One id for everything

- **Decision.** The run's id is the scheduler's instance id, the agent's conversation (thread) id, and the namespace
  of its files.
- **Why.** One id finds a run in the app, the scheduler's dashboard, the checkpoints and the file store, and makes
  resubmission idempotent.
- **Tracing.** Use the same id as the conversation id in traces (OpenTelemetry's GenAI conventions:
  `gen_ai.conversation.id`), and the graph's version as `gen_ai.agent.version`.
- **Example.** A rep reports "my proposal is stuck" and sends the link `/runs/7f3a…`. With that one id the operator
  finds the run's row in the app, its instance in the scheduler's dashboard, its checkpoints (thread `7f3a…`), its
  files (namespace `7f3a…`) and its traces. Resubmitting `7f3a…` after the API died finds the existing instance
  instead of starting a second run.

### AD-13: Continuations are new rounds on the same conversation; finished rounds are disposable

- **Decision.** Revising or extending a finished run starts a *new* scheduler instance (run id + round) on the *same*
  conversation, sending the new input as the agent's next turn.
- **Why.** The agent keeps its context (R9). Nothing depends on old instances: once a round has ended, its scheduler
  history is only useful for debugging.
- **Consequences.** Purge finished instances (a retention policy on the scheduler, or a cleanup job); keep the
  checkpoints, since they are the conversation. Deleting a run purges every round's instance and its checkpoints, and
  tolerates instances the scheduler already forgot.
- **Example.** The proposal finished on Monday as instance `7f3a…:1`. On Friday the rep asks "shorten section 2 and
  add a pricing table": the app starts instance `7f3a…:2` on thread `7f3a…`, with that request as the agent's next
  message, and the agent remembers the RFP, the answers and its own notes. A week later instance `:1` is purged from
  the scheduler; nothing on the page changes.

### AD-14: "Completed" is checked, not assumed

- **Decision.** When a round ends normally, the app checks it against what was asked: the deliverable exists,
  required parts are there, the agent's own plan is finished, every question it was given got an answer. Anything
  missing becomes a stored list of problems: the run shows "Completed with problems", with the reasons.
- **Why.** The scheduler only knows the agent stopped. Agents stop early, skip parts, or forget a request (R10).
- **Example.** The proposal template requires 6 sections. The agent writes 5 and replies "The proposal is ready!";
  its plan still lists "add the pricing table", and the rep's comment on section 2 got no reply. The run shows
  "Completed with problems": 1 of the 6 required sections was not written, 1 planned task is unfinished, 1 comment
  got no reply.

### AD-15: Changing the agent while runs are in flight is a versioning problem

- **Decision.** Treat the agent's graph, tool names and state shape as a contract with in-flight runs. Keep names
  stable; when they must change, version the graph (the integration's versioning, or a new graph name), or drain runs
  before deploying.
- **Why.** New workers continue from checkpoints the old code wrote. A renamed tool or changed state breaks or
  confuses half-finished runs.
- **The scheduler's version pin doesn't protect the checkpoints.** A pin keeps a run's *orchestration* on its old
  code, but a snapshot checkpointer (LangGraph) loads every thread, paused ones included, into the newest graph. So:
  - Safe: changed edges and routing (not stored in the checkpoint), new optional state fields, new tools.
  - Breaks: renaming or removing a node while threads are paused at it, renaming or removing state keys, tightening
    types.
  - Change state in three deploys: add the new shape, write both, then remove the old one. Stamp a behaviour version
    on each thread when it starts, so code can tell old conversations from new ones.
- **Old conversations mention old tools.** A revision months later continues a conversation that calls tools which
  may no longer exist; the model then ignores them or makes things up about them. Keep removed tools answering with
  a clear "no longer available", or summarise old rounds before continuing them.
- **Round boundaries are the natural upgrade point** (AD-13): finish a round on the code it started with; start the
  next one on the new code.
- **Examples.**
  - A deploy renames the tool `search` to `web_search` while four runs wait for an answer. Their checkpoints hold
    model replies that call `search`; when they resume, the new graph has no such tool. Keep `search` as an alias
    that calls `web_search`, or deploy the change as a new graph version.
  - The state key `draft` becomes `sections`. Deploy 1 reads `sections`, falling back to `draft`; deploy 2 writes
    both; deploy 3, once no thread still has only `draft`, drops it.
  - The tool `mail_draft_to_customer` is removed. A revision of a proposal from last spring continues a
    conversation that used it; the tool stays registered and answers "This tool is no longer available", so the
    model doesn't assume the mail went out.

## Do's and don'ts

**Do**

- Keep all agent state in your database; give the integration your checkpointer explicitly.
- Make every tool idempotent; deduplicate outside effects atomically, with keys from durable ids.
- Give every question a deadline and an outcome for "no answer"; check that the answering user may act on the run.
- Decide which layer owns which retries, switch the others off, and write down the worst case.
- Write progress (events, plan, partial outputs) from the worker into the app's tables as it happens.
- Reconcile status in one background sweep, under a row lock, discarding overtaken results.
- Admit runs in the app; prioritise resumptions; release a slot while a run waits for a person.
- Bound everything (model, tool, attempts incl. crashes, steps, tokens, wall clock, question deadlines) and store a
  readable reason on the run.
- Offer "retry from the last checkpoint" for runs that stopped on a poison step or an outage.
- Verify in the scheduler's history that each model call and each tool call is its own step.
- Check for a stopped run before every step.
- Save a user's answer before delivering it, and retry the delivery.
- Check completeness when a round ends.
- Test against the real scheduler (its local emulator), with a scripted fake model, and inject faults: a step that
  fails once (recovers), always (fails with its own error), loops (step limit), hangs (tool timeout); a worker that
  dies mid-step. A demo "kill this worker" button makes R2 visible.
- Pin preview integrations, and run the end-to-end tests on every upgrade. Verify where limits actually apply: some
  integrations fix them into each run when the client starts it, so the client needs them, not only the workers.
- Pin the scheduler emulator by digest if its tags don't move; check the image's build date, not just the tag.

**Don't**

- Don't stream the UI from a worker, or keep run state in a worker's memory.
- Don't put the agent's files, documents or long results in its state, tool arguments or scheduler messages.
- Don't hide sub-agents inside a tool call.
- Don't do side effects before an interrupt.
- Don't trust the scheduler to bound retries of crashes; count them. Don't count a graceful drain as a crash.
- Don't let retry layers multiply.
- Don't check "already done?" separately before an outside effect; deduplicate at the effect.
- Don't let a question wait forever.
- Don't report "The run failed" without the reason.
- Don't treat "the agent stopped" as "the work is done".
- Don't poll the scheduler per browser or per list view.
- Don't let a cancel depend on the step in progress noticing it by itself.
- Don't rename tools or change the state shape while runs are in flight without versioning, and don't assume the
  scheduler's version pin covers the checkpoints.
- Don't put secrets in tool arguments or results: the scheduler records them.
- Don't recreate a local scheduler emulator casually: in-memory emulators forget every in-flight run (finished runs
  survive, because of AD-1 and AD-13).

## Failure checklist

| What happens | Expected behaviour | Decision |
|---|---|---|
| A worker dies mid-step | Another worker reruns that step; finished steps are kept | AD-1, AD-3 |
| All workers down for a while | Runs wait; they continue when a worker is back | AD-2 |
| A step fails (model unreachable, database blip, tool error) | Retried a few times, then the run fails with that error | AD-9 |
| A step crashes every worker | After N starts, the run stops ("needs attention") with the reason; other runs continue; an operator can retry from the last checkpoint after a fix | AD-9 |
| A rolling deploy stops workers mid-step | The step is drained or handed back, without using up an attempt | AD-9 |
| Several layers retry the same failing call | Only the owning layer retries; the worst case is known | AD-9 |
| Nobody answers a question | A reminder, then at the deadline a stated default or a stop with the reason | AD-6 |
| Someone else answers a question | Refused, like any action on someone else's run | AD-6, R8 |
| The agent stays within its steps but spends too much | Stopped at the token budget, with the reason | AD-9 |
| A tool hangs | Abandoned after its timeout; the agent carries on | AD-9 |
| The agent loops | Stopped at the step limit, with the reason | AD-9 |
| Something else stalls | Warning after a while; the watchdog fails the round | AD-9 |
| Rate limited by the model | Slower, retried, shown as "busy"; admission limits the burst | AD-8, AD-9 |
| The API dies between "queued" and handing over | Resubmitted under the same id, once | AD-8 |
| User answers twice, or answers while a poll is in flight | Resumed once | AD-6, AD-7 |
| Cancel during a step | The step finishes or is refused; no further steps; "cancelled" once confirmed | AD-10 |
| The agent stops with work undone | "Completed with problems", with reasons | AD-14 |
| The scheduler forgets finished instances | Everything still opens, downloads and can be continued | AD-1, AD-13 |
| Deploy with a changed tool set while runs are in flight | Versioned graph or drained runs | AD-15 |
| A tool with an outside effect runs twice, or its acknowledgement is lost | The effect happens once (deduplicated at the effect); a lost acknowledgement is checked, not retried blindly | AD-4 |
| A revision continues an old conversation after the code changed | The checkpoint still loads; removed tools answer "no longer available" | AD-15 |

## Open questions to decide per application

- Per kind of question: the deadline, the reminder, and the default (AD-6). Notify by mail or chat?
- The token budget per run and per round (AD-9), and who may raise it.
- Retention: how long to keep finished scheduler history (debugging) and finished runs (the checkpoints)?
- Compaction: when and how a long conversation is summarised (AD-11).
- Who may see and act on a run besides its owner (admins, a team)?
- What does "complete" mean for this kind of work (AD-14)?

## How others do it

A survey of durable execution engines and agent platforms (December 2026: Temporal, Restate, DBOS, Azure Durable
Task Scheduler and Microsoft Agent Framework, Dapr Agents and Diagrid Catalyst, Inngest, Trigger.dev, Vercel
Workflow, Cloudflare, AWS, LangGraph and LangSmith Deployment, OpenAI, Pydantic AI, Google ADK, Mastra, CrewAI, and the
MCP, A2A and AG-UI protocols) confirms the core of the pattern and shaped the rules above.

- **Agreed by nearly everyone:** one durable step per model call and per tool call; at-least-once tools with
  idempotent effects (nobody offers exactly-once); durable waits for people that hold no worker; small payloads with
  large material stored elsewhere; bounded loops; stable names or versioned in-flight runs.
- **Where this pattern deliberately differs from the common default:** the conversation in the app's database
  (AD-1) and a projection instead of a stream (AD-7). Both are what make the rest possible: revisions weeks later,
  crash counting, completeness checks and "retry from the last checkpoint" all depend on the app owning the record.
  The price is the snapshot's versioning burden (AD-15) and write volume (AD-1).
- **Mostly left to the application elsewhere:** admission per user (AD-8), counting crashes as attempts (AD-9),
  a stopped check before each step (AD-10; DBOS cancels at the next step, Cloudflare has a cooperative abort signal),
  and completeness checks (AD-14; long-running agents are known to "declare victory early").
- **Learned from others:** question deadlines, one retry owner, atomic deduplication, token budgets, pausing
  instead of failing poison steps, and versioning rules for snapshots.

## Reference implementation: the report writer

| Pattern | Here |
|---|---|
| Work distribution (AD-2) | Azure Durable Task Scheduler through `langchain-azure-compute` (public preview): `src/report_writer/durable.py`. See [implementation-notes.md](implementation-notes.md), "Who does what". |
| Agent state (AD-1, AD-11) | LangGraph `PostgresSaver` and `PostgresStore`; the file space in `files.py` |
| Workers, steps, bounds, stop check (AD-3, AD-9, AD-10) | `agent.py` (`RunMiddleware`), `worker.py`; settings in `config.py` (`MODEL_*`, `TOOL_TIMEOUT_SECONDS`, `MAX_STEP_ATTEMPTS`, `MAX_RUN_STEPS`, `MAX_RUN_MINUTES`) |
| Projection and reconciliation (AD-7) | `progress.py` (worker writes), `runs.py` (`refresh`, `apply_state`, `reconcile`) |
| Admission (AD-8) | `runs.py` (`admit`), `MAX_ACTIVE_RUNS`, `MAX_ACTIVE_RUNS_PER_USER` |
| Questions (AD-6) | the `ask_user` tool, `runs.answer` and `pending_answer` |
| Continuations (AD-13) | revisions: `runs.revise`, one instance per round on the run's thread |
| Completeness (AD-14) | `runs.completion_problems` |
| Tests | `tests/test_durable.py` (the emulator), `tests/test_agent.py`, `tests/test_runs.py` |
| What is handled and open | [reliability.md](reliability.md) |

Where the reference implementation does not follow the pattern yet (question deadlines, one retry owner, a token
budget, "needs attention" with retry from the last checkpoint, deploy drains, event keys, snapshot versioning,
compaction) is tracked in one place: the "Proposed fixes" table in [reliability.md](reliability.md).
