"""Smoke test stdio: jalankan `meta-ads-mcp stdio` sebagai subprocess, list tool, panggil tool dengan argumen salah.

Token di sini dummy dan TIDAK dipakai ke Meta: satu-satunya tool call sengaja ditolak validasi
sebelum ada request Graph.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

ROOT = Path(__file__).resolve().parent.parent


async def main() -> None:
    data = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
    transport = StdioTransport(
        command=str(ROOT / ".venv/bin/meta-ads-mcp"),
        args=["stdio"],
        env={"PATH": os.environ["PATH"], "META_ACCESS_TOKEN": "EAAdummyTokenNotUsedAnywhere123456", "META_MCP_DATA_DIR": data},
        keep_alive=False,
    )
    async with Client(transport) as c:
        tools = await c.list_tools()
        print("tool terdaftar:", len(tools), "| semua readOnly:", all(t.annotations.read_only_hint for t in tools))
        r = await c.call_tool("ads_get_ad_preview", {}, raise_on_error=False)
        print("panggilan tanpa argumen ->", r.is_error, r.content[0].text)
    print("log usage:", (Path(data) / "usage" / "usage.jsonl").read_text().strip()[:300])


asyncio.run(main())
