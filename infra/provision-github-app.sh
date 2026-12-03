#!/usr/bin/env bash
# Provision the GitHub App that mints scoped per-task tokens for the
# agent-crew sandbox builder, and store its private key (PEM) in Key Vault.
#
# What it does:
#   1. Creates the App via the GitHub App Manifest flow. GitHub has no API
#      to create an App outright — the manifest flow is the only
#      programmatic path. The script builds the manifest, opens the
#      creation page in your browser, and you click Create. It then
#      exchanges the one-time code for the App ID + PEM via `gh api`.
#   2. Stores the PEM in Key Vault as `agent-crew-gh-private-app-key`.
#   3. Opens the App installation page; you install it on
#      warni001/agent-crew only. The script then reads the installation
#      ID via `gh api`.
#   4. Prints the App ID, installation ID, and the deploy.sh command
#      that applies the candidate Bicep (PR #249) with those IDs.
#
# Run on your Mac (where `gh` is authed as warni001 and `az` is signed
# in as Katie), not on the assistant VM. The VM's `az` is the deploy
# service principal, which cannot write vault secrets as a user.
# Never print the PEM or any secret: the script writes the PEM to a
# temp file, stores it, and deletes the file on exit.
#
# Prereqs: gh, az, python3. The App name must be unique on GitHub;
# if it is taken, the creation step fails and you change APP_NAME below.
set -euo pipefail

APP_NAME="${APP_NAME:-agent-crew-gh-private-app-key}"
SECRET_NAME="${SECRET_NAME:-agent-crew-gh-private-app-key}"
REPO="${REPO:-warni001/agent-crew}"
RESOURCE_GROUP="${RESOURCE_GROUP:-rg-agent-crew}"
SUBSCRIPTION_ID="${SUBSCRIPTION_ID:-216e0be0-1479-4f6b-b773-2ccaac677382}"
# The image currently deployed in production (revision deploy-6b22e16-a1).
# The pre-merge gate keeps production on it while the candidate Bicep lands.
CURRENT_IMAGE="${CURRENT_IMAGE:-ghcr.io/warni001/agent-crew:sha-6b22e16}"
REPO_URL="https://github.com/${REPO}"

WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT

fail() { echo "error: $*" >&2; exit 1; }

echo "== Preflight =="
command -v gh >/dev/null || fail "gh CLI not found."
command -v az >/dev/null || fail "Azure CLI not found."
command -v python3 >/dev/null || fail "python3 not found."
gh auth status >/dev/null 2>&1 || fail "gh is not authenticated. Run: gh auth login"
GH_LOGIN="$(gh api user --jq .login)"
[ "$GH_LOGIN" = "warni001" ] || fail "gh is authed as '$GH_LOGIN', not warni001. The App must be owned by warni001."
az account show >/dev/null 2>&1 || fail "az is not signed in. Run: az login"
USER_TYPE="$(az account show --query user.type -o tsv)"
[ "$USER_TYPE" = "user" ] || fail "az is signed in as a $USER_TYPE, not a user. Run this on your Mac as Katie."
az account set --subscription "$SUBSCRIPTION_ID" 2>/dev/null || fail "cannot set subscription $SUBSCRIPTION_ID."
echo "Subscription: $(az account show --query '{name:name, id:id}' -o tsv)"

VAULT_NAME="$(az keyvault list --resource-group "$RESOURCE_GROUP" --query "[0].name" -o tsv 2>/dev/null || true)"
[ -n "$VAULT_NAME" ] || fail "no Key Vault in $RESOURCE_GROUP."
echo "Key Vault: $VAULT_NAME"

if az keyvault secret show --vault-name "$VAULT_NAME" --name "$SECRET_NAME" >/dev/null 2>&1; then
  fail "secret $SECRET_NAME already exists in $VAULT_NAME. Reuse the existing App (its ID is in the GitHub UI under Settings > Developer settings > GitHub Apps), or delete the secret first: az keyvault secret delete --vault-name $VAULT_NAME --name $SECRET_NAME"
fi

echo
echo "== Step 1: create the GitHub App '$APP_NAME' =="
echo "GitHub cannot create an App by API alone, so this uses the manifest"
echo "flow: the script opens a pre-filled creation page, you click"
echo "'Create GitHub App', and GitHub redirects you back with a one-time code."
STATE="$(openssl rand -hex 8 2>/dev/null || echo "setup-$$")"
python3 - "$WORK_DIR/manifest.html" "$APP_NAME" "$REPO_URL" "$STATE" <<'PYEOF'
import json, sys
html_path, app_name, repo_url, state = sys.argv[1:5]
manifest = {
    "name": app_name,
    "url": repo_url,
    "hook_attributes": {"url": repo_url, "active": False},
    "redirect_url": repo_url,
    "public": False,
    "default_permissions": {"contents": "write", "pull_requests": "write"},
    "default_events": [],
}
html = (
    "<!doctype html>\n"
    "<title>Create GitHub App</title>\n"
    f'<form action="https://github.com/settings/apps/new?state={state}" method="post">\n'
    f"<input type=\"hidden\" name=\"manifest\" value='{json.dumps(manifest)}'>\n"
    "<button type=\"submit\">Create GitHub App</button>\n"
    "</form>\n"
    "<script>document.forms[0].submit();</script>\n"
)
with open(html_path, "w") as f:
    f.write(html)
PYEOF
if command -v open >/dev/null 2>&1; then
  open "$WORK_DIR/manifest.html"
elif command -v xdg-open >/dev/null 2>&1; then
  xdg-open "$WORK_DIR/manifest.html"
