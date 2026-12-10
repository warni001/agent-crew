#!/usr/bin/env bash
# Deploy the Agent Crew Azure resources with Bicep.
#
# Prereqs:
#   - Azure CLI installed and signed in:  az login
#   - Bicep: the script installs it via `az bicep install` if missing.
#   - GitHub CLI (`gh`), authenticated, to set the AZURE_DEPLOY_CREDENTIALS
#     secret automatically. Optional — without it, the script prints the
#     credential JSON for manual copy.
#   - Run on your Mac (where `az` lives), not on the assistant VM.
#
# What it does:
#   0. Pulls the current checkout (git pull --rebase) before anything
#      else, so the template deployed is the latest main, not whatever
#      this checkout last pulled (Dec 10, 2026: a run deployed the
#      pre-#443 template because the checkout was stale). The pull
#      targets the repo root — the script cds into infra/ below, so
#      it must happen before that cd. A failed pull stops the run
#      loudly and deploys nothing; it never rewrites history,
#      stashes, or discards local changes to make the pull succeed.
#   1. Creates the resource group (before the deploy SP step — the
#      Contributor role assignment needs the resource group to exist).
#   2. Ensures the deploy service principal `github-agent-crew-deploy`
#      exists with Contributor on the resource group (idempotent). The
#      credential JSON is set as the AZURE_DEPLOY_CREDENTIALS secret in
#      the agent-crew repo via `gh secret set`. If gh is missing, the JSON
#      is printed for manual copy. It is shown only once. Do not store it
#      anywhere else (not in the Key Vault — the crew's managed identity
#      could read it and gain a deployment credential).
#   3. Warn-only quota pre-check for the five models (quota is the
#      likeliest deploy blocker; a zero quota fails the model deployments,
#      not the rest of the template).
#   4. Ensures the webhook secret github-webhook-secret exists in the
#      Key Vault (generating it with openssl when absent) — BEFORE the
#      deployment below, because the bicep wires it into the container
#      and the deployment fails on an unresolvable reference. On a
#      true first bootstrap the vault does not exist yet, so this step
#      warns and continues; the deployment then fails on the missing
#      secret, and a re-run is needed — the re-run's step 4 creates
#      the secret first, before the deployment.
#   5. Deploys infra/main.bicep with infra/main.bicepparam (two Foundry
#      accounts, Container Apps, Key Vault, Log Analytics). The
#      container image is the sha-tagged image for the current checkout
#      (CREW_CONTAINER_IMAGE overrides it), and model capacities come
#      from the environment (GPT_SOL_CAPACITY, GPT_MINI_CAPACITY,
#      GPT_LUNA_CAPACITY, GPT_ASTRA_CAPACITY, CLAUDE_CAPACITY). Before
#      deploying, the script lists the live model deployments and
#      compares each one with the template: a GPT model that already
#      matches is skipped with its per-model toggle (deployMini /
#      deploySol / deployLuna / deployAstra = false for that model
#      only), and only the models that differ or are missing are
#      deployed — a re-PUT touches the deployment even when nothing
#      changed, and steady-state runs should not re-deploy the models
#      that are already right. When all of them already match, the
#      model step is skipped entirely (deployModels=false). Sonnet has
#      no per-model toggle, so a Sonnet mismatch means a full deploy
#      (all models re-PUT). The GPT deployments are chained in
#      main.bicep so one run installs all of them in order. A
#      deployment that reports Failed does not stop the script by
#      itself: the RequestConflict tolerance below is kept as a safety
#      net, and the script continues unless some operation failed for
#      another reason.
#   6. Stores the crew's classic PAT (repo scope) in the Key Vault as
#      foundry-agent-crew-gh-pat-repo — from GITHUB_CREW_TOKEN in the
#      environment (or a repo-root .env, never committed). Warns and
#      skips when the token is not supplied; the crew cannot reach
#      GitHub until it is stored.
#   7. Stores the reviewer's classic token in the Key Vault as
#      ReviewerGitHubToken — from REVIEWER_GITHUB_TOKEN in the
#      environment (or a repo-root .env, never committed). Skips when
#      the vault already has it; warns and skips when the token is not
#      supplied. Without it the reviewer cannot post formal GitHub
#      reviews, so the merger cannot merge without a human approval.
#   8. Registers the crew's GitHub webhook: reuses the secret ensured
#      in step 4 (creating it now if it is still missing), then creates
#      or updates the repo webhook pointing at the container app's
#      ingress FQDN (issues events only). Without gh, prints the manual
#      steps instead.
#
# Re-running is safe: the deployment is incremental, and it keeps the
# crew running — the image is the sha-tagged image for the current
# checkout, not the placeholder, and capacities come from the
# environment (or a repo-root .env, sourced first), so a re-run keeps
# the capacities you set there; a capacity raised only live by CLI is
# reset by the next run. It WILL reset the deploy SP credential each
# run and update the repo secret to match.
set -euo pipefail

if [ "$#" -gt 1 ] || { [ "$#" -eq 1 ] && [ "$1" != "--prepare-ledger" ]; }; then
  echo 'Usage: infra/deploy.sh [--prepare-ledger]' >&2
  exit 2
fi
PREPARE_LEDGER="${1:-}"

