# Agent Crew

An autonomous multi-agent coding crew on Microsoft Agent Framework
(`agent-framework` 1.26.0, pinned — never `latest`), running on Azure
and burning the remaining Azure trial credit before it runs out
Dec 26, 2026 — when the credit goes, the work stops; PAYG keeps the
subscription alive only and does not fund continued crew work. No human
review in the loop: agent review, tests, and CI are the gates. The
crew's first task is to build v1 of itself in this repo.

**Status: v1 source is in this repo.** See [`crew/`](crew/) for the
router-driven Planner → Builder → Reviewer → Merger workflow and
GitHub issue loop (a state machine with a Behavior-first BDD plan
gate, verification-only routing for an already-open PR, a delegation
message per handoff, a curated reviewer handoff, a structured
reviewer verdict, a state table that routes by recorded task state,
an audit turn, and loop detection — see
[`docs/architecture.md`](docs/architecture.md)),
[`tests/`](tests/) for offline checks, and
[`docs/crew-instructions.md`](docs/crew-instructions.md) for operating instructions.

Docs and code in this repo address you as "you" — never in the third
person.

## Layout

```
infra/
  main.bicep            Azure resources (Foundry accounts, Container Apps,
                        Key Vault, Log Analytics, ledger storage)
  main.bicepparam       parameter file (reads CLAUDE_* and DEPLOY_SP_OID
                        from the environment)
  deploy.sh             deploy from your Mac (where `az` lives)
scripts/
  crew-diag.sh          container revisions, logs, PRs, issues, token usage
  crew-spend.sh         tracked spend from the Table ledger
  rollback_watch.py     post-deploy health watch: starts the smoke Job
                        against the new revision and rolls back if it
                        cannot prove Foundry works
  v1-probe.py           frozen Nov 19 probe that proved api-version=preview
                        on the /openai/v1 path — Magentic-era, not runnable
```

## Deploy

Prereqs: Azure CLI signed in (`az login`), Bicep (the script installs
it if missing), `gh` authenticated (optional — without it the script
prints the deploy credential for manual copy).

Four things need you before (or right after) the deploy:

1. **Quota.** Check TPM quota in the portal (Foundry → Quotas) for
   `gpt-5.4-mini` in westus3 (Data Zone Standard, 200K TPM) and
   `gpt-6.2-sol` in westus3 (Global Standard, 1M TPM pool, verified
   live Nov 27). Quota is the likeliest deploy
   blocker: a model deployment fails when quota is zero. `deploy.sh`
   runs a warn-only quota pre-check; if a model has no quota, request
   it in the portal, or re-run with `deployModels=false` and add the
   models later.
2. **Claude attestation — not planned, skip this.** The template
   still declares a Claude deployment (`claude-sonnet-5-5` in
   eastus2), but no Claude deployment exists and none is planned:
   Claude is a third-party model that bills the card, not the credit
   pool. With no `CLAUDE_ORGANIZATION_NAME` set, the Claude
   deployment is skipped with a warning, and that is the intended
   state. Do not set the attestation or request Claude quota. (If a
   Claude deployment is ever wanted, it sends an organization name,
   country code, and industry to Anthropic as the marketplace
   attestation, and needs an Enterprise or MCA-E subscription per
   the Anthropic Commercial Terms.)
3. **GitHub token.** Create the crew's classic PAT in the GitHub
   web UI (Settings → Developer settings → Personal access tokens →
   Tokens (classic)) — there is no CLI command for this. Name it
   `foundry-agent-crew-gh-pat-repo`, repo scope, for `agent-crew`
   only. Export it as `GITHUB_CREW_TOKEN` in the environment and `deploy.sh`
   stores it in the Key Vault as `foundry-agent-crew-gh-pat-repo`;
   without it the script warns and skips, and the crew cannot reach
   GitHub until it is stored.
