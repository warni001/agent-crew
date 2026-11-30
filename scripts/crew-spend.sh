#!/bin/bash
# Run from a checkout with the ledger dependencies installed and Azure login active.
set -euo pipefail
cd "$(dirname "$0")/.."
export CREW_LEDGER_TABLE_URL="$(az containerapp show -g rg-agent-crew -n ca-agent-crew --query "properties.template.containers[0].env[?name=='CREW_LEDGER_TABLE_URL'].value | [0]" -o tsv)"
python3 - <<'PY'
import os
from crew.ledger import TableError, TableLedger

try:
    rows = TableLedger(os.environ['CREW_LEDGER_TABLE_URL']).spend_entries()
except TableError as exc:
    raise SystemExit(str(exc)) from exc
if rows:
    row = rows[0]
    print(f"spent: ${row['usd']:.2f} (as of {row['ts']})")
else:
    print('no spend entries in ledger')
PY
