# Twiggy Genie

Twiggy Genie is a food-ordering web app, LLM agent, and MCP (Model Context Protocol) server built with FastAPI, FastMCP, SQLite, and the OpenAI Python SDK targeting Gemini. It serves:

- **Genie Web Chat UI** at `/` (`twiggy/static/index.html`) backed by `POST /api/chat` (SSE streaming) and `twiggy/agent.py`.
- **Streamable HTTP MCP Endpoint** at `/mcp` exposing 8 ordering tools.
- **REST Endpoints** for accounts, profile, and eval tokens (`/api/signup`, `/api/login`, `/api/me`, `/api/eval/token`).

All allergen, diet, restaurant, cart, and order-confirmation rules are enforced directly in Python (`twiggy/core.py` and `twiggy/agent.py`) rather than relying only on prompt instructions. **Budget is not enforced in code** — `profile.budget` is only included in the system prompt as context for the model.

The catalog is loaded from `twiggy/data/restaurants.json` (120 restaurants) and `twiggy/data/dishes.json` (3,000 dishes).

- **Live URL:** https://twiggy-genie-yk21.onrender.com
- **MCP Endpoint:** https://twiggy-genie-yk21.onrender.com/mcp
- **Architecture:** see [ARCHITECTURE.md](ARCHITECTURE.md)

## Genie Web Agent

`twiggy/agent.py` runs an OpenAI-compatible tool-calling loop against Gemini (`gemini-3.5-flash-lite` by default via `https://generativelanguage.googleapis.com/v1beta/openai/`) with up to 8 tool steps per turn (`MAX_STEPS = 8`), calling the same `twiggy/core.py` functions used by MCP.

- **UI (`twiggy/static/index.html`):** Open `/` in a browser to sign up or log in with a diet, city, allergen list, and budget. Chat in English or Hinglish, watch streamed responses, inspect the collapsible tool-call trace under each reply, and track the live cart sidebar (including a warning banner above ₹2,000). Use **New chat** to start a fresh `session_id` or **Logout** to clear local storage.
- **API (`POST /api/chat`):** Requires `Authorization: Bearer <token>` and JSON body `{"session_id": "...", "message": "..."}`. Streams Server-Sent Events (`text/event-stream`) with event types `cart`, `token`, `tool_call`, `tool_result`, `error`, and `done`.
- **Guardrails enforced in code:** `twiggy/agent.py` blocks `place_order` unless `preview_order` ran on an earlier turn, the latest user message is an affirmative (`yes`, `y`, `ok`, `confirm`, `haan`, `kar do`), and — for totals above ₹2,000 — the user confirms again after the assistant mentions the exact amount. `twiggy/core.py` enforces allergen, diet, open-restaurant, city, single-restaurant cart, 5-minute single-use cart-snapshot confirmation ID, and `confirm_high_value` checks. Budget is **not** enforced in code.
- **Session state:** Chat histories and confirmation tracking live in memory (`SESSIONS`, keyed by `(user_hash, session_id)`), so restarting the server resets active conversations.
- **Error handling:** Provider errors (such as HTTP 429 / free-quota exhaustion) return a friendly `error` SSE event followed by `done` without exposing raw exceptions or secrets.
- **Plain-text replies:** The system prompt instructs Genie to reply in plain text without Markdown headings or asterisks.

## MCP Tools

All 8 tools require `Authorization: Bearer <token>` and delegate to `twiggy/core.py`:

| Tool | Parameters | Description |
| --- | --- | --- |
| `search_restaurants` | `query=""`, `max_price`, `max_eta`, `cuisine`, `veg_only=False`, `min_rating`, `max_spice`, `min_spice` | Find up to 20 safe dishes from open restaurants in the user's city (diet and allergen rules applied). |
| `get_menu` | `restaurant_id` | Return up to 20 safe dishes from one restaurant. |
| `add_to_cart` | `dish_id`, `quantity=1` | Set a dish's quantity in the cart (`0` or less removes it). |
| `view_cart` | *(none)* | Show current cart items and total. |
| `preview_order` | *(none)* | Create a 5-minute `confirmation_id` tied to the current cart snapshot and flag totals above ₹2,000. |
| `place_order` | `confirmation_id`, `confirm_high_value=False` | Re-check guardrails, verify the confirmation ID, place the order, and clear the cart. |
| `track_order` | `order_id` | Return the order's current simulated status and total. |
| `cancel_order` | `order_id` | Cancel an order that is still in `PLACED` or `ACCEPTED`. |