4. **Run the deploy.**
   ```
   ./infra/deploy.sh
   ```
   It creates the resource group first, then the deploy service
   principal `github-agent-crew-deploy` (Contributor on the crew
   resource group; its credential is created once and set as
   `AZURE_DEPLOY_CREDENTIALS` in this repo, and a re-run leaves it
   alone unless rotated with `--rotate-deploy-credential`), then the Bicep deploy.
   Before the Bicep deploy it ensures the GitHub webhook secret
   exists in the Key Vault, and after the deploy it registers the
   repo webhook (issues events only) pointing at the app's ingress
   FQDN. The webhook is the wake-up and the fast path — the receiver
   pulls on startup (the startup-pull) is what guarantees the crew
   runs.
   Re-running is safe for a fresh setup — the deployment is
   incremental. It is also safe against a live crew: `deploy.sh`
   passes the sha-tagged image for the current checkout (or
   `CREW_CONTAINER_IMAGE` if set), so a re-run keeps the crew running
   instead of resetting it to helloworld, and model capacities come
   from the environment (`GPT_SOL_CAPACITY`, `GPT_MINI_CAPACITY`,
   `GPT_LUNA_CAPACITY`, `GPT_ASTRA_CAPACITY`, `CLAUDE_CAPACITY`): set a capacity in the
   environment and re-run
   `deploy.sh` — a capacity raised only live by CLI is reset by the
   next deploy run. `GPT_LUNA_CAPACITY` defaults to 500, mirroring
   Sol, when unset. `GPT_ASTRA_CAPACITY` defaults to 500, mirroring
   Sol, when unset. The placeholder image applies only on a true
   bootstrap (no git checkout, no image override).

## Crew-wide stop rules

See [`CrewConfig`](crew/config.py) for the defaults. To override them,
set `CREW_BUDGET_LIMIT_USD` (USD) or `CREW_DEADLINE` (a timezone-aware
ISO 8601 timestamp) in your runtime environment.

The crew stops agent work when tracked spend reaches 95% of the
configured budget or the configured deadline is reached. Per-task
limits stop only the current attempt. There is no kill switch: neither
kind of limit automatically deletes a resource group or caps your
Azure bill.

## Real-time cost guard

The only guard is the in-code tracker — there is no Azure-side
backstop, so a slow drip over several days is caught only by the
tracker and the deadline.

- **Token counting in the crew.** Every model call
  goes through `CountingChatClient` (`crew/clients.py`), which
  prices the call from the usage the API reports on the response —
  input, cached-input, and output tokens per model — and accumulates
  it in `crew/spend.py`. The running total persists as `spend`
  events in the run ledger, so a restart picks up where the last run
  left off. When the total reaches the stop threshold, the client
  refuses the next call, and the run stops itself. One call can
  still cross the threshold because the client checks spend before
  sending the call.

Each task attempt also has its own tracked model spend limit
(`CREW_TASK_COST_LIMIT_USD`, default `$3.00`) and elapsed time limit
(`CREW_TASK_TIME_LIMIT_MINUTES`, default `59`). Time starts before
branch setup. A limit stops that attempt, not the crew; failure
reporting and the spend checkpoint still run. The model request that
crosses the cost limit can still be billed because usage is reported
after the response. Cancelling a request also does not guarantee that
the provider stops processing or billing it.

Honest limit: the tracker prices calls from API-reported usage, so
it sees spend in minutes, not hours — but it only runs while the
crew runs. It prices usage by configured deployment using the bundled USD
per million token rates in [`crew/model_prices.json`](crew/model_prices.json),
not live Azure Retail Prices or your billing data. A deployment not in the
table is fetched from the Retail Prices catalog on demand and added to it;
only a deployment the catalog does not know is rejected before a model request.
Use `scripts/crew-spend.sh` to read the most recent tracked
spend from the ledger. The script does not read the deployed budget
or deadline settings.

## Compute: Container Apps, not a VM

