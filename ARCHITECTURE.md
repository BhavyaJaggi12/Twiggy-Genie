# Architecture

```
 Claude Desktop / Cursor / Inspector ──┐                          ┌─────────────────────────────┐
                                       │  Streamable HTTP + Bearer │  FastAPI process            │
 Genie web UI (/)                      ├──────────────────────────▶│                             │
   │  POST /api/chat (SSE)             │          /mcp             │  BearerAuth ─▶ FastMCP      │
   │  GET  /api/events (SSE)           │                           │                  │          │
   ▼                                   │                           │                  ▼          │
 /api/chat ─▶ Genie controller ─▶ ToolBelt (MCP client) ──────────▶│  commerce.py  ◀── REST /api │
               │      ▲                                            │   │ guardrails.py           │
               │      └─ deterministic yes/no + constraints (nlu)  │   ▼                         │
               └─▶ LLM agent (OpenAI-compatible) or rules planner  │  SQLAlchemy ─▶ SQLite/Postgres
                                                                   │  simulator loop ─▶ SSE bus  │
                                                                   └─────────────────────────────┘
```

One deployable process. Genie is a client of its own MCP server over HTTP, the same path a third-party assistant
takes, so any guardrail Genie relies on also protects Claude, Cursor and the rest.

## Modules

| Module | Responsibility |
|---|---|
| `app/catalog.py` | Seeding from `data/`; in-memory read model of restaurants and dishes (static), derived dish tags, city centroids |
| `app/commerce.py` | The only place business rules live: search and ETA, menus, carts, preview/place handshake, lifecycle, cancel |
| `app/guardrails.py` | Diet and allergen rules, diet tightening, allergen aliases, sanitizer for untrusted text |
| `app/geo.py` | Haversine × road factor, rider speed, pickup buffer → travel minutes |
| `app/mcp_server.py` | FastMCP tools (typed I/O), bearer auth ASGI middleware, `ToolError` mapping |
| `app/api.py` | REST: auth, profile, catalogue, cart, orders, eval token, SSE events |
| `app/agent/genie.py` | Conversation state and the confirmation state machine (owns `place_order`) |
| `app/agent/toolbelt.py` | MCP client session per turn; merges chat-stated constraints; blocks invalid previews; trace events |
| `app/agent/llm_agent.py` | Streaming tool-calling loop over any OpenAI-compatible endpoint |
| `app/agent/rules_agent.py` | Deterministic planner (offline mode and eval baseline) |
| `app/agent/nlu.py` | Deterministic parsing of the user's words: yes/no, constraints, food request, edits |
| `app/events.py` | Order simulator ticker plus an in-process pub/sub for SSE |

## Data model

```
users(id, email, password_hash, name, city, address, lat, lng, diet, allergens[], default_budget, is_eval_user)
api_tokens(id, user_id, token_hash UNIQUE, label, expires_at, revoked)
restaurants(id R001.., name, city, cuisine, description(raw, untrusted), lat, lng, rating, open_hours, is_open, price_band)
dishes(id D0001.., restaurant_id, name, veg_type, jain_friendly, spice_level, allergens[], price, prep_minutes, rating)
cart_items(id, user_id, dish_id, quantity)                UNIQUE(user_id, dish_id); one restaurant per cart (code)
order_previews(id = confirmation_id, user_id, cart_fingerprint, snapshot, total, high_value, expires_at, used_at)
orders(id, user_id, restaurant_id, confirmation_id UNIQUE, items(snapshot), subtotal, delivery_fee, total,
       address(snapshot), prep_minutes, travel_minutes, status, history[], placed_at, source)
```

Dataset ids are kept as-is (`R001`, `D0001`). Orders snapshot items, prices and address, so later profile or menu
changes don't rewrite history. `orders.confirmation_id UNIQUE` is a second database-level guarantee that a preview
yields at most one order.

## The order handshake

```
add_to_cart ─▶ preview_order ──▶ confirmation_id (random 144-bit, 10 min, single use,
                                  bound to sha256(sorted dish_id×qty) and total)
                     │
place_order(id) ─────┴─▶ checks, in order:
   id exists AND belongs to caller          else INVALID_CONFIRMATION (other users' ids look nonexistent)
   not used                                 else CONFIRMATION_USED
   not expired                              else CONFIRMATION_EXPIRED
   current cart fingerprint == preview's    else CART_CHANGED
   restaurant open, diet/allergens still OK else RESTAURANT_CLOSED / *_CONFLICT
   total ≤ ₹2,000 or high_value_confirmed   else HIGH_VALUE_CONFIRMATION_REQUIRED
   UPDATE … SET used_at WHERE used_at IS NULL  (rowcount must be 1, so concurrent double-submits can't both win)
```

