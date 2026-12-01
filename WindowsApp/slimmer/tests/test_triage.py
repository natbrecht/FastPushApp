"""Unit tests for interactive triage (journal, verify overrides, pipeline actions, payload limits)."""
from __future__ import annotations

import base64
import gzip
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from slimmer.config import SlimmerConfig
from slimmer.journal import Journal, TRIAGE_STATES
from slimmer.pipeline import SlimmerPipeline, encode_report_b64, encode_report_payload
from slimmer.preview import can_preview_job, generate_job_preview, pick_preview_timestamps
from slimmer.probe import VideoProbeInfo
from slimmer.recovery import run_recovery
from slimmer.verify import VerificationResult, verify_encoded_file


def _make_cfg(root: Path) -> SlimmerConfig:
    return SlimmerConfig(
        archive_dir=str(root / "archive"),
        work_dir=str(root / "work"),
    )


def _dummy_probe(
    width: int = 1920,
    height: int = 1080,
    hdr: str = "sdr",
    codec_name: str = "h264",
    pix_fmt: str = "yuv420p",
    is_10bit: bool = False,
) -> VideoProbeInfo:
    return VideoProbeInfo(
        raw={},
        video_stream={"codec_name": codec_name},
        audio_stream={"codec_name": "aac", "sample_rate": "48000", "channels": 2},
        other_streams=[],
        codec_name=codec_name,
        width=width,
        height=height,
        pix_fmt=pix_fmt,
        is_10bit=is_10bit,
        color_primaries="bt709",
        color_transfer="bt709",
        color_space="bt709",
        color_range="tv",
        hdr=hdr,
        timescale=90000,
        nb_frames=600,
        fps=59.94,
        video_duration_s=10.0,
        format_duration_s=10.0,
        rotation_deg=0,
    )


