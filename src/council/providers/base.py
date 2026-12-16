"""Abstract base provider, process execution bridge, and JSON extraction utilities."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import os
import re
import signal
import subprocess
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from council.config import SeatConfig
from council.schemas import (
    Ballot,
    ImplementationBlueprint,
    InitialProposal,
    ProbeAuditResult,
    QAVerdict,
    TokenUsage,
)

HeartbeatCallback = Callable[[str, str], Awaitable[None] | None]

_FENCED_JSON_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.DOTALL)
_BLOCKERS_HEADING_RE = re.compile(
    r"(?:^|\n)#{1,6}\s*(?:unverified[_\s-]*blockers|未核实阻碍|未验证阻碍)\s*\n(.*?)(?=\n#{1,6}\s|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_EMPTY_BLOCKER_SENTINELS = {
    "",
    "none",
    "n/a",
    "na",
    "nil",
    "null",
    "无",
    "暂无",
    "没有",
    "无未核实阻碍",
}


class ProviderError(RuntimeError):
    """Raised when a seat provider invocation fails irrecoverably."""


@dataclass(slots=True)
class ProcessResult:
    """Fallback result container mirroring council.process_utils.ProcessResult."""

    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    elapsed_sec: float


async def _invoke_line_callback(
    callback: Callable[[str], Any] | None,
    line: str,
) -> None:
    if callback is None:
        return
    result = callback(line)
    if inspect.isawaitable(result):
        await result


async def _terminate_fallback_process(proc: asyncio.subprocess.Process) -> None:
    """Best-effort cross-platform process tree termination for fallback runner."""
    if proc.returncode is not None:
        return
    if os.name == "nt":
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/T",
                "/F",
                "/PID",
                str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=5.0)
        except Exception:
            pass
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except Exception:
            try:
                proc.terminate()
            except ProcessLookupError:
                return
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass


async def _run_process_fallback(
    argv: Sequence[str],
    cwd: Path | None = None,
    timeout_sec: float = 300.0,
    env: Mapping[str, str] | None = None,
    on_stdout_line: Callable[[str], Any] | None = None,
    on_stderr_line: Callable[[str], Any] | None = None,
) -> ProcessResult:
    """Async subprocess fallback used only when council.process_utils is unavailable."""
    start = time.monotonic()
    merged_env: dict[str, str] | None = None
    if env is not None:
        merged_env = dict(os.environ)
        merged_env.update(env)

    kwargs: dict[str, Any] = {
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "cwd": str(cwd) if cwd is not None else None,
        "env": merged_env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True

    proc = await asyncio.create_subprocess_exec(*argv, **kwargs)
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    async def _drain(
        stream: asyncio.StreamReader | None,
        bucket: list[str],
        callback: Callable[[str], Any] | None,
    ) -> None:
        if stream is None:
            return
        while True:
            raw = await stream.readline()
            if not raw:
                break
            text = raw.decode("utf-8", errors="replace")
            bucket.append(text)
            await _invoke_line_callback(callback, text.rstrip("\r\n"))

    stdout_task = asyncio.create_task(_drain(proc.stdout, stdout_chunks, on_stdout_line))
    stderr_task = asyncio.create_task(_drain(proc.stderr, stderr_chunks, on_stderr_line))

    timed_out = False
    try:
        await asyncio.wait_for(
            asyncio.gather(proc.wait(), stdout_task, stderr_task),
            timeout=timeout_sec,
        )
    except asyncio.TimeoutError:
        timed_out = True
        await _terminate_fallback_process(proc)
        await asyncio.gather(proc.wait(), stdout_task, stderr_task, return_exceptions=True)
    except asyncio.CancelledError:
        await _terminate_fallback_process(proc)
        await asyncio.gather(proc.wait(), stdout_task, stderr_task, return_exceptions=True)
        raise

    elapsed = time.monotonic() - start
    exit_code = proc.returncode if proc.returncode is not None else -1
    return ProcessResult(
        exit_code=exit_code,
        stdout="".join(stdout_chunks),
        stderr="".join(stderr_chunks),
        timed_out=timed_out,
        elapsed_sec=elapsed,
    )


async def _run_process(
    argv: Sequence[str],
    cwd: Path | None = None,
    timeout_sec: float = 300.0,
    env: Mapping[str, str] | None = None,
    on_stdout_line: Callable[[str], Any] | None = None,
    on_stderr_line: Callable[[str], Any] | None = None,
    *,
    idle_timeout_sec: float | None = None,
) -> Any:
    """Run a managed subprocess via council.process_utils when available, else fallback."""
    run_managed: Callable[..., Awaitable[Any]] | None = None
    try:
        proc_mod = importlib.import_module("council.process_utils")
        candidate = getattr(proc_mod, "run_managed_process", None)
        if callable(candidate):
            run_managed = candidate
    except ImportError:
        run_managed = None

    merged_env: dict[str, str] | None = None
    if env is not None:
        merged_env = dict(os.environ)
        merged_env.update(env)

    if run_managed is not None:
        kwargs: dict[str, Any] = {
            "cwd": cwd,
            "timeout_sec": timeout_sec,
            "env": merged_env,
            "on_stdout_line": on_stdout_line,
            "on_stderr_line": on_stderr_line,
        }
        try:
            sig = inspect.signature(run_managed)
            if "idle_timeout_sec" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                kwargs["idle_timeout_sec"] = idle_timeout_sec
        except (TypeError, ValueError):
            pass
        return await run_managed(argv, **kwargs)

    return await _run_process_fallback(
        argv,
        cwd=cwd,
        timeout_sec=timeout_sec,
        env=merged_env,
        on_stdout_line=on_stdout_line,
        on_stderr_line=on_stderr_line,
    )


def extract_json_object(text: str) -> Any:
    """Extract a JSON value from raw JSON, markdown code fences, or mixed prose."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Cannot extract JSON from empty text")

    cleaned = text.strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    # Prefer markdown fenced code blocks (preferring blocks explicitly tagged json)
    fenced_matches = list(_FENCED_JSON_RE.finditer(text))
    tagged_first = sorted(
        fenced_matches,
        key=lambda m: 0 if m.group(0).lower().startswith("```json") else 1,
    )
    for match in tagged_first:
        candidate = match.group(1).strip()
        if not candidate:
            continue
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue

    # Fall back to scanning for the first decodable JSON object or array
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch not in "{[":
            continue
        try:
            obj, _ = decoder.raw_decode(text, idx)
            return obj
        except json.JSONDecodeError:
            continue

    snippet = cleaned[:200].replace("\n", " ")
    raise ValueError(f"No valid JSON found in response: {snippet!r}")


