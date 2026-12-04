"""Smoke test lokal: server HTTP di 127.0.0.1 dengan secret dummy, lalu dimatikan lewat PID sendiri.

Tidak ada panggilan ke Meta: hanya endpoint OAuth lokal yang disentuh.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

PORT = 18765
ROOT = Path(__file__).resolve().parent.parent
data = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
env = {
    "PATH": os.environ["PATH"], "HOME": os.environ["HOME"],
    "META_APP_ID": "1234567890", "META_APP_SECRET": "dummy-local-secret",
    "META_MCP_BASE_URL": f"http://127.0.0.1:{PORT}", "META_MCP_JWT_SIGNING_KEY": "dummy-local-jwt-key-for-smoke",
    "META_MCP_ALLOWED_EMAILS": "tes@example.com", "META_MCP_DATA_DIR": str(data), "META_MCP_PORT": str(PORT),
    "META_MCP_HOST": "127.0.0.1",
}
log = open(data / "server.log", "wb")  # noqa: SIM115 - tetap terbuka selama proses server hidup
proc = subprocess.Popen([str(ROOT / ".venv/bin/meta-ads-mcp"), "http"], env=env, stdout=log, stderr=subprocess.STDOUT)
print("PID server:", proc.pid)
try:
    base = f"http://127.0.0.1:{PORT}"
    for _ in range(60):
        try:
            httpx.get(base + "/.well-known/oauth-authorization-server", timeout=1)
            break
        except httpx.HTTPError:
            time.sleep(0.5)
    hdr = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    r = httpx.post(base + "/mcp", headers=hdr, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    print("POST /mcp tanpa login ->", r.status_code, "| WWW-Authenticate:", r.headers.get("www-authenticate", "")[:120])
    meta = httpx.get(base + "/.well-known/oauth-authorization-server").json()
    print("discovery:", json.dumps({k: meta[k] for k in ("issuer", "authorization_endpoint", "token_endpoint", "registration_endpoint")}))
    pr = httpx.get(base + "/.well-known/oauth-protected-resource/mcp")
    print("protected-resource ->", pr.status_code)
    r = httpx.get(base + "/authorize", params={"client_id": "x", "response_type": "code", "redirect_uri": "https://claude.ai/cb", "code_challenge": "a" * 43, "code_challenge_method": "S256"}, follow_redirects=False)
    print("/authorize klien tak terdaftar ->", r.status_code, r.headers.get("location", ""))
    reg = httpx.post(base + "/register", json={"client_name": "smoke", "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"], "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"], "token_endpoint_auth_method": "none"})
    cid = reg.json()["client_id"]
    a = httpx.get(base + "/authorize", params={"client_id": cid, "response_type": "code", "redirect_uri": "https://claude.ai/api/mcp/auth_callback", "code_challenge": "a" * 43, "code_challenge_method": "S256", "state": "z"}, follow_redirects=False)
    print("/authorize klien terdaftar ->", a.status_code, a.headers.get("location", "")[:100], "| consent form:", "<form" in a.text.lower())
    files = [str(p.relative_to(data)) for p in data.rglob("*") if p.is_file()]
    print("file di data dir:", files[:6])
finally:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
    print("server mati, returncode:", proc.returncode)
    log.close()
    tail = (data / "server.log").read_text(errors="replace")
    secret_leak = [s for s in ("dummy-local-secret", "dummy-local-jwt-key-for-smoke") if s in tail]
    print("secret bocor di log server:", secret_leak or "tidak")
sys.exit(0)
