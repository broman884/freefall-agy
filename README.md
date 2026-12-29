# Freefall-AGY

Built on top of **Freefall v0.3.2** (zero edits to `C:\Program Files\Freefall`), adding:

1. **`agy:` provider (`freefall_agy/agy_provider.py`)** — connects Freefall's brain directly to the official Antigravity CLI (`agy.exe --print`) without touching or reading any credential files.
2. **Safe Live Windows controller (`freefall_agy/safe_controller.py`)** — reuses Freefall's `WindowsBackend`, `Executor`, `SafetyGate`, `KillSwitch`, `UserInputMonitor`, and `parse_line`:
   - `Esc` twice within 1 s = instant kill switch (releases all held keys/mouse buttons).
   - Auto-pause on intentional user mouse/keyboard input while acting (ignores Freefall's own `OUR_TAG` events and `<35 px` mouse micro-jitter, auto-resumes after 2 s idle; `Esc-Esc` kill switch never auto-resumes).
   - Fast batched Unicode typing (`FastWindowsBackend`), lossless `paste "text"` (Win32 clipboard + `Ctrl+V` with full `SafetyGate` checks), labeled `A1..L8` grid (`grid=true` + `click_cell`/`double_cell`/`move_cell`), un-minimizing `focus "App"`, and OCR-powered `wait_text`/`click_text`/`double_text` verbs inline inside `freefall_act`.
   - Zero-wait background RAM screen + OCR cache (`enable_cache`, change-gated by `64x36` thumbnail diff) serving static `freefall_observe` and `freefall_scan` reads in `<5 ms`.
   - Local Windows OCR + UIA `FocusedElement` worker (`freefall_agy/win_vision.py`) feeds real `IsPassword` / `Edit` / `Button` focus metadata to `SafetyGate` (zero false `"focused element is unknown"` blocks on real text inputs, while still blocking real password fields).
   - Password manager / Credential Manager blackout in screenshots + live-action refusal.
   - `safe-live` / `dry-run` toggle.
3. **Instant Commands & Floating Hotkey Bar (`freefall_agy/instant_engine.py`, `freefall_agy/instant_bar.py`)** — 0 ms local parser (no LLM call!) for `open notepad; paste hello`, `focus whatsapp`, `click <label>`, `click cell D4`, `scroll down 5`, `next tab`, `close tab`, `save`, `copy`, `undo`, etc. Available both via the `freefall_quick` MCP tool and the floating `Ctrl+Alt+Space` Windows Spotlight bar (`start-instant-bar.cmd`). Unmatched phrases copy `ff: <text>` to the clipboard for Antigravity.
4. **Antigravity MCP server (`freefall_agy/mcp_server.py`)** — lets Antigravity itself drive your screen directly on your Antigravity Gemini quota (zero extra API key required!), with 10 tools including `freefall_quick`, `freefall_scan`, and `text_after=true` (zero image offload / no extra `read_file` turn) plus `observe_after=true` / `grid_after=true` for visual checks.

## Commands

Launch the floating `Ctrl+Alt+Space` instant commands bar:
```powershell
.\start-instant-bar.cmd
```

Run a single instant command from PowerShell:
```powershell
.\start-instant-bar.cmd --once "scroll down 2" --dry-run
```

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
