"""Headless `claude --bare` coder provider with 4-tier DeepSeek route auto-failover."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from council.config import (
    DEFAULT_DEEPSEEK_ROUTES,
    DeepSeekRouteConfig,
    resolve_route_secret,
)
from council.providers.base import (
    HeartbeatCallback,
    ProviderError,
    _run_process,
)
from council.schemas import TokenUsage

_DISALLOWED_GIT_REMOTE_TOOLS = "Bash(git push*),Bash(git remote*),Bash(gh pr*)"


def scrub_secrets(text: str, secrets: Sequence[str]) -> str:
    """Redact any non-empty secret string from diagnostic/error messages."""
    cleaned = text
    for sec in secrets:
        if sec and len(sec) >= 4 and sec in cleaned:
            cleaned = cleaned.replace(sec, "[REDACTED]")
    return cleaned


@dataclass(slots=True)
class SelectedDeepSeekRoute:
    """Resolved DeepSeek route selected for a coding turn (secret held strictly in memory)."""

    route: DeepSeekRouteConfig
    resolved_env_name: str
    secret_value: str
    probed_reachable: bool = False
    latency_ms: float = 0.0


@dataclass(slots=True)
class ClaudeCoderTurnResult:
    """Output of a headless `claude --bare -p` coding turn inside a Git worktree."""

    summary_text: str
    session_id: str | None
    route_name: str
    base_url: str
    usage: TokenUsage
    elapsed_sec: float


class SmartDeepSeekRouter:
    """Probes and selects the highest-priority reachable DeepSeek Anthropic-compatible route."""

    def __init__(
        self,
        routes: Sequence[DeepSeekRouteConfig] | None = None,
        *,
        http_transport: httpx.AsyncBaseTransport | None = None,
        probe_timeout_sec: float = 1.2,
        env: Mapping[str, str] | None = None,
        dns_resolver: Callable[[str], str] | None = None,
    ) -> None:
        raw_routes = list(routes) if routes is not None else list(DEFAULT_DEEPSEEK_ROUTES)
        self.routes: list[DeepSeekRouteConfig] = sorted(
            (r.model_copy(deep=True) for r in raw_routes),
            key=lambda r: (r.priority, r.name),
        )
        self.http_transport = http_transport
        self.probe_timeout_sec = max(0.1, float(probe_timeout_sec))
        self.env: Mapping[str, str] | None = env
        self.dns_resolver = dns_resolver

    def _collect_known_secrets(self) -> list[str]:
        source = os.environ if self.env is None else self.env
        found: list[str] = []
        for route in self.routes:
            _, val = resolve_route_secret(route, env=source)
            if val and val not in found:
                found.append(val)
        return found

    async def _probe_one(self, route: DeepSeekRouteConfig) -> dict[str, Any]:
        source = os.environ if self.env is None else self.env
        resolved_env, secret_val = resolve_route_secret(route, env=source)
        api_key_present = bool(secret_val)
        secrets = [secret_val] if secret_val else []

        if not api_key_present:
            return {
                "name": route.name,
                "label": route.label or route.name,
                "priority": route.priority,
                "anthropic_base_url": route.anthropic_base_url,
                "openai_base_url": route.openai_base_url,
                "api_key_env": route.api_key_env,
                "resolved_key_env": resolved_env,
                "api_key_present": False,
                "reachable": False,
                "available": False,
                "status_code": None,
                "latency_ms": 0.0,
                "detail": f"未设置环境变量 {route.api_key_env}",
            }

        probe_url = f"{route.openai_base_url.rstrip('/')}/models"
        headers: dict[str, str] = {}
        if api_key_present:
            headers["Authorization"] = f"Bearer {secret_val}"
            headers["x-api-key"] = secret_val

        reachable = False
        available = False
        status_code: int | None = None
        detail = ""
        t0 = time.monotonic()

        try:
            is_https = probe_url.lower().startswith("https://")
            effective_total = max(self.probe_timeout_sec, 3.5) if is_https else self.probe_timeout_sec
            effective_connect = min(2.5 if is_https else 0.9, effective_total)
            timeout = httpx.Timeout(
                effective_total,
                connect=effective_connect,
            )
            async with httpx.AsyncClient(
                timeout=timeout,
                transport=self.http_transport,
                trust_env=False,
            ) as client:
                resp = await client.get(probe_url, headers=headers)
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            status_code = resp.status_code
            reachable = status_code < 500
            if status_code == 200:
                available = api_key_present
                detail = (
                    f"HTTP 200 连通就绪 ({latency_ms}ms)"
                    if api_key_present
                    else f"端点可达 ({latency_ms}ms)，缺少环境变量 {route.api_key_env}"
                )
            elif status_code in (401, 403):
                available = False
                detail = (
                    f"HTTP {status_code} 鉴权未通过"
                    if api_key_present
                    else f"端点可达，缺少环境变量 {route.api_key_env}"
                )
            elif status_code in (404, 405):
                # Some Anthropic/relay gateways do not expose GET /v1/models
                available = api_key_present
                detail = (
                    f"网关可达 HTTP {status_code} ({latency_ms}ms)"
                    if api_key_present
                    else f"网关可达 HTTP {status_code}，缺少环境变量 {route.api_key_env}"
                )
            else:
                available = False
                detail = f"HTTP {status_code}"
        except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError, httpx.HTTPError) as exc:
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            reachable = False
            available = False
            raw_err = str(exc).strip() or type(exc).__name__
            safe_err = scrub_secrets(raw_err, secrets)
            detail = f"不可达 ({raw_err and safe_err[:80]})"

        return {
            "name": route.name,
            "label": route.label or route.name,
            "priority": route.priority,
            "anthropic_base_url": route.anthropic_base_url,
            "openai_base_url": route.openai_base_url,
            "api_key_env": route.api_key_env,
            "resolved_key_env": resolved_env,
            "api_key_present": api_key_present,
            "reachable": reachable,
            "available": available,
            "status_code": status_code,
            "latency_ms": latency_ms,
            "detail": scrub_secrets(detail, secrets),
        }

    async def probe_all_routes(self) -> list[dict[str, Any]]:
        """Concurrently probe all configured DeepSeek routes with zero plaintext secret exposure."""
        if not self.routes:
            return []
        results = await asyncio.gather(*(self._probe_one(r) for r in self.routes))
        return list(results)

    async def select_active_route(self) -> SelectedDeepSeekRoute:
        """Select the highest-priority working route with a configured API key environment variable."""
        source = os.environ if self.env is None else self.env
        if not self.routes:
            raise ProviderError("No DeepSeek routes configured for Stage 3 coding")

        probe_results = await self.probe_all_routes()
        by_name = {item["name"]: item for item in probe_results}

        # Tier 1: Reachable AND authenticated/available.
        # Promote genuine low-latency local LAN/Wi-Fi routes (<80ms and not Mihomo Fake-IP 198.18.0.0/15)
        # ahead of higher-latency SSH tunnels (so taking the laptop to the office auto-picks <15ms LAN
        # even if the home 127.0.0.1:48800 tunnel is still open), while at home keeping priority=1
        # `127.0.0.1:48800` ahead of Fake-IP SOCKS-hairpinned `ssgw.hygon.cn`.
        tier1_candidates: list[tuple[tuple[int, int, float], SelectedDeepSeekRoute]] = []
        for route in self.routes:
            info = by_name[route.name]
            resolved_env, secret_val = resolve_route_secret(route, env=source)
            if info["available"] and secret_val:
                lat = float(info["latency_ms"])
                from urllib.parse import urlparse
                import socket

                host = (urlparse(route.anthropic_base_url).hostname or "").lower()
                is_loopback = host in ("127.0.0.1", "localhost", "::1")
                is_fake_ip = False
                resolver = self.dns_resolver or (socket.gethostbyname if self.http_transport is None else None)
                if resolver is not None and host and not is_loopback:
                    try:
                        resolved_ip = resolver(host)
                        is_fake_ip = resolved_ip.startswith("198.18.") or resolved_ip.startswith("198.19.")
                    except OSError:
                        is_fake_ip = False

                # Sort tier:
                #   0 = Genuine local office LAN / Wi-Fi (<80ms, non-loopback, real non-Fake-IP)
                #   1 = Normal configured routes (127.0.0.1:48800 tunnel beats public CF relay by priority)
                #   2 = Fake-IP SOCKS-hairpinned intranet hostname when away from office LAN
                if is_fake_ip:
                    net_tier = 2
                    sort_key: tuple[int, float, int] = (net_tier, float(route.priority), int(lat))
                elif not is_loopback and lat < 80.0 and not route.anthropic_base_url.lower().startswith("https://"):
                    net_tier = 0
                    sort_key = (net_tier, lat, route.priority)
                else:
                    net_tier = 1
                    sort_key = (net_tier, float(route.priority), int(lat))

                cand = SelectedDeepSeekRoute(
                    route=route,
                    resolved_env_name=resolved_env,
                    secret_value=secret_val,
                    probed_reachable=True,
                    latency_ms=lat,
                )
                tier1_candidates.append((sort_key, cand))
        if tier1_candidates:
            tier1_candidates.sort(key=lambda item: item[0])
            return tier1_candidates[0][1]

        # Tier 2: Has API key set in environment (even if GET /v1/models timed out or was blocked)
        for route in self.routes:
            info = by_name[route.name]
            resolved_env, secret_val = resolve_route_secret(route, env=source)
            if secret_val:
                return SelectedDeepSeekRoute(
                    route=route,
                    resolved_env_name=resolved_env,
                    secret_value=secret_val,
                    probed_reachable=bool(info["reachable"]),
                    latency_ms=float(info["latency_ms"]),
                )

        expected_envs = sorted({r.api_key_env for r in self.routes} | {"DEEPSEEK_API_KEY"})
        raise ProviderError(
            "Stage 3 DeepSeek 编码器未检测到可用的密钥环境变量。请先在终端导出环境变量："
            f"{' 或 '.join(expected_envs)}（严禁将明文密钥写入仓库配置文件）。"
        )


def _parse_claude_usage(payload: Mapping[str, Any]) -> TokenUsage:
    usage_obj = payload.get("usage")
    if not isinstance(usage_obj, Mapping):
        msg = payload.get("message")
        if isinstance(msg, Mapping):
            usage_obj = msg.get("usage")
    if not isinstance(usage_obj, Mapping):
        return TokenUsage()

    raw_input = int(usage_obj.get("input_tokens") or usage_obj.get("prompt_tokens") or 0)
    cache_read = int(
        usage_obj.get("cache_read_input_tokens")
        or usage_obj.get("cached_tokens")
        or 0
    )
    cache_create = int(usage_obj.get("cache_creation_input_tokens") or 0)
    output_tokens = int(usage_obj.get("output_tokens") or usage_obj.get("completion_tokens") or 0)
    # Anthropic usage reports uncached input_tokens separately from cache_read_input_tokens.
    total_input = raw_input + cache_read + cache_create if cache_read > 0 else raw_input
    return TokenUsage(
        input_tokens=total_input,
        cached_tokens=cache_read,
        output_tokens=output_tokens,
    )


def _format_claude_tool_heartbeat(content_block: Mapping[str, Any]) -> str | None:
    b_type = str(content_block.get("type") or "")
    if b_type == "thinking":
        return "DeepSeek Flash Max 深度思考规划代码改动中..."
    if b_type != "tool_use":
        return None
    name = str(content_block.get("name") or "tool").strip()
    inp = content_block.get("input")
    if isinstance(inp, Mapping):
        file_path = inp.get("file_path") or inp.get("path") or inp.get("pattern")
        if isinstance(file_path, str) and file_path.strip():
            return f"调用编码工具: {name} ({file_path.strip()[:120]})"
        cmd = inp.get("command")
        if isinstance(cmd, str) and cmd.strip():
            return f"执行沙箱检查: {cmd.strip()[:120]}"
    return f"调用编码工具: {name}"


class ClaudeBareCoderProvider:
    """Headless `claude --bare -p` coding driver isolated from user `~/.claude/settings.json`."""

    def __init__(
        self,
        *,
        coder_model: str = "deepseek-flash",
        coder_effort: str = "max",
        router: SmartDeepSeekRouter | None = None,
        binary: str | Sequence[str] = "claude",
        timeout_sec: float = 3600.0,
        idle_timeout_sec: float | None = 600.0,
        env: Mapping[str, str] | None = None,
        seat_id: str = "deepseek_coder",
    ) -> None:
        self.coder_model = coder_model.strip() or "deepseek-flash"
        self.coder_effort = coder_effort.strip() or "max"
        self.seat_id = seat_id
        self._binary_prefix: list[str] = (
            [binary] if isinstance(binary, str) else list(binary)
        )
        if not self._binary_prefix:
            raise ValueError("binary must not be empty")
        self.timeout_sec = float(timeout_sec)
        self.idle_timeout_sec = float(idle_timeout_sec) if idle_timeout_sec is not None else None
        self.env: dict[str, str] | None = dict(env) if env is not None else None
        self.router = router or SmartDeepSeekRouter(env=self.env)
        self.remote_session_id: str | None = None
        self.usage: TokenUsage = TokenUsage()

    def build_argv(
        self,
        prompt: str,
        worktree_dir: Path,
        *,
        session_id: str | None = None,
        use_remote_session: bool = True,
    ) -> list[str]:
        """Build exact `claude --bare -p` argv with optional `--resume` for bugfix loops."""
        safe_prompt = f"编码任务：\n{prompt}" if prompt.lstrip().startswith("/") else prompt
        argv: list[str] = [
            *self._binary_prefix,
            "--bare",
            "-p",
            "--model",
            self.coder_model,
            "--effort",
            self.coder_effort,
            "--permission-mode",
            "bypassPermissions",
            "--add-dir",
            str(worktree_dir),
            "--disallowed-tools",
            _DISALLOWED_GIT_REMOTE_TOOLS,
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        resume_id = (
            session_id
            if session_id is not None
            else (self.remote_session_id if use_remote_session else None)
        )
        if resume_id:
            argv.extend(["--resume", resume_id])
        argv.append(safe_prompt)
        return argv

    def build_isolated_env(self, selected: SelectedDeepSeekRoute) -> dict[str, str]:
        """Construct an in-memory subprocess env dictionary free of global Claude auth & proxy conflicts."""
        base_env = dict(os.environ if self.env is None else self.env)
        # Prevent Claude Code auth-conflict warning by clearing ANTHROPIC_AUTH_TOKEN in --bare mode
        base_env.pop("ANTHROPIC_AUTH_TOKEN", None)
        # Prevent stale local HTTP_PROXY (e.g. Clash 127.0.0.1:7897) from blackholing intranet/tunnel DeepSeek calls
        for proxy_key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            base_env.pop(proxy_key, None)
        base_env["NO_PROXY"] = "*"
        base_env["no_proxy"] = "*"
        base_env["ANTHROPIC_BASE_URL"] = selected.route.anthropic_base_url.rstrip("/")
        base_env["ANTHROPIC_API_KEY"] = selected.secret_value
        base_env["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"] = "1"
        base_env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
        return base_env

    async def _emit_heartbeat(
        self,
        cb: HeartbeatCallback | None,
        message: str,
    ) -> None:
        if cb is None or not message.strip():
            return
        res = cb(self.seat_id, message.strip())
        if inspect.isawaitable(res):
            await res

    async def run_coding_turn(
        self,
        prompt: str,
        worktree_dir: Path,
        *,
        heartbeat: HeartbeatCallback | None = None,
        use_remote_session: bool = True,
    ) -> ClaudeCoderTurnResult:
        """Execute one coding or hotfix pass inside `worktree_dir` via selected DeepSeek route."""
        selected = await self.router.select_active_route()
        secrets_to_scrub = [selected.secret_value]
        await self._emit_heartbeat(
            heartbeat,
            f"已选定 DeepSeek 路由 [{selected.route.name}] ({selected.route.anthropic_base_url}) · 模型={self.coder_model} ({self.coder_effort})",
        )

        captured_session_id: str | None = None
        last_assistant_text = ""
        result_text = ""
        result_is_error = False
        last_error_msg = ""
        turn_usage = TokenUsage()
        saw_result_usage = False

        async def _on_stdout_line(line: str) -> None:
            nonlocal captured_session_id, last_assistant_text, result_text
            nonlocal result_is_error, last_error_msg, turn_usage, saw_result_usage
            stripped = line.strip()
            if not stripped:
                return
            try:
                event = json.loads(stripped)
            except json.JSONDecodeError:
                return
            if not isinstance(event, dict):
                return

            sid = event.get("session_id")
            if isinstance(sid, str) and sid.strip():
                captured_session_id = sid.strip()

            ev_type = str(event.get("type") or "")
            if ev_type == "system" and event.get("subtype") == "init":
                short_id = f" ({captured_session_id[:8]})" if captured_session_id else ""
                await self._emit_heartbeat(
                    heartbeat,
                    f"已连接 claude --bare 编码沙箱{short_id}",
                )
                return

            if ev_type == "assistant":
                msg = event.get("message")
                if isinstance(msg, Mapping):
                    content = msg.get("content")
                    if isinstance(content, list):
                        text_parts: list[str] = []
                        for block in content:
                            if isinstance(block, Mapping):
                                hb = _format_claude_tool_heartbeat(block)
                                if hb:
                                    await self._emit_heartbeat(heartbeat, hb)
                                if block.get("type") == "text":
                                    txt = block.get("text")
                                    if isinstance(txt, str) and txt.strip():
                                        text_parts.append(txt)
                        if text_parts:
                            last_assistant_text = "\n".join(text_parts).strip()
                return

            if ev_type == "result":
                result_is_error = bool(event.get("is_error"))
                res_val = event.get("result")
                if isinstance(res_val, str) and res_val.strip():
                    result_text = res_val.strip()
                err_val = event.get("error")
                if err_val:
                    last_error_msg = str(err_val)
                parsed_u = _parse_claude_usage(event)
                if parsed_u.input_tokens > 0 or parsed_u.output_tokens > 0:
                    turn_usage = parsed_u
                    saw_result_usage = True
                return

            if ev_type == "error":
                err_val = event.get("error") or event.get("message")
                if err_val:
                    last_error_msg = str(err_val)

        argv = self.build_argv(
            prompt,
            Path(worktree_dir),
            use_remote_session=use_remote_session,
        )
        isolated_env = self.build_isolated_env(selected)

        start = time.monotonic()
        proc_kwargs: dict[str, Any] = {
            "cwd": Path(worktree_dir),
            "timeout_sec": self.timeout_sec,
            "env": isolated_env,
            "on_stdout_line": _on_stdout_line,
        }
        if self.idle_timeout_sec is not None:
            proc_kwargs["idle_timeout_sec"] = self.idle_timeout_sec

        proc_res = await _run_process(argv, **proc_kwargs)
        elapsed = getattr(proc_res, "elapsed_sec", round(time.monotonic() - start, 3))

        # Fallback when `--output-format json` or single JSON blob is returned
        if not result_text and not last_assistant_text and proc_res.stdout.strip():
            raw_out = proc_res.stdout.strip()
            try:
                whole = json.loads(raw_out)
                if isinstance(whole, dict):
                    if isinstance(whole.get("session_id"), str):
                        captured_session_id = whole["session_id"].strip()
                    result_is_error = bool(whole.get("is_error"))
                    if isinstance(whole.get("result"), str):
                        result_text = whole["result"].strip()
                    elif isinstance(whole.get("response"), str):
                        result_text = whole["response"].strip()
                    if not saw_result_usage:
                        turn_usage = _parse_claude_usage(whole)
            except json.JSONDecodeError:
                if proc_res.exit_code == 0:
                    result_text = raw_out

        final_summary = scrub_secrets(result_text or last_assistant_text, secrets_to_scrub)

        if proc_res.timed_out:
            raise ProviderError(
                f"ClaudeBareCoderProvider ({self.coder_model}) timed out after {elapsed:.1f}s"
            )
        if result_is_error or (proc_res.exit_code != 0 and not final_summary):
            raw_reason = (
                last_error_msg
                or result_text
                or proc_res.stderr.strip()
                or f"exit_code={proc_res.exit_code}"
            )
            safe_reason = scrub_secrets(raw_reason, secrets_to_scrub)
            raise ProviderError(
                f"ClaudeBareCoderProvider ({self.coder_model} via {selected.route.name}) failed: {safe_reason}"
            )

        if use_remote_session and captured_session_id:
            self.remote_session_id = captured_session_id
        self.usage = self.usage.add(turn_usage)

        return ClaudeCoderTurnResult(
            summary_text=final_summary or "已完成沙箱代码修改。",
            session_id=captured_session_id,
            route_name=selected.route.name,
            base_url=selected.route.anthropic_base_url,
            usage=turn_usage,
            elapsed_sec=elapsed,
        )
