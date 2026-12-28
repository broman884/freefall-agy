# Freefall-AGY

Built on top of **Freefall v0.3.2** (zero edits to `C:\Program Files\Freefall`), adding:

1. **`agy:` provider (`freefall_agy/agy_provider.py`)** — connects Freefall's brain directly to the official Antigravity CLI (`agy.exe --print`) without touching or reading any credential files.
2. **Safe Live Windows controller (`freefall_agy/safe_controller.py`)** — reuses Freefall's `WindowsBackend`, `Executor`, `SafetyGate`, `KillSwitch`, `UserInputMonitor`, and `parse_line`:
   - `Esc` twice within 1 s = instant kill switch (releases all held keys/mouse buttons).
   - Auto-pause on intentional user mouse/keyboard input while acting (ignores Freefall's own `OUR_TAG` events and `<35 px` mouse micro-jitter, auto-resumes after 2 s idle; `Esc-Esc` kill switch never auto-resumes).
   - Fast batched Unicode typing (`FastWindowsBackend`, 24 chars / 1 ms gap), un-minimizing `focus "App"` + OCR-powered `wait_text` / `click_text` / `double_text` verbs inline inside `freefall_act`, cached `mss.MSS()` capture (`1024 px` / Q65 JPEG, ~80 ms), and short-TTL PID→exe cache.
   - Local Windows OCR + UIA `FocusedElement` worker (`freefall_agy/win_vision.py`) feeds real `IsPassword` / `Edit` / `Button` focus metadata to `SafetyGate` (zero false `"focused element is unknown"` blocks on real text inputs, while still blocking real password fields).
   - Password manager / Credential Manager blackout in screenshots + live-action refusal.
   - `safe-live` / `dry-run` toggle.
3. **Antigravity MCP server (`freefall_agy/mcp_server.py`)** — lets Antigravity itself drive your screen directly on your Antigravity Gemini quota (zero extra API key required!), with `freefall_scan` and `text_after=true` (OCR text + coords + focus state, zero image offload / no extra `read_file` turn) plus `observe_after=true` for visual pixel checks.

## Commands

Check `agy` + Freefall registration:
```powershell
.\start-freefall-agy.cmd --check
```

Start the standalone `agy:` Freefall brain (after running `agy` once to sign in):
```powershell
.\start-freefall-agy.cmd --provider agy: --port 8765
```

Run offline unit tests:
```powershell
"C:\Program Files\Freefall\brain\python\python.exe" -B -m unittest discover -s tests -v
```
