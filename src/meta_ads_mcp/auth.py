"""OAuth untuk custom connector claude.ai: FastMCP OAuthProxy di depan Facebook Login.

Arsitektur mengikuti ~/work/google-ads-mcp (GoogleProvider + storage terenkripsi di
disk), diadaptasi ke Facebook:
  * claude.ai -> DCR + PKCE ke server ini; server ini -> Facebook Login (authorize
    `https://www.facebook.com/<ver>/dialog/oauth`, token `.../oauth/access_token`).
  * Setelah login, token short-lived ditukar ke long-lived (60 hari) lewat
    `fb_exchange_token`. Facebook tidak punya refresh token, jadi "refresh token"
    internal = token long-lived + waktu habisnya; ditukar ulang 7 hari sebelum habis
    (pola byadsco/meta-ads-mcp `src/auth/meta-oauth.ts`, MIT).
  * Allowlist email / FB user id dari env. Allowlist kosong = server tidak mau start.
  * Tidak ada jalur tanpa login: tanpa app id/secret server tidak start, token
    diverifikasi ke Graph (`/me`) dan dicek allowlist di setiap request (cache pendek).
  * Token Meta disimpan terenkripsi (Fernet) di disk lokal, bukan Firestore.

Storage terenkripsi diadaptasi dari ads_mcp/auth_storage.py (Apache-2.0, Copyright
2026 Google LLC). Lihat NOTICE.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode

import httpx
from cryptography.fernet import Fernet
from fastmcp.server.auth import TokenVerificationError, TokenVerifier
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.oauth_proxy import OAuthProxy
from fastmcp.server.auth.oauth_proxy.proxy import derive_jwt_key
from fastmcp.server.auth.oauth_proxy.upstream import OAuthError
from fastmcp.utilities.token_cache import TokenCache
from key_value.aio.stores.filetree import FileTreeStore, FileTreeV1KeySanitizationStrategy
from key_value.aio.wrappers.encryption.fernet import FernetEncryptionWrapper
from mcp.server.auth.provider import AuthorizationCode, TokenError
from mcp.shared.auth import OAuthClientInformationFull

from meta_ads_mcp.config import FACEBOOK_DIALOG_BASE, GRAPH_BASE, REQUIRED_SCOPES, ConfigError, Settings
from meta_ads_mcp.security import redact

log = logging.getLogger("meta_ads_mcp.auth")

REFRESH_BEFORE_S = 7 * 24 * 3600  # tukar ulang token long-lived 7 hari sebelum habis
LONG_LIVED_FALLBACK_S = 60 * 24 * 3600
VERIFY_CACHE_TTL_S = 300


def pack_refresh(token: str, expires_at: float) -> str:
    return f"{token}|{int(expires_at)}"


def unpack_refresh(value: str) -> tuple[str, float]:
    token, _, exp = value.rpartition("|")
    try:
        return token, float(exp)
    except ValueError:
        return value, 0.0


def _fb_error(body: Any) -> str | None:
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        return redact(str(body["error"].get("message") or "error"))[:200]
    return None


class FacebookUpstreamClient:
    """Pengganti klien OAuth2 hulu untuk OAuthProxy (duck-typed: fetch_token, refresh_token, aclose)."""

    def __init__(self, client_id: str, client_secret: str, graph_url: str, timeout: float = 30.0) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self._graph_url = graph_url
        self._http = httpx.AsyncClient(timeout=timeout)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _post(self, url: str, data: dict[str, str]) -> dict[str, Any]:
        try:
            resp = await self._http.post(url, data=data, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise OAuthError(error="temporarily_unavailable", description=f"Facebook tidak terjangkau ({type(exc).__name__})") from None
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code >= 400 or not isinstance(body, dict) or "access_token" not in body:
            raise OAuthError(error="invalid_grant", description=_fb_error(body) or f"Facebook menolak (HTTP {resp.status_code})")
        return body

    async def exchange_long_lived(self, short_token: str) -> dict[str, Any]:
        body = await self._post(
            f"{self._graph_url}/oauth/access_token",
            {
                "grant_type": "fb_exchange_token",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "fb_exchange_token": short_token,
            },
        )
        expires_in = int(body.get("expires_in") or LONG_LIVED_FALLBACK_S)
        token = str(body["access_token"])
        return {
            "access_token": token,
            "token_type": "bearer",
            "expires_in": expires_in,
            "refresh_token": pack_refresh(token, time.time() + expires_in),
            "refresh_expires_in": expires_in,
        }

    async def fetch_token(self, url: str, *, grant_type: str = "authorization_code", **params: Any) -> dict[str, Any]:
        data = {"client_id": self.client_id, "client_secret": self.client_secret}
        for key in ("code", "redirect_uri"):
            if params.get(key):
                data[key] = str(params[key])
        short = await self._post(url, data)
        return await self.exchange_long_lived(str(short["access_token"]))

    async def refresh_token(self, url: str, *, refresh_token: str | None = None, **params: Any) -> dict[str, Any]:
        if not refresh_token:
            raise OAuthError(error="invalid_grant", description="Tidak ada token untuk diperbarui")
        token, expires_at = unpack_refresh(refresh_token)
        remaining = expires_at - time.time()
        if remaining > REFRESH_BEFORE_S:  # masih jauh dari habis: tidak perlu menyentuh Facebook
            return {
                "access_token": token, "token_type": "bearer", "expires_in": int(remaining),
                "refresh_token": refresh_token, "refresh_expires_in": int(remaining),
            }
        if remaining <= 0:
            raise OAuthError(error="invalid_grant", description="Token Meta sudah habis; login ulang diperlukan")
        return await self.exchange_long_lived(token)


class MetaTokenVerifier(TokenVerifier):
    """Verifikasi token Meta ke Graph (`/me`, `/me/permissions`) + allowlist."""

    def __init__(self, settings: Settings, cache_ttl_seconds: int = VERIFY_CACHE_TTL_S) -> None:
        super().__init__(required_scopes=list(REQUIRED_SCOPES))
        self._settings = settings
        self._cache = TokenCache(ttl_seconds=cache_ttl_seconds, max_size=1000)

    def is_allowed(self, user_id: str | None, email: str | None) -> bool:
        s = self._settings
        if user_id and user_id.lower() in s.allowed_fb_user_ids:
            return True
        return bool(email and email.lower() in s.allowed_emails)

    async def verify_token(self, token: str) -> AccessToken | None:
        hit, cached = self._cache.get(token)
        if hit:
            return cached
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        base = self._settings.graph_url
        try:
            async with httpx.AsyncClient(timeout=15.0) as http:
                me = await http.get(f"{base}/me", params={"fields": "id,name,email"}, headers=headers)
                if me.status_code >= 500 or me.status_code == 429:
                    raise TokenVerificationError(f"Verifikasi token Meta tidak tersedia (HTTP {me.status_code})")
                if me.status_code != 200:
                    return None
                perms = await http.get(f"{base}/me/permissions", headers=headers)
                if perms.status_code >= 500 or perms.status_code == 429:
                    raise TokenVerificationError(f"Verifikasi izin Meta tidak tersedia (HTTP {perms.status_code})")
                if perms.status_code != 200:
                    return None
        except httpx.HTTPError as exc:
            raise TokenVerificationError(f"Verifikasi token Meta gagal ({type(exc).__name__})") from None

        try:
            user = me.json()
            user_id = str(user["id"])
            granted = [
                str(p["permission"]) for p in perms.json().get("data", []) if isinstance(p, dict) and p.get("status") == "granted"
            ]
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
        if not set(REQUIRED_SCOPES) <= set(granted):
            log.warning("login ditolak: scope wajib belum diberikan")
            return None
        email = user.get("email")
        if not self.is_allowed(user_id, email):
            log.warning("login ditolak: user %s tidak ada di allowlist", user_id)
            return None
        result = AccessToken(
            token=token,
            client_id=self._settings.app_id or "",
            scopes=granted,
            expires_at=None,
            claims={"sub": user_id, "name": user.get("name"), "email": email},
        )
        self._cache.set(token, result)
        return result


def build_client_storage(settings: Settings) -> FernetEncryptionWrapper:
    """Penyimpanan OAuth terenkripsi di disk lokal (filetree + Fernet), dir 0700."""
    path = settings.data_dir / "oauth-store"
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(settings.data_dir, 0o700)
    os.chmod(path, 0o700)
    store = FileTreeStore(data_directory=path, key_sanitization_strategy=FileTreeV1KeySanitizationStrategy(path))
    material = settings.storage_encryption_key or settings.jwt_signing_key
    if not material:
        raise ConfigError("Butuh META_MCP_STORAGE_ENCRYPTION_KEY atau META_MCP_JWT_SIGNING_KEY untuk enkripsi storage.")
    try:
        fernet = Fernet(material.encode())
    except (ValueError, TypeError):
        fernet = Fernet(derive_jwt_key(high_entropy_material=material, salt="fastmcp-storage-encryption-key"))
    return FernetEncryptionWrapper(key_value=store, fernet=fernet, raise_on_decryption_error=False)


class MetaProvider(OAuthProxy):
    """OAuthProxy untuk Facebook Login. Hanya user di allowlist yang bisa mendapat token."""

    def __init__(self, settings: Settings, client_storage: Any | None = None) -> None:
        settings.validate()
        assert settings.app_id and settings.app_secret and settings.base_url and settings.jwt_signing_key
        self._settings = settings
        self._verifier = MetaTokenVerifier(settings)
        ver = settings.graph_version
        super().__init__(
            upstream_authorization_endpoint=f"{FACEBOOK_DIALOG_BASE}/{ver}/dialog/oauth",
            upstream_token_endpoint=f"{GRAPH_BASE}/{ver}/oauth/access_token",
            upstream_client_id=settings.app_id,
            upstream_client_secret=settings.app_secret,
            token_verifier=self._verifier,
            base_url=settings.base_url,
            redirect_path="/auth/callback",
            valid_scopes=list(settings.scopes),
            forward_pkce=False,  # Facebook Login tidak memakai PKCE; PKCE klien -> server tetap berlaku
            token_endpoint_auth_method="client_secret_post",
            # Izin dikunci server, bukan dari permintaan klien. Facebook Login for Business memakai
            # config_id (izin diatur di configuration app); tanpa config_id pakai scope dipisah koma.
            extra_authorize_params=(
                {"config_id": settings.fb_login_config_id}
                if settings.fb_login_config_id
                else {"scope": ",".join(settings.scopes)}
            ),
            client_storage=client_storage if client_storage is not None else build_client_storage(settings),
            jwt_signing_key=settings.jwt_signing_key,
            require_authorization_consent=True,
            token_expiry_threshold_seconds=REFRESH_BEFORE_S,
        )

    def _build_upstream_authorize_url(self, txn_id: str, transaction: dict[str, Any]) -> str:
        """Dengan config_id, buang `scope` sama sekali: izin hanya dari configuration app, klien tak bisa menambah."""
        url = super()._build_upstream_authorize_url(txn_id, transaction)
        if not self._settings.fb_login_config_id:
            return url
        base, _, query = url.partition("?")
        params = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k != "scope"]
        return f"{base}?{urlencode(params)}"

    def _create_upstream_oauth_client(self) -> Any:
        return FacebookUpstreamClient(
            client_id=self._settings.app_id or "",
            client_secret=self._settings.app_secret or "",
            graph_url=self._settings.graph_url,
        )

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode) -> Any:
        """Tolak user di luar allowlist SEBELUM token FastMCP diterbitkan."""
        code_model = await self._code_store.get(key=authorization_code.code)
        if code_model is not None:
            access = code_model.idp_tokens.get("access_token")
            verified = await self._verifier.verify_token(str(access)) if access else None
            if verified is None:
                await self._code_store.delete(key=authorization_code.code)
                raise TokenError("invalid_grant", "Akun ini tidak diizinkan memakai connector.")
        return await super().exchange_authorization_code(client, authorization_code)

    async def _extract_upstream_claims(self, idp_tokens: dict[str, Any]) -> dict[str, Any] | None:
        access = idp_tokens.get("access_token")
        verified = await self._verifier.verify_token(str(access)) if access else None
        if verified is None or not verified.claims:
            return None
        return {k: verified.claims.get(k) for k in ("sub", "name", "email")}
