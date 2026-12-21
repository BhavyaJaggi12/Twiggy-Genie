"""ASGI entrypoint: FastAPI (REST + Genie + static web) with the MCP server at /mcp."""
from __future__ import annotations

import asyncio
import contextlib
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send

from . import events
from .api import router as api_router
from .catalog import get_catalog, init_db_and_seed, seed_demo_users
from .config import ROOT, settings
from .mcp_server import build_mcp_asgi, mcp

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
for noisy in ("httpx", "mcp", "mcp.server.lowlevel.server", "mcp.server.streamable_http",
              "mcp.server.streamable_http_manager", "mcp.client.streamable_http"):
    logging.getLogger(noisy).setLevel(logging.WARNING)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    init_db_and_seed()
    seed_demo_users()
    get_catalog()
    ticker = asyncio.create_task(events.simulator_loop())
    async with mcp.session_manager.run():
        yield
    ticker.cancel()


api = FastAPI(title="Twiggy Commerce API + Genie", version="1.0.0", lifespan=lifespan)
api.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
                   expose_headers=["mcp-session-id"])
api.include_router(api_router)

from .chat import router as chat_router  # noqa: E402  (imports agent code)

api.include_router(chat_router)


@api.get("/healthz")
def healthz():
    from .agent.llm_agent import requests_today
    return {"ok": True, "restaurants": len(get_catalog().restaurants), "agent": settings.resolved_agent_mode(),
            "llm_requests_today": requests_today(), "llm_daily_cap": settings.llm_daily_request_cap or None}


@api.get("/api/mcp-info")
async def mcp_info():
    tools = await mcp.list_tools()
    return {"endpoint": "/mcp", "transport": "streamable-http", "auth": "Authorization: Bearer <token>",
            "tools": [{"name": t.name, "description": (t.description or "").split("\n")[0]} for t in tools]}


WEB = ROOT / "web"
api.mount("/static", StaticFiles(directory=WEB), name="static")


@api.get("/")
def index():
    return FileResponse(WEB / "index.html")


_mcp_app = CORSMiddleware(build_mcp_asgi(), allow_origins=["*"], allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
                          allow_headers=["*"], expose_headers=["mcp-session-id", "www-authenticate"])


async def app(scope: Scope, receive: Receive, send: Send):
    """Route /mcp and /mcp/ to the MCP server without a redirect; everything else to FastAPI."""
    if scope["type"] == "http" and (scope["path"] == "/mcp" or scope["path"].startswith("/mcp/")):
        scope = dict(scope, path="/", raw_path=b"/", root_path=scope.get("root_path", "") + "/mcp")
        await _mcp_app(scope, receive, send)
        return
    await api(scope, receive, send)
