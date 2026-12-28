"""An organisation's self-service console, and every user's own password.

/api/org/*   customer_admin only, and only ever for their own company:
             - users: create viewers and operators, set or reset their
               passwords, choose which machines each may use, enable/disable;
             - machines: list them, enable or disable them for the
               organisation (registering and removing stays with the provider).
/api/me/password   providers and organisation admins change their own password.
                   Viewers and operators cannot: their admin sets and resets it.

Another company's users and machines answer 404, never 403, so their existence
cannot be probed.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from server import db, security
from server.security import (
    MANAGE_COMPANY_MACHINES,
    ORG_MEMBER_ROLES,
    CurrentUser,
    current_user,
    require_permission,
)

router = APIRouter(tags=["organisation"])
_require_org_admin = require_permission(MANAGE_COMPANY_MACHINES)


def _org_admin(actor: CurrentUser = Depends(_require_org_admin)) -> CurrentUser:
    # The provider's own staff have no company: they use /admin instead.
    if actor.company_id is None:
        raise HTTPException(status_code=403, detail="Not allowed for your role")
    return actor


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


class NewMember(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=security.MIN_PASSWORD_LENGTH, max_length=256)
    role: str
    display_name: str | None = Field(default=None, max_length=100)
    all_devices: bool = True
    device_ids: list[str] = Field(default_factory=list, max_length=500)


class MemberChange(BaseModel):
    display_name: str | None = Field(default=None, max_length=100)
    role: str | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=security.MIN_PASSWORD_LENGTH, max_length=256)
    all_devices: bool | None = None
    device_ids: list[str] | None = Field(default=None, max_length=500)


class MachineChange(BaseModel):
    enabled: bool


class PasswordChange(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=security.MIN_PASSWORD_LENGTH, max_length=256)


def _check_member_role(role: str) -> None:
    if role not in ORG_MEMBER_ROLES:
        raise HTTPException(status_code=422, detail="Role must be customer_viewer or customer_operator")


def _check_devices(actor: CurrentUser, device_ids: list[str]) -> list[str]:
    allowed = set(db.company_device_ids(actor.company_id))
    unknown = sorted({d for d in device_ids if d not in allowed})
    if unknown:
        raise HTTPException(status_code=422, detail=f"Not a machine of your organisation: {', '.join(unknown)}")
    return sorted(set(device_ids))


def _member(actor: CurrentUser, user_id: int) -> dict:
    """A viewer/operator of the admin's own company, or 404."""
    user = db.get_user(user_id)
    if user is None or user.get("company_id") != actor.company_id:
        raise HTTPException(status_code=404, detail="User not found")
    if user["role"] not in ORG_MEMBER_ROLES:
        # Admin accounts are created and reset by the provider; one's own
        # password is changed under /api/me/password.
        raise HTTPException(status_code=403, detail="Only your provider can change an admin account")
    if user.get("locked_by_admin"):
        # Disabled by the super admin: that decision is final for the org admin.
        raise HTTPException(status_code=403, detail=security.locked_by_admin_detail())
    return user


def _with_devices(user: dict) -> dict:
    all_devices = bool(user.get("all_devices", 1))
    return {**user, "all_devices": all_devices,
            "device_ids": [] if all_devices else db.user_device_ids(user["user_id"])}


# ------------------------------------------------------------------- overview
@router.get("/api/org")
def organisation(actor: CurrentUser = Depends(_org_admin)):
    company = db.get_company(actor.company_id) or {}
    return {"company_id": actor.company_id, "name": company.get("name"),
            "roles": list(ORG_MEMBER_ROLES),
            # Seats: active accounts (this admin included) against the limit.
            "max_users": company.get("max_users", db.DEFAULT_MAX_USERS),
            "active_users": company.get("active_users", 0),
            # Who to contact about the limit or a disabled account.
            "provider": security.provider_name()}


# ---------------------------------------------------------------------- users
@router.get("/api/org/users")
def list_members(actor: CurrentUser = Depends(_org_admin)):
    return [_with_devices(u) for u in db.list_users(actor.company_id)]


@router.post("/api/org/users", status_code=201)
def create_member(body: NewMember, request: Request, actor: CurrentUser = Depends(_org_admin)):
    _check_member_role(body.role)
    username = body.username.strip()
    if len(username) < 3:
        raise HTTPException(status_code=422, detail="Username must be at least 3 characters")
    devices = [] if body.all_devices else _check_devices(actor, body.device_ids)
    if db.get_user_with_hash(username):
        raise HTTPException(status_code=409, detail="Username already exists")
    try:
        user_id = db.create_user(username, security.hash_password(body.password), body.role,
                                 actor.company_id, (body.display_name or "").strip() or None)
    except db.UserLimitReached as exc:
        raise HTTPException(status_code=409,
                                detail=security.user_limit_message(exc, for_provider=False)) from None
    db.set_user_devices(user_id, body.all_devices, devices)
    db.add_audit("org_user_created", user_id=actor.user_id, username=actor.username, target=username,
                 detail={"role": body.role, "company_id": actor.company_id,
                         "all_devices": body.all_devices, "device_ids": devices},
                 client_ip=_ip(request))
    return _with_devices(db.get_user(user_id))


