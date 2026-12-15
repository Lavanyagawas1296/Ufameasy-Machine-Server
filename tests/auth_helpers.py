"""Create real user accounts + login sessions for tests (current test database)."""

from __future__ import annotations

from server import db, security
from server.security import AUTH_COOKIE_NAME  # noqa: F401  (re-exported for tests)

# One Argon2 hash reused for every test user keeps tests fast.
_PASSWORD = "test-password-123"
_HASH = security.hash_password(_PASSWORD)


def create_user(username: str, role: str = "super_admin", device: str | None = None,
                company: str = "Test Company") -> dict:
    """Create (or reuse) a user. Customer roles get *company*, with *device* assigned to it."""
    existing = db.get_user_with_hash(username)
    if existing:
        return existing
    company_id = None
    if role in security.CUSTOMER_ROLES:
        company_id = db.ensure_company(company)
        if device:
            db.assign_device(device, company_id, db.ensure_site(company_id, "Main Site"))
    db.create_user(username, _HASH, role, company_id)
    return db.get_user_with_hash(username)


def create_access_token(username: str, role: str = "super_admin", device: str | None = None,
                        company: str = "Test Company") -> str:
    """Return a valid ``ufam_auth`` cookie value for a (new) user with *role*."""
    user = create_user(username, role, device, company)
    return security.create_login_session(user, "127.0.0.1", "tests")


PASSWORD = _PASSWORD
