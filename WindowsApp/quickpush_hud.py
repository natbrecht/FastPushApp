"""QuickPush Windows Live HUD (frameless bottom-right WebView2 overlay).

Owned by quickpush_daemon.pyw:
- Pre-warmed hidden WebView2 window so pop-up latency is <50ms.
- 0% CPU when hidden/idle (cancels requestAnimationFrame and runs no JS timers).
- Bottom-right positioning using the primary monitor's WorkingArea (respects taskbar & DPI).
- Never steals keyboard focus (WS_EX_NOACTIVATE + SWP_NOACTIVATE).
- Gracefully degrades to NullHudController in headless/test environments.
"""

from __future__ import annotations

import collections
import ctypes
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

HUD_HTML_PATH = Path(__file__).with_name("hud_ui.html")

HUD_WIDTH = 392
HUD_HEIGHT_BASE = 106
HUD_HEIGHT_DUAL = 150
HUD_HEIGHT_ERROR = 152
HUD_MARGIN = 4


# ---------------------------------------------------------------------------
# Telemetry formatters & RateTracker (mirrors Android TransferService.kt)
# ---------------------------------------------------------------------------
def format_bytes(num_bytes: int) -> str:
    b = max(0, int(num_bytes))
    if b < 1024:
        return f"{b} B"
    kb = b / 1024.0
    if kb < 1024.0:
        return f"{kb:.1f} KB"
    mb = kb / 1024.0
    if mb < 1024.0:
        return f"{mb:.1f} MB"
    gb = mb / 1024.0
    return f"{gb:.2f} GB"


def format_speed(bytes_per_sec: float) -> str:
    bps = float(bytes_per_sec or 0.0)
    if bps <= 0.0:
        return ""
    mb = bps / (1024.0 * 1024.0)
    if mb >= 10.0:
        return f"{mb:.0f} MB/s"
    if mb >= 1.0:
        return f"{mb:.1f} MB/s"
    kb = bps / 1024.0
    return f"{kb:.0f} KB/s"


def format_eta(eta_seconds: float | int | None) -> str:
    if eta_seconds is None or eta_seconds < 0:
        return ""
    sec = int(eta_seconds)
    if sec == 0:
        return "<1s left"
    if sec < 60:
        return f"{sec}s left"
    m = sec // 60
    s = sec % 60
    return f"{m}m {s}s left"


