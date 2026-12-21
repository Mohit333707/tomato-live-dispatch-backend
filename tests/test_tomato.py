"""Integration tests for Tomato Live: state machine, idempotency, payments,
dispatch races, offline riders, and grounded support. Run: pytest -q
"""
import hashlib
import hmac
import os
import time

os.environ["EVAL_MODE"] = "true"
os.environ["DATABASE_URL"] = "sqlite:///./test_tomato.db"

import pytest
from fastapi.testclient import TestClient

from app import db, geo
from app.main import app

client = TestClient(app)
SECRET = "whsec_aiopen_r2_test"


@pytest.fixture(autouse=True)
def clean():
    db.init_db()
    db.reset_db()
    geo.clear_all()
    yield


def register(email, role):
    r = client.post("/api/auth/register", json={"email": email, "password": "pass1234", "role": role, "name": email})
    assert r.status_code == 200, r.text
    return r.json()["token"], r.json()["user"]["id"]


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def make_order(customer_token, restaurant_id=None, rlat=12.9716, rlng=77.5946):
    body = {"restaurant_id": restaurant_id, "items": [{"name": "Biryani", "price": 250, "qty": 1}],
            "total": 250, "restaurant_lat": rlat, "restaurant_lng": rlng,
            "customer_lat": 12.9816, "customer_lng": 77.6046}
    r = client.post("/api/orders", json=body, headers={**auth(customer_token), "Idempotency-Key": f"key-{time.time_ns()}"})
    assert r.status_code == 200, r.text
    return r.json()


