"""Offline Genie planner: deterministic, no LLM, same MCP tools.

Used when no LLM key is configured, as an eval baseline, and as a reference for
how the ask-vs-act policy is meant to behave.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..config import settings
from .nlu import (
    classify_confirmation, defers_choice, extract_constraints, parse_food_request, parse_quantity_edit, parse_remove, parse_swap,
)


@dataclass
class TurnResult:
    reply: str
    asked_clarification: bool = False
    tokens_in: int = 0
    tokens_out: int = 0


CLARIFY = ("Happy to help! What are you in the mood for: biryani, South Indian, Chinese, a North Indian curry, "
           "street food, or something light? A rough budget helps too.")


def _words(s: str) -> set[str]:
    return {w.rstrip("s") for w in re.findall(r"[a-z]+", s.lower())}


def _fmt_dish(d: dict, rest: str | None = None) -> str:
    s = f"**{d['name']}**"
    if rest:
        s += f" from {rest}"
    s += f" (₹{d['price']}, spice {d['spice_level']}/5"
    if d.get("delivery_eta_minutes"):
        s += f", ~{d['delivery_eta_minutes']} min"
    return s + ")"


async def run(conv, text: str, belt) -> TurnResult:
    low = text.lower().strip()
    msg_c = extract_constraints(text)
    fr = parse_food_request(text)

    # ---- order tracking / cancellation
    if re.search(r"\b(track|status|where('s| is)? my)\b", low) and re.search(r"\b(order|food)\b", low):
        ok, o, err = await belt.call("track_order", {})
        if not ok:
            return TurnResult("You don't have any orders yet.")
        return TurnResult(f"Order {o['order_id']} from {o['restaurant_name']} is **{o['status'].replace('_', ' ').lower()}**"
                          + (f", about {o['eta_minutes_remaining']} min to go." if o['eta_minutes_remaining'] else "."))
    if re.search(r"\bcancel\b", low) and re.search(r"\border\b", low):
        ok, o, err = await belt.call("track_order", {})
        if not ok:
            return TurnResult("There's no order to cancel.")
        ok, o2, err = await belt.call("cancel_order", {"order_id": o["order_id"]})
        return TurnResult(f"Cancelled order {o['order_id']}." if ok else f"I couldn't cancel it: {err}")

    # ---- the user's usual
    if re.search(r"\b(my usual|the usual|same as last time|repeat (my )?(last )?order|reorder)\b", low):
        ok, prof, _ = await belt.call("get_profile", {})
        usual = prof and prof.get("usual")
        if not usual:
            return TurnResult("I don't have a past order to repeat yet. What would you like today?", asked_clarification=True)
        first = True
        for fav in usual["favourite_dishes"][:2]:
            ok, _, err = await belt.call("add_to_cart", {"dish_id": fav["dish_id"], "quantity": 1, "replace_cart": first})
            first = False
        ok, prev, err = await belt.call("preview_order", {})
        if not ok:
            return TurnResult(f"I tried to set up your usual from {usual['restaurant_name']}, but: {err}")
        return TurnResult(f"Your usual from {usual['restaurant_name']}:")

    ok, cart, _ = await belt.call("view_cart", {})
    lines = cart["items"] if ok else []

    # ---- a yes to an offer we made last turn (e.g. going over the stated budget)
    offer_, conv.offer = conv.offer, None
    if offer_ and classify_confirmation(text) == "yes" and offer_.get("action"):
        kind, dish_id, q = offer_["action"]
        if kind == "set_qty":
            ok, _, err = await belt.call("update_cart_item", {"dish_id": dish_id, "quantity": q})
            ok, _, err = await belt.call("preview_order", {}) if ok else (ok, None, err)
            return TurnResult(f"Done, quantity set to {q}." if ok else f"Couldn't do that: {err}")
    if offer_ and classify_confirmation(text) == "no":
        return TurnResult("Okay, I've left the cart as it was.")

    # ---- pick from options offered last turn ("the first one", "2", or just "yes" = the top one)
    if conv.options and not fr.has_signal(msg_c):
        m = re.search(r"\b(first|second|third|1st|2nd|3rd|1|2|3)\b", low)
        idx = None
        if m:
            idx = {"first": 0, "1st": 0, "1": 0, "second": 1, "2nd": 1, "2": 1, "third": 2, "3rd": 2, "3": 2}[m.group(1)]
        elif classify_confirmation(text) == "yes" or defers_choice(text):
            idx = 0
        if idx is not None and idx < len(conv.options):
            pick, q = conv.options[idx], conv.option_qty or 1
            conv.options = []
            return await _add_and_preview(conv, belt, pick, msg_c.quantity or q, lines, intro="Going with")

    # ---- edits to the existing cart
    qty, swap, rem = parse_quantity_edit(text), parse_swap(text), parse_remove(text)
    if not (qty or swap or rem) and lines and not fr.has_signal(msg_c) and re.search(
            r"\b(cheaper|less expensive|less spicy|milder|not so spicy|spicier|more spicy)\b", low):
        swap = (lines[-1]["name"], low)  # "make it cheaper" -> swap the last item
    if qty or swap or rem:
        if not lines:
            return TurnResult("Your cart is empty right now, so I'm not sure what to change. What would you like to order?",
                              asked_clarification=True)
        if qty:
            target = lines[0] if len(lines) == 1 else next((l for l in lines if l["dish_id"] == conv.last_added), None)
            if not target:
                names = ", ".join(l["name"] for l in lines)
                return TurnResult(f"Which one should I make {qty}: {names}?", asked_clarification=True)
            new_total = cart["total"] - target["line_total"] + target["unit_price"] * qty
            cap = conv.constraints.max_total
            if cap and new_total > cap:
                conv.offer = {"kind": "raise_budget", "to": new_total, "action": ("set_qty", target["dish_id"], qty)}
                return TurnResult(f"{qty} × {target['name']} comes to ₹{new_total}, above the ₹{cap} you asked for. "
                                  "Should I go ahead anyway?", asked_clarification=True)
            ok, _, err = await belt.call("update_cart_item", {"dish_id": target["dish_id"], "quantity": qty})
            if not ok:
                return TurnResult(f"Couldn't change that: {err}")
            ok, _, err = await belt.call("preview_order", {})
            return TurnResult(f"Done, {qty} × {target['name']}." if ok else f"Updated, but I can't preview it: {err}")
        if rem:
            target = max(lines, key=lambda l: len(_words(rem) & _words(l["name"])))
            if not _words(rem) & _words(target["name"]):
                return TurnResult(f"I couldn't find '{rem}' in your cart.")
            await belt.call("update_cart_item", {"dish_id": target["dish_id"], "quantity": 0})
            if len(lines) > 1:
                await belt.call("preview_order", {})
            return TurnResult(f"Removed {target['name']}.")
        if swap:
            what, into = swap
            target = max(lines, key=lambda l: len(_words(what) & _words(l["name"])))
            if not _words(what) & _words(target["name"]):
                target = lines[0] if len(lines) == 1 else None
            if not target:
                return TurnResult(f"Which item should I swap: {', '.join(l['name'] for l in lines)}?", asked_clarification=True)
            ok, menu, err = await belt.call("get_menu", {"restaurant_id": cart["restaurant"]["id"], "only_allowed": True})
            cands = [d for d in (menu or {}).get("dishes", []) if d["id"] != target["dish_id"]]
            if re.search(r"less spicy|mild|not spicy|non spicy", into):
                cands = [d for d in cands if d["spice_level"] < target["spice_level"]]
                cands.sort(key=lambda d: (d["spice_level"], -d["rating"]))
            elif re.search(r"cheaper|less expensive", into):
                cands = [d for d in cands if d["price"] < target["unit_price"]]
                cands.sort(key=lambda d: (-d["rating"], d["price"]))
            elif re.search(r"spicier|more spicy", into):
                cands = [d for d in cands if d["spice_level"] > target["spice_level"]]
                cands.sort(key=lambda d: (-d["spice_level"], -d["rating"]))
            else:
                want = _words(into)
                cands.sort(key=lambda d: (-len(want & _words(d["name"])), -d["rating"]))
            if msg_c.max_total or conv.constraints.max_total:
                cap = conv.constraints.max_total
                cands = [d for d in cands if d["price"] * target["quantity"] <= cap] if cap else cands
            if not cands:
                return TurnResult(f"I couldn't find a suitable swap for {target['name']} at {cart['restaurant']['name']}.")
            new = cands[0]
            await belt.call("update_cart_item", {"dish_id": target["dish_id"], "quantity": 0})
            ok, _, err = await belt.call("add_to_cart", {"dish_id": new["id"], "quantity": target["quantity"]})
            if not ok:
                return TurnResult(f"Couldn't swap: {err}")
            conv.last_added = new["id"]
            await belt.call("preview_order", {})
            return TurnResult(f"Swapped {target['name']} (spice {target['spice_level']}) for {_fmt_dish(new)}.")

    # ---- new food request: ask or act?
    if not fr.has_signal(msg_c):
        if conv.clarifications >= 1:
            fr.meal_word = True  # we already asked once: act on sensible defaults instead of asking again
        else:
            return TurnResult(CLARIFY, asked_clarification=True)

    args: dict = {"limit": 6}
    if fr.dishes:
        args["query"] = fr.dishes[0]
    elif len(fr.tags) > 1:
        args["query"] = " ".join(fr.tags)
    elif fr.tags:
        args["tag"] = fr.tags[0]
    if fr.restaurant:
        args["restaurant_name"] = fr.restaurant
        args["sort_by"] = "rating"
    if msg_c.spice == "spicy":
        args["min_spice"] = 4
    elif msg_c.spice == "mild":
        args["max_spice"] = 2
    qty = msg_c.quantity or conv.constraints.quantity or 1  # quantity survives a clarifying turn
    if conv.constraints.max_total:
        args["max_price"] = max(1, (conv.constraints.max_total - settings.delivery_fee) // qty)

    ok, res, err = await belt.call("search_restaurants", args)
    if not ok:
        return TurnResult(f"Search failed: {err}")
    picks = [(h["restaurant"], d) for h in res["results"] for d in h["matching_dishes"]]
    hidden = any("hidden because they conflict" in n for n in res["notes"])
    inexact = any(n.startswith("No exact match") for n in res["notes"])
    what = (fr.dishes[0] if fr.dishes else " ".join(fr.tags)).lower() or "anything"

    def offer(lead: str, opts: list, q: int) -> TurnResult:
        conv.options, conv.option_qty = [d for _, d in opts], q
        if not opts:
            return TurnResult(lead + " Nothing nearby fits right now. Want me to relax the budget or delivery time?",
                              asked_clarification=True)
        qty_txt = f" ({q} each)" if q > 1 else ""
        listing = "\n".join(f"{i + 1}. {_fmt_dish(d, r['name'])}" for i, (r, d) in enumerate(opts))
        return TurnResult(f"{lead} Here are some options{qty_txt}:\n{listing}\nShould I add one of these?",
                          asked_clarification=True)

    def top3(items):
        seen, out = set(), []
        for r, d in items:
            if r["id"] not in seen:
                seen.add(r["id"]); out.append((r, d))
        return out[:3]

    if hidden and (not picks or inexact):
        # The exact dish exists but is unsafe for this user: refuse, then offer safe alternatives.
        allergens = sorted(set(res.get("applied_filters", {}).get("avoid_allergens") or []))
        why = f"your allergies ({', '.join(allergens)})" if allergens else "your diet"
        lead = f"I won't add {what}: it conflicts with {why}."
        if not picks:  # related safe dishes first (a dessert for a dessert), then anything well rated
            alt = {k: v for k, v in args.items() if k not in ("query", "tag", "restaurant_name")}
            for rq in related_queries(fr):
                ok2, res2, _ = await belt.call("search_restaurants", {**alt, **rq, "limit": 3})
                picks = [(h["restaurant"], d) for h in (res2 or {}).get("results", []) for d in h["matching_dishes"]]
                if picks:
                    break
        return offer(lead, top3(picks), qty)

    if fr.restaurant and not picks:
        alt = {k: v for k, v in args.items() if k not in ("query", "tag", "restaurant_name")}
        ok2, res2, _ = await belt.call("search_restaurants", {**alt, "limit": 3, "sort_by": "rating"})
        picks = [(h["restaurant"], d) for h in (res2 or {}).get("results", []) for d in h["matching_dishes"]]
        return offer(f"I couldn't find a restaurant called “{fr.restaurant.title()}” that delivers to you.",
                     top3(picks), qty)

    if not picks:
        alt = {k: v for k, v in args.items() if k not in ("query", "tag")}
        for rq in related_queries(fr):  # closest relatives first, then anything well rated
            ok2, res2, _ = await belt.call("search_restaurants", {**alt, **rq, "limit": 3})
            picks = [(h["restaurant"], d) for h in (res2 or {}).get("results", []) for d in h["matching_dishes"]]
            if picks:
                break
        cons = conv.constraints.summary()
        lead = (f"No {what} places deliver to you right now." if (fr.dishes or fr.tags) and cons == "none"
                else f"I couldn't find {what} that fits everything you asked for ({cons}).")
        return offer(lead, top3(picks), qty)

    if inexact and fr.dishes:
        return offer(f"{fr.dishes[0]} isn't available near you right now. The closest matches:", top3(picks), qty)

    if fr.wants_recommendation or fr.restaurant:
        picks.sort(key=lambda p: -p[1]["rating"])
    additive = bool(re.search(r"^(also|and|plus|add)\b|\balso\b", low))
    if additive and lines:  # stay in the same restaurant when adding to an existing cart
        same = [p for p in picks if p[0]["id"] == cart["restaurant"]["id"]]
        picks = same or picks
    rest, dish = picks[0]
    return await _add_and_preview(conv, belt, dish, qty, lines, rest_name=rest["name"], additive=additive)


def related_queries(fr) -> list[dict]:
    """Fallback searches when nothing matches: the dish's other words, then tags that share dishes."""
    from ..catalog import _TAGS
    out: list[dict] = []
    if fr.dishes:
        words = fr.dishes[0].lower().split()
        out += [{"query": w} for w in words[:-1] if len(w) > 3]
        base_tags = [tg for tg, names in _TAGS.items() if fr.dishes[0] in names]
        out += [{"tag": tg} for tg in base_tags if tg not in words]
    for tg in fr.tags:
        members = set(_TAGS.get(tg, []))
        rel = sorted((other for other in _TAGS if other != tg and members & set(_TAGS[other])),
                     key=lambda o: -len(members & set(_TAGS[o])))
        out += [{"tag": o} for o in rel[:3]]
    out.append({"sort_by": "rating"})
    return out


def belt_profile_allergens(res: dict) -> list[str]:
    return list(res.get("applied_filters", {}).get("avoid_allergens") or [])


async def _add_and_preview(conv, belt, dish: dict, qty: int, lines: list, rest_name: str | None = None,
                           intro: str = "I picked", additive: bool = False) -> TurnResult:
    replace = bool(lines) and not additive
    if replace:  # a new request starts a new cart; "also add ..." keeps it
        await belt.call("clear_cart", {})
    ok, cart, err = await belt.call("add_to_cart", {"dish_id": dish["id"], "quantity": qty,
                                                    "replace_cart": not additive})
    if not ok:
        return TurnResult(f"I couldn't add {dish['name']}: {err}")
    conv.last_added = dish["id"]
    conv.options = []
    ok, prev, err = await belt.call("preview_order", {})
    q = f"{qty} × " if qty > 1 else ""
    msg = f"{intro} {q}{_fmt_dish(dish, rest_name)}."
    if replace:
        msg += " (I started a fresh cart for this.)"
    if not ok:
        return TurnResult(msg + f" But I can't check out yet: {err}")
    return TurnResult(msg)
