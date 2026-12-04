"""CLI: `meta-ads-mcp stdio` (dev lokal, token dari env) atau `meta-ads-mcp http` (OAuth)."""

from __future__ import annotations

import argparse
import logging
import sys

from meta_ads_mcp.config import ConfigError, Settings
from meta_ads_mcp.server import build_server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="meta-ads-mcp", description="MCP Meta Ads read-only")
    parser.add_argument(
        "mode",
        choices=["stdio", "http"],
        help="stdio: dev lokal (META_ACCESS_TOKEN). http: OAuth Facebook, untuk connector claude.ai",
    )
    args = parser.parse_args(argv)
    # stdout adalah kanal protokol di mode stdio: semua log ke stderr.
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    try:
        settings = Settings.from_env(args.mode)
        if args.mode == "stdio" and not settings.stdio_token:
            raise ConfigError("Mode stdio butuh META_ACCESS_TOKEN di environment.")
        server = build_server(settings)
    except ConfigError as exc:
        sys.stderr.write(f"Konfigurasi salah: {exc}\n")
        return 2
    if args.mode == "stdio":
        server.run(show_banner=False)
    else:
        server.run(
            transport="streamable-http",
            host=settings.host,
            port=settings.port,
            show_banner=False,
            uvicorn_config={"access_log": False},
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