# Pull first: deploy the template from the latest checkout, not a
# stale one (Dec 10, 2026: a run deployed the pre-#443 template
# because the checkout had not been pulled). The pull targets the
# repo root — the script cds into infra/ below, so it must happen
# here, not there. Same shape as resume-bot's deploy-bot.sh
# (git pull --rebase at the top). A failed pull stops the run loudly
# and deploys nothing: a dirty tree, a divergence, no remote, or a
# copy that is not a git checkout all fail here, and the script never
# rewrites history, stashes, or discards local changes to force the
# pull through.
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if ! git -C "$REPO_ROOT" pull --rebase; then
  echo "error: git pull --rebase failed in $REPO_ROOT — the checkout may be dirty, diverged, or not a git checkout, or the remote may be unreachable. Nothing was deployed; fix the checkout and re-run." >&2
  exit 1
fi

RESOURCE_GROUP="${RESOURCE_GROUP:-rg-agent-crew}"
LOCATION="${LOCATION:-westus3}"
CLAUDE_LOCATION="${CLAUDE_LOCATION:-eastus2}"
BASE_NAME="${BASE_NAME:-agent-crew}"
DEPLOY_SP_NAME="${DEPLOY_SP_NAME:-github-agent-crew-deploy}"
GITHUB_REPO="${GITHUB_REPO:-warni001/agent-crew}"

cd "$(dirname "$0")"

command -v az >/dev/null || { echo "Azure CLI not found. Install: brew install azure-cli"; exit 1; }
az account show >/dev/null 2>&1 || { echo "Not signed in. Run: az login"; exit 1; }
az bicep version >/dev/null 2>&1 || az bicep install

echo "Subscription: $(az account show --query '{name:name, id:id}' -o tsv)"

SUBSCRIPTION_ID="$(az account show --query id -o tsv)"
TENANT_ID="$(az account show --query tenantId -o tsv)"
echo "Tenant: $TENANT_ID"

# Local .env (repo root, never committed): CLAUDE_ORGANIZATION_NAME,
# CLAUDE_COUNTRY_CODE, CLAUDE_INDUSTRY, BUDGET_NOTIFY_EMAIL,
# GITHUB_CREW_TOKEN, REVIEWER_GITHUB_TOKEN, GPT_SOL_CAPACITY,
# GPT_MINI_CAPACITY, GPT_LUNA_CAPACITY, GPT_ASTRA_CAPACITY, CLAUDE_CAPACITY,
# CREW_MODEL_REVIEWER, CREW_MODEL_AUDITOR, CREW_MODEL_REVIEWER_EFFORT,
# CREW_MODEL_AUDITOR_EFFORT, CREW_CONTAINER_IMAGE,
# CREW_CONTAINER_REVISION_SUFFIX. The bicepparam file reads the Claude
# values, the capacities, and the image from the environment.
if [ -f ../.env ]; then
    set -a
    # shellcheck disable=SC1091
    source ../.env
    set +a
fi

# A blank value in .env must not override a bicepparam default:
# readEnvironmentVariable treats a set-but-empty variable as '' and
# int('') fails the deployment. Unset the empties so the defaults apply.
for _var in GPT_SOL_CAPACITY GPT_MINI_CAPACITY GPT_LUNA_CAPACITY GPT_ASTRA_CAPACITY CLAUDE_CAPACITY CREW_CONTAINER_IMAGE CREW_CONTAINER_REVISION_SUFFIX; do
  if [ -z "$(printenv "$_var" 2>/dev/null)" ]; then unset "$_var"; fi
done

echo "Creating resource group $RESOURCE_GROUP in $LOCATION ..."
az group create --name "$RESOURCE_GROUP" --location "$LOCATION" -o none

echo "Ensuring deploy service principal '$DEPLOY_SP_NAME' ..."
DEPLOY_SP_APP_ID="$(az ad sp list --display-name "$DEPLOY_SP_NAME" --query "[0].appId" -o tsv)"
RG_SCOPE="/subscriptions/$SUBSCRIPTION_ID/resourceGroups/$RESOURCE_GROUP"
if [ -n "$DEPLOY_SP_APP_ID" ]; then
  echo "Deploy SP '$DEPLOY_SP_NAME' already exists (appId $DEPLOY_SP_APP_ID); resetting its credential..."
  DEPLOY_SP_PASSWORD="$(az ad sp credential reset --id "$DEPLOY_SP_APP_ID" --append --query password -o tsv)"
  [ -n "$DEPLOY_SP_PASSWORD" ] || { echo "Failed to reset deploy SP credential."; exit 1; }
  CREDENTIAL_JSON="$(python3 -c 'import json,sys; print(json.dumps({"clientId": sys.argv[1], "clientSecret": sys.argv[2], "subscriptionId": sys.argv[3], "tenantId": sys.argv[4], "activeDirectoryEndpointUrl": "https://login.microsoftonline.com/", "resourceManagerEndpointUrl": "https://management.azure.com/", "activeDirectoryGraphResourceId": "https://graph.windows.net/", "sqlManagementEndpointUrl": "https://management.core.windows.net:8443/", "galleryEndpointUrl": "https://gallery.azure.com/", "managementEndpointUrl": "https://management.core.windows.net/"}, indent=2))' "$DEPLOY_SP_APP_ID" "$DEPLOY_SP_PASSWORD" "$SUBSCRIPTION_ID" "$TENANT_ID")"
  unset DEPLOY_SP_PASSWORD
else
  echo "Creating deploy SP '$DEPLOY_SP_NAME' with Contributor on $RESOURCE_GROUP ..."
  CREDENTIAL_JSON="$(az ad sp create-for-rbac --name "$DEPLOY_SP_NAME" --role Contributor --scopes "$RG_SCOPE" --sdk-auth)"
fi

