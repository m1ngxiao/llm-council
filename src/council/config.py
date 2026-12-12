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
    """Named lineup preset with default Pareto tie-breaking bias."""

    name: str
    label: str
    description: str
    seat_ids: list[str]
    pareto_bias: ParetoBias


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
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("api_key_env must be a non-empty environment variable name")
        lowered = cleaned.lower()
        if lowered.startswith(("sk-", "bearer ", "key-", "ghp_", "aiza")):
            raise ValueError(
                "api_key_env must reference an environment variable name, not a plaintext secret"
            )
        return cleaned


class CouncilConfig(BaseModel):
    """Top-level user configuration persisted in ~/.council/providers.toml."""

    model_config = ConfigDict(extra="ignore")

    default_preset: str = "daily-core"
    providers: list[HttpProviderConfig] = Field(default_factory=list)
    custom_seats: list[SeatConfig] = Field(default_factory=list)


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
    for sid in ids:
        sid_clean = sid.strip()
        if not sid_clean:
            continue
        # A seat and its model alias must never produce two votes.
        matched = catalog.get(sid_clean)
        if matched is None:
            matched = next((s for s in catalog.values() if s.model_id == sid_clean), None)
        if matched is None:
            raise ValueError(f"Unknown seat identifier: {sid_clean}")
        if matched.seat_id not in seen:
            seats.append(matched.model_copy(deep=True))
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
    return {
        "default_preset": cfg.default_preset,
        "providers": providers_public,
        "custom_seats": [s.model_dump(mode="json") for s in cfg.custom_seats],
        "presets": {k: v.model_dump(mode="json") for k, v in PRESETS.items()},
        "default_seats": {k: v.model_dump(mode="json") for k, v in DEFAULT_SEATS.items()},
        "seat_catalog": {k: v.model_dump(mode="json") for k, v in get_all_seat_catalog(cfg).items()},
    }
