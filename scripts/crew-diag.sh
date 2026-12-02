#!/bin/bash
# Crew health diagnostics. Read-only: queries Azure + GitHub, changes nothing.
# Usage: bash scripts/crew-diag.sh
# Needs: the VM az venv (~/.local/share/az-venv/bin/az) and gh as warni001.
# The script sets both up itself (PATH + subscription); do not rely on shell defaults.

export PATH="$HOME/.local/share/az-venv/bin:$PATH"
az account set --subscription 216e0be0-1479-4f6b-b773-2ccaac677382 >/dev/null 2>&1

FOUNDRY_ID="/subscriptions/216e0be0-1479-4f6b-b773-2ccaac677382/resourceGroups/rg-agent-crew/providers/Microsoft.CognitiveServices/accounts/foundry-gpt-wi3vr36i"

echo "===== container revisions ====="
az containerapp revision list -g rg-agent-crew -n ca-agent-crew --query "[].{name:name, active:properties.active, health:properties.healthState, created:properties.createdTime}" -o table
echo
echo "===== latest logs, raw (last 30 lines, unfiltered) ====="
az containerapp logs show -g rg-agent-crew -n ca-agent-crew --tail 30
echo
echo "===== task progress (last 10) ====="
LOGS_TMP=$(mktemp)
if az containerapp logs show -g rg-agent-crew -n ca-agent-crew --tail 300 >"$LOGS_TMP" 2>&1; then
  grep -E "task (branch|finished|stalled|failed)|no task queued|tracked spend at startup" "$LOGS_TMP" | tail -10
else
  echo "log fetch failed:"
  cat "$LOGS_TMP"
fi
rm -f "$LOGS_TMP"
echo
echo "===== ledger spend (Table, latest checkpoint; stop is \$190) ====="
az storage entity query --account-name stagentcrewwi3vr36i --table-name CrewLedgerEvents --auth-mode login --filter "PartitionKey eq 'spend'" --num-results 1 -o json | jq -r '.items[0].Payload00 | fromjson | "usd: \(.usd)  ts: \(.ts)  by_model: \(.by_model | tojson)"'
echo
echo "===== open PRs ====="
gh pr list -R warni001/agent-crew --state open
echo
echo "===== open crew-task issues ====="
gh issue list -R warni001/agent-crew --label crew-task --state open
echo
echo "===== open stall records ====="
gh issue list -R warni001/agent-crew --state open --limit 50 --json number,title --jq '.[] | select(.title | startswith("[crew] Stalled")) | "\(.number) \(.title)"'
echo
echo "===== token usage, Foundry account (last 24h) ====="
# Portable UTC timestamps: GNU date (VM/Linux) uses -d, BSD date (macOS) uses -v.
if date -u -d '1 hour ago' +%Y-%m-%dT%H:%M:%SZ >/dev/null 2>&1; then
  START24=$(date -u -d '24 hours ago' +%Y-%m-%dT%H:%M:%SZ)
  END=$(date -u +%Y-%m-%dT%H:%M:%SZ)
else
  START24=$(date -u -v-24H +%Y-%m-%dT%H:%M:%SZ)
  END=$(date -u +%Y-%m-%dT%H:%M:%SZ)
fi
az monitor metrics list --resource "$FOUNDRY_ID" --metric TotalTokens InputTokens OutputTokens --interval PT1H --aggregation Total --start-time "$START24" --end-time "$END" -o table
echo
echo "===== 429s, Foundry account (last 1h, by status code) ====="
if date -u -d '1 hour ago' +%Y-%m-%dT%H:%M:%SZ >/dev/null 2>&1; then
  START1=$(date -u -d '1 hour ago' +%Y-%m-%dT%H:%M:%SZ)
else
  START1=$(date -u -v-1H +%Y-%m-%dT%H:%M:%SZ)
fi
az monitor metrics list --resource "$FOUNDRY_ID" --metric AzureOpenAIRequests --interval PT5M --aggregation Total --dimension StatusCode --start-time "$START1" --end-time "$END" -o table
