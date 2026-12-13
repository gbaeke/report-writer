# Implementation notes: the less obvious parts

How things actually work under the hood, where that isn't what you'd guess from the UI.

## Who does what: DTS, the integration, PostgreSQL

Three pieces, easy to mix up:

| Piece | What it is | What it does here |
|---|---|---|
| **Durable Task Scheduler (DTS)** | Azure's managed workflow service (locally: the emulator). We talk to it with the `durabletask` SDK. | Hands each step to a worker, gives a step whose worker died to another one, retries failed steps, holds a run that waits for an answer, shows it all in its dashboard. |
| **`langchain-azure-compute`** (`langchain_azure_compute.graph`, **public preview**) | The integration between LangGraph and DTS. **We use it**: `attach_durability`, `Limits` and its run client, in `durable.py`. | Turns the agent into DTS work: every model call and tool call becomes a DTS activity, and its orchestrator decides what runs next. Starting, resuming (`attach_run(...).resume`) and following a run all go through it. |
| **PostgreSQL** | Our database. | Everything that lasts: the agent's state (LangGraph `PostgresSaver` checkpoints), its files (`PostgresStore`), and the app's own tables (runs, timeline, sections, reports, versions, comments). |

What we **don't** use is the integration's *default* storage: in-memory checkpoints carried inside DTS messages.
That loses deep agents' history when a run moves to another worker and runs into the 4 MB message limit, so we
always pass our `PostgresSaver` to `attach_durability`. The integration then only schedules work; the state is ours.

So:

- **DTS is only needed while a round is in flight**, and that includes a run waiting for an answer, which can last
  days. Once a round is completed, failed or cancelled, nothing reads its orchestration again: status, report, error
  and history are in PostgreSQL. A revision is a *new* orchestration on the same conversation (the checkpoints).
  If DTS forgets old orchestrations (the local emulator keeps them in memory only; recreating its container wipes
  them), every report still opens, downloads and can be revised (`tests/test_durable.py` checks this). Only the
  dashboard's history is gone. Lost while a run is still working or waiting: that run.
- **The checkpoints are what must stay**: they are the conversation a revision continues.
- **The rough edges come from the integration, not from DTS** (seen 2026-12-13): the client (the API) fixes the
  limits into each run at its start, so the API needs `MAX_STEP_ATTEMPTS` and `MAX_RUN_STEPS` too, not only the
  workers; a step whose worker dies is re-delivered without being counted (we count it ourselves,
  `runs.step_attempts`); the real error of a failed run is only in the failure details fetched with the payloads; and
  it holds back `deepagents` and `langgraph` (`.github/dependabot.yml`). Pin it and run `tests/test_durable.py` on
  every upgrade.
- **Could we do without DTS?** Yes, in principle: the state is already in PostgreSQL, and LangGraph resumes a thread
  from its last checkpoint by itself. A work queue in PostgreSQL (leases, `FOR UPDATE SKIP LOCKED`, a heartbeat, and
  fencing against a stalled worker that wakes up after its lease ran out) could replace it. We keep DTS for being
  managed and proven at scale, and for its dashboard; because the state is ours, swapping the work distribution
  later loses no runs or reports.

## Identity and state

- **One id for everything.** A run's id (`run-…`) is also the Durable Task instance id, the LangGraph thread id and
  the namespace of its files. One id finds a run in the app, the DTS dashboard, the checkpoints and the store.
- **The app's `runs` table is a projection.** The scheduler is the truth for status. The API copies its status in:
  a background sweep every 3 seconds, plus an immediate check when a run is opened. The list only reads PostgreSQL.
- **The agent's state is in PostgreSQL, not in DTS** (see above). The integration gets the `PostgresSaver`, so scheduler
  payloads stay small. deepagents stores `messages` as deltas, so the latest checkpoint row doesn't contain the
  conversation: read it through the graph (`graph.get_state(...)`), not from `channel_values`.
- **The timeline bypasses the scheduler.** Workers write events, sections and the report straight into the app's
  tables (`progress.py`). "Continued on worker-2" isn't reported by anyone: the UI infers it from the worker names
  on consecutive events.

## Files: rows, not folders

- **`/sources/` and `/notes/` are not directories.** deepagents' file tools (`ls`, `read_file`, `write_file`, …) go
  through a backend; ours is LangGraph's PostgresStore. A file is one row: namespace `("runs", <run id>)`, key = the
  path, value = the text. A "folder" is a key prefix. Nothing is on disk, so the workers need no shared volume.
- **`/sources/` is read-only, enforced in code**: `files.RunFiles` refuses writes there and tells the agent to
  use `/notes/`. The API fills it with `upload_files`, which bypasses that check.
