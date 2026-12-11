"""
MQTT client bridge for UFAMeasy machine telemetry.

Owns the Paho MQTT client, subscribes to machine topics, converts incoming
parameter payloads, and updates the shared state store. This module is the
ingest side of the MQTT -> StateStore -> API architecture.
"""
import asyncio
import json
import logging
import os
import re
import threading
import time
import paho.mqtt.client as mqtt

logger = logging.getLogger(__name__)

from server.customer_config import MQTT_STATUS_FRESHNESS_S

from server.db import (
    close_session,
    create_session,
    insert_runtime_log,
    insert_slice_data,
    register_device,
    set_device_ip,
    update_session_file_name,
    update_session_total_layers,
    get_running_sessions,
)
from server.state_store import state
from server.ws_manager import manager
from server.rmc_contract import ACK_SEGMENT, FILES_SEGMENT, STATE_SEGMENT


mqtt_event_loop = None
_active_sessions = {}
# Paho callbacks run on the MQTT thread while API/WebSocket handlers read the
# same map, so every mutation goes through these helpers.
_sessions_lock = threading.Lock()
# High-rate runtime topics are persisted at most once per interval per
# session (the live dashboard still receives every message).
RUNTIME_PERSIST_INTERVAL_S = float(os.getenv("RUNTIME_PERSIST_INTERVAL_S", "1.0"))
_runtime_persist_lock = threading.Lock()
_last_runtime_persisted: dict[str, float] = {}
_last_machine_ip: dict[str, str] = {}

# Controller saves RMC downloads as "<12-hex>_<original>"; show the original name
_FILE_PREFIX_RE = re.compile(r"^[0-9a-fA-F]{12}_")
_FILE_NAME_KEYS = ("file_name", "current_file", "RT013")


def _set_active_session(device_id, session_id):
    with _sessions_lock:
        _active_sessions[device_id] = session_id


def _end_active_session(device_id, session_id):
    """Forget *session_id*, unless a newer session already replaced it."""
    with _sessions_lock:
        current = _active_sessions.get(device_id)
        if session_id is None or current is None or current == session_id:
            _active_sessions.pop(device_id, None)
    with _runtime_persist_lock:
        _last_runtime_persisted.pop(session_id, None)


def active_sessions_snapshot() -> dict:
    with _sessions_lock:
        return dict(_active_sessions)


def _should_persist_runtime(session_id) -> bool:
    if RUNTIME_PERSIST_INTERVAL_S <= 0:
        return True
    now = time.monotonic()
    with _runtime_persist_lock:
        last = _last_runtime_persisted.get(session_id)
        if last is not None and now - last < RUNTIME_PERSIST_INTERVAL_S:
            return False
        _last_runtime_persisted[session_id] = now
        return True


def format_duration(seconds) -> str:
    """Same format as UFAMeasy's job_estimator.format_duration (HH:MM:SS or MM:SS)."""
    try:
        total = max(0, int(round(float(seconds))))
    except (TypeError, ValueError):
        return "--:--"
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def _estimate_locally(gcode_path):
    """Optional on-premise fallback: run UFAMeasy's estimator from a local checkout."""
    workbench_path = os.getenv("UFAMEASY_WORKBENCH_PATH", "").strip()
    if not workbench_path or not gcode_path:
        return None
    import sys

    if workbench_path not in sys.path:
        sys.path.insert(0, workbench_path)
    from core.job_estimator import estimate_gcode_file

    return estimate_gcode_file(gcode_path)


def _clean_file_name(name):
    if isinstance(name, str):
        return _FILE_PREFIX_RE.sub("", name.strip())
    return name


def _clean_file_fields(data):
    if isinstance(data, dict):
        for key in _FILE_NAME_KEYS:
            if key in data:
                data[key] = _clean_file_name(data[key])
    return data


def _log_broadcast_error(future):
    """
    Log exceptions raised by background WebSocket broadcasts.
    """
    try:
        future.result()
    except Exception as exc:
        print(f"[WS] Broadcast failed: {exc}")


