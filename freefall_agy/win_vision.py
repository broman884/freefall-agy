"""Warm persistent Windows Vision worker: DPI-aware UIA tree + local OCR + FocusedElement.

Uses built-in Windows 10/11 APIs (`Windows.Media.Ocr` and compiled C#
`UIAutomationClient` BFS walker) inside a single long-lived PowerShell
subprocess communicating via NDJSON lines.
- Zero extra Python dependencies, zero network calls, zero API keys.
- Enables Per-Monitor DPI Awareness at startup so UIA rects match physical pixels.
- Supports single-IPC combined `vision` calls (UIA interactive elements + OCR + focus).
- Cold start (~350 ms) is paid once (and can be pre-warmed in background).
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
#   {"cmd":"vision","path":"...","hwnd":123,"max_nodes":120,"max_ms":700}
#   {"cmd":"uia","hwnd":123,"max_nodes":120,"max_ms":700}
#   {"cmd":"ocr","path":"..."}
#   {"cmd":"focus"}
#   {"cmd":"ping"}
#   {"cmd":"quit"}
# Writes exactly one JSON line per command on stdout.
_WORKER_PS1 = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

# CRITICAL: Set Per-Monitor DPI Awareness BEFORE touching UIAutomationClient
# so BoundingRectangle reports physical pixels instead of virtualized DPI pixels.
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class FreefallDpiNative {
    [DllImport("shcore.dll")]
    public static extern int SetProcessDpiAwareness(int value);
    [DllImport("user32.dll")]
    public static extern bool SetProcessDPIAware();
}
"@
try {
    $null = [FreefallDpiNative]::SetProcessDpiAwareness(2)
} catch {
    try { $null = [FreefallDpiNative]::SetProcessDPIAware() } catch {}
}

Add-Type -AssemblyName System.Runtime.WindowsRuntime
Add-Type -AssemblyName WindowsBase, UIAutomationClient, UIAutomationTypes
Add-Type -ReferencedAssemblies WindowsBase, UIAutomationClient, UIAutomationTypes -TypeDefinition @"
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Automation;

public static class UiaFastWalker {
    public class Node {
        public string role;
        public string name;
        public string auto_id;
        public int x;
        public int y;
        public int w;
        public int h;
        public bool is_password;
        public bool is_enabled;
    }

    private static int _inFlight = 0;

    private static readonly Condition InteractiveCond = new AndCondition(
        new PropertyCondition(AutomationElement.IsOffscreenProperty, false),
        new OrCondition(
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Edit),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Document),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.ComboBox),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.CheckBox),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.RadioButton),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Hyperlink),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.MenuItem),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.TabItem),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.ListItem),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.TreeItem),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Slider),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.SplitButton),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.DataItem)
        )
    );

    private static string CleanLabel(string s, int maxLen) {
        if (string.IsNullOrEmpty(s)) return "";
        string c = s.Replace('\r', ' ').Replace('\n', ' ').Replace('\t', ' ').Trim();
        return c.Length > maxLen ? c.Substring(0, maxLen) : c;
    }

    public static Task<List<Node>> StartWalk(long hwndVal, int maxNodes) {
        if (hwndVal <= 0 || maxNodes <= 0) return Task.FromResult(new List<Node>());
        if (Interlocked.CompareExchange(ref _inFlight, 1, 0) != 0) {
            return Task.FromResult(new List<Node>());
        }
        return Task.Run(() => {
            var list = new List<Node>();
            try {
                AutomationElement root;
                try {
                    root = AutomationElement.FromHandle(new IntPtr(hwndVal));
                } catch {
                    return list;
                }
                if (root == null) return list;

                var cacheReq = new CacheRequest();
                cacheReq.TreeScope = TreeScope.Element;
                cacheReq.Add(AutomationElement.ControlTypeProperty);
                cacheReq.Add(AutomationElement.NameProperty);
                cacheReq.Add(AutomationElement.HelpTextProperty);
                cacheReq.Add(AutomationElement.AutomationIdProperty);
                cacheReq.Add(AutomationElement.BoundingRectangleProperty);
                cacheReq.Add(AutomationElement.IsPasswordProperty);
                cacheReq.Add(AutomationElement.IsEnabledProperty);

                AutomationElementCollection found = null;
                using (cacheReq.Activate()) {
                    try {
                        found = root.FindAll(TreeScope.Descendants, InteractiveCond);
                    } catch {
                        return list;
                    }
                }
                if (found == null) return list;

                for (int i = 0; i < found.Count && list.Count < maxNodes; i++) {
                    try {
                        var el = found[i];
                        Rect r = Rect.Empty;
                        try { r = el.Cached.BoundingRectangle; } catch {}
                        if (r.IsEmpty
                            || double.IsInfinity(r.X) || double.IsInfinity(r.Y)
                            || double.IsInfinity(r.Width) || double.IsInfinity(r.Height)
                            || double.IsNaN(r.X) || double.IsNaN(r.Y)
                            || double.IsNaN(r.Width) || double.IsNaN(r.Height)
                            || r.Width < 4 || r.Height < 4) {
                            continue;
                        }
                        var ct = el.Cached.ControlType;
                        int ctId = ct != null ? ct.Id : 0;
                        string autoId = "";
                        try { autoId = CleanLabel(el.Cached.AutomationId, 40); } catch {}
                        if (ctId == ControlType.Document.Id && string.Equals(autoId, "RootWebArea", StringComparison.OrdinalIgnoreCase)) {
                            continue;
                        }
                        bool isTextSurface = (ctId == ControlType.Edit.Id || ctId == ControlType.Document.Id);
                        if (!isTextSurface && r.Width > 1800 && r.Height > 950) {
                            continue;
                        }
                        string name = "";
                        string help = "";
                        try { name = CleanLabel(el.Cached.Name, 80); } catch {}
                        try { help = CleanLabel(el.Cached.HelpText, 80); } catch {}
                        string label = name.Length > 0 ? name : (help.Length > 0 ? help : autoId);
                        bool keepUnlabeled = (ctId == ControlType.Button.Id
                            || ctId == ControlType.SplitButton.Id
                            || ctId == ControlType.Edit.Id
                            || ctId == ControlType.Document.Id);
                        if (label.Length == 0 && !keepUnlabeled) continue;

                        bool isPw = false;
                        bool isEn = true;
                        try { isPw = el.Cached.IsPassword; } catch {}
                        try { isEn = el.Cached.IsEnabled; } catch {}
                        list.Add(new Node {
                            role = ct != null ? ct.ProgrammaticName : "",
                            name = label,
                            auto_id = autoId,
                            x = (int)Math.Round(r.X),
                            y = (int)Math.Round(r.Y),
                            w = (int)Math.Round(r.Width),
                            h = (int)Math.Round(r.Height),
                            is_password = isPw,
                            is_enabled = isEn
                        });
                    } catch {}
                }
            } finally {
                Interlocked.Exchange(ref _inFlight, 0);
            }
            return list;
        });
    }

    public static List<Node> FinishWalk(Task<List<Node>> task, int waitMs) {
        if (task == null) return new List<Node>();
        try {
            if (task.Wait(Math.Max(10, waitMs))) return task.Result;
        } catch {}
        return new List<Node>();
    }

    public static List<Node> WalkHwnd(long hwndVal, int maxNodes, int maxMs) {
        return FinishWalk(StartWalk(hwndVal, maxNodes), Math.Max(100, maxMs));
    }
}
"@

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

function Run-Uia([long]$hwnd, [int]$maxNodes, [int]$maxMs) {
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    if ($hwnd -le 0) {
        return @{ ok = $true; elements = @(); uia_ms = 0 }
    }
    try {
        $nodes = [UiaFastWalker]::WalkHwnd($hwnd, $maxNodes, $maxMs)
        $sw.Stop()
        $out = New-Object System.Collections.ArrayList
        foreach ($n in @($nodes)) {
            [void]$out.Add(@{
                role = [string]$n.role
                name = [string]$n.name
                auto_id = [string]$n.auto_id
                x = [int]$n.x
                y = [int]$n.y
                w = [int]$n.w
                h = [int]$n.h
                is_password = [bool]$n.is_password
                is_enabled = [bool]$n.is_enabled
            })
        }
        return @{ ok = $true; elements = @($out); uia_ms = [int]$sw.ElapsedMilliseconds }
    } catch {
        $sw.Stop()
        return @{ ok = $false; error = $_.Exception.Message; elements = @(); uia_ms = [int]$sw.ElapsedMilliseconds }
    }
}

function Run-Ocr([string]$path) {
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    if ($null -eq $ocrEngine) {
        $sw.Stop()
        return @{ ok = $false; error = 'Windows OCR engine unavailable for current user language'; lines = @(); ocr_ms = 0 }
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
        $sw.Stop()
        return @{
            ok = $true
            lines = @($outLines)
            focus = (Get-FocusInfo)
            ocr_ms = [int]$sw.ElapsedMilliseconds
        }
    } catch {
        $sw.Stop()
        return @{ ok = $false; error = $_.Exception.Message; lines = @(); ocr_ms = [int]$sw.ElapsedMilliseconds }
    } finally {
        if ($null -ne $stream) { $stream.Dispose() }
    }
}

function Run-Vision([string]$path, [long]$hwnd, [int]$maxNodes, [int]$maxMs) {
    # Overlap single-IPC UIA FindAll with OCR in parallel so UIA latency hides behind OCR.
    $uiaTask = $null
    $uiaSw = $null
    $uiaError = $null
    if ($hwnd -gt 0) {
        try {
            $uiaSw = [System.Diagnostics.Stopwatch]::StartNew()
            $uiaTask = [UiaFastWalker]::StartWalk($hwnd, $maxNodes)
        } catch {
            $uiaError = $_.Exception.Message
        }
    }

    $lines = @()
    $ocrMs = 0
    $ocrOk = $true
    $ocrError = $null
    $focus = $null
    if ($path) {
        $o = Run-Ocr $path
        $lines = @($o.lines)
        $ocrMs = [int]$o.ocr_ms
        $ocrOk = [bool]$o.ok
        if ($o.focus) { $focus = $o.focus }
        if (-not $o.ok) { $ocrError = [string]$o.error }
    } else {
        $focus = Get-FocusInfo
    }

    $outEls = New-Object System.Collections.ArrayList
    $uiaMs = 0
    if ($null -ne $uiaTask) {
        try {
            $rem = [Math]::Max(80, $maxMs - [int]$uiaSw.ElapsedMilliseconds)
            $nodes = [UiaFastWalker]::FinishWalk($uiaTask, $rem)
            $uiaSw.Stop()
            $uiaMs = [int]$uiaSw.ElapsedMilliseconds
            foreach ($n in @($nodes)) {
                [void]$outEls.Add(@{
                    role = [string]$n.role
                    name = [string]$n.name
                    auto_id = [string]$n.auto_id
                    x = [int]$n.x
                    y = [int]$n.y
                    w = [int]$n.w
                    h = [int]$n.h
                    is_password = [bool]$n.is_password
                    is_enabled = [bool]$n.is_enabled
                })
            }
        } catch {
            if ($null -ne $uiaSw) { $uiaSw.Stop(); $uiaMs = [int]$uiaSw.ElapsedMilliseconds }
            $uiaError = $_.Exception.Message
        }
    } elseif ($null -ne $uiaSw) {
        $uiaSw.Stop()
        $uiaMs = [int]$uiaSw.ElapsedMilliseconds
    }

    return @{
        ok = $ocrOk
        elements = @($outEls)
        lines = @($lines)
        focus = $focus
        uia_ms = $uiaMs
        ocr_ms = $ocrMs
        error = $ocrError
        uia_error = $uiaError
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
            'vision' {
                $mn = if ($req.max_nodes) { [int]$req.max_nodes } else { 120 }
                $mm = if ($req.max_ms) { [int]$req.max_ms } else { 700 }
                $hw = if ($req.hwnd) { [long]$req.hwnd } else { 0 }
                $pt = if ($req.path) { [string]$req.path } else { '' }
                $resp = Run-Vision $pt $hw $mn $mm
            }
            'uia' {
                $mn = if ($req.max_nodes) { [int]$req.max_nodes } else { 120 }
                $mm = if ($req.max_ms) { [int]$req.max_ms } else { 700 }
                $hw = if ($req.hwnd) { [long]$req.hwnd } else { 0 }
                $resp = Run-Uia $hw $mn $mm
            }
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

    def uia_tree(self, hwnd: int, *, max_nodes: int = 120, max_ms: int = 700) -> dict[str, Any]:
        return self._call({"cmd": "uia", "hwnd": int(hwnd), "max_nodes": int(max_nodes), "max_ms": int(max_ms)})

    def scan_fused(
        self,
        image_path: str,
        hwnd: int,
        *,
        max_nodes: int = 120,
        max_ms: int = 700,
    ) -> dict[str, Any]:
        return self._call({
            "cmd": "vision",
            "path": image_path,
            "hwnd": int(hwnd),
            "max_nodes": int(max_nodes),
            "max_ms": int(max_ms),
        })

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
