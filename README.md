# Report Writer

An agent that writes business reports, and keeps writing when you leave, when a worker dies, or while it waits for
your answer to a question. A demo on its way to production: LangChain Deep Agents on Azure Durable Task Scheduler,
with the agent's state in PostgreSQL.

## What it does

1. **Definitions**: describe a kind of report (type, topic, audience, tone, length, optional fixed sections,
   guidance, whether the agent may ask you something). Four samples are included.
   **Source documents**: attach PDF, Word, Excel, CSV, Markdown or text files to a definition. They are converted to
   Markdown on upload (markitdown); every run gets its own copy in its own folder, reads them with the agent's file
   tools, keeps notes in a scratch folder and cites its sources. Try the "Northwind Q3 business review" sample.
   **Tables and charts**: per definition, allow or switch off Markdown tables and charts. When allowed, the agent
   decides while planning which sections earn one. Charts are a small validated spec (column, horizontal bar, line,
   optionally stacked) rendered to SVG on the server, the same on the page and in the PDF.
   **Review**: on a finished report, select text (also inside a table) or use the button on a table or chart to add
   comments, then "Update report". The same agent writes the next version in the same conversation and answers every
   comment; earlier versions stay readable with the comments and replies that led to the next one.
2. **Start** a run. It belongs to the scheduler and the workers, not to your browser: close the tab and come back
   whenever you like.
3. **Follow it**: status, the agent's plan, a timeline of every step (with the worker that did it), sections as they
   are saved, the run's files (its sources and the agent's notes), and the finished report, downloadable as PDF or
   Markdown.
4. **Answer questions**: when the agent needs you, the run shows "Needs your answer". It waits durably, without a
   worker busy, until you answer; then it continues.
5. **See failures**: a failed run shows the error; a run that makes no progress for a while is marked as stalled.
6. **Demo: kill a worker** (with `DEMO_MODE=true`, admins only): the worker that runs the next step exits hard. The
   other worker carries on with that step; nothing finished is redone. The timeline shows "Continued on worker-1".

## Sign-in (optional): Entra ID

Off by default: everyone is one demo user who sees everything. On when `ENTRA_CLIENT_ID` is set:

- Everyone in the tenant can sign in, see every report definition and start runs from it.
- A run belongs to whoever started it: users see (and answer, cancel, delete) only their own runs.
- The app role **Reports.Admin** sees every user's runs (with the owner's name), edits definitions, and may use the
  demo "kill worker" button.