# Set the AZURE_DEPLOY_CREDENTIALS secret in the repo via gh. Falls back
# to printing the JSON for manual copy if gh is missing or not authed.
if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
  echo "$CREDENTIAL_JSON" | gh secret set AZURE_DEPLOY_CREDENTIALS --repo "$GITHUB_REPO"
  echo "Set AZURE_DEPLOY_CREDENTIALS in $GITHUB_REPO."
else
  echo "gh CLI not found or not authenticated. Save the JSON below as the AZURE_DEPLOY_CREDENTIALS secret in $GITHUB_REPO:"
  echo "$CREDENTIAL_JSON"
  echo "It is shown only once. Do not store it anywhere else."
fi
unset CREDENTIAL_JSON

# Ensure the Contributor role assignment exists (idempotent — the
# create-for-rbac above sets it on a fresh creation; this covers the
# already-exists path and any drift).
if [ -n "$DEPLOY_SP_APP_ID" ]; then
  if [ -z "$(az role assignment list --assignee "$DEPLOY_SP_APP_ID" --role Contributor --scope "$RG_SCOPE" --query "[0].id" -o tsv)" ]; then
    az role assignment create --assignee "$DEPLOY_SP_APP_ID" --role Contributor --scope "$RG_SCOPE" -o none
    echo "Granted Contributor on $RESOURCE_GROUP to '$DEPLOY_SP_NAME'."
  else
    echo "Contributor on $RESOURCE_GROUP already assigned to '$DEPLOY_SP_NAME'."
  fi
fi

# Quota pre-check (warn-only): a zero TPM quota fails the model
# deployments. The check prints what the subscription has for the
# five models in the two regions; if a model is missing, request
# quota in the portal (Foundry -> Quotas) or re-run with
# deployModels=false and add the models later.
# NOTE: -o tsv drops the model names (they render as None), so the
# query pulls name.value out explicitly.
echo "Quota pre-check (warn-only)..."
for LOC in "$LOCATION" "$CLAUDE_LOCATION"; do
  echo "--- $LOC ---"
  OUT="$(az cognitiveservices usage list --location "$LOC" \
    --query "[?contains(name.value, 'gpt-5.4-mini') || contains(name.value, 'gpt-6.2-sol') || contains(name.value, 'gpt-6-luna') || contains(name.value, 'gpt-6.2-astra') || contains(name.value, 'claude-sonnet-5-5')].{model:name.value, used:currentValue, limit:limit}" \
    -o table 2>/dev/null || true)"
  if [ -n "$OUT" ]; then
    echo "$OUT"
  else
    echo "  (no quota listed for gpt-5.4-mini / gpt-6.2-sol / gpt-6-luna / gpt-6.2-astra / claude-sonnet-5-5 in $LOC — check the portal)"
  fi
done

# Claude attestation: the deployment is skipped when the organization
# name is empty. Say so plainly instead of failing later.
if [ -z "${CLAUDE_ORGANIZATION_NAME:-}" ]; then
  echo "warning: CLAUDE_ORGANIZATION_NAME not set; the Claude deployment will be skipped (set it in .env and re-run to add Claude)" >&2
fi

WEBHOOK_SECRET_NAME="github-webhook-secret"

# Ensure github-webhook-secret exists in the given vault and read its
# value into WEBHOOK_SECRET (never printed). The bicep wires this
# secret into the container, so it must exist BEFORE the deployment
# that references it: call this before the deployment (when the vault
# already exists) and again after it (idempotent reuse — a true first
# bootstrap never reaches the second call, because the deployment
# fails first; the re-run's first call creates the secret). Re-running
# is safe: an existing secret is reused. The deployer needs Key Vault
# Secrets Officer both to store a new secret and to read the existing
# one back (to hand to GitHub); the grant is idempotent.
ensure_webhook_secret() {
  local vault_name="$1"
  local deployer_oid vault_scope
  deployer_oid="$(az ad signed-in-user show --query id -o tsv)"
  vault_scope="/subscriptions/$SUBSCRIPTION_ID/resourceGroups/$RESOURCE_GROUP/providers/Microsoft.KeyVault/vaults/$vault_name"
  if [ -z "$(az role assignment list --assignee "$deployer_oid" --role "Key Vault Secrets Officer" --scope "$vault_scope" --query "[0].id" -o tsv)" ]; then
    az role assignment create --assignee "$deployer_oid" --role "Key Vault Secrets Officer" --scope "$vault_scope" -o none
    echo "Granted Key Vault Secrets Officer on $vault_name to the deployer; waiting 45s for propagation..."
    sleep 45
  fi
  if az keyvault secret show --vault-name "$vault_name" --name "$WEBHOOK_SECRET_NAME" >/dev/null 2>&1; then
    echo "$WEBHOOK_SECRET_NAME already in Key Vault $vault_name; reusing it."
    WEBHOOK_SECRET="$(az keyvault secret show --vault-name "$vault_name" --name "$WEBHOOK_SECRET_NAME" --query value -o tsv)"
  elif command -v openssl >/dev/null 2>&1; then
    WEBHOOK_SECRET="$(openssl rand -hex 32)"
    az keyvault secret set --vault-name "$vault_name" --name "$WEBHOOK_SECRET_NAME" --value "$WEBHOOK_SECRET" -o none
    echo "Stored $WEBHOOK_SECRET_NAME in Key Vault $vault_name."
  else
    echo "warning: openssl not found and $WEBHOOK_SECRET_NAME is not in the vault; the webhook cannot be registered by this script." >&2
    echo "  Generate a secret, store it, then register the webhook by hand (steps printed below)." >&2
    WEBHOOK_SECRET=""
  fi
}

