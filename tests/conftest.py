"""Fixture bersama. Semua test memakai mock respx: tidak ada panggilan ke Meta sungguhan."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
import respx
from fastmcp import Client

from meta_ads_mcp.config import Settings
from meta_ads_mcp.server import build_server

GRAPH = "https://graph.facebook.com/v26.0"
TOKEN = "EAAfaketoken0123456789ABCDEFGHIJ"
ACCOUNT = "123456789"
FAKE_TODAY = date(2026, 12, 4)
FAKE_NOW = datetime(2026, 12, 4, 3, 0, tzinfo=UTC)


@pytest.fixture
def graph() -> respx.MockRouter:
    with respx.mock(base_url=GRAPH, assert_all_called=False) as router:
        yield router


@pytest.fixture
def make_server(tmp_path: Path, graph: respx.MockRouter) -> Callable[..., Any]:
    def factory(**overrides: Any) -> Any:
        settings = Settings(mode="stdio", stdio_token=TOKEN, data_dir=tmp_path, **overrides)
        server = build_server(settings)
        server.runtime.today = lambda: FAKE_TODAY
        server.runtime.now = lambda: FAKE_NOW

        async def no_sleep(_: float) -> None:
            return None

        server.runtime.sleep = no_sleep
        return server

    return factory


@pytest.fixture
def server(make_server: Callable[..., Any]) -> Any:
    return make_server()


class Result:
    def __init__(self, raw: Any) -> None:
        self.is_error: bool = raw.is_error
        self.text: str = raw.content[0].text if raw.content else ""
        self.data: dict[str, Any] = raw.structured_content or {}


async def call(server: Any, name: str, args: dict[str, Any] | None = None) -> Result:
    async with Client(server) as c:
        raw = await c.call_tool(name, args or {}, raise_on_error=False)
    return Result(raw)


def account_route(graph: respx.MockRouter, currency: str = "IDR") -> respx.Route:
    return graph.get(f"/act_{ACCOUNT}").respond(json={"currency": currency, "id": f"act_{ACCOUNT}"})


def params_of(route: respx.Route, index: int = -1) -> dict[str, str]:
    return dict(route.calls[index].request.url.params)


def err(code: int, message: str = "boom", subcode: int | None = None, status: int = 400) -> dict[str, Any]:
    e: dict[str, Any] = {"message": message, "code": code, "type": "OAuthException"}
    if subcode:
        e["error_subcode"] = subcode
    return {"status_code": status, "json": {"error": e}}


def dumps(x: Any) -> str:
    return json.dumps(x)