def _broadcast(message):
    if mqtt_event_loop is not None:
        future = asyncio.run_coroutine_threadsafe(
            manager.broadcast(message),
            mqtt_event_loop,
        )
        future.add_done_callback(_log_broadcast_error)


def on_connect(client, userdata, flags, reason_code, properties=None):
    """
    Subscribe to UFAMeasy topics after the MQTT broker connection succeeds.

    Args:
        client: Paho MQTT client invoking the callback.
        userdata: User data configured on the MQTT client, if any.
        flags: Broker-provided connection flags.
        reason_code: MQTT v5 connection result code.
        properties: Optional MQTT v5 properties supplied by the broker.

    Returns:
        None.

    Side Effects:
        Prints connection status and registers a wildcard topic subscription.
    """
    print("Connected to MQTT broker")
    # One wildcard subscription keeps routing centralized in on_message.
    # client.subscribe("ufameasy/#")
    client.subscribe("ufameasy/#")


def on_disconnect(client, userdata, disconnect_flags, reason_code, properties=None):
    """Record broker disconnects reported by Paho's v2 callback API."""


def on_message(client, userdata, msg):
    """Paho callback: a malformed message must never kill the MQTT thread."""
    try:
        _handle_message(msg)
    except Exception:
        logger.exception("[MQTT] Dropped message on %s", getattr(msg, "topic", "?"))


