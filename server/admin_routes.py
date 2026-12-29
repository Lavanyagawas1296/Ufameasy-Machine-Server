"""User, company and machine administration API.

super_admin     manages every user, company and machine assignment; reads the audit log.
customer_admin  manages the viewer and operator accounts of their own company only
                (the organisation console uses /api/org, server/org_routes.py).
"""

from __future__ import annotations

import os

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from server import broker_accounts, db, security
from server.security import (
    MANAGE_COMPANY_USERS,
    ORG_MEMBER_ROLES,
    MANAGE_USERS,
    VIEW_AUDIT,
    CurrentUser,
    require_permission,
)

router = APIRouter(prefix="/api/admin", tags=["admin"])
_can_manage = require_permission(MANAGE_USERS, MANAGE_COMPANY_USERS)
_super_admin = require_permission(MANAGE_USERS)


class NewUser(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=security.MIN_PASSWORD_LENGTH, max_length=256)
    role: str
    company_id: int | None = None
    display_name: str | None = Field(default=None, max_length=100)


class UserChange(BaseModel):
    display_name: str | None = Field(default=None, max_length=100)
    role: str | None = None
    company_id: int | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=security.MIN_PASSWORD_LENGTH, max_length=256)


class NewCompany(BaseModel):
    name: str = Field(min_length=2, max_length=100)


class CompanyChange(BaseModel):
    # Suspended: none of the company's users can sign in; machines keep reporting.
    is_active: bool | None = None
    max_users: int | None = Field(default=None, ge=1, le=10000)


class CompanyDashboards(BaseModel):
    # main: machine dashboard only; customer: PGP dashboard only; both.
    dashboards: str = Field(pattern=r"^(main|customer|both)$")


class DeviceStatus(BaseModel):
    status: str = Field(pattern="^(provisioned|active|suspended)$")


class DeviceChange(BaseModel):
    enabled: bool | None = None
    name: str | None = Field(default=None, min_length=1, max_length=100)


class DeviceAssignment(BaseModel):
    company_id: int
    site: str = Field(default="Main Site", min_length=1, max_length=100)


class NewDevice(BaseModel):
    # The device id is the machine's identity everywhere: its MQTT username
    # (deploy/mosquitto/acl) and its topic namespace. Keep it to the characters
    # that are safe in an MQTT topic and a URL. Applies to new machines only.
    device_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{2,63}$")
    company_id: int
    site: str = Field(default="Main Site", min_length=1, max_length=100)
    name: str | None = Field(default=None, max_length=100)


def _issue_credential(device_id: str, actor: CurrentUser, request: Request, *,
                      action: str, detail: dict | None = None) -> str:
    """Mint a machine password, store only its hash, and return it once."""
    password = security.generate_device_password()
    credential_id = db.create_device_credential(
        device_id, security.hash_password(password), created_by=actor.user_id,
        broker_hash=broker_accounts.mosquitto_hash(password))
    db.add_audit(action, user_id=actor.user_id, username=actor.username, target=device_id,
                 detail={**(detail or {}), "credential_id": credential_id}, client_ip=_ip(request))
    broker_accounts.sync()
    return password


def _machine_host() -> str | None:
    """Address machine PCs reach this server on (the VPS Tailscale IP)."""
    return os.getenv("PUBLIC_MACHINE_HOST", "").strip() or None


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _check_scope(actor: CurrentUser, role: str, company_id: int | None) -> None:
    """customer_admin may only touch viewer/operator accounts of their own company."""
    if actor.has(MANAGE_USERS):
        return
    if role not in ORG_MEMBER_ROLES or company_id != actor.company_id:
        raise HTTPException(status_code=403,
                            detail="You can only manage viewer and operator accounts of your company")


def _target(actor: CurrentUser, user_id: int) -> dict:
    user = db.get_user(user_id)
    if user is None or (not actor.has(MANAGE_USERS) and user.get("company_id") != actor.company_id):
        raise HTTPException(status_code=404, detail="User not found")
    if user.get("locked_by_admin") and not actor.has(MANAGE_USERS):
        # The super admin's decision is final: only the super admin can undo it.
        raise HTTPException(status_code=403, detail=security.locked_by_admin_detail())
    return user


