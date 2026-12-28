"""Safe Live Windows controller built directly on Freefall's primitives.

Features:
- Two modes:
  - `safe-live`: Executes validated Freefall commands via `WindowsBackend`
    (`SendInput` tagged with `OUR_TAG`), protected by:
      1. `Esc` twice within 1 second = instant kill switch + releases all held keys/buttons.
      2. Auto-pause whenever real physical user mouse/keyboard input is detected
         (Freefall's own tagged events are ignored).
      3. Password manager / Credential Manager blackout in screenshots and
         live-action refusal inside sensitive windows.
      4. Freefall's `SafetyGate` (`LocalDecider` floor) blocking risky/dangerous
         commands unless explicitly approved via `confirm_risky=True`.
  - `dry-run`: Captures screen and validates/plans every command through
    `SafetyGate` + `Executor(live=False)` without posting any OS input.
- Window listing & focus helpers (sensitive windows filtered out from focus).
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
import ctypes
import io
import math
import os
import re
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal, Sequence

from freefall.act.executor import Executor
from freefall.act.interrupt import UserInputMonitor
from freefall.act.windows import (
    KEYEVENTF_KEYUP,
    KEYEVENTF_UNICODE,
    VK_NAMES,
    WindowsBackend,
    _key_input,
)
from freefall.clock import SessionClock
from freefall.commands import Command, Rejected, parse_line
from freefall.decide.local import LocalDecider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame

from .win_vision import (
    WinVisionWorker,
    find_ocr_match,
    scale_ocr_lines,
    uia_focus_to_freefall_element,
)

Mode = Literal["dry-run", "safe-live"]

MAX_BATCH_LINES = 12
MAX_LONG_EDGE = 1024
OCR_LONG_EDGE = 1280
DEFAULT_JPEG_QUALITY = 65
_INLINE_FOCUS_RE = re.compile(r'^\s*focus\s+(?:"([^"]+)"|\'([^\']+)\')\s*$', re.IGNORECASE)
_INLINE_CLICK_TEXT_RE = re.compile(r'^\s*(click_text|double_text)\s+(?:"([^"]+)"|\'([^\']+)\')\s*$', re.IGNORECASE)
_INLINE_WAIT_TEXT_RE = re.compile(
    r'^\s*wait_text\s+(?:"([^"]+)"|\'([^\']+)\')(?:\s+(\d+))?\s*$',
    re.IGNORECASE,
)
_PID_EXE_TTL_S = 3.0

# Known desktop password manager executables (lowercase stem or filename)
SENSITIVE_EXES = frozenset({
    "1password.exe",
    "bitwarden.exe",
    "keepass.exe",
    "keepassxc.exe",
    "dashlane.exe",
    "lastpass.exe",
    "protonpass.exe",
    "credentialuibroker.exe",
})
SENSITIVE_EXACT_TITLES = frozenset({
    "credential manager",
})


class FastWindowsBackend(WindowsBackend):
    """WindowsBackend subclass that batches Unicode typing via SendInput (near-instant)."""

    batch_chars = 64
    batch_gap_s = 0.0

    def post(self, e: Any) -> None:
        if e.kind != "unicode":
            super().post(e)
            return
        text = e.text or ""
        if not text:
            return
        buf: list[Any] = []
        char_count = 0

        def _flush() -> None:
            nonlocal buf, char_count
            if not buf:
                return
            self._dispatch(buf)
            buf = []
            char_count = 0
            time.sleep(self.batch_gap_s)

        for ch in text:
            vk = VK_NAMES["return"] if ch in ("\n", "\r") else VK_NAMES["tab"] if ch == "\t" else None
            if vk is not None:
                _flush()
                self._dispatch(self._vk_inputs(vk, up=False) + self._vk_inputs(vk, up=True))
                time.sleep(self.batch_gap_s)
                continue
            units = ch.encode("utf-16-le")
            for i in range(0, len(units), 2):
                code_unit = units[i] | (units[i + 1] << 8)
                buf.append(_key_input(scan=code_unit, flags=KEYEVENTF_UNICODE))
                buf.append(_key_input(scan=code_unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
            char_count += 1
            if char_count >= self.batch_chars:
                _flush()
        _flush()


class ResettableKillSwitch(KillSwitch):
    """KillSwitch subclass that supports explicit user resume."""

    def reset(self) -> None:
        self._last_esc = None
        self.reason = None
        self._stopped.clear()


@dataclass
class WindowInfo:
    hwnd: int
    pid: int
    exe: str
    title: str
    left: int
    top: int
    right: int
    bottom: int
    sensitive: bool = False
    minimized: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "pid": self.pid,
            "exe": self.exe,
            "title": self.title,
            "bounds": {
                "x": self.left,
                "y": self.top,
                "w": max(0, self.right - self.left),
                "h": max(0, self.bottom - self.top),
            },
            "bounds_space": "physical_screen_pixels",
            "sensitive": self.sensitive,
            "minimized": self.minimized,
        }


def is_sensitive_window(exe: str, title: str) -> bool:
    exe_name = Path(exe).name.lower() if exe else ""
    if exe_name in SENSITIVE_EXES:
        return True
    if title.strip().lower() in SENSITIVE_EXACT_TITLES:
        return True
    return False


_WIN32_APIS: tuple[Any, Any, Any, Any] | None = None


def _win32_apis() -> tuple[Any, Any, Any, Any]:
    """Return cached (kernel32, user32, dwmapi, WNDENUMPROC) with 64-bit-safe signatures."""
    global _WIN32_APIS
    if _WIN32_APIS is not None:
        return _WIN32_APIS

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL

    dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    dwmapi.DwmGetWindowAttribute.argtypes = [
        wintypes.HWND,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

    _WIN32_APIS = (kernel32, user32, dwmapi, WNDENUMPROC)
    return _WIN32_APIS


_PID_EXE_CACHE: dict[int, tuple[str, float]] = {}


def _query_process_exe(pid: int) -> str:
    if sys.platform != "win32" or pid <= 0:
        return ""
    now = time.monotonic()
    cached = _PID_EXE_CACHE.get(pid)
    if cached is not None and (now - cached[1]) < _PID_EXE_TTL_S:
        return cached[0]
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32, _user32, _dwmapi, _cb_type = _win32_apis()
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        value = buf.value if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)) else ""
        if len(_PID_EXE_CACHE) > 256:
            _PID_EXE_CACHE.clear()
        _PID_EXE_CACHE[pid] = (value, now)
        return value
    finally:
        kernel32.CloseHandle(handle)


def _get_cursor_pos() -> tuple[int, int] | None:
    if sys.platform != "win32":
        return None
    _kernel32, user32, _dwmapi, _cb_type = _win32_apis()
    pt = wintypes.POINT()
    if user32.GetCursorPos(ctypes.byref(pt)):
        return int(pt.x), int(pt.y)
    return None


def enumerate_windows(*, include_minimized: bool = False) -> list[WindowInfo]:
    """Enumerate visible top-level Windows windows (optionally including minimized ones)."""
    if sys.platform != "win32":
        return []
    _kernel32, user32, dwmapi, WNDENUMPROC = _win32_apis()
    DWMWA_CLOAKED = 14
    DWMWA_EXTENDED_FRAME_BOUNDS = 9

    windows: list[WindowInfo] = []

    def _callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        is_min = bool(user32.IsIconic(hwnd))
        if is_min and not include_minimized:
            return True
        if not is_min:
            cloaked = wintypes.DWORD(0)
            if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0:
                if cloaked.value:
                    return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True
        rect = wintypes.RECT()
        if not is_min:
            if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect)) != 0:
                user32.GetWindowRect(hwnd, ctypes.byref(rect))
            if rect.right <= rect.left or rect.bottom <= rect.top:
                return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        exe = _query_process_exe(int(pid.value))
        windows.append(
            WindowInfo(
                hwnd=int(hwnd),
                pid=int(pid.value),
                exe=Path(exe).name if exe else "",
                title=title,
                left=int(rect.left),
                top=int(rect.top),
                right=int(rect.right),
                bottom=int(rect.bottom),
                sensitive=is_sensitive_window(exe, title),
                minimized=is_min,
            )
        )
        return True

    cb = WNDENUMPROC(_callback)
    user32.EnumWindows(cb, 0)
    return windows


def foreground_window_info(windows: list[WindowInfo] | None = None) -> WindowInfo | None:
    if sys.platform != "win32":
        return None
    _kernel32, user32, _dwmapi, _cb_type = _win32_apis()
    hwnd = int(user32.GetForegroundWindow() or 0)
    if not hwnd:
        return None
    for w in (windows if windows is not None else enumerate_windows()):
        if w.hwnd == hwnd:
            return w
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    length = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    title = buf.value.strip()
    exe = _query_process_exe(int(pid.value))
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return WindowInfo(
        hwnd=hwnd,
        pid=int(pid.value),
        exe=Path(exe).name if exe else "",
        title=title,
        left=int(rect.left),
        top=int(rect.top),
        right=int(rect.right),
        bottom=int(rect.bottom),
        sensitive=is_sensitive_window(exe, title),
    )


def focus_window_hwnd(hwnd: int) -> bool:
    if sys.platform != "win32":
        return False
    _kernel32, user32, _dwmapi, _cb_type = _win32_apis()
    SW_RESTORE = 9
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    return bool(user32.SetForegroundWindow(hwnd))


def _blackout_sensitive_rects(img: Any, mon_left: int, mon_top: int, windows: list[WindowInfo]) -> int:
    """Paint black over visible sensitive windows inside a PIL Image. Returns count masked."""
    from PIL import ImageDraw

    masked = 0
    draw = ImageDraw.Draw(img)
    for w in windows:
        if not w.sensitive:
            continue
        x0 = max(0, w.left - mon_left)
        y0 = max(0, w.top - mon_top)
        x1 = min(img.width, w.right - mon_left)
        y1 = min(img.height, w.bottom - mon_top)
        if x1 > x0 and y1 > y0:
            draw.rectangle([x0, y0, x1, y1], fill=(0, 0, 0))
            masked += 1
    return masked


def point_in_sensitive_window(gx: float, gy: float, windows: list[WindowInfo]) -> WindowInfo | None:
    """Return the topmost sensitive window containing global point (gx, gy), if any."""
    # EnumWindows returns windows in Z-order (front to back).
    for w in windows:
        if w.left <= gx <= w.right and w.top <= gy <= w.bottom:
            return w if w.sensitive else None
    return None


class SafeController:
    """Coordinates screenshot capture, Freefall SafetyGate, Esc-Esc kill switch,
    and user-input auto-pause around Freefall's `Executor`."""

    def __init__(
        self,
        *,
        mode: Mode = "safe-live",
        install_hooks: bool = True,
        backend: Any | None = None,
        clock: SessionClock | None = None,
        window_lister: Callable[[], list[WindowInfo]] = enumerate_windows,
        foreground_getter: Callable[[list[WindowInfo] | None], WindowInfo | None] = foreground_window_info,
        cursor_getter: Callable[[], tuple[int, int] | None] = _get_cursor_pos,
        vision_worker: WinVisionWorker | None = None,
        pause_on_mouse_move: bool = True,
        mouse_move_threshold_px: int = 35,
        active_grace_s: float = 0.25,
        auto_resume_s: float | None = 2.0,
    ) -> None:
        self.mode: Mode = mode
        self.clock = clock or SessionClock()
        self.killswitch = ResettableKillSwitch(window_s=1.0)
        self.backend = backend if backend is not None else FastWindowsBackend()
        self.executor = Executor(self.backend, self.clock, self.killswitch, live=(mode == "safe-live"))
        self.gate = SafetyGate(
            LocalDecider(),
            live=(mode == "safe-live"),
            confirmations=True,
            platform="windows",
        )
        self._window_lister = window_lister
        self._foreground_getter = foreground_getter
        self._cursor_getter = cursor_getter
        self._vision = vision_worker if vision_worker is not None else (WinVisionWorker() if install_hooks and sys.platform == "win32" else None)
        self._pause_on_mouse_move = pause_on_mouse_move
        self._mouse_move_threshold_px = mouse_move_threshold_px
        self._active_grace_s = active_grace_s
        self._auto_resume_s = auto_resume_s
        self._lock = threading.Lock()
        self._paused = False
        self._pause_reason: str | None = None
        self._pause_at: float | None = None
        self._last_frame: Frame | None = None
        self._last_ocr_lines: list[dict[str, Any]] = []
        self._frame_seq = 0
        self._acting = False
        self._acting_until = 0.0
        self._mouse_anchor: tuple[int, int] | None = None
        self._sct_local = threading.local()
        self._sct_instances: list[Any] = []
        self._install_hooks = install_hooks
        self._hook_started = False
        self.monitor = UserInputMonitor(
            self.killswitch,
            on_user_input=self._on_user_input,
            on_kill=self._on_kill,
        )
        self.executor.user_event_count = lambda: self.monitor.user_events
        if install_hooks and sys.platform == "win32":
            self.start_hooks()
            if self._vision is not None:
                self._vision.warm_async()

    def start_hooks(self) -> None:
        if self._hook_started or sys.platform != "win32":
            return
        try:
            self.monitor.start()
            self._hook_started = True
        except Exception as exc:
            self.monitor.error = f"input hooks unavailable: {exc}"

    def stop_hooks(self) -> None:
        if not self._hook_started:
            return
        try:
            self.monitor.stop()
        except Exception:
            pass
        self._hook_started = False

    def close(self) -> None:
        try:
            self.executor.release_all()
        except Exception:
            pass
        self.stop_hooks()
        if self._vision is not None:
            try:
                self._vision.close()
            except Exception:
                pass
        with self._lock:
            instances = list(self._sct_instances)
            self._sct_instances.clear()
        for sct in instances:
            try:
                sct.close()
            except Exception:
                pass

    def _get_sct(self) -> Any:
        import mss

        sct = getattr(self._sct_local, "sct", None)
        if sct is None:
            sct = mss.MSS()
            self._sct_local.sct = sct
            with self._lock:
                self._sct_instances.append(sct)
        return sct

    def _reset_sct(self) -> None:
        sct = getattr(self._sct_local, "sct", None)
        if sct is not None:
            self._sct_local.sct = None
            try:
                sct.close()
            except Exception:
                pass
            with self._lock:
                if sct in self._sct_instances:
                    self._sct_instances.remove(sct)

    def _on_kill(self) -> None:
        with self._lock:
            self._paused = True
            self._pause_reason = self.killswitch.reason or "Esc pressed twice"
            self._pause_at = time.monotonic()
        try:
            self.executor.release_all()
        except Exception:
            pass

    def _on_user_input(self, kind: str, _keycode: int | None, at: float) -> None:
        if kind == "mouse_move" and not self._pause_on_mouse_move:
            return
        # Auto-pause only while acting (or inside the brief grace window right after
        # acting) so normal chatting/mouse moves between requests don't pause the agent.
        if self.mode != "safe-live":
            return
        with self._lock:
            if self._paused:
                return
            if not (self._acting or at <= self._acting_until):
                return
            if kind == "mouse_move" and self._mouse_move_threshold_px > 0 and self._mouse_anchor is not None:
                cur = self._cursor_getter()
                if cur is not None:
                    dx = cur[0] - self._mouse_anchor[0]
                    dy = cur[1] - self._mouse_anchor[1]
                    if math.hypot(dx, dy) < self._mouse_move_threshold_px:
                        return
            self._paused = True
            self._pause_reason = f"paused: user {kind} detected"
            self._pause_at = at

    def _maybe_auto_resume(self, now: float | None = None) -> None:
        if self._auto_resume_s is None or self.killswitch.stopped:
            return
        cur = time.monotonic() if now is None else now
        with self._lock:
            if (
                self._paused
                and not self.killswitch.stopped
                and self._pause_at is not None
                and (cur - self._pause_at) >= self._auto_resume_s
            ):
                self._paused = False
                self._pause_reason = None
                self._pause_at = None

    def set_mode(self, mode: Mode) -> dict[str, Any]:
        if mode not in ("dry-run", "safe-live"):
            raise ValueError(f"unsupported mode {mode!r}; expected 'dry-run' or 'safe-live'")
        with self._lock:
            self.mode = mode
            self.executor.live = (mode == "safe-live")
            self.gate.live = (mode == "safe-live")
            if mode == "dry-run":
                self._paused = False
                self._pause_reason = None
        return self.status()

    def pause(self, reason: str = "paused by user") -> dict[str, Any]:
        with self._lock:
            self._paused = True
            self._pause_reason = reason
            self._pause_at = time.monotonic()
        try:
            self.executor.release_all()
        except Exception:
            pass
        return self.status()

    def stop(self, reason: str = "stopped by request") -> dict[str, Any]:
        self.killswitch.trigger(reason)
        self._on_kill()
        return self.status()

    def resume(self) -> dict[str, Any]:
        self.killswitch.reset()
        with self._lock:
            self._paused = False
            self._pause_reason = None
            self._pause_at = None
        return self.status()

    def status(self) -> dict[str, Any]:
        self._maybe_auto_resume()
        idle = self.monitor.idle_for()
        with self._lock:
            paused = self._paused
            pause_reason = self._pause_reason
        return {
            "mode": self.mode,
            "live": self.mode == "safe-live",
            "paused": paused,
            "pause_reason": pause_reason,
            "killed": self.killswitch.stopped,
            "kill_reason": self.killswitch.reason,
            "hooks_active": self._hook_started,
            "hook_error": self.monitor.error,
            "user_idle_s": None if idle == float("inf") else round(idle, 2),
            "frame_seq": self._frame_seq,
        }

    def _grab_sanitized_image(self, monitor_index: int = 1) -> tuple[Any, dict[str, int], list[WindowInfo], WindowInfo | None, int]:
        """Grab monitor image using cached thread-local mss.MSS() and black out sensitive windows."""
        from PIL import Image

        windows = self._window_lister()
        fg = self._foreground_getter(windows)
        raw = None
        mon: dict[str, int] | None = None
        idx = monitor_index
        for attempt in range(2):
            try:
                sct = self._get_sct()
                idx = monitor_index if 0 <= monitor_index < len(sct.monitors) else 1
                mon = sct.monitors[idx]
                raw = sct.grab(mon)
                break
            except Exception:
                self._reset_sct()
                if attempt == 1:
                    raise
        assert raw is not None and mon is not None
        img = Image.frombytes("RGB", raw.size, raw.rgb)
        masked = _blackout_sensitive_rects(img, int(mon["left"]), int(mon["top"]), windows)
        return img, {"left": int(mon["left"]), "top": int(mon["top"]), "idx": idx}, windows, fg, masked

    def capture_frame(
        self,
        *,
        monitor_index: int = 1,
        max_edge: int = MAX_LONG_EDGE,
        quality: int = DEFAULT_JPEG_QUALITY,
    ) -> tuple[Frame, dict[str, Any]]:
        """Capture the primary (or specified) monitor with password managers blacked out."""
        from PIL import Image

        img, mon, _windows, fg, masked = self._grab_sanitized_image(monitor_index=monitor_index)
        orig_w, orig_h = img.size
        long_edge = max(orig_w, orig_h)
        if long_edge > max_edge:
            scale = max_edge / float(long_edge)
            img = img.resize((max(1, int(orig_w * scale)), max(1, int(orig_h * scale))), Image.Resampling.BILINEAR)

        q = min(max(int(quality), 20), 95)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=q, optimize=False)
        jpeg = buf.getvalue()

        self._frame_seq += 1
        idx = mon["idx"]
        geom = DisplayGeometry(
            display_id=idx,
            x=float(mon["left"]),
            y=float(mon["top"]),
            width_pt=float(orig_w),
            height_pt=float(orig_h),
            scale=1.0,
            is_main=(idx == 1),
        )
        frame = Frame(
            jpeg=jpeg,
            width=img.width,
            height=img.height,
            t=self.clock.now(),
            seq=self._frame_seq,
            display=geom,
            label=f"screen {idx} ({orig_w}x{orig_h} -> {img.width}x{img.height})",
        )
        self._last_frame = frame
        meta = {
            **self.status(),
            "seq": frame.seq,
            "width": frame.width,
            "height": frame.height,
            "coord_space": "screenshot_pixels",
            "display_width": orig_w,
            "display_height": orig_h,
            "scale_x": round(orig_w / img.width, 4),
            "scale_y": round(orig_h / img.height, 4),
            "masked_sensitive_windows": masked,
            "active_window": fg.to_dict() if fg else None,
        }
        return frame, meta

    def scan_screen(
        self,
        *,
        monitor_index: int = 1,
        coord_edge: int = MAX_LONG_EDGE,
        ocr_edge: int = OCR_LONG_EDGE,
        max_lines: int = 80,
    ) -> dict[str, Any]:
        """Fast local text+coord scan via Windows.Media.Ocr + UIA FocusedElement.

        Returns compact screenshot-pixel coordinates with NO image offload, saving an
        entire `read_file` LLM round-trip on every observation.
        """
        from PIL import Image

        img, mon, _windows, fg, masked = self._grab_sanitized_image(monitor_index=monitor_index)
        orig_w, orig_h = img.size

        # Target coordinate space matches `capture_frame()` (default 1024x576).
        if max(orig_w, orig_h) > coord_edge:
            c_scale = coord_edge / float(max(orig_w, orig_h))
            dst_w = max(1, int(orig_w * c_scale))
            dst_h = max(1, int(orig_h * c_scale))
        else:
            dst_w, dst_h = orig_w, orig_h

        # Fast 1280x720 lossless PNG gives ~4x faster & cleaner OCR than JPEG.
        if max(orig_w, orig_h) > ocr_edge:
            o_scale = ocr_edge / float(max(orig_w, orig_h))
            ocr_img = img.resize((max(1, int(orig_w * o_scale)), max(1, int(orig_h * o_scale))), Image.Resampling.BILINEAR)
        else:
            ocr_img = img

        ocr_w, ocr_h = ocr_img.size
        idx = mon["idx"]
        geom = DisplayGeometry(
            display_id=idx,
            x=float(mon["left"]),
            y=float(mon["top"]),
            width_pt=float(orig_w),
            height_pt=float(orig_h),
            scale=1.0,
            is_main=(idx == 1),
        )
        self._frame_seq += 1
        frame = Frame(
            jpeg=b"",
            width=dst_w,
            height=dst_h,
            t=self.clock.now(),
            seq=self._frame_seq,
            display=geom,
            label=f"scan {idx} ({orig_w}x{orig_h} -> {dst_w}x{dst_h})",
        )
        self._last_frame = frame

        raw_lines: list[dict[str, Any]] = []
        focus_info: dict[str, Any] | None = None
        ocr_error: str | None = None

        if self._vision is None:
            ocr_error = "vision worker unavailable"
        else:
            fd, tmp_path = tempfile.mkstemp(prefix="freefall_ocr_", suffix=".png")
            os.close(fd)
            try:
                ocr_img.save(tmp_path, format="PNG", compress_level=1)
                resp = self._vision.ocr_image_file(tmp_path)
            finally:
                try:
                    os.unlink(tmp_path)
                except Exception:
                    pass
            if resp.get("ok"):
                raw_lines = list(resp.get("lines") or [])
                focus_info = resp.get("focus") if isinstance(resp.get("focus"), dict) else None
            else:
                ocr_error = str(resp.get("error") or "OCR failed")

        scaled = scale_ocr_lines(raw_lines, ocr_w, ocr_h, dst_w, dst_h)
        self._last_ocr_lines = scaled
        compact = [
            {"text": ln["text"], "x": ln["x"], "y": ln["y"]}
            for ln in scaled[:max_lines]
        ]
        return {
            **self.status(),
            "seq": frame.seq,
            "width": dst_w,
            "height": dst_h,
            "coord_space": "screenshot_pixels",
            "display_width": orig_w,
            "display_height": orig_h,
            "scale_x": round(orig_w / dst_w, 4),
            "scale_y": round(orig_h / dst_h, 4),
            "masked_sensitive_windows": masked,
            "active_window": fg.to_dict() if fg else None,
            "focused_element": focus_info,
            "ocr_total_lines": len(scaled),
            "ocr_lines": compact,
            "ocr_error": ocr_error,
        }

    def _safe_focus_targets(self) -> tuple[dict[str, Any], ...]:
        """Query live UIA focused element and map it to Freefall SafetyGate's element dict."""
        if self._vision is None or self.mode != "safe-live":
            return ()
        focus = self._vision.focused_element()
        el = uia_focus_to_freefall_element(focus)
        return (el,) if el is not None else ()

    def list_windows(self) -> list[dict[str, Any]]:
        return [w.to_dict() for w in self._window_lister()]

    def focus_window(self, query: str) -> dict[str, Any]:
        self._maybe_auto_resume()
        q = query.strip().lower()
        if not q:
            raise ValueError("focus query must not be empty")
        if self.killswitch.stopped:
            return {"ok": False, "error": f"stopped: {self.killswitch.reason}. Call freefall_resume first."}
        with self._lock:
            paused = self._paused
            pause_reason = self._pause_reason
        if self.mode == "safe-live" and paused:
            return {
                "ok": False,
                "paused": True,
                "error": f"{pause_reason or 'paused'}. Call freefall_resume when you want the agent to continue.",
            }
        windows = self._window_lister()
        matches = [w for w in windows if q in w.title.lower() or q in w.exe.lower()]
        if not matches and self._window_lister is enumerate_windows:
            windows = enumerate_windows(include_minimized=True)
            matches = [w for w in windows if q in w.title.lower() or q in w.exe.lower()]
        for w in matches:
            if w.sensitive:
                return {"ok": False, "error": f"refused to focus sensitive window: {w.exe or w.title}"}
            if self.mode == "dry-run":
                return {"ok": True, "dry_run": True, "window": w.to_dict()}
            ok = focus_window_hwnd(w.hwnd)
            if ok:
                # Stale OCR from the previous window must never be reused by click_text.
                self._last_ocr_lines = []
            result: dict[str, Any] = {"ok": ok, "window": w.to_dict()}
            if not ok:
                result["error"] = (
                    "Windows foreground lock prevented focusing the window; "
                    "click or Alt-Tab to it manually."
                )
            return result
        return {"ok": False, "error": f"no visible or minimized window matching {query!r}"}

    async def execute_lines(
        self,
        lines: list[str],
        *,
        confirm_risky: bool = False,
        frame: Frame | None = None,
    ) -> list[dict[str, Any]]:
        self._maybe_auto_resume()
        if not isinstance(lines, list) or not lines:
            raise ValueError("lines must be a non-empty list of Freefall command strings")
        if len(lines) > MAX_BATCH_LINES:
            raise ValueError(f"too many lines ({len(lines)}); maximum is {MAX_BATCH_LINES} per call")

        if self.killswitch.stopped:
            return [{"ok": False, "error": f"stopped: {self.killswitch.reason}. Call freefall_resume first."}]

        with self._lock:
            paused = self._paused
            pause_reason = self._pause_reason
        if self.mode == "safe-live" and paused:
            return [{
                "ok": False,
                "paused": True,
                "error": f"{pause_reason or 'paused'}. Call freefall_resume when you want the agent to continue.",
            }]

        active_frame = frame or self._last_frame
        windows = self._window_lister()
        fg = self._foreground_getter(windows)

        self.gate.live = (self.mode == "safe-live")
        self.executor.live = (self.mode == "safe-live")

        results: list[dict[str, Any]] = []
        with self._lock:
            self._acting = True
            self._mouse_anchor = self._cursor_getter()
        try:
            for idx, raw_line in enumerate(lines):
                if self.killswitch.stopped:
                    results.append({"line": raw_line, "ok": False, "error": f"killed: {self.killswitch.reason}"})
                    break
                with self._lock:
                    if self.mode == "safe-live" and self._paused:
                        results.append({
                            "line": raw_line,
                            "ok": False,
                            "paused": True,
                            "error": self._pause_reason or "paused by user input",
                        })
                        break

                # Inline window-focus verb: `focus "WhatsApp"` (does not collide with `focus #N`).
                focus_match = _INLINE_FOCUS_RE.match(raw_line)
                if focus_match:
                    query = (focus_match.group(1) or focus_match.group(2) or "").strip()
                    fres = self.focus_window(query)
                    results.append({
                        "line": raw_line,
                        "ok": bool(fres.get("ok")),
                        "mode": self.mode,
                        "action": "focus",
                        "injected": bool(fres.get("ok")) and self.mode == "safe-live",
                        "window": fres.get("window"),
                        "error": fres.get("error"),
                    })
                    if not fres.get("ok"):
                        break
                    if self.mode == "safe-live":
                        windows = self._window_lister()
                        fg = self._foreground_getter(windows)
                    continue

                # Inline `wait_text "query" [timeout_ms]` verb: poll local OCR until text appears.
                wait_text_match = _INLINE_WAIT_TEXT_RE.match(raw_line)
                if wait_text_match:
                    query = (wait_text_match.group(1) or wait_text_match.group(2) or "").strip()
                    timeout_ms = min(max(int(wait_text_match.group(3) or 1500), 100), 8000)
                    deadline = time.monotonic() + (timeout_ms / 1000.0)
                    hit_ln = None
                    while True:
                        await asyncio.to_thread(self.scan_screen)
                        active_frame = self._last_frame
                        hit_ln = find_ocr_match(self._last_ocr_lines, query)
                        if hit_ln is not None or time.monotonic() >= deadline or self.killswitch.stopped:
                            break
                        await asyncio.sleep(0.08)
                    if hit_ln is None:
                        results.append({
                            "line": raw_line,
                            "ok": False,
                            "mode": self.mode,
                            "action": "wait_text",
                            "error": f"text {query!r} not found within {timeout_ms}ms",
                        })
                        break
                    results.append({
                        "line": raw_line,
                        "ok": True,
                        "mode": self.mode,
                        "action": "wait_text",
                        "match": hit_ln,
                    })
                    continue

                # Inline `click_text "query"` / `double_text "query"` verb: OCR locate & click.
                click_text_match = _INLINE_CLICK_TEXT_RE.match(raw_line)
                if click_text_match:
                    verb_name = click_text_match.group(1).lower()
                    query = (click_text_match.group(2) or click_text_match.group(3) or "").strip()
                    hit_ln = find_ocr_match(self._last_ocr_lines, query)
                    if hit_ln is None:
                        await asyncio.to_thread(self.scan_screen)
                        active_frame = self._last_frame
                        hit_ln = find_ocr_match(self._last_ocr_lines, query)
                    if hit_ln is None:
                        results.append({
                            "line": raw_line,
                            "ok": False,
                            "mode": self.mode,
                            "action": verb_name,
                            "error": f"text {query!r} not found on screen",
                        })
                        break
                    # Rewrite to standard coordinate click/double so SafetyGate & Executor run normally.
                    coord_verb = "double" if verb_name == "double_text" else "click"
                    raw_line_for_parse = f"{coord_verb} {hit_ln['x']} {hit_ln['y']}"
                else:
                    raw_line_for_parse = raw_line

                w = active_frame.width if active_frame else None
                h = active_frame.height if active_frame else None
                parsed = parse_line(raw_line_for_parse, width=w, height=h, index=idx)
                if parsed is None:
                    results.append({"line": raw_line, "ok": False, "error": "blank or prose line ignored"})
                    continue
                if isinstance(parsed, Rejected):
                    results.append({"line": raw_line, "ok": False, "error": f"parse error: {parsed.reason}"})
                    continue

                cmd = parsed
                is_pointer = cmd.verb in ("click", "double", "move", "drag", "scroll")
                if is_pointer and active_frame is None:
                    results.append({
                        "line": raw_line,
                        "ok": False,
                        "error": "no screen frame yet; call freefall_observe first",
                    })
                    break

                # Password-manager window guard for live actions
                if self.mode == "safe-live":
                    if cmd.verb in ("type", "press", "hold") and fg and fg.sensitive:
                        results.append({
                            "line": raw_line,
                            "ok": False,
                            "error": f"blocked: active window is sensitive ({fg.exe or fg.title})",
                        })
                        break
                    if is_pointer and active_frame is not None:
                        from freefall.act.mapping import Mapping

                        mp = Mapping.for_frame(active_frame)
                        if cmd.verb == "drag":
                            coords_to_check = [
                                (float(cmd.args.get("x1", 0)), float(cmd.args.get("y1", 0))),
                                (float(cmd.args.get("x2", 0)), float(cmd.args.get("y2", 0))),
                            ]
                        else:
                            coords_to_check = [
                                (float(cmd.args.get("x", 0)), float(cmd.args.get("y", 0))),
                            ]
                        hit = None
                        for cx, cy in coords_to_check:
                            gx, gy = mp.to_global(cx, cy)
                            hit = point_in_sensitive_window(gx, gy, windows)
                            if hit is not None:
                                break
                        if hit is not None:
                            results.append({
                                "line": raw_line,
                                "ok": False,
                                "error": f"blocked: target is inside sensitive window ({hit.exe or hit.title})",
                            })
                            break

                pending_confirm: list[str] = []

                async def _confirm_cb(_cmd: Command, v: Any) -> bool:
                    if confirm_risky:
                        return True
                    pending_confirm.append(v.reason)
                    return False

                self.gate.confirm = _confirm_cb
                targets: Sequence[dict[str, Any]] = ()
                if cmd.verb in ("type", "press") and self.mode == "safe-live":
                    targets = await asyncio.to_thread(self._safe_focus_targets)
                verdict = await self.gate.assess(cmd, active_frame, targets=targets)
                verdict = await self.gate.finalize(cmd, verdict)
                if pending_confirm:
                    results.append({
                        "line": raw_line,
                        "ok": False,
                        "safety": "confirm",
                        "reason": pending_confirm[0],
                        "hint": "Ask the user first, then re-call with confirm_risky=true only if approved.",
                    })
                    continue
                if verdict.action == "deny":
                    results.append({
                        "line": raw_line,
                        "ok": False,
                        "safety": "deny",
                        "reason": verdict.reason,
                    })
                    continue
                if verdict.action == "confirm" and self.mode == "safe-live" and not confirm_risky:
                    results.append({
                        "line": raw_line,
                        "ok": False,
                        "safety": "confirm",
                        "reason": verdict.reason,
                        "hint": "Ask the user first, then re-call with confirm_risky=true only if approved.",
                    })
                    continue

                if self.mode == "dry-run":
                    from freefall.act.events import plan_events
                    from freefall.act.mapping import Mapping

                    try:
                        mapping = Mapping.for_frame(active_frame) if active_frame is not None else None
                        planned = plan_events(cmd, mapping, deepcopy(self.executor.held))
                    except Exception as exc:
                        results.append({
                            "line": raw_line,
                            "ok": False,
                            "mode": "dry-run",
                            "injected": False,
                            "events": 0,
                            "safety": verdict.action,
                            "reason": verdict.reason,
                            "error": str(exc),
                        })
                        continue
                    results.append({
                        "line": raw_line,
                        "ok": True,
                        "mode": "dry-run",
                        "injected": False,
                        "events": len(planned),
                        "safety": verdict.action,
                        "reason": verdict.reason,
                        "error": None,
                    })
                    continue

                exec_res = await self.executor.execute(cmd, active_frame)
                if exec_res.error is None and cmd.verb in ("click", "double", "press", "scroll", "drag"):
                    # UI likely changed; force next click_text to re-scan instead of clicking stale text.
                    self._last_ocr_lines = []
                results.append({
                    "line": raw_line,
                    "ok": exec_res.error is None,
                    "mode": self.mode,
                    "injected": exec_res.injected,
                    "events": len(exec_res.events),
                    "safety": verdict.action,
                    "reason": verdict.reason,
                    "error": exec_res.error,
                })
                if exec_res.error:
                    break
        finally:
            with self._lock:
                self._acting = False
                self._acting_until = time.monotonic() + self._active_grace_s
        return results