echo "Deploying infra/main.bicep ..."
# Container image: deploy the crew image for the current checkout, so a
# re-run keeps the crew running instead of restoring the placeholder.
# CREW_CONTAINER_IMAGE overrides it (deploy a different sha). The image
# must already exist in GHCR: the merge deploy pushes sha-<commit> for
# every main commit, so the HEAD image exists for any main checkout.
# Without git or an override, the placeholder applies and the script
# says so loudly. The revision suffix is left unset unless
# CREW_CONTAINER_REVISION_SUFFIX is set, so Azure generates the
# revision name (a fixed suffix could collide with an existing
# revision of the same sha).
if [ "$PREPARE_LEDGER" = "--prepare-ledger" ]; then
  CREW_CONTAINER_IMAGE='mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'
  unset CREW_CONTAINER_REVISION_SUFFIX
elif [ -z "${CREW_CONTAINER_IMAGE:-}" ]; then
  if HEAD_SHA="$(git -C .. rev-parse HEAD 2>/dev/null)"; then
    CURRENT_BRANCH="$(git -C .. branch --show-current 2>/dev/null || true)"
    if [ -n "$CURRENT_BRANCH" ] && [ "$CURRENT_BRANCH" != "main" ]; then
      echo "warning: current branch is '$CURRENT_BRANCH', not main; the HEAD image may not exist in GHCR (only main commits get a sha image)" >&2
    fi
    CREW_CONTAINER_IMAGE="ghcr.io/warni001/agent-crew:sha-$HEAD_SHA"
  else
    echo "warning: cannot determine the crew image (no git HEAD and CREW_CONTAINER_IMAGE unset); deploying the placeholder image" >&2
  fi
fi
if [ -n "${CREW_CONTAINER_IMAGE:-}" ]; then
  export CREW_CONTAINER_IMAGE
  echo "Container image: $CREW_CONTAINER_IMAGE"
fi
# Resolve the deploy SP's object ID for the ledger read grant. The
# template's deployServicePrincipalId param is the object ID, not the
# app ID. Exported as DEPLOY_SP_OID so main.bicepparam can read it.
# Empty means no assignment is created (the rollback watch exits loud).
DEPLOY_SP_OID=""
DEPLOY_SP_APP_ID="$(az ad sp list --display-name "$DEPLOY_SP_NAME" --query "[0].appId" -o tsv)"
if [ -n "$DEPLOY_SP_APP_ID" ]; then
  DEPLOY_SP_OID="$(az ad sp show --id "$DEPLOY_SP_APP_ID" --query id -o tsv || true)"
  export DEPLOY_SP_OID
fi
# The bicep wires github-webhook-secret into the container, so the
# secret must exist before the deployment runs — otherwise the
# deployment fails on the unresolvable reference. Ensure it now (the
# vault already exists on any run after the first bootstrap); on a
# true first bootstrap there is no vault yet, so this warns and
# continues — the deployment below then fails on the missing secret,
# and a re-run handles it: the vault exists by then, so the re-run's
# pre-deployment step creates the secret first.
WEBHOOK_SECRET=""
PRE_DEPLOY_VAULT="$(az keyvault list --resource-group "$RESOURCE_GROUP" --query "[0].name" -o tsv 2>/dev/null || true)"
if [ -n "$PRE_DEPLOY_VAULT" ]; then
  ensure_webhook_secret "$PRE_DEPLOY_VAULT"
else
  echo "warning: no Key Vault in $RESOURCE_GROUP yet — the webhook secret cannot be created until the deployment creates the vault; the deployment below will fail on the unresolvable secret reference — re-run deploy.sh so the pre-deployment step creates the secret first." >&2
fi

