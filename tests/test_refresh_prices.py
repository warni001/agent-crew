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

from test_prices import LUNA_METERS, LUNA_RATES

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
        "FW DeepSeek-V4-Pro Inp DZ Tokens": 1.925
    }


def test_dedup_meters_skips_non_token_units_and_missing_prices(refresh_mod):
    items = [
        _item("FW DeepSeek-V4-Pro Inp DZ Tokens", 0.001925, unit="1K"),
        _item("FW DeepSeek-V4-Pro Inp DZ Tokens", None, region="useast2"),
        _item("Some FineTune Job", 5.0, unit="1 Hour"),
    ]
    assert refresh_mod.dedup_meters(items) == {
        "FW DeepSeek-V4-Pro Inp DZ Tokens": 1.925
    }


def test_collect_rates_maps_meters_and_falls_back(refresh_mod):
    meters = {
        "FW DeepSeek-V4-Pro Inp DZ Tokens": 1.925,
        "FW DeepSeek-V4-Pro Outp DZ Tokens": 3.828,
        "FW DeepSeek-V4-Pro Ch Inp DZ Tokens": 0.165,
        # No cache-write meter exists for DeepSeek: it falls back to
        # the input rate.
    }
    rates, skipped = refresh_mod.collect_rates(meters, {"deepseek-v4": "DeepSeek-V4-Pro"})
    assert rates == {
        "deepseek-v4": {
            "input": 1.925,
            "cached_input": 0.165,
            "cache_write_input": 1.925,
            "output": 3.828,
        }
    }
    assert skipped == []


def test_collect_rates_reproduces_deepseek_v32_rates(refresh_mod):
    # Both catalog spellings of the V3.2 meters ("DeepSeek V3.2" and
    # "DeepSeekV3.2") normalize to the same model, and the derived
    # row matches the bundled table — removing METER_MAP does not
    # change the two DeepSeek rows.
    meters = {
        "FW DeepSeek V3.2 Inp DZ Tokens": 0.62,
        "FW DeepSeek V3.2 Outp DZ Tokens": 1.85,
        "FW DeepSeekV3.2 Cache Inp DZ Tokens": 0.31,
    }
    rates, skipped = refresh_mod.collect_rates(meters, {"deepseek-v3.2": "deepseek-v3.2"})
    assert rates == {
        "deepseek-v3.2": {
            "input": 0.62,
            "cached_input": 0.31,
            "cache_write_input": 0.62,
            "output": 1.85,
        }
    }
    assert skipped == []


def test_collect_rates_drops_incomplete_deployments(refresh_mod):
    # Input only, no output meter: not a usable price row.
    meters = {"FW DeepSeek-V4-Pro Inp DZ Tokens": 1.925}
    rates, skipped = refresh_mod.collect_rates(meters, {"deepseek-v4": "DeepSeek-V4-Pro"})
    assert rates == {}
    assert skipped == []


def test_collect_rates_ignores_unselected_deployments(refresh_mod):
    # The table stays small: a catalog model that was not selected
    # is derived but not returned — only the requested deployment's
    # row comes back.
    meters = {
        "FW DeepSeek-V4-Pro Inp DZ Tokens": 1.925,
        "FW DeepSeek-V4-Pro Outp DZ Tokens": 3.828,
        "Grok-4 Inp DZone Tokens": 3.0,
        "Grok-4 Outp DZone Tokens": 16.5,
    }
    rates, skipped = refresh_mod.collect_rates(meters, {"deepseek-v4": "DeepSeek-V4-Pro"})
    assert set(rates) == {"deepseek-v4"}
    assert "grok-4" not in rates
    assert skipped == []


def test_collect_rates_skips_non_chat_meters(refresh_mod):
    # Fine-tune, training, and image meters are not chat-token
    # pricing: they land in skipped, never in a rate row.
    meters = {
        "FW DeepSeek-V4-Pro Inp DZ Tokens": 1.925,
        "FW DeepSeek-V4-Pro Outp DZ Tokens": 3.828,
        "Llama 4 Maverick 17B Inp FT DZ Tokens": 0.1,
        "Flux 1.1 Pro glbl Images": 0.05,
    }
    rates, skipped = refresh_mod.collect_rates(meters, {"deepseek-v4": "DeepSeek-V4-Pro"})
    assert set(rates) == {"deepseek-v4"}
    assert skipped == [
        "Flux 1.1 Pro glbl Images",
        "Llama 4 Maverick 17B Inp FT DZ Tokens",
    ]


