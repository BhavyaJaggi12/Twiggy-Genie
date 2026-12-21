"""Genie chat endpoint: POST /api/chat (SSE stream or JSON)."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Literal

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import events
from .agent.genie import get_conversation, handle_message
from .config import settings
from .security import bearer_from_header, user_id_for_token

router = APIRouter(prefix="/api")
log = logging.getLogger("twiggy.chat")


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = None
    stream: bool = True
    agent: Literal["llm", "rules"] | None = None


def _auth(authorization: str | None) -> tuple[int, str]:
    token = bearer_from_header(authorization)
    uid = user_id_for_token(token)
    if not uid:
        raise HTTPException(401, "Missing or invalid bearer token.")
    return uid, token


@router.post("/chat")
async def chat(body: ChatIn, authorization: str | None = Header(None)):
    uid, token = _auth(authorization)
    mode = body.agent or settings.resolved_agent_mode()
    if mode == "llm" and not settings.llm_api_key:
        raise HTTPException(400, "LLM agent requested but LLM_API_KEY is not set.")
    conv = get_conversation(body.conversation_id, uid)

    if not body.stream:
        async def noop(_):
            return None
        stats = await handle_message(conv, token, body.message, noop, mode)
        if stats.get("order"):
            events.publish(uid, {"type": "order_update", "order": stats["order"]})
        return stats

    q: asyncio.Queue = asyncio.Queue()

    async def emit(ev: dict):
        await q.put(ev)

    async def worker():
        try:
            stats = await handle_message(conv, token, body.message, emit, mode)
            if stats.get("order"):
                events.publish(uid, {"type": "order_update", "order": stats["order"]})
        except Exception as e:  # surface failures to the UI instead of hanging
            log.exception("chat turn failed")
            await q.put({"type": "error", "message": f"Genie hit an error: {type(e).__name__}: {e}"})
            await q.put({"type": "done", "stats": {"conversation_id": conv.id}})
        finally:
            await q.put(None)

    async def gen():
        yield f"data: {json.dumps({'type': 'start', 'conversation_id': conv.id, 'agent': mode})}\n\n"
        task = asyncio.create_task(worker())
        try:
            while True:
                ev = await q.get()
                if ev is None:
                    break
                yield f"data: {json.dumps(ev, default=str, ensure_ascii=False)}\n\n"
        finally:
            if not task.done():
                await task

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
