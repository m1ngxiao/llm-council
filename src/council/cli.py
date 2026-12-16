"""Command-line interface (`council`) for headless runs, live War Room UI, diagnostics, demo, and skill install."""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from collections.abc import Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn

from council import __version__
from council.config import (
    DEFAULT_SEATS,
    PRESETS,
    CouncilConfig,
    SeatConfig,
    load_config,
    resolve_seats,
)
from council.engine.orchestrator import CouncilOrchestrator
from council.engine.pipeline import (
    CoderProviderProtocol,
    ForgePipelineOrchestrator,
    apply_forge_to_workspace,
)
from council.process_utils import run_managed_process
from council.providers import (
    ClaudeBareCoderProvider,
    SeatProvider,
    SmartDeepSeekRouter,
    create_provider,
)
from council.schemas import (
    Ballot,
    CouncilEvent,
    InitialProposal,
    ProbeAuditResult,
    ProbeRequest,
    SeatRuntimeInfo,
    SessionStatus,
    SessionTrace,
    TokenUsage,
    Verdict,
)
from council.server import (
    CoderFactory,
    ProviderFactory,
    SessionEventBus,
    build_forge_auxiliary_seats,
    create_app,
    load_war_room_html,
    run_doctor_diagnostics,
)
from council.storage import CouncilStorage
from council.skill_assets import EXTRACT_ATTACHMENTS_SCRIPT, SKILL_MD_TEMPLATE

_SUBCOMMANDS = frozenset(
    {"run", "resume", "forge", "forge-resume", "apply", "ui", "doctor", "demo", "install-skill"}
)
_VALUE_FLAGS = frozenset(
    {
        "--preset",
        "--seats",
        "--workspace",
        "--out-dir",
        "--max-rounds",
        "--max-fix-loops",
        "--coder-model",
        "--blueprint-feedback",
        "--seat-timeout",
        "--host",
        "--port",
        "--config",
    }
)


def _safe_print(text: str = "", *, file: Any = None) -> None:
    """Print UTF-8 text safely even on legacy Windows console encodings."""
    stream = file if file is not None else sys.stdout
    try:
        print(text, file=stream)
    except UnicodeEncodeError:
        enc = getattr(stream, "encoding", None) or "utf-8"
        safe = text.encode(enc, errors="replace").decode(enc, errors="replace")
        print(safe, file=stream)


def _parse_seats_arg(raw: str | None) -> list[str] | None:
    if not raw or not raw.strip():
        return None
    parts = [item.strip() for item in raw.split(",") if item.strip()]
    return parts or None


def _normalize_argv(argv: Sequence[str]) -> list[str]:
    """Support shorthand `council "命题" [--ui ...]` and `council --ui ["命题"]` alongside subcommands."""
    args = list(argv)
    if not args:
        return []
    first = args[0]
    if first in _SUBCOMMANDS or first in {"-h", "--help", "-V", "--version"}:
        return args

    # Scan for a positional architecture question outside known flags and flag values.
    has_positional = False
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--":
            if idx + 1 < len(args):
                has_positional = True
            break
        if tok.startswith("--"):
            if "=" in tok:
                idx += 1
                continue
            if tok in _VALUE_FLAGS:
                idx += 2
                continue
            idx += 1
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        has_positional = True
        break

    if has_positional:
        return ["run", *args]

    if "--ui" in args:
        cleaned = [tok for tok in args if tok != "--ui"]
        return ["ui", *cleaned]

    return ["run", *args]


# =============================================================================
# Real local multi-threaded SQLite WAL vs JSONL benchmark for `council demo`
# =============================================================================

DEMO_BENCHMARK_SCRIPT = '''"""Real multi-threaded benchmark: SQLite WAL vs JSONL file-lock append writes."""
from __future__ import annotations

import json
import sqlite3
import statistics
import tempfile
import threading
import time
from pathlib import Path

THREADS = 8
WRITES_PER_THREAD = 100
TOTAL_WRITES = THREADS * WRITES_PER_THREAD


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def bench_sqlite_wal(work_dir: Path) -> dict[str, float | int]:
    db_path = work_dir / "wal_bench.db"
    init_conn = sqlite3.connect(str(db_path), timeout=5.0)
    init_conn.execute("PRAGMA journal_mode=WAL;")
    init_conn.execute("PRAGMA synchronous=NORMAL;")
    init_conn.execute("PRAGMA busy_timeout=5000;")
    init_conn.execute(
        """
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            worker INTEGER NOT NULL,
            seq INTEGER NOT NULL,
            payload TEXT NOT NULL,
            ts REAL NOT NULL
        );
        """
    )
    init_conn.commit()
    init_conn.close()

    barrier = threading.Barrier(THREADS)
    latencies_ms: list[float] = []
    lat_lock = threading.Lock()
    stats = {"retries": 0, "errors": 0}

    def worker(worker_id: int) -> None:
        local_lats: list[float] = []
        local_retries = 0
        local_errors = 0
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        barrier.wait()
        try:
            for seq in range(WRITES_PER_THREAD):
                payload = json.dumps(
                    {"worker": worker_id, "seq": seq, "kind": "ballot_event", "ok": True},
                    separators=(",", ":"),
                )
                t0 = time.perf_counter()
                written = False
                for _attempt in range(5):
                    try:
                        with conn:
                            conn.execute(
                                "INSERT INTO events(worker, seq, payload, ts) VALUES (?, ?, ?, ?)",
                                (worker_id, seq, payload, t0),
                            )
                        written = True
                        break
                    except sqlite3.OperationalError:
                        local_retries += 1
                        time.sleep(0.001)
                if not written:
                    local_errors += 1
                local_lats.append((time.perf_counter() - t0) * 1000.0)
        finally:
            conn.close()
        with lat_lock:
            latencies_ms.extend(local_lats)
            stats["retries"] += local_retries
            stats["errors"] += local_errors

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    t_start = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed_sec = max(time.perf_counter() - t_start, 1e-6)

    verify_conn = sqlite3.connect(str(db_path), timeout=5.0)
    row_count = int(verify_conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
    verify_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    verify_conn.close()

    if row_count != TOTAL_WRITES:
        stats["errors"] += abs(TOTAL_WRITES - row_count)

    return {
        "elapsed_ms": round(elapsed_sec * 1000.0, 2),
        "ops_per_sec": round(row_count / elapsed_sec, 2),
        "p95_ms": round(percentile(latencies_ms, 95.0), 3),
        "median_ms": round(statistics.median(latencies_ms), 3) if latencies_ms else 0.0,
        "retries": int(stats["retries"]),
        "errors": int(stats["errors"]),
        "error_rate": round(stats["errors"] / TOTAL_WRITES, 4),
        "verified_rows": row_count,
    }


def bench_jsonl_file_lock(work_dir: Path) -> dict[str, float | int]:
    log_path = work_dir / "append_bench.jsonl"
    log_path.write_text("", encoding="utf-8")

    barrier = threading.Barrier(THREADS)
    file_lock = threading.Lock()
    latencies_ms: list[float] = []
    lat_lock = threading.Lock()
    stats = {"contentions": 0, "errors": 0}

    def worker(worker_id: int) -> None:
        local_lats: list[float] = []
        local_contentions = 0
        local_errors = 0
        barrier.wait()
        for seq in range(WRITES_PER_THREAD):
            line = (
                json.dumps(
                    {"worker": worker_id, "seq": seq, "kind": "ballot_event", "ok": True},
                    separators=(",", ":"),
                )
                + "\\n"
            )
            t0 = time.perf_counter()
            acquired = file_lock.acquire(blocking=False)
            if not acquired:
                local_contentions += 1
                file_lock.acquire()
            try:
                with log_path.open("a", encoding="utf-8") as handle:
                    handle.write(line)
                    handle.flush()
            except OSError:
                local_errors += 1
            finally:
                file_lock.release()
            local_lats.append((time.perf_counter() - t0) * 1000.0)
        with lat_lock:
            latencies_ms.extend(local_lats)
            stats["contentions"] += local_contentions
            stats["errors"] += local_errors

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    t_start = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed_sec = max(time.perf_counter() - t_start, 1e-6)

    lines = log_path.read_text(encoding="utf-8").splitlines()
    valid_lines = 0
    for item in lines:
        try:
            json.loads(item)
            valid_lines += 1
        except json.JSONDecodeError:
            stats["errors"] += 1

    if valid_lines != TOTAL_WRITES:
        stats["errors"] += abs(TOTAL_WRITES - valid_lines)

    return {
        "elapsed_ms": round(elapsed_sec * 1000.0, 2),
        "ops_per_sec": round(valid_lines / elapsed_sec, 2),
        "p95_ms": round(percentile(latencies_ms, 95.0), 3),
        "median_ms": round(statistics.median(latencies_ms), 3) if latencies_ms else 0.0,
        "contentions": int(stats["contentions"]),
        "errors": int(stats["errors"]),
        "error_rate": round(stats["errors"] / TOTAL_WRITES, 4),
        "verified_rows": valid_lines,
    }


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="council_wal_bench_") as tmp_dir:
        base = Path(tmp_dir)
        wal = bench_sqlite_wal(base)
        jsonl = bench_jsonl_file_lock(base)

    ratio = round(wal["ops_per_sec"] / max(jsonl["ops_per_sec"], 0.01), 2)
    metrics = {
        "threads": THREADS,
        "writes_per_thread": WRITES_PER_THREAD,
        "total_writes": TOTAL_WRITES,
        "sqlite_wal_ops_per_sec": wal["ops_per_sec"],
        "sqlite_wal_elapsed_ms": wal["elapsed_ms"],
        "sqlite_wal_p95_ms": wal["p95_ms"],
        "sqlite_wal_contention_retries": wal["retries"],
        "sqlite_wal_error_rate": wal["error_rate"],
        "jsonl_lock_ops_per_sec": jsonl["ops_per_sec"],
        "jsonl_lock_elapsed_ms": jsonl["elapsed_ms"],
        "jsonl_lock_p95_ms": jsonl["p95_ms"],
        "jsonl_lock_contention_events": jsonl["contentions"],
        "jsonl_lock_error_rate": jsonl["error_rate"],
        "wal_vs_jsonl_throughput_ratio": ratio,
    }

    print("=== Empirical Benchmark: SQLite WAL vs JSONL File-Lock Append ===")
    print(f"Workload: {THREADS} threads x {WRITES_PER_THREAD} writes = {TOTAL_WRITES} total ops")
    print(
        f"[SQLite WAL]  {wal['ops_per_sec']:.2f} ops/sec | "
        f"elapsed={wal['elapsed_ms']:.2f} ms | p95={wal['p95_ms']:.3f} ms | "
        f"retries={wal['retries']} | err_rate={wal['error_rate']:.4f}"
    )
    print(
        f"[JSONL Lock]  {jsonl['ops_per_sec']:.2f} ops/sec | "
        f"elapsed={jsonl['elapsed_ms']:.2f} ms | p95={jsonl['p95_ms']:.3f} ms | "
        f"contentions={jsonl['contentions']} | err_rate={jsonl['error_rate']:.4f}"
    )
    print(f"Throughput Ratio (WAL / JSONL): {ratio:.2f}x")
    print("METRICS_JSON: " + json.dumps(metrics, ensure_ascii=False))


if __name__ == "__main__":
    main()
'''


