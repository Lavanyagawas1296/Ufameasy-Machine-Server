"""User, company and machine administration API.

super_admin     manages every user, company and machine assignment; reads the audit log.
customer_admin  manages customer_viewer accounts of their own company only.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from server import db, security
from server.security import (
    CUSTOMER_VIEWER,
    MANAGE_COMPANY_USERS,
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


class DeviceAssignment(BaseModel):
    company_id: int
    site: str = Field(default="Main Site", min_length=1, max_length=100)


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _check_scope(actor: CurrentUser, role: str, company_id: int | None) -> None:
    """customer_admin may only touch viewer accounts of their own company."""
    if actor.has(MANAGE_USERS):
        return
    if role != CUSTOMER_VIEWER or company_id != actor.company_id:
        raise HTTPException(status_code=403, detail="You can only manage viewer accounts of your company")


def _target(actor: CurrentUser, user_id: int) -> dict:
    user = db.get_user(user_id)
    if user is None or (not actor.has(MANAGE_USERS) and user.get("company_id") != actor.company_id):
        raise HTTPException(status_code=404, detail="User not found")
    return user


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
    user_id = db.create_user(body.username.strip(), security.hash_password(body.password), body.role,
                             company_id, body.display_name)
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
    db.update_user(user_id, **changes)
    if password or "is_active" in changes or new_role != target["role"] or \
            changes.get("company_id", target.get("company_id")) != target.get("company_id"):
        security.forget_user_sessions(user_id)
    safe = {k: v for k, v in changes.items() if k != "password_hash"}
    db.add_audit("user_changed", user_id=actor.user_id, username=actor.username, target=target["username"],
                 detail={**safe, "password_reset": bool(password)}, client_ip=_ip(request))
    return db.get_user(user_id)


@router.get("/companies")
def list_companies(actor: CurrentUser = Depends(_super_admin)):
    return db.list_companies()


@router.post("/companies", status_code=201)
def create_company(body: NewCompany, request: Request, actor: CurrentUser = Depends(_super_admin)):
    company_id = db.ensure_company(body.name.strip())
    db.add_audit("company_created", user_id=actor.user_id, username=actor.username, target=body.name,
                 client_ip=_ip(request))
    return {"company_id": company_id, "name": body.name.strip()}


@router.get("/devices")
def list_devices(actor: CurrentUser = Depends(_super_admin)):
    return db.list_devices()


@router.put("/devices/{device_id}/assignment")
def assign_device(device_id: str, body: DeviceAssignment, request: Request,
                  actor: CurrentUser = Depends(_super_admin)):
    if not any(c["company_id"] == body.company_id for c in db.list_companies()):
        raise HTTPException(status_code=404, detail="Company not found")
    site_id = db.ensure_site(body.company_id, body.site.strip())
    db.assign_device(device_id, body.company_id, site_id)
    db.add_audit("device_assigned", user_id=actor.user_id, username=actor.username, target=device_id,
                 detail={"company_id": body.company_id, "site": body.site}, client_ip=_ip(request))
    return {"device_id": device_id, "company_id": body.company_id, "site_id": site_id}


@router.get("/audit")
def audit_log(limit: int = 200, actor: CurrentUser = Depends(require_permission(VIEW_AUDIT))):
    return db.list_audit(max(1, min(limit, 1000)))
