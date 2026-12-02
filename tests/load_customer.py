"""Concurrent load test for the customer dashboard API against a copied DB.

Usage:
    .venv/Scripts/python.exe tests/load_customer.py
    .venv/Scripts/python.exe tests/load_customer.py --base-url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import random
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ENDPOINTS = (
    "/api/customer/overview",
    "/api/customer/report?period=week",
    "/api/customer/history",
    "/api/customer/logs",
)


@dataclass
class EndpointStats:
    latencies_ms: list[float] = field(default_factory=list)
    errors: int = 0
    error_codes: dict[str, int] = field(default_factory=dict)


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    frac = rank - low
    return sorted_values[low] * (1.0 - frac) + sorted_values[high] * frac


def _copy_sqlite_db(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        src_conn = sqlite3.connect(f"{src.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
        try:
            dst_conn = sqlite3.connect(str(dst))
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
        finally:
            src_conn.close()
    except (sqlite3.Error, OSError):
        shutil.copy2(src, dst)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{src}{suffix}")
            if sidecar.is_file():
                shutil.copy2(sidecar, Path(f"{dst}{suffix}"))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_ready(base_url: str, timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=2.0) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError(f"Server at {base_url} did not become ready within {timeout_s}s")


def _start_local_server(telemetry_src: Path, params_src: Path):
    from dotenv import load_dotenv
    import uvicorn

    load_dotenv(ROOT / ".env", override=False)
    os.environ["CUSTOMER_MODE"] = "1"
    os.environ.setdefault("UFAM_JWT_SECRET", "load-test-secret-key-at-least-32-bytes")
    os.environ.setdefault("UFAM_USER", "load_customer")
    os.environ.setdefault("UFAM_PASS", "load_customer_pass_123")
    os.environ.setdefault("UFAM_CUSTOMER_DEVICE_ID", "customer-load-device")
    os.environ["MQTT_HOST"] = "127.0.0.1"
    os.environ["MQTT_PORT"] = "59999"

    tmp_dir = tempfile.TemporaryDirectory(prefix="ufam_load_", ignore_cleanup_errors=True)
    tmp_path = Path(tmp_dir.name)
    telemetry_copy = tmp_path / "telemetry.u5d"
    params_copy = tmp_path / "params.db"
    if telemetry_src.is_file():
        _copy_sqlite_db(telemetry_src, telemetry_copy)
    else:
        raise FileNotFoundError(f"Telemetry DB not found: {telemetry_src}")
    if params_src.is_file():
        _copy_sqlite_db(params_src, params_copy)
    else:
        raise FileNotFoundError(f"Params DB not found: {params_src}")

    from server import customer_config, db, main

    customer_config.TELEMETRY_DB_PATH = telemetry_copy
    if not customer_config.CUSTOMER_DEVICE_ID:
        customer_config.CUSTOMER_DEVICE_ID = os.getenv("UFAM_CUSTOMER_DEVICE_ID", "").strip() or "customer-load-device"
    db.DB_PATH = params_copy
    db.DATA_DIR = tmp_path / "data"
    db.RMC_FILES_DIR = db.DATA_DIR / "rmc_files"
    main.CUSTOMER_MODE = True

    port = _free_port()
    config = uvicorn.Config(main.app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    _wait_ready(base_url)

    def stop() -> None:
        import gc

        server.should_exit = True
        thread.join(timeout=10.0)
        try:
            from server import mqtt_client

            mqtt_client.client.loop_stop()
        except Exception:
            pass
        gc.collect()
        tmp_dir.cleanup()

    return base_url, stop


def _login(opener: urllib.request.OpenerDirector, base_url: str, username: str, password: str) -> None:
    body = json.dumps({"username": username, "password": password}).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/login",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with opener.open(req, timeout=10.0) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Login failed with status {resp.status}")


def _run_client(
    client_idx: int,
    base_url: str,
    username: str,
    password: str,
    duration_s: float,
    min_gap_s: float,
    max_gap_s: float,
) -> dict[str, EndpointStats]:
    rng = random.Random(1000 + client_idx)
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    _login(opener, base_url, username, password)

    stats = {ep: EndpointStats() for ep in ENDPOINTS}
    order = list(ENDPOINTS)
    deadline = time.monotonic() + duration_s

    while time.monotonic() < deadline:
        rng.shuffle(order)
        for ep in order:
            if time.monotonic() >= deadline:
                break
            t0 = time.perf_counter()
            code_key = None
            try:
                req = urllib.request.Request(f"{base_url}{ep}", method="GET")
                with opener.open(req, timeout=10.0) as resp:
                    resp.read()
                    if resp.status != 200:
                        code_key = f"HTTP_{resp.status}"
            except urllib.error.HTTPError as exc:
                exc.read()
                code_key = f"HTTP_{exc.code}"
            except Exception as exc:
                code_key = type(exc).__name__
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            entry = stats[ep]
            entry.latencies_ms.append(elapsed_ms)
            if code_key is not None:
                entry.errors += 1
                entry.error_codes[code_key] = entry.error_codes.get(code_key, 0) + 1

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(remaining, rng.uniform(min_gap_s, max_gap_s)))
    return stats


def main() -> int:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env", override=False)
    from server import customer_config, db

    parser = argparse.ArgumentParser(description="Load test customer API endpoints.")
    parser.add_argument("--base-url", default=None, help="Existing server URL (optional)")
    parser.add_argument("--clients", type=int, default=5)
    parser.add_argument("--duration", type=float, default=60.0)
    parser.add_argument("--min-gap", type=float, default=0.0)
    parser.add_argument("--max-gap", type=float, default=2.0)
    parser.add_argument("--telemetry-db", type=Path, default=customer_config.TELEMETRY_DB_PATH)
    parser.add_argument("--params-db", type=Path, default=db.DB_PATH)
    args = parser.parse_args()

    stop_server = None
    base_url = args.base_url
    if not base_url:
        base_url, stop_server = _start_local_server(args.telemetry_db, args.params_db)

    username = os.getenv("UFAM_USER", "")
    password = os.getenv("UFAM_PASS", "")
    if not username or not password:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env", override=False)
        username = os.getenv("UFAM_USER", "")
        password = os.getenv("UFAM_PASS", "")

    try:
        print(
            f"Running {args.clients} parallel clients for {args.duration:.0f}s "
            f"(gap {args.min_gap}-{args.max_gap}s) against {base_url}"
        )
        with ThreadPoolExecutor(max_workers=args.clients) as pool:
            futures = [
                pool.submit(
                    _run_client,
                    idx,
                    base_url,
                    username,
                    password,
                    args.duration,
                    args.min_gap,
                    args.max_gap,
                )
                for idx in range(args.clients)
            ]
            per_client = [fut.result() for fut in futures]
    finally:
        if stop_server is not None:
            stop_server()

    merged = {ep: EndpointStats() for ep in ENDPOINTS}
    for client_stats in per_client:
        for ep, st in client_stats.items():
            m = merged[ep]
            m.latencies_ms.extend(st.latencies_ms)
            m.errors += st.errors
            for k, v in st.error_codes.items():
                m.error_codes[k] = m.error_codes.get(k, 0) + v

    print(f"\n{'Endpoint':<34} {'Count':>6} {'p50(ms)':>9} {'p95(ms)':>9} {'max(ms)':>9} {'Errors':>7}")
    print("-" * 78)
    total_errors = 0
    slow_p95 = False
    for ep in ENDPOINTS:
        m = merged[ep]
        vals = sorted(m.latencies_ms)
        p50 = _percentile(vals, 50)
        p95 = _percentile(vals, 95)
        mx = vals[-1] if vals else 0.0
        total_errors += m.errors
        if p95 >= 1000.0:
            slow_p95 = True
        err_detail = f" {m.error_codes}" if m.error_codes else ""
        print(f"{ep:<34} {len(vals):>6} {p50:>9.1f} {p95:>9.1f} {mx:>9.1f} {m.errors:>7}{err_detail}")

    return 1 if (total_errors > 0 or slow_p95) else 0


if __name__ == "__main__":
    raise SystemExit(main())
