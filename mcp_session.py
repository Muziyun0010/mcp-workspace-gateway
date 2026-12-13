"""Shared MCP SDK transport; no application-specific routes or configuration."""
from __future__ import annotations

import asyncio
import os
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from pathlib import Path


@asynccontextmanager
async def open_session(settings, *, startup_timeout=20, call_timeout=120, errlog=None):
    from mcp import ClientSession, StdioServerParameters
    from mcp.types import ListRootsResult, Root

    roots = settings.get("roots", ())

    async def list_roots(_context):
        return ListRootsResult(roots=[Root(uri=Path(path).as_uri(), name=name)
                                      for name, path in roots])

    async with AsyncExitStack() as stack:
        if settings["type"] == "stdio":
            from mcp.client.stdio import stdio_client

            env = {key: os.environ[key] for key in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")
                   if key in os.environ}
            env.update(settings.get("env") or {})
            transport = stdio_client(StdioServerParameters(
                command=settings["command"], args=settings.get("args", []),
                cwd=settings.get("cwd"), env=env,
            ), **({"errlog": errlog} if errlog is not None else {}))
        elif settings["type"] == "streamable-http":
            import httpx
            from mcp.client.streamable_http import streamable_http_client

            client = await stack.enter_async_context(httpx.AsyncClient(
                headers=settings.get("headers"), timeout=httpx.Timeout(startup_timeout, read=call_timeout),
                trust_env=False, follow_redirects=False,
            ))
            transport = streamable_http_client(settings["url"], http_client=client)
        else:
            raise ValueError("Unsupported MCP transport")
        streams = await stack.enter_async_context(transport)
        async with ClientSession(
            streams[0], streams[1],
            read_timeout_seconds=timedelta(seconds=call_timeout),
            list_roots_callback=list_roots,
        ) as session:
            await asyncio.wait_for(session.initialize(), timeout=startup_timeout)
            yield session


async def list_all_tools(session):
    from mcp.types import ListToolsResult

    tools, seen = [], set()
    cursor = None
    while True:
        page = await session.list_tools(cursor=cursor)
        tools.extend(page.tools)
        cursor = page.nextCursor
        if cursor is None:
            return ListToolsResult(tools=tools)
        if cursor in seen or len(seen) >= 100:
            raise RuntimeError("Invalid or excessive MCP catalog pagination")
        seen.add(cursor)
