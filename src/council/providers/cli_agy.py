"""Official headless `agy` CLI driver (`agy 1.5.22` aligned)."""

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
    TokenUsage,
)

AGY_MODEL_ALIASES: dict[str, str] = {
    "claude-opus-5.5": "claude-opus-5-5",
    "claude-sonnet-5.5": "claude-sonnet-5-5",
}


def resolve_agy_model(model_id: str) -> str:
    """Map canonical council model IDs to local `agy` CLI model identifiers."""
    return AGY_MODEL_ALIASES.get(model_id, model_id)


@dataclass(slots=True)
class _AgyTurnResult:
    response: str
    structured_output: Any
    conversation_id: str | None
    usage: TokenUsage
    elapsed_sec: float


def _parse_agy_usage(payload: Mapping[str, Any]) -> TokenUsage:
    usage_obj = payload.get("usage")
    if not isinstance(usage_obj, Mapping):
        usage_obj = payload.get("stats")
    if not isinstance(usage_obj, Mapping):
        return TokenUsage()

    input_tokens = int(
        usage_obj.get("input_tokens")
        or usage_obj.get("prompt_tokens")
        or 0
    )
    cached_tokens = int(
        usage_obj.get("cache_read_tokens")
        or usage_obj.get("cache_read_input_tokens")
        or usage_obj.get("cached_tokens")
        or usage_obj.get("cached_input_tokens")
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


def _unwrap_agy_payload(event: Mapping[str, Any], key: str) -> dict[str, Any]:
    nested = event.get(key)
    if isinstance(nested, Mapping):
        merged = dict(event)
        merged.update(nested)
        return merged
    return dict(event)


def _format_step_heartbeat(event: Mapping[str, Any]) -> str:
    step_obj = _unwrap_agy_payload(event, "step_update")
    for key in ("message", "detail", "summary", "description", "title"):
        val = step_obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:200]

    step_type = str(step_obj.get("step_type") or "").strip().lower()
    tool_name = str(step_obj.get("tool") or step_obj.get("tool_name") or "").strip()
    path_val = str(step_obj.get("path") or step_obj.get("file") or "").strip()

    if tool_name:
        return f"调用只读工具: {tool_name}" + (f" ({path_val})" if path_val else "")
    if step_type == "user_input":
        return "已接收议题，正在规划只读探查步骤"
    if step_type == "agent_response":
        return "正在生成技术方案与结构化结论..."
    if step_type == "thinking":
        return "深度推理中..."

    parts: list[str] = []
    for key in ("step_type", "step", "action", "state", "status"):
        val = step_obj.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
    if path_val:
        parts.append(path_val)
    if parts:
        return " · ".join(parts)[:200]
    return "正在分析代码与推理..."


