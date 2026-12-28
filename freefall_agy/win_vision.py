"""Warm persistent Windows Vision worker: local OCR + UIA FocusedElement.

Uses built-in Windows 10/11 APIs (`Windows.Media.Ocr` and `UIAutomationClient`)
inside a single long-lived PowerShell subprocess communicating via NDJSON lines.
- Zero extra Python dependencies, zero network calls, zero API keys.
- Cold start (~250 ms) is paid once (and can be pre-warmed in background).
- Warm OCR on a 1280x720 lossless PNG runs in ~140-200 ms.
- Warm UIA `FocusedElement` query runs in ~15 ms.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

# PowerShell NDJSON worker script. Reads one JSON line per command on stdin:
#   {"cmd":"ocr","path":"..."}
#   {"cmd":"focus"}
#   {"cmd":"ping"}
#   {"cmd":"quit"}
# Writes exactly one JSON line per command on stdout.
_WORKER_PS1 = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName System.Runtime.WindowsRuntime
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await-WinRt($task, $resultType) {
    $m = $asTaskGeneric.MakeGenericMethod($resultType)
    $nt = $m.Invoke($null, @($task))
    $nt.Wait(-1) | Out-Null
    return $nt.Result
}

$ocrEngine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()

function Get-FocusInfo {
    try {
        $el = [System.Windows.Automation.AutomationElement]::FocusedElement
        if ($null -eq $el) {
            return @{ ok = $false; role = ''; name = ''; is_password = $false }
        }
        $c = $el.Current
        $role = ''
        try { $role = [string]$c.ControlType.ProgrammaticName } catch {}
        $name = ''
        try { $name = [string]$c.Name } catch {}
        $isPw = $false
        try { $isPw = [bool]$c.IsPassword } catch {}
        return @{
            ok = $true
            role = $role
            name = $name
            is_password = $isPw
        }
    } catch {
        return @{ ok = $false; role = ''; name = ''; is_password = $false; error = $_.Exception.Message }
    }
}

function Run-Ocr([string]$path) {
    if ($null -eq $ocrEngine) {
        return @{ ok = $false; error = 'Windows OCR engine unavailable for current user language'; lines = @() }
    }
    $stream = $null
    try {
        $file = Await-WinRt ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile])
        $stream = Await-WinRt ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        $decoder = Await-WinRt ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bitmap = Await-WinRt ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $result = Await-WinRt ($ocrEngine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        $outLines = New-Object System.Collections.ArrayList
        foreach ($ln in @($result.Lines)) {
            $words = @($ln.Words)
            if ($words.Count -eq 0) { continue }
            $minX = [double]::PositiveInfinity
            $minY = [double]::PositiveInfinity
            $maxX = [double]::NegativeInfinity
            $maxY = [double]::NegativeInfinity
            foreach ($w in $words) {
                $r = $w.BoundingRect
                if ($r.X -lt $minX) { $minX = $r.X }
                if ($r.Y -lt $minY) { $minY = $r.Y }
                if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
                if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
            }
            $txt = [string]$ln.Text
            if (-not [string]::IsNullOrWhiteSpace($txt)) {
                [void]$outLines.Add(@{
                    text = $txt.Trim()
                    x = [int][Math]::Round($minX)
                    y = [int][Math]::Round($minY)
                    w = [int][Math]::Round([Math]::Max(1, $maxX - $minX))
                    h = [int][Math]::Round([Math]::Max(1, $maxY - $minY))
                })
            }
        }
        return @{
            ok = $true
            lines = @($outLines)
            focus = (Get-FocusInfo)
        }
    } catch {
        return @{ ok = $false; error = $_.Exception.Message; lines = @() }
    } finally {
        if ($null -ne $stream) { $stream.Dispose() }
    }
}

$running = $true
while ($running) {
    $raw = [Console]::In.ReadLine()
    if ($null -eq $raw) { break }
    $raw = $raw.Trim()
    if (-not $raw) { continue }
    try {
        $req = $raw | ConvertFrom-Json
        switch ([string]$req.cmd) {
            'ocr'   { $resp = Run-Ocr ([string]$req.path) }
            'focus' { $resp = Get-FocusInfo }
            'ping'  { $resp = @{ ok = $true; ready = ($null -ne $ocrEngine) } }
            'quit'  {
                $running = $false
                $resp = @{ ok = $true }
            }
            default { $resp = @{ ok = $false; error = "unknown cmd: $($req.cmd)" } }
        }
    } catch {
        $resp = @{ ok = $false; error = $_.Exception.Message }
    }
    [Console]::Out.WriteLine(($resp | ConvertTo-Json -Compress -Depth 6))
    [Console]::Out.Flush()
}
"""


