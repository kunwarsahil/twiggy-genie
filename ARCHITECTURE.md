# Architecture

Twiggy Genie keeps every safety and ordering rule inside `twiggy/core.py`. The MCP tools and REST endpoints in `twiggy/server.py` are thin wrappers over `core.py`, so no client can bypass a guardrail.

## Components

- **`twiggy/core.py`**: SQLite connection and schema, token/account auth (`create_user`, `signup`, `login`, `profile`), catalog loading (`load`), diet/allergen/restaurant guardrails (`violation`, `is_open`, `eta`), prompt-safe projection (`view`), cart management (`add_to_cart`, `cart`), order confirmation (`preview`, `place`), and simulated lifecycle (`track`, `cancel`).
- **`twiggy/server.py`**: FastAPI app with a `lifespan` hook that calls `core.load()` and starts `mcp.session_manager`. Uses `FastMCP("twiggy", stateless_http=True, host="0.0.0.0")` mounted at `/` to serve Streamable HTTP at `/mcp`. Defines Pydantic response/request models, 8 `@mcp.tool()` functions, and 4 REST routes (`/api/signup`, `/api/login`, `/api/me`, `/api/eval/token`).
- **SQLite (`twiggy.db`)**: Opened with `check_same_thread=False, isolation_level=None` (autocommit). Tables:
  - `users(token PRIMARY KEY, profile)` — stores SHA-256 hash of the bearer token and JSON profile.
  - `accounts(email PRIMARY KEY, salt, pw_hash, token)` — stores lowercase email, 16-byte random salt (hex), `scrypt` password hash (`n=2**14, r=8, p=1`), and the bearer token.
  - `carts(user, dish, qty, PRIMARY KEY(user, dish))` — active cart items per user hash.
  - `confirms(id PRIMARY KEY, user, cart, expires)` — pending 5-minute order confirmation snapshots.
  - `orders(id PRIMARY KEY, user, cart, total, placed, cancelled)` — placed orders and placement timestamps.
- **Static JSON catalog**: Loaded into in-memory dicts `RESTAURANTS` and `DISHES` at startup from `data/restaurants.json` and `data/dishes.json`.

## Flow Diagram

```text
  MCP Clients (Inspector, Claude Desktop)       REST Clients (signup/login/me/eval)
                    |                                            |
        POST /mcp (Bearer token)                      /api/* HTTP requests
                    v                                            v
  +------------------------------------------------------------------------+
  |  twiggy/server.py  (FastAPI + FastMCP, stateless Streamable HTTP)      |
  |  - 8 MCP tools: search_restaurants, get_menu, add_to_cart, view_cart,  |
  |                 preview_order, place_order, track_order, cancel_order  |
  |  - 4 REST routes: /api/signup, /api/login, /api/me, /api/eval/token    |
  +-----------------------------------+------------------------------------+
                                      |
                                      v
  +------------------------------------------------------------------------+
  |  twiggy/core.py  (business rules & guardrails)                         |
  |  - Auth, violation(), is_open(), view() allow-list, eta()              |
  |  - Single-restaurant cart, snapshot(), 5-min confirm, ₹2,000 gate      |
  |  - Re-check on place(), time-based STAGES simulator, cancel()          |
  +-----------------+----------------------------------+-------------------+
                    |                                  |
                    v                                  v
       SQLite (twiggy.db)                In-memory JSON catalog
       users, accounts, carts,           RESTAURANTS (120)
       confirms, orders                  DISHES (3,000)
```

## Why the Confirmation ID Lives in Code

An LLM can misunderstand user intent, hallucinate arguments, or be prompt-injected into placing an order the user did not approve. Rather than trusting a model-side promise to ask first, `preview_order` writes a random token (`secrets.token_urlsafe(12)`) into `confirms`, and `place_order` delegates to `core.place()`, which enforces five checks in code:

1. **Exists & belongs to this user:** queries `SELECT cart, expires FROM confirms WHERE id=? AND user=?`.
2. **Not expired:** rejects if `expires < time.time()` (TTL is 300 seconds / 5 minutes).
3. **Matches cart snapshot:** compares stored `cart` against current `snapshot(c)` (JSON list of `[dish_id, quantity, price]` sorted by `dish_id`). Any cart or price change invalidates the confirmation.
4. **High-value gate:** if `total > 2000` and `confirm_high_value` is false, raises `Refused`.
5. **Single use:** executes `DELETE FROM confirms WHERE id=?` and requires `rowcount == 1`; any replay fails with `"Confirmation already used"`.

Only after all checks pass does `core.place()` insert the order into `orders` and delete the user's rows from `carts`.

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
- **High-value confirmation:** `preview()` returns `needs_high_value_confirmation: total > 2000`, and `place()` refuses orders with `total > 2000` unless `confirm_high_value=True`.
- **Re-check at place time:** before finalizing, `place()` loops over every item in the cart and calls `add_to_cart(user, dish_id, quantity)` again so diet, allergen, open-status, and city rules are re-validated at the last moment.
- **Search filter behavior:** `safe_dishes()` caps results at 20 (`out[:20]`). Numeric `min_spice`/`max_spice` filters skip dishes whose `spice_level` cannot be parsed as a float.

## Prompt Injection Defense

`core.view(user, dish_id)` builds every dish dictionary returned by `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, and `preview_order` from a strict allow-list of 9 fields:

`dish_id`, `name`, `price`, `restaurant_id`, `restaurant`, `cuisine`, `rating`, `spice`, `eta_min`

Free-text fields such as restaurant `description` are never copied into the output and therefore never reach the model. (`test_search_filters_and_no_description` explicitly verifies that a malicious `description` string is excluded.)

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

## Known Limits

- **Ephemeral storage & cold starts:** `twiggy.db` lives inside the container filesystem with no persistent disk in `render.yaml`, so data resets on redeploy; free Render instances sleep when idle.
- **No real payments or fulfillment:** orders, totals, and delivery stages are simulated.
- **Unauthenticated eval endpoint:** `POST /api/eval/token` accepts any valid profile and issues a token without authentication.
- **Raw token stored for account login:** `users.token` stores the SHA-256 hash of the bearer token, while `accounts.token` stores the raw token so `core.login()` can return it again.
- **No explicit SQL transactions:** `sqlite3.connect(..., isolation_level=None)` runs in autocommit mode, so multi-step updates in `place()` and `signup()` rely on statement ordering and `rowcount` checks rather than an explicit transaction block.
- **No user coordinates in API schema:** `Profile` in `server.py` has no `lat`/`lng` fields, so `eta()` falls back to the average coordinates of restaurants in the user's city.
- **Fixed result cap:** `safe_dishes()` returns `out[:20]` with no pagination or sort order.
- **Missing agent/eval/frontend code:** only the backend, JSON catalog, `intents.json` (40 prompt cases), and `test_core.py` exist in the repo; there is no Genie web UI, LLM agent loop, or automated eval runner.
