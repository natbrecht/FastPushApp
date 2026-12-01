"""MP4 metadata transplant (§9.2–9.3) and verification metadata diff (§9.4)."""
from __future__ import annotations

import difflib
import os
import re
import shutil
import struct
import subprocess
from pathlib import Path
from typing import Any

from .log import get_logger
from .mp4box import Box, parse_mp4_file, serialize
from .probe import run_ffprobe_json

CREATE_NO_WINDOW = 0x08000000

STANDARD_TOP_BOXES = frozenset({b"ftyp", b"free", b"skip", b"wide", b"mdat", b"moov"})
STANDARD_MOOV_CHILDREN = frozenset({b"mvhd", b"trak", b"mvex", b"iods", b"udta", b"meta"})
FTYP_FORMAT_TAG_KEYS = frozenset({"major_brand", "minor_version", "compatible_brands"})
IGNORED_STREAM_TAG_KEYS = frozenset({"encoder", "handler_name", "vendor_id", "language"})

EXIFTOOL_IGNORED_GROUPS = frozenset({"System", "ExifTool", "Composite"})
EXIFTOOL_IGNORED_TAGS = frozenset(
    {
        "FileName",
        "Directory",
        "FileSize",
        "FileModifyDate",
        "FileAccessDate",
        "FileCreateDate",
        "FilePermissions",
        "MajorBrand",
        "MinorVersion",
        "CompatibleBrands",
        "MediaDataSize",
        "MediaDataOffset",
        "MovieDataSize",
        "MovieDataOffset",
        "CompressorID",
        "CompressorName",
        "VideoFrameRate",
        "VideoFieldOrder",
        "BufferSize",
        "AvgBitrate",
        "MaxBitrate",
        "BitDepth",
        "TimeScale",
        "MediaTimeScale",
        "Duration",
        "TrackDuration",
        "MediaDuration",
        "NextTrackID",
        "Encoder",
        "VendorID",
        "HandlerDescription",
        "SourceImageWidth",
        "SourceImageHeight",
        "Balance",
    }
)


class MetaTransplantError(RuntimeError):
    """Raised when metadata transplant cannot be safely performed."""


def get_trak_handler_type(trak: Box) -> bytes | None:
    """Return the 4-byte handler_type (e.g. `b'vide'`, `b'soun'`) from `trak/mdia/hdlr`."""
    mdia = trak.find_first(b"mdia")
    if mdia is None:
        return None
    hdlr = mdia.find_first(b"hdlr")
    if hdlr is None or hdlr.payload is None or len(hdlr.payload) < 12:
        return None
    return hdlr.payload[8:12]


def parse_mvhd_fields(mvhd: Box) -> dict[str, int | bytes]:
    raw = mvhd.payload or b""
    if len(raw) < 20:
        raise MetaTransplantError(f"mvhd payload too short: {len(raw)}")
    version = raw[0]
    flags = raw[1:4]
    if version == 0:
        if len(raw) < 100:
            raise MetaTransplantError(f"mvhd v0 payload too short: {len(raw)}")
        ctime, mtime, timescale, duration = struct.unpack(">IIII", raw[4:20])
        tail = raw[20:]
    elif version == 1:
        if len(raw) < 112:
            raise MetaTransplantError(f"mvhd v1 payload too short: {len(raw)}")
        ctime, mtime, timescale, duration = struct.unpack(">QQIQ", raw[4:32])
        tail = raw[32:]
    else:
        raise MetaTransplantError(f"Unsupported mvhd version: {version}")
    return {
        "version": version,
        "flags": flags,
        "creation_time": ctime,
        "modification_time": mtime,
        "timescale": timescale,
        "duration": duration,
        "tail": tail,
    }


