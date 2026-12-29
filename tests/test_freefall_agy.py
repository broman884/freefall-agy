"""Offline unit tests for Freefall-AGY (no real OS input, no network, no screen capture)."""

from __future__ import annotations

import asyncio
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from freefall.types import DisplayGeometry, Frame, Message

from freefall_agy import agy_provider
from freefall_agy.safe_controller import (
    SafeController,
    WindowInfo,
    is_sensitive_window,
    point_in_sensitive_window,
)


class FakeBackend:
    name = "fake"
    max_type_chars = 1000

    def __init__(self) -> None:
        self.events: list[object] = []

    def post(self, e: object) -> None:
        self.events.append(e)


class FakeProc:
    def __init__(self, stdout: str, stderr: str = "", returncode: int = 0) -> None:
        self._stdout = stdout
        self._stderr = stderr
        self.returncode = returncode

    def communicate(self, timeout: float | None = None):
        return self._stdout, self._stderr


def _dummy_frame() -> Frame:
    return Frame(
        jpeg=b"\xff\xd8\xff\xe0dummy",
        width=1280,
        height=720,
        t=0.0,
        seq=1,
        display=DisplayGeometry(1, 0.0, 0.0, 1920.0, 1080.0, 1.0, True),
    )


class TestAgyProvider(unittest.TestCase):
    def test_register_with_freefall(self) -> None:
        agy_provider.register_with_freefall()
        import freefall.providers as ff_providers

        self.assertEqual(ff_providers.VENDORS.get("agy"), "agy_cli")
        self.assertIsNone(ff_providers.spec_problem("agy:"))
        self.assertIsNone(ff_providers.spec_problem("agy:gemini-2.5-pro"))
        prov = ff_providers.get_provider("agy:test-model")
        self.assertIsInstance(prov, agy_provider.AgyProvider)
        self.assertEqual(prov.name, "agy:test-model")

    def test_register_with_freefall_patches_key_vendor_and_is_idempotent(self) -> None:
        import freefall.cli as ff_cli
        import freefall.providers as ff_providers
        from freefall.config import Config
        from freefall.server import Session

        agy_provider.register_with_freefall()
        first_spec_fn = ff_providers.spec_problem
        first_key_fn = ff_cli._key_vendor

        agy_provider.register_with_freefall()
        self.assertIs(ff_providers.spec_problem, first_spec_fn)
        self.assertIs(ff_cli._key_vendor, first_key_fn)

        self.assertIsNone(ff_cli._key_vendor("agy:"))
        self.assertIsNone(ff_cli._key_vendor("antigravity:pro"))
        self.assertIsNone(ff_cli._key_vendor("structured:agy:"))
        self.assertEqual(ff_cli._key_vendor("openai:gpt-5"), "openai")

        sess = Session(Config())
        sess.require_key("agy:")

    def test_trimmed_env_strips_api_keys(self) -> None:
        with patch.dict("os.environ", {"OPENAI_API_KEY": "sk-secret", "GEMINI_API_KEY": "gm-secret", "PATH": "C:\\Windows"}):
            env = agy_provider.trimmed_env()
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertNotIn("GEMINI_API_KEY", env)
            self.assertIn("PATH", env)

    def test_agy_provider_command_flags_and_long_prompt_file(self) -> None:
        prov = agy_provider.AgyProvider(model="demo", effort="low", agy_bin="C:\\fake\\agy.exe")
        cmd = prov._command("C:\\fake\\agy.exe", "say hi", "C:\\tmp\\dir")
        print_idx = cmd.index("--print")
        for flag in ("--sandbox", "--disable-slash-commands", "--output-format", "text", "--add-dir"):
            self.assertLess(cmd.index(flag), print_idx)
        self.assertNotIn("--mode", cmd)
        self.assertEqual(cmd[print_idx + 1], "say hi")

        captured: dict[str, object] = {}

        def _capture_runner(c, cwd=None, env=None):
            captured["cmd"] = c
            captured["cwd"] = cwd
            prompt_file = Path(cwd) / "prompt.txt"
            captured["prompt_exists"] = prompt_file.is_file()
            captured["prompt_text"] = prompt_file.read_text(encoding="utf-8") if prompt_file.is_file() else ""
            return FakeProc('done "ok"\n')

        long_msg = "x" * 9000
        async def _run_long():
            p = agy_provider.AgyProvider(agy_bin="C:\\fake\\agy.exe", runner=_capture_runner)
            with patch.object(agy_provider, "find_agy_bin", return_value="C:\\fake\\agy.exe"):
                _ = [c async for c in p.stream([Message("user", long_msg)])]

        asyncio.run(_run_long())
        self.assertTrue(captured["prompt_exists"])
        self.assertIn(long_msg, str(captured["prompt_text"]))
        c_list = captured["cmd"]
        assert isinstance(c_list, list)
        self.assertIn("--add-dir", c_list)
        p_idx = c_list.index("--print")
        self.assertIn("prompt.txt", c_list[p_idx + 1])
        self.assertLess(len(c_list[p_idx + 1]), 500)

        # Leading-dash prompt should also spill to prompt.txt
        dash_captured: dict[str, object] = {}

        def _dash_runner(c, cwd=None, env=None):
            dash_captured["cmd"] = c
            dash_captured["prompt_exists"] = (Path(cwd) / "prompt.txt").is_file()
            return FakeProc('done "ok"\n')

        async def _run_dash():
            p = agy_provider.AgyProvider(agy_bin="C:\\fake\\agy.exe", runner=_dash_runner)
            with patch.object(agy_provider, "find_agy_bin", return_value="C:\\fake\\agy.exe"):
                with patch.object(agy_provider, "_build_prompt", return_value="--flag-looking prompt"):
                    _ = [c async for c in p.stream([Message("user", "hi")])]

        asyncio.run(_run_dash())
        self.assertTrue(dash_captured["prompt_exists"])
        d_list = dash_captured["cmd"]
        assert isinstance(d_list, list)
        self.assertIn("--add-dir", d_list)
        self.assertIn("prompt.txt", d_list[d_list.index("--print") + 1])

    def test_stream_yields_lines_from_runner(self) -> None:
        async def _run():
            prov = agy_provider.AgyProvider(
                model="demo",
                agy_bin="C:\\fake\\agy.exe",
                runner=lambda *_a, **_kw: FakeProc('click 100 200\ndone "ok"\n'),
            )
            with patch.object(agy_provider, "find_agy_bin", return_value="C:\\fake\\agy.exe"):
                chunks = [c async for c in prov.stream([Message("user", "click")], images=[_dummy_frame()])]
            self.assertEqual("".join(chunks), 'click 100 200\ndone "ok"\n')
            self.assertIsNotNone(prov.timing)
            self.assertIsNotNone(prov.timing.first_token_at)

        asyncio.run(_run())

    def test_stream_surfaces_sign_in_hint(self) -> None:
        async def _run():
            prov = agy_provider.AgyProvider(
                agy_bin="C:\\fake\\agy.exe",
                runner=lambda *_a, **_kw: FakeProc("Error: Please sign in to continue.\n", returncode=1),
            )
            with patch.object(agy_provider, "find_agy_bin", return_value="C:\\fake\\agy.exe"):
                with self.assertRaises(Exception) as ctx:
                    _ = [c async for c in prov.stream([Message("user", "hi")])]
            self.assertIn("run `agy` once", str(ctx.exception))

        asyncio.run(_run())

    def test_stream_detects_auth_required_on_stderr(self) -> None:
        async def _run():
            prov = agy_provider.AgyProvider(
                agy_bin="C:\\fake\\agy.exe",
                runner=lambda *_a, **_kw: FakeProc(
                    "",
                    stderr="Authentication required\nWaiting for authentication (timeout 60s)...",
                    returncode=1,
                ),
            )
            with patch.object(agy_provider, "find_agy_bin", return_value="C:\\fake\\agy.exe"):
                with self.assertRaises(Exception) as ctx:
                    _ = [c async for c in prov.stream([Message("user", "hi")])]
            self.assertIn("run `agy` once", str(ctx.exception))

        asyncio.run(_run())


