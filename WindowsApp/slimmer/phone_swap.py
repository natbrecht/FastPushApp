"""Phone replacement sequence (§11): pilot push, in-place MediaStore swap, and restore."""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Callable

from .adbio import (
    AdbError,
    adb_push,
    adb_shell,
    content_call,
    remote_sha256,
    remote_stat,
    remote_touch_mtime,
    shell_quote,
)
from .config import SlimmerConfig
from .journal import Journal
from .log import get_logger
from .verify import compute_sha256

PILOT_REMOTE_DIR = "/storage/emulated/0/DCIM/SlimmerPilot"
INCOMING_REMOTE_DIR = "/storage/emulated/0/.quickpush_slimmer/incoming"


class SessionAbortError(RuntimeError):
    """Raised when the session must stop (e.g. storageManager revoked, phone full, or user paused)."""


def _mtime_matches(m1: str, m2: str) -> bool:
    if not m1 or not m2:
        return True
    if m1.strip() == m2.strip():
        return True
    # Compare up to whole seconds if filesystem truncated nanoseconds
    s1 = m1.strip().split(".")[0]
    s2 = m2.strip().split(".")[0]
    return s1 == s2


def finish_job_on_phone(
    serial: str,
    cfg: SlimmerConfig,
    journal: Journal,
    job: dict[str, Any],
    *,
    start_at_step: int = 1,
    progress_cb: Callable[[int, str], None] | None = None,
) -> str:
    """Execute §11 for a job in `VERIFIED` (or resuming from `PUSHED`/`SWAPPING`/`SWAPPED`).

    Returns the final job state (`PILOT_PUSHED`, `DONE`, `NEEDS_REVIEW`, `FAILED`, or `VERIFIED`).
    """
    logger = get_logger()
    def _prog(pct: int, detail: str) -> None:
        if progress_cb is not None:
            progress_cb(pct, detail)

    job_id = int(job["id"])
    name = str(job["name"])
    media_id = int(job["media_id"])
    phone_path = str(job["phone_path"])
    src_size = int(job["src_size"])
    date_taken = int(job["date_taken"])
    phone_mtime = str(job.get("phone_mtime") or "")
    out_path = Path(str(job["out_path"]))
    out_size = int(job["out_size"])
    out_sha256 = str(job["out_sha256"]).lower()
    tmp_remote = f"{INCOMING_REMOTE_DIR}/{job_id}.mp4"

    # Step 1: Ping provider & check permissions + user pause toggle
    _prog(5, "checking")
    ping = content_call(serial, "ping")
    if not ping.get("ok"):
        raise SessionAbortError(f"Provider ping failed: {ping.get('error')}")
    if not ping.get("storageManager"):
        raise SessionAbortError("grant All-files access to QuickPush")
    if not ping.get("enabled", True) and start_at_step < 6:
        raise SessionAbortError("paused_by_user_on_phone")

    # Step 2: Check phone free space
    free_bytes = int(ping.get("freeBytes") or 0)
    min_free_bytes = out_size + int(cfg.phone_min_free_gb * (1024**3))
    if free_bytes < min_free_bytes:
        raise SessionAbortError(
            f"phone full (free={free_bytes / (1024**3):.2f} GB, required={min_free_bytes / (1024**3):.2f} GB)"
        )

    # Pilot mode without swap: push to /sdcard/DCIM/SlimmerPilot/<name>
    if not cfg.swap_enabled:
        adb_shell(serial, f"mkdir -p {shell_quote(PILOT_REMOTE_DIR)}", timeout=20.0)
        pilot_remote_path = f"{PILOT_REMOTE_DIR}/{name}"
        _prog(15, "USB push")
        adb_push(serial, out_path, pilot_remote_path, timeout=1800.0)
        _prog(80, "rescan")
        if phone_mtime:
            try:
                remote_touch_mtime(serial, pilot_remote_path, phone_mtime)
            except Exception as exc:
                logger.warning("Could not set mtime on pilot copy %s: %s", pilot_remote_path, exc)
        content_call(serial, "rescan", [("path", "s", pilot_remote_path)], timeout=60.0)
        _prog(98, "done")
        journal.transition(job_id, "PILOT_PUSHED")
        return "PILOT_PUSHED"

    # Step 3: Re-check original is unchanged (only before SWAPPING begins)
    if start_at_step <= 5:
        try:
            cur_size, cur_mtime, _ = remote_stat(serial, phone_path)
        except Exception as exc:
            journal.transition(job_id, "FAILED", error=f"original_missing:{exc}")
            return "FAILED"
        if cur_size != src_size or (phone_mtime and not _mtime_matches(cur_mtime, phone_mtime)):
            journal.transition(
                job_id,
                "FAILED",
                error=f"original_changed(size={cur_size} vs {src_size}, mtime={cur_mtime!r} vs {phone_mtime!r})",
            )
            return "FAILED"

    # Step 4 & 5: Push to incoming tmp & verify SHA-256
    if start_at_step <= 5:
        journal.transition(job_id, "PUSHING")
        _prog(10, "USB push")
        try:
            adb_push(serial, out_path, tmp_remote, timeout=1800.0)
            _prog(42, "verify tmp")
            remote_tmp_hash = remote_sha256(serial, tmp_remote)
        except Exception as exc:
            logger.warning("JOB #%d push failed or interrupted: %s", job_id, exc)
            try:
                content_call(serial, "deleteTmp", [("tmp", "s", tmp_remote)], timeout=20.0)
            except Exception:
                pass
            journal.transition(job_id, "VERIFIED", error=f"push_interrupted:{exc}")
            return "VERIFIED"

        if remote_tmp_hash != out_sha256:
            logger.error(
                "JOB #%d pushed tmp sha256 mismatch: remote=%s expected=%s",
                job_id,
                remote_tmp_hash,
                out_sha256,
            )
            try:
                content_call(serial, "deleteTmp", [("tmp", "s", tmp_remote)], timeout=20.0)
            except Exception:
                pass
            cur = journal.get_job(job_id) or job
            new_attempts = int(cur.get("attempts") or 0) + 1
            target_st = "FAILED" if new_attempts >= cfg.max_attempts else "VERIFIED"
            journal.transition(
                job_id,
                target_st,
                increment_attempts=True,
                error="push_sha256_mismatch",
            )
            return target_st

        journal.transition(job_id, "PUSHED")

    # Step 6 & 7: In-place swap via MediaStore + SHA-256 verification on phone_path
    if start_at_step <= 7:
        # Point of no return: the swap truncates the phone original, so the PC archive must be good.
        # (Skipped when resuming a swap already in progress; the phone file may be partial by then.)
        if str(job.get("state") or "") != "SWAPPING":
            _prog(50, "check archive")
            archive_problem = _archive_problem(
                job,
                progress_cb=(lambda p: _prog(p, "check archive")) if progress_cb is not None else None,
            )
            if archive_problem:
                logger.error("JOB #%d not swapping, archive check failed: %s", job_id, archive_problem)
                try:
                    content_call(serial, "deleteTmp", [("tmp", "s", tmp_remote)], timeout=20.0)
                except Exception:
                    pass
                cur = journal.get_job(job_id) or job
                new_attempts = int(cur.get("attempts") or 0) + 1
                # Phone original is untouched: re-pull it so a fresh archive copy gets made.
                target_st = "FAILED" if new_attempts >= cfg.max_attempts else "PENDING"
                journal.transition(job_id, target_st, increment_attempts=True, error=archive_problem)
                return target_st

        journal.transition(job_id, "SWAPPING")
        swap_ok = False
        last_swap_err = ""
        for attempt_idx in range(2):
            _prog(68, "swap")
            res = content_call(
                serial,
                "swap",
                [
                    ("id", "l", media_id),
                    ("tmp", "s", tmp_remote),
                    ("expectedSize", "l", out_size),
                ],
                timeout=300.0,
            )
            if not res.get("ok"):
                last_swap_err = str(res.get("error") or "swap_returned_false")
                logger.error("JOB #%d swap call failed (try %d): %s", job_id, attempt_idx + 1, last_swap_err)
                if attempt_idx == 0:
                    continue
                return "SWAPPING"

            _prog(82, "verify phone")
            phone_hash = remote_sha256(serial, phone_path)
            if phone_hash == out_sha256:
                swap_ok = True
                break
            last_swap_err = f"post_swap_sha256_mismatch:{phone_hash}_vs_{out_sha256}"
            logger.error("JOB #%d %s (try %d)", job_id, last_swap_err, attempt_idx + 1)

        if not swap_ok:
            return fail_after_swap(serial, cfg, journal, job, last_swap_err)

    # Step 8: Restore mtime
    if start_at_step <= 10:
        _prog(90, "rescan")
        if phone_mtime:
            try:
                new_mtime = remote_touch_mtime(serial, phone_path, phone_mtime)
                if not _mtime_matches(new_mtime, phone_mtime):
                    logger.warning(
                        "JOB #%d mtime after touch differs: got %r vs expected %r",
                        job_id,
                        new_mtime,
                        phone_mtime,
                    )
            except Exception as exc:
                logger.warning("JOB #%d touch mtime warning: %s", job_id, exc)

        # Step 9: Rescan
        content_call(serial, "rescan", [("path", "s", phone_path)], timeout=60.0)

        # Step 10: Read back MediaStore row and verify _id, dateTaken, size
        row_res = content_call(serial, "row", [("id", "l", media_id)], timeout=60.0)
        if not row_res.get("ok") or not isinstance(row_res.get("row"), dict):
            journal.transition(job_id, "NEEDS_REVIEW", error=f"row_readback_failed:{row_res.get('error')}")
            return "NEEDS_REVIEW"

        row_data = row_res["row"]
        if int(row_data.get("id") or -1) != media_id:
            journal.transition(job_id, "NEEDS_REVIEW", error="media_id_changed")
            return "NEEDS_REVIEW"
        row_date_taken = int(row_data.get("dateTaken") or 0)
        if date_taken > 0 and abs(row_date_taken - date_taken) > 2000:
            journal.transition(
                job_id,
                "NEEDS_REVIEW",
                error=f"date_taken_changed:{row_date_taken}_vs_{date_taken}",
            )
            return "NEEDS_REVIEW"
        if int(row_data.get("size") or 0) != out_size:
            logger.warning(
                "JOB #%d MediaStore row size (%s) != out_size (%d)",
                job_id,
                row_data.get("size"),
                out_size,
            )

        journal.transition(job_id, "SWAPPED")

    # Step 11: Delete incoming tmp on phone
    _prog(97, "cleanup")
    try:
        content_call(serial, "deleteTmp", [("tmp", "s", tmp_remote)], timeout=30.0)
    except Exception as exc:
        logger.warning("JOB #%d deleteTmp warning: %s", job_id, exc)

    # Step 12: Clean work\<jobid>\ (keep final.mp4 only if pilot_mode)
    work_job_dir = cfg.work_path / str(job_id)
    if work_job_dir.exists():
        if cfg.pilot_mode:
            for child in work_job_dir.iterdir():
                if child.name != "final.mp4":
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink(missing_ok=True)
        else:
            shutil.rmtree(work_job_dir, ignore_errors=True)

    journal.transition(job_id, "DONE", error=None)
    return "DONE"


