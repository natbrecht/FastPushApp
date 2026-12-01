"""Unit tests for WindowsApp/quickpush_daemon.pyw context-menu and target routing logic."""

import importlib.machinery
import importlib.util
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

DAEMON_PATH = Path(__file__).resolve().parents[1] / "quickpush_daemon.pyw"


def load_daemon_module():
    loader = importlib.machinery.SourceFileLoader("quickpush_daemon", str(DAEMON_PATH))
    spec = importlib.util.spec_from_loader("quickpush_daemon", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


daemon = load_daemon_module()


class TestTargetAndArgs(unittest.TestCase):
    def test_normalize_target(self):
        self.assertEqual(daemon.normalize_target(None), "s23")
        self.assertEqual(daemon.normalize_target(""), "s23")
        self.assertEqual(daemon.normalize_target("s23"), "s23")
        self.assertEqual(daemon.normalize_target("  TabS8 "), "tabs8")
        self.assertEqual(daemon.normalize_target("BOTH"), "both")
        self.assertEqual(daemon.normalize_target("unknown-device"), "s23")

    def test_parse_send_args_default_and_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            f1 = Path(tmp) / "hello world.txt"
            d1 = Path(tmp) / "sub folder"
            f1.write_text("hi", encoding="utf-8")
            d1.mkdir()

            tgt, paths = daemon.parse_send_args([str(f1), str(d1)])
            self.assertEqual(tgt, "s23")
            self.assertEqual(paths, [str(f1.resolve()), str(d1.resolve())])

            tgt2, paths2 = daemon.parse_send_args(["--target", "tabs8", str(f1)])
            self.assertEqual(tgt2, "tabs8")
            self.assertEqual(paths2, [str(f1.resolve())])

            tgt3, paths3 = daemon.parse_send_args(["--target=both", str(f1), str(d1)])
            self.assertEqual(tgt3, "both")
            self.assertEqual(paths3, [str(f1.resolve()), str(d1.resolve())])


class TestQueueAndWireProtocol(unittest.TestCase):
    def tearDown(self):
        with daemon._send_lock:
            for tmr in daemon._send_timers.values():
                tmr.cancel()
            daemon._send_timers.clear()
            daemon._pending_send_by_target.clear()

    def test_enqueue_coalesces_per_target_without_mixing(self):
        dispatched = []
        done = threading.Event()

        def fake_push(batch, target="s23"):
            dispatched.append((target, list(batch)))
            if len(dispatched) == 2:
                done.set()

        with mock.patch.object(daemon, "push_to_phone", side_effect=fake_push):
            daemon.enqueue_pc_send(["C:\\a.txt", "C:\\b.txt"], target="s23")
            daemon.enqueue_pc_send(["C:\\b.txt", "C:\\c.txt"], target="s23")
            daemon.enqueue_pc_send(["C:\\d.txt"], target="tabs8")
            self.assertTrue(done.wait(timeout=2.0), "Timers did not flush in time")

        by_target = dict(dispatched)
        self.assertEqual(by_target["s23"], ["C:\\a.txt", "C:\\b.txt", "C:\\c.txt"])
        self.assertEqual(by_target["tabs8"], ["C:\\d.txt"])

    def test_handler_accepts_legacy_list_and_dict_payloads(self):
        recorded = []

        def fake_enqueue(paths, target="s23"):
            recorded.append((target, list(paths)))

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(daemon, "DEST_DIR", Path(tmp)),
                mock.patch.object(daemon, "enqueue_pc_send", side_effect=fake_enqueue),
            ):
                srv = daemon.Server(("127.0.0.1", 0), daemon.Handler)
                port = srv.server_address[1]
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                try:
                    marker = b"__QUICKPUSH_PC_SEND__"
                    tok = daemon.TOKEN.encode("utf-8")

                    def send_frame(obj):
                        payload = json.dumps(obj).encode("utf-8")
                        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as s:
                            s.sendall(len(tok).to_bytes(2, "big") + tok)
                            self.assertEqual(daemon.recv_exact(s, 1), b"K")
                            s.sendall(
                                len(payload).to_bytes(8, "big")
                                + len(marker).to_bytes(2, "big")
                                + marker
                                + payload
                            )

                    send_frame(["C:\\legacy.txt"])
                    send_frame({"target": "tabs8", "paths": ["C:\\tablet.pdf"]})
                    deadline = time.monotonic() + 2.0
                    while len(recorded) < 2 and time.monotonic() < deadline:
                        time.sleep(0.02)
                finally:
                    srv.shutdown()
                    srv.server_close()

        self.assertEqual(
            recorded,
            [("s23", ["C:\\legacy.txt"]), ("tabs8", ["C:\\tablet.pdf"])],
        )


