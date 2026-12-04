"""Insights: guardrail, parameter, normalisasi metrik, report async, dan hitung tren.

Asal pola (lihat NOTICE):
  * Guardrail (tolak > 37 bulan, breakdown berat di level akun, rentang lebar +
    breakdown harus async): byadsco/meta-ads-mcp `src/tools/insights-guardrails.ts` (MIT).
  * `use_unified_attribution_setting=true` sebagai default: gomarble (MIT) dan byadsco.
  * Report async dua langkah (buat job, poll status, baca hasil): mikusnuz/meta-ads-mcp (MIT).
  * Validasi pasangan breakdown (platform_position wajib bersama publisher_platform):
    ide dari pipeboard (BSL, hanya ide).
  * Normalisasi actions/action_values/cost_per_action_type ke purchases, leads, dst.:
    desain kita sendiri, mengikuti field yang dipakai ~/work/nuliskata-meta/nk_update.py.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from meta_ads_mcp.errors import UserError
from meta_ads_mcp.graph import GraphClient

# ------------------------------------------------------------------ konstanta

DATE_PRESETS = (
    "today", "yesterday", "this_month", "last_month", "this_quarter", "maximum", "data_maximum",
    "last_3d", "last_7d", "last_14d", "last_28d", "last_30d", "last_90d", "last_week_mon_sun",
    "last_week_sun_sat", "last_quarter", "last_year", "this_week_mon_today", "this_week_sun_today",
    "this_year",
)  # fmt: skip

# Perkiraan panjang preset (hari), dipakai untuk guardrail rentang.
PRESET_DAYS = {
    "today": 1, "yesterday": 1, "this_month": 31, "last_month": 31, "this_quarter": 92,
    "maximum": 37 * 30, "data_maximum": 37 * 30, "last_3d": 3, "last_7d": 7, "last_14d": 14,
    "last_28d": 28, "last_30d": 30, "last_90d": 90, "last_week_mon_sun": 7, "last_week_sun_sat": 7,
    "last_quarter": 92, "last_year": 366, "this_week_mon_today": 7, "this_week_sun_today": 7,
    "this_year": 366,
}  # fmt: skip

MAX_RETENTION_DAYS = 37 * 30  # 37 bulan, batas retensi insights Meta
ASYNC_THRESHOLD_DAYS = 92  # di atas ini + breakdown/harian => wajib async
REACH_BREAKDOWN_MAX_DAYS = 13 * 30
MAX_BREAKDOWNS = 3

HIGH_CARDINALITY_BREAKDOWNS = frozenset(
    {
        "product_id", "action_target_id", "body_asset", "call_to_action_asset",
        "description_asset", "image_asset", "link_url_asset", "title_asset", "video_asset",
    }
)  # fmt: skip

_BREAKDOWN_RE = re.compile(r"^[a-z_]{2,60}$")
_INCREMENT_RE = re.compile(r"^(?:[1-9]|[1-8][0-9]|90|monthly|all_days)$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

ASYNC_POLL_TIMEOUT_S = 120.0
ASYNC_CURSOR_PREFIX = "ar."
_CURSOR_RE = re.compile(r"^[A-Za-z0-9_\-=+/]{1,2000}$")
_ASYNC_CURSOR_RE = re.compile(r"^ar\.(\d{1,30})\.([A-Za-z0-9_\-=+/]{0,2000})$")

LEVEL_TO_GRAPH = {"ad_account": "account", "account": "account", "campaign": "campaign", "adset": "adset", "ad": "ad"}


# --------------------------------------------------------------- waktu

@dataclass(frozen=True)
class TimeArgs:
    date_preset: str | None
    since: date | None
    until: date | None

    @property
    def span_days(self) -> int:
        if self.since and self.until:
            return (self.until - self.since).days + 1
        return PRESET_DAYS.get(self.date_preset or "", 28)

    def graph_params(self) -> dict[str, Any]:
        if self.date_preset:
            return {"date_preset": self.date_preset}
        assert self.since and self.until
        return {"time_range": {"since": self.since.isoformat(), "until": self.until.isoformat()}}

    def describe(self) -> dict[str, Any]:
        if self.date_preset:
            return {"date_preset": self.date_preset}
        assert self.since and self.until
        return {"since": self.since.isoformat(), "until": self.until.isoformat()}


def parse_time_args(date_preset: str | None, time_range: Any) -> TimeArgs:
    if date_preset and time_range:
        raise UserError("Isi date_preset ATAU time_range, jangan keduanya.")
    if time_range:
        data = time_range
        if isinstance(time_range, str):
            try:
                data = json.loads(time_range)
            except ValueError:
                raise UserError('time_range harus JSON string: {"since":"YYYY-MM-DD","until":"YYYY-MM-DD"}.') from None
        if not isinstance(data, dict) or not _DATE_RE.match(str(data.get("since", ""))) or not _DATE_RE.match(
            str(data.get("until", ""))
        ):
            raise UserError('time_range butuh since dan until format YYYY-MM-DD.')
        try:
            since, until = date.fromisoformat(data["since"]), date.fromisoformat(data["until"])
        except ValueError:
            raise UserError("Tanggal di time_range tidak valid.") from None
        if until < since:
            raise UserError("time_range.until tidak boleh sebelum since.")
        return TimeArgs(None, since, until)
    preset = date_preset or "last_28d"
    if preset not in DATE_PRESETS:
        raise UserError(f"date_preset tidak dikenal: {preset!r}. Pilihan: {', '.join(DATE_PRESETS)}.")
    return TimeArgs(preset, None, None)


# ---------------------------------------------------------------- guardrail

def check_guardrails(
    *,
    level: str,
    breakdowns: list[str],
    time_args: TimeArgs,
    time_increment: str | None,
    wants_reach: bool,
    allow_async: bool,
) -> bool:
    """Tolak kombinasi berat SEBELUM memanggil Graph. Return True kalau harus lewat report async."""
    for b in breakdowns:
        if not _BREAKDOWN_RE.match(b):
            raise UserError(f"Nama breakdown tidak valid: {b!r}.")
    if len(set(breakdowns)) != len(breakdowns):
        raise UserError("Breakdown duplikat.")
    if len(breakdowns) > MAX_BREAKDOWNS:
        raise UserError(f"Maksimum {MAX_BREAKDOWNS} breakdown per permintaan.")
    if "platform_position" in breakdowns and "publisher_platform" not in breakdowns:
        raise UserError("platform_position wajib berpasangan dengan publisher_platform.")
    if time_increment is not None and not _INCREMENT_RE.match(time_increment):
        raise UserError(
            'time_increment harus string "1" sampai "90", "monthly", atau "all_days" (bukan angka, bukan "daily").'
        )
    if LEVEL_TO_GRAPH.get(level) == "account" and any(b in HIGH_CARDINALITY_BREAKDOWNS for b in breakdowns):
        raise UserError(
            "Level ad_account tidak bisa digabung dengan breakdown berat (product_id, action_target_id, *_asset). "
            "Pakai level ad atau adset."
        )

    span = time_args.span_days
    if time_args.since and span > MAX_RETENTION_DAYS:
        raise UserError("Rentang tanggal melebihi retensi insights Meta (37 bulan). Persempit time_range.")
    if breakdowns and wants_reach and span > REACH_BREAKDOWN_MAX_DAYS:
        raise UserError("Metrik reach/frequency dengan breakdown dibatasi Meta untuk rentang maksimal 13 bulan.")

    heavy_shape = bool(breakdowns) or (time_increment not in (None, "all_days", "monthly"))
    if heavy_shape and span > ASYNC_THRESHOLD_DAYS:
        if not allow_async:
            raise UserError(
                f"Rentang {span} hari dengan breakdown/harian terlalu berat untuk request sync "
                f"(maks {ASYNC_THRESHOLD_DAYS} hari). Perkecil rentang, atau aktifkan report async di server."
            )
        return True
    return False


# --------------------------------------------------------------- metrik

# nama field (official + alias) -> (field Graph, tipe)
PLAIN_METRICS: dict[str, tuple[str, str]] = {
    "amount_spent": ("spend", "f"), "spend": ("spend", "f"),
    "impressions": ("impressions", "i"), "clicks": ("clicks", "i"), "reach": ("reach", "i"),
    "frequency": ("frequency", "f"), "ctr": ("ctr", "f"), "cpc": ("cpc", "f"), "cpm": ("cpm", "f"),
    "cpp": ("cpp", "f"), "inline_link_clicks": ("inline_link_clicks", "i"),
    "unique_clicks": ("unique_clicks", "i"),
    "quality_ranking": ("quality_ranking", "s"),
    "engagement_rate_ranking": ("engagement_rate_ranking", "s"),
    "conversion_rate_ranking": ("conversion_rate_ranking", "s"),
}  # fmt: skip

_PURCHASE = ("omni_purchase", "purchase", "offsite_conversion.fb_pixel_purchase")
_LEAD = ("lead", "offsite_conversion.fb_pixel_lead", "onsite_conversion.lead_grouped")
_REG = ("omni_complete_registration", "complete_registration", "offsite_conversion.fb_pixel_complete_registration")
_LPV = ("landing_page_view", "omni_landing_page_view")
_LINK = ("link_click",)

# nama normal -> (jenis, prioritas action_type)
ACTION_METRICS: dict[str, tuple[str, tuple[str, ...]]] = {
    "purchases": ("count", _PURCHASE), "purchase_value": ("value", _PURCHASE),
    "leads": ("count", _LEAD), "complete_registration": ("count", _REG),
    "link_clicks": ("count", _LINK), "landing_page_views": ("count", _LPV),
    "cost_per_purchase": ("cost", _PURCHASE), "cost_per_lead": ("cost", _LEAD),
    "cost_per_complete_registration": ("cost", _REG), "cost_per_link_click": ("cost", _LINK),
    "cost_per_landing_page_view": ("cost", _LPV),
}  # fmt: skip

# alias nama official/lama -> nama normal
ALIASES = {
    "link_click": "link_clicks", "landing_page_view": "landing_page_views",
    "omni_purchase": "purchases", "omni_purchase_values": "purchase_value",
    "omni_purchase_value": "purchase_value", "omni_complete_registration": "complete_registration",
    "purchase": "purchases", "lead": "leads",
}  # fmt: skip

RESULT_METRICS = ("results", "cost_per_result")
DERIVED_METRICS = ("roas",)

SUPPORTED_METRICS = tuple(
    sorted({*PLAIN_METRICS, *ACTION_METRICS, *ALIASES, *RESULT_METRICS, *DERIVED_METRICS})
)


def is_metric(name: str) -> bool:
    return name in PLAIN_METRICS or name in ACTION_METRICS or name in ALIASES or name in RESULT_METRICS or name in DERIVED_METRICS


def graph_fields_for(names: list[str]) -> list[str]:
    """Field Graph yang harus diminta untuk daftar metrik ini."""
    out: list[str] = []

    def add(f: str) -> None:
        if f not in out:
            out.append(f)

    for n in names:
        n = ALIASES.get(n, n)
        if n in PLAIN_METRICS:
            add(PLAIN_METRICS[n][0])
        elif n in ACTION_METRICS:
            kind = ACTION_METRICS[n][0]
            add({"count": "actions", "value": "action_values", "cost": "cost_per_action_type"}[kind])
            if kind == "cost":
                add("spend")
                add("actions")  # fallback: spend / jumlah
            if n == "link_clicks":
                add("inline_link_clicks")
        elif n in RESULT_METRICS:
            add(n)
        elif n == "roas":
            add("action_values")
            add("spend")
    return out


def _f(x: Any) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _i(x: Any) -> int | None:
    v = _f(x)
    return None if v is None else int(v)


def action_total(rows: Any, priority: tuple[str, ...]) -> float | None:
    """Ambil nilai action_type pertama yang ada menurut prioritas (tidak dijumlah: hindari hitung ganda)."""
    if not isinstance(rows, list):
        return None
    by_type: dict[str, float] = {}
    for r in rows:
        if isinstance(r, dict) and isinstance(r.get("action_type"), str):
            v = _f(r.get("value"))
            if v is not None:
                by_type[r["action_type"]] = v
    for t in priority:
        if t in by_type:
            return by_type[t]
    return None


def _count(v: float | None) -> int | float | None:
    if v is None:
        return None
    return int(v) if float(v).is_integer() else v


def _result_value(raw: Any) -> tuple[float | None, str | None]:
    """`results` / `cost_per_result` dari Graph: list [{indicator, values:[{value}]}] atau skalar."""
    if isinstance(raw, list) and raw and isinstance(raw[0], dict):
        item = raw[0]
        vals = item.get("values")
        v = _f(vals[0].get("value")) if isinstance(vals, list) and vals and isinstance(vals[0], dict) else _f(item.get("value"))
        ind = item.get("indicator")
        return v, ind if isinstance(ind, str) else None
    return _f(raw), None


def metric_value(row: dict[str, Any], name: str) -> Any:
    """Hitung satu metrik dari satu baris insights mentah."""
    key = ALIASES.get(name, name)
    if key in PLAIN_METRICS:
        field, typ = PLAIN_METRICS[key]
        raw = row.get(field)
        if typ == "i":
            return _i(raw)
        if typ == "f":
            return _f(raw)
        return raw if isinstance(raw, str) else None
    if key in ACTION_METRICS:
        kind, prio = ACTION_METRICS[key]
        if kind == "count":
            v = action_total(row.get("actions"), prio)
            if v is None and key == "link_clicks":
                v = _f(row.get("inline_link_clicks"))
            return _count(v)
        if kind == "value":
            return action_total(row.get("action_values"), prio)
        v = action_total(row.get("cost_per_action_type"), prio)
        if v is None:  # Graph tidak mengisi cost_per_action_type: hitung dari spend / jumlah
            spend = _f(row.get("spend"))
            cnt_key = key.replace("cost_per_", "")
            cnt_key = {"purchase": "purchases", "lead": "leads", "link_click": "link_clicks"}.get(cnt_key, cnt_key)
            cnt = metric_value(row, cnt_key)
            if spend is not None and cnt:
                v = spend / cnt
        return None if v is None else round(v, 4)
    if key == "roas":
        spend = _f(row.get("spend"))
        pv = metric_value(row, "purchase_value")
        return round(pv / spend, 4) if spend and pv is not None else None
    if key in RESULT_METRICS:
        v, _ = _result_value(row.get(key))
        return v
    return None


_IDENTITY_KEYS = (
    "account_id", "campaign_id", "campaign_name", "adset_id", "adset_name", "ad_id", "ad_name",
    "date_start", "date_stop", "account_currency",
)  # fmt: skip


def normalize_row(row: dict[str, Any], wanted: list[str], breakdowns: list[str], level: str) -> dict[str, Any]:
    """Satu baris insights Graph -> baris rapi. Hanya metrik yang diminta, nama sesuai permintaan."""
    out: dict[str, Any] = {}
    gl = LEVEL_TO_GRAPH.get(level, level)
    if gl in ("campaign", "adset", "ad"):
        out["id"] = row.get(f"{gl}_id")
        out["name"] = row.get(f"{gl}_name")
    for k in _IDENTITY_KEYS:
        if k in row and not (gl != "account" and k in (f"{gl}_id", f"{gl}_name")):
            out[k] = row[k]
    for b in breakdowns:
        if b in row:
            out[b] = row[b]
    for name in wanted:
        out[name] = metric_value(row, name)
        if ALIASES.get(name, name) in RESULT_METRICS:
            _, ind = _result_value(row.get(ALIASES.get(name, name)))
            if ind:
                out[f"{name}_indicator"] = ind
    return out


# ------------------------------------------------------------ pengambilan data

def identity_fields(level: str) -> list[str]:
    gl = LEVEL_TO_GRAPH[level]
    return {
        "account": ["account_id"],
        "campaign": ["campaign_id", "campaign_name"],
        "adset": ["adset_id", "adset_name", "campaign_id"],
        "ad": ["ad_id", "ad_name", "adset_id", "campaign_id"],
    }[gl]


def validate_cursor(cursor: str | None) -> None:
    if cursor and not (_CURSOR_RE.match(cursor) or _ASYNC_CURSOR_RE.match(cursor)):
        raise UserError("Cursor tidak valid. Pakai persis nilai next_cursor dari respons sebelumnya.")


@dataclass
class InsightsPage:
    rows: list[dict[str, Any]]  # baris mentah Graph
    next_cursor: str | None
    used_async: bool = False


async def fetch_insights_page(
    client: GraphClient,
    account_id: str,
    *,
    level: str,
    graph_fields: list[str],
    time_args: TimeArgs,
    time_increment: str | None = None,
    breakdowns: list[str] | None = None,
    filtering: list[dict[str, Any]] | None = None,
    sort: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
    use_async: bool = False,
    use_unified_attribution_setting: bool = True,
) -> InsightsPage:
    """Satu halaman insights mentah. Cursor async berbentuk `ar.<report_run_id>.<after>`."""
    validate_cursor(cursor)
    limit = max(1, min(int(limit), 1000))

    if cursor and (m := _ASYNC_CURSOR_RE.match(cursor)):
        run_id, after = m.group(1), m.group(2)
        res = await client.get(f"{run_id}/insights", {"limit": limit, "after": after or None}, account_id=account_id)
        return _page_from(res, run_id)

    params: dict[str, Any] = {
        "level": LEVEL_TO_GRAPH[level],
        "fields": ",".join(dict.fromkeys([*identity_fields(level), *graph_fields])),
        **time_args.graph_params(),
        "use_unified_attribution_setting": use_unified_attribution_setting,
    }
    if time_increment and time_increment != "all_days":
        params["time_increment"] = time_increment
    if breakdowns:
        params["breakdowns"] = ",".join(breakdowns)
    if filtering:
        params["filtering"] = filtering
    if sort:
        params["sort"] = [sort]

    if use_async:
        run_id = await client.create_insights_report(account_id, params)
        await wait_for_report(client, account_id, run_id)
        res = await client.get(f"{run_id}/insights", {"limit": limit}, account_id=account_id)
        return _page_from(res, run_id)

    params["limit"] = limit
    if cursor:
        params["after"] = cursor
    res = await client.get(f"act_{account_id}/insights", params, account_id=account_id)
    return _page_from(res, None)


def _page_from(res: Any, run_id: str | None) -> InsightsPage:
    data = res.body.get("data") if isinstance(res.body, dict) else None
    rows = [r for r in (data or []) if isinstance(r, dict)]
    nxt = res.next_cursor
    if run_id and nxt:
        nxt = f"{ASYNC_CURSOR_PREFIX}{run_id}.{nxt}"
    return InsightsPage(rows, nxt, used_async=run_id is not None)


async def wait_for_report(client: GraphClient, account_id: str, run_id: str, timeout_s: float = ASYNC_POLL_TIMEOUT_S) -> None:
    """Langkah 2 report async: poll sampai selesai. Gagal/timeout jadi pesan jelas."""
    waited = 0.0
    interval = 1.0
    while True:
        res = await client.get(run_id, {"fields": "async_status,async_percent_completion"}, account_id=account_id)
        status = res.body.get("async_status") if isinstance(res.body, dict) else None
        if status == "Job Completed":
            return
        if status in ("Job Failed", "Job Skipped"):
            raise UserError(f"Report async Meta gagal ({status}). Perkecil rentang tanggal atau jumlah breakdown.")
        if waited >= timeout_s:
            raise UserError(
                "Report async Meta belum selesai setelah "
                f"{int(timeout_s)} detik. Perkecil rentang tanggal atau jumlah breakdown, lalu coba lagi."
            )
        await client.sleep(interval)
        waited += interval
        interval = min(interval * 1.5, 8.0)


# ------------------------------------------------------------------- tren

TREND_METRICS = ("cpc", "cpm", "ctr", "cvr", "cpr", "roas", "reach")
# True = makin tinggi makin baik
POLARITY = {"cpc": False, "cpm": False, "ctr": True, "cvr": True, "cpr": False, "roas": True, "reach": True}
FLAT_THRESHOLD_PCT = 5.0

# Reach per hari tidak bisa dijumlahkan jadi reach unik mingguan (orang yang sama dihitung berulang).
# Karena itu kolom mingguannya diberi nama yang jujur dan selalu disertai catatan.
REACH_WEEKLY_KEY = "reach_sum_daily"
REACH_NOTE = "reach_sum_daily = jumlah reach harian dalam seminggu. BUKAN reach unik: orang yang sama bisa terhitung di beberapa hari."
WEEKLY_KEY = {"reach": REACH_WEEKLY_KEY}

TREND_DEFINITIONS = {
    "cpc": "spend / clicks (semua klik)",
    "cpm": "spend / impressions * 1000",
    "ctr": "clicks / impressions * 100 (semua klik)",
    "cvr": "konversi / clicks * 100; konversi = purchases + leads + complete_registration",
    "cpr": "spend / konversi (purchases + leads + complete_registration)",
    "roas": "purchase_value / spend",
    "reach": REACH_NOTE,
}

_SUM_FIELDS = ("spend", "impressions", "clicks", "reach", "purchases", "purchase_value", "leads", "complete_registration")


def trend_wanted_fields() -> list[str]:
    return graph_fields_for(["spend", "impressions", "clicks", "reach", "purchases", "purchase_value", "leads", "complete_registration"])


def day_values(row: dict[str, Any]) -> dict[str, float]:
    out: dict[str, float] = {}
    for f in _SUM_FIELDS:
        v = metric_value(row, f)
        out[f] = float(v) if v is not None else 0.0
    return out


def derived(sums: dict[str, float]) -> dict[str, float | None]:
    spend, impr, clicks = sums["spend"], sums["impressions"], sums["clicks"]
    conv = sums["purchases"] + sums["leads"] + sums["complete_registration"]

    def div(a: float, b: float, mult: float = 1.0, nd: int = 4) -> float | None:
        return round(a / b * mult, nd) if b else None

    return {
        "cpc": div(spend, clicks),
        "cpm": div(spend, impr, 1000),
        "ctr": div(clicks, impr, 100),
        "cvr": div(conv, clicks, 100),
        "cpr": div(spend, conv),
        "roas": div(sums["purchase_value"], spend),
        REACH_WEEKLY_KEY: sums["reach"] if sums["reach"] else None,
    }


def _monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def build_weekly(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Gabung baris harian (satu entitas) jadi baris mingguan (Senin-Minggu)."""
    weeks: dict[date, dict[str, Any]] = {}
    for r in rows:
        ds = r.get("date_start")
        if not isinstance(ds, str):
            continue
        try:
            d = date.fromisoformat(ds)
        except ValueError:
            continue
        w = weeks.setdefault(_monday(d), {"days": 0, **{f: 0.0 for f in _SUM_FIELDS}})
        w["days"] += 1
        for f, v in day_values(r).items():
            w[f] += v
    out = []
    for monday in sorted(weeks):
        w = weeks[monday]
        row = {"week_start": monday.isoformat(), "days": w["days"]}
        row.update(
            {
                WEEKLY_KEY.get(f, f): round(w[f], 4) if f in ("spend", "purchase_value") else _count(round(w[f], 4))
                for f in _SUM_FIELDS
            }
        )
        row.update(derived({f: w[f] for f in _SUM_FIELDS}))
        out.append(row)
    return out


