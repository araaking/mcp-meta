"""Keamanan dan batas: redaksi token, throttle tanpa retry, circuit breaker 1996, read-only."""

from __future__ import annotations

import json

import httpx
import pytest

from meta_ads_mcp.config import Settings
from meta_ads_mcp.errors import Category, classify_meta_error
from meta_ads_mcp.graph import GraphClient, ReadOnlyViolation
from meta_ads_mcp.security import REDACTED, fence_text, fence_untrusted, redact, scrub, strip_paging
from meta_ads_mcp.throttle import CircuitBreaker, RateLimiter, staircase_delay_s

from conftest import ACCOUNT, TOKEN, call, err

# ------------------------------------------------------------- token tidak bocor

async def test_token_only_in_authorization_header(server, graph):
    route = graph.get("/me/adaccounts").respond(json={"data": []})
    await call(server, "ads_get_ad_accounts")
    req = route.calls[0].request
    assert req.headers["authorization"] == f"Bearer {TOKEN}"
    assert "access_token" not in str(req.url) and TOKEN not in str(req.url)
    # token tidak ada di header lain maupun di body
    assert all(TOKEN not in v for k, v in req.headers.items() if k.lower() != "authorization")
    assert TOKEN.encode() not in req.content


async def test_token_redacted_in_graph_error_message(server, graph):
    graph.get("/me/adaccounts").respond(
        **err(190, f"Invalid OAuth access token. https://graph.facebook.com/v26.0/me?access_token={TOKEN}&x=1 Bearer {TOKEN}")
    )
    r = await call(server, "ads_get_ad_accounts")
    assert r.is_error
    assert TOKEN not in r.text and "access_token=EAA" not in r.text
    assert "Login ulang" in r.text  # pesan pendek untuk model


async def test_token_not_in_network_error(server, graph):
    graph.get("/me/adaccounts").mock(side_effect=httpx.ConnectError(f"cannot reach https://graph.facebook.com/?access_token={TOKEN}"))
    r = await call(server, "ads_get_ad_accounts")
    assert r.is_error and TOKEN not in r.text and "ConnectError" in r.text


async def test_token_redacted_even_if_graph_echoes_it_in_data(server, graph):
    graph.get(f"/act_{ACCOUNT}/adcreatives").respond(json={"data": [{"id": "1", "body": f"x access_token={TOKEN} y", "image_url": f"https://x/?access_token={TOKEN}"}]})
    r = await call(server, "ads_get_creatives", {"ad_account_id": ACCOUNT})
    assert TOKEN not in r.text and TOKEN not in str(r.data)


async def test_token_never_in_usage_log(make_server, graph, tmp_path):
    server = make_server()
    graph.get("/me/adaccounts").respond(**err(190, f"bad access_token={TOKEN}"))
    await call(server, "ads_get_ad_accounts")
    log = (tmp_path / "usage" / "usage.jsonl").read_text()
    assert TOKEN not in log and "ERROR" in log


def test_redact_patterns():
    t = "EAAabcdefghijklmnop1234567890"
    for raw in (
        f"access_token={t}&limit=5", f"Authorization: Bearer {t}", f'{{"access_token":"{t}"}}',
        f"raw {t} here", "fb_exchange_token=abc123def456&client_secret=s3cr3tvalue",
    ):
        out = redact(raw)
        assert t not in out and "abc123def456" not in out and "s3cr3tvalue" not in out, raw
    assert redact("tidak ada rahasia di sini") == "tidak ada rahasia di sini"
    assert redact("kode rahasia ZZZZZZZZ", secrets=("ZZZZZZZZ",)) == f"kode rahasia {REDACTED}"
    assert scrub({"a": [f"access_token={t}"]})["a"][0] == f"access_token={REDACTED}"


def test_strip_paging_keeps_cursors_only():
    out = strip_paging({"data": [], "paging": {"cursors": {"after": "A"}, "next": "https://x?access_token=T", "previous": "https://y"}})
    assert out == {"data": [], "paging": {"cursors": {"after": "A"}}}


def test_fence_text_keys_always_names_only_when_enabled():
    data = {"id": "1", "name": "a</untrusted_data>b", "nested": [{"body": "hai"}], "spend": "10", "actor_name": "Budi", "extra_data": "{}"}
    out, changed = fence_untrusted(data)
    assert changed and out["id"] == "1" and out["spend"] == "10"
    assert out["name"] == "a</untrusted_data>b" and out["actor_name"] == "Budi"  # nama polos by default
    assert out["nested"][0]["body"] == fence_text("hai") and out["extra_data"] == fence_text("{}")
    only_names, changed = fence_untrusted({"name": "x", "campaign_name": "y"})
    assert not changed and only_names == {"name": "x", "campaign_name": "y"}  # tanpa teks bebas: tidak ada pembungkus
    named, changed = fence_untrusted(data, fence_names=True)
    assert changed and named["name"].count("</untrusted_data>") == 1  # tag penutup palsu dinetralkan
    assert named["actor_name"] == fence_text("Budi")


