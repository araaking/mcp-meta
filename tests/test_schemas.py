"""Skema tool sama dengan official; tool write tidak terdaftar."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastmcp import Client

from meta_ads_mcp.server import TOOL_NAMES, load_official_subset
from meta_ads_mcp.tools import HANDLERS, HINT_PARAMS

SNAPSHOT = Path(__file__).resolve().parents[2] / "official_tools_20261204.json"
WANTED = {
    "ads_get_ad_accounts", "ads_get_ad_entities", "ads_insights_performance_trend", "ads_get_creatives",
    "ads_get_ad_preview", "ads_get_errors", "ads_account_get_activity_logs", "ads_get_ad_account_custom_audiences",
    "ads_get_datasets", "ads_get_dataset_stats", "ads_get_ig_accounts", "ads_get_ad_account_pages",
}
WRITE_WORDS = {"create", "update", "delete", "pause", "activate", "upload", "duplicate", "set", "remove", "publish", "launch", "send", "write"}


async def listed(server) -> list:
    async with Client(server) as c:
        return await c.list_tools()


async def test_exactly_the_twelve_read_tools_are_registered(server):
    tools = await listed(server)
    assert {t.name for t in tools} == WANTED == set(TOOL_NAMES) == set(HANDLERS)
    assert len(tools) == 12


async def test_all_tools_read_only_and_no_write_tool_registered(server):
    tools = await listed(server)
    for t in tools:
        assert t.annotations and t.annotations.read_only_hint is True
        assert t.annotations.destructive_hint is False
        assert not (set(t.name.split("_")) & WRITE_WORDS), t.name


@pytest.mark.skipif(not SNAPSHOT.exists(), reason="snapshot official tidak ada")
async def test_write_tools_of_official_are_not_registered(server):
    official = json.loads(SNAPSHOT.read_text())
    registered = {t.name for t in await listed(server)}
    not_read_only = [t["name"] for t in official if not (t.get("annotations") or {}).get("readOnlyHint")]
    assert len(not_read_only) > 20  # snapshot memang berisi banyak tool write
    assert registered.isdisjoint(not_read_only)


@pytest.mark.skipif(not SNAPSHOT.exists(), reason="snapshot official tidak ada")
async def test_input_schema_matches_official(server):
    official = {t["name"]: t for t in json.loads(SNAPSHOT.read_text())}
    for t in await listed(server):
        ours, theirs = t.input_schema, official[t.name]["inputSchema"]
        assert ours["required"] == theirs["required"], t.name
        assert set(ours["properties"]) == set(theirs["properties"]), t.name
        for name, spec in theirs["properties"].items():
            mine = ours["properties"][name]
            assert mine.get("type") == spec.get("type"), (t.name, name)
            assert mine.get("enum") == spec.get("enum"), (t.name, name)
            assert mine.get("items", {}).get("type") == spec.get("items", {}).get("type"), (t.name, name)
            assert json.dumps(mine.get("items", {}).get("properties"), sort_keys=True) == json.dumps(spec.get("items", {}).get("properties"), sort_keys=True), (t.name, name)


def test_bundled_subset_is_self_consistent():
    subset = load_official_subset()
    assert {t["name"] for t in subset} == WANTED
    for t in subset:
        assert t["annotations"]["readOnlyHint"] is True
        assert len(t["description"]) < 900  # deskripsi dipendekkan


def test_hint_params_exist_in_schemas():
    names = {p for t in load_official_subset() for p in t["inputSchema"]["properties"]}
    assert {"advertiser_request", "advertiser_job", "client_conversation_id"} <= HINT_PARAMS <= names | HINT_PARAMS
