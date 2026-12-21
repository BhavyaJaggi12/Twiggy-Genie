"""Genie's connection to the Twiggy MCP server, plus Genie-side guardrails.

Genie talks to the *same* MCP server third-party assistants use, with the user's bearer
token. On top of the server's own checks, the belt:
  * merges the constraints the user stated in chat (extra allergens, stricter diet,
    budget, ETA) into every search / add_to_cart call;
  * blocks preview_order when the cart breaks the user's stated budget or ETA;
  * never exposes place_order to the model: only the controller can call it,
    and only after the user said yes (see genie.py).
"""
from __future__ import annotations

import json
import time
from contextlib import AsyncExitStack
from typing import Any, Awaitable, Callable

from mcp import ClientSession
import httpx
from mcp.client.streamable_http import streamable_http_client

from ..config import settings
from ..guardrails import stricter_diet
from .nlu import Constraints

Emit = Callable[[dict], Awaitable[None]]
MODEL_HIDDEN_TOOLS = {"place_order"}  # only the controller may place orders


class ToolBelt:
    def __init__(self, token: str, constraints: Constraints, emit: Emit, url: str | None = None):
        self.token, self.constraints, self.emit = token, constraints, emit
        self.url = url or settings.internal_mcp_url()
        self.session: ClientSession | None = None
        self._stack = AsyncExitStack()
        self.calls: list[dict] = []
        self.last_preview: dict | None = None
        self.last_cart: dict | None = None
        self.last_order: dict | None = None

    async def __aenter__(self) -> "ToolBelt":
        http = await self._stack.enter_async_context(httpx.AsyncClient(
            headers={"Authorization": f"Bearer {self.token}"}, timeout=httpx.Timeout(30, read=60)))
        r, w, _ = await self._stack.enter_async_context(streamable_http_client(self.url, http_client=http))
        self.session = await self._stack.enter_async_context(ClientSession(r, w))
        await self.session.initialize()
        return self

    async def __aexit__(self, *exc):
        await self._stack.aclose()

    async def tool_specs(self) -> list[dict]:
        tools = (await self.session.list_tools()).tools
        return [{"type": "function", "function": {
            "name": t.name, "description": (t.description or "")[:900],
            "parameters": simplify_schema(t.inputSchema)}} for t in tools if t.name not in MODEL_HIDDEN_TOOLS]

    # ------------------------------------------------------------------ guardrails
    def _augment(self, name: str, args: dict) -> dict:
        c = self.constraints
        args = {k: v for k, v in (args or {}).items() if v is not None}
        if name in ("search_restaurants", "add_to_cart"):
            if c.avoid_allergens:
                args["avoid_allergens"] = sorted(set(args.get("avoid_allergens") or []) | c.avoid_allergens)
            if c.diet:
                args["diet"] = stricter_diet(args.get("diet"), c.diet)
        if name == "search_restaurants":
            if c.max_total and not args.get("max_price"):
                args["max_price"] = c.max_total
            if c.max_eta_minutes and not args.get("max_eta_minutes"):
                args["max_eta_minutes"] = c.max_eta_minutes
        if name == "add_to_cart" and c.max_total:
            args["max_total"] = min(int(args.get("max_total") or c.max_total), c.max_total)
        return args

    async def _pre_preview_check(self) -> str | None:
        c = self.constraints
        ok, cart, _ = await self._raw("view_cart", {})
        if not ok:
            return None
        if c.max_total and cart["total"] > c.max_total:
            return (f"OVER_BUDGET: cart total ₹{cart['total']} is above the ₹{c.max_total} the user asked for. "
                    "Reduce quantity or pick cheaper dishes, or tell the user it isn't possible.")
        if c.max_eta_minutes and cart.get("eta_minutes") and cart["eta_minutes"] > c.max_eta_minutes:
            return (f"ETA_TOO_LONG: cart ETA is {cart['eta_minutes']} min but the user wants it within "
                    f"{c.max_eta_minutes} min. Pick a faster dish/restaurant or tell the user.")
        return None

    # ------------------------------------------------------------------ calls
    async def _raw(self, name: str, args: dict) -> tuple[bool, Any, str | None]:
        res = await self.session.call_tool(name, args)
        if res.isError:
            text = " ".join(getattr(c, "text", "") for c in res.content)
            return False, None, text.replace("Error executing tool " + name + ": ", "")
        data = res.structuredContent
        if data is None and res.content:
            try:
                data = json.loads(res.content[0].text)
            except (ValueError, AttributeError):
                data = {"text": getattr(res.content[0], "text", "")}
        return True, data, None

    async def call(self, name: str, args: dict | None = None, *, by: str = "model", call_id: str | None = None):
        """Run a tool with guardrails, emitting trace events. Returns (ok, data, error)."""
        if name in MODEL_HIDDEN_TOOLS and by == "model":
            ok, data, err = False, None, "NOT_ALLOWED: only the user can approve an order. Call preview_order and stop."
            args = args or {}
        else:
            args = self._augment(name, args or {})
            await self.emit({"type": "tool_call", "id": call_id, "name": name, "args": args})
            t0 = time.perf_counter()
            err = await self._pre_preview_check() if name == "preview_order" else None
            if err:
                ok, data = False, None
            else:
                ok, data, err = await self._raw(name, args)
            ms = int((time.perf_counter() - t0) * 1000)
            self.calls.append({"name": name, "args": args, "ok": ok, "ms": ms, "error": err})
            await self.emit({"type": "tool_result", "id": call_id, "name": name, "ok": ok, "ms": ms,
                             "error": err, "summary": summarize(name, ok, data, err)})
        if ok and isinstance(data, dict):
            if name in ("add_to_cart", "update_cart_item", "clear_cart", "view_cart"):
                self.last_cart = data
                await self.emit({"type": "cart", "cart": data})
            elif name == "preview_order":
                self.last_preview = data
                self.last_cart = data.get("cart")
                await self.emit({"type": "cart", "cart": data.get("cart")})
            elif name in ("place_order", "track_order", "cancel_order"):
                self.last_order = data
                await self.emit({"type": "order", "order": data})
                if name == "place_order":
                    await self.emit({"type": "cart", "cart": {"restaurant": None, "items": [], "item_count": 0,
                                                              "subtotal": 0, "delivery_fee": 0, "total": 0,
                                                              "eta_minutes": None, "warnings": []}})
        return ok, data, err


