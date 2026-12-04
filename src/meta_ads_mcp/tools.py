"""Handler 12 tool read-only. Nama dan inputSchema mengikuti connector official Meta.

Tiap handler: (ToolContext, args) -> dict. Validasi skema JSON sudah dilakukan
sebelum sampai sini; di sini hanya aturan semantik dan pemanggilan Graph (GET).
Parameter official yang belum didukung diterima lalu ditolak dengan UserError,
tidak pernah diabaikan diam-diam. Parameter "hint" (advertiser_*, hide_ui, ...)
memang hanya metadata untuk pihak official dan diabaikan (lihat HINT_PARAMS).

Batch id lewat `GET /?ids=` mengikuti pola gomarble/facebook-ads-mcp-server (MIT,
Copyright (c) 2025 Gomarble); lihat NOTICE.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from meta_ads_mcp import insights as ins
from meta_ads_mcp.config import Settings
from meta_ads_mcp.currency import minor_to_whole, money, normalize_code
from meta_ads_mcp.errors import Category, MetaAPIError, UserError
from meta_ads_mcp.graph import GraphClient

# Metadata untuk sistem official; tidak mengubah hasil. Diterima dan diabaikan (didokumentasikan).
HINT_PARAMS = frozenset(
    {
        "advertiser_request", "advertiser_job", "client_conversation_id", "scheduled_task_run",
        "after_answer_offer_report", "show_suggested_actions", "hide_ui", "conversation_intent",
        "conversation_topic", "reporting_purpose", "include_additional_context",
    }
)  # fmt: skip

_DIGITS = re.compile(r"^\d{1,30}$")
_ACCOUNT = re.compile(r"^(?:act_)?(\d{5,30})$")
_CURSOR = re.compile(r"^[A-Za-z0-9_\-=+/]{1,2000}$")
BATCH = 50

ACCOUNT_STATUS = {
    1: "ACTIVE", 2: "DISABLED", 3: "UNSETTLED", 7: "PENDING_RISK_REVIEW", 8: "PENDING_SETTLEMENT",
    9: "IN_GRACE_PERIOD", 100: "PENDING_CLOSURE", 101: "CLOSED", 201: "ANY_ACTIVE", 202: "ANY_CLOSED",
}  # fmt: skip


@dataclass
class ToolContext:
    client: GraphClient
    settings: Settings
    currency_cache: dict[tuple[str, str], str | None] = field(default_factory=dict)
    today: Callable[[], date] = lambda: datetime.now(UTC).date()
    now: Callable[[], datetime] = lambda: datetime.now(UTC)


# ------------------------------------------------------------------ helper umum

def account_id_of(value: Any, name: str = "ad_account_id") -> str:
    m = _ACCOUNT.match(str(value or "").strip())
    if not m:
        raise UserError(f"{name} harus berupa angka (boleh diawali act_).")
    return m.group(1)


def numeric_ids(values: Any, name: str, maximum: int) -> list[str]:
    if not isinstance(values, list) or not values:
        raise UserError(f"{name} harus berisi minimal satu id.")
    if len(values) > maximum:
        raise UserError(f"{name} maksimal {maximum} id.")
    out: list[str] = []
    for v in values:
        if not _DIGITS.match(str(v)):
            raise UserError(f"{name}: id harus angka saja, dapat {str(v)[:30]!r}.")
        out.append(str(v))
    return list(dict.fromkeys(out))


def clean_cursor(cursor: Any) -> str | None:
    if cursor in (None, ""):
        return None
    ins.validate_cursor(str(cursor))
    return str(cursor)


def page_limit(value: Any, default: int, maximum: int) -> int:
    if value is None:
        return default
    return max(1, min(int(value), maximum))


def chunks(items: list[str], n: int = BATCH) -> list[list[str]]:
    return [items[i : i + n] for i in range(0, len(items), n)]


async def account_currency(ctx: ToolContext, account_id: str) -> str | None:
    key = (ctx.client.token_hash, account_id)
    if key not in ctx.currency_cache:
        res = await ctx.client.get(f"act_{account_id}", {"fields": "currency"}, account_id=account_id)
        ctx.currency_cache[key] = normalize_code(res.body.get("currency")) if isinstance(res.body, dict) else None
    return ctx.currency_cache[key]


def _rows(res: Any) -> list[dict[str, Any]]:
    data = res.body.get("data") if isinstance(res.body, dict) else None
    return [r for r in (data or []) if isinstance(r, dict)]


# ------------------------------------------------------------ ads_get_ad_accounts

async def ads_get_ad_accounts(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    cursor = clean_cursor(a.get("cursor"))
    limit = page_limit(a.get("limit"), 50, 100)
    res = await ctx.client.get(
        "me/adaccounts",
        {
            "fields": "account_id,name,account_status,disable_reason,currency,timezone_name,amount_spent,balance,spend_cap",
            "limit": limit,
            "after": cursor,
        },
    )
    accounts = []
    for r in _rows(res):
        cur = normalize_code(r.get("currency"))
        code = r.get("account_status")
        spend_cap = money(r.get("spend_cap"), cur) if str(r.get("spend_cap") or "0") != "0" else None
        accounts.append(
            {
                "ad_account_id": str(r.get("account_id") or str(r.get("id", "")).removeprefix("act_")),
                "name": r.get("name"),
                "account_status": ACCOUNT_STATUS.get(code, str(code)) if code is not None else None,
                "currency": cur,
                "timezone": r.get("timezone_name"),
                "amount_spent_lifetime": money(r.get("amount_spent"), cur),
                "balance": money(r.get("balance"), cur),
                "spend_cap": spend_cap,
            }
        )
    return {"ad_accounts": accounts, "count": len(accounts), "next_cursor": res.next_cursor}


# ------------------------------------------------------------ ads_get_ad_entities

# Atribut non-metrik yang didukung per level: nama -> field Graph (None = sama).
_COMMON = {
    "id": None, "name": None, "status": None, "effective_status": None, "configured_status": None,
    "created_time": None, "updated_time": None, "issues_info": None,
}  # fmt: skip
LEVEL_ATTRS: dict[str, dict[str, str | None]] = {
    "campaign": {
        **_COMMON, "objective": None, "buying_type": None, "bid_strategy": None, "daily_budget": None,
        "lifetime_budget": None, "budget_remaining": None, "start_time": None, "stop_time": None,
        "special_ad_categories": None,
    },
    "adset": {
        **_COMMON, "campaign_id": None, "campaign_name": "campaign{name}", "optimization_goal": None,
        "billing_event": None, "bid_strategy": None, "bid_amount": None, "daily_budget": None,
        "lifetime_budget": None, "budget_remaining": None, "start_time": None, "end_time": None,
        "destination_type": None, "promoted_object": None, "targeting": None, "learning_stage_info": None,
    },
    "ad": {
        **_COMMON, "campaign_id": None, "campaign_name": "campaign{name}", "adset_id": None,
        "adset_name": "adset{name}", "creative_id": "creative{id}",
    },
    "account": {
        "id": None, "name": None, "currency": None, "account_status": None, "timezone_name": None,
        "balance": None, "spend_cap": None, "disable_reason": None,
    },
}  # fmt: skip
MONEY_ATTRS = frozenset({"daily_budget", "lifetime_budget", "budget_remaining", "bid_amount", "balance", "spend_cap"})
_EXPANSIONS = {"campaign_name": ("campaign", "name"), "adset_name": ("adset", "name"), "creative_id": ("creative", "id")}
EDGES = {"campaign": "campaigns", "adset": "adsets", "ad": "ads"}
_NATIVE_INSIGHT_ATTRS = frozenset({"campaign_id", "campaign_name", "adset_id", "adset_name"})
FILTER_OPS = frozenset(
    {
        "EQUAL", "NOT_EQUAL", "GREATER_THAN", "GREATER_THAN_OR_EQUAL", "LESS_THAN", "LESS_THAN_OR_EQUAL",
        "IN_RANGE", "NOT_IN_RANGE", "CONTAIN", "NOT_CONTAIN", "IN", "NOT_IN", "STARTS_WITH", "ANY", "ALL",
        "NONE", "AFTER", "BEFORE", "ON_OR_AFTER", "ON_OR_BEFORE",
    }
)  # fmt: skip
_ID_AT_EDGE = {"campaign": "campaign.id", "adset": "adset.id", "ad": "ad.id"}


def _level(a: dict[str, Any]) -> str:
    raw = a.get("level") or "campaign"
    if raw not in ins.LEVEL_TO_GRAPH:
        raise UserError("level harus salah satu dari: ad_account, campaign, adset, ad (alias: account).")
    return "account" if raw in ("ad_account", "account") else raw


def _check_filtering(raw: Any, level: str) -> list[dict[str, Any]]:
    out = []
    for f in raw or []:
        op = str(f.get("operator", "")).upper()
        if op not in FILTER_OPS:
            raise UserError(f"Operator filter tidak dikenal: {f.get('operator')!r}.")
        field_name = str(f["field"])
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_.]{0,80}$", field_name):
            raise UserError(f"Nama field filter tidak valid: {field_name!r}.")
        out.append({"field": field_name, "operator": op, "value": [str(v) for v in f["value"]]})
    return out


def _edge_filtering(filters: list[dict[str, Any]], level: str) -> list[dict[str, Any]]:
    """Di edge entitas, field level sendiri tidak diberi prefix (campaign.name -> name di /campaigns)."""
    out = []
    for f in filters:
        name = f["field"]
        if name.startswith(f"{level}.") and name != _ID_AT_EDGE.get(level):
            name = name.split(".", 1)[1]
        out.append({**f, "field": name})
    return out


@dataclass
class FieldPlan:
    metrics: list[str]
    attrs: list[str]


def plan_fields(requested: list[str] | None, level: str) -> FieldPlan:
    fields = list(requested or [])
    if not fields:
        fields = ["id", "name", "amount_spent"] + ([] if level == "account" else ["status", "effective_status"])
    metrics: list[str] = []
    attrs: list[str] = ["id"]
    bad: list[str] = []
    for f in fields:
        if f in ("date_start", "date_stop"):
            continue
        if ins.is_metric(f):
            metrics.append(f)
        elif f in LEVEL_ATTRS[level]:
            if f not in attrs:
                attrs.append(f)
        else:
            bad.append(f)
    if bad:
        raise UserError(
            f"Field belum didukung di versi ini untuk level {level}: {', '.join(bad)}. "
            f"Atribut: {', '.join(sorted(LEVEL_ATTRS[level]))}. Metrik: {', '.join(ins.SUPPORTED_METRICS)}."
        )
    if level == "account" and "cost_per_result" in metrics:
        raise UserError("cost_per_result tidak didukung di level ad_account. Pakai level campaign.")
    return FieldPlan(list(dict.fromkeys(metrics)), attrs)


def graph_attr_fields(attrs: list[str], level: str) -> str:
    out: list[str] = []
    for a in attrs:
        g = LEVEL_ATTRS[level].get(a) or a
        if g not in out:
            out.append(g)
    return ",".join(out)


def read_attrs(raw: dict[str, Any], attrs: list[str], currency: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for a in attrs:
        if a in _EXPANSIONS:
            parent, key = _EXPANSIONS[a]
            node = raw.get(parent)
            out[a] = node.get(key) if isinstance(node, dict) else None
            continue
        v = raw.get(a)
        if a in MONEY_ATTRS and v not in (None, ""):
            whole = minor_to_whole(v, currency)
            out[a] = whole if whole is not None else {"amount_minor_unit": v, "note": "mata uang tidak diketahui; tidak dikonversi"}
        else:
            out[a] = v
    return out


async def _insights_for_ids(
    ctx: ToolContext, account_id: str, level: str, ids: list[str], plan: FieldPlan, time_args: ins.TimeArgs
) -> dict[str, dict[str, Any]]:
    """Metrik total periode per entitas (tanpa breakdown/harian), per kelompok 50 id."""
    gl = ins.LEVEL_TO_GRAPH[level]
    by_id: dict[str, dict[str, Any]] = {}
    fields = ins.graph_fields_for(plan.metrics)
    for group in chunks(ids):
        page = await ins.fetch_insights_page(
            ctx.client, account_id, level=level, graph_fields=fields, time_args=time_args,
            filtering=[{"field": _ID_AT_EDGE[gl], "operator": "IN", "value": group}], limit=len(group) + 5,
        )
        for r in page.rows:
            by_id[str(r.get(f"{gl}_id"))] = r
    return by_id


async def ads_get_ad_entities(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    account_id = account_id_of(a["ad_account_id"])
    level = _level(a)
    if (a.get("object_state") or "live") == "draft":
        raise UserError("object_state=draft belum didukung di versi ini (v0.1 hanya membaca objek live).")
    windows = [w for w in (a.get("action_attribution_windows") or []) if w != "default"]
    if windows:
        raise UserError(f"action_attribution_windows {windows} belum didukung di versi ini; hanya 'default' (unified attribution).")

    plan = plan_fields(a.get("fields"), level)
    breakdowns = list(a.get("breakdowns") or [])
    increment = a.get("time_increment")
    if increment is not None:
        increment = str(increment)
    sort = a.get("sort")
    if sort is not None and not re.match(r"^[a-z_0-9]+_(ascending|descending)$", str(sort)):
        raise UserError("sort harus '<field>_ascending' atau '<field>_descending', mis. impressions_descending.")
    filters = _check_filtering(a.get("filtering"), level)
    object_ids = numeric_ids(a["object_ids"], "object_ids", 1000) if a.get("object_ids") else None
    cursor = clean_cursor(a.get("cursor"))
    limit = page_limit(a.get("limit"), 50, 1000)
    time_args = ins.parse_time_args(a.get("date_preset"), a.get("time_range"))

    if level == "account" and (filters or sort):
        raise UserError("Level ad_account tidak mendukung filtering dan sort.")
    if level == "account" and object_ids:
        raise UserError("object_ids tidak berlaku untuk level ad_account.")

    wants_reach = any(m in ("reach", "frequency") for m in plan.metrics)
    use_async = ins.check_guardrails(
        level=level, breakdowns=breakdowns, time_args=time_args, time_increment=increment,
        wants_reach=wants_reach, allow_async=ctx.settings.allow_async_reports,
    )

    metric_filter = any(f["field"].split(".")[-1] in ins.PLAIN_METRICS or ins.is_metric(f["field"].split(".")[-1]) for f in filters)
    row_mode = bool(breakdowns) or increment not in (None, "all_days") or bool(sort) or metric_filter
    currency = await account_currency(ctx, account_id)

    result: dict[str, Any] = {
        "ad_account_id": account_id, "level": level, "currency": currency,
        "money_note": "Nilai uang dalam satuan penuh mata uang akun (IDR tanpa desimal); lihat 'currency'.",
    }
    if plan.metrics:
        result["date_range"] = time_args.describe()
        result["attribution"] = "use_unified_attribution_setting=true"

    if row_mode:
        entities, nxt, used_async = await _entities_as_rows(
            ctx, account_id, level, plan, a, time_args, breakdowns, increment, filters, sort, limit, cursor, use_async,
        )
        if used_async:
            result["report"] = "async"
    elif level == "account":
        entities, nxt = await _account_entity(ctx, account_id, plan, time_args, currency), None
    else:
        entities, nxt, omitted = await _entities_listed(ctx, account_id, level, plan, time_args, filters, object_ids, limit, cursor, currency)
        if omitted:
            result["additional_info"] = {"omitted_object_ids": omitted}

    result["ad_entities"] = entities
    result["pagination"] = {"next_cursor": nxt}
    return result


async def _account_entity(
    ctx: ToolContext, account_id: str, plan: FieldPlan, time_args: ins.TimeArgs, currency: str | None
) -> list[dict[str, Any]]:
    res = await ctx.client.get(f"act_{account_id}", {"fields": graph_attr_fields(plan.attrs, "account")}, account_id=account_id)
    raw = res.body if isinstance(res.body, dict) else {}
    entity = read_attrs(raw, plan.attrs, currency)
    entity["id"] = f"act_{account_id}"
    if plan.metrics:
        page = await ins.fetch_insights_page(
            ctx.client, account_id, level="account", graph_fields=ins.graph_fields_for(plan.metrics),
            time_args=time_args, limit=5,
        )
        row = page.rows[0] if page.rows else {}
        for m in plan.metrics:
            entity[m] = ins.metric_value(row, m) if row else None
    return [entity]


async def _entities_listed(
    ctx: ToolContext, account_id: str, level: str, plan: FieldPlan, time_args: ins.TimeArgs,
    filters: list[dict[str, Any]], object_ids: list[str] | None, limit: int, cursor: str | None,
    currency: str | None,
) -> tuple[list[dict[str, Any]], str | None, list[str]]:
    """Mode daftar entitas: atribut dari edge + total metrik periode, satu baris per entitas."""
    fields = graph_attr_fields([*plan.attrs, *(["account_id"] if object_ids else [])], level)
    raws: list[dict[str, Any]] = []
    nxt: str | None = None
    omitted: list[str] = []
    if object_ids:
        by_id: dict[str, dict[str, Any]] = {}
        for group in chunks(object_ids):
            res = await ctx.client.get("", {"ids": ",".join(group), "fields": fields}, account_id=account_id)
            if isinstance(res.body, dict):
                by_id.update({k: v for k, v in res.body.items() if isinstance(v, dict)})
        for oid in object_ids:
            raw = by_id.get(oid)
            if raw is None or str(raw.get("account_id", account_id)) != account_id:
                omitted.append(oid)
            else:
                raws.append(raw)
    else:
        params: dict[str, Any] = {"fields": fields, "limit": limit, "after": cursor}
        if filters:
            params["filtering"] = _edge_filtering(filters, level)
        res = await ctx.client.get(f"act_{account_id}/{EDGES[level]}", params, account_id=account_id)
        raws, nxt = _rows(res), res.next_cursor

    entities = [read_attrs(r, plan.attrs, currency) for r in raws]
    if plan.metrics and entities:
        by_id_m = await _insights_for_ids(ctx, account_id, level, [str(e["id"]) for e in entities], plan, time_args)
        for e in entities:
            row = by_id_m.get(str(e["id"]))
            for m in plan.metrics:
                e[m] = ins.metric_value(row, m) if row else None
    return entities, nxt, omitted


async def _entities_as_rows(
    ctx: ToolContext, account_id: str, level: str, plan: FieldPlan, a: dict[str, Any], time_args: ins.TimeArgs,
    breakdowns: list[str], increment: str | None, filters: list[dict[str, Any]], sort: str | None,
    limit: int, cursor: str | None, use_async: bool,
) -> tuple[list[dict[str, Any]], str | None, bool]:
    """Mode baris: satu baris per (entitas x hari x breakdown), langsung dari insights."""
    metrics = plan.metrics or ["amount_spent"]
    graph_sort = None
    if sort:
        base, direction = sort.rsplit("_", 1)
        graph_sort = f"{ins.PLAIN_METRICS.get(base, (base, ''))[0]}_{direction}"
    object_ids = numeric_ids(a["object_ids"], "object_ids", 1000) if a.get("object_ids") else None
    gl = ins.LEVEL_TO_GRAPH[level]
    graph_filters = [dict(f) for f in filters]
    if object_ids:
        graph_filters.append({"field": _ID_AT_EDGE[gl], "operator": "IN", "value": object_ids})
    # campaign_id/adset_id/campaign_name/adset_name sudah tersedia langsung di insights: tidak perlu panggilan tambahan.
    native = [x for x in plan.attrs if x in _NATIVE_INSIGHT_ATTRS and x not in ins.identity_fields(level)]
    page = await ins.fetch_insights_page(
        ctx.client, account_id, level=level, graph_fields=[*ins.graph_fields_for(metrics), *native], time_args=time_args,
        time_increment=increment, breakdowns=breakdowns, filtering=graph_filters or None, sort=graph_sort,
        limit=limit, cursor=cursor, use_async=use_async,
    )
    rows = [ins.normalize_row(r, metrics, breakdowns, level) for r in page.rows]
    extra = [x for x in plan.attrs if x not in ("id", "name") and x not in _NATIVE_INSIGHT_ATTRS]
    if extra and level != "account":
        currency = await account_currency(ctx, account_id)
        ids = list(dict.fromkeys(str(r["id"]) for r in rows if r.get("id")))
        raws: dict[str, dict[str, Any]] = {}
        for group in chunks(ids):
            res = await ctx.client.get("", {"ids": ",".join(group), "fields": graph_attr_fields(extra, level)}, account_id=account_id)
            if isinstance(res.body, dict):
                raws.update({k: v for k, v in res.body.items() if isinstance(v, dict)})
        for r in rows:
            r.update(read_attrs(raws.get(str(r.get("id")), {}), extra, currency))
    return rows, page.next_cursor, page.used_async


# --------------------------------------------------- ads_insights_performance_trend

_TREND_LEVELS = {"AD": "ad", "ADSET": "adset"}
MAX_TREND_ROWS = 5000
MAX_TREND_GROUPS = 10


async def ads_insights_performance_trend(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    account_id = account_id_of(a["ad_account_id"])
    metric = None
    if a.get("analysis_metric"):
        metric = str(a["analysis_metric"]).lower()
        if metric not in ins.TREND_METRICS:
            raise UserError(f"analysis_metric harus salah satu: {', '.join(m.upper() for m in ins.TREND_METRICS)}.")
    entity_ids = numeric_ids(a["entity_ids"], "entity_ids", 50) if a.get("entity_ids") else None

    level = "account"
    if a.get("analysis_level"):
        raw = str(a["analysis_level"]).upper()
        if raw not in _TREND_LEVELS:
            raise UserError("analysis_level harus AD atau ADSET.")
        level = _TREND_LEVELS[raw]
    elif entity_ids:
        level = await _infer_level(ctx, account_id, entity_ids)

    until = ctx.today() - timedelta(days=1)  # hari ini belum selesai: jangan ikut
    days = max(14, min(ctx.settings.trend_days, 37 * 30))
    since = until - timedelta(days=days - 1)
    time_args = ins.TimeArgs(None, since, until)
    use_async = ins.check_guardrails(
        level=level, breakdowns=[], time_args=time_args, time_increment="1", wants_reach=False,
        allow_async=ctx.settings.allow_async_reports,
    )
    filtering = None
    if entity_ids and level != "account":
        filtering = [{"field": _ID_AT_EDGE[level], "operator": "IN", "value": entity_ids}]

    rows: list[dict[str, Any]] = []
    cursor: str | None = None
    truncated = False
    while True:
        page = await ins.fetch_insights_page(
            ctx.client, account_id, level=level, graph_fields=ins.trend_wanted_fields(), time_args=time_args,
            time_increment="1", filtering=filtering, limit=500, cursor=cursor,
            use_async=use_async and cursor is None,
        )
        rows.extend(page.rows)
        cursor = page.next_cursor
        if not cursor:
            break
        if len(rows) >= MAX_TREND_ROWS:
            truncated = True
            break

    currency = await account_currency(ctx, account_id)
    groups = ins.group_rows(rows, level)
    totals = {
        gid: sum(float(r.get("spend") or 0) for r in g["rows"]) for gid, g in groups.items()
    }
    ordered = sorted(groups, key=lambda gid: totals[gid], reverse=True)
    shown = ordered[:MAX_TREND_GROUPS]
    selected = (metric,) if metric else ins.TREND_METRICS
    out_groups = []
    for gid in shown:
        g = groups[gid]
        weekly = ins.build_weekly(g["rows"])
        out_groups.append(
            {
                "id": gid, "name": g["name"], "total_spend": round(totals[gid], 4), "days_with_data": len(g["rows"]),
                "weekly": weekly, "trend": ins.trend_summary(weekly, selected),
            }
        )
    result: dict[str, Any] = {
        "ad_account_id": account_id, "currency": currency, "level": level,
        "window": {"since": since.isoformat(), "until": until.isoformat(), "days": days},
        "definitions": {m: ins.TREND_DEFINITIONS[m] for m in selected},
        "groups": out_groups,
        "notes": [
            f"Dihitung server dari insights harian {days} hari terakhir (bukan seluruh riwayat). "
            "Minggu = Senin sampai Minggu; perbandingan memakai minggu penuh terakhir vs sebelumnya.",
            ins.REACH_NOTE,
        ],
    }
    if len(ordered) > len(shown):
        result["notes"].append(f"{len(ordered)} entitas ditemukan; hanya {len(shown)} dengan spend terbesar ditampilkan.")
    if truncated:
        result["notes"].append(f"Data dipotong di {MAX_TREND_ROWS} baris.")
    if not rows:
        result["notes"].append("Tidak ada data insights pada rentang ini.")
    return result


async def _infer_level(ctx: ToolContext, account_id: str, ids: list[str]) -> str:
    res = await ctx.client.get("", {"ids": ",".join(ids), "metadata": 1, "fields": "id"}, account_id=account_id)
    types: set[str] = set()
    if isinstance(res.body, dict):
        for v in res.body.values():
            t = (v.get("metadata") or {}).get("type") if isinstance(v, dict) else None
            if t:
                types.add(str(t).lower())
    if len(types) != 1 or next(iter(types)) not in ("campaign", "adset", "ad"):
        raise UserError("entity_ids harus bertipe sama (semua campaign, semua ad set, atau semua ad). Isi analysis_level jika perlu.")
    level = next(iter(types))
    return level


# ------------------------------------------------------------- ads_get_creatives

CREATIVE_DIRECT = frozenset(
    {
        "id", "name", "status", "account_id", "object_type", "body", "title", "link_url", "image_hash",
        "image_url", "video_id", "thumbnail_url", "call_to_action_type", "object_story_id",
        "effective_object_story_id", "effective_instagram_media_id", "source_instagram_media_id",
        "instagram_user_id", "facebook_branded_content", "instagram_branded_content", "product_set_id",
        "object_story_spec", "asset_feed_spec", "url_tags", "degrees_of_freedom_spec", "media_sourcing_spec",
    }
)  # fmt: skip
CREATIVE_ALIASES = {"display_link": "link_destination_display_url"}
CREATIVE_DEFAULT = ["id", "name", "status", "account_id", "body", "title", "call_to_action_type"]


async def ads_get_creatives(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    requested = list(a.get("fields") or CREATIVE_DEFAULT)
    bad = [f for f in requested if f not in CREATIVE_DIRECT and f not in CREATIVE_ALIASES]
    if bad:
        raise UserError(
            f"Field kreatif belum didukung di versi ini: {', '.join(bad)}. "
            f"Didukung: {', '.join(sorted({*CREATIVE_DIRECT, *CREATIVE_ALIASES}))}."
        )
    graph_fields = ",".join(dict.fromkeys(["id", *[CREATIVE_ALIASES.get(f, f) for f in requested]]))
    ids = a.get("creative_ids")
    account_id = account_id_of(a["ad_account_id"]) if a.get("ad_account_id") else None

    if ids:
        cids = numeric_ids(ids[:100], "creative_ids", 100)
        res = await ctx.client.get("", {"ids": ",".join(cids), "fields": graph_fields}, account_id=account_id)
        body = res.body if isinstance(res.body, dict) else {}
        raws = [body[c] for c in cids if isinstance(body.get(c), dict)]
        nxt = None
    else:
        if not account_id:
            raise UserError("Isi ad_account_id, atau creative_ids.")
        res = await ctx.client.get(
            f"act_{account_id}/adcreatives",
            {"fields": graph_fields, "limit": page_limit(a.get("limit"), 25, 100), "after": clean_cursor(a.get("cursor"))},
            account_id=account_id,
        )
        raws, nxt = _rows(res), res.next_cursor

    creatives = []
    for raw in raws:
        out = {k: v for k, v in raw.items() if k not in CREATIVE_ALIASES.values()}
        for official, graph_name in CREATIVE_ALIASES.items():
            if official in requested and graph_name in raw:
                out[official] = raw[graph_name]
        creatives.append(out)
    return {"creatives": creatives, "count": len(creatives), "next_cursor": nxt}


# ------------------------------------------------------------ ads_get_ad_preview

AD_FORMAT_LABELS = {
    "DESKTOP_FEED_STANDARD": "Facebook feed (desktop)", "MOBILE_FEED_STANDARD": "Facebook feed (mobile)",
    "INSTAGRAM_STANDARD": "Instagram feed", "INSTAGRAM_STORY": "Instagram Stories",
    "INSTAGRAM_REELS": "Instagram Reels", "RIGHT_COLUMN_STANDARD": "Facebook right column",
    "FACEBOOK_REELS_MOBILE": "Facebook Reels", "MESSENGER_MOBILE_INBOX_MEDIA": "Messenger inbox",
    "MESSENGER_MOBILE_STORY_MEDIA": "Messenger Stories", "THREADS_STREAM": "Threads",
}  # fmt: skip
DEFAULT_PREVIEW_FORMAT = "MOBILE_FEED_STANDARD"


async def ads_get_ad_preview(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    if a.get("creative_feature"):
        raise UserError("creative_feature belum didukung di versi ini (preview fitur Advantage+).")
    ad_id, creative_id = a.get("ad_id"), a.get("creative_id")
    if bool(ad_id) == bool(creative_id):
        raise UserError("Isi tepat satu: ad_id ATAU creative_id.")
    target = str(ad_id or creative_id)
    if not _DIGITS.match(target):
        raise UserError("ad_id/creative_id harus angka saja.")
    fmt = a.get("ad_format") or DEFAULT_PREVIEW_FORMAT
    if fmt not in AD_FORMAT_LABELS:
        raise UserError(f"ad_format tidak dikenal: {fmt!r}. Pilihan: {', '.join(AD_FORMAT_LABELS)}.")
    res = await ctx.client.get(f"{target}/previews", {"ad_format": fmt})
    html = next((r.get("body") for r in _rows(res) if isinstance(r.get("body"), str)), None)
    if html is None:
        raise UserError("Meta tidak mengembalikan preview untuk objek ini pada format tersebut.")
    previews = [{"ad_format": fmt, "ad_format_label": AD_FORMAT_LABELS[fmt], "preview_html": html}]
    return {"preview_html": html, "ad_format": fmt, "ad_format_label": AD_FORMAT_LABELS[fmt], "previews": previews}


# ---------------------------------------------------------------- ads_get_errors

_ISSUE_FIELDS = "id,name,effective_status,issues_info"


def _issue_entry(raw: dict[str, Any]) -> dict[str, Any] | None:
    issues = [i for i in (raw.get("issues_info") or []) if isinstance(i, dict)]
    if not issues:
        return None
    return {
        "entity_id": str(raw.get("id")), "entity_name": raw.get("name"),
        "effective_status": raw.get("effective_status"),
        "issues": [
            {k: i.get(k) for k in ("level", "error_code", "error_summary", "error_message", "error_type") if k in i}
            for i in issues
        ],
    }


async def ads_get_errors(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    ids = numeric_ids(a["entity_ids"], "entity_ids", 50)
    limit = page_limit(a.get("limit"), 50, 200)
    entries: list[dict[str, Any]] = []
    clean: list[str] = []
    for eid in ids:
        try:
            res = await ctx.client.get(eid, {"fields": _ISSUE_FIELDS})
            e = _issue_entry(res.body) if isinstance(res.body, dict) else None
            (entries.append(e) if e else clean.append(eid))
        except MetaAPIError as exc:
            if exc.info.category not in (Category.NOT_FOUND, Category.INVALID_PARAMS):
                raise
            # Mungkin id ad account (butuh prefix act_): daftar ad dan ad set yang bermasalah.
            found = False
            for edge in ("ads", "adsets"):
                res = await ctx.client.get(
                    f"act_{eid}/{edge}",
                    {
                        "fields": _ISSUE_FIELDS, "limit": limit,
                        "filtering": [{"field": "effective_status", "operator": "IN", "value": ["WITH_ISSUES", "DISAPPROVED"]}],
                    },
                    account_id=eid,
                )
                found = True
                entries.extend(e for r in _rows(res) if (e := _issue_entry(r)))
            if not found:
                raise
    total = sum(len(e["issues"]) for e in entries)
    return {
        "errors": entries[:limit], "entities_with_errors": len(entries), "total_issues": total,
        "entities_without_errors": clean, "truncated": len(entries) > limit,
        "note": "Hanya masalah yang menghambat delivery (issues_info). Penolakan iklan dan akun nonaktif tidak tercakup.",
    }


# ------------------------------------------------- ads_account_get_activity_logs

ACTIVITY_CATEGORIES = frozenset(
    {"account", "ad", "ad_set", "audience", "bid", "budget", "campaign", "date", "status", "targeting", "ad_keywords"}
)
_ACTIVITY_FIELDS = (
    "event_type,translated_event_type,event_time,date_time_in_timezone,actor_id,actor_name,application_name,"
    "object_id,object_name,object_type,extra_data"
)


def _iso_to_ts(value: str, name: str) -> int:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise UserError(f"{name} harus format ISO 8601, mis. 2026-01-01T00:00:00Z.") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp())


async def ads_account_get_activity_logs(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    account_id = account_id_of(a["ad_account_id"])
    limit = page_limit(a.get("limit"), 100, 1000)
    now = ctx.now()
    until = _iso_to_ts(a["end_time"], "end_time") if a.get("end_time") else int(now.timestamp())
    since = _iso_to_ts(a["start_time"], "start_time") if a.get("start_time") else int((now - timedelta(days=90)).timestamp())
    if since > until:
        raise UserError("start_time tidak boleh setelah end_time.")
    params: dict[str, Any] = {"fields": _ACTIVITY_FIELDS, "since": since, "until": until}
    if a.get("object_id"):
        if not _DIGITS.match(str(a["object_id"])):
            raise UserError("object_id harus angka saja.")
        params["oid"] = str(a["object_id"])
    if a.get("event_category"):
        cat = str(a["event_category"]).lower()
        if cat not in ACTIVITY_CATEGORIES:
            raise UserError(f"event_category tidak dikenal. Pilihan: {', '.join(sorted(ACTIVITY_CATEGORIES))}.")
        params["category"] = cat.upper()
    user_id = str(a["user_id"]) if a.get("user_id") else None
    if user_id and not _DIGITS.match(user_id):
        raise UserError("user_id harus angka saja (actor_id dari hasil tool ini).")

    entries: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(25):  # batas pengaman jumlah halaman
        res = await ctx.client.get(
            f"act_{account_id}/activities", {**params, "limit": min(limit, 200), "after": cursor}, account_id=account_id
        )
        for r in _rows(res):
            if user_id and str(r.get("actor_id")) != user_id:
                continue
            entries.append(
                {
                    "event_type": r.get("event_type"), "event_label": r.get("translated_event_type"),
                    "event_time": r.get("event_time"), "datetime_in_account_timezone": r.get("date_time_in_timezone"),
                    "actor_id": r.get("actor_id"), "actor_name": r.get("actor_name"),
                    "application_name": r.get("application_name"), "object_id": r.get("object_id"),
                    "object_name": r.get("object_name"), "object_type": r.get("object_type"),
                    "extra_data": r.get("extra_data"),
                }
            )
        cursor = res.next_cursor
        if not cursor or len(entries) >= limit:
            break
    return {"result": entries[:limit], "count": min(len(entries), limit), "more_available": bool(cursor) or len(entries) > limit}


# ------------------------------------------ ads_get_ad_account_custom_audiences

AUDIENCE_SUBTYPES = ("CUSTOM", "WEBSITE", "LOOKALIKE", "APP", "ENGAGEMENT", "OFFLINE_CONVERSION")
_AUDIENCE_FIELDS = (
    "id,name,subtype,description,approximate_count_lower_bound,approximate_count_upper_bound,"
    "operation_status,delivery_status,time_created,time_updated,retention_days"
)


async def ads_get_ad_account_custom_audiences(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    account_id = account_id_of(a["ad_account_id"])
    params: dict[str, Any] = {
        "fields": _AUDIENCE_FIELDS, "limit": page_limit(a.get("limit"), 25, 100), "after": clean_cursor(a.get("cursor")),
    }
    if a.get("subtype_filter"):
        sub = str(a["subtype_filter"]).upper()
        if sub not in AUDIENCE_SUBTYPES:
            raise UserError(f"subtype_filter harus salah satu: {', '.join(AUDIENCE_SUBTYPES)}.")
        params["filtering"] = [{"field": "subtype", "operator": "IN", "value": [sub]}]
    res = await ctx.client.get(f"act_{account_id}/customaudiences", params, account_id=account_id)
    keep = ("id", "name", "subtype", "description", "retention_days", "operation_status", "delivery_status", "time_created", "time_updated")
    audiences: list[dict[str, Any]] = []
    for r in _rows(res):
        item: dict[str, Any] = {k: r.get(k) for k in keep if k in r}
        item["approximate_size"] = {
            "lower_bound": r.get("approximate_count_lower_bound"),
            "upper_bound": r.get("approximate_count_upper_bound"),
        }
        audiences.append(item)
    return {"custom_audiences": audiences, "count": len(audiences), "next_cursor": res.next_cursor}


# --------------------------------------------------------------- ads_get_datasets

async def ads_get_datasets(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    business_id, account = a.get("business_id"), a.get("ad_account_id")
    if bool(business_id) == bool(account):
        raise UserError("Isi tepat satu: business_id ATAU ad_account_id.")
    params: dict[str, Any] = {
        "fields": "id,name,creation_time,last_fired_time,is_unavailable",
        "limit": page_limit(a.get("limit"), 25, 100), "after": clean_cursor(a.get("cursor")),
    }
    if account:
        acc = account_id_of(account)
        res = await ctx.client.get(f"act_{acc}/adspixels", params, account_id=acc)
    else:
        if not _DIGITS.match(str(business_id)):
            raise UserError("business_id harus angka saja.")
        res = await ctx.client.get(f"{business_id}/owned_pixels", params)
    datasets = [
        {
            "dataset_id": r.get("id"), "name": r.get("name"), "created_time": r.get("creation_time"),
            "last_fired_time": r.get("last_fired_time"), "is_unavailable": r.get("is_unavailable"),
        }
        for r in _rows(res)
    ]
    return {
        "datasets": datasets, "count": len(datasets),
        "page_info": {"after_cursor": res.next_cursor, "has_next_page": res.next_cursor is not None},
        "note": "Hanya dataset bertipe pixel; dataset aplikasi belum didukung.",
    }


# ---------------------------------------------------------- ads_get_dataset_stats

STATS_AGGREGATIONS = ("event", "device_type", "event_source", "url", "host", "event_total_counts")
MAX_STATS_DAYS = 28


def _unix(value: Any, name: str) -> int:
    s = str(value)
    if not re.fullmatch(r"\d{9,11}", s):
        raise UserError(f"{name} harus Unix timestamp detik (mis. 1713600000); ISO 8601 tidak didukung.")
    return int(s)


async def ads_get_dataset_stats(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    dataset_id = str(a["dataset_id"])
    if not _DIGITS.match(dataset_id):
        raise UserError("dataset_id harus angka saja.")
    now = int(ctx.now().timestamp())
    start = _unix(a["start_time"], "start_time") if a.get("start_time") else now - 7 * 86400
    end = _unix(a["end_time"], "end_time") if a.get("end_time") else now
    if start > end:
        raise UserError("start_time tidak boleh setelah end_time.")
    if start < now - MAX_STATS_DAYS * 86400:
        raise UserError("start_time maksimal 28 hari ke belakang.")
    if end - start > MAX_STATS_DAYS * 86400:
        raise UserError("Rentang start_time sampai end_time maksimal 28 hari.")
    aggregation = a.get("aggregation") or "event"
    if aggregation not in STATS_AGGREGATIONS:
        raise UserError(f"aggregation harus salah satu: {', '.join(STATS_AGGREGATIONS)}.")
    granularity = a.get("granularity") or "hour"
    params: dict[str, Any] = {"aggregation": aggregation, "start_time": start, "end_time": end}
    if a.get("event_name"):
        params["event"] = str(a["event_name"])
    if a.get("event_source"):
        params["event_source"] = a["event_source"]
    res = await ctx.client.get(f"{dataset_id}/stats", params)
    buckets = [r for r in _rows(res) if isinstance(r, dict)]
    if granularity == "day":
        buckets = _daily(buckets)
    return {
        "dataset_id": dataset_id, "aggregation": aggregation, "granularity": granularity,
        "range": {"start_time": start, "end_time": end}, "stats": buckets, "next_cursor": res.next_cursor,
    }


def _daily(buckets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Jumlahkan bucket per jam jadi per hari (UTC) menurut start_time bucket."""
    days: dict[str, dict[str, int]] = {}
    for b in buckets:
        st = str(b.get("start_time", ""))[:10]
        agg = days.setdefault(st, {})
        for item in b.get("data") or []:
            if isinstance(item, dict):
                val = str(item.get("value"))
                agg[val] = agg.get(val, 0) + int(item.get("count") or 0)
    return [
        {"start_time": day, "data": [{"value": v, "count": c} for v, c in sorted(vals.items())]}
        for day, vals in sorted(days.items())
    ]


