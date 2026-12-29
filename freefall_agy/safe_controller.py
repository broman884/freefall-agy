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
from collections import deque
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

from .fusion import (
    compute_element_diff,
    find_element_by_id,
    find_element_by_label,
    format_elements_compact,
    fuse_elements,
    scale_uia_elements,
)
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
_INLINE_CELL_RE = re.compile(r'^\s*(click_cell|double_cell|move_cell)\s+([A-Za-z])(\d+)\s*$', re.IGNORECASE)
_INLINE_ID_RE = re.compile(r'^\s*(click_id|double_id|hover_id)\s+#?(\d+)\s*$', re.IGNORECASE)
_INLINE_PASTE_RE = re.compile(r'^\s*paste\s+(?:"((?:[^"\\]|\\.)*)"|\'((?:[^\'\\]|\\.)*)\')\s*$', re.IGNORECASE)
_PID_EXE_TTL_S = 3.0
GRID_COLS = 12
GRID_ROWS = 8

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
    """WindowsBackend subclass with lossless paced batched Unicode typing via SendInput."""

    batch_chars = 8
    batch_gap_s = 0.008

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


def _unescape_quoted(raw: str) -> str:
    """Unescape \\n, \\r, \\t, \\\", \\', and \\\\ safely without mangling UTF-8."""
    out: list[str] = []
    i = 0
    n = len(raw)
    escapes = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "'": "'", "\\": "\\"}
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n and raw[i + 1] in escapes:
            out.append(escapes[raw[i + 1]])
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def cell_to_coords(
    col_letter: str,
    row_num: int,
    width: int,
    height: int,
    cols: int = GRID_COLS,
    rows: int = GRID_ROWS,
) -> tuple[int, int]:
    """Map a labeled grid cell (e.g. 'D', 4) to screenshot pixel center (x, y)."""
    col_idx = ord(col_letter.upper()) - ord("A")
    row_idx = row_num - 1
    if not (0 <= col_idx < cols) or not (0 <= row_idx < rows):
        max_col = chr(ord("A") + cols - 1)
        raise ValueError(f"grid cell {col_letter.upper()}{row_num} out of bounds (A1..{max_col}{rows})")
    x = int(round((col_idx + 0.5) * (width / float(cols))))
    y = int(round((row_idx + 0.5) * (height / float(rows))))
    return x, y


def draw_labeled_grid(img: Any, cols: int = GRID_COLS, rows: int = GRID_ROWS) -> None:
    """Draw a lightweight A1..L8 coordinate grid overlay directly onto a PIL Image."""
    from PIL import ImageDraw

    draw = ImageDraw.Draw(img, "RGBA")
    w, h = img.size
    cw = w / float(cols)
    ch = h / float(rows)
    for c in range(1, cols):
        x = int(round(c * cw))
        draw.line([(x, 0), (x, h)], fill=(0, 220, 255, 110), width=1)
    for r in range(1, rows):
        y = int(round(r * ch))
        draw.line([(0, y), (w, y)], fill=(0, 220, 255, 110), width=1)
    for r in range(rows):
        for c in range(cols):
            label = f"{chr(ord('A') + c)}{r + 1}"
            x0 = int(round(c * cw)) + 2
            y0 = int(round(r * ch)) + 2
            draw.rectangle([x0, y0, x0 + 22, y0 + 13], fill=(0, 0, 0, 150))
            draw.text((x0 + 2, y0 + 1), label, fill=(0, 255, 220, 235))


def _set_clipboard_text_win32(text: str) -> None:
    """Set Unicode text onto the Windows clipboard directly via Win32 ctypes (<1 ms)."""
    if sys.platform != "win32":
        raise RuntimeError("Win32 clipboard is Windows-only")
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    encoded = (text + "\x00").encode("utf-16-le")
    hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
    if not hmem:
        raise OSError("GlobalAlloc failed")
    ptr = kernel32.GlobalLock(hmem)
    if not ptr:
        kernel32.GlobalFree(hmem)
        raise OSError("GlobalLock failed")
    ctypes.memmove(ptr, encoded, len(encoded))
    kernel32.GlobalUnlock(hmem)

    for _ in range(5):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.01)
    else:
        kernel32.GlobalFree(hmem)
        raise OSError("OpenClipboard failed")
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
            kernel32.GlobalFree(hmem)
            raise OSError("SetClipboardData failed")
    finally:
        user32.CloseClipboard()


