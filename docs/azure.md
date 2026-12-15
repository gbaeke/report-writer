# Azure: environments, deployment and who signs in to what

The app runs on Azure in two environments, **dev** and **prod**, each in its own resource group in North Europe, with the
model in Sweden Central.
Each one is deployed in two separate parts:

- **The infrastructure** (`infra/main.bicep`) changes rarely: the database, the scheduler, the model, the registry and
  the Container Apps environment.
- **The app** (`infra/app.bicep`) changes on every release: the web app and the workers, both running the same image.

GitHub Actions deploys both: first to dev, then to prod after you approve it. Scripts in `scripts/` do the actual
work, so a deploy by hand runs exactly what the workflow runs.

No keys, passwords or client secrets exist anywhere. Everything signs in with an Entra ID identity (see "Who signs in
to what"). The only secret is the key that encrypts the session cookie.

## What runs where

One resource group per environment: `rg-report-writer-dev`, `rg-report-writer-prod`. Resource names end in a short
suffix derived from the resource group (`uniqueString`), so `app.bicep` and the scripts find them without being told.

| Resource | Name | Tier (default, both environments) | Where to change it |
|---|---|---|---|
| Container Apps environment | `cae-<suffix>` | Consumption | — |
| Web app (API + UI, and the background sweep) | `report-writer` | 0.5 vCPU, 1 GiB, 1 replica, always on | `infra/env/<env>.app.bicepparam` |
| Workers | `report-writer-worker` | 1 vCPU, 2 GiB, 2 replicas, always on | same |
| PostgreSQL Flexible Server 18 | `pg-<suffix>`, database `report_writer` | Burstable B1ms, 32 GB, 7 days of backups | `infra/env/<env>.infra.bicepparam` |
| Durable Task Scheduler | `dts-<suffix>`, task hub `report-writer` | Consumption (pay per action) | same |
| Azure OpenAI | `oai-report-writer-<suffix>`, deployment `gpt-6-luna` | DataZoneStandard (EU data zone), 50K tokens/min, **in Sweden Central** | same |
| Container Registry | `acr<suffix>` | Basic | — |
| Log Analytics | `log-<suffix>` | pay per GB, 30 days | same |
| Managed identity | `id-<suffix>` | what the apps run as | — |
| Deploy identity | `id-github-deploy` | what GitHub Actions signs in as (created by the bootstrap) | — |

Costs, roughly, for an idle environment: PostgreSQL B1ms is the largest fixed cost (about €15 a month with
storage). The registry is a few euros. The three always-on replicas cost little while idle, because Container Apps
charges an idle rate. The scheduler and the model are paid per use. Use the
[pricing calculator](https://azure.microsoft.com/pricing/calculator/) for real numbers.

**Why these regions.** The apps, PostgreSQL and the scheduler must be in the same region. Saving and loading the
agent's state takes dozens of database round trips per step, so distance adds up fast. The first version had
PostgreSQL in North Europe and the apps in Sweden Central: at 37 ms per round trip, the smallest transaction took
150 ms (now 3 ms) and a report of five sections 3m53s. The same report took 1m15s with everything in one region (and
1 vCPU per worker instead of 0.5). North Europe it is, because Sweden Central had no
capacity for the cheapest PostgreSQL size (B1ms and B2s failed in every zone with `RegionalAllocationFailed`, December
2026). The model is the exception (`modelLocation`): a step makes one model call, which takes seconds anyway, and
Sweden Central has the most models and quota.

The region of everything else is the resource group's, set when `scripts/azure-bootstrap.sh` creates it (`LOCATION`,
default `northeurope`). Resources can't move: another region means a new environment.

**Why the replicas are always on.** The web app runs the background sweep: it refreshes run status from the scheduler,
admits queued runs and runs the watchdog. At zero replicas that would stop. The workers hold a stream open to the
scheduler, and nothing would wake them when work arrives. At least two of them means a crash or a deploy never stops
the work.

**Sizes for real use**, when prod gets real load. In `infra/env/prod.infra.bicepparam`:
- `postgresSku = 'Standard_D2ds_v5'` with `postgresTier = 'GeneralPurpose'`, and longer backups;
- `schedulerSku = 'Dedicated'`;
- a `modelCapacity` large enough for `maxActiveRuns`.

In `prod.app.bicepparam`, more workers.

## Who signs in to what

| Who | To what | How |
|---|---|---|
| Web app and workers | PostgreSQL | An Entra token for the managed identity, fresh for every new connection (`DATABASE_ENTRA_AUTH`, `db.py`). The server allows Entra sign-in only. The identity is a database admin, because it runs the migrations. |
| Web app and workers | Durable Task Scheduler | The managed identity, with the role Durable Task Data Contributor on the task hub (`durable.py`, `dts_options`). |
| Web app and workers | Azure OpenAI | An Entra token for the managed identity, with the role Cognitive Services OpenAI User (`MODEL_ENTRA_AUTH`, `agent.py`). The account has its keys switched off. |
| Web app and workers | Container Registry | The managed identity, with the role AcrPull. |
| Web app | Entra ID, to sign users in | The app registration "Report Writer (env)" trusts the managed identity through a federated credential, so the app proves who it is with an identity token instead of a client secret (`ENTRA_MANAGED_IDENTITY`, `auth.py`). |
| Users | the app | Entra ID sign-in (authorization code flow with PKCE). The role Reports.Admin sees all runs and edits definitions. |
| GitHub Actions | Azure | OIDC. The identity `id-github-deploy` trusts tokens that GitHub issues to this repository's jobs running in the GitHub environment of the same name. It is Owner of that resource group only, because Bicep creates role assignments. It also has AcrPush. |
| You (the admin) | PostgreSQL, the scheduler dashboard | Your Entra account, as a PostgreSQL admin and Durable Task Data Contributor (`adminObjectId` in `main.bicep`). |

**The one secret: `SESSION_SECRET`.** It encrypts the session cookie and is stored as a Container Apps secret on the
web app. `scripts/azure-app.sh` reads the current value and passes it on, so a deploy signs no one out. The first
deploy with sign-in creates it. To rotate it (which signs everyone out), delete it on the web app and deploy again.

**Network: no private endpoints for now.** The database, the scheduler and the model are reachable from the internet,
but every one of them needs an Entra token with a role on it. PostgreSQL's `AllowAzureServices` rule lets in Azure
services from any tenant, and they still need a token. The next step for sensitive data is a VNet for the
Container Apps environment, plus private endpoints for PostgreSQL, the scheduler and OpenAI.

## The deployments

```
push to main ──► CI: scripts/check.sh ──┬─► infrastructure changed? ── deploy-infra: dev ──► [approve] ──► prod
                                        └─► app changed? ───────────── deploy-app: build ─► dev ─► [approve] ─► prod
                                            (after the infrastructure, when both changed)
```

- **`.github/workflows/ci.yml`** runs the checks on every push and pull request. On `main`, once the checks pass, it
  calls the deploys:
  - infrastructure when `infra/main.bicep`, `infra/modules/`, `infra/env/*.infra.bicepparam` or its script changed;
  - the app when `src/`, `frontend/`, `migrations/`, the Dockerfile, the dependencies, `infra/app.bicep` or
    `infra/env/*.app.bicepparam` changed.

  A docs-only commit deploys nothing.
- **`deploy-infra.yml`** runs `scripts/azure-infra.sh dev`, then `prod`.
- **`deploy-app.yml`** builds the image once and saves it as a workflow artifact. Both environments push that same
  image to their own registry and deploy it with `scripts/azure-app.sh`, which waits until `/api/health` answers.
- **Approval.** The GitHub environment `prod` requires a reviewer (you). A prod job waits in the run's summary page
  until you approve it, under *Review deployments*.
- **Run by hand.** In the Actions tab, open *Deploy infrastructure* or *Deploy app* and choose *Run workflow*.
- **Prod jobs are skipped until prod exists.** They run only when the repository variable `DEPLOY_PROD` is `true`,
  which `scripts/azure-bootstrap.sh prod` sets.
- **Both GitHub environments only accept `main`**, so a branch or a pull request can never deploy, or get an Azure
  token.

The image tag is `<UTC time>-<commit>`, and the same tag in both registries. To find what runs where:
`az containerapp show -g rg-report-writer-dev -n report-writer --query properties.template.containers[0].image`.

**Database migrations** run when the app starts, before it takes traffic, under a lock. The startup probe waits up to
two minutes. A migration must therefore work with the old version of the app still running, until the new revision
takes over (add first, remove in a later release).

**Runs in flight during a deploy.** The workers are replaced one by one, and the scheduler hands a step that was cut
off to another worker: runs carry on. The graph and its tools must stay compatible (CLAUDE.md, the durable agent
rules).

**The repository is public, so its workflow logs are too.** The ids the workflows need (subscription, tenant, deploy
identity, your sign-in name) are no credentials, but they are stored as environment *secrets*, because GitHub masks
those in the logs. Never print account details from a script that runs in a workflow.

## Setting up an environment

Run once per environment, signed in with `az login` as someone with Owner on the subscription, and with `gh` signed
in to the repository. The same four steps, in this order, recreate an environment that was deleted.

```bash
scripts/azure-bootstrap.sh prod   # resource group, deploy identity + federated credential, GitHub environment and its ids
scripts/azure-infra.sh prod       # the infrastructure (10 to 15 minutes the first time); WHAT_IF=1 shows the changes only
scripts/azure-entra.sh prod       # the app registration for sign-in; you get Reports.Admin
scripts/azure-app.sh prod         # build and deploy the app (or run the Deploy app workflow)
```

From then on, pushes to `main` keep both environments up to date. The scripts are safe to run again.

`scripts/azure-down.sh <env>` deletes an environment: its resource group with all its data, and its app registration.
It asks you to type the resource group's name first. What to do after that, and why the workflows alone can't bring
it back: README.md, "Deleting and recreating an environment".

## Operating it

```bash
# logs (JSON lines; or Log Analytics: ContainerAppConsoleLogs_CL)
az containerapp logs show -g rg-report-writer-dev -n report-writer --follow
az containerapp logs show -g rg-report-writer-dev -n report-writer-worker --follow

# psql as yourself (an Entra token as the password)
PGPASSWORD=$(az account get-access-token --resource-type oss-rdbms --query accessToken -o tsv) \
  psql "host=$(az deployment group show -g rg-report-writer-dev -n infra --query properties.outputs.postgresHost.value -o tsv) \
  user=$(az ad signed-in-user show --query userPrincipalName -o tsv) dbname=report_writer sslmode=require"
```

The **scheduler dashboard** is `https://dashboard.durabletask.io/?endpoint=<schedulerEndpoint>&taskhub=report-writer`.
`scripts/azure-infra.sh` prints the full address.

**Settings.** The apps' environment variables are set in `infra/app.bicep`. Change them there and deploy, never in the
portal: the next deploy would undo a portal edit. Tunables that differ per environment (replicas, sizes, demo mode,
admission limits) are in `infra/env/<env>.app.bicepparam`. Any other setting from `config.py` can be added to
`sharedEnv` in `app.bicep`.

**The demo crash button** (`DEMO_MODE`) is on in dev and off in prod. A killed worker restarts in its replica; the
scheduler gives its step to the other worker.

**Verified on dev (2026-12-14 and 15)**:
- A report of five sections ran end to end in 1m15s, with every connection signed in by the managed identity and no keys.
- Crash recovery: a killed worker's run continued on the other worker 11 seconds later, and completed.

## Left out on purpose

- **Key Vault.** Nothing needs it: there are no keys, passwords or client secrets, and the session key is a Container
  Apps secret. Add it if secrets for external services arrive (a research API key, for instance), referenced from
  `app.bicep` with the managed identity.
- **Private networking.** See "Network" above.
- **Scaling workers with the load.** The worker count is fixed. A KEDA scaler on the scheduler's backlog could scale
  them, but workers must never go to zero while runs are in flight.
- **Application Insights / OpenTelemetry.** Logs go to Log Analytics. Traces with the run id as
  `gen_ai.conversation.id` are the next step (docs/pattern.md, AD-12).
- **Cleanup of old runs** (checkpoints, finished scheduler instances): see reliability.md.
- **Azure DevOps.** The scripts carry the logic, so moving to Azure Pipelines later changes little:
  - one stage per environment, with an approval check on the prod environment;
  - a workload identity federation service connection instead of the GitHub OIDC trust;
  - the same `scripts/azure-*.sh` calls.

## Troubleshooting

- **The app's revision doesn't start.** `az containerapp revision list -g <rg> -n report-writer -o table`, then the
  logs. Usually a migration or a setting: the startup probe allows two minutes.
- **`The model is unreachable` / 401 from OpenAI.** A new role assignment takes a few minutes to apply. Check that the
  identity has Cognitive Services OpenAI User on the account.
- **Sign-in fails with AADSTS700213 / 70021** (no matching federated identity record): the app registration's federated
  credential must name the managed identity's *principal (object) id*. Run `scripts/azure-entra.sh <env>` again.
- **A deploy job fails at `azure/login`**: the GitHub environment's secrets are missing or stale. Run
  `scripts/azure-bootstrap.sh <env>` again.
- **The first start hangs in the setup of the checkpoint tables** (fixed in `durable._setup_once`, but keep in mind):
  LangGraph creates its indexes `CONCURRENTLY`, and that waits for every running statement. If a process is killed
  in the middle, an index can be left INVALID, and `IF NOT EXISTS` then skips it for good. Check with `select relname
  from pg_index join pg_class on oid = indexrelid where not indisvalid`, then drop it and restart the app.
- **Out of model quota**: `modelCapacity` counts against the subscription's quota per region and deployment type
  (`az cognitiveservices usage list -l swedencentral`).
