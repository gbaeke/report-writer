# Reliability: what is handled, what is open

State on 2026-12-13. How a run survives failures, what we have seen work, and what can still go wrong.

## How a run is kept alive

- Durable Task Scheduler (DTS) only schedules the work: each agent step and each tool call is a unit of work
  that any worker can pick up. If a worker dies, the scheduler hands the unfinished unit to another worker.
- All agent state (conversation, plan, files) lives in PostgreSQL through the LangGraph `PostgresSaver`, so a
  scheduler payload stays small (about 54 KB at most in our measurements) and a new worker continues from the last checkpoint.
- The agent is a deep agent **without sub-agents**. A sub-agent runs inside one tool call, so after a crash it
  starts over from scratch.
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
- **A round that completes with work left undone** (no report, a required section missing, its own plan unfinished,
  a comment without a reply): the run shows "Completed with problems", with the reasons, in the list and on its page.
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
- **A step that fails** (it raises: the model unreachable once its own retries ran out, a PostgreSQL blip, a tool
  error): the scheduler tries it again after 1 s, up to `MAX_STEP_ATTEMPTS` (3) times in all, then the run fails
  with the step's own error ("The model is unreachable"), not "The run failed." (`tests/test_durable.py`, fix 1).
  The API fixes this limit into each run when it starts it: set the same value for the API and the workers.
- **A step that keeps crashing its worker** (out of memory, a hard crash an input always triggers): the scheduler
  hands it to the next worker without counting, so before this it crash-looped every worker. The agent now counts
  every start of a step on the run's row (`runs.step_attempts`) and forgets it when the step ends; only starts whose
  worker died add up. The next start after `MAX_STEP_ATTEMPTS` of them fails the run with the reason, and the
  scheduler's instance then fails by itself (every later step of a failed run is refused). A crash before the agent's
  middleware runs (e.g. while loading a huge checkpoint) is not counted.
- **An agent that loops** (keeps planning or revising, never calls `save_report`): a round fails after
  `MAX_RUN_STEPS` (300) durable steps, with "this round took 300 steps without finishing (MAX_RUN_STEPS)". A model
  call takes about 3 steps (the call, its middleware, its tool batch); the largest reports so far took about 110.
  The integration's `Limits.max_steps`, fixed into each run by the API at its start (`tests/test_durable.py`).
- **A tool that hangs**: a tool call still running after `TOOL_TIMEOUT_SECONDS` (120, 0 = off) is abandoned. The
  agent gets "did not finish within 120 s and was abandoned" as the tool's result and carries on, and the timeline
  shows the timeout. The call itself can't be killed (it runs in a daemon thread): it finishes or hangs in the
  background and its result is dropped; any write it still makes must be safe to repeat, as for every tool.
- **Tool re-runs after a crash are harmless today**: `save_section` overwrites the same row; `ask_user` asks the
  same question again (same interrupt).

## Known gaps

Not tested; from how the app is built and from earlier measurements.

### Runs that stay "running" or "waiting" for good

1. **A step that crashes every worker.** Mostly handled (`MAX_STEP_ATTEMPTS`, see above). Still open: a crash before
   the agent's middleware runs, such as while a worker loads a checkpoint too large for its memory.
2. **A tool that hangs.** Handled (`TOOL_TIMEOUT_SECONDS`, see above). Still open: the abandoned call keeps a thread
   busy until it ends; many hung calls in one worker would add up.
