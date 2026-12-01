"""All 9 verification checks (§10) for Gallery Slimmer."""
from __future__ import annotations

import dataclasses
import hashlib
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from .config import SlimmerConfig
from .encode import FFMPEG_PATH, run_ffmpeg_monitored
from .log import get_logger
from .mp4meta import diff as meta_diff
from .probe import VideoProbeInfo, count_packets, probe_video

CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000

# Serialize CPU-heavy libvmaf runs across parallel encoders so GPU encoding keeps running
# without two 8+ thread VMAF instances thrashing CPU cores against each other.
_VMAF_LOCK = threading.Lock()
_VMAF_THREADS = min(12, max(8, (os.cpu_count() or 8) - 2))


@dataclasses.dataclass
class VerificationResult:
    passed: bool
    outcome_state: str  # 'VERIFIED' | 'NEEDS_REVIEW' | 'KEEP_ORIGINAL'
    reason: str
    vmaf: float | None
    out_size: int
    out_sha256: str
    vmaf_worst: float | None = None  # weakest 1-second window (cq40-ladder profile)


def compute_sha256(
    path: Path,
    *,
    progress_cb: Callable[[int], None] | None = None,
    pct_start: int = 0,
    pct_end: int = 100,
) -> str:
    h = hashlib.sha256()
    total = path.stat().st_size if progress_cb is not None else 0
    done = 0
    last_cb = 0.0
    last_pct = -1
    span = max(0, pct_end - pct_start)
    with open(path, "rb") as fp:
        while True:
            buf = fp.read(4 * 1024 * 1024)
            if not buf:
                break
            h.update(buf)
            if progress_cb is not None and total > 0:
                done += len(buf)
                now = time.perf_counter()
                if now - last_cb >= 1.0 or done >= total:
                    pct = pct_start + int(round(min(1.0, done / total) * span))
                    pct = max(pct_start, min(pct_end, pct))
                    if pct != last_pct:
                        progress_cb(pct)
                        last_pct = pct
                    last_cb = now
    return h.hexdigest().lower()