class TestRoutingAndFallbacks(unittest.TestCase):
    def test_push_to_phone_both_dispatches_s23_and_tabs8(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "doc.pdf"
            sample.write_bytes(b"%PDF")
            calls = []

            def fake_single(raw_paths, items, target, cfg):
                calls.append((target, [name for name, _, _ in items]))

            with (
                mock.patch.object(daemon, "read_cfg", return_value={"token": "tok"}),
                mock.patch.object(daemon, "_push_to_single_target", side_effect=fake_single),
            ):
                daemon.push_to_phone([str(sample)], target="both")

        self.assertEqual(sorted(calls), [("s23", ["doc.pdf"]), ("tabs8", ["doc.pdf"])])

    def test_push_to_single_target_usb_then_tailscale_then_taildrop(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "clip.txt"
            sample.write_bytes(b"abc")
            raw_paths = [str(sample)]
            items = [("clip.txt", sample, 3)]
            cfg = {
                "token": "tok",
                "targets": {
                    "s23": {"tailscale_name": "test-phone", "tailscale_ip": "100.64.0.10"},
                    "tabs8": {"tailscale_name": "test-tablet", "tailscale_ip": "100.64.0.20"},
                },
            }

            # 1. USB stream wins when the device is on a cable, through its own forwarded port
            with (
                mock.patch.object(daemon, "log"),
                mock.patch.object(daemon, "find_usb_serial_for_target", return_value="SER123"),
                mock.patch.object(daemon, "adb_forward_free_port", return_value=61234),
                mock.patch.object(daemon, "adb") as mock_adb,
                mock.patch.object(daemon, "try_stream_to_phone", return_value=daemon.STREAM_OK) as mock_stream,
            ):
                daemon._push_to_single_target(raw_paths, items, "s23", cfg)
                mock_stream.assert_called_once_with("127.0.0.1", "tok", items, 1.0, port=61234)
                self.assertTrue(all(c.kwargs["serial"] == "SER123" for c in mock_adb.call_args_list))
                self.assertIn(mock.call("forward", "--remove", "tcp:61234", serial="SER123"), mock_adb.call_args_list)

            # 2. Tailscale stream wins when no cable
            with (
                mock.patch.object(daemon, "log"),
                mock.patch.object(daemon, "find_usb_serial_for_target", return_value=None),
                mock.patch.object(daemon, "target_tailscale_ip", return_value="100.64.0.20"),
                mock.patch.object(daemon, "try_stream_to_phone", return_value=daemon.STREAM_OK) as mock_stream,
                mock.patch.object(daemon.subprocess, "run") as mock_run,
            ):
                daemon._push_to_single_target(raw_paths, items, "tabs8", cfg)
                mock_stream.assert_called_once_with("100.64.0.20", "tok", items, 4.0)
                mock_run.assert_not_called()

            # 3. Taildrop when no cable and the app doesn't answer over Tailscale
            with (
                mock.patch.object(daemon, "log"),
                mock.patch.object(daemon, "notify_failure") as mock_notify,
                mock.patch.object(daemon, "find_usb_serial_for_target", return_value=None),
                mock.patch.object(daemon, "target_tailscale_ip", return_value="100.64.0.20"),
                mock.patch.object(daemon, "try_stream_to_phone", return_value=daemon.STREAM_NO_ANSWER),
                mock.patch.object(daemon.shutil, "which", return_value="tailscale.exe"),
                mock.patch.object(daemon.subprocess, "run", return_value=mock.Mock(returncode=0)) as mock_run,
            ):
                daemon._push_to_single_target(raw_paths, items, "tabs8", cfg)
                mock_run.assert_called_once()
                cmd = mock_run.call_args.args[0]
                self.assertEqual(
                    cmd,
                    ["tailscale.exe", "file", "cp", str(sample), "test-tablet:"],
                )
                mock_notify.assert_not_called()

    def test_taildrop_failure_is_reported_not_logged_as_sent(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "clip.txt"
            sample.write_bytes(b"abc")
            cfg = {"token": "tok", "targets": {"s23": {"tailscale_name": "test-phone"}}}
            with (
                mock.patch.object(daemon, "log") as mock_log,
                mock.patch.object(daemon, "notify_failure") as mock_notify,
                mock.patch.object(daemon, "find_usb_serial_for_target", return_value=None),
                mock.patch.object(daemon, "target_tailscale_ip", return_value="100.64.0.10"),
                mock.patch.object(daemon, "try_stream_to_phone", return_value=daemon.STREAM_NO_ANSWER),
                mock.patch.object(daemon.shutil, "which", return_value="tailscale.exe"),
                mock.patch.object(
                    daemon.subprocess, "run",
                    return_value=mock.Mock(returncode=1, stderr="test-phone is offline", stdout=""),
                ),
            ):
                daemon._push_to_single_target([str(sample)], [("clip.txt", sample, 3)], "s23", cfg)
            mock_notify.assert_called_once()
            self.assertIn("is offline", mock_notify.call_args.args[0])
            self.assertFalse(any("via Taildrop" in str(c) for c in mock_log.call_args_list))

    def test_broken_transfer_is_not_resent_another_way(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "clip.txt"
            sample.write_bytes(b"abc")
            with (
                mock.patch.object(daemon, "log"),
                mock.patch.object(daemon, "notify_failure") as mock_notify,
                mock.patch.object(daemon, "find_usb_serial_for_target", return_value="SER123"),
                mock.patch.object(daemon, "adb_forward_free_port", return_value=61234),
                mock.patch.object(daemon, "adb", return_value=mock.Mock(returncode=0)) as mock_adb,
                mock.patch.object(daemon, "try_stream_to_phone", return_value=daemon.STREAM_BROKEN) as mock_stream,
            ):
                daemon._push_to_single_target([str(sample)], [("clip.txt", sample, 3)], "s23", {"token": "tok"})
            mock_stream.assert_called_once()  # no retry loop after data started flowing
            self.assertFalse(any(c.args and c.args[0] == "push" for c in mock_adb.call_args_list))
            mock_notify.assert_called_once()

    def test_wireless_adb_devices_are_not_treated_as_cable(self):
        adb_out = (
            "List of devices attached\n"
            "R5CW123                device product:dm2qxeea model:SM_S916B device:dm2q transport_id:2\n"
            "100.64.0.10:5555       device product:dm2qxeea model:SM_S916B device:dm2q transport_id:3\n"
            "adb-R5CW123-AbCd._adb-tls-connect._tcp device product:dm2qxeea model:SM_S916B transport_id:4\n"
        )
        with mock.patch.object(daemon.subprocess, "run", return_value=mock.Mock(stdout=adb_out)):
            self.assertEqual(daemon.list_usb_adb_devices(), [("R5CW123", "SM_S916B")])

    def test_target_tailscale_ip_fallback(self):
        cfg = {
            "targets": {
                "s23": {"tailscale_name": "test-phone", "tailscale_ip": "100.64.0.10"},
                "tabs8": {"tailscale_name": "test-tablet", "tailscale_ip": "100.64.0.20"},
            }
        }
        with mock.patch.object(daemon.subprocess, "run", side_effect=OSError("no tailscale")):
            self.assertEqual(daemon.target_tailscale_ip("s23", cfg), "100.64.0.10")
            self.assertEqual(daemon.target_tailscale_ip("tabs8", cfg), "100.64.0.20")
            self.assertEqual(daemon.target_tailscale_ip("s23", {}), "")

    def test_find_usb_serial_matches_model_prefix(self):
        # Real `adb devices -l` output: adb reports the model with '_' instead of '-'.
        adb_out = (
            "List of devices attached\n"
            "R5CW123                device product:dm2qxeea model:SM_S916B device:dm2q transport_id:2\n"
            "R52T999                device product:gts8uwifixx model:SM_X900 device:gts8u transport_id:3\n"
        )
        fake = mock.Mock(stdout=adb_out)
        with mock.patch.object(daemon.subprocess, "run", return_value=fake):
            self.assertEqual(daemon.find_usb_serial_for_target("s23", {}), "R5CW123")
            self.assertEqual(daemon.find_usb_serial_for_target("tabs8", {}), "R52T999")

    def test_find_usb_serial_accepts_dash_or_underscore(self):
        devices = [("R5CW123", "SM-S916B")]
        cfg = {"targets": {"s23": {"adb_model_prefix": "SM_S916"}}}
        with mock.patch.object(daemon, "list_usb_adb_devices", return_value=devices):
            self.assertEqual(daemon.find_usb_serial_for_target("s23", {}), "R5CW123")
            self.assertEqual(daemon.find_usb_serial_for_target("s23", cfg), "R5CW123")

    def test_adb_push_fallback_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "clip.txt"
            sample.write_bytes(b"abc")
            pushed = []

            def fake_adb(*args, serial=None):
                if args[0] == "shell" and args[1].startswith("test -e"):
                    # clip.txt already exists on the phone; clip (1).txt does not
                    return mock.Mock(returncode=0 if args[1].endswith("/clip.txt'") else 1)
                if args[0] == "push":
                    pushed.append(args[2])
                return mock.Mock(returncode=0)

            with (
                mock.patch.object(daemon, "log"),
                mock.patch.object(daemon, "find_usb_serial_for_target", return_value="SER123"),
                mock.patch.object(daemon, "adb_forward_free_port", return_value=61234),
                mock.patch.object(daemon, "target_tailscale_ip", return_value=""),
                mock.patch.object(daemon, "try_stream_to_phone", return_value=daemon.STREAM_NO_ANSWER),
                mock.patch.object(daemon.time, "sleep"),
                mock.patch.object(daemon, "adb", side_effect=fake_adb),
            ):
                daemon._push_to_single_target([str(sample)], [("clip.txt", sample, 3)], "s23", {"token": "tok"})

        self.assertEqual(pushed, ["/sdcard/Download/QuickPush/clip (1).txt"])


class TestReceiveAck(unittest.TestCase):
    """Phone -> PC: the PC must drop files it couldn't write and say so ('E'), else confirm ('D')."""

    def _send_one_file(self, dest: Path, name: str, data: bytes, open_unique=None) -> bytes:
        patches = [mock.patch.object(daemon, "DEST_DIR", dest), mock.patch.object(daemon, "log")]
        if open_unique is not None:
            patches.append(mock.patch.object(daemon, "open_unique", side_effect=open_unique))
        for p in patches:
            p.start()
        srv = daemon.Server(("127.0.0.1", 0), daemon.Handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            tok = daemon.TOKEN.encode("utf-8")
            with socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=5.0) as s:
                s.sendall(len(tok).to_bytes(2, "big") + tok)
                self.assertEqual(daemon.recv_exact(s, 1), b"K")
                nb = name.encode("utf-8")
                s.sendall(len(data).to_bytes(8, "big") + len(nb).to_bytes(2, "big") + nb + data)
                s.shutdown(socket.SHUT_WR)
                return s.recv(1)
        finally:
            srv.shutdown()
            srv.server_close()
            for p in patches:
                p.stop()

    def test_saved_file_is_confirmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            ack = self._send_one_file(Path(tmp), "photo.jpg", b"jpegdata")
            self.assertEqual(ack, b"D")
            self.assertEqual((Path(tmp) / "photo.jpg").read_bytes(), b"jpegdata")

    def test_write_failure_deletes_file_and_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)

            class DiskFull:
                def __init__(self, path):
                    self._f = open(path, "xb")
                    self.name = str(path)

                def write(self, _data):
                    raise OSError(28, "No space left on device")

                def close(self):
                    self._f.close()

            ack = self._send_one_file(dest, "video.mp4", b"x" * 4096, open_unique=lambda d, n: DiskFull(d / n))
            self.assertEqual(ack, b"E")
            self.assertFalse((dest / "video.mp4").exists(), "a truncated file must not be left behind")


class RecordingHud(daemon.quickpush_hud.HudControllerBase):
    def __init__(self):
        super().__init__()
        self.sessions = []
        self.snapshots = []

    def _on_session_started(self, session):
        self.sessions.append(session)
        self.snapshots.append(session.snapshot())

    def _notify_session_update(self, session, force=False):
        self.snapshots.append(session.snapshot())


class TestHudAndBatchProtocol(unittest.TestCase):
    def test_receive_batch_header_updates_hud_and_is_not_saved_as_file(self):
        hud = RecordingHud()
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            with (
                mock.patch.object(daemon, "DEST_DIR", dest),
                mock.patch.object(daemon, "HUD", hud),
                mock.patch.object(daemon, "log"),
            ):
                srv = daemon.Server(("127.0.0.1", 0), daemon.Handler)
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                try:
                    tok = daemon.TOKEN.encode("utf-8")
                    with socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=5.0) as s:
                        s.sendall(len(tok).to_bytes(2, "big") + tok)
                        self.assertEqual(daemon.recv_exact(s, 1), b"K")
                        bm = b"__QUICKPUSH_BATCH__:2"
                        s.sendall((11).to_bytes(8, "big") + len(bm).to_bytes(2, "big") + bm)
                        for name, payload in (("a.txt", b"hello"), ("b.txt", b"world!")):
                            nb = name.encode("utf-8")
                            s.sendall(len(payload).to_bytes(8, "big") + len(nb).to_bytes(2, "big") + nb + payload)
                        s.shutdown(socket.SHUT_WR)
                        self.assertEqual(s.recv(1), b"D")
                finally:
                    srv.shutdown()
                    srv.server_close()

            self.assertEqual(sorted(p.name for p in dest.iterdir()), ["a.txt", "b.txt"])
            self.assertEqual(len(hud.sessions), 1)
            snap = hud.sessions[0].snapshot()
            self.assertEqual(snap["direction"], "receive")
            self.assertEqual(snap["status"], "finished")
            self.assertEqual(snap["percent"], 100)
            self.assertTrue(snap["can_open_folder"])

    def test_receive_text_push_skips_hud(self):
        hud = RecordingHud()
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(daemon, "DEST_DIR", Path(tmp)),
                mock.patch.object(daemon, "HUD", hud),
                mock.patch.object(daemon, "handle_shared_text") as mock_text,
                mock.patch.object(daemon, "log"),
            ):
                srv = daemon.Server(("127.0.0.1", 0), daemon.Handler)
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                try:
                    tok = daemon.TOKEN.encode("utf-8")
                    with socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=5.0) as s:
                        s.sendall(len(tok).to_bytes(2, "big") + tok)
                        self.assertEqual(daemon.recv_exact(s, 1), b"K")
                        marker = b"__QUICKPUSH_TEXT_CLIP__"
                        body = b"https://example.com"
                        s.sendall(len(body).to_bytes(8, "big") + len(marker).to_bytes(2, "big") + marker + body)
                        s.shutdown(socket.SHUT_WR)
                        self.assertEqual(s.recv(1), b"D")
                finally:
                    srv.shutdown()
                    srv.server_close()

            mock_text.assert_called_once_with("https://example.com", auto_open=False)
            self.assertEqual(len(hud.sessions), 0)

    def test_cancelled_stream_does_not_fallback_or_notify_error(self):
        hud = RecordingHud()
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "clip.bin"
            sample.write_bytes(b"x" * 1024)
            sess = hud.start_session("send", "SENDING · S23", [("s23", "S23")], total_bytes=1024, total_files=1)
            tp = sess.target("s23")
            sess.cancel()

            daemon._tls.target_progress = tp
            try:
                with (
                    mock.patch.object(daemon, "log"),
                    mock.patch.object(daemon, "notify_failure") as mock_notify,
                    mock.patch.object(daemon, "find_usb_serial_for_target", return_value=None),
                    mock.patch.object(daemon, "target_tailscale_ip", return_value="100.64.0.10"),
                    mock.patch.object(daemon.subprocess, "run") as mock_run,
                ):
                    daemon._push_to_single_target([str(sample)], [("clip.bin", sample, 1024)], "s23", {"token": "tok"})
            finally:
                daemon._tls.target_progress = None

            mock_notify.assert_not_called()
            mock_run.assert_not_called()
            self.assertEqual(sess.snapshot()["status"], "cancelled")

    def test_rate_tracker_and_dual_target_snapshot(self):
        qh = daemon.quickpush_hud
        rt = qh.RateTracker(start_ns=0)
        self.assertTrue(rt.on_progress(1_000_000_000, 10 * 1024 * 1024, 50 * 1024 * 1024))
        self.assertEqual(qh.format_speed(rt.displayed_speed), "10 MB/s")
        self.assertEqual(qh.format_eta(rt.displayed_eta), "4s left")
        self.assertEqual(qh.format_bytes(1536), "1.5 KB")
        self.assertEqual(qh.format_elapsed(65_000), "1:05")

        hud = RecordingHud()
        sess = hud.start_session(
            "send",
            "SENDING · S23 + TAB S8",
            [("s23", "S23"), ("tabs8", "Tab S8")],
            total_bytes=1000,
            total_files=1,
        )
        sess.target("s23").set_route("USB")
        sess.target("s23").add_bytes(1000)
        sess.target("s23").finish("USB")
        sess.target("tabs8").set_route("Tailscale")
        sess.target("tabs8").add_bytes(500)
        snap = sess.snapshot()
        self.assertEqual(snap["percent"], 75)
        self.assertEqual(snap["status"], "active")
        self.assertEqual(len(snap["targets"]), 2)
        self.assertEqual(snap["targets"][0]["status"], "finished")
        self.assertEqual(snap["targets"][1]["percent"], 50)