def uia_focus_to_freefall_element(focus: dict[str, Any] | None) -> dict[str, Any] | None:
    """Map a UIA FocusedElement dict to Freefall SafetyGate's element dict schema.

    Returns None when focus is unknown or a generic container (`Pane`/`Window`)
    so SafetyGate keeps its conservative fallback for ambiguous surfaces.
    """
    if not isinstance(focus, dict) or not focus.get("ok"):
        return None
    role_raw = str(focus.get("role") or "").lower()
    name = str(focus.get("name") or "").strip()
    is_pw = bool(focus.get("is_password"))

    if is_pw:
        return {"role": "AXSecureTextField", "name": name, "secure": True}
    if any(k in role_raw for k in ("edit", "document", "combobox")):
        return {"role": "AXTextField", "name": name, "secure": False}
    if any(k in role_raw for k in ("button", "hyperlink", "menuitem", "tabitem")):
        return {"role": "AXButton", "name": name, "secure": False}
    return None


def find_ocr_match(lines: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
    """Find the best OCR line matching `query` (case-insensitive substring).

    Preference order: exact match > word-boundary/prefix match > shortest containing line.
    """
    q = (query or "").strip().lower()
    if not q:
        return None
    exact: list[dict[str, Any]] = []
    prefix: list[dict[str, Any]] = []
    partial: list[dict[str, Any]] = []
    for ln in lines:
        txt = str(ln.get("text") or "").strip()
        low = txt.lower()
        if not low:
            continue
        if low == q:
            exact.append(ln)
        elif low.startswith(q):
            prefix.append(ln)
        elif q in low:
            partial.append(ln)
    for bucket in (exact, prefix, partial):
        if bucket:
            return min(bucket, key=lambda item: len(str(item.get("text") or "")))
    return None


def scale_ocr_lines(
    lines: list[dict[str, Any]],
    src_w: int,
    src_h: int,
    dst_w: int,
    dst_h: int,
) -> list[dict[str, Any]]:
    """Map OCR line boxes from `src` pixels to `dst` screenshot pixels with center (cx, cy)."""
    sx = (dst_w / float(src_w)) if src_w > 0 else 1.0
    sy = (dst_h / float(src_h)) if src_h > 0 else 1.0
    out: list[dict[str, Any]] = []
    for ln in lines:
        x = int(ln.get("x", 0))
        y = int(ln.get("y", 0))
        w = max(1, int(ln.get("w", 1)))
        h = max(1, int(ln.get("h", 1)))
        mx = int(round(x * sx))
        my = int(round(y * sy))
        mw = max(1, int(round(w * sx)))
        mh = max(1, int(round(h * sy)))
        out.append({
            "text": str(ln.get("text") or ""),
            "x": int(round((x + w / 2.0) * sx)),
            "y": int(round((y + h / 2.0) * sy)),
            "w": mw,
            "h": mh,
            "left": mx,
            "top": my,
        })
    return out


class WinVisionWorker:
    """Thread-safe wrapper around the persistent PowerShell OCR + UIA worker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._script_path: Path | None = None
        self._closed = False

    def _ensure_started(self) -> subprocess.Popen[str]:
        if sys.platform != "win32":
            raise RuntimeError("WinVisionWorker is Windows-only")
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        if self._script_path is None or not self._script_path.is_file():
            fd, path_str = tempfile.mkstemp(prefix="freefall_vision_", suffix=".ps1")
            os.close(fd)
            Path(path_str).write_text(_WORKER_PS1, encoding="utf-8")
            self._script_path = Path(path_str)
        self._proc = subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(self._script_path),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return self._proc

    def _call(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                return {"ok": False, "error": "vision worker closed"}
            for attempt in range(2):
                try:
                    proc = self._ensure_started()
                    assert proc.stdin is not None and proc.stdout is not None
                    proc.stdin.write(json.dumps(payload) + "\n")
                    proc.stdin.flush()
                    raw = proc.stdout.readline()
                    if not raw:
                        raise RuntimeError("vision worker closed stdout")
                    data = json.loads(raw)
                    if isinstance(data, dict):
                        return data
                    return {"ok": False, "error": "invalid worker response"}
                except Exception as exc:
                    self._kill_proc()
                    if attempt == 1:
                        return {"ok": False, "error": str(exc)}
            return {"ok": False, "error": "vision worker failed"}

    def _kill_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.5)
            except Exception:
                pass

    def warm(self) -> bool:
        """Start the worker early so the first OCR / focus call is instantaneous."""
        if sys.platform != "win32":
            return False
        resp = self._call({"cmd": "ping"})
        return bool(resp.get("ok"))

    def warm_async(self) -> None:
        if sys.platform != "win32":
            return
        t = threading.Thread(target=self.warm, name="freefall-vision-warm", daemon=True)
        t.start()

    def ocr_image_file(self, image_path: str) -> dict[str, Any]:
        return self._call({"cmd": "ocr", "path": image_path})

    def focused_element(self) -> dict[str, Any]:
        return self._call({"cmd": "focus"})

    def close(self) -> None:
        with self._lock:
            self._closed = True
            proc = self._proc
            if proc is not None and proc.poll() is None and proc.stdin is not None:
                try:
                    proc.stdin.write('{"cmd":"quit"}\n')
                    proc.stdin.flush()
                    proc.wait(timeout=1.5)
                except Exception:
                    pass
            self._kill_proc()
            if self._script_path is not None:
                try:
                    self._script_path.unlink(missing_ok=True)
                except Exception:
                    pass
                self._script_path = None
