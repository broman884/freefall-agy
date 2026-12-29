"""Freefall-AGY MCP Server.

Connects directly to Antigravity over stdio so Antigravity itself (using your
Antigravity Gemini quota — zero extra API keys!) can observe your screen and
execute actions safely on Windows through Freefall's command grammar,
SafetyGate, Esc-Esc kill switch, and user-input auto-pause.
"""

from __future__ import annotations

import asyncio
import atexit
import json
import os
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.server import Settings
from mcp.types import ImageContent, TextContent

from .agy_provider import check_agy_status
from .instant_engine import run_instant
from .safe_controller import DEFAULT_JPEG_QUALITY, MAX_LONG_EDGE, Mode, SafeController

_controller: SafeController | None = None


def get_controller() -> SafeController:
    global _controller
    if _controller is None:
        default_mode = os.environ.get("FREEFALL_AGY_MODE", "safe-live").strip().lower()
        mode: Mode = "dry-run" if default_mode == "dry-run" else "safe-live"
        _controller = SafeController(mode=mode, install_hooks=True)
        atexit.register(_controller.close)
    return _controller


def build_server(controller: SafeController | None = None) -> FastMCP:
    Settings.model_rebuild()
    mcp = FastMCP("freefall-agy")

    def _ctrl() -> SafeController:
        return controller if controller is not None else get_controller()

    @mcp.tool()
    async def freefall_observe(
        monitor: int = 1,
        max_edge: int = MAX_LONG_EDGE,
        quality: int = DEFAULT_JPEG_QUALITY,
        grid: bool = False,
        fresh: bool = False,
    ):
        """Capture the current Windows screen (password managers blacked out) plus mode,
        paused/killed state, and active window metadata. Serves the warm RAM cache in <5 ms
        when unchanged (set fresh=true to force capture). Set grid=true to overlay a labeled
        A1..L8 coordinate grid for click_cell / double_cell / move_cell."""
        frame, meta = await asyncio.to_thread(
            _ctrl().capture_frame,
            monitor_index=monitor,
            max_edge=max_edge,
            quality=quality,
            grid=grid,
            fresh=fresh,
        )
        return [
            TextContent(type="text", text=json.dumps(meta)),
            ImageContent(type="image", data=frame.b64(), mimeType="image/jpeg"),
        ]

    @mcp.tool()
    async def freefall_scan(
        monitor: int = 1,
        max_lines: int = 80,
        max_elements: int = 100,
        since_version: int | None = None,
        fresh: bool = False,
    ) -> dict[str, Any]:
        """Fastest way to read the screen: fuses Windows UIA interactive controls (icons,
        buttons, inputs, tabs, links) with local Windows OCR text into 1-indexed elements
        like '#1 [icon] Send (991,517)' in screenshot-pixel coords with NO image offload.
        Pass since_version from a previous scan to receive only added/removed/moved diffs.
        Serves the warm RAM cache in <5 ms when unchanged (set fresh=true to force scan)."""
        return await asyncio.to_thread(
            _ctrl().scan_screen,
            monitor_index=monitor,
            max_lines=max_lines,
            max_elements=max_elements,
            since_version=since_version,
            fresh=fresh,
        )

    @mcp.tool()
    async def freefall_quick(
        command: str,
        confirm_risky: bool = False,
        text_after: bool = False,
    ) -> dict[str, Any]:
        """Execute common English commands (and chains separated by ';' or 'then') locally in
        milliseconds with zero planning overhead. Examples: 'open notepad; paste hello',
        'focus whatsapp', 'click Gamers', 'click cell D4', 'scroll down 5', 'next tab',
        'save', 'copy', 'undo'. Passes through SafetyGate and Esc-Esc kill switch."""
        res = await run_instant(_ctrl(), command, confirm_risky=confirm_risky)
        if text_after:
            await asyncio.sleep(0.08)
            res["scan"] = await asyncio.to_thread(_ctrl().scan_screen, fresh=True)
        return res

    @mcp.tool()
    async def freefall_act(
        lines: list[str],
        confirm_risky: bool = False,
        observe_after: bool = False,
        text_after: bool = False,
        diff_after: bool = False,
        grid_after: bool = False,
        observe_wait_ms: int = 100,
    ):
        """Run up to 12 Freefall command lines in order through Freefall's SafetyGate.
        Supports fused element ID verbs from freefall_scan: 'click_id 12', 'double_id 12',
        'hover_id 12' (with or without '#'), semantic verbs 'focus "WhatsApp"',
        'wait_text "Type a message" 1500', 'click_text "IconOrText"', 'double_text "Item"',
        'click_cell D4', clipboard-safe paced 'type "text"' (default), explicit 'paste "text"'
        for huge/multi-line strings, plus standard 'click X Y', 'double X Y', 'press ctrl+t',
        'scroll X Y DX DY', 'drag X1 Y1 X2 Y2', 'wait MS'.
        FASTEST LOOP: pass diff_after=true to receive only added/removed/moved element diffs
        since before the action (or text_after=true for a full fused scan, NO image offload)."""
        pre_version = _ctrl()._state_version
        results = await _ctrl().execute_lines(lines, confirm_risky=confirm_risky)
        if not observe_after and not text_after and not diff_after:
            return results
        wait_ms = min(max(int(observe_wait_ms), 0), 3000)
        if wait_ms > 0:
            await asyncio.sleep(wait_ms / 1000.0)
        if (text_after or diff_after) and not observe_after:
            if diff_after:
                scan = await asyncio.to_thread(_ctrl().scan_screen, since_version=pre_version, fresh=True)
            else:
                scan = await asyncio.to_thread(_ctrl().scan_screen)
            return {"results": results, "scan": scan}
        frame, meta = await asyncio.to_thread(_ctrl().capture_frame, grid=grid_after)
        payload: dict[str, Any] = {"results": results, "observe": meta}
        if diff_after:
            payload["scan"] = await asyncio.to_thread(_ctrl().scan_screen, since_version=pre_version, fresh=True)
        elif text_after:
            payload["scan"] = await asyncio.to_thread(_ctrl().scan_screen)
        return [
            TextContent(type="text", text=json.dumps(payload)),
            ImageContent(type="image", data=frame.b64(), mimeType="image/jpeg"),
        ]

    @mcp.tool()
    async def freefall_windows() -> list[dict[str, Any]]:
        """List visible top-level Windows windows (title, executable, sensitive flag, and bounds
        in physical screen pixels; note that freefall_act uses screenshot pixels from freefall_observe)."""
        return await asyncio.to_thread(_ctrl().list_windows)

    @mcp.tool()
    async def freefall_focus(
        query: str,
        observe_after: bool = False,
        text_after: bool = False,
        grid_after: bool = False,
        observe_wait_ms: int = 100,
    ):
        """Bring a visible or minimized non-sensitive window to the front by title or executable
        substring. Pass text_after=true for the fastest response (OCR + coords, no read_file turn),
        or observe_after=true to return a JPEG screenshot in the same call."""
        res = await asyncio.to_thread(_ctrl().focus_window, query)
        if not observe_after and not text_after:
            return res
        wait_ms = min(max(int(observe_wait_ms), 0), 3000)
        if wait_ms > 0:
            await asyncio.sleep(wait_ms / 1000.0)
        if text_after and not observe_after:
            scan = await asyncio.to_thread(_ctrl().scan_screen)
            return {"result": res, "scan": scan}
        frame, meta = await asyncio.to_thread(_ctrl().capture_frame, grid=grid_after)
        payload: dict[str, Any] = {"result": res, "observe": meta}
        if text_after:
            payload["scan"] = await asyncio.to_thread(_ctrl().scan_screen)
        return [
            TextContent(type="text", text=json.dumps(payload)),
            ImageContent(type="image", data=frame.b64(), mimeType="image/jpeg"),
        ]

    @mcp.tool()
    async def freefall_set_mode(mode: Mode) -> dict[str, Any]:
        """Switch between 'safe-live' (executes actions with kill switch + auto-pause) and
        'dry-run' (validates and plans without posting OS input)."""
        return _ctrl().set_mode(mode)

    @mcp.tool()
    async def freefall_resume() -> dict[str, Any]:
        """Clear an auto-pause or Esc-Esc kill switch stop so safe-live actions can continue."""
        return _ctrl().resume()

    @mcp.tool()
    async def freefall_stop() -> dict[str, Any]:
        """Immediately trigger the kill switch and release all held keys and mouse buttons."""
        return _ctrl().stop("stopped via MCP tool")

    @mcp.tool()
    async def freefall_status() -> dict[str, Any]:
        """Return safe-live mode, paused/killed flags, hook status, idle time, and agy CLI status."""
        agy_cli = await asyncio.to_thread(check_agy_status)
        return {
            **_ctrl().status(),
            "agy_cli": agy_cli,
        }

    return mcp


def main() -> None:
    build_server().run()


if __name__ == "__main__":
    main()
