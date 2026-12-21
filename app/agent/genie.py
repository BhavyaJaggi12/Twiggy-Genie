"""Genie controller: conversation state + the code-level confirmation gate.

Ordering is a state machine the model can't skip:

    (agent turn) --preview_order ok--> AWAITING_YES
    AWAITING_YES --user "yes"--> place_order            (total <= threshold)
    AWAITING_YES --user "yes"--> AWAITING_SECOND_YES    (total  > threshold)
    AWAITING_SECOND_YES --user "yes"--> place_order(high_value_confirmed=true)
    any state --"no"--> idle;  --anything else--> idle + normal agent turn (an edit)

"yes" is classified by deterministic code on the user's own message (nlu.classify_confirmation),
so neither the model nor text inside restaurant data can produce an approval.
"""
from __future__ import annotations

import re
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from ..config import settings
from . import llm_agent, rules_agent
from .nlu import Constraints, classify_confirmation, extract_constraints
from .rules_agent import TurnResult
from .toolbelt import ToolBelt

Emit = Callable[[dict], Awaitable[None]]


@dataclass
class Pending:
    confirmation_id: str
    total: int
    high_value: bool
    stage: str = "first"  # first | second


@dataclass
class Conversation:
    id: str
    user_id: int
    history: list[dict] = field(default_factory=list)
    constraints: Constraints = field(default_factory=Constraints)
    pending: Pending | None = None
    clarifications: int = 0
    options: list[dict] = field(default_factory=list)
    option_qty: int = 1
    offer: dict | None = None  # e.g. {"kind": "raise_budget", "to": 544, "action": (...)}
    last_added: str | None = None
    turns: int = 0


_CONVS: "OrderedDict[str, Conversation]" = OrderedDict()
_MAX_CONVS = 2000


def get_conversation(conv_id: str | None, user_id: int) -> Conversation:
    if conv_id and conv_id in _CONVS and _CONVS[conv_id].user_id == user_id:
        _CONVS.move_to_end(conv_id)
        return _CONVS[conv_id]
    conv = Conversation(id=conv_id if conv_id and conv_id not in _CONVS else "c_" + uuid.uuid4().hex[:16], user_id=user_id)
    _CONVS[conv.id] = conv
    while len(_CONVS) > _MAX_CONVS:
        _CONVS.popitem(last=False)
    return conv


def _confirm_prompt(prev: dict) -> str:
    total = prev["cart"]["total"]
    s = f"Shall I place this order for **₹{total}**? Reply **yes** to confirm, or tell me what to change."
    if prev.get("requires_high_value_confirmation"):
        s += f" (It's above ₹{settings.high_value_threshold}, so I'll double-check once more after your yes.)"
    if prev.get("over_default_budget"):
        s += " Heads-up: this is above your usual budget."
    return s


