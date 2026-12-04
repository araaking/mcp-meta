"""Unit test fungsi murni: mata uang, insights, guardrail, tren."""

from __future__ import annotations

import json
from datetime import date

import pytest

from meta_ads_mcp import insights as ins
from meta_ads_mcp.currency import OFFSETS, currency_offset, format_amount, minor_to_whole, money
from meta_ads_mcp.errors import UserError


def test_currency_table_has_66_rows_and_idr_is_whole_units():
    assert len(OFFSETS) == 66
    for code in ("IDR", "JPY", "KRW", "VND", "COP", "CLP", "TWD", "HUF"):
        assert currency_offset(code) == 1, code
    for code in ("USD", "EUR", "SGD", "MYR", "THB", "AUD"):
        assert currency_offset(code) == 100, code
    assert currency_offset("idr") == 1 and currency_offset("XXX") is None and currency_offset(None) is None


def test_idr_never_divided_by_100():
    assert minor_to_whole("15000000", "IDR") == 15000000
    assert minor_to_whole(250000, "IDR") == 250000
    assert minor_to_whole("12345", "USD") == 123.45
    assert minor_to_whole("abc", "IDR") is None and minor_to_whole("100", "XXX") is None
    assert money("750000", "idr") == {"amount": 750000, "currency": "IDR"}
    assert money(None, "IDR") is None
    assert format_amount(1500000, "IDR") == "IDR 1,500,000" and format_amount(12.5, "USD") == "USD 12.50"


def test_time_args():
    assert ins.parse_time_args(None, None).date_preset == "last_28d"
    t = ins.parse_time_args(None, json.dumps({"since": "2026-11-01", "until": "2026-11-30"}))
    assert t.span_days == 30 and t.graph_params() == {"time_range": {"since": "2026-11-01", "until": "2026-11-30"}}
    for bad in (("last_7d", '{"since":"2026-01-01","until":"2026-01-02"}'), ("kemarin_lusa", None), (None, "bukan json"), (None, '{"since":"2026-02-01","until":"2026-01-01"}'), (None, '{"since":"1/1/2026","until":"2/1/2026"}')):
        with pytest.raises(UserError):
            ins.parse_time_args(*bad)


def _guard(**kw):
    base = dict(level="campaign", breakdowns=[], time_args=ins.parse_time_args("last_7d", None), time_increment=None, wants_reach=False, allow_async=True)
    return ins.check_guardrails(**{**base, **kw})


def test_guardrails():
    assert _guard() is False
    with pytest.raises(UserError, match="37 bulan"):
        _guard(time_args=ins.parse_time_args(None, json.dumps({"since": "2022-01-01", "until": "2026-01-01"})))
    with pytest.raises(UserError, match="platform_position"):
        _guard(breakdowns=["platform_position"])
    assert _guard(breakdowns=["publisher_platform", "platform_position"]) is False
    with pytest.raises(UserError, match="berat"):
        _guard(level="ad_account", breakdowns=["image_asset"])
    with pytest.raises(UserError, match="reach"):
        _guard(breakdowns=["age"], wants_reach=True, time_args=ins.parse_time_args(None, json.dumps({"since": "2025-01-01", "until": "2026-06-01"})))
    with pytest.raises(UserError):
        _guard(breakdowns=["Age;DROP"])
    long = ins.parse_time_args(None, json.dumps({"since": "2026-01-01", "until": "2026-12-01"}))
    assert _guard(time_args=long, time_increment="1") is True  # panjang + harian => async
    assert _guard(time_args=long) is False  # panjang tanpa breakdown/harian => sync
    assert _guard(time_args=ins.parse_time_args("maximum", None), breakdowns=["age"]) is True
    with pytest.raises(UserError):
        _guard(time_args=long, time_increment="1", allow_async=False)


def test_action_normalisation_priority_and_missing():
    row = {
        "spend": "200000",
        "actions": [{"action_type": "offsite_conversion.fb_pixel_purchase", "value": "4"}, {"action_type": "link_click", "value": "30"}],
        "action_values": [{"action_type": "offsite_conversion.fb_pixel_purchase", "value": "1000000"}],
    }
    assert ins.metric_value(row, "purchases") == 4  # fallback ke varian pixel bila omni tidak ada
    assert ins.metric_value(row, "omni_purchase") == 4  # alias
    assert ins.metric_value(row, "purchase_value") == 1000000.0
    assert ins.metric_value(row, "roas") == 5.0
    assert ins.metric_value(row, "leads") is None
    assert ins.metric_value(row, "link_clicks") == 30
    assert ins.metric_value(row, "cost_per_purchase") == 50000.0  # dihitung dari spend / jumlah
    assert ins.metric_value({"inline_link_clicks": "9"}, "link_clicks") == 9


def test_graph_fields_for():
    f = ins.graph_fields_for(["amount_spent", "purchases", "cost_per_lead", "roas"])
    assert f[0] == "spend" and {"actions", "action_values", "cost_per_action_type"} <= set(f)
    assert ins.graph_fields_for(["impressions"]) == ["impressions"]


def test_results_metric_list_shape():
    row = {"results": [{"indicator": "actions:onsite_conversion.lead_grouped", "values": [{"value": "12", "attribution_windows": ["default"]}]}]}
    assert ins.metric_value(row, "results") == 12.0
    out = ins.normalize_row({**row, "campaign_id": "1", "campaign_name": "C"}, ["results"], [], "campaign")
    assert out["results_indicator"] == "actions:onsite_conversion.lead_grouped" and out["id"] == "1"


def test_weekly_and_trend_summary_edge_cases():
    rows = [{"date_start": f"2026-11-{d:02d}", "spend": "10", "impressions": "100", "clicks": "10", "reach": "50"} for d in range(16, 20)]
    weekly = ins.build_weekly(rows)
    assert len(weekly) == 1 and weekly[0]["days"] == 4 and weekly[0]["week_start"] == "2026-11-16"
    assert weekly[0]["cpc"] == 1.0 and weekly[0]["cpm"] == 100.0 and weekly[0]["roas"] == 0.0
    assert weekly[0]["reach_sum_daily"] == 200 and "reach" not in weekly[0]
    assert ins.trend_summary(weekly)["cpc"]["status"].startswith("data kurang")
    assert ins._monday(date(2026, 12, 4)) == date(2026, 11, 30)  # noqa: SLF001
