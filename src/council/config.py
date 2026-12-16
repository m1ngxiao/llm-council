"""Configuration loader, 5-model defaults, 3 presets, and secret-redacted serialization."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any, Literal

import tomli_w
from pydantic import BaseModel, ConfigDict, Field, field_validator

from council.schemas import ChannelType, ParetoBias

DEFAULT_CONFIG_PATH = Path.home() / ".council" / "providers.toml"


class SeatConfig(BaseModel):
    """Metadata and execution routing for a single council seat."""

    seat_id: str
    display_name: str
    channel: ChannelType
    model_id: str
    effort: str = "high"
    role_title: str = ""
    provider_name: str | None = None
    is_auditor: bool = False
    is_primary_editor: bool = False
    is_probe_executor: bool = False
    is_probe_auditor: bool = False
    allow_unsafe_max_effort: bool = False


class PresetDefinition(BaseModel):
    """Named lineup preset with default Pareto tie-breaking bias and optional seat overrides."""

    name: str
    label: str
    description: str
    seat_ids: list[str]
    pareto_bias: ParetoBias
    seat_overrides: dict[str, dict[str, Any]] = Field(default_factory=dict)


def _validate_env_var_reference(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("api_key_env must be a non-empty environment variable name")
    lowered = cleaned.lower()
    if lowered.startswith(("sk-", "bearer ", "key-", "ghp_", "aiza", "cfat_", "eyj", "aq.")):
        raise ValueError(
            "api_key_env must reference an environment variable name, not a plaintext secret"
        )
    return cleaned


class DeepSeekRouteConfig(BaseModel):
    """Multi-route failover endpoint entry for company intranet/tunnel DeepSeek gateway."""

    model_config = ConfigDict(extra="ignore")

    name: str
    label: str = ""
    anthropic_base_url: str
    openai_base_url: str
    api_key_env: str
    fallback_api_key_envs: list[str] = Field(default_factory=lambda: ["DEEPSEEK_API_KEY"])
    priority: int = 1

    @field_validator("api_key_env")
    @classmethod
    def validate_route_key_env(cls, value: str) -> str:
        return _validate_env_var_reference(value)

    @field_validator("fallback_api_key_envs")
    @classmethod
    def validate_fallback_envs(cls, values: list[str]) -> list[str]:
        return [_validate_env_var_reference(v) for v in values if v and v.strip()]


DEFAULT_DEEPSEEK_ROUTES: tuple[DeepSeekRouteConfig, ...] = (
    DeepSeekRouteConfig(
        name="home-51-tunnel",
        label="家中 51 SSH 隧道直连 (127.0.0.1:48800)",
        anthropic_base_url="http://127.0.0.1:48800",
        openai_base_url="http://127.0.0.1:48800/v1",
        api_key_env="DEEPSEEK_RELAY_API_KEY",
        priority=1,
    ),
    DeepSeekRouteConfig(
        name="office-edn-wired",
        label="公司工位 EDN 有线直连 (10.59.44.9:4001)",
        anthropic_base_url="http://10.59.44.9:4001",
        openai_base_url="http://10.59.44.9:4001/v1",
        api_key_env="DEEPSEEK_INTRANET_API_KEY",
        priority=2,
    ),
    DeepSeekRouteConfig(
        name="office-cin-wifi",
        label="公司 CIN WiFi 域名直连 (ssgw.hygon.cn:4001)",
        anthropic_base_url="http://ssgw.hygon.cn:4001",
        openai_base_url="http://ssgw.hygon.cn:4001/v1",
        api_key_env="DEEPSEEK_INTRANET_API_KEY",
        priority=3,
    ),
    DeepSeekRouteConfig(
        name="public-relay-fallback",
        label="公网中继备用入口 (intranet.xiaomingwiki.cn)",
        anthropic_base_url="https://intranet.xiaomingwiki.cn",
        openai_base_url="https://intranet.xiaomingwiki.cn/v1",
        api_key_env="DEEPSEEK_RELAY_API_KEY",
        priority=4,
    ),
)


SUPPORTED_CODER_MODELS: tuple[str, ...] = (
    "deepseek-flash",
    "deepseek-pro",
    "auto-flash",
    "auto-pro",
    "glm",
    "glm-flash",
)


class ForgePipelineConfig(BaseModel):
    """Configuration for the 4-stage Forge heterogeneous multi-model development pipeline."""

    model_config = ConfigDict(extra="ignore")

    review_preset: str = "trinity-max"
    architect_model: str = "gemini-4-neon"
    architect_effort: str = "xhigh"
    coder_model: str = "deepseek-flash"
    coder_effort: str = "max"
    qa_model: str = "gpt-6.3-astra"
    qa_effort: str = "max"
    max_fix_loops: int = Field(default=3, ge=1, le=10)
    pause_on_pareto: bool = False
    pause_after_stage1: bool = False
    pause_after_blueprint: bool = False
    deepseek_routes: list[DeepSeekRouteConfig] = Field(
        default_factory=lambda: [r.model_copy(deep=True) for r in DEFAULT_DEEPSEEK_ROUTES]
    )


class HttpProviderConfig(BaseModel):
    """OpenAI-compatible HTTP endpoint definition (env var reference only, never raw key)."""

    model_config = ConfigDict(extra="ignore")

    name: str
    base_url: str
    api_key_env: str
    wire_api: Literal["responses", "chat_completions"] = "responses"
    models: list[str] = Field(default_factory=list)
    timeout_sec: float = 120.0

    @field_validator("api_key_env")
    @classmethod
    def validate_api_key_env_name(cls, value: str) -> str:
        return _validate_env_var_reference(value)


class CouncilConfig(BaseModel):
    """Top-level user configuration persisted in ~/.council/providers.toml."""

    model_config = ConfigDict(extra="ignore")

    default_preset: str = "daily-core"
    providers: list[HttpProviderConfig] = Field(default_factory=list)
    custom_seats: list[SeatConfig] = Field(default_factory=list)
    forge: ForgePipelineConfig = Field(default_factory=ForgePipelineConfig)


DEFAULT_SEATS: dict[str, SeatConfig] = {
    "neon": SeatConfig(
        seat_id="neon",
        display_name="Gemini 4 Neon",
        channel=ChannelType.AGY,
        model_id="gemini-4-neon",
        effort="high",
        role_title="首发破局主创席 + 隔离沙箱探针编码执行手",
        is_auditor=False,
        is_primary_editor=False,
        is_probe_executor=True,
        is_probe_auditor=False,
    ),
    "carbon": SeatConfig(
        seat_id="carbon",
        display_name="Gemini 4 Carbon",
        channel=ChannelType.AGY,
        model_id="gemini-4-carbon",
        effort="high",
        role_title="按需启用的超大型跨模块全局耦合推演席",
        is_auditor=False,
        is_primary_editor=False,
        is_probe_executor=False,
        is_probe_auditor=False,
    ),
    "opus": SeatConfig(
        seat_id="opus",
        display_name="Claude Opus 5.5",
        channel=ChannelType.AGY,
        model_id="claude-opus-5.5",
        effort="high",
        role_title="常驻首席统稿执笔官（Editor）+ 安全与契约把关席",
        is_auditor=True,
        is_primary_editor=True,
        is_probe_executor=False,
        is_probe_auditor=False,
    ),
    "astra": SeatConfig(
        seat_id="astra",
        display_name="GPT-6.3 Astra",
        channel=ChannelType.CODEX,
        model_id="gpt-6.3-astra",
        effort="high",
        role_title="攻坚级底层存储、并发锁与硬核算法架构席",
        is_auditor=True,
        is_primary_editor=False,
        is_probe_executor=False,
        is_probe_auditor=False,
    ),
    "sol": SeatConfig(
        seat_id="sol",
        display_name="GPT-6.2 Sol",
        channel=ChannelType.CODEX,
        model_id="gpt-6.2-sol",
        effort="high",
        role_title="全勤常驻铁面红队质检官 + 探针脚本反作弊督察",
        is_auditor=True,
        is_primary_editor=False,
        is_probe_executor=False,
        is_probe_auditor=True,
    ),
}


PRESETS: dict[str, PresetDefinition] = {
    "daily-core": PresetDefinition(
        name="daily-core",
        label="日常核心档 (3 席)",
        description="适用于日常模块方案、接口重构与工具研发，偏好可维护性与清晰度优先。",
        seat_ids=["neon", "opus", "sol"],
        pareto_bias=ParetoBias.MAINTAINABILITY_FIRST,
    ),
    "deep-systems": PresetDefinition(
        name="deep-systems",
        label="底层攻坚档 (4 席)",
        description="适用于高并发存储、异构推理管线、算子与内存调度，偏好吞吐与事务严密性优先。",
        seat_ids=["neon", "opus", "sol", "astra"],
        pareto_bias=ParetoBias.PERFORMANCE_RIGOR_FIRST,
    ),
    "architecture-5": PresetDefinition(
        name="architecture-5",
        label="满贯架构档 (5 席)",
        description="适用于新项目立项或超大型跨子系统联动改造，偏好跨模块长期演进稳健性优先。",
        seat_ids=["neon", "opus", "sol", "astra", "carbon"],
        pareto_bias=ParetoBias.LONG_HORIZON_COHESION,
    ),
    "trinity-max": PresetDefinition(
        name="trinity-max",
        label="三巨头顶配盲审档 (3 席 · Astra Max)",
        description="Gemini 4 Carbon (High) + GPT-6.3 Astra (Max) + Claude Opus 5.5 (High 统稿)，全顶配三家异构去名盲审。",
        seat_ids=["carbon", "astra", "opus"],
        pareto_bias=ParetoBias.LONG_HORIZON_COHESION,
        seat_overrides={
            "carbon": {
                "effort": "high",
                "is_auditor": True,
                "role_title": "超长上下文全仓依赖图与跨模块耦合推演席",
            },
            "astra": {
                "display_name": "GPT-6.3 Astra (Max)",
                "effort": "max",
                "allow_unsafe_max_effort": True,
                "is_auditor": True,
                "role_title": "顶配 Max 底层并发锁、状态机与极端边界审查席",
            },
            "opus": {
                "effort": "high",
                "is_auditor": True,
                "is_primary_editor": True,
                "role_title": "常驻首席匿名统稿执笔官（Editor）+ 安全契约把关席",
            },
        },
    ),
}


def get_config_path(path: Path | None = None) -> Path:
    """Resolve providers.toml path, honoring COUNCIL_CONFIG_PATH env override."""
    if path is not None:
        return Path(path)
    env_override = os.environ.get("COUNCIL_CONFIG_PATH")
    if env_override:
        return Path(env_override)
    return DEFAULT_CONFIG_PATH


def load_config(path: Path | None = None) -> CouncilConfig:
    """Load and validate CouncilConfig from ~/.council/providers.toml."""
    target = get_config_path(path)
    if not target.exists():
        return CouncilConfig()
    raw = tomllib.loads(target.read_text(encoding="utf-8"))
    # Strip any accidental plaintext secret fields before validation
    for prov in raw.get("providers", []):
        if isinstance(prov, dict):
            prov.pop("api_key", None)
            prov.pop("secret", None)
            prov.pop("token", None)
    forge_raw = raw.get("forge")
    if isinstance(forge_raw, dict):
        for route in forge_raw.get("deepseek_routes", []):
            if isinstance(route, dict):
                route.pop("api_key", None)
                route.pop("secret", None)
                route.pop("token", None)
    return CouncilConfig.model_validate(raw)


def save_config(cfg: CouncilConfig, path: Path | None = None) -> Path:
    """Persist CouncilConfig to TOML without ever writing raw secret keys."""
    target = get_config_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "default_preset": cfg.default_preset,
        "providers": [p.model_dump(mode="json") for p in cfg.providers],
        "custom_seats": [
            s.model_dump(mode="json", exclude_none=True) for s in cfg.custom_seats
        ],
    }
    if cfg.forge != ForgePipelineConfig():
        payload["forge"] = cfg.forge.model_dump(mode="json", exclude_none=True)
    target.write_text(tomli_w.dumps(payload), encoding="utf-8")
    return target


def get_all_seat_catalog(cfg: CouncilConfig | None = None) -> dict[str, SeatConfig]:
    """Return built-in 5 seats merged with any user custom seats and HTTP provider models."""
    catalog: dict[str, SeatConfig] = {k: v.model_copy(deep=True) for k, v in DEFAULT_SEATS.items()}
    if cfg is None:
        return catalog
    for seat in cfg.custom_seats:
        catalog[seat.seat_id] = seat.model_copy(deep=True)
    for prov in cfg.providers:
        for model_name in prov.models:
            seat_id = f"{prov.name}:{model_name}"
            if seat_id not in catalog:
                catalog[seat_id] = SeatConfig(
                    seat_id=seat_id,
                    display_name=f"{model_name} ({prov.name})",
                    channel=ChannelType.HTTP,
                    model_id=model_name,
                    effort="high",
                    role_title=f"HTTP 扩展席位 ({prov.name})",
                    provider_name=prov.name,
                    is_auditor=False,
                )
    return catalog


def resolve_seats(
    preset_name: str = "daily-core",
    custom_seat_ids: list[str] | None = None,
    cfg: CouncilConfig | None = None,
) -> tuple[list[SeatConfig], ParetoBias]:
    """Resolve participating seats and Pareto bias from preset or custom seat list."""
    catalog = get_all_seat_catalog(cfg)
    preset = PRESETS.get(preset_name, PRESETS["daily-core"])
    ids = custom_seat_ids if custom_seat_ids else preset.seat_ids

    seats: list[SeatConfig] = []
    seen: set[str] = set()
    apply_preset_overrides = not bool(custom_seat_ids)
    shorthand_efforts = {"low", "medium", "high", "xhigh", "max"}

    for sid in ids:
        sid_clean = sid.strip()
        if not sid_clean:
            continue

        explicit_effort: str | None = None
        lookup_id = sid_clean

        # Support shorthand aliases like `astra-max`, `neon-xhigh`, or `astra@max`
        if lookup_id not in catalog:
            for sep in ("@", "-"):
                if sep in lookup_id:
                    base_part, eff_part = lookup_id.rsplit(sep, 1)
                    if eff_part.lower() in shorthand_efforts and base_part in catalog:
                        lookup_id = base_part
                        explicit_effort = eff_part.lower()
                        break

        # A seat and its model alias must never produce two votes.
        matched = catalog.get(lookup_id)
        if matched is None:
            matched = next((s for s in catalog.values() if s.model_id == lookup_id), None)
        if matched is None:
            raise ValueError(f"Unknown seat identifier: {sid_clean}")
        if matched.seat_id not in seen:
            seat_copy = matched.model_copy(deep=True)
            if apply_preset_overrides and seat_copy.seat_id in preset.seat_overrides:
                seat_copy = seat_copy.model_copy(update=preset.seat_overrides[seat_copy.seat_id])
            if explicit_effort is not None:
                updates: dict[str, Any] = {"effort": explicit_effort}
                if explicit_effort in {"xhigh", "max"}:
                    updates["allow_unsafe_max_effort"] = True
                seat_copy = seat_copy.model_copy(update=updates)
            seats.append(seat_copy)
            seen.add(matched.seat_id)

    if not seats:
        raise ValueError("At least one council seat must be selected")
    return seats, preset.pareto_bias


def find_http_provider(cfg: CouncilConfig, provider_name: str) -> HttpProviderConfig | None:
    """Look up an HTTP provider config by name."""
    for prov in cfg.providers:
        if prov.name == provider_name:
            return prov
    return None


def _read_windows_user_env(var_name: str) -> str:
    """Read a persisted HKCU\\Environment variable on Windows even before parent shells restart."""
    if os.name != "nt" or "PYTEST_CURRENT_TEST" in os.environ:
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as reg_key:
            val, _ = winreg.QueryValueEx(reg_key, var_name)
            return str(val).strip() if val else ""
    except OSError:
        return ""


def resolve_route_secret(route: DeepSeekRouteConfig, env: Any = None) -> tuple[str, str]:
    """Return `(resolved_env_name, secret_value)` from env (or Windows HKCU\\Environment fallback)."""
    use_winreg_fallback = env is None or env is os.environ
    source = os.environ if env is None else env
    primary = source.get(route.api_key_env, "").strip()
    if not primary and use_winreg_fallback:
        primary = _read_windows_user_env(route.api_key_env)
    if primary:
        return route.api_key_env, primary
    for fb in route.fallback_api_key_envs:
        val = source.get(fb, "").strip()
        if not val and use_winreg_fallback:
            val = _read_windows_user_env(fb)
        if val:
            return fb, val
    return route.api_key_env, ""


def to_sanitized_dict(cfg: CouncilConfig) -> dict[str, Any]:
    """Return an API-safe configuration dictionary with zero plaintext env secret values."""
    providers_public = []
    for prov in cfg.providers:
        providers_public.append(
            {
                "name": prov.name,
                "base_url": prov.base_url,
                "api_key_env": prov.api_key_env,
                "api_key_present": bool(os.environ.get(prov.api_key_env)),
                "wire_api": prov.wire_api,
                "models": list(prov.models),
                "timeout_sec": prov.timeout_sec,
            }
        )
    routes_public = []
    for route in cfg.forge.deepseek_routes:
        resolved_env, secret_val = resolve_route_secret(route)
        routes_public.append(
            {
                "name": route.name,
                "label": route.label,
                "anthropic_base_url": route.anthropic_base_url,
                "openai_base_url": route.openai_base_url,
                "api_key_env": route.api_key_env,
                "resolved_key_env": resolved_env,
                "api_key_present": bool(secret_val),
                "priority": route.priority,
            }
        )
    forge_public = {
        "review_preset": cfg.forge.review_preset,
        "architect_model": cfg.forge.architect_model,
        "architect_effort": cfg.forge.architect_effort,
        "coder_model": cfg.forge.coder_model,
        "coder_effort": cfg.forge.coder_effort,
        "supported_coder_models": list(SUPPORTED_CODER_MODELS),
        "qa_model": cfg.forge.qa_model,
        "qa_effort": cfg.forge.qa_effort,
        "max_fix_loops": cfg.forge.max_fix_loops,
        "pause_on_pareto": cfg.forge.pause_on_pareto,
        "deepseek_routes": routes_public,
    }
    return {
        "default_preset": cfg.default_preset,
        "providers": providers_public,
        "custom_seats": [s.model_dump(mode="json") for s in cfg.custom_seats],
        "forge": forge_public,
        "presets": {k: v.model_dump(mode="json") for k, v in PRESETS.items()},
        "default_seats": {k: v.model_dump(mode="json") for k, v in DEFAULT_SEATS.items()},
        "seat_catalog": {k: v.model_dump(mode="json") for k, v in get_all_seat_catalog(cfg).items()},
    }