def patch_mvhd(out_mvhd: Box, orig_mvhd: Box) -> Box:
    """Patch `out_mvhd` creation_time and modification_time from `orig_mvhd`, promoting v0->v1 if needed."""
    orig_f = parse_mvhd_fields(orig_mvhd)
    out_f = parse_mvhd_fields(out_mvhd)

    ctime = int(orig_f["creation_time"])
    mtime = int(orig_f["modification_time"])
    timescale = int(out_f["timescale"])
    duration = int(out_f["duration"])
    flags = bytes(out_f["flags"])
    tail = bytes(out_f["tail"])

    target_version = 1 if (
        int(orig_f["version"]) == 1
        or int(out_f["version"]) == 1
        or ctime > 0xFFFFFFFF
        or mtime > 0xFFFFFFFF
        or duration > 0xFFFFFFFF
    ) else 0

    cloned = out_mvhd.clone()
    if target_version == 0:
        cloned.payload = (
            bytes([0])
            + flags
            + struct.pack(">IIII", ctime, mtime, timescale, duration)
            + tail
        )
    else:
        cloned.payload = (
            bytes([1])
            + flags
            + struct.pack(">QQIQ", ctime, mtime, timescale, duration)
            + tail
        )
    cloned.size = cloned.header_size + len(cloned.payload)
    return cloned


def parse_tkhd_fields(tkhd: Box) -> dict[str, Any]:
    raw = tkhd.payload or b""
    if len(raw) < 84:
        raise MetaTransplantError(f"tkhd payload too short: {len(raw)}")
    version = raw[0]
    flags = raw[1:4]
    if version == 0:
        ctime, mtime, track_id, res1, duration = struct.unpack(">IIIII", raw[4:24])
        middle16 = raw[24:40]
        matrix36 = raw[40:76]
        width_height8 = raw[76:84]
    elif version == 1:
        if len(raw) < 96:
            raise MetaTransplantError(f"tkhd v1 payload too short: {len(raw)}")
        ctime, mtime, track_id, res1, duration = struct.unpack(">QQIIQ", raw[4:36])
        middle16 = raw[36:52]
        matrix36 = raw[52:88]
        width_height8 = raw[88:96]
    else:
        raise MetaTransplantError(f"Unsupported tkhd version: {version}")
    return {
        "version": version,
        "flags": flags,
        "creation_time": ctime,
        "modification_time": mtime,
        "track_id": track_id,
        "res1": res1,
        "duration": duration,
        "middle16": middle16,
        "matrix": matrix36,
        "width_height8": width_height8,
    }


def patch_tkhd(out_tkhd: Box, orig_tkhd: Box, copy_matrix: bool) -> Box:
    orig_f = parse_tkhd_fields(orig_tkhd)
    out_f = parse_tkhd_fields(out_tkhd)

    ctime = int(orig_f["creation_time"])
    mtime = int(orig_f["modification_time"])
    track_id = int(out_f["track_id"])
    res1 = int(out_f["res1"])
    duration = int(out_f["duration"])
    flags = bytes(out_f["flags"])
    middle16 = bytes(out_f["middle16"])
    matrix36 = bytes(orig_f["matrix"]) if copy_matrix else bytes(out_f["matrix"])
    width_height8 = bytes(out_f["width_height8"])

    target_version = 1 if (
        int(orig_f["version"]) == 1
        or int(out_f["version"]) == 1
        or ctime > 0xFFFFFFFF
        or mtime > 0xFFFFFFFF
        or duration > 0xFFFFFFFF
    ) else 0

    cloned = out_tkhd.clone()
    if target_version == 0:
        cloned.payload = (
            bytes([0])
            + flags
            + struct.pack(">IIIII", ctime, mtime, track_id, res1, duration)
            + middle16
            + matrix36
            + width_height8
        )
    else:
        cloned.payload = (
            bytes([1])
            + flags
            + struct.pack(">QQIIQ", ctime, mtime, track_id, res1, duration)
            + middle16
            + matrix36
            + width_height8
        )
    cloned.size = cloned.header_size + len(cloned.payload)
    return cloned


def parse_mdhd_fields(mdhd: Box) -> dict[str, Any]:
    raw = mdhd.payload or b""
    if len(raw) < 24:
        raise MetaTransplantError(f"mdhd payload too short: {len(raw)}")
    version = raw[0]
    flags = raw[1:4]
    if version == 0:
        ctime, mtime, timescale, duration, language, pre_defined = struct.unpack(">IIIIHH", raw[4:24])
    elif version == 1:
        if len(raw) < 36:
            raise MetaTransplantError(f"mdhd v1 payload too short: {len(raw)}")
        ctime, mtime, timescale, duration, language, pre_defined = struct.unpack(">QQIQHH", raw[4:36])
    else:
        raise MetaTransplantError(f"Unsupported mdhd version: {version}")
    return {
        "version": version,
        "flags": flags,
        "creation_time": ctime,
        "modification_time": mtime,
        "timescale": timescale,
        "duration": duration,
        "language": language,
        "pre_defined": pre_defined,
    }