# Check-first: compare the live model deployments with the template
# before deploying. main.bicep manages four GPT deployments (mini,
# sol, luna, astra) and one Claude deployment (sonnet, on a separate
# account). Each GPT model is compared on its own — same model,
# version, SKU, and capacity — and a model that already matches is
# skipped with its per-model toggle (deployMini/deploySol/deployLuna/
# deployAstra=false): a re-PUT touches the deployment even when
# nothing changed, so steady-state runs should not re-deploy the
# models that are already right, and a run that installs one new
# model no longer re-PUTs the other three. When every one of them
# already matches, the model step is skipped entirely
# (deployModels=false). Sonnet has no per-model toggle, so a Sonnet
# mismatch means a full deploy with no per-model flags. The desired
# values are read from main.bicep and main.bicepparam (capacities via
# the same environment variables the bicepparam reads), not hardcoded
# here — a future template change flows through the same comparison.
# Fail safe: any unreadable list, or any template that cannot be
# read, means a full deploy. deepseek-v4 exists live but is not in
# the template, so it is ignored here.
models_match_template() {
  # $1: live GPT deployments JSON; $2: live Claude deployments JSON
  # (empty when the Claude account does not exist yet). Prints one
  # line per template-managed deployment — "<key> match",
  # "<key> mismatch: <detail>", or "sonnet not-wanted" when Sonnet
  # is not wanted — and exits non-zero when the template cannot be
  # read, so the caller runs a full deploy.
  python3 - "$1" "$2" <<'PYEOF'
import json, os, re, sys

try:
    bicep = open("main.bicep").read()
    params = open("main.bicepparam").read()
    live_gpt = {d["name"]: d for d in json.loads(sys.argv[1] or "[]")}
    live_claude = {d["name"]: d for d in json.loads(sys.argv[2] or "[]")}
except Exception as exc:  # unreadable template or list: fail safe
    print("cannot compare: %s" % exc, file=sys.stderr)
    sys.exit(2)

def resource_block(name):
    match = re.search(r"resource %s .*?^}" % re.escape(name), bicep, re.M | re.S)
    if not match:
        raise ValueError("resource %s not found in main.bicep" % name)
    return match.group(0)

def capacity_of(block):
    token = re.search(r"capacity:\s*(\w+)", block).group(1)
    if token.isdigit():
        return int(token)
    match = re.search(
        r"param %s = int\(readEnvironmentVariable\('([A-Z_]+)', '(\d+)'\)\)"
        % re.escape(token),
        params,
    )
    if not match:
        raise ValueError("capacity param %s not found in main.bicepparam" % token)
    value = os.environ.get(match.group(1))
    return int(value) if value else int(match.group(2))

def desired(block):
    model_block = re.search(r"model:\s*\{(.*?)\}", block, re.S).group(1)
    name = re.search(r"name:\s*'([^']+)'", model_block).group(1)
    version = re.search(r"version:\s*'([^']+)'", model_block)
    if version:
        version_value = version.group(1)
    else:  # version is a param name (e.g. claudeModelVersion): resolve it
        token = re.search(r"version:\s*(\w+)", model_block).group(1)
        version_value = re.search(
            r"param %s string = '([^']+)'" % re.escape(token), bicep
        ).group(1)
    sku = re.search(r"sku:\s*\{.*?name:\s*'([^']+)'", block, re.S)
    return {
        "model": name,
        "version": version_value,
        "sku": sku.group(1),
        "capacity": capacity_of(block),
    }

# (key, resource, live deployments): the four GPT deployments plus
# Sonnet on its own account. Sonnet is only wanted when the
# organization name is set — otherwise the template skips it and so
# does this check, so a skip never strands a Sonnet that should be
# installed.
wanted = [
    ("mini", "miniDeployment", live_gpt),
    ("sol", "solDeployment", live_gpt),
    ("luna", "lunaDeployment", live_gpt),
    ("astra", "astraDeployment", live_gpt),
]
sonnet_wanted = bool(os.environ.get("CLAUDE_ORGANIZATION_NAME"))
if sonnet_wanted:
    wanted.append(("sonnet", "sonnetDeployment", live_claude))

try:
    results = []
    for key, resource, live in wanted:
        block = resource_block(resource)
        name = re.search(r"name:\s*'([^']+)'", block).group(1)
        want = desired(block)
        got = live.get(name)
        if got is None:
            results.append((key, "mismatch: %s: not deployed" % name))
            continue
        model = got.get("properties", {}).get("model", {})
        sku = got.get("sku", {})
        mismatches = []
        for field, actual, expected in (
            ("model", model.get("name"), want["model"]),
            ("version", model.get("version"), want["version"]),
            ("sku", sku.get("name"), want["sku"]),
            ("capacity", sku.get("capacity"), want["capacity"]),
        ):
            if actual != expected:
                mismatches.append(
                    "%s: %s is %r, template wants %r" % (name, field, actual, expected)
                )
        if mismatches:
            results.append((key, "mismatch: " + "; ".join(mismatches)))
        else:
            results.append((key, "match"))
    if not sonnet_wanted:
        results.append(("sonnet", "not-wanted"))
except Exception as exc:  # unreadable template shape: fail safe
    print("cannot compare: %s" % exc, file=sys.stderr)
    sys.exit(2)

print("\n".join("%s %s" % (key, status) for key, status in results))
PYEOF
}

MODELS_SKIP=false
SKIP_ARGS=()
GPT_ACCOUNT="$(az cognitiveservices account list --resource-group "$RESOURCE_GROUP" --query "[?starts_with(name, 'foundry-gpt')].name | [0]" -o tsv 2>/dev/null || true)"
CLAUDE_ACCOUNT="$(az cognitiveservices account list --resource-group "$RESOURCE_GROUP" --query "[?starts_with(name, 'foundry-claude')].name | [0]" -o tsv 2>/dev/null || true)"
if [ -n "$GPT_ACCOUNT" ]; then
  LIVE_GPT_JSON="$(az cognitiveservices account deployment list --resource-group "$RESOURCE_GROUP" --name "$GPT_ACCOUNT" -o json 2>/dev/null || true)"
  LIVE_CLAUDE_JSON=""
  if [ -n "$CLAUDE_ACCOUNT" ]; then
    LIVE_CLAUDE_JSON="$(az cognitiveservices account deployment list --resource-group "$RESOURCE_GROUP" --name "$CLAUDE_ACCOUNT" -o json 2>/dev/null || true)"
  fi
  if [ -n "$LIVE_GPT_JSON" ]; then
    if CHECK_RESULT="$(models_match_template "$LIVE_GPT_JSON" "$LIVE_CLAUDE_JSON")"; then
      # Per-model decisions: each matching GPT model is skipped with
      # its own toggle. A Sonnet mismatch means a full deploy (Sonnet
      # has no per-model toggle), and all four GPT models matching
      # means the whole model step is skipped (deployModels=false).
      # SKIP_ARGS stays empty when nothing matches, so the guard below
      # keeps the empty-array expansion off macOS bash 3.2 (set -u).
      SONNET_MISMATCH=false
      ALL_GPT_MATCH=true
      while IFS= read -r line; do
        case "$line" in
          "mini match") SKIP_ARGS+=(--parameters deployMini=false) ;;
          "sol match") SKIP_ARGS+=(--parameters deploySol=false) ;;
          "luna match") SKIP_ARGS+=(--parameters deployLuna=false) ;;
          "astra match") SKIP_ARGS+=(--parameters deployAstra=false) ;;
          "mini mismatch"*|"sol mismatch"*|"luna mismatch"*|"astra mismatch"*)
            ALL_GPT_MATCH=false
            printf '  %s\n' "$line" ;;
          "sonnet mismatch"*)
            SONNET_MISMATCH=true
            printf '  %s\n' "$line" ;;
        esac
      done <<< "$CHECK_RESULT"
      if [ "$SONNET_MISMATCH" = true ]; then
        # Full deploy: Sonnet has no per-model toggle, so the GPT
        # skip flags must not apply either — clear them.
        SKIP_ARGS=()
        echo "Sonnet differs from the template and has no per-model toggle; deploying all models."
      elif [ "$ALL_GPT_MATCH" = true ]; then
        MODELS_SKIP=true
        echo "All model deployments already match the template; skipping the model step (deployModels=false)."
      else
        echo "Skipping the model deployments that already match the template; deploying the rest:"
        if [ "${#SKIP_ARGS[@]}" -gt 0 ]; then
          # SKIP_ARGS holds ("--parameters", "deployX=false") pairs;
          # print the flag names, not the --parameters words.
          i=0
          while [ "$i" -lt "${#SKIP_ARGS[@]}" ]; do
            echo "  skipped: ${SKIP_ARGS[$((i + 1))]}"
            i=$((i + 2))
          done
        fi
      fi
    else
      echo "warning: could not compare live model deployments with the template; deploying all models." >&2
    fi
  else
    echo "warning: could not list live GPT model deployments; deploying all models." >&2
  fi
