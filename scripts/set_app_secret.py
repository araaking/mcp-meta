#!/usr/bin/env python3
"""Isi META_APP_SECRET ke meta-ads-mcp.env tanpa menampilkan secret (input tersembunyi).

Jalankan di server:  python3 scripts/set_app_secret.py
Lalu: sudo systemctl restart meta-ads-mcp
"""
import getpass
import os
import re
from pathlib import Path

ENV = Path(__file__).resolve().parent.parent / "meta-ads-mcp.env"

if not ENV.exists():
    raise SystemExit(f"{ENV} belum ada.")
sec = getpass.getpass("Meta App Secret (tidak tampil saat diketik/paste): ").strip()
if not re.fullmatch(r"[0-9a-f]{32}", sec):
    print("Peringatan: App Secret Meta biasanya 32 karakter hex. Tetap disimpan.")
if not sec:
    raise SystemExit("Secret kosong, tidak disimpan.")
s = ENV.read_text()
if re.search(r"(?m)^META_APP_SECRET=", s):
    s = re.sub(r"(?m)^META_APP_SECRET=.*$", lambda m: f"META_APP_SECRET={sec}", s)
else:
    s += f"\nMETA_APP_SECRET={sec}\n"
ENV.write_text(s)
os.chmod(ENV, 0o600)
print(f"OK, tersimpan ({len(sec)} karakter). Lanjut: sudo systemctl restart meta-ads-mcp")
