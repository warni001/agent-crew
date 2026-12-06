#!/usr/bin/env python3
"""Refresh crew/model_prices.json from the Azure Retail Prices API.

Operator-run step (not part of the crew hot path): the crew's spend
guardrails ($190 stop, $3/task cap) are priced from the bundled table,
so stale rates skew them. Run this when a model is added or when
rates are suspected stale:

    python3 scripts/refresh-model-prices.py [--dry-run] [--model DEPLOYMENT[=DISPLAY_NAME] ...]

What it does: fetches service "Foundry Models" from the public Retail
Prices API (no auth), follows pagination, dedups each meter across
regions, and updates the table in place. Deployments already in the
table but absent from the catalog (e.g. the Azure OpenAI deployments
gpt-6-2-sol / gpt-5-4-mini, which are priced under a different
service) are left untouched, as are aliases.

The table stays small: by default only the deployments already in
it are refreshed. A new model is added with --model, which widens
the filter for that deployment (issue #292) — no hand edit to a map
is needed to adopt a model. --model takes the deployment name, with
an optional catalog display name after "=" for catalog names that
do not normalize to the deployment (e.g. --model mistral-large-3="Large 3",
--model deepseek-v4="DeepSeek-V4-Pro"). Without "=", the deployment
name is resolved through the table's "catalog_names" section, or
matched directly if no mapping is recorded. A display name given
with "=" is recorded there for later refreshes. For example,
"gpt-6-luna" maps to the catalog's "6-luna".

Matching is by normalized exact name (crew/prices.py): lowercase,
strip every non-alphanumeric character, compare. A deployment whose
catalog name does not normalize to it is not guessed — it is left
out and reported, so a wrong price row is never written silently.

Price rules:
- Dedup takes the LOWEST regional price for a meter. Regional
  variance is a rounding artifact (e.g. V4-Pro input shows 0.001925
  in most regions and 0.00193 in some — the longer value is the true
  price and matches the Foundry pricing page).
- Meter prices are normalized to USD per 1M tokens before deduplication.
- Luna keeps separate ShortCo and LongCo rates from Std Global meters.
- If the selected row has no cache-write meter, cache_write_input
  falls back to the input rate.
- No cached-input meter for a deployment means cached_input falls
  back to the input rate (over-prices cached tokens, so the stop
  fires early — safe direction).

Stdlib only (urllib + json). No crew import: the catalog logic lives
in crew/prices.py (itself stdlib-only), loaded here by file path so
the script runs from a plain checkout without the crew's dependencies.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

# The $filter value must be percent-encoded (spaces, quotes) — a raw
# URL with spaces fails at the HTTP layer.
RETAIL_PRICES_URL = (
    "https://prices.azure.com/api/retail/prices?$filter="
    + quote("serviceName eq 'Foundry Models'", safe="")
)


def _load_prices():
    """Load crew/prices.py by file path (no crew package import)."""
    spec = importlib.util.spec_from_file_location(
        "crew_prices", Path(__file__).resolve().parents[1] / "crew" / "prices.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_prices = _load_prices()


def fetch_prices(url: str = RETAIL_PRICES_URL) -> list[dict]:
    """All Retail Prices items for the service, following NextPageLink."""
    return _prices.fetch_catalog(url)


def dedup_meters(items: list[dict]) -> dict[str, float]:
    """Lowest USD-per-1M price per meterName across regions."""
    return _prices.dedup_meters(items)


def collect_rates(
    meters: dict[str, float], deployments: dict[str, str]
) -> tuple[dict[str, _prices.PriceRow], list[str]]:
    """Derive rate rows for the requested deployments from deduped meters.

    ``meters`` is {meterName: price_per_1M}. ``deployments`` maps each
    deployment to the catalog model name to match (usually the
    deployment itself). Only the requested deployments are returned,
    so the table stays small. Returns (rates, skipped): rates keyed
    by deployment (only deployments with input and output), skipped
    the meter names that are not recognizable chat-token meters.
    """
    return _prices.rates_for_deployments(meters, deployments)


def _parse_model_spec(spec: str) -> tuple[str, str]:
    """Split a --model spec into (deployment, display name).

    "llama-4-maverick-17b" -> ("llama-4-maverick-17b", "llama-4-maverick-17b");
    'mistral-large-3="Large 3"' -> ("mistral-large-3", "Large 3").
    A display name quoted for the shell has its quotes stripped.
    """
    deployment, sep, display = spec.partition("=")
    if not deployment.strip():
        raise ValueError(f"--model names a deployment, got {spec!r}")
    deployment = deployment.strip()
    if not sep:
        return deployment, deployment
    display = display.strip()
    if len(display) >= 2 and display[0] == display[-1] and display[0] in ("'", '"'):
        display = display[1:-1]
    return deployment, display


def refresh(
    table_path: str | Path, items: list[dict], deployments: dict[str, str] | None = None
) -> dict[str, _prices.PriceRow]:
    """Update the table file from fetched API items; return what changed.

    Only the requested deployments are written. deployments=None
    means "the deployments already in the table", matched by their
    recorded catalog name (table "catalog_names") where one exists,
    else by the deployment name itself — a refresh never adds a
    model on its own, so the table stays small; a new model is added
    by passing it explicitly (the --model path). A display name
    given for a deployment is recorded in "catalog_names", so later
    refreshes keep matching it without repeating the name.
    Everything else in the file (other deployments, aliases) is
    preserved. Returns {deployment: new rate row} for deployments
    whose row changed or was added.
    """
    table_path = Path(table_path)
    table = json.loads(table_path.read_text(encoding="utf-8"))
    rows = table.setdefault("usd_per_million_tokens", {})
    catalog_names = table.setdefault("catalog_names", {})
    if deployments is None:
        deployments = {d: catalog_names.get(d, d) for d in rows}
    rates, _skipped = collect_rates(dedup_meters(items), deployments)
    changed: dict[str, _prices.PriceRow] = {}
    for deployment, row in rates.items():
        if rows.get(deployment) != row:
            rows[deployment] = row
            changed[deployment] = row
        display = deployments.get(deployment, deployment)
        if display != deployment and catalog_names.get(deployment) != display:
            catalog_names[deployment] = display
    table_path.write_text(json.dumps(table, indent=2) + "\n", encoding="utf-8")
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--table",
        default=str(Path(__file__).resolve().parents[1] / "crew" / "model_prices.json"),
        help="path to model_prices.json (default: repo crew/model_prices.json)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print what would change without writing the file",
    )
    parser.add_argument(
        "--model",
        action="append",
        default=[],
        metavar="DEPLOYMENT[=DISPLAY_NAME]",
        help="add/refresh one deployment (repeatable); DISPLAY_NAME is the "
        "catalog model name when it does not normalize to the deployment",
    )
    args = parser.parse_args(argv)
    table = json.loads(Path(args.table).read_text(encoding="utf-8"))
    rows = table.get("usd_per_million_tokens", {})
    catalog_names = table.get("catalog_names", {})
    deployments = {d: catalog_names.get(d, d) for d in rows}
    requested: list[str] = []
    for spec in args.model:
        deployment, display = _parse_model_spec(spec)
        deployments[deployment] = (
            display if "=" in spec else catalog_names.get(deployment, deployment)
        )
        requested.append(deployment)
    items = fetch_prices()
    meters = dedup_meters(items)
    rates, skipped = collect_rates(meters, deployments)
    if args.dry_run:
        changed = {d: r for d, r in rates.items() if rows.get(d) != r}
        for deployment, row in sorted(changed.items()):
            print(f"{deployment}: {row}")
        print(f"dry run: {len(changed)} deployment(s) would change; file untouched")
    else:
        changed = refresh(args.table, items, deployments)
        for deployment, row in sorted(changed.items()):
            print(f"{deployment}: {row}")
        print(f"wrote {args.table}: {len(changed)} deployment(s) changed")
    # Only explicitly requested models are reported as missing: a
    # table deployment absent from this catalog is expected (the
    # Azure OpenAI deployments are priced under a different service),
    # while a --model that is not found means the name is wrong or
    # the catalog does not carry it.
    missing = sorted(set(requested) - set(rates))
    if missing:
        print(f"not found in the catalog (no row written): {', '.join(missing)}")
    if skipped:
        print(f"skipped {len(skipped)} meter(s) that are not chat-token pricing:")
        for name in skipped[:20]:
            print(f"  {name}")
        if len(skipped) > 20:
            print(f"  ... and {len(skipped) - 20} more")
    return 0


if __name__ == "__main__":
    sys.exit(main())
