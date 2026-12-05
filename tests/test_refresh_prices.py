"""Azure Retail Prices auto-refresh (scripts/refresh-model-prices.py,
issue #270, part 2).

The script is loaded from its file (scripts/ is not a package);
the Retail Prices API is faked — no network is touched. The live
run (real API, deepseek-v4/v3.2 seeded into crew/model_prices.json)
was done by hand during the PR and is recorded in the PR body.
"""

from __future__ import annotations

import importlib.util
import json
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "refresh-model-prices.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("refresh_model_prices", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def refresh_mod():
    return _load_script()


def _item(meter, price, region="useast", unit="1K", service="Foundry Models"):
    return {
        "meterName": meter,
        "retailPrice": price,
        "unitOfMeasure": unit,
        "armRegionName": region,
        "serviceName": service,
    }


def _table(tmp_path):
    path = tmp_path / "model_prices.json"
    path.write_text(
        json.dumps(
            {
                "usd_per_million_tokens": {
                    "gpt-6-2-sol": {
                        "input": 2.0,
                        "cached_input": 0.1,
                        "cache_write_input": 2.5,
                        "output": 10.0,
                    }
                },
                "aliases": {"gpt-6.2-sol": "gpt-6-2-sol"},
            }
        )
    )
    return path


def test_dedup_meters_takes_lowest_regional_price(refresh_mod):
    items = [
        _item("FW DeepSeek-V4-Pro Inp DZ Tokens", 0.00193, "useast"),
        _item("FW DeepSeek-V4-Pro Inp DZ Tokens", 0.001925, "westeurope"),
        _item("FW DeepSeek-V4-Pro Inp DZ Tokens", 0.00193, "eastus2"),
    ]
    assert refresh_mod.dedup_meters(items) == {
        "FW DeepSeek-V4-Pro Inp DZ Tokens": 0.001925
    }


def test_dedup_meters_skips_non_token_units_and_missing_prices(refresh_mod):
    items = [
        _item("FW DeepSeek-V4-Pro Inp DZ Tokens", 0.001925, unit="1K"),
        _item("FW DeepSeek-V4-Pro Inp DZ Tokens", None, region="useast2"),
        _item("Some FineTune Job", 5.0, unit="1 Hour"),
    ]
    assert refresh_mod.dedup_meters(items) == {
        "FW DeepSeek-V4-Pro Inp DZ Tokens": 0.001925
    }


def test_collect_rates_maps_meters_and_falls_back(refresh_mod):
    meters = {
        "FW DeepSeek-V4-Pro Inp DZ Tokens": 0.001925,
        "FW DeepSeek-V4-Pro Outp DZ Tokens": 0.003828,
        "FW DeepSeek-V4-Pro Ch Inp DZ Tokens": 0.000165,
        # No cache-write meter exists for DeepSeek: it falls back to
        # the input rate.
    }
    rates, skipped = refresh_mod.collect_rates(meters)
    assert rates == {
        "deepseek-v4": {
            "input": 1.925,
            "cached_input": 0.165,
            "cache_write_input": 1.925,
            "output": 3.828,
        }
    }
    assert skipped == []


def test_collect_rates_drops_incomplete_deployments(refresh_mod):
    # Input only, no output meter: not a usable price row.
    meters = {"FW DeepSeek-V4-Pro Inp DZ Tokens": 0.001925}
    rates, skipped = refresh_mod.collect_rates(meters)
    assert rates == {}
    assert skipped == []


def test_collect_rates_skips_unmapped_meters(refresh_mod):
    meters = {"FW Llama-4-Scout Inp DZ Tokens": 0.0001}
    rates, skipped = refresh_mod.collect_rates(meters)
    assert rates == {}
    assert skipped == ["FW Llama-4-Scout Inp DZ Tokens"]


def test_refresh_writes_table_and_preserves_existing(refresh_mod, tmp_path):
    table = _table(tmp_path)
    items = [
        _item("FW DeepSeek-V4-Pro Inp DZ Tokens", 0.001925),
        _item("FW DeepSeek-V4-Pro Outp DZ Tokens", 0.003828),
        _item("FW DeepSeek-V4-Pro Ch Inp DZ Tokens", 0.000165),
    ]
    changed = refresh_mod.refresh(table, items)
    assert changed == {
        "deepseek-v4": {
            "input": 1.925,
            "cached_input": 0.165,
            "cache_write_input": 1.925,
            "output": 3.828,
        }
    }
    data = json.loads(table.read_text())
    assert data["usd_per_million_tokens"]["deepseek-v4"] == {
        "input": 1.925,
        "cached_input": 0.165,
        "cache_write_input": 1.925,
        "output": 3.828,
    }
    # Existing deployments and aliases are preserved untouched.
    assert data["usd_per_million_tokens"]["gpt-6-2-sol"]["output"] == 10.0
    assert data["aliases"] == {"gpt-6.2-sol": "gpt-6-2-sol"}


def test_refresh_no_change_when_prices_match(refresh_mod, tmp_path):
    table = _table(tmp_path)
    items = [
        _item("FW DeepSeek-V4-Pro Inp DZ Tokens", 0.001925),
        _item("FW DeepSeek-V4-Pro Outp DZ Tokens", 0.003828),
        _item("FW DeepSeek-V4-Pro Ch Inp DZ Tokens", 0.000165),
    ]
    assert refresh_mod.refresh(table, items) == {
        "deepseek-v4": {
            "input": 1.925,
            "cached_input": 0.165,
            "cache_write_input": 1.925,
            "output": 3.828,
        }
    }
    assert refresh_mod.refresh(table, items) == {}


def test_fetch_prices_follows_pagination(refresh_mod, monkeypatch):
    pages = [
        {"Items": [_item("FW DeepSeek-V4-Pro Inp DZ Tokens", 0.001925)], "NextPageLink": "page2"},
        {"Items": [_item("FW DeepSeek-V4-Pro Outp DZ Tokens", 0.003828)], "NextPageLink": None},
    ]
    calls: list = []

    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(self._payload).encode()

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url if hasattr(request, "full_url") else str(request))
        return FakeResponse(pages[len(calls) - 1])

    monkeypatch.setattr(refresh_mod.urllib.request, "urlopen", fake_urlopen)
    items = refresh_mod.fetch_prices()
    assert len(items) == 2
    assert len(calls) == 2
    assert "Foundry%20Models" in calls[0]


def test_fetch_prices_fails_loudly_on_http_error(refresh_mod, monkeypatch):
    def fake_urlopen(request, timeout=None):
        raise urllib.error.HTTPError(
            "https://prices.azure.com/api/retail/prices", 500, "boom", {}, None
        )

    monkeypatch.setattr(refresh_mod.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(urllib.error.HTTPError):
        refresh_mod.fetch_prices()
