"""Visual side-by-side preview generation and phone sync for Triage."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from .adbio import adb_push, adb_shell, content_call, shell_quote
from .config import SlimmerConfig
from .encode import FFMPEG_PATH
from .log import get_logger
from .probe import VideoProbeInfo, probe_video

CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
PHONE_PREVIEWS_DIR = "/storage/emulated/0/.quickpush_slimmer/previews"


class PreviewError(RuntimeError):
    """Raised when visual preview generation fails."""


def preview_dir_for_job(cfg: SlimmerConfig, job_id: int) -> Path:
    return cfg.work_path / str(job_id) / "preview"


def _effective_display_dims(pinfo: VideoProbeInfo) -> tuple[int, int]:
    rot = abs(pinfo.rotation_deg) % 180
    if rot == 90:
        return pinfo.height, pinfo.width
    return pinfo.width, pinfo.height


def pick_preview_timestamps(duration_s: float) -> list[float]:
    if duration_s <= 0.5:
        return [0.0]
    if duration_s <= 2.0:
        return [round(max(0.0, duration_s * 0.5), 3)]
    if duration_s <= 5.0:
        raw = [duration_s * 0.2, duration_s * 0.5, duration_s * 0.8]
    else:
        raw = [duration_s * 0.10, duration_s * 0.50, duration_s * 0.85]
    max_t = max(0.0, duration_s - 0.25)
    return [round(max(0.0, min(max_t, t)), 3) for t in raw]


def _fmt_mmss(sec: float) -> str:
    total = max(0, int(round(sec)))
    return f"{total // 60}:{total % 60:02d}"


def _hdr_tonemap_chain() -> str:
    return (
        "zscale=t=linear:npl=100,format=gbrpf32le,"
        "zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
        "zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
    )


def _find_drawtext_font_opt() -> str:
    for candidate in (
        Path(r"C:\Windows\Fonts\segoeui.ttf"),
        Path(r"C:\Windows\Fonts\arial.ttf"),
        Path(r"C:\Windows\Fonts\consola.ttf"),
    ):
        if candidate.exists():
            escaped = str(candidate).replace("\\", "/").replace(":", "\\:")
            return f"fontfile='{escaped}':"
    return ""


def _run_ffmpeg(cmd: list[str], timeout: float = 120.0) -> None:
    flags = (CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS) if os.name == "nt" else 0
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=flags,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise PreviewError(err[-400:])


def _extract_frame(
    media_path: Path,
    timestamp_s: float,
    out_jpg: Path,
    *,
    is_hdr: bool,
) -> None:
    vf = _hdr_tonemap_chain() if is_hdr else "scale=trunc(iw/2)*2:trunc(ih/2)*2"
    cmd = [
        FFMPEG_PATH,
        "-hide_banner",
        "-nostdin",
        "-y",
        "-loglevel",
        "error",
        "-ss",
        f"{timestamp_s:.3f}",
        "-i",
        str(media_path),
        "-frames:v",
        "1",
        "-vf",
        vf,
        "-q:v",
        "2",
        str(out_jpg),
    ]
    _run_ffmpeg(cmd, timeout=90.0)


def _build_split_clip(
    src_path: Path,
    enc_path: Path,
    out_mp4: Path,
    *,
    start_s: float,
    clip_dur_s: float,
    disp_w: int,
    disp_h: int,
    is_hdr: bool,
    cq: int | None,
) -> None:
    is_portrait = disp_h > disp_w
    tone = (_hdr_tonemap_chain() + ",") if is_hdr else ""
    font_opt = _find_drawtext_font_opt()
    enc_label = f"AV1 CQ {cq}" if cq is not None else "ENCODED"

    if is_portrait:
        scale_expr = "scale=540:-2"
        stack_filter = "hstack=inputs=2"
        font_sz = 22
    else:
        scale_expr = "scale=720:-2"
        stack_filter = "vstack=inputs=2"
        font_sz = 24

    def _draw(label: str, color: str) -> str:
        if not font_opt and os.name == "nt":
            return ""
        return (
            f",drawtext={font_opt}text='{label}':x=16:y=16:"
            f"fontsize={font_sz}:fontcolor={color}:box=1:boxcolor=black@0.65:boxborderw=6"
        )

    v0 = f"[0:v]setpts=PTS-STARTPTS,{tone}{scale_expr},fps=30{_draw('ORIGINAL', 'white')}[v0]"
    v1 = f"[1:v]setpts=PTS-STARTPTS,{tone}{scale_expr},fps=30{_draw(enc_label, 'gold')}[v1]"
    fc = f"{v0};{v1};[v0][v1]{stack_filter}[v]"

    tmp_mp4 = out_mp4.with_name(out_mp4.name + ".part.mp4")
    tmp_mp4.unlink(missing_ok=True)
    cmd = [
        FFMPEG_PATH,
        "-hide_banner",
        "-nostdin",
        "-y",
        "-loglevel",
        "error",
        "-ss",
        f"{start_s:.3f}",
        "-i",
        str(src_path),
        "-ss",
        f"{start_s:.3f}",
        "-i",
        str(enc_path),
        "-filter_complex",
        fc,
        "-map",
        "[v]",
        "-t",
        f"{clip_dur_s:.3f}",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "22",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(tmp_mp4),
    ]
    _run_ffmpeg(cmd, timeout=180.0)
    if out_mp4.exists():
        out_mp4.unlink()
    tmp_mp4.replace(out_mp4)


def resolve_preview_sources(cfg: SlimmerConfig, job: dict[str, Any]) -> tuple[Path | None, Path | None]:
    job_id = int(job["id"])
    wdir = cfg.work_path / str(job_id)
    ssd_src = wdir / "src.mp4"
    arc_raw = str(job.get("archive_path") or "")
    arc_path = Path(arc_raw) if arc_raw else None
    src_path = ssd_src if ssd_src.is_file() else (arc_path if arc_path and arc_path.is_file() else None)

    out_raw = str(job.get("out_path") or "")
    out_candidate = Path(out_raw) if out_raw else (wdir / "final.mp4")
    final_path = out_candidate if out_candidate.is_file() else ((wdir / "final.mp4") if (wdir / "final.mp4").is_file() else None)
    return src_path, final_path


def can_preview_job(cfg: SlimmerConfig, job: dict[str, Any]) -> bool:
    src_path, final_path = resolve_preview_sources(cfg, job)
    return src_path is not None and final_path is not None


def generate_job_preview(
    cfg: SlimmerConfig,
    job: dict[str, Any],
    *,
    force: bool = False,
) -> Path:
    """Generate 3 full-res frame pairs + a 4s split-screen MP4 in `work/<id>/preview/`."""
    logger = get_logger()
    job_id = int(job["id"])
    src_path, final_path = resolve_preview_sources(cfg, job)
    if src_path is None or final_path is None:
        raise PreviewError("Source or encoded file is no longer available on PC")

    pdir = preview_dir_for_job(cfg, job_id)
    meta_path = pdir / "meta.json"
    if not force and meta_path.is_file() and (pdir / "orig_0.jpg").is_file() and (pdir / "enc_0.jpg").is_file():
        return pdir

    pdir.mkdir(parents=True, exist_ok=True)
    pinfo = probe_video(src_path, check_hdr10plus=False)
    is_hdr = pinfo.hdr != "sdr"
    disp_w, disp_h = _effective_display_dims(pinfo)
    dur = max(pinfo.format_duration_s, pinfo.video_duration_s, 0.0)
    timestamps = pick_preview_timestamps(dur)

    frame_entries: list[dict[str, Any]] = []
    for idx, ts in enumerate(timestamps):
        orig_jpg = pdir / f"orig_{idx}.jpg"
        enc_jpg = pdir / f"enc_{idx}.jpg"
        _extract_frame(src_path, ts, orig_jpg, is_hdr=is_hdr)
        _extract_frame(final_path, ts, enc_jpg, is_hdr=is_hdr)
        frame_entries.append(
            {
                "idx": idx,
                "sec": ts,
                "label": _fmt_mmss(ts),
                "origFile": orig_jpg.name,
                "encFile": enc_jpg.name,
            }
        )

    clip_name: str | None = None
    if dur >= 1.5:
        clip_dur = min(4.0, max(1.5, dur * 0.4))
        clip_start = max(0.0, min(max(0.0, dur - clip_dur), (dur * 0.5) - (clip_dur * 0.5)))
        cq_val = job.get("cq") or job.get("cq_override")
        cq_int = int(cq_val) if cq_val is not None else None
        clip_path = pdir / "compare.mp4"
        try:
            _build_split_clip(
                src_path,
                final_path,
                clip_path,
                start_s=clip_start,
                clip_dur_s=clip_dur,
                disp_w=disp_w,
                disp_h=disp_h,
                is_hdr=is_hdr,
                cq=cq_int,
            )
            if clip_path.is_file() and clip_path.stat().st_size > 0:
                clip_name = clip_path.name
        except Exception as exc:
            logger.warning("JOB #%d split clip generation skipped: %s", job_id, exc)

    meta = {
        "jobId": job_id,
        "name": str(job.get("name") or final_path.name),
        "width": disp_w,
        "height": disp_h,
        "hdr": pinfo.hdr,
        "cq": int(job["cq"]) if job.get("cq") is not None else None,
        "vmaf": float(job["vmaf"]) if job.get("vmaf") is not None else None,
        "beforeBytes": int(job.get("src_size") or src_path.stat().st_size),
        "afterBytes": int(job.get("out_size") or final_path.stat().st_size),
        "frames": frame_entries,
        "clipFile": clip_name,
        "generatedAt": int(time.time()),
    }
    tmp_meta = pdir / "meta.json.tmp"
    tmp_meta.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    tmp_meta.replace(meta_path)
    logger.info(
        "JOB #%d preview generated (%d frame pairs, clip=%s)",
        job_id,
        len(frame_entries),
        clip_name or "none",
    )
    return pdir


def push_preview_to_phone(serial: str, job_id: int, preview_dir: Path) -> str:
    """Push generated preview assets to `/storage/emulated/0/.quickpush_slimmer/previews/<job_id>/`."""
    remote_dir = f"{PHONE_PREVIEWS_DIR}/{job_id}"
    adb_shell(serial, f"mkdir -p {shell_quote(remote_dir)}", timeout=20.0)

    # Push media assets first, and `meta.json` last so Android treats it as the commit marker.
    ordered = sorted(
        (p for p in preview_dir.iterdir() if p.is_file() and not p.name.endswith(".tmp")),
        key=lambda p: (1 if p.name == "meta.json" else 0, p.name),
    )
    for fp in ordered:
        adb_push(serial, fp, f"{remote_dir}/{fp.name}", timeout=180.0)
    return remote_dir


def delete_local_preview(cfg: SlimmerConfig, job_id: int) -> None:
    pdir = preview_dir_for_job(cfg, job_id)
    if pdir.exists():
        shutil.rmtree(pdir, ignore_errors=True)


def delete_phone_preview(serial: str | None, job_id: int) -> None:
    if not serial or job_id <= 0:
        return
    try:
        content_call(serial, "deletePreview", [("jobId", "l", job_id)], timeout=15.0, log_cmd=False)
    except Exception:
        pass
