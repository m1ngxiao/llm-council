"""Async OpenAI-compatible HTTP provider with read-only repo tools and retries."""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator

import httpx

from council.config import HttpProviderConfig, SeatConfig
from council.providers.base import (
    HeartbeatCallback,
    ProviderError,
    SeatProvider,
    build_proposal_prompt,
    extract_json_dict,
    normalize_probe_coder_payload,
    parse_proposal_response,
)
from council.schemas import (
    Ballot,
    InitialProposal,
    ProbeAuditResult,
    TokenUsage,
)

RETRYABLE_STATUS_CODES = frozenset({429, 502, 503})
_SKIP_DIR_NAMES = frozenset({".git", ".venv", "__pycache__", "node_modules", ".council"})
_MAX_LIST_ENTRIES = 500
_MAX_READ_LINES = 400
_MAX_READ_CHARS = 32_000


def resolve_safe_repo_path(workspace_dir: Path, requested_path: str) -> Path:
    """Resolve a path strictly inside workspace_dir; reject any traversal or symlink escape."""
    if "\x00" in requested_path:
        raise PermissionError("Path traversal rejected: null byte in path")

    root = Path(workspace_dir).resolve()
    raw = (requested_path or ".").strip() or "."
    candidate_input = Path(raw)
    if candidate_input.is_absolute():
        candidate = candidate_input.resolve()
    else:
        candidate = (root / candidate_input).resolve()

    if not candidate.is_relative_to(root):
        raise PermissionError(
            f"Path traversal rejected: {requested_path!r} resolves outside workspace"
        )
    return candidate


def list_repo_files(
    workspace_dir: Path,
    subpath: str = ".",
    max_entries: int = 200,
) -> dict[str, Any]:
    """List repository files read-only under workspace_dir with traversal protection."""
    root = Path(workspace_dir).resolve()
    target = resolve_safe_repo_path(root, subpath)
    if not target.exists():
        return {"error": f"Path not found: {subpath}", "files": []}
    if target.is_file():
        return {"files": [target.relative_to(root).as_posix()], "truncated": False}

    cap = max(1, min(int(max_entries or 200), _MAX_LIST_ENTRIES))
    files: list[str] = []
    truncated = False

    for current_dir, dirnames, filenames in os.walk(target):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIR_NAMES)
        for fname in sorted(filenames):
            candidate = Path(current_dir) / fname
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(root):
                continue
            files.append(resolved.relative_to(root).as_posix())
            if len(files) >= cap:
                truncated = True
                break
        if truncated:
            break

    return {
        "subpath": target.relative_to(root).as_posix(),
        "files": files,
        "truncated": truncated,
    }


def read_repo_file(
    workspace_dir: Path,
    path: str,
    start_line: int = 1,
    end_line: int = 200,
) -> dict[str, Any]:
    """Read a slice of a repository file read-only with strict traversal guard."""
    root = Path(workspace_dir).resolve()
    target = resolve_safe_repo_path(root, path)
    if not target.exists():
        return {"error": f"File not found: {path}"}
    if not target.is_file():
        return {"error": f"Path is not a regular file: {path}"}

    s_line = max(1, int(start_line or 1))
    e_line = max(s_line, int(end_line or (s_line + 199)))
    if (e_line - s_line + 1) > _MAX_READ_LINES:
        e_line = s_line + _MAX_READ_LINES - 1

    raw_text = target.read_text(encoding="utf-8", errors="replace")
    lines = raw_text.splitlines()
    total_lines = len(lines)
    selected = lines[s_line - 1 : e_line]
    snippet = "\n".join(
        f"{idx}: {line}" for idx, line in enumerate(selected, start=s_line)
    )
    truncated = False
    if len(snippet) > _MAX_READ_CHARS:
        snippet = snippet[:_MAX_READ_CHARS] + "\n... [truncated]"
        truncated = True

    return {
        "path": target.relative_to(root).as_posix(),
        "start_line": s_line,
        "end_line": min(e_line, total_lines),
        "total_lines": total_lines,
        "truncated": truncated or e_line < total_lines,
        "content": snippet,
    }