@router.patch("/api/org/users/{user_id}")
def change_member(user_id: int, body: MemberChange, request: Request, actor: CurrentUser = Depends(_org_admin)):
    target = _member(actor, user_id)
    changes = body.model_dump(exclude_unset=True)
    if changes.get("role") is not None:
        _check_member_role(changes["role"])
    access_changed = "all_devices" in changes or "device_ids" in changes
    if access_changed:
        all_devices = changes.pop("all_devices", None)
        device_ids = changes.pop("device_ids", None)
        if all_devices is None:
            all_devices = bool(target.get("all_devices", 1))
        if device_ids is None:
            device_ids = db.user_device_ids(user_id)
        devices = [] if all_devices else _check_devices(actor, device_ids)
    password = changes.pop("password", None)
    fields = {k: v for k, v in changes.items() if v is not None or k == "display_name"}
    if "display_name" in fields:
        fields["display_name"] = (fields["display_name"] or "").strip() or None
    if password:
        fields["password_hash"] = security.hash_password(password)
    if fields:
        # Before the machine list: a reactivation refused for lack of seats
        # must leave the account exactly as it was.
        try:
            db.update_user(user_id, **fields)
        except db.UserLimitReached as exc:
            raise HTTPException(status_code=409,
                                detail=security.user_limit_message(exc, for_provider=False)) from None
    if access_changed:
        db.set_user_devices(user_id, all_devices, devices)
    # A new password, a new role or a disabled account ends the user's sessions.
    # A changed machine list does not need to: it is read on every request.
    if password or fields.get("is_active") is False or fields.get("role", target["role"]) != target["role"]:
        security.forget_user_sessions(user_id)
    detail = {k: v for k, v in fields.items() if k != "password_hash"}
    if access_changed:
        detail["all_devices"] = all_devices
        detail["device_ids"] = devices
    db.add_audit("org_user_changed", user_id=actor.user_id, username=actor.username, target=target["username"],
                 detail={**detail, "password_reset": bool(password)}, client_ip=_ip(request))
    return _with_devices(db.get_user(user_id))


# ------------------------------------------------------------------- machines
@router.get("/api/org/machines")
def list_machines(actor: CurrentUser = Depends(_org_admin)):
    return [
        {
            "device_id": d["device_id"],
            "name": d.get("name") or d["device_id"],
            "last_seen": d.get("last_seen"),
            # Set by the provider: a suspended machine is refused altogether.
            "suspended": d.get("status") == "suspended",
            "enabled": not d.get("company_disabled"),
            # Shared machines belong to another organisation: view only here.
            "owned": d.get("company_id") == actor.company_id,
        }
        for d in db.list_company_devices(actor.company_id)
    ]


@router.patch("/api/org/machines/{device_id}")
def change_machine(device_id: str, body: MachineChange, request: Request,
                   actor: CurrentUser = Depends(_org_admin)):
    """Disable a machine for the organisation's viewers and operators, or enable it.

    The machine keeps reporting, so no data is lost while it is disabled.
    """
    owned = {d["device_id"] for d in db.list_company_devices(actor.company_id)
             if d.get("company_id") == actor.company_id}
    if device_id not in owned:
        raise HTTPException(status_code=404, detail="Machine not found")
    db.set_company_disabled(device_id, not body.enabled)
    db.add_audit("org_machine_enabled" if body.enabled else "org_machine_disabled", user_id=actor.user_id,
                 username=actor.username, target=device_id, detail={"company_id": actor.company_id},
                 client_ip=_ip(request))
    return {"device_id": device_id, "enabled": body.enabled}


# ------------------------------------------------------------- own password
@router.post("/api/me/password", status_code=204)
def change_own_password(body: PasswordChange, request: Request, user: CurrentUser = Depends(current_user)):
    """A provider or organisation admin changes their own password; other sessions end."""
    if not security.manages_passwords(user):
        raise HTTPException(status_code=403, detail="Ask your organisation's admin to change your password")
    account = db.get_user_with_hash(user.username)
    if account is None or not security.verify_password(account.get("password_hash"), body.current_password):
        db.add_audit("password_change_failed", user_id=user.user_id, username=user.username,
                     client_ip=_ip(request))
        raise HTTPException(status_code=403, detail="Current password is wrong")
    if body.new_password == body.current_password:
        raise HTTPException(status_code=422, detail="The new password must be different")
    db.update_user(user.user_id, password_hash=security.hash_password(body.new_password))
    security.forget_user_sessions(user.user_id, except_token_hash=user.token_hash)
    db.add_audit("password_changed", user_id=user.user_id, username=user.username, client_ip=_ip(request))
