"""Workers (puller, encoders, finisher, reporter) and session loop (§12–13)."""
from __future__ import annotations

import base64
import datetime
import gzip
import json
import msvcrt
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .adbio import (
    ADB_LOCK,
    AdbError,
    adb_pull,
    content_call,
    remote_sha256,
    remote_stat,
    resolve_serial,
)
from .config import SlimmerConfig, load_config
from .discovery import run_discovery
from .encode import EncodeError, run_encode
from .journal import TRIAGE_STATES, Journal
from .log import get_logger
from .mp4box import parse_mp4_file
from .mp4meta import MetaTransplantError, transplant_metadata
from .phone_swap import SessionAbortError, finish_job_on_phone, restore_job_from_archive
from .preview import (
    can_preview_job,
    delete_local_preview,
    delete_phone_preview,
    generate_job_preview,
    push_preview_to_phone,
)
from .probe import probe_video
from .recovery import run_recovery
from .verify import (
    VerificationResult,
    compute_sha256,
    copy_verified,
    run_full_cuda_decode,
    verify_encoded_file,
)

CREATE_NO_WINDOW = 0x08000000
SAMSUNG_SPECIAL_TOKENS = (
    b"Slow",
    b"slow_motion",
    b"Super_Slow",
    b"Hyperlapse",
    b"hyperlapse",
)


