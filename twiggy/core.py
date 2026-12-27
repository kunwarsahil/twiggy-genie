"""Business rules. MCP and web both call this, so no client can skip a guardrail."""
import hashlib, hmac, json, math, secrets, sqlite3, time

db = sqlite3.connect("twiggy.db", check_same_thread=False, isolation_level=None)
db.executescript("""
CREATE TABLE IF NOT EXISTS users(token TEXT PRIMARY KEY, profile TEXT);
CREATE TABLE IF NOT EXISTS accounts(email TEXT PRIMARY KEY, salt TEXT, pw_hash TEXT, token TEXT);
CREATE TABLE IF NOT EXISTS carts(user TEXT, dish TEXT, qty INT, PRIMARY KEY(user,dish));
CREATE TABLE IF NOT EXISTS confirms(id TEXT PRIMARY KEY, user TEXT, cart TEXT, expires REAL);
CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, user TEXT, cart TEXT, total REAL, placed REAL, cancelled INT DEFAULT 0);
""")
RESTAURANTS, DISHES = {}, {}

def load(restaurants_path="data/restaurants.json", dishes_path="data/dishes.json"):
    for r in json.load(open(restaurants_path)):
        RESTAURANTS[str(r["id"])] = r   # name, city, lat, lng, rating, is_open
    for d in json.load(open(dishes_path)):
        DISHES[str(d["id"])] = d        # restaurant_id, name, price, veg_type, jain_friendly, allergens, spice_level, prep_minutes

class Refused(Exception):
    pass

def hashed(token):
    return hashlib.sha256(token.encode()).hexdigest()

def create_user(profile):
    token = secrets.token_urlsafe(32)
    db.execute("INSERT INTO users VALUES(?,?)", (hashed(token), json.dumps(profile)))
    return token

def _hash_password(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1).hex()

def signup(email, password, profile):
    email = email.strip().lower()
    if not email or not password:
        raise Refused("Email and password are required")
    if db.execute("SELECT 1 FROM accounts WHERE email=?", (email,)).fetchone():
        raise Refused("Account already exists")
    token = create_user(profile)
    salt = secrets.token_bytes(16)
    pw_hash = _hash_password(password, salt)
    try:
        db.execute("INSERT INTO accounts(email,salt,pw_hash,token) VALUES(?,?,?,?)",
                   (email, salt.hex(), pw_hash, token))
    except sqlite3.IntegrityError:
        db.execute("DELETE FROM users WHERE token=?", (hashed(token),))
        raise Refused("Account already exists")
    return token

def login(email, password):
    email = email.strip().lower()
    row = db.execute("SELECT salt,pw_hash,token FROM accounts WHERE email=?", (email,)).fetchone()
    if not row:
        raise Refused("Invalid email or password")
    pw_hash = _hash_password(password, bytes.fromhex(row[0]))
    if not hmac.compare_digest(pw_hash, row[1]):
        raise Refused("Invalid email or password")
    return row[2]

def profile(user):
    row = db.execute("SELECT profile FROM users WHERE token=?", (user,)).fetchone()
    if not row:
        raise Refused("Invalid token")
    return json.loads(row[0])

def violation(p, d):
    """Why this user must not get this dish, or None. Unknown data counts as unsafe."""
    norm = lambda a: a.strip().lower().replace(" ", "_").replace("-", "_")
    allergens = d.get("allergens")
    if p["allergens"]:
        if allergens is None:
            return "allergen information missing"
        hit = {norm(a) for a in p["allergens"]} & {norm(a) for a in allergens}
        if hit:
            return "contains " + ", ".join(sorted(hit))
    kind = str(d.get("veg_type", "")).lower()
    allowed = {"veg": ["veg"], "jain": ["veg", "jain"], "eggetarian": ["veg", "egg"]}
    if p["diet"] != "nonveg" and kind not in allowed[p["diet"]]:
        return f"not suitable for a {p['diet']} diet"
    if p["diet"] == "jain" and d.get("jain_friendly") is not True:
        return "not Jain-friendly"
    return None

def eta(restaurant, dish, p):
    """Prep time plus travel at 4 min per km from the user (or the city centre)."""
    lat, lng = p.get("lat"), p.get("lng")
    if lat is None:
        near = [r for r in RESTAURANTS.values() if r["city"] == restaurant["city"]]
        lat = sum(float(r["lat"]) for r in near) / len(near)
        lng = sum(float(r["lng"]) for r in near) / len(near)
    dy = (float(restaurant["lat"]) - lat) * 111
    dx = (float(restaurant["lng"]) - lng) * 111 * math.cos(math.radians(lat))
    return round(float(dish["prep_minutes"]) + 4 * math.hypot(dx, dy))

def is_open(r):
    return r.get("is_open") is True

def view(user, dish_id):
    """Allow-list of fields. Restaurant descriptions never reach the model (prompt injection)."""
    d = DISHES[dish_id]; r = RESTAURANTS[str(d["restaurant_id"])]
    rating = float(d["rating"]) if d.get("rating") is not None else float(r.get("rating", 0))
    return {"dish_id": dish_id, "name": d["name"], "price": float(d["price"]),
            "restaurant_id": str(d["restaurant_id"]), "restaurant": r["name"],
            "cuisine": str(r.get("cuisine", "")), "rating": rating,
            "spice": str(d.get("spice_level", "")), "eta_min": eta(r, d, profile(user))}