def _handle_message(msg):
    """
    Handle incoming MQTT messages and update machine state when applicable.

    Args:
        client: Paho MQTT client invoking the callback.
        userdata: User data configured on the MQTT client, if any.
        msg: MQTT message containing topic and payload bytes.

    Returns:
        None.

    Side Effects:
        Decodes payloads, updates the shared state store for parameter topics,
        and writes diagnostic output to stdout.

    Raises:
        UnicodeDecodeError: If the payload cannot be decoded as UTF-8.
    """
    payload = msg.payload.decode()

    topic_parts = msg.topic.split("/")

    # Session reset. Device-scoped (ufameasy/<device_id>/session/reset) clears
    # only that machine. The legacy unscoped topic clears every machine; the
    # broker ACL (deploy/mosquitto/acl) blocks it for machine accounts.
    is_scoped_reset = len(topic_parts) == 4 and topic_parts[0] == "ufameasy" and topic_parts[2:] == ["session", "reset"]
    if msg.topic == "ufameasy/session/reset" or is_scoped_reset:
        reset_device = topic_parts[1] if is_scoped_reset else None
        state.clear_snapshots(reset_device)
        if reset_device is None:
            state.events.clear()
        message = {"type": "session_reset"}
        if reset_device is not None:
            message["device_id"] = reset_device  # dashboards drop other devices' events
        if mqtt_event_loop is not None:
            future = asyncio.run_coroutine_threadsafe(manager.broadcast(message), mqtt_event_loop)
            future.add_done_callback(_log_broadcast_error)
        print(f"[SESSION] Reset — cleared snapshots for {reset_device or 'all devices'}")
        return

    if len(topic_parts) >= 3 and topic_parts[0] == "ufameasy":
        device_id = topic_parts[1]

        if len(topic_parts) == 4 and topic_parts[2] == "rmc":
            channel = topic_parts[3]
            data = json.loads(payload)

            if channel == STATE_SEGMENT:
                updated = state.update_rmc_state(device_id, data)
                register_device(device_id, device_id)
                machine_ip = data.get("machine_ip")
                if isinstance(machine_ip, str) and machine_ip and _last_machine_ip.get(device_id) != machine_ip:
                    set_device_ip(device_id, machine_ip)  # write only when it changes
                    _last_machine_ip[device_id] = machine_ip
                kept, sent = updated.get("seq"), data.get("seq")
                if isinstance(kept, int) and isinstance(sent, int) and kept > sent:
                    # Out-of-order snapshot was ignored; don't make the dashboard
                    # treat it as a fresh heartbeat.
                    print(f"[RMC] Ignored out-of-order state: device={device_id} "
                          f"seq={data.get('seq')} current={updated.get('seq')}")
                    return
                state.update_machine_status(
                    device_id,
                    status=updated.get("job_state"),
                    progress=updated.get("progress"),
                    source="rmc",
                )
                _broadcast({
                    "type": "rmc_state",
                    "device_id": device_id,
                    "data": updated,
                })
                return

            if channel == FILES_SEGMENT:
                if data.get("device_id", device_id) != device_id:
                    raise ValueError("RMC files device_id does not match its topic")
                files = state.update_rmc_files(device_id, data.get("files", []))
                _broadcast({
                    "type": "rmc_files",
                    "device_id": device_id,
                    "data": {"device_id": device_id, "files": files},
                })
                return

            if channel == ACK_SEGMENT:
                from server.rmc_service import rmc_service
                rmc_service.handle_ack(device_id, data)
                _broadcast({
                    "type": "rmc_ack",
                    "device_id": device_id,
                    "data": data,
                })
                return

        if topic_parts[2:] == ["file", "update"]:
            data = json.loads(payload)
            file_name = _clean_file_name(data.get("file_name"))

            # Persist to DB so page reloads show the correct file name
            session_id = _active_sessions.get(device_id)
            if session_id and file_name and file_name.lower() != "unknown":
                try:
                    update_session_file_name(session_id, file_name)
                except Exception as exc:
                    print(f"[DB] update_session_file_name failed: {exc}")

            # UFAMeasy sends the G-code header comment lines with the job so the
            # dashboard can show the settings even for a plain G-code run.
            header = data.get("gcode_header")
            if session_id and isinstance(header, list) and header:
                try:
                    from server.gcode_header import parse_header_lines
                    from server.db import update_session_gcode_params
                    sections = parse_header_lines(header)
                    if sections:
                        update_session_gcode_params(session_id, sections)
                except Exception as exc:
                    print(f"[DB] update_session_gcode_params failed: {exc}")

            # Store in state so WS /init can read it
            if file_name:
                state.update_parameter(device_id, "current_file", file_name)

            _broadcast({
                "type": "file_update",
                "device_id": device_id,
                "file_name": file_name,
            })
            return

        if topic_parts[2:] == ["estimate", "request"]:
            data = json.loads(payload)

            def _run():
                # UFAMeasy sends the finished estimate ("estimate_result"). The
                # server must not depend on UFAMeasy's code or files being on the
                # same computer; only an on-premise install may opt in to
                # re-estimating locally via UFAMEASY_WORKBENCH_PATH.
                pre = data.get("estimate_result")
                if pre and not pre.get("error"):
                    r = pre
                else:
                    r = _estimate_locally(data.get("merged_gcode_path"))
                    if r is None:
                        print(f"[ESTIMATE] No estimate_result from {device_id}; skipping")
                        return
                layer_count = int(r.get("layer_count") or 0) if isinstance(r, dict) else 0
                try:
                    if layer_count:
                        raise FileNotFoundError  # already provided by UFAMeasy
                    with open(data["merged_gcode_path"], "r", encoding="utf-8", errors="ignore") as f:
                        for line in f:
                            if line.strip().upper().startswith("%LAYER_START"):
                                layer_count += 1
                except Exception as e:
                    print(f"[ESTIMATE] layer count error: {e}")
                session_id = _active_sessions.get(device_id)
                if session_id:
                    try:
                        update_session_total_layers(session_id, layer_count)
                    except Exception as e:
                        print(f"[DB] update_session_total_layers failed: {e}")
                    _broadcast({
                        "type": "runtime_update",
                        "device_id": device_id,
                        "session_id": session_id,
                        "data": {"total_layers": layer_count},
                    })
                _broadcast({
                    "type": "estimate_result",
                    "device_id": device_id,
                    "data": {
                        "total_time_fmt": format_duration(r["total_time_s"]),
                        "total_powder_g": r["total_powder_g"],
                        "deposition_efficiency": r["kpis"].get("deposition_efficiency", 0),
                        "total_energy_wh": r["total_energy_wh"],
                        "layer_count": layer_count,
                    }
                })

            threading.Thread(target=_run, daemon=True).start()
            return

        if topic_parts[2:] == ["session", "start"]:
            data = json.loads(payload)
            session_id = data.get("session_id")
            file_name = _clean_file_name(data.get("file_name"))
            total_layers = data.get("total_layers")

            try:
                register_device(device_id, device_id)
                create_session(session_id, device_id, file_name, total_layers)
            except Exception as exc:
                print(f"[DB] session/start failed: {exc}")
            _set_active_session(device_id, session_id)

            _broadcast({
                "type": "session_start",
                "device_id": device_id,
                "session_id": session_id,
                "file_name": file_name,
                "total_layers": total_layers,
            })
            return

        if topic_parts[2:] == ["session", "end"]:
            data = json.loads(payload)
            session_id = data.get("session_id") or _active_sessions.get(device_id)
            status = data.get("status") or "ended"

            if session_id:
                try:
                    close_session(session_id, status)
                except Exception as exc:
                    print(f"[DB] session/end failed: {exc}")
            else:
                print(f"[SESSION] session/end ignored for device_id={device_id}: no session_id")
            _end_active_session(device_id, session_id)

            _broadcast({
                "type": "session_end",
                "device_id": device_id,
                "session_id": session_id,
                "status": status,
            })
            return

        if topic_parts[2:] == ["runtime"]:
            data = _clean_file_fields(json.loads(payload))
            session_id = data.get("session_id") or _active_sessions.get(device_id)

            for key, value in data.items():
                state.update_parameter(device_id, key, value)
            state.update_parameter(device_id, "_session_id", session_id)
            # Runtime is the non-RMC live source.  Only fields actually sent by
            # UFAMeasy are promoted; absent status/progress never get invented.
            if "execution_state" in data or "progress_pct" in data:
                state.update_machine_status(
                    device_id,
                    status=data.get("execution_state"),
                    progress=data.get("progress_pct"),
                    source="runtime",
                    preserve_fresh_source_for_s=MQTT_STATUS_FRESHNESS_S,
                )

            # Runtime messages contain only fast-changing values.  Persist the
            # merged state so replay retains the machine/config values too.
            if session_id and _should_persist_runtime(session_id):
                runtime_record = state.get_parameters(device_id)
                runtime_record["session_id"] = session_id
                try:
                    insert_runtime_log(session_id, runtime_record)
                except Exception as exc:
                    print(f"[DB] runtime failed: {exc}")

            _broadcast({
                "type": "runtime_update",
                "device_id": device_id,
                "session_id": session_id,
                "data": data,
            })
            return

        if topic_parts[2:] == ["machine", "config"]:
            # UFAMeasy publishes Process Parameters separately from its
            # high-rate runtime topic.  Treat them as live state and broadcast
            # them through the same dashboard update channel.
            data = _clean_file_fields(json.loads(payload))
            session_id = data.get("session_id") or _active_sessions.get(device_id)
            for key, value in data.items():
                state.update_parameter(device_id, key, value)
            state.update_parameter(device_id, "_session_id", session_id)

            runtime_record = state.get_parameters(device_id)
            runtime_record["session_id"] = session_id
            if session_id:
                try:
                    insert_runtime_log(session_id, runtime_record)
                except Exception as exc:
                    print(f"[DB] machine/config failed: {exc}")

            _broadcast({
                "type": "runtime_update",
                "device_id": device_id,
                "session_id": session_id,
                "data": data,
            })
            return

        if topic_parts[2:] == ["runtime", "position"]:
            data = json.loads(payload)
            # Make the latest axes available to API clients as well as live
            # WebSocket viewers. Position uses its own high-rate MQTT topic.
            for axis_key in ("xma", "xmr", "xwa", "xwr"):
                if axis_key in data:
                    state.update_parameter(device_id, axis_key, data[axis_key])
            _broadcast({
                "type": "position_update",
                "device_id": device_id,
                "data": data,
            })
            return

        if len(topic_parts) == 4 and topic_parts[2] == "parameters":
            param_name = topic_parts[3]

            try:
                value = int(payload)
            except ValueError:
                value = payload

            state.update_parameter(device_id, param_name, value)
            return

        if len(topic_parts) == 5 and topic_parts[2:4] == ["params", "snapshot"]:
            snapshot = json.loads(payload)
            slice_idx = topic_parts[4]

            state.update_snapshot(device_id, slice_idx, snapshot)
            state.add_event("snapshot_received", {"slice_idx": slice_idx, "param_count": len(snapshot)})

            _broadcast({
                "type": "snapshot",
                "device_id": device_id,
                "slice_idx": slice_idx,
                "data": snapshot,
            })
            return

        if len(topic_parts) == 4 and topic_parts[2] == "slice":
            data = json.loads(payload)
            slice_idx = topic_parts[3]
            session_id = _active_sessions.get(device_id)

            if session_id is None:
                auto_session_id = f"auto-{device_id}"
                try:
                    register_device(device_id, device_id)
                    create_session(auto_session_id, device_id, "unknown", 0)
                except Exception as exc:
                    print(f"[DB] auto-session create failed: {exc}")
                _set_active_session(device_id, auto_session_id)
                session_id = auto_session_id
                _broadcast({
                    "type": "session_start",
                    "device_id": device_id,
                    "session_id": session_id,
                    "file_name": "unknown",
                    "total_layers": 0,
                })
                print(f"[SESSION] Auto-created session for device_id={device_id}")

            try:
                insert_slice_data(session_id, slice_idx, data)
                state.update_snapshot(device_id, slice_idx, data)
            except Exception as exc:
                print(f"[DB] slice failed: {exc}")

            _broadcast({
                "type": "slice_update",
                "device_id": device_id,
                "session_id": session_id,
                "slice_idx": slice_idx,
                "data": data,
            })
            return

    # Legacy snapshot message without a device id.
    if msg.topic.startswith("ufameasy/params/snapshot/"):
        print(f"[MQTT] Ignoring unscoped snapshot topic: {msg.topic}")



    # Legacy single parameter message without a device id.
    elif msg.topic.startswith("ufameasy/parameters/"):
        print(f"[MQTT] Ignoring unscoped parameter topic: {msg.topic}")


