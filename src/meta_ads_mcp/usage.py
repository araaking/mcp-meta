"""Usage log JSONL: satu baris per tool call.

Mengikuti ~/work/google-ads-mcp/run_logged.py (middleware FastMCP, waktu WIB). Kolom:
time (WIB), name, user, client, tool, ad_account_id, status, error, duration_ms,
rows, graph_calls. Token dan argumen mentah tidak pernah ditulis; error diredaksi.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware

from meta_ads_mcp.graph import graph_call_counter
from meta_ads_mcp.security import redact

WIB = timezone(timedelta(hours=7))
_lock = threading.Lock()


def _user() -> tuple[str, str]:
    try:
        tok = get_access_token()
        if tok is not None:
            c = tok.claims or {}
            return (str(c.get("name") or ""), str(c.get("email") or c.get("sub") or ""))
    except Exception:  # noqa: BLE001 - log tidak boleh menjatuhkan tool call
        pass
    return ("", "")


def _client(context: Any) -> str:
    try:
        ci = context.fastmcp_context.session.client_params.clientInfo
        return f"{ci.name} {ci.version or ''}".strip()
    except Exception:  # noqa: BLE001
        return ""


def _rows(result: Any) -> int | str:
    sc = getattr(result, "structured_content", None)
    if isinstance(sc, dict):
        for v in sc.values():
            if isinstance(v, list):
                return len(v)
    return ""


class UsageLog(Middleware):
    def __init__(self, path: Path, default_user: str = "") -> None:
        self._path = path
        self._default_user = default_user
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        p = context.message
        args = dict(getattr(p, "arguments", None) or {})
        name, email = _user()
        if not email and self._default_user:
            email = self._default_user
        account = str(args.get("ad_account_id") or "").removeprefix("act_")
        counter = [0]
        graph_call_counter.set(counter)
        t0 = time.monotonic()
        rec: dict[str, Any] = {
            "time": datetime.now(WIB).strftime("%Y-%m-%d %H:%M:%S"),
            "name": name, "user": email, "client": _client(context),
            "tool": getattr(p, "name", ""), "ad_account_id": account,
            "status": "OK", "error": "", "duration_ms": 0, "rows": "", "graph_calls": 0,
        }
        try:
            result = await call_next(context)
            if getattr(result, "is_error", False) or getattr(result, "isError", False):
                rec["status"] = "ERROR"
            rec["rows"] = _rows(result)
            return result
        except Exception as exc:  # noqa: BLE001 - dicatat lalu dilempar ulang
            rec["status"] = "ERROR"
            rec["error"] = redact(" ".join(str(exc).split()))[:500]
            raise
        finally:
            rec["duration_ms"] = int((time.monotonic() - t0) * 1000)
            rec["graph_calls"] = counter[0]
            try:
                line = json.dumps(rec, ensure_ascii=False)
                with _lock, open(self._path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                os.chmod(self._path, 0o600)
            except OSError:
                pass
