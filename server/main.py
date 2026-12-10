"""
FastAPI application entrypoint for the UFAMeasy machine server.

Creates the API application, starts the MQTT bridge during application
startup, and exposes lightweight state and health-style endpoints. This
module connects the HTTP layer to the shared in-memory state store.
"""

import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from server.state_store import state
from contextlib import asynccontextmanager
from server.mqtt_client import start_mqtt
from server.routes import router
from server.customer_routes import router as customer_router
from server.ws_manager import manager
from server.db import init_db
from server.db import insert_net_event, mark_rmc_inflight_unknown
from server.rmc_service import rmc_service
from server import db as server_db
from server import security
from server.security import (
    CurrentUser,
    VIEW_CUSTOMER_DASHBOARD,
    VIEW_DIAGNOSTICS,
    VIEW_MAIN_DASHBOARD,
    user_from_request,
)
from server.auth import (
    AUTH_COOKIE_NAME,
    CONTROL_COOKIE_NAME,
    ControlUnlockRequest,
    LoginRequest,
    clear_failed_control_unlocks,
    cookie_secure,
    control_password_matches,
    create_control_token,
    _unlock_failures,
    _unlock_failures_lock,
    failed_control_unlock_retry_after,
    get_control_session,
    require_auth,
    validate_jwt_secret,
)


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Start background services for the FastAPI application lifecycle.

    Args:
        app: FastAPI application instance receiving the lifecycle hook.

    Yields:
        None while the application is running.

    Side Effects:
        Starts the MQTT network loop in a background thread.
    """
    # MQTT must start before requests are served so API reads see live updates.
    try:
        validate_jwt_secret()
    except RuntimeError as exc:
        raise RuntimeError("UFAM_JWT_SECRET must be set in .env or the environment") from exc
    init_db()
    mark_rmc_inflight_unknown()
    server_db.purge_expired_login_sessions()
    if server_db.count_users() == 0:
        logger.warning(
            "No user accounts exist yet. Create the first admin with: "
            'python -m server.manage create-user --username "<name>" --role super_admin'
        )
    from server import customer_config, customer_stats
    server_db.ensure_telemetry_db(customer_config.TELEMETRY_DB_PATH)
    if customer_config.CUSTOMER_DEVICE_ID:
        try:
            customer_stats.seed_machine_status(customer_config.CUSTOMER_DEVICE_ID)
        except customer_stats.CustomerDataError:
            pass
    start_mqtt()
    telemetry_task = asyncio.create_task(_customer_telemetry_notifications())
    try:
        yield
    finally:
        if telemetry_task is not None:
            telemetry_task.cancel()
            try:
                await telemetry_task
            except asyncio.CancelledError:
                pass

_docs_enabled = os.getenv("UFAMEASY_DOCS") == "1"

# ---------------------------------------------------------------------------
# Role-aware live updates
# Internal staff (main dashboard) receive every MQTT broadcast.  Customer
# connections receive only a summarised status for their own machine.
# ---------------------------------------------------------------------------

_raw_manager_broadcast = manager.broadcast
_last_customer_ws_state: dict[str, tuple[str | None, Any, Any]] = {}


def _customer_ws_payload(device_id: str) -> dict[str, Any]:
    from server import customer_stats

    with customer_stats.device_scope(device_id):
        return customer_stats.customer_ws_status(device_id)


def _customer_state_key(payload: dict[str, Any]) -> tuple[str | None, Any, Any]:
    return (payload.get("device_id"), payload.get("status"), payload.get("loaded_file"))


def _is_internal_connection(meta: dict) -> bool:
    return bool(meta.get("internal"))


async def _push_customer_state(device_id: str, *, force: bool = False) -> None:
    payload = await asyncio.to_thread(_customer_ws_payload, device_id)
    state_key = _customer_state_key(payload)
    if not force and _last_customer_ws_state.get(device_id) == state_key:
        return
    _last_customer_ws_state[device_id] = state_key
    await _raw_manager_broadcast(payload, predicate=lambda meta: meta.get("customer_device") == device_id)


async def _role_aware_broadcast(data: dict, predicate=None) -> None:
    if predicate is not None:
        await _raw_manager_broadcast(data, predicate=predicate)
        return
    await _raw_manager_broadcast(data, predicate=_is_internal_connection)
    if not isinstance(data, dict):
        return
    customer_devices = manager.customer_devices()
    if not customer_devices:
        return
    msg_type = data.get("type")
    device_id = data.get("device_id")
    if msg_type == "customer_telemetry_update":
        for target in ([device_id] if device_id else sorted(customer_devices)):
            if target in customer_devices:
                await _push_customer_state(target, force=True)
        return
    # Push live state transitions (e.g. Paused -> Running) for a customer's
    # machine without leaking other machines or raw rmc/session payloads.
    is_state_change = (
        msg_type in {"rmc_state", "file_update"}
        or (
            msg_type == "runtime_update"
            and isinstance(data.get("data"), dict)
            and ("execution_state" in data["data"] or "current_file" in data["data"])
        )
    )
    if is_state_change and device_id in customer_devices:
        await _push_customer_state(device_id)


manager.broadcast = _role_aware_broadcast


async def _customer_telemetry_notifications() -> None:
    """Per customer machine: push when new telemetry arrives or the state changes."""
    from server import customer_stats

    last_event_ids: dict[str, int | None] = {}

    def latest_for(device_id: str) -> int | None:
        with customer_stats.device_scope(device_id):
            return customer_stats.latest_telemetry_event_id()

    while True:
        for device_id in sorted(manager.customer_devices()):
            try:
                latest = await asyncio.to_thread(latest_for, device_id)
                previous = last_event_ids.get(device_id)
                if previous is not None and latest is not None and latest > previous:
                    await _push_customer_state(device_id, force=True)
                else:
                    await _push_customer_state(device_id)
                if latest is not None:
                    last_event_ids[device_id] = latest
            except Exception:
                pass
        await asyncio.sleep(1)


app = FastAPI(
    lifespan=lifespan,
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)
app.mount(
    "/customer-assets",
    GZipMiddleware(StaticFiles(directory="customer_ui", html=True), minimum_size=501),
    name="customer-assets",
)

_CUSTOMER_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
_PUBLIC_CUSTOMER_ASSETS = {"/customer-assets/login.css", "/customer-assets/login.js"}


def _is_customer_path(path: str) -> bool:
    return path.startswith("/customer-assets/")


def _customer_is_https(request: Request) -> bool:
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower() if os.getenv("TRUST_PROXY_HEADERS") == "1" else ""
    return request.url.scheme == "https" or forwarded_proto == "https"


def _customer_static_headers(response: Response, request: Request) -> Response:
    path = request.url.path.lower()
    response.headers["Content-Security-Policy"] = _CUSTOMER_CSP
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if "server" in response.headers:
        del response.headers["server"]
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if _customer_is_https(request):
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    if path.endswith((".css", ".js")):
        response.headers["Cache-Control"] = "public, max-age=3600, must-revalidate"
    else:
        response.headers["Cache-Control"] = "no-cache"
    if _customer_is_https(request):
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


@app.middleware("http")
async def customer_static_middleware(request: Request, call_next):
    if not _is_customer_path(request.url.path):
        return await call_next(request)
    if request.url.path in _PUBLIC_CUSTOMER_ASSETS:
        return _customer_static_headers(await call_next(request), request)
    user = await asyncio.to_thread(user_from_request, request)
    if user is None or not user.has(VIEW_CUSTOMER_DASHBOARD):
        response = _customer_static_headers(RedirectResponse("/login", status_code=303), request)
        response.headers["Cache-Control"] = "no-store"
        return response
    return _customer_static_headers(await call_next(request), request)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    path = request.url.path
    response = await call_next(request)
    if "server" in response.headers:
        del response.headers["server"]
    if path == "/login" or path.startswith("/api/customer/") or path.startswith("/api/admin/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
    if path == "/login" or path.startswith("/api/customer/"):
        response.headers["Content-Security-Policy"] = _CUSTOMER_CSP
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if _customer_is_https(request):
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


def _record_net_event(**event) -> None:
    """Schedule persistence so request and websocket paths never wait on SQLite."""
    asyncio.create_task(asyncio.to_thread(insert_net_event, **event))


def _record_http_diagnostics(request: Request, path: str, latency: float, status_code: int) -> None:
    event = {
        "client_ip": _client_ip(request),
        "client_id": request.headers.get("X-Client-Id"),
        "value": latency,
        "detail": f"{request.method} {path} status={status_code}",
    }
    _record_net_event(kind="request", **event)
    if latency > 1.0:
        _record_net_event(kind="slow_request", **event)
    if status_code >= 500:
        _record_net_event(kind="error_response", **event)


@app.middleware("http")
async def network_diagnostics_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/static") or path == "/ws" or path == "/diagnostics" or path.startswith("/api/diagnostics/") or path in {"/api/ping", "/api/speedtest"}:
        return await call_next(request)
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        _record_http_diagnostics(request, path, time.perf_counter() - started, 500)
        raise
    _record_http_diagnostics(request, path, time.perf_counter() - started, response.status_code)
    return response

@app.get("/")
def root(request: Request, view: str | None = None):
    """Serve the dashboard for the user's role (main for staff, customer for customers)."""
    user = user_from_request(request)
    if user is None:
        response = RedirectResponse("/login", status_code=303)
    elif user.has(VIEW_MAIN_DASHBOARD) and view != "customer":
        response = _html_page("ui/index.html")
    elif user.has(VIEW_CUSTOMER_DASHBOARD):
        response = _customer_static_headers(_html_page("customer_ui/index.html"), request)
    else:
        response = Response("Your account has no dashboard access.", status_code=403)
    # "/" is a different page per user: browsers must never reuse a cached copy
    # (otherwise a customer could be shown the staff dashboard after re-login).
    _no_store(response)
    return response