def copy_verified(
    src: Path,
    part: Path,
    dest: Path,
    expected_sha256: str,
    *,
    progress_cb: Callable[[int], None] | None = None,
    pct_start: int = 0,
    pct_end: int = 100,
) -> None:
    """Copy `src` to `part`, force it to disk, re-hash it, then rename it to `dest`.

    Raises `OSError` (and removes `part`) if the copy doesn't hash to `expected_sha256`,
    so a bad backup is never put in place.
    """
    import shutil

    span = max(0, pct_end - pct_start)
    mid_pct = pct_start + (span // 2)
    total = src.stat().st_size if progress_cb is not None else 0
    copied = 0
    last_cb = 0.0
    last_pct = -1

    with open(src, "rb") as rfp, open(part, "wb") as wfp:
        while True:
            buf = rfp.read(4 * 1024 * 1024)
            if not buf:
                break
            wfp.write(buf)
            if progress_cb is not None and total > 0:
                copied += len(buf)
                now = time.perf_counter()
                if now - last_cb >= 1.0 or copied >= total:
                    pct = pct_start + int(round(min(1.0, copied / total) * (mid_pct - pct_start)))
                    if pct != last_pct:
                        progress_cb(pct)
                        last_pct = pct
                    last_cb = now
        wfp.flush()
        os.fsync(wfp.fileno())
    shutil.copystat(src, part)

    got = compute_sha256(
        part,
        progress_cb=progress_cb,
        pct_start=mid_pct,
        pct_end=pct_end,
    )
    if got != expected_sha256.lower():
        part.unlink(missing_ok=True)
        raise OSError(f"archive_sha256_mismatch:{got}_vs_{expected_sha256.lower()}")
    part.replace(dest)


def run_full_cuda_decode(
    final_path: Path,
    timeout: float = 1800.0,
    *,
    src_probe: VideoProbeInfo | None = None,
    progress_cb: Callable[[int], None] | None = None,
    pct_start: int = 20,
    pct_end: int = 45,
) -> tuple[bool, str]:
    logger = get_logger()
    cmd = [
        FFMPEG_PATH,
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-stats_period",
        "1",
        "-progress",
        "pipe:1",
        "-hwaccel",
        "cuda",
        "-i",
        str(final_path),
        "-map",
        "0",
        "-enc_time_base",
        "1/90000",
        "-fps_mode",
        "passthrough",
        "-f",
        "null",
        "-",
    ]
    total_frames = src_probe.nb_frames if src_probe is not None else 0
    total_us = (src_probe.video_duration_s * 1_000_000.0) if src_probe is not None else 0.0
    if progress_cb is not None:
        progress_cb(pct_start)
    rc, stderr, dt = run_ffmpeg_monitored(
        cmd,
        total_frames=total_frames,
        total_us=total_us,
        pct_start=pct_start,
        pct_end=pct_end,
        progress_cb=progress_cb,
        timeout=timeout,
        min_interval_s=1.5,
    )
    logger.debug("FULL DECODE [rc=%d, %.2fs]: %s | stderr=%r", rc, dt, final_path.name, stderr)
    if rc != 0 or stderr:
        return False, f"decode_error(rc={rc}): {stderr[:200]}"
    return True, ""


def compute_sampled_vmaf(
    src_path: Path,
    final_path: Path,
    duration_s: float,
    progress_cb: Callable[[int], None] | None = None,
    *,
    is_4k: bool = True,
) -> float:
    """Compute mean VMAF across 3 segments of up to 4 s at 10%, 50%, 85% of duration (§10.7)."""
    logger = get_logger()
    vmaf_model = "vmaf_4k_v0.6.1" if is_4k else "vmaf_v0.6.1"
    seg_len = min(4.0, max(1.0, duration_s * 0.25))
    if duration_s <= 5.0:
        offsets = [0.0]
        seg_len = duration_s
    else:
        offsets = [
            max(0.0, min(duration_s - seg_len, duration_s * 0.10)),
            max(0.0, min(duration_s - seg_len, duration_s * 0.50)),
            max(0.0, min(duration_s - seg_len, duration_s * 0.85)),
        ]

    scores: list[float] = []
    flags = (CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS) if os.name == "nt" else 0

    for idx, ss in enumerate(offsets):
        if progress_cb is not None:
            progress_cb(60 + int((idx / max(len(offsets), 1)) * 35))
        cmd = [
            FFMPEG_PATH,
            "-hide_banner",
            "-nostdin",
            "-noautorotate",
            "-hwaccel",
            "cuda",
            "-ss",
            f"{ss:.3f}",
            "-t",
            f"{seg_len:.3f}",
            "-i",
            str(final_path),
            "-noautorotate",
            "-hwaccel",
            "cuda",
            "-ss",
            f"{ss:.3f}",
            "-t",
            f"{seg_len:.3f}",
            "-i",
            str(src_path),
            "-lavfi",
            "[0:v]settb=AVTB,setparams=range=tv[dist];"
            "[1:v]settb=AVTB,setparams=range=tv[ref];"
            f"[dist][ref]libvmaf=model=version={vmaf_model}:n_threads=4:n_subsample=5:ts_sync_mode=nearest:shortest=1",
            "-f",
            "null",
            "-",
        ]
        t0 = time.perf_counter()
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600.0,
            creationflags=flags,
        )
        dt = time.perf_counter() - t0
        combined = (proc.stderr or "") + "\n" + (proc.stdout or "")
        m = re.search(r"VMAF score:\s*([0-9]+(?:\.[0-9]+)?)", combined)
        if proc.returncode != 0 or not m:
            logger.warning("VMAF segment at ss=%.2fs failed (rc=%d, %.2fs): %s", ss, proc.returncode, dt, combined[-300:])
            raise RuntimeError(f"vmaf_failed_at_{ss:.1f}s")
        score = float(m.group(1))
        logger.debug("VMAF segment ss=%.2fs (%.1fs) -> %.2f (in %.2fs)", ss, seg_len, score, dt)
        scores.append(score)

    mean_vmaf = sum(scores) / len(scores)
    logger.info("VMAF %s: segments=%s -> mean=%.2f", final_path.name, [round(s, 2) for s in scores], mean_vmaf)
    return mean_vmaf