def format_elapsed(elapsed_ms: float | int) -> str:
    total_sec = max(0, int(elapsed_ms // 1000))
    m = total_sec // 60
    s = total_sec % 60
    return f"{m}:{s:02d}"


class RateTracker:
    """Port of Android TransferService.RateTracker:
    - displayed_speed: real-time speed over latest 500 ms window (with early fallback >= 120 ms)
    - displayed_eta: remaining time from rolling 5 s average speed
    """

    def __init__(self, start_ns: int | None = None):
        now = time.monotonic_ns() if start_ns is None else start_ns
        self.start_ns = now
        self._history: collections.deque[tuple[int, int]] = collections.deque([(now, 0)])
        self._last_sample_ns = now
        self._last_sample_bytes = 0
        self.displayed_speed: int = 0
        self.displayed_eta: int = -1

    def on_progress(self, now_ns: int, transferred_bytes: int, total_bytes: int) -> bool:
        dt = now_ns - self._last_sample_ns
        if dt < 500_000_000:
            # Give fast transfers an early estimate once >= 120 ms have elapsed.
            total_dt = now_ns - self.start_ns
            if self.displayed_speed == 0 and total_dt >= 120_000_000 and transferred_bytes > 0:
                self.displayed_speed = int((transferred_bytes * 1_000_000_000) // total_dt)
                if self.displayed_speed > 0 and total_bytes > 0:
                    self.displayed_eta = int(max(0, total_bytes - transferred_bytes) // self.displayed_speed)
                return True
            return False

        delta_bytes = max(0, transferred_bytes - self._last_sample_bytes)
        self.displayed_speed = int((delta_bytes * 1_000_000_000) // dt)
        self._last_sample_ns = now_ns
        self._last_sample_bytes = transferred_bytes

        self._history.append((now_ns, transferred_bytes))
        while len(self._history) > 2 and (now_ns - self._history[0][0]) > 5_000_000_000:
            self._history.popleft()

        anchor_ns, anchor_bytes = self._history[0]
        window_ns = max(1, now_ns - anchor_ns)
        avg5_speed = int((max(0, transferred_bytes - anchor_bytes) * 1_000_000_000) // window_ns)
        if avg5_speed > 0 and total_bytes > 0:
            self.displayed_eta = int(max(0, total_bytes - transferred_bytes) // avg5_speed)
        else:
            self.displayed_eta = -1
        return True

    def finalize_speed(self, now_ns: int, transferred_bytes: int) -> None:
        if self.displayed_speed == 0 and transferred_bytes > 0:
            total_dt = max(1_000_000, now_ns - self.start_ns)
            self.displayed_speed = int((transferred_bytes * 1_000_000_000) // total_dt)


# ---------------------------------------------------------------------------
# Thread-safe Transfer Session State
# ---------------------------------------------------------------------------
class TargetProgress:
    """Tracks one device stream (or the single Phone -> PC receive stream)."""

    def __init__(
        self,
        session: "TransferSession",
        key: str,
        label: str,
        total_bytes: int = 0,
        total_files: int = 0,
    ):
        self.session = session
        self.key = key
        self.label = label
        self.route: str = "Connecting"
        self.status: str = "active"  # active | finished | failed | cancelled
        self.transferred_bytes: int = 0
        self.total_bytes: int = max(0, int(total_bytes))
        self.current_file_index: int = 0
        self.total_files: int = max(0, int(total_files))
        self.current_file_name: str = ""
        self.indeterminate: bool = True
        self.error: str = ""
        self.rate = RateTracker()
        self._percent_override: int | None = None

    @property
    def cancel_event(self) -> threading.Event:
        return self.session.cancel_event

    def is_cancelled(self) -> bool:
        return self.session.cancel_event.is_set()

    def register_socket(self, sock) -> None:
        self.session.register_socket(sock)

    def unregister_socket(self, sock) -> None:
        self.session.unregister_socket(sock)

    def register_process(self, proc) -> None:
        self.session.register_process(proc)

    def unregister_process(self, proc) -> None:
        self.session.unregister_process(proc)

    def set_route(self, route: str, indeterminate: bool = False) -> None:
        with self.session._lock:
            self.route = route
            self.indeterminate = indeterminate
        self.session._emit(force=True)

    def set_totals(self, total_bytes: int, total_files: int) -> None:
        with self.session._lock:
            self.total_bytes = max(self.total_bytes, int(total_bytes))
            self.total_files = max(self.total_files, int(total_files))
            self.indeterminate = False
        self.session._emit()

    def start_file(self, index: int, name: str, file_size: int | None = None) -> None:
        with self.session._lock:
            self.current_file_index = index
            self.current_file_name = name
            if index > self.total_files:
                self.total_files = index
            if file_size is not None and self.transferred_bytes + file_size > self.total_bytes:
                self.total_bytes = self.transferred_bytes + file_size
        self.session._emit()

    def add_bytes(self, delta: int) -> None:
        if delta <= 0:
            return
        now_ns = time.monotonic_ns()
        with self.session._lock:
            self.transferred_bytes += delta
            if self.transferred_bytes > self.total_bytes:
                self.total_bytes = self.transferred_bytes
            self.indeterminate = False
            self._percent_override = None
            self.rate.on_progress(now_ns, self.transferred_bytes, self.total_bytes)
        self.session._emit()

    def set_percent(self, pct: int, indeterminate: bool = False) -> None:
        now_ns = time.monotonic_ns()
        with self.session._lock:
            self._percent_override = max(0, min(100, int(pct)))
            self.indeterminate = indeterminate
            if self.total_bytes > 0:
                est = int(self.total_bytes * self._percent_override // 100)
                if est > self.transferred_bytes:
                    self.transferred_bytes = est
                    self.rate.on_progress(now_ns, self.transferred_bytes, self.total_bytes)
        self.session._emit()

    def percent(self) -> int:
        if self.status == "finished":
            return 100
        if self._percent_override is not None:
            return self._percent_override
        if self.total_bytes <= 0:
            return 0
        return max(0, min(100, int((self.transferred_bytes * 100) // self.total_bytes)))

    def finish(self, route: str | None = None) -> None:
        now_ns = time.monotonic_ns()
        with self.session._lock:
            if route:
                self.route = route
            self.status = "finished"
            self.indeterminate = False
            if self.total_bytes > 0:
                self.transferred_bytes = self.total_bytes
            self.rate.finalize_speed(now_ns, self.transferred_bytes)
            self.rate.displayed_eta = 0
        self.session._reconcile_and_emit(force=True)

    def fail(self, error: str) -> None:
        with self.session._lock:
            self.status = "failed"
            self.indeterminate = False
            self.error = error
        self.session._reconcile_and_emit(force=True)

    def mark_cancelled(self) -> None:
        with self.session._lock:
            self.status = "cancelled"
            self.indeterminate = False
        self.session._reconcile_and_emit(force=True)


class TransferSession:
    """One HUD transfer session (PC -> S23/Tab S8/Both, or Phone -> PC)."""

    def __init__(
        self,
        hud: "HudControllerBase",
        session_id: int,
        direction: str,  # "send" | "receive"
        title: str,
        target_specs: list[tuple[str, str]],
        total_bytes: int = 0,
        total_files: int = 0,
        retry_fn: Callable[[], None] | None = None,
        open_folder_dir: Path | None = None,
    ):
        self.hud = hud
        self.session_id = session_id
        self.direction = direction
        self.title = title
        self.start_ns = time.monotonic_ns()
        self.end_ns: int | None = None
        self.status = "active"  # active | finished | failed | cancelled
        self.cancel_event = threading.Event()
        self.retry_fn = retry_fn
        self.open_folder_dir = open_folder_dir
        self.reveal_paths: list[Path] = []
        self._lock = threading.Lock()
        self._sockets: set = set()
        self._procs: set = set()
        self.targets: dict[str, TargetProgress] = {
            key: TargetProgress(self, key, label, total_bytes=total_bytes, total_files=total_files)
            for key, label in target_specs
        }
        self._target_order = [key for key, _ in target_specs]

    def target(self, key: str) -> TargetProgress:
        return self.targets[key]

    def add_reveal_path(self, path: Path) -> None:
        with self._lock:
            if path not in self.reveal_paths:
                self.reveal_paths.append(path)

    def register_socket(self, sock) -> None:
        with self._lock:
            self._sockets.add(sock)
            cancelled = self.cancel_event.is_set()
        if cancelled:
            try:
                sock.close()
            except Exception:
                pass

    def unregister_socket(self, sock) -> None:
        with self._lock:
            self._sockets.discard(sock)

    def register_process(self, proc) -> None:
        with self._lock:
            self._procs.add(proc)
            cancelled = self.cancel_event.is_set()
        if cancelled:
            try:
                proc.terminate()
            except Exception:
                pass

    def unregister_process(self, proc) -> None:
        with self._lock:
            self._procs.discard(proc)

    def cancel(self) -> None:
        self.cancel_event.set()
        with self._lock:
            socks = list(self._sockets)
            procs = list(self._procs)
            for tp in self.targets.values():
                if tp.status == "active":
                    tp.status = "cancelled"
                    tp.indeterminate = False
            self.status = "cancelled"
            self.end_ns = time.monotonic_ns()
        for s in socks:
            try:
                s.close()
            except Exception:
                pass
        for p in procs:
            try:
                p.terminate()
            except Exception:
                pass
        self._emit(force=True)

    def _reconcile_and_emit(self, force: bool = False) -> None:
        with self._lock:
            statuses = [self.targets[k].status for k in self._target_order]
            if all(s != "active" for s in statuses):
                if self.cancel_event.is_set() or all(s == "cancelled" for s in statuses):
                    self.status = "cancelled"
                elif any(s == "failed" for s in statuses):
                    self.status = "failed"
                else:
                    self.status = "finished"
                if self.end_ns is None:
                    self.end_ns = time.monotonic_ns()
        self._emit(force=force)

    def _emit(self, force: bool = False) -> None:
        self.hud._notify_session_update(self, force=force)

    def snapshot(self) -> dict:
        with self._lock:
            now_ns = self.end_ns if self.end_ns is not None else time.monotonic_ns()
            elapsed_ms = max(0, (now_ns - self.start_ns) // 1_000_000)
            tlist = [self.targets[k] for k in self._target_order]

            if len(tlist) == 1:
                t0 = tlist[0]
                pct = t0.percent()
                route = t0.route
                speed_bps = t0.rate.displayed_speed
                eta_s = t0.rate.displayed_eta if self.status == "active" else -1
                indeterminate = t0.indeterminate and self.status == "active"
                cur_idx = t0.current_file_index
                tot_files = t0.total_files
                cur_name = t0.current_file_name
                sent_b = t0.transferred_bytes
                tot_b = t0.total_bytes
            else:
                pct = int(sum(t.percent() for t in tlist) // max(1, len(tlist)))
                routes = []
                for t in tlist:
                    if t.route and t.route not in routes:
                        routes.append(t.route)
                route = " / ".join(routes[:2])
                active_targets = [t for t in tlist if t.status == "active"]
                speed_bps = sum(t.rate.displayed_speed for t in (active_targets or tlist))
                etas = [t.rate.displayed_eta for t in active_targets if t.rate.displayed_eta >= 0]
                eta_s = max(etas) if etas else -1
                indeterminate = all(t.indeterminate for t in tlist) and self.status == "active"
                # Pick first active (or first) target for file label
                rep = active_targets[0] if active_targets else tlist[0]
                cur_idx = rep.current_file_index
                tot_files = rep.total_files
                cur_name = rep.current_file_name
                sent_b = sum(t.transferred_bytes for t in tlist)
                tot_b = sum(t.total_bytes for t in tlist)

            # Build Android-style primary & secondary telemetry rows
            primary_parts: list[str] = []
            if self.direction == "receive":
                primary_parts.append("RECEIVING" if self.status == "active" else "RECEIVED")
            sp_txt = format_speed(speed_bps)
            if sp_txt:
                primary_parts.append(sp_txt)
            if self.status == "active":
                eta_txt = format_eta(eta_s)
                if eta_txt:
                    primary_parts.append(eta_txt)
            if elapsed_ms >= 1000 or self.status != "active":
                primary_parts.append(format_elapsed(elapsed_ms))

            secondary_parts: list[str] = []
            if tot_files > 0:
                counter = f"{max(1, cur_idx)}/{tot_files}" if cur_idx > 0 else f"{tot_files} files"
                if cur_name:
                    secondary_parts.append(f"{counter} · {cur_name}")
                else:
                    secondary_parts.append(counter)
            elif cur_name:
                secondary_parts.append(cur_name)
            if tot_b > 0:
                secondary_parts.append(f"{format_bytes(sent_b)} / {format_bytes(tot_b)}")

            errors = [f"{t.label}: {t.error}" if len(tlist) > 1 else t.error for t in tlist if t.error]
            error_text = " · ".join(errors)

            targets_payload = []
            if len(tlist) > 1:
                for t in tlist:
                    targets_payload.append({
                        "key": t.key,
                        "label": t.label,
                        "route": t.route,
                        "status": t.status,
                        "percent": t.percent(),
                        "speed_text": format_speed(t.rate.displayed_speed),
                    })

            # Compact Dynamic Pill labels
            if self.direction == "receive":
                pill_title = "From Phone"
            elif len(tlist) > 1:
                pill_title = " + ".join(t.label for t in tlist)
            else:
                pill_title = f"To {tlist[0].label}"

            if self.status == "finished":
                if tot_files > 1:
                    meta_left = f"{tot_files} files · {format_bytes(tot_b)}" if tot_b > 0 else f"{tot_files} files"
                elif cur_name:
                    meta_left = f"{cur_name} · {format_bytes(tot_b)}" if tot_b > 0 else cur_name
                else:
                    meta_left = format_bytes(tot_b) if tot_b > 0 else "Complete"
                meta_right = "Saved" if self.direction == "receive" else (sp_txt or "Sent")
            elif self.status == "cancelled":
                meta_left = cur_name or "Transfer cancelled"
                meta_right = format_elapsed(elapsed_ms)
            else:
                if tot_files > 1 and cur_idx > 0:
                    meta_left = f"{cur_idx}/{tot_files} · {cur_name}" if cur_name else f"{cur_idx}/{tot_files} files"
                elif cur_name:
                    meta_left = cur_name
                elif tot_b > 0:
                    meta_left = format_bytes(tot_b)
                else:
                    meta_left = "Connecting…"

                right_parts: list[str] = []
                if sp_txt:
                    right_parts.append(sp_txt)
                if self.status == "active" and eta_s >= 0:
                    eta_short = "<1s" if eta_s == 0 else (f"{eta_s}s" if eta_s < 60 else f"{eta_s // 60}m {eta_s % 60}s")
                    right_parts.append(eta_short)
                elif tot_b > 0 and sent_b > 0:
                    right_parts.append(f"{format_bytes(sent_b)} / {format_bytes(tot_b)}")
                elif elapsed_ms >= 1000:
                    right_parts.append(format_elapsed(elapsed_ms))
                meta_right = " · ".join(right_parts)

            return {
                "session_id": self.session_id,
                "direction": self.direction,
                "title": self.title,
                "pill_title": pill_title,
                "route": route,
                "status": self.status,
                "percent": pct,
                "indeterminate": indeterminate,
                "primary_text": "   ·   ".join(primary_parts),
                "secondary_text": "   ·   ".join(secondary_parts),
                "meta_left": meta_left,
                "meta_right": meta_right,
                "error": error_text,
                "targets": targets_payload,
                "can_cancel": self.status == "active",
                "can_open_folder": self.direction == "receive" and self.status == "finished" and self.open_folder_dir is not None,
                "can_retry": self.direction == "send" and self.status == "failed" and self.retry_fn is not None,
            }


# ---------------------------------------------------------------------------
# HUD Controllers (Null fallback + Real WebView2 Frameless Overlay)
# ---------------------------------------------------------------------------
class HudControllerBase:
    """Common interface; NullHudController is used when running headless/tests."""

    def __init__(self):
        self._session_counter = 0
        self._counter_lock = threading.Lock()

    @property
    def is_live(self) -> bool:
        return False

    def start_session(
        self,
        direction: str,
        title: str,
        target_specs: list[tuple[str, str]],
        total_bytes: int = 0,
        total_files: int = 0,
        retry_fn: Callable[[], None] | None = None,
        open_folder_dir: Path | None = None,
    ) -> TransferSession:
        with self._counter_lock:
            self._session_counter += 1
            sid = self._session_counter
        sess = TransferSession(
            self,
            session_id=sid,
            direction=direction,
            title=title,
            target_specs=target_specs,
            total_bytes=total_bytes,
            total_files=total_files,
            retry_fn=retry_fn,
            open_folder_dir=open_folder_dir,
        )
        self._on_session_started(sess)
        return sess

    def _on_session_started(self, session: TransferSession) -> None:
        pass

    def _notify_session_update(self, session: TransferSession, force: bool = False) -> None:
        pass


class NullHudController(HudControllerBase):
    """No-op HUD for unit tests or environments without WebView2."""
    pass


class _HudJsApi:
    """Exposed as window.pywebview.api inside hud_ui.html."""

    def __init__(self, controller: "WebViewHudController"):
        self._ctl = controller

    def cancel(self):
        self._ctl._handle_cancel()

    def retry(self):
        self._ctl._handle_retry()

    def open_folder(self):
        self._ctl._handle_open_folder()

    def dismiss(self):
        self._ctl._handle_dismiss()

    def set_hover(self, hovering: bool):
        self._ctl._handle_hover(bool(hovering))


class WebViewHudController(HudControllerBase):
    """Pre-warmed hidden WebView2 HUD that pops up bottom-right with 0% idle CPU."""

    def __init__(self, log_fn: Callable[[str], None] | None = None):
        super().__init__()
        self._log = log_fn or (lambda _m: None)
        self._window = None
        self._ready = threading.Event()
        self._shutting_down = False
        self._state_lock = threading.Lock()
        self._current_session: TransferSession | None = None
        self._visible = False
        self._hovered = False
        self._dismiss_timer: threading.Timer | None = None
        self._pending_dismiss_after_hover = False
        self._push_event = threading.Event()
        self._pending_snapshot: dict | None = None
        self._last_push_time = 0.0
        self._last_height = HUD_HEIGHT_BASE
        self._push_thread = threading.Thread(target=self._push_loop, daemon=True)

    @property
    def is_live(self) -> bool:
        return self._ready.is_set() and not self._shutting_down

    def run_forever(self) -> None:
        """Initialize the hidden frameless WebView2 window and run the UI loop on the main thread."""
        import webview

        html = HUD_HTML_PATH.read_text(encoding="utf-8")
        api = _HudJsApi(self)
        win = webview.create_window(
            "QuickPush",
            html=html,
            js_api=api,
            width=HUD_WIDTH,
            height=HUD_HEIGHT_BASE,
            x=-32000,
            y=-32000,
            hidden=True,
            frameless=True,
            easy_drag=True,
            shadow=False,
            transparent=True,
            focus=False,
            on_top=True,
            resizable=False,
            background_color="#000000",
            text_select=False,
            zoomable=False,
        )
        self._window = win
        win.events.loaded += self._on_loaded
        self._push_thread.start()
        try:
            webview.start(gui="edgechromium", debug=False)
        finally:
            self._shutting_down = True
            self._push_event.set()

    def _on_loaded(self) -> None:
        self._configure_native_form()
        self._ready.set()
        # Ensure zero CPU immediately on startup and hide any boot show from transparent init
        self._hide_window()
        # If a transfer already started during the brief boot window, show it now
        self._push_event.set()

    def _configure_native_form(self) -> None:
        win = self._window
        if win is None or getattr(win, "native", None) is None:
            return
        form = win.native

        def _setup():
            try:
                from System.Drawing import Color

                form.ShowInTaskbar = False
                form.TopMost = True
                # Pure zero-RGB background + DWM sheet-of-glass (-1 margins) gives true
                # 8-bit per-pixel alpha compositing for WebView2 (smooth 999px capsule + CSS shadow).
                form.BackColor = Color.FromArgb(0, 0, 0)
                if getattr(form, "webview", None) is not None:
                    form.webview.DefaultBackgroundColor = Color.Transparent

                # Intercept close so the hidden pre-warmed window survives
                def _on_closing(_sender, args):
                    if not self._shutting_down:
                        args.Cancel = True
                        self._handle_dismiss()

                form.FormClosing += _on_closing

                hwnd = form.Handle.ToInt64()
                user32 = ctypes.windll.user32
                dwmapi = ctypes.windll.dwmapi

                # WS_EX_TOOLWINDOW (hide from Alt+Tab) | WS_EX_NOACTIVATE (never steal focus)
                GWL_EXSTYLE = -20
                WS_EX_TOOLWINDOW = 0x00000080
                WS_EX_NOACTIVATE = 0x08000000
                ex = user32.GetWindowLongW(ctypes.c_void_p(hwnd), GWL_EXSTYLE)
                user32.SetWindowLongW(
                    ctypes.c_void_p(hwnd),
                    GWL_EXSTYLE,
                    ex | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
                )

                # Disable OS 8px corner clipping & OS border so CSS full-pill + soft shadow render unclipped
                DWMWA_WINDOW_CORNER_PREFERENCE = 33
                DWMWA_BORDER_COLOR = 34
                do_not_round = ctypes.c_int(1)  # DWMWCP_DONOTROUND
                dwmapi.DwmSetWindowAttribute(
                    ctypes.c_void_p(hwnd),
                    DWMWA_WINDOW_CORNER_PREFERENCE,
                    ctypes.byref(do_not_round),
                    ctypes.sizeof(do_not_round),
                )
                no_border = ctypes.c_uint(0xFFFFFFFE)
                dwmapi.DwmSetWindowAttribute(
                    ctypes.c_void_p(hwnd),
                    DWMWA_BORDER_COLOR,
                    ctypes.byref(no_border),
                    ctypes.sizeof(no_border),
                )

                class _MARGINS(ctypes.Structure):
                    _fields_ = [
                        ("cxLeftWidth", ctypes.c_int),
                        ("cxRightWidth", ctypes.c_int),
                        ("cyTopHeight", ctypes.c_int),
                        ("cyBottomHeight", ctypes.c_int),
                    ]

                margins = _MARGINS(-1, -1, -1, -1)
                dwmapi.DwmExtendFrameIntoClientArea(ctypes.c_void_p(hwnd), ctypes.byref(margins))

                self._position_bottom_right_on_ui(form, HUD_HEIGHT_BASE)
            except Exception as exc:
                self._log(f"hud form setup warning: {exc}")

        self._invoke_on_ui(form, _setup)

    def _invoke_on_ui(self, form, fn: Callable[[], None]) -> None:
        try:
            import System

            if form.InvokeRequired:
                form.Invoke(System.Action(fn))
            else:
                fn()
        except Exception as exc:
            self._log(f"hud ui invoke error: {exc}")

    def _position_bottom_right_on_ui(self, form, logical_height: int) -> tuple[int, int, int, int]:
        from System.Drawing import Point, Size
        import System.Windows.Forms as WinForms

        scale = float(getattr(form, "_scale", 1.0) or 1.0)
        phys_w = int(round(HUD_WIDTH * scale))
        phys_h = int(round(logical_height * scale))
        margin = int(round(HUD_MARGIN * scale))
        wa = WinForms.Screen.PrimaryScreen.WorkingArea
        x = int(wa.Right - phys_w - margin)
        y = int(wa.Bottom - phys_h - margin)
        form.Size = Size(phys_w, phys_h)
        form.Location = Point(x, y)
        return x, y, phys_w, phys_h

    def _desired_height(self, snap: dict) -> int:
        targets = snap.get("targets") or []
        if len(targets) > 1:
            return HUD_HEIGHT_DUAL + (28 if snap.get("error") else 0)
        if snap.get("error"):
            return HUD_HEIGHT_ERROR
        return HUD_HEIGHT_BASE

    def _show_window(self, logical_height: int) -> None:
        win = self._window
        if win is None or getattr(win, "native", None) is None:
            return
        form = win.native

        def _do_show():
            try:
                x, y, w, h = self._position_bottom_right_on_ui(form, logical_height)
                hwnd = form.Handle.ToInt64()
                # SWP_NOACTIVATE (0x0010) | SWP_SHOWWINDOW (0x0040)
                HWND_TOPMOST = ctypes.c_void_p(-1)
                ctypes.windll.user32.SetWindowPos(
                    ctypes.c_void_p(hwnd),
                    HWND_TOPMOST,
                    x,
                    y,
                    w,
                    h,
                    0x0010 | 0x0040,
                )
                form.Visible = True
                self._last_height = logical_height
            except Exception as exc:
                self._log(f"hud show error: {exc}")

        self._invoke_on_ui(form, _do_show)
        with self._state_lock:
            self._visible = True

    def _hide_window(self, animate: bool = False, expect_session_id: int | None = None) -> None:
        self._cancel_dismiss_timer()
        if animate:
            with self._state_lock:
                was_visible = self._visible
            if was_visible:
                self._eval_js("window.qpCollapse && window.qpCollapse();")
                time.sleep(0.24)
                if expect_session_id is not None:
                    with self._state_lock:
                        cur = self._current_session
                        if cur is not None and cur.session_id != expect_session_id:
                            return
        self._eval_js("window.qpSetIdle && window.qpSetIdle(true);")
        win = self._window
        if win is not None and getattr(win, "native", None) is not None:
            form = win.native

            def _do_hide():
                try:
                    form.Hide()
                except Exception:
                    pass

            self._invoke_on_ui(form, _do_hide)
        with self._state_lock:
            self._visible = False
            self._hovered = False
            self._pending_dismiss_after_hover = False

    def _eval_js(self, code: str) -> None:
        win = self._window
        if win is None or not self._ready.is_set() or self._shutting_down:
            return
        try:
            win.evaluate_js(code)
        except Exception:
            pass

    def _cancel_dismiss_timer(self) -> None:
        with self._state_lock:
            t = self._dismiss_timer
            self._dismiss_timer = None
            self._pending_dismiss_after_hover = False
        if t is not None:
            t.cancel()

    def _schedule_dismiss(self, session_id: int, delay_s: float) -> None:
        self._cancel_dismiss_timer()

        def _fire():
            with self._state_lock:
                cur = self._current_session
                if cur is None or cur.session_id != session_id:
                    return
                if self._hovered:
                    self._pending_dismiss_after_hover = True
                    return
            self._hide_window(animate=True, expect_session_id=session_id)

        tmr = threading.Timer(delay_s, _fire)
        tmr.daemon = True
        with self._state_lock:
            self._dismiss_timer = tmr
        tmr.start()

    def _on_session_started(self, session: TransferSession) -> None:
        self._cancel_dismiss_timer()
        with self._state_lock:
            self._current_session = session
            self._pending_snapshot = session.snapshot()
        self._push_event.set()

    def _notify_session_update(self, session: TransferSession, force: bool = False) -> None:
        snap = session.snapshot()
        with self._state_lock:
            if self._current_session is None or self._current_session.session_id != session.session_id:
                return
            self._pending_snapshot = snap
            if force:
                self._last_push_time = 0.0
        self._push_event.set()

        # Schedule auto-dismiss on terminal states (errors stay until user dismisses or retries)
        st = snap["status"]
        if st == "finished":
            delay = 4.0 if snap["direction"] == "receive" else 1.25
            self._schedule_dismiss(session.session_id, delay)
        elif st == "cancelled":
            self._schedule_dismiss(session.session_id, 0.75)

    def _push_loop(self) -> None:
        while not self._shutting_down:
            self._push_event.wait()
            self._push_event.clear()
            if self._shutting_down:
                return
            if not self._ready.is_set():
                continue

            # Coalesce rapid updates to ~20 Hz so the transfer thread never stalls
            now = time.monotonic()
            wait_s = 0.05 - (now - self._last_push_time)
            if wait_s > 0:
                time.sleep(wait_s)

            with self._state_lock:
                snap = self._pending_snapshot
                self._pending_snapshot = None
                was_visible = self._visible
            if snap is None:
                continue

            self._last_push_time = time.monotonic()
            desired_h = self._desired_height(snap)
            payload = json.dumps(snap, ensure_ascii=False)
            self._eval_js(f"window.qpUpdate && window.qpUpdate({payload});")
            if not was_visible or desired_h != self._last_height:
                self._show_window(desired_h)

    # --- JS API handlers ---
    def _handle_cancel(self) -> None:
        with self._state_lock:
            sess = self._current_session
        if sess is not None and sess.status == "active":
            sess.cancel()

    def _handle_retry(self) -> None:
        with self._state_lock:
            sess = self._current_session
        if sess is not None and sess.retry_fn is not None:
            fn = sess.retry_fn
            threading.Thread(target=fn, daemon=True).start()

    def _handle_open_folder(self) -> None:
        with self._state_lock:
            sess = self._current_session
        if sess is None or sess.open_folder_dir is None:
            return
        folder = Path(sess.open_folder_dir).resolve()
        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(str(folder))
        except Exception:
            try:
                subprocess.Popen(["explorer.exe", str(folder)])
            except Exception as exc:
                self._log(f"open folder error: {exc}")
        threading.Thread(
            target=self._hide_window,
            kwargs={"animate": True, "expect_session_id": sess.session_id},
            daemon=True,
        ).start()

    def _handle_dismiss(self) -> None:
        with self._state_lock:
            sess = self._current_session
            sid = sess.session_id if sess is not None else None
        threading.Thread(
            target=self._hide_window,
            kwargs={"animate": True, "expect_session_id": sid},
            daemon=True,
        ).start()

    def _handle_hover(self, hovering: bool) -> None:
        trigger_hide = False
        with self._state_lock:
            self._hovered = hovering
            if not hovering and self._pending_dismiss_after_hover:
                self._pending_dismiss_after_hover = False
                sess = self._current_session
                if sess is not None and sess.status in ("finished", "cancelled"):
                    trigger_hide = True
                    sid = sess.session_id
        if trigger_hide:
            self._schedule_dismiss(sid, 1.0)