def _archive_problem(
    job: dict[str, Any],
    *,
    progress_cb: Callable[[int], None] | None = None,
) -> str:
    """Return an error code if the job's PC archive is missing or doesn't match `src_sha256`, else ''."""
    archive_raw = str(job.get("archive_path") or "")
    src_sha256 = str(job.get("src_sha256") or "").lower()
    if not archive_raw or not src_sha256:
        return "archive_unverifiable:no_archive_path_or_hash"
    archive_path = Path(archive_raw)
    if not archive_path.is_file():
        return f"archive_missing:{archive_path}"
    try:
        got = compute_sha256(archive_path, progress_cb=progress_cb, pct_start=50, pct_end=65)
    except OSError as exc:
        return f"archive_unreadable:{exc}"
    if got != src_sha256:
        return f"archive_sha256_mismatch:{got}_vs_{src_sha256}"
    return ""


def fail_after_swap(
    serial: str,
    cfg: SlimmerConfig,
    journal: Journal,
    job: dict[str, Any],
    reason: str,
) -> str:
    """The swap ran but the phone file isn't the verified encode, so it may be truncated or garbage.

    Put the archived original back rather than leave a damaged video in the gallery; the job
    stays `FAILED` (with the outcome in its error) so it still shows up in triage.
    """
    logger = get_logger()
    job_id = int(job["id"])
    phone_path = str(job["phone_path"])
    src_sha256 = str(job.get("src_sha256") or "").lower()
    try:
        phone_hash = remote_sha256(serial, phone_path)
    except Exception:
        phone_hash = ""
    if src_sha256 and phone_hash == src_sha256:
        journal.transition(job_id, "FAILED", error=reason)  # original never got touched
        return "FAILED"
    try:
        restore_job_from_archive(
            serial,
            cfg,
            journal,
            job_id,
            final_state="FAILED",
            final_error=f"swap_failed_restored:{reason}",
        )
        logger.warning("JOB #%d swap failed (%s); original restored from archive", job_id, reason)
    except Exception as exc:
        logger.error("JOB #%d swap failed (%s) and auto-restore failed: %s", job_id, reason, exc)
        journal.transition(job_id, "FAILED", error=f"swap_failed_restore_failed:{exc} | {reason}")
    return "FAILED"