def _is_pause_process_running(exe_names: list[str]) -> bool:
    if not exe_names:
        return False
    targets = {n.lower() for n in exe_names if n}
    if not targets:
        return False
    try:
        proc = subprocess.run(
            ["tasklist", "/NH", "/FO", "CSV"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10.0,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        for line in proc.stdout.splitlines():
            if not line.startswith('"'):
                continue
            first_col = line.split('"', 2)[1].lower()
            if first_col in targets:
                return True
    except Exception:
        pass
    return False


def _pc_free_gb(path: Path) -> float:
    path.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(str(path))
    return usage.free / (1024**3)


def _pilot_limit_reached(cfg: SlimmerConfig, journal: Journal) -> bool:
    if not cfg.pilot_mode:
        return False
    cnt = journal.count_by_states({"PILOT_PUSHED", "NEEDS_REVIEW", "KEEP_ORIGINAL", "DONE"})
    return cnt >= cfg.pilot_limit


def _has_samsung_special_marker(mp4_path: Path) -> bool:
    parsed = parse_mp4_file(mp4_path)
    blobs: list[bytes] = []
    if parsed.trailer:
        blobs.append(parsed.trailer)
    for b in parsed.boxes:
        if b.type == b"sefd" and b.payload:
            blobs.append(b.payload)
    for blob in blobs:
        for tok in SAMSUNG_SPECIAL_TOKENS:
            if tok in blob:
                return True
    return False


def encode_report_payload(
    payload: dict[str, Any],
    *,
    compress: bool = True,
    max_b64_len: int = 24_000,
) -> tuple[str, str]:
    """Serialize report payload to URL-safe base64 (gzipped by default), safely under Windows CreateProcess limits."""
    def _encode_obj(obj: dict[str, Any]) -> str:
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        if compress:
            raw = gzip.compress(raw, compresslevel=6)
        return base64.urlsafe_b64encode(raw).decode("ascii")

    key = "gzb64" if compress else "b64"
    b64_str = _encode_obj(payload)
    if len(b64_str) <= max_b64_len:
        return key, b64_str

    trimmed = dict(payload)
    triage_list = list(payload.get("triage") or [])
    recent_list = list(payload.get("recent") or [])

    # Prefer trimming older recent history first so triage queue remains visible.
    while len(b64_str) > max_b64_len and (len(recent_list) > 20 or len(triage_list) > 20):
        if len(recent_list) > 20:
            cut_r = max(20, len(recent_list) - max(10, len(recent_list) // 3))
            recent_list = recent_list[:cut_r]
        elif len(triage_list) > 20:
            cut_t = max(20, len(triage_list) - max(10, len(triage_list) // 4))
            triage_list = triage_list[:cut_t]
        trimmed["recent"] = recent_list
        trimmed["triage"] = triage_list
        b64_str = _encode_obj(trimmed)

    while len(b64_str) > max_b64_len and (recent_list or triage_list):
        if recent_list:
            recent_list = recent_list[: max(0, len(recent_list) - 5)]
        elif triage_list:
            triage_list = triage_list[: max(0, len(triage_list) - 5)]
        trimmed["recent"] = recent_list
        trimmed["triage"] = triage_list
        b64_str = _encode_obj(trimmed)

    return key, b64_str


def encode_report_b64(payload: dict[str, Any], max_b64_len: int = 24_000) -> str:
    """Serialize uncompressed report payload to URL-safe base64 within `max_b64_len`."""
    _, b64_str = encode_report_payload(payload, compress=False, max_b64_len=max_b64_len)
    return b64_str


class SlimmerPipeline:
    def __init__(self, cfg: SlimmerConfig, journal: Journal) -> None:
        self.cfg = cfg
        self.journal = journal
        self.logger = get_logger()

        self._state_lock = threading.Lock()
        self._report_lock = threading.Lock()
        self.serial: str | None = None
        self.connected = False
        self.phone_enabled = True
        self.session_aborted_msg: str | None = None

        self.current_stage = "idle"
        self.current_file = ""
        self.current_pct = 0
        self.current_detail = ""
        self.worker_progress: dict[str, dict[str, Any]] = {}
        self._pending_reverts: set[int] = set()
        self._pending_triage: list[dict[str, Any]] = []
        self._seen_triage_req_ids: set[str] = set()
        self._acked_triage_req_ids: list[str] = []
        self._triage_event = threading.Event()
        self.session_alerts: list[dict[str, str]] = []
        self._last_report_ts = 0.0
        self._report_dirty = False
        self._report_urgent = False
        self._report_wakeup = threading.Event()
        self._reporter_running = False

        self._stop_event = threading.Event()
        self._index_by_id: dict[int, dict[str, Any]] = {}

    def _sorted_active_jobs_locked(self) -> list[dict[str, Any]]:
        def _slot_key(item: dict[str, Any]) -> tuple[int, str]:
            slot = str(item.get("slot") or "")
            if slot.startswith("Encoder"):
                return (0, slot)
            if slot == "Finisher":
                return (1, slot)
            if slot == "Puller":
                return (2, slot)
            return (3, slot)

        return [dict(v) for v in sorted(self.worker_progress.values(), key=_slot_key)]

    def set_progress(
        self,
        stage: str,
        filename: str = "",
        pct: int = 0,
        detail: str = "",
        *,
        slot: str | None = None,
    ) -> None:
        should_report = False
        worker = slot if slot is not None else threading.current_thread().name
        with self._state_lock:
            if stage == "idle" or not filename:
                state_changed = self.worker_progress.pop(worker, None) is not None
            else:
                prev = self.worker_progress.get(worker)
                state_changed = (
                    prev is None
                    or prev.get("stage") != stage
                    or prev.get("name") != filename
                    or prev.get("detail", "") != detail
                )
                self.worker_progress[worker] = {
                    "slot": worker,
                    "name": filename,
                    "stage": stage,
                    "pct": max(0, min(100, int(pct))),
                    "detail": detail,
                }
            active_jobs = self._sorted_active_jobs_locked()
            if active_jobs:
                top = active_jobs[0]
                self.current_stage = str(top["stage"])
                self.current_file = str(top["name"])
                self.current_pct = int(top["pct"])
                self.current_detail = str(top.get("detail") or "")
            else:
                self.current_stage = "idle"
                self.current_file = ""
                self.current_pct = 0
                self.current_detail = ""

            if self._reporter_running:
                self._report_dirty = True
                if state_changed:
                    self._report_urgent = True
                self._report_wakeup.set()
            else:
                now = time.time()
                if state_changed or (active_jobs and (now - self._last_report_ts) >= 1.5):
                    should_report = True
        if should_report:
            self.send_report("active", non_blocking=True)

    def add_alert(self, name: str, msg: str) -> None:
        with self._state_lock:
            entry = {"name": name, "msg": msg}
            if entry not in self.session_alerts:
                self.session_alerts.insert(0, entry)
                self.session_alerts = self.session_alerts[:10]

    def _refresh_index_cache(self) -> None:
        if self.cfg.index_path.exists():
            try:
                arr = json.loads(self.cfg.index_path.read_text(encoding="utf-8"))
                if isinstance(arr, list):
                    self._index_by_id = {int(e["id"]): e for e in arr if "id" in e}
            except Exception:
                pass

    def pull_and_classify_one(self, job: dict[str, Any]) -> str:
        """Pull `job` (already claimed in `PULLING`) to archive, hash-verify, and run Stage-2 deep classification."""
        job_id = int(job["id"])
        name = str(job["name"])
        phone_path = str(job["phone_path"])
        src_size = int(job["src_size"])
        date_taken = int(job["date_taken"])
        serial = self.serial
        if not serial or not self.connected:
            self.journal.transition(job_id, "PENDING", error="disconnected_before_pull")
            return "PENDING"

        self.set_progress("pulling", name, 0, detail="stat")
        try:
            stat_size, phone_mtime, _ = remote_stat(serial, phone_path)
        except Exception as exc:
            err_msg = str(exc)
            if "No such file" in err_msg:
                self.journal.transition(
                    job_id,
                    "FAILED",
                    error=f"original_missing:{err_msg}",
                    triaged_dismissed=0,
                )
                return "FAILED"
            self.journal.transition(job_id, "PENDING", error=f"stat_failed:{err_msg}")
            return "PENDING"

        if stat_size != src_size:
            self.journal.transition(job_id, "FAILED", error=f"size_changed_before_pull:{stat_size}_vs_{src_size}")
            return "FAILED"

        dt = datetime.datetime.fromtimestamp(date_taken / 1000.0) if date_taken > 0 else datetime.datetime.now()
        target_dir = self.cfg.archive_path / f"{dt.year:04d}" / f"{dt.month:02d}"
        target_dir.mkdir(parents=True, exist_ok=True)
        base_target = target_dir / name
        part_target = target_dir / f"{name}.part"
        part_target.unlink(missing_ok=True)

        # Pull to fast C: SSD work directory first, then archive to E: HDD
        work_job_dir = self.cfg.work_path / str(job_id)
        work_job_dir.mkdir(parents=True, exist_ok=True)
        ssd_part = work_job_dir / "src.mp4.part"
        ssd_src = work_job_dir / "src.mp4"
        ssd_part.unlink(missing_ok=True)

        pull_done = threading.Event()
        puller_slot = threading.current_thread().name

        def _poll_pull_bytes() -> None:
            last_pct = -1
            while not pull_done.wait(0.5):
                try:
                    if not pull_done.is_set() and ssd_part.exists() and src_size > 0:
                        got_bytes = ssd_part.stat().st_size
                        pct = 5 + int(round(min(1.0, got_bytes / src_size) * 60))
                        pct = max(5, min(64, pct))
                        if pct != last_pct and not pull_done.is_set():
                            self.set_progress("pulling", name, pct, detail="USB", slot=puller_slot)
                            last_pct = pct
                except OSError:
                    pass

        poll_thread = threading.Thread(target=_poll_pull_bytes, name=f"{puller_slot}-BytePoll", daemon=True)
        try:
            self.set_progress("pulling", name, 5, detail="USB")
            poll_thread.start()
            elapsed = adb_pull(serial, phone_path, ssd_part, preserve_times=True, timeout=1800.0)
        except Exception as exc:
            ssd_part.unlink(missing_ok=True)
            self.journal.transition(job_id, "PENDING", error=f"pull_interrupted:{exc}")
            return "PENDING"
        finally:
            pull_done.set()
            poll_thread.join(timeout=2.0)

        if not ssd_part.exists() or ssd_part.stat().st_size != src_size:
            ssd_part.unlink(missing_ok=True)
            cur_att = int(job.get("attempts") or 0) + 1
            st = "FAILED" if cur_att >= self.cfg.max_attempts else "PENDING"
            self.journal.transition(job_id, st, increment_attempts=True, error="pull_size_mismatch")
            return st

        mb_per_s = (src_size / (1024 * 1024)) / max(elapsed, 0.001)
        # Speed is only logged: the phone is on a USB 2.0 cable (~30-40 MB/s max), so a
        # "slow USB" alert would fire on every session.
        self.logger.info("Pulled %s at %.1f MB/s", name, mb_per_s)

        self.set_progress("pulling", name, 65, detail="hash")
        local_hash = compute_sha256(
            ssd_part,
            progress_cb=lambda p: self.set_progress("pulling", name, p, detail="hash"),
            pct_start=65,
            pct_end=74,
        )
        self.set_progress("pulling", name, 75, detail="phone hash")
        try:
            phone_hash = remote_sha256(serial, phone_path)
        except Exception as exc:
            ssd_part.unlink(missing_ok=True)
            self.journal.transition(job_id, "PENDING", error=f"remote_sha256_failed:{exc}")
            return "PENDING"

        if local_hash != phone_hash:
            ssd_part.unlink(missing_ok=True)
            cur_att = int(job.get("attempts") or 0) + 1
            st = "FAILED" if cur_att >= self.cfg.max_attempts else "PENDING"
            self.journal.transition(job_id, st, increment_attempts=True, error="pull_sha256_mismatch")
            return st

        if ssd_src.exists():
            ssd_src.unlink(missing_ok=True)
        ssd_part.replace(ssd_src)

        self.set_progress("pulling", name, 80, detail="archive")
        # Copy verified SSD file to permanent E: HDD archive before marking PULLED.
        # The archive is the only long-term copy once the phone file is swapped, so it is
        # flushed and re-hashed before it counts (copy_verified).
        final_archive = base_target
        try:
            if final_archive.exists():
                if final_archive.stat().st_size == src_size and compute_sha256(final_archive) == local_hash:
                    pass  # identical file already archived
                else:
                    stem = base_target.stem
                    suffix = base_target.suffix
                    final_archive = target_dir / f"{stem}__{job_id}{suffix}"
                    copy_verified(
                        ssd_src,
                        part_target,
                        final_archive,
                        local_hash,
                        progress_cb=lambda p: self.set_progress("pulling", name, p, detail="archive"),
                        pct_start=80,
                        pct_end=95,
                    )
            else:
                copy_verified(
                    ssd_src,
                    part_target,
                    final_archive,
                    local_hash,
                    progress_cb=lambda p: self.set_progress("pulling", name, p, detail="archive"),
                    pct_start=80,
                    pct_end=95,
                )
        except OSError as exc:
            part_target.unlink(missing_ok=True)
            cur_att = int(job.get("attempts") or 0) + 1
            st = "FAILED" if cur_att >= self.cfg.max_attempts else "PENDING"
            self.journal.transition(job_id, st, increment_attempts=True, error=f"archive_copy_failed:{exc}")
            self.add_alert(name, f"Archive copy to {self.cfg.archive_dir} failed: {exc}")
            return st

        self.set_progress("pulling", name, 97, detail="probe")

        # Deep classification & ffprobe (reading from fast C: SSD copy)
        try:
            pinfo = probe_video(ssd_src, check_hdr10plus=True)
        except Exception as exc:
            shutil.rmtree(work_job_dir, ignore_errors=True)
            self.journal.transition(
                job_id,
                "SKIPPED",
                phone_mtime=phone_mtime,
                src_sha256=local_hash,
                archive_path=str(final_archive),
                skip_reason=f"ffprobe_failed:{exc}",
            )
            return "SKIPPED"

        # Step 5: Write sidecar <target>.json
        sidecar_path = final_archive.with_name(final_archive.name + ".json")
        sidecar_data = {
            "job": self.journal.get_job(job_id) or job,
            "phone_mtime": phone_mtime,
            "src_sha256": local_hash,
            "archive_path": str(final_archive),
            "ffprobe": pinfo.raw,
            "mediastore_index": self._index_by_id.get(int(job["media_id"]), {}),
        }
        sidecar_path.write_text(json.dumps(sidecar_data, indent=2), encoding="utf-8")

        # Step 6: Journal -> PULLED
        cq_val = self.cfg.cq_hdr if pinfo.hdr != "sdr" else self.cfg.cq_sdr
        self.journal.transition(
            job_id,
            "PULLED",
            phone_mtime=phone_mtime,
            src_sha256=local_hash,
            archive_path=str(final_archive),
            hdr=pinfo.hdr,
            cq=cq_val,
            error=None,
        )

        # Step 8: Stage-2 Deep Classification checks
        if pinfo.other_streams:
            shutil.rmtree(work_job_dir, ignore_errors=True)
            self.journal.transition(job_id, "SKIPPED", skip_reason="unexpected_tracks")
            return "SKIPPED"
        if pinfo.codec_name not in ("hevc", "h264"):
            shutil.rmtree(work_job_dir, ignore_errors=True)
            self.journal.transition(job_id, "SKIPPED", skip_reason=f"unsupported_codec:{pinfo.codec_name}")
            return "SKIPPED"
        if pinfo.width < 320 or pinfo.height < 320:
            shutil.rmtree(work_job_dir, ignore_errors=True)
            self.journal.transition(job_id, "SKIPPED", skip_reason=f"resolution_too_small:{pinfo.width}x{pinfo.height}")
            return "SKIPPED"
        if not (self.cfg.fps_min <= pinfo.fps <= self.cfg.fps_max):
            shutil.rmtree(work_job_dir, ignore_errors=True)
            self.journal.transition(job_id, "SKIPPED", skip_reason=f"deep_fps_out_of_range:{pinfo.fps:.2f}")
            return "SKIPPED"
        if _has_samsung_special_marker(ssd_src):
            shutil.rmtree(work_job_dir, ignore_errors=True)
            self.journal.transition(job_id, "SKIPPED", skip_reason="samsung_special")
            return "SKIPPED"

        return "PULLED"

    def encode_transplant_verify_one(self, job: dict[str, Any]) -> str:
        """Run encode -> metadata transplant -> 9-point verification for a job claimed in `ENCODING`."""
        job_id = int(job["id"])
        name = str(job["name"])
        arc_path = Path(str(job["archive_path"]))
        work_job_dir = self.cfg.work_path / str(job_id)
        work_job_dir.mkdir(parents=True, exist_ok=True)
        ssd_src = work_job_dir / "src.mp4"
        src_for_encode = ssd_src if ssd_src.exists() else arc_path
        enc_path = work_job_dir / "enc.mp4"
        final_path = work_job_dir / "final.mp4"

        try:
            pinfo = probe_video(src_for_encode, check_hdr10plus=True)
            if pinfo.other_streams:
                ssd_src.unlink(missing_ok=True)
                self.journal.transition(job_id, "SKIPPED", skip_reason="unexpected_tracks")
                return "SKIPPED"

            raw_cq_override = job.get("cq_override")
            has_cq_override = raw_cq_override is not None and int(raw_cq_override) > 0
            force_acc = bool(job.get("force_accept"))
            is_sdr = pinfo.hdr == "sdr"
            start_cq = int(raw_cq_override) if has_cq_override else (self.cfg.cq_sdr if is_sdr else self.cfg.cq_hdr)
            diff_txt = arc_path.with_name(f"{name}.meta-diff.txt")
            step = max(1, int(self.cfg.cq_step))
            cq_floor = 10 if has_cq_override else int(self.cfg.cq_min)
            tried: dict[int, Any] = {}
            ladder = bool(self.cfg.cq_ladder) and is_sdr and not force_acc
            pass_num = 0

            def attempt(cq: int):
                """Encode + transplant + verification at one CQ; keeps final_cq<N>.mp4 for the pick."""
                nonlocal pass_num
                pass_num += 1
                pass_label = f"CQ {cq}" if pass_num == 1 else f"CQ {cq} · pass {pass_num}"
                enc_c = work_job_dir / f"enc_cq{cq}.mp4"
                fin_c = work_job_dir / f"final_cq{cq}.mp4"
                self.set_progress("encoding", name, 0, detail=pass_label)
                run_encode(
                    src_for_encode,
                    enc_c,
                    pinfo,
                    self.cfg,
                    cq_override=cq,
                    progress_cb=lambda pct, lbl=pass_label: self.set_progress("encoding", name, pct, detail=lbl),
                )
                self.journal.transition(job_id, "ENCODED", cq=cq)
                self.set_progress("verifying", name, 5, detail=f"{pass_label} · meta")
                transplant_metadata(src_for_encode, enc_c, fin_c)
                enc_c.unlink(missing_ok=True)
                v_state = {"detail": "check", "pct": 10}

                def _on_v_pct(vpct: int) -> None:
                    v_state["pct"] = vpct
                    self.set_progress("verifying", name, vpct, detail=f"{pass_label} · {v_state['detail']}")

                def _on_v_detail(vdet: str) -> None:
                    v_state["detail"] = vdet
                    self.set_progress("verifying", name, v_state["pct"], detail=f"{pass_label} · {vdet}")

                v = verify_encoded_file(
                    src_for_encode,
                    fin_c,
                    self.cfg,
                    src_probe=pinfo,
                    exif_diff_out=diff_txt,
                    allow_low_vmaf=force_acc,
                    allow_low_saving=force_acc,
                    skip_vmaf=not is_sdr,
                    skip_decode=ladder,
                    progress_cb=_on_v_pct,
                    detail_cb=_on_v_detail,
                )
                tried[cq] = v
                self.logger.info(
                    "JOB #%d (%s) CQ %d: %s | vmaf=%s worst_1s=%s | %d bytes",
                    job_id, name, cq, v.reason, v.vmaf, v.vmaf_worst, v.out_size,
                )
                return v

            def quality_ok(v) -> bool:
                # VMAF is checked before savings, so saving_below_min means quality passed.
                return v.passed or v.reason.startswith("saving_below_min:")

            def headroom(v) -> bool:
                return (
                    v.vmaf is not None
                    and v.vmaf >= self.cfg.vmaf_up_mean
                    and (v.vmaf_worst is None or v.vmaf_worst >= self.cfg.vmaf_up_worst)
                )

            # Fixed single-pass CQ by default (cq_ladder=False): encode once at cq_sdr (40) or cq_hdr (36)
            # and route failures directly to triage. When cq_ladder=True, SDR steps down on low VMAF or
            # up on headroom. HDR (no valid VMAF) and force-accept always encode once at the start CQ.
            first = attempt(start_cq)
            best_cq = start_cq if quality_ok(first) else None
            if ladder and best_cq is not None and not has_cq_override:
                while headroom(tried[best_cq]) and best_cq + step <= self.cfg.cq_max:
                    nxt = best_cq + step
                    v = attempt(nxt)
                    # Stop when quality drops below the floor, or when the bitrate cap means a
                    # higher CQ no longer makes the file meaningfully smaller.
                    if not quality_ok(v) or v.out_size >= tried[best_cq].out_size * 0.97:
                        break
                    best_cq = nxt
            elif ladder and best_cq is None and first.reason.startswith("low_vmaf:"):
                cq = start_cq
                prev_size = first.out_size
                while cq - step >= cq_floor:
                    cq -= step
                    v = attempt(cq)
                    if quality_ok(v):
                        best_cq = cq
                        break
                    if not v.reason.startswith("low_vmaf:"):
                        break
                    # Stop if the 30 Mbps cap prevents lowering CQ from growing bitrate/size by >= 3%.
                    if v.out_size <= prev_size * 1.03:
                        self.logger.info(
                            "JOB #%d (%s) CQ %d size %d <= %.0f (1.03 * %d); bitrate cap binds, stopping ladder",
                            job_id, name, cq, v.out_size, prev_size * 1.03, prev_size,
                        )
                        break
                    prev_size = v.out_size

            current_cq = best_cq if best_cq is not None else min(tried)  # nothing passed: best-quality try
            vres = tried[current_cq]
            final_path.unlink(missing_ok=True)
            (work_job_dir / f"final_cq{current_cq}.mp4").replace(final_path)
            for other in tried:
                (work_job_dir / f"final_cq{other}.mp4").unlink(missing_ok=True)
            if len(tried) > 1:
                self.logger.info(
                    "JOB #%d (%s) ladder tried CQ %s -> picked %d",
                    job_id, name, sorted(tried), current_cq,
                )

            if ladder and vres.passed:
                self.set_progress("verifying", name, 90, detail=f"CQ {current_cq} · final decode")
                dec_ok, dec_err = run_full_cuda_decode(
                    final_path,
                    src_probe=pinfo,
                    progress_cb=lambda dpct: self.set_progress(
                        "verifying", name, dpct, detail=f"CQ {current_cq} · final decode"
                    ),
                    pct_start=90,
                    pct_end=99,
                )
                if not dec_ok:
                    vres = VerificationResult(
                        False, "NEEDS_REVIEW", dec_err, vres.vmaf, vres.out_size, "", vres.vmaf_worst
                    )

            ssd_src.unlink(missing_ok=True)
            enc_path.unlink(missing_ok=True)

            if vres.passed:
                self.journal.transition(
                    job_id,
                    "VERIFIED",
                    out_path=str(final_path),
                    out_size=vres.out_size,
                    out_sha256=vres.out_sha256,
                    vmaf=vres.vmaf,
                    error=None,
                    skip_reason=None,
                    cq=current_cq,
                    encode_profile=self.cfg.encode_profile,
                    cq_override=None,
                    force_accept=0,
                    triaged_dismissed=0,
                )
                return "VERIFIED"
            elif vres.outcome_state == "KEEP_ORIGINAL":
                self.journal.transition(
                    job_id,
                    "KEEP_ORIGINAL",
                    out_path=str(final_path),
                    out_size=vres.out_size,
                    vmaf=vres.vmaf,
                    skip_reason=vres.reason,
                    error=None,
                    cq=current_cq,
                    encode_profile=self.cfg.encode_profile,
                    cq_override=None,
                    force_accept=0,
                    triaged_dismissed=0,
                )
                self.set_progress("previewing", name, 30, detail="triage preview")
                self._maybe_auto_preview(job_id)
                return "KEEP_ORIGINAL"
            else:
                self.add_alert(name, f"Verify failed: {vres.reason}")
                self.journal.transition(
                    job_id,
                    "NEEDS_REVIEW",
                    out_path=str(final_path),
                    out_size=vres.out_size,
                    vmaf=vres.vmaf,
                    error=vres.reason,
                    skip_reason=None,
                    cq=current_cq,
                    encode_profile=self.cfg.encode_profile,
                    cq_override=None,
                    force_accept=0,
                    triaged_dismissed=0,
                )
                self.set_progress("previewing", name, 30, detail="triage preview")
                self._maybe_auto_preview(job_id)
                return "NEEDS_REVIEW"

        except MetaTransplantError as exc:
            self.add_alert(name, f"Transplant error: {exc}")
            self.journal.transition(
                job_id,
                "NEEDS_REVIEW",
                error=str(exc),
                cq_override=None,
                force_accept=0,
                triaged_dismissed=0,
            )
            return "NEEDS_REVIEW"
        except EncodeError as exc:
            self.logger.error("JOB #%d encode error: %s", job_id, exc)
            cur_att = int(job.get("attempts") or 0) + 1
            st = "FAILED" if cur_att >= self.cfg.max_attempts else "PULLED"
            if st == "FAILED":
                self.add_alert(name, f"Encode failed: {exc}")
            extra = {"cq_override": None, "force_accept": 0, "triaged_dismissed": 0} if st == "FAILED" else {}
            self.journal.transition(job_id, st, increment_attempts=True, error=str(exc), **extra)
            return st
        except Exception as exc:
            self.logger.exception("Unexpected error in encoder for job #%d", job_id)
            cur_att = int(job.get("attempts") or 0) + 1
            st = "FAILED" if cur_att >= self.cfg.max_attempts else "PULLED"
            extra = {"cq_override": None, "force_accept": 0, "triaged_dismissed": 0} if st == "FAILED" else {}
            self.journal.transition(job_id, st, increment_attempts=True, error=f"unexpected:{exc}", **extra)
            return st

    def _maybe_auto_preview(self, job_id: int) -> None:
        """Best-effort preview generation & USB push when a job enters triage with output available."""
        try:
            job = self.journal.get_job(job_id)
            if job is None or not can_preview_job(self.cfg, job):
                return
            pdir = generate_job_preview(self.cfg, job)
            if self.serial and self.connected:
                push_preview_to_phone(self.serial, job_id, pdir)
        except Exception as exc:
            self.logger.debug("JOB #%d auto-preview skipped: %s", job_id, exc)

    def build_report_payload(self, session: str) -> dict[str, Any]:
        stats = self.journal.summary_stats()
        triage_list = list(stats.get("triage") or [])
        if triage_list:
            preview_paths = self.journal.triage_preview_paths()
            for item in triage_list:
                jid = int(item["id"])
                ap, op = preview_paths.get(jid, (None, None))
                item["canPreview"] = can_preview_job(
                    self.cfg,
                    {"id": jid, "archive_path": ap, "out_path": op},
                )
        with self._state_lock:
            active_jobs = self._sorted_active_jobs_locked() if session == "active" else []
            stage = self.current_stage if session == "active" else "idle"
            current = self.current_file if session == "active" else ""
            pct = self.current_pct if session == "active" else 0
            detail = self.current_detail if session == "active" else ""
            alerts = list(self.session_alerts)
            triage_ack = list(self._acked_triage_req_ids)

        merged_errors = (alerts + stats["errors"])[:10]
        return {
            "session": session,
            "stage": stage,
            "current": current,
            "currentPct": pct,
            "currentDetail": detail,
            "activeJobs": active_jobs,
            "queueCount": stats["queueCount"],
            "queueBytes": stats["queueBytes"],
            "doneCount": stats["doneCount"],
            "bytesBefore": stats["bytesBefore"],
            "bytesAfter": stats["bytesAfter"],
            "recent": stats["recent"],
            "errors": merged_errors,
            "triageCounts": stats.get("triageCounts", {}),
            "triage": triage_list,
            "triageAck": triage_ack,
            "ts": int(time.time()),
        }

    def _clear_alerts_for_names(self, names: set[str]) -> None:
        if not names:
            return
        with self._state_lock:
            self.session_alerts = [
                a for a in self.session_alerts if a.get("name") not in names
            ]

    def _enqueue_triage_actions(self, actions: list[Any]) -> bool:
        """Queue unseen triageActions from phone and return True if new work was added."""
        added = False
        with self._state_lock:
            for item in actions:
                if not isinstance(item, dict):
                    continue
                action = str(item.get("action") or "").strip()
                if not action:
                    continue
                req_id = str(item.get("reqId") or "").strip()
                if req_id and req_id in self._seen_triage_req_ids:
                    if req_id not in self._acked_triage_req_ids:
                        self._acked_triage_req_ids.append(req_id)
                    continue
                if req_id:
                    self._seen_triage_req_ids.add(req_id)
                self._pending_triage.append(dict(item))
                added = True
        if added:
            self._triage_event.set()
        return added

    def _execute_force_accept(self, job_id: int) -> None:
        job = self.journal.get_job(job_id) if job_id > 0 else None
        if job is None:
            return
        state = str(job.get("state") or "")
        if state not in ("KEEP_ORIGINAL", "NEEDS_REVIEW"):
            return

        name = str(job.get("name") or "")
        reason = str(job.get("skip_reason") or job.get("error") or "")
        self._clear_alerts_for_names({name})

        # Safety guard: NEVER force-accept structural, decode, packet, color, or metadata errors.
        if state == "NEEDS_REVIEW" and not reason.startswith("low_vmaf:"):
            self.add_alert(name, f"Cannot force-accept ({reason}); structural checks must pass")
            return

        work_job_dir = self.cfg.work_path / str(job_id)
        ssd_src = work_job_dir / "src.mp4"
        arc_raw = str(job.get("archive_path") or "")
        arc_path = Path(arc_raw) if arc_raw else None
        src_path = ssd_src if ssd_src.is_file() else (arc_path if arc_path and arc_path.is_file() else None)

        out_raw = str(job.get("out_path") or "")
        final_path = Path(out_raw) if out_raw else (work_job_dir / "final.mp4")

        if src_path is not None and final_path.is_file():
            try:
                self.set_progress("verifying", name, 5, detail="force-accept")
                pinfo = probe_video(src_path, check_hdr10plus=True)
                diff_txt = (
                    arc_path.with_name(f"{name}.meta-diff.txt")
                    if arc_path is not None
                    else (work_job_dir / f"{name}.meta-diff.txt")
                )
                fa_state = {"detail": "check", "pct": 10}

                def _on_fa_pct(vpct: int) -> None:
                    fa_state["pct"] = vpct
                    self.set_progress("verifying", name, vpct, detail=f"accept · {fa_state['detail']}")

                def _on_fa_det(vdet: str) -> None:
                    fa_state["detail"] = vdet
                    self.set_progress("verifying", name, fa_state["pct"], detail=f"accept · {vdet}")

                vres = verify_encoded_file(
                    src_path,
                    final_path,
                    self.cfg,
                    src_probe=pinfo,
                    exif_diff_out=diff_txt,
                    allow_low_vmaf=True,
                    allow_low_saving=True,
                    skip_vmaf=True,
                    progress_cb=_on_fa_pct,
                    detail_cb=_on_fa_det,
                )
            except Exception as exc:
                self.logger.exception("Force-accept verification error on job #%d", job_id)
                self.add_alert(name, f"Force-accept failed: {exc}")
                return
            finally:
                self.set_progress("idle", "", 0)

            if vres.passed:
                ssd_src.unlink(missing_ok=True)
                (work_job_dir / "enc.mp4").unlink(missing_ok=True)
                self.journal.transition(
                    job_id,
                    "VERIFIED",
                    out_path=str(final_path),
                    out_size=vres.out_size,
                    out_sha256=vres.out_sha256,
                    vmaf=vres.vmaf if vres.vmaf is not None else job.get("vmaf"),
                    skip_reason=None,
                    error=None,
                    force_accept=1,
                    triaged_dismissed=0,
                )
                return

            self.add_alert(name, f"Force-accept blocked: {vres.reason}")
            self.journal.transition(
                job_id,
                "NEEDS_REVIEW",
                error=vres.reason,
                skip_reason=None,
                force_accept=0,
                triaged_dismissed=0,
            )
            return

        # Encoded final.mp4 no longer exists; re-queue with force_accept=True so encoder recreates and verifies structurally
        raw_ov = job.get("cq_override")
        ov_cq = int(raw_ov) if raw_ov is not None and int(raw_ov) > 0 else None
        target_q = "PULLED" if src_path is not None else "PENDING"
        self.journal.apply_triage_retry(
            job_id,
            target_q,
            cq_override=ov_cq,
            force_accept=True,
        )

    def _execute_triage_action(self, act: dict[str, Any]) -> None:
        """Execute a single triage action sent from the phone UI."""
        action = str(act.get("action") or "").strip()
        req_id = str(act.get("reqId") or "").strip()
        try:
            job_id = int(act.get("jobId") or 0)
        except Exception:
            job_id = 0
        target_state_arg = str(act.get("targetState") or "").strip()

        try:
            if action == "dismiss":
                if job_id > 0:
                    job = self.journal.set_triaged_dismissed(job_id, True)
                    if job is not None:
                        self._clear_alerts_for_names({str(job.get("name") or "")})
                    delete_local_preview(self.cfg, job_id)
                    if self.serial and self.connected:
                        delete_phone_preview(self.serial, job_id)

            elif action == "dismiss_state":
                states_to_dismiss = (
                    TRIAGE_STATES
                    if target_state_arg == "ALL"
                    else ((target_state_arg,) if target_state_arg in TRIAGE_STATES else ())
                )
                dismissed_names: set[str] = set()
                for st in states_to_dismiss:
                    dismissed_names.update(self.journal.dismiss_triage_state(st))
                self._clear_alerts_for_names(dismissed_names)

            elif action == "preview":
                job = self.journal.get_job(job_id) if job_id > 0 else None
                if job is not None:
                    name = str(job.get("name") or "")
                    self.set_progress("previewing", name, 20)
                    try:
                        pdir = generate_job_preview(self.cfg, job)
                        self.set_progress("previewing", name, 75)
                        if self.serial and self.connected:
                            push_preview_to_phone(self.serial, job_id, pdir)
                        else:
                            self.add_alert(name, "Preview ready on PC (connect USB to push)")
                    finally:
                        self.set_progress("idle", "", 0)

            elif action in ("retry", "retry_lower_cq", "retry_higher_cq"):
                job = self.journal.get_job(job_id) if job_id > 0 else None
                if job is not None and str(job.get("state") or "") in TRIAGE_STATES:
                    name = str(job.get("name") or "")
                    state = str(job.get("state") or "")
                    reason = str(job.get("error") or job.get("skip_reason") or "")
                    self._clear_alerts_for_names({name})

                    # Fast-path: Step-10 swap readback failure where file on phone already has out_sha256
                    serial = self.serial
                    out_sha = str(job.get("out_sha256") or "").lower()
                    if (
                        action == "retry"
                        and state == "NEEDS_REVIEW"
                        and reason.startswith(("row_readback_failed", "media_id_changed", "date_taken_changed"))
                        and serial
                        and self.connected
                        and out_sha
                    ):
                        try:
                            phone_hash = remote_sha256(serial, str(job["phone_path"]))
                            if phone_hash.lower() == out_sha:
                                self.journal.transition(
                                    job_id,
                                    "VERIFIED",
                                    error=None,
                                    skip_reason=None,
                                    triaged_dismissed=0,
                                )
                                refreshed = self.journal.get_job(job_id) or job
                                finish_job_on_phone(serial, self.cfg, self.journal, refreshed, start_at_step=8)
                                return
                        except Exception as exc:
                            self.logger.warning("JOB #%d swap-readback retry failed: %s", job_id, exc)
                            self.journal.transition(
                                job_id,
                                "NEEDS_REVIEW",
                                error=f"retry_swap_failed:{exc}",
                                triaged_dismissed=0,
                            )
                            return

                    if action in ("retry_lower_cq", "retry_higher_cq"):
                        raw_cq = job.get("cq_override") or job.get("cq")
                        if raw_cq is not None and int(raw_cq) > 0:
                            cur_cq = int(raw_cq)
                        else:
                            is_hdr = str(job.get("hdr") or "sdr").lower() != "sdr"
                            cur_cq = self.cfg.cq_hdr if is_hdr else self.cfg.cq_sdr
                        if action == "retry_lower_cq":
                            new_cq: int | None = max(10, cur_cq - 4)
                        else:
                            new_cq = min(int(self.cfg.cq_max), cur_cq + 4)
                    else:
                        raw_ov = job.get("cq_override")
                        new_cq = int(raw_ov) if raw_ov is not None and int(raw_ov) > 0 else None

                    arc_raw = str(job.get("archive_path") or "")
                    arc_path = Path(arc_raw) if arc_raw else None
                    ssd_src = self.cfg.work_path / str(job_id) / "src.mp4"
                    has_local_src = ssd_src.is_file() or (arc_path is not None and arc_path.is_file())
                    target_q = "PULLED" if has_local_src else "PENDING"
                    delete_local_preview(self.cfg, job_id)
                    if self.serial and self.connected:
                        delete_phone_preview(self.serial, job_id)
                    self.journal.apply_triage_retry(
                        job_id,
                        target_q,
                        cq_override=new_cq,
                        force_accept=bool(job.get("force_accept")),
                    )

            elif action == "force_accept":
                self._execute_force_accept(job_id)
                updated = self.journal.get_job(job_id) if job_id > 0 else None
                if updated is not None and updated.get("state") in ("VERIFIED", "PULLED", "PENDING"):
                    delete_local_preview(self.cfg, job_id)
                    if self.serial and self.connected:
                        delete_phone_preview(self.serial, job_id)
        except Exception as exc:
            self.logger.exception("Triage action %s error on job #%d", action, job_id)
            self.add_alert(f"Job #{job_id}" if job_id > 0 else "Triage", f"Triage failed: {exc}")
        finally:
            if req_id:
                with self._state_lock:
                    if req_id not in self._acked_triage_req_ids:
                        self._acked_triage_req_ids.append(req_id)
                        if len(self._acked_triage_req_ids) > 200:
                            self._acked_triage_req_ids = self._acked_triage_req_ids[-200:]

    def send_report(self, session: str, non_blocking: bool = False) -> None:
        serial = self.serial
        if not serial or not self.connected:
            return
        if non_blocking:
            if not self._report_lock.acquire(blocking=False):
                return
        else:
            self._report_lock.acquire()
        try:
            self._last_report_ts = time.time()
            payload = self.build_report_payload(session)
            extra_key, b64_str = encode_report_payload(payload, compress=True)
            res = content_call(
                serial,
                "report",
                [(extra_key, "s", b64_str)],
                timeout=15.0,
                log_cmd=False,
            )
            if "enabled" in res:
                self.phone_enabled = bool(res["enabled"])
            rev_ids = res.get("revertIds")
            if isinstance(rev_ids, list) and rev_ids:
                with self._state_lock:
                    for rid in rev_ids:
                        try:
                            self._pending_reverts.add(int(rid))
                        except Exception:
                            pass
            triage_actions = res.get("triageActions")
            if isinstance(triage_actions, list) and triage_actions:
                self._enqueue_triage_actions(triage_actions)
        except Exception as exc:
            self.logger.debug("Report call warning: %s", exc)
        finally:
            self._report_lock.release()

    def run_Batch_or_Pilot_Session(self, max_jobs: int | None = None) -> int:
        """Run a synchronous or multi-threaded session until pilot_limit or queue empty."""
        serial = resolve_serial(self.cfg, log_cmd=True)
        if not serial:
            raise AdbError("Galaxy S23+ is not connected over USB")
        self.serial = serial
        self.connected = True

        run_recovery(self.cfg, self.journal, serial=serial)
        ping = content_call(serial, "ping")
        if not ping.get("ok") or not ping.get("storageManager"):
            raise SessionAbortError("grant All-files access to QuickPush")
        self.phone_enabled = bool(ping.get("enabled", True))
        if not self.phone_enabled:
            self.logger.info("Slimmer is toggled OFF on the phone; pausing session.")
            self.send_report("idle")
            return 0

        run_discovery(serial, self.cfg, self.journal)
        self._refresh_index_cache()

        processed = 0
        limit = max_jobs if max_jobs is not None else (self.cfg.pilot_limit if self.cfg.pilot_mode else 999999)

        while processed < limit and not _pilot_limit_reached(self.cfg, self.journal):
            ping = content_call(serial, "ping", log_cmd=False)
            self.phone_enabled = bool(ping.get("enabled", True))
            if not self.phone_enabled:
                self.logger.info("User toggled Slimmer OFF on phone; stopping session cleanly.")
                break

            if _pc_free_gb(self.cfg.archive_path) < self.cfg.pc_min_free_gb:
                self.add_alert("", f"PC archive drive free space < {self.cfg.pc_min_free_gb} GB")
                break

            # 1. If there is a VERIFIED job waiting to be pushed/swapped, finish it first
            vjob = self.journal.peek_oldest(("VERIFIED",))
            if vjob is not None:
                fin_stage = "pushing" if not self.cfg.swap_enabled else "swapping"
                fin_name = str(vjob["name"])
                self.set_progress(fin_stage, fin_name, 5, detail="starting")
                self.send_report("active")
                st = finish_job_on_phone(
                    serial,
                    self.cfg,
                    self.journal,
                    vjob,
                    progress_cb=lambda pct, det, s=fin_stage, n=fin_name: self.set_progress(s, n, pct, detail=det),
                )
                if st in ("PILOT_PUSHED", "DONE"):
                    processed += 1
                self.set_progress("idle", "", 0)
                self.send_report("active")
                continue

            # 2. If there is a PULLED job waiting to be encoded, encode + verify + finish it
            pjob = self.journal.claim_next(("PULLED",), "ENCODING")
            if pjob is not None:
                self.send_report("active")
                enc_st = self.encode_transplant_verify_one(pjob)
                if enc_st == "VERIFIED":
                    refreshed = self.journal.get_job(int(pjob["id"]))
                    if refreshed is not None:
                        fin_stage = "swapping" if self.cfg.swap_enabled else "pushing"
                        fin_name = str(refreshed["name"])
                        self.set_progress(fin_stage, fin_name, 5, detail="starting")
                        self.send_report("active")
                        fin_st = finish_job_on_phone(
                            serial,
                            self.cfg,
                            self.journal,
                            refreshed,
                            progress_cb=lambda pct, det, s=fin_stage, n=fin_name: self.set_progress(
                                s, n, pct, detail=det
                            ),
                        )
                        if fin_st in ("PILOT_PUSHED", "DONE"):
                            processed += 1
                self.set_progress("idle", "", 0)
                self.send_report("active")
                continue

            # 3. Claim next PENDING job -> PULLING -> PULLED
            job = self.journal.claim_next(("PENDING",), "PULLING")
            if job is None:
                break

            self.send_report("active")
            pull_st = self.pull_and_classify_one(job)
            if pull_st != "PULLED":
                continue

            # Immediately claim for ENCODING
            claimed_enc = self.journal.claim_next(("PULLED",), "ENCODING")
            if claimed_enc is None:
                continue
            self.send_report("active")
            enc_st = self.encode_transplant_verify_one(claimed_enc)
            if enc_st == "VERIFIED":
                refreshed = self.journal.get_job(int(claimed_enc["id"]))
                if refreshed is not None:
                    fin_stage = "swapping" if self.cfg.swap_enabled else "pushing"
                    fin_name = str(refreshed["name"])
                    self.set_progress(fin_stage, fin_name, 5, detail="starting")
                    self.send_report("active")
                    fin_st = finish_job_on_phone(
                        serial,
                        self.cfg,
                        self.journal,
                        refreshed,
                        progress_cb=lambda pct, det, s=fin_stage, n=fin_name: self.set_progress(
                            s, n, pct, detail=det
                        ),
                    )
                    if fin_st in ("PILOT_PUSHED", "DONE"):
                        processed += 1
            self.set_progress("idle", "", 0)
            self.send_report("active")

        if _pilot_limit_reached(self.cfg, self.journal):
            self.add_alert("", "Pilot complete — review DCIM/SlimmerPilot")
        self.set_progress("idle", "", 0)
        self.send_report("idle")
        return processed

    def _puller_worker(self) -> None:
        while not self._stop_event.is_set():
            if not self.connected or not self.phone_enabled or self.session_aborted_msg:
                time.sleep(2.0)
                continue
            if _pilot_limit_reached(self.cfg, self.journal):
                time.sleep(5.0)
                continue
            if self.journal.local_backlog_count() >= self.cfg.max_local_backlog:
                time.sleep(2.0)
                continue
            if _pc_free_gb(self.cfg.archive_path) < self.cfg.pc_min_free_gb:
                self.add_alert("", f"PC free space below {self.cfg.pc_min_free_gb} GB")
                time.sleep(10.0)
                continue

            job = self.journal.claim_next(("PENDING",), "PULLING")
            if job is None:
                time.sleep(3.0)
                continue
            try:
                self.pull_and_classify_one(job)
            except Exception as exc:
                self.logger.exception("Puller error on job #%s", job.get("id"))
                self.journal.transition(int(job["id"]), "PENDING", error=f"puller_exc:{exc}")
            finally:
                self.set_progress("idle", "", 0)

    def _encoder_worker(self) -> None:
        while not self._stop_event.is_set():
            if _pilot_limit_reached(self.cfg, self.journal):
                time.sleep(5.0)
                continue
            if _is_pause_process_running(self.cfg.pause_when_running):
                time.sleep(5.0)
                continue

            job = self.journal.claim_next(("PULLED",), "ENCODING")
            if job is None:
                time.sleep(2.0)
                continue
            try:
                self.encode_transplant_verify_one(job)
            except Exception:
                self.logger.exception("Encoder worker exception on job #%s", job.get("id"))
            finally:
                self.set_progress("idle", "", 0)

    def _finisher_worker(self) -> None:
        while not self._stop_event.is_set():
            serial = self.serial
            if not self.connected or not serial:
                time.sleep(2.0)
                continue

            # Process any user-requested reverts from the phone UI first
            rev_id: int | None = None
            with self._state_lock:
                if self._pending_reverts:
                    rev_id = next(iter(self._pending_reverts))
                    self._pending_reverts.discard(rev_id)

            if rev_id is not None:
                try:
                    rjob = self.journal.get_job(rev_id)
                    if rjob is not None and rjob.get("state") in ("DONE", "PILOT_PUSHED"):
                        rname = str(rjob["name"])
                        self.set_progress("reverting", rname, 5, detail="starting")
                        restore_job_from_archive(
                            serial,
                            self.cfg,
                            self.journal,
                            rev_id,
                            progress_cb=lambda pct, det, n=rname: self.set_progress(
                                "reverting", n, pct, detail=det
                            ),
                        )
                except Exception as exc:
                    self.logger.exception("Revert error on job #%d", rev_id)
                    self.add_alert(f"Job #{rev_id}", f"Revert failed: {exc}")
                finally:
                    self.set_progress("idle", "", 0)
                    if self._reporter_running:
                        with self._state_lock:
                            self._report_dirty = True
                            self._report_urgent = True
                        self._report_wakeup.set()
                    else:
                        self.send_report("active" if self.phone_enabled else "idle", non_blocking=True)
                continue

            if not self.phone_enabled or self.session_aborted_msg:
                time.sleep(2.0)
                continue

            job = self.journal.peek_oldest(("VERIFIED",))
            if job is None:
                time.sleep(2.0)
                continue

            try:
                fin_stage = "swapping" if self.cfg.swap_enabled else "pushing"
                fin_name = str(job["name"])
                self.set_progress(fin_stage, fin_name, 5, detail="starting")
                finish_job_on_phone(
                    serial,
                    self.cfg,
                    self.journal,
                    job,
                    progress_cb=lambda pct, det, s=fin_stage, n=fin_name: self.set_progress(
                        s, n, pct, detail=det
                    ),
                )
                if _pilot_limit_reached(self.cfg, self.journal):
                    self.add_alert("", "Pilot complete — review DCIM/SlimmerPilot")
            except SessionAbortError as exc:
                msg = str(exc)
                if msg == "paused_by_user_on_phone":
                    self.phone_enabled = False
                else:
                    self.session_aborted_msg = msg
                    self.add_alert("", msg)
                time.sleep(3.0)
            except Exception:
                self.logger.exception("Finisher error on job #%s", job.get("id"))
                time.sleep(3.0)
            finally:
                self.set_progress("idle", "", 0)

    def _triage_worker(self) -> None:
        while not self._stop_event.is_set():
            self._triage_event.wait(timeout=1.5)
            self._triage_event.clear()

            processed_any = False
            while not self._stop_event.is_set():
                act: dict[str, Any] | None = None
                with self._state_lock:
                    if self._pending_triage:
                        act = self._pending_triage.pop(0)
                if act is None:
                    break
                self._execute_triage_action(act)
                processed_any = True

            if processed_any and self.connected and self.serial:
                if self._reporter_running:
                    with self._state_lock:
                        self._report_dirty = True
                        self._report_urgent = True
                    self._report_wakeup.set()
                else:
                    active = (
                        self.phone_enabled
                        and not self.session_aborted_msg
                        and (
                            self.current_stage != "idle"
                            or self.journal.local_backlog_count() > 0
                        )
                    )
                    self.send_report("active" if active else "idle", non_blocking=True)

    def _reporter_worker(self) -> None:
        self._reporter_running = True
        try:
            while not self._stop_event.is_set():
                woke = self._report_wakeup.wait(timeout=3.0)
                self._report_wakeup.clear()
                if not self.connected or not self.serial:
                    continue
                with self._state_lock:
                    dirty = self._report_dirty
                    urgent = self._report_urgent
                    has_active_jobs = bool(self.worker_progress)
                    last_ts = self._last_report_ts
                if woke and dirty and not urgent and has_active_jobs:
                    elapsed = time.time() - last_ts
                    if elapsed < 1.2:
                        self._report_wakeup.wait(timeout=max(0.05, 1.2 - elapsed))
                        self._report_wakeup.clear()
                        if not self.connected or not self.serial:
                            continue
                with self._state_lock:
                    self._report_dirty = False
                    self._report_urgent = False
                    active = (
                        self.phone_enabled
                        and not self.session_aborted_msg
                        and (
                            self.current_stage != "idle"
                            or self.journal.local_backlog_count() > 0
                        )
                    )
                self.send_report("active" if active else "idle", non_blocking=False)
        finally:
            self._reporter_running = False

    def run_service_forever(self) -> int:
        """Main background service loop (§13)."""
        self.cfg.work_path.mkdir(parents=True, exist_ok=True)
        if self.cfg.cq_ladder:
            self.logger.info(
                "Encode profile %s: ladder start CQ %d (step %d, %d..%d), HDR CQ %d, cap %d Mbps, "
                "VMAF avg>=%.0f worst_1s>=%.0f sub=%d (see slimmer/CHANGES.md)",
                self.cfg.encode_profile, self.cfg.cq_sdr, self.cfg.cq_step, self.cfg.cq_min, self.cfg.cq_max,
                self.cfg.cq_hdr, self.cfg.maxrate_mbps, self.cfg.vmaf_gate_sdr, self.cfg.vmaf_gate_worst,
                self.cfg.vmaf_subsample,
            )
        else:
            self.logger.info(
                "Encode profile %s: fixed CQ %d (HDR CQ %d, ladder=off), cap %d Mbps, "
                "VMAF avg>=%.0f worst_1s>=%.0f sub=%d (see slimmer/CHANGES.md)",
                self.cfg.encode_profile, self.cfg.cq_sdr, self.cfg.cq_hdr, self.cfg.maxrate_mbps,
                self.cfg.vmaf_gate_sdr, self.cfg.vmaf_gate_worst, self.cfg.vmaf_subsample,
            )
        lock_fp = open(self.cfg.lock_path, "a+b")
        try:
            lock_fp.seek(0)
            msvcrt.locking(lock_fp.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            self.logger.info("Another slimmer service instance holds %s; exiting.", self.cfg.lock_path)
            return 0

        self.logger.info("Slimmer service started (PID=%d)", os.getpid())
        run_recovery(self.cfg, self.journal, serial=None)

        # Start persistent worker threads
        threading.Thread(target=self._puller_worker, name="Puller", daemon=True).start()
        for i in range(self.cfg.parallel_encodes):
            threading.Thread(target=self._encoder_worker, name=f"Encoder-{i+1}", daemon=True).start()
        threading.Thread(target=self._finisher_worker, name="Finisher", daemon=True).start()
        threading.Thread(target=self._triage_worker, name="Triage", daemon=True).start()
        threading.Thread(target=self._reporter_worker, name="Reporter", daemon=True).start()

        last_discovery_ts = 0.0
        try:
            while not self._stop_event.is_set():
                try:
                    try:
                        self.cfg = load_config()
                    except Exception:
                        pass

                    serial = resolve_serial(self.cfg, log_cmd=False)
                    if serial and not self.connected:
                        # Phone just connected!
                        self.logger.info("Phone connected: %s", serial)
                        self.serial = serial
                        self.connected = True
                        self.session_aborted_msg = None
                        try:
                            run_recovery(self.cfg, self.journal, serial=serial, phone_only=True)
                            ping = content_call(serial, "ping")
                            self.phone_enabled = bool(ping.get("enabled", True))
                            if not ping.get("storageManager"):
                                self.session_aborted_msg = "grant All-files access to QuickPush"
                                self.add_alert("", self.session_aborted_msg)
                            else:
                                run_discovery(serial, self.cfg, self.journal)
                                self._refresh_index_cache()
                                last_discovery_ts = time.time()
                            self.send_report("active" if self.phone_enabled else "idle")
                        except Exception as exc:
                            self.logger.warning("Session initialization error: %s", exc)
                    elif not serial and self.connected:
                        # Phone disconnected!
                        self.logger.info("Phone disconnected.")
                        self.connected = False
                        self.serial = None
                    elif serial and self.connected:
                        # Periodically re-check discovery every 10 minutes
                        if self.phone_enabled and (time.time() - last_discovery_ts >= 600.0):
                            try:
                                run_discovery(serial, self.cfg, self.journal)
                                self._refresh_index_cache()
                                last_discovery_ts = time.time()
                            except Exception as exc:
                                self.logger.warning("Periodic discovery error: %s", exc)
                except Exception as exc:
                    self.logger.warning("Service loop poll error: %s", exc)

                time.sleep(5.0)
        finally:
            try:
                lock_fp.seek(0)
                msvcrt.locking(lock_fp.fileno(), msvcrt.LK_UNLCK, 1)
                lock_fp.close()
            except Exception:
                pass
        return 0
