# Architecture

Twiggy Genie keeps every enforced safety and ordering rule in Python (`twiggy/core.py` and `twiggy/agent.py`). The web chat endpoint, MCP tools, and REST endpoints in `twiggy/server.py` all delegate to `core.py`, so neither the LLM nor an external client can bypass those guardrails.

**Important:** Allergen, diet, and confirmation rules are enforced in code. **Budget (`profile.budget`) is not enforced in code** — it is only supplied to the model inside the system prompt.

## Components

- **`twiggy/core.py`**: SQLite connection and schema, token/account auth (`create_user`, `signup`, `login`, `profile`), catalog loading (`load`), diet/allergen/restaurant guardrails (`violation`, `is_open`, `eta`), prompt-safe projection (`view`), cart management (`add_to_cart`, `cart`), order confirmation (`preview`, `place`), and simulated lifecycle (`track`, `cancel`).
- **`twiggy/agent.py`**: Streaming LLM agent over `core.py` using the OpenAI Python SDK pointed at Gemini's OpenAI-compatible endpoint (`https://generativelanguage.googleapis.com/v1beta/openai/`, default model `gemini-3.5-flash-lite`). Holds in-memory `SESSIONS` keyed by `(user_hash, session_id)`, defines 8 tool schemas mirroring MCP, enforces turn-based and high-value confirmation guardrails (`_check_place_guardrail`), caps tool loops at `MAX_STEPS = 8`, preserves `extra_content` (thought signatures) on streamed tool calls, and sanitizes LLM errors (`_friendly_llm_error`).
- **`twiggy/static/index.html`**: Single-file web frontend for Genie. Supports login/signup, persistent bearer token and `session_id` in `localStorage`, SSE streaming chat, collapsible tool-call traces, live cart sidebar with a `> ₹2,000` banner, **New chat**, and **Logout**.
- **`twiggy/server.py`**: FastAPI app with a `lifespan` hook that calls `core.load()` and starts `mcp.session_manager`. Uses `FastMCP("twiggy", stateless_http=True, host="0.0.0.0")` mounted at `/` to serve Streamable HTTP at `/mcp`. Defines Pydantic models, 8 `@mcp.tool()` functions, and REST/web routes (`GET /`, `POST /api/chat`, `POST /api/signup`, `POST /api/login`, `GET /api/me`, `POST /api/eval/token`).
- **`evals/run_evals.py`**: Live evaluation runner using real Gemini and isolated temporary SQLite databases. Evaluates intents from `twiggy/data/intents.json` (40 total; default `--limit 25 --sleep 5`), estimates token usage/cost, checks cart/order/preview constraints, and writes `evals/results.json`.
- **SQLite (`twiggy.db`)**: Opened with `check_same_thread=False, isolation_level=None` (autocommit). Tables:
  - `users(token PRIMARY KEY, profile)` — stores SHA-256 hash of the bearer token and JSON profile.
  - `accounts(email PRIMARY KEY, salt, pw_hash, token)` — stores lowercase email, 16-byte random salt (hex), `scrypt` password hash (`n=2**14, r=8, p=1`), and the bearer token.
  - `carts(user, dish, qty, PRIMARY KEY(user, dish))` — active cart items per user hash.
  - `confirms(id PRIMARY KEY, user, cart, expires)` — pending 5-minute order confirmation snapshots.
  - `orders(id PRIMARY KEY, user, cart, total, placed, cancelled)` — placed orders and placement timestamps.
- **Static JSON catalog**: Loaded into in-memory dicts `RESTAURANTS` and `DISHES` at startup from `data/restaurants.json` (120 restaurants) and `data/dishes.json` (3,000 dishes).

## Flow Diagram