3. **An instance stuck in the scheduler** (the scheduler's 4 MB message limit, or anything else that blocks it).
   The scheduler says "running", so the app does too. Handled by the watchdog (the run fails after
   `MAX_RUN_MINUTES`); the stuck instance itself may stay in the scheduler.
4. **A question nobody answers.** The run waits indefinitely: no deadline, reminder or default answer.
5. **The agent loops without finishing.** Handled by step count: a round fails after `MAX_RUN_STEPS` (300) durable
   steps, about 90 model calls, with "this round took 300 steps without finishing". Still open: a token budget.
6. **Short outages.** Model calls are retried (see above), and a failed step is tried again up to
   `MAX_STEP_ATTEMPTS` times, 1 s apart. Still open: an outage longer than that fails the run (no longer backoff on
   the step level). A model timeout that is retried can take up to 11 × `MODEL_TIMEOUT_SECONDS` per attempt.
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
11. **"Completed" without a full report.** Handled: when a round completes, the app checks what it left undone
    (no report, required sections missing, the agent's own plan unfinished, comments without a reply). The run shows
    "Completed with problems" in the list and on its page, with the reasons, and each one is in the timeline.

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
| 1 | One test that makes the model fail once, to see what the integration does with a failed step. | 6 | **Done**: the integration retries a failed step (3 attempts by default), so fix 2 was configuration. |
| 2 | Retry transient errors on the step level too (PostgreSQL, tools); fail the run with a clear error after that. | 6 | **Done** (`MAX_STEP_ATTEMPTS`, the step's own error on the run). |
| 3 | Watchdog in the background check: end runs past a time budget, and mark stalled runs failed instead of only warning. | 2, 3 | **Done** (`MAX_RUN_MINUTES`). |
| 4 | Step and token budget per run (LangGraph recursion limit, token count from the model's usage data). | 5 | **Done** for steps (`MAX_RUN_STEPS`, the integration's `Limits.max_steps`); tokens still open. |
| 5 | Limit retries of one step: count attempts per step (in PostgreSQL, keyed by run and step), fail the run after N. | 1 | **Done** (`MAX_STEP_ATTEMPTS`, `runs.step_attempts`). |
| 6 | Deadline for unanswered questions: remind, then answer with a default or cancel. | 4 | Deadline per definition. Pattern AD-6. |
| 7 | Timeouts on every tool. | 2 | **Done** (`TOOL_TIMEOUT_SECONDS`). |
| 8 | Show "completed with problems" on the run and in the list when the report is incomplete. | 11 | **Done** (`runs.problems`, filled by `completion_problems`). |
| 9 | Cap on concurrent runs: queue starts in the app and submit when there is room. | 12 | **Done** (admission). |
| 10 | Deployment rule: drain runs before a deploy that changes tools or state, or version the graph name. Stamp a behaviour version on each thread at its start; change state shape in three deploys (add, write both, remove). | 8 | Document first; versioning when it bites. The adapter's `version=` pins the orchestration, not the checkpoints (pattern AD-15). |
| 11 | Idempotency key (run id + tool call id) for any tool with an outside effect, deduplicated atomically at the effect (provider key or a unique constraint in the same transaction), not by a pre-check. | 9 | Before the first such tool. Pattern AD-4. |
| 12 | Ignore late writes from a step that runs after cancel; clean up orphaned checkpoints in the cleanup job. | 10 | |
| 13 | Try resubmitting a "missing" run under the same id when the emulator restarted. | 7 | Local only; low priority. |
| 14 | One retry owner: decide between the OpenAI client (`MODEL_MAX_RETRIES`, 10 retries) and the step attempts (`MAX_STEP_ATTEMPTS`, 3). Today they multiply: up to 11 × 3 = 33 requests for one model step. | 6 | E.g. fewer step attempts for model errors, or count the client's retries in the step budget. Pattern AD-9. |
| 15 | "Needs attention" instead of "failed" for a run stopped by a poison step or an outage, with an admin action "retry from the last checkpoint" (resets `step_attempts`, resumes the thread). | 1, 6 | Pattern AD-9. |
| 16 | Don't count a drained step as a crash: on SIGTERM let the worker finish or hand back its step, and clear its `step_attempts` entry, so rolling deploys don't use up attempts. | 1 | Pattern AD-9. |
| 17 | Key timeline events by step and attempt, so a re-run step reads as "retried" instead of showing its event twice. | 9 | Pattern AD-7. |
| 18 | Compaction policy for long conversations across rounds (deepagents already summarises within a run). | | Pattern AD-11. |
