"""Local FastAPI server for live SSE War Room, REST control plane, and diagnostics."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import shutil
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field, ValidationError, model_validator

from council.config import (
    DEFAULT_SEATS,
    PRESETS,
    CouncilConfig,
    HttpProviderConfig,
    SeatConfig,
    get_all_seat_catalog,
    load_config,
    resolve_seats,
    save_config,
    to_sanitized_dict,
)
from council.engine.orchestrator import CouncilOrchestrator, adopt_pareto_branch
from council.engine.pipeline import (
    CoderProviderProtocol,
    ForgePipelineOrchestrator,
    apply_forge_to_workspace,
)
from council.process_utils import ProcessResult, run_managed_process
from council.providers import (
    ClaudeBareCoderProvider,
    SeatProvider,
    SmartDeepSeekRouter,
    create_provider,
)
from council.schemas import (
    ChannelType,
    CouncilEvent,
    OutcomeType,
    PipelineStage,
    SeatRuntimeInfo,
    SessionStatus,
)
from council.storage import WAR_ROOM_TEMPLATE_PATH, CouncilStorage, load_war_room_html

_SECRET_FIELD_NAMES = frozenset({"api_key", "secret", "token", "access_token", "password"})
_TERMINAL_SSE_EVENTS = frozenset(
    {
        "session_completed",
        "quorum_paused",
        "forge_paused_pareto",
        "forge_paused_stage1",
        "forge_paused_blueprint",
    }
)

ProviderFactory = Callable[..., SeatProvider]
CoderFactory = Callable[..., CoderProviderProtocol]
ProcessRunnerFn = Callable[..., Awaitable[ProcessResult]]
WhichFn = Callable[[str], str | None]


def _invoke_provider_factory(
    factory: ProviderFactory,
    seat: SeatConfig,
    cfg: CouncilConfig,
) -> SeatProvider:
    """Invoke a provider factory accepting either `(seat)` or `(seat, cfg)`."""
    try:
        sig = inspect.signature(factory)
        params = list(sig.parameters.values())
        positional = [
            p
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        if has_varargs or len(positional) >= 2:
            return factory(seat, cfg)
        return factory(seat)
    except (TypeError, ValueError):
        return factory(seat, cfg)


def normalize_agy_model_id(raw_model_id: str) -> str | None:
    """Normalize an `agy models` raw model identifier to a canonical council model ID."""
    cleaned = raw_model_id.strip().lower()
    if not cleaned:
        return None

    # Canonical prefixes from agy 1.5.22 (`gemini-4-neon-high`, `claude-opus-5-5-high`, etc.)
    if cleaned == "gemini-4-neon" or cleaned.startswith("gemini-4-neon-"):
        return "gemini-4-neon"
    if cleaned == "gemini-4-carbon" or cleaned.startswith("gemini-4-carbon-"):
        return "gemini-4-carbon"
    if cleaned in ("claude-opus-5.5", "claude-opus-5-5") or cleaned.startswith(
        ("claude-opus-5-5-", "claude-opus-5.5-")
    ):
        return "claude-opus-5.5"
    if cleaned in ("claude-sonnet-5.5", "claude-sonnet-5-5") or cleaned.startswith(
        ("claude-sonnet-5-5-", "claude-sonnet-5.5-")
    ):
        return "claude-sonnet-5.5"
    if cleaned == "gemini-4-hydrogen" or cleaned.startswith("gemini-4-hydrogen-"):
        return "gemini-4-hydrogen"
    return cleaned


def parse_agy_models_stdout(stdout: str) -> tuple[list[dict[str, str]], list[str]]:
    """Parse tab-separated `<model_id>\\t<Display Name>` rows from `agy models` stdout.

    On Windows `agy 1.5.22`, `agy models` writes progress to stderr and may exit with rc=1
    while still printing valid `<model_id>\\t<Display Name>` rows to stdout.
    """
    raw_models: list[dict[str, str]] = []
    canonical_models: list[str] = []
    seen_raw: set[str] = set()
    seen_canonical: set[str] = set()

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or "\t" not in line:
            continue
        parts = [p.strip() for p in line.split("\t", 1)]
        model_id = parts[0]
        display_name = parts[1] if len(parts) > 1 else model_id
        # Filter out obvious table headers or malformed tokens with whitespace
        if not model_id or " " in model_id or model_id.lower() in {"id", "model", "model_id"}:
            continue
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$", model_id):
            continue

        canonical = normalize_agy_model_id(model_id)
        if model_id not in seen_raw:
            seen_raw.add(model_id)
            raw_models.append(
                {
                    "id": model_id,
                    "display_name": display_name,
                    "canonical_model": canonical or model_id,
                }
            )
        if canonical and canonical not in seen_canonical:
            seen_canonical.add(canonical)
            canonical_models.append(canonical)

    return raw_models, canonical_models


def _scrub_secret_values(text: str, secret_values: Sequence[str]) -> str:
    """Defense-in-depth scrubbing so env secret values can never leak in error strings."""
    cleaned = text
    for secret in secret_values:
        if secret and len(secret) >= 4 and secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def _first_non_empty_line(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


async def _probe_agy_cli(
    *,
    process_runner: ProcessRunnerFn = run_managed_process,
    which_fn: WhichFn = shutil.which,
    timeout_sec: float = 12.0,
) -> dict[str, Any]:
    """Probe local `agy --version` and `agy models` (handling Windows rc=1 quirk)."""
    binary = which_fn("agy")
    if not binary:
        return {
            "available": False,
            "ok": False,
            "installed": False,
            "path": None,
            "version": "",
            "raw_models": [],
            "canonical_models": [],
            "models_exit_code": None,
            "detail": "未在 PATH 中找到 agy 可执行文件",
        }

    async def _safe_run(argv: list[str], t_sec: float) -> ProcessResult | None:
        try:
            return await process_runner(argv, timeout_sec=t_sec)
        except OSError:
            return None

    ver_res, models_res = await asyncio.gather(
        _safe_run([binary, "--version"], min(timeout_sec, 10.0)),
        _safe_run([binary, "models"], timeout_sec),
    )

    version_str = ""
    version_ok = False
    if ver_res is not None and not ver_res.timed_out:
        candidate = _first_non_empty_line(ver_res.stdout) or _first_non_empty_line(ver_res.stderr)
        if ver_res.exit_code == 0 and candidate:
            version_str = candidate
            version_ok = True
        elif candidate and re.search(r"\d+\.\d+", candidate):
            version_str = candidate

    raw_models: list[dict[str, str]] = []
    canonical_models: list[str] = []
    models_rc: int | None = None
    if models_res is not None:
        models_rc = models_res.exit_code
        raw_models, canonical_models = parse_agy_models_stdout(models_res.stdout)

    # Healthy whenever --version succeeds OR tab-separated models were parsed (even if rc=1 on Windows).
    available = bool(version_ok or canonical_models)

    detail_parts: list[str] = []
    if version_str:
        detail_parts.append(f"v{version_str}" if not version_str.lower().startswith("v") else version_str)
    if canonical_models:
        detail_parts.append(f"发现 {len(canonical_models)} 个模型家族")
    if models_rc is not None and models_rc != 0 and canonical_models:
        detail_parts.append(f"models rc={models_rc} (已容错解析 stdout)")
    elif not available:
        err_hint = ""
        if ver_res is not None and ver_res.stderr.strip():
            err_hint = _first_non_empty_line(ver_res.stderr)
        detail_parts.append(err_hint or "agy 探活未通过")

    return {
        "available": available,
        "ok": available,
        "installed": True,
        "path": binary,
        "version": version_str,
        "raw_models": raw_models,
        "canonical_models": canonical_models,
        "models_exit_code": models_rc,
        "detail": " · ".join(detail_parts) if detail_parts else "就绪",
    }


async def _probe_codex_cli(
    *,
    process_runner: ProcessRunnerFn = run_managed_process,
    which_fn: WhichFn = shutil.which,
    timeout_sec: float = 10.0,
) -> dict[str, Any]:
    """Check the CLI and its offline catalog, without inferring provider access."""
    binary = which_fn("codex")
    info: dict[str, Any] = {
        "available": False,
        "ok": False,
        "installed": bool(binary),
        "path": binary,
        "version": "",
        "canonical_models": [],
        "bundled_catalog_available": False,
        "remote_verified": False,
    }
    if not binary:
        info["detail"] = "未在 PATH 中找到 codex 可执行文件"
        return info

    try:
        res = await process_runner([binary, "--version"], timeout_sec=timeout_sec)
    except OSError:
        info["detail"] = "无法执行 codex --version"
        return info

    version_str = _first_non_empty_line(res.stdout) or _first_non_empty_line(res.stderr)
    if res.timed_out or res.exit_code != 0 or not version_str:
        info["detail"] = "codex 版本检查超时" if res.timed_out else "codex 版本检查失败"
        return info
    info.update(available=True, ok=True, version=version_str)

    # Older CLIs may lack this command. Never return catalog prompts or CLI error output.
    catalog_detail = "内置目录不可用"
    try:
        result = await process_runner(
            [binary, "debug", "models", "--bundled"], timeout_sec=timeout_sec
        )
        if result.timed_out:
            catalog_detail = "内置目录读取超时"
        elif result.exit_code == 0:
            payload = json.loads(result.stdout)
            rows = payload.get("models") if isinstance(payload, dict) else payload
            if isinstance(rows, list):
                slugs = (
                    row["slug"].strip()
                    for row in rows
                    if isinstance(row, dict) and isinstance(row.get("slug"), str)
                )
                info["canonical_models"] = list(dict.fromkeys(slug for slug in slugs if slug))
            if info["canonical_models"]:
                info["bundled_catalog_available"] = True
                catalog_detail = f"内置目录共 {len(info['canonical_models'])} 个模型"
            else:
                catalog_detail = "内置目录无有效模型"
    except OSError:
        pass
    except json.JSONDecodeError:
        catalog_detail = "内置目录格式无法识别"
    info["detail"] = f"{version_str} · 本地 CLI 就绪 · {catalog_detail} · 远端未验证"
    return info


async def _probe_single_http_provider(
    prov: HttpProviderConfig,
    *,
    http_transport: httpx.AsyncBaseTransport | None = None,
    timeout_sec: float = 5.0,
) -> dict[str, Any]:
    """Asynchronously probe one configured OpenAI-compatible HTTP provider without leaking secrets."""
    secret_val = os.environ.get(prov.api_key_env, "")
    api_key_present = bool(secret_val)
    secret_list = [secret_val] if secret_val else []

    probe_url = f"{prov.base_url.rstrip('/')}/models"
    headers: dict[str, str] = {}
    if api_key_present:
        headers["Authorization"] = f"Bearer {secret_val}"

    reachable = False
    ok = False
    status_code: int | None = None
    detail = ""

    try:
        timeout = httpx.Timeout(timeout_sec, connect=min(3.0, timeout_sec))
        async with httpx.AsyncClient(timeout=timeout, transport=http_transport) as client:
            resp = await client.get(probe_url, headers=headers)
        status_code = resp.status_code
        reachable = status_code < 500
        if status_code == 200:
            ok = api_key_present
            detail = "HTTP 200 连通正常" if api_key_present else f"HTTP 200 (缺少环境变量 {prov.api_key_env})"
        elif status_code in (401, 403):
            ok = False
            detail = (
                f"HTTP {status_code} 鉴权未通过"
                if api_key_present
                else f"缺少环境变量 {prov.api_key_env} (HTTP {status_code})"
            )
        elif status_code in (404, 405):
            # Some OpenAI-compatible relays only serve /responses or /chat/completions without /models
            ok = api_key_present
            detail = (
                f"端点可达 (HTTP {status_code})"
                if api_key_present
                else f"端点可达，但缺少环境变量 {prov.api_key_env}"
            )
        else:
            ok = False
            detail = f"HTTP {status_code}"
    except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError, httpx.HTTPError) as exc:
        reachable = False
        ok = False
        safe_err = _scrub_secret_values(str(exc), secret_list)
        detail = f"连接失败: {safe_err[:120]}"

    return {
        "name": prov.name,
        "base_url": prov.base_url,
        "wire_api": prov.wire_api,
        "api_key_env": prov.api_key_env,
        "api_key_present": api_key_present,
        "reachable": reachable,
        "available": ok,
        "ok": ok,
        "status_code": status_code,
        "models": list(prov.models),
        "detail": _scrub_secret_values(detail, secret_list),
    }


async def _probe_claude_cli(
    *,
    process_runner: ProcessRunnerFn = run_managed_process,
    which_fn: WhichFn = shutil.which,
    timeout_sec: float = 8.0,
) -> dict[str, Any]:
    """Probe local `claude --version` for Stage 3 `--bare` DeepSeek coding execution."""
    binary = which_fn("claude")
    if not binary:
        return {
            "available": False,
            "ok": False,
            "installed": False,
            "path": None,
            "version": "",
            "detail": "未在 PATH 中找到 claude 可执行文件 (Stage 3 编码需要 Claude Code CLI)",
        }

    try:
        res = await process_runner([binary, "--version"], timeout_sec=timeout_sec)
    except OSError:
        return {
            "available": False,
            "ok": False,
            "installed": True,
            "path": binary,
            "version": "",
            "detail": "无法执行 claude --version",
        }

    version_str = _first_non_empty_line(res.stdout) or _first_non_empty_line(res.stderr)
    ok = (not res.timed_out) and res.exit_code == 0 and bool(version_str)
    return {
        "available": ok,
        "ok": ok,
        "installed": True,
        "path": binary,
        "version": version_str if ok else "",
        "detail": f"{version_str} · 支持 --bare 无头隔离编码" if ok else "claude 版本检查失败",
    }


async def run_doctor_diagnostics(
    *,
    config_path: Path | None = None,
    process_runner: ProcessRunnerFn = run_managed_process,
    which_fn: WhichFn = shutil.which,
    http_transport: httpx.AsyncBaseTransport | None = None,
    cli_timeout_sec: float = 12.0,
    http_timeout_sec: float = 5.0,
) -> dict[str, Any]:
    """Run async diagnostics across local agy CLI, codex CLI, claude CLI, DeepSeek routes, and HTTP providers."""
    cfg = load_config(config_path)

    agy_task = _probe_agy_cli(
        process_runner=process_runner,
        which_fn=which_fn,
        timeout_sec=cli_timeout_sec,
    )
    codex_task = _probe_codex_cli(
        process_runner=process_runner,
        which_fn=which_fn,
        timeout_sec=min(cli_timeout_sec, 10.0),
    )
    claude_task = _probe_claude_cli(
        process_runner=process_runner,
        which_fn=which_fn,
        timeout_sec=min(cli_timeout_sec, 8.0),
    )
    ds_router = SmartDeepSeekRouter(
        cfg.forge.deepseek_routes,
        http_transport=http_transport,
        probe_timeout_sec=min(1.5, http_timeout_sec),
    )
    ds_task = ds_router.probe_all_routes()
    http_tasks = [
        _probe_single_http_provider(
            prov,
            http_transport=http_transport,
            timeout_sec=http_timeout_sec,
        )
        for prov in cfg.providers
    ]

    results = await asyncio.gather(agy_task, codex_task, claude_task, ds_task, *http_tasks)
    agy_info = results[0]
    codex_info = results[1]
    claude_info = results[2]
    deepseek_routes = list(results[3])
    http_infos = list(results[4:])

    http_by_name = {info["name"]: info for info in http_infos}
    agy_canonical = set(agy_info.get("canonical_models") or [])

    catalog = get_all_seat_catalog(cfg)
    # Expose just the models configured for Council, including custom seat overrides.
    codex_ids = {s.model_id for s in catalog.values() if s.channel == ChannelType.CODEX}
    codex_info["canonical_models"] = [
        model for model in codex_info["canonical_models"] if model in codex_ids
    ]
    bundled = None
    if codex_info["bundled_catalog_available"]:
        bundled = set(codex_info["canonical_models"])
        unlisted = sorted(codex_ids - bundled)
        if unlisted:
            codex_info["detail"] += " · 内置目录未列出 " + ", ".join(unlisted)
    available_seats: list[dict[str, Any]] = []
    unavailable_seats: list[dict[str, Any]] = []

    for seat in catalog.values():
        seat_ready = False
        reason = ""
        if seat.channel == ChannelType.AGY:
            if not agy_info["available"]:
                reason = agy_info["detail"]
            elif not agy_canonical or seat.model_id in agy_canonical:
                seat_ready = True
                reason = "agy CLI 就绪"
            else:
                reason = f"agy models 未列出 {seat.model_id}"
        elif seat.channel == ChannelType.CODEX:
            # A custom relay may serve additional models. Catalog membership is advisory.
            seat_ready = codex_info["available"]
            if not seat_ready:
                reason = codex_info["detail"]
            elif bundled is None:
                reason = "codex CLI 就绪 · 内置目录无法核对 · 远端未验证"
            elif seat.model_id in bundled:
                reason = "codex CLI 就绪 · 内置目录已收录 · 远端未验证"
            else:
                reason = "codex CLI 就绪 · 内置目录未收录 · 远端未验证"
        elif seat.channel == ChannelType.HTTP:
            hp = http_by_name.get(seat.provider_name or "")
            if hp is None:
                reason = f"未找到 HTTP 通道 {seat.provider_name}"
            elif hp["available"]:
                seat_ready = True
                reason = f"HTTP 通道 {hp['name']} 就绪"
            else:
                reason = hp["detail"] or "HTTP 通道不可用"

        entry = {
            "seat_id": seat.seat_id,
            "display_name": seat.display_name,
            "channel": seat.channel.value,
            "model_id": seat.model_id,
            "role_title": seat.role_title,
            "available": seat_ready,
            "reason": reason,
        }
        if seat.channel == ChannelType.CODEX:
            entry["in_bundled_catalog"] = seat.model_id in bundled if bundled is not None else None
            entry["remote_verified"] = codex_info["remote_verified"]
        if seat_ready:
            available_seats.append(entry)
        else:
            unavailable_seats.append(entry)

    available_ids = {s["seat_id"] for s in available_seats}
    presets_status = {
        name: {
            "label": preset.label,
            "seat_ids": list(preset.seat_ids),
            "ready": all(sid in available_ids for sid in preset.seat_ids),
            "missing_seats": [sid for sid in preset.seat_ids if sid not in available_ids],
        }
        for name, preset in PRESETS.items()
    }

    trinity_ready = bool(presets_status.get("trinity-max", {}).get("ready"))
    any_ds_key = any(bool(r.get("api_key_present")) for r in deepseek_routes)
    forge_ready = trinity_ready and bool(agy_info["available"]) and bool(codex_info["available"]) and bool(claude_info["available"]) and any_ds_key

    return {
        "agy": agy_info,
        "codex": codex_info,
        "claude_code": claude_info,
        "deepseek_routes": deepseek_routes,
        "forge_ready": forge_ready,
        "http_providers": http_infos,
        "available_seats": available_seats,
        "unavailable_seats": unavailable_seats,
        "presets": presets_status,
    }


def _strip_secret_fields(obj: Any) -> Any:
    """Recursively strip any raw secret/token/api_key keys from inbound config payloads."""
    if isinstance(obj, list):
        return [_strip_secret_fields(item) for item in obj]
    if isinstance(obj, dict):
        return {
            k: _strip_secret_fields(v)
            for k, v in obj.items()
            if str(k).strip().lower() not in _SECRET_FIELD_NAMES
        }
    return obj


class CreateSessionRequest(BaseModel):
    """POST /api/sessions request body (supports both Stage 1 review and 4-stage forge)."""

    question: str = Field(..., min_length=1)
    workspace_dir: str | None = None
    preset: str | None = None
    custom_seats: list[str] | None = None
    max_rounds: int = Field(default=6, ge=1, le=20)
    out_dir: str | None = None
    mode: Literal["review", "forge"] = "review"
    coder_model: str | None = None
    pause_on_pareto: bool | None = None
    pause_after_stage1: bool | None = None
    pause_after_blueprint: bool | None = None
    max_fix_loops: int = Field(default=3, ge=1, le=10)


class AdoptBranchRequest(BaseModel):
    """POST /api/sessions/{session_id}/adopt-branch request body."""

    branch: Literal["branch_a", "branch_b"] | None = None
    branch_id: Literal["branch_a", "branch_b"] | None = None

    @model_validator(mode="after")
    def _normalize_branch(self) -> AdoptBranchRequest:
        if self.branch is None and self.branch_id is None:
            raise ValueError("Request must include 'branch' ('branch_a' or 'branch_b')")
        if self.branch is None:
            self.branch = self.branch_id
        return self


@dataclass
class SessionEventBus:
    """Per-session event history buffer and live asyncio pub/sub fan-out for SSE."""

    history: list[CouncilEvent] = field(default_factory=list)
    subscribers: set[asyncio.Queue[CouncilEvent | None]] = field(default_factory=set)
    closed: bool = False

    def publish(self, event: CouncilEvent) -> None:
        self.history.append(event)
        for q in list(self.subscribers):
            q.put_nowait(event)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for q in list(self.subscribers):
            q.put_nowait(None)

    def subscribe(self) -> tuple[list[CouncilEvent], asyncio.Queue[CouncilEvent | None] | None]:
        """Atomically snapshot buffered history and register a live queue if still open."""
        snapshot = list(self.history)
        if self.closed:
            return snapshot, None
        q: asyncio.Queue[CouncilEvent | None] = asyncio.Queue()
        self.subscribers.add(q)
        return snapshot, q

    def unsubscribe(self, q: asyncio.Queue[CouncilEvent | None]) -> None:
        self.subscribers.discard(q)


def _format_sse_event(event: CouncilEvent) -> str:
    return f"event: {event.event_type}\ndata: {event.model_dump_json()}\n\n"


def _is_closing_event(event: CouncilEvent) -> bool:
    if event.event_type in _TERMINAL_SSE_EVENTS:
        return True
    if event.event_type == "error" and bool(event.payload.get("fatal")):
        return True
    return False


def _default_coder_factory(coder_model: str, cfg: CouncilConfig) -> CoderProviderProtocol:
    router = SmartDeepSeekRouter(cfg.forge.deepseek_routes)
    return ClaudeBareCoderProvider(
        coder_model=coder_model,
        coder_effort=cfg.forge.coder_effort,
        router=router,
    )


def build_forge_auxiliary_seats(cfg: CouncilConfig) -> tuple[SeatConfig, SeatConfig]:
    """Build Stage 2 (`Gemini 4 Neon xhigh`) and Stage 4 (`GPT-6.3 Astra max`) SeatConfigs."""
    architect_seat = DEFAULT_SEATS["neon"].model_copy(
        update={
            "seat_id": "forge_architect",
            "display_name": "Gemini 4 Neon (XHigh)",
            "model_id": cfg.forge.architect_model,
            "effort": cfg.forge.architect_effort,
            "allow_unsafe_max_effort": True,
            "role_title": "Stage 2 施工图强契约编译官",
        }
    )
    qa_seat = DEFAULT_SEATS["astra"].model_copy(
        update={
            "seat_id": "forge_qa",
            "display_name": "GPT-6.3 Astra (Max QA)",
            "model_id": cfg.forge.qa_model,
            "effort": cfg.forge.qa_effort,
            "allow_unsafe_max_effort": True,
            "role_title": "Stage 4 测改分离对抗验收官",
        }
    )
    return architect_seat, qa_seat


class CouncilAppState:
    """Mutable runtime container attached to a FastAPI application instance."""

    def __init__(
        self,
        *,
        workspace_dir: Path | None = None,
        storage: CouncilStorage | None = None,
        config_path: Path | None = None,
        provider_factory: ProviderFactory | None = None,
        coder_factory: CoderFactory | None = None,
        out_dir: Path | None = None,
        process_runner: ProcessRunnerFn = run_managed_process,
        which_fn: WhichFn = shutil.which,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.workspace_dir: Path = (workspace_dir or Path.cwd()).resolve()
        self._storage: CouncilStorage | None = storage
        self._owns_storage: bool = storage is None
        self.config_path: Path | None = Path(config_path) if config_path is not None else None
        self.provider_factory: ProviderFactory = provider_factory or create_provider
        self.coder_factory: CoderFactory = coder_factory or _default_coder_factory
        self.default_out_dir: Path | None = Path(out_dir) if out_dir is not None else None
        self.process_runner: ProcessRunnerFn = process_runner
        self.which_fn: WhichFn = which_fn
        self.http_transport: httpx.AsyncBaseTransport | None = http_transport

        self.buses: dict[str, SessionEventBus] = {}
        self.tasks: dict[str, asyncio.Task[Any]] = {}
        self.session_out_dirs: dict[str, Path] = {}

    def get_storage(self) -> CouncilStorage:
        if self._storage is None:
            self._storage = CouncilStorage.for_workspace(self.workspace_dir)
            self._owns_storage = True
        return self._storage

    def resolve_session_out_dir(self, session_id: str, workspace_dir: Path, explicit: str | None = None) -> Path:
        if explicit:
            p = Path(explicit)
            return p if p.is_absolute() else (workspace_dir / p).resolve()
        if session_id in self.session_out_dirs:
            return self.session_out_dirs[session_id]
        if self.default_out_dir is not None:
            return self.default_out_dir / session_id
        return workspace_dir / ".council" / session_id

    async def shutdown(self) -> None:
        # Cancel any background tasks still running when the server exits.
        running = [t for t in self.tasks.values() if not t.done()]
        for task in running:
            task.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)
        for bus in self.buses.values():
            bus.close()
        if self._owns_storage and self._storage is not None:
            self._storage.close()
            self._storage = None


def create_app(
    workspace_dir: Path | None = None,
    storage: CouncilStorage | None = None,
    config_path: Path | None = None,
    provider_factory: ProviderFactory | None = None,
    *,
    coder_factory: CoderFactory | None = None,
    out_dir: Path | None = None,
    process_runner: ProcessRunnerFn = run_managed_process,
    which_fn: WhichFn = shutil.which,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Create a configured FastAPI application for the llm-council live War Room."""
    app_state = CouncilAppState(
        workspace_dir=workspace_dir,
        storage=storage,
        config_path=config_path,
        provider_factory=provider_factory,
        coder_factory=coder_factory,
        out_dir=out_dir,
        process_runner=process_runner,
        which_fn=which_fn,
        http_transport=http_transport,
    )

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        try:
            yield
        finally:
            await app_state.shutdown()

    fastapi_app = FastAPI(
        title="llm-council War Room",
        version="0.1.0",
        lifespan=_lifespan,
    )
    fastapi_app.state.council = app_state

    @fastapi_app.get("/", response_class=HTMLResponse)
    async def serve_war_room() -> HTMLResponse:
        return HTMLResponse(
            content=load_war_room_html(),
            media_type="text/html; charset=utf-8",
        )

    @fastapi_app.get("/api/doctor")
    async def api_doctor() -> dict[str, Any]:
        return await run_doctor_diagnostics(
            config_path=app_state.config_path,
            process_runner=app_state.process_runner,
            which_fn=app_state.which_fn,
            http_transport=app_state.http_transport,
        )

    @fastapi_app.get("/api/config")
    async def api_get_config() -> dict[str, Any]:
        cfg = load_config(app_state.config_path)
        return to_sanitized_dict(cfg)

    @fastapi_app.put("/api/config")
    async def api_put_config(raw_body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        if not isinstance(raw_body, dict):
            raise HTTPException(status_code=422, detail="Configuration payload must be a JSON object")

        # Strip any raw secret/api_key/token fields so plaintext secrets are NEVER persisted or echoed.
        sanitized_input = _strip_secret_fields(raw_body)

        try:
            new_cfg = CouncilConfig.model_validate(sanitized_input)
        except (ValidationError, ValueError):
            # Never echo raw user input back in 422 responses in case it contained a plaintext secret!
            raise HTTPException(
                status_code=422,
                detail=(
                    "Invalid configuration payload: ensure each provider specifies a valid "
                    "name, base_url, and api_key_env (environment variable name only, never a raw secret)."
                ),
            ) from None

        if new_cfg.default_preset not in PRESETS:
            new_cfg.default_preset = "daily-core"

        save_config(new_cfg, app_state.config_path)
        return to_sanitized_dict(new_cfg)

    @fastapi_app.get("/api/sessions")
    async def api_list_sessions() -> list[dict[str, Any]]:
        store = app_state.get_storage()
        return [summary.model_dump(mode="json") for summary in store.list_sessions()]

    @fastapi_app.get("/api/sessions/{session_id}")
    async def api_get_session(session_id: str) -> dict[str, Any]:
        store = app_state.get_storage()
        trace = store.load_session_trace(session_id)
        if trace is None:
            raise HTTPException(status_code=404, detail=f"Session not found: {session_id}")
        return trace.model_dump(mode="json")

    @fastapi_app.post("/api/sessions")
    async def api_create_session(req: CreateSessionRequest) -> dict[str, Any]:
        question = req.question.strip()
        if not question:
            raise HTTPException(status_code=422, detail="question must not be empty")

        if req.workspace_dir and req.workspace_dir.strip():
            ws_candidate = Path(req.workspace_dir.strip())
            target_ws = (
                ws_candidate.resolve()
                if ws_candidate.is_absolute()
                else (app_state.workspace_dir / ws_candidate).resolve()
            )
        else:
            target_ws = app_state.workspace_dir

        cfg = load_config(app_state.config_path)
        is_forge = req.mode == "forge"
        default_preset = cfg.forge.review_preset if is_forge else (cfg.default_preset or "daily-core")
        preset_name = (req.preset or default_preset).strip()
        if preset_name not in PRESETS:
            raise HTTPException(
                status_code=422,
                detail=f"Unknown preset: {preset_name}. Valid presets: {', '.join(PRESETS)}",
            )

        try:
            seats, pareto_bias = resolve_seats(
                preset_name=preset_name,
                custom_seat_ids=req.custom_seats,
                cfg=cfg,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        try:
            providers = [
                _invoke_provider_factory(app_state.provider_factory, seat, cfg)
                for seat in seats
            ]
            if is_forge:
                arch_seat, qa_seat = build_forge_auxiliary_seats(cfg)
                arch_provider = _invoke_provider_factory(app_state.provider_factory, arch_seat, cfg)
                qa_provider = _invoke_provider_factory(app_state.provider_factory, qa_seat, cfg)
                chosen_coder_model = (req.coder_model or cfg.forge.coder_model or "deepseek-flash").strip()
                coder_provider = app_state.coder_factory(chosen_coder_model, cfg)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=422, detail=f"Failed to initialize seat providers: {exc}") from exc

        prefix = "forge" if is_forge else "council"
        session_id = f"{prefix}-{uuid.uuid4().hex[:12]}"
        session_out_dir = app_state.resolve_session_out_dir(
            session_id,
            target_ws,
            explicit=req.out_dir,
        )
        app_state.session_out_dirs[session_id] = session_out_dir

        store = app_state.get_storage()
        store.create_session(
            session_id=session_id,
            workspace_dir=str(target_ws),
            question=question,
            preset=preset_name,
            pareto_bias=pareto_bias.value,
            status=SessionStatus.RUNNING,
        )
        for seat in seats:
            store.upsert_seat_session(
                session_id,
                SeatRuntimeInfo(
                    seat_id=seat.seat_id,
                    display_name=seat.display_name,
                    cli_type=seat.channel.value,
                    model_id=seat.model_id,
                    role_title=seat.role_title,
                ),
            )

        bus = SessionEventBus()
        app_state.buses[session_id] = bus
        war_room_template = load_war_room_html()

        async def _on_event(event: CouncilEvent) -> None:
            bus.publish(event)

        if is_forge:
            pause_pareto = (
                bool(req.pause_on_pareto)
                if req.pause_on_pareto is not None
                else bool(cfg.forge.pause_on_pareto)
            )
            pause_stage1 = (
                bool(req.pause_after_stage1)
                if req.pause_after_stage1 is not None
                else bool(cfg.forge.pause_after_stage1)
            )
            pause_blueprint = (
                bool(req.pause_after_blueprint)
                if req.pause_after_blueprint is not None
                else bool(cfg.forge.pause_after_blueprint)
            )
            forge_orchestrator = ForgePipelineOrchestrator(
                review_providers=providers,
                architect_provider=arch_provider,
                coder_provider=coder_provider,
                qa_provider=qa_provider,
                storage=store,
                event_callback=_on_event,
            )

            async def _run_background() -> None:
                try:
                    await forge_orchestrator.run_pipeline(
                        question=question,
                        workspace_dir=target_ws,
                        preset=preset_name,
                        pareto_bias=pareto_bias,
                        max_rounds=req.max_rounds,
                        max_fix_loops=req.max_fix_loops,
                        pause_on_pareto=pause_pareto,
                        pause_after_stage1=pause_stage1,
                        pause_after_blueprint=pause_blueprint,
                        session_id=session_id,
                        out_dir=session_out_dir,
                        war_room_template=war_room_template,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    try:
                        store.update_session_status(session_id, SessionStatus.FAILED)
                        store.checkpoint_and_sync()
                    except Exception:  # noqa: BLE001
                        pass
                    bus.publish(
                        CouncilEvent(
                            event_type="error",
                            session_id=session_id,
                            round_num=0,
                            payload={"fatal": True, "error": str(exc)},
                        )
                    )
                finally:
                    bus.close()
        else:
            orchestrator = CouncilOrchestrator(
                providers=providers,
                storage=store,
                event_callback=_on_event,
            )

            async def _run_background() -> None:
                try:
                    await orchestrator.run_session(
                        question=question,
                        workspace_dir=target_ws,
                        preset=preset_name,
                        pareto_bias=pareto_bias,
                        max_rounds=req.max_rounds,
                        session_id=session_id,
                        out_dir=session_out_dir,
                        war_room_template=war_room_template,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    try:
                        store.update_session_status(session_id, SessionStatus.FAILED)
                        store.checkpoint_and_sync()
                    except Exception:  # noqa: BLE001
                        pass
                    bus.publish(
                        CouncilEvent(
                            event_type="error",
                            session_id=session_id,
                            round_num=0,
                            payload={"fatal": True, "error": str(exc)},
                        )
                    )
                finally:
                    bus.close()

        task = asyncio.create_task(_run_background(), name=f"council-session-{session_id}")
        app_state.tasks[session_id] = task

        return {
            "session_id": session_id,
            "status": SessionStatus.RUNNING.value,
            "out_dir": str(session_out_dir),
        }

    @fastapi_app.get("/api/sessions/{session_id}/stream")
    async def api_stream_session(session_id: str) -> StreamingResponse:
        store = app_state.get_storage()
        bus = app_state.buses.get(session_id)
        trace = store.load_session_trace(session_id)
        if bus is None and trace is None:
            raise HTTPException(status_code=404, detail=f"Session not found: {session_id}")

        async def _event_generator():
            if bus is not None:
                snapshot, queue = bus.subscribe()
                try:
                    for ev in snapshot:
                        yield _format_sse_event(ev)
                        if _is_closing_event(ev):
                            return
                    if queue is None:
                        return
                    while True:
                        item = await queue.get()
                        if item is None:
                            return
                        yield _format_sse_event(item)
                        if _is_closing_event(item):
                            return
                finally:
                    if queue is not None:
                        bus.unsubscribe(queue)
                return

            # Session exists only in persisted storage (e.g., after server restart).
            assert trace is not None
            if trace.status == SessionStatus.PAUSED_QUORUM_FAILURE:
                yield _format_sse_event(
                    CouncilEvent(
                        event_type="quorum_paused",
                        session_id=session_id,
                        round_num=max((b.round_num for b in trace.ballots), default=0),
                        payload={"status": trace.status.value},
                    )
                )
            elif trace.status == SessionStatus.PAUSED_STAGE1_APPROVAL:
                yield _format_sse_event(
                    CouncilEvent(
                        event_type="forge_paused_stage1",
                        session_id=session_id,
                        round_num=trace.outcome.rounds_completed if trace.outcome else 0,
                        payload={"status": trace.status.value},
                    )
                )
            elif trace.status == SessionStatus.PAUSED_BLUEPRINT_APPROVAL:
                yield _format_sse_event(
                    CouncilEvent(
                        event_type="forge_paused_blueprint",
                        session_id=session_id,
                        round_num=len(trace.forge.blueprint_versions) if trace.forge else 1,
                        payload={"status": trace.status.value},
                    )
                )
            elif trace.status == SessionStatus.FAILED:
                yield _format_sse_event(
                    CouncilEvent(
                        event_type="error",
                        session_id=session_id,
                        round_num=0,
                        payload={"fatal": True, "error": "Session previously failed"},
                    )
                )
            else:
                rounds_done = (
                    trace.outcome.rounds_completed
                    if trace.outcome is not None
                    else max((b.round_num for b in trace.ballots), default=0)
                )
                yield _format_sse_event(
                    CouncilEvent(
                        event_type="session_completed",
                        session_id=session_id,
                        round_num=rounds_done,
                        payload={
                            "status": trace.status.value,
                            "outcome_type": trace.outcome_type.value if trace.outcome_type else None,
                            "active_branch": trace.active_branch,
                            "rounds_completed": rounds_done,
                        },
                    )
                )

        return StreamingResponse(
            _event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @fastapi_app.post("/api/sessions/{session_id}/adopt-branch")
    async def api_adopt_branch(
        session_id: str,
        req: AdoptBranchRequest,
    ) -> dict[str, Any]:
        store = app_state.get_storage()
        trace = store.load_session_trace(session_id)
        if trace is None:
            raise HTTPException(status_code=404, detail=f"Session not found: {session_id}")
        if trace.outcome_type != OutcomeType.PARETO_FORK or trace.outcome is None:
            raise HTTPException(
                status_code=400,
                detail="Branch adoption is only available for PARETO_FORK sessions",
            )

        assert req.branch is not None
        try:
            updated = adopt_pareto_branch(trace, req.branch)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        assert updated.outcome is not None
        store.update_session_status(
            session_id,
            status=updated.status,
            outcome_type=updated.outcome_type,
            active_branch=updated.active_branch,
            final_markdown=updated.final_markdown,
            outcome=updated.outcome,
        )

        session_out_dir = app_state.resolve_session_out_dir(
            session_id,
            Path(updated.workspace_dir),
        )
        store.checkpoint_and_sync(
            session_id=session_id,
            out_dir=session_out_dir,
            war_room_template=load_war_room_html(),
        )

        bus = app_state.buses.get(session_id)
        if bus is not None:
            bus.publish(
                CouncilEvent(
                    event_type="branch_adopted",
                    session_id=session_id,
                    round_num=updated.outcome.rounds_completed,
                    payload={
                        "branch": req.branch,
                        "active_branch": req.branch,
                    },
                )
            )

        reloaded = store.load_session_trace(session_id) or updated
        return reloaded.model_dump(mode="json")

    @fastapi_app.post("/api/sessions/{session_id}/apply-forge")
    async def api_apply_forge(session_id: str) -> dict[str, Any]:
        store = app_state.get_storage()
        trace = store.load_session_trace(session_id)
        if trace is None or trace.forge is None:
            raise HTTPException(status_code=404, detail=f"Forge session not found: {session_id}")
        if trace.forge.current_stage != PipelineStage.COMPLETED:
            raise HTTPException(
                status_code=400,
                detail=f"Forge session has not passed Stage 4 QA (current_stage={trace.forge.current_stage.value})",
            )

        session_out_dir = app_state.resolve_session_out_dir(
            session_id,
            Path(trace.workspace_dir),
        )
        try:
            result = await apply_forge_to_workspace(
                session_id,
                Path(trace.workspace_dir),
                store,
                out_dir=session_out_dir,
                war_room_template=load_war_room_html(),
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        bus = app_state.buses.get(session_id)
        if bus is not None:
            bus.publish(
                CouncilEvent(
                    event_type="forge_applied",
                    session_id=session_id,
                    payload=result,
                )
            )
        return result

    return fastapi_app


# Module-level ASGI application for `uvicorn council.server:app` (lazy storage initialization).
app = create_app()


__all__ = [
    "AdoptBranchRequest",
    "CouncilAppState",
    "CreateSessionRequest",
    "SessionEventBus",
    "WAR_ROOM_TEMPLATE_PATH",
    "app",
    "create_app",
    "load_war_room_html",
    "normalize_agy_model_id",
    "parse_agy_models_stdout",
    "run_doctor_diagnostics",
]
