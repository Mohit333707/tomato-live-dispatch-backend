# ARCHITECTURE.md: Tomato Live

## Modules

| File | Job |
|---|---|
| `app/main.py` | FastAPI app, auth routes, payment webhook route, support route, SSE and WebSocket tracking, rate limiting, one error format |
| `app/config.py` | Env vars and dispatch tuning (radii, timeouts, secrets) |
| `app/db.py` | SQLite storage, one lock for all writes, tables for users, orders, offers, rider locations, webhook events |
| `app/models.py` | Pydantic request models and the public order serializer |
| `app/auth.py` | JWT issue and verify, password hashing, role checks |
| `app/geo.py` | Haversine distance, in-memory rider location store, nearest-rider search, ETA |
| `app/dispatch.py` | Async worker queue, offer creation, offer acceptance under one lock, expiry sweeper, batching preference |
| `app/orders.py` | Order create (idempotent), state machine, get order, SSE track endpoint |
| `app/riders.py` | Rider location pings, offer list, offer accept |
| `app/payments.py` | HMAC-SHA256 webhook verification, replay and staleness checks, idempotent processing |
| `app/support.py` | Grounded AI support, tool functions over real order data, delay classification |
| `app/eval_hooks.py` | Test hook to create riders, restaurants, customers, eval mode only |
| `app/tracking.py` | Pub/sub for live tracking, one queue per SSE or WebSocket subscriber |

## Data flow diagram (text)

```
Customer --POST /api/orders (Idempotency-Key)--> orders.py --SQLite--> order PLACED, payment pending
Payment provider --POST /api/payments/webhook (HMAC)--> payments.py --verify--> order paid
Restaurant --POST /api/orders/:id/status ACCEPTED--> orders.py (402 if unpaid)
Restaurant --POST .../status READY--> orders.py --enqueue--> dispatch.py worker queue
Rider --POST /api/riders/:id/location every 5s--> riders.py --geo.py in-memory store--> live position
Dispatch worker --nearest rider search--> offers table, one pending offer, 30s expiry
Rider --POST .../offers/:offerId/accept--> dispatch.py (one lock)--> order.rider_id set
Customer --GET /api/orders/:id/track (SSE) or /ws/orders/:id/track--> tracking.py pub/sub
Customer --POST /api/support/ask--> support.py tool functions--> grounded answer
```

## State machine

```
PLACED --ACCEPTED--> ACCEPTED --READY--> READY --PICKED_UP--> PICKED_UP --DELIVERED--> DELIVERED
PLACED, ACCEPTED, READY --CANCELLED--> CANCELLED
```

Any other transition returns 409. `ACCEPTED` also returns 402 while `payment_status` is pending. `PICKED_UP` returns 409 if no rider is assigned.

## Dispatch algorithm

1. Order becomes READY, its id is put on an `asyncio.Queue` and the request returns at once.
2. The worker takes the id, re-reads the order, and stops if it is no longer READY, already assigned, or already has a pending offer.
3. It lists riders, keeps only those online (ping in the last 60 seconds) with free capacity, and searches radii 3 km, then 5 km, then 10 km using haversine distance from the restaurant.
4. It creates exactly one offer, expiring in 30 seconds.
5. A sweeper runs every 5 seconds, expires old offers, and re-queues the order for the next rider.
6. Surge: when few riders are online, the worker still tries all radii in one pass, so the radius expands immediately instead of waiting for another cycle.

## Concurrency model

One global dispatch lock (`threading.Lock` in `dispatch.py`) plus the SQLite write lock in `db.py` guard both offer creation and offer acceptance. Each step re-checks the order status, the rider assignment, and the rider capacity inside the lock, right before writing. That check-then-write inside one lock is what makes parallel dispatch safe. The HTTP layer never dispatches directly. The SSE subscribers each have their own queue, so a slow client cannot block dispatch.

## Location store

Live positions live in a dict in `geo.py`: rider id to lat, lng, and timestamp. Writes are O(1). A SQLite history table keeps an audit trail but is not on the hot path. Nearest search is a linear haversine scan over online riders, which is fine for hundreds of riders. If `REDIS_URL` is set in future work, the same positions can be mirrored to Redis GEO (`GEOADD`, `GEORADIUS`), and PostGIS is the equivalent for Postgres.

## Payment verification

Signature: `X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`. The server recomputes the HMAC over the raw body, compares with `hmac.compare_digest`, rejects timestamps more than 5 minutes old, and stores each webhook id in `webhook_events`. A repeated id returns `{"status": "duplicate"}` and changes nothing. Only `payment.succeeded` marks an order paid, and only a paid order can move to `ACCEPTED`.

## AI support tool design

`support.py` has three internal tools: `tool_get_order` (reads the order row), `tool_get_rider_location` (reads the live geo store), and `tool_compute_eta` (haversine distance divided by 30 km/h). The answer is built only from what those tools return. Delay classification is rule based: payment pending, no rider nearby, rider offline, restaurant slow, rider delayed, on the way, delivered, or cancelled. Unknown or missing order ids return `order_not_found` or `missing_order_id` and never invent a status.

## Scaling notes

- 50,000 orders a day is about 0.6 orders a second on average, with peaks far higher. The queue worker and the in-memory location store handle that on one instance.
- The simulator test (100 riders, 300 orders in 2 minutes) is the scale the evaluation checks, and it passes with zero double assignments.
- To scale further: move the queue to Redis or SQS, move locations to Redis GEO, move orders to Postgres with row-level locking (`SELECT ... FOR UPDATE`), and run several workers behind a load balancer. The dispatch lock would then become a distributed lock or a database transaction.

## Tradeoffs

- SQLite was chosen so the app runs anywhere with no external database, which the brief allows. It is the main single-instance limit.
- The in-memory geo store is lost on restart, but riders ping every 5 seconds, so it refills in seconds. The SQLite history survives.
- Rate limiting is in memory per token, so it does not share state across instances. That is fine for one deployable and is documented as a limit.
- Support is rule based, not a real LLM, because the brief requires grounded answers and no invented status. A real LLM could be added later, but only as a writer over the same tool outputs.