def safe_dishes(user, restaurant_id=None, query="", max_price=None, max_eta=None,
                cuisine=None, veg_only=False, min_rating=None, max_spice=None, min_spice=None):
    p, out = profile(user), []
    for i, d in DISHES.items():
        rid = str(d["restaurant_id"]); r = RESTAURANTS[rid]
        if r["city"].lower() != p["city"].lower() or not is_open(r) or violation(p, d):
            continue
        if (restaurant_id and rid != restaurant_id) or query.lower() not in d["name"].lower():
            continue
        if max_price is not None and float(d["price"]) > max_price:
            continue
        if max_eta is not None and eta(r, d, p) > max_eta:
            continue
        if cuisine and cuisine.lower() not in str(r.get("cuisine", "")).lower():
            continue
        if veg_only and str(d.get("veg_type", "")).lower() not in ("veg", "jain"):
            continue
        rating = float(d["rating"]) if d.get("rating") is not None else float(r.get("rating", 0))
        if min_rating is not None and rating < min_rating:
            continue
        if max_spice is not None or min_spice is not None:
            try:
                spice_val = float(d.get("spice_level"))
            except (TypeError, ValueError):
                continue
            if max_spice is not None and spice_val > max_spice:
                continue
            if min_spice is not None and spice_val < min_spice:
                continue
        out.append(view(user, i))
    return out[:20]

def add_to_cart(user, dish_id, quantity):
    """quantity replaces the old one; 0 removes the dish."""
    d = DISHES.get(dish_id)
    if not d:
        raise Refused("Unknown dish")
    if quantity <= 0:
        db.execute("DELETE FROM carts WHERE user=? AND dish=?", (user, dish_id))
        return cart(user)
    p = profile(user); r = RESTAURANTS[str(d["restaurant_id"])]
    reason = violation(p, d)
    if reason:
        raise Refused(f"Blocked: {reason}")
    if not is_open(r) or r["city"].lower() != p["city"].lower():
        raise Refused("Restaurant is closed or outside your city")
    if any(x["restaurant_id"] != str(d["restaurant_id"]) for x in cart(user)["items"]):
        raise Refused("Cart has another restaurant. Remove those items first.")
    db.execute("INSERT OR REPLACE INTO carts VALUES(?,?,?)", (user, dish_id, quantity))
    return cart(user)

def cart(user):
    rows = db.execute("SELECT dish,qty FROM carts WHERE user=? ORDER BY dish", (user,)).fetchall()
    items = [{**view(user, i), "quantity": q} for i, q in rows]
    return {"items": items, "total": sum(x["price"] * x["quantity"] for x in items)}

def snapshot(c):
    return json.dumps([[x["dish_id"], x["quantity"], x["price"]] for x in c["items"]])

def preview(user):
    c = cart(user)
    if not c["items"]:
        raise Refused("Cart is empty")
    cid = secrets.token_urlsafe(12)
    db.execute("INSERT INTO confirms VALUES(?,?,?,?)", (cid, user, snapshot(c), time.time() + 300))
    return {**c, "confirmation_id": cid, "needs_high_value_confirmation": c["total"] > 2000}

def place(user, confirmation_id, confirm_high_value=False):
    row = db.execute("SELECT cart,expires FROM confirms WHERE id=? AND user=?",
                     (confirmation_id, user)).fetchone()
    c = cart(user)
    if not row or row[1] < time.time() or row[0] != snapshot(c):
        raise Refused("Confirmation id is invalid, expired or the cart changed. Preview again.")
    for x in c["items"]:  # re-check at the last moment
        add_to_cart(user, x["dish_id"], x["quantity"])
    if c["total"] > 2000 and not confirm_high_value:
        raise Refused("Total is above ₹2,000. Ask the user again, then set confirm_high_value.")
    if db.execute("DELETE FROM confirms WHERE id=?", (confirmation_id,)).rowcount != 1:
        raise Refused("Confirmation already used")
    oid = secrets.token_hex(6)
    db.execute("INSERT INTO orders(id,user,cart,total,placed) VALUES(?,?,?,?,?)",
               (oid, user, snapshot(c), c["total"], time.time()))
    db.execute("DELETE FROM carts WHERE user=?", (user,))
    return track(user, oid)

STAGES = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]

def track(user, order_id):
    row = db.execute("SELECT total,placed,cancelled FROM orders WHERE id=? AND user=?",
                     (order_id, user)).fetchone()
    if not row:
        raise Refused("Order not found")
    status = "CANCELLED" if row[2] else STAGES[min(int((time.time() - row[1]) // 30), 4)]
    return {"order_id": order_id, "status": status, "total": row[0]}

def cancel(user, order_id):
    if track(user, order_id)["status"] not in ("PLACED", "ACCEPTED"):
        raise Refused("Too late to cancel")
    db.execute("UPDATE orders SET cancelled=1 WHERE id=?", (order_id,))
    return track(user, order_id)
