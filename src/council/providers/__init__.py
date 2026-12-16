"""Provider implementations and factory for agy CLI, codex CLI, and OpenAI HTTP channels."""

from __future__ import annotations

from typing import Any

from council.config import (
    CouncilConfig,
    HttpProviderConfig,
    SeatConfig,
    find_http_provider,
    load_config,
)
from council.providers.base import (
    HeartbeatCallback,
    ProviderError,
    SeatProvider,
    extract_json_dict,
    extract_json_object,
)
from council.providers.cli_agy import (
    AGY_MODEL_ALIASES,
    AgyCliProvider,
    resolve_agy_model,
)
from council.providers.cli_claude_coder import (
    ClaudeBareCoderProvider,
    ClaudeCoderTurnResult,
    SelectedDeepSeekRoute,
    SmartDeepSeekRouter,
    scrub_secrets,
)
from council.providers.cli_codex import CodexCliProvider
from council.providers.http_openai import (
    OpenAiHttpProvider,
    execute_repo_tool,
    list_repo_files,
    read_repo_file,
    resolve_safe_repo_path,
)
from council.schemas import ChannelType


def create_provider(
    seat: SeatConfig,
    cfg: CouncilConfig | None = None,
    **kwargs: Any,
) -> SeatProvider:
    """Instantiate the appropriate SeatProvider for the given SeatConfig."""
    if seat.channel == ChannelType.AGY:
        return AgyCliProvider(seat, **kwargs)
    if seat.channel == ChannelType.CODEX:
        return CodexCliProvider(seat, **kwargs)
    if seat.channel == ChannelType.HTTP:
        provider_config: HttpProviderConfig | None = kwargs.pop("provider_config", None)
        if provider_config is None:
            resolved_cfg = cfg if cfg is not None else load_config()
            if not seat.provider_name:
                raise ValueError(
                    f"HTTP seat '{seat.seat_id}' is missing provider_name"
                )
            provider_config = find_http_provider(resolved_cfg, seat.provider_name)
        if provider_config is None:
            raise ValueError(
                f"HTTP provider '{seat.provider_name}' not found for seat '{seat.seat_id}'"
            )
        return OpenAiHttpProvider(seat, provider_config, **kwargs)
    raise ValueError(f"Unsupported channel type: {seat.channel!r}")


__all__ = [
    "AGY_MODEL_ALIASES",
    "AgyCliProvider",
    "ClaudeBareCoderProvider",
    "ClaudeCoderTurnResult",
    "CodexCliProvider",
    "HeartbeatCallback",
    "OpenAiHttpProvider",
    "ProviderError",
    "SeatProvider",
    "SelectedDeepSeekRoute",
    "SmartDeepSeekRouter",
    "create_provider",
    "execute_repo_tool",
    "extract_json_dict",
    "extract_json_object",
    "list_repo_files",
    "read_repo_file",
    "resolve_agy_model",
    "resolve_safe_repo_path",
    "scrub_secrets",
]
