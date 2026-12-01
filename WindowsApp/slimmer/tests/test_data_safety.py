"""Data-safety guards: verified archive copies, the pre-swap archive gate, and auto-restore after a failed swap."""
from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from slimmer import phone_swap
from slimmer.config import SlimmerConfig
from slimmer.journal import Journal
from slimmer.verify import copy_verified

PHONE_PATH = "/storage/emulated/0/DCIM/Camera/clip.mp4"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TestCopyVerified(unittest.TestCase):
    def test_good_copy_lands_and_bad_hash_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src.mp4"
            src.write_bytes(b"original video bytes")
            part, dest = root / "a.mp4.part", root / "a.mp4"

            copy_verified(src, part, dest, _sha(src.read_bytes()))
            self.assertEqual(dest.read_bytes(), src.read_bytes())
            self.assertFalse(part.exists())

            bad_dest = root / "b.mp4"
            with self.assertRaises(OSError):
                copy_verified(src, root / "b.mp4.part", bad_dest, "0" * 64)
            self.assertFalse(bad_dest.exists(), "a copy that fails its hash must never be put in place")
            self.assertFalse((root / "b.mp4.part").exists())


class _SwapFixture:
    """A VERIFIED job with an archive on disk and a scripted fake phone."""

    def __init__(self, root: Path, archive_bytes: bytes, src_bytes: bytes = b"original video bytes") -> None:
        self.cfg = SlimmerConfig(archive_dir=str(root / "archive"), work_dir=str(root / "work"))
        self.cfg.swap_enabled = True
        self.cfg.pilot_mode = False
        self.journal = Journal(self.cfg.db_path)
        self.src_sha = _sha(src_bytes)
        self.out_sha = _sha(b"encoded")
        archive = root / "archive" / "clip.mp4"
        archive.parent.mkdir(parents=True, exist_ok=True)
        archive.write_bytes(archive_bytes)
        out = root / "work" / "final.mp4"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"encoded")
        self.job_id = self.journal.upsert_pending(42, PHONE_PATH, "clip.mp4", len(src_bytes), 1000)["id"]
        self.journal.transition(
            self.job_id,
            "VERIFIED",
            src_sha256=self.src_sha,
            archive_path=str(archive),
            out_path=str(out),
            out_size=7,
            out_sha256=self.out_sha,
        )
        self.src_size = len(src_bytes)
        self.provider_calls: list[str] = []
        self.phone_hash_after_swap = self.out_sha

    def content_call(self, serial, method, extras=None, timeout=0.0, log_cmd=True):
        self.provider_calls.append(method)
        if method == "ping":
            return {"ok": True, "storageManager": True, "enabled": True, "freeBytes": 1 << 40}
        if method == "row":
            return {"ok": True, "row": {"id": 42, "dateTaken": 1000, "size": 7}}
        return {"ok": True}

    def remote_sha256(self, serial, path, timeout=0.0):
        if path.startswith(phone_swap.INCOMING_REMOTE_DIR):
            return self.out_sha
        return self.phone_hash_after_swap

    def patches(self):
        return [
            mock.patch.object(phone_swap, "content_call", side_effect=self.content_call),
            mock.patch.object(phone_swap, "remote_sha256", side_effect=self.remote_sha256),
            mock.patch.object(phone_swap, "remote_stat", return_value=(self.src_size, "", 0)),
            mock.patch.object(phone_swap, "adb_push"),
        ]

    def job(self):
        return self.journal.get_job(self.job_id)


class TestSwapSafety(unittest.TestCase):
    def _run(self, fx: _SwapFixture, **extra_patches):
        ps = fx.patches()
        for name, value in extra_patches.items():
            ps.append(mock.patch.object(phone_swap, name, value))
        for p in ps:
            p.start()
        try:
            return phone_swap.finish_job_on_phone("SER", fx.cfg, fx.journal, fx.job())
        finally:
            for p in ps:
                p.stop()

    def test_good_archive_and_swap_reach_done(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _SwapFixture(Path(tmp), archive_bytes=b"original video bytes")
            try:
                state = self._run(fx)
                self.assertEqual(state, "DONE")
                self.assertIn("swap", fx.provider_calls)
            finally:
                fx.journal.close()

    def test_bad_archive_blocks_swap_and_repulls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _SwapFixture(Path(tmp), archive_bytes=b"corrupted on the HDD")
            try:
                state = self._run(fx)
                self.assertEqual(state, "PENDING")
                self.assertNotIn("swap", fx.provider_calls, "phone original must not be touched")
                self.assertTrue(str(fx.job()["error"]).startswith("archive_sha256_mismatch"))
            finally:
                fx.journal.close()

    def test_failed_swap_puts_original_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _SwapFixture(Path(tmp), archive_bytes=b"original video bytes")
            fx.phone_hash_after_swap = _sha(b"half-written")
            try:
                restore = mock.Mock()
                state = self._run(fx, restore_job_from_archive=restore)
                self.assertEqual(state, "FAILED")
                restore.assert_called_once()
                self.assertEqual(restore.call_args.kwargs["final_state"], "FAILED")
                self.assertTrue(
                    restore.call_args.kwargs["final_error"].startswith("swap_failed_restored:post_swap_sha256_mismatch")
                )
            finally:
                fx.journal.close()

    def test_failed_swap_with_untouched_original_skips_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _SwapFixture(Path(tmp), archive_bytes=b"original video bytes")
            fx.phone_hash_after_swap = fx.src_sha
            try:
                restore = mock.Mock()
                with mock.patch.object(phone_swap, "remote_sha256", side_effect=fx.remote_sha256), mock.patch.object(
                    phone_swap, "restore_job_from_archive", restore
                ):
                    state = phone_swap.fail_after_swap("SER", fx.cfg, fx.journal, fx.job(), "post_swap_sha256_mismatch:x")
                self.assertEqual(state, "FAILED")
                restore.assert_not_called()
            finally:
                fx.journal.close()

    def test_restore_failure_is_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _SwapFixture(Path(tmp), archive_bytes=b"original video bytes")
            fx.phone_hash_after_swap = _sha(b"half-written")
            try:
                with mock.patch.object(phone_swap, "remote_sha256", side_effect=fx.remote_sha256), mock.patch.object(
                    phone_swap, "restore_job_from_archive", side_effect=OSError("usb unplugged")
                ):
                    phone_swap.fail_after_swap("SER", fx.cfg, fx.journal, fx.job(), "post_swap_sha256_mismatch:x")
                job = fx.job()
                self.assertEqual(job["state"], "FAILED")
                self.assertTrue(str(job["error"]).startswith("swap_failed_restore_failed:usb unplugged"))
            finally:
                fx.journal.close()


if __name__ == "__main__":
    unittest.main()