def execute_repo_tool(
    workspace_dir: Path,
    tool_name: str,
    arguments: Mapping[str, Any],
) -> dict[str, Any]:
    """Dispatch a read-only local repository tool call safely."""
    try:
        if tool_name == "list_repo_files":
            return list_repo_files(
                workspace_dir,
                subpath=str(arguments.get("subpath", ".")),
                max_entries=int(arguments.get("max_entries", 200)),
            )
        if tool_name == "read_repo_file":
            if "path" not in arguments or not str(arguments.get("path", "")).strip():
                return {"error": "Missing required argument: path"}
            return read_repo_file(
                workspace_dir,
                path=str(arguments["path"]),
                start_line=int(arguments.get("start_line", 1)),
                end_line=int(arguments.get("end_line", 200)),
            )
        return {"error": f"Unknown tool: {tool_name}"}
    except PermissionError as exc:
        return {"error": str(exc), "blocked": True}
    except Exception as exc:
        return {"error": f"Tool execution error: {exc}"}


def _repo_tool_specs_responses() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": "list_repo_files",
            "description": "List repository files read-only inside the target workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "subpath": {
                        "type": "string",
                        "description": "Relative directory inside workspace (default '.').",
                    },
                    "max_entries": {
                        "type": "integer",
                        "description": "Maximum number of file paths to return (default 200).",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
        {
            "type": "function",
            "name": "read_repo_file",
            "description": "Read lines from a repository file read-only inside the target workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative file path inside workspace.",
                    },
                    "start_line": {
                        "type": "integer",
                        "description": "1-based start line (default 1).",
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "1-based inclusive end line (default 200).",
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    ]


def _repo_tool_specs_chat() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": spec["name"],
                "description": spec["description"],
                "parameters": spec["parameters"],
            },
        }
        for spec in _repo_tool_specs_responses()
    ]


