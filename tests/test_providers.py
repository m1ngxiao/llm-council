"""Comprehensive unit & integration tests for agy CLI, codex CLI, and OpenAI HTTP providers."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from council.config import (
    CouncilConfig,
    DEFAULT_SEATS,
    HttpProviderConfig,
    SeatConfig,
    resolve_seats,
)
from council.providers import (
    AGY_MODEL_ALIASES,
    AgyCliProvider,
    CodexCliProvider,
    OpenAiHttpProvider,
    ProviderError,
    create_provider,
    extract_json_dict,
    extract_json_object,
    list_repo_files,
    read_repo_file,
    resolve_agy_model,
    resolve_safe_repo_path,
)
from council.schemas import (
    Ballot,
    ChannelType,
    ProbeAuditResult,
    Verdict,
)


@pytest.mark.parametrize("preset", ["deep-systems", "architecture-5"])
def test_astra_route_is_explicit_on_first_turn_and_resume(tmp_path: Path, preset: str) -> None:
    seats, _ = resolve_seats(preset)
    astra = next(s for s in seats if s.seat_id == "astra")
    assert astra.display_name == "GPT-6.3 Astra"
    assert next(s for s in seats if s.seat_id == "sol").model_id == "gpt-6.2-sol"
    provider = create_provider(astra)
    assert isinstance(provider, CodexCliProvider)
    for thread in (None, "test-thread"):
        argv = provider.build_argv("test", tmp_path, thread_id=thread)
        assert ("resume" in argv) == bool(thread)
        assert argv[argv.index("-m") + 1] == "gpt-6.3-astra"
        assert 'model_reasoning_effort="high"' in argv


def test_seat_aliases_deduplicate_without_merging_independent_routes() -> None:
    model = DEFAULT_SEATS["astra"].model_id
    relay = HttpProviderConfig(
        name="relay", base_url="https://example.test", api_key_env="RELAY_KEY", models=[model]
    )
    for ids in (["astra", model], [model, "astra"], [model, model]):
        seats, _ = resolve_seats(
            custom_seat_ids=[*ids, f"relay:{model}"], cfg=CouncilConfig(providers=[relay])
        )
        assert [s.seat_id for s in seats] == ["astra", f"relay:{model}"]
    daily, _ = resolve_seats("daily-core")
    assert [s.seat_id for s in daily] == ["neon", "opus", "sol"]


def _sample_ballot_dict(verdict: str = "APPROVE") -> dict[str, Any]:
    return {
        "verdict": verdict,
        "summary": "Verified SQLite WAL transaction boundaries and retry invariants.",
        "dispute_topic": "",
        "defect_claims": [],
        "proposed_patch": "",
        "needs_empirical_probe": False,
        "probe_request": None,
        "alternative_design": "",
        "re_evaluation_trigger": "",
        "residual_risk": "At >200 concurrent writers on NFS/9P mounts, lock contention may exceed 50ms p99.",
        "stance_shift_proof": "",
        "unverified_blockers": [],
    }


def _sample_audit_dict(is_authentic: bool = True) -> dict[str, Any]:
    return {
        "is_authentic": is_authentic,
        "cheat_flags": [] if is_authentic else ["hardcoded_metrics"],
        "audit_note": "Real concurrent worker threads exercised sqlite3 WAL writes."
        if is_authentic
        else "Detected hardcoded benchmark output bypassing real execution.",
    }


# ---------------------------------------------------------------------------
# Base JSON extraction tests
# ---------------------------------------------------------------------------


def test_extract_json_variants() -> None:
    assert extract_json_object('{"a": 1, "b": [2, 3]}') == {"a": 1, "b": [2, 3]}
    fenced = 'Here is the result:\n```json\n{"verdict": "APPROVE"}\n```\nThanks.'
    assert extract_json_dict(fenced) == {"verdict": "APPROVE"}
    mixed = 'Note {not json} before actual payload: {"ok": true, "n": 42} trailing text'
    assert extract_json_dict(mixed) == {"ok": True, "n": 42}
    with pytest.raises(ValueError):
        extract_json_dict("no json object anywhere")


# ---------------------------------------------------------------------------
# AgyCliProvider unit + CLI stub tests
# ---------------------------------------------------------------------------


def test_agy_model_alias_and_build_argv(tmp_path: Path) -> None:
    assert AGY_MODEL_ALIASES["claude-opus-5.5"] == "claude-opus-5-5"
    assert AGY_MODEL_ALIASES["claude-sonnet-5.5"] == "claude-sonnet-5-5"
    assert resolve_agy_model("claude-opus-5.5") == "claude-opus-5-5"
    assert resolve_agy_model("gemini-4-neon") == "gemini-4-neon"

    seat = DEFAULT_SEATS["opus"].model_copy(deep=True)
    provider = AgyCliProvider(seat)

    argv_r1 = provider.build_argv("Review draft", tmp_path, mode="plan")
    assert seat.model_id == "claude-opus-5.5"  # Canonical ID untouched
    assert argv_r1[0] == "agy"
    assert argv_r1[argv_r1.index("--model") + 1] == "claude-opus-5-5"
    assert "--mode=plan" in argv_r1
    assert argv_r1[argv_r1.index("--add-dir") + 1] == str(tmp_path)
    assert "--disable-slash-commands" not in argv_r1
    assert "--verbose" not in argv_r1
    assert "--conversation" not in argv_r1
    assert argv_r1[-2:] == ["-p", "Review draft"]

    # Leading '/' prompt is guarded so slash commands cannot expand while keeping --mode=plan active
    argv_slash = provider.build_argv("/council inspect repo", tmp_path, mode="plan")
    assert argv_slash[-2] == "-p"
    assert not argv_slash[-1].lstrip().startswith("/")
    assert "/council inspect repo" in argv_slash[-1]

    # Round 2+ carries --conversation and keeps -p strictly last
    provider.remote_session_id = "conv-abc-123"
    schema_path = tmp_path / "schema.json"
    argv_r2 = provider.build_argv(
        "Submit ballot",
        tmp_path,
        mode="plan",
        schema_file=schema_path,
    )
    assert argv_r2[argv_r2.index("--conversation") + 1] == "conv-abc-123"
    assert argv_r2[argv_r2.index("--json-schema") + 1] == str(schema_path)
    assert "--verbose" not in argv_r2
    assert argv_r2[-2:] == ["-p", "Submit ballot"]

    # Probe coder mode=auto does not leak debate --conversation
    argv_probe = provider.build_argv(
        "Run benchmark",
        tmp_path,
        mode="auto",
        use_remote_session=False,
    )
    assert "--mode=auto" in argv_probe
    assert "--conversation" not in argv_probe
    assert "--verbose" not in argv_probe
    assert argv_probe[-2:] == ["-p", "Run benchmark"]


def _write_agy_stub(tmp_path: Path) -> tuple[Path, Path]:
    log_file = tmp_path / "agy_calls.jsonl"
    stub_script = tmp_path / "agy_stub.py"
    stub_code = f"""
