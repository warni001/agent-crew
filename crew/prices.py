"""Retail Prices catalog: find a deployment's rates by its name.

The crew's pricing table (crew/model_prices.json) only holds the
models actually selected. When a model is selected and its cost is
not in the table, the pricing lookup widens (issue #292): this
module fetches that model's meters from the Azure Retail Prices
catalog and builds its rate row, instead of the lookup erroring on
a missing price. The table stays small — only selected models are
ever added — and a model the catalog does not know still fails
loudly.

Meter naming is irregular ("DeepSeek V3.2" vs "DeepSeek-V4-Pro" vs
"DeepSeekV3.2", "Ch Inp" vs "Cache Inp" for cached input, "FW " vendor
prefixes, zone markers in inconsistent positions), so matching is by
normalized exact name only: lowercase, strip every non-alphanumeric
character, and compare. Use an explicit catalog name mapping when
names differ (e.g. "6-luna" vs "gpt-6-luna"). Without a mapping,
no match means no rate row; guessing could silently misprice calls.

Stdlib only (urllib + json + re + time). No crew import: the refresh
script (scripts/refresh-model-prices.py) loads this file directly,
and the crew's spend module imports it normally.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import TypedDict
from urllib.parse import quote


class ContextPriceRow(TypedDict):
    input_token_threshold: int
    shortco: dict[str, float]
    longco: dict[str, float]


PriceRow = dict[str, float] | ContextPriceRow

log = logging.getLogger(__name__)

# The $filter value must be percent-encoded (spaces, quotes) — a raw
# URL with spaces fails at the HTTP layer.
RETAIL_PRICES_URL = (
    "https://prices.azure.com/api/retail/prices?$filter="
    + quote("serviceName eq 'Foundry Models'", safe="")
)

#: Seconds the whole catalog fetch may take. The catalog is ~50
#: pages and takes ~1 minute when healthy; the bound keeps a slow
#: or hung catalog from stalling the crew's first call for a new
#: model indefinitely. Only paid once per unknown deployment per
#: process — after that the row is in the table.
FETCH_DEADLINE_SECONDS = 120.0

#: Per-request timeout for one catalog page.
FETCH_TIMEOUT_SECONDS = 30

_ZONE = r"(?:dz|gl|dzone|glbl|regnl)"
_CACHED_MARKER = r"(?:ch|cache|cd|cchd|cached)"
_TOKEN_UNIT = r"([0-9]+)([kmbt]?)"
_TOKEN_UNIT_RE = re.compile(_TOKEN_UNIT, re.IGNORECASE)
# <model> [context] <kind> [service tier] [zone] [denomination] Tokens.
_KIND_RE = re.compile(
    r"(?P<model>.*?)\s+"
    r"(?:(?P<context>shortco|shco|longco|loco)\s+)?"
    rf"(?P<kind>cd\s+wr|(?:{_CACHED_MARKER}\s*)?inp|outp|opt)\s*"
    r"(?:(?P<service>std|flex)\s+)?"
    rf"(?P<zone>{_ZONE})?\s*(?:{_TOKEN_UNIT})?\s*tokens",
    re.IGNORECASE,
)
_EXCLUDE = re.compile(r"\b(ft|training|batch)\b", re.IGNORECASE)
# Vendor prefix ("FW ") and a zone marker trailing the model portion
# ("GLM-5.3-Flash Gl Inp ...") are not part of the model name.
_LEADING_VENDOR = re.compile(r"^fw\s+", re.IGNORECASE)
_TRAILING_ZONE = re.compile(rf"\s+{_ZONE}$", re.IGNORECASE)


def normalize_name(name: str) -> str:
    """Lowercase, strip every non-alphanumeric character.

    "DeepSeek V3.2" and "deepseek-v3.2" both become "deepseekv32";
    "Llama 4 Maverick 17B" and "llama-4-maverick-17b" both become
    "llama4maverick17b". The comparison that decides whether a meter
    belongs to a deployment.
    """
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _parse_meter(meter_name: str) -> tuple[str, str, str, str, str] | None:
    if not isinstance(meter_name, str) or _EXCLUDE.search(meter_name):
        return None
    match = _KIND_RE.fullmatch(meter_name.lower())
    if not match:
        return None
    model = _LEADING_VENDOR.sub("", match["model"].strip())
    model = normalize_name(_TRAILING_ZONE.sub("", model))
    if not model:
        return None
    kind = match["kind"]
    if kind == "inp":
        kind = "input"
    elif kind in ("outp", "opt"):
        kind = "output"
    elif kind.startswith("cd") and kind.endswith("wr"):
        kind = "cache_write_input"
    else:
        kind = "cached_input"
    context = {"shortco": "short", "shco": "short", "longco": "long", "loco": "long"}
    zone = match["zone"] or ""
    zone = {"glbl": "gl", "dzone": "dz"}.get(zone, zone)
    return model, kind, context.get(match["context"], ""), match["service"] or "", zone


def parse_meter(meter_name: str) -> tuple[str, str] | None:
    """(normalized model, rate kind) for a chat-token meter, else None."""
    parsed = _parse_meter(meter_name)
    return parsed[:2] if parsed is not None else None


def dedup_meters(items: list[dict]) -> dict[str, float]:
    """Lowest USD-per-1M price per meterName across regions."""
    lowest: dict[str, float] = {}
    scale = {"": 0, "k": 3, "m": 6, "b": 9, "t": 12}
    for item in items:
        name = item.get("meterName")
        price = item.get("retailPrice")
        unit = item.get("unitOfMeasure")
        if not isinstance(name, str) or type(price) not in (int, float):
            continue
        match = _TOKEN_UNIT_RE.fullmatch(unit.strip()) if isinstance(unit, str) else None
        if not match:
            continue
        count = Decimal(match[1])
        amount = Decimal(str(price))
        if not count or not amount.is_finite() or amount < 0:
            continue
        # Convert in decimal to avoid float noise without rounding tiny rates to zero.
        rate = float(amount.scaleb(6 - scale[match[2].lower()]) / count)
        if rate < lowest.get(name, float("inf")):
            lowest[name] = rate
    return lowest


def row_from_kinds(kinds: dict[str, float]) -> dict[str, float] | None:
    """USD-per-1M rate row from one model's deduped kind prices.

    None when input or output is missing. Missing cache rates fall
    back to the input rate.
    """
    if "input" not in kinds or "output" not in kinds:
        return None
    return {
        "input": kinds["input"],
        "cached_input": kinds.get("cached_input", kinds["input"]),
        "cache_write_input": kinds.get("cache_write_input", kinds["input"]),
        "output": kinds["output"],
    }


#: Deployments with short/long context tiers from Std Global meters.
#: Luna and Astra both price above a 272K input-token threshold, so
#: their tiered meters need the same treatment here.
TIERED_DEPLOYMENTS = frozenset({"gpt-6-luna", "gpt-6-2-astra"})


def rates_for_deployments(
    meters: dict[str, float], deployments: dict[str, str]
) -> tuple[dict[str, PriceRow], list[str]]:
    """USD-per-1M rate rows for the requested deployments.

    ``meters`` is the deduped {meterName: price_per_1M} dict.
    ``deployments`` maps each deployment to the catalog model name
    to match — usually the deployment itself; a different display
    name covers catalog names that do not normalize to the
    deployment (e.g. {"mistral-large-3": "Large 3"}). Only the
    requested deployments are returned, so the table stays small.
    Returns (rates, skipped): rates keyed by deployment (only
    deployments with input and output), skipped the meter names
    that are not recognizable chat-token meters.
    """
    by_model: dict[str, dict[str, dict[str, float]]] = {}
    tiered_models = {
        normalize_name(deployments[deployment])
        for deployment in TIERED_DEPLOYMENTS
        if deployment in deployments
    }
    skipped: list[str] = []
    for meter_name, price_per_1m in meters.items():
        parsed = _parse_meter(meter_name)
        if parsed is None:
            skipped.append(meter_name)
            continue
        model, kind, context, service, zone = parsed
        if context or service:
            if model not in tiered_models or not context or (service, zone) != ("std", "gl"):
                continue
        # Empty context preserves untiered meters' cross-zone dedup.
        entry = by_model.setdefault(model, {}).setdefault(context, {})
        if price_per_1m < entry.get(kind, float("inf")):
            entry[kind] = price_per_1m
    rates: dict[str, PriceRow] = {}
    for deployment, display in deployments.items():
        contexts = by_model.get(normalize_name(display), {})
        if deployment in TIERED_DEPLOYMENTS:
            shortco = row_from_kinds(contexts.get("short", {}))
            longco = row_from_kinds(contexts.get("long", {}))
            if shortco is not None and longco is not None:
                rates[deployment] = {
                    "input_token_threshold": 272_000,
                    "shortco": shortco,
                    "longco": longco,
                }
        else:
            row = row_from_kinds(contexts.get("", {}))
            if row is not None:
                rates[deployment] = row
    return rates, sorted(skipped)


def rates_for_deployment(
    items: list[dict], deployment: str
) -> PriceRow | None:
    """USD-per-1M rate row for one deployment, from catalog items.

    None when the deployment's meters are not in the catalog, or
    when input or output is missing. Matching is normalized exact
    name only (see the module docstring) — never a prefix or a
    substring, which would conflate versioned variants (Kimi K3 vs
    Kimi K3.1) or product variants (DeepSeek-V4-Pro vs
    Deepseek-v4-Flash).
    """
    if not isinstance(deployment, str) or not deployment.strip():
        return None
    table = json.loads(Path(__file__).with_name("model_prices.json").read_text(encoding="utf-8"))
    display = table.get("catalog_names", {}).get(deployment, deployment)
    rates, _ = rates_for_deployments(dedup_meters(items), {deployment: display})
    return rates.get(deployment)


def fetch_catalog(
    url: str = RETAIL_PRICES_URL,
    *,
    deadline_seconds: float = FETCH_DEADLINE_SECONDS,
    timeout_seconds: int = FETCH_TIMEOUT_SECONDS,
) -> list[dict]:
    """All Retail Prices items for the service, following NextPageLink.

    Raises TimeoutError when the whole fetch exceeds the deadline,
    and propagates HTTP/URL errors from the API. Callers that must
    not fail a run on a catalog outage catch those and treat the
    deployment as unpriced.
    """
    items: list[dict] = []
    next_url: str | None = url
    deadline = time.monotonic() + deadline_seconds
    while next_url:
        if time.monotonic() > deadline:
            raise TimeoutError(
                f"Retail Prices catalog fetch exceeded {deadline_seconds:g}s"
            )
        with urllib.request.urlopen(next_url, timeout=timeout_seconds) as response:
            page = json.loads(response.read().decode("utf-8"))
        items.extend(page.get("Items", []))
        next_url = page.get("NextPageLink")
    return items


def fetch_deployment_rates(
    deployment: str,
    *,
    items: list[dict] | None = None,
) -> PriceRow | None:
    """USD-per-1M rate row for one deployment, fetched on demand.

    ``items`` injects the catalog items in tests; None fetches the
    live catalog. Returns None when the deployment is not in the
    catalog, when its meters lack input or output, or when the
    catalog cannot be reached — the caller turns None into the
    missing-price error. A fetch failure is logged, not raised,
    so a catalog outage degrades to "unpriced" instead of crashing
    the lookup with a network error.
    """
    if not isinstance(deployment, str) or not deployment.strip():
        return None
    try:
        catalog = items if items is not None else fetch_catalog()
    except Exception as exc:  # noqa: BLE001 - any catalog failure is "unpriced"
        log.warning("Retail Prices catalog fetch failed for %r: %s", deployment, exc)
        return None
    return rates_for_deployment(catalog, deployment)


__all__ = [
    "FETCH_DEADLINE_SECONDS",
    "FETCH_TIMEOUT_SECONDS",
    "RETAIL_PRICES_URL",
    "dedup_meters",
    "fetch_catalog",
    "fetch_deployment_rates",
    "normalize_name",
    "parse_meter",
    "rates_for_deployment",
    "rates_for_deployments",
    "row_from_kinds",
]
