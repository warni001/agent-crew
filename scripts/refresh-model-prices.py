#!/usr/bin/env python3
"""Refresh crew/model_prices.json from the Azure Retail Prices API.

Operator-run step (not part of the crew hot path): the crew's spend
guardrails ($190 stop, $3/task cap) are priced from the bundled table,
so stale rates skew them. Run this when a model is added or when
rates are suspected stale:

    python3 scripts/refresh-model-prices.py [--dry-run]

What it does: fetches service "Foundry Models" from the public Retail
Prices API (no auth), follows pagination, dedups each meter across
regions, maps meters to deployments via METER_MAP below, converts
per-1K-token prices to per-1M, and updates the table in place.
Deployments already in the table but absent from the catalog (e.g.
the Azure OpenAI deployments gpt-6-2-sol / gpt-5-4-mini, which are
priced under a different service) are left untouched, as are aliases.

Mapping is explicit, not derived: meter naming is irregular
("DeepSeek V3.2" vs "DeepSeek-V4-Pro" vs "DeepSeekV3.2", "Ch Inp"
vs "Cache Inp" for cached input), so a meter with no mapping is
skipped and listed, not guessed. Add a row to METER_MAP when the
crew adopts a new Foundry model.

Price rules:
- Dedup takes the LOWEST regional price for a meter. Regional
  variance is a rounding artifact (e.g. V4-Pro input shows 0.001925
  in most regions and 0.00193 in some — the longer value is the true
  price and matches the Foundry pricing page).
- No cache-write meter exists for these models, so cache_write_input
  falls back to the input rate (same as spend.py used to do inline).
- No cached-input meter for a deployment means cached_input falls
  back to the input rate (over-prices cached tokens, so the stop
  fires early — safe direction).

Stdlib only (urllib + json). No crew import: the script must run from
a plain checkout without the crew's dependencies.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path
from urllib.parse import quote

# The $filter value must be percent-encoded (spaces, quotes) — a raw
# URL with spaces fails at the HTTP layer.
RETAIL_PRICES_URL = (
    "https://prices.azure.com/api/retail/prices?$filter="
    + quote("serviceName eq 'Foundry Models'", safe="")
)

# meterName -> (deployment, rate kind). Rate kinds are the keys of a
# model_prices.json rate row: input, output, cached_input.
# cache_write_input has no meter; it falls back to input (see above).
METER_MAP: dict[str, tuple[str, str]] = {
    "FW DeepSeek-V4-Pro Inp DZ Tokens": ("deepseek-v4", "input"),
    "FW DeepSeek-V4-Pro Outp DZ Tokens": ("deepseek-v4", "output"),
    "FW DeepSeek-V4-Pro Ch Inp DZ Tokens": ("deepseek-v4", "cached_input"),
    "FW DeepSeek V3.2 Inp DZ Tokens": ("deepseek-v3.2", "input"),
    "FW DeepSeek V3.2 Outp DZ Tokens": ("deepseek-v3.2", "output"),
    "FW DeepSeekV3.2 Cache Inp DZ Tokens": ("deepseek-v3.2", "cached_input"),
}


def fetch_prices(url: str = RETAIL_PRICES_URL) -> list[dict]:
    """All Retail Prices items for the service, following NextPageLink."""
    items: list[dict] = []
    next_url: str | None = url
    while next_url:
        with urllib.request.urlopen(next_url, timeout=60) as response:
            page = json.loads(response.read().decode("utf-8"))
        items.extend(page.get("Items", []))
        next_url = page.get("NextPageLink")
    return items


def dedup_meters(items: list[dict]) -> dict[str, float]:
    """Lowest per-1K price per meterName (one row per region)."""
    lowest: dict[str, float] = {}
    for item in items:
        name = item.get("meterName")
        price = item.get("retailPrice")
        if not isinstance(name, str) or not isinstance(price, (int, float)):
            continue
        if item.get("unitOfMeasure") != "1K":
            continue
        if name not in lowest or price < lowest[name]:
            lowest[name] = float(price)
    return lowest


def collect_rates(meters: dict[str, float]) -> tuple[dict[str, dict[str, float]], list[str]]:
    """Map meters to per-deployment rate rows (USD per 1M tokens).

    Returns (rates, skipped): rates keyed by deployment, skipped the
    meter names with no mapping. A deployment is only returned when
    input and output are both present; cached_input falls back to
    input, cache_write_input always falls back to input.
    """
    found: dict[str, dict[str, float]] = {}
    skipped: list[str] = []
    for name, price_per_1k in meters.items():
        mapped = METER_MAP.get(name)
        if mapped is None:
            skipped.append(name)
            continue
        deployment, kind = mapped
        # round(..., 4) clears float noise from the x1000 conversion
        # (0.001925 * 1000 must read 1.925, not 1.9249999999999998).
        found.setdefault(deployment, {})[kind] = round(price_per_1k * 1000, 4)
    rates: dict[str, dict[str, float]] = {}
    for deployment, row in found.items():
        if "input" not in row or "output" not in row:
            continue
        rates[deployment] = {
            "input": row["input"],
            "cached_input": row.get("cached_input", row["input"]),
            "cache_write_input": row["input"],
            "output": row["output"],
        }
    return rates, sorted(skipped)


def refresh(table_path: str | Path, items: list[dict]) -> dict[str, dict[str, float]]:
    """Update the table file from fetched API items; return what changed.

    Only deployments the mapping produced are written; everything
    else in the file (other deployments, aliases) is preserved.
    Returns {deployment: new rate row} for deployments whose row
    changed or was added.
    """
    table_path = Path(table_path)
    table = json.loads(table_path.read_text(encoding="utf-8"))
    rates, _skipped = collect_rates(dedup_meters(items))
    changed: dict[str, dict[str, float]] = {}
    rows = table.setdefault("usd_per_million_tokens", {})
    for deployment, row in rates.items():
        if rows.get(deployment) != row:
            rows[deployment] = row
            changed[deployment] = row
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
    args = parser.parse_args(argv)
    items = fetch_prices()
    meters = dedup_meters(items)
    rates, skipped = collect_rates(meters)
    if args.dry_run:
        table = json.loads(Path(args.table).read_text(encoding="utf-8"))
        rows = table.get("usd_per_million_tokens", {})
        changed = {d: r for d, r in rates.items() if rows.get(d) != r}
        for deployment, row in sorted(changed.items()):
            print(f"{deployment}: {row}")
        print(f"dry run: {len(changed)} deployment(s) would change; file untouched")
    else:
        changed = refresh(args.table, items)
        for deployment, row in sorted(changed.items()):
            print(f"{deployment}: {row}")
        print(f"wrote {args.table}: {len(changed)} deployment(s) changed")
    if skipped:
        print(f"skipped {len(skipped)} unmapped meter(s) (extend METER_MAP to track them):")
        for name in skipped[:20]:
            print(f"  {name}")
        if len(skipped) > 20:
            print(f"  ... and {len(skipped) - 20} more")
    return 0


if __name__ == "__main__":
    sys.exit(main())
