"""Retail Prices catalog parsing (crew/prices.py, issue #292).

The catalog is faked — no network is touched. The live catalog
(49,131 meters, fetched by hand during the PR) is the source of the
meter names used below; the parser is validated against those real
names, not invented ones.
"""

from __future__ import annotations

import pytest

from conftest import require_crew


@pytest.fixture
def prices_mod():
    return require_crew("prices")


def _item(meter, price, region="useast", unit="1K"):
    return {
        "meterName": meter,
        "retailPrice": price,
        "unitOfMeasure": unit,
        "armRegionName": region,
        "serviceName": "Foundry Models",
    }


# --- normalize_name ---------------------------------------------------

@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("DeepSeek V3.2", "deepseek-v3.2"),
        ("DeepSeekV3.2", "deepseek-v3.2"),
        ("Llama 4 Maverick 17B", "llama-4-maverick-17b"),
        ("GLM-5.3-Flash", "glm-5.3-flash"),
    ],
)
def test_normalize_name_unifies_spellings(prices_mod, a, b):
    assert prices_mod.normalize_name(a) == prices_mod.normalize_name(b)


# --- parse_meter -------------------------------------------------------

@pytest.mark.parametrize(
    ("meter", "expected"),
    [
        ("FW DeepSeek-V4-Pro Inp DZ Tokens", ("deepseekv4pro", "input")),
        ("FW DeepSeek-V4-Pro Outp DZ Tokens", ("deepseekv4pro", "output")),
        ("FW DeepSeek-V4-Pro Ch Inp DZ Tokens", ("deepseekv4pro", "cached_input")),
        ("FW DeepSeek V3.2 Inp DZ Tokens", ("deepseekv32", "input")),
        ("FW DeepSeekV3.2 Cache Inp DZ Tokens", ("deepseekv32", "cached_input")),
        ("Llama 4 Maverick 17B Inp Dzone Tokens", ("llama4maverick17b", "input")),
        ("Llama 4 Maverick 17B Outp glbl Tokens", ("llama4maverick17b", "output")),
        ("FW Kimi K3 cd Inp DZ 1M Tokens", ("kimik3", "cached_input")),
        ("FW Kimi K3 Opt Gl 1M Tokens", ("kimik3", "output")),
        ("FW GLM-5.3-Flash Gl Inp DZ 1M Tokens", ("glm53flash", "input")),
        ("Grok-4 Inp DZone Tokens", ("grok4", "input")),
        ("gpt-oss-120B Outp glbl Tokens", ("gptoss120b", "output")),
    ],
)
def test_parse_meter_reads_real_catalog_names(prices_mod, meter, expected):
    assert prices_mod.parse_meter(meter) == expected


@pytest.mark.parametrize(
    "meter",
    [
        "Flux 1.1 Pro glbl Images",  # image model, not tokens
        "Llama 4 Maverick 17B Inp FT DZ Tokens",  # fine-tune
        "gpt 4.1 mini ft cd inp Dz Tokens",  # fine-tune
        "4.1 mini ft training Dz Tokens",  # training
        "gpt 4o 1120 Batch",  # batch
        "Provisioned Managed Data Zone Unit",  # provisioned
        "Some FineTune Job",  # not a token meter at all
        "",  # empty
    ],
)
def test_parse_meter_skips_non_chat_meters(prices_mod, meter):
    assert prices_mod.parse_meter(meter) is None


# --- rates_for_deployment --------------------------------------------

def test_rates_for_deployment_finds_a_new_model(prices_mod):
    items = [
        _item("Llama 4 Maverick 17B Inp Dzone Tokens", 0.00025),
        _item("Llama 4 Maverick 17B Outp Dzone Tokens", 0.001),
    ]
    # No cached-input meter: cached falls back to the input rate.
    assert prices_mod.rates_for_deployment(items, "llama-4-maverick-17b") == {
        "input": 0.25,
        "cached_input": 0.25,
        "cache_write_input": 0.25,
        "output": 1.0,
    }


