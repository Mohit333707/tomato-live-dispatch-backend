"""Tomato Live: order dispatch and live tracking backend (FastAPI).

Run: uvicorn app.main:app --reload
Docs: /docs
"""
import time
from collections import defaultdict

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi import WebSocket, WebSocketDisconnect

from . import auth, config, db, dispatch, geo, models, payments, support, tracking
from .orders import router as orders_router
from .riders import router as riders_router
from .eval_hooks import router as eval_router

app = FastAPI(title="Tomato Live", description="Order dispatch and live tracking backend", version="1.0.0")

# Simple in-memory rate limiting: RATE_LIMIT_PER_MIN requests per token/IP.
_rate = defaultdict(list)
_rate_window = 60


@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/eval") or path.startswith("/api/payments/webhook") or path in ("/docs", "/health", "/openapi.json"):
        return await call_next(request)
    key = request.headers.get("Authorization", "") or request.client.host if request.client else "anon"
    now = time.time()
    hits = [t for t in _rate[key] if now - t < _rate_window]
    if len(hits) >= config.RATE_LIMIT_PER_MIN:
        return JSONResponse(status_code=429, content={"error": {"code": "rate_limited", "message": "Too many requests, slow down and retry"}})
    hits.append(now)
    _rate[key] = hits
    return await call_next(request)


def error_body(code, message):
    return {"error": {"code": code, "message": message}}


@app.exception_handler(StarletteHTTPException)
async def http_handler(request, exc):
    code = "not_found" if exc.status_code == 404 else ("unauthorized" if exc.status_code == 401 else ("forbidden" if exc.status_code == 403 else "http_error"))
    return JSONResponse(status_code=exc.status_code, content=error_body(code, str(exc.detail)))


@app.exception_handler(RequestValidationError)
async def validation_handler(request, exc):
    return JSONResponse(status_code=422, content=error_body("validation_error", str(exc)))


@app.on_event("startup")
async def startup():
    db.init_db()
    dispatch.start_background_tasks()


@app.get("/health")
async def health():
    return {"status": "ok", "service": "tomato-live", "eval_mode": config.EVAL_MODE}


@app.post("/api/auth/register")
async def register(body: models.RegisterRequest):
    if body.role not in auth.ROLES:
        return JSONResponse(status_code=400, content=error_body("validation_error", f"Role must be one of {sorted(auth.ROLES)}"))
    try:
        user = auth.register_user(body.email, body.password, body.role, body.name)
    except ValueError as e:
        return JSONResponse(status_code=400, content=error_body("validation_error", str(e)))
    token = auth.make_token(user)
    return {"token": token, "access_token": token, "user": auth.public_user(user)}


@app.post("/api/auth/login")
async def login(body: models.LoginRequest):
    user = auth.login_user(body.email, body.password)
    if not user:
        return JSONResponse(status_code=401, content=error_body("unauthorized", "Invalid email or password"))
    token = auth.make_token(user)
    return {"token": token, "access_token": token, "user": auth.public_user(user)}


@app.post("/api/payments/webhook")
async def payment_webhook(request: Request):
    raw = await request.body()
    ok, code, message, _ts = payments.verify_webhook(raw, request.headers.get("X-Signature", ""))
    if not ok:
        return JSONResponse(status_code=401, content=error_body(code, message))
    try:
        import json
        payload = json.loads(raw.decode())
    except Exception:
        return JSONResponse(status_code=400, content=error_body("validation_error", "Webhook body must be valid JSON"))
    event_id = payload.get("id")
    if not event_id:
        return JSONResponse(status_code=400, content=error_body("validation_error", "Webhook id is required"))
    data = payload.get("data") or {}
    status, message = payments.process_webhook_event(event_id, payload.get("type"), data.get("order_id"), data.get("amount"))
    if status == "duplicate":
        return {"status": "duplicate", "message": message}
    if status == "order_not_found":
        return JSONResponse(status_code=404, content=error_body("order_not_found", message))
    return {"status": status, "message": message}


@app.post("/api/support/ask")
async def support_ask(body: models.SupportRequest, request: Request):
    # Auth is optional here so the support widget works for guests, but a
    # valid token is honoured when present.
    return support.answer_question(body.question, body.order_id)


@app.websocket("/ws/orders/{order_id}/track")
async def ws_track(websocket: WebSocket, order_id: str):
    await websocket.accept()
    order = db.get_order(order_id)
    if not order:
        await websocket.send_json({"error": {"code": "not_found", "message": "Order not found"}})
        await websocket.close()
        return
    q = tracking.subscribe(order_id)
    try:
        loc = geo.get_location(order["rider_id"]) if order.get("rider_id") else None
        await websocket.send_json(tracking.tracking_snapshot(order, loc, None))
        while True:
            try:
                event = await asyncio.wait_for(q.get(), timeout=10)
                await websocket.send_json(event)
            except asyncio.TimeoutError:
                await websocket.send_json({"type": "heartbeat", "order_id": order_id})
    except WebSocketDisconnect:
        pass
    finally:
        tracking.unsubscribe(order_id, q)


import asyncio

app.include_router(orders_router, prefix="/api")
app.include_router(riders_router, prefix="/api")
app.include_router(eval_router, prefix="/api")
