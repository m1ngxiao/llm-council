"""Offline Codex doctor tests. No commands perform inference or access a provider."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from council.config import DEFAULT_SEATS, CouncilConfig, save_config
from council.process_utils import ProcessResult
from council.server import run_doctor_diagnostics


async def _diagnose(
    tmp_path: Path,
    catalog: ProcessResult | OSError,
    *,
    cfg: CouncilConfig | None = None,
    version: ProcessResult | None = None,
    installed: bool = True,
) -> dict[str, Any]:
    path = tmp_path / "providers.toml"
    save_config(cfg or CouncilConfig(), path)
    calls = []

    async def runner(argv: list[str], **kwargs: Any) -> ProcessResult:
        calls.append(argv)
        assert kwargs["timeout_sec"] == 3.0
        if argv == ["codex.exe", "--version"]:
            return version or ProcessResult(0, "codex-cli 0.177.3\n", "", False, 0.01)
        assert argv == ["codex.exe", "debug", "models", "--bundled"]
        if isinstance(catalog, OSError):
            raise catalog
        return catalog

    result = await run_doctor_diagnostics(
        config_path=path,
        process_runner=runner,
        which_fn=lambda name: "codex.exe" if name == "codex" and installed else None,
        cli_timeout_sec=3.0,
    )
    assert len(calls) == (2 if result["codex"]["available"] else int(installed))
    assert "private-catalog-text" not in json.dumps(result)
    return result


async def test_codex_catalog_matches_effective_seats_without_exposing_instructions(tmp_path: Path) -> None:
    override = DEFAULT_SEATS["astra"].model_copy(update={"model_id": "relay-astra"})
    custom = override.model_copy(update={"seat_id": "local", "model_id": "local-only"})
    sol_id = DEFAULT_SEATS["sol"].model_id
    data = {
        "models": [
            {"slug": DEFAULT_SEATS["astra"].model_id, "base_instructions": "private-catalog-text"},
            {"slug": "local-only", "model_messages": {"template": "private-catalog-text"}},
            {"slug": sol_id},
            {"slug": sol_id},
            {"slug": None},
            {"slug": " "},
            None,
        ],
    }
    result = await _diagnose(
        tmp_path,
        ProcessResult(0, json.dumps(data), "", False, 0.01),
        cfg=CouncilConfig(custom_seats=[override, custom]),
    )
    codex = result["codex"]
    assert codex["available"] and codex["ok"] and codex["bundled_catalog_available"]
    assert codex["remote_verified"] is False
    assert codex["canonical_models"] == ["local-only", sol_id]
    assert "relay-astra" in codex["detail"] and "远端未验证" in codex["detail"]
    seats = {s["seat_id"]: s for s in result["available_seats"]}
    assert seats["astra"]["in_bundled_catalog"] is False
    assert seats["local"]["in_bundled_catalog"] is True
    assert seats["sol"]["in_bundled_catalog"] is True
    assert all(s["remote_verified"] is False for s in seats.values())
    assert "未收录" in seats["astra"]["reason"]
    assert "已收录" in seats["sol"]["reason"]


@pytest.mark.parametrize(
    "catalog",
    [
        ProcessResult(1, "", "private-catalog-text", False, 0.01),
        ProcessResult(0, "private-catalog-text", "", False, 0.01),
        ProcessResult(0, '{"models":[]}', "", False, 0.01),
        ProcessResult(0, '{"models":[{"slug":"partial"}]}', "", True, 3.0),
        OSError("private-catalog-text"),
    ],
)
async def test_old_or_unreadable_catalog_keeps_cli_usable(tmp_path: Path, catalog: Any) -> None:
    result = await _diagnose(tmp_path, catalog)
    codex = result["codex"]
    assert codex["available"] and not codex["bundled_catalog_available"]
    assert codex["canonical_models"] == []
    assert "远端未验证" in codex["detail"]
    seats = {s["seat_id"]: s for s in result["available_seats"]}
    assert seats["astra"]["in_bundled_catalog"] is None
    assert seats["sol"]["in_bundled_catalog"] is None
    assert "无法核对" in seats["astra"]["reason"]


@pytest.mark.parametrize("installed", [False, True])
async def test_missing_or_broken_cli_never_reports_seats_ready(tmp_path: Path, installed: bool) -> None:
    result = await _diagnose(
        tmp_path,
        OSError("unexpected catalog call"),
        installed=installed,
        version=ProcessResult(1, "", "private-catalog-text", False, 0.01),
    )
    assert result["codex"]["installed"] is installed
    assert not result["codex"]["available"]
    assert result["codex"]["remote_verified"] is False
    seats = {s["seat_id"]: s for s in result["unavailable_seats"]}
    assert seats["astra"]["in_bundled_catalog"] is None
    assert seats["sol"]["in_bundled_catalog"] is None