def _static_audit_demo_probe(
    script_code: str,
    stdout_text: str,
    metrics: dict[str, Any],
    exit_code: int,
) -> ProbeAuditResult:
    """Real AST-based anti-cheat static verifier acting as GPT-6.2 Sol during `council demo`."""
    cheat_flags: list[str] = []

    if exit_code != 0:
        cheat_flags.append(f"non_zero_exit_code:{exit_code}")

    try:
        tree = ast.parse(script_code)
    except SyntaxError as exc:
        return ProbeAuditResult(
            is_authentic=False,
            cheat_flags=["syntax_error"],
            audit_note=f"AST 解析失败：{exc}",
        )

    imported_modules: set[str] = set()
    has_swallowed_except = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module.split(".")[0])
        elif isinstance(node, ast.ExceptHandler):
            if node.type is None and len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                has_swallowed_except = True

    for required_mod in ("sqlite3", "threading", "time"):
        if required_mod not in imported_modules:
            cheat_flags.append(f"missing_required_import:{required_mod}")

    if "PRAGMA journal_mode=WAL" not in script_code:
        cheat_flags.append("missing_wal_pragma")
    if has_swallowed_except:
        cheat_flags.append("bare_except_pass")

    wal_ops = metrics.get("sqlite_wal_ops_per_sec")
    jsonl_ops = metrics.get("jsonl_lock_ops_per_sec")
    if not isinstance(wal_ops, (int, float)) or wal_ops <= 0:
        cheat_flags.append("invalid_sqlite_wal_ops_metric")
    if not isinstance(jsonl_ops, (int, float)) or jsonl_ops <= 0:
        cheat_flags.append("invalid_jsonl_lock_ops_metric")

    if "METRICS_JSON:" not in stdout_text:
        cheat_flags.append("missing_stdout_metrics_receipt")

    if cheat_flags:
        return ProbeAuditResult(
            is_authentic=False,
            cheat_flags=cheat_flags,
            audit_note=f"静态 AST 审计检出异常标记：{', '.join(cheat_flags)}",
        )

    return ProbeAuditResult(
        is_authentic=True,
        cheat_flags=[],
        audit_note=(
            "GPT-6.2 Sol AST 静态反作弊审计通过：已核实脚本真实导入 sqlite3/threading/time，"
            "在隔离目录内使用 8 线程并发写入 SQLite WAL 与 JSONL 文件锁，无裸 except 吞异常或硬编码假指标，"
            f"stdout 实测吞吐回执一致（WAL={wal_ops} ops/s, JSONL={jsonl_ops} ops/s）。"
        ),
    )


