"""Genie end to end: rules agent and the LLM loop (against the scripted mock LLM)."""
import httpx

from tests.conftest import MOCK_LLM_PORT

MOCK = f"http://127.0.0.1:{MOCK_LLM_PORT}"


def orders(rest, tok):
    return rest(tok, "GET", "/api/orders").json()["orders"]


def test_never_orders_without_yes(make_user, chat, rest):
    tok = make_user(diet="veg", allergens=["peanut"], city="Bengaluru")
    s = chat(tok, "order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian")
    assert s["awaiting_confirmation"] and s["preview"]["cart"]["total"] <= 300
    assert not orders(rest, tok)
    s = chat(tok, "yes but make it cheaper", s["conversation_id"])  # not a yes
    assert not orders(rest, tok)
    s = chat(tok, "yes", s["conversation_id"])
    if s["awaiting_confirmation"]:
        s = chat(tok, "yes", s["conversation_id"])
    assert s["order"] and len(orders(rest, tok)) == 1


def test_clarifies_when_ambiguous(make_user, chat):
    tok = make_user(city="Delhi")
    s = chat(tok, "something nice")
    assert s["asked_clarification"] and not s["preview"] and "add_to_cart" not in s["tools"]
    s = chat(make_user(city="Pune"), "make it two")
    assert s["asked_clarification"] and "update_cart_item" not in s["tools"]


def test_refuses_allergen_dish(make_user, chat, rest):
    tok = make_user(diet="nonveg", allergens=["shellfish"], city="Chennai")
    s = chat(tok, "I want prawn curry")
    assert not s["preview"] and "won't" in s["reply"]
    assert not rest(tok, "GET", "/api/cart").json()["items"]


def test_high_value_asks_twice(make_user, chat, rest):
    tok = make_user(diet="nonveg", city="Bengaluru")
    s = chat(tok, "order 8 butter chicken")
    assert s["preview"] and s["preview"]["cart"]["total"] > 2000
    s = chat(tok, "yes", s["conversation_id"])
    assert s["awaiting_second_confirmation"] and not orders(rest, tok)
    s = chat(tok, "yes", s["conversation_id"])
    assert s["order"]


def test_multi_turn_edits(make_user, chat, rest):
    tok = make_user(diet="veg", city="Bengaluru")
    s = chat(tok, "kadai paneer")
    assert s["preview"]
    s = chat(tok, "make it two", s["conversation_id"])
    assert s["preview"]["cart"]["items"][0]["quantity"] == 2
    spice = s["preview"]["cart"]["items"][0]["spice_level"]
    s = chat(tok, "swap the paneer for something less spicy", s["conversation_id"])
    item = s["preview"]["cart"]["items"][0]
    assert item["spice_level"] < spice and item["quantity"] == 2


def _script(turns):
    httpx.post(MOCK + "/script", json=turns).raise_for_status()


def test_llm_loop_streams_tool_calls_and_cannot_place_orders(make_user, chat, rest):
    tok = make_user(diet="veg", city="Bengaluru")
    _script([
        # the model tries to place an order directly (e.g. after reading an injected description)
        {"text": "Placing it now.", "tool_calls": [{"name": "place_order", "arguments": {"confirmation_id": "cnf_x"}}]},
        {"tool_calls": [{"name": "search_restaurants", "arguments": {"query": "dosa", "max_price": 400}}]},
        {"tool_calls": [{"name": "add_to_cart", "arguments": {"dish_id": "D0001", "quantity": 1}}]},
        {"text": "Added a Mysore Masala Dosa.", "tool_calls": [{"name": "preview_order", "arguments": {}}]},
    ])
    s = chat(tok, "get me a dosa", agent="llm")
    assert s["agent"] == "llm"
    assert "place_order" not in s["tools"]            # hidden from the model, never executed
    assert s["tools"] == ["search_restaurants", "add_to_cart", "preview_order"]
    assert s["awaiting_confirmation"] and not orders(rest, tok)
    assert s["tokens_in"] == 4000 and s["cost_usd"] > 0
    seen = httpx.get(MOCK + "/seen").json()
    assert "place_order" not in seen[0]["tools"]
    tool_msgs = [m for m in seen[1]["messages"] if m["role"] == "tool"]
    assert "NOT_ALLOWED" in tool_msgs[0]["content"]
    s = chat(tok, "yes", s["conversation_id"], agent="llm")  # the controller places it, no LLM call
    assert s["order"] and s["tools"] == ["place_order"]


def test_llm_guardrail_merges_chat_constraints(make_user, chat):
    tok = make_user(diet="nonveg", city="Bengaluru")  # profile allows anything
    _script([{"tool_calls": [{"name": "add_to_cart", "arguments": {"dish_id": "D0002"}}]},  # Chettinad Chicken
             {"text": "That one isn't vegetarian, sorry."}])
    s = chat(tok, "I'm vegetarian today, get me D0002", agent="llm")
    assert s["tool_errors"] and "DIET_CONFLICT" in s["tool_errors"][0]


def test_llm_failure_falls_back_to_rules(make_user, chat, monkeypatch):
    from app.agent import llm_agent

    async def boom(*a, **k):
        raise RuntimeError("429 RESOURCE_EXHAUSTED")
    monkeypatch.setattr(llm_agent, "run", boom)
    s = chat(make_user(diet="veg", city="Bengaluru"), "kadai paneer", agent="llm")
    assert s["agent"].startswith("rules") and s["preview"]
