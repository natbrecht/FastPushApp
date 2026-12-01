"""QuickPush Windows daemon.

Run silently at startup with pythonw.exe.

- Tunnel thread: wait for USB device -> adb reverse -> wait for disconnect.
- Receiver: 127.0.0.1:50505, protocol per file:
    8-byte BE size | 2-byte BE name length | UTF-8 relative path or name | raw bytes
"""
import ctypes
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import socketserver
import subprocess
import sys
import queue
import threading
import time
import webbrowser
import winreg
from pathlib import Path

PORT = 50505
PORT_PHONE = 50506
# Destination folder (overridable via "dest_dir" in quickpush_config.json).
DEFAULT_DEST_DIR = Path.home() / "Desktop" / "QuickPushed"
DEST_DIR = DEFAULT_DEST_DIR
CFG_PATH = Path(__file__).with_name("quickpush_config.json")

CREATE_NO_WINDOW = 0x08000000

# 256 KB chunks + 4 MB socket buffers keep a USB 3 link busy while giving smooth ~20 Hz HUD progress.
RECV_CHUNK = 256 * 1024
SOCK_BUF = 4 * 1024 * 1024

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import quickpush_hud  # noqa: E402

HUD: quickpush_hud.HudControllerBase = quickpush_hud.NullHudController()
_tls = threading.local()


def _current_target_progress() -> quickpush_hud.TargetProgress | None:
    return getattr(_tls, "target_progress", None)


def find_adb():
    found = shutil.which("adb")
    if found:
        return found
    for base in (
        Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk",
        Path(os.environ.get("ANDROID_HOME", "x")),
        Path(os.environ.get("ANDROID_SDK_ROOT", "x")),
    ):
        p = base / "platform-tools" / "adb.exe"
        if p.exists():
            return str(p)
    return "adb"


ADB_PATH = find_adb()


def log(msg: str):
    """Best-effort lightweight log to quickpush_daemon.log (bounded)."""
    try:
        lp = Path(__file__).with_name("quickpush_daemon.log")
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(lp, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def adb(*args, serial: str | None = None):
    cmd = [ADB_PATH]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW,
    )


def is_cable_serial(serial: str) -> bool:
    """True for a USB-attached device; wireless adb serials are `ip:port` or `adb-…._adb-tls-connect._tcp`."""
    return ":" not in serial and "._adb" not in serial


