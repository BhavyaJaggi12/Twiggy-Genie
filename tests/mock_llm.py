"""A scripted OpenAI-compatible /v1/chat/completions server that streams tool calls.

Tests push a script (list of turns) to /script; each chat completion request pops the
next turn. A turn is {"text": "...", "tool_calls": [{"name": ..., "arguments": {...}}]}.
"""
from __future__ import annotations

import json
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

app = FastAPI()
SCRIPT: list[dict] = []
SEEN: list[dict] = []


@app.post("/script")
async def set_script(req: Request):
    SCRIPT.clear()
    SEEN.clear()
    SCRIPT.extend(await req.json())
    return {"ok": True}


@app.get("/seen")
def seen():
    return SEEN


def _chunk(delta: dict, finish=None, usage=None):
    c = {"id": "chatcmpl-mock", "object": "chat.completion.chunk", "created": int(time.time()), "model": "mock",
         "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if usage:
        c["choices"] = []
        c["usage"] = usage
    return "data: " + json.dumps(c) + "\n\n"


@app.post("/v1/chat/completions")
async def completions(req: Request):
    body = await req.json()
    SEEN.append({"messages": body["messages"], "tools": [t["function"]["name"] for t in body.get("tools", [])]})
    turn = SCRIPT.pop(0) if SCRIPT else {"text": "Okay."}

    def gen():
        yield _chunk({"role": "assistant"})
        if turn.get("text"):
            for i in range(0, len(turn["text"]), 12):
                yield _chunk({"content": turn["text"][i:i + 12]})
        for idx, tc in enumerate(turn.get("tool_calls", [])):
            args = json.dumps(tc.get("arguments", {}))
            yield _chunk({"tool_calls": [{"index": idx, "id": "call_" + uuid.uuid4().hex[:8], "type": "function",
                                          "function": {"name": tc["name"], "arguments": ""}}]})
            for i in range(0, len(args), 7):  # arguments arrive in fragments, like real providers
                yield _chunk({"tool_calls": [{"index": idx, "function": {"arguments": args[i:i + 7]}}]})
        yield _chunk({}, finish="tool_calls" if turn.get("tool_calls") else "stop")
        yield _chunk({}, usage={"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050})
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")