def test_rates_for_deployment_reproduces_bundled_deepseek_rows(prices_mod):
    items = [
        _item("FW DeepSeek-V4-Pro Inp DZ Tokens", 0.001925),
        _item("FW DeepSeek-V4-Pro Outp DZ Tokens", 0.003828),
        _item("FW DeepSeek-V4-Pro Ch Inp DZ Tokens", 0.000165),
        _item("FW DeepSeek V3.2 Inp DZ Tokens", 0.00062),
        _item("FW DeepSeek V3.2 Outp DZ Tokens", 0.00185),
        _item("FW DeepSeekV3.2 Cache Inp DZ Tokens", 0.00031),
    ]
    # The V4-Pro row is keyed "deepseek-v4" in the bundled table via
    # the old METER_MAP; the parser finds it under its catalog name.
    assert prices_mod.rates_for_deployment(items, "DeepSeek-V4-Pro") == {
        "input": 1.925,
        "cached_input": 0.165,
        "cache_write_input": 1.925,
        "output": 3.828,
    }
    assert prices_mod.rates_for_deployment(items, "deepseek-v3.2") == {
        "input": 0.62,
        "cached_input": 0.31,
        "cache_write_input": 0.62,
        "output": 1.85,
    }


def test_rates_for_deployment_returns_none_when_unknown(prices_mod):
    items = [_item("Large 3 Inp DZ Tokens", 0.002), _item("Large 3 Outp DZ Tokens", 0.006)]
    # Mistral's catalog name is just "Large 3" — it does not
    # normalize to "mistral-large-3", and the parser does not guess.
    assert prices_mod.rates_for_deployment(items, "mistral-large-3") is None


def test_rates_for_deployment_returns_none_when_incomplete(prices_mod):
    items = [_item("Llama 4 Maverick 17B Inp Dzone Tokens", 0.00025)]
    assert prices_mod.rates_for_deployment(items, "llama-4-maverick-17b") is None


@pytest.mark.parametrize("deployment", [None, "", "   ", 42])
def test_rates_for_deployment_returns_none_for_bad_names(prices_mod, deployment):
    assert prices_mod.rates_for_deployment([], deployment) is None