else
  echo "warning: no Foundry GPT account in $RESOURCE_GROUP yet; deploying all models." >&2
fi

# A deployment can report Failed while everything that matters
# landed: the GPT model deployments used to race each other (parallel
# PUTs on one Cognitive Services account) and the loser failed with
# RequestConflict. They are chained in main.bicep now, and the
# check-first step above skips the ones that already match — but
# the tolerance stays as a safety net for any residual conflict.
# Under set -e that Failed record used to kill the script here,
# before the token and webhook sections ever ran (Dec 2, 2026: the
# webhook was never registered and no webhook output appeared at
# all). So run the deployment capturing its status, and fail loudly
# only when some operation failed for a reason other than
# RequestConflict.
DEPLOY_ARGS=(--resource-group "$RESOURCE_GROUP" --template-file main.bicep --parameters main.bicepparam)
if [ "$MODELS_SKIP" = true ]; then
  DEPLOY_ARGS+=(--parameters deployModels=false)
elif [ "${#SKIP_ARGS[@]}" -gt 0 ]; then
  # Per-model skips only: later --parameters override the bicepparam
  # values for the same parameter, so a matching model is skipped
  # while the rest deploy normally.
  DEPLOY_ARGS+=("${SKIP_ARGS[@]}")
fi
set +e
RESULT="$(az deployment group create \
  "${DEPLOY_ARGS[@]}" \
  --query properties.outputs -o json)"
DEPLOY_STATUS=$?
set -e
if [ "$DEPLOY_STATUS" -ne 0 ]; then
  FAILED_CODES="$(az deployment operation group list -g "$RESOURCE_GROUP" -n main --query "[?properties.provisioningState=='Failed'].properties.statusMessage.error.code" -o tsv)" || { echo "error: deployment failed and the failure list could not be read; stopping." >&2; exit 1; }
  NON_CONFLICT_FAILURES="$(echo "$FAILED_CODES" | grep -v -e '^RequestConflict$' -e '^$' || true)"
  if [ -n "$NON_CONFLICT_FAILURES" ]; then
    echo "error: deployment failed with errors other than the known parallel-PUT conflict: $NON_CONFLICT_FAILURES" >&2
    exit 1
  fi
  echo "warning: deployment reported Failed, but the only failures are the known parallel-PUT RequestConflict no-op; continuing." >&2
fi

KEY_VAULT_NAME="$(echo "$RESULT" | python3 -c 'import json,sys; print(json.load(sys.stdin)["keyVaultName"]["value"])' 2>/dev/null || true)"
if [ -z "$KEY_VAULT_NAME" ]; then
  # The deployment reported Failed (or printed no outputs), so the
  # vault name cannot come from its outputs — fall back to the vault
  # that already exists in the resource group.
  KEY_VAULT_NAME="$(az keyvault list --resource-group "$RESOURCE_GROUP" --query "[0].name" -o tsv 2>/dev/null || true)"
fi
[ -n "$KEY_VAULT_NAME" ] || { echo "error: cannot determine the Key Vault name." >&2; exit 1; }

# GitHub token: the crew's classic PAT (repo scope), stored as
# foundry-agent-crew-gh-pat-repo. Skips when the vault already has it;
# warns and skips when no token was supplied. The token value is never printed.
# The vault is RBAC-only and the template gives the crew read access
# only, so the deployer needs Key Vault Secrets Officer to store the
# token (Nov 19: the first deploy failed ForbiddenByRbac here until
# the role was granted manually). Grant it idempotently first.
if az keyvault secret show --vault-name "$KEY_VAULT_NAME" --name foundry-agent-crew-gh-pat-repo >/dev/null 2>&1; then
  echo "foundry-agent-crew-gh-pat-repo already in Key Vault $KEY_VAULT_NAME; skipping."
