# Reliability: what is handled, what is open

State on 2026-12-13. How a run survives failures, what we have seen work, and what can still go wrong.

## How a run is kept alive

- Durable Task Scheduler (DTS) only schedules the work: each agent step and each tool call is a unit of work
  that any worker can pick up. If a worker dies, the scheduler hands the unfinished unit to another worker.
- All agent state (conversation, plan, files) lives in PostgreSQL through the LangGraph `PostgresSaver`, so a
  scheduler payload stays small (about 54 KB at most in the spike) and a new worker continues from the last checkpoint.
- The agent is a deep agent **without sub-agents**. A sub-agent runs inside one tool call, so after a crash it
  starts over from scratch (measured in the spike, `~/Projects/durable-report-writer/FINDINGS.md`).
- The app's own tables (runs, events, sections, report) are written by the workers. The API refreshes the status of
  active runs from the scheduler in the background, every 3 seconds.

## Handled today

### Tested with the real model and two workers (Docker Compose)

| Scenario | Result |
|---|---|
| One worker killed mid-run (demo "Kill worker" button, `os._exit`) | The other worker continues; only the interrupted step runs again. |
| One worker container killed (`docker compose kill`) | The other worker continues; the killed one restarts and joins in again. |
| **Both** workers killed (SIGKILL) right after section 1, 40 s with no workers, then restarted | The run waits (nothing happens, nothing is lost) and continues after section 1 about 5 s after the restart. It completed with all 5 sections in about a minute. |
| Agent asks a question; the answer is given in the UI | The run waits with no worker busy, resumes on either worker after the answer. |
| Cancel while the agent waits for an answer | "Cancelling…" until the scheduler confirms, then "Cancelled"; Delete only after that. |

### Covered by automated tests (`scripts/check.sh`, including an end-to-end test on the DTS emulator)

- **Lost start**: the API dies between saving a run and handing it to the scheduler. After 30 s the background
  check resubmits it under the same instance id, but only if the scheduler has no record of it and no worker has
  done any work on it (so nothing runs twice).
- **Races between requests**: answer, cancel, delete and status refresh lock the run's row. An outdated scheduler
  reply can't reopen a cancelled run or show an answered question again; two answers to one question resume the
  agent once.