import json
import os
import sys
from pathlib import Path

LOG_FILE = Path({str(log_file)!r})
args = sys.argv[1:]

schema_exists = False
if "--json-schema" in args:
    schema_path = Path(args[args.index("--json-schema") + 1])
    schema_exists = schema_path.exists()

record = {{
    "argv": args,
    "cwd": os.getcwd(),
    "schema_exists": schema_exists,
}}
with LOG_FILE.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(record) + "\\n")

prompt = args[-1] if args else ""
mode_arg = next((a for a in args if a.startswith("--mode=")), "")
out_fmt = args[args.index("--output-format") + 1] if "--output-format" in args else "stream-json"

if "FORCE_HARD_FAIL" in prompt:
    sys.stderr.write("fatal transport error\\n")
    sys.exit(2)

if "FORCE_V1510_TEXT_LEAK" in prompt:
    print(json.dumps({{"type": "init", "conversation_id": "conv-opus-01"}}), flush=True)
    print(json.dumps({{
        "type": "result",
        "conversation_id": "conv-opus-01",
        "error": "ancient historical DAG error leaked from earlier branch",
        "structured_output": None,
        "response": "# Draft v2\\nClean consensus draft despite historical leak.",
        "usage": {{"input_tokens": 300, "cache_read_tokens": 250, "output_tokens": 80}},
    }}), flush=True)
    sys.exit(1)

if "FORCE_V1510_LEAK" in prompt:
    print(json.dumps({{"type": "init", "conversation_id": "conv-opus-01"}}), flush=True)
    print(json.dumps({{
        "type": "result",
        "conversation_id": "conv-opus-01",
        "error": "ancient historical DAG error leaked from earlier branch",
        "structured_output": {repr(_sample_ballot_dict("APPROVE"))},
        "response": "",
        "usage": {{"input_tokens": 500, "cache_read_tokens": 400, "output_tokens": 120}},
    }}), flush=True)
    sys.exit(1)

if mode_arg == "--mode=auto":
    print(json.dumps({{"type": "init", "conversation_id": "conv-probe-99"}}), flush=True)
    print(json.dumps({{"type": "step_update", "tool": "run_command", "message": "Running SQLite WAL benchmark"}}), flush=True)
    print(json.dumps({{
        "type": "result",
        "conversation_id": "conv-probe-99",
        "structured_output": {{
            "script_code": "print('ok')",
            "command": "python bench.py",
            "exit_code": 0,
            "stdout_text": "wal_tps=4200",
            "metrics": {{"wal_tps": 4200}},
        }},
        "response": "done",
        "usage": {{"input_tokens": 300, "cache_read_tokens": 0, "output_tokens": 90}},
    }}), flush=True)
    sys.exit(0)