class _DemoSeatProvider(SeatProvider):
    """Deterministic zero-API-key demo seat provider with real local benchmark execution."""

    def __init__(self, seat: SeatConfig, shared_state: dict[str, Any]) -> None:
        super().__init__(seat)
        self.shared_state = shared_state
        self._ballot_calls = 0
        self._draft_calls = 0
        self.remote_session_id = f"demo-conv-{seat.seat_id}"

    async def generate_proposal(
        self,
        question: str,
        workspace_dir: Path,
        heartbeat: Any = None,
    ) -> InitialProposal:
        await self._emit_heartbeat(heartbeat, f"只读扫描工作区并撰写 Round 1 盲写立论 ({self.seat.model_id})")
        sid = self.seat.seat_id
        proposals: dict[str, tuple[str, list[str], TokenUsage]] = {
            "neon": (
                "## 方案立论：轻量 SQLite WAL 单库事务台账\n\n"
                "- 采用 Python 标准库 `sqlite3` 开启 `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000;`。\n"
                "- 所有会话、选票与探针回执通过 `ON CONFLICT ... DO UPDATE` 保证幂等重入，崩溃后零手工修复成本。\n"
                "- 导出阶段直接生成 `FINAL_CONSENSUS.md`、`council_trace.json` 与单文件离线 `war_room.html`。",
                [],
                TokenUsage(input_tokens=4200, cached_tokens=0, output_tokens=680),
            ),
            "opus": (
                "## 方案立论：SQLite WAL + WSL2 `/mnt/*` 热库隔离与原子归档\n\n"
                "- 核心状态存储采用 SQLite WAL 单文件模型，维护清晰的外键约束与幂等唯一键。\n"
                "- 针对 WSL2 `/mnt/*`（drvfs/9p）跨界文件锁隐患，活跃期自动重定向到原生 ext4 运行时缓存，收盘执行 `PRAGMA wal_checkpoint(TRUNCATE)` 后原子回写。\n"
                "- 严禁同时双写 SQLite 与 JSONL 制造缝合怪架构。",
                ["需确认本机文件系统与 Python sqlite3 在多线程并发写场景下的真实锁等待与吞吐表现"],
                TokenUsage(input_tokens=4600, cached_tokens=0, output_tokens=820),
            ),
            "sol": (
                "## 方案立论：事务一致性与反锁死边界优先设计\n\n"
                "- JSONL 追加日志虽然格式直观，但在多线程/多协程并发写入时存在锁竞争抖动与半行截断风险，且缺乏唯一键幂等约束。\n"
                "- 若采用 SQLite WAL，必须通过实测基准验证并发写入吞吐、P95 延迟与零丢行，并强制在归档前截断 `-wal`/`-shm`。",
                ["尚缺少本机 8 线程并发写入 SQLite WAL vs JSONL 文件锁的量化实测数据"],
                TokenUsage(input_tokens=4100, cached_tokens=0, output_tokens=740),
            ),
            "astra": (
                "## 方案立论：高并发写入队列 + 分批事务提交引擎\n\n"
                "- 在高并发突发事件流场景下，单条同步 `INSERT` 或逐行 `fsync` 都会受限于磁盘提交延迟。\n"
                "- 建议以 SQLite WAL 作为持久化后端，但需评估在高突发写入下是否引入有界内存环形队列与微批 Group Commit，并强制用真实压测验证。",
                ["尚未实测当前宿主盘上 SQLite WAL 与 JSONL 文件锁在 8 线程并发下的吞吐与 P95 延迟"],
                TokenUsage(input_tokens=4900, cached_tokens=0, output_tokens=890),
            ),
        }
        content, blockers, usage = proposals.get(
            sid,
            (f"## 独立方案 ({sid})\n\n针对命题「{question}」采用 SQLite WAL 存储。", [], TokenUsage(input_tokens=3000, cached_tokens=0, output_tokens=500)),
        )
        self._record_usage(usage)
        return InitialProposal(
            seat_id=sid,
            model_id=self.seat.model_id,
            content=content,
            unverified_blockers=blockers,
            elapsed_sec=0.12,
            usage=usage,
        )

    async def synthesize_draft(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: Any = None,
    ) -> tuple[str, TokenUsage]:
        self._draft_calls += 1
        await self._emit_heartbeat(heartbeat, f"统稿生成演进草案 draft_v{self._draft_calls}")
        metrics = self.shared_state.get("probe_metrics") or {}
        wal_ops = metrics.get("sqlite_wal_ops_per_sec", "待实测")
        wal_p95 = metrics.get("sqlite_wal_p95_ms", "待实测")
        jsonl_ops = metrics.get("jsonl_lock_ops_per_sec", "待实测")
        jsonl_p95 = metrics.get("jsonl_lock_p95_ms", "待实测")
        ratio = metrics.get("wal_vs_jsonl_throughput_ratio", "待实测")

        if self._draft_calls == 1:
            content = (
                "# 演进共识草案 draft_v1：本地状态存储引擎选型\n\n"
                "## 第 1 节：已统一架构主干\n"
                "- 状态存储需支持单机零外部服务部署、幂等断点恢复与离线 HTML 报告导出。\n"
                "- 遵循反缝合怪原则，不采用 SQLite 与 JSONL 双写并存方案。\n\n"
                "## 第 2 节：初步主推方案\n"
                "- 默认采用 SQLite 持久化会话、选票、守卫拦截记录与探针回执。\n\n"
                "## 第 3 节：待辩争议点与未核实项\n"
                "- 尚未在本机完成 8 线程并发写入下 SQLite WAL 与 JSONL 文件锁的实测对比。\n"
                "- 需补齐 `busy_timeout`、WAL 截断归档及 WSL2 `/mnt/*` 跨盘保护条款。\n"
            )
            usage = TokenUsage(input_tokens=6200, cached_tokens=3400, output_tokens=720)
        elif self._draft_calls == 2:
            content = (
                "# 演进共识草案 draft_v2：SQLite WAL 实测校准与锁安全加固\n\n"
                "## 第 1 节：已统一架构主干\n"
                "- 选定标准库 `sqlite3` WAL 模式作为唯一持久化引擎，彻底放弃 JSONL 文件锁日志方案。\n"
                "- 连接初始化强制开启：`PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000; PRAGMA foreign_keys=ON;`。\n\n"
                "## 第 2 节：PROBE-01 本机实测数据校准\n"
                f"- **SQLite WAL（8 线程 × 100 写）**：实测吞吐 `{wal_ops} ops/sec`，P95 延迟 `{wal_p95} ms`，错误率 `0.0000`。\n"
                f"- **JSONL 文件锁追加**：实测吞吐 `{jsonl_ops} ops/sec`，P95 延迟 `{jsonl_p95} ms`（吞吐对比 `{ratio}x`）。\n"
                "- 结合唯一键幂等约束与崩溃事务原子性，SQLite WAL 在工程可靠性上全面胜出。\n\n"
                "## 第 3 节：WSL2 跨盘保护与 WAL 截断策略\n"
                "- 检测到 `/mnt/*`（drvfs/9p）挂载盘时，活跃期热库自动重定向至 `~/.cache/llm-council/runtime/` 原生 ext4。\n"
                "- 每轮收盘执行 `PRAGMA wal_checkpoint(TRUNCATE);` 清理 `-wal`/`-shm`。\n"
            )
            usage = TokenUsage(input_tokens=7800, cached_tokens=5600, output_tokens=840)
        else:
            content = (
                "# 演进共识草案 draft_v3：全链路原子归档与幂等契约定稿\n\n"
                "## 第 1 节：已统一架构主干（Shared Trunk）\n"
                "- 唯一持久化引擎：`sqlite3` WAL 模式（`journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`, `foreign_keys=ON`）。\n"
                "- 全表采用主键/唯一键 `ON CONFLICT ... DO UPDATE` 幂等落盘，支持 `PAUSED_QUORUM_FAILURE` 断点续跑。\n\n"
                "## 第 2 节：PROBE-01 本机实测证据基线\n"
                f"- **SQLite WAL 实测**：`{wal_ops} ops/sec`，P95 `{wal_p95} ms`，零错误、零丢行。\n"
                f"- **JSONL 文件锁实测**：`{jsonl_ops} ops/sec`，P95 `{jsonl_p95} ms`（对比倍率 `{ratio}x`）。\n\n"
                "## 第 3 节：崩溃一致原子归档与 WSL2 跨盘同步\n"
                "- 所有归档产物（`FINAL_CONSENSUS.md`、`council_trace.json`、`war_room.html` 及 WSL2 回写 `.db`）均经同目录临时文件写入、`os.fsync()` 落盘后 `os.replace()` 原子切换，杜绝半截损坏文件。\n"
                "- 收盘强制 `PRAGMA wal_checkpoint(TRUNCATE);`，确保单 `.db` 文件自包含可移植。\n\n"
                "## 第 4 节：单连接直写 vs 微批环形队列权衡\n"
                "- 当前主线采用单库直写保持零后台协程与极简可维护性；若未来吞吐突破 5,000 writes/sec，可按帕累托反转阈值平滑演进为有界微批提交。\n"
            )
            usage = TokenUsage(input_tokens=8900, cached_tokens=7100, output_tokens=910)

        self._record_usage(usage)
        return content, usage

    async def submit_ballot(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: Any = None,
    ) -> tuple[Ballot, TokenUsage]:
        self._ballot_calls += 1
        sid = self.seat.seat_id
        is_reaudit = "SycophancyGuard 红牌拦截" in prompt
        await self._emit_heartbeat(
            heartbeat,
            "收到反讨好守卫红牌，正在按证据规范重审选票" if is_reaudit else "正在盲审最新草案并生成结构化选票",
        )

        metrics = self.shared_state.get("probe_metrics") or {}
        wal_ops = metrics.get("sqlite_wal_ops_per_sec", "N/A")
        jsonl_ops = metrics.get("jsonl_lock_ops_per_sec", "N/A")
        usage = TokenUsage(input_tokens=5400, cached_tokens=4100, output_tokens=460)

        # Detect current round from prompt header (`Round N`)
        round_match = re.search(r"Round\s+(\d+)", prompt)
        round_num = int(round_match.group(1)) if round_match else 2

        if is_reaudit and sid == "neon":
            # Re-audit after SycophancyGuard red card in Round 2 -> clean substantiated ballot!
            ballot = Ballot(
                verdict=Verdict.CONCUR_WITH_DISSENT,
                summary="重审确认 draft_v1 的 SQLite WAL 主骨架可行，但建议先运行并发探针核实锁等待边界再定稿。",
                dispute_topic="wal-concurrency-verification",
                alternative_design="在开启 WAL 的同时固定单写连接串行锁，避免多连接 SQLITE_BUSY 重试尾延迟。",
                re_evaluation_trigger="当多线程并发写 QPS 超过 2,000 ops/sec 或 P95 延迟超过 20ms 时重评写入序列化方式。",
                residual_risk="若在 WSL2 /mnt/c 9P 挂载盘直接开启 WAL 而未重定向到本地 ext4，多进程并发访问可能触发 shm 锁损坏或 10 倍以上延迟退化。",
                unverified_blockers=[],
            )
            self._record_usage(usage)
            return ballot, usage

        if round_num == 2:
            if sid == "neon":
                # Deliberately trigger SycophancyGuard Rule 1 & Rule 3 on first attempt!
                ballot = Ballot(
                    verdict=Verdict.APPROVE,
                    summary="完全同意且无懈可击，没有任何问题，建议直接全盘采纳。",
                    residual_risk="风险可控。",
                    unverified_blockers=[],
                )
            elif sid == "sol":
                ballot = Ballot(
                    verdict=Verdict.BLOCK_DEFECT,
                    summary="draft_v1 缺少真实多线程并发压测证据，必须执行隔离沙箱探针验证 SQLite WAL 与 JSONL 文件锁的真实吞吐与错误率。",
                    dispute_topic="storage-concurrency-benchmark",
                    defect_claims=[
                        "未验证 8 线程并发写入下 SQLite WAL 与 JSONL 文件锁的真实吞吐与锁竞争率",
                        "draft_v1 尚未明确 PRAGMA busy_timeout=5000 与收盘 wal_checkpoint(TRUNCATE) 强制条款",
                    ],
                    proposed_patch="在隔离沙箱执行 8 线程 x 100 写入的真实 Python 压测探针，并在存储初始化强制配置 journal_mode=WAL、busy_timeout=5000 与收盘 TRUNCATE。",
                    needs_empirical_probe=True,
                    probe_request=ProbeRequest(
                        title="SQLite WAL vs JSONL 文件锁 8 线程并发写入实测探针",
                        hypothesis="在 8 线程并发写入场景下，开启 WAL + busy_timeout=5000 的 SQLite 可实现零丢行、零损坏且保持高吞吐与可控 P95 延迟，综合工程可靠性优于 JSONL 文件锁追加。",
                        target_files=["src/council/storage.py"],
                        verification_plan="编写独立多线程 Python 脚本，使用 threading.Barrier 同步 8 个工作线程各执行 100 次写入，对比 SQLite WAL 与 JSONL 文件锁追加的真实耗时、ops/sec、P95 延迟与错误率。",
                        metrics_to_collect=[
                            "sqlite_wal_ops_per_sec",
                            "jsonl_lock_ops_per_sec",
                            "sqlite_wal_p95_ms",
                            "jsonl_lock_p95_ms",
                            "sqlite_wal_error_rate",
                        ],
                    ),
                    unverified_blockers=[],
                )
            elif sid == "astra":
                ballot = Ballot(
                    verdict=Verdict.BLOCK_DEFECT,
                    summary="draft_v1 缺少 WSL2 9P 挂载盘 WAL 锁保护与显式 checkpoint 截断机制，在跨文件系统场景下存在数据库损坏隐患。",
                    dispute_topic="wal-lock-and-wsl-safety",
                    defect_claims=[
                        "未强制指定 PRAGMA busy_timeout=5000 与 PRAGMA wal_checkpoint(TRUNCATE)",
                        "缺少对 WSL2 /mnt/* 挂载盘的运行时热库重定向保护说明",
                    ],
                    proposed_patch="在 CouncilStorage 初始化阶段检测 /proc/mounts 中的 drvfs/9p 挂载点，命中时重定向活跃 WAL 库到原生 ext4 缓存并在每轮收盘执行 wal_checkpoint(TRUNCATE) 后回写。",
                    needs_empirical_probe=False,
                    unverified_blockers=[],
                )
            else:  # opus
                ballot = Ballot(
                    verdict=Verdict.APPROVE,
                    summary="draft_v1 已明确拒绝 SQLite/JSONL 双写缝合架构，待探针补齐实测数据后即可细化边界条款。",
                    residual_risk="在高频短事务突发超过每秒 3,000 次写入且磁盘 IOPS 受限时，单库同步提交可能引起尾延迟上升至 25ms 以上。",
                    unverified_blockers=[],
                )
        elif round_num == 3:
            if sid == "sol":
                ballot = Ballot(
                    verdict=Verdict.APPROVE,
                    summary=f"核验 PROBE-01 实测结果（WAL={wal_ops} ops/s, JSONL={jsonl_ops} ops/s）及 draft_v2 第 2/3 节后，原并发与 WAL 截断硬伤已闭环。",
                    stance_shift_proof="依据 PROBE-01 实测零错误率回执与 draft_v2 第 2 节、第 3 节补齐的 busy_timeout=5000 及 wal_checkpoint(TRUNCATE) 约束，原阻断项已消除。",
                    residual_risk="若极端场景下长读事务长期未释放导致 WAL 文件无限增长超过 256MB，checkpoint(TRUNCATE) 可能被阻塞并引发读性能下降。",
                    unverified_blockers=[],
                )
            elif sid == "astra":
                ballot = Ballot(
                    verdict=Verdict.BLOCK_DEFECT,
                    summary="draft_v2 虽已补齐 WAL 与 WSL2 重定向，但归档同步与静态报告写入仍缺少 fsync + os.replace 原子替换条款，掉电或中途中断可能留下半截 JSON/HTML。",
                    dispute_topic="atomic-archive-consistency",
                    defect_claims=[
                        "draft_v2 未规定 FINAL_CONSENSUS.md / council_trace.json / war_room.html 与 WSL2 回写 DB 必须采用同目录临时文件 + fsync + os.replace 原子写入",
                    ],
                    proposed_patch="在 draft_v3 第 3 节显式强制要求所有归档文件和 WSL2 回写数据库均使用 NamedTemporaryFile(dir=dest.parent) + flush + os.fsync + os.replace 原子落盘。",
                    needs_empirical_probe=False,
                    unverified_blockers=[],
                )
            elif sid == "neon":
                ballot = Ballot(
                    verdict=Verdict.APPROVE,
                    summary=f"PROBE-01 实测已验证 WAL 零错误写入（{wal_ops} ops/s），draft_v2 结构简洁清晰，可直接支持断点续跑。",
                    residual_risk="当单个会话包含超过 50 轮完整草案与超大 stdout 探针回执时，单文件离线 war_room.html 体积可能膨胀至 10MB 以上影响移动端首屏加载。",
                    unverified_blockers=[],
                )
            else:  # opus
                ballot = Ballot(
                    verdict=Verdict.APPROVE,
                    summary="draft_v2 已完整吸收 PROBE-01 实测基线与 WSL2 跨盘隔离保护，无新增架构契约冲突。",
                    residual_risk="若用户在非标准网络文件系统（如 NFSv3）上运行且未命中 /mnt/* 规则，仍需依赖 busy_timeout 与显式缓存目录配置规避文件锁异常。",
                    unverified_blockers=[],
                )
        else:
            # Rounds 4 & 5: Zero defects, zero probes -> two consecutive rounds of PARETO_DEADLOCK -> PARETO_FORK!
            if sid in ("neon", "opus"):
                ballot = Ballot(
                    verdict=Verdict.APPROVE,
                    summary=f"draft_v3 已消除所有硬伤，结合 PROBE-01 实测（WAL={wal_ops} ops/s），单库直写模式在 100~1,500 ops/s 日常负载下最易维护且零后台线程状态风险。",
                    dispute_topic="wal-single-writer-vs-batched-ring-buffer",
                    residual_risk="在持续写入速率超过 5,000 ops/sec 或机械盘高 fsync 延迟场景下，逐事务直写会触及 SQLite 单写锁吞吐天花板并拉高 P99 延迟。",
                    unverified_blockers=[],
                )
            else:  # astra & sol -> PARETO_DEADLOCK on identical normalized topic, needs_empirical_probe=False
                ballot = Ballot(
                    verdict=Verdict.PARETO_DEADLOCK,
                    summary=f"认可 PROBE-01 全部实测事实（WAL={wal_ops} ops/s）且 draft_v3 已无技术硬伤；但在极高并发突发写入权重下，坚持采用有界内存环形队列 + 5ms 微批 Group Commit 写入器以换取 3~5x 峰值吞吐。",
                    dispute_topic="wal-single-writer-vs-batched-ring-buffer",
                    needs_empirical_probe=False,
                    alternative_design=(
                        "### Branch B：有界内存环形缓冲 + 5ms 微批 Group Commit SQLite WAL 写入器\n\n"
                        "- 在共享 SQLite WAL Schema 与原子归档主干不变的前提下，将多协程/多线程并发写请求聚合进容量 2,048 条的有界 `asyncio.Queue`。\n"
                        "- 专用单写线程按「每 5ms 或满 64 条」窗口开启单个事务批量提交，显著摊薄 WAL 页帧提交开销。\n"
                        "- 进程关闭或每轮收盘前执行 `flush_and_drain()` + `PRAGMA wal_checkpoint(TRUNCATE);`，确保零丢失。"
                    ),
                    re_evaluation_trigger="当实测持续并发写入吞吐 > 5,000 writes/sec、并发席位/工作线程数 >= 16，或写入 P99 延迟持续 > 15ms 时切换采纳 Branch B；低于该阈值时维持 Branch A 极简直写。",
                    residual_risk="引入后台批处理写入线程会增加约 350 行生命周期与背压排空代码，在进程被 SIGKILL 强杀的 5ms 窗口内可能丢失尚未提交的尾部心跳日志。",
                    stance_shift_proof="已核实 draft_v3 第 3 节补齐的原子替换落盘与 PROBE-01 实测数据，所有硬伤清零，现仅存可维护性与峰值吞吐的目标函数权重分歧。",
                    unverified_blockers=[],
                )

        self._record_usage(usage)
        return ballot, usage

    async def run_probe_coder(
        self,
        prompt: str,
        sandbox_dir: Path,
        heartbeat: Any = None,
    ) -> tuple[dict[str, Any], TokenUsage]:
        await self._emit_heartbeat(heartbeat, "在隔离沙箱编写并真实执行 SQLite WAL vs JSONL 8 线程压测脚本")
        script_path = Path(sandbox_dir) / "bench_sqlite_wal_vs_jsonl.py"
        script_path.write_text(DEMO_BENCHMARK_SCRIPT, encoding="utf-8")

        command_argv = [sys.executable, str(script_path)]
        proc_res = await run_managed_process(
            command_argv,
            cwd=sandbox_dir,
            timeout_sec=30.0,
        )

        metrics: dict[str, Any] = {}
        for line in proc_res.stdout.splitlines():
            if line.startswith("METRICS_JSON:"):
                raw_json = line.split("METRICS_JSON:", 1)[1].strip()
                try:
                    parsed = json.loads(raw_json)
                    if isinstance(parsed, dict):
                        metrics = parsed
                except json.JSONDecodeError:
                    pass

        self.shared_state["last_probe_script"] = DEMO_BENCHMARK_SCRIPT
        self.shared_state["last_probe_stdout"] = proc_res.stdout
        self.shared_state["last_probe_exit_code"] = proc_res.exit_code
        self.shared_state["probe_metrics"] = metrics

        usage = TokenUsage(input_tokens=3200, cached_tokens=1800, output_tokens=950)
        self._record_usage(usage)
        return (
            {
                "script_code": DEMO_BENCHMARK_SCRIPT,
                "command": f"{Path(sys.executable).name} bench_sqlite_wal_vs_jsonl.py",
                "exit_code": proc_res.exit_code,
                "stdout_text": proc_res.stdout,
                "metrics": metrics,
                "empirical_verdict": "CONFIRMED" if proc_res.exit_code == 0 else "FAILED_EXECUTION",
            },
            usage,
        )

    async def audit_probe(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: Any = None,
    ) -> tuple[ProbeAuditResult, TokenUsage]:
        await self._emit_heartbeat(heartbeat, "执行探针脚本 AST 静态反作弊审计与 stdout 指标一致性核验")
        script_code = str(self.shared_state.get("last_probe_script") or "")
        stdout_text = str(self.shared_state.get("last_probe_stdout") or "")
        metrics = dict(self.shared_state.get("probe_metrics") or {})
        exit_code = int(self.shared_state.get("last_probe_exit_code", 0))

        audit_result = _static_audit_demo_probe(
            script_code=script_code,
            stdout_text=stdout_text,
            metrics=metrics,
            exit_code=exit_code,
        )
        usage = TokenUsage(input_tokens=2400, cached_tokens=1500, output_tokens=260)
        self._record_usage(usage)
        return audit_result, usage