- **Cancel vs. completion**: the scheduler decides the outcome; a run that completes while cancelling shows as completed.
- **Cancel that never gets confirmed** (a hung instance can't be terminated): after 10 minutes without activity the
  run shows "No progress for a while", and an admin can delete it. If the scheduler refuses to purge it, the app
  logs a warning and removes the run anyway.
- **Section revised after the report was assembled**: the report is reassembled, so the download has the latest text.
- **Agent finishes without assembling the report**: the run completes with a warning in the timeline.
- **No progress for 10 minutes** (`STALL_AFTER_SECONDS`): the run page shows a warning.
- **Watchdog** (`MAX_RUN_MINUTES`, default 10, 0 = off): the background check stops a round that is still working
  after that long. It terminates the round's instance and marks the run failed, with the reason. Time waiting for
  the user's answer doesn't count (an answer starts the clock again); a run still in the app's queue isn't working.
  Tested for real with `MAX_RUN_MINUTES=1` and both workers stopped mid-run: stopped after 63 s, and the instance
  terminated once a worker was back.
- **No steps for a stopped run.** Before every model and tool call the agent checks whether its run was cancelled
  or failed. A terminate only takes effect when a worker handles it, so until then a cut-off step can be handed out
  again: it is now refused without calling the model or writing to the run (seen in the test above).
- **Many runs at once (admission)**: runs beyond `MAX_ACTIVE_RUNS` (6) in total or `MAX_ACTIVE_RUNS_PER_USER` (2)
  per user wait in the app's own queue, unsent to the scheduler, and start by themselves when a slot frees up. See
  "Capacity" below.
- **Short model outages and rate limits**: a model call is retried up to `MODEL_MAX_RETRIES` (10) times on 429, 5xx,
  timeouts and connection errors, with backoff (OpenAI client, honours `Retry-After`). Tested with 429s, see
  "Test: rate limited by the gateway" below. While the model answers 429, the run page shows "The model is busy"
  and the timeline notes it (at most once per 30 s per run).
- **Tool re-runs after a crash are harmless today**: `save_section` overwrites the same row; `ask_user` asks the
  same question again (same interrupt).

## Known gaps

Not tested; from how the app is built and what the spike showed.

### Runs that stay "running" or "waiting" for good

1. **A step that crashes every worker.** A context too large for memory, or a bug a particular input always
   triggers: the scheduler hands the step to the next worker, that one crashes too, and so on. Both workers keep
   restarting and all other runs stall. Nothing limits how many times one step is retried.
2. **A tool that hangs.** Model calls have a 120 s timeout (`MODEL_TIMEOUT_SECONDS`); tools have none. A real
   `research` call that never answers would hang forever; the watchdog now stops the round after `MAX_RUN_MINUTES`.
   Still open: tool timeouts, so the step itself gives up and the run can carry on.
3. **An instance stuck in the scheduler** (the 4 MB message case from the spike, or anything else that blocks it).
   The scheduler says "running", so the app does too. Handled by the watchdog (the run fails after
   `MAX_RUN_MINUTES`); the stuck instance itself may stay in the scheduler.
4. **A question nobody answers.** The run waits indefinitely: no deadline, reminder or default answer.
5. **The agent loops without finishing.** It keeps revising or planning and never calls `save_report`. There is no
   limit on steps or tokens per run. The watchdog caps the time per round; a step or token budget is still open.

### Runs that fail when they could recover

6. **Short outages.** Model calls are now retried (see above). What is still open: once the retries run out, or on
   a PostgreSQL blip during a step, the step fails, and probably the whole run with it. Not yet checked whether the
   integration retries a failed step. A timeout that is retried can take up to 11 × `MODEL_TIMEOUT_SECONDS`.
7. **The scheduler loses its state.** The local emulator keeps everything in memory: restarting it makes in-flight
   runs "missing" and the app marks them failed, although their checkpoints are still in PostgreSQL. Resuming them
   under the same id may work (unverified). DTS on Azure doesn't lose state this way.

### Correct by accident, or wrong output

8. **Deploying new code while runs are in flight.** New workers continue from checkpoints the old code wrote. A
   renamed tool, a changed state shape or a new prompt can break or confuse a half-finished run.
9. **Tool side effects happen twice.** After a crash the interrupted tool call runs again. Harmless today; a future
   tool that sends a mail or a Teams message would send it twice.
10. **Cancel doesn't stop the step in progress** (later steps are refused now, see "No steps for a stopped run"). Terminating the instance doesn't interrupt a model or tool call
    already running in a worker. It can still record events after "Cancelled"; if the run is deleted in between,
    it can leave checkpoint rows behind.
11. **"Completed" without a full report.** If the agent stops early or skips a section, the run counts as completed
    with only a warning in the timeline.

### Capacity

12. **Many runs at once.** Handled by admission (see "Capacity"). Still open: the limits are fixed numbers, not tied
    to the actual quota, and a run that gets its answer counts again even if that briefly exceeds the limit.

## Capacity: someone starts 20 reports at once

**Without limits** all 20 go to the scheduler right away. The scheduler copes easily, and each worker runs up to 20
steps at the same time (durabletask's default thread pool), so all 20 run at once, interleaved. The bottleneck is the
model: about 20 parallel calls with growing conversations on one quota, so 429s, failed runs and all runs slow. One
user can also take all the capacity.

**What is built**

1. **Admission control in the app.** A new run is saved as "queued" and handed to the scheduler only while there is
   room: at most `MAX_ACTIVE_RUNS` (default 6) in total and `MAX_ACTIVE_RUNS_PER_USER` (default 2) per user, oldest
   first. The rest wait in PostgreSQL, not in the scheduler.
   - It runs on every start and in the background check (every 3 s). A PostgreSQL advisory lock keeps two API
     replicas from admitting at the same time; `submitted_at` marks a run as handed over.
   - Waiting for an answer releases the slot. The API persists answers in `pending_answer`, then prioritizes
     them over new starts. It reserves a slot before delivery. A later sweep retries an interrupted delivery
     while the original interrupt remains pending. The watchdog clock restarts on resumption.
   - Cancelling a queued answer terminates its existing scheduler instance. Cancelling an unsubmitted revision
     needs no scheduler call. Deletion still purges all previous rounds and the shared checkpoints.
   - If the API stops between marking a run and handing it over, the background check resubmits it after 30 s (the
     existing lost-start recovery).
   - Result for 20 starts by 10 people: 6 run at full speed, the rest follow as slots free up.
2. **Retries of model calls** with backoff on 429, 5xx, timeouts and connection errors (`MODEL_MAX_RETRIES`, default
   10), and a "The model is busy" banner on the run while it is rate limited.
3. **Checkpointer pool sized for the worker**: 20 connections, one per worker thread, so steps don't wait for a
   connection (it was 4).

**Test: rate limited by the gateway** (2026-12-13). A throttling agentgateway (1.5.0) in front of the normal one,
limited to 15 requests per minute (a bucket of 5, one more every 4 s); two runs need about 30. Unthrottled, an
incident report takes about a minute.

| Retries | 429s | Run 1 | Run 2 | Most retries for one call |
|---|---|---|---|---|
| 6 | 74 of about 110 calls | completed, 1 min 31 s | completed, 2 min 13 s | 6 (the last allowed) |
| 10 | 73 of 110 calls | completed, 1 min 59 s | completed, 2 min 13 s | 8 (would have failed with 6) |

- Runs slow down instead of failing, and the banner shows while it happens.
- agentgateway 1.5.0: a `type: tokens` (TPM) limit did not limit anything in this setup; `type: requests` works. Its
  429 has no `Retry-After`, so the client backs off by itself (0.5, 1, 2, 4, 8, 8… s; 10 retries cover about a
  minute). Azure OpenAI does send `Retry-After`, and the client then waits as long as Azure says.
- Seen along the way: while the workers could not reach the model at all, the runs sat at "Writing" with nothing
  on the page, each call waiting out its 120 s timeout and then being retried. Up to 11 × `MODEL_TIMEOUT_SECONDS`
  before the step fails; the stall warning appears after 10 minutes. Fix 3 (watchdog) and a shorter connect timeout
  would make that visible sooner.

**Not built yet**

- **Worker concurrency set on purpose** (`ConcurrencyOptions` in durabletask): with admission it's no longer urgent.
- **Scale on Azure**: Container Apps can add workers on the scheduler's backlog (KEDA has a DTS scaler). That only
  helps with more model quota. Otherwise raise `MAX_ACTIVE_RUNS` together with the quota, or spread calls over more
  deployments behind agentgateway.
- **A shared rate limiter** across workers (token bucket in Redis or PostgreSQL): the cap plus retries does the same
  job more simply for now.

## Proposed fixes, in order

| # | Fix | Covers | Notes |
|---|---|---|---|
| 1 | One test that makes the model fail once, to see what the integration does with a failed step. | 6 | Decides whether fix 2 is needed in our code or is configuration. |
| 2 | Retry transient errors on the step level too (PostgreSQL, tools); fail the run with a clear error after that. | 6 | Model calls: **done** (`MODEL_MAX_RETRIES`). |
| 3 | Watchdog in the background check: end runs past a time budget, and mark stalled runs failed instead of only warning. | 2, 3 | **Done** (`MAX_RUN_MINUTES`). |
| 4 | Step and token budget per run (LangGraph recursion limit, token count from the model's usage data). | 5 | Budget per definition, with a default. |
| 5 | Limit retries of one step: count attempts per step (in PostgreSQL, keyed by run and step), fail the run after N. | 1 | Keeps one bad run from taking down both workers. |
| 6 | Deadline for unanswered questions: remind, then answer with a default or cancel. | 4 | Deadline per definition. |
| 7 | Timeouts on every tool. | 2 | Required as soon as `research` is real. |
| 8 | Show "completed with problems" on the run and in the list when the report is incomplete. | 11 | |
| 9 | Cap on concurrent runs: queue starts in the app and submit when there is room. | 12 | **Done** (admission). |
| 10 | Deployment rule: drain runs before a deploy that changes tools or state, or version the graph name. | 8 | Document first; versioning when it bites. |
| 11 | Idempotency key (run id + step) for any tool with an outside effect. | 9 | Before the first such tool. |
| 12 | Ignore late writes from a step that runs after cancel; clean up orphaned checkpoints in the cleanup job. | 10 | |
| 13 | Try resubmitting a "missing" run under the same id when the emulator restarted. | 7 | Local only; low priority. |