def _extract_response_text(payload: Mapping[str, Any]) -> str:
    for key in ("response", "text", "content"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val
    # Some envelopes nest result string or dict under "result"
    res_val = payload.get("result")
    if isinstance(res_val, str) and res_val.strip():
        return res_val
    if isinstance(res_val, Mapping):
        for key in ("response", "text", "content"):
            val = res_val.get(key)
            if isinstance(val, str) and val.strip():
                return val
    return ""


class AgyCliProvider(SeatProvider):
    """Seat provider invoking the official local `agy` binary in headless mode."""

    def __init__(
        self,
        seat: SeatConfig,
        *,
        binary: str | Sequence[str] = "agy",
        output_format: Literal["stream-json", "json"] = "stream-json",
        timeout_sec: float | None = None,
        idle_timeout_sec: float | None = None,
        env: Mapping[str, str] | None = None,
        disable_slash_commands: bool = False,
    ) -> None:
        super().__init__(seat)
        self._binary_prefix: list[str] = (
            [binary] if isinstance(binary, str) else list(binary)
        )
        if not self._binary_prefix:
            raise ValueError("binary must not be empty")
        self.output_format: Literal["stream-json", "json"] = output_format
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
        self.disable_slash_commands: bool = disable_slash_commands

    def build_argv(
        self,
        prompt: str,
        workspace_dir: Path,
        *,
        mode: Literal["plan", "auto"] = "plan",
        output_format: Literal["stream-json", "json"] | None = None,
        schema_file: Path | None = None,
        conversation_id: str | None = None,
        use_remote_session: bool = True,
    ) -> list[str]:
        """Build exact `agy` CLI argv with strict flag order and `-p <prompt>` last."""
        fmt = output_format or self.output_format
        cli_model = resolve_agy_model(self.seat.model_id)
        safe_prompt = f"议题：\n{prompt}" if prompt.lstrip().startswith("/") else prompt

        argv: list[str] = [
            *self._binary_prefix,
            "--model",
            cli_model,
        ]
        if self.seat.effort:
            argv.extend(["--effort", self.seat.effort])

        argv.extend(
            [
                f"--mode={mode}",
                "--add-dir",
                str(workspace_dir),
            ]
        )
        # Note: in agy 1.5.22, --disable-slash-commands disables --mode=plan!
        # Only pass it when explicitly opted in; leading '/' prompts are guarded via safe_prompt.
        if self.disable_slash_commands:
            argv.append("--disable-slash-commands")

        argv.extend(
            [
                "--output-format",
                fmt,
            ]
        )

        if schema_file is not None:
            argv.extend(["--json-schema", str(schema_file)])

        conv_id = (
            conversation_id
            if conversation_id is not None
            else (self.remote_session_id if use_remote_session else None)
        )
        if conv_id:
            argv.extend(["--conversation", conv_id])

        # Strictly NEVER pass --verbose; `-p` and `<prompt>` MUST be the final two elements.
        argv.extend(["-p", safe_prompt])
        return argv

    async def _invoke(
        self,
        prompt: str,
        workspace_dir: Path,
        *,
        mode: Literal["plan", "auto"] = "plan",
        output_format: Literal["stream-json", "json"] | None = None,
        schema: dict[str, Any] | None = None,
        heartbeat: HeartbeatCallback | None = None,
        use_remote_session: bool = True,
    ) -> _AgyTurnResult:
        workspace = Path(workspace_dir)
        schema_path: Path | None = None
        if schema is not None:
            tmp = tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".json",
                prefix="council_agy_schema_",
                delete=False,
                encoding="utf-8",
            )
            try:
                json.dump(schema, tmp, ensure_ascii=False)
                tmp.flush()
                schema_path = Path(tmp.name)
            finally:
                tmp.close()

        captured_conv_id: str | None = None
        result_event: dict[str, Any] | None = None
        last_error_msg: str | None = None
        last_hb_key: str | None = None
        last_hb_at: float = 0.0

        def _capture_conv(obj: Mapping[str, Any]) -> None:
            nonlocal captured_conv_id
            conv = obj.get("conversation_id") or obj.get("session_id")
            if isinstance(conv, str) and conv.strip():
                captured_conv_id = conv.strip()

        async def _on_stdout_line(line: str) -> None:
            nonlocal result_event, last_error_msg, last_hb_key, last_hb_at
            stripped = line.strip()
            if not stripped:
                return
            try:
                event = json.loads(stripped)
            except json.JSONDecodeError:
                return
            if not isinstance(event, dict):
                return

            _capture_conv(event)
            ev_type = event.get("event") or event.get("type")

            if ev_type == "init":
                init_obj = _unwrap_agy_payload(event, "init")
                _capture_conv(init_obj)
                short_id = f" ({captured_conv_id[:8]})" if captured_conv_id else ""
                await self._emit_heartbeat(heartbeat, f"已连接 agy 会话{short_id}")
            elif ev_type in ("step_update", "tool_use", "tool_call", "thinking", "progress"):
                step_obj = _unwrap_agy_payload(event, "step_update")
                _capture_conv(step_obj)
                hb_msg = _format_step_heartbeat(event)
                step_idx = step_obj.get("step_index")
                has_delta = "text_delta" in step_obj
                now = time.monotonic()
                hb_key = f"{step_idx}:{hb_msg}"
                if has_delta and hb_key == last_hb_key and (now - last_hb_at) < 2.0:
                    return
                last_hb_key = hb_key
                last_hb_at = now
                await self._emit_heartbeat(heartbeat, hb_msg)
            elif ev_type == "result":
                res_obj = _unwrap_agy_payload(event, "result")
                _capture_conv(res_obj)
                result_event = res_obj
                err = res_obj.get("error")
                if err:
                    last_error_msg = str(err)
            elif ev_type == "error":
                err_obj = _unwrap_agy_payload(event, "error")
                err = err_obj.get("error") or err_obj.get("message")
                if err:
                    last_error_msg = str(err)
            elif ev_type is None and any(
                k in event
                for k in ("response", "structured_output", "conversation_id", "usage", "result")
            ):
                # Single-line `--output-format json` response object (flat or nested under "result")
                res_obj = _unwrap_agy_payload(event, "result")
                _capture_conv(res_obj)
                result_event = res_obj
                err = res_obj.get("error")
                if err:
                    last_error_msg = str(err)

        start = time.monotonic()
        try:
            argv = self.build_argv(
                prompt,
                workspace,
                mode=mode,
                output_format=output_format,
                schema_file=schema_path,
                use_remote_session=use_remote_session,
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

        # Handle multi-line `--output-format json` where line-by-line JSON parse didn't trigger
        if result_event is None and proc_res.stdout.strip():
            try:
                whole = json.loads(proc_res.stdout.strip())
                if isinstance(whole, dict):
                    res_obj = _unwrap_agy_payload(whole, "result")
                    result_event = res_obj
                    _capture_conv(res_obj)
                    if res_obj.get("error"):
                        last_error_msg = str(res_obj["error"])
            except json.JSONDecodeError:
                try:
                    extracted = extract_json_dict(proc_res.stdout)
                    if any(
                        k in extracted
                        for k in ("response", "structured_output", "conversation_id", "usage", "result")
                    ):
                        res_obj = _unwrap_agy_payload(extracted, "result")
                        result_event = res_obj
                        _capture_conv(res_obj)
                except ValueError:
                    pass

        structured_output = None
        response_text = ""
        turn_usage = TokenUsage()
        if result_event is not None:
            structured_output = result_event.get("structured_output")
            response_text = _extract_response_text(result_event)
            turn_usage = _parse_agy_usage(result_event)

        # agy v1.5.10 historical error leak immunity:
        # Succeed whenever terminal result holds valid structured_output or non-empty response,
        # even if exit_code != 0 or historical error metadata leaked into the result envelope.
        has_valid_payload = structured_output is not None or bool(response_text.strip())
        if not has_valid_payload:
            reason = (
                "timed out"
                if proc_res.timed_out
                else (
                    last_error_msg
                    or proc_res.stderr.strip()
                    or f"exit_code={proc_res.exit_code} with empty output"
                )
            )
            raise ProviderError(
                f"AgyCliProvider ({self.seat.seat_id}/{self.seat.model_id}) failed: {reason}"
            )

        if use_remote_session and captured_conv_id:
            self.remote_session_id = captured_conv_id
        self._record_usage(turn_usage)

        return _AgyTurnResult(
            response=response_text,
            structured_output=structured_output,
            conversation_id=captured_conv_id,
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
            mode="plan",
            heartbeat=heartbeat,
            use_remote_session=True,
        )
        content, blockers = parse_proposal_response(turn.response, turn.structured_output)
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
            mode="plan",
            heartbeat=heartbeat,
            use_remote_session=True,
        )
        text = turn.response.strip()
        if not text and turn.structured_output is not None:
            text = (
                turn.structured_output
                if isinstance(turn.structured_output, str)
                else json.dumps(turn.structured_output, ensure_ascii=False)
            )
        return text, turn.usage

    async def submit_ballot(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[Ballot, TokenUsage]:
        turn = await self._invoke(
            prompt,
            Path(workspace_dir),
            mode="plan",
            schema=Ballot.strict_json_schema(),
            heartbeat=heartbeat,
            use_remote_session=True,
        )
        payload = self._resolve_structured_dict(turn)
        ballot = Ballot.model_validate(payload)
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
            mode="plan",
            schema=ProbeAuditResult.strict_json_schema(),
            heartbeat=heartbeat,
            use_remote_session=True,
        )
        payload = self._resolve_structured_dict(turn)
        audit = ProbeAuditResult.model_validate(payload)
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
            mode="auto",
            heartbeat=heartbeat,
            use_remote_session=False,
        )
        payload = normalize_probe_coder_payload(turn.response, turn.structured_output)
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
            mode="plan",
            schema=ImplementationBlueprint.strict_json_schema(),
            heartbeat=heartbeat,
            use_remote_session=False,
        )
        payload = self._resolve_structured_dict(turn)
        blueprint = ImplementationBlueprint.model_validate(payload)
        return blueprint, turn.usage

    @staticmethod
    def _resolve_structured_dict(turn: _AgyTurnResult) -> dict[str, Any]:
        if isinstance(turn.structured_output, dict):
            return turn.structured_output
        if isinstance(turn.structured_output, str) and turn.structured_output.strip():
            return extract_json_dict(turn.structured_output)
        return extract_json_dict(turn.response)