def _parse_http_usage(payload: Mapping[str, Any]) -> TokenUsage:
    usage_obj = payload.get("usage")
    if not isinstance(usage_obj, Mapping):
        return TokenUsage()

    input_tokens = int(
        usage_obj.get("input_tokens")
        or usage_obj.get("prompt_tokens")
        or 0
    )
    input_details = usage_obj.get("input_tokens_details")
    prompt_details = usage_obj.get("prompt_tokens_details")
    cached_tokens = 0
    if isinstance(input_details, Mapping):
        cached_tokens = int(input_details.get("cached_tokens") or 0)
    elif isinstance(prompt_details, Mapping):
        cached_tokens = int(prompt_details.get("cached_tokens") or 0)
    if cached_tokens == 0:
        cached_tokens = int(
            usage_obj.get("cached_tokens")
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


def _extract_responses_text(data: Mapping[str, Any]) -> str:
    direct = data.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct

    parts: list[str] = []
    output_items = data.get("output")
    if isinstance(output_items, list):
        for item in output_items:
            if not isinstance(item, Mapping):
                continue
            if item.get("type") == "message":
                content = item.get("content")
                if isinstance(content, str) and content:
                    parts.append(content)
                elif isinstance(content, list):
                    for block in content:
                        if isinstance(block, Mapping):
                            text = block.get("text") or block.get("output_text")
                            if isinstance(text, str) and text:
                                parts.append(text)
    return "".join(parts)


def _extract_responses_tool_calls(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    output_items = data.get("output")
    if not isinstance(output_items, list):
        return calls
    for item in output_items:
        if not isinstance(item, Mapping):
            continue
        if item.get("type") == "function_call":
            calls.append(
                {
                    "call_id": str(item.get("call_id") or item.get("id") or f"call_{len(calls)}"),
                    "name": str(item.get("name") or ""),
                    "arguments": item.get("arguments", "{}"),
                }
            )
    return calls


def _extract_chat_content(message: Mapping[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


def _parse_tool_arguments(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, Mapping):
        return dict(raw_args)
    if isinstance(raw_args, str) and raw_args.strip():
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return {}
    return {}


@dataclass(slots=True)
class _HttpTurnResult:
    text: str
    usage: TokenUsage
    elapsed_sec: float


class OpenAiHttpProvider(SeatProvider):
    """OpenAI-compatible async HTTP provider supporting Responses & Chat Completions."""

    def __init__(
        self,
        seat: SeatConfig,
        provider_config: HttpProviderConfig,
        *,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        max_retries: int = 2,
        base_backoff_sec: float = 0.5,
        max_tool_steps: int = 4,
    ) -> None:
        super().__init__(seat)
        self.provider_config: HttpProviderConfig = provider_config
        self._external_client: httpx.AsyncClient | None = client
        self._transport: httpx.AsyncBaseTransport | None = transport
        self.max_retries: int = max(0, max_retries)
        self.base_backoff_sec: float = max(0.0, base_backoff_sec)
        self.max_tool_steps: int = max(0, max_tool_steps)
        self._system_prompt: str = (
            f"You are {seat.display_name} ({seat.model_id}), a council architecture seat. "
            f"Role: {seat.role_title or 'Architecture Reviewer'}. "
            "Use the read-only repository tools (`list_repo_files`, `read_repo_file`) when you "
            "need to inspect local source files before answering. Never fabricate file contents."
        )
        self._chat_history: list[dict[str, Any]] = [
            {"role": "system", "content": self._system_prompt}
        ]

    def _build_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        # Read secret exclusively from the configured environment variable name
        api_key = os.environ.get(self.provider_config.api_key_env, "")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def _endpoint_url(self) -> str:
        base = self.provider_config.base_url.rstrip("/")
        if self.provider_config.wire_api == "chat_completions":
            return f"{base}/chat/completions"
        return f"{base}/responses"

    @asynccontextmanager
    async def _get_client(self) -> AsyncIterator[httpx.AsyncClient]:
        if self._external_client is not None:
            yield self._external_client
            return
        timeout = httpx.Timeout(
            self.provider_config.timeout_sec,
            connect=min(30.0, self.provider_config.timeout_sec),
        )
        async with httpx.AsyncClient(timeout=timeout, transport=self._transport) as client:
            yield client

    async def _post_json_with_retries(
        self,
        client: httpx.AsyncClient,
        url: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = await client.post(
                    url,
                    headers=self._build_headers(),
                    json=payload,
                )
            except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(self.base_backoff_sec * (2**attempt))
                    continue
                raise ProviderError(
                    f"OpenAiHttpProvider ({self.seat.seat_id}) network error after "
                    f"{attempt + 1} attempts: {exc}"
                ) from exc

            if response.status_code in RETRYABLE_STATUS_CODES:
                if attempt < self.max_retries:
                    await asyncio.sleep(self.base_backoff_sec * (2**attempt))
                    continue
                raise ProviderError(
                    f"OpenAiHttpProvider ({self.seat.seat_id}) HTTP {response.status_code} "
                    f"after {attempt + 1} attempts: {response.text[:300]}"
                )

            if response.status_code >= 400:
                raise ProviderError(
                    f"OpenAiHttpProvider ({self.seat.seat_id}) HTTP {response.status_code}: "
                    f"{response.text[:300]}"
                )

            try:
                data = response.json()
            except ValueError as exc:
                raise ProviderError(
                    f"OpenAiHttpProvider ({self.seat.seat_id}) returned invalid JSON: {exc}"
                ) from exc

            if not isinstance(data, dict):
                raise ProviderError(
                    f"OpenAiHttpProvider ({self.seat.seat_id}) expected JSON object response"
                )
            return data

        raise ProviderError(
            f"OpenAiHttpProvider ({self.seat.seat_id}) request failed: {last_exc}"
        )

    async def _invoke_responses(
        self,
        client: httpx.AsyncClient,
        prompt: str,
        workspace_dir: Path,
        *,
        schema: dict[str, Any] | None = None,
        schema_name: str = "structured_output",
        heartbeat: HeartbeatCallback | None = None,
        use_remote_session: bool = True,
    ) -> _HttpTurnResult:
        start = time.monotonic()
        url = self._endpoint_url()
        turn_usage = TokenUsage()
        prev_response_id: str | None = (
            self.remote_session_id if use_remote_session else None
        )
        current_input: Any = prompt
        tool_steps = 0
        tools_spec = _repo_tool_specs_responses()

        while True:
            allow_tools = tool_steps < self.max_tool_steps
            payload: dict[str, Any] = {
                "model": self.seat.model_id,
                "instructions": self._system_prompt,
                "input": current_input,
            }
            if prev_response_id:
                payload["previous_response_id"] = prev_response_id
            if allow_tools:
                payload["tools"] = tools_spec
            if schema is not None:
                payload["text"] = {
                    "format": {
                        "type": "json_schema",
                        "name": schema_name,
                        "strict": True,
                        "schema": schema,
                    }
                }

            data = await self._post_json_with_retries(client, url, payload)
            turn_usage = turn_usage.add(_parse_http_usage(data))

            resp_id = data.get("id")
            if isinstance(resp_id, str) and resp_id.strip():
                prev_response_id = resp_id.strip()

            tool_calls = _extract_responses_tool_calls(data)
            if tool_calls and allow_tools:
                tool_steps += 1
                tool_outputs: list[dict[str, Any]] = []
                for tc in tool_calls:
                    t_name = tc["name"]
                    t_args = _parse_tool_arguments(tc["arguments"])
                    arg_preview = str(t_args.get("path") or t_args.get("subpath") or ".")
                    await self._emit_heartbeat(
                        heartbeat,
                        f"调用只读工具 {t_name}({arg_preview})",
                    )
                    tool_result = execute_repo_tool(workspace_dir, t_name, t_args)
                    tool_outputs.append(
                        {
                            "type": "function_call_output",
                            "call_id": tc["call_id"],
                            "output": json.dumps(tool_result, ensure_ascii=False),
                        }
                    )
                if prev_response_id:
                    current_input = tool_outputs
                else:
                    # Stateless mock fallback when server does not issue response IDs
                    current_input = [
                        {"role": "user", "content": prompt},
                        *tool_outputs,
                    ]
                continue

            if tool_calls and not allow_tools:
                # Exhausted tool step budget without text; force final non-tool completion
                final_payload: dict[str, Any] = {
                    "model": self.seat.model_id,
                    "instructions": self._system_prompt,
                    "input": "Tool step budget reached. Provide your final response now based on gathered evidence.",
                }
                if prev_response_id:
                    final_payload["previous_response_id"] = prev_response_id
                if schema is not None:
                    final_payload["text"] = {
                        "format": {
                            "type": "json_schema",
                            "name": schema_name,
                            "strict": True,
                            "schema": schema,
                        }
                    }
                data = await self._post_json_with_retries(client, url, final_payload)
                turn_usage = turn_usage.add(_parse_http_usage(data))
                resp_id = data.get("id")
                if isinstance(resp_id, str) and resp_id.strip():
                    prev_response_id = resp_id.strip()

            text = _extract_responses_text(data)
            if not text.strip():
                raise ProviderError(
                    f"OpenAiHttpProvider ({self.seat.seat_id}) received empty /responses text"
                )

            if use_remote_session and prev_response_id:
                self.remote_session_id = prev_response_id
            self._record_usage(turn_usage)
            return _HttpTurnResult(
                text=text,
                usage=turn_usage,
                elapsed_sec=time.monotonic() - start,
            )

    async def _invoke_chat_completions(
        self,
        client: httpx.AsyncClient,
        prompt: str,
        workspace_dir: Path,
        *,
        schema: dict[str, Any] | None = None,
        schema_name: str = "structured_output",
        heartbeat: HeartbeatCallback | None = None,
        use_remote_session: bool = True,
    ) -> _HttpTurnResult:
        start = time.monotonic()
        url = self._endpoint_url()
        turn_usage = TokenUsage()
        messages: list[dict[str, Any]] = (
            list(self._chat_history)
            if use_remote_session
            else [{"role": "system", "content": self._system_prompt}]
        )
        messages.append({"role": "user", "content": prompt})

        tool_steps = 0
        tools_spec = _repo_tool_specs_chat()

        while True:
            allow_tools = tool_steps < self.max_tool_steps
            payload: dict[str, Any] = {
                "model": self.seat.model_id,
                "messages": messages,
            }
            if allow_tools:
                payload["tools"] = tools_spec
            if schema is not None:
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": schema_name,
                        "strict": True,
                        "schema": schema,
                    },
                }

            data = await self._post_json_with_retries(client, url, payload)
            turn_usage = turn_usage.add(_parse_http_usage(data))

            choices = data.get("choices")
            if not isinstance(choices, list) or not choices:
                raise ProviderError(
                    f"OpenAiHttpProvider ({self.seat.seat_id}) returned no choices"
                )
            message = choices[0].get("message")
            if not isinstance(message, Mapping):
                raise ProviderError(
                    f"OpenAiHttpProvider ({self.seat.seat_id}) returned malformed message"
                )

            raw_tool_calls = message.get("tool_calls")
            if isinstance(raw_tool_calls, list) and raw_tool_calls and allow_tools:
                tool_steps += 1
                messages.append(dict(message))
                for idx, tc in enumerate(raw_tool_calls):
                    if not isinstance(tc, Mapping):
                        continue
                    tc_id = str(tc.get("id") or f"call_{tool_steps}_{idx}")
                    fn = tc.get("function")
                    if not isinstance(fn, Mapping):
                        continue
                    t_name = str(fn.get("name") or "")
                    t_args = _parse_tool_arguments(fn.get("arguments"))
                    arg_preview = str(t_args.get("path") or t_args.get("subpath") or ".")
                    await self._emit_heartbeat(
                        heartbeat,
                        f"调用只读工具 {t_name}({arg_preview})",
                    )
                    tool_result = execute_repo_tool(workspace_dir, t_name, t_args)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "content": json.dumps(tool_result, ensure_ascii=False),
                        }
                    )
                continue

            if isinstance(raw_tool_calls, list) and raw_tool_calls and not allow_tools:
                messages.append(
                    {
                        "role": "user",
                        "content": "Tool step budget reached. Provide your final response now.",
                    }
                )
                final_payload: dict[str, Any] = {
                    "model": self.seat.model_id,
                    "messages": messages,
                }
                if schema is not None:
                    final_payload["response_format"] = {
                        "type": "json_schema",
                        "json_schema": {
                            "name": schema_name,
                            "strict": True,
                            "schema": schema,
                        },
                    }
                data = await self._post_json_with_retries(client, url, final_payload)
                turn_usage = turn_usage.add(_parse_http_usage(data))
                choices = data.get("choices") or []
                message = choices[0].get("message", {}) if choices else {}

            text = _extract_chat_content(message)
            if not text.strip():
                raise ProviderError(
                    f"OpenAiHttpProvider ({self.seat.seat_id}) received empty /chat/completions content"
                )

            messages.append({"role": "assistant", "content": text})
            if use_remote_session:
                self._chat_history = messages
            self._record_usage(turn_usage)
            return _HttpTurnResult(
                text=text,
                usage=turn_usage,
                elapsed_sec=time.monotonic() - start,
            )

    async def _invoke(
        self,
        prompt: str,
        workspace_dir: Path,
        *,
        schema: dict[str, Any] | None = None,
        schema_name: str = "structured_output",
        heartbeat: HeartbeatCallback | None = None,
        use_remote_session: bool = True,
    ) -> _HttpTurnResult:
        workspace = Path(workspace_dir)
        await self._emit_heartbeat(
            heartbeat,
            f"请求 HTTP 通道 ({self.provider_config.name}/{self.provider_config.wire_api})",
        )
        async with self._get_client() as client:
            if self.provider_config.wire_api == "chat_completions":
                return await self._invoke_chat_completions(
                    client,
                    prompt,
                    workspace,
                    schema=schema,
                    schema_name=schema_name,
                    heartbeat=heartbeat,
                    use_remote_session=use_remote_session,
                )
            return await self._invoke_responses(
                client,
                prompt,
                workspace,
                schema=schema,
                schema_name=schema_name,
                heartbeat=heartbeat,
                use_remote_session=use_remote_session,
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
            schema_name="council_ballot",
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
            schema_name="probe_audit_result",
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
