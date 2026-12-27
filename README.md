# Twiggy Genie

Twiggy Genie is a food-ordering backend and MCP (Model Context Protocol) server built with FastAPI, FastMCP, and SQLite. It exposes a Streamable HTTP MCP endpoint (`/mcp`) plus REST endpoints for accounts and test tokens, while enforcing diet, allergen, restaurant, cart, and confirmation guardrails directly in Python (`twiggy/core.py`).

The catalog is loaded from `twiggy/data/restaurants.json` (120 restaurants) and `twiggy/data/dishes.json` (3,000 dishes).

- **Live URL:** https://twiggy-genie-yk21.onrender.com
- **MCP Endpoint:** https://twiggy-genie-yk21.onrender.com/mcp
- **Architecture:** see [ARCHITECTURE.md](ARCHITECTURE.md)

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

REST endpoints in `twiggy/server.py`: `POST /api/signup`, `POST /api/login`, `GET /api/me`, and `POST /api/eval/token`.

## Run Locally

Create a virtual environment, install dependencies, and start `uvicorn` **from inside `twiggy/`** (because `core.py` loads `data/*.json` and opens `twiggy.db` relative to the current working directory):

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r twiggy/requirements.txt
cd twiggy
uvicorn server:app --port 8000
```

On macOS/Linux, activate the venv with `source .venv/bin/activate`. The local server serves MCP at `http://localhost:8000/mcp`.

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

## Connect Clients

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

From the repo root:

```powershell
python -m pytest twiggy/tests -v
```

`twiggy/tests/test_core.py` contains 8 unit tests running against an isolated temporary SQLite database (so `twiggy/twiggy.db` is not touched).

## Known Limits

- **Ephemeral SQLite on Render:** `render.yaml` defines no persistent disk, so `twiggy.db` (users, accounts, carts, confirmations, orders) resets whenever Render redeploys or restarts the container.
- **Cold starts:** Free Render instances sleep when idle; the first request after sleep can be slow.
- **No real payments or delivery:** Checkout and order tracking are simulated in SQLite.
- **Genie web agent and evals:** This repository contains only the backend (`twiggy/core.py`, `twiggy/server.py`), data files (`restaurants.json`, `dishes.json`), core unit tests (`twiggy/tests/test_core.py`), and a 40-prompt eval dataset (`twiggy/data/intents.json`). There is no web frontend/Genie UI, no LLM agent runner, and no automated eval runner script yet (even though `openai` and `python-dotenv` appear in `twiggy/requirements.txt`).
