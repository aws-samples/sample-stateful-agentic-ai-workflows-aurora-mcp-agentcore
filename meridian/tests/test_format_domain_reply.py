"""The Phase 2 reply text for each meridian-concierge MCP tool result."""

import logging

import pytest

from backend.routers.chat import _format_domain_reply

COMPARED = [
    {"name": "Tuscan Hills", "destination": "Florence", "trip_type": "Wine",
     "price_per_person": 3699.0},
    {"name": "Kyoto Walk", "region": "Asia-Pacific", "price_per_person": "n/a"},
]
CONVERSIONS = {
    "to": "EUR",
    "conversions": [
        {"name": "Tuscan Hills", "amount": 3699.0, "from": "USD", "converted": 3403.08,
         "to": "EUR"},
        {"name": "Kyoto Walk", "amount": None, "from": "USD", "converted": "?", "to": "EUR"},
    ],
}
PRICES = {"destination": "Tokyo", "low": 1599.0, "average": 2465.333, "high": 3199.0,
          "sample_size": 5}
INVENTORY = {"region": "Europe", "package_count": 12, "total_departure_slots": 96,
             "package_count_by_trip_type": {"City Breaks": 5, "Wine": 7}}


@pytest.mark.parametrize(("tool", "result", "reply"), [
    ("compare_packages", COMPARED,
     "Compared 2 packages via meridian-concierge MCP:\n\n"
     "- Tuscan Hills - Florence - Wine - $3,699\n- Kyoto Walk - Asia-Pacific -  - -"),
    ("compare_packages", [], "No packages to compare."),
    ("currency_convert", CONVERSIONS,
     "Package prices converted to EUR via meridian-concierge MCP:\n\n"
     "- Tuscan Hills - 3,699 USD ≈ 3,403.08 EUR\n- Kyoto Walk - - USD ≈ - EUR\n\n"
     "Indicative rates; not for settlement."),
    ("currency_convert", {"to": "EUR", "conversions": []},
     "No package prices were available to convert."),
    ("currency_convert", {"amount": 100, "from": "USD", "converted": 92.0, "to": "EUR",
                          "rate": 0.92},
     "FX via meridian-concierge MCP: 100 USD ≈ 92.0 EUR (rate 0.92)."),
    ("loyalty_balance", {"error": "loyalty_balance_unavailable"},
     "Loyalty balance unavailable: no recorded balance for this program in the traveler's "
     "profile. No points total was inferred."),
    ("loyalty_balance", {"error": "not_authorized", "traveler_id": "trv_demo_decoy"},
     "Loyalty lookup refused by meridian-concierge MCP: the workload holds no grant for "
     "traveler trv_demo_decoy. No balance was read."),
    ("loyalty_balance", {"points_balance": 48250, "tier": "Gold", "program": "SkyMiles",
                         "points_to_next_tier": 1750},
     "Loyalty (via meridian-concierge MCP): 48,250 pts on SkyMiles, tier Gold, "
     "1,750 pts to next tier."),
    ("loyalty_balance", {"points_balance": 1200, "program": "SkyMiles",
                         "points_to_next_tier": None},
     "Loyalty (via meridian-concierge MCP): 1,200 pts on SkyMiles, tier —."),
    ("price_range", {"destination": "Atlantis", "sample_size": 0},
     "No pricing data for Atlantis."),
    ("price_range", {**PRICES, "note": "Per traveler."},
     "Price range for Tokyo (via meridian-concierge MCP, sample=5): "
     "low $1,599, average $2,465, high $3,199. Per traveler."),
    ("price_range", PRICES,
     "Price range for Tokyo (via meridian-concierge MCP, sample=5): "
     "low $1,599, average $2,465, high $3,199."),
    ("region_inventory", INVENTORY,
     "Inventory in Europe (via meridian-concierge MCP): 12 packages, 96 departure slots, "
     "by trip type — City Breaks: 5, Wine: 7."),
    ("region_inventory", {"region": "Europe", "package_count": 0, "total_departure_slots": 0},
     "Inventory in Europe (via meridian-concierge MCP): 0 packages, 0 departure slots, "
     "by trip type — —."),
])
def test_each_tool_result_reads_as_one_reply(tool, result, reply):
    assert _format_domain_reply(tool, result) == reply


@pytest.mark.parametrize(("tool", "result"), [
    ("compare_packages", {"name": "not a list"}),
    ("compare_packages", "text"),
    ("currency_convert", [1]),
    ("loyalty_balance", [1]),
    ("price_range", [1]),
    ("region_inventory", [1]),
    ("search_trips", {"packages": []}),
    ("unknown_tool", {"a": 1}),
])
def test_a_tool_without_a_reply_for_that_shape_adds_nothing(tool, result, caplog):
    with caplog.at_level(logging.WARNING, logger="backend.routers.chat"):
        assert _format_domain_reply(tool, result) == ""
    assert caplog.records == []


@pytest.mark.parametrize(("tool", "result", "error"), [
    ("price_range", {**PRICES, "low": None}, "TypeError"),
    ("loyalty_balance", {"points_balance": "many", "program": "SkyMiles"}, "ValueError"),
    ("compare_packages", ["Tuscan Hills"], "AttributeError"),
    ("compare_packages", [{"name": "Tuscan Hills", "price_per_person": 10**400}],
     "OverflowError"),
])
def test_a_malformed_result_adds_no_reply_and_logs_the_tool(tool, result, error, caplog):
    with caplog.at_level(logging.WARNING, logger="backend.routers.chat"):
        assert _format_domain_reply(tool, result) == ""
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert f"tool=<{tool}>" in record.getMessage()
    assert f"error=<{error}>" in record.getMessage()