elif [ -n "${GITHUB_CREW_TOKEN:-}" ]; then
  DEPLOYER_OID="$(az ad signed-in-user show --query id -o tsv)"
  VAULT_SCOPE="/subscriptions/$SUBSCRIPTION_ID/resourceGroups/$RESOURCE_GROUP/providers/Microsoft.KeyVault/vaults/$KEY_VAULT_NAME"
  if [ -z "$(az role assignment list --assignee "$DEPLOYER_OID" --role "Key Vault Secrets Officer" --scope "$VAULT_SCOPE" --query "[0].id" -o tsv)" ]; then
    az role assignment create --assignee "$DEPLOYER_OID" --role "Key Vault Secrets Officer" --scope "$VAULT_SCOPE" -o none
    echo "Granted Key Vault Secrets Officer on $KEY_VAULT_NAME to the deployer; waiting 45s for propagation..."
    sleep 45
  fi
  az keyvault secret set --vault-name "$KEY_VAULT_NAME" --name foundry-agent-crew-gh-pat-repo --value "$GITHUB_CREW_TOKEN" -o none
  unset GITHUB_CREW_TOKEN
  echo "Stored foundry-agent-crew-gh-pat-repo in Key Vault $KEY_VAULT_NAME."
else
  echo "warning: GITHUB_CREW_TOKEN not set and foundry-agent-crew-gh-pat-repo is not in the vault; the crew cannot reach GitHub until it is stored." >&2
  echo "  Create the classic token in the GitHub web UI (Settings -> Developer settings -> Personal access tokens -> Tokens (classic)), repo scope, for agent-crew only, then run:" >&2
  echo "    az keyvault secret set --vault-name $KEY_VAULT_NAME --name foundry-agent-crew-gh-pat-repo --value \"\$TOKEN\" -o none" >&2
fi

# Reviewer token: the muse-code-agent classic token (public_repo scope),
# stored as ReviewerGitHubToken. Same shape as the crew token above:
# skips when the vault already has it, stores it when supplied, warns
# when neither. The token value is never printed.
if az keyvault secret show --vault-name "$KEY_VAULT_NAME" --name ReviewerGitHubToken >/dev/null 2>&1; then
  echo "ReviewerGitHubToken already in Key Vault $KEY_VAULT_NAME; skipping."
elif [ -n "${REVIEWER_GITHUB_TOKEN:-}" ]; then
  # Same grant as the crew token above: needed when the crew token
  # already existed (so its block never granted the role to this
  # deployer) and this is a fresh vault secret for them.
  DEPLOYER_OID="$(az ad signed-in-user show --query id -o tsv)"
  VAULT_SCOPE="/subscriptions/$SUBSCRIPTION_ID/resourceGroups/$RESOURCE_GROUP/providers/Microsoft.KeyVault/vaults/$KEY_VAULT_NAME"
  if [ -z "$(az role assignment list --assignee "$DEPLOYER_OID" --role "Key Vault Secrets Officer" --scope "$VAULT_SCOPE" --query "[0].id" -o tsv)" ]; then
    az role assignment create --assignee "$DEPLOYER_OID" --role "Key Vault Secrets Officer" --scope "$VAULT_SCOPE" -o none
    echo "Granted Key Vault Secrets Officer on $KEY_VAULT_NAME to the deployer; waiting 45s for propagation..."
    sleep 45
  fi
  az keyvault secret set --vault-name "$KEY_VAULT_NAME" --name ReviewerGitHubToken --value "$REVIEWER_GITHUB_TOKEN" -o none
  unset REVIEWER_GITHUB_TOKEN
  echo "Stored ReviewerGitHubToken in Key Vault $KEY_VAULT_NAME."
else
  echo "warning: REVIEWER_GITHUB_TOKEN not set and ReviewerGitHubToken is not in the vault; the reviewer cannot post formal GitHub reviews until it is stored." >&2
  echo "  Create the classic token in the GitHub web UI (Settings -> Developer settings -> Personal access tokens -> Tokens (classic)), public_repo scope, then run:" >&2
  echo "    az keyvault secret set --vault-name $KEY_VAULT_NAME --name ReviewerGitHubToken --value \"\$TOKEN\" -o none" >&2
fi

# Webhook: the receiver lives in the container app, so GitHub needs a
# webhook pointing at its ingress FQDN. The secret was ensured before
# the deployment (step 4); ensure it again here in case it is still
# missing (a true first bootstrap never reaches this line — the
# deployment fails first, and the re-run's step 4 creates the secret).
# The same value is handed to GitHub for the webhook config. The secret
# value is never printed. Re-running is safe: an existing secret is
# reused, and an existing receiver webhook is updated rather than duplicated.
# Without gh, the script prints the manual steps instead of failing
# the deploy.
ensure_webhook_secret "$KEY_VAULT_NAME"

