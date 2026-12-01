"""Phone video index fetch, Stage-1 eligibility filter, and oldest-first ordering."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .adbio import AdbError, adb_pull, content_call
from .config import SlimmerConfig
from .journal import TERMINAL_STATES, Journal
from .log import get_logger

CAMERA_PREFIX = "/storage/emulated/0/DCIM/Camera/"
QUICK_SHARE_PREFIX = "/storage/emulated/0/Download/Quick Share/"
ALLOWED_PREFIXES = (CAMERA_PREFIX, QUICK_SHARE_PREFIX)


def check_stage1_eligibility(entry: dict[str, Any], cfg: SlimmerConfig) -> tuple[bool, str]:
    """Return `(is_eligible, reason)` for an entry from `index.json` (§7 Stage-1 rules)."""
    if entry.get("probeError"):
        return False, f"probe_error:{entry.get('probeError')}"

    path = str(entry.get("path") or "")
    matched_prefix: str | None = None
    for prefix in ALLOWED_PREFIXES:
        if path.startswith(prefix):
            matched_prefix = prefix
            break
    if matched_prefix is None:
        return False, "outside_allowed_folders"
    rel_after_prefix = path[len(matched_prefix) :]
    if not rel_after_prefix or "/" in rel_after_prefix or "\\" in rel_after_prefix:
        return False, "in_subfolder"

    name = str(entry.get("name") or "")
    if not name.lower().endswith(".mp4"):
        return False, "not_mp4_filename"

    mime = str(entry.get("mime") or "").lower()
    video_mime = str(entry.get("videoMime") or "").lower()
    if mime != "video/mp4":
        return False, f"mime:{mime}"
    if video_mime not in ("video/hevc", "video/avc"):
        return False, f"video_mime:{video_mime}"

    width = int(entry.get("width") or 0)
    height = int(entry.get("height") or 0)
    if width < 320 or height < 320:
        return False, f"resolution_too_small:{width}x{height}"

    cap_fps_raw = entry.get("captureFps")
    if cap_fps_raw is not None:
        try:
            cap_fps = float(cap_fps_raw)
            if cap_fps > cfg.fps_max:
                return False, f"slow_motion_capture_fps:{cap_fps:.2f}"
        except (TypeError, ValueError):
            pass

    fps_raw = entry.get("fps")
    if fps_raw is not None:
        try:
            fps = float(fps_raw)
        except (TypeError, ValueError):
            return False, "invalid_fps"
        if not (cfg.fps_min <= fps <= cfg.fps_max):
            return False, f"fps_out_of_range:{fps:.2f}"

    try:
        bitrate_mbps = float(entry.get("bitrateMbps") or 0.0)
    except (TypeError, ValueError):
        bitrate_mbps = 0.0
    if bitrate_mbps < cfg.min_bitrate_mbps:
        return False, f"bitrate_below_min:{bitrate_mbps:.2f}"

    duration_ms = int(entry.get("durationMs") or 0)
    if duration_ms < 1000:
        return False, f"duration_too_short:{duration_ms}"

    return True, "ok"


def fetch_phone_index(serial: str, index_dest: Path) -> tuple[list[dict[str, Any]], bool]:
    """Trigger `index` on the phone, pull `index.json` to `index_dest`, and return `(entries, enabled)`."""
    res = content_call(serial, "index", timeout=300.0)
    if not res.get("ok"):
        raise AdbError(f"Phone index failed: {res.get('error', 'unknown')}")
    enabled = bool(res.get("enabled", True))
    remote_path = str(res.get("path") or "/storage/emulated/0/.quickpush_slimmer/index.json")
    adb_pull(serial, remote_path, index_dest, preserve_times=False, timeout=120.0)
    raw_text = index_dest.read_text(encoding="utf-8")
    entries = json.loads(raw_text)
    if not isinstance(entries, list):
        raise AdbError("Phone index.json is not a JSON array")
    return entries, enabled


def filter_and_sort_eligible(
    entries: list[dict[str, Any]], cfg: SlimmerConfig
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Filter index entries by Stage-1 rules and sort oldest-first (`dateTaken ASC, name ASC`)."""
    eligible: list[dict[str, Any]] = []
    reject_counts: dict[str, int] = {}
    for entry in entries:
        ok, reason = check_stage1_eligibility(entry, cfg)
        if ok:
            eligible.append(entry)
        else:
            bucket = reason.split(":", 1)[0]
            reject_counts[bucket] = reject_counts.get(bucket, 0) + 1

    eligible.sort(key=lambda e: (int(e.get("dateTaken") or 0), str(e.get("name") or "")))
    return eligible, reject_counts


def run_discovery(
    serial: str,
    cfg: SlimmerConfig,
    journal: Journal,
) -> dict[str, Any]:
    """Fetch index from phone, upsert non-terminal eligible jobs into journal as PENDING."""
    logger = get_logger()
    entries, enabled = fetch_phone_index(serial, cfg.index_path)
    eligible, reject_counts = filter_and_sort_eligible(entries, cfg)

    upserted = 0
    already_terminal = 0
    for e in eligible:
        media_id = int(e["id"])
        phone_path = str(e["path"])
        name = str(e["name"])
        src_size = int(e["size"])
        date_taken = int(e["dateTaken"])

        existing = journal.find_by_identity(phone_path, src_size, date_taken)
        if existing is not None and existing["state"] in TERMINAL_STATES:
            already_terminal += 1
            continue

        journal.upsert_pending(
            media_id=media_id,
            phone_path=phone_path,
            name=name,
            src_size=src_size,
            date_taken=date_taken,
        )
        upserted += 1

    stats = journal.summary_stats()
    logger.info(
        "Discovery complete: total_in_camera=%d eligible=%d active_or_new=%d terminal=%d queue=%d (%.2f GB) enabled=%s",
        len(entries),
        len(eligible),
        upserted,
        already_terminal,
        stats["queueCount"],
        stats["queueBytes"] / (1024**3),
        enabled,
    )
    return {
        "enabled": enabled,
        "totalEntries": len(entries),
        "eligibleEntries": len(eligible),
        "upserted": upserted,
        "alreadyTerminal": already_terminal,
        "rejectCounts": reject_counts,
        **stats,
    }
