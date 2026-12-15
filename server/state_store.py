"""
In-memory state container for machine parameters and recent events.

Provides the shared process-local store used by MQTT callbacks to publish
machine updates and by FastAPI endpoints to serve the latest known state.
The module intentionally avoids external dependencies so it can be imported
by both runtime code and small diagnostic scripts.
"""
from datetime import datetime, timezone
from threading import Lock

from server.rmc_contract import JOB_STATES, default_state

class StateStore:
    """
    Process-local storage for machine parameters and event history.

    Stores the most recent value for each device parameter and a bounded list
    of recent events.
    """
    def __init__(self):
        """
        Initialize empty parameter and event collections.

        Side Effects:
            Creates mutable dictionaries/lists owned by this store instance.
        """
        self.parameters = {}
        self.slice_snapshots = {}
        self.rmc_states = {}
        self.rmc_files = {}
        self.machine_statuses = {}
        self.events = []
        self.lock = Lock()

    def get_rmc_state(self, device_id):
        with self.lock:
            return dict(self.rmc_states.get(device_id, default_state(device_id)))

    def update_machine_status(
        self, device_id, *, status=None, progress=None, source="mqtt", observed_at=None,
        preserve_fresh_source_for_s=0,
    ):
        """Atomically store the latest MQTT-derived customer-facing state."""
        timestamp = observed_at or datetime.now(timezone.utc)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        with self.lock:
            current = self.machine_statuses.setdefault(device_id, {})
            if preserve_fresh_source_for_s and current.get("source") == "rmc":
                current_at = self._parse_status_timestamp(current.get("ts"))
                if current_at and (timestamp - current_at).total_seconds() <= preserve_fresh_source_for_s:
                    return dict(current)
            if status is not None:
                current["status"] = str(status).strip().lower() or "unknown"
            if progress is not None:
                current["progress"] = progress
            current["ts"] = timestamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            current["source"] = source
            return dict(current)

    @staticmethod
    def _parse_status_timestamp(value):
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
        except (TypeError, ValueError):
            return None

    def get_machine_status(self, device_id):
        """Return a copy so API readers never observe a partial MQTT update."""
        with self.lock:
            return dict(self.machine_statuses.get(device_id, {}))

    def update_rmc_state(self, device_id, update_dict):
        """Merge a schema-complete, machine-authoritative RMC state."""
        with self.lock:
            current = self.rmc_states.setdefault(device_id, default_state(device_id))
            incoming_device_id = update_dict.get("device_id", device_id)
            if incoming_device_id != device_id:
                raise ValueError("RMC state device_id does not match its topic")
            job_state = update_dict.get("job_state")
            if job_state is not None and job_state not in JOB_STATES:
                raise ValueError(f"unsupported RMC job_state: {job_state}")
            # MQTT delivery can be delayed or replay a retained state.  Never
            # replace a newer machine snapshot with an older sequence.
            try:
                incoming_seq = int(update_dict.get("seq", 0))
                current_seq = int(current.get("seq", 0))
            except (TypeError, ValueError) as exc:
                raise ValueError("RMC state seq must be an integer") from exc
            restarted = incoming_seq <= 1 or self._is_newer(update_dict, current)
            if incoming_seq < current_seq and not restarted:
                return dict(current)
            current.update(update_dict)
            current["device_id"] = device_id
            # Freshness is judged on the server clock; the machine clock may skew.
            current["received_at"] = datetime.now(timezone.utc).isoformat()
            return dict(current)

    @staticmethod
    def _is_newer(incoming, current):
        """A lower seq with a newer timestamp means the machine app restarted."""
        try:
            new = datetime.fromisoformat(str(incoming.get("recorded_at")).replace("Z", "+00:00"))
            old = datetime.fromisoformat(str(current.get("recorded_at")).replace("Z", "+00:00"))
            return (new - old).total_seconds() > 1.0
        except (TypeError, ValueError):
            return False

    def get_rmc_files(self, device_id):
        with self.lock:
            return list(self.rmc_files.get(device_id, []))

    def update_rmc_files(self, device_id, files):
        """Store the retained, machine-authoritative allowed file list."""
        if not isinstance(files, list):
            raise ValueError("RMC files payload must contain a list")
        with self.lock:
            self.rmc_files[device_id] = list(files)
            return list(self.rmc_files[device_id])

    def update_parameter(self, device_id, key, value):
        """
        Store the latest value for a machine parameter.

        Args:
            device_id: Device identifier that owns the parameter.
            key: Parameter identifier received from MQTT or test code.
            value: Latest value for the parameter.

        Returns:
            None.

        Side Effects:
            Mutates the in-memory parameter dictionary.
        """
        with self.lock:
            self.parameters.setdefault(device_id, {})[key] = value

    def get_parameters(self, device_id):
        with self.lock:
            return dict(self.parameters.get(device_id, {}))

    def get_parameter(self, device_id, key):
        with self.lock:
            return self.parameters.get(device_id, {}).get(key)
    
    def update_snapshot(self, device_id, slice_idx, snapshot):
        with self.lock:
            self.slice_snapshots.setdefault(device_id, {})[str(slice_idx)] = snapshot
        
    def get_all_snapshots(self, device_id):
        with self.lock:
            return dict(self.slice_snapshots.get(device_id, {}))

    def clear_snapshots(self, device_id=None):
        """Clear slice snapshots for one device, or for every device when None."""
        with self.lock:
            if device_id is None:
                self.slice_snapshots.clear()
            else:
                self.slice_snapshots.pop(device_id, None)
    
    def add_event(self, event_type: str, details: dict):
        self.events.append({
            "type": event_type,
            "timestamp": datetime.now().strftime("%d-%m-%Y %H:%M:%S"),
            "details": details
        })
        if len(self.events) > 50:
            self.events.pop(0)


state = StateStore()
