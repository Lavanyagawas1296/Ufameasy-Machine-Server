"""Machine logins for the MQTT broker, kept up to date by the server.

Mosquitto reads its accounts from a password file. The server writes the
machine accounts to UFAM_BROKER_ACCOUNTS_FILE, a volume shared with the
mosquitto container; deploy/mosquitto/start.sh merges it with the broker's own
password file (the `server` account) and reloads Mosquitto when it changes.
Adding, disabling or re-keying a machine on /admin therefore needs no command
on the VPS.

The broker keeps its last accounts while the server is down, so machines stay
connected through a server restart or redeploy.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import secrets
import tempfile
from pathlib import Path

from server import db

logger = logging.getLogger(__name__)

# Mosquitto's "$7$" format: PBKDF2-HMAC-SHA512, a 12-byte salt and a 64-byte
# hash, both base64. 101 rounds is mosquitto_passwd's default; the machine
# passwords are 192 random bits, so the round count adds nothing to guess against.
_ITERATIONS = 101
_SALT_BYTES = 12

# The only lines ever written. start.sh applies the same check, so a broken
# line can never reach Mosquitto.
LINE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}:\$7\$[0-9]+\$[A-Za-z0-9+/]{16}\$[A-Za-z0-9+/]{86}==$")


def mosquitto_hash(password: str) -> str:
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha512", password.encode("utf-8"), salt, _ITERATIONS)
    return "$7${}${}${}".format(_ITERATIONS, base64.b64encode(salt).decode(), base64.b64encode(digest).decode())


def accounts_file() -> Path | None:
    path = os.getenv("UFAM_BROKER_ACCOUNTS_FILE", "").strip()
    return Path(path) if path else None


def render() -> str:
    lines = [f"{device_id}:{broker_hash}" for device_id, broker_hash in db.broker_accounts()]
    return "".join(line + "\n" for line in lines if LINE_RE.match(line))


def sync() -> bool:
    """Write the machine accounts file if it changed. True when it was written."""
    path = accounts_file()
    if path is None:
        return False
    try:
        content = render()
        try:
            if path.read_text() == content:
                return False
        except FileNotFoundError:
            pass
        # Replace in one step: the broker never sees a half-written file.
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".accounts-")
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(content)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        logger.info("Broker machine accounts updated (%d machines)", content.count("\n"))
        return True
    except Exception:
        logger.exception("Could not update the broker machine accounts in %s", path)
        return False
