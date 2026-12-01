"""All ADB interactions (pull, push, shell, content call, stat, sha256, touch)."""
from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .config import SlimmerConfig
from .log import get_logger

CREATE_NO_WINDOW = 0x08000000
PROVIDER_URI = "content://com.quickpush.app.slimmer"
ADB_LOCK = threading.RLock()


def find_adb() -> str:
    found = shutil.which("adb")
    if found:
        return found
    for base in (
        Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk",
        Path(os.environ.get("ANDROID_HOME", "x")),
        Path(os.environ.get("ANDROID_SDK_ROOT", "x")),
    ):
        p = base / "platform-tools" / "adb.exe"
        if p.exists():
            return str(p)
    return "adb"


ADB_PATH = find_adb()


class AdbError(RuntimeError):
    """Raised when an adb command or content provider call fails."""


def shell_quote(s: str) -> str:
    """Single-quote a string for the Android device shell (toybox sh)."""
    return "'" + s.replace("'", "'\\''") + "'"


def run_adb_raw(
    args: list[str],
    timeout: float = 60.0,
    check: bool = True,
    log_cmd: bool = True,
) -> subprocess.CompletedProcess[str]:
    logger = get_logger()
    cmd = [ADB_PATH, *args]
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired as exc:
        dt = time.perf_counter() - t0
        logger.error("ADB TIMEOUT (%.2fs): %s", dt, " ".join(cmd))
        raise AdbError(f"adb timed out after {timeout}s: {' '.join(args)}") from exc

    dt = time.perf_counter() - t0
    if log_cmd:
        logger.debug("ADB [rc=%d, %.2fs]: %s", proc.returncode, dt, " ".join(cmd))
    if check and proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        logger.error("ADB FAILED [rc=%d, %.2fs]: %s | %s", proc.returncode, dt, " ".join(cmd), err)
        raise AdbError(f"adb failed (rc={proc.returncode}): {err}")
    return proc


def list_devices(log_cmd: bool = False) -> list[dict[str, str]]:
    proc = run_adb_raw(["devices", "-l"], timeout=45.0, check=False, log_cmd=log_cmd)
    if proc.returncode != 0:
        return []
    devices: list[dict[str, str]] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        meta: dict[str, str] = {"serial": serial, "state": state}
        for kv in parts[2:]:
            if ":" in kv:
                k, v = kv.split(":", 1)
                meta[k] = v
        devices.append(meta)
    return devices


def resolve_serial(cfg: SlimmerConfig, log_cmd: bool = False) -> str | None:
    """Return active device serial if connected, auto-binding SM-S916* on first run."""
    devices = list_devices(log_cmd=log_cmd)
    if cfg.device_serial:
        for d in devices:
            if d["serial"] == cfg.device_serial and d["state"] == "device":
                return cfg.device_serial
        return None

    # USB only: never bind to wireless adb (`ip:port` or `adb-…._adb-tls-connect._tcp`), so the
    # Slimmer's multi-GB pulls and swaps can't end up running over Wi-Fi/Tailscale.
    s23_matches = [
        d
        for d in devices
        if d["state"] == "device"
        and ":" not in d["serial"]
        and "._adb" not in d["serial"]
        and re.match(r"^SM[-_]S916", d.get("model", ""), re.IGNORECASE)
    ]
    if len(s23_matches) == 1:
        serial = s23_matches[0]["serial"]
        cfg.device_serial = serial
        cfg.save()
        get_logger().info("Bound device_serial to Galaxy S23+: %s (model=%s)", serial, s23_matches[0].get("model"))
        return serial
    return None


def run_adb(
    serial: str,
    args: list[str],
    timeout: float = 120.0,
    check: bool = True,
    log_cmd: bool = True,
) -> subprocess.CompletedProcess[str]:
    if not serial:
        raise AdbError("Device serial is required for all adb calls")
    return run_adb_raw(["-s", serial, *args], timeout=timeout, check=check, log_cmd=log_cmd)


def adb_shell(
    serial: str,
    shell_cmd: str,
    timeout: float = 60.0,
    check: bool = True,
    log_cmd: bool = True,
) -> str:
    proc = run_adb(serial, ["shell", shell_cmd], timeout=timeout, check=check, log_cmd=log_cmd)
    return proc.stdout