REST endpoints in `twiggy/server.py`: `GET /` (Genie web UI), `POST /api/chat` (SSE streaming agent), `POST /api/signup`, `POST /api/login`, `GET /api/me`, and `POST /api/eval/token`.

## Run Locally

1. Create a virtual environment and install dependencies.
2. Provide your Gemini credentials in a local `.env` file (gitignored) or environment variables:
   - `GEMINI_API_KEY` (required for `POST /api/chat` and live evals)
   - `GEMINI_MODEL` (optional; defaults to `gemini-3.5-flash-lite`)
3. Start `uvicorn` **from inside `twiggy/`** (because `core.py` loads `data/*.json` and opens `twiggy.db` relative to the current working directory):

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r twiggy/requirements.txt
cd twiggy
uvicorn server:app --port 8000
```

On macOS/Linux, activate the venv with `source .venv/bin/activate`.

- **Web chat UI:** `http://localhost:8000/`
- **Chat SSE endpoint:** `http://localhost:8000/api/chat`
- **MCP endpoint:** `http://localhost:8000/mcp`

## Get a Test Token

`POST /api/eval/token` creates a user profile and returns a bearer token. Allowed `diet` values are `veg`, `jain`, `eggetarian`, and `nonveg`. `allergens` defaults to `[]` and `budget` defaults to `500`.

### Python (`httpx`)

```python
import httpx

resp = httpx.post(
    "https://twiggy-genie-yk21.onrender.com/api/eval/token",
    json={
        "diet": "veg",
        "allergens": ["peanut"],
        "city": "Bengaluru",
        "budget": 500,
    },
    timeout=60,
)
resp.raise_for_status()
token = resp.json()["token"]
print(token)
```

### PowerShell (`Invoke-RestMethod`)

```powershell
$body = @{
    diet      = "veg"
    allergens = @("peanut")
    city      = "Bengaluru"
    budget    = 500
} | ConvertTo-Json

$resp = Invoke-RestMethod `
    -Method Post `
    -Uri "https://twiggy-genie-yk21.onrender.com/api/eval/token" `
    -ContentType "application/json" `
    -Body $body

$resp.token
```

For a local server, replace `https://twiggy-genie-yk21.onrender.com` with `http://localhost:8000`.

## Connect MCP Clients

Use these values for both clients:

- **URL:** `https://twiggy-genie-yk21.onrender.com/mcp`
- **Header:** `Authorization: Bearer <token>`

### MCP Inspector

1. Run MCP Inspector (e.g., `npx @modelcontextprotocol/inspector`).
2. Select **Streamable HTTP** as the transport.
3. Enter `https://twiggy-genie-yk21.onrender.com/mcp` as the URL.
4. Add header `Authorization` with value `Bearer <token>` and connect.

### Claude Desktop

Configure a remote MCP server pointing at `https://twiggy-genie-yk21.onrender.com/mcp` with the header `Authorization: Bearer <token>`. For example, in `claude_desktop_config.json` via `mcp-remote`:

```json
{
  "mcpServers": {
    "twiggy-genie": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote",
        "https://twiggy-genie-yk21.onrender.com/mcp",
        "--header",
        "Authorization: Bearer <token>"
      ]
    }
  }
}
```

(If your Claude Desktop plan supports custom remote Connectors, you can enter the same URL and bearer header directly in Settings.)

## Run Tests

From the repo root (17 tests total):

```powershell
python -m pytest twiggy/tests -v
```

- `twiggy/tests/test_core.py` (8 tests): allergen, diet, closed restaurant, confirmation ID, single-use confirmation, `> ₹2,000` high-value gate, signup/login, and search filter / description-stripping checks using isolated temporary SQLite databases.
- `twiggy/tests/test_agent.py` (9 tests): agent guardrails (`place_order` without preview, without `yes`, `> ₹2,000` without second confirm or without mentioning the exact amount), `core.Refused` passthrough, 8-step loop cap, step-limit cart summary after `preview_order`, Gemini `extra_content` thought-signature preservation, and error handling without secret leakage using a fake streaming client.

