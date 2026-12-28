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

from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from server.state_store import state
from contextlib import asynccontextmanager
from server.mqtt_client import start_mqtt
from server.routes import router
from server.customer_routes import router as customer_router
from server.ws_manager import manager
from server.db import init_db
from server.db import mark_rmc_inflight_unknown
from server.rmc_service import rmc_service
from server import db as server_db
from server import security
from server.security import (
    CurrentUser,
    VIEW_CUSTOMER_DASHBOARD,
    VIEW_MAIN_DASHBOARD,
    user_from_request,
)
from server.auth import (
    AUTH_COOKIE_NAME,
    CONTROL_COOKIE_NAME,
    ControlUnlockRequest,
    LoginRequest,
    clear_failed_control_unlocks,
    cookie_secure_for,
    request_is_https,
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
    from server import broker_accounts
    broker_accounts.sync()
    start_mqtt()
    telemetry_task = asyncio.create_task(_customer_telemetry_notifications())
    housekeeping_task = asyncio.create_task(_housekeeping())
    company_devices_task = asyncio.create_task(_refresh_company_devices())
    turn_task = asyncio.create_task(_keep_mediamtx_turn())
    try:
        yield
    finally:
        for task in (telemetry_task, housekeeping_task, company_devices_task, turn_task):
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


HOUSEKEEPING_INTERVAL_S = 3600
TURN_SYNC_INTERVAL_S = 60


async def _keep_mediamtx_turn() -> None:
    """Keep MediaMTX relaying through Cloudflare TURN (when a key is set).

    MediaMTX forgets runtime settings on restart, so this checks every minute.
    """
    from server import media_gateway

    if not media_gateway.turn_enabled():
        return
    print("[media] WebRTC for every viewer through Cloudflare TURN", flush=True)
    last = None
    while True:
        try:
            result = await asyncio.to_thread(media_gateway.sync_mediamtx_turn)
        except Exception as exc:
            result = f"failed: {exc}"
        if result != last or result not in {"unchanged", "updated"}:
            print(f"[media] MediaMTX TURN relay: {result}", flush=True)
        last = result
        await asyncio.sleep(TURN_SYNC_INTERVAL_S)

TELEMETRY_PURGE_INTERVAL_S = 24 * 3600


async def _housekeeping() -> None:
    """Hourly cleanup: expired logins, and machine telemetry past its retention.

    The telemetry purge runs once at start and then once a day
    (TELEMETRY_RETENTION_DAYS, default 180; 0 keeps everything).
    """
    days = server_db.telemetry_retention_days()
    print(f"[DB] Telemetry retention: {days or 'unlimited'} days", flush=True)
    last_purge = None
    while True:
        now = time.monotonic()
        if last_purge is None or now - last_purge >= TELEMETRY_PURGE_INTERVAL_S:
            last_purge = now
            try:
                removed = await asyncio.to_thread(server_db.purge_old_telemetry)
                if any(removed.values()):
                    print(f"[DB] Telemetry retention purge removed {removed}", flush=True)
            except Exception:
                logger.exception("Telemetry retention purge failed")
        await asyncio.sleep(HOUSEKEEPING_INTERVAL_S)
        from server import broker_accounts
        for job in (server_db.purge_expired_login_sessions, broker_accounts.sync):
            try:
                await asyncio.to_thread(job)
            except Exception:
                logger.exception("Housekeeping job %s failed", job.__name__)

_docs_enabled = os.getenv("UFAMEASY_DOCS") == "1"

# ---------------------------------------------------------------------------
# Role-aware live updates
# Internal staff (main dashboard) receive every MQTT broadcast.  A customer on
# the same live dashboard receives the same messages, but only about their own
# company's machines.  The customer report page receives only a summarised status
# for the machine it shows.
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
    source = data.get("device_id") if isinstance(data, dict) else None
    # A message that names no machine goes to staff only.
    await _raw_manager_broadcast(data, predicate=lambda meta: _is_internal_connection(meta) or (
        source is not None and source in meta.get("machine_devices", ())))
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

COMPANY_DEVICES_REFRESH_S = 10


async def close_signed_out_sockets() -> None:
    """Close live feeds whose login no longer holds.

    /ws checks the login once, when it connects. Without this a user who signed
    out, was deactivated or had a password reset, or whose company was
    suspended, would keep receiving live machine data until they disconnect.
    """
    for ws, meta in list(manager.meta.items()):
        try:
            if await asyncio.to_thread(security.authenticate_token, meta.get("token"), touch=False) is not None:
                continue
            await manager.disconnect(ws)
            await ws.close(code=1008)
        except Exception:
            logger.debug("Could not close a signed-out live feed", exc_info=True)


async def _refresh_company_devices() -> None:
    """Keep open connections in step with logins and machine assignment changes.

    Per user, not per company: an organisation's admin can narrow or widen what
    each of its viewers and operators may see, and disable machines.
    """
    while True:
        await asyncio.sleep(COMPANY_DEVICES_REFRESH_S)
        await close_signed_out_sockets()
        for _ws, meta in manager.company_connections():
            try:
                account = meta.get("account")
                meta["machine_devices"] = frozenset(
                    await asyncio.to_thread(account.allowed_device_ids) if account is not None
                    else await asyncio.to_thread(server_db.company_device_ids, meta["company_id"]))
            except Exception:
                logger.exception("Could not refresh the machines of company %s", meta.get("company_id"))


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

# Super admin console. Served from ui/ like the staff dashboard; the page itself
# is guarded below and every endpoint it calls requires MANAGE_USERS.
app.mount(
    "/admin-assets",
    GZipMiddleware(StaticFiles(directory="ui"), minimum_size=501),
    name="admin-assets",
)

_CUSTOMER_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
_PUBLIC_CUSTOMER_ASSETS = {"/customer-assets/login.css", "/customer-assets/login.js",
                           "/customer-assets/Unnati.png"}


def _is_customer_path(path: str) -> bool:
    return path.startswith("/customer-assets/")


def _customer_is_https(request: Request) -> bool:
    return request_is_https(request)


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
    if path == "/login" or path.startswith(("/api/customer/", "/api/admin/", "/api/org/", "/api/me")):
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


@app.get("/")
def root(request: Request, view: str | None = None):
    """Serve the dashboard appropriate to the user's role and requested view."""
    user = user_from_request(request)
    # Which dashboards a customer has is set per organisation on /admin
    # (security.company_dashboards) and shows up here as permissions.
    machine = user is not None and user.has(security.VIEW_MACHINE_DASHBOARD)
    customer = user is not None and user.has(VIEW_CUSTOMER_DASHBOARD)
    if user is None:
        response = RedirectResponse("/login", status_code=303)
    elif view == "machine" and machine:
        response = _html_page("ui/index.html")
    elif view == "customer" and customer:
        response = _customer_static_headers(_html_page("customer_ui/index.html"), request)
    elif machine and (user.has(VIEW_MAIN_DASHBOARD) or user.has(security.CONTROL_MACHINE) or not customer):
        # Staff, and anyone who drives machines, start on the machine dashboard.
        response = _html_page("ui/index.html")
    elif customer:
        response = _customer_static_headers(_html_page("customer_ui/index.html"), request)
    elif machine:
        response = _html_page("ui/index.html")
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
    # Which dashboards this user can open, for the links between them.
    customer = user.has(VIEW_CUSTOMER_DASHBOARD)
    return {**user.public(), "company_dashboard": customer,
            "machine_dashboard": user.has(security.VIEW_MACHINE_DASHBOARD)}


@app.get("/health")
def customer_health():
    return {"status": "ok"}


@app.get("/customer", include_in_schema=False)
@app.get("/customer/", include_in_schema=False)
def customer_redirect():
    return RedirectResponse("/?view=customer", status_code=303)


@app.get("/admin", include_in_schema=False)
def admin_page(request: Request):
    """The administration console: companies, machines and users.

    Only internal administrators may open it. Anyone else is sent to their own
    dashboard rather than shown an error, so a customer who guesses the URL
    simply lands where they belong.
    """
    user = user_from_request(request)
    if user is None:
        return _no_store(RedirectResponse("/login", status_code=303))
    if not user.has(security.MANAGE_USERS):
        return _no_store(RedirectResponse("/", status_code=303))
    return _no_store(_html_page("ui/admin.html"))


@app.get("/org", include_in_schema=False)
def org_page(request: Request):
    """An organisation admin's console: their users, their machines."""
    user = user_from_request(request)
    if user is None:
        return _no_store(RedirectResponse("/login", status_code=303))
    if user.has(security.MANAGE_USERS):
        return _no_store(RedirectResponse("/admin", status_code=303))
    if not user.has(security.MANAGE_COMPANY_MACHINES) or user.company_id is None:
        return _no_store(RedirectResponse("/", status_code=303))
    return _no_store(_html_page("ui/org.html"))


@app.get("/account", include_in_schema=False)
def account_page(request: Request):
    """Change your own password: providers and organisation admins only."""
    user = user_from_request(request)
    if user is None:
        return _no_store(RedirectResponse("/login", status_code=303))
    if not security.manages_passwords(user):
        return _no_store(RedirectResponse("/", status_code=303))
    return _no_store(_html_page("ui/account.html"))


@app.get("/login")
def login_page(request: Request):
    return _no_store(_customer_static_headers(_html_page("customer_ui/login.html"), request))


# Login throttling is keyed per (account, IP). It used to keep a second,
# IP-only bucket as well, which locked every account on a shared office IP out
# of the dashboard once five attempts failed between them -- and behind nginx,
# where every request carries the proxy's address, that was one global counter
# for the whole deployment.
@app.post("/login")
def login(credentials: LoginRequest, request: Request):
    client_ip = _client_ip(request)
    # A trailing space is invisible in the login field but makes the username
    # miss. Logins are already case-insensitive; treat surrounding space the
    # same way.
    username = (credentials.username or "").strip()
    username_key = username or "\0empty"
    with _unlock_failures_lock:
        now = time.monotonic()
        attempts = _unlock_failures.get((username_key, client_ip))
        # Prune here too: this gate returns before the recording helper runs, so
        # without it the window would be measured from an attempt that expired.
        while attempts and now - attempts[0] >= 600:
            attempts.popleft()
        locked_for = (max(1, int(600 - (now - attempts[0])) + 1)
                      if attempts and len(attempts) >= 5 else None)
    if locked_for is not None:
        # Record it: the gate returns before verify_password, so without this a
        # lockout leaves no trace and reads as "the password is wrong".
        server_db.add_audit("login_locked_out", username=username[:100], client_ip=client_ip)
        raise HTTPException(
            status_code=429,
            detail="Too many failed attempts. Try again later.",
            headers={"Retry-After": str(locked_for)},
        )
    account = server_db.get_user_with_hash(username)
    valid = security.verify_password(account["password_hash"] if account else None, credentials.password)
    # A suspended company's users cannot sign in (its machines keep reporting).
    company_suspended = bool(account) and account.get("company_active") == 0
    if not valid or not account or not account.get("is_active") or company_suspended:
        retry_after = failed_control_unlock_retry_after(username_key, client_ip, window_seconds=600)
        logger.warning("Failed login attempt for username=%r ip=%s", username, client_ip)
        server_db.add_audit("login_failed", username=username[:100], client_ip=client_ip,
                            detail=("company suspended" if company_suspended else "inactive account")
                            if valid and account else None)
        if retry_after is not None:
            # Distinct from a wrong password: otherwise the right password also
            # reads as "invalid" and nobody can tell they are locked out.
            raise HTTPException(
                status_code=429,
                detail="Too many failed attempts. Try again later.",
                headers={"Retry-After": str(retry_after)},
            )
        raise HTTPException(status_code=401, detail="Invalid username or password")
    clear_failed_control_unlocks(username_key, client_ip)
    token = security.create_login_session(account, client_ip, request.headers.get("user-agent"))
    server_db.add_audit("login", user_id=account["user_id"], username=account["username"], client_ip=client_ip)
    # Administrators work in their console, everyone else on the machine dashboard.
    permissions = security.PERMISSIONS.get(account["role"], frozenset())
    landing = ("/admin" if security.MANAGE_USERS in permissions
               else "/org" if security.MANAGE_COMPANY_MACHINES in permissions else "/")
    response = JSONResponse({"authenticated": True, "role": account["role"], "redirect": landing})
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=token,
        max_age=security.session_absolute_seconds(),
        httponly=True,
        samesite="lax",
        secure=cookie_secure_for(request),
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
    secure = cookie_secure_for(request)
    # HTML form posts (customer dashboard) get a redirect; fetch() callers get 204.
    is_form = "form" in request.headers.get("content-type", "")
    response = RedirectResponse("/login", status_code=303) if is_form else Response(status_code=204)
    response.delete_cookie(key=AUTH_COOKIE_NAME, httponly=True, samesite="lax", secure=secure, path="/")
    response.delete_cookie(key=CONTROL_COOKIE_NAME, httponly=True, samesite="strict", secure=secure, path="/")
    return response


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _control_unlock_password_ok(user: CurrentUser, password: str) -> bool:
    """Machine control is unlocked with the user's own login password.

    Each person proves it is still them, nobody shares a password, and disabling
    an account ends its control access. Internal staff may still use the shared
    UFAM_CONTROL_PASS while it is set; customers never can.
    """
    account = server_db.get_user_with_hash(user.username)
    if account and account.get("is_active") and \
            security.verify_password(account.get("password_hash"), password or ""):
        return True
    return user.is_internal and control_password_matches(password or "")


@app.post("/unlock-control")
def unlock_control(
    credentials: ControlUnlockRequest,
    request: Request,
    user: CurrentUser = Depends(security.require_permission(security.USE_RMC)),
):
    username = user.username
    client_ip = _client_ip(request)
    if not _control_unlock_password_ok(user, credentials.password):
        retry_after = failed_control_unlock_retry_after(username, client_ip)
        logger.warning("Failed control unlock for username=%r ip=%s", username, client_ip)
        server_db.add_audit("control_unlock_failed", username=username, client_ip=client_ip)
        if retry_after is not None:
            raise HTTPException(
                status_code=429,
                detail="Too many failed control unlock attempts",
                headers={"Retry-After": str(retry_after)},
            )
        raise HTTPException(status_code=403, detail="Wrong password")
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
        secure=cookie_secure_for(request),
        path="/",
    )
    return response