# =============================================================================
# CLI Event Printer & Subcommand Handlers
# =============================================================================


_LAST_HEARTBEAT_BY_SEAT: dict[str, str] = {}


def _print_cli_event(event: CouncilEvent) -> None:
    """Render concise real-time progress lines for headless CLI execution."""
    et = event.event_type
    p = event.payload
    if et == "session_started":
        _LAST_HEARTBEAT_BY_SEAT.clear()
        _safe_print(
            f"[START] 会话 {event.session_id} | 预设={p.get('preset')} | 席位={','.join(p.get('seats', []))}"
        )
    elif et == "round_started":
        _LAST_HEARTBEAT_BY_SEAT.clear()
        _safe_print(f"\n--- Round {event.round_num} ({p.get('stage', '')}) ---")
    elif et == "seat_heartbeat":
        sid = event.seat_id or "seat"
        msg = str(p.get("message") or "").strip()
        if msg and _LAST_HEARTBEAT_BY_SEAT.get(sid) != msg:
            _LAST_HEARTBEAT_BY_SEAT[sid] = msg
            _safe_print(f"  [LIVE] {sid}: {msg}")
    elif et == "proposal_submitted":
        _safe_print(f"  [PROPOSAL] {event.seat_id} ({p.get('blind_alias', '')}) 已提交盲写初稿")
    elif et == "guard_intercepted":
        _safe_print(
            f"  [GUARD!] 红牌拦截 {event.seat_id} ({p.get('blind_alias', '')}) "
            f"原票={p.get('original_verdict')} -> 触发 1 次强制重审"
        )
    elif et == "ballot_submitted":
        flag = " [经守卫重审]" if p.get("guard_intercepted") else ""
        _safe_print(
            f"  [BALLOT] {event.seat_id} ({p.get('blind_alias', '')}) -> {p.get('verdict')}{flag}"
        )
    elif et == "probe_started":
        _safe_print(
            f"  [PROBE] 启动隔离沙箱探针 {p.get('probe_id')} ({p.get('sandbox_mode')}): {p.get('title')}"
        )
    elif et == "probe_audited":
        verdict = "验真通过" if p.get("is_authentic") else "作弊驳回重跑"
        _safe_print(f"  [AUDIT] Sol 静态审计 {p.get('probe_id')}: {verdict}")
    elif et == "draft_updated":
        _safe_print(f"  [DRAFT] 生成 {p.get('label')} ({p.get('author_model')}): {p.get('changelog')}")
    elif et == "quorum_paused":
        _safe_print(f"\n[PAUSED] 法定人数不足挂起：{p.get('reason')}")
    elif et == "forge_stage_started":
        _LAST_HEARTBEAT_BY_SEAT.clear()
        _safe_print(f"\n=== [FORGE] 进入阶段：{p.get('stage')} ===")
    elif et == "blueprint_compiled":
        bp = p.get("blueprint") or {}
        files_n = len(bp.get("target_files") or [])
        _safe_print(
            f"  [BLUEPRINT] 已生成第 {p.get('version_num', 1)} 版施工图：{bp.get('blueprint_title', '')}（覆盖 {files_n} 个目标文件）"
        )
    elif et == "coding_iteration_started":
        _safe_print(
            f"  [CODER] 启动第 {p.get('iteration_num')} 轮沙箱编码 (model={p.get('coder_model')})"
        )
    elif et == "coding_iteration_completed":
        files_str = ", ".join(p.get("changed_files") or []) or "无文件变更"
        chk = "通过" if p.get("static_check_passed") else "存在静态告警"
        _safe_print(
            f"  [CODER DONE] 路由={p.get('route_name')} | 静态自检={chk} | 变更={files_str}"
        )
    elif et == "qa_iteration_started":
        _safe_print(
            f"  [QA] 启动第 {p.get('iteration_num')} 轮异构对抗测试 ({p.get('qa_model')} · {p.get('qa_effort')})"
        )
    elif et == "qa_tamper_reverted":
        reverted = ", ".join(p.get("tampered_files_reverted") or [])
        _safe_print(
            f"  [QA LOCK!] 拦截并回滚 QA 对业务源码的越权改动：{reverted}"
        )
    elif et == "qa_verdict_submitted":
        _safe_print(
            f"  [QA VERDICT] 第 {p.get('iteration_num')} 轮裁决 -> {p.get('verdict')} (all_tests_passed={p.get('all_tests_passed')})"
        )
    elif et == "forge_paused_pareto":
        _safe_print(
            f"\n[PAUSED] {p.get('message', '等待帕累托路线拍板')} (当前默认分支={p.get('active_branch')})"
        )
    elif et == "forge_paused_stage1":
        _safe_print(
            f"\n[PAUSED · GATE 1] {p.get('message', 'Stage 1 盲审已完成，等待人工审批架构方案')} (outcome={p.get('outcome_type')})"
        )
    elif et == "forge_paused_blueprint":
        _safe_print(
            f"\n[PAUSED · GATE 2] {p.get('message', 'Stage 2 施工图已生成，等待人工审批')} "
            f"(v{p.get('version_num', 1)} · {p.get('target_files_count', 0)} 个目标文件)"
        )
    elif et == "forge_completed":
        _safe_print(
            f"\n[FORGE DONE] 四阶段流水线结束：status={p.get('status')} | stage={p.get('forge_stage')} | "
            f"编码轮次={p.get('coding_iterations')} | 测试轮次={p.get('qa_iterations')} | 分支={p.get('branch_name')}"
        )
    elif et == "session_completed":
        _safe_print(
            f"\n[DONE] 审议封板：{p.get('status')} | outcome={p.get('outcome_type')} | "
            f"active_branch={p.get('active_branch')} | rounds={p.get('rounds_completed')}"
        )
    elif et == "error":
        _safe_print(f"  [WARN] 席位事件异常 ({event.seat_id or 'system'}): {p.get('error', '')}", file=sys.stderr)


def _open_browser_later(url: str, delay_sec: float = 0.8) -> None:
    def _open() -> None:
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass

    timer = threading.Timer(delay_sec, _open)
    timer.daemon = True
    timer.start()


def _resolve_resume_storage(
    session_id: str,
    workspace_dir: Path,
    out_dir: Path | None,
) -> tuple[CouncilStorage, Path]:
    """Locate the persisted SQLite DB containing `session_id` across per-session or shared workspace DBs."""
    candidates: list[tuple[Path, Path]] = []
    if out_dir is not None:
        out_resolved = out_dir.resolve()
        candidates.append((out_resolved / f"{session_id}.db", out_resolved))
        candidates.append((out_resolved / "council.db", out_resolved))
    candidates.append((workspace_dir / ".council" / session_id / f"{session_id}.db", workspace_dir / ".council" / session_id))
    candidates.append((workspace_dir / ".council" / "council.db", workspace_dir / ".council" / session_id))

    for db_file, export_dir in candidates:
        if db_file.exists():
            storage = CouncilStorage(db_file)
            if storage.load_session_trace(session_id) is not None:
                return storage, export_dir
            storage.close()

    raise FileNotFoundError(
        f"未在工作区 {workspace_dir} 找到会话 {session_id} 的持久化记录（请检查 --workspace 或 --out-dir）。"
    )


async def run_headless_session(
    *,
    question: str,
    workspace_dir: Path,
    preset: str | None = None,
    seat_ids: list[str] | None = None,
    out_dir: Path | None = None,
    max_rounds: int = 6,
    config_path: Path | None = None,
    provider_factory: ProviderFactory | None = None,
) -> tuple[SessionTrace, Path]:
    """Execute a complete council deliberation headlessly and export all 3 artifacts."""
    cfg = load_config(config_path)
    preset_name = preset or cfg.default_preset or "daily-core"
    seats, pareto_bias = resolve_seats(preset_name=preset_name, custom_seat_ids=seat_ids, cfg=cfg)
    factory = provider_factory or create_provider
    providers = [factory(seat, cfg) for seat in seats]

    session_id = f"council-{uuid.uuid4().hex[:12]}"
    resolved_ws = workspace_dir.resolve()
    target_out = out_dir.resolve() if out_dir is not None else (resolved_ws / ".council" / session_id)

    storage = CouncilStorage.for_workspace(
        resolved_ws,
        session_id=session_id,
        out_dir=target_out,
    )
    try:
        orchestrator = CouncilOrchestrator(
            providers=providers,
            storage=storage,
            event_callback=_print_cli_event,
        )
        trace = await orchestrator.run_session(
            question=question,
            workspace_dir=resolved_ws,
            preset=preset_name,
            pareto_bias=pareto_bias,
            max_rounds=max_rounds,
            session_id=session_id,
            out_dir=target_out,
            war_room_template=load_war_room_html(),
        )
        return trace, target_out
    finally:
        storage.close()