class TestSafeController(unittest.TestCase):
    def _make_ctrl(
        self,
        *,
        mode: str = "safe-live",
        windows: list[WindowInfo] | None = None,
        fg: WindowInfo | None = None,
        active_grace_s: float = 1.5,
        auto_resume_s: float | None = None,
        mouse_move_threshold_px: int = 0,
        cursor_getter=None,
    ):
        wins = windows or []
        backend = FakeBackend()
        ctrl = SafeController(
            mode=mode,  # type: ignore[arg-type]
            install_hooks=False,
            backend=backend,
            window_lister=lambda: wins,
            foreground_getter=lambda _w=None: fg,
            cursor_getter=cursor_getter or (lambda: None),
            active_grace_s=active_grace_s,
            auto_resume_s=auto_resume_s,
            mouse_move_threshold_px=mouse_move_threshold_px,
        )
        return ctrl, backend

    def test_sensitive_window_detection(self) -> None:
        self.assertTrue(is_sensitive_window("C:\\Apps\\1Password.exe", "Vault"))
        self.assertTrue(is_sensitive_window("Bitwarden.exe", "Bitwarden"))
        self.assertTrue(is_sensitive_window("explorer.exe", "Credential Manager"))
        self.assertFalse(is_sensitive_window("notepad.exe", "Untitled - Notepad"))

        pw = WindowInfo(1, 10, "1Password.exe", "Vault", 0, 0, 500, 500, sensitive=True)
        np = WindowInfo(2, 20, "notepad.exe", "Notes", 200, 200, 400, 400, sensitive=False)
        # Front window (Notepad) covers (300,300), so it isn't sensitive there.
        self.assertIsNone(point_in_sensitive_window(300, 300, [np, pw]))
        # Outside Notepad, (50,50) hits 1Password.
        self.assertEqual(point_in_sensitive_window(50, 50, [np, pw]), pw)

    def test_dry_run_validates_without_posting(self) -> None:
        async def _run():
            ctrl, backend = self._make_ctrl(mode="dry-run")
            res = await ctrl.execute_lines(["click 100 100"], frame=_dummy_frame())
            self.assertTrue(res[0]["ok"])
            self.assertFalse(res[0]["injected"])
            self.assertEqual(backend.events, [])

        asyncio.run(_run())

    def test_safe_live_executes_then_auto_pauses_on_user_input(self) -> None:
        async def _run():
            ctrl, backend = self._make_ctrl(mode="safe-live")
            res = await ctrl.execute_lines(["click 100 100"], frame=_dummy_frame())
            self.assertTrue(res[0]["ok"])
            self.assertTrue(res[0]["injected"])
            self.assertGreater(len(backend.events), 0)

            now = time.monotonic()
            # Tagged (agent) event must NOT pause even during grace window
            ctrl.monitor.handle("mouse_move", None, tagged=True, now=now)
            self.assertFalse(ctrl.status()["paused"])

            # Untagged (real user) mouse move inside active grace window MUST pause
            ctrl.monitor.handle("mouse_move", None, tagged=False, now=now)
            self.assertTrue(ctrl.status()["paused"])

            res2 = await ctrl.execute_lines(["click 120 120"], frame=_dummy_frame())
            self.assertFalse(res2[0]["ok"])
            self.assertTrue(res2[0].get("paused"))

            # Resume clears pause
            ctrl.resume()
            self.assertFalse(ctrl.status()["paused"])

        asyncio.run(_run())

    def test_auto_pause_ignores_idle_input_pauses_during_active_and_auto_resumes(self) -> None:
        ctrl, _ = self._make_ctrl(mode="safe-live", active_grace_s=1.5, auto_resume_s=0.05)

        # executor.user_event_count must be wired to monitor.user_events
        self.assertIsNotNone(ctrl.executor.user_event_count)
        before = ctrl.executor.user_event_count()

        # When completely idle (_acting=False, _acting_until=0), mouse move must NOT pause.
        ctrl.monitor.handle("mouse_move", None, tagged=False, now=time.monotonic())
        self.assertFalse(ctrl.status()["paused"])
        self.assertEqual(ctrl.executor.user_event_count(), before + 1)

        # When actively executing (_acting=True), real user input MUST pause.
        ctrl._acting = True
        ctrl.monitor.handle("mouse_move", None, tagged=False, now=time.monotonic())
        ctrl._acting = False
        self.assertTrue(ctrl.status()["paused"])

        # After auto_resume_s elapses, user-input pause auto-clears.
        time.sleep(0.08)
        self.assertFalse(ctrl.status()["paused"])

        # Esc-Esc kill switch must NEVER auto-resume.
        t0 = time.monotonic()
        ctrl.monitor.handle("key_down", 0x1B, tagged=False, now=t0)
        ctrl.monitor.handle("key_down", 0x1B, tagged=False, now=t0 + 0.3)
        self.assertTrue(ctrl.killswitch.stopped)
        time.sleep(0.08)
        st = ctrl.status()
        self.assertTrue(st["killed"])
        self.assertTrue(st["paused"])

    def test_safety_gate_confirm_returns_confirm_then_allows_when_confirmed(self) -> None:
        async def _run():
            ctrl, backend = self._make_ctrl(mode="safe-live")
            res = await ctrl.execute_lines(["press ctrl+w"], frame=_dummy_frame())
            self.assertFalse(res[0]["ok"])
            self.assertEqual(res[0]["safety"], "confirm")
            self.assertIn("hint", res[0])
            self.assertEqual(backend.events, [])

            res_ok = await ctrl.execute_lines(["press ctrl+w"], confirm_risky=True, frame=_dummy_frame())
            self.assertTrue(res_ok[0]["ok"])
            self.assertTrue(res_ok[0]["injected"])
            self.assertGreater(len(backend.events), 0)

        asyncio.run(_run())

    def test_esc_twice_triggers_killswitch(self) -> None:
        async def _run():
            ctrl, _ = self._make_ctrl(mode="safe-live")
            ctrl.monitor.handle("key_down", 0x1B, tagged=False, now=10.0)
            self.assertFalse(ctrl.killswitch.stopped)
            ctrl.monitor.handle("key_down", 0x1B, tagged=False, now=10.4)
            self.assertTrue(ctrl.killswitch.stopped)
            res = await ctrl.execute_lines(["click 10 10"], frame=_dummy_frame())
            self.assertFalse(res[0]["ok"])
            self.assertIn("stopped", res[0]["error"])

        asyncio.run(_run())

    def test_blocks_typing_into_sensitive_window(self) -> None:
        async def _run():
            pw = WindowInfo(1, 10, "KeePassXC.exe", "Passwords", 0, 0, 800, 600, sensitive=True)
            ctrl, backend = self._make_ctrl(mode="safe-live", windows=[pw], fg=pw)
            res = await ctrl.execute_lines(['type "hunter2"'], frame=_dummy_frame())
            self.assertFalse(res[0]["ok"])
            self.assertIn("sensitive", res[0]["error"])
            self.assertEqual(backend.events, [])

        asyncio.run(_run())

    def test_blocks_clicking_inside_sensitive_window(self) -> None:
        async def _run():
            pw = WindowInfo(1, 10, "Bitwarden.exe", "Bitwarden", 0, 0, 1000, 800, sensitive=True)
            ctrl, backend = self._make_ctrl(mode="safe-live", windows=[pw])
            res = await ctrl.execute_lines(["click 100 100"], frame=_dummy_frame())
            self.assertFalse(res[0]["ok"])
            self.assertIn("sensitive", res[0]["error"])
            self.assertEqual(backend.events, [])

        asyncio.run(_run())

    def test_drag_blocks_sensitive_drop_target(self) -> None:
        async def _run():
            # Source (10,10) in 1280x720 -> (~15,15) global (safe).
            # Dest (500,500) in 1280x720 -> (~750,750) global (inside Bitwarden).
            pw = WindowInfo(1, 10, "Bitwarden.exe", "Bitwarden", 600, 600, 1200, 1000, sensitive=True)
            ctrl, backend = self._make_ctrl(mode="safe-live", windows=[pw])
            res = await ctrl.execute_lines(["drag 10 10 500 500"], frame=_dummy_frame())
            self.assertFalse(res[0]["ok"])
            self.assertIn("sensitive", res[0]["error"])
            self.assertEqual(backend.events, [])

        asyncio.run(_run())

    def test_pointer_without_frame_returns_clean_error_in_both_modes(self) -> None:
        async def _run():
            for mode in ("dry-run", "safe-live"):
                ctrl, backend = self._make_ctrl(mode=mode)
                res = await ctrl.execute_lines(["click 100 100"], frame=None)
                self.assertFalse(res[0]["ok"])
                self.assertIn("freefall_observe", res[0]["error"])
                self.assertEqual(backend.events, [])

        asyncio.run(_run())

    def test_focus_window_blocks_while_paused(self) -> None:
        np = WindowInfo(2, 20, "notepad.exe", "Untitled - Notepad", 0, 0, 800, 600, sensitive=False)
        ctrl, _ = self._make_ctrl(mode="safe-live", windows=[np])
        ctrl.pause("user moved mouse")
        res = ctrl.focus_window("notepad")
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("paused"))

    @unittest.skipUnless(sys.platform == "win32", "Windows-only ctypes check")
    def test_win32_ctypes_signatures(self) -> None:
        from ctypes import wintypes
        from freefall_agy.safe_controller import _win32_apis

        kernel32, user32, _dwmapi, _cb_type = _win32_apis()
        self.assertEqual(kernel32.OpenProcess.restype, wintypes.HANDLE)
        self.assertEqual(user32.GetForegroundWindow.restype, wintypes.HWND)

    def test_mcp_server_builds_all_tools(self) -> None:
        from freefall_agy.mcp_server import build_server

        ctrl, _ = self._make_ctrl(mode="dry-run")
        server = build_server(ctrl)

        async def _run():
            tools = await server.list_tools()
            names = {t.name for t in tools}
            self.assertTrue({
                "freefall_observe",
                "freefall_act",
                "freefall_windows",
                "freefall_focus",
                "freefall_set_mode",
                "freefall_resume",
                "freefall_stop",
                "freefall_status",
            }.issubset(names))

        asyncio.run(_run())

    def test_fast_windows_backend_batches_unicode(self) -> None:
        from freefall.act.events import OSEvent
        from freefall_agy.safe_controller import FastWindowsBackend

        dispatched: list[int] = []
        backend = FastWindowsBackend()
        backend.batch_gap_s = 0.0
        backend._dispatch = lambda inputs: dispatched.append(len(inputs))  # type: ignore[method-assign]

        backend.post(OSEvent("unicode", text="a" * 40 + "\n" + "b" * 10))
        # With batch_chars=64: 40 chars (1 batch) + 1 newline + 10 chars (1 batch) = 3 dispatches
        self.assertEqual(len(dispatched), 3)
        self.assertEqual(dispatched[0], 80)  # 40 chars * (down + up)
        self.assertEqual(dispatched[1], 2)   # return down+up
        self.assertEqual(dispatched[2], 20)  # 10 chars * 2

    def test_mouse_jitter_below_threshold_ignored_above_threshold_pauses(self) -> None:
        pos = [500, 500]
        ctrl, _ = self._make_ctrl(
            mode="safe-live",
            mouse_move_threshold_px=35,
            cursor_getter=lambda: (pos[0], pos[1]),
        )
        ctrl._acting = True
        ctrl._mouse_anchor = (500, 500)

        # 5px jitter should NOT pause
        pos[0], pos[1] = 504, 503
        ctrl.monitor.handle("mouse_move", None, tagged=False, now=time.monotonic())
        self.assertFalse(ctrl.status()["paused"])

        # 60px intentional move MUST pause
        pos[0], pos[1] = 560, 500
        ctrl.monitor.handle("mouse_move", None, tagged=False, now=time.monotonic())
        self.assertTrue(ctrl.status()["paused"])

    def test_inline_focus_verb_inside_execute_lines(self) -> None:
        async def _run():
            np = WindowInfo(2, 20, "notepad.exe", "Untitled - Notepad", 0, 0, 800, 600, sensitive=False)
            pw = WindowInfo(3, 30, "Bitwarden.exe", "Bitwarden", 0, 0, 800, 600, sensitive=True)
            ctrl, backend = self._make_ctrl(mode="safe-live", windows=[np, pw])
            with patch("freefall_agy.safe_controller.focus_window_hwnd", return_value=True):
                res = await ctrl.execute_lines(['focus "notepad"', "click 100 100"], frame=_dummy_frame())
            self.assertEqual(len(res), 2)
            self.assertTrue(res[0]["ok"])
            self.assertEqual(res[0]["action"], "focus")
            self.assertTrue(res[1]["ok"])
            self.assertGreater(len(backend.events), 0)

            # Sensitive focus must be refused
            res_pw = await ctrl.execute_lines(['focus "Bitwarden"'], frame=_dummy_frame())
            self.assertFalse(res_pw[0]["ok"])
            self.assertIn("sensitive", res_pw[0]["error"])

        asyncio.run(_run())

    def test_mcp_act_observe_after_returns_results_and_image(self) -> None:
        from freefall_agy.mcp_server import build_server

        ctrl, _ = self._make_ctrl(mode="dry-run")
        ctrl._last_frame = _dummy_frame()
        ctrl.capture_frame = lambda **_kw: (_dummy_frame(), {"seq": 2, "coord_space": "screenshot_pixels"})  # type: ignore[method-assign]
        server = build_server(ctrl)

        async def _run():
            res = await server.call_tool(
                "freefall_act",
                {"lines": ["click 100 100"], "observe_after": True, "observe_wait_ms": 0},
            )
            content = res[0] if isinstance(res, tuple) else res
            self.assertEqual(len(content), 2)
            self.assertEqual(content[0].type, "text")
            self.assertIn('"observe"', content[0].text)
            self.assertEqual(content[1].type, "image")
            self.assertEqual(content[1].mimeType, "image/jpeg")

        asyncio.run(_run())

    def test_capture_frame_default_max_edge_1024(self) -> None:
        from freefall_agy.safe_controller import MAX_LONG_EDGE

        self.assertEqual(MAX_LONG_EDGE, 1024)

    def test_win_vision_helpers(self) -> None:
        from freefall_agy.win_vision import (
            find_ocr_match,
            scale_ocr_lines,
            uia_focus_to_freefall_element,
        )

        self.assertEqual(
            uia_focus_to_freefall_element({"ok": True, "role": "ControlType.Edit", "name": "Search", "is_password": False}),
            {"role": "AXTextField", "name": "Search", "secure": False},
        )
        self.assertEqual(
            uia_focus_to_freefall_element({"ok": True, "role": "ControlType.Edit", "name": "Pass", "is_password": True}),
            {"role": "AXSecureTextField", "name": "Pass", "secure": True},
        )
        self.assertEqual(
            uia_focus_to_freefall_element({"ok": True, "role": "ControlType.Button", "name": "Send", "is_password": False}),
            {"role": "AXButton", "name": "Send", "secure": False},
        )
        self.assertIsNone(
            uia_focus_to_freefall_element({"ok": True, "role": "ControlType.Pane", "name": "", "is_password": False})
        )

        scaled = scale_ocr_lines([{"text": "Type a message", "x": 400, "y": 600, "w": 200, "h": 40}], 1280, 720, 1024, 576)
        self.assertEqual(scaled[0]["x"], 400)  # center 500 * 0.8 = 400
        self.assertEqual(scaled[0]["y"], 496)  # center 620 * 0.8 = 496

        lines = [
            {"text": "Gamers and devs", "x": 100, "y": 100},
            {"text": "Gamers", "x": 200, "y": 200},
            {"text": "Chat with Gamers", "x": 300, "y": 300},
        ]
        self.assertEqual(find_ocr_match(lines, "gamers")["x"], 200)  # exact beats prefix/partial
        self.assertIsNone(find_ocr_match(lines, "nonexistent"))

    def test_click_text_and_wait_text_inline_verbs_and_focus_invalidation(self) -> None:
        async def _run():
            np = WindowInfo(2, 20, "notepad.exe", "Notepad", 0, 0, 800, 600, sensitive=False)
            ctrl, backend = self._make_ctrl(mode="safe-live", windows=[np])
            ctrl._last_frame = _dummy_frame()
            ctrl._last_ocr_lines = [{"text": "Stale Button", "x": 10, "y": 10}]

            scan_calls = [0]

            def _fake_scan():
                scan_calls[0] += 1
                ctrl._last_frame = _dummy_frame()
                ctrl._last_ocr_lines = [{"text": "Type a message", "x": 480, "y": 518}]
                return {"ok": True}

            ctrl.scan_screen = _fake_scan  # type: ignore[method-assign]
            with patch("freefall_agy.safe_controller.focus_window_hwnd", return_value=True):
                res = await ctrl.execute_lines(
                    ['focus "notepad"', 'wait_text "Type a message" 500', 'click_text "Type a message"'],
                    frame=_dummy_frame(),
                )
            self.assertEqual([r["ok"] for r in res], [True, True, True])
            self.assertEqual(res[0]["action"], "focus")
            self.assertEqual(res[1]["action"], "wait_text")
            self.assertEqual(scan_calls[0], 1)  # click_text reused wait_text's fresh OCR
            self.assertGreater(len(backend.events), 0)
            # After click executed, cached OCR must be invalidated.
            self.assertEqual(ctrl._last_ocr_lines, [])

            # Missing text returns clean error instead of crashing
            ctrl.scan_screen = lambda: (setattr(ctrl, "_last_ocr_lines", []), {"ok": True})[1]  # type: ignore[method-assign]
            res_miss = await ctrl.execute_lines(['click_text "DoesNotExist"'], frame=_dummy_frame())
            self.assertFalse(res_miss[0]["ok"])
            self.assertIn("not found", res_miss[0]["error"])

        asyncio.run(_run())

    def test_uia_focus_allows_normal_edit_and_blocks_password_field(self) -> None:
        class _FakeVision:
            def __init__(self, focus_dict):
                self._focus = focus_dict

            def focused_element(self):
                return self._focus

        async def _run():
            # Normal Edit field: spaced text passes SafetyGate immediately without confirm_risky!
            ctrl_ok, backend_ok = self._make_ctrl(mode="safe-live")
            ctrl_ok._vision = _FakeVision({"ok": True, "role": "ControlType.Edit", "name": "Message", "is_password": False})
            res_ok = await ctrl_ok.execute_lines(['type "hello world"'], frame=_dummy_frame())
            self.assertTrue(res_ok[0]["ok"], res_ok[0])
            self.assertTrue(res_ok[0]["injected"])
            self.assertGreater(len(backend_ok.events), 0)

            # Password field: typing MUST still require confirmation / be blocked!
            ctrl_pw, backend_pw = self._make_ctrl(mode="safe-live")
            ctrl_pw._vision = _FakeVision({"ok": True, "role": "ControlType.Edit", "name": "Password", "is_password": True})
            res_pw = await ctrl_pw.execute_lines(['type "secret value"'], frame=_dummy_frame())
            self.assertFalse(res_pw[0]["ok"])
            self.assertEqual(res_pw[0]["safety"], "confirm")
            self.assertEqual(backend_pw.events, [])

        asyncio.run(_run())

    def test_mcp_scan_and_text_after_skip_image_offload(self) -> None:
        from freefall_agy.mcp_server import build_server

        ctrl, _ = self._make_ctrl(mode="dry-run")
        ctrl._last_frame = _dummy_frame()
        ctrl.scan_screen = lambda **_kw: {  # type: ignore[method-assign]
            "seq": 2,
            "coord_space": "screenshot_pixels",
            "ocr_lines": [{"text": "Hello", "x": 100, "y": 50}],
        }
        server = build_server(ctrl)

        async def _run():
            tools = {t.name for t in await server.list_tools()}
            self.assertIn("freefall_scan", tools)
            res = await server.call_tool("freefall_scan", {})
            content = res[0] if isinstance(res, tuple) else res
            self.assertTrue(all(c.type == "text" for c in content))
            self.assertIn("Hello", content[0].text)

            res2 = await server.call_tool(
                "freefall_act",
                {"lines": ["click 100 100"], "text_after": True, "observe_wait_ms": 0},
            )
            content2 = res2[0] if isinstance(res2, tuple) else res2
            self.assertTrue(all(c.type == "text" for c in content2))
            self.assertIn('"scan"', content2[0].text)

        asyncio.run(_run())

    def test_labeled_grid_and_click_cell_verb(self) -> None:
        from PIL import Image
        from freefall_agy.safe_controller import cell_to_coords, draw_labeled_grid

        cx, cy = cell_to_coords("A", 1, 1200, 800, cols=12, rows=8)
        self.assertEqual((cx, cy), (50, 50))
        with self.assertRaises(ValueError):
            cell_to_coords("Z", 1, 1200, 800, cols=12, rows=8)

        img = Image.new("RGB", (1024, 576), (30, 30, 30))
        draw_labeled_grid(img)  # smoke test Pillow drawing

        async def _run():
            ctrl, backend = self._make_ctrl(mode="safe-live")
            res = await ctrl.execute_lines(["click_cell A1"], frame=_dummy_frame())
            self.assertTrue(res[0]["ok"])
            self.assertGreater(len(backend.events), 0)

        asyncio.run(_run())

    def test_paste_verb_validates_safety_and_dispatches_ctrl_v(self) -> None:
        class _FakeEditVision:
            def focused_element(self):
                return {"ok": True, "role": "ControlType.Edit", "name": "Editor", "is_password": False}

        async def _run():
            ctrl, backend = self._make_ctrl(mode="safe-live")
            ctrl._vision = _FakeEditVision()
            pasted: list[str] = []
            with patch("freefall_agy.safe_controller._set_clipboard_text_win32", side_effect=pasted.append):
                res = await ctrl.execute_lines(['paste "Hello World 🚀"'], frame=_dummy_frame())
            self.assertTrue(res[0]["ok"], res[0])
            self.assertEqual(pasted, ["Hello World 🚀"])
            # Ctrl+V produces 4 key events (ctrl down, v down, v up, ctrl up) — zero slow char-by-char events
            self.assertEqual(len(backend.events), 4)

            # Multiline paste triggers SafetyGate confirmation unless confirm_risky=True
            pasted.clear()
            with patch("freefall_agy.safe_controller._set_clipboard_text_win32", side_effect=pasted.append):
                res_ml = await ctrl.execute_lines([r'paste "Line 1\nLine 2 🚀"'], frame=_dummy_frame())
                self.assertFalse(res_ml[0]["ok"])
                self.assertEqual(res_ml[0]["safety"], "confirm")
                res_ml_ok = await ctrl.execute_lines(
                    [r'paste "Line 1\nLine 2 🚀"'],
                    confirm_risky=True,
                    frame=_dummy_frame(),
                )
            self.assertTrue(res_ml_ok[0]["ok"], res_ml_ok[0])
            self.assertEqual(pasted, ["Line 1\nLine 2 🚀"])

            # Dangerous shell text must still be denied by SafetyGate even via paste!
            with patch("freefall_agy.safe_controller._set_clipboard_text_win32", side_effect=pasted.append):
                res_bad = await ctrl.execute_lines(['paste "rm -rf /"'], frame=_dummy_frame())
            self.assertFalse(res_bad[0]["ok"])
            self.assertEqual(res_bad[0]["safety"], "deny")

        asyncio.run(_run())

    def test_thumb_diff_detects_static_vs_changed(self) -> None:
        from freefall_agy.safe_controller import _thumb_diff

        a = bytes([10] * 64)
        b = bytes([10] * 64)
        c = bytes([50] * 64)
        self.assertEqual(_thumb_diff(a, b), 0.0)
        self.assertGreater(_thumb_diff(a, c), 1.5)
        self.assertEqual(_thumb_diff(None, a), 255.0)
        self.assertEqual(_thumb_diff(a, bytes([10] * 10)), 255.0)

    def test_ram_cache_hit_and_invalidation_on_action(self) -> None:
        import time as _t

        ctrl, _backend = self._make_ctrl(mode="safe-live")
        frame = _dummy_frame()
        now = _t.monotonic()
        ctrl._cached_frame = frame
        ctrl._cached_frame_meta = {"seq": 1, "width": 1280, "height": 720, "coord_space": "screenshot_pixels"}
        ctrl._cached_frame_ts = now
        ctrl._cached_scan = {
            "seq": 1,
            "width": 1280,
            "height": 720,
            "coord_space": "screenshot_pixels",
            "ocr_lines": [{"text": "Cached", "x": 10, "y": 20}],
            "ocr_total_lines": 1,
        }
        ctrl._cached_ocr_lines = [{"text": "Cached", "x": 10, "y": 20}]
        ctrl._cached_scan_ts = now

        def _boom(*_a, **_kw):
            raise AssertionError("_grab_sanitized_image must not be called on a cache hit!")

        ctrl._grab_sanitized_image = _boom  # type: ignore[method-assign]

        f_out, m_out = ctrl.capture_frame()
        self.assertIs(f_out, frame)
        self.assertTrue(m_out["cached"])

        s_out = ctrl.scan_screen()
        self.assertTrue(s_out["cached"])
        self.assertEqual(s_out["ocr_lines"][0]["text"], "Cached")

        # fresh=True MUST bypass cache
        with self.assertRaises(AssertionError):
            ctrl.capture_frame(fresh=True)

        # Executing a live action MUST invalidate both frame and scan caches
        async def _run():
            res = await ctrl.execute_lines(["click 100 100"], frame=frame)
            self.assertTrue(res[0]["ok"])

        asyncio.run(_run())
        self.assertEqual(ctrl._cached_frame_ts, 0.0)
        self.assertEqual(ctrl._cached_scan_ts, 0.0)

    def test_instant_engine_parses_single_and_chained_commands(self) -> None:
        from freefall_agy.instant_engine import parse_instant

        s1 = parse_instant("open notepad; paste hello world")
        self.assertIsNotNone(s1)
        assert s1 is not None
        self.assertEqual(s1[0]["kind"], "launch")
        self.assertEqual(s1[0]["target"], "notepad.exe")
        self.assertEqual(s1[1], {"kind": "lines", "lines": ['paste "hello world"']})

        self.assertEqual(parse_instant("focus whatsapp"), [{"kind": "lines", "lines": ['focus "whatsapp"']}])
        self.assertEqual(parse_instant("click Gamers"), [{"kind": "lines", "lines": ['click_text "Gamers"']}])
        self.assertEqual(parse_instant("click cell D4"), [{"kind": "lines", "lines": ["click_cell D4"]}])
        self.assertEqual(parse_instant("next tab"), [{"kind": "lines", "lines": ["press ctrl+tab"]}])
        self.assertEqual(parse_instant("close tab"), [{"kind": "lines", "lines": ["press ctrl+w"]}])
        self.assertEqual(parse_instant("press ctrl+s"), [{"kind": "lines", "lines": ["press control+s"]}])
        sd = parse_instant("scroll down 5")
        self.assertIsNotNone(sd)
        assert sd is not None
        self.assertTrue(sd[0]["lines"][0].startswith("scroll "))

        # Complex LLM tasks must return None so they fall through to AI
        self.assertIsNone(parse_instant("open notepad and write a poem about cats"))
        self.assertIsNone(parse_instant("reply to my friend with a joke"))

    def test_run_instant_executes_and_respects_safety_gate(self) -> None:
        from freefall_agy.instant_engine import run_instant

        class _FakeEditVision:
            def focused_element(self):
                return {"ok": True, "role": "ControlType.Edit", "name": "Editor", "is_password": False}

        async def _run():
            # Unmatched phrase returns matched=False
            ctrl, _ = self._make_ctrl(mode="dry-run")
            miss = await run_instant(ctrl, "write a haiku about clouds")
            self.assertFalse(miss["matched"])
            self.assertFalse(miss["ok"])

            # Dry-run open notepad; paste hello
            res_dry = await run_instant(ctrl, "open notepad; paste hello")
            self.assertTrue(res_dry["matched"])
            self.assertTrue(res_dry["ok"], res_dry)

            # Safe-live launch + paste calls launcher and clipboard helper
            launched: list[str] = []
            pasted: list[str] = []
            ctrl_live, backend_live = self._make_ctrl(mode="safe-live")
            ctrl_live._vision = _FakeEditVision()
            with patch("freefall_agy.safe_controller._set_clipboard_text_win32", side_effect=pasted.append):
                res_live = await run_instant(
                    ctrl_live,
                    "open notepad; paste hello",
                    launcher=launched.append,
                )
            self.assertTrue(res_live["ok"], res_live)
            self.assertEqual(launched, ["notepad.exe"])
            self.assertEqual(pasted, ["hello"])
            self.assertGreater(len(backend_live.events), 0)

            # close tab (ctrl+w) MUST still trigger SafetyGate confirm unless confirm_risky=True
            res_close = await run_instant(ctrl_live, "close tab")
            self.assertFalse(res_close["ok"])
            self.assertEqual(res_close["steps"][0]["safety"], "confirm")

            res_close_ok = await run_instant(ctrl_live, "close tab", confirm_risky=True)
            self.assertTrue(res_close_ok["ok"], res_close_ok)

        asyncio.run(_run())

    def test_mcp_server_exposes_freefall_quick(self) -> None:
        from freefall_agy.mcp_server import build_server

        ctrl, _ = self._make_ctrl(mode="dry-run")
        ctrl._last_frame = _dummy_frame()
        server = build_server(ctrl)

        async def _run():
            tools = {t.name for t in await server.list_tools()}
            self.assertIn("freefall_quick", tools)
            self.assertEqual(len(tools), 10)
            res = await server.call_tool("freefall_quick", {"command": "scroll down 2; paste hello"})
            content = res[0] if isinstance(res, tuple) else res
            self.assertIn('"matched": true', content[0].text.lower())
            self.assertIn('"ok": true', content[0].text.lower())

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
