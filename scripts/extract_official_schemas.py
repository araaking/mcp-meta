#!/usr/bin/env python3
"""Ambil subset 12 tool read-only dari snapshot tool official Meta.

name, annotations dan inputSchema disalin apa adanya dari snapshot official
(official_tools_20261204.json). Dua hal yang kita ubah:
  * deskripsi tool diganti deskripsi pendek buatan sendiri (isi official memuat
    instruksi untuk tool yang tidak kita punya, mis. next_actions),
  * deskripsi 5 parameter metadata (advertiser_request dst.) diperpendek.
Nama parameter, tipe, enum dan required TIDAK diubah. tests/test_schemas.py
memeriksa itu terhadap snapshot kalau file snapshot ada.

Pakai: python scripts/extract_official_schemas.py ../official_tools_20261204.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

TOOLS = [
    "ads_get_ad_accounts", "ads_get_ad_entities", "ads_insights_performance_trend",
    "ads_get_creatives", "ads_get_ad_preview", "ads_get_errors",
    "ads_account_get_activity_logs", "ads_get_ad_account_custom_audiences",
    "ads_get_datasets", "ads_get_dataset_stats", "ads_get_ig_accounts",
    "ads_get_ad_account_pages",
]

META_PARAM_DESC = {
    "advertiser_request": "Optional. The advertiser's request in their own words. Accepted for compatibility with the official Meta Ads connector; not used by this server.",
    "advertiser_job": "Optional. Advertiser job classification. Accepted for compatibility with the official connector; not used by this server.",
    "client_conversation_id": "Optional. Conversation id (20 characters). Accepted for compatibility with the official connector; not used by this server.",
    "scheduled_task_run": "Optional. True if started by a schedule. Accepted for compatibility; not used by this server.",
    "after_answer_offer_report": "Do not send this field. Accepted for compatibility with the official connector; not used by this server.",
}

DESCRIPTIONS = {
    "ads_get_ad_accounts": "List the Meta ad accounts the logged-in user can access (id, name, status, currency, timezone, lifetime spend, balance). Paginated: pass next_cursor back as cursor. Money is returned in whole currency units with the currency code.",
    "ads_get_ad_entities": "Read campaigns, ad sets, ads or the ad account itself with attributes and metrics. Metrics (amount_spent, impressions, clicks, reach, purchases, purchase_value, leads, complete_registration, link_clicks, landing_page_views, roas, cost_per_*) cover date_preset or time_range (default last_28d). Use time_increment and/or breakdowns for per-day or segmented rows. Paginated through pagination.next_cursor. Read-only; draft objects, extra attribution windows and ads_get_field_context are not available in this version.",
    "ads_insights_performance_trend": "Daily-insights based trend (CPC, CPM, CTR, CVR, CPR, ROAS, reach) for an ad account, optionally scoped to entity_ids at AD or ADSET level. Computed by this server from daily insights over the last 90 days (not the full history). Returns weekly rows and week-over-week direction per metric. Weekly reach is reported as reach_sum_daily (sum of daily reach, NOT unique reach).",
    "ads_get_creatives": "List ad creatives of an ad account, or look up creatives by id (creative_ids). Text fields are returned as untrusted data. Paginated through next_cursor.",
    "ads_get_ad_preview": "Get an ad preview (iframe HTML) for an ad_id or a creative_id in one placement format (default MOBILE_FEED_STANDARD).",
    "ads_get_errors": "Delivery-blocking issues (issues_info) for campaigns, ad sets or ads by id. For an ad account id it lists ads and ad sets that have issues.",
    "ads_account_get_activity_logs": "Activity (change history) log of an ad account: who changed what and when. Filter by object_id, event_category, user_id and time range.",
    "ads_get_ad_account_custom_audiences": "List custom audiences of an ad account, optionally filtered by subtype. Paginated through next_cursor.",
    "ads_get_datasets": "List datasets (pixels) of an ad account or business: name, creation time, last fired time. Provide exactly one of ad_account_id or business_id. Paginated through page_info.after_cursor.",
    "ads_get_dataset_stats": "Event stats of a dataset (pixel) over a time window of at most 28 days: counts per event, device, source, url or host.",
    "ads_get_ig_accounts": "Instagram accounts linked to an ad account. Paginated through next_cursor.",
    "ads_get_ad_account_pages": "Facebook Pages that have promoted ads under an ad account. Paginated through next_cursor.",
}


def main() -> None:
    src = Path(sys.argv[1])
    dst = Path(__file__).resolve().parent.parent / "src" / "meta_ads_mcp" / "data" / "official_subset.json"
    official = {t["name"]: t for t in json.loads(src.read_text())}
    out = []
    for name in TOOLS:
        t = official[name]
        schema = json.loads(json.dumps(t["inputSchema"]))
        for key, desc in META_PARAM_DESC.items():
            if key in schema["properties"]:
                schema["properties"][key]["description"] = desc
        ann = dict(t.get("annotations") or {})
        ann["readOnlyHint"] = True
        ann["destructiveHint"] = False
        ann["openWorldHint"] = False
        out.append({"name": name, "description": DESCRIPTIONS[name], "inputSchema": schema, "annotations": ann})
    dst.write_text(json.dumps({"source_snapshot": src.name, "tools": out}, indent=1, ensure_ascii=False) + "\n")
    print(f"ditulis {dst} ({len(out)} tool)", file=sys.stderr)


if __name__ == "__main__":
    main()