class TestAutoInstallProtocol(unittest.TestCase):
    def test_parse_send_options_install_code_and_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            apk = Path(tmp) / "app.apk"
            apk.write_bytes(b"PK")

            tgt, paths, code = daemon.parse_send_options(["--target", "s23", "--install-code", "ABCD1234", str(apk)])
            self.assertEqual(tgt, "s23")
            self.assertEqual(paths, [str(apk.resolve())])
            self.assertEqual(code, "ABCD1234")

            tgt2, paths2, code2 = daemon.parse_send_options(["--install-code=XYZ99", str(apk)])
            self.assertEqual(tgt2, "s23")
            self.assertEqual(paths2, [str(apk.resolve())])
            self.assertEqual(code2, "XYZ99")

            with mock.patch.object(daemon, "load_auto_install_code", return_value="FROMCFG"):
                tgt3, paths3, code3 = daemon.parse_send_options(["--install", "--target=tabs8", str(apk)])
                self.assertEqual(tgt3, "tabs8")
                self.assertEqual(paths3, [str(apk.resolve())])
                self.assertEqual(code3, "FROMCFG")

    def test_try_stream_to_phone_sends_auto_install_frame(self):
        received_frames = []

        def server_fn(srv):
            conn, _ = srv.accept()
            with conn:
                tlen = int.from_bytes(daemon.recv_exact(conn, 2), "big")
                _ = daemon.recv_exact(conn, tlen)
                conn.sendall(b"K")
                while True:
                    head = daemon.recv_exact(conn, 8)
                    if head is None:
                        break
                    sz = int.from_bytes(head, "big")
                    nlen = int.from_bytes(daemon.recv_exact(conn, 2), "big")
                    name = daemon.recv_exact(conn, nlen).decode("utf-8")
                    if name.startswith("__QUICKPUSH_BATCH__:"):
                        received_frames.append((name, sz, b""))
                    else:
                        body = daemon.recv_exact(conn, sz) if sz > 0 else b""
                        received_frames.append((name, sz, body))
                conn.sendall(b"D")

        with tempfile.TemporaryDirectory() as tmp:
            apk = Path(tmp) / "demo.apk"
            apk.write_bytes(b"APKDATA")
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            port = srv.getsockname()[1]
            th = threading.Thread(target=server_fn, args=(srv,), daemon=True)
            th.start()
            try:
                res = daemon.try_stream_to_phone(
                    "127.0.0.1",
                    "tok",
                    [("demo.apk", apk, 7)],
                    2.0,
                    port=port,
                    install_code="SECRET42",
                )
            finally:
                th.join(timeout=2.0)
                srv.close()

        self.assertEqual(res, daemon.STREAM_OK)
        self.assertEqual(
            received_frames,
            [
                ("__QUICKPUSH_BATCH__:1", 7, b""),
                ("__QUICKPUSH_AUTO_INSTALL__", 8, b"SECRET42"),
                ("demo.apk", 7, b"APKDATA"),
            ],
        )

    def test_handler_forwards_install_code_in_pc_send(self):
        recorded = []

        def fake_enqueue(paths, target="s23", install_code=None):
            recorded.append((target, list(paths), install_code))

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(daemon, "DEST_DIR", Path(tmp)),
                mock.patch.object(daemon, "enqueue_pc_send", side_effect=fake_enqueue),
            ):
                srv = daemon.Server(("127.0.0.1", 0), daemon.Handler)
                port = srv.server_address[1]
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                try:
                    marker = b"__QUICKPUSH_PC_SEND__"
                    tok = daemon.TOKEN.encode("utf-8")
                    payload = json.dumps(
                        {"target": "s23", "paths": ["C:\\app.apk"], "install_code": "MYCODE"}
                    ).encode("utf-8")
                    with socket.create_connection(("127.0.0.1", port), timeout=2.0) as s:
                        s.sendall(len(tok).to_bytes(2, "big") + tok)
                        self.assertEqual(daemon.recv_exact(s, 1), b"K")
                        s.sendall(
                            len(payload).to_bytes(8, "big")
                            + len(marker).to_bytes(2, "big")
                            + marker
                            + payload
                        )
                    deadline = time.monotonic() + 2.0
                    while not recorded and time.monotonic() < deadline:
                        time.sleep(0.02)
                finally:
                    srv.shutdown()
                    srv.server_close()

        self.assertEqual(recorded, [("s23", ["C:\\app.apk"], "MYCODE")])


class TestServerAuthHardening(unittest.TestCase):
    def tearDown(self):
        with daemon._auth_lock:
            daemon._auth_failures.clear()

    def test_localhost_server_rejects_wrong_token_and_locks_out_after_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(daemon, "DEST_DIR", Path(tmp)),
                mock.patch.object(daemon, "log"),
            ):
                srv = daemon.Server(("127.0.0.1", 0), daemon.Handler)
                port = srv.server_address[1]
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                try:
                    # Wrong token must be rejected
                    for _ in range(daemon.AUTH_MAX_FAILURES):
                        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as s:
                            s.sendall((5).to_bytes(2, "big") + b"wrong")
                            self.assertIsNone(daemon.recv_exact(s, 1))

                    # Even the valid token is blocked while locked out
                    tok = daemon.TOKEN.encode("utf-8")
                    with socket.create_connection(("127.0.0.1", port), timeout=2.0) as s:
                        s.sendall(len(tok).to_bytes(2, "big") + tok)
                        self.assertIsNone(daemon.recv_exact(s, 1))
                finally:
                    srv.shutdown()
                    srv.server_close()


if __name__ == "__main__":
    unittest.main()
