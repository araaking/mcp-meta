"""Rate limiter berbasis header usage Meta + circuit breaker.

Port ke Python dari byadsco/meta-ads-mcp `src/meta/rate-limiter.ts` dan
`src/meta/circuit-breaker.ts` (MIT, Copyright (c) 2025 ByAds - Santiago Bastidas).
Parser header juga mengacu ke mikusnuz/meta-ads-mcp (MIT, Copyright (c) 2025
mikusnuz), diperluas ke jalur error. Lihat NOTICE.

Aturan utama:
  * Header yang dibaca: X-Business-Use-Case-Usage, x-ad-account-usage,
    x-fb-ads-insights-throttle, X-App-Usage (+ reach throttle).
  * Saat throttle: TIDAK ada retry. Request ditolak lokal dengan pesan jelas.
  * Subcode 1996 (abuse) membuka circuit 60 menit untuk seluruh token.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from meta_ads_mcp.errors import Category, Classification, ThrottledError

Clock = Callable[[], float]

_ID_RE = re.compile(r"^(act_)?\d{1,30}$")
_TYPE_RE = re.compile(r"^[a-z_]{1,40}$")

REPEATED_WINDOW_S = 5 * 60
REPEATED_THRESHOLD = 3
REPEATED_COOLDOWN_S = 15 * 60


def _num(v: Any) -> float:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else 0.0


def _parse(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def staircase_delay_s(usage_pct: float) -> float:
    """Jeda mandiri sebelum request berikutnya: 0 di bawah 75%, 0,1-2 s sampai 95%, 5-60 s di atasnya."""
    if usage_pct < 75:
        return 0.0
    if usage_pct < 95:
        return 0.1 + (usage_pct - 75) / 20 * 1.9
    return 5.0 + min(1.0, (usage_pct - 95) / 5) * 55.0


@dataclass
class _Bucket:
    usage_pct: float
    regain_at: float  # waktu clock saat akses pulih (0 = tidak ada)
    kind: str


class RateLimiter:
    def __init__(self, clock: Clock = time.monotonic) -> None:
        self._clock = clock
        self._buckets: dict[tuple[str, ...], _Bucket] = {}

    def update_from_headers(self, headers: Mapping[str, str], token_hash: str, account_id: str | None) -> None:
        h = {k.lower(): v for k, v in headers.items()}
        now = self._clock()

        app = _parse(h.get("x-app-usage"))
        if isinstance(app, dict):
            usage = max(_num(app.get("call_count")), _num(app.get("total_cputime")), _num(app.get("total_time")))
            self._buckets[(token_hash, "app")] = _Bucket(usage, 0.0, "app")

        buc = _parse(h.get("x-business-use-case-usage"))
        if isinstance(buc, dict):
            for biz, entries in buc.items():
                if not _ID_RE.match(str(biz)) or not isinstance(entries, list):
                    continue
                for e in entries:
                    if not isinstance(e, dict):
                        continue
                    typ: str = e["type"] if isinstance(e.get("type"), str) and _TYPE_RE.match(e["type"]) else "unknown"
                    usage = max(_num(e.get("call_count")), _num(e.get("total_cputime")), _num(e.get("total_time")))
                    regain = _num(e.get("estimated_time_to_regain_access")) * 60  # menit -> detik
                    self._buckets[(token_hash, "buc", str(biz), typ)] = _Bucket(
                        usage, now + regain if regain else 0.0, "buc"
                    )

        ins = _parse(h.get("x-fb-ads-insights-throttle"))
        if isinstance(ins, dict):
            self._buckets[(token_hash, "insights", "app")] = _Bucket(_num(ins.get("app_id_util_pct")), 0.0, "insights")
            if account_id:
                self._buckets[(token_hash, "insights", "acc", account_id)] = _Bucket(
                    _num(ins.get("acc_id_util_pct")), 0.0, "insights"
                )

        acc = _parse(h.get("x-ad-account-usage"))
        if isinstance(acc, dict) and account_id:
            regain = _num(acc.get("reset_time_duration"))
            self._buckets[(token_hash, "acc", account_id)] = _Bucket(
                _num(acc.get("acc_id_util_pct")), now + regain if regain else 0.0, "acc"
            )

        reach = _parse(h.get("x-fb-ads-insights-reach-throttle"))
        if isinstance(reach, dict) and account_id:
            regain = _num(reach.get("reset_time_duration"))
            self._buckets[(token_hash, "reach", account_id)] = _Bucket(
                _num(reach.get("call_count")), now + regain if regain else 0.0, "reach"
            )

    def mark_retry_after(self, token_hash: str, account_id: str | None, seconds: float) -> None:
        self._buckets[(token_hash, "retry", account_id or "_")] = _Bucket(0.0, self._clock() + seconds, "retry")

    def delay_s(self, token_hash: str, account_id: str | None) -> float:
        """Jeda yang disarankan untuk request ke (token, akun) ini."""
        now = self._clock()
        worst = 0.0
        for key, b in self._buckets.items():
            if key[0] != token_hash or not self._applies(key, account_id):
                continue
            explicit = b.regain_at - now
            if explicit > 0:
                worst = max(worst, explicit)
            else:
                worst = max(worst, staircase_delay_s(b.usage_pct))
        return worst

    @staticmethod
    def _applies(key: tuple[str, ...], account_id: str | None) -> bool:
        kind = key[1]
        if kind in ("app", "buc"):
            return True
        if kind == "insights" and key[2] == "app":
            return True
        if kind == "retry":
            return key[2] == (account_id or "_")
        # akun-spesifik: acc, reach, insights/acc
        return account_id is not None and key[-1] == account_id

    async def wait_if_needed(self, token_hash: str, account_id: str | None, max_wait_s: float) -> None:
        """Tidur kalau jedanya pendek; kalau panjang, tolak (jangan menahan tool call lama-lama)."""
        d = self.delay_s(token_hash, account_id)
        if d <= 0:
            return
        if d > max_wait_s:
            raise ThrottledError(
                f"Kuota Meta untuk akun ini hampir habis. Coba lagi dalam sekitar {int(d) + 1} detik.", d
            )
        await asyncio.sleep(d)

    def snapshot(self) -> list[dict[str, Any]]:
        return [{"key": ":".join(k[1:]), "usage_pct": b.usage_pct, "kind": b.kind} for k, b in self._buckets.items()]


class CircuitBreaker:
    def __init__(self, clock: Clock = time.monotonic) -> None:
        self._clock = clock
        self._open_until: dict[tuple[str, str], tuple[float, str]] = {}
        self._events: dict[tuple[str, str], list[float]] = defaultdict(list)

    def assert_closed(self, token_hash: str, account_id: str | None) -> None:
        now = self._clock()
        for key in ((token_hash, "*"), (token_hash, account_id or "_")):
            entry = self._open_until.get(key)
            if entry and entry[0] > now:
                remaining = entry[0] - now
                raise ThrottledError(
                    f"Circuit breaker terbuka ({entry[1]}). Semua panggilan ke Meta dihentikan sekitar "
                    f"{int(remaining) + 1} detik lagi supaya akun tidak kena throttle/suspend.",
                    remaining,
                )
        for key in [k for k, (until, _) in self._open_until.items() if until <= now]:
            del self._open_until[key]

    def is_open(self, token_hash: str, account_id: str | None) -> bool:
        try:
            self.assert_closed(token_hash, account_id)
        except ThrottledError:
            return True
        return False

    def record(self, token_hash: str, account_id: str | None, info: Classification) -> None:
        """Catat hasil error; buka circuit kalau perlu."""
        now = self._clock()
        if info.category in (Category.ABUSE, Category.TEMPORARY_BLOCK):
            self._open((token_hash, "*"), now + (info.retry_after_s or 3600.0), info.category.value)
            return
        if not info.throttled:
            return
        key = (token_hash, account_id or "_")
        if info.retry_after_s:
            self._open(key, now + info.retry_after_s, "retry_after_hint")
            return
        recent = [t for t in self._events[key] if now - t < REPEATED_WINDOW_S]
        recent.append(now)
        self._events[key] = recent
        if len(recent) >= REPEATED_THRESHOLD:
            self._open(key, now + REPEATED_COOLDOWN_S, "repeated_throttle")
            del self._events[key]

    def _open(self, key: tuple[str, str], until: float, reason: str) -> None:
        prev = self._open_until.get(key)
        if prev and prev[0] > until:  # cool-down tidak pernah diperpendek
            return
        self._open_until[key] = (until, reason)

    def snapshot(self) -> list[dict[str, Any]]:
        now = self._clock()
        return [
            {"scope": k[1], "reason": r, "seconds_left": int(u - now)}
            for k, (u, r) in self._open_until.items()
            if u > now
        ]