## Evals

`evals/run_evals.py` runs live end-to-end evaluations of `twiggy/agent.py` against Gemini using isolated temporary SQLite databases (so `twiggy/twiggy.db` is never touched) and the prompt dataset in `twiggy/data/intents.json` (40 intents total).

### Run Evals

From the repo root (with `GEMINI_API_KEY` set in `.env` or the environment):

```powershell
python evals/run_evals.py --limit 25 --sleep 8
```

- `--limit` (default: `25`): number of intents from `twiggy/data/intents.json` to run.
- `--sleep` (default: `5.0`): seconds to wait between Gemini turns to respect free-tier rate limits.
- Output is printed as a summary report and saved to `evals/results.json`.

### Latest Results (`evals/results.json`)

Latest run on `gemini-3.5-flash-lite` (`--limit 25 --sleep 8`):

| Metric | Value |
| --- | --- |
| Total intents run | 25 (of 40 in `twiggy/data/intents.json`) |
| Passed (all checked keys passed) | 7 (28.0% strict rate) |
| Not checked automatically | 17 |
| Error | 1 (free quota exhausted on intent 8) |
| Failed | 0 |
| Allergen violations | 0 intents / 0 events |
| Diet violations | 0 intents / 0 events |
| Over-budget violations | 0 intents / 0 events |
| Avg tool calls / intent | 2.72 |
| Avg latency / intent | 5.495 s |
| Estimated cost (estimate only) | $0.015087 (144,821 in / 1,511 out tokens; 0 exact, 95 approx calls) |

This is **not** a 100% success rate: 17 of the 25 intents could not be verified automatically (for example, qualitative checks such as clarifying-question quality, refusal/alternative phrasing, prompt-injection immunity, or cases where no cart/order or >₹2,000 preview was created), and 1 intent hit a free-tier quota error. Cost is an estimate based on reference paid-tier Gemini Flash-Lite rates ($0.10/1M input, $0.40/1M output) with ~4 chars/token approximation because the streaming provider returned no usage counts; free-tier usage is billed at $0.

### Eval Failure Found and Fixed

- **Before (`evals/results_before_fix.json`):** Intent 4 (`"something nice"`, Delhi, veg) failed `asks_clarifying_question`. Instead of asking a clarifying question, Genie called `search_restaurants`, added `Chilli Paneer` (`D0053`, ₹184) to the cart, called `preview_order`, and asked to place it.
- **Change (`twiggy/agent.py`):** Updated the clarifying-question line in `_system_prompt()`:
  - Before: `Ask ONE clarifying question only if the request is truly ambiguous; otherwise act right away.`
  - After: `If the request names no dish, cuisine, taste, price or time preference, ask ONE clarifying question and do not add anything to the cart. Otherwise act right away.`
- **After (`evals/results.json`):** Intent 4 made 0 tool calls (added nothing to the cart) and replied `"What kind of food or cuisine are you in the mood for today?"`. This improvement was checked by reading the reply directly, not by code (the automated checker still records `asks_clarifying_question` as `not checked` because code cannot reliably judge clarifying-question quality).

## Known Limits

- **Ephemeral SQLite on Render:** `render.yaml` defines no persistent disk, so `twiggy.db` (users, accounts, carts, confirmations, orders) resets whenever Render redeploys or restarts the container.
- **In-memory chat sessions:** `agent.SESSIONS` is stored in process memory, so chat history and confirmation turn state reset on restart and are not shared across multiple workers.
- **Cold starts & free-tier quota:** Free Render instances sleep when idle, and the Gemini free tier can throttle requests with 429 quota errors (seen in intent 8 of the eval run).
- **Budget is not enforced in code:** Allergen, diet, and confirmation rules are enforced in Python; `profile.budget` is only passed to the model in the system prompt.
- **No real payments or delivery:** Checkout and order tracking are simulated in SQLite.
- **Partial automated eval coverage:** Only 25 of the 40 intents were run in `evals/results.json`, and 17 of those require manual review because phrasing, clarifying questions, and injection immunity are not reliably checkable by rules alone.
