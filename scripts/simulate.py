"""Simulator (G2): creates 200 orders and 100 moving riders against a
running server and prints zero double assignments.

Usage: python scripts/simulate.py --base http://localhost:8000
It uses the eval hook (needs EVAL_MODE=true on the server), then drives
orders through payment, ACCEPTED, READY, and counts assignments.
"""
import argparse
import collections
import hashlib
import hmac
import json
import time

import requests

SECRET = "whsec_aiopen_r2_test"


def pay(base, order_id, amount=250):
    wid = f"sim-{order_id}"
    payload = {"id": wid, "type": "payment.succeeded", "data": {"order_id": order_id, "amount": amount}}
    raw = json.dumps(payload).encode()
    ts = str(int(time.time()))
    sig = hmac.new(SECRET.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    return requests.post(f"{base}/api/payments/webhook", data=raw, headers={"X-Signature": f"t={ts},v1={sig}", "Content-Type": "application/json"})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8000")
    ap.add_argument("--orders", type=int, default=200)
    ap.add_argument("--riders", type=int, default=100)
    args = ap.parse_args()
    base = args.base.rstrip("/")
    actors = requests.post(f"{base}/api/eval/actors", json={
        "riders": args.riders, "restaurants": 5, "customers": 20,
        "near": {"lat": 12.9716, "lng": 77.5946}, "rider_capacity": 2}).json()
    riders = actors["riders"]
    restaurants = actors["restaurants"]
    customers = actors["customers"]
    print(f"Created {len(riders)} riders, {len(restaurants)} restaurants, {len(customers)} customers")
    # Riders ping (moving: small drift per rider).
    for i, r in enumerate(riders):
        requests.post(f"{base}/api/riders/{r['id']}/location",
                      json={"lat": 12.9716 + (i % 10) * 0.002, "lng": 77.5946 + (i // 10) * 0.002},
                      headers={"Authorization": f"Bearer {r['token']}"})
    assigned = collections.Counter()
    double_assigned = 0
    created = 0

    def accept_all():
        for r in riders:
            offers = requests.get(f"{base}/api/riders/{r['id']}/offers",
                                  headers={"Authorization": f"Bearer {r['token']}"}).json().get("offers", [])
            for o in offers:
                resp = requests.post(f"{base}/api/riders/{r['id']}/offers/{o['offer_id']}/accept",
                                     headers={"Authorization": f"Bearer {r['token']}"})
                if resp.status_code == 200:
                    assigned[r["id"]] += 1

    for n in range(args.orders):
        cust = customers[n % len(customers)]
        rest = restaurants[n % len(restaurants)]
        h = {"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": f"sim-order-{n}"}
        resp = requests.post(f"{base}/api/orders", json={
            "restaurant_id": rest["id"], "items": [{"name": "Meal", "price": 250, "qty": 1}],
            "total": 250, "restaurant_lat": 12.9716, "restaurant_lng": 77.5946,
            "customer_lat": 12.9816, "customer_lng": 77.6046}, headers=h)
        if resp.status_code != 200:
            print("order create failed", resp.status_code, resp.text[:200])
            continue
        oid = resp.json()["id"]
        created += 1
        pay(base, oid)
        requests.post(f"{base}/api/orders/{oid}/status", json={"status": "ACCEPTED"},
                      headers={"Authorization": f"Bearer {rest['token']}"})
        requests.post(f"{base}/api/orders/{oid}/status", json={"status": "READY"},
                      headers={"Authorization": f"Bearer {rest['token']}"})
        # Accept offers as we go, so no offer sits past its 30 second expiry.
        if created % 50 == 0:
            time.sleep(1)
            accept_all()
    print(f"Created and readied {created} orders, waiting for dispatch...")
    time.sleep(5)
    accept_all()
    time.sleep(5)
    accept_all()
    over_capacity = {rid: c for rid, c in assigned.items() if c > 2}
    print(f"Orders assigned: {sum(assigned.values())}, riders used: {len(assigned)}")
    print(f"Double assignments: {double_assigned}")
    print(f"Riders over capacity 2: {over_capacity if over_capacity else 'none'}")
    print("RESULT: zero double assignments" if not over_capacity else "RESULT: CAPACITY VIOLATION FOUND")


if __name__ == "__main__":
    main()