def extract_json_dict(text: str) -> dict[str, Any]:
    """Extract a JSON object (dict) from raw JSON, fenced JSON, or mixed prose."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Cannot extract JSON object from empty text")

    try:
        parsed = extract_json_object(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass

    # Specifically scan for JSON objects in case a list appeared earlier in prose
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text, idx)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue

    snippet = text.strip()[:200].replace("\n", " ")
    raise ValueError(f"Expected a JSON object (dict) in response: {snippet!r}")


def build_proposal_prompt(question: str, workspace_dir: Path) -> str:
    """Build the Stage 1 blind independent architecture proposal prompt."""
    return (
        "You are an independent council architect participating in Stage 1 (blind proposal).\n"
        f"Target workspace (read-only): {workspace_dir}\n\n"
        "Architecture question:\n"
        f"{question}\n\n"
        "Instructions:\n"
        "1. Inspect relevant repository files read-only as needed; do not modify workspace files.\n"
        "2. Present a concrete, self-contained technical proposal with clear trade-offs and risks.\n"
        "3. Include a final section titled `## Unverified Blockers` listing any missing files, "
        "unconfirmed versions, or unverified environmental assumptions (write `None` if none).\n"
    )


def parse_proposal_response(
    raw_text: str,
    structured: Any = None,
) -> tuple[str, list[str]]:
    """Extract proposal markdown content and optional unverified_blockers list."""
    if isinstance(structured, dict):
        content = str(
            structured.get("content")
            or structured.get("proposal")
            or structured.get("response")
            or raw_text
        ).strip()
        raw_blockers = structured.get("unverified_blockers") or []
        blockers = [str(b).strip() for b in raw_blockers if str(b).strip()]
        return content, blockers

    text = raw_text.strip()
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict) and ("content" in obj or "proposal" in obj):
                content = str(obj.get("content") or obj.get("proposal") or "").strip()
                raw_blockers = obj.get("unverified_blockers") or []
                blockers = [str(b).strip() for b in raw_blockers if str(b).strip()]
                return content, blockers
        except json.JSONDecodeError:
            pass

    blockers: list[str] = []
    match = _BLOCKERS_HEADING_RE.search(text)
    if match:
        for line in match.group(1).splitlines():
            cleaned = re.sub(r"^\s*(?:[-*+]|\d+\.)\s*", "", line).strip()
            if cleaned.lower() not in _EMPTY_BLOCKER_SENTINELS:
                blockers.append(cleaned)
    return text, blockers


def normalize_probe_coder_payload(
    raw_text: str,
    structured: Any = None,
) -> dict[str, Any]:
    """Normalize probe coder output into a structured execution receipt dictionary."""
    if isinstance(structured, dict):
        data = dict(structured)
    else:
        try:
            data = extract_json_dict(raw_text)
        except ValueError:
            data = {
                "script_code": "",
                "command": "",
                "exit_code": 0,
                "stdout_text": raw_text.strip(),
                "metrics": {},
            }

    data.setdefault("script_code", "")
    data.setdefault("command", "")
    data.setdefault("exit_code", 0)
    data.setdefault("stdout_text", "")
    data.setdefault("metrics", {})
    return data


class SeatProvider(ABC):
    """Abstract base class for council seat execution providers."""

    def __init__(self, seat: SeatConfig) -> None:
        self.seat: SeatConfig = seat
        self.remote_session_id: str | None = None
        self.usage: TokenUsage = TokenUsage()

    async def _emit_heartbeat(
        self,
        cb: HeartbeatCallback | None,
        message: str,
    ) -> None:
        if cb is None:
            return
        cleaned = message.strip()
        if not cleaned:
            return
        result = cb(self.seat.seat_id, cleaned)
        if inspect.isawaitable(result):
            await result

    def _record_usage(self, delta: TokenUsage) -> TokenUsage:
        self.usage = self.usage.add(delta)
        return delta

    @abstractmethod
    async def generate_proposal(
        self,
        question: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> InitialProposal:
        """Generate an independent Stage 1 technical proposal."""

    @abstractmethod
    async def synthesize_draft(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[str, TokenUsage]:
        """Synthesize or revise a consensus draft document."""

    @abstractmethod
    async def submit_ballot(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[Ballot, TokenUsage]:
        """Submit a schema-validated four-state consensus ballot."""

    @abstractmethod
    async def audit_probe(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[ProbeAuditResult, TokenUsage]:
        """Perform static anti-cheat audit on an empirical probe script."""

    @abstractmethod
    async def run_probe_coder(
        self,
        prompt: str,
        sandbox_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[dict[str, Any], TokenUsage]:
        """Write and execute an empirical benchmark/probe script inside sandbox_dir."""

    async def compile_blueprint(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[ImplementationBlueprint, TokenUsage]:
        """Compile an ADR consensus document into a strict Stage 2 ImplementationBlueprint."""
        text, usage = await self.synthesize_draft(prompt, workspace_dir, heartbeat=heartbeat)
        blueprint = ImplementationBlueprint.model_validate(extract_json_dict(text))
        return blueprint, usage

    async def run_adversarial_qa(
        self,
        prompt: str,
        worktree_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
        *,
        use_remote_session: bool = False,
    ) -> tuple[QAVerdict, TokenUsage]:
        """Execute Stage 4 adversarial QA verification inside an isolated Git worktree."""
        _ = use_remote_session
        text, usage = await self.synthesize_draft(prompt, worktree_dir, heartbeat=heartbeat)
        verdict = QAVerdict.model_validate(extract_json_dict(text))
        return verdict, usage