def patch_mdhd(out_mdhd: Box, orig_mdhd: Box) -> Box:
    orig_f = parse_mdhd_fields(orig_mdhd)
    out_f = parse_mdhd_fields(out_mdhd)

    ctime = int(orig_f["creation_time"])
    mtime = int(orig_f["modification_time"])
    language = int(orig_f["language"])
    timescale = int(out_f["timescale"])
    duration = int(out_f["duration"])
    pre_defined = int(out_f["pre_defined"])
    flags = bytes(out_f["flags"])

    target_version = 1 if (
        int(orig_f["version"]) == 1
        or int(out_f["version"]) == 1
        or ctime > 0xFFFFFFFF
        or mtime > 0xFFFFFFFF
        or duration > 0xFFFFFFFF
    ) else 0

    cloned = out_mdhd.clone()
    if target_version == 0:
        cloned.payload = (
            bytes([0])
            + flags
            + struct.pack(">IIIIHH", ctime, mtime, timescale, duration, language, pre_defined)
        )
    else:
        cloned.payload = (
            bytes([1])
            + flags
            + struct.pack(">QQIQHH", ctime, mtime, timescale, duration, language, pre_defined)
        )
    cloned.size = cloned.header_size + len(cloned.payload)
    return cloned


def _patch_trak(out_trak: Box, orig_trak: Box, is_video: bool) -> Box:
    trak = out_trak.clone()
    if trak.children is None:
        return trak

    orig_tkhd = orig_trak.find_first(b"tkhd")
    orig_mdia = orig_trak.find_first(b"mdia")
    orig_mdhd = orig_mdia.find_first(b"mdhd") if orig_mdia else None
    orig_trak_udta = orig_trak.find_first(b"udta")

    new_children: list[Box] = []
    for child in trak.children:
        if child.type == b"tkhd" and orig_tkhd is not None:
            new_children.append(patch_tkhd(child, orig_tkhd, copy_matrix=is_video))
        elif child.type == b"mdia" and child.children is not None and orig_mdhd is not None:
            mdia_clone = child.clone()
            mdia_kids: list[Box] = []
            for mc in mdia_clone.children or []:
                if mc.type == b"mdhd":
                    mdia_kids.append(patch_mdhd(mc, orig_mdhd))
                else:
                    mdia_kids.append(mc)
            mdia_clone.children = mdia_kids
            new_children.append(mdia_clone)
        elif child.type == b"udta":
            # Will replace or omit below per Item 8
            continue
        else:
            new_children.append(child)

    if orig_trak_udta is not None:
        new_children.append(orig_trak_udta.clone())

    trak.children = new_children
    return trak


def build_transplanted_moov(orig_moov: Box, out_moov: Box) -> Box:
    """Apply §9.2 items 1–8 to produce the new `moov` box."""
    if orig_moov.children is None or out_moov.children is None:
        raise MetaTransplantError("moov box has no children")

    orig_mvhd = orig_moov.find_first(b"mvhd")
    if orig_mvhd is None:
        raise MetaTransplantError("Original moov missing mvhd")

    orig_udta = orig_moov.find_first(b"udta")
    orig_meta = orig_moov.find_first(b"meta")
    orig_extra_moov_children = [
        c.clone() for c in orig_moov.children if c.type not in STANDARD_MOOV_CHILDREN
    ]

    orig_traks_by_type: dict[bytes, Box] = {}
    for c in orig_moov.children:
        if c.type == b"trak":
            ht = get_trak_handler_type(c)
            if ht is not None and ht not in orig_traks_by_type:
                orig_traks_by_type[ht] = c

    new_moov_children: list[Box] = []
    inserted_udta_meta = False

    for child in out_moov.children:
        if child.type == b"mvhd":
            new_moov_children.append(patch_mvhd(child, orig_mvhd))
            if not inserted_udta_meta:
                if orig_udta is not None:
                    new_moov_children.append(orig_udta.clone())
                if orig_meta is not None:
                    new_moov_children.append(orig_meta.clone())
                inserted_udta_meta = True
        elif child.type in (b"udta", b"meta"):
            # Drop ffmpeg's udta/meta (already replaced by original's above)
            continue
        elif child.type == b"trak":
            ht = get_trak_handler_type(child)
            if ht in (b"vide", b"soun") and ht in orig_traks_by_type:
                new_moov_children.append(
                    _patch_trak(child, orig_traks_by_type[ht], is_video=(ht == b"vide"))
                )
            else:
                new_moov_children.append(child.clone())
        else:
            new_moov_children.append(child.clone())

    if not inserted_udta_meta:
        if orig_udta is not None:
            new_moov_children.append(orig_udta.clone())
        if orig_meta is not None:
            new_moov_children.append(orig_meta.clone())

    new_moov_children.extend(orig_extra_moov_children)

    new_moov = out_moov.clone()
    new_moov.children = new_moov_children
    new_moov.trailing_bytes = b""
    return new_moov