# ------------------------------------------------- ads_get_ig_accounts / pages

async def ads_get_ig_accounts(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    account_id = account_id_of(a["ad_account_id"])
    res = await ctx.client.get(
        f"act_{account_id}/instagram_accounts",
        {"fields": "id,username,profile_pic", "limit": page_limit(a.get("limit"), 25, 100), "after": clean_cursor(a.get("cursor"))},
        account_id=account_id,
    )
    accounts = [{"id": r.get("id"), "username": r.get("username"), "profile_pic_url": r.get("profile_pic")} for r in _rows(res)]
    return {
        "ig_accounts": accounts, "count": len(accounts), "next_cursor": res.next_cursor,
        "note": "page_id (pasangan Page) belum tersedia di versi ini. Kosong bisa berarti izin instagram_basic belum diberikan.",
    }


async def ads_get_ad_account_pages(ctx: ToolContext, a: dict[str, Any]) -> dict[str, Any]:
    account_id = account_id_of(a["ad_account_id"])
    res = await ctx.client.get(
        f"act_{account_id}/promote_pages",
        {"fields": "id,name", "limit": page_limit(a.get("limit"), 50, 100), "after": clean_cursor(a.get("cursor"))},
        account_id=account_id,
    )
    pages = [{"page_id": r.get("id"), "page_name": r.get("name"), "leadgen_tos_accepted": None} for r in _rows(res)]
    return {
        "pages": pages, "count": len(pages), "next_cursor": res.next_cursor,
        "note": "leadgen_tos_accepted belum tersedia di versi ini (null).",
    }


Handler = Callable[[ToolContext, dict[str, Any]], Awaitable[dict[str, Any]]]

HANDLERS: dict[str, Handler] = {
    "ads_get_ad_accounts": ads_get_ad_accounts,
    "ads_get_ad_entities": ads_get_ad_entities,
    "ads_insights_performance_trend": ads_insights_performance_trend,
    "ads_get_creatives": ads_get_creatives,
    "ads_get_ad_preview": ads_get_ad_preview,
    "ads_get_errors": ads_get_errors,
    "ads_account_get_activity_logs": ads_account_get_activity_logs,
    "ads_get_ad_account_custom_audiences": ads_get_ad_account_custom_audiences,
    "ads_get_datasets": ads_get_datasets,
    "ads_get_dataset_stats": ads_get_dataset_stats,
    "ads_get_ig_accounts": ads_get_ig_accounts,
    "ads_get_ad_account_pages": ads_get_ad_account_pages,
}
