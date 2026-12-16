"""Official headless `codex` CLI driver (`codex-cli 0.171.0` aligned)."""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from council.config import SeatConfig
from council.providers.base import (
    HeartbeatCallback,
    ProviderError,
    SeatProvider,
    _run_process,
    build_proposal_prompt,
    extract_json_dict,
    normalize_probe_coder_payload,
    parse_proposal_response,
)
from council.schemas import (
    Ballot,
    ImplementationBlueprint,
    InitialProposal,
    ProbeAuditResult,
    QAVerdict,
    TokenUsage,
)

_MESSAGE_ITEM_TYPES = frozenset(
    {"agent_message", "message", "assistant_message", "output_message"}
)
_TOOL_ITEM_TYPES = frozenset(
    {
        "command_execution",
        "mcp_tool_call",
        "function_call",
        "tool_call",
        "file_change",
        "web_search",
    }
)


@dataclass(slots=True)
class _CodexTurnResult:
    text: str
    thread_id: str | None
    usage: TokenUsage
    elapsed_sec: float


def _extract_item_text(item: Mapping[str, Any]) -> str:
    direct = item.get("text")
    if isinstance(direct, str) and direct.strip():
        return direct

    content = item.get("content")
    if isinstance(content, str) and content.strip():
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str) and part:
                parts.append(part)
            elif isinstance(part, Mapping):
                p_text = part.get("text") or part.get("output_text")
                if isinstance(p_text, str) and p_text:
                    parts.append(p_text)
        joined = "".join(parts)
        if joined.strip():
            return joined

    msg = item.get("message")
    if isinstance(msg, str) and msg.strip():
        return msg
    return ""


def _format_codex_heartbeat(ev_type: str, event: Mapping[str, Any]) -> str | None:
    item = event.get("item")
    if isinstance(item, Mapping):
        item_type = str(item.get("type") or "")
        if item_type == "command_execution":
            cmd = str(item.get("command") or "").strip()
            if cmd:
                return f"执行只读命令: {cmd[:140]}"
            return "执行只读命令..."
        if item_type in ("mcp_tool_call", "function_call", "tool_call"):
            tool = str(item.get("tool") or item.get("name") or "tool").strip()
            return f"调用工具: {tool}"
        if item_type == "web_search":
            query = str(item.get("query") or "").strip()
            return f"检索信息: {query[:120]}" if query else "检索信息..."
        if item_type == "file_change":
            path = str(item.get("path") or "").strip()
            return f"检查文件变更: {path}" if path else "检查文件变更..."
        if item_type == "reasoning":
            return "深度推理中..."

    if ev_type in ("command.started", "exec_command_begin"):
        cmd = str(event.get("command") or "").strip()
        return f"执行只读命令: {cmd[:140]}" if cmd else "执行只读命令..."
    if ev_type in ("tool.call", "tool.started"):
        tool = str(event.get("tool") or event.get("name") or "tool").strip()
        return f"调用工具: {tool}"
    return None


def _parse_codex_usage(event: Mapping[str, Any]) -> TokenUsage:
    usage_obj = event.get("usage")
    if not isinstance(usage_obj, Mapping):
        return TokenUsage()
    input_tokens = int(
        usage_obj.get("input_tokens")
        or usage_obj.get("prompt_tokens")
        or 0
    )
    cached_tokens = int(
        usage_obj.get("cached_input_tokens")
        or usage_obj.get("cached_tokens")
        or 0
    )
    output_tokens = int(
        usage_obj.get("output_tokens")
        or usage_obj.get("completion_tokens")
        or 0
    )
    return TokenUsage(
        input_tokens=input_tokens,
        cached_tokens=cached_tokens,
        output_tokens=output_tokens,
    )