def content_call(
    serial: str,
    method: str,
    extras: list[tuple[str, str, Any]] | None = None,
    timeout: float = 180.0,
    log_cmd: bool = True,
) -> dict[str, Any]:
    """Call com.quickpush.app.slimmer ContentProvider and parse its single-line `json` key.

    `extras` is a list of `(key, type_code, value)` where `type_code` is `'s'`, `'l'`, `'i'`, `'b'`.
    """
    cmd_parts = [
        "content",
        "call",
        "--uri",
        PROVIDER_URI,
        "--method",
        shell_quote(method),
    ]
    if extras:
        for k, tcode, val in extras:
            spec = f"{k}:{tcode}:{val}"
            cmd_parts.append("--extra")
            cmd_parts.append(shell_quote(spec))

    shell_cmd = " ".join(cmd_parts)
    marker = "json={"
    out = ""
    idx = -1
    use_lock = method in ("swap", "index", "rescan", "deleteTmp")
    for attempt in range(3):
        if use_lock:
            with ADB_LOCK:
                out = adb_shell(serial, shell_cmd, timeout=timeout, check=True, log_cmd=log_cmd)
        else:
            out = adb_shell(serial, shell_cmd, timeout=timeout, check=True, log_cmd=log_cmd)
        idx = out.find(marker)
        if idx >= 0:
            break
        if attempt < 2:
            time.sleep(1.0)
    if idx < 0:
        raise AdbError(f"Provider call '{method}' did not return json payload: {out.strip()}")

    json_start = idx + len("json=")
    decoder = json.JSONDecoder()
    try:
        parsed, _ = decoder.raw_decode(out, json_start)
    except json.JSONDecodeError as exc:
        raise AdbError(f"Failed to parse provider JSON for '{method}': {out.strip()}") from exc

    if not isinstance(parsed, dict):
        raise AdbError(f"Unexpected provider JSON type for '{method}': {type(parsed)}")
    return parsed


def adb_pull(
    serial: str,
    remote_path: str,
    local_path: Path,
    preserve_times: bool = True,
    timeout: float = 1800.0,
) -> float:
    local_path.parent.mkdir(parents=True, exist_ok=True)
    args = ["pull"]
    if preserve_times:
        args.append("-a")
    args.extend([remote_path, str(local_path)])
    with ADB_LOCK:
        t0 = time.perf_counter()
        run_adb(serial, args, timeout=timeout, check=True)
        return time.perf_counter() - t0


def adb_push(
    serial: str,
    local_path: Path,
    remote_path: str,
    timeout: float = 1800.0,
) -> float:
    args = ["push", str(local_path), remote_path]
    with ADB_LOCK:
        t0 = time.perf_counter()
        run_adb(serial, args, timeout=timeout, check=True)
        return time.perf_counter() - t0


def remote_stat(serial: str, remote_path: str) -> tuple[int, str, int]:
    """Return `(size_bytes, raw_mtime_str, mtime_epoch_sec)` for `remote_path`."""
    qpath = shell_quote(remote_path)
    out = adb_shell(serial, f"stat -c '%s|%y|%Y' {qpath}", timeout=30.0, check=True).strip()
    parts = out.split("|")
    if len(parts) != 3:
        raise AdbError(f"Unexpected stat output for {remote_path}: {out!r}")
    return int(parts[0].strip()), parts[1].strip(), int(parts[2].strip())


def remote_sha256(serial: str, remote_path: str, timeout: float = 300.0) -> str:
    qpath = shell_quote(remote_path)
    with ADB_LOCK:
        out = adb_shell(serial, f"sha256sum -b {qpath}", timeout=timeout, check=True).strip()
    if not out:
        raise AdbError(f"Empty sha256sum output for {remote_path}")
    digest = out.split()[0].strip().lower()
    if len(digest) != 64 or not all(c in "0123456789abcdef" for c in digest):
        raise AdbError(f"Invalid sha256 digest for {remote_path}: {out!r}")
    return digest


def format_mtime_for_toybox_touch(raw_mtime: str) -> str:
    """Convert `stat -c %y` output (`YYYY-MM-DD HH:MM:SS.nnnnnnnnn +ZZZZ`) to UTC `YYYY-MM-DDTHH:MM:SS.nnnnnnnnnZ`.

    Tested on Galaxy S23+ (Toybox 0.8.13-android): passing UTC with trailing `Z` avoids local DST
    mismatch when touching files recorded in a different season.
    """
    m = re.match(
        r"^(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})(?:\.(\d+))?\s*([+-]\d{4})?$",
        raw_mtime.strip(),
    )
    if not m:
        raise ValueError(f"Cannot parse stat -c %y timestamp: {raw_mtime!r}")
    date_part, time_part, frac_part, tz_part = m.groups()
    frac_ns = (frac_part or "0")[:9].ljust(9, "0")

    if tz_part:
        dt_local = datetime.datetime.strptime(
            f"{date_part} {time_part} {tz_part}", "%Y-%m-%d %H:%M:%S %z"
        )
        dt_utc = dt_local.astimezone(datetime.timezone.utc)
        return f"{dt_utc.strftime('%Y-%m-%dT%H:%M:%S')}.{frac_ns}Z"
    return f"{date_part}T{time_part}.{frac_ns}"


def remote_touch_mtime(serial: str, remote_path: str, raw_mtime: str) -> str:
    """Restore file mtime using `touch -m -d` and return the resulting `stat -c %y` string."""
    touch_ts = format_mtime_for_toybox_touch(raw_mtime)
    qts = shell_quote(touch_ts)
    qpath = shell_quote(remote_path)
    adb_shell(serial, f"touch -m -d {qts} {qpath}", timeout=30.0, check=True)
    _, new_mtime, _ = remote_stat(serial, remote_path)
    return new_mtime
