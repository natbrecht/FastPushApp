"""FFmpeg av1_nvenc command builder, runner, and progress parser (§8)."""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .config import SlimmerConfig
from .log import get_logger
from .probe import VideoProbeInfo

CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000


def find_ffmpeg() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


FFMPEG_PATH = find_ffmpeg()


class EncodeError(RuntimeError):
    """Raised when ffmpeg encoding fails."""


def run_ffmpeg_monitored(
    cmd: list[str],
    *,
    total_frames: int = 0,
    total_us: float = 0.0,
    pct_start: int = 0,
    pct_end: int = 100,
    progress_cb: Callable[[int], None] | None = None,
    timeout: float | None = None,
    cwd: str | None = None,
    min_interval_s: float = 1.5,
) -> tuple[int, str, float]:
    """Run an ffmpeg command with `-progress pipe:1`, draining stderr safely and emitting mapped percentages."""
    flags = (CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS) if os.name == "nt" else 0
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=flags,
        cwd=cwd,
    )
    assert proc.stdout is not None
    assert proc.stderr is not None

    stderr_chunks: list[str] = []

    def _drain_stderr() -> None:
        try:
            for line in proc.stderr:  # type: ignore[union-attr]
                stderr_chunks.append(line)
        except Exception:
            pass

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()

    timed_out = threading.Event()
    timer: threading.Timer | None = None
    if timeout is not None and timeout > 0:
        def _on_timeout() -> None:
            timed_out.set()
            try:
                proc.kill()
            except Exception:
                pass

        timer = threading.Timer(timeout, _on_timeout)
        timer.daemon = True
        timer.start()

    last_cb_time = 0.0
    last_pct = -1
    cur_frame = 0
    cur_time_us = 0
    span = max(0, pct_end - pct_start)

    try:
        with proc.stdout:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line or "=" not in line or line.startswith("["):
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip()
                if k == "frame":
                    try:
                        cur_frame = int(v)
                    except ValueError:
                        pass
                elif k == "out_time_us":
                    try:
                        cur_time_us = int(v)
                    except ValueError:
                        pass
                elif k == "progress" and progress_cb is not None:
                    now = time.perf_counter()
                    if v == "end":
                        pct = pct_end
                        if pct != last_pct:
                            progress_cb(pct)
                            last_pct = pct
                            last_cb_time = now
                    elif now - last_cb_time >= min_interval_s:
                        if total_frames > 0 and cur_frame > 0 and total_us <= 0:
                            frac = cur_frame / total_frames
                        elif total_us > 0 and cur_time_us > 0:
                            frac = cur_time_us / total_us
                        elif total_frames > 0 and cur_frame > 0:
                            frac = cur_frame / total_frames
                        else:
                            frac = 0.0
                        frac = max(0.0, min(1.0, frac))
                        max_running = max(pct_start, pct_end - 1) if pct_end > pct_start else pct_end
                        pct = pct_start + int(round(frac * span))
                        pct = max(pct_start, min(max_running, pct))
                        if pct != last_pct:
                            progress_cb(pct)
                            last_pct = pct
                        last_cb_time = now
        rc = proc.wait()
        err_thread.join(timeout=5.0)
    finally:
        if timer is not None:
            timer.cancel()

    dt = time.perf_counter() - t0
    if timed_out.is_set():
        raise subprocess.TimeoutExpired(cmd, timeout or 0.0)
    return rc, "".join(stderr_chunks).strip(), dt