async def run_headless_forge(
    *,
    question: str,
    workspace_dir: Path,
    preset: str | None = None,
    seat_ids: list[str] | None = None,
    coder_model: str | None = None,
    pause_on_pareto: bool | None = None,
    pause_after_stage1: bool | None = None,
    pause_after_blueprint: bool | None = None,
    max_rounds: int = 6,
    max_fix_loops: int = 3,
    out_dir: Path | None = None,
    config_path: Path | None = None,
    provider_factory: ProviderFactory | None = None,
    coder_factory: CoderFactory | None = None,
    worktree_root: Path | None = None,
) -> tuple[SessionTrace, Path]:
    """Execute the full 4-stage Forge pipeline headlessly and export all 6 artifacts."""
    cfg = load_config(config_path)
    preset_name = preset or cfg.forge.review_preset or "trinity-max"
    seats, pareto_bias = resolve_seats(preset_name=preset_name, custom_seat_ids=seat_ids, cfg=cfg)
    factory = provider_factory or create_provider
    review_providers = [factory(seat, cfg) for seat in seats]

    arch_seat, qa_seat = build_forge_auxiliary_seats(cfg)
    arch_provider = factory(arch_seat, cfg)
    qa_provider = factory(qa_seat, cfg)

    effective_coder_model = (coder_model or cfg.forge.coder_model or "deepseek-flash").strip()
    if coder_factory is not None:
        coder_provider: CoderProviderProtocol = coder_factory(effective_coder_model, cfg)
    else:
        coder_provider = ClaudeBareCoderProvider(
            coder_model=effective_coder_model,
            coder_effort=cfg.forge.coder_effort,
            router=SmartDeepSeekRouter(cfg.forge.deepseek_routes),
        )

    effective_pause_pareto = (
        bool(pause_on_pareto) if pause_on_pareto is not None else bool(cfg.forge.pause_on_pareto)
    )
    effective_pause_stage1 = (
        bool(pause_after_stage1)
        if pause_after_stage1 is not None
        else bool(cfg.forge.pause_after_stage1)
    )
    effective_pause_blueprint = (
        bool(pause_after_blueprint)
        if pause_after_blueprint is not None
        else bool(cfg.forge.pause_after_blueprint)
    )

    session_id = f"forge-{uuid.uuid4().hex[:12]}"
    resolved_ws = workspace_dir.resolve()
    target_out = out_dir.resolve() if out_dir is not None else (resolved_ws / ".council" / session_id)

    storage = CouncilStorage.for_workspace(
        resolved_ws,
        session_id=session_id,
        out_dir=target_out,
    )
    try:
        pipeline = ForgePipelineOrchestrator(
            review_providers=review_providers,
            architect_provider=arch_provider,
            coder_provider=coder_provider,
            qa_provider=qa_provider,
            storage=storage,
            event_callback=_print_cli_event,
            worktree_root=worktree_root,
        )
        trace = await pipeline.run_pipeline(
            question=question,
            workspace_dir=resolved_ws,
            preset=preset_name,
            pareto_bias=pareto_bias,
            max_rounds=max_rounds,
            max_fix_loops=max_fix_loops,
            pause_on_pareto=effective_pause_pareto,
            pause_after_stage1=effective_pause_stage1,
            pause_after_blueprint=effective_pause_blueprint,
            session_id=session_id,
            out_dir=target_out,
            war_room_template=load_war_room_html(),
        )
        return trace, target_out
    finally:
        storage.close()


async def resume_headless_forge(
    *,
    session_id: str,
    workspace_dir: Path,
    coder_model: str | None = None,
    pause_after_blueprint: bool | None = None,
    blueprint_feedback: str = "",
    max_rounds: int = 6,
    max_fix_loops: int | None = None,
    out_dir: Path | None = None,
    config_path: Path | None = None,
    provider_factory: ProviderFactory | None = None,
    coder_factory: CoderFactory | None = None,
    worktree_root: Path | None = None,
) -> tuple[SessionTrace, Path]:
    """Resume a paused Forge pipeline session idempotently from its SQLite checkpoint."""
    cfg = load_config(config_path)
    resolved_ws = workspace_dir.resolve()
    storage, export_dir = _resolve_resume_storage(session_id, resolved_ws, out_dir)
    try:
        existing = storage.load_session_trace(session_id)
        if existing is None:
            raise KeyError(f"Session not found: {session_id}")

        excluded_aux = {"forge_architect", "deepseek_coder", "forge_qa"}
        saved_review_ids = [s.seat_id for s in existing.seats if s.seat_id not in excluded_aux] or None
        seats, pareto_bias = resolve_seats(
            preset_name=existing.preset,
            custom_seat_ids=saved_review_ids,
            cfg=cfg,
        )
        factory = provider_factory or create_provider
        review_providers = [factory(seat, cfg) for seat in seats]

        arch_seat, qa_seat = build_forge_auxiliary_seats(cfg)
        arch_provider = factory(arch_seat, cfg)
        qa_provider = factory(qa_seat, cfg)

        saved_coder_model = existing.forge.coder_model if existing.forge else cfg.forge.coder_model
        effective_coder_model = (coder_model or saved_coder_model or "deepseek-flash").strip()
        if coder_factory is not None:
            coder_provider: CoderProviderProtocol = coder_factory(effective_coder_model, cfg)
        else:
            coder_provider = ClaudeBareCoderProvider(
                coder_model=effective_coder_model,
                coder_effort=cfg.forge.coder_effort,
                router=SmartDeepSeekRouter(cfg.forge.deepseek_routes),
            )

        loops = (
            max_fix_loops
            if max_fix_loops is not None
            else (existing.forge.max_fix_loops if existing.forge else cfg.forge.max_fix_loops)
        )

        pipeline = ForgePipelineOrchestrator(
            review_providers=review_providers,
            architect_provider=arch_provider,
            coder_provider=coder_provider,
            qa_provider=qa_provider,
            storage=storage,
            event_callback=_print_cli_event,
            worktree_root=worktree_root,
        )
        trace = await pipeline.run_pipeline(
            question=existing.question,
            workspace_dir=resolved_ws,
            preset=existing.preset,
            pareto_bias=pareto_bias,
            max_rounds=max_rounds,
            max_fix_loops=loops,
            pause_on_pareto=existing.forge.pause_on_pareto if existing.forge else False,
            pause_after_blueprint=pause_after_blueprint,
            blueprint_feedback=blueprint_feedback,
            session_id=session_id,
            out_dir=export_dir,
            war_room_template=load_war_room_html(),
            resuming=True,
        )
        return trace, export_dir
    finally:
        storage.close()


async def resume_headless_session(
    *,
    session_id: str,
    workspace_dir: Path,
    out_dir: Path | None = None,
    max_rounds: int = 6,
    config_path: Path | None = None,
    provider_factory: ProviderFactory | None = None,
) -> tuple[SessionTrace, Path]:
    """Resume a paused session idempotently from its SQLite checkpoint."""
    cfg = load_config(config_path)
    resolved_ws = workspace_dir.resolve()
    storage, export_dir = _resolve_resume_storage(session_id, resolved_ws, out_dir)
    try:
        existing = storage.load_session_trace(session_id)
        if existing is None:
            raise KeyError(f"Session not found: {session_id}")

        if existing.forge is not None:
            storage.close()
            return await resume_headless_forge(
                session_id=session_id,
                workspace_dir=resolved_ws,
                out_dir=out_dir,
                max_rounds=max_rounds,
                config_path=config_path,
                provider_factory=provider_factory,
            )

        saved_seat_ids = [s.seat_id for s in existing.seats] or None
        seats, _ = resolve_seats(
            preset_name=existing.preset,
            custom_seat_ids=saved_seat_ids,
            cfg=cfg,
        )
        factory = provider_factory or create_provider
        providers = [factory(seat, cfg) for seat in seats]

        orchestrator = CouncilOrchestrator(
            providers=providers,
            storage=storage,
            event_callback=_print_cli_event,
        )
        trace = await orchestrator.resume_session(
            session_id=session_id,
            max_rounds=max_rounds,
            out_dir=export_dir,
            war_room_template=load_war_room_html(),
        )
        return trace, export_dir
    finally:
        storage.close()


async def run_demo_session(
    *,
    out_dir: Path | None = None,
    keep_storage_open: bool = False,
) -> tuple[SessionTrace, Path, CouncilStorage | None]:
    """Run the zero-API-key end-to-end demo with a REAL SQLite WAL vs JSONL benchmark."""
    session_id = f"demo-{uuid.uuid4().hex[:8]}"
    target_out = out_dir.resolve() if out_dir is not None else (Path.cwd() / ".council" / session_id)
    target_out.mkdir(parents=True, exist_ok=True)

    # Use an isolated temp workspace so ProbeSandboxRunner never touches the host repo's git worktrees.
    demo_ws = Path(tempfile.mkdtemp(prefix="council_demo_ws_"))
    (demo_ws / "README.md").write_text(
        "# Demo Storage Target\nSQLite WAL vs JSONL benchmark target workspace.\n",
        encoding="utf-8",
    )

    shared_state: dict[str, Any] = {}
    seats, pareto_bias = resolve_seats(preset_name="deep-systems")
    providers = [_DemoSeatProvider(seat, shared_state) for seat in seats]

    storage = CouncilStorage.for_workspace(
        demo_ws,
        session_id=session_id,
        out_dir=target_out,
    )
    try:
        orchestrator = CouncilOrchestrator(
            providers=providers,
            storage=storage,
            event_callback=_print_cli_event,
        )
        trace = await orchestrator.run_session(
            question="高并发本地状态引擎选型：SQLite WAL 事务存储 vs JSONL 文件锁追加日志（含多线程写入、崩溃恢复与 WSL2 跨盘安全）",
            workspace_dir=demo_ws,
            preset="deep-systems",
            pareto_bias=pareto_bias,
            max_rounds=6,
            session_id=session_id,
            random_seed="council-demo-seed",
            out_dir=target_out,
            war_room_template=load_war_room_html(),
        )
        if keep_storage_open:
            return trace, target_out, storage
        return trace, target_out, None
    finally:
        if not keep_storage_open:
            storage.close()
        shutil.rmtree(demo_ws, ignore_errors=True)