def _html_page(path: str) -> Response:
    # Sent as plain HTML (no ETag/Last-Modified) so it can never be revalidated from cache.
    return Response(Path(path).read_bytes(), media_type="text/html; charset=utf-8")


def _no_store(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Vary"] = "Cookie"
    return response


@app.get("/api/me")
def me(user: CurrentUser = Depends(security.current_user)):
    return user.public()


@app.get("/health")
def customer_health():
    return {"status": "ok"}


@app.get("/customer", include_in_schema=False)
@app.get("/customer/", include_in_schema=False)
def customer_redirect():
    return RedirectResponse("/?view=customer", status_code=303)


@app.get("/diagnostics")
def diagnostics_page(request: Request):
    user = user_from_request(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if not user.has(VIEW_DIAGNOSTICS):
        raise HTTPException(status_code=403, detail="Not allowed for your role")
    return FileResponse("ui/network.html")


@app.get("/api/ping")
def ping():
    """Return a lightweight, unauthenticated network timing probe."""
    return {"t": int(time.time() * 1000)}


@app.get("/api/speedtest", dependencies=[Depends(require_auth)])
def speedtest(kb: int = Query(default=256, ge=1)):
    """Return a bounded random payload for browser throughput measurements."""
    return Response(
        content=os.urandom(min(kb, 512) * 1024),
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/login")
def login_page(request: Request):
    return _no_store(_customer_static_headers(_html_page("customer_ui/login.html"), request))


_LOGIN_LIMIT_KEY = "\0login"  # cannot collide with a real username


@app.post("/login")
def login(credentials: LoginRequest, request: Request):
    client_ip = _client_ip(request)
    username_key = credentials.username or "\0empty"
    with _unlock_failures_lock:
        attempts = _unlock_failures.get((_LOGIN_LIMIT_KEY, client_ip))
        user_attempts = _unlock_failures.get((username_key, client_ip))
        now = time.monotonic()
        if ((attempts and len(attempts) >= 5 and now - attempts[0] < 600) or (user_attempts and len(user_attempts) >= 5 and now - user_attempts[0] < 600)):
            raise HTTPException(
                status_code=429,
                detail="Invalid username or password",
                headers={"Retry-After": "600"},
            )
    account = server_db.get_user_with_hash(credentials.username)
    valid = security.verify_password(account["password_hash"] if account else None, credentials.password)
    if not valid or not account or not account.get("is_active"):
        failed_control_unlock_retry_after(_LOGIN_LIMIT_KEY, client_ip, window_seconds=600)
        retry_after = failed_control_unlock_retry_after(username_key, client_ip, window_seconds=600)
        logger.warning("Failed login attempt for username=%r ip=%s", credentials.username, client_ip)
        server_db.add_audit("login_failed", username=credentials.username[:100], client_ip=client_ip,
                            detail="inactive account" if valid and account else None)
        if retry_after is not None:
            raise HTTPException(
                status_code=429,
                detail="Invalid username or password",
                headers={"Retry-After": str(retry_after)},
            )
        raise HTTPException(status_code=401, detail="Invalid username or password")
    clear_failed_control_unlocks(_LOGIN_LIMIT_KEY, client_ip)
    clear_failed_control_unlocks(username_key, client_ip)
    token = security.create_login_session(account, client_ip, request.headers.get("user-agent"))
    server_db.add_audit("login", user_id=account["user_id"], username=account["username"], client_ip=client_ip)
    response = JSONResponse({"authenticated": True, "role": account["role"], "redirect": "/"})
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=token,
        max_age=security.session_absolute_seconds(),
        httponly=True,
        samesite="lax",
        secure=_customer_is_https(request) or cookie_secure(),
        path="/",
    )
    return response


@app.post("/logout")
@app.post("/customer/logout", include_in_schema=False)
def logout(
    request: Request,
    client_id: str | None = Header(default=None, alias="X-Client-Id"),
):
    user = user_from_request(request)
    if user is not None:
        if client_id:
            rmc_service.release_locks_for_owner(user.username, client_id)
        security.end_login_session(request.cookies.get(AUTH_COOKIE_NAME))
        server_db.add_audit("logout", user_id=user.user_id, username=user.username, client_ip=_client_ip(request))
    secure = _customer_is_https(request) or cookie_secure()
    # HTML form posts (customer dashboard) get a redirect; fetch() callers get 204.
    is_form = "form" in request.headers.get("content-type", "")
    response = RedirectResponse("/login", status_code=303) if is_form else Response(status_code=204)
    response.delete_cookie(key=AUTH_COOKIE_NAME, httponly=True, samesite="lax", secure=secure, path="/")
    response.delete_cookie(key=CONTROL_COOKIE_NAME, httponly=True, samesite="strict", secure=secure, path="/")
    return response


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@app.post("/unlock-control")
def unlock_control(
    credentials: ControlUnlockRequest,
    request: Request,
    user: CurrentUser = Depends(security.require_permission(security.CONTROL_MACHINE)),
):
    username = user.username
    client_ip = _client_ip(request)
    if not control_password_matches(credentials.password):
        retry_after = failed_control_unlock_retry_after(username, client_ip)
        logger.warning("Failed control unlock for username=%r ip=%s", username, client_ip)
        server_db.add_audit("control_unlock_failed", username=username, client_ip=client_ip)
        if retry_after is not None:
            raise HTTPException(
                status_code=429,
                detail="Too many failed control unlock attempts",
                headers={"Retry-After": str(retry_after)},
            )
        raise HTTPException(status_code=403, detail="Invalid control password")
    clear_failed_control_unlocks(username, client_ip)
    server_db.add_audit("control_unlock", username=username, client_ip=client_ip)
    token, expires_at = create_control_token(username)
    response = JSONResponse({"unlocked": True, "expires_at": expires_at})
    response.set_cookie(
        key=CONTROL_COOKIE_NAME,
        value=token,
        max_age=max(0, expires_at - int(time.time())),
        httponly=True,
        samesite="strict",
        secure=cookie_secure(),
        path="/",
    )
    return response


@app.post("/lock-control")
def lock_control(username: str = Depends(require_auth)):
    response = Response(status_code=204)
    response.delete_cookie(
        key=CONTROL_COOKIE_NAME,
        httponly=True,
        samesite="strict",
        secure=cookie_secure(),
        path="/",
    )
    return response


@app.get("/control-status")
def control_status(request: Request, username: str = Depends(require_auth)):
    session = get_control_session(request.cookies.get(CONTROL_COOKIE_NAME), username)
    if not session:
        return {"unlocked": False}
    return {"unlocked": True, "expires_at": session["expires_at"]}

@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)

@app.get("/events", dependencies=[Depends(require_auth)])
def get_events():
    return state.events


def _websocket_origin_allowed(websocket: WebSocket) -> bool:
    origin = websocket.headers.get("origin")
    host = websocket.headers.get("host")
    allowed_origins = {
        item.strip()
        for item in os.getenv("UFAMEASY_ALLOWED_ORIGINS", "").split(",")
        if item.strip()
    }
    return bool(origin and (urlparse(origin).netloc == host or origin in allowed_origins))


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    from server.mqtt_client import active_sessions_snapshot
    from server.db import get_session_by_id
    import json, asyncio
    user = await asyncio.to_thread(security.authenticate_token, websocket.cookies.get(AUTH_COOKIE_NAME))
    if user is None or not _websocket_origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    customer_view = (
        not user.has(VIEW_MAIN_DASHBOARD) or websocket.query_params.get("view") == "customer"
    )
    if customer_view:
        if not user.has(VIEW_CUSTOMER_DASHBOARD):
            await websocket.close(code=1008)
            return
        from server.customer_routes import resolve_customer_device

        customer_device = await asyncio.to_thread(
            resolve_customer_device, user, websocket.query_params.get("device_id")
        )
        meta = {"user": user.username, "customer_device": customer_device}
    else:
        customer_device = None
        meta = {"user": user.username, "internal": True}
    await manager.connect(websocket, meta)
    connected_at = time.monotonic()
    _record_net_event(
        kind="ws_connect",
        client_ip=websocket.client.host if websocket.client else "unknown",
        client_id=websocket.headers.get("X-Client-Id"),
    )
    await asyncio.sleep(0.1)
    try:
        if customer_view:
            if customer_device:
                payload = await asyncio.to_thread(_customer_ws_payload, customer_device)
                _last_customer_ws_state[customer_device] = _customer_state_key(payload)
                await websocket.send_text(json.dumps(payload))
        else:
            sessions_data = {}
            live_runtime = {}
            active_sessions = active_sessions_snapshot()
            active_items = list(active_sessions.items())
            # SQLite lookups run in the default executor (as other blocking routes
            # do); each call opens its own connection inside the worker thread.
            loop = asyncio.get_running_loop()
            session_rows = await loop.run_in_executor(
                None, lambda: [get_session_by_id(sid) for _, sid in active_items]
            )
            for (device_id, session_id), row in zip(active_items, session_rows):
                row = row or {}
                # Overlay the live current_file from state (updated by file_update MQTT)
                live_file = state.get_parameters(device_id).get("current_file")
                if live_file and live_file.lower() != "unknown":
                    row = dict(row)
                    row["file_name"] = live_file
                sessions_data[device_id] = row
                live_runtime[device_id] = state.get_parameters(device_id)

            all_known_devices = set(
                list(active_sessions.keys()) + list(state.parameters.keys()) + list(state.rmc_states.keys())
            )
            rmc_states = {did: state.get_rmc_state(did) for did in all_known_devices}
            rmc_files = {did: state.get_rmc_files(did) for did in all_known_devices}

            await websocket.send_text(json.dumps({
                "type": "init",
                "active_sessions": active_sessions,
                "sessions_data": sessions_data,
                "live_runtime": live_runtime,
                "rmc_states": rmc_states,
                "rmc_files": rmc_files,
            }))
    except Exception:
        pass
    await manager.activate(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        await manager.disconnect(websocket)
        _record_net_event(
            kind="ws_disconnect",
            client_ip=websocket.client.host if websocket.client else "unknown",
            client_id=websocket.headers.get("X-Client-Id"),
            value=time.monotonic() - connected_at,
        )

app.include_router(router)
app.include_router(customer_router)
from server.admin_routes import router as admin_router
app.include_router(admin_router)
from server.ingest_routes import ingest_router
app.include_router(ingest_router)
