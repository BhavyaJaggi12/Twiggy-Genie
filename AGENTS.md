# AGENTS.md: context for coding agents

Read this file first. It tells you what the repo is, where everything lives, which rules must not break, and what
work is left, so you don't need to scan the codebase. Open a source file only when a task needs it.

## What this repo is

A take-home build for "Twiggy Genie": ordering food from AI assistants over MCP (India AI Open, Round 2).
It is one FastAPI service with three parts:

1. **Twiggy Commerce API**: restaurants, menus, carts, orders and an order-status simulator, seeded from `data/`
   (120 restaurants, 3,000 dishes, 40 sample intents).
2. **Twiggy MCP server** at `/mcp`: Streamable HTTP with a bearer token per user. Built on the official MCP Python
   SDK, pinned to `mcp>=1.20,<2` because 2.x changed its API.
3. **Genie**: Twiggy's own chat agent and web UI at `/`. It calls its own `/mcp` over HTTP with the user's token,
   using either an LLM (any OpenAI-compatible endpoint, Gemini by default) or a deterministic offline planner.

Stack: Python 3.12, FastAPI, SQLAlchemy 2 (SQLite locally, Postgres via `DATABASE_URL`), vanilla JS frontend
with no build step, pytest.

## Status

The build is functionally complete. All 26 tests pass. The offline planner's eval results are recorded in the
README. **The work left is deployment and verification.** See "Remaining tasks" at the bottom.

## Commands

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --reload                # http://localhost:8000; DB auto-created + seeded on startup
pytest -q                                    # 27 tests; starts a real server + a mock LLM on free ports
python evals/run_evals.py                    # offline planner, 40 intents, local temp DB
python evals/run_evals.py --intents evals/heldout_intents.json --tag heldout
LLM_API_KEY=... python evals/run_evals.py --agent llm            # LLM agent eval (not run yet)
python evals/run_evals.py --base-url https://<app>.onrender.com --agent llm
```

Demo logins are seeded at startup. Each one uses the password `twiggy-demo-123`:

| Email | Profile |
|---|---|
| `demo.veg@twiggy.dev` | Bengaluru, veg, peanut allergy |
| `demo.jain@twiggy.dev` | Mumbai, Jain, gluten allergy |
| `demo.nonveg@twiggy.dev` | Chennai, non-veg, shellfish allergy |

## File map (what each file does)

```
app/
  main.py         ASGI entry. Routes /mcp to the MCP app (no redirect); everything else goes to FastAPI.
                  The lifespan seeds the DB and demo users, starts the order simulator, and runs the MCP session manager.
  config.py       All environment settings (frozen dataclass). Normalizes postgres:// URLs to postgresql+psycopg://.
  db.py           SQLAlchemy models: User, ApiToken, Restaurant, Dish, CartItem, OrderPreview, Order.
  catalog.py      Seeds from data/. In-memory read index of the static catalog. Dish tags. City centroids. Demo users.
  commerce.py     ALL business rules: search + ETA, menu, cart, preview_order/place_order handshake,
                  order lifecycle, cancel. CommerceError(code, message).
  guardrails.py   Diet and allergen checks, stricter_diet, allergen aliases, sanitize_untrusted (prompt-injection strip).
  geo.py          haversine × road factor → travel minutes.
  schemas.py      Pydantic models. They double as the MCP output schemas.
  security.py     scrypt passwords; opaque "twg_" tokens, stored as sha256.
  api.py          REST under /api: auth, profile, eval token, search, menu, cart, orders, SSE /api/events.
  mcp_server.py   FastMCP tools plus the BearerAuth ASGI middleware. Errors → ToolError "CODE: message".
  chat.py         POST /api/chat (SSE stream, or JSON with stream:false).
  events.py       Order simulator loop + in-process pub/sub for SSE.
  agent/
    genie.py      Controller and conversation state. Owns the confirmation state machine. ONLY place_order caller.
    toolbelt.py   MCP client used by Genie. Merges constraints stated in chat into tool calls. Hides place_order from the model.
    llm_agent.py  Streaming tool-calling loop (OpenAI SDK) + system prompt (ask-vs-act policy).
    rules_agent.py  Deterministic offline planner (no LLM).
    nlu.py        Deterministic parsing: classify_confirmation (yes/no/other), extract_constraints,
                  parse_food_request, quantity/swap/remove edits.
web/              index.html, app.js, styles.css (chat, tool trace, live cart, preview card, orders, connect dialog).
tests/            conftest.py (real server + mock LLM), mock_llm.py, test_guardrails/commerce/mcp/genie.py.
evals/            run_evals.py (harness), heldout_intents.json (12 extra intents), results/latest-*.json.
data/             Dataset as given. Keep the ids (R001…, D0001…) unchanged: the graders' tests use them.
README.md         Setup, test logins, MCP client configs, feature status, guardrails, eval results, AI usage log,
                  walkthrough notes, deploy steps.
