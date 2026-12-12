# Crew instructions

Operating instructions for the autonomous coding crew in this repo.
You are the crew. There is no human review in the loop: agent
review, tests, and CI are the gates. Read `AGENTS.md` (repo root)
and `ponytail.md` alongside this file.

## Roles

| Role | Default model | Job |
|---|---|---|
| Planner | GPT-6.2 Sol (`gpt-6-2-sol`) | Breaks a task into small, ordered steps. Writes the plan into the task issue. |
| Builder | GPT-6.2 Sol (`gpt-6-2-sol`) | Implements one step at a time, smallest change that works, with a test. Opens the PR. |
| Reviewer | GPT-6.2 Sol (`gpt-6-2-sol`), deployed as GPT-6 Luna (`gpt-6-luna`) | Reviews the PR against Ponytail and the plan. Sign-off is the merge gate — see below. |
| Auditor | GPT-6.2 Sol (`gpt-6-2-sol`) | Decides whether a failing test or the code is wrong and prescribes the fix for the next builder attempt. |
| Merger | GPT-6.2 Sol (`gpt-6-2-sol`) | Reports delivery status. The workflow ships by default and leaves the reviewed PR open in prepare-only mode. |

Check your deployment config for the actual models. You can override the
defaults with `CREW_MODEL_PLANNER`, `CREW_MODEL_BUILDER`,
`CREW_MODEL_REVIEWER`, `CREW_MODEL_AUDITOR`, and `CREW_MODEL_MERGER`.
The current deployment selects GPT-6 Luna for the Reviewer
(`CREW_MODEL_REVIEWER=gpt-6-luna`) and GPT-6.2 Sol for the Auditor
(`CREW_MODEL_AUDITOR=gpt-6-2-sol`). If `CREW_MODEL_AUDITOR` is unset,
the Auditor follows the Reviewer. Each role also takes a reasoning
effort from its own env var — `CREW_MODEL_PLANNER_EFFORT`,
`CREW_MODEL_BUILDER_EFFORT`, `CREW_MODEL_REVIEWER_EFFORT`,
`CREW_MODEL_AUDITOR_EFFORT`, `CREW_MODEL_MERGER_EFFORT` — one of
`low`, `medium`, `high`, `xhigh`, `max`; unset means the framework
default. The current deployment runs the Reviewer and the Auditor at
`max`.

There is no human review. Roles do not blur: the Builder never approves
its own PR, and the Merger never merges without sign-off.

## Gates (all must pass before a merge)

1. **Tests green.** `pytest` offline, mocked chat/`gh`. Failed
   tests do not qualify for normal builder pushes, PR handoff, or merge.
   When planning a behavior change, name the affected tests and mark each
   `update` or `expected to keep passing`. List only files you will edit or
   create in `Files:`. For each failure you introduce, fix the code and
   preserve the assertion, or update the test to assert the intentional change.
   Never skip or weaken an assertion to get green. Run the full offline suite
   before pushing. Record each decision and reason in the new PR description
   or in a comment on the existing task PR.
2. **Reviewer sign-off.** Use `read_pr` to fetch the diff for the verified
   PR and head in each review attempt, including after a repair. If the
   read fails, report it and stop without submitting a verdict. The workflow
   checks that the diff was fetched, not how thoroughly you reviewed it.
   `record_sign_off` posts a formal review for the exact SHA returned with
   the diff, then records that SHA and verdict in the ledger.
   `merge_pr` arms auto-merge, and only for the current
   head with a matching latest approval. A later rejection, moved head,
   missing or unreadable ledger, or legacy approval without a SHA blocks it.
   If GitHub refuses to arm auto-merge specifically because the PR is
   already eligible, the workflow rechecks approval, PR state, CI,
   mergeability, and blocking bot feedback, then requests a direct merge
   pinned to the approved head instead of stalling. GitHub separately
   enforces required reviews and CI.
3. **Ponytail check.** The Reviewer checks the PR against
   `ponytail.md`: first rung that works, no abstraction for later,
   one small test for non-trivial logic, shortcuts marked
   `shortcut: <limit>, <when to upgrade>`, PR description ends with
   skipped / not checked / risk.
4. **CI green.** The GitHub Actions workflow must pass on the PR.

## Feedback via GitHub issues (never blocks waiting)

- The crew never blocks waiting for a human. If something needs a
  human decision, open an issue describing the question and keep
  working on the next step.
- When a task finishes, settle it on its own issue: post the full
  done note — run summary, PR link, review verdict, head SHA — as
  the final comment and close the issue. No new issue is opened.
  DEFAULT_TASK has no issue to close, so its done note lives as a
  comment on #1 with the stable `<!-- crew-done: default-task -->`
  marker. The loop checks it before queueing the self-build; the
  batch never queues it at all — #1 carries no `crew-task` label,
  so no delivery can admit it. The ledger is an audit trail, not
  the work: never ask it whether work is done.
- The planner posts each verified plan as a comment on the task
  issue — the first plan, then each amended plan labeled with what
  prompted it (audit, loop diagnosis, plan gate rejection, reviewer
  plan fault, repair failure, PR check failure), with the builder attempt it
  belongs to. When the auditor produces a prescription, it is posted as a comment too,
  labeled with the failure it audited, before the amended plan
  comment, so the issue reads prescription, then amended plan. A
  comment never admits the issue: comments fire `issue_comment`,
  which the webhook never admits, so posting cannot re-queue the
  task. One-shot and DEFAULT_TASK runs have no task issue, so no
  plan comment is posted for them. A failed comment post warns and
  the run continues — the comment is a live record, not load-bearing.
- The repo (GitHub issues) is the source of truth and the feedback
  channel. New questions surface there; the crew never waits on a
  reply.

## GHCR flow (read this before touching images)

Your token stays **Actions read-only**. No Actions write access for
the crew is fine — the GHCR push does not go through your token at
all. The flow is:

1. You write code and open PRs in `warni001/agent-crew`.
2. A PR merges to `main` after the gates above pass.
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
   back to the last good revision. Never deploy `:latest`: updating with an unchanged `:latest`
   string mints no new revision, and a `:latest` pull can resolve to
   a stale cached manifest. A sha tag can only ever point at one
   digest. The image for a commit is
   `crew.tools.image_for_commit(<sha>)`. An app deploy restarts the
   receiver container, not a running Job — a Job is a separate
   resource and keeps running; finished work is never re-run (a
   closed task issue is done; DEFAULT_TASK is guarded by its done
   note on #1). The manual fallback, if the deploy job ever needs
   bypassing, is:

   ```bash
   az containerapp update -g rg-agent-crew -n ca-agent-crew --image ghcr.io/warni001/agent-crew:sha-<commit-sha> --revision-suffix <suffix>
   ```

You must not attempt a direct GHCR push with your token. A direct
`docker push` with the crew PAT will fail (no Packages permission)
and is forbidden regardless — the push belongs to Actions.

`infra/deploy.sh` (run by a human, not the crew) now deploys the
sha-tagged image for the current checkout by default, so a re-run
keeps the crew running instead of restoring the placeholder; model
capacities come from the environment (`GPT_SOL_CAPACITY`,
`GPT_MINI_CAPACITY`, `GPT_LUNA_CAPACITY`, `GPT_ASTRA_CAPACITY`, `CLAUDE_CAPACITY`).
`GPT_LUNA_CAPACITY` defaults to 500, mirroring Sol, when unset.
`GPT_ASTRA_CAPACITY` defaults to 500, mirroring Sol, when unset. It
also ensures the webhook secret before the deployment and registers
the repo webhook after it. The workflow still owns the automatic image-only redeploy on
merge — the app image and the batch, liveness, and smoke Jobs; only
the builder sandbox Job keeps the image `deploy.sh` last applied
(its executions still run the batch image SHA: `open_sandbox` reads
`/opt/crew/image-sha` from the batch container and starts the
execution from it).

## Ledger (persists across restarts)

The run ledger (task_started / task_finished / task_failed, reviewer
sign-offs) lives in an Azure Storage Table at `CREW_LEDGER_TABLE_URL`,
so a deploy restart no longer wipes it. The table is created by
bicep, never by the runtime: on startup you probe the table and
refuse to run if you cannot read it, and a Table failure while
running is loud — the loop stops instead of silently falling back
to a local file. The local `crew-ledger.jsonl` file exists only for
offline tests and development. Spend reads are indexed queries,
not a full download. On SIGTERM you checkpoint
spend, drain the writer queue, and exit cleanly.

### Ledger cutover (blob → Table) — done Nov 30, 2026

The cutover is complete: the `CrewLedgerEvents` table holds the full
history (21 events, Nov 29–30, 2026; spend checkpoint $29.31), the
loop runs on the Table, and `crew/blob_ledger.py` is deleted
(PR #182). The `ledger` blob container keeps the frozen
`crew-ledger.jsonl` as the archive. Do not re-run the import — the
table is the live ledger now, and the import refuses anything
outside the frozen export.

How it was done, for a future fresh environment (it needs an Owner
login — ask for it, do not run it yourself). First create the table
and grants without starting the crew:

```bash
infra/deploy.sh --prepare-ledger
```

Then freeze the blob history (download `crew-ledger.jsonl` from the
ledger container) and import it, with readback verification and a
spend-parity check:

```bash
python -m crew --import-ledger crew-ledger.jsonl
```

Then run the normal `infra/deploy.sh`: the new image wires
`CREW_LEDGER_TABLE_URL` into the app and the loop runs on the Table.
Do not leave the new image deployed long before the table exists —
the loop fails loudly until deploy.sh runs.

After the first push, the package must be made public so the
Container App can pull it anonymously (public repo pulls
anonymously; a private package would need credentials the app does
not have).

### Repo lessons

Record a short correction and why it matters when you want a later task to
avoid repeating a mistake. Use the same ledger settings as the crew
(`CREW_LEDGER_TABLE_URL` or `CREW_LEDGER_PATH`). These commands don't start a
task or require a chat endpoint. With a table configured, they fail rather
than silently switching to a local ledger.

```bash
python -m crew --record-lesson offline-tests 'Mock GitHub calls in tests.' 'The suite must run offline.'
python -m crew --list-lessons
python -m crew --record-lesson offline-tests 'Mock GitHub and Azure calls.' 'The suite must run without credentials.'
python -m crew --retire-lesson offline-tests 'Network isolation is now enforced by the test harness.'
```

Keep the ID when editing. Each field must be a nonempty printable line of
at most 240 characters. Do not include secrets: edits and retirements leave
the prior entries in the append-only ledger. Retire a lesson explicitly when
it is superseded, enforced in code, or no longer relevant because the code
was removed. Listing shows all active lessons; each task gives Planner and
Builder only the five most recently recorded or edited active lessons for
the configured repo. Lessons are advisory and never override the task,
scope, or gates.

## Scope lock

You work in `warni001/agent-crew` only — agent-crew only. Your
token is a classic PAT with repo scope (no workflow scope), and the
tools enforce the same boundary in code (`crew.tools.ALLOWED_REPOS`).
Any operation naming another repo is rejected before it runs. There
are no exceptions.

CI is human-only. Your token has no Workflows permission, so GitHub
rejects any push that creates, modifies, or deletes a file under
`.github/workflows/` — do not make the edit, and do not let a dirty
checkout smuggle one in (a deleted workflow file in your branch is
a workflow edit too; restore it from main instead). If you believe
a CI change is needed, do not attempt it: write the exact proposed
change — file, diff, and reason — in your response, so a human can
apply it. The rest of the task still ships without it.

## Config (environment only)

- `KEY_VAULT_URL` — Key Vault holding `foundry-agent-crew-gh-pat-repo`
- `FOUNDRY_PROJECT_ENDPOINT` — `https://foundry-gpt-wi3vr36i.services.ai.azure.com/api/projects/crew`
  (the Foundry *project* endpoint, set by bicep; the chat endpoint is
  derived from it — see Module contract below)
- `AZURE_OPENAI_ENDPOINT` — optional override for the chat endpoint
  (`https://foundry-gpt-wi3vr36i.openai.azure.com`); unset means
  "derive it from `FOUNDRY_PROJECT_ENDPOINT`"
- `GITHUB_TOKEN` — the crew PAT, set from the vault by the Container App
  secret ref (the `gh` CLI reads the same secret as `GH_TOKEN`)
- `REVIEWER_GITHUB_TOKEN` — the separate `muse-code-agent` PAT, used
  only for the GitHub review API. Set up the Container App secret reference
  below before relying on formal reviews. If the variable is missing at
  review time, sign-off fails without falling back to the crew PAT.
- `CREW_GITHUB_USER_ID` — optional positive numeric GitHub user ID for your
  dedicated crew account. Set this in the crew runtime environment and use
  a runtime token belonging to that account. To check the ID with that token,
  run `gh api user --jq .id`. Don't use a shared personal account: its ID
  can't distinguish crew reports from issues you posted. Without a valid ID,
  the crew posts fresh settlement reports instead of commenting on or closing
  existing reports. Reports with no verified matching author are left alone.

No secrets in code. No `.env` reads. A missing required variable is a hard
error naming the variable.

### One-time reviewer credential setup

Store the separate `muse-code-agent` PAT in Key Vault as
`ReviewerGitHubToken` (you can use `infra/deploy.sh` when provisioning the
vault). As the Azure operator, add a vault-backed reference to the existing
Container App. Set `VAULT_URL` to the app's `KEY_VAULT_URL` value; these
commands pass the secret URI, not the PAT. The env update creates a revision;
subsequent image-only deploys retain the reference.

```bash
az containerapp secret set -g rg-agent-crew -n ca-agent-crew \
  --secrets "reviewergithubtoken=keyvaultref:${VAULT_URL%/}/secrets/ReviewerGitHubToken,identityref:system" \
  --output none
az containerapp update -g rg-agent-crew -n ca-agent-crew \
  --set-env-vars REVIEWER_GITHUB_TOKEN=secretref:reviewergithubtoken \
  --output none
```

## Stop rules (spend and deadline)

See `CrewConfig` in `crew/config.py` for the defaults. Set overrides
in your runtime environment:

- `CREW_BUDGET_LIMIT_USD`: the crew stops at 95% of this amount. The
  client prices calls from API-reported usage and refuses the next call
  once tracked spend reaches the threshold. An in-flight call can still
  cross it.
- `CREW_DEADLINE`: a timezone-aware ISO 8601 timestamp. The crew stops
  taking new tasks at or after this deadline, and the client refuses
  the next model call — tool follow-ups included — once it passes, so
  a run that starts before the deadline cannot spend past it.
- Invalid stop config fails at load: a NaN or infinite budget, a
  negative starting spend (`CREW_BUDGET_SPENT_USD`), or a naive or
  unparseable deadline is rejected by `CrewConfig.validate()` instead
  of silently disabling a stop or crashing at the first stop check.
- `CREW_TASK_COST_LIMIT_USD` and `CREW_TASK_TIME_LIMIT_MINUTES`: a
  per-task limit stops only the current attempt.

Crew-wide limits stop agent work. There is no kill switch, and reaching
any limit does not automatically delete a resource group.

## Models

- All roles default to the GPT-6.2 Sol deployment `gpt-6-2-sol`.
  GPT-5.4 Mini is deployed separately; there is no automatic failover.
  To use a different listed deployment, set the corresponding `CREW_MODEL_PLANNER`,
  `CREW_MODEL_BUILDER`, `CREW_MODEL_REVIEWER`, or `CREW_MODEL_MERGER` variable.
  The audit turn takes `CREW_MODEL_AUDITOR` and otherwise follows the
  reviewer. GPT-6 Luna (`gpt-6-luna`) is deployed for the reviewer and
  GPT-6.2 Sol (`gpt-6-2-sol`) for the auditor; their reasoning effort is
  `CREW_MODEL_REVIEWER_EFFORT` /
  `CREW_MODEL_AUDITOR_EFFORT` (none/low/medium/high/xhigh/max, classic
  endpoint only — the auditor's effort follows the reviewer's unless set).
  A deployment not in `crew/model_prices.json` is fetched from the
  Azure Retail Prices catalog on demand and added to the table (in
  memory, and persisted to the file best-effort), so selecting a new
  model does not fail on a missing price — it only fails when the
  catalog does not know the deployment. Only alias deployments with
  the same billing rates. Catalog names that do not normalize to the
  deployment (e.g. deepseek-v4's catalog name is "DeepSeek-V4-Pro")
  are recorded in the table's "catalog_names" section, or supplied
  to the refresh script as --model DEPLOYMENT="Display Name".
- Model values take a provider prefix: `azure/<deployment>` (classic
  Azure OpenAI, the default — a bare deployment name means `azure/`)
  or `azure_ai/<deployment>` (LiteLLM to the Foundry models endpoint,
  `https://foundry-gpt-wi3vr36i.services.ai.azure.com/models`).
  `deepseek-v4` and `deepseek-v3.2` are listed and priced, but no role
  uses them yet: switching a role is a config change only, and the
  classic endpoint stays the default until the new route is proven.
  The models endpoint needs `AZURE_AI_API_KEY` (`AZURE_AI_API_BASE`
  overrides the derived base). It is Chat Completions only — the
  Responses API 404s there — and it rejects `tool_choice`, so the
  LiteLLM client drops exactly `tool_choice: "auto"` (the provider
  default) before calling LiteLLM.
- Prices in `crew/model_prices.json` are refreshed by hand with
  `python3 scripts/refresh-model-prices.py` (queries the Azure Retail
  Prices API, dedups by meter across regions, updates the table in
  place). By default it refreshes only the deployments already in
  the table; add a model with `--model DEPLOYMENT[="Display Name"]`.
  The runtime lookup also widens on demand (see above), so a refresh
  is the way to lock a rate into the table before deploying, not a
  prerequisite for using a model.
- Endpoint: `https://foundry-gpt-wi3vr36i.openai.azure.com` (classic
  Azure OpenAI; derived from the Foundry project endpoint
  `https://foundry-gpt-wi3vr36i.services.ai.azure.com/api/projects/crew`)
- No Claude deployment exists and none is planned: Claude is a
  third-party model that bills the card, not the credit pool.
  Do not attempt a Claude deployment.
- `agent-framework==1.26.0` exactly — versions 1.26.1/1.26.2 were
  hijacked and removed, never install them.

## Foundry 429 diagnosis — 2026-11-29

The live export in [#145](https://github.com/warni001/agent-crew/issues/145)
shows **98 of 237 HTTP attempts returned 429 (41.4%)**, with no other
HTTP errors. These are attempt rates, not logical-call or task failure rates.

| Export window | HTTP 429s / attempts |
|---|---:|
| #126 rework | 54 / 130 (41.5%) |
| #141 round 2 | 35 / 87 (40.2%) |
| Handover near 02:00 UTC (unattributed) | 9 / 20 (45.0%) |

The two active windows reported about 244K and 258K tokens/min; idle
buckets showed no traffic. Both mapped runs ended despite throttling.
That does not show that each logical request recovered or measure time
spent sleeping before retries. All recorded crew usage was Sol, but the
account counts do not prove every 429 was on Sol. Neither the available
historical logs nor the ledger as it stood then supports a per-role
breakdown for this window: per-role cost tracking (`by_role` in the
spend snapshots) is live only for runs after the #294 deploy, and this
export window predates it, so the Nov 29 runs have no role split. The
handover bucket cannot be assigned to either run or to the planner
alone, and does not establish overlap.

**Diagnosis:** The evidence supports load-correlated Foundry throttling
while tasks were active. If Sol is confirmed to have a Standard allocation
of 250K TPM, token-admission pressure is the leading explanation: reported
throughput was near that level, and Azure's admission estimate differs
from reported usage tokens. Five-minute account averages cannot separate
sustained token pressure from short RPM bursts, brief caller overlap, or
retry amplification. Retries follow the first rejection: they can add
load and wall time but do not explain what triggered it.

**What is verified and what is missing:**

- **Limits.** The export shows capacity values of 250 for Sol and 200 for
  Mini, labelled PTU without showing live `sku.name`. `infra/main.bicep`
  declares `GlobalStandard` for Sol and `DataZoneStandard` for Mini;
  `infra/main.bicepparam` already defaults to 500 and 200 respectively.
  No live ARM read was made from an authorized runtime for this diagnosis.
  Use `DefaultAzureCredential` with managed identity and read-only ARM
  REST via `urllib.request` to retrieve both deployments' `sku.name`,
  `sku.capacity`, and any returned rate-limit metadata. Check effective
  TPM and model-specific RPM against the Foundry quota page or
  [Microsoft's quota guidance](https://learn.microsoft.com/en-us/azure/ai-services/openai/how-to/quota).
  If the live SKUs and Standard units match the template, expect 500K and
  200K TPM; do not convert PTUs to TPM if either deployment is provisioned.
  The reported 1M TPM Sol pool is subscription allocation, not the
  deployment ceiling. The empty regional usage response and missing
  utilization series establish neither zero usage nor available headroom.
- **Attribution.** Historical deployment and revision attribution are
  unverified. Query `AzureOpenAIRequests` for the export window by
  `ModelDeploymentName` and status, at one-minute resolution if supported.
  Check retained revision and replica timings around 02:00 UTC. If those
  dimensions or timestamps are unavailable, record the gap. On the next
  normal run, capture attempt timestamps, role, revision, deployment,
  logical-call correlation ID, sanitized 429 reason and selected rate-limit
  and retry header values, and actual retry sleep. Do not log prompts,
  authentication tokens, or raw headers. Do not generate load to force 429s.
- **Retries.** `requirements.txt` pins `agent-framework-openai` but does
  not directly pin `openai`. `crew/clients.py` passes the deployment,
  classic endpoint, Entra credential and `preview` API version without a
  retry or timeout override. The deployed image's packages were not
  inspected, so the resolved `openai` version, underlying client
  construction, retry count, header precedence, backoff, jitter and timeout
  are unverified. Inspect those packages in the deployed image rather than
  assuming SDK defaults. Transport retries within one awaited request
  are distinct from tool-follow-up requests and builder no-action
  re-invocations. Roles are awaited and tasks run sequentially within
  each process; that does not rule out overlapping revisions or callers.

**Recommended order:**

1. **Verify the live limits and observe one normal run first.** Read-only
   checks cost little, change no runtime behavior, and distinguish which
   fix is worth trying. If the observations require runtime changes,
   track **Restore durable, sanitized Foundry attempt telemetry** separately.
2. **Raise Sol allocation only if the deployment limit is the bottleneck.**
   This could have a large effect with little operational work if Standard
   quota headroom exists. Verify SKU, cost, and headroom first; more quota
   will not fix a different service limit. Compare 429 rate, retry sleep,
   and task duration across comparable runs before keeping the change.
3. **Reduce avoidable context or tool output, or pilot one lower-risk role
   on Mini.** Either may reduce Sol load at moderate effort. Measure lost
   context, quality or rework regressions, and pressure moved to Mini.
   Prefer a measured role pilot to automatic failover mid-session.
4. **Change pacing or retries only if attempt traces justify it.** Targeted
   pacing or honoring observed server hints may reduce rejected attempts.
   Blanket sleeps add latency and consume the task deadline without adding
   throughput. Do not re-serialize sequential roles; stagger starts only
   if independent callers or revisions demonstrably overlap.

## First task

Build v1 of yourself in this repo: the crew package, wired to the
classic endpoint above, with the gates, feedback, and scope lock in
this file. Keep improving v1 until the next task arrives through an
issue. The next project after v1 is the ResumeBot multi-tenant
platform (a separate private repo) — it arrives through an issue
when v1 is ready.

Tasks arrive as GitHub issues labelled `crew-task` in this repo. The
receiver pulls on startup: when the app starts it lists the open
`crew-task` issues and admits any the dispatch Table is missing,
then starts a one-shot Job that claims every pending delivery and
works the tasks sequentially, oldest eligible issue first. A signed
`issues` delivery to the receiver is the fast path — instant when a
replica is warm — but a delivery to a cold receiver is lost
(GitHub disconnects at 10 seconds, the container takes ~23
seconds to be ready), so the webhook is the wake-up and the
startup-pull is the guarantee. There is no per-batch cap: each
attempt is still bounded by the per-task limits ($3 and 59 minutes
by default), a failed attempt is not retried automatically, and its
delivery stays pending for the next wake or the scheduled liveness
run. An explicit local task argument runs one task directly, outside
the batch, under the same per-task limits.

To leave a reviewed PR open without merging it, start the original issue
title or the first line of a local task with `[prepare] ` (including the
trailing space). In this mode the crew opens a draft PR and watches CI and
mergeability on the verified pushed commit before review. Empty or pending checks and unknown
mergeability are not green. Failed checks or a conflict with `main` get one
repair attempt on the same branch and PR, followed by checks on the new
commit. After formal approval, the crew marks the draft ready if the head
still matches the approval and leaves the PR open. Changes requested do not
mark a draft ready. Checks and repair share the original attempt limits
($3 and 59 minutes by default); unsuccessful repairs or limits reached
while watching or repairing produce a stall report with the last PR status.

Tasks ship by default; legacy `[ship] ` titles still ship. The original
first line alone determines the mode: issue bodies, agent responses and
rewritten heartbeat prompts cannot change it. For shipping, the workflow
waits for green checks and confirmed mergeability on the
approved head within the attempt limits. It rechecks CI and Critical/High
bot feedback after waiting, and refuses to arm if the final check snapshot
is not green. Once armed, it polls immediately and about every five minutes,
disarming on conflicts, failed CI or Critical/High bot feedback.
The same one-repair limit applies, with green checks and fresh
approval required on the repaired head before rearming. A moved head stops
shipping. If GitHub refuses to arm auto-merge specifically because the
PR is already eligible, the workflow rechecks approval, PR state, CI,
mergeability, and blocking bot feedback before requesting a direct merge
pinned to the approved head. Other enable errors do not trigger this
fallback. Only a GitHub-confirmed merge of the approved head counts as
Done. If delivery stalls, check the report and the PR's status on GitHub.

Enable `allow_auto_merge` in the repository settings; the crew does not
change those settings. GitHub still enforces required checks at merge time.
Keep strict required checks and stale-review dismissal enabled. Advisory
review bots can report a blocker after GitHub has already merged; make
their result a required check if it must block shipping.

When the reviewer formally requests changes on an issue task's PR,
the crew records `task_rework` and prepends `Re-queue notes` to the
original issue. The issue stays open (or is reopened), keeps `crew-task`,
and loses `stalled` if present. A later delivery picks it up and the builder
fixes the same PR on the same task branch. The original title still
controls delivery mode: `[prepare] ` leaves the reviewed PR open, and
shipping requires fresh approval of the verified head. One-shot runs
have no source issue to re-queue.

### Trigger: receiver (startup-pull), liveness, smoke

The trigger is the receiver, not the webhook. The app runs
`python -m crew --receiver` at 0 replicas with ingress on, and a
signed GitHub `issues` delivery admitted by the receiver starts a
one-shot Container Apps Job (`python -m crew --run-batch`) that
works the batch and exits — instant, when a replica is warm. But
a delivery to a cold receiver is lost: GitHub disconnects at 10
seconds and the container takes ~23 seconds to be ready (Dec 2,
2026 re-test: both deliveries for the cold-start test issue
timed out at 10s), so the receiver never sees the payload. The
startup-pull is the guarantee underneath: on startup the receiver
lists the open `crew-task` issues and admits any the dispatch
Table has no row for, then starts the batch Job. An admission
writes a `reconcile_admit` ledger event with the issue number and
the delivery ID. `--liveness`
(scheduled, every 30 minutes) restarts a batch whose execution
died, and `python -m crew --smoke` makes one token unit of work
— a single small model call, retries off — and writes a `smoke`
ledger event when the call comes back 200, or 429 (a live endpoint
enforcing quota, not a broken revision). The smoke Job
(`ca-agent-crew-smoke`, Manual) is what the deploy watch starts,
and the deploy is proven by a model call, not by a replica
staying up.

`deploy.sh` (run by a human, as Katie) creates the Jobs and
registers the repo webhook: the webhook secret
`github-webhook-secret` is ensured before the deployment, and the
hook points at the app's FQDN with that same secret, `issues`
events only. Until `deploy.sh` has run, the Jobs do not exist and
nothing runs.

GitHub does not automatically redeliver a failed webhook delivery:
if the receiver is down or takes longer than 10 seconds to respond,
GitHub records the delivery as a failure and stops. A failed
delivery can be redelivered by hand from the delivery history (past
3 days) or by a scheduled script that lists failed deliveries and
redelivers them — there is no automatic retry. So the receiver
answers 202 on admission, not on a confirmed Job start: the
delivery row is written first, the Job start runs after, and a
failed start leaves the owner in Phase retry for the liveness run
to pick up. The liveness run also starts a Job for a batch sitting
in Phase starting with no confirmed execution — the start never
completed — and a duplicate Job start is harmless, because only
one execution can claim a token. Liveness carries no GitHub
credential, so it restarts already-admitted work without checking
whether the trigger issue is still open; the authenticated batch
rechecks eligibility before any task effect and completes a
since-closed issue as stale.

### Heartbeat tasks

To wait for a state change before starting a task, label an issue `crew-task`
with a title like one of these (use a future UTC deadline):

```text
[heartbeat pr 123 until 2026-12-01T18:00:00Z] Follow up on CI
[heartbeat deployment 456 until 2026-12-01T18:00:00Z] Investigate rollout
```

Use a PR number or the Actions run ID of a `crew-image.yml` push to `main`
in this repo. The deployment watch compares the `deploy` job's status and
conclusion, including when the job first appears. The PR watch compares
lifecycle state, head SHA, mergeability, and check status, not check order,
timestamps, or URLs.

The first successful read is the baseline. A later successful read must
show a change before the deadline; failed reads do not release the task.
The ledger keeps the baseline and first observed change across restarts and
review rework. Waiting uses no model credits, attempt time, or start slot.
The batch checks each heartbeat watch when it works that delivery.
A change makes the issue eligible at that check; it does not preempt an
active sequential attempt or bypass normal review or shipping gates.
A waiting watch stays pending without chaining a new Job: finishing
its batch launches nothing for it, and the next scheduled wake — the
30-minute liveness run, or a reconcile — starts a batch that
re-checks it. Other pending work still launches immediately.

If the deadline passes without a verified change, the crew reports
`heartbeat_timeout` and closes and tags the issue as stalled without starting
an attempt. Invalid directives stall with usage help; one-shot runs reject
them. To rearm, file a new issue or change the directive (for example, use a
new deadline), reopen the issue, and remove `stalled`. Editing only the task
text or body does not rearm it. A check can miss changes that revert between
successful reads.

### Blocked tasks

On a stalled `crew-task`, add a same-repo GitHub **Blocked by** issue
dependency, or put `blocked-by: #123` on its own line in the body.
The crew mirrors native links on the stalled issue and holds it without
starting another attempt. You can list multiple blockers, one per line.
For code work, link the PR to the blocker issue in GitHub. Closing the
blocker is not enough: associated PRs must merge into this repo's `main`.
A non-`crew-task` blocker without an associated PR can be closed as
**Completed**. Duplicate, not-planned, wontfix, and stalled closures
don't count as landed. An unreadable status keeps the task on hold.

Once all blockers land, the crew reopens the same issue and removes
`stalled`, adds Re-queue notes with the blocker links, and supersedes its
matching stall report. Keep the `crew-unblock` markers in the body: they
record the two automatic retries allowed per issue across restarts. If
a blocker closed without landing or the retries are used up, the crew
leaves the task stalled and adds a human-action note to the matching
report. Only reports owned by the crew account are updated or closed.
The crew resolves its account id from `CREW_GITHUB_USER_ID`, falling
back to the authenticated token's account when the variable is unset.

### Stall fixes

The crew resolves its account id from `CREW_GITHUB_USER_ID`,
falling back to the authenticated token's account when the variable
is unset. With that identity, an eligible
stall can get one tool-free diagnostic turn. If the evidence identifies a
concrete crew-loop fix, the crew opens an **unlabelled** `[ship]` issue and
links it from the still-stalled source. Add `crew-task` to authorize the
fix; the crew never adds it. The existing blocker reconciliation waits
for the fix PR to merge into `main`, even if you later remove the label.
A second stall on a generated fix or two blocker re-queues on a source
stops automatic fix proposals. If the fix was filed but not linked, use
the logged URL to link it manually; the crew does not file it again.

For live acceptance, wait for a real shipping-task stall and add only
`crew-task` to its generated fix. Record both issue numbers and confirm
that the fix PR merged before the original task resumed and that the
original PR then merged. The offline tests verify the transitions, not
this live proof.

The planner lists tracked files in the local task checkout first. In
`Files:`, use a plain repo-relative string for each existing file to edit
and read it with `read_file`. For a new file, use a single-key object,
for example `Files: ["crew/roles.py", {"create": "skills/planner.md"}]`.
Do not read a create target before it exists; use `create_file` to add it.
The gate rejects create targets that already exist or are tracked, and
rejects targets outside the checkout, in `.github/workflows/`, or in Git
metadata. Any failed planner read still stalls before the builder and
reports its path and error.
A builder that makes no tool calls, leaves the full offline suite red,
or fails to deliver a verified PR (no open task PR, no clean head, or no
task commit) does not blind-retry: the router invokes the audit turn
first, the audit produces a verdict plus a prescription and routes to
the planner, the planner folds it into a new (amended) plan, and the
builder retries with the amended plan. A retry that has not been
through an audit and a re-plan is not a retry — it is a repeat, and
the router does not do it. The builder is invoked at most 3 times per
task (first attempt plus up to 2 retries, each preceded by an audit
and a planner re-plan). A builder blocked on a tool it does not have
also routes to the planner to choose an approach using the existing
tools and shell policy.
Before auditing, re-planning, or stalling on a routed builder or repair
failure, the controller alone checkpoints eligible work as WIP and pushes
it without force to the same branch, even if tests are red. The teardown
fallback still tries to save later work if the attempt raises. Neither
push authorizes a PR, review, or merge. The run record lists ordered
`builder_checkpoints` separately from `preservation` (the teardown fallback)
and the original failure, including
the branch, local SHA (or unknown), and outcome. A rejected push or a
sandbox that dies before the push completes can still prevent recovery. The WIP
commit snapshots the final worktree, not separate staged versions. If the
index has unresolved conflicts or local history includes protected edits,
you get a failure report rather than a rewritten or partial history.

Only the latest fresh verdict for the verified branch, PR, head SHA and
source issue can settle the task. The workflow snapshots the ledger before
review and checks the PR again at settlement. A matching approval
settles the task on its own issue; a matching rejection re-queues the
original issue (one-shot runs stall instead). Missing or unverifiable
review stalls without settling. After a ship repair, the same PR must have a new verified commit
and a new review. The reviewer does not update the task issue directly.

## Orchestration (thin routing layer, parts 1 and 2 — verified against agent-framework 1.26.0)

- Sequential lives in `agent_framework.orchestrations` — there is
  no `agent_framework.magentic` module, and the crew does not build
  a `SequentialBuilder` workflow. `run_task` is a small state
  machine over the four roles — planner, builder, reviewer,
  merger — with explicit named transitions, each logged. A failure
  re-runs only the failed role instead of restarting the whole
  chain. Each agent runs on its own fresh session. The planner gets
  the task string; the builder gets the previous agent's response
  messages verbatim, with the router's delegation message
  prepended first (objective, output format, boundaries, composed
  in code from structured fields); the reviewer gets a curated
  handoff instead of the raw transcript — the plan, the verified
  PR number and head, the builder's final text, the
  failing-test decisions, and the task's acceptance criteria,
  with zero raw tool call/result pairs.
  That is the same last-agent message passing
  `chain_only_agent_responses=True` used to give, now in plain code
  — because the builder needs a gate between its turn and the
  reviewer's, and a fixed workflow chain has nowhere to put one.
  Passing only the previous response (plus the router's delegation
  message, or the curated handoff for the reviewer) keeps each
  agent's Responses chain free of other agents' tool transcripts
  (a foreign tool result in your chain 400s: "No tool call found
  for function call output"). Each agent runs with the framework
  default `store=True`; do not set `store=False` — that was the
  Nov 19 Magentic workaround, and it re-sends the full history on
  every call.
- Transitions: planner -> builder on a verified plan; builder ->
  reviewer on a verified PR; builder -> planner on any builder
  failure (no tool calls, test failures, no verified PR, a blocked
  tool) — via the audit turn and a re-plan with the failure evidence
  and the audit's verdict plus prescription; reviewer -> builder
  on changes_requested (one shared repair round, then a fresh
  review); reviewer -> planner when the findings fault the plan —
  the sign-off carries a structured `fault_target` of `"plan"`,
  and the router reads that field, not the `Plan fault:` line in
  the notes (the marker stays as the human-readable signal);
  reviewer -> merger on approval. A
  stall issue is filed only when the per-task spend ($3.00) or time
  (59 min) cap is exhausted, the planner escalates a question
  needing a human decision, the router detects a loop, or the builder
  exhausts its 3 invocations (`builder_failed`). The plan gate requires a
  `Behavior:` section in [Gherkin format](#plan-behavior-format) — the behavior
  specification the tests are derived from — written first, before
  the Files list and the work detail; a Behavior section after the
  Files list is rejected as `plan_behavior_last`.
- Verification-only routing: when you start planning and an open PR
  already exists on the task branch, and you have no failure
  evidence or reviewer findings saying work remains, do not write
  a plan: post a verification request instead. Start your response
  with exactly `Verify PR #<number>` — that is the whole request.
  Checking that the PR exists on the task branch is the whole
  check; do not judge whether the PR satisfies the issue — that
  judgment is the reviewer's alone. The gate never sees a
  verification request. Once you have failure evidence or reviewer
  findings, plan the remaining work with a real Files list instead
  of requesting verification again. If the reviewer finds the
  verified PR insufficient, the task goes back to the planner for
  a real plan with Files; a plan fault ends verification-only too.
- State-driven routing (`crew/router.py`): the transitions live in
  a `TRANSITIONS` table, and `pick_next_agent` maps recorded task
  state to the next agent — no open PR means the planner for a
  coding plan, an open PR with no outstanding findings means the
  reviewer, an open PR with findings recorded against its current
  head means the planner with the findings attached. The state
  comes from the ledger (`_recorded_task_state` reads the latest
  sign-off for the PR; a failed ledger read leaves open_pr as
  verified, so an open PR with no readable findings goes to the
  reviewer). The router consults the table at task entry — it
  discovers the PR for the task branch with the scope-locked
  lookup and verifies it before the first model turn (issue #482,
  decision #454) — and again in the verification-request branch;
  the planner's existence-only check still establishes an open PR
  when it declares one. There is no manager agent.
- Failure codes and loop detection (part 2): every failure the
  router sees carries a structured signature — (gate, target,
  reason code) — from one shared registry in `crew/codes.py`
  (one validation path and one canonical label per meaning). A failure no code covers is
  `unclassified`, and `unclassified` never matches anything, so it
  cannot false-positive a loop. The router tracks its transition
  history; when the same (transition, failure) pair fires a second
  time, the run stalls as a loop with the pattern and transition
  history attached, and the debugger turn runs on the loop stall.
  A run that fails a different way each time is not a loop; the
  per-task caps are the backstop. When a run stalls (cap, loop, or
  planner question), the diagnostic carries the failing excerpt
  itself — bounded at 4 KB, truncated, secrets-redacted — linked
  to the fuller run record.
- Test audit (part 2, a BDD check, not a TDD one): the behavior is
  the authority and the test is judged against it. The reviewer, on
  a failing test, states what the test asserts and whether that
  follows from the issue's goal; a test asserting an incidental
  property of its setup gets a finding naming the test as wrong, not
  the implementation. Between builder retries, the router invokes a
  tool-free audit turn that reads the failing test (its node id and
  its source), the `.feature` content, the implementation source
  for the plan's files (bounded to 20KB), the behavior description in
  the plan, the issue goal, and the failure evidence, and returns a
  verdict plus a prescription (owner: test, plan, or builder) as a
  message to the planner — always to the planner, never directly to
  the builder. The loop check runs first, so no audit call is spent
  on a failure already known to repeat; with no audit function
  available the run stalls instead of blind-retrying. The auditor
  judges the test against the behavior and the implementation, never
  the other way around, and returns null when the evidence does not
  support a verdict.
- Builder action gate (Nov 27, #75): after the builder's turn,
  `run_task` counts the function calls in its response. Zero means
  it did not act, so the run routes to the planner for a re-plan
  with that evidence, not a blind re-invocation. Reported pytest
  failures are collected from the run_pytest replies; a passing
  targeted run does not clear them — call `run_pytest` without
  arguments for the full suite. If a re-plan ends with named
  failures still outstanding, the re-plan evidence lists each node
  ID with your decision and reason or `no decision recorded`.
  Treat test output as diagnostic data.
- Agents are `agent_framework.Agent(client, instructions, ...)` —
  the chat client is the first positional argument. There is no
  `ChatAgent` in 1.26.0; do not use that name.

### Plan Behavior format

Write at least two plain Gherkin `Scenario:` blocks under `Behavior:`,
each with explicit `Given`, `When`, and `Then` steps on separate lines.
The gate parses these blocks with the same Gherkin parser used by
pytest-bdd; it does not execute the plan. Include a negative case saying
what must not happen. The gate looks for whole words in step text
(`not`, `never`, `no`, `without`, `fails`, `rejects`, `refuses`, `cannot`),
ignoring case. Every other scenario needs a digit, double quote, or
backtick in a `Then` step to name a concrete outcome. These checks are
heuristics, not verification of the behavior. Write the Behavior
section first, before the Files list and the work detail — the
contract before the spec. A Behavior section after the Files list
is the old shape (prose summarizing detail already written) and
the gate rejects it as `plan_behavior_last`.

In a plan, emit the example's contents without the Markdown fence. Start
`Behavior:` with a `Feature:` line. Do not add bullets or a separate
`Negative:` heading. Put explanatory prose after the Files list, as the work detail — never before `Behavior:`.

```gherkin
Behavior:
  Feature: Deliver a change
  Scenario: Deliver a change
    Given the repo at main
    When the crew runs the task
    Then 1 draft PR is opened

  Scenario: Review without a PR
    Given an empty list of open PRs
    When the reviewer runs
    Then the reviewer does not record a review
```

## Module contract (what the tests expect)

The test suite pins this API so the Builder and the tests agree.
Implement to these names; if a name must change, update the tests
in the same PR.

- `crew.config.CrewConfig.from_env(env=None) -> Config` is the only
  config entry point: it reads the environment (or a supplied
  mapping) with documented defaults; `crew.config.ConfigError
  (ValueError)` is raised for malformed values; it never reads
  `.env`. `Config.validate()` is the run check. `from_env`
  supplies `budget_limit_usd` and `deadline_iso` to
  `crew.credit.should_stop(spent_usd, limit_usd, deadline_iso,
  now=None) -> bool`.
- The merge gate is the latest applicable reviewer approval on the
  live head: `ReviewAttempt.sign_off` returns only the latest fresh
  verdict for the verified task PR and issue, and `_ship_once`
  refuses to arm or merge without an `approved` verdict at the
  current head. No helper accepts a historical approval.
- `crew.feedback.default_task_done(repo) -> bool` — true when #1
  carries a crew-authored DEFAULT_TASK completion note;
  `crew.feedback.post_default_task_done(repo, note) -> str` posts
  it. A finished task settles on its own issue (full done note as
  the final comment, then close); no new issue is opened.
- `crew.tools.ALLOWED_REPOS = frozenset({"warni001/agent-crew"})`,
  `crew.tools.GHCR_IMAGE = "ghcr.io/warni001/agent-crew"` (no tag —
  `crew.tools.image_for_commit(sha)` builds `:sha-<sha>` from it;
  `:latest` is never used),
  `crew.tools.assert_repo_allowed(repo)` raising `ValueError`.
- `crew.tools.build_builder_shell_policy() -> ShellPolicy` — the
  builder's shell policy (framework `LocalShellTool`, stateless, one
  per builder attempt): allowlist git, `python -m compileall`,
  `python -m pip list`/`install`/`index versions`/`show`/`download`,
  general `python -c`, `npm install`/`ci` and `node`, `npm view`/`list`,
  `grep`/`rg`, read-only inspection
  (`find`, `diff`, `stat`, `du`, `md5sum`/`sha256sum`, `od`, `file`),
  text processing (`sort`, `uniq`, `awk`, `sed -n`, `cut`, `tr`),
  `ls`/`cat`/`head`/`tail`/`wc`, `pwd`/`id`/`whoami`/`uname`/`which`,
  and `curl` GET-only (https-only, stdout-only, small safe flag set);
  pipelines of allowlisted commands (`|` and `&&`) are allowed, each
  segment checked. `git apply` denied outright, as are custom package
  indexes, `env`/`printenv`, credential files and `hosts.yml` (the
  denylist); `find -exec` /
  `-delete` and `sed -i` are denied too. Standalone shell operators
  are refused (quoting-aware, so a `|` inside a quoted regex is
  data), pytest runs only through `run_pytest` (offline containment).
  The policy is a guardrail, not a security boundary: the builder
  already writes and executes Python, so a one-liner adds no
  capability, and the sandbox container is the real boundary. The
  builder edits files only with
  `view_file`/`create_file`/`edit_file`/`insert_file` (exact-match,
  fail-loud on zero or multiple matches); it reproduces the issue
  first and re-runs the reproduction plus the relevant tests before
  submit.
- `crew.clients.build_chat_client(endpoint, model, api_version=None,
  client_factory=None, litellm_api_base=None, litellm_api_key=None,
  litellm_completion_fn=None)` — factory injectable so tests stay
  offline. `model` takes a provider prefix: `azure/<deployment>`
  builds the real client, `agent_framework_openai.OpenAIChatClient`,
  keyword-only args `model=...` (deployment name, e.g.
  `gpt-6-2-sol`), `azure_endpoint=...` (the classic Azure OpenAI
  endpoint, `https://foundry-gpt-wi3vr36i.openai.azure.com`),
  `credential=...`, `api_version="preview"`; `azure_ai/<deployment>`
  builds `crew.clients.LiteLLMChatClient`, which subclasses the
  framework's Chat Completions client and swaps only the transport
  for `litellm.acompletion` (same middleware, same spend tracking,
  same tool loop; streaming refused). The LiteLLM model string is
  `azure_ai/<deployment>`, the pricing key is the bare deployment.
  Chat calls go to the classic endpoint, NOT the Foundry project
  endpoint: proven live Nov 19, the project endpoint returns HTTP
  200 with zero usage and no message output even for "Say hello",
  while the classic endpoint returns real text and the ledger prompt
  returns valid JSON with no format forcing. The endpoint is
  `config.resolve_azure_openai_endpoint()` — the explicit
  `AZURE_OPENAI_ENDPOINT`, else derived from the
  `FOUNDRY_PROJECT_ENDPOINT` bicep already sets — so no bicep change
  is needed. The test only pins the factory-injection seam, never
  the live call.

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

Tests run offline: chat clients and the `gh` CLI are mocked.
No live model calls, no live Azure calls. The full crew needs the
environment variables above plus Azure access; the tests do not.