else
  echo "Open this file in your browser: $WORK_DIR/manifest.html"
fi
echo "Click 'Create GitHub App' in the browser. GitHub redirects you to"
echo "$REPO_URL with ?code=... in the address bar (the page itself loads"
echo "fine; only the code matters, and it expires in one hour)."
read -r -p "Paste the code from the redirect URL: " CODE
CODE="$(echo "$CODE" | tr -d '[:space:]')"
[ -n "$CODE" ] || fail "no code pasted."

echo "Exchanging the code for the App credentials..."
if ! gh api -X POST "app-manifests/${CODE}/conversions" > "$WORK_DIR/conversions.json" 2>"$WORK_DIR/conversions.err"; then
  echo "The exchange failed. The App itself was probably still created —" >&2
  echo "open https://github.com/settings/apps, find '$APP_NAME', note the App ID," >&2
  echo "generate a private key under 'Private keys', and save the downloaded" >&2
  echo ".pem. Then store it by hand:" >&2
  echo "  az keyvault secret set --vault-name $VAULT_NAME --name $SECRET_NAME --file <app.pem> -o none" >&2
  cat "$WORK_DIR/conversions.err" >&2
  exit 1
fi
APP_ID="$(python3 -c "import json; print(json.load(open('$WORK_DIR/conversions.json'))['id'])")"
APP_SLUG="$(python3 -c "import json; print(json.load(open('$WORK_DIR/conversions.json'))['slug'])")"
python3 -c "import json; open('$WORK_DIR/app.pem','w').write(json.load(open('$WORK_DIR/conversions.json'))['pem'])"
chmod 600 "$WORK_DIR/app.pem"
echo "App created: id $APP_ID, slug $APP_SLUG. (PEM captured; never printed.)"

echo
echo "== Step 2: store the PEM in Key Vault as $SECRET_NAME =="
# The deployer needs Key Vault Secrets Officer to store the secret
# (same idempotent grant deploy.sh uses for the webhook secret).
DEPLOYER_OID="$(az ad signed-in-user show --query id -o tsv)"
VAULT_SCOPE="/subscriptions/$SUBSCRIPTION_ID/resourceGroups/$RESOURCE_GROUP/providers/Microsoft.KeyVault/vaults/$VAULT_NAME"
if [ -z "$(az role assignment list --assignee "$DEPLOYER_OID" --role "Key Vault Secrets Officer" --scope "$VAULT_SCOPE" --query "[0].id" -o tsv)" ]; then
  az role assignment create --assignee "$DEPLOYER_OID" --role "Key Vault Secrets Officer" --scope "$VAULT_SCOPE" -o none
  echo "Granted Key Vault Secrets Officer on $VAULT_NAME; waiting 45s for propagation..."
  sleep 45
fi
az keyvault secret set --vault-name "$VAULT_NAME" --name "$SECRET_NAME" --file "$WORK_DIR/app.pem" -o none
az keyvault secret show --vault-name "$VAULT_NAME" --name "$SECRET_NAME" --query name -o tsv >/dev/null \
  || fail "secret $SECRET_NAME did not land in $VAULT_NAME."
echo "Stored $SECRET_NAME in Key Vault $VAULT_NAME."

echo
echo "== Step 3: install the App on $REPO only =="
INSTALL_URL="https://github.com/apps/${APP_SLUG}/installations/new"
if command -v open >/dev/null 2>&1; then
  open "$INSTALL_URL"
elif command -v xdg-open >/dev/null 2>&1; then
  xdg-open "$INSTALL_URL"
else
  echo "Open this URL in your browser: $INSTALL_URL"
fi
echo "Click Install next to your account, choose 'Only select repositories',"
echo "pick agent-crew, and Install. (Do not install it on all repositories.)"
INSTALLATION_ID=""
for _ in $(seq 1 20); do
  sleep 15
  INSTALLATION_ID="$(gh api "repos/${REPO}/installation" --jq '.id' 2>/dev/null || true)"
  if [ -z "$INSTALLATION_ID" ]; then
    INSTALLATION_ID="$(gh api user/installations --jq ".installations[] | select(.app_slug == \"$APP_SLUG\") | .id" 2>/dev/null | head -1 || true)"
  fi
  [ -n "$INSTALLATION_ID" ] && break
  echo "  ... waiting for the installation (up to 5 minutes) ..."
done
[ -n "$INSTALLATION_ID" ] || fail "no installation found for $REPO. Install the App on $REPO only, then read the ID with: gh api repos/${REPO}/installation --jq .id"
echo "Installation ID: $INSTALLATION_ID"

echo
echo "== Done =="
echo "  GitHub App ID:            $APP_ID"
echo "  GitHub App slug:          $APP_SLUG"
echo "  Installation ID:          $INSTALLATION_ID"
echo "  Key Vault secret:         $SECRET_NAME (in $VAULT_NAME)"
echo
echo "Next: apply the candidate Bicep (PR #249) with those IDs, keeping"
echo "production on the currently deployed image. From the repo root, on the"
echo "crew/task-248 checkout, as Katie:"
echo
echo "  export CREW_GITHUB_APP_ID=$APP_ID"
echo "  export CREW_GITHUB_APP_INSTALLATION_ID=$INSTALLATION_ID"
echo "  CREW_CONTAINER_IMAGE=$CURRENT_IMAGE infra/deploy.sh"
echo
echo "Then run the canary in docs/architecture.md (pre-merge gate for"
echo "PR #249) before merging it by hand."