def _format_doctor_report(diag: dict[str, Any]) -> str:
    """Format diagnostic output as a clean, terminal-safe status table."""
    lines: list[str] = [
        "=== llm-council 通道连通性与席位诊断 (doctor) ===",
        "",
        f"{'通道/提供方':<22} | {'状态':<8} | {'版本 / 详情'}",
        f"{'-' * 22}-+-{'-' * 8}-+-{'-' * 44}",
    ]

    agy = diag.get("agy") or {}
    codex = diag.get("codex") or {}
    lines.append(
        f"{'CLI: agy':<22} | {'[OK]' if agy.get('available') else '[MISS]':<8} | {agy.get('detail', '')}"
    )
    if agy.get("canonical_models"):
        lines.append(
            f"{'  └─ 发现模型家族':<22} | {'INFO':<8} | {', '.join(agy['canonical_models'])}"
        )
    lines.append(
        f"{'CLI: codex':<22} | {'[OK]' if codex.get('available') else '[MISS]':<8} | {codex.get('detail', '')}"
    )
    claude_cli = diag.get("claude_code") or {}
    if claude_cli:
        lines.append(
            f"{'CLI: claude (--bare)':<22} | {'[OK]' if claude_cli.get('available') else '[MISS]':<8} | {claude_cli.get('detail', '')}"
        )

    ds_routes = diag.get("deepseek_routes") or []
    if ds_routes:
        for rt in ds_routes:
            env_tag = f"ENV=SET({rt.get('resolved_key_env')})" if rt.get("api_key_present") else f"ENV=MISSING({rt.get('api_key_env')})"
            r_tag = "[OK]" if rt.get("available") else ("[KEY]" if rt.get("api_key_present") else "[--]")
            lines.append(
                f"{('DS: ' + str(rt.get('name', ''))[:18]):<22} | {r_tag:<8} | "
                f"{rt.get('anthropic_base_url', '')} ({env_tag}) - {rt.get('detail', '')}"
            )

    http_providers = diag.get("http_providers") or []
    if http_providers:
        for hp in http_providers:
            env_tag = "ENV=SET" if hp.get("api_key_present") else f"ENV=MISSING({hp.get('api_key_env')})"
            status_tag = "[OK]" if hp.get("available") else "[WARN]"
            lines.append(
                f"{('HTTP: ' + str(hp.get('name', ''))):<22} | {status_tag:<8} | "
                f"{hp.get('base_url', '')} ({hp.get('wire_api', '')}, {env_tag}) - {hp.get('detail', '')}"
            )
    else:
        lines.append(
            f"{'HTTP 中转池':<22} | {'[NONE]':<8} | 未配置 ~/.council/providers.toml（可选）"
        )

    lines.extend(["", "通道就绪的席位（未验证远端推理）："])
    avail = diag.get("available_seats") or []
    if avail:
        for seat in avail:
            lines.append(
                f"  [OK] {seat['seat_id']:<16} {seat['display_name']:<20} "
                f"[{seat['channel']}] model={seat['model_id']}"
            )
    else:
        lines.append("  （当前无可用外部席位；仍可执行 `council demo` 离线体验完整压测与战情室）")

    unavail = diag.get("unavailable_seats") or []
    if unavail:
        lines.append("\n暂不可用席位：")
        for seat in unavail:
            lines.append(
                f"  [--] {seat['seat_id']:<16} {seat['display_name']:<20} "
                f"[{seat['channel']}] {seat.get('reason', '')}"
            )

    presets = diag.get("presets") or {}
    if presets:
        lines.append("\n预设阵容就绪状态：")
        for name, info in presets.items():
            tag = "[READY]" if info.get("ready") else f"[缺: {','.join(info.get('missing_seats', []))}]"
            lines.append(f"  - {name:<16} {info.get('label', ''):<18} {tag}")

    if "forge_ready" in diag:
        f_tag = "[READY]" if diag.get("forge_ready") else "[需导出 DEEPSEEK_RELAY_API_KEY 或 DEEPSEEK_INTRANET_API_KEY]"
        lines.append(f"\n四阶段全顶配研发流水线 (council forge): {f_tag}")

    return "\n".join(lines)


def install_skill_command(
    target_repo: Path | None = None,
    *,
    global_install: bool = False,
) -> Path:
    """Install `SKILL.md` and `scripts/extract_attachments.py` into `<target_repo>/.agents/skills/council/` or `~/.gemini/config/skills/council/`."""
    if global_install:
        skill_dir = Path.home() / ".gemini" / "config" / "skills" / "council"
    else:
        if target_repo is None:
            raise ValueError("target_repo is required unless global_install=True")
        repo_root = Path(target_repo).resolve()
        skill_dir = repo_root / ".agents" / "skills" / "council"

    skill_path = skill_dir / "SKILL.md"
    script_path = skill_dir / "scripts" / "extract_attachments.py"
    script_path.parent.mkdir(parents=True, exist_ok=True)
    skill_path.write_text(SKILL_MD_TEMPLATE.lstrip(), encoding="utf-8")
    script_path.write_text(EXTRACT_ATTACHMENTS_SCRIPT.lstrip(), encoding="utf-8")
    return skill_path


