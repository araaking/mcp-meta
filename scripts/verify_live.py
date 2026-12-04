#!/usr/bin/env python3
"""Uji live pertama MCP Meta Ads (mode stdio). JANGAN dijalankan sampai Alfian setuju.

Script ini MEMANGGIL API Meta sungguhan (hanya baca) memakai token dari environment:

    META_ACCESS_TOKEN=... META_TEST_AD_ACCOUNT=123456789 \\
        .venv/bin/python scripts/verify_live.py --yes-live

Yang dilakukan:
  * menjalankan `meta-ads-mcp stdio` sebagai subprocess (token diteruskan lewat environment subprocess),
  * memanggil ke-12 tool masing-masing sekali dengan argumen aman (read-only, rentang 7 hari),
  * memeriksa bentuk keluaran dan memastikan token/URL paging tidak muncul di keluaran,
  * mencetak ringkasan OK / GAGAL / LEWAT per tool, lalu total spend, purchases dan
    complete_registration 7 hari terakhir untuk dicocokkan dengan Ads Manager.

Token tidak pernah dicetak: semua teks yang keluar dari script ini melewati `safe()`.
Tanpa flag `--yes-live` script berhenti sebelum membaca token atau membuka koneksi apa pun.
Kode keluar: 0 semua OK/LEWAT, 1 ada GAGAL, 2 salah pemakaian.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

Caller = Callable[[str, dict[str, Any]], Awaitable[tuple[bool, str, dict[str, Any]]]]

OK, FAIL, SKIP = "OK", "GAGAL", "LEWAT"
RECON_FIELDS = [
    "amount_spent", "impressions", "link_clicks", "landing_page_views", "leads",
    "purchases", "purchase_value", "complete_registration",
]  # fmt: skip

# bentuk keluaran yang diharapkan: kunci -> tipe yang boleh
SHAPES: dict[str, dict[str, tuple[type, ...]]] = {
    "ads_get_ad_accounts": {"ad_accounts": (list,), "next_cursor": (str, type(None))},
    "ads_get_ad_entities": {"ad_entities": (list,), "pagination": (dict,), "currency": (str, type(None))},
    "ads_insights_performance_trend": {"groups": (list,), "window": (dict,), "notes": (list,)},
    "ads_get_creatives": {"creatives": (list,), "next_cursor": (str, type(None))},
    "ads_get_ad_preview": {"preview_html": (str,), "ad_format": (str,)},
    "ads_get_errors": {"errors": (list,), "entities_without_errors": (list,)},
    "ads_account_get_activity_logs": {"result": (list,), "count": (int,)},
    "ads_get_ad_account_custom_audiences": {"custom_audiences": (list,), "next_cursor": (str, type(None))},
    "ads_get_datasets": {"datasets": (list,), "page_info": (dict,)},
    "ads_get_dataset_stats": {"stats": (list,), "dataset_id": (str,)},
    "ads_get_ig_accounts": {"ig_accounts": (list,), "next_cursor": (str, type(None))},
    "ads_get_ad_account_pages": {"pages": (list,), "next_cursor": (str, type(None))},
}
ALL_TOOLS = tuple(SHAPES)


@dataclass
class Check:
    tool: str
    status: str
    detail: str


def make_safe(token: str) -> Callable[[str], str]:
    """Pembersih teks untuk semua keluaran: token dan pola token tidak boleh lolos."""
    pattern = re.compile(r"(?i)(access_token|bearer)[=\s:]+[A-Za-z0-9._~+/=\-]{8,}|EAA[A-Za-z0-9]{12,}")

    def safe(text: str) -> str:
        out = text.replace(token, "[TOKEN]") if token else text
        return pattern.sub("[REDACTED]", out)

    return safe


def check_shape(tool: str, data: dict[str, Any], text: str, token: str) -> str | None:
    """None kalau bentuk benar; kalau tidak, alasan singkat."""
    for key, types in SHAPES[tool].items():
        if key not in data:
            return f"kunci '{key}' tidak ada di keluaran"
        if not isinstance(data[key], types):
            return f"kunci '{key}' bertipe {type(data[key]).__name__}"
    if token and token in text:
        return "TOKEN TERLIHAT di keluaran"
    low = text.lower()
    for bad in ("access_token", "graph.facebook.com", '"paging"'):
        if bad in low:
            return f"keluaran memuat '{bad}'"
    return None


def num(v: Any) -> float | None:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None


def fmt(v: Any) -> str:
    n = num(v)
    if n is None:
        return "null (tidak terbaca / tidak ada)"
    return f"{n:,.0f}" if n.is_integer() else f"{n:,.2f}"


async def run_checks(call: Caller, account_id: str, token: str, now: float | None = None) -> tuple[list[Check], dict[str, Any]]:
    """Panggil ke-12 tool sekali. `call` mengembalikan (is_error, teks, structured)."""
    safe = make_safe(token)
    now_ts = int(now if now is not None else time.time())
    since_iso = time.strftime("%Y-%m-%dT00:00:00Z", time.gmtime(now_ts - 7 * 86400))
    results: dict[str, Check] = {}
    outputs: dict[str, dict[str, Any]] = {}

    async def step(tool: str, args: dict[str, Any], label: str | None = None) -> dict[str, Any] | None:
        name = label or tool
        try:
            is_error, text, data = await call(tool, args)
        except Exception as exc:  # noqa: BLE001 - satu tool gagal tidak boleh menghentikan sisanya
            results[name] = Check(name, FAIL, safe(f"{type(exc).__name__}: {exc}")[:200])
            return None
        if is_error:
            results[name] = Check(name, FAIL, safe(text)[:240])
            return None
        problem = check_shape(tool, data, text, token)
        if problem:
            results[name] = Check(name, FAIL, safe(problem))
            return None
        outputs[name] = data
        return data

    def ok(name: str, detail: str) -> None:
        results.setdefault(name, Check(name, OK, safe(detail)))

    def skip(name: str, why: str) -> None:
        results[name] = Check(name, SKIP, why)

    base = {"ad_account_id": account_id}

    # 1. daftar akun
    d = await step("ads_get_ad_accounts", {"limit": 50})
    if d is not None:
        ids = [a.get("ad_account_id") for a in d["ad_accounts"]]
        ok("ads_get_ad_accounts", f"{len(ids)} akun; akun uji {'ADA' if account_id in ids else 'TIDAK ada di halaman pertama'}")

    # 2. total akun 7 hari (bahan pencocokan Ads Manager)
    recon: dict[str, Any] = {"account_id": account_id, "range": "last_7d"}
    acct = await step("ads_get_ad_entities", {**base, "level": "ad_account", "date_preset": "last_7d", "fields": ["id", "name", *RECON_FIELDS]}, "ads_get_ad_entities")
    if acct is not None and acct["ad_entities"]:
        row = acct["ad_entities"][0]
        recon.update({k: row.get(k) for k in RECON_FIELDS})
        recon["currency"] = acct.get("currency")
        recon["date_range"] = acct.get("date_range")
        ok("ads_get_ad_entities", f"level akun OK, mata uang {acct.get('currency')}")

    # 2b. konsistensi: jumlah baris harian dan jumlah campaign harus sama dengan total akun
    daily = await step(
        "ads_get_ad_entities", {**base, "level": "ad_account", "date_preset": "last_7d", "time_increment": "1", "fields": ["amount_spent", "purchases", "complete_registration"], "limit": 31},
        "ads_get_ad_entities[harian]",
    )
    camps = await step(
        "ads_get_ad_entities", {**base, "level": "campaign", "date_preset": "last_7d", "fields": ["id", "name", "status", "amount_spent", "purchases", "complete_registration"], "limit": 200},
        "ads_get_ad_entities[campaign]",
    )
    checks: list[str] = []
    if daily is not None:
        rows = daily["ad_entities"]
        for f in ("amount_spent", "purchases", "complete_registration"):
            total = num(recon.get(f))
            ssum = sum(num(r.get(f)) or 0 for r in rows)
            if total is not None and not daily["pagination"].get("next_cursor"):
                checks.append(f"harian {f}: {'KONSISTEN' if abs(ssum - total) <= max(1.0, abs(total) * 0.005) else 'BEDA'} ({fmt(ssum)} vs {fmt(total)})")
        ok("ads_get_ad_entities[harian]", f"{len(rows)} baris harian")
    if camps is not None:
        rows = camps["ad_entities"]
        if not camps["pagination"].get("next_cursor"):
            for f in ("amount_spent", "purchases", "complete_registration"):
                total = num(recon.get(f))
                ssum = sum(num(r.get(f)) or 0 for r in rows)
                if total is not None:
                    checks.append(f"campaign {f}: {'KONSISTEN' if abs(ssum - total) <= max(1.0, abs(total) * 0.005) else 'BEDA'} ({fmt(ssum)} vs {fmt(total)})")
        ok("ads_get_ad_entities[campaign]", f"{len(rows)} campaign")
    recon["consistency"] = checks
    campaign_ids = [r["id"] for r in (camps or {}).get("ad_entities", []) if r.get("id")]

    # satu ad untuk preview
    ads = await step("ads_get_ad_entities", {**base, "level": "ad", "limit": 1, "fields": ["id", "name", "status"]}, "ads_get_ad_entities[ad]")
    ad_id = ads["ad_entities"][0]["id"] if ads and ads["ad_entities"] else None
    if ads is not None:
        ok("ads_get_ad_entities[ad]", "level ad OK")

    # 3. tren
    t = await step("ads_insights_performance_trend", base)
    if t is not None:
        ok("ads_insights_performance_trend", f"{len(t['groups'])} grup, jendela {t['window'].get('since')} s/d {t['window'].get('until')}")

    # 4. kreatif
    c = await step("ads_get_creatives", {**base, "limit": 3})
    if c is not None:
        ok("ads_get_creatives", f"{len(c['creatives'])} kreatif")

    # 5. preview
    if ad_id:
        p = await step("ads_get_ad_preview", {"ad_id": str(ad_id)})
        if p is not None:
            ok("ads_get_ad_preview", f"format {p.get('ad_format')}, {len(p['preview_html'])} karakter HTML")
    else:
        skip("ads_get_ad_preview", "akun tidak punya ad untuk dipreview")

    # 6. error delivery
    target = campaign_ids[:1] or [account_id]
    e = await step("ads_get_errors", {"entity_ids": target, "limit": 10})
    if e is not None:
        ok("ads_get_errors", f"{e.get('entities_with_errors', 0)} entitas bermasalah dari target {target[0]}")

    # 7. activity log
    a = await step("ads_account_get_activity_logs", {**base, "start_time": since_iso, "limit": 5})
    if a is not None:
        ok("ads_account_get_activity_logs", f"{a['count']} entri")

    # 8. audiens
    au = await step("ads_get_ad_account_custom_audiences", {**base, "limit": 5})
    if au is not None:
        ok("ads_get_ad_account_custom_audiences", f"{len(au['custom_audiences'])} audiens")

    # 9. dataset + stats
    ds = await step("ads_get_datasets", {**base, "limit": 5})
    dataset_id = None
    if ds is not None:
        dataset_id = ds["datasets"][0].get("dataset_id") if ds["datasets"] else None
        ok("ads_get_datasets", f"{len(ds['datasets'])} dataset")
    if dataset_id:
        st = await step("ads_get_dataset_stats", {"dataset_id": str(dataset_id), "start_time": str(now_ts - 7 * 86400), "end_time": str(now_ts), "granularity": "day"})
        if st is not None:
            ok("ads_get_dataset_stats", f"{len(st['stats'])} bucket harian untuk dataset {dataset_id}")
    else:
        skip("ads_get_dataset_stats", "tidak ada dataset di akun ini")

    # 10. IG dan Page
    ig = await step("ads_get_ig_accounts", {**base, "limit": 5})
    if ig is not None:
        ok("ads_get_ig_accounts", f"{len(ig['ig_accounts'])} akun IG")
    pg = await step("ads_get_ad_account_pages", {**base, "limit": 5})
    if pg is not None:
        ok("ads_get_ad_account_pages", f"{len(pg['pages'])} Page")

    def order(r: Check) -> tuple[int, str]:
        base_name = r.tool.split("[")[0]
        return (ALL_TOOLS.index(base_name) if base_name in ALL_TOOLS else len(ALL_TOOLS), r.tool)

    return sorted(results.values(), key=order), recon


def render(results: list[Check], recon: dict[str, Any], safe: Callable[[str], str]) -> str:
    lines = ["", "HASIL PER TOOL", "-" * 78]
    for r in results:
        lines.append(f"{r.status:<6} {r.tool:<40} {r.detail}")
    counts = {s: sum(1 for r in results if r.status == s) for s in (OK, FAIL, SKIP)}
    covered = {r.tool.split("[")[0] for r in results}
    lines += ["-" * 78, f"OK {counts[OK]} | GAGAL {counts[FAIL]} | LEWAT {counts[SKIP]} | tool tercakup {len(covered & set(ALL_TOOLS))}/12", ""]
    lines.append(f"PENCOCOKAN ADS MANAGER (akun {recon['account_id']}, 'Last 7 days', mata uang {recon.get('currency')})")
    lines.append(f"  rentang dari server : {recon.get('date_range')}")
    for label, key in (("Total spend", "amount_spent"), ("Purchases", "purchases"), ("Complete registration", "complete_registration"),
                       ("Purchase value", "purchase_value"), ("Leads", "leads"), ("Link clicks", "link_clicks"),
                       ("Landing page views", "landing_page_views"), ("Impressions", "impressions")):
        lines.append(f"  {label:<22}: {fmt(recon.get(key))}")
    for c in recon.get("consistency", []):
        lines.append(f"  cek internal        : {c}")
    lines += [
        "  Cocokkan angka di atas dengan Ads Manager (akun sama, 'Last 7 days', atribusi default akun). Selisih kecil bisa karena",
        "  zona waktu akun, atribusi, atau konversi yang datang terlambat. Purchases = omni_purchase, registrasi = omni_complete_registration.",
    ]
    return safe("\n".join(lines))


async def _run_live(account_id: str, token: str) -> int:
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    safe = make_safe(token)
    data_dir = tempfile.mkdtemp(prefix="meta-verify-", dir=os.environ.get("TMPDIR"))
    env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", ""), "META_ACCESS_TOKEN": token, "META_MCP_DATA_DIR": data_dir}
    transport = StdioTransport(command=str(ROOT / ".venv" / "bin" / "meta-ads-mcp"), args=["stdio"], env=env, keep_alive=False)
    async with Client(transport) as client:
        listed = {t.name for t in await client.list_tools()}
        missing = set(ALL_TOOLS) - listed
        extra = listed - set(ALL_TOOLS)
        sys.stdout.write(f"Tool terdaftar di server: {len(listed)} (kurang: {sorted(missing) or '-'}, lebih: {sorted(extra) or '-'})\n")

        async def call(name: str, args: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
            r = await client.call_tool(name, args, raise_on_error=False)
            text = r.content[0].text if r.content else ""
            return bool(r.is_error), text, (r.structured_content or {})

        results, recon = await run_checks(call, account_id, token)
    sys.stdout.write(render(results, recon, safe) + "\n")
    return 1 if any(r.status == FAIL for r in results) or missing else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Uji live pertama MCP Meta Ads (memanggil Meta sungguhan, hanya baca).")
    parser.add_argument("--yes-live", action="store_true", help="konfirmasi bahwa script ini boleh memanggil API Meta sungguhan")
    args = parser.parse_args(argv)
    if not args.yes_live:
        sys.stderr.write("Tidak dijalankan: script ini memanggil API Meta sungguhan. Tambahkan --yes-live setelah Alfian setuju.\n")
        return 2
    token = os.environ.get("META_ACCESS_TOKEN", "")
    account = os.environ.get("META_TEST_AD_ACCOUNT", "").strip().removeprefix("act_")
    if not token or not re.fullmatch(r"\d{5,30}", account):
        sys.stderr.write("Isi env META_ACCESS_TOKEN dan META_TEST_AD_ACCOUNT (angka, boleh diawali act_).\n")
        return 2
    return asyncio.run(_run_live(account, token))


if __name__ == "__main__":
    raise SystemExit(main())
