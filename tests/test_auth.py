"""OAuth: tidak ada akses tanpa login, allowlist, long-lived token, storage terenkripsi."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastmcp.server.auth import TokenVerificationError
from fastmcp.server.auth.oauth_proxy.models import ClientCode
from mcp.server.auth.provider import AuthorizationCode, TokenError
from mcp.shared.auth import OAuthClientInformationFull

from meta_ads_mcp.auth import (
    REFRESH_BEFORE_S,
    FacebookUpstreamClient,
    MetaProvider,
    MetaTokenVerifier,
    pack_refresh,
    unpack_refresh,
)
from meta_ads_mcp.config import ConfigError, Settings
from meta_ads_mcp.server import build_server

BASE = "http://127.0.0.1:8765"
LONG_TOKEN = "EAALONGLIVEDTOKENabcdefghijklmnop123456"
SHORT_TOKEN = "EAASHORTLIVEDTOKENabcdefghijklmnop12345"


def http_settings(tmp_path: Path, **kw: Any) -> Settings:
    base = dict(
        mode="http", app_id="1234567890", app_secret="dummy-app-secret-for-tests", base_url=BASE,
        jwt_signing_key="dummy-jwt-signing-key-for-tests-only", data_dir=tmp_path,
        allowed_emails=frozenset({"alfian@example.com"}), allowed_fb_user_ids=frozenset(),
    )
    base.update(kw)
    return Settings(**base)  # type: ignore[arg-type]


def make_provider(tmp_path: Path, **kw: Any) -> MetaProvider:
    provider = MetaProvider(http_settings(tmp_path, **kw))
    provider.set_mcp_path("/mcp")  # inisialisasi JWT issuer seperti saat server melayani rute
    return provider


def mock_me(router: respx.MockRouter, *, user_id: str = "42", email: str | None = "alfian@example.com", granted: tuple[str, ...] = ("ads_read", "email", "public_profile")) -> tuple[respx.Route, respx.Route]:
    me = router.get("/me").respond(json={"id": user_id, "name": "Alfian", **({"email": email} if email else {})})
    perms = router.get("/me/permissions").respond(json={"data": [{"permission": p, "status": "granted"} for p in granted] + [{"permission": "pages_show_list", "status": "declined"}]})
    return me, perms


# ------------------------------------------------------------ tidak ada akses tanpa login

@pytest.fixture
def app(tmp_path: Path):
    server = build_server(http_settings(tmp_path))
    return server.http_app()


@pytest.fixture
async def asgi(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as c:
        yield c


async def test_mcp_endpoint_rejects_without_login(asgi):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    r = await asgi.post("/mcp", json=body, headers=headers)
    assert r.status_code == 401
    assert "tools" not in r.text
    r2 = await asgi.post("/mcp", json=body, headers={**headers, "Authorization": "Bearer garbage.token.value"})
    assert r2.status_code == 401


async def test_discovery_points_to_this_server_and_requires_pkce(asgi):
    r = await asgi.get("/.well-known/oauth-authorization-server")
    assert r.status_code == 200
    meta = r.json()
    assert meta["authorization_endpoint"].startswith(BASE) and meta["token_endpoint"].startswith(BASE)
    assert meta["registration_endpoint"].startswith(BASE)
    assert "S256" in meta["code_challenge_methods_supported"]
    assert "facebook" not in meta["authorization_endpoint"]


async def test_authorize_without_registered_client_never_issues_code(asgi):
    r = await asgi.get(
        "/authorize",
        params={"client_id": "tidak-terdaftar", "response_type": "code", "redirect_uri": "https://claude.ai/api/mcp/auth_callback", "code_challenge": "x" * 43, "code_challenge_method": "S256", "state": "s"},
        follow_redirects=False,
    )
    assert r.status_code in (400, 401, 403, 404), r.status_code
    assert "code=" not in r.headers.get("location", "")


async def test_authorize_registered_client_shows_consent_not_auto_approve(asgi):
    reg = await asgi.post(
        "/register",
        json={"client_name": "claude test", "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"], "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"], "token_endpoint_auth_method": "none"},
    )
    assert reg.status_code in (200, 201), reg.text
    client_id = reg.json()["client_id"]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(b"verifier" * 8).digest()).decode().rstrip("=")
    r = await asgi.get(
        "/authorize",
        params={"client_id": client_id, "response_type": "code", "redirect_uri": "https://claude.ai/api/mcp/auth_callback", "code_challenge": challenge, "code_challenge_method": "S256", "state": "s1"},
        follow_redirects=False,
    )
    loc = r.headers.get("location", "")
    # Tidak langsung menerbitkan kode atau melompat ke Facebook tanpa persetujuan: halaman consent (200) atau redirect internal ke /consent.
    assert "code=" not in loc
    assert r.status_code == 200 or "/consent" in loc, (r.status_code, loc)
    if r.status_code == 200:
        assert "facebook.com/v26.0/dialog/oauth" not in r.text or "form" in r.text.lower()


def test_http_mode_refuses_to_start_without_login_config(tmp_path):
    with pytest.raises(ConfigError):
        build_server(Settings(mode="http", data_dir=tmp_path))
    with pytest.raises(ConfigError):  # allowlist kosong
        build_server(http_settings(tmp_path, allowed_emails=frozenset()))
    with pytest.raises(ConfigError):  # secret app kosong
        build_server(http_settings(tmp_path, app_secret=None))


def test_authorize_url_uses_facebook_v26_comma_scopes_and_locked_scope(tmp_path):
    provider = MetaProvider(http_settings(tmp_path))
    assert provider._upstream_authorization_endpoint == "https://www.facebook.com/v26.0/dialog/oauth"  # noqa: SLF001
    assert provider._upstream_token_endpoint == "https://graph.facebook.com/v26.0/oauth/access_token"  # noqa: SLF001
    url = provider._build_upstream_authorize_url("txn1", {"scopes": ["business_management", "ads_management"]})  # noqa: SLF001
    assert "scope=ads_read%2Cpages_show_list" in url  # dikunci server; klien tak bisa menambah
    assert "ads_management" not in url and "business_management" not in url
    assert "code_challenge" not in url  # Facebook Login tanpa PKCE


# ---------------------------------------------------------------- verifier + allowlist

async def test_verifier_allows_allowlisted_email_and_caches(tmp_path, graph):
    me, perms = mock_me(graph)
    v = MetaTokenVerifier(http_settings(tmp_path))
    tok = await v.verify_token(LONG_TOKEN)
    assert tok is not None and tok.token == LONG_TOKEN
    assert tok.claims == {"sub": "42", "name": "Alfian", "email": "alfian@example.com"}
    assert "ads_read" in tok.scopes and "pages_show_list" not in tok.scopes  # declined tidak dihitung
    assert me.calls[0].request.headers["authorization"] == f"Bearer {LONG_TOKEN}"
    assert LONG_TOKEN not in str(me.calls[0].request.url)
    await v.verify_token(LONG_TOKEN)
    assert me.call_count == 1  # cache pendek


async def test_verifier_allows_by_facebook_user_id(tmp_path, graph):
    mock_me(graph, user_id="777", email=None)
    v = MetaTokenVerifier(http_settings(tmp_path, allowed_emails=frozenset(), allowed_fb_user_ids=frozenset({"777"})))
    assert await v.verify_token("tok-a-12345678") is not None


async def test_verifier_denies_user_not_on_allowlist(tmp_path, graph):
    mock_me(graph, user_id="99", email="orang.lain@example.com")
    v = MetaTokenVerifier(http_settings(tmp_path))
    assert await v.verify_token("tok-b-12345678") is None


async def test_verifier_denies_missing_ads_read_and_invalid_token(tmp_path, graph):
    mock_me(graph, granted=("email", "public_profile"))
    v = MetaTokenVerifier(http_settings(tmp_path))
    assert await v.verify_token("tok-c-12345678") is None
    graph.get("/me").respond(status_code=400, json={"error": {"code": 190, "message": "Invalid OAuth access token."}})
    assert await MetaTokenVerifier(http_settings(tmp_path)).verify_token("tok-d-12345678") is None


async def test_verifier_raises_when_meta_is_down_instead_of_denying_silently(tmp_path, graph):
    graph.get("/me").respond(status_code=503, json={})
    with pytest.raises(TokenVerificationError):
        await MetaTokenVerifier(http_settings(tmp_path)).verify_token("tok-e-12345678")


# ------------------------------------------------------ long-lived + refresh sebelum habis

async def test_exchange_long_lived_request_and_refresh_pack(tmp_path, graph):
    route = graph.post("/oauth/access_token").respond(json={"access_token": LONG_TOKEN, "token_type": "bearer", "expires_in": 5183944})
    client = FacebookUpstreamClient("1234567890", "dummy-app-secret-for-tests", "https://graph.facebook.com/v26.0")
    out = await client.exchange_long_lived(SHORT_TOKEN)
    body = route.calls[0].request.content.decode()
    assert "grant_type=fb_exchange_token" in body and f"fb_exchange_token={SHORT_TOKEN}" in body
    assert out["access_token"] == LONG_TOKEN and out["expires_in"] == 5183944
    token, exp = unpack_refresh(out["refresh_token"])
    assert token == LONG_TOKEN and abs(exp - (time.time() + 5183944)) < 5
    await client.aclose()


async def test_refresh_only_touches_facebook_within_7_days_of_expiry(graph):
    route = graph.post("/oauth/access_token").respond(json={"access_token": "NEWLONG" + LONG_TOKEN, "expires_in": 5184000})
    client = FacebookUpstreamClient("1234567890", "dummy-app-secret-for-tests", "https://graph.facebook.com/v26.0")
    far = pack_refresh(LONG_TOKEN, time.time() + 30 * 86400)
    same = await client.refresh_token("url", refresh_token=far)
    assert same["access_token"] == LONG_TOKEN and route.call_count == 0  # masih lama: tidak menghubungi Meta
    near = pack_refresh(LONG_TOKEN, time.time() + REFRESH_BEFORE_S - 3600)
    new = await client.refresh_token("url", refresh_token=near)
    assert new["access_token"].startswith("NEWLONG") and route.call_count == 1
    from meta_ads_mcp.auth import OAuthError

    with pytest.raises(OAuthError):
        await client.refresh_token("url", refresh_token=pack_refresh(LONG_TOKEN, time.time() - 10))
    await client.aclose()


# --------------------------------------------------- penerbitan token end-to-end (mock)

async def _seed_code(provider: MetaProvider, client_id: str) -> AuthorizationCode:
    await provider._code_store.put(  # noqa: SLF001
        key="client-code-1",
        value=ClientCode(
            code="client-code-1", client_id=client_id, redirect_uri="https://claude.ai/api/mcp/auth_callback", code_challenge="c" * 43,
            code_challenge_method="S256", scopes=["ads_read"],
            idp_tokens={"access_token": LONG_TOKEN, "token_type": "bearer", "expires_in": 5184000, "refresh_token": pack_refresh(LONG_TOKEN, time.time() + 5184000)},
            expires_at=time.time() + 300, created_at=time.time(),
        ),
        ttl=300,
    )
    return AuthorizationCode(
        code="client-code-1", scopes=["ads_read"], expires_at=time.time() + 300, client_id=client_id, code_challenge="c" * 43,
        redirect_uri="https://claude.ai/api/mcp/auth_callback", redirect_uri_provided_explicitly=True,  # type: ignore[arg-type]
    )


def _client(client_id: str = "claude-client") -> OAuthClientInformationFull:
    return OAuthClientInformationFull(client_id=client_id, redirect_uris=["https://claude.ai/api/mcp/auth_callback"])  # type: ignore[list-item]


async def test_token_issued_for_allowlisted_user_and_stored_encrypted(tmp_path, graph):
    mock_me(graph)
    provider = make_provider(tmp_path)
    code = await _seed_code(provider, "claude-client")
    token = await provider.exchange_authorization_code(_client(), code)
    assert token.access_token and token.refresh_token
    assert LONG_TOKEN not in token.access_token  # klien hanya menerima JWT FastMCP, bukan token Meta
    assert token.expires_in and token.expires_in > 50 * 86400  # mengikuti masa berlaku long-lived
    loaded = await provider.load_access_token(token.access_token)
    assert loaded is not None and loaded.token == LONG_TOKEN  # server menukar ke token Meta untuk memanggil Graph
    assert loaded.claims and loaded.claims["email"] == "alfian@example.com"
    # token Meta tidak ada dalam bentuk plaintext di disk
    blobs = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    assert blobs and LONG_TOKEN.encode() not in blobs and b"dummy-app-secret" not in blobs


async def test_token_not_issued_for_user_outside_allowlist(tmp_path, graph):
    mock_me(graph, user_id="99", email="orang.lain@example.com")
    provider = make_provider(tmp_path)
    code = await _seed_code(provider, "claude-client")
    with pytest.raises(TokenError):
        await provider.exchange_authorization_code(_client(), code)
    assert await provider._code_store.get(key="client-code-1") is None  # kode hangus, tidak bisa dicoba ulang  # noqa: SLF001


async def test_removed_from_allowlist_loses_access_on_next_request(tmp_path, graph):
    mock_me(graph)
    provider = make_provider(tmp_path)
    token = await provider.exchange_authorization_code(_client(), await _seed_code(provider, "claude-client"))
    provider._verifier._cache = type(provider._verifier._cache)(ttl_seconds=0)  # noqa: SLF001 - matikan cache
    provider._verifier._settings = http_settings(tmp_path, allowed_emails=frozenset({"lain@example.com"}))  # noqa: SLF001
    assert await provider.load_access_token(token.access_token) is None


def test_authorize_url_uses_config_id_for_login_for_business(tmp_path):
    provider = MetaProvider(http_settings(tmp_path, fb_login_config_id="1234567890"))
    url = provider._build_upstream_authorize_url("txn2", {"scopes": ["ads_management"]})  # noqa: SLF001
    assert "config_id=1234567890" in url
    assert "scope=" not in url and "ads_management" not in url  # izin hanya dari configuration


def test_scopes_have_documented_reason():
    s = Settings()
    assert "ads_read" in s.scopes and "business_management" not in s.scopes
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
    for scope in s.scopes:
        assert scope in readme, f"scope {scope} belum dijelaskan di README"
    assert "business_management" in readme
    assert json.dumps(sorted(s.scopes))
