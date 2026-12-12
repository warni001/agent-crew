# Agent-crew architecture — three diagrams

These diagrams describe the crew as it runs on main now: the runtime flow, the Azure topology, and the deploy chain. GitHub renders the Mermaid blocks below natively.

## 1. Crew runtime flow

How a task gets from a GitHub issue to a merged PR.

```mermaid
flowchart TD
    GH["GitHub: issues event<br/>webhook 719549977, issues only"]
    RX["Receiver: ca-agent-crew<br/>python -m crew --receiver<br/>ingress :8080, scale 0-1"]
    DISP["Dispatch Table<br/>CrewLedgerEvents, partition 'dispatch'"]
    BATCH["Batch Job<br/>python -m crew --run-batch<br/>one-shot, then exits"]
    ROUTER["Router: _run_task state machine<br/>named, logged transitions<br/>over planner, builder, reviewer, merger"]
    PLAN["Planner - GPT-6.2 Sol<br/>Behavior first: Gherkin Scenario blocks<br/>concrete values + negative case"]
    GATE["Plan gate: verified plan<br/>or re-plan; Behavior after Files<br/>rejected (plan_behavior_last);<br/>a question escalates<br/>to a stall (planner_question)"]
    VER["Verification-only: planner finds<br/>an open PR on the task branch,<br/>posts `Verify PR #n` instead of a plan;<br/>router sends it straight to review"]
    DELEG["Delegation message: router composes<br/>one per handoff, in code — objective,<br/>output format, boundaries — and<br/>prepends it to the next role's input"]
    BUILD["Builder - GPT-6.2 Sol<br/>sandboxed (diagram 2)<br/>implements, tests, opens the PR<br/>at most 3 invocations"]
    AUDIT["Audit turn - tool-free<br/>planner's model, strict JSON<br/>verdict + prescription<br/>always routes to the planner"]
    LOOP["Loop detection: same<br/>(transition, failure) twice<br/>stalls as task_loop_detected"]
    REV["Reviewer - GPT-6 Luna, max effort<br/>Ponytail check; sign-off is the merge gate<br/>curated handoff, no raw transcript<br/>fault_target plan routes to planner"]
    MERG["Merger - GPT-6.2 Sol<br/>ships by default (auto-merge)<br/>already-eligible PRs merge direct<br/>pinned to the approved head"]
    PR["PR merged, done note on the issue,<br/>issue closed"]
    PRES["Per-failure push + settle-time preserve<br/>WIP commit + push, so a stalled<br/>run's branch survives"]
    COM["Plan + audit-prescription comments<br/>posted on the task issue (#295)"]
    LIVE["Liveness Job, every 30 min<br/>crew --liveness: rescues stuck<br/>batches, re-checks parked<br/>heartbeat watches, never<br/>admits new work"]
    COLD["Cold receiver: GitHub gives up at 10s,<br/>container takes ~23s to be ready -<br/>the payload is lost"]
    PULL["Startup-pull: on wake, the receiver lists<br/>open crew-task issues and admits any<br/>the dispatch Table is missing"]
    STATE["State table: crew/router.py<br/>TRANSITIONS + pick_next_agent<br/>no open PR -> planner;<br/>open PR, no findings -> reviewer;<br/>findings at the head -> planner"]

    GH --> RX
    RX --> DISP
    DISP --> BATCH
    BATCH --> ROUTER
    ROUTER --> PLAN
    PLAN --> GATE
    GATE --> BUILD
    PLAN -.->|"open PR exists"| VER
    VER -.->|"no findings at the head"| REV
    VER -.->|"findings at the head"| PLAN
    VER -.-> STATE
    ROUTER -.-> DELEG
    DELEG -.-> BUILD
    DELEG -.-> REV
    BUILD --> REV
    REV --> MERG
    MERG --> PR
    BUILD -.->|"no PR, test failures,<br/>no tool calls, blocked tool"| AUDIT
    AUDIT -.->|"verdict + prescription"| PLAN
    REV -.->|"fault_target plan"| PLAN
    REV -.->|"changes requested,<br/>one repair round"| BUILD
    ROUTER -.-> LOOP
    BUILD -.-> PRES
    PLAN -.-> COM
    AUDIT -.-> COM
    GH -.-> COLD
    COLD -.-> PULL
    PULL --> DISP
    LIVE -.->|"starts a Job for a stuck batch"| BATCH
