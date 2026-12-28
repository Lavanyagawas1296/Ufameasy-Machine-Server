"""Role-based access control: users, roles, permissions and login sessions.

Roles
-----
super_admin      UFAM staff. Everything, every company, user management, audit log.
operator         UFAM staff. Main dashboard + remote machine control, every machine.
customer_admin   Customer. The organisation's administrator: sees and controls every
                 machine of their company, manages its viewer and operator accounts
                 (which machines each may use) and disables or enables its machines.
customer_operator Customer. Sees and controls the machines their admin allows them.
customer_viewer  Customer. Sees the machines their admin allows them, read-only.

Sessions
--------
The ``ufam_auth`` cookie holds a random token.  The database stores only its
SHA-256, so logout, password change or deactivation ends the session on the
next request (within ``_CACHE_TTL_S``).  Passwords are hashed with Argon2id.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import HTTPException, Request, status

from server import db

SUPER_ADMIN = "super_admin"
OPERATOR = "operator"
CUSTOMER_ADMIN = "customer_admin"
CUSTOMER_OPERATOR = "customer_operator"
CUSTOMER_VIEWER = "customer_viewer"
ROLES = (SUPER_ADMIN, OPERATOR, CUSTOMER_ADMIN, CUSTOMER_OPERATOR, CUSTOMER_VIEWER)
INTERNAL_ROLES = frozenset({SUPER_ADMIN, OPERATOR})
CUSTOMER_ROLES = frozenset({CUSTOMER_ADMIN, CUSTOMER_OPERATOR, CUSTOMER_VIEWER})
# The accounts an organisation's admin creates and manages.
ORG_MEMBER_ROLES = (CUSTOMER_VIEWER, CUSTOMER_OPERATOR)

VIEW_MAIN_DASHBOARD = "view_main_dashboard"
# The machine dashboard itself (live state, history, logs, camera). Everyone who
# can sign in gets it; customers are then limited to their own company's
# machines by the device-scope check in server/routes.py.
VIEW_MACHINE_DASHBOARD = "view_machine_dashboard"
CONTROL_MACHINE = "control_machine"
# Remote Machine Control (Control Panel: commands, control lock, file uploads).
# Granted with CONTROL_MACHINE; UFAM_CUSTOMER_RMC=0 takes it from customer roles
# only. CONTROL_MACHINE itself (logs, deleting a job, landing page) is unchanged.
USE_RMC = "use_rmc"
VIEW_CUSTOMER_DASHBOARD = "view_customer_dashboard"
MANAGE_USERS = "manage_users"                  # any user, any company
MANAGE_COMPANY_USERS = "manage_company_users"  # viewers/operators of one's own company
MANAGE_COMPANY_MACHINES = "manage_company_machines"  # enable/disable one's own company's machines
VIEW_AUDIT = "view_audit"

PERMISSIONS: dict[str, frozenset[str]] = {
    SUPER_ADMIN: frozenset({
        VIEW_MAIN_DASHBOARD, VIEW_MACHINE_DASHBOARD, CONTROL_MACHINE, VIEW_CUSTOMER_DASHBOARD,
        MANAGE_USERS, MANAGE_COMPANY_USERS, VIEW_AUDIT,
    }),
    OPERATOR: frozenset({
        VIEW_MAIN_DASHBOARD, VIEW_MACHINE_DASHBOARD, CONTROL_MACHINE, VIEW_CUSTOMER_DASHBOARD,
    }),
    CUSTOMER_ADMIN: frozenset({
        VIEW_MACHINE_DASHBOARD, CONTROL_MACHINE, VIEW_CUSTOMER_DASHBOARD,
        MANAGE_COMPANY_USERS, MANAGE_COMPANY_MACHINES,
    }),
    CUSTOMER_OPERATOR: frozenset({VIEW_MACHINE_DASHBOARD, CONTROL_MACHINE, VIEW_CUSTOMER_DASHBOARD}),
    CUSTOMER_VIEWER: frozenset({VIEW_MACHINE_DASHBOARD, VIEW_CUSTOMER_DASHBOARD}),
}

# Role used by the Remote Machine Control service for its own checks.
_RMC_ROLE = {
    SUPER_ADMIN: "admin",
    OPERATOR: "operator",
    # A customer admin has the full RMC panel and may administer control locks,
    # but every device endpoint remains constrained to that user's company.
    CUSTOMER_ADMIN: "admin",
    CUSTOMER_OPERATOR: "operator",
}

def customer_rmc_enabled() -> bool:
    """UFAM_CUSTOMER_RMC=0 hides and refuses Remote Machine Control for customers.

    Anything else, or unset, keeps it as before. Staff always keep it. Read on
    every check, so a changed .env takes effect on the next server start.
    """
    return os.getenv("UFAM_CUSTOMER_RMC", "1").strip() != "0"


def provider_name() -> str:
    """The company that runs this server and its customers (UFAM_PROVIDER_NAME).

    Not the software's name: customers are told to contact a company.
    """
    return os.getenv("UFAM_PROVIDER_NAME", "").strip() or "Unnati 5D"


def locked_by_admin_detail() -> str:
    """Shown when a company admin tries to change an account the super admin disabled."""
    return f"This account was disabled by {provider_name()}. Only {provider_name()} can change it."


def _users(count: int, kind: str = "") -> str:
    return f"{count} {kind}user" + ("" if count == 1 else "s")


def user_limit_message(exc: "db.UserLimitReached", *, for_provider: bool) -> str:
    """The user-limit error, worded for the person who hit it."""
    users = _users(exc.limit)
    if exc.active > exc.limit:
        # Already over (e.g. a limit set before it was checked against the
        # count): deactivating one account would not be enough.
        state = f"has {_users(exc.active, 'active ')}, over its limit of {exc.limit}"
        free = f"deactivate {_users(exc.active - exc.limit + 1)} first"
    else:
        state = f"has reached its limit of {users}"
        free = "deactivate a user first"
    if for_provider:
        company = db.get_company(exc.company_id) if exc.company_id is not None else None
        name = company["name"] if company else "This organisation"
        return f"{name} {state}. Raise it under Organisations → Users / limit, or {free}."
    if exc.limit == 1:
        # The only seat is the admin's own, which they cannot give up.
        return f"Your organisation {state}. Contact {provider_name()} to raise it."
    return f"Your organisation {state}. Contact {provider_name()} to raise it, or {free}."


def limit_too_low_message(exc: "db.LimitBelowActiveUsers") -> str:
    """Shown to the super admin who set a limit below the current users."""
    return (f"Cannot set the limit to {exc.limit}: {exc.company_name} already has {_users(exc.active, 'active ')}. "
            f"Deactivate {_users(exc.active - exc.limit)} in the Users tab first, "
            f"then set the limit to {exc.limit}.")


MIN_PASSWORD_LENGTH = 10
# Machine passwords are generated, never typed by a person, so they can be long.
DEVICE_PASSWORD_LENGTH = 32
_hasher = PasswordHasher()
_DUMMY_HASH = _hasher.hash("timing-equaliser-not-a-password")


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------

def validate_password(password: str) -> None:
    if len(password or "") < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")


def hash_password(password: str) -> str:
    validate_password(password)
    return _hasher.hash(password)


def verify_password(password_hash: str | None, password: str) -> bool:
    try:
        return _hasher.verify(password_hash or _DUMMY_HASH, password or "") and password_hash is not None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def validate_role(role: str, company_id: int | None) -> None:
    if role not in ROLES:
        raise ValueError(f"Unknown role {role!r}; use one of {', '.join(ROLES)}")
    if role in CUSTOMER_ROLES and company_id is None:
        raise ValueError("Select an organisation for this role")
    if role in INTERNAL_ROLES and company_id is not None:
        raise ValueError("Super admins and staff operators do not belong to an organisation")


# ---------------------------------------------------------------------------
# Dashboards per organisation
# ---------------------------------------------------------------------------

# The provider chooses, per organisation, which dashboards its users get:
#   main      the machine dashboard (ui/): live view, camera, control panel
#   customer  the consumer dashboard (customer_ui/): usage report, job history, logs
#   both      both, with a link between them
DASHBOARD_CHOICES = ("main", "customer", "both")


def company_dashboards(company_name: str | None, stored: str | None) -> str:
    """The organisation's choice; until one is made, the organisation named in
    UFAM_DASHBOARD_COMPANY gets both and every other one the main dashboard."""
    if stored in DASHBOARD_CHOICES:
        return stored
    from server import customer_config
    named = customer_config.DASHBOARD_COMPANY.casefold()
    return "both" if company_name and company_name.casefold() == named else "main"


# What an organisation loses with one dashboard only. Removing the permission
# shuts the page and every API behind it, not just the link.
_WITHOUT = {
    "main": frozenset({VIEW_CUSTOMER_DASHBOARD}),
    "customer": frozenset({VIEW_MACHINE_DASHBOARD, CONTROL_MACHINE}),
    "both": frozenset(),
}


# ---------------------------------------------------------------------------
# Current user
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CurrentUser:
    user_id: int
    username: str
    role: str
    company_id: int | None
    display_name: str | None = None
    token_hash: str | None = None
    # The organisation's dashboards (company_dashboards); staff always have both.
    dashboards: str = "both"

    @property
    def permissions(self) -> frozenset[str]:
        granted = PERMISSIONS.get(self.role, frozenset())
        if self.role not in INTERNAL_ROLES:
            granted = granted - _WITHOUT.get(self.dashboards, frozenset())
        if CONTROL_MACHINE in granted and (self.role in INTERNAL_ROLES or customer_rmc_enabled()):
            granted = granted | {USE_RMC}
        return granted

    def has(self, permission: str) -> bool:
        return permission in self.permissions

    @property
    def is_internal(self) -> bool:
        return self.role in INTERNAL_ROLES

    @property
    def rmc_role(self) -> str:
        if USE_RMC not in self.permissions:
            return "viewer"
        return _RMC_ROLE.get(self.role, "viewer")

    def allowed_device_ids(self) -> list[str] | None:
        """None means every machine (internal staff)."""
        if self.is_internal:
            return None
        if self.company_id is None:
            return []
        return db.customer_device_ids(self.user_id, self.company_id,
                                      manager=self.has(MANAGE_COMPANY_MACHINES))

    def can_access_device(self, device_id: str) -> bool:
        allowed = self.allowed_device_ids()
        return allowed is None or device_id in allowed

    def public(self) -> dict:
        return {
            "user_id": self.user_id,
            "username": self.username,
            "display_name": self.display_name or self.username,
            "role": self.role,
            "company_id": self.company_id,
            "permissions": sorted(self.permissions),
        }


def generate_device_password() -> str:
    """A fresh machine password. Shown once, then only its hash is kept."""
    return secrets.token_urlsafe(DEVICE_PASSWORD_LENGTH)


def authenticate_device(device_id: str, password: str):
    """Return the device id this credential belongs to, or None.

    The caller must use the RETURNED id, not the one it was given: that is what
    stops a machine writing telemetry as another machine. Every live credential
    is checked so that a rotation overlap works.
    """
    device_id = (device_id or "").strip()
    if not device_id or not password:
        return None
    # Status and live credentials are read on every request, so disabling a
    # machine or revoking/rotating a credential takes effect immediately.
    if db.device_status(device_id) in (None, "suspended"):
        return None
    fingerprint = _device_fingerprint(device_id, password)
    for credential in db.live_device_credentials(device_id):
        key = (credential["credential_id"], credential["password_hash"])
        known = _verified_devices.get(key)
        if (known is not None and hmac.compare_digest(known, fingerprint))                 or verify_password(credential["password_hash"], password):
            _remember_device(key, fingerprint, credential["credential_id"])
            return credential["device_id"]
    return None


# Machines upload every second or so. A full Argon2 check each time costs the
# server ~0.1-0.5 s per upload, so a password that already passed it for this
# exact stored credential is remembered (as a keyed hash, never in clear)
# until the server restarts. Revocation still works: only live credentials,
# read from the database above, are ever compared.
_DEVICE_CACHE_KEY = secrets.token_bytes(32)
_DEVICE_CACHE_MAX = 1000
_DEVICE_TOUCH_EVERY_S = 60.0
_verified_devices: dict[tuple, str] = {}
_device_touched: dict[int, float] = {}
_device_cache_lock = threading.Lock()


def _device_fingerprint(device_id: str, password: str) -> str:
    return hmac.new(_DEVICE_CACHE_KEY, f"{device_id}|{password}".encode("utf-8"), hashlib.sha256).hexdigest()


def _remember_device(key: tuple, fingerprint: str, credential_id: int) -> None:
    now = time.monotonic()
    with _device_cache_lock:
        if key not in _verified_devices and len(_verified_devices) >= _DEVICE_CACHE_MAX:
            _verified_devices.clear()
        _verified_devices[key] = fingerprint
        touch = now - _device_touched.get(credential_id, -_DEVICE_TOUCH_EVERY_S) >= _DEVICE_TOUCH_EVERY_S
        if touch:
            _device_touched[credential_id] = now
    if touch:
        db.touch_device_credential(credential_id)


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

def _hours(name: str, default: float) -> float:
    try:
        return max(0.1, float(os.getenv(name, default)))
    except ValueError:
        return default


def session_idle_seconds() -> int:
    return int(_hours("SESSION_IDLE_HOURS", 12) * 3600)


def session_absolute_seconds() -> int:
    return int(_hours("SESSION_ABSOLUTE_HOURS", 24 * 7) * 3600)


_CACHE_TTL_S = 10.0
_TOUCH_EVERY_S = 60.0
_session_cache: dict[str, tuple[float, CurrentUser]] = {}
_session_cache_lock = threading.Lock()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _parse(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def create_login_session(user: dict, client_ip: str | None, user_agent: str | None) -> str:
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=session_idle_seconds())
    db.create_login_session(_token_hash(token), int(user["user_id"]), expires_at.isoformat(),
                            client_ip, user_agent)
    return token


def end_login_session(token: str | None) -> None:
    if not token:
        return
    token_hash = _token_hash(token)
    db.revoke_login_session(token_hash)
    with _session_cache_lock:
        _session_cache.pop(token_hash, None)


def manages_passwords(user: "CurrentUser") -> bool:
    """Providers and organisation admins change their own password. Everyone
    else (staff operators, org viewers and operators) has it set by an admin."""
    return user.has(MANAGE_USERS) or user.has(MANAGE_COMPANY_MACHINES)


def forget_user_sessions(user_id: int, except_token_hash: str | None = None) -> None:
    """Revoke every session of a user (password change, deactivation, role change).

    *except_token_hash* keeps one session alive: the user's own, when they change
    their own password.
    """
    db.revoke_user_sessions(user_id, except_token_hash)
    with _session_cache_lock:
        for key in [k for k, (_, u) in _session_cache.items()
                    if u.user_id == user_id and k != except_token_hash]:
            _session_cache.pop(key, None)


def clear_session_cache() -> None:
    with _session_cache_lock:
        _session_cache.clear()


def authenticate_token(token: str | None, *, touch: bool = True) -> CurrentUser | None:
    """Resolve a session cookie to its user, or None when invalid/expired/revoked.

    touch=False only checks: it does not count as activity, so a background
    recheck of an open live feed never keeps an idle session alive.
    """
    if not token or len(token) > 200:
        return None
    token_hash = _token_hash(token)
    now_mono = time.monotonic()
    with _session_cache_lock:
        cached = _session_cache.get(token_hash)
        if cached and now_mono - cached[0] < _CACHE_TTL_S:
            return cached[1]

    row = db.get_login_session(token_hash)
    now = datetime.now(timezone.utc)
    if (
        row is None
        or row.get("revoked_at")
        or not row.get("is_active")
        or row.get("company_active") == 0  # company suspended by the super admin
        or (expires := _parse(row.get("expires_at"))) is None
        or expires <= now
        or (created := _parse(row.get("created_at"))) is None
        or (now - created).total_seconds() > session_absolute_seconds()
    ):
        with _session_cache_lock:
            _session_cache.pop(token_hash, None)
        return None

    last_seen = _parse(row.get("last_seen_at"))
    if touch and (last_seen is None or (now - last_seen).total_seconds() > _TOUCH_EVERY_S):
        # Sliding idle timeout, written at most once a minute per session.
        db.touch_login_session(token_hash, now.isoformat(),
                               (now + timedelta(seconds=session_idle_seconds())).isoformat())

    user = CurrentUser(
        user_id=int(row["user_id"]),
        username=row["username"],
        role=row["role"],
        company_id=row.get("company_id"),
        display_name=row.get("display_name"),
        token_hash=token_hash,
        dashboards=company_dashboards(row.get("company_name"), row.get("company_dashboards")),
    )
    with _session_cache_lock:
        _session_cache[token_hash] = (now_mono, user)
    return user


# ---------------------------------------------------------------------------
# FastAPI dependencies
# ---------------------------------------------------------------------------

AUTH_COOKIE_NAME = "ufam_auth"


def user_from_request(request: Request) -> CurrentUser | None:
    return authenticate_token(request.cookies.get(AUTH_COOKIE_NAME))


def current_user(request: Request) -> CurrentUser:
    user = user_from_request(request)
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    return user


def require_permission(*permissions: str):
    """Dependency: the user must hold at least one of *permissions*."""

    def dependency(request: Request) -> CurrentUser:
        user = current_user(request)
        if not any(user.has(p) for p in permissions):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed for your role")
        return user

    return dependency


def require_device_access(user: CurrentUser, device_id: str) -> None:
    if not user.can_access_device(device_id):
        # 404, not 403: do not reveal that another company's machine exists.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown device")