def _direction(change_pct: float) -> str:
    if abs(change_pct) < FLAT_THRESHOLD_PCT:
        return "stabil"
    return "naik" if change_pct > 0 else "turun"


def trend_summary(weekly: list[dict[str, Any]], metrics: tuple[str, ...] = TREND_METRICS) -> dict[str, Any]:
    """Bandingkan minggu terakhir dengan minggu sebelumnya (pakai minggu penuh kalau ada >= 2)."""
    full = [w for w in weekly if w["days"] == 7]
    pool = full if len(full) >= 2 else weekly
    out: dict[str, Any] = {}
    for m in metrics:
        if len(pool) < 2:
            out[m] = {"status": "data kurang (butuh minimal 2 minggu)"}
            continue
        last, prev = pool[-1], pool[-2]
        key = WEEKLY_KEY.get(m, m)
        lv, pv = last.get(key), prev.get(key)
        if lv is None or pv is None or pv == 0:
            out[m] = {"last_week": lv, "previous_week": pv, "status": "tidak bisa dibandingkan"}
            continue
        change = (lv - pv) / pv * 100
        direction = _direction(change)
        verdict = "netral" if direction == "stabil" else (
            "membaik" if (change > 0) == POLARITY[m] else "memburuk"
        )
        out[m] = {
            "last_week": lv, "previous_week": pv, "change_pct": round(change, 1),
            "direction": direction, "assessment": verdict,
            "weeks_compared": [prev["week_start"], last["week_start"]],
        }
        if m == "reach":
            out[m]["note"] = REACH_NOTE
    return out


def group_rows(rows: list[dict[str, Any]], level: str) -> dict[str, dict[str, Any]]:
    """Kelompokkan baris harian per entitas pada level itu. Akun: satu kelompok."""
    gl = LEVEL_TO_GRAPH[level]
    groups: dict[str, dict[str, Any]] = {}
    for r in rows:
        gid = str(r.get(f"{gl}_id") or r.get("account_id") or "account")
        g = groups.setdefault(gid, {"id": gid, "name": r.get(f"{gl}_name"), "rows": []})
        g["rows"].append(r)
    return groups
