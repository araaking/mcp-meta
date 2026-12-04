"""Klasifikasi error Graph API jadi pesan pendek untuk model.

Port pola dari byadsco/meta-ads-mcp `src/meta/errors.ts` (MIT, Copyright (c) 2025
ByAds - Santiago Bastidas): 190 token, 17/4/32/613/80000-80014 throttle, 100
parameter, 200/10 izin, subcode 1996 abuse. Lihat NOTICE.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from meta_ads_mcp.security import redact

BUC_NAMES = {
    80000: "Insights", 80001: "Page", 80002: "Instagram", 80003: "Custom Audience",
    80004: "Ads Management", 80005: "Lead Gen", 80006: "Messenger", 80008: "WhatsApp",
    80009: "Catalog batch", 80014: "Catalog",
}  # fmt: skip

SUBCODE_ABUSE = 1996
SUBCODE_DATA_PER_CALL = 1487534
SUBCODE_GLOBAL_INSIGHTS_RATE = 1504022
SUBCODE_TEMPORARY_BLOCK = 1487742

MAX_DETAIL_CHARS = 300


class Category(StrEnum):
    AUTH = "auth"
    PERMISSION = "permission"
    INVALID_PARAMS = "invalid_params"
    NOT_FOUND = "not_found"
    DATA_PER_CALL = "data_per_call_limit"
    PLATFORM_RATE = "platform_rate_limit"
    BUC_RATE = "buc_rate_limit"
    GLOBAL_INSIGHTS_RATE = "global_insights_rate_limit"
    ABUSE = "abuse_signal"
    TEMPORARY_BLOCK = "temporary_block"
    TRANSIENT = "transient"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Classification:
    category: Category
    message: str
    retryable: bool = False
    throttled: bool = False
    retry_after_s: float | None = None
    code: int | None = None
    subcode: int | None = None


class MetaAPIError(Exception):
    """Error dari Graph API yang sudah diklasifikasi dan diredaksi."""

    def __init__(self, info: Classification) -> None:
        super().__init__(info.message)
        self.info = info


class UserError(Exception):
    """Input tidak valid atau fitur belum didukung. Pesan ditulis untuk model, tanpa data sensitif."""


class ThrottledError(Exception):
    """Ditolak lokal (circuit breaker terbuka atau kuota hampir habis). Tidak ada request ke Meta."""

    def __init__(self, message: str, retry_after_s: float) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


def _detail(error: dict[str, Any]) -> str:
    msg = str(error.get("message") or "")
    title = str(error.get("error_user_title") or "")
    user_msg = str(error.get("error_user_msg") or "")
    parts = [p for p in (f"[{title}]" if title else "", user_msg or msg) if p]
    text = " ".join(parts)[:MAX_DETAIL_CHARS]
    return redact(text)


def _int(v: Any) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def classify_meta_error(error: dict[str, Any]) -> Classification:
    code = _int(error.get("code"))
    sub = _int(error.get("error_subcode"))
    detail = _detail(error)
    d = f" Meta: {detail}" if detail else ""

    def mk(cat: Category, msg: str, **kw: Any) -> Classification:
        return Classification(cat, msg, code=code, subcode=sub, **kw)

    if sub == SUBCODE_ABUSE:
        return mk(
            Category.ABUSE,
            "Meta menandai volume request tidak wajar (abuse signal). Semua panggilan untuk token ini dihentikan 60 menit." + d,
            throttled=True, retry_after_s=3600.0,
        )
    if code in (190, 102):
        return mk(Category.AUTH, "Token Meta tidak valid atau kedaluwarsa. Login ulang ke connector." + d)
    if code == 368 or sub == SUBCODE_TEMPORARY_BLOCK:
        return mk(
            Category.TEMPORARY_BLOCK,
            "Meta memblokir sementara user/bisnis ini. Jangan coba lagi sampai blokir dicabut." + d,
            throttled=True, retry_after_s=1800.0,
        )
    if code == 100 and sub == SUBCODE_DATA_PER_CALL:
        return mk(
            Category.DATA_PER_CALL,
            "Permintaan terlalu berat (data-per-call limit). Perkecil rentang tanggal, jumlah id, atau jumlah metrik." + d,
        )
    if code == 4 and sub == SUBCODE_GLOBAL_INSIGHTS_RATE:
        return mk(
            Category.GLOBAL_INSIGHTS_RATE,
            "Batas insights global kena. Tunggu 2 menit sebelum mencoba lagi." + d,
            throttled=True, retry_after_s=120.0,
        )
    if code is not None and code in BUC_NAMES:
        return mk(
            Category.BUC_RATE,
            f"Batas rate {BUC_NAMES[code]} (kode {code}) tercapai. Tunggu sebelum mencoba lagi." + d,
            throttled=True,
        )
    if code in (4, 17, 32, 613):
        return mk(
            Category.PLATFORM_RATE,
            f"Batas rate platform Meta (kode {code}) tercapai. Tunggu sebelum mencoba lagi." + d,
            throttled=True,
        )
    if code == 10 or (code is not None and 200 <= code <= 299):
        return mk(
            Category.PERMISSION,
            "Izin tidak cukup untuk data ini (kode " f"{code}). Cek scope app/akses user ke ad account." + d,
        )
    if code == 803 or (code == 100 and sub == 33):
        return mk(Category.NOT_FOUND, "Objek tidak ditemukan atau tidak bisa diakses user ini." + d)
    if code == 100:
        return mk(Category.INVALID_PARAMS, "Parameter tidak valid." + d)
    if code in (1, 2):
        return mk(Category.TRANSIENT, "Meta sedang bermasalah (error sementara)." + d, retryable=True)
    return mk(Category.UNKNOWN, f"Error Meta (kode {code})." + d)
