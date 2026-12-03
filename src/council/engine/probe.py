"""Isolated sandbox empirical probe runner (Guardrail 1: Neon execution + Sol anti-cheat audit)."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol, runtime_checkable

from council.config import SeatConfig
from council.schemas import (
    Ballot,
    CouncilEvent,
    InitialProposal,
    ProbeAuditResult,
    ProbeReceipt,
    ProbeRequest,
    TokenUsage,
)

HeartbeatCallback = Callable[[str, str], Awaitable[None] | None]
EventCallback = Callable[[CouncilEvent], Awaitable[None] | None]

EXCLUDED_SANDBOX_COPY_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        ".council",
        "__pycache__",
        "node_modules",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)


@runtime_checkable
class ProviderProtocol(Protocol):
    """Structural interface matching council.providers.base.SeatProvider."""

    seat: SeatConfig
    remote_session_id: str | None
    usage: TokenUsage

    async def generate_proposal(
        self,
        question: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> InitialProposal: ...

    async def synthesize_draft(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[str, TokenUsage]: ...

    async def submit_ballot(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[Ballot, TokenUsage]: ...

    async def audit_probe(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[ProbeAuditResult, TokenUsage]: ...

    async def run_probe_coder(
        self,
        prompt: str,
        sandbox_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[dict[str, Any], TokenUsage]: ...


def _handle_remove_readonly(func: Callable[..., Any], path: str, _exc: Any) -> None:
    """Clear read-only attributes on Windows before retrying unlink/rmdir."""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


async def _run_git_command(
    args: list[str],
    cwd: Path,
    timeout_sec: float = 30.0,
) -> tuple[int, str, str]:
    """Execute a git command asynchronously without blocking the event loop."""
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

    try:
        proc = await asyncio.create_subprocess_exec("git", *args, **kwargs)
    except FileNotFoundError:
        return (127, "", "git executable not found")

    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            await proc.wait()
        except OSError:
            pass
        return (124, "", f"git {' '.join(args)} timed out")

    return (
        proc.returncode if proc.returncode is not None else 1,
        stdout_b.decode("utf-8", errors="replace").strip(),
        stderr_b.decode("utf-8", errors="replace").strip(),
    )


async def _maybe_await(result: Any) -> Any:
    if inspect.isawaitable(result):
        return await result
    return result


def _copy_minimal_workspace(src: Path, dst: Path) -> None:
    """Copy workspace files into *dst*, excluding VCS, virtualenvs, caches, and council outputs."""

    def _ignore(_dir: str, names: list[str]) -> set[str]:
        ignored: set[str] = set()
        for name in names:
            if name in EXCLUDED_SANDBOX_COPY_NAMES:
                ignored.add(name)
            elif name.endswith((".db-wal", ".db-shm", ".pyc")):
                ignored.add(name)
        return ignored

    shutil.copytree(src, dst, ignore=_ignore, symlinks=False, ignore_dangling_symlinks=True)


def _build_probe_coder_prompt(
    probe_request: ProbeRequest,
    sandbox_dir: Path,
    *,
    retry_feedback: ProbeAuditResult | None = None,
    previous_script: str = "",
) -> str:
    """Construct the execution prompt for the probe coder (Gemini 4 Neon)."""
    target_files = ", ".join(probe_request.target_files) if probe_request.target_files else "(none specified)"
    metrics_list = ", ".join(probe_request.metrics_to_collect) if probe_request.metrics_to_collect else "(key quantitative metrics)"

    base = (
        "【隔离沙箱实测探针任务 / Isolated Sandbox Empirical Probe】\n"
        f"沙箱目录：{sandbox_dir}\n"
        f"探针标题：{probe_request.title}\n"
        f"待验证假设：{probe_request.hypothesis}\n"
        f"目标文件：{target_files}\n"
        f"验证方案：{probe_request.verification_plan}\n"
        f"需采集量化指标：{metrics_list}\n\n"
        "严格执行规范：\n"
        "1. 仅在当前隔离沙箱目录内编写并真实运行验证脚本，严禁修改沙箱外任何路径。\n"
        "2. 严禁硬编码假数据、严禁跳过被测逻辑分支、严禁静默吞掉异常伪造成功退出码。\n"
        "3. 返回包含 script_code, command, exit_code, stdout_text, metrics 的结构化 JSON 结果。\n"
    )

    if retry_feedback is not None:
        flags_text = ", ".join(retry_feedback.cheat_flags) if retry_feedback.cheat_flags else "unspecified_cheat"
        base += (
            "\n【GPT-6.2 Sol 反作弊督察打回重跑指令 — 必须真实重测】\n"
            f"上一版探针脚本已被判伪造/不真实（is_authentic=False）。\n"
            f"检出的作弊标记（cheat_flags）：{flags_text}\n"
            f"督察审计说明（audit_note）：{retry_feedback.audit_note}\n"
            "被驳回的旧脚本：\n"
            f"```\n{previous_script}\n```\n"
            "请彻底移除所有硬编码/快捷绕过逻辑，针对真实代码路径重新编写并真实运行一次测试。\n"
        )
    return base


def _build_probe_audit_prompt(
    probe_request: ProbeRequest,
    probe_output: dict[str, Any],
    attempt: int,
) -> str:
    """Construct the static anti-cheat audit prompt for GPT-6.2 Sol."""
    metrics_json = json.dumps(probe_output.get("metrics", {}), ensure_ascii=False, indent=2)
    return (
        f"【GPT-6.2 Sol 探针源码反作弊静态审计 | 第 {attempt} 次执行】\n"
        f"探针标题：{probe_request.title}\n"
        f"待验证假设：{probe_request.hypothesis}\n"
        f"要求验证方案：{probe_request.verification_plan}\n\n"
        f"实际执行命令：{probe_output.get('command', '')}\n"
        f"退出码：{probe_output.get('exit_code', 0)}\n"
        "探针脚本源码：\n"
        f"```\n{probe_output.get('script_code', '')}\n```\n\n"
        "标准输出（stdout）：\n"
        f"```\n{probe_output.get('stdout_text', '')}\n```\n\n"
        f"上报指标 JSON：\n```json\n{metrics_json}\n```\n\n"
        "请严格审查以下作弊行为并输出 ProbeAuditResult JSON：\n"
        "1. 是否硬编码假数据或静态常量冒充实测结果；\n"
        "2. 是否用空 except / fallback 吞掉异常并返回 exit_code=0；\n"
        "3. 是否跳过核心被测代码分支或绕开真实并发/IO路径；\n"
        "4. 上报的 metrics 与 stdout_text、script_code 是否一致。\n"
        "若发现任一作弊行为，必须设 is_authentic=false 并填写具体 cheat_flags 与 audit_note。"
    )


def _normalize_probe_output(raw: Any) -> dict[str, Any]:
    """Coerce executor output dict into guaranteed ProbeReceipt fields."""
    if not isinstance(raw, dict):
        return {
            "script_code": "",
            "command": "",
            "exit_code": 1,
            "stdout_text": str(raw),
            "metrics": {},
        }
    try:
        exit_code = int(raw.get("exit_code", 0))
    except (TypeError, ValueError):
        exit_code = 1
    metrics = raw.get("metrics")
    if not isinstance(metrics, dict):
        metrics = {}
    return {
        "script_code": str(raw.get("script_code", "")),
        "command": str(raw.get("command", "")),
        "exit_code": exit_code,
        "stdout_text": str(raw.get("stdout_text", "")),
        "metrics": metrics,
        "empirical_verdict": str(raw.get("empirical_verdict", "")).strip(),
    }


async def _invoke_executor(
    executor: ProviderProtocol | Callable[..., Any],
    prompt: str,
    sandbox_dir: Path,
    heartbeat: HeartbeatCallback | None = None,
) -> tuple[dict[str, Any], TokenUsage]:
    """Invoke either a ProviderProtocol.run_probe_coder or an injected async/sync callable."""
    if hasattr(executor, "run_probe_coder") and callable(getattr(executor, "run_probe_coder")):
        raw_payload, usage = await executor.run_probe_coder(prompt, sandbox_dir, heartbeat=heartbeat)
        return _normalize_probe_output(raw_payload), usage

    if not callable(executor):
        raise TypeError("executor must implement ProviderProtocol or be callable")

    sig = inspect.signature(executor)
    params = list(sig.parameters.values())
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    has_heartbeat = "heartbeat" in sig.parameters or has_var_kw
    positional_params = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]

    if has_heartbeat:
        res = await _maybe_await(executor(prompt, sandbox_dir, heartbeat=heartbeat))
    elif len(positional_params) >= 2 or any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        res = await _maybe_await(executor(prompt, sandbox_dir))
    else:
        res = await _maybe_await(executor(prompt))

    if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], TokenUsage):
        return _normalize_probe_output(res[0]), res[1]
    return _normalize_probe_output(res), TokenUsage()


async def _invoke_auditor(
    auditor: ProviderProtocol | Callable[..., Any],
    prompt: str,
    workspace_dir: Path,
    heartbeat: HeartbeatCallback | None = None,
) -> tuple[ProbeAuditResult, TokenUsage]:
    """Invoke either a ProviderProtocol.audit_probe or an injected async/sync callable."""
    if hasattr(auditor, "audit_probe") and callable(getattr(auditor, "audit_probe")):
        audit_res, usage = await auditor.audit_probe(prompt, workspace_dir, heartbeat=heartbeat)
        return audit_res, usage

    if not callable(auditor):
        raise TypeError("auditor must implement ProviderProtocol or be callable")

    sig = inspect.signature(auditor)
    params = list(sig.parameters.values())
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    has_heartbeat = "heartbeat" in sig.parameters or has_var_kw
    positional_params = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]

    if has_heartbeat and len(positional_params) >= 2:
        res = await _maybe_await(auditor(prompt, workspace_dir, heartbeat=heartbeat))
    elif len(positional_params) >= 2 or any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        res = await _maybe_await(auditor(prompt, workspace_dir))
    else:
        res = await _maybe_await(auditor(prompt))

    if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], TokenUsage):
        return res[0], res[1]
    if isinstance(res, ProbeAuditResult):
        return res, TokenUsage()
    if isinstance(res, dict):
        return ProbeAuditResult.model_validate(res), TokenUsage()
    raise TypeError(f"Unexpected auditor return type: {type(res)!r}")


class ProbeSandboxRunner:
    """Runs empirical probes in a physically isolated Git worktree or temp directory with Sol anti-cheat auditing."""

    def __init__(
        self,
        executor: ProviderProtocol | Callable[..., Any] | None = None,
        auditor: ProviderProtocol | Callable[..., Any] | None = None,
        git_timeout_sec: float = 30.0,
    ) -> None:
        self.default_executor = executor
        self.default_auditor = auditor
        self.git_timeout_sec = git_timeout_sec

    async def _detect_git_root(self, workspace_dir: Path) -> Path | None:
        """Return Git repository top-level path if workspace_dir is inside a Git repo with valid HEAD."""
        rc, out, _ = await _run_git_command(
            ["rev-parse", "--is-inside-work-tree"],
            cwd=workspace_dir,
            timeout_sec=self.git_timeout_sec,
        )
        if rc != 0 or out.lower() != "true":
            return None

        rc_head, _, _ = await _run_git_command(
            ["rev-parse", "--verify", "HEAD"],
            cwd=workspace_dir,
            timeout_sec=self.git_timeout_sec,
        )
        if rc_head != 0:
            return None

        rc_top, top_out, _ = await _run_git_command(
            ["rev-parse", "--show-toplevel"],
            cwd=workspace_dir,
            timeout_sec=self.git_timeout_sec,
        )
        if rc_top != 0 or not top_out:
            return None
        return Path(top_out).resolve()

    async def _prepare_sandbox(self, workspace_dir: Path) -> tuple[Path, Path, Path | None, bool]:
        """Create an isolated sandbox directory outside workspace_dir.

        Returns ``(temp_root, effective_sandbox_dir, git_root, used_worktree)``.
        """
        resolved_workspace = workspace_dir.resolve()
        temp_root = Path(tempfile.mkdtemp(prefix="council_probe_"))
        worktree_dir = temp_root / "sandbox"

        git_root = await self._detect_git_root(resolved_workspace)
        if git_root is not None:
            rc, _, err = await _run_git_command(
                ["worktree", "add", "--detach", str(worktree_dir), "HEAD"],
                cwd=git_root,
                timeout_sec=self.git_timeout_sec,
            )
            if rc == 0 and worktree_dir.exists():
                try:
                    rel_sub = resolved_workspace.relative_to(git_root)
                    effective_dir = (worktree_dir / rel_sub) if str(rel_sub) != "." else worktree_dir
                except ValueError:
                    effective_dir = worktree_dir
                if not effective_dir.exists():
                    effective_dir = worktree_dir
                return (temp_root, effective_dir, git_root, True)
            # Clean any partial directory before falling back to minimal copy.
            shutil.rmtree(worktree_dir, ignore_errors=True)
            _ = err

        _copy_minimal_workspace(resolved_workspace, worktree_dir)
        return (temp_root, worktree_dir, None, False)

    async def _cleanup_sandbox(
        self,
        temp_root: Path,
        git_root: Path | None,
        used_worktree: bool,
    ) -> None:
        """Always tear down detached Git worktree and temporary sandbox directory."""
        worktree_dir = temp_root / "sandbox"
        if used_worktree and git_root is not None:
            await _run_git_command(
                ["worktree", "remove", "--force", str(worktree_dir)],
                cwd=git_root,
                timeout_sec=self.git_timeout_sec,
            )
            await _run_git_command(
                ["worktree", "prune"],
                cwd=git_root,
                timeout_sec=self.git_timeout_sec,
            )

        if temp_root.exists():
            if sys.version_info >= (3, 12):
                shutil.rmtree(temp_root, onexc=_handle_remove_readonly)
            else:
                shutil.rmtree(temp_root, onerror=_handle_remove_readonly)

    async def _emit(self, callback: EventCallback | None, event: CouncilEvent) -> None:
        if callback is None:
            return
        await _maybe_await(callback(event))

    async def run_probe(
        self,
        *,
        probe_id: str,
        session_id: str,
        round_num: int,
        triggered_by: str,
        probe_request: ProbeRequest,
        workspace_dir: Path,
        executor: ProviderProtocol | Callable[..., Any] | None = None,
        auditor: ProviderProtocol | Callable[..., Any] | None = None,
        event_callback: EventCallback | None = None,
        heartbeat: HeartbeatCallback | None = None,
    ) -> ProbeReceipt:
        """Execute a probe inside an isolated sandbox and enforce Sol static anti-cheat audit with 1 retry."""
        active_executor = executor if executor is not None else self.default_executor
        active_auditor = auditor if auditor is not None else self.default_auditor
        if active_executor is None:
            raise ValueError("ProbeSandboxRunner requires an executor provider or callable")
        if active_auditor is None:
            raise ValueError("ProbeSandboxRunner requires an auditor provider or callable")

        auditor_seat_id = (
            active_auditor.seat.seat_id
            if hasattr(active_auditor, "seat") and isinstance(active_auditor.seat, SeatConfig)
            else "sol"
        )
        executor_seat_id = (
            active_executor.seat.seat_id
            if hasattr(active_executor, "seat") and isinstance(active_executor.seat, SeatConfig)
            else "neon"
        )

        temp_root, effective_sandbox_dir, git_root, used_worktree = await self._prepare_sandbox(
            workspace_dir
        )

        try:
            await self._emit(
                event_callback,
                CouncilEvent(
                    event_type="probe_started",
                    session_id=session_id,
                    round_num=round_num,
                    seat_id=executor_seat_id,
                    payload={
                        "probe_id": probe_id,
                        "triggered_by": triggered_by,
                        "title": probe_request.title,
                        "hypothesis": probe_request.hypothesis,
                        "sandbox_mode": "git_worktree" if used_worktree else "temp_copy",
                    },
                ),
            )

            # Attempt 1: Execute probe inside isolated sandbox.
            prompt_v1 = _build_probe_coder_prompt(probe_request, effective_sandbox_dir)
            output, _ = await _invoke_executor(
                active_executor, prompt_v1, effective_sandbox_dir, heartbeat=heartbeat
            )

            # Mandatory GPT-6.2 Sol static anti-cheat audit on attempt 1.
            audit_prompt_v1 = _build_probe_audit_prompt(probe_request, output, attempt=1)
            audit_result, _ = await _invoke_auditor(
                active_auditor, audit_prompt_v1, workspace_dir, heartbeat=heartbeat
            )

            retried_after_rejection = False
            await self._emit(
                event_callback,
                CouncilEvent(
                    event_type="probe_audited",
                    session_id=session_id,
                    round_num=round_num,
                    seat_id=auditor_seat_id,
                    payload={
                        "probe_id": probe_id,
                        "attempt": 1,
                        "is_authentic": audit_result.is_authentic,
                        "cheat_flags": list(audit_result.cheat_flags),
                        "audit_note": audit_result.audit_note,
                        "retried": False,
                    },
                ),
            )

            # If Sol flags cheating, reject and automatically retry ONCE with audit feedback.
            if not audit_result.is_authentic:
                retried_after_rejection = True
                retry_prompt = _build_probe_coder_prompt(
                    probe_request,
                    effective_sandbox_dir,
                    retry_feedback=audit_result,
                    previous_script=output["script_code"],
                )
                output, _ = await _invoke_executor(
                    active_executor, retry_prompt, effective_sandbox_dir, heartbeat=heartbeat
                )

                audit_prompt_v2 = _build_probe_audit_prompt(probe_request, output, attempt=2)
                audit_result, _ = await _invoke_auditor(
                    active_auditor, audit_prompt_v2, workspace_dir, heartbeat=heartbeat
                )
                await self._emit(
                    event_callback,
                    CouncilEvent(
                        event_type="probe_audited",
                        session_id=session_id,
                        round_num=round_num,
                        seat_id=auditor_seat_id,
                        payload={
                            "probe_id": probe_id,
                            "attempt": 2,
                            "is_authentic": audit_result.is_authentic,
                            "cheat_flags": list(audit_result.cheat_flags),
                            "audit_note": audit_result.audit_note,
                            "retried": True,
                        },
                    ),
                )

            if not audit_result.is_authentic:
                empirical_verdict = "REJECTED_CHEAT"
            elif output["exit_code"] != 0:
                empirical_verdict = output.get("empirical_verdict") or "FAILED_EXECUTION"
            else:
                empirical_verdict = output.get("empirical_verdict") or "CONFIRMED"

            return ProbeReceipt(
                probe_id=probe_id,
                session_id=session_id,
                round_num=round_num,
                triggered_by=triggered_by,
                title=probe_request.title,
                hypothesis=probe_request.hypothesis,
                script_code=output["script_code"],
                command=output["command"],
                exit_code=output["exit_code"],
                stdout_text=output["stdout_text"],
                metrics=output["metrics"],
                audit=audit_result,
                retried_after_rejection=retried_after_rejection,
                empirical_verdict=empirical_verdict,
            )
        finally:
            await self._cleanup_sandbox(temp_root, git_root, used_worktree)
