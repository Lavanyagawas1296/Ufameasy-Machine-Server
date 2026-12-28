"""Single source of truth for the server database schema.

PostgreSQL (production) is migrated with Alembic from this metadata
(see ``migrations/``).  The SQLite fallback used by tests and single-PC
installs is created from the same metadata with ``create_all``.

Timestamps stay ISO-8601 text to keep parity with the existing data and
the string comparisons the API already relies on.
"""

from __future__ import annotations

from sqlalchemy import (
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData()

# JSON documents are JSONB on PostgreSQL (queryable for analytics / AI
# training) and plain text on SQLite.
JsonText = Text().with_variant(JSONB(), "postgresql")

# ---------------------------------------------------------------------------
# Tenancy: companies -> sites -> devices (users/roles arrive with RBAC)
# ---------------------------------------------------------------------------

companies = Table(
    "companies",
    metadata,
    Column("company_id", Integer, primary_key=True, autoincrement=True),
    Column("name", Text, nullable=False, unique=True),
    Column("created_at", Text, nullable=False),
    # Dashboards its users get: 'main', 'customer' (PGP) or 'both'.
    # NULL until chosen on /admin (see security.company_dashboards).
    Column("dashboards", Text),
    # Active accounts allowed (company admin included); see db.DEFAULT_MAX_USERS.
    Column("max_users", Integer, nullable=False, server_default=text("10")),
    # 0 = suspended by the super admin: none of its users can sign in.
    # Its machines keep sending data.
    Column("is_active", Integer, nullable=False, server_default=text("1")),
)

sites = Table(
    "sites",
    metadata,
    Column("site_id", Integer, primary_key=True, autoincrement=True),
    Column("company_id", Integer, ForeignKey("companies.company_id"), nullable=False),
    Column("name", Text, nullable=False),
    Column("created_at", Text, nullable=False),
    UniqueConstraint("company_id", "name", name="uq_sites_company_name"),
)

devices = Table(
    "devices",
    metadata,
    Column("device_id", Text, primary_key=True),
    Column("name", Text),
    Column("last_seen", Text),
    Column("machine_ip", Text),
    # provisioned (registered, never reported) | active | suspended
    Column("status", Text),
    Column("created_at", Text),
    Column("first_seen", Text),
    # NULL = not yet assigned to a customer (visible to super admins only).
    Column("company_id", Integer, ForeignKey("companies.company_id"), nullable=True),
    Column("site_id", Integer, ForeignKey("sites.site_id"), nullable=True),
    # 1 = the organisation's admin has disabled it: hidden from that organisation's
    # viewers and operators. It still reports; only "suspended" refuses the machine.
    Column("company_disabled", Integer, nullable=False, server_default=text("0")),
)

# A machine belongs to one company (devices.company_id) and may also be shown to
# others, e.g. our own test machine. A share gives the same access as ownership.
device_shares = Table(
    "device_shares",
    metadata,
    Column("device_id", Text, ForeignKey("devices.device_id"), primary_key=True),
    Column("company_id", Integer, ForeignKey("companies.company_id"), primary_key=True),
    Column("created_at", Text, nullable=False),
)

# One credential per machine, used for both MQTT and the telemetry ingest API.
# Several live rows per device allow rotation with an overlap window.
device_credentials = Table(
    "device_credentials",
    metadata,
    Column("credential_id", Integer, primary_key=True, autoincrement=True),
    Column("device_id", Text, ForeignKey("devices.device_id"), nullable=False),
    # argon2 hash; the password itself is never stored and cannot be read back.
    Column("password_hash", Text, nullable=False),
    # The same password in Mosquitto's password-file format (server/broker_accounts.py).
    Column("broker_hash", Text),
    Column("created_at", Text, nullable=False),
    Column("created_by", Integer, ForeignKey("users.user_id"), nullable=True),
    Column("expires_at", Text),
    Column("revoked_at", Text),
    Column("last_used_at", Text),
    Index("idx_device_credentials_device", "device_id"),
)

# ---------------------------------------------------------------------------
# Users, login sessions and audit trail (RBAC)
# Roles: super_admin, operator (internal staff, all machines);
#        customer_admin, customer_operator, customer_viewer (one company's machines).
# ---------------------------------------------------------------------------

users = Table(
    "users",
    metadata,
    Column("user_id", Integer, primary_key=True, autoincrement=True),
    Column("username", Text, nullable=False),
    # lower-cased username; logins are case-insensitive
    Column("username_key", Text, nullable=False, unique=True),
    Column("display_name", Text),
    Column("password_hash", Text, nullable=False),
    Column("role", Text, nullable=False),
    Column("company_id", Integer, ForeignKey("companies.company_id"), nullable=True),
    Column("is_active", Integer, nullable=False, server_default=text("1")),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    Column("last_login_at", Text),
    # Customer viewers/operators: 1 = every machine of the organisation,
    # 0 = only the machines listed in user_devices.
    Column("all_devices", Integer, nullable=False, server_default=text("1")),
    # 1 = deactivated by the super admin; only the super admin can change it back.
    Column("locked_by_admin", Integer, nullable=False, server_default=text("0")),
)

# The machines a customer viewer/operator may use when users.all_devices = 0.
user_devices = Table(
    "user_devices",
    metadata,
    Column("user_id", Integer, ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True),
    Column("device_id", Text, ForeignKey("devices.device_id"), primary_key=True),
)

user_sessions = Table(
    "user_sessions",
    metadata,
    # SHA-256 of the cookie token; the token itself is never stored.
    Column("token_hash", Text, primary_key=True),
    Column("user_id", Integer, ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False),
    Column("created_at", Text, nullable=False),
    Column("last_seen_at", Text, nullable=False),
    Column("expires_at", Text, nullable=False),
    Column("client_ip", Text),
    Column("user_agent", Text),
    Column("revoked_at", Text),
    Index("idx_user_sessions_user", "user_id"),
)

audit_log = Table(
    "audit_log",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("ts", Text, nullable=False),
    Column("user_id", Integer),
    Column("username", Text),
    Column("action", Text, nullable=False),
    Column("target", Text),
    Column("detail", Text),
    Column("client_ip", Text),
    Index("idx_audit_log_ts", "ts"),
)

# ---------------------------------------------------------------------------
# Machine runs
# ---------------------------------------------------------------------------

param_snapshots = Table(
    "param_snapshots",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("slice_idx", Text, nullable=False),
    Column("param_id", Text, nullable=False),
    Column("field", Text),
    Column("domain", Text),
    Column("value", Text),
    Column("unit", Text),
    Column("timestamp", Text),
    Column("received_at", Text, nullable=False),
)

sessions = Table(
    "sessions",
    metadata,
    Column("session_id", Text, primary_key=True),
    Column("device_id", Text, ForeignKey("devices.device_id")),
    Column("file_name", Text),
    Column("total_layers", Integer),
    Column("status", Text),
    Column("started_at", Text),
    Column("ended_at", Text),
    # Job settings read from the G-code header (JSON list of sections).
    Column("gcode_params", Text),
    Index("idx_sessions_device_started", "device_id", "started_at"),
)

slice_data = Table(
    "slice_data",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("session_id", Text, ForeignKey("sessions.session_id", ondelete="CASCADE")),
    Column("slice_index", Integer),
    Column("params_json", Text),
    Column("recorded_at", Text),
    Index("idx_slice_data_session", "session_id", "slice_index"),
    Index("idx_slice_data_recorded_at", "recorded_at"),
)

RUNTIME_COLUMNS = (
    ("current_layer", Integer),
    ("execution_state", Text),
    ("laser_on", Integer),
    ("gas_enabled", Integer),
    ("laser_power", Float),
    ("laser_power_pct", Float),
    ("machine_connected", Integer),
    ("connection_state", Text),
    ("powder_enabled", Integer),
    ("shielding_enabled", Integer),
    ("light_enabled", Integer),
    ("feeder_last_purge", Text),
    ("elapsed_seconds", Float),
    ("estimated_seconds", Float),
    ("remaining_seconds", Float),
    ("feed_override_pct", Float),
    ("working_distance_mm", Float),
    ("spot_size_um", Float),
    ("melt_pool_high", Float),
    ("melt_pool_low", Float),
    ("closed_loop_control", Integer),
    ("post_processor", Text),
    ("enable_gcode_arcs", Integer),
    ("include_gcode_comments", Integer),
    ("jog_speed_pct", Float),
    ("rotary_speed_pct", Float),
    ("jog_step_mm", Float),
    ("MAX_LASER_POWER", Float),
    ("progress_pct", Float),
    ("xma", Text),
    ("xmr", Text),
    ("time_remaining", Text),
)

runtime_log = Table(
    "runtime_log",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("session_id", Text, ForeignKey("sessions.session_id", ondelete="CASCADE")),
    *(Column(name, type_) for name, type_ in RUNTIME_COLUMNS),
    Column("recorded_at", Text),
    Index("idx_runtime_log_session", "session_id", "recorded_at"),
    Index("idx_runtime_log_recorded_at", "recorded_at"),
)

# ---------------------------------------------------------------------------
# Remote Machine Control
# ---------------------------------------------------------------------------

rmc_commands = Table(
    "rmc_commands",
    metadata,
    Column("cmd_id", Text, primary_key=True),
    Column("device_id", Text, nullable=False),
    Column("action", Text, nullable=False),
    Column("params_json", Text, nullable=False),
    Column("issued_by", Text, nullable=False),
    Column("issued_at", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("reason_code", Text),
    Column("updated_at", Text, nullable=False),
    Index("idx_rmc_commands_device_issued", "device_id", "issued_at"),
)

rmc_command_history = Table(
    "rmc_command_history",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("cmd_id", Text, ForeignKey("rmc_commands.cmd_id"), nullable=False),
    Column("status", Text, nullable=False),
    Column("reason_code", Text),
    Column("message", Text),
    Column("recorded_at", Text, nullable=False),
    Index("idx_rmc_command_history_cmd", "cmd_id"),
)

rmc_control_locks = Table(
    "rmc_control_locks",
    metadata,
    Column("device_id", Text, primary_key=True),
    Column("issued_by", Text, nullable=False),
    Column("client_id", Text, nullable=False, server_default=text("''")),
    Column("operator_name", Text, nullable=False, server_default=text("''")),
    Column("acquired_at", Text, nullable=False),
    Column("touched_at", Text, nullable=False),
)

rmc_lock_events = Table(
    "rmc_lock_events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("device_id", Text, nullable=False),
    Column("event", Text, nullable=False),
    Column("issued_by", Text, nullable=False),
    Column("operator_name", Text, nullable=False),
    Column("recorded_at", Text, nullable=False),
)

rmc_server_files = Table(
    "rmc_server_files",
    metadata,
    Column("file_id", Text, primary_key=True),
    Column("display_name", Text, nullable=False),
    Column("size", Integer, nullable=False),
    Column("sha256", Text, nullable=False),
    Column("uploaded_by", Text, nullable=False),
    Column("uploaded_at", Text, nullable=False),
    Column("stored_name", Text, nullable=False),
    # The uploader's company; NULL = uploaded by staff, visible to staff only.
    Column("company_id", Integer, ForeignKey("companies.company_id"), nullable=True),
)
# The same file may exist once per company.
Index("uq_rmc_server_files_sha_company", rmc_server_files.c.sha256,
      text("COALESCE(company_id, 0)"), unique=True)

gcode_files = Table(
    "gcode_files",
    metadata,
    Column("sha256", Text, primary_key=True),
    Column("file_name", Text, nullable=False),
    Column("size", Integer, nullable=False),
    Column("first_seen", Text, nullable=False),
    Column("last_seen", Text, nullable=False),
    Column("device_id", Text),
)

# Further machines that used a file gcode_files already holds for another one.
gcode_file_devices = Table(
    "gcode_file_devices",
    metadata,
    Column("sha256", Text, primary_key=True),
    Column("device_id", Text, primary_key=True),
    Column("file_name", Text, nullable=False),
    Column("last_seen", Text, nullable=False),
)

# ---------------------------------------------------------------------------
# Machine telemetry (UFAMeasy events, pushed by the machines' cloud forwarder
# and by UFAMeasy's in-app cloud sync; both live in the UFAMeasy repo).
# Kept for TELEMETRY_RETENTION_DAYS (default 180, 0 = forever): db.purge_old_telemetry.
# ---------------------------------------------------------------------------

telemetry_events = Table(
    "telemetry_events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("event_id", Text),
    Column("timestamp", Text),
    Column("category", Text),
    Column("severity", Text),
    Column("source", Text),
    Column("session_id", Text),
    Column("event_type", Text),
    Column("payload", JsonText),
    Column("device_id", Text),
    Index("idx_telemetry_event_id", "event_id", unique=True),
    Index("idx_telemetry_timestamp", "timestamp"),
    Index("idx_telemetry_event_type", "event_type"),
)

# Tables that live in the separate SQLite telemetry file in fallback mode.
TELEMETRY_TABLES = (telemetry_events,)
MAIN_TABLES = tuple(t for t in metadata.sorted_tables if t not in TELEMETRY_TABLES)
