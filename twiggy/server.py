"""pip install "mcp>=1.10,<2" fastapi uvicorn ; uvicorn server:app --port 8000"""
import contextlib
import json
from pathlib import Path
from typing import Literal
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from mcp.server.fastmcp import Context, FastMCP
from pydantic import BaseModel, Field
import core
import agent

class Dish(BaseModel):
    dish_id: str
    name: str
    price: float
    restaurant_id: str
    restaurant: str
    cuisine: str
    rating: float
    spice: str
    eta_min: int

class Item(Dish):
    quantity: int

class Cart(BaseModel):
    items: list[Item]
    total: float

class Preview(Cart):
    confirmation_id: str
    needs_high_value_confirmation: bool

class Order(BaseModel):
    order_id: str
    status: str
    total: float

mcp = FastMCP("twiggy", stateless_http=True, host="0.0.0.0")

def user(ctx: Context) -> str:
    header = ctx.request_context.request.headers.get("authorization", "")
    u = core.hashed(header.removeprefix("Bearer ").strip())
    core.profile(u)  # raises if the token is unknown
    return u

@mcp.tool()
def search_restaurants(ctx: Context, query: str = "", max_price: float | None = None,
                       max_eta: int | None = None, cuisine: str | None = None,
                       veg_only: bool = False, min_rating: float | None = None,
                       max_spice: int | None = None, min_spice: int | None = None) -> list[Dish]:
    """Find safe dishes from open restaurants in the user's city (diet and allergens applied)."""
    return core.safe_dishes(user(ctx), query=query, max_price=max_price, max_eta=max_eta,
                            cuisine=cuisine, veg_only=veg_only, min_rating=min_rating,
                            max_spice=max_spice, min_spice=min_spice)

@mcp.tool()
def get_menu(ctx: Context, restaurant_id: str) -> list[Dish]:
    """Menu of one restaurant, only dishes this user can safely eat."""
    return core.safe_dishes(user(ctx), restaurant_id=restaurant_id)

@mcp.tool()
def add_to_cart(ctx: Context, dish_id: str, quantity: int = 1) -> Cart:
    """Set the quantity of a dish. 0 removes it."""
    return core.add_to_cart(user(ctx), dish_id, quantity)

@mcp.tool()
def view_cart(ctx: Context) -> Cart:
    """Show the cart."""
    return core.cart(user(ctx))

@mcp.tool()
def preview_order(ctx: Context) -> Preview:
    """Preview the cart. Show it to the user and wait for 'yes' before place_order."""
    return core.preview(user(ctx))

@mcp.tool()
def place_order(ctx: Context, confirmation_id: str, confirm_high_value: bool = False) -> Order:
    """Place the order, only after the user said yes to the preview."""
    return core.place(user(ctx), confirmation_id, confirm_high_value)

@mcp.tool()
def track_order(ctx: Context, order_id: str) -> Order:
    """Current order status."""
    return core.track(user(ctx), order_id)

@mcp.tool()
def cancel_order(ctx: Context, order_id: str) -> Order:
    """Cancel an order that is not being prepared yet."""
    return core.cancel(user(ctx), order_id)

class Profile(BaseModel):
    diet: Literal["veg", "jain", "eggetarian", "nonveg"]
    allergens: list[str] = Field(default_factory=list)
    city: str
    budget: float = 500

class SignupRequest(BaseModel):
    email: str
    password: str
    profile: Profile

class LoginRequest(BaseModel):
    email: str
    password: str

mcp_app = mcp.streamable_http_app()

@contextlib.asynccontextmanager
async def lifespan(_):
    core.load()
    async with mcp.session_manager.run():
        yield

app = FastAPI(lifespan=lifespan)

@app.post("/api/signup")
def signup(body: SignupRequest):
    try:
        token = core.signup(body.email, body.password, body.profile.model_dump())
    except core.Refused as e:
        code = 409 if "already exists" in str(e).lower() else 400
        raise HTTPException(status_code=code, detail=str(e))
    return {"token": token}

@app.post("/api/login")
def login(body: LoginRequest):
    try:
        token = core.login(body.email, body.password)
    except core.Refused as e:
        raise HTTPException(status_code=401, detail=str(e))
    return {"token": token}

@app.get("/api/me")
def me(authorization: str = Header(default="")):
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    try:
        return core.profile(core.hashed(token))
    except core.Refused as e:
        raise HTTPException(status_code=401, detail=str(e))

class ChatRequest(BaseModel):
    session_id: str
    message: str

@app.post("/api/eval/token")
def eval_token(p: Profile):
    return {"token": core.create_user(p.model_dump())}

@app.post("/api/chat")
def chat(body: ChatRequest, authorization: str = Header(default="")):
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    u = core.hashed(token)
    try:
        core.profile(u)
    except core.Refused as e:
        raise HTTPException(status_code=401, detail=str(e))

    def events():
        for event, payload in agent.run_chat(u, body.session_id, body.message):
            yield f"event: {event}\ndata: {json.dumps(payload)}\n\n"

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

@app.get("/")
def index():
    return FileResponse(Path(__file__).parent / "static" / "index.html")

app.mount("/", mcp_app)  # serves /mcp