def restore_job_from_archive(
    serial: str,
    cfg: SlimmerConfig,
    journal: Journal,
    job_id: int,
    *,
    final_state: str = "RESTORED",
    final_error: str | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
) -> None:
    """Restore archived original back to the phone in-place via MediaStore swap (§13.3 `restore <jobid>`)."""
    logger = get_logger()
    def _prog(pct: int, detail: str) -> None:
        if progress_cb is not None:
            progress_cb(pct, detail)

    job = journal.get_job(job_id)
    if job is None:
        raise ValueError(f"Job #{job_id} not found in journal")

    archive_path_str = job.get("archive_path")
    if not archive_path_str:
        raise ValueError(f"Job #{job_id} has no archive_path recorded")
    archive_path = Path(str(archive_path_str))
    if not archive_path.exists():
        raise FileNotFoundError(f"Archive file missing: {archive_path}")

    orig_size = archive_path.stat().st_size
    _prog(10, "check archive")
    orig_sha256 = str(job.get("src_sha256") or "") or compute_sha256(
        archive_path,
        progress_cb=(lambda p: _prog(p, "check archive")) if progress_cb is not None else None,
        pct_start=10,
        pct_end=24,
    )
    media_id = int(job["media_id"])
    phone_path = str(job["phone_path"])
    phone_mtime = str(job.get("phone_mtime") or "")
    tmp_remote = f"{INCOMING_REMOTE_DIR}/restore_{job_id}.mp4"

    ping = content_call(serial, "ping")
    if not ping.get("ok") or not ping.get("storageManager"):
        raise AdbError("Provider ping failed or MANAGE_EXTERNAL_STORAGE missing")

    logger.info("RESTORE #%d: pushing %s (%d bytes) to %s", job_id, archive_path, orig_size, tmp_remote)
    _prog(25, "USB push")
    adb_push(serial, archive_path, tmp_remote, timeout=1800.0)
    _prog(55, "verify push")
    tmp_hash = remote_sha256(serial, tmp_remote)
    if tmp_hash != orig_sha256.lower():
        content_call(serial, "deleteTmp", [("tmp", "s", tmp_remote)], timeout=30.0)
        raise AdbError(f"Restore tmp hash mismatch: {tmp_hash} != {orig_sha256}")

    _prog(70, "swap")
    res = content_call(
        serial,
        "swap",
        [
            ("id", "l", media_id),
            ("tmp", "s", tmp_remote),
            ("expectedSize", "l", orig_size),
        ],
        timeout=300.0,
    )
    if not res.get("ok"):
        raise AdbError(f"Restore swap failed: {res.get('error')}")

    _prog(85, "verify phone")
    restored_hash = remote_sha256(serial, phone_path)
    if restored_hash != orig_sha256.lower():
        raise AdbError(f"Post-restore phone hash mismatch: {restored_hash} != {orig_sha256}")

    _prog(93, "rescan")
    if phone_mtime:
        remote_touch_mtime(serial, phone_path, phone_mtime)

    content_call(serial, "rescan", [("path", "s", phone_path)], timeout=60.0)
    content_call(serial, "deleteTmp", [("tmp", "s", tmp_remote)], timeout=30.0)
    journal.transition(job_id, final_state, error=final_error)
    logger.info("RESTORE #%d COMPLETE: %s restored to original (%d bytes)", job_id, phone_path, orig_size)
