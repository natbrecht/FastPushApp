"""Load, validate, and persist slimmer_config.json."""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

CONFIG_PATH = Path(__file__).with_name("slimmer_config.json")


@dataclasses.dataclass
class SlimmerConfig:
    archive_dir: str = r"E:\SlimmerArchive"
    work_dir: str = r"C:\SlimmerWork"
    device_serial: str = ""
    min_bitrate_mbps: float = 2.0
    fps_min: float = 10.0
    fps_max: float = 65.0
    cq_sdr: int = 40  # fixed CQ (or ladder start when cq_ladder=True) for SDR
    cq_hdr: int = 36  # HDR: fixed, no ladder (VMAF isn't valid on HDR)
    maxrate_mbps: int = 30
    gop_frames: int = 240
    parallel_encodes: int = 2
    split_encode_mode: str = "disabled"
    tune: str = "uhq"
    rc_lookahead: int = 32
    lookahead_level: int = 3
    b_ref_mode: str = "each"
    max_local_backlog: int = 4
    min_saving_ratio: float = 0.25
    vmaf_gate_sdr: float = 75.0  # whole-clip average below this -> triage (was 90 until 2026-11-18)
    # --- cq40-fixed / cq40-ladder profile (see slimmer/CHANGES.md) ---
    cq_ladder: bool = False  # False = encode once at cq_sdr and triage failures; True = step down/up ladder
    encode_profile: str = "cq40-gate75"  # stamped on every job encoded from now on
    vmaf_gate_worst: float = 65.0  # ...or its weakest 1-second stretch below this (was 80)
    vmaf_up_mean: float = 97.0  # this much headroom (both) -> try a higher CQ for a smaller file
    vmaf_up_worst: float = 90.0
    cq_step: int = 4  # ladder: 40 -> 36 -> 32 ... when quality fails; 44 -> 48 ... with headroom
    cq_min: int = 16
    cq_max: int = 52
    vmaf_subsample: int = 5  # score every Nth frame across whole clip (5 = ~12 fps @ 60fps, covers every 1s window)
    swap_enabled: bool = False
    pilot_mode: bool = True
    pilot_limit: int = 3
    pc_min_free_gb: float = 50.0
    phone_min_free_gb: float = 5.0
    max_attempts: int = 3
    pause_when_running: list[str] = dataclasses.field(default_factory=list)

    @property
    def archive_path(self) -> Path:
        return Path(self.archive_dir)

    @property
    def work_path(self) -> Path:
        return Path(self.work_dir)

    @property
    def db_path(self) -> Path:
        return self.work_path / "slimmer.db"

    @property
    def index_path(self) -> Path:
        return self.work_path / "index.json"

    @property
    def lock_path(self) -> Path:
        return self.work_path / "slimmer.lock"

    @property
    def logs_dir(self) -> Path:
        return self.work_path / "logs"

    def validate(self) -> None:
        if not self.archive_dir or not self.work_dir:
            raise ValueError("archive_dir and work_dir must be non-empty")
        if self.fps_min <= 0 or self.fps_max < self.fps_min:
            raise ValueError(f"Invalid fps range: {self.fps_min}..{self.fps_max}")
        if not (0 <= self.cq_sdr <= 63) or not (0 <= self.cq_hdr <= 63):
            raise ValueError("cq_sdr and cq_hdr must be in 0..63")
        if self.maxrate_mbps <= 0:
            raise ValueError("maxrate_mbps must be > 0")
        if self.parallel_encodes < 1:
            raise ValueError("parallel_encodes must be >= 1")
        if str(self.split_encode_mode) not in {"disabled", "auto", "forced", "2", "3", "4"}:
            raise ValueError(f"Unsupported split_encode_mode: {self.split_encode_mode}")
        if self.tune not in {"hq", "uhq"}:
            raise ValueError(f"Unsupported tune: {self.tune}")
        if not (0.0 <= self.min_saving_ratio < 1.0):
            raise ValueError("min_saving_ratio must be in [0.0, 1.0)")
        if not (0 <= self.cq_min <= self.cq_sdr <= self.cq_max <= 63) or self.cq_step < 1:
            raise ValueError("need 0 <= cq_min <= cq_sdr <= cq_max <= 63 and cq_step >= 1")
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    def save(self, path: Path = CONFIG_PATH) -> None:
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)


def load_config(path: Path = CONFIG_PATH) -> SlimmerConfig:
    if not path.exists():
        cfg = SlimmerConfig()
        cfg.validate()
        cfg.save(path)
        return cfg
    raw = json.loads(path.read_text(encoding="utf-8"))
    valid_fields = {f.name for f in dataclasses.fields(SlimmerConfig)}
    filtered = {k: v for k, v in raw.items() if k in valid_fields}
    if "split_encode_mode" in filtered:
        filtered["split_encode_mode"] = str(filtered["split_encode_mode"])
    cfg = SlimmerConfig(**filtered)
    cfg.validate()
    return cfg
