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
character, and compare. A deployment whose catalog name does not
normalize to the deployment name (e.g. Mistral's catalog name is
just "Large 3", DeepSeek-V4-Pro vs deployment "deepseek-v4") is NOT
guessed — rates_for_deployment returns None and the caller fails
loudly naming the deployment. Guessing a price row for the wrong
model would silently misprice every call on it.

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
from urllib.parse import quote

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
# A chat-token meter: <model> [cached] <inp|outp|opt> [zone] [1M] Tokens.
# The model portion is everything before the rate kind. Fine-tune,
# training, and batch meters are excluded (they are not chat pricing).
_KIND_RE = re.compile(
    r"^(?P<model>.*?)\s+"
    rf"(?P<cached>{_CACHED_MARKER})?\s*"
    r"(?P<kind>inp|outp|opt)\s*"
    rf"(?P<zone>{_ZONE})?\s*(?P<onem>1m)?\s*tokens$",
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


def parse_meter(meter_name: str) -> tuple[str, str] | None:
    """(normalized model, rate kind) for a chat-token meter, else None.

    Kind is one of "input", "output", "cached_input". None means the
    meter is not chat-token pricing (an image, fine-tune, training,
    batch, provisioned, or reservation meter, or a name the pattern
    cannot read) — it is skipped, never guessed.
    """
    if not isinstance(meter_name, str) or "tokens" not in meter_name.lower():
        return None
    if _EXCLUDE.search(meter_name):
        return None
    match = _KIND_RE.match(meter_name)
    if not match:
        return None
    model = match.group("model").strip()
    model = _LEADING_VENDOR.sub("", model)
    model = _TRAILING_ZONE.sub("", model).strip()
    if not model:
        return None
    kind = match.group("kind").lower()
    kind = {"inp": "input", "outp": "output", "opt": "output"}[kind]
    if match.group("cached"):
        kind = "cached_input"
    return normalize_name(model), kind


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


def row_from_kinds(kinds: dict[str, float]) -> dict[str, float] | None:
    """USD-per-1M rate row from one model's deduped kind prices.

    None when input or output is missing — not a usable price row.
    No cached-input meter means cached_input falls back to the input
    rate (over-prices cached tokens, so the stop fires early — safe
    direction). No cache-write meter exists for these models, so
    cache_write_input falls back to the input rate (same as the
    refresh script always did).
    """
    if "input" not in kinds or "output" not in kinds:
        return None
    # round(..., 4) clears float noise from the x1000 conversion
    # (0.001925 * 1000 must read 1.925, not 1.9249999999999998).
    row = {
        "input": round(kinds["input"] * 1000, 4),
        "cached_input": round(kinds.get("cached_input", kinds["input"]) * 1000, 4),
        "cache_write_input": round(kinds["input"] * 1000, 4),
        "output": round(kinds["output"] * 1000, 4),
    }
    return row


def rates_for_deployments(
    meters: dict[str, float], deployments: dict[str, str]
) -> tuple[dict[str, dict[str, float]], list[str]]:
    """USD-per-1M rate rows for the requested deployments.

    ``meters`` is the deduped {meterName: price_per_1K} dict.
    ``deployments`` maps each deployment to the catalog model name
    to match — usually the deployment itself; a different display
    name covers catalog names that do not normalize to the
    deployment (e.g. {"mistral-large-3": "Large 3"}). Only the
    requested deployments are returned, so the table stays small.
    Returns (rates, skipped): rates keyed by deployment (only
    deployments with input and output), skipped the meter names
    that are not recognizable chat-token meters.
    """
    by_model: dict[str, dict[str, float]] = {}
    skipped: list[str] = []
    for meter_name, price_per_1k in meters.items():
        parsed = parse_meter(meter_name)
        if parsed is None:
            skipped.append(meter_name)
            continue
        model, kind = parsed
        entry = by_model.setdefault(model, {})
        # One meter per (model, kind) survives dedup; a duplicate
        # kind means two meter names normalized to the same model
        # and kind — keep the lowest price, same as the regional dedup.
        if kind not in entry or price_per_1k < entry[kind]:
            entry[kind] = price_per_1k
    rates: dict[str, dict[str, float]] = {}
    for deployment, display in deployments.items():
        kinds = by_model.get(normalize_name(display))
        if not kinds:
            continue
        row = row_from_kinds(kinds)
        if row is not None:
            rates[deployment] = row
    return rates, sorted(skipped)


def rates_for_deployment(
    items: list[dict], deployment: str
) -> dict[str, float] | None:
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
    rates, _ = rates_for_deployments(dedup_meters(items), {deployment: deployment})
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
) -> dict[str, float] | None:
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
