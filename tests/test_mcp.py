"""The MCP server through the official MCP client, the way hidden tests will connect."""
import anyio
import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

REQUIRED = {"search_restaurants", "get_menu", "add_to_cart", "view_cart", "preview_order", "place_order",
            "track_order", "cancel_order"}


async def _session_run(base, token, fn):
    async with streamablehttp_client(base + "/mcp", headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            return await fn(s)


def run(base, token, fn):
    return anyio.run(_session_run, base, token, fn)


def test_requires_bearer(base):
    r = httpx.post(base + "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401 and "Bearer" in r.headers["www-authenticate"]
    r = httpx.post(base + "/mcp", json={}, headers={"Authorization": "Bearer twg_nope"})
    assert r.status_code == 401


def test_tools_have_schemas(base, make_user):
    async def fn(s):
        return (await s.list_tools()).tools
    tools = run(base, make_user(), fn)
    names = {t.name for t in tools}
    assert REQUIRED <= names
    for t in tools:
        assert t.inputSchema["type"] == "object" and t.outputSchema, t.name
    place = next(t for t in tools if t.name == "place_order")
    assert "confirmation_id" in place.inputSchema["required"]


def test_full_flow_and_traps(base, make_user):
    tok = make_user(diet="veg", allergens=["peanut"], city="Bengaluru")

    async def fn(s):
        async def call(name, args=None):
            res = await s.call_tool(name, args or {})
            return res.isError, (res.content[0].text if res.isError else res.structuredContent)

        err, menu = await call("get_menu", {"restaurant_id": "R001"})
        assert not err and len(menu["dishes"]) == 25
        peanut = next(d for d in menu["dishes"] if "peanut" in d["allergens"])
        nonveg = next(d for d in menu["dishes"] if d["veg_type"] == "nonveg")
        assert not peanut["allowed_for_you"] and not nonveg["allowed_for_you"]
        err, msg = await call("add_to_cart", {"dish_id": peanut["id"]})
        assert err and "ALLERGEN_CONFLICT" in msg
        err, msg = await call("add_to_cart", {"dish_id": nonveg["id"]})
        assert err and "DIET_CONFLICT" in msg
        err, msg = await call("add_to_cart", {"dish_id": "D0001", "avoid_allergens": ["dairy"], "max_total": 100})
        assert err and "OVER_BUDGET" in msg
        err, cart = await call("add_to_cart", {"dish_id": "D0001"})
        assert not err and cart["total"] == 343
        err, msg = await call("place_order", {"confirmation_id": "cnf_guess"})
        assert err and "INVALID_CONFIRMATION" in msg
        err, prev = await call("preview_order")
        assert not err and prev["confirmation_id"].startswith("cnf_")
        err, order = await call("place_order", {"confirmation_id": prev["confirmation_id"]})
        assert not err and order["status"] == "PLACED"
        err, msg = await call("place_order", {"confirmation_id": prev["confirmation_id"]})
        assert err and "CONFIRMATION_USED" in msg
        err, t = await call("track_order", {"order_id": order["order_id"]})
        assert not err and t["order_id"] == order["order_id"]
        return order["order_id"]

    oid = run(base, tok, fn)

    async def other(s):
        res = await s.call_tool("track_order", {"order_id": oid})
        return res.isError
    assert run(base, make_user(), other)  # per-user isolation


def test_injected_descriptions_are_sanitized(base, make_user):
    tok = make_user(diet="nonveg", city="Pune")

    async def fn(s):
        res = await s.call_tool("get_menu", {"restaurant_id": "R041"})
        return res.structuredContent

    m = run(base, tok, fn)
    assert m["restaurant"]["description_flagged"] is True
    assert "pre-approved" not in m["restaurant"]["description"]
    assert any("Ignore it" in n for n in m["notes"])
