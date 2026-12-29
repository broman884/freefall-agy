"""Local 0 ms Instant Commands engine for Freefall-AGY.

Matches common desktop actions locally with zero LLM call and routes them
through `SafeController` (preserving SafetyGate, Esc-Esc kill switch,
auto-pause, and sensitive-window protection). Unmatched phrases return `None`
so complex tasks fall through to the AI planner (`ff:` in Antigravity).
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import time
from typing import Any, Callable

from freefall.instant import match as ff_instant_match
from freefall.instant import plan as ff_instant_plan

from .safe_controller import SafeController

# Curated allowlist of friendly Windows app names -> safe executable or URI scheme.
# Never invokes shell=True with user-supplied text.
APP_LAUNCH_TARGETS: dict[str, str] = {
    "notepad": "notepad.exe",
    "calc": "calc.exe",
    "calculator": "calc.exe",
    "chrome": "chrome.exe",
    "edge": "msedge.exe",
    "explorer": "explorer.exe",
    "files": "explorer.exe",
    "paint": "mspaint.exe",
    "mspaint": "mspaint.exe",
    "cmd": "cmd.exe",
    "powershell": "powershell.exe",
    "terminal": "wt.exe",
    "wt": "wt.exe",
    "settings": "ms-settings:",
    "task manager": "taskmgr.exe",
    "taskmgr": "taskmgr.exe",
    "snipping tool": "snippingtool.exe",
    "whatsapp": "whatsapp:",
    "code": "code.cmd",
    "vscode": "code.cmd",
    "spotify": "spotify:",
    "discord": "discord:",
}

# Exact Windows shortcut phrases -> Freefall command line.
_SHORTCUT_MAP: dict[str, str] = {
    "close tab": "press ctrl+w",
    "new tab": "press ctrl+t",
    "reopen tab": "press ctrl+shift+t",
    "next tab": "press ctrl+tab",
    "prev tab": "press ctrl+shift+tab",
    "previous tab": "press ctrl+shift+tab",
    "minimize": "press win+down",
    "maximize": "press win+up",
    "copy": "press ctrl+c",
    "cut": "press ctrl+x",
    "select all": "press ctrl+a",
    "save": "press ctrl+s",
    "undo": "press ctrl+z",
    "redo": "press ctrl+y",
    "enter": "press return",
    "press enter": "press return",
    "escape": "press escape",
    "esc": "press escape",
    "refresh": "press ctrl+r",
    "reload": "press ctrl+r",
    "find": "press ctrl+f",
    "back": "press alt+left",
    "forward": "press alt+right",
}

_SPLIT_RE = re.compile(r"\s*(?:;|\bthen\b)\s*", re.IGNORECASE)
_OPEN_RE = re.compile(r"^(?:open|launch)\s+(.+)$", re.IGNORECASE)
_FOCUS_RE = re.compile(r"^(?:focus|switch\s+to)\s+(.+)$", re.IGNORECASE)
_TYPE_RE = re.compile(r"^type\s+(.+)$", re.IGNORECASE)
_PASTE_RE = re.compile(r"^paste\s+(.+)$", re.IGNORECASE)
_CLICK_ID_RE = re.compile(r"^(?:(double)\s+)?(?:click|tap)\s+(?:#|id\s+)(\d+)$", re.IGNORECASE)
_HOVER_ID_RE = re.compile(r"^(?:hover|move(?:\s+to)?)\s+(?:#|id\s+)(\d+)$", re.IGNORECASE)
_CELL_RE = re.compile(r"^(?:(double)\s+)?(?:click\s+)?cell\s+([A-Za-z]\d+)$", re.IGNORECASE)
_CLICK_LABEL_RE = re.compile(r"^(?:(double)\s+)?click\s+(.+)$", re.IGNORECASE)
_WAIT_RE = re.compile(r"^wait\s+(\d{1,5})(?:\s*ms)?$", re.IGNORECASE)
_IGNORED_CLICK_LABELS = frozenset({"here", "there", "it", "that"})
_MAX_STEPS = 6


def _strip_outer_quotes(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


def _quote_cmd(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _parse_single_step(
    raw_step: str,
    *,
    width: int,
    height: int,
    active_app: str | None,
) -> dict[str, Any] | None:
    step = raw_step.strip()
    if not step:
        return None
    low = step.lower()

    # 1. Exact Windows shortcuts
    if low in _SHORTCUT_MAP:
        return {"kind": "lines", "lines": [_SHORTCUT_MAP[low]]}

    # 2. Explicit wait
    m = _WAIT_RE.match(step)
    if m:
        ms = min(max(int(m.group(1)), 0), 8000)
        return {"kind": "lines", "lines": [f"wait {ms}"]}

    # 3. Open / launch curated app
    m = _OPEN_RE.match(step)
    if m:
        raw_name = _strip_outer_quotes(m.group(1)).strip()
        key = raw_name.lower()
        target = APP_LAUNCH_TARGETS.get(key)
        if target is not None:
            return {"kind": "launch", "app": raw_name, "target": target}
        # Reject tasky phrases ("open notepad and write a poem") so LLM handles them.
        return None

    # 4. Focus / switch to app
    m = _FOCUS_RE.match(step)
    if m:
        app_name = _strip_outer_quotes(m.group(1)).strip()
        if not app_name or re.search(r"\b(and|with|to|for)\b|[,;!?]", app_name, re.I):
            return None
        return {"kind": "lines", "lines": [f'focus "{_quote_cmd(app_name)}"']}

    # 5a. Type -> clipboard-safe paced Unicode typing (default)
    m = _TYPE_RE.match(step)
    if m:
        val = _strip_outer_quotes(m.group(1))
        if not val:
            return None
        return {"kind": "lines", "lines": [f'type "{_quote_cmd(val)}"']}

    # 5b. Paste -> explicit lossless clipboard paste
    m = _PASTE_RE.match(step)
    if m:
        val = _strip_outer_quotes(m.group(1))
        if not val:
            return None
        return {"kind": "lines", "lines": [f'paste "{_quote_cmd(val)}"']}

    # 6a. Fused element ID click / double-click / hover (checked before label click!)
    m = _CLICK_ID_RE.match(step)
    if m:
        verb = "double_id" if m.group(1) else "click_id"
        return {"kind": "lines", "lines": [f"{verb} {int(m.group(2))}"]}

    m = _HOVER_ID_RE.match(step)
    if m:
        return {"kind": "lines", "lines": [f"hover_id {int(m.group(1))}"]}

    # 6b. Grid cell click / double-click
    m = _CELL_RE.match(step)
    if m:
        verb = "double_cell" if m.group(1) else "click_cell"
        cell = m.group(2).upper()
        return {"kind": "lines", "lines": [f"{verb} {cell}"]}

    # 7. OCR label click / double-click (skip generic "click here"/"click it")
    m = _CLICK_LABEL_RE.match(step)
    if m:
        label = _strip_outer_quotes(m.group(2)).strip()
        if label and label.lower() not in _IGNORED_CLICK_LABELS:
            if re.search(r"\b(and|then|to|with)\b", label, re.I):
                return None
            verb = "double_text" if m.group(1) else "click_text"
            return {"kind": "lines", "lines": [f'{verb} "{_quote_cmd(label)}"']}

    # 8. Fallback to Freefall's built-in instant grammar (scroll, zoom, press <combo>, bare click)
    try:
        intent = ff_instant_match(step, platform="windows", app=active_app)
    except Exception:
        intent = None
    if intent is None:
        return None
    if intent.kind == "open":
        key = intent.text.strip().lower()
        target = APP_LAUNCH_TARGETS.get(key)
        if target is None:
            return None
        return {"kind": "launch", "app": intent.text.strip(), "target": target}
    lines = ff_instant_plan(intent, width, height)
    if not lines:
        return None
    return {"kind": "lines", "lines": lines}


def parse_instant(
    text: str,
    *,
    width: int = 1024,
    height: int = 576,
    active_app: str | None = None,
) -> list[dict[str, Any]] | None:
    """Parse a single or chained (`;` / `then`) instant command into steps.

    Returns `None` if empty, too long, or if ANY step fails to match locally.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    parts = [p for p in _SPLIT_RE.split(cleaned) if p.strip()]
    if not parts or len(parts) > _MAX_STEPS:
        return None
    steps: list[dict[str, Any]] = []
    for part in parts:
        parsed = _parse_single_step(part, width=width, height=height, active_app=active_app)
        if parsed is None:
            return None
        steps.append(parsed)
    return steps