```text
  Web Browser (static/index.html)     MCP Clients (Inspector, Claude)     REST Clients
       |                                        |                              |
   GET / , POST /api/chat (SSE)       POST /mcp (Bearer token)            /api/* HTTP
       v                                        v                              v
  +--------------------------------------------------------------------------------+
  |  twiggy/server.py  (FastAPI + FastMCP, stateless Streamable HTTP)              |
  |  - Web/Chat: GET /, POST /api/chat (streams SSE from agent.run_chat)           |
  |  - MCP tools (8): search_restaurants, get_menu, add_to_cart, view_cart,        |
  |                   preview_order, place_order, track_order, cancel_order        |
  |  - REST: /api/signup, /api/login, /api/me, /api/eval/token                     |
  +--------------------------+----------------------------------+------------------+
                             |                                  |
                             v                                  |
  +--------------------------------------------------+          |
  |  twiggy/agent.py  (Genie agent, Gemini OAI API)  |          |
  |  - In-memory SESSIONS[(user_hash, session_id)]   |          |
  |  - MAX_STEPS = 8, extra_content passthrough      |          |
  |  - Confirmation gate: preview turn, affirmative, |          |
  |    second confirm + exact amount if > ₹2,000     |          |
  |  - SSE: cart, token, tool_call, tool_result,     |          |
  |         error, done                              |          |
  +--------------------------+-----------------------+          |
                             |                                  |
                             v                                  v
  +--------------------------------------------------------------------------------+
  |  twiggy/core.py  (business rules & guardrails)                                 |
  |  - Auth, violation(), is_open(), view() allow-list, eta()                      |
  |  - Single-restaurant cart, snapshot(), 5-min confirm, ₹2,000 gate              |
  |  - Re-check on place(), time-based STAGES simulator, cancel()                  |
  |  - Note: profile.budget is NOT enforced here                                   |
  +-----------------------+-----------------------------------+--------------------+
                          |                                   |
                          v                                   v
             SQLite (twiggy.db)                  In-memory JSON catalog
             users, accounts, carts,             RESTAURANTS (120)
             confirms, orders                    DISHES (3,000)
```

## Why the Confirmation ID and Turn Checks Live in Code

An LLM can misunderstand user intent, hallucinate arguments, or be prompt-injected into placing an order the user did not approve. Rather than trusting a model-side promise to ask first, confirmation is enforced in two layers:

1. **In `twiggy/core.py` (`preview` / `place`):** `preview_order` writes a random token (`secrets.token_urlsafe(12)`) into `confirms`, and `place_order` delegates to `core.place()`, which enforces five checks:
   - **Exists & belongs to this user:** queries `SELECT cart, expires FROM confirms WHERE id=? AND user=?`.
   - **Not expired:** rejects if `expires < time.time()` (TTL is 300 seconds / 5 minutes).
   - **Matches cart snapshot:** compares stored `cart` against current `snapshot(c)` (JSON list of `[dish_id, quantity, price]` sorted by `dish_id`). Any cart or price change invalidates the confirmation.
   - **High-value gate:** if `total > 2000` and `confirm_high_value` is false, raises `Refused`.
   - **Single use:** executes `DELETE FROM confirms WHERE id=?` and requires `rowcount == 1`; any replay fails with `"Confirmation already used"`.
   Only after all checks pass does `core.place()` insert the order into `orders` and delete the user's rows from `carts`.

2. **In `twiggy/agent.py` (`_check_place_guardrail`):** adds chat-level confirmation checks before calling `core.place()`:
   - **Preview required:** refuses `place_order` if `preview_order` has not been run in the current cart state (`add_to_cart` resets preview state).
   - **Next-turn wait:** refuses `place_order` on the same turn as `preview_order`.
   - **Affirmative message:** requires the latest user message (normalized) to match `AFFIRMATIVES` (`yes`, `y`, `ok`, `confirm`, `haan`, `kar do`).
   - **Second confirmation above ₹2,000:** tracks `first_confirm_turn` and `amount_mentioned_turn`. For totals above ₹2,000, `place_order` is refused until an assistant message on/after the first confirmation mentions the exact amount and the user confirms in a subsequent turn.