# Register the webhook (issues events only) against the app's ingress
# FQDN. Best-effort: a missing FQDN (ingress off) or a missing gh
# warns and prints the manual steps instead of failing the deploy.
if [ -n "${WEBHOOK_SECRET:-}" ]; then
  WEBHOOK_FQDN="$(az containerapp show -g "$RESOURCE_GROUP" -n "ca-$BASE_NAME" --query properties.configuration.ingress.fqdn -o tsv 2>/dev/null || true)"
  if [ -z "$WEBHOOK_FQDN" ] || [ "$WEBHOOK_FQDN" = "null" ]; then
    echo "warning: no ingress FQDN for ca-$BASE_NAME — the webhook cannot be registered until ingress is on." >&2
    echo "  After ingress is on, register it by hand:" >&2
    echo "    FQDN=\$(az containerapp show -g $RESOURCE_GROUP -n ca-$BASE_NAME --query properties.configuration.ingress.fqdn -o tsv)" >&2
    echo "    SECRET=\$(az keyvault secret show --vault-name $KEY_VAULT_NAME --name $WEBHOOK_SECRET_NAME --query value -o tsv)" >&2
    echo "    gh api repos/$GITHUB_REPO/hooks --method POST -f name=web -F active=true -f 'events[]=issues' -f \"config[url]=https://\$FQDN/\" -f 'config[content_type]=json' -f \"config[secret]=\$SECRET\" -f 'config[insecure_ssl]=0'" >&2
  elif command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
    WEBHOOK_URL="https://$WEBHOOK_FQDN/"
    echo "gh account: $(gh api user --jq .login)"
    HOOK_IDS="$(gh api "repos/$GITHUB_REPO/hooks" --jq '.[] | select(.config.url | test("azurecontainerapps\\.io")) | .id')"
    HOOK_COUNT="$(echo "$HOOK_IDS" | grep -c . || true)"
    if [ "$HOOK_COUNT" -gt 1 ]; then
      echo "warning: more than one receiver webhook found ($HOOK_IDS) — not guessing; update the right one by hand." >&2
    elif [ "$HOOK_COUNT" -eq 1 ]; then
      echo "Updating existing receiver webhook $HOOK_IDS to $WEBHOOK_URL."
      if ! gh api "repos/$GITHUB_REPO/hooks/$HOOK_IDS" --method PATCH -F active=true -f 'events[]=issues' -f "config[url]=$WEBHOOK_URL" -f 'config[content_type]=json' -f "config[secret]=$WEBHOOK_SECRET" -f 'config[insecure_ssl]=0' >/dev/null; then
        echo "warning: webhook update failed; register it by hand:" >&2
        echo "    SECRET=\$(az keyvault secret show --vault-name $KEY_VAULT_NAME --name $WEBHOOK_SECRET_NAME --query value -o tsv)" >&2
        echo "    gh api repos/$GITHUB_REPO/hooks --method POST -f name=web -F active=true -f 'events[]=issues' -f \"config[url]=$WEBHOOK_URL\" -f 'config[content_type]=json' -f \"config[secret]=\$SECRET\" -f 'config[insecure_ssl]=0'" >&2
      fi
    else
      echo "Creating webhook for $WEBHOOK_URL."
      if ! gh api "repos/$GITHUB_REPO/hooks" --method POST -f name=web -F active=true -f 'events[]=issues' -f "config[url]=$WEBHOOK_URL" -f 'config[content_type]=json' -f "config[secret]=$WEBHOOK_SECRET" -f 'config[insecure_ssl]=0' >/dev/null; then
        echo "warning: webhook creation failed; register it by hand:" >&2
        echo "    SECRET=\$(az keyvault secret show --vault-name $KEY_VAULT_NAME --name $WEBHOOK_SECRET_NAME --query value -o tsv)" >&2
        echo "    gh api repos/$GITHUB_REPO/hooks --method POST -f name=web -F active=true -f 'events[]=issues' -f \"config[url]=$WEBHOOK_URL\" -f 'config[content_type]=json' -f \"config[secret]=\$SECRET\" -f 'config[insecure_ssl]=0'" >&2
      fi
    fi
    gh api "repos/$GITHUB_REPO/hooks" --jq '.[] | {id, url: .config.url, active, events}'
  else
    echo "warning: gh CLI not found or not authenticated; the webhook was not registered." >&2
    echo "  Register it by hand:" >&2
    echo "    FQDN=\$(az containerapp show -g $RESOURCE_GROUP -n ca-$BASE_NAME --query properties.configuration.ingress.fqdn -o tsv)" >&2
    echo "    SECRET=\$(az keyvault secret show --vault-name $KEY_VAULT_NAME --name $WEBHOOK_SECRET_NAME --query value -o tsv)" >&2
    echo "    gh api repos/$GITHUB_REPO/hooks --method POST -f name=web -F active=true -f 'events[]=issues' -f \"config[url]=https://\$FQDN/\" -f 'config[content_type]=json' -f \"config[secret]=\$SECRET\" -f 'config[insecure_ssl]=0'" >&2
  fi
  unset WEBHOOK_SECRET
fi

echo
echo "Done. Key outputs:"
if [ -n "${RESULT:-}" ]; then
  echo "$RESULT" | python3 -c 'import json,sys; [print("  %s: %s" % (k, v["value"])) for k, v in json.load(sys.stdin).items()]'
else
  echo "  (no deployment outputs: the deployment reported Failed — see the warning above. The Key Vault is $KEY_VAULT_NAME.)"
fi
echo
echo "Next steps:"
echo "  1. If the Claude deployment was skipped, set CLAUDE_ORGANIZATION_NAME"
echo "     in .env and re-run this script. Claude also needs an Enterprise"
echo "     or MCA-E subscription per the Anthropic terms; on any other"
echo "     subscription type the Claude deployment is the most likely to"
echo "     fail — that is an eligibility question, not a template bug."
echo "  2. If a model deployment failed on quota, request TPM quota in the"
echo "     portal (Foundry -> Quotas) for that model in its region, then"
echo "     re-run this script."
echo "  3. The container app now runs the sha-tagged image deployed above"
echo "     (from the current checkout, or CREW_CONTAINER_IMAGE if set)."
echo "     The placeholder applies only on a true bootstrap (no git"
echo "     checkout, no image override). Never deploy :latest: an"
echo "     unchanged :latest string mints no new revision, and a"
echo "     :latest pull can resolve stale."
echo "  4. Optional manual cleanup (there is no automatic deletion):"
echo "       az group delete --name $RESOURCE_GROUP --yes --no-wait"
echo "  5. AZURE_DEPLOY_CREDENTIALS is set in $GITHUB_REPO by this script"
echo "     (or printed above for manual copy if gh was unavailable)."