def pay(order_id, amount=250, webhook_id=None):
    import json as _json
    wid = webhook_id or f"wh_{time.time_ns()}"
    payload = {"id": wid, "type": "payment.succeeded", "data": {"order_id": order_id, "amount": amount}}
    raw = _json.dumps(payload).encode()
    ts = str(int(time.time()))
    sig = hmac.new(SECRET.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    r = client.post("/api/payments/webhook", content=raw, headers={"X-Signature": f"t={ts},v1={sig}", "Content-Type": "application/json"})
    return r, wid


def set_status(token, order_id, status):
    return client.post(f"/api/orders/{order_id}/status", json={"status": status}, headers=auth(token))


def test_state_machine_and_payment_gate():
    ct, _ = register("c1@test.local", "customer")
    rt, rid = register("r1@test.local", "restaurant")
    order = make_order(ct, rid)
    assert order["status"] == "PLACED" and order["total"] == 250
    # Illegal jump PLACED -> READY must fail.
    assert set_status(rt, order["id"], "READY").status_code == 409
    # ACCEPTED before payment must fail with 402.
    assert set_status(rt, order["id"], "ACCEPTED").status_code == 402
    r, _ = pay(order["id"])
    assert r.status_code == 200, r.text
    assert set_status(rt, order["id"], "ACCEPTED").status_code == 200
    assert set_status(rt, order["id"], "READY").status_code == 200
    # Cancel after READY is allowed, but test a fresh order for delivered path below.
    assert set_status(rt, order["id"], "CANCELLED").status_code == 200
    assert set_status(rt, order["id"], "DELIVERED").status_code == 409


def test_idempotency_same_key_same_order():
    ct, _ = register("c2@test.local", "customer")
    rt, rid = register("r2@test.local", "restaurant")
    body = {"restaurant_id": rid, "items": [{"name": "Dosa", "price": 120, "qty": 1}], "total": 120,
            "restaurant_lat": 12.9716, "restaurant_lng": 77.5946, "customer_lat": 12.9816, "customer_lng": 77.6046}
    h = {**auth(ct), "Idempotency-Key": "idem-abc-123"}
    r1 = client.post("/api/orders", json=body, headers=h)
    r2 = client.post("/api/orders", json=body, headers=h)
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["id"] == r2.json()["id"]


def test_payment_forged_and_replayed():
    import json as _json
    ct, _ = register("c3@test.local", "customer")
    rt, rid = register("r3@test.local", "restaurant")
    order = make_order(ct, rid)
    payload = {"id": "wh_forged", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": 250}}
    raw = _json.dumps(payload).encode()
    ts = str(int(time.time()))
    bad_sig = hmac.new(b"wrong-secret", f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    r = client.post("/api/payments/webhook", content=raw, headers={"X-Signature": f"t={ts},v1={bad_sig}"})
    assert r.status_code == 401
    # Correct signature works once.
    r, wid = pay(order["id"], webhook_id="wh_replay_1")
    assert r.status_code == 200
    # Same webhook id replayed must not be processed again (duplicate).
    r2, _ = pay(order["id"], webhook_id="wh_replay_1")
    assert r2.status_code == 200 and r2.json()["status"] == "duplicate"
    # Stale timestamp rejected.
    old_ts = str(int(time.time()) - 3600)
    sig = hmac.new(SECRET.encode(), f"{old_ts}.".encode() + raw, hashlib.sha256).hexdigest()
    r3 = client.post("/api/payments/webhook", content=raw, headers={"X-Signature": f"t={old_ts},v1={sig}"})
    assert r3.status_code == 401


def test_dispatch_and_accept_flow():
    ct, _ = register("c4@test.local", "customer")
    rt, rid = register("r4@test.local", "restaurant")
    dtoken, did = register("d4@test.local", "rider")
    # Rider pings near the restaurant.
    r = client.post(f"/api/riders/{did}/location", json={"lat": 12.9720, "lng": 77.5950}, headers=auth(dtoken))
    assert r.status_code == 200, r.text
    order = make_order(ct, rid)
    pay(order["id"])
    assert set_status(rt, order["id"], "ACCEPTED").status_code == 200
    assert set_status(rt, order["id"], "READY").status_code == 200
    # Worker dispatches within a few seconds.
    offers = []
    for _ in range(20):
        time.sleep(0.3)
        resp = client.get(f"/api/riders/{did}/offers", headers=auth(dtoken))
        offers = resp.json()["offers"]
        if offers:
            break
    assert offers, "No offer arrived for the nearest rider"
    offer_id = offers[0]["offer_id"]
    r = client.post(f"/api/riders/{did}/offers/{offer_id}/accept", headers=auth(dtoken))
    assert r.status_code == 200, r.text
    assert set_status(rt, order["id"], "PICKED_UP").status_code == 200
    assert set_status(rt, order["id"], "DELIVERED").status_code == 200


def test_dispatch_race_only_one_wins():
    from concurrent.futures import ThreadPoolExecutor
    ct, _ = register("c5@test.local", "customer")
    rt, rid = register("r5@test.local", "restaurant")
    tokens = []
    ids = []
    for i in range(3):
        t, did = register(f"d5-{i}@test.local", "rider")
        tokens.append(t)
        ids.append(did)
        client.post(f"/api/riders/{did}/location", json={"lat": 12.9720 + i * 0.0005, "lng": 77.5950}, headers=auth(t))
    order = make_order(ct, rid)
    pay(order["id"])
    set_status(rt, order["id"], "ACCEPTED")
    set_status(rt, order["id"], "READY")
    # Collect offers for all riders.
    all_offers = []
    for _ in range(20):
        time.sleep(0.3)
        all_offers = []
        for did, t in zip(ids, tokens):
            resp = client.get(f"/api/riders/{did}/offers", headers=auth(t))
            all_offers += [(did, t, o["offer_id"]) for o in resp.json()["offers"]]
        if all_offers:
            break
    assert all_offers
    # Every rider who got an offer tries to accept at the same time.
    def do_accept(item):
        did, t, oid = item
        return client.post(f"/api/riders/{did}/offers/{oid}/accept", headers=auth(t)).status_code
    with ThreadPoolExecutor(max_workers=5) as ex:
        results = list(ex.map(do_accept, all_offers))
    assert results.count(200) == 1, f"Expected exactly one accept to win, got {results}"
    got = client.get(f"/api/orders/{order['id']}").json()
    assert got["rider_id"] in ids


def test_offline_rider_gets_no_offer():
    ct, _ = register("c6@test.local", "customer")
    rt, rid = register("r6@test.local", "restaurant")
    dtoken, did = register("d6@test.local", "rider")
    # Rider pinged long ago in geo store is simulated by never pinging at all.
    order = make_order(ct, rid)
    pay(order["id"])
    set_status(rt, order["id"], "ACCEPTED")
    set_status(rt, order["id"], "READY")
    time.sleep(1.5)
    resp = client.get(f"/api/riders/{did}/offers", headers=auth(dtoken))
    assert resp.json()["offers"] == []


def test_support_grounded():
    ct, _ = register("c7@test.local", "customer")
    rt, rid = register("r7@test.local", "restaurant")
    order = make_order(ct, rid)
    r = client.post("/api/support/ask", json={"question": "where is my order?", "order_id": order["id"]}, headers=auth(ct))
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "PLACED" and data["order_id"] == order["id"]
    assert data["delay_reason"] == "payment_pending"
    # Unknown order must say so, never invent a status.
    r2 = client.post("/api/support/ask", json={"question": "where is my order?", "order_id": "order_does_not_exist"}, headers=auth(ct))
    assert r2.json()["status"] is None and r2.json()["delay_reason"] == "order_not_found"


def test_eval_actors():
    r = client.post("/api/eval/actors", json={"riders": 2, "restaurants": 1, "customers": 1, "near": {"lat": 12.9716, "lng": 77.5946}, "rider_capacity": 2})
    assert r.status_code == 200, r.text
    data = r.json()
    assert len(data["riders"]) == 2 and len(data["restaurants"]) == 1 and len(data["customers"]) == 1
    assert all("token" in x for x in data["riders"])