class TestInteractiveTriage(unittest.TestCase):
    def test_legacy_db_migration_adds_triage_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    media_id INTEGER NOT NULL,
                    phone_path TEXT NOT NULL,
                    name TEXT NOT NULL,
                    src_size INTEGER NOT NULL,
                    date_taken INTEGER NOT NULL,
                    phone_mtime TEXT,
                    src_sha256 TEXT,
                    archive_path TEXT,
                    hdr TEXT,
                    cq INTEGER,
                    out_path TEXT,
                    out_size INTEGER,
                    out_sha256 TEXT,
                    vmaf REAL,
                    state TEXT NOT NULL,
                    skip_reason TEXT,
                    error TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                INSERT INTO jobs (
                    media_id, phone_path, name, src_size, date_taken,
                    hdr, cq, vmaf, state, error, created_at, updated_at
                ) VALUES (
                    101, '/storage/emulated/0/DCIM/Camera/a.mp4', 'a.mp4', 50000000, 1700000000000,
                    'sdr', 24, 91.4, 'NEEDS_REVIEW', 'low_vmaf:91.40', 1000, 2000
                );
                """
            )
            conn.commit()
            conn.close()

            j = Journal(db_path)
            try:
                cols = {r[1] for r in j._conn.execute("PRAGMA table_info(jobs)").fetchall()}
                self.assertIn("cq_override", cols)
                self.assertIn("force_accept", cols)
                self.assertIn("triaged_dismissed", cols)

                stats = j.summary_stats()
                self.assertEqual(stats["triageCounts"]["NEEDS_REVIEW"], 1)
                self.assertEqual(len(stats["triage"]), 1)
                self.assertTrue(stats["triage"][0]["canForceAccept"])
                self.assertTrue(stats["triage"][0]["canRetryLowerCq"])
                self.assertFalse(stats["triage"][0]["canRetryHigherCq"])
            finally:
                j.close()

    def test_summary_stats_ordering_flags_and_dismiss(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_cfg(root)
            j = Journal(cfg.db_path)
            try:
                pipe = SlimmerPipeline(cfg, j)

                j1 = j.upsert_pending(1, "/p/vmaf.mp4", "vmaf.mp4", 100_000_000, 1000)["id"]
                j.transition(j1, "NEEDS_REVIEW", hdr="sdr", cq=24, out_size=40_000_000, vmaf=90.5, error="low_vmaf:90.50")
                pipe.add_alert("vmaf.mp4", "Verify failed: low_vmaf:90.50")

                j2 = j.upsert_pending(2, "/p/meta.mp4", "meta.mp4", 100_000_000, 2000)["id"]
                j.transition(j2, "NEEDS_REVIEW", hdr="sdr", cq=24, error="metadata_diff")

                j3 = j.upsert_pending(3, "/p/fail.mp4", "fail.mp4", 100_000_000, 3000)["id"]
                j.transition(j3, "FAILED", error="encode_error", attempts=3)

                j4 = j.upsert_pending(4, "/p/keep.mp4", "keep.mp4", 100_000_000, 4000)["id"]
                j.transition(j4, "KEEP_ORIGINAL", hdr="sdr", cq=24, out_size=96_000_000, vmaf=97.0, skip_reason="saving_too_low:4.0%")

                j5 = j.upsert_pending(5, "/p/skip.mp4", "skip.mp4", 100_000_000, 5000)["id"]
                j.transition(j5, "SKIPPED", skip_reason="unexpected_tracks")

                j6 = j.upsert_pending(6, "/p/done.mp4", "done.mp4", 100_000_000, 6000)["id"]
                j.transition(j6, "DONE", out_size=30_000_000)

                stats = j.summary_stats()
                self.assertEqual(
                    stats["triageCounts"],
                    {"NEEDS_REVIEW": 2, "FAILED": 1, "KEEP_ORIGINAL": 1, "SKIPPED": 1},
                )
                states_order = [item["state"] for item in stats["triage"]]
                self.assertEqual(
                    states_order,
                    ["NEEDS_REVIEW", "NEEDS_REVIEW", "FAILED", "KEEP_ORIGINAL", "SKIPPED"],
                )

                by_id = {item["id"]: item for item in stats["triage"]}
                self.assertTrue(by_id[j1]["canForceAccept"])
                self.assertTrue(by_id[j1]["canRetryLowerCq"])
                self.assertFalse(by_id[j2]["canForceAccept"])
                self.assertFalse(by_id[j2]["canRetryLowerCq"])
                self.assertFalse(by_id[j3]["canForceAccept"])
                self.assertTrue(by_id[j4]["canForceAccept"])
                self.assertTrue(by_id[j4]["canRetryHigherCq"])
                self.assertFalse(by_id[j5]["canForceAccept"])

                # Dismiss j1 -> disappears from triage, errors, and session_alerts
                pipe._execute_triage_action({"reqId": "r1", "jobId": j1, "action": "dismiss"})
                payload = pipe.build_report_payload("idle")
                self.assertEqual(payload["triageCounts"]["NEEDS_REVIEW"], 1)
                self.assertNotIn("vmaf.mp4", {e["name"] for e in payload["errors"]})
                self.assertEqual(payload["triageAck"], ["r1"])

                # Dismiss remaining via ALL
                pipe._execute_triage_action({"reqId": "r2", "jobId": 0, "action": "dismiss_state", "targetState": "ALL"})
                stats_after = j.summary_stats()
                for st in TRIAGE_STATES:
                    self.assertEqual(stats_after["triageCounts"][st], 0)
                self.assertEqual(stats_after["triage"], [])
                self.assertEqual(stats_after["errors"], [])
            finally:
                j.close()

    def test_triage_retry_routes_and_cq_steps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_cfg(root)
            (root / "archive").mkdir(parents=True, exist_ok=True)
            arc_file = root / "archive" / "v.mp4"
            arc_file.write_bytes(b"src")

            j = Journal(cfg.db_path)
            try:
                pipe = SlimmerPipeline(cfg, j)

                # Job with archive file -> PULLED
                j1 = j.upsert_pending(1, "/p/v1.mp4", "v1.mp4", 1000, 1000)["id"]
                j.transition(j1, "FAILED", archive_path=str(arc_file), error="encode_error", attempts=3)
                pipe._execute_triage_action({"reqId": "a1", "jobId": j1, "action": "retry"})
                row1 = j.get_job(j1)
                self.assertEqual(row1["state"], "PULLED")
                self.assertEqual(row1["attempts"], 0)
                self.assertIsNone(row1["error"])
                self.assertIsNone(row1["cq_override"])

                # Job without archive -> PENDING
                j2 = j.upsert_pending(2, "/p/v2.mp4", "v2.mp4", 1000, 2000)["id"]
                j.transition(j2, "FAILED", error="pull_sha256_mismatch", attempts=3)
                pipe._execute_triage_action({"reqId": "a2", "jobId": j2, "action": "retry"})
                self.assertEqual(j.get_job(j2)["state"], "PENDING")

                # Lower CQ step (22 -> 18, clamped at 10)
                j3 = j.upsert_pending(3, "/p/v3.mp4", "v3.mp4", 1000, 3000)["id"]
                j.transition(j3, "NEEDS_REVIEW", archive_path=str(arc_file), cq=22, hdr="sdr", error="low_vmaf:90.0")
                pipe._execute_triage_action({"reqId": "a3", "jobId": j3, "action": "retry_lower_cq"})
                row3 = j.get_job(j3)
                self.assertEqual(row3["state"], "PULLED")
                self.assertEqual(row3["cq_override"], 18)

                # Higher CQ step (24 -> 28)
                j4 = j.upsert_pending(4, "/p/v4.mp4", "v4.mp4", 1000, 4000)["id"]
                j.transition(j4, "KEEP_ORIGINAL", archive_path=str(arc_file), cq=24, hdr="sdr", skip_reason="saving_too_low:2%")
                pipe._execute_triage_action({"reqId": "a4", "jobId": j4, "action": "retry_higher_cq"})
                row4 = j.get_job(j4)
                self.assertEqual(row4["state"], "PULLED")
                self.assertEqual(row4["cq_override"], 28)
            finally:
                j.close()

    def test_force_accept_safety_and_promotion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_cfg(root)
            (root / "archive").mkdir(parents=True, exist_ok=True)
            arc_file = root / "archive" / "keep.mp4"
            arc_file.write_bytes(b"origdata")

            j = Journal(cfg.db_path)
            try:
                pipe = SlimmerPipeline(cfg, j)

                # 1. Structural error cannot be force-accepted
                bad_id = j.upsert_pending(1, "/p/bad.mp4", "bad.mp4", 1000, 1000)["id"]
                j.transition(bad_id, "NEEDS_REVIEW", archive_path=str(arc_file), error="metadata_diff")
                pipe._execute_triage_action({"reqId": "f1", "jobId": bad_id, "action": "force_accept"})
                self.assertEqual(j.get_job(bad_id)["state"], "NEEDS_REVIEW")
                self.assertIn("f1", pipe._acked_triage_req_ids)
                self.assertTrue(any("Cannot force-accept" in a["msg"] for a in pipe.session_alerts))

                # 2. KEEP_ORIGINAL with final.mp4 passing structural check -> VERIFIED
                keep_id = j.upsert_pending(2, "/p/keep.mp4", "keep.mp4", 1000, 2000)["id"]
                work_dir = cfg.work_path / str(keep_id)
                work_dir.mkdir(parents=True, exist_ok=True)
                final_file = work_dir / "final.mp4"
                final_file.write_bytes(b"encoded")
                (work_dir / "src.mp4").write_bytes(b"src")
                j.transition(
                    keep_id,
                    "KEEP_ORIGINAL",
                    archive_path=str(arc_file),
                    out_path=str(final_file),
                    out_size=950,
                    vmaf=96.5,
                    skip_reason="saving_too_low:5.0%",
                )

                with mock.patch("slimmer.pipeline.probe_video", return_value=_dummy_probe()), mock.patch(
                    "slimmer.pipeline.verify_encoded_file",
                    return_value=VerificationResult(
                        passed=True,
                        outcome_state="VERIFIED",
                        reason="ok",
                        out_size=950,
                        out_sha256="deadbeef",
                        vmaf=None,
                    ),
                ) as m_ver:
                    pipe._execute_triage_action({"reqId": "f2", "jobId": keep_id, "action": "force_accept"})
                    m_ver.assert_called_once()
                    kwargs = m_ver.call_args.kwargs
                    self.assertTrue(kwargs["allow_low_vmaf"])
                    self.assertTrue(kwargs["allow_low_saving"])
                    self.assertTrue(kwargs["skip_vmaf"])

                promoted = j.get_job(keep_id)
                self.assertEqual(promoted["state"], "VERIFIED")
                self.assertEqual(promoted["out_sha256"], "deadbeef")
                self.assertEqual(promoted["force_accept"], 1)
                self.assertAlmostEqual(promoted["vmaf"], 96.5)
                self.assertFalse((work_dir / "src.mp4").exists())

                # 3. Structural failure during force_accept verification blocks promotion
                low_vmaf_id = j.upsert_pending(3, "/p/lv.mp4", "lv.mp4", 1000, 3000)["id"]
                work_dir3 = cfg.work_path / str(low_vmaf_id)
                work_dir3.mkdir(parents=True, exist_ok=True)
                final3 = work_dir3 / "final.mp4"
                final3.write_bytes(b"corrupt")
                j.transition(
                    low_vmaf_id,
                    "NEEDS_REVIEW",
                    archive_path=str(arc_file),
                    out_path=str(final3),
                    error="low_vmaf:88.0",
                )
                with mock.patch("slimmer.pipeline.probe_video", return_value=_dummy_probe()), mock.patch(
                    "slimmer.pipeline.verify_encoded_file",
                    return_value=VerificationResult(
                        passed=False,
                        outcome_state="NEEDS_REVIEW",
                        reason="decode_error",
                        vmaf=None,
                        out_size=0,
                        out_sha256="",
                    ),
                ):
                    pipe._execute_triage_action({"reqId": "f3", "jobId": low_vmaf_id, "action": "force_accept"})
                blocked = j.get_job(low_vmaf_id)
                self.assertEqual(blocked["state"], "NEEDS_REVIEW")
                self.assertEqual(blocked["error"], "decode_error")
                self.assertEqual(blocked["force_accept"], 0)

                # 4. Missing final.mp4 falls back to re-encoding with force_accept=1
                miss_id = j.upsert_pending(4, "/p/miss.mp4", "miss.mp4", 1000, 4000)["id"]
                j.transition(miss_id, "KEEP_ORIGINAL", archive_path=str(arc_file), skip_reason="saving_too_low:2%")
                pipe._execute_triage_action({"reqId": "f4", "jobId": miss_id, "action": "force_accept"})
                requeued = j.get_job(miss_id)
                self.assertEqual(requeued["state"], "PULLED")
                self.assertEqual(requeued["force_accept"], 1)
            finally:
                j.close()

    def test_swap_readback_fast_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_cfg(root)
            j = Journal(cfg.db_path)
            try:
                pipe = SlimmerPipeline(cfg, j)
                pipe.serial = "TESTSERIAL"
                pipe.connected = True

                jid = j.upsert_pending(10, "/storage/emulated/0/DCIM/Camera/x.mp4", "x.mp4", 1000, 1000)["id"]
                j.transition(
                    jid,
                    "NEEDS_REVIEW",
                    out_path=str(root / "work" / str(jid) / "final.mp4"),
                    out_size=400,
                    out_sha256="abc123",
                    error="row_readback_failed:timeout",
                )
                with mock.patch("slimmer.pipeline.remote_sha256", return_value="abc123"), mock.patch(
                    "slimmer.pipeline.finish_job_on_phone", return_value="DONE"
                ) as m_fin:
                    pipe._execute_triage_action({"reqId": "sr1", "jobId": jid, "action": "retry"})
                    m_fin.assert_called_once()
                    self.assertEqual(m_fin.call_args.kwargs["start_at_step"], 8)
            finally:
                j.close()

    def test_encode_honors_cq_override_and_force_accept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_cfg(root)
            (root / "archive").mkdir(parents=True, exist_ok=True)
            arc_file = root / "archive" / "vid.mp4"
            arc_file.write_bytes(b"src")

            j = Journal(cfg.db_path)
            try:
                pipe = SlimmerPipeline(cfg, j)
                jid = j.upsert_pending(11, "/p/vid.mp4", "vid.mp4", 1000, 1000)["id"]
                j.transition(jid, "PULLED", archive_path=str(arc_file))
                j.apply_triage_retry(jid, "PULLED", cq_override=16, force_accept=True)
                claimed = j.claim_next(("PULLED",), "ENCODING")
                assert claimed is not None

                with mock.patch("slimmer.pipeline.probe_video", return_value=_dummy_probe(1920, 1080)), mock.patch(
                    "slimmer.pipeline.run_encode"
                ) as m_enc, mock.patch(
                    "slimmer.pipeline.transplant_metadata",
                    side_effect=lambda src, enc, fin: Path(fin).write_bytes(b"av1"),
                ), mock.patch(
                    "slimmer.pipeline.verify_encoded_file",
                    return_value=VerificationResult(
                        passed=True,
                        outcome_state="VERIFIED",
                        reason="ok",
                        out_size=800,
                        out_sha256="cafebabe",
                        vmaf=92.0,
                    ),
                ) as m_ver:
                    res_state = pipe.encode_transplant_verify_one(claimed)
                    self.assertEqual(res_state, "VERIFIED")
                    self.assertEqual(m_enc.call_args.kwargs["cq_override"], 16)
                    self.assertTrue(m_ver.call_args.kwargs["allow_low_vmaf"])
                    self.assertTrue(m_ver.call_args.kwargs["allow_low_saving"])
            finally:
                j.close()

    def test_verify_encoded_file_override_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_cfg(root)
            src = root / "src.mp4"
            out = root / "out.mp4"
            src.write_bytes(b"x" * 1000)
            out.write_bytes(b"y" * 950)  # Only 5% saving (< 15% gate)

            src_p = _dummy_probe(1920, 1080, codec_name="h264", pix_fmt="yuv420p", is_10bit=False)
            out_p = _dummy_probe(1920, 1080, codec_name="av1", pix_fmt="yuv420p10le", is_10bit=True)

            with mock.patch("slimmer.verify.probe_video", return_value=out_p), mock.patch(
                "slimmer.verify.count_packets", return_value=600
            ), mock.patch("slimmer.verify.run_full_cuda_decode", return_value=(True, "")), mock.patch(
                "slimmer.verify.meta_diff", return_value=[]
            ), mock.patch("slimmer.verify.compute_full_vmaf", return_value=(70.0, 60.0)):
                # Default strict: check 7 VMAF fires before check 8 saving -> NEEDS_REVIEW (low_vmaf)
                res_low_vmaf = verify_encoded_file(src, out, cfg, src_probe=src_p)
                self.assertFalse(res_low_vmaf.passed)
                self.assertEqual(res_low_vmaf.outcome_state, "NEEDS_REVIEW")
                self.assertTrue(res_low_vmaf.reason.startswith("low_vmaf:"))

                # Allow low VMAF only -> hits check 8 saving_below_min -> KEEP_ORIGINAL
                res_keep = verify_encoded_file(src, out, cfg, src_probe=src_p, allow_low_vmaf=True)
                self.assertFalse(res_keep.passed)
                self.assertEqual(res_keep.outcome_state, "KEEP_ORIGINAL")
                self.assertTrue(res_keep.reason.startswith("saving_below_min:"))

                # Allow both + skip_vmaf -> VERIFIED
                res_accept = verify_encoded_file(
                    src,
                    out,
                    cfg,
                    src_probe=src_p,
                    allow_low_vmaf=True,
                    allow_low_saving=True,
                    skip_vmaf=True,
                )
                self.assertTrue(res_accept.passed)
                self.assertEqual(res_accept.outcome_state, "VERIFIED")
                self.assertIsNone(res_accept.vmaf)

    def test_idempotent_req_id_and_b64_size_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_cfg(root)
            j = Journal(cfg.db_path)
            try:
                pipe = SlimmerPipeline(cfg, j)
                jid = j.upsert_pending(1, "/p/x.mp4", "x.mp4", 1000, 1000)["id"]
                j.transition(jid, "FAILED", error="e1")

                act = {"reqId": "dup-1", "jobId": jid, "action": "dismiss"}
                self.assertTrue(pipe._enqueue_triage_actions([act]))
                # Run the queued action manually
                pending_act = pipe._pending_triage.pop(0)
                pipe._execute_triage_action(pending_act)
                # Duplicate reqId arriving again should NOT queue work and stays in ack
                self.assertFalse(pipe._enqueue_triage_actions([act]))
                self.assertEqual(len(pipe._pending_triage), 0)
                self.assertIn("dup-1", pipe._acked_triage_req_ids)

                huge_payload = {
                    "session": "idle",
                    "triageCounts": {"NEEDS_REVIEW": 120},
                    "triageAck": ["dup-1"],
                    "triage": [{"id": i, "name": f"VID_{i}_" + ("X" * 400), "reason": "low_vmaf:90.0"} for i in range(120)],
                    "recent": [{"id": i, "name": f"R_{i}_" + ("Y" * 400)} for i in range(100)],
                    "errors": [],
                }
                b64_str = encode_report_b64(huge_payload, max_b64_len=20_000)
                self.assertLessEqual(len(b64_str), 20_000)
                decoded = json.loads(base64.urlsafe_b64decode(b64_str.encode("ascii")).decode("utf-8"))
                self.assertEqual(decoded["triageCounts"], {"NEEDS_REVIEW": 120})
                self.assertEqual(decoded["triageAck"], ["dup-1"])

                gz_key, gz_b64 = encode_report_payload(huge_payload, compress=True, max_b64_len=24_000)
                self.assertEqual(gz_key, "gzb64")
                self.assertLessEqual(len(gz_b64), 24_000)
                gz_decoded = json.loads(
                    gzip.decompress(base64.urlsafe_b64decode(gz_b64.encode("ascii"))).decode("utf-8")
                )
                self.assertEqual(len(gz_decoded["triage"]), 120)
                self.assertEqual(len(gz_decoded["recent"]), 100)
            finally:
                j.close()

    def test_recovery_honors_force_accept_on_encoded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_cfg(root)
            (root / "archive").mkdir(parents=True, exist_ok=True)
            arc_file = root / "archive" / "rec.mp4"
            arc_file.write_bytes(b"src")

            j = Journal(cfg.db_path)
            try:
                jid = j.upsert_pending(12, "/p/rec.mp4", "rec.mp4", 1000, 1000)["id"]
                wdir = cfg.work_path / str(jid)
                wdir.mkdir(parents=True, exist_ok=True)
                (wdir / "src.mp4").write_bytes(b"src")
                (wdir / "enc.mp4").write_bytes(b"enc")
                j.transition(jid, "ENCODED", archive_path=str(arc_file), force_accept=1)

                with mock.patch("slimmer.recovery.transplant_metadata"), mock.patch(
                    "slimmer.recovery.verify_encoded_file",
                    return_value=VerificationResult(
                        passed=True,
                        outcome_state="VERIFIED",
                        reason="ok",
                        out_size=900,
                        out_sha256="f00d",
                        vmaf=None,
                    ),
                ) as m_ver:
                    run_recovery(cfg, j, serial=None)
                    self.assertTrue(m_ver.call_args.kwargs["allow_low_vmaf"])
                    self.assertTrue(m_ver.call_args.kwargs["allow_low_saving"])
                self.assertEqual(j.get_job(jid)["state"], "VERIFIED")
            finally:
                j.close()

    def test_preview_flag_action_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_cfg(root)
            (root / "archive").mkdir(parents=True, exist_ok=True)
            arc_file = root / "archive" / "vid.mp4"
            arc_file.write_bytes(b"src")

            j = Journal(cfg.db_path)
            try:
                pipe = SlimmerPipeline(cfg, j)
                pipe.serial = "TESTSERIAL"
                pipe.connected = True

                jid = j.upsert_pending(21, "/p/vid.mp4", "vid.mp4", 1000, 1000)["id"]
                wdir = cfg.work_path / str(jid)
                wdir.mkdir(parents=True, exist_ok=True)
                final_file = wdir / "final.mp4"
                final_file.write_bytes(b"out")

                j.transition(
                    jid,
                    "KEEP_ORIGINAL",
                    archive_path=str(arc_file),
                    out_path=str(final_file),
                    out_size=900,
                    skip_reason="saving_below_min:10.0%",
                )

                payload = pipe.build_report_payload("idle")
                self.assertEqual(len(payload["triage"]), 1)
                self.assertTrue(payload["triage"][0]["canPreview"])
                self.assertTrue(can_preview_job(cfg, j.get_job(jid)))

                fake_pdir = wdir / "preview"
                fake_pdir.mkdir(parents=True, exist_ok=True)
                (fake_pdir / "meta.json").write_text("{}", encoding="utf-8")

                with mock.patch("slimmer.pipeline.generate_job_preview", return_value=fake_pdir) as m_gen, mock.patch(
                    "slimmer.pipeline.push_preview_to_phone"
                ) as m_push:
                    pipe._execute_triage_action({"reqId": "pv1", "jobId": jid, "action": "preview"})
                    m_gen.assert_called_once()
                    m_push.assert_called_once_with("TESTSERIAL", jid, fake_pdir)
                self.assertIn("pv1", pipe._acked_triage_req_ids)

                with mock.patch("slimmer.pipeline.delete_phone_preview") as m_del:
                    pipe._execute_triage_action({"reqId": "dm1", "jobId": jid, "action": "dismiss"})
                    m_del.assert_called_once_with("TESTSERIAL", jid)
                self.assertFalse(fake_pdir.exists())
            finally:
                j.close()

    def test_preview_timestamps_and_ffmpeg_generation(self) -> None:
        self.assertEqual(pick_preview_timestamps(0.4), [0.0])
        self.assertEqual(pick_preview_timestamps(1.5), [0.75])
        ts_30 = pick_preview_timestamps(30.0)
        self.assertEqual(ts_30, [3.0, 15.0, 25.5])

        import shutil
        import subprocess
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not on PATH")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_cfg(root)
            (root / "archive").mkdir(parents=True, exist_ok=True)
            src_mp4 = root / "archive" / "sample.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=size=640x360:rate=30:duration=2.5",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src_mp4),
                ],
                check=True,
            )

            j = Journal(cfg.db_path)
            try:
                jid = j.upsert_pending(99, "/p/sample.mp4", "sample.mp4", src_mp4.stat().st_size, 1000)["id"]
                wdir = cfg.work_path / str(jid)
                wdir.mkdir(parents=True, exist_ok=True)
                final_mp4 = wdir / "final.mp4"
                shutil.copy2(src_mp4, final_mp4)
                j.transition(
                    jid,
                    "NEEDS_REVIEW",
                    archive_path=str(src_mp4),
                    out_path=str(final_mp4),
                    out_size=final_mp4.stat().st_size,
                    cq=36,
                    vmaf=88.5,
                    error="low_vmaf:88.5",
                )
                pdir = generate_job_preview(cfg, j.get_job(jid))
                meta = json.loads((pdir / "meta.json").read_text(encoding="utf-8"))
                self.assertEqual(len(meta["frames"]), 3)
                for idx in range(3):
                    self.assertTrue((pdir / f"orig_{idx}.jpg").is_file())
                    self.assertTrue((pdir / f"enc_{idx}.jpg").is_file())
                self.assertEqual(meta["clipFile"], "compare.mp4")
                self.assertTrue((pdir / "compare.mp4").is_file())
            finally:
                j.close()


if __name__ == "__main__":
    unittest.main()
