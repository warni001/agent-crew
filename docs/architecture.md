# Agent-crew architecture — three diagrams

Drawn from the repo as it stands after the Dec 2 evening merges (main at `fa00aa8`): default-to-ship is live (#233), the rollback-watch ledger retry is in (#240), and `entries()` skips dispatch rows (#241). GitHub renders the Mermaid blocks below natively.

## 1. Crew runtime flow

How a task gets from a GitHub issue to a merged PR.

```mermaid
flowchart TD
    GH["GitHub: issues event<br/>webhook 719549977, issues only"]
    RX["Receiver: ca-agent-crew<br/>python -m crew --receiver<br/>ingress :8080, scale 0-1"]
    DISP["Dispatch Table<br/>CrewLedgerEvents, partition 'dispatch'"]
    BATCH["Batch Job<br/>python -m crew --run-batch<br/>one-shot, then exits"]
    PLAN["Planner - GPT-6.2 Sol<br/>breaks the task into small steps"]
    BUILD["Builder - GPT-6.2 Sol<br/>implements, tests, opens the PR"]
    REV["Reviewer - GPT-6.2 Sol<br/>Ponytail check; sign-off is the merge gate"]
    MERG["Merger - GPT-6.2 Sol<br/>reports delivery; ships by default"]
    PR["PR merged, done note on the issue,<br/>issue closed"]
    LIVE["Liveness Job, every 30 min<br/>crew --liveness: rescues stuck<br/>batches only, never admits new work"]
    COLD["Cold receiver: GitHub gives up at 10s,<br/>container takes ~23s to be ready -<br/>the payload is lost"]
    PULL["Startup-pull: on wake, the receiver lists<br/>open crew-task issues and admits any<br/>the dispatch Table is missing"]

    GH --> RX
    RX --> DISP
    DISP --> BATCH
    BATCH --> PLAN --> BUILD --> REV --> MERG --> PR
    GH -.-> COLD
    COLD -.-> PULL
    PULL --> DISP
    LIVE -.->|"starts a Job for a stuck batch"| BATCH
```

Notes:

- The webhook is a wake-up ping, not delivery. A cold start loses the payload, and the startup-pull recovers the work — that is the guarantee underneath.
- The `crew-task` label is the authorization. The crew never tags its own fix issues.
- Every step writes ledger events to `CrewLedgerEvents` (`task_started`, `task_finished`, `spend`, `review_sign_off`, `smoke`). The ledger is the real-time cost source.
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
    TBL["Storage: stagentcrewwi3vr36i<br/>Table CrewLedgerEvents<br/>ledger events + dispatch rows"]
    KV["Key Vault: kv-agentcrew-wi3vr36i<br/>GitHub PAT, reviewer token,<br/>webhook secret"]
    GHCR["GHCR: ghcr.io/warni001/agent-crew<br/>:sha-abcdef0 and :latest"]
    FND["Foundry: foundry-gpt-wi3vr36i<br/>gpt-6-2-sol, all roles<br/>gpt-5-4-mini fallback, never used"]
    GHA["GitHub Actions<br/>crew-image.yml"]

    SUB --> RG
    RG --> APP
    RG --> TBL
    RG --> KV
    APP --> JOB1
    APP --> JOB2
    APP --> JOB3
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
- Infra deploys by hand via `deploy.sh`, run as Katie (Owner). The workflow never applies bicep.

### Builder Job rollout

The batch retains model sessions, spend, review, and shipping. Only builder
operations run in a separate manual Job. The batch starts one execution after
planning, reuses its checkout for retries and repair, and independently verifies
the reported clean head against GitHub. No-edit shipping starts no worker.
Missing sandbox configuration or a failed transport stalls builds without a
local fallback.

1. Install a dedicated GitHub App on `warni001/agent-crew` only. Grant Contents
   and Pull Requests write; do not grant Workflows permission. Protect `main`
   with required reviews and CI and do not let the App bypass those rules. An
   installation token is repo-scoped, not branch-scoped.
2. Store the App's PEM in Key Vault as `agent-crew-gh-private-app-key` and export
   `CREW_GITHUB_APP_ID` and `CREW_GITHUB_APP_INSTALLATION_ID` before applying
   `infra/main.bicep` as the Azure operator. The batch alone receives the
   signing key in its environment. The sandbox has no identity, secrets,
   ingress, or shared volumes; its image is selected from the batch image SHA.
3. Restrict access to ARM execution details: they contain short-lived bearer
   SAS URLs to two mailbox blobs in an account separate from the ledger. The
   worker reads requests and writes replies; it cannot list the container.
   The batch revokes the installation token, stops the worker, and deletes its
   mailbox on exit. Failed cleanup is bounded by credential expiry and the
   one-hour Job timeout; remove orphaned mailbox objects as an operator.

**Pre-merge gate for PR #249:** Keep auto-merge off until you've applied the
candidate Bicep with both App IDs and the Key Vault PEM in place, retaining the
currently deployed SHA image in production, and completed the canary checks
below. The main-push workflow updates images but does not apply Bicep. If you
skip this gate, edit issues can be closed as `sandbox_unavailable` on an
unconfigured deployment.

Before merging, deploy the candidate SHA image in an isolated canary with
equivalent Job and mailbox grants:

- From inside a real builder run, check for the crew PAT, reviewer token, App
  signing key, ledger credentials and settings, and a harmless marker file you
  placed in the batch checkout. Record only present/absent for each probe and
  require all to be absent.
- Confirm the worker is non-root, starts with a fresh checkout, and stops on
  cleanup rather than reaching its Job timeout. Verify retries and repair reuse
  the same execution.
- Ship a routine task and record the execution name, PR, and merged SHA.
  Confirm that no-edit shipping starts no sandbox.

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
    CI["CI: test<br/>offline pytest, 666 tests"]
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
- The watch step failed on four straight deploys (#237, #239, #233, #240) and passed for the first time on the #241 deploy (`fa00aa8`). Two causes, both fixed: the ledger read had no retry for genuine transient failures (#240), and dispatch rows in the shared table crashed the read outright (#241).
- `gh run list --commit` is broken (returns empty for real runs). List runs and select by `headSha` in jq instead.