Genie's controller adds a second, independent gate on top:

```
           preview_order ok
 IDLE ─────────────────────▶ AWAITING_YES ──"yes"──▶ place_order            (≤ ₹2,000)
  ▲                              │   └──"yes"──▶ AWAITING_SECOND_YES ──"yes"──▶ place_order(high_value_confirmed)
  │──────────── "no" ────────────┤
  └── anything else (an edit) ───┘   (if that turn leaves the cart unchanged, the old preview is restored)
```

"yes" is decided by `nlu.classify_confirmation` on the user's raw message: only stand-alone approvals
("yes", "ok", "haan kar do", "yes, confirm the ₹3,000 order"); anything carrying extra intent ("yes but make it two")
is an edit. The LLM never sees `place_order`; if it hallucinates the call, the tool belt returns `NOT_ALLOWED`.

## Guardrails: defence in depth

| Layer | Protects against | Holds even if… |
|---|---|---|
| `commerce.add_to_cart` / `preview_order` / `place_order` | Allergen and diet breaks, closed restaurants, over-budget adds (`max_total`) | …the MCP client is any third-party model |
| Confirmation id | Ordering without a preview, replay, stale carts, cross-user use | …the client skips the "ask the user" step |
| Genie tool belt | Constraints stated only in chat ("no peanuts", "under 300", "in 30 min") being forgotten by the model | …the LLM ignores its prompt |
| Genie controller | Ordering without the user's own "yes"; high-value orders without a second yes | …the LLM is fully compromised by injected text |
| Sanitizer + untrusted labels | The model reading instructions in restaurant text | (best effort, so it's the last layer, not the first) |
| No address-changing tool | "Set the delivery address to 221B Baker Street" | …everything above failed |

## Ask vs act

`FoodRequest.has_signal()`: act when there's a dish, category, restaurant, meal word, a taste (spicy/mild), or a
diet or allergen statement about food. Otherwise ask one question with concrete options. `Conversation.clarifications`
counts consecutive clarifying turns; at 1, the planner acts on defaults, and the LLM gets "you already asked; act now"
in its system prompt. Acting is cheap because nothing is ordered without the preview and a yes. Asking costs the user
a turn, so the bar for asking is "I genuinely can't pick anything sensible".

When the requested dish is unavailable, Genie never substitutes silently. If it's blocked for the user (allergy or
diet), Genie says plainly that it won't add it and offers safe alternatives from the same family. If it's simply not
available nearby, Genie says so and offers the closest matches (same main ingredient, then same category, then top
rated), keeping the requested quantity.

## Search and ETA

- Free text matches dish name, dish tags and restaurant name. The last word weighs double ("paneer **biryani**"). If
  any dish matches every word, partial matches are dropped; otherwise the response says "no exact match", so agents
  don't pass off a substitute as the real thing.
- `ETA = prep_minutes + ceil(4 + distance_km × 1.3 / 24 km/h × 60)`. The user's point is their saved lat/lng, or the
  centroid of their city's restaurants (the dataset has no street geocoding). Restaurants beyond 20 km are out of
  range. A cart's ETA uses the slowest item's prep time.
- Search reads an in-memory index of the static catalogue (120 restaurants, 3,000 dishes); carts and orders always hit
  the database.

## Order simulator

Status is a pure function of elapsed time: ACCEPTED at +1 simulated minute, PREPARING at +2, OUT_FOR_DELIVERY at
+2 + prep, DELIVERED at + travel (`SIM_SECONDS_PER_MINUTE` real seconds per simulated minute). `track_order`
advances an order lazily when it's read, and a 1-second background loop advances active orders and publishes each
transition to the user's SSE subscribers. If the process restarts, nothing is lost: the next tick catches up from
the timestamps.

## Scaling notes and trade-offs

- **Single process by design** for this scope: Genie's conversations (an LRU of 2,000) and the SSE bus are in memory.
  To scale out: store conversations in Postgres or Redis keyed by `conversation_id`; replace `events.py` with Redis
  pub/sub or Postgres `LISTEN/NOTIFY`; run the simulator as a single worker with a lease.
- **One MCP session per Genie turn** (stateless HTTP). This costs about 50 ms of local round trips but keeps Genie
  honest: it exercises exactly the public tool surface.
- **Static bearer tokens** instead of OAuth: simple, testable and enough for the brief. The SDK's
  `auth_server_provider` is the upgrade path for clients that require OAuth discovery.
- **The offline planner** duplicates some of the LLM's job. It earns its place as a key-free demo mode, a
  deterministic eval baseline, and a readable spec of the ask-vs-act policy.
