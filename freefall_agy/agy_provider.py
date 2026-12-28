"""Antigravity CLI (`agy`) provider adapter for Freefall.

Follows the same security boundary as Freefall's built-in `chatgpt:` provider
(`freefall.providers.chatgpt`):
- Only invokes the official `agy` CLI executable (`FREEFALL_AGY_BIN`,
  `%LOCALAPPDATA%\\agy\\bin\\agy.exe`, or absolute PATH lookup).
- Never reads, copies, inspects, or forwards Antigravity credentials or tokens.
- Uses a trimmed environment (no third-party API keys leaked to the subprocess).
- Runs `agy` non-interactively with `--print --output-format text
  --disable-slash-commands --sandbox` in a temporary directory holding only the
  current screenshot JPEG(s), cleaned up immediately after each turn.
- Yields text chunks as soon as stdout lines arrive so Freefall's LineParser
  and SafetyGate process every command line through the exact same path as
  built-in providers.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import AsyncIterator, Callable, Sequence

from freefall.providers.base import Frame, Message, ProviderError, StreamTiming, ToolSpec

_SIGN_IN_HINT = (
    "Antigravity CLI (agy) is not signed in. Open a terminal and run `agy` once "
    "to sign in with your Google account, then try again."
)

_DEFAULT_TIMEOUT_S = 120.0
_MAX_CLI_PROMPT_CHARS = 8000
_STREAM_LIMIT_BYTES = 4 * 1024 * 1024
_UNAUTH_MARKERS = (
    "please sign in",
    "not signed in",
    "authentication required",
    "waiting for authentication",
    "paste the authorization code",
)
_STRIP_ENV_PARTS = ("_API_KEY", "_TOKEN", "_SECRET")
_KEEP_ENV_EXACT = {"SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "HOME", "HOMEDRIVE", "HOMEPATH", "USERNAME", "COMSPEC", "NUMBER_OF_PROCESSORS"}


def _looks_unauthenticated(text: str) -> bool:
    lower = (text or "").lower()
    return any(marker in lower for marker in _UNAUTH_MARKERS)


def find_agy_bin(explicit: str | None = None) -> str | None:
    """Locate `agy.exe` safely without searching relative/empty PATH entries."""
    candidate = explicit or os.environ.get("FREEFALL_AGY_BIN")
    if candidate:
        p = Path(candidate)
        if p.is_absolute() and p.is_file():
            return str(p)
        return None

    local_appdata = os.environ.get("LOCALAPPDATA", "")
    if local_appdata:
        default_win = Path(local_appdata) / "agy" / "bin" / "agy.exe"
        if default_win.is_file():
            return str(default_win)

    home = Path.home()
    for rel in (".local/bin/agy", ".local/bin/agy.exe", "AppData/Local/agy/bin/agy.exe"):
        p = home / rel
        if p.is_file():
            return str(p)

    # Safe PATH lookup: absolute directories only
    raw_path = os.environ.get("PATH", "")
    for entry in raw_path.split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        found = shutil.which("agy", path=entry)
        if found and os.path.isabs(found):
            return found
    return None


def trimmed_env() -> dict[str, str]:
    """Minimal environment for running `agy`, dropping unrelated API keys."""
    out: dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if ku in _KEEP_ENV_EXACT:
            out[k] = v
            continue
        if any(part in ku for part in _STRIP_ENV_PARTS):
            continue
        out[k] = v
    return out


def check_agy_status(agy_bin: str | None = None, timeout_s: float = 10.0) -> dict[str, object]:
    """Check whether `agy` is installed and signed in using `agy models`."""
    binary = find_agy_bin(agy_bin)
    if not binary:
        return {
            "installed": False,
            "signed_in": False,
            "binary": None,
            "message": "agy CLI not found. Install Antigravity CLI or set FREEFALL_AGY_BIN.",
        }
    try:
        proc = subprocess.run(
            [binary, "models"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=trimmed_env(),
            cwd=str(Path.home()),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return {
            "installed": True,
            "signed_in": False,
            "binary": binary,
            "message": "Timed out checking `agy models`.",
        }
    except OSError as exc:
        return {
            "installed": True,
            "signed_in": False,
            "binary": binary,
            "message": f"Failed to run agy CLI: {exc}",
        }

    combined = (proc.stdout + "\n" + proc.stderr).strip()
    lower = combined.lower()
    if _looks_unauthenticated(combined) or ("login" in lower and proc.returncode != 0):
        return {
            "installed": True,
            "signed_in": False,
            "binary": binary,
            "message": _SIGN_IN_HINT,
        }
    if proc.returncode != 0:
        return {
            "installed": True,
            "signed_in": False,
            "binary": binary,
            "message": f"`agy models` exited with {proc.returncode}.",
        }
    return {
        "installed": True,
        "signed_in": True,
        "binary": binary,
        "message": "Signed in and ready.",
    }


def _build_prompt(messages: Sequence[Message], image_paths: Sequence[str]) -> str:
    """Flatten Freefall chat messages and staged frame references into one prompt."""
    parts: list[str] = [
        "You are the planner inside Freefall, controlling a desktop through Freefall's line command grammar.",
        "Output ONLY executable Freefall command lines, one per line (for example: click 412 230, double 412 230, "
        'drag 100 100 300 300, scroll 400 300 0 -5, type "hello", press ctrl+t, wait 250, done "summary").',
        "Do NOT execute shell commands, edit files, or output markdown fences or explanations.",
    ]
    if image_paths:
        listed = ", ".join(image_paths)
        parts.append(
            f"The current screenshot frame(s) are saved at: {listed}. "
            "Inspect the latest screenshot before choosing coordinates (in screenshot pixels)."
        )
    parts.append("")
    for msg in messages:
        role = msg.role.upper()
        parts.append(f"[{role}]\n{msg.content}\n")
    parts.append("[ASSISTANT]\nOutput the next command line(s) now:")
    return "\n".join(parts)


class AgyProvider:
    """Freefall Provider adapter backed by the official `agy` CLI."""

    supports_images = True
    supports_audio_in = False

    def __init__(
        self,
        model: str = "",
        config: object | None = None,
        *,
        agy_bin: str | None = None,
        timeout_s: float = _DEFAULT_TIMEOUT_S,
        effort: str | None = None,
        runner: Callable[..., subprocess.Popen] | None = None,
    ) -> None:
        self.model = model.strip()
        self.name = f"agy:{self.model}" if self.model else "agy:"
        self.config = config
        self._agy_bin = agy_bin
        self.timeout_s = timeout_s
        self.effort = effort or os.environ.get("FREEFALL_AGY_EFFORT", "").strip() or None
        self._runner = runner
        self.timing: StreamTiming | None = None

    def _command(self, binary: str, prompt: str, img_dir: str | None) -> list[str]:
        cmd = [
            binary,
            "--output-format",
            "text",
            "--disable-slash-commands",
            "--sandbox",
            "--mode",
            "plan",
        ]
        if self.model:
            cmd.extend(["--model", self.model])
        if self.effort:
            cmd.extend(["--effort", self.effort])
        if img_dir:
            cmd.extend(["--add-dir", img_dir])
        cmd.extend(["--print", prompt])
        return cmd

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        del tools, max_tokens  # agy text mode returns Freefall command lines directly
        self.timing = StreamTiming()

        binary = find_agy_bin(self._agy_bin)
        if not binary:
            raise ProviderError(
                "Antigravity CLI (agy) was not found. Install it or set FREEFALL_AGY_BIN."
            )

        with tempfile.TemporaryDirectory(prefix="freefall-agy-", ignore_cleanup_errors=True) as tmp_dir:
            image_paths: list[str] = []
            for idx, frame in enumerate(images[-3:], start=1):
                fname = f"frame_{idx:02d}.jpg"
                fpath = Path(tmp_dir) / fname
                fpath.write_bytes(frame.jpeg)
                image_paths.append(str(fpath))

            prompt = _build_prompt(messages, image_paths)
            spilled_prompt = False
            if len(prompt) > _MAX_CLI_PROMPT_CHARS or prompt.lstrip().startswith("-"):
                prompt_path = Path(tmp_dir) / "prompt.txt"
                prompt_path.write_text(prompt, encoding="utf-8")
                cli_prompt = (
                    f"Read the full instructions from {prompt_path} "
                    "and output ONLY the Freefall command lines."
                )
                spilled_prompt = True
            else:
                cli_prompt = prompt

            add_dir = tmp_dir if (image_paths or spilled_prompt) else None
            cmd = self._command(binary, cli_prompt, add_dir)
            self.timing.mark_headers()

            if self._runner is not None:
                # Synchronous test runner hook
                proc = self._runner(cmd, cwd=tmp_dir, env=trimmed_env())
                out, err = proc.communicate(timeout=self.timeout_s)
                if isinstance(out, bytes):
                    out = out.decode("utf-8", errors="replace")
                if isinstance(err, bytes):
                    err = err.decode("utf-8", errors="replace")
                combined = (out or "") + ("\n" + err if err else "")
                if _looks_unauthenticated(combined):
                    raise ProviderError(_SIGN_IN_HINT)
                if proc.returncode != 0:
                    raise ProviderError(f"agy exited with {proc.returncode}: {(err or '').strip()[:300]}")
                for line in (out or "").splitlines(keepends=True):
                    if line.strip():
                        self.timing.mark_token()
                    yield line
                self.timing.mark_done()
                return

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_STREAM_LIMIT_BYTES,
                cwd=tmp_dir,
                env=trimmed_env(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

            stderr_chunks: list[bytes] = []
            stderr_tail = ""
            auth_failed = False

            async def _drain_stderr() -> None:
                nonlocal auth_failed, stderr_tail
                assert proc.stderr is not None
                while True:
                    chunk = await proc.stderr.read(4096)
                    if not chunk:
                        break
                    stderr_chunks.append(chunk)
                    decoded = chunk.decode("utf-8", errors="replace")
                    stderr_tail = (stderr_tail + decoded)[-2048:]
                    if _looks_unauthenticated(stderr_tail):
                        auth_failed = True
                        if proc.returncode is None:
                            try:
                                proc.kill()
                            except ProcessLookupError:
                                pass
                        break

            stderr_task = asyncio.create_task(_drain_stderr())
            saw_text = False
            rc: int | None = None
            try:
                assert proc.stdout is not None
                async with asyncio.timeout(self.timeout_s):
                    while True:
                        raw_line = await proc.stdout.readline()
                        if not raw_line:
                            break
                        line = raw_line.decode("utf-8", errors="replace")
                        if _looks_unauthenticated(line):
                            auth_failed = True
                            if proc.returncode is None:
                                try:
                                    proc.kill()
                                except ProcessLookupError:
                                    pass
                            raise ProviderError(_SIGN_IN_HINT)
                        if line.strip():
                            saw_text = True
                            self.timing.mark_token()
                        yield line
                    rc = await proc.wait()
            except TimeoutError as exc:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                raise ProviderError(f"agy timed out after {self.timeout_s:.0f}s") from exc
            finally:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                try:
                    await proc.wait()
                except Exception:
                    pass
                await asyncio.gather(stderr_task, return_exceptions=True)

            err_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
            if auth_failed or _looks_unauthenticated(err_text):
                raise ProviderError(_SIGN_IN_HINT)
            if rc != 0:
                detail = err_text[:300] or f"exit code {rc}"
                raise ProviderError(f"agy failed: {detail}")
            if not saw_text and err_text:
                raise ProviderError(f"agy returned no output: {err_text[:300]}")
            self.timing.mark_done()


def create(model: str = "", config: object | None = None) -> AgyProvider:
    """Freefall provider factory (`agy:` or `agy:<model>`)."""
    return AgyProvider(model=model, config=config)


def register_with_freefall() -> None:
    """Register `agy` / `antigravity` in Freefall's runtime provider table.

    Idempotent and does not modify any file in `C:\\Program Files\\Freefall`.
    """
    import importlib
    import sys
    import freefall.cli as ff_cli
    import freefall.providers as ff_providers
    from freefall.config import split_spec

    mod_key = "freefall.providers.agy_cli"
    sys.modules[mod_key] = sys.modules[__name__]
    ff_providers.VENDORS["agy"] = "agy_cli"
    ff_providers.VENDORS["antigravity"] = "agy_cli"

    # Patch spec_problem once so `agy:` (default model) is accepted like `chatgpt:`.
    if not getattr(ff_providers.spec_problem, "_freefall_agy_patched", False):
        orig_spec_problem = ff_providers.spec_problem

        def _patched_spec_problem(spec: str) -> str | None:
            vendor, _model = split_spec(spec)
            if vendor in ("agy", "antigravity"):
                return None
            return orig_spec_problem(spec)

        _patched_spec_problem._freefall_agy_patched = True  # type: ignore[attr-defined]
        ff_providers.spec_problem = _patched_spec_problem

    # Patch cli._key_vendor once so `serve` and `Session.require_key` treat `agy:` as keyless.
    if not getattr(ff_cli._key_vendor, "_freefall_agy_patched", False):
        orig_key_vendor = ff_cli._key_vendor

        def _patched_key_vendor(spec: str) -> str | None:
            vendor, rest = split_spec(spec)
            if vendor in ("agy", "antigravity"):
                return None
            if vendor == "structured":
                return _patched_key_vendor(rest)
            return orig_key_vendor(spec)

        _patched_key_vendor._freefall_agy_patched = True  # type: ignore[attr-defined]
        ff_cli._key_vendor = _patched_key_vendor

    importlib.invalidate_caches()