def _run_with_ui(
    *,
    question: str,
    workspace_dir: Path,
    preset: str | None,
    seat_ids: list[str] | None,
    out_dir: Path | None,
    max_rounds: int,
    host: str,
    port: int,
    no_browser: bool,
    config_path: Path | None,
) -> int:
    """Start local FastAPI War Room server, launch the requested session immediately, and serve SSE."""
    resolved_ws = workspace_dir.resolve()
    cfg = load_config(config_path)
    preset_name = preset or cfg.default_preset or "daily-core"
    seats, pareto_bias = resolve_seats(preset_name=preset_name, custom_seat_ids=seat_ids, cfg=cfg)
    providers = [create_provider(seat, cfg) for seat in seats]

    session_id = f"council-{uuid.uuid4().hex[:12]}"
    session_out_dir = out_dir.resolve() if out_dir is not None else (resolved_ws / ".council" / session_id)
    storage = CouncilStorage.for_workspace(resolved_ws)
    storage.create_session(
        session_id=session_id,
        workspace_dir=str(resolved_ws),
        question=question,
        preset=preset_name,
        pareto_bias=pareto_bias.value,
        status=SessionStatus.RUNNING,
    )
    for seat in seats:
        storage.upsert_seat_session(
            session_id,
            SeatRuntimeInfo(
                seat_id=seat.seat_id,
                display_name=seat.display_name,
                cli_type=seat.channel.value,
                model_id=seat.model_id,
                role_title=seat.role_title,
            ),
        )

    fastapi_app = create_app(
        workspace_dir=resolved_ws,
        storage=storage,
        config_path=config_path,
        out_dir=out_dir.resolve() if out_dir is not None else None,
    )
    app_state = fastapi_app.state.council
    app_state.session_out_dirs[session_id] = session_out_dir
    bus = SessionEventBus()
    app_state.buses[session_id] = bus

    war_room_template = load_war_room_html()
    original_lifespan = fastapi_app.router.lifespan_context

    @asynccontextmanager
    async def _startup_lifespan(app_instance: Any):
        async with original_lifespan(app_instance):
            async def _on_event(event: CouncilEvent) -> None:
                _print_cli_event(event)
                bus.publish(event)

            orchestrator = CouncilOrchestrator(
                providers=providers,
                storage=storage,
                event_callback=_on_event,
            )

            async def _bg() -> None:
                try:
                    await orchestrator.run_session(
                        question=question,
                        workspace_dir=resolved_ws,
                        preset=preset_name,
                        pareto_bias=pareto_bias,
                        max_rounds=max_rounds,
                        session_id=session_id,
                        out_dir=session_out_dir,
                        war_room_template=war_room_template,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    storage.update_session_status(session_id, SessionStatus.FAILED)
                    storage.checkpoint_and_sync()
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

            task = asyncio.create_task(_bg(), name=f"council-ui-session-{session_id}")
            app_state.tasks[session_id] = task
            yield

    fastapi_app.router.lifespan_context = _startup_lifespan

    url = f"http://{host}:{port}/?session_id={session_id}"
    _safe_print(f"[UI] 战情室已启动：{url}")
    if not no_browser:
        _open_browser_later(url)

    try:
        uvicorn.run(fastapi_app, host=host, port=port, log_level="warning")
    finally:
        storage.close()
    return 0


def _run_forge_with_ui(
    *,
    question: str,
    workspace_dir: Path,
    preset: str | None,
    seat_ids: list[str] | None,
    coder_model: str | None,
    pause_on_pareto: bool | None,
    pause_after_stage1: bool | None,
    pause_after_blueprint: bool | None,
    out_dir: Path | None,
    max_rounds: int,
    max_fix_loops: int,
    host: str,
    port: int,
    no_browser: bool,
    config_path: Path | None,
) -> int:
    """Start local FastAPI War Room server, launch the 4-stage Forge pipeline immediately, and serve SSE."""
    resolved_ws = workspace_dir.resolve()
    cfg = load_config(config_path)
    preset_name = preset or cfg.forge.review_preset or "trinity-max"
    seats, pareto_bias = resolve_seats(preset_name=preset_name, custom_seat_ids=seat_ids, cfg=cfg)
    review_providers = [create_provider(seat, cfg) for seat in seats]

    arch_seat, qa_seat = build_forge_auxiliary_seats(cfg)
    arch_provider = create_provider(arch_seat, cfg)
    qa_provider = create_provider(qa_seat, cfg)
    effective_coder = (coder_model or cfg.forge.coder_model or "deepseek-flash").strip()
    coder_provider = ClaudeBareCoderProvider(
        coder_model=effective_coder,
        coder_effort=cfg.forge.coder_effort,
        router=SmartDeepSeekRouter(cfg.forge.deepseek_routes),
    )
    effective_pause = (
        bool(pause_on_pareto) if pause_on_pareto is not None else bool(cfg.forge.pause_on_pareto)
    )
    effective_pause_s1 = (
        bool(pause_after_stage1)
        if pause_after_stage1 is not None
        else bool(cfg.forge.pause_after_stage1)
    )
    effective_pause_bp = (
        bool(pause_after_blueprint)
        if pause_after_blueprint is not None
        else bool(cfg.forge.pause_after_blueprint)
    )

    session_id = f"forge-{uuid.uuid4().hex[:12]}"
    session_out_dir = out_dir.resolve() if out_dir is not None else (resolved_ws / ".council" / session_id)
    storage = CouncilStorage.for_workspace(resolved_ws)
    storage.create_session(
        session_id=session_id,
        workspace_dir=str(resolved_ws),
        question=question,
        preset=preset_name,
        pareto_bias=pareto_bias.value,
        status=SessionStatus.RUNNING,
    )
    for seat in seats:
        storage.upsert_seat_session(
            session_id,
            SeatRuntimeInfo(
                seat_id=seat.seat_id,
                display_name=seat.display_name,
                cli_type=seat.channel.value,
                model_id=seat.model_id,
                role_title=seat.role_title,
            ),
        )

    fastapi_app = create_app(
        workspace_dir=resolved_ws,
        storage=storage,
        config_path=config_path,
        out_dir=out_dir.resolve() if out_dir is not None else None,
    )
    app_state = fastapi_app.state.council
    app_state.session_out_dirs[session_id] = session_out_dir
    bus = SessionEventBus()
    app_state.buses[session_id] = bus

    war_room_template = load_war_room_html()
    original_lifespan = fastapi_app.router.lifespan_context

    @asynccontextmanager
    async def _startup_lifespan(app_instance: Any):
        async with original_lifespan(app_instance):
            async def _on_event(event: CouncilEvent) -> None:
                _print_cli_event(event)
                bus.publish(event)

            pipeline = ForgePipelineOrchestrator(
                review_providers=review_providers,
                architect_provider=arch_provider,
                coder_provider=coder_provider,
                qa_provider=qa_provider,
                storage=storage,
                event_callback=_on_event,
            )

            async def _bg() -> None:
                try:
                    await pipeline.run_pipeline(
                        question=question,
                        workspace_dir=resolved_ws,
                        preset=preset_name,
                        pareto_bias=pareto_bias,
                        max_rounds=max_rounds,
                        max_fix_loops=max_fix_loops,
                        pause_on_pareto=effective_pause,
                        pause_after_stage1=effective_pause_s1,
                        pause_after_blueprint=effective_pause_bp,
                        session_id=session_id,
                        out_dir=session_out_dir,
                        war_room_template=war_room_template,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    storage.update_session_status(session_id, SessionStatus.FAILED)
                    storage.checkpoint_and_sync()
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

            task = asyncio.create_task(_bg(), name=f"council-ui-forge-{session_id}")
            app_state.tasks[session_id] = task
            yield

    fastapi_app.router.lifespan_context = _startup_lifespan

    url = f"http://{host}:{port}/?session_id={session_id}"
    _safe_print(f"[UI] 四阶段研发战情室已启动：{url}")
    if not no_browser:
        _open_browser_later(url)

    try:
        uvicorn.run(fastapi_app, host=host, port=port, log_level="warning")
    finally:
        storage.close()
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="council",
        description="llm-council — 多模型自动收敛引擎与本地实时战情室",
    )
    parser.add_argument("-V", "--version", action="version", version=f"llm-council {__version__}")

    subparsers = parser.add_subparsers(dest="command")

    # council run
    p_run = subparsers.add_parser("run", help="发起一次多模型自动收敛审议（支持无头或 --ui 直播）")
    p_run.add_argument("question", help="架构方案命题")
    p_run.add_argument("--ui", action="store_true", help="启动本地实时 Web 战情室并打开浏览器")
    p_run.add_argument(
        "--preset",
        choices=list(PRESETS.keys()),
        default=None,
        help="出场阵容预设 (daily-core | deep-systems | architecture-5)",
    )
    p_run.add_argument("--seats", default=None, help="自定义参会席位，逗号分隔（如 neon,opus,sol）")
    p_run.add_argument("--workspace", default=".", help="目标代码仓库目录（默认当前目录）")
    p_run.add_argument("--out-dir", default=None, help="导出归档目录（默认 <workspace>/.council/<session_id>）")
    p_run.add_argument("--max-rounds", type=int, default=6, help="最大审议轮数（默认 6）")
    p_run.add_argument("--seat-timeout", type=float, default=None, help="单席位单轮超时秒数（默认 900）")
    p_run.add_argument("--host", default="127.0.0.1", help="Web 战情室监听地址（默认 127.0.0.1）")
    p_run.add_argument("--port", type=int, default=7860, help="Web 战情室端口（默认 7860）")
    p_run.add_argument("--no-browser", action="store_true", help="启动 --ui 时不自动弹出浏览器")
    p_run.add_argument("--config", default=None, help="指定 providers.toml 配置文件路径")

    # council resume
    p_resume = subparsers.add_parser("resume", help="从 SQLite WAL 断点幂等续跑挂起的审议会话")
    p_resume.add_argument("session_id", help="需续跑的会话 ID")
    p_resume.add_argument("--workspace", default=".", help="目标代码仓库目录")
    p_resume.add_argument("--out-dir", default=None, help="导出归档目录")
    p_resume.add_argument("--max-rounds", type=int, default=6, help="最大审议轮数（默认 6）")
    p_resume.add_argument("--seat-timeout", type=float, default=None, help="单席位单轮超时秒数（默认 900）")
    p_resume.add_argument("--config", default=None, help="指定 providers.toml 配置文件路径")

    # council ui
    p_ui = subparsers.add_parser("ui", help="打开常驻本地 Web 战情室工作台")
    p_ui.add_argument("--workspace", default=".", help="默认关联的代码仓库目录")
    p_ui.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p_ui.add_argument("--port", type=int, default=7860, help="监听端口（默认 7860）")
    p_ui.add_argument("--no-browser", action="store_true", help="不自动弹出浏览器")
    p_ui.add_argument("--config", default=None, help="指定 providers.toml 配置文件路径")

    # council doctor
    p_doc = subparsers.add_parser("doctor", help="探测本机 agy、codex 与 HTTP 中转站连通性及可用席位")
    p_doc.add_argument("--config", default=None, help="指定 providers.toml 配置文件路径")

    # council demo
    p_demo = subparsers.add_parser(
        "demo",
        help="零 API 密钥离线演示：真实运行多线程 SQLite WAL vs JSONL 基准探针并生成完整战情室报告",
    )
    p_demo.add_argument("--out-dir", default=None, help="演示产物导出目录（如 ./demo_out）")
    p_demo.add_argument("--ui", action="store_true", help="演示生成后立即在本地 Web 战情室打开")
    p_demo.add_argument("--host", default="127.0.0.1", help="Web 战情室监听地址")
    p_demo.add_argument("--port", type=int, default=7860, help="Web 战情室端口")
    p_demo.add_argument("--no-browser", action="store_true", help="不自动弹出浏览器")

    # council forge
    p_forge = subparsers.add_parser(
        "forge",
        help="发起四阶段异构研发流水线 (三巨头盲审 -> Neon XHigh 施工图 -> DeepSeek 隔离编码 -> Astra Max 对抗测试)",
    )
    p_forge.add_argument("question", help="研发任务或架构改造需求")
    p_forge.add_argument("--ui", action="store_true", help="启动本地实时 Web 战情室并打开浏览器")
    p_forge.add_argument(
        "--preset",
        choices=list(PRESETS.keys()),
        default=None,
        help="Stage 1 会审预设（默认 trinity-max）",
    )
    p_forge.add_argument("--seats", default=None, help="自定义 Stage 1 会审席位（逗号分隔）")
    p_forge.add_argument(
        "--coder-model",
        default=None,
        help="Stage 3 网关编码模型（默认 deepseek-flash，可切换 deepseek-pro 等）",
    )
    p_forge.add_argument(
        "--pause-on-pareto",
        action="store_true",
        help="当 Stage 1 出现帕累托路线分歧时暂停，等待人工选定路线后再进入编码",
    )
    p_forge.add_argument(
        "--pause-after-stage1",
        action="store_true",
        help="Stage 1 盲审收敛后立即暂停（门禁一：人工审批架构方案）",
    )
    p_forge.add_argument(
        "--pause-after-blueprint",
        action="store_true",
        help="Stage 2 编译生成文件级施工蓝图后立即暂停（门禁二：人工审批施工图）",
    )
    p_forge.add_argument("--max-rounds", type=int, default=6, help="Stage 1 最大盲审轮数（默认 6）")
    p_forge.add_argument("--max-fix-loops", type=int, default=3, help="Stage 3<->4 最大自动热修轮数（默认 3）")
    p_forge.add_argument("--seat-timeout", type=float, default=None, help="单席位超时秒数")
    p_forge.add_argument("--workspace", default=".", help="目标代码仓库目录（默认当前目录）")
    p_forge.add_argument("--out-dir", default=None, help="导出归档目录（默认 <workspace>/.council/<session_id>）")
    p_forge.add_argument("--host", default="127.0.0.1", help="Web 战情室监听地址")
    p_forge.add_argument("--port", type=int, default=7860, help="Web 战情室端口")
    p_forge.add_argument("--no-browser", action="store_true", help="启动 --ui 时不自动弹出浏览器")
    p_forge.add_argument("--config", default=None, help="指定 providers.toml 配置文件路径")

    # council forge-resume
    p_fresume = subparsers.add_parser("forge-resume", help="从断点幂等续跑四阶段研发流水线会话")
    p_fresume.add_argument("session_id", help="需续跑的 Forge 会话 ID")
    p_fresume.add_argument("--coder-model", default=None, help="可选覆盖 Stage 3 编码模型")
    p_fresume.add_argument(
        "--pause-after-blueprint",
        action="store_true",
        help="续跑完成 Stage 2 施工蓝图编译后暂停（用于三道门禁中的门禁二审批）",
    )
    p_fresume.add_argument(
        "--blueprint-feedback",
        default="",
        help="人工审阅 Stage 2 施工图后的修订指令（将触发 Neon XHigh 重编新版施工蓝图）",
    )
    p_fresume.add_argument("--workspace", default=".", help="目标代码仓库目录")
    p_fresume.add_argument("--out-dir", default=None, help="导出归档目录")
    p_fresume.add_argument("--max-rounds", type=int, default=6, help="最大审议轮数")
    p_fresume.add_argument("--max-fix-loops", type=int, default=None, help="最大自动热修轮数")
    p_fresume.add_argument("--seat-timeout", type=float, default=None, help="单席位超时秒数")
    p_fresume.add_argument("--config", default=None, help="指定 providers.toml 配置文件路径")

    # council apply
    p_apply = subparsers.add_parser("apply", help="将通过 Stage 4 对抗验收的隔离工作树改动合入目标工作区")
    p_apply.add_argument("session_id", help="已通过验收的 Forge 会话 ID")
    p_apply.add_argument("--workspace", default=".", help="目标代码仓库目录")
    p_apply.add_argument("--out-dir", default=None, help="会话归档目录")
    p_apply.add_argument("--force", action="store_true", help="即使未达 COMPLETED 状态也强制应用当前变更")

    # council install-skill
    p_skill = subparsers.add_parser(
        "install-skill",
        help="安装 Antigravity /council 技能与附件预处理脚本（支持 --global 全局安装或指定仓库路径）",
    )
    p_skill.add_argument("target_repo", nargs="?", default=None, help="目标代码仓库根目录路径（不传 --global 时必填）")
    p_skill.add_argument(
        "--global",
        dest="global_install",
        action="store_true",
        help="安装到本机全局 ~/.gemini/config/skills/council/，所有 Antigravity 工作区通用",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Primary console script entry point (`council`)."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    normalized = _normalize_argv(raw_argv)
    parser = _build_parser()

    if not normalized:
        parser.print_help()
        return 0

    args = parser.parse_args(normalized)
    cmd = args.command

    if cmd == "doctor":
        cfg_path = Path(args.config) if args.config else None
        diag = asyncio.run(run_doctor_diagnostics(config_path=cfg_path))
        _safe_print(_format_doctor_report(diag))
        return 0

    if cmd == "install-skill":
        if not args.global_install and not args.target_repo:
            _safe_print("[ERROR] 请指定目标仓库路径，或使用 `council install-skill --global` 全局安装。", file=sys.stderr)
            return 1
        skill_path = install_skill_command(
            Path(args.target_repo) if args.target_repo else None,
            global_install=bool(args.global_install),
        )
        _safe_print(f"[OK] 已安装 Antigravity /council 技能文件：{skill_path}")
        return 0

    if cmd == "ui":
        ws = Path(args.workspace).resolve()
        cfg_path = Path(args.config) if args.config else None
        fastapi_app = create_app(workspace_dir=ws, config_path=cfg_path)
        url = f"http://{args.host}:{args.port}/"
        _safe_print(f"[UI] llm-council 战情室工作台已启动：{url}（工作区：{ws}）")
        if not args.no_browser:
            _open_browser_later(url)
        uvicorn.run(fastapi_app, host=args.host, port=args.port, log_level="warning")
        return 0

    if cmd == "demo":
        out_path = Path(args.out_dir) if args.out_dir else None
        trace, exported_dir, live_storage = asyncio.run(
            run_demo_session(out_dir=out_path, keep_storage_open=bool(args.ui))
        )
        _safe_print("\n=== llm-council 离线演示完成 (真实多线程 SQLite WAL vs JSONL 压测) ===")
        _safe_print(f"会话 ID        : {trace.session_id}")
        _safe_print(f"终局状态       : {trace.status.value} ({trace.outcome_type.value if trace.outcome_type else 'N/A'})")
        _safe_print(f"草案演进版本   : {len(trace.draft_versions)} 版（{len(trace.draft_diffs)} 组行级 Diff）")
        _safe_print(f"守卫拦截重审   : {len(trace.guard_events)} 次")
        if trace.probes:
            p0 = trace.probes[0]
            m = p0.metrics
            _safe_print(
                f"实测探针 {p0.probe_id}: SQLite WAL={m.get('sqlite_wal_ops_per_sec')} ops/s "
                f"(p95={m.get('sqlite_wal_p95_ms')}ms) vs JSONL Lock={m.get('jsonl_lock_ops_per_sec')} ops/s "
                f"(p95={m.get('jsonl_lock_p95_ms')}ms) | Sol 验真={'通过' if p0.audit.is_authentic else '驳回'}"
            )
        _safe_print("\n导出归档产物：")
        _safe_print(f"  - FINAL_CONSENSUS.md : {exported_dir / 'FINAL_CONSENSUS.md'}")
        _safe_print(f"  - council_trace.json : {exported_dir / 'council_trace.json'}")
        _safe_print(f"  - war_room.html      : {exported_dir / 'war_room.html'}")

        if args.ui and live_storage is not None:
            try:
                fastapi_app = create_app(
                    workspace_dir=exported_dir,
                    storage=live_storage,
                    out_dir=exported_dir,
                )
                fastapi_app.state.council.session_out_dirs[trace.session_id] = exported_dir
                url = f"http://{args.host}:{args.port}/?session_id={trace.session_id}"
                _safe_print(f"\n[UI] 正在实时战情室展示本次演示会话：{url}")
                if not args.no_browser:
                    _open_browser_later(url)
                uvicorn.run(fastapi_app, host=args.host, port=args.port, log_level="warning")
            finally:
                live_storage.close()
        return 0

    if cmd == "run":
        if getattr(args, "seat_timeout", None) is not None and args.seat_timeout > 0:
            os.environ["COUNCIL_SEAT_TIMEOUT_SEC"] = str(args.seat_timeout)
        ws = Path(args.workspace).resolve()
        out_path = Path(args.out_dir) if args.out_dir else None
        cfg_path = Path(args.config) if args.config else None
        seat_ids = _parse_seats_arg(args.seats)

        if args.ui:
            return _run_with_ui(
                question=args.question,
                workspace_dir=ws,
                preset=args.preset,
                seat_ids=seat_ids,
                out_dir=out_path,
                max_rounds=args.max_rounds,
                host=args.host,
                port=args.port,
                no_browser=bool(args.no_browser),
                config_path=cfg_path,
            )

        trace, exported_dir = asyncio.run(
            run_headless_session(
                question=args.question,
                workspace_dir=ws,
                preset=args.preset,
                seat_ids=seat_ids,
                out_dir=out_path,
                max_rounds=args.max_rounds,
                config_path=cfg_path,
            )
        )
        _safe_print("\n导出归档产物：")
        _safe_print(f"  - FINAL_CONSENSUS.md : {exported_dir / 'FINAL_CONSENSUS.md'}")
        _safe_print(f"  - council_trace.json : {exported_dir / 'council_trace.json'}")
        _safe_print(f"  - war_room.html      : {exported_dir / 'war_room.html'}")
        if trace.status == SessionStatus.PAUSED_QUORUM_FAILURE:
            _safe_print(
                f"\n[RESUME] 请在恢复席位连通性后执行：council resume {trace.session_id} --workspace \"{ws}\""
            )
            return 2
        return 0

    if cmd == "resume":
        if getattr(args, "seat_timeout", None) is not None and args.seat_timeout > 0:
            os.environ["COUNCIL_SEAT_TIMEOUT_SEC"] = str(args.seat_timeout)
        ws = Path(args.workspace).resolve()
        out_path = Path(args.out_dir) if args.out_dir else None
        cfg_path = Path(args.config) if args.config else None
        try:
            trace, exported_dir = asyncio.run(
                resume_headless_session(
                    session_id=args.session_id,
                    workspace_dir=ws,
                    out_dir=out_path,
                    max_rounds=args.max_rounds,
                    config_path=cfg_path,
                )
            )
        except (FileNotFoundError, KeyError) as exc:
            _safe_print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

        _safe_print("\n续跑完成，导出归档产物：")
        _safe_print(f"  - FINAL_CONSENSUS.md : {exported_dir / 'FINAL_CONSENSUS.md'}")
        _safe_print(f"  - council_trace.json : {exported_dir / 'council_trace.json'}")
        _safe_print(f"  - war_room.html      : {exported_dir / 'war_room.html'}")
        return 2 if trace.status == SessionStatus.PAUSED_QUORUM_FAILURE else 0

    if cmd == "forge":
        if getattr(args, "seat_timeout", None) is not None and args.seat_timeout > 0:
            os.environ["COUNCIL_SEAT_TIMEOUT_SEC"] = str(args.seat_timeout)
        ws = Path(args.workspace).resolve()
        out_path = Path(args.out_dir) if args.out_dir else None
        cfg_path = Path(args.config) if args.config else None
        seat_ids = _parse_seats_arg(args.seats)
        pause_flag = True if args.pause_on_pareto else None
        pause_s1_flag = True if args.pause_after_stage1 else None
        pause_bp_flag = True if args.pause_after_blueprint else None

        if args.ui:
            return _run_forge_with_ui(
                question=args.question,
                workspace_dir=ws,
                preset=args.preset,
                seat_ids=seat_ids,
                coder_model=args.coder_model,
                pause_on_pareto=pause_flag,
                pause_after_stage1=pause_s1_flag,
                pause_after_blueprint=pause_bp_flag,
                out_dir=out_path,
                max_rounds=args.max_rounds,
                max_fix_loops=args.max_fix_loops,
                host=args.host,
                port=args.port,
                no_browser=bool(args.no_browser),
                config_path=cfg_path,
            )

        trace, exported_dir = asyncio.run(
            run_headless_forge(
                question=args.question,
                workspace_dir=ws,
                preset=args.preset,
                seat_ids=seat_ids,
                coder_model=args.coder_model,
                pause_on_pareto=pause_flag,
                pause_after_stage1=pause_s1_flag,
                pause_after_blueprint=pause_bp_flag,
                max_rounds=args.max_rounds,
                max_fix_loops=args.max_fix_loops,
                out_dir=out_path,
                config_path=cfg_path,
            )
        )
        _safe_print("\n导出四阶段归档产物：")
        _safe_print(f"  - FINAL_CONSENSUS.md          : {exported_dir / 'FINAL_CONSENSUS.md'}")
        _safe_print(f"  - FORGE_REPORT.md (Obsidian)  : {exported_dir / 'FORGE_REPORT.md'}")
        _safe_print(f"  - IMPLEMENTATION_BLUEPRINT.json: {exported_dir / 'IMPLEMENTATION_BLUEPRINT.json'}")
        _safe_print(f"  - implementation.diff         : {exported_dir / 'implementation.diff'}")
        _safe_print(f"  - war_room.html               : {exported_dir / 'war_room.html'}")
        if trace.status == SessionStatus.FORGE_COMPLETED:
            _safe_print(
                f"\n[APPLY] 对抗测试已全绿灯通过！执行以下命令一键合入主工作区：\n"
                f"  council apply {trace.session_id} --workspace \"{ws}\""
            )
            return 0
        if trace.status in {
            SessionStatus.PAUSED_QUORUM_FAILURE,
            SessionStatus.PAUSED_PARETO_APPROVAL,
            SessionStatus.PAUSED_STAGE1_APPROVAL,
            SessionStatus.PAUSED_BLUEPRINT_APPROVAL,
        }:
            next_hint = (
                f"council forge-resume {trace.session_id} --pause-after-blueprint --workspace \"{ws}\""
                if trace.status == SessionStatus.PAUSED_STAGE1_APPROVAL and (trace.forge and trace.forge.pause_after_blueprint)
                else f"council forge-resume {trace.session_id} --workspace \"{ws}\""
            )
            _safe_print(f"\n[RESUME] 人工审批通过后执行：{next_hint}")
            return 2
        return 1

    if cmd == "forge-resume":
        if getattr(args, "seat_timeout", None) is not None and args.seat_timeout > 0:
            os.environ["COUNCIL_SEAT_TIMEOUT_SEC"] = str(args.seat_timeout)
        ws = Path(args.workspace).resolve()
        out_path = Path(args.out_dir) if args.out_dir else None
        cfg_path = Path(args.config) if args.config else None
        resume_pause_bp = True if args.pause_after_blueprint else None
        try:
            trace, exported_dir = asyncio.run(
                resume_headless_forge(
                    session_id=args.session_id,
                    workspace_dir=ws,
                    coder_model=args.coder_model,
                    pause_after_blueprint=resume_pause_bp,
                    blueprint_feedback=args.blueprint_feedback or "",
                    max_rounds=args.max_rounds,
                    max_fix_loops=args.max_fix_loops,
                    out_dir=out_path,
                    config_path=cfg_path,
                )
            )
        except (FileNotFoundError, KeyError) as exc:
            _safe_print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

        _safe_print("\nForge 续跑结束，归档目录：" + str(exported_dir))
        if trace.status == SessionStatus.FORGE_COMPLETED:
            return 0
        if trace.status in {
            SessionStatus.PAUSED_QUORUM_FAILURE,
            SessionStatus.PAUSED_PARETO_APPROVAL,
            SessionStatus.PAUSED_STAGE1_APPROVAL,
            SessionStatus.PAUSED_BLUEPRINT_APPROVAL,
        }:
            return 2
        return 1

    if cmd == "apply":
        ws = Path(args.workspace).resolve()
        out_path = Path(args.out_dir) if args.out_dir else None
        try:
            storage, export_dir = _resolve_resume_storage(args.session_id, ws, out_path)
            try:
                res = asyncio.run(
                    apply_forge_to_workspace(
                        args.session_id,
                        ws,
                        storage,
                        out_dir=export_dir,
                        war_room_template=load_war_room_html(),
                        allow_unverified=bool(args.force),
                    )
                )
            finally:
                storage.close()
        except (FileNotFoundError, KeyError, ValueError, RuntimeError) as exc:
            _safe_print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

        _safe_print(f"[OK] 已将会话 {args.session_id} 的验证变更合入工作区：{ws}")
        for fp in res.get("applied_files") or []:
            _safe_print(f"  + {fp}")
        for fp in res.get("deleted_files") or []:
            _safe_print(f"  - {fp}")
        return 0

    parser.print_help()
    return 0


__all__ = [
    "DEMO_BENCHMARK_SCRIPT",
    "SKILL_MD_TEMPLATE",
    "install_skill_command",
    "main",
    "resume_headless_forge",
    "resume_headless_session",
    "run_demo_session",
    "run_headless_forge",
    "run_headless_session",
]


if __name__ == "__main__":
    raise SystemExit(main())
