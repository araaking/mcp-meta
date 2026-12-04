"""scripts/verify_live.py diuji terhadap mock (script TIDAK dijalankan ke Meta sungguhan)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import httpx
from fastmcp import Client

from conftest import ACCOUNT, FAKE_NOW, TOKEN, err

SPEC = importlib.util.spec_from_file_location("verify_live", Path(__file__).resolve().parents[1] / "scripts" / "verify_live.py")
assert SPEC and SPEC.loader
vl = importlib.util.module_from_spec(SPEC)
sys.modules["verify_live"] = vl
SPEC.loader.exec_module(vl)


def _row(**kw: Any) -> dict[str, Any]:
    return kw


def insights_handler(request: httpx.Request) -> httpx.Response:
    p = request.url.params
    level, inc = p.get("level"), p.get("time_increment")
    if level == "account" and inc == "1":
        days = [f"2026-11-{d}" for d in (27, 28, 29, 30)] + ["2026-12-01", "2026-12-02", "2026-12-03"]
        purchases = [1, 1, 1, 1, 1, 0, 0]
        regs = [3, 3, 3, 3, 3, 3, 2]
        rows = [
            {
                "account_id": ACCOUNT, "date_start": d, "date_stop": d, "spend": "100000", "impressions": "7000", "clicks": "60", "reach": "5000",
                "actions": [{"action_type": "omni_purchase", "value": str(purchases[i])}, {"action_type": "omni_complete_registration", "value": str(regs[i])}],
                "action_values": [{"action_type": "omni_purchase", "value": str(purchases[i] * 500000)}],
            }
            for i, d in enumerate(days)
        ]
        return httpx.Response(200, json={"data": rows})
    if level == "account":
        row = {
            "account_id": ACCOUNT, "spend": "700000", "impressions": "49000",
            "actions": [{"action_type": "link_click", "value": "400"}, {"action_type": "landing_page_view", "value": "300"}, {"action_type": "omni_purchase", "value": "5"}, {"action_type": "omni_complete_registration", "value": "20"}, {"action_type": "lead", "value": "3"}],
            "action_values": [{"action_type": "omni_purchase", "value": "2500000"}],
        }
        return httpx.Response(200, json={"data": [row]})
    if level == "campaign":
        rows = [
            {"campaign_id": "111", "campaign_name": "A", "spend": "400000", "actions": [{"action_type": "omni_purchase", "value": "3"}, {"action_type": "omni_complete_registration", "value": "12"}]},
            {"campaign_id": "112", "campaign_name": "B", "spend": "300000", "actions": [{"action_type": "omni_purchase", "value": "2"}, {"action_type": "omni_complete_registration", "value": "8"}]},
        ]
        return httpx.Response(200, json={"data": rows})
    if level == "ad":
        return httpx.Response(200, json={"data": [{"ad_id": "900", "ad_name": "Ad", "spend": "10"}]})
    return httpx.Response(400, json={"error": {"code": 100, "message": "level?"}})


def mount_graph(graph: Any, *, with_data: bool = True) -> None:
    graph.get("/me/adaccounts").respond(json={"data": [{"account_id": ACCOUNT, "name": "Sozo", "account_status": 1, "currency": "IDR"}]})
    graph.get(f"/act_{ACCOUNT}").respond(json={"currency": "IDR"})
    graph.get(f"/act_{ACCOUNT}/insights").mock(side_effect=insights_handler)
    graph.get(f"/act_{ACCOUNT}/campaigns").respond(json={"data": [{"id": "111", "name": "A", "status": "ACTIVE"}, {"id": "112", "name": "B", "status": "PAUSED"}]})
    graph.get(f"/act_{ACCOUNT}/ads").respond(json={"data": [{"id": "900", "name": "Ad", "status": "ACTIVE"}] if with_data else []})
    graph.get(f"/act_{ACCOUNT}/adcreatives").respond(json={"data": [{"id": "31", "name": "C", "body": "teks"}]})
    graph.get("/900/previews").respond(json={"data": [{"body": "<iframe src='https://www.facebook.com/ads/api/preview_iframe.php?d=a&t=b'></iframe>"}]})
    graph.get("/111").respond(json={"id": "111", "name": "A", "effective_status": "ACTIVE"})
    graph.get(f"/act_{ACCOUNT}/activities").respond(json={"data": []})
    graph.get(f"/act_{ACCOUNT}/customaudiences").respond(json={"data": []})
    graph.get(f"/act_{ACCOUNT}/adspixels").respond(json={"data": [{"id": "71", "name": "Pixel"}] if with_data else []})
    graph.get("/71/stats").respond(json={"data": [{"start_time": "2026-12-01T00:00:00+0000", "data": [{"value": "Purchase", "count": 5}]}]})
    graph.get(f"/act_{ACCOUNT}/instagram_accounts").respond(json={"data": []})
    graph.get(f"/act_{ACCOUNT}/promote_pages").respond(json={"data": []})


async def run_with(server: Any) -> tuple[list[Any], dict[str, Any]]:
    async with Client(server) as client:

        async def call(name: str, args: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
            r = await client.call_tool(name, args, raise_on_error=False)
            return bool(r.is_error), (r.content[0].text if r.content else ""), (r.structured_content or {})

        return await vl.run_checks(call, ACCOUNT, TOKEN, now=FAKE_NOW.timestamp())


async def test_all_twelve_tools_ok_and_reconciliation_numbers(server, graph):
    mount_graph(graph)
    results, recon = await run_with(server)
    covered = {r.tool.split("[")[0]: r.status for r in results if r.status == vl.OK}
    assert set(covered) == set(vl.ALL_TOOLS), [(r.tool, r.status, r.detail) for r in results if r.status != vl.OK]
    assert not [r for r in results if r.status == vl.FAIL]
    assert recon["amount_spent"] == 700000.0 and recon["purchases"] == 5 and recon["complete_registration"] == 20
    assert recon["purchase_value"] == 2500000.0 and recon["currency"] == "IDR"
    assert recon["consistency"] and all("KONSISTEN" in c for c in recon["consistency"]), recon["consistency"]
    text = vl.render(results, recon, vl.make_safe(TOKEN))
    assert "Total spend" in text and "700,000" in text and "Complete registration" in text and "GAGAL 0" in text
    assert TOKEN not in text and "tool tercakup 12/12" in text


async def test_inconsistent_totals_are_flagged(server, graph):
    mount_graph(graph)
    first = insights_handler

    def skewed(request: httpx.Request) -> httpx.Response:
        resp = first(request)
        if request.url.params.get("level") == "campaign":
            return httpx.Response(200, json={"data": [{"campaign_id": "111", "spend": "1", "actions": []}]})
        return resp

    graph.get(f"/act_{ACCOUNT}/insights").mock(side_effect=skewed)
    _, recon = await run_with(server)
    assert any("BEDA" in c for c in recon["consistency"])


async def test_missing_data_is_skipped_not_failed(server, graph):
    mount_graph(graph, with_data=False)
    results, _ = await run_with(server)
    by = {r.tool: r.status for r in results}
    assert by["ads_get_ad_preview"] == vl.SKIP and by["ads_get_dataset_stats"] == vl.SKIP
    assert not [r for r in results if r.status == vl.FAIL]


async def test_failure_is_reported_without_leaking_token(server, graph):
    mount_graph(graph)
    graph.get(f"/act_{ACCOUNT}/adcreatives").respond(**err(190, f"Invalid token access_token={TOKEN}"))
    results, recon = await run_with(server)
    failed = [r for r in results if r.status == vl.FAIL]
    assert [r.tool for r in failed] == ["ads_get_creatives"]
    out = vl.render(results, recon, vl.make_safe(TOKEN))
    assert "GAGAL" in out and TOKEN not in out


def test_shape_check_catches_token_and_paging_leak():
    ok = {"ad_accounts": [], "next_cursor": None}
    assert vl.check_shape("ads_get_ad_accounts", ok, json.dumps(ok), TOKEN) is None
    assert "TOKEN" in vl.check_shape("ads_get_ad_accounts", ok, f"x {TOKEN}", TOKEN)
    assert "access_token" in vl.check_shape("ads_get_ad_accounts", ok, "https://x?access_token=abc", TOKEN)
    assert "kunci" in vl.check_shape("ads_get_ad_accounts", {}, "{}", TOKEN)
    cleaned = vl.make_safe(TOKEN)(f"Bearer {TOKEN} dan {TOKEN} dan access_token={TOKEN}")
    assert TOKEN not in cleaned


def test_script_refuses_without_confirmation_flag_or_env(monkeypatch, capsys):
    monkeypatch.setenv("META_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("META_TEST_AD_ACCOUNT", ACCOUNT)
    assert vl.main([]) == 2  # tanpa --yes-live: tidak membuka koneksi apa pun
    err_out = capsys.readouterr()
    assert TOKEN not in err_out.out + err_out.err and "--yes-live" in err_out.err
    monkeypatch.delenv("META_ACCESS_TOKEN")
    assert vl.main(["--yes-live"]) == 2  # env kurang: berhenti sebelum memanggil apa pun
    monkeypatch.setenv("META_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("META_TEST_AD_ACCOUNT", "bukan-angka")
    assert vl.main(["--yes-live"]) == 2


def test_script_is_not_wired_to_run_automatically():
    src = (Path(__file__).resolve().parents[1] / "scripts" / "verify_live.py").read_text()
    assert "--yes-live" in src and "JANGAN dijalankan" in src
    assert "print(" not in src  # tidak ada print; semua lewat sys.stdout/stderr.write yang sudah disaring