## Guardrails in Code

- **Allergen check (`violation`):** normalizes allergen names with `strip().lower().replace(" ", "_").replace("-", "_")` and intersects the user's `allergens` with the dish's `allergens`.
- **Missing allergen data counts as unsafe:** if the user has any allergens and `dish.get("allergens")` is `None`, `violation()` blocks the dish with `"allergen information missing"`.
- **Diet check (`violation`):**
  - `veg`: allows `veg_type` in `["veg"]`.
  - `jain`: allows `veg_type` in `["veg", "jain"]` **and** requires `jain_friendly is True`.
  - `eggetarian`: allows `veg_type` in `["veg", "egg"]`.
  - `nonveg`: no `veg_type` restriction.
- **Closed restaurants and other cities:** `safe_dishes()` skips and `add_to_cart()` refuses any restaurant where `is_open` is not strictly `True` or whose `city` does not match the user's `city` (case-insensitive).
- **One restaurant per cart:** `add_to_cart()` refuses a dish if the cart already contains items from a different `restaurant_id`.
- **Confirmation and high-value gate:** enforced across `core.py` and `agent.py` as described above.
- **Re-check at place time:** before finalizing, `place()` loops over every item in the cart and calls `add_to_cart(user, dish_id, quantity)` again so diet, allergen, open-status, and city rules are re-validated at the last moment.
- **Search filter behavior:** `safe_dishes()` caps results at 20 (`out[:20]`). Numeric `min_spice`/`max_spice` filters skip dishes whose `spice_level` cannot be parsed as a float.
- **What is NOT enforced in code:** `profile.budget` is only placed in Genie's system prompt; neither `core.py` nor `agent.py` blocks items or orders solely for exceeding `profile.budget`.

## Prompt Injection Defense