def _thumb_diff(prev: bytes | None, cur: bytes) -> float:
    """Mean absolute byte difference between two equal-length grayscale thumbnails."""
    if prev is None or len(prev) != len(cur) or not cur:
        return 255.0
    total = 0
    for a, b in zip(prev, cur):
        d = a - b
        total += -d if d < 0 else d
    return total / float(len(cur))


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
        enable_cache: bool | None = None,
        cache_interval_s: float = 0.25,
        cache_max_age_s: float = 1.5,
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
        self._last_elements: list[dict[str, Any]] = []
        self._frame_seq = 0
        self._acting = False
        self._acting_until = 0.0
        self._mouse_anchor: tuple[int, int] | None = None
        self._sct_local = threading.local()
        self._sct_instances: list[Any] = []
        # Zero-wait RAM screen + fused UIA/OCR cache state
        self._cache_interval_s = cache_interval_s
        self._cache_max_age_s = cache_max_age_s
        self._cache_lock = threading.Lock()
        self._cached_frame: Frame | None = None
        self._cached_frame_meta: dict[str, Any] | None = None
        self._cached_frame_ts: float = 0.0
        self._cached_scan: dict[str, Any] | None = None
        self._cached_elements: list[dict[str, Any]] = []
        self._cached_ocr_lines: list[dict[str, Any]] = []
        self._cached_scan_ts: float = 0.0
        self._state_version: int = 0
        self._state_history: deque[tuple[int, int, list[dict[str, Any]]]] = deque(maxlen=12)
        self._last_thumb_bytes: bytes | None = None
        self._last_fg_hwnd: int = 0
        self._watcher_stop = threading.Event()
        self._watcher_thread: threading.Thread | None = None
        self._enable_cache = (install_hooks and sys.platform == "win32") if enable_cache is None else bool(enable_cache)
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
        if self._enable_cache and sys.platform == "win32":
            self.start_watcher()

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

    def invalidate_cache(self) -> None:
        """Mark cached screen frame and fused scan stale so next read refreshes.

        Preserves `_state_history` so `since_version` diffs continue to work across actions.
        """
        with self._cache_lock:
            self._cached_frame_ts = 0.0
            self._cached_scan_ts = 0.0
            self._last_thumb_bytes = None
        self._last_ocr_lines = []
        self._last_elements = []

    def _extract_fused_scan(
        self,
        img: Any,
        mon: dict[str, int],
        windows: list[WindowInfo],
        fg: WindowInfo | None,
        dst_w: int,
        dst_h: int,
        *,
        ocr_edge: int = OCR_LONG_EDGE,
        max_elements: int = 100,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None, str | None, dict[str, Any]]:
        """Run combined UIA interactive tree walk + OCR and fuse into 1-indexed elements."""
        from PIL import Image

        orig_w, orig_h = img.size
        if max(orig_w, orig_h) > ocr_edge:
            o_scale = ocr_edge / float(max(orig_w, orig_h))
            ocr_img = img.resize(
                (max(1, int(orig_w * o_scale)), max(1, int(orig_h * o_scale))),
                Image.Resampling.BILINEAR,
            )
        else:
            ocr_img = img
        ocr_w, ocr_h = ocr_img.size

        raw_uia: list[dict[str, Any]] = []
        raw_lines: list[dict[str, Any]] = []
        focus_info: dict[str, Any] | None = None
        ocr_error: str | None = None
        uia_ms = 0
        ocr_ms = 0
        uia_error: str | None = None

        if self._vision is None:
            ocr_error = "vision worker unavailable"
        else:
            # Never inspect UI Automation trees on sensitive password managers.
            fg_hwnd = 0 if (fg is None or fg.sensitive) else int(fg.hwnd)
            fd, tmp_path = tempfile.mkstemp(prefix="freefall_ocr_", suffix=".png")
            os.close(fd)
            try:
                ocr_img.save(tmp_path, format="PNG", compress_level=1)
                if hasattr(self._vision, "scan_fused"):
                    resp = self._vision.scan_fused(tmp_path, fg_hwnd)
                else:
                    resp = self._vision.ocr_image_file(tmp_path)
            finally:
                try:
                    os.unlink(tmp_path)
                except Exception:
                    pass
            raw_uia = list(resp.get("elements") or [])
            uia_ms = int(resp.get("uia_ms") or 0)
            ocr_ms = int(resp.get("ocr_ms") or 0)
            if resp.get("uia_error"):
                uia_error = str(resp.get("uia_error"))
            focus_info = resp.get("focus") if isinstance(resp.get("focus"), dict) else None
            if resp.get("ok"):
                raw_lines = list(resp.get("lines") or [])
            else:
                ocr_error = str(resp.get("error") or "OCR failed")

        sensitive_rects = [(w.left, w.top, w.right, w.bottom) for w in windows if w.sensitive]
        uia_scaled = scale_uia_elements(
            raw_uia,
            mon_left=int(mon["left"]),
            mon_top=int(mon["top"]),
            orig_w=orig_w,
            orig_h=orig_h,
            dst_w=dst_w,
            dst_h=dst_h,
            sensitive_rects=sensitive_rects,
        )
        ocr_scaled = scale_ocr_lines(raw_lines, ocr_w, ocr_h, dst_w, dst_h)
        fused = fuse_elements(uia_scaled, ocr_scaled, max_elements=max_elements)
        stats: dict[str, Any] = {
            "uia_count": len(uia_scaled),
            "ocr_count": len(ocr_scaled),
            "uia_ms": uia_ms,
            "ocr_ms": ocr_ms,
        }
        if uia_error:
            stats["uia_error"] = uia_error
        return fused, ocr_scaled, focus_info, ocr_error, stats

    def _record_fused_state(self, fg_hwnd: int, fused: list[dict[str, Any]]) -> int:
        with self._cache_lock:
            if not self._state_history:
                self._state_version += 1
                self._state_history.append((self._state_version, fg_hwnd, fused))
                return self._state_version
            prev_ver, prev_hwnd, prev_els = self._state_history[-1]
            diff = compute_element_diff(prev_els, fused)
            if fg_hwnd != prev_hwnd or diff["changed"]:
                self._state_version += 1
                self._state_history.append((self._state_version, fg_hwnd, fused))
                return self._state_version
            return prev_ver

    def _build_diff_payload(
        self,
        base_payload: dict[str, Any],
        curr_elements: list[dict[str, Any]],
        curr_version: int,
        since_version: int | None,
        *,
        max_elements: int,
    ) -> dict[str, Any]:
        if since_version is None or since_version <= 0:
            return {
                **base_payload,
                "state_version": curr_version,
                "diff_mode": False,
                "element_count": len(curr_elements),
                "elements": format_elements_compact(curr_elements[:max_elements]),
            }
        prev_elements: list[dict[str, Any]] | None = None
        with self._cache_lock:
            for ver, _hwnd, els in self._state_history:
                if ver == since_version:
                    prev_elements = els
                    break
        if prev_elements is None:
            return {
                **base_payload,
                "state_version": curr_version,
                "diff_mode": False,
                "element_count": len(curr_elements),
                "elements": format_elements_compact(curr_elements[:max_elements]),
            }
        if since_version == curr_version:
            return {
                **base_payload,
                "state_version": curr_version,
                "from_version": since_version,
                "diff_mode": True,
                "changed": False,
                "added": [],
                "removed": [],
                "moved": [],
                "unchanged_count": len(curr_elements),
                "element_count": len(curr_elements),
            }
        diff = compute_element_diff(prev_elements, curr_elements)
        delta = len(diff["added"]) + len(diff["removed"]) + len(diff["moved"])
        if delta <= max(8, int(0.7 * max(1, len(curr_elements)))):
            return {
                **base_payload,
                "state_version": curr_version,
                "from_version": since_version,
                "diff_mode": True,
                **diff,
                "element_count": len(curr_elements),
            }
        return {
            **base_payload,
            "state_version": curr_version,
            "diff_mode": False,
            "element_count": len(curr_elements),
            "elements": format_elements_compact(curr_elements[:max_elements]),
        }

    def start_watcher(self) -> None:
        if sys.platform != "win32":
            return
        if self._watcher_thread is not None and self._watcher_thread.is_alive():
            return
        self._watcher_stop.clear()
        self._watcher_thread = threading.Thread(
            target=self._watcher_loop,
            name="freefall-cache-watcher",
            daemon=True,
        )
        self._watcher_thread.start()

    def stop_watcher(self) -> None:
        self._watcher_stop.set()
        t = self._watcher_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        self._watcher_thread = None

    def _watcher_loop(self) -> None:
        from PIL import Image

        # Do an initial populate immediately, then wait cache_interval_s between ticks.
        while not self._watcher_stop.is_set():
            try:
                if not self._acting and not self.killswitch.stopped:
                    img, mon, windows, fg, masked = self._grab_sanitized_image(monitor_index=1)
                    thumb = img.convert("L").resize((64, 36), Image.Resampling.NEAREST).tobytes()
                    fg_hwnd = fg.hwnd if fg is not None else 0
                    with self._cache_lock:
                        prev_thumb = self._last_thumb_bytes
                        prev_hwnd = self._last_fg_hwnd
                        has_frame = self._cached_frame is not None
                        has_scan = self._cached_scan is not None
                    diff = _thumb_diff(prev_thumb, thumb)
                    now = time.monotonic()
                    if diff >= 1.5 or fg_hwnd != prev_hwnd or not has_frame or (self._vision is not None and not has_scan):
                        orig_w, orig_h = img.size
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
                        long_edge = max(orig_w, orig_h)
                        if long_edge > MAX_LONG_EDGE:
                            scale = MAX_LONG_EDGE / float(long_edge)
                            dst_w = max(1, int(orig_w * scale))
                            dst_h = max(1, int(orig_h * scale))
                            shot_img = img.resize((dst_w, dst_h), Image.Resampling.BILINEAR)
                        else:
                            dst_w, dst_h = orig_w, orig_h
                            shot_img = img

                        buf = io.BytesIO()
                        shot_img.save(buf, format="JPEG", quality=DEFAULT_JPEG_QUALITY, optimize=False)
                        jpeg = buf.getvalue()

                        self._frame_seq += 1
                        seq = self._frame_seq
                        frame = Frame(
                            jpeg=jpeg,
                            width=dst_w,
                            height=dst_h,
                            t=self.clock.now(),
                            seq=seq,
                            display=geom,
                            label=f"screen {idx} ({orig_w}x{orig_h} -> {dst_w}x{dst_h})",
                        )
                        base_meta = {
                            "seq": seq,
                            "width": dst_w,
                            "height": dst_h,
                            "coord_space": "screenshot_pixels",
                            "grid": None,
                            "display_width": orig_w,
                            "display_height": orig_h,
                            "scale_x": round(orig_w / dst_w, 4),
                            "scale_y": round(orig_h / dst_h, 4),
                            "masked_sensitive_windows": masked,
                            "active_window": fg.to_dict() if fg else None,
                        }
                        with self._cache_lock:
                            self._cached_frame = frame
                            self._cached_frame_meta = base_meta
                            self._cached_frame_ts = time.monotonic()
                            self._last_thumb_bytes = thumb
                            self._last_fg_hwnd = fg_hwnd
                        self._last_frame = frame

                        if self._vision is not None and not self._watcher_stop.is_set() and not self._acting:
                            fused, scaled, focus_info, ocr_error, stats = self._extract_fused_scan(
                                img,
                                mon,
                                windows,
                                fg,
                                dst_w,
                                dst_h,
                                ocr_edge=OCR_LONG_EDGE,
                                max_elements=100,
                            )
                            state_ver = self._record_fused_state(fg_hwnd, fused)
                            scan_payload = {
                                **base_meta,
                                "focused_element": focus_info,
                                "state_version": state_ver,
                                "ocr_total_lines": len(scaled),
                                "ocr_error": ocr_error,
                                **stats,
                            }
                            with self._cache_lock:
                                self._cached_scan = scan_payload
                                self._cached_elements = fused
                                self._cached_ocr_lines = scaled
                                self._cached_scan_ts = time.monotonic()
                            self._last_elements = fused
                            self._last_ocr_lines = scaled
                    else:
                        with self._cache_lock:
                            if self._cached_frame is not None:
                                self._cached_frame_ts = now
                            if self._cached_scan is not None:
                                self._cached_scan_ts = now
            except Exception:
                pass
            self._watcher_stop.wait(self._cache_interval_s)

    def close(self) -> None:
        self.stop_watcher()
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
            "state_version": self._state_version,
            "cached_elements_count": len(self._cached_elements),
            "cache_active": bool(self._watcher_thread is not None and self._watcher_thread.is_alive()),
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
        grid: bool = False,
        cols: int = GRID_COLS,
        rows: int = GRID_ROWS,
        fresh: bool = False,
    ) -> tuple[Frame, dict[str, Any]]:
        """Capture the primary (or specified) monitor with password managers blacked out."""
        if (
            not fresh
            and not grid
            and monitor_index == 1
            and max_edge == MAX_LONG_EDGE
            and quality == DEFAULT_JPEG_QUALITY
        ):
            now = time.monotonic()
            with self._cache_lock:
                c_frame = self._cached_frame
                c_meta = self._cached_frame_meta
                c_ts = self._cached_frame_ts
            if c_frame is not None and c_meta is not None and c_ts > 0.0 and (now - c_ts) <= self._cache_max_age_s:
                self._last_frame = c_frame
                return c_frame, {
                    **c_meta,
                    **self.status(),
                    "cached": True,
                    "cache_age_ms": round((now - c_ts) * 1000.0, 1),
                }

        from PIL import Image

        img, mon, _windows, fg, masked = self._grab_sanitized_image(monitor_index=monitor_index)
        orig_w, orig_h = img.size
        long_edge = max(orig_w, orig_h)
        if long_edge > max_edge:
            scale = max_edge / float(long_edge)
            img = img.resize((max(1, int(orig_w * scale)), max(1, int(orig_h * scale))), Image.Resampling.BILINEAR)

        if grid:
            draw_labeled_grid(img, cols=cols, rows=rows)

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
            "grid": f"A1..{chr(ord('A') + cols - 1)}{rows}" if grid else None,
            "display_width": orig_w,
            "display_height": orig_h,
            "scale_x": round(orig_w / img.width, 4),
            "scale_y": round(orig_h / img.height, 4),
            "masked_sensitive_windows": masked,
            "active_window": fg.to_dict() if fg else None,
            "cached": False,
        }
        return frame, meta

    def scan_screen(
        self,
        *,
        monitor_index: int = 1,
        coord_edge: int = MAX_LONG_EDGE,
        ocr_edge: int = OCR_LONG_EDGE,
        max_lines: int = 80,
        max_elements: int = 100,
        since_version: int | None = None,
        include_ocr_lines: bool = False,
        fresh: bool = False,
    ) -> dict[str, Any]:
        """Fast local fused scan via UIA interactive tree + Windows.Media.Ocr + FocusedElement.

        Returns compact 1-indexed `#id [role] label (x,y)` elements (or diffs since `since_version`)
        in screenshot-pixel coordinates with NO image offload.
        """
        if (
            not fresh
            and monitor_index == 1
            and coord_edge == MAX_LONG_EDGE
            and ocr_edge == OCR_LONG_EDGE
        ):
            now = time.monotonic()
            with self._cache_lock:
                c_scan = self._cached_scan
                c_elements = self._cached_elements
                c_lines = self._cached_ocr_lines
                c_ts = self._cached_scan_ts
                c_ver = self._state_version
                c_frame = self._cached_frame
            if c_scan is not None and c_ts > 0.0 and (now - c_ts) <= self._cache_max_age_s:
                if c_frame is not None:
                    self._last_frame = c_frame
                if c_lines:
                    self._last_ocr_lines = c_lines
                self._last_elements = c_elements
                base_out = {
                    **c_scan,
                    **self.status(),
                    "cached": True,
                    "cache_age_ms": round((now - c_ts) * 1000.0, 1),
                }
                if include_ocr_lines and "ocr_lines" not in base_out:
                    base_out["ocr_lines"] = [
                        {"text": ln["text"], "x": ln["x"], "y": ln["y"]}
                        for ln in c_lines[:max_lines]
                    ]
                elif "ocr_lines" in base_out:
                    base_out["ocr_lines"] = list(base_out.get("ocr_lines") or [])[:max_lines]
                return self._build_diff_payload(
                    base_out,
                    c_elements,
                    c_ver,
                    since_version,
                    max_elements=max_elements,
                )

        img, mon, windows, fg, masked = self._grab_sanitized_image(monitor_index=monitor_index)
        orig_w, orig_h = img.size

        # Target coordinate space matches `capture_frame()` (default 1024x576).
        if max(orig_w, orig_h) > coord_edge:
            c_scale = coord_edge / float(max(orig_w, orig_h))
            dst_w = max(1, int(orig_w * c_scale))
            dst_h = max(1, int(orig_h * c_scale))
        else:
            dst_w, dst_h = orig_w, orig_h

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

        fused, scaled, focus_info, ocr_error, stats = self._extract_fused_scan(
            img,
            mon,
            windows,
            fg,
            dst_w,
            dst_h,
            ocr_edge=ocr_edge,
            max_elements=max(max_elements, 100),
        )
        fg_hwnd = fg.hwnd if fg is not None else 0
        state_ver = self._record_fused_state(fg_hwnd, fused)
        self._last_elements = fused
        self._last_ocr_lines = scaled

        base_meta = {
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
            "state_version": state_ver,
            "ocr_total_lines": len(scaled),
            "ocr_error": ocr_error,
            **stats,
        }
        if monitor_index == 1 and coord_edge == MAX_LONG_EDGE and ocr_edge == OCR_LONG_EDGE:
            with self._cache_lock:
                self._cached_scan = dict(base_meta)
                self._cached_elements = fused
                self._cached_ocr_lines = scaled
                self._cached_scan_ts = time.monotonic()

        base_out = {
            **base_meta,
            **self.status(),
            "cached": False,
        }
        if include_ocr_lines:
            base_out["ocr_lines"] = [
                {"text": ln["text"], "x": ln["x"], "y": ln["y"]}
                for ln in scaled[:max_lines]
            ]
        return self._build_diff_payload(
            base_out,
            fused,
            state_ver,
            since_version,
            max_elements=max_elements,
        )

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
                # Stale OCR/frame from the previous window must never be reused after focus change.
                self.invalidate_cache()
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
        batch_elements = list(self._last_elements)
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
                    batch_elements = []
                    if self.mode == "safe-live":
                        windows = self._window_lister()
                        fg = self._foreground_getter(windows)
                    continue

                # Inline `wait_text "query" [timeout_ms]` verb: poll fused UIA+OCR until found.
                wait_text_match = _INLINE_WAIT_TEXT_RE.match(raw_line)
                if wait_text_match:
                    query = (wait_text_match.group(1) or wait_text_match.group(2) or "").strip()
                    timeout_ms = min(max(int(wait_text_match.group(3) or 1500), 100), 8000)
                    deadline = time.monotonic() + (timeout_ms / 1000.0)
                    hit_ln = None
                    while True:
                        await asyncio.to_thread(self.scan_screen)
                        active_frame = self._last_frame
                        batch_elements = list(self._last_elements)
                        hit_ln = find_element_by_label(batch_elements, query) or find_ocr_match(self._last_ocr_lines, query)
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

                # Inline `click_text "query"` / `double_text "query"` verb: fused UIA+OCR locate & click.
                click_text_match = _INLINE_CLICK_TEXT_RE.match(raw_line)
                id_match = _INLINE_ID_RE.match(raw_line) if not click_text_match else None
                if click_text_match:
                    verb_name = click_text_match.group(1).lower()
                    query = (click_text_match.group(2) or click_text_match.group(3) or "").strip()
                    hit_ln = find_element_by_label(batch_elements, query) or find_ocr_match(self._last_ocr_lines, query)
                    if hit_ln is None:
                        await asyncio.to_thread(self.scan_screen)
                        active_frame = self._last_frame
                        batch_elements = list(self._last_elements)
                        hit_ln = find_element_by_label(batch_elements, query) or find_ocr_match(self._last_ocr_lines, query)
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
                elif id_match:
                    if active_frame is None:
                        results.append({
                            "line": raw_line,
                            "ok": False,
                            "error": "no screen frame yet; call freefall_scan first",
                        })
                        break
                    id_verb = id_match.group(1).lower()
                    elem_id = int(id_match.group(2))
                    hit_el = find_element_by_id(batch_elements, elem_id)
                    if hit_el is None:
                        results.append({
                            "line": raw_line,
                            "ok": False,
                            "mode": self.mode,
                            "action": id_verb,
                            "error": f"element #{elem_id} not found in current scan (have {len(batch_elements)}); call freefall_scan first",
                        })
                        break
                    coord_verb = "double" if id_verb == "double_id" else "move" if id_verb == "hover_id" else "click"
                    raw_line_for_parse = f"{coord_verb} {hit_el['x']} {hit_el['y']}"
                else:
                    # Inline `click_cell D4` / `double_cell D4` / `move_cell D4` verb.
                    cell_match = _INLINE_CELL_RE.match(raw_line)
                    paste_match = _INLINE_PASTE_RE.match(raw_line) if not cell_match else None
                    if cell_match:
                        if active_frame is None:
                            results.append({
                                "line": raw_line,
                                "ok": False,
                                "error": "no screen frame yet; call freefall_observe or freefall_scan first",
                            })
                            break
                        c_verb = cell_match.group(1).lower().replace("_cell", "")
                        try:
                            cx, cy = cell_to_coords(
                                cell_match.group(2),
                                int(cell_match.group(3)),
                                active_frame.width,
                                active_frame.height,
                            )
                        except ValueError as exc:
                            results.append({"line": raw_line, "ok": False, "error": str(exc)})
                            continue
                        raw_line_for_parse = f"{c_verb} {cx} {cy}"
                    elif paste_match:
                        raw_inner = paste_match.group(1) if paste_match.group(1) is not None else paste_match.group(2)
                        paste_text = _unescape_quoted(raw_inner)
                        # Validate against SafetyGate using `type "..."` text rules first.
                        escaped = (
                            paste_text.replace("\\", "\\\\")
                            .replace('"', '\\"')
                            .replace("\n", "\\n")
                            .replace("\r", "\\r")
                            .replace("\t", "\\t")
                        )
                        raw_line_for_parse = f'type "{escaped}"'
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

                if _INLINE_PASTE_RE.match(raw_line):
                    paste_cmd = parse_line("press ctrl+v", width=w, height=h, index=idx)
                    assert isinstance(paste_cmd, Command)
                    _set_clipboard_text_win32(cmd.args["text"])
                    exec_res = await self.executor.execute(paste_cmd, active_frame)
                else:
                    exec_res = await self.executor.execute(cmd, active_frame)
                if exec_res.error is None and (cmd.verb in ("click", "double", "press", "scroll", "drag", "type") or _INLINE_PASTE_RE.match(raw_line)):
                    # UI likely changed; invalidate cached frame/OCR so post-action reads are fresh.
                    self.invalidate_cache()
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