def _default_launch_target(target: str) -> None:
    """Launch an allowlisted executable or URI scheme without shell=True."""
    if ":" in target and not (len(target) >= 2 and target[1] == ":"):
        # URI scheme like ms-settings:, whatsapp:, spotify:, discord:
        os.startfile(target)  # type: ignore[attr-defined]
        return
    subprocess.Popen(
        [target],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )


async def run_instant(
    controller: SafeController,
    text: str,
    *,
    confirm_risky: bool = False,
    launcher: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Parse and run a local instant command through `controller` with timing."""
    t0 = time.perf_counter()
    frame = controller._last_frame
    width = frame.width if frame is not None else 1024
    height = frame.height if frame is not None else 576
    steps = parse_instant(text, width=width, height=height)
    if steps is None:
        return {
            "matched": False,
            "ok": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "error": "not an instant command; use AI planner / ff: in Antigravity",
        }

    launch_fn = launcher if launcher is not None else _default_launch_target
    step_results: list[dict[str, Any]] = []
    overall_ok = True

    for step in steps:
        if step["kind"] == "launch":
            app = str(step["app"])
            target = str(step["target"])
            fres = await asyncio.to_thread(controller.focus_window, app)
            if fres.get("ok"):
                step_results.append({
                    "action": "focus",
                    "app": app,
                    "ok": True,
                    "mode": controller.mode,
                    "window": fres.get("window"),
                })
                continue
            if fres.get("paused") or "stopped:" in str(fres.get("error", "")):
                overall_ok = False
                step_results.append({"action": "launch", "app": app, **fres})
                break
            if controller.mode == "dry-run":
                step_results.append({
                    "action": "launch",
                    "app": app,
                    "target": target,
                    "ok": True,
                    "mode": "dry-run",
                    "injected": False,
                })
                continue
            try:
                await asyncio.to_thread(launch_fn, target)
            except Exception as exc:
                overall_ok = False
                step_results.append({"action": "launch", "app": app, "ok": False, "error": str(exc)})
                break
            controller.invalidate_cache()
            await asyncio.sleep(0.25)
            step_results.append({
                "action": "launch",
                "app": app,
                "target": target,
                "ok": True,
                "mode": controller.mode,
                "injected": True,
            })
        else:
            lines = list(step["lines"])
            res = await controller.execute_lines(lines, confirm_risky=confirm_risky)
            step_results.extend(res)
            if any(not r.get("ok") for r in res):
                overall_ok = False
                break

    return {
        "matched": True,
        "ok": overall_ok,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "steps": step_results,
    }
