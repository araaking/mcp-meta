"""Konfigurasi dari environment variable.

Tidak ada nilai rahasia yang punya default. Mode HTTP gagal start (ConfigError)
kalau OAuth belum lengkap atau allowlist kosong: tidak ada jalur tanpa login.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

GRAPH_VERSION = "v26.0"
GRAPH_BASE = "https://graph.facebook.com"
FACEBOOK_DIALOG_BASE = "https://www.facebook.com"

# Scope default dan alasannya (lihat README):
#   ads_read           semua tool (insights, entitas, kreatif, audiens, log aktivitas)
#   email              identitas untuk allowlist email
#   pages_show_list    ads_get_ad_account_pages (edge promote_pages)
#   instagram_basic    ads_get_ig_accounts (dinyatakan oleh tool official)
# business_management TIDAK ikut default: hanya dibutuhkan ads_get_datasets dengan business_id.
DEFAULT_SCOPES = ("ads_read", "pages_show_list")
REQUIRED_SCOPES = ("ads_read",)


class ConfigError(RuntimeError):
    """Konfigurasi tidak lengkap atau tidak aman."""


def _csv(value: str | None) -> frozenset[str]:
    return frozenset(p.strip().lower() for p in (value or "").split(",") if p.strip())


def _flag(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    mode: str = "stdio"  # "stdio" | "http"
    graph_version: str = GRAPH_VERSION
    # stdio dev
    stdio_token: str | None = field(default=None, repr=False)
    # http / OAuth
    app_id: str | None = None
    app_secret: str | None = field(default=None, repr=False)
    base_url: str | None = None
    jwt_signing_key: str | None = field(default=None, repr=False)
    storage_encryption_key: str | None = field(default=None, repr=False)
    data_dir: Path = Path("./data")
    allowed_emails: frozenset[str] = frozenset()
    allowed_fb_user_ids: frozenset[str] = frozenset()
    scopes: tuple[str, ...] = DEFAULT_SCOPES
    # Facebook Login for Business: izin diatur lewat configuration di dashboard app (config_id), bukan scope.
    fb_login_config_id: str | None = None
    host: str = "127.0.0.1"
    port: int = 8080
    # perilaku
    usage_log_path: Path | None = None
    allow_async_reports: bool = True
    fence_names: bool = False  # True: nama campaign/ad/akun ikut dibungkus <untrusted_data>
    transient_retries: int = 1
    request_timeout: float = 60.0
    trend_days: int = 90
    max_self_throttle_wait_s: float = 10.0

    @property
    def graph_url(self) -> str:
        return f"{GRAPH_BASE}/{self.graph_version}"

    @property
    def usage_log(self) -> Path:
        return self.usage_log_path or (self.data_dir / "usage" / "usage.jsonl")

    @classmethod
    def from_env(cls, mode: str, env: Mapping[str, str] | None = None) -> Settings:
        e = os.environ if env is None else env
        scopes_raw = e.get("META_MCP_SCOPES")
        scopes = tuple(s.strip() for s in scopes_raw.split(",") if s.strip()) if scopes_raw else DEFAULT_SCOPES
        return cls(
            mode=mode,
            graph_version=e.get("META_GRAPH_VERSION", GRAPH_VERSION),
            stdio_token=e.get("META_ACCESS_TOKEN") or None,
            app_id=e.get("META_APP_ID") or None,
            app_secret=e.get("META_APP_SECRET") or None,
            base_url=(e.get("META_MCP_BASE_URL") or "").rstrip("/") or None,
            jwt_signing_key=e.get("META_MCP_JWT_SIGNING_KEY") or None,
            storage_encryption_key=e.get("META_MCP_STORAGE_ENCRYPTION_KEY") or None,
            data_dir=Path(e.get("META_MCP_DATA_DIR", "./data")),
            allowed_emails=_csv(e.get("META_MCP_ALLOWED_EMAILS")),
            allowed_fb_user_ids=_csv(e.get("META_MCP_ALLOWED_FB_USER_IDS")),
            scopes=scopes,
            fb_login_config_id=e.get("META_FB_LOGIN_CONFIG_ID") or None,
            host=e.get("META_MCP_HOST", "127.0.0.1"),
            port=int(e.get("META_MCP_PORT", e.get("PORT", "8080"))),
            usage_log_path=Path(e["META_MCP_USAGE_LOG"]) if e.get("META_MCP_USAGE_LOG") else None,
            allow_async_reports=_flag(e.get("META_MCP_ALLOW_ASYNC_REPORTS"), True),
            fence_names=_flag(e.get("META_MCP_FENCE_NAMES"), False),
            trend_days=int(e.get("META_MCP_TREND_DAYS", "90")),
        )

    def validate(self) -> None:
        """Gagal keras kalau konfigurasi membuka akses tanpa login."""
        if self.mode == "stdio":
            return
        if self.mode != "http":
            raise ConfigError(f"mode tidak dikenal: {self.mode!r}")
        missing = [
            name
            for name, val in (
                ("META_APP_ID", self.app_id),
                ("META_APP_SECRET", self.app_secret),
                ("META_MCP_BASE_URL", self.base_url),
                ("META_MCP_JWT_SIGNING_KEY", self.jwt_signing_key),
            )
            if not val
        ]
        if missing:
            raise ConfigError(
                "Mode HTTP butuh login Facebook. Env belum diisi: " + ", ".join(missing)
            )
        if not self.allowed_emails and not self.allowed_fb_user_ids:
            raise ConfigError(
                "Allowlist kosong. Isi META_MCP_ALLOWED_EMAILS dan/atau META_MCP_ALLOWED_FB_USER_IDS."
            )
        if self.stdio_token:
            raise ConfigError("META_ACCESS_TOKEN tidak boleh dipakai di mode HTTP (hanya dev stdio).")
        if not self.base_url or not self.base_url.startswith(("https://", "http://127.0.0.1", "http://localhost")):
            raise ConfigError("META_MCP_BASE_URL harus https:// (http hanya untuk 127.0.0.1/localhost).")
        for required in REQUIRED_SCOPES:
            if required not in self.scopes:
                raise ConfigError(f"META_MCP_SCOPES wajib memuat {required}.")
