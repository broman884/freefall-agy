"""Floating Windows Spotlight-style hotkey bar (`Ctrl+Alt+Space`) for Freefall-AGY.

Uses a single persistent hidden PowerShell WPF window over stdio NDJSON — zero
extra Python GUI deps (`tkinter` is not bundled in Freefall's embeddable Python).
- Press `Ctrl+Alt+Space` anywhere on Windows to open the bar in <15 ms.
- Run local instant commands with zero LLM call (`open notepad; paste hello`).
- If a phrase isn't a local instant command, copies `ff: <text>` to the clipboard
  so you can paste it straight into Antigravity's chat.
- Supports `--once "<command>" [--dry-run]` for quick CLI execution & testing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from .instant_engine import run_instant
from .safe_controller import Mode, SafeController, _set_clipboard_text_win32

_BAR_PS1 = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName PresentationFramework, PresentationCore, WindowsBase

Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class HotKeyNative {
    [DllImport("user32.dll", SetLastError = true)]
    public static extern bool RegisterHotKey(IntPtr hWnd, int id, uint fsModifiers, uint vk);
    [DllImport("user32.dll", SetLastError = true)]
    public static extern bool UnregisterHotKey(IntPtr hWnd, int id);
    public const int WM_HOTKEY = 0x0312;
    public const uint MOD_ALT = 0x0001;
    public const uint MOD_CONTROL = 0x0002;
    public const uint VK_SPACE = 0x20;
}
"@

$xaml = @"
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        Title="Freefall Instant Bar"
        Width="620" Height="92"
        WindowStyle="None" AllowsTransparency="True" Background="Transparent"
        Topmost="True" ShowInTaskbar="False" WindowStartupLocation="Manual"
        ResizeMode="NoResize">
  <Border CornerRadius="16" Background="#EE12141A" BorderBrush="#6600DCFF" BorderThickness="1.5" Padding="16,10">
    <StackPanel>
      <TextBox x:Name="InputBox"
               FontSize="20" FontFamily="Segoe UI"
               Foreground="#FFF5F7FA" CaretBrush="#FF00DCFF"
               Background="Transparent" BorderThickness="0"
               VerticalContentAlignment="Center"/>
      <TextBlock x:Name="StatusText"
                 FontSize="12" FontFamily="Segoe UI"
                 Foreground="#AA9BA5B4" Margin="2,6,0,0"
                 Text="Ctrl+Alt+Space · Instant: open notepad; paste hi · Enter to run · Esc to hide"/>
    </StackPanel>
  </Border>
</Window>
"@

$reader = New-Object System.Xml.XmlNodeReader ([xml]$xaml)
$window = [Windows.Markup.XamlReader]::Load($reader)
$inputBox = $window.FindName("InputBox")
$statusText = $window.FindName("StatusText")

$screenW = [System.Windows.SystemParameters]::PrimaryScreenWidth
$window.Left = ($screenW - $window.Width) / 2
$window.Top = 120

$script:hideTimer = New-Object System.Windows.Threading.DispatcherTimer
$script:hideTimer.Interval = [TimeSpan]::FromMilliseconds(1400)
$script:hideTimer.Add_Tick({
    $script:hideTimer.Stop()
    $window.Hide()
})

function Show-Bar([string]$hint = "") {
    $script:hideTimer.Stop()
    $inputBox.Text = ""
    if ($hint) { $statusText.Text = $hint }
    else { $statusText.Text = "Ctrl+Alt+Space · Instant: open notepad; paste hi · Enter to run · Esc to hide" }
    $window.Show()
    $window.Activate() | Out-Null
    $inputBox.Focus() | Out-Null
}

function Send-Cmd([string]$cmdText) {
    $payload = @{ cmd = $cmdText } | ConvertTo-Json -Compress
    [Console]::Out.WriteLine($payload)
    [Console]::Out.Flush()
    $respRaw = [Console]::In.ReadLine()
    if ($null -eq $respRaw) { return @{ ok = $false; msg = "backend closed"; quit = $true } }
    try { return ($respRaw | ConvertFrom-Json) } catch { return @{ ok = $false; msg = "bad reply" } }
}

$inputBox.Add_KeyDown({
    param($s, $e)
    if ($e.Key -eq [System.Windows.Input.Key]::Escape) {
        $window.Hide()
        $e.Handled = $true
    } elseif ($e.Key -eq [System.Windows.Input.Key]::Enter) {
        $txt = $inputBox.Text.Trim()
        $e.Handled = $true
        if (-not $txt) { $window.Hide(); return }
        if ($txt -in @("exit", "quit")) {
            $null = Send-Cmd "__quit__"
            $window.Close()
            return
        }
        $window.Hide()
        $resp = Send-Cmd $txt
        if ($resp.quit) { $window.Close(); return }
        $statusText.Text = [string]$resp.msg
        if (-not $resp.ok) {
            $window.Show()
            $script:hideTimer.Start()
        }
    }
})

# Initialize hidden HWND so RegisterHotKey works before the first Show()
$helper = New-Object System.Windows.Interop.WindowInteropHelper $window
$hwnd = $helper.EnsureHandle()
$source = [System.Windows.Interop.HwndSource]::FromHwnd($hwnd)
$hotkeyId = 9001
$okReg = [HotKeyNative]::RegisterHotKey($hwnd, $hotkeyId, ([HotKeyNative]::MOD_CONTROL -bor [HotKeyNative]::MOD_ALT), [HotKeyNative]::VK_SPACE)

$source.AddHook({
    param([IntPtr]$h, [int]$msg, [IntPtr]$wParam, [IntPtr]$lParam, [ref]$handled)
    if ($msg -eq [HotKeyNative]::WM_HOTKEY -and $wParam.ToInt32() -eq $hotkeyId) {
        if ($window.IsVisible) { $window.Hide() } else { Show-Bar }
        $handled.Value = $true
    }
    return [IntPtr]::Zero
})

$window.Add_Closed({
    [HotKeyNative]::UnregisterHotKey($hwnd, $hotkeyId) | Out-Null
})

$readyMsg = @{ event = "ready"; hotkey_ok = [bool]$okReg } | ConvertTo-Json -Compress
[Console]::Out.WriteLine($readyMsg)
[Console]::Out.Flush()

$app = New-Object System.Windows.Application
$app.ShutdownMode = [System.Windows.ShutdownMode]::OnExplicitShutdown
$app.Run() | Out-Null
"""