def transplant_metadata(orig_path: Path, enc_path: Path, final_path: Path) -> None:
    """Copy `enc_path` -> `final_path.part`, transplant all metadata from `orig_path` (§9.2–9.3), rename to `final_path`."""
    part_path = final_path.with_name(final_path.name + ".part")
    if part_path.exists():
        part_path.unlink()
    shutil.copyfile(enc_path, part_path)

    parsed_enc = parse_mp4_file(part_path)
    if not parsed_enc.boxes or parsed_enc.boxes[-1].type != b"moov" or len(parsed_enc.trailer) != 0:
        part_path.unlink(missing_ok=True)
        raise MetaTransplantError("moov_not_last")

    parsed_orig = parse_mp4_file(orig_path)
    orig_moov = parsed_orig.find_top(b"moov")
    out_moov = parsed_enc.boxes[-1]
    if orig_moov is None:
        part_path.unlink(missing_ok=True)
        raise MetaTransplantError("orig_missing_moov")

    new_moov = build_transplanted_moov(orig_moov, out_moov)
    new_moov_bytes = serialize(new_moov)

    extra_top_boxes = [
        b for b in parsed_orig.boxes if b.type not in STANDARD_TOP_BOXES
    ]
    extra_top_bytes = b"".join(serialize(b) for b in extra_top_boxes)
    trailer_bytes = parsed_orig.trailer

    moov_offset = out_moov.offset
    with open(part_path, "r+b") as fp:
        fp.seek(moov_offset)
        fp.write(new_moov_bytes)
        if extra_top_bytes:
            fp.write(extra_top_bytes)
        if trailer_bytes:
            fp.write(trailer_bytes)
        fp.truncate()
        fp.flush()
        os.fsync(fp.fileno())

    if final_path.exists():
        final_path.unlink()
    part_path.replace(final_path)


def _rotation_from_stream(stream: dict[str, Any]) -> int:
    for sd in stream.get("side_data_list") or []:
        if "Display Matrix" in str(sd.get("side_data_type") or "") and "rotation" in sd:
            try:
                return int(round(float(sd["rotation"])))
            except (TypeError, ValueError):
                pass
    return 0


