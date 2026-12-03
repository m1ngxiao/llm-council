"""llm-council: Multi-model automatic convergence engine and live War Room."""

from __future__ import annotations

__version__ = "0.1.0"

from council.config import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_SEATS,
    PRESETS,
    CouncilConfig,
    HttpProviderConfig,
    SeatConfig,
    load_config,
    resolve_seats,
    save_config,
    to_sanitized_dict,
)
from council.engine.orchestrator import CouncilOrchestrator, adopt_pareto_branch
from council.server import create_app
from council.storage import CouncilStorage

__all__ = [
    "__version__",
    "CouncilConfig",
    "CouncilOrchestrator",
    "CouncilStorage",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_SEATS",
    "HttpProviderConfig",
    "PRESETS",
    "SeatConfig",
    "adopt_pareto_branch",
    "create_app",
    "load_config",
    "resolve_seats",
    "save_config",
    "to_sanitized_dict",
]
