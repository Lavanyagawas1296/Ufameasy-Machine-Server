"""Test-suite environment.

Runs before any test module imports the server, so these values win over
.env (python-dotenv never overrides variables that are already set).

* The unit suite uses the SQLite fallback with per-test temporary files.
  PostgreSQL-specific tests (tests/test_postgres.py) read TEST_DATABASE_URL.
* The operator dashboard API is tested with CUSTOMER_MODE off; customer
  tests enable what they need themselves.
"""

import os
from pathlib import Path

from dotenv import dotenv_values

_env_file = Path(__file__).resolve().parent.parent / ".env"
_file_values = dotenv_values(_env_file) if _env_file.is_file() else {}

os.environ.setdefault("TEST_DATABASE_URL", (_file_values.get("TEST_DATABASE_URL") or "").strip())
os.environ["DATABASE_URL"] = ""
os.environ["CUSTOMER_MODE"] = "0"
# The suite tests the default (customer RMC on), whatever .env says; the
# switch's own tests turn it off themselves.
os.environ["UFAM_CUSTOMER_RMC"] = "1"