client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)

client.on_connect = on_connect
client.on_disconnect = on_disconnect
client.on_message = on_message

def start_mqtt():
    """
    Connect to the local MQTT broker and start the Paho network loop.
    """
    global mqtt_event_loop

    # Restore active sessions from DB so state survives server restarts
    try:
        for row in get_running_sessions():
            did = row.get("device_id")
            sid = row.get("session_id")
            if did and sid and did not in _active_sessions:
                _set_active_session(did, sid)
                print(f"[SESSION] Restored session {sid} for device {did}")
    except Exception as exc:
        print(f"[SESSION] Could not restore sessions from DB: {exc}")

    print("Starting MQTT...")
    mqtt_event_loop = asyncio.get_event_loop()
    host = os.getenv("MQTT_HOST", "localhost").strip() or "localhost"
    try:
        port = int(os.getenv("MQTT_PORT", "1883"))
    except ValueError:
        logger.warning("Invalid MQTT_PORT %r; falling back to 1883", os.getenv("MQTT_PORT"))
        port = 1883
    username = os.getenv("MQTT_USERNAME", "").strip()
    if username:
        client.username_pw_set(username, os.getenv("MQTT_PASSWORD", ""))
    try:
        client.connect(host, port, 60)
    except Exception as exc:
        logger.warning(
            "MQTT broker %s:%s unavailable at startup (%s); retrying in background",
            host,
            port,
            exc,
        )
        client.connect_async(host, port, 60)
    client.loop_start()


def publish_rmc_command(device_id: str, command: dict) -> bool:
    """Publish exactly one non-retained, device-scoped RMC command."""
    try:
        topic = f"ufameasy/{device_id}/rmc/cmd"
        info = client.publish(topic, json.dumps(command), qos=1, retain=False)
        return info.rc == mqtt.MQTT_ERR_SUCCESS
    except Exception as exc:
        print(f"[MQTT] publish_rmc_command failed for {device_id}: {exc}")
        return False