- **Alternative on Azure: real folders.** deepagents' `FilesystemBackend` on an Azure Files share mounted into the
  workers (Container Apps can mount SMB shares with the environment's managed identity, in preview; locally a
  shared Docker volume). Worth it once the agent produces binary files (docx, xlsx, charts) or other tools must
  read the files. Costs: a second storage system, SMB latency on every call, a volume to manage. Not done yet.
- **Uploads are converted once.** markitdown runs at upload; the original bytes and the Markdown both sit in
  `source_files`. The API binds the source store to the same PostgreSQL transaction as the new run. Admission
  sees the run only after all documents are present. Duplicate paths get numbered suffixes.

## Durable execution

- **A revision is a new instance on the same thread.** Round 1 runs as instance `run-x`; "Update report" starts
  instance `run-x-r2` with `thread_id=run-x`, so the comments arrive as the next turn of the agent's own
  conversation: it still knows its sources, notes and reasoning. `runs.instance` is the current round's instance
  (status, answers, cancel follow it); deleting a run purges every round's instance. The message for a round waits
  in `runs.pending_input` until admission submits it.
- **A failed or cancelled revision can be tried again** ("Try the revision again"): the same comments go out as a new
  attempt of the same round, instance `run-x-r2-a2`, on the same thread; the agent is told its earlier attempt
  stopped and to check what it already saved. Every instance a run hands to the scheduler is recorded in
  `runs.instance_ids`, so deleting the run purges each round and each attempt.
- **Comments are anchored to rendered text, not Markdown.** A text comment stores the quote plus ~40 characters
  before and after; the page finds the best-matching occurrence again and marks it with the CSS Custom Highlight API,
  so the rendered DOM is never changed. Tables are numbered in order in the report, charts go by name. Comments
  belong to the version they were made on; the next version starts without open comments.

- **Every model call and every tool call is a separate scheduler activity.** That's why a run hops between workers
  without a crash: whichever worker asks first gets the next step. A crash redoes only the step that was cut off.
- **`ask_user` is a LangGraph `interrupt()`.** The orchestration waits for an external event `resume:<id>`, with no
  timeout and no worker busy. On resume the tool runs again from the top and `interrupt()` returns the answer, so
  nothing before it may have side effects.
- **create_deep_agent always adds tools** (`task`, and the file tools without a file space). `RunMiddleware` hides
  everything not on the allowlist from the model and refuses calls to them, so a sub-agent can never start.
- **The demo crash is a flag in the database.** "Kill worker" sets `crash_requested`; the next step on any worker
  takes the flag atomically and calls `os._exit(137)`, so the takeover is real.
- **Section revisions reach the report.** Sections and the report header (title, summary) are stored separately;
  saving either reassembles the report under a row lock.

## Capacity and failures

- **The queue is in the app, not in DTS.** A run over `MAX_ACTIVE_RUNS` waits as "queued" with
  `submitted_at = NULL`; the scheduler never sees it. A PostgreSQL advisory lock keeps two API replicas from
  admitting the same slot.
- **Throttling is spotted below LangChain.** An httpx response hook on the model's HTTP client sees every 429
  before the OpenAI client retries it. It finds the run id from LangGraph's config context, so the hook needs no
  arguments from the agent.
- **agentgateway 1.5.0's 429 has no `Retry-After`**, so the OpenAI client's own backoff applies (about a minute
  over 10 retries).

## Output and sign-in

- **The agent never draws a chart.** It fills a small spec (`save_chart`: form, categories, series, unit), validated
  with Pydantic so a mistake goes back to it as a message, and places it in a section with `![caption](chart:name)`.
  The server renders every chart to SVG with one renderer, so the page and the PDF look the same. The page inlines
  the SVG (an `<img>` would lose the per-mark tooltips).
- **Switched-off tables and charts are enforced by `save_section`**, not only asked for in the prompt: a section
  with a table or a chart reference is refused with the reason, and the agent rewrites it.
- **Whether a report gets visuals is decided in the plan.** Allowing charts in the brief wasn't enough: the model
  only used them once the prompt asked it to name, per section todo, which ones get a table or chart.
- **The PDF is never stored.** It's rendered on request from the report's Markdown (markdown-it, then WeasyPrint),
  so it always matches the latest text.
- **No tokens are kept.** Sign-in reads the ID token once, puts user id, name and role in an encrypted cookie and
  drops the token. A role change or removal takes effect when the session ends (at most 8 hours).
- **LangGraph's `checkpoint*` and `store*` tables are created by LangGraph** at startup, under an advisory lock, and
  excluded from Alembic (`migrations/env.py`).
- **Deleting a run clears four places**: the scheduler's history, the checkpoints, the run's files in the store,
  and the app's rows.
