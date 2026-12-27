import copy
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
import pytest

TWIGGY_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TWIGGY_DIR))

_orig_connect = sqlite3.connect
sqlite3.connect = lambda _path, *args, **kwargs: _orig_connect(":memory:", *args, **kwargs)
try:
    import core
    import agent
finally:
    sqlite3.connect = _orig_connect

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(token TEXT PRIMARY KEY, profile TEXT);
CREATE TABLE IF NOT EXISTS accounts(email TEXT PRIMARY KEY, salt TEXT, pw_hash TEXT, token TEXT);
CREATE TABLE IF NOT EXISTS carts(user TEXT, dish TEXT, qty INT, PRIMARY KEY(user,dish));
CREATE TABLE IF NOT EXISTS confirms(id TEXT PRIMARY KEY, user TEXT, cart TEXT, expires REAL);
CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, user TEXT, cart TEXT, total REAL, placed REAL, cancelled INT DEFAULT 0);
"""


def _chunks_for(text="", tool_calls=None):
    chunks = []
    if text:
        chunks.append(SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text, tool_calls=None))]))
    if tool_calls:
        deltas = [
            SimpleNamespace(
                index=i,
                id=f"call_{i}",
                function=SimpleNamespace(name=name, arguments=json.dumps(args)),
            )
            for i, (name, args) in enumerate(tool_calls)
        ]
        chunks.append(SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None, tool_calls=deltas))]))
    return chunks


class FakeLLM:
    def __init__(self, script):
        self.script = list(script)
        self.seen_messages = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.seen_messages.append(copy.deepcopy(kwargs.get("messages", [])))
        if not self.script:
            return iter(_chunks_for(text="Done."))
        step = self.script.pop(0)
        return iter(step() if callable(step) else step)


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    conn = sqlite3.connect(str(tmp_path / "agent_test.db"), check_same_thread=False, isolation_level=None)
    conn.executescript(SCHEMA)
    monkeypatch.setattr(core, "db", conn)
    agent.SESSIONS.clear()

    old_r, old_d = dict(core.RESTAURANTS), dict(core.DISHES)
    core.RESTAURANTS.clear()
    core.RESTAURANTS.update({
        "R1": {
            "id": "R1", "name": "Spice Garden", "city": "Bengaluru", "cuisine": "South Indian",
            "lat": 12.97, "lng": 77.59, "rating": 4.5, "is_open": True,
        }
    })
    core.DISHES.clear()
    core.DISHES.update({
        "D1": {
            "id": "D1", "restaurant_id": "R1", "name": "Plain Dosa", "price": 300,
            "veg_type": "veg", "jain_friendly": True, "allergens": [], "spice_level": 1, "prep_minutes": 10,
        },
        "D2": {
            "id": "D2", "restaurant_id": "R1", "name": "Peanut Idli", "price": 250,
            "veg_type": "veg", "jain_friendly": False, "allergens": ["peanut"], "spice_level": 2, "prep_minutes": 10,
        },
        "D4": {
            "id": "D4", "restaurant_id": "R1", "name": "Royal Veg Thali", "price": 1200,
            "veg_type": "veg", "jain_friendly": True, "allergens": [], "spice_level": 2, "prep_minutes": 20,
        },
    })
    yield conn
    conn.close()
    core.RESTAURANTS.clear()
    core.RESTAURANTS.update(old_r)
    core.DISHES.clear()
    core.DISHES.update(old_d)


def _user(allergens=None):
    return core.hashed(core.create_user({
        "diet": "veg", "allergens": allergens or [], "city": "Bengaluru", "budget": 500
    }))


def _collect(user, sid, msg, llm):
    return list(agent.run_chat(user, sid, msg, client=llm, model="fake"))


def test_refuse_place_order_without_preview():
    u = _user()
    core.add_to_cart(u, "D1", 1)
    llm = FakeLLM([
        _chunks_for(tool_calls=[("place_order", {"confirmation_id": "fake-id"})]),
        _chunks_for(text="I cannot place without preview."),
    ])
    events = _collect(u, "s1", "yes", llm)
    results = [d["text"] for e, d in events if e == "tool_result"]
    assert any("REFUSED" in r and "preview" in r.lower() for r in results)
    assert core.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_refuse_place_order_without_yes():
    u = _user()
    core.add_to_cart(u, "D1", 1)
    preview_id = core.preview(u)["confirmation_id"]

    # Preview ran on turn 1; trying to place on the same turn must fail.
    llm_t1 = FakeLLM([
        _chunks_for(tool_calls=[("preview_order", {})]),
        _chunks_for(tool_calls=[("place_order", {"confirmation_id": preview_id})]),
        _chunks_for(text="Your total is ₹300. Confirm?"),
    ])
    ev1 = _collect(u, "s2", "order dosa", llm_t1)
    res1 = [d["text"] for e, d in ev1 if e == "tool_result" and d["name"] == "place_order"]
    assert res1 and "REFUSED" in res1[0]
    assert core.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0

    # Turn 2 is not an affirmative ("maybe later") -> still refused.
    fresh_id = core.db.execute("SELECT id FROM confirms ORDER BY rowid DESC LIMIT 1").fetchone()[0]
    llm_t2 = FakeLLM([
        _chunks_for(tool_calls=[("place_order", {"confirmation_id": fresh_id})]),
        _chunks_for(text="Okay, waiting for yes."),
    ])
    ev2 = _collect(u, "s2", "maybe later", llm_t2)
    res2 = [d["text"] for e, d in ev2 if e == "tool_result"]
    assert res2 and "REFUSED" in res2[0]
    assert core.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0

    # Turn 3 says "haan" -> order goes through.
    llm_t3 = FakeLLM([
        _chunks_for(tool_calls=[("place_order", {"confirmation_id": fresh_id})]),
        _chunks_for(text="Order placed!"),
    ])
    _collect(u, "s2", "haan", llm_t3)
    assert core.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1


def test_refuse_over_2000_without_second_confirm():
    u = _user()
    core.add_to_cart(u, "D4", 2)  # ₹2,400

    # Turn 1: preview order (mentions ₹2,400).
    llm_t1 = FakeLLM([
        _chunks_for(tool_calls=[("preview_order", {})]),
        _chunks_for(text="Your cart has 2x Royal Veg Thali, total ₹2,400. Confirm?"),
    ])
    ev1 = _collect(u, "s3", "order 2 thalis", llm_t1)
    cid = core.db.execute("SELECT id FROM confirms ORDER BY rowid DESC LIMIT 1").fetchone()[0]

    # Turn 2: first "yes" -> MUST be refused because total > 2000 needs a second confirm.
    llm_t2 = FakeLLM([
        _chunks_for(tool_calls=[("place_order", {"confirmation_id": cid, "confirm_high_value": True})]),
        _chunks_for(text="Total is ₹2,400 (above ₹2,000). Please confirm again."),
    ])
    ev2 = _collect(u, "s3", "yes", llm_t2)
    res2 = [d["text"] for e, d in ev2 if e == "tool_result"]
    assert res2 and "REFUSED" in res2[0] and "2400" in res2[0]
    assert core.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0

    # Turn 3: second "yes" after amount was mentioned -> order placed!
    llm_t3 = FakeLLM([
        _chunks_for(tool_calls=[("place_order", {"confirmation_id": cid, "confirm_high_value": True})]),
        _chunks_for(text="Placed!"),
    ])
    _collect(u, "s3", "yes", llm_t3)
    row = core.db.execute("SELECT total FROM orders").fetchone()
    assert row is not None and row[0] == 2400


def test_refuse_over_2000_if_amount_not_mentioned():
    u = _user()
    core.add_to_cart(u, "D4", 2)  # ₹2,400

    _collect(u, "s4", "order 2 thalis", FakeLLM([
        _chunks_for(tool_calls=[("preview_order", {})]),
        _chunks_for(text="Ready to place. Confirm?"),
    ]))
    cid = core.db.execute("SELECT id FROM confirms ORDER BY rowid DESC LIMIT 1").fetchone()[0]

    # Turn 2: assistant forgets to mention ₹2,400.
    _collect(u, "s4", "yes", FakeLLM([
        _chunks_for(tool_calls=[("place_order", {"confirmation_id": cid, "confirm_high_value": True})]),
        _chunks_for(text="Are you really sure?"),
    ]))

    # Turn 3: user says "yes", still refused because amount wasn't mentioned.
    ev3 = _collect(u, "s4", "yes", FakeLLM([
        _chunks_for(tool_calls=[("place_order", {"confirmation_id": cid, "confirm_high_value": True})]),
        _chunks_for(text="Please confirm ₹2,400."),
    ]))
    res3 = [d["text"] for e, d in ev3 if e == "tool_result"]
    assert res3 and "REFUSED" in res3[0]
    assert core.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_core_refused_returned_as_tool_output():
    u = _user(allergens=["peanut"])
    llm = FakeLLM([
        _chunks_for(tool_calls=[("add_to_cart", {"dish_id": "D2", "quantity": 1})]),
        _chunks_for(text="Blocked due to peanut allergen."),
    ])
    ev = _collect(u, "s5", "add peanut idli", llm)
    res = [d["text"] for e, d in ev if e == "tool_result"]
    assert res and "REFUSED" in res[0] and "peanut" in res[0].lower()


def test_tool_loop_limited_to_8():
    u = _user()
    infinite = [_chunks_for(tool_calls=[("view_cart", {})]) for _ in range(12)]
    ev = _collect(u, "s6", "check cart forever", FakeLLM(infinite))
    calls = [d for e, d in ev if e == "tool_call"]
    assert len(calls) == 8
    assert ev[-1][0] == "done"
    reply = "".join(d["text"] for e, d in ev if e == "token")
    assert "maximum tool step limit" in reply


def test_step_limit_after_preview_returns_cart_summary():
    u = _user()
    core.add_to_cart(u, "D1", 2)  # ₹600
    script = [_chunks_for(tool_calls=[("preview_order", {})])]
    script += [_chunks_for(tool_calls=[("view_cart", {})]) for _ in range(10)]
    ev = _collect(u, "s6_preview", "order 2 plain dosa", FakeLLM(script))
    calls = [d for e, d in ev if e == "tool_call"]
    assert len(calls) == 8
    assert ev[-1][0] == "done"
    reply = "".join(d["text"] for e, d in ev if e == "token")
    assert "maximum tool step limit" not in reply
    assert "Plain Dosa" in reply
    assert "2x" in reply
    assert "600" in reply
    assert reply.endswith("Reply yes to place the order.")
    assert core.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_preserves_extra_content_thought_signature():
    u = _user()
    sig = {"google": {"thought_signature": "sig123"}}
    step1 = [
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id="call_sig",
                                function=SimpleNamespace(name="view_cart", arguments=""),
                                extra_content=sig,
                            ),
                            SimpleNamespace(
                                index=1,
                                id="call_plain",
                                function=SimpleNamespace(name="view_cart", arguments="{}"),
                            ),
                        ],
                    )
                )
            ]
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id=None,
                                function=SimpleNamespace(name="", arguments="{}"),
                                extra_content={"google": {"thought_signature": "should_not_override"}},
                            )
                        ],
                    )
                )
            ]
        ),
    ]
    llm = FakeLLM([step1, _chunks_for(text="Done.")])
    _collect(u, "s7", "show cart", llm)

    assert len(llm.seen_messages) == 2
    assistant_msgs = [m for m in llm.seen_messages[1] if m["role"] == "assistant" and "tool_calls" in m]
    assert len(assistant_msgs) == 1
    tool_calls = assistant_msgs[0]["tool_calls"]
    assert len(tool_calls) == 2
    assert tool_calls[0]["extra_content"] == sig
    assert "extra_content" not in tool_calls[1]


def test_llm_error_yields_error_then_done():
    u = _user()

    class FailingLLM:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, **kwargs):
            raise RuntimeError("429 quota exceeded secret-api-key-123")

    events = _collect(u, "s_err", "hello", FailingLLM())
    assert len(events) >= 2
    assert events[-2][0] == "error"
    assert events[-1][0] == "done"
    msg = events[-2][1]["message"]
    assert "secret-api-key-123" not in msg
    assert "quota" in msg.lower()
