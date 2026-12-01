"""cq40-ladder: start at CQ 40, step down on bad VMAF, step up with headroom, HDR fixed."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from slimmer.config import SlimmerConfig
from slimmer.journal import Journal
from slimmer.pipeline import SlimmerPipeline
from slimmer.tests.test_triage import _dummy_probe
from slimmer.verify import VerificationResult


def _res(vmaf: float, worst: float, size: int, *, gate=(90.0, 80.0), src_size: int = 1000) -> VerificationResult:
    if vmaf < gate[0] or worst < gate[1]:
        return VerificationResult(False, "NEEDS_REVIEW", f"low_vmaf:{vmaf}", vmaf, size, "", worst)
    if size > src_size * 0.75:
        return VerificationResult(False, "KEEP_ORIGINAL", "saving_below_min:x", vmaf, size, "", worst)
    return VerificationResult(True, "VERIFIED", "ok", vmaf, size, f"sha{size}", worst)


class TestCqLadder(unittest.TestCase):
    def _run(
        self,
        by_cq: dict[int, VerificationResult],
        hdr: str = "sdr",
        *,
        cq_ladder: bool = True,
        encode_profile: str | None = None,
        cq_override: int | None = None,
    ):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cfg = SlimmerConfig(
            archive_dir=str(root / "archive"),
            work_dir=str(root / "work"),
            cq_ladder=cq_ladder,
            encode_profile=encode_profile or ("cq40-ladder" if cq_ladder else "cq40-fixed"),
        )
        (root / "archive").mkdir(parents=True, exist_ok=True)
        arc = root / "archive" / "v.mp4"
        arc.write_bytes(b"src")
        j = Journal(cfg.db_path)
        self.addCleanup(j.close)
        pipe = SlimmerPipeline(cfg, j)
        jid = j.upsert_pending(1, "/p/v.mp4", "v.mp4", 1000, 1000)["id"]
        j.transition(jid, "PULLED", archive_path=str(arc), cq_override=cq_override)
        claimed = j.claim_next(("PULLED",), "ENCODING")
        tried: list[int] = []
        verify_calls: list[dict[str, object]] = []

        def fake_verify(src, fin, cfg_, **kw):
            cq = int(Path(fin).stem.split("cq")[1])
            tried.append(cq)
            verify_calls.append({"cq": cq, **kw})
            return by_cq[cq]

        with mock.patch("slimmer.pipeline.probe_video", return_value=_dummy_probe(3840, 2160, hdr=hdr)), \
                mock.patch("slimmer.pipeline.run_encode"), \
                mock.patch("slimmer.pipeline.transplant_metadata",
                           side_effect=lambda s, e, f: Path(f).write_bytes(b"av1")), \
                mock.patch("slimmer.pipeline.verify_encoded_file", side_effect=fake_verify), \
                mock.patch("slimmer.pipeline.run_full_cuda_decode", return_value=(True, "")) as m_final_decode:
            state = pipe.encode_transplant_verify_one(claimed)
        self._last_verify_calls = verify_calls
        self._last_final_decode = m_final_decode
        job = j.get_job(jid)
        work = cfg.work_path / str(jid)
        leftovers = sorted(p.name for p in work.glob("final_cq*.mp4"))
        return state, tried, job, (work / "final.mp4").exists(), leftovers

    def test_steps_down_until_quality_passes(self):
        state, tried, job, has_final, left = self._run({
            40: _res(88.3, 80.7, 160), 36: _res(89.6, 82.0, 300), 32: _res(91.2, 84.0, 450),
        })
        self.assertEqual(tried, [40, 36, 32])
        self.assertEqual((state, job["cq"], job["encode_profile"]), ("VERIFIED", 32, "cq40-ladder"))
        self.assertTrue(has_final)
        self.assertEqual(left, [], "unpicked candidates are cleaned up")

    def test_weak_second_alone_also_forces_a_lower_cq(self):
        _, tried, job, _, _ = self._run({40: _res(93.0, 75.0, 160), 36: _res(94.0, 82.0, 300)})
        self.assertEqual((tried, job["cq"]), ([40, 36], 36))

    def test_steps_up_with_headroom_and_keeps_last_good(self):
        state, tried, job, _, _ = self._run({
            40: _res(99.0, 96.0, 400), 44: _res(97.5, 93.0, 300), 48: _res(95.0, 88.0, 220),
        })
        # 44 still has headroom (>=97 / >=90) so 48 is tried; 48 passes the floor but has no headroom
        self.assertEqual(tried, [40, 44, 48])
        self.assertEqual((state, job["cq"]), ("VERIFIED", 48))

    def test_step_up_stops_when_quality_would_fail(self):
        _, tried, job, _, _ = self._run({40: _res(99.0, 96.0, 400), 44: _res(89.0, 85.0, 300)})
        self.assertEqual((tried, job["cq"]), ([40, 44], 40))

    def test_step_up_stops_when_bitrate_cap_means_no_saving(self):
        _, tried, job, _, _ = self._run({40: _res(98.0, 95.7, 600), 44: _res(97.9, 95.5, 598)})
        self.assertEqual((tried, job["cq"]), ([40, 44], 40))

    def test_headroom_can_rescue_too_little_saving(self):
        # CQ 40 looks great but saves <25% (KEEP_ORIGINAL); climbing makes it worth swapping
        state, tried, job, _, _ = self._run({
            40: _res(99.0, 96.0, 800), 44: _res(98.0, 94.0, 600), 48: _res(95.0, 88.0, 500),
        })
        self.assertEqual(tried, [40, 44, 48])
        self.assertEqual((state, job["cq"]), ("VERIFIED", 48))

    def test_hdr_is_encoded_once_at_fixed_cq(self):
        state, tried, job, _, _ = self._run({36: _res(99.0, 96.0, 300)}, hdr="hdr10")
        self.assertEqual((tried, job["cq"], state), ([36], 36, "VERIFIED"))
        self.assertTrue(self._last_verify_calls[0]["skip_vmaf"])
        self.assertFalse(self._last_verify_calls[0]["skip_decode"])
        self._last_final_decode.assert_not_called()

    def test_step_down_stops_when_bitrate_cap_binds_and_enters_review(self):
        # CQ 40 and CQ 36 hit the same ~30 Mbps cap (< 3% growth) -> stops after CQ 36, NEEDS_REVIEW
        state, tried, job, _, _ = self._run({
            40: _res(89.78, 84.97, 68_877_430, src_size=162_213_777),
            36: _res(89.69, 84.95, 68_870_073, src_size=162_213_777),
        })
        self.assertEqual(tried, [40, 36])
        self.assertEqual((state, job["cq"]), ("NEEDS_REVIEW", 36))
        self._last_final_decode.assert_not_called()

    def test_sdr_ladder_defers_full_decode_until_winner(self):
        state, tried, job, _, _ = self._run({
            40: _res(99.0, 96.0, 400),
            44: _res(95.0, 88.0, 300),
        })
        self.assertEqual((state, tried, job["cq"]), ("VERIFIED", [40, 44], 44))
        self.assertTrue(all(c["skip_decode"] and not c["skip_vmaf"] for c in self._last_verify_calls))
        self._last_final_decode.assert_called_once()

    def test_fixed_cq40_default_sends_low_vmaf_straight_to_review(self):
        cfg_default = SlimmerConfig()
        self.assertFalse(cfg_default.cq_ladder)
        self.assertEqual((cfg_default.cq_sdr, cfg_default.encode_profile), (40, "cq40-gate75"))

        state, tried, job, has_final, left = self._run(
            {40: _res(89.5, 73.5, 300), 36: _res(92.0, 85.0, 350)},
            cq_ladder=cfg_default.cq_ladder,
            encode_profile=cfg_default.encode_profile,
        )
        self.assertEqual(tried, [40])
        self.assertEqual((state, job["cq"], job["encode_profile"]), ("NEEDS_REVIEW", 40, "cq40-gate75"))
        self.assertTrue(has_final)
        self.assertEqual(left, [])
        self.assertFalse(self._last_verify_calls[0]["skip_decode"])
        self.assertFalse(self._last_verify_calls[0]["skip_vmaf"])
        self._last_final_decode.assert_not_called()

    def test_fixed_cq40_does_not_climb_with_headroom_or_low_saving(self):
        state_ok, tried_ok, job_ok, _, _ = self._run(
            {40: _res(99.0, 96.0, 400), 44: _res(95.0, 88.0, 300)},
            cq_ladder=False,
        )
        self.assertEqual((state_ok, tried_ok, job_ok["cq"]), ("VERIFIED", [40], 40))

        state_keep, tried_keep, job_keep, _, _ = self._run(
            {40: _res(99.0, 96.0, 800), 44: _res(95.0, 88.0, 500)},
            cq_ladder=False,
        )
        self.assertEqual((state_keep, tried_keep, job_keep["cq"]), ("KEEP_ORIGINAL", [40], 40))

    def test_fixed_cq_manual_override_runs_once(self):
        state, tried, job, _, _ = self._run(
            {32: _res(88.0, 79.0, 400), 28: _res(93.0, 85.0, 500)},
            cq_ladder=False,
            cq_override=32,
        )
        self.assertEqual((state, tried, job["cq"]), ("NEEDS_REVIEW", [32], 32))

    def test_shipped_slimmer_config_disables_ladder(self):
        from slimmer.config import load_config

        cfg = load_config()
        self.assertFalse(cfg.cq_ladder)
        self.assertEqual((cfg.cq_sdr, cfg.encode_profile), (40, "cq40-gate75"))

    def test_nothing_passes_goes_to_review_with_best_quality_try(self):
        state, tried, job, _, _ = self._run({cq: _res(80.0, 70.0, 100 + 50 * (40 - cq)) for cq in range(16, 41, 4)})
        self.assertEqual(tried, [40, 36, 32, 28, 24, 20, 16])
        self.assertEqual((state, job["cq"]), ("NEEDS_REVIEW", 16))

    def test_old_jobs_are_tagged_with_the_previous_profile(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "old.db"
            j = Journal(db)
            jid = j.upsert_pending(1, "/p/a.mp4", "a.mp4", 1000, 1000)["id"]
            j.transition(jid, "DONE", out_size=400)
            pend = j.upsert_pending(2, "/p/b.mp4", "b.mp4", 1000, 2000)["id"]
            j.close()
            conn = sqlite3.connect(db)  # simulate a DB from before the column existed
            conn.execute("ALTER TABLE jobs DROP COLUMN encode_profile")
            conn.commit()
            conn.close()
            j = Journal(db)
            try:
                self.assertEqual(j.get_job(jid)["encode_profile"], "cq36-v1")
                self.assertIsNone(j.get_job(pend)["encode_profile"])
            finally:
                j.close()

    def test_progress_detail_and_reporter_wakeup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = SlimmerConfig(archive_dir=str(root / "archive"), work_dir=str(root / "work"))
            j = Journal(cfg.db_path)
            try:
                pipe = SlimmerPipeline(cfg, j)
                pipe._reporter_running = True
                pipe.set_progress("verifying", "clip.mp4", 72, detail="CQ 40 · VMAF")
                self.assertTrue(pipe._report_dirty)
                self.assertTrue(pipe._report_urgent)
                self.assertTrue(pipe._report_wakeup.is_set())
                payload = pipe.build_report_payload("active")
                self.assertEqual(payload["currentDetail"], "CQ 40 · VMAF")
                self.assertEqual(payload["activeJobs"][0]["detail"], "CQ 40 · VMAF")
                self.assertEqual(payload["activeJobs"][0]["pct"], 72)
            finally:
                j.close()

    def test_run_ffmpeg_monitored_streams_intermediate_pct(self):
        import io
        from slimmer.encode import run_ffmpeg_monitored

        class _FakeProc:
            def __init__(self) -> None:
                self.stdout = io.StringIO(
                    "out_time_us=1000000\n"
                    "progress=continue\n"
                    "out_time_us=2500000\n"
                    "progress=continue\n"
                    "out_time_us=4000000\n"
                    "progress=end\n"
                )
                self.stderr = io.StringIO("")

            def wait(self) -> int:
                return 0

        seen: list[int] = []
        with mock.patch("slimmer.encode.subprocess.Popen", return_value=_FakeProc()):
            rc, stderr_text, _ = run_ffmpeg_monitored(
                ["ffmpeg", "-i", "in.mp4"],
                total_frames=240,
                total_us=4_000_000.0,
                pct_start=60,
                pct_end=95,
                progress_cb=seen.append,
                min_interval_s=0.0,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(stderr_text, "")
        self.assertEqual(seen, [69, 82, 95])

    def test_pull_byte_poll_updates_caller_slot_without_leaking_threads(self):
        import hashlib
        import threading
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = SlimmerConfig(archive_dir=str(root / "archive"), work_dir=str(root / "work"))
            j = Journal(cfg.db_path)
            try:
                pipe = SlimmerPipeline(cfg, j)
                pipe.serial = "TESTSERIAL"
                pipe.connected = True
                data = b"video-payload-bytes" * 100
                sha = hashlib.sha256(data).hexdigest()
                job = j.upsert_pending(55, "/p/pull.mp4", "pull.mp4", len(data), 1000)

                def fake_pull(serial, remote_path, local_path, preserve_times=True, timeout=1800.0):
                    Path(local_path).write_bytes(data[: len(data) // 2])
                    time.sleep(0.7)
                    Path(local_path).write_bytes(data)
                    return 0.7

                observed_slots: list[set[str]] = []

                orig_set = pipe.set_progress

                def spy_set(stage, filename="", pct=0, detail="", *, slot=None):
                    orig_set(stage, filename, pct, detail, slot=slot)
                    observed_slots.append(set(pipe.worker_progress.keys()))

                with mock.patch.object(pipe, "set_progress", side_effect=spy_set), \
                        mock.patch("slimmer.pipeline.remote_stat", return_value=(len(data), "", 0)), \
                        mock.patch("slimmer.pipeline.adb_pull", side_effect=fake_pull), \
                        mock.patch("slimmer.pipeline.remote_sha256", return_value=sha), \
                        mock.patch("slimmer.pipeline.probe_video", return_value=_dummy_probe(3840, 2160)):
                    t = threading.Thread(
                        target=lambda: (pipe.pull_and_classify_one(job), pipe.set_progress("idle", "", 0)),
                        name="Puller",
                    )
                    t.start()
                    t.join(timeout=10)

                self.assertEqual(pipe.worker_progress, {})
                non_empty = [s for s in observed_slots if s]
                self.assertTrue(non_empty)
                self.assertTrue(all(s == {"Puller"} for s in non_empty), f"leaked slots: {non_empty}")
            finally:
                j.close()


if __name__ == "__main__":
    unittest.main()