def diff(
    orig_path: Path,
    final_path: Path,
    exif_diff_out: Path | None = None,
) -> list[str]:
    """Compare metadata between `orig_path` and `final_path` (§9.4). Returns list of differences (empty == pass)."""
    diffs: list[str] = []

    p_orig = parse_mp4_file(orig_path)
    p_final = parse_mp4_file(final_path)

    moov_o = p_orig.find_top(b"moov")
    moov_f = p_final.find_top(b"moov")
    if moov_o is None or moov_f is None:
        return ["missing_moov"]

    # 1. Byte-equality of moov/udta, moov/meta, extra moov boxes, extra top-level boxes, trailer
    udta_o = serialize(moov_o.find_first(b"udta")) if moov_o.find_first(b"udta") else b""
    udta_f = serialize(moov_f.find_first(b"udta")) if moov_f.find_first(b"udta") else b""
    if udta_o != udta_f:
        diffs.append(f"moov/udta byte mismatch (orig={len(udta_o)}B, final={len(udta_f)}B)")

    meta_o = serialize(moov_o.find_first(b"meta")) if moov_o.find_first(b"meta") else b""
    meta_f = serialize(moov_f.find_first(b"meta")) if moov_f.find_first(b"meta") else b""
    if meta_o != meta_f:
        diffs.append(f"moov/meta byte mismatch (orig={len(meta_o)}B, final={len(meta_f)}B)")

    extra_moov_o = b"".join(
        serialize(c) for c in (moov_o.children or []) if c.type not in STANDARD_MOOV_CHILDREN
    )
    extra_moov_f = b"".join(
        serialize(c) for c in (moov_f.children or []) if c.type not in STANDARD_MOOV_CHILDREN
    )
    if extra_moov_o != extra_moov_f:
        diffs.append("extra moov child boxes byte mismatch")

    extra_top_o = b"".join(serialize(b) for b in p_orig.boxes if b.type not in STANDARD_TOP_BOXES)
    extra_top_f = b"".join(serialize(b) for b in p_final.boxes if b.type not in STANDARD_TOP_BOXES)
    if extra_top_o != extra_top_f:
        diffs.append("extra top-level boxes byte mismatch")

    if p_orig.trailer != p_final.trailer:
        diffs.append(
            f"trailer byte mismatch (orig={len(p_orig.trailer)}B, final={len(p_final.trailer)}B)"
        )

    # 2. Equality of mvhd/tkhd/mdhd creation & modification times, video tkhd matrix, mdhd languages, track udta
    mvhd_o = parse_mvhd_fields(moov_o.find_first(b"mvhd"))
    mvhd_f = parse_mvhd_fields(moov_f.find_first(b"mvhd"))
    if mvhd_o["creation_time"] != mvhd_f["creation_time"]:
        diffs.append(f"mvhd creation_time mismatch: {mvhd_o['creation_time']} != {mvhd_f['creation_time']}")
    if mvhd_o["modification_time"] != mvhd_f["modification_time"]:
        diffs.append(
            f"mvhd modification_time mismatch: {mvhd_o['modification_time']} != {mvhd_f['modification_time']}"
        )

    traks_o = {get_trak_handler_type(c): c for c in (moov_o.children or []) if c.type == b"trak"}
    traks_f = {get_trak_handler_type(c): c for c in (moov_f.children or []) if c.type == b"trak"}

    for htype in (b"vide", b"soun"):
        if htype not in traks_o:
            continue
        if htype not in traks_f:
            diffs.append(f"missing track {htype.decode('latin-1')} in final")
            continue
        to = traks_o[htype]
        tf = traks_f[htype]
        hname = htype.decode("latin-1")

        tkhd_o = parse_tkhd_fields(to.find_first(b"tkhd"))
        tkhd_f = parse_tkhd_fields(tf.find_first(b"tkhd"))
        if tkhd_o["creation_time"] != tkhd_f["creation_time"]:
            diffs.append(f"{hname} tkhd creation_time mismatch")
        if tkhd_o["modification_time"] != tkhd_f["modification_time"]:
            diffs.append(f"{hname} tkhd modification_time mismatch")
        if htype == b"vide" and tkhd_o["matrix"] != tkhd_f["matrix"]:
            diffs.append("vide tkhd 36-byte matrix mismatch")

        mdhd_o = parse_mdhd_fields(to.find_first(b"mdia").find_first(b"mdhd"))
        mdhd_f = parse_mdhd_fields(tf.find_first(b"mdia").find_first(b"mdhd"))
        if mdhd_o["creation_time"] != mdhd_f["creation_time"]:
            diffs.append(f"{hname} mdhd creation_time mismatch")
        if mdhd_o["modification_time"] != mdhd_f["modification_time"]:
            diffs.append(f"{hname} mdhd modification_time mismatch")
        if mdhd_o["language"] != mdhd_f["language"]:
            diffs.append(f"{hname} mdhd language mismatch")

        tudta_o = serialize(to.find_first(b"udta")) if to.find_first(b"udta") else b""
        tudta_f = serialize(tf.find_first(b"udta")) if tf.find_first(b"udta") else b""
        if tudta_o != tudta_f:
            diffs.append(f"{hname} trak/udta byte mismatch")

    # 3. ffprobe format.tags, per-stream tags, and Display Matrix rotation
    probe_o = run_ffprobe_json(["-show_format", "-show_streams", str(orig_path)])
    probe_f = run_ffprobe_json(["-show_format", "-show_streams", str(final_path)])

    ftags_o = {
        k: v
        for k, v in (probe_o.get("format", {}).get("tags") or {}).items()
        if k not in FTYP_FORMAT_TAG_KEYS
    }
    ftags_f = {
        k: v
        for k, v in (probe_f.get("format", {}).get("tags") or {}).items()
        if k not in FTYP_FORMAT_TAG_KEYS
    }
    if ftags_o != ftags_f:
        diffs.append(f"ffprobe format.tags mismatch: orig={ftags_o} vs final={ftags_f}")

    streams_o = {s.get("codec_type"): s for s in (probe_o.get("streams") or [])}
    streams_f = {s.get("codec_type"): s for s in (probe_f.get("streams") or [])}
    for stype in ("video", "audio"):
        if stype not in streams_o or stype not in streams_f:
            continue
        so = streams_o[stype]
        sf = streams_f[stype]
        stags_o = {
            k: v
            for k, v in (so.get("tags") or {}).items()
            if k not in IGNORED_STREAM_TAG_KEYS
        }
        stags_f = {
            k: v
            for k, v in (sf.get("tags") or {}).items()
            if k not in IGNORED_STREAM_TAG_KEYS
        }
        if stags_o != stags_f:
            diffs.append(f"ffprobe {stype} stream.tags mismatch: orig={stags_o} vs final={stags_f}")

        if stype == "video":
            rot_o = _rotation_from_stream(so)
            rot_f = _rotation_from_stream(sf)
            if rot_o != rot_f:
                diffs.append(f"Display Matrix rotation mismatch: orig={rot_o} vs final={rot_f}")

    # 4. Informational ExifTool diff report (not gating)
    if exif_diff_out is not None:
        _write_exiftool_diff_report(orig_path, final_path, exif_diff_out)

    return diffs