def list_usb_adb_devices() -> list[tuple[str, str]]:
    """Return `[(serial, model_or_raw), ...]` for online ADB devices attached by cable (wireless adb is skipped)."""
    try:
        r = subprocess.run(
            [ADB_PATH, "devices", "-l"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=CREATE_NO_WINDOW,
        )
        out: list[tuple[str, str]] = []
        for line in r.stdout.splitlines():
            line = line.strip()
            if not line or line.startswith("List of devices"):
                continue
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device" and is_cable_serial(parts[0]):
                serial = parts[0]
                model = ""
                for kv in parts[2:]:
                    if kv.startswith("model:"):
                        model = kv.split(":", 1)[1]
                        break
                out.append((serial, model))
        return out
    except Exception:
        return []


def tunnel_loop():
    """Keep `adb reverse tcp:50505` (phone -> PC over USB) on every cabled device.

    Per serial, so it also works with the S23 and the Tab plugged in at once (a bare
    `adb reverse` fails with "more than one device"). Re-applied on reconnect and every
    ~30 s in case the adb server was restarted underneath us.
    """
    adb("start-server")
    done: set[str] = set()
    tick = 0
    while True:
        try:
            current = {serial for serial, _ in list_usb_adb_devices()}
            if tick % 10 == 0:
                done.clear()
            for serial in current - done:
                if adb("reverse", f"tcp:{PORT}", f"tcp:{PORT}", serial=serial).returncode == 0:
                    done.add(serial)
            done &= current
        except Exception:
            pass
        tick += 1
        time.sleep(3)


def sanitize_segment(seg: str) -> str:
    seg = re.sub(r'[<>:"|?*\x00-\x1f]', "_", seg).strip(" .")
    return seg or "_"


def resolve_relative_parts(raw_name: str) -> list[str]:
    parts = [
        sanitize_segment(p)
        for p in raw_name.replace("\\", "/").split("/")
        if p and p not in (".", "..")
    ]
    return parts or ["file"]


def reserve_unique_dir(parent: Path, name: str) -> str:
    """Atomically reserve a unique subfolder inside parent, appending (1), (2)... if needed."""
    n = 0
    while True:
        candidate_name = name if n == 0 else f"{name} ({n})"
        candidate = parent / candidate_name
        try:
            candidate.mkdir(parents=False, exist_ok=False)
            return candidate_name
        except FileExistsError:
            n += 1


def open_unique(directory: Path, name: str):
    """Atomically create a file, appending (1), (2)... if it exists."""
    p = Path(name)
    stem, suffix = p.stem, p.suffix
    n = 0
    while True:
        candidate = directory / (name if n == 0 else f"{stem} ({n}){suffix}")
        try:
            return open(candidate, "xb")
        except FileExistsError:
            n += 1


def recv_exact(sock, n):
    buf = bytearray()
    try:
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                return None
            buf += chunk
    except OSError:
        return None
    return bytes(buf)


def set_windows_clipboard(text: str):
    """Copy Unicode text directly to the Windows clipboard."""
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.OpenClipboard.argtypes = [ctypes.c_void_p]
        user32.OpenClipboard.restype = ctypes.c_int
        user32.EmptyClipboard.restype = ctypes.c_int
        user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p
        user32.CloseClipboard.restype = ctypes.c_int
        kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = ctypes.c_int

        data = (text + "\x00").encode("utf-16le")
        if user32.OpenClipboard(None):
            try:
                user32.EmptyClipboard()
                hmem = kernel32.GlobalAlloc(0x0002, len(data))
                if hmem:
                    ptr = kernel32.GlobalLock(hmem)
                    if ptr:
                        ctypes.memmove(ptr, data, len(data))
                        kernel32.GlobalUnlock(hmem)
                        user32.SetClipboardData(13, hmem)  # CF_UNICODETEXT = 13
                        return
            finally:
                user32.CloseClipboard()
    except Exception:
        pass
    try:
        subprocess.run(
            ["clip.exe"],
            input=text.encode("utf-16le"),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        pass


def handle_shared_text(text: str, auto_open: bool):
    set_windows_clipboard(text)
    if auto_open:
        m = re.search(r"https?://\S+", text.strip())
        if m:
            try:
                webbrowser.open(m.group(0))
            except Exception:
                pass


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        # One writer thread per connection (not per file): receiving and disk writing
        # are pipelined, and many small files no longer pay thread start-up each.
        q = queue.Queue(maxsize=16)
        err = []

        def writer():
            while True:
                item = q.get()
                if item is None:
                    return
                f, data = item
                if data is None or data is False:
                    filepath = Path(f.name)
                    try:
                        f.close()
                    except Exception as e:
                        err.append(e)
                    # After any write error this file (and every later one) is incomplete.
                    if data is False or err:
                        try:
                            filepath.unlink(missing_ok=True)
                            parent = filepath.parent
                            while parent != DEST_DIR and DEST_DIR in parent.parents:
                                parent.rmdir()
                                parent = parent.parent
                        except Exception:
                            pass
                    continue
                if err:
                    continue  # keep draining so the receiver never blocks
                try:
                    f.write(data)
                except Exception as e:
                    err.append(e)

        t = threading.Thread(target=writer, daemon=True)
        t.start()
        status = None
        rx_state: dict = {"session": None, "tp": None, "route": "USB"}
        try:
            status = self._receive(self.request, q, err, rx_state)
        finally:
            q.put(None)
            t.join()
        rx_session = rx_state.get("session")
        rx_tp = rx_state.get("tp")
        if rx_session is not None:
            rx_session.unregister_socket(self.request)
        if status == "fail" or err:
            log(f"receive incomplete ({err[0] if err else 'connection dropped'}); partial file removed")
            if rx_tp is not None:
                if rx_session is not None and rx_session.cancel_event.is_set():
                    rx_tp.mark_cancelled()
                else:
                    rx_tp.fail(str(err[0]) if err else "Receive interrupted")
        elif status == "ok" and rx_tp is not None:
            rx_tp.finish(rx_state.get("route"))
        if status is not None:
            # After the sender half-closes: 'D' = everything is on disk, 'E' = something was
            # dropped. Senders that don't read it (old builds) just see the close as before.
            # Over USB this never arrives: adb tears the stream down on the sender's half-close.
            try:
                self.request.sendall(b"D" if status == "ok" and not err else b"E")
            except OSError:
                pass

    def _receive(self, sock, q, err, rx_state=None):
        # Handshake: 2-byte BE length | secret. Both localhost and Tailnet listeners require the
        # shared secret and throttle repeated failures per peer IP. 'K' tells the peer we're live.
        peer_ip = ""
        try:
            peer_ip = sock.getpeername()[0]
        except Exception:
            pass
        if self.server.require_token and _is_auth_locked(peer_ip):
            log(f"auth locked out for peer {peer_ip or 'unknown'}")
            return
        try:
            sock.settimeout(10)
            tlen = recv_exact(sock, 2)
            if tlen is None:
                return
            tok = recv_exact(sock, int.from_bytes(tlen, "big"))
            if tok is None:
                return
            expected = TOKEN.encode("utf-8")
            if self.server.require_token and (not expected or not hmac.compare_digest(tok, expected)):
                _record_auth_failure(peer_ip)
                log(f"rejected invalid token from {peer_ip or 'unknown'}")
                return
            if self.server.require_token:
                _clear_auth_failures(peer_ip)
            sock.sendall(b"K")
            sock.settimeout(None)
        except OSError:
            return
        DEST_DIR.mkdir(parents=True, exist_ok=True)
        root_dir_map = {}
        in_route = "USB" if peer_ip in ("127.0.0.1", "::1", "") else "Tailscale"
        if rx_state is not None:
            rx_state["route"] = in_route

        batch_total_bytes = 0
        batch_total_files = 0
        file_index = 0

        def ensure_rx_hud():
            if rx_state is None:
                return None, None
            sess = rx_state.get("session")
            tp = rx_state.get("tp")
            if sess is None:
                sess = HUD.start_session(
                    direction="receive",
                    title="RECEIVING · PHONE",
                    target_specs=[("phone", "Phone")],
                    total_bytes=batch_total_bytes,
                    total_files=batch_total_files,
                    open_folder_dir=DEST_DIR,
                )
                sess.register_socket(sock)
                tp = sess.target("phone")
                tp.set_route(in_route, indeterminate=(batch_total_bytes <= 0))
                rx_state["session"] = sess
                rx_state["tp"] = tp
            return sess, tp

        while True:
            head = recv_exact(sock, 8)
            if head is None:
                if rx_state and rx_state.get("session") and rx_state["session"].cancel_event.is_set():
                    return "fail"
                return "ok"
            size = int.from_bytes(head, "big")
            nlen = recv_exact(sock, 2)
            if nlen is None:
                return "fail"
            raw = recv_exact(sock, int.from_bytes(nlen, "big"))
            if raw is None:
                return "fail"
            raw_name = raw.decode("utf-8", errors="replace")
            if raw_name == "__QUICKPUSH_PHONE_CFG__":
                if 0 <= size <= 4096:
                    payload = recv_exact(sock, size) if size > 0 else b""
                    if payload is not None:
                        folder = payload.decode("utf-8", errors="replace").strip().strip("/")
                        update_phone_cfg(folder, peer_ip)
                continue
            if raw_name.startswith("__QUICKPUSH_BATCH__:"):
                batch_total_bytes = max(0, size)
                try:
                    batch_total_files = max(1, int(raw_name.split(":", 1)[1]))
                except ValueError:
                    batch_total_files = 1
                _, tp = ensure_rx_hud()
                if tp is not None:
                    tp.set_totals(batch_total_bytes, batch_total_files)
                continue
            if raw_name == "__QUICKPUSH_PC_SEND__":
                if 0 < size <= 10 * 1024 * 1024:
                    payload = recv_exact(sock, size)
                    if payload is not None:
                        try:
                            data = json.loads(payload.decode("utf-8", errors="replace"))
                            if isinstance(data, list):
                                enqueue_pc_send([str(p) for p in data], target="s23")
                            elif isinstance(data, dict):
                                paths = data.get("paths") or []
                                target = str(data.get("target") or "s23")
                                install_code = str(data.get("install_code") or "").strip() or None
                                if isinstance(paths, list):
                                    if install_code:
                                        enqueue_pc_send(
                                            [str(p) for p in paths],
                                            target=target,
                                            install_code=install_code,
                                        )
                                    else:
                                        enqueue_pc_send([str(p) for p in paths], target=target)
                        except Exception:
                            pass
                continue
            if raw_name in ("__QUICKPUSH_TEXT_OPEN__", "__QUICKPUSH_TEXT_CLIP__"):
                if size < 0 or size > 10 * 1024 * 1024:
                    return "fail"
                payload = recv_exact(sock, size) if size > 0 else b""
                if payload is None:
                    return "fail"
                handle_shared_text(
                    payload.decode("utf-8", errors="replace"),
                    auto_open=(raw_name == "__QUICKPUSH_TEXT_OPEN__"),
                )
                continue

            rx_session, rx_tp = ensure_rx_hud()
            file_index += 1
            parts = resolve_relative_parts(raw_name)
            if len(parts) == 1:
                target_dir = DEST_DIR
                filename = parts[0]
            else:
                top = parts[0]
                if top not in root_dir_map:
                    root_dir_map[top] = reserve_unique_dir(DEST_DIR, top)
                target_dir = DEST_DIR.joinpath(root_dir_map[top], *parts[1:-1])
                target_dir.mkdir(parents=True, exist_ok=True)
                filename = parts[-1]

            if err:
                return "fail"
            remaining = size
            f = open_unique(target_dir, filename)
            if rx_session is not None:
                if len(parts) == 1:
                    rx_session.add_reveal_path(Path(f.name))
                else:
                    rx_session.add_reveal_path(DEST_DIR / root_dir_map[parts[0]])
            if rx_tp is not None:
                rx_tp.start_file(file_index, filename, file_size=size)
            complete = False
            try:
                while remaining > 0:
                    if rx_session is not None and rx_session.cancel_event.is_set():
                        break
                    chunk = sock.recv(min(RECV_CHUNK, remaining))
                    if not chunk:
                        break
                    q.put((f, chunk))
                    remaining -= len(chunk)
                    if rx_tp is not None:
                        rx_tp.add_bytes(len(chunk))
                complete = remaining == 0 and not (rx_session is not None and rx_session.cancel_event.is_set())
            except OSError:
                complete = False
            finally:
                q.put((f, None if complete else False))  # writer closes (and deletes if incomplete)
            if not complete:
                return "fail"


class Server(socketserver.ThreadingTCPServer):
    # On Windows SO_REUSEADDR lets multiple copies bind the same port; bind exclusively.
    allow_reuse_address = False
    daemon_threads = True
    require_token = True  # require shared secret on both localhost (USB/IPC) and Tailscale

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCK_BUF)
        super().server_bind()


class TailnetServer(Server):
    require_token = True


_auth_lock = threading.Lock()
_auth_failures: dict[str, tuple[int, float]] = {}  # peer_ip -> (fail_count, locked_until_monotonic)
AUTH_MAX_FAILURES = 5
AUTH_LOCKOUT_SECS = 30.0


def _is_auth_locked(peer_ip: str) -> bool:
    key = peer_ip or "unknown"
    now = time.monotonic()
    with _auth_lock:
        entry = _auth_failures.get(key)
        if not entry:
            return False
        _, locked_until = entry
        if locked_until > now:
            return True
        if locked_until > 0:
            _auth_failures.pop(key, None)
        return False


def _record_auth_failure(peer_ip: str):
    key = peer_ip or "unknown"
    now = time.monotonic()
    with _auth_lock:
        count, locked_until = _auth_failures.get(key, (0, 0.0))
        if locked_until > now:
            return
        count += 1
        if count >= AUTH_MAX_FAILURES:
            _auth_failures[key] = (0, now + AUTH_LOCKOUT_SECS)
        else:
            _auth_failures[key] = (count, 0.0)


def _clear_auth_failures(peer_ip: str):
    key = peer_ip or "unknown"
    with _auth_lock:
        _auth_failures.pop(key, None)


_cfg_lock = threading.Lock()


def read_cfg() -> dict:
    try:
        return json.loads(CFG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_cfg(data: dict):
    try:
        CFG_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass


def load_token():
    """Shared secret for wireless transfers; generated on first run, kept next to the script."""
    with _cfg_lock:
        data = read_cfg()
        if "token" in data and data["token"]:
            return data["token"]
        token = secrets.token_urlsafe(16)
        data["token"] = token
        write_cfg(data)
        return token


_INSTALL_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def load_auto_install_code() -> str:
    """Shared code for `--install`; generated on first use and stored in quickpush_config.json."""
    with _cfg_lock:
        data = read_cfg()
        existing = str(data.get("auto_install_code") or "").strip()
        if existing:
            return existing
        code = "".join(secrets.choice(_INSTALL_CODE_ALPHABET) for _ in range(8))
        data["auto_install_code"] = code
        write_cfg(data)
        return code


def update_phone_cfg(receive_folder: str, peer_ip: str):
    with _cfg_lock:
        data = read_cfg()
        changed = False
        if receive_folder:
            if data.get("receive_folder") != receive_folder:
                data["receive_folder"] = receive_folder
                changed = True
            if peer_ip.startswith("100."):
                tf = data.setdefault("target_folders", {})
                if isinstance(tf, dict) and tf.get(peer_ip) != receive_folder:
                    tf[peer_ip] = receive_folder
                    changed = True
        if peer_ip.startswith("100.") and data.get("phone_ip") != peer_ip:
            data["phone_ip"] = peer_ip
            changed = True
        if changed:
            write_cfg(data)


def load_dest_dir() -> Path:
    raw = str(read_cfg().get("dest_dir") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return DEFAULT_DEST_DIR


TOKEN = load_token()
DEST_DIR = load_dest_dir()

# Populate personal Tailscale names / IPs in quickpush_config.json under "targets".
DEFAULT_TARGETS = {
    "s23": {
        "label": "S23",
        "tailscale_name": "",
        "tailscale_ip": "",
        "adb_model_prefix": "SM-S916",
    },
    "tabs8": {
        "label": "Tab S8",
        "tailscale_name": "",
        "tailscale_ip": "",
        "adb_model_prefix": "SM-X",
    },
}

_send_lock = threading.Lock()
_pending_send_by_target: dict[tuple[str, str], list[str]] = {}
_send_timers: dict[tuple[str, str], threading.Timer] = {}


def normalize_target(target: str | None) -> str:
    t = (target or "s23").strip().lower()
    if t in ("s23", "tabs8", "both"):
        return t
    return "s23"


def enqueue_pc_send(paths: list[str], target: str = "s23", install_code: str | None = None):
    """Coalesce multiple Explorer right-click invocations into a single batch per (target, install_code)."""
    tgt = normalize_target(target)
    code = (install_code or "").strip()
    key = (tgt, code)
    with _send_lock:
        bucket = _pending_send_by_target.setdefault(key, [])
        for p in paths:
            if p and p not in bucket:
                bucket.append(p)
        old_timer = _send_timers.get(key)
        if old_timer is not None:
            old_timer.cancel()
        tmr = threading.Timer(0.25, _flush_pc_send, args=(key,))
        tmr.daemon = True
        _send_timers[key] = tmr
        tmr.start()


def _flush_pc_send(key: tuple[str, str]):
    with _send_lock:
        batch = list(_pending_send_by_target.pop(key, []))
        _send_timers.pop(key, None)
    if batch:
        tgt, code = key
        kwargs = {"target": tgt}
        if code:
            kwargs["install_code"] = code
        threading.Thread(target=push_to_phone, args=(batch,), kwargs=kwargs, daemon=True).start()


def collect_pc_items(raw_paths: list[str]) -> list[tuple[str, Path, int]]:
    """Expand files and folders into (relative_wire_name, Path, size)."""
    items: list[tuple[str, Path, int]] = []
    for raw in raw_paths:
        root = Path(raw)
        if not root.exists():
            continue
        if root.is_file():
            try:
                items.append((root.name, root, root.stat().st_size))
            except OSError:
                pass
        elif root.is_dir():
            base_parent = root.parent
            for dirpath, _, filenames in os.walk(root):
                dp = Path(dirpath)
                for fn in filenames:
                    fp = dp / fn
                    try:
                        rel = fp.relative_to(base_parent).as_posix()
                        items.append((rel, fp, fp.stat().st_size))
                    except OSError:
                        pass
    return items


STREAM_OK = "ok"
STREAM_NO_ANSWER = "no_answer"  # nothing was sent: safe to try the next route
STREAM_BROKEN = "broken"  # died mid-transfer (or receiver said 'E'): another route would duplicate files
STREAM_CANCELLED = "cancelled"  # user clicked Cancel on the HUD


def try_stream_to_phone(
    host: str,
    token: str,
    items: list[tuple[str, Path, int]],
    timeout_s: float,
    port: int = PORT_PHONE,
    install_code: str | None = None,
) -> str:
    """Stream `items` to a QuickPush receiver; returns STREAM_OK / STREAM_NO_ANSWER / STREAM_BROKEN / STREAM_CANCELLED."""
    tp = _current_target_progress()
    if tp is not None and tp.is_cancelled():
        return STREAM_CANCELLED
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if tp is not None:
        tp.register_socket(s)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SOCK_BUF)
        s.settimeout(timeout_s)
        s.connect((host, port))
        tb = token.encode("utf-8")
        s.sendall(len(tb).to_bytes(2, "big") + tb)
        if recv_exact(s, 1) != b"K":
            s.close()
            if tp is not None and tp.is_cancelled():
                return STREAM_CANCELLED
            return STREAM_NO_ANSWER
    except OSError:
        if tp is not None:
            tp.unregister_socket(s)
        try:
            s.close()
        except Exception:
            pass
        if tp is not None and tp.is_cancelled():
            return STREAM_CANCELLED
        return STREAM_NO_ANSWER

    try:
        s.settimeout(60.0)  # a dead link fails within a minute instead of hanging forever
        total_bytes = sum(sz for _, _, sz in items)
        if tp is not None:
            tp.set_totals(total_bytes, len(items))
        batch_marker = f"__QUICKPUSH_BATCH__:{len(items)}".encode("utf-8")
        s.sendall(total_bytes.to_bytes(8, "big") + len(batch_marker).to_bytes(2, "big") + batch_marker)

        clean_code = (install_code or "").strip()
        if clean_code:
            code_bytes = clean_code.encode("utf-8")
            install_marker = b"__QUICKPUSH_AUTO_INSTALL__"
            s.sendall(
                len(code_bytes).to_bytes(8, "big")
                + len(install_marker).to_bytes(2, "big")
                + install_marker
                + code_bytes
            )

        for idx, (rel_name, fp, sz) in enumerate(items, start=1):
            if tp is not None and tp.is_cancelled():
                return STREAM_CANCELLED
            if tp is not None:
                tp.start_file(idx, Path(rel_name).name)
            nb = rel_name.encode("utf-8")
            s.sendall(sz.to_bytes(8, "big") + len(nb).to_bytes(2, "big") + nb)
            with open(fp, "rb") as f:
                while True:
                    if tp is not None and tp.is_cancelled():
                        return STREAM_CANCELLED
                    buf = f.read(RECV_CHUNK)
                    if not buf:
                        break
                    s.sendall(buf)
                    if tp is not None:
                        tp.add_bytes(len(buf))

        ack = b""
        try:
            s.shutdown(socket.SHUT_WR)
            s.settimeout(10.0)
            ack = s.recv(1)
        except OSError:
            pass
        if tp is not None and tp.is_cancelled():
            return STREAM_CANCELLED
        if ack == b"E":
            log(f"{host}:{port}: receiver reported it could not save every file")
            return STREAM_BROKEN
        return STREAM_OK
    except OSError as exc:
        if tp is not None and tp.is_cancelled():
            return STREAM_CANCELLED
        log(f"{host}:{port}: transfer broke midway: {exc}")
        return STREAM_BROKEN
    finally:
        if tp is not None:
            tp.unregister_socket(s)
        try:
            s.close()
        except Exception:
            pass


def resolve_target_info(target: str, cfg: dict) -> dict:
    base = dict(DEFAULT_TARGETS.get(target, DEFAULT_TARGETS["s23"]))
    overrides = (cfg.get("targets") or {}).get(target)
    if isinstance(overrides, dict):
        base.update({k: v for k, v in overrides.items() if v})
    return base


def target_tailscale_ip(target: str, cfg: dict) -> str:
    info = resolve_target_info(target, cfg)
    ts_name = str(info.get("tailscale_name") or "").strip()
    if ts_name:
        exe = shutil.which("tailscale") or r"C:\Program Files\Tailscale\tailscale.exe"
        try:
            r = subprocess.run(
                [exe, "ip", "-4", ts_name],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
            )
            for line in r.stdout.split():
                if line.startswith("100."):
                    return line
        except Exception:
            pass
    return str(info.get("tailscale_ip") or "").strip()


def sh_quote(s: str) -> str:
    """Single-quote for the Android device shell."""
    return "'" + s.replace("'", "'\\''") + "'"


def unique_remote_path(serial: str, remote_dir: str, name: str, is_dir: bool) -> str:
    """First of `name`, `name (1)`, ... that doesn't exist in `remote_dir` (same scheme as the receivers)."""
    p = Path(name)
    stem, suffix = (name, "") if is_dir else (p.stem, p.suffix)
    for n in range(1000):
        candidate = f"{remote_dir}/{name if n == 0 else f'{stem} ({n}){suffix}'}"
        # `test -e` exit status comes back through adb shell: 0 = taken.
        if adb("shell", f"test -e {sh_quote(candidate)}", serial=serial).returncode != 0:
            return candidate
    raise OSError(f"no free name for {name} in {remote_dir}")


def _norm_model(model: str) -> str:
    """`adb devices -l` swaps non-alphanumerics for '_' (SM-S916B -> SM_S916B); compare in that form."""
    return re.sub(r"[^A-Z0-9]", "_", model.upper())


def find_usb_serial_for_target(target: str, cfg: dict) -> str | None:
    info = resolve_target_info(target, cfg)
    wanted_serial = str(info.get("serial") or "").strip()
    model_prefix = _norm_model(str(info.get("adb_model_prefix") or ""))
    devices = list_usb_adb_devices()
    if not devices:
        return None
    if wanted_serial:
        for serial, _ in devices:
            if serial == wanted_serial:
                return serial
    if model_prefix:
        for serial, model in devices:
            if _norm_model(model).startswith(model_prefix):
                return serial
    return None


def adb_forward_free_port(serial: str) -> int | None:
    """`adb -s SERIAL forward tcp:0 tcp:50506`: adb picks a free PC port and prints it.

    A port per send (instead of a fixed tcp:50506) keeps two devices from sharing one tunnel
    when sending to both at once.
    """
    try:
        r = subprocess.run(
            [ADB_PATH, "-s", serial, "forward", "tcp:0", f"tcp:{PORT_PHONE}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        return int(r.stdout.strip()) if r.returncode == 0 else None
    except Exception:
        return None


def notify_failure(msg: str):
    """Log it and pop a message box when the live HUD isn't showing the error."""
    log(msg)
    if HUD.is_live:
        return

    def _box():
        try:
            # MB_ICONWARNING | MB_SETFOREGROUND | MB_TOPMOST
            ctypes.windll.user32.MessageBoxW(None, msg, "QuickPush", 0x30 | 0x10000 | 0x40000)
        except Exception:
            pass

    threading.Thread(target=_box, daemon=False).start()


_ADB_PCT_RE = re.compile(r"\[\s*(\d{1,3})%\]")


def _adb_push_with_progress(
    local_path: Path,
    remote_path: str,
    serial: str,
    tp: quickpush_hud.TargetProgress,
    base_pct: float,
    span_pct: float,
) -> tuple[int, bool]:
    """Run `adb push`, parsing `[ 42%]` output into `tp` and honouring Cancel."""
    proc = subprocess.Popen(
        [ADB_PATH, "-s", serial, "push", str(local_path), remote_path],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=CREATE_NO_WINDOW,
    )
    tp.register_process(proc)
    try:
        buf = bytearray()
        if proc.stdout is not None:
            while True:
                ch = proc.stdout.read(64)
                if not ch:
                    break
                buf.extend(ch)
                text = buf.decode("utf-8", errors="replace")
                matches = _ADB_PCT_RE.findall(text)
                if matches:
                    pct = int(matches[-1])
                    overall = int(round(base_pct + (pct / 100.0) * span_pct))
                    tp.set_percent(overall, indeterminate=False)
                if len(buf) > 512:
                    del buf[:-128]
        rc = proc.wait()
        return rc, tp.is_cancelled()
    finally:
        tp.unregister_process(proc)


def _push_to_single_target(
    raw_paths: list[str],
    items: list[tuple[str, Path, int]],
    target: str,
    cfg: dict,
    install_code: str | None = None,
):
    """Send to one device: USB cable, else QuickPush over Tailscale, else Taildrop."""
    tp = _current_target_progress()
    info = resolve_target_info(target, cfg)
    label = str(info.get("label") or target)
    token = cfg.get("token", TOKEN)
    clean_install_code = (install_code or "").strip() or None
    ts_name = info["tailscale_name"]
    target_ip = target_tailscale_ip(target, cfg)
    target_folders = cfg.get("target_folders") or {}
    receive_folder = (
        str(target_folders.get(target_ip) or cfg.get("receive_folder") or "Download/QuickPush")
        .strip("/")
        or "Download/QuickPush"
    )

    if tp is not None and tp.is_cancelled():
        tp.mark_cancelled()
        return

    # 1. USB cable: stream into the QuickPush app through a private adb forward.
    usb_serial = find_usb_serial_for_target(target, cfg)
    if usb_serial:
        if tp is not None:
            tp.set_route("USB", indeterminate=True)
        local_port = adb_forward_free_port(usb_serial)
        adb(
            "shell", "content", "call",
            "--uri", "content://com.quickpush.app.slimmer",
            "--method", "wake",
            serial=usb_serial,
        )
        status = STREAM_NO_ANSWER
        if local_port:
            try:
                for _ in range(8):
                    if tp is not None and tp.is_cancelled():
                        status = STREAM_CANCELLED
                        break
                    stream_kw = {"port": local_port}
                    if clean_install_code:
                        stream_kw["install_code"] = clean_install_code
                    status = try_stream_to_phone("127.0.0.1", token, items, 1.0, **stream_kw)
                    if status != STREAM_NO_ANSWER:
                        break
                    time.sleep(0.15)
            finally:
                adb("forward", "--remove", f"tcp:{local_port}", serial=usb_serial)
        if status == STREAM_OK:
            if tp is not None:
                tp.finish("USB")
            log(f"Sent {len(items)} item(s) to {label} via USB")
            return
        if status == STREAM_CANCELLED:
            if tp is not None:
                tp.mark_cancelled()
            log(f"Cancelled sending to {label} via USB")
            return
        if status == STREAM_BROKEN:
            msg = f"Sending to {label} over USB broke off midway. Check the device and send again."
            if tp is not None:
                tp.fail(msg)
            notify_failure(msg)
            return

        # App didn't answer over USB: plain adb push into the receive folder.
        # adb push silently overwrites, so push each item to a name that doesn't exist yet.
        if tp is not None:
            tp.set_route("ADB Push", indeterminate=True)
        dest_phone_dir = f"/sdcard/{receive_folder}"
        adb("shell", f"mkdir -p {sh_quote(dest_phone_dir)}", serial=usb_serial)
        existing_paths = [Path(raw) for raw in raw_paths if Path(raw).exists()]
        failed = []
        n_paths = max(1, len(existing_paths))
        for idx, p in enumerate(existing_paths, start=1):
            if tp is not None and tp.is_cancelled():
                tp.mark_cancelled()
                log(f"Cancelled adb push to {label}")
                return
            if tp is not None:
                tp.start_file(idx, p.name)
            remote = unique_remote_path(usb_serial, dest_phone_dir, p.name, p.is_dir())
            if tp is not None and HUD.is_live:
                base_pct = ((idx - 1) / n_paths) * 100.0
                span_pct = (1.0 / n_paths) * 100.0
                rc, was_cancelled = _adb_push_with_progress(p, remote, usb_serial, tp, base_pct, span_pct)
                if was_cancelled:
                    tp.mark_cancelled()
                    log(f"Cancelled adb push to {label}")
                    return
                if rc != 0:
                    failed.append(p.name)
            else:
                if adb("push", str(p), remote, serial=usb_serial).returncode != 0:
                    failed.append(p.name)
        cfg_install_code = str(cfg.get("auto_install_code") or "").strip()
        if (
            not failed
            and clean_install_code
            and cfg_install_code
            and hmac.compare_digest(clean_install_code, cfg_install_code)
        ):
            for p in existing_paths:
                if p.is_file() and p.suffix.lower() == ".apk":
                    if adb("install", "-r", str(p), serial=usb_serial).returncode == 0:
                        log(f"Auto-installed {p.name} on {label} via adb install -r")
                    else:
                        log(f"adb install -r failed for {p.name} on {label}")
        if failed:
            msg = f"adb push to {label} failed for: {', '.join(failed)}"
            if tp is not None:
                tp.fail(msg)
            notify_failure(msg)
        else:
            if tp is not None:
                tp.finish("ADB Push")
            log(f"Sent {len(raw_paths)} path(s) to {label} via adb push (QuickPush app didn't answer over USB)")
        return

    # 2. No cable: QuickPush app over Tailscale.
    if tp is not None:
        tp.set_route("Tailscale", indeterminate=True)
    if target_ip:
        if clean_install_code:
            status = try_stream_to_phone(target_ip, token, items, 4.0, install_code=clean_install_code)
        else:
            status = try_stream_to_phone(target_ip, token, items, 4.0)
    else:
        status = STREAM_NO_ANSWER
    if status == STREAM_OK:
        if tp is not None:
            tp.finish("Tailscale")
        log(f"Sent {len(items)} item(s) to {label} ({target_ip}) via Tailscale")
        return
    if status == STREAM_CANCELLED:
        if tp is not None:
            tp.mark_cancelled()
        log(f"Cancelled sending to {label} via Tailscale")
        return
    if status == STREAM_BROKEN:
        msg = f"Sending to {label} over Tailscale broke off midway. Send again."
        if tp is not None:
            tp.fail(msg)
        notify_failure(msg)
        return

    # 3. Last resort: Taildrop (lands in the device's Tailscale inbox).
    if not ts_name:
        msg = (
            f"Couldn't send to {label}: no USB cable, QuickPush not reachable over Tailscale, "
            "and no Tailscale device name is configured in quickpush_config.json."
        )
        if tp is not None:
            tp.fail("No Tailscale target configured")
        notify_failure(msg)
        return
    if tp is not None:
        tp.set_route("Taildrop", indeterminate=True)
    exe = shutil.which("tailscale") or r"C:\Program Files\Tailscale\tailscale.exe"
    errors = []
    n_items = max(1, len(items))
    for idx, (_, fp, sz) in enumerate(items, start=1):
        if tp is not None and tp.is_cancelled():
            tp.mark_cancelled()
            log(f"Cancelled Taildrop to {label}")
            return
        if tp is not None:
            tp.start_file(idx, fp.name)
        try:
            if tp is not None and HUD.is_live:
                proc = subprocess.Popen(
                    [exe, "file", "cp", str(fp), f"{ts_name}:"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    creationflags=CREATE_NO_WINDOW,
                )
                tp.register_process(proc)
                try:
                    out_s, err_s = proc.communicate(timeout=600)
                finally:
                    tp.unregister_process(proc)
                if tp.is_cancelled():
                    tp.mark_cancelled()
                    log(f"Cancelled Taildrop to {label}")
                    return
                if proc.returncode != 0:
                    errors.append(f"{fp.name}: {(err_s or out_s).strip()[:200]}")
                else:
                    tp.add_bytes(sz)
                    if idx < n_items:
                        tp.set_percent(int(idx * 100 // n_items), indeterminate=True)
            else:
                r = subprocess.run(
                    [exe, "file", "cp", str(fp), f"{ts_name}:"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=600,
                    creationflags=CREATE_NO_WINDOW,
                )
                if r.returncode != 0:
                    errors.append(f"{fp.name}: {(r.stderr or r.stdout).strip()[:200]}")
        except Exception as exc:
            errors.append(f"{fp.name}: {exc}")
    if errors:
        msg = (
            f"Couldn't send to {label}: no USB cable, QuickPush not reachable over Tailscale, "
            "and Taildrop failed.\n\n" + "\n".join(errors[:5])
        )
        if tp is not None:
            tp.fail(errors[0] if len(errors) == 1 else f"Taildrop failed ({len(errors)} errors)")
        notify_failure(msg)
    else:
        if tp is not None:
            tp.finish("Taildrop")
        log(f"Sent {len(items)} item(s) to {label} ({ts_name}) via Taildrop")


def push_to_phone(raw_paths: list[str], target: str = "s23", install_code: str | None = None):
    items = collect_pc_items(raw_paths)
    if not items:
        return
    cfg = read_cfg()
    tgt = normalize_target(target)
    clean_code = (install_code or "").strip() or None
    total_bytes = sum(sz for _, _, sz in items)
    total_files = len(items)

    def _run_target(single_t: str, tp: quickpush_hud.TargetProgress):
        _tls.target_progress = tp
        try:
            if clean_code:
                _push_to_single_target(raw_paths, items, single_t, cfg, install_code=clean_code)
            else:
                _push_to_single_target(raw_paths, items, single_t, cfg)
        finally:
            _tls.target_progress = None

    if tgt == "both":
        s23_label = str(resolve_target_info("s23", cfg).get("label") or "S23")
        tab_label = str(resolve_target_info("tabs8", cfg).get("label") or "Tab S8")
        session = HUD.start_session(
            direction="send",
            title=f"SENDING · {s23_label.upper()} + {tab_label.upper()}",
            target_specs=[("s23", s23_label), ("tabs8", tab_label)],
            total_bytes=total_bytes,
            total_files=total_files,
            retry_fn=lambda: push_to_phone(list(raw_paths), target="both", install_code=clean_code),
        )
        threads = [
            threading.Thread(
                target=_run_target,
                args=(single_t, session.target(single_t)),
                daemon=True,
            )
            for single_t in ("s23", "tabs8")
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        return

    single_label = str(resolve_target_info(tgt, cfg).get("label") or tgt)
    session = HUD.start_session(
        direction="send",
        title=f"SENDING · {single_label.upper()}",
        target_specs=[(tgt, single_label)],
        total_bytes=total_bytes,
        total_files=total_files,
        retry_fn=lambda: push_to_phone(list(raw_paths), target=tgt, install_code=clean_code),
    )
    _run_target(tgt, session.target(tgt))


def register_context_menu():
    """Register 'QuickPush' in HKCU only when Nilesoft Shell integration isn't installed."""
    nilesoft_qp = Path(r"C:\Program Files\Nilesoft Shell\imports\quickpush.nss")
    if nilesoft_qp.exists():
        return
    py_exe = Path(sys.executable)
    if py_exe.name.lower() == "python.exe":
        pyw = py_exe.with_name("pythonw.exe")
        if pyw.exists():
            py_exe = pyw
    script_path = Path(__file__).resolve()
    cmd_str = f'"{py_exe}" "{script_path}" --send "%1"'
    for target in (r"Software\Classes\*\shell\QuickPush", r"Software\Classes\Directory\shell\QuickPush"):
        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, target) as k:
                winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "QuickPush")
                winreg.SetValueEx(k, "Icon", 0, winreg.REG_SZ, "shell32.dll,259")
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, target + r"\command") as ck:
                winreg.SetValueEx(ck, "", 0, winreg.REG_SZ, cmd_str)
        except Exception:
            pass


def send_via_running_daemon(paths: list[str], target: str = "s23", install_code: str | None = None) -> bool:
    body: dict = {"target": normalize_target(target), "paths": paths}
    clean_code = (install_code or "").strip()
    if clean_code:
        body["install_code"] = clean_code
    payload = json.dumps(body).encode("utf-8")
    marker = b"__QUICKPUSH_PC_SEND__"
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(2.0)
        s.connect(("127.0.0.1", PORT))
        tb = TOKEN.encode("utf-8")
        s.sendall(len(tb).to_bytes(2, "big") + tb)
        if recv_exact(s, 1) != b"K":
            s.close()
            return False
        s.sendall(len(payload).to_bytes(8, "big") + len(marker).to_bytes(2, "big") + marker + payload)
        s.close()
        return True
    except OSError:
        try:
            s.close()
        except Exception:
            pass
        return False


def tailscale_ip():
    exe = shutil.which("tailscale") or r"C:\Program Files\Tailscale\tailscale.exe"
    try:
        r = subprocess.run(
            [exe, "ip", "-4"], capture_output=True, text=True, timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        for line in r.stdout.split():
            if line.startswith("100."):
                return line
    except Exception:
        pass
    return None


def tailnet_loop():
    """Serve on the Tailscale address only (never 0.0.0.0); retry until Tailscale is up."""
    while True:
        ip = tailscale_ip()
        if ip:
            try:
                srv = TailnetServer((ip, PORT), Handler)
            except OSError:
                srv = None
            if srv:
                with srv:
                    srv.serve_forever()
        time.sleep(10)


def slimmer_supervisor():
    py = Path(sys.executable).with_name("pythonw.exe")
    if not py.exists():
        py = Path(sys.executable)
    here = str(Path(__file__).resolve().parent)
    while True:
        try:
            p = subprocess.Popen(
                [str(py), "-m", "slimmer", "service"],
                cwd=here,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
            )
            p.wait()
        except Exception as e:
            log(f"slimmer supervisor: {e}")
        time.sleep(30)


def parse_send_options(argv: list[str]) -> tuple[str, list[str], str | None]:
    target = "s23"
    install_code: str | None = None
    use_config_install_code = False
    raw_paths: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--target" and i + 1 < len(argv):
            target = normalize_target(argv[i + 1])
            i += 2
            continue
        if arg.startswith("--target="):
            target = normalize_target(arg.split("=", 1)[1])
            i += 1
            continue
        if arg == "--install-code" and i + 1 < len(argv):
            install_code = argv[i + 1].strip() or None
            i += 2
            continue
        if arg.startswith("--install-code="):
            install_code = arg.split("=", 1)[1].strip() or None
            i += 1
            continue
        if arg == "--install":
            use_config_install_code = True
            i += 1
            continue
        if arg:
            raw_paths.append(arg)
        i += 1
    if use_config_install_code and not install_code:
        install_code = load_auto_install_code()
    paths = [str(Path(p).resolve()) for p in raw_paths]
    return target, paths, install_code


def parse_send_args(argv: list[str]) -> tuple[str, list[str]]:
    target, paths, _ = parse_send_options(argv)
    return target, paths


def main():
    global HUD
    # Under pythonw.exe, sys.stdout/stderr are None; third-party libs (e.g. pywebview/bottle) may write to them.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    if len(sys.argv) >= 3 and sys.argv[1] == "--send":
        target, paths, install_code = parse_send_options(sys.argv[2:])
        if not paths:
            return
        if not send_via_running_daemon(paths, target=target, install_code=install_code):
            push_to_phone(paths, target=target, install_code=install_code)
        return

    register_context_menu()
    try:
        srv = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        return  # another instance already running
    threading.Thread(target=tunnel_loop, daemon=True).start()
    threading.Thread(target=tailnet_loop, daemon=True).start()
    threading.Thread(target=slimmer_supervisor, daemon=True).start()

    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()

    try:
        hud = quickpush_hud.WebViewHudController(log_fn=log)
        HUD = hud
        hud.run_forever()
    except Exception as exc:
        log(f"HUD unavailable, running headless: {exc}")
        HUD = quickpush_hud.NullHudController()
        srv_thread.join()
    finally:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