if out_fmt == "json":
    payload = {{
        "conversation_id": "conv-json-77",
        "response": "",
        "structured_output": {repr(_sample_audit_dict(True))},
        "usage": {{"input_tokens": 250, "cache_read_tokens": 100, "output_tokens": 60}},
    }}
    print(json.dumps(payload, indent=2), flush=True)
    sys.exit(0)

if "--json-schema" in args:
    print(json.dumps({{"type": "init", "conversation_id": "conv-opus-01"}}), flush=True)
    print(json.dumps({{"type": "step_update", "step": "review", "message": "Inspecting schema invariants"}}), flush=True)
    print(json.dumps({{
        "type": "result",
        "conversation_id": "conv-opus-01",
        "structured_output": {repr(_sample_ballot_dict("APPROVE"))},
        "response": "",
        "usage": {{"input_tokens": 1200, "cache_read_tokens": 950, "output_tokens": 210}},
    }}), flush=True)
    sys.exit(0)

# Round 1 proposal (stream-json)
print(json.dumps({{"type": "init", "conversation_id": "conv-opus-01"}}), flush=True)
print(json.dumps({{"type": "step_update", "tool": "read_file", "path": "src/council/schemas.py", "message": "Reading schemas.py"}}), flush=True)
print(json.dumps({{
    "type": "result",
    "conversation_id": "conv-opus-01",
    "response": "# Architecture Proposal\\nUse SQLite WAL with strict schema.\\n\\n## Unverified Blockers\\n- Need benchmark on WSL2 9P mount\\n",
    "usage": {{"input_tokens": 1000, "cache_read_tokens": 200, "output_tokens": 350}},
}}), flush=True)
"""
    stub_script.write_text(stub_code, encoding="utf-8")
    return stub_script, log_file


async def test_agy_real_v1522_nested_event_stream_json(tmp_path: Path) -> None:
    """Verify exact agy 1.5.22 stream-json envelope: `event` discriminator + nested `step_update`/`result`."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    stub_script = tmp_path / "agy_v1522_stub.py"
    stub_script.write_text(
        """
import json, sys
print(json.dumps({
    "event": "init",
    "conversation_id": "6f1db163-ad84-46c7-80ff-a193ccf25660",
    "init": {"model": "gemini-4-neon", "cwd": "."},
}), flush=True)
print(json.dumps({
    "event": "step_update",
    "step_update": {
        "conversation_id": "6f1db163-ad84-46c7-80ff-a193ccf25660",
        "step_index": 0,
        "state": "DONE",
        "step_type": "user_input",
    },
}), flush=True)
print(json.dumps({
    "event": "step_update",
    "step_update": {
        "conversation_id": "6f1db163-ad84-46c7-80ff-a193ccf25660",
        "step_index": 1,
        "state": "ACTIVE",
        "step_type": "agent_response",
        "text_delta": "Hello",
    },
}), flush=True)
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": "6f1db163-ad84-46c7-80ff-a193ccf25660",
        "status": "SUCCESS",
        "response": "# KT Architecture Analysis\\nRecommend hybrid CPU+NPU route.\\n\\n## Unverified Blockers\\n- Need Gerrit repo clone\\n",
        "usage": {"input_tokens": 11435, "output_tokens": 55, "cache_read_tokens": 2048},
    },
}), flush=True)
sys.exit(0)
""",
        encoding="utf-8",
    )

    seat = DEFAULT_SEATS["neon"].model_copy(deep=True)
    provider = AgyCliProvider(seat, binary=[sys.executable, str(stub_script)], output_format="stream-json")
    hbs: list[tuple[str, str]] = []

    async def on_hb(sid: str, msg: str) -> None:
        hbs.append((sid, msg))

    prop = await provider.generate_proposal("Evaluate KT architecture", workspace, heartbeat=on_hb)
    assert provider.remote_session_id == "6f1db163-ad84-46c7-80ff-a193ccf25660"
    assert "KT Architecture Analysis" in prop.content
    assert prop.unverified_blockers == ["Need Gerrit repo clone"]
    assert prop.usage.input_tokens == 11435
    assert prop.usage.cached_tokens == 2048
    assert prop.usage.output_tokens == 55
    assert len(hbs) >= 2


