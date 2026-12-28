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
    ):
        """Capture the current Windows screen (password managers blacked out) plus mode,
        paused/killed state, and active window metadata. Coordinates for freefall_act
        are pixels in this returned JPEG image."""
        frame, meta = await asyncio.to_thread(
            _ctrl().capture_frame,
            monitor_index=monitor,
            max_edge=max_edge,
            quality=quality,
        )
        return [
            TextContent(type="text", text=json.dumps(meta)),
            ImageContent(type="image", data=frame.b64(), mimeType="image/jpeg"),
        ]

    @mcp.tool()
    async def freefall_scan(
        monitor: int = 1,
        max_lines: int = 80,
    ) -> dict[str, Any]:
        """Fastest way to read the screen: local Windows OCR text + screenshot-pixel (x, y)
        coordinates + live UIA focused element, with NO image offload (avoids an extra
        read_file turn). Use freefall_observe when you need to inspect actual pixels/images."""
        return await asyncio.to_thread(_ctrl().scan_screen, monitor_index=monitor, max_lines=max_lines)

    @mcp.tool()
    async def freefall_act(
        lines: list[str],
        confirm_risky: bool = False,
        observe_after: bool = False,
        text_after: bool = False,
        observe_wait_ms: int = 100,
    ):
        """Run up to 12 Freefall command lines in order through Freefall's SafetyGate.
        Supports inline semantic verbs: 'focus "WhatsApp"', 'wait_text "Type a message" 1500',
        'click_text "Gamers"', 'double_text "File"' plus standard 'click X Y', 'double X Y',
        'type "hello"', 'press ctrl+t', 'scroll X Y DX DY', 'drag X1 Y1 X2 Y2', 'wait MS'.
        FASTEST LOOP: pass text_after=true to get compact OCR + coords + focus state in the
        same call with NO image offload (skips read_file!). Pass observe_after=true only when
        you need to visually inspect pixels/images. Safe live mode pauses on intentional user
        input while acting and stops immediately when Esc is pressed twice within 1 second."""
        results = await _ctrl().execute_lines(lines, confirm_risky=confirm_risky)
        if not observe_after and not text_after:
            return results
        wait_ms = min(max(int(observe_wait_ms), 0), 3000)
        if wait_ms > 0:
            await asyncio.sleep(wait_ms / 1000.0)
        if text_after and not observe_after:
            scan = await asyncio.to_thread(_ctrl().scan_screen)
            return {"results": results, "scan": scan}
        frame, meta = await asyncio.to_thread(_ctrl().capture_frame)
        payload: dict[str, Any] = {"results": results, "observe": meta}
        if text_after:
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
        frame, meta = await asyncio.to_thread(_ctrl().capture_frame)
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
