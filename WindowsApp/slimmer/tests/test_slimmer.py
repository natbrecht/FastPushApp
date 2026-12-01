"""Unit tests for mp4box, mp4meta, and Stage-1 eligibility (§9.5)."""
from __future__ import annotations

import os
import struct
import tempfile
import unittest
from pathlib import Path

from slimmer.config import SlimmerConfig, load_config
from slimmer.discovery import check_stage1_eligibility
from slimmer.encode import run_encode
from slimmer.mp4box import Box, parse_box_bytes, parse_mp4_file, serialize
from slimmer.mp4meta import diff, parse_mvhd_fields, patch_mvhd, transplant_metadata
from slimmer.probe import probe_video
from slimmer.verify import run_full_cuda_decode

SURVEY_SAMPLES_DIR = Path(r"C:\SlimmerWork\survey_samples")


class TestMp4BoxAndMeta(unittest.TestCase):
    def test_real_samsung_moov_roundtrip_byte_identical(self) -> None:
        """§9.5: Round-trip parse+serialize a real Samsung file's moov -> byte-identical."""
        samples = sorted(SURVEY_SAMPLES_DIR.glob("*.mp4"))
        self.assertGreater(len(samples), 0, "Expected pulled Samsung samples in C:\\SlimmerWork\\survey_samples")
        for sample in samples:
            parsed = parse_mp4_file(sample)
            moov = parsed.find_top(b"moov")
            self.assertIsNotNone(moov, f"Missing moov in {sample.name}")
            assert moov is not None
            with open(sample, "rb") as fp:
                fp.seek(moov.offset)
                orig_moov_bytes = fp.read(moov.size)
            re_moov_bytes = serialize(moov)
            self.assertEqual(
                orig_moov_bytes,
                re_moov_bytes,
                f"moov round-trip mismatch on {sample.name}",
            )

    def test_mvhd_v0_to_v1_and_v1_to_v1_conversion(self) -> None:
        """§9.5: Version-0 <-> version-1 mvhd conversion."""
        tail80 = bytes(range(80))
        v0_payload = bytes([0, 0, 0, 0]) + struct.pack(">IIII", 1000, 2000, 90000, 450000) + tail80
        v0_box = Box(type=b"mvhd", header_size=8, size=8 + len(v0_payload), payload=v0_payload)

        v1_ctime = 0x1_0000_1234
        v1_mtime = 0x1_0000_5678
        v1_payload = (
            bytes([1, 0, 0, 0])
            + struct.pack(">QQIQ", v1_ctime, v1_mtime, 1000, 5000)
            + tail80
        )
        v1_box = Box(type=b"mvhd", header_size=8, size=8 + len(v1_payload), payload=v1_payload)

        # Promote output v0 -> v1 when original is v1
        promoted = patch_mvhd(v0_box, v1_box)
        pf = parse_mvhd_fields(promoted)
        self.assertEqual(pf["version"], 1)
        self.assertEqual(pf["creation_time"], v1_ctime)
        self.assertEqual(pf["modification_time"], v1_mtime)
        self.assertEqual(pf["timescale"], 90000)
        self.assertEqual(pf["duration"], 450000)
        self.assertEqual(pf["tail"], tail80)
        self.assertEqual(len(serialize(promoted)), 120)

        # Patch v0 with v0
        v0_orig_payload = bytes([0, 0, 0, 0]) + struct.pack(">IIII", 3800000000, 3800000100, 1000, 5000) + tail80
        v0_orig_box = Box(type=b"mvhd", header_size=8, size=108, payload=v0_orig_payload)
        patched_v0 = patch_mvhd(v0_box, v0_orig_box)
        pf0 = parse_mvhd_fields(patched_v0)
        self.assertEqual(pf0["version"], 0)
        self.assertEqual(pf0["creation_time"], 3800000000)
        self.assertEqual(pf0["modification_time"], 3800000100)
        self.assertEqual(pf0["timescale"], 90000)
        self.assertEqual(pf0["duration"], 450000)
        self.assertEqual(len(serialize(patched_v0)), 108)

        # Parse back serialized promoted box
        reparsed = parse_box_bytes(serialize(promoted))
        self.assertEqual(parse_mvhd_fields(reparsed)["creation_time"], v1_ctime)

    def test_trailer_detection_synthetic_seft(self) -> None:
        """§9.5: Trailer detection with a synthetic file (box stream + 1 KB random tail ending in SEFT)."""
        ftyp = serialize(Box(type=b"ftyp", payload=b"mp42\x00\x00\x00\x00isommp42"))
        mdat = serialize(Box(type=b"mdat", payload=b"\x00" * 128, force_large_size=True))
        mvhd = serialize(
            Box(
                type=b"mvhd",
                payload=bytes([0, 0, 0, 0]) + struct.pack(">IIII", 1, 2, 1000, 1000) + b"\x00" * 80,
            )
        )
        moov = serialize(Box(type=b"moov", children=[parse_box_bytes(mvhd)]))

        # Ensure first 4+4 bytes of trailer cannot form a valid box header
        random_tail = b"\xff\xff\xff\xff\x00\x01\x02\x03" + os.urandom(1024 - 12) + b"SEFT"
        self.assertEqual(len(random_tail), 1024)

        with tempfile.TemporaryDirectory() as tmpdir:
            synth_path = Path(tmpdir) / "synthetic_seft.mp4"
            synth_path.write_bytes(ftyp + mdat + moov + random_tail)

            parsed = parse_mp4_file(synth_path)
            self.assertEqual([b.type for b in parsed.boxes], [b"ftyp", b"mdat", b"moov"])
            self.assertEqual(len(parsed.trailer), 1024)
            self.assertEqual(parsed.trailer, random_tail)
            self.assertTrue(parsed.trailer.endswith(b"SEFT"))

    def test_transplant_onto_short_test_encode(self) -> None:
        """§9.5: Transplant onto a short test encode -> diff() empty; ffprobe parses; result plays (ffmpeg -f null)."""
        cfg = load_config()
        # Pick the smallest sample in survey_samples (including 20231202_140309.mp4 which has top-level 'sefd' box!)
        sample = SURVEY_SAMPLES_DIR / "20220729_071627.mp4"
        if not sample.exists():
            sample = sorted(SURVEY_SAMPLES_DIR.glob("*.mp4"))[0]

        pinfo = probe_video(sample, check_hdr10plus=True)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            enc_path = tmp / "enc.mp4"
            final_path = tmp / "final.mp4"
            diff_txt = tmp / "meta-diff.txt"

            run_encode(sample, enc_path, pinfo, cfg)
            transplant_metadata(sample, enc_path, final_path)

            diffs = diff(sample, final_path, exif_diff_out=diff_txt)
            self.assertEqual(diffs, [], f"Expected empty diff(), got: {diffs}")

            p_final = probe_video(final_path, check_hdr10plus=False)
            self.assertEqual(p_final.codec_name, "av1")
            self.assertEqual((p_final.width, p_final.height), (pinfo.width, pinfo.height))
            self.assertEqual(p_final.rotation_deg, pinfo.rotation_deg)

            dec_ok, dec_err = run_full_cuda_decode(final_path)
            self.assertTrue(dec_ok, f"Full decode failed: {dec_err}")

    def test_stage1_eligibility_rules(self) -> None:
        cfg = SlimmerConfig()
        base = {
            "id": 1,
            "path": "/storage/emulated/0/DCIM/Camera/20250710_200201.mp4",
            "name": "20250710_200201.mp4",
            "size": 291616077,
            "dateTaken": 1752170538000,
            "durationMs": 17000,
            "width": 3840,
            "height": 2160,
            "mime": "video/mp4",
            "videoMime": "video/hevc",
            "fps": 59.94,
            "captureFps": 60.0,
            "bitrateMbps": 137.2,
        }
        self.assertEqual(check_stage1_eligibility(base, cfg), (True, "ok"))

        # H.264 4K60 allowed
        avc_entry = {**base, "videoMime": "video/avc", "bitrateMbps": 71.5}
        self.assertEqual(check_stage1_eligibility(avc_entry, cfg), (True, "ok"))

        # Low-light Auto-FPS (captureFps=60, actual fps=52) allowed
        lowlight_entry = {**base, "fps": 52.0, "captureFps": 60.0}
        self.assertEqual(check_stage1_eligibility(lowlight_entry, cfg), (True, "ok"))

        # Slow-mo (captureFps=240, fps=60) rejected
        slowmo_entry = {**base, "fps": 60.0, "captureFps": 240.0}
        ok, reason = check_stage1_eligibility(slowmo_entry, cfg)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("slow_motion_capture_fps"))

        # Subfolder rejected
        sub_entry = {**base, "path": "/storage/emulated/0/DCIM/Camera/Sub/20250710_200201.mp4"}
        self.assertEqual(check_stage1_eligibility(sub_entry, cfg), (False, "in_subfolder"))

        # Already AV1 rejected
        av1_entry = {**base, "videoMime": "video/av01"}
        self.assertEqual(check_stage1_eligibility(av1_entry, cfg), (False, "video_mime:video/av01"))

    def test_crash_recovery_pulling_and_encoding(self) -> None:
        from slimmer.journal import Journal
        from slimmer.recovery import run_recovery

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            arc_dir = tmp / "archive"
            wrk_dir = tmp / "work"
            arc_dir.mkdir()
            wrk_dir.mkdir()

            cfg = SlimmerConfig(archive_dir=str(arc_dir), work_dir=str(wrk_dir), max_attempts=3)
            j = Journal(cfg.db_path)
            try:
                r1 = j.upsert_pending(
                    media_id=101,
                    phone_path="/storage/emulated/0/DCIM/Camera/20220618_170921.mp4",
                    name="20220618_170921.mp4",
                    src_size=1000,
                    date_taken=1655564983000,
                )
                j1 = int(r1["id"])
                part_arc = arc_dir / "2022" / "06" / "20220618_170921.mp4.part"
                part_arc.parent.mkdir(parents=True)
                part_arc.write_bytes(b"partial")
                j.transition(j1, "PULLING", archive_path=str(part_arc.with_suffix("")))

                r2 = j.upsert_pending(
                    media_id=102,
                    phone_path="/storage/emulated/0/DCIM/Camera/20220618_173644.mp4",
                    name="20220618_173644.mp4",
                    src_size=2000,
                    date_taken=1655566604000,
                )
                j2 = int(r2["id"])
                j.transition(j2, "PULLING")
                j.transition(j2, "PULLED")
                j.transition(j2, "ENCODING")
                w2 = wrk_dir / str(j2)
                w2.mkdir(parents=True)
                (w2 / "enc.mp4.part").write_bytes(b"partial_enc")

                run_recovery(cfg, j, serial=None)

                row1 = j.get_job(j1)
                row2 = j.get_job(j2)
                assert row1 is not None and row2 is not None
                self.assertEqual(row1["state"], "PENDING")
                self.assertFalse(part_arc.exists())
                self.assertEqual(row2["state"], "PULLED")
                self.assertEqual(row2["attempts"], 1)
                self.assertFalse((w2 / "enc.mp4.part").exists())
            finally:
                j.close()


if __name__ == "__main__":
    unittest.main()