The crew runs in Azure Container Apps: the app scales
to zero (`minReplicas: 0`, `maxReplicas: 1`), and on startup the
receiver pulls the open `crew-task` issues and admits any the
dispatch Table is missing (the startup-pull). A GitHub webhook
delivery is the fast path — instant when a replica is warm — but
a delivery to a cold receiver is lost (GitHub disconnects at 10
seconds, the container takes ~23 seconds to be ready), so the
webhook wakes the app and the startup-pull guarantees the work
runs. A VM would need a VNet,
NIC, public IP, NSG, SSH keys, patching, and a bootstrap script —
more moving parts, more ways for a first deploy to fail. Container
Apps needs none of that: the environment plus the app, logs in Log
Analytics, and the SystemAssigned identity reads the vault and calls
the models with Entra ID. Cost is ~$0 at idle (scaled to zero; Jobs
bill per execution). The app starts on a public placeholder image
(`mcr.microsoft.com/azuredocs/containerapps-helloworld`); the crew's
own image now ships from GHCR (public repo pulls anonymously).

## Models

| Model | Version | Region | Deployment | Verified against |
|---|---|---|---|---|
| `gpt-5.4-mini` | `2026-03-17` | westus3 | Data Zone Standard | `az cognitiveservices model list`, westus3 (Nov 27) |
| `gpt-6.2-sol` | `2026-11-17` | westus3 | Global Standard | Foundry portal Quotas page + trial deployment provisioned and answered (Nov 27) |
| `claude-sonnet-5-5` | `1` (param) | eastus2 | Global Standard | Claude on Foundry starter kit (Microsoft Learn sample) + Anthropic Foundry guide |

