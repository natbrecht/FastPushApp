"""ffprobe wrappers and SDR/HDR10/HDR10+/HLG detection."""
from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from .log import get_logger

CREATE_NO_WINDOW = 0x08000000


def find_ffprobe() -> str:
    return shutil.which("ffprobe") or "ffprobe"


FFPROBE_PATH = find_ffprobe()


class ProbeError(RuntimeError):
    """Raised when ffprobe fails or media structure is invalid."""


@dataclasses.dataclass
class VideoProbeInfo:
    raw: dict[str, Any]
    video_stream: dict[str, Any]
    audio_stream: dict[str, Any] | None
    other_streams: list[dict[str, Any]]
    codec_name: str
    width: int
    height: int
    pix_fmt: str
    is_10bit: bool
    color_primaries: str
    color_transfer: str
    color_space: str
    color_range: str
    hdr: str  # 'sdr' | 'hdr10' | 'hdr10plus' | 'hlg'
    timescale: int
    nb_frames: int
    fps: float
    video_duration_s: float
    format_duration_s: float
    rotation_deg: int


def run_ffprobe_json(args: list[str], timeout: float = 120.0) -> dict[str, Any]:
    logger = get_logger()
    cmd = [FFPROBE_PATH, "-v", "error", "-print_format", "json", *args]
    t0 = time.perf_counter()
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
    dt = time.perf_counter() - t0
    logger.debug("FFPROBE [rc=%d, %.2fs]: %s", proc.returncode, dt, " ".join(cmd))
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise ProbeError(f"ffprobe failed (rc={proc.returncode}): {err}")
    try:
        return json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ProbeError(f"Invalid ffprobe JSON output: {proc.stdout[:200]!r}") from exc


def detect_hdr10plus(src: Path) -> bool:
    data = run_ffprobe_json(
        [
            "-select_streams",
            "v:0",
            "-read_intervals",
            "%+#3",
            "-show_frames",
            "-show_entries",
            "frame=side_data_list",
            str(src),
        ],
        timeout=60.0,
    )
    for frame in data.get("frames") or []:
        for sd in frame.get("side_data_list") or []:
            sd_type = str(sd.get("side_data_type") or "")
            if "HDR Dynamic Metadata SMPTE2094-40" in sd_type:
                return True
    return False


def _parse_ratio(s: str) -> float:
    if not s or s == "0/0":
        return 0.0
    if "/" in s:
        num_s, den_s = s.split("/", 1)
        num, den = float(num_s), float(den_s)
        return num / den if den != 0 else 0.0
    return float(s)


def _extract_rotation(vstream: dict[str, Any]) -> int:
    for sd in vstream.get("side_data_list") or []:
        if "Display Matrix" in str(sd.get("side_data_type") or "") and "rotation" in sd:
            try:
                return int(round(float(sd["rotation"])))
            except (TypeError, ValueError):
                pass
    tags = vstream.get("tags") or {}
    if "rotate" in tags:
        try:
            return int(tags["rotate"])
        except (TypeError, ValueError):
            pass
    return 0


def probe_video(src: Path, check_hdr10plus: bool = True) -> VideoProbeInfo:
    raw = run_ffprobe_json(["-show_format", "-show_streams", str(src)], timeout=60.0)
    streams = raw.get("streams") or []
    vstreams = [s for s in streams if s.get("codec_type") == "video"]
    astreams = [s for s in streams if s.get("codec_type") == "audio"]
    ostreams = [s for s in streams if s.get("codec_type") not in ("video", "audio")]

    if not vstreams:
        raise ProbeError(f"No video stream in {src}")
    vs = vstreams[0]
    other_all = vstreams[1:] + astreams[1:] + ostreams

    codec_name = str(vs.get("codec_name") or "").lower()
    width = int(vs.get("width") or 0)
    height = int(vs.get("height") or 0)
    pix_fmt = str(vs.get("pix_fmt") or "")
    is_10bit = "10" in pix_fmt or "p010" in pix_fmt

    color_primaries = str(vs.get("color_primaries") or "bt709")
    color_transfer = str(vs.get("color_transfer") or "bt709")
    color_space = str(vs.get("color_space") or "bt709")
    color_range = str(vs.get("color_range") or "tv")

    if color_transfer == "smpte2084":
        if check_hdr10plus and detect_hdr10plus(src):
            hdr = "hdr10plus"
        else:
            hdr = "hdr10"
    elif color_transfer == "arib-std-b67":
        hdr = "hlg"
    else:
        hdr = "sdr"

    tb_str = str(vs.get("time_base") or "1/90000")
    timescale = 90000
    if "/" in tb_str:
        try:
            timescale = int(tb_str.split("/", 1)[1])
        except ValueError:
            timescale = 90000

    nb_frames = int(vs.get("nb_frames") or 0)
    fmt = raw.get("format") or {}
    format_duration_s = float(fmt.get("duration") or 0.0)
    video_duration_s = float(vs.get("duration") or format_duration_s or 0.0)

    fps = _parse_ratio(str(vs.get("avg_frame_rate") or "0/0"))
    if fps <= 0.0:
        fps = _parse_ratio(str(vs.get("r_frame_rate") or "0/0"))
    if fps <= 0.0 and nb_frames > 0 and video_duration_s > 0:
        fps = nb_frames / video_duration_s

    return VideoProbeInfo(
        raw=raw,
        video_stream=vs,
        audio_stream=astreams[0] if astreams else None,
        other_streams=other_all,
        codec_name=codec_name,
        width=width,
        height=height,
        pix_fmt=pix_fmt,
        is_10bit=is_10bit,
        color_primaries=color_primaries,
        color_transfer=color_transfer,
        color_space=color_space,
        color_range=color_range,
        hdr=hdr,
        timescale=timescale,
        nb_frames=nb_frames,
        fps=fps,
        video_duration_s=video_duration_s,
        format_duration_s=format_duration_s,
        rotation_deg=_extract_rotation(vs),
    )


def count_packets(src: Path, stream_selector: str = "v:0") -> int:
    data = run_ffprobe_json(
        [
            "-count_packets",
            "-select_streams",
            stream_selector,
            "-show_entries",
            "stream=nb_read_packets",
            str(src),
        ],
        timeout=300.0,
    )
    streams = data.get("streams") or []
    if not streams:
        return 0
    return int(streams[0].get("nb_read_packets") or 0)