def compute_full_vmaf(
    src_path: Path,
    final_path: Path,
    fps: float,
    cfg: SlimmerConfig,
    progress_cb: Callable[[int], None] | None = None,
    *,
    is_4k: bool = True,
    src_probe: VideoProbeInfo | None = None,
    detail_cb: Callable[[str], None] | None = None,
) -> tuple[float, float]:
    """VMAF over the whole clip (every `cfg.vmaf_subsample`-th frame).

    Returns `(mean, worst_1s)`: the average and the weakest one-second stretch, so a short
    ugly section can't hide behind a good average. Replaced the 3-window spot check
    (compute_sampled_vmaf) with the cq40-ladder profile.
    """
    import json

    logger = get_logger()
    vmaf_model = "vmaf_4k_v0.6.1" if is_4k else "vmaf_v0.6.1"
    sub = max(1, int(cfg.vmaf_subsample))
    log_name = f"vmaf_{final_path.stem}.json"  # relative to cwd: no Windows-path escaping in the filter
    log_path = final_path.parent / log_name
    log_path.unlink(missing_ok=True)
    cmd = [
        FFMPEG_PATH, "-hide_banner", "-nostdin",
        "-loglevel", "warning", "-stats_period", "1", "-progress", "pipe:1",
        "-noautorotate", "-hwaccel", "cuda", "-i", str(final_path),
        "-noautorotate", "-hwaccel", "cuda", "-i", str(src_path),
        "-lavfi",
        "[0:v]settb=AVTB,setparams=range=tv[dist];[1:v]settb=AVTB,setparams=range=tv[ref];"
        f"[dist][ref]libvmaf=model=version={vmaf_model}:n_threads={_VMAF_THREADS}:n_subsample={sub}:"
        f"ts_sync_mode=nearest:shortest=1:log_fmt=json:log_path={log_name}",
        "-f", "null", "-",
    ]
    total_frames = src_probe.nb_frames if src_probe is not None else 0
    total_us = (src_probe.video_duration_s * 1_000_000.0) if src_probe is not None else 0.0
    if _VMAF_LOCK.locked():
        if detail_cb is not None:
            detail_cb("VMAF queued")
        if progress_cb is not None:
            progress_cb(55)
    with _VMAF_LOCK:
        if detail_cb is not None:
            detail_cb("VMAF")
        if progress_cb is not None:
            progress_cb(60)
        rc, stderr_text, dt = run_ffmpeg_monitored(
            cmd,
            total_frames=total_frames,
            total_us=total_us,
            pct_start=60,
            pct_end=95,
            progress_cb=progress_cb,
            timeout=7200.0,
            cwd=str(final_path.parent),
            min_interval_s=1.5,
        )
    try:
        if rc != 0 or not log_path.exists():
            raise RuntimeError(f"vmaf_failed: {stderr_text[-300:]}")
        frames = [float(f["metrics"]["vmaf"]) for f in json.loads(log_path.read_text(encoding="utf-8"))["frames"]]
    finally:
        log_path.unlink(missing_ok=True)
    if not frames:
        raise RuntimeError("vmaf_no_frames")
    per_window = max(1, round(max(fps, 1.0) / sub))  # scored frames per second
    windows = [
        sum(frames[i:i + per_window]) / per_window for i in range(0, len(frames) - per_window + 1, per_window)
    ] or [sum(frames) / len(frames)]
    mean_vmaf = sum(frames) / len(frames)
    worst = min(windows)
    if progress_cb is not None:
        progress_cb(95)
    logger.info(
        "VMAF %s: mean=%.2f worst_1s=%.2f (%d frames, sub=%d, %.0fs)",
        final_path.name, mean_vmaf, worst, len(frames), sub, dt,
    )
    return mean_vmaf, worst