async def test_agy_provider_round1_round2_stream_json_and_v1510_immunity(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    stub_script, log_file = _write_agy_stub(tmp_path)

    seat = DEFAULT_SEATS["opus"].model_copy(deep=True)
    provider = AgyCliProvider(
        seat,
        binary=[sys.executable, str(stub_script)],
        output_format="stream-json",
    )

    heartbeats: list[tuple[str, str]] = []

    async def on_hb(seat_id: str, msg: str) -> None:
        heartbeats.append((seat_id, msg))

    # Round 1: proposal
    proposal = await provider.generate_proposal(
        "Design WAL persistence",
        workspace,
        heartbeat=on_hb,
    )
    assert proposal.seat_id == "opus"
    assert proposal.model_id == "claude-opus-5.5"
    assert "SQLite WAL" in proposal.content
    assert proposal.unverified_blockers == ["Need benchmark on WSL2 9P mount"]
    assert proposal.usage.input_tokens == 1000
    assert proposal.usage.cached_tokens == 200
    assert proposal.usage.output_tokens == 350
    assert provider.remote_session_id == "conv-opus-01"
    assert len(heartbeats) >= 2
    assert any("Reading schemas.py" in m for _, m in heartbeats)

    # Round 2: structured ballot (must pass --conversation & temp --json-schema)
    ballot, usage_r2 = await provider.submit_ballot(
        "Vote on draft_v1",
        workspace,
        heartbeat=on_hb,
    )
    assert isinstance(ballot, Ballot)
    assert ballot.verdict == Verdict.APPROVE
    assert usage_r2.cached_tokens == 950
    assert provider.usage.input_tokens == 2200
    assert provider.usage.cached_tokens == 1150
    assert provider.usage.output_tokens == 560

    # Verify agy v1.5.10 historical error leak + non-zero exit code immunity (structured + plain text)
    ballot_leak, usage_leak = await provider.submit_ballot(
        "FORCE_V1510_LEAK",
        workspace,
    )
    assert ballot_leak.verdict == Verdict.APPROVE
    assert usage_leak.cached_tokens == 400

    draft_leak, usage_draft_leak = await provider.synthesize_draft(
        "FORCE_V1510_TEXT_LEAK",
        workspace,
    )
    assert "Clean consensus draft" in draft_leak
    assert usage_draft_leak.cached_tokens == 250

    # Verify probe coder uses --mode=auto and does NOT overwrite debate remote_session_id
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    probe_out, _ = await provider.run_probe_coder("Run bench", sandbox)
    assert probe_out["exit_code"] == 0
    assert probe_out["metrics"] == {"wal_tps": 4200}
    assert provider.remote_session_id == "conv-opus-01"

    # Inspect exact argv recorded by stub across all 5 calls
    calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 5

    r1_argv = calls[0]["argv"]
    assert r1_argv[r1_argv.index("--model") + 1] == "claude-opus-5-5"
    assert "--mode=plan" in r1_argv
    assert r1_argv[r1_argv.index("--add-dir") + 1] == str(workspace)
    assert "--disable-slash-commands" not in r1_argv
    assert "--verbose" not in r1_argv
    assert "--conversation" not in r1_argv
    assert r1_argv[-2] == "-p"

    r2_argv = calls[1]["argv"]
    assert r2_argv[r2_argv.index("--conversation") + 1] == "conv-opus-01"
    assert "--mode=plan" in r2_argv
    assert "--verbose" not in r2_argv
    assert r2_argv[-2:] == ["-p", "Vote on draft_v1"]
    assert calls[1]["schema_exists"] is True
    # Temp schema file must have been cleaned up in finally
    temp_schema_path = Path(r2_argv[r2_argv.index("--json-schema") + 1])
    assert not temp_schema_path.exists()

    probe_argv = calls[4]["argv"]
    assert "--mode=auto" in probe_argv
    assert probe_argv[probe_argv.index("--add-dir") + 1] == str(sandbox)
    assert "--conversation" not in probe_argv
    assert probe_argv[-2:] == ["-p", "Run bench"]

    # Hard failure with empty stdout raises ProviderError
    with pytest.raises(ProviderError):
        await provider.synthesize_draft("FORCE_HARD_FAIL", workspace)


async def test_agy_provider_json_output_format(tmp_path: Path) -> None:
    workspace = tmp_path / "repo_json"
    workspace.mkdir()
    stub_script, _ = _write_agy_stub(tmp_path)

    seat = DEFAULT_SEATS["neon"].model_copy(deep=True)
    provider = AgyCliProvider(
        seat,
        binary=[sys.executable, str(stub_script)],
        output_format="json",
        env={"COUNCIL_TEST_MARKER": "1"},
    )
    audit, usage = await provider.audit_probe("Audit probe script", workspace)
    assert isinstance(audit, ProbeAuditResult)
    assert audit.is_authentic is True
    assert usage.cached_tokens == 100
    assert provider.remote_session_id == "conv-json-77"


# ---------------------------------------------------------------------------
# CodexCliProvider unit + CLI stub tests
# ---------------------------------------------------------------------------


def test_codex_build_argv_round1_and_resume(tmp_path: Path) -> None:
    seat = DEFAULT_SEATS["sol"].model_copy(deep=True)
    provider_posix = CodexCliProvider(seat, is_windows=False)
    schema_path = tmp_path / "ballot_schema.json"

    argv_r1 = provider_posix.build_argv("Inspect repo", tmp_path)
    assert argv_r1 == [
        "codex",
        "exec",
        "-m",
        "gpt-6.2-sol",
        "-c",
        'model_reasoning_effort="high"',
        "--sandbox",
        "read-only",
        "-C",
        str(tmp_path),
        "--skip-git-repo-check",
        "--json",
        "Inspect repo",
    ]

    argv_r1_schema = provider_posix.build_argv("Inspect repo", tmp_path, schema_file=schema_path)
    assert argv_r1_schema == [
        "codex",
        "exec",
        "-m",
        "gpt-6.2-sol",
        "-c",
        'model_reasoning_effort="high"',
        "--sandbox",
        "read-only",
        "-C",
        str(tmp_path),
        "--skip-git-repo-check",
        "--output-schema",
        str(schema_path),
        "--json",
        "Inspect repo",
    ]

    provider_posix.remote_session_id = "thr_019abc"
    argv_r2 = provider_posix.build_argv("Vote now", tmp_path, schema_file=schema_path)
    assert argv_r2 == [
        "codex",
        "exec",
        "resume",
        "-m",
        "gpt-6.2-sol",
        "-c",
        'model_reasoning_effort="high"',
        "-c",
        'sandbox_mode="read-only"',
        "--skip-git-repo-check",
        "--output-schema",
        str(schema_path),
        "--json",
        "thr_019abc",
        "Vote now",
    ]
    assert "--sandbox" not in argv_r2
    assert "-C" not in argv_r2

    # Windows headless safety: forces unelevated restricted-token sandbox + empty mcp_servers
    provider_win = CodexCliProvider(seat, is_windows=True)
    win_r1 = provider_win.build_argv("Inspect repo", tmp_path)
    assert win_r1 == [
        "codex",
        "exec",
        "-m",
        "gpt-6.2-sol",
        "-c",
        'model_reasoning_effort="high"',
        "-c",
        'windows.sandbox="unelevated"',
        "-c",
        "mcp_servers={}",
        "--sandbox",
        "read-only",
        "-C",
        str(tmp_path),
        "--skip-git-repo-check",
        "--json",
        "Inspect repo",
    ]
    provider_win.remote_session_id = "thr_019win"
    win_r2 = provider_win.build_argv("Vote now", tmp_path, schema_file=schema_path)
    assert win_r2 == [
        "codex",
        "exec",
        "resume",
        "-m",
        "gpt-6.2-sol",
        "-c",
        'model_reasoning_effort="high"',
        "-c",
        'sandbox_mode="read-only"',
        "-c",
        'windows.sandbox="unelevated"',
        "-c",
        "mcp_servers={}",
        "--skip-git-repo-check",
        "--output-schema",
        str(schema_path),
        "--json",
        "thr_019win",
        "Vote now",
    ]


def _write_codex_stub(tmp_path: Path) -> tuple[Path, Path]:
    log_file = tmp_path / "codex_calls.jsonl"
    stub_script = tmp_path / "codex_stub.py"
    stub_code = f"""
import json
import os
import sys
from pathlib import Path

LOG_FILE = Path({str(log_file)!r})
args = sys.argv[1:]

schema_exists = False
if "--output-schema" in args:
    schema_path = Path(args[args.index("--output-schema") + 1])
    schema_exists = schema_path.exists()

record = {{
    "argv": args,
    "cwd": os.getcwd(),
    "schema_exists": schema_exists,
}}
with LOG_FILE.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(record) + "\\n")

prompt = args[-1] if args else ""
is_resume = len(args) >= 2 and args[0] == "exec" and args[1] == "resume"

if "FORCE_FAIL" in prompt:
    print(json.dumps({{"type": "turn.failed", "error": {{"message": "upstream overloaded"}}}}), flush=True)
    sys.exit(1)

if not is_resume:
    print(json.dumps({{"type": "thread.started", "thread_id": "thread-sol-9001"}}), flush=True)
    print(json.dumps({{"type": "item.started", "item": {{"id": "i1", "type": "command_execution", "command": "rg -n WAL src/"}}}}), flush=True)
    print(json.dumps({{"type": "item.completed", "item": {{"id": "i2", "type": "reasoning", "text": "Internal thought should not overwrite answer"}}}}), flush=True)
    print(json.dumps({{"type": "item.completed", "item": {{"id": "i3", "type": "agent_message", "text": "# Sol Proposal\\nEnforce WAL busy_timeout=5000."}}}}), flush=True)
    print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 1800, "cached_input_tokens": 0, "output_tokens": 420}}}}), flush=True)
    sys.exit(0)

if "AUDIT_PROBE" in prompt:
    print(json.dumps({{"type": "item.started", "item": {{"id": "i4", "type": "mcp_tool_call", "tool": "read_file"}}}}), flush=True)
    print(json.dumps({{"type": "item.completed", "item": {{"id": "i5", "type": "agent_message", "text": json.dumps({repr(_sample_audit_dict(False))})}}}}), flush=True)
    print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 900, "cached_input_tokens": 700, "output_tokens": 110}}}}), flush=True)
    sys.exit(0)

# Resume ballot
print(json.dumps({{"type": "item.started", "item": {{"id": "i6", "type": "command_execution", "command": "cat src/council/storage.py"}}}}), flush=True)
print(json.dumps({{"type": "item.completed", "item": {{"id": "i7", "type": "agent_message", "text": json.dumps({repr(_sample_ballot_dict("APPROVE"))})}}}}), flush=True)
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 2100, "cached_input_tokens": 1650, "output_tokens": 180}}}}), flush=True)
"""
    stub_script.write_text(stub_code, encoding="utf-8")
    return stub_script, log_file


async def test_codex_provider_round1_and_round2_resume_jsonl(tmp_path: Path) -> None:
    workspace = tmp_path / "codex_ws"
    workspace.mkdir()
    stub_script, log_file = _write_codex_stub(tmp_path)

    seat = DEFAULT_SEATS["sol"].model_copy(deep=True)
    provider = CodexCliProvider(
        seat,
        binary=[sys.executable, str(stub_script)],
    )

    heartbeats: list[tuple[str, str]] = []

    def on_hb_sync(seat_id: str, msg: str) -> None:
        heartbeats.append((seat_id, msg))

    # Round 1
    proposal = await provider.generate_proposal(
        "Analyze storage locking",
        workspace,
        heartbeat=on_hb_sync,
    )
    assert proposal.seat_id == "sol"
    assert proposal.content == "# Sol Proposal\nEnforce WAL busy_timeout=5000."
    assert provider.remote_session_id == "thread-sol-9001"
    assert proposal.usage.input_tokens == 1800
    assert proposal.usage.cached_tokens == 0
    assert proposal.usage.output_tokens == 420
    assert any("rg -n WAL src/" in m for _, m in heartbeats)

    # Round 2 ballot via `exec resume`
    ballot, usage_r2 = await provider.submit_ballot(
        "Review draft_v1",
        workspace,
        heartbeat=on_hb_sync,
    )
    assert ballot.verdict == Verdict.APPROVE
    assert usage_r2.input_tokens == 2100
    assert usage_r2.cached_tokens == 1650
    assert usage_r2.output_tokens == 180

    # Round 3 audit_probe
    audit, usage_r3 = await provider.audit_probe("AUDIT_PROBE script", workspace)
    assert audit.is_authentic is False
    assert "hardcoded_metrics" in audit.cheat_flags
    assert usage_r3.cached_tokens == 700
    assert provider.usage.input_tokens == 4800
    assert provider.usage.cached_tokens == 2350
    assert provider.usage.output_tokens == 710

    calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 3

    # Exact Round 1 argv check
    r1 = calls[0]["argv"]
    win_extra = ["-c", 'windows.sandbox="unelevated"', "-c", "mcp_servers={}"] if os.name == "nt" else []
    assert r1[:-1] == [
        "exec",
        "-m",
        "gpt-6.2-sol",
        "-c",
        'model_reasoning_effort="high"',
        *win_extra,
        "--sandbox",
        "read-only",
        "-C",
        str(workspace),
        "--skip-git-repo-check",
        "--json",
    ]

    # Exact Round 2 resume argv check (NO --sandbox, NO -C, explicit -m, -c effort, -c read-only, cwd=workspace)
    r2 = calls[1]["argv"]
    expected_r2_prefix = [
        "exec",
        "resume",
        "-m",
        "gpt-6.2-sol",
        "-c",
        'model_reasoning_effort="high"',
        "-c",
        'sandbox_mode="read-only"',
        *win_extra,
        "--skip-git-repo-check",
    ]
    assert r2[: len(expected_r2_prefix)] == expected_r2_prefix
    assert "--sandbox" not in r2
    assert "-C" not in r2
    schema_idx = r2.index("--output-schema")
    assert calls[1]["schema_exists"] is True
    assert not Path(r2[schema_idx + 1]).exists()  # Cleaned up in finally
    assert r2[schema_idx + 2 :] == ["--json", "thread-sol-9001", "Review draft_v1"]
    assert Path(calls[1]["cwd"]).resolve() == workspace.resolve()

    with pytest.raises(ProviderError):
        await provider.synthesize_draft("FORCE_FAIL", workspace)


# ---------------------------------------------------------------------------
# OpenAiHttpProvider tests (Responses, Chat Completions, Retries, Repo Tools, Traversal)
# ---------------------------------------------------------------------------


def _make_http_seat(wire_api: str = "responses") -> tuple[SeatConfig, HttpProviderConfig]:
    prov_cfg = HttpProviderConfig(
        name="relay-test",
        base_url="https://relay.example.test/v1",
        api_key_env="TEST_COUNCIL_API_KEY",
        wire_api=wire_api,  # type: ignore[arg-type]
        models=["gpt-6.2-sol"],
    )
    seat = SeatConfig(
        seat_id="relay-test:gpt-6.2-sol",
        display_name="GPT-6.2 Sol (relay)",
        channel=ChannelType.HTTP,
        model_id="gpt-6.2-sol",
        provider_name="relay-test",
    )
    return seat, prov_cfg


def test_repo_path_traversal_guard_direct(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    inside = workspace / "src" / "app.py"
    inside.parent.mkdir(parents=True)
    inside.write_text("line1\nline2\nline3\n", encoding="utf-8")

    outside = tmp_path / "outside_secret.txt"
    outside.write_text("TOP_SECRET_VALUE", encoding="utf-8")

    # Safe operations succeed
    resolved = resolve_safe_repo_path(workspace, "src/app.py")
    assert resolved == inside.resolve()
    listed = list_repo_files(workspace)
    assert "src/app.py" in listed["files"]
    content = read_repo_file(workspace, "src/app.py", start_line=1, end_line=2)
    assert "1: line1" in content["content"]
    assert "2: line2" in content["content"]

    # Relative traversal rejected
    with pytest.raises(PermissionError):
        resolve_safe_repo_path(workspace, "../outside_secret.txt")
    with pytest.raises(PermissionError):
        read_repo_file(workspace, "../outside_secret.txt")
    with pytest.raises(PermissionError):
        list_repo_files(workspace, "..")

    # Absolute path outside workspace rejected
    with pytest.raises(PermissionError):
        resolve_safe_repo_path(workspace, str(outside))
    with pytest.raises(PermissionError):
        read_repo_file(workspace, str(outside))

    # Null byte rejected
    with pytest.raises(PermissionError):
        resolve_safe_repo_path(workspace, "src/app.py\x00.txt")


async def test_http_provider_responses_api_tools_and_traversal_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_COUNCIL_API_KEY", "sk-test-env-secret-999")

    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "README.md").write_text("# Demo Repo\nWAL enabled.\n", encoding="utf-8")
    outside = tmp_path / "secret.env"
    outside.write_text("DO_NOT_LEAK=12345", encoding="utf-8")

    seen_requests: list[dict[str, Any]] = []
    seen_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/responses"
        seen_auth.append(request.headers.get("Authorization", ""))
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append(body)
        step = len(seen_requests)

        if step == 1:
            return httpx.Response(
                200,
                json={
                    "id": "resp_step1",
                    "output": [
                        {
                            "type": "function_call",
                            "call_id": "fc_list",
                            "name": "list_repo_files",
                            "arguments": json.dumps({"subpath": "."}),
                        }
                    ],
                    "usage": {"input_tokens": 400, "output_tokens": 30},
                },
            )
        if step == 2:
            # Verify previous_response_id chained and list_repo_files output passed
            assert body["previous_response_id"] == "resp_step1"
            tool_out = json.loads(body["input"][0]["output"])
            assert "README.md" in tool_out["files"]
            # Ask to read both legitimate file and malicious ../ traversal path
            return httpx.Response(
                200,
                json={
                    "id": "resp_step2",
                    "output": [
                        {
                            "type": "function_call",
                            "call_id": "fc_good",
                            "name": "read_repo_file",
                            "arguments": json.dumps({"path": "README.md"}),
                        },
                        {
                            "type": "function_call",
                            "call_id": "fc_evil",
                            "name": "read_repo_file",
                            "arguments": json.dumps({"path": "../secret.env"}),
                        },
                    ],
                    "usage": {
                        "input_tokens": 500,
                        "input_tokens_details": {"cached_tokens": 350},
                        "output_tokens": 40,
                    },
                },
            )
        # Step 3: verify traversal was blocked and secret never leaked
        outputs_by_id = {item["call_id"]: json.loads(item["output"]) for item in body["input"]}
        assert "WAL enabled." in outputs_by_id["fc_good"]["content"]
        assert outputs_by_id["fc_evil"]["blocked"] is True
        assert "Path traversal rejected" in outputs_by_id["fc_evil"]["error"]
        assert "DO_NOT_LEAK" not in json.dumps(outputs_by_id)
        return httpx.Response(
            200,
            json={
                "id": "resp_step3",
                "output_text": json.dumps(_sample_ballot_dict("APPROVE")),
                "usage": {
                    "input_tokens": 600,
                    "input_tokens_details": {"cached_tokens": 450},
                    "output_tokens": 100,
                },
            },
        )

    seat, prov_cfg = _make_http_seat("responses")
    provider = OpenAiHttpProvider(
        seat,
        prov_cfg,
        transport=httpx.MockTransport(handler),
        base_backoff_sec=0.0,
    )
    heartbeats: list[str] = []

    ballot, turn_usage = await provider.submit_ballot(
        "Review repo and vote",
        workspace,
        heartbeat=lambda _sid, m: heartbeats.append(m),
    )
    assert ballot.verdict == Verdict.APPROVE
    assert provider.remote_session_id == "resp_step3"
    assert all(h == "Bearer sk-test-env-secret-999" for h in seen_auth)
    assert turn_usage.input_tokens == 1500
    assert turn_usage.cached_tokens == 800
    assert turn_usage.output_tokens == 170
    assert any("list_repo_files" in m for m in heartbeats)
    assert any("read_repo_file" in m for m in heartbeats)
    # Schema enforcement attached on Responses API
    assert seen_requests[0]["text"]["format"]["type"] == "json_schema"
    assert seen_requests[0]["text"]["format"]["strict"] is True


async def test_http_provider_chat_completions_retries_and_max_tool_steps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_COUNCIL_API_KEY", "sk-chat-key-456")

    workspace = tmp_path / "chat_repo"
    workspace.mkdir()
    (workspace / "main.py").write_text("def hello():\n    return 'world'\n", encoding="utf-8")

    # 1) Test 429 + 503 retries followed by 200 success on chat/completions
    retry_attempts = 0

    def retry_handler(request: httpx.Request) -> httpx.Response:
        nonlocal retry_attempts
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer sk-chat-key-456"
        retry_attempts += 1
        if retry_attempts == 1:
            return httpx.Response(429, text="rate limited")
        if retry_attempts == 2:
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "# Draft v1\nConsensus architecture.",
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 800,
                    "prompt_tokens_details": {"cached_tokens": 500},
                    "completion_tokens": 150,
                },
            },
        )

    seat, prov_cfg = _make_http_seat("chat_completions")
    provider = OpenAiHttpProvider(
        seat,
        prov_cfg,
        transport=httpx.MockTransport(retry_handler),
        max_retries=2,
        base_backoff_sec=0.0,
    )
    draft, usage = await provider.synthesize_draft("Synthesize draft", workspace)
    assert retry_attempts == 3
    assert "Consensus architecture." in draft
    assert usage.input_tokens == 800
    assert usage.cached_tokens == 500
    assert usage.output_tokens == 150

    # 2) Test exhausted 503 retries raise ProviderError
    exhausted_attempts = 0

    def always_503(_request: httpx.Request) -> httpx.Response:
        nonlocal exhausted_attempts
        exhausted_attempts += 1
        return httpx.Response(503, text="down")

    failing_provider = OpenAiHttpProvider(
        seat,
        prov_cfg,
        transport=httpx.MockTransport(always_503),
        max_retries=2,
        base_backoff_sec=0.0,
    )
    with pytest.raises(ProviderError, match="HTTP 503"):
        await failing_provider.synthesize_draft("Try again", workspace)
    assert exhausted_attempts == 3

    # 3) Test Chat Completions tool loop capped at max_tool_steps=4
    tool_call_turns = 0

    def loop_handler(request: httpx.Request) -> httpx.Response:
        nonlocal tool_call_turns
        body = json.loads(request.content.decode("utf-8"))
        if "tools" in body:
            tool_call_turns += 1
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": f"tc_{tool_call_turns}",
                                        "type": "function",
                                        "function": {
                                            "name": "read_repo_file",
                                            "arguments": json.dumps({"path": "main.py"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                },
            )
        # 5th call has tools omitted once max_tool_steps=4 reached
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(_sample_audit_dict(True)),
                        }
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 40},
            },
        )

    loop_provider = OpenAiHttpProvider(
        seat,
        prov_cfg,
        transport=httpx.MockTransport(loop_handler),
        max_tool_steps=4,
        base_backoff_sec=0.0,
    )
    audit, audit_usage = await loop_provider.audit_probe("Audit probe", workspace)
    assert tool_call_turns == 4
    assert audit.is_authentic is True
    assert audit_usage.input_tokens == 520
    assert audit_usage.output_tokens == 120