def _default_seat_timeout() -> float:
    raw = os.environ.get("COUNCIL_SEAT_TIMEOUT_SEC", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return 900.0


class CodexCliProvider(SeatProvider):
    """Seat provider invoking the official local `codex` CLI binary in read-only sandbox."""

    def __init__(
        self,
        seat: SeatConfig,
        *,
        binary: str | Sequence[str] = "codex",
        timeout_sec: float | None = None,
        idle_timeout_sec: float | None = None,
        env: Mapping[str, str] | None = None,
        is_windows: bool | None = None,
    ) -> None:
        super().__init__(seat)
        self._binary_prefix: list[str] = (
            [binary] if isinstance(binary, str) else list(binary)
        )
        if not self._binary_prefix:
            raise ValueError("binary must not be empty")
        has_env_timeout = bool(os.environ.get("COUNCIL_SEAT_TIMEOUT_SEC", "").strip())
        is_deep_effort = (seat.effort or "").strip().lower() in {"xhigh", "max"}
        if timeout_sec is not None:
            self.timeout_sec = float(timeout_sec)
            self.idle_timeout_sec = float(idle_timeout_sec) if idle_timeout_sec is not None else None
        elif is_deep_effort and not has_env_timeout:
            self.timeout_sec = 3600.0
            self.idle_timeout_sec = float(idle_timeout_sec) if idle_timeout_sec is not None else 600.0
        else:
            self.timeout_sec = _default_seat_timeout()
            self.idle_timeout_sec = float(idle_timeout_sec) if idle_timeout_sec is not None else None
        self.env: dict[str, str] | None = dict(env) if env is not None else None
        self.is_windows: bool = (os.name == "nt") if is_windows is None else bool(is_windows)

    def build_argv(
        self,
        prompt: str,
        workspace_dir: Path,
        *,
        schema_file: Path | None = None,
        thread_id: str | None = None,
        use_remote_session: bool = True,
        sandbox_mode: Literal["read-only", "workspace-write"] = "read-only",
    ) -> list[str]:
        """Build exact `codex exec` (Round 1) or `codex exec resume` (Round 2+) argv."""
        effort = self.seat.effort or "high"
        model_id = self.seat.model_id
        resume_id = (
            thread_id
            if thread_id is not None
            else (self.remote_session_id if use_remote_session else None)
        )
        # On Windows, Codex Desktop App often writes `[windows] sandbox = "elevated"` and
        # desktop-only MCP pipes into ~/.codex/config.toml, which stall headless `codex exec`.
        # Overriding to unelevated restricted-token sandbox + empty mcp_servers keeps read-only
        # isolation intact while letting shell inspection complete cleanly.
        win_overrides: list[str] = (
            ["-c", 'windows.sandbox="unelevated"', "-c", "mcp_servers={}"]
            if self.is_windows
            else []
        )

        if resume_id:
            # `codex exec resume` does NOT accept `--sandbox` or `-C` (cwd is passed via subprocess).
            # Always attach `-m`, `-c model_reasoning_effort=...`, and `-c sandbox_mode=...`
            # to prevent codex#32061 model fallback and prevent inheriting danger-full-access.
            argv: list[str] = [
                *self._binary_prefix,
                "exec",
                "resume",
                "-m",
                model_id,
                "-c",
                f'model_reasoning_effort="{effort}"',
                "-c",
                f'sandbox_mode="{sandbox_mode}"',
                *win_overrides,
                "--skip-git-repo-check",
            ]
            if schema_file is not None:
                argv.extend(["--output-schema", str(schema_file)])
            argv.extend(["--json", resume_id, prompt])
            return argv

        argv = [
            *self._binary_prefix,
            "exec",
            "-m",
            model_id,
            "-c",
            f'model_reasoning_effort="{effort}"',
            *win_overrides,
            "--sandbox",
            sandbox_mode,
            "-C",
            str(workspace_dir),
            "--skip-git-repo-check",
        ]
        if schema_file is not None:
            argv.extend(["--output-schema", str(schema_file)])
        argv.extend(["--json", prompt])
        return argv

    async def _invoke(
        self,
        prompt: str,
        workspace_dir: Path,
        *,
        schema: dict[str, Any] | None = None,
        heartbeat: HeartbeatCallback | None = None,
        use_remote_session: bool = True,
        sandbox_mode: Literal["read-only", "workspace-write"] = "read-only",
    ) -> _CodexTurnResult:
        workspace = Path(workspace_dir)
        schema_path: Path | None = None
        if schema is not None:
            tmp = tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".json",
                prefix="council_codex_schema_",
                delete=False,
                encoding="utf-8",
            )
            try:
                json.dump(schema, tmp, ensure_ascii=False)
                tmp.flush()
                schema_path = Path(tmp.name)
            finally:
                tmp.close()

        captured_thread_id: str | None = None
        final_text = ""
        turn_usage = TokenUsage()
        last_error_msg: str | None = None
        saw_turn_completed = False

        async def _on_stdout_line(line: str) -> None:
            nonlocal captured_thread_id, final_text, turn_usage, last_error_msg, saw_turn_completed
            stripped = line.strip()
            if not stripped:
                return
            try:
                event = json.loads(stripped)
            except json.JSONDecodeError:
                return
            if not isinstance(event, dict):
                return

            ev_type = str(event.get("type") or "")
            if ev_type == "thread.started":
                tid = event.get("thread_id")
                if isinstance(tid, str) and tid.strip():
                    captured_thread_id = tid.strip()
                short_id = f" ({captured_thread_id[:8]})" if captured_thread_id else ""
                await self._emit_heartbeat(heartbeat, f"已建立 codex 线程{short_id}")
                return

            if ev_type == "item.completed":
                item = event.get("item")
                if isinstance(item, Mapping):
                    item_type = item.get("type")
                    if item_type in _TOOL_ITEM_TYPES:
                        hb = _format_codex_heartbeat(ev_type, event)
                        if hb:
                            await self._emit_heartbeat(heartbeat, hb)
                    elif item_type == "reasoning":
                        hb = _format_codex_heartbeat(ev_type, event)
                        if hb:
                            await self._emit_heartbeat(heartbeat, hb)
                    elif item_type is None or item_type in _MESSAGE_ITEM_TYPES:
                        extracted = _extract_item_text(item)
                        if extracted:
                            final_text = extracted
                else:
                    extracted = _extract_item_text(event)
                    if extracted:
                        final_text = extracted
                return

            if ev_type in ("item.started", "item.updated", "command.started", "exec_command_begin", "tool.call", "tool.started"):
                hb = _format_codex_heartbeat(ev_type, event)
                if hb:
                    await self._emit_heartbeat(heartbeat, hb)
                return

            if ev_type == "turn.completed":
                saw_turn_completed = True
                turn_usage = turn_usage.add(_parse_codex_usage(event))
                return

            if ev_type in ("error", "turn.failed"):
                err = event.get("error") or event.get("message")
                if isinstance(err, Mapping):
                    err = err.get("message") or json.dumps(dict(err), ensure_ascii=False)
                if err:
                    last_error_msg = str(err)

        start = time.monotonic()
        try:
            argv = self.build_argv(
                prompt,
                workspace,
                schema_file=schema_path,
                use_remote_session=use_remote_session,
                sandbox_mode=sandbox_mode,
            )
            proc_kwargs: dict[str, Any] = {
                "cwd": workspace,
                "timeout_sec": self.timeout_sec,
                "env": self.env,
                "on_stdout_line": _on_stdout_line,
            }
            if self.idle_timeout_sec is not None:
                proc_kwargs["idle_timeout_sec"] = self.idle_timeout_sec
            proc_res = await _run_process(argv, **proc_kwargs)
        finally:
            if schema_path is not None:
                schema_path.unlink(missing_ok=True)

        elapsed = getattr(proc_res, "elapsed_sec", time.monotonic() - start)

        has_completed_turn = saw_turn_completed and bool(final_text.strip())
        if proc_res.timed_out and not has_completed_turn:
            raise ProviderError(
                f"CodexCliProvider ({self.seat.seat_id}/{self.seat.model_id}) timed out after {self.timeout_sec}s"
            )
        if proc_res.exit_code != 0 and not has_completed_turn:
            reason = (
                last_error_msg
                or proc_res.stderr.strip()
                or f"exit_code={proc_res.exit_code}"
            )
            raise ProviderError(
                f"CodexCliProvider ({self.seat.seat_id}/{self.seat.model_id}) failed: {reason}"
            )
        if not final_text.strip():
            reason = last_error_msg or proc_res.stderr.strip() or "empty item.completed response"
            raise ProviderError(
                f"CodexCliProvider ({self.seat.seat_id}/{self.seat.model_id}) returned no output: {reason}"
            )

        if use_remote_session and captured_thread_id:
            self.remote_session_id = captured_thread_id
        self._record_usage(turn_usage)

        return _CodexTurnResult(
            text=final_text,
            thread_id=captured_thread_id,
            usage=turn_usage,
            elapsed_sec=elapsed,
        )

    async def generate_proposal(
        self,
        question: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> InitialProposal:
        prompt = build_proposal_prompt(question, Path(workspace_dir))
        turn = await self._invoke(
            prompt,
            Path(workspace_dir),
            heartbeat=heartbeat,
            use_remote_session=True,
        )
        content, blockers = parse_proposal_response(turn.text)
        return InitialProposal(
            seat_id=self.seat.seat_id,
            model_id=self.seat.model_id,
            content=content,
            unverified_blockers=blockers,
            elapsed_sec=turn.elapsed_sec,
            usage=turn.usage,
        )

    async def synthesize_draft(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[str, TokenUsage]:
        turn = await self._invoke(
            prompt,
            Path(workspace_dir),
            heartbeat=heartbeat,
            use_remote_session=True,
        )
        return turn.text.strip(), turn.usage

    async def submit_ballot(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[Ballot, TokenUsage]:
        turn = await self._invoke(
            prompt,
            Path(workspace_dir),
            schema=Ballot.strict_json_schema(),
            heartbeat=heartbeat,
            use_remote_session=True,
        )
        ballot = Ballot.model_validate(extract_json_dict(turn.text))
        return ballot, turn.usage

    async def audit_probe(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[ProbeAuditResult, TokenUsage]:
        turn = await self._invoke(
            prompt,
            Path(workspace_dir),
            schema=ProbeAuditResult.strict_json_schema(),
            heartbeat=heartbeat,
            use_remote_session=True,
        )
        audit = ProbeAuditResult.model_validate(extract_json_dict(turn.text))
        return audit, turn.usage

    async def run_probe_coder(
        self,
        prompt: str,
        sandbox_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[dict[str, Any], TokenUsage]:
        turn = await self._invoke(
            prompt,
            Path(sandbox_dir),
            heartbeat=heartbeat,
            use_remote_session=False,
        )
        payload = normalize_probe_coder_payload(turn.text)
        return payload, turn.usage

    async def compile_blueprint(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[ImplementationBlueprint, TokenUsage]:
        turn = await self._invoke(
            prompt,
            Path(workspace_dir),
            schema=ImplementationBlueprint.strict_json_schema(),
            heartbeat=heartbeat,
            use_remote_session=False,
            sandbox_mode="read-only",
        )
        blueprint = ImplementationBlueprint.model_validate(extract_json_dict(turn.text))
        return blueprint, turn.usage

    async def run_adversarial_qa(
        self,
        prompt: str,
        worktree_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
        *,
        use_remote_session: bool = False,
    ) -> tuple[QAVerdict, TokenUsage]:
        turn = await self._invoke(
            prompt,
            Path(worktree_dir),
            schema=QAVerdict.strict_json_schema(),
            heartbeat=heartbeat,
            use_remote_session=use_remote_session,
            sandbox_mode="workspace-write",
        )
        verdict = QAVerdict.model_validate(extract_json_dict(turn.text))
        return verdict, turn.usage