def build_ffmpeg_command(
    src_path: Path,
    out_part_path: Path,
    pinfo: VideoProbeInfo,
    cfg: SlimmerConfig,
    *,
    cq_override: int | None = None,
    split_mode_override: str | None = None,
) -> list[str]:
    base_cq = cfg.cq_hdr if pinfo.hdr != "sdr" else cfg.cq_sdr
    if max(pinfo.width, pinfo.height) < 2560:
        base_cq = max(18, base_cq - 6)
    cq = cq_override if cq_override is not None else base_cq
    split_mode = str(split_mode_override if split_mode_override is not None else cfg.split_encode_mode)
    maxrate = int(cfg.maxrate_mbps)
    bufsize = 2 * maxrate
    setparams_filter = (
        f"setparams=range={pinfo.color_range}:"
        f"color_primaries={pinfo.color_primaries}:"
        f"color_trc={pinfo.color_transfer}:"
        f"colorspace={pinfo.color_space}"
    )

    cmd = [
        FFMPEG_PATH,
        "-hide_banner",
        "-nostdin",
        "-y",
        "-loglevel",
        "warning",
        "-stats_period",
        "1",
        "-progress",
        "pipe:1",
        "-noautorotate",
        "-hwaccel",
        "cuda",
        "-hwaccel_output_format",
        "cuda",
        "-extra_hw_frames",
        "8",
        "-i",
        str(src_path),
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-map_metadata",
        "0",
        "-map_chapters",
        "-1",
        "-vf",
        setparams_filter,
        "-c:v",
        "av1_nvenc",
        "-preset",
        "p7",
        "-tune",
        cfg.tune,
        "-rc",
        "vbr",
        "-cq",
        str(cq),
        "-b:v",
        "0",
        "-maxrate",
        f"{maxrate}M",
        "-bufsize",
        f"{bufsize}M",
        "-multipass",
        "fullres",
        "-rc-lookahead",
        str(cfg.rc_lookahead),
        "-lookahead_level",
        str(cfg.lookahead_level),
        "-spatial-aq",
        "1",
        "-temporal-aq",
        "1",
        "-b_ref_mode",
        cfg.b_ref_mode,
        "-g",
        str(cfg.gop_frames),
        "-split_encode_mode",
        split_mode,
    ]

    if not pinfo.is_10bit:
        cmd.extend(["-highbitdepth", "1"])

    cmd.extend(
        [
            "-color_primaries",
            pinfo.color_primaries,
            "-color_trc",
            pinfo.color_transfer,
            "-colorspace",
            pinfo.color_space,
            "-color_range",
            pinfo.color_range,
            "-fps_mode",
            "passthrough",
            "-video_track_timescale",
            str(pinfo.timescale),
            "-c:a",
            "copy",
            "-movflags",
            "+use_metadata_tags",
            "-f",
            "mp4",
            str(out_part_path),
        ]
    )
    return cmd


def run_encode(
    src_path: Path,
    out_path: Path,
    pinfo: VideoProbeInfo,
    cfg: SlimmerConfig,
    *,
    cq_override: int | None = None,
    split_mode_override: str | None = None,
    progress_cb: Callable[[int], None] | None = None,
) -> float:
    """Run `av1_nvenc` encode to `out_path.part` then rename to `out_path`. Returns elapsed seconds."""
    logger = get_logger()
    if pinfo.other_streams:
        raise EncodeError("unexpected_tracks")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = out_path.with_name(out_path.name + ".part")
    if part_path.exists():
        part_path.unlink()

    cmd = build_ffmpeg_command(
        src_path,
        part_path,
        pinfo,
        cfg,
        cq_override=cq_override,
        split_mode_override=split_mode_override,
    )
    logger.info("ENCODE START: %s", " ".join(cmd))

    total_frames = max(pinfo.nb_frames, 1)
    total_us = max(pinfo.video_duration_s * 1_000_000.0, 1.0)

    try:
        rc, stderr_text, dt = run_ffmpeg_monitored(
            cmd,
            total_frames=total_frames,
            total_us=total_us,
            pct_start=0,
            pct_end=100,
            progress_cb=progress_cb,
            min_interval_s=1.5,
        )
        if rc != 0:
            part_path.unlink(missing_ok=True)
            err_lines = [ln for ln in stderr_text.splitlines() if ln.strip()]
            err_msg = "; ".join(err_lines[-5:]) if err_lines else f"exit code {rc}"
            logger.error("ENCODE FAILED [rc=%d, %.2fs]: %s", rc, dt, err_msg)
            raise EncodeError(f"ffmpeg encode failed (rc={rc}): {err_msg}")

        if not part_path.exists() or part_path.stat().st_size == 0:
            part_path.unlink(missing_ok=True)
            raise EncodeError("ffmpeg exited 0 but output file is missing or empty")

        if out_path.exists():
            out_path.unlink()
        part_path.replace(out_path)
        logger.info(
            "ENCODE DONE [%.2fs, %.1f fps]: %s (%d -> %d bytes)",
            dt,
            pinfo.nb_frames / max(dt, 0.001),
            out_path.name,
            src_path.stat().st_size,
            out_path.stat().st_size,
        )
        return dt
    except Exception:
        part_path.unlink(missing_ok=True)
        raise