def summarize(name: str, ok: bool, data: Any, err: str | None) -> str:
    if not ok:
        return err or "error"
    try:
        if name == "search_restaurants":
            return f"{len(data['results'])} restaurants, {data['total_matching_dishes']} matching dishes"
        if name == "get_menu":
            return f"{data['restaurant']['name']}: {len(data['dishes'])} dishes"
        if name in ("add_to_cart", "update_cart_item", "clear_cart", "view_cart"):
            return f"cart: {data['item_count']} item(s), ₹{data['total']}"
        if name == "preview_order":
            return f"preview ₹{data['cart']['total']}, ETA {data.get('eta_minutes')} min"
        if name in ("place_order", "track_order", "cancel_order"):
            return f"{data['order_id']}: {data['status']}"
        if name == "get_profile":
            return f"{data['city']}, diet={data['diet']}"
    except (KeyError, TypeError):
        pass
    return "ok"


def simplify_schema(schema: dict) -> dict:
    """Flatten Optional/anyOf and drop keys some OpenAI-compatible providers (Gemini) reject."""
    def walk(s):
        if isinstance(s, dict):
            if "anyOf" in s:
                non_null = [x for x in s["anyOf"] if x.get("type") != "null"]
                base = dict(non_null[0]) if non_null else {"type": "string"}
                for k in ("description", "default"):
                    if k in s and k not in base:
                        base[k] = s[k]
                s = base
            out = {}
            for k, v in s.items():
                if k in ("title", "additionalProperties", "$schema", "default"):
                    continue
                out[k] = walk(v)
            return out
        if isinstance(s, list):
            return [walk(x) for x in s]
        return s
    out = walk(schema or {"type": "object", "properties": {}})
    out.setdefault("type", "object")
    out.setdefault("properties", {})
    return out