def test_rates_for_deployments_honors_display_names(prices_mod):
    items = [
        _item("Large 3 Inp DZ Tokens", 0.002),
        _item("Large 3 Outp DZ Tokens", 0.006),
        _item("Grok-4 Inp DZone Tokens", 0.003),
        _item("Grok-4 Outp DZone Tokens", 0.0165),
    ]
    meters = prices_mod.dedup_meters(items)
    rates, skipped = prices_mod.rates_for_deployments(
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
    # Grok-4 was in the catalog but not requested: not returned.
    assert "grok-4" not in rates
    assert skipped == []


# --- tiered rates -----------------------------------------------------

LUNA_METERS = [
    _item("6-luna ShortCo Inp Std Gl 1M Tokens", 0.10, unit="1M"),
    _item("6-luna ShortCo Cd Inp Std Gl 1M Tokens", 0.01, unit="1M"),
    _item("6-luna ShortCo Cd Wr Std Gl 1M Tokens", 0.125, unit="1M"),
    _item("6-luna ShortCo Opt Std Gl 1M Tokens", 0.50, unit="1M"),
    _item("6-luna ShortCo Inp Std DZ 1M Tokens", 0.12, unit="1M"),
    _item("6-luna ShortCo Opt Std DZ 1M Tokens", 0.55, unit="1M"),
    _item("6-luna ShortCo Inp Flex Gl 1M Tokens", 0.05, unit="1M"),
    _item("6-luna LoCo Inp Std Gl 1M Tokens", 0.20, unit="1M"),
    _item("6-luna LongCo Cd Inp Std Gl 1M Tokens", 0.02, unit="1M"),
    _item("6-luna LongCo Cd Wr Std Gl 1M Tokens", 0.25, unit="1M"),
    _item("6-luna LongCo Opt Std Gl 1M Tokens", 0.75, unit="1M"),
]
LUNA_RATES = {
    "input_token_threshold": 272_000,
    "shortco": {"input": 0.10, "cached_input": 0.01, "cache_write_input": 0.125, "output": 0.50},
    "longco": {"input": 0.20, "cached_input": 0.02, "cache_write_input": 0.25, "output": 0.75},
}


def test_fetch_luna_global_standard_both_context_tiers(prices_mod):
    assert prices_mod.fetch_deployment_rates("gpt-6-luna", items=LUNA_METERS) == LUNA_RATES
    assert prices_mod.fetch_deployment_rates("6-lun", items=LUNA_METERS) is None


# Astra prices the same two tiers as Luna, from "6.2-astra" meters.
# (The catalog also carries "6-astra" — GPT-6 Astra, a separate,
# pricier model — which must not match this deployment.)
ASTRA_METERS = [
    _item("6.2-astra ShortCo Inp Std Gl 1M Tokens", 8.0, unit="1M"),
    _item("6.2-astra ShortCo Cd Inp Std Gl 1M Tokens", 0.4, unit="1M"),
    _item("6.2-astra ShortCo Cd Wr Std Gl 1M Tokens", 10.0, unit="1M"),
    _item("6.2-astra ShortCo Opt Std Gl 1M Tokens", 40.0, unit="1M"),
    _item("6.2-astra LoCo Inp Std Gl 1M Tokens", 16.0, unit="1M"),
    _item("6.2-astra LongCo Cd Inp Std Gl 1M Tokens", 0.8, unit="1M"),
    _item("6.2-astra LongCo Cd Wr Std Gl 1M Tokens", 20.0, unit="1M"),
    _item("6.2-astra LongCo Opt Std Gl 1M Tokens", 60.0, unit="1M"),
]
ASTRA_RATES = {
    "input_token_threshold": 272_000,
    "shortco": {"input": 8.0, "cached_input": 0.4, "cache_write_input": 10.0, "output": 40.0},
    "longco": {"input": 16.0, "cached_input": 0.8, "cache_write_input": 20.0, "output": 60.0},
}


def test_fetch_astra_global_standard_both_context_tiers(prices_mod):
    assert prices_mod.fetch_deployment_rates("gpt-6-2-astra", items=ASTRA_METERS) == ASTRA_RATES
    assert prices_mod.fetch_deployment_rates("6-astr", items=ASTRA_METERS) is None


def test_astra_6_meters_do_not_price_6_2_astra(prices_mod):
    items = [
        {**item, "meterName": item["meterName"].replace("6.2-astra", "6-astra")}
        for item in ASTRA_METERS
    ]
    assert prices_mod.rates_for_deployment(items, "gpt-6-2-astra") is None


def test_tiered_rates_prefer_global_over_cheaper_data_zone(prices_mod):
    items = LUNA_METERS + [
        _item("6-luna ShortCo Inp Std DZ 1M Tokens", 0.08, unit="1M"),
        _item("6-luna ShortCo Opt Std DZ 1M Tokens", 0.40, unit="1M"),
    ]
    assert prices_mod.rates_for_deployment(items, "gpt-6-luna") == LUNA_RATES


def test_tiered_cache_write_falls_back_without_matching_zone(prices_mod):
    items = [
        {**item, "meterName": item["meterName"].replace("ShortCo", "ShCo")}
        for item in LUNA_METERS
        if item["meterName"] not in {
            "6-luna ShortCo Cd Inp Std Gl 1M Tokens",
            "6-luna ShortCo Cd Wr Std Gl 1M Tokens",
        }
    ]
    items.append(_item("6-luna ShortCo Cd Wr Std DZ 1M Tokens", 0.1375, unit="1M"))
    assert prices_mod.rates_for_deployment(items, "gpt-6-luna") == {
        **LUNA_RATES,
        "shortco": {"input": 0.10, "cached_input": 0.10, "cache_write_input": 0.10, "output": 0.50},
    }


@pytest.mark.parametrize("meter", ["ShortCo Inp", "ShortCo Opt", "LoCo Inp", "LongCo Opt"])
def test_tiered_rates_do_not_mix_tiers_or_zones(prices_mod, meter):
    items = [item for item in LUNA_METERS if item["meterName"] != f"6-luna {meter} Std Gl 1M Tokens"]
    items += [
        _item(f"6-luna {meter} Flex Gl 1M Tokens", 0.05, unit="1M"),
        _item(f"6-luna {meter} Std DZ 1M Tokens", 0.06, unit="1M"),
    ]
    assert prices_mod.rates_for_deployment(items, "gpt-6-luna") is None


def test_context_only_meters_do_not_price_other_deployments(prices_mod):
    for deployment, model in [("gpt-6-sol", "6-sol"), ("gpt-6-astra", "6-astra"), ("6-luna", "6-luna")]:
        items = [
            {**item, "meterName": item["meterName"].replace("6-luna", model)}
            for item in LUNA_METERS
        ]
        rates, _ = prices_mod.rates_for_deployments(prices_mod.dedup_meters(items), {deployment: model})
        assert rates == {}


@pytest.mark.parametrize(("price", "unit"), [(0.10, "1M"), (0.0001, "1K"), (0.01, "100K"), (0.00001, "100")])
def test_dedup_compares_normalized_token_rates(prices_mod, price, unit):
    name = "6-luna ShortCo Inp Std Gl 1M Tokens"
    items = [_item(name, price, unit=unit), _item(name, 0.00015, unit="1K")]
    assert prices_mod.dedup_meters(items) == {name: 0.10}


@pytest.mark.parametrize("unit", ["1 Hour", None, "0", "0K"])
def test_dedup_ignores_invalid_token_units(prices_mod, unit):
    assert prices_mod.dedup_meters([_item("Model Inp Tokens", 0.1, unit=unit)]) == {}


def test_rates_retain_small_prices(prices_mod):
    items = [_item("Model Inp Tokens", 1e-10), _item("Model Opt Tokens", 1e-10)]
    assert prices_mod.rates_for_deployment(items, "model")["input"] == pytest.approx(1e-7)


# --- fetch_deployment_rates ------------------------------------------

def test_fetch_deployment_rates_uses_injected_items(prices_mod):
    items = [
        _item("Llama 4 Maverick 17B Inp Dzone Tokens", 0.00025),
        _item("Llama 4 Maverick 17B Outp Dzone Tokens", 0.001),
    ]
    assert prices_mod.fetch_deployment_rates(
        "llama-4-maverick-17b", items=items
    ) == {"input": 0.25, "cached_input": 0.25, "cache_write_input": 0.25, "output": 1.0}
    assert prices_mod.fetch_deployment_rates("grok-4", items=items) is None


def test_fetch_deployment_rates_degrades_to_none_on_catalog_failure(
    prices_mod, monkeypatch
):
    # A catalog outage degrades to "unpriced" (None) instead of
    # crashing the lookup with a network error.
    def failing_fetch(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(prices_mod, "fetch_catalog", failing_fetch)
    assert prices_mod.fetch_deployment_rates("llama-4-maverick-17b") is None


def test_fetch_catalog_deadline_raises_timeout(prices_mod, monkeypatch):
    # The deadline is enforced between pages: a catalog that never
    # ends (NextPageLink forever) raises TimeoutError instead of
    # fetching indefinitely. A 50ms deadline is plenty for the fake
    # (no network) to loop past it.
    calls: list = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"Items": [], "NextPageLink": "page2"}'

    def fake_urlopen(request, timeout=None):
        calls.append(1)
        return FakeResponse()

    monkeypatch.setattr(prices_mod.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(TimeoutError, match="exceeded"):
        prices_mod.fetch_catalog(deadline_seconds=0.05)
    assert len(calls) >= 1  # at least one page fetched before the deadline
