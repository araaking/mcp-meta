"""Tabel offset mata uang Meta.

Port dari byadsco/meta-ads-mcp `src/meta/currency.ts` (MIT, Copyright (c) 2025
ByAds - Santiago Bastidas). Lihat NOTICE.

Meta mengirim anggaran/bid/saldo akun sebagai integer dalam "minor unit" menurut
offset buatan Meta, yang berbeda dari ISO 4217: IDR, COP, CRC, HUF, TWD dst.
offset 1 (whole units). Jadi IDR TIDAK dibagi 100.
Sumber: https://developers.facebook.com/docs/marketing-api/currencies

Angka insights (spend, cpc, cpm) sudah dalam satuan penuh: jangan lewat modul ini.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

WHOLE_UNIT_CODES = ("CLP", "COP", "CRC", "HUF", "ISK", "IDR", "JPY", "KRW", "PYG", "TWD", "VND")

HUNDREDTHS_CODES = (
    "DZD", "ARS", "AUD", "BHD", "BDT", "BOB", "BGN", "BRL", "GBP", "CAD", "CNY",
    "HRK", "CZK", "DKK", "EGP", "EUR", "GTQ", "HNL", "HKD", "INR", "ILS", "JOD",
    "KES", "LVL", "LTL", "MOP", "MYR", "MXN", "NZD", "NIO", "NGN", "NOK", "PKR",
    "PEN", "PHP", "PLN", "QAR", "RON", "RUB", "SAR", "RSD", "SGD", "SKK", "ZAR",
    "SEK", "CHF", "THB", "TRY", "AED", "UAH", "USD", "UYU", "VEF", "FBZ", "VES",
)  # fmt: skip

OFFSETS: dict[str, int] = {
    **{c: 1 for c in WHOLE_UNIT_CODES},
    **{c: 100 for c in HUNDREDTHS_CODES},
}

_CODE_RE = re.compile(r"^[A-Za-z]{3}$")
_NUM_RE = re.compile(r"^-?\d+(\.\d+)?$")


def normalize_code(code: Any) -> str | None:
    if isinstance(code, str) and _CODE_RE.match(code):
        return code.upper()
    return None


def currency_offset(code: Any) -> int | None:
    c = normalize_code(code)
    return OFFSETS.get(c) if c else None


def minor_to_whole(amount: Any, currency: Any) -> int | float | None:
    """Ubah angka minor unit Meta jadi satuan penuh. None kalau tidak bisa dipastikan."""
    offset = currency_offset(currency)
    if offset is None:
        return None
    if isinstance(amount, bool):
        return None
    if isinstance(amount, str):
        if not _NUM_RE.match(amount):
            return None
        raw = amount
    elif isinstance(amount, int | float):
        raw = str(amount)
    else:
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None
    if offset == 1:
        return int(value) if value == value.to_integral_value() else float(value)
    return float(value / offset)


def money(amount_minor: Any, currency: Any) -> dict[str, Any] | None:
    """Objek uang untuk output: {"amount": <satuan penuh>, "currency": "IDR"}.

    Kalau mata uang tidak ada di tabel, angka mentah dikembalikan dengan penjelasan,
    tidak pernah dibagi dengan tebakan.
    """
    if amount_minor is None or amount_minor == "":
        return None
    code = normalize_code(currency)
    whole = minor_to_whole(amount_minor, code)
    if whole is None:
        return {
            "amount_minor_unit": amount_minor,
            "currency": code,
            "note": "Mata uang tidak ada di tabel offset Meta atau angka tidak valid; nilai mentah (minor unit), tidak dikonversi.",
        }
    return {"amount": whole, "currency": code}


def format_amount(amount: int | float, currency: str | None) -> str:
    """Teks tampilan, mis. 'IDR 1,500,000' atau 'USD 12.34'. Kode mata uang selalu ikut."""
    code = normalize_code(currency) or "?"
    if isinstance(amount, int) or float(amount).is_integer():
        return f"{code} {int(amount):,}"
    return f"{code} {amount:,.2f}"