def _limit_error(exc: db.UserLimitReached, actor: CurrentUser) -> HTTPException:
    return HTTPException(status_code=409,
                         detail=security.user_limit_message(exc, for_provider=actor.has(MANAGE_USERS)))


@router.get("/users")
def list_users(actor: CurrentUser = Depends(_can_manage)):
    return db.list_users(None if actor.has(MANAGE_USERS) else actor.company_id)


@router.post("/users", status_code=201)
def create_user(body: NewUser, request: Request, actor: CurrentUser = Depends(_can_manage)):
    company_id = body.company_id if actor.has(MANAGE_USERS) else actor.company_id
    try:
        security.validate_role(body.role, company_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    _check_scope(actor, body.role, company_id)
    if db.get_user_with_hash(body.username.strip()):
        raise HTTPException(status_code=409, detail="Username already exists")
    try:
        user_id = db.create_user(body.username.strip(), security.hash_password(body.password), body.role,
                                 company_id, body.display_name)
    except db.UserLimitReached as exc:
        raise _limit_error(exc, actor) from None
    db.add_audit("user_created", user_id=actor.user_id, username=actor.username, target=body.username,
                 detail={"role": body.role, "company_id": company_id}, client_ip=_ip(request))
    return db.get_user(user_id)


@router.patch("/users/{user_id}")
def change_user(user_id: int, body: UserChange, request: Request, actor: CurrentUser = Depends(_can_manage)):
    target = _target(actor, user_id)
    _check_scope(actor, target["role"], target.get("company_id"))
    changes = body.model_dump(exclude_unset=True)
    new_role = changes.get("role", target["role"])
    new_company = changes.get("company_id", target.get("company_id")) if actor.has(MANAGE_USERS) \
        else target.get("company_id")
    changes.pop("company_id", None)
    if actor.has(MANAGE_USERS):
        changes["company_id"] = new_company
    try:
        security.validate_role(new_role, new_company)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    _check_scope(actor, new_role, new_company)
    if user_id == actor.user_id and (changes.get("is_active") is False or new_role != target["role"]):
        raise HTTPException(status_code=400, detail="You cannot deactivate yourself or change your own role")
    password = changes.pop("password", None)
    if password:
        changes["password_hash"] = security.hash_password(password)
    if actor.has(MANAGE_USERS) and changes.get("is_active") is not None:
        # Deactivated by the super admin: locked so the company admin cannot
        # reactivate or edit it. Reactivating by the super admin unlocks it.
        changes["locked_by_admin"] = not changes["is_active"]
    try:
        db.update_user(user_id, **changes)
    except db.UserLimitReached as exc:
        raise _limit_error(exc, actor) from None
    if password or "is_active" in changes or new_role != target["role"] or \
            changes.get("company_id", target.get("company_id")) != target.get("company_id"):
        security.forget_user_sessions(user_id)
    safe = {k: v for k, v in changes.items() if k != "password_hash"}
    db.add_audit("user_changed", user_id=actor.user_id, username=actor.username, target=target["username"],
                 detail={**safe, "password_reset": bool(password)}, client_ip=_ip(request))
    return db.get_user(user_id)


@router.delete("/users/{user_id}")
def delete_user(user_id: int, request: Request, actor: CurrentUser = Depends(_super_admin)):
    """Delete an account for good. Super admin only; deactivating is the reversible way.

    Nobody can delete themselves, so a super admin always remains.
    """
    target = _target(actor, user_id)
    if user_id == actor.user_id:
        raise HTTPException(status_code=400, detail="You cannot delete your own account")
    if not db.delete_user(user_id):
        raise HTTPException(status_code=404, detail="User not found")
    # The stored sessions are gone; this drops the ones cached in memory.
    security.forget_user_sessions(user_id)
    db.add_audit("user_deleted", user_id=actor.user_id, username=actor.username, target=target["username"],
                 detail={"user_id": user_id, "role": target["role"], "company_id": target.get("company_id")},
                 client_ip=_ip(request))
    return {"deleted": user_id}


@router.get("/companies")
def list_companies(actor: CurrentUser = Depends(_super_admin)):
    return [{**c, "dashboards": security.company_dashboards(c["name"], c.get("dashboards"))}
            for c in db.list_companies()]


@router.patch("/companies/{company_id}")
def change_company(company_id: int, body: CompanyChange, request: Request,
                   actor: CurrentUser = Depends(_super_admin)):
    """Suspend or restore a company, or change its user limit."""
    changes = body.model_dump(exclude_none=True)
    try:
        found = db.update_company(company_id, **changes)
    except db.LimitBelowActiveUsers as exc:
        raise HTTPException(status_code=409, detail=security.limit_too_low_message(exc)) from None
    if not found:
        raise HTTPException(status_code=404, detail="Company not found")
    if "is_active" in changes:
        # Signed-in users of a suspended company are cut off on their next request.
        security.clear_session_cache()
    db.add_audit("company_changed", user_id=actor.user_id, username=actor.username,
                 target=str(company_id), detail=changes, client_ip=_ip(request))
    return db.get_company(company_id)


@router.put("/companies/{company_id}/dashboards")
def set_company_dashboards(company_id: int, body: CompanyDashboards, request: Request,
                           actor: CurrentUser = Depends(_super_admin)):
    """Choose the dashboards an organisation's users get. Applies at once."""
    if not db.set_company_dashboards(company_id, body.dashboards):
        raise HTTPException(status_code=404, detail="Company not found")
    # Permissions come with the cached session: drop the cache so open
    # sessions pick up the change on their next request.
    security.clear_session_cache()
    db.add_audit("company_dashboards_set", user_id=actor.user_id, username=actor.username,
                 target=str(company_id), detail={"dashboards": body.dashboards}, client_ip=_ip(request))
    return {"company_id": company_id, "dashboards": body.dashboards}


@router.post("/companies", status_code=201)
def create_company(body: NewCompany, request: Request, actor: CurrentUser = Depends(_super_admin)):
    company_id = db.ensure_company(body.name.strip())
    db.add_audit("company_created", user_id=actor.user_id, username=actor.username, target=body.name,
                 client_ip=_ip(request))
    return {"company_id": company_id, "name": body.name.strip()}


@router.get("/devices")
def list_devices(actor: CurrentUser = Depends(_super_admin)):
    sites = {s["site_id"]: s["name"]
             for c in db.list_companies() for s in db.list_sites(c["company_id"])}
    return [{**d, "site_name": sites.get(d.get("site_id"))} for d in db.list_devices()]


@router.put("/devices/{device_id}/assignment")
def assign_device(device_id: str, body: DeviceAssignment, request: Request,
                  actor: CurrentUser = Depends(_super_admin)):
    """Move a machine to an organisation; its whole history goes with it."""
    if not db.device_exists(device_id):
        raise HTTPException(status_code=404, detail="Device not found")
    if not any(c["company_id"] == body.company_id for c in db.list_companies()):
        raise HTTPException(status_code=404, detail="Company not found")
    site_id = db.ensure_site(body.company_id, body.site.strip())
    db.assign_device(device_id, body.company_id, site_id)
    db.add_audit("device_assigned", user_id=actor.user_id, username=actor.username, target=device_id,
                 detail={"company_id": body.company_id, "site": body.site}, client_ip=_ip(request))
    return {"device_id": device_id, "company_id": body.company_id, "site_id": site_id}


@router.post("/devices", status_code=201)
def create_device(body: NewDevice, request: Request, actor: CurrentUser = Depends(_super_admin)):
    """Register a machine under a company before it sends any data.

    The machine appears in the dashboards straight away with no telemetry, so an
    operator can tell a machine that was never connected ("provisioned") from one
    that is merely offline.
    """
    device_id = body.device_id.strip()
    if db.device_exists(device_id):
        raise HTTPException(status_code=409, detail="Device already registered")
    if not any(c["company_id"] == body.company_id for c in db.list_companies()):
        raise HTTPException(status_code=404, detail="Company not found")
    site_id = db.ensure_site(body.company_id, body.site.strip())
    db.assign_device(device_id, body.company_id, site_id, (body.name or "").strip() or device_id)
    db.set_device_status(device_id, "provisioned")
    password = _issue_credential(device_id, actor, request, action="device_created",
                                 detail={"company_id": body.company_id, "site": body.site})
    return {"device_id": device_id, "company_id": body.company_id, "site_id": site_id,
            "status": "provisioned", "password": password, "machine_host": _machine_host()}


@router.post("/devices/{device_id}/credentials/rotate", status_code=201)
def replace_device_credential(device_id: str, request: Request, actor: CurrentUser = Depends(_super_admin)):
    """Issue a new password; every earlier one stops working."""
    if not db.device_exists(device_id):
        raise HTTPException(status_code=404, detail="Device not found")
    revoked = db.revoke_all_device_credentials(device_id)
    password = _issue_credential(device_id, actor, request, action="device_credentials_rotated",
                                 detail={"revoked": revoked})
    return {"device_id": device_id, "password": password, "machine_host": _machine_host()}


@router.patch("/devices/{device_id}")
def change_device(device_id: str, body: DeviceChange, request: Request,
                  actor: CurrentUser = Depends(_super_admin)):
    """Enable, disable or rename a machine. There is no delete: history is kept."""
    if not db.device_exists(device_id):
        raise HTTPException(status_code=404, detail="Device not found")
    name = (body.name or "").strip()
    if name:
        db.rename_device(device_id, name)
        db.add_audit("device_renamed", user_id=actor.user_id, username=actor.username,
                     target=device_id, detail={"name": name}, client_ip=_ip(request))
    if body.enabled is not None:
        row = next(d for d in db.list_devices() if d["device_id"] == device_id)
        status = "suspended" if not body.enabled else \
            "active" if row.get("last_seen") else "provisioned"
        db.set_device_status(device_id, status)
        db.add_audit("device_enabled" if body.enabled else "device_disabled", user_id=actor.user_id,
                     username=actor.username, target=device_id, client_ip=_ip(request))
        broker_accounts.sync()
    return next(d for d in db.list_devices() if d["device_id"] == device_id)


@router.post("/devices/{device_id}/credentials", status_code=201)
def rotate_device_credential(device_id: str, request: Request, actor: CurrentUser = Depends(_super_admin)):
    """Issue a second password for a machine.

    The existing one keeps working until it is revoked, so a machine can be
    moved over without losing telemetry.
    """
    if not db.device_exists(device_id):
        raise HTTPException(status_code=404, detail="Device not found")
    return {"device_id": device_id, "password": _issue_credential(device_id, actor, request,
                                                                  action="device_credential_issued")}


@router.get("/devices/{device_id}/credentials")
def device_credentials(device_id: str, actor: CurrentUser = Depends(_super_admin)):
    if not db.device_exists(device_id):
        raise HTTPException(status_code=404, detail="Device not found")
    # Hashes are never returned: there is nothing here anyone can replay.
    return [
        {k: v for k, v in c.items() if k != "password_hash"}
        for c in db.live_device_credentials(device_id)
    ]


@router.delete("/devices/{device_id}/credentials/{credential_id}")
def revoke_credential(device_id: str, credential_id: int, request: Request,
                      actor: CurrentUser = Depends(_super_admin)):
    if not db.revoke_device_credential(credential_id):
        raise HTTPException(status_code=404, detail="Credential not found or already revoked")
    db.add_audit("device_credential_revoked", user_id=actor.user_id, username=actor.username,
                 target=device_id, detail={"credential_id": credential_id}, client_ip=_ip(request))
    broker_accounts.sync()
    return {"revoked": credential_id}


@router.patch("/devices/{device_id}/status")
def change_device_status(device_id: str, body: DeviceStatus, request: Request,
                         actor: CurrentUser = Depends(_super_admin)):
    """Suspend a machine (its credentials stop working) or bring it back."""
    if not db.device_exists(device_id):
        raise HTTPException(status_code=404, detail="Device not found")
    db.set_device_status(device_id, body.status)
    db.add_audit("device_status_changed", user_id=actor.user_id, username=actor.username,
                 target=device_id, detail={"status": body.status}, client_ip=_ip(request))
    broker_accounts.sync()
    return {"device_id": device_id, "status": body.status}


@router.get("/sites")
def list_sites(company_id: int, actor: CurrentUser = Depends(_super_admin)):
    return db.list_sites(company_id)


@router.get("/audit")
def audit_log(limit: int = 200, actor: CurrentUser = Depends(require_permission(VIEW_AUDIT))):
    return db.list_audit(max(1, min(limit, 1000)))