def test_collect_rates_accepts_a_display_name(refresh_mod):
    # A catalog name that does not normalize to the deployment
    # (Mistral's catalog name is just "Large 3") is matched by the
    # display name the operator supplies — never guessed.
    meters = {
        "Large 3 Inp DZ Tokens": 2.0,
        "Large 3 Outp DZ Tokens": 6.0,
    }
    rates, skipped = refresh_mod.collect_rates(
        meters, {"mistral-large-3": "Large 3"}
    )
    assert rates == {
        "mistral-large-3": {
            "input": 2.0,
            "cached_input": 2.0,
            "cache_write_input": 2.0,
            "output": 6.0,
        }
    }
    assert skipped == []


def test_collect_rates_does_not_guess_irregular_names(refresh_mod):
    # No display name supplied and the deployment does not normalize
    # to the catalog model: no row, no guess. ("Large 3" is not
    # "mistral-large-3".)
    meters = {
        "Large 3 Inp DZ Tokens": 2.0,
        "Large 3 Outp DZ Tokens": 6.0,
    }
    rates, skipped = refresh_mod.collect_rates(meters, {"mistral-large-3": "mistral-large-3"})
    assert rates == {}
    assert skipped == []


def test_refresh_writes_table_and_preserves_existing(refresh_mod, tmp_path):
    table = _table(tmp_path)
    items = [
        _item("FW DeepSeek-V4-Pro Inp DZ Tokens", 0.001925),
        _item("FW DeepSeek-V4-Pro Outp DZ Tokens", 0.003828),
        _item("FW DeepSeek-V4-Pro Ch Inp DZ Tokens", 0.000165),
    ]
    changed = refresh_mod.refresh(table, items, {"deepseek-v4": "DeepSeek-V4-Pro"})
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
    assert refresh_mod.refresh(table, items, {"deepseek-v4": "DeepSeek-V4-Pro"}) == {
        "deepseek-v4": {
            "input": 1.925,
            "cached_input": 0.165,
            "cache_write_input": 1.925,
            "output": 3.828,
        }
    }
    assert refresh_mod.refresh(table, items, {"deepseek-v4": "DeepSeek-V4-Pro"}) == {}


def test_refresh_without_model_adds_nothing_new(refresh_mod, tmp_path):
    # Default deployments are the ones already in the table: a
    # catalog model that was not selected is not added, so the table
    # stays small. A new model needs an explicit --model.
    table = _table(tmp_path)
    items = [
        _item("FW DeepSeek-V4-Pro Inp DZ Tokens", 0.001925),
        _item("FW DeepSeek-V4-Pro Outp DZ Tokens", 0.003828),
        _item("Grok-4 Inp DZone Tokens", 0.003),
        _item("Grok-4 Outp DZone Tokens", 0.0165),
    ]
    assert refresh_mod.refresh(table, items) == {}
    data = json.loads(table.read_text())
    assert set(data["usd_per_million_tokens"]) == {"gpt-6-2-sol"}


def test_refresh_default_uses_recorded_catalog_names(refresh_mod, tmp_path):
    # A deployment whose catalog name does not normalize to it
    # (deepseek-v4 vs "DeepSeek-V4-Pro") is still refreshed by a
    # plain run, via the table's recorded catalog name — removing
    # METER_MAP must not silently stop refreshing it.
    path = tmp_path / "model_prices.json"
    path.write_text(
        json.dumps(
            {
                "usd_per_million_tokens": {
                    "deepseek-v4": {
                        "input": 1.0,
                        "cached_input": 1.0,
                        "cache_write_input": 1.0,
                        "output": 1.0,
                    },
                },
                "aliases": {},
                "catalog_names": {"deepseek-v4": "DeepSeek-V4-Pro"},
            }
        )
    )
    items = [
        _item("FW DeepSeek-V4-Pro Inp DZ Tokens", 0.001925),
        _item("FW DeepSeek-V4-Pro Outp DZ Tokens", 0.003828),
        _item("FW DeepSeek-V4-Pro Ch Inp DZ Tokens", 0.000165),
    ]
    changed = refresh_mod.refresh(path, items)
    assert changed == {
        "deepseek-v4": {
            "input": 1.925,
            "cached_input": 0.165,
            "cache_write_input": 1.925,
            "output": 3.828,
        }
    }