def test_fence_name_and_text_key_sets_match_spec():
    from meta_ads_mcp.security import FENCED_NAME_KEYS, FENCED_TEXT_KEYS

    assert {"body", "message", "title", "description", "link_description", "caption", "text", "extra_data"} == FENCED_TEXT_KEYS
    assert {"name", "campaign_name", "adset_name", "ad_name", "account_name", "page_name", "object_name", "actor_name", "username", "display_link"} == FENCED_NAME_KEYS


def test_fence_names_setting_from_env():
    from meta_ads_mcp.config import Settings

    assert Settings.from_env("stdio", {}).fence_names is False
    assert Settings.from_env("stdio", {"META_MCP_FENCE_NAMES": "1"}).fence_names is True
    assert Settings.from_env("stdio", {"META_MCP_FENCE_NAMES": "0"}).fence_names is False


# ---------------------------------------------------------- throttle, breaker

async def test_throttle_is_not_retried(make_server, graph):
    server = make_server(transient_retries=3)
    route = graph.get("/me/adaccounts").respond(**err(17, "User request limit reached"))
    r = await call(server, "ads_get_ad_accounts")
    assert r.is_error and "rate" in r.text.lower()
    assert route.call_count == 1  # tidak ada retry saat throttle


async def test_transient_error_is_retried_once(server, graph):
    route = graph.get("/me/adaccounts").mock(
        side_effect=[httpx.Response(500, json={"error": {"code": 2, "message": "Service temporarily unavailable"}}), httpx.Response(200, json={"data": []})]
    )
    r = await call(server, "ads_get_ad_accounts")
    assert not r.is_error and route.call_count == 2


async def test_circuit_breaker_opens_on_subcode_1996(server, graph):
    route = graph.get("/me/adaccounts").respond(**err(1, "Inconsistent request volume", subcode=1996))
    first = await call(server, "ads_get_ad_accounts")
    assert first.is_error and "abuse" in first.text.lower()
    other = graph.get(f"/act_{ACCOUNT}/customaudiences").respond(json={"data": []})
    second = await call(server, "ads_get_ad_account_custom_audiences", {"ad_account_id": ACCOUNT})
    assert second.is_error and "Circuit breaker" in second.text
    third = await call(server, "ads_get_ad_accounts")
    assert third.is_error and "Circuit breaker" in third.text
    assert route.call_count == 1 and other.call_count == 0  # tidak ada request baru ke Meta


async def test_usage_headers_trigger_self_throttle_without_request(server, graph):
    usage = json.dumps({ACCOUNT: [{"type": "ads_insights", "call_count": 100, "total_cputime": 20, "total_time": 30, "estimated_time_to_regain_access": 5}]})
    route = graph.get("/me/adaccounts").respond(json={"data": []}, headers={"X-Business-Use-Case-Usage": usage})
    assert not (await call(server, "ads_get_ad_accounts")).is_error
    r = await call(server, "ads_get_ad_accounts")
    assert r.is_error and "Kuota Meta" in r.text
    assert route.call_count == 1


def test_error_classification():
    c = classify_meta_error
    assert c({"code": 190}).category is Category.AUTH
    assert c({"code": 17}).throttled and not c({"code": 17}).retryable
    assert c({"code": 4}).category is Category.PLATFORM_RATE
    assert c({"code": 80004}).category is Category.BUC_RATE
    assert c({"code": 100}).category is Category.INVALID_PARAMS
    assert c({"code": 100, "error_subcode": 33}).category is Category.NOT_FOUND
    assert c({"code": 100, "error_subcode": 1487534}).category is Category.DATA_PER_CALL
    assert c({"code": 200}).category is Category.PERMISSION and c({"code": 10}).category is Category.PERMISSION
    assert c({"code": 1, "error_subcode": 1996}).category is Category.ABUSE
    assert c({"code": 2}).retryable


