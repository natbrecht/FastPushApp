"""Startup and session-start crash / unplug recovery per state (§13.1)."""
from __future__ import annotations

from pathlib import Path
import subprocess

from .adbio import CREATE_NO_WINDOW, content_call, remote_sha256
from .config import SlimmerConfig
from .journal import Journal
from .log import get_logger
from .mp4meta import MetaTransplantError, transplant_metadata
from .phone_swap import INCOMING_REMOTE_DIR, fail_after_swap, finish_job_on_phone
from .verify import verify_encoded_file


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _kill_orphaned_ffmpeg(work_path: Path) -> None:
    """Terminate any orphaned ffmpeg.exe processes working inside work_path on fresh service startup."""
    try:
        wp = str(work_path).replace("'", "''")
        ps_cmd = (
            f"Get-CimInstance Win32_Process -Filter \"Name='ffmpeg.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*{wp}*' }} | "
            f"ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        pass


def run_recovery(
    cfg: SlimmerConfig,
    journal: Journal,
    serial: str | None = None,
    phone_only: bool = False,
) -> None:
    """Recover jobs left in non-resting intermediate states (§13.1)."""
    logger = get_logger()

    # 1. PULLING -> delete <archive>.part and C: SSD staging .part; -> PENDING
    for job in journal.list_by_state("PULLING"):
        job_id = int(job["id"])
        arc = job.get("archive_path")
        if arc:
            _safe_unlink(Path(str(arc) + ".part"))
        wdir = cfg.work_path / str(job_id)
        if wdir.exists():
            _safe_unlink(wdir / "src.mp4.part")
        # Also clean any .part files in archive_dir matching the job name
        if cfg.archive_path.exists():
            for p in cfg.archive_path.rglob(f"{job['name']}.part"):
                _safe_unlink(p)
        journal.transition(job_id, "PENDING", error="recovered_from_pulling")

    if not phone_only:
        # 2. ENCODING -> delete enc.mp4.part / final.mp4.part; -> PULLED
        enc_jobs = journal.list_by_state("ENCODING")
        if enc_jobs:
            _kill_orphaned_ffmpeg(cfg.work_path)
        for job in enc_jobs:
            job_id = int(job["id"])
            wdir = cfg.work_path / str(job_id)
            if wdir.exists():
                for pname in ("enc.mp4.part", "final.mp4.part", "enc.mp4", "final.mp4"):
                    _safe_unlink(wdir / pname)
            cur_attempts = int(job.get("attempts") or 0) + 1
            if cur_attempts >= cfg.max_attempts:
                journal.transition(job_id, "FAILED", increment_attempts=True, error="max_attempts_in_encoding")
            else:
                journal.transition(job_id, "PULLED", increment_attempts=True, error="recovered_from_encoding")

        # 3. ENCODED -> re-run transplant + verify
        for job in journal.list_by_state("ENCODED"):
            job_id = int(job["id"])
            wdir = cfg.work_path / str(job_id)
            enc_path = wdir / "enc.mp4"
            final_path = wdir / "final.mp4"
            arc_path = Path(str(job.get("archive_path") or ""))
            if not enc_path.exists() or not arc_path.exists():
                journal.transition(job_id, "PULLED", error="missing_enc_in_recovery")
                continue
            try:
                transplant_metadata(arc_path, enc_path, final_path)
                diff_txt = arc_path.with_name(f"{job['name']}.meta-diff.txt")
                force_acc = bool(job.get("force_accept"))
                vres = verify_encoded_file(
                    arc_path,
                    final_path,
                    cfg,
                    exif_diff_out=diff_txt,
                    allow_low_vmaf=force_acc,
                    allow_low_saving=force_acc,
                )
                if vres.passed:
                    journal.transition(
                        job_id,
                        "VERIFIED",
                        out_path=str(final_path),
                        out_size=vres.out_size,
                        out_sha256=vres.out_sha256,
                        vmaf=vres.vmaf,
                        error=None,
                    )
                elif vres.outcome_state == "KEEP_ORIGINAL":
                    journal.transition(
                        job_id,
                        "KEEP_ORIGINAL",
                        out_size=vres.out_size,
                        vmaf=vres.vmaf,
                        skip_reason=vres.reason,
                    )
                else:
                    journal.transition(
                        job_id,
                        "NEEDS_REVIEW",
                        out_size=vres.out_size,
                        vmaf=vres.vmaf,
                        error=vres.reason,
                    )
            except MetaTransplantError as exc:
                journal.transition(job_id, "NEEDS_REVIEW", error=str(exc))
            except Exception as exc:
                logger.exception("Recovery failed for ENCODED job #%d", job_id)
                journal.transition(job_id, "PULLED", increment_attempts=True, error=f"recovery_err:{exc}")

    # Phone-dependent states require an active serial connection
    if not serial:
        return

    # 4. PUSHING -> deleteTmp on phone; -> VERIFIED
    for job in journal.list_by_state("PUSHING"):
        job_id = int(job["id"])
        tmp_remote = f"{INCOMING_REMOTE_DIR}/{job_id}.mp4"
        try:
            content_call(serial, "deleteTmp", [("tmp", "s", tmp_remote)], timeout=20.0)
        except Exception:
            pass
        journal.transition(job_id, "VERIFIED", error="recovered_from_pushing")

    # 5. PUSHED -> sha256 tmp; match -> continue at §11 step 6; else delete tmp -> VERIFIED
    for job in journal.list_by_state("PUSHED"):
        job_id = int(job["id"])
        tmp_remote = f"{INCOMING_REMOTE_DIR}/{job_id}.mp4"
        out_sha256 = str(job.get("out_sha256") or "").lower()
        try:
            r_hash = remote_sha256(serial, tmp_remote)
        except Exception:
            r_hash = ""
        if r_hash and r_hash == out_sha256:
            logger.info("Recovery: PUSHED job #%d tmp hash matches; continuing at step 6", job_id)
            finish_job_on_phone(serial, cfg, journal, job, start_at_step=6)
        else:
            try:
                content_call(serial, "deleteTmp", [("tmp", "s", tmp_remote)], timeout=20.0)
            except Exception:
                pass
            journal.transition(job_id, "VERIFIED", error="recovered_from_pushed_mismatch")

    # 6. SWAPPING -> sha256 phone original:
    #    == out_sha256 -> continue at step 8;
    #    == src_sha256 or partial -> redo step 6 (re-push tmp if missing); after max_attempts -> FAILED
    for job in journal.list_by_state("SWAPPING"):
        job_id = int(job["id"])
        phone_path = str(job["phone_path"])
        out_sha256 = str(job.get("out_sha256") or "").lower()
        tmp_remote = f"{INCOMING_REMOTE_DIR}/{job_id}.mp4"

        try:
            phone_hash = remote_sha256(serial, phone_path)
        except Exception as exc:
            logger.error("Recovery: cannot hash phone_path for SWAPPING job #%d: %s", job_id, exc)
            continue

        if phone_hash == out_sha256:
            logger.info("Recovery: SWAPPING job #%d phone_path already has out_sha256; continuing at step 8", job_id)
            finish_job_on_phone(serial, cfg, journal, job, start_at_step=8)
            continue

        cur_attempts = int(job.get("attempts") or 0) + 1
        if cur_attempts >= cfg.max_attempts:
            journal.transition(job_id, "SWAPPING", increment_attempts=True)
            # The phone file is neither the original nor the encode: put the original back.
            fail_after_swap(serial, cfg, journal, job, "swap_recovery_exceeded_max_attempts")
            continue

        # Check if tmp is still valid on phone; if not, re-push from step 4
        try:
            tmp_hash = remote_sha256(serial, tmp_remote)
        except Exception:
            tmp_hash = ""

        journal.transition(job_id, "SWAPPING", increment_attempts=True, error="retrying_swap_in_recovery")
        refreshed = journal.get_job(job_id) or job
        if tmp_hash == out_sha256:
            finish_job_on_phone(serial, cfg, journal, refreshed, start_at_step=6)
        else:
            finish_job_on_phone(serial, cfg, journal, refreshed, start_at_step=4)

    # 7. SWAPPED -> continue at step 11
    for job in journal.list_by_state("SWAPPED"):
        finish_job_on_phone(serial, cfg, journal, job, start_at_step=11)
