"""
ELYSIA Desktop Control Agent — FastAPI entrypoint.

Single dispatch endpoint POST /execute { tool, args } -> { result } | { error }.
ELYSIA's Node bridge (`src/server/index.ts`) calls this over HTTP on 127.0.0.1:8765.

Run:
    uvicorn agent.server:app --host 127.0.0.1 --port 8765
or:
    python -m agent.server
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import logging
import os
import sys
import traceback
from contextlib import asynccontextmanager
from typing import Any, Dict
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from . import __version__
from .browser_approval import resolve_browser_approval
from .registry import DESKTOP_TOOL_NAMES, TOOLS, ToolError, load_all

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("elysia.desktop")


load_all()
log.info("Loaded %d desktop tools: %s", len(TOOLS), ", ".join(sorted(TOOLS)))


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("ELYSIA Desktop Control Agent v%s starting up.", __version__)
    yield
    try:
        from .tools.browser import shutdown_browser

        shutdown_browser()
    except Exception as e:
        log.warning("Browser shutdown error: %s", e)
    log.info("ELYSIA Desktop Control Agent stopped.")


app = FastAPI(
    title="ELYSIA Desktop Control Agent",
    version=__version__,
    description="JARVIS-style desktop automation backend for ELYSIA.",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def add_private_network_access_header(request: Request, call_next):
    response = await call_next(request)
    if request.headers.get("access-control-request-private-network") == "true":
        response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response


class ExecuteRequest(BaseModel):
    tool: str
    args: Dict[str, Any] = {}


class ExecuteResponse(BaseModel):
    ok: bool
    result: Any = None
    error: str | None = None
    tool: str = ""


class BrowserApprovalResolution(BaseModel):
    token: str
    approved: bool


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "tools": sorted(TOOLS),
        "tool_count": len(TOOLS),
    }


@app.get("/tools")
async def list_tools():
    return sorted(TOOLS)


@app.post("/browser-approvals/resolve")
async def browser_approval_resolution(
    body: BrowserApprovalResolution,
    request: Request,
):
    client_host = request.client.host if request.client else ""
    try:
        if not ipaddress.ip_address(client_host).is_loopback:
            return {"ok": False, "error": "Approval resolution is only available to local services."}
    except ValueError:
        return {"ok": False, "error": "Approval resolution is only available to local services."}

    origin = request.headers.get("origin")
    if origin:
        parsed_origin = urlsplit(origin)
        if (
            parsed_origin.scheme != "http"
            or parsed_origin.hostname not in {"localhost", "127.0.0.1"}
            or parsed_origin.port != 3000
        ):
            return {"ok": False, "error": "Approval resolution must originate from the local ELYSIA app."}

    try:
        resolve_browser_approval(body.token, body.approved)
        return {"ok": True}
    except ToolError as e:
        return {"ok": False, "error": str(e)}


@app.post("/execute", response_model=ExecuteResponse)
async def execute(req: ExecuteRequest) -> ExecuteResponse:
    tool_name = req.tool
    args = req.args or {}
    if tool_name not in TOOLS:
        return ExecuteResponse(ok=False, error=f"Unknown tool: {tool_name}", tool=tool_name)
    if tool_name in {"osType", "osPress", "osClick"}:
        from .tools.browser import is_sensitive_browser_page_open

        if await asyncio.to_thread(is_sensitive_browser_page_open):
            return ExecuteResponse(
                ok=False,
                error=(
                    "Native OS input is disabled while WhatsApp or YouTube Studio is open in ELYSIA's "
                    "automation browser. Use the browser tools so the action approval check applies."
                ),
                tool=tool_name,
            )
    handler = TOOLS[tool_name]
    try:
        if inspect.iscoroutinefunction(handler):
            result = await handler(args)
        else:
            result = await asyncio.to_thread(handler, args)
        return ExecuteResponse(ok=True, result=result, tool=tool_name)
    except ToolError as e:
        return ExecuteResponse(ok=False, error=str(e), tool=tool_name)
    except Exception as e:
        log.exception("Tool %s failed", tool_name)
        return ExecuteResponse(ok=False, error=f"{type(e).__name__}: {e}", tool=tool_name)


def main() -> None:
    import uvicorn

    host = os.environ.get("ELYSIA_AGENT_HOST", "127.0.0.1")
    port = int(os.environ.get("ELYSIA_AGENT_PORT", "8765"))
    log.info("Launching uvicorn on %s:%d", host, port)
    uvicorn.run(
        "agent.server:app",
        host=host,
        port=port,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