def _find_exiftool() -> str | None:
    found = shutil.which("exiftool")
    if found:
        return found
    local_app = Path(os.environ.get("LOCALAPPDATA", ""))
    for candidate in (
        local_app / "Programs" / "ExifTool" / "exiftool.exe",
        local_app / "Microsoft" / "WinGet" / "Links" / "exiftool.exe",
        Path(r"C:\Program Files\Shutter Encoder\app\Library\exiftool.exe"),
    ):
        if candidate.exists():
            return str(candidate)
    return None


def _run_exiftool_lines(exif_bin: str, path: Path) -> list[str]:
    proc = subprocess.run(
        [exif_bin, "-a", "-G1", "-s", "-api", "LargeFileSupport=1", str(path)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60.0,
        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    filtered: list[str] = []
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = re.match(r"^\[([^\]]+)\]\s+(\S+)\s*:\s*(.*)$", line)
        if not m:
            continue
        group, tag, val = m.groups()
        if group in EXIFTOOL_IGNORED_GROUPS or tag in EXIFTOOL_IGNORED_TAGS:
            continue
        if any(
            sub in tag
            for sub in (
                "Bitrate",
                "Codec",
                "Compressor",
                "MediaData",
                "MovieData",
                "Sample",
                "Chunk",
                "TimeToSample",
                "SyncSample",
            )
        ):
            continue
        filtered.append(f"[{group}] {tag}: {val}")
    return filtered


def _write_exiftool_diff_report(orig_path: Path, final_path: Path, out_txt: Path) -> None:
    logger = get_logger()
    exif_bin = _find_exiftool()
    if not exif_bin:
        logger.warning("exiftool not found on PATH; skipping informational .meta-diff.txt")
        return
    try:
        orig_lines = _run_exiftool_lines(exif_bin, orig_path)
        final_lines = _run_exiftool_lines(exif_bin, final_path)
        udiff = list(
            difflib.unified_diff(
                orig_lines,
                final_lines,
                fromfile=f"orig:{orig_path.name}",
                tofile=f"final:{final_path.name}",
                lineterm="",
            )
        )
        out_txt.parent.mkdir(parents=True, exist_ok=True)
        report = [
            f"=== ExifTool Metadata Comparison: {orig_path.name} ===",
            f"Filtered diff lines: {len(udiff)}",
            "",
            "--- Unified Diff (Filtered) ---",
            *(udiff if udiff else ["(No differences beyond ignore list)"]),
            "",
            "--- Original (Filtered) ---",
            *orig_lines,
            "",
            "--- Final (Filtered) ---",
            *final_lines,
            "",
        ]
        out_txt.write_text("\n".join(report), encoding="utf-8")
    except Exception as exc:
        logger.warning("Failed to write exiftool diff report %s: %s", out_txt, exc)