@app.post("/lock-control")
def lock_control(request: Request, username: str = Depends(require_auth)):
    response = Response(status_code=204)
    response.delete_cookie(
        key=CONTROL_COOKIE_NAME,
        httponly=True,
        samesite="strict",
        secure=cookie_secure_for(request),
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

# Events of every machine together: staff only.
@app.get("/events", dependencies=[Depends(security.require_permission(VIEW_MAIN_DASHBOARD))])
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
    token = websocket.cookies.get(AUTH_COOKIE_NAME)
    user = await asyncio.to_thread(security.authenticate_token, token)
    if user is None or not _websocket_origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    view = websocket.query_params.get("view")
    # The live machine dashboard (ui/index.html) asks for view=machine; the
    # customer report page does not and keeps its summarised feed.
    company_view = (view == "machine" and not user.is_internal and user.company_id is not None
                    and user.has(security.VIEW_MACHINE_DASHBOARD))
    customer_view = not company_view and (not user.has(VIEW_MAIN_DASHBOARD) or view == "customer")
    allowed_devices = None
    if customer_view:
        if not user.has(VIEW_CUSTOMER_DASHBOARD):
            await websocket.close(code=1008)
            return
        from server.customer_routes import resolve_customer_device

        customer_device = await asyncio.to_thread(
            resolve_customer_device, user, websocket.query_params.get("device_id")
        )
        meta = {"user": user.username, "customer_device": customer_device}
    elif company_view:
        customer_device = None
        allowed_devices = frozenset(await asyncio.to_thread(user.allowed_device_ids))
        meta = {"user": user.username, "company_id": user.company_id, "machine_devices": allowed_devices,
                "account": user}
    else:
        customer_device = None
        meta = {"user": user.username, "internal": True}
    # Kept so close_signed_out_sockets can recheck the login while connected.
    meta["token"] = token
    await manager.connect(websocket, meta)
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
            active_sessions = {
                did: sid for did, sid in active_sessions_snapshot().items()
                if allowed_devices is None or did in allowed_devices
            }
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
            if allowed_devices is not None:
                all_known_devices &= allowed_devices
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

# Live camera as fMP4 over a WebSocket (MSE), relayed to go2rtc. Same login,
# permission and per-machine access as the rest of the machine dashboard; the
# login is checked again every minute so a disabled account stops watching.
MSE_RECHECK_SECONDS = 60


def _mse_viewer_allowed(token: str | None, device_id: str) -> bool:
    user = security.authenticate_token(token)
    return bool(user and user.has(security.VIEW_MACHINE_DASHBOARD) and user.can_access_device(device_id)
                and server_db.device_exists(device_id))


@app.websocket("/api/media/devices/{device_id}/mse")
async def media_mse(websocket: WebSocket, device_id: str):
    from server import media_gateway

    token = websocket.cookies.get(AUTH_COOKIE_NAME)
    try:
        upstream_url = media_gateway.mse_upstream_url(device_id)
    except (LookupError, ValueError):
        upstream_url = None
    if (upstream_url is None or not _websocket_origin_allowed(websocket)
            or not await asyncio.to_thread(_mse_viewer_allowed, token, device_id)):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    try:
        async with media_gateway.open_mse_upstream(upstream_url) as upstream:
            async def to_viewer():
                async for message in upstream:
                    if isinstance(message, bytes):
                        await websocket.send_bytes(message)
                    else:
                        await websocket.send_text(message)

            async def to_camera():
                # Only the player's small JSON requests ({"type": "mse", ...}).
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        return
                    text = message.get("text")
                    if text is None or len(text) > media_gateway.MAX_MSE_CONTROL_BYTES:
                        return
                    await upstream.send(text)

            async def still_allowed():
                while True:
                    await asyncio.sleep(MSE_RECHECK_SECONDS)
                    if not await asyncio.to_thread(_mse_viewer_allowed, token, device_id):
                        return

            tasks = [asyncio.create_task(job()) for job in (to_viewer, to_camera, still_allowed)]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except Exception:
        logging.getLogger(__name__).debug("MSE relay for %s ended", device_id, exc_info=True)
    try:
        await websocket.close()
    except Exception:
        pass


app.include_router(router)
app.include_router(customer_router)
from server.admin_routes import router as admin_router
app.include_router(admin_router)
from server.org_routes import router as org_router
app.include_router(org_router)
from server.ingest_routes import ingest_router
app.include_router(ingest_router)