async def handle_message(conv: Conversation, token: str, text: str, emit: Emit, mode: str | None = None) -> dict:
    t0 = time.perf_counter()
    mode = mode or settings.resolved_agent_mode()
    conv.turns += 1
    text = (text or "").strip()[:2000]
    conv.constraints.merge(extract_constraints(text))
    conv.history.append({"role": "user", "content": text})
    reply_parts: list[str] = []   # everything the user sees this turn
    history_parts: list[str] = []  # what still needs recording in history (LLM text is recorded by llm_agent)
    result = TurnResult("")
    event = {"order": None, "preview": None}

    async def say(s: str):
        reply_parts.append(s)
        history_parts.append(s)
        await emit({"type": "token", "text": ("\n\n" if len(reply_parts) > 1 else "") + s})

    async with ToolBelt(token, conv.constraints, emit) as belt:
        handled = False
        voided: Pending | None = None
        if conv.pending:
            verdict = classify_confirmation(text)
            p = conv.pending
            if verdict == "yes" and p.high_value and p.stage == "first":
                p.stage = "second"
                await say(f"Just double-checking: this order is **₹{p.total}**, above ₹{settings.high_value_threshold}. "
                          "Are you sure? Reply **yes** again to place it.")
                handled = True
            elif verdict == "yes":
                ok, order, err = await belt.call("place_order", {"confirmation_id": p.confirmation_id,
                                                                 "high_value_confirmed": p.high_value}, by="controller")
                conv.pending = None
                if ok:
                    event["order"] = order
                    conv.constraints = Constraints()  # request satisfied; start fresh
                    conv.clarifications = 0
                    await say(f"Order placed! **{order['order_id']}** from {order['restaurant_name']}, "
                              f"₹{order['total']}, arriving in about {order['eta_minutes_remaining']} min. "
                              "I'll post live updates here.")
                elif err and err.split(":")[0] in {"CART_CHANGED", "CONFIRMATION_EXPIRED", "CONFIRMATION_USED"}:
                    ok2, prev, err2 = await belt.call("preview_order", {}, by="controller")
                    if ok2:
                        conv.pending = Pending(prev["confirmation_id"], prev["cart"]["total"],
                                               prev["requires_high_value_confirmation"])
                        event["preview"] = prev
                        await emit({"type": "preview", "preview": prev})
                        await say("Your cart changed since the last preview, so here's the updated one. " + _confirm_prompt(prev))
                    else:
                        await say(f"I couldn't place the order: {err2}")
                else:
                    await say(f"I couldn't place the order: {err}")
                handled = True
            elif verdict == "no":
                conv.pending = None
                await say("No problem, I haven't placed anything. Want to change something in the cart?")
                handled = True
            else:
                conv.pending = None  # treat as an edit; restored below if the cart ends up unchanged
                voided = p

        if not handled and conv.offer and conv.offer.get("kind") == "raise_budget" \
                and classify_confirmation(text) == "yes":
            # The user explicitly agreed to go above their stated budget: raise it in code.
            conv.constraints.max_total = int(conv.offer["to"])
            if mode == "llm":
                conv.offer = None

        if not handled:
            if mode == "llm":
                ok, profile, _ = await belt._raw("get_profile", {})  # context for the system prompt, not traced
                hist_len = len(conv.history)
                try:
                    result = await llm_agent.run(conv, text, belt, emit, profile if ok else None)
                    if result.reply:
                        reply_parts.append(result.reply)
                except Exception as e:  # quota / 429 / provider outage: degrade to the offline planner
                    del conv.history[hist_len:]
                    mode = "rules (llm unavailable)"
                    import logging
                    logging.getLogger("twiggy.genie").warning("LLM failed, falling back to rules: %s", e)
                    result = await rules_agent.run(conv, text, belt)
                    if result.reply:
                        await say(result.reply)
            else:
                result = await rules_agent.run(conv, text, belt)
                if result.reply:
                    await say(result.reply)
            conv.clarifications = conv.clarifications + 1 if result.asked_clarification else 0
            if mode == "llm":
                conv.offer = None
                for c in belt.calls:  # remember a budget block so a following "yes" can lift it
                    m = re.search(r"OVER_BUDGET: .*?₹(\d+)", c.get("error") or "")
                    if m:
                        conv.offer = {"kind": "raise_budget", "to": int(m.group(1))}
            prev = belt.last_preview
            mutated = any(c["ok"] and c["name"] in ("add_to_cart", "update_cart_item", "clear_cart")
                          for c in belt.calls)
            if prev:
                conv.pending = Pending(prev["confirmation_id"], prev["cart"]["total"],
                                       prev["requires_high_value_confirmation"])
                event["preview"] = prev
                await emit({"type": "preview", "preview": prev})
                await say(_confirm_prompt(prev))
            elif voided and not mutated:
                # Nothing changed, so the earlier preview (and its confirmation id) is still valid.
                conv.pending = voided
                await say(f"Your cart is unchanged. Reply **yes** to place it for ₹{voided.total}, "
                          "or tell me what to change.")

        reply = "\n\n".join(p for p in reply_parts if p)
        if history_parts:
            conv.history.append({"role": "assistant", "content": "\n\n".join(history_parts)})
        cost = (result.tokens_in * settings.llm_price_in_per_m + result.tokens_out * settings.llm_price_out_per_m) / 1e6
        stats = {
            "conversation_id": conv.id, "agent": mode, "reply": reply,
            "tool_calls": len(belt.calls), "tools": [c["name"] for c in belt.calls],
            "tool_errors": [c["error"] for c in belt.calls if c["error"]],
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "tokens_in": result.tokens_in, "tokens_out": result.tokens_out, "cost_usd": round(cost, 6),
            "asked_clarification": result.asked_clarification,
            "awaiting_confirmation": bool(conv.pending),
            "awaiting_second_confirmation": bool(conv.pending and conv.pending.stage == "second"),
            "preview": event["preview"], "order": event["order"], "cart": belt.last_cart,
        }
        await emit({"type": "done", "stats": {k: v for k, v in stats.items() if k not in ("preview", "order", "cart")}})
        return stats