Two Foundry accounts: the GPT account lives in westus3, where
gpt-5.4-mini's 200K TPM Data Zone quota and gpt-6.2-sol's 1M TPM
Global Standard pool (subscription allocation, not the deployment
ceiling) were verified (Nov 27); eastus2 hosts all three Claude
families. Capacity is 200 (thousands of TPM) for the mini
deployment, 500 for the Sol deployment, and 500 for the Luna
deployment (the reviewer's model).

Open questions, flagged in the template rather than guessed:

- **Claude model version.** The starter kit defaults to `1`. The
  portal model card lists the hosting option per version (version 1
  for Anthropic-hosted, version 2 for Azure-hosted, per the Anthropic
  guide). If version `1` lands the Anthropic-hosted variant instead
  of the Azure-hosted one, redeploy with `claudeModelVersion=2`.
- **Claude subscription eligibility.** See the deploy section above.

## Verification status

- `az bicep build` clean on the template. One warning remains:
  BCP037, `modelProviderData` not in the Bicep type for deployments.
  That property is required — it is how the marketplace offer gets
  auto-signed — and Microsoft's own starter kit emits the identical
  warning with the same Bicep version. The property is present in
  the compiled ARM JSON.
- Compiled ARM JSON inspected: all 40 resources present (vault,
  Log Analytics, 2 Foundry accounts, 2 projects, 3 deployments,
  Container Apps environment + app, 4 Jobs, 18 role assignments,
  2 storage accounts + 2 blob containers + ledger table, 2 diagnostic
  settings). The 4 Jobs are batch, builder sandbox, liveness, and
  smoke; the second storage account holds the sandbox mailbox.
- `bash -n` clean on `deploy.sh`.
- The app runs event-driven at 0 replicas with ingress on; both
  Jobs exist; `deploy.sh` registers the repo webhook.
- Model names, versions, and regions checked against Microsoft Learn
  and the Claude on Foundry starter kit (see the table above).
- `agent-framework==1.26.0` resolves cleanly on Python 3.14 (dry-run
  install); the wheel hash matches PyPI. Versions 1.26.1/1.26.2 were
  hijacked and removed — never install them.

## How to run locally

Set up Python 3.14 and install the same dependencies as CI. This step
may need network access to download packages.

```bash
python3.14 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-test.txt
```

Run the tests offline from the repo root. You do not need Azure or GitHub
credentials.

```bash
.venv/bin/python -m pytest
```

Tests run offline: the chat clients and the `gh` CLI are mocked
(`unittest.mock`, see `tests/conftest.py`). No live model calls, no
live Azure calls. The full crew needs `KEY_VAULT_URL`,
`FOUNDRY_PROJECT_ENDPOINT` (the Foundry project endpoint, from which
the classic Azure OpenAI chat endpoint is derived — or set
`AZURE_OPENAI_ENDPOINT` directly), and `GITHUB_TOKEN` from the environment;
the tests do not.

## How the crew starts

With the runtime environment above configured, start the crew from the
repo root with `python -m crew`. Pass a task string to run just that task.

Use a dedicated checkout. Before each attempt, the crew discards
uncommitted tracked changes and non-ignored untracked files, resets local
`main` to the fetched `origin/main`, and verifies a clean checkout before
and after switching to the task branch. Existing task-branch commits are
kept. The default ledger, the configured local ledger, `.env` files, and
`*.local` files are protected. Keep other local secrets outside the
checkout. If preparation fails, no agent runs.

The crew runs in Container App `ca-agent-crew` (see
"Compute" above): the app serves GitHub webhook deliveries at 0
replicas, and on startup the receiver pulls the open `crew-task`
issues and admits any the dispatch Table is missing (the
startup-pull).
On start it loads config from the environment only, reads its token
from Key Vault `kv-agentcrew-wi3vr36i`, and picks up its next task
from GitHub issues in this repo. Roles: Planner (GPT-6.2 Sol) plans,
Builder (GPT-6.2 Sol) implements and opens the PR, Reviewer
(GPT-6 Luna) reviews against Ponytail and signs off, Auditor (GPT-6.2 Sol)
checks builder failures against the planned behavior, and Merger
(GPT-6.2 Sol) reports delivery status. See `docs/crew-instructions.md`
for operating instructions and `ponytail.md` for coding rules.

The first task is building/improving v1 of itself in this repo —
the crew package, the gates, the feedback loop, and the scope lock.
That is project #1. The next project after v1 is the ResumeBot
multi-tenant platform (a separate private repo), arriving through
an issue when v1 is ready.

## Shipping the crew image (GHCR flow)

The crew token stays Actions read-only — that is fine, because the
GHCR push never uses the crew token. The flow is:

1. The crew writes code and opens PRs in `warni001/agent-crew`.
2. Tasks ship by default. Start the issue title or the first line of a local
   task with `[prepare] ` to leave the reviewed PR open. Legacy `[ship] `
   titles still ship. Shipping waits for green checks on the approved head
   before arming auto-merge and for GitHub to confirm the merge before
   reporting Done. GitHub still enforces required checks at merge time.
3. GitHub Actions builds the image and pushes it with
   `GITHUB_TOKEN` (`packages: write`):
   `ghcr.io/warni001/agent-crew:sha-<commit-sha>` — the sha tag only,
   never `:latest`.
4. The Container App is updated to the sha-tagged image automatically:
   the deploy job in `crew-image.yml` waits for CI to pass on the
   commit, verifies the sha-tagged manifest resolves, then updates
   the app with a unique revision suffix — a push to main deploys
   automatically. The new revision cannot report ready at
   scale-to-zero (0 replicas, health None is the steady state), so
   the verify step only checks the revision exists, is active, and
   runs the new image, and the smoke Job in the watch step is the
   proof the new image works — a Succeeded smoke execution plus a
   `smoke` ledger event means healthy, otherwise the watch rolls
   back to the last good revision. On every merge to `main`, the deploy
   job updates the app image and the crew (`ca-agent-crew-job`), liveness
   (`ca-agent-crew-liveness`), and smoke (`ca-agent-crew-smoke`) Jobs.
   Only the builder sandbox Job still keeps the image `deploy.sh` last
   applied. Never deploy `:latest`: updating with an
   unchanged `:latest` string mints no new revision, and a `:latest`
   pull can resolve to a stale cached manifest. A sha tag can only
   ever point at one digest. An app deploy restarts the receiver
   container, not a running Job — a Job is a separate resource and
   keeps running; finished work is never re-run (a closed task issue
   is done; DEFAULT_TASK is guarded by its done note on #1). The manual fallback, if the deploy job ever needs
   bypassing, is:

   ```bash
   az containerapp update -g rg-agent-crew -n ca-agent-crew --image ghcr.io/warni001/agent-crew:sha-<commit-sha> --revision-suffix <suffix>
   ```

The crew must not attempt a direct GHCR push with its token — a
direct `docker push` with the crew PAT will fail (no Packages
permission) and is forbidden regardless. After the first push, the
package must be made public so the Container App can pull it
anonymously.