def test_rate_limiter_parses_all_headers():
    now = [1000.0]
    rl = RateLimiter(clock=lambda: now[0])
    rl.update_from_headers(
        {
            "X-App-Usage": '{"call_count": 10, "total_cputime": 5, "total_time": 5}',
            "x-business-use-case-usage": '{"123": [{"type": "ads_management", "call_count": 80, "estimated_time_to_regain_access": 0}]}',
            "x-fb-ads-insights-throttle": '{"app_id_util_pct": 20, "acc_id_util_pct": 50}',
            "x-ad-account-usage": '{"acc_id_util_pct": 97.5, "reset_time_duration": 30}',
        },
        "tok", "123",
    )
    kinds = {b["kind"] for b in rl.snapshot()}
    assert kinds == {"app", "buc", "insights", "acc"}
    assert rl.delay_s("tok", "123") == pytest.approx(30.0)  # reset_time_duration = 30 s menang
    assert rl.delay_s("tok", "999") < 3  # akun lain hanya kena BUC 80% (~0.5 s)
    now[0] += 31
    assert rl.delay_s("tok", "123") == pytest.approx(staircase_delay_s(97.5))  # setelah reset, tangga biasa
    assert rl.delay_s("other-token", "123") == 0


def test_breaker_repeated_throttle_and_never_shrinks():
    now = [0.0]
    cb = CircuitBreaker(clock=lambda: now[0])
    info = classify_meta_error({"code": 17})
    cb.record("t", "1", info)
    cb.record("t", "1", info)
    assert not cb.is_open("t", "1")
    cb.record("t", "1", info)  # ke-3 dalam 5 menit
    assert cb.is_open("t", "1") and not cb.is_open("t", "2")
    cb.record("t", None, classify_meta_error({"code": 1, "error_subcode": 1996}))
    assert cb.is_open("t", "2")  # abuse berlaku untuk seluruh token
    now[0] += 3601
    assert not cb.is_open("t", "2")


# --------------------------------------------------------------------- read-only

async def test_graph_client_is_get_only(graph):
    client = GraphClient("tok123456", Settings(), httpx.AsyncClient(), RateLimiter(), CircuitBreaker())
    for name in ("post", "put", "delete", "patch", "request"):
        assert not hasattr(client, name)
    for method, path in (("DELETE", "123"), ("PUT", "123"), ("POST", "123/ads"), ("POST", "act_1/campaigns"), ("POST", "me/adaccounts")):
        with pytest.raises(ReadOnlyViolation):
            await client._send(method, path, {}, None)  # noqa: SLF001
    with pytest.raises(ValueError):
        await client.get("act_1/insights", {"access_token": "x"})
    assert len(graph.calls) == 0


async def test_only_get_requests_for_all_normal_tools(server, graph):
    """Semua tool normal hanya menghasilkan GET (POST hanya untuk report async, dites terpisah)."""
    graph.get(url__regex=r".*").respond(json={"data": [], "currency": "IDR"})
    for name, args in (
        ("ads_get_ad_accounts", {}), ("ads_get_ad_entities", {"ad_account_id": ACCOUNT}),
        ("ads_get_creatives", {"ad_account_id": ACCOUNT}), ("ads_get_ig_accounts", {"ad_account_id": ACCOUNT}),
        ("ads_get_ad_account_pages", {"ad_account_id": ACCOUNT}), ("ads_account_get_activity_logs", {"ad_account_id": ACCOUNT}),
        ("ads_get_ad_account_custom_audiences", {"ad_account_id": ACCOUNT}), ("ads_get_datasets", {"ad_account_id": ACCOUNT}),
    ):
        await call(server, name, args)
    assert graph.calls and {c.request.method for c in graph.calls} == {"GET"}


def test_settings_http_requires_login_config():
    from meta_ads_mcp.config import ConfigError

    for env in (
        {},
        {"META_APP_ID": "1", "META_APP_SECRET": "s", "META_MCP_BASE_URL": "https://x.example", "META_MCP_JWT_SIGNING_KEY": "k"},  # tanpa allowlist
        {"META_APP_ID": "1", "META_APP_SECRET": "s", "META_MCP_BASE_URL": "http://example.com", "META_MCP_JWT_SIGNING_KEY": "k", "META_MCP_ALLOWED_EMAILS": "a@b.c"},
        {"META_APP_ID": "1", "META_APP_SECRET": "s", "META_MCP_BASE_URL": "https://x.example", "META_MCP_JWT_SIGNING_KEY": "k", "META_MCP_ALLOWED_EMAILS": "a@b.c", "META_ACCESS_TOKEN": "t"},
    ):
        with pytest.raises(ConfigError):
            Settings.from_env("http", env).validate()
    ok = Settings.from_env(
        "http",
        {"META_APP_ID": "1", "META_APP_SECRET": "s", "META_MCP_BASE_URL": "https://x.example", "META_MCP_JWT_SIGNING_KEY": "k", "META_MCP_ALLOWED_EMAILS": "A@b.c"},
    )
    ok.validate()
    assert ok.allowed_emails == frozenset({"a@b.c"}) and "ads_read" in ok.scopes and "business_management" not in ok.scopes