def _summarize_result(text: str, res: dict[str, Any]) -> dict[str, Any]:
    if not res.get("matched"):
        ff_prompt = f"ff: {text}"
        try:
            _set_clipboard_text_win32(ff_prompt)
            msg = f"Not instant — copied '{ff_prompt}' to clipboard for Antigravity"
        except Exception:
            msg = "Not instant — run with 'ff:' in Antigravity"
        return {"ok": False, "msg": msg}
    if res.get("ok"):
        return {"ok": True, "msg": f"✓ {res.get('elapsed_ms', 0)} ms"}
    steps = res.get("steps") or []
    last = steps[-1] if steps else res
    err = last.get("error") or last.get("reason") or "command failed"
    if last.get("safety") == "confirm":
        err = f"Needs confirm ({err}) — run in Antigravity"
    return {"ok": False, "msg": str(err)}


async def _run_once(text: str, mode: Mode) -> int:
    ctrl = SafeController(mode=mode, install_hooks=False, enable_cache=False)
    try:
        from .instant_engine import parse_instant

        steps = parse_instant(text)
        needs_frame = bool(
            steps
            and any(
                s["kind"] == "lines"
                and any(
                    ln.split(None, 1)[0].lower() in {"click", "double", "move", "drag", "scroll", "click_cell", "double_cell", "move_cell"}
                    for ln in s["lines"]
                    if ln.strip()
                )
                for s in steps
            )
        )
        if needs_frame and ctrl._last_frame is None:
            ctrl.capture_frame(fresh=True)
        res = await run_instant(ctrl, text)
    finally:
        ctrl.close()
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


def _run_bar(mode: Mode) -> int:
    if sys.platform != "win32":
        print("Instant hotkey bar is Windows-only.", file=sys.stderr)
        return 1

    ctrl = SafeController(mode=mode, install_hooks=True, enable_cache=True)
    fd, script_path = tempfile.mkstemp(prefix="freefall_bar_", suffix=".ps1")
    os.close(fd)
    Path(script_path).write_text(_BAR_PS1, encoding="utf-8")

    proc = subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-STA",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            script_path,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    try:
        assert proc.stdout is not None and proc.stdin is not None
        ready_raw = proc.stdout.readline()
        if not ready_raw:
            print("Instant bar failed to start.", file=sys.stderr)
            return 1
        ready = json.loads(ready_raw)
        if not ready.get("hotkey_ok"):
            print("Warning: Ctrl+Alt+Space could not be registered (already in use?).", file=sys.stderr)
        else:
            print("Freefall Instant Bar running — press Ctrl+Alt+Space anywhere (type 'quit' in bar to exit).", flush=True)

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            while True:
                raw = proc.stdout.readline()
                if not raw:
                    break
                try:
                    req = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                cmd_text = str(req.get("cmd") or "").strip()
                if cmd_text == "__quit__":
                    proc.stdin.write(json.dumps({"ok": True, "msg": "bye", "quit": True}) + "\n")
                    proc.stdin.flush()
                    break
                res = loop.run_until_complete(run_instant(ctrl, cmd_text))
                reply = _summarize_result(cmd_text, res)
                proc.stdin.write(json.dumps(reply) + "\n")
                proc.stdin.flush()
        finally:
            loop.close()
    finally:
        ctrl.close()
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            Path(script_path).unlink(missing_ok=True)
        except Exception:
            pass
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="freefall-instant-bar",
        description="Floating Ctrl+Alt+Space instant commands bar for Freefall-AGY.",
    )
    parser.add_argument("--once", help="Execute one instant command directly and exit.")
    parser.add_argument("--dry-run", action="store_true", help="Run in dry-run mode (no OS input).")
    args = parser.parse_args(argv)
    mode: Mode = "dry-run" if args.dry_run else "safe-live"
    if args.once is not None:
        return asyncio.run(_run_once(args.once, mode))
    return _run_bar(mode)


if __name__ == "__main__":
    raise SystemExit(main())
