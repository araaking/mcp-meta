"""Klien Graph API read-only.

Jaminan yang dipaksa di sini (bukan di tool):
  * Hanya method GET. Satu-satunya pengecualian: POST `act_<id>/insights` untuk
    membuat report run async (job baca, tidak mengubah apa pun di akun iklan).
    Path/method lain ditolak sebelum request keluar.
  * Token hanya lewat header `Authorization: Bearer`, tidak pernah di URL/params,
    tidak pernah di pesan error, log, atau hasil.
  * `paging.next`/`paging.previous` dibuang; pemanggil hanya dapat cursor `after`.
  * Throttle tidak di-retry. Error sementara (kode 1/2) di-retry sesuai setelan.

Pola redaksi error tanpa membawa URL/traceback (`raise ... from None`) berasal dari
gomarble/facebook-ads-mcp-server (MIT, Copyright (c) 2025 Gomarble). Kita tidak pernah
mengikuti URL `paging.next`, jadi validator URL pagination gomarble tidak diperlukan.
Lihat NOTICE.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import httpx

from meta_ads_mcp.config import Settings
from meta_ads_mcp.errors import Category, Classification, MetaAPIError, classify_meta_error
from meta_ads_mcp.security import next_cursor, redact, strip_paging
from meta_ads_mcp.throttle import CircuitBreaker, RateLimiter

# Penghitung panggilan Graph per tool call (diisi middleware usage log).
graph_call_counter: ContextVar[list[int] | None] = ContextVar("graph_call_counter", default=None)

_PATH_RE = re.compile(r"^[A-Za-z0-9_]+(/[A-Za-z0-9_]+)*$")
_ASYNC_POST_RE = re.compile(r"^act_\d+/insights$")


class ReadOnlyViolation(RuntimeError):
    """Percobaan request selain GET (atau POST selain pembuatan report insights)."""


@dataclass(frozen=True)
class GraphResponse:
    body: Any
    next_cursor: str | None


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def _encode(params: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in params.items():
        if v is None:
            continue
        if isinstance(v, bool):
            out[k] = "true" if v else "false"
        elif isinstance(v, list | dict):
            out[k] = json.dumps(v, separators=(",", ":"), ensure_ascii=False)
        else:
            out[k] = str(v)
    return out


class GraphClient:
    """Satu instance per token (per tool call). Tidak ada method post/put/delete publik."""

    def __init__(
        self,
        token: str,
        settings: Settings,
        http: httpx.AsyncClient,
        limiter: RateLimiter,
        breaker: CircuitBreaker,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._token = token
        self._settings = settings
        self._http = http
        self._limiter = limiter
        self._breaker = breaker
        self.sleep = sleep
        self.token_hash = token_hash(token)

    # ------------------------------------------------------------------ publik

    async def get(
        self, path: str, params: dict[str, Any] | None = None, *, account_id: str | None = None
    ) -> GraphResponse:
        return await self._send("GET", path, params or {}, account_id)

    async def create_insights_report(self, account_id: str, params: dict[str, Any]) -> str:
        """Langkah 1 report async (pola mikusnuz). Hanya POST yang diizinkan di klien ini."""
        res = await self._send("POST", f"act_{account_id}/insights", params, account_id)
        run_id = res.body.get("report_run_id") if isinstance(res.body, dict) else None
        if not isinstance(run_id, str | int) or not re.fullmatch(r"\d{1,30}", str(run_id)):
            raise MetaAPIError(Classification(Category.UNKNOWN, "Meta tidak mengembalikan report_run_id yang valid."))
        return str(run_id)

    # ----------------------------------------------------------------- internal

    async def _send(self, method: str, path: str, params: dict[str, Any], account_id: str | None) -> GraphResponse:
        path = path.strip("/")
        if method == "POST":
            if not _ASYNC_POST_RE.match(path):
                raise ReadOnlyViolation(f"POST ke {path!r} ditolak: server ini read-only.")
        elif method != "GET":
            raise ReadOnlyViolation(f"Method {method} ditolak: server ini read-only.")
        if path and not _PATH_RE.match(path):  # path kosong = root (?ids=...)
            raise ValueError("Path Graph tidak valid.")
        if path == "" and method != "GET":
            raise ReadOnlyViolation("Hanya GET yang boleh ke root Graph.")
        if any(k.lower() in {"access_token", "appsecret_proof"} for k in params):
            raise ValueError("Token tidak boleh dikirim lewat parameter.")

        self._breaker.assert_closed(self.token_hash, account_id)
        await self._limiter.wait_if_needed(self.token_hash, account_id, self._settings.max_self_throttle_wait_s)

        url = f"{self._settings.graph_url}/{path}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
            "User-Agent": "meta-ads-mcp-sozo/0.1",
        }
        encoded = _encode(params)
        timeout = self._settings.request_timeout
        attempts = self._settings.transient_retries + 1
        last: MetaAPIError | None = None
        for attempt in range(attempts):
            counter = graph_call_counter.get()
            if counter is not None:
                counter[0] += 1
            try:
                if method == "GET":
                    resp = await self._http.get(url, params=encoded, headers=headers, timeout=timeout)
                else:
                    resp = await self._http.post(url, data=encoded, headers=headers, timeout=timeout)
            except httpx.HTTPError as exc:
                # `from None`: pesan httpx bisa memuat URL; jangan bawa traceback/URL.
                kind = type(exc).__name__
                raise MetaAPIError(
                    Classification(Category.TRANSIENT, f"Gagal menghubungi Meta ({kind}).", retryable=True)
                ) from None

            self._limiter.update_from_headers(resp.headers, self.token_hash, account_id)
            try:
                body = resp.json()
            except ValueError:
                body = None

            if isinstance(body, dict) and isinstance(body.get("error"), dict):
                info = classify_meta_error(body["error"])
                if info.throttled and info.retry_after_s:
                    self._limiter.mark_retry_after(self.token_hash, account_id, info.retry_after_s)
                self._breaker.record(self.token_hash, account_id, info)
                last = MetaAPIError(info)
                if info.retryable and attempt + 1 < attempts:
                    await self.sleep(1.0 * (attempt + 1))
                    continue
                raise last
            if resp.status_code >= 400 or body is None:
                info = Classification(
                    Category.TRANSIENT if resp.status_code >= 500 else Category.UNKNOWN,
                    redact(f"Respons Meta tidak valid (HTTP {resp.status_code})."),
                    retryable=resp.status_code >= 500,
                )
                last = MetaAPIError(info)
                if info.retryable and attempt + 1 < attempts:
                    await self.sleep(1.0 * (attempt + 1))
                    continue
                raise last

            cursor = next_cursor(body) if isinstance(body, dict) else None
            return GraphResponse(strip_paging(body), cursor)
        assert last is not None
        raise last