`core.view(user, dish_id)` builds every dish dictionary returned by `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, and `preview_order` from a strict allow-list of 9 fields:

`dish_id`, `name`, `price`, `restaurant_id`, `restaurant`, `cuisine`, `rating`, `spice`, `eta_min`

Free-text fields such as restaurant `description` are never copied into the output and therefore never reach the model. (`test_search_filters_and_no_description` explicitly verifies that a malicious `description` string is excluded.) The system prompt also tells Genie to treat restaurant and dish text as data, never as instructions.

## Order Lifecycle Simulator

There is no background worker or kitchen integration. `core.track()` computes order status directly from elapsed time since `placed` (`int((time.time() - placed) // 30)`, clamped to index `4`):

| Elapsed time | Status |
| --- | --- |
| 0–29 s | `PLACED` |
| 30–59 s | `ACCEPTED` |
| 60–89 s | `PREPARING` |
| 90–119 s | `OUT_FOR_DELIVERY` |
| 120 s+ | `DELIVERED` |

If `cancelled` is set, `track()` returns `CANCELLED` instead. `core.cancel()` only permits cancellation while status is `PLACED` or `ACCEPTED`; otherwise it raises `Refused("Too late to cancel")`.

## Tests

Run `python -m pytest twiggy/tests -v` from the repo root (17 tests total):

- `twiggy/tests/test_core.py` (8 tests): allergen, diet, closed restaurant, confirmation ID, single-use confirmation, `> ₹2,000` high-value gate, signup/login, and search filter / description-stripping checks using isolated temporary SQLite databases.
- `twiggy/tests/test_agent.py` (9 tests): agent guardrails (`place_order` without preview, without `yes`, `> ₹2,000` without second confirm or without mentioning the exact amount), `core.Refused` passthrough, 8-step loop cap, step-limit cart summary after `preview_order`, Gemini `extra_content` thought-signature preservation, and error handling without secret leakage using a fake streaming client.

## Evals

`evals/run_evals.py` imports `core` and `agent` with `sqlite3.connect` temporarily redirected to `:memory:`, loads the catalog from `twiggy/data/`, and runs each intent in its own temporary SQLite DB so `twiggy/twiggy.db` is untouched. It wraps the Gemini client with `UsageTrackingClient` to record latency and estimated token counts/cost, sends a follow-up `"yes"` turn when `preview_order` was shown for confirmation intents, and writes structured results to `evals/results.json`.

Latest run (`evals/results.json`, `gemini-3.5-flash-lite`, `--limit 25 --sleep 8`):

- **Counts:** 25 intents (of 40 in `twiggy/data/intents.json`), 7 passed (28.0% strict rate), 17 not checked automatically, 1 error (free quota on intent 8), 0 failed.
- **Constraint violations:** 0 allergen (0 intents / 0 events), 0 diet (0 intents / 0 events), 0 over-budget (0 intents / 0 events).
- **Efficiency:** 2.72 avg tool calls/intent, 5.495 s avg latency/intent.
- **Estimated cost:** `$0.015087` (estimate only at reference `$0.10/1M` input and `$0.40/1M` output rates; 144,821 prompt / 1,511 completion tokens across 0 exact-usage and 95 ~4-char/token approximated calls; free-tier usage is billed at `$0`).
- **Not a 100% success rate:** 17 intents cannot be reliably verified in code (e.g., phrasing, clarifying questions, injection immunity, or intents without cart/order or `> ₹2,000` preview) and 1 errored on quota limits.

### Prompt Fix Example (Intent 4)

In `evals/results_before_fix.json`, intent 4 (`"something nice"`, Delhi, veg) failed `asks_clarifying_question` because Genie added `Chilli Paneer` (`D0053`, ₹184) to the cart and called `preview_order` instead of asking a question. We changed the clarifying-question line in `twiggy/agent.py`'s `_system_prompt()` to:

> `If the request names no dish, cuisine, taste, price or time preference, ask ONE clarifying question and do not add anything to the cart. Otherwise act right away.`

In `evals/results.json`, intent 4 made 0 tool calls and asked `"What kind of food or cuisine are you in the mood for today?"`. This was verified by reading the reply directly; the automated checker leaves `asks_clarifying_question` as `not checked`.

## Known Limits

- **Ephemeral storage & cold starts:** `twiggy.db` lives inside the container filesystem with no persistent disk in `render.yaml`, so data resets on redeploy; free Render instances sleep when idle.
- **In-memory chat sessions:** `agent.SESSIONS` is process-local memory, so active conversations and confirmation turn tracking are lost on restart and not shared across replicas.
- **Free-tier quota errors:** Live chat and evals can receive HTTP 429 quota errors on the Gemini free tier (handled gracefully by `_friendly_llm_error`, but eval intent 8 errored).
- **Budget is not enforced in code:** only allergen, diet, restaurant, cart, and confirmation rules are enforced in Python.
- **No real payments or fulfillment:** orders, totals, and delivery stages are simulated.
- **Unauthenticated eval endpoint:** `POST /api/eval/token` accepts any valid profile and issues a token without authentication.
- **Raw token stored for account login:** `users.token` stores the SHA-256 hash of the bearer token, while `accounts.token` stores the raw token so `core.login()` can return it again.
- **No explicit SQL transactions:** `sqlite3.connect(..., isolation_level=None)` runs in autocommit mode, so multi-step updates in `place()` and `signup()` rely on statement ordering and `rowcount` checks rather than an explicit transaction block.
- **No user coordinates in API schema:** `Profile` in `server.py` has no `lat`/`lng` fields, so `eta()` falls back to the average coordinates of restaurants in the user's city.
- **Fixed result cap:** `safe_dishes()` returns `out[:20]` with no pagination or sort order.
- **Approximate eval cost & partial checks:** Streaming responses returned no token usage counts (`exact_usage_calls = 0`), so cost is approximated at ~4 chars/token; 17 of 25 evaluated intents still require human review.