```

Notes:

- The webhook is a wake-up ping, not delivery. A cold start loses the payload, and the startup-pull recovers the work — that is the guarantee underneath.
- The `crew-task` label is the authorization. The crew never tags its own fix issues.
- The router is a state machine, not a chain: a failure re-runs only the failed role (with an audit and a re-plan first for the builder), never the whole run. Each agent runs on its own fresh session. The planner gets the task string; the builder gets the previous response's messages verbatim, with the router's delegation message prepended first (objective, output format, boundaries, composed in code from structured fields); the reviewer gets a curated handoff instead of the raw transcript — the plan, the verified PR number and head, the builder's final text, and the failing-test decisions, with zero raw tool call/result pairs. The transcript stays in the run record and the container log.
- The plan gate parses Gherkin `Scenario:` blocks in `Behavior:` and checks for concrete outcomes and a negative case. The plan is Behavior-first: the Gherkin contract comes before the Files list and the work detail, and a Behavior section after the Files list is rejected as `plan_behavior_last`. See the [plan Behavior format](crew-instructions.md#plan-behavior-format) for an example. The builder uses the same shell policy for every task.
- Verification-only: when the planner finds an open PR already on the task branch, it posts `Verify PR #<n>` instead of a plan. The gate never sees it — the planner only checked that the PR exists; whether it satisfies the issue is the reviewer's verdict alone. The router then consults the state table (`crew/router.py`): recorded findings against that PR at its current head send the task back to the planner with the findings attached; no findings means the reviewer, as before. The router also consults verified PR state at task entry, before the first model turn (issue #482, decision #454) — a task that starts with an open PR on its branch never pays for a planner turn to discover it.
- State-driven routing (`crew/router.py`): the transitions live in a `TRANSITIONS` table, and `pick_next_agent` maps recorded task state to the next agent — no open PR means the planner for a coding plan, an open PR with no outstanding findings means the reviewer, an open PR with findings at its current head means the planner with the findings attached. The state comes from the ledger (`_recorded_task_state` reads the latest sign-off for the PR; a failed ledger read leaves open_pr as verified, so an open PR with no readable findings goes to the reviewer). The table is consulted at task entry, before the first model turn, and again in the verification-request branch; no open PR at entry means the planner for a coding plan. There is no manager agent.
- The reviewer's verdict is structured: `record_sign_off` takes a `fault_target` of `"plan"` or `"build"` (any other value is rejected), and the router reads that field, not the `Plan fault:` line in the notes. The marker stays in the notes as the human-readable signal; a build fault that quotes it in passing still goes to the builder.
- Every failure carries a structured signature — (gate, target, reason code) — validated against one shared registry in `crew/codes.py` at construction. Unknown codes and codes owned by another gate become `unclassified`, which never matches anything. CI signatures use the failed check name, not the run URL; a conflict uses the mergeability check. A rejected review uses a PR-scoped `finding_id`, not the wording of the notes. The previous same-issue rejection can guide ID reuse even after the head changes, but it does not count as a fresh verdict. Legacy verdicts without an ID still route and settle but cannot match a loop. The audit turn judges the failing test against the behavior in the plan (BDD, not TDD) — it reads the behavior description, the failing test's node id and source, the `.feature` content, and the failure evidence — and always routes to the planner with a verdict plus a prescription (owner: test, plan, or builder). The loop check runs first, so no audit call is spent on a failure already known to repeat; a retry without an audit and a re-plan is a repeat, and the router does not do it (with no audit function available the run stalls instead of blind-retrying).
- A run stalls only when the per-task spend ($3.00) or time (59 min) cap is exhausted, the planner escalates a question, the router detects a loop, or the builder exhausts its 3 invocations (`builder_failed`). On a loop stall the diagnosis turn runs, and the diagnostic carries the failing excerpt itself — bounded at 4 KB, truncated, secrets-redacted — and a validated diagnosis can rescue the run by routing to the planner with the proposal. A shell-policy denial names the exact denied command in the stall evidence (#298).
- Every step writes ledger events to `CrewLedgerEvents` (`task_started`, `task_finished`, `spend`, `review_sign_off`, `smoke`). The ledger is the real-time cost source. Spend snapshots carry `by_model` and `by_role` — the per-role cost breakdown, with each role's token counts plus its dollars.
- Each verified plan and each audit prescription posts as a comment on the task issue (#295), so the issue reads prescription, then amended plan. Comments fire `issue_comment`, which the webhook never admits, so posting cannot re-queue the task.
- Since #233, tasks ship by default. `[prepare]` is the opt-out; `[ship]` in the title is now redundant.

## 2. Azure topology

What runs where, and what talks to what.

```mermaid
flowchart TD
    SUB["Subscription: Katie's<br/>216e0be0-1479-4f6b-b773-2ccaac677382"]
    RG["Resource group: rg-agent-crew<br/>westus3"]
    APP["Container App: ca-agent-crew<br/>receiver, ingress :8080, scale 0-1"]
    JOB1["Job: batch<br/>python -m crew --run-batch"]
    JOB2["Job: liveness<br/>python -m crew --liveness, every 30 min"]
    JOB3["Job: smoke<br/>ca-agent-crew-smoke"]
    SBX["Job: builder sandbox<br/>ca-agent-crew-sandbox<br/>one worker per task, then exits"]
    TBL["Storage: stagentcrewwi3vr36i<br/>Table CrewLedgerEvents<br/>ledger events + dispatch rows"]
    KV["Key Vault: kv-agentcrew-wi3vr36i<br/>GitHub PAT, reviewer token,<br/>webhook secret, GitHub App PEM"]
    GHCR["GHCR: ghcr.io/warni001/agent-crew<br/>:sha-abcdef0 only"]
    FND["Foundry: foundry-gpt-wi3vr36i<br/>gpt-6-2-sol, all roles except reviewer<br/>reviewer: gpt-6-luna, max effort<br/>gpt-5.4-mini deployed, no role uses it<br/>no automatic failover"]
    GHA["GitHub Actions<br/>crew-image.yml"]

    SUB --> RG
    RG --> APP
    RG --> TBL
    RG --> KV
    APP --> JOB1
    APP --> JOB2
    APP --> JOB3
    APP --> SBX
    JOB1 -.->|"starts one worker per task"| SBX
    APP -.->|"reads and writes"| TBL
    APP -.->|"secrets"| KV
    APP -.->|"model calls"| FND
    GHA -->|"pushes image"| GHCR
    GHCR -->|"sha-tagged image"| APP
```

Notes:

- The app idles at 0 replicas. A webhook wakes it; a batch Job does the work and exits.
- Per-task caps are $3.00 / 59 min; the global stop is $190, deadline Dec 26, 2026.
- The ledger table is shared: the dispatch store writes `dispatch`-partition rows into the same table as the ledger events. `entries()` skips rows with no `Payload` key (#241) — before that, 13 dispatch rows broke every deploy watch.
- Model prices come from `crew/model_prices.json`. A deployment missing from the table is fetched from the Azure Retail Prices catalog on demand and added in memory (persisted best-effort) — selecting a new model does not fail on a missing price. Spend snapshots carry `by_role` alongside `by_model` for runs after the #294 deploy; earlier runs have no role split.
- Infra deploys by hand via `deploy.sh`, run as Katie (Owner). The workflow never applies bicep.

### Builder sandbox (live since PR #249)

The batch retains model sessions, spend, review, and shipping. Only builder
operations run in the sandbox: the batch starts one worker execution after
planning, reuses it for retries and repair, and independently verifies the
reported clean head against GitHub. No-edit shipping starts no worker.
Missing sandbox configuration or a failed transport stalls builds without a
local fallback.

- One worker per task, in the `ca-agent-crew-sandbox` Container Apps Job. It
  runs as non-root `appuser`, with a clean env (token vars dropped), no
  identity, no ingress, and no shared volumes. Its image is selected from
  the batch image SHA, and it starts with a fresh checkout.
- The batch talks to the worker through a blob mailbox: two blobs
  (request/response) in a storage account separate from the ledger. The
  worker reads requests and writes replies; it cannot list the container.
  The batch revokes the installation token, stops the worker, and deletes
  the mailbox on exit. Failed cleanup is bounded by credential expiry and
  the one-hour Job timeout; remove orphaned mailbox objects as an operator.
- The worker's only credential is its own repo-scoped GitHub App
  installation token. The App is installed on `warni001/agent-crew` only,
  with Contents and Pull Requests write and no Workflows permission. Its
  PEM lives in Key Vault as `agent-crew-gh-private-app-key`; the App ID
  and installation ID reach the batch as `CREW_GITHUB_APP_ID` and
  `CREW_GITHUB_APP_INSTALLATION_ID`. An installation token is repo-scoped,
  not branch-scoped.
- The builder's tools are RPC, proxied through the worker
  (`read_file`, `view_file`, `edit_file`, `create_file`, `insert_file`,
  `run_pytest`, `open_pr`, and the rest of `BUILD_FUNCTIONS`), plus
  `run_shell` under the shell policy (allowlist + denylist + operator
  check). The policy is a guardrail, not a security boundary — the
  container is the boundary.
- The standing proof is the canary check, run from inside a real builder
  run: the crew PAT, reviewer token, App signing key, ledger credentials
  and settings, and a harmless marker file placed in the batch checkout
  must all read absent. The worker must be non-root, start fresh, and
  stop on cleanup rather than reaching its Job timeout.

Never dump the environment, ARM override, Git config, or mailbox contents in
acceptance output. The deploy smoke Job does not verify builder isolation.

Container Apps Jobs do not expose capability-drop or custom seccomp controls.
The boundary relies on the non-root container, no shared mounts or managed
identity, and no parent credentials. The worker can still use or disclose
its own token and is not a network sandbox.

## 3. Deploy chain

What happens on every push to main.

```mermaid
flowchart TD
    PUSH["Push to main"]
    CI["CI: test<br/>offline pytest, 1334 tests"]
    BP["build-and-push<br/>build image, push :sha-tag to GHCR<br/>smoke-test the image"]
    DEP["deploy job"]
    WAIT["Wait for CI on this commit"]
    VER["Verify the sha-tagged image exists"]
    LAST["Record the last good revision"]
    UPD["Update the Container App<br/>revision-suffix deploy-SHA-aATTEMPT"]
    UJOBS["Update the crew Jobs<br/>to the new image"]
    LAND["Verify the new revision landed"]
    WATCH["Watch the new revision<br/>rollback_watch.py: start the smoke Job,<br/>wait for Succeeded + a smoke event<br/>in the Table"]
    OK["Healthy - deploy stands"]
    RB["Unhealthy - roll back<br/>to the last good revision"]
    UNV["Cannot verify - exit 2<br/>no rollback, fail loudly"]

    PUSH --> CI --> BP --> DEP
    DEP --> WAIT --> VER --> LAST --> UPD --> UJOBS --> LAND --> WATCH
    WATCH --> OK
    WATCH --> RB
    WATCH --> UNV
```

Notes:

- The deploy job runs on every main push, after CI passes. A re-run mints a new revision (the suffix carries the run attempt number).
- The watch step is the safety net: a bad change that passes tests still has to prove Foundry works (smoke Job + smoke event) or it gets rolled back.
- The watch step failed on four straight deploys (#237, #239, #233, #240) and passed for the first time on the #241 deploy. Two causes, both fixed: the ledger read had no retry for genuine transient failures (#240), and dispatch rows in the shared table crashed the read outright (#241).
- `gh run list --commit` is broken (returns empty for real runs). List runs and select by `headSha` in jq instead.