def test_refresh_records_display_name_in_catalog_names(refresh_mod, tmp_path):
    # A model added with an explicit display name has that name
    # recorded, so later refreshes keep matching it without
    # repeating the name.
    table = _table(tmp_path)
    items = [
        _item("Large 3 Inp DZ Tokens", 0.002),
        _item("Large 3 Outp DZ Tokens", 0.006),
    ]
    changed = refresh_mod.refresh(
        table, items, {"mistral-large-3": "Large 3"}
    )
    assert changed == {
        "mistral-large-3": {
            "input": 2.0,
            "cached_input": 2.0,
            "cache_write_input": 2.0,
            "output": 6.0,
        }
    }
    data = json.loads(table.read_text())
    assert data["catalog_names"] == {"mistral-large-3": "Large 3"}


@pytest.mark.parametrize("model_args", [[], ["--model", "gpt-6-luna"]])
def test_refresh_luna_uses_bundled_mapping_and_preserves_other_rows(
    refresh_mod, monkeypatch, tmp_path, model_args
):
    table = tmp_path / "model_prices.json"
    bundled = json.loads((ROOT / "crew" / "model_prices.json").read_text())
    starting = json.loads(json.dumps(bundled))
    starting["usd_per_million_tokens"]["gpt-6-luna"] = LUNA_RATES["shortco"]
    table.write_text(json.dumps(starting))
    items = LUNA_METERS + [
        _item("FW DeepSeek-V4-Pro Inp DZ Tokens", 0.001925),
        _item("FW DeepSeek-V4-Pro Outp DZ Tokens", 0.003828),
        _item("FW DeepSeek-V4-Pro Ch Inp DZ Tokens", 0.000165),
        _item("FW DeepSeek V3.2 Inp DZ Tokens", 0.00062),
        _item("FW DeepSeek V3.2 Outp DZ Tokens", 0.00185),
        _item("FW DeepSeekV3.2 Cache Inp DZ Tokens", 0.00031),
    ]
    monkeypatch.setattr(refresh_mod, "fetch_prices", lambda: items)
    assert refresh_mod.main(["--table", str(table), *model_args]) == 0
    assert bundled["usd_per_million_tokens"]["gpt-6-luna"] == LUNA_RATES
    assert json.loads(table.read_text()) == bundled


def test_refresh_explicit_display_name_overrides_mapping(refresh_mod, monkeypatch, tmp_path):
    table = _table(tmp_path)
    data = json.loads(table.read_text())
    data["catalog_names"] = {"gpt-6-luna": "wrong catalog name"}
    table.write_text(json.dumps(data))
    monkeypatch.setattr(refresh_mod, "fetch_prices", lambda: LUNA_METERS)
    assert refresh_mod.main(["--table", str(table), "--model", "gpt-6-luna=6-luna"]) == 0
    data = json.loads(table.read_text())
    assert data["usd_per_million_tokens"]["gpt-6-luna"] == LUNA_RATES
    assert data["catalog_names"]["gpt-6-luna"] == "6-luna"


def test_parse_model_spec(refresh_mod):
    assert refresh_mod._parse_model_spec("llama-4-maverick-17b") == (
        "llama-4-maverick-17b", "llama-4-maverick-17b",
    )
    assert refresh_mod._parse_model_spec('mistral-large-3="Large 3"') == (
        "mistral-large-3", "Large 3",
    )
    with pytest.raises(ValueError, match="--model names a deployment"):
        refresh_mod._parse_model_spec("=Large 3")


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
    # Both pages fetched: the first page and the NextPageLink follow-up.
    assert any("Foundry%20Models" in url for url in calls)
    assert any("page2" in url for url in calls)


def test_fetch_prices_fails_loudly_on_http_error(refresh_mod, monkeypatch):
    def fake_urlopen(request, timeout=None):
        raise urllib.error.HTTPError(
            "https://prices.azure.com/api/retail/prices", 500, "boom", {}, None
        )

    monkeypatch.setattr(refresh_mod.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(urllib.error.HTTPError):
        refresh_mod.fetch_prices()
