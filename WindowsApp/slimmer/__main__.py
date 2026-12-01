"""CLI entry point: python -m slimmer <command> (§13.3)."""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from .adbio import adb_pull, adb_push, adb_shell, content_call, resolve_serial, shell_quote
from .config import SlimmerConfig, load_config
from .discovery import fetch_phone_index, filter_and_sort_eligible
from .encode import run_encode
from .journal import Journal
from .log import setup_logger
from .mp4box import inspect_meta_child_types, parse_mp4_file, serialize
from .mp4meta import diff as meta_diff, transplant_metadata
from .phone_swap import PILOT_REMOTE_DIR, restore_job_from_archive
from .pipeline import SlimmerPipeline
from .preview import generate_job_preview, push_preview_to_phone
from .probe import probe_video
from .verify import compute_sampled_vmaf


def _pick_survey_samples(eligible: list[dict[str, Any]], count: int = 10) -> list[dict[str, Any]]:
    if len(eligible) <= count:
        return list(eligible)

    by_year: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for e in eligible:
        ts_ms = int(e.get("dateTaken") or 0)
        yr = datetime.datetime.fromtimestamp(ts_ms / 1000.0).year if ts_ms > 0 else 1970
        by_year[yr].append(e)

    years = sorted(by_year.keys())
    picked: list[dict[str, Any]] = []
    picked_ids: set[int] = set()

    def pick_candidate(pool: list[dict[str, Any]], prefer_hdr: bool | None = None) -> dict[str, Any] | None:
        candidates = [c for c in pool if int(c["id"]) not in picked_ids]
        if prefer_hdr is True:
            hdr_c = [c for c in candidates if c.get("colorTransfer") in (6, 7)]
            if hdr_c:
                candidates = hdr_c
        elif prefer_hdr is False:
            sdr_c = [c for c in candidates if c.get("colorTransfer") not in (6, 7)]
            if sdr_c:
                candidates = sdr_c
        if not candidates:
            return None
        reasonable = [c for c in candidates if 30_000_000 <= int(c.get("size") or 0) <= 600_000_000]
        target_pool = reasonable if reasonable else candidates
        target_pool.sort(key=lambda c: int(c.get("size") or 0))
        return target_pool[len(target_pool) // 3]

    for idx, yr in enumerate(years):
        if len(picked) >= count:
            break
        cand = pick_candidate(by_year[yr], prefer_hdr=(idx % 2 == 1))
        if cand is not None:
            picked.append(cand)
            picked_ids.add(int(cand["id"]))

    for want_hdr in (True, True, False, False):
        if len(picked) >= count:
            break
        cand = pick_candidate(eligible, prefer_hdr=want_hdr)
        if cand is not None:
            picked.append(cand)
            picked_ids.add(int(cand["id"]))

    yr_idx = 0
    while len(picked) < count:
        yr = years[yr_idx % len(years)]
        yr_idx += 1
        cand = pick_candidate(by_year[yr])
        if cand is None:
            cand = pick_candidate(eligible)
        if cand is None:
            break
        picked.append(cand)
        picked_ids.add(int(cand["id"]))

    picked.sort(key=lambda e: (int(e.get("dateTaken") or 0), str(e.get("name") or "")))
    return picked


def _fmt_bytes_hex_ascii(b: bytes) -> str:
    if not b:
        return "(empty)"
    hex_part = b.hex()
    ascii_part = "".join(chr(x) if 32 <= x < 127 else "." for x in b)
    return f"hex={hex_part} | ascii={ascii_part!r}"


def cmd_survey(cfg: SlimmerConfig) -> int:
    setup_logger(cfg.logs_dir, console=True)
    serial = resolve_serial(cfg, log_cmd=True)
    if not serial:
        print("ERROR: Galaxy S23+ (SM-S916*) not connected via USB or ADB unauthorized.", file=sys.stderr)
        return 1

    ping_res = content_call(serial, "ping")
    print(f"Connected to {serial} | Ping: {json.dumps(ping_res)}")
    if not ping_res.get("storageManager"):
        print("ERROR: QuickPush does not have MANAGE_EXTERNAL_STORAGE granted.", file=sys.stderr)
        return 1

    entries, _ = fetch_phone_index(serial, cfg.index_path)
    eligible, reject_counts = filter_and_sort_eligible(entries, cfg)

    total_eligible_bytes = sum(int(e.get("size") or 0) for e in eligible)
    total_eligible_gb = total_eligible_bytes / (1024**3)

    index_sdr = 0
    index_hdr_pq = 0
    index_hlg = 0
    by_year_counts: Counter[int] = Counter()
    by_year_bytes: Counter[int] = Counter()

    for e in eligible:
        ct = e.get("colorTransfer")
        if ct == 6:
            index_hdr_pq += 1
        elif ct == 7:
            index_hlg += 1
        else:
            index_sdr += 1
        ts_ms = int(e.get("dateTaken") or 0)
        yr = datetime.datetime.fromtimestamp(ts_ms / 1000.0).year if ts_ms > 0 else 1970
        by_year_counts[yr] += 1
        by_year_bytes[yr] += int(e.get("size") or 0)

    print("\n" + "=" * 80)
    print("PHASE 0 — GALLERY SLIMMER SURVEY (READ-ONLY)")
    print("=" * 80)
    print(f"Total videos in DCIM/Camera/ : {len(entries)}")
    print(f"Eligible 4K@60 videos        : {len(eligible)}")
    print(f"Rejected videos breakdown    : {dict(reject_counts)}")
    print(f"Total eligible size          : {total_eligible_gb:.2f} GB ({total_eligible_bytes:,} bytes)")
    print(f"Estimated output at 25%      : {total_eligible_gb * 0.25:.2f} GB (est. saving: {total_eligible_gb * 0.75:.2f} GB)")
    print(f"Index SDR / HDR(PQ) / HLG    : SDR={index_sdr}, HDR10/10+(PQ)={index_hdr_pq}, HLG={index_hlg}")
    print("\nEligible breakdown by year:")
    for yr in sorted(by_year_counts.keys()):
        print(f"  {yr}: {by_year_counts[yr]:4d} videos | {by_year_bytes[yr] / (1024**3):7.2f} GB")

    samples = _pick_survey_samples(eligible, count=10)
    survey_dir = cfg.work_path / "survey_samples"
    survey_dir.mkdir(parents=True, exist_ok=True)

    print(f"\nPulling {len(samples)} sample files across years to {survey_dir} ...")
    hdr_probe_counts: Counter[str] = Counter()
    sample_reports: list[dict[str, Any]] = []

    for idx, s in enumerate(samples, 1):
        name = str(s["name"])
        remote_path = str(s["path"])
        local_path = survey_dir / name
        src_size = int(s["size"])
        ts_ms = int(s.get("dateTaken") or 0)
        dt_str = datetime.datetime.fromtimestamp(ts_ms / 1000.0).strftime("%Y-%m-%d %H:%M:%S")

        if not local_path.exists() or local_path.stat().st_size != src_size:
            dt_pull = adb_pull(serial, remote_path, local_path, preserve_times=True)
            mbps_pull = (src_size / (1024 * 1024)) / max(dt_pull, 0.001)
            pull_note = f"pulled in {dt_pull:.2f}s ({mbps_pull:.1f} MB/s)"
        else:
            pull_note = "cached locally"

        parsed = parse_mp4_file(local_path)
        pinfo = probe_video(local_path, check_hdr10plus=True)
        hdr_probe_counts[pinfo.hdr] += 1

        top_boxes = [(b.type_str, b.size, b.header_size) for b in parsed.boxes]
        moov = parsed.find_top(b"moov")
        moov_children = [(c.type_str, c.size) for c in (moov.children or [])] if moov else []

        udta = moov.find_first(b"udta") if moov else None
        udta_children = [(c.type_str, c.size) for c in (udta.children or [])] if udta else []
        udta_trailing_len = len(udta.trailing_bytes) if udta else 0

        meta = moov.find_first(b"meta") if moov else None
        meta_children = inspect_meta_child_types(meta) if meta else []

        moov_roundtrip_exact = False
        if moov is not None:
            with open(local_path, "rb") as fp:
                fp.seek(moov.offset)
                orig_moov_bytes = fp.read(moov.size)
            re_moov_bytes = serialize(moov)
            moov_roundtrip_exact = orig_moov_bytes == re_moov_bytes

        trak_summaries = []
        if moov and moov.children:
            for c in moov.children:
                if c.type == b"trak":
                    mdia = c.find_first(b"mdia")
                    hdlr = mdia.find_first(b"hdlr") if mdia else None
                    htype = (
                        hdlr.payload[8:12].decode("latin-1", errors="replace")
                        if (hdlr and hdlr.payload and len(hdlr.payload) >= 12)
                        else "?"
                    )
                    t_udta = c.find_first(b"udta")
                    t_udta_kids = [k.type_str for k in (t_udta.children or [])] if t_udta else []
                    trak_summaries.append(f"trak({htype}, udta={t_udta_kids})")

        trailer_len = len(parsed.trailer)
        trailer_first64 = _fmt_bytes_hex_ascii(parsed.trailer[:64]) if trailer_len > 0 else "none"
        trailer_last64 = _fmt_bytes_hex_ascii(parsed.trailer[-64:]) if trailer_len > 0 else "none"

        streams_desc = [
            f"{st.get('index')}:{st.get('codec_type')}/{st.get('codec_name')}"
            for st in (pinfo.raw.get("streams") or [])
        ]

        print(f"\n--- Sample {idx}/{len(samples)}: {name} ({dt_str}, {src_size / (1024**2):.1f} MB, {pull_note}) ---")
        print(f"  Top-level boxes : {top_boxes}")
        print(f"  moov children   : {moov_children} | moov round-trip exact: {moov_roundtrip_exact}")
        print(f"  moov/udta kids  : {udta_children} (trailing={udta_trailing_len}B)")
        print(f"  moov/meta kids  : {meta_children} (size={meta.size if meta else 0}B)")
        print(f"  trak details    : {trak_summaries}")
        print(f"  Trailer         : {trailer_len} bytes at offset {parsed.trailer_offset}")
        if trailer_len > 0:
            print(f"    first <=64B   : {trailer_first64}")
            print(f"    last  <=64B   : {trailer_last64}")
        print(
            f"  Streams & Color : streams={streams_desc} | {pinfo.width}x{pinfo.height}@{pinfo.fps:.2f}fps "
            f"| pix_fmt={pinfo.pix_fmt} | rot={pinfo.rotation_deg}deg "
            f"| color=({pinfo.color_primaries}/{pinfo.color_transfer}/{pinfo.color_space}/{pinfo.color_range}) "
            f"| HDR={pinfo.hdr}"
        )

        sample_reports.append(
            {
                "name": name,
                "date": dt_str,
                "size_mb": round(src_size / (1024**2), 2),
                "top_boxes": top_boxes,
                "moov_children": moov_children,
                "moov_roundtrip_exact": moov_roundtrip_exact,
                "udta_children": udta_children,
                "meta_children": meta_children,
                "trak_summaries": trak_summaries,
                "trailer_len": trailer_len,
                "trailer_first64": trailer_first64,
                "trailer_last64": trailer_last64,
                "streams": streams_desc,
                "hdr": pinfo.hdr,
                "pix_fmt": pinfo.pix_fmt,
                "rotation_deg": pinfo.rotation_deg,
                "color": f"{pinfo.color_primaries}/{pinfo.color_transfer}/{pinfo.color_space}/{pinfo.color_range}",
            }
        )

    print("\n" + "=" * 80)
    print(f"Sampled HDR breakdown (from ffprobe frame side-data): {dict(hdr_probe_counts)}")
    print("=" * 80)

    out_report_path = cfg.work_path / "survey_report.json"
    out_report_path.write_text(
        json.dumps(
            {
                "total_camera_videos": len(entries),
                "eligible_count": len(eligible),
                "eligible_bytes": total_eligible_bytes,
                "eligible_gb": round(total_eligible_gb, 2),
                "est_output_gb_at_25pct": round(total_eligible_gb * 0.25, 2),
                "reject_counts": reject_counts,
                "index_color_split": {
                    "sdr": index_sdr,
                    "hdr_pq": index_hdr_pq,
                    "hlg": index_hlg,
                },
                "sampled_hdr_split": dict(hdr_probe_counts),
                "samples": sample_reports,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"Saved full survey JSON to {out_report_path}")
    return 0


def cmd_bench(
    cfg: SlimmerConfig,
    files: list[str],
    cq_str: str,
    push_pilot: bool,
) -> int:
    setup_logger(cfg.logs_dir, console=True)
    cq_values = [int(x.strip()) for x in cq_str.split(",") if x.strip()]
    bench_root = cfg.work_path / "bench"
    bench_root.mkdir(parents=True, exist_ok=True)

    serial = resolve_serial(cfg, log_cmd=False) if push_pilot else None
    if push_pilot and serial:
        adb_shell(serial, f"mkdir -p {shell_quote(PILOT_REMOTE_DIR)}", timeout=20.0)

    all_results: list[dict[str, Any]] = []
    src_paths = [Path(f).resolve() for f in files]
    for sp in src_paths:
        if not sp.exists():
            print(f"ERROR: Benchmark input file not found: {sp}", file=sys.stderr)
            return 1

    print("=" * 100)
    print(f"PHASE 1 — BENCHMARKING {len(src_paths)} CLIP(S) AT CQ={cq_values} (preset=p7, tune={cfg.tune})")
    print("=" * 100)

    for src_path in src_paths:
        pinfo = probe_video(src_path, check_hdr10plus=True)
        src_size = src_path.stat().st_size
        src_mbps = (src_size * 8.0) / max(pinfo.format_duration_s, 0.001) / 1e6
        print(
            f"\nClip: {src_path.name} | codec={pinfo.codec_name} | {pinfo.width}x{pinfo.height}@{pinfo.fps:.2f}fps "
            f"| dur={pinfo.format_duration_s:.2f}s | {src_size / (1024**2):.1f} MB ({src_mbps:.1f} Mbps) "
            f"| HDR={pinfo.hdr} | rot={pinfo.rotation_deg}deg"
        )
        print(f"{'CQ':>4s} | {'Out MB':>8s} | {'Mbps':>7s} | {'Saved %':>8s} | {'VMAF':>7s} | {'Enc FPS':>8s} | {'MetaDiff':>8s}")
        print("-" * 72)

        for cq in cq_values:
            clip_dir = bench_root / f"{src_path.stem}_cq{cq}"
            clip_dir.mkdir(parents=True, exist_ok=True)
            enc_path = clip_dir / "enc.mp4"
            final_path = clip_dir / f"{src_path.stem}_cq{cq}.mp4"

            dt_enc = run_encode(
                src_path,
                enc_path,
                pinfo,
                cfg,
                cq_override=cq,
                split_mode_override=cfg.split_encode_mode,
            )
            transplant_metadata(src_path, enc_path, final_path)
            mdiffs = meta_diff(src_path, final_path)

            out_size = final_path.stat().st_size
            out_mb = out_size / (1024 * 1024)
            out_mbps = (out_size * 8.0) / max(pinfo.format_duration_s, 0.001) / 1e6
            saved_pct = (1.0 - (out_size / src_size)) * 100.0
            enc_fps = pinfo.nb_frames / max(dt_enc, 0.001)

            if pinfo.hdr == "sdr":
                try:
                    vmaf_val = compute_sampled_vmaf(src_path, final_path, pinfo.format_duration_s)
                    vmaf_str = f"{vmaf_val:7.2f}"
                except Exception:
                    vmaf_val = None
                    vmaf_str = "   ERR "
            else:
                vmaf_val = None
                vmaf_str = "N/A-HDR"

            diff_status = "PASS" if not mdiffs else f"FAIL({len(mdiffs)})"
            print(
                f"{cq:4d} | {out_mb:8.2f} | {out_mbps:7.2f} | {saved_pct:7.1f}% | "
                f"{vmaf_str} | {enc_fps:8.1f} | {diff_status:>8s}"
            )

            all_results.append(
                {
                    "clip": src_path.name,
                    "hdr": pinfo.hdr,
                    "src_mb": round(src_size / (1024 * 1024), 2),
                    "src_mbps": round(src_mbps, 2),
                    "cq": cq,
                    "out_mb": round(out_mb, 2),
                    "out_mbps": round(out_mbps, 2),
                    "saved_pct": round(saved_pct, 1),
                    "vmaf": round(vmaf_val, 2) if vmaf_val is not None else None,
                    "enc_fps": round(enc_fps, 1),
                    "enc_sec": round(dt_enc, 2),
                    "meta_diff_empty": len(mdiffs) == 0,
                }
            )

            # Push output to /sdcard/DCIM/SlimmerPilot/ for Gallery playback verification
            if push_pilot and serial:
                remote_pilot = f"{PILOT_REMOTE_DIR}/bench_cq{cq}_{src_path.name}"
                adb_push(serial, final_path, remote_pilot, timeout=600.0)
                content_call(serial, "rescan", [("path", "s", remote_pilot)], timeout=60.0)
                print(f"     -> Pushed to phone: {remote_pilot}")

    # Split-mode throughput comparison on the first two clips (or first clip duplicated)
    pair = src_paths[:2] if len(src_paths) >= 2 else [src_paths[0], src_paths[0]]
    p0 = probe_video(pair[0], check_hdr10plus=False)
    p1 = probe_video(pair[1], check_hdr10plus=False)
    total_pair_frames = p0.nb_frames + p1.nb_frames

    print("\n" + "=" * 100)
    print(f"SPLIT MODE & PARALLELISM BENCHMARK ON 2 CLIPS ({pair[0].name} + {pair[1].name}, {total_pair_frames} frames)")
    print("=" * 100)

    split_bench: dict[str, Any] = {}

    # Mode A: split_encode_mode=disabled with 2 parallel jobs
    t0 = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(
            run_encode,
            pair[0],
            bench_root / "par_disabled_1.mp4",
            p0,
            cfg,
            cq_override=cfg.cq_sdr,
            split_mode_override="disabled",
        )
        f2 = pool.submit(
            run_encode,
            pair[1],
            bench_root / "par_disabled_2.mp4",
            p1,
            cfg,
            cq_override=cfg.cq_sdr,
            split_mode_override="disabled",
        )
        f1.result()
        f2.result()
    dt_par_disabled = time.perf_counter() - t0
    fps_par_disabled = total_pair_frames / max(dt_par_disabled, 0.001)
    print(f"  1) split_encode_mode=disabled × 2 parallel jobs : {dt_par_disabled:6.2f}s ({fps_par_disabled:6.1f} aggregate fps)")
    split_bench["disabled_x2_parallel"] = {"sec": round(dt_par_disabled, 2), "fps": round(fps_par_disabled, 1)}

    # Mode B: split_encode_mode=auto with 1 sequential job at a time
    t0 = time.perf_counter()
    run_encode(pair[0], bench_root / "seq_auto_1.mp4", p0, cfg, cq_override=cfg.cq_sdr, split_mode_override="auto")
    run_encode(pair[1], bench_root / "seq_auto_2.mp4", p1, cfg, cq_override=cfg.cq_sdr, split_mode_override="auto")
    dt_seq_auto = time.perf_counter() - t0
    fps_seq_auto = total_pair_frames / max(dt_seq_auto, 0.001)
    print(f"  2) split_encode_mode=auto     × 1 job sequential: {dt_seq_auto:6.2f}s ({fps_seq_auto:6.1f} aggregate fps)")
    split_bench["auto_x1_sequential"] = {"sec": round(dt_seq_auto, 2), "fps": round(fps_seq_auto, 1)}

    # Mode C: split_encode_mode=2 with 1 sequential job at a time
    t0 = time.perf_counter()
    run_encode(pair[0], bench_root / "seq_split2_1.mp4", p0, cfg, cq_override=cfg.cq_sdr, split_mode_override="2")
    run_encode(pair[1], bench_root / "seq_split2_2.mp4", p1, cfg, cq_override=cfg.cq_sdr, split_mode_override="2")
    dt_seq_split2 = time.perf_counter() - t0
    fps_seq_split2 = total_pair_frames / max(dt_seq_split2, 0.001)
    print(f"  3) split_encode_mode=2        × 1 job sequential: {dt_seq_split2:6.2f}s ({fps_seq_split2:6.1f} aggregate fps)")
    split_bench["split2_x1_sequential"] = {"sec": round(dt_seq_split2, 2), "fps": round(fps_seq_split2, 1)}

    bench_json_path = cfg.work_path / "bench_report.json"
    bench_json_path.write_text(
        json.dumps({"cq_bench": all_results, "split_bench": split_bench}, indent=2),
        encoding="utf-8",
    )
    print(f"\nSaved full benchmark report to {bench_json_path}")
    return 0


def cmd_status(cfg: SlimmerConfig) -> int:
    journal = Journal(cfg.db_path)
    counts = journal.state_counts()
    stats = journal.summary_stats()
    print("Gallery Slimmer Status:")
    print(f"  State counts : {counts}")
    print(f"  Queue        : {stats['queueCount']} videos ({stats['queueBytes'] / (1024**3):.2f} GB)")
    print(f"  Done         : {stats['doneCount']} videos")
    print(
        f"  Bytes        : {stats['bytesBefore'] / (1024**3):.2f} GB -> {stats['bytesAfter'] / (1024**3):.2f} GB "
        f"(Saved {(stats['bytesBefore'] - stats['bytesAfter']) / (1024**3):.2f} GB)"
    )
    return 0


def cmd_list(cfg: SlimmerConfig, state: str) -> int:
    journal = Journal(cfg.db_path)
    rows = journal.list_by_state(state.upper())
    print(f"Jobs in state {state.upper()} ({len(rows)}):")
    for r in rows:
        print(
            f"  #{r['id']:4d} | {r['name']} | {r['src_size'] / (1024**2):7.1f} MB | "
            f"attempts={r['attempts']} | err={r['error'] or r['skip_reason'] or ''}"
        )
    return 0


def cmd_retry(cfg: SlimmerConfig, job_id: int) -> int:
    setup_logger(cfg.logs_dir, console=True)
    journal = Journal(cfg.db_path)
    job = journal.get_job(job_id)
    if job is None:
        print(f"ERROR: Job #{job_id} not found.", file=sys.stderr)
        return 1
    if job["state"] not in ("NEEDS_REVIEW", "FAILED"):
        print(f"ERROR: Job #{job_id} is in state {job['state']} (must be NEEDS_REVIEW or FAILED).", file=sys.stderr)
        return 1
    journal.transition(job_id, "PENDING", attempts=0, error=None, skip_reason=None)
    print(f"Job #{job_id} ({job['name']}) reset to PENDING (attempts=0).")
    return 0


def cmd_restore(cfg: SlimmerConfig, job_id: int) -> int:
    setup_logger(cfg.logs_dir, console=True)
    serial = resolve_serial(cfg, log_cmd=True)
    if not serial:
        print("ERROR: Galaxy S23+ is not connected over USB.", file=sys.stderr)
        return 1
    journal = Journal(cfg.db_path)
    restore_job_from_archive(serial, cfg, journal, job_id)
    print(f"Job #{job_id} restored from archive to phone.")
    return 0


def cmd_pilot_clean(cfg: SlimmerConfig) -> int:
    setup_logger(cfg.logs_dir, console=True)
    serial = resolve_serial(cfg, log_cmd=True)
    if not serial:
        print("ERROR: Galaxy S23+ is not connected over USB.", file=sys.stderr)
        return 1
    res = content_call(serial, "pilotClean", timeout=60.0)
    print(f"pilot-clean result: {json.dumps(res)}")
    return 0 if res.get("ok") else 1


def cmd_preview(cfg: SlimmerConfig, job_id: int, push: bool) -> int:
    setup_logger(cfg.logs_dir, console=True)
    journal = Journal(cfg.db_path)
    job = journal.get_job(job_id)
    if job is None:
        print(f"ERROR: Job #{job_id} not found.", file=sys.stderr)
        return 1
    pdir = generate_job_preview(cfg, job, force=True)
    print(f"Preview generated at {pdir}")
    if push:
        serial = resolve_serial(cfg, log_cmd=True)
        if not serial:
            print("WARN: Phone not connected over USB; skipping push.", file=sys.stderr)
            return 0
        remote_dir = push_preview_to_phone(serial, job_id, pdir)
        print(f"Pushed preview to {remote_dir}")
    return 0


def cmd_service(cfg: SlimmerConfig) -> int:
    setup_logger(cfg.logs_dir, console=False)
    journal = Journal(cfg.db_path)
    pipeline = SlimmerPipeline(cfg, journal)
    return pipeline.run_service_forever()


def cmd_run_once(cfg: SlimmerConfig, max_jobs: int | None) -> int:
    setup_logger(cfg.logs_dir, console=True)
    journal = Journal(cfg.db_path)
    pipeline = SlimmerPipeline(cfg, journal)
    done = pipeline.run_Batch_or_Pilot_Session(max_jobs=max_jobs)
    print(f"Session finished ({done} job(s) completed).")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="slimmer", description="QuickPush Gallery Slimmer")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("service", help="Run background service loop")

    p_once = sub.add_parser("run-once", help="Run pipeline until pilot_limit or max-jobs reached")
    p_once.add_argument("--max-jobs", type=int, default=None, help="Max jobs to finish in this run")

    sub.add_parser("survey", help="Phase 0 read-only survey")

    p_bench = sub.add_parser("bench", help="Phase 1 benchmark CQ levels and split modes")
    p_bench.add_argument("files", nargs="+", help="Input MP4 file(s) to benchmark")
    p_bench.add_argument("--cq", default="24,28,32,36", help="Comma-separated CQ values")
    p_bench.add_argument("--push-pilot", action="store_true", help="Push CQ=first encodes to /sdcard/DCIM/SlimmerPilot/")

    sub.add_parser("status", help="Print journal counts and totals")

    p_list = sub.add_parser("list", help="List jobs in a state")
    p_list.add_argument("state", help="Job state name")

    p_retry = sub.add_parser("retry", help="Reset a NEEDS_REVIEW/FAILED job to PENDING")
    p_retry.add_argument("jobid", type=int, help="Job ID")

    p_restore = sub.add_parser("restore", help="Restore archived original to phone")
    p_restore.add_argument("jobid", type=int, help="Job ID")

    sub.add_parser("pilot-clean", help="Delete /sdcard/DCIM/SlimmerPilot/* via provider + rescan")

    p_prev = sub.add_parser("preview", help="Generate visual comparison preview for a job (and push if connected)")
    p_prev.add_argument("jobid", type=int, help="Job ID")
    p_prev.add_argument("--no-push", action="store_true", help="Only generate locally on PC")

    args = parser.parse_args(argv)
    cfg = load_config()

    if args.cmd == "service":
        return cmd_service(cfg)
    if args.cmd == "run-once":
        return cmd_run_once(cfg, args.max_jobs)
    if args.cmd == "survey":
        return cmd_survey(cfg)
    if args.cmd == "bench":
        return cmd_bench(cfg, args.files, args.cq, args.push_pilot)
    if args.cmd == "status":
        return cmd_status(cfg)
    if args.cmd == "list":
        return cmd_list(cfg, args.state)
    if args.cmd == "retry":
        return cmd_retry(cfg, args.jobid)
    if args.cmd == "restore":
        return cmd_restore(cfg, args.jobid)
    if args.cmd == "pilot-clean":
        return cmd_pilot_clean(cfg)
    if args.cmd == "preview":
        return cmd_preview(cfg, args.jobid, push=not args.no_push)
    return 0


if __name__ == "__main__":
    sys.exit(main())