async def test_http_provider_retries_network_timeout(tmp_path: Path) -> None:
    attempts = 0

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("timed out", request=request)
        if attempts == 2:
            raise httpx.ConnectError("connection reset", request=request)
        return httpx.Response(
            200,
            json={
                "id": "resp_recovered",
                "output_text": "# Recovered Proposal\nAll good.",
                "usage": {"input_tokens": 100, "output_tokens": 25},
            },
        )

    seat, prov_cfg = _make_http_seat("responses")
    async with httpx.AsyncClient(transport=httpx.MockTransport(flaky_handler)) as injected:
        provider = OpenAiHttpProvider(
            seat,
            prov_cfg,
            client=injected,
            max_retries=2,
            base_backoff_sec=0.0,
        )
        proposal = await provider.generate_proposal("Question", tmp_path)
    assert attempts == 3
    assert "Recovered Proposal" in proposal.content


# ---------------------------------------------------------------------------
# Factory tests
# ---------------------------------------------------------------------------


def test_create_provider_factory() -> None:
    agy_prov = create_provider(DEFAULT_SEATS["neon"])
    assert isinstance(agy_prov, AgyCliProvider)

    codex_prov = create_provider(DEFAULT_SEATS["astra"])
    assert isinstance(codex_prov, CodexCliProvider)

    seat, prov_cfg = _make_http_seat("responses")
    cfg = CouncilConfig(providers=[prov_cfg])
    http_prov = create_provider(seat, cfg=cfg)
    assert isinstance(http_prov, OpenAiHttpProvider)

    with pytest.raises(ValueError, match="not found"):
        create_provider(seat, cfg=CouncilConfig())