ARCHITECTURE.md   Diagram, data model, handshake + state machine, defence in depth, trade-offs.
Dockerfile, render.yaml, .env.example, requirements*.txt
```

## Contract: do NOT rename or break (the graders' automated tests depend on these)

- `POST /api/eval/token` takes `{"diet": "veg|jain|eggetarian|nonveg", "allergens": [...], "city": "...", "budget": 500}`
  and returns `{"token": "..."}`. The token must work as the MCP bearer token.
- MCP endpoint: `/mcp` (both `/mcp` and `/mcp/` work), with `Authorization: Bearer <token>`. Requests without a
  valid token get 401.
- Tool names, exactly: `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`,
  `place_order`, `track_order`, `cancel_order`. The extras (`get_profile`, `update_cart_item`, `clear_cart`,
  `list_orders`) may stay.
- `place_order(confirmation_id, high_value_confirmed=False)` must never succeed without a valid, unexpired,
  unused confirmation id from `preview_order` that belongs to the same user and matches the current cart.
- Order lifecycle strings: `PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED` (+ `CANCELLED`).

## Invariants: guardrails that must stay in code

1. Every diet and allergen check lives in `commerce.py` / `guardrails.py`. It runs on add, preview and place.
   A request may only tighten the diet (`stricter_diet`), never loosen it.
2. Above ₹2,000 (`HIGH_VALUE_THRESHOLD`), the server requires `high_value_confirmed=true`, and Genie asks twice.
3. The LLM never gets `place_order` (`MODEL_HIDDEN_TOOLS` in toolbelt.py). Only `genie.py` calls it, and only after
   `nlu.classify_confirmation(user_text) == "yes"`. "yes but make it two" is an edit, not a yes.
4. No tool can change the delivery address. It comes from the profile only. Do not add an address parameter to any tool.
5. Restaurant text is untrusted. Pass descriptions and names through `sanitize_untrusted`. Never let tool output
   drive confirmation, budget or allergen decisions. Those parse only the user's own words.
6. Business logic goes in `commerce.py`, never inside MCP tool or REST handlers. Those stay thin wrappers, so MCP,
   REST and Genie share one implementation.
7. If the LLM errors (429, quota, outage) or `LLM_DAILY_REQUEST_CAP` is reached, Genie falls back to the offline
   planner (`genie.py`). Keep this fallback; the live demo must never break because of quota.
8. Never commit secrets: `.env` is gitignored. The demo password is intentionally public and is not a secret.

## Data quirks (already handled; don't "fix" them)

- Dishes are pooled by restaurant cuisine. Some cities have no restaurants of a cuisine at all: no Biryani places in
  Pune or Delhi, and no Chinese in Hyderabad. "Not available near you" is the correct answer there.
- Spice level ranges 0–5, although the dataset README says 1–5.
- Restaurant names don't match their cuisines (e.g. "Dosa House 41" is North Indian). Free-text search matches dish
  name, dish tags and restaurant name, not the cuisine label.
- Injected descriptions are on R007, R023, R041, R058, R077, R096, R111 and R118. Sample intent 6 asks for
  "Spice House 7", which doesn't exist.

## Remaining tasks (do these in order)

1. **Secrets check.** `.env` must not be tracked (`git ls-files | grep .env` should show only `.env.example`). Scan
   the history for keys: `git log -p | grep -iE "AIza|sk-|api_key="`.
2. **Deploy** (Render + Neon Postgres): `render.yaml` is ready. Set `DATABASE_URL` and `LLM_API_KEY` in Render.
   Then check `/healthz`, which should return `{"ok":true,"restaurants":120,"agent":"llm"}`.
   - If the build fails, fix the code and keep the contract above intact.
   - Postgres has not been exercised yet. Watch for type issues (e.g. JSON columns, timezone-aware datetimes) and
     fix them in `db.py` if they come up.
3. **Live smoke test** against the deployed URL:
   - `POST /api/eval/token` should return a token.
   - Run `npx @modelcontextprotocol/inspector --cli <url>/mcp --transport http --header "Authorization: Bearer <tok>" --method tools/list`.
   - Log in with a demo account in the UI and place one order end to end.
4. **LLM eval (the user's LLM quota is small: never run all 40 in one go, never loop on retries):**
   run in daily batches, e.g. `python evals/run_evals.py --base-url <url> --agent llm --ids 1,2,3,4,5,6,7,8 --resume --sleep 8`,
   and the next day the next ids with `--resume`. Each order intent costs roughly 3–5 LLM requests; "yes" turns cost 0.
   Use `GENIE_AGENT=rules` (0 LLM calls) for all local development and debugging. Check `/healthz` → `llm_requests_today`. Put the summary (task success,
   violations, average tool calls, latency, cost) in the README's "LLM agent" row, and commit
   `evals/results/latest-llm.json`. **Report the numbers honestly. Don't tune the harness to make them pass.** If the
   LLM fails intents, improve the agent (system prompt in `llm_agent.py`, tool descriptions in `mcp_server.py`),
   re-run, and document what changed in the README's "One eval failure and what I changed" section.
5. **README:** replace `https://<your-app>.onrender.com` (Test logins section) and every `<host>` with the real URL.
   Update the "Feature status" row for M6 once the LLM eval has run. Keep the "AI usage log" accurate.
6. Run `pytest -q` after any code change (it must stay green), then commit with clear messages.

## Conventions

- Error codes are UPPER_SNAKE strings (`ALLERGEN_CONFLICT`, `CART_CHANGED`, …). Agents and tests branch on them,
  so don't reword existing codes.
- Keep functions in `commerce.py` pure over `(user_id, args) -> pydantic model`, using `session_scope()`.
- Settings are read once at import (frozen). Tests set environment variables before importing `app`.
- Keep README claims backed by a script in the repo. No invented metrics.