def verify_encoded_file(
    src_path: Path,
    final_path: Path,
    cfg: SlimmerConfig,
    *,
    src_probe: VideoProbeInfo | None = None,
    exif_diff_out: Path | None = None,
    progress_cb: Callable[[int], None] | None = None,
    detail_cb: Callable[[str], None] | None = None,
    allow_low_vmaf: bool = False,
    allow_low_saving: bool = False,
    skip_vmaf: bool = False,
    skip_decode: bool = False,
) -> VerificationResult:
    """Run all 9 verification checks (§10) on `final_path` against `src_path`."""
    logger = get_logger()
    src_size = src_path.stat().st_size
    out_size = final_path.stat().st_size if final_path.exists() else 0
    if detail_cb is not None:
        detail_cb("structure")
    if progress_cb is not None:
        progress_cb(10)

    try:
        p_src = src_probe or probe_video(src_path, check_hdr10plus=True)
        p_out = probe_video(final_path, check_hdr10plus=False)
    except Exception as exc:
        return VerificationResult(False, "NEEDS_REVIEW", f"probe_failed:{exc}", None, out_size, "")

    # 1. Structure check
    if p_out.other_streams:
        return VerificationResult(False, "NEEDS_REVIEW", "extra_streams_present", None, out_size, "")
    if p_out.codec_name != "av1":
        return VerificationResult(False, "NEEDS_REVIEW", f"bad_codec:{p_out.codec_name}", None, out_size, "")
    if (p_out.width, p_out.height) != (p_src.width, p_src.height):
        return VerificationResult(
            False,
            "NEEDS_REVIEW",
            f"dim_mismatch:{p_out.width}x{p_out.height}_vs_{p_src.width}x{p_src.height}",
            None,
            out_size,
            "",
        )
    if not p_out.is_10bit:
        return VerificationResult(False, "NEEDS_REVIEW", f"not_10bit:{p_out.pix_fmt}", None, out_size, "")

    if (p_src.audio_stream is None) != (p_out.audio_stream is None):
        return VerificationResult(False, "NEEDS_REVIEW", "audio_stream_presence_mismatch", None, out_size, "")
    if p_src.audio_stream is not None and p_out.audio_stream is not None:
        for akey in ("codec_name", "sample_rate", "channels"):
            if p_src.audio_stream.get(akey) != p_out.audio_stream.get(akey):
                return VerificationResult(
                    False,
                    "NEEDS_REVIEW",
                    f"audio_{akey}_mismatch:{p_out.audio_stream.get(akey)}_vs_{p_src.audio_stream.get(akey)}",
                    None,
                    out_size,
                    "",
                )

    # 2. Packet count check (exact for video and audio)
    v_pkts_src = count_packets(src_path, "v:0")
    v_pkts_out = count_packets(final_path, "v:0")
    if v_pkts_src != v_pkts_out or v_pkts_out <= 0:
        return VerificationResult(
            False,
            "NEEDS_REVIEW",
            f"video_packet_count_mismatch:{v_pkts_out}_vs_{v_pkts_src}",
            None,
            out_size,
            "",
        )

    if p_src.audio_stream is not None:
        a_pkts_src = count_packets(src_path, "a:0")
        a_pkts_out = count_packets(final_path, "a:0")
        if a_pkts_src != a_pkts_out:
            return VerificationResult(
                False,
                "NEEDS_REVIEW",
                f"audio_packet_count_mismatch:{a_pkts_out}_vs_{a_pkts_src}",
                None,
                out_size,
                "",
            )

    # 3. Duration check: video stream <= 1 frame + 20 ms; format <= 50 ms
    one_frame_s = 1.0 / max(p_src.fps, 1.0)
    v_dur_diff = abs(p_out.video_duration_s - p_src.video_duration_s)
    if v_dur_diff > (one_frame_s + 0.020):
        return VerificationResult(
            False,
            "NEEDS_REVIEW",
            f"video_duration_diff:{v_dur_diff * 1000:.1f}ms",
            None,
            out_size,
            "",
        )

    f_dur_diff = abs(p_out.format_duration_s - p_src.format_duration_s)
    if f_dur_diff > 0.050:
        return VerificationResult(
            False,
            "NEEDS_REVIEW",
            f"format_duration_diff:{f_dur_diff * 1000:.1f}ms",
            None,
            out_size,
            "",
        )

    # 4. Full CUDA decode check (skipped during intermediate ladder tries; run once on the picked winner)
    if not skip_decode:
        if detail_cb is not None:
            detail_cb("decode")
        dec_ok, dec_err = run_full_cuda_decode(
            final_path,
            src_probe=p_src,
            progress_cb=progress_cb,
            pct_start=20,
            pct_end=45,
        )
        if not dec_ok:
            return VerificationResult(False, "NEEDS_REVIEW", dec_err, None, out_size, "")

    # 5. Color tags check
    if detail_cb is not None:
        detail_cb("metadata")
    if progress_cb is not None:
        progress_cb(50)
    for cattr in ("color_primaries", "color_transfer", "color_space", "color_range"):
        val_src = getattr(p_src, cattr)
        val_out = getattr(p_out, cattr)
        if val_src != val_out:
            return VerificationResult(
                False,
                "NEEDS_REVIEW",
                f"color_mismatch_{cattr}:{val_out}_vs_{val_src}",
                None,
                out_size,
                "",
            )

    # 6. Metadata diff check
    mdiffs = meta_diff(src_path, final_path, exif_diff_out=exif_diff_out)
    if mdiffs:
        return VerificationResult(
            False,
            "NEEDS_REVIEW",
            f"metadata_diff:{'; '.join(mdiffs[:3])}",
            None,
            out_size,
            "",
        )

    # 7. Whole-clip VMAF (gating for SDR, skipped for HDR): average AND weakest second must pass
    vmaf_score: float | None = None
    vmaf_worst: float | None = None
    if not skip_vmaf:
        try:
            is_4k_res = max(p_src.width, p_src.height) >= 2560
            vmaf_score, vmaf_worst = compute_full_vmaf(
                src_path,
                final_path,
                p_src.fps,
                cfg,
                progress_cb=progress_cb,
                is_4k=is_4k_res,
                src_probe=p_src,
                detail_cb=detail_cb,
            )
        except Exception as exc:
            if p_src.hdr == "sdr" and not allow_low_vmaf:
                return VerificationResult(False, "NEEDS_REVIEW", f"vmaf_error:{exc}", None, out_size, "")
            logger.warning("VMAF calculation warning (non-gating): %s", exc)
            vmaf_score = None

        if (
            not allow_low_vmaf
            and p_src.hdr == "sdr"
            and vmaf_score is not None
            and (vmaf_score < cfg.vmaf_gate_sdr or (vmaf_worst is not None and vmaf_worst < cfg.vmaf_gate_worst))
        ):
            return VerificationResult(
                False,
                "NEEDS_REVIEW",
                "low_vmaf:"
                + " ".join(
                    part
                    for part in (
                        f"{vmaf_score:.2f}<{cfg.vmaf_gate_sdr}" if vmaf_score < cfg.vmaf_gate_sdr else "",
                        f"worst_1s={vmaf_worst:.2f}<{cfg.vmaf_gate_worst}"
                        if vmaf_worst is not None and vmaf_worst < cfg.vmaf_gate_worst
                        else "",
                    )
                    if part
                ),
                vmaf_score,
                out_size,
                "",
                vmaf_worst,
            )

    # 8. Saving ratio check
    if not allow_low_saving:
        max_allowed_size = int(src_size * (1.0 - cfg.min_saving_ratio))
        if out_size > max_allowed_size:
            saving_pct = (1.0 - (out_size / max(src_size, 1))) * 100.0
            return VerificationResult(
                False,
                "KEEP_ORIGINAL",
                f"saving_below_min:{saving_pct:.1f}%",
                vmaf_score,
                out_size,
                "",
                vmaf_worst,
            )

    # 9. Compute SHA-256
    if detail_cb is not None:
        detail_cb("checksum")
    out_sha256 = compute_sha256(
        final_path,
        progress_cb=progress_cb,
        pct_start=96,
        pct_end=99,
    )
    return VerificationResult(True, "VERIFIED", "ok", vmaf_score, out_size, out_sha256, vmaf_worst)
