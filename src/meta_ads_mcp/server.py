"""Perakitan server FastMCP: 12 tool read-only, auth, usage log.

Tool write TIDAK didaftarkan sama sekali. Tool didaftarkan dari skema official
(data/official_subset.json) lewat kelas MetaTool dengan inputSchema persis official.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from importlib import resources
from typing import Any

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.tools import Tool, ToolResult
from jsonschema import Draft202012Validator
from mcp import types as mcp_types
from mcp.server.subscriptions import InMemorySubscriptionBus, ListenHandler
from mcp.types import TextContent, ToolAnnotations
from pydantic import ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema

from meta_ads_mcp import __version__
from meta_ads_mcp.config import Settings
from meta_ads_mcp.errors import MetaAPIError, ThrottledError, UserError
from meta_ads_mcp.graph import GraphClient, ReadOnlyViolation
from meta_ads_mcp.security import FENCE_NOTICE, fence_untrusted, redact, scrub
from meta_ads_mcp.throttle import CircuitBreaker, RateLimiter
from meta_ads_mcp.tools import HANDLERS, ToolContext
from meta_ads_mcp.usage import UsageLog

log = logging.getLogger("meta_ads_mcp")

TOOL_NAMES = tuple(HANDLERS)


def load_official_subset() -> list[dict[str, Any]]:
    raw = resources.files("meta_ads_mcp").joinpath("data/official_subset.json").read_text(encoding="utf-8")
    tools: list[dict[str, Any]] = json.loads(raw)["tools"]
    return tools


class Runtime:
    """Sumber daya bersama antar tool call: http client, limiter, breaker, sumber token."""

    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None) -> None:
        self.settings = settings
        self._http = http
        self.limiter = RateLimiter()
        self.breaker = CircuitBreaker()
        self.currency_cache: dict[tuple[str, str], str | None] = {}
        # Titik sambung untuk test (waktu dan tidur bisa diganti).
        self.sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
        self.today: Callable[[], date] = lambda: datetime.now(UTC).date()
        self.now: Callable[[], datetime] = lambda: datetime.now(UTC)

    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self.settings.request_timeout)
        return self._http

    def token(self) -> str:
        if self.settings.mode == "http":
            tok = get_access_token()
            if tok is None or not tok.token:
                raise UserError("Belum login. Hubungkan ulang connector dan login dengan akun Facebook yang diizinkan.")
            return tok.token
        if not self.settings.stdio_token:
            raise UserError("META_ACCESS_TOKEN belum diisi (mode stdio dev).")
        return self.settings.stdio_token

    def context(self) -> ToolContext:
        client = GraphClient(self.token(), self.settings, self.http, self.limiter, self.breaker, sleep=self.sleep)
        return ToolContext(
            client=client, settings=self.settings, currency_cache=self.currency_cache, today=self.today, now=self.now
        )


class MetaTool(Tool):
    """Tool dengan inputSchema dari official dan handler read-only kita."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    runtime: SkipJsonSchema[Any] = Field(default=None, exclude=True)

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        validator = Draft202012Validator(self.parameters)
        errors = sorted(validator.iter_errors(arguments), key=lambda e: list(e.path))
        if errors:
            e = errors[0]
            where = ".".join(str(p) for p in e.path) or "(root)"
            raise ToolError(f"Argumen tidak valid di '{where}': {redact(e.message)[:300]}")
        rt: Runtime = self.runtime
        try:
            ctx = rt.context()
            result = await HANDLERS[self.name](ctx, arguments)
        except (UserError, ThrottledError) as exc:
            raise ToolError(str(exc)) from None
        except MetaAPIError as exc:
            raise ToolError(exc.info.message) from None
        except ReadOnlyViolation as exc:
            raise ToolError(str(exc)) from None
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001 - jangan bocorkan detail internal/token ke model
            log.error("tool %s gagal: %s: %s", self.name, type(exc).__name__, redact(str(exc))[:300])
            raise ToolError(f"Error internal di server ({type(exc).__name__}). Coba lagi atau hubungi admin.") from None

        fenced, had_text = fence_untrusted(result, rt.settings.fence_names)
        if had_text:
            fenced["content_notice"] = FENCE_NOTICE
        safe = scrub(fenced, (ctx.client._token,))  # noqa: SLF001 - jaring pengaman terakhir
        return ToolResult(content=[TextContent(type="text", text=json.dumps(safe, ensure_ascii=False))], structured_content=safe)


def ensure_subscriptions_listen(server: FastMCP) -> bool:
    """Pasang handler subscriptions/listen kalau FastMCP belum punya (sama seperti google-ads-mcp).

    Diadaptasi dari ads_mcp/coordinator.py (Apache-2.0, Copyright 2026 Google LLC).
    """
    low = server._mcp_server  # noqa: SLF001
    if "subscriptions/listen" in low._request_handlers:  # noqa: SLF001
        return False
    low.add_request_handler(
        "subscriptions/listen", mcp_types.SubscriptionsListenRequestParams, ListenHandler(InMemorySubscriptionBus())
    )
    return True


def build_server(
    settings: Settings,
    *,
    http: httpx.AsyncClient | None = None,
    auth: Any | None = None,
) -> FastMCP:
    settings.validate()
    if settings.mode == "http" and auth is None:
        from meta_ads_mcp.auth import MetaProvider

        auth = MetaProvider(settings)
    server = FastMCP("Meta Ads Sozo", version=__version__, auth=auth) if auth else FastMCP("Meta Ads Sozo", version=__version__)
    runtime = Runtime(settings, http)
    for spec in load_official_subset():
        ann = ToolAnnotations(**spec["annotations"])
        server.add_tool(
            MetaTool(
                name=spec["name"], description=spec["description"], parameters=spec["inputSchema"],
                annotations=ann, runtime=runtime,
            )
        )
    server.add_middleware(UsageLog(settings.usage_log, default_user="stdio-dev" if settings.mode == "stdio" else ""))
    ensure_subscriptions_listen(server)
    server.runtime = runtime  # type: ignore[attr-defined]  # dipakai test
    return server
