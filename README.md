# Tomato Live: order dispatch and live tracking backend

Tomato does 50,000 orders a day in one city. This backend assigns the nearest free rider within seconds when food is ready, never assigns one order to two riders, never overloads a rider, and lets the customer watch the rider move live with an ETA that updates.

## What you built, in 3 lines

Tomato Live is a FastAPI backend that takes orders, verifies payment by signed webhook, dispatches the nearest online rider through an async worker with race-safe offers, and streams live rider location plus ETA over SSE and WebSocket. It is built with Python, FastAPI, SQLite, an in-memory GEO store with haversine search, JWT auth, and pytest integration tests for dispatch races. Next, add Redis GEO and Postgres for multi-instance scale, and a small customer tracking page.

## How to run locally in 5 steps

1. `python -m venv .venv && source .venv/bin/activate` (Windows: `.venv\Scripts\activate`)
2. `pip install -r requirements.txt`
3. `cp .env.example .env`
4. `EVAL_MODE=true uvicorn app.main:app --reload --port 8000`
5. Open `http://localhost:8000/docs` for the interactive API docs.

## Environment variables

| Variable | Default | What it does |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./tomato_live.db` | SQLite file for orders, users, offers, payments |
| `JWT_SECRET` | dev secret | Secret for signing JWT tokens, change in production |
| `WEBHOOK_SECRET` | `whsec_aiopen_r2_test` | Secret for verifying the payment webhook HMAC |
| `EVAL_MODE` / `ENABLE_EVAL` | false | Set to `true` to enable `POST /api/eval/actors` (test hook) |
| `REDIS_URL` | empty | Optional, reserved for Redis GEO mirroring, app runs without it |
| `RATE_LIMIT_PER_MIN` | 300 | Requests per minute per token |
| `PORT` | 8000 | Server port |

## API table

| Method and path | Auth | What it does |
|---|---|---|
| `POST /api/auth/register` | No | Register as customer, restaurant, rider, or admin, returns JWT |
| `POST /api/auth/login` | No | Login, returns JWT |
| `POST /api/orders` | Customer | Create order, send `Idempotency-Key` header, returns order with `id`, `status`, `total` |
| `GET /api/orders/:id` | Optional | Get one order |
| `POST /api/orders/:id/status` | Any role | Move the order state machine, see below |
| `POST /api/riders/:id/location` | Rider | Ping rider location (`lat`, `lng`), every 5 seconds |
| `GET /api/riders/:id/offers` | Rider | List pending offers, `{"offers": [{"offer_id", "order_id"}]}` |
| `POST /api/riders/:id/offers/:offerId/accept` | Rider | Accept an offer, only one rider can win |
| `GET /api/orders/:id/track` | Optional | Live tracking over SSE, rider location and ETA |
| `GET /ws/orders/:id/track` | WebSocket | Same live tracking over WebSocket |
| `POST /api/payments/webhook` | HMAC signature | Payment provider webhook, see below |
| `POST /api/support/ask` | Optional | Grounded AI support, answers only from real order data |
| `POST /api/eval/actors` | No, eval mode only | Create test riders, restaurants, customers, returns ids and tokens |
| `GET /health` | No | Health check |
| `GET /docs` | No | OpenAPI docs |

All errors use one format: `{"error": {"code": "...", "message": "..."}}`.

## Auth flow

Register with `POST /api/auth/register` and a role of `customer`, `restaurant`, `rider`, or `admin`. You get a JWT token. Send it as `Authorization: Bearer <token>` on every protected call. A rider can only ping their own location and accept their own offers.

## Order flow with payment

1. Customer creates an order with an `Idempotency-Key` header. The order is `PLACED` with `payment_status` pending. Sending the same key again returns the same order, never a duplicate.
2. The mock payment provider calls `POST /api/payments/webhook` with body `{"id", "type": "payment.succeeded", "data": {"order_id", "amount"}}` and header `X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`. The server verifies the signature, rejects forged, replayed, and stale (older than 5 minutes) webhooks, and marks the order paid.
3. Restaurant moves the order to `ACCEPTED`. This returns `402` until payment succeeds, so an order is only accepted after payment succeeds.
4. Restaurant moves it to `READY`. The async dispatch worker offers it to the nearest online rider.
5. Rider accepts within 30 seconds, then the order moves `READY` to `PICKED_UP` to `DELIVERED`.
6. The customer watches it live at `GET /api/orders/:id/track` (SSE) or the WebSocket.

State machine: `PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED`. Cancel is allowed only from `PLACED`, `ACCEPTED`, or `READY`, never after `PICKED_UP`. Illegal transitions return `409`.

## Dispatch design

When an order becomes `READY`, its id goes on an `asyncio.Queue`. A background worker (never the HTTP request) picks it up, finds the nearest online rider in 3 km, then 5 km, then 10 km, and creates one offer that expires in 30 seconds. If it expires, a sweeper re-queues the order for the next rider. Riders silent for 60 seconds are offline and never offered orders. Rider capacity defaults to 2. Batching bonus: a rider already carrying one order from the same restaurant is preferred for a second order from that restaurant. Surge bonus: when many orders are READY and few riders are online, the radius expands to 10 km faster (the worker tries all radii in one pass instead of waiting). See `ARCHITECTURE.md` for the full design.

## Test hooks

Set `EVAL_MODE=true` (or `ENABLE_EVAL=true`) to enable `POST /api/eval/actors`. Send `{"riders": n, "restaurants": n, "customers": n, "near": {"lat", "lng"}, "rider_capacity": 2}` and you get back `{"riders": [{"id", "token", "capacity"}], "restaurants": [{"id", "token"}], "customers": [{"id", "token"}]}`. Riders are placed near the given point and marked online. The webhook secret on the deployment must be `whsec_aiopen_r2_test` so the tests can sign events.

## Tests

Run `pytest -q`. Tests cover the state machine, the payment gate, idempotency, forged and replayed webhooks, dispatch and accept flow, a parallel-accept race (only one rider wins), offline riders, grounded support, and the eval hook. Simulator: start the server with `EVAL_MODE=true`, then run `python scripts/simulate.py`, which creates 200 orders and 100 moving riders and prints double assignments (expected zero).

## Deployment (Render, free tier)

1. Push this repo to GitHub and create a Render Web Service from it (or use `render.yaml`, it is included).
2. Build command: `pip install -r requirements.txt`. Start command: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`.
3. Set env vars on Render: `EVAL_MODE=true`, `WEBHOOK_SECRET=whsec_aiopen_r2_test`, `JWT_SECRET` to a long random value, `RATE_LIMIT_PER_MIN=300`.
4. Deploy, open the live URL, check `/health` returns `{"status": "ok"}`, and check `/docs` loads.
5. Keep the service up until 31 Jan 2027. Note: Render free tier sleeps after inactivity, so the first request after a pause can be slow. That is normal for the free tier, and the app still works.

## Walkthrough Q and A (in simple English)

**How do you prevent double assignment?**
One global dispatch lock guards offer creation and offer acceptance. Both steps re-check the order and the rider capacity inside the same lock, in one database transaction. So even if two riders accept at the same moment, only the first one passes the check, the second gets a 409 error. The tests prove this with parallel accepts.

**What happens when a rider accepts after the timeout?**
The offer expires after 30 seconds. A late accept gets a 410 error, the offer is marked expired, and the order is offered to the next nearest rider. The late rider never gets the order.

**How do location writes scale?**
Rider pings go to an in-memory dict, which is an O(1) write, not a database write per ping. The database only keeps a history row. Nearest-rider search is a haversine scan over online riders, which is fast for hundreds of riders. For thousands of riders, the next step is Redis GEO or PostGIS, which is documented in ARCHITECTURE.md.

**Why is dispatch async, not inside the HTTP request?**
If dispatch ran inside the request, a slow rider search would block the restaurant and could time out. The request only enqueues the order id and returns fast. The worker does the search in the background.

**How does the payment webhook stay safe?**
We check the HMAC signature with the shared secret, reject timestamps older than 5 minutes, and store every webhook id, so a replayed event is answered as duplicate and never applied twice.