Set it up once per tenant, with `az login` done (it creates the app registration, the role, and a client secret in
`.env`; it never prints the secret, and it's safe to run again):

```bash
scripts/entra-setup.sh admin@<tenant>.onmicrosoft.com     # the user who gets Reports.Admin
```

How it is built (`src/report_writer/auth.py`): the backend signs users in (no tokens in the browser) with the
authorization code flow and PKCE, as a single-tenant confidential client with only `openid profile`. Users are
identified by their Entra object id (`oid`) and tenant (`tid`), never by email. The session is an encrypted, httponly,
SameSite=Lax cookie with an absolute lifetime of `SESSION_HOURS` (8): role changes and removed users take effect
when it ends, at the latest. State-changing requests must come from the app's own origin. Sign-out ends the Entra
session too.

## Run it

Needs [uv](https://docs.astral.sh/uv/), Node.js 26+, Docker, and a model behind an OpenAI-compatible endpoint
(locally the agentgateway on `http://localhost:4000/v1`; see `.env.example`).

```bash
docker compose --profile app up --build   # everything as containers: http://localhost:8306
```

That is PostgreSQL, the Durable Task Scheduler emulator (dashboard http://localhost:54633, task hub
`report-writer`), the app and two workers. A killed worker container restarts by itself.

Or with the app and two workers as processes on this machine (database and scheduler in Docker):

```bash
scripts/run-local.sh        # http://localhost:8306; worker logs in .local/
```

Settings live in `.env` (created from `.env.example` on the first run).

## How it works

```
browser ──► API (FastAPI + React)  ── start / status / answer / cancel ──►  Durable Task Scheduler
              │ reads                                                        │ schedules every model call and
              ▼                                                              ▼ tool call as an activity
          PostgreSQL ◄──── events, sections, report ────  worker-1, worker-2 (the deep agent)
          (app tables + LangGraph checkpoints) ◄──── agent state ────┘
```

- A run keeps one LangGraph thread. Each revision has its own DTS instance, such as `run-x-r2` for version 2.
- The scheduler decides what runs next and re-delivers a step whose worker died. The agent's state (messages,
  plan) is in PostgreSQL, never in the scheduler's payloads.
- The agent is a deep agent **without sub-agents**, limited to its own tools: `write_todos` (the plan),
  `research` (a demo stub), `save_section`, `save_report`, `ask_user` (a LangGraph interrupt).
- Both starts and resumptions respect `MAX_ACTIVE_RUNS` and `MAX_ACTIVE_RUNS_PER_USER`. The app saves your answer
  immediately and gives resumptions priority when a slot opens. Model calls are retried on 429s and timeouts;
  a step is tried at most `MAX_STEP_ATTEMPTS` times, even when it crashes its worker, and a tool call that hangs is
  abandoned after `TOOL_TIMEOUT_SECONDS`. A round that
  takes more than `MAX_RUN_STEPS` steps (a looping agent) fails.
- Each run and its source files become visible together. Duplicate filenames get numbered suffixes.
- If a revision fails or is cancelled, the last saved version opens with its original charts. The unfinished
  draft stays available separately.
- The API refreshes active runs in the background, pausing three seconds between sweeps. The list reads PostgreSQL
  directly. Opening a run also checks its scheduler status immediately.
- If the API stops between saving a queued run and submitting it, it retries with the same instance ID after 30
  seconds when the scheduler has no record and no worker has logged progress.
- While cancellation is pending, the UI shows “Cancelling” and keeps deletion disabled. The scheduler determines
  the final outcome, including when completion wins a race with cancellation.
- The worker saves the report title and summary separately so a later section revision updates the download too.

Which failures are handled, which are still open, and the fixes in
order: [docs/reliability.md](docs/reliability.md). The less obvious parts of how it works:
[docs/implementation-notes.md](docs/implementation-notes.md).
The general pattern behind it, for any app where an agent works in the background and must survive crashes:
[docs/pattern.md](docs/pattern.md).

## Develop

```bash
scripts/run-local.sh --dev  # hot reload on http://localhost:5173
scripts/check.sh            # lint, types, tests: what CI runs
```

`tests/test_durable.py` runs the agent on the real scheduler (emulator) with a scripted model: start, question,
answer, completion. It is skipped when the emulator isn't running (`docker compose up -d dts`). No test calls a real
model. API docs: http://localhost:8306/api/docs

## Azure

dev and prod, each with its own resource group, deployed by GitHub Actions: the infrastructure (`infra/main.bicep`)
and the app (`infra/app.bicep`) separately, dev first, prod after your approval. Container Apps run the web app and
two workers; PostgreSQL Flexible Server, Durable Task Scheduler and Azure OpenAI sit next to them. Everything signs in
with the managed identity, so no keys, passwords or client secrets exist. How it fits together, how to set up an
environment, and how to operate it: [docs/azure.md](docs/azure.md).

### Deleting and recreating an environment

**Running the actions again is not enough.** The identity GitHub signs in to Azure with lives in the environment's
resource group and is deleted with it, and the app's sign-in must trust the new environment's identity. Delete with
the script, not in the portal (the portal leaves names reserved that can block the rebuild):

```bash
scripts/azure-down.sh dev                    # deletes everything, all reports included; can take over half an hour
gh variable set DEPLOY_PROD --body false     # after deleting prod only: the workflows then skip it
```

Recreate it with these four steps, in this order, per environment (`dev` or `prod`):

| Step | From your machine | Or in GitHub |
|---|---|---|
| 1. Resource group, GitHub's access | `scripts/azure-bootstrap.sh dev` | no |
| 2. Infrastructure | `scripts/azure-infra.sh dev` | *Deploy infrastructure* |
| 3. User sign-in | `scripts/azure-entra.sh dev` | no |
| 4. App | `scripts/azure-app.sh dev` | *Deploy app* |

- **Never do step 4 before step 3**: a new environment would be online without sign-in, open to anyone with the URL.
- The workflows deploy dev first, so prod can't be recreated through GitHub while dev doesn't exist.
- The scripts ask for no approval, not even for prod.
- The reports are gone and the web address is new. Until the environment is back, pushes that change the app or the
  infrastructure show a failed deploy: harmless.

## Before production

Not done yet, on purpose (local demo first):

- **Sign-in**: to have someone lose access before their session ends (8 h), shorten `SESSION_HOURS` or add a
  server-side session store with revocation. Manage admins with a group assigned to the role rather than single users.
- **Private networking** on Azure (a VNet and private endpoints): see [docs/azure.md](docs/azure.md).
- **Scaling** each API replica currently runs a status sweep. For large deployments, share that work across replicas
  or elect a single poller.
- **Cleanup**: finished runs keep their DTS history and checkpoints until deleted. Add a job that deletes old runs
  (`DELETE /api/runs/{id}` already purges both).
- **Real research**: `research` is a stub; connect a real source (web search, Azure AI Search, an MCP server).
- **Questions**: a question waits forever. Decide whether it expires, and notify the user (mail, Teams).
- **Versioning**: changing the agent's tools or graph while runs are in flight needs the adapter's `version=` /
  `previous_versions=`.
- **The preview**: `langchain-azure-compute` is in public preview and `deepagents` moves fast. Pin both, and run
  `tests/test_durable.py` on every upgrade.
